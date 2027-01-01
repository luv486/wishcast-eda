"""命令行入口：一句话需求 -> 设计意图 + 选型 + 校验 + 制造文件。

用法：
    python -m wishcast "请做一块锂电池供电的555呼吸灯板，要能Type-C充电，呼吸周期2秒"
    python -m wishcast "<需求>" --out out/case01 --backend mock --json
    python -m wishcast --probe
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from . import __version__, delivery, lcsc
from .backends import BackendError, LcedaBackend, MockBackend
from .edalock import EdaBusy, EdaLock
from .bomfile import BomFileError, apply_bom_file, finalize_bom, load_bom_file
from .design import bom_total_cost, build_bom, make_plan
from .parser import parse_wish
from .revise import (ReviseError, affected_rules, apply_revision,
                     apply_structural_inheritance, build_revision_report,
                     inherit_constraints, load_baseline, plan_revision)
from .verify import run_checks


def _write_bom_csv(bom, path: Path, budget_note: str = ""):
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["序号", "位号", "型号/值", "器件", "封装", "立创编号",
                    "数量", "单价(元)", "小计(元)", "选型理由"])
        for b in bom:
            w.writerow([b["idx"], b["ref"], b["value"], b["part"], b["package"],
                        b.get("lcsc") or "", b["qty"], f"{b['unit_price']:.2f}",
                        f"{b['unit_price']*b['qty']:.2f}", b.get("reason", "")])
        # 预算结算写在合计行备注里：降级省了多少 / 是否还在超、差多少，一打开 BOM 就看得到
        w.writerow(["", "", "合计", "", "", "", "", "", f"{bom_total_cost(bom):.2f}", budget_note])


def _write_plan_md(spec, plan, path: Path):
    lines = [f"# 设计计划：{spec.title}", "",
             f"- 板型：`{spec.board_type}`",
             f"- 功能：{', '.join(spec.functions) or '通用'}",
             f"- 接口：{', '.join(spec.interfaces) or '无'}",
             f"- 输入：{spec.power.input_voltage_v}V / 输出：{spec.power.output_voltage_v or '—'}V", "",
             "| 步骤 | 任务 | 依赖 | 产出 |", "|---|---|---|---|"]
    for s in plan:
        dep = ", ".join(s["depends_on"]) or "—"
        lines.append(f"| {s['id']} | {s['title']} | {dep} | `{s['output']}` |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# 本工具在 --out 目录里写出的顶层产物名。每次生成前先把上一次的删掉 ——
# 否则同一目录再跑一次（尤其这次 PCB 失败 / 加了 --no-pcb）会留下上次的 gerber.zip、
# board_preview.svg、eda_project.json：用户或脚本按目录取制造文件，拿到的是**上一块板**的
# 文件，而且毫无提示（问题清单 F3）。只删本工具自己的名字，不动用户在目录里放的其它文件。
_STALE_TOP_FILES = (
    "spec.json", "plan.md", "bom.csv", "bom_effective.json", "bom_override.json",
    "bom_lcsc.json", "checks.json", "delivery.json", "eda_project.json",
    "board_preview.svg", "revision_plan.json", "revision_report.json",
    "repair_report.json", "llm_parse.json",
)
_STALE_DIRS = ("manufacturing",)


def clean_stale_artifacts(out: Path) -> list[str]:
    """清掉上一次在 out 里生成的产物，返回被删的相对路径（排序后）。"""
    removed: list[str] = []
    for name in _STALE_TOP_FILES:
        p = out / name
        if p.is_file():
            try:
                p.unlink()
                removed.append(name)
            except OSError:
                pass
    for name in _STALE_DIRS:
        d = out / name
        if d.is_dir():
            try:
                shutil.rmtree(d)
                removed.append(name + "/")
            except OSError:
                pass
    return sorted(removed)


def _llm_enhance(wish: str, *, quiet: bool = False):
    """--llm：可选的模型解析增强。返回 (spec, meta, exit_code)。

    未配置 key（LlmError）按用法错返回 2；接口错误/校验不过已由 parse_wish_llm
    回退规则解析并写进 meta（不抛异常）。
    """
    from .llm import LlmError, parse_wish_llm
    try:
        spec, meta = parse_wish_llm(wish)
    except LlmError as exc:
        print(f"--llm 无法使用：{exc}")
        return None, None, 2
    if not quiet:
        state = "采用模型字段" if meta.get("used") == "llm" else "回退规则解析"
        print(f"解析增强（--llm，{meta.get('model')}）：{state}（{meta.get('reason')}）")
        for it in (meta.get("issues") or [])[:3]:
            print(f"  · 未采信：{it}")
    return spec, meta, 0


# 降级原因的人话。判据由 backends._apply_quality_gate 产出，这里只负责说清楚。
# 未知 reason 一律原样印出来，绝不吞 —— 吞掉就等于「降级了但不说为什么」，
# 比不降级更难查。
_QUALITY_REASON_TEXT = {
    "profile_downgraded": "线宽档退到 {profile}（首选档是 std-grid）",
    "off_grid_width": "{offGridPct}% 的走线长度不在标准线宽网格上",
    "size_outlier": ("面积 {areaMm2}mm² 偏离同类中位数 {sizeMedianMm2}mm² 达 {sizeDevPct}%"
                     "（基线 n={sizeBaselineN}）"),
    "size_gate_missed": ("尺寸守门没守住：抽满 {sizeGateTries} 次仍不合格，"
                         "交付的这块{sizeGateWorstEdge}偏 {sizeGateWorstPct}%"),
    "pour_incomplete": "GND 覆铜缺面",
    "pour_rolled_back": "覆铜已回滚",
    "unwired_refs": "有器件焊盘没连网络",
}


def _quality_reason_text(q: dict | None) -> str:
    """把 quality.reasons 拼成一句人话；detail 缺字段时退回原 reason。"""
    q = q or {}
    det = q.get("detail") or {}
    parts: list[str] = []
    for r in q.get("reasons") or []:
        tpl = _QUALITY_REASON_TEXT.get(r)
        if tpl is None:
            parts.append(str(r))
            continue
        try:
            parts.append(tpl.format(**det))
        except (KeyError, IndexError):
            parts.append(str(r))
    return "；".join(parts)


def _print_pin_audit(pc: dict, style: str = "  · ") -> None:
    """印「规则外还有多少个脚没人管」，并按允许悬空名单分类。

    为什么非印不可：`引脚复核 46/46` 的分母是**规则条数**，不是板上引脚数 ——
    它只证明"规则写到的 46 个脚接对了"。2026-12-10 的 OLED 事故就是 4 个脚
    一个网都没接、复核照样全绿。所以这里把全景摊开：规则内多少、规则外多少、
    其中多少还空着；再按名单分成 允许悬空 / 缺陷 / 待定 / 未收录 四类。

    分类只影响"要不要人看"：allow 折叠掉，forbid/decide/unknown 逐个列出并带上
    名单里写的理由。**未收录不被当作没问题**，它和缺陷一样会被印出来 —— 默认
    放行等于把"没检查"包装成"没问题"，正是这次审计要消灭的东西。
    `style` 区分两种报告的缩进（正常流程 / 修复流程）。
    """
    u = pc.get("unruled") or {}
    if not u.get("allPins"):
        return
    empty = u.get("empty") or []
    wired = u.get("wired") or []
    cls = u.get("classified") or {}
    tail = ""
    if wired:
        tail += f"，另有 {u.get('wiredCount') or len(wired)} 个规则外脚已被接上（意外连接？）"
    print(f"{style}引脚全景：全板 {u['allPins']} 个脚，规则内 {u.get('ruled') or 0} 个"
          f"（复核只覆盖这些），规则外 {u.get('unruled') or 0} 个"
          f"（空网 {u.get('emptyCount', len(empty))} 个{tail}）")

    if cls:
        print(f"{style}  名单判定：允许悬空 {cls.get('allow', 0)}，缺陷 {cls.get('forbid', 0)}，"
              f"待定 {cls.get('decide', 0)}，未收录 {cls.get('unknown', 0)}"
              f"（{_float_verdict_text(cls.get('verdictHint'))}）")
        # 注入失败单列在最前面：它和"这颗芯片的这个脚能不能悬空"无关，
        # 是"我们说要接、结果没接上"。混进缺陷堆里，人会去改名单 —— 修错地方。
        inj = cls.get("injectMissed") or []
        if inj:
            print(f"{style}  ! 其中 {len(inj)} 个脚是「规则要求接、注入没写进网表」"
                  f"—— 该修注入，不是补名单")
            for r in inj[:6]:
                print(f"{style}    × {r.get('ref')}.{r.get('pin')}"
                      f"（规则要求接 {r.get('expect_net') or '?'}）")
            if len(inj) > 6:
                print(f"{style}    …另有 {len(inj) - 6} 个，见 "
                      f"pin_check.unruled.classified.injectMissed")
        by = {"forbid": ("! 悬空即缺陷", 6), "decide": ("? 待定·需设计决定", 6),
              "unknown": ("… 未收录·名单待补", 8)}
        for status in ("forbid", "decide", "unknown"):
            items = [r for r in (cls.get("pins") or []) if r.get("status") == status
                     and r.get("role") != "inject_missed"]
            if not items:
                continue
            label, cap = by[status]
            for r in items[:cap]:
                nm = f"（{r.get('name')}）" if r.get("name") else ""
                part = f" {r.get('part')}" if r.get("part") else ""
                print(f"{style}  {label} {r.get('ref')}.{r.get('pin')}{nm}{part}")
                if r.get("why"):
                    print(f"{style}      {r['why']}")
            if len(items) > cap:
                print(f"{style}      …另有 {len(items) - cap} 个，见 pin_check.unruled.classified")
        return

    # 没有名单（名单文件缺失或这条链路没跑策略）时退回旧口径：全部如实列出
    for e in empty[:6]:
        name = f"（{e['name']}）" if e.get("name") else ""
        print(f"{style}  ! {e.get('ref')}.{e.get('pin')}{name} 没有任何网络")
    if len(empty) > 6:
        print(f"{style}  …另有 {len(empty) - 6} 个空脚，见 eda_project.json 的 pin_check.unruled")


def _print_inject_retry(artifacts: dict, style: str = "  · ") -> None:
    """印注入重试记录（只在真的重试过时印）。

    为什么非印不可：重试成功是"本次靠补一次才接上"，不印就等于静默修复 ——
    下一次同一现象再出现，没人知道它曾经被自动兜住过，也没人知道注入其实不稳。
    本项目已经在"算出来没落盘""算出来没打印"上栽过两次（drcBlockers、net_rules_missed）。
    """
    rt = artifacts.get("net_rules_retry") or []
    if not rt:
        return
    parts = []
    for r in rt:
        seg = (f"第 {r.get('attempt')} 轮 未命中 {r.get('before')} → 剩 {r.get('after')}"
               f"（补上 {r.get('fixed')} 条）")
        if r.get("err"):
            seg += f" 中止：{r['err']}"
        parts.append(seg)
    print(f"{style}注入重试：" + "；".join(parts))


def _float_verdict_text(hint: str | None) -> str:
    """把落盘的判定提示翻成人话；未知值原样印，不吞。"""
    return {
        "注入失败": "规则写到的脚没全写进网表，先修注入 —— 这不是名单的事",
        "注入失败（网表里连这些脚都没有）":
            "规则写到的脚在网表里根本不存在，这颗件可能没真正建出来 —— 先查放置",
        "有缺陷": "有脚悬空且名单说这脚必须有网，先看缺陷那几条",
        "有待定": "没有缺陷，但有脚等你决定接不接",
        "有待收录": "没有缺陷，但有型号/引脚不在名单里，需要补名单",
        "全部已知允许": "空脚都在名单的允许范围内",
    }.get(str(hint or ""), str(hint or "-"))


def _miss_text(m: Any) -> str:
    """印一条注入未命中。

    新产物里 `net_rules_missed` 是结构化对象（带 ref/pin/reason），老产物是纯字符串；
    两种都要能印 —— 不然回看历史 `eda_project.json` 会吐一堆 `{'ref': ...}`。
    """
    if isinstance(m, dict):
        return str(m.get("text") or
                   f"{m.get('ref') or '?'}:{m.get('pin') or '?'}（{m.get('reason') or '?'}）")
    return str(m)


def _parse_fault(text: str | None) -> dict | None:
    """把 `U1.1=VOUT` 解析成 {ref, pinNumber, net}。自测用，解析失败就当没传。"""
    if not text or "=" not in text or "." not in text:
        return None
    left, net = text.split("=", 1)
    ref, pin = left.split(".", 1)
    ref, pin, net = ref.strip(), pin.strip(), net.strip()
    if not (ref and pin and net):
        return None
    return {"ref": ref, "pinNumber": pin, "net": net}


_EPILOG = """\
下一步看哪里：
  python tests/run_cases.py    5 个离线案例，不需要 EDA 客户端
  README.md                    上手说明与各案例的预期数值
  docs/目标验收表.md            每条目标 + 量化验收标准 + 复现命令

关于 PCB 层数：接口没有 setLayerType，内层默认是 SIGNAL 且参与布线，拿不到
「独立干净的 GND 平面」——实测 4 层时层 15 被布了 11 段非 GND 走线、GND 铜皮
被切碎、耗时翻倍。所以默认 2 层。详见
docs/2026-12-08_2300_四层叠层实测_内层被当信号层用.md
"""


def _probe_text(info: dict[str, Any]) -> str:
    """把 probe() 的 JSON 说成人话：一句结论 + 下一步该敲什么。"""
    if not info.get("found"):
        return "\n".join([
            "EDA 客户端：未找到",
            f"  原因：{info.get('reason') or '未知'}",
            f"  下一步：装嘉立创EDA专业版（≥ {info.get('min_required') or '4.1.70'}），"
            "或用环境变量 LCEDA_PRO_EXE 指向 lceda-pro.exe",
            "  现在能做什么：--backend mock 不需要客户端，5 个案例照样全跑",
        ])
    ok = bool(info.get("cli_ready"))
    lines = [
        f"EDA 客户端：{'就绪' if ok else '版本不足'}",
        f"  路径：{info.get('exe')}",
        f"  版本：{info.get('version') or '未识别'}（最低 {info.get('min_required')}，"
        f"推荐 {info.get('recommended')}）",
    ]
    if ok:
        lines.append('  下一步：python -m wishcast "<需求>" --backend lceda --out out/x')
    else:
        lines.append(f"  下一步：升级到 {info.get('recommended')} 或更高；"
                     "升级前只能用 --backend mock")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="wishcast",
        description="许愿式硬件开发：一句话生成可校验的电路设计",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("wish", nargs="?", help="自然语言需求，例如：锂电池供电的555呼吸灯板，Type-C 充电")
    ap.add_argument("--version", action="version", version=f"wishcast {__version__}")

    g = ap.add_argument_group("常用")
    g.add_argument("--out", default="out", help="输出目录（默认 out）")
    g.add_argument("--backend", default="mock", choices=["mock", "lceda"], help="EDA 后端")
    g.add_argument("--wait-lock", type=int, default=0, metavar="秒",
                   help="另一个进程正在用 EDA 客户端时最多等多少秒（默认 0：直接报忙并退出 3）")
    g.add_argument("--json", action="store_true", help="打印完整 JSON 结果（--probe 也适用）")
    g.add_argument("--probe", action="store_true", help="仅探测 EDA 客户端与 CLI 状态")
    g.add_argument("--no-pcb", action="store_true",
                   help="只生成原理图，不推进 PCB 阶段（默认开启：布局/布线/覆铜/制造三件套）")
    g.add_argument("--topology", choices=["buck", "boost", "linear"],
                   help="模板认不出主芯片时，直接指定电源拓扑（降压/升压/线性），覆盖证据不足的情形")
    g.add_argument("--bom", metavar="FILE.json",
                   help="外部 BOM 覆盖文件：按位号换料（patch）或整份替换（replace），让换料可复现")
    g.add_argument("--revise-from", metavar="DIR",
                   help="增量改版：以该目录的上次产物为基线，只重算受影响子图（G14）")
    g.add_argument("--project", metavar="UUID",
                   help="修一个已存在的 EDA 工程（配 --repair-only）：按同一套规则复核引脚网络，错接就删了重画")
    g.add_argument("--repair-only", action="store_true",
                   help="只做复核与自愈，不新建工程、不动元件（需要 --project 与需求文本）")
    g.add_argument("--preflight", action="store_true",
                   help="只做需求预检：输出缺口、能力边界与对齐提示词，不生成任何工程（给前端弹窗用）")

    g_adv = ap.add_argument_group("进阶（改变画出来的板子本身）")
    g_adv.add_argument("--llm", action="store_true",
                       help="可选：用外部大模型（OpenAI 兼容接口）把口语需求翻译成字段，严格校验+原话数字依据，任一不过即回退规则解析；默认关闭。需设置 WISHCAST_LLM_API_KEY（或 DEEPSEEK_API_KEY）")
    g_adv.add_argument("--pcb-layers", type=int, default=2, choices=[2, 4, 6, 8, 10, 12, 14, 16],
                       help="PCB 铜箔层数（默认 2 层）。4 层的真实副作用见 --help 末尾")
    g_adv.add_argument("--pcb-rounds", type=int, default=3, choices=[1, 2, 3, 4, 5],
                       help="PCB 布局重试轮数（默认 3）：布不通就重跑布局、重画板框再布，"
                            "用来对冲 autoLayout 的随机性；1 表示不重试")
    g_adv.add_argument("--no-infer", action="store_true",
                       help="关闭规则推断：模板里没有的型号直接拒绝，不再按引脚签名推断")
    g_adv.add_argument("--no-repair", action="store_true",
                       help="关闭自愈：引脚复核发现错接时不再自动删除重画（默认开启）")
    g_adv.add_argument("--stub", type=int, default=20,
                       help="引脚逃逸段长度（原理图单位，会向下取到 5 的倍数，默认 20）")
    g_adv.add_argument("--verify-lcsc", action="store_true",
                       help="用真实器件库回查预置的立创编号表，确认编号与封装仍然对得上")

    g_dev = ap.add_argument_group("自测 / 实验（给自己造故障用，正常使用用不到）")
    g_dev.add_argument("--fault", metavar="REF.PIN=NET",
                       help="在某引脚上注入一个别的网络的符号，制造错接，用来自证自愈有效")
    g_dev.add_argument("--route-mode", default="own", choices=["own", "auto"],
                       help="own=自研网格对齐布线（默认）；auto=EDA 自动布线（仅对照实验）")
    g_dev.add_argument("--export-facts", metavar="型号或立创编号",
                       help="导出一颗真实器件的事实 JSON（引脚/库字段/当前识别情况），作为 AI 提议的经验素材")
    g_dev.add_argument("--no-preflight", action="store_true",
                       help="跳过生成前的需求预检，强制按默认值猜（会把认不出的需求也硬做成一块板，调试用）")
    args = ap.parse_args(argv)

    if args.probe:
        info = LcedaBackend().probe()
        print(json.dumps(info, ensure_ascii=False, indent=2) if args.json
              else _probe_text(info))
        return 0

    if args.export_facts:
        from .facts import export_facts
        dest = args.out
        if not str(dest).lower().endswith(".json"):
            safe = "".join(c if c.isalnum() or c in "-_" else "_"
                           for c in args.export_facts)
            dest = str(Path(dest) / f"facts_{safe}.json")
        try:
            res = export_facts(args.export_facts, out_path=dest)
        except BackendError as e:
            print(f"事实导出失败：{e}")
            return 1
        if not res.get("ok"):
            print(f"事实导出失败：{res.get('error') or '未知原因'}")
            return 1
        dev, facts = res["device"], res["facts"]
        print(f"器件：{dev['name']}（{dev['lcsc'] or '无编号'}，{dev['package'] or '未知封装'}）"
              f"  取件路径：{dev['route']}")
        print(f"引脚：{facts['summary']['totalPins']} 脚，识别 "
              f"{facts['summary']['recognizedPins']} 脚"
              f"（{facts['summary']['coverage']:.0%}），未识别 "
              f"{facts['summary']['unrecognizedCount']} 脚")
        print(f"拓扑：{facts['role']['name'] or '认不出'} —— {facts['role']['evidence'] or '无证据'}")
        if facts["proposalHints"]:
            print(f"给 AI 的提议提示：{len(facts['proposalHints'])} 条"
                  f"（{', '.join(h['type'] for h in facts['proposalHints'][:8])}）")
        else:
            print("给 AI 的提议提示：无（现有别名已覆盖全部引脚）")
        print(f"事实文件：{res['written_to']}")
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.verify_lcsc:
        res = lcsc.verify()
        if not res.get("ok"):
            if res.get("reason"):
                print(f"无法复验：{res['reason']}")
                return 2
        print(f"复验 {res.get('checked', 0)} 条立创编号："
              f"{'全部通过' if res.get('ok') else '存在不符'}")
        for bad in res.get("failed") or []:
            detail = bad.get("value_diff") or bad.get("err") or f"命中 {bad.get('n')} 条"
            print(f"  ! {bad.get('lcsc')}（{bad.get('pn')}）：{detail}")
        return 0 if res.get("ok") else 1

    if args.preflight:
        from .preflight import preflight
        if not args.wish:
            ap.error("--preflight 需要需求文本，例如：python -m wishcast --preflight \"12V转3.3V\"")
        pf_spec = None
        pf_meta = None
        if args.llm:
            pf_spec, pf_meta, code = _llm_enhance(args.wish, quiet=bool(args.json))
            if code:
                return code
        res = preflight(args.wish, spec=pf_spec, parse_meta=pf_meta)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        s = res["summary"]
        verdict_label = {
            "ready": "需求规范，可直接生成",
            "needs_align": "缺参数，补齐后可生成",
            "partial": "可生成一部分，另一部分超出能力",
            "unsupported": "超出工具当前能力",
        }.get(res["verdict"], res["verdict"])
        print(f"预检结论：{verdict_label}（{res['verdict']}）")
        print(f"板型：{s['board_label']}  置信度：{s['confidence']}")
        if s["unknown_terms"]:
            print(f"未识别片段：{'、'.join(s['unknown_terms'])}")
        if res["gaps"]:
            print("缺参数：")
            for g in res["gaps"]:
                print(f"  - {g['label']}（{g['why']}）")
        if res["unsupported"]:
            print("超出能力：")
            for u in res["unsupported"]:
                print(f"  - {u['term']}：{u['reason']}")
        if res["capability"]["can_do"]:
            print(f"能做：{'、'.join(res['capability']['can_do'])}")
        print(f"不接入 AI 时：{res['native_hint']}")
        return 0

    if not args.wish:
        ap.error("缺少需求文本，例如：python -m wishcast \"锂电池供电的555呼吸灯板\"")

    # 可选模型解析增强（--llm）：解析发生在预检之前，这样"模型听懂了但规则没认出"
    # 的口语需求不会被预检误拒；任一校验不过由 parse_wish_llm 回退规则解析。
    llm_spec = None
    llm_meta = None
    if args.llm:
        llm_spec, llm_meta, _llm_code = _llm_enhance(args.wish, quiet=bool(args.json))
        if _llm_code:
            return _llm_code

    # 生成前的需求预检：判为「超出能力」就在建任何东西之前拒绝。
    # 不设这道闸的话，"随便做点什么" 会被按默认值猜成一块只有 1 颗电容的板，
    # 校验印 PASS、制造文件照落 —— 那是把"没听懂"包装成"做完了"，
    # 比直接报错更坏（G25：证据不足不猜）。
    capability: dict[str, Any] | None = None
    if not args.no_preflight:
        from .preflight import BOARD_TYPES, preflight
        pf = preflight(args.wish, spec=llm_spec, parse_meta=llm_meta)
        if pf["verdict"] == "unsupported":
            print("拒绝生成：这句需求超出了工具当前能力，没有建任何工程。")
            print(f"  原话：{args.wish}")
            print(f"  识别结果：板型={pf['summary']['board_label']}"
                  f"  置信度={pf['summary']['confidence']}")
            supported = "、".join(v for k, v in BOARD_TYPES.items() if k != "generic")
            if pf["unsupported"]:
                print("  做不了的部分：")
                for u in pf["unsupported"]:
                    print(f"    - {u['term']}：{u['reason']}")
                # native_hint 在这一支里已经把"建议改成哪些板型"写全了
                print(f"  怎么改：{pf['native_hint']}")
            else:
                # 注意：这里不能复用 native_hint —— 它只会说"缺电压电流"，
                # 而缺的其实是"要做什么板"，照着补数字还是会被拒。
                print("  做不了的部分：整句都认不出要做什么板（不是缺参数，补数字没用）")
                print(f"  能做的板型：{supported}")
                print('  怎么改：先说清要做什么板，例如"12V 转 3.3V/500mA 的降压板"'
                      '或"5V 转 12V/1A 的升压板"，再补电压电流数字。')
            if pf["capability"]["can_do"]:
                print(f"  这句里能做的部分：{'、'.join(pf['capability']['can_do'])}")
            print('  看全量预检（含给 AI 的对齐提示词）：'
                  f'python -m wishcast --preflight "{args.wish}"')
            print("  确实要按默认值硬跑（会得到一块没有意义的板，仅供调试）：加 --no-preflight")
            return 2

        # partial：能做一部分、另一部分做不了 —— 放行生成，但"做不了什么"必须带进
        # 报告并明确指出。此前这一步只放行不带话，于是 "做个USB供电的降压板，带蓝牙"
        # 出一块 MP1584 板、校验 PASS、全文没提 USB 和蓝牙 —— 用户拿到一块没有这两样
        # 东西的板，报告说成功（G40 只拦了 unsupported 这一半）。
        capability = {
            "verdict": pf["verdict"],
            "not_covered": [str(u.get("term")) for u in pf.get("unsupported") or []],
            "can_do": list((pf.get("capability") or {}).get("can_do") or []),
        }

    spec = llm_spec if llm_spec is not None else parse_wish(args.wish)

    # 改版基线要**先于选型**读：基线里锁定的板框尺寸/成本上限得进 spec.constraints，
    # 这样 build_bom（预算降级）与 PCB 布局（尺寸上限）才知道这条约束还在。
    revision: dict[str, Any] | None = None
    baseline: dict[str, Any] | None = None
    early_conflicts: list[str] = []
    if args.revise_from:
        try:
            baseline = load_baseline(args.revise_from)
            if Path(baseline["out_dir"]).resolve() == Path(args.out).resolve():
                raise ReviseError("--out 不能与 --revise-from 相同，会覆盖基线快照")
        except ReviseError as exc:
            print(f"增量改版无法进行：{exc}")
            return 2
        inh = inherit_constraints(baseline["spec"], spec)
        early_conflicts = list(inh["conflicts"])

    bom = build_bom(spec)

    # 外部 BOM 覆盖：必须在校验和后端生成之前，保证后续全部基于生效 BOM
    bom_note: dict[str, Any] | None = None
    if args.bom:
        try:
            bom, bom_note = apply_bom_file(bom, load_bom_file(args.bom))
        except BomFileError as exc:
            print(f"BOM 文件错误：{exc}")
            return 2

    # 改版：读基线 -> 差分 -> 增量只替换受影响行；结构变化（板型/拓扑变了）
    # 走「整板重建 + 继承锁定约束」，不再一律拒绝（#56）。
    if args.revise_from and baseline is not None:
        try:
            revision = plan_revision(baseline, spec, bom,
                                     extra_conflicts=early_conflicts)
        except ReviseError as exc:
            print(f"增量改版无法进行：{exc}")
            return 2
        if revision["verdict"] == "conflict":
            print("改版被拒绝（与锁定约束冲突）：")
            for n in revision["notes"]:
                print(f"  - {n}")
            print("请改需求，或去掉 --revise-from 整板重建（会丢掉已锁定约束）。")
            return 2
        if revision["verdict"] == "full_rebuild":
            bom, exec_inherit = apply_structural_inheritance(baseline["bom"], bom, revision)
            inh_all = dict(revision.get("inherit") or {})
            inh_all.update(exec_inherit)
            revision["inherit"] = inh_all
        else:
            bom = apply_revision(baseline["bom"], bom, revision)
            revision["local_rules"] = affected_rules(bom, revision)

    plan = make_plan(spec)
    report = run_checks(spec, bom)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stale_cleared = clean_stale_artifacts(out)
    (out / "spec.json").write_text(json.dumps(spec.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    if llm_meta is not None:
        (out / "llm_parse.json").write_text(json.dumps(llm_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "plan.md").write_text("", encoding="utf-8")
    _write_plan_md(spec, plan, out / "plan.md")
    _write_bom_csv(bom, out / "bom.csv", budget_note=(report.get("budget") or {}).get("note", ""))
    (out / "checks.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    # 实际生效的 BOM（含外部覆盖后的立创编号）——复现用的权威快照
    (out / "bom_effective.json").write_text(
        json.dumps(finalize_bom(bom), ensure_ascii=False, indent=2), encoding="utf-8")
    if bom_note:
        (out / "bom_override.json").write_text(
            json.dumps(bom_note, ensure_ascii=False, indent=2), encoding="utf-8")
    if revision:
        (out / "revision_plan.json").write_text(
            json.dumps(revision, ensure_ascii=False, indent=2), encoding="utf-8")

    backend = MockBackend() if args.backend == "mock" else LcedaBackend()
    artifacts = None
    backend_note = None
    eda_lock: EdaLock | None = None
    can_run = True
    try:
        ok, msg = backend.available()
        if not ok:
            backend_note = msg
            can_run = False
        if can_run and args.backend == "lceda":
            # 同一时刻只允许一个进程驱动同一个 EDA 客户端：两个进程会互相抢文档/活动页，
            # 结果不报错但已经串了（问题清单 E7）。报忙走 backend_note -> UNVERIFIED/exit 3，
            # 与"环境没准备好"同一档：不是板子的问题、也不是用法错，是等一下再跑。
            eda_lock = EdaLock()
            try:
                eda_lock.acquire(wait_seconds=max(0, int(args.wait_lock or 0)))
            except EdaBusy as exc:
                backend_note = str(exc)
                eda_lock = None
                can_run = False
        if can_run and (args.repair_only or args.project):
            if not args.project:
                raise BackendError("--repair-only 需要同时给出 --project <工程 UUID>")
            if args.backend != "lceda":
                raise BackendError("--repair-only 只对 --backend lceda 有效")
            artifacts = backend.repair_existing(args.project, bom, out,
                                                repair=not args.no_repair)
        elif can_run and revision and revision["verdict"] == "incremental":
            if args.backend == "lceda" and not baseline.get("project_uuid"):
                backend_note = ("基线目录没有 eda_project.json，无法在已有工程上执行改版；"
                                "已生成数据层改版计划，可用整板重建代替")
            else:
                artifacts = backend.revise_existing(
                    (baseline or {}).get("project_uuid"), bom, out, revision,
                    repair=not args.no_repair)
        elif can_run:
            artifacts = backend.generate(spec, bom, out,
                                         route_mode=args.route_mode, stub=args.stub,
                                         repair=not args.no_repair,
                                         fault=_parse_fault(args.fault),
                                         infer=not args.no_infer,
                                         topology=args.topology,
                                         pcb=not args.no_pcb,
                                         pcb_layers=args.pcb_layers,
                                         pcb_rounds=args.pcb_rounds)
    except BackendError as exc:
        backend_note = str(exc)
    finally:
        if eda_lock is not None:
            eda_lock.release()

    # 改版报告统一落盘：结构级写整份（含继承清单与前后 diff）；增量级在
    # 后端执行报告上补 diff，原有 replaced/pin_check 等执行细节保留。
    if revision and artifacts:
        rrep = build_revision_report(baseline or {}, spec, bom, revision, artifacts)
        revision["diff"] = rrep["diff"]
        _rp = out / "revision_report.json"
        if revision.get("verdict") == "full_rebuild":
            _rp.write_text(json.dumps(rrep, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            cur: dict[str, Any] = {}
            if _rp.exists():
                try:
                    cur = json.loads(_rp.read_text(encoding="utf-8"))
                except Exception:
                    cur = {}
            cur.setdefault("backend", rrep.get("backend"))
            cur.setdefault("kind", "revision")
            cur.setdefault("verdict", revision.get("verdict"))
            cur["mode"] = "incremental"
            cur["diff"] = rrep["diff"]
            cur["inherit"] = revision.get("inherit")
            _rp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = report["summary"]
    cov = lcsc.coverage(bom)
    # 交付结论：把电气规则、PCB、引脚名单、器件悬空、需求缺口合成一个词。
    # 各子系统自己 PASS 不算证据 —— 这里的判据是"没有任何一方报没做到"。
    dv = delivery.judge(report, artifacts, backend_note, capability,
                        mode="repair" if args.repair_only else "generate")
    result = {
        "spec": spec.to_dict(),
        "bom_total_cost_cny": bom_total_cost(bom),
        # 成本约束结算（没写预算为 None）：限价/原价/现价/省了多少/是否达标/差额
        "budget": report.get("budget"),
        "lcsc_coverage": cov,
        "checks": report,
        "delivery": dv,
        "bom_override": bom_note,
        "revision": revision,
        "artifacts": artifacts,
        "backend_note": backend_note,
        "out_dir": str(out.resolve()),
        "stale_cleared": stale_cleared,
    }
    if llm_meta is not None:
        result["llm_parse"] = llm_meta
    (out / "delivery.json").write_text(
        json.dumps(dv, ensure_ascii=False, indent=2), encoding="utf-8")

    # 工程 UUID 只有跑完才知道，但它是"重开工程复核"的唯一入口——
    # 落到 eda_project.json 里，下次可以直接用 audit 脚本重开这个工程逐脚核对网络。
    #
    # 同时把完整 EDA 结果（引脚复核、DRC、布线统计）一并落盘：此前这些只在
    # --json 打印时出现在屏幕上，产物目录里查不到，验收报告因此拿不到关键指标。
    if artifacts and artifacts.get("project_uuid"):
        proj_json = out / "eda_project.json"
        rec: dict = {}
        if proj_json.exists():
            try:
                rec = json.loads(proj_json.read_text(encoding="utf-8"))
            except Exception:
                rec = {}
        rec["project_uuid"] = artifacts["project_uuid"]
        rec["schematic_uuid"] = artifacts.get("schematic_uuid")
        # 交付结论也进这个文件：eda_project.json 是"重开工程复核"的唯一入口，
        # 只把结论放在 delivery.json 里，回看一份旧产物时要多开一个文件才知道结论。
        rec["delivery"] = dv
        # 电路仿真核对（2027-01-02）：行为级模型跑出的直流工作点/纹波/电感峰值（仅 MP1584 降压）
        if isinstance(artifacts.get("spice"), dict):
            rec["spice_check"] = artifacts.get("spice")
        # 悬空器件：有接线规则没覆盖到的位号。它们的焊盘在 PCB 侧**无网络**——
        # 不是"少接两根线"，而是布局引擎不知道它归谁、只能随机摆，功能等于没有。
        # pin_check 校验的是引脚名对不对、DRC 校验的是间距，两者都看不见这个洞；
        # _unwired_refs 一直是算出来的，但只印了一句警告、不参与结论（2026-12-10 实测
        # k2 板 3 颗悬空仍然 verdict=PASS）。这里把它接进结论，改的是同一个 dict，
        # 后面打印与落盘读到的是同一份，不会出现"打印说降级、JSON 说 PASS"。
        _unwired = artifacts.get("unwired_refs") or []
        pcb = artifacts.get("pcb")
        if isinstance(pcb, dict) and _unwired and pcb.get("verdict") in ("PASS", "PASS_WITH_WARNING"):
            pcb["verdict"] = "PASS_WITH_WARNING"
            q = dict(pcb.get("quality") or {})
            q["grade"] = "DEGRADED"
            q["reasons"] = list(dict.fromkeys((q.get("reasons") or []) + ["unwired_refs"]))
            q.setdefault("detail", {})["unwired_refs"] = _unwired
            pcb["quality"] = q
            pcb["note"] = ((pcb.get("note") or "") + f"；{len(_unwired)} 颗器件焊盘无网络"
                           f"（{', '.join(_unwired)}），功能缺失但 DRC 查不出来").strip("；")
        if isinstance(pcb, dict):
            rec["pcb_uuid"] = pcb.get("pcbUuid")
            rec["pcb_verdict"] = pcb.get("verdict")
            rec["pcb_routing"] = pcb.get("routing")
            rec["pcb_drc"] = pcb.get("drc")
            # 「验过」和「没验过」必须分开落盘。drc 为 null 时，前者是"0 条错"（数组），
            # 后者是"检查器没跑起来"（blocked）。只存 drc，两者在文件里长得一模一样。
            rec["pcb_drc_verified"] = pcb.get("drcVerified")
            rec["pcb_drc_blocked"] = pcb.get("drcBlocked")
            # 固有项：同网铜相触、盘中孔到自身焊盘的 0mil。它们不阻断，
            # 但也绝不能只活在内存里——不落盘就等于"悄悄豁免"。
            rec["pcb_drc_inherent"] = pcb.get("drcInherent")
            rec["pcb_drc_inherent_why"] = pcb.get("drcInherentWhy")
            rec["pcb_via_snapshot"] = pcb.get("viaSnapshot")
            rec["pcb_manufacturing_dir"] = pcb.get("manufacturing_dir")
            # 线宽分级：分类结果 + 布线后回读的真实线宽（传参不等于生效，回读才算证据）
            rec["pcb_width_classes"] = pcb.get("widthClasses")
            rec["pcb_width_verify"] = pcb.get("widthVerify")
            # 吸附验收：长度加权分布 + 偏离标准档占比（网格 5/6/8/10/12/15/20/25/30mil）
            rec["pcb_width_grid"] = pcb.get("widthGrid")
            # 逐档留痕：每档试出来的线宽分布都记下来，才说得清"为什么最后是这一档"
            rec["pcb_width_attempts"] = pcb.get("widthAttempts")
            # 丝印：位号/1 脚标记的逐条坐标与跳过原因。可核对，不是"已标注"一句结论。
            rec["pcb_silk"] = pcb.get("silk")
            # 覆铜：逐层是否真的生成铜区域。pouredCount 是"铜区域块数"不是层数，
            # 一层被走线切碎会产生多块，所以要连 pouredLayers 一起留。
            rec["pcb_pour"] = pcb.get("pour")
            # 锚点检查流水：跨轮次/档位的每次检查（是否缺 GND 锚点、补没补缝合孔、落点与净空）
            rec["pcb_pour_anchor_log"] = pcb.get("pourAnchorLog")
            # 降级原因：verdict 只给一个词，具体缺什么在这里（缺面 / 回滚 / 超尺寸）
            rec["pcb_quality"] = pcb.get("quality")
            # 工程包自检：离线解析 project.epro2，核对原理图/PCB 域是否真在（板子有没有落进交付工程）
            rec["pcb_archive_check"] = pcb.get("archive")
            # 布局择优留痕：每轮铺了哪几面、最后用的是哪一轮
            rec["pcb_layout"] = pcb.get("layout")
            rec["pcb_layout_rounds"] = pcb.get("layoutAttempts")
            # 板框：尺寸 + 器件本体/槽到板边的最小距离 + 因 DRC 报告而外扩的次数。
            # G32（板框不得压槽）不落盘就没法验收——v5 那次 `Board Outline to Slot Region`
            # 只出现在 error 字符串里，事后只能重连工程再查一遍。
            rec["pcb_outline"] = pcb.get("outline")
            rec["pcb_outline_guard"] = pcb.get("outlineGuard")
            # 尺寸守门：每轮目标外形 + 逐次抽签（sizeMm / 偏离 / 是否命中）。
            # 不落盘就没法回答"这尺寸是守住的，还是引擎给的" —— 后者正是要解决的问题本身。
            rec["pcb_size_gate"] = pcb.get("sizeGate")
            # 去耦重定位：配对、落位坐标、跳过原因。这是"布局里注入了电路意图"的唯一证据，
            # 只报"已优化"等于没有证据。decouplingChosen 是交付那一轮的，decoupling 是全部轮次。
            rec["pcb_decoupling"] = pcb.get("decoupling")
            rec["pcb_decoupling_chosen"] = pcb.get("decouplingChosen")
            # 失败时的定位依据：2026-12-11 DS1 那一跑，drcBlockers 明明算出来了却没落盘，
            # 而 error 字符串又把 JSON 截在 240 字符（断在 viaFix.items 的 padId 中间），
            # 结果"板子为什么不过"只能靠重连工程再查一遍。这两项必须进文件。
            if pcb.get("error"):
                rec["pcb_error"] = pcb.get("error")
            if pcb.get("drcBlockers") is not None:
                rec["pcb_drc_blockers"] = pcb.get("drcBlockers")
            if pcb.get("drcBlockersWithPour") is not None:
                rec["pcb_drc_blockers_with_pour"] = pcb.get("drcBlockersWithPour")
            # 失败也出产物：最接近成功的一版与完整诊断（blockers/slotHazards/建议）
            if pcb.get("bestEffort") is not None:
                rec["pcb_best_effort"] = pcb.get("bestEffort")
            if pcb.get("failureDiag") is not None:
                rec["pcb_failure_diag"] = pcb.get("failureDiag")
            if pcb.get("slotHazards") is not None:
                rec["pcb_slot_hazards"] = pcb.get("slotHazards")
            rec["pcb_slot_trapped_pads"] = pcb.get("slotTrappedPads") or []
            rec["pcb_slot_escape_blocked"] = pcb.get("slotEscapeBlocked") or []
            if pcb.get("forcedFailForTest"):
                rec["pcb_forced_fail_for_test"] = True
        # designator_map 与 net_rules_missed 是"为什么漏接"的唯一事后证据：
        # v39 有 4 条规则报「网表中无此器件」，但这两个字段都没落盘，只能重连工程再查一遍 ——
        # 和 2026-12-11 那次 drcBlockers 算出来却没写进文件是同一个毛病。
        for key in ("pin_check", "drc", "route_plan", "placed_count",
                    "planned_count", "routes_added", "flags_added",
                    "labels_added", "net_rules_applied", "net_rules_missed",
                    "net_rules_retry", "designator_map", "multi_pin_rules", "wire_ids",
                    "sheet"):
            if key in artifacts:
                rec[key] = artifacts[key]
        proj_json.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"需求：{spec.raw_text}")
        if stale_cleared:
            head = "、".join(stale_cleared[:4]) + ("…" if len(stale_cleared) > 4 else "")
            print(f"  · 已清掉上次产物 {len(stale_cleared)} 项（{head}）："
                  f"避免旧 Gerber/PCB 被当成本次交付")
        # 缺失一律印「—」：之前输入侧漏了保护，同一行里出现 "输入=NoneV 输出=—V"，
        # 而这一行正是用户判断"它听懂没有"的唯一依据，一个 None 就让人以为程序坏了。
        _vin = "—" if spec.power.input_voltage_v is None else f"{spec.power.input_voltage_v}"
        _vout = "—" if spec.power.output_voltage_v is None else f"{spec.power.output_voltage_v}"
        print(f"解析：板型={spec.board_type} 功能={','.join(spec.functions) or '—'} "
              f"输入={_vin}V 输出={_vout}V 置信度={spec.confidence}")
        _miss = (capability or {}).get("not_covered") or []
        if _miss:
            print(f"  ! 这句里做不了：{'、'.join(_miss)} —— 只做能做的那部分，"
                  f"板子上不会有这些，报告里也不会假装有")
        print(f"选型：{len(bom)} 项，BOM 估算 ¥{bom_total_cost(bom):.2f}")
        _bp = report.get("budget")
        if _bp:
            _sw = "、".join(f"{x.get('ref')} {x.get('from')}→{x.get('to')}" for x in _bp.get("swaps") or [])
            print(f"成本约束：上限 ¥{_bp['limit_cny']:g}，BOM ¥{_bp['after_cny']:.2f}"
                  + (f"（降级 {len(_bp.get('swaps') or [])} 项省 ¥{_bp['saved_cny']:.2f}：{_sw}）" if _sw else "")
                  + ("" if _bp.get("within") else f"；超预算 ¥{_bp['shortfall_cny']:.2f}，请放宽预算或换方案"))
        if revision:
            sub = revision["subgraph"]
            if revision["verdict"] == "full_rebuild":
                inh = revision.get("inherit") or {}
                cons = {k: v for k, v in (inh.get("constraints") or {}).items()
                        if k != "lock_refs" and v is not None}
                print("结构级改版：整板重建（板型/功能集合变化："
                      + ", ".join(inh.get("structural_fields") or []) + "）"
                      + ("· 继承锁定约束 "
                         + "、".join(f"{k}={v}" for k, v in cons.items())
                         if cons else ""))
                kept = inh.get("kept_locked_refs") or []
                if kept or inh.get("external_lcsc_kept"):
                    print("  沿用基线锁定位号："
                          + (", ".join(f"{x['ref']}({x.get('value')})" for x in kept) or "—")
                          + ("；外部立创编号 " + ", ".join(
                              f"{x['ref']}={x['lcsc']}" for x in inh.get("external_lcsc_kept") or [])
                             if inh.get("external_lcsc_kept") else ""))
            else:
                print(f"增量改版：{revision['verdict']} · 复用 {sub['reuse_refs']}/{sub['reuse_total']} "
                      f"个元件（{sub['reuse_ratio']:.0%}）· 只重算 {len(sub['changed_refs'])} 处选型")
                chg = ", ".join(sub["changed_refs"]) or "无"
                add = f"；新增 {', '.join(sub['added_refs'])}" if sub["added_refs"] else ""
                rem = f"；移除 {', '.join(sub['removed_refs'])}" if sub["removed_refs"] else ""
                print(f"  变更位号：{chg}{add}{rem}")
                print(f"  受影响子图：{', '.join(sub['affected_refs']) or '无'} · "
                      f"网络 {', '.join(sub['affected_nets']) or '无'}")
            d = revision.get("diff") or {}
            if d:
                c, nt, cs, sz = d.get("components") or {}, d.get("nets") or {}, d.get("cost") or {}, d.get("size") or {}
                _sz = ""
                if sz.get("before_mm") or sz.get("after_mm"):
                    _b = "×".join(f"{v:g}" for v in (sz.get("before_mm") or [])) or "—"
                    _a = "×".join(f"{v:g}" for v in (sz.get("after_mm") or [])) or "—"
                    _sz = f" · 尺寸 {_b}→{_a}mm"
                    if sz.get("limit_mm"):
                        _sz += f"（上限 {'×'.join(str(v) for v in sz['limit_mm'])}）"
                print(f"  改版对照：元件 {c.get('before')}→{c.get('after')}"
                      f"（增 {len(c.get('added') or [])}/删 {len(c.get('removed') or [])}/改 {len(c.get('changed') or [])}）"
                      f" · 网络 {nt.get('before')}→{nt.get('after')}"
                      f"（增 {len(nt.get('added') or [])}/删 {len(nt.get('removed') or [])}/改 {len(nt.get('changed') or [])}）"
                      f" · BOM ¥{cs.get('before_cny', 0):.2f}→¥{cs.get('after_cny', 0):.2f}{_sz}")
            for n in revision["notes"][:3]:
                print(f"  - {n}")
        if bom_note:
            print(f"外部 BOM：{bom_note['mode']} 模式"
                  + (f"（{bom_note['note']}）" if bom_note["note"] else ""))
            for ch in bom_note["changed"]:
                print(f"  · {ch}")
            if bom_note["locked_lcsc"]:
                print(f"  · 保留外部立创编号：{', '.join(bom_note['locked_lcsc'])}（未被内置表覆盖）")
        print(f"立创编号：{cov['exact']}/{cov['total']} 项已定编号"
              + (f"，{cov['by_external']} 项来自外部 BOM" if cov["by_external"] else "")
              + (f"，{cov['by_part_number']} 项按料号精确匹配" if cov["by_part_number"] else "")
              + (f"，{cov['unresolved']} 项待运行时解析" if cov["unresolved"] else ""))
        for b in bom:
            tag = b.get("lcsc") or (f"料号 {b['lcsc_pn']}" if b.get("lcsc_pn") else "运行时解析")
            print(f"  {b['ref']:<8} {b['value']:<10} {str(b['package']):<8} {tag}")
        # 分母必须写清是"电气规则条数"。buck 板 3/3、555 板 7/7 都印 PASS，
        # 检查量差一倍多，而全板引脚数是 90+ —— 一句「PASS 3/3」很容易被读成
        # "板子检查过了"。逐脚核对接线是另一行（引脚全景），两者不能互相冒充。
        print(f"校验：{summary['verdict']}（电气规则 {summary['passed']}/{summary['total']} 条，"
              f"错误 {summary['errors']}，警告 {summary['warnings']}）"
              + ("｜分母是规则条数，不是全板引脚" if artifacts else ""))
        for c in report["checks"]:
            if not c["passed"]:
                print(f"  - [{c['level']}] {c['rule']}: {c['detail']}")
        products = "spec.json / bom.csv / checks.json / plan.md / bom_effective.json"
        if revision:
            products += " / revision_plan.json"
        if artifacts and (artifacts.get("backend") == "lceda" or artifacts.get("simulated")):
            products += " / revision_report.json" if revision else ""
        print(f"产物：{out.resolve()}（{products}）")
        if artifacts and args.repair_only:
            # 修已有工程的报告：只有复核与自愈，没有放置/布线那些步骤
            pc = artifacts.get("pin_check") or {}
            if artifacts.get("net_rules_applied") is not None:
                print(f"规则映射：{artifacts.get('net_rules_applied') or 0} 个引脚（"
                      f"读回 {artifacts.get('pin_count') or 0} 个引脚坐标）")
            for m in (artifacts.get("net_rules_missed") or [])[:6]:
                print(f"  - 规则对不上 {_miss_text(m)}")
            for m in (artifacts.get("comps_missing") or [])[:6]:
                print(f"  - 读不到几何 {m}")
            if pc.get("total"):
                print(f"引脚复核：{pc.get('matched')}/{pc['total']} 个引脚网络与设计一致"
                      + ("" if not pc.get("mismatched") else f"，{len(pc['mismatched'])} 处不符"))
                for m in (pc.get("mismatched") or [])[:8]:
                    print(f"  ! {m}")
                _print_pin_audit(pc, style="  · ")
            rp3 = artifacts.get("repair") or {}
            if rp3.get("deleted") or rp3.get("drawn"):
                print(f"自愈：{rp3.get('before')} → {rp3.get('after')} 个引脚对上"
                      f"（{rp3.get('rounds')} 轮；删 {len(rp3.get('deleted') or [])} 处、"
                      f"重画 {len(rp3.get('drawn') or [])} 处）")
                for n in (rp3.get("notes") or [])[:5]:
                    print(f"  - {n}")
            print(f"报告：{(out / 'repair_report.json')}")
        if artifacts and not args.repair_only:
            if artifacts.get("gerber_dir"):
                print(f"制造文件：{artifacts['gerber_dir']}（mock 模拟，不可投产）")
            if artifacts.get("backend") == "lceda":
                steps = ", ".join(artifacts.get("steps") or [])
                print(f"EDA 工程：{artifacts.get('project_uuid')} · 原理图 {artifacts.get('schematic_uuid')}")
                if artifacts.get("kind") == "revision":
                    replaced = artifacts.get("replaced")
                    if replaced is None:  # mock：只规划，不真改图
                        done = len(artifacts.get("changed_refs") or [])
                        tail = "（mock 模拟规划）"
                    else:
                        done = sum(1 for r in replaced
                                   if r.get("action") == "placed" and r.get("ok"))
                        tail = f"（步骤 {steps}）"
                    print(f"元件替换：{done} 处成功{tail}")
                else:
                    print(f"元件放置：{artifacts.get('placed_count')}/{artifacts.get('planned_count')} 成功（步骤 {steps}）")
                lay = artifacts.get("layout") or {}
                if lay.get("items"):
                    print(f"布局装箱：{artifacts.get('symbols_resolved')}/"
                          f"{artifacts.get('symbols_total')} 个元件取到符号真实尺寸，"
                          f"用至 y={lay.get('rowsBottom')}（图纸高 {(lay.get('page') or {}).get('h')}）")
                    for w in (artifacts.get("layout_warn") or [])[:4]:
                        print(f"  ! 布局越界：{w}")
                sh = artifacts.get("sheet")
                if isinstance(sh, dict) and sh:
                    rn = sh.get("renamed") or {}
                    mk = lambda ok: "✓" if ok else "×"
                    print(f"图纸信息：{sh.get('title') or '—'}（改名 原理图{mk(rn.get('schematic'))}/"
                          f"图页{mk(rn.get('page'))}/板{mk(rn.get('board'))}，"
                          f"标题栏{mk(sh.get('titleBlock'))}，"
                          f"设计说明 {sh.get('notes') or 0} 行）")
                    for se in (sh.get("errors") or [])[:4]:
                        print(f"  ! 图纸信息：{se}")
                    if artifacts.get("symbol_geo_error"):
                        print(f"  - 符号几何缺失：{artifacts['symbol_geo_error'][:160]}")
                for f in (artifacts.get("placed_failed") or [])[:8]:
                    print(f"  - 未放置 {f['ref']}（{f['key']}）：{f['err']}")
                for m in (artifacts.get("pkg_mismatch") or [])[:8]:
                    print(f"  ! 封装不符 {m['ref']}（搜 {m['key']}）："
                          f"期望 {m['expected']}，实得 {m['footprint']}")
                rs = artifacts.get("route_stats") or {}
                if rs:
                    label = {"lcsc": "按立创编号", "partNumber": "按料号",
                             "value+package": "按值+封装+耐压", "keyword": "按名称模糊"}
                    print("立创定位：" + "，".join(
                        f"{label.get(k, k)} {v} 项" for k, v in rs.items()))
                resolved = artifacts.get("lcsc_resolved") or []
                if resolved:
                    (out / "bom_lcsc.json").write_text(
                        json.dumps(resolved, ensure_ascii=False, indent=2), encoding="utf-8")
                    for r in resolved[:12]:
                        flag = "" if r.get("pkg_matched") is not False else "  ! 封装待确认"
                        print(f"  {r['ref']:<8} {str(r.get('lcsc') or '—'):<12} "
                              f"{str(r.get('device')):<34} {str(r.get('footprint') or ''):<16}"
                              f"{r.get('part_class') or ''}{flag}")
                for mm in (artifacts.get("lcsc_mismatch") or [])[:5]:
                    print(f"  ! 编号回查不一致：{mm}")
                for mm in (artifacts.get("lcsc_param_miss") or [])[:5]:
                    print(f"  ! 编号参数不合规已跳过：{mm}")
                for vv in (artifacts.get("voltage_unverified") or [])[:6]:
                    print(f"  ! 耐压未核实 {vv['ref']}（{vv.get('lcsc')} {vv.get('device')}）："
                          f"需 ≥{vv.get('need_v')}V，库里未标耐压")
                # 规则推断：模板里没有这颗主芯片时，讲清楚"凭什么这么接、哪些脚没接"
                irep = artifacts.get("infer_report") or []
                if irep:
                    print(f"规则推断：模板无此主芯片，按引脚功能签名 + 库拓扑字段推断，"
                          f"生成 {artifacts.get('inferred_rules') or 0} 条规则")
                    for row in irep[:4]:
                        if row.get("note"):
                            print(f"  · {row.get('evidence')}")
                        elif row.get("role"):
                            strength = "结构证据" if row.get("strong") else "弱证据，请核对"
                            print(f"  {row.get('ref')} → {row['role']}（依据：{row.get('evidence')}）"
                                  f" {strength}")
                        else:
                            print(f"  {row.get('ref')} → 认不出拓扑（{row.get('evidence')}）")
                    for o in (artifacts.get("infer_orphans") or [])[:6]:
                        print(f"  - 孤儿件 {o.get('ref')}：{o.get('reason')}，"
                              f"建议从 BOM 移除或改用途（否则 DRC 会报这些脚悬空）")
                    for g in (artifacts.get("infer_gaps") or [])[:8]:
                        print(f"  - {g}")
                if artifacts.get("infer_error"):
                    print(f"  ! 推断过程出错：{artifacts['infer_error']}")
                if artifacts.get("wire_count") is not None:
                    if artifacts.get("route_mode") == "own":
                        rp = artifacts.get("route_plan") or {}
                        print(f"自动接线：注入 {artifacts.get('net_rules_applied') or 0} 个引脚网络，"
                              f"自研布线器 {artifacts.get('routes_added') or 0}/"
                              f"{artifacts.get('routes_planned') or rp.get('routed') or 0} 条短线写入成功"
                              f"（{rp.get('points') or 0} 个顶点，全部吸附 {rp.get('grid') or 5} 网格）")
                        _print_inject_retry(artifacts)
                        fadd = artifacts.get("flag_added") or []
                        if fadd or artifacts.get("flags_planned"):
                            gnd = sum(1 for f in fadd if f.get("kind") == "gnd")
                            pwr = len(fadd) - gnd
                            print(f"网络符号：{len(fadd)}/{artifacts.get('flags_planned') or 0} 个创建成功"
                                  f"（地 {gnd} 个 / 电源 {pwr} 个），"
                                  f"覆盖 {rp.get('flagNets') or 0} 个电源网络")
                        ladd = artifacts.get("label_added") or []
                        if ladd:
                            uniq = sorted({l.get("net") for l in ladd if l.get("net")})
                            print(f"网络标签：{len(ladd)} 个创建成功，命名 {len(uniq)} 个信号网络"
                                  f"（{', '.join(uniq[:8])}）")
                        for le in (artifacts.get("label_err") or [])[:4]:
                            print(f"  ! 标签创建失败 {le}")
                        if artifacts.get("route_label_only"):
                            print(f"  - {artifacts['route_label_only']} 处引脚周边无空位，"
                                  f"标签直接贴在引脚上（不画线）")
                        for fe in (artifacts.get("flag_err") or [])[:4]:
                            print(f"  ! 符号创建失败 {fe}")
                        nc = artifacts.get("no_connect") or {}
                        if nc.get("marked") or nc.get("failed") or nc.get("error"):
                            print(f"悬空脚 NC 标记：{len(nc.get('marked') or [])} 个已标 No-Connect"
                                  + (f"，{len(nc.get('failed') or [])} 个未成功" if nc.get("failed") else "")
                                  + (f"，{nc['error']}" if nc.get("error") else ""))
                        if rp.get("flagWarns"):
                            print(f"  ! {rp['flagWarns']} 处符号位置需人工确认")
                        if rp.get("offGridPins"):
                            print(f"  ! {rp['offGridPins']} 个引脚不在网格上，未参与布线")
                        wog = artifacts.get("wires_off_grid")
                        if wog is not None:
                            anchors = artifacts.get("flag_anchors") or 0
                            print(f"  几何复核：读回 {artifacts.get('wire_ids') or 0} 条导线"
                                  + (f"（另有 {anchors} 条符号自带的零长锚点线，已排除）" if anchors else "")
                                  + f"，网格外顶点 {wog} 个"
                                  + ("（全部在网格上）" if wog == 0 else "（异常）"))
                        for sk in (rp.get("skipped") or [])[:6]:
                            print(f"  - 跳过 {sk}")
                        for ae in (artifacts.get("route_add_err") or [])[:4]:
                            print(f"  ! 写入失败 {ae}")
                        for gm in (artifacts.get("geo_missed") or [])[:4]:
                            print(f"  - 取几何失败 {gm}")
                    else:
                        print(f"自动接线：{artifacts.get('net_rules_applied') or 0} 个引脚注入网络，"
                              f"EDA 自动布线生成 {artifacts['wire_count']} 条导线")
                        _print_inject_retry(artifacts)
                    want = artifacts.get("rule_nets") or []
                    # 电源网络现在用同名符号表示（可能一条导线都没有），也算覆盖；
                    # 只看导线会把 GND/VOUT 误报成"缺网络"。
                    got = set(artifacts.get("wire_nets") or []) | set(artifacts.get("flag_nets") or [])
                    missing = [n for n in want if n not in got]
                    n_wire = len(set(artifacts.get("wire_nets") or []))
                    n_flag = len(set(artifacts.get("flag_nets") or []) - set(artifacts.get("wire_nets") or []))
                    print(f"网络覆盖：{len(got)}/{len(want)} 个网络已连通"
                          f"（导线 {n_wire} 个 + 纯符号 {n_flag} 个）"
                          + (f"，缺 {', '.join(missing)}" if missing else "，全部连通"))
                    pc = artifacts.get("pin_check") or {}
                    if pc.get("total"):
                        miss = pc.get("mismatched") or []
                        ok_pins = pc.get("matched") or 0
                        if ok_pins == pc["total"]:
                            print(f"引脚复核：{ok_pins}/{pc['total']} 个引脚网络与设计一致")
                        else:
                            print(f"引脚复核：{ok_pins}/{pc['total']} 个引脚网络与设计一致，"
                                  f"{len(miss)} 处不符")
                            for m in miss[:6]:
                                print(f"  ! {m}")
                        _print_pin_audit(pc, style="  · ")
                    rp2 = artifacts.get("repair") or {}
                    if rp2.get("deleted") or rp2.get("drawn"):
                        print(f"自愈：{rp2.get('before')} → {rp2.get('after')} 个引脚对上"
                              f"（{rp2.get('rounds')} 轮；删 {len(rp2.get('deleted') or [])} 处、"
                              f"重画 {len(rp2.get('drawn') or [])} 处）")
                        for n in (rp2.get("notes") or [])[:5]:
                            print(f"  - {n}")
                    if artifacts.get("fault_injected"):
                        print(f"  ! 已注入故障（自测）：{artifacts['fault_injected']}")
                    for miss in (artifacts.get("net_rules_missed") or [])[:6]:
                        print(f"  - 未接入 {_miss_text(miss)}")
                    if artifacts.get("auto_route_error"):
                        print(f"  ! 自动布线报错：{artifacts['auto_route_error']}")
                if artifacts.get("eda_bom"):
                    b = artifacts["eda_bom"]
                    print(f"EDA 导出 BOM：{b.get('name')}，{b.get('size')} 字节（真实内容）")
                if artifacts.get("drc") is not None:
                    d = artifacts["drc"]
                    if isinstance(d, dict) and "tally" in d:
                        t = d["tally"]
                        verdict = "通过" if d.get("passed") else "有硬错误"
                        print(f"原理图 DRC：{verdict}（fatal {t.get('fatalError')} / "
                              f"error {t.get('error')} / warn {t.get('warn')} / 其他 {t.get('other')}）")
                        lv = d.get("levels") or {}
                        if lv:
                            print(f"  分诊：共 {d.get('total')} 条 → 阻塞 {lv.get('blocking', 0)} / "
                                  f"不影响 {lv.get('cosmetic', 0)} / 待确认 {lv.get('review', 0)}")
                        # 同类合并：新手不需要看 8 条一模一样的网格告警，只需要知道"有几条、要不要管"
                        groups: dict[tuple[str, str], int] = {}
                        for it in (d.get("items") or []):
                            key = (str(it.get("level")), str(it.get("rule")))
                            groups[key] = groups.get(key, 0) + 1
                        shown: set[tuple[str, str]] = set()
                        for it in (d.get("items") or []):
                            key = (str(it.get("level")), str(it.get("rule")))
                            if it.get("level") == "cosmetic":
                                if key in shown:
                                    continue
                                shown.add(key)
                                print(f"  [不影响] {it.get('rule')} ×{groups[key]}：{it.get('advice')}")
                            elif key not in shown:
                                shown.add(key)
                                obj = it.get("object") or ""
                                pin = f" 引脚 {it['pin']}" if it.get("pin") else ""
                                tag = "阻塞" if it.get("level") == "blocking" else "待确认"
                                print(f"  [{tag}] {it.get('rule')}{' ' + obj if obj else ''}{pin}：{it.get('advice')}")
                        if d.get("auto_fix") == "none":
                            print(f"  自动改图：未执行（{d.get('auto_fix_reason')}）")
                    else:
                        print(f"原理图 DRC 返回：{d}")
                # PCB 阶段摘要（pcb=True 的 lceda 生成才有）：布局/布线/覆铜/丝印/DRC/制造文件
                pcb = artifacts.get("pcb") if isinstance(artifacts.get("pcb"), dict) else None
                if pcb:
                    lay = pcb.get("layout") or {}
                    rt = pcb.get("routing") or {}
                    pour = pcb.get("pour") or {}
                    silk = pcb.get("silk") or {}
                    silk_items = silk.get("items") or []
                    # 统计口径：位号覆盖率（placed/compN），不是"items 里有没有 ok 字段"。
                    # 2026-12-09 之前按 `i.get('ok')` 统计，而新结构里 items 只在创建成功后
                    # 才入列、并没有 ok 字段，于是 19 条全建成却报「0/19」。
                    silk_note = f"位号 {silk.get('placed', 0)}/{silk.get('compN', 0)}"
                    if silk.get("pin1"):
                        silk_note += f" +1脚 {silk['pin1']}"
                    if silk.get("pin1Miss"):
                        silk_note += f"（{silk['pin1Miss']} 个未标）"
                    if silk.get("skipped"):
                        silk_note += f" · 跳过 {len(silk['skipped'])}"
                    mfg = pcb.get("mfg") or {}
                    drc_p = pcb.get("drc")
                    if pcb.get("verdict") == "SIMULATED":
                        print(f"PCB 阶段：模拟（mock 不做真实布局/布线）")
                    elif pcb.get("verdict") in ("PASS", "PASS_WITH_WARNING"):
                        # 判定看 blockers（真阻断），不看 count：同网铜相触与
                        # 盘中孔到自身焊盘的 0mil 是连接/设计如此，不是间距违规。
                        drc_ok = isinstance(drc_p, list) and all(
                            not (g.get("blockers") if isinstance(g.get("blockers"), (int, float))
                                 else g.get("count"))
                            for g in drc_p)
                        mfg_ok = sum(1 for k in ("gerber", "bom", "pnp") if (mfg.get(k) or {}).get("saved"))
                        lay_note = f"{pcb.get('copperLayers', 2)} 层" if pcb.get("copperLayers", 2) != 2 else "2 层"
                        rb = " · 覆铜已回滚（DRC 不清零，降级无覆铜）" if (pour.get("rolled_back")) else ""
                        # pouredCount 是"铜区域块数"不是面数：一层被走线切碎会产生多块，
                        # 所以面数要从 pouredLayers 去重算。2026-12-09 实测出现过 1/2 面。
                        _pl = [v for v in (pour.get("pouredLayers") or []) if v is not None]
                        _pn = len({int(v) for v in _pl}) if _pl else pour.get("pouredCount")
                        pour_note = (f"GND 覆铜 {_pn}/{pcb.get('copperLayers', 2)} 面"
                                     f"（{pour.get('pouredCount')} 块）")
                        # 「通过」不能含糊：缺地平面/覆铜回滚的板照样下单、照样通电，
                        # 但不该和完整板共用一个词。降级时在标题上直接标出来。
                        _q = pcb.get("quality") or {}
                        _deg = (_q.get("grade") == "DEGRADED") or (pcb.get("verdict") == "PASS_WITH_WARNING")
                        _head = "通过（降级）" if _deg else "通过"
                        print(f"PCB 阶段：{_head}（{lay_note}）—— 布局 {lay.get('state')}/{lay.get('progress')}%"
                              f" · 布线 {rt.get('done')}/{rt.get('total')} 网络"
                              f" · {pour_note}"
                              f" · 丝印 {silk_note}"
                              f" · DRC {'0 问题' if drc_ok else json.dumps(drc_p, ensure_ascii=False)[:80]}"
                              f" · 制造文件 {mfg_ok}/3{rb}")
                        _rbr = pcb.get("archive")
                        if isinstance(_rbr, dict) and not _rbr.get("skipped"):
                            _rbo = _rbr.get("ok")
                            if _rbo is False:
                                print("  · 工程包自检：未通过 —— "
                                      + "；".join(_rbr.get("issues") or []))
                            elif _rbo is True:
                                _ac = _rbr.get("actual") or {}
                                _ex = _rbr.get("expected") or {}
                                _bits = []
                                if _ex.get("pcb_components") is not None:
                                    _bits.append(f"PCB 器件 {_ac.get('pcb_components')}/{_ex['pcb_components']}")
                                if _ex.get("pcb_strings") is not None:
                                    _bits.append(f"丝印 {_ac.get('pcb_strings')}/{_ex['pcb_strings']}")
                                _bits.append(f"PCB 文档 {_ac.get('pcb_docs')} 个")
                                print("  · 工程包自检：通过（工程包里原理图与 PCB 都在；"
                                      + "、".join(_bits) + "）")
                            else:
                                print(f"  · 工程包自检：未判定（{_rbr.get('unknown') or '读不到工程包'}）")
                        # 结构约束：需求写了尺寸上限时把"上限 vs 实测"摆出来；
                        # 超限时 pcb.note 里已带"最小可行尺寸约 WxH"，这里不重复。
                        _sl = pcb.get("sizeLimit") or {}
                        if _sl.get("limitMm"):
                            _lim = "×".join(f"{v:g}" for v in _sl["limitMm"])
                            _act = "×".join(f"{v:g}" for v in (_sl.get("actualMm") or [])) or "—"
                            print(f"  · 结构约束：上限 {_lim}mm，实测 {_act}mm —— "
                                  + ("满足" if _sl.get("ok") else "超限（见下方说明）"))
                        # 覆铜锚点：底铜/内层没有 GND 连接点时整片铜是孤岛会被删光
                        # （2026-12-18 boost_v3/v7 缺面根因）。补了缝合过孔要当场说出来，
                        # 没补成也要说 —— 不能让人以为"底铜地平面"是原生灌出来的。
                        _anc = pour.get("anchor") or {}
                        if _anc.get("placed"):
                            _sp = _anc.get("spot") or {}
                            print(f"  · 覆铜锚点：底铜无 GND 连接点（缺连接层 {_anc.get('layersMissing')}），"
                                  f"已在 ({_sp.get('x')}, {_sp.get('y')}) 补 1 个 GND 缝合过孔"
                                  f"（净空 {_anc.get('clear')}mil）再灌铜")
                        elif _anc.get("needed"):
                            print(f"  · 覆铜锚点：底铜缺 GND 连接点，但找不到净空足够的落点"
                                  f"（最大净空 {_anc.get('bestClear')}mil，原因 {_anc.get('why')}），未补缝合孔")
                        # 「通过（降级）」只说了一半：为什么降级必须当场说清楚。
                        # 让人自己去翻 JSON 找 reasons，等于降级没发生。
                        if _deg:
                            _rt = _quality_reason_text(_q)
                            print(f"  · 质量降级：{_rt or '已标降级但没给出原因（异常：reasons 为空）'}")
                        # 固有项不是「错」，但必须印出来。不印就等于悄悄豁免：
                        # 交付板上那两条 0mil 一直都在，只是不该被判成阻断。
                        _inh = pcb.get("drcInherent")
                        if _inh:
                            _why = pcb.get("drcInherentWhy") or {}
                            _txt = "、".join(f"{k}×{v}" for k, v in _why.items())
                            print(f"  · DRC 固有项 {_inh} 条（不阻断）：{_txt}"
                                  " —— 逐条机械复核：两侧网络相同且带钻孔特征")
                        # 板框：尺寸 + 本体/槽到板边距离。G32 要求「板框不得压槽」，
                        # 这条只有在通过时也印出来，才能与 DRC 0 问题互为印证——
                        # 否则「板框压槽」和「板框没问题」在屏幕上长得一样。
                        _ol = pcb.get("outline") or {}
                        if _ol.get("sizeMm"):
                            _bc = _ol.get("bodyClearMil")
                            _gt = sum((g.get("tries") or 0) for g in (pcb.get("outlineGuard") or []))
                            print(f"  · 板框 {_ol['sizeMm'][0]}×{_ol['sizeMm'][1]}mm"
                                  f"（外扩 {_ol.get('marginMil', 0)}mil"
                                  + (f"；器件本体到板边 ≥ {_bc}mil" if _bc is not None else "")
                                  + (f"；DRC 复核外扩 {_gt} 次" if _gt else "；DRC 复核 0 扩")
                                  + ")")
                            _sk = _ol.get("bodiesSkipped") or []
                            if _sk:
                                print(f"    · 本体框跳过 {len(_sk)} 个："
                                      + "、".join(f"{x.get('ref')}（{x.get('why')}）" for x in _sk[:3]))
                        # 尺寸守门：目标、抽了几次、命没命中。
                        # 只印"板框 33.13×33.26"等于没说 —— 同一句需求本来就能跑出五个尺寸，
                        # 用户需要知道这次是"抽中了标称外形"还是"抽满了取个最接近的"。
                        _sg = pcb.get("sizeGate") or []
                        if _sg:
                            _s = _sg[-1]
                            _t = _s.get("target") or []
                            _tr = _s.get("tries") or []
                            _sizes = "、".join(
                                f"{x['sizeMm'][0]}×{x['sizeMm'][1]}"
                                for x in _tr if isinstance(x.get("sizeMm"), list) and len(x["sizeMm"]) == 2)
                            # 转置是否开放必须印出来：近方形目标不给转置，
                            # 这是"命中"含金量的分界线 —— 开放时 4.2% 的长边差也叫命中。
                            _asp = _s.get("targetAspectPct")
                            _swp = ("；已禁转置·近方形目标转置无意义"
                                    if _asp is not None and _asp < (_s.get("swapMinAspectPct") or 2.0)
                                    else ("；允许转置" if _asp is not None else ""))
                            # 锚点类型必须印：目标 33.13×32.89 与基线里某一跑的 33.13×33.26
                            # 不是同一个数，不标"中位"会让人以为目标抄错了。
                            _run = _s.get("run") or "-"
                            _basis = _s.get("basis")
                            if _basis == "median":
                                _src = f"中位，参考 {_run}"
                            elif _basis == "nominal-fallback":
                                _src = f"真实样本 {_run}（中位离群已回落）"
                            else:
                                _src = _run
                            print(f"  · 尺寸守门 目标 {_t[0]}×{_t[1]}mm"
                                  f"（同类基线 {_src}，n={_s.get('n') or '-'}，"
                                  f"容差 ±{_s.get('tolPct')}%"
                                  + (f"，目标长宽差 {_asp}%" if _asp is not None else "")
                                  + _swp + "）"
                                  + (f"；抽 {len(_tr)} 次命中" if _s.get("hit")
                                     else f"；抽 {len(_tr)} 次未命中，交付的是最后一块")
                                  + (f"：{_sizes}" if _sizes else ""))
                        elif _ol.get("sizeMm"):
                            # 没有同类基线 = 守门整个没启用（不是命中、也不是落空）。
                            # 以前这种情况一个字不印：2026-12-18 升压 7 跑板框面积 289.7~355.4mm²
                            # （±20%）而报告里看不出「没守过」—— 会让人误以为是守出来的。
                            print(f"  · 尺寸守门 未启用：这一类需求还没有同类基线（样本不足），"
                                  f"本次板框 {_ol['sizeMm'][0]}×{_ol['sizeMm'][1]}mm 不做横向比较"
                                  f"（同需求的板框面积会有波动）")
                        # 尺寸基准：不降级时也要印。只印「面积 1136mm²」没有参照系，
                        # 用户没法判断这块是不是偏大；同类中位数与偏离百分比才让人有数。
                        _qd = _q.get("detail") or {}
                        if _qd.get("areaMm2") and _qd.get("sizeMedianMm2"):
                            print(f"  · 尺寸基准：面积 {_qd['areaMm2']}mm²"
                                  f"，同类中位数 {_qd['sizeMedianMm2']}mm²"
                                  f"（n={_qd.get('sizeBaselineN')}），偏离 {_qd.get('sizeDevPct')}%")
                        # 布线代价：过孔数 + 走线总长。这块板同需求的 33 个 PASS 跑里，
                        # 过孔 10~36（3.6 倍）、走线 253~399mm（1.6 倍）—— 全都 PASS、
                        # 全都 quality=OK，数字没人摆出来就没人管。只报不判：阈值要同类基线。
                        _via, _tl = _qd.get("viaCount"), _qd.get("traceLenMm")
                        if _via or _tl:
                            _nets = (pcb.get("routing") or {}).get("total")
                            _pernet = (f"，均 {round(_tl / _nets, 1)}mm/网"
                                       if _tl and _nets else "")
                            print(f"  · 布线代价：过孔 {_via if _via else '—'} 个 · "
                                  f"走线 {_tl if _tl else '—'}mm{_pernet}"
                                  f"（不计入判定：阈值需同类基线）")
                        if pcb.get("note"):
                            print(f"  ! {pcb.get('note')}")
                        # 去耦重定位：配对、距离、跳过原因。只报「已优化」等于没证据，
                        # 所以逐对列出 cap→ic 和 pad-to-pad 实测值。
                        # 只报**交付那一轮**的去耦结果。报别的轮等于虚报：
                        # 实测 v3 第 1 轮挪了 2 颗但布线失败，交付的是第 2 轮（未挪）。
                        _d = pcb.get("decouplingChosen")
                        if pcb.get("decoupling") and not _d:
                            print(f"  去耦：交付的第 {pcb.get('decouplingRound')} 轮未做重定位"
                                  f"（前几轮做过但未布通，已停用）")
                        if _d:
                            _pairs = _d.get("pairs") or []
                            _sk = _d.get("skipped") or []
                            _mv = [p for p in _pairs if p.get("moved")]
                            _keep = [p for p in _pairs if p.get("moved") is False]
                            if _pairs:
                                # 「已达标」和「挪过」必须分开说：把没动的也报成"挪了"，
                                # 等于把"本来就对"算成"我改对了"，是虚报。
                                _head = f"去耦：{len(_mv)} 颗重定位"
                                if _keep:
                                    _head += f"，{len(_keep)} 颗已达标未动"
                                print(f"  {_head} —— " + "、".join(
                                    f"{p['cap']}→{p['ic']}({p['padGapMil']}mil"
                                    f"{'，已挪' if p.get('moved') else ''})"
                                    for p in _pairs))
                            else:
                                print(f"  去耦：0 颗可落位（候选 {_d.get('candidates')} 颗）")
                            for s in _sk[:4]:
                                print(f"    · {s.get('ref')} 跳过：{s.get('why')}")
                            if pcb.get("decouplingDisabled"):
                                print(f"  ! {pcb['decouplingDisabled']}")
                        wc = pcb.get("widthClasses") or {}
                        wv = pcb.get("widthVerify") or []
                        wg = pcb.get("widthGrid") or {}
                        if wc or wv:
                            _fmt_cls = lambda c: (
                                f"{c.get('name')} {'/'.join(str(x) for x in c['widths'])}mil"
                                if c.get("widths") else f"{c.get('name')} {c.get('width')}mil")
                            cls = " / ".join(f"{_fmt_cls(c)}×{c.get('count')}网"
                                             for c in (wc.get("classes") or []))
                            # 回读实测：电源轨最窄线宽必须 ≥15mil，信号 8~10mil
                            rails = set(wc.get("railNets") or [])
                            rail_w = [min(v["widths"]) for v in wv if v.get("net") in rails and v.get("widths")]
                            sig_w = [min(v["widths"]) for v in wv
                                     if v.get("net") not in rails and v.get("net") not in set(wc.get("gndNets") or [])
                                     and v.get("widths")]
                            print(f"  · 线宽分级：档位 {wc.get('profile') or '—'}"
                                  f"（{cls or '未分类'}）"
                                  f" · 回读实测 电源轨最窄 {min(rail_w) if rail_w else '—'}mil"
                                  f" / 信号最窄 {min(sig_w) if sig_w else '—'}mil")
                            # 吸附验收：长度加权（段数会被碎线带偏，一根主干和一段补线都算 1 段）
                            rows = [r for r in (wg.get("rows") or []) if r.get("lenMm")]
                            if rows:
                                top = rows[:5]
                                print("  · 线宽分布（按长度）："
                                      + " · ".join(f"{r['mil']}mil {r['pct']}%({r['lenMm']}mm)"
                                                   for r in top))
                                off = wg.get("offGridPct")
                                offw = wg.get("offGridWidths") or []
                                if off is None:
                                    pass
                                elif off <= 0.5:
                                    print(f"  · 吸附：偏离标准档 {off}%（{wg.get('offGridLenMm')}mm）"
                                          f" —— 全部落在 {'/'.join(str(g) for g in wg.get('gridMil') or [])}mil 网格上")
                                else:
                                    print(f"  ! 吸附：偏离标准档 {off}%（{wg.get('offGridLenMm')}mm），"
                                          f"非标准值 {', '.join(str(w) for w in offw)}mil"
                                          f"（引擎自造，非本流程声明）")
                            att = pcb.get("widthAttempts") or []
                            if len(att) > 1:
                                print(f"  · 线宽阶梯：共试 {len(att)} 档 —— "
                                      + " → ".join(f"{a.get('profile')}"
                                                   f"{'✓' if isinstance(a.get('drc'), list) and all(not (g.get('blockers') if isinstance(g.get('blockers'), (int, float)) else g.get('count')) for g in a['drc']) else '✗'}"
                                                   for a in att))
                        print(f"制造文件：{pcb.get('manufacturing_dir')}（gerber.zip / bom.xlsx / pnp.xlsx，嘉立创下单格式）")
                    else:
                        # 「未判定」不能印成「失败」：失败是板子验过、有毛病（去改板），
                        # 未判定是检查器压根没跑起来（去修环境）。混成一个词，
                        # 人就会拿一份空 blockers 当证据去查根本不存在的冲突。
                        if pcb.get("verdict") == "UNVERIFIED" or pcb.get("drcBlocked"):
                            print("PCB 阶段：未判定 —— DRC 检查器没跑起来，这块板未被检查")
                            print(f"  ! 原因：{pcb.get('drcBlocked') or '未记录'}")
                            print(f"  → {pcb.get('error') or '把编辑器窗口切到前台后单独重跑，切勿连续重试'}")
                        else:
                            print(f"PCB 阶段：失败 —— {pcb.get('error') or '详见产物 pcb_stage 结果'}")
                            _be = pcb.get("bestEffort") or {}
                            if _be.get("available"):
                                print(f"  · 最接近成功的一版：第 {_be.get('round')} 轮·{_be.get('profile')} 档"
                                      f"（DRC 剩 {_be.get('errCount')} 条）→ {_be.get('dir')}"
                                      f"（{_be.get('file_count')} 个制造文件，仅排查用、不可投板）")
                            else:
                                print(f"  · 未能导出最接近板图：{_be.get('reason') or '无可用布线轮次'}")
                            _diag = pcb.get("failureDiag") or {}
                            _bl = _diag.get("blockers") or []
                            if _bl:
                                print(f"  · 主要冲突（共 {len(_bl)} 条，完整见 pcb_failure.json）：")
                                for _b in _bl[:3]:
                                    _md, _sb = _b.get("minDistance"), _b.get("shouldBe")
                                    _gap = (f"（{_md if _md is not None else '—'}mil"
                                            f" / 要求 ≥{_sb if _sb is not None else '—'}mil）"
                                            if _md is not None or _sb is not None else "")
                                    print(f"    - [{_b.get('round')}轮·{_b.get('profile')}] {_b.get('obj')}"
                                          f"：{_b.get('obj1') or '—'} ↔ {_b.get('obj2') or '—'}{_gap}")
                            for _s in (_diag.get("suggestions") or [])[:3]:
                                print(f"  · 建议：{_s}")
                            if _diag.get("forcedFailForTest") or pcb.get("forcedFailForTest"):
                                print("  ! 本次为自测强制失败注入（[SELF-TEST]），不是真实板错")
                            print(f"  · 诊断文件：{(out / 'pcb_failure.json').resolve()}")
                        print("  原理图已正常交付；PCB 可重跑（不回滚原理图）")
        if artifacts and artifacts.get("unwired_refs"):
            print(f"  ! 有 {len(artifacts['unwired_refs'])} 颗器件没有任何网络规则，"
                  f"焊盘在 PCB 上无网络 = 功能缺失（不是「少接两根线」，"
                  f"DRC 与引脚校验都查不出来）：{', '.join(artifacts['unwired_refs'])}")
        _sp = artifacts.get("spice") if isinstance(artifacts, dict) else None
        if isinstance(_sp, dict) and not _sp.get("skipped"):
            _spo = _sp.get("ok")
            _spi = _sp.get("inputs") or {}
            _spm = _sp.get("measured") or {}
            if _spo is True:
                print(f"  · 电路仿真：通过 —— 输出 {_spm.get('vout_avg_v')}V"
                      f"（{_spm.get('vout_err_pct'):+}%，目标 {_spi.get('vout_target')}V）"
                      f" · 纹波 {_spm.get('ripple_mvpp')}mVpp"
                      f" · 电感峰值 {_spm.get('il_peak_a')}A（开关限流 4.7A）"
                      f" · 效率 {_spm.get('efficiency_pct')}%"
                      f" · fsw {_spi.get('fsw_khz')}kHz"
                      f"（MP1584 峰值电流模式行为模型，{_sp.get('ms')}ms）")
            elif _spo is False:
                print("  · 电路仿真：未通过 —— " + "；".join(_sp.get("issues") or []))
            else:
                print(f"  · 电路仿真：未判定（{_sp.get('unknown') or '无结果'}）")
        if backend_note:
            # 诊断类提示是多行的（换器件时给三条出路），逐行缩进才看得清
            first, *rest = str(backend_note).splitlines()
            print(f"后端提示：{first}")
            for line in rest:
                print(f"  {line}")

        # 结论放在最后一行：此前退出码只看 3~7 条电气规则，PCB 失败、DRC 没跑起来、
        # 器件悬空、需求做不了全都可以 exit 0 —— 给机器调用的产品里最不该有的缺陷。
        for line in delivery.format_lines(dv):
            print(line)

    # 退出码语义见 delivery.EXIT_BY_STATE：0 达成 / 1 有缺陷（改板）/ 3 未判定（修环境）。
    # 拒绝与用法错仍是 2（main 前面的分支返回）。
    return int(dv.get("exit") or 0)


if __name__ == "__main__":
    sys.exit(main())

"""EDA 后端适配层。

- MockBackend：离线可跑，产出结构化的模拟制造文件，用于测试与演示链路。
- LcedaBackend：驱动嘉立创EDA专业版内置 CLI（4.1.70+），真实创建工程、原理图，
  并把工件落盘到指定目录。所有命令以本机 `--help` 实际输出为准，不靠文档臆测。

设计原则：
1. 不静默降级。客户端缺失/版本不足时明确报错，绝不假装成功。
2. 不虚构产物。写到磁盘的文件内容由本工具计算，EDA 侧只负责建工程与落盘，
   返回值里如实标注每个环节的真实结果（包括失败原因）。
"""
from __future__ import annotations

import base64
import contextlib
import csv
import glob as _glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .archive_check import apply_archive_verdict, verify_project_archive
from .spice_check import simulate_mp1584
from .spec import DesignSpec
from .design import budget_plan

MIN_CLI_VERSION = (4, 1, 70)
RECOMMENDED_VERSION = (4, 1, 118)


def _nc_mark_enabled() -> bool:
    """悬空脚标 No-Connect 的开关（默认开；WISHCAST_NC_MARK=0 退回不打标，供对照实验）。"""
    return os.environ.get("WISHCAST_NC_MARK", "1") != "0"


def _progress(msg: str) -> None:
    """进度打到 **stderr**：`--json` 时 stdout 只能有那个 JSON 对象，进度行不能污染它。

    改之前 PCB 阶段 3~176 秒全程无输出（问题清单 E8）：用户以为卡死，中途 Ctrl-C 把
    已经跑了一大半的布局废掉。现在至少能看到"到了哪一步、已经跑了多久"。
    """
    try:
        print(f"  · {msg}", file=sys.stderr, flush=True)
    except Exception:
        pass


@contextlib.contextmanager
def _heartbeat(label: str, interval: float = 20.0):
    """长阻塞调用期间每 interval 秒报一次已用时间（后台线程，不阻塞主流程）。

    EDA 的 invoke 是一次性阻塞调用，中间拿不到任何进度事件；没法知道第几轮，
    但可以让人知道"还在跑、已经 N 秒"——这就够区分「慢」和「卡死」。
    """
    t0 = time.monotonic()
    done = threading.Event()

    def _tick():
        while not done.wait(interval):
            _progress(f"{label}进行中… 已 {time.monotonic() - t0:.0f}s")

    th = threading.Thread(target=_tick, daemon=True)
    th.start()
    try:
        yield
    finally:
        done.set()
        th.join(timeout=0.5)

# 自研布线器源码：纯函数，同时被 node 单测（tests/test_router.mjs）和 EDA 模板内联复用。
# 保持单文件，避免两份实现漂移。
_JS_DIR = Path(__file__).with_name("js")
_ROUTER_JS = (Path(__file__).with_name("router.js")).read_text(encoding="utf-8")
_INFER_JS = (Path(__file__).with_name("rules_infer.js")).read_text(encoding="utf-8")
_LAYOUT_JS = (Path(__file__).with_name("layout.js")).read_text(encoding="utf-8")
_REPAIR_JS = (_JS_DIR / "repair.js").read_text(encoding="utf-8")
_REPAIR_ONLY_JS = (_JS_DIR / "repair_only.js").read_text(encoding="utf-8")
_REVISE_STEP0_JS = (_JS_DIR / "revise_step0.js").read_text(encoding="utf-8")
_PCB_STAGE_JS = (_JS_DIR / "pcb_stage.js").read_text(encoding="utf-8")
_NC_JS = (_JS_DIR / "no_connect.js").read_text(encoding="utf-8")
_PCB_PREVIEW_JS = (_JS_DIR / "pcb_preview.js").read_text(encoding="utf-8")


def _render_js(template: str, cfg: dict, *, step0: str = "", repair_scope: str = "pc.items") -> str:
    """把 JS 模板里的占位符替换成实参。

    用显式占位符而不是"按源码文本 .replace()"：后者一旦有人改了 JS 的注释
    或缩进就会静默失效——增量改版会退化成全量重算，不报错、只是结果不对。
    这里替换完必须一个占位符都不剩，剩一个就说明模板与参数对不上，立刻报错。
    """
    out = (template
           .replace("%CONFIG%", json.dumps(cfg, ensure_ascii=False))
           .replace("%ROUTER%", _ROUTER_JS)
           .replace("%INFER%", _INFER_JS)
           .replace("%LAYOUT%", _LAYOUT_JS)
           .replace("%REPAIR%", _REPAIR_JS)
           .replace("%STEP0%", step0)
           .replace("%REPAIR_SCOPE%", repair_scope))
    # 只看模板本体声明的占位符是否都消失，不要在渲染产物上扫——
    # 数据里合法出现的百分号（如器件理由 "±2%RH"）会被误判成残留占位符。
    wanted = set(re.findall(r"%[A-Z][A-Z0-9_]*%", template))
    leftover = sorted(p for p in wanted if p in out)
    if leftover:
        raise BackendError(
            f"JS 模板占位符未替换：{leftover}（模板与参数不一致，请检查）")
    return out


def _render_pcb_js(template: str, subs: dict[str, str]) -> str:
    """PCB 阶段模板渲染。与 _render_js 同一铁律：占位符残留即报错，不静默。

    2026-12-08 23:00 修正一处误报：原来在**渲染产物**上扫 `%[A-Z][A-Z0-9_]*%?`，
    结果把器件选型理由里的 "±2%RH"（相对湿度）当成占位符，凡带 I2C 温湿度传感器的板型
    直接抛「模板占位符未替换：['%RH']」，artifacts 为 null、整块板子出不来。
    现在改为：只在**模板本体**取占位符集合，再核对每个都有实参、且渲染后确实消失。
    """
    wanted = set(re.findall(r"%[A-Z][A-Z0-9_]*%", template))
    missing = sorted(wanted - set(subs))
    if missing:
        raise BackendError(
            f"PCB 模板占位符缺少实参：{missing}（模板与参数不一致，请检查）")
    out = template
    for key, val in subs.items():
        out = out.replace(key, val)
    leftover = sorted(p for p in wanted if p in out)
    if leftover:
        raise BackendError(
            f"PCB 模板占位符未替换：{leftover}（模板与参数不一致，请检查）")
    return out


def _render_nc_js(template: str, cfg: dict) -> str:
    """悬空脚 NC 标记模板渲染：只有 %CONFIG% 一个占位符。

    不内联布线器/布局器/自愈（那些模板动辄 7 万字符），这里只带一份引脚清单，
    第二次 invoke 的负载小、也少一层互相牵连。同样铁律：占位符残留即报错。
    """
    wanted = set(re.findall(r"%[A-Z][A-Z0-9_]*%", template))
    unknown = sorted(wanted - {"%CONFIG%"})
    if unknown:
        raise BackendError(f"NC 模板含未知占位符：{unknown}")
    out = template.replace("%CONFIG%", json.dumps(cfg, ensure_ascii=False))
    if "%CONFIG%" in out:
        raise BackendError("NC 模板占位符未替换：%CONFIG%")
    return out


# DRC 规则分诊表（与模板内 RULE_CLASS 同一口径；模板在 EDA 侧判读，这里给 NC 复检复用）
_DRC_RULE_CLASS = {
    "NETOBJECTONGRID": {"level": "cosmetic",
                        "advice": "导线端点不在网格上，来自 EDA 自动布线自选的通道坐标；不影响电气连接，也不影响下单"},
    "SHOWFLOATING": {"level": "cosmetic",
                     "advice": "该网络没连到任何引脚，属自动布线残留；若整块板只有一个网络都没接上才需要查"},
    "CHECKFLOATPIN": {"level": "review",
                      "advice": "有引脚没接网络：确认是设计允许悬空（如频率设定脚），还是漏接"},
    "OBJECTOUTSIDESHEET": {"level": "blocking",
                           "advice": "元件或导线跑出图纸边界，必须调整布局"},
    "ATTRMATCHCODE": {"level": "review",
                      "advice": "器件标准化检查：元件属性与供应商编号不匹配（库侧提示，不是接线错误；"
                                "可在 EDA 里对器件执行「器件标准化」）"},
}


def _drc_summary(drc_list: Any) -> dict[str, Any]:
    """把 sch_Drc.check 的原始条目汇总成与模板 out.drc 同结构的字典。

    用于「打 NC 标记后复检 DRC」：第二次 invoke 只带回原始列表，分类口径必须与首次一致
    （同一张 _DRC_RULE_CLASS），否则会出现"同一块板两次 DRC 分级不同"的自相矛盾。
    """
    lst = list(drc_list or [])
    tally = {"fatalError": 0, "error": 0, "warn": 0, "other": 0}
    levels = {"blocking": 0, "cosmetic": 0, "review": 0}
    rules: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    for e in lst:
        e = e if isinstance(e, dict) else {}
        t = e.get("type") or "other"
        tally[t if t in tally else "other"] += 1
        rule = e.get("rule") or e.get("code") or "unknown"
        rules[rule] = rules.get(rule, 0) + 1
        k = _DRC_RULE_CLASS.get(rule) or {"level": "review", "advice": "未知规则，需人工确认"}
        level = "blocking" if t in ("fatalError", "error") else k["level"]
        levels[level] += 1
        if len(items) < 40:
            pr = ((e.get("primitives") or [{}])[0]) or {}
            items.append({
                "type": t, "rule": rule, "level": level,
                "object": pr.get("designator") or pr.get("name") or None,
                "pin": pr.get("name") if (pr.get("name") and pr.get("designator")) else None,
                "advice": k["advice"],
            })
    return {
        "drc": {
            "passed": tally["fatalError"] == 0 and tally["error"] == 0,
            "total": len(lst), "tally": tally, "levels": levels, "rules": rules,
            "items": items,
            "auto_fix": "none",
            "auto_fix_reason": "DRC 只判读；错接由 repair 阶段按网络删除后重建（--no-repair 可关）",
        },
        "raw": lst[:20],
    }


# ---------------------------------------------------------------------------
# 复核 + 自愈（生成链路与"修已有工程"链路共用同一份实现）
#   一旦写成两份就会漂移：生成时按 ref 找位号，修工程时按 designator 找元件，
#   两边判断"哪个引脚该接什么"的逻辑必须完全一致，否则同一条 bug 要修两遍。
#   调用方负责提供上下文（网表映射、引脚坐标、规则表），这里只管判断和动手。
# ---------------------------------------------------------------------------
# Electron 打包应用会对 NODE_OPTIONS 报一条无害告警，统一过滤，避免污染解析
_NOISE = re.compile(r"node_bindings\.cc")

CANDIDATE_EXES = [
    os.path.expandvars(r"%LCEDA_PRO_EXE%"),
    r"D:/jialichuang_lcedapro4.1.126/lceda-pro/lceda-pro.exe",
    r"C:/Program Files/LCEDA Pro/lceda-pro.exe",
    r"C:/Program Files/easyeda-pro/easyeda-pro.exe",
    os.path.expandvars(r"%LOCALAPPDATA%/Programs/lceda-pro/lceda-pro.exe"),
]

# 客户端允许用户装到任意盘，用通配兜底，避免硬编码单一版本号
SEARCH_GLOBS = [
    "D:/jialichuang_lcedapro*/lceda-pro/lceda-pro.exe",
    "D:/PCBruanjian/lceda-pro*/lceda-pro.exe",
    "D:/lceda*/lceda-pro.exe",
    "C:/Program Files/*/lceda-pro.exe",
    "C:/Program Files (x86)/*/lceda-pro.exe",
]


class BackendError(RuntimeError):
    """后端不可用或调用失败。"""


def _clean(text: str) -> str:
    return "\n".join(ln for ln in (text or "").splitlines() if not _NOISE.search(ln))


class MockBackend:
    """离线后端：不依赖 EDA 客户端，产出可校验的结构化文件。"""

    name = "mock"

    def available(self) -> tuple[bool, str]:
        return True, "mock 后端始终可用（离线模拟，不生成真实 Gerber）"

    def generate(self, spec: DesignSpec, bom: list[dict[str, Any]], out_dir: Path,
                 **_kw: Any) -> dict[str, Any]:
        out_dir.mkdir(parents=True, exist_ok=True)
        mfg = out_dir / "manufacturing"
        mfg.mkdir(exist_ok=True)

        netlist = ["# 模拟网表（mock 后端，仅用于链路验证）", f"# project: {spec.title}"]
        for item in bom:
            netlist.append(f"COMP {item['ref']} {item['value']} {item['package']}")
        netlist.append("NET VCC U1.8 C1.1")
        netlist.append("NET GND U1.1 C1.2")
        (mfg / "netlist.net").write_text("\n".join(netlist) + "\n", encoding="utf-8")

        layers = ["F_Cu", "B_Cu", "F_Mask", "B_Mask", "F_Silkscreen", "Edge_Cuts"]
        for layer in layers:
            (mfg / f"{layer}.gbr").write_text(f"# simulated {layer}\n", encoding="utf-8")

        (mfg / "drill.txt").write_text("# simulated drill\n", encoding="utf-8")
        (mfg / "pick_and_place.csv").write_text(
            "ref,value,package,x_mm,y_mm\n" + "\n".join(
                f"{b['ref']},{b['value']},{b['package']},0,0" for b in bom
            ) + "\n", encoding="utf-8")

        svg = self._board_svg(spec, len(bom))
        (out_dir / "board_preview.svg").write_text(svg, encoding="utf-8")

        return {
            "backend": "mock",
            "simulated": True,
            "netlist": str(mfg / "netlist.net"),
            "gerber_dir": str(mfg),
            "gerber_layers": layers,
            "board_preview": str(out_dir / "board_preview.svg"),
            # PCB 阶段契约对齐：mock 不真跑布局/布线/覆铜，只声明结构与真实链路一致
            "pcb": {
                "verdict": "SIMULATED",
                "note": "mock 后端不做真实 PCB 布局/布线/覆铜；真实链路见 lceda 后端 pcb 字段",
            },
            "note": "mock 后端产物仅用于验证数据链路，不可直接投产。",
        }

    def revise_existing(self, project_uuid: str | None, bom: list[dict[str, Any]],
                        out_dir: Path, revision: dict[str, Any],
                        repair: bool = True) -> dict[str, Any]:
        """Mock 的增量改版：只产出变更报告，证明数据链路正确。"""
        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        sub = revision.get("subgraph") or {}
        report = {
            "backend": "mock",
            "simulated": True,
            "kind": "revision",
            "verdict": revision.get("verdict"),
            "project_uuid": project_uuid,
            "changed_refs": sub.get("changed_refs") or [],
            "reused_refs": sub.get("preserved_refs") or [],
            "affected_refs": sub.get("affected_refs") or [],
            "affected_nets": sub.get("affected_nets") or [],
            "reuse_ratio": sub.get("reuse_ratio"),
            "note": "mock 后端只验证增量规划与产物，未在真实工程上改图。",
        }
        (out_dir / "revision_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report

    @staticmethod
    def _board_svg(spec: DesignSpec, parts: int) -> str:
        w, h = 90, 60
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="360" height="240" '
            f'viewBox="0 0 {w} {h}">'
            f'<rect x="2" y="2" width="{w-4}" height="{h-4}" rx="3" '
            f'fill="#0b6b3a" stroke="#f5c542" stroke-width="0.8"/>'
            f'<text x="{w/2}" y="8" font-size="3" fill="#fff" text-anchor="middle">'
            f'{spec.board_type}</text>'
            f'<text x="{w/2}" y="{h-6}" font-size="2.4" fill="#d9f2e3" text-anchor="middle">'
            f'{parts} parts · simulated layout</text>'
            '</svg>'
        )


# --------------------------------------------------------------------------
# LcedaBackend：真实驱动 EDA 客户端
# --------------------------------------------------------------------------

# invoke 的源码在编辑器命令空间里执行；返回值原样回报。
# 每一步都单独 try，任何一个环节失败都保留已完成步骤，便于定位。
# ---------------------------------------------------------------------------
# "修已有工程"链路：不生成新板，只打开一个已存在的工程，按同一套规则复核并把错接救回来。
# 与生成链路的区别只有"对象从哪来"：这边从工程里读元件几何与网表，那边从放置返回值拿。
# 复核与自愈本身走 _REPAIR_JS，同一份实现。
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 增量改版（G14）：在已有工程上只替换变化元件、只重建受影响网络。
# 复用「修已有工程」模板的全部复核/自愈实现，只在读网表之前插入一个替换阶段，
# 并把自愈限制在 affectedNets 之内——否则改一个 FB 电阻会把整板都重画一遍。
# ---------------------------------------------------------------------------
_JS_TEMPLATE = r"""const CFG = %CONFIG%;

const out = { steps: [], stage: 'init' };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
// 接口返回值可能是 {ok, value} 信封，也可能直接是值；统一在这里剥一层
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;

// === 自研布线器（源码见 wishcast/router.js，与 node 单测共用同一份实现）===
%ROUTER%

// === 规则推断层（模板认不出的主芯片，按引脚签名 + 库拓扑字段推断）===
%INFER%

// === 原理图布局装箱（源码见 wishcast/layout.js，与 tests/test_layout.mjs 共用）===
%LAYOUT%

// === 复核 + 自愈（与"修已有工程"链路共用同一份实现）===
%REPAIR%

// 刚打开的无界面会话里，用户上下文可能尚未就绪（createProject 会读 username）。
// 判据必须是 getUserInfo().username，**不能**用 getAllProjectsUuid：
//   未登录时 getAllProjectsUuid 也正常返回空数组，预热会假成功，
//   然后 createProject 抛 "Cannot read properties of undefined (reading 'username')"，
//   把"没登录"伪装成"代码 bug"（实测耗时数轮排查）。
// 另：getUserInfo 是同步接口且未登录时返回 {} 而非抛错，所以必须显式判字段。
out.stage = 'warmup';
let warmed = false;
for (let i = 0; i < 30; i++) {
  try {
    const u = eda.sys_Environment.getUserInfo() || {};
    out.warmupUser = u.username || null;
    await eda.dmt_Project.getAllProjectsUuid().catch(() => null);
    if (out.warmupUser) { warmed = true; out.warmupAttempts = i + 1; break; }
  } catch (e) {
    out.warmupLastErr = String((e && e.message) || e).slice(0, 150);
  }
  await sleep(800);
}
out.warmed = warmed;
if (!warmed) {
  out.error = 'EDA 客户端未登录：无界面会话里 getUserInfo() 始终没有 username（返回 {} 而非报错）。'
            + '请在 EDA 客户端登录后再跑，否则 createProject 会报 reading username 失败的天书。';
  return out;
}

// 创建工程：上下文未就绪时的报错是瞬态的，重试而非直接失败。
out.stage = 'createProject';
let uuid = null; let createErr = null;
for (let i = 0; i < 20; i++) {
  try {
    uuid = await eda.dmt_Project.createProject(CFG.name, undefined, undefined, undefined, CFG.desc);
    if (uuid) { out.createAttempts = i + 1; break; }
  } catch (e) {
    createErr = String((e && e.message) || e).slice(0, 200);
    await sleep(1000);
  }
}
out.projectUuid = (uuid === undefined || uuid === null) ? null : String(uuid);
if (!out.projectUuid) { out.error = 'createProject 重试后仍失败：' + (createErr || '返回 undefined'); return out; }
out.steps.push('createProject');

// 实测约束：saveFileToFileSystem 的允许范围随"是否已打开工程"变化。
// 未打开工程时可写任意用户目录（D 盘可用，C 盘文档目录被拒）；
// 一旦 openProject，写入范围收窄到工程工作区，外部目录返回 false。
// 因此工件落盘必须排在建工程之前。
out.stage = 'writeArtifacts';
const written = [];
try { await eda.sys_FileSystem.createDirectoryInFileSystem(CFG.outDir); }
catch (e) { out.mkdirErr = String((e && e.message) || e).slice(0, 200); }
for (const f of CFG.files) {
  try {
    const blob = new Blob([f.text], { type: 'text/plain;charset=utf-8' });
    const ok = await eda.sys_FileSystem.saveFileToFileSystem(CFG.outDir + '/', blob, f.name);
    written.push({ name: f.name, bytes: f.text.length, ok: ok === true });
  } catch (e) {
    written.push({ name: f.name, ok: false, err: String((e && e.message) || e).slice(0, 200) });
  }
}
out.written = written;
if (written.some((w) => w.ok)) out.steps.push('writeArtifacts');

try {
  out.stage = 'openProject';
  out.opened = await eda.dmt_Project.openProject(out.projectUuid);
  out.ready = await eda.dmt_Project.waitForReady();
  out.steps.push('openProject');

  out.stage = 'findSchematic';
  // 工程创建后原理图是异步出现的：立即查通常返回空数组，必须轮询。
  let schList = [];
  for (let i = 0; i < 18; i++) {
    try {
      const si = await eda.dmt_Schematic.getAllSchematicsInfo();
      if (si && si.length) { schList = si; out.schPollCount = i + 1; break; }
    } catch (e) { out.schPollErr = String((e && e.message) || e).slice(0, 150); }
    await sleep(700);
  }
  if (!schList.length) { out.error = '工程内没有可用原理图'; out.stage = 'findSchematic'; return out; }
  const sch0 = schList[0];
  const page0 = (sch0.page && sch0.page[0]) || null;
  out.schematicUuid = sch0.uuid || null;
  out.schematicName = sch0.name || null;
  out.pageName = page0 ? page0.name : null;
  out.pageUuid = page0 ? page0.uuid : null;
  out.steps.push('findSchematic');

  // 实测：放置类 API 要求目标图页已激活。openDocument 必须传「图页 UUID」而不是原理图 UUID；
  // splitScreenId 取自 getSplitScreenTree().id（headless 下为 editor-window-main）。
  out.stage = 'openPage';
  try {
    const tree = await eda.dmt_EditorControl.getSplitScreenTree();
    out.splitScreenId = (tree && tree.id) || null;
    if (out.pageUuid && out.splitScreenId) {
      out.openRet = await eda.dmt_EditorControl.openDocument(out.pageUuid, out.splitScreenId);
      out.docReady = await eda.dmt_EditorControl.waitForDocumentReady(out.pageUuid, 25000);
      out.steps.push('openPage');
    }
  } catch (e) { out.openPageErr = String((e && e.message) || e).slice(0, 200); }

  // --- 器件定位：立创编号 > 料号 > 值+封装+耐压 > 名称模糊 -------------------
  // 实测（v4.1.126）库里 search 的排序对选型极不友好：搜 "5.1k" 前 50 条全是通孔大功率电阻，
  // 搜 "10k" 会命中 BGA 芯片，搜 "LED" 会命中数码管。只靠名字+封装二次筛选只能"尽量对"。
  // 立创 C 编号是唯一标识，按编号取件才是确定性的；getByLcscIds 官方明确说明不依赖库索引
  // 就绪状态，正好绕开冷启动。无编号时退到 JLC 料号（0402WGF6202TCE 这类精确词可唯一命中），
  // 再退「值+封装+耐压」三重约束，最后才用名称模糊并如实标注 pkg_matched=false。
  const normCode = (s) => String(s || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
  const normVal = (s) => String(s || '').toUpperCase().replace(/Ω|OHM/g, '').replace(/\s/g, '');
  const parseVolt = (s) => {
    const m = String(s || '').match(/([0-9]+(?:\.[0-9]+)?)\s*V/i);
    return m ? parseFloat(m[1]) : null;
  };
  // 很多贴片电容把耐压编进料号（C1206X5R107K6R3NT 的 6R3 就是 6.3V）。
  // 属性里没标耐压时用它兜底，否则 6.3V 的件会被当成"耐压未知"放过，放到 12V 轨上是真会炸。
  const voltFromName = (s) => {
    const t = String(s || '').toUpperCase();
    let m = t.match(/(^|[^0-9])([0-9]{1,2})R([0-9])(?![0-9])/);
    if (m) {
      const v = parseFloat(m[2] + '.' + m[3]);
      if (v >= 1 && v <= 100) return v;
    }
    m = t.match(/(^|[^0-9])([0-9]{1,3}(?:\.[0-9]+)?)V(?![A-Z0-9])/);
    if (m) {
      const v = parseFloat(m[2]);
      if (v >= 1 && v <= 100) return v;
    }
    return null;
  };
  const devProps = (x) => {
    const op = (x && x.otherProperty) || {};
    const declared = parseVolt(op['Voltage Rating']);
    return {
      lcsc: x.supplierId || op['Supplier Part'] || null,
      val: op['Value'] || null,
      fp: op['Supplier Footprint'] || x.footprintName || '',
      volt: declared !== null ? declared : voltFromName(x.name),
      volt_declared: declared !== null,
      cls: op['JLCPCB Part Class'] || null,
      // 符号 UUID：布局要按 lib_Symbol.getGeometry(symbol).fullBBox 的真实占位装箱
      symbol: op['Symbol'] || x.symbolUuid || null,
    };
  };
  // THT / SMD / MODULE 是通用描述，不做封装过滤
  const PKG_ALIAS = { 'CD54': ['5X5'], 'CD75': ['7X7'], 'CD43': ['4X4'] };
  const expectPkg = (p) => {
    const raw = String(p || '').toUpperCase();
    if (['', 'THT', 'SMD', 'MODULE'].indexOf(raw) >= 0) return [];
    // CD54 是功率电感的口头叫法，库里写作 "SMD,5x5mm"，归一到同一组可接受写法
    return [normCode(raw)].concat(PKG_ALIAS[raw] || []).map(normCode);
  };
  const fpOk = (props, wants) => {
    if (!wants || !wants.length) return true;
    const fp = normCode(props.fp);
    return wants.some((w) => w && fp.indexOf(w) >= 0);
  };
  // strict=true 时不允许"库里没写值"蒙混过关：值+封装检索阶段必须能读出 Value 才算数，
  // 否则会抓到名字就叫 "0402" 的伪编号件（实测：C99 开头的社区编号封装写成 R0402）
  const valOk = (props, want, strict) => {
    if (!want) return true;
    if (props.val === null || props.val === undefined) return !strict;
    return normVal(props.val) === normVal(want);
  };
  // 耐压是硬约束：库里没标耐压时放行并如实记录，标了就必须够
  const voltOk = (props, minV) => !minV || props.volt === null || props.volt + 0.001 >= Number(minV);

  const searchRetry = async (kw, size, pages) => {
    for (let k = 0; k < 20; k++) {
      try {
        const all = [];
        for (let pg = 1; pg <= (pages || 1); pg++) {
          const r = peelVal(await eda.lib_Device.search(kw, libUuid, undefined, undefined, size || 20, pg));
          const arr = Array.isArray(r) ? r : (r && r.list) || [];
          if (!arr.length) break;
          all.push(...arr);
        }
        if (all.length) return all;
      } catch (e) { out.lastSearchErr = String((e && e.message) || e).slice(0, 120); }
      await sleep(600);
    }
    return [];
  };

  // 名称模糊时的候选优选（仅作最后兜底）
  const pickBest = (arr, key, pkg) => {
    const k = String(key).toUpperCase();
    const want = expectPkg(pkg);
    const nameOf = (x) => String(x.name || '').toUpperCase();
    const fpHas = (x) => fpOk(devProps(x), want);
    // 只有真的给了封装约束，"封装匹配"才成立。MODULE/THT/SMD 是通用描述，
    // expectPkg 返回 []，而 fpOk 对空约束恒真；旧写法第三档 `if (fpHas(x)) return`
    // 于是在无约束时直接拿搜索结果第一条，还标 pkgOk:true —— 实测把 0.96 寸 OLED
    // 配成一颗 SIP-2P 的 LED，且这个假阳性一路传到了 placed 记录里，全程不报错。
    const hasPkg = want.length > 0;
    if (hasPkg) {
      for (const x of arr) { if (nameOf(x) === k && fpHas(x)) return { dev: x, pkgOk: true }; }
      for (const x of arr) { if (nameOf(x).indexOf(k) === 0 && fpHas(x)) return { dev: x, pkgOk: true }; }
      for (const x of arr) { if (fpHas(x)) return { dev: x, pkgOk: true }; }
    }
    for (const x of arr) { if (nameOf(x) === k) return { dev: x, pkgOk: hasPkg }; }
    for (const x of arr) { if (nameOf(x).indexOf(k) === 0) return { dev: x, pkgOk: hasPkg }; }
    return { dev: arr[0], pkgOk: false };
  };

  out.stage = 'placeComponents';
  let libUuid = null;
  try { libUuid = await eda.lib_LibrariesList.getSystemLibraryUuid(); }
  catch (e) { out.libErr = String((e && e.message) || e).slice(0, 150); }

  const resolveDevice = async (d) => {
    const wantPkg = expectPkg(d.pkg);
    // 1) 立创编号
    if (d.lcsc) {
      try {
        const r = peelVal(await eda.lib_Device.getByLcscIds([d.lcsc], libUuid, true));
        const arr = Array.isArray(r) ? r : (r && (r.list || r.devices)) || [];
        if (arr.length) {
          const props = devProps(arr[0]);
          if (props.lcsc && props.lcsc !== d.lcsc) {
            out.lcscMismatch = (out.lcscMismatch || []).concat([d.ref + ':' + d.lcsc + '->' + props.lcsc]);
          }
          // 编号命中的器件仍要过一遍值/耐压校验，编号对但参数不合规要拦下来
          if (valOk(props, d.value) && voltOk(props, d.minV)) {
            return { dev: arr[0], route: 'lcsc', props };
          }
          out.lcscParamMiss = (out.lcscParamMiss || []).concat([
            d.ref + ':' + d.lcsc + '(val=' + props.val + ',volt=' + props.volt + ')']);
        }
      } catch (e) {
        out.lcscErr = (out.lcscErr || '') + d.lcsc + ':' + String((e && e.message) || e).slice(0, 80) + ' ';
      }
    }
    // 2) JLC 料号（阻值 -> 料号 可确定性推导，覆盖任意动态阻值）
    if (d.pin) {
      const arr = await searchRetry(d.pin, 10, 1);
      const hit = arr.find((x) => String(x.name || '').toUpperCase() === String(d.pin).toUpperCase());
      if (hit) {
        const props = devProps(hit);
        if (fpOk(props, wantPkg) && valOk(props, d.value)) {
          return { dev: hit, route: 'partNumber', props };
        }
      }
    }
    // 3) 值 + 封装 + 耐压 三重约束（电容没有规律料号，走这条）
    if (d.value) {
      const arr = await searchRetry(String(d.value) + (d.pkg ? ' ' + d.pkg : ''), 50, 2);
      const good = arr.filter((x) => {
        const p = devProps(x);
        return fpOk(p, wantPkg) && valOk(p, d.value, true) && voltOk(p, d.minV);
      });
      if (good.length) {
        // 结果排序必须可复现：基础库件优先（贴片免费、成本低），同档按编号升序定序。
        // 否则同样的需求两次运行可能选到不同 C 编号，BOM 不可复现。
        const lcscNum = (x) => {
          const p = devProps(x);
          const m = String(p.lcsc || '').match(/C(\d+)/);
          return m ? parseInt(m[1], 10) : 1e15;
        };
        good.sort((a, b) => {
          const ba = devProps(a).cls === 'Basic Part' ? 0 : 1;
          const bb = devProps(b).cls === 'Basic Part' ? 0 : 1;
          return ba !== bb ? ba - bb : lcscNum(a) - lcscNum(b);
        });
        return { dev: good[0], route: 'value+package', props: devProps(good[0]) };
      }
    }
    // 4) 名称模糊兜底
    // 模块类直接拒绝：这里的兜底只有"名字像"，没有可靠的封装/值约束（见 pickBest 注释）。
    // 与其配成一颗不相关的件并一路走到投板，不如在放置前就停住、说清缺什么。
    if (d.noFuzzy) {
      out.noFuzzyRefused = (out.noFuzzyRefused || []).concat([d.ref]);
      return { dev: null, route: 'no-fuzzy-refused', props: null };
    }
    for (const kw of [d.key, d.part].filter(Boolean)) {
      const arr = await searchRetry(kw, 20, 3);
      if (arr.length) {
        const pk = pickBest(arr, kw, d.pkg);
        if (pk.dev) return { dev: pk.dev, route: 'keyword', props: devProps(pk.dev), pkgOk: pk.pkgOk };
      }
    }
    return { dev: null, route: null, props: null };
  };

  const base = { projectId: out.projectUuid, schematicName: out.schematicName, pageName: out.pageName };
  const placed = [];

  // === 阶段 1：解析器件 + 取符号几何 ===
  // 为什么要先取几何：固定 4 列布局（270 宽 × 160 高）对宽体符号是失效的。
  // 实测 STM32F103C8T6 的符号包围盒是 170×250，比行高还高 90 单位，放在 y=110 时
  // 上沿直接跑到 y=-15，DRC 判 OBJECTOUTSIDESHEET；OLED 模块、Type-C 16P 同理。
  // 只有拿到 lib_Symbol.getGeometry 的 fullBBox 才能按真实占位装箱。
  out.stage = 'resolveSymbols';
  const pending = [];
  for (const d of (CFG.devices || [])) {
    if (!out.docReady) { placed.push({ ref: d.ref, key: d.key, ok: false, err: '图页未就绪，跳过放置' }); continue; }
    const res = await resolveDevice(d);
    if (!res.dev) {
      placed.push({ ref: d.ref, key: d.key, ok: false,
        err: res.route === 'no-fuzzy-refused'
          ? '模块类无预置立创编号，已拒绝模糊兜底（请指定编号或改用排针）'
          : '库里没有匹配器件（编号/料号/值+封装均未命中）' });
      continue;
    }
    const symUuid = (res.props && res.props.symbol) || null;
    let geo = null;
    if (symUuid) {
      try {
        geo = peelVal(await eda.lib_Symbol.getGeometry(symUuid, res.dev.libraryUuid || libUuid));
      } catch (e) { out.symbolGeoErr = (out.symbolGeoErr || '') + d.ref + ' ' + String((e && e.message) || e).slice(0, 60) + '; '; }
    }
    // 功率芯片自动摆向（layout.js pickRot）：库符号里 SW 在左、IN/VIN 在右的
    // 功率芯片（MP1584/MT3608 实测）与"左进右出"信号流排布反向，转 180° 后
    // 输入脚朝左、SW 脚朝右，SW 四脚干线不必再绕过芯片一圈。
    // （2026-12-20 启用：配合 D1 排在 L1 前给 VOUT 让出干线端外通道 + 多脚信号网
    //   按脚数多者优先布线，SW 四脚在旋转后稳定走 T 形干线，不再退化。）
    if (!d.rot && geo && Array.isArray(geo.pins)) {
      const autoRot = WISHCAST_LAYOUT.pickRot(geo.pins);
      if (autoRot) d.rot = autoRot;
    }
    // 旋转 180°（输入连接器 / 功率芯片）：符号几何是未旋转的库坐标，这里同步做 180° 变换
    // （坐标取反、包围盒 min/max 互换、出脚边 left↔right/top↔bottom），保证装箱与避障
    // 用的始终是旋转后的真实占位；放置后的引脚绝对坐标由 sch_SourcePrimitiveComponent.get
    // 实测返回，布线器天然拿到正确几何。
    if (d.rot === 180 && geo) {
      if (Array.isArray(geo.pins)) {
        const flipSide = (s) => (s === 'left' ? 'right' : s === 'right' ? 'left'
                               : s === 'top' ? 'bottom' : s === 'bottom' ? 'top' : s);
        geo.pins = geo.pins.map((p) => Object.assign({}, p, {
          x: -p.x, y: -p.y, side: p.side ? flipSide(p.side) : p.side }));
      }
      const flip = (b) => (b ? { minX: -b.maxX, maxX: -b.minX, minY: -b.maxY, maxY: -b.minY } : b);
      geo.fullBBox = flip(geo.fullBBox);
      geo.bodyBBox = flip(geo.bodyBBox);
    }
    const fb = geo && geo.fullBBox;
    const bb = geo && geo.bodyBBox;
    // 取不到几何就按 160×100 保守估计，宁可多占地方也不要叠在一起
    const w = fb ? (fb.maxX - fb.minX) : 160;
    const h = fb ? (fb.maxY - fb.minY) : 100;
    pending.push({
      d, res,
      // 推断层要用真实引脚名判功能（SW/FB/BST/GND…），几何这边顺手带出来
      pins: (geo && Array.isArray(geo.pins)) ? geo.pins : [],
      w, h,
      minX: fb ? fb.minX : -w / 2,
      minY: fb ? fb.minY : -h / 2,
      body: bb ? { dx1: bb.minX, dy1: bb.minY, dx2: bb.maxX, dy2: bb.maxY } : null,
      full: fb ? { dx1: fb.minX, dy1: fb.minY, dx2: fb.maxX, dy2: fb.maxY } : null,
      hasGeo: !!fb,
    });
  }
  out.symbolsResolved = pending.filter((p) => p.hasGeo).length;
  out.symbolsTotal = pending.length;

  // === 规则推断（模板认不出主芯片时）===
  // 放在放置元件之前：推断不出来就直接停下，不留一个"元件放好但一条线没有"的工程。
  // 证据 = 真实引脚名（getGeometry().pins）+ 立创库拓扑字段（Function/Topology/Description）。
  if (CFG.infer && CFG.infer.enabled && !((CFG.netRules || []).length)) {
    out.stage = 'inferRules';
    const metas = [];
    for (const it of pending) {
      const op = (it.res.dev && it.res.dev.otherProperty) || {};
      metas.push({
        ref: String(it.d.ref || ''),
        part: String(it.d.part || ''),
        desc: String(op['Description'] || ''),
        function: String(op['Function'] || ''),
        topology: String(op['Topology'] || ''),
        partName: String(op['LCSC Part Name'] || ''),
        name: String((it.res.dev && it.res.dev.name) || ''),
        pins: (it.pins || []).map((q) => ({
          pinNumber: String(q.pinNumber), pinName: String(q.pinName || ''),
        })),
      });
    }
    let ir = null;
    try {
      ir = WISHCAST_INFER.infer(metas, { topology: (CFG.infer && CFG.infer.topology) || null });
    } catch (e) { out.inferErr = errStr(e); }
    if (!ir) {
      out.error = '规则推断过程抛错：' + (out.inferErr || '未知');
      return out;
    }
    out.inferReport = ir.decisions || [];
    out.inferOrphans = ir.orphans || [];
    out.inferGaps = (ir.gaps || []).slice(0, 30);
    out.inferredRules = (ir.rules || []).length;
    if (!ir.ok) {
      // 不猜：把"缺什么证据"讲清楚，交给用户 --topology 或换回模板型号
      // 提示语本身已经讲了怎么处理，这里不再叠一句重复的
      out.error = '规则推断失败（未放置任何元件）：' + (ir.gaps || []).join('；');
      out.stage = 'inferRules';
      return out;
    }
    // 覆盖式写入：后面 injectNetlist 读的就是 CFG.netRules
    CFG.netRules = ir.rules;
    out.steps.push('inferRules');
  }

  // === 阶段 2：按真实尺寸装箱（功能分组版） ===
  // 观感优化（2026-12-06）：元件先按功能组聚拢（0 输入接口+CC 下拉 -> 1 主芯片及周边
  // -> 2 去耦稳压 -> 3 输出连接器），组内紧凑、组间留白，整块内容在图纸可用区内居中。
  // 电气不变：摆位只影响观感，连线仍由 router.js 按引脚实测坐标生成，网表照旧。
  // 装箱算法本身在 wishcast/layout.js（纯函数，node 可单测，改间距不用真机看图）。
  const PG = CFG.page || { w: 1169, h: 826 };
  const snapG = CFG.grid || 5;
  const grpOf = (d) => (d.grp === undefined ? 1 : (Number(d.grp) || 0));
  const lay = WISHCAST_LAYOUT.pack(
    pending.map((it) => ({ ref: it.d.ref, grp: grpOf(it.d), w: it.w, h: it.h,
                           minX: it.minX, minY: it.minY })),
    PG, { grid: snapG,
          // 附属行（反馈/补偿/去耦）左端跟随首行主芯片左缘，不再被逐行居中甩到
          // 图纸另一侧（见 layout.js anchorRows）
          anchorRows: CFG.anchorRows === true,
          gapY: CFG.gapY || undefined,
          // 左下角设计说明区（x≈70..400, y≈82..245）不能被元件压住：
          // 给 pack 一个避让矩形，整块内容必要时上移，观感上说明文字始终独立可读
          reserve: CFG.sheet ? [{ x1: 40, y1: 40, x2: 420, y2: 255 }] : [] });
  for (let li = 0; li < pending.length; li++) {
    pending[li].x = lay.items[li].x;
    pending[li].y = lay.items[li].y;
    pending[li].box = lay.items[li].box;
  }
  out.layout = {
    items: pending.map((p) => ({ ref: p.d.ref, grp: grpOf(p.d), w: Math.round(p.w), h: Math.round(p.h),
                                  x: p.x, y: p.y, box: p.box, geo: p.hasGeo })),
    groups: lay.groups,
    rowsBottom: lay.rowsBottom,
    centered: lay.centered,
    page: PG,
    warn: lay.warn,
  };
  if (lay.warn.length) out.layoutWarn = lay.warn;

  // === 阶段 3：落图 ===
  out.stage = 'placeComponents';
  for (const it of pending) {
    const d = it.d, res = it.res, p = res.props;
    const pkgMatched = (res.pkgOk !== undefined) ? res.pkgOk : fpOk(p, expectPkg(d.pkg));
    try {
      // designator 传我们的设计位号：否则 EDA 按自己的规则重排（电感 L1 被编成 U2、
      // 电容 C_OUT 被编成 C2），后面的"期望网络"就只能靠 desigOf 这张映射表去追。
      // 实测 add 支持指定位号（ISCH_SourcePrimitiveComponentAddOptions.designator），
      // 指定位号后 ref == designator，修已有工程时也能直接对上规则。
      const r = await eda.sch_SourcePrimitiveComponent.add(Object.assign({}, base, {
        libraryUuid: res.dev.libraryUuid || libUuid, name: res.dev.name,
        x: it.x, y: it.y, designator: d.ref,
        rotation: d.rot || 0,
      }));
      const v = (r && r.value) || {};
      placed.push({
        ref: d.ref, key: d.key, route: res.route, device: res.dev.name || null,
        lcsc: p.lcsc, value_expected: d.value || null, value_found: p.val,
        footprint: p.fp || null, part_class: p.cls, voltage: p.volt,
        // 库里没写耐压时 voltOk 会放行，但必须显式标注"耐压未核实"，不能当已校验
        min_v: d.minV || null, volt_unverified: !!(d.minV && p.volt === null),
        pkg_expected: d.pkg || null, pkg_matched: pkgMatched,
        x: it.x, y: it.y, symW: Math.round(it.w), symH: Math.round(it.h),
        // 本体绝对框（不含引脚伸出部分），布线器用它做避让障碍
        body: it.body ? {
          x1: it.x + it.body.dx1, y1: it.y + it.body.dy1,
          x2: it.x + it.body.dx2, y2: it.y + it.body.dy2,
        } : null,
        primitiveId: v.primitiveId || null, designator: v.designator || null, ok: !!(v.primitiveId),
      });
    } catch (e) {
      placed.push({ ref: d.ref, key: d.key, route: res.route, lcsc: p.lcsc,
        ok: false, err: String((e && e.message) || e).slice(0, 200) });
    }
  }
  out.placed = placed;
  const okCount = placed.filter((p) => p.ok).length;
  out.placedCount = okCount;
  // 定位路线统计，便于判断有多少是真靠编号拿到的
  out.routeStats = {};
  for (const p of placed) { if (p.ok && p.route) out.routeStats[p.route] = (out.routeStats[p.route] || 0) + 1; }
  if (okCount) out.steps.push('placeComponents');

  // === 自动接线：注入网表 -> EDA 自动布线 ===
  // 实测链路（v4.1.126）：save + waitForAllDocsConsistent 让网表重算，
  // 再 setNetlist('JLCEDA', json, 'Ratline') 写入引脚网络归属（不生成导线！见下方注释），
  // 最后 sch_Document.autoRouting() 生成带避让折点的真实走线。
  // 注意：枚举要传值（'Wire'）而非成员名（'WIRE'）；getNetlist 读的是缓存，刷新前不含新放置的元件。
  out.stage = 'injectNetlist';
  const wires = [];
  const refreshDocs = async () => {
    try { await eda.sch_Document.save(); } catch (e) { out.saveErr = String((e && e.message) || e).slice(0, 120); }
    try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) { out.consistentErr = String((e && e.message) || e).slice(0, 120); }
  };
  // BOM 位号与 EDA 自动分配位号不一致（EDA 按器件类型重排），必须先建映射
  const desigOf = {};
  for (const p of placed) { if (p.ok && p.designator) desigOf[p.ref] = p.designator; }
  out.designatorMap = desigOf;

  const rules = CFG.netRules || [];
  // 引脚落点清单：{ref, pinNumber, net}。布线器按网络聚合这些落点算走线，
  // 位号必须用 ref（BOM 位号）而不是 designator，因为元件几何也是按 ref 索引的。
  const pinNetList = [];
  // 引脚 -> 期望网络：自愈阶段靠它判断"这个脚本来该接什么"，也是复核的唯一标准
  const ruleNet = {};
  // 引脚绝对坐标（自愈用；只在路由阶段取得到，所以先存一份）
  let geoKeep = null;
  if (rules.length && okCount) {
    await refreshDocs();
    try {
      const nlRaw = peelVal(await eda.sch_Netlist.getNetlist('JLCEDA'));
      let nlObj = nlRaw;
      if (typeof nlObj === 'string') nlObj = JSON.parse(nlObj);
      if (!nlObj || !nlObj.components) throw new Error('网表结构异常');

      let applied = 0;
      // 同一个引脚只能归一个网络：规则表里若两条规则都命中它，后写的不再重复入列，
      // 否则布线器会收到重复引脚，违反"每个引脚恰好出现一次"。
      const pinAssigned = {};

      // 一条规则 → 在给定网表里定位引脚并写入归属。抽成函数是为了能**只重试未命中的**：
      // v39 实测约 1/3 概率，注入那一刻 pick-and-place 刚建好的件还不在网表里
      // （R_PU1/R_PU2 的 4 个脚报"网表中无此器件"），而同一份代码 v38/v40 全中 57/57。
      // 元件已创建、只是网表没带上，所以刷新后再读一次就能补上。
      // missed 记结构化对象（不只是字符串）：审计要靠 ref/pin 反查"哪些脚本该接却没接"，
      // 只给一句中文，Python 侧就只能干看着（v39 就是这样被误报成「名单待补 RES 4.7k」）。
      const applyRules = (ruleList, nl) => {
        const res = { applied: 0, written: 0, missed: [] };
        for (const r of ruleList) {
          const target = desigOf[r.ref];
          if (!target) {
            res.missed.push({ ref: r.ref, pin: String(r.pinName || ''), net: r.net,
                              reason: 'no_designator', rule: r,
                              text: r.ref + ':' + r.pinName + '（位号未映射）' });
            continue;
          }
          let cid = null;
          for (const k in nl.components) {
            const c = nl.components[k] || {};
            if (c.props && c.props.Designator === target) { cid = k; break; }
          }
          if (!cid) {
            res.missed.push({ ref: r.ref, pin: String(r.pinName || ''), net: r.net,
                              reason: 'device_missing', target: target, rule: r,
                              text: r.ref + '->' + target + '（网表中无此器件）' });
            continue;
          }
          const pinMap = nl.components[cid].pinInfoMap || {};
          let keys = null;
          const normPin = (s) => String(s || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
          // "#2" 表示按引脚号定位：LED 这类符号的引脚名是 "+" / "-"，名字匹配会退化成空串
          const want = String(r.pinName || '');
          if (want.charAt(0) === '#') {
            const num = want.slice(1);
            if (pinMap[num] !== undefined) keys = [num];
          } else {
            const cands = want.split('|').map((s) => String(s).toUpperCase()).filter(Boolean);
            // 先精确名：**同名引脚全部命中**。同名引脚本就是同一信号——
            // Type-C 16P 有两个 VBUS / 两个 GND、AMS1117 有两个 VOUT，
            // 早先只取第一个命中就 break，另一半直接悬空（真机回读确认 J1 的 B4A9/B1A12 没接）。
            for (const c of cands) {
              const hit = [];
              for (const pn in pinMap) {
                if (String((pinMap[pn] || {}).name || '').toUpperCase() === c) hit.push(pn);
              }
              if (hit.length) { keys = hit; break; }
            }
            // 再忽略符号（"~RESET" / 上划线写法），同样全部命中
            if (keys === null) {
              for (const c of cands) {
                const nc = normPin(c);
                const hit = [];
                for (const pn in pinMap) {
                  if (nc && normPin((pinMap[pn] || {}).name) === nc) hit.push(pn);
                }
                if (hit.length) { keys = hit; break; }
              }
            }
            // 最后前缀包含：这条太松（VCC 会命中 VCC3 / VCC_1），仍然只取第一个
            if (keys === null) {
              for (const c of cands) {
                const nc = normPin(c);
                for (const pn in pinMap) {
                  const nm = normPin((pinMap[pn] || {}).name);
                  if (nc && nm && (nm.indexOf(nc) === 0 || nc.indexOf(nm) === 0)) { keys = [pn]; break; }
                }
                if (keys !== null) break;
              }
            }
          }
          if (keys === null) {
            res.missed.push({ ref: r.ref, pin: String(r.pinName || ''), net: r.net,
                              reason: 'pin_missing', target: target, rule: r,
                              text: target + ':' + r.pinName + '（引脚名不存在）' });
            continue;
          }
          let wrote = 0;
          for (const key of keys) {
            const pk = r.ref + '.' + String(key);
            if (pinAssigned[pk]) continue;
            pinAssigned[pk] = r.net;
            pinMap[key].net = r.net;
            // key 是引脚号（网表 pinInfoMap 的键），布线器按引脚号定位几何坐标
            pinNetList.push({ ref: r.ref, pinNumber: String(key), net: r.net });
            wrote++;
          }
          // 只有真写入了才算"应用"：同一引脚被两条规则命中时，第二条什么都没写，
          // 计进 applied 会让"注入 N 个网络"虚高（v39 的 53 与 57 是同一类错觉）。
          if (wrote) { res.applied++; res.written += wrote; }
          else {
            res.missed.push({ ref: r.ref, pin: String(r.pinName || ''), net: r.net,
                              reason: 'pin_taken', target: target, rule: r,
                              text: target + ':' + r.pinName + '（该引脚已被别的规则占用）' });
          }
          if (keys.length > 1) {
            out.multiPinRules = (out.multiPinRules || []).concat(
              [target + ':' + r.pinName + ' → ' + keys.join('/') + '（同名引脚全部归 ' + r.net + '）']);
          }
        }
        return res;
      };

      // ---- 第一轮注入 ----
      const pass1 = applyRules(rules, nlObj);
      applied = pass1.applied;
      let pending = pass1.missed;
      // 未命中就刷新网表重试，**只重试未命中的规则**（已成功的绝不再碰，否则 applied 会重复计
      // —— 这个项目已经因为"重抽返回同一张图""重试重复计数"踩过两次）。
      // 代价是多一次 save + waitForAllDocsConsistent，几秒；收益是宁可多刷一次网表，
      // 也不要少接四根线却报 PASS。
      // 只重试"可能因为网表没刷新而失败"的那些。pin_taken（这个引脚已被别的规则占用）
      // 重试多少次结果都一样，把它算进重试条件会白烧两轮 save + waitForAllDocsConsistent。
      const retryable = () => pending.filter((m) => m.rule && m.reason !== 'pin_taken');
      const retryTrace = [];
      for (let attempt = 1; attempt <= 2 && retryable().length > 0; attempt++) {
        await refreshDocs();
        let nl2 = null;
        try {
          const raw2 = peelVal(await eda.sch_Netlist.getNetlist('JLCEDA'));
          nl2 = typeof raw2 === 'string' ? JSON.parse(raw2) : raw2;
        } catch (e) {
          retryTrace.push({ attempt: attempt, before: retryable().length,
                            after: retryable().length, fixed: 0,
                            err: String((e && e.message) || e).slice(0, 80) });
          break;
        }
        if (!nl2 || !nl2.components) {
          retryTrace.push({ attempt: attempt, before: retryable().length,
                            after: retryable().length, fixed: 0, err: '网表结构异常' });
          break;
        }
        const todo = retryable();
        const p = applyRules(todo.map((m) => m.rule), nl2);
        applied += p.applied;
        retryTrace.push({ attempt: attempt, before: todo.length, after: p.missed.length,
                          fixed: todo.length - p.missed.length });
        pending = pending.filter((m) => todo.indexOf(m) < 0).concat(p.missed);
      }
      // 重试记录落盘：事后要能回答"重试到底有没有用"，不能只留一个注入成功率
      out.netRulesRetry = retryTrace;
      out.netRulesApplied = applied;
      out.netRulesMissed = pending;

      if (applied) {
        // 这里**不能**调 setNetlist。实测（v4.1.126，三个模式各跑一次）：
        //   setNetlist(..., 'Ratline') → 返回 true 但什么都不做：不写网络名、不画线
        //   setNetlist(..., 'None')    → 同上
        //   setNetlist(..., 'Wire')    → 真正写入网络名，同时**自己生成导线**把同网引脚连起来
        // 也就是说：想写网络名就必然被迫接受 EDA 画的线，而那些线是它自己选的通道
        // （端点常落在网格外），会和我们自研布线器的线并进同一个 WIRE 组、首尾拼接，
        // 实测整板被短接成一个网络（所有引脚变成 GND 或 VIN）。
        // 所以走另一条路：网络归属完全由我们画的导线（line + net）和网络符号命名，
        // 不再导入网表。下面读网表只是为了拿到"引脚名 -> 引脚号"的映射。
        out.netlistImportType = 'none';
        out.setNetlistOk = null;
        await refreshDocs();

        const routeMode = CFG.routeMode || 'own';
        out.routeMode = routeMode;
        // 布线计划要留到后面建网络标签时用（plan 是块级作用域）
        let plan0 = null;

        if (routeMode === 'own') {
          // ---- 自研网格对齐布线 ----
          // 引脚坐标只能运行时取：sch_SourcePrimitiveComponent.get 直接返回每个引脚的绝对坐标，
          // 这是布线器的地基。别拿元件 x/y 加符号偏移自己算——库里符号尺寸各不相同，算不准。
          const geoComps = [];
          const geoMissed = [];
          for (const p of placed) {
            if (!p.ok || !p.primitiveId) { geoMissed.push(p.ref + '（未放置）'); continue; }
            try {
              const det = peelVal(await eda.sch_SourcePrimitiveComponent.get(
                Object.assign({}, base, { primitiveId: p.primitiveId })));
              if (det && Array.isArray(det.pins) && det.pins.length) {
                const gc = {
                  ref: p.ref, designator: det.designator || p.designator,
                  x: det.x, y: det.y, pins: det.pins,
                  bbox: p.body || null,
                };
                // 真实出脚边 + 含旋转/镜像的本体框（sch_SourcePin.getGeometry）：
                // 布线器据此判"引脚往哪边出线"，比按包围盒越界量猜准得多
                // （J1 旋转 180° 后引脚在右侧，靠猜容易反）。
                try {
                  const pg = peelVal(await eda.sch_SourcePin.getGeometry(
                    Object.assign({}, base, { primitiveId: p.primitiveId })));
                  const items = Array.isArray(pg) ? pg : ((pg && (pg.items || pg.list)) || []);
                  if (items.length) {
                    const byNum = {};
                    for (const it of items) byNum[String(it.pinNumber)] = it;
                    for (const q of gc.pins) {
                      const it = byNum[String(q.pinNumber)];
                      if (it && it.side) q.side = it.side;
                    }
                    const b2 = items[0].bodyBBox;
                    if (b2 && isFinite(b2.minX !== undefined ? b2.minX : b2.x1)) {
                      gc.bbox = b2.minX !== undefined
                        ? { x1: b2.minX, y1: b2.minY, x2: b2.maxX, y2: b2.maxY }
                        : { x1: b2.x1, y1: b2.y1, x2: b2.x2, y2: b2.y2 };
                    }
                    out.pinGeoComps = (out.pinGeoComps || 0) + 1;
                  }
                } catch (e) {
                  out.pinGeoErr = (out.pinGeoErr || '') + p.ref + ' ' + String((e && e.message) || e).slice(0, 60) + '; ';
                }
                geoComps.push(gc);
              } else { geoMissed.push(p.ref + '（无引脚数据）'); }
            } catch (e) {
              geoMissed.push(p.ref + '（' + String((e && e.message) || e).slice(0, 60) + '）');
            }
          }
          out.geoComps = geoComps.length;
          out.geoMissed = geoMissed;

          // 自愈用：引脚绝对坐标 + 期望网络（规则里没有就记 null，重画时跳过）
          for (const e2 of pinNetList) ruleNet[e2.ref + '.' + e2.pinNumber] = e2.net;
          const pinsNeed = [];
          for (const c of geoComps) {
            for (const pz of (c.pins || [])) {
              const kz = String(pz.pinNumber);
              pinsNeed.push({ ref: c.ref, pinNumber: kz, x: pz.x, y: pz.y,
                              net: ruleNet[c.ref + '.' + kz] || null });
            }
          }
          geoKeep = pinsNeed;

          const byNet = {};
          for (const it of pinNetList) {
            if (!byNet[it.net]) byNet[it.net] = [];
            byNet[it.net].push({ ref: it.ref, pinNumber: it.pinNumber });
          }
          const netsIn = Object.keys(byNet).map((n) => ({ net: n, pins: byNet[n] }));
          const plan = WISHCAST_ROUTER.planRoutes({
            components: geoComps, nets: netsIn,
            grid: CFG.grid || 5, stub: CFG.stub || 20,
            page: CFG.page || { w: 1169, h: 826 },
            // 多脚网络真实连线（T 形干线树，2026-12-18 真机探针验证）：
            // 仅显式打开才启用；关掉时与原逻辑逐字节等价（旧单测/CH340 fixture 不受影响）
            busWiring: CFG.busWiring === true,
          });
          plan0 = plan;
          out.routePlan = {
            nets: plan.stats.nets, routed: plan.stats.routed,
            points: plan.stats.points, offGridPins: plan.stats.offGridPins,
            blockedSegs: plan.stats.blockedSegs,
            flagNets: plan.stats.flagNets, flags: plan.stats.flags,
            directWired: plan.stats.directWired || 0,
            busNets: plan.stats.busNets || 0,
            busSegs: plan.stats.busSegs || 0,
            flagWarns: plan.stats.flagWarns,
            skipped: plan.skipped.slice(0, 24),
          };

          // 一个网络一条折线：逐段 create、全部传同一个网络名。
          // 实测（probe_chain.js）：同名且端点相接的多次 create **不会**产生多条线，
          //   EDA 会把它们并进同一个 WIRE 组、拼成一条 6 端点折线，三次返回同一个 primitiveId，
          //   网络名与随后 addNetLabel 挂的标签都保留。
          // 反过来，一次性传整条扁平坐标串 [x1,y1,x2,y2,...] 只有**第一段**拿到网络名
          //   （降压板实测 wires:4 nets:['COMP','FB','BST','COMP_RC']，SW 丢失），
          //   所以这里必须按段循环，不能图省事传整串。
          const added = [];
          const addErr = [];
          const labelOnly = [];
          for (const rt of plan.routes) {
            // 兜底：规划器若判定"连一格短线都画不出"，只挂标签、不落线（当前版本已不会产生）
            if (rt.noWire) { labelOnly.push(rt.net + ':' + (rt.label || []).join(',')); continue; }
            try {
              let wid = null;
              let segs = 0;
              // 一段一段落：老路径的点链（points 相邻点）与多脚 T 形干线树（segments
              // 扁平 [x1,y1,x2,y2] 列表）共用同一套 create(seg,'') 合并语义——
              // 端点相接的多段空名导线会被 EDA 并进同一个 WIRE 组，网络名交给 1 个标签/符号。
              const putSeg = async (a, b) => {
                const seg = [a[0], a[1], b[0], b[1]];
                if (seg[0] === seg[2] && seg[1] === seg[3]) return true; // 零长段跳过
                // 导线**一律**用空名创建，命名全部交给网络符号 / 网络标签：
                //   ① 直接给导线写网络名，实测会把相邻引脚的网络改掉
                //      （VOUT 吞掉整条 SW，26 个引脚错 6 个）；空名 + 同名标签 26/26 全对。
                //   ② 带网络名的导线会被 EDA 自动挂一个同名 NetLabel，符号旁就出现
                //      两遍网络名（实测 probe_flag2/3：裸导线 + 符号 → 导线与引脚都正确命名，
                //      且不产生多余标签）。
                const w = await eda.sch_PrimitiveWire.create(seg, '');
                const id = w && typeof w.getState_PrimitiveId === 'function' ? w.getState_PrimitiveId() : null;
                if (!id) { addErr.push(rt.net + '：第 ' + (segs + 1) + ' 段 create 返回空'); return false; }
                wid = wid || id;
                segs++;
                return true;
              };
              if (rt.bus && Array.isArray(rt.segments) && rt.segments.length) {
                for (const sg of rt.segments) {
                  if (!(await putSeg([sg[0], sg[1]], [sg[2], sg[3]]))) break;
                }
              } else {
                for (let si = 0; si + 1 < rt.points.length; si++) {
                  if (!(await putSeg(rt.points[si], rt.points[si + 1]))) break;
                }
              }
              if (wid) {
                added.push({ net: rt.net, primitiveId: wid, segments: segs,
                             points: (rt.points || []).length, pins: rt.pinCount,
                             bus: rt.bus === true,
                             label: rt.label || null, pts: rt.points || [] });
              } else if (!segs) {
                addErr.push(rt.net + '：没有可落线的段');
              }
            } catch (e) {
              addErr.push(rt.net + '：' + String((e && e.message) || e).slice(0, 140));
            }
          }
          out.routesAdded = added.length;
          out.routesPlanned = plan.routes.length;
          out.routeLabelOnly = labelOnly.length;
          out.routeAdded = added;
          out.routeAddErr = addErr.slice(0, 10);

          // 多段总线树（尤其 3 段以上干线）刚 create 完还没进文档 AST 时就放网络符号，
          // 实测偶发锚点挂不上导线：VIN 三个脚全读成空 → 触发自愈，而自愈删不干净
          // 无名干线段又 create failed!。先把导线保存刷新落定，再放符号。
          if (added.length) {
            await refreshDocs();
            await sleep(500);
          }

          // ---- 网络符号（net flag）----
          // 电源/地网络不再拉长线串全部引脚，而是每个引脚收一个同名符号。
          // 实测：createNetFlag(type, net, x, y, rotation, mirror) 是位置参数，
          // (x,y) 就是符号的电气锚点（detail.pins[0] 与它完全重合），
          // rotation 0/90/180/270 = 符号朝 上/左/下/右。
          // 符号自己会补一条零长度锚点导线（我们手动 add 零长度线会 WIRE_GEOMETRY_INVALID）。
          const addedFlags = [];
          const flagErr = [];
          for (const f of (plan.flags || [])) {
            try {
              const fl = await eda.sch_PrimitiveComponent.createNetFlag(
                f.type, f.net, f.x, f.y, f.rotation, false);
              if (!fl) { flagErr.push(f.net + '@' + f.x + ',' + f.y + '：createNetFlag 返回空'); continue; }
              addedFlags.push({
                net: f.net, type: f.type, kind: f.kind, x: f.x, y: f.y, rotation: f.rotation,
                primitiveId: (typeof fl.getState_PrimitiveId === 'function') ? fl.getState_PrimitiveId() : null,
              });
            } catch (e) {
              flagErr.push(f.net + '：' + String((e && e.message) || e).slice(0, 140));
            }
          }
          out.flagsAdded = addedFlags.length;
          out.flagsPlanned = (plan.flags || []).length;
          out.flagAdded = addedFlags;
          out.flagErr = flagErr.slice(0, 10);
          if (addedFlags.length) out.steps.push('netFlags');

          out.autoRouted = added.length > 0 || addedFlags.length > 0;
          if (added.length) out.steps.push('ownRouting');
        } else {
          try {
            const ar = await eda.sch_Document.autoRouting();
            out.autoRouted = (ar === undefined) || (ar === true) || (ar && ar.ok !== false);
            if (out.autoRouted) out.steps.push('autoRouting');
          } catch (e) { out.autoRouteErr = String((e && e.message) || e).slice(0, 200); }
        }

        // 写入异步生效：add 返回 ok 只代表写进了 Source 数据，
        // 网表 / DRC / 区域查询要等约 1 秒才刷新（文档明确写了，实测也如此）。
        await refreshDocs();
        await sleep(1200);

        // ---- 网络标签：给信号网络正式命名 ----
        // 时机很关键：createNetLabel 的锚点要落在**已写入 AST 的导线上**才生效，
        // 紧跟 add 之后调用会返回 undefined（实测）。所以放在保存刷新之后。
        // 只给 add 传 net 也不行：保存后名字被清空（网络不存在时不留名）。
        if (CFG.routeMode !== 'auto') {
          const labeled = [];
          const labelErr = [];
          for (const rt of ((plan0 && plan0.routes) || [])) {
            // 电源网由符号本身命名（kind=gnd/pwr）；信号网的 kind='tag'，正是要挂标签的那批
            if (!rt.label || rt.kind === 'gnd' || rt.kind === 'pwr') continue;
            try {
              // 走源数据层：官方标注为 CLI 推荐路径，且不依赖前端已打开图页。
              // 业务层 sch_PrimitiveAttribute.createNetLabel 在 headless 下稳定返回 undefined（实测）。
              const lr = peelVal(await eda.sch_SourcePrimitiveAttribute.addNetLabel(
                Object.assign({}, base, { net: rt.net, x: rt.label[0], y: rt.label[1] })));
              if (lr && lr.ok !== false && (lr.primitiveId || lr.net)) {
                labeled.push({ net: rt.net, x: rt.label[0], y: rt.label[1],
                               primitiveId: lr.primitiveId || null });
              } else { labelErr.push(rt.net + '：' + JSON.stringify(lr).slice(0, 140)); }
            } catch (e) {
              labelErr.push(rt.net + '：' + String((e && e.message) || e).slice(0, 140));
            }
          }
          out.labelsAdded = labeled.length;
          out.labelAdded = labeled;
          out.labelErr = labelErr.slice(0, 10);
          if (labeled.length) out.steps.push('netLabels');
          if (labeled.length) { await refreshDocs(); await sleep(1000); }
        }

        // 读回导线。注意两层 API 的签名完全不同：
        //   业务层 sch_PrimitiveWire.getAll()/get(id) 作用于当前活动图页，参数只有 net / primitiveId，
        //     传 {projectId, schematicName, pageName} 会被当成 net 名或 id 字符串，稳定返回空——
        //     这就是"写入成功但网络覆盖 0/5"的原因。
        //   源数据层 sch_SourcePrimitiveComponent.get(options) 才需要 projectId。
        try {
          const wl = await eda.sch_PrimitiveWire.getAll();
          const arr = Array.isArray(wl) ? wl : ((wl && Array.isArray(wl.value)) ? wl.value : []);
          out.wireIds = arr.length;
          const grid = CFG.grid || 5;
          let offGrid = 0;
          let zeroAnchors = 0;
          const netSeen = {};
          for (const w of arr) {
            try {
              const net = (typeof w.getState_Net === 'function') ? w.getState_Net() : (w.net || null);
              const line = (typeof w.getState_Line === 'function') ? w.getState_Line() : (w.line || []);
              const id = (typeof w.getState_PrimitiveId === 'function') ? w.getState_PrimitiveId() : (w.primitiveId || null);
              const flat = Array.isArray(line) ? line : [];
              // line 可能是点对数组 [[x,y],...] 或扁平坐标串 [x1,y1,x2,y2,...]
              const pts = [];
              if (flat.length && Array.isArray(flat[0])) {
                for (const p of flat) pts.push([p[0], p[1]]);
              } else {
                for (let i = 0; i + 1 < flat.length; i += 2) pts.push([flat[i], flat[i + 1]]);
              }
              // 网络符号会自带一条零长度锚点导线（实测 net 为空），它不是我们布的线：
              // 单独计数后跳过，否则"读回导线数"会被符号数量虚增，网格检查也会掺水。
              if (pts.length === 2 && pts[0][0] === pts[1][0] && pts[0][1] === pts[1][1]) {
                zeroAnchors++;
                continue;
              }
              for (const p of pts) {
                if (Math.abs(p[0] - Math.round(p[0] / grid) * grid) > 1e-6 ||
                    Math.abs(p[1] - Math.round(p[1] / grid) * grid) > 1e-6) offGrid++;
              }
              if (net) netSeen[net] = (netSeen[net] || 0) + 1;
              wires.push({
                net: net || null, points: pts.length, primitiveId: id,
                line: pts.slice(0, 8), onGrid: offGrid === 0, ok: true,
              });
            } catch (e) { out.wireReadErr = String((e && e.message) || e).slice(0, 160); }
          }
          out.wiresOffGridPoints = offGrid;
          out.flagAnchors = zeroAnchors;
          out.wireIds = arr.length - zeroAnchors;
          out.wiresByNet = netSeen;
        } catch (e) { out.wireReadErr = String((e && e.message) || e).slice(0, 200); }
      }
    } catch (e) {
      out.netlistErr = String((e && e.message) || e).slice(0, 300);
    }
  }
  out.wires = wires;
  out.wireCount = wires.length;
  // 导线数量不等于连通性：按网络名去重，才能对上"该连的网络是否都连上了"
  out.wireNets = Array.from(new Set(wires.map((w) => w.net).filter(Boolean)));
  out.ruleNets = Array.from(new Set((CFG.netRules || []).map((r) => r.net)));

  // ---- 复核 + 自愈（实现见 _REPAIR_JS，与"修已有工程"共用）----
  const kit = WISHCAST_REPAIR.makeKit({
    eda: eda, base: base, cfg: CFG, out: out,
    pinNetList: pinNetList, ruleNet: ruleNet, PINS: geoKeep, desigOf: desigOf,
    flagAdded: out.flagAdded, labelAdded: out.labelAdded,
    router: WISHCAST_ROUTER, refreshDocs: refreshDocs,
  });

  // 故障注入（自测用，正常运行为 null）：人为在某引脚上放一个别的网络的符号，
  // 制造错接，再让自愈救回来。没有这条，"自愈"永远没有失败样本可验。
  if (CFG.fault && CFG.fault.ref && CFG.fault.net) {
    try {
      const fp = (geoKeep || []).find((q) => q.ref === CFG.fault.ref &&
        String(q.pinNumber) === String(CFG.fault.pinNumber));
      if (fp) {
        const fk = WISHCAST_ROUTER.flagKindOf(CFG.fault.net) || 'pwr';
        await eda.sch_PrimitiveComponent.createNetFlag(
          fk === 'gnd' ? 'Ground' : 'Power', CFG.fault.net, fp.x, fp.y, 270, false);
        out.faultInjected = CFG.fault.ref + '.' + CFG.fault.pinNumber + ' <- ' + CFG.fault.net;
        await refreshDocs();
        await sleep(1000);
      }
    } catch (e) { out.faultErr = String((e && e.message) || e).slice(0, 120); }
  }

  out.stage = 'pinCheck';
  let pc0 = null;
  // 规则外引脚审计的落盘裁剪条数。这里是**审计明细**不是抽样：名单要逐条分类，
  // 裁到 20 会让 42 个空脚里的后 22 个漏算（第一版就是这样，计数与明细自相矛盾）。
  // 全板引脚最多 96 个、空脚只会更少，60 足够且不占空间。
  const CUT = 60;
  const packAudit = (pc) => {
    const u = pc && pc.unruled;
    if (!u) return null;
    return { allPins: u.total, ruled: u.ruled, unruled: u.unruled,
             wiredCount: u.wired.length, emptyCount: u.empty.length,
             wired: u.wired.slice(0, CUT), empty: u.empty.slice(0, CUT) };
  };
  if ((CFG.routeMode || 'own') !== 'auto' && pinNetList.length) {
    try {
      pc0 = await kit.check();
      out.pinCheck = { total: pc0.total, matched: pc0.matched, mismatched: pc0.mismatched.slice(0, 20),
                       unruled: packAudit(pc0) };
      out.pinNets = pc0.actual;
      out.steps.push('pinCheck');
    } catch (e) { out.pinCheckErr = String((e && e.message) || e).slice(0, 200); }
  }

  if (CFG.repair !== false && pc0 && pc0.items.length) {
    out.stage = 'repair';
    try {
      const rr = await kit.repair(pc0, 2);
      out.repair = rr.rep;
      out.pinCheck = { total: rr.pc.total, matched: rr.pc.matched,
                       mismatched: rr.pc.mismatched.slice(0, 20),
                       unruled: packAudit(rr.pc) };
      out.pinNets = rr.pc.actual;
      // 自愈会删并重建对象，计数口径跟着刷新，否则会打出"16/13 个符号"这种自相矛盾的数
      out.flagsAdded = (out.flagAdded || []).length;
      out.labelsAdded = (out.labelAdded || []).length;
      out.wireIds = null;
      if (rr.rep.deleted.length || rr.rep.drawn.length) {
        out.steps.push('repair');
        try { await eda.sch_Document.save(); } catch (e) {}
      }
    } catch (e) { out.repairErr = String((e && e.message) || e).slice(0, 200); }
  }

  out.stage = 'schDrc';
  // DRC 只判读、不改图。这不是偷懒，是实测后没有安全可行的改图接口：
  //   - 业务层 sch_PrimitiveWire.modify(id, {line}) 在 headless 下是空转：不报错，
  //     等到 1.5s 再读几何仍是原坐标（同一页画四条线做对照实验确认）。
  //   - 源数据层 sch_SourcePrimitiveWire.remove 静默失败（返回 ok:false），
  //     紧接着的 add 会把新线**加在旧线旁边**，一个网络出现两根线，引脚接网数从 26 掉到 6。
  //   - 回滚同样依赖 modify/remove，因此一旦破坏就撤不回来。
  // 所以这里只做「判读 + 归因 + 分诊」，把每条告警落到具体对象并分级，
  // 让新手知道哪条必须改、哪条可以放过。改图交给人在 EDA 里做。
  const RULE_CLASS = {
    NETOBJECTONGRID: { level: 'cosmetic', advice: '导线端点不在网格上，来自 EDA 自动布线自选的通道坐标；不影响电气连接，也不影响下单' },
    SHOWFLOATING: { level: 'cosmetic', advice: '该网络没连到任何引脚，属自动布线残留；若整块板只有一个网络都没接上才需要查' },
    CHECKFLOATPIN: { level: 'review', advice: '有引脚没接网络：确认是设计允许悬空（如频率设定脚），还是漏接' },
    ATTRMATCHCODE: { level: 'review', advice: '器件标准化检查：元件属性与供应商编号不匹配（库侧提示，不是接线错误；可在 EDA 里对器件执行「器件标准化」）' },
    OBJECTOUTSIDESHEET: { level: 'blocking', advice: '元件或导线跑出图纸边界，必须调整布局' },
  };
  const classify = (rule) => RULE_CLASS[rule] || { level: 'review', advice: '未知规则，需人工确认' };
  try {
    const dr = peelVal(await eda.sch_Drc.check(true, false, true));
    const list = Array.isArray(dr) ? dr : (dr && dr.errors) || [];
    if (Array.isArray(dr) || (dr && dr.errors)) {
      const tally = { fatalError: 0, error: 0, warn: 0, other: 0 };
      const levels = { blocking: 0, cosmetic: 0, review: 0 };
      const rules = {};
      const items = [];
      for (const e of list) {
        const t = (e && e.type) || 'other';
        if (tally[t] === undefined) tally.other++; else tally[t]++;
        const rule = (e && (e.rule || e.code)) || 'unknown';
        rules[rule] = (rules[rule] || 0) + 1;
        const k = classify(rule);
        // fatalError / error 是硬错误，无论规则是什么都按阻塞处理
        const level = (t === 'fatalError' || t === 'error') ? 'blocking' : k.level;
        levels[level]++;
        if (items.length < 40) {
          const pr = (e.primitives || [])[0] || {};
          items.push({
            type: t, rule,
            level,
            object: pr.designator || pr.name || null,
            pin: pr.name && pr.designator ? pr.name : null,
            advice: k.advice,
          });
        }
      }
      out.drc = {
        passed: tally.fatalError === 0 && tally.error === 0,
        total: list.length, tally, levels, rules, items,
        auto_fix: 'none',
        // 改图走「删了重画」：delete 可用（modify 空转），修复由 repair 阶段按网络重建，
        // 这里只是 DRC 自身的复核结果，不做自动改图
        auto_fix_reason: 'DRC 只判读；错接由 repair 阶段按网络删除后重建（--no-repair 可关）',
      };
      out.drcRaw = list.slice(0, 20);
    } else {
      out.drc = { passed: dr === true, total: null, note: '接口只回了布尔门禁值' };
    }
    out.steps.push('schDrc');
  } catch (e) { out.drcErr = String((e && e.message) || e).slice(0, 220); }

  // ---- 图纸信息：标题 / 板名 / 标题栏字段 / 左下角设计说明 ----
  // 2026-12-18 探针确认：modifySchematicName(uuid,name) / modifySchematicPageName(pageUuid,name)
  // 返回 true；板名要用 modifyBoardName(原板名, 新板名) 两个名称字符串（传 uuid 返回 false）；
  // 标题栏字段只改 value、保留各自原有 showTitle/showValue —— 把 Drawed/Reviewed/Part Number
  // 的 showTitle 强开 true 会被 EDA 额外画到图框外（探针图 title_probe.png）；
  // 设计说明文本放左下角 x=70,y=238 起，不压图框、不引 DRC（探针已验）。
  if (CFG.sheet) {
    out.stage = 'sheetInfo';
    const SH = CFG.sheet;
    const sh = { title: SH.title || null, schematic: SH.schematic || null,
                 board: SH.board || null, page: SH.page || null,
                 renamed: {}, titleBlock: false, fields: [], notes: 0, errors: [] };
    const shErr = (tag, e) => sh.errors.push(tag + '：' + String((e && e.message) || e).slice(0, 120));
    try {
      try {
        sh.renamed.schematic = await eda.dmt_Schematic.modifySchematicName(out.schematicUuid, SH.schematic);
        if (sh.renamed.schematic) out.schematicName = SH.schematic;
      } catch (e) { shErr('原理图改名', e); }
      try {
        sh.renamed.page = await eda.dmt_Schematic.modifySchematicPageName(out.pageUuid, SH.page);
        if (sh.renamed.page) out.pageName = SH.page;
      } catch (e) { shErr('图页改名', e); }
      try {
        const bs = peelVal(await eda.dmt_Board.getAllBoardsInfo()) || [];
        if (bs.length && eda.dmt_Board.modifyBoardName) {
          sh.renamed.board = await eda.dmt_Board.modifyBoardName(bs[0].name, SH.board);
          if (sh.renamed.board) sh.boardFrom = bs[0].name;
        }
      } catch (e) { shErr('板名', e); }

      // 标题栏：showTitle 与 showValue 都必须传 false。
      // 2026-12-18 真机对比 + 探针修正：默认模板 showValue:true，值为空时没事，
      // 一旦填值 EDA 会在栏格外**再画一份浮动文本**（绘制/审阅叠在版本行上、
      // 图号飘到图框外）；传 showValue:false 后栏格内仍正常显示值、浮动副本消失
      // （探针图 tmp/sch_title_probe2/tb2_left.png）。Part Number 无独立栏格，不进标题栏，
      // 图号与版本写进左下角设计说明区（_sheet_meta 已生成"图号：… · 版本 V1.0"）。
      const tbSet = {};
      const tbWant = [['Drawed', SH.drawed], ['Reviewed', SH.reviewed],
                      ['Version', SH.version]];
      for (const [k, v] of tbWant) {
        if (v === undefined || v === null || v === '') continue;
        tbSet[k] = { showTitle: false, showValue: false, value: String(v) };
      }
      if (Object.keys(tbSet).length) {
        try {
          const tbOk = await eda.dmt_Schematic.modifySchematicPageTitleBlock(true, tbSet);
          sh.titleBlock = tbOk === true || !!tbOk;
          sh.fields = Object.keys(tbSet);
        } catch (e) { shErr('标题栏', e); }
      }

      // 左下角设计说明：逐行 create，首行 14 号加粗（行距 20），正文 11 号（行距 17）。
      // 实测首调偶发返回空（重试一次即成功），每次失败重试 2 次，仍失败如实记错。
      const nx = Number(SH.notesLeft || 70);
      let ny = Number(SH.notesTop || 238);
      for (const ln of (SH.notes || [])) {
        const sz = Number(ln.size || 11);
        let tobj = null;
        for (let attempt = 0; attempt < 3 && !tobj; attempt++) {
          try {
            tobj = await eda.sch_PrimitiveText.create(nx, ny, String(ln.text || ''),
              0, null, null, sz, !!ln.bold, false, false, 1);
          } catch (e) { shErr('设计说明', e); }
          if (!tobj) await sleep(150);
        }
        if (tobj) sh.notes++;
        else shErr('设计说明', 'create 返回空：' + String(ln.text || '').slice(0, 30));
        ny -= (sz >= 14 ? 20 : 17);
      }
      try { await eda.sch_Document.save(); } catch (e) {}
      try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
      await sleep(400);
    } catch (e) { shErr('sheet', e); }
    out.sheet = sh;
    if (sh.titleBlock || sh.notes || sh.renamed.schematic) out.steps.push('sheetInfo');
  }

  out.stage = 'persist';
  // 源数据层写入是异步落盘的：不等它，关闭会话后导线/标签会丢（实测重开工程只剩符号锚点线）。
  // 两条链路要分开等：waitForPersistReady = 磁盘文件最新，waitForAllDocsConsistent = 画布重建完成。
  try {
    const pr = peelVal(await eda.sch_SourceDocument.waitForPersistReady(
      { projectId: out.projectUuid, timeoutMs: 60000 }));
    out.persist = pr && (pr.notApplicable === true ? 'notApplicable' : pr.waitedMs);
    if (pr && pr.notApplicable) out.persist = 'notApplicable';
    if (pr && Array.isArray(pr.pendingDocs) && pr.pendingDocs.length) out.persistPending = pr.pendingDocs.length;
    out.steps.push('persist');
  } catch (e) { out.persistErr = String((e && e.message) || e).slice(0, 200); }

  out.stage = 'getBomFile';
  try {
    const bf = await eda.sch_ManufactureData.getBomFile('wishcast_bom', 'csv');
    out.edaBom = bf ? { name: bf.name || null, size: (typeof bf.size === 'number' ? bf.size : null) } : null;
    if (out.edaBom) out.steps.push('getBomFile');
  } catch (e) { out.edaBomErr = String((e && e.message) || e).slice(0, 200); }

  out.stage = 'done';

} catch (e) {
  out.error = String((e && e.message) || e).slice(0, 400);
}
return out;
"""


def _pcb_blocker_line(b: dict[str, Any]) -> str:
    """把一条 DRC blocker 压成一行能直接看懂的定位线索。"""
    obj = str(b.get("obj") or b.get("type") or "冲突")
    a = str(b.get("obj1") or "—")
    c = str(b.get("obj2") or "—")
    md, sb = b.get("minDistance"), b.get("shouldBe")
    gap = ""
    if md is not None or sb is not None:
        gap = (f"（实测 {md if md is not None else '—'}mil"
               f" / 要求 ≥{sb if sb is not None else '—'}mil）")
    rp = ""
    if b.get("round") is not None:
        rp = f"[第{b.get('round')}轮·{b.get('profile') or '?'}] "
    return f"{rp}{obj}：{a} ↔ {c}{gap}"


def _pcb_failure_diagnosis(res: dict[str, Any]) -> dict[str, Any]:
    """汇总失败诊断：blockers / slotHazards / 每轮记录 / 最佳失败档 / 可行动建议。"""
    blockers = [b for b in (res.get("drcBlockers") or []) if isinstance(b, dict)]
    with_pour = [b for b in (res.get("drcBlockersWithPour") or []) if isinstance(b, dict)]
    slot_haz = res.get("slotHazards") or []
    trapped = res.get("slotTrappedPads") or []
    esc_blocked = res.get("slotEscapeBlocked") or []
    slot_hit = any("slot" in str(b.get("obj") or "").lower() for b in blockers)
    sugg: list[str] = []
    if slot_hit or slot_haz or trapped:
        sugg.append(
            "板上有定位槽/槽孔几何：冲突点落在槽附近。"
            "① 换通孔定位柱连接器封装；② 让被卡焊盘朝板内方向离开槽区后重布局；"
            "③ 或改由脚本预布绕开槽区——这是布局几何问题，不是线宽参数问题")
    if with_pour:
        sugg.append("有覆铜时的报错另存 drcBlockersWithPour（删铜会制造假的 GND 未连接），先对照它区分真因")
    if blockers:
        sugg.append("先看 drcBlockers 第 1 条（对象类型/实测间距/规则要求/坐标）定位几何冲突；"
                    "改布局或封装比继续降线宽有效")
    sugg.append("布局有随机性：可加 --pcb-rounds 5 多抽几轮（每次都换摆放与板框），可能抽到能布通的布局")
    sugg.append("若同一条冲突在多轮反复出现，属于当前封装/板框放不下的系统性几何冲突："
                "换更大封装或放宽尺寸约束，不要连续重试")
    return {
        "kind": "pcb_failure_diag",
        "verdict": "FAILED",
        "forcedFailForTest": bool(res.get("forcedFailForTest")),
        "drcVerified": res.get("drcVerified"),
        "blockers": blockers[:24],
        "blockers_with_pour": with_pour[:24],
        "slot_hazards": slot_haz,
        "slot_trapped_pads": trapped,
        "slot_escape_blocked": esc_blocked,
        "layout_attempts": res.get("layoutAttempts") or [],
        "rounds": [
            {"round": r.get("round"), "verdict": r.get("verdict"),
             "sizeMm": r.get("sizeMm"), "bestErrors": r.get("bestErrors")}
            for r in (res.get("layoutAttempts") or []) if isinstance(r, dict)
        ],
        "suggestions": sugg,
        "best_effort": res.get("bestEffort"),
    }


def _finalize_pcb_failure(res: dict[str, Any], out_dir: Path,
                          mfg_dir: Path) -> dict[str, Any]:
    """失败收尾：核实「最接近一版」的制造文件是否落盘，补全 error 并把完整诊断写盘。

    - 不存在最接近版也能诊断（比如所有轮次布线都没完成）——如实说无板图可导，不编造。
    - 只写 pcb_failure.json，不改 verdict/verdict 判定（交付层仍判 DEFECT）。
    """
    be = res.get("bestEffort") if isinstance(res.get("bestEffort"), dict) else {}
    be_dir = Path(mfg_dir) / "best_effort"
    files = []
    for name in ("gerber.zip", "bom.xlsx", "pnp.xlsx"):
        fp = be_dir / name
        if fp.exists() and fp.stat().st_size > 0:
            files.append({"name": name, "path": str(fp), "bytes": fp.stat().st_size})
    has_gerber = any(f["name"] == "gerber.zip" for f in files)
    be_out = dict(be)
    be_out.update({
        "available": bool(has_gerber),
        "dir": str(be_dir) if files else None,
        "files": files,
        "file_count": len(files),
    })
    if not files:
        be_out.setdefault("reason", "失败时未导出任何制造文件（可能没有可导出的轮次或导出失败）")
    res["bestEffort"] = be_out
    diag = _pcb_failure_diagnosis(res)
    diag["best_effort"] = be_out
    diag["error"] = res.get("error")
    res["failureDiag"] = diag
    try:
        (Path(out_dir) / "pcb_failure.json").write_text(
            json.dumps(diag, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    blockers = diag["blockers"]
    top = "；".join(_pcb_blocker_line(b) for b in blockers[:3])
    if be_out.get("available"):
        be_txt = (f"最接近成功的一版（第 {be_out.get('round')} 轮·{be_out.get('profile')} 档，"
                  f"DRC 剩 {be_out.get('errCount')} 条）已导出 {be_out.get('file_count')} 个制造文件到 "
                  f"{be_out.get('dir')}（仅排查用，不可投板）")
    else:
        be_txt = "未能导出最接近板图：" + str(be_out.get("reason") or "无可用布线轮次")
    extra = be_txt
    if top:
        extra += "；主要冲突：" + top
    if diag["suggestions"]:
        extra += "；建议：" + "；".join(diag["suggestions"][:3])
    err = str(res.get("error") or "PCB 阶段失败")
    if diag.get("forcedFailForTest"):
        err = "[SELF-TEST 强制失败注入] " + err
    if "最接近成功的一版" not in err and "未能导出最接近板图" not in err:
        res["error"] = err + "；" + extra
    return res


class LcedaBackend:
    """嘉立创EDA专业版 CLI 后端（真实调用）。"""

    name = "lceda"

    def __init__(self, exe: str | None = None):
        self.exe = exe or self._locate()

    # ---- 定位与探测 ------------------------------------------------------
    @staticmethod
    def _locate() -> str | None:
        env = os.environ.get("LCEDA_PRO_EXE")
        if env and Path(env).exists():
            return env
        for cand in CANDIDATE_EXES:
            if cand and os.path.sep in cand and Path(cand).exists():
                return cand
        # 客户端可装在任意盘，用通配兜底（glob 支持绝对路径模式）
        for pattern in SEARCH_GLOBS:
            hits = sorted(_glob.glob(pattern))
            if hits:
                return hits[0]
        which = shutil.which("lceda-pro") or shutil.which("easyeda-pro")
        return which

    def _run(self, args: list[str], timeout: int = 90) -> str:
        if not self.exe:
            raise BackendError("未找到 lceda-pro.exe，可用环境变量 LCEDA_PRO_EXE 指定")
        try:
            p = subprocess.run([self.exe, *args], capture_output=True, text=True,
                               timeout=timeout, encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired as exc:
            raise BackendError(f"命令超时（{timeout}s）：{' '.join(args)}") from exc
        except OSError as exc:
            raise BackendError(f"无法执行 EDA CLI：{exc}") from exc
        return _clean((p.stdout or "") + (p.stderr or ""))

    @staticmethod
    def _extract_json(raw: str) -> dict[str, Any]:
        """CLI 的 JSON 信封可能被日志行包裹，取最后一个合法 JSON 对象。"""
        for line in reversed([ln for ln in raw.splitlines() if ln.strip()]):
            line = line.strip()
            if not (line.startswith("{") and line.endswith("}")):
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
        raise BackendError(f"CLI 输出中没有可解析的 JSON 信封：{raw.strip()[:300]}")

    def probe(self) -> dict[str, Any]:
        if not self.exe:
            return {"found": False, "exe": None, "version": None,
                    "reason": "未找到 lceda-pro.exe，可用环境变量 LCEDA_PRO_EXE 指定"}
        raw = ""
        version = None
        for flag in ("--help", "--version", "-v"):
            try:
                raw = self._run([flag], timeout=60)
            except BackendError:
                continue
            m = re.search(r"(\d+)\.(\d+)\.(\d+)", raw)
            if m:
                version = tuple(int(x) for x in m.groups())
                break
        ok = bool(version) and version >= MIN_CLI_VERSION
        return {
            "found": True,
            "exe": self.exe,
            "version": ".".join(map(str, version)) if version else None,
            "min_required": ".".join(map(str, MIN_CLI_VERSION)),
            "recommended": ".".join(map(str, RECOMMENDED_VERSION)),
            "cli_ready": ok,
        }

    def available(self) -> tuple[bool, str]:
        info = self.probe()
        if not info["found"]:
            return False, info["reason"]
        if not info["cli_ready"]:
            return False, (f"客户端版本 {info['version']} 低于 CLI 要求 {info['min_required']}；"
                           f"请升级到 {info['recommended']} 或更高")
        return True, f"EDA CLI 就绪：{info['version']}"

    def doctor(self) -> dict[str, Any]:
        """桥接健康检查：connected=false 仅表示编辑器未启动，不是错误。"""
        return self._extract_json(self._run(["doctor"], timeout=60))

    # ---- 会话 ------------------------------------------------------------
    def open_session(self, headless: bool = True) -> str:
        payload = self._extract_json(self._run(["open", "--headless", "true" if headless else "false"], timeout=180))
        sid = (payload.get("value") or {}).get("sessionId")
        if not sid:
            raise BackendError(f"未能取得会话 id：{json.dumps(payload, ensure_ascii=False)[:300]}")
        return str(sid)

    def close_session(self, sid: str) -> None:
        try:
            self._run(["session", "close", "--session", sid, "--destroy"], timeout=60)
        except BackendError:
            pass

    def invoke(self, sid: str, code: str, timeout: int = 120) -> dict[str, Any]:
        """用 --code-file 传源码，规避 Windows ~32KB 命令行长度限制。"""
        tmp = Path(tempfile.mkdtemp(prefix="wishcast_js_"))
        js_path = tmp / "invoke.js"
        js_path.write_text(code, encoding="utf-8")
        try:
            raw = self._run(["invoke", "--session", sid, "--code-file", str(js_path),
                             "--timeout", str(timeout * 1000)], timeout=timeout + 30)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        envelope = self._extract_json(raw)
        if not envelope.get("ok"):
            raise BackendError(f"invoke 失败：{json.dumps(envelope, ensure_ascii=False)[:400]}")
        return envelope.get("value") or {}

    # ---- 生成 ------------------------------------------------------------
    @staticmethod
    def _is_power_only(bom: list[dict[str, Any]] | None) -> bool:
        """纯电源小板（单颗电源芯片 + 周边，不含 MCU/接口/传感器）。"""
        if not bom:
            return False
        refs = {str(b.get("ref") or "").upper() for b in bom}
        parts = " ".join(str(b.get("part") or "") for b in bom).upper()
        return refs <= {"U1", "L1", "D1", "R_FB1", "R_FB2", "C_IN", "C_OUT",
                        "C_BST", "R_COMP", "C_COMP", "R_FREQ"} and any(
            t in parts for t in ("MT3608", "MP1584", "AMS1117"))

    @staticmethod
    def _dev_group(item: dict[str, Any], bom: list[dict[str, Any]] | None = None) -> int:
        """原理图功能分组序号（只影响摆位观感，不参与电气）。

        0=输入接口组（Type-C 等供电/信号入口 + CC 下拉）
        1=主芯片组（IC 及其周边定时/限流阻容、功率电感、二极管、LED）
        2=去耦稳压组（reason 带「去耦/稳压」的电容）
        3=输出组（排针、电池座等对外连接器）
        同组内保持 BOM 声明顺序（本身就是信号流向）。

        纯电源小板（BOM 只有单颗电源芯片 + 周边，不含 MCU/接口/传感器）改用
        **信号流分组**（2026-12-18 原理图优化；2026-12-19 第二版）：
          1 主功率链：输入电容 C_IN + 主功率级（U1/C_BST/L1/D1）
          2 补偿与反馈输出（R_COMP/C_COMP/R_FB1/R_FB2/C_OUT）
        第二版把原来拆成 2（补偿）和 3（反馈/输出）的两组合并到 2：反馈分压与
        补偿网络本来就是贴着主芯片 FB/COMP 脚摆的一组，分成两组的后果是组间
        GROUP_GAP(190) 把它们推成左右隔很远的两截。
        """
        ref = str(item.get("ref") or "").upper()
        kind = str(item.get("kind") or "")
        reason = str(item.get("reason") or "") + str(item.get("purpose") or "")
        if bom is not None:
            refs = {str(b.get("ref") or "").upper() for b in bom}
            power_only = refs <= {"U1", "L1", "D1", "R_FB1", "R_FB2", "C_IN", "C_OUT",
                                  "C_BST", "R_COMP", "C_COMP", "R_FREQ"}
            parts = " ".join(str(b.get("part") or "") for b in bom).upper()
            if power_only and any(t in parts for t in ("MT3608", "MP1584", "AMS1117")):
                if ref in {"C_IN", "U1", "C_BST", "L1", "D1"}:
                    return 1
                if ref in {"R_COMP", "C_COMP", "R_FREQ", "R_FB1", "R_FB2", "C_OUT"}:
                    return 2
            # USB 转串口板（CH340，2026-12-21 第三版）：主信号流排成一行
            # J1 → U1 → J2 → C_VCC。J1 与 U1 同排、垂直居中对齐后，Type-C 的
            # DP1/D+ 与 DN2/D- 恰好同高，能直连成真实导线（原来 J1 与 U1 分两行，
            # USB 数据线只能退化成 6 个孤立标签）。CC 下拉与 C_V3 放第二行：
            # CC 电阻在 J1 侧下方方便 CC1 直连，C_V3 在 U1 侧（V3 经标签）。
            if "CH340" in parts:
                if ref == "J1":
                    return 0
                if ref in {"U1", "C_VCC", "J2"}:
                    return 1
                if ref in {"R_CC1", "R_CC2", "C_V3"}:
                    return 2
        if kind == "connector":
            return 0 if ref == "J1" else 3
        if ref.startswith("R_CC"):
            return 0
        if kind == "capacitor" and ("去耦" in reason or "稳压" in reason):
            # 去耦电容跟主芯片同组就近摆（第二版）：单独成组会被 GROUP_GAP 甩到
            # 另一行远端（CH340 板实测 C_VCC/C_V3 离 U1 半张图，只靠标签连）
            return 1
        return 1

    @staticmethod
    def _diode_rot(ref: str, net_rules: list[dict[str, Any]]) -> int:
        """升压整流二极管是否转 180°：A 接 SW、K 接非地输出轨（VOUT）→ 180。

        升压拓扑（MT3608）VIN→L1→SW→D1→VOUT：库符号 SS34 的 K 在左、A 在右，
        正放时 VOUT 从右边阴极出去要绕回左边、SW 又从左边进阳极，两条多脚
        总线互相抢通道（boost7 实测 VOUT 无法成树）。转 180° 后 A 朝左接 SW、
        K 朝右接 VOUT，与信号流同向，配合行间候选可零交叉三树。
        降压续流二极管（MP1584：K 接 SW、A 接 GND）不满足条件，保持正放。
        """
        nets: dict[str, str] = {}
        for r in (net_rules or []):
            if str(r.get("ref") or "") == str(ref or ""):
                nets[str(r.get("pinName") or "").upper()] = str(r.get("net") or "")
        a_net, k_net = nets.get("A"), nets.get("K")
        if a_net == "SW" and k_net and k_net not in ("SW", "GND"):
            return 180
        return 0

    @classmethod
    def _layout_plan(cls, bom: list[dict[str, Any]]) -> tuple[dict[str, int], list[str]]:
        """摆位用分组 + 顺序：按 (功能组, BOM 原序) 稳定排序。

        分组只影响摆位观感、不参与电气（网表注入仍按位号找器件）。返回
        ({ref: grp}, 顺序 ref 列表)；plan_preview 等离线工具必须复用同一份规则，
        否则"看图优化"和真机摆的不是同一张图。
        """
        groups: dict[str, int] = {}
        for b in bom:
            groups[str(b.get("ref") or "")] = cls._dev_group(b, bom)
        refs_u = [str(b.get("ref") or "").upper() for b in bom]
        parts = " ".join(str(b.get("part") or "") for b in bom).upper()
        power_order = ["C_IN", "U1", "C_BST", "L1", "D1",
                       "R_COMP", "C_COMP", "R_FREQ", "R_FB1", "R_FB2", "C_OUT"]
        power_only = (set(refs_u) <= set(power_order) and
                      any(t in parts for t in ("MT3608", "MP1584", "AMS1117")))
        if power_only:
            if "MP1584" in parts:
                # 降压拓扑 SW→D1(阴极)→L1→VOUT：D1 排在 L1 前（都在主功率组内）。
                # 顺序反过来（L1 在 D1 前）时 L1 的 VOUT 右脚位于 SW 四脚干线中段下方，
                # VOUT 总线竖线必穿过 SW 水平干线被拒；D1 前置后 VOUT 从干线右端之外
                # 的 L1 右脚引出，SW/VOUT 两条 T 形干线各自成树、互不交叉。
                # 附属行顺序（2026-12-21 第三版）：R_FB2, C_OUT, R_FB1。R_FB1 的 FB 脚
                # 在右端朝外，FB 支线从最右侧引出（x=1100），不再穿过 SW/VOUT 两条干线；
                # 穷举 120 种附属行顺序后，这是主功率行保持自然信号流前提下的最少交叉
                # （4 处 → 1 处：仅 R_FB2 的 FB 支线穿 SW 干线），三棵总线树不变。
                # 2027-01-02 第四版：新增 R_FREQ（FREQ 到地定频电阻），排在同属 U1 外围的
                # C_COMP 之后、靠近附属行中段；主功率行 5 颗不变。
                power_order = ["C_IN", "U1", "C_BST", "D1", "L1",
                               "R_COMP", "C_COMP", "R_FREQ", "R_FB2", "C_OUT", "R_FB1"]
            # 同组内按信号流顺序（BOM 原序常把 C_IN 排在 L1/D1 之后）
            rank = {r: i for i, r in enumerate(power_order)}
            order = sorted(range(len(bom)),
                           key=lambda i: (groups.get(str(bom[i].get("ref") or ""), 1),
                                          rank.get(refs_u[i], 99), i))
        elif "CH340" in parts:
            # USB 转串口板：主行 J1 → U1 → J2 → C_VCC，附属行 R_CC1 → R_CC2 → C_V3
            # （与 _dev_group 的分组配套；顺序显式给出，不再按 BOM 原序）。
            # C_VCC 排在 J2 之后：放 J2 左边时它的 GND 符号和 J2 的 VBUS/GND 符号一起
            # 挤在 J2 左侧走廊，RXD 标签无处可放被迫贴引脚（实测 labelWarns=1）；
            # 换到 J2 右端后走廊清空，全部标签正常落位（labelWarns=0、lint 全 0）。
            uart_rank = {"J1": 0, "U1": 1, "J2": 2, "C_VCC": 3,
                         "R_CC1": 4, "R_CC2": 5, "C_V3": 6}
            order = sorted(range(len(bom)),
                           key=lambda i: (groups.get(str(bom[i].get("ref") or ""), 1),
                                          uart_rank.get(refs_u[i], 99), i))
        else:
            # 去耦电容贴主芯片对应引脚侧：C_V3 接左侧 V3 脚排芯片前，C_VCC 接
            # 右侧 VCC 脚排芯片后（CH340 板实测：两电容不再一起挂在芯片同一侧）。
            # 其它元件 rank 都是 0，仍按 BOM 原序稳定排序。
            side_rank = {"C_V3": -1, "C_VCC": 1}
            order = sorted(range(len(bom)),
                           key=lambda i: (groups.get(str(bom[i].get("ref") or ""), 1),
                                          side_rank.get(refs_u[i], 0), i))
        return groups, [str(bom[i].get("ref") or "") for i in order]

    # ---------------- 图纸信息（标题/设计说明） ----------------
    @staticmethod
    def _disp_w(s: str) -> int:
        """按显示宽度计数：中文/全角 2、其它 1。"""
        return sum(2 if ord(ch) > 0x2E80 else 1 for ch in str(s or ""))

    @classmethod
    def _wrap_disp(cls, text: str, width: int = 56, cont: str = "") -> list[str]:
        """按显示宽度折行（给左下角设计说明用，避免长需求压到标题栏）。

        英文/数字记号（R_FB2、MP1584EN、10uF、100k 这类）按整词不拆开，
        否则会折出 "R_F" / "B2" 这种读不懂的断词；中文逐字可断。
        """
        text = str(text or "").replace("\u00a0", "\x01")
        toks = re.findall(r"[A-Za-z0-9_./+\-µ%Ω\x01]+|\s+|.", text)
        out: list[str] = []
        cur = ""
        cur_w = 0
        cont_w = cls._disp_w(cont)

        def push_line(s: str) -> None:
            out.append(s.rstrip().replace("\x01", " "))

        for tk in toks:
            if not tk:
                continue
            if tk.isspace():
                if cur and not cur.endswith(" ") and cur_w + 1 <= width:
                    cur += " "
                    cur_w += 1
                continue
            tw = cls._disp_w(tk)
            if cur and cur_w + tw > width:
                push_line(cur)
                cur = cont + tk
                cur_w = cont_w + tw
                continue
            if not cur and cur_w + tw > width:
                # 单个超长词：按字符硬切
                for ch in tk:
                    cw = cls._disp_w(ch)
                    if cur and cur_w + cw > width:
                        push_line(cur)
                        cur = cont + ch
                        cur_w = cont_w + cw
                    else:
                        cur += ch
                        cur_w += cw
                continue
            cur += tk
            cur_w += tw
        if cur.strip():
            push_line(cur)
        return out

    @classmethod
    def _sheet_meta(cls, spec: Any, bom: list[dict[str, Any]], doc_no: str) -> dict[str, Any]:
        """图纸信息：标题（原理图/板子/图页名）+ 标题栏字段 + 左下角设计说明。

        标题栏默认全是 EDA 的 Schematic1 / Board1 / P1 与空白绘制/审阅，看起来像
        没画完的草稿。这里填成真实信息（2026-12-18 探针确认接口与字段可见性：
        Drawed/Reviewed/Part Number 保持 showTitle=false、showValue=true 只改值，
        额外打开 showTitle 会被 EDA 画到图框外）。
        """
        btype = str(getattr(spec, "board_type", "") or "generic")
        p = getattr(spec, "power", None)
        vin = getattr(p, "input_voltage_v", None) if p else None
        vout = getattr(p, "output_voltage_v", None) if p else None
        iout = getattr(p, "output_current_a", None) if p else None
        period_ms = getattr(spec, "period_ms", None)
        raw_title = str(getattr(spec, "title", "") or "").strip()

        kind_cn = {"boost": "升压电源", "buck": "降压电源", "timer_led": "定时闪烁板",
                   "usb_uart": "USB转串口板", "sensor_node": "传感采集板"}
        if btype in ("boost", "buck") and vin and vout:
            core = f"{vin:g}V转{vout:g}V"
            if iout:
                core += f" {iout:g}A"
            title = f"{core} {kind_cn[btype]}"
        elif btype == "timer_led":
            title = "555 呼吸灯板"
        elif btype == "usb_uart":
            title = "USB转串口板"
        elif raw_title:
            title = cls._wrap_disp(raw_title.replace("，", " ").replace(",", " "), 24)[0]
        else:
            title = "wishcast 电路"
        title = title.strip() or "wishcast 电路"

        # ---- 设计说明（左下角，按显示宽度 ≤56 折行；行数 ≤9） ----
        lines: list[dict[str, Any]] = [
            {"text": "设计说明 · wishcast 自动生成", "size": 14, "bold": True}]
        # 默认标题栏模板没有"图号"独立行（Part Number 字段往图框外画），图号/版本放进说明区
        lines.append({"text": f"图号：{doc_no} · 版本 V1.0", "size": 11, "bold": False})
        for ln in cls._wrap_disp("需求：" + (raw_title or title), 56, "　　　"):
            lines.append({"text": ln, "size": 11, "bold": False})

        params: list[str] = []
        topo_cn = {"boost": "升压", "buck": "降压", "timer_led": "定时（555）",
                   "usb_uart": "USB转串口", "sensor_node": "传感采集"}.get(btype, "通用")
        params.append(f"拓扑 {topo_cn}")
        if vin:
            params.append(f"输入 {vin:g}V")
        if vout:
            params.append(f"输出 {vout:g}V")
        if iout:
            params.append(f"输出电流 {iout:g}A")
        if period_ms:
            params.append(f"周期 {period_ms / 1000.0:g}s")
        for ln in cls._wrap_disp("参数：" + " · ".join(params), 56, "　　　"):
            lines.append({"text": ln, "size": 11, "bold": False})

        # 器件清单：位号 + 值/短型号（U1 MT3608、R_FB1 100k…）
        bits = []
        for b in bom:
            ref = str(b.get("ref") or "")
            val = str(b.get("value") or "").strip()
            if not val:
                val = str(b.get("part") or "").split()[0] if str(b.get("part") or "").split() else ""
            # 位号与值用不折行空格绑定（R_FB2 5.1k 不被折成两行），显示时还原成普通空格
            bits.append(f"{ref}\u00a0{val}" if val else ref)
        for ln in cls._wrap_disp("器件：" + " · ".join(bits), 56, "　　　"):
            lines.append({"text": ln, "size": 11, "bold": False})
        lines = lines[:9]

        return {
            "title": title,
            "schematic": title,
            "board": title,
            "page": "主图",
            # 绘制/审阅栏格窄（约 5 个汉字宽）：长串会折行溢出单元格；图号/版本写进说明区
            "drawed": "wishcast",
            "reviewed": "待人工复核",
            "partNumber": doc_no,
            "version": "V1.0",
            "notes": lines,
            "notesLeft": 70,
            "notesTop": 238,
        }

    @staticmethod
    def _search_key(item: dict[str, Any]) -> str:
        """把 BOM 行映射成元件库搜索关键词。

        库里搜的是器件名/型号，不是我们的功能描述。规则：
        - 阻容（RES / CAP 开头）用「型号/值」，如 5.1k、10uF
        - LED 统一搜 LED（BOM 里写的是颜色+封装，库名不含"红色"）
        - 其余取器件名第一段，如「NE555 定时器」→ NE555
        """
        part = str(item.get("part") or "").strip()
        value = str(item.get("value") or "").strip()
        head = part.split()[0] if part.split() else ""
        if head.upper() in {"RES", "CAP", "电阻", "电容"}:
            return value
        if "LED" in part.upper():
            return "LED"
        return head or value

    @staticmethod
    def _net_rules(bom: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """生成「位号 + 引脚名 -> 网络名」规则，供 EDA 侧注入网表。

        引脚名取自元件库真实数据（本机 v4.1.126 实测采集），不是照数据手册猜的：
        - MT3608   SOT23-6：1=SW 2=GND 3=FB 4=EN 5=IN 6=NC
        - MP1584EN SOIC-8-EP：1=SW 2=EN 3=COMP 4=FB 5=GND 6=FREQ 7=VIN 8=BST 9=EP
        - AMS1117  SOT-223：1=ADJ(GND) 2=VOUT 3=VIN 4=VOUT
        - SHT30    DFN-8-EP：1=SDA 2=ADDR 3=ALERT 4=SCL 5=VDD 6=nRESET 7=R 8=VSS 9=EP
        - STM32F103C8T6 LQFP-48：1=VBAT 7=NRST 44=BOOT0，电源脚名是 VDD_1~3/VSS_1~3/VDDA/VSSA
        - SS34     SMA：1=K 2=A；功率电感：1/2；NE555：RST/RESET 两种写法都有
        - LED 0805：引脚名是符号 "+"/"-"，名字匹配会退化，只能按引脚号（#1/#2）
        位号用 BOM 的设计位号；EDA 会自动重排（电阻常被编成 U3），
        故注入前必须用放置返回的 designator 映射，不能拿 ref 直接比。

        规则按「电源拓扑」分块：先看板上有哪颗主芯片，再决定接线。
        曾经按位号平铺，导致升压板的 D1（肖特基）被 555 的 LED 规则连到 LED_A、
        C_IN/C_OUT 被当成去耦电容接到 VBAT——所以拓扑判定必须是显式的 if 块。
        """
        refs = {str(b.get("ref") or "") for b in bom}
        parts = " ".join(str(b.get("part") or "") for b in bom).upper()
        rules: list[tuple[str, str, str]] = []

        VBAT, VBUS, GND = "VBAT", "VBUS", "GND"
        CONT_BYP = "CONT_BYP"
        VIN, VOUT = "VIN", "VOUT"
        SW, FB, BST, COMP, COMP_MID = "SW", "FB", "BST", "COMP", "COMP_RC"
        FREQ = "FREQ"  # MP1584 的 FREQ 定频脚网络（经 R_FREQ 到地）
        TIMING, DISCH, OUT_A, LED_A, PROG = "TIMING", "DISCH", "OUT_A", "LED_A", "PROG"
        CC1, CC2 = "CC_1", "CC_2"
        SDA, SCL, VCC3 = "SDA", "SCL", "3V3"

        # ---- 555 呼吸灯 ----
        if "555" in parts:
            for b in bom:
                ref = str(b.get("ref") or "")
                if "555" in str(b.get("part") or "").upper():
                    # 不同 555 符号的复位脚名不一致（C504549 写 RESET，C7593 写 RST）
                    # CONT 不能直接接地：它是内部 5k×3 分压链的 2/3Vcc 抽头，
                    # 硬接地会把该点拉到 0V，两个比较器的参考同时变 0V
                    # （THRES>0 即复位、TRIG 需 <0 才置位），触发器永不翻转，
                    # 555 不振荡、LED 永不亮。标准做法是经 0.01~0.1µF 旁路到地。
                    rules += [
                        (ref, "VCC", VBAT), (ref, "GND", GND), (ref, "RST|RESET", VBAT),
                        (ref, "CONT", CONT_BYP), (ref, "OUT", OUT_A),
                        (ref, "TRIG", TIMING), (ref, "THRES", TIMING), (ref, "DISCH", DISCH),
                    ]
            for ref in ("BT1", "R1", "R2", "R3", "R_PROG", "C1", "C2"):
                if ref not in refs or ref == "R_PROG":
                    # R_PROG 属于充电块（见下），这里跳过，避免同一引脚被两条规则重复注入
                    continue
                if ref == "BT1":
                    rules += [(ref, "1", VBAT), (ref, "2", GND)]
                elif ref == "R1":
                    rules += [(ref, "1", VBAT), (ref, "2", DISCH)]
                elif ref == "R2":
                    rules += [(ref, "1", DISCH), (ref, "2", TIMING)]
                elif ref == "R3":
                    rules += [(ref, "1", OUT_A), (ref, "2", LED_A)]
                elif ref == "R_PROG":
                    rules += [(ref, "1", PROG), (ref, "2", GND)]
                elif ref == "C1":
                    rules += [(ref, "1", TIMING), (ref, "2", GND)]
                elif ref == "C2":
                    # CONT 的旁路电容：把 2/3Vcc 抽头经它接地，滤掉注入基准的干扰。
                    # 它绝不能落到"电源去耦"的兜底分支（那会一端接 VBAT，CONT 就没旁路了）。
                    rules += [(ref, "1", CONT_BYP), (ref, "2", GND)]
            # 该板的其余电容都是电源去耦：一端在轨上、一端地
            # （C1 是定时电容、C2 是 CONT 旁路、C4 在充电输入侧，都不在此列）
            for b in bom:
                ref = str(b.get("ref") or "")
                if ref.startswith("C") and ref not in ("C1", "C2", "C4"):
                    rules += [(ref, "1", VBAT), (ref, "2", GND)]
            if "D1" in refs:
                # 实测（NCD0805R1 / C84256）：引脚名是 "+"/"-"，只能按引脚号：1=k、2=a
                rules += [("D1", "#2", LED_A), ("D1", "#1", GND)]

        # ---- Type-C 受电 + 锂电充电 ----
        if "J1" in refs:
            # Type-C 16P 的引脚名实测为 VBUS / GND / CC1 / CC2
            rules += [("J1", "VBUS", VBUS), ("J1", "GND", GND),
                      ("J1", "CC1", CC1), ("J1", "CC2", CC2),
                      ("R_CC1", "1", CC1), ("R_CC1", "2", GND),
                      ("R_CC2", "1", CC2), ("R_CC2", "2", GND)]
        if "TP4056" in parts:
            for b in bom:
                ref = str(b.get("ref") or "")
                if "TP4056" in str(b.get("part") or "").upper():
                    rules += [
                        (ref, "VCC", VBUS), (ref, "BAT", VBAT), (ref, "GND", GND),
                        (ref, "PROG", PROG), (ref, "CE", VBUS), (ref, "TEMP", GND),
                    ]
            rules += [("R_PROG", "1", PROG), ("R_PROG", "2", GND)]
            if "C4" in refs:
                rules += [("C4", "1", VBUS), ("C4", "2", GND)]

        # ---- USB 转串口（CH340C）----
        # 引脚名实测（--export-facts C84681）：1=GND 2=TXD 3=RXD 4=V3 5=D+ 6=D-
        # 7=NC. 8=OUT# 9~14=CTS#/DSR#/RI#/DCD#/DTR#/RTS# 15=R232 16=VCC。
        # 调制解调器信号脚与 NC./OUT#/R232 按设计不接线（悬空在 DRC 报 review 级，
        # 与其他板的"设计允许悬空脚"同一口径，不是错误）。
        if "CH340" in parts:
            for b in bom:
                ref = str(b.get("ref") or "")
                if "CH340" in str(b.get("part") or "").upper():
                    rules += [
                        (ref, "VCC", VBUS), (ref, "GND", GND),
                        (ref, "D+", "UDP"), (ref, "D-", "UDN"),
                        (ref, "TXD", "TXD"), (ref, "RXD", "RXD"),
                        (ref, "V3", "V3"),
                    ]
            # Type-C 数据脚实测为 DP1/DN1/DP2/DN2（--export-facts C165948），
            # 与 CH340 的 D+/D- 名字不同——这正是"引脚名必须实测"的原因。
            # UFP 两侧数据脚都要接：只接一侧，线缆反过来插就没有数据。
            rules += [
                ("J1", "DP1", "UDP"), ("J1", "DP2", "UDP"),
                ("J1", "DN1", "UDN"), ("J1", "DN2", "UDN"),
                ("C_VCC", "1", VBUS), ("C_VCC", "2", GND),
                ("C_V3", "1", "V3"), ("C_V3", "2", GND),
                ("J2", "#1", VBUS), ("J2", "#2", "TXD"),
                ("J2", "#3", "RXD"), ("J2", "#4", GND),
            ]

        # ---- 升压（MT3608）----
        # 拓扑：VIN -> L1 -> SW，SW 经 D1 整流到 VOUT，FB 分压取自 VOUT，EN 拉高到 VIN
        if "MT3608" in parts:
            rules += [
                ("U1", "IN", VIN), ("U1", "GND", GND), ("U1", "SW", SW),
                ("U1", "EN", VIN), ("U1", "FB", FB),
                ("L1", "1", VIN), ("L1", "2", SW),
                ("D1", "A", SW), ("D1", "K", VOUT),
                ("R_FB1", "1", VOUT), ("R_FB1", "2", FB),
                ("R_FB2", "1", FB), ("R_FB2", "2", GND),
                ("C_IN", "1", VIN), ("C_IN", "2", GND),
                ("C_OUT", "1", VOUT), ("C_OUT", "2", GND),
            ]

        # ---- 降压（MP1584，非同步）----
        # 拓扑：VIN -> SW，SW -> L1 -> VOUT，D1 续流（K 接 SW、A 接地），
        # BST 自举电容跨在 BST-SW 之间，COMP 外接 RC 补偿。EP 焊盘必须接地。
        elif "MP1584" in parts:
            rules += [
                ("U1", "VIN", VIN), ("U1", "GND", GND), ("U1", "SW", SW),
                ("U1", "EN", VIN), ("U1", "FB", FB), ("U1", "BST", BST),
                ("U1", "COMP", COMP),
                # FREQ 不能悬空：手册要求经 Rfreq 到地设定开关频率（100k → ≈900kHz）。
                # 2026-12-29 仿真核对发现该脚一直悬空、BOM 无定频电阻，频点无定义。
                ("U1", "FREQ", FREQ),
                ("U1", "#9", GND),
                ("L1", "1", SW), ("L1", "2", VOUT),
                ("D1", "K", SW), ("D1", "A", GND),
                ("R_FB1", "1", VOUT), ("R_FB1", "2", FB),
                ("R_FB2", "1", FB), ("R_FB2", "2", GND),
                ("C_BST", "1", BST), ("C_BST", "2", SW),
                ("R_COMP", "1", COMP), ("R_COMP", "2", COMP_MID),
                ("C_COMP", "1", COMP_MID), ("C_COMP", "2", GND),
                ("R_FREQ", "1", FREQ), ("R_FREQ", "2", GND),
                ("C_IN", "1", VIN), ("C_IN", "2", GND),
                ("C_OUT", "1", VOUT), ("C_OUT", "2", GND),
            ]

        # ---- 降压（AMS1117 LDO）----
        # SOT-223 有两个 VOUT 脚，靠名字只会匹配到第一个，所以四个脚全按引脚号定位
        elif "AMS1117" in parts:
            rules += [
                ("U1", "#3", VIN), ("U1", "#2", VOUT), ("U1", "#4", VOUT), ("U1", "#1", GND),
                ("C_IN", "1", VIN), ("C_IN", "2", GND),
                ("C_OUT", "1", VOUT), ("C_OUT", "2", GND),
            ]

        # ---- 主控 / 传感器 / I2C ----
        # 引脚名实测：STM32F103C8T6 是 VDD_1/2/3、VSS_1/2/3、VDDA/VSSA、PB6/PB7；
        # SHT30 是 1=SDA 2=ADDR 3=ALERT 4=SCL 5=VDD 6=nRESET 7=R 8=VSS 9=EP
        for b in bom:
            ref = str(b.get("ref") or "")
            part = str(b.get("part") or "").upper()
            if "STM32" in part:
                rules += [
                    (ref, "VDD_1", VCC3), (ref, "VDD_2", VCC3), (ref, "VDD_3", VCC3),
                    (ref, "VDDA", VCC3),
                    (ref, "VSS_1", GND), (ref, "VSS_2", GND), (ref, "VSS_3", GND),
                    (ref, "VSSA", GND),
                    # VBAT（LQFP-48 第 1 脚）此前没有规则：备份域靠内部从 VDD 切换也能跑，
                    # 所以从没被发现 —— 但 RTC/备份寄存器一旦 VDD 掉电就丢，且悬空脚在
                    # PCB 侧等于一颗没人认领的焊盘。2026-12-13 定为**接 3V3**：规范做法，
                    # 代价只有一根线，不必等"以后要 RTC 时再说"。
                    (ref, "VBAT", VCC3),
                    (ref, "BOOT0", GND), (ref, "NRST", VCC3),
                    (ref, "PB6", SCL), (ref, "PB7", SDA),
                ]
            elif "SHT30" in part:
                # 规则外审计（v37/v38）在这里抓出两个真实缺陷，都是"少了就随机坏、不好查"那类：
                # · nRESET（6）：低有效复位输入，数据手册要求不用时接 VDD。悬空是高阻输入，
                #   噪声一拉低传感器就复位 —— 表现为偶发读失败，不像没接那样必定失败。
                #   名字按脚名匹配而不是 #6：这颗料换符号时脚号会变，"nRESET" 才是身份。
                # · EP（9）：DFN-8 散热焊盘，既是热通路也是机械固定与回流路径。悬空时 8 个
                #   周边焊盘要独吞全部热阻。这里用 "EP|PAD" 两套名字：不同符号把它写成
                #   EP 或 PAD，只认一种会在换符号时静默失效（本文件里这类错已犯过多次）。
                # · R（7）：Sensirion SHT3x-DIS 数据手册（Table 7）写明
                #   "No electrical function; to be connected to VSS" —— 没有电气功能，
                #   但手册要求接 VSS。此前留在"待定"（decide）一年多，v43 审计仍报
                #   `decide 1`（U4.7 SHT30 R）。定案：接 GND，不再挂在待定清单里。
                rules += [(ref, "SDA", SDA), (ref, "SCL", SCL),
                          (ref, "VDD", VCC3), (ref, "VSS", GND),
                          (ref, "nRESET", VCC3), (ref, "EP|PAD", GND),
                          (ref, "R", GND)]
            elif "OLED" in part:
                # 0.96 寸 I2C OLED 模块：1=GND 2=VCC 3=SCL 4=SDA（2026-12-11 库实测）。
                # 这条规则此前**完全缺失**，后果不是"少接几根线"：OLED 的 4 个脚在原理图侧
                # 一个网都没接，而 pin_check 只统计"有规则的脚"，于是 50/50 全绿、DRC 0、
                # 覆铜 2/2，一块声称"带 OLED 显示"的板子实际什么都没接上。
                # 现在只有一个能发现它的地方：PCB 侧的 _unwired_refs，而它只印一句警告。
                rules += [(ref, "GND", GND), (ref, "VCC", VCC3),
                          (ref, "SCL", SCL), (ref, "SDA", SDA)]
            elif ref.startswith("C_MCU"):
                # 主控去耦电容：一端 3V3、一端地。
                # 这两条规则此前一直缺失（2026-12-10 探针实测），后果不是"少接两根线"：
                # 电容焊盘在 PCB 侧完全没有网络，布局引擎不知道它归谁，只能随机摆，
                # 去耦等于没有。而 pin_check 46/46 校验的是引脚名对不对、
                # DRC 校验的是间距，**两者都看不见"这颗件悬空"**。
                # 只有 _unwired_refs 能发现，而它当时只印了一句警告、不阻断。
                rules += [(ref, "1", VCC3), (ref, "2", GND)]
        if "R_PU1" in refs:
            rules += [("R_PU1", "1", SDA), ("R_PU1", "2", VCC3),
                      ("R_PU2", "1", SCL), ("R_PU2", "2", VCC3)]

        return [{"ref": r, "pinName": p, "net": n} for (r, p, n) in rules]

    @staticmethod
    def _known_templates() -> list[tuple[str, str]]:
        """已内置接线模板的器件 → 拓扑名。新人换器件时把这张表直接摊给他看。"""
        return [
            ("NE555 / LM555", "定时（呼吸灯）"),
            ("TP4056", "锂电充电 + Type-C 受电"),
            ("CH340C", "USB 转串口"),
            ("MT3608", "升压"),
            ("MP1584", "非同步降压"),
            ("AMS1117", "LDO 线性稳压"),
            ("STM32 / SSD1306 / AHT20", "MCU + OLED + I2C 传感器"),
        ]

    @classmethod
    def _rules_diagnosis(cls, bom: list[dict[str, Any]]) -> str:
        """规则为空时的可执行诊断。

        实测：只要 BOM 里没有模板认得的主芯片型号，`_net_rules` 返回 0 条，
        元件照样放上去、线一条不画——新人看到的是一块"放置 10/10 全成功"却没接线的板。
        这比直接报错更坑，所以这里在启动 EDA 之前就拒绝，并说清楚下一步能做什么。
        """
        parts = sorted({str(b.get("part") or b.get("value") or "").strip()
                        for b in bom if (b.get("part") or b.get("value"))})
        # 必须按"型号开头"判，不能用子串：substring 匹配会让 CAP 100nF 因为含 "AP" 被当成电源芯片
        chips = [p for p in parts
                 if re.match(r"^(MP|TPS|SY|LM|AMS|MT|RT|XL|AP|SGM|JW)\d", p.upper())]
        lines = [
            "无法生成接线规则：没有一颗器件能匹配到内置的电源拓扑模板。",
            "（默认会先试一次「规则推断」：按引脚功能签名 + 立创库拓扑字段判断；"
            "看到这段说明是推断也失败了，或你加了 --no-infer）",
            f"这块板的器件：{'、'.join(parts[:8])}" + ("…" if len(parts) > 8 else ""),
        ]
        if chips:
            lines.append(f"其中疑似电源芯片：{'、'.join(chips[:4])} —— 型号不在模板里。")
        lines.append("已内置模板：" + "；".join(f"{k}（{v}）" for k, v in cls._known_templates()))
        lines.append("三条可选的路：")
        lines.append("  1) 换回模板内的型号（参数、封装、引脚名都已真机验证过，最稳）")
        lines.append("  2) 给推断层一个拓扑：--topology buck|boost|linear（引脚签名认得出、只是分不清升压降压时有用），"
                     "或为该型号补一段引脚映射：_net_rules() 里按拓扑加一个 if 块，"
                     "引脚名照器件库里的真实名字写（同名芯片不同符号也可能写成 IN/VIN、RST/RESET）")
        lines.append("  3) 先看选型与参数对不对：加 --backend mock，它会跑完整流水线但不碰原理图")
        return "\n".join(lines)

    @staticmethod
    def _decoupling_pairs(bom: list[dict[str, Any]]) -> dict[str, str]:
        """设计阶段声明的去耦配对：{电容位号: 被服务的 IC 位号}。

        为什么必须声明：3V3 上同时挂 MCU 和传感器是常态，PCB 侧从网表反推
        「这颗 100nF 是给谁的」几乎必然多义——2026-12-10 实测 k2 板 6 颗电容
        按「网上只有唯一 IC」推断，0 颗能配对，全部卡在「多义」。
        而选型时就知道了：加 C_MCU1 的理由就是「主控去耦」。
        把这份意图带进 PCB 阶段，比在几何上猜可靠。
        """
        out: dict[str, str] = {}
        for b in bom:
            ref = str(b.get("ref") or "")
            for_ref = str(b.get("for") or b.get("for_ref") or "").strip()
            if ref.startswith("C") and for_ref:
                out[ref] = for_ref
        return out

    @staticmethod
    def _unwired_refs(bom: list[dict[str, Any]], rules: list[dict[str, Any]]) -> list[str]:
        """有规则但整颗器件没被覆盖的位号。换电感/二极管时最容易出现：板子能跑，但某颗件悬空。"""
        covered = {str(r.get("ref") or "") for r in rules}
        return sorted({str(b.get("ref") or "") for b in bom} - covered)

    def repair_existing(self, project_uuid: str, bom: list[dict[str, Any]],
                        out_dir: Path, repair: bool = True) -> dict[str, Any]:
        """修一个**已存在**的工程：按同一套规则复核引脚网络，错接就删掉重画。

        只做复核与修复，不重建元件、不改布局。用途有两个：
          1. 板子在 EDA 里被人改乱了（挪了线、删了符号），一条命令救回来；
          2. 生成后关掉会话再打开，确认"接线落盘后仍然正确"——这是最容易被忽略的回归。
        期望网络来自同一份 `_net_rules(bom)`，所以要求同时给出原始需求文本。
        """
        ok, msg = self.available()
        if not ok:
            raise BackendError(msg)

        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        net_rules = self._net_rules(bom)
        if not net_rules:
            raise BackendError(self._rules_diagnosis(bom))

        cfg = {
            "projectId": project_uuid,
            "netRules": net_rules,
            "repair": bool(repair),
            "grid": 5,
            "page": {"w": 1169, "h": 826},
        }
        code = _render_js(_REPAIR_ONLY_JS, cfg)

        _progress("正在打开 EDA 无界面会话…")
        sid = self.open_session(headless=True)
        try:
            time.sleep(3)
            _ts = time.monotonic()
            with _heartbeat("EDA 复核阶段"):
                result = self.invoke(sid, code, timeout=240)
            _progress(f"EDA 复核阶段结束（{time.monotonic() - _ts:.0f}s）")
        finally:
            self.close_session(sid)

        if result.get("error"):
            raise BackendError(f"修复失败（stage={result.get('stage')}）：{result['error']}")

        pc = _apply_float_policy(result.get("pinCheck") or {}, bom,
                                 result.get("netRulesMissed"))
        rep = result.get("repair") or {}
        out = {
            "backend": "lceda",
            "project_uuid": project_uuid,
            "steps": result.get("steps"),
            "net_rules_applied": result.get("netRulesApplied"),
            "net_rules_missed": result.get("netRulesMissed") or [],
            # 注入未命中后刷新重试的逐次结果：事后要能回答"重试到底有没有用"，
            # 而不是只留一个成功率（v39 的 53/57 就是这么说不清的）。
            "net_rules_retry": result.get("netRulesRetry") or [],
            # 同名引脚被合并（Type-C 两个 VBUS、AMS1117 两个 VOUT）——合并本身对，
            # 但若符号里同名脚其实是不同信号，这条就是唯一的线索。
            "multi_pin_rules": result.get("multiPinRules") or [],
            "pin_count": result.get("pinCount"),
            "comps_missing": result.get("compsMissing") or [],
            "pin_check": pc,
            "pin_nets": result.get("pinNets") or {},
            "repair": rep or None,
            "persist": result.get("persist"),
        }
        (out_dir / "repair_report.json").write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    def revise_existing(self, project_uuid: str | None, bom: list[dict[str, Any]],
                        out_dir: Path, revision: dict[str, Any],
                        repair: bool = True) -> dict[str, Any]:
        """在**已有工程**上做增量改版：只换变化的元件、只重建受影响网络。

        未变的元件、导线、网络符号都不碰——这是 G14 与"整板重建"的本质区别。
        元件按原坐标放回（布局锁定），因此改版不会打乱用户已经调好的位置。
        """
        ok, msg = self.available()
        if not ok:
            raise BackendError(msg)
        if not project_uuid:
            raise BackendError("增量改版需要 --revise-from 基线目录里的 eda_project.json（工程 UUID）")
        sub = revision.get("subgraph") or {}
        if revision.get("verdict") != "incremental":
            raise BackendError(f"非增量计划（{revision.get('verdict')}）不能在已有工程上执行")

        net_rules = self._net_rules(bom)
        if not net_rules:
            raise BackendError(self._rules_diagnosis(bom))
        devices = [
            {"ref": b["ref"], "key": self._search_key(b), "pkg": b.get("package"),
             "lcsc": b.get("lcsc"), "pin": b.get("lcsc_pn"),
             "value": b.get("value"), "minV": b.get("min_v"),
             "noFuzzy": bool(b.get("no_fuzzy"))}
            for b in bom if str(b.get("ref") or "") in set(sub.get("changed_refs") or [])
        ]
        cfg = {
            "projectId": project_uuid,
            "netRules": net_rules,
            "repair": bool(repair),
            "grid": 5,
            "page": {"w": 1169, "h": 826},
            "revision": {
                "changedRefs": sub.get("changed_refs") or [],
                "removedRefs": sub.get("removed_refs") or [],
                "affectedNets": sub.get("affected_nets") or [],
            },
            "devices": devices,
        }
        # 增量改版：注入"替换变化元件"步骤，并把自愈范围限制在受影响网络上。
        # 原来这里靠 .replace() 匹配 JS 源码里的中文注释来改写，源码一格式化
        # 就静默失效——改版会退化成全量重算，不报错、只是结果不对。
        code = _render_js(
            _REPAIR_ONLY_JS,
            cfg,
            step0=_REVISE_STEP0_JS,
            repair_scope=(
                "pc.items.filter((it) => affectedNets[it.expect] || "
                "(it.actual && affectedNets[it.actual]))"
            ),
        )

        _progress("正在打开 EDA 无界面会话…")
        sid = self.open_session(headless=True)
        try:
            time.sleep(3)
            _ts = time.monotonic()
            with _heartbeat("EDA 复核阶段"):
                result = self.invoke(sid, code, timeout=240)
            _progress(f"EDA 复核阶段结束（{time.monotonic() - _ts:.0f}s）")
        finally:
            self.close_session(sid)

        if result.get("error"):
            raise BackendError(f"增量改版失败（stage={result.get('stage')}）：{result['error']}")

        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        pc = _apply_float_policy(result.get("pinCheck") or {}, bom,
                                 result.get("netRulesMissed"))
        rp = result.get("repair") or {}
        # 把计划摘要并进执行报告，单看一个文件就能还原"改了什么、波及哪些网络"
        dev_by_ref = {d["ref"]: d for d in devices}
        replaced = result.get("replaced") or []
        for act in replaced:
            if act.get("action") != "placed":
                continue  # deleted 记录保留 JS 原样，不塞入新值造成误读
            d = dev_by_ref.get(act.get("ref")) or {}
            if not act.get("part_number") and d.get("pin"):
                act["part_number"] = d["pin"]  # 多数电阻是"按料号命中"，不是按立创编号
            if not act.get("lcsc") and d.get("lcsc"):
                act["lcsc"] = d["lcsc"]
            if not act.get("value") and d.get("value"):
                act["value"] = d["value"]
        out = {
            "backend": "lceda",
            "kind": "revision",
            "verdict": revision.get("verdict"),
            "project_uuid": project_uuid,
            "requirement_changes": revision.get("requirement_changes") or [],
            "bom_changes": revision.get("bom_changes") or [],
            "changed_refs": sub.get("changed_refs") or [],
            "affected_nets": sub.get("affected_nets") or [],
            "notes": revision.get("notes") or [],
            "steps": result.get("steps"),
            "replaced": replaced,
            "replace_errors": result.get("replaceErrors") or [],
            "replace_missed": result.get("replaceMissed") or [],
            "pin_check": pc,
            "repair": rp or None,
            "reuse_ratio": sub.get("reuse_ratio"),
            "persist": result.get("persist"),
            "persist_note": ("改版路径不显式等待落盘；以重开工程后的 pin_check 为准"
                             if result.get("persist") == "notApplicable" else None),
        }
        (out_dir / "revision_report.json").write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    def generate(self, spec: DesignSpec, bom: list[dict[str, Any]], out_dir: Path,
                 route_mode: str = "own", stub: int = 20,
                 repair: bool = True, fault: dict[str, Any] | None = None,
                 infer: bool = True, topology: str | None = None,
                 pcb: bool = True, pcb_layers: int = 2,
                 pcb_rounds: int = 3) -> dict[str, Any]:
        """route_mode: 'own' 走自研网格对齐布线；'auto' 退回 EDA autoRouting（仅对照实验用）。

        infer/topology: 模板认不出主芯片时，按「引脚功能签名 + 库拓扑字段」推断接线。
        证据不足时不会猜——在 EDA 侧放置元件之前就停下并说明缺什么。
        pcb: 原理图成功后继续推进 PCB 阶段（布局/布线/覆铜/丝印/制造三件套），
        让「许愿 → 可下单文件」成为默认输出。失败不吞：pcb.verdict=FAILED + pcb_error，
        但不回滚已交付的原理图。
        """
        ok, msg = self.available()
        if not ok:
            raise BackendError(msg)

        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        route_mode = "auto" if route_mode == "auto" else "own"
        import_stub = int(stub) - int(stub) % 5 or 20

        net_rules = self._net_rules(bom)
        # 模板为空时不再直接拒绝：交给 EDA 侧的推断层试一次（那时才拿得到真实引脚名）。
        # 关掉推断（--no-infer）则立刻拒绝，避免白开一次 EDA。
        if not net_rules and not infer:
            raise BackendError(self._rules_diagnosis(bom))
        unwired = self._unwired_refs(bom, net_rules) if net_rules else []

        stamp = time.strftime("%Y%m%d_%H%M%S")
        friendly = f"wishcast_{stamp}"
        # 工程名仅允许 a-zA-Z0-9-，友好名可含中文
        proj_name = f"wishcast-{stamp}".replace("_", "-")

        # 元件布局不再在这里定坐标：固定列距对宽体符号是失效的
        # （STM32F103C8T6 符号 170×250、OLED 模块更宽，270×160 的格子装不下，
        #   放上去直接触发 OBJECTOUTSIDESHEET）。改由 EDA 侧先取 lib_Symbol.getGeometry
        # 的 fullBBox 真实占位，再按行装箱，见模板的「阶段 2：按真实尺寸装箱」。
        grp_map, order_refs = self._layout_plan(bom)
        by_ref = {str(b.get("ref") or ""): b for b in bom}
        devices = []
        for ref in order_refs:
            b = by_ref.get(ref)
            if b is None:
                continue
            grp_of_b = grp_map.get(str(b.get("ref") or ""), 1)
            # 输入接口转 180°（引脚朝左→朝右直对后级）
            rot_b = 180 if (str(b.get("kind") or "") == "connector" and grp_of_b == 0) else 0
            # 升压整流二极管 D1 转 180°（A 接 SW、K 接输出轨 -> 阳极朝左、阴极朝右，
            # 与 L1→SW→D1→VOUT 信号流同向；见 _diode_rot）
            if not rot_b:
                rot_b = self._diode_rot(str(b.get("ref") or ""), net_rules)
            devices.append({
                "ref": b["ref"],
                "key": self._search_key(b),
                # 封装必须一起传：只按名字搜会把电位器当电阻、把直插灯珠当 0805
                "pkg": b.get("package"),
                # 立创定位三件套：编号优先、料号次之、值和耐压用于落地前自校验
                "lcsc": b.get("lcsc"),
                "pin": b.get("lcsc_pn"),
                "value": b.get("value"),
                "minV": b.get("min_v"),
                # 模块类（OLED/模组）不许走关键词兜底：MODULE 是通用封装描述，
                # 后端会跳过封装过滤并拿搜索结果第一条（实测把 OLED 抓成 SIP-2P 的 LED）。
                "noFuzzy": bool(b.get("no_fuzzy")),
                # 原理图功能分组（摆位观感）：0 输入接口 / 1 主芯片周边 / 2 去耦 / 3 输出
                # （纯电源小板改为 信号流分组，见 _dev_group）
                "grp": grp_of_b,
                # 输入接口旋转 180°：这类符号（Type-C 等）引脚全部朝左，而电路在右侧，
                # 不转的话每根线都要绕过本体半圈（实测 CC1 直连失败回退成"孤线+标签"，
                # 观感像没接）。旋转后引脚朝右直对后级，连线短而顺——人画图就是这么放的。
                "rot": rot_b,
            })

        sheet = self._sheet_meta(spec, bom, doc_no=f"wishcast-{proj_name[len('wishcast-'):]}")
        cfg = {
            "name": friendly,
            "desc": f"{spec.title}（wishcast 自动生成）",
            # 用正斜杠：实测 EDA 侧对反斜杠拼接的目录串返回 false，正斜杠稳定可写
            "outDir": out_dir.as_posix(),
            "devices": devices,
            # 接线走「网表注入 + 自研网格对齐布线」：先注入 位号+引脚名 -> 网络名 定住网络归属，
            # 再读回每个引脚的绝对坐标，由 wishcast/router.js 算正交折线并逐网络写回。
            # routeMode='auto' 时退回 EDA 的 autoRouting（只用于对照实验）。
            "netRules": net_rules,
            # 推断层：模板规则为空时启用。topology 用来覆盖"证据不足"的情形（buck|boost|linear）
            "infer": {"enabled": bool(infer), "topology": topology or None,
                      "templateRules": len(net_rules)},
            "routeMode": route_mode,
            # 多脚网络真实连线（T 形干线树）：信号/电源 ≥3 脚同网优先整棵树 + 1 个标签/符号
            "busWiring": True,
            # 布局：附属行左端对齐首行主芯片（见 layout.js anchorRows）
            "anchorRows": True,
            # 纯电源板行距加大（60→140）：两行铺开占满图纸中段，行间也留得下
            # 反馈/输出的连线通道；接口板（uart 等）保持 60，J1 与 U1 不能离远
            "gapY": 140 if self._is_power_only(bom) else None,
            # 图纸信息：原理图/板/图页改名 + 标题栏 + 左下角设计说明（不参与电气）
            "sheet": sheet,
            # 自愈开关：引脚复核发现错接后，删掉污染源并重画（--no-repair 可关）
            "repair": bool(repair),
            # 故障注入（自测用）：{"ref":"U1","pinNumber":"1","net":"VOUT"}
            "fault": fault or None,
            # 原理图网格 5 单位（0.05in）；A4 横向约 1169×826
            "grid": 5,
            "stub": import_stub,
            "page": {"w": 1169, "h": 826},
            "files": [
                {"name": "bom.csv", "text": self._bom_csv(bom, (budget_plan(
                    bom, (spec.constraints or {}).get("max_cost_cny")) or {}).get("note", ""))},
                {"name": "eda_project.json", "text": json.dumps({
                    "generated_at": stamp,
                    "generator": "wishcast",
                    "friendly_name": friendly,
                    "project_name": proj_name,
                    "board_type": spec.board_type,
                    "bom_items": len(bom),
                    "devices_to_place": len(devices),
                    "design_order": [d["ref"] for d in devices],
                    "sheet": {k: sheet.get(k) for k in
                              ("title", "schematic", "board", "page",
                               "partNumber", "version")},
                }, ensure_ascii=False, indent=2)},
            ],
        }
        code = _render_js(_JS_TEMPLATE, cfg)

        _progress(f"正在打开 EDA 无界面会话（{len(devices)} 个器件待放置）…")
        _t0 = time.monotonic()
        sid = self.open_session(headless=True)
        _progress(f"会话已连接（{time.monotonic() - _t0:.1f}s），开始原理图阶段"
                  f"（放置器件 → 注入规则 → 复核，通常 30~90 秒）")
        pc_pre = None
        try:
            # 无界面会话打开后需要一小段初始化时间（渲染进程与用户上下文）
            time.sleep(3)
            _ts = time.monotonic()
            with _heartbeat("原理图阶段"):
                result = self.invoke(sid, code, timeout=180)
            _progress(f"原理图阶段结束（{time.monotonic() - _ts:.0f}s）")
            # 悬空脚显式 No-Connect 标记：只标名单判为「允许悬空」且确实无网的脚。
            # 必须在同一个会话里、关会话前做（工程此刻还开着）；打完标记重跑 DRC 刷新结果，
            # 否则报告里仍是打标前的 CHECKFLOATPIN（2026-12-22 第四版）。
            if not result.get("error"):
                pc_pre = _apply_float_policy(result.get("pinCheck"), bom,
                                             result.get("netRulesMissed"))
                if _nc_mark_enabled():
                    allow = ((((pc_pre or {}).get("unruled") or {})
                              .get("classified") or {}).get("allowPins") or [])
                    if allow and result.get("projectUuid"):
                        nc = self._mark_no_connect(sid, result, allow)
                        result["noConnect"] = nc
                        if isinstance(nc.get("drcRawList"), list):
                            ds = _drc_summary(nc.get("drcRawList"))
                            result["drc"] = ds["drc"]
                            result["drcRaw"] = ds["raw"]
                        if nc.get("marked"):
                            result["steps"] = list(result.get("steps") or []) + ["noConnect"]
                        _progress(f"悬空脚 NC 标记：已标 {len(nc.get('marked') or [])} 个、"
                                  f"未成功 {len(nc.get('failed') or [])} 个")
            # PCB 阶段：原理图链路成功后，同一会话内继续推进到制造文件。
            # 不吞错误——失败如实写进 pcb 字段，但不回滚已交付的原理图。
            if (pcb and not result.get("error")
                    and result.get("projectUuid") and result.get("schematicUuid")):
                _tp = time.monotonic()
                _progress("PCB 阶段开始：布局 → 布线 → 覆铜 → 丝印 → DRC → 制造文件"
                          "（通常 1~3 分钟；期间每 20 秒报一次已用时间）")
                with _heartbeat("PCB 阶段"):
                    result["pcb"] = self._run_pcb_stage(
                        sid, result["projectUuid"], result["schematicUuid"],
                        out_dir, friendly, pcb_layers, pcb_rounds,
                        max_size_mm=(spec.constraints or {}).get("board_size_mm"),
                        decoupling_pairs=self._decoupling_pairs(bom),
                        spec=spec)
                _pcb_v = (result.get("pcb") or {}).get("verdict")
                _progress(f"PCB 阶段结束（{time.monotonic() - _tp:.0f}s，verdict={_pcb_v}）")
                # 板图预览：PCB 阶段结束后 PCB 画布还在当前会话里，顺手抓一张真实渲染图
                # （board_preview.png）给前端"愿望达成"页展示。失败只记原因，不改交付结论。
                if (isinstance(result.get("pcb"), dict)
                        and not result["pcb"].get("error")
                        and os.environ.get("WISHCAST_PCB_PREVIEW", "1") != "0"):
                    _t_pv = time.monotonic()
                    _progress("板图预览：适配全板并抓取 PCB 画布渲染（约 15 秒）")
                    _pv = self._capture_pcb_preview(sid, result["projectUuid"], out_dir)
                    result["pcb"]["preview"] = _pv
                    if _pv.get("ok"):
                        _progress(f"板图预览已抓取：board_preview.png"
                                  f"（{int(_pv.get('bytes') or 0) // 1024} KB，"
                                  f"{time.monotonic() - _t_pv:.1f}s）")
                    else:
                        _progress(f"板图预览未抓到（不影响交付）：{_pv.get('error')}")
        finally:
            self.close_session(sid)

        if result.get("error"):
            raise BackendError(f"EDA 侧执行失败（stage={result.get('stage')}）：{result['error']}")

        written = result.get("written") or []
        failed = [w for w in written if not w.get("ok")]
        if failed and len(failed) == len(written):
            # EDA 侧全数写失败不影响本工具交付（Python 已写入同目录），如实标注即可
            pass

        placed = result.get("placed") or []
        placed_ok = [p for p in placed if p.get("ok")]
        placed_fail = [p for p in placed if not p.get("ok")]
        # 规则外空脚在这里按「允许悬空名单」分类。放在 Python 是因为这属于设计决策，
        # JS 只该负责摆事实（哪些脚没网），判断留给人能单独测的地方。
        # 上面在会话内已算过一次（给 NC 标记用），这里直接复用；没有则补算。
        pin_check = pc_pre if pc_pre is not None else _apply_float_policy(
            result.get("pinCheck"), bom, result.get("netRulesMissed"))
        # 交付工程包自检：会话已关，离线解析导出的 .epro2，确认 PCB 文档域真在、数字对得上。
        # 不通过就把 PCB 判 FAILED（工程包里的板子缺内容 == 交付出去的工程缺板子）；
        # 工程包没导出来（可能无下载工程权限）时 ok=None，只记原因、不改结论。
        pcb_res = result.get("pcb")
        if isinstance(pcb_res, dict) and pcb_res.get("verdict") in ("PASS", "PASS_WITH_WARNING"):
            if os.environ.get("WISHCAST_PROJECT_ARCHIVE_CHECK", "1") != "0":
                _ta = time.monotonic()
                _arc = Path(pcb_res.get("manufacturing_dir") or (Path(out_dir) / "manufacturing")) / "project.epro2"
                _progress("交付工程包自检：离线解析 project.epro2，核对原理图与 PCB 内容（约 1 秒）")
                rb = verify_project_archive(_arc, pcb_res, sch_components=len(placed_ok))
                rb["ms"] = int((time.monotonic() - _ta) * 1000)
                apply_archive_verdict(pcb_res, rb)
                if rb.get("ok") is False:
                    _progress("交付工程包自检未通过：" + "；".join(rb.get("issues") or []))
                elif rb.get("ok") is True:
                    _progress("交付工程包自检通过：工程包里原理图与 PCB 都在")
                else:
                    _progress(f"交付工程包自检未判定：{rb.get('unknown') or '读不到工程包'}")
            else:
                pcb_res["archive"] = {"ok": None, "skipped": True,
                                      "unknown": "WISHCAST_PROJECT_ARCHIVE_CHECK=0"}

        # 电路仿真核对（2027-01-02）：MP1584 降压板交 ngspice 跑峰值电流模式行为模型，
        # 核对直流工作点（输出平均电压 ±5%）、电感峰值电流（<4.7A）与输出纹波量级。
        # 三态：ok=False 进交付拦截；跑不了（没装 ngspice / 求解失败）只记 unknown；
        # 其它拓扑没有行为模型，不调用（不拿假模型凑数）。
        if os.environ.get("WISHCAST_SPICE_CHECK", "1") != "0":
            _sp_parts = " ".join(str(b.get("part") or "") + " " + str(b.get("value") or "")
                                 for b in bom).upper()
            if "MP1584" in _sp_parts:
                _ts = time.monotonic()
                _progress("电路仿真核对：ngspice 跑 MP1584 峰值电流模式行为模型（约 20 秒）")
                _sr = simulate_mp1584(
                    bom,
                    getattr(spec.power, "input_voltage_v", None),
                    getattr(spec.power, "output_voltage_v", None),
                    getattr(spec.power, "output_current_a", None),
                    out_dir=out_dir)
                _sr["ms"] = int((time.monotonic() - _ts) * 1000)
                result["spice"] = _sr
                if _sr.get("ok") is True:
                    _sm = _sr.get("measured") or {}
                    _progress(f"电路仿真通过：输出 {_sm.get('vout_avg_v')}V"
                              f"（{_sm.get('vout_err_pct'):+}%）· 纹波 {_sm.get('ripple_mvpp')}mVpp"
                              f" · 电感峰值 {_sm.get('il_peak_a')}A")
                elif _sr.get("ok") is False:
                    _progress("电路仿真未通过：" + "；".join(_sr.get("issues") or []))
                else:
                    _progress(f"电路仿真未判定：{_sr.get('unknown') or '无结果'}")
        else:
            result["spice"] = {"ok": None, "skipped": True,
                               "unknown": "WISHCAST_SPICE_CHECK=0"}

        return {
            "backend": "lceda",
            "simulated": False,
            "spice": result.get("spice"),
            "session": sid,
            "project_uuid": result.get("projectUuid"),
            "project_name": proj_name,
            "friendly_name": friendly,
            "schematic_uuid": result.get("schematicUuid"),
            "schematic_name": result.get("schematicName"),
            "page_name": result.get("pageName"),
            "steps": result.get("steps"),
            "written": written,
            "placed_count": len(placed_ok),
            "planned_count": len(devices),
            "placed": placed,
            "layout": result.get("layout"),
            "layout_warn": result.get("layoutWarn") or [],
            "symbols_resolved": result.get("symbolsResolved"),
            "symbols_total": result.get("symbolsTotal"),
            "symbol_geo_error": result.get("symbolGeoErr"),
            "lcsc_resolved": [
                {"ref": p.get("ref"), "lcsc": p.get("lcsc"), "route": p.get("route"),
                 "device": p.get("device"), "value_found": p.get("value_found"),
                 "footprint": p.get("footprint"), "part_class": p.get("part_class"),
                 "voltage": p.get("voltage"), "pkg_matched": p.get("pkg_matched")}
                for p in placed_ok
            ],
            "route_stats": result.get("routeStats") or {},
            "lcsc_mismatch": result.get("lcscMismatch") or [],
            "lcsc_param_miss": result.get("lcscParamMiss") or [],
            "lcsc_error": result.get("lcscErr"),
            "voltage_unverified": [
                {"ref": p.get("ref"), "lcsc": p.get("lcsc"), "device": p.get("device"),
                 "need_v": p.get("min_v")}
                for p in placed_ok if p.get("volt_unverified")
            ],
            "placed_failed": [
                {"ref": p.get("ref"), "key": p.get("key"), "err": p.get("err")}
                for p in placed_fail
            ],
            "wires": result.get("wires") or [],
            "wire_count": result.get("wireCount"),
            "wire_ids": result.get("wireIds"),
            "wires_off_grid": result.get("wiresOffGridPoints"),
            "wires_by_net": result.get("wiresByNet") or {},
            "wire_nets": result.get("wireNets") or [],
            "rule_nets": result.get("ruleNets") or [],
            "unwired_refs": unwired,
            "net_rules_applied": result.get("netRulesApplied"),
            "net_rules_missed": result.get("netRulesMissed") or [],
            # 注入未命中后刷新重试的逐次结果：事后要能回答"重试到底有没有用"，
            # 而不是只留一个成功率（v39 的 53/57 就是这么说不清的）。
            "net_rules_retry": result.get("netRulesRetry") or [],
            # 同名引脚被合并（Type-C 两个 VBUS、AMS1117 两个 VOUT）——合并本身对，
            # 但若符号里同名脚其实是不同信号，这条就是唯一的线索。
            "multi_pin_rules": result.get("multiPinRules") or [],
            "route_mode": result.get("routeMode") or route_mode,
            "route_plan": result.get("routePlan"),
            # 图纸信息落盘：改名/标题栏/设计说明逐项结果（失败不阻断交付，如实留痕）
            "sheet": result.get("sheet"),
            "routes_added": result.get("routesAdded"),
            "routes_planned": result.get("routesPlanned"),
            "route_label_only": result.get("routeLabelOnly"),
            "route_add_err": result.get("routeAddErr") or [],
            "repair": result.get("repair"),
            # 悬空脚 No-Connect 标记（只标名单判为允许悬空的脚；打完重跑过 DRC）
            "no_connect": result.get("noConnect"),
            "fault_injected": result.get("faultInjected"),
            # 规则推断（模板认不出主芯片时才有内容）
            "inferred_rules": result.get("inferredRules"),
            "infer_report": result.get("inferReport") or [],
            "infer_orphans": result.get("inferOrphans") or [],
            "infer_gaps": result.get("inferGaps") or [],
            "infer_error": result.get("inferErr"),
            "pin_check": pin_check,
            "pin_check_error": result.get("pinCheckErr"),
            "pin_nets": result.get("pinNets") or {},
            "flags_added": result.get("flagsAdded"),
            "flags_planned": result.get("flagsPlanned"),
            "flag_added": result.get("flagAdded") or [],
            "flag_err": result.get("flagErr") or [],
            "flag_anchors": result.get("flagAnchors"),
            "flag_nets": sorted({f.get("net") for f in (result.get("flagAdded") or []) if f.get("net")}),
            "labels_added": result.get("labelsAdded"),
            "label_added": result.get("labelAdded") or [],
            "label_err": result.get("labelErr") or [],
            "geo_comps": result.get("geoComps"),
            "geo_missed": result.get("geoMissed") or [],
            "auto_routed": result.get("autoRouted"),
            "auto_route_error": result.get("autoRouteErr"),
            "netlist_error": result.get("netlistErr"),
            "designator_map": result.get("designatorMap") or {},
            "pkg_mismatch": [
                {"ref": p.get("ref"), "key": p.get("key"),
                 "device": p.get("device"), "footprint": p.get("footprint"),
                 "expected": p.get("pkg_expected")}
                for p in placed_ok if p.get("pkg_matched") is False
            ],            "drc": result.get("drc"),
            "drc_raw": result.get("drcRaw") or [],
            "drc_error": result.get("drcErr"),
            "eda_bom": result.get("edaBom"),
            "eda_bom_note": None if result.get("edaBom") else
                            "EDA 侧未导出 BOM（通常因原理图内没有元件）",
            "wiring_note": (
                f"注入 {result.get('netRulesApplied') or 0} 个引脚网络后，"
                + (f"自研布线器画 {result.get('routesAdded') or 0} 条短线"
                   f"（计划 {result.get('routesPlanned') or 0} 条，全部顶点吸附 5 网格）、"
                   + (f"{result.get('routeLabelOnly')} 处就地贴标签、"
                      if result.get("routeLabelOnly") else "")
                   + f"网络符号 {result.get('flagsAdded') or 0} 个、"
                   f"网络标签 {result.get('labelsAdded') or 0} 个"
                   if (result.get("routeMode") or "own") == "own" else
                   f"EDA 自动布线生成 {result.get('wireCount') or 0} 条导线")
            ) if result.get("autoRouted") else
            "网表注入或布线未生效，详见 netlist_error / auto_route_error / route_add_err",
            # PCB 阶段（pcb=True 且原理图链路成功时才有）：布局/布线/覆铜/丝印/DRC/制造文件
            "pcb": result.get("pcb"),
            # 失败也出产物：提一层到 artifacts 顶层，方便直接取最接近版与完整诊断
            "pcb_best_effort": (result.get("pcb") or {}).get("bestEffort"),
            "pcb_failure_diag": (result.get("pcb") or {}).get("failureDiag"),
            "pcb_error": (result.get("pcb") or {}).get("error"),
            "note": "工程、原理图、元件均为 EDA 真实对象；bom.csv 由本工具选型结果生成。",
        }

    def _capture_pcb_preview(self, sid: str, project_uuid: str | None,
                             out_dir: Path | str, timeout: int = 90) -> dict[str, Any]:
        """抓取真实 PCB 画布渲染为 out_dir/board_preview.png（失败不抛，只返回原因）。

        必须在 PCB 阶段跑完、会话关闭之前调用。图像由 JS 侧以 base64 回传
        （工程打开后 EDA 文件系统对外部目录写入受限），Python 解码校验 PNG 头再落盘。
        """
        res: dict[str, Any] = {"ok": False, "file": "board_preview.png"}
        t0 = time.monotonic()
        try:
            if not project_uuid:
                res["error"] = "缺少工程 UUID"
                return res
            code = _PCB_PREVIEW_JS.replace("%PROJECT%", json.dumps(str(project_uuid)))
            raw = self.invoke(sid, code, timeout=timeout)
            b64 = raw.get("b64") or ""
            if not b64:
                res["error"] = str(raw.get("error") or raw.get("imgErr")
                                   or raw.get("tabErr") or "画布未返回图像")
                return res
            try:
                data = base64.b64decode(b64, validate=True)
            except Exception as exc:  # noqa: BLE001
                res["error"] = f"图像数据解码失败：{type(exc).__name__}"
                return res
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                res["error"] = "返回数据不是 PNG"
                return res
            p = Path(out_dir) / "board_preview.png"
            p.write_bytes(data)
            res.update({"ok": True, "path": str(p), "bytes": len(data)})
            if raw.get("size") and int(raw["size"]) != len(data):
                res["note"] = f"JS 侧 size={raw['size']} 与落盘字节数不一致"
            return res
        except Exception as exc:  # noqa: BLE001
            res["error"] = f"{type(exc).__name__}: {exc}"[:300]
            return res
        finally:
            res["ms"] = int((time.monotonic() - t0) * 1000)

    def _mark_no_connect(self, sid: str, result: dict[str, Any],
                         allow_pins: list[dict[str, Any]]) -> dict[str, Any]:
        """在已打开的工程里给「允许悬空」的脚打 No-Connect 标记，并返回打标后重跑的 DRC。

        allow_pins 来自 _classify_unruled_pins 的 allowPins（只含确实无网的脚）；
        失败不抛异常：标记是观感/DRC 分诊的加分项，不能因为它把已经成图的板子整个判失败。
        """
        base = {
            "projectId": result.get("projectUuid"),
            "schematicName": result.get("schematicName"),
            "pageName": result.get("pageName"),
        }
        desig = result.get("designatorMap") or {}
        pins = [{
            "ref": str(p.get("ref") or ""),
            "designator": str(desig.get(str(p.get("ref") or "")) or p.get("ref") or ""),
            "pin": str(p.get("pin") or ""),
            "name": str(p.get("name") or ""),
        } for p in allow_pins if p.get("ref")]
        if not pins:
            return {"enabled": True, "marked": [], "failed": [], "note": "无允许悬空脚"}
        cfg = {"base": base, "pins": pins}
        try:
            code = _render_nc_js(_NC_JS, cfg)
            res = self.invoke(sid, code, timeout=150)
        except Exception as exc:  # noqa: BLE001 - 标记失败不阻断交付，如实记录
            return {"enabled": True, "marked": [], "failed": [],
                    "error": f"NC 标记调用失败：{str(exc)[:200]}"}
        if not isinstance(res, dict):
            return {"enabled": True, "marked": [], "failed": [],
                    "error": "NC 标记返回非对象"}
        res["enabled"] = True
        return res

    def _run_pcb_stage(self, sid: str, project_uuid: str, sch_uuid: str,
                       out_dir: Path, title: str, copper_layers: int = 2,
                       rounds: int = 3, max_size_mm: list | None = None,
                       decoupling_pairs: dict | None = None,
                       spec: Any = None) -> dict[str, Any]:
        """PCB 阶段：布局→板框→参数化布线→GND 覆铜→丝印→DRC→制造三件套。

        实现依据 tools/pcb_probe 第七发（commit f2abf4d）真机 PASS 的同款流程；
        与探针唯一的区别是 PCB/板子保留为交付物，不做清理。
        copper_layers: 2（默认）/4/6…；>2 时先 setTheNumberOfCopperLayers 启用内层
        （探针八实测：设层数即启用，布线与 GND 内层平面都真机 PASS）。
        rounds: 布局重试轮数。autoLayout 的布局是随机的（同代码同 BOM 三次跑出不同板框与
        不同失败点），所以布不通就重跑布局比再调一档线宽更有效。1 表示不重试。
        覆铜回滚：灌铜后 DRC 不清零则删铜重查（JS 侧实现），清零降级为无覆铜 PASS。
        """
        if copper_layers not in (2, 4, 6, 8, 10, 12, 14, 16):
            raise BackendError(f"pcb_layers 仅支持 2/4/6/8/…/16（EDA 铜箔层数约束），收到 {copper_layers}")
        rounds = max(1, min(int(rounds), 5))
        mfg_dir = Path(out_dir) / "manufacturing"
        mfg_dir.mkdir(parents=True, exist_ok=True)
        # 失败也出产物：最接近成功的一版导到这里（与正常交付的 manufacturing 分开，
        # 避免把没过的板当可下单文件；失败时这个目录仍会有 gerber/bom/pnp + 诊断）
        (mfg_dir / "best_effort").mkdir(exist_ok=True)
        # 尺寸守门开关：默认开。=0 关掉（回到"引擎给多大就多大"），留作对照实验用。
        size_gate = None
        if os.environ.get("WISHCAST_PCB_SIZE_GATE", "1") != "0":
            size_gate = _size_target(spec=spec, max_size_mm=max_size_mm)
        code = _render_pcb_js(_PCB_STAGE_JS, {
            "%PROJECT%": json.dumps(project_uuid),
            "%SCH%": json.dumps(sch_uuid),
            "%OUTDIR%": json.dumps(mfg_dir.as_posix()),
            "%TITLE%": json.dumps(title),
            "%PROJNAME%": json.dumps(title.replace("_", "-")),
            "%COPPER_LAYERS%": str(int(copper_layers)),
            # 时间预算：到点就停止重试，用已跑完的最好结果收尾，不让一次生成无限拖
            "%MAX_ROUNDS%": str(rounds),
            "%BUDGET_MS%": str(int(os.environ.get("WISHCAST_PCB_BUDGET_MS", 720_000))),
            # 结构约束：需求里写了"尺寸不超过 30x25mm"才有值，否则 null（不臆造上限）
            "%MAX_SIZE_MM%": json.dumps(max_size_mm) if max_size_mm else "null",
            # 尺寸守门的目标外形 {mm, tolPct, maxTries, source, run} 或 null（见 _size_target）
            "%SIZE_GATE%": json.dumps(size_gate, ensure_ascii=False) if size_gate else "null",
            # 设计阶段声明的去耦配对（电容 → 被服务的 IC）。空字典时 PCB 侧退回网表推断。
            "%DECOUPLING_PAIRS%": json.dumps(decoupling_pairs or {}, ensure_ascii=False),
            # 自测/演示开关：强制所有档位 DRC 未清零，用来演练失败产物链路（默认关）
            "%DEV_FORCE_DRC_FAIL%": "true" if os.environ.get(
                "WISHCAST_PCB_FORCE_DRC_FAIL", "0") not in ("", "0", "false", "False") else "false",
        })
        try:
            # 布局作业 ~3 分钟/轮 + 布线 900s 内部上限；多轮时整体放宽
            res = self.invoke(sid, code, timeout=1500 if rounds > 1 else 900)
        except Exception as exc:  # PCB 失败不回滚原理图，如实上报
            return {"verdict": "FAILED", "error": f"PCB 阶段执行异常：{exc}"}

        drc = res.get("drc")
        drc_clean = isinstance(drc, list) and all(not g.get("count") for g in drc)
        mfg = res.get("mfg") or {}
        files_ok = all(mfg.get(k, {}).get("saved") for k in ("gerber", "bom", "pnp"))
        if res.get("error"):
            res["verdict"] = "FAILED"
        elif drc_clean and files_ok:
            res["verdict"] = "PASS"
        else:
            res["verdict"] = "FAILED"
            if not drc_clean:
                res["error"] = f"覆铜后 DRC 未清零（避让失败/短路风险）：{json.dumps(drc, ensure_ascii=False)}"
            elif not files_ok:
                missing = [k for k in ("gerber", "bom", "pnp") if not mfg.get(k, {}).get("saved")]
                res["error"] = f"制造文件导出失败：{missing}"
        res["manufacturing_dir"] = str(mfg_dir)
        pour = res.get("pour") or {}
        if pour.get("rolled_back") and res.get("verdict") == "PASS":
            res["note"] = "覆铜后 DRC 未清零，已自动回滚覆铜并复查通过——降级为无覆铜可投板"
        # 覆铜面数要单独判：verdict 只看「DRC 清零 + 文件齐」，丢一层地平面这两条都还能满足
        # （没铜就不会有铜的间距冲突）。2026-12-09 实测 k2 板出现过顶层铺上、底层 0 个铜皮区段，
        # 而 DRC 仍是 0、verdict 仍是 PASS —— 所以必须在这里如实说，不能靠 verdict 兜底。
        # 借鉴 PCB-Agent-Teams draw-pcb 的同一条结论：「漏一面不会有任何报错，
        # 沉默 ≠ 铺对了」，唯一核验是拿 (net, layer) 清单逐条对账。
        try:
            want = int(res.get("copperLayers") or 2)
            got_layers = sorted({int(v) for v in (pour.get("pouredLayers") or []) if v is not None})
            got = len(got_layers) if got_layers else int(pour.get("pouredCount") or 0)
            if res.get("verdict") == "PASS" and got < want:
                msg = (f"GND 覆铜只有 {got}/{want} 面（地平面不完整；DRC 仍为 0，"
                       f"因为没铜就不会报间距冲突）")
                res["note"] = ((res.get("note") or "") + "；" + msg).strip("；")
                res["pourIncomplete"] = {"want": want, "got": got, "layers": got_layers}
                # verdict 跟着降级：PASS 的含义是「可投板且功能完整」。缺一层地平面意味着
                # 回流路径与屏蔽不完整，不该和完整板同标签。用独立档位而不是 FAIL——
                # 板子确实能下单、能通电，只是质量降了一档，如实说比一刀切更有用。
                res["verdict"] = "PASS_WITH_WARNING"
                res["quality"] = {
                    "grade": "DEGRADED",
                    "reasons": ["pour_incomplete"],
                    "detail": {"want": want, "got": got},
                }
            elif res.get("verdict") == "PASS" and pour.get("rolled_back"):
                # 回滚 = 一片铜都没有，比缺一面更差，同样不能算完整 PASS
                res["verdict"] = "PASS_WITH_WARNING"
                res["quality"] = {
                    "grade": "DEGRADED",
                    "reasons": ["pour_rolled_back"],
                    "detail": {"rolled_back": True},
                }
        except Exception:
            pass
        # 结构约束核对（需求里写了"尺寸不超过 WxH"才有值）
        sl = res.get("sizeLimit") or {}
        if sl and sl.get("actualMm"):
            act = "×".join(str(v) for v in sl["actualMm"])
            lim = "×".join(str(v) for v in sl.get("limitMm") or [])
            if sl.get("ok"):
                msg = f"满足尺寸上限 {lim}mm（实测 {act}mm）"
            else:
                # 超限时给出"最小可行尺寸"：这是本次所有布局轮里唯一布通那一版的实测尺寸，
                # 是经验下界而不是证明过的下界，所以措辞用"约"。
                msg = (f"尺寸 {act}mm 超出上限 {lim}mm"
                       f"{'，已退回「能布通优先」的布局' if sl.get('fallbackUsed') else ''}"
                       f"；最小可行尺寸约 {act}mm")
            res["note"] = ((res.get("note") or "") + "；" + msg).strip("；")
        # 质量门最后跑：此时 verdict / 覆铜降级 / 尺寸都已定稿，读到的是最终态。
        # 放在前面会被覆铜那段的 PASS→PASS_WITH_WARNING 覆盖掉判断条件。
        _apply_quality_gate(res, spec=spec)
        if res.get("verdict") == "FAILED":
            _finalize_pcb_failure(res, Path(out_dir), mfg_dir)
        return res

    @staticmethod
    def _bom_csv(bom: list[dict[str, Any]], budget_note: str = "") -> str:
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["序号", "位号", "型号/值", "器件", "封装", "立创编号",
                    "数量", "单价(元)", "选型理由"])
        for b in bom:
            w.writerow([b["idx"], b["ref"], b["value"], b["part"], b["package"],
                        b.get("lcsc") or "", b["qty"], f"{b['unit_price']:.2f}",
                        b.get("reason", "")])
        if budget_note:
            # 只有写了预算才加合计行：没约束的 BOM 保持原样，不凭空多一行
            w.writerow(["", "", "合计", "", "", "", "",
                        f"{sum(b['unit_price'] * b['qty'] for b in bom):.2f}", budget_note])
        return buf.getvalue()


# ---------------------------------------------------------------- 质量门
# DRC 清零只证明「没撞上」，不证明「画得规矩」。2026-12-12 的 DS1 五跑里，
# 四跑 std-grid 档、100% 落在标准线宽上；另一跑退到 completion 兜底档，
# 37.4% 的线宽是引擎默认的 9.54/8.82mil（不在 5/6/8/10/12/15/20/25/30 里），
# 耗时 392.9s 是别人的 3.4 倍。两块板在报表上都是 PASS，报价和返修率不是一回事。
#
# 所以补一道「质量门」：**只改标签，不改结论**。
#   - verdict 不动。能下单、能通电就是能，判 FAILED 是撒谎，也会把历史账本口径
#     拦腰打断（G26 的分母会一夜之间变掉）
#   - quality.grade 记 DEGRADED，reasons 逐条可回溯到落盘字段，不写「质量一般」
#     这种无法核对的话
#   - 判据只用已经落盘的证据，读不到就不判（不臆造合格，也不臆造不合格）
# 阈值 10%：5% 会把个别斜线的小数点误差算成降级，20% 又会让「三分之一不在标准档」
# 溜过去 —— 拿真实数据（v14 = 37.4%）拉开一个数量级，才不会被噪声推着改。
_OFF_GRID_MAX_PCT = 10.0
_PREFERRED_PROFILE = "std-grid"

# 尺寸基线：同一句需求、同一代代码，板子该有多大。基线文件由
# tools/gen_size_baseline.py 离线生成（进 git，可评审），运行时只查表、不自增。
# 自增长的基线是黑箱：第一次就偏了 30% 的板子进了基线，下次它就"合理"了。
_SIZE_BASELINE_PATH = Path(__file__).resolve().parent / "baselines" / "size_baseline.json"
_SIZE_TOLERANCE = 0.15          # 面积偏离中位数超过 15% 判异常（用户口径）
_SIZE_BASELINE_CACHE: dict[str, Any] | None = None


def _size_key(spec: Any) -> str:
    """与 tools/gen_size_baseline.py 的 spec_key 必须逐字节一致，否则查不到基线。

    不用需求原文：措辞会变（多说一句"要能过回流焊"就换一组），
    而板型 + 功能集 + 输入/输出/电流才真正决定板子多大。
    """
    if spec is None:
        return ""

    def g(k: str) -> Any:
        if isinstance(spec, dict):
            return spec.get(k)
        return getattr(spec, k, None)

    def num(x: Any) -> str:
        if x is None:
            return "-"
        try:
            return f"{float(x):g}"
        except (TypeError, ValueError):
            return str(x)

    p = g("power")

    def pget(k: str) -> Any:
        """power 在真实链路里是 PowerSpec（dataclass），在测试/落盘里是 dict。

        第一版这里直接 `p.get(...)`，单测全绿、真机一跑就 AttributeError
        —— 又是「单测喂的数据类型和真实链路不一样」。两种都要认。
        """
        if p is None:
            return None
        return p.get(k) if isinstance(p, dict) else getattr(p, k, None)

    fns = sorted(g("functions") or [])
    return "|".join([
        str(g("board_type") or "unknown"),
        ",".join(fns) or "-",
        f"{num(pget('input_voltage_v'))}->{num(pget('output_voltage_v'))}"
        f"@{num(pget('output_current_a'))}A",
    ])


def _load_size_baseline() -> dict[str, Any]:
    """读一次缓存。读不到就当空基线（不判尺寸，也不臆造合格）。"""
    global _SIZE_BASELINE_CACHE
    if _SIZE_BASELINE_CACHE is None:
        try:
            _SIZE_BASELINE_CACHE = json.loads(_SIZE_BASELINE_PATH.read_text(encoding="utf-8"))
        except Exception:
            _SIZE_BASELINE_CACHE = {"groups": {}}
    return _SIZE_BASELINE_CACHE


def _area_mm2(size_mm: Any) -> float | None:
    """面积**不舍入**：判定用原值。

    第一版在这里 round(…, 1)，结果 1150.023 变成 1150.0，偏差正好卡在 15.00%，
    边界样本被吞掉（单测 test_just_over_fifteen 抓到）。判据与显示必须分开：
    判据用原值，显示才舍入。
    """
    try:
        if not size_mm or len(size_mm) < 2:
            return None
        return float(size_mm[0]) * float(size_mm[1])
    except (TypeError, ValueError, IndexError):
        return None


_SIZE_GATE_TOL_PCT = 4.0     # 目标外形容差：实测同版本六跑最大差 9%，收到 4% 靠重抽
_SIZE_GATE_MAX_TRIES = 4     # 一次布局 10~15s，抽 4 次上限 ~60s，不拖垮总预算
# 允许"转置命中"的最小目标长宽差（%）。转置的本意是：真长方形的板（33×36）被布局
# 转 90° 出来，那还是同一块板，不该判不合格。但目标接近正方形时，"旋转"在几何上
# 毫无意义，规则实际只起到"把长边允许范围翻倍"的作用 —— 2026-12-13 v29/v32 就是这么
# 以 +4.17%/+4.26% 的长边偏差被判"命中"（目标 ±4%、目标本身只差 0.39%）。
# 所以目标越方，越不给转置。取 2%：33×36 是 8.3%，给；33.1×33.3 是 0.39%，不给。
_SIZE_GATE_SWAP_MIN_ASPECT_PCT = 2.0


def _size_target(spec: Any = None, baseline: dict[str, Any] | None = None,
                 max_size_mm: Any = None) -> dict[str, Any] | None:
    """尺寸守门的目标外形：`{"mm":[W,H], "tolPct", "maxTries", "source", "run", "n"}` 或 None。

    **随机性是引擎内部的，管不住，只能挑**（2026-12-13，探针 9/12 + 真机 v21/v22）：
      · 三次布局起点**逐位相同**（复位后指纹回到 `p96-pqxa3y`，`backToBase=true`），
        仍给出 21.95×20.65 / 22.60×18.22 / 22.26×21.90 ⇒ 引擎内部随机；
      · `startAutoLayout` 封装层 `arity=0`、`rpcCall` 不带参数 ⇒ 没有 seed 可传；
      · 它确实把板框当硬边界（40mm 框内 12s 完成、24.4mm 框抛异常），
        所以试过"先画定尺寸框再布局"—— **真机证伪**：
        v21 目标 34.15×33.23 放不下 → 放宽到 36.15×35.23 → 布线 15 条
        `Slot Region to Track`、13.4 分钟 FAILED；v22 同代码不设框 →
        2 分钟 PASS、std-grid、偏离网格 0%。框把器件挤紧，通过率被确定性换掉了。

    所以改成**只挑样本**：布局仍由引擎自由发挥（通过率不变），量一下外形，
    不合格就重抽，抽满 maxTries 仍不合格时交付**最后一次**抽的那一块并标 miss
    （`sizeGate.hit=false` / `chosen="last"`）—— 抽签没有"回到上一张图"，
    所以这里没有"取最接近"这回事，只有"最接近的是谁"这个记录（`best`）。

    目标取**中位**（`sizeMedianMm`），不取 nominal —— 2026-12-13 17:00 改，代价有账：
      · 原先取 `sizeNominalMm`（面积最接近中位、真实跑出来过的那一块，DS1 是 33.13×33.26，
        来自 v16）。顾虑是"W 中位 × H 中位"拼出的组合值历史上没出现过。
      · 真数据打了脸：DS1 八跑的 H 高频模态是 **32.63**（v30/v31/v35/v36 全是），
        33.26 反而是低频值。拿低频值当锚点，H 允许区间被抬到 31.93–34.59，
        v33 的 34.26（相对真实中位 32.89 偏 +4.17%）就被 ±4% 放行了。
      · 换中位后 H 允许区间收到 31.57–34.21，v33 自动出界；W 侧一个数都不用动
        （W 中位 33.13 与 nominal 相同）。
      · 为什么不干脆把容差收到 3%：33.26×1.03 = **34.26，与 v33 实测值完全相等**，
        判定会随浮点抖动翻转 —— 那是 v4 `size_outlier` 骑在 15.02%/14.83% 上的同型坑。
        纠锚点而不是砍容差，判定余量是 0.05mm（34.26 越 34.21）而方向明确，
        且 W 侧的允许区间不会被无谓地砍窄。
    组合值"从未出现"的顾虑用 `nominal-fallback` 兜：中位与真实出现过的值
    任一边差超过容差本身，说明样本散到中位不代表聚集区，此时回落真实值。

    有 `max_size_mm`（需求写了"不超过 W×H"）时返回 None：上限是"不得超过"，
    不是"必须等于某个尺寸"，硬守标称值既可能永远抽不到，也毫无意义。
    """
    if max_size_mm:
        return None
    baseline = baseline if baseline is not None else _load_size_baseline()
    key = _size_key(spec) if spec is not None else ""
    grp = (baseline.get("groups") or {}).get(key) or {}

    def _pair(v: Any) -> list[float] | None:
        """基线里的 [W,H] 可能是 list/tuple/字符串数字，一律转 float；读不通就 None。"""
        try:
            if v and len(v) >= 2:
                w, h = float(v[0]), float(v[1])
                if w > 0 and h > 0:
                    return [w, h]
        except (TypeError, ValueError, IndexError):
            pass
        return None

    med, nom = _pair(grp.get("sizeMedianMm")), _pair(grp.get("sizeNominalMm"))
    mm: list[float] | None = None
    basis: str | None = None
    if med:
        mm, basis = med, "median"
        if nom and any(abs(a - b) / b * 100.0 > _SIZE_GATE_TOL_PCT
                       for a, b in zip(med, nom)):
            # 中位离真实出现过的值超过一个容差 → 样本很散，中位不代表聚集区，回落。
            mm, basis = nom, "nominal-fallback"
    elif nom:
        mm, basis = nom, "nominal"
    if not mm:
        return None
    w, h = mm
    return {"mm": [round(w, 2), round(h, 2)],
            "tolPct": _SIZE_GATE_TOL_PCT, "maxTries": _SIZE_GATE_MAX_TRIES,
            # 目标有多"方"由目标自己决定：近方形目标不给转置，
            # 否则长边允许范围会被悄悄翻倍（见常量处说明与 v29/v32）。
            "swapMinAspectPct": _SIZE_GATE_SWAP_MIN_ASPECT_PCT,
            "targetAspectPct": round(abs(w - h) / max(w, h) * 100, 2),
            "source": "baseline",
            # median 时 run 只是"最接近中位的那一跑"，供人回溯用，不是目标的精确尺寸。
            "run": grp.get("nominalRun"),
            "n": grp.get("n"),
            "basis": basis}


def _apply_quality_gate(res: dict[str, Any], spec: Any = None,
                        baseline: dict[str, Any] | None = None) -> dict[str, Any]:
    """把「过了但降了档」如实标出来。原地改 res，返回同一个对象。

    只在已经判定为通过时生效：FAILED 板子的 quality 没有意义，
    给它记 DEGRADED 只会让人以为「差一点就成」。
    """
    if res.get("verdict") not in ("PASS", "PASS_WITH_WARNING"):
        return res
    why: list[str] = []
    det: dict[str, Any] = {}

    prof = (res.get("widthClasses") or {}).get("profile")
    if prof:
        det["profile"] = prof
        # 首选档是 std-grid（我们自己的标准线宽网格）。退到 relaxed / engine-default /
        # completion 都意味着「我们定的规矩没落地，靠引擎默认值凑出来的」。
        if prof != _PREFERRED_PROFILE:
            why.append("profile_downgraded")

    rows = (res.get("widthGrid") or {}).get("rows") or []
    if rows:
        on = sum(float(r.get("pct") or 0) for r in rows if r.get("onGrid"))
        off = sum(float(r.get("pct") or 0) for r in rows if not r.get("onGrid"))
        det["onGridPct"] = round(on, 1)
        if off > _OFF_GRID_MAX_PCT:
            why.append("off_grid_width")
            det["offGridPct"] = round(off, 1)

    atts = res.get("widthAttempts") or []
    if atts:
        # 走几档只是「过程」：首档 2 条错、同档重布后过了，不该算降级。
        # 但过程要留痕 —— 否则「一档过」和「五档过」在文件里长得一样。
        det["widthAttempts"] = len(atts)
        if len(atts) > 1:
            det["widthProfiles"] = [a.get("profile") for a in atts if isinstance(a, dict)]

    # 布线代价：过孔数与走线总长。
    #
    # 这两个数一直没人看，但它们直接决定成品率与报价：过孔是钻孔+电镀，是 PCB
    # 失效的主要来源之一；走线总长是寄生参数与串扰的来源。
    # 实测（同需求 DS1，33 个 PASS 跑）：过孔 10~36（3.6 倍）、走线 253~399mm（1.6 倍），
    # 全部 PASS、全部 quality=OK —— 差异整整一个量级，报告里一个字都没有。
    #
    # 只记录不判定：判阈值需要同类基线（像 size_baseline 那样离线生成进 git），
    # 而"骑在阈值上翻转"的坑已经踩过（v4 的 size_outlier 在 n=7 与 n=8 之间翻标签）。
    # 先把数字摆出来，等有 20 跑以上的基线再谈门槛。
    via_dump = ((res.get("pour") or {}).get("netlessVias") or {}).get("rounds") or []
    if via_dump and isinstance(via_dump[-1], dict):
        tot = via_dump[-1].get("total")
        if isinstance(tot, int):
            det["viaCount"] = tot
    wg = res.get("widthGrid") or {}
    if wg.get("totalLenMm") is not None:
        det["traceLenMm"] = round(float(wg["totalLenMm"]), 1)
    if wg.get("totalSegs") is not None:
        det["traceSegs"] = wg["totalSegs"]

    # 尺寸合理性：同样的需求、同一代代码，板子该在一个量级。
    # 2026-12-12 的十次真机里同时出现过 941mm²（板框旋转方向错之前的板子）和
    # 1988mm²（板框翻倍那次）—— 两次 DRC 都是 0、都判了 PASS。
    # 「撞不撞」和「板子是不是大了一倍」是两个问题，后者只能靠横向比较看出来。
    area = _area_mm2((res.get("layout") or {}).get("sizeMm"))
    if area is not None:
        det["areaMm2"] = round(area, 1)
    baseline = baseline if baseline is not None else _load_size_baseline()
    key = _size_key(spec) if spec is not None else ""
    grp = (baseline.get("groups") or {}).get(key) if key else None
    if area is not None and grp:
        try:
            med = float(grp.get("areaMedianMm2"))
        except (TypeError, ValueError):
            med = 0.0
        if med > 0:
            dev = (area - med) / med
            det["sizeMedianMm2"] = med
            # 保留两位：判定用的是未舍入值，只印一位的话 15.02% 会显示成 15.0%，
            # 看上去像"正好 15% 不该判"（v4 的真实情况），这种显示与判据对不上最招人怀疑。
            det["sizeDevPct"] = round(dev * 100, 2)
            det["sizeBaselineN"] = grp.get("n")
            if abs(dev) > _SIZE_TOLERANCE:
                why.append("size_outlier")
    elif area is not None:
        # 查过表、没命中（新需求或老产物）—— 写 null 而不是不写。
        # 「没基线所以没判」和「判过、没问题」必须能区分开。
        det["sizeBaseline"] = None

    # 尺寸守门到底守住了没有。
    #
    # 背景（2026-12-13 v38，真机）:目标 33.13×32.89，四抽实测 36.10/39.32/35.68/38.61
    # 全部超容差（+9.0%/+18.7%/+7.7%/+16.5%），守门 hit=false，JS 硬着头皮用最后一块
    # 继续布线，交付 38.61×32.63。面积 1259.8mm² 只偏离中位 +14.1% —— 刚好卡在 15%
    # 面积阈值内侧，于是 PASS + quality=OK。
    #
    # 面积判据回答的是"这块板多大"，守门回答的是"它是不是这块板该有的形状"。
    # v38 上后者明明没过（宽 +16.5%，装不进外壳），却因为前者的阈值比它松而全绿。
    # 两个判据各管一段、谁都没错，合起来就漏了 —— 所以这里补一条：守门没守住就降级。
    gate = res.get("sizeGate")
    if isinstance(gate, list) and gate and isinstance(gate[-1], dict):
        last = gate[-1]
        if last.get("hit") is False:
            why.append("size_gate_missed")
            det["sizeGateHit"] = False
            tries = [t for t in (last.get("tries") or []) if isinstance(t, dict)]
            det["sizeGateTries"] = len(tries)
            det["sizeGateTarget"] = last.get("target")
            if tries:
                # 交付的是最后抽的那一块（抽签没法"回到上一张图"），所以记它的偏差；
                # 同时记下抽签里偏差最小的那次，两者不一样就说明"最接近"只是记账。
                dev = tries[-1].get("devPct") or [None, None]
                det["sizeGateDevPct"] = dev
                best = min(tries, key=lambda t: abs((t.get("devPct") or [0, 0])[0])
                           + abs((t.get("devPct") or [0, 0])[1]))
                det["sizeGateBestDevPct"] = best.get("devPct")
                # 单一标量给 CLI 用人话讲，不逼读的人去比两个数谁大
                pairs = [(abs(dev[0] or 0), "宽"), (abs(dev[1] or 0), "高")]
                worst, edge = max(pairs)
                det["sizeGateWorstPct"] = round(worst, 1)
                det["sizeGateWorstEdge"] = edge

    if why:
        q = dict(res.get("quality") or {})
        q["grade"] = "DEGRADED"
        q["reasons"] = list(dict.fromkeys(list(q.get("reasons") or []) + why))
        q["detail"] = {**(q.get("detail") or {}), **det}
        res["quality"] = q
    elif det:
        q = dict(res.get("quality") or {})
        if not q.get("grade"):
            # 判过且合格也要写一笔：否则「没判」和「判过、合格」在 JSON 里都是 null，
            # 隔天回看分不清这块板是验过还是没有。
            q = {"grade": "OK", "reasons": [], "detail": {}}
        # 已经降级过（如覆铜缺面 pour_incomplete）的板子，也要把这次算出的明细合进去。
        # 2026-12-18 真机 boost_v3：因为这里原来要求「没有 grade 才写」，降级跑的
        # 过孔/走线/面积/线宽档全部落成 None —— 降级恰恰是最该看代价的时候。
        q["detail"] = {**(q.get("detail") or {}), **det}
        res["quality"] = q
    return res


# ---------------------------------------------------------------------------
# 规则外引脚：允许悬空名单（策略层）
#
# 为什么策略落在 Python 而不是 JS：JS 那侧只负责**摆事实**（哪个位号的哪个脚
# 没有网），判断"这个脚该不该有网"是设计决策，要能单独测、单独改、单独 review。
# 名单是 JSON，加一条型号不用改代码。
#
# 三条硬规矩（都是踩过的坑）：
# 1. 按**型号**匹配，不按位号。EDA 会把电阻编号成 U3，"U3 是 STM32"只是这块板
#    的巧合；换块板 U3 可能是电感。
# 2. 未收录一律 unknown，**绝不默认放行**。默认放行等于把"没检查"伪装成"没问题"，
#    这正是 54/54 全绿那次事故的形状。
# 3. 引脚号与引脚名两套键都收。同一颗芯片换个符号会把 VDD_1 写成 VDD1，只认号
#    或只认名都会在换符号时静默失效（本项目同类错误已复发三次）。
# ---------------------------------------------------------------------------
_FLOAT_ALLOWLIST_PATH = Path(__file__).parent / "baselines" / "float_allowlist.json"
_FLOAT_ALLOWLIST_CACHE: dict[str, Any] | None = None
_FLOAT_STATUSES = ("allow", "forbid", "decide", "unknown")

# 注入失败的三种真原因 → 人话。第四种 pin_taken（同一引脚被两条规则命中）刻意不在表里：
# 那条线是接上了的，只是规则表写重了，把它判成缺陷会让人去补一个不存在的洞。
_INJECT_FAIL_REASONS = {
    "no_designator": "位号没映射到 EDA 器件",
    "device_missing": "注入那一刻网表里还没有这个器件",
    "pin_missing": "规则写的引脚名在这颗器件的符号里不存在",
}


def _norm_pin_key(s: Any) -> str:
    """引脚名归一：去符号、转大写。"~RESET" / "RESET" / "Reset" 应当相等。"""
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def _inject_failed_index(missed: Any) -> dict[str, Any]:
    """把 `net_rules_missed` 整理成"哪些脚本该接却没接"的索引。

    为什么要这一步：`net_rules_missed` 原来是一串中文，Python 侧只能照原样印出来。
    v39 里 R_PU1/R_PU2 的 4 条规则注入失败（网表那一刻还没有这两颗件），
    这 4 个脚随后进了"规则外空脚"，被名单判成 unknown —— 报告于是写着
    「未收录·名单待补 RES 4.7k」。**诊断方向整个反了**：缺的不是名单，是注入。
    而板子照样 PASS、网络覆盖照样 11/11（那个指标数的是"网络里有没有断"，
    少两个上拉端点不等于断）。这条索引就是把方向掰回来。
    """
    idx = {"byRef": {}, "byPin": []}
    for m in missed or []:
        if not isinstance(m, dict):
            continue
        reason = str(m.get("reason") or "")
        if reason not in _INJECT_FAIL_REASONS:
            continue
        ref = str(m.get("ref") or "").strip()
        if not ref:
            continue
        ent = {"ref": ref, "pin": str(m.get("pin") or "").strip(),
               "net": str(m.get("net") or "").strip(), "reason": reason,
               "why": _INJECT_FAIL_REASONS[reason],
               "key": ref + ("|*" if reason in ("device_missing", "no_designator")
                             else "|" + str(m.get("pin") or "").strip())}
        if reason in ("device_missing", "no_designator"):
            # 器件级失败：这个件上的**每一个空脚**都该判缺陷。
            # 只标规则里写到的那个脚是不够的 —— 整颗件都悬空，没写到的脚也一样。
            idx["byRef"][ref] = ent
        else:
            idx["byPin"].append(ent)
    return idx


def _inject_fail_of(idx: dict[str, Any] | None, ref: str, bom_ref: str,
                    pin_no: Any, pin_name: Any) -> dict[str, Any] | None:
    """这个空脚是不是"规则写了要接、却没注入成功"。命中就返回那条 missed 记录。

    ref 与 bomRef 都试：生成链路里 unruled.ref 是 EDA 重排后的位号、
    bomRef 才是 BOM 原始位号，而 missed.ref 记的是 BOM 位号；修复链路里两者相同。
    只试一个会在位号被重排时静默漏判（本项目同类错误已复发三次）。
    """
    if not idx:
        return None
    refs = {r for r in (str(ref or "").strip(), str(bom_ref or "").strip()) if r}
    if not refs:
        return None
    for r in refs:
        ent = idx["byRef"].get(r)
        if ent:
            return ent
    no = str(pin_no or "").strip()
    nm = _norm_pin_key(pin_name)
    for ent in idx["byPin"]:
        if ent["ref"] not in refs:
            continue
        want = ent["pin"]
        if want.startswith("#"):
            if want[1:] == no:
                return ent
            continue
        if not nm:
            continue
        if nm in [_norm_pin_key(x) for x in want.split("|") if x.strip()]:
            return ent
    return None



def _load_float_allowlist() -> dict[str, Any]:
    """读一次缓存。文件不在就当空名单（于是全部落 unknown，照样报出来）。"""
    global _FLOAT_ALLOWLIST_CACHE
    if _FLOAT_ALLOWLIST_CACHE is None:
        try:
            _FLOAT_ALLOWLIST_CACHE = json.loads(
                _FLOAT_ALLOWLIST_PATH.read_text(encoding="utf-8"))
        except Exception:
            _FLOAT_ALLOWLIST_CACHE = {"parts": []}
    return _FLOAT_ALLOWLIST_CACHE


def _float_match_part(allow: dict[str, Any], part: str | None) -> dict[str, Any] | None:
    """型号 → 名单条目。空型号直接不匹配（否则 "" in "" 会把任何型号都匹上）。"""
    up = str(part or "").strip().upper()
    if not up:
        return None
    for ent in allow.get("parts") or []:
        for m in ent.get("match") or []:
            mm = str(m or "").upper()
            if mm and mm in up:
                return ent
    return None


def _float_pin_status(allow: dict[str, Any] | None, part: str | None,
                      pin_no: Any, pin_name: str | None) -> dict[str, Any]:
    """单个引脚 → {status, role, why, class, part_key}。

    匹配顺序：先按引脚号精确匹配，再按引脚名正则。都没命中 → unknown，
    并说清是"型号没收录"还是"型号收了但这个脚没声明"——两种情况补救动作不同。
    """
    allow = allow if allow is not None else _load_float_allowlist()
    name = str(pin_name or "").strip().upper()
    no = "" if pin_no is None else str(pin_no).strip()

    ent = _float_match_part(allow, part)
    if not ent:
        return {"status": "unknown", "role": None, "class": None, "part_key": None,
                "why": f"型号「{part or '-'}」不在允许悬空名单里"}

    cls = ent.get("class")
    for spec in ent.get("pins") or []:
        nums = [str(x).strip() for x in (spec.get("pins") or [])]
        if no and no in nums:
            return {"status": spec.get("status") or "unknown", "role": spec.get("role"),
                    "class": cls, "part_key": ent.get("key"), "why": spec.get("why")}
    if name:
        for spec in ent.get("pins") or []:
            pat = spec.get("pattern")
            if not pat:
                continue
            try:
                if re.search(str(pat), name):
                    return {"status": spec.get("status") or "unknown",
                            "role": spec.get("role"), "class": cls,
                            "part_key": ent.get("key"), "why": spec.get("why")}
            except re.error:
                # 正则写错不能静默变成"没匹配上"：这条名单本身有 bug，要让它显形
                return {"status": "unknown", "role": "allowlist_regex_error",
                        "class": cls, "part_key": ent.get("key"),
                        "why": f"名单里的正则写错了：{pat}"}
    return {"status": "unknown", "role": None, "class": cls, "part_key": ent.get("key"),
            "why": f"型号「{ent.get('key')}」已收录，但引脚 "
                    f"{no or '?'}/{name or '?'} 未声明"}


def _classify_unruled_pins(unruled: dict[str, Any] | None,
                           bom: list[dict[str, Any]] | None,
                           net_rules_missed: Any = None) -> dict[str, Any] | None:
    """给规则外空脚逐条打标签，并汇总成四类计数。

    只处理 `empty`（空网）。`wired`（规则外却有网）不动：那种情况本身就是
    "有人绕过规则接了线"，加不加标签都得人看，别用名单把它盖掉。

    `net_rules_missed` 优先于名单：**规则写了要接、注入却没成功** 的脚一定是缺陷，
    与"这颗芯片的这个脚能不能悬空"无关。先判它，才能避免 v39 那种把注入失败
    报成「名单待补 RES 4.7k」的诊断倒挂。
    """
    if not unruled:
        return None
    inject = _inject_failed_index(net_rules_missed)
    has_inject = bool(inject["byRef"] or inject["byPin"])
    # 没有空脚、也没有注入失败，就没有可判的东西。这里不能返回全 0 的结论 —— 那会印出
    # 「全部已知允许」，让"没数据"看起来像"没问题"（本项目的标准坑）。
    if (not (unruled.get("empty") or []) and not unruled.get("emptyCount")
            and not has_inject):
        return None
    allow = _load_float_allowlist()
    part_of_ref = {}
    for b in bom or []:
        r = str(b.get("ref") or "").strip()
        if r:
            part_of_ref[r] = str(b.get("part") or b.get("value") or "").strip()

    rows, counter = [], {s: 0 for s in _FLOAT_STATUSES}
    inject_rows = []
    used_inject = set()
    for rec in unruled.get("empty") or []:
        ref = str(rec.get("ref") or "")
        # rec.ref 在生成链路里是 EDA 重排后的位号；BOM 里的位号才是原始 ref。
        # 两条链路的说法不同，所以两个键都试（JS 侧同时给了 ref 与 designator）。
        key_ref = str(rec.get("bomRef") or "").strip() or ref
        part = part_of_ref.get(key_ref) or ""
        pin_no = str(rec.get("pin") or "")
        pin_nm = str(rec.get("name") or "")
        # 先判注入失败：这是"我们说要接、结果没接上"，与"这个脚能不能悬空"无关，
        # 任何名单都不该把它放行。命中就不再看名单 —— 顺序反了 v39 那种倒挂就会重演。
        inj = _inject_fail_of(inject, ref, key_ref, pin_no, pin_nm)
        if inj:
            counter["forbid"] += 1
            used_inject.add(inj["key"])
            why = (f"规则要求这个脚接 {inj['net'] or '?'}，但注入没写进网表"
                   f"（{inj['why']}）。这是接线缺陷，不是可以悬空的脚。")
            rows.append({"ref": ref, "pin": pin_no, "name": pin_nm, "part": part,
                         "status": "forbid", "role": "inject_missed", "class": "inject",
                         "part_key": None, "why": why,
                         "expect_net": inj["net"], "inject_reason": inj["reason"]})
            inject_rows.append(rows[-1])
            continue
        if not part:
            # 位号对不上 BOM：不给它编一个型号，如实落 unknown
            st = {"status": "unknown", "role": None, "class": None, "part_key": None,
                  "why": f"位号 {ref} 在 BOM 里找不到，无法确定型号"}
        else:
            st = _float_pin_status(allow, part, pin_no, pin_nm)
        status = st.get("status") if st.get("status") in _FLOAT_STATUSES else "unknown"
        counter[status] += 1
        rows.append({"ref": ref, "pin": pin_no, "name": pin_nm, "part": part,
                     "status": status, "role": st.get("role"), "class": st.get("class"),
                     "part_key": st.get("part_key"), "why": st.get("why")})

    all_inject = list(inject["byRef"].values()) + list(inject["byPin"])
    unmatched = [e for e in all_inject if e["key"] not in used_inject]
    has_decide = counter["decide"] > 0
    return {
        "policy": "float_allowlist",
        "allow": counter["allow"], "forbid": counter["forbid"],
        "decide": counter["decide"], "unknown": counter["unknown"],
        "byClass": {c: sum(1 for r in rows if r["class"] == c)
                    for c in sorted({r["class"] for r in rows if r["class"]})},
        # 明细只留需要人看的：允许悬空的不占版面
        "pins": [r for r in rows if r["status"] != "allow"],
        "allowPins": [r for r in rows if r["status"] == "allow"],
        "needsDecision": [r for r in rows if r["status"] == "decide"],
        # 注入失败单列：这是"我们的账没记上"，修法去改注入，别去改名单。
        # 和 allowlist 的 forbid 混在一处会让人拿着错的地图去找路。
        "injectFailed": len(inject_rows),
        "injectMissed": inject_rows,
        # 规则写了要接、但网表里连这些空脚都找不到 —— 比"空网"更严重（这颗件根本不在板上）。
        # 必须单列：否则它一条脚都没匹配上，会掉进"全部已知允许"那句话里，
        # 变成"手脚没了却报告一切正常"。
        "injectUnmatched": unmatched,
        "injectIndex": {"devices": sorted(inject["byRef"]), "pins": len(inject["byPin"])},
        "verdictHint": ("注入失败" if inject_rows else
                        ("注入失败（网表里连这些脚都没有）" if unmatched else
                         ("有缺陷" if counter["forbid"] else
                          ("有待定" if has_decide else
                           ("有待收录" if counter["unknown"] else "全部已知允许"))))),
    }


def _apply_float_policy(pin_check: dict[str, Any] | None,
                        bom: list[dict[str, Any]] | None,
                        net_rules_missed: Any = None) -> dict[str, Any] | None:
    """把名单标签挂到 pin_check.unruled 上（就地改，幂等）。

    `net_rules_missed` 传进来是为了先把"注入失败"从"名单待补"里摘出去。
    """
    if not pin_check:
        return pin_check
    u = pin_check.get("unruled")
    if not u:
        return pin_check
    cls = _classify_unruled_pins(u, bom, net_rules_missed)
    if cls:
        u["classified"] = cls
    return pin_check


if __name__ == "__main__":  # 手工探测入口
    info = LcedaBackend().probe()
    print(json.dumps(info, ensure_ascii=False, indent=2))

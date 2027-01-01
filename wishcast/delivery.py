"""交付结论：给一次生成一个词，说清"用户手上到底拿到了什么"。

存在的理由不是架构美观，是这个项目反复栽的同一件事：

  每个子系统都各自 PASS，合起来用户拿到一块没做成的板。

  - 电气校验 `PASS 3/3` —— 分母是 3 条规则，不是全板 96 个脚；
  - `引脚复核 57/57` —— 分母是规则条数，只证明"规则写到的脚接对了"；
  - PCB `PASS` —— 但 DRC 可能压根没跑起来（UNVERIFIED 被印成"失败"或干脆没说）；
  - 于是报告里三处 PASS 并列，退出码 0，用户直接去下单。

这里不合并各方的 PASS，反过来做：**只承认"没有任何一项没做到"才叫达成**。
每个子系统自己说"我这边没问题"不算证据 —— 这里要的是"没有任何一方报没做到"。

四档结论（不是成功/失败两分，因为"没做成"的三种原因是完全不同的行动）：

    READY       所有项都做到了 —— 可以往下走
    DEFECT      确认有缺陷（电气错 / 引脚缺 / PCB 失败 / 器件悬空）—— 去改板
    UNVERIFIED  检查器没跑起来 / 后端崩溃 —— 去修环境，别拿这份报告当通过
    SIMULATED   走的是 mock 后端 —— 只验了数据链路，没有原理图也没有 PCB

DEFECT 与 UNVERIFIED 必须分开：混成一个词，人就会拿一份空 blockers 当证据，
去查根本不存在的冲突（2026-12-11 那次就是这么耗掉半天的）。
"""
from __future__ import annotations

from typing import Any

# 退出码语义。两个非零值分开是有意的：CI 看到 1 该去改板，看到 3 该去修环境。
EXIT_BY_STATE = {"READY": 0, "SIMULATED": 0, "DEFECT": 1, "UNVERIFIED": 3}


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _pcb(artifacts: dict[str, Any] | None) -> dict[str, Any]:
    return _dict(_dict(artifacts).get("pcb"))


def _pin_classified(artifacts: dict[str, Any] | None) -> dict[str, Any]:
    return _dict(_dict(_dict(artifacts).get("pin_check")).get("unruled")).get("classified") or {}


def judge(report: dict[str, Any] | None,
          artifacts: dict[str, Any] | None = None,
          backend_note: str | None = None,
          capability: dict[str, Any] | None = None,
          mode: str = "generate") -> dict[str, Any]:
    """合成交付结论。返回 state / exit / headline / blocking / pending / evidence。

    只读，不改任何入参 —— 调用方可能还要拿同一份 artifacts 去打印。
    """
    rep = _dict(report)
    summary = _dict(rep.get("summary"))
    art = artifacts if isinstance(artifacts, dict) else None
    pcb = _pcb(art)
    cls = _pin_classified(art)
    cap = _dict(capability)

    blocking: list[dict[str, Any]] = []   # 确认没做到
    unverified: list[dict[str, Any]] = []  # 没验成（环境问题）
    pending: list[dict[str, Any]] = []     # 做到了、但有需要人知道的事

    # ---- 1. 电气规则 ----
    errors = int(summary.get("errors") or 0)
    total = int(summary.get("total") or 0)
    passed = int(summary.get("passed") or 0)
    if errors:
        rules = [str(c.get("rule") or "?") for c in (rep.get("checks") or [])
                 if isinstance(c, dict) and not c.get("passed") and c.get("level") == "error"]
        blocking.append({
            "kind": "elec_rules",
            "text": f"电气规则 {errors} 条未通过" + (f"（{', '.join(rules[:4])}）" if rules else ""),
        })

    # ---- 2. PCB 阶段 ----
    verdict = str(pcb.get("verdict") or "").upper()
    if verdict == "FAILED":
        blocking.append({"kind": "pcb_failed",
                         "text": f"PCB 阶段失败：{pcb.get('error') or '未记录原因'}"})
    elif verdict in ("UNVERIFIED", "BLOCKED") or pcb.get("drcBlocked"):
        unverified.append({
            "kind": "pcb_unverified",
            "text": f"PCB 未被检查：{pcb.get('drcBlocked') or pcb.get('error') or 'DRC 检查器没跑起来'}",
        })
    elif verdict in ("PASS", "PASS_WITH_WARNING"):
        grade = str(_dict(pcb.get("quality")).get("grade") or "")
        if grade == "DEGRADED":
            reasons = _dict(pcb.get("quality")).get("reasons") or []
            pending.append({
                "kind": "pcb_degraded",
                "text": f"PCB 质量降级（{', '.join(str(r) for r in reasons) or '未记原因'}）",
            })

    # ---- 2b. 结构约束：写了尺寸上限而实测超了 → 约束没做到，不许 READY ----
    # 2026-12-23 实测（上限 25×15，实测 30.82×13.58，布局退回「能布通优先」）：
    # pcb.note 写了超限、delivery 却仍判 READY。约束是用户要求，与 R10 预算同一口径：
    # 超了就是没做到，要给 DEFECT（板子能用，但不是用户要的那块）。
    sl = _dict(pcb.get("sizeLimit"))
    if sl and sl.get("limitMm") and sl.get("ok") is False:
        lim = "×".join(f"{v:g}" for v in (sl.get("limitMm") or []))
        act = "×".join(f"{v:g}" for v in (sl.get("actualMm") or [])) or "—"
        blocking.append({
            "kind": "size_over_limit",
            "text": f"超出尺寸上限 {lim}mm：实测 {act}mm"
                    f"（最小可行尺寸约 {act}mm，布局已退回能布通优先）",
        })

    # ---- 3. 板子根本没生成出来 ----
    if art is None:
        if backend_note:
            unverified.append({"kind": "backend_unavailable",
                               "text": f"后端没有产出任何工程：{backend_note}"})

    # ---- 3b. 引脚复核：规则内引脚没有全部对上网络就是缺陷，不许 READY ----
    # 2026-12-18 实测：buck 自愈后 VIN 3 个脚仍为空（pin_check 23/26），
    # 交付结论却因为这里没看 pin_check 而印出"引脚无已知缺陷 / READY"。
    pc = _dict((art or {}).get("pin_check"))
    pc_total = int(pc.get("total") or 0)
    pc_matched = int(pc.get("matched") or 0)
    if pc_total and pc_matched < pc_total:
        mm = pc.get("mismatched") or []
        blocking.append({
            "kind": "pin_check_mismatch",
            "text": f"引脚复核 {pc_matched}/{pc_total} 一致，"
                    f"{pc_total - pc_matched} 个脚网络不对"
                    + (f"（{'；'.join(str(x) for x in mm[:4])}）" if mm else ""),
        })

    # ---- 4. 规则外空脚：名单判成缺陷 / 注入失败 ----
    if cls:
        inject_missed = cls.get("injectMissed") or []
        forbid_total = int(cls.get("forbid") or 0)
        forbid_only = max(0, forbid_total - len(inject_missed))
        if inject_missed:
            blocking.append({
                "kind": "inject_missed",
                "text": f"{len(inject_missed)} 个脚规则要求接、注入没写进网表（改注入，不是补名单）",
            })
        if forbid_only:
            blocking.append({
                "kind": "float_forbid",
                "text": f"{forbid_only} 个脚被名单判定为不允许悬空，却空着",
            })
        decide = int(cls.get("decide") or 0)
        if decide:
            pending.append({"kind": "float_decide",
                            "text": f"{decide} 个脚需要设计拍板（名单里标为待定）"})
        unknown = int(cls.get("unknown") or 0)
        if unknown:
            pending.append({"kind": "float_unknown",
                            "text": f"{unknown} 个脚没被名单收录（未知不等于允许）"})

    # ---- 5. 没有任何网络规则的器件 ----
    unwired = (art or {}).get("unwired_refs")
    if isinstance(unwired, list) and unwired:
        blocking.append({
            "kind": "unwired_refs",
            "text": f"{len(unwired)} 颗器件没有任何网络规则，焊盘在 PCB 上无网络"
                    f"（{', '.join(str(r) for r in unwired[:6])}）",
        })

    # ---- 5b. 电路仿真（行为级，MP1584 降压）：不通过=板子参数没做到；没跑成只记 pending ----
    # 2027-01-02 接入：输出平均电压 ±5%、电感峰值电流 <4.7A、纹波 <5% 三条都过了才 ok=True。
    # 跑不了（没装 ngspice / 求解失败）不算通过，但也不冒充缺陷——放 pending 说清原因。
    sp = _dict((art or {}).get("spice"))
    if sp and not sp.get("skipped"):
        if sp.get("ok") is False:
            iss = "；".join(str(x) for x in (sp.get("issues") or [])) or "见 spice_check"
            blocking.append({"kind": "spice_failed", "text": f"电路仿真未通过：{iss}"})
        elif sp.get("ok") is None:
            pending.append({"kind": "spice_unknown",
                            "text": f"电路仿真未判定（{sp.get('unknown') or '无结果'}）"})

    # ---- 6. 需求里做不了的部分（partial）----
    not_covered = [str(t) for t in (cap.get("not_covered") or []) if str(t).strip()]
    if not_covered:
        pending.append({
            "kind": "not_covered",
            "text": f"这句需求里这些做不了：{'、'.join(not_covered)}"
                    f"（板子上没有它们，别当成有）",
        })

    # ---- 7. 按用户要求跳过的阶段 ----
    if art is not None and not pcb and not _dict(art).get("simulated"):
        if mode == "repair":
            # 修复流程本来就不碰 PCB，说成"你加了 --no-pcb"是冤枉用户
            pending.append({"kind": "pcb_skipped",
                            "text": "修复流程只复核并重画原理图接线，没有重做 PCB"})
        else:
            pending.append({"kind": "pcb_skipped", "text": "本次没推进 PCB 阶段（--no-pcb）"})

    # ---- 结论 ----
    simulated = bool(_dict(art).get("simulated"))
    if blocking:
        state = "DEFECT"
    elif unverified:
        state = "UNVERIFIED"
    elif simulated:
        state = "SIMULATED"
    else:
        state = "READY"

    grade = str(_dict(pcb.get("quality")).get("grade") or "")
    caps = f"；另有 {len(pending)} 项要注意（不阻断，但别漏看）" if pending else ""
    # READY 里不许只说"PCB PASS"：DEGRADED 也是 PASS，但档位降了 —— headline
    # 若把降级吞掉，读者就只会记住"达成"（v46 实测：线宽档位降级，PCB 仍印"通过"）。
    pcb_txt = (("未重做（修复流程只管接线）" if mode == "repair" else "未推进（--no-pcb）")
               if not pcb else
               f"{verdict or '—'}" + ("（质量降级）" if grade == "DEGRADED" else ""))
    head = {
        "READY": f"达成 —— 电气规则 {passed}/{total} 条通过，PCB {pcb_txt}，引脚无已知缺陷{caps}",
        "SIMULATED": "模拟达成（mock 后端）—— 只验证了需求解析/选型/数据链路，"
                     "没有画原理图、没有 PCB。真实效果要用 --backend lceda 跑",
        "DEFECT": f"有缺陷 —— {len(blocking)} 项没做到，别拿去下单",
        "UNVERIFIED": f"未判定 —— {len(unverified)} 项没验成，这份报告不能当通过",
    }[state]

    return {
        "state": state,
        "exit": EXIT_BY_STATE[state],
        "headline": head,
        "blocking": blocking,
        "unverified": unverified,
        "pending": pending,
        "not_covered": not_covered,
        "simulated": simulated,
        "evidence": {
            "elec_rules": {"passed": passed, "total": total, "errors": errors,
                           "warnings": int(summary.get("warnings") or 0)},
            "pcb_verdict": verdict or None,
            "pcb_quality": _dict(pcb.get("quality")).get("grade"),
            "pin_classified": {k: cls.get(k) for k in
                               ("allow", "forbid", "decide", "unknown")} if cls else None,
            "unwired_refs": unwired if isinstance(unwired, list) else None,
        },
    }


def format_lines(dv: dict[str, Any], style: str = "") -> list[str]:
    """把结论摊成给人看的几行。单独一个函数，好让测试直接断言文案。"""
    lines = [f"{style}交付：{dv.get('headline') or '?'}"]
    for b in dv.get("blocking") or []:
        lines.append(f"{style}  × {b.get('text')}")
    for u in dv.get("unverified") or []:
        lines.append(f"{style}  ? {u.get('text')}")
    for p in dv.get("pending") or []:
        lines.append(f"{style}  · {p.get('text')}")
    return lines

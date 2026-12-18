"""把真机跑的落盘摘要导出成入库证据：docs/evidence/runs.json。

为什么需要：`out/` 在 `.gitignore` 里（每跑 400KB 左右、含 EDA 工程 UUID、两个 G
量级的 Gerber）。验收表十几处把 `out/ds1_vXX` 当证据，但仓库里没有这些文件 ——
对读仓库的人来说，等于"证据在作者硬盘上"。

这里只导出可核对的**摘要**（判定、板框、面积、守门逐抽、引脚分类、DRC 计数等），
每个数字都能在 out/ 里原样找到；完整产物仍留在本机，不入库。

    python tools/export_runs.py

生成后 `docs/evidence/runs.json` 会被 tests/test_evidence_snapshot.py 校验：
验收表引用的每一次跑都必须在文件里有记录。
"""
from __future__ import annotations

import glob
import json
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "evidence" / "runs.json"
OUT_OTHER = ROOT / "docs" / "evidence" / "other_wishes.json"
OUT_ANCHOR = ROOT / "docs" / "evidence" / "pour_anchor_runs.json"

# 非 DS1 需求的真机跑（2026-12-18 验证泛化 + 重复性）。只收明确列出的目录：
# out/ 里还有 decouple_v* / case* 等实验目录，全扫会把过程噪音当证据。
# boost 7 跑 / buck24 4 跑（其中 boost_v3、boost_v7 的 verdict 是 PASS_WITH_WARNING：
# 覆铜只铺上 1/2 面，quality=DEGRADED/pour_incomplete，但交付仍是 READY）。
_BOOST = "5V输入转12V输出，输出电流1A的升压模块"
_BUCK24 = "24V输入，5V/1A降压输出"
OTHER_RUNS = {
    "boost_v1": _BOOST, "boost_v2": _BOOST, "boost_v3": _BOOST, "boost_v4": _BOOST,
    "boost_v5": _BOOST, "boost_v6": _BOOST, "boost_v7": _BOOST,
    "buck24_v1": _BUCK24, "buck24_v2": _BUCK24, "buck24_v3": _BUCK24,
    "buck24_v4": _BUCK24,
}

# 覆铜锚点修复后的验证跑（2026-12-18 晚）：
#   · 根因：缺面那两块板的底铜没有任何 GND 连接点（焊盘/走线/过孔），整片铜是孤岛，
#     preserveSilos=false 把它当死铜删光 → 只灌出顶层一面；
#   · 修法：覆铜前检查每个目标铜层有没有 GND 连接，没有就在净空最大处补 1 个 GND 缝合过孔；
#   · 这 9 跑用的是**最终代码**（含 NaN 障碍防污染）：7 次升压 + 2 次 24V 降压。
#   boost_v19/v20 的锚点确实落孔（pour.anchor.placed=true），其余 7 跑原本就有 GND 过孔。
# boost_v8~v13 是中间过程（锚点首版有 NaN 污染 → 没落成，靠第 2 轮重抽过关），不入此文件。
ANCHOR_RUNS = {
    **{f"boost_v{i}": _BOOST for i in range(14, 21)},
    **{f"buck24_v{i}": _BUCK24 for i in range(5, 7)},
}


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f.is_integer() else f


def _summary(run_dir: Path, run: str, n: int) -> dict | None:
    """一次跑的可核对摘要（runs.json 与 other_wishes.json 共用）。"""
    p = run_dir / "eda_project.json"
    if not p.exists():
        return {"run": run, "n": n, "verdict": None,
                "note": "无 eda_project.json（这一跑没推进 PCB 阶段，只到数据层）"}
    d = json.loads(p.read_text(encoding="utf-8"))
    q = d.get("pcb_quality") or {}
    det = q.get("detail") or {}
    ol = d.get("pcb_outline") or {}
    sg = d.get("pcb_size_gate") or []
    sg = sg[0] if isinstance(sg, list) and sg else (sg if isinstance(sg, dict) else {})
    tries = sg.get("tries") or []
    pc = d.get("pin_check") or {}
    unruled = pc.get("unruled") or {}
    cls = unruled.get("classified") or {}
    rout = d.get("pcb_routing") or {}
    rec = {
        "run": run,
        "n": n,
        "verdict": d.get("pcb_verdict"),
        "delivery_state": (d.get("delivery") or {}).get("state"),
        "quality": {"grade": q.get("grade"), "reasons": q.get("reasons") or []},
        "sizeMm": ol.get("sizeMm"),
        "areaMm2": _num(det.get("areaMm2")),
        "sizeDevPct": _num(det.get("sizeDevPct")),
        "sizeMedianMm2": _num(det.get("sizeMedianMm2")),
        "sizeBaselineN": det.get("sizeBaselineN"),
        "profile": det.get("profile"),
        "onGridPct": _num(det.get("onGridPct")),
        "viaCount": det.get("viaCount"),
        "traceLenMm": _num(det.get("traceLenMm")),
        "traceSegs": det.get("traceSegs"),
        "viaSnapshot": d.get("pcb_via_snapshot"),
        "sizeGate": {
            "target": sg.get("target"),
            "tolPct": sg.get("tolPct"),
            "hit": sg.get("hit"),
            "chosen": sg.get("chosen"),
            "tries": [{"sizeMm": t.get("sizeMm"), "hit": t.get("hit"),
                       "devPct": t.get("devPct")} for t in tries],
        },
        "routing": {"done": rout.get("done"), "total": rout.get("total")},
        "drc": {
            "errors": len(d.get("pcb_drc") or []),
            "verified": d.get("pcb_drc_verified"),
            "blocked": d.get("pcb_drc_blocked"),
            "blockers": len(d.get("pcb_drc_blockers") or []),
        },
        "pin": {
            "matched": pc.get("matched"),
            "total": pc.get("total"),
            "allPins": unruled.get("allPins"),
            "ruled": unruled.get("ruled"),
            "unruled": unruled.get("unruled"),
            "classified": {k: cls.get(k) for k in
                           ("allow", "forbid", "decide", "unknown", "injectFailed")
                           if k in cls},
        },
    }
    if d.get("pcb_error"):
        rec["pcbError"] = str(d["pcb_error"])[:300]
    return rec


def one(run_dir: Path) -> dict | None:
    run = run_dir.name
    m = re.fullmatch(r"ds1_v(\d+)(.*)", run)
    if not m:
        return None
    return _summary(run_dir, run, int(m.group(1)))


def other(explicit: dict[str, str] = OTHER_RUNS) -> list[dict]:
    """非 DS1 的几次真机跑，附原始需求句与已落盘的交付结论。"""
    out = []
    for name, wish in explicit.items():
        d = ROOT / "out" / name
        rec = _summary(d, name, 0)
        if not rec:
            continue
        rec["wish"] = wish
        p = d / "eda_project.json"
        if p.exists():
            raw = json.loads(p.read_text(encoding="utf-8"))
            dv = raw.get("delivery") or {}
            rec["delivery"] = {"state": dv.get("state"), "exit": dv.get("exit"),
                               "headline": dv.get("headline")}
        out.append(rec)
    return out


def anchor(explicit: dict[str, str] = ANCHOR_RUNS) -> list[dict]:
    """覆铜锚点修复后的验证跑：比通用摘要多带 pour（层/块数/锚点）与锚点检查流水。"""
    out = []
    for name, wish in explicit.items():
        d = ROOT / "out" / name
        rec = _summary(d, name, 0)
        if not rec:
            continue
        rec["wish"] = wish
        p = d / "eda_project.json"
        if not p.exists():
            out.append(rec)
            continue
        raw = json.loads(p.read_text(encoding="utf-8"))
        dv = raw.get("delivery") or {}
        rec["delivery"] = {"state": dv.get("state"), "exit": dv.get("exit"),
                           "headline": dv.get("headline")}
        pc = raw.get("pcb_pour") or {}
        anc = pc.get("anchor") or {}
        lays = [int(v) for v in (pc.get("pouredLayers") or []) if v is not None]
        rec["pour"] = {
            "layers": sorted(set(lays)),
            "blocks": pc.get("pouredCount"),
            "rolledBack": bool(pc.get("rolled_back")),
            "anchor": {k: anc.get(k) for k in
                       ("needed", "placed", "why", "gndVia", "layersMissing",
                        "spot", "clear", "bestClear", "viaId")},
        }
        rec["layoutRound"] = (raw.get("pcb_layout") or {}).get("round")
        rec["pourAnchorLog"] = raw.get("pcb_pour_anchor_log")
        out.append(rec)
    return out


def main() -> int:
    runs = []
    for d in sorted(glob.glob(str(ROOT / "out" / "ds1_v*"))):
        rec = one(Path(d))
        if rec:
            runs.append(rec)
    runs.sort(key=lambda r: (r["n"], r["run"]))
    payload = {
        "meta": {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "source": "out/ds1_v*/eda_project.json（真机 lceda 后端，同一句 DS1 需求）",
            "note": "只含可核对摘要；完整产物（Gerber/PCB/工程 UUID）不入库。"
                    "用 python tools/export_runs.py 从 out/ 重新生成。",
            "count": len(runs),
        },
        "runs": runs,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    others = other()
    other_payload = {
        "meta": {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "source": "out/boost_v1~v7、out/buck24_v1~v4 的 eda_project.json（真机 lceda 后端，串行）",
            "note": "非 DS1 的 11 次真机跑：回答「工具是不是只对这一句需求有效」（泛化）"
                    "与「能不能稳定重复」（重复性）。只含摘要，完整产物不入库；"
                    "跑批工具见 tools/stability_run.py。",
            "count": len(others),
        },
        "runs": others,
    }
    OUT_OTHER.write_text(json.dumps(other_payload, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    anchors = anchor()
    anchor_payload = {
        "meta": {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "source": "out/boost_v14~v20、out/buck24_v5~v6 的 eda_project.json（真机 lceda 后端，串行）",
            "note": "覆铜缺面根因（底铜无 GND 锚点→孤岛被当死铜删光）修复后的验证跑："
                    "最终代码 9 跑，逐跑带 pour.layers / anchor / pourAnchorLog；"
                    "boost_v19/v20 的锚点确实落孔。完整产物不入库。",
            "count": len(anchors),
        },
        "runs": anchors,
    }
    OUT_ANCHOR.write_text(json.dumps(anchor_payload, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
    print(f"已导出 {OUT}（{len(runs)} 跑，{OUT.stat().st_size // 1024} KB）")
    print(f"已导出 {OUT_OTHER}（{len(others)} 跑，{OUT_OTHER.stat().st_size // 1024} KB）")
    print(f"已导出 {OUT_ANCHOR}（{len(anchors)} 跑，{OUT_ANCHOR.stat().st_size // 1024} KB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""离线回放尺寸守门：把「已有落盘的实测外形」按不同锚点重新判一遍，看谁翻转。

用途
----
2026-12-13 17:00 把守门锚点从 `sizeNominalMm` 换成 `sizeMedianMm`。换锚点是纯判定
变化，不需要真机 —— 每块板的 `pcb_size_gate[].tries[].sizeMm` 已经记录了那一抽量到
的真实外形，拿新目标重算 hit 就能看出：谁被新规则拦下、谁照样过。

判定复刻自 `wishcast/js/pcb_stage.js` 的 `layoutWithSizeGate`（第 437 行起），
**只用于离线评估，不参与运行时判定**。JS 那边改了判据，这个脚本必须跟着改，
否则两边会悄悄漂移——所以脚本会在末尾打印它所复刻的规则，便于对照。

一个诚实的限制
--------------
原运行在**第一次命中时就 break** 了，所以落盘里的抽数受**旧判定**影响：
旧规则首抽放行 → 只有 1 条 tries；新规则若判它不合格，本该继续重抽，但那些抽没发生。
这种板子既不能算「新规则下通过」也不能算「失败」，只能记 `retry-needed`
（应重抽、结果未知）。把 retry-needed 当失败报，等于凭空压低了命中率。

用法
----
    python tools/replay_size_gate.py                    # 全部 ds1_v*，median vs nominal
    python tools/replay_size_gate.py --runs 'ds1_v3*'    # 只看某代
    python tools/replay_size_gate.py --tol 3             # 顺手看「把容差收到 3%」的代价
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import statistics
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import _load_size_baseline, _size_key  # noqa: E402
from wishcast.parser import parse_wish  # noqa: E402

WISH = "12V输入，3.3V/500mA稳压输出，带OLED显示和I2C温湿度传感器"


def hit_of(size_mm, target, tol_pct: float, swap_min_pct: float = 2.0) -> dict:
    """复刻 layoutWithSizeGate 的单抽判定（含转置规则）。"""
    w, h = float(size_mm[0]), float(size_mm[1])
    t0, t1 = float(target[0]), float(target[1])
    tol = max(0.1, tol_pct) / 100.0
    d_w, d_h = (w - t0) / t0, (h - t1) / t1
    mx = max(abs(t0), abs(t1))
    allow_swap = mx > 0 and (abs(t0 - t1) / mx) * 100.0 >= swap_min_pct
    d_w2, d_h2 = (w - t1) / t1, (h - t0) / t0
    ok1 = abs(d_w) <= tol and abs(d_h) <= tol
    ok2 = allow_swap and abs(d_w2) <= tol and abs(d_h2) <= tol
    return {"hit": ok1 or ok2, "swapAllowed": allow_swap, "swapped": ok2 and not ok1,
            "devPct": [round(d_w * 100, 2), round(d_h * 100, 2)],
            "devSwappedPct": [round(d_w2 * 100, 2), round(d_h2 * 100, 2)]}


def max_dev(size_mm, target, swap_min_pct: float = 2.0) -> float:
    """按"允许转置时取两种摆法的较小偏差"算最大单边偏差 —— 用来算抽满取最接近的顺序。"""
    w, h = float(size_mm[0]), float(size_mm[1])
    t0, t1 = float(target[0]), float(target[1])
    d1 = max(abs((w - t0) / t0), abs((h - t1) / t1))
    mx = max(abs(t0), abs(t1))
    if mx > 0 and (abs(t0 - t1) / mx) * 100.0 >= swap_min_pct:
        d2 = max(abs((w - t1) / t1), abs((h - t0) / t0))
        return min(d1, d2)
    return d1


def load_runs(pattern: str) -> list[dict]:
    rows = []
    for p in sorted(glob.glob(str(ROOT / "out" / pattern / "eda_project.json"))):
        try:
            a = json.loads(Path(p).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        gates = a.get("pcb_size_gate") or []
        if not gates or not isinstance(gates[0], dict):
            continue
        g = gates[0]
        three = [t for t in (g.get("tries") or [])
                 if isinstance(t.get("sizeMm"), list) and len(t["sizeMm"]) == 2]
        if not three:
            continue
        rows.append({"run": os.path.basename(os.path.dirname(p)),
                     "verdict": a.get("pcb_verdict"),
                     "target": g.get("target"),
                     "basis": g.get("basis"),
                     "hit": g.get("hit"),
                     "tries": three})
    return rows


def replay(rows: list[dict], target: list[float], tol_pct: float, swap_min_pct: float) -> list[dict]:
    out = []
    for r in rows:
        steps = [hit_of(t["sizeMm"], target, tol_pct, swap_min_pct) for t in r["tries"]]
        first_hit = next((i for i, s in enumerate(steps) if s["hit"]), None)
        identical = len({tuple(t["sizeMm"]) for t in r["tries"]}) == 1 and len(r["tries"]) > 1
        if first_hit is not None:
            state = "hit@1" if first_hit == 0 else f"hit@{first_hit + 1}"
        elif r["hit"] and len(r["tries"]) == 1:
            # 旧规则首抽放行 → 只抽了 1 次；新规则判不合格 → 本该重抽，但没抽
            state = "retry-needed"
        elif r["hit"]:
            state = "was-hit-now-miss"
        else:
            state = "miss"
        out.append({"run": r["run"], "oldHit": r["hit"], "state": state,
                    "first": r["tries"][0]["sizeMm"], "nTries": len(r["tries"]),
                    "step1": steps[0], "identical": identical, "verdict": r["verdict"]})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", default="ds1_v*", help="out 下的目录 glob")
    ap.add_argument("--tol", type=float, default=None,
                    help="容差%%（默认用基线/运行时约定 4%%）。传 3 可看收紧的代价")
    ap.add_argument("--swap-min", type=float, default=2.0, dest="swap_min")
    ap.add_argument("--drop", default="",
                    help="排除已知不可靠的板子（逗号分隔的版本号，如 25,26,27）："
                         "v25–v27 是「去耦在量尺寸之后 / restore 缺失」期的产物，"
                         "落盘的 tries 不代表守门行为")
    a = ap.parse_args()

    base = _load_size_baseline()
    grp = (base.get("groups") or {}).get(_size_key(parse_wish(WISH))) or {}
    if not grp:
        print("基线里没有这组需求，先跑 tools/gen_size_baseline.py")
        return 2
    tol = 4.0 if a.tol is None else a.tol
    med, nom = grp["sizeMedianMm"], grp["sizeNominalMm"]

    rows = load_runs(a.runs)
    dropped = [x.strip() for x in a.drop.split(",") if x.strip()]
    if dropped:
        bad = {f"ds1_v{x}" if not x.startswith("ds1") else x for x in dropped}
        rows = [r for r in rows if r["run"] not in bad]
        print(f"已排除：{'、'.join(sorted(bad))}（落盘不代表守门行为）")
    if not rows:
        print(f"out/{a.runs}/ 下没有带 pcb_size_gate 的板子")
        return 2

    caps = {}
    for label, tgt in (("nominal", nom), ("median", med)):
        caps[label] = replay(rows, tgt, tol, a.swap_min)

    print(f"样本 {len(rows)} 块（out/{a.runs}），容差 ±{tol}%，"
          f"转置门槛 目标长宽差 ≥{a.swap_min}%（两个锚点都按此判，"
          f"所以「旧判」指的是 nominal 锚点，不是当年运行时那套允许转置的规则）")
    print(f"锚点 nominal {nom[0]}×{nom[1]}（{grp.get('nominalRun')}）"
          f" → 允许 W [{nom[0]:.2f}, {nom[0]*(1+tol/100):.2f}] "
          f"H [{nom[1]*(1-tol/100):.2f}, {nom[1]*(1+tol/100):.2f}]")
    print(f"锚点 median  {med[0]}×{med[1]}"
          f" → 允许 W [{med[0]:.2f}, {med[0]*(1+tol/100):.2f}] "
          f"H [{med[1]*(1-tol/100):.2f}, {med[1]*(1+tol/100):.2f}]")
    print()

    hdr = f"{'run':10} {'首抽外形':>14} {'nominal 判':>12} {'median 判':>12} {'H 偏差(nom→med)':>20}"
    print(hdr)
    print("-" * 74)
    flips = []
    for old, new in zip(caps["nominal"], caps["median"]):
        w, h = old["first"]
        dev_old = (h - nom[1]) / nom[1] * 100
        dev_new = (h - med[1]) / med[1] * 100
        mark = ""
        if old["state"] != new["state"]:
            mark = "  ← 变"
            flips.append((old["run"], old["state"], new["state"], f"{w}×{h}"))
        if new["identical"]:
            mark += "  (抽数尺寸相同·restore 缺失期)"
        print(f"{old['run']:10} {w:>6}×{h:<6} {old['state']:>12} {new['state']:>12} "
              f"{dev_old:>+8.2f}% → {dev_new:>+7.2f}%{mark}")

    print()
    cnt_old = Counter(x["state"] for x in caps["nominal"])
    cnt_new = Counter(x["state"] for x in caps["median"])
    print("nominal 锚点：", dict(cnt_old))
    print("median  锚点：", dict(cnt_new))
    print(f"翻转 {len(flips)} 块：")
    for f in flips:
        print(f"  · {f[0]}：{f[1]} → {f[2]}（{f[3]}）")
    if cnt_new.get("was-hit-now-miss"):
        print("  ! 有块原本命中、新规则判不合格 —— 这类要真机复跑才能说结论，"
              "别在报告里写成「失败」")

    # H 侧实测分布：锚点该取在哪儿，看这个比看单个样本值靠谱
    hs = Counter(round(float(r["tries"][0]["sizeMm"][1]), 2) for r in rows)
    print()
    print("首抽 H 实测分布（次数）：", dict(sorted(hs.items())))
    print(f"  H 中位 {statistics.median([float(r['tries'][0]['sizeMm'][1]) for r in rows]):.2f}mm，"
          f"基线中位 {med[1]}，nominal {nom[1]}")

    print()
    print("判定复刻自 wishcast/js/pcb_stage.js:437 layoutWithSizeGate "
          f"（tol={tol}%，转置门槛 swapMinAspectPct={a.swap_min}）")
    print("注意：原运行首抽命中即 break，抽数是旧判定的产物；retry-needed 表示"
          "「新规则下应重抽」，既非通过也非失败。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

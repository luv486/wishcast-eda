#!/usr/bin/env python3
"""同话术连跑 N 次，每次回 `.epro2` 数封装自带散热孔 —— 把通过率样本翻倍。

为什么单独写这个：
  前 12 跑（v1..v12）是边改边跑，判据在变，2/5 的通过率里有"改代码"的干扰。
  这一轮代码冻结，只重复同一句需求，验的是**产线稳定性**本身。

每次运行记三样东西：
  1. 真机判定（PASS / FAILED / 未判定），来自 eda_project.json
  2. 板框与本体余量（G32）、线宽网格命中（G30）
  3. **回 epro2 数孔**：封装自带的 4 个 1mm 散热孔（dia24/hole12、无网名）是否还在
     —— 这是 G34「清铜不得删封装自带孔」的离线铁证，不看代码自觉，只看落盘文件

用法:
  python tools/pcb_probe/2026-12-12_1810_五跑复验.py            # 默认 5 跑
  python tools/pcb_probe/2026-12-12_1810_五跑复验.py --runs 10 --start 13
"""
from __future__ import annotations

import argparse
import collections
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from epru_read import split_rec, _load_text  # noqa: E402

WISH = "12V输入，3.3V/500mA稳压输出，带OLED显示和I2C温湿度传感器"
HERE = Path(__file__).resolve().parent / "2026-12-12_1810"


def count_vias(epro2: Path) -> dict:
    """按 (viaDia, holeDia, netName) 归类，重点抓 24/12 无网名那 4 个。"""
    if not epro2.exists():
        return {"error": "no epro2", "total": None}
    txt = _load_text(epro2)
    rows = []
    for line in txt.splitlines():
        r = split_rec(line)
        if not r or r[0].get("type") != "VIA":
            continue
        try:
            d = json.loads(r[1].rstrip("|"))
        except Exception:
            continue
        rows.append((d.get("viaDiameter"), d.get("holeDiameter"), d.get("netName") or ""))
    by_size = collections.Counter((a, b) for a, b, _ in rows)
    heat = sum(1 for a, b, n in rows if a == 24 and b == 12 and not n)
    return {
        "total": len(rows),
        "bySize": {f"{a}/{b}": c for (a, b), c in sorted(by_size.items(), key=lambda x: -x[1])},
        "heatSink": heat,
    }


def brief(outdir: Path) -> dict:
    p = outdir / "eda_project.json"
    if not p.exists():
        return {"verdict": None, "error": "没有 eda_project.json"}
    d = json.loads(p.read_text(encoding="utf-8"))
    drc = d.get("pcb_drc")
    lay = d.get("pcb_layout") or {}
    out = d.get("pcb_outline") or {}
    verts = d.get("pcb_width_verify") or []
    grid = d.get("pcb_width_grid") or {}
    rows = grid.get("rows") or []
    on = [r for r in rows if r.get("onGrid")]
    off = [r for r in rows if not r.get("onGrid")]
    return {
        "verdict": d.get("pcb_verdict"),
        "drcCount": len(drc) if isinstance(drc, list) else None,
        "drcBlocked": d.get("pcb_drc_blocked"),
        "drcVerified": d.get("pcb_drc_verified"),
        "inherent": d.get("pcb_drc_inherent"),
        "sizeMm": lay.get("sizeMm"),
        "fingerprint": lay.get("fingerprint"),
        "outlineOk": out.get("ok"),
        "marginMil": out.get("marginMil"),
        "viaSnapshot": d.get("pcb_via_snapshot"),
        "heatKeptReported": _kept_vias(d),
        "gridProfile": (d.get("pcb_width_classes") or {}).get("profile"),
        "gridOnPct": round(sum(r.get("pct") or 0 for r in on), 1),
        "gridOffPct": round(sum(r.get("pct") or 0 for r in off), 1),
        "netCount": (d.get("route_plan") or {}).get("nets"),
    }


def _kept_vias(d: dict) -> int | None:
    for a in d.get("pcb_width_attempts") or []:
        cl = a.get("cleared") or {}
        if "keptVias" in cl:
            return cl["keptVias"]
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--start", type=int, default=13, help="起始版本号，产物落 out/ds1_vN")
    ap.add_argument("--timeout", type=int, default=900)
    a = ap.parse_args()

    HERE.mkdir(parents=True, exist_ok=True)
    results = []
    t_all = time.time()

    for i in range(a.start, a.start + a.runs):
        outdir = ROOT / "out" / f"ds1_v{i}"
        log = HERE / f"run_v{i}.log"
        print(f"\n===== v{i} 开跑 {time.strftime('%H:%M:%S')} → {outdir} =====", flush=True)
        t0 = time.time()
        with log.open("w", encoding="utf-8", errors="ignore") as fh:
            rc = subprocess.call(
                [sys.executable, "-m", "wishcast", WISH, "--backend", "lceda",
                 "--out", str(outdir)],
                cwd=str(ROOT), stdout=fh, stderr=subprocess.STDOUT,
                timeout=a.timeout,
            )
        dt = round(time.time() - t0, 1)
        b = brief(outdir)
        v = count_vias(outdir / "manufacturing" / "project.epro2")
        row = {"run": f"v{i}", "rc": rc, "sec": dt, "log": str(log), **b, "vias": v}
        results.append(row)
        print(
            f"v{i}: rc={rc} {dt}s verdict={b.get('verdict')} drc={b.get('drcCount')} "
            f"blocked={b.get('drcBlocked')} size={b.get('sizeMm')} margin={b.get('marginMil')} "
            f"gridOn={b.get('gridOnPct')}% viaTotal={v.get('total')} heatSink={v.get('heatSink')}",
            flush=True,
        )

    ok = [r for r in results if r.get("verdict") == "PASS"
          and r.get("drcCount") == 0 and r.get("drcVerified") is True]
    heat_ok = [r for r in results if r.get("vias", {}).get("heatSink") == 4]
    summary = {
        "wish": WISH,
        "runs": len(results),
        "passed": len(ok),
        "passRate": f"{len(ok)}/{len(results)}",
        "heatSinkKept": f"{len(heat_ok)}/{len(results)}",
        "totalSec": round(time.time() - t_all, 1),
        "detail": results,
    }
    (HERE / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n================ 汇总 ================", flush=True)
    print(f"通过（PASS 且 DRC=0 且已复核）: {summary['passRate']}", flush=True)
    print(f"4 个散热孔都在               : {summary['heatSinkKept']}", flush=True)
    for r in results:
        print(f"  {r['run']:>4} {str(r.get('verdict')):>7} drc={r.get('drcCount')!s:>4} "
              f"size={r.get('sizeMm')} 孔={r.get('vias', {}).get('total')}"
              f"(散热{r.get('vias', {}).get('heatSink')}) {r['sec']}s", flush=True)
    print(f"\n明细 → {HERE / 'summary.json'}", flush=True)
    return 0 if len(ok) == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

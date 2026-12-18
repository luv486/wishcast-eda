#!/usr/bin/env python
"""重复性 / 稳定性跑批：同一句需求跑 N 次，逐次落盘再一起对照。

为回答"换一句需求还灵不灵"之后的下一个问题："那它能稳定重复吗？"——
单次 PASS 不说明任何事；同类跑次多了，看**通过率**、**尺寸/面积的波动**、
**守门要抽几次**才说明问题。

用法（必须已登录 EDA 客户端；整机单实例锁，所以本工具串行跑）：
    python tools/stability_run.py --runs 3
    python tools/stability_run.py --only boost --runs 3 --start-at 2
    python tools/stability_run.py --summary-only

每次跑写到 `out/<tag>_v<N>/`（与 `ds1_vNN` 同级、产物结构相同），
跑完汇总写到 `out/_stability/summary.json`。
摘要字段复用 tools/export_runs.py 的 `_summary()`，不在这里再抄一套映射。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "out"
SUMMARY = OUT / "_stability" / "summary.json"

# 跑批清单：tag -> 需求句。与 tools/export_runs.py 的 OTHER_RUNS 对应。
BATTERY: dict[str, str] = {
    "boost": "5V输入转12V输出，输出电流1A的升压模块",
    "buck24": "24V输入，5V/1A降压输出",
}


def _load_export_runs():
    path = ROOT / "tools" / "export_runs.py"
    spec = importlib.util.spec_from_file_location("wc_export_runs", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_EXPORT = _load_export_runs()


def _run_one(tag: str, wish: str, idx: int, timeout: int = 420) -> dict:
    """跑一次，返回可对照的一行摘要。失败本身就是要记录的结论，不抛出。"""
    run_name = f"{tag}_v{idx}"
    out_dir = OUT / run_name
    if out_dir.exists():
        shutil.rmtree(out_dir)
    cmd = [sys.executable, "-m", "wishcast", wish,
           "--backend", "lceda", "--out", f"out/{run_name}"]
    t0 = time.monotonic()
    try:
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        code, stdout, stderr = r.returncode, r.stdout or "", r.stderr or ""
    except subprocess.TimeoutExpired as exc:
        code = -9
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
    dur = round(time.monotonic() - t0, 1)

    rec = {"run": run_name, "tag": tag, "idx": idx, "wish": wish,
           "exit": code, "dur_s": dur,
           "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    summ = _EXPORT._summary(out_dir, run_name, idx)
    if summ and "delivery_state" in summ:
        rec.update(summ)
    else:
        rec["verdict"] = None
        rec["note"] = (summ or {}).get("note", "")
        rec["error_tail"] = (stderr or stdout)[-600:]
    proj = out_dir / "eda_project.json"
    if proj.exists():
        dv = (json.loads(proj.read_text(encoding="utf-8")).get("delivery") or {})
        rec["deliveryExit"] = dv.get("exit")
        rec["headline"] = dv.get("headline")
        rec["pending"] = dv.get("pending") or []
    return rec


def load_summary() -> list[dict]:
    if not SUMMARY.exists():
        return []
    try:
        return json.loads(SUMMARY.read_text(encoding="utf-8")).get("runs") or []
    except Exception:
        return []


def save_summary(runs: list[dict]) -> None:
    SUMMARY.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "meta": {
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "note": "稳定性跑批原始汇总；入库证据见 docs/evidence/other_wishes.json",
        },
        "runs": runs,
    }
    SUMMARY.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")


def summarize(runs: list[dict]) -> str:
    """按 tag 分组：通过率、尺寸/面积样本、守门命中与抽数。"""
    lines, tags = [], []
    for r in runs:
        if r.get("tag") not in tags:
            tags.append(r.get("tag"))
    for tag in tags:
        rs = [r for r in runs if r.get("tag") == tag]
        n = len(rs)
        ok = sum(1 for r in rs if r.get("verdict") == "PASS" and r.get("exit") == 0)
        sizes = [r.get("sizeMm") for r in rs if r.get("sizeMm")]
        areas = sorted(r["areaMm2"] for r in rs if r.get("areaMm2") is not None)
        tries = [len((r.get("sizeGate") or {}).get("tries") or []) for r in rs]
        hit = sum(1 for r in rs if (r.get("sizeGate") or {}).get("hit"))
        lines.append(f"[{tag}] {ok}/{n} PASS")
        for r in rs:
            sg = r.get("sizeGate") or {}
            pin = r.get("pin") or {}
            lines.append(f"   {r['run']:<12} exit={r.get('exit')} verdict={r.get('verdict')} "
                         f"delivery={r.get('delivery_state')} size={r.get('sizeMm')} "
                         f"area={r.get('areaMm2')} pin={pin.get('matched')}/{pin.get('total')} "
                         f"drc={(r.get('drc') or {}).get('errors')} "
                         f"gate_hit={sg.get('hit')} tries={len(sg.get('tries') or [])} "
                         f"dur={r.get('dur_s')}s")
            if r.get("pcbError"):
                lines.append(f"        pcbError: {str(r['pcbError'])[:160]}")
            if r.get("error_tail"):
                lines.append(f"        error: {str(r['error_tail'])[-200:].replace(chr(10), ' ')}")
        if sizes:
            lines.append(f"   尺寸样本: {sizes}")
        if areas:
            spread = (max(areas) - min(areas)) / (sum(areas) / len(areas)) * 100 if len(areas) > 1 else 0.0
            lines.append(f"   面积样本: {areas}  极差/均值 {spread:.1f}%")
        lines.append(f"   守门命中 {hit}/{n}；抽数分布 {tries}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=3, help="每个需求跑几次（默认 3）")
    ap.add_argument("--only", default=None, choices=sorted(BATTERY), help="只跑某个 tag")
    ap.add_argument("--start-at", type=int, default=1, help="起始编号（默认 1；重跑已有目录会覆盖）")
    ap.add_argument("--summary-only", action="store_true", help="不跑，只打印现有汇总")
    ap.add_argument("--timeout", type=int, default=420, help="单次超时秒数")
    args = ap.parse_args()

    runs = load_summary()
    if args.summary_only:
        print(summarize(runs))
        return 0

    tags = [args.only] if args.only else list(BATTERY)

    # 已有的旧跑次（如手工跑过的 v1）先补进汇总，免得 --start-at 2 时表里缺它
    for tag in tags:
        for i in range(1, args.start_at):
            run_name = f"{tag}_v{i}"
            if any(r.get("run") == run_name for r in runs):
                continue
            out_dir = OUT / run_name
            summ = _EXPORT._summary(out_dir, run_name, i)
            if summ and "delivery_state" in summ:
                summ.update({"tag": tag, "idx": i, "wish": BATTERY[tag],
                             "exit": 0 if summ.get("delivery_state") == "READY" else None,
                             "dur_s": None, "at": None})
                runs.append(summ)
    runs.sort(key=lambda r: (r.get("tag", ""), r.get("idx", 0)))

    for tag in tags:
        wish = BATTERY[tag]
        for i in range(args.start_at, args.start_at + args.runs):
            run_name = f"{tag}_v{i}"
            print(f"--- {run_name}: {wish}", flush=True)
            rec = _run_one(tag, wish, i, timeout=args.timeout)
            print(f"    exit={rec['exit']} verdict={rec.get('verdict')} "
                  f"delivery={rec.get('delivery_state')} dur={rec['dur_s']}s", flush=True)
            if rec.get("error_tail"):
                print("    ERR:", rec["error_tail"][-300:].replace("\n", " "), flush=True)
            runs = [r for r in runs if r.get("run") != run_name] + [rec]
            runs.sort(key=lambda r: (r.get("tag", ""), r.get("idx", 0)))
            save_summary(runs)
    print()
    print(summarize(runs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B 方案实测：口语需求下「规则解析 vs --llm 增强」逐条对照。

测什么：同样的 8 条口语/常见需求，规则解析器能直接吃对几条；开 `--llm`
（模型只填字段、严格校验、数字必须有原话依据、失败回退规则）后能补对几条，
有没有把本来就能解析的需求改坏。判分仍是确定性的——期望字段写死在用例里，
不看模型自夸。

用法：
  python tools/llm_bench.py --json tools/llm_bench_results.json
  python tools/llm_bench.py --only c1,c2 --md docs/llm解析增强对照.md
环境变量同 wishcast.llm：WISHCAST_LLM_API_KEY（或 DEEPSEEK_API_KEY）、
WISHCAST_LLM_BASE_URL、WISHCAST_LLM_MODEL。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wishcast.llm import LlmError, llm_config, parse_wish_llm  # noqa: E402
from wishcast.preflight import preflight  # noqa: E402


# 期望字段：board/power/constraints 的扁平投影
CASES: list[dict] = [
    {
        "id": "c1", "title": "中文口语 + 风扇",
        "wish": "充电宝 3.7 伏升到 5 伏，带得动 1 安的小风扇",
        "expect": {"board_type": "boost", "input_voltage_v": 3.7,
                   "output_voltage_v": 5.0, "output_current_a": 1.0},
    },
    {
        "id": "c2", "title": "「升成」不是「升压」",
        "wish": "把 3.7V 升成 5V/1A 输出",
        "expect": {"board_type": "boost", "input_voltage_v": 3.7,
                   "output_voltage_v": 5.0, "output_current_a": 1.0},
    },
    {
        "id": "c3", "title": "全中文数字",
        "wish": "十二伏输入，五点零伏输出，两安电流的降压板",
        "expect": {"board_type": "buck", "input_voltage_v": 12.0,
                   "output_voltage_v": 5.0, "output_current_a": 2.0},
    },
    {
        "id": "c4", "title": "「降到」+ LDO",
        "wish": "用 LDO 把 5V 降到 3.3V，给传感器供电 100mA",
        "expect": {"board_type": "buck", "input_voltage_v": 5.0,
                   "output_voltage_v": 3.3, "output_current_a": 0.1},
    },
    {
        "id": "c5", "title": "「降到」写成「降」",
        "wish": "24V 降到 12V 输出 2A，降压",
        "expect": {"board_type": "buck", "input_voltage_v": 24.0,
                   "output_voltage_v": 12.0, "output_current_a": 2.0},
    },
    {
        "id": "c6", "title": "规则已能解析（带预算）",
        "wish": "12V 转 5V 1A 降压，预算 3 元以内",
        "expect": {"board_type": "buck", "input_voltage_v": 12.0,
                   "output_voltage_v": 5.0, "output_current_a": 1.0,
                   "max_cost_cny": 3.0},
    },
    {
        "id": "c7", "title": "规则已能解析（mA 换算）",
        "wish": "5V 输入，12V 输出 300mA，升压",
        "expect": {"board_type": "boost", "input_voltage_v": 5.0,
                   "output_voltage_v": 12.0, "output_current_a": 0.3},
    },
    {
        "id": "c8", "title": "规则已能解析（预算 + 电流）",
        "wish": "输入 9V，输出 5V，电流 2A，降压，成本不超过 4 元",
        "expect": {"board_type": "buck", "input_voltage_v": 9.0,
                   "output_voltage_v": 5.0, "output_current_a": 2.0,
                   "max_cost_cny": 4.0},
    },
]


def flat_fields(spec: dict) -> dict:
    """把 spec.to_dict() 压成可比对的小字典。"""
    power = spec.get("power") or {}
    cons = spec.get("constraints") or {}
    return {
        "board_type": spec.get("board_type"),
        "input_voltage_v": power.get("input_voltage_v"),
        "output_voltage_v": power.get("output_voltage_v"),
        "output_current_a": power.get("output_current_a"),
        "period_ms": spec.get("period_ms"),
        "max_cost_cny": cons.get("max_cost_cny"),
        "board_size_mm": cons.get("board_size_mm"),
    }


def fields_match(spec: dict, expect: dict) -> tuple[bool, str]:
    got = flat_fields(spec)
    bad = []
    for k, want in expect.items():
        gv = got.get(k)
        if isinstance(want, (int, float)) and isinstance(gv, (int, float)):
            if abs(gv - want) > 1e-6 * max(1.0, abs(want)):
                bad.append(f"{k}: 期望 {want} 实际 {gv}")
        elif gv != want:
            bad.append(f"{k}: 期望 {want} 实际 {gv}")
    return (not bad), "；".join(bad)


def run_case(case: dict, cfg: dict) -> dict:
    wish = case["wish"]
    pf_rule = preflight(wish)
    rule_ok, rule_why = fields_match(pf_rule["parsed"], case["expect"])
    rule = {
        "verdict": pf_rule["verdict"],
        "fields_ok": rule_ok,
        "fields_note": rule_why,
        "usable": rule_ok and pf_rule["verdict"] == "ready",
        "fields": flat_fields(pf_rule["parsed"]),
    }
    spec, meta = parse_wish_llm(wish, cfg=cfg)
    spec_d = spec.to_dict()
    llm_ok, llm_why = fields_match(spec_d, case["expect"])
    pf_llm = preflight(wish, spec=spec, parse_meta=meta)
    llm = {
        "used": meta["used"],
        "reason": meta["reason"],
        "issues": meta["issues"],
        "fields_ok": llm_ok,
        "fields_note": llm_why,
        "usable": llm_ok and pf_llm["verdict"] != "unsupported",
        "verdict_after": pf_llm["verdict"],
        "fields": flat_fields(spec_d),
        "tokens": meta.get("usage"),
        "ms": meta.get("ms"),
        "reply": meta.get("reply", ""),
    }
    return {"id": case["id"], "title": case["title"], "wish": wish,
            "expect": case["expect"], "rule": rule, "llm": llm}


def render_md(result: dict) -> str:
    cases = result["cases"]
    lines = [
        "# 口语需求：规则解析 vs --llm 解析增强",
        "",
        f"> 生成时间：{result['meta']['date']} · 模型：{result['meta']['model']} · 温度 0 · "
        f"wishcast {result['meta']['wishcast_version']}",
        "> 复现：`python tools/llm_bench.py --json tools/llm_bench_results.json "
        "--md docs/llm解析增强对照.md`",
        "> 判分确定性：期望字段写死在用例里；`--llm` 的字段必须过「枚举/类型/范围/原话数字依据」"
        "全部校验才算采信，任一不过回退规则解析。",
        "",
        "| # | 需求 | 规则解析（结论 / 字段对） | 模型增强（采信 / 结论 / 字段对） | tokens 入/出 | 耗时 ms |",
        "|---|---|---|---|---|---|",
    ]
    for c in cases:
        r, l = c["rule"], c["llm"]
        tk = l.get("tokens") or {}
        tok = f"{tk.get('prompt_tokens', '—')}/{tk.get('completion_tokens', '—')}"
        r_cell = f"{r['verdict']} / {'✓' if r['fields_ok'] else '✗'}"
        used = "采信" if l["used"] == "llm" else "回退"
        l_cell = f"{used} / {l['verdict_after']} / {'✓' if l['fields_ok'] else '✗'}"
        lines.append(f"| {c['id']} | {c['wish']} | {r_cell} | {l_cell} | {tok} | {l.get('ms', '—')} |")
    s = result["summary"]
    lines += [
        "",
        f"- 规则解析可直接用（ready 且字段一致）：**{s['rule_usable']}/{s['total']}**",
        f"- 模型增强后可用（字段一致且预检不拒绝）：**{s['llm_usable']}/{s['total']}**",
        f"- 模型回退规则解析：{s['fallbacks']} 条"
        + ("（" + "；".join(s["fallback_notes"]) + "）" if s["fallback_notes"] else ""),
        f"- token 合计（入/出）：{s['prompt_tokens']}/{s['completion_tokens']}；"
        f"单条成功/回退均计一次调用，平均每次 {s['prompt_tokens'] // max(1, s['total'])}/"
        f"{s['completion_tokens'] // max(1, s['total'])} tokens",
        "- 口径：默认不带动模型的分支一条都没变；`--llm` 只是可选解析增强，下游全部仍走确定性链路。",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="llm_bench.py", description="规则 vs --llm 解析增强对照")
    ap.add_argument("--only", default="", help="只跑指定用例 id（逗号分隔）")
    ap.add_argument("--json", default="", help="结果 JSON 输出路径")
    ap.add_argument("--md", default="", help="Markdown 输出路径")
    args = ap.parse_args(argv)

    cfg = llm_config()
    if not cfg:
        print("未配置模型 key：请设置 WISHCAST_LLM_API_KEY（或 DEEPSEEK_API_KEY）", file=sys.stderr)
        return 2
    only = {s.strip() for s in args.only.split(",") if s.strip()}
    cases = [c for c in CASES if not only or c["id"] in only]
    if not cases:
        print(f"没有匹配的用例；可用：{', '.join(c['id'] for c in CASES)}", file=sys.stderr)
        return 2

    out_cases: list[dict] = []
    for c in cases:
        try:
            rec = run_case(c, cfg)
        except LlmError as exc:
            print(f"{c['id']} 无法运行：{exc}", file=sys.stderr)
            return 2
        out_cases.append(rec)
        r, l = rec["rule"], rec["llm"]
        print(f"[{c['id']}] 规则={r['verdict']}/{'✓' if r['fields_ok'] else '✗'} "
              f"模型={l['used']}/{l['verdict_after']}/{'✓' if l['fields_ok'] else '✗'}"
              + (f"（{l['reason']}）" if l["used"] != "llm" else ""))

    pt = ct = 0
    for rec in out_cases:
        tk = rec["llm"].get("tokens") or {}
        pt += int(tk.get("prompt_tokens") or 0)
        ct += int(tk.get("completion_tokens") or 0)
    result = {
        "meta": {"date": datetime.now().isoformat(timespec="seconds"),
                 "model": cfg["model"], "base_url": cfg["base_url"],
                 "wishcast_version": __import__("wishcast").__version__},
        "cases": out_cases,
        "summary": {
            "total": len(out_cases),
            "rule_usable": sum(1 for r in out_cases if r["rule"]["usable"]),
            "llm_usable": sum(1 for r in out_cases if r["llm"]["usable"]),
            "fallbacks": sum(1 for r in out_cases if r["llm"]["used"] != "llm"),
            "fallback_notes": [f"{r['id']}:{r['llm']['reason'][:40]}"
                               for r in out_cases if r["llm"]["used"] != "llm"],
            "prompt_tokens": pt, "completion_tokens": ct,
        },
    }
    if args.json:
        p = Path(args.json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON：{p}")
    if args.md:
        md = render_md(result)
        p = Path(args.md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(md, encoding="utf-8")
        print(md)
        print(f"Markdown：{p}")
    s = result["summary"]
    print(f"汇总：规则可用 {s['rule_usable']}/{s['total']}，模型增强可用 {s['llm_usable']}/{s['total']}，"
          f"回退 {s['fallbacks']}，tokens {s['prompt_tokens']}/{s['completion_tokens']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

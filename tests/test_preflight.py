"""--preflight 预检契约单测。

这个模块是给前端弹窗用的数据契约，判定一旦漂移，前端就会弹错窗、
或者该弹的时候不弹（比如把"做不了的需求"说成"能做"，用户等半天出残板）。

重点覆盖两类：
1. verdict 判定：规范 / 缺参数 / 超能力，三类边界不能混；
2. **不做残板承诺**：超能力需求必须判 unsupported，不能判成可生成。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.preflight import preflight  # noqa: E402

# (需求, 期望 verdict, 说明)
VERDICTS: list[tuple[str, str, str]] = [
    ("12V输入，3.3V/500mA稳压输出", "ready", "参数齐全且能力覆盖 → 直接跑"),
    ("锂电池供电的555呼吸灯板，Type-C充电，呼吸周期2秒", "ready", "标准案例 → 直接跑"),
    ("5V输入转12V输出，输出电流1A的升压模块", "ready", "升压案例 → 直接跑"),
    ("做一个USB转串口的小板", "ready", "USB 转串口已支持 → 直接跑"),
    ("12V转3.3V", "needs_align", "只缺电流 → 补齐可做"),
    ("做个USB供电的降压板", "partial", "USB 做不了但降压能做 → 部分生成"),
    ("生成usb拓展坞的电路图", "unsupported", "USB 不在覆盖范围 → 明确拒绝"),
    ("做个USB hub扩展坞", "unsupported", "HUB 芯片无选型 → 明确拒绝"),
    ("帮我设计一个恒流LED驱动板", "unsupported", "恒流拓扑不做 → 明确拒绝"),
]

# 每个 verdict 必须给出的字段
REQUIRED_FIELDS = ["verdict", "parsed", "gaps", "unsupported", "capability",
                    "ai_prompt", "native_hint", "summary"]


def main() -> int:
    failed = 0

    for text, expected, desc in VERDICTS:
        res = preflight(text)
        got = res["verdict"]
        if got == expected:
            print(f"[PASS] {desc}")
            print(f"       {text}")
            print(f"       verdict={got}  置信度={res['summary']['confidence']}")
        else:
            failed += 1
            print(f"[FAIL] {desc}")
            print(f"       需求：{text}")
            print(f"       期望 verdict={expected}，实际 {got}")

    # 契约字段完整性
    res = preflight("12V转3.3V")
    missing = [f for f in REQUIRED_FIELDS if f not in res]
    if missing:
        failed += 1
        print(f"[FAIL] 契约字段缺失：{missing}")
    else:
        print(f"[PASS] 契约字段完整（{len(REQUIRED_FIELDS)} 个字段齐备）")

    # ai_prompt 必须自包含：包含用户原话与缺口，且要求模型不要编数字
    res = preflight("12V转3.3V")
    prompt = res["ai_prompt"]
    checks = [
        ("12V转3.3V" in prompt, "提示词含用户原话"),
        ("输出电流" in prompt, "提示词点明缺哪个参数"),
        ("不要自己编数字" in prompt, "提示词禁止模型编造参数"),
    ]
    for ok, label in checks:
        if ok:
            print(f"[PASS] {label}")
        else:
            failed += 1
            print(f"[FAIL] {label}")

    # 不可复现性检查：同一输入两次结果必须一致（前端会缓存这个结果）
    a = preflight("生成usb拓展坞的电路图")
    b = preflight("生成usb拓展坞的电路图")
    if a == b:
        print("[PASS] 预检结果可复现（两次调用完全一致）")
    else:
        failed += 1
        print("[FAIL] 预检结果不可复现")

    # 纯函数性：不得因为调用而写文件或产生副作用（用两次调用结果一致间接验证）
    # partial 场景必须既说清"能做"也说清"做不了"，不能只报一边
    res = preflight("做个USB供电的降压板")
    if res["verdict"] == "partial":
        can = res["capability"]["can_do"]
        cannot = res["capability"]["cannot_do"]
        if can and cannot:
            print(f"[PASS] partial 同时列出能做与做不了：能做={can} 做不了={cannot}")
        else:
            failed += 1
            print(f"[FAIL] partial 未同时列出两侧：can_do={can} cannot_do={cannot}")
    else:
        failed += 1
        print(f"[FAIL] partial 判定未生效：{res['verdict']}")

    print("-" * 70)
    total = len(VERDICTS) + 1 + len(checks) + 2
    passed = total - failed
    print(f"结果：{passed}/{total} 通过")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

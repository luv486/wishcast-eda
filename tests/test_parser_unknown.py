"""unknown_terms 单测：词表外表述必须被如实报告，词表内表述不得误报。

背景：README 承诺"未覆盖的表述会进入 unknown_terms，不臆造"，但实现里该字段
恒为空——文档说谎。本测试把这个承诺钉死，同时防止"宁可误报也不漏报"的
过度检测（误报会让 --preflight 的弹窗无意义地一直弹）。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.parser import parse_wish  # noqa: E402

CASES: list[tuple[str, list[str], str]] = [
    # (需求, 期望的 unknown_terms, 说明)
    ("12V输入，3.3V/500mA稳压输出", [], "完整规范需求：无未知词"),
    ("锂电池供电的555呼吸灯板，Type-C充电，呼吸周期2秒", [], "标准案例：全认得"),
    ("5V输入转12V输出，输出电流1A的升压模块", [], "单位与数字不得误报"),
    ("12V输入，3.3V/500mA稳压输出，带OLED显示和I2C温湿度传感器", [], "外设全认得"),
    ("生成usb拓展坞的电路图", ["usb"], "词表外的接口类型要报出来"),
    ("做个USB hub扩展坞", ["USB", "hub"], "英文未识别词逐个报告"),
    ("帮我设计一个恒流LED驱动板", ["恒流", "LED", "驱动"], "拓扑未覆盖要报出来"),
    ("做一个USB转串口的小板，引出TXD和RXD", [], "串口板全认得（含 TXD/RXD 引脚词）"),
    ("用CH340做个串口板", [], "型号词直接识别"),
]


def main() -> int:
    failed = 0
    for text, expected, desc in CASES:
        got = parse_wish(text).unknown_terms
        if got == expected:
            print(f"[PASS] {desc}")
            print(f"       {text}")
            print(f"       unknown_terms={got}")
        else:
            failed += 1
            print(f"[FAIL] {desc}")
            print(f"       需求：{text}")
            print(f"       期望：{expected!r}")
            print(f"       实际：{got!r}")

    # 置信度必须随未知词下降，否则 --preflight 会把"做不了的需求"当成高置信
    hi = parse_wish("12V输入，3.3V/500mA稳压输出")
    lo = parse_wish("生成usb拓展坞的电路图")
    if lo.confidence < hi.confidence:
        print(f"[PASS] 置信度随未知词下降：{hi.confidence} > {lo.confidence}")
    else:
        failed += 1
        print(f"[FAIL] 置信度未随未知词下降：{hi.confidence} vs {lo.confidence}")

    print("-" * 70)
    passed = len(CASES) + 1 - failed
    total = len(CASES) + 1
    print(f"结果：{passed}/{total} 通过")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

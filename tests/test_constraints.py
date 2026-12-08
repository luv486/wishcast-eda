"""约束解析单测：成本上限与板框上限。

背景：官方"挑战目标"里明文要"成本约束、结构约束"，而 `constraints` 一直是
`{"max_cost_cny": None, "layers": 2, "board_size_mm": None}` 的死值——
字段在、能力不在。本测试把两件事钉死：

1. **识别得准**：常见说法都要抓出来（元/块/¥/成本/预算；30x25mm / 40×30mm / 25mm*20mm）；
2. **不乱猜**：没写约束就必须是 None，尤其是"5V""1A""2秒"这类数字不能被当成钱或尺寸。

第 2 条比第 1 条重要：臆造一个上限会让 R10 拿假上限判失败，比不支持更糟。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.parser import parse_wish  # noqa: E402


class TestCostConstraint(unittest.TestCase):
    def test_unit_suffix(self):
        s = parse_wish("做一块5元以内的USB风扇控制板")
        self.assertEqual(s.constraints["max_cost_cny"], 5.0)

    def test_keyword_then_number(self):
        s = parse_wish("做一个3.3V/500mA稳压板，成本控制在8元")
        self.assertEqual(s.constraints["max_cost_cny"], 8.0)

    def test_yuan_symbol(self):
        s = parse_wish("做一块升压板，预算 ¥6.5")
        self.assertEqual(s.constraints["max_cost_cny"], 6.5)

    def test_decimal_and_rmb(self):
        s = parse_wish("做一块升压板，价格不超过 12.5 rmb")
        self.assertEqual(s.constraints["max_cost_cny"], 12.5)

    def test_voltage_is_not_money(self):
        """'5V' 不是 5 块钱——这是最容易写错的一条。"""
        s = parse_wish("12V输入，3.3V/500mA稳压输出")
        self.assertIsNone(s.constraints["max_cost_cny"])

    def test_absent_stays_none(self):
        s = parse_wish("请做一块锂电池供电的555呼吸灯板，要能Type-C充电，呼吸周期2秒")
        self.assertIsNone(s.constraints["max_cost_cny"])


class TestBoardSizeConstraint(unittest.TestCase):
    def test_x_separator(self):
        s = parse_wish("尺寸不超过30x25mm")
        self.assertEqual(s.constraints["board_size_mm"], [30.0, 25.0])

    def test_fullwidth_cross(self):
        s = parse_wish("做一个稳压板，板框40×30mm")
        self.assertEqual(s.constraints["board_size_mm"], [40.0, 30.0])

    def test_mm_star_mm(self):
        s = parse_wish("做一块升压板，尺寸 25mm*20mm")
        self.assertEqual(s.constraints["board_size_mm"], [25.0, 20.0])

    def test_normalized_long_edge_first(self):
        """存成 [长边, 短边]：布局能把板子转 90°，判据不该被书写顺序影响。"""
        s = parse_wish("尺寸不超过 20x35mm")
        self.assertEqual(s.constraints["board_size_mm"], [35.0, 20.0])

    def test_bare_pair_is_not_size(self):
        """没有尺寸类关键词的 '2x3' 不能当板框。"""
        s = parse_wish("做一块 2x3 的板子，12V输入")
        self.assertIsNone(s.constraints["board_size_mm"])

    def test_period_is_not_size(self):
        s = parse_wish("呼吸周期2秒的555呼吸灯板")
        self.assertIsNone(s.constraints["board_size_mm"])


class TestNoFalseUnknown(unittest.TestCase):
    """约束类说法被解析后，不该再算"未识别词"（否则置信度被无故拉低）。"""

    def test_constraint_words_not_unknown(self):
        s = parse_wish("做一块升压板 5V转12V，预算 ¥6.5，尺寸 25mm*20mm")
        self.assertEqual(s.unknown_terms, [])

    def test_size_separator_not_unknown(self):
        s = parse_wish("尺寸不超过30x25mm")
        self.assertNotIn("x25", s.unknown_terms)


if __name__ == "__main__":
    unittest.main()

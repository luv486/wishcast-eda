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

from wishcast.design import bom_total_cost, budget_plan, build_bom  # noqa: E402
from wishcast.parser import parse_wish  # noqa: E402
from wishcast.verify import run_checks  # noqa: E402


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


class TestBudgetDowngrade(unittest.TestCase):
    """P2-2 选型时校验预算：超预算按替身表降级、BOM 标出省了多少、仍超就报差额。"""

    WISH = ("请做一块锂电池供电的555呼吸灯板，要能Type-C充电，呼吸周期2秒，"
            "成本控制在{lim}元以内")

    def _spec(self, lim: str):
        return parse_wish(self.WISH.format(lim=lim))

    def test_within_budget_no_swap(self):
        spec = self._spec("10")
        bom = build_bom(spec)
        self.assertFalse(any(b.get("cost_swap") for b in bom))
        plan = budget_plan(bom, 10.0)
        self.assertTrue(plan["within"])
        self.assertEqual(plan["swaps"], [])
        self.assertEqual(plan["saved_cny"], 0.0)
        self.assertEqual(plan["before_cny"], plan["after_cny"])

    def test_over_budget_swaps_to_cheaper_part(self):
        """预算 2.35：原价 2.39 超限 → 把 10uF/0805 换 10uF/0402（C962143），刚好落回预算内。"""
        spec = self._spec("2.35")
        bom = build_bom(spec)
        swaps = [b for b in bom if b.get("cost_swap")]
        self.assertTrue(swaps, "超预算必须触发降级")
        for b in swaps:
            self.assertEqual(b["value"], "10uF")
            self.assertEqual(b["package"], "0402")
            self.assertEqual(b["unit_price"], 0.01)
            self.assertEqual(b["rated_v"], 10.0)
            self.assertEqual(b["lcsc"], "C962143")       # annotate 重查后编号与封装一致
            self.assertIn("预算降级", b["reason"])
        plan = budget_plan(bom, 2.35)
        self.assertTrue(plan["within"])
        self.assertEqual(plan["before_cny"], 2.39)
        self.assertEqual(plan["after_cny"], 2.35)
        self.assertEqual(plan["saved_cny"], 0.04)
        self.assertEqual([s["ref"] for s in plan["swaps"]], ["C1"])
        # 降级不能把耐压降到 1.5 倍降额以下
        report = run_checks(spec, bom)
        by_rule = {c["rule"]: c for c in report["checks"]}
        self.assertTrue(by_rule["R02_电容降额"]["passed"])
        self.assertTrue(by_rule["R10_成本估算"]["passed"])
        self.assertEqual(report["summary"]["verdict"], "PASS")
        self.assertTrue(report["budget"]["within"])

    def test_unreachable_budget_reports_shortfall(self):
        """预算 0.5 元：三颗 10uF 全降级也只省 0.06，把差额如实判成失败（不是静默 PASS）。"""
        spec = self._spec("0.5")
        bom = build_bom(spec)
        self.assertEqual({b["ref"] for b in bom if b.get("cost_swap")}, {"C1", "C3", "C4"})
        plan = budget_plan(bom, 0.5)
        self.assertFalse(plan["within"])
        self.assertEqual(plan["saved_cny"], 0.06)
        self.assertEqual(plan["after_cny"], 2.33)
        self.assertEqual(plan["shortfall_cny"], 1.83)
        report = run_checks(spec, bom)
        r10 = [c for c in report["checks"] if c["rule"] == "R10_成本估算"][0]
        self.assertFalse(r10["passed"])
        self.assertEqual(r10["level"], "error")
        self.assertIn("仍超 ¥1.83", r10["detail"])
        self.assertEqual(report["summary"]["verdict"], "FAIL")

    def test_no_alternate_no_fake_swap(self):
        """降压板（预算 1.8 < BOM 1.94）没有已验证的便宜替身 → 不乱换件，如实报差 0.14。"""
        spec = parse_wish("12V转5V，输出电流1A的降压模块，成本控制在1.8元以内")
        bom = build_bom(spec)
        self.assertFalse(any(b.get("cost_swap") for b in bom))
        plan = budget_plan(bom, 1.8)
        self.assertFalse(plan["within"])
        self.assertEqual(plan["swaps"], [])
        self.assertEqual(plan["shortfall_cny"], round(bom_total_cost(bom) - 1.8, 2))

    def test_no_budget_is_none_not_zero(self):
        spec = parse_wish("请做一块锂电池供电的555呼吸灯板，要能Type-C充电，呼吸周期2秒")
        bom = build_bom(spec)
        self.assertIsNone(budget_plan(bom, None))
        self.assertIsNone(run_checks(spec, bom)["budget"])
        self.assertFalse(any(b.get("cost_swap") for b in bom))


if __name__ == "__main__":
    unittest.main()

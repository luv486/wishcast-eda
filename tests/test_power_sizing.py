# -*- coding: utf-8 -*-
"""电源选型与设定点校验单测：python -m unittest tests.test_power_sizing

钉四件事（2026-12-29 仿真核对引出的板级问题）：
1. 反馈分压不再「固定 R1=100k、R2 吸 E24」——3.3V/MP1584 必须选到 75k/24k=3.300V，
   而不是 100k/33k=3.224V（-2.3%）。
2. MP1584 的 BOM 必须有 R_FREQ（FREQ 到地 100k≈900kHz），且 R_FB2 ≤ 40k（手册要求）。
3. verify.R11 能算出实际设定点并拦住被改偏的分压；R13 能拦住缺 R_FREQ。
4. 升压（MT3608, Vref 0.6V）同样按 E24 配对选值。
"""
from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.design import build_bom, divider_pair  # noqa: E402
from wishcast.parser import parse_wish  # noqa: E402
from wishcast.verify import run_checks  # noqa: E402


def _by_ref(bom, ref):
    return next((b for b in bom if b.get("ref") == ref), None)


def _rule(report, name):
    return next((c for c in report["checks"] if c["rule"] == name), None)


class DividerPairTest(unittest.TestCase):
    def test_3v3_mp1584_exact(self):
        r1, r2, vo = divider_pair(3.3, 0.8)
        self.assertEqual((r1, r2), (75000.0, 24000.0))
        self.assertAlmostEqual(vo, 3.3, places=9)

    def test_5v_mp1584_best_e24(self):
        r1, r2, vo = divider_pair(5.0, 0.8)
        self.assertLessEqual(abs(vo - 5.0) / 5.0, 0.005)

    def test_r2_never_above_40k(self):
        for vout in (1.8, 3.3, 5.0, 9.0, 12.0):
            _, r2, _ = divider_pair(vout, 0.8)
            self.assertLessEqual(r2, 40_000.0, f"{vout}V 选了 R2={r2}")
            self.assertGreaterEqual(r2, 1_000.0)

    def test_boost_3v3_better_than_old(self):
        # 旧法：R1=100k、R2=22k -> 3.327V（+0.83%）；新法找误差最小的对
        r1, r2, vo = divider_pair(3.3, 0.6)
        self.assertLessEqual(abs(vo - 3.3) / 3.3, 0.0083)
        self.assertGreaterEqual(r2, 1_000.0)
        self.assertLessEqual(r2, 40_000.0)


class BuckBomTest(unittest.TestCase):
    def setUp(self):
        self.spec = parse_wish("12V输入，3.3V/500mA稳压输出")
        self.bom = build_bom(self.spec)
        self.report = run_checks(self.spec, self.bom)

    def test_buck_has_r_freq(self):
        rf = _by_ref(self.bom, "R_FREQ")
        self.assertIsNotNone(rf, "MP1584 板缺 R_FREQ（FREQ 悬空）")
        self.assertEqual(rf["value"], "100k")

    def test_buck_fb_values(self):
        self.assertEqual(_by_ref(self.bom, "R_FB1")["value"], "75k")
        self.assertEqual(_by_ref(self.bom, "R_FB2")["value"], "24k")

    def test_checks_pass(self):
        self.assertEqual(self.report["summary"]["verdict"], "PASS")
        r11 = _rule(self.report, "R11_输出设定点")
        r13 = _rule(self.report, "R13_开关频率设定")
        self.assertTrue(r11 and r11["passed"] and r11["evidence"]["vset"] == 3.3)
        self.assertTrue(r13 and r13["passed"])
        self.assertAlmostEqual(r13["evidence"]["fsw_khz"], 911.0, delta=5.0)

    def test_setpoint_drift_is_caught(self):
        bom = copy.deepcopy(self.bom)
        _by_ref(bom, "R_FB1")["value"] = "100k"
        _by_ref(bom, "R_FB2")["value"] = "33k"
        rep = run_checks(self.spec, bom)
        r11 = _rule(rep, "R11_输出设定点")
        self.assertFalse(r11["passed"])
        self.assertIn("3.224", r11["detail"])
        self.assertEqual(rep["summary"]["verdict"], "FAIL")

    def test_missing_r_freq_is_caught(self):
        bom = [b for b in copy.deepcopy(self.bom) if b["ref"] != "R_FREQ"]
        rep = run_checks(self.spec, bom)
        r13 = _rule(rep, "R13_开关频率设定")
        self.assertFalse(r13["passed"])
        self.assertIn("FREQ", r13["detail"])
        self.assertEqual(rep["summary"]["verdict"], "FAIL")

    def test_r2_over_40k_is_caught(self):
        bom = copy.deepcopy(self.bom)
        _by_ref(bom, "R_FB2")["value"] = "47k"
        rep = run_checks(self.spec, bom)
        r12 = _rule(rep, "R12_反馈下电阻上限")
        self.assertFalse(r12["passed"])


class BoostBomTest(unittest.TestCase):
    def test_boost_setpoint_check(self):
        spec = parse_wish("5V转12V，输出电流1A的升压模块")
        bom = build_bom(spec)
        rep = run_checks(spec, bom)
        r11 = _rule(rep, "R11_输出设定点")
        self.assertIsNotNone(r11)
        self.assertTrue(r11["passed"], r11["detail"])
        self.assertLess(r11["evidence"]["err_pct"], 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

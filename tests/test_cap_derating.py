"""电容耐压选型跟随轨压（2026-12-18 修）：24V 输入不再"preflight ready、校验 FAIL"。

原始问题：
  `24V输入，5V/1A降压输出` → preflight 说 ready → build_bom 把 C_IN 写死成 10uF/25V
  → R02 电容降额（≥1.5×轨压，24V 要 36V）判 FAIL → 数据层 PASS 不了。
根因不是检查太严，是选型没去问"表里真有的耐压档"：
  - 1206 的 10uF 只有 25V（C3839999）与 35V（C2835506）两档；
  - 50V 只有 100uF 贴片电解（C51139772）。
现在按 rail*1.5 分档选，三档都来自 CAP_LCSC / CAP_LCSC_HV 已核验表。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast import api  # noqa: E402
from wishcast.design import build_bom  # noqa: E402
from wishcast.parser import parse_wish  # noqa: E402
from wishcast.verify import run_checks  # noqa: E402


def _ref(bom, ref):
    return next(b for b in bom if b["ref"] == ref)


class TestCapDerating(unittest.TestCase):
    def test_24v_input_passes_derating_with_verified_50v_part(self):
        s = parse_wish("24V输入，5V/1A降压输出")
        bom = build_bom(s)
        cin = _ref(bom, "C_IN")
        self.assertEqual(cin["value"], "100uF")
        self.assertEqual(cin["rated_v"], 50.0)
        self.assertGreaterEqual(cin["rated_v"], 1.5 * 24.0)
        self.assertEqual(cin["lcsc"], "C51139772")
        self.assertEqual(cin.get("lcsc_via"), "table")
        res = run_checks(s, bom)
        r02 = next(c for c in res["checks"] if c["rule"] == "R02_电容降额")
        self.assertTrue(r02["passed"], r02["detail"])

    def test_20v_input_uses_35v_high_voltage_part(self):
        s = parse_wish("20V输入，5V/1A降压输出")
        cin = _ref(build_bom(s), "C_IN")
        self.assertEqual((cin["value"], cin["rated_v"]), ("10uF", 35.0))
        self.assertEqual(cin["lcsc"], "C2835506")
        r02 = next(c for c in run_checks(s, build_bom(s))["checks"]
                   if c["rule"] == "R02_电容降额")
        self.assertTrue(r02["passed"], r02["detail"])

    def test_12v_input_unchanged_25v_part(self):
        """DS1 走的是 25V 档，不能被顺手改掉（v47 真机 58/58 就是这块）。"""
        s = parse_wish("12V输入，3.3V/500mA稳压输出，带OLED显示和I2C温湿度传感器")
        cin = _ref(build_bom(s), "C_IN")
        self.assertEqual((cin["value"], cin["rated_v"], cin["lcsc"]),
                         ("10uF", 25.0, "C3839999"))

    def test_boost_cout_rating_tracks_output_rail(self):
        s = parse_wish("5V输入转12V输出，输出电流1A的升压模块")
        cout = _ref(build_bom(s), "C_OUT")
        self.assertEqual((cout["value"], cout["rated_v"], cout["lcsc"]),
                         ("22uF", 25.0, "C2835562"))

    def test_preflight_ready_and_plan_checks_agree_for_24v(self):
        """preflight 说 ready 的，数据层 checks 至少不能再判 FAIL（这次修的矛盾点）。"""
        w = "24V输入，5V/1A降压输出"
        self.assertEqual(api.preflight(w)["verdict"], "ready")
        r = api.plan(w)
        self.assertEqual(r["checks"]["summary"]["verdict"], "PASS")
        self.assertEqual(r["checks"]["summary"]["errors"], 0)

    def test_boost_24v_output_still_blocked_by_derating(self):
        """库内 22uF 最高 35V，24V 输出（需 36V）仍过不了 —— 应被 R02 明确拦住，不静默。"""
        s = parse_wish("5V输入转24V输出，输出电流500mA的升压模块")
        bom = build_bom(s)
        r02 = next(c for c in run_checks(s, bom)["checks"]
                   if c["rule"] == "R02_电容降额")
        self.assertFalse(r02["passed"], "24V 输出不该通过 1.5 倍降额")
        self.assertIn("C_OUT", r02["detail"])

    def test_every_cap_rating_comes_from_a_known_part(self):
        """所有电源板型的电容都要在已核验表里找得到编号，且 rated_v 与件一致。"""
        for w in ("12V输入，3.3V/500mA稳压输出",
                  "24V输入，5V/1A降压输出",
                  "5V输入转12V输出，输出电流1A的升压模块"):
            with self.subTest(wish=w):
                for b in build_bom(parse_wish(w)):
                    if b.get("kind") == "capacitor":
                        self.assertTrue(b.get("lcsc"), f"{w} {b['ref']} 无编号")
                        self.assertNotIn("警告", b.get("lcsc_note", ""),
                                         f"{w} {b['ref']} 耐压没有被表满足")


if __name__ == "__main__":
    unittest.main(verbosity=2)

# -*- coding: utf-8 -*-
"""MP1584 行为级仿真核对单测：python -m unittest tests.test_spice_check

用可注入的 runner 测判定逻辑（不依赖本机 ngspice）；另有一组真机用例在
ngspice 可用时运行（不可用则跳过），见 TestWithRealNgspice。
"""
from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast import spice_check  # noqa: E402
from wishcast.delivery import judge  # noqa: E402
from wishcast.design import build_bom  # noqa: E402
from wishcast.parser import parse_wish  # noqa: E402
from wishcast.spice_check import find_ngspice, parse_eng, simulate_mp1584  # noqa: E402


def _buck_bom():
    spec = parse_wish("12V输入，3.3V/500mA稳压输出")
    return spec, build_bom(spec)


def _fake_out(**kw):
    vals = {"vout_avg": 3.3000, "vout_min": 3.298, "vout_max": 3.302, "vr_pp": 0.0025,
            "il_avg": 0.500, "il_max": 0.641, "il_min": 0.358, "vcomp_avg": 0.970,
            "fb_avg": 0.800, "iin_avg": -0.239}
    vals.update(kw)
    return "\n".join(f"{k:12s} = {v:.6e} from= 2.2e-03 to= 3.0e-03"
                     for k, v in vals.items())


def _runner(out, rc=0):
    calls = []

    def run(cmd, cwd, timeout):
        calls.append(cmd)
        return SimpleNamespace(stdout=out, stderr="", returncode=rc)

    run.calls = calls
    return run


class ParseEngTest(unittest.TestCase):
    def test_units(self):
        self.assertAlmostEqual(parse_eng("10uH"), 10e-6)
        self.assertAlmostEqual(parse_eng("22uF"), 22e-6)
        self.assertAlmostEqual(parse_eng("100nF"), 100e-9)
        self.assertAlmostEqual(parse_eng("75k"), 75000.0)
        self.assertAlmostEqual(parse_eng("24k"), 24000.0)
        self.assertAlmostEqual(parse_eng("5m"), 0.005)
        self.assertAlmostEqual(parse_eng("1M"), 1e6)
        self.assertAlmostEqual(parse_eng("10"), 10.0)

    def test_rejects_garbage(self):
        for bad in ("", None, "abc", "4.7k/1%", "10uF 25V"):
            self.assertIsNone(parse_eng(bad), bad)


class SimulateLogicTest(unittest.TestCase):
    def setUp(self):
        self.spec, self.bom = _buck_bom()
        self.args = (self.spec.power.input_voltage_v,
                     self.spec.power.output_voltage_v,
                     self.spec.power.output_current_a)

    def test_non_mp1584_is_skipped(self):
        spec = parse_wish("5V转12V，输出电流1A的升压模块")
        r = simulate_mp1584(build_bom(spec), 5.0, 12.0, 1.0, runner=_runner(""))
        self.assertTrue(r["skipped"])
        self.assertIsNone(r["ok"])

    def test_missing_r_freq_is_unknown(self):
        bom = [b for b in copy.deepcopy(self.bom) if b["ref"] != "R_FREQ"]
        r = simulate_mp1584(bom, *self.args, runner=_runner(""))
        self.assertIsNone(r["ok"])
        self.assertIn("R_FREQ", r["unknown"])

    def test_pass_measures(self):
        r = simulate_mp1584(self.bom, *self.args, runner=_runner(_fake_out()),
                            out_dir=ROOT / "out" / "spice_check_ut")
        self.assertIs(r["ok"], True, r)
        self.assertEqual(r["issues"], [])
        self.assertAlmostEqual(r["measured"]["vout_avg_v"], 3.3)
        self.assertAlmostEqual(r["measured"]["ripple_mvpp"], 2.5, places=3)
        self.assertAlmostEqual(r["inputs"]["fsw_khz"], 910.6, delta=1.0)
        # 网表确实带上了新分压 75k/24k 与 R_FREQ=100k，而不是旧的 100k/33k
        cir = Path(r["netlist"]).read_text(encoding="utf-8")
        self.assertIn("Rfb1 vout fb 75000", cir)
        self.assertIn("Rfb2 fb 0 24000", cir)

    def test_output_off_target_fails(self):
        r = simulate_mp1584(self.bom, *self.args,
                            runner=_runner(_fake_out(vout_avg=3.10)))
        self.assertIs(r["ok"], False)
        self.assertTrue(any("偏离目标" in x for x in r["issues"]))

    def test_over_current_limit_fails(self):
        r = simulate_mp1584(self.bom, *self.args,
                            runner=_runner(_fake_out(il_max=4.9)))
        self.assertIs(r["ok"], False)
        self.assertTrue(any("限流" in x for x in r["issues"]))

    def test_excessive_ripple_fails(self):
        r = simulate_mp1584(self.bom, *self.args,
                            runner=_runner(_fake_out(vr_pp=0.25)))
        self.assertIs(r["ok"], False)
        self.assertTrue(any("纹波" in x for x in r["issues"]))

    def test_no_measurements_is_unknown(self):
        r = simulate_mp1584(self.bom, *self.args, runner=_runner("Error: no convergence"))
        self.assertIsNone(r["ok"])
        self.assertIn("没有给出测量结果", r["unknown"])

    def test_runner_exception_is_unknown(self):
        def boom(cmd, cwd, timeout):
            raise RuntimeError("boom")
        r = simulate_mp1584(self.bom, *self.args, runner=boom)
        self.assertIsNone(r["ok"])
        self.assertIn("boom", r["unknown"])

    def test_missing_ngspice_is_unknown(self):
        old = spice_check.find_ngspice
        try:
            spice_check.find_ngspice = lambda: None
            r = simulate_mp1584(self.bom, *self.args)
        finally:
            spice_check.find_ngspice = old
        self.assertIsNone(r["ok"])
        self.assertIn("ngspice", r["unknown"])


class DeliveryIntegrationTest(unittest.TestCase):
    def _art(self, spice):
        return {"simulated": False,
                "pcb": {"verdict": "PASS"},
                "pin_check": {"unruled": {"classified": {
                    "allow": 5, "forbid": 0, "decide": 0, "unknown": 0,
                    "injectMissed": [], "injectFailed": []}}},
                "unwired_refs": [], "spice": spice}

    def _rep(self):
        return {"checks": [{"rule": "R_ok", "level": "info", "passed": True, "detail": ""}],
                "summary": {"passed": 1, "total": 1, "errors": 0, "warnings": 0,
                            "verdict": "PASS"}}

    def test_spice_fail_blocks_ready(self):
        dv = judge(self._rep(), self._art({"ok": False, "issues": ["输出偏离"]}))
        self.assertEqual(dv["state"], "DEFECT")
        self.assertTrue(any(b["kind"] == "spice_failed" for b in dv["blocking"]))

    def test_spice_unknown_is_pending_not_blocking(self):
        dv = judge(self._rep(), self._art({"ok": None, "unknown": "找不到 ngspice"}))
        self.assertEqual(dv["state"], "READY")
        self.assertTrue(any(p["kind"] == "spice_unknown" for p in dv["pending"]))

    def test_spice_ok_is_ready(self):
        dv = judge(self._rep(), self._art({"ok": True, "issues": []}))
        self.assertEqual(dv["state"], "READY")

    def test_no_spice_key_no_effect(self):
        dv = judge(self._rep(), {"pcb": {"verdict": "PASS"},
                                 "pin_check": {"unruled": {"classified": {
                                     "allow": 1, "forbid": 0, "decide": 0, "unknown": 0,
                                     "injectMissed": [], "injectFailed": []}}},
                                 "unwired_refs": []})
        self.assertEqual(dv["state"], "READY")


@unittest.skipUnless(find_ngspice(), "本机没有 ngspice")
class TestWithRealNgspice(unittest.TestCase):
    def test_real_simulation_matches(self):
        spec, bom = _buck_bom()
        r = simulate_mp1584(bom, spec.power.input_voltage_v,
                            spec.power.output_voltage_v, spec.power.output_current_a,
                            out_dir=ROOT / "out" / "spice_check_ut")
        self.assertIs(r["ok"], True, r)
        m = r["measured"]
        self.assertAlmostEqual(m["vout_avg_v"], 3.3, delta=0.02)
        self.assertLess(m["ripple_mvpp"], 10.0)
        self.assertGreater(m["il_peak_a"], 0.55)
        self.assertLess(m["il_peak_a"], 4.7)


if __name__ == "__main__":
    unittest.main(verbosity=2)

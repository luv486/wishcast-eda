"""尺寸守门单测：目标外形选得对不对，守不住时不许假装守住了。

背景（2026-12-13 探针 9/12 + 真机 v21/v22）：
`startAutoLayout()` 的随机在引擎内部（三次布局起点逐位相同仍三出三个尺寸），
封装层 arity=0 没有 seed 可传。试过"先画定尺寸框再布局"——真机证伪：
v21 定框后放不下、放宽到 36.15×35.23、布线 15 条压槽、13.4 分钟 FAILED；
v22 同代码不设框 2 分钟 PASS。所以改成"只挑样本"：布局照旧自由，量外形，
不合格就重抽，抽到合格的那一次才布线。

这组测试钉六件事：
1. **有尺寸上限就不守门**：上限是"不得超过"，不是"必须等于"，硬守标称值没意义
2. **没上限用基线中位外形**：`sizeMedianMm`，容差与次数带上
3. **读不到就不守门**：返回 None，退回自由布局 —— 绝不臆造目标
4. **锚点回落有兜底**：只有 nominal 用 nominal；中位离真实值超过一个容差 → 回落 nominal
5. **真对象也要走通**：`parse_wish()` 出来的 Spec（power 是 dataclass）必须查得到同一组。
   这是防"单测喂 dict、真机喂 dataclass"那类错误，同类错误已经犯过两次。
6. **v33 那个口子必须真的堵上**：33.13×34.26 在 nominal 目标下是 +3.01%（放行），
   在 median 目标下是 +4.17%（拦下）。这条是这次改动的唯一理由，不能用数值模糊掉。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import (_SIZE_GATE_MAX_TRIES, _SIZE_GATE_TOL_PCT,  # noqa: E402
                               _size_key, _size_target)
from wishcast.parser import parse_wish  # noqa: E402

_KEY = "buck|buck,bus_i2c,display_oled,mcu,sensor_temp_humidity|12->3.3@0.5A"
_BASE = {
    "groups": {
        _KEY: {"n": 8, "areaMedianMm2": 1104.3, "sizeMedianMm": [33.13, 32.89],
               "sizeNominalMm": [33.13, 33.26], "nominalRun": "ds1_v16"}
    }
}
_SPEC = {
    "board_type": "buck",
    "functions": ["buck", "bus_i2c", "display_oled", "mcu", "sensor_temp_humidity"],
    "power": {"input_voltage_v": 12, "output_voltage_v": 3.3, "output_current_a": 0.5},
}


class TestSizeTarget(unittest.TestCase):
    def test_target_from_median(self):
        t = _size_target(_SPEC, baseline=_BASE)
        self.assertEqual(t["mm"], [33.13, 32.89])
        self.assertEqual(t["basis"], "median")
        self.assertEqual(t["source"], "baseline")
        self.assertEqual(t["run"], "ds1_v16")
        self.assertEqual(t["tolPct"], _SIZE_GATE_TOL_PCT)
        self.assertEqual(t["maxTries"], _SIZE_GATE_MAX_TRIES)

    def test_v33_hole_closed_by_median_anchor(self):
        """v33 实测 33.13×34.26：nominal 锚点放行（+3.01%），median 锚点拦下（+4.17%）。

        这是本次把锚点从 nominal 换成 median 的唯一理由，必须逐位算出来，
        不能只说"改了锚点"。若哪天容差或锚点再动，这条会第一个响。
        另外顺带钉住"容差收到 3% 是个坑"：33.26×1.03 恰好 = 34.26，会骑线翻转。
        """
        w, h = 33.13, 34.26
        med = _size_target(_SPEC, baseline=_BASE)["mm"]
        nom = _BASE["groups"][_KEY]["sizeNominalMm"]
        dev_med = abs(h - med[1]) / med[1] * 100.0
        dev_nom = abs(h - nom[1]) / nom[1] * 100.0
        self.assertGreater(dev_med, _SIZE_GATE_TOL_PCT)      # 4.17% > 4% → 拦
        self.assertLess(dev_nom, _SIZE_GATE_TOL_PCT)         # 3.01% < 4% → 原先放行
        # 骑线事实：收到 3% 时 nominal 上界正好落在实测值上（差 < 0.01mm）
        self.assertAlmostEqual(nom[1] * 1.03, h, delta=0.005)

    def test_only_nominal_uses_nominal(self):
        """基线只有 sizeNominalMm（老版本/单跑组）：用真实值，basis 标 nominal。"""
        old = {"groups": {_KEY: {"n": 1, "sizeNominalMm": [33.13, 33.26],
                                "nominalRun": "ds1_v16"}}}
        t = _size_target(_SPEC, baseline=old)
        self.assertEqual(t["mm"], [33.13, 33.26])
        self.assertEqual(t["basis"], "nominal")

    def test_median_far_from_nominal_falls_back(self):
        """中位与真实出现过的值差超过一个容差 → 样本太散，回落真实值。

        组合值"从未出现过"的顾虑就靠这条兜：不是不用中位，而是中位离群时不用。
        """
        scattered = {"groups": {_KEY: {"n": 8, "sizeMedianMm": [33.13, 35.5],
                                      "sizeNominalMm": [33.13, 33.26],
                                      "nominalRun": "ds1_v16"}}}
        t = _size_target(_SPEC, baseline=scattered)
        self.assertEqual(t["mm"], [33.13, 33.26])
        self.assertEqual(t["basis"], "nominal-fallback")

    def test_no_gate_when_constraint_present(self):
        """需求写了"不超过 30×25"时守门无意义：上限是不得超过，不是必须等于。"""
        self.assertIsNone(_size_target(_SPEC, baseline=_BASE, max_size_mm=[30, 25]))
        self.assertIsNone(_size_target(_SPEC, baseline=_BASE, max_size_mm=[30, 25, 99]))

    def test_none_when_nothing_known(self):
        self.assertIsNone(_size_target(None, baseline=_BASE))
        self.assertIsNone(_size_target(_SPEC, baseline={"groups": {}}))

    def test_other_group_has_no_target(self):
        other = dict(_SPEC)
        other["power"] = {"input_voltage_v": 5, "output_voltage_v": 1.2, "output_current_a": 2}
        self.assertIsNone(_size_target(other, baseline=_BASE))

    def test_old_baseline_with_only_median(self):
        """只有 sizeMedianMm 的老基线仍要能用，不能因为没 nominal 就整体失效。"""
        old = {"groups": {_KEY: {"n": 8, "sizeMedianMm": [33.13, 32.89]}}}
        t = _size_target(_SPEC, baseline=old)
        self.assertEqual(t["mm"], [33.13, 32.89])
        self.assertEqual(t["basis"], "median")
        self.assertIsNone(t["run"])

    def test_swap_policy_fields(self):
        """转置阈值必须随目标一起下发，且目标"有多方"要如实算出来。

        2026-12-13 v29/v32 的教训：转置在近方形目标上只剩副作用 ——
        它把长边允许范围翻倍，让 34.51/34.54×32.63（长边 +4.17%/+4.26%）被判"命中"。
        所以目标越方，越要禁转置。
        """
        t = _size_target(_SPEC, baseline=_BASE)
        self.assertEqual(t["swapMinAspectPct"], 2.0)
        # 33.13 vs 32.89 → 0.24/33.13 = 0.72%
        self.assertAlmostEqual(t["targetAspectPct"], 0.72, places=2)
        # 0.72% < 2% → 该禁（判定在 JS 侧，Python 只负责把数算对）
        self.assertLess(t["targetAspectPct"], t["swapMinAspectPct"])

    def test_rectangular_target_allows_swap(self):
        """真长方形目标必须**不**触发禁转置，否则命中率白掉。"""
        rect = {"groups": {_KEY: {"n": 8, "sizeNominalMm": [33, 36], "nominalRun": "x"}}}
        t = _size_target(_SPEC, baseline=rect)
        self.assertAlmostEqual(t["targetAspectPct"], 8.33, places=2)
        self.assertGreaterEqual(t["targetAspectPct"], t["swapMinAspectPct"])

    def test_spec_object_from_parser(self):
        spec = parse_wish("12V输入，3.3V/500mA稳压输出，带OLED显示和I2C温湿度传感器")
        self.assertEqual(_size_key(spec), _KEY)
        self.assertEqual(_size_target(spec, baseline=_BASE)["mm"], [33.13, 32.89])

    def test_real_baseline_file_if_present(self):
        p = ROOT / "wishcast" / "baselines" / "size_baseline.json"
        if not p.exists():
            self.skipTest("基线文件不在")
        real = json.loads(p.read_text(encoding="utf-8"))
        spec = parse_wish("12V输入，3.3V/500mA稳压输出，带OLED显示和I2C温湿度传感器")
        grp = (real.get("groups") or {}).get(_size_key(spec))
        if not grp:
            self.skipTest("真实基线里没有这组需求")
        # 真实基线里中位与真实出现值的差距必须在一个容差内，否则测试要响 ——
        # 说明这条需求的分组散到"中位不代表聚集区"，那是基线样本该补，不是锚点该换。
        med, nom = grp["sizeMedianMm"], grp["sizeNominalMm"]
        for a, b in zip(med, nom):
            self.assertLess(abs(a - b) / b * 100.0, _SIZE_GATE_TOL_PCT,
                            f"中位 {med} 与真实值 {nom} 差得超过容差，锚点已回落")
        self.assertEqual(_size_target(spec, baseline=real)["mm"],
                         [float(med[0]), float(med[1])])


if __name__ == "__main__":
    unittest.main(verbosity=2)

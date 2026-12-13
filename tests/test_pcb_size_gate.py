"""尺寸守门单测：目标外形选得对不对，守不住时不许假装守住了。

背景（2026-12-13 探针 9/12 + 真机 v21/v22）：
`startAutoLayout()` 的随机在引擎内部（三次布局起点逐位相同仍三出三个尺寸），
封装层 arity=0 没有 seed 可传。试过"先画定尺寸框再布局"——真机证伪：
v21 定框后放不下、放宽到 36.15×35.23、布线 15 条压槽、13.4 分钟 FAILED；
v22 同代码不设框 2 分钟 PASS。所以改成"只挑样本"：布局照旧自由，量外形，
不合格就重抽，抽到合格的那一次才布线。

这组测试钉五件事：
1. **有尺寸上限就不守门**：上限是"不得超过"，不是"必须等于"，硬守标称值没意义
2. **没上限用基线标称外形**：`sizeNominalMm`（真实出现过的那一块），容差与次数带上
3. **读不到就不守门**：返回 None，退回自由布局 —— 绝不臆造目标
4. **旧基线兼容**：只有 sizeMedianMm 的老文件仍能用（向后兼容，不因字段缺失就失效）
5. **真对象也要走通**：`parse_wish()` 出来的 Spec（power 是 dataclass）必须查得到同一组。
   这是防"单测喂 dict、真机喂 dataclass"那类错误，同类错误已经犯过两次。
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
    def test_nominal_from_baseline(self):
        t = _size_target(_SPEC, baseline=_BASE)
        self.assertEqual(t["mm"], [33.13, 33.26])
        self.assertEqual(t["source"], "baseline")
        self.assertEqual(t["run"], "ds1_v16")
        self.assertEqual(t["tolPct"], _SIZE_GATE_TOL_PCT)
        self.assertEqual(t["maxTries"], _SIZE_GATE_MAX_TRIES)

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

    def test_old_baseline_falls_back_to_median(self):
        """老基线只有 sizeMedianMm —— 仍要能用，不能因为没新字段就整体失效。"""
        old = {"groups": {_KEY: {"n": 8, "sizeMedianMm": [33.13, 32.89]}}}
        t = _size_target(_SPEC, baseline=old)
        self.assertEqual(t["mm"], [33.13, 32.89])
        self.assertEqual(t["basis"], "median")
        self.assertIsNone(t["run"])

    def test_swap_policy_fields(self):
        """转置阈值必须随目标一起下发，且目标"有多方"要如实算出来。

        2026-12-13 v29/v32 的教训：目标 33.13×33.26 只差 0.39%，转置在几何上等于
        原地转圈，规则只剩副作用 —— 它把长边允许范围翻倍，让 34.51/34.54×32.63
        （长边 +4.17%/+4.26%）被判"命中"。所以目标越方，越要禁转置。
        """
        t = _size_target(_SPEC, baseline=_BASE)
        self.assertEqual(t["swapMinAspectPct"], 2.0)
        # 33.13 vs 33.26 → 0.13/33.26 = 0.39%
        self.assertAlmostEqual(t["targetAspectPct"], 0.39, places=2)
        # 0.39% < 2% → 该禁（判定在 JS 侧，Python 只负责把数算对）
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
        self.assertEqual(_size_target(spec, baseline=_BASE)["mm"], [33.13, 33.26])

    def test_real_baseline_file_if_present(self):
        p = ROOT / "wishcast" / "baselines" / "size_baseline.json"
        if not p.exists():
            self.skipTest("基线文件不在")
        real = json.loads(p.read_text(encoding="utf-8"))
        spec = parse_wish("12V输入，3.3V/500mA稳压输出，带OLED显示和I2C温湿度传感器")
        grp = (real.get("groups") or {}).get(_size_key(spec))
        if not grp:
            self.skipTest("真实基线里没有这组需求")
        # 标称外形必须是**真实存在过的那一块**，不是 W 中位 × H 中位的拼装值：
        # 拼出来的组合值历史上从未出现，拿它守门会永远判不合格。
        nom = grp["sizeNominalMm"]
        self.assertIn(grp["nominalRun"], grp["report"])
        self.assertEqual(_size_target(spec, baseline=real)["mm"],
                         [float(nom[0]), float(nom[1])])


if __name__ == "__main__":
    unittest.main(verbosity=2)

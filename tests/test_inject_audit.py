"""注入未命中审计单测：别把"我们的账没记上"报成"这颗芯片没这回事"。

背景（2026-12-13 v39）：同一句话、同一份代码，v38 与 v40 都是 `57/57`，
v39 只有 `53/53`。丢掉的 4 条是 R_PU1/R_PU2 的 I2C 上拉 —— 注入那一刻
这两颗 0402 还不在网表里（件已建好，网表还没带上）。

板子照样 `PASS`、网络覆盖照样 `11/11`（那个指标数的是"网络里有没有断"，
少两个上拉端点不等于断）。而审计把这 4 个脚报成
「… 未收录·名单待补 RES 4.7k」——**诊断方向整个反了**：
缺的不是名单，是注入。照着那句话去补名单，补一百次也不会补上一根线。

这组测试钉七件事：
1. **注入失败优先于名单**：规则写了要接、却没写进网表 → 一定缺陷，
   与"这颗芯片的这个脚能不能悬空"无关
2. **只有三种原因是真失败**：无位号映射 / 网表里没这个器件 / 引脚名不存在。
   `pin_taken`（同一引脚被两条规则命中）不算 —— 那条线是接上了的
3. **器件级失败覆盖全件**：整颗件不在网表里时，它**所有**空脚都是缺陷，
   包括规则里没写到的那些
4. **位号两套键都试**：生成链路 unruled.ref 是 EDA 重排位号、bomRef 才是原来的；
   只试一个会在位号被重排时静默漏判
5. **匹配忽略符号**：`~RESET` / `RESET` / `Reset` 是同一个脚；`EP|PAD` 是"或"
6. **一条脚都没匹配上也要说话**：网表里连这个脚都不存在，比"空网"更严重，
   不许掉进"全部已知允许"
7. **没传 missed 时行为不变**（回归）：同一份 unruled 仍按名单走原判定
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import (_apply_float_policy, _classify_unruled_pins,  # noqa: E402
                               _inject_fail_of, _inject_failed_index)

_BOM = [
    {"ref": "U3", "part": "STM32F103C8T6"},
    {"ref": "R_PU1", "part": "RES 4.7k"},
    {"ref": "R_PU2", "part": "RES 4.7k"},
]

# v39 的形态：规则 4 条全 device_missing，这 4 个脚随后进了"规则外空网"。
_MISSED_PU = [
    {"ref": "R_PU1", "pin": "1", "net": "SDA", "reason": "device_missing",
     "text": "R_PU1->R7（网表中无此器件）"},
    {"ref": "R_PU1", "pin": "2", "net": "VCC3", "reason": "device_missing",
     "text": "R_PU1->R7（网表中无此器件）"},
    {"ref": "R_PU2", "pin": "1", "net": "SCL", "reason": "device_missing",
     "text": "R_PU2->R8（网表中无此器件）"},
    {"ref": "R_PU2", "pin": "2", "net": "VCC3", "reason": "device_missing",
     "text": "R_PU2->R8（网表中无此器件）"},
]


def _unruled(empty, all_pins=96, ruled=53):
    return {"allPins": all_pins, "ruled": ruled, "unruled": len(empty),
            "emptyCount": len(empty), "wiredCount": 0, "empty": empty}


_EMPTY_PU = [
    {"ref": "R7", "bomRef": "R_PU1", "pin": "1", "name": "1", "net": ""},
    {"ref": "R7", "bomRef": "R_PU1", "pin": "2", "name": "2", "net": ""},
    {"ref": "R8", "bomRef": "R_PU2", "pin": "1", "name": "1", "net": ""},
    {"ref": "R8", "bomRef": "R_PU2", "pin": "2", "name": "2", "net": ""},
]


class TestInjectIndex(unittest.TestCase):
    def test_keeps_only_real_failures(self):
        idx = _inject_failed_index([
            {"ref": "A", "pin": "1", "reason": "device_missing"},
            {"ref": "B", "pin": "2", "reason": "pin_missing"},
            {"ref": "C", "pin": "3", "reason": "no_designator"},
            {"ref": "D", "pin": "4", "reason": "pin_taken"},
        ])
        self.assertEqual(sorted(idx["byRef"]), ["A", "C"])
        self.assertEqual(len(idx["byPin"]), 1)
        self.assertEqual(idx["byPin"][0]["ref"], "B")

    def test_pin_taken_is_not_a_defect(self):
        """同一引脚被两条规则命中：线接上了，只是规则表写重了。

        判成缺陷会让人去补一个不存在的洞，所以这条必须在索引之外。
        """
        idx = _inject_failed_index([{"ref": "U3", "pin": "VDD_1", "reason": "pin_taken"}])
        self.assertEqual(idx["byRef"], {})
        self.assertEqual(idx["byPin"], [])

    def test_old_string_format_is_ignored(self):
        """老产物里 net_rules_missed 是纯字符串 —— 不许崩，也不许瞎猜。"""
        idx = _inject_failed_index(["R_PU1->R7（网表中无此器件）", None, 42])
        self.assertEqual(idx["byRef"], {})
        self.assertEqual(idx["byPin"], [])
        self.assertEqual(_inject_failed_index(None)["byRef"], {})


class TestInjectMatch(unittest.TestCase):
    def test_device_level_matches_by_bom_ref(self):
        idx = _inject_failed_index([
            {"ref": "R_PU1", "pin": "1", "net": "SDA", "reason": "device_missing"}])
        ent = _inject_fail_of(idx, ref="R7", bom_ref="R_PU1", pin_no="2", pin_name="2")
        self.assertIsNotNone(ent)
        self.assertEqual(ent["net"], "SDA")

    def test_device_level_covers_pins_never_written_in_rules(self):
        """整颗件不在网表时，规则没写到的脚也是缺陷 —— 没写不等于不用接。"""
        idx = _inject_failed_index([
            {"ref": "R_PU1", "pin": "1", "net": "SDA", "reason": "device_missing"}])
        ent = _inject_fail_of(idx, ref="R7", bom_ref="R_PU1", pin_no="2", pin_name="2")
        self.assertIsNotNone(ent, "第 2 个脚没被规则写到，但它同样悬空")

    def test_pin_number_form(self):
        idx = _inject_failed_index([
            {"ref": "DS1", "pin": "#2", "net": "SDA", "reason": "pin_missing"}])
        self.assertIsNotNone(
            _inject_fail_of(idx, "DS1", "DS1", "2", "+"))
        self.assertIsNone(
            _inject_fail_of(idx, "DS1", "DS1", "1", "-"))

    def test_name_form_ignores_decoration(self):
        idx = _inject_failed_index([
            {"ref": "U4", "pin": "~RESET", "net": "VCC3", "reason": "pin_missing"}])
        for name in ("RESET", "Reset", "nRESET"):
            if name == "nRESET":
                continue
            self.assertIsNotNone(
                _inject_fail_of(idx, "U4", "U4", "6", name), name)

    def test_or_names_split(self):
        idx = _inject_failed_index([
            {"ref": "U4", "pin": "EP|PAD", "net": "GND", "reason": "pin_missing"}])
        self.assertIsNotNone(_inject_fail_of(idx, "U4", "U4", "9", "PAD"))
        self.assertIsNotNone(_inject_fail_of(idx, "U4", "U4", "9", "EP"))

    def test_other_ref_does_not_match(self):
        idx = _inject_failed_index([
            {"ref": "R_PU1", "pin": "1", "net": "SDA", "reason": "pin_missing"}])
        self.assertIsNone(_inject_fail_of(idx, "R_PU2", "R_PU2", "1", "1"))


class TestClassifyWithInject(unittest.TestCase):
    def test_v39_replay_becomes_defect_not_allowlist(self):
        """v39 重放：加不加 missed，同一份数据会得出完全相反的结论。"""
        u = _unruled(_EMPTY_PU)
        without = _classify_unruled_pins(u, _BOM)
        self.assertEqual(without["forbid"], 0)
        self.assertEqual(without["unknown"], 4, "这就是 v39 的错误诊断：4 个「名单待补」")
        self.assertEqual(without["verdictHint"], "有待收录")

        with_miss = _classify_unruled_pins(u, _BOM, _MISSED_PU)
        self.assertEqual(with_miss["forbid"], 4)
        self.assertEqual(with_miss["unknown"], 0, "注入失败不许再落成名单待补")
        self.assertEqual(with_miss["injectFailed"], 4)
        self.assertEqual(with_miss["verdictHint"], "注入失败")
        self.assertEqual(with_miss["byClass"].get("inject"), 4)
        for r in with_miss["injectMissed"]:
            self.assertEqual(r["status"], "forbid")
            self.assertEqual(r["role"], "inject_missed")
            self.assertIn("注入没写进网表", r["why"])

    def test_allowlisted_pin_still_forbidden_when_inject_failed(self):
        """名单说"这脚允许悬空"，但规则写了要接却没接上 —— 仍是缺陷。

        顺序反了就会漏：名单管的是"能不能空着"，注入管的是"我们说好要接的那根线"。
        """
        u = _unruled([{"ref": "U3", "bomRef": "U3", "pin": "44", "name": "BOOT0", "net": ""}])
        missed = [{"ref": "U3", "pin": "BOOT0", "net": "GND", "reason": "pin_missing"}]
        c = _classify_unruled_pins(u, _BOM, missed)
        self.assertEqual(c["forbid"], 1)
        self.assertEqual(c["injectFailed"], 1)

    def test_unmatched_inject_is_not_silent(self):
        """网表里连这些脚都没有（件没建出来）：不许说"全部已知允许"。"""
        u = _unruled([])
        missed = [{"ref": "R_PU1", "pin": "1", "net": "SDA", "reason": "device_missing"}]
        c = _classify_unruled_pins(u, _BOM, missed)
        self.assertIsNotNone(c)
        self.assertEqual(c["injectFailed"], 0)
        self.assertEqual(len(c["injectUnmatched"]), 1)
        self.assertEqual(c["verdictHint"], "注入失败（网表里连这些脚都没有）")

    def test_no_unruled_no_missed_still_none(self):
        self.assertIsNone(_classify_unruled_pins(_unruled([]), _BOM))
        self.assertIsNone(_classify_unruled_pins(_unruled([], all_pins=0, ruled=0), _BOM,
                                                 []))

    def test_apply_policy_carries_missed(self):
        pc = {"unruled": _unruled(_EMPTY_PU)}
        out = _apply_float_policy(pc, _BOM, _MISSED_PU)
        cls = out["unruled"]["classified"]
        self.assertEqual(cls["injectFailed"], 4)
        # 幂等：再挂一次结果不变，不会把计数翻倍
        again = _apply_float_policy(out, _BOM, _MISSED_PU)
        self.assertEqual(again["unruled"]["classified"]["injectFailed"], 4)
        self.assertEqual(again["unruled"]["classified"]["forbid"], 4)


class TestAllowlistUnaffected(unittest.TestCase):
    def test_normal_allowlist_still_works(self):
        """回归：不传 missed 时，名单判定与改动前一致（VBAT 仍是待定）。"""
        u = _unruled([{"ref": "U3", "bomRef": "U3", "pin": "1", "name": "VBAT", "net": ""},
                      {"ref": "U3", "bomRef": "U3", "pin": "2", "name": "PC13", "net": ""}])
        c = _classify_unruled_pins(u, _BOM)
        self.assertEqual(c["forbid"], 0)
        self.assertEqual(c["decide"], 1, "VBAT 该落 decide")
        self.assertEqual(c["allow"], 1, "未用 GPIO 该落 allow")
        self.assertNotIn("inject", c["byClass"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

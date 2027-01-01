"""允许悬空名单单测：哪些脚空着算正常，哪些算缺陷，哪些要人定。

背景（2026-12-13 v37）：`引脚复核 54/54` 的分母是规则条数，全板其实有 96 个脚，
规则外 42 个脚从来没人看过。审计把 42 个数出来了，但"数出来"不等于"判得了"：
STM32 有 36 个未用 GPIO 悬空属于正常设计，SHT30 的 ADDR 悬空也是正常设计，
把它们和 VBAT、BOOT0 一起报成"漏接"等于制造噪声；反过来把 VBAT 混进"允许悬空"
等于把真实缺口洗掉。所以名单必须一张嘴说三种话：allow / forbid / decide。

这组测试钉八件事：
1. **按型号匹配，不按位号**：EDA 会把电阻编号成 U3，"U3 是 STM32"只是这块板的巧合
2. **未收录一律 unknown**：型号不在名单、或型号在但脚没声明，都不许默认放行
3. **引脚号与引脚名两套键都收**：换符号把 VDD_1 写成 VDD1 时不能静默失效
4. **空引脚名不许被正则蒙上**：空串不该匹配 `^P[A-D]\\d+`
5. **名单自己的 bug 要显形**：正则写错不许变成"没匹配上"
6. **位号对不上 BOM 时不许编型号**：如实落 unknown
7. **四类计数的优先级**：有 forbid 就压过 decide/unknown
8. **真机 v37 落盘的 20 条**能按名单分类出预期结果（1 个 decide、其余 allow）
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import (_apply_float_policy, _classify_unruled_pins,  # noqa: E402
                               _float_match_part, _float_pin_status,
                               _load_float_allowlist)

_ALLOW = _load_float_allowlist()
_STM32 = "STM32F103C8T6"
_MP = "MP1584EN"
_BOM = [
    {"ref": "U1", "part": "MP1584EN"},
    {"ref": "U3", "part": "STM32F103C8T6"},
    {"ref": "U4", "part": "SHT30"},
    {"ref": "DS1", "part": "SSD1306-0.96"},
    {"ref": "R_FB1", "part": "RES 100k"},
]


class TestPartMatch(unittest.TestCase):
    def test_match_by_part_not_designator(self):
        """型号里含关键字就命中；位号本身不参与匹配。"""
        self.assertEqual(_float_match_part(_ALLOW, _STM32)["key"], "STM32F103")
        self.assertEqual(_float_match_part(_ALLOW, _MP)["key"], "MP1584")
        self.assertIsNone(_float_match_part(_ALLOW, "U3"))
        self.assertIsNone(_float_match_part(_ALLOW, "RES 100k"))

    def test_empty_part_never_matches(self):
        """空型号不能靠 `"" in "..."` 匹上任何条目 —— 否则一个脏 BOM 就能让全板放行。"""
        for empty in (None, "", "   "):
            self.assertIsNone(_float_match_part(_ALLOW, empty))


class TestPinStatus(unittest.TestCase):
    def test_vbat_needs_decision(self):
        """VBAT 是真实缺口候选，不是"允许悬空"，必须落 decide 而不是 allow。

        断言 role 而不是去 why 里找 "VBAT" 字样：理由文案会改，语义不该改。
        """
        st = _float_pin_status(_ALLOW, _STM32, "1", "VBAT")
        self.assertEqual(st["status"], "decide")
        self.assertEqual(st["role"], "backup_power")
        self.assertTrue(st["why"])

    def test_freq_forbidden(self):
        """MP1584 FREQ 不是可悬空脚：手册写明频率由 FREQ 到地电阻设定、没定义悬空值。

        2027-01-02 更正：此前判 allow（理由「悬空走内部默认 1MHz」）查无出处；
        仿真核对（2026-12-29）显示这块板 FREQ 悬空、BOM 无 R_FREQ，频点不确定。
        """
        st = _float_pin_status(_ALLOW, _MP, "6", "FREQ")
        self.assertEqual(st["status"], "forbid")
        self.assertEqual(st["role"], "freq_set")

    def test_power_pins_forbidden(self):
        for pin, name in (("24", "VDD_1"), ("8", "VSSA"), ("44", "BOOT0")):
            st = _float_pin_status(_ALLOW, _STM32, pin, name)
            self.assertEqual(st["status"], "forbid", f"{pin}/{name} 必须判 forbid")

    def test_gpio_pattern(self):
        for pin, name in (("10", "PA0-WKUP"), ("25", "PB12"), ("2", "PC13-TAMPER-RTC")):
            self.assertEqual(_float_pin_status(_ALLOW, _STM32, pin, name)["status"], "allow")

    def test_reset_allowed_not_forbidden(self):
        """NRST 内部有上拉，数据手册允许不接；判 forbid 会把合法设计报成错。"""
        self.assertEqual(_float_pin_status(_ALLOW, _STM32, "7", "NRST")["status"], "allow")

    def test_pin_number_wins_when_name_differs(self):
        """换符号后脚名可能写成 VDD1，脚号仍是 24 —— 只认名就会静默漏判。"""
        st = _float_pin_status(_ALLOW, _STM32, "24", "VDD1")
        self.assertEqual(st["status"], "forbid")

    def test_name_wins_when_number_absent(self):
        """只给名字（某些链路拿不到脚号）也要判得出来。"""
        for name, want in (("ADDR", "allow"), ("ALERT", "allow"), ("VDD", "forbid")):
            st = _float_pin_status(_ALLOW, "SHT30", None, name)
            self.assertEqual(st["status"], want, f"SHT30 {name}")

    def test_sht30_reserved_decided_ground(self):
        """R 脚原为 decide（待定）；2026-12-17 按数据手册定案接 VSS(GND) -> forbid。"""
        st = _float_pin_status(_ALLOW, "SHT30", "7", "R")
        self.assertEqual(st["status"], "forbid")
        sht = next(p for p in _ALLOW["parts"] if p["key"] == "SHT30")
        ent = next(e for e in sht["pins"] if e.get("pattern") == "^R$")
        self.assertEqual((ent.get("decided") or {}).get("choice"), "connect")
        self.assertEqual((ent.get("decided") or {}).get("net"), "GND")

    def test_sht30_reset_and_pad_forbidden(self):
        """v38 真机发现的两个真实缺陷：nRESET 悬空、EP 不接地。

        第一版名单照数据手册写成 6=NC、且没有 EP 这一脚，真机把它们落成 unknown
        —— 兜底没错，错的是名单。这两条现在是 forbid：这块板确实少接了两根线。
        """
        self.assertEqual(_float_pin_status(_ALLOW, "SHT30", "6", "nRESET")["status"], "forbid")
        self.assertEqual(_float_pin_status(_ALLOW, "SHT30", "9", "EP")["status"], "forbid")
        self.assertEqual(_float_pin_status(_ALLOW, "SHT30", None, "nRESET")["role"], "reset")

    def test_empty_name_not_matched_by_regex(self):
        """空引脚名不能因为正则 `^P[A-D]\\d+` 的空串行为被放行。"""
        st = _float_pin_status(_ALLOW, _STM32, None, "")
        self.assertEqual(st["status"], "unknown")

    def test_unknown_part(self):
        st = _float_pin_status(_ALLOW, "XYZ999", "1", "VDD")
        self.assertEqual(st["status"], "unknown")
        self.assertIn("不在允许悬空名单", st["why"])

    def test_known_part_undeclared_pin(self):
        """型号收了但脚没声明 —— 这条最容易变成"静默 allow"，必须 unknown。"""
        st = _float_pin_status(_ALLOW, _STM32, "99", "WEIRDPIN")
        self.assertEqual(st["status"], "unknown")
        self.assertIn("未声明", st["why"])

    def test_typec_a4_not_silently_allowed(self):
        """A4/A9 是 VBUS，绝不能因为"看着像接插件代号"被放行。"""
        self.assertEqual(_float_pin_status(_ALLOW, "Type-C 16P", "4", "A4")["status"],
                         "unknown")

    def test_typec_shell_eh_allowed(self):
        """EH1~4 是外壳/屏蔽固定脚：第四版起归「允许悬空」，标 NC；供电/数据脚仍必须接。"""
        st = _float_pin_status(_ALLOW, "Type-C 16P", "1", "EH")
        self.assertEqual(st["status"], "allow")
        self.assertEqual(st["role"], "shell")
        self.assertEqual(_float_pin_status(_ALLOW, "Type-C 16P", "A6", "DP1")["status"], "forbid")
        self.assertEqual(_float_pin_status(_ALLOW, "Type-C 16P", "B5", "CC2")["status"], "forbid")

    def test_regex_error_is_loud(self):
        """名单里正则写错时不许退化成"没匹配上"，要单独标出来。"""
        bad = {"parts": [{"key": "X", "match": ["X"], "class": "mcu",
                          "pins": [{"pattern": "[unclosed", "status": "allow"}]}]}
        st = _float_pin_status(bad, "X1", "1", "PA0")
        self.assertEqual(st["status"], "unknown")
        self.assertEqual(st["role"], "allowlist_regex_error")


class TestClassify(unittest.TestCase):
    def _u(self, empty, **kw):
        return {"allPins": 96, "ruled": 54, "unruled": len(empty),
                "wiredCount": 0, "emptyCount": len(empty), "wired": [], "empty": empty}

    def test_counts_and_priority(self):
        u = self._u([
            {"ref": "U1", "bomRef": "U1", "pin": "6", "name": "FREQ"},          # forbid（2027-01-02 改判）
            {"ref": "U3", "bomRef": "U3", "pin": "10", "name": "PA0-WKUP"},     # allow
            {"ref": "U3", "bomRef": "U3", "pin": "1", "name": "VBAT"},          # decide
            {"ref": "U4", "bomRef": "U4", "pin": "2", "name": "ADDR"},          # allow
            {"ref": "X9", "bomRef": "X9", "pin": "1", "name": "VDD"},           # unknown
        ])
        c = _classify_unruled_pins(u, _BOM)
        self.assertEqual((c["allow"], c["forbid"], c["decide"], c["unknown"]), (2, 1, 1, 1))
        # 有 forbid 时 verdictHint 归「有缺陷」
        self.assertEqual(c["verdictHint"], "有缺陷")
        # allow 不占明细版面，其余三类都在：FREQ(forbid)、VBAT(decide)、X9(unknown)
        self.assertEqual(len(c["pins"]), 3)

    def test_forbid_dominates_hint(self):
        u = self._u([{"ref": "U1", "bomRef": "U1", "pin": "7", "name": "VIN"},
                     {"ref": "U3", "bomRef": "U3", "pin": "1", "name": "VBAT"}])
        self.assertEqual(_classify_unruled_pins(u, _BOM)["verdictHint"], "有缺陷")

    def test_unknown_hint_when_no_defect(self):
        u = self._u([{"ref": "X9", "bomRef": "X9", "pin": "1", "name": "VDD"}])
        self.assertEqual(_classify_unruled_pins(u, _BOM)["verdictHint"], "有待收录")

    def test_all_known_allowed(self):
        u = self._u([{"ref": "U3", "bomRef": "U3", "pin": "10", "name": "PA0-WKUP"}])
        self.assertEqual(_classify_unruled_pins(u, _BOM)["verdictHint"], "全部已知允许")

    def test_designator_falls_back_to_unknown(self):
        """位号不在 BOM 里就不许编一个型号 —— 宁可报 unknown，也不许猜。"""
        u = self._u([{"ref": "Q7", "pin": "3", "name": "PA0"}])
        c = _classify_unruled_pins(u, _BOM)
        self.assertEqual(c["unknown"], 1)
        self.assertIn("找不到", c["pins"][0]["why"])

    def test_idempotent_apply(self):
        """重跑策略不该把计数翻倍（自愈路径会再 check 一次）。"""
        pc = {"unruled": self._u([{"ref": "U3", "bomRef": "U3", "pin": "1",
                                   "name": "VBAT"}])}
        _apply_float_policy(pc, _BOM)
        first = dict(pc["unruled"]["classified"])
        _apply_float_policy(pc, _BOM)
        self.assertEqual(pc["unruled"]["classified"]["decide"], first["decide"])
        self.assertEqual(pc["unruled"]["classified"]["allow"], first["allow"])

    def test_no_unruled_is_safe(self):
        """没有审计数据时原样返回、不臆造分类；None 也不炸。"""
        self.assertEqual(_apply_float_policy({}, _BOM), {})
        self.assertIsNone(_apply_float_policy(None, _BOM))
        self.assertNotIn("classified", (_apply_float_policy(
            {"unruled": {"allPins": 0}}, _BOM) or {}).get("unruled") or {})


class TestAllowlistFile(unittest.TestCase):
    def test_every_part_declares_class_and_why(self):
        classes = set((_ALLOW.get("classes") or {}).keys())
        for ent in _ALLOW.get("parts") or []:
            self.assertIn(ent.get("class"), classes, f"{ent.get('key')} 的分类未定义")
            self.assertTrue(ent.get("match"), f"{ent.get('key')} 没有匹配关键字")
            for spec in ent.get("pins") or []:
                self.assertIn(spec.get("status"), ("allow", "forbid", "decide"),
                              f"{ent.get('key')} 有非法 status")
                self.assertTrue(spec.get("why"), f"{ent.get('key')} 有规则没写理由")
                self.assertTrue(spec.get("pins") or spec.get("pattern"),
                              f"{ent.get('key')} 有规则既没脚号也没正则")

    def test_decisions_reference_real_parts(self):
        keys = {e.get("key") for e in _ALLOW.get("parts") or []}
        for d in _ALLOW.get("decisions") or []:
            self.assertIn(d.get("part"), keys, f"待定项指向了不存在的型号 {d.get('part')}")
            self.assertTrue(d.get("question"))


    def test_known_gaps_reference_real_pins(self):
        """known_gaps 里记的缺口必须能被名单自己判出来，否则那份清单是装饰。"""
        for g in _ALLOW.get("known_gaps") or []:
            self.assertTrue(g.get("found_by"), f"{g.get('id')} 没写来源")
            if g.get("status") in ("decide", "defect"):
                st = _float_pin_status(_ALLOW, g["part"], None, g["pin"])
                self.assertIn(st["status"], ("decide", "forbid"), f"{g['id']} 名单里判不出来")


class TestRealRunData(unittest.TestCase):
    """拿真机落盘的空脚跑一遍：名单是照真实数据校的，不是照想象写的。"""

    def _load(self, run):
        d = ROOT / "out" / run
        p = d / "eda_project.json"
        if not p.exists():
            self.skipTest(f"{run} 产物不在")
        a = json.loads(p.read_text(encoding="utf-8"))
        u = ((a.get("pin_check") or {}).get("unruled") or {})
        if not u.get("empty"):
            self.skipTest(f"{run} 没有落盘空脚明细")
        bom = _BOM
        if (d / "bom_effective.json").exists():
            loaded = json.loads((d / "bom_effective.json").read_text(encoding="utf-8"))
            if isinstance(loaded, list) and loaded:
                bom = loaded
        return _classify_unruled_pins(u, bom)

    def test_v37_saved_empty_pins(self):
        c = self._load("ds1_v37")
        # 这块板：1 个 MP1584 FREQ + 19 个 STM32（含 VBAT）
        # FREQ 自 2027-01-02 起判 forbid（此前 allow）→ 历史板子按新名单有 1 条缺陷
        self.assertEqual(c["forbid"], 1, c["pins"])
        self.assertEqual([r["name"] for r in c["pins"] if r["status"] == "forbid"], ["FREQ"])
        self.assertGreaterEqual(c["decide"], 1)
        vbat = [r for r in c["pins"] if r["name"] == "VBAT"]
        self.assertEqual(len(vbat), 1)
        self.assertEqual(vbat[0]["status"], "decide")

    def test_v38_full_board_is_fully_classified(self):
        """v38 是全量明细（42 条，不再被裁到 20）：名单必须一条不剩地判完。

        断言 unknown == 0 是这张名单的验收标准 —— 只要还有 unknown，说明名单
        还没覆盖这块板的脚，报告就还不能当判定用。
        """
        c = self._load("ds1_v38")
        self.assertEqual(c["unknown"], 0, [r for r in c["pins"] if r["status"] == "unknown"])
        # 2027-01-02 起 FREQ 从 allow 改判 forbid：allow 38→37、forbid 3→4
        self.assertEqual(c["allow"], 37)
        # v38 当时 decide=2（VBAT、R）；R 于 2026-12-17 定案接 GND，按现行名单重放
        # 它落 forbid（悬空即缺陷），decide 只剩 VBAT。数字变了是有意的：改的是名单。
        self.assertEqual(c["decide"], 1)
        # 这四个缺陷是真的：v38 那版规则表没接 SHT30 的 nRESET / 散热焊盘 / R，
        # 以及 MP1584 的 FREQ 悬空（2027-01-02 按手册改判）。
        self.assertEqual(c["forbid"], 4, c["pins"])
        names = {r["name"] for r in c["pins"] if r["status"] == "forbid"}
        self.assertEqual(names, {"nRESET", "EP", "R", "FREQ"})
        self.assertEqual(c["verdictHint"], "有缺陷")


if __name__ == "__main__":
    unittest.main(verbosity=2)

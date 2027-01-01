# -*- coding: utf-8 -*-
"""规则表的两件事：该接的脚真接了，以及名单与规则表不许各说各话。

背景（2026-12-13 v38 规则外引脚审计）：这块板 96 个脚，规则只覆盖 54 个。
审计把规则外 42 个脚摊开、按型号判完，抓出两个真实缺陷：

  · U4.6  nRESET —— 低有效复位输入，数据手册要求不用时接 VDD。悬空是高阻输入，
          噪声一拉低传感器就复位，表现为「偶发读失败」，比彻底不亮更难查。
  · U4.9  EP     —— DFN-8 散热焊盘，热通路 + 机械固定 + 回流路径全靠它。
  · U3.1  VBAT   —— 不在缺陷里，是「待定」：接与不接都说得通，由人定。

这次把三个脚补进规则表。但补规则只是治了一个症：真正的病是**两处各写一份事实**
——名单里写着「这个脚悬空即缺陷」，规则表里却根本没有它，两份文件谁也不校验谁。
所以本文件的核心是一条**跨文件不变量**：

    名单判 forbid / 已决定接的脚，规则表里必须真有对应的规则。

判据两侧都按「名字或脚号」匹配，规则里的 "EP|PAD"、"RST|RESET" 是「或」，拆开比。
只声明了脚号（没有脚名）的条目离线无法验证 —— 脚名到脚号的映射只有引擎给得出，
所以这类条目**显式登记**在一个集合里，而不是默默放过（见 KNOWN_BLIND）。

运行：python tests/test_net_rules.py
"""
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import LcedaBackend  # noqa: E402

_ALLOW = json.loads((ROOT / "wishcast" / "baselines" / "float_allowlist.json")
                    .read_text(encoding="utf-8"))

# 每块板单独一份 BOM：_net_rules 是按「板上有哪颗主芯片」选拓扑块的 if/elif 链，
# 把 555 和 MP1584 塞进同一个 BOM 只会走第一个分支，另一路规则根本不生成。
_BOM_DS1 = [
    {"ref": "U1", "part": "MP1584EN", "value": "MP1584EN", "package": "SOIC-8"},
    {"ref": "U3", "part": "STM32F103C8T6", "value": "STM32F103C8T6", "package": "LQFP-48"},
    {"ref": "U4", "part": "SHT30 温湿度传感器", "value": "SHT30-DIS", "package": "DFN-8"},
    {"ref": "DS1", "part": "0.96 寸 OLED I2C", "value": "SSD1306-0.96",
     "package": "MODULE", "kind": "module"},
    {"ref": "J1", "part": "TYPE-C 16P", "value": "TYPE-C-16P", "package": "USB-C"},
]
_BOM_TYPEC_CH340 = [
    {"ref": "U2", "part": "CH340C"},
    {"ref": "J1", "part": "TYPE-C 16P"},
    {"ref": "U1", "part": "AMS1117-3.3"},
]
_BOM_555 = [{"ref": "U1", "part": "NE555"}, {"ref": "U2", "part": "AMS1117-3.3"}]
_BOM_TP4056 = [
    {"ref": "U1", "part": "TP4056"},
    {"ref": "J1", "part": "TYPE-C 16P"},
    {"ref": "U2", "part": "MT3608"},
]

# 只声明了脚号、没有脚名的 forbid 条目。离线判不了它们（脚名→脚号要引擎给），
# 所以登记在这里让盲区**可见**。新增一条请联系这里：这份清单存在的意义就是
# 让你在「加了一条机器验不了的规则」时被迫看一眼。
KNOWN_BLIND = {
    ("STM32F103", "power_ground"),
    ("MP1584", "power_path"),
    ("AMS1117", "power_path"),
    ("CH340", "power_or_bus"),
    ("MT3608", "power_path"),
    ("TP4056", "power_path"),
}


def _rules(bom):
    return LcedaBackend._net_rules(bom)


def _pin_nets(bom, ref):
    return {r["pinName"]: r["net"] for r in _rules(bom) if r["ref"] == ref}


def _refs_of(part_entry, bom):
    """名单条目 → BOM 里对应的位号列表。按 part 的 match 匹配，不按位号猜。"""
    return [b["ref"] for b in bom
            if any(m.upper() in str(b.get("part") or "").upper() for m in part_entry["match"])]


def _rule_hits(rule, entry):
    """规则是否命中这条名单条目。规则里 "EP|PAD" 的竖线是「或」，拆开逐个比。"""
    pat, nm = entry.get("pattern"), entry.get("name")
    for alt in [a for a in rule["pinName"].lstrip("#").split("|") if a]:
        if nm and alt.upper() == nm.upper():
            return True
        if pat and re.match(pat, alt.upper()):
            return True
    return False


class TestDefectsFixed(unittest.TestCase):
    """v38 抓到的三个脚，规则表必须真有它们。"""

    def test_sht30_nreset_to_3v3(self):
        nets = _pin_nets(_BOM_DS1, "U4")
        self.assertEqual(nets.get("nRESET"), "3V3", nets)

    def test_sht30_ep_to_gnd(self):
        nets = _pin_nets(_BOM_DS1, "U4")
        # 规则写成 "EP|PAD"：不同符号把散热焊盘叫 EP 或 PAD，
        # 只认一种会在换符号时静默失效（本文件里这类错已犯过多次）。
        self.assertEqual(nets.get("EP|PAD"), "GND", nets)

    def test_stm32_vbat_to_3v3(self):
        nets = _pin_nets(_BOM_DS1, "U3")
        self.assertEqual(nets.get("VBAT"), "3V3", nets)

    def test_ds1_rules_grew_by_three(self):
        """54 → 57 → 58。数字本身不是目标，但改动若多出/少了规则要立刻看见。

        57 → 58 是 SHT30 第 7 脚 R 定案接 GND（2026-12-17）：数据手册 Table 7 写明
        「No electrical function; to be connected to VSS」，此前挂在名单的 decide 里。
        58 → 61 是 MP1584 的 FREQ 从 allow 改判 forbid（2027-01-02）：U1.FREQ 接 FREQ 网络、
        R_FREQ.1 接 FREQ、R_FREQ.2 接地，三条规则一起长出来。
        """
        self.assertEqual(len(_rules(_BOM_DS1)), 61)

    def test_mp1584_freq_wired_through_r_freq(self):
        """FREQ 不再悬空：U1.FREQ -> R_FREQ.1，R_FREQ.2 -> GND（同一网络 FREQ）。"""
        nets = _pin_nets(_BOM_DS1, "U1")
        self.assertEqual(nets.get("FREQ"), "FREQ", nets)
        rf = _pin_nets(_BOM_DS1, "R_FREQ")
        self.assertEqual(rf.get("1"), "FREQ")
        self.assertEqual(rf.get("2"), "GND")

    def test_old_sht30_rules_kept(self):
        """补脚不许顺手改坏原有的四条：SDA/SCL/VDD/VSS 的网络一个都不许动。"""
        nets = _pin_nets(_BOM_DS1, "U4")
        self.assertEqual(nets.get("SDA"), "SDA")
        self.assertEqual(nets.get("SCL"), "SCL")
        self.assertEqual(nets.get("VDD"), "3V3")
        self.assertEqual(nets.get("VSS"), "GND")

    def test_sht30_r_decided_to_gnd(self):
        """SHT30 第 7 脚 R 曾长期挂在 decide（待定）；2026-12-17 定案接 GND。

        依据：Sensirion SHT3x-DIS 数据手册 Table 7 —— 7 R: "No electrical function;
        to be connected to VSS"。定案之后名单是 forbid（悬空即缺陷）、规则表接 GND，
        两边一起改 —— 只改一边会被 TestAllowlistAgreesWithRules 抓住。
        """
        nets = _pin_nets(_BOM_DS1, "U4")
        self.assertEqual(nets.get("R"), "GND", nets)


class TestAllowlistAgreesWithRules(unittest.TestCase):
    """跨文件不变量：名单说「必须接/已决定接」的脚，规则表里必须真有规则。"""

    def _audit(self, bom, label):
        """返回 (缺规则的条目, 只给脚号的条目)。"""
        rules = _rules(bom)
        parts_upper = " ".join(str(b.get("part") or "") for b in bom).upper()
        missing, blind = [], set()
        for p in _ALLOW["parts"]:
            if not any(m.upper() in parts_upper for m in p["match"]):
                continue
            refs = _refs_of(p, bom)
            for e in p["pins"]:
                must = e.get("status") == "forbid" or (e.get("decided") or {}).get("choice") == "connect"
                if not must:
                    continue
                if not e.get("pattern") and not e.get("name"):
                    blind.add((p["key"], e.get("role")))
                    continue
                if not any(_rule_hits(r, e) for r in rules if r["ref"] in refs):
                    missing.append(f"{label}/{p['key']}:{e.get('name') or e.get('pattern')}")
        return missing, blind

    def _all(self):
        missing, blind = [], set()
        for bom, label in ((_BOM_DS1, "ds1"), (_BOM_TYPEC_CH340, "typec+ch340"),
                           (_BOM_555, "555"), (_BOM_TP4056, "tp4056+mt3608")):
            miss, b = self._audit(bom, label)
            missing += miss
            blind |= b
        return missing, blind

    def test_all_templates_agree(self):
        missing, _ = self._all()
        self.assertFalse(missing, "名单说必须接，规则表里却没有：" + "；".join(missing))

    def test_blind_spot_is_the_known_one(self):
        """盲区只能是登记过的那几条。

        新增一条只给脚号的 forbid 条目会让这里失败 —— 那不是 bug，是提醒：
        这条规则机器验不了，确认过再登记。
        """
        _, blind = self._all()
        self.assertEqual(blind, KNOWN_BLIND)

    def test_decided_connect_wires_the_declared_net(self):
        """名单里 decided=connect 的条目，规则表必须接上**并且接对网络**。

        VBAT 走的就是这条路：它判 decide（悬空不是板子坏），但我们决定接 3V3。
        「决定」若只写在名单里、规则表没跟上，它就是一条永远不生效的意见；
        跟上了但接错网（比如接了 VBAT 网名而不是 3V3），是最难发现的那种。
        """
        decided = [(p, e) for p in _ALLOW["parts"] for e in p["pins"]
                   if (e.get("decided") or {}).get("choice") == "connect"]
        self.assertTrue(decided, "名单里一条 decided=connect 都没有，说明这份文件被改空了")
        rules = _rules(_BOM_DS1)
        for p, e in decided:
            refs = _refs_of(p, _BOM_DS1)
            hit = [r for r in rules if r["ref"] in refs and _rule_hits(r, e)]
            label = f"{p['key']}:{e.get('name') or e.get('pattern')}"
            self.assertTrue(hit, f"{label} 已决定接，规则表里没有对应规则")
            self.assertEqual(hit[0]["net"], e["decided"]["net"], label)


if __name__ == "__main__":
    unittest.main(verbosity=2)

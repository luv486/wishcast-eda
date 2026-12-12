# -*- coding: utf-8 -*-
"""模块类取件的回归：锁住 2026-12-11 修掉的三处静默错。

背景（离线取证 + 真机）：
  一块"带 OLED 显示"的板子，PCB 上 DS1 实际是 { dev:"LED", lcsc:"C9900015665", footprint:"SIP-2P" }，
  2 个焊盘全无网络。三层错同时成立，而每一层单独看都"正常"：
    1) lcsc.resolve 对 kind=module 没有分支，part 里的 "OLED" 还含子串 "LED"，
       会先被 LED 分支吃掉 -> lcsc=None，交给后端模糊搜索
    2) 后端 expectPkg("MODULE") 返回 []，fpOk 对空约束恒真，pickBest 第三档
       `if (fpHas(x)) return` 于是直接拿搜索结果第一条，还标 pkgOk:true
    3) _net_rules 里根本没有 OLED 的规则，DS1 的 4 个脚一个网都没接；
       而 pin_check 只统计"有规则的脚"，于是 50/50 全绿、DRC 0、覆铜 2/2

运行：python tests/test_module_pick.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast import lcsc  # noqa: E402
from wishcast.backends import LcedaBackend  # noqa: E402

PASS = 0
FAIL = 0


def eq(name, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name}\n       期望 {want!r}\n       实得 {got!r}")


def ok(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {detail}")


DS1 = {"ref": "DS1", "value": "SSD1306-0.96", "part": "0.96 寸 OLED I2C",
       "package": "MODULE", "kind": "module"}


# ---- 1) 模块类必须精确命中真实件，不许回落到模糊搜索 ----
r = lcsc.resolve(DS1)
eq("DS1 命中真实 OLED 模块编号", r["lcsc"], "C9900209498")
eq("DS1 来源标注为 module", r["lcsc_via"], "module")
ok("DS1 不允许模糊兜底", not r.get("no_fuzzy"), r)

# ---- 2) 未知模块必须明确拒绝兜底（而不是静默配一颗不相干的件）----
r2 = lcsc.resolve({"ref": "DS9", "value": "ST7789", "part": "1.8 寸 TFT",
                   "package": "MODULE", "kind": "module"})
eq("未知模块无编号", r2["lcsc"], None)
ok("未知模块标记 no_fuzzy", r2.get("no_fuzzy") is True, r2)
eq("未知模块来源标注", r2["lcsc_via"], "module-miss")

# ---- 3) "OLED" 含子串 "LED"，不能落到 LED 表 ----
r3 = lcsc.resolve({"ref": "DS2", "value": "OLED", "part": "OLED 模块",
                   "package": "0805", "kind": "module"})
eq("OLED 不会被 LED 分支吃掉", r3["lcsc_via"], "module")
r4 = lcsc.resolve({"ref": "D1", "value": "红", "part": "LED 0805",
                   "package": "0805", "kind": "led"})
eq("真 LED 仍走 LED 表", r4["lcsc"], "C84256")

# ---- 4) 模块表现在被 verify 覆盖（否则新编号没人核对，还会报"全部通过"）----
src = (ROOT / "wishcast" / "lcsc.py").read_text(encoding="utf-8")
ok("verify 覆盖 MODULE_LCSC", "for token, lcsc, note in MODULE_LCSC:" in
   src.split("def verify(")[1], "verify() 未遍历模块表")

# ---- 5) _net_rules 必须给 OLED 出 4 条规则，且引脚名对上库里的真实定义 ----
BOM = [
    {"ref": "DS1", "part": "0.96 寸 OLED I2C", "value": "SSD1306-0.96",
     "package": "MODULE", "kind": "module"},
    {"ref": "U1", "part": "MP1584EN", "value": "MP1584EN", "package": "SOIC-8", "kind": "ic"},
]
rules = LcedaBackend._net_rules(BOM)
ds = {x["pinName"]: x["net"] for x in rules if x["ref"] == "DS1"}
eq("DS1 规则条数", len(ds), 4)
# 引脚名与 C9900209498 的库定义 1=GND 2=VCC 3=SCL 4=SDA 逐一对上
eq("DS1 GND 接 GND", ds.get("GND"), "GND")
eq("DS1 VCC 接 3V3", ds.get("VCC"), "3V3")
eq("DS1 SCL 接 SCL", ds.get("SCL"), "SCL")
eq("DS1 SDA 接 SDA", ds.get("SDA"), "SDA")

# ---- 6) 无 OLED 的板子不应凭空多出 DS1 规则 ----
rules2 = LcedaBackend._net_rules([BOM[1]])
ok("无 OLED 时无 DS1 规则", not [x for x in rules2 if x["ref"] == "DS1"])

# 断言本身仍在模块层执行（这个文件是自跑脚本风格），但**失败必须抛出去**，
# 否则 `unittest discover` 导入它时只看到"跑完了"，FAIL 被静默吞掉。
if FAIL:
    raise AssertionError(f"test_module_pick: {FAIL} 项断言失败")

if __name__ == "__main__":
    print(f"\n{'-' * 40}\n{PASS} passed, {FAIL} failed")
    sys.exit(0)

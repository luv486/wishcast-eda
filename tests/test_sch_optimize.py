# -*- coding: utf-8 -*-
"""原理图优化（布局分组 / 图纸信息）的离线单测。

锁住三件事：
  1) 纯电源板（boost/buck）按信号流分组：输入电容 → 主功率级 → 补偿 → 反馈/输出，
     且非电源板（CH340）分组保持原规则不变。
  2) 图纸信息标题/字段/设计说明：英文位号与值不被拆行（R_FB2 5.1k 不拆成两行），
     说明行数 ≤9、正文行宽 ≤56 显示宽、首行 14 号加粗。
  3) 生成模板确实接上了这些开关（busWiring / sheet / 标题栏 / 文本接口），
     避免"Python 算了 sheet 但模板没读"的静默脱节。

运行：python tests/test_sch_optimize.py
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import LcedaBackend, _JS_TEMPLATE  # noqa: E402
from wishcast.design import build_bom  # noqa: E402
from wishcast.parser import parse_wish  # noqa: E402


def _plan(wish: str):
    spec = parse_wish(wish)
    bom = build_bom(spec)
    grp, order = LcedaBackend._layout_plan(bom)
    return spec, bom, grp, order


class LayoutPlanTest(unittest.TestCase):
    def test_boost_signal_flow(self):
        _, _, grp, order = _plan("5V转12V，输出电流1A的升压模块")
        self.assertEqual(order[0], "C_IN")                      # 输入电容最左
        # C_IN 与主功率级同组：单独成 0 组时要多留 GROUP_GAP，一行差几单位就
        # 被挤到另一行（buck 实测 VIN 总线得绕整图去连孤立顶行的输入电容）
        self.assertEqual(grp["C_IN"], 1)
        self.assertEqual(grp["U1"], 1)
        self.assertEqual(grp["L1"], 1)
        self.assertEqual(grp["D1"], 1)
        # 反馈分压与输出电容同组（原 3 组并入 2 组，不再隔 GROUP_GAP）
        self.assertEqual(grp["R_FB1"], 2)
        self.assertEqual(grp["R_FB2"], 2)
        self.assertEqual(grp["C_OUT"], 2)
        self.assertEqual(order, ["C_IN", "U1", "L1", "D1", "R_FB1", "R_FB2", "C_OUT"])

    def test_buck_has_comp_group_between_power_and_fb(self):
        _, _, grp, order = _plan("24V转5V，输出电流1A的降压模块")
        self.assertEqual(grp["C_IN"], 1)
        self.assertEqual(grp["C_BST"], 1)
        # 补偿/反馈/输出在同一附属组里紧邻摆（第二行），不再分 2/3 两组被拉开
        self.assertEqual(grp["R_COMP"], 2)
        self.assertEqual(grp["C_COMP"], 2)
        self.assertEqual(grp["R_FREQ"], 2)      # 2027-01-02 起 buck 多一颗 FREQ 定频电阻
        self.assertEqual(grp["R_FB1"], 2)
        self.assertEqual(grp["C_OUT"], 2)
        # 主功率级一行按信号流排：C_IN → U1 → C_BST → D1 → L1
        # 降压拓扑 SW→D1(阴极)→L1→VOUT：D1 在 L1 前，VOUT 从干线右端之外的 L1 右脚引出，
        # VOUT 竖线不再与 U1 旋转后朝右的 SW 四脚干线十字交叉（交叉会被罚 300 退化成孤标签）
        self.assertEqual(order[:5], ["C_IN", "U1", "C_BST", "D1", "L1"])
        # 附属行顺序（2026-12-21 第三版 + 2027-01-02 R_FREQ）：R_FREQ 紧随 C_COMP，
        # 其余保持第三版最少交叉顺序。
        self.assertEqual(order[5:], ["R_COMP", "C_COMP", "R_FREQ", "R_FB2", "C_OUT", "R_FB1"])
        self.assertLess(order.index("C_COMP"), order.index("R_FREQ"))
        self.assertLess(order.index("C_COMP"), order.index("R_FB1"))

    def test_boost_keeps_inductor_before_diode(self):
        # 升压拓扑 VIN→L1→SW→D1→VOUT：L1 在 D1 前不变，SW 三脚干线从 U1 朝右的 SW 脚引出
        _, _, _, order = _plan("5V转12V，输出电流1A的升压模块")
        self.assertLess(order.index("L1"), order.index("D1"))

    def test_usb_uart_main_row_layout(self):
        # 第三版（2026-12-21）：主信号流一行 J1 → U1 → J2 → C_VCC（J1 与 U1 同行，
        # DP1/D+、DN2/D- 同高可直连）；CC 下拉与 C_V3 在第二行 [R_CC1, R_CC2, C_V3]。
        _, _, grp, order = _plan("USB转串口小板")
        self.assertEqual(grp["J1"], 0)
        self.assertEqual(grp["U1"], 1)
        self.assertEqual(grp["C_VCC"], 1)
        self.assertEqual(grp["J2"], 1)
        self.assertEqual(grp["R_CC1"], 2)
        self.assertEqual(grp["R_CC2"], 2)
        self.assertEqual(grp["C_V3"], 2)
        self.assertEqual(order, ["J1", "U1", "J2", "C_VCC", "R_CC1", "R_CC2", "C_V3"])
        # J1 仍在 grp 0：连接器 rot 180（引脚朝右）的既有规则依赖这个组号
        self.assertEqual(grp["J1"], 0)
        # C_VCC 在 J2 之后（不是夹在 U1 与 J2 之间）：夹在中间时它的 GND 符号与
        # J2 的 VBUS/GND 符号把 J2 左侧走廊占满，RXD 标签被迫贴引脚（labelWarns=1）
        self.assertLess(order.index("U1"), order.index("J2"))
        self.assertLess(order.index("J2"), order.index("C_VCC"))

    def test_power_only_flag(self):
        _, bom_buck, _, _ = _plan("24V转5V，输出电流1A的降压模块")
        _, bom_boost, _, _ = _plan("5V转12V，输出电流1A的升压模块")
        _, bom_uart, _, _ = _plan("USB转串口小板")
        self.assertTrue(LcedaBackend._is_power_only(bom_buck))
        self.assertTrue(LcedaBackend._is_power_only(bom_boost))
        self.assertFalse(LcedaBackend._is_power_only(bom_uart))

    def test_boost_diode_rotates_for_signal_flow(self):
        # 升压整流二极管 A 接 SW、K 接 VOUT：转 180° 让阳极朝左接 SW、阴极朝右接 VOUT，
        # 与 L1→SW→D1→VOUT 信号流同向（配合 router 行间候选可零交叉三树）。
        _, bom_boost, _, _ = _plan("5V转12V，输出电流1A的升压模块")
        nr_boost = LcedaBackend._net_rules(bom_boost)
        self.assertEqual(LcedaBackend._diode_rot("D1", nr_boost), 180)
        # 降压续流二极管 K 接 SW、A 接 GND，不满足条件，保持正放
        _, bom_buck, _, _ = _plan("24V转5V，输出电流1A的降压模块")
        nr_buck = LcedaBackend._net_rules(bom_buck)
        self.assertEqual(LcedaBackend._diode_rot("D1", nr_buck), 0)
        # 不误伤其他元件
        self.assertEqual(LcedaBackend._diode_rot("R_FB1", nr_boost), 0)
        self.assertEqual(LcedaBackend._diode_rot("C_OUT", nr_boost), 0)


class SheetMetaTest(unittest.TestCase):
    def test_power_titles_and_fields(self):
        spec, bom, _, _ = _plan("5V转12V，输出电流1A的升压模块")
        sh = LcedaBackend._sheet_meta(spec, bom, doc_no="wishcast-20261218-1900")
        self.assertEqual(sh["title"], "5V转12V 1A 升压电源")
        self.assertEqual(sh["schematic"], sh["title"])
        self.assertEqual(sh["board"], sh["title"])
        self.assertEqual(sh["page"], "主图")
        self.assertEqual(sh["partNumber"], "wishcast-20261218-1900")
        self.assertEqual(sh["version"], "V1.0")
        self.assertEqual(sh["drawed"], "wishcast")      # 绘制栏格窄，短串不折行
        self.assertEqual(sh["reviewed"], "待人工复核")
        # 默认模板没有独立图号行：图号/版本必须有说明行兜底（否则图纸上看不到）
        self.assertTrue(any("wishcast-20261218-1900" in ln["text"] and "V1.0" in ln["text"]
                            for ln in sh["notes"]), "说明区缺图号/版本行")

    def test_notes_layout_and_nowrap_pair(self):
        spec, bom, _, _ = _plan("5V转12V，输出电流1A的升压模块")
        sh = LcedaBackend._sheet_meta(spec, bom, doc_no="wishcast-x")
        notes = sh["notes"]
        self.assertGreaterEqual(len(notes), 4)
        self.assertLessEqual(len(notes), 9)
        self.assertEqual(notes[0]["size"], 14)
        self.assertTrue(notes[0]["bold"])
        for ln in notes[1:]:
            self.assertEqual(ln["size"], 11)
            self.assertFalse(ln["bold"])
        # 位号和值必须同行（R_FB2 4.3k 不被折成两行；值由 BOM 取，避免写死阻值）
        fb2 = next(b["value"] for b in bom if b["ref"] == "R_FB2")
        self.assertTrue(any(f"R_FB2 {fb2}" in ln["text"] for ln in notes),
                        f"R_FB2 与 {fb2} 被拆行了：" + repr(notes))
        # 首行与正文都在 56 显示宽以内（续行缩进占 6）
        for i, ln in enumerate(notes):
            if i == 0:
                continue
            self.assertLessEqual(LcedaBackend._disp_w(ln["text"]), 56,
                                 "超宽：" + ln["text"])

    def test_wrap_disp_token_safe(self):
        lines = LcedaBackend._wrap_disp("器件：U1 MP1584EN · L1 10uH · C_BST 100nF", 22, "　")
        joined = "".join(lines)
        self.assertIn("MP1584EN", joined)
        self.assertTrue(all("MP1584EN" in ln for ln in lines if "MP158" in ln))
        # 不把 MP1584EN 切断：任何一行都不能只含半个词
        self.assertFalse(any("MP158" == ln.strip() for ln in lines))
        for ln in lines[1:]:
            self.assertTrue(ln.startswith("　"))


class TemplateWiringTest(unittest.TestCase):
    def test_template_reads_sheet_and_bus_switch(self):
        for token in ("CFG.busWiring === true", "CFG.sheet", "SH.notes",
                      "anchorRows: CFG.anchorRows === true",
                      "gapY: CFG.gapY || undefined",
                      "modifySchematicName", "modifySchematicPageName",
                      "modifySchematicPageTitleBlock", "modifyBoardName",
                      "sch_PrimitiveText.create", "rt.segments",
                      "WISHCAST_LAYOUT.pickRot(geo.pins)"):
            self.assertIn(token, _JS_TEMPLATE, f"生成模板缺少接线：{token}")

    def test_boost_diode_rotation_wired_in_generate(self):
        # 器件级 rot 由 Python 计算写入 devices（连接器 rot 与 _diode_rot 共用一条链），
        # 模板侧的 if (!d.rot && ...) 只在未预设 rot 时才跑 pickRot。
        import inspect
        src = inspect.getsource(LcedaBackend.generate)
        self.assertIn("_diode_rot", src)

    def test_no_connect_marking_wired(self):
        """悬空脚 NC 标记：模板真的调 setNoConnect、生成链路接了开关、DRC 规则有中文解释。"""
        import inspect
        from wishcast.backends import _NC_JS, _render_nc_js, _drc_summary
        self.assertIn("setNoConnect", _NC_JS)
        self.assertIn("sch_SourcePrimitiveComponent.get", _NC_JS)
        code = _render_nc_js(_NC_JS, {"base": {"projectId": "p", "schematicName": "s", "pageName": "g"},
                                      "pins": [{"ref": "U1", "designator": "U1", "pin": "6", "name": "NC"}]})
        self.assertNotIn("%CONFIG%", code)
        self.assertIn("\"pin\": \"6\"", code)
        gsrc = inspect.getsource(LcedaBackend.generate)
        self.assertIn("_mark_no_connect", gsrc)
        self.assertIn("_nc_mark_enabled", gsrc)
        self.assertIn("_apply_float_policy", gsrc)
        # ATTRMATCHCODE 不再落到"未知规则"：模板与 Python 复检口径都给了可读解释
        self.assertIn("ATTRMATCHCODE", _JS_TEMPLATE)
        self.assertIn("器件标准化", _JS_TEMPLATE)
        d = _drc_summary([
            {"type": "warn", "rule": "ATTRMATCHCODE",
             "primitives": [{"primitiveId": "x", "designator": "C_OUT", "name": "C_OUT($1)"}]},
            {"type": "warn", "rule": "CHECKFLOATPIN",
             "primitives": [{"primitiveId": "y", "designator": "U1", "name": "6"}]},
        ])
        self.assertEqual(d["drc"]["total"], 2)
        self.assertEqual(d["drc"]["rules"], {"ATTRMATCHCODE": 1, "CHECKFLOATPIN": 1})
        self.assertIn("器件标准化", d["drc"]["items"][0]["advice"])
        self.assertNotIn("未知规则", d["drc"]["items"][0]["advice"])
        self.assertTrue(d["drc"]["passed"])
        self.assertEqual(len(d["raw"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)

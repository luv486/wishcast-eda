"""正序字段写法的解析单测（2026-12-28 多模型实测首轮暴露的盲区）。

背景：模型按「输入电压 12V，输出电压 3.3V，输出电流 500mA」这种字段名报值，
内容全对，但 parser 只认「12V输入，3.3V/500mA」的反序写法 → 判缺参。
这里钉住：
1. 正序字段写法（含 `=`/`：` 与 Vin/Vout）能解析出正确的电压；
2. 旧写法回归不变；
3. 「未指定」「直流」不再被当成未识别功能词；
4. 只写字段但没数值时不得硬编（v_in/v_out 保持 None）。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wishcast.parser import parse_wish  # noqa: E402
from wishcast.preflight import preflight  # noqa: E402


class TestFieldOrderVoltage(unittest.TestCase):
    def test_field_style_with_labels(self):
        # DeepSeek 首轮原话（一字未改）：内容全对，旧解析器判 needs_align
        text = ("板型 buck 降压，输入电压 12V，输出电压 3.3V，输出电流 500mA，"
                "接口无，功能为 12V 转 3.3V 直流降压供电。")
        s = parse_wish(text)
        self.assertEqual(s.power.input_voltage_v, 12.0)
        self.assertEqual(s.power.output_voltage_v, 3.3)
        self.assertEqual(s.power.output_current_a, 0.5)
        self.assertEqual(s.board_type, "buck")
        self.assertEqual(s.unknown_terms, [], "直流/接口/功能这类修饰与占位词不该算未知")

    def test_field_style_equals_and_unspecified(self):
        text = "板型=boost，输入电压=5V，输出电压=12V，输出电流=300mA，接口=未指定，功能=未指定。"
        s = parse_wish(text)
        self.assertEqual(s.board_type, "boost")
        self.assertEqual(s.power.input_voltage_v, 5.0)
        self.assertEqual(s.power.output_voltage_v, 12.0)
        self.assertEqual(s.power.output_current_a, 0.3)
        self.assertEqual(s.unknown_terms, [])

    def test_field_style_colon_and_english(self):
        s = parse_wish("输入：9V，输出：5V，输出电流 2A")
        self.assertEqual((s.power.input_voltage_v, s.power.output_voltage_v, s.power.output_current_a),
                         (9.0, 5.0, 2.0))
        s2 = parse_wish("Vin=12V Vout=3.3V")
        self.assertEqual((s2.power.input_voltage_v, s2.power.output_voltage_v), (12.0, 3.3))

    def test_field_style_full_sentence_is_ready(self):
        pf = preflight("板型=buck，输入电压=12V，输出电压=3.3V，输出电流=500mA，接口=未指定，功能=未指定。")
        self.assertEqual(pf["verdict"], "ready", pf["gaps"])

    def test_old_style_unchanged(self):
        for text, vin, vout, iout in [
            ("12V输入，3.3V/500mA稳压输出", 12.0, 3.3, 0.5),
            ("3.7V输入，5V/1A升压输出", 3.7, 5.0, 1.0),
            ("12V转5V，输出电流1A", 12.0, 5.0, 1.0),
        ]:
            s = parse_wish(text)
            self.assertEqual((s.power.input_voltage_v, s.power.output_voltage_v, s.power.output_current_a),
                             (vin, vout, iout), text)

    def test_wenya_output_does_not_turn_boost_into_buck(self):
        # 第三轮 t2a 原文：模型把 5V→12V 写成「稳压输出」，「稳压」在词表里归 buck，
        # 电压方向明确是升压 → 必须以电压关系为准判 boost
        pf = preflight("5V输入，12V/300mA稳压输出。")
        self.assertEqual(pf["verdict"], "ready")
        self.assertEqual(pf["parsed"]["board_type"], "boost")
        s = parse_wish("12V输入，3.3V/500mA稳压输出")
        self.assertEqual(s.board_type, "buck")  # 降压方向不变
        self.assertIn("buck", s.functions)

    def test_trailing_topology_wording_not_unknown(self):
        # 第二轮 t2b 原文：参数全对，只因句尾多写了「buck开关降压」被判 needs_align
        pf = preflight("12V输入，3.3V/500mA稳压输出，buck开关降压。")
        self.assertEqual(pf["verdict"], "ready", pf["parsed"]["unknown_terms"])

    def test_generic_switch_circuit_still_unknown(self):
        # 只认「开关降压/开关升压」整词，不泛化「开关」：真没认出的说法仍要被报出
        self.assertEqual(preflight("做个开关电路")["verdict"], "unsupported")

    def test_oled_display_alone_not_unknown(self):
        # 扩题 t1e：模型写「5V供电，I2C温湿度传感器，OLED显示，I2C接口」——参数全对，
        # 「OLED显示」里的「显示」只是通用词，不该被判未识别而降成 needs_align
        pf = preflight("5V供电，I2C温湿度传感器，OLED显示，I2C接口。")
        self.assertEqual(pf["verdict"], "ready", pf["parsed"]["unknown_terms"])
        self.assertEqual(pf["parsed"]["board_type"], "sensor_node")
        # 「只看显示」这种真没认出功能的仍不能被当成能做
        self.assertEqual(preflight("做个显示板")["verdict"], "unsupported")

    def test_oled_data_word_not_unknown(self):
        # Kimi k3 译出「5V供电的显示与传感器节点，I2C接口接温湿度传感器，OLED显示数据」：
        # 字段全对，「数据」只是通用宾语；但真没认出的「采集」仍要报
        pf = preflight("5V供电的显示与传感器节点，I2C接口接温湿度传感器，OLED显示数据。")
        self.assertEqual(pf["verdict"], "ready", pf["parsed"]["unknown_terms"])
        self.assertEqual(pf["parsed"]["board_type"], "sensor_node")
        self.assertTrue(any("蓝牙" in w for w in parse_wish("做个蓝牙采集板").unknown_terms))

    def test_collect_verb_not_unknown(self):
        # Kimi k3 同题第 3 种译法「I2C接口温湿度传感器采集数据」：采集是通用动词
        pf = preflight("5V供电，I2C接口温湿度传感器采集数据，OLED显示温湿度")
        self.assertEqual(pf["verdict"], "ready", pf["parsed"]["unknown_terms"])
        self.assertEqual(pf["parsed"]["board_type"], "sensor_node")
        # 「做个数据采集板」仍认不出功能，绝不因为通用词收了就变可做
        self.assertEqual(preflight("做个数据采集板")["verdict"], "unsupported")

    def test_connect_verb_not_unknown(self):
        # Kimi k3 另一轮译法「I2C 接口连接温湿度传感器」：「连接」只是接线动词
        pf = preflight("做一块 5V 供电的显示与传感器节点板，I2C 接口连接温湿度传感器，OLED 显示数据。")
        self.assertEqual(pf["verdict"], "ready", pf["parsed"]["unknown_terms"])
        # 真没认出的功能词（无线 / 蓝牙）仍要报
        self.assertTrue(any("无线" in w for w in parse_wish("做个无线连接板").unknown_terms))

    def test_timer_short_form_not_unknown(self):
        # 方舟 Coze 实测 t1c：模型写「555 定时呼吸灯，5V 供电，周期1秒」，参数全对，
        # 但「定时」不在词表（词表只有「定时器」）被报未知词→needs_align
        pf = preflight("555 定时呼吸灯，5V 供电，周期1秒。")
        self.assertEqual(pf["verdict"], "ready", pf["parsed"]["unknown_terms"])
        self.assertEqual(pf["parsed"]["board_type"], "timer_led")
        # 「定时」只是通用修饰，不能把没有 555 的需求认成 555 板
        self.assertNotEqual(parse_wish("做个定时插座").board_type, "timer_led")
        self.assertEqual(preflight("做个定时插座")["verdict"], "unsupported")

    def test_no_number_means_none_not_guessed(self):
        s = parse_wish("输入电压和输出电压都待定")
        self.assertIsNone(s.power.input_voltage_v)
        self.assertIsNone(s.power.output_voltage_v)

    def test_current_output_does_not_become_voltage(self):
        # 「输出电流 500mA」不得被「输出…V」正则误抓成输出电压
        s = parse_wish("输入 12V，输出电流 500mA")
        self.assertEqual(s.power.input_voltage_v, 12.0)
        self.assertIsNone(s.power.output_voltage_v)
        self.assertEqual(s.power.output_current_a, 0.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)

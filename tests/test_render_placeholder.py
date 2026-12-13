# -*- coding: utf-8 -*-
"""占位符检查不能把「数据里的百分号」当成占位符。

2026-12-08 23:00 事故：器件选型理由里写了 "I2C 数字温湿度，精度 ±2%RH"，
`_render_pcb_js` 原来在**渲染产物**上扫 `%[A-Z][A-Z0-9_]*%?`（末尾 `%?` 是可选的），
于是把 `%RH` 判成未替换的占位符，抛出「JS 模板占位符未替换：['%RH']」，
凡带 I2C 温湿度传感器的板型 artifacts 全为 null——一句"精度 ±2%RH"让整块板子出不来。

这个测试钉住两件事：
  1. 数据里合法出现的百分号（%RH、%vol、%LEL……）不误报；
  2. 模板里真的少给实参 / 真的没替换，仍然必须报错（不能为了不误报而放宽到失效）。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import BackendError, _render_pcb_js  # noqa: E402


class TestRenderPlaceholder(unittest.TestCase):
    def test_data_percent_is_not_treated_as_placeholder(self):
        """数据里的 %RH 原样保留，不报错。"""
        tpl = "const cfg = %CFG%;"
        out = _render_pcb_js(tpl, {"%CFG%": '{"reason":"I2C 温湿度，精度 ±2%RH"}'})
        self.assertIn("±2%RH", out)
        self.assertNotIn("%CFG%", out)

    def test_unknown_placeholder_still_raises(self):
        """模板里有占位符但没给实参 → 必须报错。"""
        with self.assertRaises(BackendError):
            _render_pcb_js("a = %CFG%; b = %MISSING%;", {"%CFG%": "1"})

    def test_empty_subs_raises(self):
        with self.assertRaises(BackendError):
            _render_pcb_js("a = %CFG%;", {})

    def test_lowercase_percent_not_matched(self):
        """小写不是占位符约定，不该被当占位符（%rh / 50% 都属于数据）。"""
        out = _render_pcb_js("a = %CFG%;", {"%CFG%": '"湿度 50% 上下，min 20%rh"'})
        self.assertIn("50%", out)
        self.assertIn("20%rh", out)


if __name__ == "__main__":
    unittest.main()

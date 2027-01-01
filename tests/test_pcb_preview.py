# -*- coding: utf-8 -*-
"""板图预览抓取单测：python -m unittest tests.test_pcb_preview

不启动 EDA：用假 invoke 返回 base64 PNG / 异常，验证落盘与失败兜底（失败只记原因，不抛）。
"""
from __future__ import annotations

import base64
import shutil
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import LcedaBackend  # noqa: E402

_WORK = ROOT / "out" / "pcb_preview_ut"
_PNG = b"\x89PNG\r\n\x1a\n" + b"fake-png-payload" * 4


class TestCapturePreview(unittest.TestCase):
    def setUp(self):
        self.dir = _WORK / "case"
        if self.dir.exists():
            shutil.rmtree(self.dir)
        self.dir.mkdir(parents=True)
        self.be = LcedaBackend(exe="dummy-lceda-pro")

    def _fake_invoke(self, result=None, exc=None, seen=None):
        def invoke(sid, code, timeout=120):
            if seen is not None:
                seen.append((sid, code, timeout))
            if exc is not None:
                raise exc
            return result
        self.be.invoke = invoke  # type: ignore[assignment]

    def test_success_writes_png_and_strips_b64(self):
        seen = []
        self._fake_invoke({"b64": base64.b64encode(_PNG).decode("ascii"),
                           "size": len(_PNG), "type": "image/png"}, seen=seen)
        res = self.be._capture_pcb_preview("sid-1", "proj-uuid-1", self.dir)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["file"], "board_preview.png")
        self.assertEqual(res["bytes"], len(_PNG))
        self.assertIn("ms", res)
        self.assertNotIn("b64", res)
        self.assertEqual((self.dir / "board_preview.png").read_bytes(), _PNG)
        sid, code, timeout = seen[0]
        self.assertEqual(sid, "sid-1")
        self.assertGreaterEqual(timeout, 30)
        self.assertIn('"proj-uuid-1"', code)
        self.assertNotIn("%PROJECT%", code)
        self.assertIn("getCurrentRenderedAreaImage", code)
        self.assertIn("zoomToAllPrimitives", code)

    def test_non_png_payload_rejected(self):
        self._fake_invoke({"b64": base64.b64encode(b"not a png").decode("ascii")})
        res = self.be._capture_pcb_preview("sid", "p", self.dir)
        self.assertFalse(res["ok"])
        self.assertIn("不是 PNG", res["error"])
        self.assertFalse((self.dir / "board_preview.png").exists())

    def test_empty_b64_reports_js_error(self):
        self._fake_invoke({"error": "工程里找不到 PCB 文档"})
        res = self.be._capture_pcb_preview("sid", "p", self.dir)
        self.assertFalse(res["ok"])
        self.assertIn("找不到 PCB", res["error"])

    def test_invoke_exception_is_contained(self):
        self._fake_invoke(exc=RuntimeError("invoke 超时"))
        res = self.be._capture_pcb_preview("sid", "p", self.dir)
        self.assertFalse(res["ok"])
        self.assertIn("RuntimeError", res["error"])
        self.assertIn("ms", res)

    def test_missing_project_uuid(self):
        self._fake_invoke({"b64": "x"})
        res = self.be._capture_pcb_preview("sid", None, self.dir)
        self.assertFalse(res["ok"])
        self.assertIn("工程 UUID", res["error"])

    def test_bad_base64(self):
        self._fake_invoke({"b64": "!!!not-base64!!!"})
        res = self.be._capture_pcb_preview("sid", "p", self.dir)
        self.assertFalse(res["ok"])
        self.assertIn("解码失败", res["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

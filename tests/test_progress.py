# -*- coding: utf-8 -*-
"""长任务进度输出（问题清单 E8：PCB 阶段 3~176 秒全程无输出，看着像卡死）。

两条约束：
- 进度一律走 **stderr**：`--json` 时 stdout 必须仍然只有一个 JSON 对象，机器调用方
  不会因为多了一行中文而解析失败；
- 阻塞调用期间要有心跳（每 N 秒报已用时间），否则"3 分钟没动静"还是分不清慢还是死。
"""
import io
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import LcedaBackend, _heartbeat, _progress  # noqa: E402


class TestProgressHelpers(unittest.TestCase):
    def test_progress_goes_to_stderr_only(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            _progress("原理图阶段开始")
        self.assertEqual(out.getvalue(), "", "stdout 必须干净（--json 会解析它）")
        self.assertIn("原理图阶段开始", err.getvalue())

    def test_progress_never_raises(self):
        # 进度写不出去不许把生成流程带崩
        broken = mock.Mock()
        broken.write.side_effect = OSError("closed")
        with mock.patch("sys.stderr", broken):
            _progress("x")  # 不抛即通过

    def test_heartbeat_emits_periodically_and_stops(self):
        err = io.StringIO()
        with redirect_stderr(err):
            with _heartbeat("PCB 阶段", interval=0.05):
                time.sleep(0.28)
        txt = err.getvalue()
        self.assertGreaterEqual(txt.count("PCB 阶段进行中"), 2, txt)
        self.assertIn("已", txt)

    def test_heartbeat_stops_after_exit(self):
        err = io.StringIO()
        with redirect_stderr(err):
            with _heartbeat("测试", interval=0.03):
                pass
            time.sleep(0.12)
        self.assertEqual(err.getvalue().count("进行中"), 0,
                         "退出后不许还继续打印")


class TestLcedaGenerateProgress(unittest.TestCase):
    """用假的后端方法跑一遍 generate，钉住"阶段开始/结束"确实有输出。"""

    def _backend(self, invoke_result):
        be = LcedaBackend(exe="dummy")
        be.available = lambda: (True, "ok")
        be.open_session = lambda headless=True: "sid-1"
        be.close_session = lambda sid: None
        be.invoke = lambda sid, code, timeout=120: invoke_result
        return be

    def _spec_bom(self):
        spec = SimpleNamespace(title="测试板", board_type="timer_led", constraints={})
        bom = [{
            "idx": 1, "ref": "R1", "value": "10k", "part": "10k 电阻",
            "package": "0402", "qty": 1, "unit_price": 0.01,
            "kind": "resistor", "reason": "", "purpose": "",
            "lcsc": "C25804",
        }]
        return spec, bom

    def test_schematic_progress_lines(self):
        be = self._backend({"steps": [], "placed": []})
        spec, bom = self._spec_bom()
        err = io.StringIO()
        with tempfile.TemporaryDirectory(prefix="wc_progress_") as td, \
                mock.patch("wishcast.backends.time.sleep", lambda s: None), \
                redirect_stderr(err):
            be.generate(spec, bom, Path(td))
        txt = err.getvalue()
        self.assertIn("正在打开 EDA 无界面会话", txt)
        self.assertIn("原理图阶段", txt)
        self.assertIn("原理图阶段结束", txt)

    def test_pcb_progress_lines(self):
        be = self._backend({"steps": [], "placed": [],
                            "projectUuid": "p-1", "schematicUuid": "s-1"})
        be._run_pcb_stage = lambda *a, **k: {"verdict": "PASS"}
        spec, bom = self._spec_bom()
        err = io.StringIO()
        with tempfile.TemporaryDirectory(prefix="wc_progress_") as td, \
                mock.patch("wishcast.backends.time.sleep", lambda s: None), \
                redirect_stderr(err):
            be.generate(spec, bom, Path(td), pcb=True)
        txt = err.getvalue()
        self.assertIn("PCB 阶段开始", txt)
        self.assertIn("PCB 阶段结束", txt)
        self.assertIn("verdict=PASS", txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)

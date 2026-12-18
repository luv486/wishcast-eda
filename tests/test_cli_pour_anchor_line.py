"""CLI 覆铜锚点输出：底铜没有 GND 连接点时补了缝合过孔必须当场说，没补成也要说。

背景（2026-12-18 boost_v3/v7 缺面根因）：底铜无 GND 焊盘/走线/过孔 → 整片铜是孤岛，
`preserveSilos=false` 把它当死铜删光 → 只灌出顶层一面。修法是灌铜前打一个 GND 缝合过孔
当锚点（v3 原型验证：打孔后两面 [1,2]、DRC 0 条）。这里钉住 CLI 的措辞：
补了要说清落点与净空，没补成要如实说，正常板（已有 GND 过孔/底层 GND）不许印。
"""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

WISH = "5V输入转12V输出，输出电流1A的升压模块"


class TestPourAnchorLine(unittest.TestCase):
    def _run(self, pour: dict):
        from wishcast import cli as climod

        class FakeLceda:
            def available(self):
                return True, "ok"

            def generate(self, *a, **k):
                return {"backend": "lceda", "simulated": False,
                        "project_uuid": "proj-fake",
                        "pcb": {"verdict": "PASS", "pour": pour,
                                "outline": {"sizeMm": ["20.07", "18.37"]},
                                "quality": {"grade": "OK", "reasons": [],
                                            "detail": {"viaCount": 5, "traceLenMm": 80.0}}}}

        orig = climod.LcedaBackend
        climod.LcedaBackend = FakeLceda
        td = tempfile.TemporaryDirectory(prefix="wc_anchor_")
        self.addCleanup(td.cleanup)
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = climod.main([WISH, "--backend", "lceda", "--out", td.name])
        finally:
            climod.LcedaBackend = orig
        return code, buf.getvalue()

    def test_placed_prints_spot_and_clearance(self):
        _, out = self._run({
            "pouredCount": 2, "pouredLayers": [1, 2], "rolled_back": False,
            "anchor": {"needed": True, "placed": True, "layersMissing": [2],
                       "spot": {"x": 958.05, "y": -163.18}, "clear": 120.97,
                       "viaId": "f81362d8ec465e70"},
        })
        self.assertIn("GND 覆铜 2/2 面（2 块）", out)
        self.assertIn("覆铜锚点：底铜无 GND 连接点", out)
        self.assertIn("(958.05, -163.18)", out)
        self.assertIn("GND 缝合过孔", out)
        self.assertIn("120.97mil", out)

    def test_needed_but_not_placed_is_reported(self):
        _, out = self._run({
            "pouredCount": 1, "pouredLayers": [1], "rolled_back": False,
            "anchor": {"needed": True, "placed": False, "layersMissing": [2],
                       "bestClear": 8.5, "why": "no-room"},
        })
        self.assertIn("未补缝合孔", out)
        self.assertIn("8.5mil", out)
        self.assertIn("no-room", out)
        self.assertNotIn("已在 (", out)

    def test_normal_board_prints_nothing_about_anchor(self):
        _, out = self._run({
            "pouredCount": 2, "pouredLayers": [1, 2], "rolled_back": False,
            "anchor": {"needed": False, "placed": False, "why": "all-layers-have-gnd", "gndVia": 2},
        })
        self.assertNotIn("覆铜锚点", out)
        self.assertIn("GND 覆铜 2/2 面", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)

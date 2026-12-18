"""CLI 尺寸守门输出：没有同类基线时必须明说「未启用」，不能什么都不印。

背景（2026-12-18 反复跑）：升压 7 跑 / 24V 降压 4 跑都还没有同类基线，
`pcb_size_gate` 落盘是 null —— 守门整个没起作用。改前这种情况一行不印，
看报告的人会以为板框是「守出来的」；其实同需求的板框面积能差 20~30%。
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


class TestSizeGateLine(unittest.TestCase):
    def _run(self, pcb: dict):
        from wishcast import cli as climod

        class FakeLceda:
            def available(self):
                return True, "ok"

            def generate(self, *a, **k):
                return {"backend": "lceda", "simulated": False,
                        "project_uuid": "proj-fake", "pcb": pcb}

        orig = climod.LcedaBackend
        climod.LcedaBackend = FakeLceda
        td = tempfile.TemporaryDirectory(prefix="wc_sg_")
        self.addCleanup(td.cleanup)
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = climod.main([WISH, "--backend", "lceda", "--out", td.name])
        finally:
            climod.LcedaBackend = orig
        return code, buf.getvalue()

    def test_no_baseline_prints_not_enabled(self):
        _, out = self._run({
            "verdict": "PASS",
            "outline": {"sizeMm": ["23.69", "14.35"]},
            "quality": {"grade": "OK", "reasons": [], "detail": {"viaCount": 5, "traceLenMm": 70.0}},
        })
        self.assertIn("尺寸守门 未启用", out)
        self.assertIn("23.69×14.35", out)
        self.assertNotIn("尺寸守门 目标", out)

    def test_gate_present_still_prints_target(self):
        _, out = self._run({
            "verdict": "PASS",
            "outline": {"sizeMm": ["33.13", "32.63"]},
            "quality": {"grade": "OK", "reasons": [], "detail": {"areaMm2": 1081.0}},
            "sizeGate": [{
                "target": ["33.13", "32.89"], "tolPct": 4, "hit": True,
                "chosen": "hit", "basis": "median", "run": "ds1_v16", "n": 8,
                "tries": [{"sizeMm": ["33.13", "32.63"], "hit": True, "devPct": [0, -0.8]}],
            }],
        })
        self.assertIn("尺寸守门 目标 33.13×32.89mm", out)
        self.assertNotIn("尺寸守门 未启用", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)

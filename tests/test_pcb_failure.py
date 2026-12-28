"""失败也出产物（P1-5）单测：最接近成功的一版 + 完整诊断。

python -m unittest tests.test_pcb_failure
覆盖：导出文件核实 / 无可用轮次如实说 / error 带 blockers+suggestions /
      slot hazard 建议 / 自测强制失败标记 / 交付仍是 DEFECT exit 1 / 模板占位符。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

# 一键验收（wishcast/accept.py）按 `python tests/xxx.py` 直接跑，不带仓库根到 sys.path；
# 这里自己补上，否则 L0 会报 ModuleNotFoundError: No module named 'wishcast'。
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import (_PCB_STAGE_JS, _finalize_pcb_failure,
                               _render_pcb_js)  # noqa: E402
from wishcast.delivery import judge  # noqa: E402

_SUBS = {
    "%PROJECT%": '"x"', "%PROJNAME%": '"x"', "%TITLE%": '"x"', "%OUTDIR%": '"x"',
    "%SCH%": '"x"', "%BUDGET_MS%": "120000", "%COPPER_LAYERS%": "2",
    "%MAX_ROUNDS%": "3", "%DECOUPLING_PAIRS%": "[]", "%MAX_SIZE_MM%": "null",
    "%SIZE_GATE%": "null", "%DEV_FORCE_DRC_FAIL%": "false",
}


def _res(**kw):
    base = {
        "verdict": "FAILED",
        "error": "重试 2 轮布局（板框 30×20 mm）× 线宽阶梯仍未通过 DRC：最后一轮各档 → std-grid 8条/剩错1",
        "drcVerified": True,
        "drcBlockers": [
            {"round": 2, "profile": "std-grid", "obj": "Clearance Error",
             "obj1": "(VIN) U1-1", "obj2": "(GND) C1-2",
             "minDistance": 3.2, "shouldBe": 6, "layer": 1, "pos": [10, 20]},
            {"round": 1, "profile": "relaxed", "obj": "Clearance Error",
             "obj1": "(SW) L1-2", "obj2": "(VOUT) D1-1",
             "minDistance": 4.5, "shouldBe": 6, "layer": 1, "pos": [30, 40]},
        ],
        "drcBlockersWithPour": [
            {"round": 2, "profile": "std-grid", "obj": "Copper Region to Track",
             "obj1": "(GND) copper", "obj2": "(VIN) track", "minDistance": 2, "shouldBe": 6},
        ],
        "slotHazards": [{"pad": "J1-1", "x": 100, "y": 200}],
        "slotTrappedPads": [{"ref": "J1", "pad": 1, "distMil": 8}],
        "slotEscapeBlocked": [{"net": "VIN", "pad": 1, "atMil": 10, "distMil": 4}],
        "layoutAttempts": [
            {"round": 1, "verdict": "FAILED", "sizeMm": ["30.0", "20.0"], "bestErrors": 2},
            {"round": 2, "verdict": "FAILED", "sizeMm": ["31.0", "20.5"], "bestErrors": 1},
        ],
        "bestEffort": {"available": True, "round": 2, "profile": "std-grid",
                       "errCount": 1, "routed": "8/8", "sizeMm": ["31.0", "20.5"]},
    }
    base.update(kw)
    return base


def _mfg(tmp: str, files=("gerber.zip", "bom.xlsx", "pnp.xlsx")) -> Path:
    mfg = Path(tmp) / "manufacturing"
    (mfg / "best_effort").mkdir(parents=True, exist_ok=True)
    for name in files:
        (mfg / "best_effort" / name).write_bytes(b"x" * 100)
    return mfg


class TestPcbFailureArtifacts(unittest.TestCase):
    def test_best_effort_files_are_verified_and_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            mfg = _mfg(tmp)
            res = _finalize_pcb_failure(_res(), Path(tmp), mfg)
            be = res["bestEffort"]
            self.assertTrue(be["available"])
            self.assertEqual(be["file_count"], 3)
            self.assertEqual([f["name"] for f in be["files"]], ["gerber.zip", "bom.xlsx", "pnp.xlsx"])
            self.assertTrue(all(f["bytes"] == 100 for f in be["files"]))
            self.assertTrue(Path(be["dir"]).is_dir())
            self.assertIn("最接近成功的一版", res["error"])
            self.assertIn("DRC 剩 1 条", res["error"])
            self.assertIn("仅排查用，不可投板", res["error"])
            self.assertIn("(VIN) U1-1", res["error"])
            self.assertIn("建议：", res["error"])
            diag = json.loads((Path(tmp) / "pcb_failure.json").read_text(encoding="utf-8"))
            self.assertEqual(diag["kind"], "pcb_failure_diag")
            self.assertEqual(diag["verdict"], "FAILED")
            self.assertEqual(len(diag["blockers"]), 2)
            self.assertEqual(len(diag["blockers_with_pour"]), 1)
            self.assertEqual(len(diag["slot_hazards"]), 1)
            self.assertEqual(len(diag["layout_attempts"]), 2)
            self.assertTrue(any("定位槽" in s for s in diag["suggestions"]))
            self.assertTrue(any("pcb-rounds" in s for s in diag["suggestions"]))
            self.assertEqual(diag["best_effort"]["file_count"], 3)

    def test_no_exportable_board_is_honest(self):
        with tempfile.TemporaryDirectory() as tmp:
            mfg = _mfg(tmp, files=())
            res = _finalize_pcb_failure(
                _res(bestEffort={"available": False, "reason": "所有轮次布线都未完成"}),
                Path(tmp), mfg)
            self.assertFalse(res["bestEffort"]["available"])
            self.assertIsNone(res["bestEffort"]["dir"])
            self.assertIn("未能导出最接近板图", res["error"])
            self.assertIn("所有轮次布线都未完成", res["error"])
            diag = json.loads((Path(tmp) / "pcb_failure.json").read_text(encoding="utf-8"))
            self.assertFalse(diag["best_effort"]["available"])
            self.assertEqual(len(diag["blockers"]), 2)

    def test_forced_fail_is_marked_self_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            mfg = _mfg(tmp)
            res = _finalize_pcb_failure(_res(forcedFailForTest=True), Path(tmp), mfg)
            self.assertTrue(res["failureDiag"]["forcedFailForTest"])
            self.assertTrue(res["error"].startswith("[SELF-TEST 强制失败注入]"))
            self.assertIn("最接近成功的一版", res["error"])

    def test_enriched_failure_still_defect_exit1(self):
        with tempfile.TemporaryDirectory() as tmp:
            mfg = _mfg(tmp)
            res = _finalize_pcb_failure(_res(), Path(tmp), mfg)
            dv = judge({"summary": {"verdict": "PASS", "passed": 3, "total": 3, "errors": 0}},
                       {"pcb": res})
            self.assertEqual(dv["state"], "DEFECT")
            self.assertEqual(dv["exit"], 1)
            self.assertEqual(dv["blocking"][0]["kind"], "pcb_failed")
            self.assertIn("最接近成功的一版", dv["blocking"][0]["text"])

    def test_render_supports_dev_flag_placeholder(self):
        code = _render_pcb_js(_PCB_STAGE_JS, dict(_SUBS))
        self.assertNotIn("%DEV_FORCE_DRC_FAIL%", code)
        self.assertIn("const DEV_FORCE_DRC_FAIL = false;", code)


if __name__ == "__main__":
    unittest.main()

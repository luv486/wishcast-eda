"""质量门单测：把「过了但降了档」判准，且不许乱判。

为什么需要这道门：2026-12-12 DS1 五跑里，四跑 std-grid 档 100% 落在标准线宽，
一跑退到 completion 兜底档（37.4% 是引擎默认的 9.54/8.82mil、耗时 3.4 倍）。
report 上两块都是 PASS，报价和返修率不是一回事。

这组测试钉三件事：
1. **该降的降**：退到非首选档、或超一成走线不在标准网格 → DEGRADED
2. **不该降的不降**：全标准档、边界 10.0%、只是多试了几档 → 一律 OK
   （`widthAttempts > 1` 是过程不是结果：首档 2 条错、同档重布过了，板子没降级）
3. **读不到就不判**：字段缺失时既不臆造合格也不臆造不合格
   —— 比判错更糟的是把「没查」伪装成「合格」

最后一段用 out/ds1_v13..v17 的真实数据回放，断言只有 v14 被判降级。
那些目录不进 git（out/ 被忽略），CI 上没有就跳过，不算失败。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import _OFF_GRID_MAX_PCT, _apply_quality_gate  # noqa: E402
from wishcast.cli import _quality_reason_text  # noqa: E402


def _res(profile="std-grid", rows=None, attempts=None, verdict="PASS", quality=None):
    r = {
        "verdict": verdict,
        "widthClasses": {"profile": profile} if profile else {},
        "widthGrid": {"rows": rows} if rows else {},
        "widthAttempts": attempts or [],
    }
    if quality is not None:
        r["quality"] = quality
    return r


def _row(mil, pct, on):
    return {"mil": mil, "pct": pct, "onGrid": on, "segs": 1, "lenMm": pct}


class TestShouldDegrade(unittest.TestCase):
    def test_fallback_profile(self):
        r = _apply_quality_gate(_res(profile="completion"))
        self.assertEqual(r["quality"]["grade"], "DEGRADED")
        self.assertIn("profile_downgraded", r["quality"]["reasons"])
        self.assertEqual(r["quality"]["detail"]["profile"], "completion")

    def test_off_grid_majority(self):
        rows = [_row(10, 62.6, True), _row(9.54, 19.5, False), _row(8.82, 17.9, False)]
        r = _apply_quality_gate(_res(rows=rows))
        self.assertEqual(r["quality"]["grade"], "DEGRADED")
        self.assertIn("off_grid_width", r["quality"]["reasons"])
        self.assertEqual(r["quality"]["detail"]["offGridPct"], 37.4)

    def test_both_reasons_keep_order(self):
        """v14 的真实组合：两条原因都要在，且不掺进「试了几档」这种过程项。"""
        rows = [_row(10, 62.6, True), _row(9.54, 19.5, False), _row(8.82, 17.9, False)]
        atts = [{"profile": p} for p in
                ("std-grid", "relaxed", "engine-default", "relaxed+escape", "completion")]
        r = _apply_quality_gate(_res(profile="completion", rows=rows, attempts=atts))
        self.assertEqual(r["quality"]["reasons"], ["profile_downgraded", "off_grid_width"])
        self.assertEqual(r["quality"]["detail"]["widthAttempts"], 5)

    def test_just_over_threshold(self):
        rows = [_row(10, 90 - _OFF_GRID_MAX_PCT - 0.1, True), _row(9.54, _OFF_GRID_MAX_PCT + 0.1, False)]
        r = _apply_quality_gate(_res(rows=rows))
        self.assertEqual(r["quality"]["grade"], "DEGRADED")


class TestShouldNotDegrade(unittest.TestCase):
    def test_all_standard(self):
        rows = [_row(20, 29.9, True), _row(15, 1.1, True), _row(10, 68.9, True)]
        r = _apply_quality_gate(_res(rows=rows))
        self.assertEqual(r["quality"]["grade"], "OK")
        self.assertEqual(r["quality"]["reasons"], [])
        self.assertEqual(r["quality"]["detail"]["onGridPct"], 99.9)

    def test_boundary_exactly_ten_percent(self):
        """阈值是「超过 10%」才降；正好 10% 不降 —— 边界写死在测试里，防止有人手抖改成 >=。"""
        rows = [_row(10, 90.0, True), _row(9.54, 10.0, False)]
        r = _apply_quality_gate(_res(rows=rows))
        self.assertEqual(r["quality"]["grade"], "OK")

    def test_multi_attempt_is_process_not_quality(self):
        """走了两档但最终 std-grid 且网格全命中：板子没降级，只是过程曲折。"""
        atts = [{"profile": "std-grid"}, {"profile": "std-grid"}]
        r = _apply_quality_gate(_res(attempts=atts))
        self.assertEqual(r["quality"]["grade"], "OK")
        self.assertEqual(r["quality"]["detail"]["widthAttempts"], 2)

    def test_failed_is_not_graded(self):
        """失败板不记 DEGRADED：否则「差一点就成」和「根本没通过」会混。"""
        r = _apply_quality_gate(_res(profile="completion", verdict="FAILED"))
        self.assertNotIn("quality", r)


class TestMissingEvidence(unittest.TestCase):
    def test_no_fields_no_verdict(self):
        """什么字段都没有：不写 quality。不臆造合格。"""
        r = _apply_quality_gate({"verdict": "PASS"})
        self.assertNotIn("quality", r)

    def test_unknown_profile_ignored(self):
        """profile 读不到（None）就只按网格判，不因为「没读到」判降级。"""
        rows = [_row(10, 100.0, True)]
        r = _apply_quality_gate(_res(profile=None, rows=rows))
        self.assertEqual(r["quality"]["grade"], "OK")

    def test_existing_degraded_is_merged(self):
        """覆铜缺面已经标了 DEGRADED，再加一条原因，不能把原来的冲掉。"""
        old = {"grade": "DEGRADED", "reasons": ["pour_incomplete"], "detail": {"want": 2, "got": 1}}
        r = _apply_quality_gate(_res(profile="completion", quality=old))
        self.assertEqual(r["quality"]["reasons"], ["pour_incomplete", "profile_downgraded"])
        self.assertEqual(r["quality"]["detail"]["got"], 1)
        self.assertEqual(r["quality"]["detail"]["profile"], "completion")

    def test_reason_text_never_swallows(self):
        """人话翻译遇到不认识的 reason 要原样印，不能变成空串。"""
        self.assertEqual(_quality_reason_text({"reasons": ["mystery"]}), "mystery")
        self.assertIn("completion", _quality_reason_text(
            {"reasons": ["profile_downgraded"], "detail": {"profile": "completion"}}))


class TestRealRunsReplay(unittest.TestCase):
    """拿 v13..v17 的真实产物回放：只有退兜底档的 v14 该被判降级。

    这是这条门唯一的「不是我自己编的数据」的证据 —— 单测里手写的 rows 再漂亮，
    也证明不了它对真实产物成立。
    """

    def test_five_runs(self):
        expect = {13: "OK", 14: "DEGRADED", 15: "OK", 16: "OK", 17: "OK"}
        seen = 0
        for v, want in expect.items():
            p = ROOT / "out" / f"ds1_v{v}" / "eda_project.json"
            if not p.exists():
                continue
            seen += 1
            with self.subTest(run=f"v{v}"):
                d = json.loads(p.read_text(encoding="utf-8"))
                r = _apply_quality_gate({
                    "verdict": d.get("pcb_verdict"),
                    "widthClasses": d.get("pcb_width_classes"),
                    "widthGrid": d.get("pcb_width_grid"),
                    "widthAttempts": d.get("pcb_width_attempts"),
                })
                self.assertEqual(r["quality"]["grade"], want)
        if not seen:
            self.skipTest("out/ds1_v13..v17 不在本机（out/ 不进 git）")

    def test_downgraded_run_names_its_reasons(self):
        p = ROOT / "out" / "ds1_v14" / "eda_project.json"
        if not p.exists():
            self.skipTest("out/ds1_v14 不在本机")
        d = json.loads(p.read_text(encoding="utf-8"))
        r = _apply_quality_gate({
            "verdict": d.get("pcb_verdict"),
            "widthClasses": d.get("pcb_width_classes"),
            "widthGrid": d.get("pcb_width_grid"),
            "widthAttempts": d.get("pcb_width_attempts"),
        })
        txt = _quality_reason_text(r["quality"])
        self.assertIn("completion", txt)
        self.assertIn("37.4%", txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)

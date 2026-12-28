"""工程包自检单测：交付的 .epro2 里原理图与 PCB 域真的在、数字对得上。

为什么需要它：2026-12-28 用户报「嘉立创历史文件只有原理图没有板子」。查证结论是
云工程与导出的工程包都有 PCB（EDA 工程历史按文档保存，列表里多是原理图记录），
但这次暴露了一个真口子：PCB 阶段报 PASS、工程包里 PCB 是空的/没导出来，报告照样
能写 READY。这组测试钉住自检的三态与降级规矩：

1. **对得上才 True**：有 PCB 域且有内容；器件数相等、丝印数不少、原理图有器件记录
2. **对不上判 False**：没 PCB 域、PCB 空文档、器件少/多、丝印少、原理图无器件
3. **没读成判 None**：工程包不存在/读不了/格式坏 —— 不许当好板判死，也不许当通过
4. **落 verdict**：ok=False 把 PASS 降 FAILED 并留 verdictBeforeArchiveCheck；
   ok=True/None 不动 verdict
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.archive_check import (apply_archive_verdict, archive_expected,  # noqa: E402
                                     inspect_project_archive, judge_project_archive,
                                     verify_project_archive)


def _write_epro2(path: Path, pcb_docs=1, comps=10, vias=2, strings=12, prims=3,
                 sch_docs=1, sch_comps=22, sch_wires=4, pcb_content=True) -> Path:
    lines = ['{"type":"HEADER"}||{"v":"x"}|']
    for _ in range(sch_docs):
        lines.append('{"type":"DOCHEAD"}||{"docType":"SCH_PAGE"}|')
        for _ in range(sch_comps):
            lines.append('{"type":"COMPONENT","ticket":1,"id":"s"}||{"x":1}|')
        for _ in range(sch_wires):
            lines.append('{"type":"WIRE","ticket":1,"id":"w"}||{"x":1}|')
    for _ in range(pcb_docs):
        lines.append('{"type":"DOCHEAD"}||{"docType":"PCB"}|')
        if pcb_content:
            for _ in range(comps):
                lines.append('{"type":"COMPONENT","ticket":2,"id":"p"}||{"x":1}|')
            for _ in range(vias):
                lines.append('{"type":"VIA","ticket":2,"id":"v"}||{"x":1}|')
            for _ in range(strings):
                lines.append('{"type":"STRING","ticket":2,"id":"t"}||{"x":1}|')
            for _ in range(prims):
                lines.append('{"type":"PRIMITIVE","ticket":2,"id":"r"}||{"x":1}|')
    epru = "\n".join(lines) + "\n"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("project2.json", json.dumps({"title": "t"}))
        z.writestr("demo.epru", epru)
    return path


def _expected(pcb_components=10, pcb_strings=12, sch_components=10):
    e = {"pcb_components": pcb_components, "pcb_strings": pcb_strings}
    if sch_components:
        e["sch_components"] = sch_components
    return e


class TestInspect(unittest.TestCase):
    def test_counts_pcb_and_sch(self):
        with tempfile.TemporaryDirectory() as td:
            p = _write_epro2(Path(td) / "a.epro2", comps=10, strings=12, vias=4, prims=5)
            d = inspect_project_archive(p)
            self.assertTrue(d["exists"])
            self.assertEqual(d["pcb_docs"], 1)
            self.assertEqual(d["sch_docs"], 1)
            self.assertEqual(d["pcb_components"], 10)
            self.assertEqual(d["pcb_strings"], 12)
            self.assertEqual(d["pcb_vias"], 4)
            self.assertEqual(d["pcb_primitives"], 5)
            self.assertGreater(d["pcb_content"], 0)
            self.assertEqual(d["sch_components"], 22)
            self.assertEqual(d["sch_wires"], 4)

    def test_missing_file_is_error_not_crash(self):
        d = inspect_project_archive(Path(tempfile.gettempdir()) / "no_such_wishcast.epro2")
        self.assertFalse(d["exists"])
        self.assertIn("不存在", d["error"])

    def test_bad_zip_is_error_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.epro2"
            p.write_bytes(b"not a zip at all")
            d = inspect_project_archive(p)
            self.assertTrue(d["exists"])
            # 非 zip 当纯文本读：没有记录 → 0 文档；不抛异常
            self.assertEqual(d["pcb_docs"], 0)

    def test_empty_pcb_document_counts(self):
        with tempfile.TemporaryDirectory() as td:
            p = _write_epro2(Path(td) / "empty.epro2", pcb_content=False)
            d = inspect_project_archive(p)
            self.assertEqual(d["pcb_docs"], 1)
            self.assertEqual(d["pcb_content"], 0)


class TestJudge(unittest.TestCase):
    def _inspect(self, **kw):
        with tempfile.TemporaryDirectory() as td:
            p = _write_epro2(Path(td) / "a.epro2", **kw)
            return inspect_project_archive(p)

    def test_all_match_is_true(self):
        r = judge_project_archive(_expected(), self._inspect())
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["issues"], [])

    def test_no_pcb_domain_is_false(self):
        r = judge_project_archive(_expected(), self._inspect(pcb_docs=0))
        self.assertFalse(r["ok"])
        self.assertTrue(any("PCB 文档域" in x for x in r["issues"]))

    def test_empty_pcb_is_false(self):
        r = judge_project_archive(_expected(), self._inspect(pcb_content=False))
        self.assertFalse(r["ok"])
        self.assertTrue(any("空" in x for x in r["issues"]))

    def test_component_mismatch_is_false(self):
        r = judge_project_archive(_expected(pcb_components=10), self._inspect(comps=9))
        self.assertFalse(r["ok"])
        self.assertTrue(any("器件数对不上" in x and "10" in x and "9" in x for x in r["issues"]))

    def test_extra_component_also_false(self):
        r = judge_project_archive(_expected(pcb_components=10), self._inspect(comps=11))
        self.assertFalse(r["ok"])

    def test_silk_short_is_false(self):
        r = judge_project_archive(_expected(pcb_strings=12), self._inspect(strings=8))
        self.assertFalse(r["ok"])
        self.assertTrue(any("丝印文字少了" in x for x in r["issues"]))

    def test_silk_more_is_ok(self):
        r = judge_project_archive(_expected(pcb_strings=12), self._inspect(strings=13))
        self.assertTrue(r["ok"], r)

    def test_missing_sch_components_is_false(self):
        r = judge_project_archive(_expected(sch_components=10), self._inspect(sch_comps=0))
        self.assertFalse(r["ok"])
        self.assertTrue(any("原理图" in x for x in r["issues"]))

    def test_no_expected_but_archive_ok_is_true(self):
        r = judge_project_archive({}, self._inspect())
        self.assertTrue(r["ok"], r)

    def test_missing_archive_is_none(self):
        d = inspect_project_archive(Path(tempfile.gettempdir()) / "no_such_wishcast2.epro2")
        r = judge_project_archive(_expected(), d)
        self.assertIsNone(r["ok"])
        self.assertTrue(r["unknown"])

    def test_empty_actual_is_none(self):
        r = judge_project_archive(_expected(), None)
        self.assertIsNone(r["ok"])


class TestExpected(unittest.TestCase):
    def test_extract_from_stage_report(self):
        pcb = {"silk": {"compN": 10, "items": [{"text": "U1"}] * 12 + [{"text": "1脚", "dot": 12}]}}
        e = archive_expected(pcb, sch_components=10)
        self.assertEqual(e, {"pcb_components": 10, "pcb_strings": 12, "sch_components": 10})

    def test_missing_fields_not_invented(self):
        self.assertEqual(archive_expected({}, sch_components=0), {})
        self.assertEqual(archive_expected(None, None), {})

    def test_dots_not_counted_as_strings(self):
        pcb = {"silk": {"compN": 3, "items": [{"text": "1脚", "dot": 12}, {"text": "U1"}]}}
        self.assertEqual(archive_expected(pcb)["pcb_strings"], 1)


class TestApplyVerdict(unittest.TestCase):
    def test_ok_true_keeps_pass(self):
        p = {"verdict": "PASS"}
        apply_archive_verdict(p, {"ok": True, "issues": []})
        self.assertEqual(p["verdict"], "PASS")
        self.assertTrue(p["archive"]["ok"])

    def test_ok_false_downgrades_to_failed(self):
        p = {"verdict": "PASS_WITH_WARNING"}
        apply_archive_verdict(p, {"ok": False, "issues": ["工程包里没有 PCB 文档域"]})
        self.assertEqual(p["verdict"], "FAILED")
        self.assertEqual(p["verdictBeforeArchiveCheck"], "PASS_WITH_WARNING")
        self.assertIn("工程包里没有 PCB 文档域", p["error"])

    def test_ok_none_keeps_verdict(self):
        p = {"verdict": "PASS"}
        apply_archive_verdict(p, {"ok": None, "unknown": "工程包不存在"})
        self.assertEqual(p["verdict"], "PASS")
        self.assertIsNone(p["archive"]["ok"])
        self.assertNotIn("error", p)


class TestVerifyEndToEnd(unittest.TestCase):
    def test_verify_helper_round_trips(self):
        with tempfile.TemporaryDirectory() as td:
            p = _write_epro2(Path(td) / "ok.epro2", comps=7, strings=5)
            pcb = {"silk": {"compN": 7, "items": [{"text": "U1"}] * 5}}
            r = verify_project_archive(p, pcb, sch_components=7)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["actual"]["pcb_components"], 7)
            self.assertIn("path", r)

    def test_broken_archive_downgrades_via_apply(self):
        with tempfile.TemporaryDirectory() as td:
            p = _write_epro2(Path(td) / "bad.epro2", pcb_content=False)
            pcb = {"verdict": "PASS", "silk": {"compN": 7, "items": [{"text": "U1"}] * 5}}
            r = verify_project_archive(p, pcb, sch_components=7)
            apply_archive_verdict(pcb, r)
            self.assertEqual(pcb["verdict"], "FAILED")


class TestRealArchive(unittest.TestCase):
    """可选：本机有真实产物时，拿它回放一次（out/ 与 tmp 不入库，缺了就跳过）。"""

    def test_real_archive_from_latest_run(self):
        p = Path("D:/ai_work/tmp/mm_t4_deepseek/manufacturing/project.epro2")
        if not p.exists():
            self.skipTest("本机没有 tmp/mm_t4_deepseek 产物")
        d = inspect_project_archive(p)
        self.assertEqual(d["pcb_docs"], 1)
        self.assertEqual(d["pcb_components"], 10)
        self.assertEqual(d["pcb_strings"], 12)
        r = judge_project_archive(_expected(pcb_components=10, pcb_strings=12, sch_components=10), d)
        self.assertTrue(r["ok"], r)


if __name__ == "__main__":
    unittest.main()

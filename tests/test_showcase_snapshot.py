"""作品页快照单测：钉住 B6 —— clone 之后必须能重建这一页并核对每个数字。

B6 的原始问题是：页面页脚写"每个数字都从落盘读，不手抄"，但落盘在 `out/`，而
`out/` 在 `.gitignore` 里。别人 clone 后没有 out/，生成器直接 `SystemExit`
—— 页面无法重建、数字无法核对，这句声明等于空话。

现在的约定：
- `showcase/data.json` 是入库的数据快照（只含页面用到的字段，不含整份产物）
- 没有 `out/` 时自动回退读快照；也可 `--from-snapshot` 强制只读快照
- 用快照重建出的 HTML 必须与入库的 `showcase/index.html` **逐字节一致**
- `docs/目标验收表.md` 里引用的每一次 `ds1_vNN`（`runs.json#` 或历史 `out/` 写法）都要在快照里有对应记录
"""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "showcase" / "data.json"
PAGE = ROOT / "showcase" / "index.html"


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "build_showcase", ROOT / "tools" / "build_showcase.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class TestShowcaseSnapshot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_tool()
        cls.snap = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        cls.page = PAGE.read_text(encoding="utf-8")

    def test_snapshot_structure(self):
        self.assertIn("run", self.snap)
        self.assertIn("history", self.snap)
        self.assertIn("meta", self.snap)
        self.assertGreater(len(self.snap["history"]), 0)
        for k in ("pcb_outline", "pcb_quality", "pin_check", "pcb_size_gate",
                  "pcb_routing", "pcb_drc"):
            self.assertIn(k, self.snap["run"], f"快照 run 缺字段 {k}")
        ns = [r["n"] for r in self.snap["history"]]
        self.assertEqual(ns, sorted(ns))
        self.assertEqual(len(ns), len(set(ns)))

    def test_rebuild_from_snapshot_is_byte_identical(self):
        html = self.mod.build(Path("out/ds1_v43"), snapshot=SNAPSHOT,
                              from_snapshot=True)
        self.assertEqual(html, self.page)

    def test_rebuild_without_out_falls_back_to_snapshot(self):
        """模拟干净 clone：cwd 里没有 out/，也不传 from_snapshot，应自动读快照。"""
        old = Path.cwd()
        with tempfile.TemporaryDirectory(prefix="wc_clone_") as td:
            import os
            os.chdir(td)
            try:
                html = self.mod.build(Path("out/ds1_v43"))
            finally:
                os.chdir(old)
        self.assertEqual(html, self.page)
        self.assertIn("data.json", html)

    def test_missing_out_and_missing_snapshot_gives_actionable_error(self):
        with tempfile.TemporaryDirectory(prefix="wc_clone_") as td:
            with self.assertRaises(SystemExit) as cm:
                self.mod.build(Path("out/__no_such_run__"),
                               snapshot=Path(td) / "nope.json")
            msg = str(cm.exception)
            self.assertIn("write-snapshot", msg)

    def test_page_has_no_unrendered_markdown_or_nan(self):
        self.assertNotIn("**", self.page)
        self.assertNotIn("`", self.page)
        self.assertNotIn("NaN", self.page)
        self.assertIn("viewBox=", self.page)
        self.assertTrue(self.page.rstrip().endswith("</html>"))

    def test_every_run_referenced_in_acceptance_table_is_in_snapshot(self):
        """验收表已改用 docs/evidence/runs.json#ds1_vNN 指向；两种写法都要能在快照里查到。"""
        table = (ROOT / "docs" / "目标验收表.md").read_text(encoding="utf-8")
        refs = sorted(set(re.findall(r"out/ds1_v(\d+)", table))
                      | set(re.findall(r"runs\.json#ds1_v(\d+)", table)), key=int)
        have = {str(r["n"]) for r in self.snap["history"]}
        missing = [n for n in refs if n not in have]
        self.assertEqual(missing, [], f"验收表引用了快照里没有的跑：{missing}")

    # ---- 可交互跑次浏览器（社区借鉴：打开就能上手试）----------------

    def test_snapshot_is_v47_and_page_shows_58_of_58(self):
        """快照已切到 v47：R 脚定案后 58/58、待定 0；页面标题数字跟着走，不手抄。"""
        self.assertIn("ds1_v47", self.snap["meta"]["run_dir"])
        pc = self.snap["run"]["pin_check"]
        self.assertEqual((pc["matched"], pc["total"]), (58, 58))
        self.assertEqual(pc["unruled"]["classified"]["decide"], 0)
        self.assertIn("58/58", self.page)
        self.assertIn("v47", self.page)

    def test_runs_explorer_lists_every_evidence_run(self):
        """点一格的按钮数 = runs.json 的跑数；内嵌数据与 runs.json 完全相等（同一份证据）。"""
        runs = json.loads((ROOT / "docs" / "evidence" / "runs.json")
                          .read_text(encoding="utf-8"))["runs"]
        self.assertIn('id="runbar"', self.page)
        self.assertIn('id="run-detail"', self.page)
        self.assertEqual(self.page.count('class="rb '), len(runs))
        m = re.search(r"var RUNS = (\[.*?\]);\n", self.page, re.S)
        self.assertIsNotNone(m, "页面里没找到内嵌的 RUNS 数据")
        self.assertEqual(json.loads(m.group(1)), runs)

    def test_embedded_js_passes_node_syntax_check(self):
        """页面没有浏览器级回归，至少让 node 把内嵌脚本解析一遍（截图工具不可用时的底线）。"""
        node = shutil.which("node")
        if not node:
            self.skipTest("本机没有 node")
        m = re.search(r"<script>(.*?)</script>", self.page, re.S)
        self.assertIsNotNone(m)
        with tempfile.TemporaryDirectory(prefix="wc_js_") as td:
            f = Path(td) / "page.js"
            f.write_text(m.group(1), encoding="utf-8")
            r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])


if __name__ == "__main__":
    unittest.main(verbosity=2)

# -*- coding: utf-8 -*-
"""旧产物清理（问题清单 F3：out/ 只覆盖同名文件、不删旧产物）。

原来的实际危害：同一目录先跑一块升压板、再跑降压板 —— 若新的这次 PCB 阶段失败
（或加了 --no-pcb），`manufacturing/gerber.zip` 与 `board_preview.svg` 还是**上一块板**的，
目录里没有任何提示。用户/脚本按目录取制造文件就拿到了错板子的 Gerber。

现在：每次生成前先清掉本工具在 out 里写过的顶层产物与 `manufacturing/`，只删自己的
名字、不动用户放进去的其它文件；删了要印出来，`--json` 时不能污染 stdout。
"""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.cli import clean_stale_artifacts, main  # noqa: E402

WISH = "锂电池供电的555呼吸灯板，要能Type-C充电，呼吸周期2秒"


def _mk_out(td: Path) -> Path:
    out = td / "out"
    (out / "manufacturing").mkdir(parents=True, exist_ok=True)
    (out / "manufacturing" / "gerber.zip").write_bytes(b"OLD GERBER")
    (out / "manufacturing" / "board_preview.svg").write_text("old", encoding="utf-8")
    (out / "eda_project.json").write_text('{"project_uuid": "OLD"}', encoding="utf-8")
    (out / "board_preview.svg").write_text("old svg", encoding="utf-8")
    (out / "spec.json").write_text("{}", encoding="utf-8")
    (out / "用户自己的笔记.txt").write_text("别删我", encoding="utf-8")
    return out


class TestCleanStaleArtifacts(unittest.TestCase):
    def test_removes_only_tool_artifacts_and_keeps_user_files(self):
        with tempfile.TemporaryDirectory(prefix="wc_stale_") as td:
            out = _mk_out(Path(td))
            removed = clean_stale_artifacts(out)
            self.assertIn("manufacturing/", removed)
            self.assertIn("eda_project.json", removed)
            self.assertIn("board_preview.svg", removed)
            self.assertFalse((out / "manufacturing").exists())
            self.assertFalse((out / "eda_project.json").exists())
            self.assertFalse((out / "board_preview.svg").exists())
            self.assertFalse((out / "spec.json").exists())
            self.assertTrue((out / "用户自己的笔记.txt").exists(), "用户自己的文件不许动")
            self.assertEqual(clean_stale_artifacts(out), [], "再清一次应该是空的（幂等）")

    def test_missing_dir_is_fine(self):
        with tempfile.TemporaryDirectory(prefix="wc_stale_") as td:
            self.assertEqual(clean_stale_artifacts(Path(td) / "nope"), [])


class TestCliCleansBeforeWriting(unittest.TestCase):
    def test_previous_manufacturing_does_not_survive_next_run(self):
        with tempfile.TemporaryDirectory(prefix="wc_stale_cli_") as td:
            out = _mk_out(Path(td))
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = main([WISH, "--backend", "mock", "--out", str(out)])
            self.assertEqual(code, 0, buf.getvalue()[-400:])
            text = buf.getvalue()
            self.assertIn("已清掉上次产物", text)
            # 旧的 gerber.zip 是上一块真机板的文件，mock 不会写同名文件 —— 它必须已经不在了
            self.assertFalse((out / "manufacturing" / "gerber.zip").exists(),
                             "上一块板的 gerber.zip 还留在目录里（旧产物没清掉）")
            self.assertTrue((out / "manufacturing" / "netlist.net").exists(),
                            "mock 应该写了自己的产物")
            self.assertTrue((out / "board_preview.svg").exists())
            self.assertEqual((out / "board_preview.svg").read_text(encoding="utf-8").count("old svg"), 0)
            self.assertTrue((out / "用户自己的笔记.txt").exists())

    def test_json_mode_stdout_is_pure_json(self):
        """清理提示不许出现在 --json 的输出流里（否则机器调用方 parse 失败）。"""
        with tempfile.TemporaryDirectory(prefix="wc_stale_json_") as td:
            out = _mk_out(Path(td))
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = main([WISH, "--backend", "mock", "--out", str(out), "--json"])
            self.assertEqual(code, 0)
            data = json.loads(buf.getvalue())  # 不抛就算过
            self.assertIn("stale_cleared", data)
            self.assertIn("manufacturing/", data["stale_cleared"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

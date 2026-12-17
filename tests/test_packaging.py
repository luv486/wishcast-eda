"""打包契约单测：钉住"装得上、装得对"，防 B3 回归。

B3 的原始问题是 `packages = ["wishcast", "gild"]` 而 gild 依赖 Pillow，
`pip install .` 会把 gild 塞进包里，一 import 就 `ModuleNotFoundError`。
这里不做真实安装（慢、要网络/构建隔离），只静态核对 pyproject 与包内容：

1. 只打包 wishcast，gild 不在 packages 里；
2. wishcast 本体 dependencies 为空、且源码不 import PIL（保持零第三方依赖）；
3. gild 的 Pillow 依赖走 optional extra 声明，不污染主包；
4. package-data 覆盖 backends.py 在 import 期就会读的文件（js + baselines），
   且这些文件磁盘上真实存在；
5. console script 与动态版本号指向的入口都真实可调用。
"""
from __future__ import annotations

import importlib
import re
import sys
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class TestPackaging(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.py = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    def test_only_wishcast_packaged(self):
        pkgs = self.py["tool"]["setuptools"]["packages"]
        self.assertEqual(pkgs, ["wishcast"])
        self.assertNotIn("gild", pkgs)

    def test_wishcast_has_no_runtime_deps(self):
        self.assertEqual(self.py["project"]["dependencies"], [])

    def test_optional_extra_declares_pillow_for_gild(self):
        opt = self.py["project"].get("optional-dependencies") or {}
        self.assertIn("gild", opt)
        self.assertTrue(any("pillow" in d.lower() for d in opt["gild"]))

    def test_wishcast_sources_do_not_import_pil(self):
        hits = []
        for p in sorted((ROOT / "wishcast").rglob("*.py")):
            txt = p.read_text(encoding="utf-8")
            if re.search(r"^\s*(from|import)\s+PIL\b", txt, re.M):
                hits.append(p.name)
        self.assertEqual(hits, [], f"wishcast 不应 import PIL：{hits}")

    def test_package_data_covers_runtime_assets(self):
        pkg_data = self.py["tool"]["setuptools"].get("package-data") or {}
        pats = pkg_data.get("wishcast") or []
        self.assertIn("js/*.js", pats)
        self.assertIn("baselines/*.json", pats)
        # 这两类文件 backends.py 在 import 期就读取，缺任何一个都会 ImportError
        self.assertTrue(list((ROOT / "wishcast" / "js").glob("*.js")))
        self.assertTrue(list((ROOT / "wishcast" / "baselines").glob("*.json")))

    def test_console_script_target_callable(self):
        target = self.py["project"]["scripts"]["wishcast"]
        mod_name, fn_name = target.split(":")
        mod = importlib.import_module(mod_name)
        self.assertTrue(callable(getattr(mod, fn_name, None)))

    def test_dynamic_version_matches_package(self):
        attr = self.py["tool"]["setuptools"]["dynamic"]["version"]["attr"]
        mod_name, attr_name = attr.split(".")
        mod = importlib.import_module(mod_name)
        self.assertEqual(getattr(mod, attr_name), "0.1.0")


if __name__ == "__main__":
    unittest.main(verbosity=2)

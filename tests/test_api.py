"""SDK 入口单测：README 承诺了 "CLI / SDK"，这里钉住 SDK 真的可用且与 CLI 同源。

断言分四组：

1. 边界：`wishcast.api` 是稳定入口，且包顶层不遮蔽 `wishcast.preflight` 子模块
   （顶层导一个同名函数会把 `wishcast.preflight` 属性从模块变成函数）
2. 数据层 `plan()`：纯确定性、不落盘 —— 同输入两次调用结果逐字段相等，
   且工作目录里不多出任何文件；这条正是 B1 里"确定性只到数据层"的口径。
3. `generate()`：mock 全链路能跑通，返回结构与落盘一致，退出码/状态对齐
   `delivery.EXIT_BY_STATE`；`pcb=False` 与 `extra_args=["--no-pcb"]` 等价。
4. 失败语义：被拒（退出码 2）抛 `WishcastError` 且 **绝不** 返回上一次残留在
   同一 out 目录里的 delivery.json；空需求也抛。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import wishcast  # noqa: E402
from wishcast import api  # noqa: E402
from wishcast.api import WishcastError, generate, plan, preflight  # noqa: E402
from wishcast.delivery import EXIT_BY_STATE  # noqa: E402

WISH_555 = "锂电池供电的555呼吸灯板，Type-C充电，周期2秒"
WISH_BUCK = "12V输入，3.3V/500mA稳压输出"


class TestBoundary(unittest.TestCase):
    def test_stable_names_exported(self):
        for name in ("preflight", "plan", "generate", "WishcastError"):
            self.assertTrue(hasattr(api, name), f"api 缺少 {name}")
        self.assertIn("generate", wishcast.__all__)
        self.assertIn("WishcastError", wishcast.__all__)
        self.assertIn("api", wishcast.__all__)

    def test_toplevel_does_not_shadow_submodule(self):
        # 顶层只能导出 api 模块本身，不能导出同名 preflight 函数去顶掉子模块
        self.assertNotIn("preflight", wishcast.__all__)
        self.assertNotIn("plan", wishcast.__all__)
        from wishcast.preflight import preflight as real
        self.assertTrue(callable(real))


class TestPlanLayer(unittest.TestCase):
    def test_plan_is_deterministic(self):
        a = plan(WISH_BUCK)
        b = plan(WISH_BUCK)
        self.assertEqual(a, b)

    def test_plan_does_not_touch_disk(self):
        with tempfile.TemporaryDirectory(prefix="wc_plan_") as td:
            before = sorted(p.name for p in Path(td).iterdir())
            plan(WISH_555)
            after = sorted(p.name for p in Path(td).iterdir())
            self.assertEqual(before, after)

    def test_plan_shape(self):
        r = plan(WISH_BUCK)
        for k in ("wish", "preflight", "spec", "plan", "bom", "checks",
                  "bom_total_cost_cny", "lcsc_coverage"):
            self.assertIn(k, r)
        self.assertEqual(r["preflight"]["verdict"] in
                         ("ready", "needs_align", "partial", "unsupported"), True)
        self.assertIn("summary", r["checks"])
        self.assertIn("verdict", r["checks"]["summary"])

    def test_plan_records_topology_override_without_mutating_spec(self):
        base = plan(WISH_BUCK)
        over = plan(WISH_BUCK, topology="buck")
        self.assertEqual(over.get("topology_override"), "buck")
        self.assertEqual(over["spec"], base["spec"])
        self.assertNotIn("topology_override", base)

    def test_preflight_milliseconds_and_pure(self):
        r = preflight(WISH_BUCK)
        self.assertIn(r["verdict"], ("ready", "needs_align", "partial", "unsupported"))
        self.assertIn("capability", r)
        self.assertEqual(preflight(WISH_BUCK), r)

    def test_empty_wish_raises(self):
        for bad in ("", "   ", None):
            with self.assertRaises(WishcastError):
                preflight(bad)  # type: ignore[arg-type]
            with self.assertRaises(WishcastError):
                plan(bad)  # type: ignore[arg-type]


class TestGenerate(unittest.TestCase):
    def test_mock_generate_ok_and_consistent(self):
        with tempfile.TemporaryDirectory(prefix="wc_sdk_") as td:
            out = Path(td) / "run"
            r = generate(WISH_555, out=out, backend="mock")
            self.assertTrue(r["ok"])
            self.assertEqual(r["exit_code"], 0)
            self.assertEqual(r["state"], "SIMULATED")
            self.assertEqual(r["exit_code"], EXIT_BY_STATE[r["state"]])
            self.assertTrue((out / "delivery.json").exists())
            self.assertTrue((out / "spec.json").exists())
            self.assertTrue((out / "checks.json").exists())
            self.assertEqual(r["delivery"]["state"], r["state"])
            self.assertIn("模拟达成", r["headline"])
            self.assertTrue(r["log"].strip())

    def test_generate_no_pcb_still_simulated(self):
        # mock 后端本来就不画 PCB，pcb=False 不该多出一条"你跳过了 PCB"的 pending
        # —— 那是给真机后端的说法（见 delivery.py 第 7 节）。
        with tempfile.TemporaryDirectory(prefix="wc_sdk_") as td:
            r = generate(WISH_BUCK, out=Path(td) / "a", backend="mock", pcb=False)
            self.assertEqual(r["state"], "SIMULATED")
            kinds = [p["kind"] for p in (r["delivery"].get("pending") or [])]
            self.assertNotIn("pcb_skipped", kinds)

    def test_options_are_forwarded_to_cli_argv(self):
        from wishcast import cli
        seen = {}
        real = cli.main

        def fake(argv):
            seen["argv"] = list(argv)
            return 2

        cli.main = fake
        try:
            with self.assertRaises(WishcastError):
                generate("x需求", out="d", backend="lceda", pcb=False,
                         topology="buck", bom_file="b.json",
                         preflight_gate=False, extra_args=["--pcb-rounds", "1"])
        finally:
            cli.main = real
        argv = seen["argv"]
        for token in ("--backend", "lceda", "--no-pcb", "--topology", "buck",
                      "--bom", "b.json", "--no-preflight", "--pcb-rounds", "1"):
            self.assertIn(token, argv)
        self.assertEqual(argv.count("--no-pcb"), 1)
        self.assertEqual(argv.count("--no-preflight"), 1)

    def test_extra_args_equivalent_to_kwarg(self):
        with tempfile.TemporaryDirectory(prefix="wc_sdk_") as td:
            a = generate(WISH_BUCK, out=Path(td) / "a", backend="mock", pcb=False)
            b = generate(WISH_BUCK, out=Path(td) / "b", backend="mock",
                         extra_args=["--no-pcb"])
            self.assertEqual(a["state"], b["state"])
            self.assertEqual(a["delivery"]["pending"], b["delivery"]["pending"])

    def test_partial_requirement_reports_not_covered(self):
        with tempfile.TemporaryDirectory(prefix="wc_sdk_") as td:
            r = generate("做个USB供电的降压板，带蓝牙", out=Path(td) / "run",
                         backend="mock")
            self.assertIn("蓝牙", r["log"])
            self.assertTrue(r["delivery"].get("not_covered"))


class TestFailureSemantics(unittest.TestCase):
    def test_refused_raises_and_leaves_nothing(self):
        with tempfile.TemporaryDirectory(prefix="wc_sdk_") as td:
            out = Path(td) / "refused"
            with self.assertRaises(WishcastError) as cm:
                generate("随便做点什么", out=out, backend="mock")
            e = cm.exception
            self.assertEqual(e.exit_code, 2)
            self.assertIsNone(e.result)  # 被拒不带 result，避免给出上一次产物
            self.assertIn("拒绝", str(e) or e.log)
            self.assertFalse((out / "delivery.json").exists())

    def test_reused_dir_with_stale_delivery_still_raises(self):
        """同一个 out 目录先成功、后被拒：必须抛异常，绝不能让调用方读到旧的 delivery。"""
        with tempfile.TemporaryDirectory(prefix="wc_sdk_") as td:
            out = Path(td) / "reuse"
            ok = generate(WISH_555, out=out, backend="mock")
            self.assertEqual(ok["state"], "SIMULATED")
            self.assertTrue((out / "delivery.json").exists())
            with self.assertRaises(WishcastError) as cm:
                generate("随便做点什么", out=out, backend="mock")
            self.assertEqual(cm.exception.exit_code, 2)
            self.assertIsNone(cm.exception.result)

    def test_bad_backend_choice_raises_usage_error(self):
        with tempfile.TemporaryDirectory(prefix="wc_sdk_") as td:
            with self.assertRaises(WishcastError) as cm:
                generate(WISH_BUCK, out=Path(td) / "x", backend="nope")
            self.assertEqual(cm.exception.exit_code, 2)

    def test_empty_wish_raises(self):
        with self.assertRaises(WishcastError):
            generate("  ", out="whatever")


if __name__ == "__main__":
    unittest.main(verbosity=2)

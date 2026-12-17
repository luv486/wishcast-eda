# -*- coding: utf-8 -*-
"""EDA 跨进程互斥锁（问题清单 E7：此前没有任何 lock / 单实例判断）。

两个 wishcast 进程同时驱动同一个桌面 EDA 客户端时，会互相切走活动文档、抢
`waitForAllDocsConsistent` —— 不报错，但结果已经串了。这里钉住：

- 正常获取 → 文件在 → 释放 → 文件没了
- 第二个进程拿不到 → EdaBusy，消息里带占用者 pid 与 `--wait-lock` 提示
- 等满 wait_seconds 才放弃（不是立刻、也不是无限等）
- 残留锁（pid 已退出 / 超过 stale_seconds / 文件写坏）会被收回，不永远卡死下一个人
- 释放只删自己写的那把（不能把别人的锁删了）
- CLI 入口：锁被占时退出码 3（环境忙）、报错写清、且**根本不调用后端**
"""
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.edalock import EdaBusy, EdaLock  # noqa: E402


class TestEdaLock(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="wc_lock_")
        self.addCleanup(self.td.cleanup)
        self.path = Path(self.td.name) / "eda.lock"

    def test_acquire_creates_and_release_removes(self):
        lk = EdaLock(self.path)
        info = lk.acquire()
        self.assertEqual(info["pid"], os.getpid())
        self.assertTrue(self.path.exists())
        self.assertTrue(lk.held)
        lk.release()
        self.assertFalse(self.path.exists())
        self.assertFalse(lk.held)

    def test_second_lock_refused_with_holder_and_hint(self):
        a = EdaLock(self.path)
        a.acquire()
        self.addCleanup(a.release)
        b = EdaLock(self.path)
        with self.assertRaises(EdaBusy) as cm:
            b.acquire()
        msg = str(cm.exception)
        self.assertIn(str(os.getpid()), msg)
        self.assertIn("--wait-lock", msg)
        self.assertEqual(cm.exception.holder.get("pid"), os.getpid())
        self.assertTrue(self.path.exists(), "报忙时不许把别人的锁删掉")

    def test_wait_then_give_up(self):
        a = EdaLock(self.path)
        a.acquire()
        self.addCleanup(a.release)
        t0 = time.monotonic()
        with self.assertRaises(EdaBusy):
            EdaLock(self.path).acquire(wait_seconds=0.3)
        self.assertGreaterEqual(time.monotonic() - t0, 0.25)

    def test_stale_lock_from_dead_pid_reclaimed(self):
        self.path.write_text(json.dumps({
            "pid": 999999, "started_ts": time.time(), "started_at": "x",
        }), encoding="utf-8")
        b = EdaLock(self.path)
        info = b.acquire()
        self.assertEqual(info["pid"], os.getpid())
        b.release()
        self.assertFalse(self.path.exists())

    def test_old_lock_beyond_stale_seconds_reclaimed(self):
        self.path.write_text(json.dumps({
            "pid": os.getpid(), "started_ts": time.time() - 10_000,
            "started_at": "很久以前",
        }), encoding="utf-8")
        b = EdaLock(self.path, stale_seconds=60)
        info = b.acquire()
        self.assertEqual(info["pid"], os.getpid())
        b.release()

    def test_corrupt_lock_treated_as_stale(self):
        self.path.write_text("{这不是合法 json", encoding="utf-8")
        b = EdaLock(self.path)
        b.acquire()
        self.assertTrue(self.path.exists())
        b.release()
        self.assertFalse(self.path.exists())

    def test_release_does_not_remove_someone_elses_lock(self):
        a = EdaLock(self.path)
        a.acquire()
        # 模拟锁文件已被别人接管（pid 与 started_ts 都变了）
        self.path.write_text(json.dumps({
            "pid": 12345, "started_ts": 1.0, "started_at": "另一个人",
        }), encoding="utf-8")
        a.release()
        self.assertTrue(self.path.exists(), "不是自己写的那把锁不许删")

    def test_context_manager(self):
        with EdaLock(self.path):
            self.assertTrue(self.path.exists())
        self.assertFalse(self.path.exists())


class TestCliBusy(unittest.TestCase):
    """锁被占时 CLI 的行为：退出 3、不调后端、错误可读。"""

    WISH = "锂电池供电的555呼吸灯板，要能Type-C充电，呼吸周期2秒"

    def test_cli_reports_busy_exit3_without_calling_backend(self):
        from wishcast import cli as climod

        held = EdaLock()
        try:
            held.acquire()
        except EdaBusy:
            self.skipTest("本机此刻真有另一个进程占着 EDA 锁")

        called = {"n": 0}

        class FakeLceda:
            def available(self):
                return True, "EDA CLI 就绪（假）"

            def generate(self, *a, **k):
                called["n"] += 1
                return {}

        orig = climod.LcedaBackend
        climod.LcedaBackend = FakeLceda
        td = tempfile.TemporaryDirectory(prefix="wc_lock_cli_")
        self.addCleanup(td.cleanup)
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = climod.main([self.WISH, "--backend", "lceda",
                                    "--out", td.name, "--wait-lock", "0"])
        finally:
            climod.LcedaBackend = orig
            held.release()
        out = buf.getvalue()
        self.assertEqual(called["n"], 0, "锁被占时不许真的去驱动 EDA")
        self.assertEqual(code, 3, "环境忙是 exit 3（修环境/稍后重试），不是 1（改板）")
        self.assertIn("pid", out)
        self.assertIn("--wait-lock", out)

    def test_lock_released_after_run_even_on_backend_error(self):
        from wishcast import cli as climod
        from wishcast.backends import BackendError

        class FakeLceda:
            def available(self):
                return True, "ok"

            def generate(self, *a, **k):
                raise BackendError("模拟后端炸了")

        orig = climod.LcedaBackend
        climod.LcedaBackend = FakeLceda
        td = tempfile.TemporaryDirectory(prefix="wc_lock_cli2_")
        self.addCleanup(td.cleanup)
        try:
            with redirect_stdout(io.StringIO()):
                code = climod.main([self.WISH, "--backend", "lceda", "--out", td.name])
        finally:
            climod.LcedaBackend = orig
        self.assertEqual(code, 3)
        probe = EdaLock()
        try:
            probe.acquire()
        except EdaBusy:
            self.fail("后端抛错后锁没释放：下一个进程会永远报忙")
        probe.release()


if __name__ == "__main__":
    unittest.main(verbosity=2)

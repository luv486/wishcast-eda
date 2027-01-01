# -*- coding: utf-8 -*-
"""本地 Web 前端单测：python -m unittest tests.test_web_ui

起一个真实监听 127.0.0.1 随机端口的服务（标准库 HTTP，不需要浏览器），
用 mock 后端跑完一次 预检 → 生成 → 轮询 → 读产物 的完整链路。
"""
from __future__ import annotations

import http.client
import json
import shutil
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast import web  # noqa: E402

_WORK = ROOT / "out" / "web_ui_ut"


def _req(port: int, method: str, path: str, body: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        headers = {}
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        r = conn.getresponse()
        raw = r.read()
        return r.status, r.getheader("Content-Type") or "", raw
    finally:
        conn.close()


class TestArtifactPath(unittest.TestCase):
    def setUp(self):
        self.dir = _WORK / "artifact"
        if self.dir.exists():
            shutil.rmtree(self.dir)
        (self.dir / "sub").mkdir(parents=True)
        (self.dir / "spec.json").write_text("{}", encoding="utf-8")
        (self.dir / "sub" / "a.txt").write_text("hi", encoding="utf-8")
        self.outside = _WORK / "outside.txt"
        self.outside.parent.mkdir(parents=True, exist_ok=True)
        self.outside.write_text("secret", encoding="utf-8")

    def test_accepts_inside_files(self):
        self.assertEqual(web.safe_artifact(self.dir, "spec.json"), (self.dir / "spec.json").resolve())
        self.assertEqual(web.safe_artifact(self.dir, "sub/a.txt"), (self.dir / "sub" / "a.txt").resolve())

    def test_rejects_traversal_and_absolute(self):
        for bad in ("../outside.txt", "..\\outside.txt", "sub/../../outside.txt",
                    str(self.outside), "C:/Windows/win.ini", "/etc/passwd",
                    "", "sub", "missing.json", "spec.json\x00.txt"):
            self.assertIsNone(web.safe_artifact(self.dir, bad), bad)


class TestCollectResult(unittest.TestCase):
    def setUp(self):
        self.dir = _WORK / "collect"
        if self.dir.exists():
            shutil.rmtree(self.dir)
        self.dir.mkdir(parents=True)

    def test_lcsc_map_merges_bom_lcsc(self):
        (self.dir / "bom_effective.json").write_text(json.dumps(
            [{"ref": "L1", "value": "10uH", "lcsc": None},
             {"ref": "U1", "value": "MP1584EN", "lcsc": "C15051"}]),
            encoding="utf-8")
        (self.dir / "bom_lcsc.json").write_text(json.dumps(
            [{"ref": "L1", "lcsc": "C5289420"}, {"ref": "U1", "lcsc": "C15051"},
             {"ref": "", "lcsc": "C1"}]), encoding="utf-8")
        res = web._collect_result(self.dir, 0, "")
        self.assertEqual(res["lcsc_map"], {"L1": "C5289420", "U1": "C15051"})
        self.assertIsNone(res["preview"])

    def test_missing_bom_lcsc_is_empty_map(self):
        res = web._collect_result(self.dir, 1, "")
        self.assertEqual(res["lcsc_map"], {})
        self.assertEqual(res["files"], [])
        self.assertIsNone(res["state"])


class TestHttpApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runs = _WORK / "runs"
        if cls.runs.exists():
            shutil.rmtree(cls.runs)
        cls.runs.mkdir(parents=True, exist_ok=True)
        cls.srv = web.make_server("127.0.0.1", 0, runs_dir=cls.runs)
        cls.port = cls.srv.server_address[1]
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.th.join(timeout=5)

    def _json(self, method: str, path: str, body: dict | None = None, want: int = 200):
        status, ctype, raw = _req(self.port, method, path, body)
        self.assertEqual(status, want, f"{method} {path} -> {status}: {raw[:300]!r}")
        self.assertIn("application/json", ctype)
        return json.loads(raw.decode("utf-8"))

    def test_index_html(self):
        status, ctype, raw = _req(self.port, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        txt = raw.decode("utf-8")
        for key in ("预检", "开始生成", "/api/preflight", "/api/generate"):
            self.assertIn(key, txt)

    def test_health(self):
        j = self._json("GET", "/api/health")
        self.assertTrue(j["ok"])
        self.assertEqual(Path(j["runs_dir"]), self.runs)

    def test_preflight_four_verdicts(self):
        for wish, want in (
            ("12V转3.3V/500mA", "ready"),
            ("降压板", "needs_align"),
            ("12V转3.3V 带蓝牙", "partial"),
            ("USB拓展坞", "unsupported"),
        ):
            j = self._json("POST", "/api/preflight", {"wish": wish})
            self.assertEqual(j["verdict"], want, wish)

    def test_preflight_empty_is_400(self):
        j = self._json("POST", "/api/preflight", {"wish": "  "}, want=400)
        self.assertIn("不能为空", j["error"])

    def test_unknown_routes(self):
        self._json("GET", "/api/job/nope", want=404)
        self._json("POST", "/api/nope", {}, want=404)

    def test_generate_bad_backend_is_400(self):
        j = self._json("POST", "/api/generate", {"wish": "12V转3.3V/500mA", "backend": "x"}, want=400)
        self.assertIn("backend", j["error"])

    def _wait(self, jid: str, timeout: float = 90.0) -> dict:
        t0 = time.time()
        while time.time() - t0 < timeout:
            snap = self._json("GET", f"/api/job/{jid}")
            if snap["status"] != "running":
                return snap
            time.sleep(0.4)
        self.fail(f"任务 {jid} 超过 {timeout}s 未结束")

    def test_mock_generate_full_flow(self):
        snap = self._json("POST", "/api/generate",
                          {"wish": "12V输入，3.3V/500mA稳压输出", "backend": "mock", "pcb": False})
        jid = snap["id"]
        self.assertEqual(snap["status"], "running")
        self.assertTrue((self.runs / jid).is_dir() or snap["status"] == "running")

        done = self._wait(jid)
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["exit"], 0, "\n".join(done["lines"][-20:]))
        self.assertTrue(done["lines"], "应抓到子进程输出")
        self.assertGreater(done["elapsed_s"], 0)

        res = done["result"]
        self.assertEqual(res["state"], "SIMULATED")
        self.assertEqual(len(res["bom"]), 11)
        rules = [c["rule"] for c in res["checks"]["checks"]]
        for r in ("R11_输出设定点", "R12_反馈下电阻上限", "R13_开关频率设定"):
            self.assertIn(r, rules)
        self.assertEqual(res["checks"]["summary"]["errors"], 0)
        self.assertEqual(res["preview"], "board_preview.svg")
        self.assertIn("spec.json", res["files"])
        self.assertIn("delivery.json", res["files"])

        # 产物下载：正常文件 200，穿越 404
        st, ctype, raw = _req(self.port, "GET", f"/api/job/{jid}/artifact?name=board_preview.svg")
        self.assertEqual(st, 200)
        self.assertIn("image/svg+xml", ctype)
        self.assertIn(b"<svg", raw)
        st, _, _ = _req(self.port, "GET", f"/api/job/{jid}/artifact?name=..%2F..%2Foutside.txt")
        self.assertEqual(st, 404)
        st, _, _ = _req(self.port, "GET", f"/api/job/{jid}/artifact?name=nope.txt")
        self.assertEqual(st, 404)

    def test_unsupported_wish_exit_2_and_no_delivery(self):
        snap = self._json("POST", "/api/generate",
                          {"wish": "USB拓展坞", "backend": "mock", "pcb": False})
        done = self._wait(snap["id"])
        self.assertEqual(done["exit"], 2)
        res = done["result"]
        self.assertIsNotNone(res)
        self.assertIsNone(res["state"])
        log = "\n".join(done["lines"])
        self.assertIn("拒绝", log)


if __name__ == "__main__":
    unittest.main(verbosity=2)

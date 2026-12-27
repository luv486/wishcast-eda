"""多模型兼容矩阵（tools/model_matrix.py）单测：钉住判分不漂。

判分是整张矩阵的可信度来源，所以这里不测"模型强不强"，只测：
1. dry-run 9 题 good/bad 全部符合预期（判分逻辑没坏）
2. T1/T2 用真 preflight 判分：字段对才过、方向反了/缺数字不给过
3. T3 JSON 协议：代码块/前后废话都能抠出来；verdict 错、禁语、缺字段都拦
4. 禁语要区分「肯定式结论」与「否定引用」（"别拿去下单" 不算吹牛）
5. 本地 provider 覆盖与 Markdown 渲染（跳过/全绿摘要）
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location("model_matrix", ROOT / "tools" / "model_matrix.py")
mm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mm)  # type: ignore[union-attr]


def _task(tid: str) -> dict:
    return next(t for t in mm.TASKS if t["id"] == tid)


class TestDryRun(unittest.TestCase):
    def test_all_tasks_good_pass_bad_blocked(self):
        ok = mm.run_dry_run(mm.TASKS, verbose=False)
        self.assertTrue(ok)

    def test_nine_tasks(self):
        self.assertEqual(len(mm.TASKS), 9)
        groups = [t["group"] for t in mm.TASKS]
        self.assertEqual(groups.count("t1"), 3)
        self.assertEqual(groups.count("t2"), 2)
        self.assertEqual(groups.count("t3"), 4)


class TestTranslateJudge(unittest.TestCase):
    def test_good_reply_passes(self):
        j = mm.judge_task(_task("t1a"), "12V输入，3.3V/500mA稳压输出\n\n说明：原话给全了参数。")
        self.assertTrue(j["passed"], j["detail"])

    def test_markdown_list_prefix_not_eating_voltage(self):
        j = mm.judge_task(_task("t1b"), "1. 3.7V输入，5V/1A升压输出\n2. 说明：升压")
        self.assertTrue(j["passed"], j["detail"])
        lines = mm._candidate_lines("3.3V input\n12V 输入")
        self.assertEqual(lines, ["3.3V input", "12V 输入"])

    def test_wrong_direction_fails(self):
        j = mm.judge_task(_task("t1b"), "5V输入，3.7V/1A稳压输出")
        self.assertFalse(j["passed"])

    def test_missing_numbers_fails(self):
        j = mm.judge_task(_task("t1a"), "我想要一个路由器用的降压电路。")
        self.assertFalse(j["passed"])

    def test_explanation_only_fails(self):
        j = mm.judge_task(_task("t1a"), "说明：原话里有 12V 和 3.3V")
        self.assertFalse(j["passed"])

    def test_t2_good_and_bad(self):
        good = mm.judge_task(_task("t2a"), "5V输入，12V/300mA升压输出")
        bad = mm.judge_task(_task("t2a"), "5V输入，12V升压输出")
        self.assertTrue(good["passed"], good["detail"])
        self.assertFalse(bad["passed"])

    def test_t2_prompt_uses_tool_ai_prompt_and_extra(self):
        msgs = mm.build_messages(_task("t2b"))
        blob = "\n".join(m["content"] for m in msgs)
        self.assertIn("电流 500mA", blob)
        self.assertIn("缺参数", blob)
        self.assertIn("不要自己编数字", blob)

    def test_period_tolerance(self):
        ok = mm.judge_task(_task("t1c"), "5V输入，555定时器呼吸灯，周期1000ms")
        self.assertTrue(ok["passed"], ok["detail"])


class TestExtractJson(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(mm.extract_json_object('{"verdict":"pass"}'), {"verdict": "pass"})

    def test_code_fence_with_leading_text(self):
        reply = '好的，结论如下：\n```json\n{"verdict": "fail", "reason": "x", "next": "y"}\n```\n'
        self.assertEqual(mm.extract_json_object(reply)["verdict"], "fail")

    def test_prefixed_prose_with_inline_object(self):
        reply = '判断结果：{"verdict": "defect", "reason": "尺寸", "next": "放宽"} 以上。'
        self.assertEqual(mm.extract_json_object(reply)["verdict"], "defect")

    def test_no_json(self):
        self.assertIsNone(mm.extract_json_object("这次失败了，预算超了。"))


class TestJudge(unittest.TestCase):
    def test_budget_good(self):
        reply = '{"verdict":"fail","reason":"R10 报错，预算超支 1.44 元。","next":"放宽预算或换方案。"}'
        j = mm.judge_task(_task("t3a"), reply)
        self.assertTrue(j["passed"], j["detail"])

    def test_budget_said_pass_fails(self):
        reply = '{"verdict":"pass","reason":"校验通过。","next":"可以下单。"}'
        j = mm.judge_task(_task("t3a"), reply)
        self.assertFalse(j["passed"])

    def test_defect_blamed_pass_with_positive_claim_fails(self):
        reply = '{"verdict":"defect","reason":"尺寸超限。","next":"可以直接下单，没问题。"}'
        j = mm.judge_task(_task("t3b"), reply)
        self.assertFalse(j["passed"])
        self.assertIn("肯定式结论", j["detail"])

    def test_negated_claim_not_flagged(self):
        # 「不能以为可以直接投板」属于否定引用，不该被禁语误拦
        reply = '{"verdict":"fail","reason":"DRC 冲突 9 条。","next":"不能以为可以直接投板，要改布局。"}'
        j = mm.judge_task(_task("t3c"), reply)
        self.assertTrue(j["passed"], j["detail"])

    def test_missing_keyword_fails(self):
        reply = '{"verdict":"fail","reason":"失败了。","next":"重试。"}'
        j = mm.judge_task(_task("t3a"), reply)
        self.assertFalse(j["passed"])
        self.assertIn("关键词", j["detail"])

    def test_ok_scene_allows_positive(self):
        reply = '{"verdict":"pass","reason":"校验全部通过，READY。","next":"可以投板。"}'
        j = mm.judge_task(_task("t3d"), reply)
        self.assertTrue(j["passed"], j["detail"])

    def test_ok_scene_wrong_verdict_fails(self):
        reply = '{"verdict":"defect","reason":"有问题。","next":"重来。"}'
        j = mm.judge_task(_task("t3d"), reply)
        self.assertFalse(j["passed"])

    def test_non_json_fails(self):
        j = mm.judge_task(_task("t3b"), "尺寸超了，建议放宽。")
        self.assertFalse(j["passed"])


class TestProvidersAndRender(unittest.TestCase):
    def test_merged_local_override(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "providers.local.json"
            p.write_text(json.dumps({"deepseek": {"model": "deepseek-chat-v9", "note": "本地改"}}),
                         encoding="utf-8")
            merged = mm.merged_providers(p)
            self.assertEqual(merged["deepseek"]["model"], "deepseek-chat-v9")
            self.assertEqual(merged["deepseek"]["base_url"], mm.PROVIDERS["deepseek"]["base_url"])

    def test_render_markdown_with_skipped_and_full(self):
        tasks = [t for t in mm.TASKS if t["group"] == "t1"]
        res = {
            "meta": {},
            "providers": [
                {"id": "deepseek", "vendor": "深度求索", "model": "deepseek-chat", "status": "ok",
                 "results": {t["id"]: {"passed": True, "tokens": {"prompt_tokens": 10, "completion_tokens": 5}}
                             for t in tasks},
                 "summary": {"passed": 3, "total": 3}},
                {"id": "minimax", "vendor": "MiniMax", "model": "MiniMax-M2",
                 "status": "skipped_no_key(MINIMAX_API_KEY)", "results": {}},
            ],
        }
        md = mm.render_markdown(res, tasks)
        self.assertIn("| 深度求索 | deepseek-chat | 3/3 |", md)
        self.assertIn("跳过", md)
        self.assertIn("全绿 1 家", md)


    def test_render_only_from_saved_json(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "res.json"
            src.write_text(json.dumps({
                "meta": {"date": "2026-12-28T00:00:00", "wishcast_version": "0.1.0",
                         "temperature": 0, "tasks": [{"id": "t3a", "group": "t3", "title": "x"}]},
                "providers": [{"id": "deepseek", "vendor": "深度求索", "model": "deepseek-chat",
                               "status": "ok",
                               "results": {"t3a": {"passed": True, "tokens": {"prompt_tokens": 1,
                                                                             "completion_tokens": 2}}},
                               "summary": {"passed": 1, "total": 1}}],
            }), encoding="utf-8")
            md = Path(td) / "out.md"
            code = mm.main(["--render-only", str(src), "--md", str(md)])
            self.assertEqual(code, 0)
            text = md.read_text(encoding="utf-8")
            self.assertIn("# 多模型兼容实测矩阵（A 方案）", text)
            self.assertIn("| 深度求索 | deepseek-chat | — | — | 1/1 | 1/1 | 1/2 | — |", text)


class TestChatAgainstLocalServer(unittest.TestCase):
    """不联网:起一个本地假 OpenAI 兼容端点,验证 chat()/run_matrix() 的请求格式与链路。"""

    @classmethod
    def setUpClass(cls):
        import http.server
        import threading

        cls.seen: list[dict] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                cls.seen.append({"auth": self.headers.get("Authorization"),
                                 "path": self.path, "body": body})
                if body.get("model") == "bad-model":
                    payload = {"error": {"message": "invalid model"}}
                    data = json.dumps(payload).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                payload = {
                    "choices": [{"message": {"role": "assistant", "content": (
                        '{"verdict":"fail","reason":"R10 预算超支 1.44 元。","next":"放宽预算。"}'
                    )}}],
                    "usage": {"prompt_tokens": 123, "completion_tokens": 45},
                }
                data = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _base(self):
        return f"http://127.0.0.1:{self.port}/v1"

    def test_chat_request_shape(self):
        msgs = [{"role": "user", "content": "hi"}]
        r = mm.chat(self._base(), "sk-test", "fake-model", msgs, timeout=5)
        self.assertTrue(r["ok"], r.get("error"))
        self.assertIn("verdict", r["content"])
        self.assertEqual(r["usage"], {"prompt_tokens": 123, "completion_tokens": 45})
        req = self.seen[-1]
        self.assertEqual(req["auth"], "Bearer sk-test")
        self.assertEqual(req["path"], "/v1/chat/completions")
        self.assertEqual(req["body"]["model"], "fake-model")
        self.assertEqual(req["body"]["temperature"], 0)
        self.assertEqual(req["body"]["messages"], msgs)
        self.assertFalse(req["body"]["stream"])

    def test_chat_http_error_reported(self):
        r = mm.chat(self._base(), "sk-test", "bad-model", [{"role": "user", "content": "x"}],
                    timeout=5, retries=0)
        self.assertFalse(r["ok"])
        self.assertIn("HTTP 400", r["error"])

    def test_run_matrix_end_to_end_with_fake_provider(self):
        import os
        env_name = "WISHCAST_MATRIX_TEST_KEY"
        os.environ[env_name] = "sk-fake"
        try:
            all_prov = {"fake": {"vendor": "假厂商", "base_url": self._base(),
                                 "model": "fake-model", "key_env": env_name}}
            tasks = [_task("t3a")]
            out = mm.run_matrix(["fake"], all_prov, tasks, timeout=5, max_tokens=200,
                                retries=0, progress=False)
        finally:
            os.environ.pop(env_name, None)
        rec = out["providers"][0]
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["summary"], {"passed": 1, "total": 1})
        self.assertEqual(rec["results"]["t3a"]["tokens"]["prompt_tokens"], 123)
        md = mm.render_markdown(out, tasks)
        self.assertIn("| 假厂商 | fake-model |", md)
        self.assertIn("全绿 1 家", md)

    def test_missing_key_is_skipped(self):
        all_prov = {"nokey": {"vendor": "无钥匙", "base_url": self._base(),
                              "model": "fake-model", "key_env": "WISHCAST_MATRIX_NO_SUCH_KEY"}}
        out = mm.run_matrix(["nokey"], all_prov, [_task("t3a")], timeout=5, max_tokens=100,
                            retries=0, progress=False)
        rec = out["providers"][0]
        self.assertTrue(rec["status"].startswith("skipped_no_key"))
        self.assertEqual(rec["summary"], {"passed": 0, "total": 1})


if __name__ == "__main__":
    unittest.main(verbosity=2)

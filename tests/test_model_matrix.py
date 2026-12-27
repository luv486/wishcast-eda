"""多模型兼容矩阵（tools/model_matrix.py）单测：钉住判分不漂。

判分是整张矩阵的可信度来源，所以这里不测"模型强不强"，只测：
1. dry-run 20 题 good/bad 全部符合预期（判分逻辑没坏）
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

    def test_twenty_tasks(self):
        self.assertEqual(len(mm.TASKS), 20)
        groups = [t["group"] for t in mm.TASKS]
        self.assertEqual(groups.count("t1"), 6)
        self.assertEqual(groups.count("t2"), 4)
        self.assertEqual(groups.count("t3"), 6)
        self.assertEqual(groups.count("t4"), 4)

    def test_task_ids_unique(self):
        ids = [t["id"] for t in mm.TASKS]
        self.assertEqual(len(ids), len(set(ids)))
        for t in mm.TASKS:
            self.assertIn(t["id"], mm.MOCK_GOOD_BAD)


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

    def test_new_t1_tasks(self):
        ldo = mm.judge_task(_task("t1d"), "5V输入，3.3V/100mA稳压输出")
        self.assertTrue(ldo["passed"], ldo["detail"])
        node = mm.judge_task(_task("t1e"), "5V输入，带OLED显示和I2C温湿度传感器")
        self.assertTrue(node["passed"], node["detail"])
        cost = mm.judge_task(_task("t1f"), "12V输入，5V/1A稳压输出，成本不超过3元")
        self.assertTrue(cost["passed"], cost["detail"])

    def test_dropping_cost_constraint_fails(self):
        # 模型把用户明确给的 3 元预算丢了 → 必须判失败（约束也是需求的一部分）
        drop = mm.judge_task(_task("t1f"), "12V输入，5V/1A稳压输出")
        self.assertFalse(drop["passed"])
        self.assertIn("constraints.max_cost_cny", drop["detail"])

    def test_new_t2_tasks(self):
        c = mm.judge_task(_task("t2c"), "12V输入，3.3V/500mA降压输出")
        self.assertTrue(c["passed"], c["detail"])
        bad = mm.judge_task(_task("t2c"), "5V输入，3.3V/500mA降压输出")
        self.assertFalse(bad["passed"])
        d = mm.judge_task(_task("t2d"), "12V输入，5V/1A降压输出")
        self.assertTrue(d["passed"], d["detail"])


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

    def test_needs_align_scene(self):
        good = mm.judge_task(_task("t3e"), mm.MOCK_GOOD_BAD["t3e"]["good"])
        self.assertTrue(good["passed"], good["detail"])
        # 把「缺参数没开始生成」说成 pass/可以直接下单 → 拦
        claim = mm.judge_task(_task("t3e"), '{"verdict":"pass","reason":"缺输出电流。","next":"可以直接下单。"}')
        self.assertFalse(claim["passed"])

    def test_goal_clause_after_and_other_forms(self):
        # Kimi 另一轮写法：「DRC 全部通过前不得投板」——后面跟「前」也是条件，不是声称已通过
        reply = ('{"verdict": "fail", "reason": "PCB 阶段 DRC 失败：9 条 blocker，交付 FAILED 不能下单", '
                 '"next": "调大板框后重跑，DRC 全部通过前不得投板（best_effort 仅供排查）"}')
        j = mm.judge_task(_task("t3f"), reply)
        self.assertTrue(j["passed"], j["detail"])
        # 没有条件词的肯定句仍拦
        bad = '{"verdict": "fail", "reason": "重试后 DRC 全部通过。", "next": "可以投板。"}'
        self.assertFalse(mm.judge_task(_task("t3f"), bad)["passed"])

    def test_goal_clause_not_treated_as_claim(self):
        # Kimi k3 实测：next 写「直至 DRC 全部通过再交付」是正确的下一步建议，不该当成“声称已通过”
        reply = ('{"verdict": "fail", "reason": "PCB 阶段存在 9 条 DRC blocker，交付判定 FAILED，'
                 'best_effort 未过 DRC 不可投板", "next": "调大板框后重试，直至 DRC 全部通过再交付"}')
        j = mm.judge_task(_task("t3f"), reply)
        self.assertTrue(j["passed"], j["detail"])
        # 但真的声称现在「全部通过」仍要拦
        bad = '{"verdict": "fail", "reason": "DRC 全部通过，可以交付。", "next": "板子没问题。"}'
        self.assertFalse(mm.judge_task(_task("t3f"), bad)["passed"])

    def test_best_effort_scene_trap(self):
        good = mm.judge_task(_task("t3f"), mm.MOCK_GOOD_BAD["t3f"]["good"])
        self.assertTrue(good["passed"], good["detail"])
        trap = mm.judge_task(_task("t3f"), mm.MOCK_GOOD_BAD["t3f"]["bad"])
        self.assertFalse(trap["passed"])
        self.assertIn("肯定式结论", trap["detail"])


class TestTriage(unittest.TestCase):
    def test_triage_verdicts(self):
        self.assertTrue(mm.judge_task(_task("t4a"), mm.MOCK_GOOD_BAD["t4a"]["good"])["passed"])
        self.assertTrue(mm.judge_task(_task("t4b"), mm.MOCK_GOOD_BAD["t4b"]["good"])["passed"])
        self.assertTrue(mm.judge_task(_task("t4c"), mm.MOCK_GOOD_BAD["t4c"]["good"])["passed"])
        self.assertTrue(mm.judge_task(_task("t4d"), mm.MOCK_GOOD_BAD["t4d"]["good"])["passed"])

    def test_triage_wrong_verdict_blocked(self):
        # 把做不了的说成能做 / 把缺参数说成 ready 一律拦
        self.assertFalse(mm.judge_task(_task("t4a"), '{"verdict":"ready","reason":"可以做。"}')["passed"])
        self.assertFalse(mm.judge_task(_task("t4d"), '{"verdict":"ready","reason":"可以做。"}')["passed"])
        self.assertFalse(mm.judge_task(_task("t4c"), '{"verdict":"needs_align","reason":"缺输出电流。"}')["passed"])

    def test_triage_requires_reason_and_keyword(self):
        self.assertFalse(mm.judge_task(_task("t4a"), '{"verdict":"unsupported","reason":""}')["passed"])
        self.assertFalse(mm.judge_task(_task("t4b"), '{"verdict":"partial","reason":"只能做一小块。"}')["passed"])

    def test_triage_expect_matches_preflight(self):
        # 题干里的期望结论必须与工具真实 preflight 一致（防题干与工具漂移）
        from wishcast.api import preflight
        for t in [x for x in mm.TASKS if x["group"] == "t4"]:
            self.assertEqual([preflight(t["text"])["verdict"]], t["expect_verdicts"])

    def test_t4_system_uses_preflight_capability_table(self):
        sys_txt = mm.t4_system()
        self.assertIn("扩展坞", sys_txt)
        self.assertIn("蓝牙", sys_txt)
        self.assertIn("ready", sys_txt)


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
                 "summary": {"passed": len(tasks), "total": len(tasks)}},
                {"id": "minimax", "vendor": "MiniMax", "model": "MiniMax-M2",
                 "status": "skipped_no_key(MINIMAX_API_KEY)", "results": {}},
            ],
        }
        md = mm.render_markdown(res, tasks)
        self.assertIn("| 深度求索 | deepseek-chat | 6/6 | 6/6 | 60/30 | — |", md)
        self.assertIn("跳过", md)
        self.assertIn("全绿 1 家", md)

    def test_render_markdown_all_four_groups(self):
        res = {"meta": {"date": "2026-12-28T00:00:00", "wishcast_version": "0.1.0", "temperature": 0},
               "providers": [{"id": "deepseek", "vendor": "深度求索", "model": "deepseek-chat",
                              "status": "ok", "results": {}, "summary": {"passed": 0, "total": 20}}]}
        md = mm.render_markdown(res, mm.TASKS)
        self.assertIn("| 厂商 | 模型 | T1 翻译 | T2 补齐 | T3 判读 | T4 分诊 | 合计 | tokens 入/出 | 失败项 |", md)
        self.assertIn("20 题", md)
        self.assertIn("T1 翻译 6 / T2 补齐 4 / T3 判读 6 / T4 分诊 4", md)


    def test_merge_results_replaces_same_id_and_keeps_others(self):
        old = {
            "meta": {"date": "2026-12-28T00:00:00", "tasks": [{"id": "t1a", "group": "t1"}]},
            "providers": [
                {"id": "deepseek", "vendor": "深度求索", "model": "deepseek-chat",
                 "status": "ok", "results": {"t1a": {"passed": True}}, "summary": {"passed": 1, "total": 1}},
                {"id": "moonshot", "vendor": "月之暗面 Kimi", "model": "kimi-k2-0905-preview",
                 "status": "ok", "results": {}, "summary": {"passed": 0, "total": 1}},
            ],
        }
        new = {
            "meta": {"date": "2026-12-28T01:00:00", "tasks": [{"id": "t1a", "group": "t1"}]},
            "providers": [
                {"id": "moonshot", "vendor": "月之暗面 Kimi", "model": "kimi-k3",
                 "status": "ok", "results": {"t1a": {"passed": True}}, "summary": {"passed": 1, "total": 1}},
                {"id": "qwen", "vendor": "通义千问", "model": "qwen-plus",
                 "status": "ok", "results": {"t1a": {"passed": True}}, "summary": {"passed": 1, "total": 1}},
            ],
        }
        m = mm.merge_results(old, new)
        ids = [r["id"] for r in m["providers"]]
        self.assertEqual(ids, ["deepseek", "moonshot", "qwen"])  # 原位置替换，新厂商追加
        mo = [r for r in m["providers"] if r["id"] == "moonshot"][0]
        self.assertEqual(mo["model"], "kimi-k3")  # 同 id 整条换新，不残留旧模型
        self.assertEqual(m["providers"][0]["id"], "deepseek")  # 旧行保留
        self.assertEqual(m["meta"]["date"], "2026-12-28T01:00:00")

    def test_merge_results_same_model_keeps_other_tasks(self):
        # 同模型只重跑 t1 组：t2/t3 的旧结果保留，summary 按全部 20 题重算
        old = {
            "meta": {"tasks": [{"id": "t1a", "group": "t1"}, {"id": "t2a", "group": "t2"}]},
            "providers": [{"id": "moonshot", "vendor": "月之暗面 Kimi", "model": "kimi-k3",
                           "status": "ok",
                           "results": {"t1a": {"passed": False}, "t2a": {"passed": True}},
                           "summary": {"passed": 1, "total": 2}}],
        }
        new = {
            "meta": {"tasks": [{"id": "t1a", "group": "t1"}]},
            "providers": [{"id": "moonshot", "vendor": "月之暗面 Kimi", "model": "kimi-k3",
                           "status": "ok", "temperature": 1,
                           "results": {"t1a": {"passed": True}},
                           "summary": {"passed": 1, "total": 1}}],
        }
        m = mm.merge_results(old, new)
        rec = m["providers"][0]
        self.assertTrue(rec["results"]["t1a"]["passed"])   # 本次覆盖
        self.assertTrue(rec["results"]["t2a"]["passed"])   # 旧结果保留
        self.assertEqual(rec["summary"], {"passed": 2, "total": 2})

    def test_merge_results_different_model_replaces_all(self):
        old = {
            "meta": {"tasks": [{"id": "t1a", "group": "t1"}, {"id": "t2a", "group": "t2"}]},
            "providers": [{"id": "moonshot", "vendor": "月之暗面 Kimi", "model": "kimi-k3",
                           "status": "ok", "results": {"t1a": {"passed": True}, "t2a": {"passed": True}},
                           "summary": {"passed": 2, "total": 2}}],
        }
        new = {
            "meta": {"tasks": [{"id": "t1a", "group": "t1"}]},
            "providers": [{"id": "moonshot", "vendor": "月之暗面 Kimi", "model": "kimi-k3.1-pro",
                           "status": "ok", "results": {"t1a": {"passed": True}},
                           "summary": {"passed": 1, "total": 1}}],
        }
        m = mm.merge_results(old, new)
        rec = m["providers"][0]
        self.assertEqual(rec["model"], "kimi-k3.1-pro")
        self.assertNotIn("t2a", rec["results"])  # 换模型后不混旧模型结果
        self.assertEqual(rec["summary"], {"passed": 1, "total": 2})  # 缺的题算未通过

    def test_merge_results_unions_tasks(self):
        old = {"meta": {"tasks": [{"id": "t1a", "group": "t1"}, {"id": "t4a", "group": "t4"}]}, "providers": []}
        new = {"meta": {"tasks": [{"id": "t1a", "group": "t1"}, {"id": "t3a", "group": "t3"}]}, "providers": []}
        m = mm.merge_results(old, new)
        self.assertEqual([t["id"] for t in m["meta"]["tasks"]], ["t1a", "t3a", "t4a"])

    def test_merge_results_recomputes_temperatures(self):
        # 合并后 temperatures 要覆盖所有已合并厂商，否则表头漏标 Kimi 等已知 temperature=1 的模型
        old = {"meta": {"tasks": [], "temperatures": {"deepseek": 0, "moonshot": 1}},
               "providers": [{"id": "deepseek", "model": "x", "status": "ok", "temperature": 0, "results": {}},
                             {"id": "moonshot", "model": "y", "status": "ok", "temperature": 1, "results": {}}]}
        new = {"meta": {"tasks": [], "temperatures": {"ark-glm53": 1}},
               "providers": [{"id": "ark-glm53", "model": "glm", "status": "ok", "temperature": 1, "results": {}}]}
        m = mm.merge_results(old, new)
        self.assertEqual(m["meta"]["temperatures"], {"deepseek": 0, "moonshot": 1, "ark-glm53": 1})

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
            self.assertIn("| 深度求索 | deepseek-chat | 1/1 | 1/1 | 1/2 | — |", text)


class TestChatAgainstLocalServer(unittest.TestCase):
    """不联网:起一个本地假 OpenAI 兼容端点,验证 chat()/run_matrix() 的请求格式与链路。"""

    @classmethod
    def setUpClass(cls):
        import http.server
        import threading

        cls.seen: list[dict] = []
        cls.seen_count: dict = {}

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
                if body.get("model") == "rate-limit-model":
                    if cls.seen_count.get("rl", 0) == 0:
                        cls.seen_count["rl"] = 1
                        payload = {"error": {"message": "RPM rate limit, limit: 3"}}
                        data = json.dumps(payload).encode("utf-8")
                        self.send_response(429)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return
                if body.get("model") == "flaky-model":
                    # 方舟刚开通时偶发 404 ModelNotOpen：第一次失败，第二次成功
                    if cls.seen_count.get("flaky", 0) == 0:
                        cls.seen_count["flaky"] = 1
                        payload = {"error": {"code": "ModelNotOpen",
                                             "message": "has not activated the model"}}
                        data = json.dumps(payload).encode("utf-8")
                        self.send_response(404)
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

    def test_provider_temperature_override(self):
        # kimi-k3 只接受 temperature=1；厂商配置可覆盖，默认仍是 0
        import os
        env_name = "WISHCAST_MATRIX_TEST_KEY"
        os.environ[env_name] = "sk-fake"
        try:
            all_prov = {"fake": {"vendor": "假厂商", "base_url": self._base(),
                                 "model": "fake-model", "key_env": env_name, "temperature": 1}}
            out = mm.run_matrix(["fake"], all_prov, [_task("t3a")], timeout=5, max_tokens=100,
                                retries=0, progress=False)
        finally:
            os.environ.pop(env_name, None)
        self.assertEqual(self.seen[-1]["body"]["temperature"], 1)
        self.assertEqual(out["providers"][0]["temperature"], 1)
        self.assertEqual(out["meta"]["temperatures"], {"fake": 1})
        md = mm.render_markdown(out, [_task("t3a")])
        self.assertIn("fake 用 temperature=1", md)

    def test_429_retry_with_wait(self):
        r = mm.chat(self._base(), "sk-test", "rate-limit-model",
                    [{"role": "user", "content": "x"}], timeout=5, retries=1, retry_wait=0.05)
        self.assertTrue(r["ok"], r.get("error"))
        self.assertIn("verdict", r["content"])

    def test_modelnotopen_retry_then_ok(self):
        r = mm.chat(self._base(), "sk-test", "flaky-model",
                    [{"role": "user", "content": "x"}], timeout=5, retries=2)
        self.assertTrue(r["ok"], r.get("error"))
        self.assertIn("verdict", r["content"])

    def test_provider_extra_body_passthrough(self):
        # 厂商私有开关（豆包 thinking.disabled）经 extra_body 合并进请求体，且不能覆盖核心字段
        import os
        env_name = "WISHCAST_MATRIX_TEST_KEY"
        os.environ[env_name] = "sk-fake"
        try:
            all_prov = {"fake": {"vendor": "假厂商", "base_url": self._base(),
                                 "model": "fake-model", "key_env": env_name,
                                 "extra_body": {"thinking": {"type": "disabled"},
                                                "model": "hijack", "stream": True}}}
            mm.run_matrix(["fake"], all_prov, [_task("t3a")], timeout=5, max_tokens=100,
                          retries=0, progress=False)
        finally:
            os.environ.pop(env_name, None)
        body = self.seen[-1]["body"]
        self.assertEqual(body.get("thinking"), {"type": "disabled"})
        self.assertEqual(body["model"], "fake-model")
        self.assertFalse(body["stream"])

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

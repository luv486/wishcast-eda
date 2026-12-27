"""--llm 可选解析增强（B 方案）单测：钉住四件事不漂。

1. 原话依据：数字必须能在原话里找到（含 500mA↔0.5A、1秒↔1000ms、中文数字 三点三伏/五百毫安）；
   编造、超范围、串类型、未知字段全部拒绝。
2. 一致性：buck 却升压 / boost 却降压 拒绝；sensor_node 无外设词依据不采信。
3. 回退：接口错、坏 JSON、校验不过 —— 一律回退规则解析，原因/问题写进 meta，不静默。
4. 接线：默认不调模型（无 llm_parse.json）；开了 --llm 才写；没 key 报用法错退出 2。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wishcast import cli  # noqa: E402
from wishcast.llm import (LlmError, apply_fields, build_messages, cn_to_number,  # noqa: E402
                          grounding_numbers, llm_config, parse_wish_llm,
                          validate_fields)
from wishcast.parser import parse_wish  # noqa: E402
from wishcast.preflight import preflight  # noqa: E402


COLLOQ = "充电宝 3.7 伏升到 5 伏，带得动 1 安的小风扇"
COLLOQ_JSON = json.dumps({"board_type": "boost", "input_voltage_v": 3.7,
                          "output_voltage_v": 5, "output_current_a": 1,
                          "period_ms": None, "max_cost_cny": None,
                          "board_size_mm": None}, ensure_ascii=False)


def _fake_chat(content="", ok=True, error=None, ms=12, usage=None):
    def _fn(cfg, messages, timeout=None):
        _fn.calls.append({"cfg": cfg, "messages": messages, "timeout": timeout})
        return {"ok": ok, "content": content, "error": error, "ms": ms,
                "usage": usage or {"prompt_tokens": 100, "completion_tokens": 30}}
    _fn.calls = []
    return _fn


CFG = {"api_key": "sk-test-secret", "base_url": "http://127.0.0.1:1/v1", "model": "fake-model"}


class TestGrounding(unittest.TestCase):
    def test_units_and_conversions(self):
        g = grounding_numbers("12V输入，3.3V/500mA输出，周期 1 秒，预算不超过 5 元，尺寸 30x25mm")
        self.assertIn(12.0, g["volts"])
        self.assertIn(3.3, g["volts"])
        self.assertIn(0.5, g["amps"])
        self.assertIn(1000.0, g["ms"])
        self.assertIn(5.0, g["cny"])
        self.assertIn((30.0, 25.0), g["size"])
        g2 = grounding_numbers("3.7V 升到 5V，1.2A，500 毫秒")
        self.assertIn(1.2, g2["amps"])
        self.assertIn(500.0, g2["ms"])

    def test_mA_not_misread_as_A(self):
        g = grounding_numbers("500mA")
        self.assertEqual(g["amps"], {0.5})

    def test_cn_numbers(self):
        self.assertEqual(cn_to_number("五"), 5.0)
        self.assertEqual(cn_to_number("十二"), 12.0)
        self.assertEqual(cn_to_number("二十四"), 24.0)
        self.assertEqual(cn_to_number("三点三"), 3.3)
        self.assertEqual(cn_to_number("五百"), 500.0)
        self.assertIsNone(cn_to_number("很多"))
        g = grounding_numbers("充电宝 三点七伏 升到 五伏，带得动 一安，周期 两秒")
        self.assertIn(3.7, g["volts"])
        self.assertIn(5.0, g["volts"])
        self.assertIn(1.0, g["amps"])
        self.assertIn(2000.0, g["ms"])


class TestValidate(unittest.TestCase):
    def test_valid_fields_pass(self):
        f, issues = validate_fields(json.loads(COLLOQ_JSON), COLLOQ)
        self.assertEqual(issues, [])
        self.assertEqual(f["board_type"], "boost")
        self.assertEqual(f["input_voltage_v"], 3.7)
        self.assertEqual(f["output_current_a"], 1.0)

    def test_fabricated_number_rejected(self):
        obj = {"board_type": "boost", "input_voltage_v": 3.7,
               "output_voltage_v": 5, "output_current_a": 2}
        _, issues = validate_fields(obj, COLLOQ)
        self.assertTrue(any("output_current_a" in s and "依据" in s for s in issues), issues)

    def test_unknown_key_and_string_number_rejected(self):
        _, issues = validate_fields({"board_type": "boost", "magic": 1}, COLLOQ)
        self.assertTrue(any("未知字段 magic" in s for s in issues), issues)
        _, issues = validate_fields({"input_voltage_v": "3.7"}, COLLOQ)
        self.assertTrue(any("不是数字" in s for s in issues), issues)

    def test_out_of_range_rejected(self):
        _, issues = validate_fields({"input_voltage_v": 120}, "120V输入")
        self.assertTrue(any("超出合理范围" in s for s in issues), issues)

    def test_cost_and_size_and_period(self):
        text = "12V输入，3.3V/500mA输出，周期 1 秒，预算不超过 5 元，尺寸不超过 30x25mm"
        ok = {"max_cost_cny": 5, "board_size_mm": [25, 30], "period_ms": 1000}
        f, issues = validate_fields(ok, text)
        self.assertEqual(issues, [])
        self.assertEqual(f["board_size_mm"], [30.0, 25.0])  # 统一长边在前
        bad = {"max_cost_cny": 6, "board_size_mm": [30, 20], "period_ms": 2000}
        _, issues = validate_fields(bad, text)
        self.assertEqual(len([s for s in issues if "找不到依据" in s]), 3, issues)

    def test_topo_direction_conflict_rejected(self):
        _, issues = validate_fields({"board_type": "buck", "input_voltage_v": 3.7,
                                     "output_voltage_v": 5}, COLLOQ)
        self.assertTrue(any("方向矛盾" in s for s in issues), issues)
        _, issues = validate_fields({"board_type": "boost", "input_voltage_v": 12,
                                     "output_voltage_v": 5}, "12V 转 5V")
        self.assertTrue(any("方向矛盾" in s for s in issues), issues)

    def test_all_null_rejected(self):
        _, issues = validate_fields({"board_type": "generic", "input_voltage_v": None}, COLLOQ)
        self.assertEqual(issues, ["模型没有给出任何可用字段"])


class TestParseWishLlm(unittest.TestCase):
    def test_colloquial_text_rules_fail_llm_fixes(self):
        base = parse_wish(COLLOQ)
        self.assertEqual(base.board_type, "generic")
        self.assertIsNone(base.power.input_voltage_v)
        chat = _fake_chat(COLLOQ_JSON)
        spec, meta = parse_wish_llm(COLLOQ, cfg=CFG, chat_fn=chat)
        self.assertEqual(meta["used"], "llm")
        self.assertEqual(spec.board_type, "boost")
        self.assertIn("boost", spec.functions)
        self.assertEqual(spec.power.input_voltage_v, 3.7)
        self.assertEqual(spec.power.output_voltage_v, 5.0)
        self.assertEqual(spec.power.output_current_a, 1.0)
        self.assertEqual(meta["fields"]["board_type"], "boost")
        self.assertNotIn("sk-test-secret", json.dumps(meta, ensure_ascii=False))
        # 发给模型的消息带原话
        self.assertIn(COLLOQ, chat.calls[0]["messages"][1]["content"])

    def test_fabricated_number_falls_back_to_rules(self):
        bad = json.dumps({"board_type": "boost", "input_voltage_v": 3.7,
                          "output_voltage_v": 5, "output_current_a": 3})
        spec, meta = parse_wish_llm(COLLOQ, cfg=CFG, chat_fn=_fake_chat(bad))
        self.assertEqual(meta["used"], "rule_fallback")
        self.assertIn("校验未通过", meta["reason"])
        self.assertTrue(any("依据" in s for s in meta["issues"]))
        # 回退必须得到与规则解析完全一致的结果
        self.assertEqual(spec.to_dict(), parse_wish(COLLOQ).to_dict())

    def test_bad_json_falls_back(self):
        spec, meta = parse_wish_llm(COLLOQ, cfg=CFG, chat_fn=_fake_chat("我觉得是升压，5V。"))
        self.assertEqual(meta["used"], "rule_fallback")
        self.assertIn("JSON", meta["reason"])
        self.assertEqual(spec.to_dict(), parse_wish(COLLOQ).to_dict())

    def test_api_error_falls_back(self):
        spec, meta = parse_wish_llm(COLLOQ, cfg=CFG,
                                    chat_fn=_fake_chat(ok=False, error="HTTP 500: boom"))
        self.assertEqual(meta["used"], "rule_fallback")
        self.assertIn("接口错误", meta["reason"])
        self.assertEqual(spec.to_dict(), parse_wish(COLLOQ).to_dict())

    def test_sensor_node_without_evidence_rejected(self):
        text = "5V 做个显示温湿度的小板"
        bad = json.dumps({"board_type": "sensor_node", "input_voltage_v": 5,
                          "output_voltage_v": None, "output_current_a": None})
        # 规则能认出「温湿度」时 sensor_node 有依据；换一句规则认不出外设的
        text2 = "5V 做个看着舒服的小板"
        spec, meta = parse_wish_llm(text2, cfg=CFG, chat_fn=_fake_chat(bad))
        self.assertEqual(meta["used"], "rule_fallback")
        self.assertTrue(any("sensor_node" in s for s in meta["issues"]))
        # 有依据的照常采用
        spec_ok, meta_ok = parse_wish_llm(text, cfg=CFG, chat_fn=_fake_chat(bad))
        self.assertEqual(meta_ok["used"], "llm")
        self.assertEqual(spec_ok.board_type, "sensor_node")

    def test_default_rule_parse_unchanged_and_meta_no_key(self):
        spec, meta = parse_wish_llm(COLLOQ, cfg=CFG, chat_fn=_fake_chat(COLLOQ_JSON))
        self.assertEqual(meta["usage"], {"prompt_tokens": 100, "completion_tokens": 30})
        self.assertNotIn("api_key", meta)
        self.assertNotIn("sk-test", json.dumps(meta, ensure_ascii=False))

    def test_missing_key_raises_llm_error(self):
        with mock.patch.dict(os.environ, {"WISHCAST_LLM_API_KEY": "", "DEEPSEEK_API_KEY": ""}, clear=False):
            self.assertIsNone(llm_config())
            with self.assertRaises(LlmError) as ctx:
                parse_wish_llm(COLLOQ)
            self.assertIn("WISHCAST_LLM_API_KEY", str(ctx.exception))

    def test_config_env_override(self):
        cfg = llm_config({"WISHCAST_LLM_API_KEY": "sk-x", "WISHCAST_LLM_MODEL": "m1",
                          "WISHCAST_LLM_BASE_URL": "http://x/v1", "WISHCAST_LLM_TIMEOUT": "9"})
        self.assertEqual(cfg, {"api_key": "sk-x", "base_url": "http://x/v1",
                               "model": "m1", "timeout": 9})
        self.assertEqual(llm_config({"DEEPSEEK_API_KEY": "sk-d"})["base_url"],
                         "https://api.deepseek.com/v1")


class TestPreflightWithSpec(unittest.TestCase):
    def test_llm_spec_turns_rejected_wish_into_generatable(self):
        text = "把 3.7V 升成 5V/1A 输出"
        pf_rule = preflight(text)
        self.assertEqual(pf_rule["verdict"], "unsupported")  # 规则认不出输入电压与拓扑
        good = json.dumps({"board_type": "boost", "input_voltage_v": 3.7,
                           "output_voltage_v": 5, "output_current_a": 1})
        spec, meta = parse_wish_llm(text, cfg=CFG, chat_fn=_fake_chat(good))
        pf_llm = preflight(text, spec=spec, parse_meta=meta)
        self.assertNotEqual(pf_llm["verdict"], "unsupported")
        self.assertEqual(pf_llm["parsed"]["board_type"], "boost")
        self.assertEqual(pf_llm["parsed"]["power"]["input_voltage_v"], 3.7)
        self.assertEqual(pf_llm["parse"]["used"], "llm")
        self.assertEqual(pf_llm["parse"]["model"], "fake-model")

    def test_unknown_terms_kept_conservatively(self):
        # 模型补了字段，但原话里规则认不出的词不删：预检最多到 needs_align，不假装 ready
        text = "把 3.7V 升成 5V/1A 输出"
        good = json.dumps({"board_type": "boost", "input_voltage_v": 3.7,
                           "output_voltage_v": 5, "output_current_a": 1})
        spec, meta = parse_wish_llm(text, cfg=CFG, chat_fn=_fake_chat(good))
        pf = preflight(text, spec=spec, parse_meta=meta)
        self.assertEqual(pf["verdict"], "needs_align")
        self.assertIn("升成", pf["summary"]["unknown_terms"])


class _FakeServer:
    """本地假 OpenAI 兼容端点：按顺序吐出预设 content。"""

    def __init__(self):
        import http.server

        outer = self
        self.queue: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                content = outer.queue.pop(0) if outer.queue else "{}"
                data = json.dumps({
                    "choices": [{"message": {"role": "assistant", "content": content}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TestCliLlm(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = _FakeServer()

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def _run(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(argv)
        return code, buf.getvalue()

    def test_cli_llm_uses_model_fields_and_writes_meta(self):
        self.srv.queue = [COLLOQ_JSON]
        env = {"WISHCAST_LLM_API_KEY": "sk-test", "WISHCAST_LLM_BASE_URL": self.srv.base_url(),
               "WISHCAST_LLM_MODEL": "fake-model"}
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, env, clear=False):
            out = Path(td) / "out"
            code, text = self._run([COLLOQ, "--backend", "mock", "--no-pcb", "--llm",
                                    "--out", str(out)])
            self.assertEqual(code, 0, text)
            self.assertIn("解析增强（--llm，fake-model）：采用模型字段", text)
            meta = json.loads((out / "llm_parse.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["used"], "llm")
            spec = json.loads((out / "spec.json").read_text(encoding="utf-8"))
            self.assertEqual(spec["board_type"], "boost")
            self.assertEqual(spec["power"]["input_voltage_v"], 3.7)
            self.assertEqual(spec["power"]["output_current_a"], 1.0)

    def test_cli_without_llm_never_calls_model(self):
        self.srv.queue = []
        env = {"WISHCAST_LLM_API_KEY": "sk-test", "WISHCAST_LLM_BASE_URL": self.srv.base_url(),
               "WISHCAST_LLM_MODEL": "fake-model"}
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, env, clear=False):
            out = Path(td) / "out"
            code, text = self._run(["12V输入，3.3V/500mA稳压输出", "--backend", "mock",
                                    "--no-pcb", "--out", str(out)])
            self.assertEqual(code, 0, text)
            self.assertFalse((out / "llm_parse.json").exists())
            self.assertNotIn("--llm", text)

    def test_cli_llm_without_key_exits_2(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"WISHCAST_LLM_API_KEY": "", "DEEPSEEK_API_KEY": ""},
                                clear=False):
            out = Path(td) / "out"
            code, text = self._run([COLLOQ, "--backend", "mock", "--no-pcb", "--llm",
                                    "--out", str(out)])
            self.assertEqual(code, 2)
            self.assertIn("--llm 无法使用", text)
            self.assertFalse((out / "spec.json").exists())

    def test_cli_llm_preflight_json_clean(self):
        self.srv.queue = [COLLOQ_JSON]
        env = {"WISHCAST_LLM_API_KEY": "sk-test", "WISHCAST_LLM_BASE_URL": self.srv.base_url(),
               "WISHCAST_LLM_MODEL": "fake-model"}
        with mock.patch.dict(os.environ, env, clear=False):
            code, text = self._run([COLLOQ, "--preflight", "--llm", "--json"])
        self.assertEqual(code, 0)
        obj = json.loads(text)  # --json 时标准输出必须仍是纯 JSON
        self.assertEqual(obj["parsed"]["board_type"], "boost")
        self.assertEqual(obj["parse"]["used"], "llm")

    def test_apply_fields_keeps_unrelated_functions(self):
        base = parse_wish("12V输入，3.3V/500mA稳压输出，带OLED显示和I2C温湿度传感器")
        self.assertIn("display_oled", base.functions)
        spec = apply_fields(base, base.raw_text, {"board_type": "buck"})
        self.assertIn("buck", spec.functions)
        self.assertIn("display_oled", spec.functions)
        self.assertIn("mcu", spec.functions)


if __name__ == "__main__":
    unittest.main(verbosity=2)

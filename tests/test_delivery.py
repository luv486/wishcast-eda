"""交付结论单测：钉住"报告会不会骗人"。

A 类问题的共同点是 **exit 0 + 报告里出现 PASS，但用户要的东西没得到**。
这组测试不测"某块板好不好"，只测**结论有没有如实反映已经知道的事实**：

1. 已知道的缺陷（电气错 / PCB 失败 / 引脚名单判缺陷 / 器件悬空）→ 必须 DEFECT、退出码 1
2. 没验成（DRC 没跑起来 / 后端崩溃）→ 必须 UNVERIFIED、退出码 3，**不许**混成"有缺陷"
   （混了人就会拿空 blockers 去查不存在的冲突，2026-12-11 那次耗了半天的原因）
3. 待定 / 名单未收录 / 质量降级 → 不阻断，但必须出现在结论里（不许安静）
4. mock 产物 → 明确写"没有原理图、没有 PCB"，不许和真机达成混成一个词
5. 需求里做不了的部分（partial）→ 带进结论，并说"板子上不会有"

另有一段用 out/ds1_v45、out/ds1_v38 的真实产物回放（out/ 不进 git，没有就跳过）：
v45 是"只有 1 个待定脚"的真实情形 —— 修前判 PASS 全绿，修后必须 READY 但带遗留项。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.delivery import EXIT_BY_STATE, format_lines, judge  # noqa: E402


def _report(passed=3, total=3, errors=0, warnings=0, failed=None):
    checks = [{"rule": r, "level": "error", "passed": False, "detail": ""}
              for r in (failed or [])]
    checks += [{"rule": "R_ok", "level": "info", "passed": True, "detail": ""}]
    return {"checks": checks,
            "summary": {"passed": passed, "total": total, "errors": errors,
                        "warnings": warnings,
                        "verdict": "PASS" if not errors else "FAIL"}}


def _art(pcb=None, pin=None, unwired=None, simulated=False):
    return {"simulated": simulated, "pcb": pcb or {}, "pin_check": pin or {},
            "unwired_refs": unwired or []}


def _pincls(allow=0, forbid=0, decide=0, unknown=0, inject=None):
    return {"unruled": {"classified": {
        "allow": allow, "forbid": forbid, "decide": decide, "unknown": unknown,
        "injectMissed": inject or [], "injectFailed": len(inject or []),
    }}}


class TestStates(unittest.TestCase):
    def test_clean_is_ready_exit0(self):
        dv = judge(_report(), _art(pcb={"verdict": "PASS"},
                                   pin=_pincls(allow=38)))
        self.assertEqual(dv["state"], "READY")
        self.assertEqual(dv["exit"], 0)
        self.assertIn("达成", dv["headline"])

    def test_elec_error_is_defect_exit1(self):
        dv = judge(_report(passed=2, total=3, errors=1, failed=["R02_电容降额"]),
                   _art(pcb={"verdict": "PASS"}))
        self.assertEqual(dv["state"], "DEFECT")
        self.assertEqual(dv["exit"], 1)
        self.assertIn("R02_电容降额", dv["headline"] + str(dv["blocking"]))

    def test_pcb_failed_is_defect_exit1(self):
        """A2 核心：PCB 失败此前只打印、退出码仍是 0。"""
        dv = judge(_report(), _art(pcb={"verdict": "FAILED", "error": "布线 3 条未完成"}))
        self.assertEqual(dv["state"], "DEFECT")
        self.assertEqual(dv["exit"], 1)
        self.assertIn("布线 3 条未完成", str(dv["blocking"]))

    def test_size_over_limit_is_defect(self):
        """尺寸上限没满足不是「参考信息」：实测超限必须 DEFECT/exit 1，不许 READY。"""
        pcb = {"verdict": "PASS", "sizeLimit": {"limitMm": [25, 15], "actualMm": [30.82, 13.58],
                                                "ok": False, "fallbackUsed": True}}
        dv = judge(_report(), _art(pcb=pcb))
        self.assertEqual(dv["state"], "DEFECT")
        self.assertEqual(dv["exit"], 1)
        self.assertTrue(any(b["kind"] == "size_over_limit" for b in dv["blocking"]))
        self.assertIn("30.82×13.58", str(dv["blocking"]))

    def test_size_within_limit_not_blocking(self):
        pcb = {"verdict": "PASS", "sizeLimit": {"limitMm": [40, 35], "actualMm": [33.49, 13.81],
                                                "ok": True, "fallbackUsed": False}}
        dv = judge(_report(), _art(pcb=pcb))
        self.assertEqual(dv["state"], "READY")
        self.assertEqual(dv["blocking"], [])

    def test_pcb_unverified_is_unverified_exit3(self):
        """没验成 ≠ 有缺陷。退出码 3 才让 CI 知道该修环境而不是改板。"""
        dv = judge(_report(), _art(pcb={"verdict": "UNVERIFIED",
                                        "drcBlocked": "DRC 检查器没响应"}))
        self.assertEqual(dv["state"], "UNVERIFIED")
        self.assertEqual(dv["exit"], 3)
        self.assertIn("不能当通过", dv["headline"])
        self.assertEqual(dv["blocking"], [])

    def test_drc_blocked_without_verdict_is_unverified(self):
        """verdict 字段缺失但 drcBlocked 有值 —— 也得判未验成，不许当 PASS。"""
        dv = judge(_report(), _art(pcb={"drcBlocked": "窗口不在前台"}))
        self.assertEqual(dv["state"], "UNVERIFIED")
        self.assertEqual(dv["exit"], 3)

    def test_backend_note_without_artifacts_is_unverified(self):
        """A2 后半段：后端抛错被吞进 backend_note，此前同样 exit 0。"""
        dv = judge(_report(), None, backend_note="连接 EDA 客户端失败")
        self.assertEqual(dv["state"], "UNVERIFIED")
        self.assertEqual(dv["exit"], 3)
        self.assertIn("连接 EDA 客户端失败", str(dv["unverified"]))

    def test_defect_wins_over_unverified(self):
        """同时存在确定缺陷和未验成时判 DEFECT：确定的先修，环境问题其次。"""
        dv = judge(_report(passed=2, total=3, errors=1),
                   _art(pcb={"verdict": "UNVERIFIED", "drcBlocked": "x"}))
        self.assertEqual(dv["state"], "DEFECT")
        self.assertEqual(dv["exit"], 1)

    def test_mock_is_simulated_not_ready(self):
        """A4：mock 5/5 此前看着像产品效果。必须自报"没有原理图、没有 PCB"。"""
        dv = judge(_report(), _art(pcb={"verdict": "SIMULATED"}, simulated=True))
        self.assertEqual(dv["state"], "SIMULATED")
        self.assertEqual(dv["exit"], 0)
        self.assertIn("没有画原理图", dv["headline"])
        self.assertIn("lceda", dv["headline"])


class TestPinAudit(unittest.TestCase):
    def test_forbid_is_defect(self):
        """A7：名单判出缺陷此前只报不拦。"""
        dv = judge(_report(), _art(pcb={"verdict": "PASS"},
                                   pin=_pincls(allow=30, forbid=2)))
        self.assertEqual(dv["state"], "DEFECT")
        self.assertEqual(dv["exit"], 1)
        self.assertIn("不允许悬空", str(dv["blocking"]))

    def test_inject_missed_is_defect_and_says_fix_inject(self):
        inj = [{"ref": "U1", "pin": "8", "expect_net": "VCC"}]
        dv = judge(_report(), _art(pcb={"verdict": "PASS"},
                                   pin=_pincls(allow=20, forbid=1, inject=inj)))
        self.assertEqual(dv["state"], "DEFECT")
        txt = str(dv["blocking"])
        self.assertIn("注入", txt)
        self.assertIn("不是补名单", txt)  # 指错方向比不报更坏

    def test_inject_not_double_counted_as_allowlist_forbid(self):
        """注入失败已经算进 forbid 里，两处各说一次会让人以为有两个问题。"""
        inj = [{"ref": "U1", "pin": "8", "expect_net": "VCC"}]
        dv = judge(_report(), _art(pcb={"verdict": "PASS"},
                                   pin=_pincls(allow=20, forbid=1, inject=inj)))
        kinds = [b["kind"] for b in dv["blocking"]]
        self.assertEqual(kinds, ["inject_missed"])

    def test_decide_is_pending_not_blocking(self):
        """A6：待定脚不阻断交付，但必须出现在结论里 —— 不阻断不等于不说。"""
        dv = judge(_report(), _art(pcb={"verdict": "PASS"},
                                   pin=_pincls(allow=38, decide=1)))
        self.assertEqual(dv["state"], "READY")
        self.assertEqual(dv["exit"], 0)
        kinds = [p["kind"] for p in dv["pending"]]
        self.assertIn("float_decide", kinds)
        self.assertIn("拍板", str(dv["pending"]))

    def test_unknown_is_pending(self):
        dv = judge(_report(), _art(pcb={"verdict": "PASS"},
                                   pin=_pincls(allow=30, unknown=3)))
        self.assertEqual(dv["state"], "READY")
        self.assertIn("float_unknown", [p["kind"] for p in dv["pending"]])
        self.assertIn("未知不等于允许", str(dv["pending"]))

    def test_unwired_refs_is_defect(self):
        """器件悬空 = 功能缺失，DRC 与引脚复核都查不出来，只能靠这一条。"""
        dv = judge(_report(), _art(pcb={"verdict": "PASS"}, unwired=["U3", "U4"]))
        self.assertEqual(dv["state"], "DEFECT")
        self.assertIn("U3", str(dv["blocking"]))


class TestCapabilityAndQuality(unittest.TestCase):
    def test_not_covered_goes_into_conclusion(self):
        """A1：partial 的"做不了"必须进结论，措辞要拦住"别当成有"。"""
        dv = judge(_report(), _art(pcb={"verdict": "PASS"}),
                   capability={"verdict": "partial", "not_covered": ["USB", "蓝牙"]})
        self.assertEqual(dv["state"], "READY")
        self.assertEqual(dv["not_covered"], ["USB", "蓝牙"])
        txt = str(dv["pending"])
        self.assertIn("USB", txt)
        self.assertIn("别当成有", txt)

    def test_degraded_quality_is_pending(self):
        dv = judge(_report(), _art(pcb={"verdict": "PASS",
                                        "quality": {"grade": "DEGRADED",
                                                    "reasons": ["size_gate_missed"]}}))
        self.assertEqual(dv["state"], "READY")
        self.assertIn("pcb_degraded", [p["kind"] for p in dv["pending"]])
        self.assertIn("size_gate_missed", str(dv["pending"]))

    def test_ready_headline_must_not_swallow_degraded(self):
        """READY 也不许只说"PCB PASS"：DEGRADED 也是 PASS，档位却降了。

        v46 实测就是这个形状 —— PCB 印「通过（降级）」，headline 若只写 "PCB PASS"，
        读者只会记住"达成"，然后漏掉 2 项要注意。
        """
        dv = judge(_report(), _art(pcb={"verdict": "PASS",
                                        "quality": {"grade": "DEGRADED",
                                                    "reasons": ["profile_downgraded"]}}))
        self.assertIn("质量降级", dv["headline"])
        self.assertIn("另有 1 项要注意", dv["headline"])

    def test_pcb_skipped_is_pending_not_silent(self):
        dv = judge(_report(), {"pcb": None})
        self.assertIn("pcb_skipped", [p["kind"] for p in dv["pending"]])

    def test_repair_mode_does_not_blame_no_pcb_flag(self):
        """修复流程本来就不碰 PCB —— 说成"你加了 --no-pcb"是冤枉用户。"""
        dv = judge(_report(), {"backend": "lceda", "pin_check": {}}, mode="repair")
        self.assertIn("未重做", dv["headline"])
        self.assertNotIn("--no-pcb", dv["headline"])
        self.assertIn("修复流程", str(dv["pending"]))

    def test_evidence_keeps_raw_numbers_no_invention(self):
        dv = judge(_report(passed=2, total=3, errors=1),
                   _art(pcb={"verdict": "FAILED"}))
        ev = dv["evidence"]
        self.assertEqual(ev["elec_rules"], {"passed": 2, "total": 3, "errors": 1,
                                            "warnings": 0})
        self.assertEqual(ev["pcb_verdict"], "FAILED")
        self.assertIsNone(ev["pin_classified"])  # 没数据就是 None，不给 0

    def test_exit_codes_are_only_0_1_3(self):
        """退出码只有三种语义，不许出现 2（那是用法错的保留值）。"""
        self.assertEqual(EXIT_BY_STATE, {"READY": 0, "SIMULATED": 0,
                                         "DEFECT": 1, "UNVERIFIED": 3})


class TestFormatting(unittest.TestCase):
    def test_every_bucket_is_printed(self):
        inj = [{"ref": "U1", "pin": "8", "expect_net": "VCC"}]
        dv = judge(_report(passed=2, total=3, errors=1),
                   _art(pcb={"verdict": "UNVERIFIED", "drcBlocked": "x",
                             "quality": {"grade": "DEGRADED", "reasons": ["size_outlier"]}},
                        pin=_pincls(allow=20, forbid=1, decide=1, unknown=1, inject=inj),
                        unwired=["U9"]),
                   backend_note="客户端未登录",
                   capability={"not_covered": ["蓝牙"]})
        out = "\n".join(format_lines(dv))
        for token in ("交付：", "×", "?", "·", "蓝牙", "拍板", "没被名单收录"):
            self.assertIn(token, out)
        self.assertIn("有缺陷", out)  # blocking 优先于 unverified
        self.assertGreaterEqual(out.count("\n"), 4)


class TestLiveReplay(unittest.TestCase):
    """真实产物回放：结论必须和落盘的事实一致。out/ 不进 git，没有就跳过。"""

    def _load(self, run):
        p = ROOT / "out" / run / "eda_project.json"
        if not p.exists():
            self.skipTest(f"{run} 不存在（out/ 不进 git）")
        return json.loads(p.read_text(encoding="utf-8"))

    def test_v45_one_pending_pin_still_prints_it(self):
        """v45 实物：allow 38 / forbid 0 / decide 1 / unknown 0，verdict=PASS。

        修前这一跑的报告里只有一个"有待定"，其余全绿；修后结论仍是 READY，
        但必须把那个待定脚带出来 —— 不阻断不等于不说。
        """
        d = self._load("ds1_v45")
        dv = judge({"checks": [], "summary": {"passed": 57, "total": 57, "errors": 0,
                                              "warnings": 0}},
                   {"pcb": {"verdict": d.get("pcb_verdict"),
                            "quality": d.get("pcb_quality")},
                    "pin_check": d.get("pin_check") or {},
                    "unwired_refs": d.get("unwired_refs") or []})
        self.assertIn(dv["state"], ("READY", "DEFECT", "UNVERIFIED"))
        # 真实落盘里就是有 1 个待定，结论里必须有它
        cls = ((d.get("pin_check") or {}).get("unruled") or {}).get("classified") or {}
        if cls.get("decide"):
            self.assertIn("float_decide", [p["kind"] for p in dv["pending"]])

    def test_v38_size_gate_miss_is_pending(self):
        """v38 实物：四次抽签全 hit=false，面积却只偏 14.1% 判 OK。"""
        d = self._load("ds1_v38")
        q = d.get("pcb_quality") or {}
        dv = judge({"checks": [], "summary": {"passed": 57, "total": 57, "errors": 0,
                                              "warnings": 0}},
                   {"pcb": {"verdict": d.get("pcb_verdict"), "quality": q},
                    "pin_check": d.get("pin_check") or {}})
        if (q.get("detail") or {}).get("sizeGateHit") is False or q.get("grade") == "DEGRADED":
            self.assertIn("pcb_degraded", [p["kind"] for p in dv["pending"]])


class PinCheckGateTest(unittest.TestCase):
    """引脚复核没全对时不许 READY（2026-12-18 buck 实测 23/26 仍印"无已知缺陷"）。"""

    def test_pin_mismatch_blocks_ready(self):
        dv = judge(_report(), {
            "pcb": {"verdict": "SIMULATED"},
            "pin_check": {"total": 26, "matched": 23,
                          "mismatched": ["U1.7 期望 VIN，实得 空"]},
        })
        self.assertEqual(dv["state"], "DEFECT")
        self.assertEqual(dv["exit"], 1)
        self.assertIn("pin_check_mismatch", [b["kind"] for b in dv["blocking"]])

    def test_pin_all_matched_stays_ready(self):
        dv = judge(_report(), {
            "pcb": {"verdict": "SIMULATED"},
            "pin_check": {"total": 26, "matched": 26, "mismatched": []},
        })
        self.assertEqual(dv["state"], "READY")

    def test_pin_dict_without_counts_unchanged(self):
        """老产物/夹具 pin_check 只有 unruled 没有 total 时不得误判。"""
        dv = judge(_report(), {
            "pcb": {"verdict": "SIMULATED"},
            "pin_check": _pincls(allow=1),
        })
        self.assertEqual(dv["state"], "READY")


if __name__ == "__main__":
    unittest.main(verbosity=2)

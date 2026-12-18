"""真机证据摘要单测：钉住 B7（与 B4）—— 仓库里必须能核对验收表引用的每一次跑。

B7 的原始问题是：`docs/目标验收表.md` 十几处把 `out/ds1_vXX` 当证据，而 `out/`
在 `.gitignore` 里 —— 别人 clone 下来看到的是"证据在作者硬盘上"。

现在的约定：
- `docs/evidence/runs.json` 入库（只含可核对摘要），由 `tools/export_runs.py` 从
  `out/ds1_v*/eda_project.json` 生成
- 验收表里每个 `docs/evidence/runs.json#ds1_vNN` 锚点都能在文件里找到同名记录
- 验收表不再残留裸 `out/ds1_vNN` 引用（那种引用在仓库里点不开）
- 历史关键跑次的数值钉死（改动导出逻辑导致数值漂移时，必须先解释）
- README 里的统计口径（跑数 / PASS / 首抽命中）必须与 runs.json 算出来的一致
  —— 这就是 B4「5/5 读起来像整体成功率」的防复发线
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "docs" / "evidence" / "runs.json"
OTHER = ROOT / "docs" / "evidence" / "other_wishes.json"
EVIDENCE_README = ROOT / "docs" / "evidence" / "README.md"
ACCEPT = ROOT / "docs" / "目标验收表.md"
README = ROOT / "README.md"


def _by_run(runs, name):
    for r in runs:
        if r["run"] == name:
            return r
    raise AssertionError(f"runs.json 里没有 {name}")


class TestEvidenceSnapshot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(RUNS.read_text(encoding="utf-8"))
        cls.runs = cls.data["runs"]
        cls.by_run = {r["run"]: r for r in cls.runs}

    # ---- 结构 ---------------------------------------------------------

    def test_structure_and_ordering(self):
        self.assertEqual(set(self.data), {"meta", "runs"})
        self.assertEqual(self.data["meta"]["count"], len(self.runs))
        names = [r["run"] for r in self.runs]
        self.assertEqual(len(names), len(set(names)), "跑次名重复")
        keys = [(r["n"], r["run"]) for r in self.runs]
        self.assertEqual(keys, sorted(keys), "runs 未按 n 排序")
        for r in self.runs:
            self.assertRegex(r["run"], r"^ds1_v\d+")
            self.assertIn("verdict", r)

    def test_evidence_readme_explains_why_full_artifacts_are_not_committed(self):
        txt = EVIDENCE_README.read_text(encoding="utf-8")
        self.assertIn("runs.json", txt)
        self.assertIn("不入库", txt)
        self.assertIn("Gerber", txt)

    # ---- 验收表引用可解析（B7 的核心）--------------------------------

    def test_acceptance_table_anchors_all_resolve(self):
        table = ACCEPT.read_text(encoding="utf-8")
        anchors = re.findall(r"runs\.json#(ds1_v\d+)", table)
        self.assertGreater(len(anchors), 0, "验收表一个 runs.json 锚点都没有")
        missing = sorted({a for a in anchors if a not in self.by_run})
        self.assertEqual(missing, [], f"验收表引用了 runs.json 里没有的跑：{missing}")

    def test_acceptance_table_has_no_bare_out_paths(self):
        """仓库里没有 out/，验收表不许再写裸 out/ds1_vNN 当证据。"""
        table = ACCEPT.read_text(encoding="utf-8")
        bare = sorted(set(re.findall(r"out/ds1_v[\w]*", table)))
        self.assertEqual(bare, [], f"验收表仍有仓库里点不开的路径：{bare}")

    # ---- 关键跑次数值钉死 --------------------------------------------

    def test_ds1_v14_fallback_baseline_profile_missing(self):
        """v14 是"退到兜底档（37.4% 不在标准网格）"的那跑；质量门字段是后来才有的。"""
        r = self.by_run["ds1_v14"]
        self.assertEqual(r["verdict"], "PASS")
        self.assertIsNone(r["quality"]["grade"], "v14 当时还没有质量门，grade 应为空")
        self.assertEqual(r["viaSnapshot"], 4)
        self.assertEqual(len(r["sizeMm"]), 2)
        self.assertEqual(r["routing"]["done"], r["routing"]["total"])

    def test_ds1_v41_size_gate_hit_on_third_try(self):
        r = self.by_run["ds1_v41"]
        g = r["sizeGate"]
        self.assertTrue(g["hit"])
        self.assertEqual(len(g["tries"]), 3)
        self.assertEqual([t["hit"] for t in g["tries"]], [False, False, True])
        self.assertEqual(g["target"], [33.13, 32.89])
        self.assertEqual(g["tolPct"], 4)

    def test_ds1_v38_old_code_said_ok_while_gate_missed(self):
        """v38 是"四抽全不中却判 OK"的那块：摘要保留旧值，供人验证旧判定确实漏了。"""
        r = self.by_run["ds1_v38"]
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["quality"]["grade"], "OK")
        g = r["sizeGate"]
        self.assertFalse(g["hit"])
        self.assertEqual(len(g["tries"]), 4)
        self.assertEqual([t["hit"] for t in g["tries"]], [False] * 4)

    def test_ds1_v10_failed_but_checks_actually_ran(self):
        r = self.by_run["ds1_v10"]
        self.assertEqual(r["verdict"], "FAILED")
        self.assertTrue(r["drc"]["verified"])
        self.assertEqual(r["drc"]["errors"], 0)
        self.assertEqual(r["drc"]["blockers"], 24)
        self.assertIn("pcbError", r)

    def test_ds1_v12_kept_vias_and_clean_drc(self):
        r = self.by_run["ds1_v12"]
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["viaSnapshot"], 4)
        self.assertEqual(r["drc"]["errors"], 0)
        self.assertEqual(r["routing"]["done"], r["routing"]["total"])

    def test_ds1_v43_is_clean_delivery(self):
        r = self.by_run["ds1_v43"]
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["quality"]["grade"], "OK")
        self.assertEqual(r["sizeMm"], ["33.13", "32.63"])
        self.assertEqual(r["areaMm2"], 1081)
        self.assertEqual(r["drc"]["errors"], 0)

    def test_ds1_v45_records_routing_cost(self):
        r = self.by_run["ds1_v45"]
        self.assertEqual(r["sizeGate"]["chosen"], "hit")
        self.assertEqual(r["viaCount"], 21)
        self.assertEqual(r["traceLenMm"], 299.7)
        self.assertEqual(r["traceSegs"], 252)

    def test_ds1_v47_r_pin_decided_full_evidence(self):
        """v47 是 2026-12-18 补跑的真机证据：SHT30 第 7 脚 R 定案接 GND 后，58/58 且 decide 0。

        此前 v37→v43 一直是 `decide 1（U4.7 R）`；定案后规则 57→58，这一跑落盘应看到：
        `pin.total=58`、`matched=58`、`classified.decide=0`、`forbid=0`、`allow=38`、
        交付结论 READY（不是靠 DEGRADED 遮）。
        """
        r = self.by_run["ds1_v47"]
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["delivery_state"], "READY")
        self.assertEqual(r["quality"]["grade"], "OK")
        self.assertEqual(r["pin"]["matched"], 58)
        self.assertEqual(r["pin"]["total"], 58)
        self.assertEqual(r["pin"]["ruled"], 58)
        self.assertEqual(r["pin"]["unruled"], 38)
        self.assertEqual(r["pin"]["classified"]["decide"], 0)
        self.assertEqual(r["pin"]["classified"]["forbid"], 0)
        self.assertEqual(r["pin"]["classified"]["allow"], 38)
        self.assertEqual(r["sizeGate"]["chosen"], "hit")

    def test_ds1_v46_degraded_profile_downgrade(self):
        r = self.by_run["ds1_v46"]
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["quality"]["grade"], "DEGRADED")
        self.assertIn("profile_downgraded", r["quality"]["reasons"])
        self.assertEqual(r["profile"], "engine-default")
        self.assertEqual(r["viaCount"], 20)

    # ---- README 口径与证据一致（B4 防复发）--------------------------

    def test_readme_stats_match_evidence(self):
        """README 里的成功率必须能从 runs.json 算出来，防止再出现"5/5 像整体"。"""
        txt = README.read_text(encoding="utf-8").replace("**", "")
        n = len(self.runs)
        p = sum(1 for r in self.runs if r["verdict"] == "PASS")
        f = sum(1 for r in self.runs if r["verdict"] == "FAILED")
        none_v = sum(1 for r in self.runs if not r["verdict"])
        self.assertIn(f"{n} 跑：{p} PASS / {f} FAILED / {none_v} 无判定", txt)

        # 当前代 v40–v46
        cur = [r for r in self.runs if r["n"] >= 40]
        ok = sum(1 for r in cur if r["verdict"] == "PASS")
        self.assertIn(f"v{cur[0]['n']}–v{cur[-1]['n']} 是 {ok}/{len(cur)} PASS", txt)

        # 尺寸守门：首抽命中 / 4 抽命中 / 落空跑次
        gated = [r for r in self.runs if (r.get("sizeGate") or {}).get("tries")]
        first = sum(1 for r in gated if r["sizeGate"]["tries"][0]["hit"])
        any_hit = sum(1 for r in gated if any(t["hit"] for t in r["sizeGate"]["tries"]))
        misses = [r["run"].replace("ds1_", "") for r in gated
                  if not any(t["hit"] for t in r["sizeGate"]["tries"])]
        self.assertIn(f"{first}/{len(gated)}", txt)
        self.assertIn(f"{any_hit}/{len(gated)}", txt)
        self.assertIn(" / ".join(misses), txt)

    def test_readme_no_longer_claims_determinism_or_copper_solved(self):
        """B1 / B5 的两句过头话不得回流。"""
        txt = README.read_text(encoding="utf-8")
        self.assertNotIn("是确定性工具，同一输入永远同一输出", txt)
        self.assertNotIn("覆铜（GND）已解决", txt)
        self.assertIn("PCB 是概率能力", txt)
        self.assertIn("p≈0.67", txt)

    # ---- 非 DS1 的 11 次真机跑：泛化 + 重复性（2026-12-18）-------------

    def test_other_wishes_are_ready_and_clean(self):
        """11 次非 DS1 真机跑（升压 7 / 24V 降压 4）：全部 READY/exit 0、引脚全对、DRC 0。"""
        data = json.loads(OTHER.read_text(encoding="utf-8"))
        self.assertEqual(data["meta"]["count"], len(data["runs"]))
        by = {r["run"]: r for r in data["runs"]}
        want = ({f"boost_v{i}" for i in range(1, 8)}
                | {f"buck24_v{i}" for i in range(1, 5)})
        self.assertEqual(set(by), want)
        for name, rec in by.items():
            self.assertEqual(rec["delivery"]["state"], "READY", name)
            self.assertEqual(rec["delivery"]["exit"], 0, name)
            self.assertEqual(rec["pin"]["matched"], rec["pin"]["total"], name)
            self.assertEqual(rec["drc"]["errors"], 0, name)
            self.assertIn(rec["verdict"], ("PASS", "PASS_WITH_WARNING"), name)
            self.assertIn("wish", rec)
        self.assertEqual((by["boost_v1"]["pin"]["matched"], by["boost_v1"]["pin"]["total"]),
                         (17, 17))
        self.assertEqual((by["buck24_v1"]["pin"]["matched"], by["buck24_v1"]["pin"]["total"]),
                         (26, 26))
        self.assertEqual(by["buck24_v1"]["sizeMm"], ["23.09", "24.34"])

    def test_degraded_runs_are_pour_incomplete_only(self):
        """严格 verdict 不是 11/11 PASS：两跑覆铜只上一面，且只有这一个降级原因。"""
        data = json.loads(OTHER.read_text(encoding="utf-8"))
        degraded = [r for r in data["runs"] if r["verdict"] == "PASS_WITH_WARNING"]
        self.assertEqual([r["run"] for r in degraded], ["boost_v3", "boost_v7"])
        for r in degraded:
            self.assertEqual(r["quality"]["grade"], "DEGRADED", r["run"])
            self.assertEqual(r["quality"]["reasons"], ["pour_incomplete"], r["run"])
            # 降级了也还是交付 READY：板子能下能通，缺一面地平面不是阻断
            self.assertEqual(r["delivery"]["state"], "READY", r["run"])

    def test_degraded_detail_kept_after_gate_fix(self):
        """boost_v7 跑在质量门明细修复之后：降级也要有过孔/走线/面积（v3 是修前产物，None）。"""
        data = json.loads(OTHER.read_text(encoding="utf-8"))
        by = {r["run"]: r for r in data["runs"]}
        v7, v3 = by["boost_v7"], by["boost_v3"]
        self.assertEqual(v7["areaMm2"], 315.6)
        self.assertIsNotNone(v7["viaCount"])
        self.assertIsNotNone(v7["traceLenMm"])
        self.assertEqual(v7["quality"]["reasons"], ["pour_incomplete"])
        # 历史不补写：v3 落盘时过孔/走线/面积就是空
        self.assertIsNone(v3["areaMm2"])

    def test_stability_numbers_match_readme(self):
        """重复性口径：README 写的 9 PASS / 2 降级 与 9/11 必须和证据文件现算一致。"""
        data = json.loads(OTHER.read_text(encoding="utf-8"))
        runs = data["runs"]
        passes = sum(1 for r in runs if r["verdict"] == "PASS")
        warn = sum(1 for r in runs if r["verdict"] == "PASS_WITH_WARNING")
        self.assertEqual((passes, warn, len(runs)), (9, 2, 11))
        txt = README.read_text(encoding="utf-8")
        self.assertIn("9 PASS / 2 降级", txt)
        self.assertIn(f"{passes}/{len(runs)}", txt)
        self.assertIn("tools/stability_run.py", txt)
        # 并集口径（交付达成 11/11）也必须在文里，别只挑严格 verdict 或只挑 READY
        self.assertIn("11/11 交付 READY", txt)

    def test_other_wishes_readme_mentions_runs(self):
        txt = EVIDENCE_README.read_text(encoding="utf-8")
        self.assertIn("other_wishes.json", txt)
        self.assertIn("boost_v1", txt)
        self.assertIn("boost_v7", txt)
        self.assertIn("buck24_v4", txt)
        self.assertIn("stability_run.py", txt)

    # ---- 覆铜锚点修复后的验证跑：pour_anchor_runs.json（2026-12-18 晚）----

    ANCHOR = ROOT / "docs" / "evidence" / "pour_anchor_runs.json"

    def _anchor(self):
        return json.loads(self.ANCHOR.read_text(encoding="utf-8"))

    def test_anchor_runs_all_pass_first_round_two_sided(self):
        """最终代码 9 跑（升压 v14~v20 + 24V 降压 v5~v6）：全 PASS、覆铜 2/2、全部第 1 轮。"""
        data = self._anchor()
        self.assertEqual(data["meta"]["count"], len(data["runs"]))
        by = {r["run"]: r for r in data["runs"]}
        want = {f"boost_v{i}" for i in range(14, 21)} | {"buck24_v5", "buck24_v6"}
        self.assertEqual(set(by), want)
        for name, r in by.items():
            self.assertEqual(r["verdict"], "PASS", name)
            self.assertEqual(r["quality"]["grade"], "OK", name)
            self.assertEqual(r["pour"]["layers"], [1, 2], name)
            self.assertFalse(r["pour"]["rolledBack"], name)
            self.assertEqual(r["layoutRound"], 1, name)
            self.assertEqual(r["drc"]["errors"], 0, name)
            self.assertEqual(r["delivery"]["state"], "READY", name)
            self.assertEqual(r["delivery"]["exit"], 0, name)
            self.assertEqual(r["pin"]["matched"], r["pin"]["total"], name)
            log = r["pourAnchorLog"]
            self.assertTrue(isinstance(log, list) and len(log) >= 1, name)

    def test_anchor_placed_in_v19_v20_and_not_needed_elsewhere(self):
        """只有 v19/v20 真走了锚点落孔；其余 7 跑路由本来就有 GND 过孔、板子没被动过。"""
        by = {r["run"]: r for r in self._anchor()["runs"]}
        for name in ("boost_v19", "boost_v20"):
            a = by[name]["pour"]["anchor"]
            self.assertTrue(a["needed"], name)
            self.assertTrue(a["placed"], name)
            self.assertEqual(a["layersMissing"], [2], name)
            self.assertEqual(a["gndVia"], 0, name)
            self.assertGreaterEqual(a["clear"], 20, name)
            e = by[name]["pourAnchorLog"][0]
            self.assertTrue(e["placed"], name)
            self.assertEqual(e["viaId"], a["viaId"], name)
        self.assertEqual(by["boost_v19"]["pour"]["anchor"]["clear"], 109.14)
        self.assertEqual(by["boost_v20"]["pour"]["anchor"]["clear"], 101.07)
        self.assertEqual(by["boost_v19"]["pour"]["anchor"]["spot"], {"x": 944.65, "y": -182.85})
        self.assertEqual(by["boost_v20"]["pour"]["anchor"]["spot"], {"x": 256.59, "y": -508.78})
        for name, r in by.items():
            if name in ("boost_v19", "boost_v20"):
                continue
            a = r["pour"]["anchor"]
            self.assertFalse(a["needed"], name)
            self.assertFalse(a["placed"], name)
            self.assertEqual(a["why"], "all-layers-have-gnd", name)
            self.assertGreaterEqual(a["gndVia"], 1, name)

    def test_anchor_fix_docs_and_readme(self):
        """根因与修法要写进 README / 证据说明；「未修」的旧说法不许再留。"""
        txt = README.read_text(encoding="utf-8")
        for s in ("pour_anchor_runs.json", "覆铜缺面已定位并修复", "GND 锚点", "缝合过孔",
                  "109.14", "101.07"):
            self.assertIn(s, txt)
        self.assertNotIn("像是会话/工程级状态，未修", txt)
        ev = EVIDENCE_README.read_text(encoding="utf-8")
        for s in ("pour_anchor_runs.json", "boost_v19", "boost_v20", "9/9 PASS", "缝合过孔"):
            self.assertIn(s, ev)
        self.assertIn("| G49 |", ACCEPT.read_text(encoding="utf-8"))

if __name__ == "__main__":
    unittest.main(verbosity=2)

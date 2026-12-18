"""质量门单测：把「过了但降了档」判准，且不许乱判。

为什么需要这道门：2026-12-12 DS1 五跑里，四跑 std-grid 档 100% 落在标准线宽，
一跑退到 completion 兜底档（37.4% 是引擎默认的 9.54/8.82mil、耗时 3.4 倍）。
report 上两块都是 PASS，报价和返修率不是一回事。

这组测试钉三件事：
1. **该降的降**：退到非首选档、或超一成走线不在标准网格 → DEGRADED
2. **不该降的不降**：全标准档、边界 10.0%、只是多试了几档 → 一律 OK
   （`widthAttempts > 1` 是过程不是结果：首档 2 条错、同档重布过了，板子没降级）
3. **读不到就不判**：字段缺失时既不臆造合格也不臆造不合格
   —— 比判错更糟的是把「没查」伪装成「合格」

最后一段用 out/ds1_v13..v17 的真实数据回放，断言只有 v14 被判降级。
那些目录不进 git（out/ 被忽略），CI 上没有就跳过，不算失败。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import _OFF_GRID_MAX_PCT, _apply_quality_gate  # noqa: E402
from wishcast.cli import _quality_reason_text  # noqa: E402


def _res(profile="std-grid", rows=None, attempts=None, verdict="PASS", quality=None):
    r = {
        "verdict": verdict,
        "widthClasses": {"profile": profile} if profile else {},
        "widthGrid": {"rows": rows} if rows else {},
        "widthAttempts": attempts or [],
    }
    if quality is not None:
        r["quality"] = quality
    return r


def _row(mil, pct, on):
    return {"mil": mil, "pct": pct, "onGrid": on, "segs": 1, "lenMm": pct}


class TestShouldDegrade(unittest.TestCase):
    def test_fallback_profile(self):
        r = _apply_quality_gate(_res(profile="completion"))
        self.assertEqual(r["quality"]["grade"], "DEGRADED")
        self.assertIn("profile_downgraded", r["quality"]["reasons"])
        self.assertEqual(r["quality"]["detail"]["profile"], "completion")

    def test_off_grid_majority(self):
        rows = [_row(10, 62.6, True), _row(9.54, 19.5, False), _row(8.82, 17.9, False)]
        r = _apply_quality_gate(_res(rows=rows))
        self.assertEqual(r["quality"]["grade"], "DEGRADED")
        self.assertIn("off_grid_width", r["quality"]["reasons"])
        self.assertEqual(r["quality"]["detail"]["offGridPct"], 37.4)

    def test_both_reasons_keep_order(self):
        """v14 的真实组合：两条原因都要在，且不掺进「试了几档」这种过程项。"""
        rows = [_row(10, 62.6, True), _row(9.54, 19.5, False), _row(8.82, 17.9, False)]
        atts = [{"profile": p} for p in
                ("std-grid", "relaxed", "engine-default", "relaxed+escape", "completion")]
        r = _apply_quality_gate(_res(profile="completion", rows=rows, attempts=atts))
        self.assertEqual(r["quality"]["reasons"], ["profile_downgraded", "off_grid_width"])
        self.assertEqual(r["quality"]["detail"]["widthAttempts"], 5)

    def test_just_over_threshold(self):
        rows = [_row(10, 90 - _OFF_GRID_MAX_PCT - 0.1, True), _row(9.54, _OFF_GRID_MAX_PCT + 0.1, False)]
        r = _apply_quality_gate(_res(rows=rows))
        self.assertEqual(r["quality"]["grade"], "DEGRADED")


class TestShouldNotDegrade(unittest.TestCase):
    def test_all_standard(self):
        rows = [_row(20, 29.9, True), _row(15, 1.1, True), _row(10, 68.9, True)]
        r = _apply_quality_gate(_res(rows=rows))
        self.assertEqual(r["quality"]["grade"], "OK")
        self.assertEqual(r["quality"]["reasons"], [])
        self.assertEqual(r["quality"]["detail"]["onGridPct"], 99.9)

    def test_boundary_exactly_ten_percent(self):
        """阈值是「超过 10%」才降；正好 10% 不降 —— 边界写死在测试里，防止有人手抖改成 >=。"""
        rows = [_row(10, 90.0, True), _row(9.54, 10.0, False)]
        r = _apply_quality_gate(_res(rows=rows))
        self.assertEqual(r["quality"]["grade"], "OK")

    def test_multi_attempt_is_process_not_quality(self):
        """走了两档但最终 std-grid 且网格全命中：板子没降级，只是过程曲折。"""
        atts = [{"profile": "std-grid"}, {"profile": "std-grid"}]
        r = _apply_quality_gate(_res(attempts=atts))
        self.assertEqual(r["quality"]["grade"], "OK")
        self.assertEqual(r["quality"]["detail"]["widthAttempts"], 2)

    def test_failed_is_not_graded(self):
        """失败板不记 DEGRADED：否则「差一点就成」和「根本没通过」会混。"""
        r = _apply_quality_gate(_res(profile="completion", verdict="FAILED"))
        self.assertNotIn("quality", r)


class TestMissingEvidence(unittest.TestCase):
    def test_no_fields_no_verdict(self):
        """什么字段都没有：不写 quality。不臆造合格。"""
        r = _apply_quality_gate({"verdict": "PASS"})
        self.assertNotIn("quality", r)

    def test_unknown_profile_ignored(self):
        """profile 读不到（None）就只按网格判，不因为「没读到」判降级。"""
        rows = [_row(10, 100.0, True)]
        r = _apply_quality_gate(_res(profile=None, rows=rows))
        self.assertEqual(r["quality"]["grade"], "OK")

    def test_existing_degraded_is_merged(self):
        """覆铜缺面已经标了 DEGRADED，再加一条原因，不能把原来的冲掉。"""
        old = {"grade": "DEGRADED", "reasons": ["pour_incomplete"], "detail": {"want": 2, "got": 1}}
        r = _apply_quality_gate(_res(profile="completion", quality=old))
        self.assertEqual(r["quality"]["reasons"], ["pour_incomplete", "profile_downgraded"])
        self.assertEqual(r["quality"]["detail"]["got"], 1)
        self.assertEqual(r["quality"]["detail"]["profile"], "completion")

    def test_reason_text_never_swallows(self):
        """人话翻译遇到不认识的 reason 要原样印，不能变成空串。"""
        self.assertEqual(_quality_reason_text({"reasons": ["mystery"]}), "mystery")
        self.assertIn("completion", _quality_reason_text(
            {"reasons": ["profile_downgraded"], "detail": {"profile": "completion"}}))


class TestDegradedKeepsDetail(unittest.TestCase):
    """降级跑次也要留下代价明细。

    2026-12-18 真机 boost_v3：覆铜只有 1/2 面 → quality 已标 DEGRADED（pour_incomplete），
    但 _apply_quality_gate 末尾的 `elif det and not grade` 要求「没有 grade 才写」，
    于是过孔/走线/面积/线宽档全部落成 None —— 降级恰恰是最该看代价的时候。
    """

    def _degraded(self):
        old = {"grade": "DEGRADED", "reasons": ["pour_incomplete"],
               "detail": {"want": 2, "got": 1}}
        r = _res(profile="std-grid", quality=old)
        r["pour"] = {"netlessVias": {"rounds": [{"total": 5}]}}
        r["widthGrid"].update({"totalLenMm": 83.0, "totalSegs": 74})
        r["layout"] = {"sizeMm": [20.07, 18.37]}
        return r

    def test_existing_degraded_still_gets_detail(self):
        r = _apply_quality_gate(self._degraded())
        q = r["quality"]
        self.assertEqual(q["grade"], "DEGRADED")
        self.assertEqual(q["reasons"], ["pour_incomplete"])
        # 原来的覆铜事实保留，同时明细也在
        self.assertEqual((q["detail"]["want"], q["detail"]["got"]), (2, 1))
        self.assertEqual(q["detail"]["viaCount"], 5)
        self.assertEqual(q["detail"]["traceLenMm"], 83.0)
        self.assertEqual(q["detail"]["traceSegs"], 74)
        self.assertEqual(q["detail"]["areaMm2"], round(20.07 * 18.37, 1))
        self.assertEqual(q["detail"]["profile"], "std-grid")

    def test_degraded_with_extra_reason_merges_both(self):
        r = _apply_quality_gate(self._degraded(), baseline={})
        r2 = self._degraded()
        r2["widthClasses"]["profile"] = "completion"
        r2 = _apply_quality_gate(r2, baseline={})
        self.assertEqual(r2["quality"]["reasons"], ["pour_incomplete", "profile_downgraded"])
        self.assertEqual(r2["quality"]["detail"]["got"], 1)
        self.assertEqual(r2["quality"]["detail"]["profile"], "completion")
        self.assertEqual(r["quality"]["detail"]["viaCount"], 5)


class TestRealRunsReplay(unittest.TestCase):
    """拿 v13..v17 的真实产物回放：只有退兜底档的 v14 该被判降级。

    这是这条门唯一的「不是我自己编的数据」的证据 —— 单测里手写的 rows 再漂亮，
    也证明不了它对真实产物成立。
    """

    def test_five_runs(self):
        expect = {13: "OK", 14: "DEGRADED", 15: "OK", 16: "OK", 17: "OK"}
        seen = 0
        for v, want in expect.items():
            p = ROOT / "out" / f"ds1_v{v}" / "eda_project.json"
            if not p.exists():
                continue
            seen += 1
            with self.subTest(run=f"v{v}"):
                d = json.loads(p.read_text(encoding="utf-8"))
                r = _apply_quality_gate({
                    "verdict": d.get("pcb_verdict"),
                    "widthClasses": d.get("pcb_width_classes"),
                    "widthGrid": d.get("pcb_width_grid"),
                    "widthAttempts": d.get("pcb_width_attempts"),
                })
                self.assertEqual(r["quality"]["grade"], want)
        if not seen:
            self.skipTest("out/ds1_v13..v17 不在本机（out/ 不进 git）")

    def test_downgraded_run_names_its_reasons(self):
        p = ROOT / "out" / "ds1_v14" / "eda_project.json"
        if not p.exists():
            self.skipTest("out/ds1_v14 不在本机")
        d = json.loads(p.read_text(encoding="utf-8"))
        r = _apply_quality_gate({
            "verdict": d.get("pcb_verdict"),
            "widthClasses": d.get("pcb_width_classes"),
            "widthGrid": d.get("pcb_width_grid"),
            "widthAttempts": d.get("pcb_width_attempts"),
        })
        txt = _quality_reason_text(r["quality"])
        self.assertIn("completion", txt)
        self.assertIn("37.4%", txt)


class TestSizeOutlier(unittest.TestCase):
    """面积合理性：偏离同类中位数 ±15% 判 size_outlier。

    基线不在运行时学，由 tools/gen_size_baseline.py 离线生成进 git ——
    这里直接注入假基线，测的是判据本身。
    """

    KEY = "buck|buck|12->3.3@0.5A"

    def _spec(self):
        return {"board_type": "buck", "functions": ["buck"],
                "power": {"input_voltage_v": 12, "output_voltage_v": 3.3,
                          "output_current_a": 0.5}}

    def _base(self, med, n=7):
        return {"groups": {self.KEY: {"n": n, "areaMedianMm2": med}}}

    def _run(self, w, h, med=1000.0, base=None, spec="default"):
        r = _res(rows=[_row(10, 100.0, True)])
        r["layout"] = {"sizeMm": [str(w), str(h)]}
        return _apply_quality_gate(
            r, spec=self._spec() if spec == "default" else spec,
            baseline=self._base(med) if base is None else base)

    def test_within_tolerance(self):
        r = self._run(33, 33)       # 1089 vs 1000 → +8.9%
        self.assertEqual(r["quality"]["grade"], "OK")
        self.assertNotIn("size_outlier", r["quality"]["reasons"])
        self.assertEqual(r["quality"]["detail"]["sizeDevPct"], 8.9)

    def test_exactly_fifteen_not_outlier(self):
        """1150/1000 正好 15.0%：阈值是「超过」，边界不判。"""
        r = self._run(50, 23)       # 1150
        self.assertEqual(r["quality"]["grade"], "OK")

    def test_just_over_fifteen(self):
        r = self._run(50.001, 23)   # 1150.02 → 15.002%
        self.assertEqual(r["quality"]["grade"], "DEGRADED")
        self.assertIn("size_outlier", r["quality"]["reasons"])

    def test_too_small_also_counts(self):
        """偏小同样算 —— v4 的 940mm² 就是偏小那一侧，不能只抓大板。"""
        r = self._run(28.93, 32.51, med=1106.8)   # -15.02%
        self.assertIn("size_outlier", r["quality"]["reasons"])
        self.assertLess(r["quality"]["detail"]["sizeDevPct"], 0)

    def test_no_baseline_does_not_judge(self):
        """没有基线就不判，但必须留痕 sizeBaseline=None，不能和「判过合格」混。"""
        r = self._run(40, 40, base={"groups": {}})
        self.assertEqual(r["quality"]["grade"], "OK")
        self.assertIsNone(r["quality"]["detail"]["sizeBaseline"])

    def test_no_spec_does_not_judge(self):
        r = self._run(40, 40, spec=None)
        self.assertNotIn("size_outlier", r["quality"]["reasons"])
        self.assertIsNone(r["quality"]["detail"]["sizeBaseline"])

    def test_missing_size_does_not_judge(self):
        """板框尺寸读不到：不臆造面积，也不判。"""
        r = _apply_quality_gate(_res(rows=[_row(10, 100.0, True)]),
                                spec=self._spec(), baseline=self._base(1000.0))
        self.assertNotIn("areaMm2", r["quality"]["detail"])
        self.assertNotIn("size_outlier", r["quality"]["reasons"])

    def test_key_from_real_spec_object(self):
        """真实链路传的是 Spec/PowerSpec dataclass，不是 dict。

        2026-12-13 真机 v19 就是因为 `_size_key` 只认 dict、对 PowerSpec 调 .get()
        直接 AttributeError —— 而当时 23 项单测全绿。这条测试专门堵这个洞：
        喂真对象，不喂 dict。
        """
        from wishcast.backends import _size_key  # noqa: PLC0415
        from wishcast.parser import parse_wish  # noqa: PLC0415
        s = parse_wish("12V输入，3.3V/500mA稳压输出，带OLED显示和I2C温湿度传感器")
        self.assertEqual(type(s.power).__name__, "PowerSpec")
        self.assertEqual(_size_key(s),
                         "buck|buck,bus_i2c,display_oled,mcu,sensor_temp_humidity|12->3.3@0.5A")
        # 对象与等价 dict 必须同 key，否则运行时查不到离线生成的基线
        self.assertEqual(_size_key(s), _size_key(
            {"board_type": s.board_type, "functions": s.functions,
             "power": s.power.to_dict()}))

    def test_key_matches_generator(self):
        """运行时 _size_key 与离线生成器 spec_key 必须逐字节一致，否则永远查不到基线。"""
        sys.path.insert(0, str(ROOT / "tools"))
        from gen_size_baseline import spec_key  # noqa: E402
        from wishcast.backends import _size_key  # noqa: E402
        for spec in (
            self._spec(),
            {"board_type": "boost", "functions": ["boost", "display_oled"],
             "power": {"input_voltage_v": 5, "output_voltage_v": 12.0, "output_current_a": 1}},
            {"board_type": "buck", "functions": [], "power": {}},
        ):
            self.assertEqual(_size_key(spec), spec_key(spec))


class TestRealSizeReplay(unittest.TestCase):
    """真实产物回放。

    ⚠ 2026-12-13 教训：这个测试原本断言 `v4 → True`（判 size_outlier），
    基线从 n=7（中位数 1106.8）扩到 n=8（中位数 1104.3，多了 v19）之后，
    v4 的偏差从 −15.02% 变成 **−14.83%**，标签直接翻转、测试变红。

    结论不是"基线变了要跟着改断言"，而是 **v4 从来不是一个可靠的异常样本** ——
    它离 15% 阈值只有 0.02 个百分点，基线多一块正常板就足以把它拉回线内。
    这类"边界样本"不能当"抓到了异常"的证据，所以下面把它从布尔断言里拿掉，
    改成断言"它确实骑在阈值上（14~16 个百分点）"，并且**两种结果都接受**。
    """

    def test_known_runs(self):
        from wishcast.backends import _load_size_baseline  # noqa: PLC0415
        b = _load_size_baseline()
        if not (b.get("groups") or {}):
            self.skipTest("没有基线文件")
        # 只断言"稳的"：v6 是 +80%（板框翻倍那块），v8/v12-v18 必须不误判。
        # v4 被单独拎出来当边界样本看（见下方 test_v4_is_borderline）。
        expect = {6: True, 8: False, 12: False, 13: False,
                  14: False, 15: False, 16: False, 17: False, 18: False}
        seen = 0
        for v, want in expect.items():
            p = ROOT / "out" / f"ds1_v{v}" / "eda_project.json"
            if not p.exists():
                continue
            seen += 1
            with self.subTest(run=f"v{v}"):
                d = json.loads(p.read_text(encoding="utf-8"))
                sp = ROOT / "out" / f"ds1_v{v}" / "spec.json"
                spec = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else None
                r = _apply_quality_gate({
                    "verdict": d.get("pcb_verdict"),
                    "widthClasses": d.get("pcb_width_classes"),
                    "widthGrid": d.get("pcb_width_grid"),
                    "widthAttempts": d.get("pcb_width_attempts"),
                    "layout": d.get("pcb_layout"),
                }, spec=spec)
                got = "size_outlier" in ((r.get("quality") or {}).get("reasons") or [])
                self.assertEqual(got, want)
        if not seen:
            self.skipTest("out/ds1_v4..v18 不在本机")


    def test_v4_is_borderline(self):
        """v4 骑在 15% 阈值上：只验证"判定与偏差一致"，不验证"它被判异常"。

        v4 = 940.5mm²（板框方向修正前，偏小）。基线 n=7 时偏差 −15.02% 判异常，
        n=8 时 −14.83% 判正常。**同一块板、同一份代码，标签随基线样本数翻转**，
        所以它是边界样本，不能当"异常检测生效"的证据。
        """
        from wishcast.backends import _load_size_baseline  # noqa: PLC0415
        sys.path.insert(0, str(ROOT / "tools"))
        from gen_size_baseline import spec_key  # noqa: E402, PLC0415
        key = spec_key({
            "board_type": "buck",
            "functions": ["buck", "bus_i2c", "display_oled", "mcu", "sensor_temp_humidity"],
            "power": {"input_voltage_v": 12, "output_voltage_v": 3.3, "output_current_a": 0.5},
        })
        b = _load_size_baseline()
        grp = (b.get("groups") or {}).get(key) or {}
        med = grp.get("areaMedianMm2")
        if not med:
            self.skipTest("基线里没有该需求分组")

        p = ROOT / "out" / "ds1_v4" / "eda_project.json"
        if not p.exists():
            self.skipTest("out/ds1_v4 不在本机")
        d = json.loads(p.read_text(encoding="utf-8"))
        sz = (d.get("pcb_layout") or {}).get("sizeMm")
        if not sz:
            self.skipTest("v4 没有板框尺寸")
        area = float(sz[0]) * float(sz[1])
        dev_pct = (area - float(med)) / float(med) * 100.0

        # ① 它确实贴着阈值 —— 这条才是"边界"的定义，比布尔标签稳定得多
        self.assertGreaterEqual(abs(dev_pct), 14.0,
                                f"v4 已不是边界样本（偏离 {dev_pct:.2f}%），本测试的前提失效，需重写")
        self.assertLessEqual(abs(dev_pct), 16.0,
                             f"v4 已远离阈值（偏离 {dev_pct:.2f}%），本测试的前提失效，需重写")

        # ② 判定必须与未舍入的偏差一致（防"先四舍五入再比较"的老 bug 复现）
        sp = ROOT / "out" / "ds1_v4" / "spec.json"
        spec = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else None
        r = _apply_quality_gate({
            "verdict": d.get("pcb_verdict"),
            "widthClasses": d.get("pcb_width_classes"),
            "widthGrid": d.get("pcb_width_grid"),
            "widthAttempts": d.get("pcb_width_attempts"),
            "layout": d.get("pcb_layout"),
        }, spec=spec)
        got = "size_outlier" in ((r.get("quality") or {}).get("reasons") or [])
        self.assertEqual(got, abs(dev_pct) > 15.0,
                         f"判定与偏差不一致：dev={dev_pct:.2f}% 却判 size_outlier={got}")


class TestSizeGateMissed(unittest.TestCase):
    """尺寸守门 hit=false：抽满次数都没守住，交付的那块必须判降级。

    为什么单独一组：面积判据（±15%）和守门（长宽各 ±4%）是两个口径，
    v38 上它们各自都没错、合起来就漏了 —— 宽 +16.5%（明显装不进外壳），
    面积只偏 +14.1%（刚好在 15% 阈值内侧），于是 PASS + quality=OK。
    这就是"两个判据各管一段"的经典漏法，只能靠"守门自己报"补上。

    另外钉住一个说法：抽满后交付的是**最后一次**抽的那块，不是"最接近的那块"
    （抽签回不到上一张图）。v38 的最接近是 +7.7%，交付的是 +16.5%。
    """

    def _gate(self, tries, hit=False, target=None):
        return [{"round": 1, "target": target or [33.13, 32.89], "tolPct": 4,
                 "hit": hit, "chosen": "hit" if hit else "last", "tries": tries}]

    def _try(self, i, w, h, dev, hit=False):
        return {"try": i, "sizeMm": [w, h], "devPct": dev, "hit": hit,
                "swapAllowed": False, "swapped": False}

    def _run(self, gate, size=(33.13, 32.63), verdict="PASS"):
        r = _res(rows=[_row(10, 100.0, True)], verdict=verdict)
        r["layout"] = {"sizeMm": [str(size[0]), str(size[1])]}
        r["sizeGate"] = gate
        return _apply_quality_gate(r, spec=None, baseline={"groups": {}})

    def test_missed_gate_is_degraded(self):
        """v38 原样：四抽全不合格，交付最后一块 → DEGRADED。"""
        r = self._run(self._gate([
            self._try(1, 36.10, 32.63, [9.0, -0.8]),
            self._try(2, 39.32, 32.63, [18.7, -0.8]),
            self._try(3, 35.68, 32.63, [7.7, -0.8]),
            self._try(4, 38.61, 32.63, [16.5, -0.8]),
        ]), size=(38.61, 32.63))
        q = r["quality"]
        self.assertEqual(q["grade"], "DEGRADED")
        self.assertIn("size_gate_missed", q["reasons"])

    def test_missed_gate_records_worst_edge(self):
        """detail 要能直接说清哪条边偏了多少，不逼读的人去比两个数。"""
        r = self._run(self._gate([
            self._try(1, 36.10, 32.63, [9.0, -0.8]),
            self._try(2, 38.61, 32.63, [16.5, -0.8]),
        ]), size=(38.61, 32.63))
        d = r["quality"]["detail"]
        self.assertEqual(d["sizeGateHit"], False)
        self.assertEqual(d["sizeGateTries"], 2)
        self.assertEqual(d["sizeGateWorstEdge"], "宽")
        self.assertEqual(d["sizeGateWorstPct"], 16.5)
        self.assertEqual(d["sizeGateDevPct"], [16.5, -0.8])

    def test_delivered_is_last_not_closest(self):
        """交付的是最后一次，'最接近'只当记录 —— 两个数都要落盘。"""
        r = self._run(self._gate([
            self._try(1, 36.10, 32.63, [9.0, -0.8]),
            self._try(2, 39.32, 32.63, [18.7, -0.8]),
            self._try(3, 35.68, 32.63, [7.7, -0.8]),
            self._try(4, 38.61, 32.63, [16.5, -0.8]),
        ]), size=(38.61, 32.63))
        d = r["quality"]["detail"]
        self.assertEqual(d["sizeGateDevPct"], [16.5, -0.8], "交付的是最后一次抽的")
        self.assertEqual(d["sizeGateBestDevPct"], [7.7, -0.8], "最接近的是第三次")

    def test_hit_is_not_degraded(self):
        """守住了就不许降级（v41：第 3 抽 +3.6% 命中）。"""
        r = self._run(self._gate([
            self._try(1, 33.13, 34.48, [0, 4.8]),
            self._try(2, 35.24, 32.63, [6.4, -0.8]),
            self._try(3, 33.13, 34.08, [0, 3.6], hit=True),
        ], hit=True), size=(33.13, 34.08))
        self.assertEqual(r["quality"]["grade"], "OK")
        self.assertNotIn("size_gate_missed", r["quality"]["reasons"])

    def test_no_gate_no_judgement(self):
        """没开守门（自由布局）时不许凭空判 —— 字段缺失 = 没查，不是合格也不是不合格。"""
        r = _res(rows=[_row(10, 100.0, True)])
        r["layout"] = {"sizeMm": ["38.61", "32.63"]}
        r = _apply_quality_gate(r, spec=None, baseline={"groups": {}})
        self.assertNotIn("size_gate_missed", (r["quality"].get("reasons") or []))

    def test_failed_board_not_graded(self):
        """FAILED 板子不判质量（与 G35 同一节奏：差一点就成是最误导人的标签）。"""
        r = self._run(self._gate([
            self._try(1, 38.61, 32.63, [16.5, -0.8]),
        ]), size=(38.61, 32.63), verdict="FAILED")
        self.assertIsNone(r.get("quality"))

    def test_reason_text_is_readable(self):
        """CLI 不能印出 ['16.5', '-0.8'] 这种给机器看的字面量。"""
        r = self._run(self._gate([
            self._try(1, 36.10, 32.63, [9.0, -0.8]),
            self._try(2, 38.61, 32.63, [16.5, -0.8]),
        ]), size=(38.61, 32.63))
        txt = _quality_reason_text(r["quality"])
        self.assertIn("尺寸守门没守住", txt)
        self.assertIn("宽偏 16.5%", txt)
        self.assertNotIn("[", txt)

    def test_v38_replay(self):
        """唯一不是我自己编的数据：v38 真机产物改判 DEGRADED。"""
        p = ROOT / "out" / "ds1_v38" / "eda_project.json"
        if not p.exists():
            self.skipTest("out/ds1_v38 不在本机（out/ 不进 git）")
        d = json.loads(p.read_text(encoding="utf-8"))
        sp = ROOT / "out" / "ds1_v38" / "spec.json"
        spec = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else None
        r = _apply_quality_gate({
            "verdict": d.get("pcb_verdict"),
            "widthClasses": d.get("pcb_width_classes"),
            "widthGrid": d.get("pcb_width_grid"),
            "widthAttempts": d.get("pcb_width_attempts"),
            "layout": d.get("pcb_layout"),
            "sizeGate": d.get("pcb_size_gate"),
        }, spec=spec)
        reasons = (r.get("quality") or {}).get("reasons") or []
        self.assertIn("size_gate_missed", reasons,
                      f"v38 四抽全不合格却仍判 {r.get('quality', {}).get('grade')}")


class TestTraceCost(unittest.TestCase):
    """布线代价（过孔数 / 走线总长）必须落盘，且不许臆造。

    为什么记：同需求 33 个 PASS 跑里过孔 10~36、走线 253~399mm，全都 PASS、
    全都 quality=OK。不摆出来的数字等于不存在 —— 这种"没人看的指标"最容易长歪。
    为什么**不判**：阈值要有同类基线，v4 的 size_outlier 已经在 n=7/n=8 之间翻过标签。
    """

    def test_records_via_and_len(self):
        r = _res(rows=[_row(10, 100.0, True)])
        r["widthGrid"] = {"rows": [_row(10, 100.0, True)], "totalSegs": 305,
                          "totalLenMm": 291.6}
        r["pour"] = {"netlessVias": {"rounds": [{"attempt": 1, "total": 27,
                                                 "netless": 0, "removed": 0}]}}
        r = _apply_quality_gate(r, spec=None, baseline={"groups": {}})
        d = r["quality"]["detail"]
        self.assertEqual(d["viaCount"], 27)
        self.assertEqual(d["traceLenMm"], 291.6)
        self.assertEqual(d["traceSegs"], 305)

    def test_takes_last_via_round(self):
        """多轮时取最后一轮：前面几轮是作废的现场，记它等于虚报。"""
        r = _res(rows=[_row(10, 100.0, True)])
        r["pour"] = {"netlessVias": {"rounds": [{"attempt": 1, "total": 40},
                                                 {"attempt": 2, "total": 22}]}}
        r = _apply_quality_gate(r, spec=None, baseline={"groups": {}})
        self.assertEqual(r["quality"]["detail"]["viaCount"], 22)

    def test_missing_fields_not_invented(self):
        """读不到就不写 —— 不能给 0，0 会被当成「一个孔都没有」。"""
        r = _res(rows=[_row(10, 100.0, True)])
        r = _apply_quality_gate(r, spec=None, baseline={"groups": {}})
        d = r["quality"]["detail"]
        self.assertNotIn("viaCount", d)
        self.assertNotIn("traceLenMm", d)

    def test_cost_is_not_a_reason(self):
        """代价不进 reasons：这次只测量，不判级（阈值还没基线）。"""
        r = _res(rows=[_row(10, 100.0, True)])
        r["widthGrid"] = {"rows": [_row(10, 100.0, True)], "totalLenMm": 399.0,
                          "totalSegs": 999}
        r["pour"] = {"netlessVias": {"rounds": [{"attempt": 1, "total": 36}]}}
        r = _apply_quality_gate(r, spec=None, baseline={"groups": {}})
        self.assertEqual(r["quality"]["grade"], "OK")
        self.assertEqual(r["quality"]["reasons"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

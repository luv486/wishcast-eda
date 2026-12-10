"""离线度量（epru_measure）的交叉验证与人工基线特征。

核心命题：`.epro2` 数据模型侧的度量，必须和一端的 Gerber 实测对得上，
否则就是又一个「看起来很像样的假数」。

已验证的对子（自产 decouple_v6）：
  板框  epru 1241.95×933.05 mil = 31.545×23.699 mm   Gerber 31.546×23.699  差 ≤0.01mm
  过孔  epru VIA 记录 11 个                          Gerber Via 钻孔 T02=11

不依赖 pytest，自带 runner。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import epru_measure  # noqa: E402
import measure_board  # noqa: E402

SAMPLE = ROOT / "out" / "oss_samples"
OWN = ROOT / "out" / "decouple_v6"
MISSING: list[str] = []


def _m(path: Path, board: int | None = None) -> dict:
    return epru_measure.measure(path, board)


def test_outline_matches_gerber():
    """板框：epru 与 Gerber GKO 必须一致（差 ≤0.01mm）。"""
    if not (OWN / "manufacturing" / "gerber.zip").exists():
        MISSING.append("out/decouple_v6 Gerber")
        return
    e = _m(OWN / "manufacturing" / "project.epro2")["metrics"]["board_mm"]
    g = measure_board.measure(OWN)["metrics"].get("outline_mm")
    assert g, "Gerber 侧取不到板框"
    for a, b in zip(e, g):
        assert abs(a - b) <= 0.01, f"epru {e} vs Gerber {g}"


def test_via_count_matches_drill_file():
    """过孔：epru VIA 记录数 == Gerber Via 钻孔文件里的真实过孔刀具孔数。"""
    if not (OWN / "manufacturing" / "gerber.zip").exists():
        MISSING.append("out/decouple_v6 Gerber")
        return
    e = _m(OWN / "manufacturing" / "project.epro2")["metrics"]["via_count"]   # 11
    g = measure_board.measure(OWN)
    assert e == g["via_by_tool"].get("T02"), f"epru {e} vs Via T02 {g['via_by_tool']}"
    # 同文件里的 T01 是通孔元件孔，不是过孔——这就是「按刀具相减」漏算的根源
    assert "T01" in g["via_by_tool"]


def test_unit_is_mil():
    """坐标单位是 mil；板框 = 顶点跨度 × 0.0254。"""
    m = _m(OWN / "manufacturing" / "project.epro2")["metrics"]
    w, h = m["board_mm"]
    assert abs(w * 1000 / 25.4 - 1241.95) < 1.0, w
    assert abs(h * 1000 / 25.4 - 933.05) < 1.0, h


def test_human_board_has_width_classes():
    """人画板的硬特征：线宽分级（≥5 档）、最宽 ≥25mil、大量圆弧。"""
    m = _m(SAMPLE / "RA6E2.epro2")["metrics"]
    assert m["width_classes"] >= 5, m["width_classes"]
    assert m["max_width_mil"] >= 25, m["max_width_mil"]
    assert m["arc_mm"] > 100, m["arc_mm"]
    assert m["trace_named_pct"] == 100.0


def test_board_selection_prefers_richer_design():
    """RA6E2 存了 4 份 PCB：#1/#2 未布线，#3 人画分级，#4 线宽被统一成 10mil。
    选板必须落到 #3（走线并列时按线宽档数取），不能落到 #4。"""
    r = _m(SAMPLE / "RA6E2.epro2")
    assert r["boards_total"] == 4, r["boards_total"]
    assert r["board_index"] == 3, r["board_index"]
    assert r["metrics"]["width_classes"] >= 5


def test_dense_board_metrics():
    """高密度板：291 器件压在 38×38.7mm 上，5 个铜层。"""
    m = _m(SAMPLE / "ESP32S31.epro2")["metrics"]
    assert m["components"] == 291
    assert m["comp_per_cm2"] > 15, m["comp_per_cm2"]
    assert m["stackup"] == 5, m["stackup"]
    assert m["area_mm2"] < 1600


def test_own_board_width_classes_are_bad():
    """自产的短板要留成断言，否则会以为「3 档」已经是分级了：
    8.82/9.54mil 是 0.224/0.2423mm，非标准值，实质是兜底档的副产物。"""
    m = _m(OWN / "manufacturing" / "project.epro2")["metrics"]
    assert m["max_width_mil"] <= 10.0, m["max_width_mil"]
    assert m["min_width_mil"] in (5.0, 8.82), m["min_width_mil"]
    assert m["arc_mm"] == 0.0, "自产板目前没有任何圆弧走线"


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    bad = 0
    for t in tests:
        try:
            t()
            print(f"  ✅ {t.__name__} — {t.__doc__.splitlines()[0]}")
        except AssertionError as e:
            bad += 1
            print(f"  ❌ {t.__name__} — {e}")
        except Exception as e:                       # noqa: BLE001
            bad += 1
            print(f"  💥 {t.__name__} — {type(e).__name__}: {e}")
    if MISSING:
        print(f"\n跳过（缺产物）: {', '.join(sorted(set(MISSING)))}")
    print(f"\n{len(tests) - bad}/{len(tests)} 通过")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

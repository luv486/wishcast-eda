"""image2pcb 单测（纯 Python，不碰 EDA）。

运行：PYTHONPATH="D:/ai_work/projects/jlc-eda-agent;D:/ai_work/deps/image2pcb" \
      python tests/test_image2pcb_preprocess.py

覆盖：
  - 板子几何（边距、挂孔带、板框尺寸）
  - 确定性（同图同参逐字节一致）
  - 色相分色（金黄带优先，不被红色主体带偏）
  - 透明 PNG 用 alpha 当掩膜
  - 最小线宽过滤
  - keyhole 孔洞保留
  - Gerber 自检解析（合成样本，含失败用例）
"""

import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from image2pcb.geometry import compute_board  # noqa: E402
from image2pcb.preprocess import (  # noqa: E402
    PreprocessSpec, detect_gold_hue, find_contours, preprocess, shoelace_area,
)
from image2pcb.verify import verify_gerber  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

TMP = Path("D:/ai_work/tmp/i2p_unittest")
TMP.mkdir(parents=True, exist_ok=True)


def test_geometry():
    g = compute_board(50, 30, margin=2.0, hole_dia=2.0, hole_count=1)
    assert g.board_w == 54.0, g.board_w
    assert g.board_h == 37.6, g.board_h          # 30 + 2 + (2+2+1.6)
    assert g.art_x == 2.0 and g.art_y == 2.0
    h = g.hole_positions[0]
    assert abs(h["y"] - 34.8) < 0.01, h          # 带中央
    assert abs(h["x"] - 27.0) < 0.01
    # 孔壁到板边、到画稿都要 >= 1.8mm
    assert g.board_h - (h["y"] + h["d"] / 2) >= 1.7
    assert (h["y"] - h["d"] / 2) - (g.art_y + g.art_h) >= 1.7

    g2 = compute_board(50, 30, margin=2.0, hole_dia=2.0, hole_count=2)
    assert len(g2.hole_positions) == 2
    assert g2.board_h == 37.6

    g3 = compute_board(50, 30, margin=2.0, hole_count=0)
    assert g3.board_h == 34.0 and not g3.hole_positions
    print("PASS geometry")


def test_shape_and_determinism():
    img = Image.new("RGB", (200, 260), "white")
    d = ImageDraw.Draw(img)
    d.ellipse((50, 30, 150, 130), fill="black")
    d.rectangle((40, 160, 160, 230), fill="black")
    src = TMP / "shape.png"
    img.save(src)
    spec = PreprocessSpec(source=str(src), width_mm=40, outline="contour",
                          color_mode="gray", threshold=128, hanger=True)
    a = preprocess(spec, TMP / "run_a")
    b = preprocess(spec, TMP / "run_b")
    assert a.contours == b.contours == 2, (a.contours, b.contours)
    assert a.gold_area_px == b.gold_area_px
    assert a.files["sha256"] == b.files["sha256"], "同图同参输出必须逐字节一致"
    assert max(a.width_mm, a.height_mm) == 40.0, a.width_mm   # 默认长边 = width_mm
    assert 0 < a.gold_area_px < a.total_area_px
    assert a.board["board_w"] > a.width_mm, "板子必须比画稿大（留边距）"
    print("PASS shape + determinism")


def test_hue_detection():
    # 金黄线条 + 大面积红色主体：主色相应仍取金黄带，而不是被红色带偏
    img = Image.new("RGB", (300, 300), "black")
    d = ImageDraw.Draw(img)
    d.rectangle((10, 10, 290, 290), fill=(200, 20, 20))       # 红底（占比最大）
    d.rectangle((40, 40, 260, 60), fill=(220, 180, 20))       # 金条
    d.rectangle((40, 240, 260, 260), fill=(220, 180, 20))
    h = detect_gold_hue(img)
    assert 16 <= h <= 48, f"应优先取金黄带，实测 {h}"
    src = TMP / "hue.png"
    img.save(src)
    spec = PreprocessSpec(source=str(src), width_mm=40, color_mode="hue")
    r = preprocess(spec, TMP / "hue_out")
    assert r.contours >= 2
    # 红色主体必须被排除：只剩两条金条，占裁后画稿 ~18%
    ratio = r.gold_area_px / r.total_area_px
    assert 0.10 < ratio < 0.35, f"红色主体被误算成金色？实测 {ratio}"
    print("PASS hue detection")


def test_alpha_mask():
    # 透明底 + 白色不透明图案：应直接用 alpha 当掩膜（白色不能被当成背景丢掉）
    img = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((40, 40, 160, 160), fill=(255, 255, 255, 255))
    src = TMP / "alpha.png"
    img.save(src)
    spec = PreprocessSpec(source=str(src), width_mm=30, color_mode="auto")
    r = preprocess(spec, TMP / "alpha_out")
    assert r.spec["color_info"]["color_mode"] == "alpha", r.spec["color_info"]
    assert r.contours == 1, r.contours
    ratio = r.gold_area_px / r.total_area_px
    assert ratio > 0.6, f"alpha 掩膜应保住图案，实测 {ratio}"
    print("PASS alpha mask")


def test_min_feature_filter():
    """低于板厂最小线宽的细线要被形态学开运算滤掉，粗线要保住。"""
    from image2pcb.preprocess import enforce_min_feature
    thin = Image.new("L", (200, 60), 0)
    ImageDraw.Draw(thin).line([(10, 30), (190, 30)], fill=255, width=1)
    out, ratio, k = enforce_min_feature(thin, mm_per_px=0.05, min_feature_mm=0.2)
    assert out.getbbox() is None, "1px 细线应被过滤干净"
    assert ratio > 0.99 and k >= 3, (ratio, k)

    thick = Image.new("L", (200, 60), 0)
    ImageDraw.Draw(thick).line([(10, 30), (190, 30)], fill=255, width=20)
    out2, ratio2, _ = enforce_min_feature(thick, mm_per_px=0.05, min_feature_mm=0.2)
    assert out2.getbbox() is not None, "粗线不能被过滤"
    assert ratio2 < 0.2, ratio2
    print("PASS min feature")


def test_contour_area():
    img = Image.new("L", (120, 120), 0)
    d = ImageDraw.Draw(img)
    d.rectangle((20, 20, 100, 100), fill=255)
    rings = find_contours(img, simplify=0, min_area=10)
    assert len(rings) == 1
    assert abs(abs(shoelace_area(rings[0])) - 81 * 81) < 900
    print("PASS contour area")


def test_keyhole_holes():
    """细线边框/字母 O 这类环形必须保留孔洞，否则会被填成实心大块。"""
    from image2pcb.vectorize import build_shapes, shoelace, to_keyhole
    img = Image.new("L", (300, 300), 0)
    d = ImageDraw.Draw(img)
    d.rectangle((40, 40, 260, 260), fill=255)
    d.rectangle((120, 120, 180, 180), fill=0)
    shapes = build_shapes(img, simplify_tol=0.5, min_area=3)
    assert len(shapes) == 1, f"应识别 1 个形状，实测 {len(shapes)}"
    s = shapes[0]
    assert shoelace(s["outer"]) > 0, "外圈必须归一化为 CCW（正面积）"
    assert len(s["holes"]) == 1, f"应识别 1 个孔洞，实测 {len(s['holes'])}"
    assert shoelace(s["holes"][0]) < 0, "孔洞必须反向（CW，负面积）"
    kh = to_keyhole(s)
    assert kh[0] == kh[-1], "keyhole 路径必须闭合（首尾同点）"
    assert len(kh) > len(s["outer"]), "keyhole 应包含缝+孔洞点"

    src = TMP / "ring.png"
    img_rgb = Image.new("RGB", (300, 300), "black")
    dr = ImageDraw.Draw(img_rgb)
    dr.rectangle((40, 40, 260, 260), fill=(220, 180, 20))
    dr.rectangle((120, 120, 180, 180), fill=(0, 0, 0))
    img_rgb.save(src)
    spec = PreprocessSpec(source=str(src), width_mm=30, color_mode="hue", bg="none")
    r = preprocess(spec, TMP / "ring_out")
    assert r.contours == 1
    assert r.spec.get("hole_count") == 1, r.spec.get("hole_count")
    print("PASS keyhole holes")


def _make_gerber_zip(path: Path, *, drop_mask: bool = False) -> Path:
    """合成一份最小 Gerber 包：22x22 板，铜 2..20mm，1 个 Ø2mm NPTH。"""
    def region(x0, y0, x1, y1):
        def c(v):
            return int(round(v * 100000))
        return "\n".join([
            "%FSLAX45Y45*%", "%MOMM*%", "G36*",
            f"G01X{c(x0)}Y{c(y0)}D02*",
            f"G01X{c(x1)}Y{c(y0)}D01*",
            f"G01X{c(x1)}Y{c(y1)}D01*",
            f"G01X{c(x0)}Y{c(y1)}D01*",
            f"G01X{c(x0)}Y{c(y0)}D01*",
            "G37*", "M02*",
        ])

    def outline():
        def c(v):
            return int(round(v * 100000))
        pts = [(0, 0), (22, 0), (22, 22), (0, 22), (0, 0)]
        lines = ["%FSLAX45Y45*%", "%MOMM*%"]
        for i, (x, y) in enumerate(pts):
            lines.append(f"G01X{c(x)}Y{c(y)}D0{'2' if i == 0 else '1'}*")
        lines.append("M02*")
        return "\n".join(lines)

    drill = "\n".join([
        ";TYPE=NON_PLATED", "M48", "METRIC,LZ", "T01C2.00000", "%", "T01",
        "X11.0Y21.0", "M30",
    ])

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Gerber_TopLayer.GTL", region(2, 2, 20, 20))
        if not drop_mask:
            zf.writestr("Gerber_TopSolderMaskLayer.GTS", region(2, 2, 20, 20))
        zf.writestr("Gerber_BoardOutlineLayer.GKO", outline())
        zf.writestr("Drill_NPTH_Through.DRL", drill)
    return path


def test_verify_gerber():
    expect = {
        "board_w": 22.0, "board_h": 22.0, "margin": 2.0,
        "holes": [{"x": 11.0, "y": 21.0, "d": 2.0}],
        "art_bbox": [2.0, 2.0, 20.0, 20.0],
        "outline_mode": "rect", "shapes": 1, "origin_mm": 0.0,
    }
    good = _make_gerber_zip(TMP / "ok.zip")
    r = verify_gerber(good, expect)
    assert r["ok"], r
    names = {c["name"] for c in r["checks"] if c["ok"]}
    assert {"层齐全", "铜阻焊同形", "板框闭合", "铜在板内", "挂孔"} <= names, names

    broken = _make_gerber_zip(TMP / "broken.zip", drop_mask=True)
    r2 = verify_gerber(broken, expect)
    assert not r2["ok"]
    assert any(c["name"] == "层齐全" and not c["ok"] for c in r2["checks"])
    print("PASS verify gerber")


if __name__ == "__main__":
    test_geometry()
    test_shape_and_determinism()
    test_hue_detection()
    test_alpha_mask()
    test_min_feature_filter()
    test_contour_area()
    test_keyhole_holes()
    test_verify_gerber()
    print("ALL PASS")

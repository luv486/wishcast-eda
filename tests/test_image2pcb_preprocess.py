"""image2pcb 步 1 预处理单测。运行：PYTHONPATH=D:/ai_work/deps/image2pcb python tests/test_image2pcb_preprocess.py"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from image2pcb.preprocess import (  # noqa: E402
    PreprocessSpec, detect_gold_hue, find_contours, preprocess, shoelace_area,
)
from PIL import Image, ImageDraw  # noqa: E402

TMP = Path("D:/ai_work/tmp/i2p_unittest")
TMP.mkdir(parents=True, exist_ok=True)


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
    assert abs(a.height_mm - 52.0) < 0.01
    assert 0 < a.gold_area_px < a.total_area_px
    print("PASS shape + determinism")


def test_hue_detection():
    img = Image.new("RGB", (200, 200), "black")
    d = ImageDraw.Draw(img)
    d.rectangle((20, 20, 180, 180), fill=(220, 180, 20))
    h = detect_gold_hue(img)
    assert 20 <= h <= 50 or h >= 240, f"金色色相应接近黄/橙端，实测 {h}"
    spec = PreprocessSpec(source=str(TMP / "hue.png"), width_mm=40, color_mode="hue")
    img.save(TMP / "hue.png")
    r = preprocess(spec, TMP / "hue_out")
    ratio = r.gold_area_px / r.total_area_px
    assert 0.45 < ratio < 0.70, f"金色区域占比异常：{ratio}"
    print("PASS hue detection")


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
    d.rectangle((120, 120, 180, 180), fill=0)      # 孔
    shapes = build_shapes(img, simplify_tol=0.5, min_area=3)
    assert len(shapes) == 1, f"应识别 1 个形状，实测 {len(shapes)}"
    s = shapes[0]
    assert shoelace(s["outer"]) > 0, "外圈必须归一化为 CCW（正面积）"
    assert len(s["holes"]) == 1, f"应识别 1 个孔洞，实测 {len(s['holes'])}"
    assert shoelace(s["holes"][0]) < 0, "孔洞必须反向（CW，负面积），才能挖空"
    kh = to_keyhole(s)
    assert kh[0] == kh[-1], "keyhole 路径必须闭合（首尾同点）"
    assert len(kh) > len(s["outer"]), "keyhole 应包含缝+孔洞点，比外圈更长"

    # 真正跑一遍预处理，确认 keyholes.json 里带孔洞
    src = TMP / "ring.png"
    img_rgb = Image.new("RGB", (300, 300), "black")
    dr = ImageDraw.Draw(img_rgb)
    dr.rectangle((40, 40, 260, 260), fill=(220, 180, 20))
    dr.rectangle((120, 120, 180, 180), fill=(0, 0, 0))
    img_rgb.save(src)
    spec = PreprocessSpec(source=str(src), width_mm=30, color_mode="hue")
    r = preprocess(spec, TMP / "ring_out")
    assert r.contours == 1
    assert r.spec.get("hole_count") == 1, r.spec.get("hole_count")
    print("PASS keyhole holes")


if __name__ == "__main__":
    test_shape_and_determinism()
    test_hue_detection()
    test_contour_area()
    test_keyhole_holes()
    print("ALL PASS")

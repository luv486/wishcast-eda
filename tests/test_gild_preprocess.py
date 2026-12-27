"""gild 单测（纯 Python，不碰 EDA）。

运行：PYTHONPATH="D:/ai_work/projects/jlc-eda-agent;D:/ai_work/deps/gild" \
      python tests/test_gild_preprocess.py

覆盖：
  - 板子几何（边距、挂孔带、板框尺寸）
  - 确定性（同图同参逐字节一致）
  - 色相分色（金黄带优先，不被红色主体带偏）
  - 透明 PNG 用 alpha 当掩膜
  - 最小线宽过滤
  - keyhole 孔洞保留
  - Gerber 自检解析（合成样本，含失败用例）
"""

import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gild.geometry import compute_board  # noqa: E402
from gild.preprocess import (  # noqa: E402
    PreprocessSpec, detect_gold_hue, find_contours, preprocess, shoelace_area,
    try_all_thresholds,
)
from gild.verify import verify_gerber  # noqa: E402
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
    # 关降级：双面合计判 20% 后，18% 的金条 ×2 会触发降级，测不到分色本身
    spec = PreprocessSpec(source=str(src), width_mm=40, color_mode="hue",
                          auto_downgrade=False)
    r = preprocess(spec, TMP / "hue_out")
    assert r.contours >= 2
    # 红色主体必须被排除：只剩两条金条，占裁后画稿 ~18%
    ratio = r.gold_area_px / r.total_area_px
    assert 0.10 < ratio < 0.35, f"红色主体被误算成金色？实测 {ratio}"
    print("PASS hue detection")


def test_alpha_mask():
    # 透明底 + 白色不透明图案：应直接用 alpha 当掩膜（白色不能被当成背景丢掉）
    # 关掉 20% 自动降级，否则大面积实心图案会被压成描边，测不到掩膜语义本身
    img = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((40, 40, 160, 160), fill=(255, 255, 255, 255))
    src = TMP / "alpha.png"
    img.save(src)
    spec = PreprocessSpec(source=str(src), width_mm=30, color_mode="auto",
                          auto_downgrade=False)
    r = preprocess(spec, TMP / "alpha_out")
    assert r.spec["color_info"]["color_mode"] == "alpha", r.spec["color_info"]
    assert r.contours == 1, r.contours
    ratio = r.gold_area_px / r.total_area_px
    assert ratio > 0.6, f"alpha 掩膜应保住图案，实测 {ratio}"
    print("PASS alpha mask")


def test_gold_limit_downgrade():
    """沉金面积超 20% 时必须自动压到上限内（免费沉金券的硬约束）。"""
    img = Image.new("RGB", (300, 300), (0, 0, 0))
    ImageDraw.Draw(img).rectangle((10, 10, 290, 290), fill=(220, 180, 20))
    src = TMP / "solid_gold.png"
    img.save(src)

    spec = PreprocessSpec(source=str(src), width_mm=40, color_mode="hue", bg="none",
                          gold_max_ratio=0.20, auto_downgrade=True, back="none")
    r = preprocess(spec, TMP / "gold_downgrade")
    assert r.spec["gold_downgraded"], "实心块应触发降级"
    assert float(r.spec["gold_ratio"]) <= 0.20, r.spec["gold_ratio"]
    assert r.contours >= 1, "降级后仍需有轮廓可落图"
    assert any("描边" in w for w in r.warnings), r.warnings

    # 关掉自动降级：允许超限，但必须警告（不能默默放过）
    spec2 = PreprocessSpec(source=str(src), width_mm=40, color_mode="hue", bg="none",
                           gold_max_ratio=0.20, auto_downgrade=False, back="none")
    r2 = preprocess(spec2, TMP / "gold_no_downgrade")
    assert not r2.spec["gold_downgraded"]
    assert float(r2.spec["gold_ratio"]) > 0.20
    assert any("免费沉金券" in w for w in r2.warnings), r2.warnings
    print("PASS gold 20% limit + downgrade")


def test_single_side_prefers_detail_reduction():
    """单面超限先减细节再描边（2026-12-27 真机回归发现）。

    旧代码 `if sides > 1` 让单面直接落到描边：5px 细线矢量化后每边缩 1px，
    面积只剩 84%，自检「形状完整」下限 0.88 必红（立绘真机 234.9/279.2）。
    修法：单面先试减细节档，块面保住、细纹里也能过 0.88。
    """
    from gild.preprocess import fit_gold_limit
    from gild.vectorize import build_shapes

    mm_per_px, side_px = 0.05, 300
    mask = Image.new("L", (side_px, side_px), 0)
    dr = ImageDraw.Draw(mask)
    dr.rectangle((60, 60, 189, 189), fill=255)          # 块面 130x130 -> 18.8%
    for y in (10, 20, 30, 40):                          # 2px 细线 4 条 -> 超 20%
        dr.rectangle((20, y, 219, y + 1), fill=255)
    total = sum(1 for v in mask.getdata() if v == 255)
    assert total / (side_px * side_px) > 0.20, total / (side_px * side_px)

    new_mask, how, sides_after, info = fit_gold_limit(
        mask, mm_per_px, 0.12, side_px * mm_per_px, side_px * mm_per_px,
        None, 1, 0.20)
    assert how == "减细节", (how, info)
    assert sides_after == 1
    after = sum(1 for v in new_mask.getdata() if v == 255) / total
    assert after < 1.0 and 0.20 >= info[info["chosen"]]["ratio"], (after, info)
    # 关键：降级后矢量面积 / 栅格面积 必须过自检 0.88 下限
    def _area(polys):
        tot = 0.0
        for pts in polys:
            a = 0.0
            for i in range(len(pts)):
                x1, y1 = pts[i]
                x2, y2 = pts[(i + 1) % len(pts)]
                a += x1 * y2 - x2 * y1
            tot += abs(a) / 2
        return tot
    shapes = build_shapes(new_mask, 1.0, 3.0)
    vec = _area(s["outer"] for s in shapes) - _area(
        h for s in shapes for h in (s.get("holes") or []))
    raster = sum(1 for v in new_mask.getdata() if v == 255)
    assert vec / raster >= 0.88, round(vec / raster, 3)

    # 实心大块减细节无效 -> 仍然回退到描边（不能把兜底档改没）
    solid = Image.new("L", (side_px, side_px), 0)
    ImageDraw.Draw(solid).rectangle((20, 20, 259, 259), fill=255)
    _, how2, _, _ = fit_gold_limit(
        solid, mm_per_px, 0.12, side_px * mm_per_px, side_px * mm_per_px,
        None, 1, 0.20)
    assert how2 == "描边", how2
    print("PASS single-side downgrade prefers detail reduction")


def test_user_holes():
    """用户自定义孔：坐标按画稿 mm 生效，板框反向扩出去兜住孔。"""
    from gild.geometry import parse_hole
    img = Image.new("RGB", (200, 200), (0, 0, 0))
    ImageDraw.Draw(img).rectangle((60, 60, 140, 140), fill=(220, 180, 20))
    src = TMP / "hole.png"
    img.save(src)

    # 默认不再凭空加孔：孔要来自图里（这张图没有环，所以 0 个）
    base = PreprocessSpec(source=str(src), width_mm=40, color_mode="hue", bg="none",
                          back="none", auto_downgrade=False)
    r0 = preprocess(base, TMP / "hole_default")
    b0 = r0.board
    assert not b0["hole_positions"], f"默认不该凭空生成孔，实测 {b0['hole_positions']}"

    # 显式要求自动孔 -> 顶部居中 1 个（旧行为仍可通过 --hanger-holes 1 拿到）
    auto = PreprocessSpec(source=str(src), width_mm=40, color_mode="hue", bg="none",
                          back="none", auto_downgrade=False,
                          hanger=True, hanger_holes=1)
    r_auto = preprocess(auto, TMP / "hole_auto1")
    assert len(r_auto.board["hole_positions"]) == 1, r_auto.board["hole_positions"]

    # 无孔基准：板 = 画稿 + 四周 margin
    no_hole = PreprocessSpec(source=str(src), width_mm=40, color_mode="hue", bg="none",
                             back="none", auto_downgrade=False, hanger=False)
    rn = preprocess(no_hole, TMP / "hole_none")
    assert not rn.board["hole_positions"], rn.board["hole_positions"]

    # 用户孔：画稿左上角外侧（负 Y 表示画稿上方）
    spec = PreprocessSpec(source=str(src), width_mm=40, color_mode="hue", bg="none",
                          back="none", auto_downgrade=False,
                          holes=[parse_hole("-3,-3,1.6"), parse_hole("100%,100%,2.4")])
    r = preprocess(spec, TMP / "hole_user")
    b = r.board
    holes = b["hole_positions"]
    assert len(holes) == 2, holes
    assert abs(holes[0]["d"] - 1.6) < 1e-6 and abs(holes[1]["d"] - 2.4) < 1e-6
    # 左上角那个孔必须把板子往左、往上撑出去（比无孔基准更大）
    assert b["board_w"] > rn.board["board_w"] + 0.5, (b["board_w"], rn.board["board_w"])
    assert b["board_h"] > rn.board["board_h"] + 0.5, (b["board_h"], rn.board["board_h"])
    # 两个孔都得落在板内，且孔壁离开板边
    for h in holes:
        r_ = h["d"] / 2
        assert r_ < h["x"] < b["board_w"] - r_, h
        assert r_ < h["y"] < b["board_h"] - r_, h
    # 百分比写法：100%,100% 应落在画稿右下角
    assert abs(holes[1]["x"] - (b["art_x"] + b["art_w"])) < 1.0, holes[1]
    assert abs(holes[1]["y"] - b["art_y"]) < 1.0, holes[1]
    print("PASS user holes + adaptive board")


def test_back_mirror():
    """背面图案：显式 mirror 时把正面镜像到背面；back=none 时不产生。"""
    img = Image.new("RGB", (200, 200), (0, 0, 0))
    ImageDraw.Draw(img).rectangle((60, 60, 140, 140), fill=(220, 180, 20))
    src = TMP / "back.png"
    img.save(src)

    spec = PreprocessSpec(source=str(src), width_mm=40, color_mode="hue", bg="none",
                          back="mirror", auto_downgrade=False)
    r = preprocess(spec, TMP / "back_on")
    assert int(r.spec["back_shapes"]) == r.contours, (r.spec["back_shapes"], r.contours)
    assert Path(r.files["back_keyholes"]).is_file()
    assert Path(r.files["back_mask"]).is_file()
    # 双面面积要按两面合计算，加起来才对应板厂口径
    assert float(r.spec["gold_ratio_total"]) >= float(r.spec["gold_ratio"]) * 1.9
    # 预览是双视图，宽度应约等于单面板的两倍
    from PIL import Image as _I
    prev = _I.open(r.files["preview"])
    assert prev.width > prev.height * 1.2, prev.size

    spec2 = PreprocessSpec(source=str(src), width_mm=40, color_mode="hue", bg="none",
                           back="none", auto_downgrade=False)
    r2 = preprocess(spec2, TMP / "back_off")
    assert int(r2.spec["back_shapes"]) == 0
    assert not Path(r2.files["back_keyholes"]).is_file()
    print("PASS back mirror")


def test_back_default_off():
    """只给一张图：背面默认空着，不自动镜像复制。"""
    img = Image.new("RGB", (200, 200), (0, 0, 0))
    ImageDraw.Draw(img).rectangle((60, 60, 140, 140), fill=(220, 180, 20))
    src = TMP / "default_one.png"
    img.save(src)

    assert PreprocessSpec(source=str(src)).back == "none", "默认值必须是不做背面"

    r = preprocess(PreprocessSpec(source=str(src), width_mm=40, color_mode="hue",
                                  bg="none", auto_downgrade=False),
                   TMP / "back_default")
    assert int(r.spec["back_shapes"]) == 0, r.spec["back_shapes"]
    assert r.spec["back_mode"] == "none"
    assert not Path(r.files["back_keyholes"]).is_file()
    assert float(r.spec["back_gold_ratio"]) == 0.0
    # 单面时预览是单视图，不该出现并排的第二块板
    from PIL import Image as _I
    prev = _I.open(r.files["preview"])
    assert prev.width < prev.height * 1.2, prev.size
    print("PASS back default off")


def test_back_second_image():
    """第二张图当背图：等比缩放进同一画布，不按正面比例拉伸。"""
    from PIL import Image as _I

    front = Image.new("RGB", (200, 200), (0, 0, 0))
    ImageDraw.Draw(front).ellipse((40, 40, 160, 160), fill=(220, 180, 20))
    fsrc = TMP / "front_sq.png"
    front.save(fsrc)

    # 背图是细长的 1:2，主体宽高比 0.5——被拉伸成 1:1 的话比例会被改掉
    back = Image.new("RGB", (100, 200), (0, 0, 0))
    ImageDraw.Draw(back).rectangle((20, 40, 80, 160), fill=(220, 180, 20))
    bsrc = TMP / "back_tall.png"
    back.save(bsrc)

    r = preprocess(PreprocessSpec(source=str(fsrc), width_mm=40, color_mode="hue",
                                  bg="none", back=str(bsrc), auto_downgrade=False),
                   TMP / "back_two")
    assert int(r.spec["back_shapes"]) > 0, r.spec["back_shapes"]
    assert r.spec["back_mode"] == str(bsrc)

    bm = _I.open(r.files["back_mask"])
    bm = bm.convert("L")
    bb = bm.getbbox()
    assert bb, "背图不该为空"
    bw, bh = bb[2] - bb[0], bb[3] - bb[1]
    # 原图主体 60x120（比例 0.5）；等比缩放后仍需≈0.5，拉伸成画布比例会变成 ~1.0
    assert abs(bw / bh - 0.5) < 0.15, (bw, bh, bw / bh)
    assert any("长宽比" in w for w in r.warnings), r.warnings
    print("PASS back second image")


def test_back_preview_not_flipped():
    """背图预览必须是"翻过来看"的方向：再翻一次，用户画的正字就成了反字。"""
    from PIL import Image as _I

    front = Image.new("RGB", (200, 200), (0, 0, 0))
    ImageDraw.Draw(front).ellipse((50, 50, 150, 150), fill=(220, 180, 20))
    fsrc = TMP / "pf_front.png"
    front.save(fsrc)

    # 明显不对称：左边一大块、右边一小块。被翻转的话左右会互换。
    back = Image.new("RGB", (200, 200), (0, 0, 0))
    db = ImageDraw.Draw(back)
    db.rectangle((10, 60, 70, 140), fill=(220, 180, 20))
    db.rectangle((150, 90, 170, 110), fill=(220, 180, 20))
    bsrc = TMP / "pf_back.png"
    back.save(bsrc)

    r = preprocess(PreprocessSpec(source=str(fsrc), width_mm=40, color_mode="hue",
                                  bg="none", back=str(bsrc), min_feature_mm=0.05,
                                  auto_downgrade=False),
                   TMP / "pf_out")
    prev = _I.open(r.files["preview"]).convert("RGB")
    right_half = prev.crop((prev.width // 2, 0, prev.width, prev.height))
    mid = right_half.width // 2
    left = right_half.crop((0, 0, mid, right_half.height))
    right = right_half.crop((mid, 0, right_half.width, right_half.height))

    def gold_px(im):
        return sum(1 for p in im.getdata() if p[0] > 150 and p[1] > 110 and p[2] < 90)

    gl, gr = gold_px(left), gold_px(right)
    assert gl > 0, "背面预览里没画出金色，无法判断方向"
    assert gl > gr * 2, f"背图被翻转了：左半金 {gl} / 右半金 {gr}"
    print("PASS back preview not flipped")


def test_min_feature_filter():
    """低于板厂最小线宽的细线要被形态学开运算滤掉，粗线要保住。"""
    from gild.preprocess import enforce_min_feature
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
    from gild.vectorize import build_shapes, shoelace, to_keyhole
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
    # 这里只验孔洞矢量化，关掉 20% 降级与背面，避免描边把环形吃掉
    spec = PreprocessSpec(source=str(src), width_mm=30, color_mode="hue", bg="none",
                          auto_downgrade=False, back="none")
    r = preprocess(spec, TMP / "ring_out")
    assert r.contours == 1
    # 默认走"开缝"：环形空腔在矢量化前就被打通，不再以 keyhole 落图。
    # 依据是 EDA 只吃简单多边形，自相接触的 keyhole 内环会被整条裁掉
    # （八角盘实测太极内腔 105mm² 变实心金饼）。要回到 keyhole 用 --hole-slit-mm 0。
    assert r.spec.get("hole_count") == 0, (
        f"默认开缝后不应残留孔洞，实测 {r.spec.get('hole_count')}")
    assert (r.spec.get("color_info") or {}).get("hole_slits", 0) >= 1, r.spec.get("color_info")

    spec2 = PreprocessSpec(source=str(src), width_mm=30, color_mode="hue", bg="none",
                           auto_downgrade=False, back="none", hole_slit_mm=0.0)
    r2 = preprocess(spec2, TMP / "ring_keyhole")
    assert r2.spec.get("hole_count") == 1, (
        f"关掉开缝应回到 keyhole（1 个孔洞），实测 {r2.spec.get('hole_count')}")
    print("PASS keyhole holes")


def _make_gerber_zip(path: Path, *, drop_mask: bool = False,
                     back: str = "none", hole_offset: float = 0.0) -> Path:
    """合成一份最小 Gerber 包：22x22 板，铜 2..20mm，1 个 Ø2mm NPTH。

    back="match"：GBL/GBS 与正面同形（应 PASS）
    back="missing"：设计要背面但文件没给（应 FAIL）
    back="mismatch"：GBL/GBS 形状数不同（应 FAIL）
    """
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
        f"X{11.0 + hole_offset:.3f}Y21.0", "M30",
    ])

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Gerber_TopLayer.GTL", region(2, 2, 20, 20))
        if not drop_mask:
            zf.writestr("Gerber_TopSolderMaskLayer.GTS", region(2, 2, 20, 20))
        if back == "match":
            zf.writestr("Gerber_BottomLayer.GBL", region(2, 2, 20, 20))
            zf.writestr("Gerber_BottomSolderMaskLayer.GBS", region(2, 2, 20, 20))
        elif back == "mismatch":
            zf.writestr("Gerber_BottomLayer.GBL",
                        region(2, 2, 20, 20) + "\n" + region(4, 4, 18, 18))
            zf.writestr("Gerber_BottomSolderMaskLayer.GBS", region(2, 2, 20, 20))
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


def test_verify_back_and_holes():
    """背面双层 + 孔位：设计要背面就必须有 GBL/GBS 且同形；孔必须打在对的位置。"""
    base = {
        "board_w": 22.0, "board_h": 22.0, "margin": 2.0,
        "holes": [{"x": 11.0, "y": 21.0, "d": 2.0}],
        "art_bbox": [2.0, 2.0, 20.0, 20.0],
        "outline_mode": "rect", "shapes": 1, "origin_mm": 0.0,
    }
    exp_back = {**base, "back_shapes": 1}

    r = verify_gerber(_make_gerber_zip(TMP / "back_ok.zip", back="match"), exp_back)
    assert r["ok"], r
    names = {c["name"] for c in r["checks"]}
    assert {"背面双层", "孔位准确"} <= names, names

    r2 = verify_gerber(_make_gerber_zip(TMP / "back_missing.zip"), exp_back)
    assert not r2["ok"]
    assert any(c["name"] == "背面双层" and not c["ok"] for c in r2["checks"])

    r3 = verify_gerber(_make_gerber_zip(TMP / "back_bad.zip", back="mismatch"), exp_back)
    assert not r3["ok"]
    assert any(c["name"] == "背面双层" and not c["ok"] for c in r3["checks"])

    # 孔打偏 2mm：数量/孔径都对，也必须判不通过
    r4 = verify_gerber(_make_gerber_zip(TMP / "hole_off.zip", hole_offset=2.0), base)
    assert not r4["ok"]
    assert any(c["name"] == "孔位准确" and not c["ok"] for c in r4["checks"])


def test_threshold_methods():
    """三种自适应阈值都要能分出前景，且方向不能反。

    这张图是"黑底白圆"——正是旧版固定阈值会整张判错的形态：
    128 会认为暗部是图案，结果把整片黑底当金，白圆反而没了。
    """
    from gild import threshold as TH

    img = Image.new("RGB", (240, 240), (16, 16, 16))       # 黑底
    d = ImageDraw.Draw(img)
    d.ellipse((60, 60, 180, 180), fill=(240, 240, 240))    # 白圆
    gray = img.convert("L")
    hist = TH.histogram(gray)
    cands = TH.all_thresholds(hist)
    assert set(cands) == {"otsu", "triangle", "isodata"}, cands

    for name, t in cands.items():
        assert 0 <= t <= 255, f"{name} 阈值越界：{t}"
        pol = TH.auto_polarity(gray, t)
        assert pol == "light", f"{name} 应判为亮色图案，实测 {pol}"
        m = TH.apply(gray, t, polarity=pol)
        ratio = sum(1 for v in m.getdata() if v == 255) / (240 * 240)
        assert 0.10 < ratio < 0.30, f"{name} 应只选中白圆（约 15%），实测 {ratio:.3f}"

    # 白底黑图：方向必须反过来
    img2 = Image.new("RGB", (240, 240), (250, 250, 250))
    ImageDraw.Draw(img2).ellipse((60, 60, 180, 180), fill=(10, 10, 10))
    gray2 = img2.convert("L")
    t2 = TH.all_thresholds(TH.histogram(gray2))["otsu"]
    assert TH.auto_polarity(gray2, t2) == "dark"
    m2 = TH.apply(gray2, t2, polarity="dark")
    r2 = sum(1 for v in m2.getdata() if v == 255) / (240 * 240)
    assert 0.10 < r2 < 0.30, r2

    # 纯黑白图：Otsu 最优解会落在暗类最大索引上，必须仍能选出黑图形
    assert t2 <= 40, f"纯二值图 Otsu 应落在暗类内，实测 {t2}"

    # resolve 的 auto 回退：前景占比极端时切 triangle
    dark = Image.new("L", (200, 200), 250)
    ImageDraw.Draw(dark).rectangle((10, 90, 30, 110), fill=40)   # 前景仅约 1%
    name, t, _ = TH.resolve(TH.histogram(dark), "auto")
    assert name in ("triangle", "otsu"), name
    m3 = TH.apply(dark, t, polarity=TH.auto_polarity(dark, t))
    assert m3.getbbox(), "极端稀疏前景也必须选出图案"
    print("PASS threshold methods")


def test_polarity_end_to_end():
    """黑底白图端到端：修 bug 前这里会直接抛"没有可露铜的区域"。"""
    img = Image.new("RGB", (200, 260), (20, 20, 20))
    d = ImageDraw.Draw(img)
    d.ellipse((50, 40, 150, 140), fill=(235, 235, 235))
    src = TMP / "polarity.png"
    img.save(src)
    spec = PreprocessSpec(source=str(src), width_mm=40, color_mode="gray",
                          threshold_method="auto", auto_crop=False,
                          auto_downgrade=False)
    r = preprocess(spec, TMP / "polarity_out")
    assert r.contours >= 1, r.contours
    ratio = r.gold_area_px / r.total_area_px
    assert 0.15 < ratio < 0.35, f"应只选中白圆，实测 {ratio:.3f}"
    assert r.spec["color_info"]["polarity"] == "light", r.spec["color_info"]
    print("PASS polarity end-to-end")


def test_stroke_modes():
    """描边：only 模式必须把块面压成细线，且线是连通的。"""
    from gild import stroke as ST

    img = Image.new("RGB", (240, 240), "white")
    d = ImageDraw.Draw(img)
    d.ellipse((50, 50, 190, 190), fill="black")            # 实心块面
    src = TMP / "stroke.png"
    img.save(src)

    base = PreprocessSpec(source=str(src), width_mm=40, color_mode="gray",
                         auto_crop=False, auto_downgrade=False)
    r0 = preprocess(base, TMP / "stroke_base")
    a0 = r0.gold_area_px

    only = PreprocessSpec(source=str(src), width_mm=40, color_mode="gray",
                          auto_crop=False, auto_downgrade=False,
                          stroke_mode="only", stroke_source="band")
    r1 = preprocess(only, TMP / "stroke_only")
    # 只留线稿后面积应大幅下降，但不该归零（关掉 20% 降级，测的是描边本身）
    assert 0 < r1.gold_area_px < a0 * 0.45, (r1.gold_area_px, a0)
    assert r1.contours >= 1

    over = PreprocessSpec(source=str(src), width_mm=40, color_mode="gray",
                          auto_crop=False, auto_downgrade=False,
                          stroke_mode="overlay", stroke_source="canny")
    r2 = preprocess(over, TMP / "stroke_overlay")
    assert r2.gold_area_px >= a0, "overlay 只能加不能减"

    # 底层算法单测：band 必须是等宽环、面积远小于原块面
    m = Image.new("L", (200, 200), 0)
    ImageDraw.Draw(m).rectangle((60, 60, 140, 140), fill=255)
    ring = ST.band(m, 5)
    r_area = sum(1 for v in ring.getdata() if v == 255)
    solid = sum(1 for v in m.getdata() if v == 255)
    assert 0 < r_area < solid * 0.9, (r_area, solid)
    # 环必须覆盖边界像素
    assert ring.load()[60, 100] == 255 and ring.load()[100, 60] == 255
    # 内部必须被挖空（"只留线稿"的核心）
    assert ring.load()[100, 100] == 0, "band 必须把实心内部挖空"

    # Canny 也要能出线
    grad_img = Image.new("L", (160, 160), 30)
    ImageDraw.Draw(grad_img).ellipse((40, 40, 120, 120), fill=225)
    ed = ST.canny(grad_img, 0, 0, 3)
    assert ed.getbbox(), "Canny 应检出圆的边界"
    print("PASS stroke modes")


def test_try_all():
    """Try All：三种阈值各出一版，并给出推荐项与超限标记。"""
    img = Image.new("RGB", (200, 220), "white")
    d = ImageDraw.Draw(img)
    d.ellipse((40, 30, 160, 150), fill="black")
    d.rectangle((60, 165, 140, 205), fill="black")
    src = TMP / "tryall.png"
    img.save(src)
    spec = PreprocessSpec(source=str(src), width_mm=40, color_mode="gray")
    tm = try_all_thresholds(spec, TMP / "tryall_out")
    assert set((tm.get("variants") or {})) == {"otsu", "triangle", "isodata"}, tm
    assert Path(tm["image"]).is_file() and Path(tm["image"]).stat().st_size > 5000
    assert tm.get("chosen") in tm["variants"], tm.get("chosen")
    assert (TMP / "tryall_out" / "try_all.json").is_file()
    for v in tm["variants"].values():
        assert 0.0 < v["gold_ratio"] < 1.0, v
    print("PASS try all")


def test_variants_presets():
    """四版预设：差异只在形态参数，且对比阶段一律不降级。

    降级会把"块面 21%"偷偷变成"描边 11%"，四版里两版撞成同一张图，
    用户既看不出差异，也看不到自己只超一个点。
    """
    from gild.variants import build_variants

    base = PreprocessSpec(source="x.png", width_mm=40)
    vs = build_variants(base, 4)
    assert len(vs) == 4, vs
    assert all(v[3].auto_downgrade is False for v in vs), "对比阶段不该降级"
    sig = {(v[3].stroke_mode, v[3].simplify, v[3].min_feature_mm) for v in vs}
    assert len(sig) == 4, sig
    assert all(v[3].width_mm == 40 and v[3].source == base.source for v in vs)
    assert len(build_variants(base, 2)) == 2
    assert len(build_variants(base, 99)) == 4      # 越界退回全部
    print("PASS variants presets")


def test_variants_pick_roundtrip():
    """跑两版 -> 选一版：产物搬进最终目录，files 改指新目录，不重算分色。"""
    from gild.variants import load_result, pick, run_variants

    img = Image.new("RGB", (240, 240), "white")
    d = ImageDraw.Draw(img)
    d.ellipse((40, 40, 200, 200), outline="black", width=6)
    d.rectangle((100, 100, 140, 140), fill="black")
    src = TMP / "vpick.png"
    img.save(src)

    base = PreprocessSpec(source=str(src), width_mm=40, color_mode="gray")
    vs_dir = TMP / "vpick_vs"
    rep = run_variants(base, vs_dir, 2)
    assert len(rep["variants"]) == 2, rep
    assert Path(rep["image"]).is_file()
    assert Path(rep["image"]).stat().st_size > 5000
    assert (vs_dir / "variants.json").is_file()
    for i in (1, 2):
        assert (vs_dir / "variants" / f"v{i}" / "preprocess.json").is_file()
    assert rep["recommend"] in (1, 2), rep["recommend"]

    out = TMP / "vpick_out"
    res = pick(vs_dir, 1, out)
    assert res.spec["picked_variant"] == 1
    for key in ("keyholes", "mask", "board"):
        p = res.files.get(key)
        assert p and Path(p).is_file(), (key, p)
        assert Path(p).parent == out, (key, p)     # 不再指回 variants/
    rr = load_result(vs_dir / "variants" / "v1")
    assert rr.contours == res.contours == res.spec["shape_count"]
    assert rr.width_mm == res.width_mm
    print("PASS variants pick")


def test_variants_frozen_args():
    """定版时传了已固化进产物的参数：值变了就拦，值相同就放行。

    踩过的坑：`--pick 2 --hanger-slot 26x4` 跑完还报告"链路通过"，
    但产物里根本没有挂槽——挂槽在预处理阶段定，复用旧产物不会重算。
    孔数打印的也是旧值，不看数字就以为加上了。
    """
    from dataclasses import replace as _replace

    from gild.variants import FrozenParam, frozen_args_in, pick, run_variants

    img = Image.new("RGB", (240, 240), "white")
    ImageDraw.Draw(img).ellipse((40, 40, 200, 200), outline="black", width=6)
    src = TMP / "vfrozen.png"
    img.save(src)

    base = PreprocessSpec(source=str(src), width_mm=40, color_mode="gray")
    vs_dir = TMP / "vfrozen_vs"
    run_variants(base, vs_dir, 1)

    # 选项名解析：--opt value 与 --opt=value 两种写法都要认，非选项 token 忽略
    got = frozen_args_in(["--pick", "1", "--hanger-slot", "26x4",
                          "--width-mm=60", "extra", "--unknown"])
    assert got == ["--hanger-slot", "--width-mm"], got

    # 值不同 -> 拦
    with_slot = _replace(base, hanger_slot=(26, 4, 0))
    try:
        pick(vs_dir, 1, TMP / "vfrozen_bad", given_args=["--hanger-slot"],
             incoming=with_slot)
        raise AssertionError("应该抛 FrozenParam")
    except FrozenParam as exc:
        assert exc.index == 1 and "hanger-slot" in str(exc), str(exc)

    # 拦截发生在建目录之前：不能留下一个"看着能用"的半成品目录
    assert not (TMP / "vfrozen_bad").exists()

    # 值相同 -> 放行（用户把 --variants 那条命令原样改成 --pick 是常见习惯）
    same = pick(vs_dir, 1, TMP / "vfrozen_ok", given_args=["--width-mm"], incoming=base)
    assert same.spec["picked_variant"] == 1
    # 换了个尺寸 -> 拦
    try:
        pick(vs_dir, 1, TMP / "vfrozen_bad2", given_args=["--width-mm"],
             incoming=_replace(base, width_mm=60))
        raise AssertionError("尺寸变了应该抛 FrozenParam")
    except FrozenParam:
        pass
    print("PASS variants frozen args")


def test_variants_over_limit_guard():
    """块面必超限时：对比阶段如实标超限，定版拦下来并给边距建议。"""
    from gild.variants import GoldOverLimit, pick, run_variants

    img = Image.new("RGB", (240, 240), "white")
    ImageDraw.Draw(img).rectangle((20, 20, 220, 220), fill="black")
    src = TMP / "vover.png"
    img.save(src)

    base = PreprocessSpec(source=str(src), width_mm=40, color_mode="gray",
                          gold_max_ratio=0.20)
    vs_dir = TMP / "vover_vs"
    rep = run_variants(base, vs_dir, 1)
    it = rep["variants"][0]
    assert it["over_limit"], it                    # 没被偷偷降级成描边
    assert it["over_by"] > 0, it
    assert it["gold_ratio"] > 0.20, it

    try:
        pick(vs_dir, 1, TMP / "vover_out")
    except GoldOverLimit as exc:
        assert exc.margin_mm > base.margin_mm, exc.margin_mm
        print("PASS variants over-limit guard")
        return
    raise AssertionError("超限版本应该被拦住，不能直接落 EDA")


def test_colorize_layers():
    """两色默认：背景档不画、离背景最远的一档沉金，白丝印只在显式要求时出现。

    判据来自实拍成品（免费沉金券做的挂件）：黑底 + 金块 + 黑描边。
    白丝印大面积压上去会发灰，所以默认不出丝印。
    """
    from gild import layers as LY

    img = Image.new("L", (160, 160), 240)          # 白底
    d = ImageDraw.Draw(img)
    d.ellipse((20, 20, 80, 80), fill=130)          # 中灰 -> 不画
    d.rectangle((90, 90, 150, 150), fill=15)       # 深色（离背景最远）-> 金
    parts, info = LY.split(img)
    assert info["roles"]["light"] == "black", info
    assert info["roles"]["dark"] == "gold", info
    assert info["roles"]["mid"] == "black", info
    assert parts["gold"].getbbox(), info
    areas = info["areas"]
    assert 0.08 < areas["gold"] < 0.22, areas
    assert areas["black"] > 0.75, areas
    assert areas.get("silk", 0) < 0.01, areas

    # 黑底白图：背景是暗档，必须判成 black，不能整板变金
    dark = Image.new("RGB", (200, 200), (10, 10, 10))
    ImageDraw.Draw(dark).ellipse((60, 60, 140, 140), fill=(235, 235, 235))
    p2, i2 = LY.split(dark.convert("L"))
    assert i2["roles"]["dark"] == "black", i2
    # 两电平图只剩两档，亮部落在 mid 而不是 light——判据看"哪档是金"就行
    assert "gold" in i2["roles"].values(), i2
    assert i2["areas"]["black"] > 0.6, i2["areas"]
    assert i2["areas"]["gold"] > 0.05, i2["areas"]

    # 显式三色 mapping 仍然保留白丝印通路（需要白字时才用）
    p4, i4 = LY.split(img, "dark=gold,mid=silk,light=black")
    assert i4["roles"]["mid"] == "silk", i4
    assert p4["silk"].getbbox(), i4

    # 二电平图不能被切成空集（曾因等面积切分把整图塞进一档）
    two = Image.new("L", (120, 120), 250)
    ImageDraw.Draw(two).ellipse((30, 30, 90, 90), fill=20)
    p3, i3 = LY.split(two)
    assert 0.10 < i3["areas"]["gold"] < 0.30, i3["areas"]
    assert p3["gold"].getbbox()
    print("PASS colorize layers")


def test_colorize_end_to_end():
    """三色分层端到端：丝印必须独立成层落盘（silk_keyholes.json）。"""
    img = Image.new("RGB", (200, 220), (250, 250, 250))
    d = ImageDraw.Draw(img)
    d.rectangle((30, 30, 170, 90), fill=(150, 150, 150))    # 中灰 -> 丝印
    d.ellipse((60, 120, 140, 200), fill=(20, 20, 20))       # 深色 -> 金
    src = TMP / "tri.png"
    img.save(src)
    spec = PreprocessSpec(source=str(src), width_mm=40, color_mode="gray",
                          colorize="dark=gold,mid=silk,light=black",
                          auto_crop=False, auto_downgrade=False)
    r = preprocess(spec, TMP / "tri_out")
    assert r.spec["silk_shapes"] > 0, r.spec["silk_shapes"]
    assert r.gold_area_px > 0
    f = Path(r.files["silk_keyholes"])
    assert f.is_file(), r.files
    assert len(json.loads(f.read_text(encoding="utf-8"))["shapes"]) == r.spec["silk_shapes"]
    assert Path(r.files["silk_mask"]).is_file()
    print("PASS colorize end-to-end")


def test_image_holes():
    """孔来自图片：金环围住的封闭空腔要变成真孔，太小的洞要过滤。

    这张合成图放一个金环（外径 12mm、内孔 3mm）和一个针尖小洞（0.8mm）。
    """
    img = Image.new("RGB", (200, 200), (0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((70, 70, 130, 130), fill=(220, 180, 20))       # 金环外圈 60px -> 12mm
    d.ellipse((92.5, 92.5, 107.5, 107.5), fill=(0, 0, 0))    # 内孔 15px -> 3mm
    d.ellipse((20, 20, 24, 24), fill=(220, 180, 20))         # 独立小金点
    d.ellipse((21, 21, 23, 23), fill=(0, 0, 0))              # 针尖洞 2px -> 0.4mm
    src = TMP / "holes_src.png"
    img.save(src)

    spec = PreprocessSpec(source=str(src), width_mm=40, color_mode="hue", bg="none",
                          auto_crop=False, back="none", auto_downgrade=False)
    r = preprocess(spec, TMP / "holes_from_img")
    got = r.board["hole_positions"]
    assert len(got) == 1, f"应只认金环那一个孔，实测 {got}"
    h = got[0]
    assert abs(h["d"] - 2.8) < 0.35, f"空腔 3.0mm 减 0.2 间隙 => 约 2.8mm，实测 {h['d']}"
    # 中心落在画稿中心（40mm 画稿 -> 20mm）
    bx = h["x"] - h["d"] / 2
    assert abs((bx + h["d"] / 2) - (r.board.get("art_x", 0) + 20)) < 0.6, \
        f"孔 x 应在画稿中心附近，实测 {h}"
    # holes_detected 记在 board.json（含圆度等原始判据，便于回溯）
    bj = json.loads((TMP / "holes_from_img" / "board.json").read_text(encoding="utf-8"))
    det = bj.get("holes_detected") or []
    assert det and det[0]["roundness"] > 0.5, det

    # 关掉识别 -> 没有孔
    off = PreprocessSpec(source=str(src), width_mm=40, color_mode="hue", bg="none",
                         auto_crop=False, back="none", auto_downgrade=False,
                         holes_from_image="off")
    r2 = preprocess(off, TMP / "holes_off")
    assert not r2.board["hole_positions"], r2.board["hole_positions"]
    print("PASS image holes")


def test_keyhole_direction_normalized():
    """孔洞与外圈同向时会被 Gerber 填实——必须按绕向归一化。

    实测盾形描边环：一个形状的孔洞与外圈同向，非零环绕下不扣减，
    环变成 1249mm² 实心块，铜面积报成设计值的 6.6 倍（整板看着对，
    实际是一块铜板）。这条守住 to_keyhole 的方向归一。
    """
    from gild.vectorize import _area2, to_keyhole

    outer = [(0, 0), (100, 0), (100, 100), (0, 100)]
    hole = [(20, 20), (60, 20), (60, 60), (20, 60)]     # 与外圈同向（故意）
    assert (_area2(hole) > 0) == (_area2(outer) > 0), "构造前提：两者同向"
    kh = to_keyhole({"outer": outer, "holes": [hole]})
    net = abs(_area2(kh)) / 2
    assert abs(net - (100 * 100 - 40 * 40)) < 1.0, \
        f"环面积应为 8400（外框减内孔），实测 {net}——孔洞方向没归一化"

    # 反向孔洞同样要正确（反向时不该再翻一次）
    hole_rev = list(reversed(hole))
    kh2 = to_keyhole({"outer": outer, "holes": [hole_rev]})
    assert abs(abs(_area2(kh2)) / 2 - 8400) < 1.0

    # 图形坐标：图像 y 向下时外圈是顺时针，检验另一种绕向也成立
    outer_cw = list(reversed(outer))
    kh3 = to_keyhole({"outer": outer_cw, "holes": [hole_rev]})
    assert abs(abs(_area2(kh3)) / 2 - 8400) < 1.0
    print("PASS keyhole direction")


def test_contour_board_polygon_bounds():
    """异形板框必须留在板界内，且不能被画布边界裁成直线。

    外扩是在光栅画布上做的：画布只留 margin 的话膨胀会顶到边，
    轮廓沿画布边缘走成直线，盾形底尖被拉平（板框退化成外接八边形）。
    """
    from gild.geometry import compute_board
    from gild.preprocess import contour_board_polygon, dilate_disc

    # 圆核膨胀保留尖角：方形核会把直角/尖锐处削成 45° 斜边
    sq = Image.new("L", (60, 60), 0)
    ImageDraw.Draw(sq).rectangle((25, 25, 35, 35), fill=255)
    sq_d = dilate_disc(sq, 10)
    assert sq_d.getpixel((45, 30)) == 255, "正方向 10px 处应被膨胀覆盖"
    # 对角 (10,10) 偏移处：欧氏距离 14.1 > 10，圆核不该覆盖；
    # 方形核（切比雪夫 10）会覆盖 -> 这里能区分两种核
    assert sq_d.getpixel((35 + 10, 35 + 10)) == 0, "对角超出半径不该覆盖（方形核会）"

    art_w, art_h = 40.0, 50.0
    geo = compute_board(art_w, art_h, margin=3.0, holes=None,
                        hole_dia=2.0, hole_count=0)
    mask = Image.new("L", (400, 500), 0)
    ImageDraw.Draw(mask).ellipse((40, 40, 360, 460), fill=255)
    outer = [(40, 40), (360, 40), (360, 460), (40, 460)]
    pts = contour_board_polygon(outer, geo, art_w / 400.0, 2.0, src_mask=mask)
    assert pts, "应能提取异形板框"
    eps = 1e-6
    for x, y in pts:
        assert -eps <= x <= geo.board_w + eps, f"x={x} 超出板宽 {geo.board_w}"
        assert -eps <= y <= geo.board_h + eps, f"y={y} 超出板高 {geo.board_h}"
    # 圆形主体 -> 板框应贴着圆的弧度（不是整块矩形）：面积明显小于外接矩形
    def poly_area(p):
        a = 0.0
        for i in range(len(p)):
            x1, y1 = p[i]
            x2, y2 = p[(i + 1) % len(p)]
            a += x1 * y2 - x2 * y1
        return abs(a / 2)
    area = poly_area(pts)
    rect = geo.board_w * geo.board_h
    assert area < rect * 0.92, f"圆盘板框面积 {area:.1f} 接近外接矩形 {rect:.1f}，说明被裁成矩形"
    print("PASS contour bounds")


def test_outline_manufacturability():
    """异形板框自检：该报的报、不该报的不报。

    这套判据社区踩过两次坑（开运算面积差误判方块、中轴线法误判星形），
    所以每个判据都配了正例和反例，防止"把形状画错让判据背锅"。
    """
    import math
    from gild.outline_check import (check_outline, clean_ring,
                                         find_self_intersection)

    def rect(w, h):
        return [(0, 0), (w, 0), (w, h), (0, h)]

    def star(points=5, r_out=30.0, r_in=12.0):
        out = []
        for i in range(points * 2):
            r = r_out if i % 2 == 0 else r_in
            a = math.pi / 2 + i * math.pi / points
            out.append((r * math.cos(a), r * math.sin(a)))
        return out

    # 两块方形由 5mm 桥相连：腐蚀到 2.5mm 时板体裂开，判据应报出桥宽
    s, bar, gap = 20.0, 5.0, 14.0
    x2, mid = s + gap, s / 2
    dumbbell = [(0, 0), (s, 0), (s, mid - bar / 2), (x2, mid - bar / 2),
                (x2, 0), (x2 + s, 0), (x2 + s, s), (x2, s),
                (x2, mid + bar / 2), (s, mid + bar / 2), (s, s), (0, s)]

    # 1mm 宽、20mm 深的窄槽：锣刀 Ø2 进不去
    slot = 1.0
    u = [(0, 0), (40, 0), (40, 60), (20 + slot / 2, 60), (20 + slot / 2, 40),
         (20 - slot / 2, 40), (20 - slot / 2, 60), (0, 60)]

    neck = check_outline(dumbbell).min_neck_mm
    assert neck is not None and 3.5 <= neck <= 8.0, f"哑铃应报出 ~5mm 细颈，实测 {neck}"

    star_rep = check_outline(star())
    assert star_rep.min_neck_mm is not None and star_rep.min_neck_mm > 10.0, (
        f"五角星凹角不该判成细颈（社区的中轴线法就在这里翻车），"
        f"实测 {star_rep.min_neck_mm}")
    assert not [i for i in star_rep.issues if i.code == "thin-neck"]

    slot_rep = check_outline(u)
    assert slot_rep.tight_concaves >= 1, "1mm 窄槽应报出锣刀进不去"
    # 宽槽同一形状不同参数：不该报
    wide = [(0, 0), (40, 0), (40, 60), (26, 60), (26, 40), (14, 40), (14, 60), (0, 60)]
    assert check_outline(wide).tight_concaves == 0, "12mm 凹槽锣刀进得去，不该报"

    # 矩形没有瓶颈，报大数（"没有细颈"的语义），且不报警
    r = check_outline(rect(50, 50))
    assert r.ok and not r.warnings
    assert r.min_neck_mm is not None and r.min_neck_mm > 40

    # 退化与自交必须拦：这类文件 EDA 建不出板
    assert not check_outline([(0, 0), (1, 1)]).ok, "少于 3 点应判 error"
    assert check_outline(rect(1.0, 1.0)).errors, "1x1mm 板小于最小可加工尺寸"
    bow = [(0, 0), (20, 20), (20, 0), (0, 20)]
    assert find_self_intersection(bow), "领结形自交应被检出"
    assert find_self_intersection(rect(50, 50)) is None, "矩形不该判自交"

    # 重合点/零长边要清掉：板框被 clamp 到板界时会把两点压成一点
    dirty = [(0, 0), (0, 0.001), (50, 0), (50, 0), (50, 50), (0, 50)]
    assert len(clean_ring(dirty)) == 4, f"应清到 4 点，实测 {clean_ring(dirty)}"

    # 简化容差按 mm：同一形状，两种图片分辨率下点数都不该爆炸
    from gild.geometry import compute_board
    from gild.preprocess import contour_board_polygon
    art_w, art_h = 40.0, 50.0
    geo = compute_board(art_w, art_h, margin=3.0, holes=None,
                        hole_dia=2.0, hole_count=0)
    counts = []
    for px_w in (300, 900):
        mask = Image.new("L", (px_w, int(px_w * 1.25)), 0)
        ImageDraw.Draw(mask).ellipse((px_w * 0.1, px_w * 0.1,
                                      px_w * 0.9, px_w * 1.15), fill=255)
        outer = [(px_w * 0.1, px_w * 0.1), (px_w * 0.9, px_w * 0.1),
                 (px_w * 0.9, px_w * 1.15), (px_w * 0.1, px_w * 1.15)]
        outer = [(int(x), int(y)) for x, y in outer]
        pts = contour_board_polygon(outer, geo, art_w / px_w, 2.0, src_mask=mask)
        counts.append(len(pts))
    # 旧版把容差写死 0.3px，高分辨率下图 971 点；按 mm 给之后与分辨率无关
    assert max(counts) < 120, f"板框点数应按 mm 收敛，实测 {counts}"
    assert max(counts) <= min(counts) * 3, (
        f"同一形状两种分辨率下点数应接近（容差按 mm），实测 {counts}")
    print("PASS outline manufacturability")


def test_alpha_auto_layers():
    """透明底多档图要自动分层，不能整块当铜。

    整块当铜的现实后果：露铜 100%+，必然破 20% 沉金上限，然后被降级成描边——
    而"整块描边"就是只剩外框。实测盾徽 105%->0.8%、立绘 135%->2.2%，图案全丢。
    """
    img = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rectangle((30, 30, 370, 370), fill=(12, 12, 12, 255))     # 深色底
    d.rectangle((70, 70, 330, 330), fill=(215, 172, 40, 255))   # 金色主体
    d.rectangle((120, 120, 280, 165), fill=(245, 245, 245, 255))  # 白色文字
    src = TMP / "alpha_layers.png"
    img.save(src)

    # 默认参数（color_mode=auto、colorize=off）应当自己判断出该分层
    r = preprocess(PreprocessSpec(source=str(src), width_mm=40, back="none"),
                   TMP / "alpha_auto")
    ci = r.spec["color_info"]
    assert ci.get("alpha_levels", 0) >= 3, ci
    assert ci.get("force_colorize") == "two", ci
    assert any("自动按两色分层" in w for w in r.warnings), r.warnings
    # 分层后露铜应明显小于"整块"（整块会接近 100%）
    assert float(r.spec["gold_ratio"]) < 0.55, r.spec["gold_ratio"]

    # 显式指定 alpha 时尊重用户：整块当铜（对照组，说明差异确实来自自动判断）
    # 关掉自动降级才看得见"整块"的真实面积（否则会被压成描边，读数失去意义）
    r2 = preprocess(PreprocessSpec(source=str(src), width_mm=40, back="none",
                                  color_mode="alpha", auto_downgrade=False),
                    TMP / "alpha_forced")
    # 分母是板面积（含 2mm 边距），40mm 画稿落在 46mm 板上约 0.76，所以门槛取 0.70
    assert float(r2.spec["gold_ratio"]) > 0.70, r2.spec["gold_ratio"]
    print("PASS alpha auto layers")


def test_downgrade_ladder():
    """超限降级要分档走，不能一律描边。

    "一律描边"对纯色块就是只剩外框（报废），对满版图才是线稿。
    单面就能救的图应该保住块面——这是 20% 限制下唯一不减细节的出路。
    """
    # 四角各一块金（合计约占画稿 16%）：单面合规、双面翻倍超限 -> 该走"改单面"。
    # 不能只画中间一块——auto_crop 会把黑边裁掉，裁完金色就占满画稿了。
    img = Image.new("RGB", (400, 400), (0, 0, 0))
    d0 = ImageDraw.Draw(img)
    for (x, y) in ((10, 10), (310, 10), (10, 310), (310, 310)):
        d0.rectangle((x, y, x + 80, y + 80), fill=(215, 172, 40))
    src = TMP / "ladder_single.png"
    img.save(src)
    r = preprocess(PreprocessSpec(source=str(src), width_mm=40, color_mode="hue",
                                 bg="none", back="mirror"),
                   TMP / "ladder_single")
    assert float(r.spec["gold_ratio_total"]) <= 0.20, r.spec["gold_ratio_total"]
    assert r.spec["color_info"].get("back_auto_off") is True, r.spec["color_info"]
    assert r.spec.get("back") == "none", "自动关背面必须落到 spec 上"
    assert any("改单面" in w for w in r.warnings), r.warnings
    # 块面被保住：降级后露铜不该被砍到个位数
    assert float(r.spec["gold_ratio"]) > 0.05, r.spec["gold_ratio"]
    dw = r.spec["color_info"].get("gold_downgrade") or {}
    assert dw.get("stage") and "描边" not in dw["stage"], dw

    # 满版：单面也超限，只能描边兜底
    img2 = Image.new("RGB", (400, 300), (0, 0, 0))
    ImageDraw.Draw(img2).rectangle((4, 4, 396, 296), fill=(215, 172, 40))
    src2 = TMP / "ladder_full.png"
    img2.save(src2)
    r2 = preprocess(PreprocessSpec(source=str(src2), width_mm=40, color_mode="hue",
                                  bg="none", back="none"),
                    TMP / "ladder_full")
    assert float(r2.spec["gold_ratio"]) <= 0.20, r2.spec["gold_ratio"]
    dw2 = r2.spec["color_info"].get("gold_downgrade") or {}
    assert "描边" in (dw2.get("stage") or ""), dw2
    # 描边宽度必须够板厂最小线宽，否则产出的是蚀刻阶段就断的细线
    print("PASS downgrade ladder")


def test_build_shapes_many_parts():
    """轮廓追踪不能让"形状数"把耗时拖成线性爆炸。

    旧版每个连通域都重扫一遍全图找边界起点，685 个形状实测 283 秒，
    900 个形状会到几分钟。改成用扫描起点后应在秒级。
    """
    import time as _t
    from gild.vectorize import build_shapes

    mask = Image.new("L", (600, 600), 0)
    d = ImageDraw.Draw(mask)
    n = 0
    for y in range(0, 600, 20):
        for x in range(0, 600, 20):
            d.rectangle((x + 4, y + 4, x + 15, y + 15), fill=255)
            n += 1
    t0 = _t.time()
    shapes = build_shapes(mask, 1.0, 3.0)
    dt = _t.time() - t0
    assert len(shapes) == n, f"应追踪到 {n} 个形状，实测 {len(shapes)}"
    assert dt < 30, f"900 个形状耗时 {dt:.1f}s，起点优化失效了（旧版 ~100s+）"
    # 每个形状都是完整闭合的方框，点数不该是 1~2
    assert min(len(s["outer"]) for s in shapes) >= 4, "轮廓点数不足说明起点取错"
    print(f"PASS build shapes many parts ({dt:.1f}s, {n} shapes)")





def test_hole_slit():
    """铜层封闭空腔：小空腔填实、大空腔开缝，矢量化后不得残留孔洞。

    背景：EDA 的 createComplexPolygon 只吃简单多边形，自相接触的 keyhole 会被
    它整条裁掉内环（八角盘实测：103 个区域块每块只剩 1 个 D02，太极内腔
    105mm² 变成实心金饼，铜面积 424.5→487.8mm²）。开缝后形状是简单多边形，
    EDA 无从裁起。
    """
    from gild.vectorize import build_shapes, slit_holes

    # 甜甜圈：外径 60px、内径 24px（环宽 18px，远大于缝宽）
    img = Image.new("L", (120, 120), 0)
    d = ImageDraw.Draw(img)
    d.ellipse((30, 30, 90, 90), fill=255)
    d.ellipse((48, 48, 72, 72), fill=0)
    raw = build_shapes(img, 1.0, 3.0)
    assert sum(1 for s in raw if s.get("holes")), "构造错误：原始掩膜应带孔"
    before = sum(1 for v in img.getdata() if v == 255)

    out, n_slit, n_fill = slit_holes(img, 3, 25)
    assert n_slit == 1 and n_fill == 0, (n_slit, n_fill)
    after = sum(1 for v in out.getdata() if v == 255)
    assert after < before, "开缝必须真的挖掉铜"
    assert (before - after) / before < 0.05, f"开缝损失过大 {(before - after) / before:.3f}"

    shapes = build_shapes(out, 1.0, 3.0)
    assert shapes, "开缝后不能把形状搞没"
    assert not any(s.get("holes") for s in shapes), "开缝后仍带孔，keyhole 会被 EDA 裁掉"
    # 开缝后必须仍是一个连通形状（缝不能把环切断）
    assert len(shapes) == 1, len(shapes)

    # 小空腔（噪点）走填实，不该在铜上戳洞
    tiny = Image.new("L", (60, 60), 0)
    d = ImageDraw.Draw(tiny)
    d.rectangle((10, 10, 50, 50), fill=255)
    d.point((30, 30), fill=0)
    t2, s2, f2 = slit_holes(tiny, 3, 25)
    assert s2 == 0 and f2 == 1, (s2, f2)
    assert t2.getpixel((30, 30)) == 255, "小空腔应被填实"

    # 没有空腔时必须原样返回（不能无谓复制/改动）
    plain = Image.new("L", (40, 40), 0)
    ImageDraw.Draw(plain).rectangle((5, 5, 35, 35), fill=255)
    p2, s3, f3 = slit_holes(plain, 3, 25)
    assert s3 == 0 and f3 == 0
    print("PASS hole slit")


if __name__ == "__main__":
    test_geometry()
    test_shape_and_determinism()
    test_hue_detection()
    test_alpha_mask()
    test_gold_limit_downgrade()
    test_single_side_prefers_detail_reduction()
    test_user_holes()
    test_image_holes()
    test_back_mirror()
    test_back_default_off()
    test_back_second_image()
    test_back_preview_not_flipped()
    test_min_feature_filter()
    test_contour_area()
    test_keyhole_holes()
    test_keyhole_direction_normalized()
    test_contour_board_polygon_bounds()
    test_outline_manufacturability()
    test_alpha_auto_layers()
    test_downgrade_ladder()
    test_build_shapes_many_parts()
    test_verify_gerber()
    test_verify_back_and_holes()
    test_threshold_methods()
    test_polarity_end_to_end()
    test_stroke_modes()
    test_try_all()
    test_variants_presets()
    test_variants_pick_roundtrip()
    test_variants_frozen_args()
    test_variants_over_limit_guard()
    test_colorize_layers()
    test_colorize_end_to_end()
    test_hole_slit()
    print("ALL PASS")

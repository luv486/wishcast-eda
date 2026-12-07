"""图片预处理：本地/URL -> 归一化 -> 分色 -> 孔洞感知矢量 -> 板子几何 + 预览。

纯 Python，无 EDA 依赖。输出全部落 D 盘，确定性（同图同参 md5 一致）。

沉金露铜的着色语义（来自参考工程实测）：
  - 露铜区 -> 同时放 Top 铜层(layerId 1) + Top 阻焊层(layerId 5) -> 沉金呈金色
  - 板底区 -> 什么都不放 -> 阻焊通常是黑色
本模块只产出"画稿掩膜 + 矢量 + 板子几何"，EDA 落图留给 eda 层。

输入语义的处理顺序（重要）：
  1) 有可用 alpha（透明底 PNG）-> 直接用 alpha 当图案掩膜（最准确，不受配色影响）
  2) 否则抠背景（--bg auto，四角 floodfill）-> 减少照片/实景背景干扰
  3) 否则按色相/灰度分色
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from urllib.parse import urlparse

# 让 python -m image2pcb 在没装到 site-packages 时也能找到 D 盘依赖
_DEPS = os.environ.get("IMAGE2PCB_DEPS", "D:/ai_work/deps/image2pcb")
if os.path.isdir(_DEPS) and _DEPS not in sys.path:
    sys.path.insert(0, _DEPS)

from PIL import Image, ImageDraw, ImageFilter, ImageOps, UnidentifiedImageError  # noqa: E402

try:
    import requests  # noqa: E402
except ImportError:
    requests = None  # type: ignore

from .geometry import (  # noqa: E402
    DEFAULT_HOLE_DIA_MM, DEFAULT_MARGIN_MM, compute_board, offset_ring,
)

DARK_DEFAULT = (18, 18, 20)       # 板底（阻焊）视觉近似
GOLD_DEFAULT = (212, 175, 55)     # 沉金视觉近似
WHITE_DEFAULT = (238, 238, 238)   # 丝印白视觉近似
BG_MAGIC = (255, 0, 255)          # 抠背景用的哨兵色


@dataclass
class PreprocessSpec:
    source: str                   # 本地路径或 http(s) URL
    style: str = "enig"           # 目前只有 enig（沉金露铜）
    outline: str = "rect"         # rect | contour
    width_mm: float = 50.0        # 画稿目标宽度（mm）
    threshold: int = 128          # 灰度阈值 0-255（color_mode=gray 时）
    color_mode: str = "auto"      # auto | gray | hue | alpha | solid
    gold_hue: int = -1            # -1=自动；0-255=指定金色色相中心（PIL HSV H）
    gold_hue_tol: int = 22        # 色相容差（过大会把相邻的红色也算成金色）
    gold_min_v: int = 80          # 金色最小明度
    invert: bool = False          # 反转
    despeckle: bool = True        # 去孤立噪点
    simplify: float = 1.0         # 轮廓简化容差（像素）
    min_area: float = 3.0         # 小于此面积的轮廓丢弃（平方像素）
    max_side: int = 1600          # 处理时长边上限
    hanger: bool = True           # 是否加挂孔
    hanger_holes: int = 1         # 挂孔数量（1=顶部居中，2=左右）
    hole_dia_mm: float = DEFAULT_HOLE_DIA_MM
    margin_mm: float = DEFAULT_MARGIN_MM
    min_feature_mm: float = 0.12  # 铜最小特征宽度（低于板厂工艺下限会被蚀掉）
    bg: str = "auto"              # auto | none：自动抠背景
    auto_crop: bool = True        # 自动裁到画稿内容（去掉大片留白）
    crop_pad: float = 0.02        # 裁剪留白比例（画稿长边的百分比）
    scale_mode: str = "long"      # long=width_mm 指定长边；width=指定宽


@dataclass
class PreprocessResult:
    spec: dict
    width_mm: float               # 画稿宽（不是板宽）
    height_mm: float              # 画稿高
    image_w: int
    image_h: int
    mask_width: int
    mask_height: int
    gold_area_px: int
    total_area_px: int
    contours: int
    files: dict
    warnings: list
    board: dict | None = None


def load_image(source: str, timeout: float = 20.0) -> tuple[Image.Image, Image.Image | None]:
    """读图并统一格式。返回 (RGB 图, alpha 掩膜或 None)。"""
    p = urlparse(source)
    if p.scheme in ("http", "https"):
        if requests is None:
            raise RuntimeError("URL 输入需要 requests；本地路径不需要")
        resp = requests.get(source, timeout=timeout, headers={"User-Agent": "image2pcb/0.2"})
        resp.raise_for_status()
        raw = resp.content
        src = f"url:{source}"
    else:
        path = Path(source).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"图片不存在：{path}")
        raw = path.read_bytes()
        src = str(path)
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except UnidentifiedImageError as e:
        raise ValueError(f"不是可识别的图片：{src}") from e

    alpha = None
    if img.mode in ("RGBA", "LA") or "transparency" in img.info:
        rgba = img.convert("RGBA")
        alpha = rgba.getchannel("A")
        # 透明底按白合成，仅用于"没有 alpha 可用"时的颜色判断
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        bg.alpha_composite(rgba)
        img = bg.convert("RGB")
    else:
        img = img.convert("RGB")
    return img, alpha


def normalize(img: Image.Image, max_side: int = 1600) -> Image.Image:
    w, h = img.size
    scale = min(1.0, max_side / max(w, h))
    if scale < 1.0:
        img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
    return img


# PIL HSV 里黄色端大约在 20~45（255 制）；沉金挂件默认优先取这一带
_GOLD_BAND = (16, 48)


def detect_gold_hue(img: Image.Image) -> int:
    """统计主色相（PIL HSV H: 0-255）。

    优先取"金黄带"：二次元立绘常是"金色线条 + 红色主体"，若直接取最高频
    色相会把红色当主色（实测踩过）。所以金黄带占比达 8% 就优先用它。
    无主色返回 -1。
    """
    hsv = img.convert("HSV")
    hist = [0] * 256
    hs = hsv.load()
    w, h = hsv.size
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            H, S, V = hs[x, y]
            if S >= 90 and V >= 110:
                hist[H] += 1
    total = sum(hist)
    if total < 20:
        return -1
    lo, hi = _GOLD_BAND
    band = sum(hist[lo:hi + 1])
    if band >= total * 0.08:
        return max(range(lo, hi + 1), key=lambda i: hist[i])
    return max(range(256), key=lambda i: hist[i])


def hue_spread(img: Image.Image) -> int:
    """高饱和像素落在多少个明显不同的色相簇里 —— 用于识别"照片/多色图"。"""
    hsv = img.convert("HSV")
    hist = [0] * 256
    hs = hsv.load()
    w, h = hsv.size
    tot = 0
    for y in range(0, h, 3):
        for x in range(0, w, 3):
            H, S, V = hs[x, y]
            if S >= 80 and V >= 80:
                hist[H] += 1
                tot += 1
    if not tot:
        return 0
    peaks = 0
    for i in range(256):
        if hist[i] >= tot * 0.04 and hist[i] >= hist[(i - 1) % 256] and hist[i] >= hist[(i + 1) % 256]:
            peaks += 1
    return peaks


def alpha_usable(alpha: Image.Image | None) -> bool:
    """有真实透明区域（既非全不透明也非全透明）才值得用 alpha 当掩膜。"""
    if alpha is None:
        return False
    hist = alpha.histogram()
    total = sum(hist)
    if not total:
        return False
    transparent = sum(hist[:128]) / total
    return 0.01 <= transparent <= 0.98


def remove_background(img: Image.Image, tol: int = 32) -> tuple[Image.Image, float]:
    """从四角 floodfill 抠背景，返回 (前景掩膜 255=前景, 被抠掉比例)。

    只对"背景是连通且颜色接近角点"的图有效（照片纯色背景、扫描稿、白底插画）。
    """
    w, h = img.size
    probe = img.copy()
    seeds = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    for s in seeds:
        if probe.getpixel(s) == BG_MAGIC:
            continue
        try:
            ImageDraw.floodfill(probe, s, BG_MAGIC, thresh=tol)
        except Exception:
            pass
    # 前景 = 不是哨兵色的像素
    src = probe.load()
    mask = Image.new("L", (w, h), 0)
    dst = mask.load()
    removed = 0
    for y in range(h):
        for x in range(w):
            if src[x, y] != BG_MAGIC:
                dst[x, y] = 255
            else:
                removed += 1
    return mask, removed / float(w * h)


def enforce_min_feature(mask: Image.Image, mm_per_px: float,
                        min_feature_mm: float) -> tuple[Image.Image, float, int]:
    """形态学开运算去掉过细特征（低于板厂最小线宽，蚀刻会断）。

    返回 (新掩膜, 被移除面积比例, 等效核尺寸px)。
    """
    if min_feature_mm <= 0 or mm_per_px <= 0:
        return mask, 0.0, 1
    k = max(1, int(round(min_feature_mm / mm_per_px)))
    if k <= 2:
        return mask, 0.0, k
    if k % 2 == 0:
        k += 1
    # PIL 的 MinFilter/MaxFilter 核太大极慢，用多次 3x3 逼近
    work = mask
    passes = max(1, k // 2)
    for _ in range(passes):
        work = work.filter(ImageFilter.MinFilter(3))
    for _ in range(passes):
        work = work.filter(ImageFilter.MaxFilter(3))
    before = sum(1 for v in mask.getdata() if v == 255)
    after = sum(1 for v in work.getdata() if v == 255)
    ratio = (before - after) / before if before else 0.0
    return work, ratio, passes * 2 + 1


def make_mask(img: Image.Image, spec: PreprocessSpec,
              alpha: Image.Image | None = None
              ) -> tuple[Image.Image, list, dict, list, Image.Image | None]:
    """生成露铜掩膜：白=露铜，黑=板底。

    返回 (mask, contours, info, warnings, silhouette)。
    silhouette = "画稿主体"掩膜（含黑色内部），只用于异形板框：
    金色区域常是细线，不能拿它当板子外形。
    """
    warnings: list[str] = []
    info: dict = {}
    silhouette = None
    mode = spec.color_mode

    if mode == "auto":
        if alpha_usable(alpha):
            mode = "alpha"
        else:
            mode = "hue" if detect_gold_hue(img) >= 0 else "gray"
    info["color_mode"] = mode

    if mode == "alpha":
        mask = alpha.point(lambda v: 255 if v >= 128 else 0).convert("L")
        silhouette = alpha.point(lambda v: 255 if v > 8 else 0).convert("L")
        info["alpha"] = True
    elif mode == "solid":
        # 剪影沉金：整个主体（含黑色内部）做金属，适合照片/实拍/主体明确的图
        if alpha_usable(alpha):
            silhouette = alpha.point(lambda v: 255 if v > 8 else 0).convert("L")
            mask = silhouette
            info["alpha"] = True
        else:
            fg, bg_ratio = remove_background(img)
            info["bg_removed"] = round(bg_ratio, 4)
            if 0.02 < bg_ratio < 0.92:
                silhouette = fg
                mask = fg
                warnings.append(f"剪影模式：已抠背景（{bg_ratio * 100:.0f}% 面积）")
            else:
                # 背景扣不掉就退化为灰度
                mode = "gray"
                info["color_mode"] = "gray"
                gray = ImageOps.grayscale(img)
                if spec.despeckle:
                    gray = gray.filter(ImageFilter.MedianFilter(size=3))
                bw = gray.point(lambda v: 255 if v < spec.threshold else 0, mode="1").convert("L")
                mask = ImageOps.invert(bw) if spec.invert else bw
                warnings.append("剪影模式未能分离背景，已退化为灰度分色")
    elif mode == "gray":
        gray = ImageOps.grayscale(img)
        if spec.despeckle:
            gray = gray.filter(ImageFilter.MedianFilter(size=3))
        bw = gray.point(lambda v: 255 if v < spec.threshold else 0, mode="1").convert("L")
        mask = ImageOps.invert(bw) if spec.invert else bw
    else:
        # 色相分色（先把背景抠掉，避免背景色被当成金属区）
        bg_ratio = 0.0
        fg = None
        if spec.bg == "auto":
            fg, bg_ratio = remove_background(img)
            info["bg_removed"] = round(bg_ratio, 4)
            if 0.02 < bg_ratio < 0.92:
                warnings.append(f"已自动抠背景（{bg_ratio * 100:.0f}% 面积）")
                silhouette = fg
            else:
                fg = None
        hsv = img.convert("HSV")
        src = hsv.load()
        fgp = fg.load() if fg is not None else None
        w, h = img.size
        out = Image.new("L", (w, h), 0)
        dst = out.load()
        hue_center = detect_gold_hue(img) if spec.gold_hue < 0 else spec.gold_hue
        info["gold_hue"] = hue_center
        for y in range(h):
            for x in range(w):
                if fgp is not None and fgp[x, y] == 0:
                    continue
                H, S, V = src[x, y]
                dh = min(abs(H - hue_center), 256 - abs(H - hue_center))
                if dh <= spec.gold_hue_tol and V >= spec.gold_min_v and S >= 40:
                    dst[x, y] = 255
        if spec.invert:
            out = ImageOps.invert(out)
        mask = out
        if spec.despeckle:
            mask = mask.filter(ImageFilter.MedianFilter(size=3))

        spread = hue_spread(img)
        info["hue_peaks"] = spread
        if spread >= 6:
            warnings.append(
                f"这张图有 {spread} 个明显色相簇，属于照片/多色图；"
                "沉金只保留单一色相，效果可能失真，建议先用线稿或纯色立绘"
            )

    mm_per_px = spec.width_mm / max(1, img.size[0])
    info["mm_per_px_on_full_image"] = round(mm_per_px, 6)

    contours = find_contours(mask, spec.simplify, spec.min_area)
    return mask, contours, info, warnings, silhouette


def find_contours(mask: Image.Image, simplify: float = 1.0, min_area: float = 3.0) -> list:
    """Moore 邻域跟踪提取外轮廓；返回 [[(x,y),...], ...]（仅外圈，不含孔洞）。"""
    w, h = mask.size
    px = mask.load()
    visited = bytearray(w * h)
    contours: list[list[tuple[int, int]]] = []

    def foreground(x: int, y: int) -> bool:
        return 0 <= x < w and 0 <= y < h and px[x, y] == 255

    def mark(x: int, y: int) -> None:
        visited[y * w + x] = 1

    dirs = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]

    for y in range(h):
        for x in range(w):
            if visited[y * w + x] or not foreground(x, y):
                continue
            start = (x, y)
            contour: list[tuple[int, int]] = [start]
            mark(x, y)
            cx, cy = x, y
            bx, by = x - 1, y
            steps = 0
            max_steps = w * h * 4
            while steps < max_steps:
                steps += 1
                found = False
                try:
                    d0 = dirs.index((bx - cx, by - cy))
                except ValueError:
                    d0 = 4
                for k in range(1, 9):
                    d = (d0 + k) % 8
                    nx, ny = cx + dirs[d][0], cy + dirs[d][1]
                    if foreground(nx, ny):
                        prev = contour[-1]
                        if len(contour) < 2 or (nx - prev[0], ny - prev[1]) != (
                            prev[0] - contour[-2][0], prev[1] - contour[-2][1]
                        ):
                            contour.append((nx, ny))
                        else:
                            contour[-1] = (nx, ny)
                        bx, by = cx, cy
                        cx, cy = nx, ny
                        mark(nx, ny)
                        found = True
                        break
                if not found:
                    break
                if (cx, cy) == start and len(contour) > 2:
                    break
            if len(contour) >= 4:
                area = abs(shoelace_area(contour))
                if area >= min_area:
                    contours.append(simplify_points(contour, simplify) if simplify > 0 else contour)
    return contours


def shoelace_area(points: list[tuple[float, float]]) -> float:
    s = 0.0
    n = len(points)
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return s / 2.0


def simplify_points(points: list[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    if len(points) <= 3 or tol <= 0:
        return points
    mid = len(points) // 2
    a = _rdp(points[: mid + 1], tol)
    b = _rdp(points[mid:], tol)
    return a[:-1] + b


def _rdp(points: list[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    if len(points) <= 2:
        return points
    x1, y1 = points[0]
    x2, y2 = points[-1]
    dx, dy = x2 - x1, y2 - y1
    den = math.hypot(dx, dy)
    best, idx = -1.0, 0
    for i in range(1, len(points) - 1):
        px, py = points[i]
        if den < 1e-9:
            d = math.hypot(px - x1, py - y1)
        else:
            d = abs(dy * px - dx * py + x2 * y1 - y2 * x1) / den
        if d > best:
            best, idx = d, i
    if best <= tol:
        return [points[0], points[-1]]
    return _rdp(points[: idx + 1], tol)[:-1] + _rdp(points[idx:], tol)


def content_box(mask: Image.Image, pad_ratio: float = 0.02) -> tuple[int, int, int, int]:
    """掩膜内容的外接框（+少量留白）。裁剪掩膜和主体轮廓都要用同一个框。"""
    bbox = mask.getbbox()
    if not bbox:
        return (0, 0, mask.size[0], mask.size[1])
    x0, y0, x1, y1 = bbox
    w, h = mask.size
    pad = int(round(max(x1 - x0, y1 - y0) * pad_ratio))
    return (max(0, x0 - pad), max(0, y0 - pad), min(w, x1 + pad), min(h, y1 + pad))


def crop_to_content(mask: Image.Image, pad_ratio: float = 0.02) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """裁到掩膜内容的外接框。源图常带大片留白，不裁会导致板子一半是空的。"""
    box = content_box(mask, pad_ratio)
    return mask.crop(box), box


def contour_board_polygon(outer_px: list[tuple[int, int]], geo, mm_per_px: float,
                          hole_dia_mm: float) -> list[tuple[float, float]]:
    """异形板框：画稿外形外扩 margin + 顶部挂孔凸耳，并成一个连通轮廓。

    做法是在"板子坐标系"的光栅画布上画：外扩用粗描边实现（等价形态学膨胀），
    凸耳画成矩形，两者天然并集，再追踪外轮廓回 mm。
    纯矢量 union 在无 shapely 的情况下容易自交，光栅法更稳。
    """
    pm = max(1, int(round(geo.margin / mm_per_px)))          # 左右/下边距 px
    pt = max(1, int(round(geo.top_band / mm_per_px)))        # 顶部挂孔带 px
    aw, ah = None, None
    xs = [p[0] for p in outer_px]
    ys = [p[1] for p in outer_px]
    aw = max(xs) + 1
    ah = max(ys) + 1
    W = aw + 2 * pm
    H = ah + pm + pt

    layer = Image.new("L", (W, H), 0)
    d = ImageDraw.Draw(layer)
    shifted = [(pm + x, pt + y) for x, y in outer_px]
    d.polygon(shifted, fill=255)
    d.line(shifted + [shifted[0]], fill=255, width=2 * pm, joint="curve")

    if geo.hole_positions:
        d_mm = [h["d"] for h in geo.hole_positions]
        half = max(d_mm) / 2.0 + 1.2
        badge_top = pt + min(ys)
        for h in geo.hole_positions:
            x0 = (h["x"] - half) / mm_per_px
            x1 = (h["x"] + half) / mm_per_px
            # 从板顶（y=0）向下延伸，咬进画稿 1.5mm，确保与主体连通
            d.rectangle([x0, 0, x1, badge_top + 1.5 / mm_per_px], fill=255)

    from .vectorize import build_shapes
    shapes = build_shapes(layer, 0.8, 4)
    if not shapes:
        return []
    biggest = max(shapes, key=lambda s: abs(shoelace_area(s["outer"])))
    return [(x * mm_per_px, geo.board_h - y * mm_per_px) for x, y in biggest["outer"]]


def render_preview(mask: Image.Image, geo, outline: str, outline_pts_mm: list | None,
                   board_dark=DARK_DEFAULT, gold=GOLD_DEFAULT, silk=WHITE_DEFAULT) -> Image.Image:
    """渲染"下单效果预览"：含板子边距、板框、挂孔。"""
    out_w_mm, out_h_mm = geo.board_w, geo.board_h
    scale = mask.size[0] / geo.art_w if geo.art_w else 1.0   # px per mm（画稿分辨率）
    W, H = int(round(out_w_mm * scale)), int(round(out_h_mm * scale))
    cap = 1400
    if W > cap:
        k = cap / W
        W, H = max(1, int(W * k)), max(1, int(H * k))
        scale *= k
    else:
        W, H = max(1, W), max(1, H)

    # 板外 = 浅灰，板内 = 阻焊深色
    img = Image.new("RGB", (W, H), (58, 58, 62))
    d = ImageDraw.Draw(img)

    def bx(x_mm: float) -> float:
        return x_mm * scale

    def by(y_mm: float) -> float:
        return (out_h_mm - y_mm) * scale

    if outline == "contour" and outline_pts_mm:
        poly = [(bx(x), by(y)) for x, y in outline_pts_mm]
        d.polygon(poly, fill=board_dark)
    else:
        d.rectangle([bx(0), by(out_h_mm), bx(out_w_mm), by(0)], fill=board_dark)

    # 画稿：金=掩膜内，其余=板底色。预览是屏幕图（Y 向下），与图像像素坐标同向，不翻转。
    # （Y 翻转只发生在转 PCB 画布坐标时，见 eda.py）
    gold_layer = Image.new("RGB", mask.size, gold)
    dark_layer = Image.new("RGB", mask.size, board_dark)
    art = Image.composite(gold_layer, dark_layer, mask)
    art = art.resize((max(1, int(round(geo.art_w * scale))),
                      max(1, int(round(geo.art_h * scale)))), Image.LANCZOS)
    img.paste(art, (int(round(bx(geo.art_x))), int(round(by(geo.art_y + geo.art_h)))))

    d = ImageDraw.Draw(img)
    if outline == "contour" and outline_pts_mm:
        poly = [(bx(x), by(y)) for x, y in outline_pts_mm]
        d.line(poly + [poly[0]], fill=silk, width=2, joint="curve")
    else:
        d.rectangle([bx(0), by(out_h_mm), bx(out_w_mm), by(0)], outline=silk, width=2)

    # 挂孔：浅色圆 = 镂空
    for hole in geo.hole_positions:
        r = hole["d"] / 2.0 * scale
        cx, cy = bx(hole["x"]), by(hole["y"])
        d.ellipse([cx - r, cy - r, cx + r, cy + r],
                  fill=(236, 236, 236), outline=(120, 120, 124), width=2)
    return img


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def preprocess(spec: PreprocessSpec, out_dir: str | Path) -> PreprocessResult:
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)

    img, alpha = load_image(spec.source)
    img = normalize(img, spec.max_side)
    if alpha is not None:
        alpha = normalize(alpha, spec.max_side)
    full_w, full_h = img.size

    mask, _contours, color_info, warnings, silhouette = make_mask(img, spec, alpha)
    if not mask.getbbox():
        raise ValueError("分色后没有可露铜的区域：请换 --color-mode / 调 --threshold，或确认图片不是全透明")

    # 裁到画稿内容：去掉大片留白，否则板子一半是空的、有效分辨率被稀释
    crop_box = (0, 0, full_w, full_h)
    if spec.auto_crop:
        crop_box = content_box(mask, spec.crop_pad)
        mask = mask.crop(crop_box)
        if silhouette is not None:
            silhouette = silhouette.crop(crop_box)
        if crop_box != (0, 0, full_w, full_h):
            warnings.append(
                f"已自动裁到画稿内容（原图 {full_w}x{full_h} -> {mask.size[0]}x{mask.size[1]}）")

    mw, mh = mask.size
    # 尺寸语义：默认 long=长边为 width_mm；width=宽为 width_mm
    mm_per_px = spec.width_mm / (max(mw, mh) if spec.scale_mode == "long" else mw)
    art_w_mm = round(mw * mm_per_px, 3)
    art_h_mm = round(mh * mm_per_px, 3)

    # 最小特征宽度：低于板厂工艺下限的线蚀刻会断，先做形态学开运算
    mask, thin_ratio, kernel = enforce_min_feature(mask, mm_per_px, spec.min_feature_mm)
    if thin_ratio > 0.02:
        warnings.append(
            f"{thin_ratio * 100:.1f}% 的图案低于 {spec.min_feature_mm}mm 线宽（板厂工艺下限），"
            f"已过滤（等效核 {kernel}px）；需要更多细节请加大 --width-mm")
    color_info["thin_removed_ratio"] = round(thin_ratio, 4)
    color_info["min_feature_kernel_px"] = kernel
    color_info["mm_per_px"] = round(mm_per_px, 5)

    gold_px = sum(1 for v in mask.getdata() if v == 255)
    if gold_px == 0:
        raise ValueError("最小线宽过滤后没有剩图案：请调小 --min-feature-mm 或加大 --width-mm")

    # 孔洞感知矢量（像素坐标）
    from .vectorize import build_shapes, to_keyhole
    shapes = build_shapes(mask, spec.simplify, spec.min_area)
    if not shapes:
        raise ValueError("轮廓矢量化后为空（图太小或 --min-area 过大）")
    keyholes = [k for k in (to_keyhole(s) for s in shapes) if len(k) >= 4]
    keyholes_mm = [[(round(x * mm_per_px, 4), round(y * mm_per_px, 4)) for x, y in kh]
                   for kh in keyholes]

    # 板子几何（画稿 + 边距 + 顶部挂孔带）
    holes = spec.hanger_holes if spec.hanger else 0
    geo = compute_board(art_w_mm, art_h_mm, margin=spec.margin_mm,
                        hole_dia=spec.hole_dia_mm, hole_count=holes)

    # 异形板框：跟"画稿主体外形"，不是跟金色区域（金色常是细线，会被拆成碎片）。
    # 主体掩膜 = 抠背景后的前景 / alpha / 退化为金色掩膜本身。
    outline_pts_mm: list[tuple[float, float]] = []
    if spec.outline == "contour":
        src = silhouette if silhouette is not None else mask
        src_shapes = build_shapes(src, spec.simplify, spec.min_area)
        if src_shapes:
            biggest = max(src_shapes, key=lambda s: abs(shoelace_area(s["outer"])))
            outline_pts_mm = contour_board_polygon(
                biggest["outer"], geo, mm_per_px, spec.hole_dia_mm)
        if not outline_pts_mm:
            warnings.append("未能提取画稿主体外形，异形板框退化为矩形")
        color_info["outline_source"] = "silhouette" if silhouette is not None else "gold_mask"

    # SVG（evenodd 挖孔，供人工/第三方查看）
    svg_parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{geo.art_w:.3f}mm" '
        f'height="{geo.art_h:.3f}mm" viewBox="0 0 {geo.art_w:.3f} {geo.art_h:.3f}">',
        '<g fill="#000" fill-rule="evenodd">',
    ]
    for s in shapes:
        for ring in [s["outer"]] + list(s["holes"]):
            pts = " ".join(f"{x * mm_per_px:.3f},{y * mm_per_px:.3f}" for x, y in ring)
            svg_parts.append(f"<polygon points=\"{pts}\"/>")
    svg_parts += ["</g>", "</svg>"]

    preview = render_preview(mask, geo, spec.outline, outline_pts_mm)

    f_mask = out / "mask.png"
    f_svg = out / "outline.svg"
    f_prev = out / "preview.png"
    f_spec = out / "preprocess.json"
    f_norm = out / "source.png"
    f_keyhole = out / "keyholes.json"
    f_board = out / "board.json"
    img.save(f_norm)
    mask.save(f_mask)
    f_svg.write_text("\n".join(svg_parts), encoding="utf-8")
    preview.save(f_prev)
    f_keyhole.write_text(
        json.dumps({"shapes": keyholes_mm}, ensure_ascii=False), encoding="utf-8")
    f_board.write_text(json.dumps({
        "board": geo.to_dict(),
        "outline": spec.outline,
        "outline_points_mm": [[round(x, 4), round(y, 4)] for x, y in outline_pts_mm],
        "mm_per_px": round(mm_per_px, 6),
        "art_px": [mw, mh],
        "crop_box": list(crop_box),
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    result = PreprocessResult(
        spec=asdict(spec),
        width_mm=art_w_mm,
        height_mm=art_h_mm,
        image_w=mw,
        image_h=mh,
        mask_width=mw,
        mask_height=mh,
        gold_area_px=gold_px,
        total_area_px=mw * mh,
        contours=len(keyholes),
        files={
            "source": str(f_norm),
            "mask": str(f_mask),
            "svg": str(f_svg),
            "preview": str(f_prev),
            "keyholes": str(f_keyhole),
            "board": str(f_board),
        },
        warnings=warnings,
        board=geo.to_dict(),
    )
    result.spec["color_info"] = color_info
    result.spec["shape_count"] = len(shapes)
    result.spec["hole_count"] = sum(len(s["holes"]) for s in shapes)
    result.spec["min_feature_mm"] = spec.min_feature_mm
    # 确定性：同图同参 -> 同 md5；报告里不写时间戳
    result.files["sha256"] = {k: sha256(Path(v)) for k, v in result.files.items()}
    f_spec.write_text(json.dumps(asdict(result), ensure_ascii=False, indent=2), encoding="utf-8")
    result.files["report"] = str(f_spec)
    return result

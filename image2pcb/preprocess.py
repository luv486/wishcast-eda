"""图片预处理：本地/URL -> 归一化 -> 二值/分色 -> SVG 轮廓 + 预览图。

纯 Python，无 EDA 依赖。输出全部落 D 盘，确定性（同图同参 md5 一致）。

沉金露铜的着色语义（来自参考工程实测）：
  - 露铜区（亮/高光）-> 同时放 Top 铜层(layerId 1) + Top 阻焊层(layerId 5) -> 沉金呈金色
  - 板底区（暗/背景）-> 什么都不放 -> 阻焊通常是黑色
  - 细线/文字用白色丝印（layerId 3）补一层
本模块只做前两步的二值分色与轮廓提取，EDA 落图留给 eda 层。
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

DARK_DEFAULT = (18, 18, 20)       # 板底（阻焊）视觉近似
GOLD_DEFAULT = (212, 175, 55)     # 沉金视觉近似
WHITE_DEFAULT = (238, 238, 238)   # 丝印白视觉近似


@dataclass
class PreprocessSpec:
    source: str                   # 本地路径或 http(s) URL
    style: str = "enig"           # 目前只有 enig（沉金露铜）
    outline: str = "rect"         # rect | contour
    width_mm: float = 50.0        # 板子目标宽度（mm）
    threshold: int = 128          # 灰度阈值 0-255（color_mode=gray 时）
    color_mode: str = "auto"      # auto | gray | hue | lightness
    gold_hue: int = -1            # -1=自动；0-255=指定金色色相中心（PIL HSV H）
    gold_hue_tol: int = 40        # 色相容差
    gold_min_v: int = 80          # 金色最小明度
    invert: bool = False          # 反转
    despeckle: bool = True        # 去孤立噪点
    simplify: float = 1.0         # 轮廓简化容差（像素）
    min_area: float = 3.0         # 小于此面积的轮廓丢弃（平方像素）
    max_side: int = 1600          # 处理时长边上限
    hanger: bool = True           # 是否在顶部加挂孔


@dataclass
class PreprocessResult:
    spec: dict
    width_mm: float
    height_mm: float
    image_w: int
    image_h: int
    mask_width: int
    mask_height: int
    gold_area_px: int
    total_area_px: int
    contours: int
    files: dict
    warnings: list


def load_image(source: str, timeout: float = 20.0) -> Image.Image:
    p = urlparse(source)
    if p.scheme in ("http", "https"):
        if requests is None:
            raise RuntimeError("URL 输入需要 requests；本地路径不需要")
        resp = requests.get(source, timeout=timeout, headers={"User-Agent": "image2pcb/0.1"})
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
    # 统一到 RGB，透明底按白处理（二次元立绘常见透明 PNG）
    if img.mode in ("RGBA", "LA") or "transparency" in img.info:
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        bg.alpha_composite(rgba)
        img = bg.convert("RGB")
    else:
        img = img.convert("RGB")
    return img


def normalize(img: Image.Image, max_side: int = 1600) -> Image.Image:
    w, h = img.size
    scale = min(1.0, max_side / max(w, h))
    if scale < 1.0:
        img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
    return img


def detect_gold_hue(img: Image.Image) -> int:
    """从图片的高饱和高亮像素里统计主色相（PIL HSV 的 H: 0-255）。"""
    hsv = img.convert("HSV")
    hist = [0] * 256
    hs = hsv.load()
    w, h = hsv.size
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            H, S, V = hs[x, y]
            if S >= 90 and V >= 110:
                hist[H] += 1
    best = max(range(256), key=lambda i: hist[i])
    return best if hist[best] >= 20 else -1


def make_mask(img: Image.Image, spec: PreprocessSpec) -> tuple[Image.Image, list, dict]:
    """生成露铜掩膜：白=露铜，黑=板底。返回 (mask_L, contours, info)。"""
    mode = spec.color_mode
    if mode == "auto":
        mode = "hue" if detect_gold_hue(img) >= 0 else "gray"
    info = {"color_mode": mode}

    if mode == "gray":
        gray = ImageOps.grayscale(img)
        if spec.despeckle:
            gray = gray.filter(ImageFilter.MedianFilter(size=3))
        bw = gray.point(lambda v: 255 if v < spec.threshold else 0, mode="1").convert("L")
        mask = ImageOps.invert(bw) if spec.invert else bw
    else:
        hsv = img.convert("HSV")
        src = hsv.load()
        w, h = img.size
        out = Image.new("L", (w, h), 0)
        dst = out.load()
        hue_center = detect_gold_hue(img) if spec.gold_hue < 0 else spec.gold_hue
        info["gold_hue"] = hue_center
        for y in range(h):
            for x in range(w):
                H, S, V = src[x, y]
                dh = min(abs(H - hue_center), 256 - abs(H - hue_center))
                if dh <= spec.gold_hue_tol and V >= spec.gold_min_v and S >= 40:
                    dst[x, y] = 255
        if spec.invert:
            out = ImageOps.invert(out)
        mask = out
        if spec.despeckle:
            mask = mask.filter(ImageFilter.MedianFilter(size=3))

    contours = find_contours(mask, spec.simplify, spec.min_area)
    return mask, contours, info


def find_contours(mask: Image.Image, simplify: float = 1.0, min_area: float = 3.0) -> list:
    """Moore 邻域跟踪提取外轮廓；返回 [[(x,y),...], ...]。

    不依赖 cv2；对二值掩膜逐行扫描，遇到未访问的前景像素就跟踪其外接轮廓。
    """
    w, h = mask.size
    px = mask.load()
    visited = bytearray(w * h)
    contours: list[list[tuple[int, int]]] = []

    def foreground(x: int, y: int) -> bool:
        return 0 <= x < w and 0 <= y < h and px[x, y] == 255

    def mark(x: int, y: int) -> None:
        visited[y * w + x] = 1

    # 8 邻域顺时针，从右侧开始
    dirs = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]

    for y in range(h):
        for x in range(w):
            if visited[y * w + x] or not foreground(x, y):
                continue
            # 跟踪外边界：用 Moore-neighbor tracing（Jacob's stopping criterion）
            start = (x, y)
            contour: list[tuple[int, int]] = [start]
            mark(x, y)
            cx, cy = x, y
            bx, by = x - 1, y          # 上一步来的方向（左侧）
            steps = 0
            max_steps = w * h * 4
            while steps < max_steps:
                steps += 1
                found = False
                # 从上一步方向的下一条边开始找前景邻居
                try:
                    d0 = dirs.index((bx - cx, by - cy))
                except ValueError:
                    d0 = 4
                for k in range(1, 9):
                    d = (d0 + k) % 8
                    nx, ny = cx + dirs[d][0], cy + dirs[d][1]
                    if foreground(nx, ny):
                        # 简化：只保留拐点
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
    """Ramer-Douglas-Peucker 简化（闭合环首尾各跑一次）。"""
    if len(points) <= 3 or tol <= 0:
        return points
    first, last = points[0], points[-1]
    # 闭合环：拆成两半分别简化，避免首末点重合导致退化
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


def mask_to_svg(mask: Image.Image, contours: list, width_mm: float, height_mm: float) -> str:
    """把露铜轮廓变成 SVG（单位 mm），供离线预览与 EDA 矢量输入。"""
    w, h = mask.size
    sx, sy = width_mm / w, height_mm / h
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width_mm:.3f}mm" '
        f'height="{height_mm:.3f}mm" viewBox="0 0 {width_mm:.3f} {height_mm:.3f}">'
    ]
    for ring in contours:
        if len(ring) < 3:
            continue
        pts = " ".join(f"{x * sx:.3f},{y * sy:.3f}" for x, y in ring)
        parts.append(f'<polygon points="{pts}" fill="black"/>')
    parts.append("</svg>")
    return "\n".join(parts)


def render_preview(mask: Image.Image, contours: list, width_mm: float, height_mm: float,
                   outline: str, board_dark=DARK_DEFAULT, gold=GOLD_DEFAULT,
                   silk=WHITE_DEFAULT, hanger: bool = True) -> Image.Image:
    """生成彩色预览：金=露铜沉金，深色=板底，白边=丝印。"""
    W, H = mask.size
    # 直接用掩膜逐像素上色，避免轮廓跟踪误差影响预览
    prev = Image.new("RGB", (W, H), board_dark)
    mp = mask.load()
    pp = prev.load()
    for y in range(H):
        for x in range(W):
            if mp[x, y] == 255:
                pp[x, y] = gold
    d = ImageDraw.Draw(prev)
    if outline == "contour" and contours:
        outer = max(contours, key=lambda r: abs(shoelace_area(r)))
        pts = [(int(x), int(y)) for x, y in outer]
        d.line(pts + [pts[0]], fill=silk, width=2, joint="curve")
    if hanger:
        hy = int(H * 0.05)
        for hx in (int(W * 0.12), int(W * 0.88)):
            r = max(4, int(W * 0.02))
            d.ellipse((hx - r, hy - r, hx + r, hy + r), outline=silk, width=2)
    return prev


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def preprocess(spec: PreprocessSpec, out_dir: str | Path) -> PreprocessResult:
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)

    img = normalize(load_image(spec.source), spec.max_side)
    iw, ih = img.size
    height_mm = spec.width_mm * ih / iw
    mask, contours, color_info = make_mask(img, spec)

    gold_px = sum(1 for v in mask.getdata() if v == 255)
    svg = mask_to_svg(mask, contours, spec.width_mm, height_mm)
    preview = render_preview(mask, contours, spec.width_mm, height_mm, spec.outline,
                             hanger=spec.hanger)

    # 孔洞感知矢量：keyhole 点串（像素坐标），供 EDA 落图用
    from .vectorize import build_shapes, to_keyhole
    shapes = build_shapes(mask, spec.simplify, spec.min_area)
    keyholes = [to_keyhole(s) for s in shapes if to_keyhole(s)]
    # 归一化为 SVG mm 坐标（与 outline.svg 同一尺度）
    sx, sy = spec.width_mm / iw, height_mm / ih
    keyholes_mm = [[(round(x * sx, 4), round(y * sy, 4)) for x, y in kh]
                   for kh in keyholes]

    f_mask = out / "mask.png"
    f_svg = out / "outline.svg"
    f_prev = out / "preview.png"
    f_spec = out / "preprocess.json"
    f_norm = out / "source.png"
    f_keyhole = out / "keyholes.json"
    img.save(f_norm)
    mask.save(f_mask)
    f_svg.write_text(svg, encoding="utf-8")
    preview.save(f_prev)
    f_keyhole.write_text(
        json.dumps({"shapes": keyholes_mm}, ensure_ascii=False), encoding="utf-8")

    result = PreprocessResult(
        spec=asdict(spec),
        width_mm=round(spec.width_mm, 3),
        height_mm=round(height_mm, 3),
        image_w=iw,
        image_h=ih,
        mask_width=iw,
        mask_height=ih,
        gold_area_px=gold_px,
        total_area_px=iw * ih,
        contours=len(keyholes),
        files={
            "source": str(f_norm),
            "mask": str(f_mask),
            "svg": str(f_svg),
            "preview": str(f_prev),
            "keyholes": str(f_keyhole),
        },
        warnings=[],
    )
    result.spec["color_info"] = color_info
    result.spec["shape_count"] = len(shapes)
    result.spec["hole_count"] = sum(len(s["holes"]) for s in shapes)
    # 确定性：同图同参 -> 同 md5；报告里不写时间戳
    result.files["sha256"] = {k: sha256(Path(v)) for k, v in result.files.items()}
    f_spec.write_text(json.dumps(asdict(result), ensure_ascii=False, indent=2), encoding="utf-8")
    result.files["report"] = str(f_spec)
    return result

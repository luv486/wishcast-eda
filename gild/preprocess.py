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

# 让 python -m gild 在没装到 site-packages 时也能找到 D 盘依赖
# 目录已随包更名（image2pcb -> gild）；旧变量与旧目录名保留兜底，
# 避免别人机器上还留着 IMAGE2PCB_DEPS 的脚本一夜失效。
_DEPS = (os.environ.get("GILD_DEPS") or os.environ.get("IMAGE2PCB_DEPS")
         or "D:/ai_work/deps/gild")
if os.path.isdir(_DEPS) and _DEPS not in sys.path:
    sys.path.insert(0, _DEPS)

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps, UnidentifiedImageError  # noqa: E402

try:
    import requests  # noqa: E402
except ImportError:
    requests = None  # type: ignore

from .geometry import (  # noqa: E402
    DEFAULT_CORNER_RADIUS_MM, DEFAULT_HOLE_DIA_MM, DEFAULT_MARGIN_MM,
    HOLE_EDGE_CLEARANCE_MM, Hole, Slot, compute_board, dt_slot, offset_ring,
    rounded_rect_outline,
)
from .holes import detect_holes  # noqa: E402
from .outline_check import (  # noqa: E402
    DEFAULT_MILL_DIA_MM, MIN_NECK_MM, check_outline, clean_ring,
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
    threshold: int = 128          # 灰度阈值 0-255（threshold_method=fixed 时生效）
    threshold_method: str = "auto"  # auto|otsu|triangle|isodata|fixed
    polarity: str = "auto"        # auto（按背景判方向）| dark | light
    color_mode: str = "auto"      # auto | gray | hue | alpha | solid
    gold_hue: int = -1            # -1=自动；0-255=指定金色色相中心（PIL HSV H）
    gold_hue_tol: int = 22        # 色相容差（过大会把相邻的红色也算成金色）
    gold_min_v: int = 80          # 金色最小明度
    invert: bool = False          # 反转
    despeckle: bool = True        # 去孤立噪点
    # 铜层里的封闭空腔（Gerber 内环）必须在矢量化前开一道缝连通到外部：
    # EDA 的 createComplexPolygon 只吃简单多边形，自相接触的 keyhole 会被它
    # 整条裁掉内环（八角盘实测：103 个区域块每块只剩 1 个 D02，太极内腔
    # 105mm² 变实心金饼）。缝宽同时要大于简化容差的两倍，不然会被削平。
    hole_slit_mm: float = 0.20    # 0 = 不开缝（退回 keyhole，旧行为）
    simplify: float = 1.0         # 轮廓简化容差（像素）
    min_area: float = 3.0         # 小于此面积的轮廓丢弃（平方像素）
    max_side: int = 1600          # 处理时长边上限
    hanger: bool = False          # 是否自动加挂孔（默认不加：孔应由用户图里自带）
    hanger_holes: int = 0         # 自动孔数量（hanger 为真时生效：1=顶部居中，2=左右）
    holes_from_image: str = "auto"  # auto=识别图里被图案包围的圆孔 | off=不识别
    hole_min_mm: float = 1.0      # 识别孔的最小等效直径
    hole_max_mm: float = 8.0      # 识别孔的最大等效直径（更大多半是留白被框住）
    hole_roundness: float = 0.55  # 圆度下限（4πA/P²），坐实"圆孔"
    hole_fit_mm: float = 0.2      # 钻孔直径比图中空腔小多少（防钻孔公差啃铜环）
    hole_dia_mm: float = DEFAULT_HOLE_DIA_MM
    holes: list | None = None     # 用户孔（HoleRaw 列表）；非空则覆盖 hanger_holes
    # 圆角板框 + 顶部挂槽：实拍成功案例（挂件成品的四角都是 R2~3、顶部一条长槽），
    # 尖角既扎手又容易崩边，圆孔穿绳也不如长槽好用。
    corner_radius_mm: float = DEFAULT_CORNER_RADIUS_MM
    hanger_slot: tuple | None = None   # (长, 槽宽, 旋转角)；None=不加槽
    margin_mm: float = DEFAULT_MARGIN_MM
    min_feature_mm: float = 0.12  # 铜最小特征宽度（低于板厂工艺下限会被蚀掉）
    # 异形板框：简化容差必须按 mm 表达，不能绑死在像素上。
    # 旧版硬编码 0.3px，图片分辨率一高，0.5mm 的锯齿就全被当成特征保留下来
    # （实测 47x55mm 的盾形板框出来 971 个点）。社区的默认量级是 0.2~0.35mm。
    # 显式板框：归一化到画稿的 (0~1) 顶点串（左上为原点、Y 向下，与图片坐标一致）。
    # 实拍校正类素材的板形是已知几何（正八边形），不该再靠"板边画金线"骗取形——
    # 那圈金会真的变成沉金，既吃 20% 预算，又与"边框不要沉金"冲突。
    outline_poly: list | None = None
    outline_simplify_mm: float = 0.20
    min_neck_mm: float = MIN_NECK_MM      # 板体最窄处下限，低于此值会断
    mill_dia_mm: float = DEFAULT_MILL_DIA_MM  # 异形板锣刀直径，决定凹角被铣圆的半径
    # 描边：把块面沉金换成线稿沉金（精细图的正解，见 stroke.py）
    stroke_mode: str = "off"      # off | overlay（块面+线稿）| only（只留线稿）
    stroke_source: str = "auto"   # auto|band|canny；auto: only->band, overlay->canny
    stroke_low: int = 0           # 0=自动
    stroke_high: int = 0          # 0=自动
    stroke_width_px: int = 0      # 0=按 min_feature_mm 换算
    # 三色分层：把图分成 金（铜+开窗）/ 白（丝印层）/ 黑（阻焊底，不画）
    colorize: str = "off"         # off | tri | 自定义映射 "dark=gold,mid=silk,light=black"
    bg: str = "auto"              # auto | none：自动抠背景
    auto_crop: bool = True        # 自动裁到画稿内容（去掉大片留白）
    crop_pad: float = 0.02        # 裁剪留白比例（画稿长边的百分比）
    scale_mode: str = "long"      # long=width_mm 指定长边；width=指定宽
    # 沉金面积硬约束：嘉立创免费沉金券要求"受镀面积 <= 整板面积 20%"
    gold_max_ratio: float = 0.20
    auto_downgrade: bool = True   # 超限时自动切描边（只留轮廓），而不是硬报错
    # 背面图案：none（默认，背面空着）/ mirror（把正面镜像到背面）/ 第二张图的路径或 URL
    back: str = "none"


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
        resp = requests.get(source, timeout=timeout, headers={"User-Agent": "gild/0.2"})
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


def outline_pixel_mask(outline_pts_mm: list | None, size: tuple[int, int],
                       art_w_mm: float, art_h_mm: float,
                       mm_per_px: float) -> Image.Image | None:
    """把板框多边形转成像素掩膜（板外 0、板内 255）。

    为什么需要：正面掩膜会被"板内范围"裁过一遍，而背图是另外给的、走不到那条路。
    八角/异形板上，矩形的背图四角就落到板外——成品被锣掉，预览里却是完整的。
    """
    if not outline_pts_mm or mm_per_px <= 0:
        return None
    m = Image.new("L", size, 0)
    pts = [(x / mm_per_px, (art_h_mm - y) / mm_per_px) for x, y in outline_pts_mm]
    ImageDraw.Draw(m).polygon(pts, fill=255)
    return m if m.getbbox() else None


def fit_centered_all(imgs: list, size: tuple[int, int],
                     warnings: list | None = None, tol: float = 0.02) -> list:
    """把一组同尺寸的图按同一个缩放/居中参数放进 size 画布，空白处为 0（不露铜）。

    为什么不直接 resize：背面图和正面共用一套 mm<->px 换算（板只有一块尺寸），
    必须落到同一张画布上；但两张图长宽比稍有不同时，硬拉伸会把人物压扁。
    比例差在 tol 以内视为"成套的一正一背"，结果与直接 resize 等价。

    一组图必须共享缩放参数，否则背面的金色和丝印会互相错位——丝印是压在铜上面的。
    """
    tw, th = size
    bw, bh = imgs[0].size
    if bw <= 0 or bh <= 0:
        return [Image.new(m.mode, size, 0) for m in imgs]
    s = min(tw / bw, th / bh)
    nw, nh = max(1, round(bw * s)), max(1, round(bh * s))
    gap = abs((bw / bh) - (tw / th)) / (tw / th)
    if gap > tol and warnings is not None:
        warnings.append(
            f"背图长宽比 {bw / bh:.2f} 与正面 {tw / th:.2f} 不同，已等比缩放居中"
            f"（占画稿 {nw / tw * 100:.0f}% × {nh / th * 100:.0f}%），不拉伸变形")
    ox, oy = (tw - nw) // 2, (th - nh) // 2
    outs = []
    for m in imgs:
        if m.size != (nw, nh):
            m = m.resize((nw, nh), Image.LANCZOS)
            # 掩膜必须保持二值：LANCZOS 会在边缘产出 1~254 的灰值，而下游一律按
            # "==255 才是铜"判断，灰色等于让细线整条消失（400px 的 4px 环缩到
            # 188px 后只剩 2px，灰边吃掉后直接被判成"背图分色后为空"）。
            if m.mode in ("L", "1"):
                m = m.convert("L").point(lambda v: 255 if v >= 128 else 0)
        if (nw, nh) == (tw, th):
            outs.append(m)
        else:
            c = Image.new(m.mode, size, 0)
            c.paste(m, (ox, oy))
            outs.append(c)
    return outs


def fit_centered(img: Image.Image, size: tuple[int, int],
                 warnings: list | None = None, tol: float = 0.02) -> Image.Image:
    return fit_centered_all([img], size, warnings, tol)[0]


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


def _levels_inside(img: Image.Image, inside: Image.Image,
                   min_share: float = 0.02) -> int:
    """数一数"板内"有几个有效明暗档（透明底素材该不该整块当铜，靠这个判）。

    为什么要限定 inside：透明区在 load_image 时被白合成，板外那片白会多造一个
    假电平峰，纯剪影图会被误判成 3 档，然后被强行分层、金色区整块消失。
    """
    from .layers import distinct_levels

    gray = ImageOps.grayscale(img)
    return distinct_levels(gray, min_share=min_share, inside=inside)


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


def make_outline_mask(mask: Image.Image, width_px: int = 3) -> Image.Image:
    """把实心掩膜压成"只留轮廓"的描边掩膜（沉金面积超限时的降级方案）。

    做法：原图减去腐蚀后的图 = 边缘带。腐蚀用多次 3x3 MinFilter 逼近，
    次数决定线宽；次数越少线越细，面积降得越狠。
    """
    k = max(1, int(round(width_px)))
    if k % 2 == 0:
        k += 1
    eroded = mask
    for _ in range(max(1, k // 2)):
        eroded = eroded.filter(ImageFilter.MinFilter(3))
    if not eroded.getbbox():
        # 腐蚀到全空 = 整个掩膜比刀还窄，没有"边界"可留。
        # 不能直接 subtract：subtract(mask, 空) 会返回原图，
        # 面积反而回到未降级状态（实测 w=13 时面积从 5% 弹回 25%）。
        return Image.new("L", mask.size, 0)
    return ImageChops.subtract(mask, eroded)


def fit_gold_limit(mask: Image.Image, mm_per_px: float, min_feature_mm: float,
                   board_w: float, board_h: float,
                   area_mm2: float | None, sides: int,
                   max_ratio: float, other_ratio: float = 0.0
                   ) -> tuple[Image.Image | None, str, int, dict]:
    """露铜超上限时按阶梯压缩，尽量少毁画面。

    旧版只有一档（块面 -> 描边），降级后的成色完全取决于原图细节量：
    满版插画描完仍是完整线稿（可看），纯色块描完只剩外框（报废）。
    实测盾徽 105%->0.8%、立绘 135%->2.2%，就是这么废掉的。

    阶梯（取第一个达标的，越靠前越保画面）：

      1. 减细节：最小线宽按 1.6 / 2.4 / 3.5 倍放做开运算，砍掉细纹和碎块。
         面积是被细节撑起来的图（网点、刻度、细线背景）能被救回来；
         若砍掉三分之一以上内容才达标，说明面积本来就来自主体，这档没意义。
         **单面也走这一档**（2026-12-27 修）：12-08 起单面成了默认输入，
         旧代码 `if sides > 1` 把单面直接甩到描边——细线描边矢量化后
         每边缩 ~1px（5px 带宽只剩 4px，面积 84%），自检 形状完整 必红。
      2. 改单面（保块面）：双面超限但单面合规时，问题只是"两面各来一遍"。
         牺牲背面图案，换正面完整块面——用户上一轮明确在意背面，所以这一档
         只在双面减细节也救不了时才走，并且必须重提示。
      3. 单面 + 减细节。
      4. 描边（当前面数）：块面压成线稿，宽度从可制造的下限起试，
         取第一个达标的（= 线最粗、面积最接近上限的那版，而不是最细的那版）。
      5. 单面 + 描边：满版图走到这里的常见结局（实测 railgun 50.1% -> 12.3%）。

    other_ratio：另一面（背图）占整板的比例。只有"减细节/描边"这类不动背面的档位
    会把它加上；镜像双面时背面跟着正面一起变，走 sides=2 的乘二即可。

    返回 (新掩膜 or None, 用了哪一档, 降级后的面数, 明细)。None = 全部压不进去。
    """
    info: dict = {"original": round(board_area_ratio(
        sum(1 for v in mask.getdata() if v == 255),
        mm_per_px, board_w, board_h, area_mm2=area_mm2) * sides + other_ratio, 4)}

    def single_ratio(m: Image.Image) -> float:
        px = sum(1 for v in m.getdata() if v == 255)
        return board_area_ratio(px, mm_per_px, board_w, board_h, area_mm2=area_mm2)

    def thin_candidates(m: Image.Image):
        """逐档开运算，返回 (掩膜, 档名, 移除比例) 生成器。"""
        for mult in (1.6, 2.4, 3.5):
            careful = min_feature_mm * mult
            out, removed, _ = enforce_min_feature(m, mm_per_px, careful)
            if out.getbbox():
                yield out, f"thin_x{mult}", removed, careful

    def outline_candidates(m: Image.Image):
        """描边宽度从"可制造下限"起加粗。

        带宽约等于腐蚀半径（w/2 px）。带宽小于最小线宽的话，描出来的线在蚀刻
        阶段就断了，等于白降级——旧版没这个约束，产出的是不可制造的细线。
        带宽越大面积越大，所以从细到粗试，第一个达标的最优。
        """
        min_px = min_feature_mm / mm_per_px if mm_per_px > 0 else 0.0
        start = max(3, int(math.ceil(min_px * 2)) | 1)
        for w in range(start, start + 40, 2):
            edge = make_outline_mask(m, w)
            if edge.getbbox():
                yield edge, f"outline_w{w}"

    # 档 1：减细节（单面、双面都适用；单面不能跳过去直接描边）
    for m, tag, removed, careful in thin_candidates(mask):
        r = single_ratio(m) * sides + other_ratio
        info[tag] = {"min_feature_mm": round(careful, 3),
                     "removed": round(removed, 3), "ratio": round(r, 4)}
        # 砍掉超过三分之一才达标 = 面积来自主体而不是碎纹，
        # 这一档等于把画砍一半换白嫖，不如直接改单面保块面。
        if r <= max_ratio and removed <= 0.35:
            info["chosen"] = tag
            return m, ("减细节（双面保留）" if sides > 1 else "减细节"), sides, info

    # 档 2：改单面，保住块面
    if sides > 1:
        r1 = single_ratio(mask)
        info["single_block"] = round(r1, 4)
        if r1 <= max_ratio:
            info["chosen"] = "single_block"
            return mask, "改单面（保住块面，背面无图案）", 1, info

    # 档 4：单面 + 减细节
    if sides > 1:
        for m, tag, removed, careful in thin_candidates(mask):
            r = single_ratio(m)
            info[f"single_{tag}"] = {"min_feature_mm": round(careful, 3),
                                     "removed": round(removed, 3),
                                     "ratio": round(r, 4)}
            if r <= max_ratio and removed <= 0.5:
                info["chosen"] = f"single_{tag}"
                return m, "改单面 + 减细节", 1, info

    # 档 4：描边（当前面数）
    for edge, tag in outline_candidates(mask):
        r = single_ratio(edge) * sides + other_ratio
        info[tag] = round(r, 4)
        if r <= max_ratio:
            info["chosen"] = tag
            # 单面时不存在"保留双面"，措辞要跟着面数走，否则报告自相矛盾
            return edge, "描边（双面保留）" if sides > 1 else "描边", sides, info

    # 档 5：单面 + 描边
    if sides > 1:
        for edge, tag in outline_candidates(mask):
            r = single_ratio(edge)
            info[f"single_{tag}"] = round(r, 4)
            if r <= max_ratio:
                info["chosen"] = f"single_{tag}"
                return edge, "改单面 + 描边", 1, info

    info["chosen"] = None
    return None, "", sides, info


def suggest_margin(art_w_mm: float, art_h_mm: float, board_area_mm2: float,
                   board_w_mm: float, board_h_mm: float, gold_total_mm2: float,
                   max_ratio: float, cur_margin_mm: float,
                   step: float = 0.5, limit: float = 20.0) -> float | None:
    """反推"边距要加到多少，露铜才回到上限内"。

    为什么需要：加大边距是唯一"不改图案、只摊薄分母"的合规手段。实测同一张
    异形盾徽，边距 3mm 时沉金 21.3%（超限，被迫降级成描边），5mm 时 18.1%
    （保住块面）。降级阶梯压不进去时，给用户一个具体数字比说"超了"有用得多。

    异形板的实际面积小于外接矩形，用当前 board_area/(board_w*board_h) 的比例
    折算，避免把需要的边距算小。
    """
    rect = max(1e-6, board_w_mm * board_h_mm)
    shape_factor = min(1.0, max(0.3, board_area_mm2 / rect)) if board_area_mm2 else 1.0
    m = cur_margin_mm
    while m < cur_margin_mm + limit:
        m += step
        area = (art_w_mm + 2 * m) * (art_h_mm + 2 * m) * shape_factor
        if area > 0 and gold_total_mm2 / area <= max_ratio:
            return round(m, 1)
    return None


def board_area_ratio(gold_px: int, mm_per_px: float,
                     board_w_mm: float, board_h_mm: float,
                     area_mm2: float | None = None) -> float:
    """受镀面积 / 板面积。

    板厂按"板子面积"判 20% 上限。异形板的真实面积明显小于外接矩形
    （盾形实测 2714 -> 约 1700mm²，差 37%），用外接矩形当分母会把比例
    低估三成——看着 14% 合规，实际可能已经 21%，用户拿券时被拒。
    所以异形板必须传 area_mm2=板框多边形面积。
    """
    board_area = max(1e-6, float(area_mm2) if area_mm2 else board_w_mm * board_h_mm)
    return gold_px * (mm_per_px ** 2) / board_area


def _gray_binary(gray: Image.Image, spec: PreprocessSpec, info: dict) -> Image.Image:
    """灰度 -> 二值。阈值可用 fixed 或自适应（otsu/triangle/isodata）。

    旧版只有固定 threshold=128：图整体偏暗或主体只占几个百分点时，
    128 会把整张图判成同一边（全金或全空）。自适应阈值是这一步的解。

    方向（哪一类算图案）也自动判：阈值方法非 fixed 时按"背景在阈值哪边"
    决定，否则黑底白图会被整张判反。
    """
    from .threshold import apply, auto_polarity, histogram, resolve

    hist = histogram(gray)
    name, t, cands = resolve(hist, spec.threshold_method, spec.threshold)
    info["threshold_method"] = name
    info["threshold_value"] = int(t)
    info["threshold_candidates"] = {k: int(v) for k, v in cands.items()}

    polarity = spec.polarity
    if polarity == "auto":
        polarity = "dark" if name == "fixed" else auto_polarity(gray, int(t))
    info["polarity"] = polarity
    return apply(gray, int(t), spec.invert, polarity)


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
            # 透明底图要分两种情况：
            #   * 纯剪影图标（整块主体都是金属）-> alpha 直接当铜；
            #   * 多色立绘（黑底+金线+白字）-> alpha 只说明"板内范围"，
            #     铜仍要按颜色挑。否则整块主体被判成铜，沉金面积直接翻几倍。
            # 用户传了 --colorize 就是"图里有多种颜色"的显式信号，据此区分。
            if (spec.colorize or "off").lower() != "off":
                mode = "hue" if detect_gold_hue(img) >= 0 else "gray"
            else:
                # 用户没显式说要分层，就得自己判断：数一数板内有几个明暗档。
                # 只有 2 档 = 纯剪影（整块主体就是一色），alpha 当铜是对的。
                # 3 档以上 = 图里有花纹/文字/高光，整块当铜会占满板面：
                #   实测盾徽 105%、立绘 135%，都必然破 20% 沉金上限，
                #   然后被降级成描边——而"整块描边"就是只剩外框，图案全丢。
                # 这种情况必须走分层，让金色只取亮档。
                inside = alpha.point(lambda v: 255 if v >= 128 else 0).convert("L")
                lv = _levels_inside(img, inside)
                info["alpha_levels"] = lv
                if lv >= 3:
                    mode = "gray"
                    info["force_colorize"] = "two"
                    info["auto_layers_reason"] = "透明底多档：亮部沉金、暗部留黑"
                else:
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
                mask = _gray_binary(gray, spec, info)
                warnings.append("剪影模式未能分离背景，已退化为灰度分色")
    elif mode == "gray":
        gray = ImageOps.grayscale(img)
        if alpha_usable(alpha):
            # 板外压成黑：透明区被 load_image 用白合成过，不压黑的话
            # 大片"白"会被灰度阈值判成图案/丝印，异形板框也会跟着板外走。
            inside = alpha.point(lambda v: 255 if v > 8 else 0).convert("L")
            gray = Image.composite(gray, Image.new("L", gray.size, 0), inside)
            silhouette = inside
            info["alpha"] = True
        if spec.despeckle:
            gray = gray.filter(ImageFilter.MedianFilter(size=3))
        mask = _gray_binary(gray, spec, info)
    else:
        # 色相分色（先把背景抠掉，避免背景色被当成金属区）
        bg_ratio = 0.0
        fg = None
        if alpha_usable(alpha):
            # 透明底最可靠：alpha 就是"板内范围"，比颜色抠背景准。
            # 板外的像素不该参与分色，否则白底/深底会被判成丝印或铜，
            # 异形板框也会被这些板外像素拉大。
            fg = alpha.point(lambda v: 255 if v > 8 else 0).convert("L")
            silhouette = fg
            info["alpha"] = True
        elif spec.bg == "auto":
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


def dilate_disc(layer: Image.Image, radius: int) -> Image.Image:
    """圆盘（欧氏）膨胀：离最近图案像素 <= radius 的都点亮。

    为什么不用 MaxFilter：方形核反复膨胀等价于切比雪夫距离，斜方向比正方向
    多走 √2 倍，异形轮廓的尖角和弧线会被拉成 45° 斜边——盾形底尖被削平、
    两侧长出台阶，整块板看着像"外接八边形"（实测 65px 外扩时很明显）。

    距离用 3-4 倒角近似（正交 3、对角 4），误差 < 3%，比精确欧氏快一个量级。
    """
    w, h = layer.size
    INF = 1 << 20
    d = [0 if v >= 128 else INF for v in layer.tobytes()]
    for y in range(h):
        base = y * w
        for x in range(w):
            i = base + x
            v = d[i]
            if v == 0:
                continue
            best = v
            if x > 0:
                t = d[i - 1] + 3
                if t < best:
                    best = t
                if y > 0:
                    t = d[i - w - 1] + 4
                    if t < best:
                        best = t
                if y < h - 1:
                    t = d[i + w - 1] + 4
                    if t < best:
                        best = t
            if y > 0:
                t = d[i - w] + 3
                if t < best:
                    best = t
            if y < h - 1:
                t = d[i + w] + 3
                if t < best:
                    best = t
            d[i] = best
    for y in range(h - 1, -1, -1):
        base = y * w
        for x in range(w - 1, -1, -1):
            i = base + x
            v = d[i]
            if v == 0:
                continue
            best = v
            if x < w - 1:
                t = d[i + 1] + 3
                if t < best:
                    best = t
                if y > 0:
                    t = d[i - w + 1] + 4
                    if t < best:
                        best = t
                if y < h - 1:
                    t = d[i + w + 1] + 4
                    if t < best:
                        best = t
            if y > 0:
                t = d[i - w] + 3
                if t < best:
                    best = t
            if y < h - 1:
                t = d[i + w] + 3
                if t < best:
                    best = t
            d[i] = best

    lim = radius * 3
    out = Image.new("L", (w, h), 0)
    out.putdata([255 if v <= lim else 0 for v in d])
    return out


def contour_board_polygon(outer_px: list[tuple[int, int]], geo, mm_per_px: float,
                          hole_dia_mm: float,
                          gold_shapes: list | None = None,
                          src_mask: Image.Image | None = None,
                          simplify_mm: float = 0.20) -> list[tuple[float, float]]:
    """异形板框：把"主体外形 + 全部铜形状 + 孔凸耳"取并集后外扩 margin。

    做法是在"板子坐标系"的光栅画布上画：外扩用粗描边实现（等价形态学膨胀），
    各元素天然并集，再追踪外轮廓。

    为什么不能只跟主体轮廓：
      主体轮廓取的是最大连通域，但露铜掩膜里常有脱离主体的小碎片（发饰、星星、
      装饰线）。只跟主体，这些小碎片所在处板框会切进去，实测出现"铜离板边 0.054mm"。
      所以铜的每个外轮廓也要画进并集。

    为什么孔用圆盘+连接带：
      旧版只支持顶部挂孔带（从板顶咬一个矩形下来），孔一旦放到侧面/底部就落在板外，
      板子直接被切掉一截。圆盘+连接带后，孔在任意方向都能长出一个凸耳。

    纯矢量 union 在无 shapely 的情况下容易自交，光栅法更稳。
    """
    # 外扩量向上取整再多留余量：光栅取整 + 轮廓简化都会让板框向内缩。
    # 走整图膨胀时简化内切更明显（实测 47px 外扩只剩 40px），余量给到 8px。
    pad_px = 8 if src_mask is not None else 1
    pm = max(1, int(math.ceil(geo.margin / mm_per_px)) + pad_px)
    # 画布必须留出 pm 的余量：外扩是在画布上做形态学膨胀，若画布只留 margin
    # 换算出的像素（恰好 < pm），膨胀到边界就被裁断，轮廓沿画布边缘走成直线，
    # 异形板会退化成"外接八边形"（实测盾形底尖被拉平、两侧多出直角台阶）。
    W = max(2, int(round(geo.board_w / mm_per_px)) + 2 * pad_px)
    H = max(2, int(round(geo.board_h / mm_per_px)) + 2 * pad_px)
    ax = int(round(geo.art_x / mm_per_px)) + pad_px
    # 注意：画布顶偏移 = 画稿顶到板顶的距离，不是 art_y。
    # art_y 是"画稿底到板底"，两者差着顶部挂孔带（本图差 4.8mm / 64px）。
    # 早先用 art_y 当 ay，导致整个画稿在光栅上错位 64px，板框底部贴着铜切进去。
    ay = int(round((geo.board_h - geo.art_y - geo.art_h) / mm_per_px)) + pad_px

    layer = Image.new("L", (W, H), 0)
    d = ImageDraw.Draw(layer)
    if src_mask is not None:
        # 整张内容并集后膨胀：三色分层后金与丝印都是碎片，没有单一"主体"，
        # 跟最大连通域走会把板框缩到其中一块（实测板框 26.8x47.4，铜越界 -3.2mm）。
        m = src_mask.convert("L")
        # 按真实内容边界对齐：掩膜带着裁剪留白（crop_pad），
        # 若把留白也当成"内容"，外扩量会被留白吃掉，板框贴不到该到的位置。
        bb = m.getbbox()
        ox = oy = 0
        if bb:
            ox, oy = bb[0], bb[1]
            m = m.crop(bb)
        mw_, mh_ = m.size
        max_w, max_h = max(1, W - ax - ox), max(1, H - ay - oy)
        if mw_ > max_w or mh_ > max_h:
            m = m.crop((0, 0, min(mw_, max_w), min(mh_, max_h)))
        layer.paste(m, (ax + ox, ay + oy))
        layer = dilate_disc(layer, pm)
        d = ImageDraw.Draw(layer)
    else:
        shifted = [(ax + x, ay + y) for x, y in outer_px]
        d.polygon(shifted, fill=255)
        d.line(shifted + [shifted[0]], fill=255, width=2 * pm, joint="curve")

    if gold_shapes and src_mask is None:
        # 每个铜形状的外轮廓也画一条粗线：粗线 = 该轮廓外扩 pm，且把离群碎片纳入板内
        for s in gold_shapes:
            ring = [(ax + x, ay + y) for x, y in s["outer"]]
            if len(ring) < 2:
                continue
            d.line(ring + [ring[0]], fill=255, width=2 * pm, joint="curve")

    if geo.hole_positions:
        # 画稿主体中心（板内 mm，Y 向上）：连接带朝这里长，保证凸耳与板体连通
        cx_mm = geo.art_x + geo.art_w / 2.0
        cy_mm = geo.art_y + geo.art_h / 2.0
        cxp = cx_mm / mm_per_px
        cyp = (geo.board_h - cy_mm) / mm_per_px
        for h in geo.hole_positions:
            r = (h["d"] / 2.0 + 0.8) / mm_per_px          # 圆盘 = 孔壁 + clearance
            hx = h["x"] / mm_per_px
            hy = (geo.board_h - h["y"]) / mm_per_px
            d.ellipse([hx - r, hy - r, hx + r, hy + r], fill=255)
            band = max(2, int(round((h["d"] + 1.6) / mm_per_px)))
            d.line([(hx, hy), (cxp, cyp)], fill=255, width=band)

    from .vectorize import build_shapes
    # 简化容差按 mm 给：板框的折线精度应该跟板子尺寸挂钩，跟图片分辨率无关。
    # 旧版写死 0.3（像素），图片越清晰锯齿保留得越多——971 点的板框就是这么来的。
    # 下限 1.5px 是防止超低分辨率图上"毫米容差"反而不够，把真实转折抹平。
    simp_px = max(1.5, simplify_mm / mm_per_px) if mm_per_px > 0 else 1.5
    shapes = build_shapes(layer, simp_px, 4)
    if not shapes:
        return []
    biggest = max(shapes, key=lambda s: abs(shoelace_area(s["outer"])))
    if os.environ.get("I2P_DEBUG"):
        ox = [p[0] for p in outer_px]
        oy = [p[1] for p in outer_px]
        bx = [p[0] for p in biggest["outer"]]
        by_ = [p[1] for p in biggest["outer"]]
        print(f"[dbg] pm={pm} W={W} H={H} ax={ax} ay={ay} "
              f"outer_bbox=({min(ox)},{min(oy)})-({max(ox)},{max(oy)}) "
              f"layer_bbox=({min(bx)},{min(by_)})-({max(bx)},{max(by_)}) "
              f"clipped_bottom={max(by_) >= H - 2} clipped_top={min(by_) <= 1}")
        Path("D:/ai_work/tmp").mkdir(parents=True, exist_ok=True)
        layer.save("D:/ai_work/tmp/contour_layer.png")
    # 画布左上多留了 pad_px，坐标回板子坐标系时要减掉，否则整个板框平移。
    # 再夹到板界内：外扩量带 8px 补偿余量，不夹的话板框会比板子本身大一圈
    # （实测 0.42mm），下游"铜在板内 / 不超板界"自检直接报错。
    out: list[tuple[float, float]] = []
    for x, y in biggest["outer"]:
        xm = (x - pad_px) * mm_per_px
        ym = geo.board_h - (y - pad_px) * mm_per_px
        out.append((min(max(xm, 0.0), geo.board_w), min(max(ym, 0.0), geo.board_h)))
    return out


def _render_side(mask: Image.Image, geo, outline: str, outline_pts_mm: list | None,
                 *, mirror: bool = False, flip_art: bool | None = None,
                 board_dark=DARK_DEFAULT, gold=GOLD_DEFAULT,
                 silk=WHITE_DEFAULT,
                 silk_mask: Image.Image | None = None) -> Image.Image:
    """渲染单面板效果图。

    mirror=True：这是"从板子背后看"的视角，板框/孔/槽的 x 一律镜像（物理事实）。
    flip_art：画稿本身是否也要左右翻。默认跟随 mirror；给背图时必须是 False——
    用户画背图时画的就是"翻过来看到的样子"，再翻一次就把字翻反了。
    """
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

    if outline_pts_mm:
        poly = [(bx(x), by(y)) for x, y in outline_pts_mm]
        d.polygon(poly, fill=board_dark)
    else:
        d.rectangle([bx(0), by(out_h_mm), bx(out_w_mm), by(0)], fill=board_dark)

    # 画稿：金=掩膜内，其余=板底色。预览是屏幕图（Y 向下），与图像像素坐标同向，不翻转。
    # （Y 翻转只发生在转 PCB 画布坐标时，见 eda.py）
    gold_layer = Image.new("RGB", mask.size, gold)
    dark_layer = Image.new("RGB", mask.size, board_dark)
    art = Image.composite(gold_layer, dark_layer, mask)
    # 丝印压在铜之上（物理顺序就是如此）：三层分色时必须画出来，
    # 否则预览只剩金色，丝印等于没验证。
    if silk_mask is not None:
        art = Image.composite(Image.new("RGB", mask.size, silk), art, silk_mask)
    art = art.resize((max(1, int(round(geo.art_w * scale))),
                      max(1, int(round(geo.art_h * scale)))), Image.LANCZOS)
    px = int(round(bx(geo.art_x)))
    if (mirror if flip_art is None else flip_art):
        # 背面视角：整块画稿左右翻，位置按板宽镜像
        art = art.transpose(Image.FLIP_LEFT_RIGHT)
        px = int(round(bx(out_w_mm - geo.art_x - geo.art_w)))
    img.paste(art, (px, int(round(by(geo.art_y + geo.art_h)))))

    d = ImageDraw.Draw(img)
    if outline_pts_mm:
        poly = [(bx(x), by(y)) for x, y in outline_pts_mm]
        if mirror:
            poly = [(bx(out_w_mm) - x, y) for x, y in poly]
        d.line(poly + [poly[0]], fill=silk, width=2, joint="curve")
    else:
        d.rectangle([bx(0), by(out_h_mm), bx(out_w_mm), by(0)], outline=silk, width=2)

    # 挂孔：浅色圆 = 镂空（孔是通孔，正反视角位置一致，但背面视角要镜像 x）
    for hole in geo.hole_positions:
        r = hole["d"] / 2.0 * scale
        hx = (out_w_mm - hole["x"]) if mirror else hole["x"]
        cx, cy = bx(hx), by(hole["y"])
        d.ellipse([cx - r, cy - r, cx + r, cy + r],
                  fill=(236, 236, 236), outline=(120, 120, 124), width=2)
    # 挂槽：长条胶囊，同样画成镂空
    for s in getattr(geo, "slot_positions", None) or []:
        hw, hh = s["w"] / 2.0 * scale, s["h"] / 2.0 * scale
        sx = (out_w_mm - s["x"]) if mirror else s["x"]
        cx, cy = bx(sx), by(s["y"])
        d.rounded_rectangle([cx - hw, cy - hh, cx + hw, cy + hh],
                            radius=min(hw, hh), fill=(236, 236, 236),
                            outline=(120, 120, 124), width=2)
    return img


def render_preview(mask: Image.Image, geo, outline: str, outline_pts_mm: list | None,
                   board_dark=DARK_DEFAULT, gold=GOLD_DEFAULT, silk=WHITE_DEFAULT,
                   back_mask: Image.Image | None = None,
                   silk_mask: Image.Image | None = None,
                   back_silk_mask: Image.Image | None = None,
                   back_flip: bool = True) -> Image.Image:
    """渲染"下单效果预览"：含板子边距、板框、挂孔。

    back_mask 非空时输出左右并排的 正面 | 背面 双视图——
    双面板只看单面预览，背面图案等于没验证（用户正是这么发现的）。
    """
    front = _render_side(mask, geo, outline, outline_pts_mm,
                         board_dark=board_dark, gold=gold, silk=silk,
                         silk_mask=silk_mask)
    if back_mask is None:
        return front

    # back_flip=False 用于"用户给了背图"：那张图画的就是背面看的样子，再翻一次字就反了
    back = _render_side(back_mask, geo, outline, outline_pts_mm, mirror=True,
                        flip_art=back_flip,
                        board_dark=board_dark, gold=gold, silk=silk,
                        silk_mask=back_silk_mask or silk_mask)
    pad, header = 18, 20
    W = front.width + pad + back.width
    H = max(front.height, back.height) + header
    canvas = Image.new("RGB", (W, H), (58, 58, 62))
    canvas.paste(front, (0, header))
    canvas.paste(back, (front.width + pad, header))
    d = ImageDraw.Draw(canvas)
    try:
        from PIL import ImageFont
        font = ImageFont.load_default()
    except Exception:
        font = None
    d.text((6, 4), "FRONT (top)", fill=(225, 225, 228), font=font)
    d.text((front.width + pad + 6, 4), "BACK (bottom)", fill=(225, 225, 228), font=font)
    return canvas


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def try_all_thresholds(spec: PreprocessSpec, out_dir: str | Path) -> dict:
    """三种自适应阈值各出一版小样，拼成一张对比图。

    用途：图偏暗/主体占比小时，固定阈值会整片判错；先看对比再定
    --threshold-method，比反复猜参数快。

    只做"灰度分色 -> 裁内容 -> 最小线宽"这一段，不跑矢量和 EDA，
    所以几秒出图。占比按整板外接矩形估算（不含挂孔带来的额外板宽）。
    """
    from .threshold import all_thresholds, apply, auto_polarity, histogram

    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)

    img, alpha = load_image(spec.source)
    img = normalize(img, spec.max_side)
    gray = ImageOps.grayscale(img)
    if spec.despeckle:
        gray = gray.filter(ImageFilter.MedianFilter(size=3))
    hist = histogram(gray)
    cands = all_thresholds(hist)

    tiles: list[tuple[str, str, Image.Image | None, float]] = []
    metrics: dict = {"candidates": {k: int(v) for k, v in cands.items()}, "variants": {}}
    for name in ("otsu", "triangle", "isodata"):
        t = cands.get(name)
        if t is None:
            continue
        pol = spec.polarity
        if pol == "auto":
            pol = auto_polarity(gray, int(t))
        m = apply(gray, int(t), spec.invert, pol)
        box = content_box(m, spec.crop_pad) if spec.auto_crop else (0, 0, *m.size)
        m = m.crop(box)
        mm_per_px = spec.width_mm / (max(m.size) if spec.scale_mode == "long" else m.size[0])
        m, thin, _ = enforce_min_feature(m, mm_per_px, spec.min_feature_mm)
        aw, ah = m.size[0] * mm_per_px, m.size[1] * mm_per_px
        geo = compute_board(aw, ah, margin=spec.margin_mm, hole_dia=spec.hole_dia_mm,
                            hole_count=0)
        gold = sum(1 for v in m.getdata() if v == 255)
        ratio = board_area_ratio(gold, mm_per_px, geo.board_w, geo.board_h)
        over = ratio > spec.gold_max_ratio
        label = f"{name}  t={int(t)}  gold {ratio * 100:.1f}%"
        if over:
            label += "  OVER"
        tiles.append((name, label, m, ratio))
        metrics["variants"][name] = {
            "threshold": int(t),
            "gold_ratio": round(ratio, 4),
            "over_limit": bool(over),
            "thin_removed_ratio": round(thin, 4),
        }

    # 原图作为参照，放第一格
    ref = img.convert("L") if img.mode != "L" else img
    ref_box = content_box(apply(gray, 128), spec.crop_pad) if spec.auto_crop else (0, 0, *ref.size)
    tiles.insert(0, ("source", "source (for reference)", ref.crop(ref_box), 0.0))

    tile_w, tile_h, pad, top = 280, 360, 12, 26
    cols = 2
    rows = (len(tiles) + cols - 1) // cols
    W = tile_w * cols + pad * (cols + 1)
    H = tile_h * rows + pad * (rows + 1)
    canvas = Image.new("RGB", (W, H), (44, 44, 48))
    d = ImageDraw.Draw(canvas)
    try:
        from PIL import ImageFont
        font = ImageFont.load_default()
    except Exception:
        font = None

    for idx, (_key, label, m, ratio) in enumerate(tiles):
        cx = pad + (idx % cols) * (tile_w + pad)
        cy = pad + (idx // cols) * (tile_h + pad)
        d.rectangle([cx, cy, cx + tile_w, cy + tile_h], fill=(58, 58, 62))
        if m is not None:
            if idx == 0:
                view = m.convert("RGB")
            else:
                view = Image.composite(Image.new("RGB", m.size, GOLD_DEFAULT),
                                       Image.new("RGB", m.size, DARK_DEFAULT), m)
            k = min(tile_w / view.size[0], (tile_h - top) / view.size[1])
            view = view.resize((max(1, int(view.size[0] * k)),
                                max(1, int(view.size[1] * k))), Image.LANCZOS)
            canvas.paste(view, (cx + (tile_w - view.size[0]) // 2,
                                cy + top + ((tile_h - top) - view.size[1]) // 2))
        d.text((cx + 6, cy + 8), label, fill=(232, 232, 236), font=font)

    path = out / "try_all.png"
    canvas.save(path)
    metrics["image"] = str(path)
    metrics["chosen"] = resolve_choice(metrics)
    (out / "try_all.json").write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    return metrics


def resolve_choice(metrics: dict) -> str:
    """给一个推荐项：优先"不超 20% 且占比最大"（图案最完整又不丢券）。"""
    variants = metrics.get("variants") or {}
    ok = {k: v for k, v in variants.items() if not v.get("over_limit")}
    pool = ok or variants
    if not pool:
        return ""
    return max(pool, key=lambda k: pool[k].get("gold_ratio", 0))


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

    # 透明底多档图会被 make_mask 要求分层（整块当铜必然破 20% 上限、降级后只剩外框），
    # 即使用户没显式给 --colorize。这里把"实际生效的分色方式"提出来，后面统一用它。
    eff_colorize = spec.colorize
    if (eff_colorize or "off").lower() == "off":
        forced = color_info.get("force_colorize")
        if forced:
            eff_colorize = forced
            warnings.append(
                f"透明底图板内有 {color_info.get('alpha_levels', 3)} 个明暗档，"
                "已自动按两色分层（亮部沉金、暗部留黑），避免整块占满板面")

    # 裁到画稿内容：去掉大片留白，否则板子一半是空的、有效分辨率被稀释
    inside_full = silhouette          # 裁切前的"板内范围"，给下面压板外用
    crop_box = (0, 0, full_w, full_h)
    if spec.auto_crop:
        crop_box = content_box(mask, spec.crop_pad)
        mask = mask.crop(crop_box)
        if silhouette is not None:
            silhouette = silhouette.crop(crop_box)
        if crop_box != (0, 0, full_w, full_h):
            warnings.append(
                f"已自动裁到画稿内容（原图 {full_w}x{full_h} -> {mask.size[0]}x{mask.size[1]}）")
    # 描边要跟画稿同坐标系：原图灰度按同一 crop 裁一份
    if spec.stroke_mode != "off" or (eff_colorize or "off").lower() != "off":
        g = ImageOps.grayscale(img)
        if inside_full is not None:
            # 板外压成黑再分层：透明区域在 load_image 时被白合成过，
            # 不压黑的话分层会把板外当成一大片"白色丝印"，
            # 丝印层被拉满、板框也被板外像素撑大。
            g = Image.composite(g, Image.new("L", g.size, 0), inside_full)
        gray_art = g.crop(crop_box)
    else:
        gray_art = None

    # ---- 三色分层：金 / 白丝印 / 黑底 ----
    # 纯二值化只能表达"金 or 底"。图里的浅色高光、白色文字本该走丝印，
    # 二值化后要么整块变金、要么直接消失。分层后各走各的层，这才是插画的正解。
    silk_mask: Image.Image | None = None
    if (eff_colorize or "off").lower() != "off":
        from . import layers as LY

        # 只给 "tri" 时用 auto：让分层自己判断背景在哪一档
        hints = eff_colorize if "=" in eff_colorize else "auto"
        parts, linfo = LY.split(gray_art, hints, inside=silhouette)
        gold_part = parts.get("gold")
        if gold_part is not None and gold_part.getbbox():
            mask = gold_part
            silk_mask = parts.get("silk")
            if silk_mask is not None and not silk_mask.getbbox():
                silk_mask = None
            color_info["layers"] = linfo
            warnings.append(
                f"分层：金 {linfo['areas'].get('gold', 0) * 100:.1f}% / "
                f"丝印 {linfo['areas'].get('silk', 0) * 100:.1f}% / "
                f"底 {linfo['areas'].get('black', 0) * 100:.1f}%"
                f"（亮部沉金、暗部留黑，与实拍成品同款两色；"
                f"要白色丝印请显式 --colorize \"dark=gold,mid=silk,light=black\"）")
            if linfo.get("forced_black"):
                warnings.append(
                    f"占比最大的一档（{linfo['forced_black']}）已强制当背景，避免整板变白")
        else:
            warnings.append("三色分层后金色区域为空，已退回单色分色")

    # 分色只看颜色，不看"板在哪"：透明/抠背景之后仍可能把板外像素判进某一档
    # （典型是白色文字档把板外白底整片吃掉）。统一按板内范围裁一次。
    if silhouette is not None:
        mask = ImageChops.multiply(mask, silhouette)
        if silk_mask is not None:
            silk_mask = ImageChops.multiply(silk_mask, silhouette)

    mw, mh = mask.size
    # 尺寸语义：默认 long=长边为 width_mm；width=宽为 width_mm
    mm_per_px = spec.width_mm / (max(mw, mh) if spec.scale_mode == "long" else mw)
    art_w_mm = round(mw * mm_per_px, 3)
    art_h_mm = round(mh * mm_per_px, 3)

    # 最小特征宽度：低于板厂工艺下限的线蚀刻会断，先做形态学开运算
    mask, thin_ratio, kernel = enforce_min_feature(mask, mm_per_px, spec.min_feature_mm)
    if silk_mask is not None:
        # 丝印线宽同样受板厂下限约束，太细会糊
        silk_mask, silk_thin, _ = enforce_min_feature(
            silk_mask, mm_per_px, spec.min_feature_mm)
        if silk_thin > 0.5:
            silk_mask = None
            warnings.append(f"丝印层 {silk_thin * 100:.0f}% 低于最小线宽，已忽略丝印")
    if thin_ratio > 0.02:
        warnings.append(
            f"{thin_ratio * 100:.1f}% 的图案低于 {spec.min_feature_mm}mm 线宽（板厂工艺下限），"
            f"已过滤（等效核 {kernel}px）；需要更多细节请加大 --width-mm")
    color_info["thin_removed_ratio"] = round(thin_ratio, 4)
    color_info["min_feature_kernel_px"] = kernel
    color_info["mm_per_px"] = round(mm_per_px, 5)

    # ---- 描边：块面 -> 线稿 ----
    # 线宽直接取工艺下限对应的像素数，且不再过 min_feature（开运算会把
    # 刚加粗的细线又删掉，等于白做）。
    # 先留一份"块面快照"：异形板框必须跟块面主体的外形走，不能跟描边后的
    # 碎线走，否则板边会跟着碎线出现无意义的凹陷和缺口。
    block_mask = mask
    if spec.stroke_mode in ("overlay", "only"):
        from .stroke import band, canny, merge

        w_px = spec.stroke_width_px or max(3, int(round(spec.min_feature_mm / mm_per_px)))
        if w_px % 2 == 0:
            w_px += 1
        source = spec.stroke_source
        if source == "auto":
            # only 走 band：canny 会把原图里所有纹理（网点、文字笔画）都当边，
            # 细节密集的图上描边总面积极可能超过原块面，等于反向放大。
            # overlay 走 canny：目的就是补上原块面漏掉的边。
            source = "band" if spec.stroke_mode == "only" else "canny"
        if source == "band":
            st = band(mask, w_px)
        else:
            st = canny(gray_art, spec.stroke_low, spec.stroke_high, w_px)
        before_px = sum(1 for v in mask.getdata() if v == 255)
        if st.getbbox():
            mask = merge(mask, st, spec.stroke_mode)
            after_px = sum(1 for v in mask.getdata() if v == 255)
            color_info["stroke"] = {
                "mode": spec.stroke_mode,
                "source": source,
                "width_px": w_px,
                "width_mm": round(w_px * mm_per_px, 3),
                "stroke_px": sum(1 for v in st.getdata() if v == 255),
            }
            if spec.stroke_mode == "only":
                warnings.append(
                    f"已改为描边沉金（只留线稿，线宽 ≈{w_px * mm_per_px:.2f}mm）："
                    f"面积 {before_px} -> {after_px} 像素")
        else:
            warnings.append("描边结果为空（图太平或阈值过高），已保留原块面掩膜")

    # 描边是在灰度上找边缘，板边界本身也是一条强边：不裁的话，
    # 异形板外形会被描出一圈铜线，板边整圈都吃沉金面积。
    if silhouette is not None:
        mask = ImageChops.multiply(mask, silhouette)

    # 像素计数本身就是净面积：空洞是不亮的像素，不会数进来。
    gold_px = sum(1 for v in mask.getdata() if v == 255)
    if gold_px == 0:
        raise ValueError("最小线宽过滤后没有剩图案：请调小 --min-feature-mm 或加大 --width-mm")

    # 孔洞感知矢量（像素坐标）。抽成函数：20% 降级、背面都要重跑一遍。
    from .vectorize import build_shapes, slit_holes, to_keyhole

    # 缝宽：既要过工艺最小间隙（0.15mm），也要在两倍简化容差之上，否则会被削平
    HOLE_FILL_PX = max(1, int(round(0.20 / mm_per_px ** 2)))  # 0.2mm² 以下当噪点填实
    slit_px = 0
    if spec.hole_slit_mm > 0:
        slit_px = max(3, int(round(spec.hole_slit_mm / mm_per_px)),
                      int(round(2 * spec.simplify)) + 1)
        color_info["hole_slit_mm"] = round(slit_px * mm_per_px, 3)

    def _vectorize(m: Image.Image):
        src = m
        if slit_px:
            src, n_slit, n_fill = slit_holes(m, slit_px, HOLE_FILL_PX)
            if n_slit:
                color_info["hole_slits"] = color_info.get("hole_slits", 0) + n_slit
            if n_fill:
                color_info["hole_filled"] = color_info.get("hole_filled", 0) + n_fill
        sh = build_shapes(src, spec.simplify, spec.min_area)
        left = sum(1 for x in sh if x.get("holes"))
        if left:
            # 开缝没打通（缝太窄或空腔太厚），这批形状仍会以 keyhole 落图：
            # 必须明说，否则就是"孔被填实"的老 bug 再次静默发生。
            color_info["shapes_with_holes"] = color_info.get("shapes_with_holes", 0) + left
            warnings.append(
                f"{left} 个形状仍带孔洞（开缝未打通），落图后可能被填实；"
                "把 --hole-slit-mm 调大或检查最小线宽")
        if not sh:
            return None
        kh = [k for k in (to_keyhole(s) for s in sh) if len(k) >= 4]
        kmm = [[(round(x * mm_per_px, 4), round(y * mm_per_px, 4)) for x, y in k] for k in kh]
        return sh, kmm

    vec = _vectorize(mask)
    if not vec:
        raise ValueError("轮廓矢量化后为空（图太小或 --min-area 过大）")
    shapes, keyholes_mm = vec

    # 丝印层矢量化（独立落 layer 3/4，不参与沉金面积）
    silk_shapes_mm: list = []
    if silk_mask is not None and silk_mask.getbbox():
        svec = _vectorize(silk_mask)
        if svec:
            silk_shapes_mm = svec[1]
        else:
            silk_mask = None

    # ---- 挂孔：图里自带的孔优先，--hole 只做补充，都不给就不加孔 ----
    # 旧版默认凭空加一个顶部圆孔，位置和孔径都是猜的：用户设计里画了环，
    # 那才是他要的孔；没画就该把面积留给图案。
    detected_holes: list[dict] = []
    if spec.holes_from_image != "off":
        # 判断"谁围住了这个洞"要把铜和丝印一起算：丝印也是板上的实体，
        # 一圈白色丝印环照样能围出一个孔。只看铜的话，档位分错的环会整个被
        # 当成空洞，识别直径 = 环外径，钻下去直接把环挖掉。
        hole_block = mask
        if silk_mask is not None:
            hole_block = ImageChops.lighter(mask, silk_mask)
        cands = detect_holes(
            hole_block, mm_per_px,
            min_d_mm=spec.hole_min_mm, max_d_mm=spec.hole_max_mm,
            min_roundness=spec.hole_roundness,
            fit_clearance_mm=spec.hole_fit_mm)
        detected_holes = [c.to_dict() for c in cands]
        if cands:
            brief = "、".join(f"Ø{c.d_mm:.2f}@({c.x_mm:.1f},{c.y_mm:.1f})" for c in cands[:8])
            more = f" 等 {len(cands)} 个" if len(cands) > 8 else ""
            warnings.append(
                f"从图里识别到孔：{brief}{more}"
                "（--hole-min-mm / --hole-roundness 可调判据，--no-image-holes 关闭）")
            small = [c for c in cands if c.d_mm < 2.0]
            if small:
                warnings.append(
                    f"{len(small)} 个识别孔小于 2mm（最小 Ø{min(c.d_mm for c in small):.2f}），"
                    "穿绳偏细；--hole-fit-mm 0 可做满空腔，或用 --hole 直接指定更大孔径")

    manual = [h.resolve(art_w_mm, art_h_mm) for h in spec.holes] if spec.holes else []
    for h in manual:
        inside = (-h.radius < h.x < art_w_mm + h.radius
                  and -h.radius < h.y < art_h_mm + h.radius)
        if inside:
            warnings.append(
                f"孔 ({h.x:.2f},{h.y:.2f}) 落在画稿范围内，会切掉一块图案；"
                "若要避开图案请把坐标移到画稿外（Y 可为负）")
        if h.d < 1.0:
            warnings.append(f"孔 ({h.x:.2f},{h.y:.2f}) 直径 {h.d:.2f}mm 偏小，穿绳建议 >= 2mm")

    # 与手动孔位置重合时以手动为准（用户显式意图优先于自动识别）
    merged: list[Hole] = []
    for c in detected_holes:
        dup = any(abs(c["x_mm"] - m.x) < max(m.d, c["d_mm"]) * 0.6
                  and abs(c["y_mm"] - m.y) < max(m.d, c["d_mm"]) * 0.6
                  for m in manual)
        if not dup:
            merged.append(Hole(x=c["x_mm"], y=c["y_mm"], d=c["d_mm"]))
    merged += manual

    hole_count = spec.hanger_holes if spec.hanger else 0
    # 顶部挂槽：长槽比圆孔好穿绳，且不占画稿宽度（实拍成功案例的做法）
    slots: list[Slot] = []
    if spec.hanger_slot:
        sw, sh, srot = spec.hanger_slot
        slots.append(dt_slot(art_w_mm, art_h_mm,
                             Slot(x=0.0, y=0.0, w=float(sw), h=float(sh),
                                  rot=float(srot)),
                             margin=spec.margin_mm))
        warnings.append(f"顶部挂槽 {sw:.1f}x{sh:.1f}mm（居中，"
                        f"槽壁到板边 {HOLE_EDGE_CLEARANCE_MM:.1f}mm）")
        if float(sh) < 2.0:
            warnings.append(f"挂槽宽 {sh:.1f}mm 偏窄，穿粗绳/珠链会卡；建议 >= 2mm")
    if not merged and hole_count == 0 and not slots:
        warnings.append(
            "图里没识别到孔、也没给 --hole：成品没有通孔，无法悬挂。"
            "需要挂绳请用 --hole 指定坐标、--hanger-slot 26x4 开挂槽，"
            "或 --hanger-holes 1 自动加一个")

    # 板子几何（画稿 + 边距 + 孔/槽兜住）
    geo = compute_board(art_w_mm, art_h_mm, margin=spec.margin_mm,
                        holes=(merged or None), hole_dia=spec.hole_dia_mm,
                        hole_count=hole_count,
                        corner_radius=spec.corner_radius_mm,
                        slots=(slots or None))

    # 异形板框：跟"画稿主体外形"，不是跟金色区域（金色常是细线，会被拆成碎片）。
    # 主体掩膜 = 抠背景后的前景 / alpha / 退化为金色掩膜本身。
    # 必须排在沉金面积判定之前：异形板的分母要用板框实际面积，不能用外接矩形。
    outline_pts_mm: list[tuple[float, float]] = []
    outline_report: dict | None = None
    rect_rounded_pts = False
    if spec.outline != "contour" and spec.corner_radius_mm > 0.05:
        # 矩形板框也要圆角：实拍成品的四角都是 R2~3，尖角扎手且易崩边。
        r = min(float(spec.corner_radius_mm),
                min(geo.board_w, geo.board_h) / 2.0 - 0.05)
        outline_pts_mm = rounded_rect_outline(geo.board_w, geo.board_h, r)
        rect_rounded_pts = bool(outline_pts_mm)
        color_info["corner_radius_mm"] = round(r, 3)
    if spec.outline_poly:
        # 素材自带板形：直接采用，跳过取形与自检以外的推断
        _pts = [(float(x), float(y)) for x, y in spec.outline_poly]
        outline_pts_mm = [(x * art_w_mm + geo.art_x, (1.0 - y) * art_h_mm + geo.art_y)
                          for x, y in _pts]
        # 素材给的通常是"板上的图案边界"（实拍里就是那圈可见的板沿）。板框要再外扩
        # 一个 margin，否则最外圈的铜正好压在板边上——板厂要求铜离边 >=0.2mm，
        # 自检里"铜到板边"这一项会直接判 FAIL。
        if spec.margin_mm > 0:
            outline_pts_mm = offset_ring(outline_pts_mm, spec.margin_mm)
        color_info["outline_source"] = "explicit"
        color_info["outline_mode"] = "explicit"
        spec.outline = "contour"   # 下游（EDA 落图、自检）只认 contour 多边形
        warnings.append(f"板框取自素材自带轮廓（{len(_pts)} 点），不再从图案取形")
    if spec.outline == "contour":
        if not outline_pts_mm:
            # 外形来源优先级：抠背景主体 > 描边前的块面掩膜 > 当前掩膜
            src = silhouette if silhouette is not None else block_mask
            if silk_mask is not None:
                # 丝印也是板上真实存在的图案。板框只跟金色走的话，
                # 白丝印会整片落在板外（实测铜边距 -3.2mm），等于白画。
                src = ImageChops.lighter(src, silk_mask)
            src_shapes = build_shapes(src, spec.simplify, spec.min_area)
            if src_shapes:
                biggest = max(src_shapes, key=lambda s: abs(shoelace_area(s["outer"])))
                outline_pts_mm = contour_board_polygon(
                    biggest["outer"], geo, mm_per_px, spec.hole_dia_mm,
                    gold_shapes=shapes, src_mask=src,
                    simplify_mm=spec.outline_simplify_mm)
            if not outline_pts_mm:
                warnings.append("未能提取画稿主体外形，异形板框退化为矩形")
            color_info["outline_source"] = "silhouette" if silhouette is not None else "gold_mask"


        # 板框画出来了不等于做得出来：自交会被 EDA 拒；细颈会在锣边或拿取时断；
        # 凹口窄于锣刀直径的地方，成品必然被铣成圆角，和设计图上不一样。
        # 这三类问题此前一条都没检，属于"文件能打开但板子不对"的盲区。
        if outline_pts_mm:
            outline_pts_mm = clean_ring(outline_pts_mm)
            if len(outline_pts_mm) < 3:
                raise ValueError("板框去重后不足 3 个顶点，请调大 --outline-simplify-mm 或减小 --margin-mm")
            rep = check_outline(outline_pts_mm,
                                min_neck_mm=spec.min_neck_mm,
                                mill_dia_mm=spec.mill_dia_mm)
            outline_report = rep.to_dict()
            color_info["outline_check"] = outline_report
            if rep.errors:
                raise ValueError("板框不合法：" + "；".join(i.message for i in rep.errors))
            for i in rep.warnings:
                warnings.append(i.message)

    board_area_mm2 = geo.board_w * geo.board_h
    if outline_pts_mm and spec.outline == "contour" and not rect_rounded_pts:
        poly_area = abs(shoelace_area(outline_pts_mm))
        if poly_area > 1.0:
            board_area_mm2 = poly_area
            color_info["board_area_mm2"] = round(poly_area, 3)
            color_info["board_area_rect_mm2"] = round(geo.board_w * geo.board_h, 3)

    # ---- 背面图案（先算面积，降级判据要用） ----
    # 为什么要有：只出顶层铜/阻焊时，板子背面是纯阻焊色，图案只在正面。
    # 顺序原因：板厂按"整板受镀面积"判 20%，两面不是同一张图时，正面×2 的估算会漏判
    # （实测正面 7.1%、背面 23.8%，乘二算成 14.2% 直接放过）。
    back_mask: Image.Image | None = None
    back_keyholes_mm: list = []
    back_silk_mask: Image.Image | None = None
    back_silk_keyholes_mm: list = []
    # 保留原值：back 还可能是一张图的路径，lower() 会把它改掉（Windows 盘符/文件名大小写
    # 敏感的环境里就是坏路径）。关键字判断才用小写。
    back_raw = (spec.back or "none").strip()
    back_mode = back_raw.lower()
    back_is_mirror = back_mode == "mirror"
    back_ratio = 0.0
    if back_mode not in ("none", "mirror"):
        bimg, balpha = load_image(back_raw)
        bimg = normalize(bimg, spec.max_side)
        bm, _, bcinfo, bwarn, bsil = make_mask(bimg, spec, balpha)
        warnings.extend(f"背图：{w}" for w in bwarn)

        # 背图自己的白色丝印必须一起取。两面各给一张图时，拿正面的丝印镜像过去，
        # 等于在背面画了另一张图的线（文字尤其明显）。
        bsilk: Image.Image | None = None
        if (eff_colorize or "off").lower() != "off":
            from . import layers as LY

            gb = ImageOps.grayscale(bimg)
            if bsil is not None:
                gb = Image.composite(gb, Image.new("L", gb.size, 0), bsil)
            bparts, _ = LY.split(
                gb, eff_colorize if "=" in eff_colorize else "auto", inside=bsil)
            bsilk = bparts.get("silk")
            if bsilk is not None and not bsilk.getbbox():
                bsilk = None

        # 金层与丝印共用同一套缩放/居中参数：丝印是压在铜上的，各自算一次就会错位
        grp = [bm] + ([bsilk] if bsilk is not None else [])
        grp = fit_centered_all(grp, mask.size, warnings)
        bm = grp[0]
        bsilk = grp[1] if len(grp) > 1 else None

        bm, _, _ = enforce_min_feature(bm, mm_per_px, spec.min_feature_mm)
        # 异形板：背图必须裁到板框以内，否则矩形的背图四角会做到板外（成品被锣掉）。
        # 矩形板不裁：板框本来就兜住整张画稿，而圆角处切一刀会和正面（没裁过）不一致。
        board_cut = (outline_pixel_mask(outline_pts_mm, bm.size, art_w_mm, art_h_mm,
                                        mm_per_px)
                     if spec.outline == "contour" else None)
        if board_cut is not None:
            bm = ImageChops.multiply(bm, board_cut)
            if bsilk is not None:
                bsilk = ImageChops.multiply(bsilk, board_cut)
            if not bm.getbbox():
                warnings.append("背图整体落在板框外，已忽略背面（异形板请按板形留边）")
        bvec = _vectorize(bm) if bm.getbbox() else None
        if bvec:
            back_mask = bm
            back_keyholes_mm = bvec[1]
            color_info["back_color_mode"] = bcinfo.get("color_mode")
            if bsilk is not None:
                bsilk, bthin, _ = enforce_min_feature(
                    bsilk, mm_per_px, spec.min_feature_mm)
                if bthin > 0.5 or not bsilk.getbbox():
                    warnings.append(
                        f"背图丝印 {bthin * 100:.0f}% 低于最小线宽，已忽略背面丝印")
                else:
                    svec = _vectorize(bsilk)
                    if svec:
                        back_silk_mask = bsilk
                        back_silk_keyholes_mm = svec[1]
        else:
            warnings.append("背图分色后为空，已忽略背面")
    if back_mask is not None:
        back_ratio = board_area_ratio(
            sum(1 for v in back_mask.getdata() if v == 255),
            mm_per_px, geo.board_w, geo.board_h, area_mm2=board_area_mm2)

    # ---- 沉金面积硬约束：嘉立创免费沉金券 = 受镀面积 <= 整板面积 20% ----
    # 双面要按两面合计判：板厂算的是整板受镀面积，正面 17% + 背面 17% 已经超线。
    # 镜像模式下背面就是正面翻版，跟着正面一起变；两张不同图时背面面积是固定项。
    ratio = board_area_ratio(gold_px, mm_per_px, geo.board_w, geo.board_h,
                             area_mm2=board_area_mm2)
    two_sided = back_is_mirror or back_mask is not None
    sides = 2 if back_is_mirror else 1
    other_ratio = 0.0 if back_is_mirror else back_ratio
    judged = ratio * sides + other_ratio
    downgraded = False
    if judged > spec.gold_max_ratio:
        over = (f"沉金面积 {judged * 100:.1f}%"
                f"{'（双面合计）' if two_sided else ''}")
        limit = spec.gold_max_ratio * 100
        if spec.auto_downgrade:
            fit_mask, how, sides_after, finfo = fit_gold_limit(
                mask, mm_per_px, spec.min_feature_mm, geo.board_w, geo.board_h,
                board_area_mm2, sides, spec.gold_max_ratio,
                other_ratio=other_ratio)
            new_vec = _vectorize(fit_mask) if fit_mask is not None else None
            if new_vec:
                mask, (shapes, keyholes_mm) = fit_mask, new_vec
                gold_px = sum(1 for v in mask.getdata() if v == 255)
                ratio = board_area_ratio(gold_px, mm_per_px, geo.board_w, geo.board_h,
                                         area_mm2=board_area_mm2)
                downgraded = True
                if sides_after < sides:
                    # 为了压进 20% 被迫关掉背面。这是重大改动，必须让用户看见：
                    # 需求里明确要过"背面也要有图案"，静默改掉等于骗人。
                    color_info["back_auto_off"] = True
                    spec.back = "none"
                    two_sided = False
                    sides = sides_after
                    other_ratio = 0.0
                    back_is_mirror = False
                # 降级后的合计要按"正面 × 面数 + 另一面固定面积"重算：
                # 两张不同图时 other_ratio 是背图的实际面积，不能拿正面乘二冒充。
                judged_after = ratio * sides + other_ratio
                color_info["gold_downgrade"] = {
                    "stage": how, "from": round(judged, 4),
                    "to": round(judged_after, 4), "tried": finfo}
                warnings.append(
                    f"{over}超过免费券上限 {limit:.0f}%，已自动降级（{how}）"
                    f"到 {judged_after * 100:.1f}%"
                    + ("；背面图案已关闭，要保留双面请加大 --margin-mm 或 --width-mm"
                       if color_info.get("back_auto_off") else ""))
            else:
                # 两档都压不进去时，光说"超了"没用，得给出能动手的具体数字
                tips: list[str] = []
                if two_sided and ratio <= spec.gold_max_ratio:
                    tips.append(f"改单面 --back none 可保住块面（{ratio * 100:.1f}%，"
                                "但背面没有图案）")
                m_need = suggest_margin(art_w_mm, art_h_mm, board_area_mm2,
                                        geo.board_w, geo.board_h,
                                        gold_px * mm_per_px ** 2 * sides
                                        + other_ratio * board_area_mm2,
                                        spec.gold_max_ratio, spec.margin_mm)
                if m_need:
                    tips.append(f"加大边距 --margin-mm {m_need} 摊薄分母"
                                f"（板子会大一圈，{m_need}mm 时约 {limit:.0f}%）")
                tips.append("或 --colorize tri 只让亮档沉金，--stroke-mode only 直接做线稿")
                warnings.append(
                    f"{over}超过 {limit:.0f}%，减细节与描边都压不进上限；"
                    + "；".join(tips))
        else:
            warnings.append(
                f"{over}超过免费券上限 {limit:.0f}%（已关闭自动降级）"
                "——此板拿不到免费沉金券，会被加价")

    # 镜像模式：背面就是正面翻版。必须绑定降级后的 mask——降级会换掉 mask 对象，
    # 提前绑定就会拿着旧掩膜去算面积，和正面对不上。
    if back_is_mirror:
        back_mask = mask
        back_keyholes_mm = keyholes_mm
        back_ratio = ratio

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

    preview = render_preview(mask, geo, spec.outline, outline_pts_mm,
                             back_mask=back_mask, silk_mask=silk_mask,
                             back_silk_mask=back_silk_mask,
                             back_flip=back_is_mirror)

    f_mask = out / "mask.png"
    f_svg = out / "outline.svg"
    f_prev = out / "preview.png"
    f_spec = out / "preprocess.json"
    f_norm = out / "source.png"
    f_keyhole = out / "keyholes.json"
    f_board = out / "board.json"
    f_back_keyhole = out / "back_keyholes.json"
    f_back_mask = out / "back_mask.png"
    f_silk_keyhole = out / "silk_keyholes.json"
    f_silk_mask = out / "silk_mask.png"
    f_back_silk_keyhole = out / "back_silk_keyholes.json"
    f_back_silk_mask = out / "back_silk_mask.png"
    # 同一目录重跑时，上一轮留下的条件产物（背面/丝印）会被 manifest 当成这次的成果，
    # 自检也会去读它。先清掉，让"有文件"严格等于"这次生成了"。
    for stale in (f_back_keyhole, f_back_mask, f_silk_keyhole, f_silk_mask,
                  f_back_silk_keyhole, f_back_silk_mask):
        stale.unlink(missing_ok=True)

    img.save(f_norm)
    mask.save(f_mask)
    f_svg.write_text("\n".join(svg_parts), encoding="utf-8")
    preview.save(f_prev)
    f_keyhole.write_text(
        json.dumps({"shapes": keyholes_mm}, ensure_ascii=False), encoding="utf-8")
    if back_mask is not None:
        f_back_keyhole.write_text(
            json.dumps({"shapes": back_keyholes_mm}, ensure_ascii=False), encoding="utf-8")
        back_mask.save(f_back_mask)
    if silk_mask is not None and silk_shapes_mm:
        f_silk_keyhole.write_text(
            json.dumps({"shapes": silk_shapes_mm}, ensure_ascii=False), encoding="utf-8")
        silk_mask.save(f_silk_mask)
    if back_silk_mask is not None and back_silk_keyholes_mm:
        f_back_silk_keyhole.write_text(
            json.dumps({"shapes": back_silk_keyholes_mm}, ensure_ascii=False),
            encoding="utf-8")
        back_silk_mask.save(f_back_silk_mask)
    f_board.write_text(json.dumps({
        "board": geo.to_dict(),
        "outline": spec.outline,
        "outline_points_mm": [[round(x, 4), round(y, 4)] for x, y in outline_pts_mm],
        "outline_check": outline_report,
        "mm_per_px": round(mm_per_px, 6),
        "art_px": [mw, mh],
        "crop_box": list(crop_box),
        "back": {
            "mode": back_raw,
            "shapes": len(back_keyholes_mm),
            "silk_shapes": len(back_silk_keyholes_mm),
            "gold_ratio": round(back_ratio, 4),
        } if back_mask is not None else {"mode": "none", "shapes": 0, "silk_shapes": 0,
                                         "gold_ratio": 0.0},
        "gold_ratio": round(ratio, 4),
        "gold_downgraded": downgraded,
        "gold_total_ratio": round(ratio + back_ratio, 4),
        "holes_detected": detected_holes,
        "holes_manual": [{"x": round(h.x, 3), "y": round(h.y, 3), "d": round(h.d, 3)}
                         for h in manual],
        "silk": {
            "shapes": len(silk_shapes_mm),
            "file": str(f_silk_keyhole) if silk_shapes_mm else "",
        },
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
        contours=len(keyholes_mm),
        files={
            "source": str(f_norm),
            "mask": str(f_mask),
            "svg": str(f_svg),
            "preview": str(f_prev),
            "keyholes": str(f_keyhole),
            "board": str(f_board),
            "back_keyholes": str(f_back_keyhole),
            "back_mask": str(f_back_mask),
            "silk_keyholes": str(f_silk_keyhole),
            "silk_mask": str(f_silk_mask),
            "back_silk_keyholes": str(f_back_silk_keyhole),
            "back_silk_mask": str(f_back_silk_mask),
        },
        warnings=warnings,
        board=geo.to_dict(),
    )
    result.spec["color_info"] = color_info
    result.spec["shape_count"] = len(shapes)
    result.spec["hole_count"] = sum(len(s["holes"]) for s in shapes)
    result.spec["min_feature_mm"] = spec.min_feature_mm
    result.spec["gold_ratio"] = round(ratio, 4)
    result.spec["gold_ratio_board"] = round(ratio, 4)
    result.spec["gold_ratio_total"] = round(ratio + back_ratio, 4)
    # 铜面积直接给绝对值：percent 会随异形板分母变化，下游拿它反推面积必然错。
    result.spec["gold_area_mm2"] = round(gold_px * mm_per_px ** 2, 3)
    result.spec["back_gold_area_mm2"] = round(back_ratio * board_area_mm2, 3)
    result.spec["gold_max_ratio"] = spec.gold_max_ratio
    result.spec["gold_downgraded"] = downgraded
    result.spec["back_mode"] = back_raw
    result.spec["back_shapes"] = len(back_keyholes_mm)
    result.spec["back_gold_ratio"] = round(back_ratio, 4)
    result.spec["silk_shapes"] = len(silk_shapes_mm)
    result.spec["back_silk_shapes"] = len(back_silk_keyholes_mm)
    # 确定性：同图同参 -> 同 md5；报告里不写时间戳
    result.files["sha256"] = {
        k: sha256(Path(v)) for k, v in result.files.items() if Path(v).is_file()}
    f_spec.write_text(json.dumps(asdict(result), ensure_ascii=False, indent=2), encoding="utf-8")
    result.files["report"] = str(f_spec)
    return result

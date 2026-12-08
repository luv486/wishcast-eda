"""自适应阈值：Otsu / Triangle / ISODATA（迭代均值）。

纯 PIL + 直方图，不依赖 numpy（本机只有 Pillow）。

为什么要有这个模块：
  固定阈值 128 对"亮底暗图"还行，一旦图整体偏暗、或主体面积很小（立绘的
  发丝、装饰线），128 会把整张图判成同一边，要么全金要么全空。社区里
  Nasti Designer 的 8 种阈值 + Try All 就是为了解决这件事。

三种方法的适用面：
  otsu      双峰明显（线稿、剪影）最稳，类间方差最大
  triangle  单峰/长尾（前景只占几%的稀疏线稿）比 otsu 稳，otsu 会向长尾偏移
  isodata   迭代均值，对噪声和渐变较宽容；是 Li 最小交叉熵的工程近似
            （Li 需要解隐式方程，纯 Python 迭代不稳定，这里不做冒名）

阈值方向约定与 preprocess.make_mask 一致：暗部为图案，即 `v <= t -> 255`。
"""

from __future__ import annotations

import math

from PIL import Image


def histogram(gray: Image.Image) -> list[int]:
    """取 256 桶直方图。非 L 模式先转灰度。"""
    if gray.mode != "L":
        gray = gray.convert("L")
    h = gray.histogram()
    if len(h) < 256:
        h = list(h) + [0] * (256 - len(h))
    return h[:256]


def _otsu(hist: list[int]) -> int:
    total = sum(hist)
    if total <= 0:
        return 128
    sum_all = sum(i * c for i, c in enumerate(hist))
    w_bg = 0.0
    sum_bg = 0.0
    best_var = -1.0
    best_t = 128
    for i in range(256):
        w_bg += hist[i]
        if w_bg <= 0:
            continue
        w_fg = total - w_bg
        if w_fg <= 0:
            break
        sum_bg += i * hist[i]
        m_bg = sum_bg / w_bg
        m_fg = (sum_all - sum_bg) / w_fg
        var = w_bg * w_fg * (m_bg - m_fg) ** 2
        if var > best_var:
            best_var = var
            best_t = i
    return int(best_t)


def _triangle(hist: list[int]) -> int:
    """Zack 三角法。双侧各取最远点，选距离更大的一侧——比单侧实现稳。"""
    nz = [i for i, c in enumerate(hist) if c > 0]
    if not nz:
        return 128
    first, last = nz[0], nz[-1]
    if first >= last:
        return int(first)
    peak = max(range(first, last + 1), key=lambda i: hist[i])
    # 峰贴边时往内收一格，避免连线退化
    peak = min(max(peak, first + 1), last - 1) if last - 1 > first + 1 else peak

    def farthest(x_end: int) -> tuple[float, int]:
        x1, y1 = peak, hist[peak]
        x2, y2 = x_end, hist[x_end]
        dx, dy = x2 - x1, y2 - y1
        norm = math.hypot(dx, dy) or 1e-9
        best_d, best_x = -1.0, x_end
        for x in range(min(x1, x2), max(x1, x2) + 1):
            y = hist[x]
            d = abs(dy * x - dx * y + x2 * y1 - y2 * x1) / norm
            if d > best_d:
                best_d, best_x = d, x
        return best_d, best_x

    d_left, x_left = farthest(first)
    d_right, x_right = farthest(last)
    return int(x_left if d_left >= d_right else x_right)


def _isodata(hist: list[int], iters: int = 60) -> int:
    total = sum(hist)
    if total <= 0:
        return 128
    mean = sum(i * c for i, c in enumerate(hist)) / total
    t = min(254, max(1, int(round(mean))))
    for _ in range(iters):
        w_bg = sum(hist[: t + 1])
        if w_bg <= 0 or w_bg >= total:
            break
        w_fg = total - w_bg
        m_bg = sum(i * hist[i] for i in range(t + 1)) / w_bg
        m_fg = sum(i * hist[i] for i in range(t + 1, 256)) / w_fg
        nt = int(round((m_bg + m_fg) / 2.0))
        nt = min(254, max(1, nt))
        if nt == t:
            break
        t = nt
    return int(t)


METHODS = {"otsu": _otsu, "triangle": _triangle, "isodata": _isodata}


def all_thresholds(hist: list[int]) -> dict[str, int]:
    out: dict[str, int] = {}
    for name, fn in METHODS.items():
        try:
            out[name] = int(fn(hist))
        except Exception:
            continue
    return out


def dark_ratio(hist: list[int], t: int) -> float:
    """阈值 t 之下（判为图案）的像素占比。"""
    total = sum(hist) or 1
    return sum(hist[: t + 1]) / total


def resolve(hist: list[int], method: str = "auto", fixed: int = 128
            ) -> tuple[str, int, dict[str, int]]:
    """返回 (实际使用的方法名, 阈值, 三种方法的候选值)。

    auto 的取舍规则：先看 otsu，但 otsu 在"图案只占几个百分点"的长尾图上会
    把背景也算进来（阈值被拉高）。这时图案占比会异常大或异常小，改用 triangle。
    """
    cands = all_thresholds(hist)
    if method in cands:
        return method, cands[method], cands
    if method == "fixed":
        return "fixed", int(fixed), cands
    if not cands:
        return "fixed", int(fixed), cands

    t = cands.get("otsu", int(fixed))
    got = dark_ratio(hist, t)
    if 0.01 <= got <= 0.70:
        return "otsu", t, cands
    if "triangle" in cands:
        return "triangle", cands["triangle"], cands
    return "otsu", t, cands


def border_mean(gray: Image.Image, ring: int = 3) -> float:
    """取图像四周窄边带的平均亮度——通常就是背景。

    为什么要这个：阈值只能把图分成两类，分不出"哪一类是图案"。
    固定阈值 128 隐含假设了"暗部是图案"，一旦换成黑底白图就整个反了。
    """
    if gray.mode != "L":
        gray = gray.convert("L")
    w, h = gray.size
    if w < 2 or h < 2:
        return 128.0
    px = gray.load()
    r = max(1, min(ring, h // 2, w // 2))
    step_x = max(1, w // 64)
    step_y = max(1, h // 64)
    vals: list[int] = []
    for x in range(0, w, step_x):
        for y in list(range(r)) + list(range(h - r, h)):
            vals.append(px[x, y])
    for y in range(0, h, step_y):
        for x in list(range(r)) + list(range(w - r, w)):
            vals.append(px[x, y])
    return sum(vals) / max(1, len(vals))


def auto_polarity(gray: Image.Image, t: int) -> str:
    """背景落在哪一类，图案就是另一类。

    不能直接拿"背景均值 vs 阈值 t"比：纯二值图上 Otsu 的 t 正好落在
    背景值上（黑底 = 16、t = 16），等号会让方向整个翻掉。改成比较
    "背景更接近暗类中心还是亮类中心"。

    返回 "dark"（图案是暗部，用 v <= t）或 "light"（图案是亮部，用 v > t）。
    """
    hist = histogram(gray)
    total = sum(hist) or 1
    w_dark = sum(hist[: t + 1])
    if w_dark == 0:
        return "light"
    if w_dark >= total:
        return "dark"
    w_light = total - w_dark
    sum_dark = sum(i * hist[i] for i in range(t + 1))
    sum_all = sum(i * hist[i] for i in range(256))
    m_dark = sum_dark / w_dark
    m_light = (sum_all - sum_dark) / w_light
    border = border_mean(gray)
    return "light" if abs(border - m_dark) <= abs(border - m_light) else "dark"


def apply(gray: Image.Image, t: int, invert: bool = False,
          polarity: str = "dark") -> Image.Image:
    """按阈值二值化：图案 -> 255。

    polarity="dark" 用 `<=`，与 Otsu/Triangle 的定义一致（阈值 t 属于暗类）。
    纯黑白图上最优 t 会落在 0，用 `<` 会导致整个掩膜为空。
    """
    if polarity == "light":
        bw = gray.point(lambda v: 255 if v > t else 0).convert("L")
    else:
        bw = gray.point(lambda v: 255 if v <= t else 0).convert("L")
    if invert:
        from PIL import ImageOps
        bw = ImageOps.invert(bw)
    return bw

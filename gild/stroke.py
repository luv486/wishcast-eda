"""描边：Canny 边缘 + 形态学等宽环。

为什么 PCB 需要这个：
  社区和嘉立创官方文档给的做法一致——精细图别做块面沉金，走"线稿"：
  只保留轮廓线，金面积骤降、细节反而清楚（"彩色丝印远看惊艳近看肉，
  精细图建议走铜色线稿"）。

两种来源：
  canny  对灰度原图做 Sobel + 双阈值 + 滞后。能抓住原图里真实的边，
         包括浅色区域的分界，适合"图本身细节多"的情况。
  band   对已有二值掩膜做形态学梯度（膨胀 - 腐蚀）。线宽恒定，
         适合"掩膜已经对了，只想把块面变成描边"。

PCB 场景里线宽必须可控且不小于工艺下限，所以两条路最后都过一遍
enforce_min_feature，宁可断细节也不要交出会蚀断的线。

纯 PIL，无 numpy / opencv。
"""

from __future__ import annotations

from PIL import Image, ImageChops, ImageFilter

_KX = [-1, 0, 1, -2, 0, 2, -1, 0, 1]
_KY = [-1, -2, -1, 0, 0, 0, 1, 2, 1]


def _dilate(mask: Image.Image, r: int) -> Image.Image:
    out = mask
    for _ in range(max(0, int(r))):
        out = out.filter(ImageFilter.MaxFilter(3))
    return out


def _erode(mask: Image.Image, r: int) -> Image.Image:
    out = mask
    for _ in range(max(0, int(r))):
        out = out.filter(ImageFilter.MinFilter(3))
    return out


def gradient(gray: Image.Image, radius: float = 0.8) -> Image.Image:
    """Sobel 梯度幅值（L1 近似：|Gx| + |Gy|）。

    为什么不取 sqrt(Gx²+Gy²)：PIL 没有逐像素开方，而双阈值只看相对强弱，
    L1 与 L2 的排序高度一致，够用且快。
    """
    src = gray.filter(ImageFilter.GaussianBlur(radius)) if radius > 0 else gray
    gx = src.filter(ImageFilter.Kernel((3, 3), _KX, scale=1, offset=128))
    gy = src.filter(ImageFilter.Kernel((3, 3), _KY, scale=1, offset=128))
    mid = Image.new("L", src.size, 128)
    return ImageChops.add(ImageChops.difference(gx, mid),
                          ImageChops.difference(gy, mid))


def auto_levels(mag: Image.Image, high_pct: float = 0.95,
                low_ratio: float = 0.45) -> tuple[int, int]:
    """按梯度直方图定双阈值：high 取高分位，low 取 high 的固定比例。"""
    hist = mag.histogram()[:256]
    total = sum(hist) or 1
    acc = 0
    high = 60
    for v in range(255, -1, -1):
        acc += hist[v]
        if acc / total >= (1.0 - high_pct):
            high = max(8, v)
            break
    low = max(4, int(high * low_ratio))
    return low, high


def canny(gray: Image.Image, low: int = 0, high: int = 0, width: int = 0,
          radius: float = 0.8, max_rounds: int = 6) -> Image.Image:
    """Sobel 双阈值 + 滞后连接，返回二值描边（255=线）。

    滞后：弱边只有与强边连通才保留。实现用"膨胀强边 -> 与弱边取交"迭代，
    这是标准的 hysteresis 近似，轮数上限避免细长图无限扩散。
    """
    mag = gradient(gray, radius)
    if high <= 0 or low <= 0:
        a_low, a_high = auto_levels(mag)
        low = low or a_low
        high = high or a_high
    strong = mag.point(lambda v: 255 if v >= high else 0)
    weak = mag.point(lambda v: 255 if v >= low else 0)

    cur = strong
    for _ in range(max(1, max_rounds)):
        grown = cur.filter(ImageFilter.MaxFilter(3))
        nxt = ImageChops.multiply(grown, weak)   # AND
        if nxt.tobytes() == cur.tobytes():
            break
        cur = nxt
    if width and width > 1:
        cur = _dilate(cur, (int(width) - 1) // 2)
    return cur


def band(mask: Image.Image, width: int = 0) -> Image.Image:
    """二值掩膜的等宽轮廓环：膨胀(w) - 腐蚀(w)，线宽约 2w+1 像素且居中。"""
    r = max(1, (int(width) if width else 3) // 2)
    return ImageChops.subtract(_dilate(mask, r), _erode(mask, r))


def merge(base: Image.Image, stroke: Image.Image, mode: str = "overlay") -> Image.Image:
    """把描边并进主掩膜：overlay=块面+线稿，only=只留线稿。"""
    if mode == "only":
        return stroke
    return ImageChops.lighter(base, stroke)

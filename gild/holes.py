"""从图片里识别"孔"：被图案包围的封闭空洞。

为什么不用"自动加一个挂孔"：
用户自己的设计里往往已经画好了挂绳孔（一个金色圆环、一个镂空圈），
我们凭空加一个圆孔，位置和孔径都不对。正确做法是识别图里的孔，
把它变成真实的 NPTH 通孔；图里没画，就不该有孔。

判定口径
--------
1. 掩膜（图案）取反 -> 非图案像素；
2. 从图像四边做 BFS，能走到的非图案像素 = "外部背景"；
3. 走不到的非图案像素 = 被图案包住的空洞（真洞必是封闭的）；
4. 每个空洞按连通域统计面积、等效直径、填充率、圆度；
5. 只认"像圆孔、且大到有工艺意义"的洞。

圆度用离散周长近似：4*pi*A / P^2；P 取"洞像素与图案像素相邻的边数"。
字母 O、装饰细环的洞往往又小又不圆，会被直径与圆度两道门槛挡掉。
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, asdict

from PIL import Image


@dataclass
class HoleCandidate:
    x_mm: float          # 画稿坐标（原点左上，Y 向下）—— 与 --hole 语义一致
    y_mm: float
    d_mm: float          # 实际钻孔直径 = 空腔直径 - 间隙（保证孔不啃铜环内壁）
    cavity_mm: float     # 图中空腔的等效直径（识别原值，便于追溯）
    area_px: int
    fill_ratio: float    # 面积 / 外接矩形面积，圆形≈0.785，方孔≈1.0
    roundness: float     # 4*pi*A/P^2，圆≈1.0
    bbox_px: tuple[int, int, int, int]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["bbox_px"] = list(d["bbox_px"])
        return d


def _is_art(v: int) -> bool:
    return v >= 128


def _scan_outside(w: int, h: int, art: bytes) -> bytearray:
    """从四边 BFS，标记所有"能从图像外部走到"的背景像素。"""
    n = w * h
    outside = bytearray(n)
    dq: deque[int] = deque()

    def push(i: int) -> None:
        if not art[i] and not outside[i]:
            outside[i] = 1
            dq.append(i)

    for x in range(w):
        push(x)
        push((h - 1) * w + x)
    for y in range(h):
        push(y * w)
        push(y * w + w - 1)

    while dq:
        i = dq.popleft()
        x = i % w
        if x > 0:
            push(i - 1)
        if x < w - 1:
            push(i + 1)
        if i >= w:
            push(i - w)
        if i < n - w:
            push(i + w)
    return outside


def _components(w: int, h: int, art: bytes, outside: bytearray,
                min_px: int) -> list[list[int]]:
    """收集封闭空洞的连通域（每项是该洞的像素索引列表）。"""
    n = w * h
    seen = bytearray(n)
    comps: list[list[int]] = []
    for start in range(n):
        if art[start] or outside[start] or seen[start]:
            continue
        seen[start] = 1
        dq = deque([start])
        pix: list[int] = []
        while dq:
            i = dq.popleft()
            pix.append(i)
            x = i % w
            if x > 0 and not seen[i - 1] and not art[i - 1]:
                seen[i - 1] = 1
                dq.append(i - 1)
            if x < w - 1 and not seen[i + 1] and not art[i + 1]:
                seen[i + 1] = 1
                dq.append(i + 1)
            if i >= w and not seen[i - w] and not art[i - w]:
                seen[i - w] = 1
                dq.append(i - w)
            if i < n - w and not seen[i + w] and not art[i + w]:
                seen[i + w] = 1
                dq.append(i + w)
        if len(pix) >= min_px:
            comps.append(pix)
    return comps


def detect_holes(mask: Image.Image, mm_per_px: float, *,
                 min_d_mm: float = 1.0,
                 max_d_mm: float = 8.0,
                 min_roundness: float = 0.55,
                 max_fill_ratio: float = 0.92,
                 fit_clearance_mm: float = 0.2) -> list[HoleCandidate]:
    """识别图中被图案包围的圆孔。

    min_d_mm / max_d_mm：空腔直径合理区间。太小是字笔画围出的洞，太大是把
                        整块底板误当洞（比如画面留白被边框围住）。
    min_roundness：圆度下限。装饰细环、异形镂空会被筛掉。
    max_fill_ratio：方孔填充率≈1.0，圆≈0.785；超过 0.92 视为方形镂空（多为
                   画面留白被框住），不当挂孔。
    fit_clearance_mm：钻孔直径比空腔小多少。孔做满到空腔直径时，钻孔公差
                     (±0.05) 会啃到包住它的铜环内壁，NPTH 孔壁还可能挂铜毛刺；
                    留一圈间隙（空隙仍是阻焊盖住的基材）才安全。
    """
    w, h = mask.size
    art = bytes(1 if _is_art(v) else 0 for v in mask.convert("L").tobytes())
    outside = _scan_outside(w, h, art)

    min_px = max(8, int(math.pi * (min_d_mm / mm_per_px / 2.0) ** 2 * 0.5))
    comps = _components(w, h, art, outside, min_px)

    out: list[HoleCandidate] = []
    for pix in comps:
        xs = [i % w for i in pix]
        ys = [i // w for i in pix]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        bw, bh = x1 - x0 + 1, y1 - y0 + 1
        area = len(pix)
        fill = area / float(bw * bh)
        # 周长：洞像素与图案像素相邻的边数
        peri = 0
        for i in pix:
            x = i % w
            if x == 0 or art[i - 1]:
                peri += 1
            if x == w - 1 or art[i + 1]:
                peri += 1
            if i < w or art[i - w]:
                peri += 1
            if i >= w * (h - 1) or art[i + w]:
                peri += 1
        roundness = (4.0 * math.pi * area / (peri * peri)) if peri else 0.0
        cavity_mm = 2.0 * math.sqrt(area / math.pi) * mm_per_px

        if not (min_d_mm <= cavity_mm <= max_d_mm):
            continue
        if roundness < min_roundness or fill > max_fill_ratio:
            continue
        d_mm = max(0.8, cavity_mm - fit_clearance_mm)
        out.append(HoleCandidate(
            x_mm=round((x0 + x1 + 1) / 2.0 * mm_per_px, 3),
            y_mm=round((y0 + y1 + 1) / 2.0 * mm_per_px, 3),
            d_mm=round(d_mm, 3),
            cavity_mm=round(cavity_mm, 3),
            area_px=area,
            fill_ratio=round(fill, 3),
            roundness=round(roundness, 3),
            bbox_px=(x0, y0, x1, y1),
        ))

    # 大孔优先，便于用户一眼看到主挂孔
    out.sort(key=lambda c: -c.d_mm)
    return out


def draw_candidates(mask: Image.Image, holes: list[HoleCandidate],
                    mm_per_px: float) -> Image.Image:
    """在掩膜副本上把每个候选孔圈出来（红圈），用于人工核对。"""
    from PIL import ImageDraw
    im = mask.convert("RGB")
    d = ImageDraw.Draw(im)
    for c in holes:
        r = c.d_mm / 2.0 / mm_per_px
        cx, cy = c.x_mm / mm_per_px, c.y_mm / mm_per_px
        d.ellipse([cx - r - 3, cy - r - 3, cx + r + 3, cy + r + 3],
                  outline=(255, 60, 60), width=2)
    return im

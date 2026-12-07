"""板子几何：画稿边距、板框尺寸、挂孔位置。

唯一真相（single source of truth）：preview 渲染、EDA 落图、Gerber 自检全部读这里，
避免"预览一套、落图另一套"。

坐标约定
--------
板内坐标（board-local，单位 mm）：原点在板子**左下角**，X 向右、Y 向上。
画稿（artwork）放在 [art_x, art_x+art_w] × [art_y, art_y+art_h]。
图像像素坐标 Y 向下，换算到板内时要翻 Y —— 由调用方负责。

为什么必须有边距
----------------
实测旧版：画稿直接铺满板框，铜层 bbox 与板框 bbox 在左/下边相等 → 铜到板边 0.000mm。
板厂铣边会切到铜，产生毛刺/露铜/被判"铜到板边过近"退回。所以画稿四周必须让出边距；
挂孔也不能压在画稿上（旧版两个挂孔圆心正好落在图案最右缘）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict

# 工艺默认值（可被 CLI 覆盖）
DEFAULT_MARGIN_MM = 2.0        # 画稿到板边的最小距离（铜到板边）
DEFAULT_HOLE_DIA_MM = 2.0      # 挂孔直径（穿绳常见 2mm）
HOLE_EDGE_CLEARANCE_MM = 0.8   # 挂孔孔壁到板边 / 到画稿的最小距离


@dataclass
class BoardGeometry:
    art_w: float
    art_h: float
    margin: float
    top_band: float
    hole_dia: float
    hole_count: int
    board_w: float
    board_h: float
    art_x: float
    art_y: float
    hole_positions: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    # 图像像素 -> 板内坐标（px 已按 mm_per_px 换算成 mm 时使用）
    def art_to_board(self, ax: float, ay: float, art_h: float) -> tuple[float, float]:
        """画稿局部 mm（Y 向下）-> 板内 mm（Y 向上）。"""
        return self.art_x + ax, self.art_y + (art_h - ay)


def compute_board(art_w: float, art_h: float, *,
                  margin: float = DEFAULT_MARGIN_MM,
                  hole_dia: float = DEFAULT_HOLE_DIA_MM,
                  hole_count: int = 1) -> BoardGeometry:
    """按画稿尺寸算板框与挂孔。

    顶部额外留一条"挂孔带"：band = margin + hole_dia + 2*clearance，
    孔心放带中央，于是孔壁到板边、孔壁到画稿都 >= margin/2 + clearance。
    hole_count=0 时不加带（无边距扩展）。
    """
    margin = max(0.2, float(margin))
    hole_count = max(0, int(hole_count))
    hole_dia = max(0.5, float(hole_dia))

    if hole_count:
        top_band = margin + hole_dia + 2 * HOLE_EDGE_CLEARANCE_MM
    else:
        top_band = margin

    board_w = art_w + 2 * margin
    board_h = art_h + margin + top_band
    geo = BoardGeometry(
        art_w=round(art_w, 3),
        art_h=round(art_h, 3),
        margin=round(margin, 3),
        top_band=round(top_band, 3),
        hole_dia=round(hole_dia, 3),
        hole_count=hole_count,
        board_w=round(board_w, 3),
        board_h=round(board_h, 3),
        art_x=round(margin, 3),
        art_y=round(margin, 3),
        hole_positions=[],
    )
    if hole_count:
        cy = round(board_h - top_band / 2.0, 3)
        if hole_count == 1:
            xs = [board_w / 2.0]
        else:
            # 多个孔均分在画稿宽度上，避开左右边距
            xs = [margin + art_w * (i + 1) / (hole_count + 1) for i in range(hole_count)]
        geo.hole_positions = [
            {"x": round(x, 3), "y": cy, "d": geo.hole_dia} for x in xs
        ]
    return geo


def offset_ring(ring: list[tuple[float, float]], dist: float) -> list[tuple[float, float]]:
    """把闭合多边形沿外法线外扩 dist（miter 简化版）。

    仅用于异形板框给画稿留边距；凹角处可能自交，调用方应做兜底校验。
    """
    n = len(ring)
    if n < 3 or dist <= 0:
        return list(ring)
    # 判断绕向：正面积=CCW
    area = sum(ring[i][0] * ring[(i + 1) % n][1] - ring[(i + 1) % n][0] * ring[i][1]
               for i in range(n)) / 2.0
    sign = 1.0 if area > 0 else -1.0
    out: list[tuple[float, float]] = []
    for i in range(n):
        px, py = ring[i - 1]
        cx, cy = ring[i]
        nx, ny = ring[(i + 1) % n]
        # 相邻两边方向
        e1 = (cx - px, cy - py)
        e2 = (nx - cx, ny - cy)
        l1 = math.hypot(*e1) or 1e-9
        l2 = math.hypot(*e2) or 1e-9
        # 外法线（CCW 时右侧为外：旋转 -90°）-> (dy, -dx)
        n1 = (e1[1] / l1, -e1[0] / l1)
        n2 = (e2[1] / l2, -e2[0] / l2)
        mx, my = n1[0] + n2[0], n1[1] + n2[1]
        ml = math.hypot(mx, my)
        if ml < 1e-6:
            mx, my, ml = n1[0], n1[1], 1.0
        cos_half = max(0.25, (n1[0] * mx + n1[1] * my) / ml)  # 限制 miter 长度
        scale = sign * dist / cos_half
        out.append((round(cx + mx / ml * scale, 4), round(cy + my / ml * scale, 4)))
    return out

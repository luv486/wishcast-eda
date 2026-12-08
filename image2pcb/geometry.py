"""板子几何：画稿边距、板框尺寸、挂孔位置。

唯一真相（single source of truth）：preview 渲染、EDA 落图、Gerber 自检全部读这里，
避免"预览一套、落图另一套"。

坐标约定
--------
板内坐标（board-local，单位 mm）：原点在板子**左下角**，X 向右、Y 向上。
画稿（artwork）放在 [art_x, art_x+art_w] × [art_y, art_y+art_h]。
图像像素坐标 Y 向下，换算到板内时要翻 Y —— 由调用方负责。

孔坐标（用户输入）用的是**画稿坐标**：原点在画稿左上角，X 向右、Y 向下，
跟用户看图片的直觉一致（"在帽子尖上 3mm 处打个孔"）。程序负责换算。

为什么必须有边距
----------------
实测旧版：画稿直接铺满板框，铜层 bbox 与板框 bbox 在左/下边相等 → 铜到板边 0.000mm。
板厂铣边会切到铜，产生毛刺/露铜/被判"铜到板边过近"退回。所以画稿四周必须让出边距。

为什么孔改成用户自己指定
------------------------
旧版只能 --hanger-holes 1|2，孔位置由程序均分在顶部。实际上孔位是设计决定：
有人要单孔居中穿绳，有人要双孔避开角色头部，有人要在角上打定位孔。
所以孔改由用户给坐标（可多组），板框反过来**自适应扩张**去兜住这些孔，
而不是把孔硬塞进一个预设的顶部带。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict

# 工艺默认值（可被 CLI 覆盖）
DEFAULT_MARGIN_MM = 2.0        # 画稿到板边的最小距离（铜到板边）
DEFAULT_HOLE_DIA_MM = 2.0      # 挂孔直径（穿绳常见 2mm）
HOLE_EDGE_CLEARANCE_MM = 0.8   # 挂孔孔壁到板边 / 到画稿的最小距离
# 圆角板框：实拍成功案例（命运石之门挂件）四角都是 R2~3，尖角既扎手、
# 出货也容易崩边；板厂刀路本身也有最小内角半径。
DEFAULT_CORNER_RADIUS_MM = 2.5
# 顶部挂槽（腰带孔）：长椭圆槽比圆孔好穿绳、好串珠链，且不占画稿宽度。
# 尺寸参考实拍案例：26 x 4mm。
DEFAULT_SLOT_MM = (26.0, 4.0)


@dataclass
class Slot:
    """一个长椭圆挂槽，坐标同样是**画稿坐标系**（mm，原点左上，Y 向下）。

    w = 沿板 X 的长边（长度），h = 短边（槽宽/孔径），rot=0 横放、90 竖放。
    物理上它是"两个圆孔 + 中间铣通"，板厂按槽孔（slot）加工，不受钻头直径限制。
    """
    x: float
    y: float
    w: float = DEFAULT_SLOT_MM[0]
    h: float = DEFAULT_SLOT_MM[1]
    rot: float = 0.0

    @property
    def half_x(self) -> float:
        return (self.w / 2.0) if not self.rot % 180 else (self.h / 2.0)

    @property
    def half_y(self) -> float:
        return (self.h / 2.0) if not self.rot % 180 else (self.w / 2.0)



@dataclass
class Hole:
    """一个挂孔，坐标是**画稿坐标系**（mm，原点左上，Y 向下）。"""
    x: float
    y: float
    d: float = DEFAULT_HOLE_DIA_MM

    @property
    def radius(self) -> float:
        return self.d / 2.0


def parse_hole(text: str, default_d: float = DEFAULT_HOLE_DIA_MM) -> "HoleRaw":
    """解析 --hole 参数，返回待解析的 HoleRaw（尺寸未知，需 resolve）。

    支持三种写法（都可用）：
      "12.5,3"        画稿 mm 坐标，直径取默认
      "12.5,3,2.4"    画稿 mm 坐标 + 直径
      "50%,5%,2.4"    百分比（相对画稿宽/高，左上为原点），方便不量尺寸
    坐标允许负数 —— 负 y 表示在画稿上方（穿绳孔常放这里）。
    """
    raw = text.strip().replace("，", ",")
    if not raw:
        raise ValueError("--hole 不能为空")
    parts = [p for p in raw.split(",") if p.strip()]
    if len(parts) < 2:
        raise ValueError(f"--hole 格式应为 x,y[,d]，收到：{text}")
    pct = parts[0].strip().endswith("%") and parts[1].strip().endswith("%")
    vals = []
    for p in parts[:3]:
        s = p.strip()
        v = float(s.rstrip("%"))
        vals.append(("pct", v) if s.endswith("%") else ("abs", v))
    return HoleRaw(x=vals[0], y=vals[1],
                   d=vals[2][1] if len(vals) > 2 else default_d,
                   is_pct=pct)


@dataclass
class HoleRaw:
    x: tuple
    y: tuple
    d: float
    is_pct: bool

    def resolve(self, art_w: float, art_h: float) -> Hole:
        x = self.x[1] / 100.0 * art_w if self.x[0] == "pct" else self.x[1]
        y = self.y[1] / 100.0 * art_h if self.y[0] == "pct" else self.y[1]
        return Hole(x=round(x, 3), y=round(y, 3), d=round(self.d, 3))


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
    corner_radius: float = 0.0
    slot_positions: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    # 图像像素 -> 板内坐标（px 已按 mm_per_px 换算成 mm 时使用）
    def art_to_board(self, ax: float, ay: float, art_h: float) -> tuple[float, float]:
        """画稿局部 mm（Y 向下）-> 板内 mm（Y 向上）。"""
        return self.art_x + ax, self.art_y + (art_h - ay)


def default_holes(art_w: float, margin: float, hole_dia: float,
                  clearance: float, count: int) -> list[Hole]:
    """旧行为：孔均分在画稿宽度上，孔心落在顶部挂孔带中央。"""
    cy = -(margin + hole_dia + 2 * clearance) / 2.0
    if count <= 0:
        return []
    if count == 1:
        xs = [art_w / 2.0]
    else:
        xs = [margin + (art_w - 2 * margin) * (i + 1) / (count + 1) for i in range(count)]
    return [Hole(round(x, 3), round(cy, 3), hole_dia) for x in xs]


def parse_slot(text: str) -> Slot:
    """解析 --hanger-slot，返回位置待定的 Slot。

    写法："26x4"（横放，长 26 槽宽 4）、"26x4:v"（竖放）。
    位置由 compute_board 自动放在画稿顶部居中（画稿坐标系 y 为负）。
    """
    raw = text.strip().lower().replace("×", "x").replace("*", "x")
    if not raw:
        raise ValueError("--hanger-slot 不能为空")
    vert = raw.endswith(":v") or raw.endswith("v")
    if vert:
        raw = raw[:-2] if raw.endswith(":v") else raw[:-1]
    parts = [p for p in raw.split("x") if p.strip()]
    if len(parts) != 2:
        raise ValueError(f"--hanger-slot 格式应为 长x宽（如 26x4），收到：{text}")
    w, h = float(parts[0]), float(parts[1])
    if w < 1.0 or h < 0.8:
        raise ValueError(f"--hanger-slot 尺寸过小：{w}x{h}mm（槽宽建议 >= 2mm，长度 >= 8mm）")
    if w < h:
        w, h = h, w          # 长边永远给 w，方向由 :v 决定
    return Slot(x=0.0, y=0.0, w=round(w, 3), h=round(h, 3), rot=90.0 if vert else 0.0)


def dt_slot(art_w: float, art_h: float, slot: Slot,
            margin: float = DEFAULT_MARGIN_MM,
            clearance: float = HOLE_EDGE_CLEARANCE_MM) -> Slot:
    """把槽放到画稿顶部居中：槽底到画稿顶留 clearance，水平居中。"""
    cy = -(clearance + slot.h / 2.0)
    return Slot(x=round(art_w / 2.0, 3), y=round(cy, 3),
                w=slot.w, h=slot.h, rot=slot.rot)


def rounded_rect_outline(w: float, h: float, r: float, seg: int = 8) -> list[tuple[float, float]]:
    """圆角矩形板框（板内坐标 mm，逆时针，原点左下）。

    为什么自己算而不用四个直角点：实拍成品四角都是圆的，尖角在拿取/运输中
    最容易崩，板厂铣刀也有最小内角半径。r=0 时退回直角矩形。
    """
    w, h = max(0.5, float(w)), max(0.5, float(h))
    r = min(max(0.0, float(r)), min(w, h) / 2.0 - 0.05)
    if r <= 0.05:
        return [(0.0, 0.0), (w, 0.0), (w, h), (0.0, h)]
    pts: list[tuple[float, float]] = []
    # 依次：右下 -> 右上 -> 左上 -> 左下，每段四分之一圆弧
    for cx, cy, a0 in ((w - r, r, -90.0), (w - r, h - r, 0.0),
                       (r, h - r, 90.0), (r, r, 180.0)):
        for i in range(seg + 1):
            a = math.radians(a0 + 90.0 * i / seg)
            x = cx + r * math.cos(a)
            y = cy + r * math.sin(a)
            pts.append((round(min(max(x, 0.0), w), 4), round(min(max(y, 0.0), h), 4)))
    # 去重相邻点（圆弧端点会重复落在象限边界）
    out: list[tuple[float, float]] = []
    for p in pts:
        if not out or abs(p[0] - out[-1][0]) > 1e-4 or abs(p[1] - out[-1][1]) > 1e-4:
            out.append(p)
    return out


def compute_board(art_w: float, art_h: float, *,
                  margin: float = DEFAULT_MARGIN_MM,
                  holes: list[Hole] | None = None,
                  hole_dia: float = DEFAULT_HOLE_DIA_MM,
                  hole_count: int = 1,
                  clearance: float = HOLE_EDGE_CLEARANCE_MM,
                  corner_radius: float = 0.0,
                  slots: list[Slot] | None = None) -> BoardGeometry:
    """按画稿尺寸 + 孔位置算板框。

    holes 给定时用用户孔（任意位置，板框自适应扩张兜住）；
    holes 为 None 时退回旧行为（hole_count 个孔，均分在顶部挂孔带）。

    板框边界在**画稿坐标系**下推导（Y 向下，画稿左上角为原点）：
        left <= -margin, right >= art_w + margin, top <= -top_band, bottom >= art_h + margin
    再对每个孔把四边外扩到"孔壁 + clearance"之外，最后换回板内坐标（Y 向上）。
    """
    margin = max(0.2, float(margin))
    clearance = max(0.2, float(clearance))
    hole_dia = max(0.5, float(hole_dia))

    auto = holes is None
    if auto:
        holes = default_holes(art_w, margin, hole_dia, clearance, int(hole_count))
        top_band = margin + hole_dia + 2 * clearance if hole_count else margin
    else:
        top_band = margin

    # 画稿坐标系下的板边界
    left, right = -margin, art_w + margin
    top, bottom = -top_band, art_h + margin
    for h in holes:
        r = h.radius + clearance
        left = min(left, h.x - r)
        right = max(right, h.x + r)
        top = min(top, h.y - r)
        bottom = max(bottom, h.y + r)
    # 挂槽同样要兜住：槽壁 + clearance 之外才是板边
    for s in slots or []:
        left = min(left, s.x - s.half_x - clearance)
        right = max(right, s.x + s.half_x + clearance)
        top = min(top, s.y - s.half_y - clearance)
        bottom = max(bottom, s.y + s.half_y + clearance)

    board_w = round(right - left, 3)
    board_h = round(bottom - top, 3)
    # art_x/art_y 是画稿**左下角**在板内的坐标（Y 向上）。
    # 注意 art_y 不等于 -top：-top 是画稿顶到板顶的距离，画稿底到板底还有 margin。
    art_x = -left
    art_y = board_h - (art_h - top)
    geo = BoardGeometry(
        art_w=round(art_w, 3),
        art_h=round(art_h, 3),
        margin=round(margin, 3),
        top_band=round(-top, 3),
        hole_dia=round(hole_dia, 3),
        hole_count=len(holes),
        board_w=board_w,
        board_h=board_h,
        art_x=round(art_x, 3),
        art_y=round(art_y, 3),
        hole_positions=[],
        corner_radius=round(corner_radius, 3),
        slot_positions=[],
    )
    for h in holes:
        x = h.x - left                       # 板内 x（Y 向上不影响 x）
        y = board_h - (h.y - top)            # 画稿 Y 向下 -> 板内 Y 向上
        geo.hole_positions.append(
            {"x": round(x, 3), "y": round(y, 3), "d": round(h.d, 3)})
    for s in slots or []:
        x = s.x - left
        y = board_h - (s.y - top)
        geo.slot_positions.append(
            {"x": round(x, 3), "y": round(y, 3), "w": round(s.w, 3),
             "h": round(s.h, 3), "rot": s.rot})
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

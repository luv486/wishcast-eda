"""异形板框的可制造性自检。

对齐社区成熟做法（EzPCBArtTool/pcbart/validation.py 的分级与细颈算法）与
嘉立创已公布的工艺能力，补齐我们此前没有的一环：板框画出来了，但它做不做得出来。

分级语义（借用社区的区分，这一点比判据本身更重要）：

  error —— 文件能打开，但板子是错的或做不出来（自交、退化、尺寸不足）
  warn  —— 板子能做，但成品会脆、或实际形状与设计不符（细颈、凹角被铣圆）

为什么不直接抛异常：调用方需要拿到完整的问题清单，再决定是纠正、加边距重跑，
还是只提示。异形板的绝大多数问题属于"能做但不理想"，一刀切成失败会让用户没法下单。

工艺常数出处：
  - 最小板 3 x 3 mm、最小锣边/槽 0.2 mm：嘉立创工艺能力页
  - 细颈 0.5 mm：不是工艺极限，而是"拿在手上会断"的实用下限
  - 铣刀直径 2.0 mm：异形板普遍用 Ø2 锣刀，板框的凹角必然被铣成 R1
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from PIL import Image, ImageDraw

# ---- 工艺常数（mm） ----
MIN_BOARD_SIDE_MM = 3.0
"""FR4 能加工的最小单边尺寸，3 x 3 mm。"""

MIN_ROUTED_EDGE_MM = 0.2
"""最小可锣边宽。比这短的一段板边，刀根本落不下。"""

MIN_NECK_MM = 0.5
"""板体最窄处的实用下限。低于此值的颈在锣边或搬运时容易断。

注意这不是嘉立创的工艺极限（最小槽 0.2mm 指的是"缝"，不是"板"），
而是一块要经手拿的板子的实用下限。
"""

DEFAULT_MILL_DIA_MM = 2.0
"""异形板常用的锣刀直径。板框的凹角由此被铣成 R1。"""

KINK_MIN_MM = 0.4
"""凹角的最小"折角深度"。

折线化会在平滑曲线上留下 0.1~0.2mm 的褶皱（简化容差 0.2mm 的直接后果），
叉积符号跟着抖，会被当成窄槽。实测盾形腰上的假槽折角深度只有 0.12mm。
取 0.4mm 留出两倍余量：真槽底是直角，深度约等于槽宽，远大于这个门槛。
"""

COINCIDENT_MM = 0.05
"""两点间距小于此值视为重合，清理掉——否则板框里出现零长边，EDA 解析会出问题。"""


@dataclass(frozen=True)
class OutlineIssue:
    level: str          # "error" | "warn"
    code: str
    message: str

    def __str__(self) -> str:
        return f"[{self.level}] {self.message}"


@dataclass
class OutlineReport:
    width_mm: float = 0.0
    height_mm: float = 0.0
    vertex_count: int = 0
    perimeter_mm: float = 0.0
    min_edge_mm: float = 0.0
    area_mm2: float = 0.0
    min_neck_mm: float | None = None
    """板体最窄通道宽度。数值大 = 没有瓶颈（见 min_neck_width_mm 的语义说明）。"""
    tight_concaves: int = 0
    """凹口宽度小于锣刀直径的凹顶点个数（刀会把这些凹槽填成圆角）。"""
    tight_concave_worst_mm: float = 0.0
    tight_concave_at: list = field(default_factory=list)
    """紧凹口的板内坐标与宽度 [(x_mm, y_mm, 宽度), ...]，按宽度升序。"""
    issues: list[OutlineIssue] = field(default_factory=list)

    @property
    def errors(self) -> list[OutlineIssue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self) -> list[OutlineIssue]:
        return [i for i in self.issues if i.level == "warn"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "width_mm": round(self.width_mm, 3),
            "height_mm": round(self.height_mm, 3),
            "vertex_count": self.vertex_count,
            "perimeter_mm": round(self.perimeter_mm, 3),
            "min_edge_mm": round(self.min_edge_mm, 4),
            "area_mm2": round(self.area_mm2, 3),
            "min_neck_mm": None if self.min_neck_mm is None else round(self.min_neck_mm, 3),
            "tight_concaves": self.tight_concaves,
            "tight_concave_worst_mm": round(self.tight_concave_worst_mm, 3),
            "tight_concave_at": [list(t) for t in self.tight_concave_at],
            "issues": [{"level": i.level, "code": i.code, "message": i.message}
                       for i in self.issues],
        }

    def summary(self) -> str:
        parts = [
            f"板框 {self.width_mm:.2f}x{self.height_mm:.2f}mm",
            f"{self.vertex_count} 点",
            f"周长 {self.perimeter_mm:.1f}mm",
        ]
        if self.min_neck_mm is not None:
            parts.append(f"最窄处 {self.min_neck_mm:.2f}mm")
        if not self.issues:
            parts.append("无问题")
        else:
            parts.extend(str(i) for i in self.issues)
        return "，".join(parts)


# ---------------------------------------------------------------- 几何

def signed_area(ring: list[tuple[float, float]]) -> float:
    s = 0.0
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return s / 2.0


def clean_ring(ring: list[tuple[float, float]],
               min_edge_mm: float = COINCIDENT_MM) -> list[tuple[float, float]]:
    """去掉重合点与零长边。

    板框是从像素追出来的，本来就会带一串间距不到 0.01mm 的点；
    再经过"夹到板界内"的 clamp，还会把两个不同点压成同一个坐标。
    EDA 对这种退化边不一定报错，但会在填充/轮廓合并时出怪事。
    """
    if len(ring) < 3:
        return list(ring)
    out: list[tuple[float, float]] = []
    for p in ring:
        if not out or math.dist(p, out[-1]) >= min_edge_mm:
            out.append(p)
    # 首尾也要判：闭合边不能是零长
    while len(out) >= 2 and math.dist(out[0], out[-1]) < min_edge_mm:
        out.pop()
    return out


def ring_metrics(ring: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    """返回 (宽, 高, 周长, 最短边长)，单位 mm。"""
    if len(ring) < 3:
        return 0.0, 0.0, 0.0, 0.0
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    n = len(ring)
    edges = [math.dist(ring[i], ring[(i + 1) % n]) for i in range(n)]
    return (max(xs) - min(xs), max(ys) - min(ys), sum(edges), min(edges))


def _segments_intersect(a, b, c, d) -> bool:
    """非相邻两条边是否真相交（共端点/共线相贴不算）。"""
    def cross(o, p, q):
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])

    d1 = cross(c, d, a)
    d2 = cross(c, d, b)
    d3 = cross(a, b, c)
    d4 = cross(a, b, d)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)):
        return True
    return False


def find_self_intersection(ring: list[tuple[float, float]]) -> tuple[int, int] | None:
    """找第一条自交的边对。自交的板框 EDA 建不出板子，必须拦。

    先按包围盒粗筛：绝大多数边对在这一步就被排除，代价接近线性。
    """
    n = len(ring)
    if n < 4:
        return None
    boxes = []
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        boxes.append((min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)))
    for i in range(n):
        bi = boxes[i]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue          # 相邻边共享顶点，跳过
            bj = boxes[j]
            if bi[2] < bj[0] or bj[2] < bi[0] or bi[3] < bj[1] or bj[3] < bi[1]:
                continue
            if _segments_intersect(ring[i], ring[(i + 1) % n],
                                   ring[j], ring[(j + 1) % n]):
                return (i, j)
    return None


# ---------------------------------------------------------------- 栅格拓扑

def _rasterize(ring: list[tuple[float, float]], px_per_mm: float,
               pad_mm: float) -> tuple[bytearray, int, int, float]:
    """把 mm 多边形栅格化。返回 (位图, 宽, 高, 每像素多少 mm)。

    画布四周留 pad：细颈检测靠"板外"作为腐蚀种子，板框不能贴着画布边。
    """
    w_mm = max(p[0] for p in ring) - min(p[0] for p in ring)
    h_mm = max(p[1] for p in ring) - min(p[1] for p in ring)
    W = max(8, int(round((w_mm + 2 * pad_mm) * px_per_mm)))
    H = max(8, int(round((h_mm + 2 * pad_mm) * px_per_mm)))
    img = Image.new("L", (W, H), 0)
    d = ImageDraw.Draw(img)
    ox = min(p[0] for p in ring) - pad_mm
    oy = min(p[1] for p in ring) - pad_mm
    pts = [((x - ox) * px_per_mm, (y - oy) * px_per_mm) for x, y in ring]
    d.polygon(pts, fill=255)
    return bytearray(1 if v >= 128 else 0 for v in img.getdata()), W, H, 1.0 / px_per_mm


def _chamfer_dt(bits: bytearray, W: int, H: int) -> list[int]:
    """到最近"0 像素"的距离（3-4 倒角近似，正交 3 / 对角 4，误差 < 3%）。

    两头扫一遍就是精确的倒角距离，比 BFS 快一个量级。
    返回值单位是 3-4 距离，换算像素要除以 3。
    """
    INF = 1 << 20
    d = [0 if not v else INF for v in bits]

    for y in range(H):
        base = y * W
        for x in range(W):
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
                    t = d[i - W - 1] + 4
                    if t < best:
                        best = t
                if y < H - 1:
                    t = d[i + W - 1] + 4
                    if t < best:
                        best = t
            if y > 0:
                t = d[i - W] + 3
                if t < best:
                    best = t
            d[i] = best

    for y in range(H - 1, -1, -1):
        base = y * W
        for x in range(W - 1, -1, -1):
            i = base + x
            v = d[i]
            if v == 0:
                continue
            best = v
            if x < W - 1:
                t = d[i + 1] + 3
                if t < best:
                    best = t
                if y < H - 1:
                    t = d[i + W + 1] + 4
                    if t < best:
                        best = t
                if y > 0:
                    t = d[i - W + 1] + 4
                    if t < best:
                        best = t
            if y < H - 1:
                t = d[i + W] + 3
                if t < best:
                    best = t
            d[i] = best
    return d


def _component_stats(bits: bytearray, W: int, H: int) -> tuple[int, int]:
    """返回 (最大连通块, 第二大连通块) 的像素数。4 邻接。

    为什么要第二大的：腐蚀后的栅格边缘随机留下 1 像素孤岛（实测星形 r=0.5mm 时
    总前景 121715、最大块 121714）。若拿"最大块 == 总前景"当连通判据，这点碎片
    就把形状判成"已裂开"，五角星被报成 1.7mm 细颈——完全错误的值。
    真正的裂开是两块都很大，所以看第二大块有没有达到规模的量级。
    """
    seen = bytearray(W * H)
    sizes: list[int] = []
    for start in range(W * H):
        if not bits[start] or seen[start]:
            continue
        seen[start] = 1
        stack = [start]
        size = 0
        while stack:
            j = stack.pop()
            size += 1
            x = j % W
            if x > 0 and bits[j - 1] and not seen[j - 1]:
                seen[j - 1] = 1
                stack.append(j - 1)
            if x < W - 1 and bits[j + 1] and not seen[j + 1]:
                seen[j + 1] = 1
                stack.append(j + 1)
            if j >= W and bits[j - W] and not seen[j - W]:
                seen[j - W] = 1
                stack.append(j - W)
            if j < W * (H - 1) and bits[j + W] and not seen[j + W]:
                seen[j + W] = 1
                stack.append(j + W)
        sizes.append(size)
    if not sizes:
        return 0, 0
    sizes.sort(reverse=True)
    return sizes[0], (sizes[1] if len(sizes) > 1 else 0)


def min_neck_width_mm(ring: list[tuple[float, float]],
                      steps: int = 7,
                      max_mm: float | None = None) -> float | None:
    """板体最窄通道宽度（mm）。

    做法与社区一致：把板体按半径 r 腐蚀，形状只能在 r 小于最窄通道一半时
    保持"一整块"。第一个让板体裂成多块或消失的 r，其 2 倍就是最窄处。
    在 r 上二分。

    为什么不用另外两种看起来更直观的做法（社区试过、都错）：
      - 开运算面积差：腐蚀在任何半径都会磨圆凸角，10mm 的方块在 r=0.8 就掉
        超过 0.5% 面积，会被报成"1.5mm 厚"。
      - 中轴线距离变换：星形的中轴会伸进五个尖角，而尖角宽度本来就趋于 0，
        于是每颗星都被判成细颈。

    已知缺口（社区同样存在）：从厚主体伸出的细长凸起测不出来——把它腐蚀掉
    之后主体仍然连通。细颈和整体过薄这两种真正会断的情况能覆盖。

    返回值可能偏大（没有瓶颈时返回的是最宽通道）。这是刻意的：这个问题问的是
    "有没有地方细到会断"，返回一个大数等于回答"没有"。
    """
    if len(ring) < 3:
        return None
    w_mm, h_mm, _, _ = ring_metrics(ring)
    longest = max(w_mm, h_mm)
    if longest <= 0:
        return None
    # 分辨率自适应：细颈下限 0.5mm 需要至少 4px 才能判，取 12px/mm 上限控开销
    px_per_mm = max(6.0, min(12.0, 640.0 / longest))
    pad = 2.0
    bits, W, H, mm_per_px = _rasterize(ring, px_per_mm, pad)
    total = sum(bits)
    if total <= 0:
        return 0.0
    d = _chamfer_dt(bits, W, H)

    def survives(radius_mm: float) -> bool:
        thr = radius_mm / mm_per_px * 3.0      # 3-4 距离单位
        eroded = bytearray(1 if (bits[i] and d[i] >= thr) else 0
                           for i in range(W * H))
        total = sum(eroded)
        if total <= 0:
            return False
        biggest, second = _component_stats(eroded, W, H)
        # 腐蚀边缘的 1~2 像素碎片不算"裂开"，见 _component_stats 的说明
        fragment_floor = max(8, int(total * 0.02))
        return second < fragment_floor

    low = 0.0
    high = max_mm if max_mm else max(1.0, min(w_mm, h_mm) / 2.0)
    if survives(high):
        return high * 2.0
    for _ in range(steps):
        mid = (low + high) / 2.0
        if survives(mid):
            low = mid
        else:
            high = mid
    return 2.0 * high


# ---------------------------------------------------------------- 凹角

def concave_stats(ring: list[tuple[float, float]],
                  mill_dia_mm: float = DEFAULT_MILL_DIA_MM
                  ) -> tuple[int, float, list[tuple[float, float, float]]]:
    """找出"窄到锣刀进不去"的槽。

    判据：一条边两端都是凹顶点，且这条边短于锣刀直径。

    这条边就是槽底。槽宽 = 槽底长度，刀要从外面伸进来切出这个槽，刀径必须小于
    槽宽，否则整条槽会被铣成圆角填掉——异形板最常见的"做出来和图上不一样"。

    试过三种更"直观"的判据，都不行，记在这里免得重走：
      1. 凹顶点到最近非相邻边的距离。盾形腰上一段平滑折线，简化后相邻点的叉积
         翻转造出两个假凹顶点，互为对方"对边"，报出 0.78mm 紧凹口——放大 5 倍
         看那里根本没有缝。
      2. 加"垂足必须落在边的中段"。真槽的槽底是直角，垂足恰好落在端点，真槽
         被一起杀掉，1mm 的测试槽报 0 处。
      3. 加"凹顶点到凸包的距离当纵深"。开在板边上的凹槽，凹顶点本来就在凸包
         边界上，纵深恒为 0，同样杀真槽。

    第 4 版（当前）：只看"两端皆凹的短边"。槽口那个角其实是凸的（板料从两个
    方向包住它），真正的凹顶点只在槽底两端——这也是前两版一直判错凹凸的根源。

    这是提示项，不是错误：几何本身合法，只是加工方式决定了成品形状。
    """
    n = len(ring)
    if n < 4:
        return 0, 0.0, []
    ring = ring if signed_area(ring) > 0 else list(reversed(ring))

    def cross(o, p, q):
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])

    concave = [False] * n
    for i in range(n):
        if cross(ring[(i - 1) % n], ring[i], ring[(i + 1) % n]) < 0:
            concave[i] = True

    def kink_at(idx: int, prev_i: int, next_i: int) -> float:
        """顶点 idx 相对它两侧邻点连线的偏离量，即这个凹角"折"得有多深。

        简化会在平滑曲线上留下 0.1~0.2mm 的微小褶皱，叉积符号跟着抖，
        两个相邻点都会被判成凹顶点。盾形腰上那条 0.83mm 的假槽就是这样：
        实测折角深度只有 0.12mm，放大 5 倍看根本不是槽。真槽底是直角，深度约等于槽宽。
        """
        a, b, p = ring[prev_i], ring[next_i], ring[idx]
        dx, dy = b[0] - a[0], b[1] - a[1]
        L = math.hypot(dx, dy)
        if L <= 1e-12:
            return 0.0
        return abs((p[0] - a[0]) * dy - (p[1] - a[1]) * dx) / L

    where: list[tuple[float, float, float]] = []
    for i in range(n):
        j = (i + 1) % n
        if not (concave[i] and concave[j]):
            continue
        L = math.dist(ring[i], ring[j])
        # 折角必须比简化容差明显更深，否则是曲线被折线化留下的褶皱。
        # 两端的邻点不同：i 的邻居是 (i-1, j)，j 的邻居是 (i, j+1)。
        k_i = kink_at(i, (i - 1) % n, j)
        k_j = kink_at(j, i, (j + 1) % n)
        if min(k_i, k_j) < KINK_MIN_MM:
            continue
        if L < mill_dia_mm:
            mx = (ring[i][0] + ring[j][0]) / 2.0
            my = (ring[i][1] + ring[j][1]) / 2.0
            where.append((round(mx, 2), round(my, 2), round(L, 3)))
    where.sort(key=lambda t: t[2])
    worst = where[0][2] if where else 0.0
    return len(where), worst, where


# ---------------------------------------------------------------- 总检

def check_outline(ring_mm: list[tuple[float, float]],
                  min_side_mm: float = MIN_BOARD_SIDE_MM,
                  min_edge_mm: float = MIN_ROUTED_EDGE_MM,
                  min_neck_mm: float = MIN_NECK_MM,
                  mill_dia_mm: float = DEFAULT_MILL_DIA_MM,
                  with_neck: bool = True) -> OutlineReport:
    """对一条板框闭合多边形做完整自检。

    ring_mm 隐式闭合（末点不必重复首点）。返回报告，不抛异常。
    """
    ring = clean_ring([(float(x), float(y)) for x, y in ring_mm])
    rep = OutlineReport()

    if len(ring) < 3:
        rep.issues.append(OutlineIssue("error", "too-few-vertices",
                                       f"板框只有 {len(ring)} 个有效顶点，至少要 3 个"))
        return rep

    rep.vertex_count = len(ring)
    w, h, per, min_edge = ring_metrics(ring)
    rep.width_mm, rep.height_mm, rep.perimeter_mm, rep.min_edge_mm = w, h, per, min_edge
    rep.area_mm2 = abs(signed_area(ring))

    if rep.area_mm2 <= 0.0:
        rep.issues.append(OutlineIssue("error", "zero-area", "板框面积为 0"))
        return rep

    if w < min_side_mm or h < min_side_mm:
        rep.issues.append(OutlineIssue(
            "error", "board-too-small",
            f"板框 {w:.2f}x{h:.2f}mm 小于最小可加工尺寸 "
            f"{min_side_mm:.1f}x{min_side_mm:.1f}mm"))

    if min_edge < min_edge_mm:
        rep.issues.append(OutlineIssue(
            "warn", "short-edge",
            f"最短板边 {min_edge:.3f}mm 低于最小锣边宽 {min_edge_mm:.2f}mm，"
            f"这一段实际会被刀具吃掉"))

    bad = find_self_intersection(ring)
    if bad:
        rep.issues.append(OutlineIssue(
            "error", "self-intersecting",
            f"板框自交：第 {bad[0]} 条边与第 {bad[1]} 条边相交，EDA 无法据此建板"))

    if with_neck and not bad:
        neck = min_neck_width_mm(ring)
        rep.min_neck_mm = neck
        if neck is not None and neck < min_neck_mm:
            rep.issues.append(OutlineIssue(
                "warn", "thin-neck",
                f"板体最窄处约 {neck:.2f}mm，低于建议的 {min_neck_mm:.2f}mm；"
                f"这一处在锣边或拿取时容易断"))

    tight, worst, where = concave_stats(ring, mill_dia_mm)
    rep.tight_concaves, rep.tight_concave_worst_mm = tight, worst
    rep.tight_concave_at = where
    if tight:
        spots = "、".join(f"({x:.1f},{y:.1f}) {w:.2f}mm" for x, y, w in where[:3])
        more = f" 等 {tight} 处" if tight > 3 else ""
        rep.issues.append(OutlineIssue(
            "warn", "tight-concave",
            f"{tight} 处槽宽窄于锣刀直径 {mill_dia_mm:.1f}mm{more}：{spots}；"
            f"刀进不去，这些槽会被铣成半径 {mill_dia_mm / 2:.1f}mm 的圆角"))

    return rep

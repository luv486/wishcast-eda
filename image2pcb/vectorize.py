"""孔洞感知的轮廓矢量化（纯 Python，无 EDA 依赖）。

问题背景（2026-12-07 实测）：
  只追外边界 → 细线边框、字母 O 这类环形会被填成实心大块，整板糊死。
  EDA 的 createComplexPolygon / PrimitiveImage 多子路径都是"并集"，不认孔洞；
  但单路径 keyhole（外圈 + 零宽缝 + 反向内圈）可以正确挖孔（已真机验证）。

本模块：
  1. 连通域标记（前景=露铜 / 背景=板底）
  2. 每个前景连通域追外边界；被其包围的背景连通域作为孔洞
  3. 逐连通域组装 keyhole 点串（外圈 CCW + 每个孔洞 CW，用最近的缝连接）
"""

from __future__ import annotations

import math

# 4 邻域（孔洞连通性用 4 邻域，避免对角穿透误判）
_NB4 = ((1, 0), (-1, 0), (0, 1), (0, -1))
# 8 邻域顺时针（边界跟踪）
_DIRS8 = ((1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1))


def _label(mask, w: int, h: int, want_fg: bool):
    """连通域标记。返回 (labels 列表, 每域像素列表, 每域是否触边)。

    像素用 tobytes() 一次性取出后按字节索引，比 load() 的 PixelAccess 快 3~5 倍。
    每个域的像素表首元素就是扫描起点（最上最左），下游追边界直接用它当起点，
    不必再扫全图——旧版没存这个，导致每个连通域都要重扫一遍全图找起点，
    685 个形状实测吃掉 283 秒。
    """
    data = mask.tobytes()
    labels = [0] * (w * h)
    comps: list[list[tuple[int, int]]] = []
    touches_border: list[bool] = []
    for y0 in range(h):
        for x0 in range(w):
            i0 = y0 * w + x0
            if labels[i0]:
                continue
            if (data[i0] == 255) != want_fg:
                continue
            cid = len(comps) + 1
            stack = [(x0, y0)]
            labels[i0] = cid
            pix: list[tuple[int, int]] = []
            border = False
            while stack:
                cx, cy = stack.pop()
                pix.append((cx, cy))
                if cx == 0 or cy == 0 or cx == w - 1 or cy == h - 1:
                    border = True
                for dx, dy in _NB4:
                    nx, ny = cx + dx, cy + dy
                    if 0 <= nx < w and 0 <= ny < h:
                        ni = ny * w + nx
                        if not labels[ni] and ((data[ni] == 255) == want_fg):
                            labels[ni] = cid
                            stack.append((nx, ny))
            comps.append(pix)
            touches_border.append(border)
    return labels, comps, touches_border


def _trace(labels: list[int], w: int, h: int, cid: int,
           start: tuple[int, int] | None = None) -> list[tuple[int, int]]:
    """Moore 邻域跟踪某个连通域的外边界。

    start 由调用方给（_label 已记下每域的扫描起点）。不给才退回全图搜索——
    那个搜索是 O(w*h)，每形状一次，形状一多就是几十秒到几分钟。
    """
    def inside(x: int, y: int) -> bool:
        return 0 <= x < w and 0 <= y < h and labels[y * w + x] == cid

    if start is None:
        for i, lab in enumerate(labels):
            if lab == cid:
                start = (i % w, i // w)
                break
        if start is None:
            return []

    contour = [start]
    cx, cy = start
    bx, by = cx - 1, cy
    steps = 0
    max_steps = w * h * 4
    visited = set()
    while steps < max_steps:
        steps += 1
        try:
            d0 = _DIRS8.index((bx - cx, by - cy))
        except ValueError:
            d0 = 4
        moved = False
        for k in range(1, 9):
            d = (d0 + k) % 8
            nx, ny = cx + _DIRS8[d][0], cy + _DIRS8[d][1]
            if inside(nx, ny):
                if (nx, ny) not in visited:
                    contour.append((nx, ny))
                    visited.add((nx, ny))
                bx, by = cx, cy
                cx, cy = nx, ny
                moved = True
                break
        if not moved:
            break
        if (cx, cy) == start and len(contour) > 2:
            break
    return contour


def shoelace(points: list[tuple[float, float]]) -> float:
    s = 0.0
    n = len(points)
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return s / 2.0


def _rdp(points, tol):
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


def simplify(points, tol):
    if len(points) <= 3 or tol <= 0:
        return points
    mid = len(points) // 2
    a = _rdp(points[: mid + 1], tol)
    b = _rdp(points[mid:], tol)
    return a[:-1] + b


def _dedup_close(points, eps=0.01):
    out = []
    for p in points:
        if not out or abs(p[0] - out[-1][0]) > eps or abs(p[1] - out[-1][1]) > eps:
            out.append(p)
    if len(out) > 2 and abs(out[0][0] - out[-1][0]) <= eps and abs(out[0][1] - out[-1][1]) <= eps:
        out.pop()
    return out


def build_shapes(mask, simplify_tol: float = 1.0, min_area: float = 3.0):
    """返回 [{outer:[(x,y)...], holes:[[(x,y)...],...]}, ...]（像素坐标，外圈 CCW、孔洞 CW）。"""
    w, h = mask.size
    fg_labels, fg_comps, _ = _label(mask, w, h, want_fg=True)
    if not fg_comps:
        return []
    bg_labels, bg_comps, bg_border = _label(mask, w, h, want_fg=False)

    # 孔洞 = 不触边的背景连通域
    holes_by_fg: dict[int, list[list[tuple[int, int]]]] = {}
    px = mask.load()
    for bi, pix in enumerate(bg_comps):
        if bg_border[bi]:
            continue
        if len(pix) < max(4, int(min_area)):
            continue
        # 找包围它的前景域：取孔洞任一像素的 4 邻居里的前景标签
        owner = 0
        for (hx, hy) in pix[:20]:
            for dx, dy in _NB4:
                nx, ny = hx + dx, hy + dy
                if 0 <= nx < w and 0 <= ny < h:
                    lab = fg_labels[ny * w + nx]
                    if lab:
                        owner = lab
                        break
            if owner:
                break
        if not owner:
            continue
        ring = _trace(bg_labels, w, h, bi + 1, start=pix[0])
        ring = _dedup_close(simplify(ring, simplify_tol))
        if len(ring) >= 4 and abs(shoelace(ring)) >= min_area:
            holes_by_fg.setdefault(owner, []).append(ring)

    shapes = []
    for ci in range(len(fg_comps)):
        cid = ci + 1
        ring = _trace(fg_labels, w, h, cid, start=fg_comps[ci][0])
        ring = _dedup_close(simplify(ring, simplify_tol))
        if len(ring) < 4 or abs(shoelace(ring)) < min_area:
            continue
        # 外圈强制 CCW
        if shoelace(ring) < 0:
            ring = list(reversed(ring))
        holes = holes_by_fg.get(cid, [])
        # 孔洞强制 CW
        holes = [h if shoelace(h) < 0 else list(reversed(h)) for h in holes]
        shapes.append({"outer": ring, "holes": holes})
    return shapes


def _area2(pts) -> float:
    """有符号面积 ×2：符号即绕向（图像坐标下顺/逆时针）。"""
    a = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        a += x1 * y2 - x2 * y1
    return a


def slit_holes(mask, width_px: int, fill_max_px: int = 0):
    """空腔处理：小空腔填实、大空腔开缝。返回 (新掩膜, 开缝数, 填实数)。

    为什么要分档：实测八角盘 164 个封闭空腔里，只有 2 个是真的（1.98 和 103mm²），
    其余 162 个是阈值噪点（1px 起）。全开缝等于在铜上戳 162 个洞，面积从
    424.5 掉到 413.4mm²（-2.6%），比孔被填实的问题更糟。小空腔本来就该是铜，
    填实就好；真正需要开缝的只有巴掌数得过来的几个。

    为什么不再靠 keyhole：EDA 的 createComplexPolygon 只吃简单多边形，自相接触的
    keyhole 会被它整条裁掉内环——实测八角盘的 GTL 里 103 个区域块每块只剩 1 个
    D02（一个轮廓），太极的内腔 105mm² 直接变成实心金饼（铜面积 424.5→487.8）。
    开出一道真缝后，形状本身就是简单多边形，EDA 无从裁起。代价是铜上留一条
    width_px 宽的暗线（0.2mm 级，肉眼近乎无感）。

    缝走的是**最短路**（BFS），所以落在铜最薄的位置，损失最小。
    """
    from PIL import Image

    w, h = mask.size
    data = bytearray(mask.tobytes())
    total = w * h

    # 1) 背景连通域：触边的那些是"板外/板内可通外部"的背景，其余才是空腔
    lab = [0] * total
    cavities: list[list[int]] = []
    outside: set[int] = set()
    next_cid = 0
    for start in range(total):
        if data[start] == 255 or lab[start]:
            continue
        # 编号不能拿 len(cavities)+1：触边的域不进 cavities，编号会与下一个
        # 连通域撞号，空腔被当成"外部"，BFS 一步就停（曾经只挖掉 6 个像素）。
        next_cid += 1
        cid = next_cid
        lab[start] = cid
        stack = [start]
        pix: list[int] = []
        touch = False
        while stack:
            i = stack.pop()
            pix.append(i)
            x = i % w
            y = i // w
            if x == 0 or y == 0 or x == w - 1 or y == h - 1:
                touch = True
            if x + 1 < w and not lab[i + 1] and data[i + 1] != 255:
                lab[i + 1] = cid
                stack.append(i + 1)
            if x > 0 and not lab[i - 1] and data[i - 1] != 255:
                lab[i - 1] = cid
                stack.append(i - 1)
            if i + w < total and not lab[i + w] and data[i + w] != 255:
                lab[i + w] = cid
                stack.append(i + w)
            if i - w >= 0 and not lab[i - w] and data[i - w] != 255:
                lab[i - w] = cid
                stack.append(i - w)
        if touch:
            outside.add(cid)
        else:
            cavities.append(pix)

    if not cavities:
        return mask, 0, 0

    par = [-2] * total          # -2 = 未访问 / -1 = 缝的起点
    carved = 0
    filled = 0
    if fill_max_px > 0:
        keep = []
        for pix in cavities:
            if len(pix) <= fill_max_px:
                for i in pix:
                    data[i] = 255
                filled += 1
            else:
                keep.append(pix)
        cavities = keep

    def carve(path: list[int]) -> None:
        r = max(1, width_px // 2)
        for i in path:
            cx, cy = i % w, i // w
            for dy in range(-r, r + 1):
                y = cy + dy
                if y < 0 or y >= h:
                    continue
                row = y * w
                for dx in range(-r, r + 1):
                    x = cx + dx
                    if 0 <= x < w:
                        data[row + x] = 0

    for pix in cavities:
        # 2) 从空腔边界出发，在铜里走到外部背景（BFS = 最薄的穿越处）
        touched: list[int] = list(pix)
        queue: list[int] = []
        for i in pix:
            par[i] = -1
            x = i % w
            for j, ok in ((i + 1, x + 1 < w), (i - 1, x > 0),
                          (i + w, True), (i - w, True)):
                if ok and 0 <= j < total and data[j] == 255 and par[j] == -2:
                    par[j] = i
                    touched.append(j)
                    queue.append(j)
        hit = -1
        qi = 0
        while qi < len(queue):
            i = queue[qi]
            qi += 1
            x = i % w
            for j, ok in ((i + 1, x + 1 < w), (i - 1, x > 0),
                          (i + w, i + w < total), (i - w, i - w >= 0)):
                if not ok or not 0 <= j < total:
                    continue
                if data[j] != 255:
                    if lab[j] in outside:
                        hit = i
                        break
                    continue
                if par[j] == -2:
                    par[j] = i
                    touched.append(j)
                    queue.append(j)
            if hit >= 0:
                break
        if hit < 0:
            for i in touched:
                par[i] = -2
            continue
        path = []
        cur = hit
        while cur != -1:
            path.append(cur)
            cur = par[cur]
        carve(path)
        carved += 1
        # 下一块空腔要重算，否则上一轮的父指针会把新 BFS 拦住
        for i in touched:
            par[i] = -2

    if not carved and not filled:
        return mask, 0, 0
    return Image.frombytes("L", (w, h), bytes(data)), carved, filled


def to_keyhole(shape) -> list[tuple[int, int]]:
    """外圈 + 每个孔洞一条零宽缝（就近连到外圈），组成单路径 keyhole。

    孔洞必须与外圈**反向**绕，否则 Gerber 的非零环绕规则不会扣减，
    整块区域被填实（实测盾形描边环被填成 1249mm² 的实心块，铜面积
    是设计的 6.6 倍）。不能假设轮廓追踪给出的孔洞方向一定相反——
    统一按有符号面积判，同向才反转。
    """
    outer = shape["outer"]
    if not outer:
        return []
    outer_pos = _area2(outer) > 0
    seq: list[tuple[int, int]] = []
    anchors: dict[int, list[list[tuple[int, int]]]] = {}
    for hole in shape.get("holes", []):
        if len(hole) < 4:
            continue
        hx, hy = hole[0]
        # 找孔洞起点在外圈上最近的点作为缝锚
        oi = min(range(len(outer)),
                 key=lambda i: (outer[i][0] - hx) ** 2 + (outer[i][1] - hy) ** 2)
        anchors.setdefault(oi, []).append(hole)

    for i, p in enumerate(outer):
        seq.append(p)
        for hole in anchors.get(i, []):
            same_dir = (_area2(hole) > 0) == outer_pos
            body = list(reversed(hole[1:])) if same_dir else hole[1:]
            # 缝出去 -> 绕孔 -> 缝回同一个外圈点
            seq.append(hole[0])
            seq.extend(body)
            seq.append(hole[0])
            seq.append(p)
    # 显式闭合回起点（EDA createPolygon 对未闭合路径会解析失败）
    if seq and seq[-1] != outer[0]:
        seq.append(outer[0])
    return seq

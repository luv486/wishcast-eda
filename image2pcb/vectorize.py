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
    """连通域标记。返回 (labels 列表, 每域像素列表, 每域是否触边)。"""
    px = mask.load()
    labels = [0] * (w * h)
    comps: list[list[tuple[int, int]]] = []
    touches_border: list[bool] = []
    for y0 in range(h):
        for x0 in range(w):
            i0 = y0 * w + x0
            if labels[i0]:
                continue
            v = px[x0, y0]
            if (v == 255) != want_fg:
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
                        if not labels[ni] and ((px[nx, ny] == 255) == want_fg):
                            labels[ni] = cid
                            stack.append((nx, ny))
            comps.append(pix)
            touches_border.append(border)
    return labels, comps, touches_border


def _trace(labels: list[int], w: int, h: int, cid: int) -> list[tuple[int, int]]:
    """Moore 邻域跟踪某个连通域的外边界。"""
    def inside(x: int, y: int) -> bool:
        return 0 <= x < w and 0 <= y < h and labels[y * w + x] == cid

    # 起点：该域最上、最左的像素
    start = None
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
        ring = _trace(bg_labels, w, h, bi + 1)
        ring = _dedup_close(simplify(ring, simplify_tol))
        if len(ring) >= 4 and abs(shoelace(ring)) >= min_area:
            holes_by_fg.setdefault(owner, []).append(ring)

    shapes = []
    for ci in range(len(fg_comps)):
        cid = ci + 1
        ring = _trace(fg_labels, w, h, cid)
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


def to_keyhole(shape) -> list[tuple[int, int]]:
    """外圈 + 每个孔洞一条零宽缝（就近连到外圈），组成单路径 keyhole。"""
    outer = shape["outer"]
    if not outer:
        return []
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
            # 缝出去 -> 反向绕孔 -> 缝回同一个外圈点
            seq.append(hole[0])
            seq.extend(reversed(hole[1:]))
            seq.append(hole[0])
            seq.append(p)
    # 显式闭合回起点（EDA createPolygon 对未闭合路径会解析失败）
    if seq and seq[-1] != outer[0]:
        seq.append(outer[0])
    return seq

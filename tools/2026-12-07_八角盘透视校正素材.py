"""把斜拍的八角形沉金成品，校正成正投影的八边形素材。

为什么需要：手机实拍是斜视 + 台面背景 + 投影，直接喂给 image2pcb 的后果是
板框跟着透视后的八边形走、金/白/黑三色因反光错位。校正后板面是正的八边形，
尺寸可直接按毫米设定，后续沉金比例才有意义。

做法（纯 PIL，无 numpy / OpenCV）：
  1. 采样四角台面色，按色距抠出板面（黑/金/白都是板，台面是均匀浅灰）；
  2. 最大连通域 -> 凸包 -> Visvalingam 逐点消减到 8 个顶点；
  3. 用 DLT 最小二乘解 8 参数单应（PIL PERSPECTIVE 要的是输出->输入的逆映射），
     枚举 8 种起点 × 2 种绕向取重投影残差最小的那一组；
  4. 目标正八边形外接正方形边长 = 2R，按 R 输出图像。

用法：python tools/2026-12-07_八角盘透视校正素材.py <源图> <输出png> [外接边长px]
"""

import json
import math
import sys
from collections import deque
from pathlib import Path

from PIL import Image

DEPS = "D:/ai_work/deps/image2pcb"
if DEPS not in sys.path:
    sys.path.insert(0, DEPS)


def _sample_corner_color(px, w, h, box=40):
    """四角各取一小块的中位色，作为台面参考。"""
    rs, gs, bs = [], [], []
    for cx, cy in ((0, 0), (w - box, 0), (0, h - box), (w - box, h - box)):
        for y in range(cy, min(h, cy + box), 3):
            for x in range(cx, min(w, cx + box), 3):
                r, g, b = px[x, y][:3]
                rs.append(r)
                gs.append(g)
                bs.append(b)
    rs.sort()
    gs.sort()
    bs.sort()
    n = len(rs) // 2
    return rs[n], gs[n], bs[n]


def board_mask(img, v_dark=70):
    """定位板面：黑色阻焊是板上最大的连续暗区，把被它包住的金/白填充进来。

    为什么不用"四角采台面色"：这张实拍左上角落在阴影里、右下角受光，四角
    根本不构成同一个颜色（实测采出 (75,68,59)，直接导致整幅图判成板面、
    八顶点退化成四条画面边界）。阻焊黑 + 填洞对光照变化免疫得多。
    """
    w, h = img.size
    px = img.load()
    total = w * h
    dark = bytearray(total)
    for y in range(h):
        row = y * w
        for x in range(w):
            r, g, b = px[x, y][:3]
            if max(r, g, b) < v_dark:
                dark[row + x] = 1

    # 板面被白/金环带切成了好几块暗区（外圈细黑边 + 内部大块），只取最大块会
    # 只拿到内部那圈（实测只占画面 20%，八顶点落在内环上）。所以把所有够大的
    # 暗连通域并起来，再统一填洞——小的（桌面杂物、阴影噪点）按面积比剔除。
    comps = components(dark, w, h)
    if not comps:
        raise SystemExit("没找到板面暗区")
    biggest = max(a for a, _ in comps)
    core = bytearray(total)
    core_n = 0
    for a, idx in comps:
        if a < 0.05 * biggest:
            continue
        core_n += a
        for i in idx:
            core[i] = 1
    print("暗连通域", len(comps), "保留并集", core_n)
    # 从画面四边灌水，灌不到的"非暗"像素就是被板面围住的金属/丝印 -> 填实
    outside = bytearray(total)
    q = deque()
    for x in range(w):
        for y in (0, h - 1):
            i = y * w + x
            if not core[i] and not outside[i]:
                outside[i] = 1
                q.append(i)
    for y in range(h):
        for x in (0, w - 1):
            i = y * w + x
            if not core[i] and not outside[i]:
                outside[i] = 1
                q.append(i)
    while q:
        i = q.popleft()
        x = i % w
        nbrs = []
        if x + 1 < w:
            nbrs.append(i + 1)
        if x > 0:
            nbrs.append(i - 1)
        if i + w < total:
            nbrs.append(i + w)
        if i - w >= 0:
            nbrs.append(i - w)
        for j in nbrs:
            if not core[j] and not outside[j]:
                outside[j] = 1
                q.append(j)

    board = bytearray(total)
    filled = 0
    for i in range(total):
        if core[i]:
            board[i] = 1
        elif not outside[i]:
            board[i] = 1
            filled += 1
    return board, {"dark_px": core_n, "filled_px": filled}


def largest_component(mask, w, h):
    """4-连通最大块，返回 (掩膜, 面积)。"""
    seen = bytearray(w * h)
    best = bytearray(w * h)
    best_n = 0
    for start in range(w * h):
        if not mask[start] or seen[start]:
            continue
        q = deque([start])
        seen[start] = 1
        cur = []
        while q:
            i = q.popleft()
            cur.append(i)
            x = i % w
            if x + 1 < w and mask[i + 1] and not seen[i + 1]:
                seen[i + 1] = 1
                q.append(i + 1)
            if x > 0 and mask[i - 1] and not seen[i - 1]:
                seen[i - 1] = 1
                q.append(i - 1)
            if i + w < w * h and mask[i + w] and not seen[i + w]:
                seen[i + w] = 1
                q.append(i + w)
            if i - w >= 0 and mask[i - w] and not seen[i - w]:
                seen[i - w] = 1
                q.append(i - w)
        if len(cur) > best_n:
            best_n = len(cur)
            best = bytearray(w * h)
            for i in cur:
                best[i] = 1
    return best, best_n


def components(mask, w, h):
    """4-连通分量，返回 [(面积, 像素索引列表)]。"""
    seen = bytearray(w * h)
    out = []
    for start in range(w * h):
        if not mask[start] or seen[start]:
            continue
        q = deque([start])
        seen[start] = 1
        idx = []
        while q:
            i = q.popleft()
            idx.append(i)
            x = i % w
            if x + 1 < w and mask[i + 1] and not seen[i + 1]:
                seen[i + 1] = 1
                q.append(i + 1)
            if x > 0 and mask[i - 1] and not seen[i - 1]:
                seen[i - 1] = 1
                q.append(i - 1)
            if i + w < w * h and mask[i + w] and not seen[i + w]:
                seen[i + w] = 1
                q.append(i + w)
            if i - w >= 0 and mask[i - w] and not seen[i - w]:
                seen[i - w] = 1
                q.append(i - w)
        out.append((len(idx), idx))
    return out


def convex_hull(points):
    """Andrew monotone chain，返回逆时针顶点（图像坐标 y 向下，故顺序为顺时针视觉）。"""
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def simplify_to(poly, n):
    """Visvalingam：反复删掉三角形面积最小的顶点，直到剩 n 个。"""
    pts = list(poly)
    if len(pts) <= n:
        return pts
    while len(pts) > n:
        best_i, best_a = 0, None
        for i in range(len(pts)):
            a, b, c = pts[i - 1], pts[i], pts[(i + 1) % len(pts)]
            area = abs((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])) / 2.0
            if best_a is None or area < best_a:
                best_i, best_a = i, area
        pts.pop(best_i)
    return pts


def solve8(A, b):
    """8x8 高斯消元（列主元）。返回 None = 奇异。"""
    n = 8
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            return None
        M[col], M[piv] = M[piv], M[col]
        pv = M[col][col]
        for r in range(col + 1, n):
            f = M[r][col] / pv
            if f == 0:
                continue
            for c in range(col, n + 1):
                M[r][c] -= f * M[col][c]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        s = M[r][n] - sum(M[r][c] * x[c] for c in range(r + 1, n))
        x[r] = s / M[r][r]
    return x


def homography(src, dst):
    """解 8 参数（dst -> src 的逆映射，PIL PERSPECTIVE 用的就是它）。

    源 = (a x + b y + c)/(g x + h y + 1)，其中 (x,y) 是目标（正八边形）坐标。
    """
    AtA = [[0.0] * 8 for _ in range(8)]
    Atb = [0.0] * 8
    for (x, y), (u, v) in zip(dst, src):
        rows = ([x, y, 1, 0, 0, 0, -x * u, -y * u], u,
                [0, 0, 0, x, y, 1, -x * v, -y * v], v)
        for row, val in (rows[0:2], rows[2:4]):
            for i in range(8):
                Atb[i] += row[i] * val
                for j in range(8):
                    AtA[i][j] += row[i] * row[j]
    return solve8(AtA, Atb)


def reproj_err(coef, dst, src):
    a, b, c, d, e, f, g, h = coef
    err = 0.0
    for (x, y), (u, v) in zip(dst, src):
        den = g * x + h * y + 1.0
        pu = (a * x + b * y + c) / den
        pv = (d * x + e * y + f) / den
        err = max(err, math.hypot(pu - u, pv - v))
    return err


def main():
    src_path = sys.argv[1]
    out_path = sys.argv[2]
    side = int(sys.argv[3]) if len(sys.argv) > 3 else 900

    img = Image.open(src_path).convert("RGB")
    if max(img.size) > 1100:
        img = img.resize((int(img.size[0] * 1100 / max(img.size)), 1100), Image.LANCZOS)
    w, h = img.size
    print(f"源图 {w}x{h}")

    mask, minfo = board_mask(img)
    print("暗区", minfo["dark_px"], "填充", minfo["filled_px"], "板面像素", sum(mask))
    bgc = (150, 150, 150)
    big, n = largest_component(mask, w, h)
    print("最大连通域", n, f"({n / (w * h) * 100:.1f}%)")

    pts = [(i % w, i // w) for i in range(w * h) if big[i]]
    hull = convex_hull(pts[::3])
    oct_pts = simplify_to(hull, 8)
    print("凸包", len(hull), "-> 八顶点", oct_pts)

    cx = sum(p[0] for p in oct_pts) / 8.0
    cy = sum(p[1] for p in oct_pts) / 8.0
    oct_pts.sort(key=lambda p: math.atan2(p[1] - cy, p[0] - cx))

    R = side / 2.0
    # 正八边形：顶部是一条水平边 -> 顶点落在 22.5° + 45k
    target = [(R + R * math.cos(math.radians(22.5 + 45 * k)),
               R + R * math.sin(math.radians(22.5 + 45 * k))) for k in range(8)]

    # 只枚举起点，不枚举绕向：实拍没有镜像，允许翻转会让"反着对应"也拟合得很好
    # （八角形本身近对称，实测残差 3.66px 的正是镜像解，出来文字全是反的）。
    best = None
    for shift in range(8):
        coef = homography(oct_pts, target)
        if coef is not None:
            e = reproj_err(coef, target, oct_pts)
            if best is None or e < best[0]:
                best = (e, coef, list(oct_pts), shift)
        oct_pts = oct_pts[1:] + oct_pts[:1]

    err, coef, used, shift = best
    print(f"单应残差 {err:.2f}px（起点偏移 {shift}）")

    out = img.transform((side, side), Image.PERSPECTIVE, coef, Image.BICUBIC,
                        fillcolor=bgc)
    out.save(out_path)
    print("输出", out_path, out.size)

    meta = {"source": src_path, "side_px": side, "residual_px": round(err, 3),
            "octagon_src": [[round(x, 2), round(y, 2)] for x, y in used],
            **minfo}
    Path(out_path).with_suffix(".json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()

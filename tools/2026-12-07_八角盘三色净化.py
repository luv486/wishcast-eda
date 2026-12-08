"""把正投影的八角盘实拍净化成三色素材（金 / 白丝印 / 黑底），并补一圈八边形板边。

为什么要净化：实拍受光照渐变和反光影响，同一块沉金从 V=140 到 V=230 都有，
直接按亮度分层会把金切成两档（一半沉金、一半白丝印）。先按色相/饱和度归成
纯色，后续 image2pcb 的判据才不受曝光影响。

为什么补板边：本产品 contour 板框跟"最大连通域"走，而这张图的图案是一圈圈
断开的白条纹，跟不出八角形。画一条闭合的八边形细边当板框基准，contour 就能
收出真正的八角板（这条边同时充当板边金线包边，观感也不亏）。

用法：python tools/2026-12-07_八角盘三色净化.py <正投影png> <输出png> [板边线宽px]
"""

import json
import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw

GOLD = (212, 175, 55)
WHITE = (245, 245, 245)
BLACK = (12, 12, 12)


def octagon_ring(w: int, h: int, inset: int = 2) -> list:
    """正八边形顶点（内接于画面，留 inset 像素边）。顶点方位 22.5°+45k。"""
    R = min(w, h) / 2.0 - inset
    cx, cy = w / 2.0, h / 2.0
    return [(cx + R * math.cos(math.radians(22.5 + 45 * k)),
             cy + R * math.sin(math.radians(22.5 + 45 * k))) for k in range(8)]


def classify(img, gold_s_min=60, gold_v_min=50, white_v_min=150, white_s_max=45):
    w, h = img.size
    src = img.load()
    out = Image.new("RGB", (w, h), BLACK)
    dst = out.load()
    counts = {"gold": 0, "white": 0, "black": 0}
    for y in range(h):
        for x in range(w):
            r, g, b = src[x, y][:3]
            mx, mn = max(r, g, b), min(r, g, b)
            s = 0 if mx == 0 else (mx - mn) * 255 // mx
            # 色相（度）：只在偏暖的区段里判金
            if mx == mn:
                hue = 0.0
            elif mx == r:
                hue = 60.0 * ((g - b) / float(mx - mn)) % 360
            elif mx == g:
                hue = 60.0 * ((b - r) / float(mx - mn)) + 120
            else:
                hue = 60.0 * ((r - g) / float(mx - mn)) + 240
            if 15 <= hue <= 62 and s >= gold_s_min and mx >= gold_v_min:
                dst[x, y] = GOLD
                counts["gold"] += 1
            elif mx >= white_v_min and s <= white_s_max:
                dst[x, y] = WHITE
                counts["white"] += 1
            else:
                counts["black"] += 1
    return out, counts


def main():
    src = sys.argv[1]
    out_path = sys.argv[2]
    ring_px = int(sys.argv[3]) if len(sys.argv) > 3 else 3

    img = Image.open(src).convert("RGB")
    w, h = img.size
    clean, counts = classify(img)

    poly = octagon_ring(w, h, inset=max(2, ring_px))
    # 八角形之外全部压成板底黑：台布是暖米色，按色相会整片判成"金"，
    # 四个角就变成四坨沉金（实测角上金块比板上任何一块都大）。
    inside = Image.new("L", (w, h), 0)
    ImageDraw.Draw(inside).polygon(poly, fill=255)
    clean = Image.composite(clean, Image.new("RGB", (w, h), BLACK), inside)
    # 板边**不画线**：那圈金会变成真的沉金，白吃 20% 预算，且用户明确不要边框沉金。
    # 板形改由"素材自带轮廓"直接给出（下面写出的 _板框.json，归一化 0~1），
    # 取形不再依赖板边有铜。

    clean.save(out_path)
    total = float(w * h)
    print(f"净化完成 {w}x{h}  金 {counts['gold'] / total * 100:.1f}%  "
          f"白 {counts['white'] / total * 100:.1f}%  黑 {counts['black'] / total * 100:.1f}%")
    gy = counts["gold"] / float(counts["gold"] + counts["white"] + 1e-9)
    print(f"金占（金+白）= {gy * 100:.1f}%（对照实拍成品：金/(金+黑) 才是沉金比例口径）")
    Path(out_path).with_suffix(".json").write_text(json.dumps(
        {"source": src, "counts": counts, "size": [w, h],
         "octagon": [[round(x, 1), round(y, 1)] for x, y in poly]},
        ensure_ascii=False, indent=1), encoding="utf-8")

    # 板框顶点：归一化到画稿（左上原点、Y 向下），交给 --outline-file
    npts = [[round(x / float(w), 6), round(y / float(h), 6)] for x, y in poly]
    frame = Path(out_path).with_name("八角盘_板框.json")
    frame.write_text(json.dumps(
        {"points": npts, "note": "归一化到画稿的板形顶点（左上原点、Y 向下）；"
                                 "工具会按 --margin-mm 自动外扩给铜让边距"},
        ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"板框顶点 {len(npts)} 点 -> {frame}")


if __name__ == "__main__":
    main()

"""造一张"透明底异形立绘"测试素材，用来验证异形板框链路。

目的：现有测试图（railgun 满版黑底）跑 --outline contour 只会退化成矩形，
      因为整张画布都是内容、没有"板外"可言。真实的异形挂件场景是
      "AI 生成透明底立绘 / 抠好的剪影"，板外是透明像素。
      这里从 railgun 里把人物主体抠成 alpha，模拟这种输入。

做法：裁人物区域 -> 亮度阈值取金色 -> 闭运算填掉内部细黑线 -> 最大连通域
      -> 从四边洪水填充找外部背景 -> 其余全填实 = 主体剪影 alpha。
"""
import sys
from collections import deque

from PIL import Image, ImageFilter

SRC = "D:/ai_work/tmp/2026-12-07_1740_RAILGUN彩图/railgun.png"
OUT_DIR = "D:/ai_work/tmp/2026-12-07_2030_异形立绘素材"

CROP = (240, 90, 1010, 1000)   # 人物 + 背光环，去掉左侧标题栏与右下信息栏
BRIGHT = 95                     # 金色亮度下限（黑底约 20-40）
CLOSE = 25                      # 闭运算核，用于填掉人物内部的细黑线


def luma_mask(img: Image.Image, th: int) -> Image.Image:
    g = img.convert("L")
    return g.point(lambda v: 255 if v >= th else 0, mode="L")


def close(mask: Image.Image, k: int) -> Image.Image:
    return mask.filter(ImageFilter.MaxFilter(k)).filter(ImageFilter.MinFilter(k))


def biggest_component(mask: Image.Image) -> Image.Image:
    """仅保留最大连通域（4 邻接），避免把邻近文字/装饰也算进主体。"""
    w, h = mask.size
    px = mask.load()
    seen = bytearray(w * h)
    best, best_area = [], 0
    for y in range(h):
        for x in range(w):
            i = y * w + x
            if seen[i] or px[x, y] < 128:
                continue
            q = deque([(x, y)])
            seen[i] = 1
            comp = []
            while q:
                cx, cy = q.popleft()
                comp.append((cx, cy))
                for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                    if 0 <= nx < w and 0 <= ny < h:
                        j = ny * w + nx
                        if not seen[j] and px[nx, ny] >= 128:
                            seen[j] = 1
                            q.append((nx, ny))
            if len(comp) > best_area:
                best, best_area = comp, len(comp)
    out = Image.new("L", (w, h), 0)
    op = out.load()
    for x, y in best:
        op[x, y] = 255
    return out


def fill_holes(mask: Image.Image) -> Image.Image:
    """四边洪水填充标出"外部背景"，剩下的 0 就是内部空洞，一并填实。"""
    w, h = mask.size
    px = mask.load()
    outside = bytearray(w * h)
    q = deque()
    for x in range(w):
        for y in (0, h - 1):
            if px[x, y] < 128:
                outside[y * w + x] = 1
                q.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if px[x, y] < 128 and not outside[y * w + x]:
                outside[y * w + x] = 1
                q.append((x, y))
    while q:
        cx, cy = q.popleft()
        for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
            if 0 <= nx < w and 0 <= ny < h:
                j = ny * w + nx
                if not outside[j] and px[nx, ny] < 128:
                    outside[j] = 1
                    q.append((nx, ny))
    out = Image.new("L", (w, h), 255)
    op = out.load()
    for i in range(w * h):
        if outside[i]:
            op[i % w, i // w] = 0
    return out


def main() -> int:
    src = Image.open(SRC).convert("RGB").crop(CROP)
    gold = luma_mask(src, BRIGHT)
    body = close(gold, CLOSE)
    body = biggest_component(body)
    body = fill_holes(body)          # 人物内部的黑色条纹不该变成镂空
    # 略微收回：闭运算会把轮廓撑大一圈，收 3px 让边缘贴着真实画稿
    body = body.filter(ImageFilter.MinFilter(7)).filter(ImageFilter.MaxFilter(7))

    rgba = src.convert("RGBA")
    rgba.putalpha(body)
    bb = body.getbbox()
    rgba = rgba.crop(bb)             # 裁到真实外形，模拟"用户给的透明底图"

    import os
    os.makedirs(OUT_DIR, exist_ok=True)
    p = f"{OUT_DIR}/异形立绘_透明底.png"
    rgba.save(p)

    # 白底预览，肉眼确认抠图是否干净
    prev = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
    prev.alpha_composite(rgba)
    prev.convert("RGB").save(f"{OUT_DIR}/异形立绘_白底预览.png")

    print(f"size={rgba.size} bbox={bb}")
    print(f"saved: {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

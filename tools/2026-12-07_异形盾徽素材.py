"""造一张"黑金盾徽"异形挂件测试素材（透明底），验证 --outline contour 全链路。

目的：现有素材（railgun 满版黑底）没有"板外"可言，contour 必然退化成矩形，
      无法验证异形板框。这里程序化生成一张外形明确不规则、带图内圆环孔的图。

要点：
  * 板外是透明像素（模拟 AI 透明底立绘 / 已抠图素材）；
  * 主体是盾形（非矩形，左右对称弧线收底尖）；
  * 右侧放一块脱离主体的装饰碎片，验证"板框取并集，不能把碎片切掉"；
  * 顶部一枚金色圆环，环内透明 = 图里真实要钻的孔（考孔识别 + 凸耳）。
"""
import math
import os
import sys

from PIL import Image, ImageDraw

OUT_DIR = "D:/ai_work/tmp/2026-12-07_2040_异形盾徽"
W, H = 900, 1100

BLACK = (17, 17, 20, 255)
GOLD = (206, 172, 92, 255)


def shield_points() -> list[tuple[int, int]]:
    """盾形：顶边平直，两侧先外扩再收成底部尖角。"""
    top_y, shoulder_y, mid_y = 120, 300, 700
    tip = (450, 1020)
    pts = [(150, top_y), (750, top_y)]
    # 右侧：从右上角落到中段最宽处，再收到尖端
    for i in range(1, 13):
        t = i / 12
        x = 750 + 45 * math.sin(t * math.pi)
        y = top_y + (mid_y - top_y) * t
        pts.append((int(x), int(y)))
    for i in range(1, 13):
        t = i / 12
        x = 750 - (750 - tip[0]) * (t ** 0.65)
        y = mid_y + (tip[1] - mid_y) * t
        pts.append((int(x), int(y)))
    # 左侧镜像
    left = [(W - x, y) for x, y in pts[1:]][::-1]
    pts.extend(left)
    return pts


def main() -> int:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    shield = shield_points()

    # 主体：黑底 + 金色内衬描边（描边在板内 8px，保证板框外扩后仍包住铜）
    d.polygon(shield, fill=BLACK)
    d.line(shield + [shield[0]], fill=GOLD, width=14, joint="curve")
    d.line(shield + [shield[0]], fill=(120, 96, 44, 255), width=4, joint="curve")

    # 内部装饰：三圈同心弧 + 中央徽记，给出足量的金色面积
    cx, cy = 450, 560
    for r in (120, 190, 260):
        d.arc([cx - r, cy - r, cx + r, cy + r], start=200, end=340, fill=GOLD, width=10)
        d.arc([cx - r, cy - r, cx + r, cy + r], start=20, end=160, fill=GOLD, width=10)
    d.polygon([(450, 470), (520, 620), (450, 690), (380, 620)], fill=GOLD)
    d.polygon([(450, 500), (492, 612), (450, 656), (408, 612)], fill=BLACK)

    # 顶部圆环：外径 140 / 环宽 32，环内透明 = 图里要钻的孔（空腔 Ø76px）
    R, band = 50, 24
    hx, hy = 450, 235
    d.ellipse([hx - R, hy - R, hx + R, hy + R], fill=GOLD)
    d.ellipse([hx - (R - band), hy - (R - band), hx + (R - band), hy + (R - band)], fill=(0, 0, 0, 0))
    # 不放连接筋：环本就长在实心板内，筋伸进空腔会把圆啃成异形、圆度不达标。


    # 脱离主体的装饰碎片（右侧小三角），验证板框并集
    d.polygon([(815, 380), (868, 430), (812, 470)], fill=GOLD)

    os.makedirs(OUT_DIR, exist_ok=True)
    p = f"{OUT_DIR}/异形盾徽_透明底.png"
    img.save(p)
    prev = Image.new("RGBA", img.size, (255, 255, 255, 255))
    prev.alpha_composite(img)
    prev.convert("RGB").save(f"{OUT_DIR}/异形盾徽_白底预览.png")
    print("saved:", p)
    print("shield_pts:", len(shield))
    return 0


if __name__ == "__main__":
    sys.exit(main())

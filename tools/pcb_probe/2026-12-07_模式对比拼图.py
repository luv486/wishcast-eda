"""把同一张图的多种分色模式预览拼成 2x2 对比图（带标签与沉金面积）。

目的：一次看清 hue / 灰度块面 / 三色分层 / 线稿 四种模式的画面差异与面积代价。
输入：p1_hue / p2_gray_tri_t / p3_tri / p4_stroke_only 四套 preview.png + board.json
输出：compare_modes.png
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

B = Path("D:/ai_work/tmp/2026-12-07_1740_RAILGUN彩图")
CELL_W = 680
PAD = 10
LABEL_H = 34

ITEMS = [
    ("p1_hue", "A  hue 按色相分金（最像原图）"),
    ("p2_gray_tri_t", "B  灰度 triangle 块面（金剪影）"),
    ("p3_tri", "C  三色分层 金+白丝印"),
    ("p4_stroke_only", "D  线稿 only（0.10mm 细线）"),
]


def load_font(size: int):
    for p in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf"):
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


def main() -> int:
    font = load_font(15)
    small = load_font(13)
    cells = []
    for d, title in ITEMS:
        p = B / d
        prev = Image.open(p / "preview.png").convert("RGB")
        k = CELL_W / prev.width
        prev = prev.resize((CELL_W, int(prev.height * k)), Image.LANCZOS)
        b = json.loads((p / "board.json").read_text(encoding="utf-8"))
        g = b.get("gold_ratio") or 0
        # 双面合计直接用 gold_total_ratio（有背图时=两面之和，无背图时=单面）
        tot = b.get("gold_total_ratio")
        if tot is None:
            tot = 2 * g
        board = b["board"]
        sub = (f"单面 {100 * g:.1f}%   双面合计 {100 * tot:.1f}%   "
               f"板 {board['board_w']:.1f}x{board['board_h']:.1f}mm")
        cells.append((prev, title, sub))

    w = PAD + (CELL_W + PAD) * 2
    h = PAD + sum(c[0].height + LABEL_H + 20 for c in cells[:1]) * 2
    canvas = Image.new("RGB", (w, h), (24, 24, 26))
    d = ImageDraw.Draw(canvas)
    for i, (im, title, sub) in enumerate(cells):
        cx = PAD + (i % 2) * (CELL_W + PAD)
        cy = PAD + (i // 2) * (im.height + LABEL_H + 20)
        d.text((cx + 2, cy), title, fill=(240, 226, 150), font=font)
        d.text((cx + 2, cy + 19), sub, fill=(170, 172, 176), font=small)
        canvas.paste(im, (cx, cy + LABEL_H))
    out = B / "compare_modes.png"
    canvas.save(out)
    print("saved", out, canvas.size)
    return 0


if __name__ == "__main__":
    sys.exit(main())

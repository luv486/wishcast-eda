"""探针：在真实图的金色掩膜上跑孔识别，看清候选孔的数量与形态。

目的：确认「按封闭空洞 + 圆度 + 直径」这套判据在真实插画上会不会误检
（字母 O、装饰小环、四角圆环、背景留白被边框围住等）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from PIL import Image  # noqa: E402

from image2pcb.holes import detect_holes, draw_candidates  # noqa: E402

SRC = Path("D:/ai_work/tmp/2026-12-07_1740_RAILGUN彩图")


def run(case: str, tag: str) -> None:
    out = SRC / case
    mask = Image.open(out / "mask.png").convert("L")
    b = json.loads((out / "board.json").read_text(encoding="utf-8"))
    mmpp = b["mm_per_px"]
    print(f"\n=== {case}  mask {mask.size}  {mmpp:.5f} mm/px ===")
    for kw in (
        dict(min_d_mm=1.0, min_roundness=0.55, max_fill_ratio=0.92),
        dict(min_d_mm=1.5, min_roundness=0.75, max_fill_ratio=0.92),
    ):
        hs = detect_holes(mask, mmpp, **kw)
        print(f"  [{kw['min_d_mm']}mm 圆度{kw['min_roundness']}] 候选 {len(hs)} 个")
        for h in hs[:8]:
            print(f"     x{h.x_mm:6.2f} y{h.y_mm:6.2f}  Ø{h.d_mm:5.2f}mm  "
                  f"圆度{h.roundness:.2f} 填充{h.fill_ratio:.2f}")
        if len(hs) > 8:
            print(f"     ... 另外 {len(hs) - 8} 个")
    hs = detect_holes(mask, mmpp)
    draw_candidates(mask, hs, mmpp).save(SRC / f"holes_probe_{tag}.png")
    print(f"  标注图 -> {SRC / f'holes_probe_{tag}.png'}")


if __name__ == "__main__":
    run("p1_hue", "hue")
    run("p3_tri", "tri")

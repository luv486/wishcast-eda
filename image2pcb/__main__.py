"""image2pcb CLI — 图片转沉金露铜 PCB 挂件。

用法：
  python -m image2pcb <图片路径|URL> --style enig --outline rect|contour --out <目录>
  python -m image2pcb --preview-only <图片> --out <目录>   # 只跑预处理，不碰 EDA
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_DEPS = os.environ.get("IMAGE2PCB_DEPS", "D:/ai_work/deps/image2pcb")
if os.path.isdir(_DEPS) and _DEPS not in sys.path:
    sys.path.insert(0, _DEPS)
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from image2pcb.preprocess import PreprocessSpec, preprocess  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="image2pcb", description="图片生成沉金露铜 PCB 挂件")
    p.add_argument("source", nargs="?", help="本地图片路径或 http(s) URL")
    p.add_argument("--style", default="enig", choices=["enig"], help="工艺风格（目前仅沉金露铜）")
    p.add_argument("--outline", default="rect", choices=["rect", "contour"], help="板框：矩形/异形")
    p.add_argument("--width-mm", type=float, default=50.0, help="板宽（mm）")
    p.add_argument("--threshold", type=int, default=128, help="灰度阈值")
    p.add_argument("--color-mode", default="auto", choices=["auto", "gray", "hue", "lightness"])
    p.add_argument("--gold-hue", type=int, default=-1, help="金色色相中心，默认自动检测")
    p.add_argument("--gold-hue-tol", type=int, default=40, help="色相容差")
    p.add_argument("--invert", action="store_true", help="反转露铜区域")
    p.add_argument("--no-despeckle", action="store_true", help="关闭去噪")
    p.add_argument("--simplify", type=float, default=1.0, help="轮廓简化容差（像素）")
    p.add_argument("--no-hanger", action="store_true", help="不加挂孔")
    p.add_argument("--out", required=True, help="输出目录（请在 D 盘）")
    p.add_argument("--preview-only", action="store_true", help="只做预处理，不调用 EDA")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.source:
        print("错误：缺少图片路径或 URL", file=sys.stderr)
        return 2
    out = Path(args.out).expanduser()
    if str(out).lower().startswith("c:"):
        print("错误：输出目录必须在 D 盘", file=sys.stderr)
        return 2

    spec = PreprocessSpec(
        source=args.source,
        style=args.style,
        outline=args.outline,
        width_mm=args.width_mm,
        threshold=args.threshold,
        color_mode=args.color_mode,
        gold_hue=args.gold_hue,
        gold_hue_tol=args.gold_hue_tol,
        invert=args.invert,
        despeckle=not args.no_despeckle,
        simplify=args.simplify,
        hanger=not args.no_hanger,
    )
    result = preprocess(spec, out)
    print(f"预处理完成：{result.image_w}x{result.image_h}px -> "
          f"{result.width_mm}x{result.height_mm}mm，露铜 {result.gold_area_px}/{result.total_area_px}px"
          f"（{100.0 * result.gold_area_px / result.total_area_px:.1f}%），轮廓 {result.contours} 个")
    print(f"预览图：{result.files['preview']}")
    print(f"掩膜：{result.files['mask']}")
    print(f"报告：{result.files['report']}")

    if args.preview_only:
        print("仅预处理模式，未调用 EDA。")
        return 0
    print("正在调用 EDA 生成沉金露铜 PCB…")
    from image2pcb.eda import generate
    report = generate(result, out)
    print(f"EDA 工程：{report.get('projectUuid', '?')}")
    print(f"落图：铜层 {report.get('images', {}).get('copper', 0)} / "
          f"阻焊层 {report.get('images', {}).get('mask', 0)}")
    print(f"报告：{out / 'eda_report.json'}")
    print(f"Gerber：{out / 'gerber.zip'}")
    if report.get("epro2", {}).get("saved"):
        print(f"工程文件：{out / report['epro2']['name']}")
    if report.get("orderNotes"):
        print(f"下单清单：{report['orderNotes']}")
    if not report.get("ok"):
        print(f"EDA 链路未完全成功：{report.get('error')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

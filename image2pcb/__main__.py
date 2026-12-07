"""image2pcb CLI — 图片转沉金露铜 PCB 挂件（可直接下单）。

用法：
  python -m image2pcb <图片路径|URL> [--outline rect|contour] [--width-mm 50]
  python -m image2pcb <图片> --preview-only            # 只出预览，不碰 EDA
  python -m image2pcb <图片> --auto-out                # 自动 D 盘目录名

默认产出（<out> 目录）：
  preview.png            下单效果预览（含板边距与挂孔）
  gerber.zip             制造文件（上传嘉立创下单）
  *.epro2                嘉立创 EDA 工程源文件
  ORDER_NOTES.txt        板厂工艺参数 + 自检结论
  verify.json            出厂自检明细
  manifest.json          全产物 SHA256
  <stem>_下单包.zip      以上打包（一次下载）
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

_DEPS = os.environ.get("IMAGE2PCB_DEPS", "D:/ai_work/deps/image2pcb")
if os.path.isdir(_DEPS) and _DEPS not in sys.path:
    sys.path.insert(0, _DEPS)
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from image2pcb.geometry import DEFAULT_HOLE_DIA_MM, DEFAULT_MARGIN_MM  # noqa: E402
from image2pcb.preprocess import PreprocessSpec, preprocess  # noqa: E402
from image2pcb.verify import verify_to_text  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="image2pcb", description="图片生成可下单的沉金露铜 PCB 挂件")
    p.add_argument("source", nargs="?", help="本地图片路径或 http(s) URL")
    p.add_argument("--style", default="enig", choices=["enig"], help="工艺风格（目前仅沉金露铜）")
    p.add_argument("--outline", default="rect", choices=["rect", "contour"],
                   help="板框：rect=矩形；contour=沿画稿外形（徽章/立绘更适合）")
    p.add_argument("--width-mm", type=float, default=50.0, help="目标尺寸（默认按长边，见 --scale-mode）")
    p.add_argument("--scale-mode", default="long", choices=["long", "width"],
                   help="long=width-mm 指定长边；width=指定宽")
    p.add_argument("--margin-mm", type=float, default=DEFAULT_MARGIN_MM,
                   help=f"画稿到板边的距离（默认 {DEFAULT_MARGIN_MM}，铜到板边的最小余量）")
    p.add_argument("--hole-dia", type=float, default=DEFAULT_HOLE_DIA_MM, help="挂孔直径 mm")
    p.add_argument("--hanger-holes", type=int, default=1, choices=[0, 1, 2], help="挂孔数量")
    p.add_argument("--no-hanger", action="store_true", help="不加挂孔")
    p.add_argument("--min-feature-mm", type=float, default=0.12,
                   help="最小铜特征宽度（低于板厂工艺下限的线会被过滤）")
    p.add_argument("--threshold", type=int, default=128, help="灰度阈值（color-mode=gray）")
    p.add_argument("--color-mode", default="auto",
                   choices=["auto", "gray", "hue", "alpha", "solid"],
                   help="auto=自动；hue=按金色色相；gray=按明暗；alpha=用透明通道；solid=主体剪影沉金")
    p.add_argument("--gold-hue", type=int, default=-1, help="金色色相中心，默认自动")
    p.add_argument("--gold-hue-tol", type=int, default=22,
                   help="色相容差（默认 22；过大会把红色也算成金色）")
    p.add_argument("--invert", action="store_true", help="反转露铜区域")
    p.add_argument("--no-despeckle", action="store_true", help="关闭去噪")
    p.add_argument("--simplify", type=float, default=1.0, help="轮廓简化容差（像素）")
    p.add_argument("--no-crop", action="store_true", help="不自动裁到画稿内容")
    p.add_argument("--bg", default="auto", choices=["auto", "none"], help="自动抠背景")
    p.add_argument("--out", help="输出目录（默认 D:/ai_work/out/i2p_<图名>_<时间>）")
    p.add_argument("--preview-only", action="store_true", help="只做预处理，不调用 EDA")
    p.add_argument("--no-deliver", action="store_true", help="不打包 zip")
    return p


def _stem(source: str) -> str:
    p = urlparse(source)
    name = Path(p.path).name if p.scheme else Path(source).name
    stem = Path(name).stem or "image"
    keep = "".join(c for c in stem if c.isalnum() or c in "-_")
    return (keep or "image")[:40]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.source:
        print("错误：缺少图片路径或 URL", file=sys.stderr)
        return 2

    stem = _stem(args.source)
    if args.out:
        out = Path(args.out).expanduser()
    else:
        out = Path("D:/ai_work/out") / f"i2p_{stem}_{time.strftime('%Y%m%d_%H%M')}"
    if str(out).lower().startswith("c:"):
        print("错误：输出目录必须在 D 盘", file=sys.stderr)
        return 2

    spec = PreprocessSpec(
        source=args.source,
        style=args.style,
        outline=args.outline,
        width_mm=args.width_mm,
        scale_mode=args.scale_mode,
        margin_mm=args.margin_mm,
        hole_dia_mm=args.hole_dia,
        hanger_holes=args.hanger_holes,
        hanger=not args.no_hanger and args.hanger_holes > 0,
        min_feature_mm=args.min_feature_mm,
        threshold=args.threshold,
        color_mode=args.color_mode,
        gold_hue=args.gold_hue,
        gold_hue_tol=args.gold_hue_tol,
        invert=args.invert,
        despeckle=not args.no_despeckle,
        simplify=args.simplify,
        auto_crop=not args.no_crop,
        bg=args.bg,
    )

    result = preprocess(spec, out)
    board = result.board or {}
    print(f"[1/3] 预处理完成：画稿 {result.width_mm} x {result.height_mm} mm，"
          f"板子 {board.get('board_w')} x {board.get('board_h')} mm，"
          f"露铜 {100.0 * result.gold_area_px / max(1, result.total_area_px):.1f}%，"
          f"形状 {result.contours} 个")
    for w in result.warnings:
        print(f"      ! {w}")
    print(f"      预览：{result.files['preview']}")

    if args.preview_only:
        print("仅预处理模式，未调用 EDA。")
        return 0

    print("[2/3] 正在调用 EDA 生成 PCB…")
    from image2pcb.eda import generate
    report = generate(result, out, stem=stem)
    imgs = report.get("images", {})
    print(f"      工程：{report.get('projectUuid', '?')}")
    print(f"      落图：铜层 {imgs.get('copper', 0)} / 阻焊层 {imgs.get('mask', 0)} "
          f"（{imgs.get('batches', 0)} 批）；挂孔 "
          f"{(report.get('hanger') or {}).get('created', 0)}")

    vrep = report.get("verify") or {}
    print(verify_to_text(vrep))
    print(f"      报告：{out / 'eda_report.json'}")

    delivered = None
    if not args.no_deliver:
        from image2pcb.deliver import build_deliverable
        delivered = build_deliverable(result, out, report, stem)
        print(f"[3/3] 下单包：{delivered}")
    else:
        print(f"[3/3] Gerber：{out / 'gerber.zip'}")

    if not report.get("ok"):
        print(f"EDA 链路未成功：{report.get('error')}", file=sys.stderr)
        return 1
    if vrep and not vrep.get("ok"):
        print("自检未全部通过，请先处理 FAIL 项。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

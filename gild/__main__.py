"""gild CLI — 图片转沉金露铜 PCB 挂件（可直接下单）。

用法：
  python -m gild <图片路径|URL> [--outline rect|contour] [--width-mm 50]
  python -m gild <正面图> <背面图>                # 两张图 = 正反双面图案
  python -m gild <图片> --preview-only            # 只出预览，不碰 EDA
  python -m gild <图片> --auto-out                # 自动 D 盘目录名

背面默认不做：只给一张图时背面是空阻焊（不自动镜像复制）。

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

# 目录已随包更名（image2pcb -> gild）；旧变量与旧目录名保留兜底，
# 避免别人机器上还留着 IMAGE2PCB_DEPS 的脚本一夜失效。
_DEPS = (os.environ.get("GILD_DEPS") or os.environ.get("IMAGE2PCB_DEPS")
         or "D:/ai_work/deps/gild")
if os.path.isdir(_DEPS) and _DEPS not in sys.path:
    sys.path.insert(0, _DEPS)
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from gild.geometry import (  # noqa: E402
    DEFAULT_CORNER_RADIUS_MM, DEFAULT_HOLE_DIA_MM, DEFAULT_MARGIN_MM,
    parse_hole, parse_slot,
)
from gild.preprocess import PreprocessSpec, preprocess  # noqa: E402
from gild.verify import verify_to_text  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gild", description="图片生成可下单的沉金露铜 PCB 挂件")
    p.add_argument("source", nargs="?", help="本地图片路径或 http(s) URL（正面）")
    p.add_argument("back_source", nargs="?",
                   help="可选的第二张图：背面图案。不给则背面空着（只做正面）")
    p.add_argument("--style", default="enig", choices=["enig"], help="工艺风格（目前仅沉金露铜）")
    p.add_argument("--outline", default="rect", choices=["rect", "contour"],
                   help="板框：rect=矩形；contour=沿画稿外形（徽章/立绘更适合）")
    p.add_argument("--width-mm", type=float, default=50.0, help="目标尺寸（默认按长边，见 --scale-mode）")
    p.add_argument("--scale-mode", default="long", choices=["long", "width"],
                   help="long=width-mm 指定长边；width=指定宽")
    p.add_argument("--margin-mm", type=float, default=DEFAULT_MARGIN_MM,
                   help=f"画稿到板边的距离（默认 {DEFAULT_MARGIN_MM}，铜到板边的最小余量）")
    p.add_argument("--hole-dia", type=float, default=DEFAULT_HOLE_DIA_MM,
                   help="自动孔的直径 mm（只在 --hanger-holes 生效时用）")
    p.add_argument("--hanger-holes", type=int, default=0, choices=[0, 1, 2],
                   help="额外自动加几个孔（默认 0：孔按理应从图里识别，不凭空生成）")
    p.add_argument("--no-hanger", action="store_true", help="不加任何孔（覆盖识别与手动）")
    p.add_argument("--hole", action="append", metavar="X,Y[,D]", default=None,
                   help="手动补孔，可重复，与图里识别到的孔合并。坐标是画稿 mm"
                        "（原点左上、Y 向下，负 Y = 画稿上方）；也支持百分比如 50%%,8%%,2.4")
    p.add_argument("--holes-from-image", default="auto", choices=["auto", "off"],
                   help="auto=识别图里被图案包围的圆孔（默认）；off=不识别")
    p.add_argument("--no-image-holes", dest="holes_from_image", action="store_const",
                   const="off", help="同 --holes-from-image off")
    p.add_argument("--hole-min-mm", type=float, default=1.0,
                   help="识别孔的最小等效直径，太小多是字笔画围出的洞")
    p.add_argument("--hole-max-mm", type=float, default=8.0,
                   help="识别孔的最大等效直径，更大多半是留白被边框围住")
    p.add_argument("--hole-roundness", type=float, default=0.55,
                   help="识别孔的圆度下限（4πA/P²，圆≈1）；装饰异形镂空会被筛掉")
    p.add_argument("--hole-fit-mm", type=float, default=0.2,
                   help="钻孔直径比图中空腔小多少；0=做满空腔（贴铜环，钻孔公差会啃铜）")
    p.add_argument("--back", default="none",
                   help="背面图案（默认 none = 背面空着）：none / mirror（把正面镜像过去）/ "
                        "一张背图路径或 URL。给了第二张位置参数时不用再写这个")
    p.add_argument("--min-feature-mm", type=float, default=0.12,
                   help="最小铜特征宽度（低于板厂工艺下限的线会被过滤）")
    p.add_argument("--threshold", type=int, default=128,
                   help="固定灰度阈值（--threshold-method fixed 时生效）")
    p.add_argument("--threshold-method", default="auto",
                   choices=["auto", "otsu", "triangle", "isodata", "fixed"],
                   help="灰度分色阈值：auto=按直方图自动挑；otsu=双峰最稳；"
                        "triangle=前景占比小的稀疏线稿更好；isodata=迭代均值，抗噪；fixed=用 --threshold")
    p.add_argument("--try-all", action="store_true",
                   help="三种自适应阈值各出一版小样并拼成 try_all.png（不落 EDA），便于对比选参数")
    p.add_argument("--variants", nargs="?", type=int, const=4, default=0, metavar="N",
                   help="出 N 版（默认 4）不同策略的**完整效果图**并排对比：块面/描边/细节/干净。"
                        "每版都含板框、挂孔、丝印、沉金比例，不落 EDA")
    p.add_argument("--pick", type=int, default=0, metavar="N",
                   help="选定第 N 版落 EDA（配合 --from 指向上次输出目录，复用已算好的结果，不重跑）")
    p.add_argument("--from", dest="from_dir", default="",
                   help="--pick 时读哪个目录（上次 --variants 的输出目录；不给则用本次 --out）")
    p.add_argument("--allow-over-gold", action="store_true",
                   help="--pick 的版本沉金超上限时仍然出板（会失去免费沉金券）")
    p.add_argument("--stroke-mode", default="off", choices=["off", "overlay", "only"],
                   help="描边沉金：off=块面（默认）；overlay=块面+线稿；"
                        "only=只留线稿（精细图/大面积填色图的推荐做法）")
    p.add_argument("--stroke-source", default="auto", choices=["auto", "canny", "band"],
                   help="描边来源：auto=only 用 band、overlay 用 canny（推荐）；"
                        "canny=抓原图边缘；band=把已有掩膜压成等宽环")
    p.add_argument("--stroke-width", type=int, default=0,
                   help="描边线宽（像素），默认按 --min-feature-mm 换算")
    p.add_argument("--stroke-low", type=int, default=0, help="Canny 弱阈值，默认自动")
    p.add_argument("--stroke-high", type=int, default=0, help="Canny 强阈值，默认自动")
    p.add_argument("--colorize", default="off",
                   help="三色分层：off=只做金色的单色沉金；tri=按亮度分 金/白丝印/黑底；"
                        "也可自定义映射 \"dark=gold,mid=silk,light=black\"（浅色变金就写 light=gold）")
    p.add_argument("--color-mode", default="auto",
                   choices=["auto", "gray", "hue", "alpha", "solid"],
                   help="auto=自动；hue=按金色色相；gray=按明暗；alpha=用透明通道；solid=主体剪影沉金")
    p.add_argument("--gold-hue", type=int, default=-1, help="金色色相中心，默认自动")
    p.add_argument("--gold-hue-tol", type=int, default=22,
                   help="色相容差（默认 22；过大会把红色也算成金色）")
    p.add_argument("--invert", action="store_true", help="反转露铜区域")
    p.add_argument("--no-despeckle", action="store_true", help="关闭去噪")
    p.add_argument("--simplify", type=float, default=1.0, help="轮廓简化容差（像素）")
    p.add_argument("--outline-file", default="",
                   help="素材自带板框（JSON：[[x,y],...] 或 {\"points\":...}，"
                        "取值为画稿内的归一化坐标 0~1，左上为原点、Y 向下）。"
                        "给了它就不再从图案取形")
    p.add_argument("--hole-slit-mm", type=float, default=0.20,
                   help="铜层封闭空腔的开缝宽度（mm）。EDA 只吃简单多边形，"
                        "不开缝的孔会被填成实心块；0 = 退回 keyhole 旧行为")
    p.add_argument("--outline-simplify-mm", type=float, default=0.20,
                   help="异形板框简化容差（mm，默认 0.20）。按毫米给才能让板框点数"
                        "与板子尺寸挂钩，而不是随图片分辨率暴涨")
    p.add_argument("--min-neck-mm", type=float, default=0.5,
                   help="板体最窄处下限（mm，默认 0.5）；低于此值会在锣边/拿取时断裂")
    p.add_argument("--mill-dia-mm", type=float, default=2.0,
                   help="异形板锣刀直径（mm，默认 2.0）；凹口窄于此值会被铣成圆角")
    p.add_argument("--corner-radius", type=float, default=DEFAULT_CORNER_RADIUS_MM,
                   help="板框圆角半径 mm（默认 2.5；实拍成品四角都是 R2~3，尖角扎手易崩边）。"
                        "0 = 直角")
    p.add_argument("--hanger-slot", metavar="LENxWIDE[:v]", default=None,
                   help="顶部居中长椭圆挂槽，如 26x4（:v 竖放）。比圆孔好穿绳，"
                        "槽壁距板边固定 0.8mm，板框会自动加高兜住")
    p.add_argument("--no-crop", action="store_true", help="不自动裁到画稿内容")
    p.add_argument("--bg", default="auto", choices=["auto", "none"], help="自动抠背景")
    p.add_argument("--gold-max-ratio", type=float, default=0.20,
                   help="沉金面积上限（占整板面积，默认 0.20 = 嘉立创免费券硬约束）")
    p.add_argument("--no-auto-downgrade", action="store_true",
                   help="超 20%% 时不自动改描边，只警告")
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
    # --pick 复用的是已落盘的产物，原始图路径只用于记录，不必再传一次
    if not args.source and not args.pick:
        print("错误：缺少图片路径或 URL", file=sys.stderr)
        return 2

    # 背面：给了第二张图就用它；两张图只给一张时背面留空（默认不做镜像复制）
    back_src = (args.back or "none").strip()
    if args.back_source:
        if back_src not in ("", "none"):
            print("错误：背面图给了两次（第二个位置参数 + --back），只保留一个",
                  file=sys.stderr)
            return 2
        back_src = args.back_source

    stem = _stem(args.source) if args.source else ""
    if args.out:
        out = Path(args.out).expanduser()
    else:
        out = Path("D:/ai_work/out") / f"i2p_{stem}_{time.strftime('%Y%m%d_%H%M')}"
    if str(out).lower().startswith("c:"):
        print("错误：输出目录必须在 D 盘", file=sys.stderr)
        return 2

    outline_poly = None
    if args.outline_file:
        import json
        raw = json.loads(Path(args.outline_file).read_text(encoding="utf-8"))
        outline_poly = raw.get("points") if isinstance(raw, dict) else raw
        if not outline_poly or len(outline_poly) < 3:
            print("错误：--outline-file 里不足 3 个点", file=sys.stderr)
            return 2

    no_holes = bool(args.no_hanger)
    spec = PreprocessSpec(
        source=args.source,
        style=args.style,
        outline=args.outline,
        width_mm=args.width_mm,
        scale_mode=args.scale_mode,
        margin_mm=args.margin_mm,
        hole_dia_mm=args.hole_dia,
        hanger_holes=0 if no_holes else args.hanger_holes,
        hanger=(not no_holes) and args.hanger_holes > 0,
        holes_from_image="off" if no_holes else args.holes_from_image,
        hole_min_mm=args.hole_min_mm,
        hole_max_mm=args.hole_max_mm,
        hole_roundness=args.hole_roundness,
        hole_fit_mm=args.hole_fit_mm,
        holes=None if no_holes else (
            [parse_hole(h, args.hole_dia) for h in args.hole] if args.hole else None),
        back=back_src,
        gold_max_ratio=args.gold_max_ratio,
        auto_downgrade=not args.no_auto_downgrade,
        min_feature_mm=args.min_feature_mm,
        threshold=args.threshold,
        threshold_method=args.threshold_method,
        stroke_mode=args.stroke_mode,
        stroke_source=args.stroke_source,
        stroke_width_px=args.stroke_width,
        stroke_low=args.stroke_low,
        stroke_high=args.stroke_high,
        colorize=args.colorize,
        color_mode=args.color_mode,
        gold_hue=args.gold_hue,
        gold_hue_tol=args.gold_hue_tol,
        invert=args.invert,
        despeckle=not args.no_despeckle,
        simplify=args.simplify,
        hole_slit_mm=args.hole_slit_mm,
        outline_poly=outline_poly,
        outline_simplify_mm=args.outline_simplify_mm,
        min_neck_mm=args.min_neck_mm,
        mill_dia_mm=args.mill_dia_mm,
        auto_crop=not args.no_crop,
        bg=args.bg,
        corner_radius_mm=args.corner_radius,
        hanger_slot=(lambda s: (s.w, s.h, s.rot) if s else None)(
            parse_slot(args.hanger_slot) if args.hanger_slot else None),
    )

    if args.try_all:
        from gild.preprocess import try_all_thresholds
        tm = try_all_thresholds(spec, out)
        print("[0/3] 阈值对比：")
        for k, v in (tm.get("variants") or {}).items():
            flag = "  超20%" if v.get("over_limit") else ""
            print(f"      {k:<9} t={v['threshold']:>3}  沉金 {v['gold_ratio'] * 100:>5.1f}%"
                  f"  细线丢弃 {v['thin_removed_ratio'] * 100:>4.1f}%{flag}")
        print(f"      对比图：{tm.get('image')}")
        print(f"      推荐：--threshold-method {tm.get('chosen') or 'otsu'}")

    if args.variants:
        from gild.variants import run_variants
        vm = run_variants(spec, out, args.variants)
        print("[0/3] 多版对比（每版都是完整效果图）：")
        for it in vm.get("variants") or []:
            if it.get("error"):
                print(f"      v{it['index']} {it['name']:<3} 失败：{it['error']}")
                continue
            flag = ""
            if it.get("over_limit"):
                flag = f"  超上限 {it['over_by'] * 100:.1f} 个点"
            print(f"      v{it['index']} {it['name']:<3} 沉金 {it['gold_ratio'] * 100:>5.1f}%"
                  f"  形状 {it['shapes']:>4}{flag}")
        print(f"      对比图：{vm.get('image')}")
        print(f"      推荐：v{vm.get('recommend')}")
        if not args.pick:
            print(f"      定版：--pick <编号> --from {out}")
            print("仅对比模式，未落 EDA。")
            return 0

    if args.pick:
        from gild.variants import (FrozenParam, GoldOverLimit, frozen_args_in,
                                        pick as pick_variant)
        src = Path(args.from_dir).expanduser() if args.from_dir else out
        try:
            result = pick_variant(src, args.pick, out, allow_over=args.allow_over_gold,
                                  given_args=frozen_args_in(sys.argv[1:]), incoming=spec)
        except FileNotFoundError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            print("先跑一次 --variants 生成可选版本。", file=sys.stderr)
            return 2
        except FrozenParam as exc:
            print(f"错误：{exc}", file=sys.stderr)
            print("  挂孔、挂槽、尺寸、板框、分色方式都在预处理阶段就写进产物了，"
                  "定版只是复用那份结果。", file=sys.stderr)
            print("  ① 要改这些：把它们加到 --variants 那次命令上，重出一组再 --pick", file=sys.stderr)
            print("  ② 不改：去掉这些参数，直接按该版出板", file=sys.stderr)
            return 2
        except GoldOverLimit as exc:
            print(f"错误：{exc}", file=sys.stderr)
            print(f"  这一版没做降级，直接出板要按实际沉金面积付费。三个选择：", file=sys.stderr)
            print(f"  ① 加板边距：--margin-mm {exc.margin_mm:.1f} 起（估算值，异形板要试一次；"
                  f"板变大、图案不变，比例降下来）", file=sys.stderr)
            print(f"  ② 换一版：--pick <不超限的编号>（对比图里标了数值）", file=sys.stderr)
            print(f"  ③ 强行出：加 --allow-over-gold（失去免费沉金券）", file=sys.stderr)
            return 2
        print(f"[1/3] 复用第 {args.pick} 版预处理结果（未重算分色）")
        # 工程名沿用原始图名，别让选版产物都叫 image
        stem = stem or _stem(result.spec.get("source") or "image")
    else:
        result = preprocess(spec, out)
    board = result.board or {}
    back_n = int(result.spec.get("back_shapes") or 0)
    print(f"[1/3] 预处理完成：画稿 {result.width_mm} x {result.height_mm} mm，"
          f"板子 {board.get('board_w')} x {board.get('board_h')} mm，"
          f"形状 {result.contours} 个，孔 {len(board.get('hole_positions') or [])} 个")
    print(f"      沉金面积：正面 {float(result.spec.get('gold_ratio') or 0) * 100:.1f}%"
          + (f" + 背面 {float(result.spec.get('back_gold_ratio') or 0) * 100:.1f}%"
             f" = {float(result.spec.get('gold_ratio_total') or 0) * 100:.1f}%" if back_n else "")
          + f"（上限 {args.gold_max_ratio * 100:.0f}%）")
    if back_n:
        print(f"      背面：{back_n} 个形状（模式 {result.spec.get('back_mode')}）")
    silk_n = int(result.spec.get("silk_shapes") or 0)
    if silk_n:
        print(f"      丝印层：{silk_n} 个形状（Top/Bottom Silkscreen）")
    for w in result.warnings:
        print(f"      ! {w}")
    print(f"      预览：{result.files['preview']}")

    if args.preview_only:
        print("仅预处理模式，未调用 EDA。")
        return 0

    print("[2/3] 正在调用 EDA 生成 PCB…")
    from gild.eda import generate
    report = generate(result, out, stem=stem)
    imgs = report.get("images", {})
    bk = report.get("backImages") or {}
    print(f"      工程：{report.get('projectUuid', '?')}")
    print(f"      落图：正面 铜 {imgs.get('copper', 0)} / 阻焊 {imgs.get('mask', 0)}（{imgs.get('batches', 0)} 批）"
          + (f"；背面 铜 {bk.get('copper', 0)} / 阻焊 {bk.get('mask', 0)}（{bk.get('batches', 0)} 批）"
             if bk else "")
          + f"；挂孔 {(report.get('hanger') or {}).get('created', 0)}")
    sk = report.get("silkImages") or {}
    if sk:
        bsk = report.get("backSilkImages") or {}
        print(f"      丝印：正面 {sk.get('count', 0)} / 背面 {bsk.get('count', 0)}")

    vrep = report.get("verify") or {}
    print(verify_to_text(vrep))
    print(f"      报告：{out / 'eda_report.json'}")

    delivered = None
    if not args.no_deliver:
        from gild.deliver import build_deliverable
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

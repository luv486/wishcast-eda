"""多版对比 + 定版：一次出几套策略的完整效果图，用户看完选一版落 EDA。

和 try_all_thresholds 的分工：

- try_all_thresholds 只跑"灰度分色 -> 裁内容 -> 最小线宽"，几秒出小样，看的是阈值。
- 这里每一版都跑完整 preprocess（板框、挂孔、丝印、沉金预算、降级），
  出的图就是下单效果图。用户说"这版不像"极少是阈值差一档，
  多数是块面/描边/细节密度差一个策略，光给阈值对比他判断不了。

定版靠目录还原，不重算：preprocess.json 里已经存了 PreprocessResult 的全部字段，
--pick 直接把那版的产物复制到最终目录再落 EDA，省掉 6~8 分钟的三色分层。
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .preprocess import PreprocessResult, PreprocessSpec, preprocess

# 四套差异必须落在"看得见的策略"上，不是阈值微调。
# 每套只覆盖分色之后的形态参数，其余（尺寸/孔/板框/分色方式/背面/预算）沿用用户给的。
VARIANT_PRESETS: list[tuple[str, str, str, dict]] = [
    ("flat", "块面", "完整块面，观感最饱满（等同于默认）",
     dict(stroke_mode="off", simplify=1.0)),
    ("stroke", "描边", "只留线稿，沉金最省、细节最锐",
     dict(stroke_mode="only", simplify=1.0)),
    ("fine", "细节", "少简化、保住细小笔画，形状数最多",
     dict(stroke_mode="off", simplify=0.35)),
    ("clean", "干净", "多简化、去碎块，轮廓干净但小字会掉",
     dict(stroke_mode="off", simplify=1.8, min_feature_mm=0.18)),
]

_MAX_VARIANTS = len(VARIANT_PRESETS)

# 这些参数在预处理阶段就固化进产物（掩膜、板框、孔位、调色），--pick 复用旧产物时
# 再传一遍不会生效。最容易踩的是"选好版顺手加个挂孔"，结果挂孔静默消失——
# 打印出来的孔数还是旧值，用户不看数字就以为加上了。
FROZEN_ARGS: dict[str, str] = {
    "width-mm": "width_mm", "scale-mode": "scale_mode", "margin-mm": "margin_mm",
    "hanger-holes": "hanger_holes", "hanger-slot": "hanger_slot",
    "hole": "holes", "hole-dia": "hole_dia_mm",
    "holes-from-image": "holes_from_image", "no-image-holes": "holes_from_image",
    "hole-min-mm": "hole_min_mm", "hole-max-mm": "hole_max_mm",
    "hole-roundness": "hole_roundness", "hole-fit-mm": "hole_fit_mm",
    "hole-slit-mm": "hole_slit_mm",
    "outline": "outline", "outline-file": "outline_poly",
    "outline-simplify-mm": "outline_simplify_mm", "corner-radius": "corner_radius_mm",
    "min-neck-mm": "min_neck_mm", "mill-dia-mm": "mill_dia_mm",
    "back": "back", "colorize": "colorize", "color-mode": "color_mode",
    "gold-hue": "gold_hue", "gold-hue-tol": "gold_hue_tol",
    "threshold": "threshold", "threshold-method": "threshold_method",
    "stroke-mode": "stroke_mode", "stroke-source": "stroke_source",
    "stroke-width": "stroke_width_px", "stroke-low": "stroke_low",
    "stroke-high": "stroke_high", "simplify": "simplify",
    "min-feature-mm": "min_feature_mm", "gold-max-ratio": "gold_max_ratio",
    "invert": "invert", "no-despeckle": "despeckle", "no-crop": "auto_crop",
    "bg": "bg",
}


def frozen_args_in(argv: list[str]) -> list[str]:
    """从原始 argv 里挑出"会被静默忽略"的选项名（保持出现顺序、去重）。

    只认 `--opt` 和 `--opt=value` 两种写法；值本身可能是 `-` 开头或纯数字，一律不解析。
    """
    hit = []
    for tok in argv:
        if not tok.startswith("--"):
            continue
        name = tok.split("=", 1)[0][2:]
        if name in FROZEN_ARGS and tok.split("=", 1)[0] not in hit:
            hit.append(tok.split("=", 1)[0])
    return hit

# 定版时要从变体目录搬到最终目录的文件。顺序无关，缺了会跳过。
_CARRY = [
    "source.png", "mask.png", "outline.svg", "preview.png",
    "keyholes.json", "board.json",
    "back_keyholes.json", "back_mask.png",
    "silk_keyholes.json", "silk_mask.png",
    "back_silk_keyholes.json", "back_silk_mask.png",
]


def build_variants(spec: PreprocessSpec, count: int | None = None
                   ) -> list[tuple[str, str, str, PreprocessSpec]]:
    """按预设派生 N 套 spec。

    对比阶段强制关掉 auto_downgrade：降级会把"块面 21%"偷偷变成"描边 11%"，
    四版里两版撞成同一张图，用户既看不出差异，也看不到自己只超了一个点。
    降级该发生在定版时（见 pick），那时候才知道用户到底要哪一版。
    """
    n = count if count and 0 < count <= _MAX_VARIANTS else _MAX_VARIANTS
    out = []
    for key, name, hint, ov in VARIANT_PRESETS[:n]:
        out.append((key, name, hint, replace(spec, auto_downgrade=False, **ov)))
    return out


def _font(size: int):
    """优先系统中文字体；拿不到就退回 PIL 默认字体（此时标签改用英文 key）。"""
    for p in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf",
              "C:/Windows/Fonts/simsun.ttc"):
        if Path(p).is_file():
            try:
                return ImageFont.truetype(p, size), True
            except OSError:
                continue
    try:
        return ImageFont.load_default(), False
    except Exception:
        return None, False


def _summary(it: dict) -> tuple[str, tuple]:
    """一格的两行说明，外加提示色。降级/超限是要让用户看见的事实。"""
    if it.get("error"):
        return f"失败：{it['error']}"[:30], (236, 140, 120)
    pct = it["gold_ratio"] * 100
    total = it.get("gold_ratio_total") or 0.0
    if it.get("back_shapes") and abs(total - it["gold_ratio"]) > 0.001:
        gold = f"沉金 {pct:.1f}%+背 {total * 100 - pct:.1f}%"
    else:
        gold = f"沉金 {pct:.1f}%"
    s = f"{gold} · {it['shapes']} 形状"
    if it.get("over_limit"):
        return f"{s} · 超 {it['over_by'] * 100:.1f} 个点", (236, 160, 100)
    return s, (150, 200, 160)


def _compose(items: list[dict], path: Path) -> None:
    pad, cell_w, img_h, head = 14, 460, 380, 56
    cols = 2 if len(items) > 2 else max(1, len(items))
    rows = (len(items) + cols - 1) // cols
    W = cell_w * cols + pad * (cols + 1)
    H = (img_h + head) * rows + pad * (rows + 1)
    canvas = Image.new("RGB", (W, H), (40, 40, 44))
    d = ImageDraw.Draw(canvas)
    f1, cjk = _font(19)
    f2, _ = _font(14)

    for i, it in enumerate(items):
        cx = pad + (i % cols) * (cell_w + pad)
        cy = pad + (i // cols) * (img_h + head + pad)
        d.rectangle([cx, cy, cx + cell_w, cy + img_h + head], fill=(56, 56, 62))
        title = (f"v{it['index']}  {it['name']}" if cjk
                 else f"v{it['index']}  {it['key']}")
        if f1 is not None:
            d.text((cx + 10, cy + 9), title, fill=(236, 236, 240), font=f1)
        line2, tone = _summary(it)
        if f2 is not None:
            d.text((cx + 10, cy + 34), line2, fill=tone, font=f2)
        pv_path = it.get("preview")
        if not pv_path or not Path(pv_path).is_file():
            continue
        pv = Image.open(pv_path).convert("RGB")
        k = min((cell_w - 16) / pv.width, (img_h - 12) / pv.height)
        pv = pv.resize((max(1, int(pv.width * k)), max(1, int(pv.height * k))),
                       Image.LANCZOS)
        canvas.paste(pv, (cx + (cell_w - pv.width) // 2,
                          cy + head + (img_h - pv.height) // 2))

    canvas.save(path)


def _recommend(items: list[dict]) -> int:
    """推荐一版：没出错、没超限、没降级，其中沉金比例最大（图案最完整）。

    都超限就退而求其次选比例最小的——那是唯一可能压进预算的一版。
    """
    alive = [i for i in items if not i.get("error")]
    if not alive:
        return 0
    clean = [i for i in alive if not i.get("over_limit")]
    pool = clean or alive
    key = (lambda i: i["gold_ratio"]) if clean else (lambda i: -i["gold_ratio"])
    return max(pool, key=key)["index"]


def run_variants(spec: PreprocessSpec, out_dir: str | Path, count: int | None = None
                 ) -> dict:
    """跑 N 版完整预处理，各入 variants/vN/，并拼一张对比图。"""
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    vs_dir = out / "variants"
    vs_dir.mkdir(parents=True, exist_ok=True)

    items: list[dict] = []
    for idx, (key, name, hint, vspec) in enumerate(build_variants(spec, count), 1):
        vdir = vs_dir / f"v{idx}"
        item = {"index": idx, "key": key, "name": name, "hint": hint,
                "dir": str(vdir), "gold_max": spec.gold_max_ratio}
        try:
            res = preprocess(vspec, vdir)
        except Exception as exc:  # 单版失败不该拖垮整组
            item["error"] = f"{type(exc).__name__}: {exc}"
            items.append(item)
            continue
        s = res.spec
        total = float(s.get("gold_ratio_total") or 0.0)
        item.update({
            "preview": res.files.get("preview"),
            "gold_ratio": float(s.get("gold_ratio") or 0.0),
            "gold_ratio_total": total,
            "shapes": int(res.contours),
            "back_shapes": int(s.get("back_shapes") or 0),
            "silk_shapes": int(s.get("silk_shapes") or 0),
            "over_limit": total > spec.gold_max_ratio + 1e-9,
            "over_by": max(0.0, total - spec.gold_max_ratio),
            "warnings": list(res.warnings),
        })
        items.append(item)

    best = _recommend(items)
    img_path = out / "variants.png"
    _compose(items, img_path)

    report = {"source": spec.source, "recommend": best, "image": str(img_path),
              "variants": items}
    (out / "variants.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def load_result(vdir: str | Path) -> PreprocessResult:
    """从一版预处理目录还原 PreprocessResult，跳过重算。

    preprocess.json 存了全部字段（含 files 与 board），所以落 EDA 不需要再跑分色。
    """
    d = Path(vdir).expanduser()
    pj = d / "preprocess.json"
    if not pj.is_file():
        raise FileNotFoundError(f"该版没有预处理结果：{pj}")
    data = json.loads(pj.read_text(encoding="utf-8"))
    files = {k: v for k, v in (data.get("files") or {}).items() if isinstance(v, str)}
    return PreprocessResult(
        spec=data["spec"],
        width_mm=data["width_mm"], height_mm=data["height_mm"],
        image_w=data["image_w"], image_h=data["image_h"],
        mask_width=data["mask_width"], mask_height=data["mask_height"],
        gold_area_px=data["gold_area_px"], total_area_px=data["total_area_px"],
        contours=data["contours"], files=files,
        warnings=list(data.get("warnings") or []),
        board=data.get("board"),
    )


class GoldOverLimit(Exception):
    """定版时沉金超上限。对比阶段不降级，所以这里必须显式拦一次。"""

    def __init__(self, index: int, ratio: float, limit: float, margin_mm: float):
        self.index, self.ratio, self.limit, self.margin_mm = index, ratio, limit, margin_mm
        super().__init__(
            f"第 {index} 版沉金 {ratio * 100:.1f}%，超上限 {limit * 100:.0f}%"
            f"（超 {ratio * 100 - limit * 100:.1f} 个点）")


def estimate_margin(result: PreprocessResult) -> float:
    """估算要压进上限需要多大的板边距。

    等比例放大图片没用：图案和板一起变大，比例几乎不变（这也是很多人第一反应
    "做小一点"却压不下来的原因）。真正能降比例的是加边距——板变大、图案不变。
    """
    s = result.spec
    limit = float(s.get("gold_max_ratio") or 0.20)
    gold = float(s.get("gold_area_mm2") or 0.0)
    total = float(s.get("gold_ratio_total") or s.get("gold_ratio") or 0.0)
    if not gold or total <= 0 or total <= limit:
        return float(s.get("margin_mm") or 2.0)
    bw = float((result.board or {}).get("board_w") or 0)
    bh = float((result.board or {}).get("board_h") or 0)
    if bw <= 0 or bh <= 0:
        return float(s.get("margin_mm") or 2.0)
    need = gold / limit                       # 需要的板总面积
    k = (need / (bw * bh)) ** 0.5             # 边长放大倍数
    cur = float(s.get("margin_mm") or 2.0)
    # 外接矩形按比例放大，多出来的半宽折算成额外边距
    return round(cur + (bw * k - bw) / 2, 1)


class FrozenParam(Exception):
    """定版时传了已经固化进产物的参数。这类参数在 --pick 阶段不可能生效。"""

    def __init__(self, index: int, opts: list[str]):
        self.index = index
        self.opts = list(opts)
        super().__init__(
            f"第 {index} 版产物已固化，这些参数现在传不会生效：{' '.join(opts)}")


def _same_value(a, b) -> bool:
    """比参数值：容忍 50 与 50.0、tuple 与 list。"""
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        pass
    try:
        return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    except TypeError:
        return str(a) == str(b)


def pick(variants_dir: str | Path, index: int, out_dir: str | Path,
         allow_over: bool = False, given_args: list[str] | None = None,
         incoming: PreprocessSpec | None = None
         ) -> PreprocessResult:
    """选定第 index 版：产物搬到最终目录，返回可交给 eda.generate 的 result。

    超上限默认拦下来：对比阶段一版都没降级，直接落 EDA 就等于悄悄做了一块
    要付沉金钱的板。要硬出得显式 allow_over。

    given_args 是本次命令行里出现过的选项名（见 frozen_args_in）。命中 FROZEN_ARGS
    且值与该版不同就报错，而不是静默按旧产物出板——"加了挂槽却没挂槽"这种错，
    成品出来才发现。值相同则放行：用户常把 --variants 那条命令原样改成 --pick。
    incoming 为空时无法比值，按"只要传了就拦"处理（保守）。
    """
    vs = Path(variants_dir).expanduser()
    out = Path(out_dir).expanduser()
    vdir = vs / "variants" / f"v{index}"
    if not vdir.is_dir():
        # 允许直接把 --from 指向 variants 目录本身
        alt = vs / f"v{index}"
        if not alt.is_dir():
            raise FileNotFoundError(f"找不到第 {index} 版：{vdir}")
        vdir = alt

    result = load_result(vdir)
    saved = result.spec or {}

    # 先拦参数冲突，再建目录搬文件：搬完才报错会留下一个半成品目录，用户分不清能不能用
    bad = []
    for a in (given_args or []):
        field_name = FROZEN_ARGS.get(a[2:])
        if not field_name:
            continue
        if incoming is None or not _same_value(getattr(incoming, field_name, None),
                                              saved.get(field_name)):
            bad.append(a)
    if bad:
        raise FrozenParam(index, bad)

    out.mkdir(parents=True, exist_ok=True)
    limit = float(result.spec.get("gold_max_ratio") or 0.20)
    total = float(result.spec.get("gold_ratio_total")
                  or result.spec.get("gold_ratio") or 0.0)
    if total > limit + 1e-9 and not allow_over:
        raise GoldOverLimit(index, total, limit, estimate_margin(result))

    for name in _CARRY:
        src = vdir / name
        if src.is_file():
            shutil.copy2(src, out / name)

    # files 全部改指最终目录，交付清单和自检才不会指到 variants/ 里
    for key, p in list(result.files.items()):
        tail = Path(p).name
        if (out / tail).is_file():
            result.files[key] = str(out / tail)
    result.spec["picked_variant"] = index
    if total > limit + 1e-9:
        result.warnings.append(
            f"沉金 {total * 100:.1f}% 超出免费券上限 {limit * 100:.0f}%（已按 --allow-over-gold 放行）")
    return result

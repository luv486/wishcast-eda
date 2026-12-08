"""三色分层：金（沉金露铜）/ 白（丝印）/ 黑（阻焊底色，不画图元）。

为什么要有：
  纯二值化把图压成"金 or 底"两态。真实插画里浅色高光、白色文字这些
  本该走丝印的部分，二值化后要么变金（整块糊），要么消失。社区两个方案
  都指向同一件事：pcbforge 用 AI 把图重绘成"金/白/黑"三色，fyy88 的
  「图片转 PCB」按亮度分四层。这里用纯本地规则做三层，不需要模型。

分层规则（亮度升序）：
  dark  -> gold   铜层 + 阻焊开窗，沉金后是金色
  mid   -> silk   顶层丝印（白色油墨）
  light -> black  阻焊底色，不落任何图元

关键设计：面积最大的那一档强制当背景（black）。否则"白底黑线"的线稿
会让整片白底变成丝印，板子直接变成一块白板。
"""

from __future__ import annotations

from PIL import Image, ImageChops, ImageFilter, ImageOps


def _tile(pixels: list[int], bins: int = 32) -> list[int]:
    """把 256 桶压成 bins 桶，用于快速估分位。"""
    per = 256 // bins
    out = [0] * bins
    for i, c in enumerate(pixels):
        out[min(bins - 1, i // per)] += c
    return out


def distinct_levels(gray: Image.Image, min_share: float = 0.005,
                    inside: Image.Image | None = None) -> int:
    """数一数这幅图有几个"有效明暗电平"。

    纯黑白线稿只有 2 级；等面积三分必然把其中一档切成空集，
    再被 forced_black 一judge，金色区就整块没了。
    所以先数电平，再决定分几档。

    inside：只统计"板内"像素。异形板把板外压成黑之后，板外那片 0 会
    造出一个假电平峰，把 2 档图硬生生撑成 3 档，金色被切进丝印。
    """
    hist = gray.histogram(inside) if inside is not None else gray.histogram()
    hist = list(hist)[:256]
    total = sum(hist) or 1
    runs = 0
    prev = False
    for c in hist:
        nz = c > total * min_share
        if nz and not prev:
            runs += 1
        prev = nz
    return max(1, runs)


def _cluster_centers(hist: list[int], k: int) -> list[float]:
    """1D k-means：找出真实存在的 k 个明暗电平。

    不能按等面积分位切：背景常占 70% 以上，两个分位点会落在同一个 bin 上，
    切出来的第一段把整张图包进去，后两段全空。
    """
    total = sum(hist) or 1
    # 初始中心直接取"有效电平段"的中心：等面积分位在背景占多数时会全落在
    # 背景那个 bin 上，k-means 从这种初值出发根本分不出三档。
    runs: list[list[tuple[int, int]]] = []
    cur: list[tuple[int, int]] = []
    for v, c in enumerate(hist):
        if c > total * 0.005:
            cur.append((v, c))
        elif cur:
            runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    # 丢掉占比 <1% 的碎峰（抗锯齿边缘的小尖），它们会把中心拖到 0 附近
    runs = [r for r in runs if sum(c for _, c in r) >= total * 0.01] or runs

    def _center(run: list[tuple[int, int]]) -> float:
        w = sum(c for _, c in run) or 1
        return sum(v * c for v, c in run) / w

    if len(runs) >= k:
        # 电平多于档数：从最近的一对开始合并，直到剩 k 档。
        # 比"取面积最大的 k 个"稳：抗锯齿黑线附近的多个小峰不会挤掉白底那一档。
        items = [{"c": _center(r), "w": sum(c for _, c in r)} for r in runs]
        items.sort(key=lambda x: x["c"])
        while len(items) > k:
            i = min(range(len(items) - 1),
                    key=lambda j: items[j + 1]["c"] - items[j]["c"])
            a, b = items[i], items[i + 1]
            w = a["w"] + b["w"]
            merged = {"c": (a["c"] * a["w"] + b["c"] * b["w"]) / (w or 1), "w": w}
            items[i:i + 2] = [merged]
        centers = [it["c"] for it in items]
    elif runs:
        centers = sorted(_center(r) for r in runs)
    else:
        centers = [128.0] * k

    while len(centers) < k:
        centers.append(centers[-1])
    return centers


def _split_points(gray: Image.Image, levels: int = 3,
                  inside: Image.Image | None = None) -> list[int]:
    """切点 = 按面积的目标分位，但必须落在相邻两个电平中心之间。

    只取中点会翻车：图上最暗的碎峰和真正的黑色相差很远时，中点会切在
    没有像素的死区，第一档直接空掉（真实漫画页就是这样，金色区整空）。
    只取面积分位也不行：二电平图上分位会落到背景值上。两者夹一下才稳。
    """
    hist = list(gray.histogram(inside) if inside is not None else gray.histogram())[:256]
    centers = _cluster_centers(hist, levels)
    total = sum(hist) or 1
    cuts: list[int] = []
    for i in range(len(centers) - 1):
        target = total * (i + 1) / levels
        acc, t = 0, 255
        for v, c in enumerate(hist):
            acc += c
            if acc >= target:
                t = v
                break
        lo = int(round(centers[i])) + 1
        hi = int(round(centers[i + 1])) - 1
        if hi < lo:
            hi = lo
        cuts.append(min(max(t, lo), hi))
    for i in range(1, len(cuts)):
        if cuts[i] <= cuts[i - 1]:
            cuts[i] = min(255, cuts[i - 1] + 1)
    return cuts[: levels - 1]


def _auto_roles(gray: Image.Image, cuts: list[int],
                inside: Image.Image | None = None) -> dict[str, str]:
    """自动指派：背景那一档 -> black，离背景最远的一档 -> gold，其余 -> black。

    为什么不是"剩下的最大档当主体"：实拍成品（命运石之门挂件，免费沉金券做的）
    是"黑色描边 + 金色块面"两色，金落在人物亮面上、暗部留黑。
    旧规则挑"剩余最大档"时，立绘会挑到暗调（35%）当金，亮面反而判成白丝印，
    成品变成"白身 + 金色噪点"，和实拍效果差得很远。

    "离背景最远"这个判据同时管住两种图：
      * 黑底亮图：背景=暗档，最远=亮档 -> 亮部沉金（案例效果）
      * 白底黑线稿：背景=亮档，最远=暗档 -> 线条沉金（金线黑底）
    等距时取更亮的一侧（透明底图背景常被判在中档，此时亮面才是主体）。

    默认不再产出白丝印：白丝印只有当用户显式写 mapping（如
    "dark=gold,mid=silk,light=black"）时才启用——白丝印大面积压上去，
    观感会发灰，和"金+黑"的成品完全不是一回事。
    """
    from .threshold import border_mean

    keys = ["dark", "mid", "light"]
    b = border_mean(gray)
    bg = 0
    for i, c in enumerate(cuts):
        if b > c:
            bg = i + 1
    band_role = {keys[i]: "black" for i in [bg]}

    rest = [i for i in range(len(cuts) + 1) if i != bg]
    if rest:
        far = max(rest, key=lambda i: (abs(i - bg), i))
        band_role[keys[far]] = "gold"
    for i in range(len(cuts) + 1):
        band_role.setdefault(keys[i], "black")
    return band_role


def split(gray: Image.Image, mapping: str = "auto",
          levels: int = 3,
          inside: Image.Image | None = None
          ) -> tuple[dict[str, Image.Image], dict]:
    """把灰度图分成若干二值掩膜，返回 ({gold,silk,black}, info)。

    mapping 允许交换语义，例如把"浅色变金"：
      --colorize "dark=black,mid=silk,light=gold"

    inside：板内范围。异形板必须给：板外像素会污染分档统计（板外压黑
    后大片 0 造出假电平），也会把面积占比算错。
    """
    # 归一到实际电平数：二电平图只分两档，避免某档被切成空集
    levels = max(2, min(levels, distinct_levels(gray, inside=inside)))
    cuts = _split_points(gray, levels, inside=inside)
    bands: list[Image.Image] = []
    lo = 0
    for c in cuts + [255]:
        # 区间 [lo, c] -> 255；最后一段用 255 闭区间
        bw = gray.point(lambda v, _lo=lo, _c=c: 255 if _lo <= v <= _c else 0)
        bw = bw.convert("L")
        if inside is not None:
            # 板外不属于任何一档：不裁的话它会落进某一档（压黑后落进最暗档），
            # 让该档面积虚高、forced_black 判错。
            bw = ImageChops.multiply(bw, inside)
        bands.append(bw)
        lo = c + 1
    bands = bands[:levels]

    keys = ["dark", "mid", "light"]
    assign: dict[str, Image.Image] = {}
    for k, b in zip(keys, bands):
        assign[k] = b
    # 电平不足三档时补齐空档，保证 mapping 里的三个角色都有落点
    for k in keys:
        if k not in assign:
            assign[k] = Image.new("L", gray.size, 0)

    # 解析 mapping：显式 "dark=gold" 优先，否则按背景自动指派
    band_role: dict[str, str] = {}
    explicit = False
    for part in (mapping or "").split(","):
        if "=" in part:
            src, dst = part.split("=", 1)
            src, dst = src.strip().lower(), dst.strip().lower()
            if src in keys and dst in ("gold", "silk", "black"):
                band_role[src] = dst
                explicit = True
    if not band_role:
        band_role = _auto_roles(gray, cuts, inside=inside)
    for k in keys:
        band_role.setdefault(k, "black")   # 未指派的档不画，避免重复落图

    masks: dict[str, Image.Image] = {}
    for k, role in band_role.items():
        src_img = assign.get(k)
        if src_img is None:
            continue
        masks[role] = (ImageChops.lighter(masks[role], src_img)
                       if role in masks else src_img)
    for r in ("gold", "silk", "black"):
        masks.setdefault(r, Image.new("L", gray.size, 0))

    areas = {}
    for r, m in masks.items():
        areas[r] = sum(1 for v in m.getdata() if v == 255)
    total = max(1, gray.size[0] * gray.size[1])
    if inside is not None:
        # 分母也用板内面积：异形板板外占一大片，按全图画布算会把
        # "金占 10%" 报成 7%，forced_black 的 0.55 阈值也跟着偏。
        total = max(1, sum(1 for v in inside.getdata() if v))

    # 自动指派时若最大档被判成 gold/silk，强制改判为 black（防整板变金/变白）。
    # 用户显式写了 mapping 就不拦——那是他的明确意图。
    forced = None
    if areas and not explicit:
        biggest = max(areas, key=lambda r: areas[r])
        if biggest != "black" and areas[biggest] / total > 0.55:
            forced = biggest
            masks["black"] = masks.get("black", Image.new("L", gray.size, 0))
            masks["black"] = ImageChops.lighter(masks["black"], masks.pop(biggest))
            areas["black"] = sum(1 for v in masks["black"].getdata() if v == 255)
            areas.pop(biggest, None)
            masks[biggest] = Image.new("L", gray.size, 0)
            areas[biggest] = 0

    # gold 与 silk 不能重叠（同一像素既开窗又盖油墨，板厂会当作丝印压在金上）
    if "gold" in masks and "silk" in masks:
        overlap = ImageChops.multiply(masks["gold"], masks["silk"])
        if overlap.getbbox():
            masks["silk"] = ImageChops.subtract(masks["silk"], masks["gold"])
            areas["silk"] = sum(1 for v in masks["silk"].getdata() if v == 255)
            info_overlap = True
        else:
            info_overlap = False
    else:
        info_overlap = False

    info = {
        "cuts": cuts,
        "roles": dict(band_role),
        "areas": {r: round(a / total, 4) for r, a in areas.items()},
        "forced_black": forced,
        "gold_silk_overlap_fixed": info_overlap,
    }
    return masks, info


def denoise(mask: Image.Image, passes: int = 1) -> Image.Image:
    """三色分层的边缘容易出麻点，开运算一次。"""
    out = mask
    for _ in range(max(0, passes)):
        out = out.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(3))
    return out


def render(masks: dict[str, Image.Image], levels: int = 3) -> Image.Image:
    """快速效果图：金 / 白 / 深底三色合成，用于预览与人工核对。"""
    size = next(iter(masks.values())).size
    canvas = Image.new("RGB", size, (18, 18, 20))
    for role, color in (("gold", (212, 175, 55)), ("silk", (238, 238, 238))):
        m = masks.get(role)
        if m is not None:
            canvas.paste(Image.new("RGB", size, color), (0, 0), m)
    return canvas

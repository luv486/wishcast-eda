#!/usr/bin/env python3
"""板子客观度量 —— 路线1 的「尺子」。

用途：给一块已产出的板量 6 个客观数，用于
  1) 与自己历史运行比（同一需求跑多次，看浮动）；
  2) 与同族人工板比（路线2 的基线）。

设计原则：
  - 只从落盘产物算，不重新跑 EDA，不猜；
  - 每个数都能追到源文件（Gerber / DRL / eda_project.json）；
  - 算不出来就报 null 并写 why，绝不填一个像样的假数。

用法：
  python tools/measure_board.py out/decouple_v6
  python tools/measure_board.py out/decouple_v6 --baseline out/silk_v2
  python tools/measure_board.py out/decouple_v6 --json out/m.json
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import zipfile
from pathlib import Path

# ---------------------------------------------------------------- Gerber 解析

_COORD = re.compile(r"X(-?\d+)Y(-?\d+)D0?([123])")
_APERTURE_DEF = re.compile(r"%ADD(\d+)([A-Za-z]+),([\d.]+)")
_FORMAT = re.compile(r"%FSLAX(\d)(\d)Y\d\d\*%")
_UNIT_MM = "%MOMM*%"


def _gerber_metrics(text: str) -> dict:
    """返回 {trace_mm, arc_mm, arc_n, move_n, width_hist_mm, bbox_mm, unit}。

    坐标系按 %FSLAX{a}{b} 解析：整数 a 位、小数 b 位，value/10^b = 单位值。
    单位由 %MOMM% 判定；不是毫米就整体返回 unit 标记，调用方自行拒绝。
    """
    if _UNIT_MM not in text:
        return {"unit": "not_mm"}
    m = _FORMAT.search(text)
    div = 10 ** int(m.group(2)) if m else 1e5

    # 只有圆形光圈才是走线；矩形/椭圆（R/O）是焊盘，不能混进线宽直方图。
    ap = {int(n): float(v) for n, k, v in _APERTURE_DEF.findall(text) if k == "C"}
    ap_raw = {int(n): (k, float(v)) for n, k, v in _APERTURE_DEF.findall(text)}
    cur_ap = None
    x = y = 0.0
    mode = 1                      # 1=G01 线性, 2=G02 顺时针, 3=G03 逆时针
    trace = arc = 0.0
    region_len = 0.0              # 覆铜轮廓：不是走线，单独记
    arc_n = move_n = draw_n = region_n = 0
    in_region = False
    hist: dict[float, float] = {}
    xs: list[float] = []
    ys: list[float] = []
    r_mode = re.compile(r"^G0?([123])\*?$")

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("G04") or line.startswith("%"):
            continue
        if line.startswith("G36"):
            in_region = True
            region_n += 1
            continue
        if line.startswith("G37"):
            in_region = False
            continue
        gm = r_mode.match(line)
        if gm and len(line) <= 5:
            mode = int(gm.group(1))
            continue
        # 光圈选择实测写法是 `G54D11*`，不是裸 `D11*`——只认后者会全程取不到孔径，
        # 线宽直方图静默返回空。两个都认。
        sm = re.fullmatch(r"(?:G54)?D(\d+)\*?", line)
        if sm:
            d = int(sm.group(1))
            if d >= 10:
                cur_ap = d
            continue
        for sx, sy, op in _COORD.findall(line):
            nx, ny = int(sx) / div, int(sy) / div
            if op == "2":
                move_n += 1
                x, y = nx, ny
                xs.append(x)
                ys.append(y)
                continue
            if op == "1":
                draw_n += 1
                d = ((nx - x) ** 2 + (ny - y) ** 2) ** 0.5
                if in_region:
                    region_len += d
                elif mode == 1:
                    trace += d
                    w = ap.get(cur_ap or -1)
                    if w:
                        hist[w] = hist.get(w, 0.0) + d
                else:
                    arc_n += 1
                    arc += d     # 弦长近似，不计入走线总长
                x, y = nx, ny
                xs.append(x)
                ys.append(y)
                continue
            x, y = nx, ny
            xs.append(x)
            ys.append(y)

    bbox = None
    if xs and ys:
        bbox = [round(max(xs) - min(xs), 3), round(max(ys) - min(ys), 3)]
    return {
        "unit": "mm",
        "trace_mm": round(trace, 2),
        "arc_mm": round(arc, 2),
        "arc_n": arc_n,
        "draw_n": draw_n,
        "move_n": move_n,
        "region_mm": round(region_len, 2),
        "region_n": region_n,
        "width_hist": {f"{k:.4f}": round(v, 2) for k, v in sorted(hist.items())},
        "bbox_mm": bbox,
    }


def _drill_count(text: str) -> dict:
    """数钻孔：Txx 后每行 X..Y.. 是一个孔。"""
    holes: dict[str, int] = {}
    cur = None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        tm = re.fullmatch(r"T(\d+)C([\d.]+)", line)
        if tm:
            cur = f"T{int(tm.group(1)):02d}d{float(tm.group(2)):.3f}"
            continue
        if re.fullmatch(r"T(\d+)", line):
            cur = line
            continue
        if line[0] in "XY" and not line.startswith(("X0", "-")):
            if cur:
                holes[cur] = holes.get(cur, 0) + 1
    return {"total": sum(holes.values()), "by_tool": holes}


# ---------------------------------------------------------------- 主度量

def measure(out_dir: Path) -> dict:
    out_dir = Path(out_dir)
    res: dict = {"out_dir": str(out_dir), "metrics": {}, "source": {}, "why": {}}

    # JSON 是**可选**的补充：路线2 拿到的第三方工程只有制造文件，没有 eda_project.json。
    # 缺它不能让整次度量失败，只是相关指标记 null 并写 why。
    pj = out_dir / "eda_project.json"
    d: dict = {}
    if pj.exists():
        d = json.loads(pj.read_text(encoding="utf-8"))
        res["source"]["eda_project"] = str(pj)
        res["verdict"] = d.get("pcb_verdict")
        res["quality"] = d.get("pcb_quality")
    else:
        res["why"]["eda_project"] = "无 eda_project.json（第三方工程属正常，仅 JSON 指标缺）"

    M = res["metrics"]

    # --- Gerber 优先：第三方工程（路线2 的原料）根本没有 eda_project.json，
    # 所以板框/孔/走线一律先从制造文件取，JSON 只作交叉校验与补充。
    #
    # 口径警告（实测）：Gerber 的 G01 绘制 = 走线 **+ 覆铜填充线**。
    # decouple_v6 报 832.98mm，其中 512.18mm 是宽度 8mil（0.2032mm）的覆铜填充，
    # 真走线只有 305.94mm（由 .epru 数据模型侧核对）。所以：
    #   - trace_mm 只能做「同一导出流程」的相对比较，绝对不能跨板比绝对值
    #     （铺铜面积一变，这个数就变），更不能当成"走线是否冗余"的判据；
    #   - 要走线真值请用 tools/epru_measure.py（读 .epro2 数据模型）。
    caveats = []
    gz = out_dir / "manufacturing" / "gerber.zip"
    if not gz.exists():
        res["why"]["gerber"] = f"缺 {gz}"
        return res
    res["source"]["gerber_zip"] = str(gz)
    z = zipfile.ZipFile(gz)
    names = z.namelist()

    def grab(pred):
        for n in names:
            if pred(n):
                return n, z.read(n).decode("utf-8", "ignore")
        return None, None

    fn, txt = grab(lambda n: n.endswith(".GKO"))
    if txt:
        r = _gerber_metrics(txt)
        if r.get("bbox_mm"):
            M["outline_mm"] = r["bbox_mm"]
            M["outline_src"] = "GKO 板框层实测"
    lay = d.get("pcb_layout") or {}
    size = lay.get("sizeMm") or []
    if size:
        js = [float(v) for v in size]
        M["outline_json_mm"] = js
        if M.get("outline_mm"):
            M["outline_dev_mm"] = round(max(abs(js[0] - M["outline_mm"][0]),
                                            abs(js[1] - M["outline_mm"][1])), 3)
        else:
            M["outline_mm"] = js
            M["outline_src"] = "pcb_layout.sizeMm（无 GKO 可核）"
    if not M.get("outline_mm"):
        res["why"]["outline_mm"] = "GKO 与 sizeMm 都取不到"
    M["area_mm2"] = (round(M["outline_mm"][0] * M["outline_mm"][1], 1)
                    if M.get("outline_mm") else None)

    silk = d.get("pcb_silk") or {}
    M["components"] = silk.get("compN")
    M["silk_placed"] = silk.get("placed")
    M["silk_pin1"] = silk.get("pin1")

    wv = d.get("pcb_width_verify") or []
    rail = (d.get("pcb_width_classes") or {}).get("railNets") or []
    pw = []
    for item in wv:
        if item.get("net") in rail and item.get("widths"):
            pw.append(min(float(v) for v in item["widths"]))
    M["min_power_width_mil"] = round(min(pw), 2) if pw else None
    if not pw:
        res["why"]["min_power_width_mil"] = "无 railNet 实测线宽"
    M["width_classes"] = ((d.get("pcb_width_classes") or {}).get("classes"))
    if M["width_classes"] is None and wv:
        res["why"]["width_classes"] = "线宽分级未生效（走引擎默认）"

    dec = d.get("pcb_decoupling_chosen") or {}
    gaps = [p.get("padGapMil") for p in (dec.get("pairs") or [])
            if isinstance(p.get("padGapMil"), (int, float))]
    M["decouple_mil"] = gaps
    M["decouple_median_mil"] = round(statistics.median(gaps), 1) if gaps else None
    if not gaps:
        res["why"]["decouple_mil"] = "该产物无去耦重定位记录"

    total_trace = arc_total = region_total = 0.0
    hist_all: dict[str, float] = {}
    for pred, tag in ((lambda n: n.endswith(".GTL"), "top"),
                      (lambda n: n.endswith(".GBL"), "bottom")):
        fn, txt = grab(pred)
        if not txt:
            res["why"][f"layer_{tag}"] = f"包内无 {tag} 铜层"
            continue
        r = _gerber_metrics(txt)
        if r.get("unit") != "mm":
            res["why"][f"layer_{tag}"] = "非毫米坐标，未解析"
            continue
        res[f"layer_{tag}"] = {k: r[k] for k in
                               ("trace_mm", "arc_mm", "arc_n", "draw_n",
                                "region_mm", "region_n", "bbox_mm")}
        total_trace += r["trace_mm"]
        arc_total += r["arc_mm"]
        region_total += r["region_mm"]
        for w, ln in r["width_hist"].items():
            hist_all[w] = round(hist_all.get(w, 0.0) + ln, 2)
    M["trace_mm"] = round(total_trace, 2) if (total_trace or "layer_top" in res) else None
    M["arc_mm"] = round(arc_total, 2)
    M["pour_contour_mm"] = round(region_total, 2)
    M["width_hist_mm"] = dict(sorted(hist_all.items(), key=lambda kv: float(kv[0])))
    # 只用 Gerber 就能算的线宽指标：第三方人工板没有网名，靠这个才能与我们的板同口径比。
    # 圆孔径直径 = 走线宽度（%ADD..C,0.2032 → 0.2032mm = 8mil）。
    if hist_all:
        ws = [float(k) for k, v in hist_all.items() if v > 1.0]   # 忽略零星笔画
        if ws:
            M["min_trace_mil"] = round(min(ws) / 0.0254, 2)
            M["max_trace_mil"] = round(max(ws) / 0.0254, 2)

    via_by_tool: dict[str, int] = {}
    fn, txt = grab(lambda n: "Via" in n and n.endswith(".DRL"))
    if txt:
        dc = _drill_count(txt)
        M["via_count"] = dc["total"]
        via_by_tool = dc["by_tool"]
        res["via_by_tool"] = dc["by_tool"]
    else:
        res["why"]["via_count"] = "包内无 Via 钻孔文件"

    # 关键：EasyEDA 导出的 PTH 文件**包含过孔**（实测 T01/T02 计数与 Via 文件完全一致），
    # 直接拿总数当"通孔件孔数"会把过孔数一遍。按刀具逐个相减才是独立器件孔。
    fn, txt = grab(lambda n: "Via" not in n and n.endswith(".DRL"))
    if txt:
        dc = _drill_count(txt)
        only = {t: n - via_by_tool.get(t, 0) for t, n in dc["by_tool"].items()}
        only = {t: n for t, n in only.items() if n > 0}
        M["pth_count"] = sum(only.values())
        res["pth_by_tool"] = only
        res["pth_raw_total"] = dc["total"]

    nets = d.get("pcb_routing") or {}
    M["nets"] = nets.get("total")
    M["nets_done"] = nets.get("done")
    if M["nets"] and M["trace_mm"]:
        M["mm_per_net"] = round(M["trace_mm"] / M["nets"], 1)

    if total_trace:
        fill = sum(v for k, v in hist_all.items() if float(k) <= 0.2032 + 1e-6)
        if fill and fill / max(total_trace, 1e-9) > 0.05:
            caveats.append(
                f"trace_mm 含覆铜填充线：{fill:.1f}/{total_trace:.1f}mm（{fill / total_trace * 100:.0f}%）"
                f"是 {0.2032 / 0.0254:.0f}mil 填充，真走线用 tools/epru_measure.py")
    if M.get("via_count") and M.get("pth_count") is not None:
        caveats.append(
            f"过孔/通孔件可能共刀：Via 文件 {M['via_count']} 孔，"
            f"按刀具相减后 pth_count={M['pth_count']} 可能少算，需 .epro2 核对")
    res["caveats"] = caveats
    return res


# ---------------------------------------------------------------- 输出

def _fmt(v):
    if v is None:
        return "—"
    if isinstance(v, list):
        return " × ".join(str(x) for x in v)
    return str(v)


ROWS = [
    ("板框 (mm)", "outline_mm", "pcb_layout.sizeMm"),
    ("板面积 (mm²)", "area_mm2", "sizeMm 相乘"),
    ("器件数", "components", "pcb_silk.compN"),
    ("走线总长 (mm)", "trace_mm", "GTL+GBL 线性段（不含覆铜轮廓）"),
    ("覆铜轮廓 (mm)", "pour_contour_mm", "G36 区段，非走线"),
    ("圆弧段长 (mm)", "arc_mm", "弦长近似"),
    ("过孔数", "via_count", "Via 钻孔文件"),
    ("通孔件孔数", "pth_count", "PTH 钻孔文件"),
    ("走线/网络 (mm)", "mm_per_net", "总长 ÷ 网络数"),
    ("最窄走线 (mil)", "min_trace_mil", "Gerber 圆孔径最小值"),
    ("最宽走线 (mil)", "max_trace_mil", "Gerber 圆孔径最大值"),
    ("电源网最窄 (mil)", "min_power_width_mil", "widthVerify 实测（需 JSON）"),
    ("去耦间距 (mil)", "decouple_mil", "padGapMil 列表"),
    ("去耦中位 (mil)", "decouple_median_mil", "中位数"),
    ("位号覆盖率", "silk_placed", "placed / components"),
]


def print_report(a: dict, b: dict | None = None) -> None:
    print(f"\n板子度量：{a['out_dir']}")
    if b:
        print(f"基线对照：{b['out_dir']}\n")
    else:
        print()
    head = f"{'指标':<18}{'本板':>16}"
    if b:
        head += f"{'基线':>16}{'Δ':>12}"
    print(head)
    print("-" * (len(head) + 4))
    for label, key, _src in ROWS:
        va, vb = a["metrics"].get(key), (b["metrics"].get(key) if b else None)
        line = f"{label:<18}{_fmt(va):>16}"
        if b:
            line += f"{_fmt(vb):>16}"
            if isinstance(va, (int, float)) and isinstance(vb, (int, float)) and vb:
                d = (va - vb) / vb * 100
                line += f"{d:+11.1f}%"
            else:
                line += f"{'—':>12}"
        print(line)
    print()
    for k, v in a.get("why", {}).items():
        print(f"  ! {k}: {v}")
    for c in a.get("caveats") or []:
        print(f"  ⚠ {c}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir", nargs="?", help="单个产物目录，或 --all 时的根目录")
    ap.add_argument("--all", action="store_true", help="批量量根目录下所有产物")
    ap.add_argument("--baseline")
    ap.add_argument("--json")
    args = ap.parse_args()

    if args.all:
        root = Path(args.out_dir or "out")
        dirs = sorted(p.parent for p in root.glob("*/eda_project.json"))
        if not dirs:
            print(f"{root} 下没有产物", file=sys.stderr)
            return 2
        print(f"\n批量度量 {root}（{len(dirs)} 个产物）")
        keys = ["outline_mm", "area_mm2", "trace_mm", "via_count", "pth_count",
                "min_trace_mil", "max_trace_mil", "decouple_median_mil", "silk_placed"]
        print(f"{'产物':<16}" + "".join(f"{k[:14]:>16}" for k in keys))
        print("-" * (16 + 16 * len(keys)))
        rows = []
        for dd in dirs:
            r = measure(dd)
            if r["why"].get("gerber"):
                print(f"{dd.name:<16}{'缺 gerber':>16}")
                continue
            m = r["metrics"]
            rows.append({"name": dd.name, "metrics": m, "verdict": r.get("verdict"),
                         "why": r.get("why")})
            print(f"{dd.name:<16}" + "".join(f"{_fmt(m.get(k)):>16}" for k in keys))
        if args.json:
            Path(args.json).write_text(
                json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"\nJSON → {args.json}")
        return 0

    if not args.out_dir:
        ap.error("需要 out_dir，或用 --all")
    a = measure(Path(args.out_dir))
    if a["why"].get("gerber"):
        print(a["why"]["gerber"], file=sys.stderr)
        return 2
    b = measure(Path(args.baseline)) if args.baseline else None
    print_report(a, b)
    if args.json:
        Path(args.json).write_text(
            json.dumps({"board": a, "baseline": b}, ensure_ascii=False, indent=1),
            encoding="utf-8")
        print(f"JSON → {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

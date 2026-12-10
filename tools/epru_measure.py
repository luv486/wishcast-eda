#!/usr/bin/env python3
"""从 `.epro2` 离线度量板子 —— 尺子的「不开 EDA」通道。

与 `measure_board.py` 的区别：

  measure_board   读 Gerber/DRL，**走线长度含覆铜填充线**（实测 decouple_v6
                  833mm 里有 512mm 是覆铜 8mil 填充），只能做同口径相对比较
  epru_measure    读工程数据模型，走线就是走线，且能拿到层数/网络/线宽分级
                  —— 这是人画基线与 AI 板之间唯一可比的口径

实测交叉验证（自产 decouple_v6，epru vs Gerber）：
  板框  1241.95×933.05 mil = 31.545×23.699 mm   vs Gerber 31.546×23.699   差 0.001mm
  过孔  11 个                                    vs Via 钻孔 T02=11         一致
  （走线长度 Gerber 侧不可比，见上）

坐标单位是 **mil**（1/1000 inch），板框 poly 的 `width` 也是 mil。

用法：
  python tools/epru_measure.py out/oss_samples/RA6E2.epro2
  python tools/epru_measure.py <工程> --board 3          # 多块 PCB 时指定
  python tools/epru_measure.py <工程> --baseline <另一个工程>
  python tools/epru_measure.py --all out/oss_samples
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from epru_read import split_rec, _load_text  # noqa: E402

MIL = 0.0254                      # mil -> mm
COPPER = ("TOP", "BOTTOM", "SIGNAL")


# ---------------------------------------------------------------- 记录流

def boards(path: Path) -> list[dict]:
    """把工程切成若干 PCB 域。每域含层表与全部记录（原样保留 payload）。"""
    out: list[dict] = []
    cur = None
    for line in _load_text(path).splitlines():
        r = split_rec(line.strip())
        if not r:
            continue
        head, payload = r
        typ = head.get("type")
        payload = payload.rstrip()
        if payload.endswith("|"):
            payload = payload[:-1]
        try:
            pl = json.loads(payload) if payload.strip() else {}
        except Exception:
            continue
        if typ == "DOCHEAD":
            cur = ({"uuid": pl.get("uuid"), "editVersion": pl.get("editVersion"),
                    "layers": {}, "items": [], "pad_nets": []}
                   if pl.get("docType") == "PCB" else None)
            if cur is not None:
                out.append(cur)
            continue
        if cur is None:
            continue
        if typ == "PAD_NET":
            # 焊盘-网络映射的 id 是 ["PAD_NET", comp, pad, pin]，焊盘数从这取。
            # 自产工程（直接生成 primitive）没有 PAD 记录，只有 PAD_NET。
            rid = head.get("id")
            if isinstance(rid, str) and rid[:1] == "[":
                try:
                    rid = json.loads(rid)
                except Exception:
                    pass
            if isinstance(rid, list) and len(rid) >= 3:
                cur["pad_nets"].append((rid[1], rid[2]))
            continue
        if typ == "LAYER":
            rid = head.get("id")
            if isinstance(rid, str) and rid[:1] == "[":
                try:
                    rid = json.loads(rid)
                except Exception:
                    pass
            if isinstance(rid, list) and len(rid) > 1:
                cur["layers"][rid[1]] = pl.get("layerType")
            continue
        cur["items"].append((typ, pl))
    return out


# ---------------------------------------------------------------- 几何

def path_points(pl: dict) -> list[tuple[float, float]]:
    """多边形 path 的顶点。

    两种编码：
      ["R", x, y, w, h, r1, r2]   矩形，从 y 向 **负方向** 展开 h
      [x0, y0, "L", x1, y1, ...]  扁平顶点串，命令字符（L/A/C）夹在坐标之间
    板框包围盒只认顶点，圆角半径 r1/r2 不影响极值。
    """
    p = pl.get("path") or []
    if not p:
        return []
    if isinstance(p[0], str) and p[0] == "R" and len(p) >= 5:
        x, y, w, h = (float(p[1]), float(p[2]), float(p[3]), float(p[4]))
        return [(x, y), (x + w, y), (x + w, y - h), (x, y - h)]
    pts = []
    i = 0
    while i < len(p) - 1:
        if isinstance(p[i], (int, float)) and isinstance(p[i + 1], (int, float)):
            pts.append((float(p[i]), float(p[i + 1])))
            i += 2
        else:
            i += 1
    return pts


def arc_length(a: dict) -> float:
    """精确弧长。已知弦长 c 与圆心角 θ：r = c/(2sin(θ/2))，L = rθ。

    measure_board 里 Gerber 弧只能取弦长近似，这里能精确算——
    因为数据模型直接给了角度。
    """
    try:
        c = math.dist((a["startX"], a["startY"]), (a["endX"], a["endY"]))
    except Exception:
        return 0.0
    th = abs(float(a.get("angle") or 0)) * math.pi / 180
    if th < 1e-9 or c == 0:
        return c
    return c / (2 * math.sin(th / 2)) * th


# ---------------------------------------------------------------- 度量

def measure_board(b: dict) -> dict:
    layers = b["layers"]
    M: dict = {"uuid": b["uuid"], "editVersion": b["editVersion"]}
    why: dict = {}

    def cu(lid):
        return layers.get(lid) in COPPER

    # --- 板框：优先 polyType=BOARD_OUTLINE，没有就用 layer 11 全部
    ol = [(t, pl) for t, pl in b["items"]
          if pl.get("layerId") == 11 and t in ("POLY", "LINE")]
    ol_pref = [(t, pl) for t, pl in ol
               if str(pl.get("polyType") or "").upper() == "BOARD_OUTLINE"]
    use = ol_pref or ol
    xs: list[float] = []
    ys: list[float] = []
    for t, pl in use:
        if t == "POLY":
            pts = path_points(pl)
            xs += [p[0] for p in pts]
            ys += [p[1] for p in pts]
        else:
            xs += [float(pl["startX"]), float(pl["endX"])]
            ys += [float(pl["startY"]), float(pl["endY"])]
    if xs and ys:
        w = (max(xs) - min(xs)) * MIL
        h = (max(ys) - min(ys)) * MIL
        M["board_mm"] = [round(w, 3), round(h, 3)]
        M["area_mm2"] = round(w * h, 1)
        M["aspect"] = round(max(w, h) / min(w, h), 2) if min(w, h) else None
        M["outline_src"] = ("BOARD_OUTLINE" if ol_pref else "layer11 全部（无 BOARD_OUTLINE 标记）")
    else:
        why["board_mm"] = "layer11 无板框几何"

    # --- 铜层数：只数**真正画了东西**的铜层。
    # 层表默认预留 32 个 SIGNAL 内层（15~46），拿层表数会得出「34 层板」。
    used_lids = {pl.get("layerId") for t, pl in b["items"]
                 if t in ("LINE", "ARC", "POLY", "REGION") and pl.get("layerId")}
    used_cu = {lid for lid in used_lids if layers.get(lid) in COPPER}
    top_bot = {lid for lid in used_cu if layers.get(lid) in ("TOP", "BOTTOM")}
    stackup = max(2, len(used_cu)) if top_bot else (len(used_cu) or None)
    M["stackup"] = stackup
    M["cu_layers_used"] = sorted(f"{lid}:{layers.get(lid)}" for lid in used_cu)

    # --- 走线 / 弧 / 线宽
    line_mm = arc_mm = 0.0
    wh: dict[float, float] = {}
    named = 0
    line_n = 0
    for t, pl in b["items"]:
        if t not in ("LINE", "ARC"):
            continue
        lid = pl.get("layerId")
        if not cu(lid):
            continue
        if t == "LINE":
            try:
                L = math.dist((pl["startX"], pl["startY"]),
                              (pl["endX"], pl["endY"])) * MIL
            except Exception:
                continue
            if L <= 0.01:          # 退化线段（起点≈终点）只是占位，别进直方图
                continue
            line_mm += L
            line_n += 1
            if pl.get("netName"):
                named += 1
        else:
            L = arc_length(pl) * MIL
            if L <= 1e-9:
                continue
            arc_mm += L
        w = pl.get("width")
        if isinstance(w, (int, float)) and w > 0:
            wh[round(float(w), 2)] = wh.get(round(float(w), 2), 0.0) + L
    M["trace_mm"] = round(line_mm, 2)
    M["arc_mm"] = round(arc_mm, 2)
    M["trace_total_mm"] = round(line_mm + arc_mm, 2)
    M["trace_n"] = line_n
    M["trace_named_pct"] = round(named / line_n * 100, 1) if line_n else None
    M["width_hist_mil"] = {f"{k:g}": round(v, 1) for k, v in sorted(wh.items())}
    if wh:
        M["min_width_mil"] = round(min(wh), 2)
        M["max_width_mil"] = round(max(wh), 2)
        # 线宽分级：按长度加权占比 >=2% 的不同线宽个数。
        # 全部一个宽度 = 1 档（布线引擎兜底档），人画板通常 4~6 档。
        tot = sum(wh.values()) or 1.0
        M["width_classes"] = sum(1 for v in wh.values() if v / tot >= 0.02)
    else:
        why["min_width_mil"] = "铜层无带宽度记录"

    # --- 过孔 / 焊盘 / 网络 / 器件 / 丝印
    vias = [(pl) for t, pl in b["items"] if t == "VIA"]
    M["via_count"] = len(vias)
    if vias:
        hs = sorted({round(float(v.get("holeDiameter") or 0), 1) for v in vias
                     if v.get("holeDiameter")})
        M["via_holes_mil"] = hs
    M["pads"] = sum(1 for t, _ in b["items"] if t == "PAD") \
        or len(set(b["pad_nets"])) or None
    M["components"] = sum(1 for t, _ in b["items"] if t == "COMPONENT")
    M["nets"] = sum(1 for t, _ in b["items"] if t == "NET")
    M["silk_texts"] = sum(1 for t, pl in b["items"]
                          if t == "STRING" and pl.get("layerId") in (3, 4))

    if M["components"] and M.get("area_mm2"):
        M["comp_per_cm2"] = round(M["components"] / (M["area_mm2"] / 100), 2)
    if M["nets"] and M.get("trace_total_mm"):
        M["mm_per_net"] = round(M["trace_total_mm"] / M["nets"], 1)
    return {"metrics": M, "why": why}


def measure(path: Path, board: int | None = None) -> dict:
    bs = boards(path)
    if not bs:
        raise SystemExit(f"{path} 里没有 PCB 域")
    # 多块 PCB 时默认选布通最多的那块：同一工程常同时存着「未布线样板」
    # 与「布线完成版」，取第一块会拿到 0 走线的空板。
    # 走线长度并列时取线宽档数多的——RA6E2 的 #3（人画，7~30mil 分级）
    # 与 #4（同一布线但线宽被统一成 10mil）走线完全相等，只有这个能区分。
    scored = []
    for i, b in enumerate(bs, 1):
        r = measure_board(b)
        m = r["metrics"]
        scored.append(((m.get("trace_total_mm") or 0,
                        m.get("width_classes") or 0,
                        m.get("components") or 0), i, r))
    scored.sort(reverse=True)
    if board:
        pick = next((x for x in scored if x[1] == board), None)
        if pick is None:
            raise SystemExit(f"没有第 {board} 块 PCB（共 {len(bs)} 块）")
    else:
        pick = scored[0]
    res = pick[2]
    res["path"] = str(path)
    res["board_index"] = pick[1]
    res["boards_total"] = len(bs)
    res["candidates"] = [
        {"index": i, "trace_mm": round(t[0], 1), "width_classes": t[1],
         "components": t[2],
         "board_mm": r["metrics"].get("board_mm")}
        for t, i, r in sorted(scored, key=lambda x: x[1])]
    return res


# ---------------------------------------------------------------- 输出

ROWS = [
    ("板框 (mm)", "board_mm", "layer11 板框包围盒"),
    ("板面积 (mm²)", "area_mm2", "板框相乘"),
    ("长宽比", "aspect", "长边 ÷ 短边"),
    ("铜层(用到)", "stackup", "实际画了东西的 TOP/BOTTOM/SIGNAL"),
    ("器件数", "components", "COMPONENT 记录"),
    ("器件密度 (/cm²)", "comp_per_cm2", "器件 ÷ 面积"),
    ("网络数", "nets", "NET 记录"),
    ("焊盘数", "pads", "PAD 记录"),
    ("走线长 (mm)", "trace_total_mm", "铜层 LINE + 精确弧长"),
    ("　其中圆弧 (mm)", "arc_mm", "半径由弦长与角度反算"),
    ("走线段数", "trace_n", "LINE 记录数"),
    ("走线有网名 %", "trace_named_pct", "应为 100，低说明有裸线"),
    ("过孔数", "via_count", "VIA 记录"),
    ("最窄线宽 (mil)", "min_width_mil", "铜层最小值"),
    ("最宽线宽 (mil)", "max_width_mil", "铜层最大值"),
    ("线宽档数", "width_classes", "长度占比 ≥2% 的不同宽度"),
    ("丝印文字数", "silk_texts", "layer 3/4 的 STRING"),
    ("走线/网络 (mm)", "mm_per_net", "总长 ÷ 网络数"),
]


def _fmt(v):
    if v is None:
        return "—"
    if isinstance(v, list):
        return " × ".join(str(x) for x in v)
    return str(v)


def report(a: dict, b: dict | None = None) -> None:
    M = a["metrics"]
    print(f"\n离线度量：{a['path']}")
    print(f"  PCB#{a['board_index']}/{a['boards_total']}  uuid={M['uuid']}  "
          f"版本={M['editVersion']}  板框来源={M.get('outline_src', '—')}")
    if a["boards_total"] > 1:
        print("  同工程其它板：" + "；".join(
            f"#{c['index']} 走线{c['trace_mm']}mm/{c['components']}器件"
            for c in a["candidates"] if c["index"] != a["board_index"]))
    if b:
        print(f"  基线：{b['path']} PCB#{b['board_index']}")
    print()
    head = f"{'指标':<17}{'本板':>15}"
    if b:
        head += f"{'基线':>15}{'Δ':>11}"
    print(head)
    print("-" * (len(head) + 4))
    for label, key, _src in ROWS:
        va = M.get(key)
        line = f"{label:<17}{_fmt(va):>15}"
        if b:
            vb = b["metrics"].get(key)
            line += f"{_fmt(vb):>15}"
            if isinstance(va, (int, float)) and isinstance(vb, (int, float)) and vb:
                line += f"{(va - vb) / vb * 100:+10.1f}%"
            else:
                line += f"{'—':>11}"
        print(line)
    if M.get("width_hist_mil"):
        print("\n  线宽分布 (mil: 长度mm)：")
        for k, v in M["width_hist_mil"].items():
            print(f"    {k:>6} : {v:>8.1f}")
    for k, v in a.get("why", {}).items():
        print(f"  ! {k}: {v}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path", nargs="?", help=".epro2 / .epru / 解包目录")
    ap.add_argument("--all", help="批量：目录下所有 .epro2")
    ap.add_argument("--board", type=int, default=None, help="第几块 PCB（1 起）")
    ap.add_argument("--baseline")
    ap.add_argument("--json")
    args = ap.parse_args()

    if args.all:
        files = sorted(Path(args.all).glob("*.epro2"))
        if not files:
            print(f"{args.all} 下没有 .epro2", file=sys.stderr)
            return 2
        keys = ["board_mm", "area_mm2", "stackup", "components", "nets",
                "trace_total_mm", "via_count", "min_width_mil", "max_width_mil",
                "width_classes"]
        print(f"\n批量离线度量 {args.all}（{len(files)} 个工程）")
        print(f"{'工程':<16}" + "".join(f"{k[:12]:>14}" for k in keys))
        print("-" * (16 + 14 * len(keys)))
        rows = []
        for f in files:
            try:
                r = measure(f)
            except SystemExit as e:
                print(f"{f.stem:<16}{str(e):>14}")
                continue
            m = r["metrics"]
            rows.append({"file": f.name, **r})
            print(f"{f.stem[:15]:<16}" + "".join(f"{_fmt(m.get(k)):>14}" for k in keys))
        if args.json:
            Path(args.json).write_text(json.dumps(rows, ensure_ascii=False, indent=1),
                                       encoding="utf-8")
            print(f"\nJSON → {args.json}")
        return 0

    if not args.path:
        ap.error("需要 path，或用 --all")
    a = measure(Path(args.path), args.board)
    b = measure(Path(args.baseline)) if args.baseline else None
    report(a, b)
    if args.json:
        Path(args.json).write_text(
            json.dumps({"board": a, "baseline": b}, ensure_ascii=False, indent=1),
            encoding="utf-8")
        print(f"\nJSON → {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

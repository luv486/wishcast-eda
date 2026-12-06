#!/usr/bin/env python
"""把两份 Gerber 包渲染成并排对比图（HTML+内嵌 SVG），突出线宽差异。

为什么不用 EDA 光追导出：实测无界面会话里 RayTracer 拿不到帧（超时），
而 Gerber 是确定的文本格式，解析后按 aperture（即真实线宽）着色更直接。

用法:
    python tools/pcb_probe/gerber_to_svg.py BEFORE.zip AFTER.zip OUT.html
"""
from __future__ import annotations

import html
import re
import sys
import zipfile
from pathlib import Path

SCALE = 100000.0  # %FSLAX45Y45*% → 4 位整数 + 5 位小数

# 线宽着色：让"电源轨加宽"一眼可见
W_POWER = 0.40    # ≥ 约 16mil：电源轨
W_SIGNAL = 0.22   # ≥ 约 8.5mil：信号
COLOR_POWER = "#ff4d4f"
COLOR_SIGNAL = "#ffd666"
COLOR_NECK = "#ff9c6e"
COLOR_PAD = "#c9a26b"
COLOR_TOP_POUR = "rgba(255,77,79,0.16)"
COLOR_BOT_POUR = "rgba(24,144,255,0.18)"
COLOR_BOT = "#40a9ff"
COLOR_OUTLINE = "#e8e8e8"
BG = "#14161a"


def _apertures(raw: str) -> dict[int, tuple[str, float, float]]:
    """aperture 号 → (形状, 宽 mm, 高 mm)。形状 C=圆 R=矩形 O=椭圆。"""
    out: dict[int, tuple[str, float, float]] = {}
    for num, shape, args in re.findall(r"%ADD(\d+)([A-Za-z]+),?([^*]*)\*%", raw):
        parts = [p for p in args.split("X") if p]
        try:
            w = float(parts[0]) if parts else 0.2
            h = float(parts[1]) if len(parts) > 1 else w
        except ValueError:
            w = h = 0.6  # PolygonMacro 等宏：按焊盘占位
        out[int(num)] = (shape, w, h)
    return out


def parse_layer(raw: str) -> dict:
    """解析一层 Gerber，返回走线段 / flash / 覆铜多边形。

    关键：嘉立创导出用 G04 段落标记（Copper Start / Track Start / Pad Start / Via Start）。
    覆铜区域常以 aperture 细线描轮廓（实测顶层 849 段 Copper vs 82 段 Track），
    不按段落归类会把覆铜轮廓误当成"颈缩走线"，线宽统计全错。
    """
    aps = _apertures(raw)
    cur_ap = 0
    x = y = 0.0
    section = ""
    tracks: list[tuple[float, float, float, float, float]] = []  # x1,y1,x2,y2,width
    flashes: list[tuple[float, float, float, float, str]] = []   # x,y,w,h,shape
    copper_lines: list[tuple[float, float, float, float, float]] = []  # 覆铜轮廓线段

    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        m_sec = re.fullmatch(r"G04 ([A-Za-z]+) (?:Start|End)\*", line)
        if m_sec:
            section = m_sec.group(1).upper()
            continue
        m_ap = re.fullmatch(r"(?:G54)?D(\d+)\*", line)
        if m_ap and int(m_ap.group(1)) >= 10:
            cur_ap = int(m_ap.group(1))
            continue
        m = re.fullmatch(r"G0?1?(?:X(-?\d+))?(?:Y(-?\d+))?D0([123])\*", line)
        if not m:
            continue
        nx = float(m.group(1)) / SCALE if m.group(1) else x
        ny = float(m.group(2)) / SCALE if m.group(2) else y
        code = m.group(3)
        shape, w, h = aps.get(cur_ap, ("C", 0.2, 0.2))
        if code == "1":  # 画线
            if section == "COPPER":
                # Copper 段的线（含 G36/G37 region 内 762 段 + region 外 87 段）都是覆铜边界。
                # region 内含 D02 跳点，一个 region 会有多个子轮廓，拼多边形必然自交
                # （实测改前 region0 bbox 到 36.56mm 而板框只有 26.9mm）。所以统一只画
                # 轮廓线：既不依赖闭合判断，也不会画错。
                copper_lines.append((x, y, nx, ny, w))
            else:
                tracks.append((x, y, nx, ny, w))
        elif code == "3":  # flash 焊盘 / 过孔
            flashes.append((nx, ny, w, h, shape))
        x, y = nx, ny
    return {"tracks": tracks, "flashes": flashes, "copper_lines": copper_lines}


def parse_outline(raw: str) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    x = y = 0.0
    for line in raw.splitlines():
        m = re.fullmatch(r"G0?1?(?:X(-?\d+))?(?:Y(-?\d+))?D0([123])\*", line.strip())
        if not m:
            continue
        x = float(m.group(1)) / SCALE if m.group(1) else x
        y = float(m.group(2)) / SCALE if m.group(2) else y
        pts.append((x, y))
    return pts


def parse_drill(raw: str) -> list[tuple[float, float, float]]:
    """Excellon：T 码选刀（直径），X/Y 打孔。单位由头部 METRIC/INCH 决定。"""
    tools: dict[str, float] = {}
    cur = None
    holes: list[tuple[float, float, float]] = []
    metric = "METRIC" in raw.upper() or "M71" in raw.upper()
    for line in raw.splitlines():
        s = line.strip()
        m_t = re.fullmatch(r"T0*(\d+)C([\d.]+)", s)
        if m_t:
            tools[m_t.group(1)] = float(m_t.group(2))
            continue
        m_sel = re.fullmatch(r"T0*(\d+)", s)
        if m_sel:
            cur = m_sel.group(1)
            continue
        m = re.fullmatch(r"X(-?[\d.]+)Y(-?[\d.]+)", s)
        if m and cur is not None:
            d = tools.get(cur, 0.3)
            # 头部为 INCH 时坐标需换算（嘉立创导出通常 METRIC，这里兜底）
            fx = float(m.group(1)) * (1.0 if metric else 25.4)
            fy = float(m.group(2)) * (1.0 if metric else 25.4)
            holes.append((fx, fy, d * (1.0 if metric else 25.4)))
    return holes


def read_zip(path: Path) -> dict:
    z = zipfile.ZipFile(path)
    names = z.namelist()

    def pick(suffix: str) -> str | None:
        for n in names:
            if n.upper().endswith(suffix):
                return z.read(n).decode("utf8", "ignore")
        return None

    top = parse_layer(pick(".GTL") or "")
    bot = parse_layer(pick(".GBL") or "")
    outline = parse_outline(pick(".GKO") or "")
    holes: list[tuple[float, float, float]] = []
    for n in names:
        if n.upper().endswith(".DRL"):
            holes += parse_drill(z.read(n).decode("utf8", "ignore"))
    return {"top": top, "bot": bot, "outline": outline, "holes": holes}


def width_color(w: float) -> str:
    if w >= W_POWER:
        return COLOR_POWER
    if w >= W_SIGNAL:
        return COLOR_SIGNAL
    return COLOR_NECK


def render_svg(board: dict, title: str, w_px: int = 660) -> str:
    xs = [p[0] for p in board["outline"]] or [0, 20]
    ys = [p[1] for p in board["outline"]] or [0, 15]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    pad = 1.2
    x0, x1, y0, y1 = x0 - pad, x1 + pad, y0 - pad, y1 + pad
    vb_w, vb_h = x1 - x0, y1 - y0
    h_px = int(round(w_px * vb_h / vb_w))
    # Gerber Y 轴向上，SVG 向下：整体翻转
    flip = f"translate(0,{y0 + y1:.4f}) scale(1,-1)"

    parts: list[str] = []
    # 底层覆铜 → 底层走线/焊盘 → 顶层覆铜 → 顶层走线/焊盘 → 板框 → 钻孔
    for x1_, y1_, x2_, y2_, w in board["bot"]["copper_lines"]:
        parts.append(
            f'<line x1="{x1_:.4f}" y1="{y1_:.4f}" x2="{x2_:.4f}" y2="{y2_:.4f}" '
            f'stroke="{COLOR_BOT}" stroke-width="{max(w, 0.16):.4f}" opacity="0.30"/>')
    for x1_, y1_, x2_, y2_, w in board["bot"]["tracks"]:
        parts.append(
            f'<line x1="{x1_:.4f}" y1="{y1_:.4f}" x2="{x2_:.4f}" y2="{y2_:.4f}" '
            f'stroke="{COLOR_BOT}" stroke-width="{w:.4f}" stroke-linecap="round" opacity="0.55"/>')
    for fx, fy, w, h, shape in board["bot"]["flashes"]:
        parts.append(f'<rect x="{fx - w / 2:.4f}" y="{fy - h / 2:.4f}" width="{w:.4f}" '
                     f'height="{h:.4f}" fill="{COLOR_BOT}" opacity="0.55"/>')
    for x1_, y1_, x2_, y2_, w in board["top"]["copper_lines"]:
        parts.append(
            f'<line x1="{x1_:.4f}" y1="{y1_:.4f}" x2="{x2_:.4f}" y2="{y2_:.4f}" '
            f'stroke="{COLOR_POWER}" stroke-width="{max(w, 0.16):.4f}" opacity="0.30"/>')
    for x1_, y1_, x2_, y2_, w in board["top"]["tracks"]:
        parts.append(
            f'<line x1="{x1_:.4f}" y1="{y1_:.4f}" x2="{x2_:.4f}" y2="{y2_:.4f}" '
            f'stroke="{width_color(w)}" stroke-width="{w:.4f}" stroke-linecap="round"/>')
    for fx, fy, w, h, shape in board["top"]["flashes"]:
        if shape == "C":
            parts.append(f'<circle cx="{fx:.4f}" cy="{fy:.4f}" r="{w / 2:.4f}" fill="{COLOR_PAD}"/>')
        else:
            parts.append(f'<rect x="{fx - w / 2:.4f}" y="{fy - h / 2:.4f}" width="{w:.4f}" '
                         f'height="{h:.4f}" fill="{COLOR_PAD}" rx="0.05"/>')
    if board["outline"]:
        pts = " ".join(f"{px:.4f},{py:.4f}" for px, py in board["outline"])
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{COLOR_OUTLINE}" '
                     f'stroke-width="0.06"/>')
    for hx, hy, d in board["holes"]:
        parts.append(f'<circle cx="{hx:.4f}" cy="{hy:.4f}" r="{d / 2:.4f}" '
                     f'fill="{BG}" stroke="#ffffff" stroke-width="0.03"/>')

    body = "\n".join(parts)
    return (
        f'<svg viewBox="{x0:.4f} {y0:.4f} {vb_w:.4f} {vb_h:.4f}" width="{w_px}" height="{h_px}" '
        f'xmlns="http://www.w3.org/2000/svg" role="img" aria-label="{html.escape(title)}">'
        f'<rect x="{x0:.4f}" y="{y0:.4f}" width="{vb_w:.4f}" height="{vb_h:.4f}" fill="{BG}"/>'
        f'<g transform="{flip}">{body}</g></svg>'
    )


def track_stats(board: dict) -> dict[str, dict]:
    """按线宽归类统计顶层+底层走线段数。"""
    buckets: dict[str, dict] = {}
    for layer in ("top", "bot"):
        for x1_, y1_, x2_, y2_, w in board[layer]["tracks"]:
            mil = round(w * 39.3701, 1)
            key = f"{mil:g}mil"
            b = buckets.setdefault(key, {"segs": 0, "len_mm": 0.0})
            b["segs"] += 1
            b["len_mm"] += ((x2_ - x1_) ** 2 + (y2_ - y1_) ** 2) ** 0.5
    return dict(sorted(buckets.items(), key=lambda kv: -float(kv[0].rstrip("mil"))))


def main() -> int:
    if len(sys.argv) < 4:
        print(__doc__)
        return 2
    before = read_zip(Path(sys.argv[1]))
    after = read_zip(Path(sys.argv[2]))
    out = Path(sys.argv[3])

    sb, sa = track_stats(before), track_stats(after)
    rows = "".join(
        f"<tr><td>{k}</td><td>{v['segs']}</td><td>{v['len_mm']:.1f}</td>"
        f"<td>{sa.get(k, {'segs': 0, 'len_mm': 0})['segs']}</td>"
        f"<td>{sa.get(k, {'len_mm': 0})['len_mm']:.1f}</td></tr>"
        for k, v in sb.items())
    rows += "".join(
        f"<tr><td>{k}</td><td>0</td><td>0.0</td><td>{v['segs']}</td><td>{v['len_mm']:.1f}</td></tr>"
        for k, v in sa.items() if k not in sb)

    page = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>PCB 线宽分级对比</title>
<style>
  body {{ margin:0; padding:24px; background:#0b0c0e; color:#e8e8e8;
         font-family:-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; }}
  h1 {{ font-size:20px; margin:0 0 4px; }}
  .sub {{ color:#9aa0a6; font-size:13px; margin-bottom:18px; }}
  .grid {{ display:flex; gap:20px; flex-wrap:wrap; }}
  .card {{ background:#14161a; border:1px solid #262a30; border-radius:10px; padding:14px; }}
  .card h2 {{ font-size:15px; margin:0 0 10px; }}
  .tag {{ display:inline-block; font-size:12px; padding:2px 8px; border-radius:999px;
          margin-left:8px; vertical-align:middle; }}
  .tag-b {{ background:#3a3f47; color:#e8e8e8; }}
  .tag-a {{ background:#1f7a3f; color:#d9ffe6; }}
  table {{ border-collapse:collapse; margin-top:20px; font-size:13px; }}
  th,td {{ border:1px solid #262a30; padding:6px 12px; text-align:right; }}
  th {{ background:#1b1e23; color:#c9ced6; }}
  td:first-child, th:first-child {{ text-align:left; }}
  .legend {{ margin-top:14px; font-size:12px; color:#c9ced6; }}
  .legend span {{ display:inline-block; margin-right:16px; }}
  .dot {{ display:inline-block; width:10px; height:10px; border-radius:50%;
          margin-right:5px; vertical-align:middle; }}
</style></head><body>
<h1>PCB 线宽分级：改前 vs 改后</h1>
<div class="sub">数据源为两份 Gerber 包的顶层/底层铜 + 板框 + 钻孔，按 aperture（真实线宽）着色。
红色粗线 = 电源轨 ≥16mil，金色 = 信号 ≥8.5mil，橙色 = 颈缩 &lt;8.5mil。</div>
<div class="grid">
  <div class="card"><h2>改前<span class="tag tag-b">全部 10mil</span></h2>{render_svg(before, "改前")}</div>
  <div class="card"><h2>改后<span class="tag tag-a">电源轨 20mil / 信号 10mil</span></h2>{render_svg(after, "改后")}</div>
</div>
<div class="legend">
  <span><i class="dot" style="background:{COLOR_POWER}"></i>电源轨（≥16mil）</span>
  <span><i class="dot" style="background:{COLOR_SIGNAL}"></i>信号（≥8.5mil）</span>
  <span><i class="dot" style="background:{COLOR_NECK}"></i>颈缩（&lt;8.5mil）</span>
  <span><i class="dot" style="background:{COLOR_BOT}"></i>底层铜</span>
  <span><i class="dot" style="background:{COLOR_PAD}"></i>焊盘</span>
  <span><i class="dot" style="background:#fff"></i>钻孔</span>
</div>
<table>
  <thead><tr><th>线宽档</th><th>改前段数</th><th>改前总长(mm)</th>
  <th>改后段数</th><th>改后总长(mm)</th></tr></thead>
  <tbody>{rows}</tbody>
</table>
</body></html>"""
    out.write_text(page, encoding="utf-8")
    print(f"written: {out}")
    print("before:", sb)
    print("after :", sa)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

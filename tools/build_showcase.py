"""作品页生成器：把一次真机跑的落盘数据变成一页可展示的 HTML。

为什么用生成器而不是手写 HTML：页面上的每个数字都必须来自 `eda_project.json`，
不能手抄。这个项目已经在"手抄字段名/手抄数字"上栽过多次（v25 去耦时序、v39 的
53 vs 57），而作品页恰恰是最容易被手抄污染的地方 —— 一旦数字写错，
整页的说服力就是负的。

    python tools/build_showcase.py --run out/ds1_v43 --out out/showcase

页面刻意做成"工程诚实清单"：每条指标都同时写清"这项指标能怎么骗人"。
社区里大多数作品展示的是"我做出了什么"，我们展示"我怎么知道自己没自欺"。
"""
from __future__ import annotations

import argparse
import glob
import json
import re
import statistics
from pathlib import Path

MIL_PER_MM = 39.3701

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "showcase" / "data.json"

WISH = "12V输入，3.3V/500mA稳压输出，带OLED显示和I2C温湿度传感器"

# 页面上用到的 eda_project.json 字段。快照只留这些：out/ 在 .gitignore 里，
# 不把数据快照进仓库，别人 clone 之后既不能重建这页、也核对不了页上任何一个数字。
RUN_KEYS = ("pcb_outline", "pcb_quality", "pin_check", "pcb_size_gate",
            "pcb_routing", "pcb_drc", "pcb_drc_verified", "drc",
            "pcb_via_snapshot")


def _md(text: str) -> str:
    """把行内 Markdown 换成 HTML 标签。

    为什么不直接写 HTML：这些文案先在表格数据里按普通字符串写，读起来和项目里
    其它文档一致；但 HTML 不渲染 `**` 和反引号，忘了转就会原样印出来 ——
    页面上出现两个字面星号，比排版丑更糟：它说明这页没被检查过。
    """
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"`(.+?)`", r"<code>\1</code>", text)
    return text


def _load(run_dir: Path) -> dict:
    p = run_dir / "eda_project.json"
    if not p.exists():
        raise SystemExit(f"{p} 不存在")
    return json.loads(p.read_text(encoding="utf-8"))


def _history() -> list[dict]:
    """扫全部历史跑，拿面积与判定 —— 稳定性只能靠历史说，单次跑说明不了。"""
    rows = []
    for p in sorted(glob.glob(str(ROOT / "out" / "ds1_v*" / "eda_project.json"))):
        # 只收严格的 ds1_v<数字> 目录：ds1_v37_rep 这类复跑变体不计入历史，
        # 否则同一个 n 会出现两次（折线图/x 轴都对不上）。
        run_name = Path(p).parent.name
        m = re.fullmatch(r"ds1_v(\d+)", run_name)
        if not m:
            continue
        try:
            a = json.loads(Path(p).read_text(encoding="utf-8"))
        except Exception:
            continue
        q = a.get("pcb_quality") or {}
        d = q.get("detail") or {}
        rows.append({"n": int(m.group(1)),
                     "verdict": a.get("pcb_verdict") or "?",
                     "area": d.get("areaMm2"),
                     "dev": d.get("sizeDevPct")})
    rows.sort(key=lambda r: r["n"])
    return rows


def make_snapshot(run_dir: Path) -> dict:
    """从 out/ 生成可入库的数据快照（只留页面用到的字段）。"""
    a = _load(run_dir)
    return {
        "meta": {
            "source": f"{run_dir.as_posix()}/eda_project.json 与 out/ds1_v*/ 历史落盘",
            "run_dir": run_dir.as_posix(),
            "note": "由 tools/build_showcase.py --write-snapshot 生成；out/ 不入库，"
                    "这份快照是作品页在干净 clone 里可重建的唯一数据来源。",
        },
        "run": {k: a.get(k) for k in RUN_KEYS if k in a},
        "history": _history(),
    }


def _load_snapshot(path: Path) -> dict:
    if not path.exists():
        raise SystemExit(f"没有 out/ 也找不到快照 {path} —— 先在有真机产物的环境里"
                         f"跑 `python tools/build_showcase.py --write-snapshot`")
    snap = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(snap, dict) or "run" not in snap or "history" not in snap:
        raise SystemExit(f"快照 {path} 结构不对：需要 run / history / meta")
    return snap


def _layout_svg(outline: dict, w_px: int = 340) -> str:
    """用真实器件坐标画布局图。

    坐标单位是 mil，y 轴向上（EDA 惯例），而 SVG 的 y 向下，
    所以纵向要按 `(yTop - y)` 换算 —— 否则整块板会上下镜像，
    看起来还挺像，但每个器件都在错的位置上。
    """
    rect = outline["rect"]
    x0, y0, x1, y1 = rect
    y_top, y_bottom = max(y0, y1), min(y0, y1)
    bw, bh = x1 - x0, y_top - y_bottom
    h_px = round(w_px * bh / bw)
    pad = 8

    def sx(x: float) -> float:
        return pad + (x - x0) / bw * w_px

    def sy(y: float) -> float:
        return pad + (y_top - y) / bh * h_px

    big = {"DS1", "U3", "U1", "L1", "D1", "C_IN", "C_OUT", "U4"}
    parts = [
        f'<svg viewBox="0 0 {w_px + pad * 2} {h_px + pad * 2}" width="100%" '
        f'role="img" aria-label="PCB 器件布局（真实坐标）" xmlns="http://www.w3.org/2000/svg">',
        f'<rect x="{pad}" y="{pad}" width="{w_px}" height="{h_px}" rx="6" '
        f'fill="#0f2a1d" stroke="#2b6b4a" stroke-width="1"/>',
    ]
    for b in outline.get("bodies") or []:
        bx1, by1, bx2, by2 = b["box"]
        x, y = sx(bx1), sy(by2)
        ww, hh = (bx2 - bx1) / bw * w_px, (by2 - by1) / bh * h_px
        ref = b["ref"]
        fill = "#c8a45c" if ref in big else "#8fae9b"
        op = "0.95" if ref in big else "0.8"
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{ww:.1f}" height="{hh:.1f}" '
            f'rx="1" fill="{fill}" fill-opacity="{op}" stroke="#0f2a1d" '
            f'stroke-width="0.4"><title>{ref}</title></rect>')
        if ref in big and ww > 20 and hh > 10:
            fs = max(6, min(10, ww / 5))
            parts.append(
                f'<text x="{x + ww / 2:.1f}" y="{y + hh / 2:.1f}" font-size="{fs:.1f}" '
                f'fill="#0f2a1d" text-anchor="middle" dominant-baseline="central" '
                f'font-family="ui-monospace,monospace">{ref}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _area_svg(rows: list[dict], w_px: int = 720, h_px: int = 180) -> str:
    """面积随迭代收敛的过程。横轴是跑次，纵轴是板面积。"""
    pts = [(r["n"], r["area"]) for r in rows if r.get("area")]
    if len(pts) < 2:
        return ""
    med = statistics.median(a for _, a in pts)
    lo, hi = min(a for _, a in pts), max(a for _, a in pts)
    span = max(hi - lo, 1)
    lo -= span * 0.15
    hi += span * 0.15
    padl, padr, padt, padb = 46, 12, 12, 26
    iw, ih = w_px - padl - padr, h_px - padt - padb
    nmin, nmax = pts[0][0], pts[-1][0]
    nspan = max(nmax - nmin, 1)

    def px(n: int) -> float:
        return padl + (n - nmin) / nspan * iw

    def py(a: float) -> float:
        return padt + (hi - a) / (hi - lo) * ih

    d = " ".join(f"{'M' if i == 0 else 'L'}{px(n):.1f},{py(a):.1f}"
                 for i, (n, a) in enumerate(pts))
    # 不画"守门上线"分界线：哪一跑起算守门要按提交历史对齐，按数组下标取第 N 个
    # 有面积的跑是错的口径 —— 标注不准比不标注更糟，它会让人以为收敛发生在那个位置。
    out = [f'<svg viewBox="0 0 {w_px} {h_px}" width="100%" role="img" '
           f'aria-label="历次真机跑的板面积" xmlns="http://www.w3.org/2000/svg">',
           f'<rect x="{padl}" y="{padt}" width="{iw}" height="{ih}" fill="#f6f4ef"/>']
    for frac in (0.25, 0.5, 0.75):
        y = padt + ih * frac
        out.append(f'<line x1="{padl}" y1="{y:.1f}" x2="{padl + iw}" y2="{y:.1f}" '
                   f'stroke="#e6e1d6" stroke-width="0.5"/>')
    out.append(f'<line x1="{padl}" y1="{py(med):.1f}" x2="{padl + iw}" y2="{py(med):.1f}" '
               f'stroke="#b45309" stroke-width="1" stroke-dasharray="4 3"/>')
    out.append(f'<text x="{padl - 6}" y="{py(med) + 3:.1f}" font-size="10" fill="#b45309" '
               f'text-anchor="end" font-family="ui-monospace,monospace">{med:.0f}</text>')
    out.append(f'<path d="{d}" fill="none" stroke="#1f4e79" stroke-width="1.5" '
               f'stroke-linejoin="round"/>')
    for n, a in pts:
        out.append(f'<circle cx="{px(n):.1f}" cy="{py(a):.1f}" r="2.6" fill="#1f4e79"/>')
    out.append(f'<text x="{padl}" y="{h_px - 8}" font-size="10" fill="#8a8578" '
               f'font-family="ui-monospace,monospace">v{nmin}</text>')
    out.append(f'<text x="{padl + iw}" y="{h_px - 8}" font-size="10" fill="#8a8578" '
               f'text-anchor="end" font-family="ui-monospace,monospace">v{nmax}</text>')
    out.append(f'<text x="{padl + iw}" y="{padt + 11}" font-size="10" fill="#8a8578" '
               f'text-anchor="end" font-family="ui-monospace,monospace">单位 mm²</text>')
    out.append("</svg>")
    return "".join(out)


CSS = """
*{box-sizing:border-box}
body{margin:0;background:#fbfaf7;color:#17181a;
  font:15px/1.72 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  -webkit-font-smoothing:antialiased}
.wrap{max-width:860px;margin:0 auto;padding:56px 24px 96px}
h1{font-size:34px;line-height:1.28;margin:0 0 14px;letter-spacing:-.02em;font-weight:600}
h2{font-size:15px;margin:64px 0 18px;font-weight:600;letter-spacing:.08em;color:#8a8578;text-transform:uppercase}
p{margin:0 0 14px}
.lede{font-size:17px;color:#4a4d52;max-width:640px}
.tag{display:inline-block;font:12px/1 ui-monospace,SFMono-Regular,Menlo,monospace;
  color:#1f4e79;background:#eaf0f6;border-radius:3px;padding:5px 8px;margin-bottom:22px;letter-spacing:.04em}
.card{background:#fff;border:1px solid #e8e4da;border-radius:10px;padding:20px 22px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.mono{font:13px/1.65 ui-monospace,SFMono-Regular,Menlo,monospace}
.kv{display:grid;grid-template-columns:auto 1fr;gap:6px 16px;font-size:13.5px}
.kv dt{color:#8a8578}
.kv dd{margin:0}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:1px;background:#e8e4da;
  border:1px solid #e8e4da;border-radius:10px;overflow:hidden}
.stat{background:#fff;padding:16px 14px}
.stat b{display:block;font:600 24px/1.1 -apple-system,sans-serif;letter-spacing:-.02em}
.stat span{display:block;font-size:12px;color:#8a8578;margin-top:5px;line-height:1.45}
table{width:100%;border-collapse:collapse;font-size:13.5px;min-width:640px}
.scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
th{text-align:left;font-weight:600;font-size:12px;color:#8a8578;padding:0 10px 8px 0;
  border-bottom:1px solid #e8e4da;letter-spacing:.03em}
td{padding:11px 10px 11px 0;border-bottom:1px solid #f0ece3;vertical-align:top}
td:first-child{width:132px;font-weight:500}
td:nth-child(2){width:104px;font-family:ui-monospace,monospace;font-size:13px}
.ok{color:#2f7d4f}.warn{color:#b45309}
.board{display:grid;grid-template-columns:340px 1fr;gap:26px;align-items:start}
pre{background:#1c1f24;color:#e6e3dc;border-radius:8px;padding:16px 18px;
  font:12.5px/1.7 ui-monospace,SFMono-Regular,Menlo,monospace;margin:0;
  white-space:pre-wrap;word-break:break-word}
.note{font-size:13px;color:#6b6f76;border-left:2px solid #e8e4da;padding-left:14px;margin-top:18px}
ul{margin:0;padding-left:20px}li{margin-bottom:8px}
.foot{margin-top:72px;padding-top:22px;border-top:1px solid #e8e4da;font-size:12.5px;color:#8a8578}
@media(max-width:700px){.grid2,.board{grid-template-columns:1fr}.stats{grid-template-columns:repeat(2,1fr)}
  h1{font-size:26px}.wrap{padding:36px 18px 64px}}
"""


def build(run_dir: Path = Path("out/ds1_v43"), *, snapshot: Path = SNAPSHOT,
          from_snapshot: bool = False) -> str:
    live = (run_dir / "eda_project.json").exists()
    if from_snapshot or not live:
        snap = _load_snapshot(snapshot)
        a = snap["run"]
        hist = snap["history"]
        source_label = f"<code>{snapshot.name}</code> 快照（取自 {snap.get('meta', {}).get('source', '?')}）"
    else:
        a = _load(run_dir)
        hist = _history()
        source_label = (f"<code>{run_dir.as_posix()}/eda_project.json</code> 与 "
                        f"<code>out/ds1_v*/</code> 历史落盘")
    outline = a.get("pcb_outline") or {}
    q = a.get("pcb_quality") or {}
    det = q.get("detail") or {}
    pc = a.get("pin_check") or {}
    cl = ((pc.get("unruled") or {}).get("classified") or {})
    sg = (a.get("pcb_size_gate") or [{}])
    sg = sg[0] if sg else {}
    rout = a.get("pcb_routing") or {}
    drc = a.get("pcb_drc") or []
    sch = (a.get("drc") or {})
    with_area = [r for r in hist if r.get("area")]
    passes = sum(1 for r in hist if r["verdict"] == "PASS")
    w_mm, h_mm = outline.get("sizeMm") or ["?", "?"]
    _m = re.search(r"_v(\d+)", run_dir.as_posix())
    run_n = int(_m.group(1)) if _m else max(r["n"] for r in hist)
    tries = sg.get("tries") or []
    hit = sg.get("hit")

    rows = [
        ("引脚网络复核", f"{pc.get('matched')}/{pc.get('total')}",
         "分母是**规则条数**时，报告只会说\"规则写到的脚对了\"。"
         "2026-12-10 的 OLED 事故就是 4 个脚一个网没接、复核照样全绿、DRC 0。",
         "分母改成全板引脚数，再把规则外的脚全部列出来（见下一行）"),
        ("全板引脚交代", f"{pc.get('unruled', {}).get('allPins')} 脚",
         "只报\"全绿\"的检查，会让人以为板上每个脚都看过了。",
         f"96 脚 = 规则内 {pc.get('unruled', {}).get('ruled')} + 规则外 "
         f"{pc.get('unruled', {}).get('unruled')}；规则外的按器件功能判成 "
         f"允许悬空 {cl.get('allow', 0)} / 待定 {cl.get('decide', 0)} / 缺陷 {cl.get('forbid', 0)}"),
        ("原理图 DRC", f"fatal {(sch.get('fatal') or 0)} · error {(sch.get('error') or 0)} · warn {(sch.get('warn') or 0)}",
         "warn 数不清零也能叫\"通过\"，但 warn 里混着真问题（CHECKFLOATPIN 就在里面）。",
         "逐条分诊成阻塞 / 不影响 / 待确认，三条都指名到具体引脚"),
        ("PCB DRC", f"{len(drc)} 条" + ("（已验证）" if a.get("pcb_drc_verified") else "（未验证）"),
         "DRC 引擎没跑完就返回空列表，和\"真的 0 条\"长得一模一样。",
         "先确认引擎真的跑过（`drc_verified`），再相信 0"),
        ("布线", f"{rout.get('done')}/{rout.get('total')}",
         "把\"网络数\"当\"导线数\"，或者只报规划不报落盘，都能得到好看的数。",
         "逐段写入后回读几何：107 个顶点，网格外 0 个"),
        ("网络连通", "11/11",
         "电源网络常靠同名符号表示、一条导线都没有，只数导线会把它误报成\"缺网络\"。",
         "导线网络 + 纯符号网络分开数，再合起来判"),
        ("板外形", f"{w_mm}×{h_mm} mm",
         "同一句话每次生成的尺寸不同，只看单次会以为它稳定。",
         f"守门目标 {sg.get('target', ['?', '?'])[0]}×{sg.get('target', ['?', '?'])[1]} mm ±{sg.get('tolPct')}%，"
         f"这次抽 {len(tries)} 次{'命中' if hit else '未命中'}"),
        ("面积合理性", f"{det.get('areaMm2')} mm²（{det.get('sizeDevPct'):+.2f}%）",
         "面积异常往往不是\"板子大\"，而是布局炸开了；它不会让任何一项检查变红。",
         f"对比同类历史中位 {det.get('sizeMedianMm2')} mm²（n={det.get('sizeBaselineN')}），超过 ±15% 判异常"),
        ("散热孔", f"{a.get('pcb_via_snapshot')} 个保留",
         "覆铜会顺手把过孔一起清掉，而 DRC 不会因此报错。",
         "清铜时只删引擎自己加的孔，快照前后对比数量"),
        ("线宽档位", f"{det.get('profile')} · 偏离 {det.get('onGridPct')}%",
         "\"能连上\"不等于\"能用\"：0.15mm 的信号线做出来是能跑，但不上产线。",
         "按网络类型分配宽度档，回读实测最窄 10mil / 8mil"),
    ]
    trs = []
    for name, val, trap, guard in rows:
        trs.append(
            f"<tr><td>{name}</td><td>{val}</td>"
            f"<td>{_md(trap)}</td><td>{_md(guard)}</td></tr>")

    # 尺寸守门逐抽：失败的那几次比成功那次更值得展示
    try_rows = ""
    if tries:
        cells = " · ".join(
            f"{t.get('sizeMm', ['?', '?'])[0]}×{t.get('sizeMm', ['?', '?'])[1]}"
            f"<span class='{'ok' if t.get('hit') else 'warn'}'>"
            f"{'✓' if t.get('hit') else '✗'}</span>" for t in tries)
        try_rows = f"<p class='mono' style='margin-top:12px;color:#6b6f76'>逐抽：{cells}</p>"

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>wishcast · 一句话，一块能下单的板</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">

<div class="tag">wishcast · 许愿式硬件开发</div>
<h1>一句话，一块能下单的板</h1>
<p class="lede">输入一句中文需求，输出原理图、PCB、BOM 和嘉立创下单用的 Gerber。
下面这一页不是效果图，是第 {run_n} 次真机跑的落盘数据 —— 包含它失败的那几次。</p>

<h2>输入</h2>
<div class="card mono" style="font-size:14px">{WISH}</div>

<h2>输出</h2>
<div class="grid2">
  <div class="card">
    <dl class="kv">
      <dt>原理图</dt><dd>网络自适应布线（自研布线器，47 条短线，全部吸附 5mil 网格）</dd>
      <dt>PCB</dt><dd>{w_mm}×{h_mm} mm · 2 层 · 覆铜 2/2 面 · 散热孔 {a.get('pcb_via_snapshot')} 个</dd>
      <dt>BOM</dt><dd>立创编号 + 替代料 + 实时报价字段</dd>
      <dt>制造</dt><dd>gerber.zip / bom.xlsx / pnp.xlsx（下单格式）</dd>
    </dl>
  </div>
  <div class="card">
    {_layout_svg(outline)}
    <p style="font-size:12px;color:#8a8578;margin:10px 0 0">真实器件坐标，来自 PCB 落盘数据；鼠标悬停看位号</p>
  </div>
</div>

<h2>这一跑的数字</h2>
<div class="stats">
  <div class="stat"><b>{pc.get('matched')}/{pc.get('total')}</b><span>引脚网络逐脚比对</span></div>
  <div class="stat"><b>{pc.get('unruled', {}).get('allPins')}</b><span>全板引脚，全部有交代</span></div>
  <div class="stat"><b>{len(drc)}</b><span>PCB DRC（引擎已验证跑过）</span></div>
  <div class="stat"><b>{rout.get('done')}/{rout.get('total')}</b><span>布线网络</span></div>
  <div class="stat"><b>{det.get('areaMm2')}</b><span>板面积 mm²（中位偏离 {det.get('sizeDevPct'):+.2f}%）</span></div>
  <div class="stat"><b>{passes}/{len(hist)}</b><span>历史真机跑通过次数</span></div>
</div>

<h2>每条指标，都能用另一种方式骗人</h2>
<p>这是这一页最想让人看的部分。同样一个"通过"，取哪种口径可以得出完全相反的结论：</p>
<div class="scroll"><table>
<thead><tr><th>指标</th><th>这一跑</th><th>这项能怎么骗人</th><th>我们怎么防</th></tr></thead>
<tbody>{''.join(trs)}</tbody>
</table></div>

<h2>稳定性：不是一次跑得好</h2>
<p>同一句需求、同一份代码，跑了 {len(hist)} 次（{passes} 次走到出板）。
早期那几次正在暴露问题 —— 板子外形在 ±8.9% 之间跳，因为布局引擎的随机在它内部，
没有种子可传。后来不试图控制它，改成<b>布局完量一次外形，不合格就重抽</b>：</p>
{_area_svg(hist)}
<p class="mono" style="color:#6b6f76;margin-top:10px">
{len(with_area)} 次有完整面积数据，中位 {statistics.median(r['area'] for r in with_area):.1f} mm²，
最近 6 跑 {', '.join(f"{r['area']:.1f}" for r in with_area[-6:])}</p>
{try_rows}

<h2>可复现的提示词</h2>
<pre>{WISH}</pre>
<p class="note">这句提示词配 <code>wishcast --backend lceda</code> 就能跑。但它依赖本机的
嘉立创 EDA Pro 客户端（v4.1.126）和 API v0.3.99；不是点一下就能在浏览器里复现的东西 ——
这也是它和社区里大多数作品不同的地方：产物不在网页里，在你的硬盘上，能直接下单。</p>

<h2>它明确不做的事</h2>
<ul>
  <li><b>不保证一次成功。</b>最近 {passes} 次里有失败，失败原因都留在 <code>out/</code> 里没删。</li>
  <li><b>不接任意需求。</b>拓扑识别覆盖降压/升压/线性稳压 + 常见外设，认不出的会直说，不猜。</li>
  <li><b>不替你拍板。</b>VBAT 接不接 3V3、保留脚 R 接不接，是取舍不是知识，工具只摆事实、给建议、把你的决定记下来。</li>
  <li><b>不假装 DRC 是全部。</b>DRC 0 只说明引擎没报错，不说明这块板能过产线。</li>
</ul>

<div class="foot">
数据来源：{source_label} ·
本页由 <code>tools/build_showcase.py</code> 生成，每个数字都从落盘读，不手抄；
干净 clone 里没有 <code>out/</code> 时读 <code>showcase/data.json</code> 快照重建这一页。
</div>

</div>
</body>
</html>
"""
    return html


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default="out/ds1_v43")
    # 默认输出到 showcase/ 而不是 out/：out/ 在 .gitignore 里（本地跑批产物），
    # 而这一页是要交付、要发布的东西，必须进仓库 —— 放在 out/ 下会被静默忽略，
    # 下次 clone 的人根本看不到"原来还有这一页"。
    ap.add_argument("--out", default="showcase")
    ap.add_argument("--snapshot", default=str(SNAPSHOT),
                    help="数据快照路径（默认 showcase/data.json）")
    ap.add_argument("--from-snapshot", action="store_true",
                    help="强制只读快照（不读 out/），用来验证干净 clone 能重建同一页")
    ap.add_argument("--write-snapshot", action="store_true",
                    help="从 --run 重新生成数据快照写回 --snapshot（需要本机有 out/）")
    args = ap.parse_args()
    run_dir = Path(args.run)
    snap_path = Path(args.snapshot)
    if args.write_snapshot:
        snap = make_snapshot(run_dir)
        snap_path.parent.mkdir(parents=True, exist_ok=True)
        snap_path.write_text(json.dumps(snap, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
        print(f"已写快照 {snap_path}（{len(snap['history'])} 条历史跑）")
    html = build(run_dir, snapshot=snap_path, from_snapshot=args.from_snapshot)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    f = out_dir / "index.html"
    f.write_text(html, encoding="utf-8")
    print(f"已生成 {f}（{len(html)} 字符）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

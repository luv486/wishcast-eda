# -*- coding: utf-8 -*-
"""std-grid 单跑一次，看修完叠孔后还剩什么错。

背景：out/width_v2 两轮都是 bestErrors=1 失败（每档≥1 条错），说明叠孔修复没解决全部问题。
但同布局 PK（2026-12-10_2110）里 std-grid 只报 1 条 Hole to Hole —— 那块板是 width_v1 的布局。
本探针在 width_v2 失败后留下的板（最后一轮布局）上单跑 std-grid，
把 DRC 明细打到 20 条，看清到底是哪条规则、差多少 mil、什么对象。

用法：python tools/pcb_probe/2026-12-10_2145_stdgrid残留错探查.py
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "ae53ed5228224239a48e02deddfda903"
PCB_UUID = "9700837892eeb234"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

SRC = (ROOT / "wishcast/js/pcb_stage.js").read_text(encoding="utf-8")


def cut(start: str, end: str) -> str:
    i = SRC.index(start)
    j = SRC.index(end, i)
    return SRC[i:j]


HEADER = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
"""

FLATTEN = cut("const flattenDrc", "const drcOnce")
DRCONCE = cut("const drcOnce", "const isClean")
STACK = cut("const STACKED_VIA_TOL", "// ---- 4.8) 逃逸段预布")
RULES = cut("const DRC_BASE_MIL = 6;", "const WIDTH_GRID_MIL")
WIDTHS = cut("const WIDTH_GRID_MIL", "const WIDTH_PROFILES")
BUILD = cut("const buildClasses", "// 焊盘数：布通统计")

MAIN = r"""
let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
  for (let i = 0; i < 10; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
}
out.opened = opened;
if (!opened) { out.error = '工程未打开'; return out; }
try {
  const tabId = await eda.dmt_EditorControl.openDocument(%PCB%);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
} catch (e) { out.openPcbErr = errStr(e); }
await sleep(1200);

const GROUND_RE = /^(GND|AGND|DGND|PGND|VSS|.*_GND)$/i;
const RAIL_RE = /^(VBUS|VCC|VDD|VIN|VOUT|V\d+(\.\d+)?|\d+V\d*|.*_PWR|.*_VCC|.*_VDD)$/i;
let nets = [];
try { nets = peelVal(await eda.pcb_Net.getAllNetsName()) || []; } catch (e) {}
const railNets = [], sigNets = [], gndNets = [];
for (const n of nets) {
  if (GROUND_RE.test(n)) gndNets.push(n);
  else if (RAIL_RE.test(n)) railNets.push(n);
  else sigNets.push(n);
}
out.classify = { rail: railNets, signal: sigNets, ground: gndNets };

let enabledSignal = [];
try {
  const ls = peelVal(await eda.pcb_Layer.getAllLayers()) || [];
  enabledSignal = ls.filter(l => l.type === 'SIGNAL' && (l.layerStatus === 1 || l.layerStatus === 2)).map(l => l.id);
} catch (e) {}
out.enabledSignal = enabledSignal;

const padCount = {};
try {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  for (const p of pads) { const n = safe(() => p.getState_Net(), null); if (n) padCount[n] = (padCount[n] || 0) + 1; }
} catch (e) {}
const needNets = nets.filter(n => (padCount[n] || 0) >= 2);

// ENGINE_RULES 从主代码注入，避免探针与产品两套规则各说各话

// 清场
out.cleared = { lines: 0, pours: 0 };
try {
  const ls = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
  const ids = ls.map(l => safe(() => l.getState_PrimitiveId(), null)).filter(Boolean);
  if (ids.length) { peelVal(await eda.pcb_PrimitiveLine.delete(ids)); out.cleared.lines = ids.length; }
} catch (e) { out.cleared.lineErr = errStr(e); }
try {
  const ps = peelVal(await eda.pcb_PrimitivePour.getAll()) || [];
  const ids = ps.map(p => safe(() => p.getState_PrimitiveId(), null)).filter(Boolean);
  if (ids.length) { peelVal(await eda.pcb_PrimitivePour.delete(ids)); out.cleared.pours = ids.length; }
} catch (e) { out.cleared.pourErr = errStr(e); }

// ---- std-grid 单跑 ----
const classes = buildClasses({ name: 'std-grid', widths: STANDARD_WIDTHS });
out.classes = classes.map(c => ({ name: c.name, widths: c.widths, width: c.width, neck: c.neck }));
const t0 = Date.now();
try {
  const h = await eda.pcb_Document.startAutoRouting({
    optimization: 2, cornerStyle: 0, existingPrimitiveMode: 'remove',
    engineConfig: { layers: enabledSignal.map(id => ({ id, use: 'signal' })), rules: ENGINE_RULES, classes },
  });
  const jobId = h && h.jobId;
  if (!jobId) throw new Error('no jobId');
  let st = null;
  for (let i = 0; i < 300; i++) {
    await sleep(1000);
    st = peelVal(await eda.pcb_Document.getAutoJobStatus(jobId)) || null;
    const s = st && st.state;
    if (s === 'completed' || s === 'failed' || s === 'canceled') break;
  }
  out.routeState = st && st.state;
  out.routeErr = st && st.error ? (st.error.message || st.error.code) : null;
} catch (e) { out.routeErr = errStr(e); }
out.routeMs = Date.now() - t0;
await sleep(800);

// 线宽
out.width = {};
{
  const hist = {}; let totalLen = 0, offLen = 0;
  try {
    const ls = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    for (const l of ls) {
      const w = safe(() => l.getState_LineWidth(), null);
      const net = safe(() => l.getState_Net(), null);
      if (w == null) continue;
      const wid = Math.round(Number(w) * 100) / 100;
      let len = 0;
      try {
        len = Math.sqrt(Math.pow(l.getState_EndX() - l.getState_StartX(), 2)
                      + Math.pow(l.getState_EndY() - l.getState_StartY(), 2));
      } catch (e) {}
      if (!hist[wid]) hist[wid] = { segs: 0, lenMm: 0 };
      hist[wid].segs++; hist[wid].lenMm += len * 0.0254;
      totalLen += len * 0.0254;
      if (!isOnWidthGrid(wid)) offLen += len * 0.0254;
    }
    out.width.rows = Object.keys(hist).map(Number).sort((a, b) => b - a).map(m => ({
      mil: m, segs: hist[m].segs, lenMm: +hist[m].lenMm.toFixed(1),
      pct: totalLen > 0 ? +((hist[m].lenMm / totalLen) * 100).toFixed(1) : 0, onGrid: isOnWidthGrid(m) }));
    out.width.offGridPct = totalLen > 0 ? +((offLen / totalLen) * 100).toFixed(1) : 0;
    out.width.totalLenMm = +totalLen.toFixed(1);
  } catch (e) { out.width.err = errStr(e); }
}

// 叠孔修复前
const d0 = await drcOnce();
out.drcBefore = Array.isArray(d0) ? d0.filter(g => g.count).map(g => ({ name: g.name, count: g.count,
  errors: (g.errors || []).slice(0, 20) })) : d0;
out.errBefore = Array.isArray(d0) ? d0.reduce((a, g) => a + (g.count || 0), 0) : null;

// 叠孔修复
const sf = await fixStackedVias(d0);
out.stackFix = sf;
if (sf.removed > 0) await sleep(700);

// 叠孔修复后
const d1 = await drcOnce();
out.drcAfter = Array.isArray(d1) ? d1.filter(g => g.count).map(g => ({ name: g.name, count: g.count,
  errors: (g.errors || []).slice(0, 20) })) : d1;
out.errAfter = Array.isArray(d1) ? d1.reduce((a, g) => a + (g.count || 0), 0) : null;
out.done = needNets.length;
return out;
"""

CODE = (HEADER + WIDTHS + RULES + FLATTEN + DRCONCE + STACK + BUILD + MAIN
        .replace("%PROJECT%", json.dumps(PROJECT_UUID))
        .replace("%PCB%", json.dumps(PCB_UUID)))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=600)
    finally:
        b.close_session(sid)

    (OUT_DIR / "2026-12-10_2145_stdgrid残留错探查.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| route:", res.get("routeState"),
          res.get("routeMs"), "ms | err:", res.get("routeErr") or res.get("error"))
    print("清除:", res.get("cleared"))
    print("classes:", json.dumps(res.get("classes"), ensure_ascii=False))
    w = res.get("width") or {}
    print("线宽:", " · ".join(f"{r['mil']}mil {r['pct']}%({r['lenMm']}mm){'' if r['onGrid'] else '✗'}"
                             for r in (w.get("rows") or [])))
    print("偏离标准档:", w.get("offGridPct"), "% | 总长", w.get("totalLenMm"), "mm")
    print(f"\n叠孔修复前 {res.get('errBefore')} 条；修复 {res.get('stackFix', {}).get('removed')} 个"
          f"（跳过 {res.get('stackFix', {}).get('skipped')}）；后 {res.get('errAfter')} 条")
    for tag in ("drcBefore", "drcAfter"):
        groups = res.get(tag)
        if not isinstance(groups, list):
            print(f"\n[{tag}] {groups}")
            continue
        print(f"\n[{tag}]")
        for g in groups:
            print(f"  - {g['name']} x{g['count']}")
            for e in g.get("errors") or []:
                print(f"      {e.get('obj')} | {e.get('obj1')} vs {e.get('obj2')} "
                      f"| {e.get('minDistance')} / 需 {e.get('shouldBe')} | L{e.get('layer')} | id {e.get('id1')}/{e.get('id2')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""同一布局上，标准档 / 历史最优档 / completion 档三路 PK。

为什么必须同布局：本次全流程（out/width_v1）第 1 轮就淘汰了 std-grid，最后仍由
completion 交付，于是又出现 8.82/9.54mil。但"std-grid 输"可能有两个完全不同的原因：
  ① 标准线宽在这块紧凑板面上真的布不干净（那是真实的物理代价）；
  ② 这一轮的自动布局本身就难（只有内核布线器 completion 搞得定）。
两者对应的产品决策相反，所以必须把布局这一项固定住再比。

做法：直接复用在 out/width_v1 留下的那块板（布局已定、器件坐标不动），
依次跑 std-grid(opt=2) → relaxed(opt=2) → completion(opt=1)，只换档位。
判据：DRC 明细（哪条规则、差多少 mil）+ 线宽长度加权分布 + 偏离标准档占比。
跑完用 completion 复原走线，别把板留在无走线状态。

用法：python tools/pcb_probe/2026-12-10_2110_同布局三档PK.py
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "675fa42d05cf44158024937de28d1365"
PCB_UUID = "592d077a050344d3"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

SRC = (ROOT / "wishcast/js/pcb_stage.js").read_text(encoding="utf-8")


def cut(start: str, end: str) -> str:
    i = SRC.index(start)
    j = SRC.index(end, i)
    return SRC[i:j]


FLATTEN = cut("const flattenDrc", "const drcOnce")
DRCONCE = cut("const drcOnce", "const isClean")

HEADER = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
const WIDTH_GRID_MIL = [5, 6, 8, 10, 12, 15, 20, 25, 30];
const ON_GRID_TOL = 0.05;
const isOnWidthGrid = (mil) => WIDTH_GRID_MIL.some(g => Math.abs(Number(mil) - g) <= ON_GRID_TOL);
"""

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

const ENGINE_RULES = { clearance: 7, padClearance: 8, viaPadGap: 8, via: { d: 23.62, h: 11.81 } };

const clearCopper = async () => {
  const r = { lines: 0, pours: 0 };
  try {
    const ls = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    const ids = ls.map(l => safe(() => l.getState_PrimitiveId(), null)).filter(Boolean);
    if (ids.length) { peelVal(await eda.pcb_PrimitiveLine.delete(ids)); r.lines = ids.length; }
  } catch (e) { r.lineErr = errStr(e); }
  try {
    const ps = peelVal(await eda.pcb_PrimitivePour.getAll()) || [];
    const ids = ps.map(p => safe(() => p.getState_PrimitiveId(), null)).filter(Boolean);
    if (ids.length) { peelVal(await eda.pcb_PrimitivePour.delete(ids)); r.pours = ids.length; }
  } catch (e) { r.pourErr = errStr(e); }
  return r;
};

const readback = async () => {
  const byNet = {}, hist = {};
  let totalSegs = 0, totalLenMil = 0, offSegs = 0, offLenMil = 0;
  try {
    const ls = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    for (const l of ls) {
      const net = safe(() => l.getState_Net(), null);
      const w = safe(() => l.getState_LineWidth(), null);
      if (net == null || w == null) continue;
      const wid = Math.round(Number(w) * 100) / 100;
      let lenMil = 0;
      try {
        const x1 = l.getState_StartX(), y1 = l.getState_StartY();
        const x2 = l.getState_EndX(), y2 = l.getState_EndY();
        lenMil = Math.sqrt((x2 - x1) * (x2 - x1) + (y2 - y1) * (y2 - y1));
      } catch (e) {}
      if (!byNet[net]) byNet[net] = {};
      byNet[net][wid] = (byNet[net][wid] || 0) + 1;
      if (!hist[wid]) hist[wid] = { segs: 0, lenMil: 0 };
      hist[wid].segs++; hist[wid].lenMil += lenMil;
      totalSegs++; totalLenMil += lenMil;
      if (!isOnWidthGrid(wid)) { offSegs++; offLenMil += lenMil; }
    }
  } catch (e) { return { err: errStr(e) }; }
  const rows = Object.keys(hist).map(Number).sort((a, b) => b - a).map(mil => ({
    mil, segs: hist[mil].segs, lenMm: +(hist[mil].lenMil * 0.0254).toFixed(1),
    pct: totalLenMil > 0 ? +((hist[mil].lenMil / totalLenMil) * 100).toFixed(1) : 0,
    onGrid: isOnWidthGrid(mil) }));
  return { rows, byNet, totalSegs, totalLenMm: +(totalLenMil * 0.0254).toFixed(1),
    offGridSegs: offSegs, offGridLenMm: +(offLenMil * 0.0254).toFixed(1),
    offGridPct: totalLenMil > 0 ? +((offLenMil / totalLenMil) * 100).toFixed(1) : 0 };
};

const pk = async (tag, opt, classes) => {
  const t0 = Date.now();
  const g = { tag, opt, classes, cleared: await clearCopper() };
  const props = { optimization: opt, cornerStyle: 0, existingPrimitiveMode: 'remove' };
  if (opt === 2) {
    props.engineConfig = { layers: enabledSignal.map(id => ({ id, use: 'signal' })), rules: ENGINE_RULES };
    if (classes) props.engineConfig.classes = classes;
  }
  try {
    const h = await eda.pcb_Document.startAutoRouting(props);
    const jobId = h && h.jobId;
    if (!jobId) throw new Error('no jobId');
    let st = null;
    for (let i = 0; i < 300; i++) {
      await sleep(1000);
      st = peelVal(await eda.pcb_Document.getAutoJobStatus(jobId)) || null;
      const s = st && st.state;
      if (s === 'completed' || s === 'failed' || s === 'canceled') break;
    }
    g.state = st && st.state;
    g.jobErr = st && st.error ? (st.error.message || st.error.code) : null;
  } catch (e) { g.routeErr = errStr(e); }
  g.ms = Date.now() - t0;
  await sleep(600);
  const rb = await readback();
  g.rows = rb.rows; g.offGridPct = rb.offGridPct; g.offGridLenMm = rb.offGridLenMm;
  g.totalLenMm = rb.totalLenMm; g.byNet = rb.byNet; g.readErr = rb.err;
  g.done = Object.keys(rb.byNet || {}).filter(n => needNets.includes(n)).length;
  g.total = needNets.length;
  const d = await drcOnce();
  g.drc = Array.isArray(d) ? d.map(x => ({ name: x.name, count: x.count,
                                            errors: (x.errors || []).slice(0, 6) })) : d;
  g.drcTotal = Array.isArray(d) ? d.reduce((a, x) => a + (x.count || 0), 0) : null;
  return g;
};

out.groups = [];
out.groups.push(await pk('G1_std-grid', 2, [
  { name: 'POWER', nets: railNets, widths: [20, 15, 10], width: 20, neck: 10, priority: 10 },
  { name: 'SIGNAL', nets: sigNets, widths: [10, 8], width: 10, neck: 8 },
  { name: 'GROUND', nets: gndNets, widths: [10, 8], width: 10, neck: 8 },
]));
out.groups.push(await pk('G2_relaxed', 2, [
  { name: 'POWER', nets: railNets, width: 15, neck: 10, priority: 10 },
  { name: 'SIGNAL', nets: sigNets, width: 8, neck: 6 },
  { name: 'GROUND', nets: gndNets, width: 10, neck: 8 },
]));
out.groups.push(await pk('G3_completion', 1, null));

// 复原：拿 completion 的结果留在板上（本次交付档就是它）
out.restored = out.groups[out.groups.length - 1].tag;
out.verdict = 'DONE';
return out;
"""

CODE = (HEADER + FLATTEN + DRCONCE + MAIN
        .replace("%PROJECT%", json.dumps(PROJECT_UUID))
        .replace("%PCB%", json.dumps(PCB_UUID)))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=900)
    finally:
        b.close_session(sid)

    (OUT_DIR / "2026-12-10_2110_同布局三档PK.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| err:", res.get("error"))
    for g in res.get("groups") or []:
        print(f"\n[{g.get('tag')}] opt={g.get('opt')} state={g.get('state')} "
              f"{g.get('done')}/{g.get('total')} {g.get('ms')}ms")
        print("  线宽分布:", " · ".join(
            f"{r['mil']}mil {r['pct']}%({r['lenMm']}mm){'' if r['onGrid'] else '✗'}"
            for r in (g.get("rows") or [])))
        print(f"  偏离标准档 {g.get('offGridPct')}%（{g.get('offGridLenMm')}mm）"
              f" | DRC {g.get('drcTotal')}")
        for grp in (g.get("drc") if isinstance(g.get("drc"), list) else []) or []:
            print(f"    - {grp['name']} x{grp['count']}")
            for e in (grp.get("errors") or [])[:4]:
                print(f"        {e.get('obj')} | {e.get('obj1')} vs {e.get('obj2')} "
                      f"| {e.get('minDistance')} / 需 {e.get('shouldBe')} | L{e.get('layer')}")
        for k in ("routeErr", "jobErr", "readErr"):
            if g.get(k):
                print(f"    !! {k}: {g[k]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

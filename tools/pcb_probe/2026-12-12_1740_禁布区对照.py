# -*- coding: utf-8 -*-
"""G34 决定实验：给「压在焊盘里的过孔」(via-in-pad) 加禁布区，布线引擎认不认？

背景链条（逐步收敛，含两次自我更正）：
  1725 探针 → 这 4 个孔的 getAll 全看得到、parent=null、net=GND、dia24/hole12，
              因此「封装内图元读不到」的说法**不成立**（我第一次判断错了）。
  1730 探针 → 它们的几何中心与 U1(SOIC-8 …-EP2.0) 的中心完全重合，落在 EPAD 内部，
              且全板只有这 4 个孔是 24/12，其余 25 个是引擎的 23.6/11.8。
              ⇒ 它们是**散热焊盘上的 2×2 盘中孔阵列**。
  那为什么引擎会把 VOUT/SW 的线直接画过去？合理推断：引擎把「盘中孔」当成焊盘的一部分，
  而 EPAD 只在顶层，于是它在**底层**认为那块是空的。
  这个推断必须验证，否则又是一次「猜字段」。

本探针只做一件事，A/B 对照：
  A（base）    ：清铜 → 布线（engine-default 参数）→ DRC
  B（keepout） ：识别 via-in-pad → 每个孔在启用信号层上加 6mil 缓冲的禁止布线区
                 → 清铜 → 同参数布线 → DRC → 删掉禁布区
判据：B 里把 e36~e39 撞出来的 `Track to Via` 归零，且**这 4 个孔仍在**（不是把孔删了才归零）。

识别规则不靠孔径猜：孔心落在某个焊盘 bbox 内 = 盘中孔。
另记两件防「假绿」的事：布线后确认 4 个孔存在、禁布区用完即删并复核已删。

用法：python tools/pcb_probe/2026-12-12_1740_禁布区对照.py base|keepout
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

MODE = sys.argv[1] if len(sys.argv) > 1 else "base"
PROJECT_UUID = sys.argv[2] if len(sys.argv) > 2 else "6f1afa37b2eb41b089cc945b11ee91c8"
PCB_UUID = sys.argv[3] if len(sys.argv) > 3 else "74a2e23d83edfa80"
WATCH = ["d1005aac1c07fba5e%d" % i for i in (36, 37, 38, 39)]

JS = r"""
const out = { mode: %MODE% };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 240);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
const WATCH = %WATCH%;

let opened = false;
for (let a = 0; a < 4 && !opened; a++) {
  try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
  for (let i = 0; i < 12; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(700);
  }
}
if (!opened) { out.error = '工程未打开'; return out; }
const tab = await eda.dmt_EditorControl.openDocument(%PCB%);
if (tab) await eda.dmt_EditorControl.waitForDocumentReady(tab);
await sleep(900);

const sigLayers = (peelVal(await eda.pcb_Layer.getAllLayers()) || [])
  .filter(l => l.type === 'SIGNAL' && l.layerStatus !== 0).map(l => l.id);
out.sigLayers = sigLayers;

// ---- 1) 识别 via-in-pad：孔心落在焊盘 bbox 内 ----
const vias = peelVal(await eda.pcb_PrimitiveVia.getAll().catch(() => [])) || [];
const vInfo = vias.map(v => {
  const a = (typeof v.toAsync === 'function') ? v.toAsync() : v;
  return { id: safe(() => String(a.getState_PrimitiveId()), ''),
           net: safe(() => a.getState_Net(), null),
           x: safe(() => Number(a.getState_X()), NaN),
           y: safe(() => Number(a.getState_Y()), NaN),
           dia: safe(() => Number(a.getState_Diameter()), NaN) };
}).filter(v => v.id && Number.isFinite(v.x));
out.viasBefore = vInfo.length;

const padIds = (peelVal(await eda.pcb_PrimitivePad.getAll().catch(() => [])) || [])
  .map(p => safe(() => String(p.getState_PrimitiveId()), '')).filter(Boolean);
out.pads = padIds.length;
const padBoxes = [];
for (const pid of padIds) {
  let bb = null;
  try { bb = await eda.pcb_Primitive.getPrimitivesBBox([pid]); } catch (e) {}
  if (bb) padBoxes.push({ id: pid, x0: bb.minX, y0: bb.minY, x1: bb.maxX, y1: bb.maxY });
}
out.padBoxes = padBoxes.length;

const inPad = [];
for (const v of vInfo) {
  const hit = padBoxes.find(b => v.x >= b.x0 && v.x <= b.x1 && v.y >= b.y0 && v.y <= b.y1);
  if (hit) inPad.push({ id: v.id, net: v.net, x: +v.x.toFixed(2), y: +v.y.toFixed(2),
                        dia: v.dia, pad: hit.id,
                        padBox: [hit.x0, hit.y0, hit.x1, hit.y1].map(n => +Number(n).toFixed(2)) });
}
out.inPadCount = inPad.length;
out.inPad = inPad;
out.watchIsInPad = WATCH.map(id => ({ id, hit: !!inPad.find(v => v.id === id) }));

// ---- 2) keepout：每个盘中孔在两个信号层各加一块禁布区 ----
const made = [];
if (out.mode === 'keepout') {
  for (const v of inPad) {
    const half = (Number(v.dia) || 24) / 2 + 6;   // 孔径半径 + 6mil 间距
    for (const ly of sigLayers) {
      const x0 = v.x - half, y0 = v.y - half, x1 = v.x + half, y1 = v.y + half;
      try {
        const poly = eda.pcb_MathPolygon.createPolygon([x0, y0, 'L', x1, y0, x1, y1, x0, y1, x0, y0]);
        const reg = peelVal(await eda.pcb_PrimitiveRegion.create(ly, poly, [5], 'g34-keepout', 6, false));
        const rid = reg ? safe(() => String(reg.getState_PrimitiveId()), null) : null;
        made.push({ via: v.id, layer: ly, half: +half.toFixed(2), ok: !!rid, regionId: rid });
      } catch (e) { made.push({ via: v.id, layer: ly, err: errStr(e) }); }
    }
  }
}
out.keepouts = made;
try { out.regionsNow = (peelVal(await eda.pcb_PrimitiveRegion.getAll()) || []).length; }
catch (e) { out.regionsErr = errStr(e); }

// ---- 3) 清铜：与产品同口径（删全部线 + 全部孔），再确认盘中孔没被删掉 ----
let cleared = { lines: 0, vias: 0 };
try {
  const ids = (peelVal(await eda.pcb_PrimitiveLine.getAll()) || []).map(l => safe(() => l.getState_PrimitiveId(), '')).filter(Boolean);
  if (ids.length) { await eda.pcb_PrimitiveLine.delete(ids); cleared.lines = ids.length; }
} catch (e) { cleared.lineErr = errStr(e); }
try {
  const ids = (peelVal(await eda.pcb_PrimitiveVia.getAll()) || []).map(v => safe(() => v.getState_PrimitiveId(), '')).filter(Boolean);
  if (ids.length) { await eda.pcb_PrimitiveVia.delete(ids); cleared.vias = ids.length; }
} catch (e) { cleared.viaErr = errStr(e); }
out.cleared = cleared;
await sleep(500);
const afterClear = (peelVal(await eda.pcb_PrimitiveVia.getAll().catch(() => [])) || [])
  .map(v => safe(() => String(v.getState_PrimitiveId()), ''));
out.viasAfterClear = afterClear.length;
out.watchSurvivedClear = WATCH.map(id => ({ id, alive: afterClear.indexOf(id) >= 0 }));

// ---- 4) 布线（engine-default 口径：opt=2 + rules，不传 classes）----
const props = {
  optimization: 2,
  cornerStyle: 0,
  existingPrimitiveMode: 'keep',
  engineConfig: {
    layers: sigLayers.map(id => ({ id, use: 'signal' })),
    rules: { clearance: 7, padClearance: 8, viaPadGap: 8, holeToHole: 12, via: { d: 23.62, h: 11.81 } },
  },
};
const t0 = Date.now();
let jobId = null, jobState = null;
try {
  const h = await eda.pcb_Document.startAutoRouting(props);
  jobId = h && h.jobId;
  if (!jobId) throw new Error('无 jobId');
  for (let i = 0; i < 600; i++) {
    await sleep(1000);
    const st = peelVal(await eda.pcb_Document.getAutoJobStatus(jobId));
    jobState = st && st.state;
    if (jobState === 'completed' || jobState === 'failed' || jobState === 'canceled') break;
  }
} catch (e) { out.routeErr = errStr(e); }
out.route = { jobId: !!jobId, state: jobState, ms: Date.now() - t0 };

const lines = (peelVal(await eda.pcb_PrimitiveLine.getAll().catch(() => [])) || []);
out.lines = lines.length;
const nets = {};
for (const l of lines) { const n = safe(() => l.getState_Net(), null); if (n) nets[n] = 1; }
out.routedNets = Object.keys(nets).sort();

// ---- 5) DRC：暴力收集所有带 obj1/obj2 的节点（不预设形状）----
let drc = null;
try { drc = peelVal(await eda.pcb_Drc.check(false, false, true)); }
catch (e) { out.drcErr = errStr(e); }
const leaves = [];
(function walk(node, depth) {
  if (!node || depth > 9) return;
  if (Array.isArray(node)) { for (let i = 0; i < node.length && i < 400; i++) walk(node[i], depth + 1); return; }
  if (typeof node !== 'object') return;
  if (node.obj1 !== undefined || node.obj2 !== undefined) { leaves.push(node); return; }
  for (const k of Object.keys(node)) { const v = node[k]; if (v && typeof v === 'object') walk(v, depth + 1); }
})(drc, 0);
out.drcLeaves = leaves.length;
const byName = {};
for (const lf of leaves) {
  const k = String(lf.obj || '?');
  byName[k] = (byName[k] || 0) + 1;
}
out.drcByName = byName;
out.drcWatch = leaves.filter(lf => WATCH.indexOf(lf.id1) >= 0 || WATCH.indexOf(lf.id2) >= 0)
  .map(lf => ({ obj: lf.obj, obj1: lf.obj1, obj2: lf.obj2, min: lf.minDistance, need: lf.shouldBe, layer: lf.layer }));

// ---- 6) 收尾：删禁布区 + 确认孔还在 ----
if (out.mode === 'keepout') {
  try {
    const rids = (peelVal(await eda.pcb_PrimitiveRegion.getAll()) || [])
      .map(r => safe(() => String(r.getState_PrimitiveId()), '')).filter(Boolean);
    if (rids.length) { await eda.pcb_PrimitiveRegion.delete(rids); }
    out.regionsDeleted = rids.length;
    await sleep(400);
    out.regionsLeft = (peelVal(await eda.pcb_PrimitiveRegion.getAll()) || []).length;
  } catch (e) { out.regionDelErr = errStr(e); }
}
const finalVias = (peelVal(await eda.pcb_PrimitiveVia.getAll().catch(() => [])) || [])
  .map(v => safe(() => String(v.getState_PrimitiveId()), ''));
out.viasFinal = finalVias.length;
out.watchAliveFinal = WATCH.map(id => ({ id, alive: finalVias.indexOf(id) >= 0 }));
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    js = (JS.replace("%MODE%", json.dumps(MODE))
            .replace("%WATCH%", json.dumps(WATCH))
            .replace("%PROJECT%", json.dumps(PROJECT_UUID))
            .replace("%PCB%", json.dumps(PCB_UUID)))
    v = b.invoke(sid, js, timeout=540)
    print(json.dumps(v, ensure_ascii=False, indent=1))
finally:
    b.close_session(sid)

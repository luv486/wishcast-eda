# -*- coding: utf-8 -*-
"""G34 决定性实验：保留盘中孔 + 加禁布区 → 布线还撞不撞？

到此为止的事实（逐步排除，每一步都用探针顶掉上一个假设）：
  1725：4 个孔 getAll 读得到、net=GND、dia24/hole12 ⇒「封装内图元不可见」不成立。
  1730：几何中心与 U1(SOIC-8 ...-EP2.0) 重合、落在 EPAD 内、全板仅此 4 个 24/12
        ⇒ 它们是**散热焊盘上的 2×2 盘中孔**。
  1750：① 只删引擎孔(23.6/11.8)时这 4 个完好保留；
        ② 全删后 DRC 立刻 50 条 Connection Error ⇒ 这就是「删孔毁工程」的机制；
        ③ 保留它们时 DRC 报 `SMD Pad to Via 0mil`，报文里 **isInSameComponent: true**
           —— 盘中孔到自己的焊盘 0mil 是**设计如此**，属 DRC 口径噪声，不是缺陷。

那 `Track to Via 0mil` 到底怎么来的？本实验一次跑完给出答案：
  1) 先快照「预存在的孔」= 不是引擎打的那批；
  2) 只删引擎孔，**保留盘中孔**（修掉我们自己的破坏性清铜）；
  3) 给每个盘中孔在两个信号层各加一块禁止布线区（孔半径 + 6mil）；
  4) 布线（opt=2 + rules，engine-default 口径）→ DRC；
  5) 按错误类型分桶：`Track to Via` 撞到这 4 个孔的、`SMD Pad to Via` 同类封装的；
  6) 删掉禁布区并复核已删，最后确认 4 个孔仍在（防「删孔式通过」）。

用法：python tools/pcb_probe/2026-12-12_1760_保留盘中孔加禁布区.py
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

ARGV = sys.argv[1:]
MODE = ARGV.pop(0) if ARGV and ARGV[0] in ("keepout", "nokeepout") else "keepout"
PROJECT_UUID = ARGV[0] if len(ARGV) > 0 else "6f1afa37b2eb41b089cc945b11ee91c8"
PCB_UUID = ARGV[1] if len(ARGV) > 1 else "74a2e23d83edfa80"
WATCH = ["d1005aac1c07fba5e%d" % i for i in (36, 37, 38, 39)]

JS = r"""
const out = { mode: %MODE% };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 240);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
const WATCH = %WATCH%;
const snapVias = async () => {
  const vs = peelVal(await eda.pcb_PrimitiveVia.getAll().catch(() => [])) || [];
  return vs.map(v => {
    const a = (typeof v.toAsync === 'function') ? v.toAsync() : v;
    return { id: safe(() => String(a.getState_PrimitiveId()), ''),
             dia: safe(() => Number(a.getState_Diameter()), NaN),
             net: safe(() => a.getState_Net(), null),
             x: safe(() => Number(a.getState_X()), NaN),
             y: safe(() => Number(a.getState_Y()), NaN) };
  }).filter(v => v.id && Number.isFinite(v.x));
};

let opened = false;
for (let a = 0; a < 4 && !opened; a++) {
  try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
  for (let i = 0; i < 12; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(700);
  }
}
if (!opened) { out.error = '工程未打开'; return out; }
let tab = await eda.dmt_EditorControl.openDocument(%PCB%);
if (tab) await eda.dmt_EditorControl.waitForDocumentReady(tab);
await sleep(900);

const sigLayers = (peelVal(await eda.pcb_Layer.getAllLayers()) || [])
  .filter(l => l.type === 'SIGNAL' && l.layerStatus !== 0).map(l => l.id);

// ---- 1) 预存在的孔 = 24/12 那 4 个（引擎孔是 23.62/11.81）----
const before = await snapVias();
const keep = before.filter(v => Math.abs(v.dia - 24) < 0.3);
out.before = { total: before.length, keep: keep.length };
out.keepIds = keep.map(v => v.id);
out.watchAllKept = WATCH.every(id => keep.some(v => v.id === id));

// ---- 2) 只删引擎孔 ----
let delEngine = 0;
try {
  const ids = before.filter(v => Math.abs(v.dia - 24) >= 0.3).map(v => v.id);
  if (ids.length) { await eda.pcb_PrimitiveVia.delete(ids); delEngine = ids.length; }
} catch (e) { out.delErr = errStr(e); }
try {
  const lids = (peelVal(await eda.pcb_PrimitiveLine.getAll()) || []).map(l => safe(() => l.getState_PrimitiveId(), '')).filter(Boolean);
  if (lids.length) await eda.pcb_PrimitiveLine.delete(lids);
  out.delLines = lids.length;
} catch (e) { out.delLineErr = errStr(e); }
await sleep(500);
const mid = await snapVias();
out.afterSelectiveClear = { total: mid.length, watchAlive: WATCH.filter(id => mid.some(v => v.id === id)).length };

// ---- 3) 给每个盘中孔加禁布区（孔半径 + 6mil）；nokeepout 组跳过 ----
const regs = [];
if (out.mode !== 'nokeepout') for (const v of keep) {
  const half = v.dia / 2 + 6;
  for (const ly of sigLayers) {
    try {
      const poly = eda.pcb_MathPolygon.createPolygon(
        ['R', v.x - half, v.y - half, half * 2, half * 2, 0, 0]);
      const reg = peelVal(await eda.pcb_PrimitiveRegion.create(ly, poly, [5], 'g34-ko', 6, false));
      const rid = reg ? safe(() => String(reg.getState_PrimitiveId()), null) : null;
      regs.push({ via: v.id, layer: ly, ok: !!rid, rid });
    } catch (e) { regs.push({ via: v.id, layer: ly, err: errStr(e) }); }
  }
}
out.regions = { made: regs.filter(r => r.ok).length, failed: regs.filter(r => r.err).length,
                detail: regs.slice(0, 8), total: (peelVal(await eda.pcb_PrimitiveRegion.getAll().catch(() => [])) || []).length };

// ---- 4) 布线（engine-default 口径）----
const props = { optimization: 2, cornerStyle: 0, existingPrimitiveMode: 'keep',
  engineConfig: { layers: sigLayers.map(id => ({ id, use: 'signal' })),
    rules: { clearance: 7, padClearance: 8, viaPadGap: 8, holeToHole: 12, via: { d: 23.62, h: 11.81 } } } };
const t0 = Date.now();
let jobState = null;
try {
  const h = await eda.pcb_Document.startAutoRouting(props);
  const jobId = h && h.jobId;
  if (!jobId) throw new Error('无 jobId');
  for (let i = 0; i < 500; i++) {
    await sleep(1000);
    const st = peelVal(await eda.pcb_Document.getAutoJobStatus(jobId));
    jobState = st && st.state;
    if (jobState === 'completed' || jobState === 'failed' || jobState === 'canceled') break;
  }
} catch (e) { out.routeErr = errStr(e); }
out.route = { state: jobState, ms: Date.now() - t0 };

const lines = peelVal(await eda.pcb_PrimitiveLine.getAll().catch(() => [])) || [];
const nets = {};
for (const l of lines) { const n = safe(() => l.getState_Net(), null); if (n) nets[n] = 1; }
out.lines = lines.length; out.nets = Object.keys(nets).sort();

// ---- 5) DRC：按 errorObjType 精确读（1750 已验证形状：list[].explanation.errData）----
let drc = null;
try { drc = peelVal(await eda.pcb_Drc.check(false, false, true)); }
catch (e) { out.drcErr = errStr(e); }
const errs = [];
(function walk(node, depth) {
  if (!node || depth > 9) return;
  if (Array.isArray(node)) { for (let i = 0; i < node.length && i < 400; i++) walk(node[i], depth + 1); return; }
  if (typeof node !== 'object') return;
  if (node.errorObjType && node.explanation && node.explanation.errData) { errs.push(node); return; }
  for (const k of Object.keys(node)) { const v = node[k]; if (v && typeof v === 'object') walk(v, depth + 1); }
})(drc, 0);
out.drcTotal = errs.length;
const by = {};
for (const e of errs) { by[e.errorObjType] = (by[e.errorObjType] || 0) + 1; }
out.drcByType = by;
const hitWatch = errs.filter(e => WATCH.indexOf(e.explanation.errData.obj1) >= 0 || WATCH.indexOf(e.explanation.errData.obj2) >= 0);
out.drcWatchCount = hitWatch.length;
out.drcWatch = hitWatch.slice(0, 10).map(e => ({
  type: e.errorObjType, same: e.explanation.errData.isInSameComponent,
  obj1: e.explanation.errData.obj1Suffix, obj2: e.explanation.errData.obj2Suffix,
  min: e.explanation.errData.minDistance, need: e.explanation.param && e.explanation.param.shouldBe,
  layer: e.layer }));

// ---- 6) 收尾：删禁布区 + 确认孔仍在 ----
try {
  const rids = (peelVal(await eda.pcb_PrimitiveRegion.getAll().catch(() => [])) || [])
    .map(r => safe(() => String(r.getState_PrimitiveId()), '')).filter(Boolean);
  if (rids.length) await eda.pcb_PrimitiveRegion.delete(rids);
  out.regionsDeleted = rids.length;
  await sleep(400);
  out.regionsLeft = (peelVal(await eda.pcb_PrimitiveRegion.getAll().catch(() => [])) || []).length;
} catch (e) { out.regDelErr = errStr(e); }
const fin = await snapVias();
out.final = { total: fin.length, watchAlive: WATCH.filter(id => fin.some(v => v.id === id)).length };
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    js = (JS.replace("%MODE%", json.dumps(MODE)).replace("%WATCH%", json.dumps(WATCH))
            .replace("%PROJECT%", json.dumps(PROJECT_UUID))
            .replace("%PCB%", json.dumps(PCB_UUID)))
    v = b.invoke(sid, js, timeout=540)
    print(json.dumps(v, ensure_ascii=False, indent=1))
finally:
    b.close_session(sid)

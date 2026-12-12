# -*- coding: utf-8 -*-
"""G34 分支调查：`clearCopper` 删「全部过孔」会不会把封装自带的盘中孔删掉？

1740 的 base 组暴露了一个更要紧的事：`clearCopper` 删了 29 个孔，其中 4 个是
U1 EPAD 上的 24/12 盘中孔，删完 `getAll` 读回 0 个，DRC 从「撞孔」变成另 9 条错。
这正是 2026-12-10 那次「删一个孔，DRC 1→7 条，工程报废」的同型事故 ——
只不过这次是**批量**删，而且每跑一档都会删一次。

本探针分四段，不改盘（不 save，关掉即还原）：
  A) 现状：多少孔，其中 24/12 的（盘中孔）有几个；
  B) 只删走线，不动孔 → 孔数应不变；
  C) 只删 23.6/11.8 的（引擎孔），保留 24/12 → 看盘中孔是否还在；
  D) 跑一次 DRC，把**原始报文**整段打出来（前一段的探针把 obj/obj1 猜错了形状）。

用法：python tools/pcb_probe/2026-12-12_1750_删孔影响与DRC原样.py [PROJECT_UUID] [PCB_UUID]
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = sys.argv[1] if len(sys.argv) > 1 else "6f1afa37b2eb41b089cc945b11ee91c8"
PCB_UUID = sys.argv[2] if len(sys.argv) > 2 else "74a2e23d83edfa80"

JS = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 240);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
const snap = async () => {
  const vs = peelVal(await eda.pcb_PrimitiveVia.getAll().catch(() => [])) || [];
  const arr = vs.map(v => {
    const a = (typeof v.toAsync === 'function') ? v.toAsync() : v;
    return { id: safe(() => String(a.getState_PrimitiveId()), ''),
             dia: safe(() => Number(a.getState_Diameter()), NaN),
             hole: safe(() => Number(a.getState_HoleDiameter()), NaN),
             net: safe(() => a.getState_Net(), null) };
  });
  return { total: arr.length,
           inPad: arr.filter(v => Math.abs(v.dia - 24) < 0.2),
           engine: arr.filter(v => Math.abs(v.dia - 23.6) < 0.2),
           all: arr };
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
const tab = await eda.dmt_EditorControl.openDocument(%PCB%);
if (tab) await eda.dmt_EditorControl.waitForDocumentReady(tab);
await sleep(900);

// A) 现状
const a0 = await snap();
out.A = { total: a0.total, inPad: a0.inPad.length, engine: a0.engine.length,
          inPadIds: a0.inPad.map(v => v.id), inPadDims: a0.inPad.map(v => [v.dia, v.hole]) };

// B) 只删走线
let lineDel = 0;
try {
  const ids = (peelVal(await eda.pcb_PrimitiveLine.getAll()) || []).map(l => safe(() => l.getState_PrimitiveId(), '')).filter(Boolean);
  if (ids.length) { await eda.pcb_PrimitiveLine.delete(ids); lineDel = ids.length; }
} catch (e) { out.lineDelErr = errStr(e); }
await sleep(400);
const b1 = await snap();
out.B = { deletedLines: lineDel, total: b1.total, inPad: b1.inPad.length };

// C) 只删引擎孔（23.6/11.8），保留 24/12
let engDel = 0;
try {
  const ids = b1.engine.map(v => v.id).filter(Boolean);
  if (ids.length) { await eda.pcb_PrimitiveVia.delete(ids); engDel = ids.length; }
} catch (e) { out.engDelErr = errStr(e); }
await sleep(400);
const c1 = await snap();
out.C = { deletedEngineVias: engDel, total: c1.total, inPad: c1.inPad.length,
          inPadAlive: c1.inPad.map(v => v.id),
          stillThere: a0.inPad.every(v => c1.all.some(q => q.id === v.id)) };

// D) DRC 原样：只保留前 3 组、每组前 2 条叶子，整段结构打出来
let drc = null;
try { drc = peelVal(await eda.pcb_Drc.check(false, false, true)); }
catch (e) { out.drcErr = errStr(e); }
out.D = { rootType: Array.isArray(drc) ? 'array' : typeof drc,
          rootLen: Array.isArray(drc) ? drc.length : null };
try {
  out.D.raw = JSON.parse(JSON.stringify(drc, (k, v) => {
    if (typeof v === 'string' && v.length > 160) return v.slice(0, 160) + '…';
    return v;
  }).slice ? JSON.stringify(drc).slice(0, 6000) : 'x');
} catch (e) { out.D.rawErr = errStr(e); }
// 结构骨架：组名 + count + 第一条叶子的字段名
if (Array.isArray(drc)) {
  out.D.groups = drc.slice(0, 4).map(g => ({
    keys: Object.keys(g || {}),
    name: g && g.name,
    count: g && g.count,
    listLen: g && g.list ? g.list.length : null,
    first: g && g.list && g.list[0] ? Object.keys(g.list[0]) : null,
  }));
  const g0 = drc.find(g => g && g.list && g.list.length);
  if (g0 && g0.list[0]) {
    try { out.D.leaf0 = JSON.parse(JSON.stringify(g0.list[0], (k, v) =>
      (typeof v === 'string' && v.length > 200) ? v.slice(0, 200) + '…' : v)); } catch (e) {}
  }
}
// E) 已删的孔会不会被恢复：再等 2s 看总数
await sleep(2000);
const e1 = await snap();
out.E = { total: e1.total, inPad: e1.inPad.length };
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    js = JS.replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%PCB%", json.dumps(PCB_UUID))
    v = b.invoke(sid, js, timeout=420)
    print(json.dumps(v, ensure_ascii=False, indent=1))
finally:
    b.close_session(sid)

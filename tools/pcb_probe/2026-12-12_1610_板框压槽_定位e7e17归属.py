# -*- coding: utf-8 -*-
"""G32 板框压槽：查清 `Board Outline to Slot Region (e0 ↔ e7e17)` 里那个槽是什么。

背景（2026-12-11 out/ds1_v5）：
  该错 7/7 线宽档全有，minDistance 2.6mil，要求 >= 11.8mil；
  同时 `slotCount=0`、`scanSlotHazards` 也一个没扫到 —— 说明槽的存储形态
  不是「带 SLOT 孔的焊盘」，也不是「封装源码里 layerId=12 的 FILL」。

本探针只读，做四件事：
  1) 复现 DRC，按产品口径（errorObjType + explanation.errData）展开，取该错的 id2；
  2) 逐类枚举板上图元（Pad/Via/Fill/Region/Polyline/Line/Arc/Pour），
     找出 id 尾部匹配 e7e17 的对象，打印类型、层、包围盒；
  3) 用 lib_Footprint.getGeometry 拿每个器件的 pads[].slotSize 与 fullBBox
     —— 这是 0.3.99 的官方几何接口，带槽尺寸，比解封装源码可靠；
  4) 报板框（layer=11）矩形与上述槽的距离，验证 2.6mil 从哪来。

用法：python tools/pcb_probe/2026-12-12_1610_板框压槽_定位e7e17归属.py
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "c2f620cc584e460db0b40a5f9f8f5aa5"   # out/ds1_v5

JS = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 220);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };

const flattenDrc = (node, acc, depth) => {
  if (!node || depth > 8) return acc;
  if (Array.isArray(node)) { for (const x of node) flattenDrc(x, acc, depth + 1); return acc; }
  if (typeof node !== 'object') return acc;
  if (node.errorObjType || node.errorType) {
    const p = (node.explanation && node.explanation.param) || {};
    const ed = (node.explanation && node.explanation.errData) || {};
    acc.push({
      obj: node.errorObjType || null, rule: node.ruleName || null, layer: node.layer || null,
      obj1: node.obj1 ? (node.obj1.suffix || node.obj1.typeName || null) : null,
      obj2: node.obj2 ? (node.obj2.suffix || node.obj2.typeName || null) : null,
      type1: ed.obj1Type || null, type2: ed.obj2Type || null,
      id1: ed.obj1 || null, id2: ed.obj2 || null,
      min: p.minDistance || null, shouldBe: p.shouldBe || null,
      pos: node.pos || (ed && ed.position) || null,
    });
    return acc;
  }
  for (const k of Object.keys(node)) {
    if (k === 'parentId' || k === 'objs' || k === 'visible' || k === 'title' || k === 'id') continue;
    flattenDrc(node[k], acc, depth + 1);
  }
  return acc;
};

// ---- 打开工程与 PCB ----
let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
  for (let i = 0; i < 15; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
}
if (!opened) { out.error = '工程未打开'; return out; }
let pcbs = [];
try { pcbs = peelVal(await eda.dmt_Pcb.getAllPcbsInfo()) || []; } catch (e) { out.pcbListErr = errStr(e); }
if (!pcbs.length) { out.error = '工程里没有 PCB'; return out; }
const tabId = await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
await sleep(1200);

// ---- 1) DRC 复现，取板框压槽那条 ----
let errs = [];
try {
  const r = peelVal(await eda.pcb_Drc.check(false, false, true));
  if (Array.isArray(r)) for (const g of r) flattenDrc(g, errs, 0);
} catch (e) { out.drcErr = errStr(e); }
out.drcByName = {};
for (const e of errs) out.drcByName[e.obj || '?'] = (out.drcByName[e.obj || '?'] || 0) + 1;
out.slotErrs = errs.filter(e => /Slot Region/i.test(String(e.obj || ''))).slice(0, 5);

// ---- 2) 逐类枚举，按 id 尾匹配 ----
const wantIds = new Set();
for (const e of out.slotErrs) { if (e.id1) wantIds.add(String(e.id1)); if (e.id2) wantIds.add(String(e.id2)); }
out.wantIds = Array.from(wantIds);

const bboxOf = (o) => {
  const b = safe(() => o.getState_BBox && o.getState_BBox(), null);
  if (b) return b;
  const x = safe(() => o.getState_X(), null), y = safe(() => o.getState_Y(), null);
  return (x == null || y == null) ? null : { x0: x, y0: y, x1: x, y1: y };
};

const kinds = [
  ['pcb_PrimitivePad', eda.pcb_PrimitivePad],
  ['pcb_PrimitiveVia', eda.pcb_PrimitiveVia],
  ['pcb_PrimitiveFill', eda.pcb_PrimitiveFill],
  ['pcb_PrimitiveRegion', eda.pcb_PrimitiveRegion],
  ['pcb_PrimitivePolyline', eda.pcb_PrimitivePolyline],
  ['pcb_PrimitiveLine', eda.pcb_PrimitiveLine],
  ['pcb_PrimitiveArc', eda.pcb_PrimitiveArc],
  ['pcb_PrimitivePour', eda.pcb_PrimitivePour],
  ['pcb_PrimitivePoured', eda.pcb_PrimitivePoured],
];
out.counts = {};
const matches = [];
const outlines = [];
for (const [name, api] of kinds) {
  let all = [];
  try { all = peelVal(await api.getAll()) || []; } catch (e) { out.counts[name] = 'err: ' + errStr(e); continue; }
  out.counts[name] = all.length;
  for (const o of all) {
    const id = safe(() => o.getState_PrimitiveId(), null);
    const layer = safe(() => o.getState_Layer(), null);
    const bb = bboxOf(o);
    if (name === 'pcb_PrimitivePolyline' && Number(layer) === 11) {
      outlines.push({ id: String(id || ''), bb });
    }
    const sid = String(id || '');
    const hit = Array.from(wantIds).some(w => sid === w || sid.endsWith(w) || w.endsWith(sid));
    if (hit) {
      matches.push({ kind: name, id: sid, layer,
        net: safe(() => o.getState_Net(), null),
        hole: safe(() => o.getState_Hole(), null),
        bb });
    }
  }
}
out.matches = matches;
out.outlines = outlines.slice(0, 6);

// ---- 3) 官方几何接口：每器件 pads[].slotSize / fullBBox ----
const comps = safe(() => null, null);
let compList = [];
try { compList = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || []; } catch (e) { out.compsErr = errStr(e); }
out.comps = compList.length;
const compInfo = [];
for (const c of compList) {
  const ref = safe(() => c.getState_Designator(), null);
  const fp = safe(() => c.getState_Footprint(), null);
  const x = safe(() => c.getState_X(), null), y = safe(() => c.getState_Y(), null);
  const rot = safe(() => c.getState_Rotation(), null);
  const item = { ref, x, y, rot, fp: fp ? fp.uuid : null };
  if (fp && fp.uuid) {
    try {
      const g = await eda.lib_Footprint.getGeometry(fp.uuid, fp.libraryUuid);
      const geo = peelVal(g) || g;
      if (geo) {
        item.fullBBox = geo.fullBBox || null;
        item.bodyBBox = geo.bodyBBox || null;
        item.pads = (geo.pads || []).map(p => ({
          num: p.padNumber != null ? String(p.padNumber) : null,
          layers: p.layerIds, bbox: p.bbox,
          hole: p.holeDiameter != null ? p.holeDiameter : null,
          slot: p.slotSize || null,
        }));
        item.slotPads = item.pads.filter(p => p.slot);
      } else item.geoNote = 'getGeometry 返回空';
    } catch (e) { item.geoErr = errStr(e); }
  }
  compInfo.push(item);
}
out.compInfo = compInfo;

// ---- 4) 板面 FILL/REGION 全表（含层与包围盒），按层 12=多层 过滤可疑槽 ----
const suspect = [];
for (const [name, api] of kinds) {
  if (!/Fill|Region/.test(name)) continue;
  let all = [];
  try { all = peelVal(await api.getAll()) || []; } catch (e) { continue; }
  for (const o of all) {
    const bb = bboxOf(o);
    if (!bb) continue;
    suspect.push({ kind: name, id: String(safe(() => o.getState_PrimitiveId(), '') || ''),
      layer: safe(() => o.getState_Layer(), null),
      w: +(bb.x1 - bb.x0).toFixed(2), h: +(bb.y1 - bb.y0).toFixed(2),
      cx: +((bb.x0 + bb.x1) / 2).toFixed(2), cy: +((bb.y0 + bb.y1) / 2).toFixed(2) });
  }
}
out.suspects = suspect.slice(0, 40);
out.suspectsTotal = suspect.length;
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    v = b.invoke(sid, JS.replace("%PROJECT%", json.dumps(PROJECT_UUID)), timeout=300)
    print(json.dumps(v, ensure_ascii=False, indent=1)[:20000])
finally:
    b.close_session(sid)

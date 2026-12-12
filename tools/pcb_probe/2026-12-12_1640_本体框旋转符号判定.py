# -*- coding: utf-8 -*-
"""G32：用 DRC 当裁判，定「封装本体框」的旋转正负号。

问题（2026-12-12）：
  板框要在「焊盘 bbox + 100mil」之外，还把器件本体（0.96 OLED 模块含 4 个安装孔）
  包进来，否则 DRC 报 `Board Outline to Slot Region 2.6mil`。
  本体框来自 lib_Footprint.getGeometry().fullBBox，是**封装本地坐标**，得按
  getState_Rotation() 旋转；但这个旋转的正/负号（顺时针/逆时针）没写在文档里。
  我先按「两种符号取包络」保守实现，结果 DS1 那个偏在原点一侧的框被拉成
  2080mil 宽（out/ds1_v6 板框 57.93×34.33mm，比 v5 的 31.92×28.41 大一倍）。

本探针在**废弃工程 out/ds1_v5** 上做（失败实验，可随便改图）：
  对每个候选（不加本体 / +rot / -rot）画一次板框、跑一次 DRC，
  统计 `Board Outline to Slot Region` 与总错数。哪个候选在这条上清零，哪个符号就是对的。

用法：python tools/pcb_probe/2026-12-12_1640_本体框旋转符号判定.py
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "c2f620cc584e460db0b40a5f9f8f5aa5"   # out/ds1_v5（失败实验，允许改）

JS = r"""
const out = { cands: [] };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };

const flattenDrc = (node, acc, depth) => {
  if (!node || depth > 8) return acc;
  if (Array.isArray(node)) { for (const x of node) flattenDrc(x, acc, depth + 1); return acc; }
  if (typeof node !== 'object') return acc;
  if (node.errorObjType || node.errorType) {
    const p = (node.explanation && node.explanation.param) || {};
    acc.push({ obj: node.errorObjType || null, min: p.minDistance || null, shouldBe: p.shouldBe || null });
    return acc;
  }
  for (const k of Object.keys(node)) {
    if (k === 'parentId' || k === 'objs' || k === 'visible' || k === 'title' || k === 'id') continue;
    flattenDrc(node[k], acc, depth + 1);
  }
  return acc;
};
const drcFlat = async () => {
  const r = peelVal(await eda.pcb_Drc.check(false, false, true));
  const acc = [];
  if (Array.isArray(r)) for (const g of r) flattenDrc(g, acc, 0);
  return acc;
};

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
try { pcbs = peelVal(await eda.dmt_Pcb.getAllPcbsInfo()) || []; } catch (e) {}
if (!pcbs.length) { out.error = '工程里没有 PCB'; return out; }
const tabId = await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
await sleep(1200);

// 删旧板框（layer 11）
const clearOutlines = async () => {
  const all = peelVal(await eda.pcb_PrimitivePolyline.getAll()) || [];
  const ids = all.filter(p => safe(() => p.getState_Layer(), null) === 11)
    .map(p => safe(() => p.getState_PrimitiveId(), null)).filter(Boolean);
  if (ids.length) { peelVal(await eda.pcb_PrimitivePolyline.delete(ids)); await sleep(500); }
  return ids.length;
};
const drawRect = async (r) => {
  const poly = eda.pcb_MathPolygon.createPolygon(
    [r[0], r[1], 'L', r[2], r[1], r[2], r[3], r[0], r[3], r[0], r[1]]);
  const ok = !!peelVal(await eda.pcb_PrimitivePolyline.create('', 11, poly, 0.2, false));
  await sleep(400);
  return ok;
};

// 焊盘 bbox
const edgeBoxOf = (p) => {
  const x = safe(() => p.getState_X(), null), y = safe(() => p.getState_Y(), null);
  if (x == null || y == null) return null;
  const rot = Number(safe(() => p.getState_Rotation(), 0)) || 0;
  const raw = safe(() => p.getState_Pad(), null);
  let w = 0, h = 0;
  if (Array.isArray(raw)) { w = Number(raw[1]) || 0; h = (raw.length > 2 ? Number(raw[2]) : 0) || w; }
  else if (typeof raw === 'number') { w = h = raw; }
  const a = rot * Math.PI / 180;
  const hw = (Math.abs(Math.cos(a)) * w + Math.abs(Math.sin(a)) * h) / 2;
  const hh = (Math.abs(Math.sin(a)) * w + Math.abs(Math.cos(a)) * h) / 2;
  return [x - hw, y - hh, x + hw, y + hh];
};
const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
let px0 = Infinity, py0 = Infinity, px1 = -Infinity, py1 = -Infinity;
for (const p of pads) {
  const b = edgeBoxOf(p); if (!b) continue;
  px0 = Math.min(px0, b[0]); py0 = Math.min(py0, b[1]);
  px1 = Math.max(px1, b[2]); py1 = Math.max(py1, b[3]);
}
out.padBBox = [px0, py0, px1, py1].map(v => +v.toFixed(1));

// 每器件本体框（本地 → 板坐标），两种符号各算一份
const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
const bodyA = [], bodyB = [], notes = [];
for (const c of comps) {
  const ref = safe(() => c.getState_Designator(), null);
  const fp = safe(() => c.getState_Footprint(), null);
  const ax = Number(safe(() => c.getState_X(), null));
  const ay = Number(safe(() => c.getState_Y(), null));
  const rot = Number(safe(() => c.getState_Rotation(), 0)) || 0;
  if (!fp || !fp.uuid || !Number.isFinite(ax) || !Number.isFinite(ay)) continue;
  let geo = null;
  for (const libId of [fp.libraryUuid, 'project']) {
    try { const g = peelVal(await eda.lib_Footprint.getGeometry(fp.uuid, libId)); if (g && g.fullBBox) { geo = g.fullBBox; break; } } catch (e) {}
  }
  if (!geo) { notes.push(ref + ':无几何'); continue; }
  const loc = [geo.minX, geo.minY, geo.maxX, geo.maxY];
  const mk = (sgn) => {
    const a = sgn * rot * Math.PI / 180, ca = Math.cos(a), sa = Math.sin(a);
    const xs = [], ys = [];
    for (const p of [[loc[0], loc[1]], [loc[2], loc[1]], [loc[2], loc[3]], [loc[0], loc[3]]]) {
      xs.push(ax + ca * p[0] - sa * p[1]);
      ys.push(ay + sa * p[0] + ca * p[1]);
    }
    return [Math.min.apply(null, xs), Math.min.apply(null, ys), Math.max.apply(null, xs), Math.max.apply(null, ys)];
  };
  bodyA.push({ ref, box: mk(1).map(v => +v.toFixed(1)) });
  bodyB.push({ ref, box: mk(-1).map(v => +v.toFixed(1)) });
}
out.notes = notes;
out.bodyAll = bodyA.map((b, i) => ({ ref: b.ref, A: b.box, B: bodyB[i].box }));
out.ds1 = bodyA.filter(b => b.ref === 'DS1');

const union = (base, list) => {
  let r = base.slice();
  for (const it of list) {
    r = [Math.min(r[0], it.box[0]), Math.min(r[1], it.box[1]),
         Math.max(r[2], it.box[2]), Math.max(r[3], it.box[3])];
  }
  return r.map(v => +v.toFixed(1));
};
const M = 100;
const rectOf = (b) => [b[0] - M, b[1] - M, b[2] + M, b[3] + M].map(v => +v.toFixed(1));
const cands = [
  { name: 'pads-only', rect: rectOf([px0, py0, px1, py1]) },
  { name: 'pads+bodyA(+rot)', rect: rectOf(union([px0, py0, px1, py1], bodyA)) },
  { name: 'pads+bodyB(-rot)', rect: rectOf(union([px0, py0, px1, py1], bodyB)) },
];

for (const cd of cands) {
  await clearOutlines();
  const ok = await drawRect(cd.rect);
  const errs = await drcFlat();
  const byName = {};
  for (const e of errs) byName[e.obj || '?'] = (byName[e.obj || '?'] || 0) + 1;
  cd.drawn = ok;
  cd.total = errs.length;
  cd.byName = byName;
  cd.slotDetail = errs.filter(e => /slot region/i.test(String(e.obj || ''))).slice(0, 3);
  cd.sizeMm = [((cd.rect[2] - cd.rect[0]) * 0.0254).toFixed(2),
               ((cd.rect[3] - cd.rect[1]) * 0.0254).toFixed(2)];
  out.cands.push(cd);
}
out.padRectMm = [(px1 - px0 + 2 * M) * 0.0254, (py1 - py0 + 2 * M) * 0.0254].map(v => +v.toFixed(2));
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    v = b.invoke(sid, JS.replace("%PROJECT%", json.dumps(PROJECT_UUID)), timeout=420)
    print(json.dumps(v, ensure_ascii=False, indent=1)[:9000])
finally:
    b.close_session(sid)

# -*- coding: utf-8 -*-
"""G32 修正：用「板上丝印线段」算器件真实占地，替掉「封装 fullBBox + 猜旋转方向」。

为什么换源（2026-12-12）：
  · 封装 fullBBox 是**封装本地坐标**，要配旋转才能放到板上。旋转的正负号（顺/逆时针）
    各封装不一致，我按「两种符号取包络」保守处理，结果 DS1 那个偏在原点一侧的框
    被拉成 2080mil 宽（实测 out/ds1_v6 板框 57.93×34.33mm，比 v5 的 31.92×28.41 大一倍）。
  · 而封装在板上画了多少丝印，`pcb_PrimitiveLine.getAll()` 里本来就有——板坐标、无需变换。

本探针只读，回答：
  1) pcb_PrimitiveLine 的对象有哪些 getState_* 可读，线段两端怎么取；
  2) 全部丝印线（layer 3/4）的并集包围盒，是否覆盖 DS1 本体（≈ x 1655..2739, y -1843..-739）；
  3) 用「焊盘 ∪ 丝印」重算板框（+100mil），与 v6 的 57.93×34.33 对比，看能瘦回多少。

用法：python tools/pcb_probe/2026-12-12_1630_丝印线求器件占地.py
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "d9333d0778e541f2b3110a260950b9bc"   # out/ds1_v6

JS = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };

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

// ① 线段可读字段：把常见 getter 全试一遍
const lines = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
out.lineCount = lines.length;
const probeGetters = ['getState_X', 'getState_Y', 'getState_X1', 'getState_Y1', 'getState_X2', 'getState_Y2',
  'getState_StartX', 'getState_StartY', 'getState_EndX', 'getState_EndY',
  'getState_Layer', 'getState_Width', 'getState_Length', 'getState_PrimitiveId', 'getState_LineType',
  'getState_Points', 'getState_Path'];
out.sample = [];
for (const ln of lines.slice(0, 3)) {
  const o = {};
  for (const g of probeGetters) {
    try { const v = ln[g]; if (typeof v === 'function') o[g] = safe(() => ln[g](), 'ERR'); } catch (e) {}
  }
  o.typeofKeys = Object.keys(ln).slice(0, 12);
  o.protoMethods = (() => { try { return Object.getOwnPropertyNames(Object.getPrototypeOf(ln)).slice(0, 40); } catch (e) { return null; } })();
  out.sample.push(o);
}

// ② 各层线段包围盒 + 全量并集
const byLayer = {};
let ux0 = Infinity, uy0 = Infinity, ux1 = -Infinity, uy1 = -Infinity;
const layerOf = (ln) => safe(() => ln.getState_Layer(), null);
const segBox = (ln) => {
  const a = [safe(() => ln.getState_X(), null), safe(() => ln.getState_Y(), null)];
  const b = [safe(() => ln.getState_X1(), null) || safe(() => ln.getState_X2(), null),
             safe(() => ln.getState_Y1(), null) || safe(() => ln.getState_Y2(), null)];
  if (a[0] == null || a[1] == null || b[0] == null || b[1] == null) return null;
  return [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[0], b[0]), Math.max(a[1], b[1])];
};
for (const ln of lines) {
  const bb = segBox(ln);
  if (!bb) continue;
  const L = Number(layerOf(ln));
  const s = byLayer[L] || (byLayer[L] = { n: 0, box: [Infinity, Infinity, -Infinity, -Infinity] });
  s.n++;
  s.box[0] = Math.min(s.box[0], bb[0]); s.box[1] = Math.min(s.box[1], bb[1]);
  s.box[2] = Math.max(s.box[2], bb[2]); s.box[3] = Math.max(s.box[3], bb[3]);
  if (L === 3 || L === 4) {
    ux0 = Math.min(ux0, bb[0]); uy0 = Math.min(uy0, bb[1]);
    ux1 = Math.max(ux1, bb[2]); uy1 = Math.max(uy1, bb[3]);
  }
}
out.byLayer = byLayer;
out.silkUnion = Number.isFinite(ux0) ? [ux0, uy0, ux1, uy1].map(v => +v.toFixed(2)) : null;

// ③ 焊盘并集 → 两种口径的板框
const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
let px0 = Infinity, py0 = Infinity, px1 = -Infinity, py1 = -Infinity;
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
for (const p of pads) {
  const b = edgeBoxOf(p);
  if (!b) continue;
  px0 = Math.min(px0, b[0]); py0 = Math.min(py0, b[1]);
  px1 = Math.max(px1, b[2]); py1 = Math.max(py1, b[3]);
}
const mm = (v) => +(v * 0.0254).toFixed(2);
const pack = (b, M) => ({ rect: [b[0] - M, b[1] - M, b[2] + M, b[3] + M].map(v => +v.toFixed(1)),
  sizeMm: [mm(b[2] - b[0] + 2 * M), mm(b[3] - b[1] + 2 * M)] });
const padOnly = [px0, py0, px1, py1];
const withSilk = out.silkUnion
  ? [Math.min(px0, ux0), Math.min(py0, uy0), Math.max(px1, ux1), Math.max(py1, uy1)]
  : padOnly;
out.padBBox = pack(padOnly, 100);
out.padSilkBBox = pack(withSilk, 100);
out.delta = withSilk.map((v, i) => +(v - padOnly[i]).toFixed(1));
out.pads = pads.length;
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    v = b.invoke(sid, JS.replace("%PROJECT%", json.dumps(PROJECT_UUID)), timeout=300)
    print(json.dumps(v, ensure_ascii=False, indent=1)[:8000])
finally:
    b.close_session(sid)

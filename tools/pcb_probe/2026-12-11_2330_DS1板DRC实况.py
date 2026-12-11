# -*- coding: utf-8 -*-
"""DS1 v3 板 DRC 实况：失败后不重跑布线，只读现场。

背景：`out/ds1_v3` 原理图全绿（17/17 放置、54/54 引脚、11/11 网络），
PCB 三轮布局 × 线宽阶梯仍未过 DRC，报错被 `JSON.stringify(...).slice(0,240)`
截断在 viaFix 中间；drcBlockers 又没落盘 → 现场等于没留下。

本探针打开该工程、打开已有 PCB、只跑 DRC，把每条错的对象类型/规则/实测间距/
坐标全量打出来，并对每条 Via-Pad 0mil 追加：焊盘网络、焊盘/过孔坐标、过孔网络。

用法：python tools/pcb_probe/2026-12-11_2330_DS1板DRC实况.py
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "6cf38fc6c2164578b45bc7e0e9479ce2"

JS = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 220);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
const flattenDrc = (node, acc, depth) => {
  if (!node || typeof node !== 'object' || depth > 6) return acc;
  if (Array.isArray(node)) { for (const k of node) flattenDrc(k, acc, depth + 1); return acc; }
  if (node.type1 && node.type2) { acc.push(node); return acc; }
  if (node.name && Array.isArray(node.list)) {
    for (const k of node.list) flattenDrc(k, acc, depth + 1);
    return acc;
  }
  for (const k of Object.keys(node)) flattenDrc(node[k], acc, depth + 1);
  return acc;
};

// 打开工程
let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
  for (let i = 0; i < 15; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
}
out.opened = opened;
if (!opened) { out.error = '工程未打开'; return out; }

let pcbs = [];
try { pcbs = peelVal(await eda.dmt_Pcb.getAllPcbsInfo()) || []; } catch (e) { out.pcbListErr = errStr(e); }
out.pcbs = pcbs.map(p => ({ name: p.name, uuid: p.uuid }));
if (!pcbs.length) { out.error = '工程里没有 PCB'; return out; }

const tabId = await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
await sleep(1000);

// 板框与图元规模（判断这是不是"跑完的那块板"）
const lines = peelVal(await eda.pcb_PrimitiveLine.getAll().catch(() => [])) || [];
const vias = peelVal(await eda.pcb_PrimitiveVia.getAll().catch(() => [])) || [];
const pads = peelVal(await eda.pcb_PrimitivePad.getAll().catch(() => [])) || [];
out.scale = { lines: lines.length, vias: vias.length, pads: pads.length };

// DRC 全量
let errs = [];
try {
  const r = peelVal(await eda.pcb_Drc.check(false, false, true));
  errs = Array.isArray(r) ? flattenDrc(r, [], 0) : [];
} catch (e) { out.drcErr = errStr(e); }
out.drcTotal = errs.length;
out.drcByName = {};
for (const e of errs) {
  const k = String(e.obj || '?');
  out.drcByName[k] = (out.drcByName[k] || 0) + 1;
}

// 每条错：给全字段 + 若是 Via-Pad 追加对象实况
const isVia = (t) => /via/i.test(String(t || ''));
const isPad = (t) => /pad/i.test(String(t || ''));
const items = [];
for (const e of errs.slice(0, 40)) {
  const it = { obj: e.obj, type1: e.type1, type2: e.type2,
    id1: e.id1, id2: e.id2, min: e.minDistance, shouldBe: e.shouldBe,
    layer: e.layer, pos: e.pos, net1: e.net1, net2: e.net2 };
  let viaId = null, padId = null;
  if (isVia(e.type1) && isPad(e.type2)) { viaId = e.id1; padId = e.id2; }
  else if (isPad(e.type1) && isVia(e.type2)) { viaId = e.id2; padId = e.id1; }
  if (padId) {
    try {
      const pad = await eda.pcb_PrimitivePad.get(padId);
      if (pad) {
        it.pad = {
          net: safe(() => pad.getState_Net(), null),
          layer: safe(() => pad.getState_Layer(), null),
          number: safe(() => pad.getState_PadNumber ? pad.getState_PadNumber() : null, null),
          x: safe(() => pad.getState_X ? pad.getState_X() : null, null),
          y: safe(() => pad.getState_Y ? pad.getState_Y() : null, null),
          shape: safe(() => pad.getState_PadShape ? pad.getState_PadShape() : null, null),
          w: safe(() => pad.getState_Width ? pad.getState_Width() : null, null),
          h: safe(() => pad.getState_Height ? pad.getState_Height() : null, null),
          holeR: safe(() => pad.getState_HoleRadius ? pad.getState_HoleRadius() : null, null),
        };
      } else it.pad = 'get() 无对象';
    } catch (err) { it.padErr = errStr(err); }
  }
  if (viaId) {
    try {
      const via = await eda.pcb_PrimitiveVia.get(viaId);
      if (via) {
        it.via = {
          net: safe(() => via.getState_Net(), null),
          x: safe(() => via.getState_X ? via.getState_X() : null, null),
          y: safe(() => via.getState_Y ? via.getState_Y() : null, null),
          r: safe(() => via.getState_ViaRadius ? via.getState_ViaRadius() : null, null),
          holeR: safe(() => via.getState_HoleRadius ? via.getState_HoleRadius() : null, null),
        };
      } else it.via = 'get() 无对象';
    } catch (err) { it.viaErr = errStr(err); }
  }
  items.push(it);
}
out.items = items;
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    code = JS.replace("%PROJECT%", json.dumps(PROJECT_UUID))
    v = b.invoke(sid, code, timeout=240)
    print(json.dumps(v, ensure_ascii=False, indent=2))
finally:
    b.close_session(sid)

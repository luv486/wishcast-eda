# -*- coding: utf-8 -*-
"""G32：查 DS1（0.96 OLED 模块）封装里的机械孔能否读到，以及 getDocumentSource 为何失效。

离线已知（out/ds1_v4/manufacturing/project.epro2 的 .epru 里）：
  DS1 有 4 个 layerId=12 的 CIRCLE FILL，本地坐标 (±458.66, -956.69) / (±458.66, -19.69)，
  半径 45.276mil —— 即模块四角的安装孔，离信号焊盘很远。
  板框按「焊盘 bbox + 100mil」生成时会直接从孔上切过去（DRC 2.6mil / 需 11.8mil）。

本探针在真机回答三件事：
  1) lib_Footprint.getDocumentSource(DS1.fp, DS1.libUuid) 有没有返回、里面有没有 FILL 12；
  2) lib_Footprint.getGeometry 用 fp.libraryUuid 与 'project' 两种库地址分别返回什么；
  3) 板上 96 个焊盘里是否有 PAD 带 SLOT 孔（scanSlotHazards 只认这种，v5 报了 0）。

用法：python tools/pcb_probe/2026-12-12_1620_DS1模块安装孔可读性.py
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

// 找 DS1
let compList = [];
try { compList = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || []; } catch (e) { out.compsErr = errStr(e); }
let ds = null;
for (const c of compList) {
  if (safe(() => c.getState_Designator(), null) === 'DS1') { ds = c; break; }
}
if (!ds) { out.error = '没找到 DS1'; return out; }
const fp = safe(() => ds.getState_Footprint(), null);
const pid = safe(() => ds.getState_PrimitiveId(), null);
out.ds1 = { x: safe(() => ds.getState_X(), null), y: safe(() => ds.getState_Y(), null),
  rot: safe(() => ds.getState_Rotation(), null), pid,
  fpUuid: fp && fp.uuid, fpLib: fp && fp.libraryUuid, fpName: fp && fp.name };

// 板上 DS1 焊盘
const pins = safe(() => null, null);
try { out.ds1.pins = (peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [])
  .map(q => ({ num: safe(() => q.getState_PadNumber(), null),
               x: safe(() => q.getState_X(), null), y: safe(() => q.getState_Y(), null),
               hole: safe(() => q.getState_Hole(), null), pad: safe(() => q.getState_Pad(), null) })); }
catch (e) { out.ds1.pinsErr = errStr(e); }

// ① getDocumentSource
if (fp && fp.uuid) {
  try {
    const src = peelVal(await eda.lib_Footprint.getDocumentSource(fp.uuid, fp.libraryUuid));
    out.src = { type: typeof src, len: src ? String(src).length : 0 };
    if (src) {
      const lines = String(src).split('\n');
      out.src.lineCount = lines.length;
      const types = {};
      let slotLines = [];
      for (const line of lines) {
        const cut = line.indexOf('||');
        if (cut < 0) continue;
        let head = null;
        try { head = JSON.parse(line.slice(0, cut)); } catch (e) { continue; }
        types[head.type] = (types[head.type] || 0) + 1;
        if (head.type === 'FILL') {
          let body = null;
          try { body = JSON.parse(line.slice(cut + 2).replace(/\|\s*$/, '')); } catch (e) {}
          if (body && body.layerId === 12) slotLines.push(body.path);
        }
      }
      out.src.types = types;
      out.src.slotCount = slotLines.length;
      out.src.slots = slotLines.slice(0, 6);
      out.src.head = lines.slice(0, 2);
    }
  } catch (e) { out.srcErr = errStr(e); }
  // ② getGeometry 两种库地址
  for (const libId of [fp.libraryUuid, 'project']) {
    try {
      const g = peelVal(await eda.lib_Footprint.getGeometry(fp.uuid, libId));
      const geo = g || null;
      out['geo_' + libId] = geo ? {
        pads: (geo.pads || []).length,
        slots: (geo.pads || []).filter(p => p.slotSize).length,
        fullBBox: geo.fullBBox || null,
      } : 'undefined';
    } catch (e) { out['geoErr_' + libId] = errStr(e); }
  }
}

// ③ 全板焊盘里的 SLOT 孔
const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
const slotPads = [];
for (const p of pads) {
  const h = safe(() => p.getState_Hole(), null);
  if (!h) continue;
  const kind = Array.isArray(h) ? String(h[0] || '') : String(h.type || '');
  if (!/slot/i.test(kind)) continue;
  slotPads.push({ num: safe(() => p.getState_PadNumber(), null), net: safe(() => p.getState_Net(), null),
    kind, size: Array.isArray(h) ? [h[1], h[2]] : [h.width, h.height],
    x: safe(() => p.getState_X(), null), y: safe(() => p.getState_Y(), null) });
}
out.padsTotal = pads.length;
out.slotPads = slotPads.slice(0, 10);
out.slotPadsTotal = slotPads.length;
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    v = b.invoke(sid, JS.replace("%PROJECT%", json.dumps(PROJECT_UUID)), timeout=300)
    print(json.dumps(v, ensure_ascii=False, indent=1)[:12000])
finally:
    b.close_session(sid)

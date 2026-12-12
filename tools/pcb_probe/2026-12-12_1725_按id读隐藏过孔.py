# -*- coding: utf-8 -*-
"""G34 第二步：按 DRC 给的 id 精确读这 4 个「看不见的 GND 过孔」。

v10 的落盘里它们每次都出现，且 id 极有规律：
  d1005aac1c07fba5 e36 / e37 / e38 / e39
（同一前缀 + 递增后缀 = 封装内部的过孔阵列，GND，位于 U3 散热焊盘区）

只读，不改板。用法：
  python tools/pcb_probe/2026-12-12_1725_按id读隐藏过孔.py <PROJECT_UUID> <PCB_UUID> [id1,id2,...]
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = sys.argv[1] if len(sys.argv) > 1 else "6f1afa37b2eb41b089cc945b11ee91c8"
PCB_UUID = sys.argv[2] if len(sys.argv) > 2 else "74a2e23d83edfa80"
IDS = (sys.argv[3].split(",") if len(sys.argv) > 3 else
       ["d1005aac1c07fba5e%d" % i for i in (36, 37, 38, 39)])

JS = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 240);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
const IDS = %IDS%;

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
await sleep(1000);

// getAll 基线：这些 id 在不在里面
const allVias = peelVal(await eda.pcb_PrimitiveVia.getAll().catch(() => [])) || [];
const visIds = {};
for (const v of allVias) visIds[String(safe(() => v.getState_PrimitiveId(), ''))] = 1;
out.getAllVias = allVias.length;

// 每个 id 三问：类型？bbox？属性？
out.items = [];
for (const id of IDS) {
  const rec = { id, inGetAll: !!visIds[id] };
  try { rec.primType = await eda.pcb_Primitive.getPrimitiveTypeByPrimitiveId(id); }
  catch (e) { rec.primTypeErr = errStr(e); }
  try {
    const bb = await eda.pcb_Primitive.getPrimitivesBBox([id]);
    rec.bbox = bb ? [bb.minX, bb.minY, bb.maxX, bb.maxY] : null;
  } catch (e) { rec.bboxErr = errStr(e); }
  let obj = null;
  try { obj = await eda.pcb_Primitive.getPrimitiveByPrimitiveId(id); }
  catch (e) { rec.primErr = errStr(e); }
  if (!obj) {
    try { obj = await eda.pcb_PrimitiveVia.get(id); rec.byViaGet = true; }
    catch (e) { rec.viaGetErr = errStr(e); }
  }
  if (obj) {
    const a = (typeof obj.toAsync === 'function') ? obj.toAsync() : obj;
    rec.state = {
      type: safe(() => a.getState_PrimitiveType(), null),
      net: safe(() => a.getState_Net(), null),
      x: safe(() => a.getState_X(), null),
      y: safe(() => a.getState_Y(), null),
      diameter: safe(() => a.getState_Diameter(), null),
      holeSize: safe(() => a.getState_HoleSize(), null),
      parent: safe(() => a.getState_ParentPrimitiveId(), null),
    };
    try { rec.methods = Object.getOwnPropertyNames(Object.getPrototypeOf(a)).filter(k => /^getState_/.test(k)); } catch (e) {}
  } else { rec.objNull = true; }
  out.items.push(rec);
}

// 现有区域图元：板上有没有禁布区
try {
  const regs = peelVal(await eda.pcb_PrimitiveRegion.getAll()) || [];
  out.regions = regs.length;
} catch (e) { out.regionErr = errStr(e); }
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    js = (JS.replace("%PROJECT%", json.dumps(PROJECT_UUID))
            .replace("%PCB%", json.dumps(PCB_UUID))
            .replace("%IDS%", json.dumps(IDS)))
    v = b.invoke(sid, js, timeout=300)
    print(json.dumps(v, ensure_ascii=False, indent=1))
finally:
    b.close_session(sid)

# -*- coding: utf-8 -*-
"""G34 第一步：DRC 点名的「看不见的图元」能不能按 id 读出来。

背景（out/ds1_v9、out/ds1_v10）：
  失败时最好一档只剩 2~4 条错，全是 `(SW)/(COMP)/(VOUT) ↔ (GND): e14e3x`，
  `e14e3x` 是封装内部图元，`pcb_PrimitiveVia.getAll()` 读不到（数量对不上），
  布线引擎当那儿是空的，直接把线画过去。

处置方向取决于一个事实：**按 DRC 给的 id 能不能取到它、能不能拿到坐标**。
  能 → 布线前登记成障碍；不能 → 退到「只剩这类错就重布这一档」。

只读，不改板。用法：
  python tools/pcb_probe/2026-12-12_1720_隐藏图元可读性.py <PROJECT_UUID> [PCB_UUID]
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

const allVias = peelVal(await eda.pcb_PrimitiveVia.getAll().catch(() => [])) || [];
const allPads = peelVal(await eda.pcb_PrimitivePad.getAll().catch(() => [])) || [];
const viaIds = {};
for (const v of allVias) viaIds[String(safe(() => v.getState_PrimitiveId(), ''))] = 1;
out.getAll = { vias: allVias.length, pads: allPads.length };

let drc = null;
try { drc = peelVal(await eda.pcb_Drc.check(false, false, true)); } catch (e) { out.drcErr = errStr(e); }
const leaves = [];
(function walk(node, depth) {
  if (!node || depth > 8) return;
  if (Array.isArray(node)) { for (let i = 0; i < node.length && i < 300; i++) walk(node[i], depth + 1); return; }
  if (typeof node !== 'object') return;
  if (node.id1 || node.id2) { leaves.push(node); return; }
  for (const k of Object.keys(node)) { const v = node[k]; if (v && typeof v === 'object') walk(v, depth + 1); }
})(drc, 0);
out.drcLeafCount = leaves.length;

const probes = [];
const seen = {};
for (const lf of leaves) {
  if (probes.length >= 4) break;
  for (const [idk, tk] of [['id2', 'type2'], ['id1', 'type1']]) {
    const id = lf[idk]; if (!id || seen[id]) continue;
    const typeName = String(lf[tk] || '');
    if (!/via|pad/i.test(typeName)) continue;
    if (probes.length >= 4) continue;
    seen[id] = 1;
    const rec = { id, drcType: typeName, len: String(id).length,
      inGetAllVias: !!viaIds[String(id)],
      label: idk === 'id1' ? lf.obj1 : lf.obj2,
      err: lf.obj, min: lf.minDistance, shouldBe: lf.shouldBe, layer: lf.layer };
    try { rec.primType = await eda.pcb_Primitive.getPrimitiveTypeByPrimitiveId(id); }
    catch (e) { rec.primTypeErr = errStr(e); }
    try {
      const bb = await eda.pcb_Primitive.getPrimitivesBBox([id]);
      rec.bbox = bb ? [bb.minX, bb.minY, bb.maxX, bb.maxY] : null;
    } catch (e) { rec.bboxErr = errStr(e); }
    let obj = null;
    try { obj = await eda.pcb_Primitive.getPrimitiveByPrimitiveId(id); }
    catch (e) { rec.primErr = errStr(e); }
    if (!obj && /via/i.test(typeName)) {
      try { obj = await eda.pcb_PrimitiveVia.get(id); rec.viaGetOk = true; } catch (e) { rec.viaGetErr = errStr(e); }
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
      try { rec.methods = Object.getOwnPropertyNames(Object.getPrototypeOf(a)).filter(k => /^getState_/.test(k)).slice(0, 20); } catch (e) {}
    } else { rec.objNull = true; }
    probes.push(rec);
  }
}
out.probes = probes;
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    js = JS.replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%PCB%", json.dumps(PCB_UUID))
    v = b.invoke(sid, js, timeout=520)
    print(json.dumps(v, ensure_ascii=False, indent=1))
finally:
    b.close_session(sid)

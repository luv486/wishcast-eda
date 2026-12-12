# -*- coding: utf-8 -*-
"""G34 第三步：这 4 个 GND 孔到底谁放上去的？

1725 探针推翻了「封装内图元 getAll 读不到」的假设 —— 它们 inGetAll=True、
parent=null、net=GND、diameter=24、四点构成 1mm 见方。既然读得到，就说明
布线引擎**理论上**应该知道它们在那儿，那 0mil 撞上去的成因另有其事。

本探针只读，回答：
  1) 全板 29 个孔的网/坐标/孔径，这 4 个是否孤立成簇；
  2) 它们坐落在哪个器件底下（含 EPAD 焊盘 bbox）；
  3) 该区域附近有哪些焊盘（是否与 EPAD 重叠 → 盘中孔特征）；
  4) 器件清单（位号/封装/坐标），用于判断是 LDO 的散热孔阵列还是引擎自己打的过孔。

用法：python tools/pcb_probe/2026-12-12_1730_四孔归属.py <PROJECT_UUID> <PCB_UUID>
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = sys.argv[1] if len(sys.argv) > 1 else "6f1afa37b2eb41b089cc945b11ee91c8"
PCB_UUID = sys.argv[2] if len(sys.argv) > 2 else "74a2e23d83edfa80"
TARGETS = ["d1005aac1c07fba5e%d" % i for i in (36, 37, 38, 39)]

JS = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 240);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
const T = %TARGETS%;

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

// 1) 所有孔
const vias = peelVal(await eda.pcb_PrimitiveVia.getAll().catch(() => [])) || [];
out.vias = vias.map(v => {
  const a = (typeof v.toAsync === 'function') ? v.toAsync() : v;
  return {
    id: safe(() => a.getState_PrimitiveId(), null),
    net: safe(() => a.getState_Net(), null),
    x: safe(() => +(Number(a.getState_X())).toFixed(2), null),
    y: safe(() => +(Number(a.getState_Y())).toFixed(2), null),
    dia: safe(() => a.getState_Diameter(), null),
    hole: safe(() => a.getState_HoleDiameter(), null),
    type: safe(() => a.getState_ViaType(), null),
    parent: safe(() => a.getState_ParentPrimitiveId(), null),
  };
});

// 2) 器件
const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
out.comps = comps.map(c => ({
  ref: safe(() => String(c.getState_Designator() || ''), ''),
  x: safe(() => +(Number(c.getState_X())).toFixed(2), null),
  y: safe(() => +(Number(c.getState_Y())).toFixed(2), null),
  rot: safe(() => c.getState_Rotation(), null),
  fp: safe(() => { const f = c.getState_Footprint(); return f ? f.name : null; }, null),
  pid: safe(() => c.getState_PrimitiveId(), null),
})).filter(c => c.ref);

// 3) 焊盘：只留目标区附近的（±120mil），含网/尺寸/父器件
const vx = []; for (const id of T) { const v = out.vias.find(q => q.id === id); if (v) vx.push(v); }
let cx = 0, cy = 0;
if (vx.length) { for (const v of vx) { cx += v.x; cy += v.y; } cx /= vx.length; cy /= vx.length; }
out.center = [ +cx.toFixed(2), +cy.toFixed(2) ];

const pads = peelVal(await eda.pcb_PrimitivePad.getAll().catch(() => [])) || [];
const near = [];
for (const p of pads) {
  const a = (typeof p.toAsync === 'function') ? p.toAsync() : p;
  const x = safe(() => Number(a.getState_X()), null);
  const y = safe(() => Number(a.getState_Y()), null);
  if (x === null || y === null) continue;
  if (Math.abs(x - cx) > 150 || Math.abs(y - cy) > 150) continue;
  near.push({
    num: safe(() => String(a.getState_PadNumber ? a.getState_PadNumber() : ''), ''),
    net: safe(() => a.getState_Net(), null),
    x: +x.toFixed(2), y: +y.toFixed(2),
    parent: safe(() => a.getState_ParentPrimitiveId(), null),
  });
}
out.padsNear = near;

// 4) 目标孔到最近焊盘的距离（判断是不是「盘中孔/紧贴焊盘」）
const dist = (a, b) => Math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2).toFixed(2);
out.targetToPad = vx.map(v => {
  let best = null;
  for (const p of near) { const d = +dist(v, p); if (!best || d < best.d) best = { d, num: p.num, net: p.net, parent: p.parent }; }
  return { id: v.id, net: v.net, at: [v.x, v.y], nearestPad: best };
});
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    js = (JS.replace("%PROJECT%", json.dumps(PROJECT_UUID))
            .replace("%PCB%", json.dumps(PCB_UUID))
            .replace("%TARGETS%", json.dumps(TARGETS)))
    v = b.invoke(sid, js, timeout=360)
    print(json.dumps(v, ensure_ascii=False, indent=1))
finally:
    b.close_session(sid)

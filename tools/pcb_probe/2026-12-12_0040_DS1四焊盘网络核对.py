# -*- coding: utf-8 -*-
"""DS1（OLED 模块）在 PCB 侧的 4 个焊盘是否各自带网络。

验收要求（DS1 那一轮定的）：DS1 的 device 必须是模块件、PCB 侧 4 个焊盘
必须各带网络（GND / VCC3 / SCL / SDA），且结论里不能出现 unwired_refs。

"有 4 个焊盘"不等于"接上了"：焊盘存在但网络为空时，布局引擎不知道它归谁，
只能随机摆，功能等于没有——而原理图 DRC 与 PCB DRC 都查不出来。

用法：python tools/pcb_probe/2026-12-12_0040_DS1四焊盘网络核对.py <PROJECT_UUID>
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = sys.argv[1] if len(sys.argv) > 1 else "108ac3386ed84698b70be995cd418da8"

JS = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 220);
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
const pcbs = peelVal(await eda.dmt_Pcb.getAllPcbsInfo()) || [];
const tabId = await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
await sleep(1200);

// 器件清单：找 DS1，拿它的 pid 再按 pid 取焊盘
const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
const found = [];
for (const c of comps) {
  const ref = safe(() => String(c.getState_Designator() || ''), '');
  if (!ref) continue;
  found.push({ ref, pid: safe(() => c.getState_PrimitiveId(), null),
    x: safe(() => c.getState_X(), null), y: safe(() => c.getState_Y(), null),
    device: safe(() => c.getState_DeviceName ? c.getState_DeviceName() : null, null) });
}
out.components = found.length;
const ds = found.filter(c => c.ref === 'DS1');
out.ds1 = ds;
if (!ds.length) { out.error = '板上没有 DS1'; return out; }

// 全板焊盘按 pid 反查（getAllPinsByPrimitiveId 在部分版本返回空，双路兜底）
let pins = [];
try { pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(ds[0].pid)) || []; } catch (e) { out.pinsErr = errStr(e); }
out.pinsByPid = pins.length;
if (!pins.length) {
  // 兜底：全板焊盘逐个问 parent
  const all = peelVal(await eda.pcb_PrimitivePad.getAll().catch(() => [])) || [];
  out.allPads = all.length;
  pins = all.filter(p => {
    const pid = safe(() => p.getState_ParentPrimitiveId ? p.getState_ParentPrimitiveId() : null, null);
    return pid && String(pid) === String(ds[0].pid);
  });
  out.pinsByScan = pins.length;
}
out.ds1Pads = pins.map(p => ({
  num: safe(() => p.getState_PadNumber ? p.getState_PadNumber() : null, null),
  net: safe(() => p.getState_Net(), null),
  x: safe(() => p.getState_X(), null),
  y: safe(() => p.getState_Y(), null),
  layer: safe(() => p.getState_Layer(), null),
  id: safe(() => p.getState_PrimitiveId(), null),
}));
out.ds1PadCount = out.ds1Pads.length;
out.ds1PadsWithNet = out.ds1Pads.filter(p => p.net && String(p.net).trim() !== '').length;

// 全板悬空（无网络）焊盘统计：这是"器件在板上但没接线"的物理证据
const all = peelVal(await eda.pcb_PrimitivePad.getAll().catch(() => [])) || [];
const netless = all.filter(p => {
  const n = safe(() => p.getState_Net(), '');
  return !n || String(n).trim() === '';
});
out.totalPads = all.length;
out.netlessPads = netless.length;
out.netlessSample = netless.slice(0, 12).map(p => ({
  num: safe(() => p.getState_PadNumber ? p.getState_PadNumber() : null, null),
  x: safe(() => p.getState_X(), null), y: safe(() => p.getState_Y(), null),
}));
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    code = JS.replace("%PROJECT%", json.dumps(PROJECT_UUID))
    v = b.invoke(sid, code, timeout=300)
    print(json.dumps(v, ensure_ascii=False, indent=2))
finally:
    b.close_session(sid)

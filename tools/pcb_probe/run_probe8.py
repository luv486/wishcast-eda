# -*- coding: utf-8 -*-
"""PCB 探针第八发：多层板场景——层启用 + 内层布线 + GND 内层平面。

API 证据（api-types.d.ts）：
- pcb_Layer.setTheNumberOfCopperLayers(2|4|...|32)：新建 PCB 默认 2 层铜箔；
  设 4 层新增 INNER_1(15)/INNER_2(16)（官方示例同款流程）
- EPCB_LayerStatus：0=NOT_USED(停用) 1=SHOW 2=HIDDEN；autoRouting props.layers
  只认启用层（layerStatus !== NOT_USED），停用层被静默忽略
- pcb_Layer.setLayerVisible(layer, ...)：切换层可见性——能否把停用内层翻成启用，
  无文档明示，本次实测
- pcb_Layer.getAllLayers() -> IPCB_LayerItem[]（id/name/type/layerStatus/locked）
- pcb_Layer.getTheNumberOfCopperLayers()
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "534c8f8685174a1dba13f0ff0033967d"
SCH_UUID = "88f6735453474881"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);

// ---- 0) 开工程 + 建 PCB + 关联 + 打开 + 导入 ----
let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
  for (let i = 0; i < 10; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
  if (!opened) await sleep(1500);
}
if (!opened) { out.error = '工程打不开'; return out; }
const pcbUuid = await eda.dmt_Pcb.createPcb();
await eda.dmt_Project.waitForReady();
const boardName = await eda.dmt_Board.createBoard(%SCH%, pcbUuid);
await eda.dmt_Project.waitForReady();
const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
const imported = peelVal(await eda.pcb_Document.importChanges(undefined, true)) || false;
if (!imported) { out.error = '导入失败'; return out; }
out.pre = { pcbUuid, boardName, imported };

// ---- 1) 层清单（改层数前）----
const readLayers = async () => {
  const all = peelVal(await eda.pcb_Layer.getAllLayers()) || [];
  return {
    copper: peelVal(await eda.pcb_Layer.getTheNumberOfCopperLayers()),
    signal: all.filter(l => l.type === 'SIGNAL')
               .map(l => ({ id: l.id, name: l.name, status: l.layerStatus })),
  };
};
try { out.layersBefore = await readLayers(); } catch (e) { out.layersErr = errStr(e); }

// ---- 2) 设 4 层铜箔 ----
let setOk = false;
try { setOk = !!peelVal(await eda.pcb_Layer.setTheNumberOfCopperLayers(4)); }
catch (e) { out.setLayersErr = errStr(e); }
out.setLayers4 = setOk;
await sleep(1000);
try { out.layersAfter4 = await readLayers(); } catch (e) {}

// ---- 3) 内层若停用，试 setLayerVisible 能否启用 ----
const inner = (out.layersAfter4 ? out.layersAfter4.signal : []).find(l => l.id === 15);
if (inner && inner.status === 0) {
  try {
    const vis = peelVal(await eda.pcb_Layer.setLayerVisible(15));
    await sleep(500);
    const now = ((await readLayers()).signal).find(l => l.id === 15);
    out.visibleToggle = { called: vis, statusAfter: now ? now.status : null };
  } catch (e) { out.visibleToggle = { err: errStr(e) }; }
}

// ---- 4) 布局（作业模型）→ bbox → 板框 ----
let layoutJob = null;
try {
  const h = peelVal(await eda.pcb_Document.startAutoLayout());
  layoutJob = h && h.jobId;
} catch (e) { out.layoutErr = errStr(e); }
let layoutState = null;
if (layoutJob) {
  for (let i = 0; i < 120; i++) {
    await sleep(1500);
    try {
      const st = peelVal(await eda.pcb_Document.getAutoJobStatus(layoutJob));
      if (!st) continue;
      layoutState = st.state;
      if (st.state === 'completed' || st.state === 'failed' || st.state === 'canceled') break;
    } catch (e) {}
  }
}
out.layout = { state: layoutState };

let bbox = null;
try {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  const xs = pads.map(p => p.x).filter(v => typeof v === 'number');
  const ys = pads.map(p => p.y).filter(v => typeof v === 'number');
  if (xs.length) bbox = { x0: Math.min(...xs), y0: Math.min(...ys),
                          x1: Math.max(...xs), y1: Math.max(...ys) };
} catch (e) { out.bboxErr = errStr(e); }
out.bbox = bbox;
let outlineOk = false, rect = null;
if (bbox) {
  const M = 100;
  rect = [bbox.x0 - M, bbox.y0 - M, bbox.x1 + M, bbox.y1 + M];
  try {
    const polygon = eda.pcb_MathPolygon.createPolygon(
      [rect[0], rect[1], 'L', rect[2], rect[1], rect[2], rect[3], rect[0], rect[3], rect[0], rect[1]]);
    outlineOk = !!peelVal(await eda.pcb_PrimitivePolyline.create('', 11, polygon, 0.2, false));
  } catch (e) { out.outlineErr = errStr(e); }
}
out.outline = { ok: outlineOk, rect };
if (!outlineOk) { out.error = '板框失败'; return out; }

// ---- 5) 布线：props.layers 传"当前启用信号层"（含内层，若已启用）----
const enabledSignal = (await readLayers()).signal
  .filter(l => l.status !== 0).map(l => l.id);
out.enabledSignal = enabledSignal;
let routing = null;
try {
  const r = peelVal(await eda.pcb_Document.autoRouting(
    enabledSignal.length ? { optimization: 1, cornerStyle: 0, layers: enabledSignal }
                         : { optimization: 1, cornerStyle: 0 }));
  routing = { success: r && r.success, done: r && r.successNetsCount,
              total: r && r.totalNetsCount, failed: r && r.failedNets, ms: r && r.duration };
} catch (e) { out.routeErr = errStr(e); }
out.routing = routing;

// ---- 6) 分层走线统计（内层是否真吃到走线）----
let tracksByLayer = null, viaCount = null;
try {
  const lines = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
  const by = {};
  for (const l of lines) { by[l.layer] = (by[l.layer] || 0) + 1; }
  tracksByLayer = by;
  const vias = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
  viaCount = vias.length;
} catch (e) { out.statErr = errStr(e); }
out.tracksByLayer = tracksByLayer;
out.viaCount = viaCount;

// ---- 7) GND 内层平面尝试（若层 15 启用）----
const innerEnabled = (await readLayers()).signal.find(l => l.id === 15 && l.status !== 0);
if (innerEnabled && rect) {
  try {
    const pg = eda.pcb_MathPolygon.createPolygon(
      [rect[0], rect[1], 'L', rect[2], rect[1], rect[2], rect[3], rect[0], rect[3], rect[0], rect[1]]);
    const made = !!peelVal(await eda.pcb_PrimitivePour.create(
      'GND', 15, pg, 'solid', false, 'gnd_plane_inner', 5, 10, false));
    const poured = peelVal(await eda.pcb_PrimitivePour.rebuildCopperRegionsByLayer(15)) || [];
    out.innerPlane = { created: made, poured: poured.length };
  } catch (e) { out.innerPlane = { err: errStr(e) }; }
} else {
  out.innerPlane = { skipped: innerEnabled ? 'no rect' : 'inner layer not enabled' };
}

// ---- 8) DRC ----
let drc = null;
try {
  const r = peelVal(await eda.pcb_Drc.check(false, false, true));
  drc = Array.isArray(r) ? r.map(g => ({ name: g.name, count: (g.list || []).length })) : r;
} catch (e) { drc = errStr(e); }
out.drc = drc;

// ---- 9) 清理（探针不交付）----
try { await eda.dmt_Project.waitForReady().catch(() => false);
  await eda.dmt_Board.deleteBoard(boardName); } catch (e) {}
try { await eda.dmt_Project.waitForReady().catch(() => false);
  await eda.dmt_Pcb.deletePcb(pcbUuid); } catch (e) {}

out.verdict = (setOk && layoutState === 'completed' && routing && routing.done > 0)
            ? 'PASS' : 'PARTIAL';
return out;
"""

CODE = CODE.replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%SCH%", json.dumps(SCH_UUID))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=600)
    finally:
        b.close_session(sid)

    (OUT_DIR / "probe8_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for k in ["verdict", "pre", "layersBefore", "setLayers4", "layersAfter4",
              "visibleToggle", "layout", "outline", "enabledSignal", "routing",
              "tracksByLayer", "viaCount", "innerPlane", "drc"]:
        v = res.get(k)
        if v is not None:
            print(f"{k}: {json.dumps(v, ensure_ascii=False)[:240]}")
    for k in ["layersErr", "setLayersErr", "bboxErr", "outlineErr", "routeErr",
              "statErr", "error"]:
        if res.get(k):
            print(f"!! {k}: {res[k]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

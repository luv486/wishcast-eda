# -*- coding: utf-8 -*-
"""PCB 探针第七发：生产级增量——布线参数化 + GND 双面覆铜 + 丝印 + DRC 复查 + BOM/坐标。

API 证据（api-types.d.ts 逐条核对）：
- pcb_Document.autoRouting(props)：optimization 1=布通率优先(COMPLETION)，0=FASTER，
  2=ULTRA_FAST 仅作业模型（阻塞接口传 2 直接报错）；cornerStyle 0=45度/1=90度；
  RoutingNets 可传网络名数组；已有导线处理 existingPrimitiveMode 默认保留
- pcb_PrimitivePour.create(net, layer, polygon, pourFillMethod?, preserveSilos?,
  pourName?, pourPriority?, lineWidth?, primitiveLock?)：pourFillMethod 是字符串
  枚举 'solid'|'45grid'|'90grid'；官方示例 create('', 1, polygon, 'solid', ...)
- pcb_PrimitivePour.rebuildAllCopperRegions() -> Array<IPCB_PrimitivePoured>：灌铜重建，
  另有 rebuildCopperRegionsByLayer；覆铜结果(Poured)本身无 create，只能重建生成
- pcb_PrimitiveString.create(layer, x, y, text, fontFamily, fontSize, lineWidth,
  alignMode, rotation, reverse, expansion, mirror, primitiveLock)：顶层丝印=3，
  alignMode 1-9（5=中心），官方示例 ('default', 45, 6, 3, 0, false, 0, false, false)
- pcb_ManufactureData.getBomFile(fileName, 'xlsx'|'csv', ...)
- pcb_ManufactureData.getPickAndPlaceFile(fileName, 'xlsx'|'csv', unit)：unit 为字符串
  枚举 ESYS_Unit.MILLIMETER="mm"；csv 坐标文件是 UTF-16LE+TAB 且无扩展名（官方注明），
  故坐标用 xlsx 规避
- 层 ID：TOP=1 BOTTOM=2 TOP_SILKSCREEN=3 BOARD_OUTLINE=11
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

// ---- 0) 开工程 + 建 PCB + 关联 + 打开 + 导入（前六发已验证）----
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
out.pre = { pcbUuid, boardName, imported };
if (!imported) { out.error = '导入失败'; return out; }

// ---- 1) 网络清单（确认 GND 存在，覆铜挂网前提）----
let nets = [];
try { nets = peelVal(await eda.pcb_Net.getAllNetsName()) || []; } catch (e) { out.netsErr = errStr(e); }
out.nets = nets;
const hasGnd = nets.includes('GND');

// ---- 2) 自动布局（作业模型）----
let layoutJob = null;
try {
  const h = peelVal(await eda.pcb_Document.startAutoLayout());
  layoutJob = h && h.jobId;
} catch (e) { out.layoutErr = errStr(e); }
out.layoutJob = layoutJob;
let layoutState = null, layoutProgress = 0;
if (layoutJob) {
  for (let i = 0; i < 120; i++) {
    await sleep(1500);
    try {
      const st = peelVal(await eda.pcb_Document.getAutoJobStatus(layoutJob));
      if (!st) continue;
      layoutState = st.state; layoutProgress = st.progress;
      if (st.state === 'completed' || st.state === 'failed' || st.state === 'canceled') break;
    } catch (e) {}
  }
}
out.layout = { state: layoutState, progress: layoutProgress };

// ---- 3) 焊盘 bbox ----
let bbox = null;
try {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  const xs = pads.map(p => p.x).filter(v => typeof v === 'number');
  const ys = pads.map(p => p.y).filter(v => typeof v === 'number');
  if (xs.length) bbox = {
    x0: Math.min(...xs), y0: Math.min(...ys),
    x1: Math.max(...xs), y1: Math.max(...ys), pads: pads.length };
} catch (e) { out.bboxErr = errStr(e); }
out.bbox = bbox;

// ---- 4) 板框（Polyline，bbox 外扩 100mil）----
let outlineOk = false, rect = null;
if (bbox) {
  const M = 100;
  const X0 = bbox.x0 - M, Y0 = bbox.y0 - M, X1 = bbox.x1 + M, Y1 = bbox.y1 + M;
  rect = [X0, Y0, X1, Y1];
  try {
    const polygon = eda.pcb_MathPolygon.createPolygon(
      [X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0]);
    const pl = peelVal(await eda.pcb_PrimitivePolyline.create('', 11, polygon, 0.2, false));
    outlineOk = !!pl;
  } catch (e) { out.outlineErr = errStr(e); }
}
out.outline = { ok: outlineOk, rect };

// ---- 5) 自动布线（参数化：optimization=COMPLETION, cornerStyle=45度）----
let routing = null;
const t0 = Date.now();
try {
  const r = peelVal(await eda.pcb_Document.autoRouting({ optimization: 1, cornerStyle: 0 }));
  routing = { success: r && r.success,
    done: r && r.successNetsCount, total: r && r.totalNetsCount,
    failed: r && r.failedNets, ms: r && r.duration, wallMs: Date.now() - t0 };
} catch (e) { routing = { err: errStr(e), wallMs: Date.now() - t0 }; }
out.routing = routing;

// ---- 6) GND 双面覆铜（Pour 边框 → rebuildAllCopperRegions 灌铜）----
const pour = { top: null, bottom: null, pouredCount: 0, pouredLayers: [] };
if (hasGnd && rect) {
  const [X0, Y0, X1, Y1] = rect;
  const polySrc = [X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0];
  try {
    const pgTop = eda.pcb_MathPolygon.createPolygon(polySrc);
    pour.top = !!peelVal(await eda.pcb_PrimitivePour.create(
      'GND', 1, pgTop, 'solid', false, 'probe7_gnd_top', 5, 10, false));
  } catch (e) { pour.topErr = errStr(e); }
  try {
    const pgBot = eda.pcb_MathPolygon.createPolygon(polySrc);
    pour.bottom = !!peelVal(await eda.pcb_PrimitivePour.create(
      'GND', 2, pgBot, 'solid', false, 'probe7_gnd_bot', 5, 10, false));
  } catch (e) { pour.bottomErr = errStr(e); }
  try {
    const poured = peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || [];
    pour.pouredCount = poured.length;
    pour.pouredLayers = poured.map(p => (typeof p === 'object' ? p.layer : undefined)).filter(v => v !== undefined);
  } catch (e) { pour.rebuildErr = errStr(e); }
} else {
  pour.skipped = !hasGnd ? 'no GND net' : 'no rect';
}
out.pour = pour;

// ---- 7) 丝印标注（板名 + 版本，顶层丝印层=3）----
const silk = { items: [] };
if (rect) {
  const [X0, Y0, X1, Y1] = rect;
  const cx = (X0 + X1) / 2, cy = (Y0 + Y1) / 2;
  const mk = async (text, x, y, fontSize) => {
    try {
      const t = peelVal(await eda.pcb_PrimitiveString.create(
        3, x, y, text, 'default', fontSize, 6, 5, 0, false, 0, false, false));
      silk.items.push({ text, ok: !!t, id: t && t.getState_PrimitiveId ? t.getState_PrimitiveId() : null });
    } catch (e) { silk.items.push({ text, ok: false, err: errStr(e) }); }
  };
  await mk('CH340-PROBE7', cx, Y1 - 60, 60);
  await mk('V1.0', cx, Y0 + 60, 40);
}
out.silk = silk;

// ---- 8) DRC 复查（覆铜后必须 0 问题，否则避让失败/短路）----
let drc = null;
try {
  const r = peelVal(await eda.pcb_Drc.check(false, false, true));
  drc = Array.isArray(r) ? r.map(g => ({ name: g.name, count: (g.list || []).length })) : r;
} catch (e) { drc = errStr(e); }
out.drc = drc;

// ---- 9) BOM + 坐标文件 ----
const mfg = {};
try {
  await eda.pcb_Document.save();
  await sleep(1500);
  const bom = peelVal(await eda.pcb_ManufactureData.getBomFile('probe7_bom', 'xlsx'));
  if (bom) mfg.bom = { size: bom.size, saved: !!(peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
    'D:/ai_work/tmp/pcb_probe/probe7_bom.xlsx', bom)) ) };
  const pnp = peelVal(await eda.pcb_ManufactureData.getPickAndPlaceFile('probe7_pnp', 'xlsx', 'mm'));
  if (pnp) mfg.pnp = { size: pnp.size, saved: !!(peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
    'D:/ai_work/tmp/pcb_probe/probe7_pnp.xlsx', pnp)) ) };
} catch (e) { mfg.err = errStr(e); }
out.mfg = mfg;

// ---- 10) Gerber 最终包 ----
let gerber = { ok: false };
try {
  const f = peelVal(await eda.pcb_ManufactureData.getGerberFile('probe7_prod', false));
  if (f) {
    const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
      'D:/ai_work/tmp/pcb_probe/probe7_prod.zip', f)) || false;
    gerber = { ok: true, size: f.size, saved };
  }
} catch (e) { gerber = { err: errStr(e) }; }
out.gerber = gerber;

// ---- 11) 清理 ----
try { await eda.dmt_Project.waitForReady().catch(() => false);
  await eda.dmt_Board.deleteBoard(boardName); } catch (e) {}
try { await eda.dmt_Project.waitForReady().catch(() => false);
  await eda.dmt_Pcb.deletePcb(pcbUuid); } catch (e) {}

const drcClean = Array.isArray(drc) && drc.every(g => !g.count);
out.verdict = (layoutState === 'completed' && outlineOk && routing && routing.done > 0 &&
               pour.pouredCount > 0 && silk.items.every(i => i.ok) && drcClean && gerber.ok)
             ? 'PASS' : 'PARTIAL';
return out;
"""

CODE = CODE.replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%SCH%", json.dumps(SCH_UUID))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=900)
    finally:
        b.close_session(sid)

    (OUT_DIR / "probe7_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for k in ["verdict", "pre", "nets", "layout", "bbox", "outline", "routing",
              "pour", "silk", "drc", "mfg", "gerber"]:
        v = res.get(k)
        if v is not None:
            print(f"{k}: {json.dumps(v, ensure_ascii=False)[:260]}")
    for k in ["layoutErr", "bboxErr", "outlineErr", "netsErr", "error"]:
        if res.get(k):
            print(f"!! {k}: {res[k]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

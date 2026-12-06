// PCB 阶段模板：把已生成的原理图推进到可投板的制造文件。
//
// 前置：生成链路（_JS_TEMPLATE）已在同一会话里建好工程与原理图。
// 流程（全部来自 tools/pcb_probe 探针六/七发的实测结论）：
//   createPcb → createBoard(sch, pcb) 关联建板 → openDocument → importChanges
//   → startAutoLayout 作业轮询 → 焊盘 bbox → Polyline 板框（外扩 100mil）
//   → autoRouting({optimization:1, cornerStyle:0})（1=布通率优先，0=45度）
//   → GND 双面覆铜：Pour.create('solid') 顶层+底层 → rebuildAllCopperRegions
//   → 丝印标注（pcb_PrimitiveString，顶层丝印层=3，alignMode 5=中心）
//   → DRC 复查（覆铜后必须 0 问题，否则避让失败短路）
//   → 制造三件套：Gerber + BOM(xlsx) + 贴片坐标(xlsx,"mm") 落 OUTDIR
// 关键坑（探针实录 §3/§6/§7）：
//   - PCB 画布单位 = mil；板框必须用 Polyline（PrimitiveLine 在非铜层内部崩溃）
//   - 枚举不在脚本上下文暴露，按实测数值传：层 TOP=1 BOTTOM=2 丝印=3 板框=11
//   - pourFillMethod 是字符串枚举 'solid'|'45grid'|'90grid'；ESYS_Unit 传 "mm"
//   - Poured（覆铜结果）无 create API，只能 Pour 边框 + rebuild 两段式
//   - csv 坐标是 UTF-16LE+TAB 无扩展名，统一走 xlsx
// 注意：本阶段是交付链路，PCB/板子一律保留，不做探针式清理。
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const PROJ = %PROJECT%;
const SCH = %SCH%;
const MFG_DIR = %OUTDIR%;
const SILK_TITLE = %TITLE%;

// ---- 0) 打开工程（同会话刚生成过，重试是抗瞬态）----
let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(PROJ); } catch (e) {}
  for (let i = 0; i < 10; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
  if (!opened) await sleep(1500);
}
if (!opened) { out.error = '工程打不开'; return out; }

// ---- 1) 关联建板 + 导入（探针实测：importChanges(undefined,true) 强制导入带网络焊盘）----
let pcbUuid = null, boardName = null, imported = false;
try {
  pcbUuid = await eda.dmt_Pcb.createPcb();
  await eda.dmt_Project.waitForReady();
} catch (e) { out.error = 'createPcb 失败：' + errStr(e); return out; }
try {
  boardName = await eda.dmt_Board.createBoard(SCH, pcbUuid);
  await eda.dmt_Project.waitForReady();
} catch (e) { out.error = 'createBoard 失败：' + errStr(e); return out; }
try {
  const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
  imported = peelVal(await eda.pcb_Document.importChanges(undefined, true)) || false;
} catch (e) { out.error = '导入失败：' + errStr(e); return out; }
out.pcbUuid = pcbUuid;
out.boardName = boardName;
out.imported = imported;
if (!imported) { out.error = '元件导入 PCB 失败'; return out; }

// ---- 2) 自动布局（作业模型：startAutoLayout → 轮询 getAutoJobStatus）----
let layoutJob = null;
try {
  const h = peelVal(await eda.pcb_Document.startAutoLayout());
  layoutJob = h && h.jobId;
} catch (e) { out.layoutErr = errStr(e); }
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
out.layout = { job: layoutJob, state: layoutState, progress: layoutProgress };
if (layoutState !== 'completed') { out.error = '自动布局未完成：' + layoutState; return out; }

// ---- 3) 焊盘 bbox → 板框（Polyline，外扩 100mil）----
let bbox = null, rect = null, outlineOk = false;
try {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  const xs = pads.map(p => p.x).filter(v => typeof v === 'number');
  const ys = pads.map(p => p.y).filter(v => typeof v === 'number');
  if (xs.length) bbox = {
    x0: Math.min(...xs), y0: Math.min(...ys),
    x1: Math.max(...xs), y1: Math.max(...ys), pads: pads.length };
} catch (e) { out.bboxErr = errStr(e); }
out.bbox = bbox;
if (bbox) {
  const M = 100;
  const X0 = bbox.x0 - M, Y0 = bbox.y0 - M, X1 = bbox.x1 + M, Y1 = bbox.y1 + M;
  rect = [X0, Y0, X1, Y1];
  try {
    const polygon = eda.pcb_MathPolygon.createPolygon(
      [X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0]);
    outlineOk = !!peelVal(await eda.pcb_PrimitivePolyline.create('', 11, polygon, 0.2, false));
  } catch (e) { out.outlineErr = errStr(e); }
}
out.outline = { ok: outlineOk, rect };
if (!outlineOk) { out.error = '板框绘制失败'; return out; }

// ---- 4) 网络清单（覆铜挂 GND 的前提）----
let nets = [];
try { nets = peelVal(await eda.pcb_Net.getAllNetsName()) || []; } catch (e) { out.netsErr = errStr(e); }
out.nets = nets;
const hasGnd = nets.includes('GND');

// ---- 5) 自动布线（参数化：布通率优先 + 45 度拐角）----
let routing = null;
const t0 = Date.now();
try {
  const r = peelVal(await eda.pcb_Document.autoRouting({ optimization: 1, cornerStyle: 0 }));
  routing = { success: r && r.success,
    done: r && r.successNetsCount, total: r && r.totalNetsCount,
    failed: r && r.failedNets, ms: r && r.duration };
} catch (e) { out.routeErr = errStr(e); }
out.routing = routing;
if (!routing || !(routing.done > 0)) { out.error = '自动布线失败'; return out; }

// ---- 6) GND 双面覆铜（两段式：Pour 边框 → rebuildAllCopperRegions 灌铜）----
const pour = { top: false, bottom: false, pouredCount: 0, pouredLayers: [] };
if (hasGnd && rect) {
  const [X0, Y0, X1, Y1] = rect;
  const polySrc = [X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0];
  try {
    const pgTop = eda.pcb_MathPolygon.createPolygon(polySrc);
    pour.top = !!peelVal(await eda.pcb_PrimitivePour.create(
      'GND', 1, pgTop, 'solid', false, 'gnd_top', 5, 10, false));
  } catch (e) { out.pourTopErr = errStr(e); }
  try {
    const pgBot = eda.pcb_MathPolygon.createPolygon(polySrc);
    pour.bottom = !!peelVal(await eda.pcb_PrimitivePour.create(
      'GND', 2, pgBot, 'solid', false, 'gnd_bottom', 5, 10, false));
  } catch (e) { out.pourBotErr = errStr(e); }
  try {
    const poured = peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || [];
    pour.pouredCount = poured.length;
    pour.pouredLayers = poured
      .map(p => (typeof p === 'object' ? p.layer : undefined))
      .filter(v => v !== undefined);
  } catch (e) { out.pourRebuildErr = errStr(e); }
} else {
  pour.skipped = !hasGnd ? 'board has no GND net' : 'no outline rect';
}
out.pour = pour;

// ---- 7) 丝印标注：板名（60mil）+ wish2hw 标识（40mil），顶层丝印层 3 ----
const silk = { items: [] };
if (rect) {
  const [X0, Y0, X1, Y1] = rect;
  const cx = (X0 + X1) / 2;
  const mk = async (text, y, fontSize) => {
    try {
      const t = peelVal(await eda.pcb_PrimitiveString.create(
        3, cx, y, text, 'default', fontSize, 6, 5, 0, false, 0, false, false));
      silk.items.push({ text, ok: !!t });
    } catch (e) { silk.items.push({ text, ok: false, err: errStr(e) }); }
  };
  await mk(SILK_TITLE, Y1 - 60, 60);
  await mk('wish2hw', Y0 + 60, 40);
}
out.silk = silk;

// ---- 8) DRC 复查（覆铜后；空数组才是避让成功，否则铜皮短路）----
let drc = null;
try {
  const r = peelVal(await eda.pcb_Drc.check(false, false, true));
  drc = Array.isArray(r) ? r.map(g => ({ name: g.name, count: (g.list || []).length })) : r;
} catch (e) { out.drcErr = errStr(e); }
out.drc = drc;

// ---- 9) 制造三件套落盘（Gerber / BOM / 贴片坐标）----
const mfg = {};
try {
  await eda.pcb_Document.save();
  await sleep(1500);
  const g = peelVal(await eda.pcb_ManufactureData.getGerberFile('gerber', false));
  if (g) {
    const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
      MFG_DIR + '/gerber.zip', g)) || false;
    mfg.gerber = { size: g.size, saved };
  }
  const bom = peelVal(await eda.pcb_ManufactureData.getBomFile('bom', 'xlsx'));
  if (bom) {
    const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
      MFG_DIR + '/bom.xlsx', bom)) || false;
    mfg.bom = { size: bom.size, saved };
  }
  const pnp = peelVal(await eda.pcb_ManufactureData.getPickAndPlaceFile('pnp', 'xlsx', 'mm'));
  if (pnp) {
    const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
      MFG_DIR + '/pnp.xlsx', pnp)) || false;
    mfg.pnp = { size: pnp.size, saved };
  }
} catch (e) { out.mfgErr = errStr(e); }
out.mfg = mfg;

return out;

// PCB 阶段模板：把已生成的原理图推进到可投板的制造文件。
//
// 前置：生成链路（_JS_TEMPLATE）已在同一会话里建好工程与原理图。
// 流程（全部来自 tools/pcb_probe 探针六/七发的实测结论）：
//   复用工程已有 Board（getAllBoardsInfo 按 schematic.uuid 匹配）→ openDocument → importChanges
//   回退：createPcb → createBoard(sch, pcb)（另建会把原理图迁走、原板留空 PCB）
//   → startAutoLayout 作业轮询 → 焊盘 bbox → Polyline 板框（外扩 100mil）
//   → startAutoRouting 作业模型（ULTRA_FAST=2 + cornerStyle:0=45度 + engineConfig 线宽分级）
//     阻塞式 autoRouting 会忽略 engineConfig（实测线宽不生效），必须走作业模型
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
const PROJ_NAME = %PROJNAME%;
const COPPER_LAYERS = %COPPER_LAYERS%;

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

// ---- 1) 取 PCB + 导入（探针实测：importChanges(undefined,true) 强制导入带网络焊盘）----
// 复用工程已有的 Board，绝不另建：createProject 会自动生成一对 Board1/Schematic1/PCB1，
// 原理图阶段复用 Schematic1；若这里再 createPcb()+createBoard()，会把原理图迁到新板
// Board1_1，原 Board1 剩一个没有原理图的空 PCB（实测 pcb_width4：Board1→PCB1 无 sch，
// Board1_1→Schematic1+PCB2）。用户目检时会看到两套板子叠在同一个画布上。
// d.ts 对 createPcb 的警告同义：「未经回读即假定归属已建立，会额外产生一块 Board」。
let pcbUuid = null, boardName = null, imported = false;
out.boardSource = null;
try {
  const boards = peelVal(await eda.dmt_Board.getAllBoardsInfo()) || [];
  const mine = boards.find(b => b.schematic && b.schematic.uuid === SCH);
  if (mine && mine.pcb && mine.pcb.uuid) {
    pcbUuid = mine.pcb.uuid;
    boardName = mine.name;
    out.boardSource = 'reused';
    out.boardCandidates = boards.map(b => b.name);
  }
} catch (e) { out.boardLookupErr = errStr(e); }
if (!pcbUuid) {
  // 回退：找不到归属本原理图的板子才新建（保持旧行为，保证不因环境差异而崩）
  try {
    pcbUuid = await eda.dmt_Pcb.createPcb();
    await eda.dmt_Project.waitForReady();
  } catch (e) { out.error = 'createPcb 失败：' + errStr(e); return out; }
  try {
    boardName = await eda.dmt_Board.createBoard(SCH, pcbUuid);
    await eda.dmt_Project.waitForReady();
    out.boardSource = 'created';
  } catch (e) { out.error = 'createBoard 失败：' + errStr(e); return out; }
}
try {
  const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
  imported = peelVal(await eda.pcb_Document.importChanges(undefined, true)) || false;
} catch (e) { out.error = '导入失败：' + errStr(e); return out; }
out.pcbUuid = pcbUuid;
out.boardName = boardName;
out.imported = imported;
if (!imported) { out.error = '元件导入 PCB 失败'; return out; }

// ---- 1.5) 多层板（探针八实测）：设层数即启用内层（INNER_1=15 等自动 status=1），
// 停用层传给 autoRouting 会被静默忽略，所以布线层清单必须从 getAllLayers 现读 ----
out.copperLayers = COPPER_LAYERS;
if (COPPER_LAYERS > 2) {
  try {
    out.setLayers = !!peelVal(await eda.pcb_Layer.setTheNumberOfCopperLayers(COPPER_LAYERS));
    await sleep(1000);
  } catch (e) { out.setLayersErr = errStr(e); }
}
let enabledSignal = [];
try {
  const all = peelVal(await eda.pcb_Layer.getAllLayers()) || [];
  enabledSignal = all.filter(l => l.type === 'SIGNAL' && l.layerStatus !== 0)
                     .map(l => l.id);
  out.signalLayers = all.filter(l => l.type === 'SIGNAL')
                        .map(l => ({ id: l.id, status: l.layerStatus }));
} catch (e) { out.layersErr = errStr(e); }

// ---- 2) 布局与板框：抽成可重试单元 ----
// 为什么要重试：autoLayout 的布局是随机的（2026-12-08 实测同一份代码同一份 BOM 三次跑出
// 37.96×20.58 两种、32.70×27.00 一种，失败点分别是 Slot Region / Track to Via /
// SMD Pad to Track）。抽到能过的布局比再调一档线宽更有效——线宽从 20mil 降到 10mil，
// 槽间距只从 0.4mil 涨到 2.9mil，离要求的 11.8mil 差得远。
const MAX_LAYOUT_ROUNDS = %MAX_ROUNDS%;
const TOTAL_BUDGET_MS = %BUDGET_MS%;

const doAutoLayout = async () => {
  let job = null;
  try {
    const h = peelVal(await eda.pcb_Document.startAutoLayout());
    job = h && h.jobId;
  } catch (e) { return { job: null, state: null, progress: 0, err: errStr(e) }; }
  if (!job) return { job: null, state: null, progress: 0, err: 'startAutoLayout 未返回 jobId' };
  let state = null, progress = 0;
  for (let i = 0; i < 120; i++) {
    await sleep(1500);
    try {
      const st = peelVal(await eda.pcb_Document.getAutoJobStatus(job));
      if (!st) continue;
      state = st.state; progress = st.progress;
      if (state === 'completed' || state === 'failed' || state === 'canceled') break;
    } catch (e) {}
  }
  return { job, state, progress, err: null };
};

const padBBox = async () => {
  try {
    const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
    const xs = pads.map(p => p.x).filter(v => typeof v === 'number');
    const ys = pads.map(p => p.y).filter(v => typeof v === 'number');
    if (!xs.length) return null;
    return { x0: Math.min(...xs), y0: Math.min(...ys),
             x1: Math.max(...xs), y1: Math.max(...ys), pads: pads.length };
  } catch (e) { out.bboxErr = errStr(e); return null; }
};

// 重布局后旧板框会框住新布局，先删掉自己画的（layer 11）。
// 板框必须用 Polyline：PrimitiveLine 在非铜层内部崩溃（探针实录 §6）。
const clearOutlines = async () => {
  let removed = 0;
  try {
    const all = peelVal(await eda.pcb_PrimitivePolyline.getAll()) || [];
    const ids = all.filter(p => {
      try { return p.getState_Layer() === 11; } catch (e) { return false; }
    }).map(p => {
      try { return p.getState_PrimitiveId(); } catch (e) { return null; }
    }).filter(Boolean);
    if (ids.length) {
      peelVal(await eda.pcb_PrimitivePolyline.delete(ids));
      removed = ids.length;
      await sleep(500);
    }
  } catch (e) { out.clearOutlineErr = errStr(e); }
  return removed;
};

const drawOutline = async (b) => {
  if (!b) return { ok: false, rect: null };
  const M = 100;   // 外扩 100mil，给连接器逃逸与丝印留边
  const X0 = b.x0 - M, Y0 = b.y0 - M, X1 = b.x1 + M, Y1 = b.y1 + M;
  const r = [X0, Y0, X1, Y1];
  try {
    const polygon = eda.pcb_MathPolygon.createPolygon(
      [X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0]);
    const ok = !!peelVal(await eda.pcb_PrimitivePolyline.create('', 11, polygon, 0.2, false));
    return { ok, rect: r };
  } catch (e) { out.outlineErr = errStr(e); return { ok: false, rect: r }; }
};

// 布局指纹：证明"重试确实换了布局"，而不是同一布局跑三遍。
// 只取整坐标排序拼接再哈希——不需要唯一，只要两次布局不同就能区分。
const layoutFingerprint = async () => {
  try {
    const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
    const s = pads.map(p => (p.x | 0) + ',' + (p.y | 0)).sort().join(';');
    let hsh = 5381;
    for (let i = 0; i < s.length; i++) hsh = ((hsh << 5) + hsh + s.charCodeAt(i)) % 0x7fffffff;
    return 'p' + pads.length + '-' + hsh.toString(36);
  } catch (e) { return null; }
};

let bbox = null, rect = null;
// 板框在轮的循环里按当轮布局重画（见第 8 节），此处不再一次性绘制。


// ---- 4) 网络清单（覆铜挂 GND 的前提）----
let nets = [];
try { nets = peelVal(await eda.pcb_Net.getAllNetsName()) || []; } catch (e) { out.netsErr = errStr(e); }
out.nets = nets;
const hasGnd = nets.includes('GND');

// ---- 4.5) 线宽分级：网络分类 + 降级阶梯（engineConfig.classes，单位 mil）----
// 电源轨 / 信号 / 地 三类；阶梯从严格档开始，DRC 不过就推倒重布下一档。
// 实测依据：
//   - 阻塞式 autoRouting 会忽略 engineConfig（传了 classes 线宽仍全 10mil），必须走作业模型；
//   - 严格档（电源颈缩 15mil）在本板 Type-C/排针焊盘间距下会触发 Clearance（SMD Pad to Track）；
//   - 不给 GND 归类时引擎自选 5mil 颈缩，显式给 10/8 更可控。
const GROUND_RE = /^(GND|AGND|DGND|PGND|VSS|.*_GND)$/i;
const RAIL_RE = /^(VBUS|VCC|VDD|VIN|VOUT|V\d+(\.\d+)?|\d+V\d*|.*_PWR|.*_VCC|.*_VDD)$/i;
const railNets = [], sigNets = [], gndNets = [];
for (const n of nets) {
  if (GROUND_RE.test(n)) gndNets.push(n);
  else if (RAIL_RE.test(n)) railNets.push(n);
  else sigNets.push(n);
}
// 引擎间距规则：在 DRC 基准之上留余量，从源头避免「引擎把过孔/走线放在规则边上」。
// 依据：EasyBoard（同赛事竞品，Apache-2.0）design/routing.py 的 engine_rules()，其 4.1.126 实测
// 「引擎在 Type-C 的 GND 多边形焊盘旁给 VBUS 打过孔，间距 5.7mil，规则 ≥ 6mil，DRC 才报错」；
// 我们自己的 Slot 错误 0~2.9mil 也是同一类——引擎在无路可走时硬塞。
// 只对极速引擎（optimization=2 / ULTRA_FAST）生效；常规引擎只认板上的 DRC 规则。
// 过孔尺寸取 0.6/0.3mm（23.62/11.81mil），让引擎打的过孔与嘉立创常规工艺一致。
const DRC_BASE_MIL = 6;           // 嘉立创两层板默认安全间距（DRC 报文 "should be >= 6mil"）
const ENGINE_RULES = {
  clearance: DRC_BASE_MIL + 1,    // 7：普通铜到铜
  padClearance: DRC_BASE_MIL + 2, // 8：焊盘间隙（引擎在多边形焊盘旁会少算零点几 mil）
  viaPadGap: DRC_BASE_MIL + 2,    // 8：过孔到焊盘（实测最常被引擎压到 5.7mil 的就是这一项）
  via: { d: 23.62, h: 11.81 },
};

const WIDTH_PROFILES = [
  { name: 'strict',   power: 20, powerNeck: 15, signal: 10, signalNeck: 8 },
  { name: 'standard', power: 20, powerNeck: 12, signal: 10, signalNeck: 8 },
  { name: 'relaxed',  power: 15, powerNeck: 10, signal: 8,  signalNeck: 6 },
  { name: 'engine-default', engineDefault: true },   // 兜底：交还给引擎默认线宽
];
const buildClasses = (pf) => {
  const cls = [];
  if (railNets.length) cls.push({ name: 'POWER', nets: railNets, width: pf.power, neck: pf.powerNeck, priority: 10 });
  if (sigNets.length) cls.push({ name: 'SIGNAL', nets: sigNets, width: pf.signal, neck: pf.signalNeck });
  if (gndNets.length) cls.push({ name: 'GROUND', nets: gndNets, width: 10, neck: 8 });
  return cls;
};

// 焊盘数：布通统计按「≥2 焊盘的网络」算，单焊盘网络（NC）本来就不该有走线
let padCount = {};
try {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  for (const p of pads) {
    let n = null;
    try { n = p.getState_Net(); } catch (e) {}
    if (n) padCount[n] = (padCount[n] || 0) + 1;
  }
} catch (e) { out.padErr = errStr(e); }
const needNets = nets.filter(n => (padCount[n] || 0) >= 2);

// 无网络的 SLOT（长圆孔 / 机械定位槽）是布线引擎的盲区：
// 实测（Type-C 31-M-12，2026-12-08）引擎不把它当障碍，VBUS 会贴到 0~2.9mil，
// 而 DRC 要求 11.8mil；rules.clearance / rules.padClearance 调大都推不开
// （clearance=12 时反而更贴、padClearance=12 时新增 13 条 Track-to-Via 0mil）。
// 重试 3 轮布局后确认：每一轮每一档都栽在同一处 Slot Region to Track，
// 说明这不是抽签能躲开的，是引擎障碍模型里根本没有"无网络槽"这种东西。
// 所以改成主动给它围一圈禁布区（见 addSlotKeepouts）。
const scanSlotHazards = async () => {
  const list = [];
  try {
    const hp = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
    for (const p of hp) {
      let h = null;
      try { h = p.getState_Hole(); } catch (e) {}
      if (!h) continue;
      const kind = Array.isArray(h) ? String(h[0] || '') : String(h.type || '');
      if (kind.toUpperCase() !== 'SLOT') continue;
      let net = null;
      try { net = p.getState_Net(); } catch (e) {}
      if (net) continue;   // 有网络的槽焊盘属于电气连接，走线本就该连过去
      list.push({
        x: p.getState_X(), y: p.getState_Y(),
        size: Array.isArray(h) ? [h[1], h[2]] : [h.width, h.height],
        pad: (function () { try { return p.getState_PadNumber(); } catch (e) { return null; } })(),
      });
    }
  } catch (e) { out.slotHazardErr = errStr(e); }
  return list;
};

// 给无网络槽围禁布区（NO_WIRES=5），两层各一圈。
// 依据 api-types.d.ts 的官方示例：pcb_PrimitiveRegion.create(1, polygon, [2, 5], '名字', 10, false)
// ——第一参是层号数字、第二参必须是 createPolygon 的返回对象。之前试不通正是把 polygon
// 源数组直接当第二参传了（报 Cannot read properties of undefined (reading 'getSource')）。
//
// ⚠ 实测结论（2026-12-08，两次真机）：**禁布区对 autoRouting 无效，默认关闭**。
//   r2 按 [w,h] 矩形覆盖：VBUS 的 Slot 错误消失，但 GND 仍撞（0mil / 10.7mil）；
//   r3 改按长边正方形覆盖：反而新增 4 条 "SMD Pad"（minDistance=None）——焊盘被圈进去了。
//   关键证据：DRC 报的最小间距 10.7mil 比区域边界 12mil 还近，说明线走进了禁布区，
//   引擎并不把 NO_WIRES 当障碍（它只影响人工布线与 DRC 交互检查）。
//   保留实现：若某版本引擎开始支持，把开关改 true 即可，不必重写。
const SLOT_KEEPOUT_ENABLED = false;
const SLOT_KEEPOUT_MARGIN = 12;   // mil：DRC 要求槽到走线 11.8mil，外扩 12 才能把线挡在合规距离外
const addSlotKeepouts = async (hazards) => {
  const made = [];
  for (const hz of hazards) {
    const w = Number(hz.size[0]), hh = Number(hz.size[1]);
    if (!(w > 0) || !(hh > 0)) continue;
    const X0 = hz.x - w / 2 - SLOT_KEEPOUT_MARGIN;
    const X1 = hz.x + w / 2 + SLOT_KEEPOUT_MARGIN;
    const Y0 = hz.y - hh / 2 - SLOT_KEEPOUT_MARGIN;
    const Y1 = hz.y + hh / 2 + SLOT_KEEPOUT_MARGIN;
    for (const layer of [1, 2]) {   // 1=顶层铜 2=底层铜；槽是通孔，两层都挡
      try {
        const poly = eda.pcb_MathPolygon.createPolygon(
          [X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0]);
        const rg = peelVal(await eda.pcb_PrimitiveRegion.create(
          layer, poly, [5], 'wishcast_keepout_slot', 10, false));
        const id = (rg && rg.getState_PrimitiveId) ? rg.getState_PrimitiveId() : null;
        made.push({ layer, pad: hz.pad, id, rect: [X0, Y0, X1, Y1], ok: !!rg });
      } catch (e) { made.push({ layer, pad: hz.pad, ok: false, err: errStr(e) }); }
    }
  }
  return made;
};
const removeKeepouts = async (made) => {
  const ids = made.map(m => m.id).filter(Boolean);
  if (!ids.length) return 0;
  try {
    peelVal(await eda.pcb_PrimitiveRegion.delete(ids));
    await sleep(300);
    return ids.length;
  } catch (e) { out.removeKeepoutErr = errStr(e); return -1; }
};
let slotHazards = [];

// ---- 3.4) 槽孔几何 v2：从封装源码读（layerId=12 的 FILL），刚体拟合换到板坐标 ----
// 依据同赛事竞品 EasyBoard（Apache-2.0）的 design/slots.py 与 eda/js/fp_slots.js，其 4.1.126 实测：
//   · 槽孔/定位孔在封装源码（3.0 格式，每行 "头JSON||体JSON"）里是 layerId=12（多层）的实心 FILL；
//   · 它不是焊盘——getAllPinsByPrimitiveId 读不到，封装内的子图元全局 getAll 也不一定有；
//   · 所以要把「封装内焊盘坐标」与「板上焊盘坐标」做二维刚体拟合（含镜像），反解每个元件的
//     旋转与平移，再把槽孔路径换算到板坐标。这样不依赖编辑器的旋转方向约定。
// 与 scanSlotHazards（只扫带 SLOT 孔的焊盘）互为交叉校验：两条路命中同一位置，几何才可信。
const _fpSrcCache = {};
const readFpSlots = async (uuid, libUuid) => {
  if (_fpSrcCache[uuid] !== undefined) return _fpSrcCache[uuid];
  let res = null;
  try {
    const src = await eda.lib_Footprint.getDocumentSource(uuid, libUuid);
    if (src) {
      const slots = [], fpPads = {};
      for (const line of String(src).split('\n')) {
        const cut = line.indexOf('||');
        if (cut < 0) continue;
        let head = null, body = null;
        try { head = JSON.parse(line.slice(0, cut)); } catch (e) { continue; }
        if (!head || (head.type !== 'FILL' && head.type !== 'PAD')) continue;
        try { body = JSON.parse(line.slice(cut + 2).replace(/\|\s*$/, '')); } catch (e) { continue; }
        if (head.type === 'FILL' && body.layerId === 12) slots.push(body.path);
        if (head.type === 'PAD' && body.num != null) fpPads[String(body.num)] = [body.centerX, body.centerY];
      }
      res = { slots, pads: fpPads };
    }
  } catch (e) { res = { err: errStr(e) }; }
  _fpSrcCache[uuid] = res;
  return res;
};

// FILL 的 path → 形状：["CIRCLE", cx, cy, r] 记圆；其余按数字两两取点记多边形
const parseFillPath = (path) => {
  const shapes = [];
  for (const item of (path || [])) {
    if (!Array.isArray(item) || !item.length) continue;
    if (item[0] === 'CIRCLE' && item.length >= 4) {
      shapes.push({ kind: 'circle', c: [Number(item[1]), Number(item[2])], r: Number(item[3]) });
      continue;
    }
    const nums = item.filter(v => typeof v === 'number');
    const pts = [];
    for (let i = 0; i + 1 < nums.length; i += 2) pts.push([nums[i], nums[i + 1]]);
    if (pts.length >= 3) shapes.push({ kind: 'poly', pts });
  }
  return shapes;
};

// 二维刚体拟合 board ≈ R·(mirror∘fp) + t；至少两对不重合的点。residual = 最大点误差（mil）
const fitRigid = (fpPts, boardPts) => {
  const n = fpPts.length;
  if (n < 2 || n !== boardPts.length) return null;
  let best = null;
  for (const mirror of [false, true]) {
    const a = fpPts.map(p => [mirror ? -p[0] : p[0], p[1]]);
    const ax = a.reduce((s, p) => s + p[0], 0) / n, ay = a.reduce((s, p) => s + p[1], 0) / n;
    const bx = boardPts.reduce((s, p) => s + p[0], 0) / n, by = boardPts.reduce((s, p) => s + p[1], 0) / n;
    let sxx = 0, sxy = 0;
    for (let i = 0; i < n; i++) {
      sxx += (a[i][0] - ax) * (boardPts[i][0] - bx) + (a[i][1] - ay) * (boardPts[i][1] - by);
      sxy += (a[i][0] - ax) * (boardPts[i][1] - by) - (a[i][1] - ay) * (boardPts[i][0] - bx);
    }
    if (Math.abs(sxx) + Math.abs(sxy) < 1e-9) continue;
    const ang = Math.atan2(sxy, sxx), c = Math.cos(ang), s = Math.sin(ang);
    const tx = bx - (c * ax - s * ay), ty = by - (s * ax + c * ay);
    let res = 0;
    for (let i = 0; i < n; i++) {
      const px = c * a[i][0] - s * a[i][1] + tx, py = s * a[i][0] + c * a[i][1] + ty;
      res = Math.max(res, Math.hypot(px - boardPts[i][0], py - boardPts[i][1]));
    }
    if (!best || res < best.residual) best = { cos: c, sin: s, mirror, tx, ty, residual: res };
  }
  return best;
};
const applyT = (t, p) => {
  const x = t.mirror ? -p[0] : p[0], y = p[1];
  return [t.cos * x - t.sin * y + t.tx, t.sin * x + t.cos * y + t.ty];
};
const shapeBox = (sh) => sh.kind === 'circle'
  ? [sh.c[0] - sh.r, sh.c[1] - sh.r, sh.c[0] + sh.r, sh.c[1] + sh.r]
  : [Math.min.apply(null, sh.pts.map(p => p[0])), Math.min.apply(null, sh.pts.map(p => p[1])),
     Math.max.apply(null, sh.pts.map(p => p[0])), Math.max.apply(null, sh.pts.map(p => p[1]))];
const boxDist = (b, x, y) => Math.hypot(Math.max(b[0] - x, 0, x - b[2]), Math.max(b[1] - y, 0, y - b[3]));

const readSlotGeometry = async () => {
  const res = { comps: 0, footprints: 0, withSlots: 0, slots: [], notes: [] };
  try {
    const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
    const byUuid = {};
    for (const c of comps) {
      let ref = null, pid = null, fp = null;
      try { ref = c.getState_Designator(); } catch (e) {}
      try { pid = c.getState_PrimitiveId(); } catch (e) {}
      try { fp = c.getState_Footprint(); } catch (e) {}
      if (!ref || pid == null || !fp || !fp.uuid) continue;
      let pins = [];
      try { pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || []; }
      catch (e) { continue; }
      const list = [];
      for (const q of pins) {
        let num = null, x = null, y = null;
        try { num = q.getState_PadNumber(); } catch (e) {}
        try { x = q.getState_X(); } catch (e) {}
        try { y = q.getState_Y(); } catch (e) {}
        if (num == null || x == null || y == null) continue;
        list.push({ num: String(num), x, y });
      }
      res.comps += 1;
      if (!list.length) continue;
      if (!byUuid[fp.uuid]) byUuid[fp.uuid] = { libUuid: fp.libraryUuid, comps: [] };
      byUuid[fp.uuid].comps.push({ ref, pads: list });
    }
    for (const uuid of Object.keys(byUuid)) {
      const fp = await readFpSlots(uuid, byUuid[uuid].libUuid);
      res.footprints += 1;
      if (!fp || fp.err || !fp.slots || !fp.slots.length) {
        if (fp && fp.err) res.notes.push(uuid.slice(0, 8) + '：封装源码读取失败 ' + fp.err);
        continue;
      }
      res.withSlots += 1;
      for (const inst of byUuid[uuid].comps) {
        const board = {};
        for (const q of inst.pads) board[q.num] = [q.x, q.y];
        const common = Object.keys(board).filter(k => fp.pads[k]).sort();
        const t = fitRigid(common.map(k => fp.pads[k]), common.map(k => board[k]));
        if (!t || t.residual > 2) {
          res.notes.push(inst.ref + '：封装焊盘与板上焊盘对不上（' + common.length
            + ' 对，误差 ' + (t ? t.residual.toFixed(1) : 'n/a') + ' mil），槽孔未换算');
          continue;
        }
        for (const path of fp.slots) {
          for (const sh0 of parseFillPath(path)) {
            const sh = sh0.kind === 'circle'
              ? { kind: 'circle', c: applyT(t, sh0.c), r: sh0.r }
              : { kind: 'poly', pts: sh0.pts.map(p => applyT(t, p)) };
            const box = shapeBox(sh);
            res.slots.push({ ref: inst.ref, kind: sh.kind,
              c: sh.kind === 'circle' ? sh.c : null, r: sh.r || null,
              pts: sh.pts || null, box,
              sizeMil: [+(box[2] - box[0]).toFixed(2), +(box[3] - box[1]).toFixed(2)] });
          }
        }
      }
    }
  } catch (e) { res.err = errStr(e); }
  return res;
};

// 铜到槽孔间距：DRC 报的是 >= 11.8mil，取 12（与 EasyBoard clearance.py 的 SLOT_CLEAR 一致）
const SLOT_CLEAR_MIL = 12;
// 焊盘中心到槽边 < 12mil 的焊盘：它朝板内直出必然穿过槽，而引擎不认槽，就是必败点。
// 这条清单让「哪次布局会失败」在布线前就能算出来，不必跑完整阶梯再靠 DRC 告诉我们。
const nearSlotPads = async (slots) => {
  const list = [];
  if (!slots || !slots.length) return list;
  try {
    const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
    for (const p of pads) {
      let x = null, y = null, num = null, net = null;
      try { x = p.getState_X(); } catch (e) {}
      try { y = p.getState_Y(); } catch (e) {}
      try { num = p.getState_PadNumber(); } catch (e) {}
      try { net = p.getState_Net(); } catch (e) {}
      if (x == null || y == null) continue;
      let best = null;
      for (const s of slots) {
        const d = boxDist(s.box, x, y);
        if (!best || d < best.d) best = { d, ref: s.ref };
      }
      if (best && best.d < SLOT_CLEAR_MIL) {
        list.push({ pad: num == null ? null : String(num), net: net || null,
          x: +x.toFixed(2), y: +y.toFixed(2), distMil: +best.d.toFixed(2), slotRef: best.ref });
      }
    }
  } catch (e) { list.push({ err: errStr(e) }); }
  return list;
};
let slotGeom = { slots: [], notes: [] };
let trappedPads = [];
let escapeBlocked = [];
let padsDump = [];

// 焊盘全表落盘（位号 / 焊盘号 / 网络 / 坐标）：布线失败时，真正要设计「绕开槽的那几根线」的人
// 需要的是坐标，而不是一句「Slot Region × 2」。只导出有网络的焊盘，控制体积。
const dumpPads = async () => {
  const list = [];
  try {
    const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
    for (const c of comps) {
      let ref = null, pid = null;
      try { ref = c.getState_Designator(); } catch (e) {}
      try { pid = c.getState_PrimitiveId(); } catch (e) {}
      if (!ref || pid == null) continue;
      let pins = [];
      try { pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || []; } catch (e) { continue; }
      for (const q of pins) {
        let num = null, x = null, y = null, net = null, layer = null;
        try { num = q.getState_PadNumber(); } catch (e) {}
        try { x = q.getState_X(); } catch (e) {}
        try { y = q.getState_Y(); } catch (e) {}
        try { net = q.getState_Net(); } catch (e) {}
        try { layer = q.getState_Layer(); } catch (e) {}
        if (net) list.push({ ref, num: num == null ? null : String(num), net,
          x: +Number(x).toFixed(2), y: +Number(y).toFixed(2), layer });
        if (list.length >= 120) return list;
      }
    }
  } catch (e) { list.push({ err: errStr(e) }); }
  return list;
};

// 逃逸方向被槽挡住的焊盘：从焊盘中心朝板内（指向板框中心）拉一条 200mil 的射线，
// 沿线任何一点到槽边 < 12mil 就算被挡。这比「焊盘中心与槽的距离」有用得多——
// 实测 2026-12-08：4 个定位孔就压在连接器焊盘行内侧，pad 中心到孔边都 >12mil（trappedPads=0），
// 但走线一出门就撞孔（DRC 报 0~6.8mil）。所以判据必须沿出线方向，不能只看焊盘本身。
const ESCAPE_LEN_MIL = 200;
const escapeBlockedPads = async (slots, boardRect) => {
  const list = [];
  if (!slots || !slots.length || !boardRect) return list;
  const cx = (boardRect[0] + boardRect[2]) / 2, cy = (boardRect[1] + boardRect[3]) / 2;
  try {
    const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
    for (const p of pads) {
      let x = null, y = null, num = null, net = null;
      try { x = p.getState_X(); } catch (e) {}
      try { y = p.getState_Y(); } catch (e) {}
      try { num = p.getState_PadNumber(); } catch (e) {}
      try { net = p.getState_Net(); } catch (e) {}
      if (x == null || y == null) continue;
      // 无网络的焊盘不参与布线（定位槽焊盘就是这种），不该算进「被挡」清单
      if (!net) continue;
      const dx = cx - x, dy = cy - y, dn = Math.hypot(dx, dy);
      if (dn < 1) continue;
      const ux = dx / dn, uy = dy / dn;
      let hit = null;
      for (let t = 0; t <= ESCAPE_LEN_MIL; t += 5) {
        const px = x + ux * t, py = y + uy * t;
        for (const s of slots) {
          const d = boxDist(s.box, px, py);
          if (d < SLOT_CLEAR_MIL && (!hit || d < hit.distMil)) {
            hit = { distMil: +d.toFixed(2), atMil: t, slotRef: s.ref };
          }
        }
        if (hit && hit.atMil <= 40) break;   // 出门口就撞：最要紧的情况，不必再往下探
      }
      if (hit) {
        list.push({ pad: num == null ? null : String(num), net: net || null,
          x: +x.toFixed(2), y: +y.toFixed(2), ...hit });
      }
    }
  } catch (e) { list.push({ err: errStr(e) }); }
  return list;
};

// DRC 结果是个多层树：group → 子组(title/list) → 错误项。错误项的正文
// （errorObjType / minDistance / shouldBe / pos）在叶子上，原来只取 g.list.length
// 会退化成「Clearance Error × 1」这种没法行动的信息——排查时还得连回工程自己展开。
// 这里递归到叶子，把可行动字段一并留下；解析不到叶子时保守按「有错」处理，不能假 clean。
const flattenDrc = (node, acc, depth) => {
  if (!node || depth > 8) return acc;
  if (Array.isArray(node)) {
    for (const x of node) flattenDrc(x, acc, depth + 1);
    return acc;
  }
  if (typeof node !== 'object') return acc;
  if (node.errorObjType || node.errorType) {
    const p = (node.explanation && node.explanation.param) || {};
    acc.push({
      type: node.errorType || null,
      obj: node.errorObjType || null,           // 如 Slot Region to Track
      rule: node.ruleName || null,
      layer: node.layer || null,
      obj1: node.obj1 ? (node.obj1.suffix || node.obj1.typeName || null) : null,
      obj2: node.obj2 ? (node.obj2.suffix || node.obj2.typeName || null) : null,
      minDistance: p.minDistance || null,       // 实测间距
      shouldBe: p.shouldBe || null,             // 规则要求
      pos: node.pos || (node.explanation && node.explanation.errData
        && node.explanation.errData.position) || null,
    });
    return acc;
  }
  for (const k of Object.keys(node)) {
    if (k === 'parentId' || k === 'objs' || k === 'visible' || k === 'title' || k === 'id') continue;
    flattenDrc(node[k], acc, depth + 1);
  }
  return acc;
};
const drcOnce = async () => {
  try {
    const r = peelVal(await eda.pcb_Drc.check(false, false, true));
    if (!Array.isArray(r)) return r;
    return r.map(g => {
      const errs = flattenDrc(g, [], 0);
      // 有 list 却解析不出叶子 = 结构变了；按 1 个错计，宁可多跑一档也不能假通过
      const count = errs.length || ((g.list && g.list.length) ? 1 : 0);
      return { name: g.name, count, errors: errs.slice(0, 12) };
    });
  } catch (e) { return errStr(e); }
};
const isClean = (d) => Array.isArray(d) && d.every(g => !g.count);

// ---- 5) 自动布线（作业模型）：ULTRA_FAST(2) + 45 度 + engineConfig 线宽分级 ----
// 提交语义：几何只在作业 completed 时提交，必须轮询到 completed 才能往下走。
const routeOnce = async (pf) => {
  const t0 = Date.now();
  // engineDefault 档：不传 engineConfig，让引擎按设计规则自己定线宽。
  // 加它是因为实测（2026-12-08，555+Type-C 板）线宽分级反而更差：
  // 分级档 20mil 电源线在 Type-C 附近无解，引擎硬穿（13 条 Clearance，含 Track-to-Via 0mil）；
  // 同一块板退回引擎默认（全 10mil）只剩 5 条。分级是"更好"的尝试，不能变成"必须"。
  const classes = pf.engineDefault ? null : buildClasses(pf);
  const props = {
    optimization: 2,
    cornerStyle: 0,
    existingPrimitiveMode: 'remove',   // 重布时推倒旧走线
  };
  // 间距规则对所有档位都传（含 engine-default 兜底档）：这一项与线宽无关，
  // 只是把引擎自己的下限抬到「DRC 基准 + 余量」，避免它把过孔压在规则边上。
  props.engineConfig = {
    layers: enabledSignal.map((id) => ({ id, use: 'signal' })),
    rules: ENGINE_RULES,
  };
  if (classes) props.engineConfig.classes = classes;
  let routing = null;
  try {
    const handle = await eda.pcb_Document.startAutoRouting(props);
    const jobId = handle && handle.jobId;
    if (!jobId) throw new Error('startAutoRouting 未返回 jobId');
    let st = null;
    for (let i = 0; i < 900; i++) {
      await sleep(1000);
      st = peelVal(await eda.pcb_Document.getAutoJobStatus(jobId)) || null;
      const state = st && st.state;
      if (state === 'completed' || state === 'failed' || state === 'canceled') break;
    }
    routing = { jobId, state: st && st.state, progress: st && st.progress,
      err: st && st.error ? (st.error.message || st.error.code) : null,
      ms: Date.now() - t0 };
  } catch (e) { return { routing: null, err: errStr(e), classes }; }
  if (!routing || routing.state !== 'completed') return { routing, err: 'routing job 未完成', classes };

  // 回读验证：参数传进去不等于生效，读回真实图元才算证据
  let routedNets = [], widthVerify = [];
  try {
    const lines = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    const byNet = {};
    for (const l of lines) {
      let net = null, w = null;
      try { net = l.getState_Net(); } catch (e) {}
      try { w = l.getState_LineWidth(); } catch (e) {}
      if (net == null || w == null) continue;
      if (!byNet[net]) byNet[net] = {};
      byNet[net][w] = (byNet[net][w] || 0) + 1;
    }
    routedNets = Object.keys(byNet).sort();
    widthVerify = routedNets.map(n => ({
      net: n, widths: Object.keys(byNet[n]).map(Number).sort((a, b) => a - b),
      segs: Object.values(byNet[n]).reduce((a, b) => a + b, 0) }));
  } catch (e) { out.widthVerifyErr = errStr(e); }

  routing.total = needNets.length || nets.length;
  routing.done = needNets.filter(n => routedNets.includes(n)).length;
  routing.success = true;
  routing.unrouted = needNets.filter(n => !routedNets.includes(n));
  return { routing, widthVerify, classes, err: null };
};

// ---- 6) GND 覆铜（两段式：Pour 边框 → rebuildAllCopperRegions 灌铜）----
const pourOnce = async () => {
  const pour = { regions: [], pouredCount: 0, pouredLayers: [], rolled_back: false };
  if (!(hasGnd && rect)) {
    pour.skipped = !hasGnd ? 'board has no GND net' : 'no outline rect';
    return pour;
  }
  const [X0, Y0, X1, Y1] = rect;
  const polySrc = [X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0];
  const targets = COPPER_LAYERS >= 4 ? [1, 2, 15] : [1, 2];
  for (const ly of targets) {
    try {
      const pg = eda.pcb_MathPolygon.createPolygon(polySrc);
      const made = !!peelVal(await eda.pcb_PrimitivePour.create(
        'GND', ly, pg, 'solid', false, 'gnd_' + ly, 5, 10, false));
      pour.regions.push({ layer: ly, created: made });
    } catch (e) { pour.regions.push({ layer: ly, err: errStr(e) }); }
  }
  try {
    const poured = peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || [];
    pour.pouredCount = poured.length;
    pour.pouredLayers = poured
      .map(p => (typeof p === 'object' ? p.layer : undefined))
      .filter(v => v !== undefined);
  } catch (e) { out.pourRebuildErr = errStr(e); }
  return pour;
};

const removePours = async () => {
  try {
    const ids = peelVal(await eda.pcb_PrimitivePour.getAllPrimitiveId()) || [];
    if (ids.length) {
      peelVal(await eda.pcb_PrimitivePour.delete(ids));
      await sleep(500);
      peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions());
      await sleep(500);
    }
    const after = peelVal(await eda.pcb_PrimitivePoured.getAll()) || [];
    return after.length;
  } catch (e) { out.rollbackErr = errStr(e); return -1; }
};

// ---- 7) 丝印：最终板框确定后才建（重试会重复叠字），顶层丝印层 3 ----
const drawSilk = async (r) => {
  const silk = { items: [] };
  if (!r) return silk;
  const [X0, Y0, X1, Y1] = r;
  const cx = (X0 + X1) / 2;
  const mk = async (text, y, fontSize) => {
    try {
      const t = peelVal(await eda.pcb_PrimitiveString.create(
        3, cx, y, text, 'default', fontSize, 6, 5, 0, false, 0, false, false));
      silk.items.push({ text, ok: !!t });
    } catch (e) { silk.items.push({ text, ok: false, err: errStr(e) }); }
  };
  await mk(SILK_TITLE, Y1 - 60, 60);
  await mk('wishcast', Y0 + 60, 40);
  return silk;
};

// ---- 8) 布局轮 × 线宽阶梯 × 覆铜 × DRC ----
// 第 1 轮跑完整阶梯（质量优先）；后续轮只跑实测最有希望的两档（省时间）：
// engine-default 实测 4~5 个错、relaxed 次之；strict/standard 的分级反而让引擎无解（13 个错）。
const profilesForRound = (round) => {
  if (round === 1) return WIDTH_PROFILES;
  const byName = {};
  for (const pf of WIDTH_PROFILES) byName[pf.name] = pf;
  return [byName['relaxed'], byName['engine-default']].filter(Boolean);
};

const tStart = Date.now();
const rounds = [];
let chosen = null;
for (let round = 1; round <= MAX_LAYOUT_ROUNDS; round++) {
  const tRound = Date.now();
  if (round > 1) {
    // 先删旧板框：它按上一轮布局外扩，留着会框住新布局、也可能约束布局引擎
    out.clearedOutlines = (out.clearedOutlines || 0) + (await clearOutlines());
  }
  const lay = await doAutoLayout();
  if (lay.state !== 'completed') {
    rounds.push({ round, layout: lay, error: '自动布局未完成：' + lay.state,
      ms: Date.now() - tRound });
    break;   // 布局本身跑不动，换轮没意义
  }
  bbox = await padBBox();
  const ol = await drawOutline(bbox);
  if (!ol.ok) {
    rounds.push({ round, layout: lay, bbox, error: '板框绘制失败', ms: Date.now() - tRound });
    break;
  }
  rect = ol.rect;
  // 槽的位置跟着连接器一起被布局挪动，每轮必须重扫
  slotHazards = await scanSlotHazards();
  slotGeom = await readSlotGeometry();
  trappedPads = await nearSlotPads(slotGeom.slots);
  escapeBlocked = await escapeBlockedPads(slotGeom.slots, rect);
  padsDump = await dumpPads();
  const keepouts = SLOT_KEEPOUT_ENABLED ? await addSlotKeepouts(slotHazards) : [];
  if (SLOT_KEEPOUT_ENABLED && round === 1) out.slotKeepouts = keepouts;
  const sizeMm = [((rect[2] - rect[0]) * 0.0254).toFixed(2),
                  ((rect[3] - rect[1]) * 0.0254).toFixed(2)];
  const fingerprint = await layoutFingerprint();
  const attempts = [];
  let roundChosen = null;
  for (const pf of profilesForRound(round)) {
    const r = await routeOnce(pf);
    if (!r.routing || r.routing.state !== 'completed') {
      attempts.push({ profile: pf.name, error: r.err || 'routing 未完成' });
      continue;
    }
    let pour = await pourOnce();
    let d = await drcOnce();
    let dBefore = null;
    if (!isClean(d) && pour.pouredCount > 0) {
      // 删覆铜重查之前，先留一份「有覆铜时」的快照。
      // 没有它会有两个盲区（2026-12-08 实测）：① 分不清某个错是覆铜避让造成的、还是走线本身违规；
      // ② 更糟——删掉覆铜后 GND 焊盘立刻变成「未连接」，而覆铜在时它们本是连通的，
      //    于是真因（比如只剩 2 个 VBUS 焊盘没连）被一堆假的 GND 连接错误盖住。
      dBefore = d;
      pour.remainingPoured = await removePours();
      pour.rolled_back = true;
      d = await drcOnce();
    }
    const errCount = (Array.isArray(d) ? d : []).reduce((a, g) => a + (g.count || 0), 0);
    const errBefore = (Array.isArray(dBefore) ? dBefore : []).reduce((a, g) => a + (g.count || 0), 0);
    attempts.push({ profile: pf.name, power: pf.power, powerNeck: pf.powerNeck,
      signal: pf.signal, routed: r.routing.done + '/' + r.routing.total,
      rolled_back: pour.rolled_back, drcErrors: errCount, drc: d,
      drcErrorsBeforeRollback: pour.rolled_back ? errBefore : null,
      drcBeforeRollback: dBefore });
    if (isClean(d)) { roundChosen = { pf, r, pour, drc: d }; break; }
    await removePours();   // 这一档过不了：清场，下一档推倒重布
    if (Date.now() - tStart > TOTAL_BUDGET_MS) break;
  }
  const nums = attempts.map(a => (typeof a.drcErrors === 'number' ? a.drcErrors : 999));
  rounds.push({ round, sizeMm, fingerprint, pads: bbox ? bbox.pads : null,
    keepouts: keepouts.filter(k => k.ok).length, attempts,
    slotCount: slotGeom.slots.length, trappedPads: trappedPads.length,
    escapeBlocked: escapeBlocked.length,
    verdict: roundChosen ? 'PASS' : 'FAILED',
    bestErrors: nums.length ? Math.min.apply(null, nums) : null,
    ms: Date.now() - tRound });
  // 禁布区只为布线服务：交付工程里不留（删掉不影响已成立的间距结论，DRC 自己会查槽）
  const keepoutRemoved = await removeKeepouts(keepouts);
  if (keepoutRemoved) out.keepoutsRemoved = (out.keepoutsRemoved || 0) + keepoutRemoved;
  if (roundChosen) { chosen = roundChosen; break; }
  if (Date.now() - tStart > TOTAL_BUDGET_MS) { out.budgetExceeded = true; break; }
}

out.bbox = bbox;
out.slotHazards = slotHazards;              // 旧路：带 SLOT 孔的焊盘（pad 号 + 宽高）
out.slotHazardsPadHole = slotHazards.length;
out.slotGeom = slotGeom;                    // 新路：封装源码 layerId=12 的 FILL + 刚体拟合
out.slotTrappedPads = trappedPads;          // 中心到槽边 <12mil 的焊盘：直出必穿槽，布线前就能算出来
out.slotEscapeBlocked = escapeBlocked;      // 朝板内直出 200mil 内撞槽的焊盘（真正会失败的那批）
out.padsDump = padsDump;                    // 有网络焊盘的坐标表：设计「绕槽预布线」时要的那份数据
out.outline = { ok: !!rect, rect };
out.layoutRounds = rounds;
// 每轮摘要：板框尺寸 + 布局指纹 + 结论，用来证明"重试确实换了布局"而不是同一布局跑三遍
out.layoutAttempts = rounds.map(r => ({ round: r.round, sizeMm: r.sizeMm,
  fingerprint: r.fingerprint, slotCount: r.slotCount, trappedPads: r.trappedPads,
  escapeBlocked: r.escapeBlocked,
  verdict: r.verdict, bestErrors: r.bestErrors, ms: r.ms }));
// 兼容旧字段：按轮次展平的阶梯明细（放最后一轮）
out.widthAttempts = rounds.length ? (rounds[rounds.length - 1].attempts || []) : [];

if (!chosen) {
  // 把所有轮、所有档的 DRC 叶子去重成「谁跟谁、差多少」的清单：
  // 这是排查时真正要的那几列，原来 error 只塞 {name,count}，等于让人重连工程再查一遍。
  const seen = {}, blockers = [];
  // 有覆铜时的错误另存一份：删覆铜会把 GND 焊盘变成"未连接"，那份清单会掩盖真因。
  const seenP = {}, blockersPour = [];
  for (const rd of rounds) {
    for (const a of (rd.attempts || [])) {
      if (Array.isArray(a.drcBeforeRollback)) {
        for (const g of a.drcBeforeRollback) {
          for (const e of (g.errors || [])) {
            const key = [e.obj, e.obj1, e.obj2].join('|');
            if (seenP[key]) continue;
            seenP[key] = 1;
            blockersPour.push({ round: rd.round, profile: a.profile, obj: e.obj,
              obj1: e.obj1, obj2: e.obj2, minDistance: e.minDistance,
              shouldBe: e.shouldBe, layer: e.layer });
          }
        }
      }
      for (const g of (Array.isArray(a.drc) ? a.drc : [])) {
        for (const e of (g.errors || [])) {
          const key = [e.obj, e.obj1, e.obj2].join('|');
          if (seen[key]) continue;
          seen[key] = 1;
          blockers.push({ round: rd.round, profile: a.profile, obj: e.obj,
            obj1: e.obj1, obj2: e.obj2, minDistance: e.minDistance,
            shouldBe: e.shouldBe, layer: e.layer, pos: e.pos });
        }
      }
    }
  }
  out.drcBlockers = blockers.slice(0, 24);
  out.drcBlockersWithPour = blockersPour.slice(0, 24);
  const slotHit = blockers.some(b => String(b.obj || '').indexOf('Slot') >= 0);
  const slotN = (slotGeom.slots || []).length || slotHazards.length;
  let hint = '';
  if (slotHit && slotN) {
    const who = escapeBlocked.filter(t => t && t.pad).slice(0, 6)
      .map(t => t.net + '.' + t.pad + ' 出线' + t.atMil + 'mil 处 ' + t.distMil + 'mil');
    hint = '；冲突点落在板上的 ' + slotN + ' 处定位槽（slot，封装内 layerId=12 的 FILL）附近。'
      + '引擎不把 slot 当障碍（实测禁布区 NO_WIRES 也无效，线仍走进 10.7mil < 12mil 边界），'
      + '所以这是布局几何问题，不是参数问题。'
      + (who.length ? '朝着板内直出就会撞槽的焊盘共 ' + escapeBlocked.length + ' 个：' + who.join('、') + '。' : '')
      + '可选处置：① 换定位柱为通孔的连接器封装；② 这几根电源线改由脚本预布（绕开槽）后再交引擎；'
      + '③ 换朝向重新布局，让被卡焊盘的逃逸方向离开槽区。';
  } else if (blockers.length) {
    hint = '；冲突清单见 drcBlockers（对象类型 / 实测间距 / 规则要求 / 坐标）';
  }
  const sizes = out.layoutAttempts.map(a => (a.sizeMm ? a.sizeMm.join('×') : '?')).join(' / ');
  out.error = '重试 ' + rounds.length + ' 轮布局（板框 ' + sizes + ' mm）× 线宽阶梯仍未通过 DRC'
    + (out.budgetExceeded ? '（已到时间预算上限，停止重试）' : '')
    + '：' + JSON.stringify(out.widthAttempts).slice(0, 240) + hint;
  return out;
}

const chosenRound = rounds[rounds.length - 1];
out.layout = { round: chosenRound.round, sizeMm: chosenRound.sizeMm,
  fingerprint: chosenRound.fingerprint, retries: rounds.length - 1 };
out.widthClasses = { profile: chosen.pf.name, railNets, sigNets, gndNets,
  classes: chosen.r.classes
    ? chosen.r.classes.map(c => ({ name: c.name, width: c.width, neck: c.neck, count: c.nets.length }))
    : null,
  note: chosen.pf.engineDefault ? '兜底档：未做线宽分级，按引擎默认线宽布线' : null };
out.routing = chosen.r.routing;
out.widthVerify = chosen.r.widthVerify;
out.pour = chosen.pour;
out.drc = chosen.drc;

// ---- 8.5) 丝印（只建一次）+ 丝印后 DRC 复查 ----
// 原流程是"先丝印后 DRC"，丝印是参与检查的。本轮把丝印挪到选定之后，所以补一次复查：
// 只为留证据（丝印层实测从不产生间距错误），真有问题如实记录，不阻断交付。
out.silk = await drawSilk(rect);
try {
  const d2 = await drcOnce();
  const n = (Array.isArray(d2) ? d2 : []).reduce((a, g) => a + (g.count || 0), 0);
  out.drcAfterSilk = { errors: n, detail: n ? d2 : null };
} catch (e) { out.drcAfterSilkErr = errStr(e); }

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
  // .epro2 工程包（最后导出：需「工程管理>下载工程」权限，无权限失败不影响三件套）
  try {
    const epro2 = peelVal(await eda.sys_FileManager.getProjectFileByProjectUuid(
      PROJ, %PROJNAME%, undefined, 'epro2'));
    if (epro2) {
      const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
        MFG_DIR + '/project.epro2', epro2)) || false;
      mfg.epro2 = { size: epro2.size, saved };
    }
  } catch (e) { mfg.epro2Err = errStr(e); }
} catch (e) { out.mfgErr = errStr(e); }
out.mfg = mfg;

return out;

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
// 仅自测/演练用：强制所有档位判为 DRC 未清零，用来验证「失败也出产物」链路（默认关）。
// 开启时落盘 forcedFailForTest=true，冲突对象名带 [SELF-TEST]，绝不冒充真实板错。
const DEV_FORCE_DRC_FAIL = %DEV_FORCE_DRC_FAIL%;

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
let docTabId = null;   // 覆铜前"落盘重开"要用，提到外层（原来 const 在 try 块里取不到）
try {
  docTabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
  if (docTabId) await eda.dmt_EditorControl.waitForDocumentReady(docTabId);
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
// 为了「GND 地平面缺一面」额外重抽布局的次数上限。只博一次：
// 缺面多由布线碎片导致，换摆放有概率拿到完整两面，但系统性缺失多抽也无解。
const POUR_RETRY_MAX = 1;

// 结构约束：需求里写了"尺寸不超过 30x25mm"才有值（[长边, 短边]，mm），否则 null。
// 官方挑战目标里的"结构约束"落到这里：autoLayout 给出的板框是随机的，
// 所以允许它"重抽"，但只有满足上限的那一轮才允许被选中——
// 判据按"长边配长边、短边配短边"，因为布局能把板子转 90°。
const MAX_SIZE_MM = %MAX_SIZE_MM%;
// ---- 尺寸守门：不改引擎，只挑样本（2026-12-13 第二版）----
// 依据（探针 9/12 + 真机 v21/v22，docs/2026-12-13_0150 与 *_0320）：
//   · 三次布局**起点逐位相同**（复位校验 backToBase=true、指纹回到 p96-pqxa3y），
//     仍给出 21.95×20.65 / 22.60×18.22 / 22.26×21.90 三个尺寸 ⇒ 随机在引擎内部；
//   · startAutoLayout 的封装层 arity=0、源码里 rpcCall 不带任何入参 ⇒ 没有 seed 可传；
//   · 板框确实是硬边界（40mm 框内布局成功、24.4mm 框直接抛异常），
//     所以"先画定尺寸框"一度看起来是解法 —— 但真机证伪：
//     v21 定框（目标 34.15×33.23）放不下 → 放宽 2 档到 36.15×35.23，
//     随后布线 15 条 `Slot Region to Track`、13.4 分钟 FAILED；
//     v22 同代码不设框 → **2 分钟 PASS、std-grid、偏离网格 0%**。
//     框把器件挤在固定区域，走线更密、更贴连接器的槽，通过率换确定性，不划算。
// ⇒ 放弃"约束引擎"，改成"**只接受外形合格的那一次抽签**"：
//   布局仍是引擎自由发挥（不牺牲通过率），但量一下外形，不合格就重抽，
//   抽满 maxTries 仍不合格就取最接近的并如实标记 miss。
//   目标外形取基线里**真实存在过的那一块**（sizeNominalMm），不是"W 中位 × H 中位"拼的虚构值。
const SIZE_GATE = %SIZE_GATE%;     // null 或 { mm:[W,H], tolPct:4, maxTries:4, source, run, n }
const sizeFits = (sizeMm) => {
  if (!MAX_SIZE_MM || !sizeMm) return true;
  const a = Math.max(sizeMm[0], sizeMm[1]);
  const b = Math.min(sizeMm[0], sizeMm[1]);
  const A = Math.max(MAX_SIZE_MM[0], MAX_SIZE_MM[1]);
  const B = Math.min(MAX_SIZE_MM[0], MAX_SIZE_MM[1]);
  return a <= A + 0.01 && b <= B + 0.01;
};

const doAutoLayout = async (maxPolls) => {
  let job = null;
  try {
    const h = peelVal(await eda.pcb_Document.startAutoLayout());
    job = h && h.jobId;
  } catch (e) { return { job: null, state: null, progress: 0, err: errStr(e) }; }
  if (!job) return { job: null, state: null, progress: 0, err: 'startAutoLayout 未返回 jobId' };
  let state = null, progress = 0;
  const polls = Number(maxPolls) || 120;
  for (let i = 0; i < polls; i++) {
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

// 单个焊盘/引脚图元的**外沿**轴对齐 bbox。
// 必须取外沿，不能只取中心。
// 2026-12-09 实测（tools/pcb_probe/2026-12-09_1730_焊盘外沿bbox与最小边距.py）：
//   电感 L1 的焊盘 118.1×216.5mil、rot=90 → 轴对齐半宽 108.25mil，
//   中心 970.9 的外沿是 862.65，而「中心+100mil」的框左边是 870.9，
//   差 −8.25mil ⇒ DRC 报 `Board Outline to SMD Pad 0mil >= 11.8mil`，
//   报错对象的 id 与这两个焊盘逐一对上。
//   改按外沿算后（边距仍 100mil）同一块板 DRC 直接清零，框 24.80×20.86 → 27.83×21.47mm。
// 代价是框比原来大一圈，但这圈本来就在板外——旧框是压着焊盘的，不能算"省面积"。
// 同一份算法两处用（板框 / 丝印避让），不复制粘贴：改错一处就两处一起错，比不一致好。
const edgeBoxOf = (p) => {
  let x = null, y = null, rot = 0, raw = null;
  try { x = (typeof p.x === 'number') ? p.x : p.getState_X(); } catch (e) {}
  try { y = (typeof p.y === 'number') ? p.y : p.getState_Y(); } catch (e) {}
  if (typeof x !== 'number' || typeof y !== 'number') return null;
  try { rot = Number(p.getState_Rotation()) || 0; } catch (e) {}
  try { raw = p.getState_Pad(); } catch (e) {}
  let w = 0, h = 0;
  if (Array.isArray(raw)) {
    // 实测形状为 [kind, w, h, ...]；RECT 的 w/h 是未旋转尺寸，必须自己按 rot 换轴
    w = Number(raw[1]) || 0;
    h = (raw.length > 2 ? Number(raw[2]) : 0) || w;
  } else if (typeof raw === 'number') { w = h = raw; }
  const a = (rot * Math.PI) / 180;
  const hw = (Math.abs(Math.cos(a)) * w + Math.abs(Math.sin(a)) * h) / 2;
  const hh = (Math.abs(Math.sin(a)) * w + Math.abs(Math.cos(a)) * h) / 2;
  return { x0: x - hw, y0: y - hh, x1: x + hw, y1: y + hh };
};

const padBBox = async () => {
  try {
    const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
    const xs = [], ys = [];
    let n = 0;
    for (const p of pads) {
      const b = edgeBoxOf(p);
      if (!b) continue;
      n++;
      xs.push(b.x0, b.x1);
      ys.push(b.y0, b.y1);
    }
    if (!xs.length) return null;
    return { x0: Math.min(...xs), y0: Math.min(...ys),
             x1: Math.max(...xs), y1: Math.max(...ys), pads: n };
  } catch (e) { out.bboxErr = errStr(e); return null; }
};

// ---- 板框基准：焊盘 ∪ 封装本体 ----
// 依据（2026-12-12 实测 out/ds1_v5）：DS1 = 0.96 寸 OLED 模块，封装
// `OLED-TH_4P-L27.8-W27.3_MC096GW` 的 4 个信号焊盘只占一条 100mil 长、63mil 宽的窄条，
// 但四角有 4 个 r=45.276mil 的**安装孔**（封装源码里是 layerId=12 的 CIRCLE FILL，
// 本地坐标 ±458.66 / -956.69 / -19.69）。板框按「焊盘 bbox + 100mil」生成时正好从孔上
// 切过去 → DRC `Board Outline to Slot Region 2.6mil（需 >= 11.8mil）`，7/7 线宽档全有。
// 这类孔既不是 SLOT 孔焊盘（scanSlotHazards 扫不到），也不在板上图元里
// （pcb_PrimitiveFill / Region 的 getAll 均为 0），只能从封装几何取。
//
// lib_Footprint.getGeometry(fp.uuid, 'project') 的 fullBBox（丝印+焊盘+3D 轮廓）可用；
// 实测把 fp.libraryUuid 当库地址传会返回 undefined，必须传 'project'。
const OUTLINE_MARGIN_MIL = 100;   // 焊盘外沿再让 100mil：连接器逃逸与丝印留边
const BODY_BOX_MAX_MIL = 4000;    // 单边超 101.6mm 的「本体」视为脏数据，丢掉并留痕
const _fpBodyCache = {};
const fpBodyBox = async (uuid, libUuid) => {
  if (_fpBodyCache[uuid] !== undefined) return _fpBodyCache[uuid];
  let box = null;
  for (const libId of [libUuid, 'project']) {
    if (!libId) continue;
    try {
      const g = peelVal(await eda.lib_Footprint.getGeometry(uuid, libId));
      const geo = g || null;
      if (geo && geo.fullBBox) {
        const b = geo.fullBBox;
        const r = [Number(b.minX), Number(b.minY), Number(b.maxX), Number(b.maxY)];
        if (r.every(v => Number.isFinite(v)) && r[2] > r[0] && r[3] > r[1]) box = r;
      }
    } catch (e) { /* 换下一个库地址 */ }
    if (box) break;
  }
  _fpBodyCache[uuid] = box;
  return box;
};

// 本体框从封装本地坐标换到板坐标：绕锚点转 −rot（`getState_Rotation()` 的正号方向是
// 顺时针，与数学正方向相反）。
// 依据（2026-12-12 实测 tools/pcb_probe/2026-12-12_1640_本体框旋转符号判定.py，
// 在废弃工程 out/ds1_v5 上以 DRC 当裁判）：
//   pads-only        → `Board Outline to Slot Region 2.6mil`（复现 v5 的失败，口径已校准）
//   pads+body(+rot)  → 该错消失，但板框 57.85×34.60mm（把本体放到了焊盘另一侧）
//   pads+body(−rot)  → 该错消失，板框 33.13×34.60mm（最小且正确）
// 早期版本对 ±rot 取包络「求稳」，结果 DS1 那个偏在原点一侧的框被拉成 2080mil 宽，
// v6 的板框直接翻倍到 57.93mm —— 保守不等于安全，错的方向一样要付面积的代价。
const rotEnvelope = (local, ax, ay, rotDeg) => {
  const a = -(Number(rotDeg) || 0) * Math.PI / 180;
  const ca = Math.cos(a), sa = Math.sin(a);
  const xs = [], ys = [];
  for (const p of [[local[0], local[1]], [local[2], local[1]],
                   [local[2], local[3]], [local[0], local[3]]]) {
    xs.push(ax + ca * p[0] - sa * p[1]);
    ys.push(ay + sa * p[0] + ca * p[1]);
  }
  return [Math.min.apply(null, xs), Math.min.apply(null, ys),
          Math.max.apply(null, xs), Math.max.apply(null, ys)];
};

// 点/盒到矩形板框的最小距离（盒在框内为正）：判「板框离器件本体还有多少」用它
const boxClearOfRect = (box, r) => Math.min(box[0] - r[0], r[2] - box[2], box[1] - r[1], r[3] - box[3]);

const boardBBox = async () => {
  const pads = await padBBox();
  if (!pads) return null;
  const merged = { x0: pads.x0, y0: pads.y0, x1: pads.x1, y1: pads.y1, pads: pads.pads };
  const bodies = [], skipped = [];
  try {
    const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
    for (const c of comps) {
      let ref = null, fp = null, pid = null, ax = null, ay = null, rot = 0;
      try { ref = c.getState_Designator(); } catch (e) {}
      try { pid = c.getState_PrimitiveId(); } catch (e) {}
      try { fp = c.getState_Footprint(); } catch (e) {}
      try { ax = Number(c.getState_X()); } catch (e) {}
      try { ay = Number(c.getState_Y()); } catch (e) {}
      try { rot = Number(c.getState_Rotation()) || 0; } catch (e) {}
      if (!fp || !fp.uuid || !Number.isFinite(ax) || !Number.isFinite(ay)) continue;
      const local = await fpBodyBox(fp.uuid, fp.libraryUuid);
      if (!local) { skipped.push({ ref, why: 'getGeometry 无 fullBBox' }); continue; }
      const w = local[2] - local[0], h = local[3] - local[1];
      if (w > BODY_BOX_MAX_MIL || h > BODY_BOX_MAX_MIL) {
        skipped.push({ ref, why: '本体 ' + Math.round(w) + '×' + Math.round(h) + 'mil 超限' });
        continue;
      }
      const b = rotEnvelope(local, ax, ay, rot);
      // 自检：本体框必须罩住自己的焊盘。旋转约定若在某个封装上反过来，框会跑到另一边——
      // 那种情况下宁可退回「只用焊盘」，也不能让板框凭一个错方向的框无谓长胖 24mm。
      let padBox = null;
      if (pid != null) {
        try {
          const pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
          for (const q of pins) {
            const pb = edgeBoxOf(q);
            if (!pb) continue;
            padBox = padBox ? [Math.min(padBox[0], pb.x0), Math.min(padBox[1], pb.y0),
                               Math.max(padBox[2], pb.x1), Math.max(padBox[3], pb.y1)] : [pb.x0, pb.y0, pb.x1, pb.y1];
          }
        } catch (e) {}
      }
      if (padBox && (b[2] < padBox[0] || b[0] > padBox[2] || b[3] < padBox[1] || b[1] > padBox[3])) {
        skipped.push({ ref, why: '本体框与自身焊盘不相交（旋转约定不符），已退回焊盘口径' });
        continue;
      }
      bodies.push({ ref, box: b.map(v => +v.toFixed(1)) });
      merged.x0 = Math.min(merged.x0, b[0]); merged.y0 = Math.min(merged.y0, b[1]);
      merged.x1 = Math.max(merged.x1, b[2]); merged.y1 = Math.max(merged.y1, b[3]);
    }
  } catch (e) { out.compBoxErr = errStr(e); }
  merged.bodies = bodies;
  merged.skipped = skipped;
  return merged;
};

// 板框落定后，器件本体到板边的距离（含 100mil 外扩）。这是「板框压到 10mil 以上」的
// 几何证明：孔/本体 ⊂ merged bbox ⊂ rect − 100mil。
const bodyClearanceOf = (b, r) => {
  if (!b || !r) return null;
  let min = Infinity;
  for (const it of (b.bodies || [])) min = Math.min(min, boxClearOfRect(it.box, r));
  return Number.isFinite(min) ? +min.toFixed(2) : null;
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

const drawRect = async (r) => {
  if (!r) return { ok: false, rect: null };
  const [X0, Y0, X1, Y1] = r;
  try {
    const polygon = eda.pcb_MathPolygon.createPolygon(
      [X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0]);
    const ok = !!peelVal(await eda.pcb_PrimitivePolyline.create('', 11, polygon, 0.2, false));
    return { ok, rect: [X0, Y0, X1, Y1] };
  } catch (e) { out.outlineErr = errStr(e); return { ok: false, rect: [X0, Y0, X1, Y1] }; }
};

const drawOutline = async (b) => {
  if (!b) return { ok: false, rect: null };
  const M = OUTLINE_MARGIN_MIL;
  return drawRect([b.x0 - M, b.y0 - M, b.x1 + M, b.y1 + M]);
};

// ---- 尺寸守门：布局后量外形，合格才放行 ----
// 目标外形与容差都来自基线（`sizeNominalMm` 是历史上真实出现过的那一块）。
// 为什么量「boardBBox + 200mil」而不是 padBBox：历史 sizeMm 就是按板框（焊盘 ∪ 封装本体
// 再外扩 100mil）算的，换口径等于拿两把尺子比长短。boardBBox 慢一点，但口径一致。
//
// ⚠ 两个坑都踩过了，写在函数前面免得再来一次：
// ①量尺寸必须发生在**去耦挪动之后**。v25 判"命中 33.5×32.63"，去耦把 C_IN 挪到板框外，
//   最终板框 39.37×32.63、面积 +16.3%，交付出去还是 DEGRADED。判据的输入必须在它执行时
//   已经定稿 —— 同型错第三次（前两次：snapshotExistingVias 落在 const 之前、质量门放在
//   覆铜降级之前）。
// ②重抽必须先把器件**搬回导入态**。器件已在完成态时再调 startAutoLayout，引擎往往直接
//   返回同一张图：v26/v27 各抽 4 次，尺寸逐位相同（36.1×32.63 ×4、35.25×32.63 ×4），
//   等于把同一张图量了四遍，白烧 45s。探针 9 之所以能连出三个不同结果，正因为每次都复位。
let layoutBasePos = null;
const snapshotLayoutBase = async () => {
  try {
    const cs = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
    const rows = [];
    for (const c of cs) {
      let des = null, x = null, y = null, rot = 0;
      try { des = c.getState_Designator ? c.getState_Designator() : null; } catch (e) {}
      try { x = c.getState_X(); } catch (e) {}
      try { y = c.getState_Y(); } catch (e) {}
      try { rot = Number(c.getState_Rotation()) || 0; } catch (e) {}
      if (des && typeof x === 'number' && typeof y === 'number') rows.push({ des, x, y, rot });
    }
    return rows.length ? rows : null;
  } catch (e) { return null; }
};
const restoreLayoutBase = async (base) => {
  if (!base || !base.length) return { moved: 0, missed: 0 };
  const byDes = {};
  for (const b of base) byDes[b.des] = b;
  let moved = 0, missed = 0;
  try {
    const cs = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
    for (const c of cs) {
      let des = null;
      try { des = c.getState_Designator ? c.getState_Designator() : null; } catch (e) {}
      const b = des ? byDes[des] : null;
      if (!b) { missed++; continue; }
      try {
        c.setState_X(b.x); c.setState_Y(b.y);
        if (typeof c.setState_Rotation === 'function') c.setState_Rotation(b.rot);
        if (typeof c.done === 'function') await c.done();
        moved++;
      } catch (e) { missed++; }
    }
  } catch (e) { return { moved, missed }; }
  await sleep(1200);      // 等画布结算，否则下一次布局读到的是搬之前的坐标
  return { moved, missed };
};

// 转置命中是否开放：目标越"方"，转置越没有几何意义，越不该开放。
// 33×36（长宽差 8.3%）转 90° 出来还是同一块板 → 给；
// 33.13×33.26（差 0.39%）转 90° 等于原地转圈 → 不给，否则长边允许范围被翻倍。
const swapAllowed = (t0, t1, minPct) => {
  const a = Math.abs(Number(t0)), b = Math.abs(Number(t1));
  if (!isFinite(a) || !isFinite(b)) return false;     // NaN 一律不给，宁可重抽
  const mx = Math.max(a, b);
  if (!(mx > 0)) return false;
  // 注意 `Number(null) === 0`、`Number('') === 0`：直接 Number() 会让"没传阈值"
  // 变成"阈值 0%"，也就是**什么都允许转置**——比不判还糟。必须先挡掉空值。
  const raw = (minPct === null || minPct === undefined || minPct === '') ? NaN : Number(minPct);
  const min = Number.isFinite(raw) ? raw : 2.0;
  return (Math.abs(a - b) / mx) * 100 >= min;
};

const layoutWithSizeGate = async (withDecoupling) => {
  const T = [Number(SIZE_GATE.mm[0]), Number(SIZE_GATE.mm[1])];
  const tol = Math.max(0.1, Number(SIZE_GATE.tolPct) || 4) / 100;
  const maxT = Math.max(1, Math.min(Number(SIZE_GATE.maxTries) || 4, 6));
  const tries = [];
  let best = null;
  let lastLay = null;            // 最后一次抽完时画布上真实存在的那个布局
  let lastDec = null;            // 与 lastLay 配套的去耦挪动记录
  for (let i = 0; i < maxT; i++) {
    let restored = null;
    if (i > 0) {
      const rs = await restoreLayoutBase(layoutBasePos);
      restored = [rs.moved, rs.missed];
    }
    const lay = await doAutoLayout();
    if (lay.state !== 'completed') {
      tries.push({ try: i + 1, state: lay.state, err: lay.err || null, restored });
      // 布局完全跑不动：不是"尺寸不合"，换抽也没用，直接收口
      return { hit: false, lay, best, tries, fatal: true };
    }
    // 去耦重定位要跟着这一次布局一起做：换了布局，电容就得按新位置重贴。
    // 它会把电容挪到板框外、让板框变大，所以必须在量尺寸之前。
    let dec = null;
    if (withDecoupling) {
      await sleep(300);              // 等作业坐标结算，否则读到的是上一轮的锚点
      dec = await placeDecouplingCaps();
      if (dec.placed > 0) await sleep(400);
    }
    const bb = await boardBBox();
    if (!bb) { tries.push({ try: i + 1, err: '读不到器件 bbox', dec, restored }); break; }
    const M = OUTLINE_MARGIN_MIL;
    const w = (bb.x1 - bb.x0 + 2 * M) * 0.0254;
    const h = (bb.y1 - bb.y0 + 2 * M) * 0.0254;
    const dW = (w - T[0]) / T[0], dH = (h - T[1]) / T[1];
    // 转置命中只对**真长方形**目标开放（判定见 swapAllowed）：33×36 被布局转 90°
    // 出来还是同一块板，不认转置等于白抽一半合格签；但目标接近正方形时，
    // "旋转"在几何上没有意义，规则只剩副作用 —— 把长边允许范围悄悄翻倍。
    // 2026-12-13 v29/v32：目标 33.13×33.26（只差 0.39%），实际 34.51/34.54×32.63
    // 长边已 +4.17%/+4.26%（超 ±4%），仅因允许转置被判"命中"，等于放过 4.2% 的
    // 尺寸差 —— 对外壳、装配孔这就是装不进去。
    const allowSwap = swapAllowed(T[0], T[1], SIZE_GATE.swapMinAspectPct);
    const dW2 = (w - T[1]) / T[1], dH2 = (h - T[0]) / T[0];
    const ok1 = Math.abs(dW) <= tol && Math.abs(dH) <= tol;
    const ok2 = allowSwap && Math.abs(dW2) <= tol && Math.abs(dH2) <= tol;
    const rec = { try: i + 1, sizeMm: [+w.toFixed(2), +h.toFixed(2)],
                  devPct: [+(dW * 100).toFixed(1), +(dH * 100).toFixed(1)],
                  decoupled: dec ? dec.placed : null, restored,
                  swapAllowed: allowSwap,
                  swapped: ok2 && !ok1, hit: ok1 || ok2 };
    tries.push(rec);
    lastLay = lay; lastDec = dec;
    const score = ok1 ? Math.abs(dW) + Math.abs(dH)
                : ok2 ? Math.abs(dW2) + Math.abs(dH2)
                : 99 + Math.abs(dW) + Math.abs(dH);
    if (!best || score < best.score) best = { rec, lay, dec, score, hit: rec.hit };
    if (rec.hit) break;
  }
  // 抽满仍不合格时，板子上留下来的只有**最后一次**抽的那张图 —— 抽签没有"回到上一张图"
  // 这回事，restoreLayoutBase 只能退回导入态。所以 best 只是记账（谁最接近），
  // 不是"选中的那一块"。
  //
  // 2026-12-13 v38 就是被旧说法骗过的：tries 是 +9.0% / +18.7% / +7.7% / +16.5%，
  // 最接近的是 +7.7%，交付的却是 38.61mm（+16.5%）。文档写着"取最接近"，代码交付的是
  // "最后一个"，而两者都被标成 hit=false，谁也看不出来。
  // 现在把 chosen 落盘：'hit' = 真命中的那次，'last' = 没命中、交付的是最后一次。
  const chosen = (best && best.hit) ? 'hit' : 'last';
  return { hit: !!(best && best.hit), chosen,
           lay: lastLay || (best ? best.lay : { state: 'failed', err: '抽签全失败' }),
           dec: lastDec || (best ? best.dec : null),
           best, tries };
};

// ---- 板框-槽：以 DRC 为准的兜底 ----
// 几何兜底（boardBBox 带封装本体）能盖住「安装孔长在本体外」之外的所有情况；
// 但只要还有识别不到的槽（比如未来某个封装用了别的表达），就必须有个不依赖我们
// 猜测的口径 —— DRC 本身就是权威口径：它说 2.6mil / 需 11.8mil，那就是 2.6mil。
// 板框先按几何画，若 DRC 仍报 Board Outline to Slot Region，就按差额外扩重画（最多 3 次）。
const OUTLINE_SLOT_CLEAR = 12;   // DRC 要求 >= 11.8mil，取 12（与 SLOT_CLEAR_MIL 一致）
const outlineSlotHits = (drcGroups) => {
  const hits = [];
  if (!Array.isArray(drcGroups)) return hits;
  for (const g of drcGroups) {
    // 只认「板框 ↔ 槽」这一组。`Slot Region to Track`（走线贴槽）也含 slot region，
    // 但那是布线的事，外扩板框既修不好、还会把尺寸顶爆 —— 单测点过这一条。
    if (!g || !/board\s*outline/i.test(String(g.name || ''))) continue;
    const errs = Array.isArray(g.errors) ? g.errors : [];
    let detail = 0;
    for (const e of errs) {
      if (!/board\s*outline/i.test(String(e.obj || ''))) continue;
      const need = parseFloat(e.shouldBe);
      const got = parseFloat(e.minDistance);
      hits.push({ need: Number.isFinite(need) ? need : 11.8,
                  got: Number.isFinite(got) ? got : 0,
                  obj: e.obj || g.name });
      detail++;
    }
    // errors 只留前 12 条；差额按最坏情况算，宁可多扩 mil 也不能二次失败
    if (!detail && g.count) hits.push({ need: 11.8, got: 0, obj: g.name, coarse: true });
  }
  return hits;
};

// 需要外扩多少：每条错按 (要求 − 实测) 取最大，再加 2mil 余量
const outlinePushOf = (hits) => {
  let worst = 0;
  for (const h of (hits || [])) worst = Math.max(worst, Math.max(0, (h.need || 0) - (h.got || 0)));
  return +(worst + 2).toFixed(2);
};

const ensureOutlineClearOfSlots = async () => {
  const rep = { tries: 0, hits: [], push: [], rect: null };
  let blockedReason = null;
  for (let i = 0; i < 3; i++) {
    const d = await drcOnce();
    // 检查器没跑起来 → 这一关等于没验。必须如实标「未验证」，
    // 不能因为 outlineSlotHits([]) 返回空就记成「0 次外扩 = 板框已合规」。
    // 板框本身的几何是可靠的（boardBBox 已按本体留 100mil）；这里只是「以官方口径复核」，
    // 复核不了就说复核不了，别把「无法确认」写成「确认无事」。
    if (isBlocked(d)) { blockedReason = drcBlockedReason(d); break; }
    const hits = outlineSlotHits(d);
    if (!hits.length) break;
    const push = outlinePushOf(hits);
    rep.hits.push(hits.slice(0, 4));
    rep.push.push(push);
    rect = [rect[0] - push, rect[1] - push, rect[2] + push, rect[3] + push];
    await clearOutlines();
    const r = await drawRect(rect);
    rep.tries++;
    if (!r.ok) { rep.err = '重画板框失败'; break; }
    await sleep(400);
  }
  rep.verified = !blockedReason;
  if (blockedReason) rep.blocked = blockedReason;
  rep.rect = rect;
  return rep;
};

let bbox = null, rect = null, lastBodyClear = null;
// DRC 检查器整体没跑起来的原因（环境性，跨档位/跨轮恒在）。
// 一旦置上就停掉后续所有档位与轮次：继续跑它们只会重复撞同一堵墙。
let envBlocked = null;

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
  // 钻孔到钻孔：DRC 要求 11.8mil，这里给 12。**必须显式给**——
  // 不给的时候引擎会在同一坐标打两个孔（Hole to Hole 0mil），而这条错足以让
  // 整个标准线宽档落选（2026-12-10 实测：std-grid/relaxed 各剩这 1 条，最后退到
  // completion 交付 8.82/9.54mil）。事后删孔风险更大：其中一个是封装自带的
  // via-in-pad（id 带后缀），删掉它会连爆 7 条 Track/Hole/Pad to Via。
  holeToHole: DRC_BASE_MIL + 6,   // 12
  via: { d: 23.62, h: 11.81 },
};

// ---- 标准线宽档（「吸附」的目标集合与验收判据）----
// 嘉立创常见整数 mil 档。人画的板都落在这个网格上（RA6E2：8 主走线 / 15·20·25·30 电源，
// 7 档；ESP32S31：3.5~23 共 9 档）。我们此前出现的 8.82 / 9.54mil = 0.224 / 0.2423mm
// 不在网格里，也不在板上的 DRC 规则表里（规则只有 0.254 与 0.127mm 两档）。
const WIDTH_GRID_MIL = [5, 6, 8, 10, 12, 15, 20, 25, 30];
const ON_GRID_TOL = 0.05;   // mil：回读值有浮点尾巴，按 0.05 容差判归档
// 判归档必须只有一处实现：探针、CLI 验收、单测都调它，
// 各写一份表达式就会出现"测试说在网格上、线上说不在"的分裂。
const isOnWidthGrid = (mil) => WIDTH_GRID_MIL.some(g => Math.abs(Number(mil) - g) <= ON_GRID_TOL);

// 标准档用**档数组**而不是单值：引擎拿到 [20,15,10] 会首选 20，走不下才逐级降，
// 既保住设计意图，又不至于为了一根 20mil 硬穿。
// 2026-12-10 同板三组实测（tools/pcb_probe/2026-12-10_2035_线宽三组对照_引擎吃不吃.py）：
//   A width:10/neck:5       → 回读 10(206 段)+5(6 段)，8.82/9.54 消失，DRC 1
//   B width:20/neck:15      → 回读 20(46)+15(4)+10+8，DRC 2（含 1 条未连通）
//   C widths:[20,15,10]     → 回读 20(79)+15+10+8+5，DRC 1
// ⇒ classes 一直是生效的；8.82/9.54 的唯一来源是 completion 档把 classes 传成 null，
//   让引擎自己造了 0.224/0.2423mm。所以「线宽分级从未生效」不是引擎不吃，是我们主动关了。
const STANDARD_WIDTHS = {
  power: [20, 15, 10],
  signal: [10, 8],
  ground: [10, 8],
};

const WIDTH_PROFILES = [
  // 标准档排最前：命中即停，交付出来的线宽天然落在网格上，不需要事后改线。
  { name: 'std-grid', widths: STANDARD_WIDTHS },
  { name: 'strict',   power: 20, powerNeck: 15, signal: 10, signalNeck: 8 },
  { name: 'standard', power: 20, powerNeck: 12, signal: 10, signalNeck: 8 },
  { name: 'relaxed',  power: 15, powerNeck: 10, signal: 8,  signalNeck: 6 },
  { name: 'engine-default', engineDefault: true },   // 兜底：交还给引擎默认线宽
];

// 内核布线器（optimization=1，优先布通率）的两档。
// 它是「引擎质量」这条轴上的第一个变量，与线宽分级正交：
// 极速引擎（optimization=2）官方定性就是「布通质量不作为首要目标」，
// 而 IPCB_AutoRoutingProps.optimization 的默认值正是 1。
// 代价：engineConfig 不生效，拿不到自定义线宽与间距规则；收益：把决定权交回内核布线器。
const COMPLETION_PROFILES = [
  { name: 'completion',        engineDefault: true, opt: 1 },
  { name: 'completion+escape', engineDefault: true, opt: 1, withEscape: true },
];
const buildClasses = (pf) => {
  const cls = [];
  // widths 形态：档数组优先于 width（api-types：`widths` 内部降序，优先于 `width`）。
  // neck 给最低档，等于把"引擎自降到更低"也钉死——否则它会给出 5mil 那种细线。
  const addW = (name, nets, widths, priority) => {
    if (!nets.length || !widths || !widths.length) return;
    const arr = widths.slice().sort((a, b) => b - a);
    const c = { name, nets, widths: arr, width: arr[0], neck: arr[arr.length - 1] };
    if (priority) c.priority = priority;
    cls.push(c);
  };
  const addN = (name, nets, width, neck, priority) => {
    if (!nets.length) return;
    const c = { name, nets, width, neck };
    if (priority) c.priority = priority;
    cls.push(c);
  };
  if (pf.widths) {
    addW('POWER', railNets, pf.widths.power, 10);
    addW('SIGNAL', sigNets, pf.widths.signal);
    addW('GROUND', gndNets, pf.widths.ground);
  } else {
    addN('POWER', railNets, pf.power, pf.powerNeck, 10);
    addN('SIGNAL', sigNets, pf.signal, pf.signalNeck);
    addN('GROUND', gndNets, 10, 8);
  }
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
const ESCAPE_RAY_MIL = 200;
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
      for (let t = 0; t <= ESCAPE_RAY_MIL; t += 5) {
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
    // errData 里带的是**图元 id**，这是唯一能"按错找对象"的东西。
    // 之前只留了 suffix（人读串），等于把线索扔了——封装内部的过孔在流水线运行时
    // getAll() 读不到（2026-12-09 00:13 实测 found=0），但 DRC 报错里一直有它的 id。
    const ed = (node.explanation && node.explanation.errData) || {};
    acc.push({
      type: node.errorType || null,
      obj: node.errorObjType || null,           // 如 Slot Region to Track
      rule: node.ruleName || null,
      layer: node.layer || null,
      obj1: node.obj1 ? (node.obj1.suffix || node.obj1.typeName || null) : null,
      obj2: node.obj2 ? (node.obj2.suffix || node.obj2.typeName || null) : null,
      type1: ed.obj1Type || null,               // 如 SMD Pad / Via / Board Outline
      type2: ed.obj2Type || null,
      id1: ed.obj1 || null,                     // 图元 id，可直接喂给 *.get()
      id2: ed.obj2 || null,
      minDistance: p.minDistance || null,       // 实测间距
      shouldBe: p.shouldBe || null,             // 规则要求
      // 同一个封装内部的间距检查。盘中孔到「自己所在的那个焊盘」恒为 0mil，
      // DRC 会把它当间距错报出来，而这是设计如此（实测量产板同样如此）。
      // 只有 true 时才可能进「固有项」判定，见 classifyDrcInherent。
      inSame: ed.isInSameComponent === true,
      // ⚠ 单位不是 mil：实测 via 在 (1906.69, -883.10) mil，这里给 (193.07, -87.11)，
      // 比值 9.875 ≈ ×10 反推（easyeda-agent 记作 A5）。存着但**没人用**，
      // 谁要拿它定位必须先 ×10，别当 mil 直接用。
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
// ---- DRC 三态：clean / dirty / blocked ----
// 「blocked」= 检查器没跑起来，**不是板子有问题**。必须单独建模，否则会出两种假：
//   ① 把它当 0 条错 → 「没检查」伪装成「检查通过」。v7 就吃到这个味道：pcb_drc 是
//      null、blockers 却有 24 条，落盘的 drcErrors 是 0，看上去像「零错还不过」；
//   ② 排序兜底失效 —— 下面 nums 用 999 兜底只在 typeof !== 'number' 时生效，
//      一旦记成 0，反而成了全场最优，把一枚根本没验过的档位推到榜首。
// 已知成因（官方约束，easyeda-agent 记作 A4）：窗口在后台/被遮挡时 pcb_Drc.check 的
//   重画布计算永不完成 → 超时；且**循环重试会在 webview 堆积任务、越试越糟**。
//   所以这里不重试，只如实标记，由上层决定是否整轮放弃并给出可行动的处置。
const drcBlocked = (reason) => ({ __blocked: String(reason || 'unknown').slice(0, 240) });
// null 也归 blocked：读不到东西就是没验过，不能算 dirty ——
// dirty 的含义是「验过了、有错」，那才该去改板。
const isBlocked = (d) => d === null
  || !!(d && typeof d === 'object' && !Array.isArray(d) && d.__blocked);
// 判定一律看 blockers（真阻断），不看 count（含同网相触/盘中孔自身间距）。
// blockers 缺失时退回 count：宁可严，不可假通过。
const gBlockers = (g) => (g && typeof g.blockers === 'number' ? g.blockers : (g ? (g.count || 0) : 0));
const isClean = (d) => Array.isArray(d) && d.every(g => !gBlockers(g));
const drcState = (d) => (isBlocked(d) ? 'blocked' : (isClean(d) ? 'clean' : 'dirty'));
// 三态各自的「错数」：blocked 必须是 null 而不是 0。null 一路传到 nums 会落到 999，
// 这才是它该待的位置——没验过的档位不该参与最优评选。
const drcErrCount = (d) => (Array.isArray(d) ? d.reduce((a, g) => a + gBlockers(g), 0) : null);
// 固有项单独计数（不参与判定，但必须出现在结论里，否则就是「悄悄豁免」）
const drcInherentCount = (d) => (Array.isArray(d)
  ? d.reduce((a, g) => a + (typeof g.inherent === 'number' ? g.inherent : 0), 0) : null);
const drcBlockedReason = (d) => (isBlocked(d) ? d.__blocked : null);
// 档位择优的兜底分：没验过的（null/undefined）一律 999，不参与评选。
// 抽成函数而不是内联三元式，是为了让单测能直接点验它 —— 这行错了，
// 会导致「一枚根本没验过的档位」被当成最好成绩交差。
const errRank = (a) => (typeof a.drcErrors === 'number' ? a.drcErrors : 999);
// ---- 4.6b) 把「同网相触」与「盘中孔自身间距」从阻断项里分出来 ----
// 来由（2026-12-12 三个探针一步步顶出来的，顺序别乱）：
//   1725 → U1 EPAD 上那 4 个孔的 getAll 读得到、net=GND、dia24/hole12，
//          所以此前「封装内图元读不到」的解释**不成立**；
//   1730 → 它们与 U1(SOIC-8 …-EP2.0) 同心、落在 EPAD 内、全板仅此 4 个 24/12
//          ⇒ 是散热焊盘上的 2×2 盘中孔，本来就必须有；
//   1750 → 保留它们时 DRC 报 `SMD Pad to Via 0mil`，报文里 `isInSameComponent:true`
//          —— 盘中孔到它自己所在焊盘的距离恒为 0，这是**设计如此**；
//          而把所有孔删光后 DRC 立刻 50 条 Connection Error，这才是「删孔毁工程」的机制。
//
// 结论：这两类 0mil 不是缺陷，但也**不能直接丢了**。判据必须机械可复核：
//   ① 两侧网络都读得到，且**相等** —— 同网铜相触是「连上了」，不是间距违规；
//   ② 相触的一方必须带钻孔特征（Via / Hole）—— 只放过孔类接触，
//      Track↔Track 同网重叠仍然算阻断（引擎不该这么画）。
// 读不到网络（任一侧为 null）一律**不算固有项**，宁可多跑一档也不假通过。
// 每个固有项都带 reason 落盘，验收时能看到「到底豁免了几条、为什么」。
const NETLESS_TYPES = /via|hole/i;
// 纯判据（不给侧信道留口子，单测直接点验）：
//   ① 相触的一方必须带钻孔特征（Via / Hole）—— Track↔Track 同网重叠仍算阻断；
//   ② 两侧网络都要读得到且相等 —— 任一为 null 一律不算固有项。
const inherentKindOf = (e, n1, n2) => {
  const hasDrill = NETLESS_TYPES.test(String(e.type1 || ''))
    || NETLESS_TYPES.test(String(e.type2 || ''));
  if (!hasDrill || !e.id1 || !e.id2) return null;
  if (!n1 || !n2 || String(n1) !== String(n2)) return null;
  return e.inSame ? 'via-in-pad 自身间距（同封装）' : '同网铜相触（连接）';
};
const netCache = {};
const netOfPrimitive = async (id, typeHint) => {
  if (!id) return null;
  if (Object.prototype.hasOwnProperty.call(netCache, id)) return netCache[id];
  const t = String(typeHint || '');
  const tryOne = async (fn) => {
    try { const o = await fn(); return o ? String((o.getState_Net && o.getState_Net()) || '').trim() : ''; }
    catch (e) { return ''; }
  };
  let net = '';
  if (/via|hole/i.test(t)) net = await tryOne(() => eda.pcb_PrimitiveVia.get(id));
  else if (/pad/i.test(t)) net = await tryOne(() => eda.pcb_PrimitivePad.get(id));
  else if (/track|line/i.test(t)) net = await tryOne(() => eda.pcb_PrimitiveLine.get(id));
  // 类型名与图元对不上时补试一次（DRC 的 typeName 与类名并不总是一致）
  if (!net) { net = await tryOne(() => eda.pcb_PrimitiveVia.get(id)); }
  if (!net) { net = await tryOne(() => eda.pcb_PrimitivePad.get(id)); }
  if (!net) { net = await tryOne(() => eda.pcb_PrimitiveLine.get(id)); }
  netCache[id] = net || null;
  return netCache[id];
};
const classifyDrcInherent = async (errs) => {
  const out2 = { checked: 0, inherent: 0, why: {} };
  for (const e of errs) {
    e.inherent = null;
    const hasDrill = NETLESS_TYPES.test(String(e.type1 || '')) || NETLESS_TYPES.test(String(e.type2 || ''));
    if (!hasDrill || !e.id1 || !e.id2) continue;
    out2.checked++;
    const [n1, n2] = [await netOfPrimitive(e.id1, e.type1), await netOfPrimitive(e.id2, e.type2)];
    const kind = inherentKindOf(e, n1, n2);
    if (!kind) continue;
    e.inherent = kind;
    e.dugNet = n1;
    out2.inherent++;
    out2.why[kind] = (out2.why[kind] || 0) + 1;
  }
  return out2;
};
const drcOnceRaw = async () => {
  try {
    const r = peelVal(await eda.pcb_Drc.check(false, false, true));
    if (!Array.isArray(r)) {
      return drcBlocked('检查返回非数组（' + (r === null ? 'null' : typeof r) + '）');
    }
    const groups = [];
    for (const g of r) {
      const errs = flattenDrc(g, [], 0);
      // 有 list 却解析不出叶子 = 结构变了；按 1 个错计，宁可多跑一档也不能假通过
      const count = errs.length || ((g.list && g.list.length) ? 1 : 0);
      const cls = await classifyDrcInherent(errs);
      // errors 只留前 12 条，所以「固有项」可能没全被看到。阻断数按 count 减，
      // 不能直接数 errors 里非固有项——否则截断会把真错算漏。
      const inherentSeen = errs.filter(e => e.inherent).length;
      groups.push({
        name: g.name, count,
        blockers: Math.max(0, count - inherentSeen),
        inherent: inherentSeen,
        inherentWhy: cls.why,
        errors: errs.slice(0, 12),
      });
    }
    return groups;
  } catch (e) { return drcBlocked('检查抛错：' + errStr(e)); }
};
// 自测强制失败（默认关）：每次 DRC 结果追加一条明确标记为 SELF-TEST 的冲突组。
// 除自测外不改变任何判定；真实结果数组原样返回。
const DEV_FAKE_DRC_GROUP = {
  name: 'Clearance Error', count: 1, blockers: 1, inherent: 0, inherentWhy: {},
  errors: [{
    type: 'Clearance Error', type1: 'SMD Pad', type2: 'Track',
    obj: '[SELF-TEST] 强制注入的 DRC 冲突（仅自测失败产物链路，非真实板错）',
    obj1: 'SELF_TEST_PAD', obj2: 'SELF_TEST_TRACK',
    minDistance: 3, shouldBe: 6, layer: 1, pos: null, inSame: false,
  }],
};
const drcOnce = async () => {
  const r = await drcOnceRaw();
  if (DEV_FORCE_DRC_FAIL && Array.isArray(r)) return r.concat([DEV_FAKE_DRC_GROUP]);
  return r;
};

// ---- 4.7) 按 DRC 的图元 id 修「无网络过孔压在焊盘上」----
// 2026-12-09 00:13 实测教训：赋网络写在 routeOnce 里（布线后 getAll 找无网络过孔）时，
//   7 个档位全部 `found=0` —— 封装内部的过孔在流水线运行时 getAll() 根本读不到，
//   而 DRC 报错里明明一直有它的 id。**线索一直在，只是我们没接住。**
// 所以改成"顺着 DRC 的报错去找对象"：errData.obj1/obj2 直接给 id 和类型，
//   不依赖 getAll、不依赖图元是否已登记进会话缓存。
// 只处理这一类：一方是 Via、另一方是 Pad，且 0mil（压住）。
// 修法是给过孔赋**那个焊盘的网络**——同网络 0mil 是合法连接，
//   孔就从"压在焊盘上的异物"变成"焊盘上的正常过孔"。
// 不猜：读不到焊盘网络、或按 id 拿不到对象，一律跳过并记录原因。
const pickViaPadPair = (e) => {
  const isVia = (t) => /via/i.test(String(t || ''));
  const isPad = (t) => /pad/i.test(String(t || ''));
  if (isVia(e.type1) && isPad(e.type2)) return { viaId: e.id1, padId: e.id2 };
  if (isPad(e.type1) && isVia(e.type2)) return { viaId: e.id2, padId: e.id1 };
  return null;
};
const fixViaPadNetErrors = async (d) => {
  const r = { candidates: 0, assigned: 0, skipped: 0, items: [] };
  if (!Array.isArray(d)) return r;
  const seen = {};
  for (const g of d) {
    for (const e of (g.errors || [])) {
      const pair = pickViaPadPair(e);
      if (!pair || !pair.viaId || !pair.padId) continue;
      if (seen[pair.viaId]) continue;    // 同一个孔可能同时报 Pad to Via / Hole to Via
      seen[pair.viaId] = 1;
      r.candidates++;
      const rec = { err: e.obj, min: e.minDistance, viaId: pair.viaId, padId: pair.padId };
      try {
        const pad = await eda.pcb_PrimitivePad.get(pair.padId);
        let net = null;
        try { net = pad ? pad.getState_Net() : null; } catch (x) {}
        rec.padNet = net;
        if (!net || String(net).trim() === '') {
          r.skipped++; rec.why = '焊盘没有网络'; r.items.push(rec); continue;
        }
        const via = await eda.pcb_PrimitiveVia.get(pair.viaId);
        if (!via) { r.skipped++; rec.why = '按 id 拿不到过孔对象'; r.items.push(rec); continue; }
        const a = (typeof via.toAsync === 'function') ? via.toAsync() : via;
        if (typeof a.setState_Net !== 'function') {
          r.skipped++; rec.why = '对象无 setState_Net'; r.items.push(rec); continue;
        }
        a.setState_Net(String(net));      // 官方示例：toAsync().setState_Net().done()
        if (typeof a.done === 'function') await a.done();
        r.assigned++;
        r.items.push(rec);
      } catch (err) { r.skipped++; rec.why = errStr(err); r.items.push(rec); }
    }
  }
  return r;
};

// ---- 4.7b) 修叠孔（Hole to Hole 0mil）----
// 2026-12-10 同布局三档对照（tools/pcb_probe/2026-12-10_2110_同布局三档PK.py）：
//   std-grid 与 relaxed 都只剩 **1 条** 错，而且是同一对 GND 过孔：
//   `Hole to Hole 0mil / 需 >= 11.8mil`；completion 档 0 错。
//   ⇒ 极速引擎（opt=2）会在同一坐标打两个过孔，内核布线器不会。
//   这条错与线宽毫无关系，却足以让标准档整档落选，最后退到 completion 交付 8.82/9.54mil。
//   换句话说：**不是标准线宽布不干净，而是叠孔这条硬伤把标准档一起枪毙了。**
// 修法：同网络、同坐标（0mil）的两孔删掉一个。电气上完全等价——另一个孔仍连着，
//   多出来的那个只是重复钻孔，删掉让钻孔文件更干净。
// 判据不猜：两孔必须同网络；网络不同 = 跨网叠孔（另有成因），一律跳过并记原因。
// ⚠ 2026-12-10 实测**否决了"自动删孔"**，保留判据只做诊断：
//   两孔里带后缀的 19 位 id（`00941d77d928f9bbe39`）是 U1 EPAD 上的 via-in-pad，
//   删掉之后 DRC 从 1 条炸成 7 条（Track to Via / Hole to Track / Via to Via /
//   SMD Pad to Via 全 0mil），而且封装上的孔无法原地恢复——那块工程直接报废。
//   另一个孔才是引擎自己打的，但 DRC 报错里两孔的先后顺序不稳定，靠 id 形态猜不可靠。
//   ⇒ 删孔这条路的收益（省 1 条 DRC）远小于风险（毁封装）。改成只诊断，
//     防叠孔交给 ENGINE_RULES.holeToHole 从源头拦（见 4.5 节规则）。
const STACKED_VIA_AUTO_FIX = false;
//
// ⚠ 间距字段是**带单位的字符串**（实测 `"0mil"`，不是数字 0）。
//   第一版写 `Number(e.minDistance) === 0`，Number("0mil") = NaN → 判据永不命中，
//   真机表现为 `candidates=0, removed=0, skipped=0`（一个候选都没有，也不报错）——
//   又是一次"不抛异常的静默失效"。必须 parseFloat，且 NaN 要显式拒绝。
const STACKED_VIA_TOL = 0.5;   // mil：0mil 是理想值，引擎偶发烧成 0.1 这种小数
// 只剩叠孔时的处置：重布这一档，最多几次。
// 2 次是按实测命中率定的：ds1_v3 同一布局 3 次里 0 次、ds1_v4 第 1 次就中 1 条，
// 也就是单次命中率不低；抽 2 次仍不中就说明这次布局天生容易叠，交给下一轮/下一档。
const STACK_REPOUR_MAX = 2;
// 判据：这轮 DRC 的**全部**错误都是 Hole to Hole（按 group 名 + count 判，
// 不看 errors 数组长度——errors 只留前 12 条，用它判会漏掉第 13 条之后的别类错）。
// 为什么必须只判这一类：别的错（间距不足、焊盘重叠、未连接）重布也修不掉，
// 盲目重布只是把一个确定的失败变成两个确定的失败，白烧 4 秒/次。
const onlyStackedVias = (d) => {
  if (!Array.isArray(d)) return false;
  let total = 0;
  for (const g of d) {
    if (!g || !g.count) continue;
    total += g.count;
    if (!/hole\s*to\s*hole/i.test(String(g.name || ''))) return false;
  }
  return total > 0;
};
// 叠孔判据单独成函数：它是"要不要报出来"的判据，必须能被单测直接点验
// （tests/check_stacked_via.mjs），不能埋在循环里。
// 命中条件三件都要成立：规则是 Hole to Hole、实测间距 ≈0、两个不同的图元 id。
const numOf = (v) => {
  const n = parseFloat(String(v == null ? '' : v));
  return Number.isFinite(n) ? n : null;
};
const pickStackedViaPair = (e) => {
  if (!e || !/hole\s*to\s*hole/i.test(String(e.obj || ''))) return null;
  const dist = numOf(e.minDistance);
  if (dist === null || Math.abs(dist) > STACKED_VIA_TOL) return null;
  const a = e.id1 ? String(e.id1) : null;
  const b = e.id2 ? String(e.id2) : null;
  if (!a || !b || a === b) return null;
  return { a, b };
};

const fixStackedVias = async (d) => {
  const r = { candidates: 0, removed: 0, skipped: 0, items: [] };
  if (!Array.isArray(d)) return r;
  const seen = {};
  for (const g of d) {
    for (const e of (g.errors || [])) {
      const pair = pickStackedViaPair(e);
      if (!pair) continue;
      const ids = [pair.a, pair.b];
      const key = ids.slice().sort().join('|');
      if (seen[key]) continue;      // 同一对孔可能被多条规则重复报
      seen[key] = 1;
      r.candidates++;
      const rec = { err: e.obj, min: e.minDistance, ids };
      try {
        const objs = [];
        for (const id of ids) {
          const v = await eda.pcb_PrimitiveVia.get(id);
          if (!v) { objs.push({ id, got: false }); continue; }
          objs.push({ id, got: true,
            net: (function () { try { return v.getState_Net(); } catch (x) { return null; } })(),
            x: (function () { try { return v.getState_X(); } catch (x) { return null; } })(),
            y: (function () { try { return v.getState_Y(); } catch (x) { return null; } })(),
            hole: (function () { try { return v.getState_HoleDiameter(); } catch (x) { return null; } })(),
            dia: (function () { try { return v.getState_Diameter(); } catch (x) { return null; } })() });
        }
        rec.vias = objs;
        const real = objs.filter(o => o.got);
        if (real.length < 2) {
          r.skipped++; rec.why = '有孔按 id 取不到（多为封装内孔），不动';
          r.items.push(rec); continue;
        }
        const na = String(real[0].net || ''), nb = String(real[1].net || '');
        if (na !== nb) {
          r.skipped++; rec.why = `两孔网络不同（${na || '空'}/${nb || '空'}），删任一都会断开`;
          r.items.push(rec); continue;
        }
        // 删哪一个：优先删**标准 16 位 hex id**（引擎自己打的孔），保留带后缀的。
        // 实测（2026-12-10）`00941d77d928f9bbe39` 这种 19 位 id 是封装内的 via-in-pad，
        // 删掉它之后 DRC 从 1 条错炸成 7 条（Track to Via / SMD Pad to Via / Hole to Via 全 0mil）。
        // 两个都是标准 id（或都不是）时删后一个。
        const isStdId = (id) => /^[0-9a-f]{16}$/i.test(String(id));
        const mixed = isStdId(real[0].id) !== isStdId(real[1].id);
        const victim = mixed ? (isStdId(real[0].id) ? real[0].id : real[1].id) : real[1].id;
        rec.pick = mixed ? 'std-hex-id' : 'second';
        rec.wouldRemove = victim;
        if (!STACKED_VIA_AUTO_FIX) {
          // 只诊断：把"本可以删哪个"记下来，供人工判断；不动板。
          r.skipped++;
          rec.why = '自动删孔已停用（删错会毁封装，见 4.7b 的实测），仅报告';
          r.items.push(rec); continue;
        }
        const nBefore = (peelVal(await eda.pcb_PrimitiveVia.getAll()) || []).length;
        const ok = await eda.pcb_PrimitiveVia.delete([victim]);
        await sleep(300);
        const nAfter = (peelVal(await eda.pcb_PrimitiveVia.getAll()) || []).length;
        rec.viaCount = { before: nBefore, after: nAfter };
        // 数量必须真的减 1，否则 delete 静默没生效——删了个寂寞比删错更隐蔽
        if (ok === false || nAfter !== nBefore - 1) {
          r.skipped++; rec.why = `delete 未生效（${nBefore} → ${nAfter}）`;
          r.items.push(rec); continue;
        }
        r.removed++; rec.removed = victim; rec.net = na;
        r.items.push(rec);
      } catch (err) { r.skipped++; rec.why = errStr(err); r.items.push(rec); }
    }
  }
  return r;
};

// ---- 4.8) 逃逸段预布：把「引擎出门第一步」替它定下来 ----
// 依据（2026-12-08 同板双组对照，tools/pcb_probe/2026-12-08_2035_预布逃逸走廊实验.py）：
//   裸交引擎：4 个错（SMD Pad to Track 2.9mil ×2 + Slot Region to Track 6.8/0.9mil ×2）；
//   先给 J1 六个有网络焊盘各拉一条 60mil 逃逸段、再以 keep 模式路由：**DRC 归零**，
//   且引擎耗时 15.2s → 7.0s。
// 原因是量出来的几何：J1 的 4 个电源焊盘是 51.2×23.6 的长条，彼此只剩 7.9mil 间隙，
//   CC 焊盘（11.8×51.2）又横插其间。这条走廊窄到放不下任何一条线，引擎只能贴着焊盘硬挤，
//   于是压出 2.9mil / 0.9mil。把出线方向先定死，引擎从远端接续，就不必再进走廊。
const STUB_LEN_MIL = 60;
const STUB_PAD_CLEAR = 8;      // 逃逸段到异网焊盘的距离（与引擎 padClearance 对齐）
const STUB_SLOT_CLEAR = 12;    // 逃逸段到定位槽的距离（DRC 要求 11.8）
const STUB_MIN_LEN = 20;       // 短于此不值得预布，交给引擎

let lastEscapeReport = null;
// 只给「被挤住」的焊盘预布：判据 = 与异网焊盘的边缘间隙 < PINCH_GAP_MIL。
// 依据（2026-12-08 两轮实测，同一块 555 板）：
//   ① 只预布 J1 那 6 个 0.5mm 间距焊盘 → DRC 归零、引擎 15.2s→7.0s；
//   ② 把 44 个焊盘全预布 → 34 个 Clearance，比不布更差。
// 差别不在「布不布」，而在「给谁布」：0603/U1 那类焊盘间隙 26mil 以上，引擎本来就出得去，
// 硬塞一条 60mil 短线只是平白多出 44 个障碍。
const PINCH_GAP_MIL = 12;      // 0.5mm 间距焊盘边间隙 7.9mil；0603 约 30mil
const STUB_MAX_COUNT = 40;     // 兜底上限，避免病态板面把走线空间塞满

// 焊盘外形 → 几何。两种返回：
//   { kind:'rect', w, h }  —— 只有宽高，方向待定（由同元件焊盘重叠面积反推）
//   { kind:'poly', box }   —— 多边形点列本身就在板坐标里，直接给绝对 bbox
const padGeom = (shape) => {
  if (!Array.isArray(shape) || !shape.length) return null;
  const kind = String(shape[0] || '').toUpperCase();
  if (kind === 'RECT' || kind === 'OVAL' || kind === 'ELLIPSE' || kind === 'OBLONG') {
    const w = Number(shape[1]), h = Number(shape[2]);
    return (w > 0 && h > 0) ? { kind: 'rect', w, h } : null;
  }
  const nums = [];
  (function walk(v) {
    if (typeof v === 'number') { nums.push(v); return; }
    if (Array.isArray(v)) for (const x of v) walk(x);
  })(shape[1]);
  if (nums.length < 4) return null;
  const xs = [], ys = [];
  for (let i = 0; i + 1 < nums.length; i += 2) { xs.push(nums[i]); ys.push(nums[i + 1]); }
  return { kind: 'poly',
    box: [Math.min.apply(null, xs), Math.min.apply(null, ys),
          Math.max.apply(null, xs), Math.max.apply(null, ys)] };
};
// 点到轴对齐矩形外部的距离（点在矩形内为 0）
const boxGap = (box, x, y) => {
  const dx = Math.max(box[0] - x, 0, x - box[2]);
  const dy = Math.max(box[1] - y, 0, y - box[3]);
  return Math.hypot(dx, dy);
};
const boxGapBox = (a, b) => Math.hypot(
  Math.max(b[0] - a[2], 0, a[0] - b[2]), Math.max(b[1] - a[3], 0, a[1] - b[3]));
const overlapArea = (a, b) => Math.max(0, Math.min(a[2], b[2]) - Math.max(a[0], b[0]))
                          * Math.max(0, Math.min(a[3], b[3]) - Math.max(a[1], b[1]));
const segPtDist = (ax, ay, bx, by, px, py) => {
  const vx = bx - ax, vy = by - ay;
  const L2 = vx * vx + vy * vy;
  let t = L2 > 0 ? ((px - ax) * vx + (py - ay) * vy) / L2 : 0;
  t = Math.max(0, Math.min(1, t));
  return Math.hypot(px - (ax + t * vx), py - (ay + t * vy));
};

// 缝合过孔落点（纯几何，供 ensureGndAnchor 用；单测 tests/check_gnd_anchor.mjs 直接截这段点验）。
// clearAt = 孔铜边到最近障碍的净空（mil）：板边、焊盘/槽 bbox、走线段、其他过孔，谁近取谁。
// obs = { pads: [[x0,y0,x1,y1], ...], slots: [...], segs: [{x1,y1,x2,y2,w}], vias: [{x,y,d}] }
// 任何一条障碍的坐标不是有限数（刚布完线时部分图元还没结算）就跳过它 ——
// 不能让一个 NaN 把整轮评分污染成 NaN（表现就是「明明有空间却报 no-room」，2026-12-18 v12/v13 实测踩过）。
const gndAnchorClearAt = (x, y, rect, obs, viaR) => {
  let d = Math.min(x - rect[0], rect[2] - x, y - rect[1], rect[3] - y) - viaR;
  const fin = (arr) => arr.every(Number.isFinite);
  for (const b of (obs.pads || [])) {
    if (Array.isArray(b) && b.length === 4 && fin(b)) d = Math.min(d, boxGap(b, x, y) - viaR);
  }
  for (const b of (obs.slots || [])) {
    if (Array.isArray(b) && b.length === 4 && fin(b)) d = Math.min(d, boxGap(b, x, y) - viaR);
  }
  for (const s of (obs.segs || [])) {
    if (!fin([s.x1, s.y1, s.x2, s.y2, s.w || 0])) continue;
    d = Math.min(d, segPtDist(s.x1, s.y1, s.x2, s.y2, x, y) - (s.w || 0) / 2 - viaR);
  }
  for (const v of (obs.vias || [])) {
    if (!fin([v.x, v.y, v.d || 0])) continue;
    d = Math.min(d, Math.hypot(x - v.x, y - v.y) - (v.d || 0) / 2 - viaR);
  }
  return d;
};
// 在板框内按 step 网格扫描，返回净空最大的点；最大净空 < minClear 时 spot=null（宁可不打孔）
const pickGndAnchorSpot = (rect, obs, viaR, edgeMargin, minClear, step) => {
  let best = null, scanned = 0;
  for (let x = rect[0] + edgeMargin; x <= rect[2] - edgeMargin; x += step) {
    for (let y = rect[1] + edgeMargin; y <= rect[3] - edgeMargin; y += step) {
      scanned++;
      const c = gndAnchorClearAt(x, y, rect, obs, viaR);
      if (!Number.isFinite(c)) continue;
      if (!best || c > best.clear) best = { x: +x.toFixed(2), y: +y.toFixed(2), clear: +c.toFixed(2) };
    }
  }
  return { spot: (best && best.clear >= minClear) ? best : null, best, scanned };
};

// 给每个有网络的焊盘预布一条直出段，但**只给被挤住的那些**。
// 方向按优先级试四个（主轴朝板心 → 次轴朝板心 → 两个反向），每个采样点都要过三道校验：
// 到异网焊盘 ≥8mil、到定位槽 ≥12mil、到已布异网逃逸段 ≥7mil；不出板框。
// 走不到 20mil 就跳过——预布的意义是「给引擎一个干净的起点」，不是「多画几根线」。
const preRouteEscapes = async (pf) => {
  const rep = { pads: 0, pinched: 0, made: 0, skipped: 0, items: [], swapComps: [] };
  if (!rect) { rep.skipped = -1; return rep; }
  // 按元件遍历：既拿到位号，也拿到「同元件焊盘」用于方向推断
  const comps = [];
  try {
    const list = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
    for (const c of list) {
      let ref = null, pid = null;
      try { ref = c.getState_Designator(); } catch (e) {}
      try { pid = c.getState_PrimitiveId(); } catch (e) {}
      if (!ref || pid == null) continue;
      let pins = [];
      try { pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || []; } catch (e) { continue; }
      const pads = [];
      for (const q of pins) {
        let net = null, x = null, y = null, shape = null;
        try { net = q.getState_Net(); } catch (e) {}
        try { x = Number(q.getState_X()); } catch (e) {}
        try { y = Number(q.getState_Y()); } catch (e) {}
        try { shape = q.getState_Pad(); } catch (e) {}
        if (!isFinite(x) || !isFinite(y)) continue;
        const g = padGeom(shape);
        if (!g) continue;
        pads.push({ net: net || null, x, y, g });
      }
      if (pads.length) comps.push({ ref, pads });
    }
  } catch (e) { rep.err = errStr(e); return rep; }

  // RECT 焊盘的 [w,h] 可能是「未旋转的宽高」。实测 Type-C 的 CC 焊盘报 [11.8, 51.2]，
  // 但几何上是 x 向 51.2 / y 向 11.8（0.5mm 间距 + 相邻焊盘不重叠可反推）。
  // 判据：两种解释里，同元件焊盘盒互相重叠面积更小的那个才对——错的那种必然让相邻焊盘重叠。
  const mkBox = (p, swap) => p.g.kind === 'poly' ? p.g.box
    : (swap
      ? [p.x - p.g.h / 2, p.y - p.g.w / 2, p.x + p.g.h / 2, p.y + p.g.w / 2]
      : [p.x - p.g.w / 2, p.y - p.g.h / 2, p.x + p.g.w / 2, p.y + p.g.h / 2]);
  const all = [];
  for (const c of comps) {
    let ovA = 0, ovB = 0;
    for (let i = 0; i < c.pads.length; i++) {
      for (let j = i + 1; j < c.pads.length; j++) {
        ovA += overlapArea(mkBox(c.pads[i], false), mkBox(c.pads[j], false));
        ovB += overlapArea(mkBox(c.pads[i], true), mkBox(c.pads[j], true));
      }
    }
    const swap = ovB < ovA;
    if (swap) rep.swapComps.push(c.ref);
    for (const p of c.pads) all.push({ ref: c.ref, net: p.net, x: p.x, y: p.y, box: mkBox(p, swap) });
  }
  rep.pads = all.length;

  // 被挤住 = 与最近的异网焊盘边缘间隙 < PINCH_GAP_MIL
  const targets = [];
  for (const p of all) {
    if (!p.net) continue;          // 无网络焊盘不参与布线，预布没有意义
    let gap = Infinity;
    for (const q of all) {
      if (q === p || !q.net || q.net === p.net) continue;
      const g = boxGapBox(p.box, q.box);
      if (g < gap) gap = g;
    }
    if (gap < PINCH_GAP_MIL) targets.push(p);
  }
  rep.pinched = targets.length;

  const cx = (rect[0] + rect[2]) / 2, cy = (rect[1] + rect[3]) / 2;
  const made = [];
  for (const p of targets) {
    if (made.length >= STUB_MAX_COUNT) break;
    // 线宽要先定：校验间距必须把「线宽的一半」算进去。
    // 2026-12-08 实测教训：上一版按固定 8mil 校验，但 VBUS 预布段是 20mil 宽，
    // 实际边到边只有 8−10=−2mil，DRC 报 SMD Pad to Track 3.3mil（要求 ≥6）——
    // 那 2 条残余错误就是这么来的，不是引擎的问题。
    const w = pf.engineDefault
      ? (RAIL_RE.test(p.net) ? 20 : 10)
      : (GROUND_RE.test(p.net) ? 10 : (RAIL_RE.test(p.net) ? pf.power : pf.signal));
    const half = w / 2;
    const toCx = cx >= p.x ? 1 : -1, toCy = cy >= p.y ? 1 : -1;
    const cands = Math.abs(cx - p.x) >= Math.abs(cy - p.y)
      ? [[toCx, 0], [0, toCy], [0, -toCy], [-toCx, 0]]
      : [[0, toCy], [toCx, 0], [-toCx, 0], [0, -toCy]];
    // 四个方向全量评估后取「能走最长」的那个，而不是第一个走通的。
    // 0.5mm 间距焊盘往窄间距方向也能走出 8~20mil，先到先得就会选它，
    // 于是预布段贴着邻脚出线，反而制造新的 SMD Pad to Track。宁可短、宁可换方向。
    let placed = null;
    for (const cd of cands) {
      const ux = cd[0], uy = cd[1];
      if (!ux && !uy) continue;
      let len = 0;
      for (let t = 8; t <= STUB_LEN_MIL; t += 2) {
        const ex = p.x + ux * t, ey = p.y + uy * t;
        if (ex < rect[0] + 12 || ex > rect[2] - 12 || ey < rect[1] + 12 || ey > rect[3] - 12) break;
        let bad = false;
        for (const q of all) {
          if (q === p || (q.net && q.net === p.net)) continue;
          if (boxGap(q.box, ex, ey) < STUB_PAD_CLEAR + half) { bad = true; break; }
        }
        if (!bad) {
          for (const s of slotGeom.slots) {
            if (boxGap(s.box, ex, ey) < STUB_SLOT_CLEAR + half) { bad = true; break; }
          }
        }
        if (!bad) {
          for (const m of made) {
            if (m.net === p.net) continue;
            if (segPtDist(m.x0, m.y0, m.x1, m.y1, ex, ey) < 7 + half) { bad = true; break; }
          }
        }
        if (bad) break;
        len = t;
      }
      if (len >= STUB_MIN_LEN && (!placed || len > placed.len)) placed = { ux, uy, len };
    }
    if (!placed) { rep.skipped++; continue; }
    const x1 = p.x + placed.ux * placed.len, y1 = p.y + placed.uy * placed.len;
    try {
      const ln = peelVal(await eda.pcb_PrimitiveLine.create(p.net, 1, p.x, p.y, x1, y1, w, false));
      if (ln) {
        rep.made++;
        made.push({ net: p.net, x0: p.x, y0: p.y, x1, y1 });
        rep.items.push({ ref: p.ref, net: p.net, from: [+p.x.toFixed(1), +p.y.toFixed(1)],
          to: [+x1.toFixed(1), +y1.toFixed(1)], w, len: placed.len });
      } else { rep.skipped++; }
    } catch (e) { rep.skipped++; rep.lastErr = errStr(e); }
  }
  lastEscapeReport = rep;
  return rep;
};

// 清空铜（走线 + 过孔），保留焊盘与丝印：预布段与引擎重布都以「干净板」为起点
// ---- 4.5) 清铜：只清「引擎自己画的」，封装自带的孔必须留下 ----
// 2026-12-12 实测（tools/pcb_probe/2026-12-12_1750_*）：
//   原实现把这个板上**全部**过孔一起删，其中 4 个是 U1 EPAD 上的盘中孔（24/12）。
//   删完 DRC 立刻从「撞孔」变成 **50 条 Connection Error** —— 这就是 2026-12-10 那次
//   「删一个孔，DRC 1→7 条，工程报废」的同型事故，只不过这次是批量、每跑一档删一次。
//   更糟的是它**不报错**：getAll 读回 0 个，看起来"清干净了"，而交付板从此没有散热孔。
// 判据不猜孔径：引擎孔固定是 ENGINE_RULES.via 的 d/h，凡与之不符的一律视为封装自带。
// 另外在会话开始时留一份快照兜底：即便某个封装恰好声明了同尺寸孔也不会被误删。
let PRESERVED_VIA_IDS = null;    // 会话开始时的既有孔（都是封装自带的）
const ENGINE_VIA_TOL = 0.35;     // mil：引擎报回 23.6、规则写 23.62，差 0.02 是浮点尾巴
const isEngineVia = (v) => {
  const d = Number(v && v.dia), h = Number(v && v.hole);
  if (!Number.isFinite(d)) return false;
  const dOk = Math.abs(d - ENGINE_RULES.via.d) <= ENGINE_VIA_TOL;
  const hOk = !Number.isFinite(h) || Math.abs(h - ENGINE_RULES.via.h) <= ENGINE_VIA_TOL;
  return dOk && hOk;
};
const snapshotExistingVias = async () => {
  try {
    const vs = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
    PRESERVED_VIA_IDS = {};
    for (const v of vs) {
      const id = (typeof v.toAsync === 'function' ? v.toAsync() : v).getState_PrimitiveId();
      if (id) PRESERVED_VIA_IDS[String(id)] = 1;
    }
    out.viaSnapshot = Object.keys(PRESERVED_VIA_IDS).length;
  } catch (e) { out.viaSnapshotErr = errStr(e); PRESERVED_VIA_IDS = null; }
};
const clearCopper = async () => {
  const r = { lines: 0, vias: 0, keptVias: 0 };
  try {
    const ids = (peelVal(await eda.pcb_PrimitiveLine.getAll()) || [])
      .map(l => l.getState_PrimitiveId()).filter(Boolean);
    if (ids.length) { peelVal(await eda.pcb_PrimitiveLine.delete(ids)); r.lines = ids.length; }
  } catch (e) { r.lineErr = errStr(e); }
  try {
    const all = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
    const ids = [], kept = [];
    for (const v of all) {
      const a = (typeof v.toAsync === 'function') ? v.toAsync() : v;
      const id = a.getState_PrimitiveId();
      if (!id) continue;
      const dia = Number(a.getState_Diameter());
      const hole = Number(a.getState_HoleDiameter());
      const inSnap = !!(PRESERVED_VIA_IDS && PRESERVED_VIA_IDS[String(id)]);
      if (inSnap || !isEngineVia({ dia, hole })) { kept.push({ id, dia, hole }); continue; }
      ids.push(id);
    }
    if (ids.length) { peelVal(await eda.pcb_PrimitiveVia.delete(ids)); r.vias = ids.length; }
    r.keptVias = kept.length;
    if (kept.length) r.kept = kept.slice(0, 8);
  } catch (e) { r.viaErr = errStr(e); }
  return r;
};

// ---- 5) 自动布线（作业模型）：ULTRA_FAST(2) + 45 度 + engineConfig 线宽分级 ----
// 提交语义：几何只在作业 completed 时提交，必须轮询到 completed 才能往下走。
const routeOnce = async (pf) => {
  const t0 = Date.now();
  // engineDefault 档：不传 engineConfig，让引擎按设计规则自己定线宽。
  // 加它是因为实测（2026-12-08，555+Type-C 板）线宽分级反而更差：
  // 分级档 20mil 电源线在 Type-C 附近无解，引擎硬穿（13 条 Clearance，含 Track-to-Via 0mil）；
  // 同一块板退回引擎默认（全 10mil）只剩 5 条。分级是"更好"的尝试，不能变成"必须"。
  const classes = pf.engineDefault ? null : buildClasses(pf);
  // 优化目标：2=极速（前端 RSI 引擎），1=优先布通率（内核布线器），0=优先速度。
  // 官方原话对极速模式的定性是「追求速度优先，**布通质量与可调性不作为首要目标**」，
  // 而 IPCB_AutoRoutingProps.optimization 的默认值就是 1（布通率）。
  // 我们此前一直固定 2，这也是「总差最后几个焊盘没连上」的直接原因之一。
  // 注意：engineConfig 只在 optimization=2 时生效，其它目标下官方会忽略它——
  // 所以 completion 档拿不到自定义线宽，这是它的代价，也正是它的意义（把决定权交回内核）。
  const opt = (pf.opt === undefined) ? 2 : pf.opt;
  const props = {
    optimization: opt,
    cornerStyle: 0,
    // 必须是 keep：预布的逃逸段要在引擎跑完后仍在。
    // remove 会把它们一起推倒，等于白布（2026-12-08 实测对照里 A/B 两组的唯一差别就是这一项）。
    existingPrimitiveMode: 'keep',
  };
  // 间距规则对所有档位都传（含 engine-default 兜底档）：这一项与线宽无关，
  // 只是把引擎自己的下限抬到「DRC 基准 + 余量」，避免它把过孔压在规则边上。
  if (opt === 2) {
    props.engineConfig = {
      layers: enabledSignal.map((id) => ({ id, use: 'signal' })),
      rules: ENGINE_RULES,
    };
    if (classes) props.engineConfig.classes = classes;
  }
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

  // 这里**不能**靠 getAll() 找无网络过孔：封装内部的过孔此刻读不到（2026-12-09 00:13，7 档全 found=0）。
  // 改由 fixViaPadNetErrors() 顺着 DRC 的图元 id 去修，见 4.7 节。

  // 回读验证：参数传进去不等于生效，读回真实图元才算证据。
  // 除了「有哪些线宽」，这里还算两件事：
  //   ① 长度加权占比 —— 段数会被碎线带偏（20mil 主干是 1 段，8mil 补线也是 1 段）；
  //   ② 落在标准档（WIDTH_GRID_MIL）之外的长度占比 —— **这就是「吸附」的验收数字**。
  //      它不是另造的指标：产出线宽本就该天然落在网格上，跑出去就是没吸附住。
  let routedNets = [], widthVerify = [], widthGrid = null;
  try {
    const lines = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    const byNet = {};
    const hist = {};            // mil -> { segs, lenMil }
    let totalSegs = 0, totalLenMil = 0, offSegs = 0, offLenMil = 0;
    for (const l of lines) {
      let net = null, w = null;
      try { net = l.getState_Net(); } catch (e) {}
      try { w = l.getState_LineWidth(); } catch (e) {}
      if (net == null || w == null) continue;
      const wid = Math.round(Number(w) * 100) / 100;
      let lenMil = 0;
      try {
        const x1 = l.getState_StartX(), y1 = l.getState_StartY();
        const x2 = l.getState_EndX(), y2 = l.getState_EndY();
        lenMil = Math.sqrt((x2 - x1) * (x2 - x1) + (y2 - y1) * (y2 - y1));
      } catch (e) { lenMil = 0; }
      if (!byNet[net]) byNet[net] = {};
      byNet[net][wid] = (byNet[net][wid] || 0) + 1;
      if (!hist[wid]) hist[wid] = { segs: 0, lenMil: 0 };
      hist[wid].segs++; hist[wid].lenMil += lenMil;
      totalSegs++; totalLenMil += lenMil;
      if (!isOnWidthGrid(wid)) {
        offSegs++; offLenMil += lenMil;
      }
    }
    routedNets = Object.keys(byNet).sort();
    widthVerify = routedNets.map(n => ({
      net: n, widths: Object.keys(byNet[n]).map(Number).sort((a, b) => a - b),
      segs: Object.values(byNet[n]).reduce((a, b) => a + b, 0) }));
    const rows = Object.keys(hist).map(Number).sort((a, b) => b - a).map(mil => ({
      mil, segs: hist[mil].segs,
      lenMm: +(hist[mil].lenMil * 0.0254).toFixed(1),
      pct: totalLenMil > 0 ? +((hist[mil].lenMil / totalLenMil) * 100).toFixed(1) : 0,
      onGrid: isOnWidthGrid(mil),
    }));
    widthGrid = {
      gridMil: WIDTH_GRID_MIL, rows, totalSegs,
      totalLenMm: +(totalLenMil * 0.0254).toFixed(1),
      offGridSegs: offSegs,
      offGridLenMm: +(offLenMil * 0.0254).toFixed(1),
      offGridPct: totalLenMil > 0 ? +((offLenMil / totalLenMil) * 100).toFixed(1) : 0,
      offGridWidths: rows.filter(r => !r.onGrid).map(r => r.mil),
    };
  } catch (e) { out.widthVerifyErr = errStr(e); }

  routing.total = needNets.length || nets.length;
  routing.done = needNets.filter(n => routedNets.includes(n)).length;
  routing.success = true;
  routing.unrouted = needNets.filter(n => !routedNets.includes(n));
  return { routing, widthVerify, widthGrid, classes, err: null };
};

// ---- 6) GND 覆铜（两段式：Pour 边框 → rebuildAllCopperRegions 灌铜）----
// 无网络过孔：**只统计，不删**。
//
// 这条判据被自己否定过两次，把过程记清楚，免得第三次又绕回去：
//   ① 12-08 早先（r12）：看到 8 条 `Copper Region(Filled) to Via/Hole 0mil >= 10mil`，
//      报错位置成 1mm 见方、obj2 指向 4 个 net 为空的过孔，于是判定「铜皮盖住了多余过孔，删掉即可」。
//   ② 12-08 22:25 探针（..._2225_无网络过孔来自谁.py）：删掉这 4 个孔再覆铜，过孔总数并没有回来，
//      说明它们不是覆铜产生的；同时主流程里的 purge 在同一块板上 found=0，被判成"清得太早"。
//   ③ 12-08 22:08 探针（..._2208_重开文档能否让覆铜避让.py）**把②推翻**：
//      拿一块覆铜被回滚的成品板，新开会话直接覆铜 → DRC **0 条**；
//      **那 4 个无网络过孔原封不动地留在板上，铜皮自己就绕开了它们。**
//      ⇒ 所以既不是"孔多余"，也不是"清得太早"。孔一直都在，覆铜本来就能避让，
//        报 0mil 的是"布线刚结束、灌片与 DRC 看到不同一份几何"的那个瞬间。
//
// 由此得出一条更要紧的结论：**这 4 个孔是 Type-C 连接器的机械定位孔，删了连接器就装不上，
// 钻孔文件也会缺孔。** 之前那句"无网络过孔没有任何电气作用，删掉只会让板更干净"是错的——
// 它没有电气作用，但有**机械作用**。所以这里只统计用于诊断，绝不删除。
const inspectNetlessVias = async (rounds, doRemove) => {
  const r = { found: 0, removed: 0, items: [], rounds: [], policy: doRemove ? 'remove' : 'inspect-only' };
  const N = rounds || 2;
  for (let i = 0; i < N; i++) {
    await sleep(i === 0 ? 500 : 400);
    const rd = { attempt: i + 1, total: 0, netless: 0, removed: 0 };
    try {
      const list = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
      rd.total = list.length;
      const ids = [];
      for (const v of list) {
        let net = null, x = null, y = null, id = null;
        try { net = v.getState_Net(); } catch (e) {}
        try { x = v.getState_X(); } catch (e) {}
        try { y = v.getState_Y(); } catch (e) {}
        try { id = v.getState_PrimitiveId(); } catch (e) {}
        if (net !== null && String(net).trim() !== '') continue;
        rd.netless++;
        if (id != null) ids.push(id);
        if (r.items.length < 12) r.items.push({ id, x, y, net, attempt: i + 1 });
      }
      r.found = Math.max(r.found, rd.netless);
      // 只有显式要求才删（当前没有任何调用点会传 true，保留能力以免以后真要清垃圾孔时又改一遍）
      if (doRemove && ids.length) {
        peelVal(await eda.pcb_PrimitiveVia.delete(ids));
        await sleep(300);
        rd.removed = ids.length;
        r.removed += ids.length;
      }
    } catch (e) { rd.err = errStr(e); }
    r.rounds.push(rd);
    if (!rd.netless) break;
    if (!rd.removed) break;   // 不删就没必要多轮，一轮拿到数字即可
  }
  return r;
};

// ---- 覆铜前的「落盘 + 重开文档」----
// 2026-12-08 22:08 探针（tools/pcb_probe/2026-12-08_2208_重开文档能否让覆铜避让.py）实证：
//   · 拿一块**已经跑完布线、覆铜被回滚**的成品板（e2_1），新开会话直接覆铜 → DRC **0 条**；
//     板上那 4 个无网络过孔照样被铜皮正确避让；
//   · 同一会话内 closeDocument → openDocument 重开后再覆铜 → 同样 **0 条**。
// 这和流水线里"布线刚结束就覆铜 → 恒报 8 条 0mil"形成对照，说明：
//   **不是孔的问题（孔在，覆铜能避让）、不是参数的问题（pour 的 5/10 是优先级和线宽，不是间距），
//     而是布线作业刚结束时，灌片用的几何与 DRC 看到的内存几何不是同一份。**
// 所以覆铜前先把文档落盘并重新打开一次，让两者对齐。代价约 4~6 秒/档，比整片回滚划算。
const stabilizeDoc = async () => {
  const r = { tried: true };
  try {
    try { peelVal(await eda.pcb_Document.save()); r.saved = true; } catch (e) { r.saveErr = errStr(e); }
    await sleep(600);
    if (docTabId) {
      r.closed = peelVal(await eda.dmt_EditorControl.closeDocument(docTabId));
      await sleep(1500);
    }
    const t = await eda.dmt_EditorControl.openDocument(pcbUuid);
    r.reopened = !!t;
    if (t) {
      docTabId = t;
      r.ready = peelVal(await eda.dmt_EditorControl.waitForDocumentReady(t));
    }
    await sleep(1200);
  } catch (e) { r.err = errStr(e); }
  return r;
};

// ---- 覆铜前的地平面锚点：底铜/内层没有任何 GND 连接点时，打一个 GND 缝合过孔 ----
// 2026-12-18 实测（boost_v3 / boost_v7 两面只灌出顶层一面，11 跑里 2 跑）：
//   · 新开会话重连成品板，删掉全部边框只重建 layer 2 → 重建返回 0；
//     同位置建 layer 1 → 13 块填充 ⇒ **不是会话/时序问题，是这块板子在底铜灌不出 GND**；
//   · 底铜上没有任何 GND 焊盘/走线/过孔（18 个焊盘全在顶层；过孔全是 FB/VOUT），
//     对照两面齐全的 boost_v5 有 2 个 GND 过孔、底层还有 GND 走线；
//   · `preserveSilos=false`（不保留孤岛）→ 整片底铜是死铜被删光；
//     改传 `true` 能灌出 1 块（但那是整片浮铜，不接地，不能当地平面）；
//   · 在板上净空最大处打 1 个 GND 通孔后再灌 → 两面 [1,2] 都出来（底铜 1 块）、DRC 0 条；
//     删掉这个孔重灌又回到只有 [1] ⇒ 因果确凿。
// 所以：只要某个目标铜层上找不到任何 GND 连接点（焊盘/走线/过孔），就补一个 GND 缝合过孔
// （通孔，同时把底层/内层接到顶层 GND）。位置按几何净空挑：到板边 ≥30mil、到所有焊盘/走线/
// 过孔/槽的铜边净空最大且 ≥20mil；找不到合格点就不打，如实记进 pour.anchor 不硬来。
const POUR_ANCHOR_LOG = [];   // 每次 pourOnce 调到锚点检查都留一行（跨轮次/档位/修复），便于事后判读
const ensureGndAnchor = async () => {
  const r = await _ensureGndAnchorOnce();
  try {
    POUR_ANCHOR_LOG.push({ i: POUR_ANCHOR_LOG.length + 1, needed: !!r.needed, placed: !!r.placed,
      why: r.why || null, gndVia: r.gndVia, layersMissing: r.layersMissing || [],
      spot: r.spot || null, clear: (r.clear === undefined ? null : r.clear),
      bestClear: (r.bestClear === undefined ? null : r.bestClear),
      viaId: r.viaId || null, obs: r.obs || null, scanned: r.scanned || null,
      err: r.createErr || r.padErr || r.lineErr || r.viaErr || null });
  } catch (e) {}
  return r;
};
const _ensureGndAnchorOnce = async () => {
  const rep = { needed: false, placed: false, layersMissing: [], gndVia: 0 };
  if (!hasGnd) { rep.why = 'no-gnd-net'; return rep; }
  const targetLayers = COPPER_LAYERS >= 4 ? [1, 2, 15] : [1, 2];
  const has = {};
  for (const ly of targetLayers) has[ly] = false;
  try {
    const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
    for (const p of pads) {
      let net = null, ly = null;
      try { net = p.getState_Net(); } catch (e) {}
      try { ly = p.getState_Layer(); } catch (e) {}
      if (String(net || '').toUpperCase() === 'GND' && has[ly] !== undefined) has[ly] = true;
    }
  } catch (e) { rep.padErr = errStr(e); }
  try {
    const ls = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    for (const l of ls) {
      let net = null, ly = null;
      try { net = l.getState_Net(); } catch (e) {}
      try { ly = l.getState_Layer(); } catch (e) {}
      if (String(net || '').toUpperCase() === 'GND' && has[ly] !== undefined) has[ly] = true;
    }
  } catch (e) { rep.lineErr = errStr(e); }
  try {
    const vs = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
    for (const v of vs) {
      let net = null;
      try { net = v.getState_Net(); } catch (e) {}
      if (String(net || '').toUpperCase() === 'GND') {
        rep.gndVia++;
        // 流程里只有通孔（引擎孔/缝合孔）：一个 GND 通孔对所有目标铜层都算锚点
        for (const ly of targetLayers) has[ly] = true;
      }
    }
  } catch (e) { rep.viaErr = errStr(e); }
  rep.layersMissing = targetLayers.filter(ly => !has[ly]);
  if (!rep.layersMissing.length) { rep.why = 'all-layers-have-gnd'; return rep; }
  rep.needed = true;
  if (!rect) { rep.why = 'no-outline'; return rep; }

  // ---- 几何净空找落点 ----
  const VIA_D = ENGINE_RULES.via.d, VIA_H = ENGINE_RULES.via.h, VIA_R = VIA_D / 2;
  const EDGE_MARGIN = 30, MIN_CLEAR = 20, STEP = 5;
  const padBoxes = [], segs = [], vias = [];
  let dropped = 0;
  try {
    const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
    for (const p of pads) {
      const b = edgeBoxOf(p);
      if (b && [b.x0, b.y0, b.x1, b.y1].every(Number.isFinite)) padBoxes.push(b);
      else if (b) dropped++;
    }
  } catch (e) { rep.obsPadErr = errStr(e); }
  try {
    const ls = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    for (const l of ls) {
      try {
        const s = { x1: Number(l.getState_StartX()), y1: Number(l.getState_StartY()),
          x2: Number(l.getState_EndX()), y2: Number(l.getState_EndY()),
          w: Number(l.getState_LineWidth()) || 0 };
        if ([s.x1, s.y1, s.x2, s.y2, s.w].every(Number.isFinite)) segs.push(s);
        else dropped++;
      } catch (e) { dropped++; }
    }
  } catch (e) { rep.obsLineErr = errStr(e); }
  try {
    const vs = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
    for (const v0 of vs) {
      try {
        // 刚布完线时过孔对象可能是异步壳（clearCopper 里同样先 toAsync 再读），同步 getter 读回 undefined
        const v = (typeof v0.toAsync === 'function') ? v0.toAsync() : v0;
        const o = { x: Number(v.getState_X()), y: Number(v.getState_Y()),
          d: Number(v.getState_Diameter()) || VIA_D };
        if ([o.x, o.y, o.d].every(Number.isFinite)) vias.push(o);
        else dropped++;
      } catch (e) { dropped++; }
    }
  } catch (e) { rep.obsViaErr = errStr(e); }
  // 槽孔（无网络 SLOT 焊盘 + 封装内 layerId=12 的机械孔）也不能压：
  // 它们是通孔障碍，DRC 要求孔到槽 ≥11.8mil
  const slotBoxes = [];
  for (const hz of (slotHazards || [])) {
    const w = Number(hz.size && hz.size[0]), h2 = Number(hz.size && hz.size[1]);
    if (w > 0 && h2 > 0) slotBoxes.push([hz.x - w / 2, hz.y - h2 / 2, hz.x + w / 2, hz.y + h2 / 2]);
  }
  for (const s of ((slotGeom && slotGeom.slots) || [])) {
    if (s && Array.isArray(s.box)) slotBoxes.push(s.box);
  }
  rep.obs = { pads: padBoxes.length, segs: segs.length, vias: vias.length,
    slots: slotBoxes.length, dropped };

  const pick = pickGndAnchorSpot(rect, { pads: padBoxes, slots: slotBoxes, segs, vias },
    VIA_R, EDGE_MARGIN, MIN_CLEAR, STEP);
  rep.scanned = pick.scanned;
  rep.bestClear = pick.best ? pick.best.clear : null;
  if (!pick.spot) { rep.why = 'no-room'; return rep; }
  const best = pick.spot;
  try {
    const via = peelVal(await eda.pcb_PrimitiveVia.create('GND', best.x, best.y, VIA_H, VIA_D));
    if (via) {
      rep.placed = true;
      rep.spot = { x: best.x, y: best.y };
      rep.clear = best.clear;
      try { rep.viaId = via.getState_PrimitiveId(); } catch (e) {}
      await sleep(400);
    } else { rep.why = 'create-returned-null'; }
  } catch (e) { rep.why = 'create-failed'; rep.createErr = errStr(e); }
  if (!rep.placed) { rep.why = rep.why || 'create-failed'; }
  return rep;
};

const pourOnce = async () => {
  const pour = { regions: [], pouredCount: 0, pouredLayers: [], rolled_back: false };
  if (!(hasGnd && rect)) {
    pour.skipped = !hasGnd ? 'board has no GND net' : 'no outline rect';
    return pour;
  }
  pour.stabilize = await stabilizeDoc();        // 先落盘重开，让灌片与 DRC 看到同一份几何
  // 底铜/内层没有任何 GND 连接点 → 整片是孤岛被当死铜删掉（2026-12-18 v3/v7 缺面根因）；
  // 在灌之前先补一个 GND 缝合过孔当锚点（已有 GND 过孔/底层 GND 焊盘走线的板什么都不做）
  pour.anchor = await ensureGndAnchor();
  pour.netlessVias = await inspectNetlessVias(1, false);   // 只统计不删：那是连接器机械孔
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

// 覆铜态的 DRC 如果**只**剩 `Copper Region(Filled) to Via/Hole`，先尝试重灌几次再决定回滚。
//
// 归因过程（这中间错过一次，记清楚免得再错）：
//   ① 一开始以为是"布线留下的无网络过孔被铜皮盖住"（r12/c1 批次）；
//   ② 22:25 探针确认那 4 个过孔的 id 就是 DRC 的 obj2，于是加了"清孔 + 重灌"的修法；
//   ③ 22:53 实测打脸：这轮板上 9 个过孔**全部有网络**，清孔没得清，8 条照报；
//   ④ 23:00 拿"覆铜成功"的 c1_1 做对照——**它板上也有同样 4 个无网络过孔**，
//      且这 4 个过孔在流水线运行时 getAll() 根本看不到（只有 9 个），
//      重开文档才变成 13 个 ⇒ 它们来自封装内部，不是我们布的，也不是覆铜生的。
// 结论：这 8 条是编辑器 DRC 对「封装内无网络过孔 + GND 覆铜」的不稳定判定，
// 同样几何 1 次通过 4 次报错，参数层面改不掉。但**判定不稳定**这一点可以利用：
// 删掉铜皮重灌一次，有概率翻过来。代价约 10~15s，比整片丢掉铜皮划算。
const POUR_ARTIFACT_RE = /^Copper Region\(Filled\) to (Via|Hole)$/;
const isPourArtifactOnly = (d) => {
  if (!Array.isArray(d)) return false;
  let n = 0;
  for (const g of d) {
    const errs = g.errors || [];
    // errors 只截了前 12 条，截断时无法确认"只剩这类"，按不安全处理
    if ((g.count || 0) > errs.length) return false;
    for (const e of errs) {
      n++;
      if (!POUR_ARTIFACT_RE.test(String(e.obj || ''))) return false;
    }
  }
  return n > 0;
};
// 覆铜态"只剩覆铜类错"时的兜底修法。
// 原实现是「清无网络过孔 → 重灌」，已实测无效（..._2225 与 e2_1 三次重灌结果完全一致）。
// 现在的修法是「落盘重开文档 → 重灌」——依据是 ..._2208 探针：同一块板在新会话/重开文档后
// 覆铜是 0 条错的，说明重开能让灌片和 DRC 用上同一份几何。pourOnce 内部已含 stabilizeDoc。
const repairPour = async () => {
  const rep = { tries: [] };
  for (let i = 0; i < 2; i++) {
    const t = { attempt: i + 1 };
    t.clearedPours = await removePours();     // 铜皮要重灌，否则拿到的是同一份旧填充
    t.pour = await pourOnce();                // 内含 stabilizeDoc + 清记录
    await sleep(500);
    t.drc = await drcOnce();
    t.ok = isClean(t.drc);
    rep.tries.push(t);
    if (t.ok) { rep.ok = true; rep.drc = t.drc; rep.pour = t.pour; break; }
  }
  rep.ok = !!rep.ok;
  return rep;
};

// ---- 7) 丝印：最终板框确定后才建（重试会重复叠字）----
// 位号是"能不能自己焊"的分界线：没有位号，贴片时只能对着坐标文件在屏幕上找位置。
// 2026-12-09 之前这里只画两行**居中**文字（板名 + wishcast）——不但没有位号，
// "居中"还会横穿整板压住器件。现在改为：逐器件标位号 + ≥3 脚器件标 1 脚，板名最后找空位。
//
// 三条实测约束（tools/pcb_probe/2026-12-09_1755_丝印位号可读性探针.py）：
//   1. pcb_PrimitiveString 只有状态字段，**没有 bbox 可回读** → 文字宽度只能按字数估（0.62×字号/ASCII）；
//   2. 丝印层不参与 DRC（丝印压焊盘永远 0 报错）→ 避让必须自己算，不能指望 DRC 兜底；
//   3. 嘉立创丝印最小字高 0.8mm(≈32mil)、最小笔画 0.15mm(≈6mil) → 字号不能再小。
// 器件几何来源（探针 2026-12-09_1805）：getAllPinsByPrimitiveId(pid) 返回的 pin 对象**本身就是焊盘**，
// 直接带 x/y/rotation/pad，且 primitiveId 与全局焊盘一致（sameId=True），不需要坐标匹配。
const SILK_FS = 32;      // 字高 32mil ≈ 0.8mm，工艺下限
const SILK_LW = 6;       // 笔画 6mil ≈ 0.15mm，工艺下限
const SILK_GAP = 14;     // 位号与本器件焊盘的最小间隙
const SILK_INSET = 20;   // 丝印不许越过板框内侧 20mil
const SILK_DOT = 12;     // 1 脚标记方块边长（12mil 见方，比字小得多，能塞进 DFN 角落）

const silkW = (text, fs) => {
  let w = 0;
  for (let i = 0; i < text.length; i++) w += (text.charCodeAt(i) > 255 ? 1.0 : 0.62) * fs;
  return Math.max(fs, w);
};
const silkBox = (cx, cy, text, fs, rot) => {
  let w = silkW(text, fs), h = fs * 1.15;
  if (rot) { const t = w; w = h; h = t; }   // 竖排时占位宽高互换
  return { x0: cx - w / 2, y0: cy - h / 2, x1: cx + w / 2, y1: cy + h / 2 };
};
const boxHit = (a, b) => !(a.x1 <= b.x0 || a.x0 >= b.x1 || a.y1 <= b.y0 || a.y0 >= b.y1);
// 两个框的最近距离（重叠算 0）。用来衡量器件周围有多挤，决定谁先放位号。
// 注意别和上面那个 boxGap(box,x,y)（点到框）搞混，那个是预布逃逸段用的。
const boxToBox = (a, b) => {
  const dx = Math.max(a.x0 - b.x1, b.x0 - a.x1, 0);
  const dy = Math.max(a.y0 - b.y1, b.y0 - a.y1, 0);
  return Math.hypot(dx, dy);
};
const fitText = (text, fs, maxW) => {
  let s = '';
  for (let i = 0; i < text.length; i++) {
    if (silkW(s + text[i], fs) > maxW) break;
    s += text[i];
  }
  return s;
};
// 过孔也用方框避让：丝印油墨压到孔上会进孔/糊字，人画的板同样会避开
const viaBox = (v) => {
  let x = null, y = null, d = 24;
  try { x = (typeof v.x === 'number') ? v.x : v.getState_X(); } catch (e) {}
  try { y = (typeof v.y === 'number') ? v.y : v.getState_Y(); } catch (e) {}
  try { const dd = v.getState_Diameter(); if (typeof dd === 'number' && dd > 0) d = dd; } catch (e) {}
  if (typeof x !== 'number' || typeof y !== 'number') return null;
  return { x0: x - d / 2, y0: y - d / 2, x1: x + d / 2, y1: y + d / 2 };
};

const drawSilk = async (r) => {
  const silk = { items: [], placed: 0, pin1: 0, skipped: [], obs: 0 };
  if (!r) return silk;
  const [X0, Y0, X1, Y1] = r;

  // 障碍物：全部焊盘 + 全部过孔
  const obs = [];
  try {
    const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
    for (const p of pads) { const b = edgeBoxOf(p); if (b) obs.push(b); }
  } catch (e) { silk.padErr = errStr(e); }
  try {
    const vias = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
    for (const v of vias) { const b = viaBox(v); if (b) obs.push(b); }
  } catch (e) { silk.viaErr = errStr(e); }
  silk.obs = obs.length;

  const used = [];
  const free = (box) => {
    if (box.x0 < X0 + SILK_INSET || box.x1 > X1 - SILK_INSET) return false;
    if (box.y0 < Y0 + SILK_INSET || box.y1 > Y1 - SILK_INSET) return false;
    for (const o of obs) if (boxHit(box, o)) return false;
    for (const o of used) if (boxHit(box, o)) return false;
    return true;
  };
  const put = async (layer, cx, cy, text, fs, mirror, tag, rot) => {
    try {
      const t = peelVal(await eda.pcb_PrimitiveString.create(
        layer, cx, cy, text, 'default', fs, SILK_LW, 5, Number(rot) || 0, false, 0, !!mirror, false));
      if (!t) { silk.skipped.push({ text, tag, why: 'create 返回空' }); return false; }
      used.push(silkBox(cx, cy, text, fs, rot));
      silk.items.push({ text, tag, layer, x: +cx.toFixed(1), y: +cy.toFixed(1), fs, rot: Number(rot) || 0 });
      return true;
    } catch (e) { silk.skipped.push({ text, tag, why: errStr(e) }); return false; }
  };
  // 1 脚标记：丝印层实心小方块（Fill）。用 Fill 而不是线，是因为 PrimitiveLine 在非铜层会崩
  // （探针实录 §6）；用方块而不是文字，是因为 DFN/QFN 角落只放得下 12mil 量级的东西。
  const putDot = async (layer, cx, cy, box, tag) => {
    try {
      const S = SILK_DOT / 2;
      const poly = eda.pcb_MathPolygon.createPolygon(
        [cx - S, cy - S, 'L', cx + S, cy - S, cx + S, cy + S, cx - S, cy + S, cx - S, cy - S]);
      const f = peelVal(await eda.pcb_PrimitiveFill.create(layer, poly, '', 0, 6, false));
      if (!f) { silk.skipped.push({ tag, why: 'Fill create 返回空' }); return false; }
      used.push(box);
      silk.items.push({ text: '1脚', tag, layer, x: +cx.toFixed(1), y: +cy.toFixed(1), dot: SILK_DOT });
      return true;
    } catch (e) { silk.skipped.push({ tag, why: errStr(e) }); return false; }
  };

  // ---- 位号 + 1 脚标记：逐器件 ----
  let comps = [];
  try { comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || []; } catch (e) { silk.compErr = errStr(e); }
  silk.compN = comps.length;
  const jobs = [];
  for (const c of comps) {
    let ref = '', layer = 1, pid = null;
    try { ref = String(c.getState_Designator() || ''); } catch (e) {}
    try { layer = Number(c.getState_Layer()) || 1; } catch (e) {}
    try { pid = c.getState_PrimitiveId(); } catch (e) {}
    if (!ref || !pid) { silk.skipped.push({ ref: ref || null, tag: 'ref', why: '无位号或 id' }); continue; }
    const sl = (layer === 2) ? 4 : 3;   // 底层器件位号放底层丝印，并镜像
    const mir = (layer === 2);

    let pins = [];
    try { pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || []; } catch (e) {}

    // 器件本体 ≈ 引脚外沿并集（没有引脚就退到锚点）
    let B = null;
    for (const q of pins) {
      const b = edgeBoxOf(q);
      if (!b) continue;
      B = B ? { x0: Math.min(B.x0, b.x0), y0: Math.min(B.y0, b.y0),
                x1: Math.max(B.x1, b.x1), y1: Math.max(B.y1, b.y1) } : b;
    }
    if (!B) {
      let ax = null, ay = null;
      try { ax = c.getState_X(); ay = c.getState_Y(); } catch (e) {}
      if (typeof ax !== 'number' || typeof ay !== 'number') {
        silk.skipped.push({ ref, tag: 'ref', why: '无几何' }); continue;
      }
      B = { x0: ax, y0: ay, x1: ax, y1: ay };
    }
    // 周边 200mil 内的障碍数：越多越挤
    const crowd = obs.filter(o => !boxHit(o, B) && boxToBox(o, B) <= 200).length;
    jobs.push({ ref, sl, mir, pins, B, crowd });
  }
  // 位号是贪心放置：先放的会占掉后来者的位置。实测同一块板 R_PU1/R_PU2 相邻，
  // 只调候选数量时"谁先放谁标上、另一个就没位置"——所以按拥挤度降序，越挤越先放。
  jobs.sort((a, b) => b.crowd - a.crowd);
  silk.crowdOrder = jobs.slice(0, 6).map(j => j.ref + ':' + j.crowd);

  for (const jb of jobs) {
    const ref = jb.ref, sl = jb.sl, mir = jb.mir, pins = jb.pins, B = jb.B;
    const cx = (B.x0 + B.x1) / 2, cy = (B.y0 + B.y1) / 2;
    const w = silkW(ref, SILK_FS), h = SILK_FS * 1.15;
    // 候选顺序：先近后远，先主方向后斜角。
    // 为什么要有"更远"的档：0402 密集排列时（R_PU1/R_PU2 相邻、周围全是焊盘），
    // 14mil 间隙的上下左右四个位置会全撞，只能往外让；让到 3 倍距离也远好过不标。
    const cands = [
      [cx, B.y0 - SILK_GAP - h / 2],
      [cx, B.y1 + SILK_GAP + h / 2],
      [B.x1 + SILK_GAP + w / 2, cy],
      [B.x0 - SILK_GAP - w / 2, cy],
      [cx, B.y0 - SILK_GAP - h * 1.9],
      [cx, B.y1 + SILK_GAP + h * 1.9],
      [B.x1 + SILK_GAP + w / 2, cy - h * 1.3],
      [B.x0 - SILK_GAP - w / 2, cy + h * 1.3],
      [cx, B.y0 - SILK_GAP - h * 3.2],
      [cx, B.y1 + SILK_GAP + h * 3.2],
      [B.x1 + SILK_GAP + w / 2, cy + h * 1.3],
      [B.x0 - SILK_GAP - w / 2, cy - h * 1.3],
    ];
    let ok = false;
    // 先横排（12 个位置），全撞再整套竖排重来一遍。
    // 竖排不是凑数：0402 并排时横排一定放不下，而竖排占的形状不同，往往一次就进。
    // 人画的板也有大量竖排位号，不属于"不规范"。
    for (const r of [0, 90]) {
      for (const cd of cands) {
        if (!free(silkBox(cd[0], cd[1], ref, SILK_FS, r))) continue;
        ok = await put(sl, cd[0], cd[1], ref, SILK_FS, mir, 'ref', r);
        if (ok) { if (r) silk.rotated = (silk.rotated || 0) + 1; break; }
      }
      if (ok) break;
    }
    // 兜底：以器件中心为圆心环形扫描。
    // 上面 24 个候选全都"正对着器件"（贴着上下左右），密集排列时它们会连成一片被占，
    // 而真正空着的地方通常在斜角或稍远处。实测 R_PU1 就在 0402 阵列里，
    // 预设方向 24 个全被"别的器件的位号"占住，扫一圈才找到缝。
    if (!ok) {
      for (const r of [0, 90]) {
        for (let rad = 50; rad <= 170 && !ok; rad += 20) {
          for (let ang = 0; ang < 360 && !ok; ang += 30) {
            const a = (ang * Math.PI) / 180;
            const px = cx + rad * Math.cos(a), py = cy + rad * Math.sin(a);
            if (!free(silkBox(px, py, ref, SILK_FS, r))) continue;
            ok = await put(sl, px, py, ref, SILK_FS, mir, 'ref', r);
            if (ok && r) silk.rotated = (silk.rotated || 0) + 1;
          }
        }
        if (ok) break;
      }
    }
    if (ok) silk.placed++;
    else {
      // 失败要说清是"出界"还是"撞焊盘"还是"撞已放文字"——只说"放不下"等于没说。
      const st = { out: 0, pad: 0, txt: 0, none: 0 };
      for (const r of [0, 90]) {
        for (const cd of cands) {
          const box = silkBox(cd[0], cd[1], ref, SILK_FS, r);
          if (box.x0 < X0 + SILK_INSET || box.x1 > X1 - SILK_INSET ||
              box.y0 < Y0 + SILK_INSET || box.y1 > Y1 - SILK_INSET) { st.out++; continue; }
          if (obs.some(o => boxHit(box, o))) { st.pad++; continue; }
          if (used.some(o => boxHit(box, o))) { st.txt++; continue; }
          st.none++;
        }
      }
      silk.skipped.push({ ref, tag: 'ref',
        why: `预设 ${cands.length * 2} 位：出界 ${st.out} / 撞焊盘 ${st.pad} / 撞位号 ${st.txt} / 空但未放 ${st.none}；环形扫描 96 位也未找到` });
    }

    // 1 脚标记：≥3 脚才有意义（两脚件看外形就能分辨方向）。
    // 用 12×12mil 实心方块，不用 "1" 字：
    //   DFN/QFN 的 1 脚在角上，旁边焊盘间隙只有 20mil 量级，32mil 的字实测 16 个候选全撞、
    //   加了斜角也进不去（探针 2026-12-09_1830）；12mil 方块塞得进，而且这就是行业惯例
    //   （QFN/DFN 的 1 脚在丝印上就是一个点）。方块在丝印层可用已实测（同探针 fillTest）。
    let hasP1 = false, p1okDone = false;
    if (pins.length >= 3) {
      let p1 = null;
      for (const q of pins) {
        let num = null;
        try { num = String(q.getState_PadNumber()); } catch (e) {}
        if (num === '1') { p1 = q; hasP1 = true; break; }
      }
      const b1 = p1 ? edgeBoxOf(p1) : null;
      if (b1) {
        const mx = (b1.x0 + b1.x1) / 2, my = (b1.y0 + b1.y1) / 2;
        const base = Math.max(b1.x1 - b1.x0, b1.y1 - b1.y0) / 2;
        const mc = [];
        // 沿"远离器件中心"的对角方向排第一：DFN/QFN 的 1 脚在角上，四个正方向
        // 都被相邻焊盘挡住，只有跳出封装斜角才放得下。
        const dx = mx - cx, dy = my - cy;
        const ln = Math.hypot(dx, dy) || 1;
        const ux = dx / ln, uy = dy / ln;
        for (const k of [0.8, 1.4, 2.2, 3.2, 4.4]) {
          const d = base + 10 * k;
          mc.push([mx + ux * d, my + uy * d]);
        }
        for (const k of [1, 1.8, 2.8]) {
          const d = base + 10 * k;
          mc.push([mx, b1.y0 - d], [mx, b1.y1 + d], [b1.x0 - d, my], [b1.x1 + d, my]);
        }
        for (const cd of mc) {
          const box = { x0: cd[0] - SILK_DOT / 2, y0: cd[1] - SILK_DOT / 2,
                        x1: cd[0] + SILK_DOT / 2, y1: cd[1] + SILK_DOT / 2 };
          if (!free(box)) continue;
          if (await putDot(sl, cd[0], cd[1], box, 'pin1')) { silk.pin1++; p1okDone = true; break; }
        }
        if (!p1okDone) silk.pin1Miss = (silk.pin1Miss || 0) + 1;
      } else {
        silk.pin1Miss = (silk.pin1Miss || 0) + 1;
      }
    }
    // 逐器件留痕：引脚数 / 有没有 1 脚 / 1 脚标上没有。位号放上了但 1 脚没标上，
    // 靠这三项区分"封装里根本没有 1 号脚"和"有 1 号脚但放不下"——否则只能猜。
    (silk.detail = silk.detail || []).push({ ref, pins: pins.length, p1: hasP1, p1ok: !!p1okDone });
  }

  // ---- 板名 / 署名：位号先占位，板名最后找空位（压焊盘宁可不放）----
  // 用**左对齐**（alignMode=2 左中），不用居中（5）：
  // 实测（2026-12-09_1850 探针 + Gerber 反推）纯 ASCII 位号的 CENTER 锚点是准的，
  // 但中文混合串不是 —— 板名「12V转3.3V稳压+OLED+I2C」按 CENTER 放会右移 45mil，
  // 因为 EDA 内部算的宽度（481mil）比实际笔画跨度（571mil）小。
  // 左对齐没有这个歧义：锚点就是左边，宽度我自己算（中文字符按 1.0×字号，实测误差 0.5%）。
  const banner = async (text, fs, tag) => {
    const maxW = (X1 - X0) - 2 * SILK_INSET;
    const t2 = fitText(String(text || ''), fs, maxW);
    if (!t2) { silk.skipped.push({ text, tag, why: '板宽放不下' }); return false; }
    const w = silkW(t2, fs), h = fs * 1.15;
    const cands = [];
    for (let k = 0; k < 3; k++) {
      const cy = Y1 - SILK_INSET - h / 2 - k * h * 1.6;
      cands.push([X0 + SILK_INSET, cy], [(X0 + X1) / 2 - w / 2, cy], [X1 - SILK_INSET - w, cy]);
    }
    for (let k = 0; k < 2; k++) {
      const cy = Y0 + SILK_INSET + h / 2 + k * h * 1.6;
      cands.push([X0 + SILK_INSET, cy], [(X0 + X1) / 2 - w / 2, cy], [X1 - SILK_INSET - w, cy]);
    }
    for (const cd of cands) {
      const box = { x0: cd[0], y0: cd[1] - h / 2, x1: cd[0] + w, y1: cd[1] + h / 2 };
      if (!free(box)) continue;
      try {
        const t = peelVal(await eda.pcb_PrimitiveString.create(
          3, cd[0], cd[1], t2, 'default', fs, SILK_LW, 2, 0, false, 0, false, false));
        if (!t) { silk.skipped.push({ text: t2, tag, why: 'create 返回空' }); return false; }
        used.push(box);
        silk.items.push({ text: t2, tag, layer: 3, x: +cd[0].toFixed(1), y: +cd[1].toFixed(1),
                          fs, rot: 0, align: 'left' });
        return true;
      } catch (e) { silk.skipped.push({ text: t2, tag, why: errStr(e) }); return false; }
    }
    silk.skipped.push({ text: t2, tag, why: '板内无空位' });
    return false;
  };
  await banner(SILK_TITLE, 40, 'title');
  await banner('wishcast', 32, 'brand');
  return silk;
};

// ---- 8) 布局轮 × 线宽阶梯 × 覆铜 × DRC ----
// 第 1 轮跑完整阶梯（质量优先）；后续轮只跑实测最有希望的两档（省时间）：
// engine-default 实测 4~5 个错、relaxed 次之；strict/standard 的分级反而让引擎无解（13 个错）。
// 档位顺序：先裸布（引擎自己出线），全挂之后才上「预布逃逸段」的两档。
// 为什么放在最后而不是替代裸布——2026-12-08 五连跑实测：把预布设成默认后，
// 最优档错误数从 2~4 涨到 8~18，因为逃逸段本身也是障碍，在自动布局挤出来的板面上
// 反而堵住了引擎本来能走的路。放到梯队末尾，最差也只是白跑一次，不会比现状更差。
// 档位顺序 = 「先便宜、先有希望」：命中即停。
// 实测（2026-12-08，555+Type-C）：relaxed 5 错 < engine-default 12 < standard 17 = strict 17，
// 而 standard 与 strict 每档错误完全一致（同样的 17 条），所以第一轮不再重复跑 standard。
// 内核布线器两档排在极速档之后：它可能很慢，只在极速档全部失败时才值得花钱。
const pickProfile = (name) => WIDTH_PROFILES.filter(pf => pf.name === name)[0];
// std-grid 排第一：它是唯一能交付"线宽落在标准档"的档，且 2026-12-10 实测实现
// 11/11 布通、DRC 1 条。它不干净时立刻退到历史最优的 relaxed，代价只是多试一档。
const profilesForRound = (round) => {
  const relaxEsc = Object.assign({}, pickProfile('relaxed'), { name: 'relaxed+escape', withEscape: true });
  if (round === 1) {
    return [pickProfile('std-grid'), pickProfile('relaxed'), pickProfile('engine-default'), relaxEsc]
      .concat(COMPLETION_PROFILES, [pickProfile('strict')]);
  }
  return [pickProfile('std-grid'), pickProfile('relaxed'), pickProfile('engine-default')]
    .concat([COMPLETION_PROFILES[0]]);
};

// ---- 4.8) 去耦电容重定位：把旁路电容挪到它服务的 IC 电源脚旁 ----
// 同行（PCB-Agent-Teams draw-pcb）把这一项当硬验收：去耦 pad-to-pad ≤2mm，
// 且不能 <0.5mm——再小就破了阻焊 web 的下限，DRC 直接报 solder_mask_bridge。
// 他们的配对来自人工声明（decoupling_pairs），理由写得很直白：「按 net 猜会配错 IC」。
// 我们没有声明入口，所以只在**配对唯一**时动手：某个电源网上除这颗电容外只挂着一个
// IC 的引脚 → 无歧义；挂多个就跳过并记原因。宁可少挪，也不猜。
const DECOUPLE_MAX_MIL = 79;    // 2mm：去耦到 IC 电源脚的硬上限
const DECOUPLE_MIN_MIL = 20;    // 0.5mm：阻焊 web 下限，比这更近做不出来
const DECOUPLE_GAP_MIL = 35;    // 落位目标间距（焊盘外沿到电容外沿），落在上下限中间

const isGndNet = (n) => /GND/i.test(String(n || ''));
// 位号是功能命名（C_IN / C_MCU1 / R_FB1 / U1），不是 C1/R1 这种序号。
// 判据必须允许「首字母 + 数字或下划线」，否则一个都匹配不上（2026-12-10 实测：
// 用 /^C\d/ 时 6 颗电容全被漏掉，candidates=0）。同时排除 CN1 / CON1 这类连接器。
const isIcRef = (r) => /^(U|IC)([\d_]|$)/i.test(String(r || ''));
const isCapRef = (r) => /^C([\d_]|$)/i.test(String(r || ''));

// 设计阶段声明的去耦配对：{ "C_MCU1": "U3", ... }
// 为什么必须声明、不能从网表反推：3V3 上同时挂 MCU 和传感器是常态，
// 「电源网上只有唯一 IC」这个判据在真实板子上几乎不成立——
// 2026-12-10 实测 k2 板 6 颗电容按推断 0 颗能配对，全卡在「多义」。
// 而原理图本来就是我们生成的，加电容时就知道它是给谁的，没有理由再猜一次。
const DECLARED_PAIRS = (() => {
  try {
    const raw = '%DECOUPLING_PAIRS%';
    if (!raw || raw.indexOf('%') === 0) return {};
    return JSON.parse(raw) || {};
  } catch (e) { return {}; }
})();

const placeDecouplingCaps = async () => {
  const rep = { candidates: 0, placed: 0, skipped: [], pairs: [], moved: [] };
  // 原板框（挪之前）与「允许扩板」：
  // 挪到原框外会让 padBBox 变大、板框跟着长（实测 k2 板为挪一颗 C_IN 宽了 1.83mm）。
  // 需求写了尺寸上限时，宁可这颗电容不挪，也不能把板子撑出约束。
  let originBox = null;
  try { originBox = await padBBox(); } catch (e) {}
  // 有尺寸上限时不许为去耦扩板：用户写了"不超过 35x30"，就不能因为挪电容把框撑出去。
  // （尺寸守门模式下板框仍按实际占用重算，所以"扩板"的成本照旧算在尺寸上。）
  const allowGrow = !MAX_SIZE_MM;
  rep.allowGrow = allowGrow;
  try {
    const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
    const info = [];
    for (const c of comps) {
      let ref = '', pid = null, ax = null, ay = null;
      try { ref = String(c.getState_Designator() || ''); } catch (e) {}
      try { pid = c.getState_PrimitiveId(); } catch (e) {}
      try { ax = c.getState_X(); ay = c.getState_Y(); } catch (e) {}
      if (!ref || !pid) continue;
      let pins = [];
      try { pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || []; } catch (e) {}
      let box = null;
      for (const q of pins) {
        const e = edgeBoxOf(q);
        if (!e) continue;
        box = box ? { x0: Math.min(box.x0, e.x0), y0: Math.min(box.y0, e.y0),
                      x1: Math.max(box.x1, e.x1), y1: Math.max(box.y1, e.y1) } : e;
      }
      info.push({ ref, pid, pins, box, ax, ay, comp: c });
    }
    if (info.length < 2) return rep;

    const users = {};
    for (const c of info) {
      for (const p of c.pins) {
        let n = '';
        try { n = String(p.getState_Net() || ''); } catch (e) {}
        if (!n) continue;
        (users[n] = users[n] || []).push(c.ref);
      }
    }
    const byRef = {};
    for (const c of info) byRef[c.ref] = c;

    for (const c of info) {
      if (!isCapRef(c.ref)) continue;
      // 形状不符要说清楚，不能静默跳过——上次就是静默 continue 掩盖了正则写错
      if (c.pins.length !== 2 || !c.box) {
        rep.skipped.push({ ref: c.ref, why: `形状不符：pins=${c.pins.length} 有几何=${!!c.box}` });
        continue;
      }
      rep.candidates++;
      const nets = c.pins.map(p => { try { return String(p.getState_Net() || ''); } catch (e) { return ''; } });
      const gi = nets.findIndex(isGndNet);
      if (gi < 0) { rep.skipped.push({ ref: c.ref, why: '两端都不是 GND，不像去耦电容' }); continue; }
      const vnet = nets[gi === 0 ? 1 : 0];
      if (!vnet) { rep.skipped.push({ ref: c.ref, why: '电源端无网络' }); continue; }
      // 配对来源：① 设计阶段声明（首选，无歧义）② 网表推断（只认唯一 IC）
      const declared = DECLARED_PAIRS[c.ref];
      let icRefs = [];
      if (declared) {
        icRefs = [String(declared)];
        (rep.declared = rep.declared || []).push({ cap: c.ref, ic: String(declared) });
      } else {
        icRefs = [...new Set((users[vnet] || []).filter(r => r !== c.ref && isIcRef(r)))];
        if (icRefs.length === 0) {
          rep.skipped.push({ ref: c.ref, why: `网络 ${vnet} 上没有 IC 引脚（连接器/电源入口），无需去耦` });
          continue;
        }
        if (icRefs.length > 1) {
          rep.skipped.push({ ref: c.ref, refs: icRefs,
            why: `网络 ${vnet} 上挂了 ${icRefs.length} 个 IC，配对不唯一且无设计声明——不猜` });
          continue;
        }
      }
      const ic = byRef[icRefs[0]];
      if (!ic) {
        rep.skipped.push({ ref: c.ref, why: `声明的目标 ${icRefs[0]} 不在板上` });
        continue;
      }
      // 目标脚不是"第一个匹配的电源脚"，而是**所有**该网络的脚：
      // U3 的 3V3 有 7/9/24/36/48 五个，而 C_MCU1/C_MCU2 两颗都要贴它。
      // 只认第一个的话，第二颗一定被第一颗占位（实测就是这么失败的）。
      const matchTargets = [];
      for (const p of ic.pins) {
        let n = '';
        try { n = String(p.getState_Net() || ''); } catch (e) {}
        if (n !== vnet) continue;
        const b = edgeBoxOf(p);
        if (b) matchTargets.push(b);
      }
      if (!matchTargets.length) {
        rep.skipped.push({ ref: c.ref, why: `${ic.ref} 上没有 ${vnet} 网络的焊盘` });
        continue;
      }

      // 已经达标就别动。挪动有代价（板框变大、可能挤到邻居），能不动就不动；
      // 用**最靠近目标的那颗焊盘**量，不用整颗电容的 bbox——0402 两端焊盘间距 40mil 量级，
      // 拿整体 bbox 去算会把焊盘到焊盘的距离算错，判「已达标」就是误判。
      let curGap = Infinity;
      for (const tb0 of matchTargets) {
        for (const q of c.pins) {
          const qb = edgeBoxOf(q);
          if (qb) curGap = Math.min(curGap, boxToBox(qb, tb0));
        }
      }
      if (curGap >= DECOUPLE_MIN_MIL && curGap <= DECOUPLE_MAX_MIL) {
        rep.placed++;
        rep.already = (rep.already || 0) + 1;
        rep.pairs.push({ cap: c.ref, ic: ic.ref, net: vnet,
          padGapMil: +curGap.toFixed(0), dir: 'keep', moved: false });
        continue;
      }

      const ccx = (c.box.x0 + c.box.x1) / 2, ccy = (c.box.y0 + c.box.y1) / 2;
      const cw = (c.box.x1 - c.box.x0) / 2, ch = (c.box.y1 - c.box.y0) / 2;
      // 间距分档：35mil 是首选，挤不下就往外让，但不越过 2mm 的硬上限。
      // 只给一档时实测 C_IN 四个方向全被占——不是没位置，是没找够。
      const dirs = [
        { dx: 0, dy: -1, dir: 'up' }, { dx: 0, dy: 1, dir: 'down' },
        { dx: -1, dy: 0, dir: 'left' }, { dx: 1, dy: 0, dir: 'right' },
      ];
      const gaps = [DECOUPLE_GAP_MIL, 46, 57, 68, DECOUPLE_MAX_MIL - 10];
      // 不压别的器件：12mil 是丝印/工艺余量，也给布线留一点缝
      const blocker = (b) => {
        for (const o of info) {
          if (o.ref === c.ref || !o.box) continue;
          if (boxHit({ x0: b.x0 - 12, y0: b.y0 - 12, x1: b.x1 + 12, y1: b.y1 + 12 }, o.box)) return o.ref;
        }
        return null;
      };
      // 电源脚按「离电容当前最近」排序：贴最近的那个脚，走线最短
      const scored = matchTargets.map(tb0 => {
        let g = Infinity;
        for (const q of c.pins) {
          const qb = edgeBoxOf(q);
          if (qb) g = Math.min(g, boxToBox(qb, tb0));
        }
        return { tb: tb0, g };
      }).sort((a, b) => a.g - b.g);

      let pick = null;
      for (const st of scored) {
        const tb = st.tb;
        const tx = (tb.x0 + tb.x1) / 2, ty = (tb.y0 + tb.y1) / 2;
        const tw = (tb.x1 - tb.x0) / 2, th = (tb.y1 - tb.y0) / 2;
        for (const g of gaps) {
          for (const dv of dirs) {
            // dv 是「从目标焊盘往外走」的单位向量；用焊盘半尺寸 + 电容半尺寸 + 间距算落点
            const half = (Math.abs(dv.dx) ? tw : th) + (Math.abs(dv.dx) ? cw : ch) + g;
            const cd = { x: tx + dv.dx * half, y: ty + dv.dy * half, dir: dv.dir, gap: g, tb };
            const nb = { x0: cd.x - cw, y0: cd.y - ch, x1: cd.x + cw, y1: cd.y + ch };
            const who = blocker(nb);
            if (who) { (rep.blocked = rep.blocked || []).push({ ref: c.ref, dir: dv.dir, gap: g, by: who }); continue; }
            pick = Object.assign({}, cd, { nb });
            break;
          }
          if (pick) break;
        }
        if (pick) break;   // 这个电源脚放得下就不试下一个
      }
      if (!pick) { rep.skipped.push({ ref: c.ref, why: '所有电源脚 × 四方向 × 五档间距都被别的器件占住' }); continue; }
      const tb = pick.tb;

      // 实测 pad-to-pad（焊盘外沿到电容外沿），不是中心距
      const padGap = pick.dir === 'up' ? (tb.y0 - pick.nb.y1)
        : pick.dir === 'down' ? (pick.nb.y0 - tb.y1)
        : pick.dir === 'left' ? (tb.x0 - pick.nb.x1)
        : (pick.nb.x0 - tb.x1);
      if (padGap > DECOUPLE_MAX_MIL || padGap < DECOUPLE_MIN_MIL) {
        rep.skipped.push({ ref: c.ref,
          why: `落位后 pad-to-pad ${padGap.toFixed(0)}mil 不在 ${DECOUPLE_MIN_MIL}~${DECOUPLE_MAX_MIL} 区间` });
        continue;
      }
      // 有尺寸约束时不许为去耦扩板：用户写了"不超过 35x30"，就不能因为挪电容把框撑出去。
      // 挪到原板框外会让 padBBox 变大 → 板框跟着长（实测 k2 板为挪一颗 C_IN 宽了 1.83mm）。
      if (!allowGrow && originBox) {
        if (pick.nb.x0 < originBox.x0 || pick.nb.x1 > originBox.x1
            || pick.nb.y0 < originBox.y0 || pick.nb.y1 > originBox.y1) {
          rep.skipped.push({ ref: c.ref, why: '落点超出原板框（有尺寸约束，不为去耦扩板）' });
          continue;
        }
      }
      const dx = pick.x - ccx, dy = pick.y - ccy;
      try {
        const a = (typeof c.comp.toAsync === 'function') ? c.comp.toAsync() : c.comp;
        if (typeof a.setState_X !== 'function') {
          rep.skipped.push({ ref: c.ref, why: '对象无 setState_X（只读句柄，无法移动）' });
          continue;
        }
        a.setState_X(c.ax + dx);
        a.setState_Y(c.ay + dy);
        if (typeof a.done === 'function') await a.done();
        // 回读确认：传参不等于生效。挪没挪动以画布上的坐标为准。
        let nx = null, ny = null;
        try {
          const back = peelVal(await eda.pcb_PrimitiveComponent.get(c.pid));
          const one = Array.isArray(back) ? back[0] : back;
          if (one) { nx = one.getState_X(); ny = one.getState_Y(); }
        } catch (e) {}
        const ok = (typeof nx === 'number' && Math.abs(nx - (c.ax + dx)) < 1.0
                 && typeof ny === 'number' && Math.abs(ny - (c.ay + dy)) < 1.0);
        if (!ok) {
          rep.skipped.push({ ref: c.ref, why: `setState 未生效（回读 ${nx},${ny} 期望 ${(c.ax + dx).toFixed(1)},${(c.ay + dy).toFixed(1)}）` });
          continue;
        }
        rep.placed++;
        rep.pairs.push({ cap: c.ref, ic: ic.ref, net: vnet, padGapMil: +padGap.toFixed(0),
                         dir: pick.dir, moved: true });
        rep.moved.push({ ref: c.ref, from: [+Number(c.ax).toFixed(1), +Number(c.ay).toFixed(1)],
                         to: [+Number(nx).toFixed(1), +Number(ny).toFixed(1)] });
        // 挪完必须把**新位置**写回 info —— blocker() 读的是 info 里的 box。
        // 不更新的话，同一轮里后挪的电容会把前一颗刚占的位置当成空的。
        // 实测（2026-12-11 out/ds1_v3）：C_MCU1 与 C_MCU2 都是 U3 的 3V3 去耦，
        // 两颗独立选位，双双落到 [1433.0,-908.7] / [1433.1,-908.7]（差 0.1mil），
        // 0402 完全重合 → DRC `SMD Pad to SMD Pad 0mil (GND↔3V3)`，
        // 连带 8 条 Connection Error，三轮布局全废。板子看着"布通 11/11"，
        // 实际上两颗电容长在同一个坑里。这条更新就是那个缺口的补丁。
        c.box = { x0: c.box.x0 + dx, y0: c.box.y0 + dy,
                  x1: c.box.x1 + dx, y1: c.box.y1 + dy };
        c.ax = c.ax + dx; c.ay = c.ay + dy;
        rep.occupied = (rep.occupied || 0) + 1;
      } catch (e) { rep.skipped.push({ ref: c.ref, why: 'setState 失败: ' + errStr(e) }); }
    }
    // 收尾自检：任意两颗器件的焊盘外沿 bbox 真相交（不加余量）就是物理叠放。
    // 这是最后一道闸，不依赖 blocker 的 12mil 余量设置对不对——
    // 上面那个 box 回写补丁如果哪天被改坏，这里会把叠放如实报出来，而不是让板子静默报废。
    const ov = [];
    for (let i = 0; i < info.length; i++) {
      for (let j = i + 1; j < info.length; j++) {
        const A = info[i], B = info[j];
        if (!A.box || !B.box) continue;
        if (boxHit(A.box, B.box)) ov.push(A.ref + '×' + B.ref);
      }
    }
    if (ov.length) rep.overlaps = ov;
  } catch (e) { rep.err = errStr(e); }
  return rep;
};

// ---- 制造文件导出（正常交付与「失败时的最接近一版」共用）----
// includeProject=false 时不导 .epro2：失败产物只供排查，省一次大文件下载。
const exportMfgTo = async (dirPath, includeProject) => {
  const mfg = {};
  try {
    await eda.pcb_Document.save();
    await sleep(1500);
    const g = peelVal(await eda.pcb_ManufactureData.getGerberFile('gerber', false));
    if (g) {
      const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
        dirPath + '/gerber.zip', g)) || false;
      mfg.gerber = { size: g.size, saved };
    }
    const bom = peelVal(await eda.pcb_ManufactureData.getBomFile('bom', 'xlsx'));
    if (bom) {
      const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
        dirPath + '/bom.xlsx', bom)) || false;
      mfg.bom = { size: bom.size, saved };
    }
    const pnp = peelVal(await eda.pcb_ManufactureData.getPickAndPlaceFile('pnp', 'xlsx', 'mm'));
    if (pnp) {
      const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
        dirPath + '/pnp.xlsx', pnp)) || false;
      mfg.pnp = { size: pnp.size, saved };
    }
    if (includeProject) {
      // .epro2 工程包（最后导出：需「工程管理>下载工程」权限，无权限失败不影响三件套）
      try {
        const epro2 = peelVal(await eda.sys_FileManager.getProjectFileByProjectUuid(
          PROJ, %PROJNAME%, undefined, 'epro2'));
        if (epro2) {
          const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
            dirPath + '/project.epro2', epro2)) || false;
          mfg.epro2 = { size: epro2.size, saved };
        }
      } catch (e) { mfg.epro2Err = errStr(e); }
    }
  } catch (e) { mfg.err = errStr(e); }
  return mfg;
};

// 失败档位择优：DRC 剩余阻断数最少的那一档；并列取先出现的。
// 抽成纯函数便于 tests/check_best_effort.mjs 按锚点截取点验。
const pickBestFailedRec = (recs) => {
  let b = null;
  for (const r of (recs || [])) {
    const n = r && r.meta && r.meta.drcErrors;
    if (typeof n !== 'number') continue;
    if (!b || n < b.meta.drcErrors) b = r;
  }
  return b;
};

const tStart = Date.now();
const rounds = [];
let chosen = null;
let best = null;           // keep-best：全局最好的一轮，不等于最后一轮
let pourRetry = 0;         // 为「地平面缺面」额外重抽的次数
let sizeFallback = null;   // 布通了但超尺寸：留作兜底，别让整块板丢掉
let decouplingOn = true;   // 去耦重定位开关：发现它导致布不通就立刻关掉并留痕
let bestEffortErr = Infinity; // 已导出的「最接近成功」档位的 DRC 剩余错数（只接受更少）

// ---- 轮次择优（keep-best）----
// 借鉴 PCB-Agent-Teams draw-pcb：收敛失败时取最好的一轮，**不取最后一轮**。
// 他们用 (hard_fail, hpwl) 排序；我们的"好"按三个档次：先硬约束（尺寸），
// 再地平面完整度，最后板面积。缺一面铜排在任何面积优势之前——
// 2026-12-09 实测同一份 BOM 两面齐全只有 4/5，一面的板照样 PASS，
// 因为没铜就不会有铜的间距冲突，DRC 兜不住。
// 布线前先记下「板上本来就有的孔」：封装自带的（如 U1 EPAD 上那 4 个散热盘中孔）
// 在任何一轮清铜里都必须保留。快照只能在这里取——一旦开始布线，引擎孔就混进来了。
await snapshotExistingVias();
// 记一份导入态器件坐标：尺寸守门重抽时要把器件搬回这里，否则引擎不给新布局。
// 必须在第一轮布局之前取 —— 那之后器件位置就被引擎改写了。
// 位置刻意放在候选评分函数**之前**：tests/check_keepbest.mjs 会按两个锚点截一段
// 纯函数代码交给 new Function 执行，带 await 的语句落进那段切片会直接语法报错。
// （写这段注释时也不能把锚点原文抄进来 —— 抄一次就会被当成锚点命中，切片从注释中间开始。）
if (SIZE_GATE && SIZE_GATE.mm) {
  layoutBasePos = await snapshotLayoutBase();
  out.layoutBasePos = layoutBasePos ? layoutBasePos.length : 0;
}
const pourMissingOf = (c) => {
  const got = new Set((((c || {}).pour || {}).pouredLayers || [])
    .filter(v => v !== null && v !== undefined).map(Number)).size;
  return Math.max(0, COPPER_LAYERS - got);
};
const candScore = (c) => {
  const a = (c.sizeMm && c.sizeMm[0] && c.sizeMm[1]) ? c.sizeMm[0] * c.sizeMm[1] : 1e9;
  return (c.sizeOk ? 0 : 1e9) + pourMissingOf(c) * 1e6 + a;
};
for (let round = 1; round <= MAX_LAYOUT_ROUNDS; round++) {
  const tRound = Date.now();
  if (round > 1) {
    // 先删旧板框：它按上一轮布局外扩，留着会框住新布局、也可能约束布局引擎
    out.clearedOutlines = (out.clearedOutlines || 0) + (await clearOutlines());
  }
  // 布局 + 尺寸守门：引擎自由摆（不牺牲通过率），外形不合格就重抽，抽出合格的那一次才布线。
  let gate = null;
  let lay, dec = null;
  if (SIZE_GATE && SIZE_GATE.mm) {
    // 去耦挪动跟着抽签一起做（见 layoutWithSizeGate 的注释：量尺寸必须发生在挪动之后）
    gate = await layoutWithSizeGate(decouplingOn);
    lay = gate.lay;
    dec = gate.dec || null;
    (out.sizeGate = out.sizeGate || []).push({
      round, target: SIZE_GATE.mm, tolPct: SIZE_GATE.tolPct,
      // 转置是否开放、以及目标本身多"方"。落盘这两个数才能回答
      // "这次命中是正着命中的，还是靠转置放过的"。
      swapMinAspectPct: (function () {
        // 同 swapAllowed 的空值坑：Number(null)=0 会把"没配阈值"记成"阈值 0%"
        const v = SIZE_GATE.swapMinAspectPct;
        if (v === null || v === undefined || v === '') return 2.0;
        return Number.isFinite(Number(v)) ? Number(v) : 2.0;
      })(),
      targetAspectPct: Math.round(Math.abs(Number(SIZE_GATE.mm[0]) - Number(SIZE_GATE.mm[1]))
        / Math.max(Number(SIZE_GATE.mm[0]), Number(SIZE_GATE.mm[1])) * 10000) / 100,
      source: SIZE_GATE.source || null, run: SIZE_GATE.run || null,
      // 锚点类型：median / nominal / nominal-fallback。目标 33.13×32.89 与基线里
      // 某一跑的 33.13×33.26 不是同一个数，不落盘就没法解释"目标怎么来的"。
      basis: SIZE_GATE.basis || null,
      n: SIZE_GATE.n || null,
      hit: gate.hit, chosen: gate.chosen || null, fatal: !!gate.fatal, tries: gate.tries });
  } else {
    lay = await doAutoLayout();
  }
  if (lay.state !== 'completed') {
    rounds.push({ round, layout: lay, sizeGate: gate ? gate.tries : null,
      error: (gate && gate.fatal ? '自动布局未完成：' + lay.state
                                 : '尺寸守门内没有可用的布局') + '（' + (lay.err || '') + '）',
      ms: Date.now() - tRound });
    break;   // 布局跑不动，换轮没意义
  }
  // 去耦重定位必须在板框之前：挪完焊盘位置变了，框要按挪完的算，
  // 否则会框出一个装不下电容的板（或者白留一圈边）。
  // 守门模式下已经在抽签循环里挪过了，这里只负责记账，**不能挪第二次**。
  if (dec) {
    dec.round = round;
    (out.decoupling = out.decoupling || []).push(dec);
  } else if (decouplingOn) {
    // 布局任务报 completed 不等于锚点坐标已结算。读旧坐标会把电容"挪到旧位置上再加偏移"，
    // 结果是乱跑且不报错——所以先给画布一点时间。
    await sleep(400);
    dec = await placeDecouplingCaps();
    dec.round = round;
    (out.decoupling = out.decoupling || []).push(dec);
    if (dec.placed > 0) await sleep(500);   // 等画布结算，免得后面 padBBox 读到挪之前的坐标
  }
  bbox = await boardBBox();
  const ol = await drawOutline(bbox);
  if (!ol.ok) {
    rounds.push({ round, layout: lay, bbox, error: '板框绘制失败', ms: Date.now() - tRound });
    break;
  }
  rect = ol.rect;
  // 板框落定后立刻以 DRC 为准复核一次「板框 ↔ 槽/开槽区」：这类错是全局性的
  // （7 档全有），必须在档位循环之前解决，换线宽不可能绕过。
  const guard = await ensureOutlineClearOfSlots();
  out.outlineGuard = out.outlineGuard || [];
  out.outlineGuard.push({ round, tries: guard.tries, push: guard.push,
    hits: guard.hits, rect: guard.rect, err: guard.err || null,
    // 板框这一关是否真被 DRC 复核过。false = 检查器没跑起来，此时
    // 「0 次外扩」只代表没复核、不代表板框已合规 —— 两者必须能分开读。
    verified: guard.verified !== false,
    blocked: guard.blocked || null });
  if (guard.tries) {
    rect = guard.rect;
    bbox = { ...bbox, x0: rect[0] + OUTLINE_MARGIN_MIL, y0: rect[1] + OUTLINE_MARGIN_MIL,
             x1: rect[2] - OUTLINE_MARGIN_MIL, y1: rect[3] - OUTLINE_MARGIN_MIL };
  }
  const bodyClear = bodyClearanceOf(bbox, rect);
  lastBodyClear = bodyClear;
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
  const sizeMmNum = [Number(sizeMm[0]), Number(sizeMm[1])];
  const sizeOk = sizeFits(sizeMmNum);
  const fingerprint = await layoutFingerprint();
  const attempts = [];
  let repourFail = null;     // 「只剩叠孔→重布」这条补救路径的失败留痕
  let roundChosen = null;
  const attemptRecs = [];
  for (const pf of profilesForRound(round)) {
    // 每一档都从干净板开始：清铜 → （可选）预布逃逸段 → 交引擎接续。
    // keep 模式配合手动清铜，等价于原来的 remove，但多出了「保留预布段」这个能力。
    const cleared = await clearCopper();
    const esc = pf.withEscape
      ? await preRouteEscapes(pf)
      : { made: 0, skipped: 0, pinched: 0 };
    const r = await routeOnce(pf);
    if (!r.routing || r.routing.state !== 'completed') {
      attempts.push({ profile: pf.name, error: r.err || 'routing 未完成',
        cleared, escape: { made: esc.made, skipped: esc.skipped } });
      continue;
    }
    let pour = await pourOnce();
    let d = await drcOnce();
    // 检查器没跑起来：往下每一步（改孔网 / 叠孔重布 / 覆铜回滚 / 改板框）都要读 DRC 报文，
    // 没有报文就无从下手。硬走一遍的后果不是"多花时间"，而是把「没检查」演成
    // 「检查过但没过」——后者会被当成板子有毛病，去查一堆根本不存在的冲突。
    // 环境问题跨档位恒在，所以跳出本轮并置 envBlocked，让外层也停。
    if (isBlocked(d)) {
      const why = drcBlockedReason(d);
      attempts.push({ profile: pf.name, power: pf.power, powerNeck: pf.powerNeck,
        signal: pf.signal, signalNeck: pf.signalNeck,
        routed: r.routing.done + '/' + r.routing.total,
        errCount: null, drcErrors: null,      // null 而非 0：没验过的档位不参与最优评选
        cleared, escape: { made: esc.made, skipped: esc.skipped },
        drcBlocked: why, drc: null });
      envBlocked = why;
      await removePours();
      break;
    }
    // 顺着 DRC 的图元 id 修「无网络过孔压在焊盘上」：这个位置不依赖 getAll 能否看到封装内过孔。
    // 修完必须重查——改的是文档，不重查等于没验。
    const viaFix = await fixViaPadNetErrors(d);
    if (viaFix.assigned > 0) { await sleep(600); d = await drcOnce(); }
    // 叠孔：与线宽无关，却会让整个标准线宽档落选（见 4.7b 的实测）。
    // 放在 viaFix 之后：给过孔赋网络可能改变孔与孔的判定前提，先修完再动叠孔。
    const stackFix = await fixStackedVias(d);
    if (stackFix.removed > 0) { await sleep(600); d = await drcOnce(); }
    // 只剩「同坐标叠孔」时：清铜重布这一档，而不是删孔。
    // 依据（2026-12-11/12 实测）：叠孔是引擎的**随机产物**，同一布局、同一 engineConfig
    //   out/ds1_v4 第 1 次跑出 1 条 `Hole to Hole 0mil (GND e13 ↔ GND e14e37)`；
    //   out/ds1_v3 同一布局重跑 3 次一次都没有；`viaInPadMin:9999`（禁盘中孔）对它毫无影响
    //   （过孔数仍 22、错仍 11，只是 id 变了）。
    //   而删孔这条路已被否决：带后缀的长 id 是封装内 via-in-pad，删掉会让 DRC 1→7 条、
    //   工程直接报废（2026-12-10，见 4.7b 注释）。重布不删任何封装内部件，安全。
    let repoured = 0;
    while (!isClean(d) && onlyStackedVias(d) && repoured < STACK_REPOUR_MAX) {
      repoured++;
      await clearCopper();
      const esc2 = pf.withEscape ? await preRouteEscapes(pf) : { made: 0, skipped: 0 };
      const r2 = await routeOnce(pf);
      if (!r2.routing || r2.routing.state !== 'completed') {
        (repourFail = repourFail || []).push({ profile: pf.name, round: repoured, why: '重布未完成' });
        break;
      }
      pour = await pourOnce();
      d = await drcOnce();
      // 新打的孔可能又是「无网络过孔压焊盘」，同一个修法再走一遍
      const vf2 = await fixViaPadNetErrors(d);
      if (vf2.assigned > 0) { await sleep(600); d = await drcOnce(); }
    }
    if (repoured) out.repouredForStack = (out.repouredForStack || 0) + repoured;

    let dBefore = null;
    let repaired = null;
    if (!isClean(d) && pour.pouredCount > 0 && isPourArtifactOnly(d)) {
      // 只剩「铜皮盖住无网络过孔」：先修（清孔 + 重灌），修不好再走回滚。
      // 顺序很重要——直接回滚会让成品永久失去 GND 铜皮，而这一类的成因与走线质量无关。
      repaired = await repairPour();
      if (repaired.ok) { pour = repaired.pour; d = repaired.drc; }
    }
    if (!isClean(d) && pour.pouredCount > 0) {
      // 删覆铜重查之前，先留一份「有覆铜时」的快照。
      // 没有它会有两个盲区（2026-12-08 实测）：① 分不清某个错是覆铜避让造成的、还是走线本身违规；
      // ② 更糟——删掉覆铜后 GND 焊盘立刻变成「未连接」，而覆铜在时它们本是连通的，
      //    于是真因（比如只剩 2 个 VBUS 焊盘没连）被一堆假的 GND 连接错误盖住。
      dBefore = d;
      pour.remainingPoured = await removePours();
      pour.rolled_back = true;
      // 铜被删了，pouredLayers 就不能再当「现有面数」用——留着会让 CLI 报出
      // 「2/2 面」而板上其实一片铜都没有。曾经铺过的另存一栏留档。
      pour.rolledBackLayers = (pour.pouredLayers || []).slice();
      pour.pouredLayers = [];
      pour.pouredCount = 0;
      d = await drcOnce();
    }
    const errCount = (Array.isArray(d) ? d : []).reduce((a, g) => a + (g.count || 0), 0);
    const errBefore = (Array.isArray(dBefore) ? dBefore : []).reduce((a, g) => a + (g.count || 0), 0);
    attempts.push({ profile: pf.name, power: pf.power, powerNeck: pf.powerNeck,
      signal: pf.signal, signalNeck: pf.signalNeck,
      routed: r.routing.done + '/' + r.routing.total,
      errCount: errCount,           // 这一档收尾时的 DRC 叶子数：摘要里要报它，不是只报 routed
      cleared, escape: { made: esc.made, skipped: esc.skipped },
      drcInherent: (Array.isArray(d) ? d.reduce((a, g) => a + (g.inherent || 0), 0) : null),
      drcInherentWhy: (Array.isArray(d) ? (function () {
        const m = {};
        for (const g of d) for (const k of Object.keys(g.inherentWhy || {})) m[k] = (m[k] || 0) + g.inherentWhy[k];
        return Object.keys(m).length ? m : null;
      })() : null),
      viaFix: viaFix || null,       // 按 DRC 图元 id 修「无网络过孔压焊盘」的结果
      stackFix: stackFix || null,   // 叠孔（Hole to Hole 0mil）删重复孔的结果
      // 「只剩叠孔→重布」补了几次、成没成：这条补救路径也必须留下证据，
      // 否则下次看到 std-grid 突然通过，说不清是布局变好了还是重抽碰上了。
      repoured: repoured || 0,
      repourFail: repourFail || null,
      // 这一档交付时的线宽分布：档位赢不赢，最后要看它把线布成了什么样
      widthGrid: r.widthGrid || null,
      pourRepair: repaired ? {
        ok: repaired.ok,
        tries: (repaired.tries || []).map(t => ({
          attempt: t.attempt,
          netlessFound: (t.purge || {}).found,
          netlessRemoved: (t.purge || {}).removed,
          purgeRounds: (t.purge || {}).rounds,
          clearedPours: t.clearedPours,
          poured: (t.pour || {}).pouredCount,
          errs: (Array.isArray(t.drc) ? t.drc : []).reduce((a, g) => a + (g.count || 0), 0),
        })),
        rounds: (repaired.tries || []).map(t => (t.purge || {}).rounds || []),
      } : null,
      rolled_back: pour.rolled_back, drcErrors: errCount, drc: d,
      drcErrorsBeforeRollback: pour.rolled_back ? errBefore : null,
      drcBeforeRollback: dBefore });
    attemptRecs.push({ pf: pf, meta: attempts[attempts.length - 1] });
    if (isClean(d)) { roundChosen = { pf, r, pour, drc: d,
      pourRepaired: !!(repaired && repaired.ok), sizeMm: sizeMmNum, sizeOk }; break; }
    await removePours();   // 这一档过不了：清场，下一档推倒重布
    if (Date.now() - tStart > TOTAL_BUDGET_MS) break;
  }
  const nums = attempts.map(errRank);
  rounds.push({ round, sizeMm, fingerprint, pads: bbox ? bbox.pads : null,
    sizeGateHit: gate ? gate.hit : null,
    sizeGateTries: gate ? (gate.tries || []).length : null,
    keepouts: keepouts.filter(k => k.ok).length, attempts,
    slotCount: slotGeom.slots.length, trappedPads: trappedPads.length,
    escapeBlocked: escapeBlocked.length,
    bodyClearMil: bodyClear,                 // 器件本体到板边的最小距离（几何，非 DRC）
    bodiesSkipped: (bbox && bbox.skipped ? bbox.skipped.length : 0),
    outlineGuardTries: guard.tries,
    // 本轮 DRC 根本没跑起来 → 这块板没被判定。这不能记成 FAILED：
    // FAILED 的意思是"验过了，有毛病"（去修板）；UNVERIFIED 是"没验"（去修环境）。
    // 两者混成一个词，就会出现 v7 那种局面——blockers 空、drcErrors 0、却报失败，
    // 然后人去查一堆根本不存在的冲突。
    verdict: roundChosen ? (sizeOk ? 'PASS' : 'SIZE_EXCEEDED')
      : (envBlocked ? 'UNVERIFIED' : 'FAILED'),
    drcBlocked: envBlocked || null,
    sizeOk, sizeLimitMm: MAX_SIZE_MM,
    bestErrors: nums.length ? Math.min.apply(null, nums) : null,
    ms: Date.now() - tRound });
  // 禁布区只为布线服务：交付工程里不留（删掉不影响已成立的间距结论，DRC 自己会查槽）
  const keepoutRemoved = await removeKeepouts(keepouts);
  if (keepoutRemoved) out.keepoutsRemoved = (out.keepoutsRemoved || 0) + keepoutRemoved;
  if (roundChosen) {
    roundChosen.round = round;
    roundChosen.layState = lay.state;        // 布局任务状态：CLI 摘要要显示，别报 None
    roundChosen.layProgress = lay.progress;
    roundChosen.pourMissing = pourMissingOf(roundChosen);
    roundChosen.score = candScore(roundChosen);
    // 回填到本轮摘要：每轮各铺了哪几面，是判断「缺面是随机还是系统性」的唯一凭据
    const rr = rounds[rounds.length - 1];
    if (rr && rr.round === round) {
      rr.pourLayers = (roundChosen.pour.pouredLayers || []).slice();
      rr.pourMissing = roundChosen.pourMissing;
      rr.score = roundChosen.score;
    }
    if (!best || roundChosen.score < best.score) best = roundChosen;
    // 尺寸达标 + 地平面齐全：这一轮没有可挑的，收工（保持原有的快速收敛）
    if (roundChosen.sizeOk && roundChosen.pourMissing === 0) { chosen = best; break; }
    // 尺寸达标但缺面：给一次额外机会。缺面是布局/布线碎片导致的，不能靠调参修，
    // 只能换一种摆放去博——但只博一次，系统性的单面缺失多抽也拿不到，别把时间烧光。
    if (roundChosen.sizeOk && roundChosen.pourMissing > 0) {
      if (pourRetry >= POUR_RETRY_MAX) { chosen = best; break; }
      pourRetry++;
      out.pourRetryUsed = pourRetry;
    }
    if (!roundChosen.sizeOk && !sizeFallback) sizeFallback = roundChosen;
  }
  // 去耦重定位的代价检查：挪完布不通 → 下一轮起停用（保护布通率）。
  // 注意别把"同时发生"当因果：每轮的布局是随机重抽的，这一轮失败也可能是布局本身坏。
  // 真因果要「同一布局、挪 / 不挪各布一次」的 A/B，成本翻倍，目前没做——
  // 所以措辞只说事实（本轮挪了几颗、没布通、已停用），不写结论。
  if (!roundChosen && decouplingOn && dec && dec.placed > 0) {
    decouplingOn = false;
    out.decouplingDisabled = `第 ${round} 轮挪了 ${dec.placed} 颗去耦电容后布线未通过，`
      + `后续轮次停用重定位。注意：这一轮换了布局，失败不一定是重定位造成的；`
      + `要判定因果需同一布局下挪/不挪各布一次（A/B），目前未做。`;
  }
  // 失败也出产物：本轮全档未过 DRC 时，把「本轮剩余错最少」的一档重放出来，
  // 导出 Gerber/BOM/坐标到 manufacturing/best_effort/（只在此前没有更少错的版本时导出）。
  // 供排查与演示失败链路使用；交付结论仍是 FAILED，不得当可下单文件。
  if (!roundChosen && !envBlocked) {
    const bestRec = pickBestFailedRec(attemptRecs);
    if (bestRec && bestRec.meta.drcErrors < bestEffortErr) {
      let replayErr = null;
      try {
        await clearCopper();
        if (bestRec.pf.withEscape) await preRouteEscapes(bestRec.pf);
        const rr = await routeOnce(bestRec.pf);
        if (!rr.routing || rr.routing.state !== 'completed') replayErr = '重放该档布线未完成';
      } catch (e) { replayErr = errStr(e); }
      const beMfg = await exportMfgTo(MFG_DIR + '/best_effort', false);
      const savedN = ['gerber', 'bom', 'pnp']
        .filter(k => beMfg[k] && beMfg[k].saved).length;
      bestEffortErr = bestRec.meta.drcErrors;
      out.bestEffort = {
        available: savedN > 0,
        round: round, profile: bestRec.pf.name,
        errCount: bestRec.meta.drcErrors,
        routed: bestRec.meta.routed,
        sizeMm: sizeMm,
        rolledBack: !!bestRec.meta.rolled_back,
        replayError: replayErr,
        dir: 'best_effort', fileCount: savedN, mfg: beMfg,
        note: '失败时 DRC 剩余阻断最少的一档，已重放并导出；仅供参考排查，不可下单',
      };
    }
  }
  // 检查器没跑起来是环境性的：换布局再抽一轮也还是同一堵墙，别再烧 3 分钟。
  if (envBlocked) break;
  if (Date.now() - tStart > TOTAL_BUDGET_MS) { out.budgetExceeded = true; break; }
}
// 抽了所有轮都没抽到尺寸达标的布局：用"能布通"的那次交差，但如实标记超尺寸。
// 宁可交付一块超尺寸的可用板，也不要交付一块尺寸达标但布不通的板。
// 抽完所有轮：取全局最好的一轮，而不是最后一轮。
// 原逻辑是「第一个布通且尺寸达标的就 break」，等于把运气当结果；
// 现在即便中途通过了，只要缺面还会再抽，最后统一按 score 择优。
if (!chosen) {
  if (best) {
    chosen = best;
    out.bestRound = best.round;
    if (!best.sizeOk) out.sizeFallbackUsed = true;
  } else if (sizeFallback) {
    chosen = sizeFallback;
    out.sizeFallbackUsed = true;
  }
}

out.bbox = bbox;
out.escapeStubs = lastEscapeReport;         // 预布逃逸段（网络/起止/线宽）：DRC 干净与否先看这里
out.slotHazards = slotHazards;              // 旧路：带 SLOT 孔的焊盘（pad 号 + 宽高）
out.slotHazardsPadHole = slotHazards.length;
out.slotGeom = slotGeom;                    // 新路：封装源码 layerId=12 的 FILL + 刚体拟合
out.slotTrappedPads = trappedPads;          // 中心到槽边 <12mil 的焊盘：直出必穿槽，布线前就能算出来
out.slotEscapeBlocked = escapeBlocked;      // 朝板内直出 200mil 内撞槽的焊盘（真正会失败的那批）
out.padsDump = padsDump;                    // 有网络焊盘的坐标表：设计「绕槽预布线」时要的那份数据
out.outline = { ok: !!rect, rect,
  sizeMm: rect ? [((rect[2] - rect[0]) * 0.0254).toFixed(2),
                   ((rect[3] - rect[1]) * 0.0254).toFixed(2)] : null,
  marginMil: OUTLINE_MARGIN_MIL, bodies: (bbox && bbox.bodies) || [],
  bodyClearMil: lastBodyClear, bodiesSkipped: (bbox && bbox.skipped) || [] };
out.outlineGuard = out.outlineGuard || [];
out.layoutRounds = rounds;
// 每轮摘要：板框尺寸 + 布局指纹 + 结论，用来证明"重试确实换了布局"而不是同一布局跑三遍
out.layoutAttempts = rounds.map(r => ({ round: r.round, sizeMm: r.sizeMm,
  fingerprint: r.fingerprint, slotCount: r.slotCount, trappedPads: r.trappedPads,
  escapeBlocked: r.escapeBlocked, pourLayers: r.pourLayers || null,
  bodyClearMil: r.bodyClearMil, bodiesSkipped: r.bodiesSkipped,
  outlineGuardTries: r.outlineGuardTries,
  pourMissing: (r.pourMissing === undefined ? null : r.pourMissing),
  verdict: r.verdict, bestErrors: r.bestErrors, ms: r.ms }));
// 兼容旧字段：按轮次展平的阶梯明细（放最后一轮）
out.widthAttempts = rounds.length ? (rounds[rounds.length - 1].attempts || []) : [];

if (!chosen) {
  // 全部档位都因「检查器没跑起来」退出：这块板**从未被 DRC 判定过**。
  // 必须与「板子有冲突」分开出口。否则下游会拿一份空 blockers 当证据，
  // 去查一堆不存在的冲突，而真因在环境（窗口在后台 / 会话未就绪）。
  // 这正是 easyeda-agent 把 blocked 单列为第三态的理由：报错指向 health，而不是指向电路。
  if (envBlocked) {
    out.drcBlockers = [];
    out.drcBlockersWithPour = [];
    out.drcBlocked = envBlocked;
    out.drcVerified = false;   // 显式标记：这块板没被验过，任何下游别拿它当结论
    out.error = 'DRC 检查器没有跑起来，这块板未被判定（不是"板子有冲突"）：' + envBlocked
      + '。已尝试的档位：'
      + (rounds.length ? (rounds[rounds.length - 1].attempts || []).map(a => a.profile).join('、') : '无')
      + '。处置：把 EDA 编辑器窗口切到前台（后台/被遮挡时重画布计算不会完成）后单独重跑一次；'
      + '**不要连续重试** —— 官方约束是循环重试会在 webview 堆积任务、越试越糟。';
    return out;
  }
  // 走到这里说明 DRC 确实跑过（blockers 是从真实报文里提出来的），只是没过。
  // 「验过但有错」= FAILED，这和「没验」是两回事，必须显式标出来。
  out.drcVerified = true;
  out.drcBlocked = null;
  out.forcedFailForTest = !!DEV_FORCE_DRC_FAIL;
  if (!out.bestEffort) {
    out.bestEffort = { available: false, dir: 'best_effort', fileCount: 0,
      reason: '所有轮次都没有完成布线的档位，无可导出的板图（诊断见 drcBlockers/layoutAttempts）' };
  }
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
  // 摘要只报"每档跑到什么程度、剩几条错"，不再塞整段 JSON。
  // 原写法 `JSON.stringify(out.widthAttempts).slice(0, 240)` 实测把 JSON 截在半句
  // （断在 viaFix.items 的 padId 中间），读的人既拼不出含义、也看不到真正的冲突对象。
  // 定位线索本来就在 drcBlockers 里，让它完整落盘比在 error 里塞一半更有用。
  const attemptBrief = (rounds.length ? (rounds[rounds.length - 1].attempts || []) : [])
    .map(a => a.profile + ' ' + (a.routed || '?') + '条'
      + (a.drcBlocked ? '/未判定' : (a.errCount != null ? ('/剩错' + a.errCount) : ''))
      + (a.viaFix && a.viaFix.assigned ? ('/改孔网' + a.viaFix.assigned) : ''))
    .join('、');
  out.error = '重试 ' + rounds.length + ' 轮布局（板框 ' + sizes + ' mm）× 线宽阶梯仍未通过 DRC'
    + (out.budgetExceeded ? '（已到时间预算上限，停止重试）' : '')
    + '：最后一轮各档 → ' + (attemptBrief || '无档位记录')
    + '；冲突共 ' + blockers.length + ' 条，逐条明细见 drcBlockers（已落盘 pcb_drc_blockers）'
    + hint;
  return out;
}

// 报告里的「用了哪一轮」必须是真正交付的那一轮。
// 原写法取 rounds[rounds.length-1]（最后一轮），一旦择优选中中间轮就会报错轮次，
// 连带的 fingerprint 也是别人的——排查时会拿错布局去比对。
const chosenRound = rounds.find(r => r.round === chosen.round) || rounds[rounds.length - 1];
out.layout = { round: chosenRound.round, sizeMm: chosenRound.sizeMm,
  fingerprint: chosenRound.fingerprint, retries: rounds.length - 1,
  bestRound: best ? best.round : chosenRound.round,
  // CLI 摘要读这两个字段。改了 layout 的结构却漏掉它们，界面上就变成「布局 None/None%」
  // ——照样 PASS，只是摘要里少一行，很容易被忽略。
  state: (chosen && chosen.layState) || (chosenRound && chosenRound.layout ? chosenRound.layout.state : null),
  progress: (chosen && chosen.layProgress != null) ? chosen.layProgress
    : (chosenRound && chosenRound.layout ? chosenRound.layout.progress : null),
  pourMissing: pourMissingOf(chosen) };
out.widthClasses = { profile: chosen.pf.name, railNets, sigNets, gndNets,
  classes: chosen.r.classes
    ? chosen.r.classes.map(c => ({ name: c.name, widths: c.widths || null,
        width: c.width, neck: c.neck, count: c.nets.length }))
    : null,
  note: chosen.pf.engineDefault ? '兜底档：未做线宽分级，按引擎默认线宽布线' : null };
out.routing = chosen.r.routing;
out.widthVerify = chosen.r.widthVerify;
// 吸附验收：全板线宽的长度加权分布 + 偏离标准档的占比。
// 这是"线宽分级到底有没有生效"的唯一硬证据——参数与 classes 都只是输入。
out.widthGrid = chosen.r.widthGrid;
out.pour = chosen.pour;
out.pourAnchorLog = POUR_ANCHOR_LOG;   // 锚点检查流水：每轮/每档是否补了缝合孔、补在哪
out.pourRepaired = !!chosen.pourRepaired;   // true = 覆铜靠"清无网络过孔 + 重灌"救回来的
// 结构约束核对：需求里没写上限就是 null（不假装达标）
out.sizeLimit = MAX_SIZE_MM ? {
  limitMm: MAX_SIZE_MM,
  actualMm: chosen.sizeMm || null,
  ok: !!chosen.sizeOk,
  fallbackUsed: !!out.sizeFallbackUsed,
} : null;
out.drc = chosen.drc;
// 能走到这里就说明 isClean(d) 为真 —— 而 isClean 只对数组成立，
// 也就是 DRC 检查器确实跑过并给出了结果。这个标记用来把「验过」和「没验过」分开。
out.drcVerified = true;
out.drcBlocked = null;
// 固有项必须跟着结论一起走：这不是「错」，但也绝不能被悄悄抹掉。
// 交付板上能看到的 0mil 只有两类——盘中孔到自己的焊盘、同网铜相触，
// 两者都在这里明码列出，验收时可以逐条复核。
out.drcInherent = drcInherentCount(chosen.drc);
out.drcInherentWhy = (function () {
  const m = {};
  for (const g of chosen.drc) for (const k of Object.keys(g.inherentWhy || {})) m[k] = (m[k] || 0) + g.inherentWhy[k];
  return Object.keys(m).length ? m : null;
})();
out.clearedFirst = null;
// 去耦数据必须**绑定到交付的那一轮**。实测（out/decouple_v3）：第 1 轮挪了 2 颗但布线失败，
// 第 2 轮停用重定位后布通并交付——若直接报 out.decoupling 最后一项，
// 等于告诉用户"已挪到 IC 旁"，而交付的板上其实没挪。这类"报数不是交付物"的坑
// 在丝印 0/19、覆铜 2/2 上都踩过，这里一次做对。
out.decouplingChosen = (out.decoupling || []).find(d => d.round === chosen.round) || null;
out.decouplingRound = chosen.round;

// ---- 8.5) 丝印（只建一次）+ 丝印后 DRC 复查 ----
// 原流程是"先丝印后 DRC"，丝印是参与检查的。本轮把丝印挪到选定之后，所以补一次复查：
// 只为留证据（丝印层实测从不产生间距错误），真有问题如实记录，不阻断交付。
out.silk = await drawSilk(rect);
try {
  const d2 = await drcOnce();
  const n = (Array.isArray(d2) ? d2 : []).reduce((a, g) => a + (g.count || 0), 0);
  out.drcAfterSilk = { errors: n, detail: n ? d2 : null };
} catch (e) { out.drcAfterSilkErr = errStr(e); }

// ---- 8.6) 交付前记一次「无网络过孔」清单（只记录，不删）----
// 原来这里会把这批孔删掉，理由是"多余钻孔、没有电气作用"。这个理由是错的：
// 它们是 Type-C 连接器的**机械定位孔**——没有电气作用，但有机械作用，删了连接器装不上。
// 现在只把清单落进报告，供人工判断是否真有布线垃圾孔。
try {
  const fp = await inspectNetlessVias(1, false);
  out.finalNetlessPurge = fp;
} catch (e) { out.finalPurgeErr = errStr(e); }

// ---- 9) 制造三件套落盘（Gerber / BOM / 贴片坐标）----
out.mfg = await exportMfgTo(MFG_DIR, true);
if (out.mfg && out.mfg.err) out.mfgErr = out.mfg.err;

return out;

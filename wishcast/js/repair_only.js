const CFG = %CONFIG%;

const out = { steps: [], stage: 'openProject' };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);

// 需要 router 的 flagKindOf / rotOf 来决定"用符号还是用标签"命名
%ROUTER%

%REPAIR%

const pid = CFG.projectId;
const PW = (CFG.page && CFG.page.w) || 1169;
const PH = (CFG.page && CFG.page.h) || 826;

// 打开工程：刚起来的会话里第一次 openProject 常返回 false，必须重试
let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(pid); } catch (e) { out.openErr = errStr(e); }
  for (let i = 0; i < 10; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
  if (!opened) await sleep(1500);
}
out.ready = opened;
if (!opened) { out.error = '工程打不开（openProject/waitForReady 都没成功）'; return out; }

let schList = [];
for (let i = 0; i < 20; i++) {
  try {
    const si = await eda.dmt_Schematic.getAllSchematicsInfo();
    if (si && si.length && si[0].page && si[0].page[0]) { schList = si; break; }
  } catch (e) { out.schErr = errStr(e); }
  await sleep(800);
}
if (!schList.length) { out.error = '工程里没有原理图图页'; return out; }
const sch0 = schList[0], page0 = sch0.page[0];
out.schematicName = sch0.name;
out.pageName = page0.name;
try {
  const tree = await eda.dmt_EditorControl.getSplitScreenTree();
  await eda.dmt_EditorControl.openDocument(page0.uuid, tree && tree.id);
  await eda.dmt_EditorControl.waitForDocumentReady(page0.uuid, 25000);
} catch (e) { out.docErr = errStr(e); }
await sleep(1200);
const base = { projectId: pid, schematicName: sch0.name, pageName: page0.name };

// 增量改版专用步骤（替换变化元件）。普通修复链路此处为空。
%STEP0%

// ---- 1) 读网表：位号 -> {引脚号: {名, 网}} ----
out.stage = 'readNetlist';
let byDesig = {};
try {
  const nlRaw = peelVal(await eda.sch_Netlist.getNetlist('JLCEDA'));
  const nl = typeof nlRaw === 'string' ? JSON.parse(nlRaw) : nlRaw;
  const comps = (nl && nl.components) || {};
  for (const k in comps) {
    const c = comps[k] || {};
    const dg = (c.props && c.props.Designator) || null;
    if (!dg) continue;
    const m = {};
    const pm = c.pinInfoMap || {};
    for (const pn in pm) m[String(pn)] = { name: (pm[pn] || {}).name || '', net: (pm[pn] || {}).net || '' };
    byDesig[dg] = m;
  }
  out.designators = Object.keys(byDesig).sort();
} catch (e) { out.error = '读网表失败：' + errStr(e); return out; }

// ---- 2) 规则 -> 引脚号（位号已固定成设计位号，所以 ref 直接就是 designator）----
out.stage = 'mapRules';
const NORM = (s) => String(s || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
const ruleNet = {};
const pinNetList = [];
const missed = [];
for (const r of (CFG.netRules || [])) {
  const dg = r.ref;
  const info = byDesig[dg];
  if (!info) {
    missed.push({ ref: dg, pin: '', net: r.net, reason: 'device_missing',
                  text: dg + '（工程里没有这个位号）' });
    continue;
  }
  const want = String(r.pinName || '');
  let key = null;
  if (want.charAt(0) === '#') {
    const num = want.slice(1);
    if (info[num]) key = num;
  } else {
    const cands = want.split('|').map((x) => String(x).toUpperCase()).filter(Boolean);
    for (const c of cands) {
      for (const pn in info) {
        if (String(info[pn].name || '').toUpperCase() === c) { key = pn; break; }
      }
      if (key) break;
    }
    if (!key) {
      for (const c of cands) {
        const nc = NORM(c);
        for (const pn in info) {
          const nm = NORM(info[pn].name);
          if (nc && nm && (nm.indexOf(nc) === 0 || nc.indexOf(nm) === 0)) { key = pn; break; }
        }
        if (key) break;
      }
    }
  }
  if (!key) {
    missed.push({ ref: dg, pin: want, net: r.net, reason: 'pin_missing',
                  text: dg + ':' + want + '（引脚名对不上）' });
    continue;
  }
  ruleNet[dg + '.' + key] = r.net;
  pinNetList.push({ ref: dg, pinNumber: String(key), net: r.net });
}
out.netRulesApplied = pinNetList.length;
out.netRulesMissed = missed;

// ---- 3) 读元件几何：每个引脚的绝对坐标 ----
out.stage = 'readGeometry';
const PINS = [];
const compMissing = [];
try {
  const els = peelVal(await eda.sch_Document.getElementsInRegion(Object.assign({}, base, {
    region: { minX: 10, minY: 10, maxX: PW - 10, maxY: PH - 10 },
  })));
  const arr = Array.isArray(els) ? els : ((els && (els.elements || els.items)) || []);
  for (const e of arr) {
    if (!/Component/i.test(String(e.type || e.kind || ''))) continue;
    const id = e.primitiveId || e.id;
    if (!id) continue;
    try {
      const det = peelVal(await eda.sch_SourcePrimitiveComponent.get(
        Object.assign({}, base, { primitiveId: id })));
      if (!det || !Array.isArray(det.pins)) { compMissing.push((e.designator || id) + '（无引脚数据）'); continue; }
      const dg = det.designator || e.designator || null;
      for (const p of det.pins) {
        const k = String(p.pinNumber);
        PINS.push({ ref: dg, pinNumber: k, x: p.x, y: p.y, net: ruleNet[dg + '.' + k] || null });
      }
    } catch (err) { compMissing.push((e.designator || id) + '（' + errStr(err).slice(0, 40) + '）'); }
  }
} catch (e) { out.error = '读元件几何失败：' + errStr(e); return out; }
out.pinCount = PINS.length;
out.compsMissing = compMissing;

// ---- 4) 复核 + 自愈（同一份实现）----
out.stage = 'pinCheck';
const kitRefresh = async () => {
  try { await eda.sch_Document.save(); } catch (e) {}
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
  await sleep(400);
};
const kit2 = WISHCAST_REPAIR.makeKit({
  eda: eda, base: base, cfg: CFG, out: out,
  pinNetList: pinNetList, ruleNet: ruleNet, PINS: PINS,
  desigOf: function (r) { return r; },
  flagAdded: out.flagAdded, labelAdded: out.labelAdded,
  router: WISHCAST_ROUTER, refreshDocs: kitRefresh,
});
let pc = null;
// 规则外引脚审计的落盘裁剪（与生成链路同口径）。这是**明细**不是抽样：名单要逐条
// 分类，裁到 20 会让 42 个空脚里的后 22 个漏算。全板最多 96 个脚，60 够且不占空间。
// 这条审计来自 kit2.check() 的 unruled —— 生成链路与修复链路共用同一份 check()，
// 所以不需要在这里重算，只是把它带出来。
const CUT = 60;
const packAudit = (p) => {
  const u = p && p.unruled;
  if (!u) return null;
  return { allPins: u.total, ruled: u.ruled, unruled: u.unruled,
           wiredCount: u.wired.length, emptyCount: u.empty.length,
           wired: u.wired.slice(0, CUT), empty: u.empty.slice(0, CUT) };
};
try { pc = await kit2.check(); }
catch (e) { out.error = '引脚复核失败：' + errStr(e); pc = null; }
if (pc) {
  out.pinCheck = { total: pc.total, matched: pc.matched, mismatched: pc.mismatched.slice(0, 30),
                   unruled: packAudit(pc) };
  out.pinNets = pc.actual;
  out.steps.push('pinCheck');
  // 自愈范围：普通修复链路修全部错接引脚（%REPAIR_SCOPE% 展开为 pc.items）；
  // 增量改版链路只修受影响网络上的引脚，避免改一颗电阻就把整板重画一遍。
  const repairItems = %REPAIR_SCOPE%;
  if (repairItems.length && CFG.repair !== false) {
    out.stage = 'repair';
    try {
      const rr = await kit2.repair(Object.assign({}, pc, { items: repairItems }), 2);
      out.repair = rr.rep;
      out.pinCheck = { total: rr.pc.total, matched: rr.pc.matched,
                       mismatched: rr.pc.mismatched.slice(0, 30),
                       unruled: packAudit(rr.pc) };
      out.pinNets = rr.pc.actual;
      if (rr.rep.deleted.length || rr.rep.drawn.length) out.steps.push('repair');
    } catch (e) { out.repairErr = errStr(e); }
  }
}

// ---- 5) 落盘 ----
out.stage = 'persist';
try {
  await kitRefresh();
  const pr = peelVal(await eda.sch_SourceDocument.waitForPersistReady(
    { projectId: pid, timeoutMs: 60000 }));
  out.persist = pr && pr.notApplicable ? 'notApplicable' : ((pr && pr.waitedMs) || 0);
  out.steps.push('persist');
} catch (e) { out.persistErr = errStr(e); }

out.stage = 'done';
return out;

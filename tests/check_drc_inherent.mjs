// 「固有项」判据的点验：同网铜相触 / 盘中孔到自身焊盘。
//
// 为什么要有这一层（而不是把 DRC 报错当 0 条）：
//   · 盘中孔到它自己所在的那个焊盘，距离**恒为 0mil**，DRC 会当间距错报出来，
//     而这是设计如此 —— 2026-12-12 实测报文里 `isInSameComponent: true`，
//     且把孔删了会立刻变成 50 条 Connection Error（孔是必需的）。
//   · 同网的走线碰到同网的过孔，是**连上了**，不是间距违规。
// 但也绝不能一句「忽略」了事 —— 判据必须是机械的，且逐条落盘。
// 所以这里钉死三件事：
//   ① 必须带钻孔特征（Via/Hole）才可能豁免，Track↔Track 同网重叠仍算阻断；
//   ② 两侧网络必须都读到且相等，读不到一律不豁免（宁可多跑一档，不假通过）；
//   ③ 阻断数从 count 减，不从 errors 里数 —— errors 只留前 12 条，截断会算漏真错。
import fs from 'node:fs';

const src = fs.readFileSync('wishcast/js/pcb_stage.js', 'utf8');

const a0 = src.indexOf('const NETLESS_TYPES = ');
const a1 = src.indexOf('const netCache = ');
if (a0 < 0 || a1 <= a0) {
  console.error('FAIL: 找不到固有项判据段（NETLESS_TYPES … netCache）');
  process.exit(1);
}
const { NETLESS_TYPES, inherentKindOf } =
  new Function(src.slice(a0, a1) + '; return { NETLESS_TYPES, inherentKindOf };')();

const b0 = src.indexOf('const drcBlocked = ');
const b1 = src.indexOf('const drcBlockedReason = ');
if (b0 < 0 || b1 <= b0) {
  console.error('FAIL: 找不到 blockers 判定段（drcBlocked … drcBlockedReason）');
  process.exit(1);
}
const { gBlockers, isClean, drcState, drcInherentCount } =
  new Function(src.slice(b0, b1)
    + '; return { gBlockers, isClean, drcState, drcInherentCount };')();

// 清铜必须保住封装自带的孔：判据段是 isEngineVia
const c0 = src.indexOf('const ENGINE_VIA_TOL = ');
const c1 = src.indexOf('const snapshotExistingVias = ');
if (c0 < 0 || c1 <= c0) {
  console.error('FAIL: 找不到 isEngineVia 判据段');
  process.exit(1);
}
const ENGINE_RULES_STUB = { via: { d: 23.62, h: 11.81 } };
const { isEngineVia } = new Function(
  'const ENGINE_RULES = ' + JSON.stringify(ENGINE_RULES_STUB) + ';\n'
  + src.slice(c0, c1) + '; return { isEngineVia };')();

let fail = '';
let n = 0;
const eq = (name, got, want) => {
  n++;
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g !== w) fail += `  ✗ ${name}\n     得 ${g}\n     期 ${w}\n`;
};

// ---- ① 豁免只对「带钻孔特征」成立 ----
const err = (o) => Object.assign({
  type1: 'SMD Pad', type2: 'Via', id1: 'p1', id2: 'v1',
  minDistance: '0mil', shouldBe: '>= 6mil', inSame: true,
}, o);

eq('盘中孔：同封装 + 同网 → 固有',
  inherentKindOf(err({}), 'GND', 'GND'), 'via-in-pad 自身间距（同封装）');
eq('走线撞孔：非同封装 + 同网 → 固有',
  inherentKindOf(err({ type1: 'Track', inSame: false }), 'GND', 'GND'), '同网铜相触（连接）');
eq('盘中孔但网络不同 → 不豁免（真错）',
  inherentKindOf(err({}), 'GND', '3V3'), null);
eq('同网但两条走线相撞 → 不豁免（引擎不该这么画）',
  inherentKindOf(err({ type1: 'Track', type2: 'Track' }), 'GND', 'GND'), null);
eq('网络读到 null → 不豁免（读不到就是没验）',
  inherentKindOf(err({}), null, 'GND'), null);
eq('网络读到空串 → 不豁免', inherentKindOf(err({}), '', ''), null);
eq('缺 id2 → 不豁免', inherentKindOf(err({ id2: null }), 'GND', 'GND'), null);
eq('Hole 也是钻孔特征', inherentKindOf(err({ type1: 'Hole', inSame: false }), 'GND', 'GND'),
  '同网铜相触（连接）');
eq('大小写不敏感（typeName 实测给 Track / Via）',
  inherentKindOf(err({ type1: 'track', type2: 'via', inSame: false }), 'GND', 'GND'),
  '同网铜相触（连接）');

// ---- ② blockers 才是判定口径 ----
eq('count=6 但 6 条都是固有项 → 干净', isClean([{ name: 'x', count: 6, blockers: 0 }]), true);
eq('count=6，固有 4，阻断 2 → 脏', isClean([{ name: 'x', count: 6, blockers: 2 }]), false);
eq(' blockers 缺失时退回 count（严）', gBlockers({ name: 'x', count: 3 }), 3);
eq('blockers=0 但 count=4 → 取 0', gBlockers({ count: 4, blockers: 0 }), 0);
eq('clean 态', drcState([{ count: 0, blockers: 0 }]), 'clean');
eq('dirty 态', drcState([{ count: 2, blockers: 2 }]), 'dirty');
eq('blocked 态优先', drcState({ __blocked: 'timeout' }), 'blocked');
eq('固有项计数', drcInherentCount([
  { count: 6, blockers: 0, inherent: 4 }, { count: 2, blockers: 0, inherent: 2 }]), 6);
eq('固有项计数：非数组 → null', drcInherentCount(null), null);
eq('没有 inherent 字段 → 0', drcInherentCount([{ count: 1, blockers: 1 }]), 0);

// ---- ③ 清铜只删引擎孔，封装自带的必须留下 ----
eq('引擎孔 23.6/11.8 → 删', isEngineVia({ dia: 23.6, hole: 11.8 }), true);
eq('引擎孔浮点尾巴 23.62 → 删', isEngineVia({ dia: 23.62, hole: 11.81 }), true);
eq('盘中孔 24/12 → 留', isEngineVia({ dia: 24, hole: 12 }), false);
eq('10/6 的小孔 → 留（不是引擎规格）', isEngineVia({ dia: 10, hole: 6 }), false);
eq('孔径读不到 → 留（宁可留着，不可误删）', isEngineVia({ dia: NaN, hole: NaN }), false);
eq('过孔径对上但钻孔径不对 → 留', isEngineVia({ dia: 23.6, hole: 8 }), false);

console.log(fail ? `\n${fail}\n${n} 项中点验失败` : `\n固有项判据点验通过（${n} 项）`);
if (fail) process.exit(1);

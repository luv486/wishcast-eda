// 轮次择优（keep-best）的点验：函数体从 pcb_stage.js 里按锚点截取，不复制粘贴。
// 复制一份打分逻辑来测等于测了个赝品——主代码改了测试还是绿的。
import fs from 'node:fs';

const src = fs.readFileSync('wishcast/js/pcb_stage.js', 'utf8');
const i0 = src.indexOf('const pourMissingOf');
const i1 = src.indexOf('for (let round = 1;');
if (i0 < 0 || i1 < 0 || i1 <= i0) {
  console.error('FAIL: 找不到 keep-best 段（pourMissingOf / for (let round = 1)）');
  process.exit(1);
}
const seg = src.slice(i0, i1);
const COPPER_LAYERS = 2;
const { pourMissingOf, candScore } = new Function('COPPER_LAYERS', seg + '; return { pourMissingOf, candScore };')(COPPER_LAYERS);

const mk = (name, sizeOk, layers, w, h) => ({
  name, sizeOk, sizeMm: [w, h],
  pour: { pouredLayers: layers },
});

// 四个候选，按"应当的"优先级排列：尺寸达标 > 地平面完整 > 面积小
const A = mk('A 达标+两面', true, [1, 2], 25, 20);        // 500
const B = mk('B 达标+一面', true, [1], 30, 10);           // 300，面积更小但缺面
const C = mk('C 超尺寸+两面', false, [1, 2], 20, 10);      // 200，面积最小但超限
const D = mk('D 超尺寸+一面', false, [1], 18, 9);

let fail = 0;
const eq = (what, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) { fail++; console.log(`  FAIL ${what}: got=${JSON.stringify(got)} want=${JSON.stringify(want)}`); }
  else console.log(`  ok   ${what} = ${JSON.stringify(got)}`);
};

eq('A 缺面数', pourMissingOf(A), 0);
eq('B 缺面数', pourMissingOf(B), 1);
eq('D 缺面数', pourMissingOf(D), 1);
eq('无 pouredLayers 视为全缺', pourMissingOf({ pour: {} }), 2);

const s = [A, B, C, D].map(c => ({ n: c.name, v: candScore(c) }));
console.log('  分数:', s.map(x => `${x.n}=${x.v}`).join(' | '));
// 关键断言：缺一面（B）即便面积小 40%，也必须排在两面齐全（A）之后
eq('B 劣于 A（缺面优先于面积）', candScore(B) > candScore(A), true);
// 超尺寸是硬约束，面积再小也排在所有达标方案之后
eq('C 劣于 B（尺寸优先于缺面）', candScore(C) > candScore(B), true);
eq('D 劣于 C', candScore(D) > candScore(C), true);

// 模拟循环择优：即便最后一轮最差，也要取到最好的那轮
let best = null;
for (const c of [A, B, D]) {
  const cand = { ...c, score: candScore(c) };
  if (!best || cand.score < best.score) best = cand;
}
eq('最后一轮最差时仍取 A', best.name, A.name);

// 顺序反了也一样（不能依赖输入顺序）
best = null;
for (const c of [D, C, B, A]) {
  const cand = { ...c, score: candScore(c) };
  if (!best || cand.score < best.score) best = cand;
}
eq('逆序输入仍取 A', best.name, A.name);

console.log(fail ? `\n${fail} 项失败` : '\nkeep-best 点验通过');
process.exit(fail ? 1 : 0);

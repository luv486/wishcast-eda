// 板框-槽的点验：outlineSlotHits 是「板框要不要外扩」的唯一开关。
// 判错的两种代价都很大：
//   · 该扩不扩 → 7/7 线宽档全栽在同一条（out/ds1_v5 实测），整轮白跑；
//   · 不该扩乱扩 → 板框无故变大，尺寸约束被顶爆。
// 真实样本同 out/ds1_v5/eda_project.json 的 pcb_drc_blockers：
//   obj='Board Outline to Slot Region', minDistance='2.6mil', shouldBe='>= 11.8mil'
import fs from 'node:fs';

const src = fs.readFileSync('wishcast/js/pcb_stage.js', 'utf8');
const i0 = src.indexOf('const OUTLINE_SLOT_CLEAR');
const i1 = src.indexOf('const ensureOutlineClearOfSlots');
if (i0 < 0 || i1 <= i0) {
  console.error('FAIL: 找不到板框-槽判据段（OUTLINE_SLOT_CLEAR / ensureOutlineClearOfSlots）');
  process.exit(1);
}
const { outlineSlotHits, outlinePushOf } = new Function(
  src.slice(i0, i1) + '; return { outlineSlotHits, outlinePushOf };')();

let fail = 0;
const eq = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) { fail++; console.log(`  FAIL ${name}: got ${JSON.stringify(got)} want ${JSON.stringify(want)}`); }
  else console.log(`  ok   ${name}`);
};

// ① 真实样本：2.6 / 11.8 → 需要扩 9.2 + 2 余量 = 11.2mil
const real = [{ name: 'Board Outline to Slot Region', count: 1, errors: [
  { obj: 'Board Outline to Slot Region', minDistance: '2.6mil', shouldBe: '>= 11.8mil' }] }];
eq('真实样本命中 1 条', outlineSlotHits(real).length, 1);
eq('真实样本外扩 11.2mil', outlinePushOf(outlineSlotHits(real)), 11.2);
eq('need 解析成 11.8', outlineSlotHits(real)[0].need, 11.8);
eq('got 解析成 2.6', outlineSlotHits(real)[0].got, 2.6);

// ② 不带单位的数字 / 空格 / 缺字段，都不能变成 NaN 让 push 变 NaN（NaN 会把板框算成 NaN）
eq('无单位数字也认', outlinePushOf(outlineSlotHits([{ name: 'Board Outline to Slot Region', count: 1,
  errors: [{ obj: 'Board Outline', minDistance: 4, shouldBe: 11.8 }] }])), 9.8);
eq('minDistance 缺失按 0 算', outlinePushOf(outlineSlotHits([{ name: 'Board Outline to Slot Region',
  count: 1, errors: [{ obj: 'Board Outline' }] }])), 13.8);
eq('shouldBe 缺失按 11.8 算', outlinePushOf(outlineSlotHits([{ name: 'Board Outline to Slot Region',
  count: 1, errors: [{ obj: 'Board Outline', minDistance: '2.6mil' }] }])), 11.2);

// ③ 已经合格就不许扩（distance >= shouldBe）
eq('已合规 → 不外扩（只留 2mil 余量）', outlinePushOf(outlineSlotHits([{ name: 'Board Outline to Slot Region',
  count: 1, errors: [{ obj: 'Board Outline', minDistance: '13mil', shouldBe: '>= 11.8mil' }] }])), 2);

// ④ 别的错一律不许触发外扩
eq('Slot Region to Track 不触发', outlineSlotHits([{ name: 'Slot Region to Track', count: 2,
  errors: [{ obj: 'Slot Region to Track', minDistance: '0mil' }] }]), []);
eq('Hole to Hole 不触发', outlineSlotHits([{ name: 'Hole to Hole', count: 1,
  errors: [{ obj: 'Hole to Hole', minDistance: '0mil' }] }]), []);
eq('Clearance Error 不触发', outlineSlotHits([{ name: 'Clearance Error', count: 3, errors: [] }]), []);

// ⑤ errors 只留前 12 条：靠 count 兜底，不能因为 detail 为空就当成没毛病
const coarse = outlineSlotHits([{ name: 'Board Outline to Slot Region', count: 5, errors: [] }]);
eq('只有 count 也要命中', coarse.length, 1);
eq('只有 count 时 coarse 标记', coarse[0].coarse, true);
eq('只有 count 时按最坏 11.8 扩', outlinePushOf(coarse), 13.8);

// ⑥ 脏输入不许抛
eq('非数组返回空', outlineSlotHits('timeout'), []);
eq('null 返回空', outlineSlotHits(null), []);
eq('数组里混 null 也活', outlineSlotHits([null, { name: 'Board Outline to Slot Region', count: 1,
  errors: [{ obj: 'Board Outline', minDistance: '0mil', shouldBe: '>= 11.8mil' }] }]).length, 1);
eq('空数组外扩 0（不外扩）', outlinePushOf([]), 2);

// ⑦ 名字大小写/空格宽容（DRC 文案版本间有差异）
eq('名字大小写宽容', outlineSlotHits([{ name: 'board outline to SLOT region', count: 1,
  errors: [{ obj: 'BOARD OUTLINE', minDistance: '1mil', shouldBe: '>= 11.8mil' }] }]).length, 1);

console.log(fail ? `\n${fail} 项失败` : '\n板框-槽判据点验通过');
process.exit(fail ? 1 : 0);

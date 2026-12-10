// 叠孔判据的点验：pickStackedViaPair 是「删不删一个孔」的唯一开关，
// 删错就是断线，所以它必须被单独点验，不能埋在 fixStackedVias 的循环里。
//
// 真实样本来自 2026-12-10 同布局三档对照（out 里的 probe JSON）：
//   obj='Hole to Hole', minDistance=0, id1='e14e37', id2='e75'
// 这条错把 std-grid 与 relaxed 两档一起枪毙，最后退到 completion 交付 8.82/9.54mil。
import fs from 'node:fs';

const src = fs.readFileSync('wishcast/js/pcb_stage.js', 'utf8');
const i0 = src.indexOf('const STACKED_VIA_TOL');
const i1 = src.indexOf('const fixStackedVias');
if (i0 < 0 || i1 <= i0) {
  console.error('FAIL: 找不到叠孔判据段（STACKED_VIA_TOL / fixStackedVias）');
  process.exit(1);
}
const { pickStackedViaPair } = new Function(src.slice(i0, i1) + '; return { pickStackedViaPair };')();

let fail = 0;
const eq = (what, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) { fail++; console.log(`  FAIL ${what}: got=${JSON.stringify(got)} want=${JSON.stringify(want)}`); }
  else console.log(`  ok   ${what} = ${JSON.stringify(got)}`);
};

// ① 生产样本必须命中
eq('真实样本命中', pickStackedViaPair({ obj: 'Hole to Hole', minDistance: 0, id1: 'e14e37', id2: 'e75' }),
  { a: 'e14e37', b: 'e75' });
// **真机实测的 minDistance 是带单位字符串 "0mil"**。第一版写 Number(...)===0 时
// 这里会是 null（NaN），表现为「一个候选都没进、也不报错」的静默失效。
eq('间距是字符串 "0mil" 必须命中',
  pickStackedViaPair({ obj: 'Hole to Hole', minDistance: '0mil',
    id1: '45407c6b005b66d8', id2: '00941d77d928f9bbe39' }),
  { a: '45407c6b005b66d8', b: '00941d77d928f9bbe39' });
eq('间距 "0.2mil" 命中',
  pickStackedViaPair({ obj: 'Hole to Hole', minDistance: '0.2mil', id1: 'p', id2: 'q' }) !== null, true);
eq('间距字符串 "11.8mil" 不命中',
  pickStackedViaPair({ obj: 'Hole to Hole', minDistance: '11.8mil', id1: 'p', id2: 'q' }), null);
eq('间距乱码不命中',
  pickStackedViaPair({ obj: 'Hole to Hole', minDistance: 'unknown', id1: 'p', id2: 'q' }), null);
eq('id 顺序无关', pickStackedViaPair({ obj: 'Hole to Hole', minDistance: 0, id1: 'e75', id2: 'e14e37' }),
  { a: 'e75', b: 'e14e37' });
eq('0.1mil 也命中（引擎偶发烧成小数）',
  pickStackedViaPair({ obj: 'Hole to Hole', minDistance: 0.1, id1: 'p', id2: 'q' }) !== null, true);

// ② 不该动的必须全部拒绝
eq('间距 11.8 不命中', pickStackedViaPair({ obj: 'Hole to Hole', minDistance: 11.8, id1: 'p', id2: 'q' }), null);
eq('间距 0.5 命中（容差边界算叠孔）',
  pickStackedViaPair({ obj: 'Hole to Hole', minDistance: 0.5, id1: 'p', id2: 'q' }) !== null, true);
eq('间距 0.51 不命中', pickStackedViaPair({ obj: 'Hole to Hole', minDistance: 0.51, id1: 'p', id2: 'q' }), null);
eq('别的规则不命中', pickStackedViaPair({ obj: 'Clearance Error', minDistance: 0, id1: 'p', id2: 'q' }), null);
eq('Slot Region to Track 不命中', pickStackedViaPair({ obj: 'Slot Region to Track', minDistance: 0, id1: 'p', id2: 'q' }), null);
eq('缺 id2 不命中', pickStackedViaPair({ obj: 'Hole to Hole', minDistance: 0, id1: 'p' }), null);
eq('同一个 id 不命中', pickStackedViaPair({ obj: 'Hole to Hole', minDistance: 0, id1: 'p', id2: 'p' }), null);
eq('minDistance 缺失不命中', pickStackedViaPair({ obj: 'Hole to Hole', id1: 'p', id2: 'q' }), null);
eq('空错误对象不命中', pickStackedViaPair(null), null);
eq('规则名大小写/空格宽容', pickStackedViaPair({ obj: 'hole  to   hole', minDistance: 0, id1: 'p', id2: 'q' }) !== null, true);
eq('数字型 id 也认', pickStackedViaPair({ obj: 'Hole to Hole', minDistance: 0, id1: 12, id2: 13 }), { a: '12', b: '13' });

console.log(fail ? `\n${fail} 项失败` : '\n叠孔判据点验通过');
process.exit(fail ? 1 : 0);

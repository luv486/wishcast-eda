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
const { pickStackedViaPair, onlyStackedVias, STACK_REPOUR_MAX } =
  new Function(src.slice(i0, i1)
    + '; return { pickStackedViaPair, onlyStackedVias, STACK_REPOUR_MAX };')();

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


// ③ 「只剩叠孔 → 重布这一档」的触发判据 must 严格：
// 别的错重布也修不掉，误判就只是把一次确定的失败变成两次，白烧 4 秒。
eq('只有 Hole to Hole 一组 → 触发重布',
  onlyStackedVias([{ name: 'Hole to Hole', count: 1, errors: [] }]), true);
eq('两组 Hole to Hole → 触发',
  onlyStackedVias([{ name: 'Hole to Hole', count: 2, errors: [] },
                   { name: 'Hole to Hole', count: 1, errors: [] }]), true);
eq('叠孔 + 间距错 → 不触发',
  onlyStackedVias([{ name: 'Hole to Hole', count: 1, errors: [] },
                   { name: 'Clearance Error', count: 3, errors: [] }]), false);
eq('叠孔 + 未连接 → 不触发',
  onlyStackedVias([{ name: 'Hole to Hole', count: 1, errors: [] },
                   { name: 'Connection Error', count: 8, errors: [] }]), false);
eq('只有 count=0 的空组 → 不触发',
  onlyStackedVias([{ name: 'Hole to Hole', count: 0, errors: [] }]), false);
eq('空数组 → 不触发', onlyStackedVias([]), false);
eq('非数组（DRC 抛错字符串）→ 不触发', onlyStackedVias('timeout'), false);
eq('名字写法宽容', onlyStackedVias([{ name: 'hole  to   hole', count: 1 }]), true);
// errors 数组只留前 12 条，判据必须靠 group.count，不能靠 errors.length
eq('count=15 而 errors 只有 2 条也要触发',
  onlyStackedVias([{ name: 'Hole to Hole', count: 15, errors: [{}, {}] }]), true);
eq('重布次数上限至少 1', STACK_REPOUR_MAX >= 1, true);

console.log(fail ? `\n${fail} 项失败` : '\n叠孔判据点验通过');
process.exit(fail ? 1 : 0);

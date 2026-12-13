// 转置策略点验：swapAllowed 决定"近方形目标能不能靠转置蒙混过关"。
// 判错的代价：放过 4.2% 的长边差（2026-12-13 v29/v32 实测），外壳装不进去；
// 或者反过来对真长方形目标也不给转置，白抽掉一半合格签、命中率白掉。
import fs from 'node:fs';

const src = fs.readFileSync('wishcast/js/pcb_stage.js', 'utf8');
const i0 = src.indexOf('const swapAllowed');
const i1 = src.indexOf('const layoutWithSizeGate');
if (i0 < 0 || i1 <= i0) {
  console.error('FAIL: 找不到转置策略段（swapAllowed / layoutWithSizeGate）');
  process.exit(1);
}
const { swapAllowed } = new Function(src.slice(i0, i1) + '; return { swapAllowed };')();

let fail = 0;
const eq = (name, got, want) => {
  if (got !== want) { fail++; console.log(`  FAIL ${name}: got ${got} want ${want}`); }
  else console.log(`  ok   ${name}`);
};

// ① 真实目标：DS1 基线 33.13×33.26，长宽差 0.39% → 不给转置
eq('真实目标 33.13×33.26 禁转置', swapAllowed(33.13, 33.26, 2.0), false);
eq('真实目标按默认阈值也禁', swapAllowed(33.13, 33.26, undefined), false);

// ② 真长方形目标：转 90° 确实是同一块板 → 给
eq('33×36（8.33%）给转置', swapAllowed(33, 36, 2.0), true);
eq('30×25（16.67%）给转置', swapAllowed(30, 25, 2.0), true);

// ③ 边界：正好 2.00% 该给（比较用 >=，不然 33×36 这种刚好卡线的会被误关）
eq('正好 2.00% 给转置（边界含等号）', swapAllowed(49, 50, 2.0), true);
eq('1.96% 不给', swapAllowed(50, 51, 2.0), false);

// ④ 实际形状：33.13×32.63 是常见落点，长宽差 1.51% → 目标若这么方也不给
eq('33.13×32.63（1.51%）禁转置', swapAllowed(33.13, 32.63, 2.0), false);

// ⑤ 脏输入一律不给：宁可重抽，也不能因为 NaN 比较结果为 false 以外的东西放行
eq('NaN 不给', swapAllowed(NaN, 33, 2.0), false);
eq('NaN 在第二参数也不给', swapAllowed(33, NaN, 2.0), false);
eq('0×0 不给', swapAllowed(0, 0, 2.0), false);
eq('字符串数字照常处理', swapAllowed('33', '36', 2.0), true);
eq('minPct 传字符串也认', swapAllowed(33, 36, '2'), true);
eq('minPct 传 null 回落 2.0', swapAllowed(33.13, 33.26, null), false);

console.log(fail === 0 ? '转置策略点验通过' : `转置策略点验失败 ${fail} 项`);
process.exit(fail === 0 ? 0 : 1);

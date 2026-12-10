// 线宽吸附的点验：网格定义、标准档自洽性、buildClasses 三种形态。
// 段子从 pcb_stage.js 按锚点截取，不复制粘贴——复制一份来测等于测了个赝品。
//
// 关键断言为什么是这三条：
//   ① 标准档自己必须落在网格内。声明 20/15/10 却把网格写成 [8,10,12]，
//      结果就是「引擎按声明布线，验收按网格判不合格」——自相矛盾且没人看得出来。
//   ② widths 形态必须降序、width=最高档、neck=最低档。引擎按「内部降序」处理，
//      给乱序数组等于让它自己猜；neck 给最低档才挡得住 5mil 那种自降。
//   ③ 8.82/9.54 必须判为「不在网格」。这两个是本次事故的主角（0.224/0.2423mm）。
import fs from 'node:fs';

const src = fs.readFileSync('wishcast/js/pcb_stage.js', 'utf8');

const grid0 = src.indexOf('const WIDTH_GRID_MIL');
const grid1 = src.indexOf('const WIDTH_PROFILES');
if (grid0 < 0 || grid1 < 0 || grid1 <= grid0) {
  console.error('FAIL: 找不到线宽网格段（WIDTH_GRID_MIL / WIDTH_PROFILES）');
  process.exit(1);
}
const gridSeg = src.slice(grid0, grid1);

const b0 = src.indexOf('const buildClasses');
const b1 = src.indexOf('};', src.indexOf('return cls;', b0)) + 2;
if (b0 < 0 || b1 <= b0) {
  console.error('FAIL: 找不到 buildClasses');
  process.exit(1);
}
const buildSeg = src.slice(b0, b1 + 1);

// buildClasses 依赖 three 个网名数组，由测试注入
const railNets = ['3V3', 'VIN', 'VOUT'];
const sigNets = ['SDA', 'SCL', 'FB', 'SW'];
const gndNets = ['GND'];

const mod = new Function(
  'railNets', 'sigNets', 'gndNets',
  gridSeg + '\n' + buildSeg + '\nreturn { WIDTH_GRID_MIL, ON_GRID_TOL, STANDARD_WIDTHS, isOnWidthGrid, buildClasses };',
)(railNets, sigNets, gndNets);

const { WIDTH_GRID_MIL, STANDARD_WIDTHS, isOnWidthGrid, buildClasses } = mod;

let fail = 0;
const eq = (what, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) { fail++; console.log(`  FAIL ${what}: got=${JSON.stringify(got)} want=${JSON.stringify(want)}`); }
  else console.log(`  ok   ${what} = ${JSON.stringify(got)}`);
};

// ① 网格本身
eq('网格升序', WIDTH_GRID_MIL.every((v, i) => i === 0 || v > WIDTH_GRID_MIL[i - 1]), true);
eq('网格全整数', WIDTH_GRID_MIL.every(v => Number.isInteger(v)), true);

// ② 标准档自洽：声明的每一档都在网格内（否则验收与声明打架）
const declared = Object.values(STANDARD_WIDTHS).flat();
eq('标准档全部在网格内', declared.every(isOnWidthGrid), true);
eq('标准档覆盖 电源/信号/地', Object.keys(STANDARD_WIDTHS).sort(), ['ground', 'power', 'signal']);
eq('电源档 ≥ 信号档', Math.max(...STANDARD_WIDTHS.power) >= Math.max(...STANDARD_WIDTHS.signal), true);

// ③ 事故值判定
eq('8.82 不在网格', isOnWidthGrid(8.82), false);
eq('9.54 不在网格', isOnWidthGrid(9.54), false);
eq('10 在网格', isOnWidthGrid(10), true);
eq('20 在网格', isOnWidthGrid(20), true);
eq('回读浮点尾巴 10.0001 在网格', isOnWidthGrid(10.0001), true);
eq('回读浮点尾巴 9.999 在网格', isOnWidthGrid(9.999), true);

// ④ buildClasses：widths 形态
const clsW = buildClasses({ name: 'std-grid', widths: STANDARD_WIDTHS });
eq('网类数（三类都有网）', clsW.length, 3);
const pw = clsW.find(c => c.name === 'POWER');
eq('POWER 有 widths', Array.isArray(pw.widths), true);
eq('POWER widths 降序', pw.widths, [20, 15, 10]);
eq('POWER width=最高档', pw.width, 20);
eq('POWER neck=最低档', pw.neck, 10);
eq('POWER priority', pw.priority, 10);
eq('SIGNAL 无 priority', clsW.find(c => c.name === 'SIGNAL').priority, undefined);

// 乱序输入必须被排成降序（引擎按"内部降序"处理，不替我们排）
const clsShuffled = buildClasses({ name: 'x', widths: { power: [10, 20, 15], signal: [8, 10], ground: [8, 10] } });
eq('乱序 widths 被排成降序', clsShuffled.find(c => c.name === 'POWER').widths, [20, 15, 10]);

// 空网类不得产出空条目（否则引擎拿到 nets:[] 的类会浪费一次匹配）
const clsEmpty = buildClasses({ name: 'x', widths: STANDARD_WIDTHS.map ? STANDARD_WIDTHS : STANDARD_WIDTHS });
const clsOnlyGnd = new Function(
  'railNets', 'sigNets', 'gndNets',
  gridSeg + '\n' + buildSeg + '\nreturn buildClasses;',
)([], [], ['GND'])({ name: 'std-grid', widths: STANDARD_WIDTHS });
eq('只有 GND 时只产 1 类', clsOnlyGnd.map(c => c.name), ['GROUND']);

// ⑤ buildClasses：旧的单值形态必须保持不变（回退档还在用）
const clsN = buildClasses({ name: 'relaxed', power: 15, powerNeck: 10, signal: 8, signalNeck: 6 });
eq('单值形态 POWER width', clsN.find(c => c.name === 'POWER').width, 15);
eq('单值形态 POWER neck', clsN.find(c => c.name === 'POWER').neck, 10);
eq('单值形态无 widths 字段', clsN.find(c => c.name === 'POWER').widths, undefined);
eq('单值形态 GROUND 固定 10/8',
  [clsN.find(c => c.name === 'GROUND').width, clsN.find(c => c.name === 'GROUND').neck], [10, 8]);

console.log(fail ? `\n${fail} 项失败` : '\n线宽吸附点验通过');
process.exit(fail ? 1 : 0);

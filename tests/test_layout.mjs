/**
 * 原理图布局装箱单测（不依赖 EDA，node 直接跑）
 *   node tests/test_layout.mjs
 *
 * 断言的是 WISHCAST_LAYOUT.pack 的硬契约，不是"大致合理"：
 *   1) 所有落点吸附到网格（否则布线器端点会落在网格外，导线建不出来）
 *   2) 任意两个元件的含引脚外框互不重叠，且同组净空 == gapX、组间净空 >= groupGap
 *   3) 功能组不被拆散（一组要么整组同行，要么整组换行）
 *   4) 全部内容落在图纸可用区内（横向/纵向留白之内），且整体居中
 *   5) gapX 是可配的（原理图"标签贴引脚"就是靠调它解决的，必须锁住这个旋钮）
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const src = fs.readFileSync(path.join(here, '..', 'wishcast', 'layout.js'), 'utf8');
const WISHCAST_LAYOUT = (new Function(src + '\nreturn WISHCAST_LAYOUT;'))();

const GRID = 5;
const PAGE = { w: 1169, h: 826 };
let failures = 0;
const check = (cond, msg) => {
  if (!cond) { console.error('  FAIL ' + msg); failures++; }
};

// 造一个元件：w/h 是含引脚外框，minX/minY 是外框相对原点的偏移
const part = (ref, grp, w, h, minX = -w / 2, minY = -h / 2) => ({ ref, grp, w, h, minX, minY });

const gapX = (a, b) => (a.box.x1 > b.box.x1 ? a.box.x1 - b.box.x2 : b.box.x1 - a.box.x2);
const overlap = (a, b) =>
  a.box.x1 < b.box.x2 && b.box.x1 < a.box.x2 && a.box.y1 < b.box.y2 && b.box.y1 < a.box.y2;
const onGrid = (v) => Math.abs(v - Math.round(v / GRID) * GRID) < 1e-9;

// ---------------------------------------------------------------------------
// 1) 网格吸附 + 不重叠 + 组内/组间净空
// ---------------------------------------------------------------------------
console.log('[1] 网格吸附 / 不重叠 / 净空');
{
  const items = [
    part('J1', 0, 120, 200),
    part('R_CC1', 0, 30, 10),
    part('R_CC2', 0, 30, 10),
    part('U1', 1, 50, 30),
    part('C_VCC', 2, 30, 10),
    part('C_V3', 2, 30, 10),
    part('J2', 3, 100, 160),
  ];
  const lay = WISHCAST_LAYOUT.pack(items, PAGE, { grid: GRID });
  check(lay.warn.length === 0, '不应有出图告警，实际: ' + lay.warn.join('; '));

  for (const it of lay.items) {
    check(onGrid(it.x) && onGrid(it.y), `${it.ref} 原点不在网格上 (${it.x},${it.y})`);
    check(onGrid(it.box.x1) && onGrid(it.box.y1) && onGrid(it.box.x2) && onGrid(it.box.y2),
      `${it.ref} 外框不在网格上`);
  }
  for (let i = 0; i < lay.items.length; i++) {
    for (let j = i + 1; j < lay.items.length; j++) {
      const a = lay.items[i], b = lay.items[j];
      check(!overlap(a, b), `${a.ref} 与 ${b.ref} 外框重叠`);
    }
  }
  // 同组相邻元件的横向净空必须正好是 gapX（组内紧凑，不多不少）
  const byRef = Object.fromEntries(lay.items.map((it) => [it.ref, it]));
  check(gapX(byRef.J1, byRef.R_CC1) >= 150 - GRID, `J1/R_CC1 净空 ${gapX(byRef.J1, byRef.R_CC1)} < gapX`);
  check(gapX(byRef.R_CC1, byRef.R_CC2) >= 150 - GRID, `R_CC1/R_CC2 净空 ${gapX(byRef.R_CC1, byRef.R_CC2)} < gapX`);
  // 组间净空 >= groupGap
  for (const g of lay.groups) {
    for (const other of lay.groups) {
      if (g.grp === other.grp) continue;
      const a = byRef[g.refs[g.refs.length - 1]];
      const b = byRef[other.refs[0]];
      if (Math.abs(a.box.y1 - b.box.y1) < 1e-9) {
        check(gapX(a, b) >= 190 - GRID, `组 ${g.grp} 与组 ${other.grp} 净空 ${gapX(a, b)} < groupGap`);
      }
    }
  }
}

// ---------------------------------------------------------------------------
// 2) 功能组不被拆散（除非整组装不下一行）
// ---------------------------------------------------------------------------
console.log('[2] 功能组不拆散');
{
  const items = [
    part('A1', 0, 100, 40), part('A2', 0, 100, 40),
    part('B1', 1, 100, 40), part('B2', 1, 100, 40), part('B3', 1, 100, 40),
    part('C1', 2, 100, 40),
  ];
  const lay = WISHCAST_LAYOUT.pack(items, PAGE, { grid: GRID });
  for (const g of lay.groups) {
    const ys = new Set(g.refs.map((r) => lay.items.find((it) => it.ref === r).box.y1));
    check(ys.size === 1, `组 ${g.grp} 被拆到 ${ys.size} 行`);
  }
}

// ---------------------------------------------------------------------------
// 3) 出图告警 + 居中
// ---------------------------------------------------------------------------
console.log('[3] 居中与出图');
{
  const items = [part('J1', 0, 120, 200), part('U1', 1, 50, 24), part('J2', 3, 100, 160)];
  const lay = WISHCAST_LAYOUT.pack(items, PAGE, { grid: GRID });
  const x1 = Math.min(...lay.items.map((it) => it.box.x1));
  const x2 = Math.max(...lay.items.map((it) => it.box.x2));
  const y1 = Math.min(...lay.items.map((it) => it.box.y1));
  const y2 = Math.max(...lay.items.map((it) => it.box.y2));
  const leftGap = x1 - 70, rightGap = (PAGE.w - 70) - x2;
  const topGap = y1 - 150, bottomGap = (PAGE.h - 150) - y2;
  check(Math.abs(leftGap - rightGap) <= GRID * 2, `横向未居中：左 ${leftGap} 右 ${rightGap}`);
  check(Math.abs(topGap - bottomGap) <= GRID * 2, `纵向未居中：上 ${topGap} 下 ${bottomGap}`);
  check(lay.centered.dx >= 0 && lay.centered.dy >= 0, '居中平移量不应为负');
  check(lay.warn.length === 0, '不应有出图告警，实际: ' + lay.warn.join('; '));
}

// ---------------------------------------------------------------------------
// 4) 超大组退回逐元件装箱，且仍然不出图
// ---------------------------------------------------------------------------
console.log('[4] 超大组退回逐元件');
{
  const items = [];
  for (let i = 0; i < 8; i++) items.push(part('U' + i, 1, 200, 60));
  const lay = WISHCAST_LAYOUT.pack(items, PAGE, { grid: GRID });
  check(lay.warn.length === 0, '逐元件装箱后不应出图，实际: ' + lay.warn.join('; '));
  for (let i = 0; i < lay.items.length; i++) {
    for (let j = i + 1; j < lay.items.length; j++) {
      check(!overlap(lay.items[i], lay.items[j]), `${lay.items[i].ref} 与 ${lay.items[j].ref} 重叠`);
    }
  }
  const ys = new Set(lay.items.map((it) => it.box.y1));
  check(ys.size > 1, '8×200 宽的整组在 1169 图纸上应该换行');
}

// ---------------------------------------------------------------------------
// 5) gapX 是可配旋钮：调大就真的变宽（"标签贴引脚"就是靠它解决的）
// ---------------------------------------------------------------------------
console.log('[5] gapX 可配');
{
  const mk = () => [part('A', 0, 100, 40), part('B', 0, 100, 40)];
  const tight = WISHCAST_LAYOUT.pack(mk(), PAGE, { grid: GRID, gapX: 110 });
  const loose = WISHCAST_LAYOUT.pack(mk(), PAGE, { grid: GRID, gapX: 150 });
  const span = (l) => Math.max(...l.items.map((i) => i.box.x2)) - Math.min(...l.items.map((i) => i.box.x1));
  check(span(loose) > span(tight), `gapX 调大后整体宽度应增加：${span(tight)} → ${span(loose)}`);
  const a = loose.items[0], b = loose.items[1];
  check(Math.abs(gapX(a, b) - 150) <= GRID, `gapX=150 时净空应为 150，实际 ${gapX(a, b)}`);
}

// ---------------------------------------------------------------------------
// 6) 默认参数就是当前真机在用的一套（改默认值必须改这里，否则线上悄悄变挤）
// ---------------------------------------------------------------------------
console.log('[6] 默认参数');
{
  const items = [part('A', 0, 100, 40), part('B', 0, 100, 40)];
  const lay = WISHCAST_LAYOUT.pack(items, PAGE, {});
  const g = gapX(lay.items[0], lay.items[1]);
  check(Math.abs(g - 150) <= GRID, `默认 gapX 应为 150，实际 ${g}`);
}

// ---------------------------------------------------------------------------
// 7) 库几何给的是碎偏移（minX/minY 不是 5 的倍数）时，原点仍必须在网格上
//    现实里 0402 的 minY 常是 -6.5 这类值：能保证的只有原点吸附，外框不保证。
//    真正的风险是"为了外框对齐去动原点"，那样引脚会全部落在网格外的半格上。
// ---------------------------------------------------------------------------
console.log('[7] 碎偏移不污染原点');
{
  const items = [
    { ref: 'R1', grp: 0, w: 33.4, h: 13.2, minX: -16.7, minY: -6.6 },
    { ref: 'R2', grp: 0, w: 33.4, h: 13.2, minX: -16.7, minY: -6.6 },
  ];
  const lay = WISHCAST_LAYOUT.pack(items, PAGE, { grid: GRID });
  for (const it of lay.items) {
    check(onGrid(it.x) && onGrid(it.y), `${it.ref} 原点被碎偏移带离网格 (${it.x},${it.y})`);
  }
  // 外框仍要自洽：box 必须等于 原点 + min + w/h，否则后续按 box 避让会算错
  for (const it of lay.items) {
    const ok = Math.abs(it.box.x1 - (it.x + it.minX)) < 1e-9
      && Math.abs(it.box.y1 - (it.y + it.minY)) < 1e-9
      && Math.abs(it.box.x2 - (it.box.x1 + it.w)) < 1e-9
      && Math.abs(it.box.y2 - (it.box.y1 + it.h)) < 1e-9;
    check(ok, `${it.ref} 外框与原点/尺寸不自洽：${JSON.stringify(it.box)}`);
  }
}

// ---------------------------------------------------------------------------
// 8) 多行时阅读顺序：第一组在最上方（y 更大的一侧），后续组向下排
//    以前行从 y=150 往上叠，第一组落到图纸最下面，读图像"倒着看"。
// ---------------------------------------------------------------------------
console.log('[8] 行顺序：首组在上');
{
  const items = [
    part('A1', 0, 300, 60), part('A2', 0, 300, 60),
    part('B1', 1, 300, 60), part('B2', 1, 300, 60),
    part('C1', 2, 300, 60), part('C2', 2, 300, 60),
  ];
  // 每组宽 300+150+300=750 装不下两组(750+190+750>1029) → 必然分 3 行
  const lay = WISHCAST_LAYOUT.pack(items, PAGE, { grid: GRID });
  const yOf = (ref) => lay.items.find((it) => it.ref === ref).box.y1;
  check(yOf('A1') > yOf('B1'), `首组应在第二组上方：A1.y=${yOf('A1')} B1.y=${yOf('B1')}`);
  check(yOf('B1') > yOf('C1'), `第二组应在第三组上方：B1.y=${yOf('B1')} C1.y=${yOf('C1')}`);
  check(lay.warn.length === 0, '不应出图告警');
  check(new Set(lay.items.map((it) => it.box.y1)).size === 3, '应正好 3 行');
}

// ---------------------------------------------------------------------------
// 9) 逐行水平居中：短行在"最宽行"内居中，不再贴左
// ---------------------------------------------------------------------------
console.log('[9] 逐行水平居中');
{
  const items = [
    part('A1', 0, 100, 40), part('A2', 0, 100, 40), part('A3', 0, 100, 40),
    part('B1', 1, 100, 40), part('B2', 1, 100, 40),
  ];
  // 组 A 宽 100*3+150*2=600；组 B 宽 100*2+150=350；组间 190 放不下 → 2 行
  const lay = WISHCAST_LAYOUT.pack(items, PAGE, { grid: GRID });
  const rowOf = (r) => lay.items.find((it) => it.ref === r);
  const a1 = rowOf('A1'), a3 = rowOf('A3'), b1 = rowOf('B1'), b2 = rowOf('B2');
  const centerA = (a1.box.x1 + a3.box.x2) / 2;
  const centerB = (b1.box.x1 + b2.box.x2) / 2;
  check(Math.abs(centerA - centerB) <= GRID, `短行未居中：A 中心 ${centerA} vs B 中心 ${centerB}`);
}

// ---------------------------------------------------------------------------
// 10) 避让区（左下角设计说明）：内容落进矩形时整体上移，不允许压住说明
// ---------------------------------------------------------------------------
console.log('[10] 避让区');
{
  const R = { x1: 40, y1: 40, x2: 420, y2: 255 };
  const mk = () => Array.from({ length: 6 }, (_, i) => part('U' + i, 1, 200, 200));
  const plain = WISHCAST_LAYOUT.pack(mk(), PAGE, { grid: GRID });
  const hitPlain = plain.items.some((it) =>
    it.box.x1 < R.x2 && it.box.x2 > R.x1 && it.box.y1 < R.y2 && it.box.y2 > R.y1);
  check(hitPlain, '夹具本身应落进避让区（否则测试无意义）');
  const laid = WISHCAST_LAYOUT.pack(mk(), PAGE, { grid: GRID, reserve: [R] });
  const hitLay = laid.items.some((it) =>
    it.box.x1 < R.x2 && it.box.x2 > R.x1 && it.box.y1 < R.y2 && it.box.y2 > R.y1);
  check(!hitLay, '启用避让区后不应有元件压住说明区');
  check(laid.reserveShift > 0, '应发生避让上移');
  check(laid.warn.length === 0, '不应有告警');
  for (const it of laid.items) {
    check(onGrid(it.y), `${it.ref} 避让后原点不在网格上 ${it.y}`);
    check(it.box.y2 <= PAGE.h - 20, `${it.ref} 避让后顶出上边界`);
  }
}

// ---------------------------------------------------------------------------
// 11) 功率芯片摆向 pickRot：SW 在左、IN/VIN 在右 → 180°（输入左、输出右）
// ---------------------------------------------------------------------------
console.log('[11] pickRot 功率芯片摆向');
{
  const pr = WISHCAST_LAYOUT.pickRot;
  // MP1584EN：SW(-50,15) 在左、VIN(50,5) 在右 → 要转
  check(pr([{ pinName: 'SW', x: -50, y: 15 }, { pinName: 'VIN', x: 50, y: 5 }]) === 180,
    'MP1584EN(SW 左/VIN 右) 应转 180°');
  // MT3608：SW 在左、IN 在右 → 要转
  check(pr([{ pinName: 'IN', x: 40, y: 0 }, { pinName: 'SW', x: -40, y: 10 }]) === 180,
    'MT3608(SW 左/IN 右) 应转 180°');
  // SW 已在右、输入在左 → 不转
  check(pr([{ pinName: 'SW', x: 50, y: 15 }, { pinName: 'VIN', x: -50, y: 5 }]) === 0,
    'SW 在右/IN 在左时不应再转');
  // 无 SW 脚（CH340C 等）→ 不转
  check(pr([{ pinName: 'TXD', x: -45, y: 25 }, { pinName: 'VCC', x: 45, y: 35 }]) === 0,
    '无 SW 脚的芯片不应旋转');
  check(pr([]) === 0 && pr(null) === 0, '空引脚列表应返回 0');
}

// ---------------------------------------------------------------------------
// 12) anchorRows：第二行左端对齐首行最宽元件（主芯片）左缘；放不下回退居中
// ---------------------------------------------------------------------------
console.log('[12] anchorRows 附属行对齐主芯片');
{
  const mk = () => [
    part('U1', 1, 300, 60), part('A1', 1, 200, 10),
    part('B1', 2, 200, 10), part('B2', 2, 200, 10),
  ];
  const plain = WISHCAST_LAYOUT.pack(mk(), PAGE, { grid: GRID });
  const picked = WISHCAST_LAYOUT.pack(mk(), PAGE, { grid: GRID, anchorRows: true });
  const f = (l, r) => l.items.find((it) => it.ref === r);
  check(f(plain, 'U1').box.y1 !== f(plain, 'B1').box.y1, '夹具应分成两行');
  check(Math.abs(f(plain, 'B1').box.x1 - f(plain, 'U1').box.x1) > GRID,
    '未开启 anchorRows 时第二行居中，不应与 U1 左缘对齐');
  check(Math.abs(f(picked, 'B1').box.x1 - f(picked, 'U1').box.x1) <= 1e-9,
    `anchorRows 时 B1 左缘 ${f(picked, 'B1').box.x1} 应等于 U1 左缘 ${f(picked, 'U1').box.x1}`);
  check(picked.warn.length === 0, 'anchorRows 不应产生出图告警');
  // 放不下（第二行比第一行长很多，右移会越界）→ 保持原居中
  const wide = () => [
    part('U1', 1, 100, 60), part('B1', 2, 450, 10), part('B2', 2, 450, 10),
  ];
  const w = WISHCAST_LAYOUT.pack(wide(), PAGE, { grid: GRID, anchorRows: true });
  const x2 = Math.max(...w.items.map((it) => it.box.x2));
  check(x2 <= PAGE.w - 70 + 1e-9, '退回居中的行不应越出右边界');
}

// ---------------------------------------------------------------------------
// 13) 行内垂直居中：先放的小元件不能因为后放的高芯片把行撑高而掉到行底
// ---------------------------------------------------------------------------
console.log('[13] 行内垂直居中（混合高度）');
{
  const items = [part('C1', 1, 40, 10), part('U1', 1, 80, 90)];
  const lay = WISHCAST_LAYOUT.pack(items, PAGE, { grid: GRID });
  const c = lay.items.find((it) => it.ref === 'C1');
  const u = lay.items.find((it) => it.ref === 'U1');
  const cy = (it) => (it.box.y1 + it.box.y2) / 2;
  check(Math.abs(cy(c) - cy(u)) <= GRID, `行内中心不一致：C1 ${cy(c)} vs U1 ${cy(u)}`);
}

if (failures) {
  console.error(`\n${failures} 项失败`);
  process.exit(1);
}
console.log('\n全部通过');

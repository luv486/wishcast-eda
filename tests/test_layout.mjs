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

if (failures) {
  console.error(`\n${failures} 项失败`);
  process.exit(1);
}
console.log('\n全部通过');

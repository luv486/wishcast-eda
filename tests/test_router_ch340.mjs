/**
 * CH340 小板回归测试（不依赖 EDA，node 直接跑）
 *   node tests/test_router_ch340.mjs
 *
 * 夹具 tests/fixtures/ch340_payload.json 是真机回读的真实几何（v4.1.126，
 * sch_SourcePin.getGeometry 的 side + bodyBBox），按 wishcast/layout.js 默认参数
 * 重排后的布线输入。它锁住的是三个曾经漏掉、且只能靠真板才发现的缺陷：
 *
 *   1) 电源网的"单脚短线"没有登记进 taken → 信号直连直接从电源短线上穿过去
 *      （实测 3 处十字交叉：GND×TXD、GND×RXD、VBUS×TXD）。
 *   2) 直连路径的竖直段只允许落在目标引脚外 1~2 个 stub → 一个撞电源短线、
 *      一个正好压在电源符号锚点上，TXD/RXD 被迫退回"短线+标签"。
 *   3) 直连路径可以正好踩在别的引脚的逃逸点上 → 那个引脚的标签被挤到引脚列上
 *      （V3:U1/4，实测 7 处贴引脚 + 1 条 labelWarn）。
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
// ROUTER_JS 覆盖：用来验证"撤掉某处修复后本测试确实会红"，不必改工作区源码
const routerPath = process.env.ROUTER_JS ||
  path.join(here, '..', 'wishcast', 'router.js');
const src = fs.readFileSync(routerPath, 'utf8');
const R = (new Function(src + '\nreturn WISHCAST_ROUTER;'))();
const payload = JSON.parse(
  fs.readFileSync(path.join(here, 'fixtures', 'ch340_payload.json'), 'utf8'));

const GRID = 5;
const STUB = 20;
const MIN_PIN_DIST = 40;
let failures = 0;
const check = (cond, msg) => {
  if (!cond) { console.error('  FAIL ' + msg); failures++; }
};

const res = R.planRoutes(JSON.parse(JSON.stringify(payload)));
console.log(`直连 ${res.stats.directWired || 0} 条 / 折线 ${res.stats.routed} 条 / ` +
            `符号 ${res.stats.flags} 个 / labelWarns ${res.stats.labelWarns || 0}`);

// ---- 1. 不该有"周边无空位"的退化 ----
check(res.skipped.length === 0, '不应有 skipped：' + res.skipped.join('; '));
check(!res.stats.labelWarns, `labelWarns 应为 0，实际 ${res.stats.labelWarns}`);
check(!res.stats.flagWarns, `flagWarns 应为 0，实际 ${res.stats.flagWarns}`);
check(!res.stats.offGridPins, `offGridPins 应为 0，实际 ${res.stats.offGridPins}`);

// ---- 2. 直连必须保住（TXD/RXD/CC_1/CC_2 至少 3 条真直连）----
check((res.stats.directWired || 0) >= 3,
  `直连条数应 >= 3，实际 ${res.stats.directWired}`);

// ---- 3. 任意两条异网线段不得十字交叉 ----
const segs = [];
for (const r of res.routes) {
  for (let i = 0; i + 1 < r.points.length; i++) {
    segs.push({ net: r.net, a: r.points[i], b: r.points[i + 1] });
  }
}
let cross = 0;
for (let i = 0; i < segs.length; i++) {
  for (let j = i + 1; j < segs.length; j++) {
    if (segs[i].net === segs[j].net) continue;
    if (R.segCross(segs[i].a, segs[i].b, segs[j].a, segs[j].b)) {
      cross++;
      console.error(`    交叉：${segs[i].net} (${segs[i].a})->(${segs[i].b})` +
                    ` X ${segs[j].net} (${segs[j].a})->(${segs[j].b})`);
    }
  }
}
console.log(`异网十字交叉：${cross} 处`);
check(cross === 0, '不应存在异网十字交叉');

// ---- 4. 任何路径都不得踩在别的网络的引脚逃逸点上 ----
const netOfPin = {};
for (const n of payload.nets) {
  for (const p of n.pins) netOfPin[`${p.ref}.${p.pinNumber}`] = n.net;
}
const onSeg = (a, b, xy) => {
  if (a[1] === b[1] && xy[1] === a[1]) {
    return xy[0] >= Math.min(a[0], b[0]) && xy[0] <= Math.max(a[0], b[0]);
  }
  if (a[0] === b[0] && xy[0] === a[0]) {
    return xy[1] >= Math.min(a[1], b[1]) && xy[1] <= Math.max(a[1], b[1]);
  }
  return false;
};
let stolen = 0;
for (const c of payload.components) {
  const comp = Object.assign({}, c, { _box: c.bbox });
  for (const p of c.pins) {
    const net = netOfPin[`${c.ref}.${p.pinNumber}`];
    const esc = R.escapeOf(p, R.dirOf(p, comp));
    for (const r of res.routes) {
      if (r.net === net) continue;
      for (let i = 0; i + 1 < r.points.length; i++) {
        if (onSeg(r.points[i], r.points[i + 1], esc)) {
          stolen++;
          console.error(`    逃逸点被占：${c.ref}.${p.pinNumber}(${net}) 的逃逸点 (${esc}) ` +
                        `被 [${r.net}] 踩到`);
        }
      }
    }
  }
}
console.log(`被踩的逃逸点：${stolen} 个`);
check(stolen === 0, '路径不应踩在别的网络的引脚逃逸点上');

// ---- 5. 标签锚点离任意引脚 >= MIN_PIN_DIST ----
const pins = [];
for (const c of payload.components) for (const p of c.pins) pins.push([p.x, p.y]);
let near = 0;
for (const r of res.routes) {
  if (!r.label) continue;
  for (const [px, py] of pins) {
    if ((px - r.label[0]) ** 2 + (py - r.label[1]) ** 2 < MIN_PIN_DIST ** 2) {
      near++;
      console.error(`    贴引脚：[${r.net}] 标签 (${r.label}) 离引脚 (${px},${py}) 不足 ${MIN_PIN_DIST}`);
    }
  }
}
console.log(`贴引脚的标签：${near} 个`);
check(near === 0, '标签锚点不应离引脚太近');

// ---- 6. 导线不得穿过异网符号（含符号自己的网络名文字）的占位盒 ----
// 实测教训：电源符号水平朝外时，网络名文字是**竖排**的，会伸到相邻引脚那一行；
// 早先 pathCost 只避让元件框，CC_2 的长线直接从 B4A9 的 VBUS 文字底下穿了过去。
// 判定与布线器的 segHitsBox 一致：**严格内部**才算压到。贴边（脚距 10 的相邻引脚行
// 正好落在符号框边界上）不算——把它也算进去会把整排标签都挤到引脚上，更难看。
const segHitsBox = (a, b, bx) => {
  if (a[1] === b[1]) {                       // 水平段
    if (a[1] <= bx.y1 || a[1] >= bx.y2) return false;
    return Math.max(a[0], b[0]) > bx.x1 && Math.min(a[0], b[0]) < bx.x2;
  }
  if (a[0] === b[0]) {                       // 垂直段
    if (a[0] <= bx.x1 || a[0] >= bx.x2) return false;
    return Math.max(a[1], b[1]) > bx.y1 && Math.min(a[1], b[1]) < bx.y2;
  }
  return false;
};
let overFlag = 0;
for (const f of res.flags) {
  const fb = R.flagBox(f.x, f.y, f.rotation, f.kind, f.net);
  for (const r of res.routes) {
    if (r.net === f.net) continue;           // 自己的短线当然要接到自己的符号上
    for (let i = 0; i + 1 < r.points.length; i++) {
      if (segHitsBox(r.points[i], r.points[i + 1], fb)) {
        overFlag++;
        console.error(`    穿符号：[${r.net}] (${r.points[i]})->(${r.points[i + 1]}) ` +
                      `穿过 [${f.net}] 符号盒 (${fb.x1},${fb.y1})-(${fb.x2},${fb.y2})`);
      }
    }
  }
}
console.log(`穿过异网符号/文字的线段：${overFlag} 处`);
check(overFlag === 0, '导线不应穿过异网符号或它的网络名文字');

// ---- 7. 网格 ----
for (const r of res.routes) {
  for (const [x, y] of r.points) {
    check(Math.abs(x - Math.round(x / GRID) * GRID) < 1e-9 &&
          Math.abs(y - Math.round(y / GRID) * GRID) < 1e-9,
      `[${r.net}] 顶点 (${x},${y}) 不在网格上`);
  }
}

if (failures) {
  console.error(`\n${failures} 项失败`);
  process.exit(1);
}
console.log('\n全部通过');

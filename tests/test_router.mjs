/**
 * 布线器几何正确性单测（不依赖 EDA，node 直接跑）
 *   node tests/test_router.mjs
 *
 * 断言的是 add / createNetFlag 接口的硬契约，不是"大致正确"：
 *   1) 所有顶点在网格上
 *   2) 相邻两点水平或垂直（斜线会让 WIRE_GEOMETRY_INVALID）
 *   3) 每个引脚恰好落在折线上一次
 *   4) 元件包围盒不被穿越（属主元件的逃逸段除外）
 *   5) 电源网络（GND/VCC 类）不长线串联，而是短线 + 网络符号；符号锚点严格等于短线端点
 *   6) 符号朝向必须朝外（rotation 0/90/180/270 = 上/左/下/右），且不压到元件本体
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const src = fs.readFileSync(path.join(here, '..', 'wishcast', 'router.js'), 'utf8');
const WISHCAST_ROUTER = (new Function(src + '\nreturn WISHCAST_ROUTER;'))();

const GRID = 5;
let failures = 0;
const check = (cond, msg) => {
  if (!cond) { console.error('  FAIL ' + msg); failures++; }
};

// 真实引脚几何（v4.1.126 实测采集）：MT3608 放 (300,300)、0402 电阻放 (500,300)
// bbox 是符号库给的 bodyBBox 绝对坐标（不含引脚），真实链路由 lib_Symbol.getGeometry 提供；
// 少了它 dirOf 只能退回"相对中心"，四边出脚的符号会判错朝向。
const mt3608 = (x, y) => ({
  ref: 'U1', x, y,
  bbox: { x1: x - 25, y1: y - 12, x2: x + 25, y2: y + 12 },
  pins: [
    { pinNumber: '1', pinName: 'SW',  x: x - 40, y: y + 10 },
    { pinNumber: '2', pinName: 'GND', x: x - 40, y: y },
    { pinNumber: '3', pinName: 'FB',  x: x - 40, y: y - 10 },
    { pinNumber: '4', pinName: 'EN',  x: x + 40, y: y - 10 },
    { pinNumber: '5', pinName: 'IN',  x: x + 40, y: y },
    { pinNumber: '6', pinName: 'NC',  x: x + 40, y: y + 10 },
  ],
});
const res0402 = (ref, x, y) => ({
  ref, x, y,
  bbox: { x1: x - 15, y1: y - 5, x2: x + 15, y2: y + 5 },
  pins: [
    { pinNumber: '2', pinName: '2', x: x + 20, y },
    { pinNumber: '1', pinName: '1', x: x - 20, y },
  ],
});
const cap0402 = (ref, x, y) => res0402(ref, x, y);

// 相邻三脚同网络：模拟 STM32 的 VSS_1/2/3，验证会连成一条短线只收一个符号
const mcu = (x, y) => ({
  ref: 'U2', x, y,
  bbox: { x1: x - 30, y1: y - 15, x2: x + 30, y2: y + 25 },
  pins: [
    { pinNumber: '1', pinName: 'VSS_1', x: x - 40, y: y - 10 },
    { pinNumber: '2', pinName: 'VSS_2', x: x - 40, y: y },
    { pinNumber: '3', pinName: 'VSS_3', x: x - 40, y: y + 10 },
    { pinNumber: '4', pinName: 'VDD',   x: x - 40, y: y + 20 },
  ],
});

const components = [
  mt3608(300, 300),
  res0402('R1', 500, 300),
  cap0402('C1', 500, 400),
  res0402('R2', 700, 300),
  mcu(900, 400),
];

const nets = [
  { net: 'VIN',  pins: [{ ref: 'U1', pinNumber: '5' }, { ref: 'C1', pinNumber: '1' }] },
  { net: 'SW',   pins: [{ ref: 'U1', pinNumber: '1' }, { ref: 'R1', pinNumber: '1' }] },
  { net: 'FB',   pins: [{ ref: 'U1', pinNumber: '3' }, { ref: 'R1', pinNumber: '2' }, { ref: 'R2', pinNumber: '1' }] },
  // GND 跨四个元件：U2 的相邻三脚连成一条线收一个符号，其余引脚符号直接落在引脚上
  { net: 'GND',  pins: [
    { ref: 'U1', pinNumber: '2' }, { ref: 'C1', pinNumber: '2' }, { ref: 'R2', pinNumber: '2' },
    { ref: 'U2', pinNumber: '1' }, { ref: 'U2', pinNumber: '2' }, { ref: 'U2', pinNumber: '3' }] },
  // 电源轨：单脚也要有符号（以前单脚网络会因为 <2 被跳过，等于没接线）
  { net: '3V3',  pins: [{ ref: 'U2', pinNumber: '4' }] },
];

const res = WISHCAST_ROUTER.planRoutes({
  components: JSON.parse(JSON.stringify(components)),
  nets, grid: GRID, stub: 20,
});

const flagStats = res.stats;
console.log(`布线 ${res.stats.routed} 条折线 / ${res.stats.points} 个顶点；` +
            `电源网 ${flagStats.flagNets} 个 → 网络符号 ${flagStats.flags} 个`);
if (res.skipped.length) console.log('提示：', res.skipped);

const pinIndex = {};
for (const c of components) for (const p of c.pins) pinIndex[`${c.ref}.${p.pinNumber}`] = [p.x, p.y];

// ---- 1. 折线几何 ----
for (const r of res.routes) {
  const pts = r.points;
  const tag = `[${r.net}]`;
  check(pts.length >= 2, `${tag} 折线至少两个点`);

  for (const [x, y] of pts) {
    check(Number.isFinite(x) && Number.isFinite(y), `${tag} 坐标是有限数`);
    check(Math.abs(x - Math.round(x / GRID) * GRID) < 1e-9, `${tag} x=${x} 在网格上`);
    check(Math.abs(y - Math.round(y / GRID) * GRID) < 1e-9, `${tag} y=${y} 在网格上`);
  }
  for (let i = 0; i < pts.length - 1; i++) {
    const [x1, y1] = pts[i], [x2, y2] = pts[i + 1];
    check(x1 === x2 || y1 === y2, `${tag} 第${i}段 (${x1},${y1})->(${x2},${y2}) 不是正交段`);
    check(!(x1 === x2 && y1 === y2), `${tag} 第${i}段 零长度`);
  }
}

// ---- 2. 引脚覆盖 ----
// 信号网络：每条折线自己覆盖全部引脚；电源网络：允许"引脚上直接放符号"而不画线
const isFlagNet = (net) => !!WISHCAST_ROUTER.flagKindOf(net);
for (const n of nets) {
  if (isFlagNet(n.net)) continue;
  for (const want of n.pins) {
    const key = `${want.ref}.${want.pinNumber}`;
    const xy = pinIndex[key];
    const rs = res.routes.filter((r) => r.net === n.net);
    let occ = 0;
    for (const r of rs) occ += r.points.filter(([x, y]) => x === xy[0] && y === xy[1]).length;
    check(occ === 1, `[${n.net}] 引脚 ${key}(${xy}) 在折线上出现 ${occ} 次（应为 1）`);
  }
}

// ---- 3. 电源网络：每个引脚一段短线，符号必须落在线端 ----
// "同网络只能 add 一次"是**源数据层 add** 的限制；现在走业务层 create，
// 同名但不相接的线各成一组（probe_same 实测），所以可以每个引脚都引一段。
for (const n of nets) {
  if (!isFlagNet(n.net)) continue;
  const rs = res.routes.filter((r) => r.net === n.net);
  for (const r of rs) {
    check(r.points.length <= 8, `[${n.net}] 电源折线有 ${r.points.length} 个顶点（应是一串相邻脚 + 一段引出）`);
    const last = r.points[r.points.length - 1];
    const has = res.flags.some((f) => f.net === n.net && f.x === last[0] && f.y === last[1]);
    check(has, `[${n.net}] 折线末端 (${last}) 没有对应的网络符号`);
  }
  // 每个引脚要么在折线上，要么脚上正好有一个符号
  for (const want of n.pins) {
    const key = `${want.ref}.${want.pinNumber}`;
    const xy = pinIndex[key];
    const onRoute = rs.some((r) => r.points.some(([x, y]) => x === xy[0] && y === xy[1]));
    const hasFlag = res.flags.some((f) => f.net === n.net && f.x === xy[0] && f.y === xy[1]);
    check(onRoute || hasFlag, `[${n.net}] 引脚 ${key}(${xy}) 既不在折线上也没有符号`);
  }
}
for (const f of res.flags) {
  check([0, 90, 180, 270].includes(f.rotation), `[${f.net}] rotation=${f.rotation} 非法`);
  const anchored = res.routes.some((r) => {
    if (r.net !== f.net) return false;
    const last = r.points[r.points.length - 1];
    return last[0] === f.x && last[1] === f.y;
  }) || Object.values(pinIndex).some(([x, y]) => x === f.x && y === f.y);
  check(anchored, `[${f.net}] 符号 (${f.x},${f.y}) 既不在折线末端也不在引脚上`);
}

// ---- 4. 符号朝向朝外，且占位（含网络名文字）不压元件本体 ----
// 方向与占位用实测几何（probe_flag / probe_flag3，v4.1.126）：
//   Ground：rot 0=向 -y、90=向 -x、180=向 +y、270=向 +x
//   Power ：与 Ground 正好差 180°
//   符号本体 Ground 20×20 / Power 10×10，网络名文字在符号远端之外（far=29 / 18）
const boxOfComp = (c) => c.bbox || (() => {
  const xs = c.pins.map((p) => p.x), ys = c.pins.map((p) => p.y);
  return { x1: Math.min(...xs) - 2, y1: Math.min(...ys) - 2, x2: Math.max(...xs) + 2, y2: Math.max(...ys) + 2 };
})();
const compBoxes = components.map((c) => ({ ref: c.ref, ...boxOfComp(c) }));
const hitBox = (a, b) => a.x1 < b.x2 && b.x1 < a.x2 && a.y1 < b.y2 && b.y1 < a.y2;
const MIN_PIN_DIST = 40;
const allPins = components.flatMap((c) => c.pins.map((p) => [p.x, p.y]));
for (const f of res.flags) {
  const d = WISHCAST_ROUTER.flagDirOf(f.rotation, f.kind);
  const owner = res.routes.find((r) => r.net === f.net &&
    r.points[r.points.length - 1][0] === f.x && r.points[r.points.length - 1][1] === f.y);
  if (owner && owner.points.length >= 2) {
    const prev = owner.points[owner.points.length - 2];
    const vx = f.x - prev[0], vy = f.y - prev[1];
    check(vx * d[0] + vy * d[1] >= 0,
      `[${f.net}] 符号 (${f.x},${f.y}) 朝向反了：伸出方向 ${d}，出线方向 (${vx},${vy})`);
  }
  const b = WISHCAST_ROUTER.flagBox(f.x, f.y, f.rotation, f.kind, f.net);
  for (const cb of compBoxes) {
    check(!hitBox(b, cb), `[${f.net}] 符号占位（含文字）压到了 ${cb.ref} 本体`);
  }
  check(b.x1 >= 0 && b.x2 <= 1169 && b.y1 >= 0 && b.y2 <= 826,
    `[${f.net}] 符号占位越出图纸 (${b.x1},${b.y1})-(${b.x2},${b.y2})`);
  for (const [px, py] of allPins) {
    check((px - f.x) ** 2 + (py - f.y) ** 2 >= MIN_PIN_DIST ** 2,
      `[${f.net}] 符号锚点 (${f.x},${f.y}) 离引脚 (${px},${py}) 不足 ${MIN_PIN_DIST}（会压引脚名）`);
  }
}

// ---- 4b. 标签文字盒：不压元件、不压符号、互不重叠、锚点离引脚够远 ----
const segVerticalAt = (r, xy) => {
  for (let i = 0; i + 1 < r.points.length; i++) {
    const [x1, y1] = r.points[i], [x2, y2] = r.points[i + 1];
    if (x1 === x2 && xy[0] === x1 && xy[1] >= Math.min(y1, y2) && xy[1] <= Math.max(y1, y2)) return true;
  }
  return false;
};
const labelRecs = [];
for (const r of res.routes) {
  if (!r.label) continue;
  const vert = segVerticalAt(r, r.label);
  labelRecs.push({ net: r.net, xy: r.label, vert,
                   box: WISHCAST_ROUTER.labelBox(r.label[0], r.label[1], r.net.length, vert) });
}
for (const L of labelRecs) {
  for (const cb of compBoxes) check(!hitBox(L.box, cb), `[${L.net}] 标签文字压到 ${cb.ref} 本体`);
  for (const f of res.flags) {
    const fb = WISHCAST_ROUTER.flagBox(f.x, f.y, f.rotation, f.kind, f.net);
    check(!hitBox(L.box, fb), `[${L.net}] 标签文字压到 [${f.net}] 的网络符号`);
  }
  for (const [px, py] of allPins) {
    check((px - L.xy[0]) ** 2 + (py - L.xy[1]) ** 2 >= MIN_PIN_DIST ** 2,
      `[${L.net}] 标签锚点 (${L.xy}) 离引脚 (${px},${py}) 不足 ${MIN_PIN_DIST}`);
  }
}
for (let i = 0; i < labelRecs.length; i++) {
  for (let j = i + 1; j < labelRecs.length; j++) {
    check(!hitBox(labelRecs[i].box, labelRecs[j].box),
      `[${labelRecs[i].net}] 与 [${labelRecs[j].net}] 的标签文字重叠`);
  }
}
console.log(`标签文字盒：${labelRecs.length} 个，重叠 0 处`);

// ---- 5. 相邻三脚同网络只收一个符号 ----
const u2gnd = res.routes.filter((r) => r.net === 'GND' && r.points.some(([x]) => x === 860));
check(u2gnd.length === 1, `U2 相邻三脚应连成 1 条短线，实际 ${u2gnd.length} 条`);
const u2flags = res.flags.filter((f) => f.net === 'GND' && f.x < 880 && f.x > 800);
check(u2flags.length === 1, `U2 相邻三脚应只收 1 个地符号，实际 ${u2flags.length} 个`);

// ---- 6. 跨网络共线重叠 ----
const segs = [];
for (const r of res.routes) {
  for (let i = 0; i < r.points.length - 1; i++) {
    segs.push({ net: r.net, a: r.points[i], b: r.points[i + 1] });
  }
}
let overlap = 0;
for (let i = 0; i < segs.length; i++) {
  for (let j = i + 1; j < segs.length; j++) {
    const s = segs[i], t = segs[j];
    if (s.net === t.net) continue;
    const hor = s.a[1] === s.b[1] && t.a[1] === t.b[1] && s.a[1] === t.a[1];
    const ver = s.a[0] === s.b[0] && t.a[0] === t.b[0] && s.a[0] === t.a[0];
    if (!hor && !ver) continue;
    const axis = hor ? 1 : 0;
    const lo = Math.max(Math.min(s.a[axis], s.b[axis]), Math.min(t.a[axis], t.b[axis]));
    const hi = Math.min(Math.max(s.a[axis], s.b[axis]), Math.max(t.a[axis], t.b[axis]));
    if (hi - lo > 0) overlap++;
  }
}
console.log(`跨网络共线重叠：${overlap} 处`);
check(overlap === 0, '不应存在跨网络共线重叠');

// ---- 7. 信号网络：两脚网优先真直连（kind='direct'），其余短线+同名标签（kind='tag'）----
// 直连是人画图的习惯（D+/D-/TXD 这类两点网一根导线连过去，不再两短线各挂一标签）；
// 前提是"逃逸点 -> 逃逸点"存在代价 0 的正交通道（不穿元件、不压引脚/符号、不共线重叠）。
// 标签即连通（probe_label2 验证）：直连网的命名仍由锚点落在导线上的同名标签完成。
const labelOf = (r) => r.label;
const segHasPoint = (r, xy) => {
  for (let i = 0; i + 1 < r.points.length; i++) {
    const [x1, y1] = r.points[i], [x2, y2] = r.points[i + 1];
    if (x1 === x2 && xy[0] === x1 && xy[1] >= Math.min(y1, y2) && xy[1] <= Math.max(y1, y2)) return true;
    if (y1 === y2 && xy[1] === y1 && xy[0] >= Math.min(x1, x2) && xy[0] <= Math.max(x1, x2)) return true;
  }
  return false;
};
for (const n of nets) {
  if (isFlagNet(n.net)) continue;
  const rs = res.routes.filter((r) => r.net === n.net);
  check(rs.length >= 1, `[${n.net}] 信号网一条短线都没有`);
  const twoPin = n.pins.length === 2;
  for (const r of rs) {
    if (r.kind === 'direct') {
      // 直连契约：只属于两脚网、单条折线、端点精确等于两个引脚、标签锚点在导线内部
      check(twoPin, `[${n.net}] 非两脚网络出现 kind=direct`);
      check(rs.length === 1, `[${n.net}] 直连网络应只有 1 条折线，实际 ${rs.length}`);
      if (twoPin) {
        const xyA = pinIndex[`${n.pins[0].ref}.${n.pins[0].pinNumber}`];
        const xyB = pinIndex[`${n.pins[1].ref}.${n.pins[1].pinNumber}`];
        const ends = [r.points[0], r.points[r.points.length - 1]];
        const hasA = ends.some(([x, y]) => x === xyA[0] && y === xyA[1]);
        const hasB = ends.some(([x, y]) => x === xyB[0] && y === xyB[1]);
        check(hasA && hasB, `[${n.net}] 直连折线端点必须精确等于两个引脚坐标`);
      }
      if (Array.isArray(r.label)) {
        check(segHasPoint(r, r.label), `[${n.net}] 直连标签锚点 (${r.label}) 不在导线上`);
        const ends = [r.points[0], r.points[r.points.length - 1]];
        const atPin = ends.some(([x, y]) => x === r.label[0] && y === r.label[1]);
        check(!atPin, `[${n.net}] 直连标签锚点不应贴在引脚上（实测会静默失败）`);
        for (const other of nets) {
          if (other.net === n.net) continue;
          for (const w of other.pins) {
            const xy = pinIndex[`${w.ref}.${w.pinNumber}`];
            check(!(xy[0] === r.label[0] && xy[1] === r.label[1]),
              `[${n.net}] 标签锚点落在别的网络 [${other.net}] 引脚 ${w.ref}.${w.pinNumber} 上`);
          }
        }
      }
    } else {
      check(r.kind === 'tag', `[${n.net}] 信号线 kind=${r.kind}（应为 tag 或 direct）`);
      check(r.points.length <= 3, `[${n.net}] tag 短线有 ${r.points.length} 个顶点（应 ≤3）`);
      const lab = labelOf(r);
      // 标签可以因"周边无空位"缺失，但只要有，就必须落在网格上并与线端重合
      if (Array.isArray(lab)) {
        const last = r.points[r.points.length - 1];
        check(lab[0] === last[0] && lab[1] === last[1], `[${n.net}] 标签锚点应与线端重合`);
        check(Math.abs(lab[0] - Math.round(lab[0] / GRID) * GRID) < 1e-9 &&
              Math.abs(lab[1] - Math.round(lab[1] / GRID) * GRID) < 1e-9, `[${n.net}] 标签锚点不在网格上`);
        // 锚点压到别的网络的引脚 = 直接把两个网络接一起
        for (const other of nets) {
          if (other.net === n.net) continue;
          for (const w of other.pins) {
            const xy = pinIndex[`${w.ref}.${w.pinNumber}`];
            check(!(xy[0] === lab[0] && xy[1] === lab[1]),
              `[${n.net}] 标签锚点落在别的网络 [${other.net}] 引脚 ${w.ref}.${w.pinNumber} 上`);
          }
        }
      }
    }
  }
}
// 不同网络的标签锚点不能重合（同名才是同一网，异名重合会把两个网接起来）
const anchors = [];
for (const r of res.routes) if (r.label) anchors.push({ net: r.net, xy: r.label });
for (let i = 0; i < anchors.length; i++) {
  for (let j = i + 1; j < anchors.length; j++) {
    if (anchors[i].net === anchors[j].net) continue;
    check(!(anchors[i].xy[0] === anchors[j].xy[0] && anchors[i].xy[1] === anchors[j].xy[1]),
      `[${anchors[i].net}] 与 [${anchors[j].net}] 的标签锚点重合于 (${anchors[i].xy})`);
  }
}

if (failures) {
  console.error(`\n${failures} 项失败`);
  process.exit(1);
}
console.log('\n全部通过');

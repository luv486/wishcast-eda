/**
 * 多脚网络 T 形干线真实连线单测（不依赖 EDA，node 直接跑）
 *   node tests/test_router_bus.mjs
 *
 * 目标：锁住 busWiring 开关的契约
 *   1) 不开 busWiring：与老行为一致（stats.busNets 不存在、routes 无 bus 标记）
 *   2) 打开后 ≥3 脚同网：一条 bus=true 路由、segments 全是网格上的正交段、
 *      每段在图纸可用区内且不穿标题栏禁区
 *   3) 该网络全部引脚都落在线段端点上（整棵树电气连通）
 *   4) 命名只挂一处：电源网 1 个符号、信号网 1 个标签且标签点在线上、离引脚 >=40
 *   5) 整棵树段与段连通（单一连通分量）
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const src = fs.readFileSync(path.join(here, '..', 'wishcast', 'router.js'), 'utf8');
const WISHCAST_ROUTER = (new Function(src + '\nreturn WISHCAST_ROUTER;'))();

const GRID = 5;
const PAGE = { w: 1169, h: 826 };
const TITLE_BOX = { x1: 450, y1: 30, x2: 1170, y2: 245 };
const MIN_PIN_DIST = 40;
let failures = 0;
const check = (cond, msg) => {
  if (!cond) { console.error('  FAIL ' + msg); failures++; }
};
const onGrid = (v) => Math.abs(v - Math.round(v / GRID) * GRID) < 1e-9;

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
const components = [
  mt3608(300, 300),
  res0402('R1', 500, 300),
  res0402('C1', 500, 400),
  res0402('R2', 700, 300),
  res0402('C2', 900, 400),
];
// 注意：同一元件同一侧的相邻引脚逃逸列相同，两条不同网络的总线若共用逃逸列
// 子树会互相挡住（现实中会有一条退回老画法），所以夹具把两个总线网的逃逸列错开
const nets = [
  { net: 'VIN', pins: [{ ref: 'U1', pinNumber: '5' }, { ref: 'C1', pinNumber: '1' }] },
  { net: 'SW',  pins: [{ ref: 'U1', pinNumber: '1' }, { ref: 'R1', pinNumber: '1' }] },
  // 三脚信号网：应走 T 形干线 + 1 个标签
  { net: 'FB',  pins: [{ ref: 'U1', pinNumber: '3' }, { ref: 'R1', pinNumber: '2' },
                       { ref: 'R2', pinNumber: '1' }] },
  // 三脚电源轨网：应走 T 形干线 + 1 个 Power 符号
  { net: '3V3', pins: [{ ref: 'C1', pinNumber: '2' }, { ref: 'R2', pinNumber: '2' },
                       { ref: 'C2', pinNumber: '1' }] },
];
const pinIndex = {};
for (const c of components) for (const p of c.pins) pinIndex[`${c.ref}.${p.pinNumber}`] = [p.x, p.y];

const run = (busWiring) => WISHCAST_ROUTER.planRoutes({
  components: JSON.parse(JSON.stringify(components)),
  nets: JSON.parse(JSON.stringify(nets)),
  grid: GRID, stub: 20, page: PAGE, busWiring,
});

// ---------- 1) 关掉开关：老行为 ----------
console.log('[1] busWiring 关闭保持老行为');
{
  const off = run(false);
  check(off.stats.busNets === undefined, '关闭时 stats.busNets 不应出现');
  check(off.routes.every((r) => !r.bus), '关闭时不应出现 bus 路由');
  check(off.routes.every((r) => Array.isArray(r.points) && r.points.length >= 2), '关闭时每条路由仍有 points');
}

// ---------- 2~5) 打开开关：T 形干线 ----------
console.log('[2] busWiring 打开：T 形干线几何与连通');
const on = run(true);
check((on.stats.busNets || 0) >= 2, `应有 >=2 个总线网，实际 ${on.stats.busNets}`);
check((on.stats.busSegs || 0) > 0, `应有总线段，实际 ${on.stats.busSegs}`);

const busRoutes = on.routes.filter((r) => r.bus);
check(busRoutes.length === (on.stats.busNets || 0), '每条 bus 路由对应一个 busNets 计数');
for (const r of busRoutes) {
  const tag = `[${r.net}]`;
  check(Array.isArray(r.segments) && r.segments.length > 0, `${tag} 必须有 segments`);
  check(Array.isArray(r.points) && r.points.length === 0, `${tag} points 应为空`);
  const ends = [];
  for (const s of r.segments) {
    const [x1, y1, x2, y2] = s;
    check([x1, y1, x2, y2].every(Number.isFinite), `${tag} 段坐标有限`);
    check([x1, y1, x2, y2].every(onGrid), `${tag} 段端点落在 ${GRID} 网格上: ${s}`);
    check(x1 === x2 || y1 === y2, `${tag} 段必须正交: ${s}`);
    check(!(x1 === x2 && y1 === y2), `${tag} 零长段`);
    check(Math.min(x1, x2) >= 20 && Math.max(x1, x2) <= PAGE.w - 20 &&
          Math.min(y1, y2) >= 20 && Math.max(y1, y2) <= PAGE.h - 20, `${tag} 段越出图纸可用区: ${s}`);
    // 不穿标题栏禁区内部（贴边不算）
    const horiz = y1 === y2;
    const hitsTitle = horiz
      ? (y1 > TITLE_BOX.y1 && y1 < TITLE_BOX.y2 &&
         Math.max(x1, x2) > TITLE_BOX.x1 && Math.min(x1, x2) < TITLE_BOX.x2)
      : (x1 > TITLE_BOX.x1 && x1 < TITLE_BOX.x2 &&
         Math.max(y1, y2) > TITLE_BOX.y1 && Math.min(y1, y2) < TITLE_BOX.y2);
    check(!hitsTitle, `${tag} 段穿进标题栏禁区: ${s}`);
    ends.push([x1, y1], [x2, y2]);
  }
  // 整棵树单一连通分量（并查集）
  const keyOf = (p) => `${p[0]},${p[1]}`;
  const parent = {};
  const find = (k) => { while (parent[k] !== k) { parent[k] = parent[parent[k]]; k = parent[k]; } return k; };
  const union = (a, b) => { parent[find(a)] = find(b); };
  for (const s of r.segments) {
    const ka = `${s[0]},${s[1]}`, kb = `${s[2]},${s[3]}`;
    if (parent[ka] === undefined) parent[ka] = ka;
    if (parent[kb] === undefined) parent[kb] = kb;
    union(ka, kb);
  }
  const roots = new Set(Object.keys(parent).map(find));
  check(roots.size === 1, `${tag} 段应连成 1 个连通分量，实际 ${roots.size}`);

  // 该网络每个引脚都必须是某段的端点
  const netDef = nets.find((n) => n.net === r.net);
  check(!!netDef, `${tag} 网络应在输入里`);
  for (const pin of (netDef ? netDef.pins : [])) {
    const [px, py] = pinIndex[`${pin.ref}.${pin.pinNumber}`];
    check(ends.some((e) => e[0] === px && e[1] === py),
      `${tag} 引脚 ${pin.ref}.${pin.pinNumber} (${px},${py}) 不是任何总线段的端点`);
  }
}

// ---------- 3) 命名只挂一处 ----------
console.log('[3] 每棵树只挂 1 个命名对象');
{
  // GND：地网不走总线（专业原理图惯例：每脚就地一个地符号），不在此断言
  // 三脚电源轨网 3V3：应走 T 形干线 + 1 个 Power 符号（只挂一个，不再每脚一个）
  const p3 = busRoutes.find((r) => r.net === '3V3');
  check(!!p3, '3V3 应走总线');
  const p3Flags = on.flags.filter((f) => f.net === '3V3');
  check(p3Flags.length === 1, `3V3 总线网应只有 1 个符号，实际 ${p3Flags.length}`);
  check(p3Flags[0].kind === 'pwr' && p3Flags[0].type === 'Power', '3V3 符号应为 Power');
  // 该符号锚点必须落在总线树的某个线段上（锚点=干线顶点，拓扑上接触）
  const fx = p3Flags[0].x, fy = p3Flags[0].y;
  const flagOnSeg = p3.segments.some(([x1, y1, x2, y2]) =>
    y1 === y2 ? (fy === y1 && fx >= Math.min(x1, x2) && fx <= Math.max(x1, x2))
              : (fx === x1 && fy >= Math.min(y1, y2) && fy <= Math.max(y1, y2)));
  check(flagOnSeg, `3V3 符号锚点 (${fx},${fy}) 不在任何总线线段上`);
  // 地网若出现（本夹具没给 GND 引脚）保持原行为；这里断言 GND 不走 bus
  check(!busRoutes.some((r) => r.net === 'GND'), 'GND 不应走总线');
  const fb = busRoutes.find((r) => r.net === 'FB');
  check(!!fb, 'FB 应走总线');
  check(on.flags.every((f) => f.net !== 'FB'), 'FB 是信号网，不应放电源符号');
  check(Array.isArray(fb.label) && fb.label.length === 2, 'FB 总线应有 1 个标签锚点');
  check(on.routes.filter((r) => r.net === 'FB' && r.label).length === 1, 'FB 标签只挂一次');
  // 标签点必须落在某段上（内部或端点）
  const lx = fb.label[0], ly = fb.label[1];
  const onSeg = fb.segments.some(([x1, y1, x2, y2]) =>
    y1 === y2 ? (ly === y1 && lx >= Math.min(x1, x2) && lx <= Math.max(x1, x2))
              : (lx === x1 && ly >= Math.min(y1, y2) && ly <= Math.max(y1, y2)));
  check(onSeg, `FB 标签 (${lx},${ly}) 不在任何干线/支线段上`);
  // 标签离任意引脚 >= MIN_PIN_DIST
  for (const k in pinIndex) {
    const [px, py] = pinIndex[k];
    check((px - lx) ** 2 + (py - ly) ** 2 >= MIN_PIN_DIST ** 2,
      `FB 标签离引脚 ${k} 太近 (<${MIN_PIN_DIST})`);
  }
}

// ---------- 4) 异网线不交叉不共线 ----------
console.log('[4] 异网交叉 / 共线');
{
  const allSegs = [];
  for (const r of on.routes) {
    if (r.bus) {
      for (const s of r.segments) allSegs.push({ net: r.net, a: [s[0], s[1]], b: [s[2], s[3]] });
    } else {
      const pts = r.points || [];
      for (let i = 0; i + 1 < pts.length; i++) allSegs.push({ net: r.net, a: pts[i], b: pts[i + 1] });
    }
  }
  const cross = (a, b, c, d) => {
    if (a[1] === b[1] && c[0] === d[0]) {
      return Math.min(a[0], b[0]) < c[0] && c[0] < Math.max(a[0], b[0]) &&
             Math.min(c[1], d[1]) < a[1] && a[1] < Math.max(c[1], d[1]);
    }
    if (a[0] === b[0] && c[1] === d[1]) {
      return Math.min(c[0], d[0]) < a[0] && a[0] < Math.max(c[0], d[0]) &&
             Math.min(a[1], b[1]) < c[1] && c[1] < Math.max(a[1], b[1]);
    }
    return false;
  };
  let nCross = 0, nOverlap = 0;
  for (let i = 0; i < allSegs.length; i++) {
    for (let j = i + 1; j < allSegs.length; j++) {
      const s = allSegs[i], t = allSegs[j];
      if (s.net === t.net) continue;
      if (cross(s.a, s.b, t.a, t.b)) nCross++;
      if (s.a[1] === s.b[1] && t.a[1] === t.b[1] && s.a[1] === t.a[1]) {
        if (Math.min(Math.max(s.a[0], s.b[0]), Math.max(t.a[0], t.b[0])) >
            Math.max(Math.min(s.a[0], s.b[0]), Math.min(t.a[0], t.b[0]))) nOverlap++;
      }
      if (s.a[0] === s.b[0] && t.a[0] === t.b[0] && s.a[0] === t.a[0]) {
        if (Math.min(Math.max(s.a[1], s.b[1]), Math.max(t.a[1], t.b[1])) >
            Math.max(Math.min(s.a[1], s.b[1]), Math.min(t.a[1], t.b[1]))) nOverlap++;
      }
    }
  }
  check(nCross === 0, `异网十字交叉 ${nCross} 处`);
  check(nOverlap === 0, `异网共线重叠 ${nOverlap} 处`);
}

// ---------- 5) 搭线防护：中段引脚不拉穿脚干线 + segMeet ----------
console.log('[5] 中段引脚拒绝穿脚干线（T 形搭线防护）');
{
  // U1.5(VIN) 在右侧 4/5/6 三脚的中段：逃逸列与相邻引脚相同。
  // 总线竖线沿该列拉会从相邻脚的逃逸端点正中穿过（真机实测：EDA 把搭线的
  // 两个网络并成一个 → 引脚复核 24/26 → 触发自愈）。必须退回每脚一个电源符号。
  const comps2 = JSON.parse(JSON.stringify(components));
  const nets2 = [{ net: 'VIN', pins: [
    { ref: 'U1', pinNumber: '5' }, { ref: 'C1', pinNumber: '1' }, { ref: 'C2', pinNumber: '1' },
  ] }];
  const p2 = WISHCAST_ROUTER.planRoutes({
    components: comps2, nets: nets2, grid: GRID, stub: 20, page: PAGE, busWiring: true,
  });
  check(!p2.routes.some((r) => r.bus), '中段引脚(U1.5)不应走 T 形干线');
  check(p2.stats.busNets === undefined, '被挡时不应记 busNets');
  check(p2.flags.filter((f) => f.net === 'VIN').length === 3, '应退回每脚 1 个 Power 符号');
  // segMeet：严格十字=1，T 形搭线/共线重叠/共享端点=2（电气连通，要重罚）
  check(WISHCAST_ROUTER.segMeet([0, 0], [20, 0], [10, -10], [10, 10]) === 1, '严格十字应为 1');
  check(WISHCAST_ROUTER.segMeet([0, 0], [20, 0], [10, 0], [10, 20]) === 2, 'T 形搭线应为 2');
  check(WISHCAST_ROUTER.segMeet([0, 0], [20, 0], [20, 0], [30, 0]) === 2, '共享端点应为 2');
  check(WISHCAST_ROUTER.segMeet([0, 0], [20, 0], [25, -10], [25, 10]) === 0, '不相交应为 0');
}

// ---------- 6) 行间候选 + 零交叉优先、严格十字回退（真机回读夹具 buck/boost） ----------
console.log('[6] 行间候选与严格十字回退（buck/boost 真机几何夹具）');
{
  const load = (name) => JSON.parse(fs.readFileSync(
    path.join(here, 'fixtures', name + '_bus_payload.json'), 'utf8'));
  const summarize = (out) => {
    const segs = [];
    for (const r of out.routes) {
      if (r.bus) {
        for (const s of r.segments) segs.push({ net: r.net, a: [s[0], s[1]], b: [s[2], s[3]] });
      } else {
        const pts = r.points || [];
        for (let i = 0; i + 1 < pts.length; i++) segs.push({ net: r.net, a: pts[i], b: pts[i + 1] });
      }
    }
    let cross = 0, meet = 0;
    for (let i = 0; i < segs.length; i++) {
      for (let j = i + 1; j < segs.length; j++) {
        if (segs[i].net === segs[j].net) continue;
        const m = WISHCAST_ROUTER.segMeet(segs[i].a, segs[i].b, segs[j].a, segs[j].b);
        if (m === 1) cross++;
        if (m === 2) meet++;
      }
    }
    return { cross, meet };
  };

  // buck 真机几何按第三版附属行顺序（R_COMP, C_COMP, R_FB2, C_OUT, R_FB1）重排：
  // R_FB1 的 FB 脚朝右（最右端外侧），FB 支线不再穿 SW/VOUT 两条干线 ->
  // 三棵总线树不变（FB9/SW12/VOUT9），十字交叉从 4 处降到 1 处（仅 R_FB2 支线）；
  // 搭接/共线（segMeet=2）必须仍为 0（电气安全）。
  const buck = WISHCAST_ROUTER.planRoutes(load('buck'));
  check(buck.stats.busNets === 3, `buck 应有 3 条总线，实际 ${buck.stats.busNets}`);
  const buckBus = {};
  for (const r of buck.routes) if (r.bus) buckBus[r.net] = r.segments.length;
  check(buckBus.FB === 9 && buckBus.SW === 12 && buckBus.VOUT === 9,
        `buck 总线段数应 FB9/SW12/VOUT9，实际 ${JSON.stringify(buckBus)}`);
  const sb = summarize(buck);
  check(sb.cross === 1, `buck 应只剩 1 处严格十字，实际 ${sb.cross}`);
  check(sb.meet === 0, `buck 不得出现搭线/共线（segMeet=2），实际 ${sb.meet}`);
  check(buck.routes.filter((r) => !r.bus && r.kind === 'tag' && r.net === 'FB').length === 0,
        'buck FB 已成树，不应再退回 3 个孤立标签');

  // boost7 真机几何 + D1 旋转 180°：靠行间候选（两行之间 y=365 等）VOUT 可零交叉成树，
  // 且优先选零交叉方案（不触发十字回退）-> VIN10/VOUT9/SW9 共 28 段、0 交叉、0 搭线。
  const boost = WISHCAST_ROUTER.planRoutes(load('boost'));
  check(boost.stats.busNets === 3, `boost 应有 3 条总线，实际 ${boost.stats.busNets}`);
  const boostBus = {};
  for (const r of boost.routes) if (r.bus) boostBus[r.net] = r.segments.length;
  check(boostBus.VIN === 10 && boostBus.VOUT === 9 && boostBus.SW === 9,
        `boost 总线段数应 VIN10/VOUT9/SW9，实际 ${JSON.stringify(boostBus)}`);
  const sbo = summarize(boost);
  check(sbo.cross === 0, `boost 应零交叉，实际 ${sbo.cross}`);
  check(sbo.meet === 0, `boost 不得搭线/共线，实际 ${sbo.meet}`);
}

// ---------- 7) 多脚信号网 bus 不成树时的「局部直连」兜底（CH340 真机夹具） ----------
console.log('[7] 3 脚信号网不成树时的局部直连（串口板 UDP/UDN）');
{
  // uart4 真机几何按新主行布局（J1→U1→J2→C_VCC，CC/C_V3 在第二行）重排后的夹具：
  // Type-C 的 DP1/D+、DN2/D- 同高成直线，应直连成真导线（各 1 条 direct + 1 个补标签），
  // 而不是 UDP/UDN 各 3 个孤立标签；且优先跨器件那一对（J1↔U1），不是 J1 的 DN1/DN2 互连。
  const loadU = (name) => JSON.parse(fs.readFileSync(
    path.join(here, 'fixtures', name + '_bus_payload.json'), 'utf8'));
  const uart = WISHCAST_ROUTER.planRoutes(loadU('uart'));
  const byNet = (net, kind) => uart.routes.filter((r) => r.net === net && r.kind === kind);
  const hasPt = (pts, x, y) => (pts || []).some((p) => p[0] === x && p[1] === y);
  for (const [net, y, px] of [['UDP', 445, 220], ['UDN', 435, 220]]) {
    const dir = byNet(net, 'direct');
    check(dir.length === 1, `${net} 应有 1 条直连，实际 ${dir.length}`);
    if (dir.length) {
      // J1 引脚 (220,y) → U1.D+/D- 引脚 (560,y)：同高直线，首尾都落在引脚上
      check(hasPt(dir[0].points, px, y) && hasPt(dir[0].points, 560, y),
            `${net} 直连应连上 J1(${px},${y}) 与 U1(560,${y})，实际 ${JSON.stringify(dir[0].points)}`);
      check(Array.isArray(dir[0].label), `${net} 直连线上必须挂 1 个标签`);
      const ys = new Set(dir[0].points.map((p) => p[1]));
      check(ys.size === 1, `${net} 直连应是一条水平直线，实际 y 值 ${[...ys]}`);
    }
    const tags = byNet(net, 'tag');
    check(tags.length === 1, `${net} 剩余 1 只脚应补 1 个标签，实际 ${tags.length}`);
  }
  check(uart.stats.directWired === 3, `应共 3 条直连（UDP+UDN+CC_1），实际 ${uart.stats.directWired}`);
  check((uart.stats.labelWarns || 0) === 0, `不应出现贴引脚标签，实际 labelWarns=${uart.stats.labelWarns}`);
  check(uart.skipped.length === 0, `不应有 skipped，实际 ${JSON.stringify(uart.skipped)}`);
  // 导线交叉/搭线：直连不引入十字交叉或搭线
  const segsU = [];
  for (const r of uart.routes) {
    if (r.segments) {
      for (const s of r.segments) segsU.push({ net: r.net, a: [s[0], s[1]], b: [s[2], s[3]] });
    } else {
      const pts = r.points || [];
      for (let i = 0; i + 1 < pts.length; i++) segsU.push({ net: r.net, a: pts[i], b: pts[i + 1] });
    }
  }
  let xU = 0, mU = 0;
  for (let i = 0; i < segsU.length; i++) {
    for (let j = i + 1; j < segsU.length; j++) {
      if (segsU[i].net === segsU[j].net) continue;
      const mm = WISHCAST_ROUTER.segMeet(segsU[i].a, segsU[i].b, segsU[j].a, segsU[j].b);
      if (mm === 1) xU++;
      if (mm === 2) mU++;
    }
  }
  check(xU === 0, `串口板不应有十字交叉，实际 ${xU}`);
  check(mU === 0, `串口板不应有搭线/共线，实际 ${mU}`);
}

if (failures) {
  console.error(`\n${failures} 项失败`);
  process.exit(1);
}
console.log('\n全部通过');

// 缝合过孔落点的点验：gndAnchorClearAt / pickGndAnchorSpot 从 pcb_stage.js 按锚点截取，不复制粘贴。
//
// 背景（2026-12-18 boost_v3/v7 缺面根因）：底铜没有任何 GND 连接点 → 整片是孤岛被当死铜删掉。
// 修法是在净空最大处补一个 GND 通孔当锚点（先原型验证：v3 打孔后两面 [1,2]、DRC 0 条）。
// 这里钉住落点判据：不能贴板边、不能压焊盘/槽/走线/过孔，没位置就不打（spot=null）而不是硬塞。
import fs from 'node:fs';

const src = fs.readFileSync('wishcast/js/pcb_stage.js', 'utf8');
const i0 = src.indexOf('const boxGap = (box, x, y) =>');
const i1 = src.indexOf('const preRouteEscapes');
if (i0 < 0 || i1 <= i0) {
  console.error('FAIL: 找不到纯几何段（boxGap / preRouteEscapes）');
  process.exit(1);
}
const seg = src.slice(i0, i1);
const { gndAnchorClearAt, pickGndAnchorSpot } =
  new Function(seg + '; return { gndAnchorClearAt, pickGndAnchorSpot };')();

let fail = 0;
const eq = (what, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) { fail++; console.log(`  FAIL ${what}: got=${JSON.stringify(got)} want=${JSON.stringify(want)}`); }
  else console.log(`  ok   ${what} = ${JSON.stringify(got)}`);
};
const near = (what, got, want, tol = 0.02) => {
  const ok = typeof got === 'number' && Math.abs(got - want) <= tol;
  if (!ok) { fail++; console.log(`  FAIL ${what}: got=${got} want≈${want}`); }
  else console.log(`  ok   ${what} = ${got}`);
};

const VIA_R = 23.62 / 2;   // 11.81
const EMPTY = { pads: [], slots: [], segs: [], vias: [] };
const rect = [0, 0, 1000, 800];

// ① 空板：最佳点应在中间（到最近板边 400mil），净空 = 400 − viaR
const a = pickGndAnchorSpot(rect, EMPTY, VIA_R, 30, 20, 5);
eq('空板有落点', a.spot !== null, true);
near('空板最佳净空', a.spot.clear, 400 - VIA_R);
eq('落点在板内且避开边距', a.spot.x >= 30 && a.spot.x <= 970 && a.spot.y >= 30 && a.spot.y <= 770, true);
eq('扫描网格非空', a.scanned > 1000, true);

// ② 太小放不下：板框缩到 50×50，减掉两侧 30mil 边距后没有网格点
const b = pickGndAnchorSpot([0, 0, 50, 50], EMPTY, VIA_R, 30, 20, 5);
eq('小板无落点', b.spot, null);
eq('小板 best 也空', b.best, null);

// ③ 中央有焊盘：落点必须避开焊盘，且净空仍达标
const pad = [[400, 300, 600, 500]];
const c = pickGndAnchorSpot(rect, { ...EMPTY, pads: pad }, VIA_R, 30, 20, 5);
eq('有焊盘仍有落点', c.spot !== null, true);
eq('落点不在焊盘里', c.spot.x < 400 || c.spot.x > 600 || c.spot.y < 300 || c.spot.y > 500, true);
eq('焊盘旁净空达标', c.spot.clear >= 20, true);

// ④ 焊盘铺满整个可布区：宁可不打（spot=null）也不硬塞
const full = [[30, 30, 970, 770]];
const d = pickGndAnchorSpot(rect, { ...EMPTY, pads: full }, VIA_R, 30, 20, 5);
eq('无空间 → 不打孔', d.spot, null);
eq('无空间时 best 净空为负', d.best && d.best.clear < 0, true);

// ⑤ clearAt 对四类障碍逐一敏感（防止某类漏算）
const clearAt = (x, y, obs) => gndAnchorClearAt(x, y, rect, obs, VIA_R);
near('空板中心净空', clearAt(500, 400, EMPTY), 388.19);
eq('过孔：中心压在孔上为负', clearAt(500, 400, { ...EMPTY, vias: [{ x: 500, y: 400, d: 23.62 }] }) < 0, true);
near('过孔：距中心 100mil 净空', clearAt(600, 400, { ...EMPTY, vias: [{ x: 500, y: 400, d: 23.62 }] }),
  100 - 11.81 - VIA_R);
near('走线段：线上为负', clearAt(500, 400, { ...EMPTY, segs: [{ x1: 400, y1: 400, x2: 600, y2: 400, w: 10 }] }),
  -5 - VIA_R);
near('走线段：垂直距 60mil 净空', clearAt(500, 460, { ...EMPTY, segs: [{ x1: 400, y1: 400, x2: 600, y2: 400, w: 10 }] }),
  60 - 5 - VIA_R);
near('槽：距槽边 50mil 净空', clearAt(550, 400, { ...EMPTY, slots: [[400, 300, 500, 500]] }),
  50 - VIA_R);
near('焊盘：距边 40mil 净空', clearAt(640, 400, { ...EMPTY, pads: [[400, 300, 600, 500]] }),
  40 - VIA_R);
eq('板边也扣孔半径', clearAt(20, 400, EMPTY) < 20, true);


// ⑥ 非有限坐标的障碍必须被忽略（不能把整轮评分污染成 NaN → 误报 no-room）
const nanObs = { ...EMPTY, vias: [{ x: NaN, y: 400, d: 23.62 }], segs: [{ x1: undefined, y1: 0, x2: 10, y2: 0, w: 10 }],
  pads: [[NaN, 0, 1, 1]] };
eq('NaN 障碍不污染净空', clearAt(500, 400, nanObs), 388.19);
const e = pickGndAnchorSpot(rect, nanObs, VIA_R, 30, 20, 5);
eq('NaN 障碍仍能找到落点', e.spot !== null && e.spot.clear === 388.19, true);
eq('最佳点仍在中央安全区（平局取最先扫到的格点）', e.spot.x >= 400 && e.spot.x <= 600 && e.spot.y === 400, true);

console.log(fail ? `\n${fail} 项失败` : '\n缝合过孔落点判据点验通过');
process.exit(fail ? 1 : 0);

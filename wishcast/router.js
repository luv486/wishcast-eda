/**
 * wishcast 自研网格对齐布线器（纯函数，无 EDA 依赖）
 *
 * 为什么不用 EDA 的 autoRouting：它自选通道坐标（实测 105.83 / 286.36 / 280.61），
 * 是两排引脚的中点，5 的倍数取中点必然产生 2.5 的偏移，
 * 于是每条走线的端点都落在网格外，DRC 报 NETOBJECTONGRID。
 * 本模块把全部顶点吸附到网格（默认 5 单位 = 0.05in），端点严格等于引脚坐标。
 *
 * 输出约定（对齐 SCH_SourcePrimitiveWire.add 的契约）：
 *   - 一个网络 = 一条连续折线 = 一次 add（= 一个 WIRE 组）
 *   - 相邻两点必须水平或垂直（不接受斜线）
 *   - 每个引脚都作为折线的端点出现且只出现一次（不跑回头路，避免共线重复段）
 *   - 连通性由端点精确重合保证，所以这里不做任何取整容差放水
 */
var WISHCAST_ROUTER = (function () {
  'use strict';

  var GRID = 5;
  var STUB = 20;          // 引脚逃逸段长度，必须 >= 元件半宽，且是 GRID 的倍数
  var MARGIN = 2;         // 元件包围盒外扩，避免导线贴边走
  var PAGE = { w: 1169, h: 826 };

  function snap(v, g) {
    g = g || GRID;
    return Math.round(v / g) * g;
  }
  function onGrid(v, g) {
    return Math.abs(v - snap(v, g || GRID)) < 1e-6;
  }
  function isHoriz(a, b) { return a[1] === b[1]; }
  function isVert(a, b) { return a[0] === b[0]; }

  /* ---------------- 几何：元件外框与引脚朝向 ---------------- */

  // 障碍框优先用符号库给的本体包围盒（bodyBBox 换算成绝对坐标）：
  // 它不含引脚伸出部分，正好是"导线不该穿过"的区域。拿不到时才退回引脚范围。
  function boxOf(comp) {
    if (comp.bbox && isFinite(comp.bbox.x1)) {
      return {
        x1: comp.bbox.x1, y1: comp.bbox.y1,
        x2: comp.bbox.x2, y2: comp.bbox.y2
      };
    }
    var xs = comp.pins.map(function (p) { return p.x; });
    var ys = comp.pins.map(function (p) { return p.y; });
    return {
      x1: Math.min.apply(null, xs) - MARGIN,
      y1: Math.min.apply(null, ys) - MARGIN,
      x2: Math.max.apply(null, xs) + MARGIN,
      y2: Math.max.apply(null, ys) + MARGIN
    };
  }

  // 引脚朝外方向。优先用 EDA 给的真实出脚边（sch_SourcePin.getGeometry 的 side，
  // 已含旋转与镜像）；拿不到时用"引脚相对本体框的越界量"判定：
  // STM32F103C8T6 的 1 号脚在 (-85, 115)，本体框是 (-75..75, -125..125)，
  // 相对中心算出来 |dx|<|dy| 会误判成"朝下"，实际它是左侧水平伸出的。
  // 越界量判据：横向超出 10、纵向超出 0 -> 水平，这个判断对四边出脚的符号也成立。
  var SIDE_DIR = { left: [-1, 0], right: [1, 0], top: [0, 1], bottom: [0, -1] };
  function dirOf(pin, comp) {
    var sd = SIDE_DIR[String(pin.side || '').toLowerCase()];
    if (sd) return sd;
    var b = comp._box;
    var outX = Math.max(b.x1 - pin.x, pin.x - b.x2, 0);
    var outY = Math.max(b.y1 - pin.y, pin.y - b.y2, 0);
    if (outX > outY) return [pin.x < b.x1 ? -1 : 1, 0];
    if (outY > outX) return [0, pin.y < b.y1 ? -1 : 1];
    // 引脚没越出本体框（无 bodyBBox 时常见）：退回相对框中心的方向
    var cx = (b.x1 + b.x2) / 2, cy = (b.y1 + b.y2) / 2;
    var dx = pin.x - cx, dy = pin.y - cy;
    if (Math.abs(dx) >= Math.abs(dy)) return [dx >= 0 ? 1 : -1, 0];
    return [0, dy >= 0 ? 1 : -1];
  }

  function escapeOf(pin, dir) {
    // 只沿主轴移动，副轴保持引脚原值 -> 逃逸段严格正交
    if (dir[0]) return [snap(pin.x + dir[0] * STUB), pin.y];
    return [pin.x, snap(pin.y + dir[1] * STUB)];
  }

  /* ---------------- 几何：相交判定 ---------------- */

  function segHitsBox(a, b, box) {
    var lo, hi;
    if (a[1] === b[1]) {
      var y = a[1];
      if (y <= box.y1 || y >= box.y2) return false;
      lo = Math.min(a[0], b[0]); hi = Math.max(a[0], b[0]);
      return hi > box.x1 && lo < box.x2;
    }
    if (a[0] === b[0]) {
      var x = a[0];
      if (x <= box.x1 || x >= box.x2) return false;
      lo = Math.min(a[1], b[1]); hi = Math.max(a[1], b[1]);
      return hi > box.y1 && lo < box.y2;
    }
    return true; // 斜线一律视为冲突
  }

  // 两条同向线段是否有正长度重叠（异网络共线重叠是最该避免的脏东西）
  function segOverlap(a, b, c, d) {
    if (isHoriz(a, b) && isHoriz(c, d)) {
      if (a[1] !== c[1]) return 0;
      var lo = Math.max(Math.min(a[0], b[0]), Math.min(c[0], d[0]));
      var hi = Math.min(Math.max(a[0], b[0]), Math.max(c[0], d[0]));
      return hi - lo > 0 ? hi - lo : 0;
    }
    if (isVert(a, b) && isVert(c, d)) {
      if (a[0] !== c[0]) return 0;
      var lo2 = Math.max(Math.min(a[1], b[1]), Math.min(c[1], d[1]));
      var hi2 = Math.min(Math.max(a[1], b[1]), Math.max(c[1], d[1]));
      return hi2 - lo2 > 0 ? hi2 - lo2 : 0;
    }
    return 0;
  }

  /* ---------------- 单段走线：三折线（H-V-H 或 V-H-V） ---------------- */

  // 从已逃逸点 a 走到引脚 b（b 保留在折线上），末段必须沿 b 的朝外方向反向进入。
  // 只给"贴着引脚所在行"的三折线是不够的：元件排成一行时，那条直线必然压过
  // 中间所有元件的引脚，整板会被并成一个网络。所以再给一组"垂直绕行"的候选。
  function linkTo(a, bPin, bDir, ctx) {
    var cands = [];
    var offs = [STUB, STUB * 2, -STUB, -STUB * 2, STUB * 3, -STUB * 3,
                STUB * 4, -STUB * 4, STUB * 5, -STUB * 5];
    if (bDir[0]) {
      // b 水平朝外：末段水平 -> midX 取 b 外侧
      // 竖直段允许落在 b 外侧 1~4 个 stub：1~2 个常常正好撞上该引脚旁边的电源短线
      // 或电源符号锚点（CH340 板 RXD/TXD：695 穿过 GND 短线、675 压在符号锚点上），
      // 直连因此被迫退回"短线+标签"。候选按由近到远排，命中第一个代价 0 的就停，
      // 所以放远只会多一条出路，不会把本来干净的近路改远。
      for (var s1 = 1; s1 <= 4; s1++) {
        var mx = snap(bPin.x + bDir[0] * STUB * s1);
        cands.push([[mx, a[1]], [mx, bPin.y]]);
        // 绕行：先垂直挪开，再水平过去，最后竖直到 b 的高度
        for (var o1 = 0; o1 < offs.length; o1++) {
          var oy = snap(a[1] + offs[o1]);
          cands.push([[a[0], oy], [mx, oy], [mx, bPin.y]]);
        }
      }
      // 近端 L 形（2026-12-21，CH340 板 CC_2）：竖直段改落在 a 附近、b 之前的空档列。
      // 原候选的 midX 只取 b 引脚外侧 1~4 个 stub：跨两行且中间被别的元件/本体占住时
      // （CC_2 从 J1.CC2 到下一行 R_CC2，横穿 U1 本体），全部候选撞框 +1000；
      // 而从 a 先水平走几格就拐下去反而有干净通道。约束 midX 不越过 b.x、且是网格。
      var dirX = bPin.x >= a[0] ? 1 : -1;
      for (var k1 = 1; k1 <= 8; k1++) {
        var cx1 = snap(a[0] + dirX * STUB * k1);
        if ((dirX > 0 && cx1 >= bPin.x) || (dirX < 0 && cx1 <= bPin.x)) continue;
        cands.push([[cx1, a[1]], [cx1, bPin.y]]);
      }
    } else {
      var my = snap(bPin.y + bDir[1] * STUB);
      cands.push([[a[0], my], [bPin.x, my]]);
      var my2 = snap(bPin.y + bDir[1] * STUB * 2);
      cands.push([[a[0], my2], [bPin.x, my2]]);
      for (var o2 = 0; o2 < offs.length; o2++) {
        var ox = snap(a[0] + offs[o2]);
        cands.push([[ox, a[1]], [ox, my], [bPin.x, my]]);
      }
    }

    var best = null;
    for (var i = 0; i < cands.length; i++) {
      var mid = cands[i];
      // 起终点 y 相同时两个拐点会重合，去重避免零长度段（add 会跳过零长段但白白多一个顶点）
      var raw = [a].concat(mid).concat([[bPin.x, bPin.y]]);
      var pts = [raw[0]];
      for (var j = 1; j < raw.length; j++) {
        var prev = pts[pts.length - 1];
        if (raw[j][0] === prev[0] && raw[j][1] === prev[1]) continue;
        pts.push(raw[j]);
      }
      var cost = pathCost(pts, ctx, null);
      if (best === null || cost < best.cost) best = { pts: pts, cost: cost };
      if (cost === 0) break;
    }
    return best;
  }

  // 正交段是否擦到某个点。导线压在别的网络的引脚上=直接短路，
  // 压在网络符号锚点上=并进那个全局网络，两种都必须重罚。
  function segHitsPoint(a, b, p, tol) {
    if (a[1] === b[1]) {
      if (Math.abs(p[1] - a[1]) > tol) return false;
      var lo = Math.min(a[0], b[0]), hi = Math.max(a[0], b[0]);
      return p[0] > lo - tol && p[0] < hi + tol;
    }
    if (a[0] === b[0]) {
      if (Math.abs(p[0] - a[0]) > tol) return false;
      var lo2 = Math.min(a[1], b[1]), hi2 = Math.max(a[1], b[1]);
      return p[1] > lo2 - tol && p[1] < hi2 + tol;
    }
    return true;
  }

  // 两条异网线段的相交方式：0=不相交，1=严格十字交叉（交点在两条线段内部，
  // 电气上不一定连，但观感差、容易被误读成连接），2=相接/相碰（含 T 形搭线：
  // 一条线段的端点落在另一条线段上，以及共线重叠/共享端点 —— **电气上直接连通**）。
  // 2026-12-18 真机实测（buck4）：VIN 总线的竖线从 U1.7 的逃逸列 x=375 往下拉，
  // 恰好穿过同列相邻引脚 U1.8(BST) 的逃逸端点 (375,430)；BST 直连的第一段
  // (355,430)->(375,430) 终点正好搭在 VIN 竖线中段，EDA 把整条 VIN 和 BST 并成
  // 一个网络（24/26 引脚对 → 触发自愈把总线拆成全拆线）。segCross 只认"严格相交"，
  // 交点在端点上时返回 false，于是这条搭线路径代价算 0 被选中。这里补上接触判定。
  function segMeet(a, b, c, d) {
    if (a[0] === b[0] && a[1] === b[1]) return 0;
    if (c[0] === d[0] && c[1] === d[1]) return 0;
    var ah = a[1] === b[1], av = a[0] === b[0];
    var ch = c[1] === d[1], cv = c[0] === d[0];
    var EPS = 1e-6;
    if (ah && ch) {
      if (a[1] !== c[1]) return 0;
      var lo = Math.max(Math.min(a[0], b[0]), Math.min(c[0], d[0]));
      var hi = Math.min(Math.max(a[0], b[0]), Math.max(c[0], d[0]));
      return hi - lo >= -EPS ? 2 : 0;
    }
    if (av && cv) {
      if (a[0] !== c[0]) return 0;
      var lo2 = Math.max(Math.min(a[1], b[1]), Math.min(c[1], d[1]));
      var hi2 = Math.min(Math.max(a[1], b[1]), Math.max(c[1], d[1]));
      return hi2 - lo2 >= -EPS ? 2 : 0;
    }
    var H = ah ? [a, b] : (ch ? [c, d] : null);
    var V = av ? [a, b] : (cv ? [c, d] : null);
    if (!H || !V) return 1;  // 非正交（斜线）按冲突处理
    var h0 = H[0], h1 = H[1], v0 = V[0], v1 = V[1];
    var hx1 = Math.min(h0[0], h1[0]), hx2 = Math.max(h0[0], h1[0]);
    var vy1 = Math.min(v0[1], v1[1]), vy2 = Math.max(v0[1], v1[1]);
    var ix = v0[0], iy = h0[1];
    if (ix < hx1 - EPS || ix > hx2 + EPS || iy < vy1 - EPS || iy > vy2 + EPS) return 0;
    var strictX = ix > hx1 + EPS && ix < hx2 - EPS;
    var strictY = iy > vy1 + EPS && iy < vy2 - EPS;
    return (strictX && strictY) ? 1 : 2;
  }

  // 两条异网线段是否"十字交叉"（交点严格落在两条线段内部）。
  // 电气上交叉不短接，但观感差、也容易被误读成连接，尽量让布线器绕开。
  function segCross(a, b, c, d) {
    return segMeet(a, b, c, d) === 1;
  }

  // 代价：穿元件重罚，压到别的网络的引脚/符号锚点重罚，异网共线重叠重罚，
  //       异网相接/搭线重罚（EDA 会并网），异网十字交叉中罚（relaxCross 时可放宽为 0），
  //       越界中罚。十字交叉电气上不短接，仅观感差——总线两轮评分时作为回退项。
  function pathCost(pts, ctx, ownerRef, relaxCross) {
    var cost = 0;
    for (var i = 0; i < pts.length - 1; i++) {
      var a = pts[i], b = pts[i + 1];
      if (a[0] === b[0] && a[1] === b[1]) continue;
      if (!isHoriz(a, b) && !isVert(a, b)) return 1e6;
      for (var k = 0; k < ctx.boxes.length; k++) {
        var bx = ctx.boxes[k];
        if (ownerRef && bx.ref === ownerRef) continue;
        if (segHitsBox(a, b, bx)) cost += 1000;
      }
      for (var m = 0; m < ctx.taken.length; m++) {
        var t = ctx.taken[m];
        if (t.net === ctx.net) continue;
        cost += segOverlap(a, b, t.a, t.b) * 50;
        var mt = segMeet(a, b, t.a, t.b);
        if (mt === 2) cost += 800;
        else if (mt === 1 && !relaxCross) cost += 300;
      }
      // 网络符号（含它自己的网络名文字）的占位盒：导线从符号或文字上穿过去，
      // 读图时会以为那条线被这个符号命名了。实测 CH340 板 B4A9 的 VBUS 文字是**竖排**的，
      // 会向下伸到相邻引脚那一行，CC_2 的长线正好从文字底下穿过——
      // 早先 pathCost 只避让元件框、不避让符号框，所以这条线完全没被拦住。
      for (var fb = 0; fb < (ctx.flagBoxes || []).length; fb++) {
        var fbx = ctx.flagBoxes[fb];
        if (fbx.net === ctx.net) continue;
        if (segHitsBox(a, b, fbx)) cost += 300;
      }
      // 别的网络的引脚 / 网络符号锚点：压上就是短路或并网
      for (var pz = 0; pz < (ctx.obstacles || []).length; pz++) {
        var ob = ctx.obstacles[pz];
        if (ob.net === ctx.net) continue;
        if (segHitsPoint(a, b, [ob.x, ob.y], 2)) cost += 1000;
      }
      // 越出图纸：新手的图跑出边框会被 DRC 判 OBJECTOUTSIDESHEET
      if (a[0] < 20 || b[0] < 20 || a[0] > PAGE.w - 20 || b[0] > PAGE.w - 20) cost += 300;
      if (a[1] < 20 || b[1] < 20 || a[1] > PAGE.h - 20 || b[1] > PAGE.h - 20) cost += 300;
    }
    return cost;
  }

  /* ---------------- 网络内定序：蛇形扫描，少跳行 ---------------- */

  function orderPins(items) {
    var rows = [];
    var sorted = items.slice().sort(function (p, q) {
      return p.esc[1] - q.esc[1] || p.esc[0] - q.esc[0];
    });
    for (var i = 0; i < sorted.length; i++) {
      var it = sorted[i];
      var hit = null;
      for (var r = 0; r < rows.length; r++) {
        if (Math.abs(rows[r].y - it.esc[1]) <= 2) { hit = rows[r]; break; }
      }
      if (hit) hit.items.push(it); else rows.push({ y: it.esc[1], items: [it] });
    }
    rows.sort(function (p, q) { return p.y - q.y; });
    var out = [];
    for (var j = 0; j < rows.length; j++) {
      rows[j].items.sort(function (p, q) { return p.esc[0] - q.esc[0]; });
      if (j % 2 === 1) rows[j].items.reverse();  // 蛇形：奇行反向，减少横向回流
      for (var k = 0; k < rows[j].items.length; k++) out.push(rows[j].items[k]);
    }
    return out;
  }

  /* ---------------- 电源网络：网络符号（net flag） ---------------- */

  // 人画原理图的习惯：GND / VCC 这类电源网络不拉长线串全部引脚，而是每个引脚
  // 拉一小段短线、末端放一个同名符号（EDA 里同名符号即同一网络）。
  // 这比"一条长线穿过整张图"好看得多，也缩短了走线长度。
  var GND_RE = /^(A?GND|P?GND|D?GND|VSS|VSSA|0V)$/;
  var PWR_RE = /^(VCC|VDD|VDDA|VBUS|VBAT|VIN|VOUT|VREF|AVDD|DVDD|3V3|5V|12V|[0-9]+V[0-9]*)$/;

  function flagKindOf(net) {
    var n = String(net || '').toUpperCase().replace(/\s/g, '');
    if (!n) return null;
    if (GND_RE.test(n) || n.indexOf('GND') === 0) return 'gnd';
    if (PWR_RE.test(n) || /^V(CC|DD|BUS|BAT|IN|OUT)/.test(n)) return 'pwr';
    return null;
  }

  function flagTypeOf(kind, net) {
    if (kind !== 'gnd') return 'Power';
    var n = String(net || '').toUpperCase();
    if (n.indexOf('AGND') === 0) return 'AnalogGround';
    if (n.indexOf('PGND') === 0) return 'ProtectGround';
    return 'Ground';
  }

  // 实测 createNetFlag 的 rotation（probe_flag / probe_flag3，v4.1.126）：
  //   Ground：0=符号向 -y 伸、90=向 -x、180=向 +y、270=向 +x
  //   Power ：0=符号向 +y 伸、90=向 +x、180=向 -y、270=向 -x
  // 也就是说 Power 与 Ground 的方向约定正好差 180°，同一套 rotOf 不能两头用。
  // 符号尺寸：Ground 长 20 半宽 10；Power 长 10 半宽 5。
  // 网络名文字固定在符号远端之外：Ground 中心距锚点 25，Power 距 14，文字半宽约 2.3/字。
  function rotOf(dir) {
    if (dir[1] < 0) return 0;
    if (dir[0] < 0) return 90;
    if (dir[1] > 0) return 180;
    return 270;
  }
  // 让符号"伸出方向"等于出线方向（远离元件）的 rotation
  function flagRotOf(dir, kind) {
    var r = rotOf(dir);
    return kind === 'pwr' ? (r + 180) % 360 : r;
  }
  function flagDirOf(rot, kind) {
    var r = (kind === 'pwr') ? (rot + 180) % 360 : rot;   // 归一到 Ground 约定
    if (r === 0) return [0, -1];
    if (r === 90) return [-1, 0];
    if (r === 180) return [0, 1];
    return [1, 0];
  }

  var FLAG_GEO = {
    gnd: { len: 20, hw: 10, far: 29 },
    pwr: { len: 10, hw: 5, far: 18 },
  };

  // 符号 + 网络名文字的完整占位盒（避让用）。far 已含文字外沿。
  function flagBox(x, y, rot, kind, net) {
    var g = FLAG_GEO[kind] || FLAG_GEO.gnd;
    var d = flagDirOf(rot, kind);
    // 网络名文字的横向/纵向半宽：probe_flag_text 实测（v4.1.126，8 个方向 × 2/8 字名字）
    //   横排文字宽 4.83/字、竖排文字高 5.0/字 —— 符号水平朝外时文字是**竖排**的，
    //   会伸到相邻引脚那一行；早先按 2.3n+1 估，4 字名给出 10.2，
    //   正好把脚距 10 的相邻引脚行吞进框内，导致那条线的标签无处可放。
    var cross = Math.max(g.hw, 2.5 * String(net || '').length);
    if (d[0] > 0) return { x1: x, y1: y - cross, x2: x + g.far, y2: y + cross };
    if (d[0] < 0) return { x1: x - g.far, y1: y - cross, x2: x, y2: y + cross };
    if (d[1] > 0) return { x1: x - cross, y1: y, x2: x + cross, y2: y + g.far };
    return { x1: x - cross, y1: y - g.far, x2: x + cross, y2: y };
  }

  // 网络标签文字占位盒（实测 probe_flag3，v4.1.126）：
  //   文字方向由锚点所在导线走向决定，与出线方向无关——
  //   横向导线：文字从锚点向 +x 伸、骑在导线上方（dy +1..+7）；
  //   纵向导线：文字从锚点向 +y 伸、贴在导线左侧（dx -7..-1）。
  //   文字宽约 3.4/字、高约 7。
  function labelBox(x, y, netLen, vertical) {
    var w = 4 + 3.4 * netLen;
    if (vertical) return { x1: x - 9, y1: y - 1, x2: x + 1, y2: y + w };
    return { x1: x - 1, y1: y - 2, x2: x + w, y2: y + 9 };
  }

  // 标签/符号锚点与任意引脚的最小距离：贴太近会压住引脚名与位号文字
  // （J1 这类 16 脚连接器的引脚名在引脚外侧 30 多单位，实测必须留够 40）。
  var MIN_PIN_DIST = 40;


  function boxHit(a, b) {
    return a.x1 < b.x2 && b.x1 < a.x2 && a.y1 < b.y2 && b.y1 < a.y2;
  }

  /* ---------------- 主流程 ---------------- */

  function planRoutes(input) {
    var comps = input.components || [];
    var nets = input.nets || [];
    GRID = input.grid || 5;
    STUB = (input.stub || 20) - ((input.stub || 20) % GRID) || 20;
    if (input.page) PAGE = input.page;

    // 调试钩子：input.debugNet 指定网络名时，把每个候选锚点的拒绝原因记进 stats.debug
    var DEBUG_NET = input.debugNet || null;
    var debugLog = [];

    var byRef = {};
    var boxes = [];
    var tips = [];             // 全部引脚端点，用于判断"两端点之间是否夹着别的网络的引脚"
    for (var i = 0; i < comps.length; i++) {
      var c = comps[i];
      if (!c.pins || !c.pins.length) continue;
      c._box = boxOf(c);
      byRef[c.ref] = c;
      boxes.push({ ref: c.ref, x1: c._box.x1, y1: c._box.y1, x2: c._box.x2, y2: c._box.y2 });
      for (var t = 0; t < c.pins.length; t++) {
        tips.push({ ref: c.ref, pinNumber: String(c.pins[t].pinNumber), x: c.pins[t].x, y: c.pins[t].y });
      }
    }
    // 引脚 -> 网络名：判断相邻两个同网引脚之间有没有被别的网络隔开
    var netOfPin = {};
    for (var nn = 0; nn < nets.length; nn++) {
      var np = nets[nn].pins || [];
      for (var pp = 0; pp < np.length; pp++) {
        netOfPin[np[pp].ref + '.' + String(np[pp].pinNumber)] = nets[nn].net;
      }
    }

    var taken = [];
    var routes = [];
    var flags = [];
    var flagBoxes = [];
    var skipped = [];
    var stats = { nets: 0, routed: 0, points: 0, offGridPins: 0, blockedSegs: 0,
                  flagNets: 0, flags: 0, flagWarns: 0 };

    // 同一条边上、同网络、且中间没有别的网络引脚隔开的一串引脚，画成一条短线再收一个符号。
    // 这样 STM32 的 VSS_1/2/3 不会挤三个地符号，而是连成一条竖线后只放一个。
    function chainBlocked(prev, next, horiz, netName) {
      var fixed = horiz ? prev.x : prev.y;
      for (var i2 = 0; i2 < tips.length; i2++) {
        var tp = tips[i2];
        if (horiz) { if (tp.x !== fixed) continue; } else { if (tp.y !== fixed) continue; }
        var val = horiz ? tp.y : tp.x;
        var lo = horiz ? Math.min(prev.y, next.y) : Math.min(prev.x, next.x);
        var hi = horiz ? Math.max(prev.y, next.y) : Math.max(prev.x, next.x);
        if (val <= lo || val >= hi) continue;
        if (netOfPin[tp.ref + '.' + tp.pinNumber] !== netName) return true;
      }
      return false;
    }

    // 把一条规则展开成"引脚 + 朝向 + 逃逸点"，顺带做网格与存在性校验
    function resolveItems(net) {
      var items = [];
      for (var p = 0; p < (net.pins || []).length; p++) {
        var want = net.pins[p];
        var comp = byRef[want.ref];
        if (!comp) { skipped.push(net.net + ':' + want.ref + '/' + want.pinNumber + '（元件未放置）'); continue; }
        var pin = null;
        for (var q = 0; q < comp.pins.length; q++) {
          if (String(comp.pins[q].pinNumber) === String(want.pinNumber)) { pin = comp.pins[q]; break; }
        }
        if (!pin) { skipped.push(net.net + ':' + want.ref + '/' + want.pinNumber + '（引脚不存在）'); continue; }
        // 引脚不在网格上就没法既连通又对齐：报出来，交给上层劝用户改布局
        if (!onGrid(pin.x) || !onGrid(pin.y)) {
          stats.offGridPins++;
          skipped.push(net.net + ':' + want.ref + '/' + want.pinNumber +
            '（引脚坐标 ' + pin.x + ',' + pin.y + ' 不在 ' + GRID + ' 网格上）');
          continue;
        }
        var dir = dirOf(pin, comp);
        items.push({ ref: want.ref, pin: pin, dir: dir, esc: escapeOf(pin, dir) });
      }
      return items;
    }

    /* ============ 公共避让上下文（两遍共用；bus 布线在电源遍也要用） ============ */
    var obstacles = [];
    for (var ob1 = 0; ob1 < tips.length; ob1++) {
      var tp1 = tips[ob1];
      obstacles.push({ x: tp1.x, y: tp1.y, net: netOfPin[tp1.ref + '.' + tp1.pinNumber] || null });
    }
    var labelPts = [];
    // 别的引脚的逃逸点（引脚 + 朝向 × STUB）：信号直连线不该正好踩在上面。
    // 踩上去不会短路，但那个引脚的短线就没地方伸了，只能退化成"一格短线 + 标签压引脚"
    // （CH340 板实测：TXD 直连改道后占了 V3 的逃逸点，V3 标签被挤到引脚列上）。
    // 只用于直连路径的代价计算，不参与标签锚点判定（锚点判定仍只看引脚与符号锚点）。
    var escPts = [];
    for (var ei = 0; ei < comps.length; ei++) {
      var ec = comps[ei];
      if (!ec.pins || !ec.pins.length) continue;
      for (var ej = 0; ej < ec.pins.length; ej++) {
        var epin = ec.pins[ej];
        if (!onGrid(epin.x) || !onGrid(epin.y)) continue;
        var edir = dirOf(epin, ec);
        var eesc = escapeOf(epin, edir);
        escPts.push({ x: eesc[0], y: eesc[1],
                      net: netOfPin[ec.ref + '.' + String(epin.pinNumber)] || null });
      }
    }
    // 已放置标签的文字占位盒：标签压标签是"叠罗汉"观感的直接来源
    // （Type-C 这类 16 脚一列、脚距 10，而标签文字高约 16，竖排必叠）。
    var labelBoxes = [];
    // 同元件同方向已放标签数：用于交错逃逸距离（40 / 100 交替），
    // 让同边相邻引脚的标签横向错开，不再挤在同一竖列里。
    var labelRun = {};
    // 标签锚点压到别的网络的引脚/符号上 = 把两个网络接在一起，必须避开
    // labelBox：按**实测**建模（probe_flag3 + 真机回读，v4.1.126）：
    //   标签文字的方向由锚点所在导线的走向决定，与我们出线方向无关——
    //   横向导线：文字从锚点向 +x 伸、骑在导线上方（dy +1..+7）；
    //   纵向导线：文字从锚点向 +y 伸、贴在导线左侧（dx -7..-1）。
    //   文字宽约 3.4/字、高约 7。
    // 旧版按"出线方向"估占位，左/下出线的标签实际文字是往回伸的，
    // 于是估算盒与真实文字错位，出现标签压引脚名、标签互相叠。
    function pointFree(x, y, selfNet, vertical, netLen, fromXY) {
      var why = null;
      for (var i3 = 0; i3 < obstacles.length && !why; i3++) {
        var o = obstacles[i3];
        if (o.net === selfNet) continue;
        if (Math.abs(o.x - x) < GRID && Math.abs(o.y - y) < GRID) why = 'anchor-on-foreign-pin/flag';
      }
      for (var i4 = 0; i4 < labelPts.length && !why; i4++) {
        if (labelPts[i4][0] === x && labelPts[i4][1] === y) why = 'anchor-duplicate';
      }
      // 锚点离引脚太近：文字会压住引脚名/位号
      for (var i8 = 0; i8 < tips.length && !why; i8++) {
        var ddx = tips[i8].x - x, ddy = tips[i8].y - y;
        if (ddx * ddx + ddy * ddy < MIN_PIN_DIST * MIN_PIN_DIST) why = 'too-close-to-pin';
      }
      // 短线本身不能从别的网络的符号/文字上穿过去：早先只查标签文字盒，
      // 实测 4 处是"导线贴着地符号最宽那根线的端点走"（贴边也算压到）。
      if (fromXY) {
        for (var iw = 0; iw < flagBoxes.length && !why; iw++) {
          var fbx2 = flagBoxes[iw];
          if (fbx2.net === selfNet) continue;
          if (segHitsBox(fromXY, [x, y], fbx2)) why = 'stub-over-flag';
        }
        // 短线也不能搭到别的网络已有的导线上（搭上即并网，EDA 真机实测会整网短接）
        for (var itw = 0; itw < taken.length && !why; itw++) {
          var tw = taken[itw];
          if (tw.net === selfNet) continue;
          if (segMeet(fromXY, [x, y], tw.a, tw.b) !== 0) why = 'stub-touches-foreign-wire';
        }
        // 短线也不能横穿别的网络的引脚
        for (var iob = 0; iob < obstacles.length && !why; iob++) {
          var ob2 = obstacles[iob];
          if (ob2.net === selfNet) continue;
          if (segHitsPoint(fromXY, [x, y], [ob2.x, ob2.y], 2)) why = 'stub-over-foreign-pin';
        }
      }
      var probe = labelBox(x, y, netLen, vertical);
      for (var i5 = 0; i5 < boxes.length && !why; i5++) {
        if (boxHit(probe, { x1: boxes[i5].x1, y1: boxes[i5].y1, x2: boxes[i5].x2, y2: boxes[i5].y2 })) why = 'text-over-component';
      }
      for (var i6 = 0; i6 < flagBoxes.length && !why; i6++) {
        if (boxHit(probe, flagBoxes[i6])) why = 'text-over-flag';
      }
      for (var i7 = 0; i7 < labelBoxes.length && !why; i7++) {
        if (boxHit(probe, labelBoxes[i7])) why = 'text-over-label';
      }
      // 文字压在别的网络的导线上：读图时会误以为那条线被这个网络命名了
      for (var i9 = 0; i9 < taken.length && !why; i9++) {
        var tk = taken[i9];
        if (tk.net === selfNet) continue;
        if (segHitsBox(tk.a, tk.b, probe)) why = 'text-over-foreign-wire';
      }
      if (DEBUG_NET && selfNet === DEBUG_NET) {
        debugLog.push({ x: x, y: y, vertical: vertical, ok: !why, why: why });
      }
      return !why;
    }

    /* ============ 多脚网络真实连线（T 形干线 + 竖向支线，opt-in） ============
     * 2026-12-18 探针实测（probe T-tree）：同网 3 脚用多段空名导线在顶点分叉，
     * EDA 会并成**一个 WIRE 组**；干线上挂 1 个标签 → 3 脚全归该网；
     * 挂 1 个 Power 符号 → 3 脚全归该网；DRC 无额外告警。
     * 只在 busWiring=true 时启用（默认关），老行为与单测保持原样。
     * 门槛：有完整水平干线候选（≥2 列）且路径冲突代价严格为 0，
     *       再找到放得下命名锚点（标签/符号）且不压任何东西的位置；否则交回原逻辑。
     */
    var BUS_ON = !!input.busWiring;
    var TITLE_BOX = { x1: 450, y1: 30, x2: 1170, y2: 245 };

    function busRoute(netName, items, mode, kind) {
      if (!items || items.length < 3) return null;
      var ctx = { boxes: boxes, taken: taken, net: netName,
                  obstacles: obstacles.concat(escPts), flagBoxes: flagBoxes };
      var lenN = String(netName || '').length;

      // 候选干线 y：在引脚/本体框上下方各退 1~8 个 stub
      var yLo = Infinity, yHi = -Infinity, refSet = {};
      for (var i0 = 0; i0 < items.length; i0++) {
        var it0 = items[i0];
        yLo = Math.min(yLo, it0.pin.y, it0.esc[1]);
        yHi = Math.max(yHi, it0.pin.y, it0.esc[1]);
        refSet[it0.ref] = 1;
      }
      var bxLo = Infinity, bxHi = -Infinity;
      for (var b0 = 0; b0 < boxes.length; b0++) {
        if (!refSet[boxes[b0].ref]) continue;
        bxLo = Math.min(bxLo, boxes[b0].y1); bxHi = Math.max(bxHi, boxes[b0].y2);
      }
      var candY = [], seenY = {};
      function addY(v) {
        v = snap(v);
        if (v < 25 || v > PAGE.h - 25 || seenY[v]) return;
        seenY[v] = 1; candY.push(v);
      }
      for (var k1 = 1; k1 <= 8; k1++) {
        addY(yLo - STUB * k1); addY(yHi + STUB * k1);
        if (isFinite(bxLo)) { addY(bxLo - STUB * k1); addY(bxHi + STUB * k1); }
      }
      // 行间候选（2026-12-20 排查补充）：只有上下外侧候选时，跨两行的三脚网
      // （boost VOUT：D1.K 在上、C_OUT/R_FB 在下）上方被 trunkBlocked、下方又撞
      // 本体/逃逸列，中间两行之间留着的干净通道根本没被考虑（实测 D1 旋转后
      // VOUT 在 y=365 可零交叉成树）。行间按 STUB 步进补候选，安全与否仍由
      // trunkBlocked + scoreSegs 的全量代价门禁裁决。
      for (var ky = snap(yLo) + STUB; ky < yHi; ky += STUB) addY(ky);

      // 列坐标（逃逸点列）去重排序；单列没有水平干线，暂不处理。
      // 同一条元件边上的相邻引脚出线通道：竖线只有拉向"该引脚外侧、中间不隔别的
      // 同边引脚"的干线高度时才安全——否则会横穿/搭接相邻引脚的出线（buck 实测：
      // VIN 在 U1 右列中段，往下的竖线正好搭上相邻 BST 脚的逃逸端点 → 并网短路）。
      // 所以按候选干线高度过滤（见 trunkBlocked），被挡的候选不画总线，
      // 让该网络退回"每脚一个电源符号 + 短线"的干净画法，绝不硬拉一条穿脚的竖线。
      var colOf = [], edgeYs = [];
      for (i0 = 0; i0 < items.length; i0++) {
        var itc = items[i0];
        var fys = [];
        if (itc.dir[0] !== 0) {
          for (var cq = 0; cq < comps.length; cq++) {
            var cc = comps[cq];
            for (var pq = 0; pq < (cc.pins || []).length; pq++) {
              var qpin = cc.pins[pq];
              if (qpin.x === itc.pin.x && qpin.y !== itc.pin.y &&
                  (netOfPin[cc.ref + '.' + String(qpin.pinNumber)] || null) !== netName) {
                fys.push(qpin.y);
              }
            }
          }
        }
        edgeYs.push(fys);
        colOf.push({ col: snap(itc.esc[0]), y: itc.pin.y });
      }
      function trunkBlocked(trunkY) {
        for (var ib = 0; ib < items.length; ib++) {
          var py = items[ib].pin.y;
          if (trunkY === py) continue;
          var lo = Math.min(py, trunkY), hi = Math.max(py, trunkY);
          for (var jb = 0; jb < edgeYs[ib].length; jb++) {
            var fy = edgeYs[ib][jb];
            if (fy > lo && fy < hi) return true;
          }
        }
        return false;
      }
      var colsRaw = [];
      for (i0 = 0; i0 < colOf.length; i0++) colsRaw.push(colOf[i0].col);
      colsRaw.sort(function (a, b) { return a - b; });
      var ucols = [];
      for (i0 = 0; i0 < colsRaw.length; i0++) {
        if (!ucols.length || ucols[ucols.length - 1] !== colsRaw[i0]) ucols.push(colsRaw[i0]);
      }
      if (ucols.length < 2) return null;

      function buildSegs(trunkY, extraX) {
        var segs = [], seen = {};
        function addSeg(a, b) {
          if (a[0] === b[0] && a[1] === b[1]) return;
          if (!onGrid(a[0]) || !onGrid(a[1]) || !onGrid(b[0]) || !onGrid(b[1])) return;
          var ka = a[0] + ',' + a[1], kb = b[0] + ',' + b[1];
          var key = ka < kb ? ka + '|' + kb : kb + '|' + ka;
          if (seen[key]) return;
          seen[key] = 1;
          segs.push([a, b]);
        }
        // 1) 引脚 → 所在列（水平引线；列的偏移量已按相邻引脚让开）
        for (var i = 0; i < items.length; i++) {
          var ci = colOf[i];
          if (ci.col !== items[i].pin.x) {
            addSeg([items[i].pin.x, items[i].pin.y], [ci.col, items[i].pin.y]);
          }
        }
        // 2) 每个列：整列从最低到最高（含干线高度）只画一段，同列多脚不重复叠线
        for (var c = 0; c < ucols.length; c++) {
          var cx = ucols[c], y1 = Infinity, y2 = -Infinity;
          for (var j = 0; j < items.length; j++) {
            if (colOf[j].col !== cx) continue;
            y1 = Math.min(y1, colOf[j].y); y2 = Math.max(y2, colOf[j].y);
          }
          y1 = Math.min(y1, trunkY); y2 = Math.max(y2, trunkY);
          if (y1 !== y2) addSeg([cx, y1], [cx, y2]);
        }
        // 3) 水平干线：在每一列（以及命名锚点 extraX）断开成顶点
        var xs = ucols.slice();
        if (extraX !== undefined && extraX !== null && extraX > xs[0] && extraX < xs[xs.length - 1]) {
          if (xs.indexOf(extraX) < 0) { xs.push(extraX); xs.sort(function (a, b) { return a - b; }); }
        }
        for (var t = 0; t + 1 < xs.length; t++) addSeg([xs[t], trunkY], [xs[t + 1], trunkY]);
        return segs;
      }

      function scoreSegs(segs, relaxCross) {
        var total = 0;
        for (var i = 0; i < segs.length; i++) {
          var a = segs[i][0], b = segs[i][1];
          if (a[0] !== b[0] && a[1] !== b[1]) return null;
          if (Math.min(a[0], b[0]) < 20 || Math.max(a[0], b[0]) > PAGE.w - 20) return null;
          if (Math.min(a[1], b[1]) < 20 || Math.max(a[1], b[1]) > PAGE.h - 20) return null;
          if (segHitsBox(a, b, TITLE_BOX)) return null;
          if (pathCost([a, b], ctx, null, relaxCross) > 0) return null;
          total += Math.abs(a[0] - b[0]) + Math.abs(a[1] - b[1]);
        }
        return total;
      }

      // 两轮评分（2026-12-20）：第一轮严格零交叉优先（人画图习惯，观感最好）；
      // 只有当前摆位下整棵树找不到任何零交叉方案时（buck FB：上方是 U1 相邻脚
      // SW/VIN/COMP，下方两条竖线又必穿 SW 干线），才放宽"异网严格十字"这一项
      // 重评一次——搭接/共线/压脚/压框/压符号仍一律拒绝（电气安全不变）。
      // 放宽只是从"3 个孤立标签"换成"一根成树、2 处十字交叉的线"，观感更好。
      function rankCands(list, relax) {
        var rk = [];
        for (var cy = 0; cy < list.length; cy++) {
          var ty = list[cy];
          if (trunkBlocked(ty)) continue;
          var baseSegs = buildSegs(ty, null);
          var slen = scoreSegs(baseSegs, relax);
          if (slen === null) continue;
          rk.push({ trunkY: ty, len: slen });
        }
        rk.sort(function (a, b) { return a.len - b.len || a.trunkY - b.trunkY; });
        return rk;
      }
      var tryRelax = false;
      var ranked = rankCands(candY, false);
      if (!ranked.length) {
        tryRelax = true;
        ranked = rankCands(candY, true);
      }
      if (!ranked.length) return null;

      function pinFar(x, y) {
        for (var pi = 0; pi < tips.length; pi++) {
          var dx = tips[pi].x - x, dy = tips[pi].y - y;
          if (dx * dx + dy * dy < MIN_PIN_DIST * MIN_PIN_DIST) return false;
        }
        return true;
      }
      function boxHitsBox(a, b) { return boxHit(a, b); }

      for (var ri = 0; ri < ranked.length; ri++) {
        var tr = ranked[ri], ty2 = tr.trunkY;
        // 候选锚点：相邻列中点优先（标签/符号不骑在分叉点上），再试各列
        var axs = [];
        for (var mi = 0; mi + 1 < ucols.length; mi++) axs.push(snap((ucols[mi] + ucols[mi + 1]) / 2));
        for (var ci = 0; ci < ucols.length; ci++) axs.push(ucols[ci]);
        var seenAx = {};
        for (var ai = 0; ai < axs.length; ai++) {
          var ax = axs[ai];
          if (ax <= ucols[0] || ax >= ucols[ucols.length - 1]) continue;  // 两端不做锚点，避开引脚侧
          if (seenAx[ax]) continue; seenAx[ax] = 1;
          if (mode === 'tag') {
            if (!pointFree(ax, ty2, netName, false, lenN)) continue;
            var segsL = buildSegs(ty2, ax);
            if (scoreSegs(segsL, tryRelax) === null) continue;
            return { segments: segsL, anchor: [ax, ty2], rotation: null,
                     flagBox: null, labelBox: labelBox(ax, ty2, lenN, false) };
          }
          // 电源符号：挂在干线上，朝外伸；方向/占位都不能压任何东西
          if (!pinFar(ax, ty2)) continue;
          var dirs = [[0, 1], [0, -1], [1, 0], [-1, 0]];
          for (var di = 0; di < dirs.length; di++) {
            var rot = flagRotOf(dirs[di], kind);
            var fb = flagBox(ax, ty2, rot, kind, netName);
            if (fb.x1 < 20 || fb.x2 > PAGE.w - 20 || fb.y1 < 20 || fb.y2 > PAGE.h - 20) continue;
            if (boxHitsBox(fb, TITLE_BOX)) continue;
            var bad = false;
            for (var bi = 0; bi < boxes.length && !bad; bi++) if (boxHitsBox(fb, boxes[bi])) bad = true;
            for (var fi = 0; fi < flagBoxes.length && !bad; fi++) if (boxHitsBox(fb, flagBoxes[fi])) bad = true;
            for (var li = 0; li < labelBoxes.length && !bad; li++) if (boxHitsBox(fb, labelBoxes[li])) bad = true;
            for (var ti = 0; ti < taken.length && !bad; ti++) {
              if (taken[ti].net === netName) continue;
              if (segHitsBox(taken[ti].a, taken[ti].b, fb)) bad = true;
            }
            for (var oi = 0; oi < obstacles.length && !bad; oi++) {
              var ob = obstacles[oi];
              if (ob.net === netName) continue;
              if (ob.x > fb.x1 && ob.x < fb.x2 && ob.y > fb.y1 && ob.y < fb.y2) bad = true;
            }
            if (bad) continue;
            var segsP = buildSegs(ty2, ax);
            if (scoreSegs(segsP, tryRelax) === null) continue;
            // 符号文字/图形也不能压到自己的支线
            for (var si = 0; si < segsP.length && !bad; si++) {
              if (segHitsBox(segsP[si][0], segsP[si][1], fb)) bad = true;
            }
            if (bad) continue;
            return { segments: segsP, anchor: [ax, ty2], rotation: rot,
                     flagBox: fb, labelBox: null };
          }
        }
      }
      return null;
    }

    /* ================= 第一遍：电源网络摆符号 ================= */
    // 必须先摆完符号再布信号线：信号线要知道符号占在哪，
    // 否则线压到符号锚点会被 EDA 并进那个全局网络，整板短接成一个网。
    for (var n = 0; n < nets.length; n++) {
      var net = nets[n];
      stats.nets++;
      var kind = flagKindOf(net.net);
      if (!kind) continue;
      var items = resolveItems(net);
      if (!items.length) continue;
      stats.flagNets++;
      var type = flagTypeOf(kind, net.net);
      // 真实连线优先（opt-in）：**电源轨**网（VIN/VOUT/VCC 这类，kind='pwr'）≥3 脚
      // 先试 T 形干线树，整棵树只放 1 个符号。地网（kind='gnd'）不走总线：
      // 专业原理图里 GND 惯例是每脚就地一个地符号，拉一条地干线绕过整图反而
      // 会横穿同列相邻引脚的出线（实测与 FB/SW 短路/交叉风险），保持原画法。
      if (BUS_ON && kind === 'pwr' && items.length >= 3) {
        var busP = busRoute(net.net, items, 'pwr', kind);
        if (busP) {
          var flatP = [];
          for (var bpi = 0; bpi < busP.segments.length; bpi++) {
            var bs = busP.segments[bpi];
            taken.push({ net: net.net, a: bs[0], b: bs[1] });
            flatP.push([bs[0][0], bs[0][1], bs[1][0], bs[1][1]]);
          }
          routes.push({ net: net.net, kind: kind, bus: true, pinCount: items.length,
                        segments: flatP, points: [] });
          flags.push({ net: net.net, type: type, x: busP.anchor[0], y: busP.anchor[1],
                       rotation: busP.rotation, kind: kind });
          flagBoxes.push(Object.assign({ net: net.net }, busP.flagBox));
          obstacles.push({ x: busP.anchor[0], y: busP.anchor[1], net: net.net });
          stats.routed++;
          stats.flags++;
          stats.points += flatP.length * 2;
          stats.busNets = (stats.busNets || 0) + 1;
          stats.busSegs = (stats.busSegs || 0) + flatP.length;
          continue;
        }
      }
      // 分组：同一元件 + 同一朝向 + 同一贴边线（水平伸出按 x 聚，竖直伸出按 y 聚）
      var groups = {};
      for (var gi = 0; gi < items.length; gi++) {
        var it = items[gi];
        var axis = it.dir[0] !== 0 ? it.pin.x : it.pin.y;
        var key = it.ref + '|' + it.dir[0] + ',' + it.dir[1] + '|' + axis;
        if (!groups[key]) groups[key] = { dir: it.dir, items: [] };
        groups[key].items.push(it);
      }

      // 硬约束：同一个网络只能 add 一次——多次 add 会并进同一个 WIRE 组，
      // 各组首尾相接拼成一条连续折线，把不同位置的引脚短接在一起（实测整板变 GND）。
      // 所以这里只挑一条最长的相邻引脚链画线，其余引脚一律"符号直接落在引脚上"，不画线。
      var best = null;
      for (var gk in groups) {
        var g = groups[gk];
        var horiz = g.dir[0] !== 0;     // 水平伸出的引脚排在竖直边上，按 y 排序
        g.items.sort(function (a, b) { return horiz ? (a.pin.y - b.pin.y) : (a.pin.x - b.pin.x); });
        // 切成一串一串：相邻端点之间不能夹别的网络的引脚，否则连线会把它们短路
        var runs = [];
        var cur = [g.items[0]];
        for (var rj = 1; rj < g.items.length; rj++) {
          var prev = cur[cur.length - 1], next = g.items[rj];
          var gap = horiz ? (next.pin.y - prev.pin.y) : (next.pin.x - prev.pin.x);
          if (gap <= 0 || gap > STUB * 3 || chainBlocked(prev.pin, next.pin, horiz, net.net)) {
            runs.push(cur); cur = [next];
          } else { cur.push(next); }
        }
        runs.push(cur);
        for (var ri = 0; ri < runs.length; ri++) {
          if (runs[ri].length >= 2 && (!best || runs[ri].length > best.run.length)) {
            best = { run: runs[ri], dir: g.dir, kind: kind };
          }
        }
      }

      var wired = {};
      // 锚点离任意引脚至少 MIN_PIN_DIST，否则符号/文字会压住引脚名
      function pinFar(x, y) {
        for (var pi0 = 0; pi0 < tips.length; pi0++) {
          var dx0 = tips[pi0].x - x, dy0 = tips[pi0].y - y;
          if (dx0 * dx0 + dy0 * dy0 < MIN_PIN_DIST * MIN_PIN_DIST) return false;
        }
        return true;
      }
      if (best) {
        var last = best.run[best.run.length - 1];
        // 符号放多远：标准逃逸长度起步，被元件/引脚/已有符号挡住就往外挪
        var escX = 0, escY = 0, box = null, rot = flagRotOf(best.dir, kind), chosen = null;
        for (var step = 2; step <= 6; step++) {
          var st = STUB * step;
          escX = last.pin.x + best.dir[0] * st;
          escY = last.pin.y + best.dir[1] * st;
          box = flagBox(escX, escY, rot, kind, net.net);
          var bad = !pinFar(escX, escY);
          if (!bad) {
            for (var bi = 0; bi < boxes.length; bi++) { if (boxHit(box, boxes[bi])) { bad = true; break; } }
          }
          if (!bad) {
            for (var fi = 0; fi < flagBoxes.length; fi++) { if (boxHit(box, flagBoxes[fi])) { bad = true; break; } }
          }
          if (!bad) { chosen = st; break; }
        }
        if (chosen === null) {
          chosen = STUB * 2;
          escX = last.pin.x + best.dir[0] * chosen;
          escY = last.pin.y + best.dir[1] * chosen;
          box = flagBox(escX, escY, rot, kind, net.net);
          stats.flagWarns++;
          skipped.push(net.net + ':' + last.ref + '/' + String(last.pin.pinNumber) +
            '（符号可能压到别的元件或引脚名）');
        }

        var pts = [];
        for (var pi = 0; pi < best.run.length; pi++) pts.push([best.run[pi].pin.x, best.run[pi].pin.y]);
        pts.push([escX, escY]);
        if (escX < 20 || escX > PAGE.w - 20 || escY < 20 || escY > PAGE.h - 20) {
          stats.flagWarns++;
          skipped.push(net.net + '（符号位置越出图纸 ' + escX + ',' + escY + '）');
        }
        for (var si = 0; si < pts.length - 1; si++) {
          taken.push({ net: net.net, a: pts[si], b: pts[si + 1] });
        }
        stats.routed++;
        stats.points += pts.length;
        routes.push({ net: net.net, points: pts, pinCount: best.run.length, kind: kind });
        flagBoxes.push(Object.assign({ net: net.net }, box));
        flags.push({ net: net.net, type: type, x: escX, y: escY, rotation: rot, kind: kind });
        obstacles.push({ x: escX, y: escY, net: net.net });
        stats.flags++;
        for (var wi = 0; wi < best.run.length; wi++) {
          wired[best.run[wi].ref + '.' + String(best.run[wi].pin.pinNumber)] = 1;
        }
      }

      // 其余引脚：先引出一小段短线，再把符号放在线端。
      // 直接落在引脚上时，符号会压住元件本体的位号/型号文字（实测 MP1584 的 GND 符号
      // 正压在 "MP1584EN-LF-Z" 上）。引出 STUB 之后符号整体离开本体，图面才像人画的。
      // 这里用 create（业务层）而不是源数据层 add，所以不存在"同网络只能 add 一次"
      // 的限制——同名但不相接的线各成一组（probe_same 实测）。
      for (var oi = 0; oi < items.length; oi++) {
        var oit = items[oi];
        if (wired[oit.ref + '.' + String(oit.pin.pinNumber)]) continue;
        var orot = flagRotOf(oit.dir, kind);
        var oesc = null, obox = null, ost = 0;
        for (var ostep = 2; ostep <= 6; ostep++) {
          var ox = snap(oit.pin.x + oit.dir[0] * STUB * ostep);
          var oy = snap(oit.pin.y + oit.dir[1] * STUB * ostep);
          if (ox < 20 || ox > PAGE.w - 20 || oy < 20 || oy > PAGE.h - 20) continue;
          if (!pinFar(ox, oy)) continue;
          var ob = flagBox(ox, oy, orot, kind, net.net);
          var oc = false;
          for (var cbi2 = 0; cbi2 < boxes.length; cbi2++) { if (boxHit(ob, boxes[cbi2])) { oc = true; break; } }
          if (!oc) { for (var cfi2 = 0; cfi2 < flagBoxes.length; cfi2++) { if (boxHit(ob, flagBoxes[cfi2])) { oc = true; break; } } }
          // 短线本身也不能从别的网络的符号/文字上穿过去
          if (!oc) {
            for (var cfi3 = 0; cfi3 < flagBoxes.length; cfi3++) {
              if (flagBoxes[cfi3].net === net.net) continue;
              if (segHitsBox([oit.pin.x, oit.pin.y], [ox, oy], flagBoxes[cfi3])) { oc = true; break; }
            }
          }
          if (oc) continue;
          oesc = [ox, oy]; obox = ob; ost = ostep; break;
        }
        if (oesc) {
          routes.push({ net: net.net, kind: kind,
                        points: [[oit.pin.x, oit.pin.y], oesc], pinCount: 1 });
          // 这条短线必须登记进 taken：早先漏了，信号线看不见它，
          // 于是 TXD/RXD 直接从电源短线上穿过去（CH340 板实测 3 处十字交叉，
          // 全部是"信号线穿过电源符号短线"）。登记后 linkTo 的 +300 交叉惩罚才生效。
          taken.push({ net: net.net, a: [oit.pin.x, oit.pin.y], b: oesc });
          stats.routed++;
          stats.points += 2;
          flagBoxes.push(Object.assign({ net: net.net }, obox));
          flags.push({ net: net.net, type: type, x: oesc[0], y: oesc[1], rotation: orot, kind: kind });
          obstacles.push({ x: oesc[0], y: oesc[1], net: net.net });
        } else {
          // 实在没有空位：退回"符号贴在引脚上"。电气上没问题，只是会压到本体文字。
          obox = flagBox(oit.pin.x, oit.pin.y, orot, kind, net.net);
          var clash = false;
          for (var cbi = 0; cbi < boxes.length; cbi++) { if (boxHit(obox, boxes[cbi])) { clash = true; break; } }
          for (var cfi = 0; cfi < flagBoxes.length; cfi++) { if (boxHit(obox, flagBoxes[cfi])) { clash = true; break; } }
          if (clash) {
            stats.flagWarns++;
            skipped.push(net.net + ':' + oit.ref + '/' + String(oit.pin.pinNumber) +
              '（符号位置与相邻元件重叠）');
          }
          if (oit.pin.x < 20 || oit.pin.x > PAGE.w - 20 || oit.pin.y < 20 || oit.pin.y > PAGE.h - 20) {
            stats.flagWarns++;
            skipped.push(net.net + ':' + oit.ref + '（符号在图纸边界外）');
          }
          flagBoxes.push(Object.assign({ net: net.net }, obox));
          flags.push({ net: net.net, type: type, x: oit.pin.x, y: oit.pin.y, rotation: orot, kind: kind });
          obstacles.push({ x: oit.pin.x, y: oit.pin.y, net: net.net });
        }
        stats.flags++;
      }
    }

    /* ============ 两脚真直连（同网两点一根线 + 线上挂 1 个标签） ============
     * 从 directRoute 计算、commitRoute 提交分成两步：多脚网 busRoute 失败后要枚举
     * 多对引脚挑最优的那一对，试算期间不能修改 taken/labelPts/labelBoxes。
     */
    function directRoute(netName, pa, pb, ctxD) {
      var linkAB = linkTo(pa.esc, pb.pin, pb.dir, ctxD);
      var linkBA = linkTo(pb.esc, pa.pin, pa.dir, ctxD);
      var pickD = null, headD = null;
      if (linkAB && linkAB.cost === 0) { pickD = linkAB.pts; headD = pa; }
      else if (linkBA && linkBA.cost === 0) { pickD = linkBA.pts; headD = pb; }
      if (!pickD) return null;
      var rawD = [[headD.pin.x, headD.pin.y], [headD.esc[0], headD.esc[1]]].concat(pickD);
      var ptsD = [rawD[0]];
      for (var dqi = 1; dqi < rawD.length; dqi++) {
        var dqp = ptsD[ptsD.length - 1];
        if (rawD[dqi][0] === dqp[0] && rawD[dqi][1] === dqp[1]) continue;
        ptsD.push(rawD[dqi]);
      }
      // 标签锚点：内部顶点优先（必在导线上），不够再试各段中点（吸附后可能离线，须复核在线上）。
      // 引脚 35 单位内的锚点会让文字压到引脚名/位号（实测观感），先试远离两端的候选。
      var lenD = String(netName || '').length;
      var candD = [];
      for (var cvi = 1; cvi < ptsD.length - 1; cvi++) candD.push(ptsD[cvi]);
      // 沿每段每 STUB 采样：两条平行直连线的中点重合时（UDP/UDN 同高直线），
      // 首个标签落位后第二个标签在中点被占，需要沿线挪开几格才找得到空位。
      for (var csi = 0; csi + 1 < ptsD.length; csi++) {
        var cA = ptsD[csi], cB = ptsD[csi + 1];
        var cdx = cB[0] - cA[0], cdy = cB[1] - cA[1];
        candD.push([snap((cA[0] + cB[0]) / 2), snap((cA[1] + cB[1]) / 2)]);
        var cSteps = Math.round(Math.max(Math.abs(cdx), Math.abs(cdy)) / STUB);
        for (var cSk = 1; cSk < cSteps; cSk++) {
          candD.push([snap(cA[0] + cdx * cSk / cSteps), snap(cA[1] + cdy * cSk / cSteps)]);
        }
      }
      var paXY = [pa.pin.x, pa.pin.y], pbXY = [pb.pin.x, pb.pin.y];
      var farFromPins = function (p) {
        return (Math.abs(p[0] - paXY[0]) + Math.abs(p[1] - paXY[1]) >= 35) &&
               (Math.abs(p[0] - pbXY[0]) + Math.abs(p[1] - pbXY[1]) >= 35);
      };
      var candTry = candD.filter(farFromPins).concat(candD);
      // 锚点所在线段是横是竖，决定标签文字往 +x 还是 +y 伸
      var vertAt = function (px, py) {
        for (var vvi = 0; vvi + 1 < ptsD.length; vvi++) {
          var vA = ptsD[vvi], vB = ptsD[vvi + 1];
          if (vA[0] === vB[0] && px === vA[0]
              && py >= Math.min(vA[1], vB[1]) && py <= Math.max(vA[1], vB[1])) return true;
        }
        return false;
      };
      for (var ai2 = 0; ai2 < candTry.length; ai2++) {
        var axD = candTry[ai2][0], ayD = candTry[ai2][1];
        var onWire = false;
        for (var wvi = 0; wvi + 1 < ptsD.length; wvi++) {
          var sA = ptsD[wvi], sB = ptsD[wvi + 1];
          if (sA[1] === sB[1] && ayD === sA[1]
              && axD >= Math.min(sA[0], sB[0]) && axD <= Math.max(sA[0], sB[0])) { onWire = true; break; }
          if (sA[0] === sB[0] && axD === sA[0]
              && ayD >= Math.min(sA[1], sB[1]) && ayD <= Math.max(sA[1], sB[1])) { onWire = true; break; }
        }
        if (!onWire) continue;
        if (!pointFree(axD, ayD, netName, vertAt(axD, ayD), lenD)) continue;
        return { points: ptsD, anchor: [axD, ayD], vertical: vertAt(axD, ayD) };
      }
      return null;
    }

    function commitDirect(netName, dr) {
      for (var sdi = 0; sdi + 1 < dr.points.length; sdi++) {
        taken.push({ net: netName, a: dr.points[sdi], b: dr.points[sdi + 1] });
      }
      labelPts.push(dr.anchor);
      labelBoxes.push(labelBox(dr.anchor[0], dr.anchor[1], String(netName || '').length, dr.vertical));
      stats.routed++;
      stats.points += dr.points.length;
      stats.directWired = (stats.directWired || 0) + 1;
      routes.push({ net: netName, points: dr.points, pinCount: 2,
                    kind: 'direct', bare: true, label: dr.anchor });
    }

    /* ================= 第二遍：信号网络（短线 + 网络标签） ================= */
    // 为什么不画引脚到引脚的长线：
    //   实测（降压板）把各网络按引脚顺序连成长折线后，5 条线在同一个 y 通道上互相压线，
    //   被 EDA 并进同一个 WIRE 组，组名继承第一条线的 COMP，整板 26 个引脚有 20 个变成 COMP。
    //   交叉/共线在机器人布线里靠故意走线排布很难保证，而"短线 + 同名标签"没有这个问题。
    // 语义已验证（probe_label2）：两条互不相接的线各挂一个同名标签 XX，
    //   两条线的 net 都变成 XX，且仍是两个独立 primitive——标签即连通，不接触不并组。
    // 所以信号网络一律：引脚伸出一小段短线（不带名）+ 线端挂标签。

    // 处理顺序（busWiring 开启时）：≥3 脚的多脚信号网先于 2 脚网，多脚网之间脚数多者优先。
    // 实测（buck 旋转后）：2 脚 BST 的直连线先排，横在 U1 下方把 SW 四脚干线
    // 的通道占了（搭线/交叉罚分全落在干线上）→ SW 退化成 4 个孤立标签；
    // 多脚网是结构主干，先给它通道，零碎两脚网再绕开。
    // 同为多脚网时脚数多者优先（SW 4 脚先于 FB 3 脚）：FB 3 脚横跨两行时若先布，
    // 会选"绕过第一行下方、竖线从元件缝隙穿过"的绕行树，把 SW 通道截断；
    // SW 先占住芯片上方干线后，FB 退回标签短接（观感正常），不再抢主干通道。
    // 总线未开启时保持原顺序。
    var sigList = [];
    for (var sn = 0; sn < nets.length; sn++) {
      var sN = nets[sn];
      if (flagKindOf(sN.net)) continue;
      var sItems = resolveItems(sN);
      if (!sItems.length) continue;
      sigList.push({ net2: sN, items2: sItems, idx: sn });
    }
    if (BUS_ON) {
      sigList.sort(function (a, b) {
        var pa = a.items2.length >= 3 ? 0 : 1, pb = b.items2.length >= 3 ? 0 : 1;
        var na = pa ? 0 : a.items2.length, nb = pb ? 0 : b.items2.length;
        return pa - pb || nb - na || a.idx - b.idx;
      });
    }
    for (var si2 = 0; si2 < sigList.length; si2++) {
      var net2 = sigList[si2].net2;
      var items2 = sigList[si2].items2;

      // 真实连线优先（opt-in）：≥3 脚的信号网先试 T 形干线树，整棵树只挂 1 个标签
      if (BUS_ON && items2.length >= 3) {
        var busS = busRoute(net2.net, items2, 'tag', null);
        if (busS) {
          var flatS = [];
          for (var bsi = 0; bsi < busS.segments.length; bsi++) {
            var bss = busS.segments[bsi];
            taken.push({ net: net2.net, a: bss[0], b: bss[1] });
            flatS.push([bss[0][0], bss[0][1], bss[1][0], bss[1][1]]);
          }
          labelPts.push(busS.anchor);
          labelBoxes.push(busS.labelBox);
          routes.push({ net: net2.net, kind: 'tag', bus: true, pinCount: items2.length,
                        segments: flatS, points: [], label: busS.anchor, bare: true });
          stats.routed++;
          stats.points += flatS.length * 2;
          stats.busNets = (stats.busNets || 0) + 1;
          stats.busSegs = (stats.busSegs || 0) + flatS.length;
          continue;
        }
      }

      /* ---- 信号网：优先真直连 ----
       * 人画图的习惯：D+/D-/TXD/RXD 这类两点网直接一根导线连过去，而不是
       * 两个独立短线各挂一个同名标签（标签满天飞的观感主要就是这么来的）。
       * 门槛从严：只有在「逃逸点 -> 逃逸点」能找到代价 0 的正交通道
       * （不穿元件、不压别的网络的引脚/符号锚点、不与别的网共线重叠）才直连；
       * 找不到就退回下面的短线+标签画法，绝不强行拉线。
       * 网络命名仍然交给标签（空名导线 + 锚点落在导线上的同名标签，
       * probe_label2 实测语义），锚点选在导线内部顶点/段中点，不贴引脚。 */
      if (items2.length === 2) {
        var ctxD = { boxes: boxes, taken: taken, net: net2.net,
                     obstacles: obstacles.concat(escPts), flagBoxes: flagBoxes };
        var dr2 = directRoute(net2.net, items2[0], items2[1], ctxD);
        if (dr2) {
          commitDirect(net2.net, dr2);
          continue;   // 本网络完成，不走下面的短线+标签
        }
      } else if (BUS_ON && items2.length >= 3) {
        // 多脚网 busRoute 不成树时的兜底（2026-12-21，CH340 板 UDP/UDN）：
        // 3 脚网里往往有一对天然对齐的脚（Type-C 的 DP1 恰好与 CH340 的 D+ 同高），
        // 成不了 T 形干线不代表一根直连线都画不出来。枚举网内各对引脚试直连，
        // 优先「同轴对齐」（一条直线最干净），其次路径最短；连上一对后其余脚
        // 仍走下面的短线+标签（同名标签保证网络合并）。这样 3 个孤立标签
        // 能变成「1 根真线（带标签）+ 1 个补标签」，D+/D- 在图上就是实连的。
        var ctxM = { boxes: boxes, taken: taken, net: net2.net,
                     obstacles: obstacles.concat(escPts), flagBoxes: flagBoxes };
        var bestPair = null;
        for (var piM = 0; piM < items2.length; piM++) {
          for (var pjM = piM + 1; pjM < items2.length; pjM++) {
            var drM = directRoute(net2.net, items2[piM], items2[pjM], ctxM);
            if (!drM) continue;
            var lenM = 0;
            for (var liM = 0; liM + 1 < drM.points.length; liM++) {
              lenM += Math.abs(drM.points[liM + 1][0] - drM.points[liM][0]) +
                      Math.abs(drM.points[liM + 1][1] - drM.points[liM][1]);
            }
            var paM = items2[piM].pin, pbM = items2[pjM].pin;
            // 先连「跨器件」的一对（连接器↔芯片才是真正要画出来的信号线），
            // 同器件两脚互连（Type-C 的 DN1/DN2 本就同网）放最后：实测先连它会在
            // 连接器引脚列旁竖起一条绕线，反而把另一对同高脚的直线通道截断。
            var sameCompM = (items2[piM].ref === items2[pjM].ref) ? 1 : 0;
            var alignedM = (paM.x === pbM.x || paM.y === pbM.y) ? 0 : 1;
            if (!bestPair || sameCompM < bestPair.sameComp ||
                (sameCompM === bestPair.sameComp && alignedM < bestPair.aligned) ||
                (sameCompM === bestPair.sameComp && alignedM === bestPair.aligned && lenM < bestPair.len)) {
              bestPair = { dr: drM, sameComp: sameCompM, aligned: alignedM, len: lenM, i: piM, j: pjM };
            }
          }
        }
        if (bestPair) {
          commitDirect(net2.net, bestPair.dr);
          items2 = items2.filter(function (_, kM) { return kM !== bestPair.i && kM !== bestPair.j; });
        }
      }

      // 同一条边上、同网的相邻引脚先串成一条短线（和电源网络同一套分组规则），
      // 这样一排相同网络的引脚只出一个标签，不会挤一排标签。
      var groups2 = {};
      for (var gi2 = 0; gi2 < items2.length; gi2++) {
        var it2 = items2[gi2];
        var axis2 = it2.dir[0] !== 0 ? it2.pin.x : it2.pin.y;
        var key2 = it2.ref + '|' + it2.dir[0] + ',' + it2.dir[1] + '|' + axis2;
        if (!groups2[key2]) groups2[key2] = { dir: it2.dir, items: [] };
        groups2[key2].items.push(it2);
      }
      for (var gk2 in groups2) {
        var g2 = groups2[gk2];
        var horiz2 = g2.dir[0] !== 0;
        g2.items.sort(function (a, b) { return horiz2 ? (a.pin.y - b.pin.y) : (a.pin.x - b.pin.x); });
        var runs2 = [];
        var cur2 = [g2.items[0]];
        for (var rj2 = 1; rj2 < g2.items.length; rj2++) {
          var prev2 = cur2[cur2.length - 1], next2 = g2.items[rj2];
          var gap2 = horiz2 ? (next2.pin.y - prev2.pin.y) : (next2.pin.x - prev2.pin.x);
          if (gap2 <= 0 || gap2 > STUB * 3 || chainBlocked(prev2.pin, next2.pin, horiz2, net2.net)) {
            runs2.push(cur2); cur2 = [next2];
          } else { cur2.push(next2); }
        }
        runs2.push(cur2);

        for (var ri2 = 0; ri2 < runs2.length; ri2++) {
          var run2 = runs2[ri2];
          var last2 = run2[run2.length - 1];
          var len2 = String(net2.net || '').length;
          var vert2 = !horiz2;      // 出线是竖的 -> 标签文字竖排向 +y 伸
          var lx = 0, ly = 0, found = false;
          // 候选顺序：先按"交错逃逸"偏好（奇数段从 100 起、相邻引脚横向错开约 60），
          // 扫不到再回落到近处空位。
          // 早先只从 stStart 起扫、扫不到就整段放弃：UDP 在 J1/B6 上 255/275 明明有空位，
          // 却因为 stStart=5 从没试过，直接退化成"一格短线 + 标签压在引脚列上"（实测 7 处贴引脚）。
          // labelBoxes 的碰撞检查已经能挡住竖排叠罗汉，交错只该是偏好，不该是硬门槛。
          var runKey = last2.ref + '|' + g2.dir[0] + ',' + g2.dir[1];
          var runIdx = labelRun[runKey] || 0;
          labelRun[runKey] = runIdx + 1;
          var cand2 = (runIdx % 2 === 0) ? [2, 3, 4, 5, 6, 7, 8] : [5, 6, 7, 8, 2, 3, 4];
          for (var ci2 = 0; ci2 < cand2.length; ci2++) {
            var st2 = cand2[ci2];
            lx = snap(last2.pin.x + g2.dir[0] * STUB * st2);
            ly = snap(last2.pin.y + g2.dir[1] * STUB * st2);
            if (lx < 20 || lx > PAGE.w - 20 || ly < 20 || ly > PAGE.h - 20) continue;
            if (pointFree(lx, ly, net2.net, vert2, len2, [last2.pin.x, last2.pin.y])) { found = true; break; }
          }
          var pts2 = [];
          for (var pi2 = 0; pi2 < run2.length; pi2++) pts2.push([run2[pi2].pin.x, run2[pi2].pin.y]);
          if (found) {
            pts2.push([lx, ly]);
          } else {
            // 周边没有空位：只留一格短线，标签挂在短线末端。
            // 不能把标签直接放在引脚坐标上——实测那样 addNetLabel 会静默失败
            // （555 板的 TIMING 有 1 个引脚因此丢了网络名，引脚复核抓到的）。
            // 文字压到相邻文字属于观感问题，丢网络名是电气问题，取前者。
            lx = snap(last2.pin.x + g2.dir[0] * GRID);
            ly = snap(last2.pin.y + g2.dir[1] * GRID);
            pts2.push([lx, ly]);
            stats.labelWarns = (stats.labelWarns || 0) + 1;
            skipped.push(net2.net + ':' + last2.ref + '/' + String(last2.pin.pinNumber) +
              '（周边无空位，只留一格短线挂标签）');
          }
          for (var s2 = 0; s2 < pts2.length - 1; s2++) {
            taken.push({ net: net2.net, a: pts2[s2], b: pts2[s2 + 1] });
          }
          stats.points += pts2.length;
          labelPts.push([lx, ly]);
          labelBoxes.push(labelBox(lx, ly, len2, vert2));
          stats.routed++;
          // 网络命名一律交给标签：导线用空名创建。
          // 实测对比（同板同布局）：直接给导线写网络名 → 26 个引脚有 6 个被改成别的网络
          // （VOUT 吞掉了整条 SW）；空名导线 + 同名标签 → 26/26 全对。所以这里是标签命名。
          routes.push({ net: net2.net, points: pts2, pinCount: run2.length,
                        kind: 'tag', bare: true, label: [lx, ly] });
        }
      }
    }

    if (DEBUG_NET) stats.debug = debugLog;
    return { routes: routes, flags: flags, skipped: skipped, stats: stats, grid: GRID };
  }

  return { planRoutes: planRoutes, snap: snap, onGrid: onGrid, flagKindOf: flagKindOf,
           rotOf: rotOf, flagRotOf: flagRotOf, flagDirOf: flagDirOf, flagBox: flagBox,
           labelBox: labelBox, segCross: segCross, segMeet: segMeet,
           // dirOf / escapeOf 导出给单测用：测试要按同一份规则算"别的引脚的逃逸点"
           dirOf: dirOf, escapeOf: escapeOf,
           _grid: function () { return GRID; } };
})();

/**
 * wishcast 原理图布局装箱（纯函数，无 EDA 依赖）
 *
 * 从 backends.py 的 JS 模板里抽出来的：布局是"观感"问题，必须能脱离 EDA 单测，
 * 否则每次调间距都要真机建工程看图，改一次等几分钟。
 *
 * 规则：
 *   - 元件按功能组聚拢（grp 相邻同号归并成一组），组内紧凑、组间留白
 *   - 一行装不下整组就整组换行，不拆散（超大组才退回逐元件装箱）
 *   - 超大组逐元件装箱时按行宽均衡切行（5+2 改成 4+3，不再出现瘦长尾行）
 *   - 每行在"最宽行"内水平居中（短行不再贴着左边）
 *   - 全部内容在图纸可用区内居中
 *   - 所有落点吸附到网格（默认 5 单位），否则布线器端点会落在网格外
 *
 * 入参 items：[{ ref, grp, w, h, minX, minY }]，其中 w/h 是含引脚外框的宽高，
 * minX/minY 是外框相对元件原点的偏移（库符号几何给的）。
 * 出参：原地写回 items[].x / .y / .box，并返回 { groups, rowsBottom, centered, warn }。
 */
var WISHCAST_LAYOUT = (function () {
  'use strict';

  function snapTo(v, g) { return Math.round(v / g) * g; }

  // 超大组逐元件装箱：先按顺序贪心得到行数 k，再二分出"能装进 k 行的最小行宽"，
  // 让各行宽度尽量接近。例：7 个同宽元件原来 5+2，现在 4+3。
  function balancedBreaks(list, availW, gap) {
    if (!list.length) return [];
    var maxItem = 0, n = list.length;
    for (var i = 0; i < n; i++) maxItem = Math.max(maxItem, list[i].w);
    // 贪心行数
    var k = 1, cw = 0;
    for (var j = 0; j < n; j++) {
      var w = list[j].w;
      if (cw === 0) cw = w;
      else if (cw + gap + w <= availW + 1e-9) cw += gap + w;
      else { k++; cw = w; }
    }
    if (k <= 1) return [list];
    var fits = function (T) {
      var rows = 1, c = 0;
      for (var q = 0; q < n; q++) {
        var ww = list[q].w;
        if (c === 0) c = ww;
        else if (c + gap + ww <= T + 1e-9) c += gap + ww;
        else { rows++; c = ww; }
      }
      return rows <= k;
    };
    var lo = maxItem, hi = availW;
    for (var it = 0; it < 40; it++) {
      var mid = (lo + hi) / 2;
      if (fits(mid)) hi = mid; else lo = mid;
    }
    var T = hi + 1e-6;
    var out = [], row = [], rc = 0;
    for (var p = 0; p < n; p++) {
      var wp = list[p].w;
      if (!row.length) { row = [list[p]]; rc = wp; }
      else if (rc + gap + wp <= T) { row.push(list[p]); rc += gap + wp; }
      else { out.push(row); row = [list[p]]; rc = wp; }
    }
    if (row.length) out.push(row);
    if (out.length > k) {
      // 浮点边界兜底：退回贪心切行，保证不超宽
      out = []; row = []; rc = 0;
      for (var z = 0; z < n; z++) {
        var wz = list[z].w;
        if (!row.length) { row = [list[z]]; rc = wz; }
        else if (rc + gap + wz <= availW + 1e-9) { row.push(list[z]); rc += gap + wz; }
        else { out.push(row); row = [list[z]]; rc = wz; }
      }
      if (row.length) out.push(row);
    }
    return out;
  }

  // 主功率芯片的摆向（0 或 180°）：
  // 库符号 MP1584EN / MT3608 都是 SW 在左、IN(VIN) 在右；原理图习惯"输入在左、
  // 输出在右"，正放时 SW 侧的 L1/D1 全部排在芯片反侧，SW 线只能从芯片顶上绕一圈
  // （buck 实测）。把 SW 在左、IN/VIN 在右的符号转 180°，输入脚朝左、SW 朝右，
  // 和信号流布局（C_IN → U1 → L1 → D1）同向。没有 SW 脚或朝向本来就对的返回 0。
  function pickRot(pins) {
    if (!pins || !pins.length) return 0;
    var sw = null, inp = null;
    for (var i = 0; i < pins.length; i++) {
      var nm = String(pins[i].pinName || pins[i].name || '').toUpperCase().replace(/\s+/g, '');
      if (!sw && (nm === 'SW' || nm === 'SW1' || nm === 'LX' || nm === 'SWO')) sw = pins[i];
      if (!inp && (nm === 'VIN' || nm === 'IN' || nm === 'IN1' || nm === 'VIN1')) inp = pins[i];
    }
    if (!sw || !inp) return 0;
    // SW 在输入脚的左侧（库符号 SW 在左、IN/VIN 在右）才转：比较两脚 x 相对大小，
    // 不依赖坐标原点是符号中心还是页面绝对坐标（真机取相对几何、离线 dump 是绝对坐标）
    if (sw.x < inp.x) return 180;
    return 0;
  }

  function pack(items, page, opts) {
    opts = opts || {};
    var PG = page || { w: 1169, h: 826 };
    var MARGIN_X = opts.marginX === undefined ? 70 : opts.marginX;
    var MARGIN_TOP = opts.marginTop === undefined ? 150 : opts.marginTop;
    var MARGIN_BOTTOM = opts.marginBottom === undefined ? 150 : opts.marginBottom;
    // GAP_X 是元件"含引脚外框"之间的净空：要同时放得下引脚出线、标签/符号文字，
    // 以及"锚点离任意引脚 ≥ MIN_PIN_DIST(40)"这条硬约束。
    // 110 时 J1 这类 16 脚连接器右侧的标签找不到空位（实测只能贴到引脚上），
    // 所以默认给到 150。
    var GAP_X = opts.gapX === undefined ? 150 : opts.gapX;
    var GAP_Y = opts.gapY === undefined ? 60 : opts.gapY;
    var GROUP_GAP = opts.groupGap === undefined ? 190 : opts.groupGap;
    var g = opts.grid || 5;
    var warn = [];

    var grpOf = function (it) { return it.grp === undefined ? 1 : (Number(it.grp) || 0); };

    // 相邻同组号归并成组；组内保持入参顺序（本身就是信号流向）
    var groups = [];
    for (var i = 0; i < items.length; i++) {
      var gi = grpOf(items[i]);
      if (!groups.length || groups[groups.length - 1].grp !== gi) groups.push({ grp: gi, items: [items[i]] });
      else groups[groups.length - 1].items.push(items[i]);
    }

    var groupW = function (garr) {
      var s = 0;
      for (var k = 0; k < garr.items.length; k++) s += garr.items[k].w;
      return s + GAP_X * Math.max(0, garr.items.length - 1);
    };

    var rows = [];
    var curRow = null;
    var curX = MARGIN_X, rowTop = MARGIN_TOP, rowH = 0, maxRight = MARGIN_X;

    var startRow = function () {
      curRow = { top: rowTop, h: 0, items: [] };
      rows.push(curRow);
      return curRow;
    };
    startRow();

    var wrapRow = function () {
      curX = MARGIN_X;
      rowTop += rowH + GAP_Y;
      rowH = 0;
      startRow();
    };

    var place = function (it) {
      // 外框垂直居中于行，元件原点 = 外框左边界 - minX
      var boxCy = rowTop + Math.max(rowH, it.h) / 2;
      var ox = snapTo(curX - it.minX, g);
      var oy = snapTo(boxCy - (it.minY + it.h / 2), g);
      it._minY = it.minY;
      it.x = ox;
      it.y = oy;
      it.box = { x1: ox + it.minX, y1: oy + it.minY, x2: ox + it.minX + it.w, y2: oy + it.minY + it.h };
      curX += it.w + GAP_X;
      if (it.h > rowH) rowH = it.h;
      if (curRow) {
        curRow.items.push(it);
        if (it.h > curRow.h) curRow.h = it.h;
      }
      if (it.box.x2 > maxRight) maxRight = it.box.x2;
      if (it.box.x1 < 0 || it.box.x2 > PG.w) warn.push(it.ref + ' 横向超出图纸');
      if (it.box.y1 < 0 || it.box.y2 > PG.h) warn.push(it.ref + ' 纵向超出图纸');
    };

    for (var gi2 = 0; gi2 < groups.length; gi2++) {
      var garr = groups[gi2];
      var gw = groupW(garr);
      var availW = PG.w - 2 * MARGIN_X;
      if (gw > availW) {
        // 整组装不下一行（超大组，如 STM32+OLED / 单组功率链）：组内退回逐元件装箱。
        // 先换到干净的新行，再按行宽均衡切行（避免 5+2 这种瘦尾行）。
        if (curX > MARGIN_X) wrapRow();
        var sub = balancedBreaks(garr.items, availW, GAP_X);
        for (var sb = 0; sb < sub.length; sb++) {
          if (sb > 0) wrapRow();
          for (var sk = 0; sk < sub[sb].length; sk++) place(sub[sb][sk]);
        }
        continue;
      }
      if (curX > MARGIN_X) {
        if (curX + GROUP_GAP + gw > PG.w - MARGIN_X) {
          // 本行装不下整组：整组换行，不拆散。
          // 试过"换行后对齐上一组起点"（让去耦电容落在主芯片正下方），
          // 实测更差：左半边空着、右侧堆成一条、末位元件贴到右边界，还多一处交叉。
          // 所以换行一律回左边距，整块内容再整体居中——两行都落在图纸中部。
          wrapRow();
        } else {
          curX += GROUP_GAP;
        }
      }
      for (var k3 = 0; k3 < garr.items.length; k3++) place(garr.items[k3]);
    }

    // 行内垂直居中校正：place 时行高是随放置增量增长的，先放的小元件按当时的
    // 临时行高对齐，后面高的主芯片把行撑高后它就掉到行底（uart 实测 C_V3 掉到
    // U1 下方 35）。全部放完按最终行高重算一遍，再把 y 吸附回网格。
    for (var rv0 = 0; rv0 < rows.length; rv0++) {
      var rowV = rows[rv0];
      if (!rowV.items.length) continue;
      for (var rv1 = 0; rv1 < rowV.items.length; rv1++) {
        var itV = rowV.items[rv1];
        var oyV = snapTo(rowV.top + rowV.h / 2 - (itV._minY + itV.h / 2), g);
        var dyV = oyV - itV.y;
        if (!dyV) continue;
        itV.y = oyV;
        itV.box = { x1: itV.box.x1, y1: itV.box.y1 + dyV,
                    x2: itV.box.x2, y2: itV.box.y2 + dyV };
      }
    }

    // 行顺序翻转：上面按 y 递增（从下往上）叠行，第一组会落到图纸最下面，
    // 多行时阅读顺序成了"从下往上"。这里把各行按逆序重新贴到原纵向范围内，
    // 让第一组在最上方、后续组向下排（阅读方向 从上到下、从左到右），
    // 行高/行内相对位置/总占用高度都不变（不影响后续居中与避让计算）。
    var rowList0 = rows.filter(function (r) { return r.items.length; });
    if (rowList0.length > 1) {
      var yCur = MARGIN_TOP;
      for (var rv = rowList0.length - 1; rv >= 0; rv--) {
        var rrow = rowList0[rv];
        var delta = yCur - rrow.top;
        for (var rvi = 0; rvi < rrow.items.length; rvi++) {
          var rvit = rrow.items[rvi];
          // 平移后仍要把原点吸附回网格：行高来自真实符号尺寸（可能带小数），
          // 直接加 delta 会把全部引脚带离 5 网格，布线器直接拒绝（offGridPins=17 实测）
          var dvi = snapTo(rvit.y + delta, g) - rvit.y;
          rvit.y += dvi;
          rvit.box = { x1: rvit.box.x1, y1: rvit.box.y1 + dvi,
                       x2: rvit.box.x2, y2: rvit.box.y2 + dvi };
        }
        rrow.top = yCur;
        yCur += rrow.h + GAP_Y;
      }
    }

    // 逐行在"最宽行"内水平居中：短行不再孤零零贴左，整块外轮廓左右对称
    var rowList = rows.filter(function (r) { return r.items.length; });
    var maxRowW = 0;
    var rowW = [];
    for (var r0 = 0; r0 < rowList.length; r0++) {
      var rr = rowList[r0];
      var mn = Infinity, mx = -Infinity;
      for (var q0 = 0; q0 < rr.items.length; q0++) {
        mn = Math.min(mn, rr.items[q0].box.x1);
        mx = Math.max(mx, rr.items[q0].box.x2);
      }
      var ww0 = mx - mn;
      rowW.push(ww0);
      if (ww0 > maxRowW) maxRowW = ww0;
    }
    for (var r1 = 0; r1 < rowList.length; r1++) {
      var dxr = snapTo(Math.max(0, (maxRowW - rowW[r1]) / 2), g);
      if (!dxr) continue;
      for (var q1 = 0; q1 < rowList[r1].items.length; q1++) {
        var iq = rowList[r1].items[q1];
        iq.x += dxr;
        iq.box = { x1: iq.box.x1 + dxr, y1: iq.box.y1, x2: iq.box.x2 + dxr, y2: iq.box.y2 };
      }
    }
    // 行锚定（opts.anchorRows）：第二行起左端对齐首行最宽元件（主芯片）的左缘，
    // 让反馈/补偿/去耦这些附属行跟着芯片在图纸上的位置排，而不是各自居中漂到
    // 图纸另一边（buck 实测：行 2 的 R_COMP 被居中到 C_IN 下方，COMP 线横穿 U1
    // 一整页才接到芯片右侧的 COMP 脚）。放不下（越出可用区）就保持居中。
    if (opts.anchorRows === true && rowList.length > 1) {
      var row0a = rowList[0];
      var widestA = null;
      for (var a0 = 0; a0 < row0a.items.length; a0++) {
        if (!widestA || row0a.items[a0].w > widestA.w) widestA = row0a.items[a0];
      }
      if (widestA) {
        for (var a1 = 1; a1 < rowList.length; a1++) {
          var rrA = rowList[a1];
          var mnA = Infinity, mxA = -Infinity;
          for (var a2 = 0; a2 < rrA.items.length; a2++) {
            mnA = Math.min(mnA, rrA.items[a2].box.x1);
            mxA = Math.max(mxA, rrA.items[a2].box.x2);
          }
          var shA = snapTo(widestA.box.x1 - mnA, g);
          if (!shA) continue;
          if (mnA + shA < MARGIN_X - 1e-6 || mxA + shA > PG.w - MARGIN_X + 1e-6) continue;
          for (var a3 = 0; a3 < rrA.items.length; a3++) {
            rrA.items[a3].x += shA;
            rrA.items[a3].box = { x1: rrA.items[a3].box.x1 + shA, y1: rrA.items[a3].box.y1,
                                  x2: rrA.items[a3].box.x2 + shA, y2: rrA.items[a3].box.y2 };
          }
        }
      }
    }

    // 内容整体居中：按实际外轮廓平移到可用区正中（锚定后左右边界可能不再是 MARGIN_X）
    var minLeft = Infinity, maxRight = -Infinity, minBottom = Infinity, maxTop = -Infinity;
    for (var b0 = 0; b0 < items.length; b0++) {
      var ix0 = items[b0];
      minLeft = Math.min(minLeft, ix0.box.x1);
      maxRight = Math.max(maxRight, ix0.box.x2);
      minBottom = Math.min(minBottom, ix0.box.y1);
      maxTop = Math.max(maxTop, ix0.box.y2);
    }
    var usedW = maxRight - minLeft;
    var usedH = maxTop - minBottom;
    var dx = snapTo(Math.max(0, (PG.w - 2 * MARGIN_X - usedW) / 2 + (MARGIN_X - minLeft)), g);
    var dy = snapTo(Math.max(0, (PG.h - MARGIN_TOP - MARGIN_BOTTOM - usedH) / 2
                                 + (MARGIN_TOP - minBottom)), g);
    if (dx || dy) {
      for (var m = 0; m < items.length; m++) {
        items[m].x += dx;
        items[m].y += dy;
        items[m].box = {
          x1: items[m].box.x1 + dx, y1: items[m].box.y1 + dy,
          x2: items[m].box.x2 + dx, y2: items[m].box.y2 + dy,
        };
      }
    }

    // 可选避让区（如左下角设计说明、右下标题栏）：整体居中后若仍有元件外框落进
    // 避让矩形，就把整块内容沿 y 增大方向平移出矩形（吸附网格）；
    // 若会顶出图纸上边界则封顶，仍冲突记 warn —— 不为了观感把元件挤到图框外。
    var reserveShift = 0;
    var reserves = opts.reserve || [];
    if (reserves.length && items.length) {
      for (var pass = 0; pass < 4; pass++) {
        var maxY2 = -Infinity;
        for (var m0 = 0; m0 < items.length; m0++) maxY2 = Math.max(maxY2, items[m0].box.y2);
        var need = 0;
        for (var m1 = 0; m1 < items.length; m1++) {
          var bx0 = items[m1].box;
          for (var rq = 0; rq < reserves.length; rq++) {
            var R = reserves[rq];
            if (bx0.x1 < R.x2 && bx0.x2 > R.x1 && bx0.y1 < R.y2 && bx0.y2 > R.y1) {
              need = Math.max(need, snapTo(R.y2 - bx0.y1, g));
            }
          }
        }
        if (need <= 0) break;
        if (maxY2 + need > PG.h - 20) {
          need = snapTo((PG.h - 20) - maxY2, g);
          if (need <= 0) { warn.push('避让区冲突：内容已占满图纸高度'); break; }
        }
        for (var m2 = 0; m2 < items.length; m2++) {
          items[m2].y += need;
          items[m2].box = {
            x1: items[m2].box.x1, y1: items[m2].box.y1 + need,
            x2: items[m2].box.x2, y2: items[m2].box.y2 + need,
          };
        }
        reserveShift += need;
      }
    }

    return {
      items: items,
      groups: groups.map(function (gg) {
        return { grp: gg.grp, refs: gg.items.map(function (q) { return q.ref; }) };
      }),
      rowsBottom: rowTop + rowH,
      centered: { dx: dx, dy: dy },
      reserveShift: reserveShift,
      page: PG,
      warn: warn,
    };
  }

  return { pack: pack, snapTo: snapTo, pickRot: pickRot };
})();

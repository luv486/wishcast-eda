/**
 * wishcast 原理图布局装箱（纯函数，无 EDA 依赖）
 *
 * 从 backends.py 的 JS 模板里抽出来的：布局是"观感"问题，必须能脱离 EDA 单测，
 * 否则每次调间距都要真机建工程看图，改一次等几分钟。
 *
 * 规则：
 *   - 元件按功能组聚拢（grp 相邻同号归并成一组），组内紧凑、组间留白
 *   - 一行装不下整组就整组换行，不拆散（超大组才退回逐元件装箱）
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

    var curX = MARGIN_X, rowTop = MARGIN_TOP, rowH = 0, maxRight = MARGIN_X;
    var place = function (it) {
      // 外框垂直居中于行，元件原点 = 外框左边界 - minX
      var boxCy = rowTop + Math.max(rowH, it.h) / 2;
      var ox = snapTo(curX - it.minX, g);
      var oy = snapTo(boxCy - (it.minY + it.h / 2), g);
      it.x = ox;
      it.y = oy;
      it.box = { x1: ox + it.minX, y1: oy + it.minY, x2: ox + it.minX + it.w, y2: oy + it.minY + it.h };
      curX += it.w + GAP_X;
      if (it.h > rowH) rowH = it.h;
      if (it.box.x2 > maxRight) maxRight = it.box.x2;
      if (it.box.x1 < 0 || it.box.x2 > PG.w) warn.push(it.ref + ' 横向超出图纸');
      if (it.box.y1 < 0 || it.box.y2 > PG.h) warn.push(it.ref + ' 纵向超出图纸');
    };

    for (var gi2 = 0; gi2 < groups.length; gi2++) {
      var garr = groups[gi2];
      var gw = groupW(garr);
      var availW = PG.w - 2 * MARGIN_X;
      if (gw > availW) {
        // 整组装不下一行（超大组，如 STM32+OLED）：组内退回逐元件装箱
        for (var k2 = 0; k2 < garr.items.length; k2++) {
          var it2 = garr.items[k2];
          if (curX + it2.w > PG.w - MARGIN_X && curX > MARGIN_X) {
            curX = MARGIN_X;
            rowTop += rowH + GAP_Y;
            rowH = 0;
          }
          place(it2);
        }
        continue;
      }
      if (curX > MARGIN_X) {
        if (curX + GROUP_GAP + gw > PG.w - MARGIN_X) {
          // 本行装不下整组：整组换行，不拆散。
          // 试过"换行后对齐上一组起点"（让去耦电容落在主芯片正下方），
          // 实测更差：左半边空着、右侧堆成一条、末位元件贴到右边界，还多一处交叉。
          // 所以换行一律回左边距，整块内容再整体居中——两行都落在图纸中部。
          curX = MARGIN_X;
          rowTop += rowH + GAP_Y;
          rowH = 0;
        } else {
          curX += GROUP_GAP;
        }
      }
      for (var k3 = 0; k3 < garr.items.length; k3++) place(garr.items[k3]);
    }

    // 内容整体居中：横向平移到可用区中间，纵向在上下留白之间居中
    var usedW = maxRight - MARGIN_X;
    var usedH = (rowTop + rowH) - MARGIN_TOP;
    var dx = snapTo(Math.max(0, (PG.w - 2 * MARGIN_X - usedW) / 2), g);
    var dy = snapTo(Math.max(0, (PG.h - MARGIN_TOP - MARGIN_BOTTOM - usedH) / 2), g);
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

    return {
      items: items,
      groups: groups.map(function (gg) {
        return { grp: gg.grp, refs: gg.items.map(function (q) { return q.ref; }) };
      }),
      rowsBottom: rowTop + rowH,
      centered: { dx: dx, dy: dy },
      page: PG,
      warn: warn,
    };
  }

  return { pack: pack, snapTo: snapTo };
})();

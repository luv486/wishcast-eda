var WISHCAST_REPAIR = (function () {
  var sleep = function (ms) { return new Promise(function (r) { setTimeout(r, ms); }); };

  // 规则外引脚审计：把官方网表里"规则没管到的脚"分成有网 / 空网两堆。
  //
  // 为什么需要它：pin_check 的 total 是**规则条数**，不是板上引脚数。所以
  // "46/46 全绿" 只证明"规则写到的 46 个脚接对了"，对规则外的脚一无所知。
  // 2026-12-10 的 OLED 事故就是这么发生的：规则表里没有 OLED，它的 4 个脚一个网
  // 都没接，而复核 50/50 全绿、DRC 0、覆铜 2/2 —— 一块声称"带 OLED 显示"的板
  // 实际什么都没连。当时唯一能发现它的是 PCB 侧的 _unwired_refs，只印一句警告。
  //
  // 刻意**不归类**（不猜"这个空脚是 NC 还是漏接"）：
  //   · Type-C 的 A1~B12 未用脚本来就该空着，漏报无害、误报成错会逼人忽略警报；
  //   · 器件类型在网表里只有 designator 前缀可循，按前缀猜出来的"精确分类"是假精确。
  // 所以只如实分成两堆交给人看：有网（意外连接 / 引擎自己补的）和空网（漏接候选）。
  // 明细落盘后再要分类随时能加工，不必现在猜。
  function classifyUnruled(byDesig, nameOf, ruleKeys, refOf) {
    var res = { total: 0, ruled: 0, unruled: 0, wired: [], empty: [] };
    var keys = ruleKeys || {};
    var names = nameOf || {};
    var refs = refOf || {};
    for (var dg in byDesig) {
      var pins = byDesig[dg] || {};
      for (var pn in pins) {
        res.total++;
        var k = dg + '.' + String(pn);
        if (keys[k]) { res.ruled++; continue; }
        res.unruled++;
        var raw = pins[pn];
        var net = (raw === undefined || raw === null) ? '' : String(raw);
        // bomRef：「允许悬空」的判定要按型号，不能按位号 —— EDA 会把电阻编号成 U3，
        // 位号是重排后的产物。这里给出映射回 BOM 原始位号，Python 侧再查型号。
        var rec = { ref: dg, bomRef: refs[dg] || dg, pin: String(pn),
                    name: names[k] || '', net: net };
        if (net) res.wired.push(rec); else res.empty.push(rec);
      }
    }
    return res;
  }

  function makeKit(ctx) {
    var eda = ctx.eda, base = ctx.base, CFG = ctx.cfg, out = ctx.out;
    var pinNetList = ctx.pinNetList || [];
    var PINS = ctx.PINS || [];
    var ruleNet = ctx.ruleNet || {};
    // desigOf 在生成链路里是 {ref: designator} 映射表，在"修已有工程"链路里是函数；
    // 两种都接受，别假设调用方可调用——这里踩过一次（is not a function 导致复核静默失败）。
    var desigOfFn = (typeof ctx.desigOf === 'function')
      ? ctx.desigOf
      : function (r) { return (ctx.desigOf || {})[r] || r; };
    function desigOf(r) { return desigOfFn(r) || r; }
    var G = (CFG && CFG.grid) || 5;
    var PW = (CFG && CFG.page && CFG.page.w) || 1169;
    var PH = (CFG && CFG.page && CFG.page.h) || 826;
    var kindOf = (ctx.router && ctx.router.flagKindOf) || function () { return null; };
    var rotOf = (ctx.router && ctx.router.rotOf) || function () { return 270; };
    // 符号方向必须按类型取：Power 与 Ground 的方向约定差 180°（实测 probe_flag3）
    var flagRotOf = (ctx.router && ctx.router.flagRotOf) ||
      function (d, kind) { return kind === 'pwr' ? (rotOf(d) + 180) % 360 : rotOf(d); };
    function peelVal(r) { return (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r; }
    function errStr(e) { return String((e && e.message) || e).slice(0, 90); }
    var flags = ctx.flagAdded || (out.flagAdded = out.flagAdded || []);
    var labels = ctx.labelAdded || (out.labelAdded = out.labelAdded || []);

    function ruleNetOf(ref, pin) { return ruleNet[ref + '.' + pin] || null; }

    function pinAt(x, y) {
      for (var i = 0; i < PINS.length; i++) { if (PINS[i].x === x && PINS[i].y === y) return PINS[i]; }
      return null;
    }

    // 引脚复核：唯一能证明"真的接对了"的证据。数量对不等于接对。
    async function check() {
      await ctx.refreshDocs();
      await sleep(800);
      var nlRaw = peelVal(await eda.sch_Netlist.getNetlist('JLCEDA'));
      var nl = typeof nlRaw === 'string' ? JSON.parse(nlRaw) : nlRaw;
      var byDesig = {};
      // 引脚名单独存一份：byDesig 的值是网络名字符串，下面的逐脚比对直接当字符串用，
      // 改成对象会破坏那条路径。审计要名字只是为了让人看懂"哪个脚空了"。
      var nameOf = {};
      var comps = (nl && nl.components) || {};
      for (var ck in comps) {
        var cc = comps[ck] || {};
        var dg = (cc.props && cc.props.Designator) || null;
        if (!dg) continue;
        var m = {};
        var pm = cc.pinInfoMap || {};
        for (var pn in pm) {
          m[String(pn)] = String((pm[pn] || {}).net || '');
          nameOf[dg + '.' + String(pn)] = String((pm[pn] || {}).name || '');
        }
        byDesig[dg] = m;
      }
      var hit = 0, bad = [], items = [], actual = {};
      for (var i = 0; i < pinNetList.length; i++) {
        var ent = pinNetList[i];
        var dgk = desigOf(ent.ref) || ent.ref;
        var kk = ent.ref + '.' + ent.pinNumber;
        if (!byDesig[dgk]) { bad.push(kk + '（网表里没有这个器件）'); continue; }
        var got = byDesig[dgk][String(ent.pinNumber)];
        actual[kk] = got === undefined ? null : got;
        if (got === undefined) { bad.push(kk + '（网表里没有这个引脚）'); continue; }
        if (String(got) === String(ent.net)) { hit++; continue; }
        bad.push(kk + ' 期望 ' + ent.net + '，实得 ' + (got || '空'));
        items.push({ ref: ent.ref, pinNumber: String(ent.pinNumber),
                     expect: String(ent.net), actual: String(got || '') });
      }
      // 全覆盖审计：上面那个循环只看**规则内**的脚，所以 "46/46 全绿" 的真实含义是
      // "规则写到的 46 个脚对了"，不是"板上的脚都接上了"。2026-12-10 的 OLED 事故
      // 就是这么漏的：规则里根本没有 OLED，4 个脚一个网都没接，复核照样 50/50 全绿、
      // DRC 0、覆铜 2/2。数据其实一直在手上（byDesig 就是全部器件的全部脚），
      // 只是从来没被拿去减规则集合。这里补的只是这个减法。
      var ruleKeys = {};
      for (var i2 = 0; i2 < pinNetList.length; i2++) {
        ruleKeys[(desigOf(pinNetList[i2].ref) || pinNetList[i2].ref) + '.' +
                 String(pinNetList[i2].pinNumber)] = 1;
      }
      // 位号 → BOM 原始位号。生成链路里 ctx.desigOf 是 {ref: 新位号} 映射表，可反查；
      // 修复链路里它是恒等函数（ref 本来就是现成位号），那就从 pinNetList 建表。
      var refOfDesig = {};
      if (typeof ctx.desigOf !== 'function' && ctx.desigOf) {
        for (var rk in ctx.desigOf) {
          if (ctx.desigOf[rk]) refOfDesig[String(ctx.desigOf[rk])] = String(rk);
        }
      } else {
        for (var i3 = 0; i3 < pinNetList.length; i3++) {
          var e3 = pinNetList[i3];
          var d3 = desigOf(e3.ref);
          if (d3 && !refOfDesig[String(d3)]) refOfDesig[String(d3)] = String(e3.ref);
        }
      }
      var audit = classifyUnruled(byDesig, nameOf, ruleKeys, refOfDesig);
      return { total: pinNetList.length, matched: hit, mismatched: bad, items: items,
               actual: actual, unruled: audit };
    }

    // 读一遍现存接线对象。不依赖自己的记账——注入的、EDA 自己补的对象也要能认出来。
    async function readWorld() {
      var wires = [], flagsNow = [], labelsNow = [];
      try {
        var wl = await eda.sch_PrimitiveWire.getAll();
        var arr = Array.isArray(wl) ? wl : [];
        for (var i = 0; i < arr.length; i++) {
          var w = arr[i];
          var id = w.getState_PrimitiveId ? w.getState_PrimitiveId() : null;
          var net = w.getState_Net ? w.getState_Net() : null;
          var line = w.getState_Line ? w.getState_Line() : [];
          if (!Array.isArray(line)) line = [];
          var pts = [];
          for (var k = 0; k + 1 < line.length; k += 2) pts.push([line[k], line[k + 1]]);
          wires.push({ id: id, net: net || '', pts: pts });
        }
      } catch (e) {}
      try {
        var els = peelVal(await eda.sch_Document.getElementsInRegion(Object.assign({}, base, {
          region: { minX: 10, minY: 10, maxX: PW - 10, maxY: PH - 10 } })));
        var arr2 = Array.isArray(els) ? els : ((els && (els.elements || els.items)) || []);
        for (var j = 0; j < arr2.length; j++) {
          var e = arr2[j];
          var t = String(e.type || e.kind || '');
          var eid = e.primitiveId || e.id || null;
          if (/NetFlag/i.test(t)) flagsNow.push({ id: eid, net: e.net || '', x: e.x, y: e.y });
          else if (/NetLabel/i.test(t)) labelsNow.push({ id: eid, net: e.net || '', x: e.x, y: e.y });
        }
      } catch (e) {}
      return { wires: wires, flags: flagsNow, labels: labelsNow };
    }

    // 画一段「引脚 -> 空位」的短线并命名：电源网用同名符号，信号网用同名标签。
    async function coverPin(pin, net, note) {
      var kind = kindOf(net);
      var dirs = [[-1, 0], [1, 0], [0, -1], [0, 1]];
      for (var di = 0; di < dirs.length; di++) {
        var d = dirs[di];
        for (var step = 1; step <= 3; step++) {
          var x = pin.x + d[0] * G * step;
          var y = pin.y + d[1] * G * step;
          if (x < 20 || x > PW - 20 || y < 20 || y > PH - 20) continue;
          var busy = false;
          for (var i = 0; i < PINS.length; i++) { if (PINS[i].x === x && PINS[i].y === y) { busy = true; break; } }
          if (busy) continue;
          // 导线一律用空名创建：带网络名的导线会被 EDA 自动挂一个同名 NetLabel，
          // 符号旁边就出现两遍网络名（实测 probe_flag2/3）。命名交给符号或标签。
          try { await eda.sch_PrimitiveWire.create([pin.x, pin.y, x, y], ''); }
          catch (e) { if (note) note.push(net + ' 画线失败：' + errStr(e)); continue; }
          if (kind) {
            try {
              var fl = await eda.sch_PrimitiveComponent.createNetFlag(
                kind === 'gnd' ? 'Ground' : 'Power', net, x, y, flagRotOf(d, kind), false);
              flags.push({ net: net, kind: kind, x: x, y: y, rotation: flagRotOf(d, kind),
                primitiveId: (fl && fl.getState_PrimitiveId) ? fl.getState_PrimitiveId() : null });
            } catch (e) { if (note) note.push(net + ' 符号重建失败'); }
          } else {
            try {
              var lr = peelVal(await eda.sch_SourcePrimitiveAttribute.addNetLabel(
                Object.assign({}, base, { net: net, x: x, y: y })));
              labels.push({ net: net, x: x, y: y, primitiveId: (lr && lr.primitiveId) || null });
            } catch (e) { if (note) note.push(net + ' 标签重建失败'); }
          }
          return { ok: true, x: x, y: y };
        }
      }
      if (note) note.push(net + ':' + pin.ref + '/' + pin.pinNumber + ' 四周无空位，无法重画');
      return { ok: false };
    }

    // 自愈：按**网络**重建，不按单脚修。
    // 实测（v4.1.126）：信号线是「空名导线 + 同名标签」，同名标签把几条线绑成同一个网络；
    // 在 U1.1(SW) 上放一个 VOUT 符号，4 个 SW 脚会全部变成 VOUT。所以局部修补无效。
    async function repair(pc, maxRounds) {
      var rep = { rounds: 0, before: pc.matched, after: pc.matched, deleted: [], drawn: [], notes: [] };
      var rounds = maxRounds || 2;
      var cur = pc;
      for (var round = 1; round <= rounds; round++) {
        rep.rounds = round;
        if (!cur.items.length) break;
        await ctx.refreshDocs();
        await sleep(500);
        var world = await readWorld();
        var netsFix = {};
        for (var i = 0; i < cur.items.length; i++) {
          netsFix[cur.items[i].expect] = 1;
          if (cur.items[i].actual) netsFix[cur.items[i].actual] = 1;
        }
        var fixed = 0;
        for (var net in netsFix) {
          var pins = [];
          for (var pi = 0; pi < PINS.length; pi++) {
            if (ruleNetOf(PINS[pi].ref, PINS[pi].pinNumber) === net) pins.push(PINS[pi]);
          }
          if (!pins.length) continue;
          var pinKeys = {};
          for (var q = 0; q < pins.length; q++) pinKeys[pins[q].x + ',' + pins[q].y] = 1;
          var touches = function (w) {
            for (var t = 0; t < (w.pts || []).length; t++) {
              if (pinKeys[w.pts[t][0] + ',' + w.pts[t][1]]) return true;
            }
            return false;
          };
          for (var fi = 0; fi < world.flags.length; fi++) {
            var f = world.flags[fi];
            if (String(f.net) !== net || !f.id) continue;
            try { await eda.sch_PrimitiveComponent.delete([f.id]); rep.deleted.push('符号 ' + net + '@' + f.x + ',' + f.y); }
            catch (e) { rep.notes.push('删符号失败 ' + net); }
          }
          for (var wi = 0; wi < world.wires.length; wi++) {
            var w = world.wires[wi];
            if (!(String(w.net) === net || touches(w))) continue;
            if (!w.id) continue;
            try { await eda.sch_PrimitiveWire.delete([w.id]); rep.deleted.push('导线 ' + (w.net || '无名')); }
            catch (e) { rep.notes.push('删线失败 ' + net); }
          }
          // 符号自带一个同名标签（实测 NetLabel 数量恰好是"手建标签 + 符号"之和）；
          // 那个标签跟着符号走，只能由删符号带走，单独删会让符号变成无名锚点。
          var flagXY = {};
          for (var fk2 = 0; fk2 < world.flags.length; fk2++) {
            flagXY[world.flags[fk2].x + ',' + world.flags[fk2].y] = 1;
          }
          for (var li = 0; li < world.labels.length; li++) {
            var l = world.labels[li];
            if (flagXY[l.x + ',' + l.y]) continue;
            var onPin = !!pinKeys[l.x + ',' + l.y];
            if (!(String(l.net) === net || onPin) || !l.id) continue;
            var done = false;
            try { await eda.sch_PrimitiveAttribute.delete([l.id]); done = true; } catch (e) {}
            if (!done) { try { await eda.sch_PrimitiveAttribute.delete(l.id); done = true; } catch (e) {} }
            if (done) rep.deleted.push('标签 ' + net + '@' + l.x + ',' + l.y);
            else rep.notes.push('标签删除接口不接受 primitiveId（' + net + '）');
          }
          for (var r = 0; r < pins.length; r++) {
            var got2 = await coverPin(pins[r], net, rep.notes);
            if (got2.ok) { rep.drawn.push(net + '@' + pins[r].ref + '.' + pins[r].pinNumber); fixed++; }
          }
        }
        if (!fixed) { rep.notes.push('第 ' + round + ' 轮没有可修复项，停止'); break; }
        await ctx.refreshDocs();
        await sleep(1200);
        var next = null;
        try { next = await check(); } catch (e) { rep.notes.push('复核失败'); break; }
        rep.after = next.matched;
        cur = next;
        if (!next.items.length) break;
        if (next.matched <= rep.before) { rep.notes.push('引脚复核没有改善，停止（不再盲目删改）'); break; }
        rep.before = next.matched;
      }
      var nFlags = flags.length, nLabels = labels.length;
      return { rep: rep, pc: cur, flags: nFlags, labels: nLabels };
    }

    return { check: check, repair: repair, coverPin: coverPin, readWorld: readWorld };
  }

  return { makeKit: makeKit };
})();

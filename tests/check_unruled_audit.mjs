// 规则外引脚审计点验：pin_check 的 total 是"规则条数"不是"引脚数"，
// 只看得见规则写到的脚。这里验的是那个减法算得对不对 —— 算错了的后果是
// 要么把干净的板子报成漏接（噪音大到没人看警报），要么把真空脚漏掉
// （2026-12-10 OLED 事故：4 个脚一个网没接，复核照样 50/50 全绿、DRC 0）。
//
// 判据刻意不猜类别（不判"空脚是 NC 还是漏接"），所以这里只验三件事：
//   ① 规则内的脚不许进 unruled
//   ② 规则外的脚必须二分（有网→wired / 空网→empty），一个都不许丢
//   ③ 脏数据（undefined / null / 空 key）不许让审计崩掉或编造名字
//
// 注意调用签名是 (byDesig, nameOf, ruleKeys) —— nameOf 与 ruleKeys 都是
// "designator.pin" 为键的对象，传反了不会报错、只会算错（本测试第一版就是这么错的）。
import fs from 'node:fs';

const src = fs.readFileSync('wishcast/js/repair.js', 'utf8');
const i0 = src.indexOf('function classifyUnruled');
const i1 = src.indexOf('function makeKit');
if (i0 < 0 || i1 <= i0) {
  console.error('FAIL: 找不到 classifyUnruled（审计函数被改名/挪位了？）');
  process.exit(1);
}
const { classifyUnruled } = new Function(src.slice(i0, i1) + '; return { classifyUnruled };')();

let fail = 0;
const eq = (name, got, want) => {
  if (JSON.stringify(got) !== JSON.stringify(want)) {
    fail++; console.log(`  FAIL ${name}: got ${JSON.stringify(got)} want ${JSON.stringify(want)}`);
  } else console.log(`  ok   ${name}`);
};

// ---- 形态 A：正常板，网表里每个脚都有网、且都在规则内 ----
// 这是 v13~v17 那种"46/46 全绿"的真实形态：总脚数 6、规则 6、无规则外脚。
const okBoard = {
  U1: { '1': '3V3', '2': 'GND', '3': 'SCL', '4': 'SDA' },
  R1: { '1': 'SDA', '2': '3V3' },
};
const okNames = { 'U1.1': 'GND', 'U1.2': 'VCC', 'U1.3': 'SCL', 'U1.4': 'SDA',
                  'R1.1': '1', 'R1.2': '2' };
const okRules = { 'U1.1': 1, 'U1.2': 1, 'U1.3': 1, 'U1.4': 1, 'R1.1': 1, 'R1.2': 1 };

eq('正常板：规则全覆盖，不报任何规则外脚', classifyUnruled(okBoard, okNames, okRules),
   { total: 6, ruled: 6, unruled: 0, wired: [], empty: [] });

// ---- 形态 B：OLED 事故重放 ----
// 规则表里完全没有 OLED（okRules 去掉 U1 那 4 条），且网表里这 4 个脚 net 是空串
// —— 这是关键：脚空着才会以 empty 出现。若照抄形态 A 的数据（net 有值）就变成
// "规则外却接了网"，那是形态 C，不是事故现场。
const oledBoard = { U1: { '1': '', '2': '', '3': '', '4': '' }, R1: okBoard.R1 };
const oledMissing = classifyUnruled(oledBoard, okNames, { 'R1.1': 1, 'R1.2': 1 });
eq('事故重放：4 个空脚必须全部进 empty',
   oledMissing.empty.map((x) => x.ref + '.' + x.pin), ['U1.1', 'U1.2', 'U1.3', 'U1.4']);
eq('计数：total = ruled + unruled', [oledMissing.total, oledMissing.ruled, oledMissing.unruled],
   [6, 2, 4]);
eq('名字带出来（人要看懂哪个脚空了）', oledMissing.empty[1].name, 'VCC');
eq('有网的规则外脚不混进 empty', oledMissing.wired.length, 0);

// ---- 形态 C：意外连接 ----
// 规则只写了 U2.2；U2.5 有网却没规则（引擎/编辑器自己补的），U2.1 空。
const stray = { U2: { '1': '', '2': 'VBAT', '5': 'VBAT' } };
const s = classifyUnruled(stray, { 'U2.2': 'BOOT0', 'U2.5': 'NRST' }, { 'U2.2': 1 });
eq('规则外有网进 wired', s.wired.map((x) => x.pin), ['5']);
eq('规则外空网进 empty', s.empty.map((x) => x.pin), ['1']);
eq('规则内的 U2.2 不算规则外', s.unruled, 2);

// ---- 形态 D：空表（网表读失败时的真实形态）----
eq('空网表不抛', classifyUnruled({}, {}, {}),
   { total: 0, ruled: 0, unruled: 0, wired: [], empty: [] });
eq('undefined 网表不抛', classifyUnruled(undefined, undefined, undefined),
   { total: 0, ruled: 0, unruled: 0, wired: [], empty: [] });

// ---- 形态 E：pinInfoMap 里没有 net 字段 ----
// 实测网表对未接引脚可能给 undefined/null，也可能给空串。三种都必须算"空"，
// 不能因为 `String(undefined)` 得到 "undefined" 就被当成"有网"。
const noNet = { U3: { '1': undefined, '2': null, '3': '' } };
const n = classifyUnruled(noNet, {}, {});
eq('undefined/null/空串都算空脚', n.empty.map((x) => x.pin), ['1', '2', '3']);
eq('空脚 net 归一成空串', n.empty.map((x) => x.net), ['', '', '']);

// ---- 形态 F：名字读不到不许编 ----
eq('缺名字 → 空串，不拿引脚号冒充', classifyUnruled({ U1: { '7': '' } }, {}, {}).empty[0].name, '');

// ---- 形态 G：键拼法必须与 check() 一致（designator + '.' + pinNumber）----
// U10 的脚不属于规则 U1.1；前缀相似也不许被当成规则内。
eq('前缀近似的位号不许被当成规则内', classifyUnruled({ U10: { '1': 'GND' } }, {}, { 'U1.1': 1 }).unruled, 1);

// ---- 形态 H：位号 → BOM 原始位号 ----
// 「允许悬空」要按型号判，而型号只有 BOM 里有；EDA 会把位号重排（电阻被编成 U3），
// 所以每条空脚必须带上能追回 BOM 的键。映射缺失时退回位号本身 —— 宁可让下游落
// unknown，也不许在这里编一个型号出来。
eq('无映射时 bomRef 退回位号本身',
  classifyUnruled({ U3: { '1': '' } }, {}, {}).empty[0].bomRef, 'U3');
const mapped = classifyUnruled({ U3: { '1': '' }, U5: { '2': '' } }, {},
  {}, { U3: 'U1', U5: 'R_FB1' });
eq('有映射时 bomRef 指向原始位号', mapped.empty.map((x) => x.bomRef), ['U1', 'R_FB1']);
eq('ref 仍是 EDA 位号，不被改写', mapped.empty.map((x) => x.ref), ['U3', 'U5']);

console.log('------------------------------------------------------------');
if (fail) { console.log(`规则外审计点验失败 ${fail} 项`); process.exit(1); }
console.log('规则外审计点验通过');

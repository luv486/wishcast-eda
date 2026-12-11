// pickBest / expectPkg / fpOk 的点验：锁住「无封装约束时不再谎报匹配」。
// 段子从 backends.py 里的模板字符串按锚点截取，不复制粘贴。
//
// 为什么这条要单独测：
//   expectPkg('MODULE') 返回 []（MODULE/THT/SMD 是通用描述，不做封装过滤），
//   而 fpOk 对空约束恒真。旧版 pickBest 的第三档 `if (fpHas(x)) return {...pkgOk:true}`
//   于是在"没有封装约束"时直接拿搜索结果第一条，还标"封装匹配"。
//   实测后果：0.96 寸 OLED 被配成一颗 SIP-2P 的 LED，2 个焊盘全悬空，
//   而 placed 记录里 pkgOk=true、route=keyword，一眼看不出错。
//
//   正确的语义：没给约束 = 没做检查 = 不能说"匹配"。
import fs from 'node:fs';

const py = fs.readFileSync('wishcast/backends.py', 'utf8');

const a0 = py.indexOf('  const devProps = (x) => {');
// 段里不能带顶层 await（libUuid 那段），所以结束锚点取 pickBest 自己的收尾。
// 注意最后一行 `return {...};` 自带 `};`，必须越过它再找函数闭合。
const pkEnd = py.indexOf('return { dev: arr[0], pkgOk: false };', a0);
const lineEnd = py.indexOf('\n', pkEnd);
const a1 = py.indexOf('};', lineEnd) + 2;
if (a0 < 0 || pkEnd < 0 || a1 <= a0) {
  console.error('FAIL: 找不到 devProps..pickBest 段');
  process.exit(1);
}
const seg = py.slice(a0, a1);

// normCode 定义在更后面的公共段，单独取
const n0 = py.indexOf('const normCode =');
const n1 = py.indexOf('\n', n0);
if (n0 < 0 || n1 <= n0) {
  console.error('FAIL: 找不到 normCode');
  process.exit(1);
}
const normSeg = py.slice(n0, n1);

const fn = new Function(`
  // devProps 依赖这两个纯函数（耐压解析）；本测试不关心耐压，按原语义给最小实现，
  // 不改变被测函数的行为。
  const parseVolt = (s) => { const m = String(s == null ? '' : s).match(/([\\d.]+)\\s*V/i); return m ? parseFloat(m[1]) : null; };
  const voltFromName = () => null;
  ${normSeg}
  ${seg}
  return { expectPkg, fpOk, pickBest, devProps };
`);
const M = fn();

let pass = 0, fail = 0;
const eq = (name, got, want) => {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g === w) { pass++; console.log('[PASS] ' + name); }
  else { fail++; console.log('[FAIL] ' + name + '\n       期望 ' + w + '\n       实得 ' + g); }
};
const ok = (name, cond, detail) => {
  if (cond) { pass++; console.log('[PASS] ' + name); }
  else { fail++; console.log('[FAIL] ' + name + ' ' + (detail || '')); }
};

// ---- 1) 通用封装描述 = 无约束 ----
eq('expectPkg(MODULE) 返回空', M.expectPkg('MODULE'), []);
eq('expectPkg(THT) 返回空', M.expectPkg('THT'), []);
eq('expectPkg(SMD) 返回空', M.expectPkg('SMD'), []);
ok('expectPkg(0805) 有约束', M.expectPkg('0805').length > 0);

// ---- 2) 核心：无约束时不许报 pkgOk:true ----
const led = { name: 'LED', footprintName: 'SIP-2P',
              otherProperty: { 'Supplier Part': 'C9900015665', Value: null } };
const oled = { name: 'MC096GW', footprintName: 'OLED-TH',
               otherProperty: { 'Supplier Part': 'C9900209498', Value: null } };
const arr = [led, oled];

const p1 = M.pickBest(arr, '0.96 寸 OLED I2C', 'MODULE');
ok('无约束时命中第一条但 pkgOk 不得为 true', p1.pkgOk !== true,
   'pkgOk=' + JSON.stringify(p1.pkgOk) + '（旧版这里是 true，即"假阳性"）');
eq('无约束时 pkgOk 如实为 false', p1.pkgOk, false);

// ---- 3) 名字精确匹配仍要优先（有约束时）----
const p2 = M.pickBest(arr, 'MC096GW', 'OLED-TH');
eq('有约束时按名字精确命中', p2.dev.name, 'MC096GW');
eq('有约束且名字+封装都对时 pkgOk=true', p2.pkgOk, true);

// ---- 4) 有约束但名字不匹配时，仍允许封装兜底（原行为保留）----
const p3 = M.pickBest(arr, 'NOT-EXIST', 'OLED-TH');
eq('名字不匹配时按封装兜底', p3.dev.name, 'MC096GW');
eq('封装兜底时 pkgOk=true', p3.pkgOk, true);

// ---- 5) 有约束但没有任何一条封装匹配，不得拿第一条并说匹配 ----
const p4 = M.pickBest([led], 'X', 'OLED-TH');
eq('封装全不匹配时回落到第一条', p4.dev.name, 'LED');
eq('封装全不匹配时 pkgOk=false', p4.pkgOk, false);

// ---- 6) fpOk 本身对空约束恒真（这是事实，不是 bug；靠 pickBest 收紧语义）----
eq('fpOk(props, []) 恒真', M.fpOk(M.devProps(led), []), true);

console.log('\n' + '-'.repeat(40) + '\n' + pass + ' passed, ' + fail + ' failed');
process.exit(fail === 0 ? 0 : 1);

// 注入重试点验：把 backends.py 里那段注入 JS 抽出来**真跑**，不是只看语法。
//
// 为什么抽出来跑：这段代码在 Python 文件的三引号里，平时只能用真机验（一块板 2~3 分钟），
// 而它最容易错的地方恰恰是"重复计数"——重试把 applied 加了两遍，报告会写着"注入 61 个网络"
// 而板上只有 57 个。这类错误真机跑完看不出来（数字看着正常），只能靠构造数据离线验。
//
// 跑法：node tests/check_inject_retry.mjs
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SRC = path.join(ROOT, 'wishcast', 'backends.py');
const src = fs.readFileSync(SRC, 'utf8');

const A = '      let applied = 0;';
const B = '      out.netRulesMissed = pending;';
const i = src.indexOf(A);
const j = i >= 0 ? src.indexOf(B, i) : -1;
if (i < 0 || j < 0) {
  console.error('FAIL 抽不到注入段：锚点变了（"let applied = 0;" / "out.netRulesMissed = pending;"）');
  process.exit(1);
}
const seg = src.slice(i, j + B.length);

// ---- 网表工厂：模拟 v39 那一刻"件建好了但网表还没带上" ----
const MK = `
const mk = (withPu) => {
  const nl = { components: {
    c1: { props: { Designator: 'U3' }, pinInfoMap: {
      1: { name: 'VDD_1', net: '' },
      2: { name: 'VSS_1', net: '' },
      3: { name: 'VDDA', net: '' },
    } },
  } };
  if (withPu) {
    nl.components.c7 = { props: { Designator: 'R7' },
      pinInfoMap: { 1: { name: '1', net: '' }, 2: { name: '2', net: '' } } };
    nl.components.c8 = { props: { Designator: 'R8' },
      pinInfoMap: { 1: { name: '1', net: '' }, 2: { name: '2', net: '' } } };
  }
  return nl;
};
`;

const HEAD = `
const out = {};
const pinNetList = [];
const peelVal = (x) => x;
const refreshDocs = async () => {};
const desigOf = { U3: 'U3', R_PU1: 'R7', R_PU2: 'R8' };
`;

const TAIL = `
console.log(JSON.stringify({
  applied: out.netRulesApplied === undefined ? null : out.netRulesApplied,
  pins: pinNetList.map((p) => p.ref + '.' + p.pinNumber + '=' + p.net),
  missed: (out.netRulesMissed || []).map((m) => typeof m === 'string'
    ? m : (m.ref || '?') + '.' + (m.pin || '') + ':' + m.reason),
  reasons: (out.netRulesMissed || []).map((m) => (m && m.reason) || null),
  retry: out.netRulesRetry || [],
  multi: out.multiPinRules || [],
}));
`;

const RULES_PU = `const rules = [
  { ref: 'U3', pinName: 'VDD_1', net: 'VCC3' },
  { ref: 'R_PU1', pinName: '1', net: 'SDA' },
  { ref: 'R_PU1', pinName: '2', net: 'VCC3' },
  { ref: 'R_PU2', pinName: '1', net: 'SCL' },
  { ref: 'R_PU2', pinName: '2', net: 'VCC3' },
];`;

function run({ rulesSrc, first, retry }) {
  const code = HEAD + MK + rulesSrc + `
const nlObj = ${first};
const eda = { sch_Netlist: { getNetlist: async () => ${retry} } };
` + seg + TAIL;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'wc-inject-'));
  const f = path.join(dir, 'h.mjs');
  fs.writeFileSync(f, code, 'utf8');
  let out;
  try {
    out = execFileSync('node', [f], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] });
  } catch (e) {
    console.error('FAIL 抽出的注入段执行失败：');
    console.error(String((e && e.stderr) || e).slice(0, 900));
    process.exit(1);
  } finally {
    try { fs.rmSync(dir, { recursive: true, force: true }); } catch (_) {}
  }
  return JSON.parse(out.trim().split('\n').pop());
}

let pass = 0;
function eq(label, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g === w) { pass++; return; }
  console.error(`FAIL ${label}\n  实得 ${g}\n  期望 ${w}`);
  process.exitCode = 1;
}

// ---- 场景 A：首轮缺件、重试后补上（v39 的真实形态）----
// 期望：applied 从 1 变 5（U3 一条首轮成功 + 4 条重试成功），**不是 9**。
const a = run({ rulesSrc: RULES_PU, first: 'mk(false)', retry: 'mk(true)' });
eq('A 重试补上·applied 不重复计', a.applied, 5);
eq('A 重试补上·落地点数', a.pins.length, 5);
eq('A 重试补上·最终无未命中', a.missed, []);
eq('A 重试补上·重试记录', a.retry, [{ attempt: 1, before: 4, after: 0, fixed: 4 }]);

// ---- 场景 B：重试也补不上（件确实没进网表）----
// 期望：4 条仍报 device_missing，且重试两轮都 fixed=0 —— 但必须留下证据，
// 这是 Python 侧把"注入失败"判成 forbid 的输入。
const b = run({ rulesSrc: RULES_PU, first: 'mk(false)', retry: 'mk(false)' });
eq('B 补不上·applied 只有首轮那条', b.applied, 1);
eq('B 补不上·未命中 4 条', b.missed.length, 4);
eq('B 补不上·原因全部是 device_missing', [...new Set(b.reasons)], ['device_missing']);
eq('B 补不上·重试两轮都白跑', b.retry.map((r) => r.fixed), [0, 0]);
eq('B 补不上·仍有 ref 供审计反查', b.missed.includes('R_PU1.1:device_missing'), true);

// ---- 场景 C：同一引脚被两条规则命中（pin_taken）----
// 期望：applied=1（只有第一条真写入），且**不因为 pin_taken 去重试** ——
// 重试两轮 save + waitForAllDocsConsistent 每次几秒，白烧。
const c = run({
  rulesSrc: `const rules = [
    { ref: 'U3', pinName: 'VDD_1', net: 'VCC3' },
    { ref: 'U3', pinName: 'VDD_1', net: 'VCC3_ALT' },
  ];`,
  first: 'mk(false)', retry: 'mk(true)',
});
eq('C 重复规则·applied 只算一次', c.applied, 1);
eq('C 重复规则·第二条规定为 pin_taken', c.reasons, ['pin_taken']);
eq('C 重复规则·不触发重试', c.retry, []);

// ---- 场景 D：引脚名在符号里不存在 ----
// 期望：报 pin_missing（可重试，因为刷新后符号可能才建好），最终仍失败。
const d = run({
  rulesSrc: `const rules = [{ ref: 'U3', pinName: 'VDD_9', net: 'VCC3' }];`,
  first: 'mk(false)', retry: 'mk(true)',
});
eq('D 引脚名不存在·未写入', d.applied, 0);
eq('D 引脚名不存在·原因', d.reasons, ['pin_missing']);
eq('D 引脚名不存在·确实重试过', d.retry.length, 2);

// ---- 场景 E：位号没映射（EDA 重排后 BOM ref 找不到对应）----
const e = run({
  rulesSrc: `const rules = [{ ref: 'R_PU9', pinName: '1', net: 'SDA' }];`,
  first: 'mk(false)', retry: 'mk(true)',
});
eq('E 位号未映射·原因', e.reasons, ['no_designator']);

// ---- 场景 F：首轮全中就不该有任何重试（别为健康板白烧两轮）----
const f = run({
  rulesSrc: `const rules = [{ ref: 'U3', pinName: 'VDD_1', net: 'VCC3' }];`,
  first: 'mk(true)', retry: 'mk(true)',
});
eq('F 全中·applied', f.applied, 1);
eq('F 全中·零重试', f.retry, []);

console.log(`注入重试点验：${pass} 项通过${process.exitCode ? '，有失败' : '，全绿'}`);

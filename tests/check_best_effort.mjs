// 失败也出产物（P1-5）：从 pcb_stage.js 按锚点截取 pickBestFailedRec 点验，
// 并静态确认「最接近成功的一版」导出路径存在（不复制逻辑）。
import fs from 'node:fs';

const src = fs.readFileSync('wishcast/js/pcb_stage.js', 'utf8');
const i0 = src.indexOf('const pickBestFailedRec');
const i1 = src.indexOf('const tStart = Date.now();', i0);
if (i0 < 0 || i1 < 0 || i1 <= i0) {
  console.error('FAIL: 找不到 pickBestFailedRec / tStart 锚点');
  process.exit(1);
}
const seg = src.slice(i0, i1);
const { pickBestFailedRec } = new Function(seg + '; return { pickBestFailedRec };')();

const rec = (name, drcErrors) => ({ pf: { name }, meta: { drcErrors, routed: '4/4' } });
let fail = 0;
const eq = (what, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) { fail++; console.log(`  FAIL ${what}: got=${JSON.stringify(got)} want=${JSON.stringify(want)}`); }
  else console.log(`  ok   ${what} = ${JSON.stringify(got)}`);
};

const A = rec('std-grid', 5);
const B = rec('relaxed', 1);
const C = rec('completion', 3);
const E = rec('engine-default', null);   // 没验过（null）不能参与择优
const F = rec('strict', 1);              // 与 B 并列，取先出现的

eq('取错误最少的一档', pickBestFailedRec([A, B, C])?.pf.name, 'relaxed');
eq('并列取先出现的', pickBestFailedRec([A, B, F])?.pf.name, 'relaxed');
eq('null 不参与择优', pickBestFailedRec([E, C])?.pf.name, 'completion');
eq('全无有效档返回 null', pickBestFailedRec([E, null]) === null, true);
eq('空数组返回 null', pickBestFailedRec([]) === null, true);

// 静态锚点：失败导出写到 best_effort 子目录，且只导出一次/仅在更少错时覆盖
eq('有 best_effort 导出调用', src.includes("exportMfgTo(MFG_DIR + '/best_effort', false)"), true);
eq('只在更少错时覆盖', src.includes('bestRec.meta.drcErrors < bestEffortErr'), true);
eq('失败分支记录 bestEffort', src.includes('out.bestEffort = { available: false'), true);
eq('自测开关默认占位存在', src.includes('const DEV_FORCE_DRC_FAIL = %DEV_FORCE_DRC_FAIL%;'), true);

console.log(fail ? `FAILED ${fail}` : 'ALL PASS');
process.exit(fail ? 1 : 0);

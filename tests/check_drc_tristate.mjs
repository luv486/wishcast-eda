// DRC 三态的点验：clean / dirty / blocked。
//
// 为什么这三态必须分开：
//   · 把 blocked 当 0 条错 → 「没检查」伪装成「检查通过」，这是假绿的主要来源；
//   · 把 blocked 记成 0 分 → 会以「全场最少错」的身份被择优选中，拿没验过的板交差；
//   · 把 blocked 报成 FAILED → 人去查一堆不存在的冲突，真因（环境）反而没人管。
// 真实事故：out/ds1_v7 的 pcb_drc=null、blockers 24 条、落盘 drcErrors=0，
// 看上去像「零错还不过」，实际是检查器没给出结果。
import fs from 'node:fs';

const src = fs.readFileSync('wishcast/js/pcb_stage.js', 'utf8');
const i0 = src.indexOf('const drcBlocked = ');
const i1 = src.indexOf('const drcOnce = ');
if (i0 < 0 || i1 <= i0) {
  console.error('FAIL: 找不到三态判据段（drcBlocked … drcOnce）');
  process.exit(1);
}
const { drcBlocked, isBlocked, isClean, drcState, drcErrCount, drcBlockedReason, errRank } =
  new Function(src.slice(i0, i1)
    + '; return { drcBlocked, isBlocked, isClean, drcState, drcErrCount, drcBlockedReason, errRank };')();

let fail = 0;
const eq = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) { fail++; console.log(`  FAIL ${name}: got ${JSON.stringify(got)} want ${JSON.stringify(want)}`); }
  else console.log(`  ok   ${name}`);
};

// ① clean：数组、各组 count 为 0
const clean = [{ name: 'Clearance Error', count: 0, errors: [] },
               { name: 'Hole to Hole', count: 0, errors: [] }];
eq('0 错 → clean', drcState(clean), 'clean');
eq('0 错 → isClean', isClean(clean), true);
eq('0 错 → 错数 0', drcErrCount(clean), 0);

// ② dirty：验过了、确实有错。这才是该去改板的情形。
const dirty = [{ name: 'Track to Via', count: 9, errors: [] },
               { name: 'Track to Track', count: 4, errors: [] }];
eq('有错 → dirty', drcState(dirty), 'dirty');
eq('有错 → isClean false', isClean(dirty), false);
eq('有错 → 错数累加 13', drcErrCount(dirty), 13);

// ③ blocked：检查器没跑起来
const blocked = drcBlocked('检查抛错：timeout');
eq('blocked 被识别', isBlocked(blocked), true);
eq('blocked → state', drcState(blocked), 'blocked');
eq('blocked 不算 clean', isClean(blocked), false);
// 关键：必须是 null 而不是 0。0 会被当成「全场最优」，把没验过的档位推到榜首。
eq('blocked → 错数是 null（不是 0）', drcErrCount(blocked), null);
eq('blocked → 能取回原因', drcBlockedReason(blocked), '检查抛错：timeout');

// ④ null / 非数组：读不到东西 = 没验过，归 blocked，不能算 dirty
eq('null → blocked', drcState(null), 'blocked');
eq('null → 错数 null', drcErrCount(null), null);
eq('undefined → 不是 clean', isClean(undefined), false);

// ⑤ 排序兜底：没验过的档位必须垫底，绝不能以 0 分胜出
eq('errRank：0 错仍是 0', errRank({ drcErrors: 0 }), 0);
eq('errRank：有错按实际', errRank({ drcErrors: 5 }), 5);
eq('errRank：blocked 落 999', errRank({ drcErrors: null }), 999);
eq('errRank：缺字段落 999', errRank({}), 999);
eq('errRank：只有 blocked 档时 best 是 999（不是 0）',
  Math.min(...[{ drcErrors: null }, { drcErrors: null }].map(errRank)), 999);

// ⑥ 原因串要截断，否则一条超长异常会把落盘文件撑大、也会冲掉 CLI 的一行摘要
eq('原因串截断到 240', drcBlockedReason(drcBlocked('x'.repeat(500))).length, 240);
eq('空原因有兜底', drcBlockedReason(drcBlocked('')), 'unknown');

// ⑦ ndJSON 可序列化：这些对象要原样进 eda_project.json
eq('blocked 可 JSON 往返', JSON.parse(JSON.stringify(blocked)), { __blocked: '检查抛错：timeout' });

console.log(fail ? `\n${fail} 项失败` : '\nDRC 三态点验通过');
process.exit(fail ? 1 : 0);

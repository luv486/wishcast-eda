// JS 模板语法体检器
//
// 为什么需要它：wishcast 的 JS 模板不是普通脚本，而是跑在 EDA 编辑器里的
// "模块体"——允许顶层 await，也允许顶层 `return out`（执行器把返回值取走）。
// `node --check` 两种都不认，直接跑会误报。
//
// 这里把模板包进一层 async 函数，让顶层 await / return 都合法，
// 从而真正校验出"括号没闭合、逗号写错"这类硬语法错误。
//
// 用法：node tests/check_js_syntax.mjs <file.js> ...

import { readFileSync } from "node:fs";

function check(file) {
  const src = readFileSync(file, "utf8");
  // EDA 执行器语义：整个文件被当作 async 函数体执行，顶层 return 即返回该值。
  const wrapped = `export default async function __edaMain(eda, CFG) {\n${src}\n}`;
  try {
    // 用动态构造的 Function 校验语法（不执行）
    new Function("eda", "CFG", `return (async () => {\n${src}\n})`);
    return { ok: true };
  } catch (e) {
    return { ok: false, msg: e.message };
  }
}

const files = process.argv.slice(2);
if (!files.length) {
  console.error("用法：node tests/check_js_syntax.mjs <file.js> ...");
  process.exit(2);
}

let failed = 0;
for (const f of files) {
  const r = check(f);
  if (r.ok) {
    console.log(`[PASS] ${f}`);
  } else {
    failed++;
    console.log(`[FAIL] ${f}`);
    console.log(`       ${r.msg}`);
  }
}
console.log("-".repeat(60));
console.log(`结果：${files.length - failed}/${files.length} 通过`);
process.exit(failed ? 1 : 0);

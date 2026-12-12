# -*- coding: utf-8 -*-
"""健康度探针第三版：只用生产同款的登录判据（sys_Environment.getUserInfo）。
上一版用了 eda.dmt_User —— 那个命名空间根本不存在，userErr 是误报，害我把
"命名空间写错"当成"没登录"。判据必须与生产逐字一致，否则查出来的是自己的错。
"""
import json, sys, time
sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend

CODE = r"""
const out = { polls: [] };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const err = (e) => String((e && e.message) || e).slice(0, 140);
const t0 = Date.now();
for (let i = 0; i < 15; i++) {          // 12s 内轮询，看 username 什么时候出现
  let u = null, e1 = null;
  try { u = eda.sys_Environment.getUserInfo() || {}; } catch (e) { e1 = err(e); }
  out.polls.push({ i, user: u && (u.username || null), keys: u ? Object.keys(u).slice(0, 6) : null, err: e1 });
  if (u && u.username) break;
  await sleep(800);
}
try {
  const p = peelVal(await eda.dmt_Project.getAllProjectsUuid());
  out.projects = Array.isArray(p) ? p.length : p;
} catch (e) { out.projErr = err(e); }
out.ms = Date.now() - t0;
return out;
"""
CODE = 'const peelVal = (r) => (r && typeof r === \'object\' && \'value\' in r && \'ok\' in r) ? r.value : r;\n' + CODE

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    res = b.invoke(sid, CODE, timeout=60)
    print(json.dumps(res, ensure_ascii=False)[:900])
finally:
    b.close_session(sid)

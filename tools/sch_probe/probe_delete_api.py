"""只读探测 dmt_Project 上的删除/移动类接口（只查名字与签名，不调用任何删除）。

用法:
    python tools/sch_probe/probe_delete_api.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from wishcast.backends import LcedaBackend  # noqa: E402

JS = r"""
const out = { stage: 'probe', names: [], props: [], err: null };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const errStr = (e) => String((e && e.message) || e).slice(0, 200);

// 预热
for (let i = 0; i < 30; i++) {
  try { await eda.dmt_Project.getAllProjectsUuid(); break; }
  catch (e) { await sleep(800); }
}

const P = eda.dmt_Project;
out.type = typeof P;

// 用 Proxy 拦一遍属性读取，把所有被访问过的键记下来（不触发调用）
const seen = new Set();
const proxy = new Proxy({}, {
  get(_t, k) { if (typeof k === 'string') seen.add(k); return undefined; },
  has(_t, k) { if (typeof k === 'string') seen.add(k); return false; },
});

// 逐个猜名字，只读 typeof，不调用
const cands = [
  'deleteProject', 'removeProject', 'delete', 'remove', 'moveProject', 'moveToTrash',
  'deleteProjectByUuid', 'removeProjectByUuid', 'trashProject',
  'getAllProjectsUuid', 'getProjectInfo', 'getCurrentProjectInfo',
  'createProject', 'openProject', 'waitForReady', 'copyProject', 'renameProject',
  'getProjectList', 'getProjects', 'listProjects',
];
for (const c of cands) {
  let t = null;
  try { t = typeof P[c]; } catch (e) { t = 'ERR:' + errStr(e); }
  if (t === 'function') out.names.push(c);
}

// 也试 dmt_Project 的原型链 / ownKeys
try { out.props = Object.getOwnPropertyNames(P).slice(0, 80); } catch (e) { out.propsErr = errStr(e); }
try { out.protoProps = Object.getOwnPropertyNames(Object.getPrototypeOf(P) || {}).slice(0, 80); } catch (e) { out.protoErr = errStr(e); }

// 探测 eda 顶层有哪些命名空间（找云端文件/网盘类接口）
try {
  out.edaKeys = Object.keys(eda).filter((k) => /^dmt_|^sys_|^lib_/.test(k)).slice(0, 120);
} catch (e) { out.edaKeysErr = errStr(e); }

return out;
"""


def main() -> int:
    be = LcedaBackend()
    ok, why = be.available()
    print("backend:", why, flush=True)
    if not ok:
        return 1
    sid = be.open_session(headless=True)
    print("session:", sid, flush=True)
    try:
        res = be.invoke(sid, JS, timeout=180)
    finally:
        be.close_session(sid)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""只读探查 dmt_Project.deleteProject / moveProject 的签名与回收站语义（不执行删除）。

用法:
    python tools/sch_probe/probe_delete_semantics.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from wishcast.backends import LcedaBackend  # noqa: E402

JS = r"""
const out = { stage: 'semantics', err: null };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const errStr = (e) => String((e && e.message) || e).slice(0, 300);

for (let i = 0; i < 30; i++) {
  try { await eda.dmt_Project.getAllProjectsUuid(); break; }
  catch (e) { await sleep(800); }
}

const P = eda.dmt_Project;
out.fnLen = {};
for (const k of ['deleteProject', 'moveProject', 'moveProjectToFolder', 'getProjectInfo',
                 'getAllProjectsUuid', 'copyProject']) {
  try { out.fnLen[k] = P[k].length; } catch (e) { out.fnLen[k] = 'ERR ' + errStr(e); }
}
try { out.deleteSrc = String(P.deleteProject).slice(0, 400); } catch (e) { out.deleteSrcErr = errStr(e); }
try { out.moveSrc = String(P.moveProject).slice(0, 400); } catch (e) { out.moveSrcErr = errStr(e); }

// dmt_Folder：看有没有"回收站/废纸篓"这类特殊文件夹
try {
  const F = eda.dmt_Folder;
  out.folderApi = Object.getOwnPropertyNames(Object.getPrototypeOf(F) || {});
} catch (e) { out.folderErr = errStr(e); }

// dmt_Workspace / dmt_Team：看工作区与团队结构（别误删团队工程）
try {
  out.wsApi = Object.getOwnPropertyNames(Object.getPrototypeOf(eda.dmt_Workspace) || {});
} catch (e) { out.wsErr = errStr(e); }
try {
  out.teamApi = Object.getOwnPropertyNames(Object.getPrototypeOf(eda.dmt_Team) || {});
} catch (e) { out.teamErr = errStr(e); }

// 试读一个已知工程的信息（只读），看返回结构里有没有 folder / trash / deleted 字段
try {
  out.sampleInfo = await P.getProjectInfo('2941c43361e1474b98e8c4dbb51433ef');
} catch (e) { out.sampleErr = errStr(e); }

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

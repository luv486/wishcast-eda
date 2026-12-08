"""只读列出嘉立创 EDA 云端工程清单（不删除任何东西）。

用法:
    python tools/sch_probe/list_cloud_projects.py [--out D:/ai_work/tmp/cloud_projects.json]

走 lceda-pro CLI 桥接（客户端已登录），不碰浏览器。
输出每个工程的 uuid / 名称 / 时间等字段，供人工判断"哪些没用"。
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from wishcast.backends import LcedaBackend  # noqa: E402

JS = r"""
const out = { stage: 'list', projects: [], err: null };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const errStr = (e) => String((e && e.message) || e).slice(0, 300);

// 预热：刚打开的无界面会话里用户上下文可能未就绪
out.stage = 'warmup';
let warmed = false;
for (let i = 0; i < 30; i++) {
  try {
    await eda.dmt_Project.getAllProjectsUuid();
    warmed = true; out.warmupAttempts = i + 1; break;
  } catch (e) { out.warmupLastErr = errStr(e); await sleep(800); }
}
out.warmed = warmed;

out.stage = 'list';
try {
  const uuids = await eda.dmt_Project.getAllProjectsUuid();
  out.rawType = Array.isArray(uuids) ? 'array' : typeof uuids;
  out.uuids = Array.isArray(uuids) ? uuids.map(String) : [];
} catch (e) { out.err = errStr(e); return out; }

// 逐个取详情（只读）。接口名不确定就都试一遍，记下哪个能用。
const tryFns = ['getProjectInfo', 'getProjectDetail', 'getProjectByUuid', 'getProject'];
out.detailApi = null;
for (const fn of tryFns) {
  if (typeof eda.dmt_Project[fn] !== 'function') continue;
  try {
    const r = await eda.dmt_Project[fn](out.uuids[0]);
    out.detailApi = fn; out.detailSample = r; break;
  } catch (e) { out['detailErr_' + fn] = errStr(e); }
}

if (out.detailApi) {
  for (const u of out.uuids) {
    try {
      const info = await eda.dmt_Project[out.detailApi](u);
      out.projects.push({ uuid: u, info: info });
    } catch (e) {
      out.projects.push({ uuid: u, err: errStr(e) });
    }
  }
} else {
  out.projects = out.uuids.map((u) => ({ uuid: u }));
}

// 顺便把 dmt_Project 上所有可用方法名记下来，方便下次挑接口
out.apiNames = Object.keys(eda.dmt_Project || {}).filter((k) => typeof eda.dmt_Project[k] === 'function');
return out;
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="D:/ai_work/tmp/cloud_projects.json")
    ap.add_argument("--headed", action="store_true", help="有界面打开，便于你看清我在干什么")
    args = ap.parse_args()

    be = LcedaBackend()
    ok, why = be.available()
    print("backend:", why, flush=True)
    if not ok:
        return 1
    sid = be.open_session(headless=not args.headed)
    print("session:", sid, flush=True)
    try:
        res = be.invoke(sid, JS, timeout=300)
    finally:
        be.close_session(sid)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("warmed:", res.get("warmed"), "attempts:", res.get("warmupAttempts"))
    print("err:", res.get("err"))
    print("detailApi:", res.get("detailApi"))
    print("uuid count:", len(res.get("uuids") or []))
    print("apiNames:", res.get("apiNames"))
    print("written:", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

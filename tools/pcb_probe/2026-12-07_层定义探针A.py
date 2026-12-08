# -*- coding: utf-8 -*-
"""轻量探针 A：只建工程 + 开 PCB + dump 全层定义，不做落图/导出。

把"层 ID 语义"和"能不能导出双面 Gerber"拆开跑：前者快，后者慢。
先拿到层表，再决定 2/6 是不是 Bottom 铜/阻焊。

用法:
    python tools/pcb_probe/2026-12-07_层定义探针A.py
"""
import json
import sys
import time

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")

from wishcast.backends import LcedaBackend  # noqa: E402

CODE = r"""
const out = {ok:false, layers:[], err:null};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peel = (r) => (r && typeof r === 'object' && 'value' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
try {
  for (let i=0;i<15;i++){
    try { await eda.dmt_Project.getAllProjectsUuid(); break; } catch(e){ await sleep(800); }
  }
  let uuid=null;
  for (let i=0;i<8;i++){
    await sleep(800);
    try { uuid = await eda.dmt_Project.createProject(%NAME%); if (uuid) break; } catch(e){}
  }
  if (!uuid) { out.err='createProject failed'; return out; }
  out.projectUuid = String(uuid);
  await eda.dmt_Project.openProject(uuid);
  await sleep(1200);

  let boards=[];
  for (let i=0;i<8;i++){
    try { boards = peel(await eda.dmt_Board.getAllBoardsInfo()) || []; if (boards.length) break; } catch(e){}
    await sleep(500);
  }
  const pcbUuid = boards[0] && boards[0].pcb && boards[0].pcb.uuid;
  if (!pcbUuid) { out.err='no pcb'; return out; }
  const tab = await eda.dmt_EditorControl.openDocument(pcbUuid);
  if (tab) await eda.dmt_EditorControl.waitForDocumentReady(tab);
  await sleep(1000);

  const all = peel(await eda.pcb_Layer.getAllLayers()) || [];
  out.layers = all;
  out.ok = true;
} catch(e) { out.err = String(e && e.stack || e); }
return out;
"""


def main() -> int:
    name = "probe_la_" + time.strftime("%m%d-%H%M%S")
    code = CODE.replace("%NAME%", json.dumps(name))
    b = LcedaBackend()
    ok, msg = b.available()
    print(f"backend available={ok} {msg}")
    if not ok:
        return 2
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, code, timeout=200)
    finally:
        b.close_session(sid)

    print("ok =", res.get("ok"), "| err =", res.get("err"))
    layers = res.get("layers") or []
    print(f"\n=== {len(layers)} 层 ===")
    if layers:
        print("原始字段：", json.dumps(layers[0], ensure_ascii=False))
        for l in layers:
            print(f"  id={l.get('id')!s:>4}  type={l.get('type')!s:<12} "
                  f"name={l.get('name')}  alias={l.get('alias')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

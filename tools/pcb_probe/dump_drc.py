# -*- coding: utf-8 -*-
"""读回指定工程 PCB 的 DRC 明细（定位间距/线宽类问题用）。

用法: python tools/pcb_probe/dump_drc.py <project_uuid> <pcb_uuid>
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = sys.argv[1] if len(sys.argv) > 1 else ""
PCB_UUID = sys.argv[2] if len(sys.argv) > 2 else ""

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 300);
try {
  let opened = false;
  for (let a = 0; a < 5 && !opened; a++) {
    try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
    for (let i = 0; i < 10; i++) {
      try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
      await sleep(800);
    }
    if (!opened) await sleep(1500);
  }
  if (!opened) { out.error = '工程打不开'; return out; }
  const tabId = await eda.dmt_EditorControl.openDocument(%PCB%);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
  const info = peelVal(await eda.dmt_SelectControl.getCurrentDocumentInfo()) || {};
  out.documentType = info.documentType;
  if (info.documentType !== 3) { out.error = '当前文档不是 PCB（1=原理图 3=PCB）：' + info.documentType; return out; }

  const r = peelVal(await eda.pcb_Drc.check(false, false, true));
  out.drc = Array.isArray(r) ? r.map(g => ({
    name: g.name,
    count: (g.list || []).length,
    items: (g.list || []).slice(0, 6).map(it => {
      const o = {};
      for (const k of Object.keys(it || {})) {
        const v = it[k];
        if (v === null || typeof v === 'number' || typeof v === 'string' || typeof v === 'boolean') o[k] = v;
        else if (Array.isArray(v)) o[k] = '[' + v.length + ']';
        else o[k] = '{...}';
      }
      return o;
    }) })) : r;
} catch (e) { out.error = errStr(e); }
return out;
""".replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%PCB%", json.dumps(PCB_UUID))


def main() -> int:
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=300)
    finally:
        b.close_session(sid)
    print(json.dumps(res, ensure_ascii=False, indent=1)[:4000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

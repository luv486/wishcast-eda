# -*- coding: utf-8 -*-
"""DRC 报文真实结构：别再用"猜形状"的解析器。

为什么非做不可：
  `tools/pcb_probe/2026-12-11_2330_DS1板DRC实况.py` 与 `..._0005_DRC_strict参数对照.py`
  都用 flattenDrc 找 `type1 && type2` 的叶子，结果 total=0、sample=[]，
  可同一次调用的 `groups` 明明写着 Clearance Error 3 / Connection Error 8。
  ⇒ 叶子藏在别的字段里。上一次据此得出"重开工程 DRC 漏报、板子是干净的"，
  **那个结论是错的**，错在解析器静默返回空数组。

本探针把 DRC 返回值按 JSON 原样截断打印（前 6000 字符），并列出每个 group 的键名，
看清 count 从哪来、明细挂在哪。之后按真实结构改 flattenDrc，不再猜。

用法：python tools/pcb_probe/2026-12-12_0015_DRC报文真实结构.py
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "6cf38fc6c2164578b45bc7e0e9479ce2"

JS = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;

let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
  for (let i = 0; i < 15; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
}
if (!opened) { out.error = '工程未打开'; return out; }
const pcbs = peelVal(await eda.dmt_Pcb.getAllPcbsInfo()) || [];
const tabId = await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
await sleep(1500);

const r = peelVal(await eda.pcb_Drc.check(true, false, true));
out.isArray = Array.isArray(r);
out.topLevelKeys = (r && !Array.isArray(r)) ? Object.keys(r) : null;
out.groupCount = Array.isArray(r) ? r.length : null;
// 每个 group 的键名 + 各字段的类型/长度，用来定位明细挂在哪
out.groups = Array.isArray(r) ? r.map(g => {
  const d = { keys: Object.keys(g || {}) };
  for (const k of Object.keys(g || {})) {
    const v = g[k];
    d[k] = Array.isArray(v) ? ('array[' + v.length + ']')
           : (v === null ? 'null' : typeof v);
  }
  d.name = g && g.name;
  d.count = g && g.count;
  return d;
}) : null;
// 原样前 6000 字符
try { out.raw = JSON.stringify(r).slice(0, 6000); } catch (e) { out.rawErr = String(e); }
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    code = JS.replace("%PROJECT%", json.dumps(PROJECT_UUID))
    v = b.invoke(sid, code, timeout=300)
    print(json.dumps(v, ensure_ascii=False, indent=2))
finally:
    b.close_session(sid)

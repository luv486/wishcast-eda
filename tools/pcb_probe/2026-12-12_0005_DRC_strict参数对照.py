# -*- coding: utf-8 -*-
"""DS1 板：DRC strict 参数对照 —— 我们的门禁到底是不是"宽松模式"。

背景（本次实测）：
  `out/ds1_v3` 保存下来的板上，按坐标实测有 **2 对 0mil 重叠焊盘**
  （C_MCU1_2 GND ↔ C_MCU2_1 3V3；C_MCU1_1 3V3 ↔ C_MCU2_2 GND，坐标 1416.5/-908.7、1449.6/-908.7），
  但重开工程后 `eda.pcb_Drc.check(false, false, true)` 返回 **0 条**。

API 文档（api-types.d.ts:12172）：
  `check(strict, userInterface, includeVerboseError)`
  「strict - 是否严格检查，当前 PCB 统一为严格检查模式」
  官方示例：`await eda.pcb_Drc.check(true, false, true)`

我们代码里一直是 `check(false, false, true)`。本探针在同一块板上跑三种调用，
把结果条数与错误名逐项对比，判定 strict 是否影响门禁结论。

用法：python tools/pcb_probe/2026-12-12_0005_DRC_strict参数对照.py
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "6cf38fc6c2164578b45bc7e0e9479ce2"

JS = r"""
const out = { runs: [] };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 220);
const flattenDrc = (node, acc, depth) => {
  if (!node || typeof node !== 'object' || depth > 6) return acc;
  if (Array.isArray(node)) { for (const k of node) flattenDrc(k, acc, depth + 1); return acc; }
  if (node.type1 && node.type2) { acc.push(node); return acc; }
  if (node.name && Array.isArray(node.list)) { for (const k of node.list) flattenDrc(k, acc, depth + 1); return acc; }
  for (const k of Object.keys(node)) flattenDrc(node[k], acc, depth + 1);
  return acc;
};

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

const runOne = async (strict, label) => {
  const rec = { label, strict };
  try {
    const r = peelVal(await eda.pcb_Drc.check(strict, false, true));
    if (!Array.isArray(r)) { rec.value = r; rec.note = '返回非数组'; out.runs.push(rec); return; }
    const es = flattenDrc(r, [], 0);
    rec.total = es.length;
    rec.byName = {};
    for (const e of es) rec.byName[String(e.obj || '?')] = (rec.byName[String(e.obj || '?')] || 0) + 1;
    rec.groups = r.map(g => ({ name: g.name, count: g.count }));
    rec.sample = es.slice(0, 6).map(e => ({ obj: e.obj, o1: e.obj1, o2: e.obj2,
      min: e.minDistance, shouldBe: e.shouldBe, layer: e.layer }));
  } catch (e) { rec.err = errStr(e); }
  out.runs.push(rec);
};

await runOne(false, 'false,false,true (我们现用的)');
await sleep(800);
await runOne(true, 'true,false,true (官方示例)');
await sleep(800);
await runOne(true, 'true,false,true 第二遍（判是否缓存）');
await sleep(400);
// 布尔门禁：includeVerboseError=false
try {
  out.boolGate_strict = peelVal(await eda.pcb_Drc.check(true, false, false));
} catch (e) { out.boolGateErr = errStr(e); }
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

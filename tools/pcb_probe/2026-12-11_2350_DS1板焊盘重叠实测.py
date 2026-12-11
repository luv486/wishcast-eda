# -*- coding: utf-8 -*-
"""DS1 板上 C_MCU1 / C_MCU2 是否重叠：按坐标找「同位置不同网络」的焊盘对。

背景：`out/ds1_v3` 三轮 DRC 的硬伤只有一条形状——
  `SMD Pad to SMD Pad  (GND): C_MCU1_2 ↔ (3V3): C_MCU2_1  0mil  需 >=6mil`
  `SMD Pad to SMD Pad  (3V3): C_MCU1_1 ↔ (GND): C_MCU2_2  0mil  需 >=6mil`
1 脚对 2 脚镜像相对，正是两颗 0402 完全重合的特征（另一颗转了 180°）。
真因因此不是线宽/via/覆铜，而是**布局把两颗同型号电容叠在一起**。

本探针不猜：读全板焊盘坐标，按 3mil 内聚类，输出任何「不同网络且几乎同点」的焊盘对，
并把 C_MCU1/C_MCU2 每个焊盘的坐标逐条列出。板子若干净，这里应当一对都没有。

用法：python tools/pcb_probe/2026-12-11_2350_DS1板焊盘重叠实测.py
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
const errStr = (e) => String((e && e.message) || e).slice(0, 220);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };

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
await sleep(1200);

// 焊盘清单：坐标取中心，归属取 designator + 脚号
const pads = peelVal(await eda.pcb_PrimitivePad.getAll().catch(() => [])) || [];
const list = [];
for (const p of pads) {
  const x = safe(() => p.getState_X(), null);
  const y = safe(() => p.getState_Y(), null);
  if (x == null || y == null) continue;
  list.push({
    x: Number(x), y: Number(y),
    net: safe(() => p.getState_Net(), ''),
    des: safe(() => p.getState_Designator ? p.getState_Designator() : null, null),
    num: safe(() => p.getState_PadNumber ? p.getState_PadNumber() : null, null),
    layer: safe(() => p.getState_Layer(), null),
    w: safe(() => p.getState_Width ? p.getState_Width() : null, null),
    h: safe(() => p.getState_Height ? p.getState_Height() : null, null),
    id: safe(() => p.getState_PrimitiveId(), null),
  });
}
out.padCount = list.length;

// 同点不同网络：3mil 内即算叠在一起（0402 焊盘间距 20mil，不会误报）
const TOL = 3, pairs = [];
for (let i = 0; i < list.length; i++) {
  for (let j = i + 1; j < list.length; j++) {
    const a = list[i], b = list[j];
    const d = Math.hypot(a.x - b.x, a.y - b.y);
    if (d > TOL) continue;
    if (String(a.net || '').trim() === String(b.net || '').trim()) continue;  // 同网络叠放不违规
    pairs.push({ dMil: Math.round(d * 100) / 100,
      a: a.des + '.' + a.num + '(' + a.net + ')', b: b.des + '.' + b.num + '(' + b.net + ')',
      pos: [Math.round(a.x * 1000) / 1000, Math.round(a.y * 1000) / 1000] });
  }
}
out.overlapPairs = pairs.slice(0, 30);
out.overlapCount = pairs.length;

// 定位器件：任何位号含 C_MCU 的焊盘全列出来
out.focus = list.filter(p => /C_MCU/.test(String(p.des || '')))
  .map(p => ({ des: p.des, num: p.num, net: p.net, x: p.x, y: p.y, w: p.w, h: p.h }));
// 顺带把去耦配对里那几颗也列出来（C_IN/C_OUT/C_BST/C_COMP）
out.decouple = list.filter(p => /^C_(IN|OUT|BST|COMP|MCU1|MCU2)$/.test(String(p.des || '')))
  .reduce((acc, p) => {
    const k = p.des;
    (acc[k] = acc[k] || { x: [], y: [], nets: [] });
    acc[k].x.push(p.x); acc[k].y.push(p.y); acc[k].nets.push(p.net);
    return acc;
  }, {});

// 现在的 DRC（与上一发探针对照）
let errs = 0, byName = {};
try {
  const flattenDrc = (node, acc, depth) => {
    if (!node || typeof node !== 'object' || depth > 6) return acc;
    if (Array.isArray(node)) { for (const k of node) flattenDrc(k, acc, depth + 1); return acc; }
    if (node.type1 && node.type2) { acc.push(node); return acc; }
    if (node.name && Array.isArray(node.list)) { for (const k of node.list) flattenDrc(k, acc, depth + 1); return acc; }
    for (const k of Object.keys(node)) flattenDrc(node[k], acc, depth + 1);
    return acc;
  };
  const r = peelVal(await eda.pcb_Drc.check(false, false, true));
  const es = Array.isArray(r) ? flattenDrc(r, [], 0) : [];
  errs = es.length;
  for (const e of es) byName[String(e.obj || '?')] = (byName[String(e.obj || '?')] || 0) + 1;
} catch (e) { out.drcErr = errStr(e); }
out.drcTotal = errs; out.drcByName = byName;
return out;
"""

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    code = JS.replace("%PROJECT%", json.dumps(PROJECT_UUID))
    v = b.invoke(sid, code, timeout=240)
    print(json.dumps(v, ensure_ascii=False, indent=2))
finally:
    b.close_session(sid)

# -*- coding: utf-8 -*-
"""引擎到底吃哪种线宽写法：width 自由值 / widths 档数组 / 规则表原值。

背景（2026-12-10 真值探针）：板上规则配置 = `JLCPCB Capability(Two Layers Board)`，
Physics.Track 只有 `copperThickness1oz`（defaultValue=0.254 **mm** = 10mil，
minValue=0.127mm=5mil）与 2oz 两条；11 个网络的 Track 全是 `default`，网络类为空。
可现有走线却是 10 / 8.82 / 9.54 mil 三种 —— 8.82=0.224mm、9.54=0.2423mm，
**规则表里没有这两个值**。说明引擎在自造线宽，我们传的 classes 从未落到规则上。

本探针做同板三组对照，唯一变量是 classes 写法：
  A `width:10, neck:5`      —— 严格取规则表的 defaultValue/minValue（官方表格要求）
  B `width:20, neck:15`     —— 规则表里不存在的自由值
  C `widths:[20,15,10]`     —— 档数组（文档：「宽度档数组，内部降序，优先于 width」）

判据不是「传进去没报错」，而是**回读** getState_LineWidth() 的按网直方图：
  线宽出现 20 → B/C 生效；仍是 10/8.82/9.54 → 引擎不吃，只有规则表能决定。
顺带记录每组 DRC 计数与布通数，确认「线宽变大」是否用布通率换。

用法：python tools/pcb_probe/2026-12-10_2035_线宽三组对照_引擎吃不吃.py
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "0504a8e4ee8b428090abac8c7e7f652e"
PCB_UUID = "cb7ba083a7c48665"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };

let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
  for (let i = 0; i < 10; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
}
out.opened = opened;
if (!opened) { out.error = '工程未打开'; return out; }
try {
  const tabId = await eda.dmt_EditorControl.openDocument(%PCB%);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
} catch (e) { out.openPcbErr = errStr(e); }
await sleep(1200);

// ---- 网络分类：沿用主代码的归类正则，保证与线上逻辑同口径 ----
const GROUND_RE = /^(GND|AGND|DGND|PGND|VSS|.*_GND)$/i;
const RAIL_RE = /^(VBUS|VCC|VDD|VIN|VOUT|V\d+(\.\d+)?|\d+V\d*|.*_PWR|.*_VCC|.*_VDD)$/i;
let nets = [];
try { nets = peelVal(await eda.pcb_Net.getAllNetsName()) || []; } catch (e) { out.netsErr = errStr(e); }
const railNets = [], sigNets = [], gndNets = [];
for (const n of nets) {
  if (GROUND_RE.test(n)) gndNets.push(n);
  else if (RAIL_RE.test(n)) railNets.push(n);
  else sigNets.push(n);
}
out.classify = { rail: railNets, signal: sigNets, ground: gndNets, all: nets };

// ---- 启用中的信号层 ----
let enabledSignal = [];
try {
  const ls = peelVal(await eda.pcb_Layer.getAllLayers()) || [];
  enabledSignal = ls.filter(l => l.type === 'SIGNAL' && (l.layerStatus === 1 || l.layerStatus === 2)).map(l => l.id);
} catch (e) { out.layerErr = errStr(e); }
out.enabledSignal = enabledSignal;

// ---- 焊盘数 ≥2 的网络才是布线目标 ----
const padCount = {};
try {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  for (const p of pads) { const n = safe(() => p.getState_Net(), null); if (n) padCount[n] = (padCount[n] || 0) + 1; }
} catch (e) { out.padErr = errStr(e); }
const needNets = nets.filter(n => (padCount[n] || 0) >= 2);

const ENGINE_RULES = { clearance: 7, padClearance: 8, viaPadGap: 8, via: { d: 23.62, h: 11.81 } };

// 清线 + 清覆铜：三组必须在同一块干净板上比，否则残留会挡住走线
const clearCopper = async () => {
  const r = { lines: 0, pours: 0 };
  try {
    const ls = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    const ids = ls.map(l => safe(() => l.getState_PrimitiveId(), null)).filter(Boolean);
    if (ids.length) { peelVal(await eda.pcb_PrimitiveLine.delete(ids)); r.lines = ids.length; }
  } catch (e) { r.lineErr = errStr(e); }
  try {
    const ps = peelVal(await eda.pcb_PrimitivePour.getAll()) || [];
    const ids = ps.map(p => safe(() => p.getState_PrimitiveId(), null)).filter(Boolean);
    if (ids.length) { peelVal(await eda.pcb_PrimitivePour.delete(ids)); r.pours = ids.length; }
  } catch (e) { r.pourErr = errStr(e); }
  return r;
};

const readback = async () => {
  const byNet = {};
  let n = 0;
  try {
    const ls = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    for (const l of ls) {
      const net = safe(() => l.getState_Net(), null);
      const w = safe(() => l.getState_LineWidth(), null);
      if (net == null || w == null) continue;
      const k = String(Math.round(w * 100) / 100);
      if (!byNet[net]) byNet[net] = {};
      byNet[net][k] = (byNet[net][k] || 0) + 1;
      n++;
    }
  } catch (e) { return { err: errStr(e), byNet: {}, segs: 0 }; }
  const hist = {};
  for (const net of Object.keys(byNet)) for (const w of Object.keys(byNet[net])) hist[w] = (hist[w] || 0) + byNet[net][w];
  return { byNet, hist, segs: n, nets: Object.keys(byNet).length };
};

const drcCount = async () => {
  try {
    const r = peelVal(await eda.pcb_Drc.check(false, false, true));
    if (!Array.isArray(r)) return r;
    const g = r.map(x => ({ name: x.name, count: (x.list || []).length })).filter(x => x.count);
    return { total: g.reduce((a, b) => a + b.count, 0), groups: g };
  } catch (e) { return { err: errStr(e) }; }
};

const routeGroup = async (tag, classes) => {
  const t0 = Date.now();
  const g = { tag, classes, cleared: await clearCopper() };
  if (!classes) { g.skipped = 'classes 为空'; return g; }
  const props = {
    optimization: 2, cornerStyle: 0, existingPrimitiveMode: 'remove',
    engineConfig: { layers: enabledSignal.map(id => ({ id, use: 'signal' })), rules: ENGINE_RULES, classes },
  };
  try {
    const h = await eda.pcb_Document.startAutoRouting(props);
    const jobId = h && h.jobId;
    if (!jobId) throw new Error('no jobId');
    let st = null;
    for (let i = 0; i < 240; i++) {
      await sleep(1000);
      st = peelVal(await eda.pcb_Document.getAutoJobStatus(jobId)) || null;
      const s = st && st.state;
      if (s === 'completed' || s === 'failed' || s === 'canceled') break;
    }
    g.state = st && st.state;
    g.progress = st && st.progress;
    g.jobErr = st && st.error ? (st.error.message || st.error.code) : null;
  } catch (e) { g.routeErr = errStr(e); }
  g.ms = Date.now() - t0;
  await sleep(500);
  const rb = await readback();
  g.hist = rb.hist; g.segs = rb.segs; g.routedNets = rb.nets;
  g.byNet = rb.byNet; g.readErr = rb.err;
  g.done = Object.keys(rb.byNet || {}).filter(n => needNets.includes(n)).length;
  g.total = needNets.length;
  g.drc = await drcCount();
  return g;
};

out.groups = [];
// A：规则表原值（10/5）
out.groups.push(await routeGroup('A_rule-default', [
  { name: 'POWER', nets: railNets, width: 10, neck: 5, priority: 10 },
  { name: 'SIGNAL', nets: sigNets, width: 10, neck: 5 },
  { name: 'GROUND', nets: gndNets, width: 10, neck: 5 },
]));
// B：规则表里不存在的自由值（20/15）
out.groups.push(await routeGroup('B_free-width', [
  { name: 'POWER', nets: railNets, width: 20, neck: 15, priority: 10 },
  { name: 'SIGNAL', nets: sigNets, width: 10, neck: 8 },
  { name: 'GROUND', nets: gndNets, width: 10, neck: 8 },
]));
// C：档数组（20/15/10，不传 width）
out.groups.push(await routeGroup('C_widths-array', [
  { name: 'POWER', nets: railNets, widths: [20, 15, 10], priority: 10 },
  { name: 'SIGNAL', nets: sigNets, widths: [10, 8], },
  { name: 'GROUND', nets: gndNets, widths: [10, 8] },
]));

// 收尾：清掉实验走线，别把三组的残留留给下次
out.finalClear = await clearCopper();
out.verdict = 'DONE';
return out;
"""

CODE = CODE.replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%PCB%", json.dumps(PCB_UUID))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=900)
    finally:
        b.close_session(sid)

    (OUT_DIR / "2026-12-10_2035_线宽三组对照.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| err:", res.get("error"),
          "| 启用层:", res.get("enabledSignal"))
    c = res.get("classify") or {}
    print("分类: rail=", c.get("rail"), "| gnd=", c.get("ground"),
          "| signal=", len(c.get("signal") or []), "个")
    print("\n=== 三组对照 ===")
    for g in res.get("groups") or []:
        print(f"\n[{g.get('tag')}] state={g.get('state')} {g.get('done')}/{g.get('total')} "
              f"{g.get('ms')}ms 清除线{g.get('cleared', {}).get('lines')}块覆铜{g.get('cleared', {}).get('pours')}")
        print("  传入 classes:", json.dumps(g.get("classes"), ensure_ascii=False))
        print("  回读线宽直方图:", g.get("hist"))
        tot = g.get("drc") or {}
        print("  DRC:", tot.get("total") if isinstance(tot, dict) else tot,
              (tot.get("groups") if isinstance(tot, dict) else ""))
        for k in ("routeErr", "jobErr", "readErr"):
            if g.get(k):
                print(f"  !! {k}: {g[k]}")
    print("\n收尾清除:", res.get("finalClear"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

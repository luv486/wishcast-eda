# -*- coding: utf-8 -*-
"""线宽规则的**真值**：板上 DRC 规则里到底存了哪几档线宽，网络规则怎么指过来。

为什么必须先探：`IPCB_AutoRouteNetClass.width` 在 api-types 里明确要求取
`config.Physics.Track[规则名].form.data[层ID].defaultValue`，`neck` 取 `.minValue`。
也就是说 **engineConfig 里的 20/10 不是自由数值，必须与规则表里的档对得上**，
否则引擎回落到规则的 defaultValue —— 这正是"传了 classes 线宽仍全 10mil"的结构性原因候选。

本探针只读不写，回答四问：
  1. 当前规则配置叫什么、config 顶层有哪些分类？
  2. Physics.Track 下有哪几条规则、每条的 form/data 结构与 defaultValue/minValue？
  3. getNetRules() 的数组长什么样（netClass 条目与 net 条目各自带一套规则字段）？
  4. 现有走线的 getState_LineWidth() 按网络分布 —— 用来反推 8.82/9.54mil 这两个怪值的出处。

用法：python tools/pcb_probe/2026-12-10_2010_线宽规则与网类真值.py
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

// ---- 1) 当前规则配置 ----
let cfgObj = null;
try { cfgObj = peelVal(await eda.pcb_Drc.getCurrentRuleConfiguration()) || null; }
catch (e) { out.cfgErr = errStr(e); }
out.configName = cfgObj && cfgObj.name;
const cfg = (cfgObj && cfgObj.config) || {};
out.cfgTopKeys = Object.keys(cfg);
out.ruleConfigNameNow = safe(() => null, null);
try { out.ruleConfigNameNow = peelVal(await eda.pcb_Drc.getCurrentRuleConfigurationName()); } catch (e) {}

// ---- 2) Physics.Track 每条规则的结构 ----
const phys = cfg.Physics || {};
out.physTopKeys = Object.keys(phys);
const track = phys.Track || {};
out.trackRuleNames = Object.keys(track);
out.trackRules = [];
for (const nm of out.trackRuleNames) {
  const r = track[nm] || {};
  const form = r.form || {};
  const data = form.data || {};
  const rows = [];
  for (const lid of Object.keys(data)) {
    const c = data[lid] || {};
    rows.push({ layer: lid, def: c.defaultValue, min: c.minValue, max: c.maxValue, keys: Object.keys(c) });
  }
  out.trackRules.push({ name: nm, keys: Object.keys(r), formKeys: Object.keys(form), rows });
}

// ---- 3) 网络规则数组 ----
let nr = [];
try { nr = peelVal(await eda.pcb_Drc.getNetRules()) || []; } catch (e) { out.netRulesErr = errStr(e); }
out.netRuleCount = nr.length;
out.netRuleTypes = {};
for (const e of nr) out.netRuleTypes[e.type] = (out.netRuleTypes[e.type] || 0) + 1;
out.netRulesSample = nr.slice(0, 6).map(e => ({
  type: e.type, name: e.name, keys: Object.keys(e),
  Track: e.Track, 'Safe Spacing': e['Safe Spacing'], 'Via Size': e['Via Size'],
  subCount: Array.isArray(e.sub) ? e.sub.length : null,
  sub0: Array.isArray(e.sub) && e.sub.length
    ? { name: e.sub[0].name, keys: Object.keys(e.sub[0]), Track: e.sub[0].Track } : null,
}));
out.netRuleTrackAll = nr.map(e => ({ type: e.type, name: e.name, Track: e.Track,
  sub: Array.isArray(e.sub) ? e.sub.map(s => ({ name: s.name, Track: s.Track })) : null }));

// ---- 4) 网络类 ----
let nc = [];
try { nc = peelVal(await eda.pcb_Drc.getAllNetClasses()) || []; } catch (e) { out.netClassErr = errStr(e); }
out.netClasses = nc.map(c => ({ name: c.name, keys: Object.keys(c),
  nets: (c.nets || []).slice(0, 12), netCount: (c.nets || []).length }));

// ---- 5) 现有走线线宽按网络分布 ----
out.lineWidths = {};
try {
  const lines = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
  const byNet = {};
  for (const l of lines) {
    const net = safe(() => l.getState_Net(), null);
    const w = safe(() => l.getState_LineWidth(), null);
    const lid = safe(() => l.getState_Layer(), null);
    if (net == null || w == null) continue;
    if (!byNet[net]) byNet[net] = {};
    const k = String(w);
    byNet[net][k] = (byNet[net][k] || 0) + 1;
  }
  out.lineWidths = byNet;
  const all = {};
  for (const n of Object.keys(byNet)) for (const w of Object.keys(byNet[n])) all[w] = (all[w] || 0) + byNet[n][w];
  out.lineWidthHist = all;
} catch (e) { out.lineErr = errStr(e); }

// ---- 6) DRC 规则默认值一览（Spacing / Via Size 供对照）----
out.viaSizeForm = phys['Via Size'] ? Object.keys(phys['Via Size'].form || {}) : null;
const sp = cfg.Spacing || {};
out.spacingCats = Object.keys(sp);
out.safeSpacingSample = sp['Safe Spacing']
  ? { keys: Object.keys(sp['Safe Spacing']), formKeys: Object.keys(sp['Safe Spacing'].form || {}) } : null;

return out;
"""

CODE = CODE.replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%PCB%", json.dumps(PCB_UUID))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=300)
    finally:
        b.close_session(sid)

    (OUT_DIR / "2026-12-10_2010_线宽规则与网类真值.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| err:", res.get("error"))
    print("规则配置名:", res.get("configName"), "| 当前:", res.get("ruleConfigNameNow"))
    print("config 顶层:", res.get("cfgTopKeys"))
    print("Physics 顶层:", res.get("physTopKeys"))
    print("\n=== Track 规则表 ===")
    for r in res.get("trackRules") or []:
        print(f"  规则「{r['name']}」 formKeys={r['formKeys']}")
        for row in r["rows"]:
            print(f"     layer={row['layer']:<4} def={row['def']} min={row['min']} max={row['max']}")
    print("\n=== 网络规则 ===")
    print("  条数:", res.get("netRuleCount"), "类型:", res.get("netRuleTypes"))
    for e in (res.get("netRulesSample") or []):
        print(f"  [{e['type']}] {e['name']} Track={e['Track']} sub={e['subCount']} keys={e['keys']}")
        if e.get("sub0"):
            print(f"      sub0: {e['sub0']['name']} Track={e['sub0']['Track']}")
    print("\n=== 网络类 ===")
    for c in (res.get("netClasses") or []):
        print(f"  {c['name']} 网数={c['netCount']} {c['nets'][:6]}")
    print("\n=== 现有线宽分布(mil) ===")
    print(" ", res.get("lineWidthHist"))
    lw = res.get("lineWidths") or {}
    for n in sorted(lw):
        print(f"  {n:<10} {lw[n]}")
    for k in ("cfgErr", "netRulesErr", "netClassErr", "lineErr", "openPcbErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

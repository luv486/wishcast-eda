# -*- coding: utf-8 -*-
"""std-grid 的唯一障碍（Hole to Hole 0mil）能否被 viaInPadMin 从源头消掉。

现状（2026-12-11 out/ds1_v4 实测）：
  std-grid  routed 11/11，只剩 1 条 `Hole to Hole 0mil / 需 11.8mil`
  relaxed   同样只剩这 1 条
  engine-default 0 条 → 交付
  也就是说：**不是标准线宽布不干净，而是叠孔这一条把标准档枪毙了**。

叠孔的孔是哪来的：
  viaFix 在同一块板上报 4 个「无网络过孔压在同一个 GND 焊盘上」(…e36~e39)，
  修法是把焊盘网络赋给过孔；其中 e37 又与引擎自己打的 GND 缝合孔 (e13/e34) 同坐标，
  于是 DRC 报 Hole to Hole 0mil。⇒ 根子是**引擎在焊盘上打孔**（via-in-pad）。

API：`engineConfig.rules.viaInPadMin` = 「允许盘中孔的大焊盘最小短边阈值」。
        设成 9999 即"任何焊盘都不许打盘中孔"。

本探针在**已废弃的 ds1_v3 工程**上做（不碰交付物）：清铜 → 同一布局单跑 std-grid，
唯一变量就是 viaInPadMin。对比 Hole to Hole 是否消失、线宽是否仍落标准档、布通率是否掉。

用法：python tools/pcb_probe/2026-12-12_0050_viaInPadMin能否消叠孔.py
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "6cf38fc6c2164578b45bc7e0e9479ce2"   # ds1_v3（已废，可随便动）
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

SRC = (ROOT / "wishcast/js/pcb_stage.js").read_text(encoding="utf-8")


def cut(start: str, end: str) -> str:
    i = SRC.index(start)
    j = SRC.index(end, i)
    return SRC[i:j]


HEADER = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
"""

FLATTEN = cut("const flattenDrc", "const drcOnce")
DRCONCE = cut("const drcOnce", "const isClean")
RULES = cut("const DRC_BASE_MIL = 6;", "const WIDTH_GRID_MIL")
WIDTHS = cut("const WIDTH_GRID_MIL", "const WIDTH_PROFILES")
BUILD = cut("const buildClasses", "// 焊盘数：布通统计")

MAIN = r"""
let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
  for (let i = 0; i < 15; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
}
out.opened = opened;
if (!opened) { out.error = '工程未打开'; return out; }
const pcbs = peelVal(await eda.dmt_Pcb.getAllPcbsInfo()) || [];
const tabId = await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
await sleep(1200);

// 网络分类（照产品口径：地 / 电源轨 / 其余信号）
const GROUND_RE = /^(GND|AGND|DGND|PGND|VSS|.*_GND)$/i;
const RAIL_RE = /^(VBUS|VCC|VDD|VIN|VOUT|V\d+(\.\d+)?|\d+V\d*|.*_PWR|.*_VCC|.*_VDD)$/i;
let nets = [];
try { nets = peelVal(await eda.pcb_Net.getAllNetsName()) || []; } catch (e) {}
const railNets = [], sigNets = [], gndNets = [];
for (const n of nets) {
  if (GROUND_RE.test(n)) gndNets.push(n);
  else if (RAIL_RE.test(n)) railNets.push(n);
  else sigNets.push(n);
}
const padCount = {};
try {
  const ps = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  for (const p of ps) { const n = safe(() => p.getState_Net(), null); if (n) padCount[n] = (padCount[n] || 0) + 1; }
} catch (e) {}
const needNets = nets.filter(n => (padCount[n] || 0) >= 2);
out.nets = { total: nets.length, need: needNets.length, rail: railNets, gnd: gndNets };

let enabledSignal = [];
try {
  const ls = peelVal(await eda.pcb_Layer.getAllLayers()) || [];
  enabledSignal = ls.filter(l => l.type === 'SIGNAL' && (l.layerStatus === 1 || l.layerStatus === 2)).map(l => l.id);
} catch (e) {}
out.enabledSignal = enabledSignal;

const run = async (label, extraRules) => {
  const rec = { label, extraRules };
  // 清铜：每次从干净板开始
  try {
    const ls = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    const ids = ls.map(l => safe(() => l.getState_PrimitiveId(), null)).filter(Boolean);
    if (ids.length) peelVal(await eda.pcb_PrimitiveLine.delete(ids));
    rec.clearedLines = ids.length;
  } catch (e) { rec.clearErr = errStr(e); }
  try {
    const ps = peelVal(await eda.pcb_PrimitivePour.getAll()) || [];
    const ids = ps.map(p => safe(() => p.getState_PrimitiveId(), null)).filter(Boolean);
    if (ids.length) peelVal(await eda.pcb_PrimitivePour.delete(ids));
  } catch (e) {}
  const classes = buildClasses({ name: 'std-grid', widths: STANDARD_WIDTHS });
  const rules = Object.assign({}, ENGINE_RULES, extraRules || {});
  const t0 = Date.now();
  try {
    const h = await eda.pcb_Document.startAutoRouting({
      optimization: 2, cornerStyle: 0, existingPrimitiveMode: 'remove',
      engineConfig: { layers: enabledSignal.map(id => ({ id, use: 'signal' })), rules, classes },
    });
    const jobId = h && h.jobId;
    if (!jobId) throw new Error('no jobId');
    let st = null;
    for (let i = 0; i < 400; i++) {
      await sleep(1000);
      st = peelVal(await eda.pcb_Document.getAutoJobStatus(jobId)) || null;
      const s = st && st.state;
      if (s === 'completed' || s === 'failed' || s === 'canceled') break;
    }
    rec.routeState = st && st.state;
    rec.routeErr = st && st.error ? (st.error.message || st.error.code) : null;
  } catch (e) { rec.routeErr = errStr(e); }
  rec.routeMs = Date.now() - t0;
  await sleep(800);

  // 线宽分布（按长度加权）
  const hist = {}; let totalLen = 0, offLen = 0;
  try {
    const ls = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    for (const l of ls) {
      const w = safe(() => l.getState_LineWidth(), null);
      if (w == null) continue;
      const wid = Math.round(Number(w) * 100) / 100;
      let len = 0;
      try { len = Math.hypot(l.getState_EndX() - l.getState_StartX(), l.getState_EndY() - l.getState_StartY()); } catch (e) {}
      if (!(len > 0)) continue;
      if (!hist[wid]) hist[wid] = { segs: 0, lenMm: 0 };
      hist[wid].segs++; hist[wid].lenMm += len * 0.0254;
      totalLen += len * 0.0254;
      if (!isOnWidthGrid(wid)) offLen += len * 0.0254;
    }
    rec.width = Object.keys(hist).map(Number).sort((a, b) => b - a).map(m => ({
      mil: m, segs: hist[m].segs, lenMm: +hist[m].lenMm.toFixed(1),
      pct: totalLen > 0 ? +((hist[m].lenMm / totalLen) * 100).toFixed(1) : 0, onGrid: isOnWidthGrid(m) }));
    rec.offGridPct = totalLen > 0 ? +((offLen / totalLen) * 100).toFixed(1) : 0;
    rec.totalLenMm = +totalLen.toFixed(1);
  } catch (e) { rec.widthErr = errStr(e); }

  // 过孔数（via-in-pad 是否还在）
  try { rec.vias = (peelVal(await eda.pcb_PrimitiveVia.getAll()) || []).length; } catch (e) {}

  const d = await drcOnce();
  rec.drc = Array.isArray(d) ? d.filter(g => g.count).map(g => ({ name: g.name, count: g.count,
    errors: (g.errors || []).slice(0, 10).map(e => ({ obj: e.obj, o1: e.obj1, o2: e.obj2,
      min: e.minDistance, shouldBe: e.shouldBe, layer: e.layer })) })) : d;
  rec.errTotal = Array.isArray(d) ? d.reduce((a, g) => a + (g.count || 0), 0) : null;
  return rec;
};

out.runs = [];
// A：现状（不设 viaInPadMin）—— 预期复现 Hole to Hole 1 条
out.runs.push(await run('A 现状（无 viaInPadMin）', null));
// B：禁止盘中孔
out.runs.push(await run('B viaInPadMin=9999（禁盘中孔）', { viaInPadMin: 9999 }));
return out;
"""

CODE = (HEADER + RULES + WIDTHS + FLATTEN + DRCONCE + BUILD + MAIN
        .replace("%PROJECT%", json.dumps(PROJECT_UUID)))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=900)
    finally:
        b.close_session(sid)

    (OUT_DIR / "2026-12-12_0050_viaInPadMin.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| nets:", json.dumps(res.get("nets"), ensure_ascii=False))
    for rec in res.get("runs") or []:
        print(f"\n=== {rec.get('label')} ===")
        print(f"  布线 {rec.get('routeState')}  {rec.get('routeMs')}ms  过孔 {rec.get('vias')}  "
              f"清线 {rec.get('clearedLines')}  err={rec.get('routeErr')}")
        print("  线宽: " + " · ".join(f"{r['mil']}mil {r['pct']}%{'' if r['onGrid'] else '✗'}"
                                    for r in (rec.get("width") or [])) +
              f"  | 偏离 {rec.get('offGridPct')}% | 总长 {rec.get('totalLenMm')}mm")
        print(f"  DRC {rec.get('errTotal')} 条")
        for g in (rec.get("drc") or []):
            print(f"    - {g['name']} x{g['count']}")
            for e in g.get("errors") or []:
                print(f"        {e.get('obj')} | {e.get('o1')} vs {e.get('o2')} | {e.get('min')} 需 {e.get('shouldBe')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

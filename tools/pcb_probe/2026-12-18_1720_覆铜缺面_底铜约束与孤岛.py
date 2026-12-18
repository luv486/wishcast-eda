# -*- coding: utf-8 -*-
"""覆铜缺面第二步：新会话也灌不出底铜 → 查底铜上到底有什么挡住了，以及"孤岛"假设。

2026-12-18 17:00 探针（2026-12-18_1700_覆铜缺面工程现状.py）在 boost_v3 上结论：
  · 新开会话重连工程，直接 `rebuildAllCopperRegions()` 仍只回 [1]；
  · 删掉全部边框、只建一条全新的 layer 2 GND 边框（与 layer 1 同多边形）→ 重建返回 **0**；
  · 同位置再建 layer 1 → 返回 1（13 块填充）。
  ⇒ 不是会话/时序，而是**这块板子在 layer 2 上灌不出 GND**。

本探针在这个成品板上查两件事（只读 + 临时覆铜，收尾恢复原样并保存）：
  A) 底铜上有什么：区域图元（禁铺铜/禁布线…）、焊盘/走线/过孔/填充/圆弧按层与网络统计；
  B) 孤岛假设：`preserveSilos=false`（不保留孤岛，主流程用的）vs `true`（保留孤岛）
     各建一条 layer 2 GND 边框重建，看是不是"底铜没有任何 GND 连接 → 整片被当死铜删掉"。

用法：
    python tools/pcb_probe/2026-12-18_1720_覆铜缺面_底铜约束与孤岛.py --run out/boost_v3
    python tools/pcb_probe/2026-12-18_1720_覆铜缺面_底铜约束与孤岛.py --run out/boost_v5
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

JS = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const inc = (m, k) => { m[k] = (m[k] || 0) + 1; };

const bboxOf = (flat) => {
  let xs = [], ys = [], expectX = true;
  for (const v of flat) {
    if (typeof v === 'number') {
      if (expectX) { xs.push(v); expectX = false; } else { ys.push(v); expectX = true; }
    } else { expectX = true; }
  }
  if (!xs.length || !ys.length) return null;
  return [Math.min.apply(null, xs), Math.min.apply(null, ys),
          Math.max.apply(null, xs), Math.max.apply(null, ys)].map(v => +v.toFixed(1));
};
const polyInfo = (cp) => {
  try {
    const src = cp && cp.getSource ? cp.getSource() : null;
    if (!Array.isArray(src)) return { shape: typeof src };
    const flat = Array.isArray(src[0]) ? [].concat.apply([], src) : src;
    return { shape: Array.isArray(src[0]) ? 'complex' : 'single', len: flat.length,
      bbox: bboxOf(flat), head: flat.slice(0, 16) };
  } catch (e) { return { err: errStr(e) }; }
};

// ---------- 0) 打开工程与 PCB ----------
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
let tabId = null;
try {
  tabId = await eda.dmt_EditorControl.openDocument(%PCB%);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
} catch (e) { out.openPcbErr = errStr(e); }
await sleep(1500);

const rect = %RECT%;

// ---------- A) 底铜上有什么 ----------
out.regions = [];
try {
  const rs = peelVal(await eda.pcb_PrimitiveRegion.getAll()) || [];
  out.regions = rs.map(r => {
    const o = {};
    try { o.id = r.getState_PrimitiveId(); } catch (e) {}
    try { o.layer = r.getState_Layer(); } catch (e) {}
    try { o.ruleType = r.getState_RuleType ? r.getState_RuleType() : null; } catch (e) { o.ruleErr = errStr(e); }
    try { o.name = r.getState_RegionName ? r.getState_RegionName() : null; } catch (e) {}
    try { o.poly = polyInfo(r.getState_ComplexPolygon()); } catch (e) {}
    return o;
  });
} catch (e) { out.regionsErr = errStr(e); }

// 焊盘：按层、按网络
out.pads = { total: 0, byLayer: {}, gndByLayer: {}, bottomPads: [] };
try {
  const ps = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  out.pads.total = ps.length;
  for (const p of ps) {
    let ly = null, net = null;
    try { ly = p.getState_Layer(); } catch (e) {}
    try { net = p.getState_Net(); } catch (e) {}
    inc(out.pads.byLayer, String(ly));
    if (String(net).toUpperCase() === 'GND') inc(out.pads.gndByLayer, String(ly));
    if (ly === 2 && out.pads.bottomPads.length < 20) out.pads.bottomPads.push({ net, x: p.x, y: p.y });
  }
} catch (e) { out.padsErr = errStr(e); }

// 过孔：按网络
out.vias = { total: 0, byNet: {}, gnd: [] };
try {
  const vs = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
  out.vias.total = vs.length;
  for (const v of vs) {
    let net = null;
    try { net = v.getState_Net(); } catch (e) {}
    const k = (net === null || net === undefined || String(net).trim() === '') ? '(none)' : String(net);
    inc(out.vias.byNet, k);
    if (k.toUpperCase() === 'GND' && out.vias.gnd.length < 12) {
      try { out.vias.gnd.push({ x: v.getState_X(), y: v.getState_Y() }); } catch (e) {}
    }
  }
} catch (e) { out.viasErr = errStr(e); }

// 走线：按层 × 网络
out.lines = { total: 0, byLayer: {}, byLayerNet: {}, bottomGnd: 0 };
try {
  const ls = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
  out.lines.total = ls.length;
  for (const l of ls) {
    let ly = null, net = null;
    try { ly = l.getState_Layer(); } catch (e) {}
    try { net = l.getState_Net(); } catch (e) {}
    inc(out.lines.byLayer, String(ly));
    inc(out.lines.byLayerNet, String(ly) + ':' + String(net));
    if (ly === 2 && String(net).toUpperCase() === 'GND') out.lines.bottomGnd++;
  }
} catch (e) { out.linesErr = errStr(e); }

// 其他图元按层计数
const countByLayer = async (api, label, key) => {
  const r = { total: 0, byLayer: {} };
  try {
    const arr = peelVal(await api()) || [];
    r.total = arr.length;
    for (const p of arr) {
      let ly = null;
      try { ly = p.getState_Layer ? p.getState_Layer() : (p.layer !== undefined ? p.layer : null); } catch (e) {}
      inc(r.byLayer, String(ly));
    }
  } catch (e) { r.err = errStr(e); }
  out[key] = r;
};
await countByLayer(() => eda.pcb_PrimitiveArc.getAll(), 'arc', 'arcs');
await countByLayer(() => eda.pcb_PrimitiveFill.getAll(), 'fill', 'fills');
await countByLayer(() => eda.pcb_PrimitivePolyline.getAll(), 'polyline', 'polylines');
await countByLayer(() => eda.pcb_PrimitiveObject.getAll(), 'object', 'objects');
await countByLayer(() => eda.pcb_PrimitiveComponent.getAll(), 'comp', 'components');

// ---------- B) 孤岛对照 ----------
const delPours = async () => {
  const ids = peelVal(await eda.pcb_PrimitivePour.getAllPrimitiveId()) || [];
  if (ids.length) peelVal(await eda.pcb_PrimitivePour.delete(ids));
  await sleep(500);
  const rb = peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || [];
  await sleep(300);
  return { deleted: ids.length, left: (peelVal(await eda.pcb_PrimitivePoured.getAll()) || []).length };
};
const makePour = async (ly, silos, name) => {
  try {
    const [X0, Y0, X1, Y1] = rect;
    const pg = eda.pcb_MathPolygon.createPolygon([X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0]);
    const made = await eda.pcb_PrimitivePour.create('GND', ly, pg, 'solid', !!silos, name, 5, 10, false);
    return { layer: ly, silos: !!silos, made: !!made,
      gotSilos: made && made.getState_PreserveSilos ? made.getState_PreserveSilos() : null };
  } catch (e) { return { layer: ly, silos: !!silos, err: errStr(e) }; }
};
const rebuild = async (tag) => {
  const r = { tag };
  try {
    const rb = peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || [];
    await sleep(400);
    r.len = rb.length;
    r.layers = rb.map(q => { try { return q.getState_Layer(); } catch (e) { return 'err'; } });
    r.fills = rb.map(q => { try { const f = q.getState_PourFills(); return Array.isArray(f) ? f.length : null; } catch (e) { return null; } });
  } catch (e) { r.err = errStr(e); }
  const qs = peelVal(await eda.pcb_PrimitivePoured.getAll()) || [];
  r.getAll = qs.length;
  r.getAllLayers = qs.map(q => { try { return q.getState_Layer(); } catch (e) { return 'err'; } });
  return r;
};

out.island = {};
out.island.del0 = await delPours();
out.island.mk_silos_false = await makePour(2, false, 'probe_l2_nosilos');
out.island.rb_silos_false = await rebuild('layer2 silos=false');
out.island.del1 = await delPours();
out.island.mk_silos_true = await makePour(2, true, 'probe_l2_silos');
out.island.rb_silos_true = await rebuild('layer2 silos=true');
out.island.del2 = await delPours();
out.island.mk_l1_silos_true = await makePour(1, true, 'probe_l1_silos');
out.island.rb_l1_silos_true = await rebuild('layer1 silos=true');
out.island.del3 = await delPours();

// ---------- 恢复：原样两条 GND 边框（silos=false，名 GND_1/GND_2，优先级 5） ----------
out.restore = {};
out.restore.create = [];
out.restore.create.push(await makePour(1, false, 'gnd_1'));
out.restore.create.push(await makePour(2, false, 'gnd_2'));
out.restore.rebuild = await rebuild('restore');
try { peelVal(await eda.pcb_Document.save()); out.saved = true; } catch (e) { out.saveErr = errStr(e); }

return out;
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default="out/boost_v3")
    ap.add_argument("--tag", default=None)
    args = ap.parse_args()
    root = Path("D:/ai_work/projects/jlc-eda-agent")
    run = Path(args.run)
    if not run.is_absolute():
        run = root / run
    ej = json.loads((run / "eda_project.json").read_text(encoding="utf-8"))
    project, pcb = ej["project_uuid"], ej["pcb_uuid"]
    rect = (ej.get("pcb_outline") or {}).get("rect")
    tag = args.tag or run.name
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_json = OUT_DIR / f"2026-12-18_1720_底铜约束_{tag}.json"

    b = LcedaBackend()
    ok, msg = b.available()
    print(f"backend available={ok} {msg}")
    if not ok:
        return 2
    code = (JS.replace("%PROJECT%", json.dumps(project))
              .replace("%PCB%", json.dumps(pcb))
              .replace("%RECT%", json.dumps(rect)))
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, code, timeout=900)
    finally:
        b.close_session(sid)
    out_json.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"== {tag} | opened={res.get('opened')} saved={res.get('saved')}")
    for k in ("error", "openPcbErr", "regionsErr", "padsErr", "viasErr", "linesErr", "saveErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")
    print("\n[区域图元 regions] n =", len(res.get("regions") or []))
    for r in (res.get("regions") or []):
        print("  ", json.dumps(r, ensure_ascii=False))
    print("\n[焊盘 pads]", json.dumps(res.get("pads"), ensure_ascii=False))
    print("\n[过孔 vias]", json.dumps(res.get("vias"), ensure_ascii=False))
    print("\n[走线 lines]", json.dumps(res.get("lines"), ensure_ascii=False))
    for k in ("arcs", "fills", "polylines", "objects", "components"):
        print(f"[{k}]", json.dumps(res.get(k), ensure_ascii=False))
    print("\n[孤岛对照 island]")
    isl = res.get("island") or {}
    for k in sorted(isl.keys()):
        print("  ", k, json.dumps(isl[k], ensure_ascii=False))
    print("\n[恢复 restore]", json.dumps(res.get("restore"), ensure_ascii=False))
    print("JSON:", out_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

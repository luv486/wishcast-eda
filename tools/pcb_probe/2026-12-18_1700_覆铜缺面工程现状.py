# -*- coding: utf-8 -*-
"""覆铜缺面定位：是会话态还是这块板/布局必然缺？

背景（2026-12-18 稳定性跑批，11 跑里 2 跑缺面）：
  · boost_v3 / boost_v7 两面只灌出 1 面（layer 1），同一次跑的两轮布局都缺；
  · 两层 `Pour.create` 都返回 created=true，但 `rebuildAllCopperRegions()`
    只回 1 个（重试 3 次仍是 [1]）；round2 后 pouredLayers=[1,1]（两轮各一个顶层）；
  · 作为对照，boost_v2 / boost_v4 的 round2 能灌成 [1,1,2,2]。
  · Gerber 实锤：v3/v7 的 GBL 只有 0.8~1.0KB（两层齐全的 v1/v2/v5 是 3.9~4.2KB）。

本探针**新开会话**重连成品工程（不改盘上原状态，除非恢复步骤自己保存），依次：
  0) 打开工程 + PCB，dump 层表 / 现有覆铜边框 / 现有灌铜
  1) 新会话里直接 `rebuildAllCopperRegions()` → 会不会自己补齐 layer 2？
  2) 只重建 layer 2：`rebuildCopperRegionsByLayer(2)` → 返回几个？
  3) 删掉全部覆铜边框，全新只建 layer 2 的 GND 边框 → 重建 → 灌不灌得出？
  4) 再建 layer 1 的 → 重建 → 两面能不能同时出？
  5) 收尾：删净探针边框，按原样重建两条 GND 边框（gnd_1/gnd_2）并灌铜、保存

判读：
  · 步 1/2 就补齐 → 会话/时序问题（流水线当时的状态不对），板本身没问题；
  · 步 1/2 不补、步 3 仍灌不出 → 版图/规则让 layer 2 必然灌不出；
  · 步 3 能出、步 1 不能 → 旧边框对象本身坏了（创建时生成的多边形/属性异常）。

用法：
    python tools/pcb_probe/2026-12-18_1700_覆铜缺面工程现状.py --run out/boost_v3
    python tools/pcb_probe/2026-12-18_1700_覆铜缺面工程现状.py --run out/boost_v5 --control
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

JS = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);

const sumPour = (p) => {
  const o = {};
  try { o.id = p.getState_PrimitiveId(); } catch (e) { o.idErr = errStr(e); }
  try { o.layer = p.getState_Layer(); } catch (e) { o.layerErr = errStr(e); }
  try { o.net = p.getState_Net(); } catch (e) { o.netErr = errStr(e); }
  try { o.name = p.getState_PourName(); } catch (e) { o.nameErr = errStr(e); }
  try { o.priority = p.getState_PourPriority(); } catch (e) { o.prioErr = errStr(e); }
  try { o.lineWidth = p.getState_LineWidth(); } catch (e) { o.lwErr = errStr(e); }
  try { o.fillMethod = p.getState_PourFillMethod(); } catch (e) { o.fmErr = errStr(e); }
  try { o.lock = p.getState_PrimitiveLock(); } catch (e) { o.lockErr = errStr(e); }
  try { o.silos = p.getState_PreserveSilos(); } catch (e) {}
  try {
    const cp = p.getState_ComplexPolygon();
    const src = cp && cp.getSource ? cp.getSource() : null;
    let flat = [];
    if (Array.isArray(src)) {
      o.polyShape = Array.isArray(src[0]) ? 'complex(' + src.length + ')' : 'single';
      flat = Array.isArray(src[0]) ? [].concat.apply([], src) : src;
    }
    o.srcLen = flat.length;
    o.srcHead = flat.slice(0, 30);
    let xs = [], ys = [], expectX = true;
    for (const v of flat) {
      if (typeof v === 'number') {
        if (expectX) { xs.push(v); expectX = false; } else { ys.push(v); expectX = true; }
      } else { expectX = true; }
    }
    if (xs.length && ys.length) {
      o.polyBBox = [Math.min.apply(null, xs), Math.min.apply(null, ys),
                    Math.max.apply(null, xs), Math.max.apply(null, ys)];
    }
  } catch (e) { o.polyErr = errStr(e); }
  return o;
};

const sumPoured = (q) => {
  const o = {};
  try { o.id = q.getState_PrimitiveId(); } catch (e) { o.idErr = errStr(e); }
  try { o.layer = q.getState_Layer(); } catch (e) { o.layerErr = errStr(e); }
  try { o.pourId = q.getState_PourPrimitiveId(); } catch (e) { o.pourIdErr = errStr(e); }
  try {
    const f = q.getState_PourFills();
    o.fills = Array.isArray(f) ? f.length : f;
    if (Array.isArray(f) && f[0]) o.fillKeys = Object.keys(f[0]);
  } catch (e) { o.fillsErr = errStr(e); }
  return o;
};

const snap = async (label) => {
  const r = { label };
  try {
    const ps = peelVal(await eda.pcb_PrimitivePour.getAll()) || [];
    r.pourCount = ps.length;
    r.pours = ps.map(sumPour);
  } catch (e) { r.pourErr = errStr(e); }
  try {
    const qs = peelVal(await eda.pcb_PrimitivePoured.getAll()) || [];
    r.pouredCount = qs.length;
    r.poured = qs.map(sumPoured);
  } catch (e) { r.pouredErr = errStr(e); }
  return r;
};

const rebuildAll = async (tag) => {
  const r = { tag };
  try {
    const rb = peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || [];
    await sleep(400);
    r.retLen = rb.length;
    r.retLayers = rb.map(q => { try { return q.getState_Layer(); } catch (e) { return 'err'; } });
    r.ret = rb.map(sumPoured);
    const qs = peelVal(await eda.pcb_PrimitivePoured.getAll()) || [];
    r.getAllLen = qs.length;
    r.getAllLayers = qs.map(q => { try { return q.getState_Layer(); } catch (e) { return 'err'; } });
  } catch (e) { r.err = errStr(e); }
  return r;
};

const deleteAllPours = async () => {
  const r = {};
  try {
    const ids = peelVal(await eda.pcb_PrimitivePour.getAllPrimitiveId()) || [];
    r.ids = ids.length;
    if (ids.length) peelVal(await eda.pcb_PrimitivePour.delete(ids));
    await sleep(500);
    const rb = peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || [];
    await sleep(400);
    r.afterRebuild = rb.length;
    r.pouredLeft = (peelVal(await eda.pcb_PrimitivePoured.getAll()) || []).length;
  } catch (e) { r.err = errStr(e); }
  return r;
};

const createPour = async (net, ly, name, rect) => {
  try {
    const [X0, Y0, X1, Y1] = rect;
    const polySrc = [X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0];
    const pg = eda.pcb_MathPolygon.createPolygon(polySrc);
    const made = await eda.pcb_PrimitivePour.create(net, ly, pg, 'solid', false, name, 5, 10, false);
    return { layer: ly, made: !!made, id: (made && made.getState_PrimitiveId) ? made.getState_PrimitiveId() : null };
  } catch (e) { return { layer: ly, err: errStr(e) }; }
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
out.tabId = tabId;
await sleep(1500);

// 层表
try {
  const all = peelVal(await eda.pcb_Layer.getAllLayers()) || [];
  out.layers = all.map(l => ({ id: l.id, type: l.type, name: l.name,
    layerStatus: l.layerStatus, alias: l.alias, title: l.title }));
} catch (e) { out.layersErr = errStr(e); }

const rect = %RECT%;
out.rectUsed = rect;

// ---------- 0.5) 现状快照 ----------
out.s0 = await snap('0-现状');

// ---------- 1) 新会话里直接重建 ----------
out.s1_rebuildAll = await rebuildAll('1-新会话重灌');
out.s1_snap = await snap('1-重灌后');

// ---------- 2) 只重建 layer 2 ----------
try {
  const rb2 = peelVal(await eda.pcb_PrimitivePour.rebuildCopperRegionsByLayer(2)) || [];
  await sleep(300);
  out.s2_byLayer2 = { len: rb2.length,
    layers: rb2.map(q => { try { return q.getState_Layer(); } catch (e) { return 'err'; } }),
    items: rb2.map(sumPoured) };
  const qs = peelVal(await eda.pcb_PrimitivePoured.getAll()) || [];
  out.s2_getAll = { len: qs.length,
    layers: qs.map(q => { try { return q.getState_Layer(); } catch (e) { return 'err'; } }) };
} catch (e) { out.s2_err = errStr(e); }

// ---------- 3) 删干净 → 只建 layer 2 → 重建 ----------
out.s3_del = await deleteAllPours();
out.s3_create2 = await createPour('GND', 2, 'probe_gnd_2', rect);
out.s3_afterCreate = await snap('3-新建layer2边框后');
out.s3_rebuild = await rebuildAll('3-只建layer2再重建');
out.s3_snap = await snap('3-重建后');

// ---------- 4) 再建 layer 1 → 重建 ----------
out.s4_create1 = await createPour('GND', 1, 'probe_gnd_1', rect);
out.s4_rebuild = await rebuildAll('4-补layer1再重建');
out.s4_snap = await snap('4-重建后');

// ---------- 5) 收尾：恢复成两条 GND 边框（gnd_1/gnd_2）并重建、保存 ----------
out.s5_del = await deleteAllPours();
out.s5_create = [];
out.s5_create.push(await createPour('GND', 1, 'gnd_1', rect));
out.s5_create.push(await createPour('GND', 2, 'gnd_2', rect));
out.s5_rebuild = await rebuildAll('5-恢复后重建');
out.s5_snap = await snap('5-恢复后');
try { peelVal(await eda.pcb_Document.save()); out.saved = true; } catch (e) { out.saveErr = errStr(e); }

return out;
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default="out/boost_v3", help="已落盘的跑次目录")
    ap.add_argument("--control", action="store_true", help="对照组（两面齐全的板）")
    ap.add_argument("--tag", default=None)
    args = ap.parse_args()

    root = Path("D:/ai_work/projects/jlc-eda-agent")
    run = Path(args.run)
    if not run.is_absolute():
        run = root / run
    ej = json.loads((run / "eda_project.json").read_text(encoding="utf-8"))
    project = ej["project_uuid"]
    pcb = ej["pcb_uuid"]
    rect = (ej.get("pcb_outline") or {}).get("rect")
    if not rect:
        print("!! eda_project.json 里没有 pcb_outline.rect")
        return 2

    tag = args.tag or run.name + ("_ctl" if args.control else "")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_json = OUT_DIR / f"2026-12-18_1700_覆铜缺面_{tag}.json"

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

    print(f"== {tag} | project={project} pcb={pcb}")
    print("opened:", res.get("opened"), "| tab:", res.get("tabId"), "| saved:", res.get("saved"))
    for k in ("error", "openPcbErr", "layersErr", "saveErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")

    layers = res.get("layers") or []
    print("\n层（前 8）:")
    for l in layers[:8]:
        print("  ", json.dumps(l, ensure_ascii=False))

    def show_snap(s):
        if not s:
            return
        print(f"  [{s.get('label')}] pour={s.get('pourCount')} poured={s.get('pouredCount')}")
        for p in (s.get("pours") or []):
            print("     pour:", json.dumps({k: p.get(k) for k in
                  ("id", "layer", "net", "name", "priority", "lineWidth", "fillMethod",
                   "polyShape", "srcLen", "srcHead", "polyBBox", "lock")}, ensure_ascii=False))
        for q in (s.get("poured") or []):
            print("     poured:", json.dumps(q, ensure_ascii=False))

    print("\n=== 0) 现状 ===")
    show_snap(res.get("s0"))

    def show_rb(r, title):
        if not r:
            print(f"\n=== {title} ===\n  (none)")
            return
        print(f"\n=== {title} ===")
        print("  retLen:", r.get("retLen"), "retLayers:", r.get("retLayers"),
              "| getAllLen:", r.get("getAllLen"), "getAllLayers:", r.get("getAllLayers"),
              "| err:", r.get("err"))
        for q in (r.get("ret") or []):
            print("     ret:", json.dumps(q, ensure_ascii=False))

    show_rb(res.get("s1_rebuildAll"), "1) 新会话 rebuildAllCopperRegions")
    if res.get("s2_err"):
        print("!! s2_err:", res["s2_err"])
    else:
        s2 = res.get("s2_byLayer2") or {}
        print("\n=== 2) rebuildCopperRegionsByLayer(2) ===")
        print("  len:", s2.get("len"), "layers:", s2.get("layers"),
              "| getAll:", json.dumps(res.get("s2_getAll"), ensure_ascii=False))

    print("\n=== 3) 删净后只建 layer 2 ===")
    print("  del:", json.dumps(res.get("s3_del"), ensure_ascii=False))
    print("  create2:", json.dumps(res.get("s3_create2"), ensure_ascii=False))
    show_snap(res.get("s3_afterCreate"))
    show_rb(res.get("s3_rebuild"), "3) 只建 layer2 → 重建")
    show_snap(res.get("s3_snap"))

    print("\n=== 4) 再建 layer 1 ===")
    print("  create1:", json.dumps(res.get("s4_create1"), ensure_ascii=False))
    show_rb(res.get("s4_rebuild"), "4) 补 layer1 → 重建")
    show_snap(res.get("s4_snap"))

    print("\n=== 5) 恢复 ===")
    print("  del:", json.dumps(res.get("s5_del"), ensure_ascii=False))
    print("  create:", json.dumps(res.get("s5_create"), ensure_ascii=False))
    show_rb(res.get("s5_rebuild"), "5) 恢复后重建")
    show_snap(res.get("s5_snap"))

    print("\nJSON:", out_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

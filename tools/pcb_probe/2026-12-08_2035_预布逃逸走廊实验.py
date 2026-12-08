# -*- coding: utf-8 -*-
"""逃逸走廊实验：把 Type-C 的电源/CC 逃逸段先自己布，再交引擎（`existingPrimitiveMode: keep`）。

背景（2026-12-08 实测链）：
- r8 的 DRC 里已经没有 Slot 错误了，剩下的是 `SMD Pad to Track` 2.9mil / 5.8mil，
  即 VBUS 与 GND 的**逃逸段互相压到对方焊盘**；
- 量完焊盘真实外形才发现根因：J1 的 4 个大焊盘是 51.2×23.6（x 向长条），
  彼此只有 7.9mil 间隙，而 CC 焊盘是 11.8×51.2（y 向长条）横插在其间。
  这条走廊窄到放不下任何线，所以引擎只能贴着焊盘边缘「挤」过去。

本实验在同一块板上跑两组，排除布局差异：
- A 组：清空铜后直接路由（等于现状基线）；
- B 组：清空铜后，先给 J1 每个有网络的焊盘从其**自身中心**朝板内拉一条 60mil 逃逸段，
  再以 keep 模式路由，看引擎是否沿着预布段继续、错误是否消失。

只读结论靠 DRC 与图元回读，不改流水线代码。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "f484ee794fbc4806894fb4e3168cb63e"
PCB_UUID = "9acb238665abbac4"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

# 预布参数：逃逸段长度（mil）、电源线宽、信号线宽
STUB_LEN = 60
STUB_W_POWER = 20
STUB_W_SIG = 8

CODE = r"""
const out = { arms: {} };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 220);
const CFG = %CFG%;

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
try {
  const tabId = await eda.dmt_EditorControl.openDocument(%PCB%);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
} catch (e) { out.openPcbErr = errStr(e); }
await sleep(1500);

// ---- DRC 展平（与流水线同款口径）----
const flattenDrc = (node, acc, depth) => {
  if (!node || depth > 8) return acc;
  if (Array.isArray(node)) { for (const x of node) flattenDrc(x, acc, depth + 1); return acc; }
  if (typeof node !== 'object') return acc;
  if (node.errorObjType || node.errorType) {
    const pp = (node.explanation && node.explanation.param) || {};
    acc.push({ type: node.errorType || null, obj: node.errorObjType || null,
      obj1: node.obj1 ? (node.obj1.suffix || node.obj1.typeName || null) : null,
      obj2: node.obj2 ? (node.obj2.suffix || node.obj2.typeName || null) : null,
      minDistance: pp.minDistance || null, shouldBe: pp.shouldBe || null,
      layer: node.layer || null });
    return acc;
  }
  for (const k of Object.keys(node)) {
    if (k === 'parentId' || k === 'objs' || k === 'visible' || k === 'title' || k === 'id') continue;
    flattenDrc(node[k], acc, depth + 1);
  }
  return acc;
};
const drcOnce = async () => {
  try {
    const r = peelVal(await eda.pcb_Drc.check(false, false, true));
    if (!Array.isArray(r)) return { err: String(r) };
    const groups = r.map(g => {
      const errs = flattenDrc(g, [], 0);
      return { name: g.name, count: errs.length || ((g.list && g.list.length) ? 1 : 0), errors: errs.slice(0, 14) };
    });
    const total = groups.reduce((a, g) => a + g.count, 0);
    return { total, groups: groups.filter(g => g.count), clean: total === 0 };
  } catch (e) { return { err: errStr(e) }; }
};

// ---- 层 ----
let enabledSignal = [];
try {
  const all = peelVal(await eda.pcb_Layer.getAllLayers()) || [];
  enabledSignal = all.filter(l => l.type === 'SIGNAL' && l.layerStatus !== 0).map(l => l.id);
} catch (e) { enabledSignal = [1, 2]; }
out.enabledSignal = enabledSignal;

// ---- 清场：删走线 / 过孔 / 覆铜 ----
const reset = async () => {
  const r = { lines: 0, vias: 0, pours: 0 };
  try {
    const ids = (peelVal(await eda.pcb_PrimitiveLine.getAll()) || [])
      .map(l => l.getState_PrimitiveId()).filter(Boolean);
    if (ids.length) { peelVal(await eda.pcb_PrimitiveLine.delete(ids)); r.lines = ids.length; }
  } catch (e) { r.lineErr = errStr(e); }
  try {
    const ids = (peelVal(await eda.pcb_PrimitiveVia.getAll()) || [])
      .map(v => v.getState_PrimitiveId()).filter(Boolean);
    if (ids.length) { peelVal(await eda.pcb_PrimitiveVia.delete(ids)); r.vias = ids.length; }
  } catch (e) { r.viaErr = errStr(e); }
  try {
    const ids = peelVal(await eda.pcb_PrimitivePour.getAllPrimitiveId()) || [];
    if (ids.length) {
      peelVal(await eda.pcb_PrimitivePour.delete(ids));
      peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions());
      r.pours = ids.length;
    }
  } catch (e) { r.pourErr = errStr(e); }
  await sleep(600);
  return r;
};

// ---- 读 J1 焊盘（含外形），算逃逸段 ----
const readJ1 = async () => {
  const list = [];
  try {
    const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
    for (const c of comps) {
      let ref = null, pid = null;
      try { ref = c.getState_Designator(); } catch (e) {}
      try { pid = c.getState_PrimitiveId(); } catch (e) {}
      if (ref !== 'J1') continue;
      const pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
      for (const q of pins) {
        let net = null, x = null, y = null, shape = null;
        try { net = q.getState_Net(); } catch (e) {}
        try { x = Number(q.getState_X()); } catch (e) {}
        try { y = Number(q.getState_Y()); } catch (e) {}
        try { shape = q.getState_Pad(); } catch (e) {}
        if (!net || x == null || y == null) continue;
        list.push({ net, x, y, shape });
      }
    }
  } catch (e) { out.j1Err = errStr(e); }
  return list;
};

// 板中心：逃逸方向 = 从焊盘指向板中心（J1 在板右侧，故为 -x）
const outline = peelVal(await eda.pcb_PrimitivePolyline.getAll()) || [];
let boardCx = null;
try {
  const pts = peelVal(outline[0].getState_Polygon()).polygon || [];
  const xs = pts.filter((v, i) => i % 3 === 0 && typeof v === 'number');
  if (xs.length) boardCx = (Math.min.apply(null, xs) + Math.max.apply(null, xs)) / 2;
} catch (e) { out.outlineErr = errStr(e); }
out.boardCx = boardCx;

// ---- 路由 ----
const POWER_RE = /^(VBUS|VCC|VDD|VIN|VOUT|GND|AGND|DGND|PGND|VSS)$/i;
const routeArm = async (label, nets) => {
  const t0 = Date.now();
  const props = {
    optimization: 2,
    cornerStyle: 0,
    existingPrimitiveMode: 'keep',
    engineConfig: {
      layers: enabledSignal.map((id) => ({ id, use: 'signal' })),
      rules: { clearance: 7, padClearance: 8, viaPadGap: 8, via: { d: 23.62, h: 11.81 } },
    },
  };
  if (nets && nets.length) props.engineConfig.skipNets = nets;
  let st = null, jobId = null;
  try {
    const handle = await eda.pcb_Document.startAutoRouting(props);
    jobId = handle && handle.jobId;
    for (let i = 0; i < 600; i++) {
      await sleep(1000);
      st = peelVal(await eda.pcb_Document.getAutoJobStatus(jobId)) || null;
      const s = st && st.state;
      if (s === 'completed' || s === 'failed' || s === 'canceled') break;
    }
  } catch (e) { return { label, routeErr: errStr(e) }; }
  // 回读：线数按网络统计
  const byNet = {};
  try {
    const lines = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    for (const l of lines) {
      let net = null, w = null;
      try { net = l.getState_Net(); } catch (e) {}
      try { w = l.getState_LineWidth(); } catch (e) {}
      if (!net) continue;
      byNet[net] = byNet[net] || { segs: 0, widths: {} };
      byNet[net].segs++;
      byNet[net].widths[String(w)] = (byNet[net].widths[String(w)] || 0) + 1;
    }
  } catch (e) { out.lineReadErr = errStr(e); }
  const drcDry = await drcOnce();
  return { label, jobId, state: st && st.state, ms: Date.now() - t0,
    byNet, drcDry };
};

// 覆铜 + 复查
const pourAndDrc = async () => {
  const res = { created: 0 };
  try {
    const pts = peelVal(outline[0].getState_Polygon()).polygon || [];
    const xs = pts.filter((v, i) => i % 3 === 0 && typeof v === 'number');
    const ys = pts.filter((v, i) => i % 3 === 1 && typeof v === 'number');
    const X0 = Math.min.apply(null, xs), X1 = Math.max.apply(null, xs);
    const Y0 = Math.min.apply(null, ys), Y1 = Math.max.apply(null, ys);
    for (const ly of [1, 2]) {
      const pg = eda.pcb_MathPolygon.createPolygon([X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0]);
      const made = !!peelVal(await eda.pcb_PrimitivePour.create(
        'GND', ly, pg, 'solid', false, 'gnd_' + ly, 5, 10, false));
      if (made) res.created++;
    }
    const poured = peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || [];
    res.poured = poured.length;
  } catch (e) { res.err = errStr(e); }
  await sleep(800);
  res.drc = await drcOnce();
  return res;
};

// ================= A 组：清空后直接路由（基线）=================
out.arms.A_reset = await reset();
out.arms.A = await routeArm('A-裸引擎');
out.arms.A_pour = await pourAndDrc();

// ================= B 组：预布逃逸段 + keep =================
out.arms.B_reset = await reset();
const j1 = await readJ1();
out.arms.B_j1 = j1;
const stubs = [];
if (boardCx != null) {
  for (const p of j1) {
    const dir = (boardCx < p.x) ? -1 : 1;
    const w = POWER_RE.test(p.net) ? CFG.wPower : CFG.wSig;
    const x0 = p.x + dir * 8, y0 = p.y;
    const x1 = p.x + dir * CFG.len, y1 = p.y;
    try {
      const ln = peelVal(await eda.pcb_PrimitiveLine.create(p.net, 1, x0, y0, x1, y1, w, false));
      stubs.push({ net: p.net, pad: [p.x, p.y], seg: [x0, y0, x1, y1], w,
        id: (ln && ln.getState_PrimitiveId) ? ln.getState_PrimitiveId() : null, ok: !!ln });
    } catch (e) { stubs.push({ net: p.net, ok: false, err: errStr(e) }); }
  }
}
out.arms.B_stubs = stubs;
const drcAfterStub = await drcOnce();
out.arms.B_drcAfterStub = drcAfterStub;
out.arms.B = await routeArm('B-预布逃逸');
// 预布段是否被保留
try {
  const now = (peelVal(await eda.pcb_PrimitiveLine.getAll()) || [])
    .map(l => l.getState_PrimitiveId());
  out.arms.B_stubSurvived = stubs.filter(s => s.id && now.includes(s.id)).length;
  out.arms.B_stubTotal = stubs.filter(s => s.id).length;
} catch (e) { out.stubCheckErr = errStr(e); }
out.arms.B_pour = await pourAndDrc();

out.verdict = 'DONE';
return out;
"""

CODE = CODE.replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%PCB%", json.dumps(PCB_UUID))
CODE = CODE.replace("%CFG%", json.dumps({"len": STUB_LEN, "wPower": STUB_W_POWER, "wSig": STUB_W_SIG}))


def _summ(arm, key):
    if not arm:
        return
    print(f"  {key}: state={arm.get('state')} ms={arm.get('ms')} "
          f"err={arm.get('routeErr') or arm.get('err')}")
    d = arm.get("drcDry") or arm.get("drc") or {}
    if d:
        print(f"    DRC 总数={d.get('total')} clean={d.get('clean')} err={d.get('err')}")
        for g in d.get("groups") or []:
            print(f"      [{g['count']}] {g['name']}")
            for e in (g.get("errors") or [])[:6]:
                print(f"         {e.get('obj')} | {e.get('obj1')} ↔ {e.get('obj2')} "
                      f"| min={e.get('minDistance')} need={e.get('shouldBe')} | {e.get('layer')}")
    bn = arm.get("byNet") or {}
    if bn:
        print("    布线网络: " + ", ".join(
            f"{k}×{v['segs']}@{list(v['widths'])}" for k, v in sorted(bn.items())))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=1800)
    finally:
        b.close_session(sid)

    (OUT_DIR / "escape_experiment.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("verdict:", res.get("verdict"), "boardCx:", res.get("boardCx"))
    for k in ["error", "openPcbErr", "j1Err", "outlineErr", "lineReadErr", "stubCheckErr"]:
        if res.get(k):
            print(f"!! {k}: {res[k]}")
    arms = res.get("arms") or {}
    print("\n=== A 组：清空后直接交引擎 ===")
    print("  reset:", json.dumps(arms.get("A_reset"), ensure_ascii=False))
    _summ(arms.get("A"), "A")
    pd = (arms.get("A_pour") or {}).get("drc") or {}
    print(f"  覆铜后 DRC: total={pd.get('total')} clean={pd.get('clean')}")
    for g in pd.get("groups") or []:
        print(f"    [{g['count']}] {g['name']}")

    print("\n=== B 组：预布逃逸段 + keep ===")
    print("  reset:", json.dumps(arms.get("B_reset"), ensure_ascii=False))
    for s in arms.get("B_stubs") or []:
        print(f"  stub {s.get('net')}: {s.get('seg')} w={s.get('w')} ok={s.get('ok')} "
              f"id={s.get('id')} {s.get('err') or ''}")
    ds = arms.get("B_drcAfterStub") or {}
    print(f"  预布后 DRC（未路由）: total={ds.get('total')} clean={ds.get('clean')}")
    for g in ds.get("groups") or []:
        print(f"    [{g['count']}] {g['name']}")
        for e in (g.get("errors") or [])[:6]:
            print(f"       {e.get('obj')} | {e.get('obj1')} ↔ {e.get('obj2')} "
                  f"| min={e.get('minDistance')} need={e.get('shouldBe')}")
    _summ(arms.get("B"), "B")
    print(f"  预布段存活: {arms.get('B_stubSurvived')}/{arms.get('B_stubTotal')}")
    pd = (arms.get("B_pour") or {}).get("drc") or {}
    print(f"  覆铜后 DRC: total={pd.get('total')} clean={pd.get('clean')}")
    for g in pd.get("groups") or []:
        print(f"    [{g['count']}] {g['name']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

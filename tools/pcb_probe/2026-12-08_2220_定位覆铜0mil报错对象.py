# -*- coding: utf-8 -*-
"""覆铜 0mil 报错的真凶是谁：把「Copper Region(Filled) to Via/Hole」四个点挖开看。

为什么查这个（2026-12-08 c1 批次五连跑）：
1 次覆铜成功、4 次覆铜被回滚。4 次里 DRC 都报同一签名：
    Copper Region(Filled) to Via  0mil >= 10mil   obj1=(GND): e1e0  obj2='-'
    Copper Region(Filled) to Hole 0mil >= 10mil   obj1=(GND): e1e0  obj2='-'
而且恒为「在 0.1mm × 0.1mm 正方形四角上的 4 个点」，定位随布局平移（说明绑在某个元件上）。
上一轮猜的是「4 个无网络过孔叠在一处」，但 purgeNetlessVias 五连跑 found=0 —— 猜测不成立。
所以这次不猜，直接在报错坐标周围把图元全倒出来：过孔有几个、有没有网络、孔径多少，
洞（Hole）挂在哪里，覆铜区域在这些点上取到什么几何。

同时顺手验证两件事：
· 覆铜 create 的第 7/8 个参数（现用 5, 10）到底是优先级还是间距，换值能不能让 DRC 认账；
· 板上有几个 Poured 区域、它们的层与网络。

会改板：只加/删覆铜边框，不动走线与焊盘。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "7bbfdb564d46436e846630ea21556421"   # c1_4：覆铜态 10 错、回滚后 4 错
PCB_UUID = "4413251cbdfc72c8"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, dflt) => { try { const v = fn(); return (v === undefined ? dflt : v); } catch (e) { return dflt; } };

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
await sleep(1500);

// 0) 有哪些和过孔/洞/覆铜相关的 API —— 上一轮只知道 PrimitiveVia，洞完全没查过
out.api = Object.keys(eda).filter(k => /via|pour|hole|drill|region|poured/i.test(k)).sort();

// 1) 过孔全量（网络是关键判据）
out.vias = [];
try {
  const list = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
  for (const v of list) {
    out.vias.push({
      id: safe(() => v.getState_PrimitiveId(), null),
      net: safe(() => v.getState_Net(), null),
      x: safe(() => v.getState_X(), null),
      y: safe(() => v.getState_Y(), null),
      layers: safe(() => v.getState_Layers(), null),
      d: safe(() => v.getState_ViaDiameter(), null),
      hole: safe(() => v.getState_ViaHoleDiameter(), null),
      raw: Object.keys(v).slice(0, 40),
    });
  }
} catch (e) { out.viaErr = errStr(e); }

// 2) 焊盘：把带洞的挑出来（洞的坐标/D 码是 Hole 报错的另一半）
out.padsWithHole = [];
try {
  const list = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  out.padTotal = list.length;
  for (const p of list) {
    const h = safe(() => p.getState_Hole(), null);
    if (!h) continue;
    out.padsWithHole.push({
      id: safe(() => p.getState_PrimitiveId(), null),
      pad: safe(() => p.getState_PadNumber(), null),
      net: safe(() => p.getState_Net(), null),
      x: safe(() => p.getState_X(), null),
      y: safe(() => p.getState_Y(), null),
      hole: h,
    });
  }
} catch (e) { out.padErr = errStr(e); }

// 3) 覆铜前先看一眼板框（pour 的边框要跟它一致，M=100 与主流程相同）
let rect = null;
try {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  const xs = pads.map(p => p.x).filter(v => typeof v === 'number');
  const ys = pads.map(p => p.y).filter(v => typeof v === 'number');
  if (xs.length) rect = [Math.min.apply(null, xs) - 100, Math.min.apply(null, ys) - 100,
                          Math.max.apply(null, xs) + 100, Math.max.apply(null, ys) + 100];
} catch (e) { out.rectErr = errStr(e); }
out.rect = rect;

// 4) 覆铜（与主流程同参），灌铜后再查 DRC
const pourLayers = async (clearArg, spacingArg) => {
  const rep = { args: [clearArg, spacingArg], regions: [], poured: 0 };
  try {
    const ids = peelVal(await eda.pcb_PrimitivePour.getAllPrimitiveId()) || [];
    if (ids.length) { peelVal(await eda.pcb_PrimitivePour.delete(ids)); await sleep(400); }
  } catch (e) { rep.preCleanErr = errStr(e); }
  for (const ly of [1, 2]) {
    try {
      const [X0, Y0, X1, Y1] = rect;
      const pg = eda.pcb_MathPolygon.createPolygon([X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0]);
      const made = !!peelVal(await eda.pcb_PrimitivePour.create(
        'GND', ly, pg, 'solid', false, 'gnd_' + ly, clearArg, spacingArg, false));
      rep.regions.push({ layer: ly, created: made });
    } catch (e) { rep.regions.push({ layer: ly, err: errStr(e) }); }
  }
  try {
    const poured = peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || [];
    rep.poured = poured.length;
  } catch (e) { rep.rebuildErr = errStr(e); }
  try { rep.drc = peelVal(await eda.pcb_Drc.check(false, false, true)); }
  catch (e) { rep.drcErr = errStr(e); }
  return rep;
};

// 5) 报错点周围把图元倒出来：过孔/焊盘/覆铜区域顶点，半径 rad（mil）
const near = (drc, rad) => {
  const hits = [];
  for (const g of (Array.isArray(drc) ? drc : [])) {
    for (const e of (g.errors || [])) {
      if (String(e.obj || '').indexOf('Copper Region') < 0) continue;
      const px = e.pos ? e.pos.x : null, py = e.pos ? e.pos.y : null;
      if (px === null) continue;
      const vics = (out.vias || []).filter(v =>
        Math.abs(v.x - px) <= rad && Math.abs(v.y - py) <= rad);
      const pads = (out.padsWithHole || []).filter(p =>
        Math.abs(p.x - px) <= rad && Math.abs(p.y - py) <= rad);
      hits.push({ obj: e.obj, pos: e.pos, minDistance: e.minDistance, shouldBe: e.shouldBe,
        layer: e.layer, obj1: e.obj1, obj2: e.obj2,
        vias: vics.map(v => ({ id: v.id, net: v.net, d: v.d, hole: v.hole,
          dx: +(v.x - px).toFixed(3), dy: +(v.y - py).toFixed(3), layers: v.layers })),
        pads: pads.map(p => ({ pad: p.pad, net: p.net, hole: p.hole,
          dx: +(p.x - px).toFixed(3), dy: +(p.y - py).toFixed(3) })) });
    }
  }
  return hits;
};

out.exp = [];
// 5a) 现行参数（5, 10）：复现问题
let r1 = await pourLayers(5, 10);
r1.nearby = near(r1.drc, 20);
out.exp.push(r1);
// 5b) 把间距参数顶到 12（DRC 要求 >=10mil，留 2mil 余量）
let r2 = await pourLayers(5, 12);
r2.nearby = near(r2.drc, 20);
out.exp.push(r2);
// 5c) 间距 20：如果 10→12 无效、20 有效，说明这个参数确实是避让间距
let r3 = await pourLayers(5, 20);
r3.nearby = near(r3.drc, 20);
out.exp.push(r3);

// 6) 灌铜结果（Poured）到底有几个、挂哪层
out.poured = [];
try {
  const list = peelVal(await eda.pcb_PrimitivePoured.getAll()) || [];
  for (const p of list) {
    out.poured.push({ id: safe(() => p.getState_PrimitiveId(), null),
      net: safe(() => p.getState_Net(), null),
      layer: safe(() => p.getState_Layer(), null) });
  }
} catch (e) { out.pouredErr = errStr(e); }

return out;
"""


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    code = CODE.replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%PCB%", json.dumps(PCB_UUID))
    try:
        res = b.invoke(sid, code, timeout=900)
    finally:
        b.close_session(sid)

    p = OUT_DIR / "2026-12-08_2220_pour_via_who.json"
    p.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"))
    for k in ("error", "openPcbErr", "viaErr", "padErr", "rectErr", "pouredErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")
    print("\nAPI:", ", ".join(res.get("api") or []))
    print("rect:", res.get("rect"))
    vias = res.get("vias") or []
    print(f"\n过孔 {len(vias)} 个；无网络 {sum(1 for v in vias if not v.get('net'))}")
    for v in vias[:40]:
        print(f"  {v.get('id')} net={str(v.get('net')):<8} ({v.get('x')}, {v.get('y')}) "
              f"d={v.get('d')} hole={v.get('hole')} layers={v.get('layers')}")
    print(f"\n焊盘 {res.get('padTotal')} 个，带洞 {len(res.get('padsWithHole') or [])} 个")
    for p2 in (res.get("padsWithHole") or [])[:20]:
        print(f"  {p2.get('id')} pad={p2.get('pad')} net={p2.get('net')} "
              f"({p2.get('x')}, {p2.get('y')}) hole={p2.get('hole')}")

    for i, e in enumerate(res.get("exp") or []):
        print(f"\n=== 实验{i} args={e.get('args')} poured={e.get('poured')} ===")
        for k in ("preCleanErr", "rebuildErr", "drcErr"):
            if e.get(k):
                print(f"  !! {k}: {e[k]}")
        groups = e.get("drc") or []
        total = sum((g.get("count") or 0) for g in groups)
        print(f"  DRC 合计 {total}：", {g.get("name"): g.get("count") for g in groups})
        for h in (e.get("nearby") or [])[:8]:
            print(f"  · {h.get('obj')} {h.get('minDistance')} >= {h.get('shouldBe')} "
                  f"@ {h.get('pos')} layer={h.get('layer')}")
            for v in h.get("vias") or []:
                print(f"      via {v.get('id')} net={v.get('net')} d={v.get('d')} "
                      f"hole={v.get('hole')} dxy=({v.get('dx')},{v.get('dy')}) layers={v.get('layers')}")
            for pd in h.get("pads") or []:
                print(f"      pad {pd.get('pad')} net={pd.get('net')} "
                      f"dxy=({pd.get('dx')},{pd.get('dy')}) hole={pd.get('hole')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

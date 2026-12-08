# -*- coding: utf-8 -*-
"""那 8 条 0mil 到底指向几个过孔：是"4 个叠在一起"还是"4 个分散的"？

背景：`e1_1` 这轮板上 9 个过孔**全部有网络**（无网络过孔 0 个），覆铜后照样报 8 条
`Copper Region(Filled) to Via/Hole 0mil >= 10mil`，位置恒为边长 0.1mm 的正方形四角。
清孔修不了（没得清），重灌也修不了。那问题就在这 9 个有网络的过孔本身。

要回答一件事：**这 4 个报错点是不是同一个位置上的 4 个过孔（叠孔）**。
是 → 修法是"去重叠孔"，而且叠孔本身是制造缺陷（4 个钻头打在一个点上），必须修；
不是 → 修法是别的东西。

只读，不改板。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "7e2c834b86604dde96ae24bed3d4abbb"
PCB_UUID = "813b3ee132e541f6"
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

// 1) 过孔全量 + 两两间距：找叠孔
out.vias = [];
const pts = [];
try {
  const list = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
  for (const v of list) {
    const it = { id: safe(() => v.getState_PrimitiveId(), null),
      net: safe(() => v.getState_Net(), null),
      x: safe(() => v.getState_X(), null),
      y: safe(() => v.getState_Y(), null) };
    out.vias.push(it);
    if (typeof it.x === 'number' && typeof it.y === 'number') pts.push(it);
  }
} catch (e) { out.viaErr = errStr(e); }

out.overlaps = [];
for (let i = 0; i < pts.length; i++) {
  for (let j = i + 1; j < pts.length; j++) {
    const dx = pts[i].x - pts[j].x, dy = pts[i].y - pts[j].y;
    const d = Math.sqrt(dx * dx + dy * dy);
    if (d < 30) {   // 30mil 内算"挨在一起"，过孔外径 23.6mil
      out.overlaps.push({ a: pts[i].id, b: pts[j].id, distMil: +d.toFixed(3),
        netA: pts[i].net, netB: pts[j].net,
        x: pts[i].x, y: pts[i].y });
    }
  }
}

// 2) 挨在一起的过孔都是什么网络/是不是同一网络
out.overlapNets = {};
for (const o of out.overlaps) {
  const k = String(o.netA) + '/' + String(o.netB);
  out.overlapNets[k] = (out.overlapNets[k] || 0) + 1;
}

// 3) 现查一次 DRC，把 obj2 的 id 与上面的过孔对上号
try {
  const d = peelVal(await eda.pcb_Drc.check(false, false, true)) || [];
  out.drcObjs = [];
  const walk = (o) => {
    if (!o || typeof o !== 'object') return;
    if (o.errData && o.errData.obj2) {
      out.drcObjs.push({ type: o.errorObjType, obj1: o.errData.obj1, obj2: o.errData.obj2,
        obj2Type: o.errData.obj2Type, minDistance: o.errData.minDistance,
        pos: o.errData.position, layers: o.errData.layerIds });
    }
    for (const k in o) if (typeof o[k] === 'object') walk(o[k]);
  };
  walk(d);
} catch (e) { out.drcErr = errStr(e); }

// 4) 过孔图元有哪些可读属性（找孔径用）
try {
  const list = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
  if (list.length) out.viaProps = Object.keys(list[0]).filter(k => /state|State/.test(k)).slice(0, 40);
} catch (e) {}

return out;
"""


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    code = CODE.replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%PCB%", json.dumps(PCB_UUID))
    try:
        res = b.invoke(sid, code, timeout=600)
    finally:
        b.close_session(sid)

    (OUT_DIR / "2026-12-08_2158_叠孔调查.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"))
    for k in ("error", "openPcbErr", "viaErr", "drcErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")

    vias = res.get("vias") or []
    print(f"\n过孔 {len(vias)} 个")
    for v in vias:
        print(f"  {v.get('id')} net={str(v.get('net')):<8} ({v.get('x')}, {v.get('y')})")
    print("\n=== 30mil 内的过孔对 ===")
    for o in res.get("overlaps") or []:
        print(f"  {o['a']} ↔ {o['b']}  {o['distMil']}mil  net={o['netA']}/{o['netB']}  @({o['x']}, {o['y']})")
    if not (res.get("overlaps") or []):
        print("  （没有挨在一起的过孔）")
    print("\n按网络组合统计:", res.get("overlapNets"))
    print("\n=== DRC obj2 ===")
    seen = set()
    for o in res.get("drcObjs") or []:
        key = (o.get("obj2"), o.get("type"))
        if key in seen:
            continue
        seen.add(key)
        hit = [v for v in vias if v.get("id") == o.get("obj2")]
        print(f"  {o.get('type')} obj2={o.get('obj2')}({o.get('obj2Type')}) "
              f"min={o.get('minDistance')} pos={o.get('pos')} layers={o.get('layers')} "
              f"→ 板上的过孔: {hit}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

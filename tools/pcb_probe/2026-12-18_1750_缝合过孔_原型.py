# -*- coding: utf-8 -*-
"""缝合过孔原型：在 boost_v3 成品板上找一个净空最大的点，打 1 个 GND 通孔，看底铜会不会灌出来、DRC 会不会变脏。

根因（2026-12-18 17:20 探针）：
  · v3 底铜没有任何 GND 连接（18 个焊盘全在顶层；5 个过孔全是 FB/VOUT；底层 4 段走线是 FB/VOUT）；
  · 底铜 GND 边框 `preserveSilos=false` → 整片是孤岛 → 被删光 → rebuild 返回 0；
  · `preserveSilos=true` → 能灌出 1 块（整片浮铜，不是地）；对照 v5 有 2 个 GND 过孔、底层有 GND 走线 → 正常灌出。

所以修法是：覆铜前如果某目标铜层没有任何 GND 连接点，打一个 GND 缝合过孔把顶层 GND 引到底层。
本探针只验证"这么打行不行"：找点 → 打孔 → 重灌 → DRC → 删孔复原。

用法：
    python tools/pcb_probe/2026-12-18_1750_缝合过孔_原型.py --run out/boost_v3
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

const VIA_D = 23.62, VIA_H = 11.81, VIA_R = VIA_D / 2;
const EDGE_MARGIN = 30;     // 孔心到板边的下限（再减去 viaR）
const MIN_EDGE_CLEAR = 20;  // 铜边到任何障碍的最小净空要求
const STEP = 5;

const edgeBoxOf = (p) => {
  let x = null, y = null, rot = 0, raw = null;
  try { x = (typeof p.x === 'number') ? p.x : p.getState_X(); } catch (e) {}
  try { y = (typeof p.y === 'number') ? p.y : p.getState_Y(); } catch (e) {}
  if (typeof x !== 'number' || typeof y !== 'number') return null;
  try { rot = Number(p.getState_Rotation()) || 0; } catch (e) {}
  try { raw = p.getState_Pad(); } catch (e) {}
  let w = 0, h = 0;
  if (Array.isArray(raw)) {
    w = Number(raw[1]) || 0;
    h = (raw.length > 2 ? Number(raw[2]) : 0) || w;
  } else if (typeof raw === 'number') { w = h = raw; }
  const a = (rot * Math.PI) / 180;
  const hw = (Math.abs(Math.cos(a)) * w + Math.abs(Math.sin(a)) * h) / 2;
  const hh = (Math.abs(Math.sin(a)) * w + Math.abs(Math.cos(a)) * h) / 2;
  return [x - hw, y - hh, x + hw, y + hh];
};
const boxGap = (b, x, y) => Math.hypot(Math.max(b[0] - x, 0, x - b[2]), Math.max(b[1] - y, 0, y - b[3]));
const segPtDist = (ax, ay, bx, by, px, py) => {
  const vx = bx - ax, vy = by - ay;
  const L2 = vx * vx + vy * vy;
  let t = L2 > 0 ? ((px - ax) * vx + (py - ay) * vy) / L2 : 0;
  t = Math.max(0, Math.min(1, t));
  return Math.hypot(px - (ax + t * vx), py - (ay + t * vy));
};
const drcSummary = (d) => {
  const g = {}; let total = 0;
  const walk = (o) => {
    if (!o || typeof o !== 'object') return;
    if (o.errorObjType) {
      total++;
      const k = String(o.errorObjType);
      g[k] = g[k] || { count: 0, objs: [] };
      g[k].count++;
      const ed = o.errData || {};
      if (g[k].objs.length < 6) g[k].objs.push({ obj2: ed.obj2, obj2Type: ed.obj2Type,
        min: ed.minDistance, should: ed.clearance, pos: ed.position });
    }
    for (const kk in o) if (typeof o[kk] === 'object') walk(o[kk]);
  };
  walk(d);
  return { total, groups: g };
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
const [X0, Y0, X1, Y1] = rect;
out.rect = rect;

// ---------- 1) 收障碍 ----------
const pads = [], segs = [], vias = [];
try {
  for (const p of (peelVal(await eda.pcb_PrimitivePad.getAll()) || [])) {
    const b = edgeBoxOf(p);
    if (b) pads.push({ box: b, net: (function () { try { return p.getState_Net(); } catch (e) { return null; } })() });
  }
} catch (e) { out.padErr = errStr(e); }
try {
  for (const l of (peelVal(await eda.pcb_PrimitiveLine.getAll()) || [])) {
    try {
      segs.push({ x1: l.getState_StartX(), y1: l.getState_StartY(),
        x2: l.getState_EndX(), y2: l.getState_EndY(),
        w: Number(l.getState_LineWidth()) || 0, net: l.getState_Net() });
    } catch (e) {}
  }
} catch (e) { out.lineErr = errStr(e); }
try {
  for (const v of (peelVal(await eda.pcb_PrimitiveVia.getAll()) || [])) {
    try {
      vias.push({ x: Number(v.getState_X()), y: Number(v.getState_Y()),
        d: Number(v.getState_Diameter()) || VIA_D, net: v.getState_Net() });
    } catch (e) {}
  }
} catch (e) { out.viaErr = errStr(e); }
out.obstacles = { pads: pads.length, segs: segs.length, vias: vias.length };

// ---------- 2) 网格找净空最大的点 ----------
const clearAt = (x, y) => {
  let d = Math.min(x - X0, X1 - x, y - Y0, Y1 - y) - VIA_R;     // 到板边
  for (const p of pads) d = Math.min(d, boxGap(p.box, x, y) - VIA_R);
  for (const s of segs) d = Math.min(d, segPtDist(s.x1, s.y1, s.x2, s.y2, x, y) - s.w / 2 - VIA_R);
  for (const v of vias) d = Math.min(d, Math.hypot(x - v.x, y - v.y) - v.d / 2 - VIA_R);
  return d;
};
const cands = [];
const gx0 = X0 + EDGE_MARGIN, gx1 = X1 - EDGE_MARGIN;
const gy0 = Y0 + EDGE_MARGIN, gy1 = Y1 - EDGE_MARGIN;
for (let x = gx0; x <= gx1; x += STEP) {
  for (let y = gy0; y <= gy1; y += STEP) {
    cands.push({ x: +x.toFixed(2), y: +y.toFixed(2), clear: clearAt(x, y) });
  }
}
cands.sort((a, b) => b.clear - a.clear);
out.scanned = cands.length;
out.bestClear = cands.length ? +cands[0].clear.toFixed(2) : null;
// 取前几个彼此相距 >= 60mil 的点，方便看这个板有多空
const top = [];
for (const c of cands) {
  if (top.length >= 5) break;
  if (top.every(t => Math.hypot(t.x - c.x, t.y - c.y) >= 60)) top.push({ x: c.x, y: c.y, clear: +c.clear.toFixed(2) });
}
out.topSpots = top;
if (!top.length || top[0].clear < MIN_EDGE_CLEAR) {
  out.anchor = { placed: false, why: 'no room', bestClear: out.bestClear };
  return out;
}

// ---------- 3) 打孔 ----------
const spot = top[0];
out.anchor = { placed: false, spot };
let viaObj = null, viaId = null;
try {
  viaObj = peelVal(await eda.pcb_PrimitiveVia.create('GND', spot.x, spot.y, VIA_H, VIA_D));
  viaId = viaObj && viaObj.getState_PrimitiveId ? viaObj.getState_PrimitiveId() : null;
  out.anchor.placed = !!viaObj;
  out.anchor.id = viaId;
  await sleep(500);
} catch (e) { out.anchor.err = errStr(e); }

// ---------- 4) 重灌（现有两条 GND 边框 silos=false） ----------
const rebuild = async (tag) => {
  const r = { tag };
  try {
    const rb = peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || [];
    await sleep(400);
    r.len = rb.length;
    r.layers = rb.map(q => { try { return q.getState_Layer(); } catch (e) { return 'err'; } });
    r.fills = rb.map(q => { try { const f = q.getState_PourFills(); return Array.isArray(f) ? f.length : null; } catch (e) { return null; } });
  } catch (e) { r.err = errStr(e); }
  return r;
};
out.pourWithVia = await rebuild('强灌（带缝合孔）');

// ---------- 5) DRC ----------
try {
  const d = peelVal(await eda.pcb_Drc.check(false, false, true)) || [];
  out.drcWithVia = drcSummary(d);
} catch (e) { out.drcErr = errStr(e); }

// ---------- 6) 复原：删孔、重灌、保存 ----------
try {
  if (viaId) peelVal(await eda.pcb_PrimitiveVia.delete([viaId]));
  await sleep(400);
  out.pourRestored = await rebuild('复原（删缝合孔）');
  peelVal(await eda.pcb_Document.save());
  out.saved = true;
} catch (e) { out.restoreErr = errStr(e); }

return out;
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default="out/boost_v3")
    args = ap.parse_args()
    root = Path("D:/ai_work/projects/jlc-eda-agent")
    run = Path(args.run)
    if not run.is_absolute():
        run = root / run
    ej = json.loads((run / "eda_project.json").read_text(encoding="utf-8"))
    project, pcb = ej["project_uuid"], ej["pcb_uuid"]
    rect = (ej.get("pcb_outline") or {}).get("rect")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_json = OUT_DIR / f"2026-12-18_1750_缝合过孔_{run.name}.json"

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

    print(f"== {run.name} opened={res.get('opened')} saved={res.get('saved')}")
    for k in ("error", "openPcbErr", "padErr", "lineErr", "viaErr", "drcErr", "restoreErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")
    print("obstacles:", json.dumps(res.get("obstacles"), ensure_ascii=False))
    print("scanned:", res.get("scanned"), "bestClear:", res.get("bestClear"))
    print("topSpots:")
    for s in (res.get("topSpots") or []):
        print("   ", json.dumps(s, ensure_ascii=False))
    print("anchor:", json.dumps(res.get("anchor"), ensure_ascii=False))
    print("pourWithVia:", json.dumps(res.get("pourWithVia"), ensure_ascii=False))
    d = res.get("drcWithVia") or {}
    print("drcWithVia total:", d.get("total"))
    for k, v in (d.get("groups") or {}).items():
        print("   ", k, "x", v.get("count"), json.dumps((v.get("objs") or [])[:3], ensure_ascii=False))
    print("pourRestored:", json.dumps(res.get("pourRestored"), ensure_ascii=False))
    print("JSON:", out_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

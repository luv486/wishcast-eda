# -*- coding: utf-8 -*-
"""重开 555 板的 PCB，量出 J1 每个焊盘的**真实外形**与定位孔几何。

为什么必须量：前一轮（r8）只用焊盘中心算过一遍，得出「VBUS 中心到孔心 19.7mil，
合规需 28.6mil，直出不可能」。但「直出不可能」只说明直线不行，能不能靠 45 度让开，
取决于焊盘**本体**的长短与宽窄（焊盘自己占掉多少走廊）。中心坐标给不出这个答案，
所以这一发只做测量，不做决策。

要拿到的四样：
1. 每个焊盘：位号 / 焊盘号 / 网络 / 中心 / 层 / 外形（getState_Pad 返回 [形状, w, h, ...]）；
2. 无网络焊盘（定位槽焊盘、外壳脚）也要——它们的中心正是本轮板框 bbox 的来源；
3. 每个焊盘的钻孔（getState_Hole），用来和「封装源码读出的 2 个 r=11.811 圆孔」互校；
4. 板框 Polyline 的点列（层 11），确认板边到底在哪一侧。

只读，不改板。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "f484ee794fbc4806894fb4e3168cb63e"
PCB_UUID = "9acb238665abbac4"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);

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

// ---- 1) 焊盘：按元件遍历，含无网络焊盘 ----
const pads = [];
try {
  const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
  for (const c of comps) {
    let ref = null, pid = null;
    try { ref = c.getState_Designator(); } catch (e) {}
    try { pid = c.getState_PrimitiveId(); } catch (e) {}
    let pins = [];
    try { pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || []; } catch (e) { continue; }
    for (const q of pins) {
      const rec = { ref: ref };
      try { rec.num = String(q.getState_PadNumber()); } catch (e) {}
      try { rec.net = q.getState_Net() || null; } catch (e) {}
      try { rec.x = +Number(q.getState_X()).toFixed(2); } catch (e) {}
      try { rec.y = +Number(q.getState_Y()).toFixed(2); } catch (e) {}
      try { rec.layer = q.getState_Layer(); } catch (e) {}
      try { rec.shape = q.getState_Pad(); } catch (e) {}
      try { rec.hole = q.getState_Hole(); } catch (e) {}
      pads.push(rec);
    }
  }
} catch (e) { out.padsErr = errStr(e); }
out.pads = pads;

// ---- 2) 板框：层 11 的 Polyline 点列 ----
const outlines = [];
try {
  const polys = peelVal(await eda.pcb_PrimitivePolyline.getAll()) || [];
  for (const pl of polys) {
    let layer = null;
    try { layer = pl.getState_Layer(); } catch (e) {}
    let pts = null;
    try { pts = peelVal(pl.getState_Polygon && pl.getState_Polygon()); } catch (e) {}
    if (!pts) { try { pts = pl.getState_Polygon(); } catch (e) {} }
    // 只关心板框层（BOARD_OUTLINE = 11）
    if (layer === 11 || (typeof layer === 'number' && layer >= 11 && layer <= 11)) {
      outlines.push({ layer, pts });
    }
  }
} catch (e) { out.outlineErr = errStr(e); }
out.outlines = outlines;

// ---- 3) 现成走线/过孔数量（判断板子当前状态）----
try {
  out.trackCount = (peelVal(await eda.pcb_PrimitiveLine.getAll()) || []).length;
} catch (e) { out.trackErr = errStr(e); }
try {
  out.viaCount = (peelVal(await eda.pcb_PrimitiveVia.getAll()) || []).length;
} catch (e) { out.viaErr = errStr(e); }

out.verdict = 'MEASURED';
return out;
"""

CODE = CODE.replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%PCB%", json.dumps(PCB_UUID))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=600)
    finally:
        b.close_session(sid)

    (OUT_DIR / "j1_geometry.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("verdict:", res.get("verdict"))
    for k in ["error", "openPcbErr", "padsErr", "outlineErr", "trackErr", "viaErr"]:
        if res.get(k):
            print(f"!! {k}: {res[k]}")
    pads = res.get("pads") or []
    print(f"焊盘总数 {len(pads)}；无网络 {sum(1 for p in pads if not p.get('net'))}")
    print("\n=== J1 ===")
    for p in pads:
        if p.get("ref") != "J1":
            continue
        print(f"  {str(p.get('num')):>7} net={str(p.get('net')):<6} "
              f"({p.get('x')}, {p.get('y')}) L{p.get('layer')} "
              f"shape={json.dumps(p.get('shape'), ensure_ascii=False)} "
              f"hole={json.dumps(p.get('hole'), ensure_ascii=False)}")
    print("\n=== 无网络焊盘（定位槽/外壳脚）===")
    for p in pads:
        if not p.get("net"):
            print(f"  {p.get('ref')}.{p.get('num')} ({p.get('x')}, {p.get('y')}) "
                  f"L{p.get('layer')} shape={json.dumps(p.get('shape'), ensure_ascii=False)} "
                  f"hole={json.dumps(p.get('hole'), ensure_ascii=False)}")
    print("\n=== 板框 ===")
    for o in res.get("outlines") or []:
        print(f"  layer={o.get('layer')} pts={json.dumps(o.get('pts'), ensure_ascii=False)[:300]}")
    print(f"\n走线 {res.get('trackCount')} 条，过孔 {res.get('viaCount')} 个")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""板框压焊盘：到底是我们画的框位置错了，还是 DRC 认的框不是我们画的？

现象（k2_buck_sensor，2026-12-09）：
    Board Outline to SMD Pad | e2  ->  (SW): L1_1   0mil >= 11.8mil
    Board Outline to SMD Pad | e2  -> (VOUT): L1_2   0mil >= 11.8mil

而板框是「焊盘中心 bbox + 100mil 外扩」画出来的，理论上焊盘离框边至少 2.54mm。
两个候选原因，必须分开：
  A. 框画错位置：clearOutlines 没删干净（旧框残留），或本轮重画失败被静默忽略；
  B. 框的层不对：我们用 layer 11 画 polyline，而 DRC 认的 Board Outline 是另一个对象，
     于是两块框一部分重合、一部分互相穿。

本探针只读不改：
  1. 列出所有 polyline（layer / bbox / id），并与 DRC 报的 obj1 id 对照；
  2. 列出 L1 全部焊盘：p.x vs getState_X()、getState_Pad()、getState_Rotation()；
  3. 用「焊盘中心 bbox + 100mil」重算一次，看与现有框差多少、哪个焊盘越界。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "d385a28c600e43f699e68d27aaf9840f"   # k2_buck_sensor（唯一还报这条错的板）
PCB_UUID = "bb8a33943cd5938b"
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
await sleep(1500);

// ---- 1) 所有 polyline：层、bbox、id ----
out.polylines = [];
try {
  const list = peelVal(await eda.pcb_PrimitivePolyline.getAll()) || [];
  for (const p of list) {
    const rec = { id: safe(() => p.getState_PrimitiveId(), null), layer: safe(() => p.getState_Layer(), null) };
    const bb = safe(() => p.getBBox(), null);
    rec.bbox = bb ? peelVal(bb) : null;
    out.polylines.push(rec);
  }
} catch (e) { out.polyErr = errStr(e); }
out.polyCount = out.polylines.length;

// ---- 2) 层清单：看 11 到底叫什么 ----
out.layers = [];
try {
  const ls = peelVal(await eda.pcb_Layer.getAllLayers()) || [];
  for (const L of ls) {
    const id = safe(() => L.getState_Id(), safe(() => L.id, null));
    const name = safe(() => L.getState_Name(), safe(() => L.name, null));
    const type = safe(() => L.getState_Type(), safe(() => L.type, null));
    if (id == null) continue;
    if ([11, 1, 2, 10, 12, 13].indexOf(Number(id)) >= 0 || /outline|board/i.test(String(name)))
      out.layers.push({ id, name, type });
  }
} catch (e) { out.layerErr = errStr(e); }

// ---- 3) L1 全部焊盘：p.x vs getState_X，尺寸与旋转 ----
out.L1pads = [];
try {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  // 先找 L1 的元件图元 id，再筛它名下的焊盘（焊盘 suffix 形如 (SW): L1_1）
  for (const p of pads) {
    let desig = safe(() => p.getState_Designator(), null);      // 可能是 L1
    let name = safe(() => p.getState_Name(), null);
    let num = safe(() => p.getState_PinNumber(), null);
    // 不同版本字段差异大：用 bbox 反查更稳，这里先把可疑字段全打出来
    const rec = {
      id: safe(() => p.getState_PrimitiveId(), null),
      desig: desig, name: name, pin: num,
      px: safe(() => p.x, null), py: safe(() => p.y, null),
      sx: safe(() => p.getState_X(), null), sy: safe(() => p.getState_Y(), null),
      pad: safe(() => p.getState_Pad(), null),
      rot: safe(() => p.getState_Rotation(), null),
      net: safe(() => p.getState_Net(), null),
    };
    const bb = safe(() => p.getBBox(), null);
    rec.bbox = bb ? peelVal(bb) : null;
    out.L1pads.push(rec);
  }
} catch (e) { out.padErr = errStr(e); }
out.padTotal = out.L1pads.length;

// ---- 4) 用主流程同口径重算一次框（焊盘中心 bbox + 100mil）----
try {
  const xs = [], ys = [];
  for (const r of out.L1pads) { if (typeof r.px === 'number') { xs.push(r.px); ys.push(r.py); } }
  if (xs.length) {
    out.bboxFromP = { x0: Math.min.apply(null, xs), y0: Math.min.apply(null, ys),
                      x1: Math.max.apply(null, xs), y1: Math.max.apply(null, ys) };
    out.frameFromP = [out.bboxFromP.x0 - 100, out.bboxFromP.y0 - 100,
                      out.bboxFromP.x1 + 100, out.bboxFromP.y1 + 100];
  }
  // 再用真实 bbox 算一次（含旋转后的实际外形）
  const bx = [], by = [];
  for (const r of out.L1pads) {
    const b = r.bbox;
    if (b && typeof b.x0 === 'number') { bx.push(b.x0, b.x1); by.push(b.y0, b.y1); }
  }
  if (bx.length) {
    out.bboxFromBBox = { x0: Math.min.apply(null, bx), y0: Math.min.apply(null, by),
                         x1: Math.max.apply(null, bx), y1: Math.max.apply(null, by) };
  }
} catch (e) { out.recalcErr = errStr(e); }

// ---- 5) 当前 DRC：确认这条错还在，并取出图元 id ----
try {
  const d = peelVal(await eda.pcb_Drc.check(false, false, true));
  const flat = [];
  const walk = (n, depth) => {
    if (!n || depth > 8 || flat.length > 40) return;
    if (Array.isArray(n)) { for (const x of n) walk(x, depth + 1); return; }
    if (typeof n !== 'object') return;
    if (n.errorObjType) {
      const ed = (n.explanation && n.explanation.errData) || {};
      flat.push({ obj: n.errorObjType, id1: ed.obj1, type1: ed.obj1Type,
                  id2: ed.obj2, type2: ed.obj2Type,
                  s1: (n.obj1 || {}).suffix, s2: (n.obj2 || {}).suffix });
      return;
    }
    for (const k of Object.keys(n)) {
      if (k === 'parentId' || k === 'objs' || k === 'title') continue;
      walk(n[k], depth + 1);
    }
  };
  walk(d, 0);
  out.drc = flat;
} catch (e) { out.drcErr = errStr(e); }

return out;
"""


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    code = (CODE.replace("%PROJECT%", json.dumps(PROJECT_UUID))
                .replace("%PCB%", json.dumps(PCB_UUID)))
    try:
        res = b.invoke(sid, code, timeout=900)
    finally:
        b.close_session(sid)

    (OUT_DIR / "2026-12-09_1710_板框与焊盘真实几何.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"))
    for k in ("error", "openPcbErr", "polyErr", "layerErr", "padErr", "drcErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")

    print(f"\n=== 图层（板框相关）===")
    for L in (res.get("layers") or []):
        print("  ", L)

    print(f"\n=== polyline 共 {res.get('polyCount')} 个 ===")
    for p in (res.get("polylines") or [])[:12]:
        print("  ", p)

    print(f"\n=== 焊盘共 {res.get('padTotal')} 个（只看有 pad 尺寸的）===")
    shown = 0
    for p in (res.get("L1pads") or []):
        if p.get("pad") is None and p.get("bbox") is None:
            continue
        print("  ", json.dumps(p, ensure_ascii=False)[:230])
        shown += 1
        if shown >= 14:
            print("   ...")
            break

    print("\n=== 重算框 ===")
    print("  焊盘中心 bbox:", res.get("bboxFromP"))
    print("  +100mil 的框 :", res.get("frameFromP"))
    print("  真实 bbox    :", res.get("bboxFromBBox"))

    print("\n=== DRC ===")
    for e in (res.get("drc") or []):
        print("  ", e)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""丝印位号：先把"能读到什么"量清楚，再动手画。

目标（第 1 项：丝印位号 + 极性标记）落地前必须确认四件事：
  1. 器件侧：位号（designator）、位置（x/y）、旋转、层，怎么批量读；
  2. 焊盘侧：getState_Pads() 到底返回什么？是否带**板上绝对坐标**和 bbox？
     如果带，位号避让就不用自己算旋转换轴；
  3. 文字侧：pcb_PrimitiveString 创建后，有没有 bbox 可回读？
     没有就只能按 字号×字数 估算宽度，误差要心里有数；
  4. 落字侧：alignMode=5(CENTER) 的锚点是不是真的在文字正中。

本探针只读 + 建一个板外测试字符后立刻删除，不留垃圾图元。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "d385a28c600e43f699e68d27aaf9840f"   # k2_buck_sensor（17 器件 / 94 焊盘）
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

// ---- 1) 器件：位号/位置/旋转/层 ----
const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
out.compCount = comps.length;
out.comps = [];
out.firstCompPadsRaw = null;
for (const c of comps) {
  const row = {
    ref: safe(() => c.getState_Designator(), null),
    x: safe(() => c.getState_X(), null),
    y: safe(() => c.getState_Y(), null),
    rot: safe(() => c.getState_Rotation(), null),
    layer: safe(() => c.getState_Layer(), null),
    pid: safe(() => c.getState_PrimitiveId(), null),
  };
  // getState_Pads()：最理想的来源（若带绝对坐标 + bbox）
  let pads = null;
  try { pads = peelVal(await c.getState_Pads()); } catch (e) { row.padsErr = errStr(e); }
  if (Array.isArray(pads)) {
    row.padsKind = 'array';
    row.padsN = pads.length;
    if (!out.firstCompPadsRaw && pads.length) {
      const p0 = pads[0];
      out.firstCompPadsRaw = {
        keys: Object.keys(p0),
        sample: p0,
        proto: Object.getOwnPropertyNames(Object.getPrototypeOf(p0) || {})
          .filter(n => n.startsWith('getState')).slice(0, 15),
      };
    }
    row.padBBox = (() => {
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity, n = 0;
      for (const p of pads) {
        const px = safe(() => p.x, null), py = safe(() => p.y, null);
        if (typeof px !== 'number' || typeof py !== 'number') continue;
        const bb = safe(() => p.bbox, null);
        if (bb && typeof bb.minX === 'number') {
          x0 = Math.min(x0, bb.minX); y0 = Math.min(y0, bb.minY);
          x1 = Math.max(x1, bb.maxX); y1 = Math.max(y1, bb.maxY); n++;
        } else {
          const w = safe(() => p.width, 0) || 0, h = safe(() => p.height, 0) || w;
          x0 = Math.min(x0, px - w / 2); y0 = Math.min(y0, py - h / 2);
          x1 = Math.max(x1, px + w / 2); y1 = Math.max(y1, py + h / 2); n++;
        }
      }
      return n ? { x0: +x0.toFixed(1), y0: +y0.toFixed(1), x1: +x1.toFixed(1), y1: +y1.toFixed(1), n } : null;
    })();
  } else if (pads && typeof pads === 'object') {
    row.padsKind = 'object';
    row.padsKeys = Object.keys(pads).slice(0, 8);
  } else {
    row.padsKind = typeof pads;
  }
  out.comps.push(row);
}

// ---- 2) 文字图元：有没有 bbox 可读 ----
const b = (() => {
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const r of out.comps) {
    if (!r.padBBox) continue;
    x0 = Math.min(x0, r.padBBox.x0); y0 = Math.min(y0, r.padBBox.y0);
    x1 = Math.max(x1, r.padBBox.x1); y1 = Math.max(y1, r.padBBox.y1);
  }
  return isFinite(x0) ? { x0, y0, x1, y1 } : null;
})();
out.padBBoxAll = b;

const offX = b ? b.x1 + 800 : 5000, offY = b ? b.y1 + 800 : 5000;
let t = null;
try {
  t = peelVal(await eda.pcb_PrimitiveString.create(3, offX, offY, 'C_IN', 'default', 30, 6, 5, 0, false, 0, false, false));
} catch (e) { out.textCreateErr = errStr(e); }
if (t) {
  out.textProto = Object.getOwnPropertyNames(Object.getPrototypeOf(t) || {})
    .filter(n => n.startsWith('getState'));
  out.textStates = {};
  for (const n of out.textProto) { out.textStates[n] = safe(() => t[n](), null); }
  try { peelVal(await eda.pcb_PrimitiveString.delete([t.getState_PrimitiveId()])); out.textDeleted = true; }
  catch (e) { out.textDeleteErr = errStr(e); }
}

// ---- 3) 现有丝印 ----
try {
  const all = peelVal(await eda.pcb_PrimitiveString.getAll()) || [];
  out.silkExisting = all.map(s => ({
    text: safe(() => s.getState_Text(), null),
    layer: safe(() => s.getState_Layer(), null),
    x: safe(() => s.getState_X(), null),
    y: safe(() => s.getState_Y(), null),
    fs: safe(() => s.getState_FontSize(), null),
  }));
} catch (e) { out.silkErr = errStr(e); }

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

    (OUT_DIR / "2026-12-09_1755_丝印位号可读性探针.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| 器件数:", res.get("compCount"),
          "| 焊盘总框:", res.get("padBBoxAll"))
    for k in ("error", "openPcbErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")

    print("\n=== 器件（前 8 个）===")
    for r in (res.get("comps") or [])[:8]:
        print(f"  {str(r.get('ref')):8s} rot={r.get('rot')} layer={r.get('layer')} "
              f"pads={r.get('padsKind')}/{r.get('padsN')} padBBox={r.get('padBBox')}")
    print("  ... 共", len(res.get("comps") or []))

    print("\n=== getState_Pads() 返回结构 ===")
    raw = res.get("firstCompPadsRaw") or {}
    print("  keys:", raw.get("keys"))
    print("  proto:", raw.get("proto"))
    print("  sample:", json.dumps(raw.get("sample"), ensure_ascii=False)[:600])

    print("\n=== 文字图元可读状态 ===")
    print("  方法:", res.get("textProto"))
    print("  取值:", json.dumps(res.get("textStates"), ensure_ascii=False)[:500])
    print("  已删除:", res.get("textDeleted"), res.get("textCreateErr") or "")

    print("\n=== 现有丝印 ===")
    for s in (res.get("silkExisting") or []):
        print("  ", s)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

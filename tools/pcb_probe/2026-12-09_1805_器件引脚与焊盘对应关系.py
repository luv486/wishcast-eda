# -*- coding: utf-8 -*-
"""器件 ↔ 焊盘：尺寸和坐标怎么挂上去。

上一发（2026-09_1755）结论：
  - `getState_Pads()` 只返回 {primitiveId, net, padNumber}，**没有坐标**；
  - `pcb_PrimitiveString` 只有状态字段，**没有 bbox**，避让必须靠估算。

所以位号避让的数据链还差最后一环：器件的"引脚中心 + 焊盘尺寸"。
本探针验证三条候选路径，看哪条能拿到 (x, y, w, h, rot)：

  A. `getAllPinsByPrimitiveId(pid)` 返回的 pin 对象，有没有 getState_Pad / Rotation；
  B. `pcb_PrimitivePad.getAll()` 里的焊盘，能不能和 pin 的坐标对上（就近匹配）；
  C. 两条路径的 primitiveId 是不是同一个（能不能直接 join，不靠坐标）。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "d385a28c600e43f699e68d27aaf9840f"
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

// ---- A) pin 对象有什么 ----
const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
const one = comps.find(c => safe(() => c.getState_Designator(), '') === 'C_IN') || comps[0];
out.pickRef = safe(() => one.getState_Designator(), null);
out.pickComp = { x: safe(() => one.getState_X(), null), y: safe(() => one.getState_Y(), null),
                 rot: safe(() => one.getState_Rotation(), null), layer: safe(() => one.getState_Layer(), null) };

const pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(
  safe(() => one.getState_PrimitiveId(), ''))) || [];
out.pinN = pins.length;
out.pinProto = pins.length ? Object.getOwnPropertyNames(Object.getPrototypeOf(pins[0]) || {})
  .filter(n => n.startsWith('getState')) : [];
out.pins = pins.map(q => {
  const o = { id: safe(() => q.getState_PrimitiveId(), null), num: safe(() => q.getState_PadNumber(), null),
              x: safe(() => q.getState_X(), null), y: safe(() => q.getState_Y(), null),
              rot: safe(() => q.getState_Rotation(), null) };
  o.padRaw = safe(() => q.getState_Pad(), null);
  o.net = safe(() => q.getState_Net(), null);
  o.keys = Object.keys(q);
  return o;
});

// ---- B) 全局焊盘能不能对上 ----
const all = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
out.padAllN = all.length;
out.padAllSample = all.slice(0, 3).map(p => ({
  id: safe(() => p.getState_PrimitiveId(), null),
  x: safe(() => p.x, safe(() => p.getState_X(), null)),
  y: safe(() => p.y, safe(() => p.getState_Y(), null)),
  pad: safe(() => p.getState_Pad(), null),
  rot: safe(() => p.getState_Rotation(), null),
  keys: Object.keys(p),
}));
// 就近匹配：对 pickRef 的每个引脚，在全局焊盘里找同坐标
out.matched = [];
for (const q of out.pins) {
  if (typeof q.x !== 'number') continue;
  let best = null, bd = 1e9;
  for (const p of all) {
    const px = safe(() => p.x, safe(() => p.getState_X(), null));
    const py = safe(() => p.y, safe(() => p.getState_Y(), null));
    if (typeof px !== 'number' || typeof py !== 'number') continue;
    const d = Math.hypot(px - q.x, py - q.y);
    if (d < bd) { bd = d; best = p; }
  }
  out.matched.push({
    pinNum: q.num, pinXY: [q.x, q.y], dist: +bd.toFixed(3),
    padId: best ? safe(() => best.getState_PrimitiveId(), null) : null,
    padXY: best ? [safe(() => best.x, null), safe(() => best.y, null)] : null,
    padRaw: best ? safe(() => best.getState_Pad(), null) : null,
    padRot: best ? safe(() => best.getState_Rotation(), null) : null,
    sameId: best && q.id ? (safe(() => best.getState_PrimitiveId(), '') === q.id) : null,
  });
}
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

    (OUT_DIR / "2026-12-09_1805_器件引脚与焊盘对应关系.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| 样本器件:", res.get("pickRef"), res.get("pickComp"))
    print("引脚数:", res.get("pinN"), "| 全局焊盘数:", res.get("padAllN"))
    print("\n=== pin 对象方法 ===")
    print(" ", res.get("pinProto"))
    print("\n=== pin 取值 ===")
    for p in (res.get("pins") or []):
        print(f"  num={p.get('num')} xy=({p.get('x')},{p.get('y')}) rot={p.get('rot')} "
              f"padRaw={p.get('padRaw')} net={p.get('net')} keys={p.get('keys')}")
    print("\n=== 就近匹配全局焊盘 ===")
    for m in (res.get("matched") or []):
        print(f"  pin{m.get('pinNum')} {m.get('pinXY')} → dist={m.get('dist')} "
              f"pad={m.get('padId')} {m.get('padXY')} raw={m.get('padRaw')} rot={m.get('padRot')} sameId={m.get('sameId')}")
    print("\n=== 全局焊盘样本 ===")
    for s in (res.get("padAllSample") or []):
        print("  ", s)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

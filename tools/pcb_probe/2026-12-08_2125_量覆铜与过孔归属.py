# -*- coding: utf-8 -*-
"""重开 555 板，量「覆铜 vs 过孔」这条 DRC 到底在报谁。

为什么查这个：r12 出现新签名 `Copper Region(Filled) to Via 0mil >= 10mil`，
覆铜不避让过孔，距离是 0，而 DRC 要求 10mil。它比之前所有错误都靠前——
因为 GND 靠覆铜连，覆铜一有错就要回滚，回滚后 GND 焊盘立刻变「未连接」，
于是真因被 GND 连接错误盖住（同一个坑踩了第二次）。

要拿到的四样：
1. 每个过孔：图元 ID / 网络名 / 坐标 / 层范围。重点是**有没有网络**——
   如果过孔是空网络，覆铜（GND）跟它 0mil 就是必然的短路错误，跟间距参数无关；
2. 覆铜边框清单：网络 / 层 / 名称 / 优先级，确认网络名到底挂对了没有；
3. 已填充的覆铜区域（PrimitivePoured）清单；
4. 当前 DRC 原始结果，看错误里 obj1/obj2 分别指向哪个对象。

只读，不改板。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "f484ee794fbc4806894fb4e3168cb63e"
PCB_UUID = "e0dabb06b9072b73"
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

// 1) 过孔：网络名是关键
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
    });
  }
} catch (e) { out.viaErr = errStr(e); }

// 2) 覆铜边框
out.pours = [];
try {
  const list = peelVal(await eda.pcb_PrimitivePour.getAll()) || [];
  for (const p of list) {
    out.pours.push({
      id: safe(() => p.getState_PrimitiveId(), null),
      net: safe(() => p.getState_Net(), null),
      layer: safe(() => p.getState_Layer(), null),
      name: safe(() => p.getState_PourName(), null),
      prio: safe(() => p.getState_PourPriority(), null),
      fill: safe(() => p.getState_PourFillMethod(), null),
    });
  }
} catch (e) { out.pourErr = errStr(e); }

// 3) 已填充区域
out.poured = [];
try {
  const list = peelVal(await eda.pcb_PrimitivePoured.getAll()) || [];
  for (const p of list) {
    out.poured.push({ id: safe(() => p.getState_PrimitiveId(), null),
      net: safe(() => p.getState_Net(), null),
      layer: safe(() => p.getState_Layer(), null) });
  }
} catch (e) { out.pouredErr = errStr(e); }

// 4) 走线，看 GND 到底有没有走线连接
out.lines = { total: 0, byNet: {} };
try {
  const list = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
  out.lines.total = list.length;
  for (const l of list) {
    const n = String(safe(() => l.getState_Net(), '?'));
    out.lines.byNet[n] = (out.lines.byNet[n] || 0) + 1;
  }
} catch (e) { out.lineErr = errStr(e); }

// 5) DRC 原文
try {
  out.drc = peelVal(await eda.pcb_Drc.check(false, false, true));
} catch (e) { out.drcErr = errStr(e); }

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

    (OUT_DIR / "measure_pour_via.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"))
    for k in ("error", "openPcbErr", "viaErr", "pourErr", "pouredErr", "lineErr", "drcErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")
    vias = res.get("vias") or []
    print(f"\n过孔 {len(vias)} 个；无网络 {sum(1 for v in vias if not v.get('net'))}")
    for v in vias:
        print(f"  {v.get('id')} net={str(v.get('net')):<8} ({v.get('x')}, {v.get('y')}) layers={v.get('layers')}")
    print("\n=== 覆铜边框 ===")
    for p in res.get("pours") or []:
        print(f"  {p.get('id')} net={p.get('net')} layer={p.get('layer')} name={p.get('name')} "
              f"prio={p.get('prio')} fill={p.get('fill')}")
    print("\n=== 已填充区域 ===")
    for p in res.get("poured") or []:
        print(f"  {p.get('id')} net={p.get('net')} layer={p.get('layer')}")
    print("\n=== 走线 ===")
    print("  total:", (res.get("lines") or {}).get("total"))
    print("  byNet:", json.dumps((res.get("lines") or {}).get("byNet"), ensure_ascii=False))
    print("\n=== DRC ===")
    print(json.dumps(res.get("drc"), ensure_ascii=False)[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

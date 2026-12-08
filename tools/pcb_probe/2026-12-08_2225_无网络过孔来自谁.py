# -*- coding: utf-8 -*-
"""无网络过孔是"谁生的"：布线后没被清掉，是清得早还是后来才出现？

上一发（2026-12-08_2220）在成品板上量到 13 个过孔里 4 个网络为空，
四个点正好是一边 1.0mm 的正方形（x 741.9173/781.2873、y -505.8628/-466.4928），
而主流程的 purgeNetlessVias 在覆铜前跑，五连跑 found=0 —— 两边对不上。

两种可能，必须分开：
  A. 清得太早：布线作业提交后 getAll() 还没把过孔登记完，清的时候压根没看见；
  B. 覆铜生的：pour 边框 / rebuildAllCopperRegions 自己产生了这 4 个图元。
判据很简单——先删干净，再覆铜，看过孔数会不会回到 4。

顺带量「DRC 是不是读到旧几何」：
同一块已灌铜的板，连续查两次 DRC（中间只等 1.5s），
若第一次有错、第二次 0 错，说明覆铜回滚是**时序**问题而不是几何问题。

会改板：删/建覆铜边框、删无网络过孔。走线与焊盘不动。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "7bbfdb564d46436e846630ea21556421"   # c1_4
PCB_UUID = "4413251cbdfc72c8"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, dflt) => { try { const v = fn(); return (v === undefined ? dflt : v); } catch (e) { return dflt; } };

const listVias = async () => {
  const r = { total: 0, netless: 0, items: [] };
  try {
    const list = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
    r.total = list.length;
    for (const v of list) {
      const net = safe(() => v.getState_Net(), null);
      const item = { id: safe(() => v.getState_PrimitiveId(), null), net,
        x: safe(() => v.getState_X(), null), y: safe(() => v.getState_Y(), null) };
      if (net === null || String(net).trim() === '') { r.netless++; r.items.push(item); }
    }
  } catch (e) { r.err = errStr(e); }
  return r;
};
const drc = async () => {
  try {
    const d = peelVal(await eda.pcb_Drc.check(false, false, true));
    if (!Array.isArray(d)) return { err: String(d).slice(0, 200), groups: [] };
    const groups = d.map(g => ({ name: g.name,
      count: (g.list || []).length, sample: (g.list || []).slice(0, 6) }));
    return { total: groups.reduce((a, g) => a + g.count, 0), groups };
  } catch (e) { return { err: errStr(e), groups: [] }; }
};
const removePours = async () => {
  try {
    const ids = peelVal(await eda.pcb_PrimitivePour.getAllPrimitiveId()) || [];
    if (ids.length) peelVal(await eda.pcb_PrimitivePour.delete(ids));
    await sleep(500);
    try { peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()); } catch (e) {}
    await sleep(500);
    return ids.length;
  } catch (e) { return -1; }
};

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

// 基线：上一发留下的覆铜还在，先量「连查两次」的差异
out.viasBefore = await listVias();
out.drc1 = await drc();
await sleep(1500);
out.drc2 = await drc();

// 清场：删覆铜 + 删无网络过孔，确认清干净
out.removedPours = await removePours();
try {
  const ids = (out.viasBefore.items || []).map(v => v.id).filter(Boolean);
  if (ids.length) {
    peelVal(await eda.pcb_PrimitiveVia.delete(ids));
    await sleep(500);
  }
  out.viaDeleteIds = ids;
} catch (e) { out.viaDeleteErr = errStr(e); }
out.viasAfterDelete = await listVias();

// 只覆铜，不做任何布线：过孔若回来，就是覆铜生的
let rect = null;
try {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  const xs = pads.map(p => p.x).filter(v => typeof v === 'number');
  const ys = pads.map(p => p.y).filter(v => typeof v === 'number');
  rect = [Math.min.apply(null, xs) - 100, Math.min.apply(null, ys) - 100,
          Math.max.apply(null, xs) + 100, Math.max.apply(null, ys) + 100];
} catch (e) { out.rectErr = errStr(e); }
out.rect = rect;
out.pourRegions = [];
for (const ly of [1, 2]) {
  try {
    const [X0, Y0, X1, Y1] = rect;
    const pg = eda.pcb_MathPolygon.createPolygon([X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0]);
    const made = !!peelVal(await eda.pcb_PrimitivePour.create('GND', ly, pg, 'solid', false, 'gnd_' + ly, 5, 10, false));
    out.pourRegions.push({ layer: ly, created: made });
  } catch (e) { out.pourRegions.push({ layer: ly, err: errStr(e) }); }
}
try {
  out.poured = (peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || []).length;
} catch (e) { out.rebuildErr = errStr(e); }

out.viasAfterPour = await listVias();     // ← A/B 判据
out.drcAfterPour1 = await drc();
await sleep(1500);
out.drcAfterPour2 = await drc();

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

    (OUT_DIR / "2026-12-08_2225_无网络过孔来自谁.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"))
    for k in ("error", "openPcbErr", "rectErr", "rebuildErr", "viaDeleteErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")

    def show(tag, v):
        v = v or {}
        print(f"  {tag}: total={v.get('total')} netless={v.get('netless')}", end="")
        ids = [i.get("id") for i in (v.get("items") or [])]
        print(f" ids={ids}" if ids else "")

    print("\n=== 过孔账本 ===")
    show("覆铜前(基线)", res.get("viasBefore"))
    show("删完无网络后", res.get("viasAfterDelete"))
    show("覆铜后        ", res.get("viasAfterPour"))   # ← 若回到 4，则覆铜生的
    print("  删除用的 id:", res.get("viaDeleteIds"))

    print("\n=== DRC 连查两次（同一块板，间隔 1.5s）===")
    for tag in ("drc1", "drc2", "drcAfterPour1", "drcAfterPour2"):
        r = res.get(tag) or {}
        print(f"  {tag}: total={r.get('total')} err={r.get('err')} "
              f"{[(g.get('name'), g.get('count')) for g in (r.get('groups') or [])]}")
    print("\n覆铜边框:", res.get("pourRegions"), "灌铜区域:", res.get("poured"))
    for tag in ("drcAfterPour1", "drcAfterPour2"):
        r = res.get(tag) or {}
        for g in (r.get("groups") or []):
            if g.get("count"):
                print(f"  [{tag}] {g.get('name')} x{g.get('count')}")
                for e in (g.get("sample") or [])[:4]:
                    print("     ", json.dumps(e, ensure_ascii=False)[:220])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""能否给「封装内无网络过孔」赋网络，从而消掉 0mil？

背景（k2_buck_sensor，2026-12-08 23:30）：
  降压+OLED+I2C 传感器板，17/17 器件全部放上、四道电气校验全 PASS，
  但 PCB 三档三轮恒定 4 条错，一条都不变：

      SMD Pad to Via | (GND): U1_9 -> e14e36   0mil >= 6mil
      （e14e36/37/38 是 net 为空的过孔，压在 GND 焊盘上）

  错误恒定 = 来自封装本身，不随布局/布线变化。和 Type-C 那 4 个机械定位孔同类。

思路：同网络 0mil 是合法连接。若把这些孔的网络赋成 GND，
      它们就从「异物压在焊盘上」变成「焊盘上的接地过孔」，DRC 应当不再报。

API 依据（api-types.d.ts:16595-16616，官方示例）：
    const a = via.toAsync();
    a.setState_Net('GND');
    await a.done();

三条退路，本次一并测，按顺序取第一条成功的：
  P1  toAsync().setState_Net().done()    ← 官方示例的写法
  P2  直接 via.setState_Net('GND')       ← 同步对象，若 P1 不可用
  P3  modify(id, {net})                  ← 若前两条都没有

会改板：只改这 4 个孔的网络字段，不动几何、不动走线。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "d385a28c600e43f699e68d27aaf9840f"   # k2_buck_sensor
PCB_UUID = "bb8a33943cd5938b"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 240);
const safe = (fn, dflt) => { try { const v = fn(); return (v === undefined ? dflt : v); } catch (e) { return dflt; } };

const listVias = async () => {
  const r = { total: 0, netless: 0, items: [] };
  try {
    const list = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
    r.total = list.length;
    for (const v of list) {
      const net = safe(() => v.getState_Net(), null);
      const it = { id: safe(() => v.getState_PrimitiveId(), null), net,
        x: safe(() => v.getState_X(), null), y: safe(() => v.getState_Y(), null),
        d: safe(() => v.getState_Width(), null) };
      if (net === null || String(net).trim() === '') { r.netless++; r.items.push(it); }
    }
  } catch (e) { r.err = errStr(e); }
  return r;
};
const drc = async () => {
  try {
    const d = peelVal(await eda.pcb_Drc.check(false, false, true));
    if (!Array.isArray(d)) return { err: String(d).slice(0, 160), total: -1, groups: [] };
    const groups = d.map(g => ({ name: g.name, count: (g.list || []).length,
      sample: (g.list || []).slice(0, 5) }));
    return { total: groups.reduce((a, g) => a + g.count, 0), groups };
  } catch (e) { return { err: errStr(e), total: -1, groups: [] }; }
};

// 打开工程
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

out.viasBefore = await listVias();
out.drcBefore = await drc();

if (!(out.viasBefore.netless > 0)) {
  out.skipped = '板上没有无网络过孔，本探针不适用';
  return out;
}

// —— P1：官方示例写法 toAsync().setState_Net().done() ——
const tryP1 = async (id) => {
  const v = await eda.pcb_PrimitiveVia.get(id);
  if (!v) return { err: 'get 返回空' };
  let a = null;
  try { a = v.toAsync(); } catch (e) { return { err: 'toAsync: ' + errStr(e) }; }
  if (!a || typeof a.setState_Net !== 'function') return { err: 'toAsync 对象无 setState_Net' };
  try { a.setState_Net('GND'); } catch (e) { return { err: 'setState_Net: ' + errStr(e) }; }
  try { await a.done(); } catch (e) { return { err: 'done: ' + errStr(e) }; }
  return { ok: true };
};
// —— P2：同步对象直接设 ——
const tryP2 = async (id) => {
  const v = await eda.pcb_PrimitiveVia.get(id);
  if (!v) return { err: 'get 返回空' };
  if (typeof v.setState_Net !== 'function') return { err: '无 setState_Net' };
  try { v.setState_Net('GND'); return { ok: true }; } catch (e) { return { err: errStr(e) }; }
};
// —— P3：modify ——
const tryP3 = async (id) => {
  try {
    const r = peelVal(await eda.pcb_PrimitiveVia.modify(id, { net: 'GND' }));
    return { ok: !!r };
  } catch (e) { return { err: errStr(e) }; }
};

const ids = (out.viasBefore.items || []).map(v => v.id).filter(Boolean);
out.patch = [];
let usedPlan = null;
for (const plan of [['P1', tryP1], ['P2', tryP2], ['P3', tryP3]]) {
  const [tag, fn] = plan;
  const rec = { plan: tag, items: [], okCount: 0 };
  for (const id of ids) {
    const r = await fn(id);
    rec.items.push({ id, ...r });
    if (r.ok) rec.okCount++;
  }
  out.patch.push(rec);
  await sleep(600);
  const after = await listVias();
  rec.netlessAfter = after.netless;
  if (rec.okCount > 0 && after.netless < out.viasBefore.netless) { usedPlan = tag; break; }
}
out.usedPlan = usedPlan;
out.viasAfterPatch = await listVias();
out.drcAfterPatch = await drc();

// 若网络真赋上了，再灌一遍铜看覆铜态是否也干净（覆铜是 k2 的另一半问题）
if (out.viasAfterPatch.netless === 0) {
  try {
    out.poured = (peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || []).length;
  } catch (e) { out.rebuildErr = errStr(e); }
  await sleep(800);
  out.drcAfterPour = await drc();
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

    (OUT_DIR / "2026-12-08_2355_能否给封装内过孔赋网络.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| used:", res.get("usedPlan"), "|", res.get("skipped") or "")
    for k in ("error", "openPcbErr", "rebuildErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")

    def show(tag, v):
        v = v or {}
        print(f"  {tag}: total={v.get('total')} netless={v.get('netless')} err={v.get('err')}")
        for it in (v.get("items") or [])[:8]:
            print("     ", it)

    print("\n=== 过孔账本 ===")
    show("改前", res.get("viasBefore"))
    show("改后", res.get("viasAfterPatch"))

    print("\n=== 三条退路 ===")
    for rec in (res.get("patch") or []):
        print(f"  {rec.get('plan')}: ok={rec.get('okCount')} netlessAfter={rec.get('netlessAfter')}")
        for it in (rec.get("items") or [])[:6]:
            print("     ", json.dumps(it, ensure_ascii=False)[:180])

    print("\n=== DRC ===")
    for tag in ("drcBefore", "drcAfterPatch", "drcAfterPour"):
        r = res.get(tag)
        if r is None:
            continue
        print(f"  {tag}: total={r.get('total')} err={r.get('err')}")
        for g in (r.get("groups") or []):
            print(f"     [{g.get('name')}] x{g.get('count')}")
            for e in (g.get("sample") or [])[:3]:
                print("        ", json.dumps(e, ensure_ascii=False)[:200])
    print("\n灌铜区域:", res.get("poured"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

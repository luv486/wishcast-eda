# -*- coding: utf-8 -*-
"""覆铜 0mil 的真因假设：封装内图元（那 4 个定位孔）在"新打开的文档"里才展开。

背景（2026-12-08 覆铜四连败之后）：
  · 流水线同一会话内覆铜 → DRC 恒报 8 条 `Copper Region(Filled) to Via/Hole 0mil >= 10mil`；
  · 新开会话重开工程再覆铜 → 三次（间距参数不同）**全部 0 条**（探针 2220）；
  · 流水线里 `getAll()` 只见 9 个过孔，重开文档后 13 个，多出的 4 个正是报错对象；
  · 而 `pcb_PrimitivePour.create()` 的签名是
      create(net, layer, polygon, fillMethod?, preserveSilos?, name?, priority?, lineWidth?, lock?)
    我们传的 `5, 10, false` 是**优先级 5 / 线宽 10 / 不锁定**，根本不是间距——
    覆铜的避让间距只能来自设计规则，不来自这个调用。

⇒ 假设：覆铜贴孔不是因为参数错，而是因为**灌片时那 4 个孔还没被登记进文档**，
   灌完之后 DRC 才看见它们，于是"实测 0mil"。若成立，则「覆铜前把文档关掉重开」
   就能让灌片正确避让，**不需要换封装、也不需要改四层**。

本探针一次运行做完整对照（同一 JS 会话内）：
  A 组：直接覆铜 → DRC（预期复现 8 条）
  B 组：closeDocument → openDocument → waitForDocumentReady → 再覆铜 → DRC（预期 0 条）
并记录两个时点的过孔总数，确认 9 → 13 的展开现象是否在**同一会话内**也能发生。

只在该工程上做，跑完把覆铜删掉、保存，不留残迹。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

# e2_1：2 层 555+Type-C 板，覆铜被整片回滚（rolled_back=true），板上当前无覆铜
PROJECT_UUID = "1b242edd39554f898d90ad40417373dc"
PCB_UUID = "e82dc93031333548"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")
OUT_JSON = OUT_DIR / "2026-12-08_2208_重开文档能否让覆铜避让.json"

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, dflt) => { try { const v = fn(); return (v === undefined ? dflt : v); } catch (e) { return dflt; } };

// 覆铜后 DRC 的分类汇总：只留类型 + 数量 + 前几条 obj2，防止 JSON 太大
const drcSummary = (d) => {
  const g = {};
  let total = 0;
  const walk = (o) => {
    if (!o || typeof o !== 'object') return;
    if (o.errorObjType) {
      total++;
      const k = String(o.errorObjType);
      g[k] = g[k] || { count: 0, objs: [] };
      g[k].count++;
      const ed = o.errData || {};
      if (ed.obj2 && g[k].objs.length < 6) {
        g[k].objs.push({ obj2: ed.obj2, obj2Type: ed.obj2Type,
          min: ed.minDistance, should: ed.clearance, pos: ed.position });
      }
    }
    for (const kk in o) if (typeof o[kk] === 'object') walk(o[kk]);
  };
  walk(d);
  return { total, groups: g };
};

const viasNow = async () => {
  try {
    const list = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
    let netless = 0;
    for (const v of list) {
      const n = safe(() => v.getState_Net(), null);
      if (n === null || String(n).trim() === '') netless++;
    }
    return { total: list.length, netless };
  } catch (e) { return { err: errStr(e) }; }
};

const pourGnd = async () => {
  const r = { regions: [], pouredCount: 0, pouredLayers: [] };
  const bb = out.outline;
  const [X0, Y0, X1, Y1] = bb;
  const polySrc = [X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0];
  for (const ly of [1, 2]) {
    try {
      const pg = eda.pcb_MathPolygon.createPolygon(polySrc);
      const made = !!peelVal(await eda.pcb_PrimitivePour.create(
        'GND', ly, pg, 'solid', false, 'probe_gnd_' + ly, 5, 10, false));
      r.regions.push({ layer: ly, created: made });
    } catch (e) { r.regions.push({ layer: ly, err: errStr(e) }); }
  }
  try {
    const poured = peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions()) || [];
    r.pouredCount = poured.length;
    r.pouredLayers = poured.map(p => (typeof p === 'object' ? p.layer : undefined)).filter(v => v !== undefined);
  } catch (e) { r.rebuildErr = errStr(e); }
  return r;
};

const clearPours = async () => {
  try {
    const ids = peelVal(await eda.pcb_PrimitivePour.getAllPrimitiveId()) || [];
    if (ids.length) {
      peelVal(await eda.pcb_PrimitivePour.delete(ids));
      await sleep(500);
      peelVal(await eda.pcb_PrimitivePour.rebuildAllCopperRegions());
      await sleep(500);
    }
    return (peelVal(await eda.pcb_PrimitivePoured.getAll()) || []).length;
  } catch (e) { return 'err:' + errStr(e); }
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
out.tabId = tabId;
await sleep(1500);

// ---------- 1) 板框（覆铜要用），取整到 0.01mil 防浮点噪声 ----------
try {
  // 与主流程 padBBox 完全同口径：pads 用对象上的 .x / .y，不用 getState_*
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  const xs = pads.map(p => p.x).filter(v => typeof v === 'number');
  const ys = pads.map(p => p.y).filter(v => typeof v === 'number');
  out.bboxSource = { pads: pads.length };
  if (xs.length && ys.length) {
    const M = 100;   // 与主流程一致：焊盘包围盒外扩 100mil
    out.outline = [Math.min.apply(null, xs) - M, Math.min.apply(null, ys) - M,
                   Math.max.apply(null, xs) + M, Math.max.apply(null, ys) + M];
  }
} catch (e) { out.outlineErr = errStr(e); }
if (!out.outline) { out.error = '取不到板框范围'; return out; }

// ---------- 2) A 组：直接覆铜（复现） ----------
out.viasAtStart = await viasNow();
await clearPours();
out.pourA = await pourGnd();
await sleep(600);
try {
  const dA = peelVal(await eda.pcb_Drc.check(false, false, true)) || [];
  out.drcA = drcSummary(dA);
} catch (e) { out.drcAErr = errStr(e); }
out.viasAfterPourA = await viasNow();
out.clearAfterA = await clearPours();

// ---------- 3) 关键：同一会话内关掉文档再重开 ----------
out.reload = { tried: true };
try {
  try { peelVal(await eda.pcb_Document.save()); } catch (e) { out.reload.saveErr = errStr(e); }
  await sleep(800);
  const closed = peelVal(await eda.dmt_EditorControl.closeDocument(tabId));
  out.reload.closed = closed;
  await sleep(2000);
  const tab2 = await eda.dmt_EditorControl.openDocument(%PCB%);
  out.reload.newTab = tab2;
  if (tab2) out.reload.ready = peelVal(await eda.dmt_EditorControl.waitForDocumentReady(tab2));
  tabId = tab2 || tabId;
} catch (e) { out.reload.err = errStr(e); }
await sleep(2500);
out.viasAfterReload = await viasNow();

// ---------- 4) B 组：重开后覆铜 ----------
out.pourB = await pourGnd();
await sleep(600);
try {
  const dB = peelVal(await eda.pcb_Drc.check(false, false, true)) || [];
  out.drcB = drcSummary(dB);
} catch (e) { out.drcBErr = errStr(e); }
out.viasAfterPourB = await viasNow();

// ---------- 5) 收尾：清覆铜、保存，不留残迹 ----------
out.clearAtEnd = await clearPours();
try {
  peelVal(await eda.pcb_Document.save());
  out.saved = true;
} catch (e) { out.saveErr = errStr(e); }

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

    OUT_JSON.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| tab:", res.get("tabId"))
    for k in ("error", "openPcbErr", "outlineErr", "drcAErr", "drcBErr", "saveErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")

    print("\n板框:", res.get("outline"), "| 来源:", res.get("bboxSource"))
    print("重开:", json.dumps(res.get("reload"), ensure_ascii=False))

    print("\n=== 过孔数变化（关键证据）===")
    for tag, label in (("viasAtStart", "开局"),
                       ("viasAfterPourA", "A组覆铜后"),
                       ("viasAfterReload", "重开文档后"),
                       ("viasAfterPourB", "B组覆铜后")):
        print(f"  {label:<10} {json.dumps(res.get(tag), ensure_ascii=False)}")

    for tag, label in (("drcA", "A 组：直接覆铜"),
                       ("drcB", "B 组：重开文档后覆铜")):
        r = res.get(tag) or {}
        print(f"\n=== {label} → {r.get('total')} 条 ===")
        for name, info in (r.get("groups") or {}).items():
            print(f"  [{name}] x{info.get('count')}")
            for o in (info.get("objs") or [])[:3]:
                print(f"     obj2={o.get('obj2')}({o.get('obj2Type')}) "
                      f"min={o.get('min')} should={o.get('should')} pos={o.get('pos')}")

    print("\n覆铜明细 A:", json.dumps(res.get("pourA"), ensure_ascii=False))
    print("覆铜明细 B:", json.dumps(res.get("pourB"), ensure_ascii=False))
    print("收尾清理灌铜数:", res.get("clearAtEnd"), "| 已保存:", res.get("saved"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

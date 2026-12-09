# -*- coding: utf-8 -*-
"""板框压焊盘：是边距不够，还是框根本没跟着布局更新？

已知（2026-12-09 17:10 探针）：
  · DRC 报的 Board Outline 图元 id = d67094012d77ed39，
    与板上唯一的 polyline（layer 11）**完全一致** ⇒ 不是"框画错层"；
  · 用当前焊盘中心重算的框是 976×821mil（24.8×20.9mm），
    而运行记录里该轮 sizeMm 是 23.57×24.58mm —— **对不上**，
    说明画框那一刻的焊盘位置与现在读到的不一样。

判据：把旧框删掉，用**当前**焊盘 bbox 按不同边距重画，逐次查 DRC。
  ① 若 100mil 就清零 → 框只是被画旧了（时序问题），修法是"布局后等焊盘稳定再画"；
  ② 若 200/400mil 才清零 → 边距不够，修法是把 100 改大；
  ③ 若都不清零 → 与边距无关，框的画法本身有问题（闭合方式 / 线宽 / 层）。

会改板：删/画板框（layer 11）。走线、焊盘、覆铜不动。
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
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };

const drc = async () => {
  try {
    const d = peelVal(await eda.pcb_Drc.check(false, false, true));
    const flat = [];
    const walk = (n, depth) => {
      if (!n || depth > 8 || flat.length > 60) return;
      if (Array.isArray(n)) { for (const x of n) walk(x, depth + 1); return; }
      if (typeof n !== 'object') return;
      if (n.errorObjType) {
        const ed = (n.explanation && n.explanation.errData) || {};
        flat.push({ obj: n.errorObjType, id1: ed.obj1, type1: ed.obj1Type,
                    id2: ed.obj2, type2: ed.obj2Type, s2: (n.obj2 || {}).suffix });
        return;
      }
      for (const k of Object.keys(n)) {
        if (k === 'parentId' || k === 'objs' || k === 'title') continue;
        walk(n[k], depth + 1);
      }
    };
    walk(d, 0);
    return { total: flat.length, errors: flat };
  } catch (e) { return { total: -1, err: errStr(e), errors: [] }; }
};
const outlineCount = async () => {
  try {
    const ids = peelVal(await eda.pcb_PrimitivePolyline.getAllPrimitiveId()) || [];
    return ids.length;
  } catch (e) { return -1; }
};
const clearOutlines = async () => {
  try {
    const ids = peelVal(await eda.pcb_PrimitivePolyline.getAllPrimitiveId()) || [];
    if (ids.length) { peelVal(await eda.pcb_PrimitivePolyline.delete(ids)); await sleep(600); }
    return ids.length;
  } catch (e) { return -1; }
};
const drawFrame = async (X0, Y0, X1, Y1, w) => {
  try {
    const poly = eda.pcb_MathPolygon.createPolygon([X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0]);
    const ok = !!peelVal(await eda.pcb_PrimitivePolyline.create('', 11, poly, w, false));
    await sleep(400);
    return ok;
  } catch (e) { return errStr(e); }
};
const padBBox = async () => {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  const xs = [], ys = [];
  for (const p of pads) {
    const x = safe(() => p.x, null), y = safe(() => p.y, null);
    if (typeof x === 'number') { xs.push(x); ys.push(y); }
  }
  if (!xs.length) return null;
  return { n: pads.length, x0: Math.min.apply(null, xs), y0: Math.min.apply(null, ys),
           x1: Math.max.apply(null, xs), y1: Math.max.apply(null, ys) };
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

out.outlinesAtStart = await outlineCount();
out.bbox1 = await padBBox();
out.drcBaseline = await drc();

// 边距阶梯：100（复现基线）/ 200 / 400 / 800
const stages = [];
for (const M of [100, 200, 400, 800]) {
  const st = { margin: M };
  st.cleared = await clearOutlines();
  const b = await padBBox();
  st.bbox = b;
  if (!b) { st.skip = 'no pads'; stages.push(st); continue; }
  const X0 = b.x0 - M, Y0 = b.y0 - M, X1 = b.x1 + M, Y1 = b.y1 + M;
  st.rect = [X0, Y0, X1, Y1];
  st.sizeMm = [((X1 - X0) * 0.0254).toFixed(2), ((Y1 - Y0) * 0.0254).toFixed(2)];
  st.drawn = await drawFrame(X0, Y0, X1, Y1, 0.2);
  st.outlinesNow = await outlineCount();
  st.drc = await drc();
  stages.push(st);
  if (st.drc && st.drc.total === 0) break;
}
out.stages = stages;

// 收尾：恢复到 100mil（与主流程一致），别把板留在实验状态
out.restore = null;
try {
  await clearOutlines();
  const b = await padBBox();
  if (b) {
    out.restore = await drawFrame(b.x0 - 100, b.y0 - 100, b.x1 + 100, b.y1 + 100, 0.2);
    await sleep(400);
  }
} catch (e) { out.restoreErr = errStr(e); }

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

    (OUT_DIR / "2026-12-09_1720_板框边距阶梯实验.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| 起始框数:", res.get("outlinesAtStart"))
    for k in ("error", "openPcbErr", "restoreErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")

    base = res.get("drcBaseline") or {}
    print(f"\n基线 DRC: total={base.get('total')}")
    for e in (base.get("errors") or [])[:6]:
        print("   ", e)

    print("\n=== 边距阶梯 ===")
    for st in (res.get("stages") or []):
        d = st.get("drc") or {}
        print(f"  M={st.get('margin')}mil  size={st.get('sizeMm')}  框数={st.get('outlinesNow')}  DRC={d.get('total')}")
        for e in (d.get("errors") or [])[:4]:
            print("      ", e.get("obj"), "|", e.get("s2"))
    print("\n恢复 100mil:", res.get("restore"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

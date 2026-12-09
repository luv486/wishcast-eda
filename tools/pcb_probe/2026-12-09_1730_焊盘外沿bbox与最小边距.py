# -*- coding: utf-8 -*-
"""板框压焊盘根因：padBBox 只取焊盘中心，没取焊盘外沿？

上一发（2026-12-09_1720）结论：同一块板
    M=100mil → 框 24.80×20.86mm，DRC 2 条（L1_1 / L1_2）
    M=200mil → 框 29.88×25.94mm，DRC 0 条
说明 100mil 真的不够。但"够不够"取决于**焊盘本身多大**，不是中心在哪。

假设：某个焊盘半尺寸很大（Type-C 固定脚、电感大焊盘、散热焊盘常见 100mil+），
      中心 bbox + 100mil 之后，框边到该焊盘外沿只剩不到 11.8mil。

本探针只读：
  1. 每个焊盘的 pad 尺寸与旋转，算出**外沿 bbox**（中心 ± 半尺寸，按旋转换轴）；
  2. 对比「中心 bbox + 100mil」与「外沿 bbox + 100mil」两个框；
  3. 列出被中心 bbox 漏掉、但外沿越界的焊盘（就是压框的元凶）；
  4. 细粒度阶梯 110~200mil，找出真正的最小可行边距。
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
      if (n.errorObjType) { flat.push({ obj: n.errorObjType, s2: (n.obj2 || {}).suffix }); return; }
      for (const k of Object.keys(n)) {
        if (k === 'parentId' || k === 'objs' || k === 'title') continue;
        walk(n[k], depth + 1);
      }
    };
    walk(d, 0);
    return { total: flat.length, errors: flat };
  } catch (e) { return { total: -1, err: errStr(e), errors: [] }; }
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

// ---- 焊盘外沿 bbox ----
const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
const rows = [];
for (const p of pads) {
  const x = safe(() => p.x, null), y = safe(() => p.y, null);
  if (typeof x !== 'number' || typeof y !== 'number') continue;
  const raw = safe(() => p.getState_Pad(), null);
  let w = 0, h = 0, kind = null;
  if (Array.isArray(raw)) {
    kind = raw[0];
    // [kind, w, h, ?]；CIRCLE 之类只有直径
    w = Number(raw[1]) || 0;
    h = (raw.length > 2 ? Number(raw[2]) : 0) || w;
  } else if (typeof raw === 'number') { w = h = raw; }
  const rot = safe(() => p.getState_Rotation(), 0) || 0;
  const a = (rot * Math.PI) / 180;
  // 旋转后的轴对齐半尺寸
  const hw = (Math.abs(Math.cos(a)) * w + Math.abs(Math.sin(a)) * h) / 2;
  const hh = (Math.abs(Math.sin(a)) * w + Math.abs(Math.cos(a)) * h) / 2;
  rows.push({ id: safe(() => p.getState_PrimitiveId(), null), x, y, kind, w, h, rot,
              hw: +hw.toFixed(2), hh: +hh.toFixed(2),
              x0: x - hw, y0: y - hh, x1: x + hw, y1: y + hh,
              net: safe(() => p.getState_Net(), null) });
}
out.padCount = rows.length;

const center = rows.length ? {
  x0: Math.min.apply(null, rows.map(r => r.x)), y0: Math.min.apply(null, rows.map(r => r.y)),
  x1: Math.max.apply(null, rows.map(r => r.x)), y1: Math.max.apply(null, rows.map(r => r.y)),
} : null;
const edge = rows.length ? {
  x0: Math.min.apply(null, rows.map(r => r.x0)), y0: Math.min.apply(null, rows.map(r => r.y0)),
  x1: Math.max.apply(null, rows.map(r => r.x1)), y1: Math.max.apply(null, rows.map(r => r.y1)),
} : null;
out.centerBBox = center;
out.edgeBBox = edge;
out.M100_center = center ? [center.x0 - 100, center.y0 - 100, center.x1 + 100, center.y1 + 100] : null;
out.M100_edge = edge ? [edge.x0 - 100, edge.y0 - 100, edge.x1 + 100, edge.y1 + 100] : null;

// 尺寸最大的 8 个焊盘（它们最可能顶到框）
out.bigPads = rows.slice().sort((a, b) => Math.max(b.w, b.h) - Math.max(a.w, a.h)).slice(0, 8);

// 用中心框（M=100）判断：哪些焊盘的外沿在框内不足 11.8mil（就是压框的元凶）
if (out.M100_center) {
  const [X0, Y0, X1, Y1] = out.M100_center;
  const bad = [];
  for (const r of rows) {
    const gaps = [r.x0 - X0, r.y0 - Y0, X1 - r.x1, Y1 - r.y1];   // 四边余量，取最小
    const g = Math.min.apply(null, gaps);
    if (g < 11.8) bad.push({ id: r.id, net: r.net, w: r.w, h: r.h, rot: r.rot, minGap: +g.toFixed(2) });
  }
  out.badUnder120 = bad;
  out.badCount = bad.length;
}

// ---- 细粒度阶梯：找真正的最小可行边距 ----
const stages = [];
for (const M of [100, 110, 120, 130, 140, 160, 180, 200]) {
  await clearOutlines();
  if (!edge) break;
  const X0 = edge.x0 - M, Y0 = edge.y0 - M, X1 = edge.x1 + M, Y1 = edge.y1 + M;
  const ok = await drawFrame(X0, Y0, X1, Y1, 0.2);
  const d = await drc();
  stages.push({ margin: M, drawn: ok,
    sizeMm: [((X1 - X0) * 0.0254).toFixed(2), ((Y1 - Y0) * 0.0254).toFixed(2)],
    drcTotal: d.total, first: (d.errors || [])[0] || null });
  if (d.total === 0) break;
}
out.stages = stages;

// 收尾：按当前主流程口径（中心 bbox + 100）恢复，保持现场与代码一致
try {
  await clearOutlines();
  if (center) await drawFrame(center.x0 - 100, center.y0 - 100, center.x1 + 100, center.y1 + 100, 0.2);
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

    (OUT_DIR / "2026-12-09_1730_焊盘外沿bbox与最小边距.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| 焊盘数:", res.get("padCount"))
    for k in ("error", "openPcbErr", "restoreErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")

    print("\n=== 两种 bbox ===")
    print("  中心 bbox:", res.get("centerBBox"))
    print("  外沿 bbox:", res.get("edgeBBox"))
    print("  中心+100 :", res.get("M100_center"))
    print("  外沿+100 :", res.get("M100_edge"))

    print("\n=== 最大的 8 个焊盘 ===")
    for r in (res.get("bigPads") or []):
        print(f"  w={r.get('w')} h={r.get('h')} rot={r.get('rot')} half=({r.get('hw')},{r.get('hh')}) "
              f"at ({r.get('x')},{r.get('y')}) net={r.get('net')}")
        print(f"      x[{r.get('x0')},{r.get('x1')}] y[{r.get('y0')},{r.get('y1')}]")

    print(f"\n=== 在中心+100 框内余量 <11.8mil 的焊盘：{res.get('badCount')} 个 ===")
    for r in (res.get("badUnder120") or [])[:10]:
        print("  ", r)

    print("\n=== 外沿 bbox + 不同边距 ===")
    for st in (res.get("stages") or []):
        print(f"  M={st.get('margin')}mil size={st.get('sizeMm')} DRC={st.get('drcTotal')} "
              f"{'✓' if st.get('drcTotal') == 0 else ''} {st.get('first') or ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

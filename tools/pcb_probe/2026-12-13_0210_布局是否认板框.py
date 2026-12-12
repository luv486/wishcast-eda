# -*- coding: utf-8 -*-
"""PCB 探针第十发：`startAutoLayout` 认不认已有板框（决定能不能"锁尺寸"）。

第九发的硬结论（2026-12-13 01:35）：
  - 复位后指纹逐位回到导入态（`p96-pqxa3y` 两次 backToBase=true），
    三次布局起点完全相同 → 尺寸 21.95×20.65 / 22.60×18.22 / 22.26×21.90，指纹全不同；
  - `startAutoLayout` 源码是 `async startAutoLayout(){ rpcCall("extensionApi.PCB_Document.startAutoLayout") }`，
    **arity=0、无参数透传** → "传 seed"这条路在我们能触及的封装层不存在。

⇒ 布局结果由引擎内部随机决定，起点管不住。

那就只剩"给它一个更硬的约束"这条路，最省的是**先画板框再布局**：
如果引擎把已有板框当边界（尤其当板框把可用区域限死了），
尺寸就由我们的框决定，随机性退回为"框内怎么摆"。
若引擎无视板框、照旧摊开，这条路也断，只能自研确定性布局。

做法（同一块新板，两组，起点相同）：
  G1 不画框 → autoLayout → 布局 bbox 相对参照框 R 的位置
  复位（指纹必须回到基准，否则作废）
  G2 先画 R（960×960mil ≈ 24.4mm，覆盖 G1 实测最大尺寸 22.60×21.90 并留边）
     → autoLayout → 布局是否落在 R 内、框还在不在

判据（先说死，免得事后找理由）：
  G2 布局 bbox 完全落在 R 内（含 50mil 容差）且框仍在 → **认框**，可用来锁尺寸；
  布局明显跑出 R 或框被删 → 不认框。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "fddb6b1052df436ab216f03cab02d129"
SCH_UUID = "c01e6e8aa21db3d5"
OUT_DIR = Path("D:/ai_work/projects/jlc-eda-agent/tools/pcb_probe/2026-12-13_0210")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);

const openOk = async () => {
  for (let a = 0; a < 5; a++) {
    try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
    for (let i = 0; i < 10; i++) {
      try { if (await eda.dmt_Project.waitForReady()) return true; } catch (e) {}
      await sleep(800);
    }
  }
  return false;
};
if (!(await openOk())) { out.error = '工程打不开'; return out; }

let pcbUuid = null, boardName = null;
try {
  pcbUuid = await eda.dmt_Pcb.createPcb();
  await eda.dmt_Project.waitForReady();
  boardName = await eda.dmt_Board.createBoard(%SCH%, pcbUuid);
  await eda.dmt_Project.waitForReady();
  const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
  const imported = peelVal(await eda.pcb_Document.importChanges(undefined, true)) || false;
  if (!imported) { out.error = '导入失败'; return out; }
  out.pre = { pcbUuid, boardName, imported };
} catch (e) { out.error = '建板/导入异常：' + errStr(e); return out; }
await sleep(1200);

const padBBox = async () => {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  const xs = [], ys = [];
  for (const p of pads) {
    let x = null, y = null;
    try { x = (typeof p.x === 'number') ? p.x : p.getState_X(); } catch (e) {}
    try { y = (typeof p.y === 'number') ? p.y : p.getState_Y(); } catch (e) {}
    if (typeof x !== 'number' || typeof y !== 'number') continue;
    xs.push(x); ys.push(y);
  }
  if (!xs.length) return null;
  return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
};
const fpOf = async () => {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  const list = [];
  for (const p of pads) {
    let x = null, y = null;
    try { x = (typeof p.x === 'number') ? p.x : p.getState_X(); } catch (e) {}
    try { y = (typeof p.y === 'number') ? p.y : p.getState_Y(); } catch (e) {}
    if (typeof x !== 'number' || typeof y !== 'number') continue;
    list.push([x, y]);
  }
  let hsh = 5381;
  const s = list.map(v => (v[0] | 0) + ',' + (v[1] | 0)).sort().join(';');
  for (let i = 0; i < s.length; i++) hsh = ((hsh << 5) + hsh + s.charCodeAt(i)) % 0x7fffffff;
  return 'p' + list.length + '-' + hsh.toString(36);
};
const readComps = async () => {
  const cs = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
  const rows = [];
  for (const c of cs) {
    let x = null, y = null, rot = 0, des = null;
    try { x = c.getState_X(); } catch (e) {}
    try { y = c.getState_Y(); } catch (e) {}
    try { rot = Number(c.getState_Rotation()) || 0; } catch (e) {}
    try { des = c.getState_Designator ? c.getState_Designator() : (c.designator || null); } catch (e) {}
    rows.push({ des: des, x: x, y: y, rot: rot });
  }
  return rows;
};
const baseline = await readComps();
const baseBBox = await padBBox();
const baseFp = await fpOf();
out.base = { fp: baseFp, bbox: baseBBox, n: baseline.length };

// 板框图元盘点。字段名不猜：把可能的都读出来，原样返回。
const outlineCount = async () => {
  try {
    const all = peelVal(await eda.pcb_PrimitivePolyline.getAll()) || [];
    const rows = [];
    for (const p of all) {
      let lay = null;
      try { lay = p.getState_Layer ? p.getState_Layer() : (p.layer !== undefined ? p.layer : p.layerId); } catch (e) {}
      rows.push(lay);
    }
    return { total: all.length, layers: rows, outline: rows.filter(v => Number(v) === 11).length };
  } catch (e) { return { err: errStr(e) }; }
};

const runLayout = async (tag) => {
  const t0 = Date.now();
  let job = null;
  try {
    const h = peelVal(await eda.pcb_Document.startAutoLayout());
    job = h && h.jobId;
  } catch (e) { return { tag, err: errStr(e) }; }
  if (!job) return { tag, err: 'no jobId' };
  let state = null;
  for (let i = 0; i < 120; i++) {
    await sleep(1500);
    try {
      const st = peelVal(await eda.pcb_Document.getAutoJobStatus(job));
      if (!st) continue;
      state = st.state;
      if (state === 'completed' || state === 'failed' || state === 'canceled') break;
    } catch (e) {}
  }
  await sleep(1200);
  const bb = await padBBox();
  return { tag, job, state, ms: Date.now() - t0, fp: await fpOf(), bbox: bb,
           sizeMm: bb ? [((bb[2] - bb[0]) * 0.0254).toFixed(2),
                         ((bb[3] - bb[1]) * 0.0254).toFixed(2)] : null,
           outline: await outlineCount() };
};

const restore = async () => {
  const cs = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
  const byDes = {};
  for (const b of baseline) if (b.des) byDes[b.des] = b;
  let moved = 0, missed = 0;
  for (const c of cs) {
    let des = null;
    try { des = c.getState_Designator ? c.getState_Designator() : (c.designator || null); } catch (e) {}
    const b = des ? byDes[des] : null;
    if (!b) { missed++; continue; }
    try {
      c.setState_X(b.x); c.setState_Y(b.y);
      if (typeof c.setState_Rotation === 'function') c.setState_Rotation(b.rot);
      if (typeof c.done === 'function') await c.done();
      moved++;
    } catch (e) { missed++; }
  }
  await sleep(1500);
  const fp = await fpOf();
  return { moved, missed, fp, backToBase: (fp === baseFp) };
};

// ---- G1：不画框 ----
out.g1 = await runLayout('G1');
const rs1 = await restore();
out.restore1 = rs1;
if (!rs1.backToBase) { out.abort = 'G1 后复位失败，实验作废'; }

// ---- 画固定框 R：以导入 bbox 中心为中心，960×960mil（≈24.4mm）----
let R = null, drew = false;
if (!out.abort && baseBBox) {
  const cx = (baseBBox[0] + baseBBox[2]) / 2, cy = (baseBBox[1] + baseBBox[3]) / 2;
  R = [cx - 480, cy - 480, cx + 480, cy + 480];
  try {
    const polygon = eda.pcb_MathPolygon.createPolygon(
      [R[0], R[1], 'L', R[2], R[1], R[2], R[3], R[0], R[3], R[0], R[1]]);
    drew = !!peelVal(await eda.pcb_PrimitivePolyline.create('', 11, polygon, 0.2, false));
  } catch (e) { out.drawErr = errStr(e); }
  out.frame = { rect: R, drew, mm: [(R[2] - R[0]) * 0.0254, (R[3] - R[1]) * 0.0254],
                outlineBefore: await outlineCount() };
}

// ---- G2：有框后布局 ----
if (drew && !out.abort) {
  const g2 = await runLayout('G2');
  out.g2 = g2;
  const bb = g2.bbox;
  if (bb && R) {
    const TOL = 50;
    out.g2.inside = {
      overLeft: Math.round(bb[0] - R[0]), overBottom: Math.round(bb[1] - R[1]),
      overRight: Math.round(R[2] - bb[2]), overTop: Math.round(R[3] - bb[3]),
      // 正数 = 还在框内，负数 = 溢出框外（mil）
      fullyInside: (bb[0] >= R[0] - TOL && bb[1] >= R[1] - TOL &&
                    bb[2] <= R[2] + TOL && bb[3] <= R[3] + TOL),
    };
  }
  // 布局后框还在不在（引擎若把它删了，"锁尺寸"就不成立）
  out.g2.outlineAfter = await outlineCount();
}

out.verdict = {
  g1SizeMm: out.g1 && out.g1.sizeMm,
  g2SizeMm: out.g2 && out.g2.sizeMm,
  restoreOk: !!(out.restore1 && out.restore1.backToBase),
  frameKept: !!(out.g2 && out.g2.outlineAfter && out.g2.outlineAfter.outline >= 1),
  layoutInsideFrame: !!(out.g2 && out.g2.inside && out.g2.inside.fullyInside),
};

try { await eda.dmt_Project.waitForReady().catch(() => false);
  await eda.dmt_Board.deleteBoard(boardName); } catch (e) {}
try { await eda.dmt_Project.waitForReady().catch(() => false);
  await eda.dmt_Pcb.deletePcb(pcbUuid); } catch (e) {}

return out;
"""

CODE = CODE.replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%SCH%", json.dumps(SCH_UUID))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=600)
    finally:
        b.close_session(sid)
    (OUT_DIR / "probe10_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for k in ["pre", "base", "frame", "g1", "restore1", "g2", "verdict",
              "abort", "drawErr", "error"]:
        v = res.get(k)
        if v is not None:
            print(f"{k}: {json.dumps(v, ensure_ascii=False)[:600]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""PCB 探针第十一发：`startAutoLayout` 遇板框是「放不下」还是「有框就不干」。

第十发结果（2026-12-13 02:10，`2026-12-13_0210/probe10_result.json`）：
  - G1 无框：布局成功 25.11×20.67mm，指纹 `p96--e81itx`；
  - 复位回基准 `p96-pqxa3y`（backToBase=true）；
  - 画 24.384×24.384mm 板框（layer 11，`outlineBefore=1`）后再 `startAutoLayout`：
    **抛异常**，`errStr` 得到字符串 `"undefined"`（e 本身就是 undefined，连 message 都没有）；
  - 布局没跑，框仍在（`outlineAfter.total=1`）。

这个失败有两种解释，处置完全相反：
  A. **框太小放不下**（G1 实测 25.11mm 宽 > 框 24.384mm）→ 说明它把框当**硬边界**，
     那"先画定尺寸框"就能锁死尺寸，随机性只剩框内怎么摆。这是好消息。
  B. **有框就不干**（无论多大）→ 锁尺寸得换路子（自研布局）。

复测三组，起点都是同一份复位（每次都校验指纹回到基准，不回到就作废）：
  A 组 24.4mm 框  —— 复现失败（确认上次不是偶发）
  B 组 40.0mm 框  —— 宽松，看能否成功、布局是否落在框内
  C 组 40.0mm 框搬到远处（离器件初位置 3000mil）—— 若 B 成功 C 也成功但布局跟着框走，
       说明框是"布局区域"；若 C 失败，说明框必须罩住器件。

判据：
  B 成功且布局落在框内 → **认框**（硬边界），锁尺寸方案成立。A 组失败即"框太小"的证据。
  B 也失败 → 不认框，转自研确定性布局。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "fddb6b1052df436ab216f03cab02d129"
SCH_UUID = "c01e6e8aa21db3d5"
OUT_DIR = Path("D:/ai_work/projects/jlc-eda-agent/tools/pcb_probe/2026-12-13_0225")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
// 上一发只拿到 "undefined"，因为 e 本身是 undefined。这次把能拿到的都留下。
const errStr = (e) => {
  try {
    if (e === undefined) return 'thrown:undefined';
    if (e === null) return 'thrown:null';
    if (typeof e === 'string') return 'thrown:string:' + e.slice(0, 160);
    const m = (e && e.message) ? String(e.message) : null;
    const n = (e && e.name) ? String(e.name) : null;
    const c = (e && e.code) ? String(e.code) : null;
    let j = '';
    try { j = JSON.stringify(e).slice(0, 200); } catch (x) {}
    return 'obj:' + [n, c, m, j].filter(Boolean).join('|').slice(0, 240);
  } catch (x) { return 'errStr failed'; }
};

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
const outlineCount = async () => {
  try {
    const all = peelVal(await eda.pcb_PrimitivePolyline.getAll()) || [];
    let n = 0;
    for (const p of all) {
      let lay = null;
      try { lay = p.getState_Layer ? p.getState_Layer() : (p.layer !== undefined ? p.layer : p.layerId); } catch (e) {}
      if (Number(lay) === 11) n++;
    }
    return n;
  } catch (e) { return null; }
};
// 删掉全部板框（换组实验前必须清，否则框会叠加）
const clearOutlines = async () => {
  try {
    const all = peelVal(await eda.pcb_PrimitivePolyline.getAll()) || [];
    let n = 0;
    for (const p of all) {
      let lay = null;
      try { lay = p.getState_Layer ? p.getState_Layer() : (p.layer !== undefined ? p.layer : p.layerId); } catch (e) {}
      if (Number(lay) !== 11) continue;
      try {
        if (typeof p.remove === 'function') { await p.remove(); n++; }
        else if (typeof p.delete === 'function') { await p.delete(); n++; }
      } catch (e) {}
    }
    return n;
  } catch (e) { return null; }
};

const baseline = await readComps();
const baseBBox = await padBBox();
const baseFp = await fpOf();
out.base = { fp: baseFp, bbox: baseBBox, n: baseline.length, outlines: await outlineCount() };
const cx0 = (baseBBox[0] + baseBBox[2]) / 2, cy0 = (baseBBox[1] + baseBBox[3]) / 2;

const drawFrame = async (mm, dx) => {
  const half = (mm * 1000 / 25.4) / 2;
  const cx = cx0 + (dx || 0), cy = cy0;
  const R = [cx - half, cy - half, cx + half, cy + half];
  try {
    const polygon = eda.pcb_MathPolygon.createPolygon(
      [R[0], R[1], 'L', R[2], R[1], R[2], R[3], R[0], R[3], R[0], R[1]]);
    const ok = !!peelVal(await eda.pcb_PrimitivePolyline.create('', 11, polygon, 0.2, false));
    return { ok, rect: R };
  } catch (e) { return { ok: false, rect: R, err: errStr(e) }; }
};

const runLayout = async (tag) => {
  const t0 = Date.now();
  let job = null, startErr = null;
  try {
    const h = peelVal(await eda.pcb_Document.startAutoLayout());
    job = h && h.jobId;
  } catch (e) { startErr = errStr(e); }
  if (!job) return { tag, startErr, job: null, state: null, ms: Date.now() - t0 };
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
           outlines: await outlineCount() };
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

const insideOf = (bb, R) => {
  if (!bb || !R) return null;
  const TOL = 50;
  return {
    overLeft: Math.round(bb[0] - R[0]), overBottom: Math.round(bb[1] - R[1]),
    overRight: Math.round(R[2] - bb[2]), overTop: Math.round(R[3] - bb[3]),
    fullyInside: (bb[0] >= R[0] - TOL && bb[1] >= R[1] - TOL &&
                  bb[2] <= R[2] + TOL && bb[3] <= R[3] + TOL),
  };
};

// ---- A 组：24.4mm 框（复现上一发的失败）----
const A = await drawFrame(24.384, 0);
out.groupA = { frame: A };
if (A.ok) { await sleep(1500); out.groupA.layout = await runLayout('A24'); }
out.groupA.after = { outlines: await outlineCount() };
await clearOutlines();
await sleep(800);

// ---- B 组：40mm 框（宽松），起点复位 ----
const rs = await restore();
out.restoreBeforeB = rs;
const B = await drawFrame(40.0, 0);
out.groupB = { frame: B };
if (B.ok && rs.backToBase) {
  await sleep(1500);
  out.groupB.layout = await runLayout('B40');
  out.groupB.inside = insideOf(out.groupB.layout.bbox, B.rect);
}
out.groupB.after = { outlines: await outlineCount() };
await clearOutlines();

// ---- C 组：40mm 框搬到 +3000mil（离器件很远），起点复位 ----
const rs2 = await restore();
out.restoreBeforeC = rs2;
const C = await drawFrame(40.0, 3000);
out.groupC = { frame: C };
if (C.ok && rs2.backToBase) {
  await sleep(1500);
  out.groupC.layout = await runLayout('C40far');
  out.groupC.inside = insideOf(out.groupC.layout.bbox, C.rect);
}
out.groupC.after = { outlines: await outlineCount() };

out.verdict = {
  A24: out.groupA.layout ? { state: out.groupA.layout.state, err: out.groupA.layout.startErr || null,
                             sizeMm: out.groupA.layout.sizeMm } : 'not run',
  B40: out.groupB.layout ? { state: out.groupB.layout.state, err: out.groupB.layout.startErr || null,
                             sizeMm: out.groupB.layout.sizeMm, inside: out.groupB.inside } : 'not run',
  C40far: out.groupC.layout ? { state: out.groupC.layout.state, err: out.groupC.layout.startErr || null,
                                sizeMm: out.groupC.layout.sizeMm, inside: out.groupC.inside } : 'not run',
  restoresOk: !!(out.restoreBeforeB && out.restoreBeforeB.backToBase &&
                 out.restoreBeforeC && out.restoreBeforeC.backToBase),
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
        res = b.invoke(sid, CODE, timeout=900)
    finally:
        b.close_session(sid)
    (OUT_DIR / "probe11_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for k in ["pre", "base", "groupA", "restoreBeforeB", "groupB",
              "restoreBeforeC", "groupC", "verdict", "error"]:
        v = res.get(k)
        if v is not None:
            print(f"{k}: {json.dumps(v, ensure_ascii=False)[:700]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

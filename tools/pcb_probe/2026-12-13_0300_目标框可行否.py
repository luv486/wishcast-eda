# -*- coding: utf-8 -*-
"""PCB 探针第十三发：基线 P75 的目标框（34.15×33.23mm）装不装得下。

为什么单独测：2026-12-13 v20 用中位数框 33.13×32.89 真机跑到 600s 被砍、产物为空。
中位数意味着**一半历史板比它大**，框太小则引擎在框里原地挣扎（轮询吃满）。
所以定框改用 P75（34.15×33.23），本发只验一件事：
    这个框里，布局能否在 **75s（50 次轮询）** 内完成，并落在框内。

判据（先说死）：
  state=completed 且 bbox 四边都在框内（容差 50mil）→ 目标框可用，进真机。
  超时（state 停在 running/其他）或跑出框 → 框仍偏小，需要再抬目标或加放宽档。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "fddb6b1052df436ab216f03cab02d129"
SCH_UUID = "c01e6e8aa21db3d5"
FRAME_MM = [34.15, 33.23]     # 与基线 sizeP75Mm 一致
OUT_DIR = Path("D:/ai_work/projects/jlc-eda-agent/tools/pcb_probe/2026-12-13_0300")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => {
  try {
    if (e === undefined) return 'thrown:undefined';
    if (typeof e === 'string') return 'thrown:string:' + e.slice(0, 160);
    const m = (e && e.message) ? String(e.message) : null;
    let j = ''; try { j = JSON.stringify(e).slice(0, 200); } catch (x) {}
    return 'obj:' + [m, j].filter(Boolean).join('|').slice(0, 240);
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

const bb0 = await padBBox();
const cx = (bb0[0] + bb0[2]) / 2, cy = (bb0[1] + bb0[3]) / 2;
const hw = (%W% / 0.0254) / 2, hh = (%H% / 0.0254) / 2;
const R = [cx - hw, cy - hh, cx + hw, cy + hh];
let drew = false;
try {
  const polygon = eda.pcb_MathPolygon.createPolygon(
    [R[0], R[1], 'L', R[2], R[1], R[2], R[3], R[0], R[3], R[0], R[1]]);
  drew = !!peelVal(await eda.pcb_PrimitivePolyline.create('', 11, polygon, 0.2, false));
} catch (e) { out.drawErr = errStr(e); }
out.frame = { rect: R.map(v => Math.round(v)), mm: [%W%, %H%] };
if (!drew) return out;
await sleep(1200);

const t0 = Date.now();
let job = null, startErr = null;
try {
  const h = peelVal(await eda.pcb_Document.startAutoLayout());
  job = h && h.jobId;
} catch (e) { startErr = errStr(e); }
out.layout = { job, startErr };
if (job) {
  let state = null, progress = 0, polls = 0;
  for (let i = 0; i < 50; i++) {      // 75s 上限：无框 10~15s、40mm 框 12s
    await sleep(1500);
    polls++;
    try {
      const st = peelVal(await eda.pcb_Document.getAutoJobStatus(job));
      if (!st) continue;
      state = st.state; progress = st.progress;
      if (state === 'completed' || state === 'failed' || state === 'canceled') break;
    } catch (e) {}
  }
  await sleep(1500);
  const bb = await padBBox();
  out.layout.state = state; out.layout.progress = progress;
  out.layout.polls = polls; out.layout.ms = Date.now() - t0;
  out.layout.sizeMm = bb ? [((bb[2] - bb[0]) * 0.0254).toFixed(2),
                            ((bb[3] - bb[1]) * 0.0254).toFixed(2)] : null;
  if (bb) {
    const TOL = 50;
    out.layout.inside = {
      overLeft: Math.round(bb[0] - R[0]), overBottom: Math.round(bb[1] - R[1]),
      overRight: Math.round(R[2] - bb[2]), overTop: Math.round(R[3] - bb[3]),
      fullyInside: (bb[0] >= R[0] - TOL && bb[1] >= R[1] - TOL &&
                    bb[2] <= R[2] + TOL && bb[3] <= R[3] + TOL),
    };
  }
}

out.verdict = {
  layoutState: out.layout.state, ms: out.layout.ms, polls: out.layout.polls,
  sizeMm: out.layout.sizeMm,
  fullyInside: !!(out.layout.inside && out.layout.inside.fullyInside),
  usable: out.layout.state === 'completed' &&
          !!(out.layout.inside && out.layout.inside.fullyInside),
};

try { await eda.dmt_Project.waitForReady().catch(() => false);
  await eda.dmt_Board.deleteBoard(boardName); } catch (e) {}
try { await eda.dmt_Project.waitForReady().catch(() => false);
  await eda.dmt_Pcb.deletePcb(pcbUuid); } catch (e) {}
return out;
"""

CODE = (CODE.replace("%PROJECT%", json.dumps(PROJECT_UUID))
            .replace("%SCH%", json.dumps(SCH_UUID))
            .replace("%W%", str(FRAME_MM[0])).replace("%H%", str(FRAME_MM[1])))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=300)
    finally:
        b.close_session(sid)
    (OUT_DIR / "probe13_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for k in ["frame", "layout", "verdict", "drawErr", "error"]:
        v = res.get(k)
        if v is not None:
            print(f"{k}: {json.dumps(v, ensure_ascii=False)[:500]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

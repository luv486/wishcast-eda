# -*- coding: utf-8 -*-
"""PCB 探针第十二发（最小版）：只测一件 —— 足够大的板框存在时，布局跑不跑。

上一发（`2026-12-13_0225_板框大小对照.py`）三组一起跑，**超时 900s 作废**
（`REQUEST_TIMEOUT`，`executionState=UNKNOWN_OR_STILL_RUNNING`）。教训：
探针把多个可能长时间挂起的作业串在一个 invoke 里，等于一个坏样本毁掉全部证据。
这一发只留决定性的那一组，并给轮询设硬上限。

已知事实：
  - 无框时布局正常（探针9：三次 10~15s 完成）；
  - 24.384mm 框（比无框实测 25.11mm 还窄）时 `startAutoLayout` **抛异常**，
    `errStr` 只拿到 `"undefined"`（e 本身是 undefined）；
  - 无框三次布局起点逐位相同仍三异 ⇒ 引擎内部随机，seed 无参可传。

要判的那一件事：那个失败是"框太小放不下"，还是"有框就不干"？
  框放大到 40mm（比实测最大边 25.11mm 宽 15mm）：
    跑成功且布局落在框内 → 认框（硬边界），可用"先定框"锁死板子外形；
    仍抛异常             → 有框就拒，锁尺寸只能走自研布局。

轮询上限 60×1.5s=90s：够跑完（无框实测 10~15s，带框更慢也不会到 90s）；
到点还 running 也如实记下来（`state=running` + 耗时），那不是失败，是"慢"。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "fddb6b1052df436ab216f03cab02d129"
SCH_UUID = "c01e6e8aa21db3d5"
OUT_DIR = Path("D:/ai_work/projects/jlc-eda-agent/tools/pcb_probe/2026-12-13_0230")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => {
  try {
    if (e === undefined) return 'thrown:undefined';
    if (e === null) return 'thrown:null';
    if (typeof e === 'string') return 'thrown:string:' + e.slice(0, 160);
    const m = (e && e.message) ? String(e.message) : null;
    let j = '';
    try { j = JSON.stringify(e).slice(0, 200); } catch (x) {}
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

const baseBBox = await padBBox();
out.base = { bbox: baseBBox, outlines: await outlineCount() };
const cx = (baseBBox[0] + baseBBox[2]) / 2, cy = (baseBBox[1] + baseBBox[3]) / 2;
const half = (40.0 * 1000 / 25.4) / 2;     // 40mm 见方
const R = [cx - half, cy - half, cx + half, cy + half];
let drew = false;
try {
  const polygon = eda.pcb_MathPolygon.createPolygon(
    [R[0], R[1], 'L', R[2], R[1], R[2], R[3], R[0], R[3], R[0], R[1]]);
  drew = !!peelVal(await eda.pcb_PrimitivePolyline.create('', 11, polygon, 0.2, false));
} catch (e) { out.drawErr = errStr(e); }
out.frame = { rect: R, drew, mm: (half * 2 * 0.0254).toFixed(2) };
if (!drew) return out;
await sleep(1500);
out.frameOutlines = await outlineCount();

// ---- 唯一一组：40mm 框内布局 ----
const t0 = Date.now();
let job = null, startErr = null;
try {
  const h = peelVal(await eda.pcb_Document.startAutoLayout());
  job = h && h.jobId;
} catch (e) { startErr = errStr(e); }
out.layout = { job, startErr };
if (job) {
  let state = null, progress = 0, polls = 0;
  for (let i = 0; i < 60; i++) {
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
  out.layout.state = state;
  out.layout.progress = progress;
  out.layout.polls = polls;
  out.layout.ms = Date.now() - t0;
  out.layout.bbox = bb;
  out.layout.sizeMm = bb ? [((bb[2] - bb[0]) * 0.0254).toFixed(2),
                            ((bb[3] - bb[1]) * 0.0254).toFixed(2)] : null;
  out.layout.outlinesAfter = await outlineCount();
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
  drew: drew,
  layoutRan: !!(out.layout && out.layout.job && out.layout.startErr == null),
  layoutState: out.layout ? out.layout.state : null,
  startErr: out.layout ? out.layout.startErr : null,
  sizeMm: out.layout ? out.layout.sizeMm : null,
  fullyInside: !!(out.layout && out.layout.inside && out.layout.inside.fullyInside),
  frameKept: !!(out.layout && out.layout.outlinesAfter >= 1),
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
        res = b.invoke(sid, CODE, timeout=420)
    finally:
        b.close_session(sid)
    (OUT_DIR / "probe12_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for k in ["pre", "base", "frame", "frameOutlines", "layout", "verdict",
              "drawErr", "error"]:
        v = res.get(k)
        if v is not None:
            print(f"{k}: {json.dumps(v, ensure_ascii=False)[:700]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

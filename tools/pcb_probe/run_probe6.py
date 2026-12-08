# -*- coding: utf-8 -*-
"""PCB 探针第六发：全闭环——autoLayout 作业 → 板框 → autoRouting → DRC → Gerber。

学习来源（社区成功案例）：
- 官方文档站 prodocs.lceda.cn：startAutoLayout 作业模型（轮询 getAutoJobStatus），
  autoRouting 900s 硬上限、结果含布通率
- 社区 agent skill（github ParticleG/omp-config easyeda-api）：
  PCB 单位=mil / 原理图=0.01inch（与我们 GKO 实测一致）；修改图元用
  get→toAsync→setState→done；操作前用 dmt_SelectControl 校验文档类型
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "534c8f8685174a1dba13f0ff0033967d"
SCH_UUID = "88f6735453474881"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);

// ---- 0) 开工程 + 建 PCB + 关联 + 打开 + 导入（前五发已验证）----
let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
  for (let i = 0; i < 10; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
  if (!opened) await sleep(1500);
}
if (!opened) { out.error = '工程打不开'; return out; }
const pcbUuid = await eda.dmt_Pcb.createPcb();
await eda.dmt_Project.waitForReady();
const boardName = await eda.dmt_Board.createBoard(%SCH%, pcbUuid);
await eda.dmt_Project.waitForReady();
const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
const imported = peelVal(await eda.pcb_Document.importChanges(undefined, true)) || false;
out.pre = { pcbUuid, boardName, imported };
if (!imported) { out.error = '导入失败'; return out; }

// ---- 1) 自动布局（作业模型：startAutoLayout → 轮询）----
let layoutJob = null;
try {
  const h = peelVal(await eda.pcb_Document.startAutoLayout());
  layoutJob = h && h.jobId;
} catch (e) { out.layoutErr = errStr(e); }
out.layoutJob = layoutJob;

let layoutState = null, layoutProgress = 0;
if (layoutJob) {
  for (let i = 0; i < 120; i++) {
    await sleep(1500);
    try {
      const st = peelVal(await eda.pcb_Document.getAutoJobStatus(layoutJob));
      if (!st) continue;
      layoutState = st.state; layoutProgress = st.progress;
      if (st.state === 'completed' || st.state === 'failed' || st.state === 'canceled') break;
    } catch (e) {}
  }
}
out.layout = { state: layoutState, progress: layoutProgress };

// ---- 2) 布局后焊盘 bbox（确定板框范围，单位 mil）----
let bbox = null;
try {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  const xs = pads.map(p => p.x).filter(v => typeof v === 'number');
  const ys = pads.map(p => p.y).filter(v => typeof v === 'number');
  if (xs.length) bbox = {
    x0: Math.min(...xs), y0: Math.min(...ys),
    x1: Math.max(...xs), y1: Math.max(...ys), pads: pads.length };
} catch (e) { out.bboxErr = errStr(e); }
out.bbox = bbox;

// ---- 3) 画板框（Polyline，bbox 外扩 100mil）----
let outlineOk = false;
if (bbox) {
  const M = 100;
  const X0 = bbox.x0 - M, Y0 = bbox.y0 - M, X1 = bbox.x1 + M, Y1 = bbox.y1 + M;
  try {
    const polygon = eda.pcb_MathPolygon.createPolygon(
      [X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0]);
    const pl = peelVal(await eda.pcb_PrimitivePolyline.create('', 11, polygon, 0.2, false));
    outlineOk = !!pl;
    out.outline = { ok: outlineOk, rect: [X0, Y0, X1, Y1] };
  } catch (e) { out.outline = { ok: false, err: errStr(e) }; }
}

// ---- 4) 自动布线（同步接口，900s 内部硬上限；小板应该很快）----
let routing = null;
const t0 = Date.now();
try {
  const r = peelVal(await eda.pcb_Document.autoRouting());
  routing = { success: r && r.success,
    done: r && r.successNetsCount, total: r && r.totalNetsCount,
    failed: r && r.failedNets, ms: r && r.duration, wallMs: Date.now() - t0 };
} catch (e) { routing = { err: errStr(e), wallMs: Date.now() - t0 }; }
out.routing = routing;

// ---- 5) DRC ----
let drc = null;
try {
  const r = peelVal(await eda.pcb_Drc.check(false, false, true));
  drc = Array.isArray(r) ? r.map(g => ({ name: g.name, count: (g.list || []).length })) : r;
} catch (e) { drc = errStr(e); }
out.drc = drc;

// ---- 6) Gerber ----
let gerber = { ok: false };
try {
  await eda.pcb_Document.save();
  await sleep(1500);
  const f = peelVal(await eda.pcb_ManufactureData.getGerberFile('probe6_full', false));
  if (f) {
    const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
      'D:/ai_work/tmp/pcb_probe/probe6_full.zip', f)) || false;
    gerber = { ok: true, size: f.size, saved };
  }
} catch (e) { gerber = { err: errStr(e) }; }
out.gerber = gerber;

// ---- 7) 清理 ----
try { await eda.dmt_Project.waitForReady().catch(() => false);
  await eda.dmt_Board.deleteBoard(boardName); } catch (e) {}
try { await eda.dmt_Project.waitForReady().catch(() => false);
  await eda.dmt_Pcb.deletePcb(pcbUuid); } catch (e) {}
out.verdict = (layoutState === 'completed' && outlineOk && routing &&
               routing.done > 0 && gerber.ok) ? 'PASS' : 'PARTIAL';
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

    (OUT_DIR / "probe6_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for k in ["verdict", "pre", "layoutJob", "layout", "bbox", "outline", "routing", "drc", "gerber"]:
        v = res.get(k)
        if v is not None:
            print(f"{k}: {json.dumps(v, ensure_ascii=False)[:220]}")
    for k in ["layoutErr", "bboxErr", "error"]:
        if res.get(k):
            print(f"!! {k}: {res[k]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

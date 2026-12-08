# -*- coding: utf-8 -*-
"""PCB 探针第四发：Line 官方示例原样复刻 + Polyline(板框矩形) 替代路径。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "534c8f8685174a1dba13f0ff0033967d"
SCH_UUID = "88f6735453474881"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

CODE = r"""
const out = { variants: [] };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 160);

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
out.pre = { imported };
if (!imported) { out.error = '导入失败'; return out; }

// ---- A: Line 官方示例逐字复刻（顶层铜，宽10，坐标 2000+）----
{
  const r = { tag: 'A_line_官方逐字', created: false, err: null };
  try {
    const x = 2000 + Math.floor(Math.random() * 100000);
    const y = 2000 + Math.floor(Math.random() * 100000);
    const line = peelVal(await eda.pcb_PrimitiveLine.create('', 1, x, y, x + 600, y, 10, false));
    r.created = !!line;
    if (line && line.getState_PrimitiveId) {
      r.id = line.getState_PrimitiveId();
      await eda.pcb_PrimitiveLine.delete([r.id]).catch(() => {});
    }
  } catch (e) { r.err = errStr(e); }
  out.variants.push(r);
}

// ---- B: Polyline 官方示例逐字复刻（顶层铜）----
{
  const r = { tag: 'B_polyline_官方逐字', created: false, err: null };
  try {
    const x = 2000 + Math.floor(Math.random() * 100000);
    const y = 2000 + Math.floor(Math.random() * 100000);
    const polygon = eda.pcb_MathPolygon.createPolygon([x, y, 'L', x + 500, y, x + 500, y + 300]);
    const pl = peelVal(await eda.pcb_PrimitivePolyline.create('', 1, polygon, 10, false));
    r.created = !!pl;
    if (pl && pl.getState_PrimitiveId) {
      r.id = pl.getState_PrimitiveId();
      await eda.pcb_PrimitivePolyline.delete([r.id]).catch(() => {});
    }
  } catch (e) { r.err = errStr(e); }
  out.variants.push(r);
}

// ---- C: Polyline 画板框矩形（BOARD_OUTLINE=11，包住导入元件 1080,-370 ~ 1260,-320）----
let outlinePolyline = null;
{
  const r = { tag: 'C_polyline_板框矩形', created: false, err: null, layerCount: null };
  try {
    const X0 = 1080, Y0 = -370, X1 = 1260, Y1 = -320;
    const polygon = eda.pcb_MathPolygon.createPolygon(
      [X0, Y0, 'L', X1, Y0, X1, Y1, X0, Y1, X0, Y0]);
    const pl = peelVal(await eda.pcb_PrimitivePolyline.create('', 11, polygon, 0.2, false));
    r.created = !!pl;
    if (pl) {
      outlinePolyline = pl;
      r.id = pl.getState_PrimitiveId ? pl.getState_PrimitiveId() : null;
    }
  } catch (e) { r.err = errStr(e); }
  try {
    const pls = peelVal(await eda.pcb_PrimitivePolyline.getAll(undefined, 11)) || [];
    r.layerCount = pls.length;
  } catch (e) { r.layerCount = 'ERR:' + errStr(e); }
  out.variants.push(r);
}

// ---- D: 板框生效验证——zoomToBoardOutline + 导 Gerber 看板框 ----
if (outlinePolyline) {
  let zoom = null;
  try { zoom = peelVal(await eda.pcb_Document.zoomToBoardOutline()); } catch (e) { zoom = errStr(e); }
  let gerber = { ok: false };
  try {
    await eda.pcb_Document.save();
    await sleep(1500);
    const f = peelVal(await eda.pcb_ManufactureData.getGerberFile('probe4', false));
    if (f) {
      const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
        'D:/ai_work/tmp/pcb_probe/probe4.zip', f)) || false;
      gerber = { ok: true, size: f.size, saved };
    }
  } catch (e) { gerber = { err: errStr(e) }; }
  out.boardOutlineCheck = { zoom, gerber };
}

// ---- 清理 ----
if (outlinePolyline && outlinePolyline.getState_PrimitiveId) {
  try { await eda.pcb_PrimitivePolyline.delete([outlinePolyline.getState_PrimitiveId()]); } catch (e) {}
}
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
        res = b.invoke(sid, CODE, timeout=300)
    finally:
        b.close_session(sid)

    (OUT_DIR / "probe4_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for v in res.get("variants", []):
        print(json.dumps(v, ensure_ascii=False)[:200])
    print("boardOutlineCheck:", json.dumps(res.get("boardOutlineCheck"), ensure_ascii=False)[:300])
    if res.get("error"):
        print("中断:", res["error"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

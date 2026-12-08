# -*- coding: utf-8 -*-
"""PCB 探针第三发：假设矩阵——命令组包裹 / save 前置 / Arc 对照 / 官方坐标量级。"""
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

const countLayer = async (layer) => {
  try {
    const ids = peelVal(await eda.pcb_PrimitiveLine.getAllPrimitiveId(undefined, layer)) || [];
    return ids.length;
  } catch (e) { return 'ERR:' + errStr(e); }
};

// ---- A: Arc 官方示例原样（对照：任何 PCB 图元 create 能不能工作）----
{
  const r = { tag: 'A_arc_官方示例', created: false, err: null };
  try {
    const x = 2000 + Math.floor(Math.random() * 100000);
    const y = 2000 + Math.floor(Math.random() * 100000);
    const arc = peelVal(await eda.pcb_PrimitiveArc.create('', 1, x, y, x + 500, y + 300, 90, 10, 1, false));
    r.created = !!arc;
    if (arc) { r.id = arc.getState_PrimitiveId ? arc.getState_PrimitiveId() : null;
      await eda.pcb_PrimitiveArc.delete([r.id]).catch(() => {}); }
  } catch (e) { r.err = errStr(e); }
  out.variants.push(r);
}

// ---- B: Line 包在命令组里 ----
{
  const r = { tag: 'B_line_命令组', created: false, err: null, layerCount: null };
  try {
    await eda.pcb_Document.beginCommandGroup('probe-outline');
    const line = peelVal(await eda.pcb_PrimitiveLine.create('', 11, 1100, -350, 1250, -350, 0.2));
    r.created = !!line;
    await eda.pcb_Document.commitCommandGroup();
  } catch (e) { r.err = errStr(e);
    try { await eda.pcb_Document.rollbackCommandGroup(); } catch (e2) {} }
  r.layerCount = await countLayer(11);
  out.variants.push(r);
}

// ---- C: 先 save 再画线 ----
{
  const r = { tag: 'C_line_save后', created: false, err: null, layerCount: null };
  try { await eda.pcb_Document.save(); await sleep(1500); } catch (e) {}
  try {
    const line = peelVal(await eda.pcb_PrimitiveLine.create('', 11, 1100, -350, 1250, -350, 0.2));
    r.created = !!line;
  } catch (e) { r.err = errStr(e); }
  r.layerCount = await countLayer(11);
  out.variants.push(r);
}

// ---- D: 命令组 + 官方量级坐标（2000+）顶层线 ----
{
  const r = { tag: 'D_line_命令组_顶层', created: false, err: null, layerCount: null };
  try {
    await eda.pcb_Document.beginCommandGroup('probe-top');
    const line = peelVal(await eda.pcb_PrimitiveLine.create('', 1, 2000, 2000, 2500, 2000, 0.2));
    r.created = !!line;
    await eda.pcb_Document.commitCommandGroup();
  } catch (e) { r.err = errStr(e);
    try { await eda.pcb_Document.rollbackCommandGroup(); } catch (e2) {} }
  r.layerCount = await countLayer(1);
  out.variants.push(r);
}

// ---- E: 命令组 + 板框层 + 大线宽（官方 GKO 线宽通常 0.1~0.3mm，试 10）----
{
  const r = { tag: 'E_line_命令组_线宽10', created: false, err: null, layerCount: null };
  try {
    await eda.pcb_Document.beginCommandGroup('probe-outline2');
    const line = peelVal(await eda.pcb_PrimitiveLine.create('', 11, 1100, -350, 1250, -350, 10));
    r.created = !!line;
    await eda.pcb_Document.commitCommandGroup();
  } catch (e) { r.err = errStr(e);
    try { await eda.pcb_Document.rollbackCommandGroup(); } catch (e2) {} }
  r.layerCount = await countLayer(11);
  out.variants.push(r);
}

// ---- 清理 ----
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

    (OUT_DIR / "probe3_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for v in res.get("variants", []):
        print(json.dumps(v, ensure_ascii=False)[:180])
    if res.get("error"):
        print("中断:", res["error"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

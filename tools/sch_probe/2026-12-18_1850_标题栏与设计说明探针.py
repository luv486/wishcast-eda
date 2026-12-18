# -*- coding: utf-8 -*-
"""探针：图纸标题栏字段、原理图/图页/工程改名、设计说明文本的接口与坐标。

要回答的问题：
  Q1 modifySchematicName / modifySchematicPageName / modifyProjectFriendlyName / modifyBoardName 是否可用、回读值
  Q2 modifySchematicPageTitleBlock 各字段（Drawed/Reviewed/Part Number/Name/Description/Version/Company）填进图后长什么样
  Q3 sch_PrimitiveText.create 的坐标/字号/对齐在 A4 图纸上的实际位置，放左下角设计说明是否压图框/元件
  Q4 DRC 是否因这些改动报错

用法: python tools/sch_probe/2026-12-18_1850_标题栏与设计说明探针.py [out_dir]
"""
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

OUT_DIR = Path(sys.argv[1] if len(sys.argv) > 1 else "D:/ai_work/tmp/sch_title_probe")
OUT_DIR.mkdir(parents=True, exist_ok=True)

CODE = r"""
const out = { steps: [] };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 300);
try {
  let warmed = false;
  for (let i = 0; i < 30; i++) {
    try {
      const u = eda.sys_Environment.getUserInfo() || {};
      await eda.dmt_Project.getAllProjectsUuid().catch(() => null);
      if (u.username) { warmed = true; break; }
    } catch (e) {}
    await sleep(800);
  }
  if (!warmed) { out.error = '未登录'; return out; }

  let uuid = null;
  for (let i = 0; i < 20 && !uuid; i++) {
    try { uuid = await eda.dmt_Project.createProject('wishcast_title_probe', undefined, undefined, undefined, 'title probe'); }
    catch (e) { out.createErr = errStr(e); await sleep(1000); }
  }
  if (!uuid) { out.error = '建工程失败'; return out; }
  out.projectUuid = String(uuid);
  await eda.dmt_Project.openProject(out.projectUuid);
  await eda.dmt_Project.waitForReady();
  let si = [];
  for (let i = 0; i < 18 && !si.length; i++) {
    try { si = peelVal(await eda.dmt_Schematic.getAllSchematicsInfo()) || []; } catch (e) {}
    if (!si.length) await sleep(700);
  }
  if (!si.length) { out.error = '无原理图'; return out; }
  const sch = si[0];
  const pg = sch.page[0];
  const base = { projectId: out.projectUuid, schematicName: sch.name, pageName: pg.name };
  const tree = await eda.dmt_EditorControl.getSplitScreenTree();
  await eda.dmt_EditorControl.openDocument(pg.uuid, (tree && tree.id) || null);
  out.docReady = await eda.dmt_EditorControl.waitForDocumentReady(pg.uuid, 25000);

  // 放一颗电阻当参照物
  const libUuid = await eda.lib_LibrariesList.getSystemLibraryUuid();
  const r = peelVal(await eda.lib_Device.getByLcscIds(['C25741'], libUuid, true));
  const arr = Array.isArray(r) ? r : (r && (r.list || r.devices)) || [];
  const dev = arr[0];
  const op = dev.otherProperty || {};
  const rr = await eda.sch_SourcePrimitiveComponent.add(Object.assign({}, base, {
    libraryUuid: dev.libraryUuid || libUuid, name: dev.name, x: 600, y: 500, designator: 'R1',
  }));
  try { await eda.sch_Document.save(); } catch (e) {}
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}

  // ---- Q1 改名 ----
  const rn = {};
  try { rn.sch = await eda.dmt_Schematic.modifySchematicName(sch.uuid, '5V转12V升压电源'); } catch (e) { rn.schErr = errStr(e); }
  try { rn.page = await eda.dmt_Schematic.modifySchematicPageName(pg.uuid, '主图'); } catch (e) { rn.pageErr = errStr(e); }
  try { rn.proj = await eda.dmt_Project.modifyProjectFriendlyName(out.projectUuid, '5V转12V升压电源（wishcast 自动生成）'); } catch (e) { rn.projErr = errStr(e); }
  let boards = [];
  try { boards = peelVal(await eda.dmt_Board.getAllBoardsInfo()) || []; } catch (e) { rn.boardsErr = errStr(e); }
  out.boards0 = boards.map(b => ({ uuid: b.uuid, name: b.name, sch: b.parentSchematicUuid || b.schematicUuid || null }));
  if (boards.length && eda.dmt_Board.modifyBoardName) {
    try { rn.board = await eda.dmt_Board.modifyBoardName(boards[0].uuid, '5V转12V升压电源'); } catch (e) { rn.boardErr = errStr(e); }
  }
  out.rename = rn;
  await eda.dmt_Project.waitForReady().catch(() => false);
  await sleep(500);

  // ---- Q2 标题栏 ----
  const tbSet = {};
  try {
    const b1 = await eda.dmt_Schematic.modifySchematicPageTitleBlock(true, {
      Drawed: { showTitle: true, showValue: true, value: 'wishcast 自动生成' },
      Reviewed: { showTitle: true, showValue: true, value: '待人工复核' },
      'Part Number': { showTitle: true, showValue: true, value: 'wishcast-20261218-1850' },
      Version: { showTitle: true, showValue: true, value: 'V1.0' },
      Name: { showTitle: true, showValue: true, value: '名称字段' },
      Description: { showTitle: true, showValue: true, value: '描述字段' },
    });
    tbSet.res = b1;
  } catch (e) { tbSet.err = errStr(e); }
  out.tbSet = tbSet;
  try { await eda.sch_Document.save(); } catch (e) {}
  await eda.dmt_Project.waitForReady().catch(() => false);
  await sleep(500);
  try {
    const pi = peelVal(await eda.dmt_Schematic.getSchematicPageInfo(pg.uuid));
    out.pageAfter = pi ? { name: pi.name, showTitleBlock: pi.showTitleBlock,
      tb: Object.fromEntries(Object.entries(pi.titleBlockData || {}).map(([k, v]) => [k, v && (v.value !== undefined ? v.value : v)])) } : null;
  } catch (e) { out.pageAfterErr = errStr(e); }
  try {
    const sInfo = (peelVal(await eda.dmt_Schematic.getAllSchematicsInfo()) || []).map(s => ({ name: s.name, boardName: s.parentBoardName }));
    out.schAfter = sInfo;
  } catch (e) { out.schAfterErr = errStr(e); }

  // ---- Q3 设计说明文本：左下角 4 行 ----
  const texts = [
    { x: 70, y: 235, s: '设计说明（wishcast 自动生成）', sz: 14, bold: true },
    { x: 70, y: 215, s: '需求：5V输入转12V输出，输出电流1A的升压模块', sz: 11, bold: false },
    { x: 70, y: 198, s: '拓扑：升压 MT3608 ｜ 输入 5V / 输出 12V / 1A', sz: 11, bold: false },
    { x: 70, y: 181, s: '主要器件：U1 MT3608 · L1 22µH · D1 SS34 · C_IN 10µF/25V · C_OUT 22µF/25V', sz: 11, bold: false },
  ];
  out.texts = [];
  for (const t of texts) {
    try {
      const obj = await eda.sch_PrimitiveText.create(t.x, t.y, t.s, 0, null, null, t.sz, t.bold, false, false, 1);
      out.texts.push({ s: t.s, ok: !!obj, id: obj && obj.getState_PrimitiveId ? obj.getState_PrimitiveId() : null });
    } catch (e) { out.texts.push({ s: t.s, err: errStr(e) }); }
  }
  try { await eda.sch_Document.save(); } catch (e) {}
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
  await sleep(1200);

  // ---- Q4 DRC ----
  try {
    const dr = peelVal(await eda.sch_Drc.check(true, false, true));
    const list = Array.isArray(dr) ? dr : ((dr && dr.errors) || []);
    const rules = {};
    for (const e of list) { const k = (e && (e.rule || e.code)) || 'unknown'; rules[k] = (rules[k] || 0) + 1; }
    out.drc = { total: list.length, rules: rules };
  } catch (e) { out.drcErr = errStr(e); }

  // ---- 导出 PNG ----
  try {
    const blob = await eda.sch_ManufactureData.getExportDocumentFile('title_probe', 'PNG', { theme: 0, lineWidth: 1 }, 'Current Schematic Page');
    if (blob && blob.arrayBuffer) {
      const buf = new Uint8Array(await blob.arrayBuffer());
      let bin = ''; const CH = 0x8000;
      for (let i = 0; i < buf.length; i += CH) bin += String.fromCharCode.apply(null, buf.subarray(i, i + CH));
      out.pngB64 = btoa(bin);
      out.pngBytes = buf.length;
    }
  } catch (e) { out.pngErr = errStr(e); }
} catch (e) {
  out.error = String(e && e.stack || e).slice(0, 500);
}
return out;
"""


def main() -> int:
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=240)
    finally:
        b.close_session(sid)
    png_b64 = res.pop("pngB64", None)
    (OUT_DIR / "result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    if png_b64:
        (OUT_DIR / "title_probe.png").write_bytes(base64.b64decode(png_b64))
    print(json.dumps(res, ensure_ascii=False, indent=1)[:7000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

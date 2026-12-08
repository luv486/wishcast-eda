# -*- coding: utf-8 -*-
"""诊断工程里的 Board / PCB / 原理图 归属关系（查"重复板子"根因）。

背景：用户目检发现工程里有 Board1 + Board1_1 两套板子（PCB1/PCB2 两个文档 + Panel1）。
d.ts 对 dmt_Pcb.createPcb 的警告原文：「本接口按 boardName 创建 PCB，不校验也不决定其
Board 归属……未经回读即假定归属已建立，会额外产生一块 Board，导致后续按名称选择
原理图或 PCB 时命中错误对象」。我们现在的流程正是 createPcb() → createBoard(SCH, pcbUuid)。

本工具只读，不改工程。

用法:
    python tools/pcb_probe/dump_boards.py <project_uuid>
"""
import json
import sys

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = sys.argv[1] if len(sys.argv) > 1 else ""

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 300);
try {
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

  // ---- 板子清单：每块 Board 关联的原理图 / PCB ----
  try {
    const boards = peelVal(await eda.dmt_Board.getAllBoardsInfo()) || [];
    out.boards = boards.map(b => ({
      name: b.name,
      schUuid: b.schematic && b.schematic.uuid,
      schName: b.schematic && b.schematic.name,
      pcbUuid: b.pcb && b.pcb.uuid,
      pcbName: b.pcb && b.pcb.name,
      pcbParentBoard: b.pcb && b.pcb.parentBoardName,
    }));
    out.boardCount = boards.length;
  } catch (e) { out.boardsErr = errStr(e); }

  // ---- 全部 PCB：游离的（parentBoardName 为空）就是问题所在 ----
  try {
    const pcbs = peelVal(await eda.dmt_Pcb.getAllPcbsInfo()) || [];
    out.pcbs = pcbs.map(p => ({
      uuid: p.uuid, name: p.name, parentBoardName: p.parentBoardName }));
    out.pcbCount = pcbs.length;
  } catch (e) { out.pcbsErr = errStr(e); }

  // ---- 全部原理图 ----
  try {
    const schs = peelVal(await eda.dmt_Schematic.getAllSchematicsInfo()) || [];
    out.schematics = schs.map(s => ({
      uuid: s.uuid, name: s.name, parentBoardName: s.parentBoardName }));
  } catch (e) { out.schErr = errStr(e); }

  // ---- 每个 PCB 的文档类型（判断哪块是空板要看图元，但切换文档后 getAll 需等就绪）----
  // 注意：上一版这里直接读 getAll() 得到全 0（两个 PCB 都是 0 图元），与 PCB2 实际有
  // 7 元件 + 94 段线矛盾——切换文档后立即读图元拿不到数据，该项不可作为判据。
  // 空板与否以 boards[].schematic 是否为 undefined 为准（无原理图的板 = 残留空板）。
  out.pcbContent = {};
  const pcbs2 = peelVal(await eda.dmt_Pcb.getAllPcbsInfo()) || [];
  for (const p of pcbs2) {
    try {
      const tabId = await eda.dmt_EditorControl.openDocument(p.uuid);
      if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
      await sleep(1500);
      const info = peelVal(await eda.dmt_SelectControl.getCurrentDocumentInfo()) || {};
      out.pcbContent[p.uuid] = { name: p.name, documentType: info.documentType };
    } catch (e) { out.pcbContent[p.uuid] = { name: p.name, err: errStr(e) }; }
  }

  // ---- Panel（拼板）----
  try {
    const panels = peelVal(await eda.dmt_Panel.getAllPanelsInfo()) || [];
    out.panels = panels.map(p => ({ uuid: p.uuid, name: p.name }));
  } catch (e) { out.panelErr = errStr(e); }
} catch (e) { out.error = errStr(e); }
return out;
""".replace("%PROJECT%", json.dumps(PROJECT_UUID))


def main() -> int:
    if not PROJECT_UUID:
        print(__doc__)
        return 2
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=300)
    finally:
        b.close_session(sid)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

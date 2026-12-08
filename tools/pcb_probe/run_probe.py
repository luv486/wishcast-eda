# -*- coding: utf-8 -*-
"""P0-1 PCB 真机探针：验证 建板→关联原理图→导入元件→板框→Gerber 全链路。

项目铁律：别猜参数，先实测。所有 API 签名均来自 api-types.d.ts 逐条核对：
- dmt_Pcb.createPcb() -> uuid
- dmt_Board.createBoard(schUuid, pcbUuid) -> 板名（文档 11276 行官方示例同款流程）
- dmt_EditorControl.openDocument(pcbUuid) / waitForDocumentReady(tabId)
- pcb_Document.importChanges(uuid?, force=true) 强制导入（跳弹窗）
- pcb_PrimitiveLine.create(net, layer, sx, sy, ex, ey, lineWidth?)，BOARD_OUTLINE=11
- pcb_Drc.check(strict, userInterface, includeVerboseError)
- pcb_ManufactureData.getGerberFile(fileName, ...) -> File | undefined
- sys_FileSystem.saveFileToFileSystem(uri, fileData, fileName)（uri 全路径或以 \\ 结尾目录）
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "534c8f8685174a1dba13f0ff0033967d"   # CH340 串口板（真机引脚复核 27/27）
SCH_UUID = "88f6735453474881"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

CODE = r"""
const out = { steps: [], errors: [] };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const step = (name, data) => { out.steps.push({ name, ...(data || {}) }); };
const fail = (name, e) => { out.errors.push({ name, error: String((e && e.message) || e).slice(0, 200) }); };
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;

// ---- 0) 打开 CH340 工程（复用 repair_only 的重试套路）----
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
step('openProject', { ok: true });

// ---- 1) 新建 PCB 文档 ----
let pcbUuid;
try {
  pcbUuid = await eda.dmt_Pcb.createPcb();
  await eda.dmt_Project.waitForReady();
} catch (e) { fail('createPcb', e); }
step('createPcb', { pcbUuid: pcbUuid || null });
if (!pcbUuid) { out.error = 'createPcb 失败'; return out; }

// ---- 2) 建板：把 CH340 原理图与新 PCB 关联 ----
let boardName;
try {
  boardName = await eda.dmt_Board.createBoard(%SCH%, pcbUuid);
  await eda.dmt_Project.waitForReady();
} catch (e) { fail('createBoard', e); }
step('createBoard', { boardName: boardName || null });
if (!boardName) { out.error = 'createBoard 失败（关联原理图被拒？）'; return out; }

// ---- 3) 打开 PCB 文档 ----
let tabId;
try {
  tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
} catch (e) { fail('openDocument', e); }
step('openPcb', { tabId: tabId || null });
if (!tabId) { out.error = 'PCB 文档打不开'; return out; }

// ---- 4) 从关联原理图强制导入（force=true 跳弹窗）----
let imported = false;
for (let a = 0; a < 3 && !imported; a++) {
  try { imported = peelVal(await eda.pcb_Document.importChanges(undefined, true)) || false; }
  catch (e) { fail('importChanges', e); await sleep(2000); }
}
step('importChanges', { imported });

// ---- 5) 数元件/引脚（核对导入是否真的有东西）----
let pinCount = null, compSample = [];
try {
  const pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPins());
  pinCount = Array.isArray(pins) ? pins.length : null;
} catch (e) { fail('getAllPins', e); }
try {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll());
  step('pads', { count: Array.isArray(pads) ? pads.length : null,
    sample: Array.isArray(pads) ? pads.slice(0, 3).map(p => ({
      x: p.x, y: p.y, net: (p.net && (p.net.name || p.net)) || null })) : [] });
} catch (e) { fail('getAllPads', e); }
step('components', { pinCount });

// ---- 6) 画板框（BOARD_OUTLINE = 11，矩形 90x60mm）----
const X0 = 30, Y0 = 30, X1 = 120, Y1 = 90, W = 0.2;
let outlineOk = 0;
const edges = [[X0,Y0,X1,Y0],[X1,Y0,X1,Y1],[X1,Y1,X0,Y1],[X0,Y1,X0,Y0]];
for (const [sx, sy, ex, ey] of edges) {
  try {
    const l = peelVal(await eda.pcb_PrimitiveLine.create('', 11, sx, sy, ex, ey, W));
    if (l) outlineOk += 1;
  } catch (e) { fail('outline', e); break; }
}
step('boardOutline', { edges: outlineOk, layer: 11, rect: [X0, Y0, X1, Y1] });

// ---- 7) DRC（非严格、无 UI、带明细）----
let drc = null;
try {
  const r = peelVal(await eda.pcb_Drc.check(false, false, true));
  drc = { type: Array.isArray(r) ? 'array' : typeof r,
    count: Array.isArray(r) ? r.length : null,
    sample: Array.isArray(r) ? r.slice(0, 5) : (r === true || r === false ? r : null) };
} catch (e) { fail('drc', e); }
step('drc', drc || {});

// ---- 8) 导 Gerber ----
let gerber = { ok: false };
try {
  const f = peelVal(await eda.pcb_ManufactureData.getGerberFile('pcb_probe', false));
  if (f) {
    gerber = { ok: true, name: f.name || null, size: (f.size != null ? f.size : null), type: f.type || null };
    OUT_DIR_HINT
    let saved = null;
    try {
      saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
        'D:/ai_work/tmp/pcb_probe/Gerber.zip', f)) || false;
    } catch (e) { fail('saveFileToFileSystem', e); }
    if (!saved) {
      try {
        saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
          'D:/ai_work/tmp/pcb_probe/', f, f.name || 'Gerber.zip')) || false;
      } catch (e) { fail('saveFileToFileSystem(dir)', e); }
    }
    gerber.saved = saved;
  } else {
    gerber.reason = 'getGerberFile 返回 undefined';
  }
} catch (e) { fail('getGerberFile', e); }
step('gerber', gerber);

// ---- 9) 清理：删板子与新建 PCB（原理图是 CH340 的，绝不动）----
let cleaned = { board: false, pcb: false };
try {
  await eda.dmt_Project.waitForReady().catch(() => false);
  cleaned.board = peelVal(await eda.dmt_Board.deleteBoard(boardName)) || false;
} catch (e) { fail('deleteBoard', e); }
try {
  await eda.dmt_Project.waitForReady().catch(() => false);
  cleaned.pcb = peelVal(await eda.dmt_Pcb.deletePcb(pcbUuid)) || false;
} catch (e) { fail('deletePcb', e); }
step('cleanup', cleaned);

out.verdict = (imported && pinCount > 0 && outlineOk === 4 && gerber.ok) ? 'PASS' : 'PARTIAL/FAIL';
return out;
"""

CODE = CODE.replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%SCH%", json.dumps(SCH_UUID))
# OUT_DIR_HINT 是个占位注释，替换成真实注释
CODE = CODE.replace("OUT_DIR_HINT", "// 目标目录已确保存在")


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=300)
    finally:
        b.close_session(sid)

    (OUT_DIR / "probe_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"结论: {res.get('verdict')}")
    for s in res.get("steps", []):
        print(f"  [{s.get('name')}] " + json.dumps(
            {k: v for k, v in s.items() if k != "name"}, ensure_ascii=False)[:160])
    for e in res.get("errors", []):
        print(f"  !! {e.get('name')}: {e.get('error')}")
    if res.get("error"):
        print(f"  中断: {res['error']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

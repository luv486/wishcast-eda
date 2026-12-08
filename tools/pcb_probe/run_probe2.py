# -*- coding: utf-8 -*-
"""PCB 探针第二发：专攻板框画线失败的变体排查 + 复核 Gerber 板框内容。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "534c8f8685174a1dba13f0ff0033967d"
SCH_UUID = "88f6735453474881"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

CODE = r"""
const out = { variants: [], gko: null };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 160);

// ---- 开工程 + 建 PCB + 关联 + 打开 + 导入（首轮已验证，快速过）----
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

// ---- 读默认板框内容（ Gerber 里 GKO 有 631 字节，说明默认已有板框）----
try {
  const ids = peelVal(await eda.pcb_PrimitiveLine.getAllPrimitiveId(undefined, 11)) || [];
  out.gko = { existingLayer11Lines: ids.length };
} catch (e) { out.gko = { err: errStr(e) }; }

// ---- 变体矩阵：找出 create 失败的根因 ----
// 焊盘坐标在 x≈1099-1194, y≈-344 附近，板框应画在元件附近而不是 (30,30)
const cases = [
  { tag: 'A_空net_元件附近',   args: ['',       11, 1100, -350, 1250, -350, 0.2] },
  { tag: 'B_无net_元件附近',   args: [null,     11, 1100, -350, 1250, -350, 0.2] },
  { tag: 'C_undefined_net',   args: [undefined,11, 1100, -350, 1250, -350, 0.2] },
  { tag: 'D_GND_net',         args: ['GND',    11, 1100, -350, 1250, -350, 0.2] },
  { tag: 'E_无线宽',           args: ['',       11, 1100, -350, 1250, -350] },
  { tag: 'F_空net_原点附近',   args: ['',       11, 30,   30,   120,  30,   0.2] },
];
for (const c of cases) {
  const r = { tag: c.tag, created: false, layerCount: null, err: null };
  try {
    const line = peelVal(await eda.pcb_PrimitiveLine.create(...c.args));
    r.created = !!line;
    if (line) r.lineXY = [line.startX ?? line.x, line.startY ?? line.y];
  } catch (e) { r.err = errStr(e); }
  try {
    const ids = peelVal(await eda.pcb_PrimitiveLine.getAllPrimitiveId(undefined, 11)) || [];
    r.layerCount = ids.length;
  } catch (e) {}
  out.variants.push(r);
  await sleep(300);
}

// ---- 收尾 Gerber（用最终板框状态导一次，验证 GKO 变化）----
try {
  const f = peelVal(await eda.pcb_ManufactureData.getGerberFile('probe2', false));
  if (f) {
    const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(
      'D:/ai_work/tmp/pcb_probe/probe2.zip', f)) || false;
    out.gerber2 = { ok: true, size: f.size, saved };
  }
} catch (e) { out.gerber2 = { err: errStr(e) }; }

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

    (OUT_DIR / "probe2_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=1)[:2500])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

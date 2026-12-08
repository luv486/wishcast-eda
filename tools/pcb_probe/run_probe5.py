# -*- coding: utf-8 -*-
"""PCB 探针第五发：Line.create 失败根因定位——线宽量级 vs primitiveLock 缺省。"""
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
if (!imported) { out.error = '导入失败'; return out; }

const cases = [
  // 假设1：线宽 0.2（mil 口径下极细）导致失败
  { tag: 'V1_宽0.2_lock显式false', args: ['', 1, 3000, 3000, 3600, 3000, 0.2, false] },
  // 假设2：坐标小量级（元件附近 1100,-350）导致失败
  { tag: 'V2_宽10_坐标1100_lock显式', args: ['', 1, 1100, -350, 1250, -350, 10, false] },
  // 假设3：primitiveLock 缺省（undefined）导致内部崩溃
  { tag: 'V3_宽10_lock缺省', args: ['', 1, 3000, 3200, 3600, 3200, 10] },
];
for (const c of cases) {
  const r = { tag: c.tag, created: false, err: null };
  try {
    const line = peelVal(await eda.pcb_PrimitiveLine.create(...c.args));
    r.created = !!line;
    if (line && line.getState_PrimitiveId) {
      r.id = line.getState_PrimitiveId();
      await eda.pcb_PrimitiveLine.delete([r.id]).catch(() => {});
    }
  } catch (e) { r.err = errStr(e); }
  out.variants.push(r);
  await sleep(300);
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

    (OUT_DIR / "probe5_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for v in res.get("variants", []):
        print(json.dumps(v, ensure_ascii=False)[:200])
    if res.get("error"):
        print("中断:", res["error"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

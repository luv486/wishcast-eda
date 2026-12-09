# -*- coding: utf-8 -*-
"""丝印落地后的成品检查：DFM 能不能用 + 导 Gerber 供解析。

位号和 1 脚标记的放置算法已经验证（17/17 位号、3/3 方块），但还有个说不清的地方：
文字宽度是**估算**的（0.62×字号/ASCII 字符），如果实际渲染比估算宽，就会压到焊盘。
丝印层又不参与 DRC，所以这事只能靠外部证据。

两条证据路径：
  A. `pcb_Dfm.getDfmAvailability` / `checkDfm` —— 官方可制造性检查，如果本构建支持，
     会直接报"丝印到焊盘"这类问题，比我自己的几何判断权威；
  B. 导出 Gerber，由 python 解析 F_Silkscreen.gbr 的笔画坐标，反推实际字宽。

注意：文档明写 DFM **仅私有化构建可用**，标准版大概率返回不可用。所以 B 是主路径。
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "c5250c0c089e4fb3802f13060677f340"
PCB_UUID = "67dafe30cd9b62c5"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")
ZIP_PATH = (OUT_DIR / "silk_gerber.zip").as_posix()

SRC = (ROOT / "wishcast/js/pcb_stage.js").read_text(encoding="utf-8")
REND = re.sub(r"%[A-Z_]+%", "null", SRC)


def cut(start: str, end: str) -> str:
    i = REND.index(start)
    return REND[i:REND.index(end, i)]


HEADER = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 240);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
const SILK_TITLE = 'k2_silk';
"""

MAIN = r"""
let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
  for (let i = 0; i < 10; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
}
out.opened = opened;
if (!opened) { out.error = '工程未打开'; return out; }
try {
  const tabId = await eda.dmt_EditorControl.openDocument(%PCB%);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
} catch (e) { out.openPcbErr = errStr(e); }
await sleep(1500);

const pb = await padBBox();
const rect = [pb.x0 - 100, pb.y0 - 100, pb.x1 + 100, pb.y1 + 100];
out.rect = rect.map(v => +v.toFixed(1));

// 清旧丝印（文字 + 丝印层 Fill）
try {
  const olds = peelVal(await eda.pcb_PrimitiveString.getAll()) || [];
  const ids = olds.map(s => safe(() => s.getState_PrimitiveId(), null)).filter(Boolean);
  if (ids.length) peelVal(await eda.pcb_PrimitiveString.delete(ids));
  const fs = peelVal(await eda.pcb_PrimitiveFill.getAll()) || [];
  const fids = fs.filter(f => [3, 4].indexOf(safe(() => f.getState_Layer(), 0)) >= 0)
                 .map(f => safe(() => f.getState_PrimitiveId(), null)).filter(Boolean);
  if (fids.length) peelVal(await eda.pcb_PrimitiveFill.delete(fids));
} catch (e) { out.clearErr = errStr(e); }
await sleep(600);

out.silk = await drawSilk(rect);
out.silkSummary = { compN: out.silk.compN, placed: out.silk.placed, pin1: out.silk.pin1,
                    items: (out.silk.items || []).length, skipped: (out.silk.skipped || []).length };

// ---- A) DFM ----
try {
  const av = peelVal(await eda.pcb_Dfm.getDfmAvailability());
  out.dfmAvailability = av;
  const usable = JSON.stringify(av || {}).indexOf('true') >= 0;
  if (usable) {
    const rules = peelVal(await eda.pcb_Dfm.getDfmRules()) || [];
    out.dfmRules = rules.map(r => r && r.name).filter(Boolean);
    const res = peelVal(await eda.pcb_Dfm.checkDfm());
    out.dfm = res;
  }
} catch (e) { out.dfmErr = errStr(e); }

// ---- B) 导 Gerber（丝印层在里面）----
try {
  await eda.pcb_Document.save();
  await sleep(1500);
  const g = peelVal(await eda.pcb_ManufactureData.getGerberFile('gerber', false));
  if (g) {
    const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(%ZIP%, g));
    out.gerber = { size: g.size, saved: !!saved, path: %ZIP% };
  } else { out.gerber = { saved: false, why: 'getGerberFile 返回空' }; }
} catch (e) { out.gerberErr = errStr(e); }
return out;
"""

CODE = (HEADER + cut("const edgeBoxOf", "// 重布局后旧板框")
        + cut("const SILK_FS", "const drawSilk")
        + cut("const drawSilk", "// ---- 8) 布局轮")
        + MAIN.replace("%PROJECT%", json.dumps(PROJECT_UUID))
              .replace("%PCB%", json.dumps(PCB_UUID))
              .replace("%ZIP%", json.dumps(ZIP_PATH)))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=600)
    finally:
        b.close_session(sid)

    (OUT_DIR / "2026-12-09_1850_丝印成品Gerber与DFM.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| 丝印:", res.get("silkSummary"))
    print("DFM 可用性:", res.get("dfmAvailability"), res.get("dfmErr") or "")
    if res.get("dfm"):
        d = res["dfm"]
        print("DFM 问题数:", len(d.get("issues") or []), "| failedItems:", d.get("failedItems"),
              "| warnings:", d.get("warnings"))
        for i in (d.get("issues") or [])[:8]:
            print("   ", i.get("ruleName"), i.get("errorType"), i.get("position"), i.get("obj1"))
    if res.get("dfmRules"):
        print("DFM 规则:", res.get("dfmRules"))
    print("Gerber:", res.get("gerber"), res.get("gerberErr") or "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

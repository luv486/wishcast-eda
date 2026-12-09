# -*- coding: utf-8 -*-
"""丝印逐条诊断：直接复用主代码里的 drawSilk，不复制粘贴。

背景：2026-12-09 真机跑 k2 板，CLI 报「丝印 0/19」。但 19 是 items 的长度，
items 只在创建成功后才 push —— 所以那 19 条其实**都建出来了**，
0 是因为 cli 还在按旧的 `i.get('ok')` 统计，而新结构里没有 ok 字段。

这个探针要回答的是真正的问题：
  1. 19 个器件的位号是不是都放上了？placed / compN 各是多少？
  2. 放不上的那些，skipped 里写的原因是什么（八个候选位全被占？还是 create 失败）？
  3. 1 脚标记放上了几个？
  4. 板名和署名有没有位置（它们是最后才找空位的）？

做法：从 `wishcast/js/pcb_stage.js` 里按标记截出 edgeBoxOf + SILK 段，
和探针自己的打开工程代码拼起来执行 —— 主代码改了，探针自动跟着改。
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "c5250c0c089e4fb3802f13060677f340"   # 本轮真机跑的 k2 板（17 器件）
PCB_UUID = "67dafe30cd9b62c5"                        # out/silk_k2/eda_project.json → pcb_uuid
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

SRC = (ROOT / "wishcast/js/pcb_stage.js").read_text(encoding="utf-8")
REND = re.sub(r"%[A-Z_]+%", "null", SRC)


def cut(start: str, end: str) -> str:
    i = REND.index(start)
    j = REND.index(end, i)
    return REND[i:j]


EDGE = cut("const edgeBoxOf", "// 重布局后旧板框")   # 含 padBBox，探针要用它现算板框
SILK = cut("const SILK_FS", "// ---- 8) 布局轮")

HEADER = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
const SILK_TITLE = '12V转3.3V稳压+OLED+I2C';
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

// 板框：按当前焊盘外沿 + 100mil（与主流程同一口径），避免依赖 polyline 读点
const pb = await padBBox();
out.padBBox = pb;
if (!pb) { out.error = '取不到焊盘 bbox'; return out; }
const rect = [pb.x0 - 100, pb.y0 - 100, pb.x1 + 100, pb.y1 + 100];
out.rect = rect.map(v => +v.toFixed(1));
out.sizeMm = [((rect[2] - rect[0]) * 0.0254).toFixed(2), ((rect[3] - rect[1]) * 0.0254).toFixed(2)];

// 清掉已有丝印，避免重复叠字（探针保留现场，跑完不清）。
// 清之前先把旧文本 dump 出来：这是判断"上一次真机跑到底放了什么"的唯一证据，
// 因为 silk 摘要当时没落盘，CLI 又只有一个错口径的比例。
let cleared = 0;
const oldTexts = [];
try {
  const olds = peelVal(await eda.pcb_PrimitiveString.getAll()) || [];
  for (const s of olds) {
    oldTexts.push({
      text: safe(() => s.getState_Text(), null),
      layer: safe(() => s.getState_Layer(), null),
      x: safe(() => s.getState_X(), null),
      y: safe(() => s.getState_Y(), null),
      fs: safe(() => s.getState_FontSize(), null),
    });
  }
  const ids = olds.map(s => { try { return s.getState_PrimitiveId(); } catch (e) { return null; } }).filter(Boolean);
  if (ids.length) { peelVal(await eda.pcb_PrimitiveString.delete(ids)); cleared = ids.length; }
} catch (e) { out.clearErr = errStr(e); }
out.cleared = cleared;
out.oldTexts = oldTexts;
await sleep(600);

// 旧版 1 脚标记可能是丝印层 Fill 方块，也要清（只清丝印层 3/4，不碰铜层覆铜）
let dotCleared = 0;
try {
  const fs = peelVal(await eda.pcb_PrimitiveFill.getAll()) || [];
  const ids = fs.filter(f => {
    const l = safe(() => f.getState_Layer(), 0);
    return l === 3 || l === 4;
  }).map(f => safe(() => f.getState_PrimitiveId(), null)).filter(Boolean);
  if (ids.length) { peelVal(await eda.pcb_PrimitiveFill.delete(ids)); dotCleared = ids.length; }
} catch (e) { out.dotClearErr = errStr(e); }
out.dotCleared = dotCleared;
await sleep(400);

const t0 = Date.now();
out.silk = await drawSilk(rect);
out.silkMs = Date.now() - t0;

const s = out.silk || {};
out.summary = { compN: s.compN, placed: s.placed, pin1: s.pin1, items: (s.items || []).length,
                skipped: (s.skipped || []).length, obs: s.obs };
out.missed = (s.skipped || []).filter(k => k.tag === 'ref');
out.banners = (s.items || []).filter(i => i.tag !== 'ref' && i.tag !== 'pin1');
return out;
"""

CODE = (HEADER + EDGE + SILK + MAIN
        .replace("%PROJECT%", json.dumps(PROJECT_UUID))
        .replace("%PCB%", json.dumps(PCB_UUID)))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=600)
    finally:
        b.close_session(sid)

    (OUT_DIR / "2026-12-09_1815_丝印放置逐条诊断.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| 板框:", res.get("rect"), "mm:", res.get("sizeMm"))
    print("清了旧丝印:", res.get("cleared"), "| 耗时:", res.get("silkMs"), "ms")
    print("\n=== 清理前的旧丝印（上一次真机跑留下的）===")
    for t in (res.get("oldTexts") or []):
        print(f"  {str(t.get('text')):26s} layer={t.get('layer')} fs={t.get('fs')} "
              f"at ({t.get('x')}, {t.get('y')})")
    print("\n=== 汇总 ===")
    print(" ", res.get("summary"))
    print("\n=== 位号缺失 ===")
    miss = res.get("missed") or []
    if not miss:
        print("  无（全部器件都标上了）")
    for m in miss:
        print("  ", m)
    print("\n=== 其他条目（板名/署名/1脚）===")
    for x in (res.get("banners") or []):
        print("  ", x)
    print("\n=== 全部 skipped ===")
    for k in ((res.get("silk") or {}).get("skipped") or []):
        print("  ", k)
    print("\n=== 逐器件：引脚数 / 有无 1 脚 ===")
    for d in ((res.get("silk") or {}).get("detail") or []):
        flag = ("1脚已标" if d.get("p1ok") else "1脚未标") if d.get("p1") else "无1脚"
        note = "" if (d.get("pins") or 0) >= 3 else "（<3 脚，不需要标）"
        print(f"  {str(d.get('ref')):8s} pins={d.get('pins')} {flag}{note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

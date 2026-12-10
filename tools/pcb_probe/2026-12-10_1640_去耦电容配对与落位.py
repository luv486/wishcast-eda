# -*- coding: utf-8 -*-
"""去耦电容重定位：配对是否正确 + 挪完板框变大多少。

要回答三个问题，都不靠肉眼：
  1. 谁配给了谁？——每对给出 cap/ic/net 和 pad-to-pad 实测距离。
     判据是「电源网上除这颗电容外只挂一个 IC」，挂多个就跳过（不猜）。
  2. 有没有挪不动的？——skipped 里逐条给原因：多义配对 / 四方向被占 /
     距离超区间 / setState 没生效（回读坐标对不上）。
  3. 代价多大？——挪前挪后的焊盘 bbox 面积，换算成板框会大多少。

做法：从 pcb_stage.js 按标记截出 placeDecouplingCaps 原样执行，不复制。
主代码改了配对规则，探针跟着改；复制一份来测等于测了个赝品。

用法：python tools/pcb_probe/2026-12-10_1640_去耦电容配对与落位.py
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

# 用 out/decouple_v1 那次真机跑的 k2 板（C_MCU1/2 已接线，DS1 仍悬空）
PROJECT_UUID = "0357770bafdb42a1bff17ff1dcc4e543"
PCB_UUID = "8462cb52c0ce430d"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

SRC = (ROOT / "wishcast/js/pcb_stage.js").read_text(encoding="utf-8")
REND = re.sub(r"%[A-Z_]+%", "null", SRC)


def cut(start: str, end: str) -> str:
    i = REND.index(start)
    j = REND.index(end, i)
    return REND[i:j]


EDGE = cut("const edgeBoxOf", "// 重布局后旧板框")        # edgeBoxOf + padBBox
BOXHIT = REND[REND.index("const boxHit ="):REND.index("\n", REND.index("const boxHit ="))]
DEC = cut("const DECOUPLE_MAX_MIL", "const tStart = Date.now();")

HEADER = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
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

const before = await padBBox();
out.bboxBefore = before ? {
  w: +((before.x1 - before.x0)).toFixed(1), h: +((before.y1 - before.y0)).toFixed(1),
  area: +(((before.x1 - before.x0) * (before.y1 - before.y0)) * 0.0254 * 0.0254).toFixed(1),
  pads: before.pads } : null;

// 挪之前的每颗电容坐标：用来验「moved.to 与画布一致」
const pre = {};
try {
  const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
  for (const c of comps) {
    const ref = safe(() => String(c.getState_Designator() || ''), '');
    if (!ref) continue;
    pre[ref] = { x: safe(() => c.getState_X(), null), y: safe(() => c.getState_Y(), null) };
  }
} catch (e) { out.preErr = errStr(e); }
out.pre = pre;

const t0 = Date.now();
out.dec = await placeDecouplingCaps();
out.ms = Date.now() - t0;
await sleep(600);

// 逐器件的引脚 → 网络：配对判错时，这张表是唯一能定责的证据
// （是网络名读错、还是网上真没有 IC 脚）。不打印就只能猜。
out.pins = [];
try {
  const cs = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
  for (const c of cs) {
    const ref = safe(() => String(c.getState_Designator() || ''), '');
    const pid = safe(() => c.getState_PrimitiveId(), null);
    if (!ref || !pid) continue;
    const pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
    out.pins.push({ ref, n: pins.length, list: pins.map(p => ({
      pad: safe(() => p.getState_PadNumber(), null),
      net: safe(() => p.getState_Net(), null),
    })) });
  }
} catch (e) { out.pinsErr = errStr(e); }

const after = await padBBox();
out.bboxAfter = after ? {
  w: +((after.x1 - after.x0)).toFixed(1), h: +((after.y1 - after.y0)).toFixed(1),
  area: +(((after.x1 - after.x0) * (after.y1 - after.y0)) * 0.0254 * 0.0254).toFixed(1),
  pads: after.pads } : null;
if (out.bboxBefore && out.bboxAfter) {
  out.areaDeltaPct = +(((out.bboxAfter.area - out.bboxBefore.area) / out.bboxBefore.area) * 100).toFixed(1);
}
return out;
"""

CODE = (HEADER + EDGE + BOXHIT + DEC + MAIN
        .replace("%PROJECT%", json.dumps(PROJECT_UUID))
        .replace("%PCB%", json.dumps(PCB_UUID)))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=420)
    finally:
        b.close_session(sid)

    (OUT_DIR / "2026-12-10_1640_去耦电容配对与落位.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| 耗时:", res.get("ms"), "ms",
          "| err:", res.get("error") or res.get("dec", {}).get("err"))
    d = res.get("dec") or {}
    print("\n=== 汇总 ===")
    print(f"  候选电容 {d.get('candidates')} 颗 · 挪动成功 {d.get('placed')} 颗 "
          f"· 跳过 {len(d.get('skipped') or [])} 颗")

    print("\n=== 配对结果（cap → ic）===")
    for p in (d.get("pairs") or []):
        print(f"  {p['cap']:8s} → {p['ic']:6s} 网络 {str(p['net']):10s} "
              f"pad-to-pad {p['padGapMil']}mil 方向 {p['dir']}")
    if not (d.get("pairs") or []):
        print("  （无）")

    print("\n=== 逐颗落位（挪前 → 挪后，锚点坐标 mil）===")
    pre = res.get("pre") or {}
    for m in (d.get("moved") or []):
        o = pre.get(m.get("ref")) or {}
        print(f"  {m['ref']:8s} ({o.get('x')},{o.get('y')}) → {tuple(m['to'])}  目标 {m['ic']}")

    print("\n=== 跳过原因 ===")
    for s in (d.get("skipped") or []):
        print("  ", s)

    print("\n=== 板框代价 ===")
    print("  挪前:", res.get("bboxBefore"))
    print("  挪后:", res.get("bboxAfter"))
    print("  面积变化:", f"{res.get('areaDeltaPct')}%")

    print("\n=== 逐器件引脚网络（配对判错的定责证据）===")
    for p in (res.get("pins") or []):
        lst = " ".join(f"{x.get('pad')}:{x.get('net')}" for x in (p.get("list") or []))
        print(f"  {str(p.get('ref')):9s} n={p.get('n')}  {lst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

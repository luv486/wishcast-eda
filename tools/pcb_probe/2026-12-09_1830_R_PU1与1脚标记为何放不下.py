# -*- coding: utf-8 -*-
"""位号 / 1 脚标记为什么放不下：把失败改成可定位的。

上一发（1815）结果：位号 16/17（R_PU1 放不下）、1 脚 2/3（U4 的 DFN-8 放不下），
而且**加候选位（8→12→24，含竖排和对角）完全没有改善** —— 说明瓶颈不是候选数量，
而是我对"被占"的判断本身有问题，或者尺寸根本不匹配。

这个探针回答三件事：
  1. R_PU1 的器件 bbox 到底多大？24 个候选位各自撞在什么上面（出界/焊盘/已放文字）；
  2. U4 的 1 脚焊盘有多大，32mil 的 "1" 到底塞不塞得进 DFN-8 的角落；
  3. 丝印层能不能用 PrimitiveFill 画实心小方块 —— 如果能，"1 脚标记"就该改成
     12×12mil 的方块而不是 32mil 的字（DFN/QFN 角落只放得下方块）。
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

SRC = (ROOT / "wishcast/js/pcb_stage.js").read_text(encoding="utf-8")
REND = re.sub(r"%[A-Z_]+%", "null", SRC)


def cut(start: str, end: str) -> str:
    i = REND.index(start)
    return REND[i:REND.index(end, i)]


HEADER = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, d) => { try { const v = fn(); return (v === undefined ? d : v); } catch (e) { return d; } };
const SILK_TITLE = 'probe';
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

const rect = [749.8 - 100, -986.3 - 100, 1831.2 + 100, -49.6 + 100];
out.rect = rect;

// 障碍：焊盘 + 过孔
const obs = [];
const padsAll = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
for (const p of padsAll) { const b = edgeBoxOf(p); if (b) obs.push(b); }
const viasAll = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
for (const v of viasAll) { const b = viaBox(v); if (b) obs.push(b); }
out.obsN = obs.length;
out.padN = padsAll.length;
out.viaN = viasAll.length;

const hit = (a, b) => !(a.x1 <= b.x0 || a.x0 >= b.x1 || a.y1 <= b.y0 || a.y0 >= b.y1);
const judge = (box) => {
  if (box.x0 < rect[0] + SILK_INSET || box.x1 > rect[2] - SILK_INSET) return 'outX';
  if (box.y0 < rect[1] + SILK_INSET || box.y1 > rect[3] - SILK_INSET) return 'outY';
  for (const o of obs) if (hit(box, o)) return 'pad';
  return 'free';
};

// ---- 1) 目标器件 ----
const comps = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
const probeRefs = ['R_PU1', 'R_PU2', 'U4'];
out.comps = [];
for (const c of comps) {
  const ref = safe(() => String(c.getState_Designator() || ''), '');
  if (probeRefs.indexOf(ref) < 0) continue;
  const pid = safe(() => c.getState_PrimitiveId(), '');
  const pins = peelVal(await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
  let B = null;
  const pinRows = [];
  for (const q of pins) {
    const b = edgeBoxOf(q);
    const num = safe(() => String(q.getState_PadNumber() || ''), '');
    const xy = [safe(() => q.getState_X(), null), safe(() => q.getState_Y(), null)];
    const raw = safe(() => q.getState_Pad(), null);
    pinRows.push({ num, xy, raw, box: b });
    if (!b) continue;
    B = B ? { x0: Math.min(B.x0, b.x0), y0: Math.min(B.y0, b.y0),
              x1: Math.max(B.x1, b.x1), y1: Math.max(B.y1, b.y1) } : b;
  }
  const cx = B ? (B.x0 + B.x1) / 2 : null, cy = B ? (B.y0 + B.y1) / 2 : null;
  const w = silkW(ref, SILK_FS), h = SILK_FS * 1.15;
  const row = { ref, pins: pins.length, B, cx, cy, refBoxW: w, refBoxH: h, cands: [] };
  if (B) {
    const cands = [
      [cx, B.y0 - SILK_GAP - h / 2], [cx, B.y1 + SILK_GAP + h / 2],
      [B.x1 + SILK_GAP + w / 2, cy], [B.x0 - SILK_GAP - w / 2, cy],
      [cx, B.y0 - SILK_GAP - h * 1.9], [cx, B.y1 + SILK_GAP + h * 1.9],
      [B.x1 + SILK_GAP + w / 2, cy - h * 1.3], [B.x0 - SILK_GAP - w / 2, cy + h * 1.3],
      [cx, B.y0 - SILK_GAP - h * 3.2], [cx, B.y1 + SILK_GAP + h * 3.2],
      [B.x1 + SILK_GAP + w / 2, cy + h * 1.3], [B.x0 - SILK_GAP - w / 2, cy - h * 1.3],
    ];
    for (const r of [0, 90]) {
      for (let i = 0; i < cands.length; i++) {
        const box = silkBox(cands[i][0], cands[i][1], ref, SILK_FS, r);
        row.cands.push({ rot: r, i, xy: [+cands[i][0].toFixed(1), +cands[i][1].toFixed(1)],
                         why: judge(box) });
      }
    }
    const tally = {};
    for (const k of row.cands) tally[k.why] = (tally[k.why] || 0) + 1;
    row.tally = tally;
    // 附近 200mil 内的焊盘，看看是谁挡的
    const near = [];
    for (const o of obs) {
      const ocx = (o.x0 + o.x1) / 2, ocy = (o.y0 + o.y1) / 2;
      if (Math.hypot(ocx - cx, ocy - cy) <= 220) {
        near.push({ box: { x0: +o.x0.toFixed(1), y0: +o.y0.toFixed(1), x1: +o.x1.toFixed(1), y1: +o.y1.toFixed(1) },
                    w: +(o.x1 - o.x0).toFixed(1), h: +(o.y1 - o.y0).toFixed(1) });
      }
    }
    row.near = near.slice(0, 14);
    row.nearN = near.length;
  }
  // 1 脚：只对 U4 细看
  if (ref === 'U4') {
    const p1 = pinRows.find(p => p.num === '1');
    if (p1 && p1.box) {
      const b1 = p1.box;
      const mx = (b1.x0 + b1.x1) / 2, my = (b1.y0 + b1.y1) / 2;
      const base = Math.max(b1.x1 - b1.x0, b1.y1 - b1.y0) / 2;
      const dx = mx - cx, dy = my - cy, ln = Math.hypot(dx, dy) || 1;
      const ux = dx / ln, uy = dy / ln;
      const mc = [];
      for (const k of [1, 1.6, 2.4, 3.4]) { const d = base + SILK_GAP * k; mc.push([mx + ux * d, my + uy * d]); }
      for (const k of [1, 2, 3]) {
        const d = base + SILK_GAP * k;
        mc.push([mx, b1.y0 - d], [mx, b1.y1 + d], [b1.x0 - d, my], [b1.x1 + d, my]);
      }
      row.pin1 = { box: b1, padW: +(b1.x1 - b1.x0).toFixed(1), padH: +(b1.y1 - b1.y0).toFixed(1),
                   cands: mc.map(cd => ({ xy: [+cd[0].toFixed(1), +cd[1].toFixed(1)],
                                          why: judge(silkBox(cd[0], cd[1], '1', SILK_FS, 0)) })),
                   // 12mil 方块在同样位置能不能进
                   sq: mc.map(cd => ({ xy: [+cd[0].toFixed(1), +cd[1].toFixed(1)],
                                       why: judge({ x0: cd[0] - 6, y0: cd[1] - 6, x1: cd[0] + 6, y1: cd[1] + 6 }) })) };
    }
    row.pinRows = pinRows.map(p => ({ num: p.num, xy: p.xy, raw: p.raw }));
  }
  out.comps.push(row);
}

// ---- 2) 丝印层能不能画 Fill 方块 ----
const tx = 2500, ty = -1500;
let fillRes = null;
try {
  const poly = eda.pcb_MathPolygon.createPolygon([tx, ty, 'L', tx + 12, ty, tx + 12, ty + 12, tx, ty + 12, tx, ty]);
  const f = peelVal(await eda.pcb_PrimitiveFill.create(3, poly, '', 0, 6, false));
  if (f) {
    const fid = safe(() => f.getState_PrimitiveId(), null);
    fillRes = { ok: true, id: fid };
    try { peelVal(await eda.pcb_PrimitiveFill.delete([fid])); fillRes.deleted = true; } catch (e) { fillRes.delErr = errStr(e); }
  } else { fillRes = { ok: false, why: 'create 返回空' }; }
} catch (e) { fillRes = { ok: false, err: errStr(e) }; }
out.fillTest = fillRes;
return out;
"""

CODE = (HEADER + cut("const edgeBoxOf", "// 重布局后旧板框")
        + cut("const SILK_FS", "const drawSilk")
        + MAIN.replace("%PROJECT%", json.dumps(PROJECT_UUID))
              .replace("%PCB%", json.dumps(PCB_UUID)))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=600)
    finally:
        b.close_session(sid)

    (OUT_DIR / "2026-12-09_1830_R_PU1与1脚标记为何放不下.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| 焊盘:", res.get("padN"), "过孔:", res.get("viaN"),
          "障碍:", res.get("obsN"))
    print("丝印层 Fill 方块:", res.get("fillTest"))

    for c in (res.get("comps") or []):
        print(f"\n=== {c.get('ref')} pins={c.get('pins')} ===")
        print(f"  B: {c.get('B')}")
        print(f"  位号框: {c.get('refBoxW')}×{c.get('refBoxH')}mil")
        print(f"  24 候选判定: {c.get('tally')}")
        for k in (c.get("cands") or []):
            if k.get("why") != "pad":
                print(f"    rot={k.get('rot'):2d} #{k.get('i'):2d} {k.get('xy')} → {k.get('why')}")
        print(f"  附近 220mil 内障碍 {c.get('nearN')} 个（前 14）：")
        for n in (c.get("near") or []):
            print(f"    {n.get('w')}×{n.get('h')} at x[{n.get('box', {}).get('x0')},{n.get('box', {}).get('x1')}] "
                  f"y[{n.get('box', {}).get('y0')},{n.get('box', {}).get('y1')}]")
        if c.get("pin1"):
            p = c["pin1"]
            print(f"  1 脚焊盘: {p.get('padW')}×{p.get('padH')}mil box={p.get('box')}")
            print("    '1' 字(32mil) 候选:")
            for k in p.get("cands") or []:
                print(f"      {k.get('xy')} → {k.get('why')}")
            print("    12mil 方块 候选:")
            for k in p.get("sq") or []:
                print(f"      {k.get('xy')} → {k.get('why')}")
        if c.get("pinRows"):
            print("  引脚:", c.get("pinRows"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

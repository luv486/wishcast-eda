# -*- coding: utf-8 -*-
"""PCB 探针第九发：布局随机性的**来源判别**（先定性质，不动产品代码）。

背景：同需求、同代码、同 BOM，六跑六个尺寸（1101~1194mm²，布局指纹全不同）。
已定位随机性出在 `pcb_Document.startAutoLayout()`，但没查清它为什么随机。

要区分两种可能，处置方式完全相反：
  A. **结果由起点决定**（确定性函数）：只要我们把器件摆到固定起点，尺寸就固定。
     处置 = 加一步"确定性预摆放"，不用改布局引擎。
  B. **引擎内部随机**（真正的蒙特卡洛/撞种子）：起点固定也没用。
     处置 = 找 seed 参数（未必有），或放弃 autoLayout 改用自研确定性布局。

做法：一块新导入的板，**三次布局，每次起点逐位相同**。
  1. 导入后记录所有器件 (refDes, x, y, rot) 作复位基准 basePos，并算指纹 F0；
  2. autoLayout → 记指纹 F1 / 尺寸；
  3. 逐器件 setState 回 basePos；**先校验复位后的指纹是否等于 F0**——
     不相等说明复位没做到，第二轮起点已经不同，此时比出来的差异不能算随机性，
     整个实验作废（这条校验是本次探针能不能下结论的关键，缺了就是自欺）；
  4. 重复 2~3 各一次（F2、F3）。

结论口径：
  F1==F2==F3  → A（起点决定结果）
  三者全不同   → B（引擎内部随机）
  两同一异     → 存疑，需第 4 次或换判据，**不许硬解释成 A**

顺带要的证据（都是"向 EDA 要"，不自己猜）：
  - `startAutoLayout.length` 与 `toString()` 片段 → 形参位是否存在 seed/options；
    native 包装下 length 可能失真，所以只作旁证，不作判据；
  - `pcb_PrimitiveComponent.getAll()` 两次返回的 refDes 顺序是否一致（顺序若随机，
    它本身就是随机源之一，这与"引擎内部随机"是两回事）；
  - 每轮 jobId（`autoroute-1/2/3`）与耗时。

只读 + 新板隔离：在 v19 工程里新建一块临时 PCB，跑完删除，不碰已交付的那块板。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "fddb6b1052df436ab216f03cab02d129"   # out/ds1_v19 的工程
SCH_UUID = "c01e6e8aa21db3d5"
OUT_DIR = Path("D:/ai_work/projects/jlc-eda-agent/tools/pcb_probe/2026-12-13_0150")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);

const openOk = async () => {
  for (let a = 0; a < 5; a++) {
    try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
    for (let i = 0; i < 10; i++) {
      try { if (await eda.dmt_Project.waitForReady()) return true; } catch (e) {}
      await sleep(800);
    }
  }
  return false;
};
if (!(await openOk())) { out.error = '工程打不开'; return out; }

// ---- 临时 PCB：与已交付板隔离 ----
let pcbUuid = null, boardName = null;
try {
  pcbUuid = await eda.dmt_Pcb.createPcb();
  await eda.dmt_Project.waitForReady();
  boardName = await eda.dmt_Board.createBoard(%SCH%, pcbUuid);
  await eda.dmt_Project.waitForReady();
  const tabId = await eda.dmt_EditorControl.openDocument(pcbUuid);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
  const imported = peelVal(await eda.pcb_Document.importChanges(undefined, true)) || false;
  if (!imported) { out.error = '导入失败'; return out; }
  out.pre = { pcbUuid, boardName, imported };
} catch (e) { out.error = '建板/导入异常：' + errStr(e); return out; }

// 布局任务报 completed 不等于坐标已结算，读之前要给画布时间
await sleep(1200);

const readPads = async () => {
  const pads = peelVal(await eda.pcb_PrimitivePad.getAll()) || [];
  const xs = [], ys = [];
  const list = [];
  for (const p of pads) {
    let x = null, y = null;
    try { x = (typeof p.x === 'number') ? p.x : p.getState_X(); } catch (e) {}
    try { y = (typeof p.y === 'number') ? p.y : p.getState_Y(); } catch (e) {}
    if (typeof x !== 'number' || typeof y !== 'number') continue;
    xs.push(x); ys.push(y);
    list.push([Math.round(x * 100) / 100, Math.round(y * 100) / 100]);
  }
  let hsh = 5381;
  const s = list.map(v => (v[0] | 0) + ',' + (v[1] | 0)).sort().join(';');
  for (let i = 0; i < s.length; i++) hsh = ((hsh << 5) + hsh + s.charCodeAt(i)) % 0x7fffffff;
  const bbox = xs.length ? [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)] : null;
  return {
    pads: list.length,
    fp: 'p' + list.length + '-' + hsh.toString(36),
    sizeMil: bbox ? [bbox[2] - bbox[0], bbox[3] - bbox[1]] : null,
    sizeMm: bbox ? [((bbox[2] - bbox[0]) * 0.0254).toFixed(2),
                    ((bbox[3] - bbox[1]) * 0.0254).toFixed(2)] : null,
  };
};

const readComps = async () => {
  const cs = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
  const rows = [];
  for (const c of cs) {
    let x = null, y = null, rot = 0, des = null;
    try { x = c.getState_X(); } catch (e) {}
    try { y = c.getState_Y(); } catch (e) {}
    try { rot = Number(c.getState_Rotation()) || 0; } catch (e) {}
    try { des = c.getState_Designator ? c.getState_Designator() : (c.designator || null); } catch (e) {}
    rows.push({ des: des, x: (typeof x === 'number') ? x : null,
                y: (typeof y === 'number') ? y : null, rot: rot });
  }
  return rows;
};

const orderKey = (rows) => rows.map(r => String(r.des)).join('>');

// ---- 0) 复位基准 ----
const base = await readComps();
out.comps = { n: base.length,
              orderKey1: orderKey(base).slice(0, 400) };
const basePads = await readPads();
out.base = { fp: basePads.fp, sizeMm: basePads.sizeMm, pads: basePads.pads };
// 器件是否有 setState 能力（复位的前提）
try {
  const cs = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
  out.compsMovable = cs.length ? (typeof cs[0].setState_X === 'function') : null;
  out.compsHasDone = cs.length ? (typeof cs[0].done === 'function') : null;
} catch (e) {}

// 同一时刻再读一次器件清单，看 getAll 顺序稳不稳
const base2 = await readComps();
out.comps.orderKey2 = orderKey(base2).slice(0, 400);
out.comps.orderStable = (out.comps.orderKey1 === out.comps.orderKey2);

// ---- 1) startAutoLayout 的形参证据 ----
try {
  const fn = eda.pcb_Document.startAutoLayout;
  out.autoLayout = {
    arity: (typeof fn === 'function') ? fn.length : null,
    src: (typeof fn === 'function') ? String(fn).slice(0, 300) : null,
  };
} catch (e) { out.autoLayout = { err: errStr(e) }; }

const runLayout = async (tag) => {
  const t0 = Date.now();
  let job = null;
  try {
    const h = peelVal(await eda.pcb_Document.startAutoLayout());
    job = h && h.jobId;
  } catch (e) { return { tag, err: errStr(e) }; }
  if (!job) return { tag, err: 'no jobId' };
  let state = null, progress = 0;
  for (let i = 0; i < 120; i++) {
    await sleep(1500);
    try {
      const st = peelVal(await eda.pcb_Document.getAutoJobStatus(job));
      if (!st) continue;
      state = st.state; progress = st.progress;
      if (state === 'completed' || state === 'failed' || state === 'canceled') break;
    } catch (e) {}
  }
  await sleep(1200);   // 等坐标结算
  const m = await readPads();
  return { tag, job, state, progress, ms: Date.now() - t0,
           fp: m.fp, sizeMm: m.sizeMm, pads: m.pads };
};

// 复位：把每个器件搬回 base 坐标。返回复位后实际指纹，供调用方校验，
// 不许"搬了就算复位"——搬迁是否生效只认画布上的坐标。
const restore = async () => {
  const cs = peelVal(await eda.pcb_PrimitiveComponent.getAll()) || [];
  const byDes = {};
  for (const b of base) if (b.des) byDes[b.des] = b;
  let moved = 0, missed = 0;
  for (const c of cs) {
    let des = null;
    try { des = c.getState_Designator ? c.getState_Designator() : (c.designator || null); } catch (e) {}
    const b = des ? byDes[des] : null;
    if (!b || b.x === null || b.y === null) { missed++; continue; }
    try {
      if (typeof c.setState_X !== 'function') { missed++; continue; }
      c.setState_X(b.x);
      c.setState_Y(b.y);
      if (typeof c.setState_Rotation === 'function') c.setState_Rotation(b.rot);
      if (typeof c.done === 'function') await c.done();
      moved++;
    } catch (e) { missed++; }
  }
  await sleep(1500);
  const m = await readPads();
  return { moved, missed, fp: m.fp, sizeMm: m.sizeMm };
};

// ---- 2) 三段对照 ----
out.trials = [];
for (let k = 1; k <= 3; k++) {
  const r = await runLayout('L' + k);
  out.trials.push(r);
  if (k < 3) {
    const rs = await restore();
    rs.after = 'L' + k;
    rs.backToBase = (rs.fp === basePads.fp);
    out.restores = out.restores || [];
    out.restores.push(rs);
    // 复位没回到基准 → 后续比较全部作废，直接停
    if (rs.fp !== basePads.fp) { out.abort = '复位未回到基准指纹，实验作废'; break; }
  }
}

// ---- 3) 判定 ----
const fps = out.trials.map(t => t.fp);
out.verdict = {
  fingerprints: fps,
  allSame: fps.length === 3 && fps[0] === fps[1] && fps[1] === fps[2],
  allDifferent: new Set(fps).size === fps.length,
  restoresOk: (out.restores || []).every(r => r.backToBase),
  sizesMm: out.trials.map(t => t.sizeMm),
};

// ---- 4) 清理临时板 ----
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
        res = b.invoke(sid, CODE, timeout=900)
    finally:
        b.close_session(sid)

    (OUT_DIR / "probe9_result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for k in ["pre", "base", "comps", "compsMovable", "compsHasDone",
              "autoLayout", "trials", "restores", "verdict", "abort", "error"]:
        v = res.get(k)
        if v is not None:
            s = json.dumps(v, ensure_ascii=False)
            print(f"{k}: {s[:500]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

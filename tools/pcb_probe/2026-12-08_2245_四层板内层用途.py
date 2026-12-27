# -*- coding: utf-8 -*-
"""四层板：内层到底是「干净的地平面」还是「被布线器当成信号层用了」？

背景：官方参考工程与开源项目 easyboard 都用四层（L1 信号 / In1 GND / In2 5V / L4 信号），
理由是地平面独立成层、不依赖覆铜灌片。我们把 4 层设为默认之后，必须先确认一件事：

  · `IPCB_AutoRoutingProps` **没有顶层 layers 参数**，叠层由接口"从当前 PCB 实时读取"；
  · `engineConfig.layers` 只在 optimization=2 时生效，而我们的命中档是 completion（=1）；
  · 所以内层会不会被布线器拿去走线，取决于层自身的 type（SIGNAL / PLANE）与启用状态；
  · `PCB_Layer` 只有 `setTheNumberOfCopperLayers`，**没有** setLayerType——
    层类型改不了，只能靠新建时的默认值。

如果 In1(15) 默认是 SIGNAL，布线器就会在上面走线，我们再在 15 层覆 GND，
平面被走线切碎，效果还不如两层——这点必须先量清楚再对外宣称"四层更可靠"。

只读，不改板。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "i1_1"     # 由命令行参数覆盖
PCB_UUID = ""
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
const safe = (fn, dflt) => { try { const v = fn(); return (v === undefined ? dflt : v); } catch (e) { return dflt; } };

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
  const t = await eda.dmt_EditorControl.openDocument(%PCB%);
  if (t) await eda.dmt_EditorControl.waitForDocumentReady(t);
} catch (e) { out.openErr = errStr(e); }
await sleep(1500);

// 1) 叠层：每层 type / 启用状态 / 名字
out.layers = [];
try {
  const all = peelVal(await eda.pcb_Layer.getAllLayers()) || [];
  out.layerCount = all.length;
  for (const L of all) {
    const type = safe(() => L.type, null);
    // 只看铜层（SIGNAL / PLANE）和丝印，其它层噪声大
    if (type !== 'SIGNAL' && type !== 'PLANE') continue;
    out.layers.push({ id: safe(() => L.id, null), name: safe(() => L.name, null),
      type, status: safe(() => L.layerStatus, null) });
  }
} catch (e) { out.layerErr = errStr(e); }

// 2) 走线按层分布（关键：内层有没有非 GND 走线）
out.tracksByLayer = {};
out.trackNetsOnInner = {};
try {
  const lines = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
  out.trackTotal = lines.length;
  for (const l of lines) {
    const ly = safe(() => l.getState_Layer(), null);
    const net = safe(() => l.getState_Net(), null);
    const k = String(ly);
    out.tracksByLayer[k] = (out.tracksByLayer[k] || 0) + 1;
    if (ly === 15 || ly === 16) {
      const nk = k + '|' + String(net);
      out.trackNetsOnInner[nk] = (out.trackNetsOnInner[nk] || 0) + 1;
    }
  }
} catch (e) { out.trackErr = errStr(e); }

// 3) 灌铜按层分布 + 网络
out.poured = [];
try {
  const list = peelVal(await eda.pcb_PrimitivePoured.getAll()) || [];
  for (const p of list) {
    out.poured.push({ layer: safe(() => p.getState_Layer(), null),
      net: safe(() => p.getState_Net(), null) });
  }
} catch (e) { out.pouredErr = errStr(e); }

// 4) 覆铜边框按层
out.pourFrames = [];
try {
  const list = peelVal(await eda.pcb_PrimitivePour.getAll()) || [];
  for (const p of list) {
    out.pourFrames.push({ layer: safe(() => p.getState_Layer(), null),
      net: safe(() => p.getState_Net(), null) });
  }
} catch (e) { out.pourFrameErr = errStr(e); }

// 5) 过孔数（内层走线换层会用它）
try {
  const v = peelVal(await eda.pcb_PrimitiveVia.getAll()) || [];
  out.viaTotal = v.length;
} catch (e) { out.viaErr = errStr(e); }

return out;
"""


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True, help="工程 UUID")
    ap.add_argument("--pcb", required=True, help="PCB UUID")
    ap.add_argument("--tag", required=True, help="输出文件标签，如 i1_1")
    a = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    code = CODE.replace("%PROJECT%", json.dumps(a.project)).replace("%PCB%", json.dumps(a.pcb))
    try:
        res = b.invoke(sid, code, timeout=600)
    finally:
        b.close_session(sid)

    out_json = OUT_DIR / f"2026-12-08_2245_四层板内层用途_{a.tag}.json"
    out_json.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    print("opened:", res.get("opened"), "| 层总数:", res.get("layerCount"))
    for k in ("error", "openErr", "layerErr", "trackErr", "pouredErr"):
        if res.get(k):
            print(f"!! {k}: {res[k]}")

    print("\n=== 铜层（type / 启用状态）===")
    for L in res.get("layers") or []:
        print(f"  id={L.get('id'):<3} {str(L.get('name')):<12} type={L.get('type'):<7} status={L.get('status')}")

    print("\n=== 走线按层 ===", json.dumps(res.get("tracksByLayer"), ensure_ascii=False),
          "总", res.get("trackTotal"))
    inner = res.get("trackNetsOnInner") or {}
    if inner:
        print("=== 内层走线（层|网络 → 段数）— 有非 GND 就说明平面被切 ===")
        for k, v in sorted(inner.items(), key=lambda x: -x[1]):
            print(f"  {k} → {v}")
    else:
        print("=== 内层没有任何走线（平面是干净的）===")

    print("\n=== 灌铜 ===", json.dumps(res.get("poured"), ensure_ascii=False))
    print("=== 覆铜边框 ===", json.dumps(res.get("pourFrames"), ensure_ascii=False))
    print("=== 过孔 ===", res.get("viaTotal"))
    print("输出:", out_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

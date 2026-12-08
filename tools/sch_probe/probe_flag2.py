# -*- coding: utf-8 -*-
"""探针二：导线带网络名会不会被 EDA 自动挂 NetLabel（"符号+文字重复"的成因验证）。

变体：
  A 裸导线（空名）+ 网络符号            → 已知：不产生标签
  B 带网络名的导线（不放假符号）        → 本次要测
  C 带网络名的导线 + 网络符号            → 本次要测（复现真实链路的做法）
  D 裸导线 + 网络符号 + 手动 addNetLabel → 对照

用法:
    python tools/sch_probe/probe_flag2.py [out_dir]
"""
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

OUT_DIR = Path(sys.argv[1] if len(sys.argv) > 1 else "D:/ai_work/tmp/sch_probe_flag2")
# 种子工程：只用来恢复登录上下文（客户端刚起时 createProject 会失败）
SEED_UUID = sys.argv[2] if len(sys.argv) > 2 else "83cdc1dd603c460bb8ee5c3181c4866f"

CODE = r"""
const out = { steps: [] };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 300);
const b64Of = async (blob) => {
  const buf = new Uint8Array(await blob.arrayBuffer());
  let bin = ''; const CH = 0x8000;
  for (let i = 0; i < buf.length; i += CH) bin += String.fromCharCode.apply(null, buf.subarray(i, i + CH));
  return btoa(bin);
};
try {
  // 预热：无界面会话里用户上下文可能未就绪（createProject 会读 username）。
  // 实测：客户端进程刚起时 createProject 会报 "reading 'username'"，
  // 先打开任意一个已有工程即可恢复上下文，再建新工程就正常。
  out.stage = 'warmup';
  if (%SEED%) {
    try {
      await eda.dmt_Project.openProject(%SEED%);
      for (let i = 0; i < 10; i++) {
        try { if (await eda.dmt_Project.waitForReady()) { out.seedReady = true; break; } } catch (e) {}
        await sleep(800);
      }
    } catch (e) { out.seedErr = errStr(e); }
  }
  out.stage = 'createProject';
  let uuid = null;
  for (let i = 0; i < 20 && !uuid; i++) {
    try { uuid = await eda.dmt_Project.createProject('wishcast_flag_probe2', undefined, undefined, undefined, 'flag probe2'); }
    catch (e) { out.createErr = errStr(e); await sleep(1000); }
  }
  if (!uuid) { out.error = '建工程失败'; return out; }
  out.projectUuid = String(uuid);
  await eda.dmt_Project.openProject(out.projectUuid);
  await eda.dmt_Project.waitForReady();

  let schList = [];
  for (let i = 0; i < 18 && !schList.length; i++) {
    try { const si = await eda.dmt_Schematic.getAllSchematicsInfo(); if (si && si.length) { schList = si; break; } }
    catch (e) {}
    await sleep(700);
  }
  if (!schList.length) { out.error = '没有原理图'; return out; }
  const sch0 = schList[0];
  const page0 = (sch0.page && sch0.page[0]) || null;
  const base = { projectId: out.projectUuid, schematicName: sch0.name, pageName: page0 ? page0.name : null };
  const tree = await eda.dmt_EditorControl.getSplitScreenTree();
  await eda.dmt_EditorControl.openDocument(page0.uuid, (tree && tree.id) || null);
  await eda.dmt_EditorControl.waitForDocumentReady(page0.uuid, 25000);

  const refresh = async () => {
    try { await eda.sch_Document.save(); } catch (e) {}
    try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
    await sleep(1000);
  };
  const readEls = async () => {
    const raw = peelVal(await eda.sch_Document.getElementsInRegion(Object.assign({}, base, {
      region: { minX: -200, minY: -200, maxX: 1400, maxY: 1000 } })));
    const arr = Array.isArray(raw) ? raw : ((raw && (raw.elements || raw.items)) || []);
    return arr.map(e => ({ type: String(e.type || e.kind || ''), net: e.net || null,
                           x: e.x, y: e.y, rotation: e.rotation === undefined ? null : e.rotation }));
  };

  // A：裸导线 + 符号
  await eda.sch_PrimitiveWire.create([200, 600, 200, 560], '');
  await eda.sch_PrimitiveComponent.createNetFlag('Ground', 'GND_A', 200, 600, 0, false);
  // B：带名导线，无符号
  await eda.sch_PrimitiveWire.create([400, 600, 400, 560], 'GND_B');
  // C：带名导线 + 符号
  await eda.sch_PrimitiveWire.create([600, 600, 600, 560], 'GND_C');
  await eda.sch_PrimitiveComponent.createNetFlag('Ground', 'GND_C', 600, 600, 0, false);
  // D：裸导线 + 符号 + 手动标签（对照，确认手动标签长什么样）
  await eda.sch_PrimitiveWire.create([800, 600, 800, 560], '');
  await eda.sch_PrimitiveComponent.createNetFlag('Ground', 'GND_D', 800, 600, 0, false);
  try {
    await eda.sch_SourcePrimitiveAttribute.addNetLabel(
      Object.assign({}, base, { net: 'GND_D', x: 800, y: 580 }));
  } catch (e) { out.manualLabelErr = errStr(e); }

  await refresh();
  out.els = await readEls();
  out.tally = {};
  for (const e of out.els) out.tally[e.type] = (out.tally[e.type] || 0) + 1;

  // 导线实际网络名
  try {
    const wl = await eda.sch_PrimitiveWire.getAll();
    const arr = Array.isArray(wl) ? wl : ((wl && Array.isArray(wl.value)) ? wl.value : []);
    out.wires = arr.map(w => ({
      net: (typeof w.getState_Net === 'function') ? w.getState_Net() : null,
      line: (typeof w.getState_Line === 'function') ? w.getState_Line() : null,
    }));
  } catch (e) { out.wiresErr = errStr(e); }

  const f = peelVal(await eda.sch_ManufactureData.getExportDocumentFile(
    'probe2', 'PNG', { theme: 'Black on White', lineWidth: 'Always 1px' }, 'Current Schematic Page'));
  if (f) out.image = { size: f.size, b64: await b64Of(f) };
  out.steps.push('done');
} catch (e) { out.error = errStr(e); }
return out;
""".replace("%SEED%", json.dumps(SEED_UUID))


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=400)
    finally:
        b.close_session(sid)
    img = res.pop("image", None)
    if img and img.get("b64"):
        p = OUT_DIR / "probe2.png"
        p.write_bytes(base64.b64decode(img["b64"]))
        res["image_saved"] = str(p)
    (OUT_DIR / "probe2.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in res.items() if k != "els"}, ensure_ascii=False, indent=1)[:2500])
    print("els:", json.dumps(res.get("els"), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

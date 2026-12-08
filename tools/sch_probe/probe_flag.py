# -*- coding: utf-8 -*-
"""探针：网络符号（net flag）的方向、占位与"双文字"成因。

要回答的问题：
  Q1 rotation 0/90/180/270 各自朝哪边？（Power 与 Ground 是否不同）
  Q2 createNetFlag 会不会自动附带一个 NetLabel？位置在哪？
  Q3 删掉自动附带的 NetLabel 后，符号自身还显示网络名吗？网络归属还在吗？
  Q4 updateNetLabel 能不能把文字挪到别处/转向？

做法：新建临时工程，只放导线 + 4 个方向的 Ground/Power 符号，导出 PNG 看图，
再逐个读回区域图元。探针只动自己新建的工程。

用法:
    python tools/sch_probe/probe_flag.py [out_dir]
"""
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

OUT_DIR = Path(sys.argv[1] if len(sys.argv) > 1 else "D:/ai_work/tmp/sch_probe_flag")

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
  // ---- 建工程 ----
  out.stage = 'createProject';
  let uuid = null;
  for (let i = 0; i < 20 && !uuid; i++) {
    try { uuid = await eda.dmt_Project.createProject('wishcast_flag_probe', undefined, undefined, undefined, 'flag probe'); }
    catch (e) { out.createErr = errStr(e); await sleep(1000); }
  }
  if (!uuid) { out.error = '建工程失败：' + (out.createErr || ''); return out; }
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
  out.page = { schematicName: sch0.name, pageName: page0 ? page0.name : null, pageUuid: page0 ? page0.uuid : null };
  const tree = await eda.dmt_EditorControl.getSplitScreenTree();
  await eda.dmt_EditorControl.openDocument(page0.uuid, (tree && tree.id) || null);
  await eda.dmt_EditorControl.waitForDocumentReady(page0.uuid, 25000);
  out.steps.push('openPage');

  const refresh = async () => {
    try { await eda.sch_Document.save(); } catch (e) {}
    try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
    await sleep(1000);
  };

  // ---- 摆 8 个符号：Ground / Power × 4 个方向，各自挂一小段导线 ----
  // 布局：两行四列，列距 200，行距 150
  const made = [];
  const rots = [0, 90, 180, 270];
  for (let r = 0; r < 2; r++) {
    const type = r === 0 ? 'Ground' : 'Power';
    const net = r === 0 ? 'GND' : 'VBUS';
    for (let c = 0; c < 4; c++) {
      const x = 200 + c * 200, y = 250 + r * 150;
      // 导线：从锚点往"来路"方向画 40 单位（模拟引脚出线）
      const back = { 0: [0, -40], 90: [-40, 0], 180: [0, 40], 270: [40, 0] }[rots[c]];
      try { await eda.sch_PrimitiveWire.create([x, y, x + back[0], y + back[1]], ''); }
      catch (e) { out.wireErr = (out.wireErr || '') + errStr(e) + ';'; }
      let fl = null;
      try { fl = await eda.sch_PrimitiveComponent.createNetFlag(type, net, x, y, rots[c], false); }
      catch (e) { out.flagErr = (out.flagErr || '') + errStr(e) + ';'; }
      made.push({ type, net, x, y, rot: rots[c],
                  id: (fl && fl.getState_PrimitiveId) ? fl.getState_PrimitiveId() : null });
    }
  }
  out.made = made;
  await refresh();
  out.steps.push('flags');

  const readEls = async () => {
    const raw = peelVal(await eda.sch_Document.getElementsInRegion(Object.assign({}, base, {
      region: { minX: -200, minY: -200, maxX: 1400, maxY: 1000 } })));
    const arr = Array.isArray(raw) ? raw : ((raw && (raw.elements || raw.items)) || []);
    return arr.map(e => ({ type: String(e.type || e.kind || ''), id: e.primitiveId || e.id || null,
                           net: e.net || null, x: e.x, y: e.y,
                           rotation: e.rotation === undefined ? null : e.rotation,
                           mirror: e.mirror === undefined ? null : e.mirror }));
  };
  out.els1 = await readEls();

  // ---- 导出第一张图 ----
  const shot = async (tag) => {
    const f = peelVal(await eda.sch_ManufactureData.getExportDocumentFile(
      'probe_' + tag, 'PNG', { theme: 'Black on White', lineWidth: 'Always 1px' },
      'Current Schematic Page'));
    if (!f) return null;
    return { size: f.size, b64: await b64Of(f) };
  };
  const img1 = await shot('a');
  if (img1) out.imageA = img1;

  // ---- Q3/Q4：对第一个 Ground（rot=0）和第一个 Power（rot=0）动手 ----
  // 找到它们的自动 NetLabel（锚点离符号锚点最近的那个）
  const autoLabels = out.els1.filter(e => /NetLabel/i.test(e.type));
  out.autoLabels = autoLabels;
  const nearest = (f) => {
    let best = null, bd = 1e9;
    for (const l of autoLabels) {
      const d = Math.abs(l.x - f.x) + Math.abs(l.y - f.y);
      if (d < bd) { bd = d; best = l; }
    }
    return best;
  };
  const g0 = made[0], p0 = made[4];
  const lg = nearest(g0), lp = nearest(p0);
  out.pick = { g0: { flag: g0, label: lg }, p0: { flag: p0, label: lp } };

  // Ground 的自动标签：删掉
  if (lg) {
    try {
      const r = peelVal(await eda.sch_SourcePrimitiveAttribute.removeNetLabel(
        Object.assign({}, base, { primitiveId: lg.id })));
      out.removeGroundLabel = r;
    } catch (e) { out.removeGroundLabelErr = errStr(e); }
  }
  // Power 的自动标签：挪到锚点左上方并旋转 90
  if (lp) {
    try {
      const r = peelVal(await eda.sch_SourcePrimitiveAttribute.updateNetLabel(
        Object.assign({}, base, { primitiveId: lp.id, x: lp.x - 30, y: lp.y + 30, rotation: 90 })));
      out.movePowerLabel = r;
    } catch (e) { out.movePowerLabelErr = errStr(e); }
  }
  await refresh();
  out.els2 = await readEls();
  const img2 = await shot('b');
  if (img2) out.imageB = img2;

  // ---- 网络归属是否还在：读导线/符号的 net ----
  try {
    const wl = await eda.sch_PrimitiveWire.getAll();
    const arr = Array.isArray(wl) ? wl : ((wl && Array.isArray(wl.value)) ? wl.value : []);
    out.wireNets = arr.map(w => ({
      net: (typeof w.getState_Net === 'function') ? w.getState_Net() : null,
      line: (typeof w.getState_Line === 'function') ? w.getState_Line() : null,
    }));
  } catch (e) { out.wireNetsErr = errStr(e); }
  out.steps.push('done');
} catch (e) { out.error = errStr(e); }
return out;
"""


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=400)
    finally:
        b.close_session(sid)

    for tag in ("imageA", "imageB"):
        img = res.pop(tag, None)
        if img and img.get("b64"):
            p = OUT_DIR / f"probe_{tag}.png"
            p.write_bytes(base64.b64decode(img["b64"]))
            res[tag + "_saved"] = str(p)
    (OUT_DIR / "probe.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    brief = {k: v for k, v in res.items() if k not in ("els1", "els2")}
    print(json.dumps(brief, ensure_ascii=False, indent=1)[:3500])
    print("els1:", json.dumps(res.get("els1"), ensure_ascii=False)[:1500])
    print("els2:", json.dumps(res.get("els2"), ensure_ascii=False)[:1500])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

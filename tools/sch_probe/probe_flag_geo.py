# -*- coding: utf-8 -*-
"""探针：内省网络符号（NetFlag）图元暴露了哪些几何/状态接口。

目的：拿到"符号 + 网络名文字"的真实包围盒，直接用接口而不是从导出图像素反推
（像素反推依赖导出图尺寸与坐标映射，换个页面尺寸就失效）。

用法:
    python tools/sch_probe/probe_flag_geo.py [out_dir]
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

OUT_DIR = Path(sys.argv[1] if len(sys.argv) > 1 else "D:/ai_work/tmp/sch_probe_flaggeo")

CODE = r"""
const out = { steps: [] };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'ok' in r && 'value' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 300);
try {
  out.stage = 'createProject';
  let uuid = null;
  for (let i = 0; i < 20 && !uuid; i++) {
    try { uuid = await eda.dmt_Project.createProject('wishcast_flaggeo', undefined, undefined, undefined, 'flag geo probe'); }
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

  // 一个 Ground（水平朝右）与一个 Power（水平朝右），各挂一小段导线
  const mk = async (type, net, x, y, rot) => {
    const back = { 0: [0, -40], 90: [-40, 0], 180: [0, 40], 270: [40, 0] }[rot];
    try { await eda.sch_PrimitiveWire.create([x, y, x + back[0], y + back[1]], ''); } catch (e) {}
    return await eda.sch_PrimitiveComponent.createNetFlag(type, net, x, y, rot, false);
  };
  const g = await mk('Ground', 'ABCDEFGH', 300, 400, 270);
  const p = await mk('Power', 'ABCDEFGH', 300, 200, 270);
  try { await eda.sch_Document.save(); } catch (e) {}
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
  await sleep(1200);

  const introspect = (obj) => {
    const names = new Set();
    let o = obj;
    while (o && o !== Object.prototype) {
      for (const n of Object.getOwnPropertyNames(o)) names.add(n);
      o = Object.getPrototypeOf(o);
    }
    return Array.from(names).filter(n => /state|geo|box|bound|text|attr|size|rect/i.test(n)).sort();
  };
  const dump = async (tag, obj) => {
    const rec = { tag, methods: introspect(obj), values: {} };
    for (const n of rec.methods) {
      if (typeof obj[n] !== 'function') continue;
      try { rec.values[n] = await obj[n](); } catch (e) { rec.values[n] = 'ERR ' + errStr(e).slice(0, 80); }
    }
    return rec;
  };
  out.ground = await dump('Ground', g);
  out.power = await dump('Power', p);

  // 源数据层的几何接口
  for (const [tag, obj] of [['Ground', g], ['Power', p]]) {
    const id = obj && obj.getState_PrimitiveId ? obj.getState_PrimitiveId() : null;
    if (!id) continue;
    const rec = {};
    for (const [name, fn] of [
      ['sch_SourcePrimitiveComponent.getGeometry', () => eda.sch_SourcePrimitiveComponent.getGeometry(Object.assign({}, base, { primitiveId: id }))],
      ['sch_SourcePrimitiveComponent.get', () => eda.sch_SourcePrimitiveComponent.get(Object.assign({}, base, { primitiveId: id }))],
      ['sch_SourcePrimitiveAttribute.get', () => eda.sch_SourcePrimitiveAttribute.get(Object.assign({}, base, { primitiveId: id }))],
    ]) {
      try { rec[name] = peelVal(await fn()); } catch (e) { rec[name] = 'ERR ' + errStr(e).slice(0, 120); }
    }
    out['src_' + tag] = rec;
  }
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
    (OUT_DIR / "flag_geo.json").write_text(json.dumps(res, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
    for tag in ("ground", "power"):
        r = res.get(tag) or {}
        print("==", tag, "methods:", r.get("methods"))
        for k, v in (r.get("values") or {}).items():
            print("   ", k, "=", json.dumps(v, ensure_ascii=False)[:300])
    for tag in ("src_Ground", "src_Power"):
        r = res.get(tag) or {}
        print("==", tag)
        for k, v in r.items():
            print("   ", k, "=", json.dumps(v, ensure_ascii=False)[:600])
    if res.get("error"):
        print("ERROR:", res["error"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

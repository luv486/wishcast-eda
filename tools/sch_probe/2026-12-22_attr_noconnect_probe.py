# -*- coding: utf-8 -*-
"""只读探针：列出工程内各元件的源数据属性（查 ATTRMATCHCODE 指向的差异），
并确认 sch_SourcePin.setNoConnect 接口可用。

用法:
    python tools/sch_probe/2026-12-22_attr_noconnect_probe.py <project_uuid>
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT = sys.argv[1] if len(sys.argv) > 1 else "f7d6096d3aac40fdbb22950ce862c85b"

JS = r"""
const out = { stage: 'probe', comps: [], drc: null, err: null };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 300);
const PROJECT = %PROJECT%;
try {
  let opened = false;
  for (let a = 0; a < 5 && !opened; a++) {
    try { await eda.dmt_Project.openProject(PROJECT); } catch (e) {}
    for (let i = 0; i < 10; i++) {
      try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
      await sleep(800);
    }
    if (!opened) await sleep(1500);
  }
  if (!opened) { out.error = '工程打不开'; return out; }
  let schList = [];
  for (let i = 0; i < 18 && !schList.length; i++) {
    try { const si = await eda.dmt_Schematic.getAllSchematicsInfo(); if (si && si.length) { schList = si; break; } } catch (e) {}
    await sleep(700);
  }
  const sch0 = schList[0];
  const page0 = (sch0.page && sch0.page[0]) || null;
  const base = { projectId: PROJECT, schematicName: sch0.name, pageName: page0 ? page0.name : null };
  const tree = await eda.dmt_EditorControl.getSplitScreenTree();
  const splitId = (tree && tree.id) || null;
  if (page0 && splitId) {
    await eda.dmt_EditorControl.openDocument(page0.uuid, splitId);
    await eda.dmt_EditorControl.waitForDocumentReady(page0.uuid, 25000);
  }
  let els = [];
  try {
    const raw = peelVal(await eda.sch_Document.getElementsInRegion(Object.assign({}, base, {
      region: { minX: -200, minY: -200, maxX: 1400, maxY: 1100 } })));
    els = Array.isArray(raw) ? raw : ((raw && (raw.elements || raw.items)) || []);
  } catch (e) { out.elementsErr = errStr(e); }
  for (const e of els) {
    const t = String(e.type || e.kind || e.primitiveType || '');
    if (!/Component/i.test(t) || /NetFlag/i.test(t)) continue;
    const id = e.primitiveId || e.id;
    if (!id) continue;
    try {
      const det = peelVal(await eda.sch_SourcePrimitiveComponent.get(Object.assign({}, base, { primitiveId: id })));
      if (!det) continue;
      const props = det.properties || {};
      const pk = Object.keys(props).sort();
      const pinInfo = [];
      for (const p of (det.pins || [])) {
        let nc = null;
        try { nc = p.noConnect === undefined ? (p.isNoConnect === undefined ? undefined : p.isNoConnect) : p.noConnect; } catch (e2) {}
        pinInfo.push({ pinId: p.pinId, pinNumber: String(p.pinNumber), pinName: String(p.pinName || ''),
                       noConnect: nc === undefined ? 'undef' : nc });
      }
      out.comps.push({ designator: det.designator, primitiveId: id, propKeys: pk, props: props,
                       pinCount: pinInfo.length, pins: pinInfo.slice(0, 20),
                       detKeys: Object.keys(det).sort() });
    } catch (e) { out.comps.push({ primitiveId: id, err: errStr(e) }); }
  }
  try {
    const dr = peelVal(await eda.sch_Drc.check(true, false, true));
    const list = Array.isArray(dr) ? dr : (dr && dr.errors) || [];
    out.drc = list.slice(0, 10);
  } catch (e) { out.drcErr = errStr(e); }
  out.hasSetNoConnect = !!(eda.sch_SourcePin && typeof eda.sch_SourcePin.setNoConnect === 'function');
  out.hasSourceCompGet = !!(eda.sch_SourcePrimitiveComponent && typeof eda.sch_SourcePrimitiveComponent.get === 'function');
  out.schSourcePinKeys = eda.sch_SourcePin ? Object.getOwnPropertyNames(Object.getPrototypeOf(eda.sch_SourcePin) || {}).slice(0, 40) : null;
} catch (e) { out.error = errStr(e); }
return out;
"""


def main() -> int:
    be = LcedaBackend()
    ok, why = be.available()
    print("backend:", why, flush=True)
    if not ok:
        return 1
    sid = be.open_session(headless=True)
    try:
        res = be.invoke(sid, JS.replace("%PROJECT%", json.dumps(PROJECT)), timeout=180)
    finally:
        be.close_session(sid)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""探针三：在已有工程里验证三件事（不新建工程，客户端建工程当前不可用）。

  Q1 网络标签在四个出线方向上的文字占位（横排/竖排、往哪边伸）
  Q2 Power / Ground 符号的"伸出方向"是否与预期一致（Power 需在 Ground 基础上 +180°）
  Q3 裸导线（空名）+ 网络符号 能否把真实元件的引脚命名成该网络
     —— 这是"去掉符号旁重复文字"改法的电气前提

用法:
    python tools/sch_probe/probe_flag3.py <project_uuid> [out_dir]
"""
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = sys.argv[1] if len(sys.argv) > 1 else "83cdc1dd603c460bb8ee5c3181c4866f"
OUT_DIR = Path(sys.argv[2] if len(sys.argv) > 2 else "D:/ai_work/tmp/sch_probe_flag3")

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
  let opened = false;
  for (let a = 0; a < 5 && !opened; a++) {
    try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
    for (let i = 0; i < 10; i++) {
      try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
      await sleep(800);
    }
    if (!opened) await sleep(1500);
  }
  if (!opened) { out.error = '工程打不开'; return out; }

  let schList = [];
  for (let i = 0; i < 18 && !schList.length; i++) {
    try { const si = await eda.dmt_Schematic.getAllSchematicsInfo(); if (si && si.length) { schList = si; break; } }
    catch (e) {}
    await sleep(700);
  }
  const sch0 = schList[0];
  const page0 = (sch0.page && sch0.page[0]) || null;
  const base = { projectId: %PROJECT%, schematicName: sch0.name, pageName: page0 ? page0.name : null };
  const tree = await eda.dmt_EditorControl.getSplitScreenTree();
  await eda.dmt_EditorControl.openDocument(page0.uuid, (tree && tree.id) || null);
  await eda.dmt_EditorControl.waitForDocumentReady(page0.uuid, 25000);
  out.steps.push('openPage');

  const refresh = async () => {
    try { await eda.sch_Document.save(); } catch (e) {}
    try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
    await sleep(1000);
  };

  // ---------- Q1：四个方向的短线 + 标签 ----------
  // 短线从 (x,y) 往四个方向伸 40，标签挂在线端
  const labelCases = [
    { tag: 'L_RIGHT', x: 150, y: 700, dir: [1, 0] },
    { tag: 'L_LEFT',  x: 350, y: 700, dir: [-1, 0] },
    { tag: 'L_UP',    x: 550, y: 700, dir: [0, 1] },
    { tag: 'L_DOWN',  x: 750, y: 700, dir: [0, -1] },
  ];
  out.labelCases = [];
  for (const c of labelCases) {
    const ex = c.x + c.dir[0] * 40, ey = c.y + c.dir[1] * 40;
    try { await eda.sch_PrimitiveWire.create([c.x, c.y, ex, ey], ''); } catch (e) { out.wireErr = errStr(e); }
    out.labelCases.push({ tag: c.tag, x: c.x, y: c.y, ex, ey, dir: c.dir });
  }
  await refresh();
  for (const c of out.labelCases) {
    try {
      const lr = peelVal(await eda.sch_SourcePrimitiveAttribute.addNetLabel(
        Object.assign({}, base, { net: 'NET_' + c.tag, x: c.ex, y: c.ey })));
      c.label = lr && lr.primitiveId ? 'ok' : JSON.stringify(lr).slice(0, 80);
    } catch (e) { c.label = 'err ' + errStr(e); }
  }

  // ---------- Q2：符号方向（Power = Ground 约定 + 180°）----------
  // 期望：符号伸出方向 = 出线方向（远离来路）
  const flagCases = [
    { tag: 'G_RIGHT', kind: 'gnd', type: 'Ground', net: 'FG_R', x: 150, y: 600, dir: [1, 0],  rot: 270 },
    { tag: 'G_LEFT',  kind: 'gnd', type: 'Ground', net: 'FG_L', x: 350, y: 600, dir: [-1, 0], rot: 90 },
    { tag: 'G_UP',    kind: 'gnd', type: 'Ground', net: 'FG_U', x: 550, y: 600, dir: [0, 1],  rot: 180 },
    { tag: 'G_DOWN',  kind: 'gnd', type: 'Ground', net: 'FG_D', x: 750, y: 600, dir: [0, -1], rot: 0 },
    { tag: 'P_RIGHT', kind: 'pwr', type: 'Power',  net: 'FP_R', x: 150, y: 500, dir: [1, 0],  rot: 90 },
    { tag: 'P_LEFT',  kind: 'pwr', type: 'Power',  net: 'FP_L', x: 350, y: 500, dir: [-1, 0], rot: 270 },
    { tag: 'P_UP',    kind: 'pwr', type: 'Power',  net: 'FP_U', x: 550, y: 500, dir: [0, 1],  rot: 0 },
    { tag: 'P_DOWN',  kind: 'pwr', type: 'Power',  net: 'FP_D', x: 750, y: 500, dir: [0, -1], rot: 180 },
  ];
  out.flagCases = [];
  for (const c of flagCases) {
    // 来路：从锚点往 -dir 画 40（模拟引脚出线）
    const bx = c.x - c.dir[0] * 40, by = c.y - c.dir[1] * 40;
    try { await eda.sch_PrimitiveWire.create([bx, by, c.x, c.y], ''); } catch (e) { out.wireErr2 = errStr(e); }
    let fl = null;
    try { fl = await eda.sch_PrimitiveComponent.createNetFlag(c.type, c.net, c.x, c.y, c.rot, false); }
    catch (e) { out.flagErr = errStr(e); }
    out.flagCases.push(Object.assign({}, c, {
      id: (fl && fl.getState_PrimitiveId) ? fl.getState_PrimitiveId() : null }));
  }
  await refresh();

  // ---------- Q3：真实元件 + 裸导线 + 符号 ----------
  out.comp = null;
  try {
    const libUuid = await eda.lib_LibrariesList.getSystemLibraryUuid();
    let arr = [];
    for (let k = 0; k < 10 && !arr.length; k++) {
      try {
        const r = peelVal(await eda.lib_Device.search('5.1k', libUuid, undefined, undefined, 20, 1));
        arr = Array.isArray(r) ? r : ((r && r.list) || []);
      } catch (e) { out.searchErr = errStr(e); }
      if (!arr.length) await sleep(600);
    }
    if (arr.length) {
      const dev = arr[0];
      const added = await eda.sch_SourcePrimitiveComponent.add(Object.assign({}, base, {
        libraryUuid: dev.libraryUuid || libUuid, name: dev.name,
        x: 950, y: 600, designator: 'R_T', rotation: 0,
      }));
      const pid = added && added.value ? added.value.primitiveId : (added && added.primitiveId) || null;
      out.comp = { name: dev.name, primitiveId: pid };
      await refresh();
      const det = peelVal(await eda.sch_SourcePrimitiveComponent.get(
        Object.assign({}, base, { primitiveId: pid })));
      out.comp.pins = (det && det.pins || []).map(p => ({ pinNumber: String(p.pinNumber), x: p.x, y: p.y }));
      const p1 = out.comp.pins[0];
      if (p1) {
        // 裸导线从 1 脚往右 40，再放 Ground 符号（rot 270 = 向右伸）
        await eda.sch_PrimitiveWire.create([p1.x, p1.y, p1.x + 40, p1.y], '');
        await eda.sch_PrimitiveComponent.createNetFlag('Ground', 'Q3_GND', p1.x + 40, p1.y, 270, false);
        // 2 脚：裸导线往左 40 + 手动标签（对照：标签命名）
        const p2 = out.comp.pins[1];
        if (p2) {
          await eda.sch_PrimitiveWire.create([p2.x, p2.y, p2.x - 40, p2.y], '');
        }
        await refresh();
        if (p2) {
          await eda.sch_SourcePrimitiveAttribute.addNetLabel(
            Object.assign({}, base, { net: 'Q3_NET', x: p2.x - 40, y: p2.y }));
        }
        await refresh();
        await sleep(800);
      }
    } else { out.compErr = '库里搜不到 5.1k'; }
  } catch (e) { out.compErr = errStr(e); }

  // ---------- 读回 ----------
  const raw = peelVal(await eda.sch_Document.getElementsInRegion(Object.assign({}, base, {
    region: { minX: -200, minY: -200, maxX: 1400, maxY: 1000 } })));
  const els = Array.isArray(raw) ? raw : ((raw && (raw.elements || raw.items)) || []);
  out.tally = {};
  for (const e of els) { const t = String(e.type || e.kind || ''); out.tally[t] = (out.tally[t] || 0) + 1; }
  out.labels = els.filter(e => /NetLabel/i.test(String(e.type || e.kind || '')))
    .map(e => ({ net: e.net, x: e.x, y: e.y, rotation: e.rotation === undefined ? null : e.rotation }));
  out.flags = els.filter(e => /NetFlag/i.test(String(e.type || e.kind || '')))
    .map(e => ({ net: e.net, x: e.x, y: e.y, rotation: e.rotation === undefined ? null : e.rotation }));

  // 网表：R_T 的两个脚实际落在哪个网络
  try {
    const nlRaw = peelVal(await eda.sch_Netlist.getNetlist('JLCEDA'));
    const nl = typeof nlRaw === 'string' ? JSON.parse(nlRaw) : nlRaw;
    const comps = (nl && nl.components) || {};
    out.netlist = [];
    for (const k in comps) {
      const c = comps[k] || {};
      const dg = (c.props && c.props.Designator) || null;
      const pm = c.pinInfoMap || {};
      const pins = {};
      for (const pn in pm) pins[String(pn)] = String((pm[pn] || {}).net || '');
      out.netlist.push({ designator: dg, pins });
    }
  } catch (e) { out.netlistErr = errStr(e); }

  try {
    const wl = await eda.sch_PrimitiveWire.getAll();
    const arr2 = Array.isArray(wl) ? wl : ((wl && Array.isArray(wl.value)) ? wl.value : []);
    out.wireNets = arr2.map(w => (typeof w.getState_Net === 'function') ? w.getState_Net() : null);
  } catch (e) { out.wireNetsErr = errStr(e); }

  const f = peelVal(await eda.sch_ManufactureData.getExportDocumentFile(
    'probe3', 'PNG', { theme: 'Black on White', lineWidth: 'Always 1px' }, 'Current Schematic Page'));
  if (f) out.image = { size: f.size, b64: await b64Of(f) };
  out.steps.push('done');
} catch (e) { out.error = errStr(e); }
return out;
""".replace("%PROJECT%", json.dumps(PROJECT_UUID))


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
        p = OUT_DIR / "probe3.png"
        p.write_bytes(base64.b64decode(img["b64"]))
        res["image_saved"] = str(p)
    (OUT_DIR / "probe3.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in res.items() if k not in ("labels", "flags")},
                     ensure_ascii=False, indent=1)[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

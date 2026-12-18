# -*- coding: utf-8 -*-
"""探针：多脚网络用「T 形干线 + 竖向支线」真实连线，EDA 是否认成同一个网络。

要回答的问题（决定原理图优化里「关键网络真实连线」怎么实现）：
  Q1 同网络 3 个引脚用多段空名导线（create 空名）在顶点处分叉，是否会被并成一个 WIRE 组？
  Q2 在干线上只挂 1 个网络标签，3 个引脚是否都归到这个网络？（读网表逐脚看）
  Q3 在干线端只放 1 个 Power 符号，3 个引脚是否都归到该网络？
  Q4 DRC 是否报错（T 形连接、OVERLAP、网格等）？

做法：新建临时工程，放 3 颗电阻 R1/R2/R3（同轮廓），
  - 用 3 个电阻的 2 脚各引一段竖线到上方同一条水平干线（干线上在每个分支点断开成顶点）；
  - 干线中点挂 1 个网络标签 'KEYBUS'，读网表看 R1.2/R2.2/R3.2 是否都变成 KEYBUS；
  - 再测一遍用 1 个 Power 符号 'VIN' 挂干线端；
  - 导出 PNG 目检。探针只动自己新建的工程。

用法: python tools/sch_probe/2026-12-18_1840_多脚网络T形连线探针.py [out_dir]
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

OUT_DIR = Path(sys.argv[1] if len(sys.argv) > 1 else "D:/ai_work/tmp/sch_tree_probe")
OUT_DIR.mkdir(parents=True, exist_ok=True)

CODE = r"""
const out = { steps: [] };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 300);
try {
  // 预热（与生产模板同款）
  let warmed = false;
  for (let i = 0; i < 30; i++) {
    try {
      const u = eda.sys_Environment.getUserInfo() || {};
      await eda.dmt_Project.getAllProjectsUuid().catch(() => null);
      if (u.username) { warmed = true; break; }
    } catch (e) {}
    await sleep(800);
  }
  if (!warmed) { out.error = '未登录'; return out; }

  let uuid = null;
  for (let i = 0; i < 20 && !uuid; i++) {
    try { uuid = await eda.dmt_Project.createProject('wishcast_tree_probe', undefined, undefined, undefined, 'T-tree probe'); }
    catch (e) { out.createErr = errStr(e); await sleep(1000); }
  }
  if (!uuid) { out.error = '建工程失败'; return out; }
  out.projectUuid = String(uuid);
  out.opened = await eda.dmt_Project.openProject(out.projectUuid);
  await eda.dmt_Project.waitForReady();
  let si = [];
  for (let i = 0; i < 18 && !si.length; i++) {
    try { si = peelVal(await eda.dmt_Schematic.getAllSchematicsInfo()) || []; } catch (e) {}
    if (!si.length) await sleep(700);
  }
  if (!si.length) { out.error = '无原理图'; return out; }
  const sch = si[0];
  const pg = sch.page[0];
  const base = { projectId: out.projectUuid, schematicName: sch.name, pageName: pg.name };
  const tree = await eda.dmt_EditorControl.getSplitScreenTree();
  await eda.dmt_EditorControl.openDocument(pg.uuid, (tree && tree.id) || null);
  out.docReady = await eda.dmt_EditorControl.waitForDocumentReady(pg.uuid, 25000);
  out.page = { schName: sch.name, pageName: pg.name };

  const libUuid = await eda.lib_LibrariesList.getSystemLibraryUuid();
  // 取一颗 0402 电阻
  const r = peelVal(await eda.lib_Device.getByLcscIds(['C25741'], libUuid, true));
  const arr = Array.isArray(r) ? r : (r && (r.list || r.devices)) || [];
  if (!arr.length) { out.error = '库中取不到 C25741'; return out; }
  const dev = arr[0];
  const op = dev.otherProperty || {};
  out.device = { name: dev.name, lcsc: dev.supplierId, symbol: op['Symbol'] || dev.symbolUuid || null };
  const symUuid = op['Symbol'] || dev.symbolUuid || null;
  const libOfDev = dev.libraryUuid || libUuid;

  // 放 3 颗电阻：x=300/500/700, y=400（网格 5 的倍数）
  const comps = [];
  for (const [i, ref] of ['R1', 'R2', 'R3'].entries()) {
    const x = 300 + i * 200;
    const rr = await eda.sch_SourcePrimitiveComponent.add(Object.assign({}, base, {
      libraryUuid: libOfDev, name: dev.name, x, y: 400, designator: ref,
    }));
    const pid = (rr && rr.value && rr.value.primitiveId) || null;
    comps.push({ ref, x, y: 400, pid });
  }
  try { await eda.sch_Document.save(); } catch (e) {}
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}

  // 读回引脚绝对坐标 + 出脚几何
  for (const c of comps) {
    const det = peelVal(await eda.sch_SourcePrimitiveComponent.get(Object.assign({}, base, { primitiveId: c.pid })));
    c.pins = (det && det.pins) || [];
    let pg2 = null;
    try { pg2 = peelVal(await eda.sch_SourcePin.getGeometry(Object.assign({}, base, { primitiveId: c.pid }))); } catch (e) {}
    const items = Array.isArray(pg2) ? pg2 : ((pg2 && (pg2.items || pg2.list)) || []);
    const byNum = {};
    for (const it of items) byNum[String(it.pinNumber)] = it;
    for (const p of c.pins) { const it = byNum[String(p.pinNumber)]; if (it && it.side) p.side = it.side; }
  }
  out.comps0 = comps.map(c => ({ ref: c.ref, designator: c.designator, x: c.x, y: c.y,
    pins: c.pins.map(p => ({ n: String(p.pinNumber), name: p.pinName, x: p.x, y: p.y, side: p.side })) }));

  // 每个电阻取 2 脚（若只有 1/2 两脚，取 pinNumber==='2'；否则取最后一个）
  const targets = comps.map(c => {
    let p = c.pins.find(q => String(q.pinNumber) === '2') || c.pins[c.pins.length - 1];
    return { ref: c.ref, x: p.x, y: p.y, side: String(p.side || '').toLowerCase() };
  });
  out.targets = targets;

  // 构造 T 树：每个目标脚向右逃逸 20 -> 竖直到 trunkY（最高引脚上方 60，取整到 5）
  const GRID = 5;
  const snap = (v) => Math.round(v / GRID) * GRID;
  const pinTop = Math.min.apply(null, targets.map(t => t.y));
  let trunkY = snap(pinTop - 60);
  // 若某脚朝上（side=top），直接向上；否则先向右逃逸 20 再向上
  const drops = targets.map(t => {
    const dir = t.side === 'left' ? -1 : 1;
    const escX = snap(t.x + dir * 20);
    return { ref: t.ref, pin: [t.x, t.y], esc: [escX, t.y], top: [escX, trunkY] };
  });
  const xs = Array.from(new Set(drops.map(d => d.esc[0]))).sort((a, b) => a - b);
  const segs = [];
  for (const d of drops) {
    segs.push([d.pin[0], d.pin[1], d.esc[0], d.esc[1]]);
    segs.push([d.esc[0], d.esc[1], d.top[0], d.top[1]]);
  }
  for (let i = 0; i + 1 < xs.length; i++) segs.push([xs[i], trunkY, xs[i + 1], trunkY]);

  const createSeg = async (seg) => {
    const w = await eda.sch_PrimitiveWire.create(seg, '');
    return w && typeof w.getState_PrimitiveId === 'function' ? w.getState_PrimitiveId() : null;
  };
  out.wireIds = [];
  for (const s of segs) {
    try { const id = await createSeg(s); out.wireIds.push({ seg: s, id }); }
    catch (e) { out.wireIds.push({ seg: s, err: errStr(e) }); }
  }
  out.trunkY = trunkY;
  out.segs = segs;
  try { await eda.sch_Document.save(); } catch (e) {}
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}

  // 在干线中点挂 1 个标签 KEYBUS
  const midX = snap((xs[0] + xs[xs.length - 1]) / 2);
  const lb = peelVal(await eda.sch_SourcePrimitiveAttribute.addNetLabel(Object.assign({}, base, {
    net: 'KEYBUS', x: midX, y: trunkY })));
  out.label = { at: [midX, trunkY], res: lb };
  await sleep(300);
  try { await eda.sch_Document.save(); } catch (e) {}
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
  await sleep(1200);

  const readNets = async () => {
    const nlRaw = peelVal(await eda.sch_Netlist.getNetlist('JLCEDA'));
    const nl = typeof nlRaw === 'string' ? JSON.parse(nlRaw) : nlRaw;
    const res = {};
    const cs = (nl && nl.components) || {};
    for (const k in cs) {
      const c = cs[k] || {};
      const dg = (c.props && c.props.Designator) || '?';
      const m = {};
      const pm = c.pinInfoMap || {};
      for (const pn in pm) m[String(pn)] = String((pm[pn] || {}).net || '');
      res[dg] = m;
    }
    return res;
  };
  out.netsAfterLabel = await readNets();

  // 读回导线对象：看是否并成一个 WIRE 组
  const wl = await eda.sch_PrimitiveWire.getAll();
  const warr = Array.isArray(wl) ? wl : ((wl && (wl.value || wl.list)) || []);
  out.wireCountObjs = warr.length;
  out.wireObjs = warr.slice(0, 20).map(w => ({
    net: w.getState_Net ? w.getState_Net() : null,
    line: w.getState_Line ? w.getState_Line() : null,
    id: w.getState_PrimitiveId ? w.getState_PrimitiveId() : null,
  }));

  // DRC
  try {
    const dr = peelVal(await eda.sch_Drc.check(true, false, true));
    const list = Array.isArray(dr) ? dr : ((dr && dr.errors) || []);
    const rules = {};
    for (const e of list) { const k = (e && (e.rule || e.code)) || 'unknown'; rules[k] = (rules[k] || 0) + 1; }
    out.drc = { total: list.length, rules: rules, items: list.slice(0, 8) };
  } catch (e) { out.drcErr = errStr(e); }

  // 第二段：换一种命名（Power 符号 VIN 挂干线端）——先删标签再挂符号
  try {
    const all = await eda.sch_PrimitiveAttribute.getAll();
    const arr2 = Array.isArray(all) ? all : ((all && (all.value || all.list)) || []);
    out.attrsAll = arr2.length;
  } catch (e) {}
  const fl = await eda.sch_PrimitiveComponent.createNetFlag('Power', 'VIN', xs[0], trunkY, 180, false);
  out.flag = { at: [xs[0], trunkY], id: fl && fl.getState_PrimitiveId ? fl.getState_PrimitiveId() : null };
  try { await eda.sch_Document.save(); } catch (e) {}
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
  await sleep(1500);
  out.netsAfterFlag = await readNets();

  // 导出 PNG 目检
  try {
    const blob = await eda.sch_ManufactureData.getExportDocumentFile('tree_probe', 'PNG', { theme: 0, lineWidth: 1 }, 'Current Schematic Page');
    if (blob && blob.arrayBuffer) {
      const buf = new Uint8Array(await blob.arrayBuffer());
      let bin = ''; const CH = 0x8000;
      for (let i = 0; i < buf.length; i += CH) bin += String.fromCharCode.apply(null, buf.subarray(i, i + CH));
      out.pngB64 = btoa(bin);
      out.pngBytes = buf.length;
    }
  } catch (e) { out.pngErr = errStr(e); }

  out.steps.push('done');
} catch (e) {
  out.error = String(e && e.stack || e).slice(0, 500);
}
return out;
"""


def main() -> int:
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=240)
    finally:
        b.close_session(sid)
    png_b64 = res.pop("pngB64", None)
    (OUT_DIR / "result.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    if png_b64:
        import base64
        (OUT_DIR / "tree_probe.png").write_bytes(base64.b64decode(png_b64))
    print(json.dumps({k: v for k, v in res.items() if k not in ("wireIds",)}, ensure_ascii=False, indent=1)[:6000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

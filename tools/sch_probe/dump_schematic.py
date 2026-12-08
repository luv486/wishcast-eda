# -*- coding: utf-8 -*-
"""回读指定工程原理图的全部图元，落成 JSON（给 render_schematic.py 画图用）。

只读，不改工程。输出内容：
  page      图页尺寸与名称
  comps     每个元件：位号 / 原点 / 引脚绝对坐标 / 本体框（拿不到就 null）
  wires     每条导线：网络名 + 折线点
  flags     网络符号（电源/地）：网络名 + 锚点 + 旋转
  labels    网络标签：网络名 + 锚点
  raw       getElementsInRegion 返回的原始字段（第一次跑用来摸清字段名）

用法:
    python tools/sch_probe/dump_schematic.py <project_uuid> [out.json]
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = sys.argv[1] if len(sys.argv) > 1 else ""
OUT_JSON = sys.argv[2] if len(sys.argv) > 2 else "D:/ai_work/tmp/sch_dump/dump.json"

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 300);
const PW = 1169, PH = 826;

try {
  // ---- 1) 开工程 ----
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

  // ---- 2) 找原理图与图页，打开图页（放置/区域查询都要求图页已激活）----
  let schList = [];
  for (let i = 0; i < 18 && !schList.length; i++) {
    try {
      const si = await eda.dmt_Schematic.getAllSchematicsInfo();
      if (si && si.length) { schList = si; break; }
    } catch (e) {}
    await sleep(700);
  }
  if (!schList.length) { out.error = '工程内没有原理图'; return out; }
  const sch0 = schList[0];
  const page0 = (sch0.page && sch0.page[0]) || null;
  const base = { projectId: %PROJECT%, schematicName: sch0.name, pageName: page0 ? page0.name : null };
  out.page = {
    schematicUuid: sch0.uuid, schematicName: sch0.name,
    pageUuid: page0 ? page0.uuid : null, pageName: page0 ? page0.name : null,
    w: PW, h: PH,
  };
  try {
    const tree = await eda.dmt_EditorControl.getSplitScreenTree();
    const splitId = (tree && tree.id) || null;
    if (out.page.pageUuid && splitId) {
      await eda.dmt_EditorControl.openDocument(out.page.pageUuid, splitId);
      await eda.dmt_EditorControl.waitForDocumentReady(out.page.pageUuid, 25000);
      out.page.opened = true;
    }
  } catch (e) { out.page.openErr = errStr(e); }

  // ---- 3) 区域内的全部图元（原始字段先原样带出来）----
  let els = [];
  try {
    const raw = peelVal(await eda.sch_Document.getElementsInRegion(Object.assign({}, base, {
      region: { minX: -200, minY: -200, maxX: PW + 200, maxY: PH + 200 } })));
    els = Array.isArray(raw) ? raw : ((raw && (raw.elements || raw.items)) || []);
  } catch (e) { out.elementsErr = errStr(e); }
  out.elementCount = els.length;
  const typeTally = {};
  out.raw = [];
  for (const e of els) {
    const t = String(e.type || e.kind || e.primitiveType || '?');
    typeTally[t] = (typeTally[t] || 0) + 1;
    const o = {};
    for (const k of Object.keys(e || {})) {
      const v = e[k];
      if (v === null || v === undefined) continue;
      if (typeof v === 'number' || typeof v === 'string' || typeof v === 'boolean') o[k] = v;
      else if (Array.isArray(v)) o[k] = v.length > 12 ? '[' + v.length + ']' : v;
      else o[k] = '{' + Object.keys(v).slice(0, 12).join(',') + '}';
    }
    out.raw.push(o);
  }
  out.typeTally = typeTally;

  // ---- 4) 元件：位号 + 引脚绝对坐标 + 本体框 ----
  out.comps = [];
  for (const e of els) {
    const t = String(e.type || e.kind || e.primitiveType || '');
    if (!/Component/i.test(t) || /NetFlag/i.test(t)) continue;
    const id = e.primitiveId || e.id;
    if (!id) continue;
    try {
      const det = peelVal(await eda.sch_SourcePrimitiveComponent.get(
        Object.assign({}, base, { primitiveId: id })));
      if (!det) continue;
      const c = {
        primitiveId: id,
        designator: det.designator || e.designator || null,
        name: det.name || e.name || null,
        x: det.x, y: det.y, rotation: det.rotation === undefined ? null : det.rotation,
        mirror: det.mirror === undefined ? null : det.mirror,
        pins: (det.pins || []).map(p => ({
          pinNumber: String(p.pinNumber), pinName: String(p.pinName || ''),
          x: p.x, y: p.y,
        })),
      };
      // 本体框：不同版本字段名不一，挨个试
      const bb = det.bodyBBox || det.bbox || det.fullBBox || (det.boundingBox) || null;
      if (bb && isFinite(bb.minX !== undefined ? bb.minX : bb.x1)) {
        c.body = bb.minX !== undefined
          ? { x1: bb.minX, y1: bb.minY, x2: bb.maxX, y2: bb.maxY }
          : { x1: bb.x1, y1: bb.y1, x2: bb.x2, y2: bb.y2 };
      } else { c.body = null; }
      // 真实出脚边 + 本体框（含旋转/镜像）：sch_SourcePin.getGeometry
      // 官方说明：side 是引脚从本体哪一侧引出，bodyBBox 已含旋转与镜像
      try {
        const pg = peelVal(await eda.sch_SourcePin.getGeometry(
          Object.assign({}, base, { primitiveId: id })));
        const items = Array.isArray(pg) ? pg : ((pg && (pg.items || pg.list)) || []);
        if (items.length) {
          const byNum = {};
          for (const it of items) byNum[String(it.pinNumber)] = it;
          for (const p of c.pins) {
            const it = byNum[p.pinNumber];
            if (!it) continue;
            p.side = it.side || null;
            p.length = (it.length === undefined) ? null : it.length;
            const b2 = it.bodyBBox;
            if (b2 && isFinite(b2.minX !== undefined ? b2.minX : b2.x1)) {
              c.body = b2.minX !== undefined
                ? { x1: b2.minX, y1: b2.minY, x2: b2.maxX, y2: b2.maxY }
                : { x1: b2.x1, y1: b2.y1, x2: b2.x2, y2: b2.y2 };
            }
          }
          c.pinGeo = true;
        }
      } catch (e2) { c.pinGeoErr = errStr(e2); }
      // 顺便把 det 的键名记下来，便于判断还有哪些可用字段
      c._keys = Object.keys(det).slice(0, 40);
      out.comps.push(c);
    } catch (err) {
      out.comps.push({ primitiveId: id, err: errStr(err) });
    }
  }

  // ---- 5) 导线 ----
  out.wires = [];
  try {
    const wl = await eda.sch_PrimitiveWire.getAll();
    const arr = Array.isArray(wl) ? wl : ((wl && Array.isArray(wl.value)) ? wl.value : []);
    for (const w of arr) {
      try {
        const line = (typeof w.getState_Line === 'function') ? w.getState_Line() : (w.line || []);
        const flat = Array.isArray(line) ? line : [];
        const pts = [];
        if (flat.length && Array.isArray(flat[0])) { for (const p of flat) pts.push([p[0], p[1]]); }
        else { for (let i = 0; i + 1 < flat.length; i += 2) pts.push([flat[i], flat[i + 1]]); }
        out.wires.push({
          id: (typeof w.getState_PrimitiveId === 'function') ? w.getState_PrimitiveId() : null,
          net: (typeof w.getState_Net === 'function') ? w.getState_Net() : (w.net || null),
          pts,
        });
      } catch (e) {}
    }
  } catch (e) { out.wiresErr = errStr(e); }

  // ---- 6) 网络符号 / 网络标签（从区域图元里按类型挑）----
  out.flags = [];
  out.labels = [];
  for (const e of els) {
    const t = String(e.type || e.kind || e.primitiveType || '');
    const rec = { id: e.primitiveId || e.id || null, net: e.net || e.netName || null,
                  x: e.x, y: e.y, rotation: e.rotation === undefined ? null : e.rotation,
                  type: t };
    if (/NetFlag/i.test(t)) out.flags.push(rec);
    else if (/NetLabel/i.test(t)) out.labels.push(rec);
  }

  // ---- 7) 网表：每个引脚实际落在哪个网络（画图标注用）----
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
} catch (e) { out.error = errStr(e); }
return out;
""".replace("%PROJECT%", json.dumps(PROJECT_UUID))


def main() -> int:
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=300)
    finally:
        b.close_session(sid)
    out = Path(OUT_JSON)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    brief = {k: (len(v) if isinstance(v, list) else v) for k, v in res.items() if k != "raw"}
    print(json.dumps(brief, ensure_ascii=False, indent=1)[:3000])
    print("->", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

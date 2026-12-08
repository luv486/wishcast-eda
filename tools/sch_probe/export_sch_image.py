# -*- coding: utf-8 -*-
"""导出指定工程原理图为 PNG（官方导出接口，所见即所得）。

API：sch_ManufactureData.getExportDocumentFile(fileName, 'PNG', {theme, lineWidth},
     'Current Schematic Page')
     返回 File（Blob），base64 回传后由 Python 落盘。

用法:
    python tools/sch_probe/export_sch_image.py <project_uuid> <out.png>
"""
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = sys.argv[1] if len(sys.argv) > 1 else ""
OUT_PNG = sys.argv[2] if len(sys.argv) > 2 else "D:/ai_work/tmp/sch_dump/sch.png"

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 300);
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
    try {
      const si = await eda.dmt_Schematic.getAllSchematicsInfo();
      if (si && si.length) { schList = si; break; }
    } catch (e) {}
    await sleep(700);
  }
  if (!schList.length) { out.error = '工程内没有原理图'; return out; }
  const sch0 = schList[0];
  const page0 = (sch0.page && sch0.page[0]) || null;
  out.page = { schematicName: sch0.name, pageName: page0 ? page0.name : null,
               pageUuid: page0 ? page0.uuid : null };
  try {
    const tree = await eda.dmt_EditorControl.getSplitScreenTree();
    const splitId = (tree && tree.id) || null;
    if (page0 && splitId) {
      await eda.dmt_EditorControl.openDocument(page0.uuid, splitId);
      await eda.dmt_EditorControl.waitForDocumentReady(page0.uuid, 25000);
      out.page.opened = true;
    }
  } catch (e) { out.page.openErr = errStr(e); }

  let file = null;
  for (let k = 0; k < 3 && !file; k++) {
    try {
      file = peelVal(await eda.sch_ManufactureData.getExportDocumentFile(
        'wishcast_sch', 'PNG', { theme: 'Black on White', lineWidth: 'Always 1px' },
        'Current Schematic Page'));
    } catch (e) { out.exportErr = errStr(e); }
    if (!file) await sleep(1200);
  }
  if (!file) { out.error = '导出返回空：' + (out.exportErr || '未知'); return out; }
  const blob = file;
  const buf = new Uint8Array(await blob.arrayBuffer());
  let bin = '';
  const CH = 0x8000;
  for (let i = 0; i < buf.length; i += CH) {
    bin += String.fromCharCode.apply(null, buf.subarray(i, i + CH));
  }
  out.image = { size: blob.size, type: blob.type, name: blob.name || null, b64: btoa(bin) };
} catch (e) { out.error = errStr(e); }
return out;
""".replace("%PROJECT%", json.dumps(PROJECT_UUID))


def main() -> int:
    if not PROJECT_UUID:
        print("用法: export_sch_image.py <project_uuid> <out.png>")
        return 2
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=300)
    finally:
        b.close_session(sid)

    img = res.pop("image", None)
    if img and img.get("b64"):
        p = Path(OUT_PNG)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(base64.b64decode(img["b64"]))
        res["image_saved"] = {"path": str(p), "bytes": p.stat().st_size}
    print(json.dumps(res, ensure_ascii=False, indent=1)[:1200])
    return 0 if res.get("image_saved") else 1


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""按工程 UUID 导出板子 3D 光追渲染图 + 各网络真实线宽（改前/改后对比用）。

API 链：dmt_Project.openProject → dmt_EditorControl.openDocument(pcbUuid)
        → pcb_RayTracerEngine.init() → exportImage()（Blob，base64 回传后由 Python 落盘）
        → pcb_PrimitiveLine.getAll() 读回每段走线的 net / layer / lineWidth

用法：
    python tools/pcb_probe/export_board_image.py <project_uuid> <pcb_uuid> <out.png> [out_widths.json]

注意：光追需要已渲染出首帧，无帧时 exportImage() 返回 null（脚本会重试 10 次）。
"""
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = sys.argv[1] if len(sys.argv) > 1 else ""
PCB_UUID = sys.argv[2] if len(sys.argv) > 2 else ""
OUT_PNG = sys.argv[3] if len(sys.argv) > 3 else "D:/ai_work/tmp/board.png"
OUT_JSON = sys.argv[4] if len(sys.argv) > 4 else ""
NO_IMAGE = "--no-image" in sys.argv  # 光追在无界面会话可能拿不到帧（实测超时），只读线宽时跳过

CODE = r"""
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 300);
try {
  // ---- 1) 打开工程（重试抗瞬态）----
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

  // ---- 2) 打开 PCB 文档并校验类型（操作前必须确认 documentType === 'PCB'）----
  const tabId = await eda.dmt_EditorControl.openDocument(%PCB%);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId);
  const info = peelVal(await eda.dmt_SelectControl.getCurrentDocumentInfo()) || {};
  out.documentType = info.documentType;
  if (info.documentType !== 3) { out.error = '当前文档不是 PCB（documentType 1=原理图 3=PCB）：' + info.documentType; return out; }

  // ---- 3) 读回真实线宽（按网络聚合，mil）----
  try {
    const lines = peelVal(await eda.pcb_PrimitiveLine.getAll()) || [];
    const byNet = {};
    for (const l of lines) {
      let net = null, w = null, layer = null;
      try { net = l.getState_Net(); } catch (e) {}
      try { w = l.getState_LineWidth(); } catch (e) {}
      try { layer = l.getState_Layer(); } catch (e) {}
      if (net == null || w == null) continue;
      if (!byNet[net]) byNet[net] = { widths: {}, segs: 0, layers: {} };
      byNet[net].widths[w] = (byNet[net].widths[w] || 0) + 1;
      byNet[net].segs++;
      if (layer != null) byNet[net].layers[layer] = (byNet[net].layers[layer] || 0) + 1;
    }
    out.widths = Object.keys(byNet).sort().map(n => ({
      net: n,
      widths: Object.keys(byNet[n].widths).map(Number).sort((a, b) => a - b),
      segs: byNet[n].segs,
      layers: byNet[n].layers }));
    out.lineCount = lines.length;
  } catch (e) { out.widthsErr = errStr(e); }

  // ---- 4) 光追渲染图 ----
  if (%NOIMAGE%) { out.imageSkipped = true; return out; }
  try {
    await eda.pcb_RayTracerEngine.init();
    let blob = null;
    for (let k = 0; k < 10 && !blob; k++) {
      await sleep(1500);
      blob = await eda.pcb_RayTracerEngine.exportImage();
    }
    if (!blob) { out.imageErr = '无可导出光追帧'; }
    else {
      const buf = new Uint8Array(await blob.arrayBuffer());
      let bin = '';
      const CH = 0x8000;
      for (let i = 0; i < buf.length; i += CH) {
        bin += String.fromCharCode.apply(null, buf.subarray(i, i + CH));
      }
      out.image = { size: blob.size, type: blob.type, b64: btoa(bin) };
    }
  } catch (e) { out.imageErr = errStr(e); }
} catch (e) { out.error = errStr(e); }
return out;
""".replace("%PROJECT%", json.dumps(PROJECT_UUID)).replace("%PCB%", json.dumps(PCB_UUID)).replace(
    "%NOIMAGE%", "true" if NO_IMAGE else "false")


def main() -> int:
    if not PROJECT_UUID or not PCB_UUID:
        print("用法: export_board_image.py <project_uuid> <pcb_uuid> <out.png> [out_widths.json]")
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
    res.pop("image", None)

    if OUT_JSON:
        Path(OUT_JSON).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=1)[:1500])
    return 0 if (res.get("image_saved") or NO_IMAGE) else 1


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""探针 B：在 1/2/5/6 四层各落一个方块，导出 Gerber，看 zip 里是否出现 GBL/GBS。

A 探针已确认层表：1=Top Layer、2=Bottom Layer、5=Top Solder Mask、6=Bottom Solder Mask。
本探针要回答的是更关键的一步——**板厂那侧认不认**：
只有 gerber.zip 里真的多出 Gerber_BottomLayer.GBL 和 Gerber_BottomSolderMaskLayer.GBS，
双面图案才算成立；否则在 layer 2/6 落图只是画布里好看，导出时会被丢掉。

用法:
    python tools/pcb_probe/2026-12-07_背面Gerber探针B.py
"""
import json
import sys
import time

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")

from wishcast.backends import LcedaBackend  # noqa: E402

OUT_DIR = "D:/ai_work/tmp/2026-12-07_层定义探针"

CODE = r"""
const out = {ok:false, fills:{}, err:null};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peel = (r) => (r && typeof r === 'object' && 'value' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);
try {
  for (let i=0;i<15;i++){
    try { await eda.dmt_Project.getAllProjectsUuid(); break; } catch(e){ await sleep(800); }
  }
  let uuid=null;
  for (let i=0;i<8;i++){
    await sleep(800);
    try { uuid = await eda.dmt_Project.createProject(%NAME%); if (uuid) break; } catch(e){}
  }
  if (!uuid) { out.err='createProject failed'; return out; }
  await eda.dmt_Project.openProject(uuid);
  await sleep(1200);

  let boards=[];
  for (let i=0;i<8;i++){
    try { boards = peel(await eda.dmt_Board.getAllBoardsInfo()) || []; if (boards.length) break; } catch(e){}
    await sleep(500);
  }
  const pcbUuid = boards[0] && boards[0].pcb && boards[0].pcb.uuid;
  if (!pcbUuid) { out.err='no pcb'; return out; }
  const tab = await eda.dmt_EditorControl.openDocument(pcbUuid);
  if (tab) await eda.dmt_EditorControl.waitForDocumentReady(tab);
  await sleep(1000);

  // 四个方块位置错开，便于在 Gerber 里按坐标辨认哪层真落了图
  const SQ = 200;
  const spots = { "1":[1000,3000], "2":[1400,3000], "5":[1000,3400], "6":[1400,3400] };
  for (const k of Object.keys(spots)) {
    const layer = Number(k);
    const x0 = spots[k][0], y0 = spots[k][1], x1 = x0+SQ, y1 = y0+SQ;
    try {
      const poly = eda.pcb_MathPolygon.createPolygon([x0,y0,'L', x1,y0, x1,y1, x0,y1, x0,y0]);
      const f = await eda.pcb_PrimitiveFill.create(layer, poly, '', 0, 0, false);
      out.fills[k] = f ? 'ok' : 'null';
    } catch(e) { out.fills[k] = 'ERR:' + errStr(e); }
  }

  await eda.pcb_Document.save();
  await sleep(1200);
  const g = peel(await eda.pcb_ManufactureData.getGerberFile('gerber', false));
  out.gerberType = typeof g;
  if (g) {
    const saved = peel(await eda.sys_FileSystem.saveFileToFileSystem(%OUT% + '/gerber_b.zip', g));
    out.gerberSaved = !!saved;
  }
  out.ok = true;
} catch(e) { out.err = String(e && e.stack || e); }
return out;
"""


def main() -> int:
    name = "probe_gb_" + time.strftime("%m%d-%H%M%S")
    code = (CODE.replace("%NAME%", json.dumps(name))
                .replace("%OUT%", json.dumps(OUT_DIR)))
    b = LcedaBackend()
    ok, msg = b.available()
    print(f"backend available={ok} {msg}")
    if not ok:
        return 2
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, code, timeout=520)
    finally:
        b.close_session(sid)

    print("ok =", res.get("ok"), "| err =", res.get("err"))
    print("fills =", json.dumps(res.get("fills") or {}, ensure_ascii=False))

    import zipfile
    from pathlib import Path
    z = Path(OUT_DIR) / "gerber_b.zip"
    if not z.is_file():
        print("没有 gerber_b.zip")
        return 1
    with zipfile.ZipFile(z) as zf:
        names = sorted(zf.namelist())
    print(f"\n=== gerber_b.zip 内 {len(names)} 个文件 ===")
    for n in names:
        print("  " + n)
    has_b_cu = any(n.endswith(".GBL") for n in names)
    has_b_sm = any(n.endswith(".GBS") for n in names)
    print(f"\n底层铜 GBL = {has_b_cu} ; 底层阻焊 GBS = {has_b_sm}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

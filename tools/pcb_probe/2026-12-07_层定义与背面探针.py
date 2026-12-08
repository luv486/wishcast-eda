# -*- coding: utf-8 -*-
"""探明层 ID 语义 + 背面（Bottom）铜/阻焊是否可用 —— 为"双面图案"落地拿真凭据。

待回答的三个问题：
  1. pcb_Layer.getAllLayers() 里每层的 id / type / name 到底是什么？
     （目前只实测过 1=Top 铜、5=Top 阻焊、11=板框、12=Multi，2/6 是猜的，不能直接用）
  2. 在 2 和 6 上各放一个 Fill，能不能成功返回对象？
  3. 导出的 gerber.zip 里会不会真的多出 GBL / GBS 两个文件？
     这是唯一硬判据——文件出现才说明板厂会把它当底层铜/底层阻焊生产。

做法：新建临时工程 -> 开 PCB -> dump 全层 -> 在 1/2/5/6 四个层各放一个位置不同的
小方块（便于在 Gerber 里按坐标区分）-> 存盘 -> 导 Gerber -> 只打印 zip 文件名清单。
只读性质：除了这个临时工程，不碰任何既有工程。

用法:
    python tools/pcb_probe/2026-12-07_层定义与背面探针.py
"""
import json
import sys
import time

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")

from wishcast.backends import LcedaBackend  # noqa: E402

OUT_DIR = "D:/ai_work/tmp/2026-12-07_层定义探针"

CODE = r"""
const out = {ok:false, layers:[], layerRaw:[], fills:{}, err:null};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peel = (r) => (r && typeof r === 'object' && 'value' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 260);
try {
  // 预热
  for (let i=0;i<30;i++){
    try { await eda.dmt_Project.getAllProjectsUuid(); break; } catch(e){ await sleep(1000); }
  }
  let uuid=null;
  for (let i=0;i<20;i++){
    await sleep(1000);
    try { uuid = await eda.dmt_Project.createProject(%NAME%); if (uuid) break; } catch(e){}
  }
  if (!uuid) { out.err='createProject failed'; return out; }
  out.projectUuid = String(uuid);
  await eda.dmt_Project.openProject(uuid);
  await sleep(1500);

  let boards=[];
  for (let i=0;i<10;i++){
    try { boards = peel(await eda.dmt_Board.getAllBoardsInfo()) || []; if (boards.length) break; } catch(e){}
    await sleep(500);
  }
  const pcbUuid = boards[0] && boards[0].pcb && boards[0].pcb.uuid;
  if (!pcbUuid) { out.err='no pcb'; return out; }
  const tab = await eda.dmt_EditorControl.openDocument(pcbUuid);
  if (tab) await eda.dmt_EditorControl.waitForDocumentReady(tab);
  await sleep(1200);

  // ---- 1. 全层 dump ----
  try {
    const all = peel(await eda.pcb_Layer.getAllLayers()) || [];
    out.layerRaw = all;
    out.layers = all.map(l => ({ id: l.id, type: l.type, name: l.name,
      status: l.layerStatus, alias: l.alias, title: l.title }));
  } catch(e) { out.layersErr = errStr(e); }

  // ---- 2. 在 1/2/5/6 各放一个方块（位置错开，便于在 Gerber 里按坐标认）----
  const SQ = 200;   // 200 mil 方块
  const spots = { 1:[1000,3000], 2:[1400,3000], 5:[1000,3400], 6:[1400,3400] };
  for (const k of Object.keys(spots)) {
    const layer = Number(k);
    const [x0,y0] = spots[k];
    const x1 = x0 + SQ, y1 = y0 + SQ;
    try {
      const poly = eda.pcb_MathPolygon.createPolygon([x0,y0,'L', x1,y0, x1,y1, x0,y1, x0,y0]);
      const f = await eda.pcb_PrimitiveFill.create(layer, poly, '', 0, 0, false);
      out.fills[k] = f ? ('ok:' + (typeof f)) : 'null';
    } catch(e) { out.fills[k] = 'ERR:' + errStr(e); }
  }

  // ---- 3. 存盘 + 导 Gerber，检查 zip 里的文件名 ----
  try {
    await eda.pcb_Document.save();
    await sleep(1500);
    const g = peel(await eda.pcb_ManufactureData.getGerberFile('gerber', false));
    out.gerberType = typeof g;
    if (g) {
      const saved = peel(await eda.sys_FileSystem.saveFileToFileSystem(%OUT% + '/gerber.zip', g));
      out.gerberSaved = !!saved;
    }
  } catch(e) { out.gerberErr = errStr(e); }

  out.ok = true;
} catch(e) { out.err = String(e && e.stack || e); }
return out;
"""


def main() -> int:
    name = "probe_layer_" + time.strftime("%m%d-%H%M%S")
    code = (CODE.replace("%NAME%", json.dumps(name))
                .replace("%OUT%", json.dumps(OUT_DIR)))
    b = LcedaBackend()
    ok, msg = b.available()
    print(f"backend available={ok} {msg}")
    if not ok:
        return 2
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, code, timeout=420)
    finally:
        b.close_session(sid)

    print(json.dumps({k: v for k, v in res.items() if k != "layerRaw"},
                     ensure_ascii=False, indent=1))
    raw = res.get("layerRaw") or []
    if raw:
        print("\n=== 层原始字段（第一条） ===")
        print(json.dumps(raw[0], ensure_ascii=False, indent=1))
        print("\n=== 层清单 id/type/name ===")
        for l in raw:
            print(f"  id={l.get('id')!s:>4}  type={l.get('type'):<12} "
                  f"name={l.get('name')}  alias={l.get('alias')}")

    import zipfile
    from pathlib import Path
    z = Path(OUT_DIR) / "gerber.zip"
    if z.is_file():
        with zipfile.ZipFile(z) as zf:
            names = sorted(zf.namelist())
        print(f"\n=== gerber.zip 内 {len(names)} 个文件 ===")
        for n in names:
            print("  " + n)
    else:
        print("\n没有 gerber.zip，导出失败")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

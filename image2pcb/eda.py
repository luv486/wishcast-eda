"""EDA 落图层：把 preprocess 产物变成沉金露铜 PCB 工程 + Gerber + .epro2。

复用 wish2hw.backends.LcedaBackend 的会话桥（只读复用，不改原项目）。

关键实测结论（2026-12-07 多次真机探针）：
  - headless 会话没有 document，convertImageToComplexPolygon（依赖 DOM 画布）不可用。
  - 沉金露铜 = 同一多边形同时放 Top 铜层(1) + Top 阻焊层(5)。
  - 多个 keyhole 子路径可以合并进一个 complexPolygon，孔洞仍然保留（4 甜甜圈对照实验）。
    因此按批落图：N 个形状只要 2 次 Fill 调用，而不是 2N 次。
  - 工程自带 Board1/PCB1；createProject 首次常失败（username 未就绪），要预热+重试+唯一名。
  - 板框用 PrimitivePolyline(11)；挂孔用 PrimitivePad(12, metallization=false) 得 NPTH。
  - Gerber/工程文件都是 File 对象，用 sys_FileSystem.saveFileToFileSystem 落盘。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wish2hw.backends import LcedaBackend, BackendError  # noqa: E402

_DEPS = os.environ.get("IMAGE2PCB_DEPS", "D:/ai_work/deps/image2pcb")
if os.path.isdir(_DEPS) and _DEPS not in sys.path:
    sys.path.insert(0, _DEPS)

from .preprocess import PreprocessResult  # noqa: E402
from .verify import verify_gerber, verify_to_text, write_verify  # noqa: E402

MM_TO_MIL = 39.3700787
BOARD_ORIGIN_MIL = 1000.0   # 板子左下角放在画布 (1000,1000) mil，避开原点


_JS = r"""
const out={ok:false,steps:[],error:null};
const CFG=%CONFIG%;
function log(s,v){out.steps.push({step:s,value:v});}
function sleep(ms){return new Promise(r=>setTimeout(r,ms));}
function peel(v){return (v&&v.value!==undefined)?v.value:v;}
async function place(paths,layer,depth){
  // 一批 keyhole 合并成一个复杂多边形，一次 Fill 落图（孔洞仍保留，已真机对照验证）
  let poly=null;
  try{poly=eda.pcb_MathPolygon.createComplexPolygon(paths);}catch(e){
    if(paths.length<=1)return {ok:false,err:String(e&&e.message||e).slice(0,160)};
    const mid=Math.floor(paths.length/2);
    const a=await place(paths.slice(0,mid),layer,depth+1);
    const b=await place(paths.slice(mid),layer,depth+1);
    return {ok:a.ok&&b.ok,n:a.n+b.n,err:a.err||b.err};
  }
  if(!poly){
    if(paths.length<=1)return {ok:false,err:'poly null'};
    const mid=Math.floor(paths.length/2);
    const a=await place(paths.slice(0,mid),layer,depth+1);
    const b=await place(paths.slice(mid),layer,depth+1);
    return {ok:a.ok&&b.ok,n:a.n+b.n,err:a.err||b.err};
  }
  try{
    const f=await eda.pcb_PrimitiveFill.create(layer,poly,'',0,0,false);
    if(f)return {ok:true,n:paths.length};
  }catch(e){
    if(paths.length<=1)return {ok:false,err:String(e&&e.message||e).slice(0,160)};
    const mid=Math.floor(paths.length/2);
    const a=await place(paths.slice(0,mid),layer,depth+1);
    const b=await place(paths.slice(mid),layer,depth+1);
    return {ok:a.ok&&b.ok,n:a.n+b.n,err:a.err||b.err};
  }
  if(paths.length<=1)return {ok:false,err:'fill null'};
  const mid=Math.floor(paths.length/2);
  const a=await place(paths.slice(0,mid),layer,depth+1);
  const b=await place(paths.slice(mid),layer,depth+1);
  return {ok:a.ok&&b.ok,n:a.n+b.n,err:a.err||b.err};
}
try {
  // 用户上下文预热
  for(let i=0;i<30;i++){
    try{await eda.dmt_Project.getAllProjectsUuid();await eda.dmt_Project.getCurrentProjectInfo().catch(()=>null);break;}catch(e){await sleep(1000);}
  }
  // 建工程（唯一名 + 重试）
  let uuid=null,cerr=null;
  for(let i=0;i<20;i++){
    await sleep(1200);
    try{uuid=await eda.dmt_Project.createProject(CFG.name,undefined,undefined,undefined,CFG.desc);if(uuid)break;}catch(e){cerr=String(e&&e.message||e).slice(0,200);}
  }
  if(!uuid){out.error='createProject failed: '+cerr;return out;}
  out.projectUuid=String(uuid);log('project',out.projectUuid);
  await eda.dmt_Project.openProject(uuid);await sleep(1500);

  // 复用工程自带 Board1/PCB1
  let boards=[];
  for(let i=0;i<10;i++){try{boards=peel(await eda.dmt_Board.getAllBoardsInfo())||[];if(boards.length)break;}catch(e){}await sleep(500);}
  let pcbUuid=boards[0]&&boards[0].pcb&&boards[0].pcb.uuid;
  if(!pcbUuid){out.error='no pcb uuid';return out;}
  out.pcbUuid=pcbUuid;
  const tab=await eda.dmt_EditorControl.openDocument(pcbUuid);
  if(tab)await eda.dmt_EditorControl.waitForDocumentReady(tab);
  log('tab',tab?true:false);

  // 批量落图：铜层 + 阻焊层各一批
  const t0=Date.now();
  let copper=0,mask=0,failed=0,lastErr=null;
  for(const batch of CFG.batches){
    const a=await place(batch,1,0);
    copper+=a.n; if(!a.ok){failed+=batch.length;lastErr=lastErr||a.err;}
    const b=await place(batch,5,0);
    mask+=b.n; if(!b.ok){failed+=batch.length;lastErr=lastErr||b.err;}
  }
  out.images={copper,mask,batches:CFG.batches.length,shapes:CFG.shapeCount,failed};
  if(lastErr)out.fill_err=lastErr;
  log('fills',out.images);
  log('ms_place',Date.now()-t0);
  if(!copper){out.error='no fill created';return out;}

  // 板框（Polyline on layer 11）
  try{
    let poly;
    if(CFG.outline==='contour' && CFG.outlinePoly && CFG.outlinePoly.length>=8){
      poly=eda.pcb_MathPolygon.createPolygon(CFG.outlinePoly.slice());
    }else{
      const X0=CFG.boardX,Y0=CFG.boardY,X1=CFG.boardX+CFG.boardW,Y1=CFG.boardY+CFG.boardH;
      poly=eda.pcb_MathPolygon.createPolygon([X0,Y0,'L',X1,Y0,X1,Y1,X0,Y1,X0,Y0]);
    }
    const d=peel(await eda.pcb_PrimitivePolyline.create('',11,poly,0.2,false));
    log('outline',d?typeof d:'null');
    out.outlineMode=CFG.outline;
  }catch(e){log('outline_err',String(e&&e.message||e).slice(0,200));}

  // 挂孔：非金属化（NPTH），layer 12 = Multi
  let holes=0;
  if(CFG.holes&&CFG.holes.length){
    for(const hx of CFG.holes){
      try{
        const v=await eda.pcb_PrimitivePad.create(12,'',hx.x,hx.y,0,
          ['ELLIPSE',hx.d,hx.d],'',['ROUND',hx.d],0,0,0,false,0);
        if(v)holes++;
      }catch(e){log('hole_err',String(e&&e.message||e).slice(0,200));}
    }
  }
  out.hanger={designed:(CFG.holes||[]).length,created:holes,positions:CFG.holes};
  log('hanger',out.hanger);

  // 制造文件
  try{
    await eda.pcb_Document.save();await sleep(1500);
    const g=peel(await eda.pcb_ManufactureData.getGerberFile('gerber',false));
    log('gerber_size',g&&g.size!==undefined?g.size:(typeof g==='string'?g.length:-1));
    if(g){
      const saved=peel(await eda.sys_FileSystem.saveFileToFileSystem(CFG.outDir+'/gerber.zip',g));
      log('gerber_saved',saved);
    }
  }catch(e){log('gerber_err',String(e&&e.message||e).slice(0,300));}

  // 工程文件 .epro2（按 UUID 取，无需打开；返回 File 落盘）
  try{
    const pf=peel(await eda.sys_FileManager.getProjectFileByProjectUuid(uuid,CFG.eproName,'','epro2'));
    if(pf){
      const dest=CFG.eproName+'.epro2';
      const saved=peel(await eda.sys_FileSystem.saveFileToFileSystem(CFG.outDir+'/'+dest,pf));
      log('epro2_saved',saved);
      out.epro2={name:dest,size:pf.size,saved:!!saved};
    }else{log('epro2_null','no File returned');}
  }catch(e){log('epro2_err',String(e&&e.message||e).slice(0,300));}
  out.ok=true;
}catch(e){out.error=String(e&&e.stack||e);}
return out;
"""


def _chunk(paths: list, max_shapes: int = 60, max_points: int = 90000):
    """按形状数与总点数分批：EDA 处理超大复杂多边形会慢/失败。"""
    batch: list = []
    pts = 0
    for p in paths:
        if batch and (len(batch) >= max_shapes or pts + len(p) > max_points):
            yield batch
            batch, pts = [], 0
        batch.append(p)
        pts += len(p)
    if batch:
        yield batch


def load_board(result: PreprocessResult) -> dict:
    data = json.loads(Path(result.files["board"]).read_text(encoding="utf-8"))
    return data


def _to_abs_mil(x_mm: float, y_mm: float, board_x: float, board_y: float) -> tuple[float, float]:
    return (round(board_x + x_mm * MM_TO_MIL, 3), round(board_y + y_mm * MM_TO_MIL, 3))


def write_order_notes(result: PreprocessResult, out_dir: str | Path, report: dict,
                      verify_report: dict | None = None) -> Path:
    """下单清单：板厂工艺参数 + 自检结论 + 文件说明，随成品一起交付。"""
    out = Path(out_dir).expanduser()
    board = result.board or {}
    holes = (report.get("hanger") or {}).get("positions") or []
    lines = [
        "image2pcb 沉金露铜挂件 — 下单清单",
        "=" * 46,
        f"板子尺寸：{board.get('board_w', 0):.2f} x {board.get('board_h', 0):.2f} mm"
        f"（画稿 {board.get('art_w', 0):.2f} x {board.get('art_h', 0):.2f}，边距 {board.get('margin', 0):.1f}）",
        f"板框类型：{'异形（沿画稿外形）' if result.spec.get('outline') == 'contour' else '矩形'}",
        f"露铜形状：{result.contours} 个；露铜占比 {100.0 * result.gold_area_px / max(1, result.total_area_px):.1f}%",
        f"最小线宽过滤：{result.spec.get('min_feature_mm', 0)} mm",
        "",
        "【板厂工艺参数】",
        "表面处理：沉金（ENIG）——露铜区=图案，铜层与阻焊开窗同形叠加。",
        "阻焊颜色：黑色（板底）。",
        "板厚：1.0 mm（挂件常用；要更硬挺选 1.2 mm）。铜厚：1 oz。",
    ]
    if holes:
        # 注意：report 里的 holes 是 mil，清单要用板内几何的 mm 值
        mm_holes = (result.board or {}).get("hole_positions") or []
        d = mm_holes[0]["d"] if mm_holes else 0
        lines.append(f"挂孔：{len(holes)} 个 Ø{d:.2f} mm 非金属化孔（NPTH，"
                     f"见 Drill_NPTH_Through.DRL）。")
    else:
        lines.append("挂孔：无（--no-hanger）。")
    lines += [
        "拼版：单件下单通常不拼版；若板厂要求工艺边，注意沉金区与工艺边保持 >0.5 mm。",
        "",
    ]

    if verify_report is not None:
        lines += ["【出厂自检】", verify_to_text(verify_report), ""]

    lines += [
        "【文件说明】",
        "gerber.zip：制造文件包（GTL 顶层铜 + GTS 顶层阻焊同形 = 沉金露铜；",
        "            GKO 板框；Drill_NPTH_Through.DRL 挂孔）。上传嘉立创即可下单。",
        f"{report.get('epro2', {}).get('name', '工程.epro2')}：嘉立创 EDA 工程源文件，双击可继续编辑。",
        "preview.png：下单效果预览（金=沉金露铜，深=黑色阻焊）。",
        "verify.json：自检明细（层/同形/闭合/边距/挂孔/尺寸）。",
        "board.json / preprocess.json：几何与参数，可复现。",
        "",
        "【下单前核对】",
        "1. 自检必须全部 PASS；有 FAIL 项先改参数重生成。",
        "2. 沉金面积占比过高会显著加价（>30% 建议缩金色范围）。",
        "3. 本清单为默认建议，最终以板厂当期工艺规则为准。",
    ]
    path = out / "ORDER_NOTES.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def generate(result: PreprocessResult, out_dir: str | Path, *,
             backend: LcedaBackend | None = None,
             stem: str | None = None,
             batch_shapes: int = 60) -> dict:
    """落 EDA -> 板框/挂孔 -> Gerber + epro2 -> 自检。"""
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    stem = stem or "image2pcb挂件"

    be = backend or LcedaBackend()
    ok, msg = be.available()
    if not ok:
        raise BackendError(msg)

    board_data = load_board(result)
    geo = board_data["board"]
    keyholes_mm = json.loads(Path(result.files["keyholes"]).read_text(encoding="utf-8")).get("shapes", [])
    if not keyholes_mm:
        raise BackendError("没有可用 keyhole 轮廓（图片分色为空）")

    bx, by = BOARD_ORIGIN_MIL, BOARD_ORIGIN_MIL

    # keyhole 是画稿局部 mm（Y 向下）-> 板内 mm（Y 向上）-> 画布 mil
    art_h, art_x, art_y = geo["art_h"], geo["art_x"], geo["art_y"]
    paths_mil = []
    for kh in keyholes_mm:
        pts = []
        for px, py in kh[:1200]:
            x_mm = art_x + px
            y_mm = art_y + (art_h - py)
            pts.append(_to_abs_mil(x_mm, y_mm, bx, by))
        if len(pts) < 3:
            continue
        flat = [v for p in pts for v in p]
        paths_mil.append([flat[0], flat[1], "L"] + flat[2:])
    if not paths_mil:
        raise BackendError("keyhole 转点串后为空")

    batches = list(_chunk(paths_mil, max_shapes=batch_shapes))

    outline_poly = []
    for x_mm, y_mm in board_data.get("outline_points_mm") or []:
        outline_poly.append(_to_abs_mil(x_mm, y_mm, bx, by))
    if outline_poly:
        # 板框必须显式闭合（首尾同点），否则板厂铣不出板
        outline_poly.append(outline_poly[0])
        flat = [v for p in outline_poly for v in p]
        outline_poly = [flat[0], flat[1], "L"] + flat[2:]

    holes_mil = []
    for h in geo.get("hole_positions") or []:
        x, y = _to_abs_mil(h["x"], h["y"], bx, by)
        holes_mil.append({"x": x, "y": y, "d": round(h["d"] * MM_TO_MIL, 3)})

    stamp = time.strftime("%m%d-%H%M")
    cfg = {
        "name": f"i2p_{stem}_{stamp}"[:60],
        "desc": f"image2pcb {stem} 沉金挂件",
        "eproName": f"{stem}_{stamp}_沉金挂件",
        "batches": batches,
        "shapeCount": len(paths_mil),
        "boardX": bx, "boardY": by,
        "boardW": round(geo["board_w"] * MM_TO_MIL, 3),
        "boardH": round(geo["board_h"] * MM_TO_MIL, 3),
        "outline": result.spec.get("outline", "rect"),
        "outlinePoly": outline_poly,
        "holes": holes_mil,
        "outDir": str(out).replace("\\", "/"),
    }
    code = _JS.replace("%CONFIG%", json.dumps(cfg, ensure_ascii=False))
    leftover = sorted(set(re.findall(r"%[A-Z][A-Z0-9_]*%", code)))
    if leftover:
        raise BackendError(f"EDA 模板占位符未替换：{leftover}")

    sid = be.open_session(headless=True)
    try:
        raw = be.invoke(sid, code, timeout=540)
    finally:
        be.close_session(sid)

    report = dict(raw)
    report.pop("gerber", None)

    # 出厂自检
    expect = {
        "board_w": geo["board_w"],
        "board_h": geo["board_h"],
        "margin": geo["margin"],
        "holes": [{"x": h["x"], "y": h["y"], "d": h["d"]} for h in geo.get("hole_positions") or []],
        "art_bbox": [geo["art_x"], geo["art_y"],
                     geo["art_x"] + geo["art_w"], geo["art_y"] + geo["art_h"]],
        "outline_mode": result.spec.get("outline", "rect"),
        "shapes": len(paths_mil),
        "origin_mm": round(bx / MM_TO_MIL, 3),
    }
    vrep = verify_gerber(out / "gerber.zip", expect)
    write_verify(out, vrep)
    report["verify"] = vrep
    (out / "eda_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    notes = write_order_notes(result, out, report, vrep)
    report["orderNotes"] = str(notes)
    return report

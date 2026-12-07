"""EDA 落图层：把 preprocess 产物变成沉金露铜 PCB 工程 + Gerber。

复用 wish2hw.backends.LcedaBackend 的会话桥（只读复用，不改原项目）。
关键实测结论（2026-12-07 探针）：
  - headless 会话没有 document；convertImageToComplexPolygon 依赖 DOM，不可用。
    改用 createComplexPolygon(点串) + pcb_PrimitiveImage.create，纯数据、可用。
  - 沉金露铜 = 同一 complexPolygon 同时放 Top 铜层(1) + Top 阻焊层(5)。
  - 工程自带 Board1/PCB1，用 getAllBoardsInfo 取 pcbUuid + openDocument 激活。
  - createProject 首次常失败（username 未就绪），必须预热+重试+唯一工程名。
"""
from __future__ import annotations

import json
import os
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
from .vectorize import shoelace as _shoelace  # noqa: E402


# EDA 侧 JS 模板：%CONFIG% 由 Python 注入；占位符残留即报错（沿用主体铁律）。
_JS = r"""
const out={ok:false,steps:[],error:null};
const CFG=%CONFIG%;
function log(s,v){out.steps.push({step:s,value:v});}
function sleep(ms){return new Promise(r=>setTimeout(r,ms));}
function peel(v){return (v&&v.value!==undefined)?v.value:v;}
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
  log('tab',tab);

  // 露铜填充：每个轮廓一个实心填充（pcb_PrimitiveFill，绝对坐标、无缩放）。
  // 沉金露铜 = 同一多边形同时落 Top 铜层(1) + Top 阻焊层(5)。
  const fillsSrc=CFG.fills;
  let copper=0,mask=0,skip=0;
  const ids=[];
  for(const src of fillsSrc){
    let poly=null;
    try{poly=eda.pcb_MathPolygon.createPolygon(src);}catch(e){skip++;continue;}
    if(!poly){skip++;continue;}
    try{
      const a=await eda.pcb_PrimitiveFill.create(1,poly,'',0,0,false);
      if(a){copper++;ids.push({layer:1,id:a.getState_PrimitiveId?a.getState_PrimitiveId():null});}
    }catch(e){if(!out.fill_err)out.fill_err=String(e&&e.message||e).slice(0,200);}
    try{
      const b=await eda.pcb_PrimitiveFill.create(5,poly,'',0,0,false);
      if(b){mask++;ids.push({layer:5,id:b.getState_PrimitiveId?b.getState_PrimitiveId():null});}
    }catch(e){}
  }
  out.images={copper,mask,subpolys:fillsSrc.length,skip};
  log('fills',out.images);
  if(out.fill_err)log('fill_err',out.fill_err);
  if(!copper){out.error='no fill created';return out;}
  out.imageIds=ids.slice(0,20);

  // 板框：Polyline（实测 PrimitiveLine 在非铜层崩溃）
  //   rect    = 矩形（整图尺寸）
  //   contour = 异形（最大轮廓，outlinePoly 已是绝对坐标）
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

  // 挂孔：两个非金属化（NPTH）焊盘，穿绳用；12=Multi 层
  let holes=0;
  if(CFG.hanger){
    for(const hx of CFG.holes){
      try{
        // create(layer, net, x, y, rotation, shape, ... , metallization=false)
        const v=await eda.pcb_PrimitivePad.create(12,'',hx.x,hx.y,0,
          ['ELLIPSE',hx.d,hx.d],'',['ROUND',hx.d],0,0,0,false,0);
        if(v)holes++;
      }catch(e){log('hole_err',String(e&&e.message||e).slice(0,200));}
    }
  }
  out.hanger={enabled:CFG.hanger,created:holes,positions:CFG.holes};
  log('hanger',out.hanger);

  // 导出制造文件（先 save 再等稳定；落盘走 sys_FileSystem）
  try{
    await eda.pcb_Document.save();await sleep(1500);
    const g=peel(await eda.pcb_ManufactureData.getGerberFile('gerber',false));
    log('gerber_size',g&&g.size!==undefined?g.size:(typeof g==='string'?g.length:-1));
    if(g){
      const saved=peel(await eda.sys_FileSystem.saveFileToFileSystem(CFG.outDir+'/gerber.zip',g));
      log('gerber_saved',saved);
    }
  }catch(e){log('gerber_err',String(e&&e.message||e).slice(0,300));}

  // 导出 .epro2 工程文件（无需打开工程，按 UUID 取；返回 File 落盘）
  try{
    const pf=peel(await eda.sys_FileManager.getProjectFileByProjectUuid(uuid,CFG.eproName,'','epro2'));
    if(pf){
      log('epro2_file',{name:pf.name,size:pf.size});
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


def _ring_to_polyline(ring: list[tuple[int, int]], ox: float, oy: float,
                      sx: float, sy: float, limit: int = 400) -> list:
    """轮廓点 -> EDA complexPolygon 点串 [x0,y0,'L',x1,y1,...]（局部坐标，限点防超长）。"""
    pts = []
    n = len(ring)
    if n < 3:
        return pts
    step = max(1, n // limit)
    for i in range(0, n, step):
        x, y = ring[i]
        pts.extend([round(x * sx, 3), round(y * sy, 3)])
    if pts:
        pts[0] = 0.0
        pts[1] = 0.0
    return [pts[0], pts[1], "L"] + pts[2:] if len(pts) >= 4 else pts


def write_order_notes(result: PreprocessResult, out_dir: str | Path, report: dict) -> Path:
    """生成下单清单：把板厂工艺参数写成自描述文本，随 Gerber 一起交付。"""
    out = Path(out_dir).expanduser()
    hanger = report.get("hanger", {})
    holes = hanger.get("positions", [])
    lines = [
        "image2pcb 沉金露铜挂件 — 下单清单",
        "=" * 40,
        f"板子尺寸：{result.width_mm:.2f} x {result.height_mm:.2f} mm",
        f"板框类型：{'异形（沿图片外轮廓）' if result.spec.get('outline') == 'contour' else '矩形'}",
        f"露铜轮廓：{result.contours} 个；露铜占比 "
        f"{100.0 * result.gold_area_px / max(1, result.total_area_px):.1f}%",
        f"EDA 工程 UUID：{report.get('projectUuid', '?')}",
        f"EDA 工程文件：{report.get('epro2', {}).get('name', '（见目录）')}（可在嘉立创 EDA 直接打开编辑）",
        "",
        "【板厂工艺参数】",
        "表面处理：沉金（ENIG）。露铜区=图片金色部分，铜层+阻焊开窗同形叠加。",
        "阻焊颜色：黑色（板底深色）；文字/细线若需白色丝印请另在 EDA 补丝印层。",
        "板厚：1.0 mm（挂件常用；如需更硬挺选 1.2 mm）。",
        "铜厚：1 oz 默认。",
        f"挂孔：{'2 x ' + (str(round(holes[0].get('d', 60) / 39.37, 2)) + ' mm' if holes else 'NPTH')} "
        "非金属化孔（NPTH），Gerber 见 Drill_NPTH_Through.DRL。",
        "拼版：单件下单可不拼版；若板厂要求拼版/工艺边，注意沉金区边缘与工艺边保持 >0.5 mm。",
        "",
        "【文件说明】",
        "gerber.zip：完整 Gerber 包（GTL 顶层铜 + GTS 顶层阻焊同形 = 沉金露铜，",
        "            GKO 板框闭合，Drill_NPTH_Through.DRL 挂孔）。可直接上传嘉立创下单。",
        "image2pcb_沉金挂件.epro2：EDA 工程源文件，双击用嘉立创 EDA 打开可继续改图/改丝印。",
        "preview.png：效果预览（金色=露铜沉金，深色=黑色阻焊板底）。",
        "source.png / mask.png / outline.svg：归一化原图 / 露铜掩膜 / 分层轮廓。",
        "preprocess.json / eda_report.json：自描述报告（含 SHA256、EDA 落图计数）。",
        "",
        "【下单前核对】",
        "1. 用 Gerber 查看器确认 GTL 与 GTS 图形一致、GKO 闭合。",
        "2. 挂孔位置避开图案主体；沉金面积不宜过大（建议 <20% 板面）。",
        "3. 嘉立创彩色/沉金工艺限制以板厂当期规则为准，本清单仅为默认建议。",
    ]
    path = out / "ORDER_NOTES.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def generate(result: PreprocessResult, out_dir: str | Path, *,
             backend: LcedaBackend | None = None) -> dict:
    """把预处理产物落进 EDA 并导出 Gerber。"""
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    be = backend or LcedaBackend()
    ok, msg = be.available()
    if not ok:
        raise BackendError(msg)

    # 读孔洞感知的 keyhole 点串（mm，已含孔洞）
    kh_path = Path(result.files["keyholes"])
    kh_data = json.loads(kh_path.read_text(encoding="utf-8"))
    keyholes_mm = kh_data.get("shapes", [])
    if not keyholes_mm:
        raise BackendError("没有可用 keyhole 轮廓（图片分色为空）")

    # EDA 画布单位是 mil（1mm≈39.37mil）；keyhole 是 mm + 像素坐标系
    MM_TO_MIL = 39.3700787
    board_x, board_y = 1000.0, 1000.0
    board_w = round(result.width_mm * MM_TO_MIL, 3)
    board_h = round(result.height_mm * MM_TO_MIL, 3)

    # 每个 keyhole 一条填充（绝对坐标，keyhole 自带孔洞挖空）。
    # 坐标转换两件事：
    #   1) mm -> mil
    #   2) Y 翻转：图像像素 Y 向下、PCB 画布 Y 向上，不翻会上下颠倒/镜像
    fills = []
    for kh in keyholes_mm:
        flat = []
        for px, py in kh[:1200]:
            flat.append(round(board_x + px * MM_TO_MIL, 3))
            flat.append(round(board_y + (result.height_mm - py) * MM_TO_MIL, 3))
        if len(flat) < 6:
            continue
        fills.append([flat[0], flat[1], "L"] + flat[2:])
    if not fills:
        raise BackendError("keyhole 转点串后为空")

    # 异形板框：取所有 keyhole 点里面积最大的外轮廓（近似）；这里退化为矩形板
    outline_poly = []
    if result.spec.get("outline") == "contour":
        # 用掩膜最大外轮廓（像素->mm->mil）
        try:
            from .vectorize import build_shapes
            shapes = build_shapes(
                __import__("PIL.Image", fromlist=["Image"]).open(result.files["mask"]),
                result.spec.get("simplify", 1.0), result.spec.get("min_area", 3.0))
            if shapes:
                outer = max(shapes, key=lambda s: abs(_shoelace(s["outer"])))["outer"][:200]
                sx = result.width_mm / result.image_w
                sy = result.height_mm / result.image_h
                flat = []
                for px, py in outer:
                    flat.append(round(board_x + px * sx * MM_TO_MIL, 3))
                    flat.append(round(board_y + (result.height_mm - py * sy) * MM_TO_MIL, 3))
                if len(flat) >= 6:
                    outline_poly = [flat[0], flat[1], "L"] + flat[2:]
        except Exception:
            outline_poly = []

    cfg = {
        "name": "i2p_" + str(int(time.time())),
        "desc": "image2pcb 沉金露铜挂件",
        "eproName": "image2pcb_沉金挂件",
        "fills": fills,
        "boardX": board_x,
        "boardY": board_y,
        "boardW": board_w,
        "boardH": board_h,
        "hanger": result.spec.get("hanger", True),
        "outline": result.spec.get("outline", "rect"),
        "outlinePoly": outline_poly,
        "holes": [
            {"x": board_x + board_w * 0.15,
             "y": board_y + board_h * 0.92,   # 顶部（EDA Y 轴向上）
             "d": 60.0},
            {"x": board_x + board_w * 0.85,
             "y": board_y + board_h * 0.92,
             "d": 60.0},
        ],
        "outDir": str(out).replace("\\", "/"),
    }
    import re as _re
    code = _JS.replace("%CONFIG%", json.dumps(cfg, ensure_ascii=False))
    leftover = sorted(set(_re.findall(r"%[A-Z][A-Z0-9_]*%", code)))
    if leftover:
        raise BackendError(f"EDA 模板占位符未替换：{leftover}")

    sid = be.open_session(headless=True)
    try:
        raw = be.invoke(sid, code, timeout=540)
    finally:
        be.close_session(sid)

    # 落盘报告
    report = dict(raw)
    report.pop("gerber", None)  # Blob 不可 JSON 序列化
    (out / "eda_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    order_notes = write_order_notes(result, out, report)
    report["orderNotes"] = str(order_notes)
    return report

"""EDA 落图层：把 preprocess 产物变成沉金露铜 PCB 工程 + Gerber + .epro2。

复用 wishcast.backends.LcedaBackend 的会话桥（只读复用，不改原项目）。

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

from wishcast.backends import LcedaBackend, BackendError  # noqa: E402

# 目录已随包更名（image2pcb -> gild）；旧变量与旧目录名保留兜底，
# 避免别人机器上还留着 IMAGE2PCB_DEPS 的脚本一夜失效。
_DEPS = (os.environ.get("GILD_DEPS") or os.environ.get("IMAGE2PCB_DEPS")
         or "D:/ai_work/deps/gild")
if os.path.isdir(_DEPS) and _DEPS not in sys.path:
    sys.path.insert(0, _DEPS)

from .preprocess import PreprocessResult  # noqa: E402
from .verify import verify_gerber, verify_to_text, write_verify  # noqa: E402

MM_TO_MIL = 39.3700787
BOARD_ORIGIN_MIL = 1000.0   # 板子左下角放在画布 (1000,1000) mil，避开原点
MAX_PATH_PTS = 3000        # 单个形状点数上限：超出按均匀抽稀，绝不截断


_JS = r"""
const out={ok:false,steps:[],error:null};
const CFG=%CONFIG%;
function log(s,v){out.steps.push({step:s,value:v});}
function sleep(ms){return new Promise(r=>setTimeout(r,ms));}
function peel(v){return (v&&v.value!==undefined)?v.value:v;}
async function place(paths,layer,depth){
  // 一批 keyhole 合并成一个复杂多边形，一次 Fill 落图（孔洞仍保留，已真机对照验证）。
  // 计数约定：n=真正落图形状数，bad=真正失败形状数（递归到单个才计 1）。
  // 旧版拿 batch.length 当失败数，半成功会报成整批失败（实测把 6/60 报成 60/349）。
  let poly=null,perr=null;
  try{poly=eda.pcb_MathPolygon.createComplexPolygon(paths);}
  catch(e){perr=String(e&&e.message||e).slice(0,160);}
  let ferr=null;
  if(poly){
    for(let attempt=0;attempt<2;attempt++){
      try{
        if(await eda.pcb_PrimitiveFill.create(layer,poly,'',0,0,false))
          return {ok:true,n:paths.length,bad:0};
        ferr='fill null';
      }catch(e){ferr=String(e&&e.message||e).slice(0,160);}
      // 同一台上跑几十批后偶发状态错乱，隔 300ms 重试一次再决定拆分
      await sleep(300);
    }
  }else{
    ferr=ferr||'poly null';
  }
  if(paths.length<=1)return {ok:false,n:0,bad:1,err:(ferr||perr||'unknown').slice(0,160)};
  const mid=Math.floor(paths.length/2);
  const a=await place(paths.slice(0,mid),layer,depth+1);
  const b=await place(paths.slice(mid),layer,depth+1);
  return {ok:a.ok&&b.ok,n:a.n+b.n,bad:a.bad+b.bad,err:a.err||b.err||ferr||perr};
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
    copper+=a.n; if(a.bad)failed+=a.bad; if(!a.ok)lastErr=lastErr||a.err;
    const b=await place(batch,5,0);
    mask+=b.n; if(b.bad)failed+=b.bad; if(!b.ok)lastErr=lastErr||b.err;
  }
  out.images={copper,mask,batches:CFG.batches.length,shapes:CFG.shapeCount,failed};
  if(lastErr)out.fill_err=lastErr;
  log('fills',out.images);
  log('ms_place',Date.now()-t0);
  if(!copper){out.error='no fill created';return out;}

  // 背面：Bottom 铜层(2) + Bottom 阻焊层(6)。已用探针确认导出时产出 GBL/GBS。
  let bCopper=0,bMask=0,bFailed=0,bErr=null;
  if(CFG.backBatches&&CFG.backBatches.length){
    const t1=Date.now();
    for(const batch of CFG.backBatches){
      const a=await place(batch,2,0);
      bCopper+=a.n; if(a.bad)bFailed+=a.bad; if(!a.ok)bErr=bErr||a.err;
      const b=await place(batch,6,0);
      bMask+=b.n; if(b.bad)bFailed+=b.bad; if(!b.ok)bErr=bErr||b.err;
    }
    out.backImages={copper:bCopper,mask:bMask,batches:CFG.backBatches.length,
                    shapes:CFG.backShapeCount,failed:bFailed};
    log('back_fills',out.backImages);
    log('ms_place_back',Date.now()-t1);
  }

  // 丝印：Top Silkscreen(3) / Bottom Silkscreen(4)。探针已确认层 ID 与 GTO/GBO 产出。
  let silk=0,silkFailed=0,silkErr=null;
  if(CFG.silkBatches&&CFG.silkBatches.length){
    for(const batch of CFG.silkBatches){
      const a=await place(batch,3,0);
      silk+=a.n; if(a.bad)silkFailed+=a.bad; if(!a.ok)silkErr=silkErr||a.err;
    }
    out.silkImages={count:silk,batches:CFG.silkBatches.length,
                    shapes:CFG.silkShapeCount,failed:silkFailed};
    if(silkErr)out.silk_err=silkErr;
    log('silk',out.silkImages);
  }
  let bSilk=0,bSilkErr=null;
  if(CFG.backSilkBatches&&CFG.backSilkBatches.length){
    for(const batch of CFG.backSilkBatches){
      const a=await place(batch,4,0);
      bSilk+=a.n; if(!a.ok){bSilkErr=bSilkErr||a.err;}
    }
    out.backSilkImages={count:bSilk,batches:CFG.backSilkBatches.length,
                        shapes:CFG.backSilkShapeCount};
    if(bSilkErr)out.back_silk_err=bSilkErr;
    log('back_silk',out.backSilkImages);
  }

  // 板框（Polyline on layer 11）
  try{
    let poly;
    if(CFG.outlinePoly && CFG.outlinePoly.length>=8){
      // 异形板框 + 圆角矩形板框都走多边形；只有纯直角矩形才用四点矩形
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
  // 挂槽：长椭圆槽（腰带孔）。pad 用椭圆孔 + 非金属化，EDA 导出时按槽孔（G85）
  // 写进 Drill_NPTH ——板厂用锣刀开槽，不受钻头直径限制。
  let slots=0;
  if(CFG.slots&&CFG.slots.length){
    for(const s of CFG.slots){
      try{
        // SLOT 孔的参数顺序是（槽宽, 槽长）——实测写成（长, 宽）会被当成
        // Ø26 的圆孔（Drill 里 T01C26.00000 起终点重合），必须宽在前。
        const v=await eda.pcb_PrimitivePad.create(12,'',s.x,s.y,(s.rot||0),
          ['ELLIPSE',s.w,s.h],'',['SLOT',s.h,s.w],0,0,0,false,0);
        if(v)slots++;
      }catch(e){log('slot_err',String(e&&e.message||e).slice(0,200));}
    }
  }
  out.hanger={designed:(CFG.holes||[]).length,created:holes,
              slotsDesigned:(CFG.slots||[]).length,slotsCreated:slots,
              positions:(CFG.holes||[]).map(h=>({x_mm:h.xm,y_mm:h.ym,d_mm:h.dm})),
              slotPositions:(CFG.slots||[]).map(s=>({x_mm:s.xm,y_mm:s.ym,w_mm:s.wm,h_mm:s.hm}))};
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
    lines = [
        "gild 沉金露铜挂件 — 下单清单",
        "=" * 46,
        f"板子尺寸：{board.get('board_w', 0):.2f} x {board.get('board_h', 0):.2f} mm"
        f"（画稿 {board.get('art_w', 0):.2f} x {board.get('art_h', 0):.2f}，边距 {board.get('margin', 0):.1f}）",
        f"板框类型：{'异形（沿画稿外形）' if result.spec.get('outline') == 'contour' else '矩形'}",
        f"露铜形状：{result.contours} 个",
        f"最小线宽过滤：{result.spec.get('min_feature_mm', 0)} mm",
    ]
    silk_n = int(result.spec.get("silk_shapes") or 0)
    if silk_n:
        lines.append(f"丝印形状：{silk_n} 个（白色丝印层，三色分层）")
    back_n = int(result.spec.get("back_shapes") or 0)
    gold_single = float(result.spec.get("gold_ratio") or 0.0)
    gold_back = float(result.spec.get("back_gold_ratio") or 0.0)
    gold_total = float(result.spec.get("gold_ratio_total") or gold_single)
    lines += [
        "",
        "【沉金面积】",
        f"正面 {gold_single * 100:.1f}%"
        + (f"；背面 {gold_back * 100:.1f}%" if back_n else "；背面无图案")
        + f"；合计 {gold_total * 100:.1f}%（按整板外接矩形计）",
        "嘉立创免费沉金券要求：单面板不支持；受镀面积不得超过整板面积 20%；每月限 1 次。",
        ("本板已超 20%，拿不到免费券，会被加价（或改 OSP 裸铜）。"
         if gold_total > 0.20 else "本板在 20% 以内，可用免费沉金券。"),
        "",
        "【板厂工艺参数】",
        "表面处理：沉金（ENIG）——露铜区=图案，铜层与阻焊开窗同形叠加。",
        "阻焊颜色：黑色（板底）。",
        "板厚：1.0 mm（挂件常用；要更硬挺选 1.2 mm）。铜厚：1 oz。",
        "层数：2 层" + ("（正反双面图案：GTL/GTS + GBL/GBS 各一套同形）" if back_n else "（仅正面图案）") + "。",
    ]
    mm_holes = (result.board or {}).get("hole_positions") or []
    mm_slots = (result.board or {}).get("slot_positions") or []
    if mm_slots:
        desc = "、".join(f"({s['x']:.1f},{s['y']:.1f}){s['w']:.1f}x{s['h']:.1f}" for s in mm_slots)
        lines.append(f"挂槽：{len(mm_slots)} 条（长x槽宽），板内坐标：{desc} mm；"
                     f"非金属化槽孔（Drill 里是 G85 槽，板厂用锣刀开槽）。")
    if mm_holes:
        desc = "、".join(f"({h['x']:.1f},{h['y']:.1f})Ø{h['d']:.2f}" for h in mm_holes)
        lines.append(f"挂孔：{len(mm_holes)} 个，板内坐标/直径：{desc} mm；"
                     f"非金属化（NPTH，见 Drill_NPTH_Through.DRL）。")
        lines.append("      孔位为板左下角原点的 mm 坐标，可直接对照 EDA 画布核对。")
    else:
        lines.append("挂孔：无（--no-hanger）。")
    lines += [
        "拼版：单件下单通常不拼版；若板厂要求工艺边，注意沉金区与工艺边保持 >0.5 mm。",
        "",
    ]

    if verify_report is not None:
        # verify_to_text 自带【出厂自检】标题，这里不要再加一行
        lines += [verify_to_text(verify_report), ""]

    lines += [
        "【文件说明】",
        "gerber.zip：制造文件包（GTL 顶层铜 + GTS 顶层阻焊同形 = 正面沉金"
        + ("；GBL 底层铜 + GBS 底层阻焊同形 = 背面沉金" if back_n else "")
        + ("；GTO/GBO 白色丝印" if silk_n else "")
        + "；GKO 板框；Drill_NPTH_Through.DRL 挂孔）。上传嘉立创即可下单。",
        f"{report.get('epro2', {}).get('name', '工程.epro2')}：嘉立创 EDA 工程源文件，双击可继续编辑。",
        "preview.png：下单效果预览；双面时左右并排 正面 | 背面。",
        "verify.json：自检明细（层/同形/板框/边距/孔位/尺寸/形状数）。",
        "board.json / keyholes.json / back_keyholes.json：几何与矢量，可复现。",
        "",
        "【下单前核对】",
        "1. 自检必须全部 PASS；有 FAIL 项先改参数重生成。",
        "2. 沉金面积超过整板 20% 拿不到免费沉金券（会被加价），必要时加 --gold-max-ratio 让它自动描边降级。",
        "3. 双面图案的沉金面积按两面合计，容易顶到 20% 上限——先看上面的合计值。",
        "4. 本清单为默认建议，最终以板厂当期工艺规则为准。",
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
    stem = stem or "gild挂件"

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
    board_w_mm = geo["board_w"]

    # keyhole 是画稿局部 mm（Y 向下）-> 板内 mm（Y 向上）-> 画布 mil
    art_h, art_x, art_y = geo["art_h"], geo["art_x"], geo["art_y"]

    def to_paths(shape_list: list, mirror: bool) -> list:
        """画稿局部 mm -> 画布 mil 的点串。

        mirror=True 用于背面：x 以**板宽**镜像（物理镜像，不是以画稿宽），
        否则板子上下边距不等时背面图案会整体偏到一边。

        点数上限用"均匀抽稀"而不是切片：旧版 kh[:1200] 把长轮廓硬切掉一截，
        形状被削平（实测 1566 点的轮廓少 23% 面积），EDA 还会因为首尾对不上
        直接拒掉——那张图有 2 个主体形状就是这么丢的。
        """
        out = []
        for kh in shape_list:
            n = len(kh)
            if n > MAX_PATH_PTS:
                step = n / float(MAX_PATH_PTS)
                src = [kh[min(int(i * step), n - 1)] for i in range(MAX_PATH_PTS)]
            else:
                src = kh
            pts = []
            for px, py in src:
                x_mm = art_x + px
                if mirror:
                    x_mm = board_w_mm - x_mm
                y_mm = art_y + (art_h - py)
                pts.append(_to_abs_mil(x_mm, y_mm, bx, by))
            if len(pts) < 3:
                continue
            flat = [v for p in pts for v in p]
            out.append([flat[0], flat[1], "L"] + flat[2:])
        return out

    paths_mil = to_paths(keyholes_mm, mirror=False)
    if not paths_mil:
        raise BackendError("keyhole 转点串后为空")

    back_keyholes_mm = []
    bk = result.files.get("back_keyholes")
    if bk and Path(bk).is_file():
        back_keyholes_mm = json.loads(Path(bk).read_text(encoding="utf-8")).get("shapes", [])
    back_paths_mil = to_paths(back_keyholes_mm, mirror=True) if back_keyholes_mm else []

    batches = list(_chunk(paths_mil, max_shapes=batch_shapes))
    back_batches = list(_chunk(back_paths_mil, max_shapes=batch_shapes)) if back_paths_mil else []

    # 丝印层：单独一路，落 Top/Bottom Silkscreen(3/4)，不参与沉金面积
    silk_shapes_mm = []
    sk = result.files.get("silk_keyholes")
    if sk and Path(sk).is_file():
        silk_shapes_mm = json.loads(Path(sk).read_text(encoding="utf-8")).get("shapes", [])
    silk_paths_mil = to_paths(silk_shapes_mm, mirror=False) if silk_shapes_mm else []
    # 背面的丝印：两面各给一张图时，必须用背图自己的白层；拿正面的镜像过去等于
    # 在背面画了另一张图的线（文字最明显）。只有 mirror 模式（背面就是正面翻版）
    # 或背图本身没有丝印时，才退回镜像正面丝印。
    back_silk_shapes_mm = []
    bsk = result.files.get("back_silk_keyholes")
    if bsk and Path(bsk).is_file():
        back_silk_shapes_mm = json.loads(
            Path(bsk).read_text(encoding="utf-8")).get("shapes", [])
    if back_silk_shapes_mm:
        back_silk_paths_mil = to_paths(back_silk_shapes_mm, mirror=True)
    else:
        back_silk_paths_mil = to_paths(silk_shapes_mm, mirror=True) if silk_shapes_mm else []
    silk_batches = list(_chunk(silk_paths_mil, max_shapes=batch_shapes)) if silk_paths_mil else []
    back_silk_batches = list(_chunk(back_silk_paths_mil, max_shapes=batch_shapes)) if back_silk_paths_mil else []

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
        holes_mil.append({"x": x, "y": y, "d": round(h["d"] * MM_TO_MIL, 3),
                          "xm": round(h["x"], 3), "ym": round(h["y"], 3),
                          "dm": round(h["d"], 3)})

    slots_mil = []
    for s in geo.get("slot_positions") or []:
        x, y = _to_abs_mil(s["x"], s["y"], bx, by)
        slots_mil.append({"x": x, "y": y,
                          "w": round(s["w"] * MM_TO_MIL, 3),
                          "h": round(s["h"] * MM_TO_MIL, 3),
                          "rot": float(s.get("rot") or 0.0),
                          "xm": round(s["x"], 3), "ym": round(s["y"], 3),
                          "wm": round(s["w"], 3), "hm": round(s["h"], 3)})

    stamp = time.strftime("%m%d-%H%M")
    cfg = {
        "name": f"i2p_{stem}_{stamp}"[:60],
        "desc": f"gild {stem} 沉金挂件",
        "eproName": f"{stem}_{stamp}_沉金挂件",
        "batches": batches,
        "shapeCount": len(paths_mil),
        "backBatches": back_batches,
        "backShapeCount": len(back_paths_mil),
        "silkBatches": silk_batches,
        "silkShapeCount": len(silk_paths_mil),
        "backSilkBatches": back_silk_batches if back_paths_mil else [],
        "backSilkShapeCount": len(back_silk_paths_mil) if back_paths_mil else 0,
        "boardX": bx, "boardY": by,
        "boardW": round(geo["board_w"] * MM_TO_MIL, 3),
        "boardH": round(geo["board_h"] * MM_TO_MIL, 3),
        "outline": result.spec.get("outline", "rect"),
        "outlinePoly": outline_poly,
        "holes": holes_mil,
        "slots": slots_mil,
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
        "slots": [{"x": s["x"], "y": s["y"], "w": s["w"], "h": s["h"]}
                  for s in geo.get("slot_positions") or []],
        "art_bbox": [geo["art_x"], geo["art_y"],
                     geo["art_x"] + geo["art_w"], geo["art_y"] + geo["art_h"]],
        "outline_mode": result.spec.get("outline", "rect"),
        # 异形板框的可制造性结论（自交/细颈/凹口），供出厂自检复核
        "outline_check": (result.spec.get("color_info") or {}).get("outline_check"),
        "stroke_mode": ((result.spec.get("color_info") or {}).get("stroke") or {}).get("mode"),
        "shapes": len(paths_mil),
        "silk_shapes": len(silk_paths_mil),
        "back_shapes": len(back_paths_mil),
        # 设计铜面积（mm²）：区域数会被 Gerber 并区，面积才是"图案有没有丢"的判据。
        # 注意不能拿 gold_ratio × 外接矩形反推——异形板的分母是板框多边形面积。
        "copper_area_mm2": float(result.spec.get("gold_area_mm2") or 0),
        "back_copper_area_mm2": float(result.spec.get("back_gold_area_mm2") or 0),
        # 落图阶段的失败数才是"形状有没有丢"的硬证据：
        # 批量落图把一个 complexPolygon 的多个子路径写进同一 region，
        # Gerber 会把相邻/相接的形状并成一块，区域数必然少于设计值。
        "place_failed": (report.get("images") or {}).get("failed", 0),
        "silk_failed": (report.get("silkImages") or {}).get("failed", 0),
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

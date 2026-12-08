"""Gerber 出厂自检：把"能不能下单"变成可判定的检查项。

只做只读解析，不改任何文件。输出 verify.json + 人类可读结论。

检查项（每一项都对应过真实翻车）：
  1. 层齐全         —— GTL/GTS/GKO/NPTH 缺一不可
  2. 铜阻焊同形     —— GTL 与 GTS 的区域数、包围盒一致（沉金露铜的前提）
  3. 板框闭合       —— GKO 每条轮廓首尾同点，否则板厂铣不出板
  4. 铜在板内       —— 铜包围盒与板框保留边距（实测旧版为 0.000mm）
  5. 挂孔           —— NPTH 钻孔存在、数量与孔径符合设计
  6. 板子尺寸       —— 板框包围盒与设计值一致
"""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

LAYER_FILES = {
    "copper": "Gerber_TopLayer.GTL",
    "mask": "Gerber_TopSolderMaskLayer.GTS",
    "outline": "Gerber_BoardOutlineLayer.GKO",
}
# 背面层是可选的：只有全流程真的做了双面图案才会出现（已用探针确认导出会产出这两个文件）
BACK_FILES = {
    "copper": "Gerber_BottomLayer.GBL",
    "mask": "Gerber_BottomSolderMaskLayer.GBS",
}
NPTH_NAME = "Drill_NPTH_Through.DRL"
SILK_FILES = {
    "top": "Gerber_TopSilkscreenLayer.GTO",
    "bottom": "Gerber_BottomSilkscreenLayer.GBO",
}

_FS_RE = re.compile(r"%FSLAX(\d)(\d)Y(\d)(\d)\*%")
_COORD_RE = re.compile(r"X(-?\d+)Y(-?\d+)D0([123])\*")
_TOOL_RE = re.compile(r"T(\d+)C([\d.]+)")
# 钻孔文件坐标是十进制直写（X32.9Y57.97352），与 Gerber 的整数定点不同
_XY_RE = re.compile(r"^X(-?[\d.]+)Y(-?[\d.]+)")


class _Layer:
    def __init__(self, text: str):
        m = _FS_RE.search(text)
        self.xdec = int(m.group(2)) if m else 5
        self.ydec = int(m.group(4)) if m else 5
        self.scale_x = 10.0 ** self.xdec
        self.scale_y = 10.0 ** self.ydec
        self.regions: list[list[tuple[float, float]]] = []
        self.strokes: list[list[tuple[float, float]]] = []
        self._parse(text)

    def _parse(self, text: str) -> None:
        in_region = False
        cur: list[tuple[float, float]] = []
        for raw in text.splitlines():
            line = raw.strip()
            if line.startswith("G36"):
                in_region, cur = True, []
                continue
            if line.startswith("G37"):
                if len(cur) >= 3:
                    self.regions.append(cur)
                in_region, cur = False, []
                continue
            if not _COORD_RE.search(line):
                continue
            self._add(line, in_region, cur)
        if len(cur) >= 3:
            self.regions.append(cur)

    def _add(self, line: str, in_region: bool, cur: list) -> None:
        for mx, my, md in _COORD_RE.findall(line):
            pt = (int(mx) / self.scale_x, int(my) / self.scale_y)
            if in_region:
                cur.append(pt)
            else:
                if md == "2":
                    self.strokes.append([pt])
                elif self.strokes:
                    self.strokes[-1].append(pt)

    @property
    def points(self) -> list[tuple[float, float]]:
        pts = [p for r in self.regions for p in r]
        if not pts:
            pts = [p for s in self.strokes for p in s]
        return pts

    def bbox(self):
        pts = self.points
        if not pts:
            return None
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return (min(xs), min(ys), max(xs), max(ys))

    def area(self) -> float:
        """铜净面积（mm²）：各 region 的多边形面积代数和。

        为什么用面积当"形状有没有丢"的硬证据：
          批量落图把多个子路径写进同一 complexPolygon，Gerber 会把相邻/相接
          的形状并成一个 region，区域数必然远少于设计形状数（实测 10 个形状
          并成 3 个 region）。区域数少 ≠ 图丢了，面积对得上才是真的都在。
          keyhole 的外圈与内圈方向相反，代数和正好扣掉镂空，不用拆子路径。
        """
        total = 0.0
        for ring in self.regions:
            a = 0.0
            n = len(ring)
            for i in range(n):
                x1, y1 = ring[i]
                x2, y2 = ring[(i + 1) % n]
                a += x1 * y2 - x2 * y1
            total += a / 2.0
        return abs(total)


def _fmt(b) -> str:
    return "none" if not b else f"x{b[0]:.2f}..{b[2]:.2f} y{b[1]:.2f}..{b[3]:.2f}"


def verify_gerber(zip_path: str | Path, expect: dict) -> dict:
    """expect: board_w, board_h, margin, holes=[{x,y,d}], min_regions(可选)。"""
    path = Path(zip_path)
    checks: list[dict] = []
    metrics: dict = {}

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    if not path.is_file():
        return {"ok": False, "checks": [{"name": "文件存在", "ok": False, "detail": str(path)}],
                "metrics": {}}

    try:
        zf = zipfile.ZipFile(path)
        names = set(zf.namelist())
    except zipfile.BadZipFile:
        return {"ok": False, "checks": [{"name": "可解压", "ok": False, "detail": "不是有效 zip"}],
                "metrics": {}}

    # NPTH 层只在"设计上真有孔"时才要求：图内没识别到孔、也没挂槽时，
    # EDA 不会产出 Drill_NPTH_Through.DRL，这时缺它属于正常，不是缺陷。
    need_holes = bool(expect.get("holes") or expect.get("slots"))
    required = list(LAYER_FILES.values()) + ([NPTH_NAME] if need_holes else [])
    missing = [v for v in required if v not in names]
    add("层齐全", not missing,
        "GTL/GTS/GKO" + ("/NPTH" if need_holes else "（无孔，不要求 NPTH）") + " 全部存在"
        if not missing else f"缺少 {missing}")
    if missing:
        return {"ok": False, "checks": checks, "metrics": metrics}

    copper = _Layer(zf.read(LAYER_FILES["copper"]).decode("utf-8", "replace"))
    mask = _Layer(zf.read(LAYER_FILES["mask"]).decode("utf-8", "replace"))
    outline = _Layer(zf.read(LAYER_FILES["outline"]).decode("utf-8", "replace"))
    metrics["copper_regions"] = len(copper.regions)
    metrics["mask_regions"] = len(mask.regions)
    metrics["copper_bbox"] = copper.bbox()
    metrics["mask_bbox"] = mask.bbox()
    metrics["outline_bbox"] = outline.bbox()

    # 2. 铜/阻焊同形
    if not copper.regions or not mask.regions:
        add("铜阻焊同形", False, f"铜区域 {len(copper.regions)} / 阻焊区域 {len(mask.regions)}，存在空层")
    else:
        same_n = len(copper.regions) == len(mask.regions)
        cb, mb = copper.bbox(), mask.bbox()
        same_box = cb and mb and all(abs(a - b) <= 0.05 for a, b in zip(cb, mb))
        add("铜阻焊同形", same_n and bool(same_box),
            f"区域数 {len(copper.regions)}/{len(mask.regions)}，包围盒 "
            f"{'一致' if same_box else '不一致'}（{_fmt(cb)} vs {_fmt(mb)}）")

    # 2b. 背面双层：GBL 与 GBS 同形（双面沉金的前提）
    back_exp = int(expect.get("back_shapes") or 0)
    has_back = all(v in names for v in BACK_FILES.values())
    if back_exp:
        if not has_back:
            add("背面双层", False,
                f"设计要求背面 {back_exp} 个形状，但 Gerber 里没有 GBL/GBS")
        else:
            bc = _Layer(zf.read(BACK_FILES["copper"]).decode("utf-8", "replace"))
            bm = _Layer(zf.read(BACK_FILES["mask"]).decode("utf-8", "replace"))
            metrics["back_copper_regions"] = len(bc.regions)
            metrics["back_mask_regions"] = len(bm.regions)
            metrics["back_copper_bbox"] = bc.bbox()
            same_n = len(bc.regions) == len(bm.regions) and len(bc.regions) > 0
            bb1, bb2 = bc.bbox(), bm.bbox()
            same_box = bb1 and bb2 and all(abs(a - b) <= 0.05 for a, b in zip(bb1, bb2))
            # 背面同样不能用区域数当门槛（同正面）：改比面积。
            ba, bma = bc.area(), bm.area()
            metrics["back_copper_area_mm2"] = round(ba, 3)
            area_same = ba > 0 and abs(ba - bma) <= max(ba * 0.02, 0.5)
            ok = same_n and bool(same_box) and area_same
            detail = (f"GBL/GBS 区域数 {len(bc.regions)}/{len(bm.regions)}（设计 {back_exp}），"
                      f"面积 {ba:.1f}/{bma:.1f}mm²{' 一致' if area_same else ' 不一致'}，"
                      f"包围盒{'一致' if same_box else '不一致'}（{_fmt(bb1)} vs {_fmt(bb2)}）")
            exp_b = float(expect.get("back_copper_area_mm2") or 0)
            if exp_b > 0:
                br = ba / exp_b
                ok = ok and 0.88 <= br <= 1.12
                detail += f"；对比设计 {exp_b:.1f}mm²（{br * 100:.0f}%）"
            add("背面双层", ok, detail)
    elif has_back:
        add("背面双层", True, "未要求背面图案，但导出多出 GBL/GBS（空层，不影响下单）")

    # 2c. 丝印层：三色分层时白丝印必须真的进了 GTO（否则白字全丢）
    silk_exp = int(expect.get("silk_shapes") or 0)
    if silk_exp:
        top = SILK_FILES["top"]
        if top not in names:
            add("丝印层", False, f"设计有 {silk_exp} 个丝印形状，但 Gerber 里没有 GTO")
        else:
            sil = _Layer(zf.read(top).decode("utf-8", "replace"))
            metrics["silk_regions"] = len(sil.regions)
            metrics["silk_bbox"] = sil.bbox()
            got = len(sil.regions)
            # 丝印区域同样会因为相邻接触被合并，下限放宽；但落图失败是真丢，
            # 允许 2% 以内的零星失败（批量落图偶发状态错），超过就要修。
            sfail = int(expect.get("silk_failed") or 0)
            fail_ok = sfail <= max(1, int(silk_exp * 0.02))
            add("丝印层", got >= silk_exp * 0.90 and fail_ok,
                f"GTO 区域 {got} / 设计丝印 {silk_exp}（下限 90%）；"
                f"落图失败 {sfail}（上限 {max(1, int(silk_exp * 0.02))}）")

    # 3. 板框闭合
    rings = outline.strokes or outline.regions
    if not rings:
        add("板框闭合", False, "GKO 无轮廓")
    else:
        closed = 0
        for r in rings:
            if len(r) >= 4 and abs(r[0][0] - r[-1][0]) <= 0.05 and abs(r[0][1] - r[-1][1]) <= 0.05:
                closed += 1
        add("板框闭合", closed == len(rings), f"{closed}/{len(rings)} 条轮廓首尾闭合")
        metrics["outline_rings"] = len(rings)

    # 4. 铜在板内（留边距）
    ob = outline.bbox()
    if ob and copper.points:
        margin = float(expect.get("margin", 0.0))
        tol = 0.08
        left = copper.bbox()[0] - ob[0]
        right = ob[2] - copper.bbox()[2]
        bottom = copper.bbox()[1] - ob[1]
        top = ob[3] - copper.bbox()[3]
        worst = min(left, right, bottom, top)
        metrics["copper_to_edge_mm"] = {
            "left": round(left, 3), "right": round(right, 3),
            "bottom": round(bottom, 3), "top": round(top, 3)}
        need = max(0.3, margin - tol)
        add("铜在板内", worst >= need,
            f"最小边距 {worst:.3f}mm（要求 >= {need:.2f}mm；目标 {margin:.2f}mm）")
    else:
        add("铜在板内", False, "无法取包围盒")

    # 5. 挂孔（NPTH）
    exp_slots = expect.get("slots") or []
    if NPTH_NAME in names:
        drill = zf.read(NPTH_NAME).decode("utf-8", "replace")
    else:
        drill = ""
    is_npth = "NON_PLATED" in drill
    tools = {t: float(d) for t, d in _TOOL_RE.findall(drill)}
    hits = [ln for ln in drill.splitlines() if _XY_RE.match(ln.strip())]
    drill_pts = [(float(m.group(1)), float(m.group(2)))
                 for m in (_XY_RE.match(ln.strip()) for ln in hits) if m]
    exp_holes = expect.get("holes") or []
    origin_mm = float(expect.get("origin_mm", 0.0))
    # 槽孔可能导出成 G85 槽（两点一线）而不是单点圆孔，计数要分开算
    g85 = [ln for ln in drill.splitlines() if "G85" in ln.upper()]
    round_hits = [ln for ln in hits if "G85" not in ln.upper()]
    metrics["npth_tools"] = tools
    metrics["npth_count"] = len(round_hits)
    metrics["npth_slots_g85"] = len(g85)
    if not exp_holes and not exp_slots:
        # 没设计孔时，EDA 根本不会导出 NPTH 文件，is_npth 必为 False。
        # 旧判据要求 is_npth 为真，等于"没孔就必挂 FAIL"（八角盘 84x84 无孔板
        # 实测 11/12 PASS，唯一失败的正是这一项，而实际上没有任何可失败的东西）。
        add("挂孔", not hits and not g85,
            f"设计不要求挂孔；实际 {len(hits)} 个"
            + ("" if NPTH_NAME in names else "（未导出 NPTH，符合预期）"))
    else:
        dia_ok = True
        detail_d = []
        for d in sorted({h["d"] for h in exp_holes}):
            near = [v for v in tools.values() if abs(v - d) <= 0.08]
            detail_d.append(f"设计 {d}mm -> 实际 {sorted(tools.values())}")
            dia_ok = dia_ok and bool(near)
        add("挂孔", is_npth and len(round_hits) == len(exp_holes) and dia_ok,
            f"NPTH={is_npth}，圆孔 {len(round_hits)}/{len(exp_holes)}"
            + (f"（另有 G85 槽 {len(g85)} 条）" if g85 else "")
            + ("；" + "；".join(detail_d) if detail_d else ""))

        # 孔位也要对得上：数量对但全跑偏，等于白打
        offs = []
        pts_round = [(float(m.group(1)), float(m.group(2)))
                     for m in (_XY_RE.match(ln.strip()) for ln in round_hits) if m]
        for h in exp_holes:
            tx, ty = origin_mm + h["x"], origin_mm + h["y"]
            if pts_round:
                best = min(pts_round, key=lambda p: (p[0] - tx) ** 2 + (p[1] - ty) ** 2)
                offs.append(((best[0] - tx) ** 2 + (best[1] - ty) ** 2) ** 0.5)
        worst = max(offs) if offs else 0.0
        metrics["hole_offset_mm"] = round(worst, 3)
        add("孔位准确", worst <= 0.15,
            f"最大偏差 {worst:.3f}mm（设计 {len(exp_holes)} 个孔）")

        if exp_slots:
            # G85 槽的语义：起点/终点是两端圆心，刀具直径 = 槽宽，
            # 所以总槽长 = 圆心距 + 刀径。只数点没用——必须两头都对。
            slots_found = []
            cur_d = None
            for ln in drill.splitlines():
                s = ln.strip()
                tm = re.match(r"T(\d+)\s*C([\d.]+)", s)
                if tm:
                    cur_d = float(tm.group(2))
                if "G85" in s.upper():
                    nums = re.findall(r"X(-?\d+\.?\d*)\s*Y(-?\d+\.?\d*)", s)
                    if len(nums) >= 2:
                        (x1, y1), (x2, y2) = ((float(nums[0][0]), float(nums[0][1])),
                                              (float(nums[1][0]), float(nums[1][1])))
                        slots_found.append({
                            "mx": (x1 + x2) / 2.0, "my": (y1 + y2) / 2.0,
                            "center_dist": ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5,
                            "dia": cur_d})
            slot_detail = []
            slot_ok = is_npth
            for s in exp_slots:
                tx, ty = origin_mm + s["x"], origin_mm + s["y"]
                near = 999.0
                if slots_found:
                    near = min((((f["mx"] - tx) ** 2 + (f["my"] - ty) ** 2) ** 0.5)
                               for f in slots_found)
                best = min(slots_found,
                           key=lambda f: (f["mx"] - tx) ** 2 + (f["my"] - ty) ** 2,
                           default=None)
                dia = (best or {}).get("dia") or 0.0
                total_len = ((best or {}).get("center_dist") or 0.0) + dia
                ok_s = (near <= 0.3 and abs(dia - s["h"]) <= 0.15
                        and abs(total_len - s["w"]) <= 0.4)
                slot_ok = slot_ok and ok_s
                slot_detail.append(
                    f"{s['w']:.1f}x{s['h']:.1f}mm 实际 长{total_len:.2f}/宽{dia:.2f}mm、"
                    f"中心偏差 {near:.2f}mm")
            if not slots_found:
                slot_detail.append("Drill 里没有 G85 槽（槽孔没落图）")
            metrics["slot_len_mm"] = [round(f["center_dist"] + (f["dia"] or 0), 3)
                                      for f in slots_found]
            metrics["slot_wide_mm"] = [f["dia"] for f in slots_found] if slots_found else []
            add("挂槽", slot_ok, "；".join(slot_detail))

    # 6. 板子尺寸 / 画稿是否被切
    # Gerber 坐标带画布原点偏移（板子放在 (origin, origin)），校验一律换回板内坐标
    mode = expect.get("outline_mode", "rect")
    art = expect.get("art_bbox")
    origin = float(expect.get("origin_mm", 0.0))
    if ob:
        ob_l = (ob[0] - origin, ob[1] - origin, ob[2] - origin, ob[3] - origin)
        w = ob_l[2] - ob_l[0]
        h = ob_l[3] - ob_l[1]
        ew = float(expect.get("board_w", 0.0))
        eh = float(expect.get("board_h", 0.0))
        metrics["board_size_mm"] = [round(w, 3), round(h, 3)]
        if mode == "contour" and art:
            # 异形板框沿画稿主体外形走，画稿四角的空白本来就不该有板，
            # 所以判据不是"兜住画稿矩形"，而是：不超板界 + 完整兜住铜。
            inside = (ob_l[0] >= -0.5 and ob_l[1] >= -0.5
                      and ob_l[2] <= ew + 0.5 and ob_l[3] <= eh + 0.5)
            cb = copper.bbox()
            covers = True
            if cb:
                cbl = (cb[0] - origin, cb[1] - origin, cb[2] - origin, cb[3] - origin)
                covers = (ob_l[0] <= cbl[0] + 0.2 and ob_l[1] <= cbl[1] + 0.2
                          and ob_l[2] >= cbl[2] - 0.2 and ob_l[3] >= cbl[3] - 0.2)
            add("板框外形", inside and covers,
                f"实际 {w:.2f}x{h:.2f}mm（板 {ew:.2f}x{eh:.2f}）；"
                f"{'不超出板界' if inside else f'超出板界 {ob_l}'}、"
                f"{'完整兜住铜区' if covers else '切到铜区'}")
            # 板框"在正确的位置"不等于"造得出来"：细颈会在锣边或拿取时断，
            # 凹口窄于锣刀直径的地方成品必被铣成圆角。而且这条查的是落盘的设计值，
            # 不是 Gerber 反推——板框只要被 EDA 接受，Gerber 里就一定长得一样，
            # 真正会翻车的只有"设计本身不可制造"，所以在设计侧拦。
            oc = expect.get("outline_check") or {}
            if oc:
                errs = [i for i in oc.get("issues") or [] if i.get("level") == "error"]
                warns = [i for i in oc.get("issues") or [] if i.get("level") == "warn"]
                neck = oc.get("min_neck_mm")
                tight = int(oc.get("tight_concaves") or 0)
                detail = (f"{oc.get('vertex_count')} 点、面积 {oc.get('area_mm2')}mm²、"
                          f"最窄 {neck}mm、紧凹口 {tight} 处")
                if errs:
                    detail += "；不合法：" + "；".join(i.get("message", "") for i in errs)
                elif warns:
                    detail += "；" + "；".join(i.get("message", "") for i in warns)
                add("板框可制造", not errs, detail)
        else:
            ok = abs(w - ew) <= 0.6 and abs(h - eh) <= 0.6
            add("板子尺寸", ok, f"实际 {w:.2f}x{h:.2f}mm，设计 {ew:.2f}x{eh:.2f}mm")
    else:
        add("板子尺寸", False, "无法取板框包围盒")

    # 7. 形状完整性：区域数只能当参考，硬证据是落图阶段有没有报失败
    #    批量落图把多个子路径写进同一个 complexPolygon，Gerber 会把相邻
    #    形状并成同一区域，因此区域数总是少于设计形状数——这不是丢失。
    exp_shapes = int(expect.get("shapes") or 0)
    failed = int(expect.get("place_failed") or 0)
    exp_area = float(expect.get("copper_area_mm2") or 0)
    got_area = copper.area()
    metrics["copper_area_mm2"] = round(got_area, 3)
    if exp_shapes:
        got = len(copper.regions)
        ok = failed == 0
        detail = f"提交 {exp_shapes} 个，落图失败 {failed}，Gerber 铜区域 {got}"
        if exp_area > 0:
            # 区域数不是可靠指标（相邻形状会被并进同一 region，实测 10 并成 3），
            # 面积对得上才能证明"图案一个没少"。
            ratio = got_area / exp_area
            # 只允许"少"，不允许"多"：轮廓简化会丢少量细节（实测 95~96%），
            # 但铜面积**虚增**必然是孔洞没被扣掉——八角盘实测 424.5 -> 487.8mm²
            # （115%），太极内腔整个变成实心金块。那是图案错，不是简化误差。
            ok = ok and 0.88 <= ratio <= 1.03
            detail += f"，铜面积 {got_area:.1f}/{exp_area:.1f}mm²（{ratio * 100:.0f}%）"
            if ratio > 1.03:
                detail += "；偏大多为封闭空腔被填实，检查 --hole-slit-mm"
        add("形状完整", ok,
            detail + "；区域数少于设计值属正常（相邻形状并区）")
    else:
        add("形状完整", bool(copper.regions), f"铜区域 {len(copper.regions)}")

    ok_all = all(c["ok"] for c in checks)
    return {"ok": ok_all, "checks": checks, "metrics": metrics}


def verify_to_text(report: dict) -> str:
    lines = ["【出厂自检】" + ("全部通过，可直接下单" if report["ok"] else "存在未通过项，先修再下单")]
    for c in report["checks"]:
        lines.append(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['name']}：{c['detail']}")
    return "\n".join(lines)


def write_verify(out_dir: str | Path, report: dict) -> Path:
    p = Path(out_dir).expanduser() / "verify.json"
    p.write_text(json.dumps({**report, "summary": verify_to_text(report)},
                            ensure_ascii=False, indent=2), encoding="utf-8")
    return p

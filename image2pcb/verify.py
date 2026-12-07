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
NPTH_NAME = "Drill_NPTH_Through.DRL"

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

    missing = [v for v in list(LAYER_FILES.values()) + [NPTH_NAME] if v not in names]
    add("层齐全", not missing,
        "GTL/GTS/GKO/NPTH 全部存在" if not missing else f"缺少 {missing}")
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
    drill = zf.read(NPTH_NAME).decode("utf-8", "replace")
    is_npth = "NON_PLATED" in drill
    tools = {t: float(d) for t, d in _TOOL_RE.findall(drill)}
    hits = [ln for ln in drill.splitlines() if _XY_RE.match(ln.strip())]
    exp_holes = expect.get("holes") or []
    metrics["npth_tools"] = tools
    metrics["npth_count"] = len(hits)
    if not exp_holes:
        add("挂孔", is_npth and not hits, f"设计不要求挂孔；实际 {len(hits)} 个")
    else:
        dia_ok = True
        detail_d = []
        for d in sorted({h["d"] for h in exp_holes}):
            near = [v for v in tools.values() if abs(v - d) <= 0.08]
            detail_d.append(f"设计 {d}mm -> 实际 {sorted(tools.values())}")
            dia_ok = dia_ok and bool(near)
        add("挂孔", is_npth and len(hits) == len(exp_holes) and dia_ok,
            f"NPTH={is_npth}，孔数 {len(hits)}/{len(exp_holes)}；" + "；".join(detail_d))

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
            # 异形板框本来就小于外接矩形：只校验"不超板"且"兜住画稿"
            inside = (ob_l[0] >= -0.5 and ob_l[1] >= -0.5
                      and ob_l[2] <= ew + 0.5 and ob_l[3] <= eh + 0.5)
            covers = (ob_l[0] <= art[0] + 0.5 and ob_l[1] <= art[1] + 0.5
                      and ob_l[2] >= art[2] - 0.5 and ob_l[3] >= art[3] - 0.5)
            add("板框外形", inside and covers,
                f"实际 {w:.2f}x{h:.2f}mm（板 {ew:.2f}x{eh:.2f}）；"
                f"{'不超出板界' if inside else f'超出板界 {ob_l}'}、"
                f"{'完整兜住画稿' if covers else f'切到画稿 art={art}'}")
        else:
            ok = abs(w - ew) <= 0.6 and abs(h - eh) <= 0.6
            add("板子尺寸", ok, f"实际 {w:.2f}x{h:.2f}mm，设计 {ew:.2f}x{eh:.2f}mm")
    else:
        add("板子尺寸", False, "无法取板框包围盒")

    # 7. 形状完整性：落图区域数不能明显少于设计形状数
    exp_shapes = int(expect.get("shapes") or 0)
    if exp_shapes:
        got = len(copper.regions)
        add("形状完整", got >= exp_shapes * 0.98,
            f"铜区域 {got} / 设计形状 {exp_shapes}")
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

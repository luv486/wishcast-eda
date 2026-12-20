# -*- coding: utf-8 -*-
"""离线重排预览 + 自动目检：拿真机回读的元件几何，跑布线器，画出"改前/改后"对比图。

为什么需要它：真机改一次要建云端工程（当前客户端建工程不可用时就没法看图），
而布线器是纯函数，可以在本地用**真实引脚坐标 + 真实本体框**重跑，几秒钟出图。

用法:
    # 改后（当前工作区 router.js）
    python tools/sch_probe/plan_preview.py <dump.json> --out D:/ai_work/tmp/sch_prev/after.png
    # 改前（指定另一份 router.js，例如 git show HEAD:wishcast/router.js > old.js）
    python tools/sch_probe/plan_preview.py <dump.json> --router old.js --out .../before.png
    # 连带重排：用 wishcast/layout.js 重新装箱后再布线（验证"加大元件间距"的效果）
    python tools/sch_probe/plan_preview.py <dump.json> --relayout --wish "USB 转串口小板" --out .../relay.png

输出:
    <out>.png   预览图（元件本体框 + 引脚 + 导线 + 网络符号 + 标签文字盒）
    <out>.json  布线计划 + 目检统计（重叠 / 交叉 / 贴引脚）
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/py_site-packages")
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

REPO = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(REPO))
NODE_RUNNER = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const R = (new Function(src + '\nreturn WISHCAST_ROUTER;'))();
const input = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const out = R.planRoutes(input);
process.stdout.write(JSON.stringify(out));
"""

# 布局装箱单独一个 runner：layout.js 和 router.js 是两份独立源码
NODE_LAYOUT = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const L = (new Function(src + '\nreturn WISHCAST_LAYOUT;'))();
const input = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const out = L.pack(input.items, input.page, input.opts || {});
process.stdout.write(JSON.stringify(out));
"""

# 自动摆向（pickRot）：与真机模板同一份 layout.js 规则
NODE_PICKROT = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const L = (new Function(src + '\nreturn WISHCAST_LAYOUT;'))();
const inp = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
process.stdout.write(JSON.stringify(inp.map((pins) => L.pickRot(pins))));
"""


def apply_auto_rot(payload: dict, layout_js: Path, tmp: Path) -> dict:
    """模拟真机的自动摆向（layout.js pickRot）：SW 在左/IN 在右的功率芯片转 180°。

    真机上旋转由 add({rotation: 180}) 完成，引脚绝对坐标由 EDA 回读；
    离线预览要看到同一张图，就必须把符号几何（引脚相对坐标/本体框/出脚边）
    一起按 180° 变换，否则布线器拿到的还是未旋转的引脚。
    """
    in_json = tmp / "pickrot_in.json"
    in_json.write_text(json.dumps([c.get("pins") or [] for c in payload["components"]],
                                  ensure_ascii=False), encoding="utf-8")
    runner = tmp / "pickrot_runner.js"
    runner.write_text(NODE_PICKROT, encoding="utf-8")
    p = subprocess.run(["node", str(runner), str(layout_js), str(in_json)],
                       capture_output=True, text=True, encoding="utf-8")
    if p.returncode != 0:
        raise SystemExit("node 跑 pickRot 失败：\n" + p.stderr[:2000])
    rots = json.loads(p.stdout)
    # 升压整流二极管（A 接 SW、K 接非地输出轨）同样转 180°：与 backends._diode_rot
    # 同一规则，否则离线预览画的是未旋转的 D1，看不到"零交叉三树"的效果。
    pin_net = {}
    for n in payload.get("nets") or []:
        for p in n.get("pins") or []:
            pin_net[(p.get("ref"), str(p.get("pinNumber")))] = n.get("net")
    for i, c in enumerate(payload["components"]):
        if rots[i] == 180:
            continue
        by_name = {str(p.get("pinName") or "").upper(): p for p in (c.get("pins") or [])}
        pa, pk = by_name.get("A"), by_name.get("K")
        if not pa or not pk:
            continue
        a_net = pin_net.get((c["ref"], str(pa.get("pinNumber"))))
        k_net = pin_net.get((c["ref"], str(pk.get("pinNumber"))))
        if a_net == "SW" and k_net and k_net not in ("SW", "GND"):
            rots[i] = 180
    side_flip = {"left": "right", "right": "left", "top": "bottom", "bottom": "top"}
    for c, r in zip(payload["components"], rots):
        if r != 180:
            continue
        cx, cy = c["x"], c["y"]
        for pin in c["pins"]:
            dx, dy = pin["x"] - cx, pin["y"] - cy
            pin["x"], pin["y"] = cx - dx, cy - dy
            sd = str(pin.get("side") or "").lower()
            if sd in side_flip:
                pin["side"] = side_flip[sd]
        b = c.get("bbox")
        if b:
            c["bbox"] = {"x1": 2 * cx - b["x2"], "y1": 2 * cy - b["y2"],
                         "x2": 2 * cx - b["x1"], "y2": 2 * cy - b["y1"]}
        c["rot"] = 180
    return payload


def run_layout(layout_js: Path, items: list, page: dict, opts: dict, tmp: Path) -> dict:
    in_json = tmp / "layout_in.json"
    in_json.write_text(json.dumps({"items": items, "page": page, "opts": opts},
                                  ensure_ascii=False), encoding="utf-8")
    runner = tmp / "layout_runner.js"
    runner.write_text(NODE_LAYOUT, encoding="utf-8")
    p = subprocess.run(["node", str(runner), str(layout_js), str(in_json)],
                       capture_output=True, text=True, encoding="utf-8")
    if p.returncode != 0:
        raise SystemExit("node 跑布局装箱失败：\n" + p.stderr[:2000])
    return json.loads(p.stdout)


def relayout(payload: dict, grp_of: dict, tmp: Path, order: list | None = None,
             layout_js: Path | None = None, opts: dict | None = None) -> dict:
    """按 layout.js 重新装箱，并把位移同步到引脚与本体框。

    分组必须用真机同一份规则（LcedaBackend._dev_group），不能在预览里另写启发式：
    预览一旦和真机分组不一致，看图得出的结论就是假的。
    顺序同理——真机传给 pack 的是 BOM 顺序（本身就是信号流向），
    dump 的回读顺序是任意的；按 dump 顺序装箱会把流向排反，交叉数就白涨了。
    """
    layout_js = layout_js or (REPO / "wishcast" / "layout.js")
    if order:
        rank = {r: i for i, r in enumerate(order)}
        comps = sorted(payload["components"], key=lambda c: rank.get(c["ref"], 10 ** 6))
    else:
        comps = list(payload["components"])
    items = []
    for c in comps:
        pts = [(p["x"], p["y"]) for p in c["pins"]]
        b = c.get("bbox")
        xs = [x for x, _ in pts] + ([b["x1"], b["x2"]] if b else [])
        ys = [y for _, y in pts] + ([b["y1"], b["y2"]] if b else [])
        # w/h/minX/minY 是"含引脚外框"相对元件原点的尺寸与偏移
        minX, minY = min(xs) - c["x"], min(ys) - c["y"]
        items.append({"ref": c["ref"], "grp": grp_of.get(c["ref"], 1),
                      "w": max(xs) - min(xs), "h": max(ys) - min(ys),
                      "minX": minX, "minY": minY})
    page = payload.get("page") or {"w": 1169, "h": 826}
    lay = run_layout(layout_js, items, page, opts or {"grid": payload.get("grid", 5)}, tmp)
    for c, it in zip(comps, lay["items"]):
        dx, dy = it["x"] - c["x"], it["y"] - c["y"]
        c["x"], c["y"] = it["x"], it["y"]
        for p in c["pins"]:
            p["x"] += dx
            p["y"] += dy
        if c.get("bbox"):
            b = c["bbox"]
            c["bbox"] = {"x1": b["x1"] + dx, "y1": b["y1"] + dy,
                         "x2": b["x2"] + dx, "y2": b["y2"] + dy}
    # 装箱后把顺序也写回去：布线器看到的元件顺序要和真机一致
    payload["components"] = comps
    payload["_relayout"] = {"groups": lay.get("groups"), "centered": lay.get("centered"),
                            "warn": lay.get("warn"), "rowsBottom": lay.get("rowsBottom"),
                            "order": [c["ref"] for c in comps]}
    return payload


def groups_from_wish(wish: str) -> tuple[dict, list]:
    """离线重建 BOM 并用真机的 _layout_plan 求分组与顺序（纯电源板信号流分组同源）。"""
    from wishcast.parser import parse_wish
    from wishcast.design import build_bom
    from wishcast.backends import LcedaBackend
    bom = build_bom(parse_wish(wish))
    return LcedaBackend._layout_plan(bom)


def route_segs(r: dict) -> list:
    """把一条 route 统一成 [((x1,y1),(x2,y2)), ...]：老路径是 points 点链，
    多脚 T 形干线树（bus）直接给 segments 扁平段列表、points 为空。"""
    segs = r.get("segments")
    if segs:
        return [((s[0], s[1]), (s[2], s[3])) for s in segs]
    pts = r.get("points") or []
    return [((pts[i][0], pts[i][1]), (pts[i + 1][0], pts[i + 1][1]))
            for i in range(len(pts) - 1)]


def build_input(dump: dict) -> dict:
    comps = []
    for c in dump.get("comps", []):
        if not c.get("pins"):
            continue
        comps.append({
            "ref": c["designator"],
            "x": c.get("x"), "y": c.get("y"),
            "bbox": c.get("body"),
            "pins": [{"pinNumber": p["pinNumber"], "pinName": p.get("pinName", ""),
                      "x": p["x"], "y": p["y"], "side": p.get("side")} for p in c["pins"]],
        })
    nets = {}
    for entry in dump.get("netlist", []):
        dg = entry.get("designator")
        for pn, net in (entry.get("pins") or {}).items():
            if not net:
                continue
            nets.setdefault(net, []).append({"ref": dg, "pinNumber": pn})
    return {"components": comps,
            "nets": [{"net": n, "pins": p} for n, p in sorted(nets.items())],
            "grid": 5, "stub": 20, "page": {"w": 1169, "h": 826}}


def run_router(router_js: Path, payload: dict, tmp: Path) -> dict:
    in_json = tmp / "router_in.json"
    in_json.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    runner = tmp / "runner.js"
    runner.write_text(NODE_RUNNER, encoding="utf-8")
    p = subprocess.run(["node", str(runner), str(router_js), str(in_json)],
                       capture_output=True, text=True, encoding="utf-8")
    if p.returncode != 0:
        raise SystemExit("node 跑布线器失败：\n" + p.stderr[:2000])
    return json.loads(p.stdout)


# ---------------- 目检 ----------------
FLAG_GEO = {"gnd": {"len": 20, "hw": 10, "far": 29}, "pwr": {"len": 10, "hw": 5, "far": 18}}
MIN_PIN_DIST = 40


def flag_dir(rot, kind):
    r = (rot + 180) % 360 if kind == "pwr" else rot
    return {0: (0, -1), 90: (-1, 0), 180: (0, 1), 270: (1, 0)}[r]


def flag_box(x, y, rot, kind, net):
    g = FLAG_GEO.get(kind, FLAG_GEO["gnd"])
    d = flag_dir(rot, kind)
    # 与 router.js flagBox 一致：文字半宽按 probe_flag_text 实测取 2.5/字
    cross = max(g["hw"], 2.5 * len(net or ""))
    if d[0] > 0:
        return (x, y - cross, x + g["far"], y + cross)
    if d[0] < 0:
        return (x - g["far"], y - cross, x, y + cross)
    if d[1] > 0:
        return (x - cross, y, x + cross, y + g["far"])
    return (x - cross, y - g["far"], x + cross, y)


def label_box(x, y, n, vertical):
    w = 4 + 3.4 * n
    if vertical:
        return (x - 9, y - 1, x + 1, y + w)
    return (x - 1, y - 2, x + w, y + 9)


def hit(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def seg_hits_box(a, b, bx):
    """正交段是否穿过盒子**内部**（贴边不算，与 router.js segHitsBox 一致）。"""
    if a[1] == b[1]:
        if a[1] <= bx[1] or a[1] >= bx[3]:
            return False
        return max(a[0], b[0]) > bx[0] and min(a[0], b[0]) < bx[2]
    if a[0] == b[0]:
        if a[0] <= bx[0] or a[0] >= bx[2]:
            return False
        return max(a[1], b[1]) > bx[1] and min(a[1], b[1]) < bx[3]
    return False


def seg_vertical_at(pts, xy):
    for i in range(len(pts) - 1):
        (x1, y1), (x2, y2) = pts[i], pts[i + 1]
        if x1 == x2 and xy[0] == x1 and min(y1, y2) <= xy[1] <= max(y1, y2):
            return True
    return False


def cross(a, b, c, d):
    if a[1] == b[1] and c[0] == d[0]:
        return min(a[0], b[0]) < c[0] < max(a[0], b[0]) and min(c[1], d[1]) < a[1] < max(c[1], d[1])
    if a[0] == b[0] and c[1] == d[1]:
        return min(c[0], d[0]) < a[0] < max(c[0], d[0]) and min(a[1], b[1]) < c[1] < max(a[1], b[1])
    return False


def lint(plan: dict, payload: dict) -> dict:
    comps = payload["components"]
    pins = [(p["x"], p["y"]) for c in comps for p in c["pins"]]
    boxes = [(c["ref"], (c["bbox"]["x1"], c["bbox"]["y1"], c["bbox"]["x2"], c["bbox"]["y2"]))
             for c in comps if c.get("bbox")]
    issues = {"label_over_label": [], "label_over_flag": [], "label_over_comp": [],
              "flag_over_comp": [], "flag_over_flag": [], "near_pin": [],
              "wire_cross": [], "wire_over_pin": [], "wire_over_flag": []}
    flags = [(f["net"], flag_box(f["x"], f["y"], f["rotation"], f["kind"], f["net"]),
              f["x"], f["y"]) for f in plan.get("flags", [])]
    labels = []
    for r in plan.get("routes", []):
        if not r.get("label"):
            continue
        v = False if r.get("segments") else seg_vertical_at(r.get("points") or [], r["label"])
        labels.append((r["net"], label_box(r["label"][0], r["label"][1], len(r["net"]), v),
                       r["label"][0], r["label"][1]))
    for i, (n1, b1, _, _) in enumerate(labels):
        for n2, b2, _, _ in labels[i + 1:]:
            if hit(b1, b2):
                issues["label_over_label"].append([n1, n2])
        for fn, fb, _, _ in flags:
            if hit(b1, fb):
                issues["label_over_flag"].append([n1, fn])
        for ref, cb in boxes:
            if hit(b1, cb):
                issues["label_over_comp"].append([n1, ref])
        for px, py in pins:
            if (px - b1[0] - 0) ** 2 + (py - b1[1]) ** 2 < 0:
                pass
    for i, (n1, b1, x1, y1) in enumerate(flags):
        for n2, b2, _, _ in flags[i + 1:]:
            if hit(b1, b2):
                issues["flag_over_flag"].append([n1, n2])
        for ref, cb in boxes:
            if hit(b1, cb):
                issues["flag_over_comp"].append([n1, ref])
    for n, b, x, y in labels + flags:
        for px, py in pins:
            if (px - x) ** 2 + (py - y) ** 2 < MIN_PIN_DIST ** 2:
                issues["near_pin"].append([n, px, py])
    segs = []
    for r in plan.get("routes", []):
        for a, b in route_segs(r):
            segs.append((r["net"], a, b))
    # 导线从异网符号（含它的网络名文字）框内部穿过：读图时会以为那条线被这个符号命名了
    for n, a, b in segs:
        for fn, fb, fx, fy in flags:
            if fn == n:
                continue
            if seg_hits_box(a, b, fb):
                issues["wire_over_flag"].append([n, fn])
    for i, (n1, a1, b1) in enumerate(segs):
        for n2, a2, b2 in segs[i + 1:]:
            if n1 == n2:
                continue
            if cross(a1, b1, a2, b2):
                issues["wire_cross"].append([n1, n2])
    # 导线压到别的网络的引脚
    pin_net = {}
    for net in payload["nets"]:
        for p in net["pins"]:
            pin_net[(p["ref"], str(p["pinNumber"]))] = net["net"]
    for c in comps:
        for p in c["pins"]:
            pn = pin_net.get((c["ref"], str(p["pinNumber"])))
            for n, a, b in segs:
                if n == pn:
                    continue
                if a[1] == b[1] and abs(p["y"] - a[1]) < 2 and min(a[0], b[0]) - 2 < p["x"] < max(a[0], b[0]) + 2:
                    issues["wire_over_pin"].append([n, c["ref"], p["pinNumber"]])
                if a[0] == b[0] and abs(p["x"] - a[0]) < 2 and min(a[1], b[1]) - 2 < p["y"] < max(a[1], b[1]) + 2:
                    issues["wire_over_pin"].append([n, c["ref"], p["pinNumber"]])
    return {k: {"count": len(v), "items": v[:12]} for k, v in issues.items()}


# ---------------- 渲染 ----------------
S = 2.0
PAD = 20


def render(plan: dict, payload: dict, out_png: Path, title: str):
    W, H = 1169, 826
    im = Image.new("RGB", (int(W * S), int(H * S)), (255, 255, 255))
    d = ImageDraw.Draw(im)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 11)
        font_s = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 9)
        font_t = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 15)
    except Exception:
        font = font_s = font_t = ImageFont.load_default()

    def P(x, y):
        return ((x + PAD) * S, (H - y + PAD) * S)

    d.rectangle([P(0, H)[0], P(0, H)[1], P(W, 0)[0], P(W, 0)[1]], outline=(150, 150, 150))
    d.text((P(10, H - 10)[0], P(10, H - 10)[1]), title, fill=(0, 0, 0), font=font_t)

    # 元件
    for c in payload["components"]:
        b = c.get("bbox")
        if b:
            d.rectangle([P(b["x1"], b["y2"])[0], P(b["x1"], b["y2"])[1],
                         P(b["x2"], b["y1"])[0], P(b["x2"], b["y1"])[1]],
                        outline=(150, 40, 40), width=2)
            d.text(P(b["x1"], b["y2"] + 12), c["ref"], fill=(150, 40, 40), font=font)
        for p in c["pins"]:
            px, py = P(p["x"], p["y"])
            d.ellipse([px - 3, py - 3, px + 3, py + 3], fill=(120, 120, 120))
            side = (p.get("side") or "").lower()
            if side == "right":
                d.text(P(p["x"] - 4 - 6 * len(p["pinName"] or ""), p["y"] + 3), p["pinName"],
                       fill=(90, 90, 90), font=font_s)
            elif side == "left":
                d.text(P(p["x"] + 4, p["y"] + 3), p["pinName"], fill=(90, 90, 90), font=font_s)
            else:
                d.text(P(p["x"] + 3, p["y"] + 3), p["pinName"], fill=(90, 90, 90), font=font_s)

    # 导线
    for r in plan.get("routes", []):
        for a, b in route_segs(r):
            d.line([P(a[0], a[1]), P(b[0], b[1])], fill=(0, 130, 60), width=2)

    # 符号
    for f in plan.get("flags", []):
        g = FLAG_GEO.get(f["kind"], FLAG_GEO["gnd"])
        dd = flag_dir(f["rotation"], f["kind"])
        x, y = f["x"], f["y"]
        if dd[0]:
            x2, y2 = x + dd[0] * g["len"], y
            d.line([P(x, y), P(x2, y2)], fill=(180, 30, 30), width=2)
            for k, hw in ((0.35, g["hw"]), (0.6, g["hw"] * 0.6), (0.85, g["hw"] * 0.3)):
                cx = x + dd[0] * g["len"] * k
                d.line([P(cx, y - hw), P(cx, y + hw)], fill=(180, 30, 30), width=2)
        else:
            x2, y2 = x, y + dd[1] * g["len"]
            d.line([P(x, y), P(x2, y2)], fill=(180, 30, 30), width=2)
            for k, hw in ((0.35, g["hw"]), (0.6, g["hw"] * 0.6), (0.85, g["hw"] * 0.3)):
                cy = y + dd[1] * g["len"] * k
                d.line([P(x - hw, cy), P(x + hw, cy)], fill=(180, 30, 30), width=2)
        fb = flag_box(x, y, f["rotation"], f["kind"], f["net"])
        d.rectangle([P(fb[0], fb[3])[0], P(fb[0], fb[3])[1], P(fb[2], fb[1])[0], P(fb[2], fb[1])[1]],
                    outline=(230, 160, 160))
        tc = (x + dd[0] * (g["far"] - 4), y + dd[1] * (g["far"] - 4))
        d.text(P(tc[0] - 3 * len(f["net"]), tc[1] - 5), f["net"], fill=(30, 60, 200), font=font_s)

    # 标签
    for r in plan.get("routes", []):
        if not r.get("label"):
            continue
        x, y = r["label"]
        v = False if r.get("segments") else seg_vertical_at(r.get("points") or [], r["label"])
        lb = label_box(x, y, len(r["net"]), v)
        d.rectangle([P(lb[0], lb[3])[0], P(lb[0], lb[3])[1], P(lb[2], lb[1])[0], P(lb[2], lb[1])[1]],
                    outline=(160, 190, 240))
        d.text(P(lb[0] + 1, lb[3] - 2), r["net"], fill=(30, 60, 200), font=font_s)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    im.save(out_png)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dump")
    ap.add_argument("--router", default=str(REPO / "wishcast" / "router.js"))
    ap.add_argument("--out", default="D:/ai_work/tmp/sch_prev/plan.png")
    ap.add_argument("--title", default="")
    ap.add_argument("--relayout", action="store_true",
                    help="用 wishcast/layout.js 重新装箱后再布线")
    ap.add_argument("--wish", default="",
                    help="--relayout 时用于重建 BOM 取功能分组（必须与该 dump 同源）")
    ap.add_argument("--gap-x", type=int, default=None, help="覆盖 gapX（默认用 layout.js 的 150）")
    ap.add_argument("--group-gap", type=int, default=None, help="覆盖 groupGap")
    ap.add_argument("--layout", default=str(REPO / "wishcast" / "layout.js"))
    ap.add_argument("--bus", action="store_true", help="启用多脚网络 T 形干线真实连线")
    ap.add_argument("--auto-rot", action="store_true",
                    help="模拟功率芯片自动旋转 180°（layout.js pickRot；真机已启用）")
    ap.add_argument("--anchor", action="store_true",
                    help="重排时启用 anchorRows：附属行左端对齐首行主芯片左缘")
    ap.add_argument("--gap-y", type=int, default=None, help="覆盖 gapY（默认 60）")
    ap.add_argument("--reserve", action="store_true",
                    help="重排时保留左下角设计说明避让区（同生成模板）")
    args = ap.parse_args()

    dump = json.loads(Path(args.dump).read_text(encoding="utf-8"))
    payload = build_input(dump)
    if args.bus:
        payload["busWiring"] = True
    tmp = Path("D:/ai_work/tmp/sch_prev")
    tmp.mkdir(parents=True, exist_ok=True)
    if args.auto_rot:
        payload = apply_auto_rot(payload, Path(args.layout), tmp)
    if args.relayout:
        if not args.wish:
            raise SystemExit("--relayout 需要 --wish（分组必须来自真机同一份 _layout_plan）")
        opts = {"grid": payload.get("grid", 5)}
        if args.reserve:
            opts["reserve"] = [{"x1": 40, "y1": 40, "x2": 420, "y2": 255}]
        if args.gap_x is not None:
            opts["gapX"] = args.gap_x
        if args.group_gap is not None:
            opts["groupGap"] = args.group_gap
        if args.anchor:
            opts["anchorRows"] = True
        if args.gap_y is not None:
            opts["gapY"] = args.gap_y
        grp_of, order = groups_from_wish(args.wish)
        missing = [c["ref"] for c in payload["components"] if c["ref"] not in grp_of]
        if missing:
            raise SystemExit("BOM 里没有这些位号，分组无法确定：" + ", ".join(missing))
        payload = relayout(payload, grp_of, tmp, order, Path(args.layout), opts)
    plan = run_router(Path(args.router), payload, tmp)
    out_png = Path(args.out)
    title = args.title or ("预览：" + Path(args.router).name)
    render(plan, payload, out_png, title)
    issues = lint(plan, payload)
    report = {"router": str(args.router), "relayout": payload.get("_relayout"),
              "stats": plan.get("stats"), "skipped": plan.get("skipped"),
              "lint": issues, "png": str(out_png)}
    out_png.with_suffix(".json").write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
    print(json.dumps({"stats": plan.get("stats"),
                      "relayout": payload.get("_relayout"),
                      "lint": {k: v["count"] for k, v in issues.items()},
                      "png": str(out_png)}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

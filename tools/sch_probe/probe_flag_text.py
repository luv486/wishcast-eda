# -*- coding: utf-8 -*-
"""探针：量网络符号（net flag）**网络名文字**的真实占位，8 个方向 × 2 种名字长度。

为什么需要它：
  早先的 flagBox 假设"网络名文字沿符号方向横排、远端之外"，真机导出图否掉了这个假设——
  符号水平朝外时，文字是**竖排**的（旋转 90°），会向下延伸到相邻引脚那一行，
  实测 CH340 板 B4A9 的 VBUS 文字压到了下面 B5 的 CC_2 长线上。
  观感模型错了，避让就等于没做，所以必须按实测重写。

做法：在一个**已有**工程里孤立摆放 16 个符号（Ground/Power × rot 0/90/180/270 ×
名字 2 字/8 字），另画两条已知坐标的长导线做标定，导出 PNG，由 Python 按颜色量出
每个符号文字的包围盒并换算回原理图单位。

为什么不自己建工程：createProject 在无界面会话里会间歇性报
`Cannot read properties of undefined (reading 'username')`，探针不该被它卡住。

用法:
    python tools/sch_probe/probe_flag_text.py [--project UUID] [out_dir]
输出:
    <out_dir>/flag_text.png   导出图
    <out_dir>/flag_text.json  每个符号的 {type, net, rot, x, y, textBox(相对锚点, 原理图单位)}
"""
import argparse
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/py_site-packages")
sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

from wishcast.backends import LcedaBackend  # noqa: E402

DEFAULT_PROJECT = "ff4475ffd1a14ba2a518cffdd3580504"   # 之前探针留下的空工程

COLS = [0, 90, 180, 270]
ROWS = [("Ground", "AB"), ("Ground", "ABCDEFGH"), ("Power", "AB"), ("Power", "ABCDEFGH")]
ORIGIN_X, ORIGIN_Y = 200, 200
STEP_X, STEP_Y = 180, 180
# 标定导线：一条长横线、一条长竖线，端点坐标已知。
# 必须远离符号出线（rot=0 的出线会往下伸 40），否则会并进同一个连通域，标定就偏了。
CAL_H = ((200, 60), (1000, 60))
CAL_V = ((1120, 60), (1120, 700))

CODE = r"""
const out = { steps: [] };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'ok' in r && 'value' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 300);
const b64Of = async (blob) => {
  const buf = new Uint8Array(await blob.arrayBuffer());
  let bin = ''; const CH = 0x8000;
  for (let i = 0; i < buf.length; i += CH) bin += String.fromCharCode.apply(null, buf.subarray(i, i + CH));
  return btoa(bin);
};
try {
  const uuid = %PROJECT%;
  out.projectUuid = uuid;
  let opened = false;
  for (let a = 0; a < 5 && !opened; a++) {
    try { await eda.dmt_Project.openProject(uuid); } catch (e) { out.openErr = errStr(e); }
    for (let i = 0; i < 10; i++) {
      try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
      await sleep(800);
    }
    if (!opened) await sleep(1500);
  }
  if (!opened) { out.error = '工程打不开'; return out; }

  let schList = [];
  for (let i = 0; i < 18 && !schList.length; i++) {
    try { const si = await eda.dmt_Schematic.getAllSchematicsInfo(); if (si && si.length) { schList = si; break; } }
    catch (e) {}
    await sleep(700);
  }
  if (!schList.length) { out.error = '没有原理图'; return out; }
  const sch0 = schList[0];
  const page0 = (sch0.page && sch0.page[0]) || null;
  const base = { projectId: uuid, schematicName: sch0.name, pageName: page0 ? page0.name : null };
  out.page = { schematicName: sch0.name, pageName: page0 ? page0.name : null, pageUuid: page0 ? page0.uuid : null };
  const tree = await eda.dmt_EditorControl.getSplitScreenTree();
  await eda.dmt_EditorControl.openDocument(page0.uuid, (tree && tree.id) || null);
  await eda.dmt_EditorControl.waitForDocumentReady(page0.uuid, 25000);
  out.steps.push('openPage');

  // 先清场：探针要能反复跑，页面里不能留上次的东西（会污染标定与测量窗口）
  out.stage = 'clear';
  try {
    const raw = peelVal(await eda.sch_Document.getElementsInRegion(Object.assign({}, base, {
      region: { minX: -500, minY: -500, maxX: 2000, maxY: 1500 } })));
    const arr = Array.isArray(raw) ? raw : ((raw && (raw.elements || raw.items)) || []);
    const ids = { comp: [], wire: [], attr: [] };
    for (const e of arr) {
      const t = String(e.type || e.kind || '');
      const id = e.primitiveId || e.id || null;
      if (!id) continue;
      if (/Wire/i.test(t)) ids.wire.push(id);
      else if (/Label|Attribute/i.test(t)) ids.attr.push(id);
      else if (/Component|NetFlag/i.test(t)) ids.comp.push(id);
    }
    out.clearCounts = { comp: ids.comp.length, wire: ids.wire.length, attr: ids.attr.length };
    if (ids.wire.length) { try { await eda.sch_PrimitiveWire.delete(ids.wire); } catch (e) { out.clearErr = errStr(e); } }
    if (ids.comp.length) { try { await eda.sch_PrimitiveComponent.delete(ids.comp); } catch (e) { out.clearErr = (out.clearErr || '') + errStr(e); } }
    if (ids.attr.length) { try { await eda.sch_PrimitiveAttribute.delete(ids.attr); } catch (e) { out.clearErr = (out.clearErr || '') + errStr(e); } }
    try { await eda.sch_Document.save(); } catch (e) {}
    await sleep(800);
  } catch (e) { out.clearStageErr = errStr(e); }
  out.steps.push('clear');

  // 标定导线
  const cal = %CAL%;
  for (const seg of cal) {
    try { await eda.sch_PrimitiveWire.create([seg[0][0], seg[0][1], seg[1][0], seg[1][1]], ''); }
    catch (e) { out.calErr = (out.calErr || '') + errStr(e) + ';'; }
  }

  const made = [];
  const cols = %COLS%;
  const rows = %ROWS%;
  for (let r = 0; r < rows.length; r++) {
    for (let c = 0; c < cols.length; c++) {
      const x = %OX% + c * %SX%, y = %OY% + r * %SY%;
      const rot = cols[c];
      const type = rows[r][0], net = rows[r][1];
      // 导线往"来路"方向画 40 单位，模拟引脚出线（决定符号的 dir）
      const back = { 0: [0, -40], 90: [-40, 0], 180: [0, 40], 270: [40, 0] }[rot];
      try { await eda.sch_PrimitiveWire.create([x, y, x + back[0], y + back[1]], ''); }
      catch (e) { out.wireErr = (out.wireErr || '') + errStr(e) + ';'; }
      try { await eda.sch_PrimitiveComponent.createNetFlag(type, net, x, y, rot, false); }
      catch (e) { out.flagErr = (out.flagErr || '') + errStr(e) + ';'; }
      made.push({ type, net, x, y, rot });
    }
  }
  out.made = made;
  try { await eda.sch_Document.save(); } catch (e) {}
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
  await sleep(1500);
  out.steps.push('flags');

  const f = peelVal(await eda.sch_ManufactureData.getExportDocumentFile(
    'flag_text', 'PNG', { theme: 'Black on White', lineWidth: 'Always 1px' },
    'Current Schematic Page'));
  if (f) out.image = { size: f.size, b64: await b64Of(f) };
  out.steps.push('done');
} catch (e) { out.error = errStr(e); }
return out;
"""


def components(mask, grow=1):
    """4 邻接连通域（带一点膨胀，把同一条线的断点连起来）。"""
    h, w = mask.shape
    seen = np.zeros_like(mask, bool)
    out = []
    ys, xs = np.nonzero(mask)
    for y, x in zip(ys, xs):
        if seen[y, x]:
            continue
        stack = [(y, x)]
        seen[y, x] = True
        pts = []
        while stack:
            cy, cx = stack.pop()
            pts.append((cy, cx))
            for dy in range(-grow, grow + 1):
                for dx in range(-grow, grow + 1):
                    ny, nx = cy + dy, cx + dx
                    if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
        out.append(pts)
    return out


def fit_mapping(a):
    """用两条已知坐标的标定导线定标：最长横线给 sx/ox，最长竖线给 sy/oy。"""
    r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]
    green = (g > 90) & (r < 110) & (b < 110)
    comps = components(green, grow=2)
    if not comps:
        raise SystemExit("导出图里找不到导线（绿色），无法定标")
    boxes = []
    for pts in comps:
        ys = [p[0] for p in pts]
        xs = [p[1] for p in pts]
        boxes.append((min(xs), min(ys), max(xs), max(ys)))
    hbox = max(boxes, key=lambda bx: bx[2] - bx[0])
    vbox = max(boxes, key=lambda bx: bx[3] - bx[1])
    (hx1, hy1), (hx2, hy2) = CAL_H
    (vx1, vy1), (vx2, vy2) = CAL_V
    sx = (hbox[2] - hbox[0]) / (hx2 - hx1)
    ox = hbox[0] - sx * hx1
    sy = (vbox[3] - vbox[1]) / (vy2 - vy1)
    oy = vbox[1] + sy * vy2          # 竖线顶端对应较大的原理图 y
    return sx, sy, ox, oy, (hbox, vbox)


def measure(img_path: Path, made: list) -> list:
    im = Image.open(img_path).convert("RGB")
    a = np.asarray(im).astype(int)
    H, W, _ = a.shape
    r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]
    blue = (b > 140) & (r < 110) & (g < 110)

    sx, sy, ox, oy, cal = fit_mapping(a)
    print("定标：sx=%.4f sy=%.4f ox=%.1f oy=%.1f  横线像素框=%s 竖线像素框=%s"
          % (sx, sy, ox, oy, cal[0], cal[1]))
    if abs(sx - sy) / max(sx, sy) > 0.02:
        print("警告：两个方向缩放不一致，定标可能不准")

    out = []
    for m in made:
        cx = int(ox + sx * m["x"])
        cy = int(oy - sy * m["y"])
        half = 60          # 间距 150，窗口 60 不会串到邻格；8 字名字最远约 40
        x0, x1 = max(0, cx - half), min(W, cx + half)
        y0, y1 = max(0, cy - half), min(H, cy + half)
        ys, xs = np.nonzero(blue[y0:y1, x0:x1])
        if len(xs) == 0:
            out.append(dict(m, textBox=None))
            continue
        tx1 = (x0 + xs.min() - ox) / sx
        tx2 = (x0 + xs.max() - ox) / sx
        ty1 = (oy - (y0 + ys.max())) / sy
        ty2 = (oy - (y0 + ys.min())) / sy
        out.append(dict(m, textBox=[round(float(tx1 - m["x"]), 1), round(float(ty1 - m["y"]), 1),
                                   round(float(tx2 - m["x"]), 1), round(float(ty2 - m["y"]), 1)]))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default=DEFAULT_PROJECT)
    ap.add_argument("out_dir", nargs="?", default="D:/ai_work/tmp/sch_probe_flagtext")
    args = ap.parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    code = (CODE.replace("%PROJECT%", json.dumps(args.project))
                .replace("%CAL%", json.dumps([CAL_H, CAL_V]))
                .replace("%COLS%", json.dumps(COLS))
                .replace("%ROWS%", json.dumps(ROWS))
                .replace("%OX%", str(ORIGIN_X)).replace("%OY%", str(ORIGIN_Y))
                .replace("%SX%", str(STEP_X)).replace("%SY%", str(STEP_Y)))
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, code, timeout=400)
    finally:
        b.close_session(sid)

    img = res.pop("image", None)
    if not img or not img.get("b64"):
        print("没有拿到导出图：", json.dumps({k: v for k, v in res.items() if k != "made"},
                                           ensure_ascii=False)[:1500])
        return 1
    png = out_dir / "flag_text.png"
    png.write_bytes(base64.b64decode(img["b64"]))

    rows = measure(png, res.get("made") or [])
    (out_dir / "flag_text.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1),
                                            encoding="utf-8")
    print("导出图：", png, Image.open(png).size)
    print("%-7s %-4s %-9s %-26s %s" % ("kind", "rot", "name", "textBox(相对锚点)", "尺寸"))
    for it in rows:
        tb = it["textBox"]
        size = "%.1fx%.1f" % (tb[2] - tb[0], tb[3] - tb[1]) if tb else "-"
        print("%-7s %-4s %-9s %-26s %s" % (it["type"], it["rot"], it["net"], tb, size))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

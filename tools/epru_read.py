#!/usr/bin/env python3
"""读 EasyEDA Pro 工程包（`.epro2` / `.epru`），离线抽器件 / 焊盘 / 网络。

`eph` 系工程是 zip，内含 project2.json 与一个 .epru。.epru 是**逐行 JSON**，
每条记录形如：

    {"type":"COMPONENT","ticket":61,"id":"a28d75..."}||{"partId":...,"x":1716.25,...}

即「带 type 的记录头 + || + 无 type 的数据载荷」。按 DOCHEAD 切文档域，
位号在 ATTR(key=Designator, parentId→COMPONENT)，网络在 PAD_NET。

用途：
  - 路线 1：不开 EDA 就能量人工板的基线（现在一块板要 15 分钟，这里秒级）
  - 路线 2：批量给同族候选工程建指纹，再挑最近邻

用法：
  python tools/epru_read.py out/decouple_v6/manufacturing/project.epro2
  python tools/epru_read.py <工程> --json out/fp.json
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import sys
import zipfile
from pathlib import Path

# DOCHEAD 没有 id 字段（`{"type":"DOCHEAD","ticket":198}||{"docType":...}`），
# id 必须可选，否则整段文档域会被静默跳过。
HDR = re.compile(r'^\{"type":"([A-Z_]+)","ticket":\d+(?:,"id":(.+?))?\}\|\|(.+)$')


def _load_text(path: Path) -> str:
    """接受 .epro2（zip）或裸 .epru。"""
    if path.is_dir():
        for c in path.rglob("*.epru"):
            return c.read_text(encoding="utf-8", errors="ignore")
        raise SystemExit(f"{path} 下没有 .epru")
    if zipfile.is_zipfile(path):
        z = zipfile.ZipFile(path)
        names = [n for n in z.namelist() if n.endswith(".epru")]
        if not names:
            raise SystemExit(f"{path} 内没有 .epru")
        return z.read(names[0]).decode("utf-8", errors="ignore")
    return path.read_text(encoding="utf-8", errors="ignore")


def parse(text: str) -> dict:
    docs: list[dict] = []
    cur: dict | None = None
    bad = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = HDR.match(line)
        if not m:
            continue
        typ, idraw, payload = m.groups()
        if payload.endswith("|"):
            payload = payload[:-1]
        try:
            rid = json.loads(idraw)
        except Exception:
            rid = None
        # PAD_NET 等记录的 id 是**被转义的 JSON 字符串**（idraw 自带引号，
        # 解一次得到字符串），要再解一次才是数组。少这一层会让 pad_net 全丢。
        # id 有两种形态：COMPONENT 是裸字符串（"a28d75..."），PAD_NET 是转义后的
        # JSON 数组（"[\"PAD_NET\",...]"）。**只能对后者二次解析**——无条件二次解析
        # 会把裸字符串解成 None，所有器件塌成同一个 key。
        if isinstance(rid, str) and rid[:1] in "[{":
            try:
                rid = json.loads(rid)
            except Exception:
                pass
        try:
            pl = json.loads(payload)
        except Exception:
            pl = None
            bad += 1
        if typ == "DOCHEAD":
            cur = {"doc": pl or {}, "comp": {}, "attr": {}, "pad_net": [], "rec": 0}
            docs.append(cur)
            continue
        if cur is None:      # 没有 DOCHEAD 的游离记录，不收
            continue
        cur["rec"] += 1
        if typ == "COMPONENT":
            cur["comp"][str(rid)] = pl
        elif typ == "ATTR" and pl and pl.get("parentId"):
            cur["attr"].setdefault(pl["parentId"], {})[pl.get("key")] = pl.get("value")
        elif typ == "PAD_NET" and isinstance(rid, list) and len(rid) >= 3:
            cur["pad_net"].append({
                "comp": rid[1], "pad": rid[2],
                "net": (pl or {}).get("padNet") or (pl or {}).get("net")})
    return {"docs": docs, "bad_payload": bad}


def summarize(parsed: dict) -> dict:
    out = {"bad_payload": parsed["bad_payload"], "documents": [], "pcb": None}
    for d in parsed["docs"]:
        info = d["doc"] or {}
        out["documents"].append({
            "docType": info.get("docType"), "uuid": info.get("uuid"),
            "records": d["rec"], "components": len(d["comp"]),
            "pad_nets": len(d["pad_net"]),
        })
        if info.get("docType") == "PCB" and out["pcb"] is None:
            comps = []
            for cid, pl in d["comp"].items():
                attrs = d["attr"].get(cid, {})
                pl = pl or {}
                # PCB 域的旋转字段叫 `angle`（原理图域才叫 rotation），镜像看 layerId。
                # 取错键不会报错，只会让 17 个器件全是 rot=None —— 静默失效。
                comps.append({
                    "id": cid,
                    "ref": attrs.get("Designator") or attrs.get("零件编号"),
                    "x": pl.get("x"), "y": pl.get("y"),
                    "rotation": pl.get("angle", pl.get("rotation")),
                    "layer": pl.get("layerId"),
                    "mirror": pl.get("isMirror", pl.get("layerId") not in (None, 1)),
                })
            out["pcb"] = {
                "uuid": info.get("uuid"),
                "components": sorted(comps, key=lambda c: (c["ref"] or "~")),
                "pad_nets": d["pad_net"],
                "nets": sorted({p["net"] for p in d["pad_net"] if p["net"]}),
            }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--json")
    args = ap.parse_args()

    s = summarize(parse(_load_text(Path(args.path))))
    print(f"\n工程：{args.path}")
    print(f"载荷解析失败: {s['bad_payload']}")
    print("\n文档域:")
    for d in s["documents"]:
        print(f"  {str(d['docType']):<10} rec={d['records']:<5} "
              f"comp={d['components']:<3} pad_net={d['pad_nets']}")
    pcb = s.get("pcb")
    if pcb:
        refs = [c["ref"] for c in pcb["components"] if c["ref"]]
        print(f"\nPCB 器件: {len(pcb['components'])}（有位号 {len(refs)}）")
        for c in pcb["components"][:20]:
            print(f"  {str(c['ref']):<10} x={c['x']:<12} y={c['y']:<12} rot={c['rotation']}")
        print(f"\n网络 ({len(pcb['nets'])}): {', '.join(pcb['nets'][:12])}")
        print(f"焊盘-网络映射: {len(pcb['pad_nets'])} 条")
    if args.json:
        Path(args.json).write_text(json.dumps(s, ensure_ascii=False, indent=1),
                                   encoding="utf-8")
        print(f"\nJSON → {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

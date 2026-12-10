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

import sys
import zipfile
from pathlib import Path

def split_rec(line: str):
    """切「头部 || 载荷」，返回 (head_dict, payload_str) 或 None。

    头部形状不固定：DOCHEAD 可能整个没有 ticket（`{"type":"DOCHEAD"}||`），
    PART 的 ticket 是 null，LINE 在 id 之后还带 firstTicket，id 本身有时是被
    转义的 JSON 数组（`"[\"PAD_NET\",...]"`）。这些变体正则抓不全，
    抓不到就会**静默丢掉整段文档域**（第三方工程里 80~220 个域全灭）。
    因此按 `}||` 切分 + 真 JSON 解析头部，不猜形状。
    """
    if not line.startswith('{"type":"'):
        return None
    i = line.find("}||")
    if i < 0:
        return None
    try:
        head = json.loads(line[:i + 1])
    except Exception:
        return None
    return head, line[i + 3:]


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
        r = split_rec(line)
        if not r:                      # 非记录行（表头/空段），跳过
            continue
        head, payload = r
        typ = head.get("type")
        rid = head.get("id")
        # id 有两种形态：COMPONENT 是裸字符串（"a28d75..."），PAD_NET 是转义后的
        # JSON 数组（"[\"PAD_NET\",...]"）。**只能对后者二次解析**——无条件二次解析
        # 会把裸字符串解成 None，所有器件塌成同一个 key。
        if isinstance(rid, str) and rid[:1] in "[{":
            try:
                rid = json.loads(rid)
            except Exception:
                pass
        payload = payload.rstrip()
        if payload.endswith("|"):
            payload = payload[:-1]
        # 空载荷（`...|||`）是合法的删除/占位记录，不能算解析失败。
        if not payload.strip():
            pl = {}
        else:
            try:
                pl = json.loads(payload)
            except Exception:
                pl = None
                bad += 1
        if typ == "DOCHEAD":
            cur = {"doc": pl or {}, "comp": {}, "attr": {}, "pad_net": [], "rec": 0,
                   "meta": None, "pads": 0, "layers": {}}
            docs.append(cur)
            continue
        if cur is None:      # 没有 DOCHEAD 的游离记录，不收
            continue
        cur["rec"] += 1
        if typ == "COMPONENT":
            cur["comp"][str(rid)] = pl
        elif typ == "META" and cur["meta"] is None:
            # 库域的第一条 META 就是器件/封装定义：title=型号名，
            # attributes 里有立创编号（Supplier Part）、厂商、封装、BOM 类别。
            cur["meta"] = pl or {}
        elif typ == "PAD":
            cur["pads"] += 1
        elif typ == "LAYER" and isinstance(rid, list) and len(rid) > 1:
            # 层号在记录头 id 里（`["LAYER",3]`），载荷只给 layerType/layerName。
            # layerType 是稳定枚举：TOP/BOTTOM/TOP_SILK/BOT_SILK/OUTLINE/SIGNAL，
            # 比记数字可靠；实测 RA6E2、ESP32S31、自产工程三方完全一致。
            cur["layers"][rid[1]] = pl.get("layerType") if pl else None
        elif typ == "ATTR" and pl and pl.get("parentId"):
            cur["attr"].setdefault(pl["parentId"], {})[pl.get("key")] = pl.get("value")
        elif typ == "PAD_NET" and isinstance(rid, list) and len(rid) >= 3:
            cur["pad_net"].append({
                "comp": rid[1], "pad": rid[2],
                "net": (pl or {}).get("padNet") or (pl or {}).get("net")})
    devices: dict[str, dict] = {}
    footprints: dict[str, dict] = {}
    for d in docs:
        dt = d["doc"].get("docType")
        u = d["doc"].get("uuid")
        m = d["meta"] or {}
        if dt == "DEVICE" and u:
            devices[u] = {"title": m.get("title"),
                          "attrs": m.get("attributes") or {},
                          "tags": m.get("tags") or []}
        elif dt == "FOOTPRINT" and u:
            footprints[u] = {"title": m.get("title"), "pads": d["pads"]}
    return {"docs": docs, "bad_payload": bad,
            "devices": devices, "footprints": footprints}


def summarize(parsed: dict) -> dict:
    out = {"bad_payload": parsed["bad_payload"], "documents": [],
           "pcbs": [], "pcb": None}
    for d in parsed["docs"]:
        info = d["doc"] or {}
        out["documents"].append({
            "docType": info.get("docType"), "uuid": info.get("uuid"),
            "editVersion": info.get("editVersion"),
            "records": d["rec"], "components": len(d["comp"]),
            "pad_nets": len(d["pad_net"]),
        })
        # 一个工程常有多块 PCB（样板/正式板/版本备份），**全部输出**。
        # 只取第一块会拿到空的样板域，看起来像「解析失败」。
        if info.get("docType") == "PCB":
            comps = []
            for cid, pl in d["comp"].items():
                attrs = d["attr"].get(cid, {})
                pl = pl or {}
                # 器件身份两条线并存：
                #   4.1.4x 起把 DeviceName 内嵌在 COMPONENT.attrs（已解析好的 JSON 串）
                #   更常见的形态是 ATTR key=Device，值是指向 DEVICE 域的 uuid
                # DEVICE 域的 META 才是全的：title=型号，attributes 带立创编号。
                dev = None
                lcsc = fp = mfr = None
                dref = attrs.get("Device")
                dm = parsed["devices"].get(dref) if isinstance(dref, str) else None
                if dm:
                    dev = dm.get("title")
                    da = dm.get("attrs") or {}
                    lcsc = da.get("Supplier Part")
                    fp = da.get("Supplier Footprint")
                    mfr = da.get("Manufacturer Part")
                else:
                    raw = (pl.get("attrs") or {}).get("DeviceName")
                    if isinstance(raw, str):
                        try:
                            dev = json.loads(raw).get("name")
                        except Exception:
                            dev = None
                # PCB 域的旋转字段叫 `angle`（原理图域才叫 rotation），镜像看 layerId。
                # 取错键不会报错，只会让 17 个器件全是 rot=None —— 静默失效。
                # 角度有 -90 与 270 两种等价写法，统一归一化到 [0,360)，
                # 否则下游按象限判断镜像/朝向时会把 -90 当未知。
                rot = pl.get("angle", pl.get("rotation"))
                if isinstance(rot, (int, float)) and not isinstance(rot, bool):
                    rot = rot % 360
                comps.append({
                    "id": cid,
                    "ref": attrs.get("Designator") or attrs.get("零件编号"),
                    "dev": dev, "lcsc": lcsc, "mfr": mfr,
                    "footprint": fp or attrs.get("Footprint"),
                    "x": pl.get("x"), "y": pl.get("y"),
                    "rotation": rot,
                    "layer": pl.get("layerId"),
                    "mirror": pl.get("isMirror", pl.get("layerId") not in (None, 1)),
                })
            # BOM：按（型号, 立创编号）聚合位号
            bom: dict[tuple, list] = {}
            for c in comps:
                if not c["ref"]:
                    continue
                bom.setdefault((c["dev"], c["lcsc"]), []).append(c["ref"])
            pcb = {
                "uuid": info.get("uuid"),
                "editVersion": info.get("editVersion"),
                "components": sorted(comps, key=lambda c: (c["ref"] or "~")),
                "layers": d["layers"],
                "bom": [{"dev": k[0], "lcsc": k[1], "refs": sorted(v)}
                        for k, v in bom.items()],
                "pad_nets": d["pad_net"],
                "nets": sorted({p["net"] for p in d["pad_net"] if p["net"]}),
            }
            out["pcbs"].append(pcb)
            if out["pcb"] is None:
                out["pcb"] = pcb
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
    for i, pcb in enumerate(s["pcbs"], 1):
        refs = [c["ref"] for c in pcb["components"] if c["ref"]]
        named = sum(1 for c in pcb["components"] if c["dev"])
        lcsc = sum(1 for c in pcb["components"] if c["lcsc"])
        print(f"\nPCB#{i} uuid={pcb['uuid']} 版本={pcb['editVersion']}  "
              f"器件={len(pcb['components'])}（位号 {len(refs)}｜型号 {named}｜立创编号 {lcsc}）")
        for c in pcb["components"][:20]:
            print(f"  {str(c['ref']):<10} {str(c['dev'])[:20]:<20} {str(c['lcsc'] or ''):<10} "
                  f"x={c['x']:<10} y={c['y']:<10} rot={c['rotation']}")
        print(f"  网络 ({len(pcb['nets'])}): {', '.join(pcb['nets'][:12])}")
        print(f"  焊盘-网络映射: {len(pcb['pad_nets'])} 条｜BOM 行: {len(pcb['bom'])}")
    if args.json:
        Path(args.json).write_text(json.dumps(s, ensure_ascii=False, indent=1),
                                   encoding="utf-8")
        print(f"\nJSON → {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

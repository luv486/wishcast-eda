"""增量改版：需求差分 + 锁定约束 + 受影响子图闭包（G14）。

设计原则
--------
1. **以约束为准**：上一版 ``DesignSpec.constraints`` 是"已锁定约束"的载体。
   新需求与锁定字段冲突时直接拒绝，不偷偷改回去。
2. **只重算受影响子图**：节点是位号，边是非公共网络。GND/VIN/VOUT 这类公共网络
   会让所有元件互相连通，如果把它们当边，任何改动都会扩散成整板重建——
   所以公共网络只作为"被复核的网络"记录，不用于扩散受影响元件。
3. **结构变化走「整板重建 + 继承锁定约束」**：板型/电源拓扑变了（buck→boost 等）
   做不到局部改图，但也不该一句拒绝——整板按新需求重建，同时把基线里锁定的
   板框尺寸、成本上限、锁定位号、外部指定的立创编号原样带过去（``inherit_constraints``
   + ``apply_structural_inheritance``）。锁定位号在新方案里不存在或要换料，仍判冲突。
4. **保留既有证据**：未受影响的 BOM 行原样保留，包括外部指定的立创编号、
   ``lcsc_via='external'`` 等——增量改版不能把用户上次锁的料冲掉。
5. **改版前后给 diff**：``revision_diff`` 产出元件/网络/规则/成本/尺寸/约束的
   before/after 对照，写进 ``revision_report.json``（结构级与增量级都写）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .backends import LcedaBackend
from .spec import DesignSpec, PowerSpec

# 公共网络：只记录、不扩散。把 GND 当边会让"改一个 FB 电阻"扩散到全板。
COMMON_NETS = {
    "GND", "VIN", "VOUT", "VBUS", "VBAT", "VCC", "3V3", "5V",
    "VIN_5V", "VBUS_5V", "VOUT_3V3", "VCC_3V3",
}

# 改版时视为"结构变化"的字段：这些变了必须整板重建。
STRUCTURAL_FIELDS = {"board_type", "functions"}

# BOM 里参与"是否要换料"判定的字段。不比 reason/idx/note 这类说明性字段。
BOM_IDENTITY_FIELDS = ("value", "package", "part", "kind", "lcsc", "lcsc_pn", "rated_v")


class ReviseError(Exception):
    """改版无法安全执行（基线缺失、冲突、结构变化等）。"""


def spec_from_dict(data: dict[str, Any]) -> DesignSpec:
    """从 spec.json 还原 DesignSpec（power 是嵌套 dataclass）。"""
    d = dict(data or {})
    power = d.get("power") or {}
    if isinstance(power, dict):
        d["power"] = PowerSpec(**{k: v for k, v in power.items()
                                  if k in PowerSpec.__dataclass_fields__})
    allowed = set(DesignSpec.__dataclass_fields__)
    return DesignSpec(**{k: v for k, v in d.items() if k in allowed})


def load_baseline(out_dir: str | Path) -> dict[str, Any]:
    """读上一次生成的输出目录，拿到 spec / BOM / 工程 UUID。"""
    base = Path(out_dir)
    sp = base / "spec.json"
    bp = base / "bom_effective.json"
    if not sp.exists():
        raise ReviseError(f"基线目录缺少 spec.json：{base}")
    if not bp.exists():
        raise ReviseError(f"基线目录缺少 bom_effective.json（无法复用上次的选型）：{base}")
    try:
        spec = spec_from_dict(json.loads(sp.read_text(encoding="utf-8")))
        bom = json.loads(bp.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ReviseError(f"基线文件解析失败：{exc}") from exc
    if not isinstance(bom, list) or not bom:
        raise ReviseError(f"基线 BOM 为空：{bp}")
    uuid = None
    ep = base / "eda_project.json"
    if ep.exists():
        try:
            uuid = (json.loads(ep.read_text(encoding="utf-8")) or {}).get("project_uuid")
        except Exception:
            uuid = None
    return {"out_dir": str(base.resolve()), "spec": spec, "bom": bom, "project_uuid": uuid}


def _flat_spec(spec: DesignSpec) -> dict[str, Any]:
    """把 spec 摊平成字段路径，便于逐字段比较和锁定。"""
    d = spec.to_dict()
    flat: dict[str, Any] = {}
    for key, val in d.items():
        if key == "power" and isinstance(val, dict):
            for pk, pv in val.items():
                flat[f"power.{pk}"] = pv
        elif key in ("raw_text", "title", "confidence", "unknown_terms"):
            # 需求原文/标题/置信度不是设计约束，只是描述，不参与差分
            continue
        else:
            flat[key] = val
    return flat


def diff_specs(old: DesignSpec, new: DesignSpec) -> list[dict[str, Any]]:
    """逐字段比较需求，返回变化清单。"""
    a, b = _flat_spec(old), _flat_spec(new)
    out = []
    for key in sorted(set(a) | set(b)):
        av, bv = a.get(key), b.get(key)
        if av == bv:
            continue
        out.append({"field": key, "from": av, "to": bv,
                    "structural": key in STRUCTURAL_FIELDS})
    return out


def diff_boms(old_bom: list[dict[str, Any]], new_bom: list[dict[str, Any]],
              locked_fields: dict[str, set[str]] | None = None) -> list[dict[str, Any]]:
    """按位号比较 BOM；只报会影响选型/接线的字段。

    上一版锁定的字段不参与比较：外部 BOM 指定的立创编号（``lcsc_via='external'``）
    在新一轮 build_bom 里会被内置表重新推导，但它不是"用户想换料"，不能把
    这些行判成变化，否则增量改版会把用户锁的料冲掉。
    """
    a = {str(x.get("ref") or ""): x for x in old_bom}
    b = {str(x.get("ref") or ""): x for x in new_bom}
    locked_fields = locked_fields or {}
    changes: list[dict[str, Any]] = []
    for ref in sorted(set(a) | set(b)):
        if ref not in a:
            changes.append({"ref": ref, "kind": "added", "fields": {}})
            continue
        if ref not in b:
            changes.append({"ref": ref, "kind": "removed", "fields": {}})
            continue
        skip = set(locked_fields.get(ref) or set())
        if a[ref].get("lcsc_via") == "external" and b[ref].get("lcsc_via") != "external":
            skip |= {"lcsc", "lcsc_via", "lcsc_note"}
        fields: dict[str, Any] = {}
        for f in BOM_IDENTITY_FIELDS:
            if f in skip:
                continue
            ov, nv = a[ref].get(f), b[ref].get(f)
            if ov != nv:
                fields[f] = {"from": ov, "to": nv}
        if fields:
            changes.append({"ref": ref, "kind": "changed", "fields": fields})
    return changes


def _ref_nets(bom: list[dict[str, Any]]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """用与生成链路同一份规则，建立 位号↔网络 的双向索引。"""
    rules = LcedaBackend._net_rules(bom)
    ref2net: dict[str, set[str]] = {}
    net2ref: dict[str, set[str]] = {}
    for r in rules:
        ref, net = str(r.get("ref") or ""), str(r.get("net") or "")
        if not ref or not net:
            continue
        ref2net.setdefault(ref, set()).add(net)
        net2ref.setdefault(net, set()).add(ref)
    return ref2net, net2ref


def _locked_fields(spec: DesignSpec) -> dict[str, Any]:
    """constraints 里形如 {'power.output_voltage_v': 3.3} 的条目是锁定字段。

    ``lock_refs`` 是保留字，表示这些位号不允许换料/删除，不当作字段约束。
    """
    locks = dict(spec.constraints or {})
    locks.pop("lock_refs", None)
    locks.pop("note", None)
    return {str(k): v for k, v in locks.items()}


# 位号"还是不是同一颗料"的判据：值/封装/器件类型/料号/耐压一致。
# 立创编号不参与比较——外部指定的编号天然与内置表推导的不同，它由下一条规则继承。
_IDENTITY_FIELDS = ("value", "package", "part", "kind", "lcsc_pn", "rated_v")


def _same_identity(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return all(a.get(f) == b.get(f) for f in _IDENTITY_FIELDS)


def inherit_constraints(old_spec: DesignSpec, new_spec: DesignSpec) -> dict[str, Any]:
    """把基线里已锁定的约束并入新需求 spec（就地改 ``new_spec.constraints``）。

    基线写过的板框尺寸、成本上限、``lock_refs``、``power.*`` 锁定字段，新需求
    没提（None）或没这几个键时一律继承——这是"完整保留已锁定约束"的落地。
    新需求显式给出**不同**值时记冲突（不猜谁优先，交给调用方拒绝）；
    ``power.*`` 由 :func:`plan_revision` 的逐字段比对报冲突，这里只保留旧值。
    """
    old_cons = dict(old_spec.constraints or {})
    new_cons = dict(new_spec.constraints or {})
    merged = dict(new_cons)
    conflicts: list[str] = []
    inherited: dict[str, Any] = {}
    for key, val in old_cons.items():
        if key == "note" or val is None:
            continue
        nv = new_cons.get(key)
        if not key.startswith("power.") and nv is not None and nv != val:
            conflicts.append(f"锁定约束 {key}={val!r} 被新需求改为 {nv!r}")
        merged[key] = val
        inherited[key] = val
    new_spec.constraints = merged
    return {"constraints": inherited, "conflicts": conflicts}


def plan_revision(baseline: dict[str, Any], new_spec: DesignSpec,
                  new_bom: list[dict[str, Any]],
                  extra_conflicts: list[str] | None = None) -> dict[str, Any]:
    """生成改版计划。不修改任何输入，返回可审计的 JSON 结构。

    返回的 ``verdict``：
      - ``no_change``：需求与选型都没变；
      - ``incremental``：可只重算受影响子图；
      - ``conflict``：与锁定约束冲突；
      - ``full_rebuild``：拓扑/板型变化，必须整板重建。
    """
    old_spec: DesignSpec = baseline["spec"]
    old_bom: list[dict[str, Any]] = baseline["bom"]

    req_changes = diff_specs(old_spec, new_spec)
    # 基线行里 _locked 记录了上一版被用户显式锁定的字段，差分时必须跳过
    locked_row_fields: dict[str, set[str]] = {}
    for row in old_bom:
        held = row.get("_locked")
        if held:
            locked_row_fields[str(row.get("ref") or "")] = set(held)
    bom_changes = diff_boms(old_bom, new_bom, locked_row_fields)
    notes: list[str] = []
    verdict = "incremental"
    if not req_changes and not bom_changes:
        verdict = "no_change"

    # ---- 锁定约束：字段级 -------------------------------------------------
    locked = _locked_fields(old_spec)
    conflicts: list[str] = list(extra_conflicts or [])
    flat_new = _flat_spec(new_spec)
    for field, value in locked.items():
        # parser 默认会往 constraints 塞 layers/max_cost_cny 这类"非需求字段"；
        # 它们不在 _flat_spec 里，不参与差分，否则默认值就会被误判成锁定冲突。
        if field not in flat_new:
            continue
        now = flat_new.get(field)
        if now != value:
            conflicts.append(f"锁定字段 {field}={value!r}，新需求为 {now!r}")
    # 位号级：锁定的位号不允许换料或删除（只换立创编号不算换料，由继承逻辑带走）
    old_by_ref = {str(x.get("ref") or ""): x for x in old_bom}
    new_by_ref = {str(x.get("ref") or ""): x for x in new_bom}
    lock_refs = {str(x) for x in (old_spec.constraints or {}).get("lock_refs", [])}
    for ch in bom_changes:
        if ch["ref"] not in lock_refs or ch["kind"] not in ("changed", "removed"):
            continue
        if ch["kind"] == "removed":
            conflicts.append(f"位号 {ch['ref']} 已锁定，不允许删除")
        elif not _same_identity(old_by_ref.get(ch["ref"]) or {},
                                new_by_ref.get(ch["ref"]) or {}):
            conflicts.append(f"位号 {ch['ref']} 已锁定，不允许换料")

    # ---- 结构变化：整板重建 + 继承锁定约束 ---------------------------------
    structural = [c["field"] for c in req_changes if c["structural"]]
    inherit_plan: dict[str, Any] | None = None
    if structural:
        fields_txt = ", ".join(sorted(set(structural)))
        for ref in sorted(lock_refs):
            old_row, new_row = old_by_ref.get(ref), new_by_ref.get(ref)
            if old_row is None:
                continue
            if new_row is None:
                conflicts.append(f"锁定位号 {ref} 在新方案中不存在，无法整板重建后保留")
            elif not _same_identity(old_row, new_row):
                conflicts.append(
                    f"锁定位号 {ref} 已锁定，新方案要求换料"
                    f"（{old_row.get('value')} → {new_row.get('value')}）")
        external_rows = []
        for ref, row in sorted(old_by_ref.items()):
            if row.get("lcsc_via") != "external":
                continue
            new_row = new_by_ref.get(ref)
            external_rows.append({
                "ref": ref, "lcsc": row.get("lcsc"), "value": row.get("value"),
                "present": new_row is not None,
                "compatible": bool(new_row is not None and _same_identity(row, new_row)),
            })
        eff_cons = dict(new_spec.constraints or {})
        inherit_plan = {
            "structural_fields": sorted(set(structural)),
            "locked_refs": sorted(lock_refs),
            "carry_locked_refs": sorted(
                r for r in lock_refs
                if r in new_by_ref and r in old_by_ref
                and _same_identity(old_by_ref[r], new_by_ref[r])),
            "external_lcsc": external_rows,
            "constraints": {k: eff_cons.get(k) for k in
                            ("board_size_mm", "max_cost_cny", "lock_refs", "layers")
                            if k in eff_cons},
        }
        if conflicts:
            verdict = "conflict"
            notes.extend(conflicts)
        else:
            verdict = "full_rebuild"
            notes.append(
                f"结构变化（{fields_txt}）：整板重建并继承锁定约束"
                + ("（" + "、".join(
                    f"{k}={v!r}" for k, v in inherit_plan["constraints"].items()
                    if v is not None) + "）" if any(
                    v is not None for v in inherit_plan["constraints"].values()) else ""))
    elif conflicts:
        verdict = "conflict"
        notes.extend(conflicts)

    # ---- 子图闭包：只用非公共网络扩散 -----------------------------------
    ref2net, net2ref = _ref_nets(new_bom)
    changed_refs = sorted({c["ref"] for c in bom_changes})
    affected_refs = set(changed_refs)
    affected_nets: set[str] = set()
    for ref in changed_refs:
        for net in ref2net.get(ref, set()):
            if net in COMMON_NETS:
                continue  # 公共网络只复核，不扩散
            affected_nets.add(net)
            affected_refs |= net2ref.get(net, set())
    # 新件即使暂时没有规则（例如外部 BOM 新增的冷门器件）也要进入受影响子图
    for ch in bom_changes:
        if ch["kind"] == "added":
            affected_nets |= ref2net.get(ch["ref"], set()) - COMMON_NETS

    all_new_refs = {str(x.get("ref") or "") for x in new_bom}
    preserved_refs = sorted(all_new_refs - affected_refs)
    old_refs = {str(x.get("ref") or "") for x in old_bom}
    added_refs = sorted(all_new_refs - old_refs)
    removed_refs = sorted(old_refs - all_new_refs)
    total = max(len(old_refs), 1)
    reuse_ratio = round(len(preserved_refs) / total, 3)

    if verdict == "incremental" and not bom_changes:
        notes.append("需求描述有变化，但选型与接线规则未变，无需改图")

    return {
        "verdict": verdict,
        "baseline": {
            "out_dir": baseline["out_dir"],
            "project_uuid": baseline.get("project_uuid"),
            "spec": old_spec.to_dict(),
            "bom_refs": sorted(old_refs),
        },
        "requested": {
            "raw_text": new_spec.raw_text,
            "spec": new_spec.to_dict(),
        },
        "requirement_changes": req_changes,
        "bom_changes": bom_changes,
        "locked": {"fields": locked, "refs": sorted(lock_refs)},
        "conflicts": conflicts,
        "notes": notes,
        "inherit": inherit_plan,
        "subgraph": {
            "changed_refs": changed_refs,
            "added_refs": added_refs,
            "removed_refs": removed_refs,
            "affected_refs": sorted(affected_refs & all_new_refs),
            "affected_nets": sorted(affected_nets),
            "preserved_refs": preserved_refs,
            "reuse_refs": len(preserved_refs),
            "reuse_total": total,
            "reuse_ratio": reuse_ratio,
        },
    }


def apply_revision(baseline_bom: list[dict[str, Any]], new_bom: list[dict[str, Any]],
                   plan: dict[str, Any]) -> list[dict[str, Any]]:
    """按计划合并 BOM：未受影响的行原样保留，只替换变化行。

    这是"只重算受影响子图"在数据层的落地——基线里外部指定的立创编号、
    选型理由等都会留着，不会因为重新跑一遍 build_bom 被冲掉。
    """
    sub = plan.get("subgraph") or {}
    changed = set(sub.get("changed_refs") or [])
    added = set(sub.get("added_refs") or [])
    removed = set(sub.get("removed_refs") or [])
    new_by_ref = {str(x.get("ref") or ""): x for x in new_bom}

    merged: list[dict[str, Any]] = []
    for row in baseline_bom:
        ref = str(row.get("ref") or "")
        if ref in removed:
            continue
        if ref in changed or ref in added:
            merged.append(dict(new_by_ref[ref]))
        else:
            merged.append(dict(row))
    for ref in sorted(added):
        if ref in new_by_ref and not any(str(x.get("ref") or "") == ref for x in merged):
            merged.append(dict(new_by_ref[ref]))

    for i, row in enumerate(merged, start=1):
        row["idx"] = i
        # _locked 是内部标记，不写进落盘快照
        row.pop("_locked", None)
    return merged


def affected_rules(new_bom: list[dict[str, Any]], plan: dict[str, Any]) -> list[dict[str, Any]]:
    """只取受影响网络的接线规则，供后端局部重建。"""
    nets = set((plan.get("subgraph") or {}).get("affected_nets") or [])
    if not nets:
        return []
    return [r for r in LcedaBackend._net_rules(new_bom) if str(r.get("net") or "") in nets]


def apply_structural_inheritance(baseline_bom: list[dict[str, Any]],
                                 new_bom: list[dict[str, Any]],
                                 plan: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """结构级改版的数据落地：以新方案 BOM 为主，带回基线锁定的行与外部立创编号。

    - 锁定位号（``constraints.lock_refs``）：新方案里存在且器件同一颗时，整行沿用
      基线（值/封装/立创编号/理由/服务对象），不改用户上次锁的料；不存在或不兼容
      由 :func:`plan_revision` 判冲突，不会走到这里。
    - 外部指定编号（``lcsc_via='external'``）：新方案同位号仍是同一颗器件时沿用旧
      编号；位号没了或器件变了则不带，记进 ``external_lcsc_dropped`` 交报告说明。
    """
    old_by_ref = {str(x.get("ref") or ""): x for x in baseline_bom}
    lock_refs = {str(x) for x in ((plan.get("inherit") or {}).get("locked_refs") or [])}
    rows: list[dict[str, Any]] = []
    kept_locked: list[dict[str, Any]] = []
    for row in new_bom:
        r = dict(row)
        ref = str(r.get("ref") or "")
        old = old_by_ref.get(ref)
        if old is not None:
            if ref in lock_refs and _same_identity(old, r):
                r = dict(old)
                kept_locked.append({"ref": ref, "value": r.get("value"),
                                    "lcsc": r.get("lcsc")})
            elif old.get("lcsc_via") == "external" and _same_identity(old, r):
                r["lcsc"] = old.get("lcsc")
                r["lcsc_via"] = "external"
                if old.get("lcsc_note") is not None:
                    r["lcsc_note"] = old.get("lcsc_note")
        rows.append(r)
    for i, row in enumerate(rows, start=1):
        row["idx"] = i
        row.pop("_locked", None)

    new_refs = {str(r.get("ref") or "") for r in rows}
    row_by_ref = {str(r.get("ref") or ""): r for r in rows}
    ext_kept: list[dict[str, Any]] = []
    ext_dropped: list[dict[str, Any]] = []
    for ref, old in sorted(old_by_ref.items()):
        if old.get("lcsc_via") != "external":
            continue
        nr = row_by_ref.get(ref)
        if nr is not None and nr.get("lcsc_via") == "external" and nr.get("lcsc") == old.get("lcsc"):
            ext_kept.append({"ref": ref, "lcsc": old.get("lcsc"), "value": nr.get("value")})
        else:
            ext_dropped.append({
                "ref": ref, "lcsc": old.get("lcsc"),
                "reason": "新方案无此位号" if ref not in new_refs
                else "位号对应器件已变，不沿用旧编号",
            })
    return rows, {
        "kept_locked_refs": kept_locked,
        "external_lcsc_kept": ext_kept,
        "external_lcsc_dropped": ext_dropped,
    }


def _size_from_project(out_dir: str | Path) -> list[float] | None:
    """从基线产物目录的 eda_project.json 里读 PCB 实测尺寸（长边×短边）。"""
    p = Path(out_dir) / "eda_project.json"
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    for key in ("pcb_size_gate", "pcb_outline", "pcb_layout"):
        blk = d.get(key)
        if not isinstance(blk, dict):
            continue
        for f in ("actualMm", "sizeMm"):
            v = blk.get(f)
            if isinstance(v, (list, tuple)) and len(v) >= 2:
                try:
                    return [round(float(x), 2) for x in v[:2]]
                except (TypeError, ValueError):
                    continue
    return None


def _size_from_artifacts(artifacts: dict[str, Any] | None) -> list[float] | None:
    if not isinstance(artifacts, dict):
        return None
    pcb = artifacts.get("pcb")
    if not isinstance(pcb, dict):
        return None
    for blk in (pcb.get("sizeLimit"), pcb.get("layout"), pcb.get("outline")):
        if not isinstance(blk, dict):
            continue
        for f in ("actualMm", "sizeMm"):
            v = blk.get(f)
            if isinstance(v, (list, tuple)) and len(v) >= 2:
                try:
                    return [round(float(x), 2) for x in v[:2]]
                except (TypeError, ValueError):
                    continue
    return None


def _bom_cost(bom: list[dict[str, Any]]) -> float:
    return round(sum(float(b.get("unit_price") or 0) * float(b.get("qty") or 0)
                     for b in bom), 2)


def revision_diff(baseline: dict[str, Any], new_spec: DesignSpec,
                  new_bom: list[dict[str, Any]],
                  revision: dict[str, Any] | None = None,
                  artifacts: dict[str, Any] | None = None) -> dict[str, Any]:
    """改版前后对照：元件 / 网络 / 规则 / 成本 / 尺寸 / 约束。

    增量级和结构级共用同一份口径，便于 judge 与人工都只看一张表。
    """
    old_bom = baseline.get("bom") or []
    old_spec = baseline.get("spec")

    comp = diff_boms(old_bom, new_bom)
    added = [c["ref"] for c in comp if c["kind"] == "added"]
    removed = [c["ref"] for c in comp if c["kind"] == "removed"]
    changed = [{"ref": c["ref"], "fields": c.get("fields") or {}}
               for c in comp if c["kind"] == "changed"]

    def _net_map(bom: list[dict[str, Any]]) -> tuple[dict[str, set[str]], int]:
        rules = LcedaBackend._net_rules(bom)
        m: dict[str, set[str]] = {}
        for r in rules:
            ref, net = str(r.get("ref") or ""), str(r.get("net") or "")
            if ref and net:
                m.setdefault(net, set()).add(ref)
        return m, len(rules)

    old_nets, old_rules = _net_map(old_bom)
    new_nets, new_rules = _net_map(new_bom)
    net_changed = []
    for net in sorted(set(old_nets) & set(new_nets)):
        if old_nets[net] != new_nets[net]:
            net_changed.append({
                "net": net,
                "added_refs": sorted(new_nets[net] - old_nets[net]),
                "removed_refs": sorted(old_nets[net] - new_nets[net]),
            })

    old_cost, new_cost = _bom_cost(old_bom), _bom_cost(new_bom)
    before_cons = dict(old_spec.constraints or {}) if old_spec is not None else {}
    after_cons = dict(new_spec.constraints or {})
    inherited = sorted(
        k for k, v in before_cons.items()
        if v is not None and after_cons.get(k) == v and k not in ("note",))
    return {
        "verdict": (revision or {}).get("verdict"),
        "components": {
            "before": len(old_bom), "after": len(new_bom),
            "added": added, "removed": removed, "changed": changed,
            "kept": len({str(x.get("ref") or "") for x in new_bom}
                        - set(added) - {c["ref"] for c in changed}),
        },
        "nets": {
            "before": len(old_nets), "after": len(new_nets),
            "added": sorted(set(new_nets) - set(old_nets)),
            "removed": sorted(set(old_nets) - set(new_nets)),
            "changed": net_changed,
        },
        "rules": {
            "before": old_rules, "after": new_rules,
            "delta": new_rules - old_rules,
        },
        "cost": {
            "before_cny": old_cost, "after_cny": new_cost,
            "delta_cny": round(new_cost - old_cost, 2),
        },
        "size": {
            "before_mm": _size_from_project(baseline.get("out_dir") or ""),
            "after_mm": _size_from_artifacts(artifacts),
            "limit_mm": after_cons.get("board_size_mm"),
        },
        "constraints": {
            "before": before_cons, "after": after_cons,
            "inherited": inherited,
        },
    }


def build_revision_report(baseline: dict[str, Any], new_spec: DesignSpec,
                          new_bom: list[dict[str, Any]],
                          revision: dict[str, Any],
                          artifacts: dict[str, Any] | None) -> dict[str, Any]:
    """写进 revision_report.json 的正文（结构级与增量级共用外形）。"""
    art = artifacts if isinstance(artifacts, dict) else {}
    structural = revision.get("verdict") == "full_rebuild"
    report: dict[str, Any] = {
        "backend": art.get("backend") or art.get("kind") or None,
        "kind": "revision",
        "mode": "structural" if structural else "incremental",
        "verdict": revision.get("verdict"),
        "project_uuid": art.get("project_uuid") or baseline.get("project_uuid"),
        "schematic_uuid": art.get("schematic_uuid"),
        "inherit": revision.get("inherit"),
        "diff": revision_diff(baseline, new_spec, new_bom, revision, artifacts),
        "notes": revision.get("notes") or [],
    }
    for key in ("steps", "pin_check", "drc", "noConnect", "repair", "replace_errors"):
        if art.get(key) is not None:
            report[key] = art.get(key)
    return report

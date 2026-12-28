"""工程包（.epro2）回读自检：交付的工程里原理图与 PCB 到底在不在、有多少东西。

2026-12-28 用户报「嘉立创历史文件只有原理图没有板子」。查证结论：那批工程的云工程
与导出的 .epro2 里 PCB 都在（重开工程、解析工程包均见 PCB 域）；看到「只有原理图」
是因为 EDA 的工程历史按文档保存，列表里绝大多数记录只挂了当时保存的原理图页。

但这件事此前工具**没有任何自查**：PCB 阶段说 PASS，工程包里 PCB 却是空的/没导出来，
报告照样能写 READY —— 没有回读就没有证据。这里补上：离线读一遍导出的工程包，
数出原理图域与 PCB 域的记录，与 PCB 阶段自己报过的数字对账：

  三态（与 DRC 三态同一套纪律）：
    ok=True   —— 工程包里有 PCB 文档，器件/丝印数与 PCB 阶段记的一致
    ok=False  —— 工程包缺 PCB 域，或器件/丝印数对不上
    ok=None   —— 工程包没导出来/读不了（可能无「下载工程」权限）→ 不判，只记原因

格式依据 `tools/epru_read.py`（与第三方样本回归共用）：.epro2 是 zip，内含一个 .epru，
逐行 `{"type":...}||<载荷>`；按 DOCHEAD 的 docType 切文档域：
  - PCB 域：COMPONENT / VIA / STRING / PRIMITIVE / FILL / PAD_NET …
  - SCH_PAGE 域：COMPONENT / LINE / WIRE / TEXT / ATTR …
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

# 判「PCB 域有东西」看这些类型：任意一项 > 0 就说明 PCB 不是空文档
_PCB_CONTENT_TYPES = ("COMPONENT", "VIA", "STRING", "PRIMITIVE", "FILL", "LINE", "PAD_NET")


def _split_rec(line: str):
    """切「记录头 || 载荷」；与 tools/epru_read.split_rec 同一规则（头部形状不固定）。"""
    if not line.startswith('{"type":"'):
        return None
    i = line.find("}||")
    if i < 0:
        return None
    try:
        head = json.loads(line[: i + 1])
    except Exception:
        return None
    return head, line[i + 3 :]


def _read_epru_text(path: Path) -> str:
    if path.is_dir():
        for c in path.rglob("*.epru"):
            return c.read_text(encoding="utf-8", errors="ignore")
        raise ValueError("目录下没有 .epru")
    if path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.endswith(".epru")]
            if not names:
                raise ValueError("工程包内没有 .epru")
            return z.read(names[0]).decode("utf-8", errors="ignore")
    if path.is_file():
        return path.read_text(encoding="utf-8", errors="ignore")
    raise ValueError("文件不存在")


def inspect_project_archive(path: str | Path) -> dict[str, Any]:
    """读工程包，统计原理图域与 PCB 域的记录数。不抛异常，失败写 error。"""
    p = Path(path)
    if not p.exists():
        return {"exists": False, "error": f"工程包不存在：{p.name}"}
    try:
        text = _read_epru_text(p)
    except Exception as exc:  # noqa: BLE001 - 读不了只记原因
        return {"exists": True, "error": f"工程包读不了：{str(exc)[:120]}"}
    dom: str | None = None
    pcb_docs = 0
    sch_docs = 0
    counts: dict[str, dict[str, int]] = {}
    for line in text.splitlines():
        r = _split_rec(line.strip())
        if not r:
            continue
        head, payload = r
        typ = head.get("type")
        if typ == "DOCHEAD":
            dom = None
            try:
                j = json.loads(payload.strip().rstrip("|"))
                dom = j.get("docType")
            except Exception:
                pass
            if dom == "PCB":
                pcb_docs += 1
            elif dom == "SCH_PAGE":
                sch_docs += 1
            continue
        if not dom:
            continue
        d = counts.setdefault(dom, {})
        d[str(typ)] = d.get(str(typ), 0) + 1

    pcb = counts.get("PCB", {})
    sch = counts.get("SCH_PAGE", {})
    return {
        "exists": True,
        "bytes": p.stat().st_size if p.is_file() else None,
        "pcb_docs": pcb_docs,
        "sch_docs": sch_docs,
        "pcb_components": pcb.get("COMPONENT", 0),
        "pcb_vias": pcb.get("VIA", 0),
        "pcb_strings": pcb.get("STRING", 0),
        "pcb_primitives": pcb.get("PRIMITIVE", 0),
        "pcb_fills": pcb.get("FILL", 0),
        "pcb_lines": pcb.get("LINE", 0),
        "pcb_pad_nets": pcb.get("PAD_NET", 0),
        "pcb_content": sum(pcb.get(k, 0) for k in _PCB_CONTENT_TYPES),
        "sch_components": sch.get("COMPONENT", 0),
        "sch_wires": sch.get("WIRE", 0),
    }


def archive_expected(pcb_res: dict[str, Any] | None, sch_components: int | None = None) -> dict[str, Any]:
    """从 PCB 阶段报告里取「工程包里应该能数到的量」。取不到的字段不填。"""
    p = pcb_res if isinstance(pcb_res, dict) else {}
    exp: dict[str, Any] = {}
    silk = p.get("silk") if isinstance(p.get("silk"), dict) else {}
    if isinstance(silk.get("compN"), int):
        exp["pcb_components"] = silk["compN"]
    items = silk.get("items") if isinstance(silk.get("items"), list) else []
    if items:
        exp["pcb_strings"] = sum(1 for i in items if isinstance(i, dict) and not i.get("dot"))
    if isinstance(sch_components, int) and sch_components > 0:
        exp["sch_components"] = sch_components
    return exp


def judge_project_archive(expected: dict[str, Any] | None,
                          actual: dict[str, Any] | None) -> dict[str, Any]:
    """工程包对账。三态：True 对得上 / False 缺内容或对不上 / None 没读成。"""
    exp = dict(expected or {})
    act = actual if isinstance(actual, dict) else {}
    if not act or act.get("error") or not act.get("exists"):
        return {"ok": None, "issues": [], "unverified": [],
                "unknown": str((act or {}).get("error") or "无工程包检查结果"),
                "expected": exp, "actual": None}
    issues: list[str] = []
    if act.get("pcb_docs", 0) < 1:
        issues.append("工程包里没有 PCB 文档域")
    elif act.get("pcb_content", 0) <= 0:
        issues.append("工程包里的 PCB 文档是空的（没有任何器件/走线/过孔/丝印记录）")
    want_comps = exp.get("pcb_components")
    if not issues and isinstance(want_comps, int) and want_comps > 0:
        got = act.get("pcb_components", 0)
        if got != want_comps:
            issues.append(f"工程包里 PCB 器件数对不上：PCB 阶段记 {want_comps}、工程包解析出 {got}")
    want_str = exp.get("pcb_strings")
    if not issues and isinstance(want_str, int) and want_str > 0:
        got = act.get("pcb_strings", 0)
        if got < want_str:
            issues.append(f"工程包里 PCB 丝印文字少了：PCB 阶段记 {want_str}、工程包解析出 {got}")
    want_sch = exp.get("sch_components")
    if not issues and isinstance(want_sch, int) and want_sch > 0:
        if act.get("sch_components", 0) <= 0:
            issues.append("工程包里原理图域没有器件记录")
    return {
        "ok": not issues,
        "issues": issues,
        "unverified": [],
        "expected": exp,
        "actual": {k: act.get(k) for k in (
            "exists", "bytes", "pcb_docs", "sch_docs", "pcb_components", "pcb_vias",
            "pcb_strings", "pcb_primitives", "pcb_fills", "pcb_content",
            "sch_components", "sch_wires")},
    }


def verify_project_archive(path: str | Path, pcb_res: dict[str, Any] | None,
                           sch_components: int | None = None) -> dict[str, Any]:
    """一次做完：读工程包 → 取期望 → 对账。"""
    actual = inspect_project_archive(path)
    expected = archive_expected(pcb_res, sch_components)
    out = judge_project_archive(expected, actual)
    out["path"] = str(path)
    return out


def apply_archive_verdict(pcb_res: dict[str, Any], rb: dict[str, Any]) -> dict[str, Any]:
    """把工程包自检结果写进 pcb 报告：不通过就降 FAILED，保留原 verdict 供追溯。

    ok=None（工程包没导出来 / 没权限读）不动 verdict —— 校验器没跑成不能把好板判死。
    """
    pcb_res["archive"] = rb
    if rb.get("ok") is False:
        pcb_res["verdictBeforeArchiveCheck"] = pcb_res.get("verdict")
        pcb_res["verdict"] = "FAILED"
        pcb_res["error"] = ("交付工程包自检失败：" + "；".join(rb.get("issues") or [])
                            + "（导出的工程包里板子缺内容，不能按可交付报）")
    return pcb_res

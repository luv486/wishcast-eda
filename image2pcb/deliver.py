"""交付打包：把成品文件收进一个 zip，附 manifest（含 SHA256），方便一次下载。"""

from __future__ import annotations

import hashlib
import json
import time
import zipfile
from pathlib import Path

from .preprocess import PreprocessResult
from .verify import verify_to_text


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_manifest(result: PreprocessResult, out_dir: str | Path, report: dict) -> dict:
    out = Path(out_dir).expanduser()
    files = []
    for name in ["gerber.zip", "preview.png", "ORDER_NOTES.txt", "verify.json",
                 "board.json", "preprocess.json", "eda_report.json"]:
        p = out / name
        if p.is_file():
            files.append({"name": name, "size": p.stat().st_size, "sha256": _sha256(p)})
    for p in sorted(out.glob("*.epro2")):
        files.append({"name": p.name, "size": p.stat().st_size, "sha256": _sha256(p)})

    return {
        "tool": "image2pcb",
        "style": "enig（沉金露铜）",
        "source": Path(result.spec.get("source", "")).name,
        "board_mm": [result.board.get("board_w"), result.board.get("board_h")]
        if result.board else None,
        "art_mm": [result.width_mm, result.height_mm],
        "outline": result.spec.get("outline"),
        "holes": result.board.get("hole_positions") if result.board else [],
        "shapes": result.contours,
        "gold_ratio": round(result.gold_area_px / max(1, result.total_area_px), 4),
        "verify_ok": bool((report.get("verify") or {}).get("ok")),
        "warnings": result.warnings,
        "files": files,
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def build_deliverable(result: PreprocessResult, out_dir: str | Path, report: dict,
                      stem: str) -> Path:
    """打一个 <stem>_下单包.zip，内含 Gerber、工程、预览、清单、自检。"""
    out = Path(out_dir).expanduser()
    manifest = build_manifest(result, out, report)
    mpath = out / "manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    target = out / f"{stem}_下单包.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        written = set()
        for f in manifest["files"]:
            p = out / f["name"]
            if p.is_file():
                zf.write(p, arcname=f["name"])
                written.add(f["name"])
        zf.write(mpath, arcname="manifest.json")
        if "ORDER_NOTES.txt" not in written and (out / "ORDER_NOTES.txt").is_file():
            zf.write(out / "ORDER_NOTES.txt", arcname="ORDER_NOTES.txt")
        vtext = out / "verify.txt"
        vtext.write_text(verify_to_text(report.get("verify") or {"ok": False, "checks": []}) + "\n",
                         encoding="utf-8")
        zf.write(vtext, arcname="verify.txt")
    return target

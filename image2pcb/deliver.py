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
                 "board.json", "preprocess.json", "eda_report.json",
                 "mask.png", "back_mask.png", "back_keyholes.json", "outline.svg",
                 "silk_keyholes.json", "silk_mask.png",
                 "back_silk_keyholes.json", "back_silk_mask.png",
                 "try_all.png", "try_all.json", "variants.json"]:
        p = out / name
        if p.is_file():
            files.append({"name": name, "size": p.stat().st_size, "sha256": _sha256(p)})
    # 只收本次生成的 epro2。同一目录重跑会累积旧工程，
    # glob("*.epro2") 会把上一次那份也塞进下单包，用户分不清哪个是最新。
    epro_name = ((report or {}).get("epro2") or {}).get("name")
    if epro_name:
        p = out / epro_name
        if p.is_file():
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
        "gold_ratio": result.spec.get("gold_ratio"),
        "gold_ratio_total": result.spec.get("gold_ratio_total"),
        "gold_downgraded": result.spec.get("gold_downgraded"),
        "gold_max_ratio": result.spec.get("gold_max_ratio"),
        "back_mode": result.spec.get("back_mode"),
        "back_shapes": result.spec.get("back_shapes"),
        "silk_shapes": result.spec.get("silk_shapes"),
        "colorize": result.spec.get("colorize"),
        "stroke_mode": (result.spec.get("color_info") or {}).get("stroke", {}).get("mode"),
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

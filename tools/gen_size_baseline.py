#!/usr/bin/env python3
"""从历史真机产物生成「同需求面积基线」——尺寸合理性检查的唯一裁判依据。

为什么要一个独立生成器，而不是运行时自己边跑边学：
  1. **可审计**。基线文件进 git，谁都能看见中位数是拿哪几块板算的、剔掉了谁。
     运行时自增长的基线是黑箱，出了问题只能猜。
  2. **不被污染**。第一次跑就偏了 30% 的板子，如果它自己进了基线，
     下次就"合理"了 —— 判定就变成追着自己尾巴跑。
  3. **口径稳定**。同一句需求改一个字，分组就变，不该拿旧基线去套新需求。

分组键 = 板型 + 功能集 + 输入/输出/电流。不用原文：原文措辞会变（多说一句"要能过回流焊"
就换一组），而这四个字段决定了板子多大。

剔除规则用 IQR（1.5 倍四分位距），不用手写黑名单：
  2026-12-12 的 DS1 十次真机里，v4 = 941mm²（板框旋转方向修正前的板子）、
  v6 = 1988mm²（板框翻倍那次，DRC 仍判 PASS）—— 这两个是 bug 产物，不该进基线。
  但"哪个是 bug"这件事不该由我记名单，交给统计：IQR 会同时把偏小和偏大的都剔掉，
  规则本身可以写进文档、别人能复核。

用法:
  python tools/gen_size_baseline.py --runs 'ds1_v1[2-9]'   # 只收同代代码的产物
  python tools/gen_size_baseline.py --dry                  # 只打印分组与剔除结果
  python tools/gen_size_baseline.py --min-n 3              # 少于 3 个样本的组不写（默认）

为什么要 `--runs` 限定：同一句话，2026-12-10 的 decouple_v*（653~835mm²，布局代码还不成熟）
和 12-12 的 ds1_v12+（清铜修复后，1098~1194mm²）**差 30% 以上，但需求一字不差**。
把它们混在一组，基线中位数会被拖到 1098，区间宽到 162~1710 —— 那样 ±15% 什么都抓不住。
所以基线按「同代代码」分组，用显式 glob 划代并在 JSON 里记下用了哪一代。
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "wishcast" / "baselines" / "size_baseline.json"


def _num(x) -> str:
    """统一的数字写法：12 / 3.3 / 0.5，不出现 12.0 与 12 两种键。"""
    if x is None:
        return "-"
    try:
        f = float(x)
    except (TypeError, ValueError):
        return str(x)
    return f"{f:g}"


def spec_key(spec: dict) -> str:
    """板型 + 功能集 + 电源参数。功能集排序，保证同样能力不同说法落到同一组。"""
    p = spec.get("power") or {}
    fns = sorted(spec.get("functions") or [])
    return "|".join([
        str(spec.get("board_type") or "unknown"),
        ",".join(fns) or "-",
        f"{_num(p.get('input_voltage_v'))}->{_num(p.get('output_voltage_v'))}"
        f"@{_num(p.get('output_current_a'))}A",
    ])


def _area(size_mm) -> float | None:
    try:
        if not size_mm or len(size_mm) < 2:
            return None
        w, h = float(size_mm[0]), float(size_mm[1])
    except (TypeError, ValueError):
        return None
    return round(w * h, 1)


def _samples(out_dir: Path, patterns: list[str]) -> list[dict]:
    """扫 out/*/eda_project.json：只要 PASS 且有板框尺寸的。patterns 是目录名 glob。"""
    rows = []
    for proj in sorted(out_dir.iterdir()):
        if not proj.is_dir():
            continue
        if not any(fnmatch.fnmatch(proj.name, p) for p in patterns):
            continue
        pj = proj / "eda_project.json"
        sj = proj / "spec.json"
        if not pj.exists() or not sj.exists():
            continue
        try:
            d = json.loads(pj.read_text(encoding="utf-8"))
            spec = json.loads(sj.read_text(encoding="utf-8"))
        except Exception:
            continue
        size = (d.get("pcb_layout") or {}).get("sizeMm")
        area = _area(size)
        # 失败跑没有 sizeMm；PASS_WITH_WARNING 也是交付过的板，同一个尺寸口径
        if d.get("pcb_verdict") not in ("PASS", "PASS_WITH_WARNING") or area is None:
            continue
        rows.append({
            "run": proj.name,
            "key": spec_key(spec),
            "sizeMm": [str(size[0]), str(size[1])],
            "area": area,
        })
    return rows


def _quantile(s: list[float], p: float) -> float:
    """线性插值分位数（与 statistics.quantiles inclusive 一致，自己写是为了不依赖版本）。"""
    if not s:
        return 0.0
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def _iqr_keep(areas: list[float]) -> tuple[list[float], list[float], dict]:
    """返回 (留下, 剔除, 统计)。样本 <4 不过滤 —— IQR 在 3 个点上没有意义。"""
    if len(areas) < 4:
        return list(areas), [], {"rule": "n<4 不过滤"}
    s = sorted(areas)
    q1, q3 = _quantile(s, 0.25), _quantile(s, 0.75)
    iqr = q3 - q1
    lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    keep = [a for a in s if lo <= a <= hi]
    drop = [a for a in s if a < lo or a > hi]
    return keep, drop, {"rule": "IQR×1.5", "q1": round(q1, 1), "q3": round(q3, 1),
                        "lo": round(lo, 1), "hi": round(hi, 1)}


def build(out_dir: Path, min_n: int = 3, patterns: list[str] | None = None) -> dict:
    patterns = patterns or ["*"]
    rows = _samples(out_dir, patterns)
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(r["key"], []).append(r)

    out: dict[str, dict] = {}
    for key, items in sorted(groups.items()):
        areas = [i["area"] for i in items]
        keep, drop, stat = _iqr_keep(areas)
        if len(keep) < min_n:
            continue
        kept = [i for i in items if i["area"] in keep]
        # 长宽中位数：给「定框布局」当目标外形用（2026-12-13）。
        # 只记面积不够 —— 面积相同但 40×25 和 32×32 是两种板，
        # 定框要的是形状，而形状不能从面积反推。
        ws = [float(i["sizeMm"][0]) for i in kept]
        hs = [float(i["sizeMm"][1]) for i in kept]
        area_med = statistics.median(keep)
        # 标称外形 = **真实存在过的那一块**（面积最接近中位数的样本）。
        # 不拿"W 中位 × H 中位"去拼一个组合值：33.13 和 32.89 各自都是出现过最多的值，
        # 但它俩拼起来的 33.13×32.89 从来没有任何一跑做出过。拿一个虚构外形当目标，
        # 尺寸守门就会一直判"不合格"（2026-12-13 差点这么干）。
        nominal = min(kept, key=lambda i: abs(i["area"] - area_med))
        out[key] = {
            "n": len(keep),
            "areaMedianMm2": round(area_med, 1),
            "sizeMedianMm": [round(statistics.median(ws), 2),
                             round(statistics.median(hs), 2)],
            # 标称外形：尺寸守门的目标（"抽到与它一致的那一次才放行"）
            "sizeNominalMm": [float(nominal["sizeMm"][0]), float(nominal["sizeMm"][1])],
            "nominalRun": nominal["run"],
            # P75 给「定框布局」用，中位数给「尺寸合理性判定」用 —— 两个口径服务两个目标：
            # 判定要"典型值"（中位），定框要"装得下"（P75）。用中位当框，等于有一半历史板
            # 放不进这个框；2026-12-13 v20 就是这么卡死的（33.13 框内引擎原地挣扎，
            # 600s 被砍，产物为空）。
            "sizeP75Mm": [round(_quantile(sorted(ws), 0.75), 2),
                          round(_quantile(sorted(hs), 0.75), 2)],
            "keepAreas": sorted(keep),
            "droppedAreas": sorted(drop),
            "report": sorted({i["run"] for i in items if i["area"] in keep}),
            "iqr": stat,
        }
    return {
        "generated_by": "tools/gen_size_baseline.py",
        "generated_from": str(out_dir.as_posix()),
        "source_glob": patterns,
        "samples_scanned": len(rows),
        "min_n": min_n,
        "groups": out,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default=str(ROOT / "out"))
    ap.add_argument("--min-n", type=int, default=3)
    ap.add_argument("--runs", default="*",
                    help="目录名 glob，逗号分隔。划代用：'ds1_v1[2-9]' 只收清铜修复后的板")
    ap.add_argument("--dry", action="store_true", help="只打印，不写文件")
    ap.add_argument("--json", default=str(OUT))
    a = ap.parse_args()

    patterns = [p.strip() for p in a.runs.split(",") if p.strip()]
    data = build(Path(a.out_dir), a.min_n, patterns)
    if not data["groups"]:
        print(f"没有足够样本（扫到 {data['samples_scanned']} 个 PASS 产物），不生成基线")
        return 1
    for key, g in data["groups"].items():
        print(f"\n{key}")
        print(f"  n={g['n']}  中位数 {g['areaMedianMm2']}mm²  "
              f"外形中位 {g['sizeMedianMm'][0]}×{g['sizeMedianMm'][1]}mm  "
              f"区间 [{g['iqr'].get('lo')}, {g['iqr'].get('hi')}]  {g['iqr'].get('rule')}")
        print(f"  留: {g['keepAreas']}")
        if g["droppedAreas"]:
            print(f"  剔: {g['droppedAreas']}  ← 离群（bug 产物/异常布局）")
        print(f"  来自: {', '.join(g['report'])}")
    if a.dry:
        print("\n--dry：未写文件")
        return 0
    p = Path(a.json)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n写入 {p}（{len(data['groups'])} 组）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

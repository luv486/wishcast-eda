"""第三方 .epro2 格式兼容性回归（不依赖 pytest，可直接 python 跑）。

历史事故都出在「字段/头部形状猜错 → 静默丢数据」：
  - DOCHEAD 可能整个没有 ticket（库域），正则必填 ticket 会让整段文档域消失
  - 头部 id 之后可能还有 firstTicket，非贪婪抓 id 会抓到脏串
  - 空载荷 `...|||` 是合法占位记录，不是解析失败
  - 一个工程常有多块 PCB，只取第一块会拿到空样板域

样本取自官方 easyeda/easyeda-viewer 仓的 samples/：真实项目 RA6E2 开源板、
ESP32S31 开发板，以及官方的「全类型测试工程」。样本不进仓库（out/ 已忽略）。

用法：
  python tests/test_epru_format.py            # 自带 runner
  python -m pytest tests/test_epru_format.py  # 也可被 pytest 收集
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import epru_read  # noqa: E402

SAMPLES = ROOT / "out" / "oss_samples"
MISSING: list[str] = []


def _parse(name: str):
    p = SAMPLES / f"{name}.epro2"
    if not p.exists():
        MISSING.append(name)
        return None
    return epru_read.summarize(epru_read.parse(epru_read._load_text(p)))


def test_no_payload_failure():
    """载荷解析失败必须为 0。空载荷是合法占位，不能计入。"""
    for name in ("RA6E2", "ESP32S31", "full-objects"):
        s = _parse(name)
        if s is None:
            continue
        assert s["bad_payload"] == 0, f"{name} 有 {s['bad_payload']} 条载荷解析失败"


def test_all_pcb_boards_kept():
    """多块 PCB 必须全部保留，不能只取第一块。"""
    # RA6E2 同一工程存了 4 份 PCB 版本备份；ESP32S31 是空样板 + 正式板
    for name, least in (("RA6E2", 4), ("ESP32S31", 2), ("full-objects", 5)):
        s = _parse(name)
        if s is None:
            continue
        assert len(s["pcbs"]) >= least, f"{name} 只取了 {len(s['pcbs'])} 块 PCB"


def test_real_board_designators_and_part_numbers():
    """真实开发板：位号全覆盖，器件型号 / 立创编号高覆盖。"""
    s = _parse("ESP32S31")
    if s is None:
        return
    board = max(s["pcbs"], key=lambda p: len(p["components"]))
    comps = board["components"]
    assert len(comps) == 291, len(comps)
    assert all(c["ref"] for c in comps)
    assert sum(1 for c in comps if c["dev"]) == len(comps)
    # 少数结构件 / 网络标识没有 Supplier Part，属正常
    assert sum(1 for c in comps if c["lcsc"]) >= len(comps) - 10
    assert len(board["pad_nets"]) == 1390, len(board["pad_nets"])
    assert len(board["nets"]) > 150, len(board["nets"])


def test_layer_semantics_cross_version():
    """层号语义跨工程一致：3=顶丝印、4=底丝印、11=板框。
    drawSilk 硬编码的就是 3/4，这条一旦漂移，丝印会画错层且不报错。"""
    for name in ("RA6E2", "ESP32S31"):
        s = _parse(name)
        if s is None:
            continue
        layers = s["pcbs"][0]["layers"]
        assert layers.get(3) == "TOP_SILK", f"{name} 3={layers.get(3)}"
        assert layers.get(4) == "BOT_SILK", f"{name} 4={layers.get(4)}"
        assert layers.get(11) == "OUTLINE", f"{name} 11={layers.get(11)}"
        assert layers.get(1) == "TOP" and layers.get(2) == "BOTTOM"


def test_small_board_rotation_and_bom():
    """小板的旋转角（PCB 域叫 angle）与 BOM 聚合。"""
    s = _parse("RA6E2")
    if s is None:
        return
    board = s["pcbs"][0]
    assert len(board["components"]) == 35, len(board["components"])
    assert {c["rotation"] for c in board["components"]} <= {0, 90, 180, 270}
    assert len(board["pad_nets"]) == 175, len(board["pad_nets"])
    assert any(len(b["refs"]) > 1 for b in board["bom"])


def test_own_project_regression():
    """自产工程回归：新解析路径不能改变已有结果。"""
    p = ROOT / "out" / "decouple_v6" / "manufacturing" / "project.epro2"
    if not p.exists():
        MISSING.append("out/decouple_v6")
        return
    s = epru_read.summarize(epru_read.parse(epru_read._load_text(p)))
    board = s["pcbs"][0]
    assert len(board["components"]) == 17, len(board["components"])
    assert all(c["ref"] for c in board["components"])
    assert sum(1 for c in board["components"] if c["lcsc"]) == 17
    assert board["editVersion"] == "4.1.126", board["editVersion"]


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    bad = 0
    for t in tests:
        try:
            t()
            print(f"  ✅ {t.__name__} — {t.__doc__.splitlines()[0]}")
        except AssertionError as e:
            bad += 1
            print(f"  ❌ {t.__name__} — {e}")
        except Exception as e:                       # noqa: BLE001
            bad += 1
            print(f"  💥 {t.__name__} — {type(e).__name__}: {e}")
    if MISSING:
        print(f"\n跳过（缺样本）: {', '.join(sorted(set(MISSING)))}")
    print(f"\n{len(tests) - bad}/{len(tests)} 通过")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

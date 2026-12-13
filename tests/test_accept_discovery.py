# -*- coding: utf-8 -*-
"""一键验收的 L0 不能靠手写清单。

2026-12-14 实测：仓库里 python 单测从 9 个长到 17 个，`L0_QUICK` 手写清单还停在 9 个。
漏掉的 8 个恰好是最硬的几条：注入失败审计、允许悬空名单、尺寸守门、质量门分档、
规则表对账、量化测量、模板语法体检、gild 预处理。

而"一键验收"存在的理由就是防"漏掉看起来没问题的那一步"——用一份手写清单去防漏，
等于把漏做成结构性的。所以改成扫描 + 显式豁免 + 未归类即失败。

这个测试钉三件事：
1. 仓库当前所有 tests/*.py、tests/*.mjs 都被扫到（或写进了豁免表）；
2. 豁免表里每一条都必须有理由（空理由 = 变相静默跳过）；
3. 塞一个没人认识的文件进去，必须被判成"未归类"（否则防漏机制本身是失效的）。
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.accept import _L0_EXEMPT, _discover_l0  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"[PASS] {name}" + (f"：{detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"[FAIL] {name}" + (f"：{detail}" if detail else ""))


def main() -> int:
    items, unclassified = _discover_l0()

    check("仓库里的测试文件没有未归类的", not unclassified,
          str(unclassified) if unclassified else f"{len(items)} 项全被扫到")

    # 每一项都得真的指向 tests/ 下的文件，别扫出个不存在的路径
    missing = [cmd for _, cmd in items
               if len(cmd) >= 2 and not (ROOT / cmd[-1]).exists()]
    check("扫出来的每一项都指向真实文件", not missing, str(missing[:3]))

    # 豁免表必须带理由：空字符串就是"我就想跳过它"
    bad_exempt = [k for k, v in _L0_EXEMPT.items() if not (v or "").strip()]
    check("豁免表里每条都有理由", not bad_exempt, str(bad_exempt))

    # 防漏机制自检：
    #   a) 新写的 test_*.py 必须自动进清单（这才是"以后不会再漏"的主保证）；
    #   b) 名字不带 test_/check_ 前缀、但其实是个检查的脚本，必须被判成未归类
    #      （靠 a 兜不住它：glob 匹配不到，就永远不会被执行）。
    with tempfile.TemporaryDirectory(prefix="wc_l0_") as td:
        tmp = Path(td)
        (tmp / "test_known.py").write_text("print('ok')\n", encoding="utf-8")
        (tmp / "test_nobody_added_me.py").write_text("print('ok')\n", encoding="utf-8")
        (tmp / "diagnose_board.py").write_text("print('ok')\n", encoding="utf-8")
        (tmp / "notes.txt").write_text("不是测试\n", encoding="utf-8")
        got_items, got_unclassified = _discover_l0(tmp)
        names = [c[-1] for _, c in got_items]
        check("新写的 test_*.py 自动进清单（不需要谁记得去登记）",
              any("test_nobody_added_me.py" in n for n in names), str(names))
        check("名字不合规的检查脚本 → 判成未归类，不许静默不跑",
              "diagnose_board.py" in got_unclassified, str(got_unclassified))
        check("非 .py/.mjs 文件不参与判定（notes.txt 不算漏）",
              "notes.txt" not in got_unclassified)
        check("已知文件正常进清单",
              any("test_known.py" in n for n in names))

    print("-" * 70)
    print(f"结果：{PASS}/{PASS + FAIL} 通过")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

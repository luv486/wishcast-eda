# -*- coding: utf-8 -*-
"""生成前的需求闸门：认不出的需求必须在建任何东西之前拒绝。

2026-12-14 之前的行为（问题）：
    $ python -m wishcast "随便做点什么"
    解析：板型=generic ... 置信度=0.15
    选型：1 项，BOM 估算 ¥0.02
    校验：PASS（通过 2/3，错误 0，警告 1）
    制造文件：.../manufacturing
—— 一颗 100nF 的"板子"、校验印 PASS、制造文件照落。用户看到的是"做完了"，
实际是"没听懂"。这比报错更坏，而且直接违反项目自己的 G25「证据不足不猜」。

现在：预检 verdict=unsupported → 打印拒绝理由 + 退出码 2 + 不落任何产物。
`--no-preflight` 保留旧行为（调试用），这条也要钉住，否则闸门一旦误判就没退路。

这个测试跑的是真 CLI 入口（cli.main），不是复制一份判断逻辑，
所以"闸门挂在哪一步"也一起被钉住了。
"""
import io
import shutil
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.cli import main  # noqa: E402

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


def run(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv)
    return code, buf.getvalue()


def main_test() -> int:
    base = Path(tempfile.mkdtemp(prefix="wc_gate_"))
    try:
        # --- 1) 认不出的需求：拒绝，且不落产物 -------------------------------
        out1 = base / "garbage"
        code, text = run(["随便做点什么", "--out", str(out1)])
        check("认不出的需求 → 退出码 2", code == 2, f"实际 {code}")
        check("认不出的需求 → 一个文件都不落", not out1.exists(), str(out1))
        check("拒绝对话要说清是「认不出板型」而不是「缺参数」",
              "认不出要做什么板" in text and "补数字没用" in text)
        check("拒绝对话要给出能做的板型清单",
              "555 定时/呼吸灯" in text and "USB 转串口" in text)
        # 注意：'板型=通用电源板' 这行是识别结果，留着是对的；
        # 不许出现的是把它当成"能做的部分"（can_do 里 generic 是占位不是能力）
        check("拒绝对话不能自相矛盾地把「通用电源板」列成能做的部分",
              "这句里能做的部分" not in text)
        check("拒绝对话要给逃生门", "--no-preflight" in text)

        # --- 2) 超能力的词：拒绝，并点名是哪个词 -----------------------------
        out2 = base / "bluetooth"
        code, text = run(["做个蓝牙音箱", "--out", str(out2)])
        check("超能力需求 → 退出码 2", code == 2, f"实际 {code}")
        check("超能力需求 → 不落产物", not out2.exists())
        check("拒绝对话要点名超能力的词与原因",
              "蓝牙" in text and "无线射频" in text)

        # --- 3) 正常需求不许被误拦 -------------------------------------------
        out3 = base / "ok"
        code, text = run(["12V输入，3.3V/500mA稳压输出", "--out", str(out3), "--backend", "mock"])
        check("规范需求 → 仍然能生成", code == 0 and (out3 / "spec.json").exists(),
              f"退出码 {code}")
        check("规范需求的输出不出现拒绝字样", "拒绝生成" not in text)

        # --- 4) 缺参数但板型认得出：不拦（默认值 + 警告是既定行为） ----------
        out4 = base / "usb"
        code, _ = run(["做一个USB转串口的小板，引出TXD和RXD", "--out", str(out4),
                       "--backend", "mock"])
        check("缺电压电流但板型认得出 → 不拦", code == 0 and (out4 / "spec.json").exists(),
              f"退出码 {code}")

        # --- 5) 逃生门：--no-preflight 恢复旧行为 ----------------------------
        out5 = base / "forced"
        code, text = run(["随便做点什么", "--out", str(out5), "--backend", "mock",
                          "--no-preflight"])
        check("--no-preflight → 允许硬跑（旧行为）", code == 0 and out5.exists(),
              f"退出码 {code}")
        check("--no-preflight → 不再出现拒绝字样", "拒绝生成" not in text)
    finally:
        shutil.rmtree(base, ignore_errors=True)

    print("-" * 70)
    print(f"结果：{PASS}/{PASS + FAIL} 通过")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main_test())

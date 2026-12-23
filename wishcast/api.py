"""面向程序调用的稳定入口（README 里承诺的 SDK）。

为什么是 CLI 的进程内薄封装，而不是第二套实现：

  这个项目最忌"两份实现各自漂移"—— 预检闸门、退出码、落盘字段、交付结论
  全在 `cli.main()` 一条链路上。SDK 若自己重写一遍，迟早出现"CLI 拒了、
  SDK 放行"。所以 `generate()` 在进程内调 `cli.main(argv)` 并捕获标准输出，
  再从落盘读回结构化结果：CLI 与 SDK 走的永远是同一套代码。

公开契约（其余模块视为内部实现，不保证不破坏）：

  preflight(wish) -> dict        需求预检（纯确定性、毫秒级、零 EDA 依赖）
  plan(wish) -> dict             解析 + 选型 + 电气规则校验（不落盘、不启 EDA）
  generate(wish, out, ...) -> dict  完整生成（落盘；backend="lceda" 需要 EDA 客户端）
  WishcastError                  被拒绝 / 用法错（退出码 2）时抛出

`generate()` 返回的 `state` 与 `exit_code` 对齐 delivery.EXIT_BY_STATE：

  READY / SIMULATED -> 0   可以往下走
  DEFECT            -> 1   确认有缺陷 → 改板
  UNVERIFIED        -> 3   检查器没跑起来 → 修环境

只有"被拒绝、根本没生成"（无产物）才抛 `WishcastError`；生成出来了但
有缺陷 / 未判定，不抛异常，由调用方看 `ok` / `state` / `delivery`。
"""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from typing import Any


class WishcastError(Exception):
    """需求被拒或调用方式错误（退出码 2）。此时没有产出任何产物。"""

    def __init__(self, message: str, *, exit_code: int = 2, log: str = "",
                 result: dict[str, Any] | None = None):
        super().__init__(message)
        self.exit_code = exit_code
        self.log = log
        self.result = result


def _require_wish(wish: Any) -> str:
    if not isinstance(wish, str) or not wish.strip():
        raise WishcastError("需求文本不能为空，例如 \"12V 转 3.3V/500mA 的降压板\"")
    return wish


def preflight(wish: str) -> dict[str, Any]:
    """需求预检：返回 verdict / gaps / unsupported / capability / ai_prompt 等。

    纯确定性、不联网、不启 EDA。前端拿它决定"弹不弹窗、弹什么"。
    """
    from .preflight import preflight as _pf
    return _pf(_require_wish(wish))


def plan(wish: str, *, topology: str | None = None) -> dict[str, Any]:
    """数据层计划：解析 → 选型/BOM → 电气规则校验。

    不写文件、不启动 EDA、不调用任何模型。返回的 dict 与一次生成落盘的
    `spec.json` / `plan` / `bom_effective.json` / `checks.json` 同源同构，
    适合给前端预览"这句话会被做成什么"。
    """
    from . import lcsc
    from .bomfile import finalize_bom
    from .design import bom_total_cost, build_bom, make_plan
    from .parser import parse_wish
    from .preflight import preflight as _pf
    from .verify import run_checks

    text = _require_wish(wish)
    pf = _pf(text)
    spec = parse_wish(text)
    steps = make_plan(spec)
    bom = build_bom(spec)
    report = run_checks(spec, bom)
    out = {
        "wish": text,
        "preflight": {
            "verdict": pf["verdict"],
            "unsupported": [u.get("term") for u in (pf.get("unsupported") or [])],
            "gaps": [g.get("label") for g in (pf.get("gaps") or [])],
        },
        "spec": spec.to_dict(),
        "plan": steps,
        "bom": finalize_bom(bom),
        "bom_total_cost_cny": bom_total_cost(bom),
        "budget": report.get("budget"),
        "lcsc_coverage": lcsc.coverage(bom),
        "checks": report,
    }
    if topology:
        # 拓扑覆盖是 CLI 透传给后端推理层的参数；plan 这里只如实记录，
        # 不在数据层假装改过 spec —— 改 spec 是后端的事，两处改会漂移。
        out["topology_override"] = str(topology)
    return out


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _read_result(out_path: Path, code: int, log: str) -> dict[str, Any]:
    """把一次生成的落盘读回成结构化结果。缺文件一律给 None，不臆造空 dict。"""
    dv = _read_json(out_path / "delivery.json")
    dv = dv if isinstance(dv, dict) else {}
    return {
        "ok": code == 0,
        "exit_code": code,
        "state": dv.get("state"),
        "headline": dv.get("headline"),
        "out_dir": str(out_path),
        "spec": _read_json(out_path / "spec.json"),
        "bom": _read_json(out_path / "bom_effective.json"),
        "checks": _read_json(out_path / "checks.json"),
        "delivery": dv,
        "eda": _read_json(out_path / "eda_project.json"),
        "log": log,
    }


def generate(wish: str, out: str | Path = "out", *, backend: str = "mock",
             pcb: bool = True, topology: str | None = None,
             bom_file: str | Path | None = None,
             preflight_gate: bool = True,
             extra_args: list[str] | None = None) -> dict[str, Any]:
    """完整生成一次：需求 → 设计意图/BOM/校验 →（可选）EDA 工程与制造文件。

    参数与 CLI 常用项一一对应，语义完全一致：

      backend          "mock"（离线，只验数据链路）或 "lceda"（需 EDA 客户端）
      pcb              False 等价于 --no-pcb（只出原理图）
      topology         "buck" / "boost" / "linear"，模板认不出主芯片时指定
      bom_file         等价于 --bom FILE.json
      preflight_gate   False 等价于 --no-preflight（调试用：连认不出的需求也硬跑）
      extra_args       其余 CLI 参数原样透传（如 ["--pcb-rounds", "1"]）

    返回 dict：ok / exit_code / state / headline / out_dir / spec / bom /
    checks / delivery / eda / log。

    被拒绝或参数用法错误（退出码 2，无产物）抛 `WishcastError`。
    """
    from . import cli

    text = _require_wish(wish)
    out_path = Path(out).expanduser().resolve()
    argv: list[str] = [text, "--out", str(out_path), "--backend", str(backend)]
    if not pcb:
        argv.append("--no-pcb")
    if topology:
        argv += ["--topology", str(topology)]
    if bom_file:
        argv += ["--bom", str(bom_file)]
    if not preflight_gate:
        argv.append("--no-preflight")
    if extra_args:
        argv += [str(a) for a in extra_args]

    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            code = int(cli.main(argv))
    except SystemExit as exc:  # argparse 用法错（choices 不符等）
        code = int(exc.code) if isinstance(exc.code, int) else 2
    log = buf.getvalue()

    res = _read_result(out_path, code, log)
    # 退出码 2 只可能是"被拒 / 用法错"，正常生成的结论码只有 0/1/3。
    # 不靠"delivery.json 不存在"判断：同一个 out 目录被复用时会残留上一次的
    # delivery.json，那样会把一次被拒读成一次成功。
    if code == 2:
        first = next((ln.strip() for ln in log.splitlines() if ln.strip()), "")
        # 不带 result：被拒时目录里可能残留上一次的产物，给出去会被当成这次的结论
        raise WishcastError(first or f"生成被拒绝或参数有误（退出码 {code}）",
                            exit_code=2, log=log)
    return res

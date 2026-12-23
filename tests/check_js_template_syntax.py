"""模板语法体检：先把占位符渲染掉，再让 node 真的解析一遍。

为什么需要这个：`wishcast/js/*.js` 不是普通 JS 文件，是带 `%CONFIG%` / `%ROUTER%`
占位符的模板。直接拿 `node --check` 或 `tests/check_js_syntax.mjs` 去查，
第一行就报 `Unexpected token '%'` —— 这个失败**一直在**，从 HEAD 版本到最新都一样，
于是它变成了"反正它总是红的"的噪声，真正的语法错误混在里面也看不出来。

最重的两个文件（pcb_stage.js 15 万字符、repair_only.js）恰好都是模板，
等于长期没有语法体检，只有"真机跑过没崩"这一条口头证据。

渲染后检查，才查的是**真正会被送进 EDA 执行的那段代码**。
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wishcast.backends import (_NC_JS, _PCB_STAGE_JS, _REPAIR_ONLY_JS,  # noqa: E402
                               _render_js, _render_nc_js, _render_pcb_js)

# 语法检查不关心取值，只要求"不破坏语法"。用最小但合法的实参。
_PCB_SUBS = {
    "%PROJECT%": '"x"', "%PROJNAME%": '"x"', "%TITLE%": '"x"', "%OUTDIR%": '"x"',
    "%SCH%": '"x"', "%BUDGET_MS%": "120000", "%COPPER_LAYERS%": "2",
    "%MAX_ROUNDS%": "3", "%DECOUPLING_PAIRS%": "[]", "%MAX_SIZE_MM%": "null",
    "%SIZE_GATE%": "null", "%DEV_FORCE_DRC_FAIL%": "false",
}
_REPAIR_CFG = {"netRules": [], "repair": True, "grid": 5,
               "page": {"w": 1169, "h": 826}}


def _node_check(name: str, code: str) -> bool:
    # 模板本体是"函数体"，不是模块：它以顶层 `return out;` 结束（EDA 侧会把它包成
    # RPC 处理函数执行）。裸查必然报 Illegal return statement，所以这里补一层包裹 ——
    # 包完还能顺带覆盖"顶层 await 是否在 async 上下文里"这件事。
    wrapped = "async function __wishcast_stage__() {\n" + code + "\n}\n"
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False,
                                     encoding="utf-8") as f:
        f.write(wrapped)
        p = f.name
    try:
        r = subprocess.run(["node", "--check", p], capture_output=True, text=True)
    finally:
        Path(p).unlink(missing_ok=True)
    if r.returncode == 0:
        print(f"  OK   {name}（渲染后 {len(code)} 字符）")
        return True
    err = (r.stderr or r.stdout or "").strip().splitlines()
    print(f"  FAIL {name}")
    for line in err[:6]:
        print(f"       {line}")
    return False


def main() -> int:
    cases = [
        ("pcb_stage.js", lambda: _render_pcb_js(_PCB_STAGE_JS, dict(_PCB_SUBS))),
        ("repair_only.js", lambda: _render_js(_REPAIR_ONLY_JS, dict(_REPAIR_CFG))),
        ("no_connect.js", lambda: _render_nc_js(_NC_JS, {"base": {}, "pins": []})),
    ]
    ok = 0
    for name, build in cases:
        try:
            code = build()
        except Exception as e:  # 占位符缺失/残留会被渲染器直接抛出来
            print(f"  FAIL {name}：渲染失败 {e}")
            continue
        if _node_check(name, code):
            ok += 1
    print(f"模板语法体检：{ok}/{len(cases)} 通过")
    return 0 if ok == len(cases) else 1


if __name__ == "__main__":
    raise SystemExit(main())

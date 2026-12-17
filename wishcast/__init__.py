"""wishcast — 许愿式硬件开发工具.

自然语言需求 -> 结构化设计意图 -> 选型/BOM -> 规则校验 -> EDA 工程生成。

设计原则：
- 运行时零模型调用：解析、选型、规则、电气校验、原理图是确定性的，同一输入
  同一结果；**PCB 布局不是** —— 布局由 EDA 引擎的 autoLayout 抽样产生，外层
  拿不到 seed，只能多抽几次挑合格的（详见 README「确定性到哪一层」）。
- wishcast 本体零第三方依赖，纯标准库。（同仓库的 `gild` 是另一条线，
  依赖 Pillow，已从 wishcast 的安装包中拆出，见 pyproject.toml。）
- 后端可插拔：mock 后端离线可跑；lceda 后端驱动嘉立创EDA专业版 CLI。

面向程序调用的稳定入口是 `wishcast.api`：

    from wishcast import generate, api

    api.preflight("12V 转 3.3V/500mA")       # 纯数据层，毫秒级
    api.plan("12V 转 3.3V/500mA")            # 解析+选型+规则校验，不启 EDA
    generate("12V 转 3.3V/500mA", out="out/demo", backend="mock")

`__all__` 里的其余符号是内部模块的直出（`parse_wish` / `make_plan` /
`build_bom` / `run_checks` / 后端类），保留给已有调用方，不承诺接口稳定；
新代码请走 `wishcast.api`。
"""
from .spec import DesignSpec, PowerSpec
from .parser import parse_wish
from .design import make_plan, build_bom
from .verify import run_checks
from .backends import MockBackend, LcedaBackend, BackendError
from .api import WishcastError, generate

# 注意：`preflight` / `plan` 只从 `wishcast.api` 导出，不在包顶层直出。
# 原因是包下有一个同名子模块 `wishcast/preflight.py`，顶层再导一个同名函数会
# 把 `wishcast.preflight` 这个属性从"模块"变成"函数"，让 `import wishcast.preflight`
# 之后的属性访问变成玄学。README 与 docstring 一律写 `from wishcast import api`。

__all__ = [
    # ---- 稳定入口（程序调用请用这些）----
    "api",
    "generate",
    "WishcastError",
    # ---- 内部直出（保留兼容，不承诺稳定）----
    "DesignSpec",
    "PowerSpec",
    "parse_wish",
    "make_plan",
    "build_bom",
    "run_checks",
    "MockBackend",
    "LcedaBackend",
    "BackendError",
]

__version__ = "0.1.0"

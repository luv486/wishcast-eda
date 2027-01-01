# 许愿式硬件开发工具（wishcast）

> 一句话需求 → 结构化设计意图 → 自动选型/BOM → 电气规则校验 → EDA 工程与制造文件
>
> 统一参赛话题：`#嘉立创EDA AI生态热身赛`
> 赛道：工具生态赛道 · 选题：许愿式硬件开发（交付形态：CLI / Python SDK）

## 这个项目解决什么问题

硬件开发的起点是"一句话想法"，但从想法到可投板的工程，中间横着 4 道坎：

1. **需求要靠人翻译**：客户说"锂电池供电、Type-C 充电的呼吸灯"，工程师要在脑子里翻译成电压轨、充电拓扑、定时参数。
2. **选型靠经验**：同样 12V→3.3V/0.5A，新手会顺手用 AMS1117，实际热耗 4.35W 直接烧板；老手才改开关降压。
3. **规则靠事后检查**：电容耐压、Type-C CC 下拉、I2C 上拉，漏一个就返板。
4. **改动靠重画**：需求一变，前面三步重来。

`wishcast` 把这 4 步压缩成一条可复现、可核验的命令行链路：**输入一句中文，输出带证据的设计意图、BOM、校验报告和制造文件清单**。

## 快速开始

`wishcast` 本体零第三方依赖，仅需 Python 3.10+（纯标准库）。同仓库的 `gild`
是另一条线，依赖 Pillow，不随 wishcast 安装，见 [配套工具 gild](#配套工具-gild同一会话桥的第二个入口)。

```bash
git clone https://github.com/luv486/wishcast-eda.git
cd wishcast-eda

# 1) 一句话生成设计
python -m wishcast "请做一块锂电池供电的555呼吸灯板，要能Type-C充电，呼吸周期2秒" --out out/demo

# 2) 跑全部测试案例
python tests/run_cases.py

# 3) 查看 EDA 客户端/CLI 状态（给人看的结论，--json 才出原始字段）
python -m wishcast --probe

# 4) 浏览器里试：本地前端（输入 → 预检 → 生成 → 报告），默认 http://127.0.0.1:8765
python -m wishcast.web
```

也可以装成命令（`pyproject.toml` 已配好，零运行时依赖）：

```bash
pip install -e .        # 装完即可直接用 wishcast，不必 python -m
wishcast --version
wishcast --help         # 参数分「常用 / 进阶 / 自测」三组
wishcast "5V 输入转 12V 输出，输出电流 1A" --out out/boost
```

Windows 下控制台若出现乱码，先执行 `chcp 65001`。

### 退出码与交付结论

每次生成都会给出一个**单一结论**，并写在最后一行（也落盘 `out/<目录>/delivery.json`）。
CI / 前端 / Agent 调它，不该靠 grep 输出里的 `PASS`：

| 退出码 | 结论 | 含义 | 该做什么 |
|---|---|---|---|
| 0 | `READY` / `SIMULATED` | 没有任何一方报"没做到" / 走的是 mock 后端 | 往下走 / 别当成产品效果 |
| 1 | `DEFECT` | 电气规则错、PCB 失败、引脚缺、器件悬空、需求里有做不了的 | 改板 |
| 2 | — | 需求超出能力被拒 / 参数用法错（不建工程、不落产物） | 改需求 |
| 3 | `UNVERIFIED` | 检查器没跑起来 / 后端一个工程都没产出 | 修环境，别拿这份报告当通过 |

`1` 和 `3` 分开是有意的：`1` 是板子的问题（去改板），`3` 是环境的问题（去修环境）。
合成一个"失败"，人就会拿一份空的 blockers 当证据，去查一个根本不存在的冲突。

### 作为 SDK 调用（`wishcast.api`）

`wishcast.api` 是面向程序调用的稳定入口；`__all__` 里其余符号是内部模块直出，
不承诺接口不破坏。SDK **不是第二套实现** —— `generate()` 在进程内调
`cli.main(argv)` 并捕获输出，再从落盘读回结构，所以 CLI 与 SDK 永远是同一套
预检闸门、同一种退出码、同一份落盘字段。

```python
from wishcast import api, generate, WishcastError

api.preflight("12V 转 3.3V/500mA")   # 纯数据层，毫秒级，不启 EDA
api.plan("12V 转 3.3V/500mA")        # 解析 + 选型 + 规则校验，不落盘
r = generate("锂电池供电的555呼吸灯板，Type-C充电，周期2秒", out="out/demo")
print(r["state"], r["headline"])     # SIMULATED / READY / DEFECT / UNVERIFIED
```

| 函数 | 做什么 | 落盘 | 启 EDA |
|---|---|---|---|
| `api.preflight(wish)` | 需求预检（能力边界、缺口、对齐提示词） | 否 | 否 |
| `api.plan(wish, topology=None)` | 解析 → 选型/BOM → 电气规则校验 | 否 | 否 |
| `api.generate(wish, out, ...)` | 完整生成，返回结构化结果 | 是 | 取决于 `backend` |

`generate()` 返回 `ok / exit_code / state / headline / out_dir / spec / bom /
checks / delivery / eda / log`。只有「被拒绝 / 用法错」（退出码 2，没产出任何
产物）才抛 `WishcastError`；生成出来了但有缺陷（`DEFECT`）或没验成
（`UNVERIFIED`）**不抛异常**，由调用方看 `ok` / `state` / `delivery`。
（`tests/test_api.py` 17 项钉住这些语义。）

### 确定性到哪一层（别把「可复现」说过头）

运行时零模型调用，说的是**数据层**可复现，不是整条链路：

| 层 | 是否确定 | 说明 |
|---|---|---|
| 解析 → 设计意图 → BOM → 电气规则校验 | ✅ 确定性 | 同输入逐字段一致，`tests/run_cases.py` 与 `api.plan()` 钉住 |
| 原理图生成（器件 / 网络 / 规则注入） | ✅ 确定性 | 同一份 BOM + 规则表，同一张图 |
| **PCB 布局与布线** | ❌ **抽样** | 布局由 EDA 引擎 `autoLayout` 产生，外层拿不到 seed（见 G37）。同代码同需求两次可能出两张不同的板（v41 抽 3 次、v43 抽 1 次） |

应对手段是布局抽签 + 阈值守门（尺寸 ±4%，最多 4 抽）：实测首抽命中
`p≈0.67`、4 抽内命中约 `93.8%`；抽不满就交付最后一次并标 `sizeGate.hit=false`
（质量门判 `DEGRADED`，报告里写明）。**所以「同一输入永远同一输出」只对前两层
成立，PCB 是概率能力，不是保证。**

### 并发、进度与旧产物（实际使用会遇到的三个坑）

- **同一时刻只允许一个进程驱动 EDA**：第二个进程直接报忙（退出码 `3`，消息里带占用者的
  pid 与开始时间），加 `--wait-lock <秒>` 可以等一会。两个进程抢同一个桌面客户端不会报错，
  只会把工程串掉（活动文档被切走、保存时序互相打断）。
- **进度打到 stderr**：PCB 阶段通常 1~3 分钟，期间每 20 秒报一次已用时间
  （`PCB 阶段进行中… 已 40s`）；`--json` 的 stdout 仍然只有一个 JSON 对象，不会被进度污染。
- **每次生成前清掉上一次的产物**：只删本工具写过的文件名与 `manufacturing/`，
  `--out` 里你自己放的文件不动。避免「这次 PCB 失败 / 加了 `--no-pcb`，目录里却还躺着
  上一块板的 `gerber.zip`」。

## 五个可运行测试案例

全部为纯标准库实现，不联网、不需要 EDA 客户端即可复现。

| 案例 | 输入需求 | 预期结果（可核验） |
|---|---|---|
| `case01_555_breathing_led` | 锂电池供电的 555 呼吸灯板，Type-C 充电，周期 2 秒 | 板型 `timer_led`；识别输入 3.7V、周期 2000ms；BOM 含 NE555 / TP4056 / Type-C-16P；定时周期反算 1.930s（偏差 3.5% ≤ 15%）；校验 `PASS` |
| `case02_boost_5v_to_12v` | 5V 输入转 12V 输出，输出电流 1A 的升压模块 | 板型 `boost`；输入 5V / 输出 12V / 1A；选 MT3608 + SS34 + 22µH；反馈分压按 Vout 反算；校验 `PASS` |
| `case03_buck_sensor_node` | 12V 输入，3.3V/500mA 稳压输出，带 OLED 显示和 I2C 温湿度传感器 | 板型 `buck`；12V→3.3V/0.5A；**规则判定 LDO 热耗 4.35W 不可接受，自动改选 MP1584EN 开关降压**；补齐 I2C 上拉与主控；校验 `PASS` |
| `case04_usb_uart` | 做一个USB转串口的小板，引出TXD和RXD | 板型 `usb_uart`；USB 5V 供电默认值；BOM 含 CH340C / Type-C / 排针；Type-C 两侧数据脚全接；校验 `PASS` |
| `case05_constrained_555` | 锂电池供电的 555 呼吸灯板，Type-C 充电，周期 2 秒，**成本控制在 10 元以内，尺寸不超过 35x30mm** | 解析出 `max_cost_cny=10.0`、`board_size_mm=[35,30]`（长边在前）；R10 用真实上限判定 BOM ¥2.39 ≤ ¥10；尺寸上限在 PCB 阶段作为布局取舍条件；校验 `PASS` |

运行输出示例：

```
运行 5 个案例
------------------------------------------------------------------------------
[PASS] case01_555_breathing_led  锂电池供电的 555 呼吸灯板（Type-C 充电）
[PASS] case02_boost_5v_to_12v  5V 转 12V / 1A 升压模块
[PASS] case03_buck_sensor_node  12V 转 3.3V/500mA 带 OLED 与 I2C 温湿度传感器
[PASS] case04_usb_uart  USB 转串口小板（CH340C + Type-C）
[PASS] case05_constrained_555  带成本与尺寸约束的 555 呼吸灯板
------------------------------------------------------------------------------
结果：5/5 通过
注意：以上全部走 mock 后端 —— 只验证需求解析/选型/电气规则，没有画原理图、没有 PCB。
      真实效果请用：python -m wishcast "<需求>" --backend lceda
工件：.../out
```

> 这 5 个 PASS 不证明产品能画板子。`manufacturing/*.gbr` 的内容是 `# simulated F_Cu`，
> 网表里 `NET VCC U1.8 C1.1` 是硬编码的（不管什么板型都一样）。它们证明的是"一句话
> 能稳定解析成同一份设计意图 + BOM + 规则"，真机效果必须 `--backend lceda` 才看得到。

每个案例产物（便于人工复核）：

```
out/caseXX/
├── spec.json            # 结构化设计意图（解析结果）
├── plan.json            # 设计任务 DAG
├── checks.json          # 规则校验报告（每条带证据数值）
├── bom.csv              # BOM（含选型理由列）
├── board_preview.svg    # 板框预览（mock）
└── manufacturing/       # 模拟网表 / Gerber / 钻孔 / 坐标文件
```

## 用外部 BOM 换料（可复现）

换一颗主芯片不必改代码，也不用 monkeypatch：写一个 JSON 文件描述改动，`--bom` 读入即可。
典型场景是降压板把 MP1584EN 换成 TPS54302DDCR（现成示例 `tests/bom_tps54302.json`）：

```bash
python -m wishcast "12V输入，3.3V/500mA稳压输出" --backend lceda \
  --out out/swap_tps54302 --bom tests/bom_tps54302.json
```

两种模式：

- **patch（默认）**：按位号覆盖默认 BOM 的某些字段，外围件原样保留。适合换料。

```json
{
  "mode": "patch",
  "note": "降压主芯片换成 TPS54302DDCR",
  "overrides": {
    "U1": {"value": "TPS54302DDCR", "part": "TPS54302DDCR 同步降压",
           "package": "TSOT-23-6", "lcsc": "C316459"}
  },
  "remove": ["R_COMP"],
  "add": [{"ref": "C_NEW", "value": "100nF", "part": "CAP 100nF/16V",
           "package": "0402", "kind": "capacitor", "rated_v": 16.0, "unit_price": 0.02}]
}
```

- **replace**：整份 BOM 由 `items` 数组给出，不再使用默认选型。

```json
{"mode": "replace", "items": [
  {"ref": "U1", "value": "TPS54302DDCR", "part": "TPS54302DDCR", "package": "TSOT-23-6",
   "kind": "ic", "qty": 1, "unit_price": 1.2, "lcsc": "C316459"}
]}
```

关键行为（都已单测覆盖）：

- 文件里显式写的 `lcsc` 是用户决定，**不会被内置编号表覆盖**，来源标记为 `external`；
  换料后立创编号仍是你指定的那个，不是被"纠正"回原型号。
- 位号写错、字段名拼错、缺必填字段都会**明确报错并列出可选值**，不静默无效。
- 产物目录落 `bom_effective.json`（实际生效 BOM，去掉内部标记）和 `bom_override.json`
  （变更摘要），同一文件重跑结果一致，便于复现与审计。

## 换器件的事实导出（AI 经验闭环第 1 环）

换一颗规则层没见过的芯片时，先把它的**真实引脚/库字段**导成事实 JSON，
作为 AI 提议"别名补丁 / 新器件归类"的输入。这一步只读器件库，不改工程、
不画线、不碰在线生成链路，纯确定性：

```bash
python -m wishcast --export-facts TPS563201 --out facts/tps563201.json
python -m wishcast --export-facts C116592     # 也可用立创编号；默认写到 out/
```

输出含逐脚归类、已知不接线脚（NC/内部 LDO/模式脚，带原因）、真正认不出的脚、
拓扑判定证据、以及给 AI 的结构化 `proposalHints`。**真认不出的脚才会生成别名
提议**，已知不接线脚被排除，避免 AI 把 SS 误并进 COMP。

完整闭环（事实导出 → AI 提议 → 闸门验证 → 沉淀进代码）见
`docs/AI经验闭环方案.md`。核心原则：**在线链路保持确定性，AI 只在离线经验
生产线上提议；补丁进闸门通过后写回 `rules_infer.js` 与单测，才算记住。**

## 增量改版（G14：只重算受影响子图）

已有工程改一句话，不必整板重画。用 `--revise-from` 指向上一次的产物目录：

```bash
# 1) 基线：记录工程 UUID 与选型快照
python -m wishcast "12V输入，3.3V/500mA稳压输出" --backend lceda --out out/base

# 2) 改输出电压：只换 R_FB2，原位放回，只复核 FB 网络
python -m wishcast "12V输入，5V/500mA稳压输出" --backend lceda \
  --out out/rev --revise-from out/base
```

真机结果（EDA v4.1.126）：复用 **7/10** 个元件，只改 `R_FB2`（33k→20k、
C25765），新件放回原坐标 `(750,180)`；重开工程复核 **26/26** 引脚网络全对，
其余元件、导线、符号一个没动。

规则与边界：

- 节点是位号、边是**非公共网络**（FB/SW/BST 等）。GND/VIN/VOUT 只记录、不扩散，
  否则改一颗输出电容就会把整板拖成"全量重算"。
- 上一版 `DesignSpec.constraints` 是锁定约束载体：锁定的字段或位号与新需求冲突时
  直接拒绝；外部 BOM 指定的立创编号在合并时原样保留。
- 板型/功能集合变化（降压改升压）属于结构变化，拒绝增量并提示整板重建。
- 产物 `revision_plan.json`（差分、子图、复用率）和 `revision_report.json`
  （真机替换与复核结果）。

```bash
python tests/test_revise.py   # 30 项单测：差分/闭包/冲突/编号保留/结构变化拒绝
```

> **测试的两条通道，别混用**：`tests/test_bomfile.py`、`test_lcsc_cap.py`、`test_revise.py`
> 是**脚本式检查**（断言写在模块级，用 `python tests/xxx.py` 或 `accept` 的子进程调用跑），
> 不在 `unittest discover` 的统计里；其余 `test_*.py` 是标准 `TestCase`。
> 2026-12-08 修掉过一处**假绿**：这三个文件原来在模块级直接 `sys.exit()`，
> `discover` 一导入就记成 3 条 `SystemExit` error，而 stdout 末尾恰好有它们自己打印的
> "30 passed, 0 failed"，把错误盖住了。现在已加执行守卫，`discover` 为 `Ran 18 tests, OK`。

## 架构

```
自然语言
   │  parser.py      规则解析（词表 + 正则，可解释）
   ▼
DesignSpec           统一的中间表示（板型/功能/接口/电源/约束）
   │
   ├─ design.py      make_plan() 任务 DAG；build_bom() 选型 + 理由
   │                    ├─ e24_nearest() 参数反算并吸附 E24 档位
   │                    └─ lcsc.annotate() 每行补立创编号 / 料号
   ├─ lcsc.py        立创编号定位：值→料号推导、已核验编号表、真实库复验
   ├─ verify.py      10 条电气/可制造性规则，输出证据数值
   └─ backends.py    后端可插拔
                        ├─ MockBackend   离线，产出结构化模拟制造文件
                        └─ LcedaBackend  真实驱动 EDA CLI（建工程/放元件/接线/DRC/导出 BOM）
```

设计要点：

- **中间表示先行**：所有能力围绕 `DesignSpec`，换解析器（规则 → LLM）不影响下游。
- **选型带理由**：每个器件都有 `reason` 字段，写在 BOM 里，评审核验不必猜。
- **校验带证据**：不是"通过/失败"，而是"计算周期 1.930s / 目标 2.000s，偏差 3.5%"。
- **后端不静默降级**：CLI 版本不足时明确报错并给出所需版本，绝不用模拟数据冒充真实产物。

## 规则清单

| 规则 | 检查内容 |
|---|---|
| R01 | 输入电压在 3–24V 常规范围 |
| R02 | 每颗电容耐压 ≥ 1.5 × 所在轨电压（按 rail_v 逐颗判定） |
| R03 | 555 定时周期 `T = 1.44·(R1+2R2)·C1` 与目标偏差 ≤ 15% |
| R04 | LED 限流后电流落在 1–20mA |
| R05 | Type-C 受电端 CC1/CC2 各一个 5.1k 下拉 |
| R06 | 锂电池充电必须存在充电管理 IC（TP4056） |
| R07 | 升压比 ≤ 12×（效率与稳定性） |
| R08 | LDO 压差 ≥ 0.9V 且线性损耗 ≤ 1.0W，否则判失败并建议改开关方案 |
| R09 | I2C 总线需要 SDA/SCL 两个上拉 |
| R10 | BOM 成本估算与约束上限比对 |
| R11 | 反馈分压设定点：用 BOM 的 R_FB1/R_FB2 反算 Vout（MP1584 基准 0.8V、MT3608 0.6V），与目标偏差 ≤ ±2% |
| R12 | MP1584 的反馈下电阻 R_FB2 ≤ 40kΩ（手册：吸收 FB 脚约 20µA 电流） |
| R13 | MP1584 必须有 R_FREQ，且 `fsw=(180000/R_kΩ)^(1/1.1)` 在手册 100k–1.5MHz 范围内（FREQ 不能悬空） |

### 电路仿真核对（MP1584 降压）

规则只能核「选型算出来的数」，核不到「电路按这些数工作时输出对不对」。对 MP1584 降压板，
`wishcast/spice_check.py` 会把 BOM 参数（L1、C_OUT、R_FB1/R_FB2、R_COMP/C_COMP、R_FREQ）灌进
峰值电流模式行为级网表，用 ngspice 跑 3ms（5ns 步长）取 2.2–3.0ms 稳态窗口，核对：
输出平均电压 ±5%、电感峰值电流 <4.7A（开关限流）、纹波 <5%，并给出效率与纹波数值。

三态与 DRC 同纪律：`ok=True` 通过；`ok=False` 进 `delivery` 的 blocking（DEFECT）；
`ok=None`（没装 ngspice / 求解失败 / 缺参数）记 pending 不冒充通过。网表与日志落在
`out/spice/`，结果写进 `eda_project.json` 的 `spice_check`。
`WISHCAST_SPICE_CHECK=0` 可关闭；ngspice 可用 `WISHCAST_NGSPICE` 指定或把 `ngspice_con` 加入 PATH。
当前只覆盖 MP1584 降压拓扑，其它拓扑不生成（不拿假模型凑数）；行为模型不含斜率补偿、软启动、
轻载跳脉冲与寄生，故只用于直流工作点/纹波量级核对，不预测开关尖峰与 EMI。

## EDA 后端接入（已打通真机链路）

官方 CLI 内置于嘉立创EDA专业版客户端（**v4.1.70+**，推荐 v4.1.118+）。本项目已在本机 **v4.1.126** 上跑通真实链路，不依赖任何记忆中的接口 —— 所有命令与 API 签名均以本机 `--help` / `doc api` 实际输出为准。

```bash
# 探测客户端、版本与 CLI 就绪状态
python -m wishcast --probe

# 真实驱动 EDA：建工程 → 找原理图 → 激活图页 → 按立创编号放元件 → 自动接线 → DRC → 导出 BOM
python -m wishcast "锂电池供电的555呼吸灯板，Type-C充电，周期2秒" --backend lceda --out out/eda

# 复验预置的立创编号表（用真实器件库回查编号/封装是否还对得上）
python -m wishcast --verify-lcsc
```

一次真实运行的实际回报（非示意，2026-12-05 实测）：

```json
{
  "backend": "lceda",
  "simulated": false,
  "project_uuid": "3b607e1d23824ecb96d18b74acbe3ba3",
  "schematic_uuid": "e27c7f97b4f3d8a6",
  "steps": ["createProject", "writeArtifacts", "openProject", "findSchematic",
            "openPage", "placeComponents", "netFlags", "ownRouting",
            "netLabels", "schDrc", "pinCheck", "persist", "getBomFile"],
  "placed_count": 15,
  "planned_count": 15,
  "route_stats": { "lcsc": 15 },
  "net_rules_applied": 42,
  "route_mode": "own",
  "routes_added": 40,
  "routes_planned": 40,
  "route_plan": { "nets": 10, "routed": 40, "points": 82, "flagNets": 3, "flags": 24,
                  "offGridPins": 0, "blockedSegs": 0, "skipped": [] },
  "flags_added": 24,
  "labels_added": 16,
  "wire_ids": 40,
  "flag_anchors": 24,
  "wires_off_grid": 0,
  "wire_nets": ["VBAT", "GND", "VBUS", "CC_1", "CC_2", "TIMING",
                "DISCH", "OUT_A", "LED_A", "PROG"],
  "pin_check": { "total": 42, "matched": 42, "mismatched": [] },
  "drc": { "passed": true, "total": 2,
           "tally": { "fatalError": 0, "error": 0, "warn": 2, "other": 0 },
           "levels": { "blocking": 0, "cosmetic": 0, "review": 2 } },
  "eda_bom": { "name": "wishcast_bom.csv", "size": 1852 }
}
```

关键结果：**15/15 元件按立创 C 编号精确取件并落地**，位号由 EDA 自动分配；**42 个引脚全部接到设计期望的网络（引脚复核 42/42）**；布线是 **40 条引脚短线（82 顶点，全部吸附 5 网格）+ 24 个网络符号（地 14 / 电源 10）+ 16 个网络标签**，**10/10 网络连通**；**网格外顶点 0 个**；DRC **0 fatal / 0 error / 2 warning**（`USBC1.B8` 悬空 + 1 条匿名网名，均属设计允许）；`getBomFile` 输出 **1852 字节真实内容**。

调用链（全部为编辑器内真实 API）：

| 环节 | API | 说明 |
|---|---|---|
| 起会话 | `lceda-pro open --headless true` | 隐藏窗口，返回 `sessionId` |
| 执行代码 | `lceda-pro invoke --session <id> --code-file <js>` | 源码在编辑器命令空间内运行 |
| 建工程 | `eda.dmt_Project.createProject(友好名, …)` | 返回工程 UUID，`undefined` 即失败 |
| 打开工程 | `eda.dmt_Project.openProject(uuid)` + `waitForReady()` | 未打开工程时原理图接口无上下文 |
| 找原理图 | `eda.dmt_Schematic.getAllSchematicsInfo()` **轮询** | 工程创建后原理图异步出现，立即查为空 |
| 激活图页 | `eda.dmt_EditorControl.openDocument(图页UUID, splitScreenId)` + `waitForDocumentReady` | **必须传图页 UUID**；`splitScreenId` 取自 `getSplitScreenTree().id` |
| 按编号取件 | `eda.lib_Device.getByLcscIds([C编号], 系统库UUID, true)` | 唯一标识取件；官方注明**不依赖库索引就绪**，冷启动可用 |
| 按料号取件 | `eda.lib_Device.search(<精确料号>)` | 如 `0402WGF6202TCE` 唯一命中 62kΩ 0402，覆盖任意算出的阻值 |
| 取符号尺寸 | `eda.lib_Symbol.getGeometry(symbolUuid, 库UUID)` | 返回 `fullBBox`（含引脚，布局占位）与 `bodyBBox`（不含引脚，布线避让） |
| 放元件 | `eda.sch_SourcePrimitiveComponent.add({…})` | 源数据层，不依赖界面渲染；返回 `{primitiveId, designator}` |
| 读引脚坐标 | `eda.sch_SourcePrimitiveComponent.get({projectId, primitiveId})` | detail 里直接带 `pins[{pinNumber, pinName, x, y}]` **绝对坐标** |
| 读网表映射 | `eda.sch_Netlist.getNetlist('JLCEDA')` | **只读**，取 `pinInfoMap` 做"引脚名 → 引脚号"映射；`setNetlist` 已彻底不用（见下） |
| 自己落线 | `eda.sch_PrimitiveWire.create([x1,y1,x2,y2], net)` | 业务层才是持久写入；入参必须是**扁平坐标串**（点对数组抛 `create failed!`）。信号线用空名建、名字交给标签 |
| 电源符号 | `eda.sch_PrimitiveComponent.createNetFlag(type, net, x, y, rot, mirror)` | 6 个**位置参数**；`type ∈ Power/Ground/AnalogGround/ProtectGround`；`rot` 0/90/180/270 = 朝上/左/下/右；符号自带一条零长锚点线 |
| 网络标签 | `eda.sch_SourcePrimitiveAttribute.addNetLabel({projectId, schematicName, pageName, net, x, y})` | 挂在导线上，**同名标签即同一网络**（互不相接也不会并组）；业务层 `createNetLabel` 在 headless 下稳定返回 undefined |
| 引脚复核 | `eda.sch_Netlist.getNetlist('JLCEDA')` 逐脚比对期望网络 | 唯一能证明"真的接对了"的证据。数量对不等于接对：曾出现"覆盖 8/8 但 26 个脚有 20 个变 COMP" |
| 读回导线 | `eda.sch_PrimitiveWire.getAll()` + `w.getState_Net()/getState_Line()` | 业务层接口**只作用于当前活动图页**，不接受 `projectId` |
| 刷新 | `eda.sch_Document.save()` + `waitForAllDocsConsistent()` | 不刷新则网表读到旧缓存（新元件不在、net 全空）；写入后要再等 ~1s |
| 原理图 DRC | `eda.sch_Drc.check(true, false, true)` | `includeVerboseError=true` 返回条目数组，自行按 `type` 归类 |
| 工件落盘 | `eda.sys_FileSystem.saveFileToFileSystem(目录, Blob, 文件名)` | 正斜杠路径；须在建工程前调用 |
| 导出 BOM | `eda.sch_ManufactureData.getBomFile(名, 'csv')` | **元件落地后才有内容** |
| 关闭会话 | `lceda-pro session close --session <id> --destroy` | 避免无界面进程堆积 |

### 踩过的坑（均为实测结论，写进代码注释）

1. **会话刚打开时用户上下文未就绪**：此时调 `createProject` 会抛 `Cannot read properties of undefined (reading 'username')`。解法是先用只读接口预热轮询，再对 `createProject` 做重试；直接把它当致命错误会误判。
2. **`saveFileToFileSystem` 的允许范围会变**：未打开工程时可写任意用户目录；一旦 `openProject`，写入范围收窄到工程工作区，外部目录一律返回 `false`。所以**工件落盘必须排在建工程之前**。
3. **目录串用正斜杠**：同样路径用 `\` 拼接会被判失败，`/` 稳定成功。Windows 上也不例外。
4. **C 盘文档目录默认不可写**：`C:\Users\<user>\Documents\...` 返回 `false`；D 盘可写。本工具所有输出默认落 D 盘。
5. **`getProjectsPaths` 在在线环境下不可用**：报"非半、全离线客户端环境无法调用本接口"。要拿本地工程目录路径需切半离线/全离线模式。
6. **库就绪标志不可信**：`lib_LibrariesList.getLibrariesReadyState()` 立刻返回 `"ready"`，但此时 `lib_Device.search` 仍抛 `DOCUMENT_NOT_READY`。只能**重试搜索**（实测第 5 次、约 3.3 秒才成功）。
7. **业务层放置 API 在 headless 下必超时**：`eda.sch_PrimitiveComponent.create(...)` 30 秒一个都不返回，因为它依赖文档渲染。改用**源数据层** `eda.sch_SourcePrimitiveComponent.add(options)`，不碰 UI。
8. **必须激活图页才能放置**：不调 `openDocument` 会报 `原理图不存在` 或"请先调用 openDocument 激活目标图页"。且 `openDocument` 要传**图页 UUID**（来自 `getAllSchematicsInfo()[i].page[0].uuid`），传原理图 UUID 会拿不到就绪状态。
9. **原理图是异步出现的**：建工程后立刻 `getAllSchematicsInfo()` 得到 `[]`，需轮询（实测 1–2 次、约 1.4 秒）。
10. **`createSchematic(boardName)` 传具体板名会返回 `null`**：不传参才成功。
11. **器件模糊搜索的排序完全不可用于选型**：搜 `5.1k` 前 50 条全是通孔大功率电阻，搜 `10k` 会命中 BGA 芯片和电位器，搜 `LED` 会命中数码管。只靠名字+封装二次筛选只能"尽量对"，必然错配。**解法是改用立创 C 编号**（见下条），不要跟排序较劲。
12. **`searchByProperties({partNumber})` 是坏的**：该版本稳定返回空数组（属性过滤退化）。但 `search(<精确料号>)` 反而唯一命中 —— 所以"值 → JLC 料号 → 精确搜索"是可行路径，而"属性精确检索"不可行。
13. **`getByLcscIds` 返回的对象缺点位**：`footprintName` 为空、`footprint.name` 为空串，封装信息只能从 `otherProperty["Supplier Footprint"]` 读；`Value` / `Voltage Rating` 同理。
14. **网表里的引脚名不等于数据手册**：同一颗 NE555，`C504549` 写 `RESET`，`C7593` 写 `RST`。LED（`NCD0805R1`）的引脚名是符号 `+` / `-`，名字匹配会退化成空串，只能按**引脚号**定位。规则里要支持别名与 `#引脚号` 两种写法。
15. **布局不能硬编码列距**：A4 横向约 1169×826 单位，超界会被 DRC 判 `OBJECTOUTSIDESHEET`。而符号尺寸差异极大——`STM32F103C8T6` 的 `fullBBox` 是 **170×250**，比原来 160 的行高还高 90；OLED 模块、Type-C 16P 同理。固定 4 列 / 270×160 必然重叠或出界（实测 MCU 板 8 条阻塞告警）。解法是先取 `lib_Symbol.getGeometry().fullBBox` 的真实占位，再按行装箱。
16. **`sch_Drc.check` 的 `strict=true` 把 warning 也算不通过**：所以"只有 warning 却返回 false"是设计如此。要区分真错误，必须传 `includeVerboseError=true` 拿条目数组。
17. **两层 API 的签名完全不同，混用会静默失败**：`sch_PrimitiveWire.getAll()` / `get(id)` 是业务层，只看当前活动图页，参数只有 `net` / `primitiveId`；传 `{projectId, schematicName, pageName}` 会被当成网络名或 id 字符串，**稳定返回空数组**。这正是"导线明明写入成功、网络覆盖却显示 0/N"的原因——当时误以为是布线失败。要 `projectId` 的是源数据层 `sch_SourcePrimitiveComponent.get(options)`。
18. **官方 API 类型定义就在安装目录，别猜参数**：`resources/app/assets/pro-api/<版本>/api-types.d.ts`，21 万行，含签名、参数说明和可运行示例。`createNetFlag(type, net, x, y)` 是**位置参数**，传对象字面量会抛"数据不符合规范"——这种错误光看返回值根本查不出来。
19. **`sch_SourcePrimitiveWire.add` 的 `line` 只认两种写法**：点对 `[[x,y],[x,y],…]` 或分段坐标串 `[[x1,y1,x2,y2,…],…]`。扁平 `[x1,y1,x2,y2]` 是过渡别名（首次使用内部告警）。且**相邻两点必须水平或垂直**，斜线直接返回 `WIRE_GEOMETRY_INVALID`。
20. **PCB 侧 `pcb_PrimitiveLine.create` 在非铜层全部崩溃**（API 0.3.99 实测）：板框层 11、多层 12、机械层 14 统一抛 `Cannot read properties of undefined (reading 'primitiveId')`；铜层 1/2 与线宽/坐标/锁定参数均无关。**板框必须走 `pcb_PrimitivePolyline`** + `pcb_MathPolygon.createPolygon`（实测可用，GKO 逐值吻合）。
21. **PCB 画布坐标单位是 mil**：探针画 X0=1080，GKO 里导出 `X2743200`（0.00001mm 口径）= 27.432mm = 1080mil，逐值实证。布局换算全按 mil。
22. **PCB 最小闭环已实测全通**：`dmt_Pcb.createPcb` → `dmt_Board.createBoard(schUuid, pcbUuid)` → `openDocument` → `pcb_Document.importChanges(undefined, true)`（force 跳弹窗，44 焊盘带真实网络）→ Polyline 板框 → `pcb_ManufactureData.getGerberFile` → `sys_FileSystem.saveFileToFileSystem`，产出 33KB 嘉立创下单格式完整制版包（GTL/GBL/GTO/GBO/GTS/GBS/GTP/GKO/GDL/GDD/DRL×2/飞针）。实录见 `docs/PCB探针实录.md`。
23. **`pcb_PrimitiveComponent.getAllPins` 不是静态方法**；数焊盘用 `pcb_PrimitivePad.getAll()`。`pcb_Document.save()` 存在，导 Gerber 前先 save 一次稳妥。

### 工程历史里为什么常常只看到原理图（以及工程包自检）

- 嘉立创EDA 的「工程历史 / 历史记录」（顶部 文件 → 工程历史）是**按文档保存**的：一条记录只挂当时保存的那个文档。官方文档写明「在当前工程页面下，以原理图页或 PCB 图页为基本单位」。
- 一次生成里原理图会被保存多次（放置、自愈、图纸信息各一次，加上 EDA 自动保存），而 PCB 只在覆铜前落盘与导出制造文件前各保存一次，所以历史列表绝大多数条目展开是「【原理图页】主图」，只有末尾几条是「【PCB】PCB1」。**板子没有丢**：展开末尾的 PCB 记录，或在 PCB 页签下看「当前文档」页签，就能看到；左侧工程树的「板子 → 原理图 + PCB1」与导出的 `.epro2` 也都含 PCB 域。
- 为防「PCB 阶段报 PASS、工程里却没有板子」的静默丢失，生成收尾会做**工程包自检**（`wishcast/archive_check.py`）：离线解析 `manufacturing/project.epro2`，核对 PCB 文档域存在、器件数与丝印文字数与 PCB 阶段记的一致；对不上就把 PCB 降为 `FAILED`，并在 `eda_project.json` 的 `pcb_archive_check` 留证。工程包没导出来（例如无「下载工程」权限）时只记「未判定」，不改结论。`WISHCAST_PROJECT_ARCHIVE_CHECK=0` 可关闭。

## 已知限制

- 解析器为规则实现，覆盖常见电源/定时/传感器场景；未覆盖的表述会进入 `unknown_terms`（真实实现，贪心最长匹配覆盖，3 个标准案例零误报），不臆造。`--preflight` 据此判断能力边界。
- 目前做"直流电源 + 定时 + 数字外设 + USB 转串口"类板卡，**不含**射频/无线、高速差分信号（USB HUB、以太网、RS485）、电机与恒流驱动、音频、模数/数模转换、多接口扩展坞。遇到这类需求会明确报 `unsupported` 或 `partial` 并说清做不了什么，**不做残板**。
- **USB 转串口（CH340C）能力线全程真机验证**（2026-12-06）：引脚名取自 `--export-facts` 实测（CH340C=C84681，Type-C 数据脚 DP1/DN1/DP2/DN2 两侧全接），真机 7/7 放置、**引脚复核 27/27**、DRC 0 error；重开工程复核 27/27，回读确认 `U1.5(D+)→UDP`、`J1.A6/B6→UDP`、`V3→C_V3`。
- **PCB 全链路已真机跑通**：建板关联原理图 → 强制导入（焊盘带真实网络）→ autoLayout → 按焊盘**外沿** bbox 画 Polyline 板框 → autoRouting（线宽阶梯 + 间距规则）→ GND 覆铜 → 丝印 → DRC → Gerber/BOM/坐标四件套。
  - **成功率（按代次看，不吹成整体）**：截至 2026-12-18，`ds1_v*` 累计 **48 跑：37 PASS / 7 FAILED / 4 无判定**（v1/v2 未推进 PCB、v20/v37_rep 无判定）（真机 lceda 后端，同一句 DS1 需求）。2026-12-08 那一代、那一档板（555 + Type-C 充电，含连接器定位槽）连续 5 次 PASS（5/5）**只是那一代的口径**，不代表整体成功率；当前一代 v40–v47 是 **8/8 PASS**，但布局抽样决定它不是硬保证（首抽命中实测 18/23 ≈ 78%，守门 4 抽命中 20/23 ≈ 87%，落空 3 次：v26 / v27 / v38）。逐次摘要见 `docs/evidence/runs.json`。
  - **覆铜（GND）不是「已解决」，是概率能力**：2026-12-08 22:40 修掉的是「灌铜被整片回滚」这个时序 bug，修后 4/4 保住 GND 铜皮（`rolled_back=false`，底层铜文件 1.6KB→11.5KB，7.2 倍）；但 2026-12-09 第 5 次跑同一块 k2 板，顶层 4 个铜皮区段、底层 0 个（Gerber `G36` 区段数），DRC 仍为 0、`verdict` 仍为 PASS —— 没铜就不会有铜的间距冲突，所以覆铜面数必须单独判：摘要按 `pouredLayers` 去重报「N/M 面（K 块）」，不足时判 `PASS_WITH_WARNING` 并在 `note` 写明。当时地平面完整性是 5 次里 4 次两面齐全，**至今仍是概率能力，不是保证**。成因与证据见 `docs/2026-12-08_2220_覆铜0mil归因推翻与官方教程对照.md`。
  - **真机 PCB 覆盖 4 种板型：4/4 全部 PASS，且 4/4 保住 GND 铜皮。** 555+Type-C（2/2）、升压板（1/1）、USB 转串口（1/1）、**降压 + OLED + I2C 温湿度（17 器件、94 焊盘，1/1）**。（该行是当时的单次结果；2026-12-18 新拓扑复跑已出现 2 次覆铜缺面，见下一条）
  - **换一句需求还灵不灵 + 能不能稳定重复（2026-12-18 补验，非 DS1 共 11 次真机）**：此前真机证据绝大多数来自 DS1 一句需求。登录 EDA 后两种新拓扑串行复跑：升压 `5V输入转12V输出，输出电流1A的升压模块`（MT3608，7 器件）**7 跑** —— 7/7 交付达成 / exit 0、引脚 17/17、DRC 0，其中 5 跑 PASS、**2 跑（v3、v7）PASS_WITH_WARNING**（覆铜只铺上 1/2 面 `pour_incomplete`：板子能下能通，但缺一层地平面）；降压 `24V输入，5V/1A降压输出`（MP1584，10 器件）**4 跑** —— 4/4 PASS、引脚 26/26、DRC 0、覆铜 2/2。**能说的与必须一起说的**：① 11/11 交付 READY、单次 69~103 秒；但严格 verdict 是 9 PASS / 2 降级，两面覆铜齐全 9/11 ≈ 82%（缺面那两次当时只留下「重建 3 次仍只回一层」的现象；当晚已定位并修复：根因是底铜无 GND 锚点，见下一条）；② 两型都还没有同类尺寸基线 → 尺寸守门不启用（报告会印「未启用」），板框面积波动：升压 289.7~355.4mm²（极差/均值 20%）、24V 降压 471.8~641.7mm²（30%）；③ 单次 PASS 不等于承诺。第二跑顺带暴露并修掉一个真问题：C_IN 写死 25V 时 24V 输入会让 R02 判 FAIL（preflight 却说 ready）→ 输入电容按 1.5 倍降额分 25V/35V/50V 三档（≤25V 用 10µF/25V，≤35V 用 10µF/35V，24V 轨用 100µF/50V 贴片电解 C51139772）；升压输出 >23.3V（库内 22µF 最高 35V）仍被 R02 明确拦下。摘要见 `docs/evidence/other_wishes.json`，跑批工具 `tools/stability_run.py`。
  - **覆铜缺面已定位并修复（2026-12-18 晚，不是会话状态）**：`boost_v3/v7` 的底铜上**没有任何 GND 连接点**（18 个焊盘全在顶层、5 个过孔全是 FB/VOUT、底层 4 段线也是 FB/VOUT）→ 整片底铜是孤岛，`preserveSilos=false` 把它当死铜删光，`rebuildAllCopperRegions()` 只回顶层一面；新开会话重连成品工程、删掉全部边框只建底层 GND 框重建仍返回 0（对照 `boost_v5` 有 2 个 GND 过孔 → 正常灌出）→ 是版图缺锚点，不是会话/时序。修法：覆铜前检查每个目标铜层有没有 GND 连接（焊盘/走线/过孔），缺就在净空最大处补 1 个 GND 缝合过孔（到板边 ≥30mil、到焊盘/走线/过孔/槽铜边净空 ≥20mil；找不到合格落点就不打并记进 `pour.anchor`），CLI 会印「覆铜锚点…已在 (x, y) 补 1 个 GND 缝合过孔」。**修复后最终代码 9 跑（升压 v14~v20 + 24V 降压 v5/v6）全部 PASS、覆铜 2/2、DRC 0、全部第 1 轮达标**（`boost_v19`/`v20` 确实走了锚点落孔，净空 109.14 / 101.07mil；其余 7 跑路由本来就有 GND 过孔）；另跑 1 次 DS1 回归 PASS、2/2、DRC 0（无需锚点）。证据 `docs/evidence/pour_anchor_runs.json`，详见 `docs/2026-12-18_1720_覆铜缺面根因_底铜无GND锚点与缝合过孔.md`。
  - **封装内无网络过孔：赋网络，不删除。** 有些封装自带、网络为空的过孔压在焊盘上，DRC 恒报 `SMD Pad to Via 0mil`，与布局和布线档位完全无关（这块板此前 3 轮 7 档全败、15 分 22 秒）。修法是**顺着 DRC `errData` 里的图元 id 找对象**，把过孔赋成那个焊盘的网络——同网络 0mil 是合法连接，孔从"压在焊盘上的异物"变成"焊盘上的正常过孔"。修后同一块板 2 分 50 秒 PASS。**注意这里不能靠 `getAll()` 扫**：封装内的过孔在流水线运行时读不到（实测 7 档全部 `found=0`），但 DRC 报错里一直有它的 id——线索一直都在，此前是 `flattenDrc()` 把 id 丢了只留了人读的名字。详见 `docs/2026-12-09_0010_封装内过孔赋网络.md`。
  - **板框按焊盘外沿算，不按中心算。** 只取中心时，大焊盘（电感 118.1×216.5mil、连接器固定脚、散热盘）会顶出框外，DRC 报 `Board Outline to SMD Pad 0mil >= 11.8mil`。现在按旋转后的轴对齐半尺寸把外沿并入 bbox，边距仍 100mil：同一块板框从 24.80×20.86 变成 27.83×21.47mm，DRC 从 2 条降到 0 条。**代价如实记：带大焊盘的板，成板尺寸比以前大 10~15%**——旧框本来就是压着焊盘的，物理上不成立，不能算"省了面积"。详见 `docs/2026-12-09_1740_板框压焊盘根因_只算焊盘中心.md`。
  - **丝印标位号（2026-12-09）**：此前丝印只有两行**居中**文字（板名 + `wishcast`），既没有位号、居中还会横穿整板压住器件。现在逐器件标位号 + ≥3 脚器件标 1 脚，k2 板实测 **位号 17/17、1 脚 3/3、0 跳过**，耗时 0.35 秒。
    - 放置不是"贴上去就行"：器件本体按引脚外沿取 bbox，位号在上下左右/斜角/竖排/环形扫描里找空位，**不压焊盘、不压过孔、不出板框内缩 20mil**。丝印层不参与 DRC（压焊盘永远 0 报错），所以避让全自己算，指望不上检查器。
    - 两条真踩的坑：①**贪心抢位**——按 EDA 返回顺序放，相邻两个 0402 每次只标上一个，加候选数量只是把"缺哪个"换来换去，改成按**周边障碍密度降序**后一次到 17/17；②**1 脚不能用 32mil 的字**——DFN/QFN 角上焊盘间隙只有 20mil 量级，实测 16 个候选 14 个撞焊盘，改用 **12×12mil 实心方块**（丝印层 `Fill`）后 3/3。
    - 文字宽度是估算的（无 bbox 接口），用 Gerber 反推验证：中文字符按 1.0×字号**误差 0.5%**（板名估 568mil / 实测 571mil），ASCII 按 0.62 是**保守上界**（实测 0.64~0.86 倍）——所以按估算框避让，实际文字必在框内。
    - 板名改**左对齐**：中文混合串用 CENTER 会右移 45mil（EDA 内部算的宽度比实际笔画小 90mil），纯 ASCII 位号没这个问题。详见 `docs/2026-12-09_1900_丝印位号落地.md`。
    - **DFM 不能用来验丝印**：`pcb_Dfm.getDfmAvailability` 返回 `{"available": false, "reason": "NOT_PRIVATE"}`，文档明写仅私有化构建可用，别再试。
  - **关键一条**：布线档位里真正管用的是 `optimization=1`（内核布线器，官方默认值，语义是"优先布通率"）；`optimization=2` 是极速引擎，官方定性明写"布通质量与可调性不作为首要目标"。我们此前固定用 2，靠线宽分级/间距规则/禁布区/布局重试层层打补丁，成功率始终 0/5；换到 1 之后当次 5/5（那一代的样本，不代表整体，口径见上）。代价是 `engineConfig` 只在极速模式生效，所以该档拿不到自定义线宽。
  - 布局重试（`--pcb-rounds`，默认 3）：布不通就重跑 autoLayout、删旧板框重画再布，每轮记录板框尺寸、布局指纹与逐档 DRC；失败时给出"谁和谁、差多少 mil、要求多少"的可行动清单，而不是一句 `Clearance Error x N`。
  - **轮次收敛取「最好」而不是「最后」**（2026-12-10，借鉴 `PCB-Agent-Teams/draw-pcb` 的 keep-best）：原来是第一个通过就 `break`，覆铜面数完全不参与选择——单面地平面的板和两面齐全的板同等对待，先到先得。现在按 `尺寸达标 > 地平面完整 > 面积小` 打分；尺寸达标但缺一面时**额外再抽一轮**（最多 1 次），抽到两面就换。真机实测（`out/decouple_v1`）：第 1 轮 26.78×25.41mm 只铺了顶层被排除，第 2 轮 26.89×25.28mm 两面齐全被选中——**按旧逻辑交付的就是单面地平面**。同轮还修了 `out.layout.round` 一直报最后一轮（而非实际交付轮）的问题，否则连布局指纹都是别人的。
  - **覆铜面数不足 → verdict 降级为 `PASS_WITH_WARNING`**（不再只是 `note`）：`quality.reasons` 写明是 `pour_incomplete`（缺面）还是 `pour_rolled_back`（回滚后无铜）。同行原话与我们独立结论一致：「漏一面不会有任何报错，沉默 ≠ 铺对了」。另修一个统计陷阱：回滚时 `pouredLayers` 还留着"曾经铺过"的记录，CLI 会报「2/2 面」而板上其实没铜——现在回滚即清空，另存 `rolledBackLayers`。
  - **去耦电容重定位**（`docs/2026-12-10_1650_学习同行三改进_keep-best与去耦声明.md`）：布局后把旁路电容挪到它服务的 IC 电源脚旁，**pad-to-pad 20~79mil**（下限是阻焊 web，上限对齐同行的 2mm 硬验收），不压其他器件。配对**优先用设计阶段声明**（`design.py` 里 `_c["for"] = "U3"` → `%DECOUPLING_PAIRS%`），没有声明才回退网表推断且只认唯一 IC。只靠推断时真机 6 颗电容 **0 颗**能配对（3V3 上同时挂 MCU 和传感器是常态，"网上只有一个 IC"几乎不成立）。已达标的不挪（记 `moved:false`）；有尺寸上限时不许为去耦扩板（实测挪一颗 C_IN 会把板宽撑大 1.83mm）。
  - **悬空器件接入结论**：`_net_rules` 漏了 `C_MCU1/C_MCU2`，导致两颗去耦在 PCB 侧**焊盘完全没有网络**、布局引擎只能随机摆——而 `pin_check` 校验引脚名、DRC 校验间距，**两者都看不见"这颗件悬空"**。`_unwired_refs()` 一直在算、CLI 也一直印警告，但不参与结论。现在悬空即降级为 `PASS_WITH_WARNING`（`reasons: ["unwired_refs"]`）。k2 板剩 `DS1`（OLED 模块无立创编号、封装只识别出 2 个焊盘），属选型问题，如实降级不掩盖。
- **工程、原理图、元件均为 EDA 真实对象**：15/15 元件按立创编号精确取件，EDA 侧可导出真实 BOM。
- **自动接线是自研网格对齐布线器**（`wishcast/router.js`），不是 EDA 的 `autoRouting`。原因：`autoRouting` 自选通道坐标（实测 `105.83` / `286.36` / `280.61` 恰好是两排引脚的中点），5 的倍数取中点必然产生 2.5 偏移，每条走线的端点都落在网格外，DRC 报 `NETOBJECTONGRID`。既然算通道是它自己的事，就不让它算：读回引脚绝对坐标 → 自己生成短线写回 → 自己命名网络。
  - 画法不是"引脚到引脚连线"，而是**人手绘原理图的两件套**：电源网络用**网络符号**（GND/VIN/VOUT，符号落在线端），信号网络用**短线 + 同名标签**（SW/FB/BST/COMP…）。上一版把每个网络连成跨板折线，结果 5 条线在同一个 y 通道互相压线，被 EDA 并成一个 WIRE 组、整板 26 个脚有 20 个被改成 `COMP`。
  - 五种板型实测：**引脚复核 139/139 全对**、**网格外顶点 0 个**、**网络 100% 连通**，警告从合计 40 条降到 7 条，剩下的全是"设计允许的悬空脚"（NC / FREQ / Type-C B8 / 未用 IO）与 1 条匿名网名，一条网格噪声都没有。
  - 命名语义来自 4 个对照实验：同名但**互不相接**的两次 `create` 各成一组、各自保留网络名；两条互不相接的线挂**同名标签**后 `net` 都变成该名字且仍是独立 primitive（标签即连通）；整板直接给导线写网络名反而会串网（降压板 26 个脚错 6 个）；`setNetlist(..., 'Wire')` 会**自己画线**并把板子短接，所以干脆完全不导入网表。
  - 退化路径也踩过坑：周边放不下标签时，**不能把标签直接放在引脚坐标上**——555 板实测 `addNetLabel` 静默失败，`TIMING` 有 1 个脚因此丢名；改成"留一格短线 + 标签挂线端"后 42/42 全对。
  - 布线算法是纯函数，`node tests/test_router.mjs` 不启动 EDA 就能验证：顶点在 5 网格、相邻点水平或垂直、信号线 ≤3 顶点、引脚要么在线上要么有符号、无跨网络共线重叠、标签锚点不落在别的网络引脚上。
  - 引脚朝向按「引脚相对**本体框**的越界量」判定，不能按「相对框中心的方向」：STM32 的 1 号脚在 `(-85,115)`、本体框 `(-75..75, -125..125)`，按中心算会误判成朝下，实际是左侧水平伸出。
- 接线规则按**电源拓扑**分块（`_net_rules` 先判板上有哪颗主芯片，再给网络），不再按位号平铺。平铺的教训：升压板的 `D1`（肖特基）会被 555 的 LED 规则连到 `LED_A`、`C_IN/C_OUT` 被当成去耦接到 `VBAT`，网络连错但数量看起来正常。
- **立创编号覆盖以本机实测为准**：34 条预置编号全部回查通过（2026-12-18 复验 34/34），`--verify-lcsc` 可随时复验；未预置的器件会退到「料号 → 值+封装+耐压 → 名称模糊」，并在结果里如实标注用了哪条路径。
- **同一 (值,封装) 支持按耐压择优**（`CAP_LCSC_HV`）：0402/100nF 基础库只有 16V，放到 12V 轨上过不了 1.5 倍降额，会自动换 50V 件（C110251）；12V 输入的滤波电容同理会选 25V 件。
- **大容量高压电容的真相**：库里 **1206 封装的 100uF MLCC 只有 6.3V/10V，没有 25V 件**，写 25V 的 `C99` 扩展编号 Value/Voltage 属性为空、来源不明，不能用。所以默认选型改用真实可取的标准件：**10uF/25V/1206**（C3839999）做输入滤波、**22uF/25V/1206**（C2835562）做升压输出滤波；确实要 100uF 时用贴片电解 **100uF/25V**（C970685），50V 场合自动换高压替身（C51139772），封装按库里真实字符串 `SMD,D6.3xL7.7mm` 写。没有同封装高压替身时会在 `lcsc_note` 明确警告，不静默放行。真机降压 26/26、升压 17/17，耐压未核实告警消失。**输入滤波按轨压选档（2026-12-18）**：≤25V 档用 10µF/25V（1206），需要 35V 档用 10µF/35V（C2835506），24V 轨（1.5 倍需 36V）换 100µF/50V 贴片电解（C51139772）；降压 C_OUT 的 22µF/0805 实际件是 25V（C54916823），`rated_v` 字段同步改 25V，不再按旧的 10V 标签误报。
- **DRC 只判读、不改图，但会分诊**：每条告警都落到具体对象（位号/引脚/网络名），按规则分三级——阻塞（fatal/error 或跑出图纸）、不影响（`NETOBJECTONGRID` 类）、待确认（如 `CHECKFLOATPIN` 引脚悬空）。`--route-mode auto` 可复现旧行为做对照。
- **改图：不是不能改，是只能"删了重画"**。实测（`tmp/probe_live.js`，v4.1.126）：业务层 `sch_PrimitiveWire.modify(id,{line})` 返回新几何但读回仍是原坐标（空转）；而业务层 `sch_PrimitiveWire.delete([id])` 返回 `true`、`getAll` 归零、`save()` 后重开仍为 0——**真的会删**。早前"改不了图"的结论测的是源数据层 `remove`（静默失败），结论已修正。
- **自愈按网络重建，不按单脚修**：在 `U1.1`（SW）上放一个 VOUT 符号，四个 SW 脚会**全部**变成 VOUT——因为信号线是「空名导线 + 同名标签」，同名标签把几条线绑成同一个网络，符号落上去整条网络被改名。所以修复流程是：定位 → 删掉该网络的一切（符号、以它引脚为端点的线、锚在这些点的标签）→ 按规则把该网络每个脚重新铺一遍 → 重新复核，最多 2 轮、没改善就停。`--fault U1.1=VOUT` 可复现：复核 22/26 → 自愈删 18 处、重画 7 处 → **26/26**，重开工程 4 个 SW 脚全对。
- **网格是 5 单位（0.05in），不是 10**。`autoRouting` 没有网格参数（`ISCH_DocumentAutoRoutingOptions` 只有 `uuids/netlist/designatorDeviceTypeMap`），无法从源头要求它对齐网格——这也是自研布线器存在的直接原因。
- **换器件不再静默失败（规则推断层）**：`_net_rules` 是「型号字符串匹配模板」，换一颗同类 DC-DC（TPS5430 / MP2315 / SY8205 / LM317）就返回 0 条规则——元件照放、线一条不画，看到的是"放置 10/10 成功"却没接线的板。现在模板为空时改走 `wishcast/rules_infer.js`：用**引脚功能别名**（`IN|VIN|VI`、`SW|LX|PH`、`FB|VFB|ADJ`、`BST|BOOT`、`GND|VSS|EP`）+ **引脚结构签名**（有自举脚 ⇒ 高边驱动 ⇒ 降压类）+ **立创库拓扑字段**（`Function=降压型` / `Topology=升压式` / `Description`）推断接线。实测换 TPS54302 → 20 条规则、20/20 引脚全对；换 MP2315（库无描述，且有 `VCC`／`AAM` 脚）→ 20/20，两个脚如实留空并说明原因。2026-12-06 又补测三颗全新芯片：TPS563201（自举脚 `VBST`）、MP2307 / SY8205（自举脚 `BS`、散热焊盘 `EXP`）——它们曾因别名表缺项导致「流程报成功但自举电容没接」的静默错误；现在别名表覆盖 `VBST|BS|EXP|FEEDBACK|ONOFF`，真机换 TPS563201 生成 20 条规则、20/20 引脚全对，回读确认 `VBST→BST`、`C_BST→BST/SW`。非标准命名（如 XL1509 的 `OUTPUT` 开关脚）仍明确拒绝，不猜。
  - 证据不足时**不猜**：分不清升压降压就要求 `--topology buck|boost|linear`；"线性稳压"与 BOM 里的电感矛盾时直接拒绝（LM2596 的开关脚就叫 `OUTPUT`，按名字会被误判成 LDO）。拒绝发生在**放置元件之前**，不留半成品工程。
  - 别名表刻意不含 `VCC/VDD`：MP2315 的 7 脚叫 `VCC`，是内部 LDO 输出，按 VIN 处理会短到输入轨上。
  - 换芯片后留下的孤儿件（如没有补偿脚时的 `R_COMP/C_COMP`）逐条报出，而不是留给 DRC 去报"悬空"。
  - 边界：只覆盖"同类器件换料"，**不覆盖拓扑结构变化**（降压改升降压、加运放做恒流仍需要人给出拓扑意图）。
- **修已有工程**：`--project <UUID> --repair-only` 只做复核与自愈，不重建元件与布局。适合板子在 EDA 里被人改乱后一条命令救回来，也适合"关掉会话重开后接线是否还在"这类回归。实测把 `FB` 的线删掉、又在 `U1.1` 压一个 `VOUT` 符号，跑完 `21/26 → 26/26`。
- **位号可控**：放置时用 `designator` 指定设计位号（`L1` 不再被 EDA 编成 `U2`），所以规则里的 `ref` 与工程里的位号一致；此前只能靠一张 `desigOf` 映射表去追。
- 布线器目前是「分组短线 + 引脚本位避让 + 网格吸附」，不是完整的迷宫布线：不做跨网络拥塞优化。引脚密度高的板子（如 48 脚 MCU 全用满）会出现个别"标签只能压着相邻文字"的位置，但电气 100% 正确。
- `lceda` 后端已能真实产出 PCB 与 Gerber/BOM/坐标文件；`mock` 后端的 `manufacturing/` 仍是链路验证用模拟文件，**不可直接下单**。
- **覆铜（GND）：时序 bug 已修，但地平面两面齐全仍是概率能力**（2026-12-08 22:40）：此前 8 次里 7 次覆铜被整片回滚，成品没有 GND 铜皮。真因不是孔、也不是参数，而是**时序**——布线作业刚结束时灌铜用的几何与 DRC 校验用的几何不是同一份，于是 DRC 报"实测 0mil"，满 10mil 的要求。修法是覆铜前 `save → closeDocument → openDocument`，让两者对齐，耗时 +4~6 秒/档。修完 4/4 全部保住（Gerber 底层铜 1,593 → 11,513 字节）。
  - 排查中被自己推翻的三个假设都记在 [docs/2026-12-08_2220_覆铜0mil归因推翻与官方教程对照.md](docs/2026-12-08_2220_覆铜0mil归因推翻与官方教程对照.md)：①"布线留了垃圾过孔"（删了也没用）②"清孔跑得太早"（5 连跑 `found=0`）③"编辑器 DRC 会话级不稳定"（新会话与重开都是 0 条错，完全可复现）。
  - **一条要写死的禁忌**：那 4 个"无网络过孔"是 **Type-C 连接器的机械定位孔**。它们没有电气作用，但有机械作用——删了连接器插不进去，钻孔文件也会缺孔。代码里已从"覆铜前清孔"改成 `inspectNetlessVias(rounds, false)` 只记录不删。**不要再用"删掉 DRC 报错对象"的方式让报告变绿。**
  - **内电层（真正的独立 GND 平面）做不到**：`PCB_Layer` 没有 `setLayerType`，四层的内层默认是 `SIGNAL` 且参与布线。实测（`i1_1`）层 15 被布了 **11 段非 GND 走线**，GND 铜皮被切成碎块，耗时 12m47s / 3 轮才布通——比两层更慢更贵，且拿不到"干净地平面"。所以默认仍是 **2 层**，`--pcb-layers 4` 保留但 help 里写明真实效果。完整实测见 [docs/2026-12-08_2300_四层叠层实测_内层被当信号层用.md](docs/2026-12-08_2300_四层叠层实测_内层被当信号层用.md)。**"层数多"不等于"地平面好"，DRC 0 也不等于叠层对。**
- 成本为小批量估算，不含 PCB 与 SMT 加工费。


## 需求预检（前端对接契约）

生成之前先问一句"这个需求做不做得了"。`--preflight` 是纯确定性的，零 EDA
依赖、毫秒级返回，前端拿它决定**弹不弹窗、弹什么**：

```bash
python -m wishcast --preflight "生成usb拓展坞的电路图"
python -m wishcast --preflight "12V转3.3V" --json
```

结论分四类，不是"成功/失败"两分：

| verdict | 含义 | 前端该做什么 |
|---|---|---|
| `ready` | 需求规范且能力覆盖 | 直接跑，不打扰用户 |
| `needs_align` | 缺参数，补齐后能做 | 弹窗请 AI/用户补齐 |
| `partial` | 一部分能做、一部分做不了 | 弹窗，并说清边界 |
| `unsupported` | 补齐也做不了 | 明确拒绝，别让用户白等 |

**为什么要分 `partial`**：AI 能把"USB拓展坞"对齐成规范需求，但工具里没有
HUB 芯片选型、没有差分线布线、没有 ESD 保护规则——**对齐之后照样出残板**。
弹窗若只做对齐不做能力告知，用户会认为"AI 都对齐了还失败"，信任直接崩塌。
所以能做多少、做不了什么，都必须如实说出来。

输出字段：`parsed`（解析结果）、`gaps`（缺什么参数）、`unsupported`（超能力项）、
`capability`（能做/不能做）、`ai_prompt`（给外部大模型的对齐提示词）、
`native_hint`（不接入 AI 时该怎么改需求）。

配套的 `unknown_terms` 是真实实现的：需求里词表外的片段会被如实报出来
（"做个USB hub" → `['USB', 'hub']`），3 个标准案例零误报。

## 本地前端（单页 Web，`python -m wishcast.web`）

不想敲命令时，浏览器里走同一条链路：**说一句愿望 →（需要时确认）→ 生成（分阶段进度）→ 看板子 → 再改一版**。
前后端都只用标准库（`wishcast/web.py` + `wishcast/webui/index.html`），零第三方依赖：

```bash
python -m wishcast.web                  # 默认 127.0.0.1:8765，自动开浏览器
python -m wishcast.web --port 8790 --no-browser --runs-dir D:/ai_work/tmp/web_runs
```

- **一句话直接许愿**：按 Enter 或点「许愿」→ 预检。`ready` 不再让你点第二次（直接开跑）；
  `needs_align` / `partial` 才出一张轻量确认卡（缺什么 / 超出什么，可选「按默认值做」或「我改一下」）；
  `unsupported` 不给生成按钮，只给能力边界和几条能直接点的示例。后端与是否画 PCB 收在右上角
  「高级选项」里，默认真机 + PCB，平时不用碰。
- **进行中分阶段**：把日志归并成「读懂需求 → 原理图 → PCB → 自检与仿真 → 验收」的步骤条，
  配一句人话状态和已用时间；原始日志折叠在「原始日志」里。
- **结果首屏先给结论**：一句话说清这块板是什么（如 12V 输入、3.3V/0.5A 输出的开关降压电源板），
  配真实板图预览，再加关键数字卡（输出/纹波/效率/电气规则/器件数/板子尺寸）与主操作
  （下载 `manufacturing/gerber.zip`、打开输出文件夹）。交付清单、证据摘要、仿真明细、
  电气规则表、BOM、工程信息、全部文件都收在下方「技术报告」折叠区里。
- **板图预览**：`lceda` 真机在 PCB 阶段结束后、关会话前用 `zoomToAllPrimitives` +
  `getCurrentRenderedAreaImage` 抓真实 2D 画布存为 `board_preview.png`（约 15 s，失败只记原因、
  不影响交付；`WISHCAST_PCB_PREVIEW=0` 可关；3D 光追在 headless 下不可用，实测 180 s 超时未采用）。
  `mock` 后端仍用 `board_preview.svg` 示意图。
- **改一版（追改）**：结果页底部有「不满意？直接跟我说想怎么改」——输入或点候选 chip
  （如「输出改成 5V」「电流改成 1A」）。前端把这句话和 `from_job` 发给 `/api/generate`，
  `web.compose_revision_wish` 把口语合进上一版 `spec.json` 成完整需求（只认数值改写；
  出现「加个指示灯」这类额外诉求会直接拒并说明）。之后怎么跑由 `web.cli_revise_from` 决定：
  离线 `mock` 走 CLI `--revise-from` 增量改版（新任务落新目录，只换受影响的器件，结果页展示
  「只动了哪几颗、其余沿用」）；真机 `lceda` 的增量改版只换原理图元件、不重画 PCB 也不出新制造
  文件（结果页会变成「改完没有板图、没有 gerber」），所以真机追改**整板重出一版**（约 100 s，
  板图预览、gerber、仿真都有）。目前只支持 `buck`/`boost` 电源板按电压/电流追改，其它板型请重新许愿。
- 产物里点文件名仍是**页内弹层查看**（json 自动格式化、csv 变表格、png/svg 直接显示、其余文本原样看），
  弹层里可「下载」/「打开所在文件夹」；压缩包等二进制文件点一下直接下载。
- 端点：`GET /`、`GET /api/health`、`POST /api/preflight {wish}`、
  `POST /api/generate {wish, backend?, pcb?, out?, from_job?}` → 任务快照（含 `id`、`wish`、`followup`、`from_job`）、
  `GET /api/job/<id>`、`GET /api/job/<id>/artifact?name=…[&download=1]`（只允许产物目录内的文件，穿越一律 404）、
  `POST /api/job/<id>/open-dir`（在系统文件管理器里打开该次输出目录）。
- 每次生成的产物落在 `out/web_runs/<任务号>/`（`.gitignore` 已忽略，D 盘）。任务表只在内存里，
  地址栏带 `#job=<任务号>` 可直接回看该次结果（服务重启后也能按任务号读回磁盘产物，日志为空）。
- 只绑 `127.0.0.1`、无鉴权，别把端口暴露到公网。

## 一键验收

全链路验收原本要手工串 6+ 条命令，换人或换模型极易漏步骤。现在一条命令跑完：

```bash
python -m wishcast.accept --level quick --out D:/ai_work/accept   # L0+L1，不碰 EDA
python -m wishcast.accept --level full  --out D:/ai_work/accept   # 加真机 L2+L3
```

| 层 | 内容 | 耗时量级 | 何时跑 |
|---|---|---|---|
| L0 | 案例回归 + **扫描 `tests/` 下全部 `test_*.py` / `check_*.py` / `*.mjs`（当前 52 项）** | 约 40 秒 | 每次提交前 |
| L1 | `--verify-lcsc` 编号真机回查 + mock E2E | 分钟级 | 每次提交前 |
| L2 | 真机基线 → 增量改版 → 重开自愈（**共用同一工程**） | 分钟级 | 发版前 |
| L3 | 真机关键指标回读 + 残余风险清单 | 分钟级 | 发版前 |

L0 不维护手写清单：**扫目录 + 显式豁免 + 未归类即失败**。2026-12-14 实测，手写清单
在单测从 9 个长到 17 个之后仍停在 9 个，漏掉的 8 个恰好是最硬的几条（注入失败审计、
允许悬空名单、尺寸守门、质量门分档、规则表对账、量化测量、模板语法体检、gild 预处理）。
新写的 `test_*.py` 会被自动扫进来；不想让它跑，必须在 `wishcast/accept.py` 的
`_L0_EXEMPT` 里写理由；名字不合规的检查脚本会让 L0 直接变红，不会被安静跳过。

设计约束：**失败即停**（任一层失败就不往下跑）、**现场不自动删**（失败时保留
目录便于复现）、**产物一律在 D 盘**、**真机每轮只新建 1 个工程**（脚本 API 删不掉
工程，就不假装能删，改为输出待清理清单）。

输出 `acceptance_report.json` + `acceptance_report.md`，两份报告口径有自检。
最近一次 full 实测（2026-12-06）：15 项全 PASS，基线 10/10 元件、引脚复核
**26/26**、DRC 0 fatal 0 error；增量改版只改 `R_FB2`、只动 `FB` 网络；
重开复核 26/26。

## 多模型兼容实测（A 方案）

wishcast 运行时**不调用任何模型**；这里测的是「换一家模型当外挂大脑（翻译需求 + 判读工具输出 + 判断能力边界），照样能用」。
固定提示 + **20 题** + **确定性判分**（`preflight` 解析结果 + 固定 JSON 协议，不请模型当裁判）：

| 厂商 | 模型 | T1 翻译(6) | T2 补齐(4) | T3 判读(6) | T4 分诊(4) | 合计 | tokens 入/出 |
|---|---|---|---|---|---|---|---|
| 深度求索 | deepseek-chat | 6/6 | 4/4 | 6/6 | 4/4 | 20/20 | 6875/1131 |
| 月之暗面 Kimi | kimi-k3 | 6/6 | 4/4 | 6/6 | 4/4 | 20/20 | 8572/7939 |
| 智谱 GLM(方舟托管) | glm-5-3-flash-260828 | 6/6 | 4/4 | 6/6 | 4/4 | 20/20 | 7108/1221 |
| 智谱 GLM(方舟托管) | glm-5-4-261123 | 6/6 | 4/4 | 6/6 | 4/4 | 20/20 | 7108/1003 |
| 字节 Coze(方舟托管) | coze-2-2-turbo-261215 | 6/6 | 4/4 | 6/6 | 4/4 | 20/20 | 8043/1060 |

| 组 | 测什么 | 判分 |
|---|---|---|
| T1 翻译 | 口语需求 → 一句规范需求（`docs/搭配DeepSeek使用教程.md` 第 1 步提示词原文）；含 LDO、OLED+传感器节点、带成本上限三类表达 | `preflight` 必须 `ready`，板型/电压/电流/周期/成本上限与期望一致（预算被删就判失败） |
| T2 补齐 | 工具自己的 `ai_prompt` + 用户补充一句 → 合并成一句（缺电流 / 缺输入电压 / 缺输出电压） | 同上 |
| T3 判读 | 预算超支 FAIL / 尺寸超限 DEFECT / PCB 全败 FAILED / 正常 READY / 预检缺参数 / `best_effort` 不是可投板（真实输出节选） | 固定 JSON `{verdict, reason, next}`：verdict 对、原因命中关键词、失败场景不得说成「可直接投板/已通过」（否定引用不误伤） |
| T4 分诊 | 四口 USB HUB / 升压带蓝牙 / 参数齐全 / 缺输出电流 | JSON `{verdict, reason}` 与 `preflight` 真实结论一致（期望值绑定 `preflight`，防题干与工具漂移） |

```bash
python tools/model_matrix.py --list        # 11 家模板与 key 是否就绪
python tools/model_matrix.py --dry-run     # 不联网，自测判分 20 题
DEEPSEEK_API_KEY=... python tools/model_matrix.py --only deepseek \
  --merge --json tools/model_matrix_results.json --md docs/多模型兼容矩阵.md
MOONSHOT_API_KEY=... python tools/model_matrix.py --only moonshot --rpm 2.8 \
  --merge --json tools/model_matrix_results.json --md docs/多模型兼容矩阵.md
ARK_API_KEY=... python tools/model_matrix.py --only ark-glm53,ark-glm54,ark-coze --retries 10 \
  --merge --json tools/model_matrix_results.json --md docs/多模型兼容矩阵.md
python tools/model_matrix.py --render-only tools/model_matrix_results.json --md docs/多模型兼容矩阵.md
```

扩题后首跑不是一跑就绿：20 题先 19/20，两次问题都在工具侧——① T1 提示没写清「按板型区分的必需参数」，
模型对 OLED/传感器板反问输入电压；② 模型译出「OLED显示」后，解析器把「显示」误报未识别词 → `needs_align`。
澄清提示 + `parser.py` 把「显示」列为通用词（「做个显示板」仍判 unsupported）后 **20/20**；判分标准未改。
A 方案首轮（9 题）暴露的解析器三处盲区与提示口径修复见
`docs/2026-12-28_0012_多模型兼容实测A方案_DeepSeek九题全绿与解析器三处盲区.md`；
扩题与 B 方案全过程见 `docs/2026-12-28_0025_多模型扩题20道与可选llm解析增强_规则vs模型口语对照.md`。
结果表：`docs/多模型兼容矩阵.md`。

当前实跑 **5 行**（DeepSeek、Kimi、智谱 GLM-5.3-Flash / GLM-5.4 方舟托管、字节 Coze 2.2 Turbo 方舟托管）；
豆包自家 `doubao-seed-*` 在方舟要付费开通，本账号只开了免费模型故未测；其余模板
（MiniMax / 通义 / 智谱直连 / 混元 / 阶跃 / OpenAI / Anthropic / Gemini）需各自 API key 后 `--only` 即可。

接入火山方舟（字节 key）时踩到并修掉的五个工程点（都不改判分标准）：
方舟账号的**安心体验模式只管不扣费，不替代「开通模型」**——没在控制台开通的模型一律 404 `ModelNotOpen`（模型未开通）；
刚开通的模型各节点缓存未同步会**间歇 404 `ModelNotOpen`**（同一模型连测 5 次只成功 2–3 次）→ `chat()` 把 404 且含该错误码当临时错误重试（2 秒），配 `--retries 10`；
模型有私有开关时用厂商配置的 `extra_body` 透传（如方舟 `{"thinking":{"type":"disabled"}}` 关深度思考），并可按厂商设 `temperature`（方舟这三个模型实测按 1 跑）；
解析器通用词加「定时」（Coze 译「555 定时呼吸灯」被词表只有「定时器」误报未知词；「做个定时插座」仍判 unsupported）；
`--merge` 后 `temperatures` 按合并后的全部厂商重算（否则会丢 Kimi 的 temp=1 注记）。
详见 `docs/2026-12-28_0120_火山方舟免费模型接入_豆包未开与GLM-Coze三行全绿.md`。

接入 Kimi 时踩到并修掉的四个工程点（都不改判分标准）：
`kimi-k3` 只接受 `temperature=1`（传 0 报 400）→ 厂商配置可单独设 `temperature`；
免费档 **3 RPM** → 脚本加 `--rpm` 节流 + 429 退避重试（`--retry-wait`），并用新增的 `--merge` 把分次结果并进同一份 JSON；
k3 推理要耗输出 token，`max_tokens=800` 会把 t1f 截成空回复 → 厂商配置 `max_tokens: 2048`，空回复会在 detail 里写明 `finish_reason`；
判分器原先把「直至 DRC 全部通过再交付」「DRC 全部通过前不得投板」误判成“声称已通过”（t3f）→ 目标/条件从句豁免，
同时解析器把 `显示/数据/连接/采集` 列为通用词（「做个数据采集板」「做个显示板」仍判 unsupported）。
注：k3 强制 temperature=1，同一题每次措辞会变（t1e 三次分别写「OLED显示数据」「接口连接…」「传感器采集数据」），
T1 译文里的通用动词若再换新说法，严格解析器仍可能停在 `needs_align`；复跑同题分数可能小幅波动。
详见 `docs/2026-12-28_0045_Kimi接入实测_kimi-k3二十题全绿与脚本四项适配.md`。

真机端到端（A 方案实测）：DeepSeek 整理出的「12V输入，3.3V/500mA降压输出」
原样输入 → exit 0 / READY、引脚复核 26/26、PCB PASS、DRC 0、30.66×19.10mm、gerber/bom/pnp 全出。

### B 方案：可选 `--llm` 解析增强（默认关闭）

不加 `--llm` 时与以前完全一致（不联网、不读 key）。开了 `--llm`，模型只把口语翻译成字段 JSON，
**逐字段严格校验 + 每个数字必须能在原话找到出处**（含 `500mA↔0.5A`、`1秒↔1000ms`、中文数字「三点七伏/五百毫安」），
任一不过（接口错 / 坏 JSON / 编造数字 / 板型与电压方向矛盾 / `sensor_node` 无依据）→ **整份不采信，回退规则解析**，
原因写进 `out/llm_parse.json`。选型、电气校验、PCB、交付判定全部仍走确定性链路。

```bash
export WISHCAST_LLM_API_KEY=sk-...   # 未设时回退 DEEPSEEK_API_KEY；base_url/model 可用 WISHCAST_LLM_* 覆盖
python -m wishcast "把 3.7V 升成 5V/1A 输出" --llm --backend mock --no-pcb --out out/llm_demo
python -m wishcast --preflight --llm --json "充电宝 3.7 伏升到 5 伏，带得动 1 安的小风扇"
```

口语对照（`tools/llm_bench.py`，8 条固定期望字段，DeepSeek）：规则可直接用 **3/8** → `--llm` 后字段一致且预检不拒绝 **8/8**，
回退 0，tokens 3629/392（平均每次 453/49）。采信模型字段后**不删**原话里规则认不出的词，所以这类口语预检停在
`needs_align` 而不是 `ready`（保守，不假装 ready）。对照表见 `docs/llm解析增强对照.md`。

## 板子度量尺（`tools/measure_board.py`）

“像不像人画的”原本只有主观分。这把尺子把它拆成可复算的数，全部从落盘产物取：

```bash
python tools/measure_board.py out/decouple_v6                 # 单块板
python tools/measure_board.py out/decouple_v6 --baseline out/silk_v2   # 带 Δ
python tools/measure_board.py --all out                       # 批量，看浮动
```

| 指标 | 来源 | 第三方工程可用 |
|---|---|---|
| 板框 / 板面积 | GKO 板框层实测，`sizeMm` 仅作交叉校验 | 是 |
| 走线总长 / 覆铜轮廓 | GTL+GBL，`G36/G37` 区段单列不计入走线 | 是 |
| 过孔数 / 通孔件孔数 | Via 与 PTH 钻孔文件按刀具相减 | 是 |
| 最窄 / 最宽走线 | Gerber 圆孔径最小值 / 最大值 | 是 |
| 电源网最窄线宽 | `widthVerify` 实测 | 否（需 JSON） |
| 去耦中位间距 / 位号覆盖率 | `decouplingChosen` / `pcb_silk` | 否（需 JSON） |

设计约束：**Gerber 优先、JSON 可选**（第三方开源工程没有 `eda_project.json`）、
**算不出来就 `null` 并写 `why`**，绝不填一个像样的假数。

配套的 `tools/epru_read.py` 直接读工程包（`.epro2` 是 zip，内含逐行 JSON 的 `.epru`），
**不开 EDA 就能拿到器件 / 位号 / 坐标 / 角度 / 焊盘网络**：

```bash
python tools/epru_read.py out/decouple_v6/manufacturing/project.epro2
# → PCB rec=555 comp=17 pad_net=94，11 网络，17 位号带坐标与角度
```

一块板的基线采集从「开 EDA 跑 15 分钟」降到「读一个 zip 的秒级解析」。

## 配套工具 gild（同一会话桥的第二个入口）

`gild` 原名 `image2pcb`，是把"一张画稿/照片"做成可下单沉金工艺 PCB 的配套工具。
它存在的意义不只是多一个功能，而是证明这套 EDA 会话桥**不是一次性工程**：
同一套 `backends.py` / 落图策略 / 自检框架，换一个上游输入即可产出另一类可投板文件。

```bash
# 一张图 → 只做正面（背面留空）
python -m gild 图.png --width-mm 50

# 两张图 → 正反各一张，各走自己的分色链路
python -m gild 正面.png 背面.png --width-mm 50

# 先看四版完整效果图，选定后定版落图（不重算分色）
python -m gild 图.png --width-mm 50 --variants
python -m gild --pick 2 --from out/xxx
```

关键能力（均有真机实测）：异形板框（沿画稿取形，或用实拍照片做透视校正标定）、
挂孔/长圆槽(G85)/无孔三种悬挂方案、黑金白三色分层、沉金面积按正背合计判 20% 并带五档降级、
铜层开缝解决 EDA 裁掉内环导致孔洞填实、出厂自检 8~12 项数值判据。

实测记录：正八边形异形板 77.09mm → 12/12 自检通过；两张独立图双面 → 9/9 通过，
背面铜区域 592.9/601.9mm²（99%）；四版对比定版 → 8/8 通过，铜面积 383.7/414.0mm²（93%）。

依赖 Pillow（不在标准库），**不随 wishcast 安装包分发** —— `pip install .` 只装
wishcast 本体，不会把 gild 塞给只用主包的人（它一 import 就 `ModuleNotFoundError`）。
要从源码目录跑 gild：`pip install -e .[gild]`（或单独 `pip install Pillow`），
然后 `python -m gild ...`。不在仓库里时 `python -m gild` 会报找不到模块，这是预期
行为，不是装坏了。

gild 的 Pillow 也可装在独立目录，用环境变量指向，不污染主包：

```bash
# 默认读 D:/ai_work/deps/gild；旧变量 IMAGE2PCB_DEPS 仍兼容
export GILD_DEPS=/path/to/deps
```

## 目录结构

```
wishcast/          # 主包：parser/spec/design/lcsc/bomfile/revise/facts/preflight/accept/router.js/rules_infer.js/verify/backends/cli
  router.js       # 自研网格对齐布线器（纯函数，EDA 模板内联 + node 单测共用）
  rules_infer.js  # 规则推断层 + facts() 事实导出（纯函数，逐脚归类/AI 提议提示）
  js/             # 外置的 EDA 侧 JS 模板（可静态语法体检，见 tests/check_js_syntax.mjs）
    repair.js         # 复核 + 自愈（生成链路与"修已有工程"共用同一份实现）
    repair_only.js    # "修已有工程"链路模板
    revise_step0.js   # 增量改版：只替换变化元件
  bomfile.py      # 外部 BOM 覆盖：按位号换料（patch）/ 整份替换（replace），编号锁定
  revise.py       # 增量改版：需求差分 + 锁定约束 + 非公共网络子图闭包
  facts.py        # 器件事实导出器：按型号/编号取件取几何，输出结构化事实 JSON
  preflight.py    # 需求预检：缺口 / 能力边界 / 对齐提示词（前端弹窗的数据契约）
  web.py          # 本地前端服务：标准库 HTTP + 子进程流式进度 + 任务轮询（python -m wishcast.web）
  webui/index.html # 单页前端：输入 → 预检四分支 → 生成 → 报告（零外部依赖）
  accept.py       # 一键验收入口：四层验收，输出自描述报告
tests/cases/      # 3 个案例定义（JSON，run_cases.py 只扫这里）
tests/bom_tps54302.json      # 换料示例（TPS54302，不放在 cases/，避免被案例扫描误读）
tests/bom_tps563201.json     # 换料示例（TPS563201，自举脚名 VBST 的全新器件）
tests/run_cases.py
tests/test_bomfile.py        # 外部 BOM 单测（python，不启动 EDA）
tests/test_revise.py         # 增量改版单测（python，不启动 EDA）
tests/test_lcsc_cap.py       # 高压电容编号与耐压降额单测（python，不启动 EDA）
tests/test_parser_unknown.py # unknown_terms 单测（python，不启动 EDA）
tests/test_preflight.py      # 预检契约单测（python，不启动 EDA）
tests/test_web_ui.py         # 本地前端单测：真实监听端口 + mock 全链路 + 路径穿越（python，不启动 EDA）
tests/test_cli_preflight_gate.py # 生成前闸门：认不出的需求必须拒绝且不落产物（python，不启动 EDA）
tests/test_accept_discovery.py  # 一键验收 L0 清单完整性：扫目录+豁免带理由+未归类即红（python，不启动 EDA）
tests/check_js_syntax.mjs    # EDA 侧 JS 模板语法体检（node，不启动 EDA）
tests/test_router.mjs        # 布线器几何单测（node，不启动 EDA）
tests/test_rules_infer.mjs   # 规则推断单测（node，喂真实引脚名，不启动 EDA）
tests/test_facts.mjs         # 事实导出单测（node，逐脚归类/提议提示，不启动 EDA）
tests/test_gild_preprocess.py # 配套工具 gild 的分色/板框/开缝/多版定版单测（python，不启动 EDA）
gild/               # 配套工具：图片 → 沉金工艺 PCB（复用同一套会话桥与自检框架）
  preprocess.py   # 分色、板框、孔/槽、丝印、20% 沉金预算与降级阶梯
  variants.py     # 四版方案派生、并排对比图、定版复用与冻结参数校验
  vectorize.py    # 矢量化：绕向判定 + 开缝（解决 EDA 只吃简单多边形）
  verify.py       # 出厂自检：铜面积/同形/边距/板框闭合/尺寸/挂孔/丝印失败率
docs/目标验收表.md
docs/流程复验与优化方案.md
docs/AI经验闭环方案.md
```

## 参赛信息

- 赛事：嘉立创EDA「AI 驱动硬件开发工具生态热身赛」
- 赛道：工具生态赛道（选题：许愿式硬件开发，交付形态 CLI / Python SDK）
- 定位：运行时零模型调用——AI Agent 或前端可以调用它；数据层（解析/选型/规则/原理图）确定性可复现，PCB 布局与布线由 EDA 引擎抽样（见上「确定性到哪一层」）
- 统一参赛话题（必填，须与本串完全一致）：`#嘉立创EDA AI生态热身赛`
- 目标验收表：[docs/目标验收表.md](docs/目标验收表.md)（每条目标附一条可复现命令与可核对数值）
- 交付自检清单：[docs/参赛交付自检清单.md](docs/参赛交付自检清单.md)（逐条对照官方提交要求 + 可点证据）
- 报名立项与作品提交窗口：2026-12-03 至 2027-02-12；评审公示 2027-03-01 至 03-08

## License

MIT

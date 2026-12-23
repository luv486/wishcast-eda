# 真机证据摘要（`runs.json` + `other_wishes.json`）

`out/` 在 `.gitignore` 里（每跑约 400KB，含 EDA 工程 UUID 与 Gerber 二进制），
而验收表、README 与作品页十几处把 `out/ds1_vXX` 当证据。仓库里没有这些目录，
所以这里放**可核对的摘要**：每个数字都能在作者本机的 `out/ds1_vXX/eda_project.json`
里原样找到，完整产物仍不入库。

## 口径

- 来源：`out/ds1_v*/eda_project.json`，真机 `--backend lceda`，同一句 DS1 需求
  （`12V输入，3.3V/500mA稳压输出，带OLED显示和I2C温湿度传感器`）
- 生成：`python tools/export_runs.py`，产物即本目录的 `runs.json` 与 `other_wishes.json`
- 当前快照：**48 跑** —— 37 PASS / 7 FAILED / 4 无判定（末次 ds1_v47，2026-12-18 补跑）
  （v1、v2 只到数据层没推进 PCB；v20、v37_rep 未产出判定）

## 非 DS1 需求：泛化 + 重复性（`other_wishes.json`）

同一套代码换一句需求还灵不灵、能不能**稳定重复**？2026-12-18 串行跑了 11 次真机
（升压 7 跑、24V 输入降压 4 跑，同一台机、同一个已登录的 EDA 客户端）：

| 跑次 | 需求 | verdict | quality | 引脚复核 | 板框 (mm) | 面积 mm² | DRC |
|---|---|---|---|---|---|---|---|
| `boost_v1` | 升压 5V→12V/1A | PASS | OK | 17/17 | 19.70×18.04 | 355.4 | 0 |
| `boost_v2` | 升压 | PASS | OK | 17/17 | 19.60×17.16 | 336.3 | 0 |
| `boost_v3` | 升压 | **PASS_WITH_WARNING** | **DEGRADED**（pour_incomplete） | 17/17 | 20.07×18.37 | —（见注 4） | 0 |
| `boost_v4` | 升压 | PASS | OK | 17/17 | 20.05×14.45 | 289.7 | 0 |
| `boost_v5` | 升压 | PASS | OK | 17/17 | 23.69×14.35 | 340.0 | 0 |
| `boost_v6` | 升压 | PASS | OK | 17/17 | 23.69×14.35 | 340.0 | 0 |
| `boost_v7` | 升压 | **PASS_WITH_WARNING** | **DEGRADED**（pour_incomplete） | 17/17 | 23.46×15.97 | 315.6 | 0 |
| `buck24_v1` | 降压 24V→5V/1A | PASS | OK | 26/26 | 23.09×24.34 | 562.0 | 0 |
| `buck24_v2` | 降压 | PASS | OK | 26/26 | 24.54×26.15 | 641.7 | 0 |
| `buck24_v3` | 降压 | PASS | OK | 26/26 | 25.74×18.33 | 471.8 | 0 |
| `buck24_v4` | 降压 | PASS | OK | 26/26 | 22.08×26.13 | 577.0 | 0 |

**能说的**：11/11 交付 `READY` / exit 0、引脚复核全对（17/17、26/26）、DRC 0；
单次耗时 69~103 秒。

**必须一起说的**：
1. 严格 verdict 是 9 PASS / 2 `PASS_WITH_WARNING`：`boost_v3`、`boost_v7` 覆铜只铺上
   1/2 面（另一层 region 建了但没铜），交付仍 `READY`，报告首屏与 `pending` 里写明降级。
   两面齐全 **9/11 ≈ 82%**。
2. 缺面不是抽签运气：那两次里**同一次跑的两轮布局都缺**，而且重建覆铜 3 次返回同一结果
   （v7 的 `pcb_pour.rebuildTries` 三次都是 `[1]`）。当时以为是会话/工程级状态，**当晚已查明并修复**：
   根因是那两块板的**底铜没有任何 GND 连接点** → 整片底铜是孤岛被当死铜删光；
   修法是覆铜前补 1 个 GND 缝合过孔当锚点（见下一节 `pour_anchor_runs.json`）。
3. 新拓扑没有同类尺寸基线 → **尺寸守门不启用**（报告会印「未启用」）；板框面积波动：
   升压 289.7~355.4（极差/均值 20%）、24V 降压 471.8~641.7（30%）。
4. `boost_v3` 的 `areaMm2` 是 `—`：它跑在「质量门丢明细」修复之前（降级路径会把过孔/
   走线/面积全写成 None），`boost_v7` 是修后跑的，降级也保留了明细（面积 315.6）。
   历史值不补写，保留原样。
5. 升压输出 >23.3V（库内 22µF 最高 35V，1.5 倍降额需 36V+）仍会被 R02 明确拦下。
6. 跑批工具：`python tools/stability_run.py --runs 3`（串行、落 `out/_stability/summary.json`）。

## 覆铜锚点修复后的验证跑（`pour_anchor_runs.json`）

根因与修法见 `docs/2026-12-18_1720_覆铜缺面根因_底铜无GND锚点与缝合过孔.md`：
缺面那两块板的底铜没有 GND 焊盘/走线/过孔 → 整片铜是孤岛 → `preserveSilos=false` 删光；
现在覆铜前先查每层有没有 GND 连接，缺就在净空最大处补 1 个 GND 缝合过孔。

最终代码 9 跑（升压 v14~v20、24V 降压 v5~v6，2026-12-18 晚真机串行）：

| 跑次 | 需求 | verdict | 覆铜层 | 锚点落孔 | 落点净空 (mil) | 板框 (mm) | 面积 mm² | DRC |
|---|---|---|---|---|---|---|---|---|
| `boost_v14` | 升压 | PASS | 1+2 | 否（已有 GND 过孔） | — | 27.04×14.35 | 388.0 | 0 |
| `boost_v15` | 升压 | PASS | 1+2 | 否（已有 GND 过孔） | — | 26.99×14.44 | 389.7 | 0 |
| `boost_v16` | 升压 | PASS | 1+2 | 否（已有 GND 过孔） | — | 26.98×12.88 | 347.5 | 0 |
| `boost_v17` | 升压 | PASS | 1+2 | 否（已有 GND 过孔） | — | 18.68×14.35 | 268.1 | 0 |
| `boost_v18` | 升压 | PASS | 1+2 | 否（已有 GND 过孔） | — | 18.38×15.69 | 288.4 | 0 |
| `boost_v19` | 升压 | PASS | 1+2 | **是**（(944.65, -182.85)） | 109.14 | 21.22×13.82 | 293.3 | 0 |
| `boost_v20` | 升压 | PASS | 1+2 | **是**（(256.59, -508.78)） | 101.07 | 23.67×13.65 | 323.1 | 0 |
| `buck24_v5` | 降压 24V→5V | PASS | 1+2 | 否（已有 GND 过孔） | — | 30.14×18.33 | 552.5 | 0 |
| `buck24_v6` | 降压 24V→5V | PASS | 1+2 | 否（已有 GND 过孔） | — | 27.39×17.65 | 483.4 | 0 |

**能说的**：9/9 PASS（quality=OK、覆铜 2/2、DRC 0、引脚复核 17/17 与 26/26），
**全部第 1 轮布局就达标**，耗时 70.7~85.7s；其中 `boost_v19`/`v20` 的 `pour.anchor.placed=true`
（日志 `needed:true, layersMissing:[2], gndVia:0, clear 109.14 / 101.07`）。

**必须一起说的**：
1. 9 跑里只有 2 跑真正走了「锚点落孔」路径（路由没留 GND 过孔的那两跑），其余 7 跑路由本来就有
   GND 过孔（`needed:false`，板子未被改动）—— 「修复后 9 跑」不等于「修复了 9 个缺面板」。
2. 中间过程 `boost_v8~v13` 未入此文件：它们跑在锚点首版（有 NaN 污染坑，`placed:false/no-room`），
   靠第 2 轮换布局拿到 `[1,1,2,2]`，6 跑全 PASS 但耗时 91.9~99.3s；修复 NaN 后 v14~v20 都第 1 轮达标。
3. 每跑除通用摘要外还带 `pour`（`layers` / `blocks` / `rolledBack` / `anchor`）、`layoutRound`、
   `pourAnchorLog`（每次锚点检查一行，含 `needed/placed/why/gndVia/layersMissing/spot/clear/bestClear/viaId`）。
4. 另跑 1 次 DS1 回归（不在此文件）：PASS、2/2、DRC 0、`needed:false`（板上有 12 个 GND 过孔）。
5. 只补 1 个缝合过孔；4 层板内层（15）只在逻辑上覆盖，未真机验证；落点只看几何净空，不预测 DRC。

## 字段（只列会用来核对的）

| 字段 | 含义 |
|---|---|
| `run` / `n` | 跑次目录名与序号（`ds1_v43` → `n=43`） |
| `verdict` | `pcb_verdict`（`PASS` / `PASS_WITH_WARNING` / `FAILED` / `null`） |
| `quality` | `pcb_quality.grade` 与 `reasons`（`OK` / `DEGRADED`） |
| `sizeMm` | `pcb_outline.sizeMm`，板框宽×高（mm，字符串） |
| `areaMm2` / `sizeDevPct` / `sizeMedianMm2` / `sizeBaselineN` | 面积、偏离同类中位百分比、中位值、基线样本数 |
| `viaCount` / `traceLenMm` / `traceSegs` | 过孔数、走线总长、走线段数（布线代价，仅展示不判定） |
| `sizeGate` | 尺寸守门的 `target` / `tolPct` / `hit` / `chosen` / 逐抽 `tries[{sizeMm, hit, devPct}]` |
| `routing` | 布线 `done/total` |
| `drc` | `errors`（`pcb_drc` 条数）、`verified`（引擎是否真的跑过）、`blocked`、`blockers` |
| `pin` | `matched/total`、`allPins`、`ruled`、`unruled`、`classified{allow,forbid,decide,unknown,injectFailed}` |

## 怎么核对

```bash
python - <<'EOF'
import json
d = json.load(open("docs/evidence/runs.json", encoding="utf-8"))
r = next(x for x in d["runs"] if x["run"] == "ds1_v38")
print(r["verdict"], r["quality"], r["sizeGate"]["hit"])
print([t["devPct"] for t in r["sizeGate"]["tries"]])  # [9.0,-0.8] [18.7,-0.8] [7.7,-0.8] [16.5,-0.8]
EOF
```

## 两条读法提醒

- 历史日记（`docs/2026-12-11_*.md` 等）里写的 `out/ds1_vXX` 是**当时本机的路径**；
  数字核对以本文件为准。
- `ds1_v38` 的 `quality.grade` 是 `OK`，那是**旧代码**产物：守门四抽全未命中
  （最宽 +16.5%），当时只有面积阈值（±15%）在判，后来才补了 `size_gate_missed`
  → `DEGRADED`（见 `docs/2026-12-14_0110_板子质量_尺寸守门没守住不许判OK.md`）。
  摘要保留旧值，是为了让"旧的判定确实漏了"这件事可被验证。

## 原理图优化对照图（`sch_opt/`，2026-12-19）

只做原理图阶段（`--no-pcb`）的三块真机导出图，改前/改后同源同板型对照：

| 文件 | 板型 / 工程 UUID | 看点 |
|---|---|---|
| `sch_opt/before_boost_v20.png` | 升压（改前） | 旧布局：电源全用符号、说明区空白、标题栏默认名 |
| `sch_opt/buck_opt6.png` | 降压 `18bcf80840b94243806ac8c285aeaa8b` | 两行信号流布局；SW/VOUT 总线（2 树 21 段）；VIN 三脚就地 Power 符号；26/26、无自愈 |
| `sch_opt/boost_opt5.png` | 升压 `f386b3d32180407f9bea28e07182620e` | VIN/SW 总线（2 树 19 段）；17/17、无自愈 |
| `sch_opt/uart_opt2.png` | 串口 `e12157a18abc43aabe129fed9eb644b5` | 直连 UD±/TXD/RXD 与 CC 走线；29/29、无自愈 |

配套规则与验收见 `docs/2026-12-19_0030_原理图优化_信号流布局_真实连线_图纸信息.md`、`docs/目标验收表.md` G50。

## 原理图优化第二版对照图（`sch_opt/`，2026-12-20）

功率芯片自动旋转（输入朝左、SW 朝右）+ 降低板 D1 前置给 VOUT 让通道 + 多脚信号网按脚数优先；
只做原理图阶段（`--no-pcb`）：

| 文件 | 板型 / 工程 UUID | 看点 |
|---|---|---|
| `sch_opt/buck_opt8.png` | 降压 `a9517fa658c64d9382e6dbbc4caef0cd` | U1 旋转后 SW 朝右，SW 12 段 T 形干线（连 U1→C_BST→D1→L1）、VOUT 9 段（连 L1 右脚→R_FB1/C_OUT），26/26、无自愈、DRC warn 2（固有） |
| `sch_opt/boost_opt7.png` | 升压 `778033dbeece49f0a7a4af4463242a38` | U1 旋转后 VIN 10 段 + SW 9 段两棵树保持；17/17、无自愈、DRC warn 1 |
| `sch_opt/uart_opt4.png` | 串口 `8a92d76a1e2a4cce92a895bd7d4d5c3b` | 回归：布局/走线同 uart_opt2，29/29、无自愈、DRC warn 1 |

配套规则与验收见 `docs/2026-12-20_1100_原理图优化第二版_芯片旋转与干线通道.md`、`docs/目标验收表.md` G51。

## 原理图优化第三版（busRoute 成树：行间候选/十字回退 + 升压 D1 旋转，`sch_opt/`，2026-12-20 19:34）

方案 1+2 一起改：`router.js` 补行间候选 + 零交叉优先/严格十字回退；`backends.py` 升压整流
二极管转 180°（A 朝左接 SW、K 朝右接 VOUT）。只做原理图阶段（`--no-pcb`）：

| 文件 | 板型 / 工程 UUID | 看点 |
|---|---|---|
| `sch_opt/buck_opt9.png` | 降压 `c9b0a1952658485aaf40d14bbce9d894` | `busNets=3`：FB 9 段成树 + SW 12 段 + VOUT 9 段（共 30 段）；FB 跨两行必穿 SW/VOUT 干线 → 4 处严格十字、0 搭接（26/26 实证不短接）；26/26、无自愈、DRC warn 2（固有） |
| `sch_opt/boost_opt8.png` | 升压 `1c33677e0a3b4d0292cd48abce429785` | D1 旋转 180° + 行间候选：`busNets=3`：VIN 10 段 + VOUT 9 段 + SW 9 段（共 28 段），**0 交叉**；17/17、无自愈、DRC warn 1 |
| `sch_opt/uart_opt5.png` | 串口 `e3e0884ac5d5457494759ef6cadae0a6` | 回归：与 uart_opt4 逐项一致（27 条/61 点、无总线、directWired 2），29/29、无自愈、DRC warn 1 |

配套规则与验收见 `docs/2026-12-20_1934_busRoute成树_行间候选与十字回退_升压D1旋转.md`、`docs/目标验收表.md` G52。

## 原理图优化第三版（串口真实连线与聚拢 + 降压 FB 就近化消交叉，`sch_opt/`，2026-12-21 15:30）

只做原理图阶段（`--no-pcb`）。串口板主信号流排成一行 `J1 → U1 → J2 → C_VCC`；
降压板附属行 `R_FB1` 移到最右；升压板摆位不变、FB 退化成一根直连：

| 文件 | 板型 / 工程 UUID | 看点 |
|---|---|---|
| `sch_opt/buck_opt10.png` | 降压 `f7d6096d3aac40fdbb22950ce862c85b` | 附属行 `R_COMP,C_COMP,R_FB2,C_OUT,R_FB1`：FB 树从最右 R_FB1 外侧（x=1100）引出，沿 `y=520` 横干接 U1.FB 与 R_FB2；交叉 4→1（仅 FB 竖段×SW 横干，回读确认无节点）；`busNets=3/30 段`；26/26、无自愈、DRC warn 2（固有） |
| `sch_opt/boost_opt9.png` | 升压 `ba0d499237ef46e0889bd251cb8f2abc` | 摆位不变：VIN 10+VOUT 9+SW 9 = 28 段、**0 交叉**；FB 由 3 标签变为 `R_FB1→R_FB2` 一根直连 + U1.FB 1 标签（导线 10→9、标签 4→3）；17/17、无自愈、DRC warn 1 |
| `sch_opt/uart_opt6.png` | 串口 `a39e8615a2384761b1ef5f0d97e0588e` | 一行主信号流：`UDP (220,445)→(560,445)`、`UDN (220,435)→(560,435)` 两根水平直连 + 中段标签，`CC_1` L 形实线接 R_CC1；TXD/RXD 仍两端标签；导线 27→26、标签 14→13、`labelWarns=0`；29/29、无自愈、DRC warn 1 |

配套规则与验收见 `docs/2026-12-21_1530_原理图优化第三版_串口真实连线与降压交叉消除.md`、`docs/目标验收表.md` G53。

## 原理图优化第四版（悬空脚 NC 标记 + DRC 分诊，`sch_opt/`，2026-12-23 09:25）

只做原理图阶段（`--no-pcb`），**布局/布线零改动**，图上只多了绿色 No-Connect 叉号，
DRC 里的 `CHECKFLOATPIN` 随之消失：

| 文件 | 板型 / 工程 UUID | 看点 |
|---|---|---|
| `sch_opt/buck_opt11.png` | 降压 `471bbad3bb2b4a8086e9478e90d5f4e6` | `U1.6 FREQ` 标 NC 绿叉；DRC 2→1（仅剩 `ATTRMATCHCODE`，advice 已说明为器件标准化提示）；26/26、18 条/94 点、总线 3 棵/30 段不变 |
| `sch_opt/boost_opt10.png` | 升压 `2e9a0e4a1a20457d82e693760f27abe2` | `U1.6 NC` 标 NC 绿叉；DRC 1→0；17/17、9 条/70 点、总线 3 棵/28 段不变 |
| `sch_opt/uart_opt7.png` | 串口 `266d001a24df4492b41bfbc6c5803a83` | 15 个悬空脚全标 NC：`J1.EH1~4`、`SBU1/2`、`U1` 的 `N.C./OUT#/CTS#/DSR#/RI#/DCD#/DTR#/RTS#/R232`；DRC 1→0；`unknown 4→0`；29/29、26 条/59 点、直连 3 不变 |

配套规则与验收见 `docs/2026-12-23_0925_原理图优化第四版_悬空脚NC标记与DRC分诊.md`、`docs/目标验收表.md` G54。

## 没有入库的

- 完整 `eda_project.json`、Gerber、PCB 工程 UUID —— 体积与隐私考量，留在本机 `out/`
- `docs/2026-12-14_0200_*` 等审计文档里提到的历史命令输出 —— 以 `runs.json` 为准
- 离线单测（`tests/`）不依赖本文件；本文件只用来核对真机历史
- `other_wishes.json` / `pour_anchor_runs.json` 只收 `tools/export_runs.py` 里 `OTHER_RUNS` / `ANCHOR_RUNS` 显式列出的目录（不做通配扫描）
- 覆铜缺面修复过程的中间跑（boost_v8~v13，锚点首版 NaN 坑）只在 `out/` 与根因文档里，不入证据文件

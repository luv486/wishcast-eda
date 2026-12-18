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
   （v7 的 `pcb_pour.rebuildTries` 三次都是 `[1]`）——像是会话/工程级状态。**未修**。
3. 新拓扑没有同类尺寸基线 → **尺寸守门不启用**（报告会印「未启用」）；板框面积波动：
   升压 289.7~355.4（极差/均值 20%）、24V 降压 471.8~641.7（30%）。
4. `boost_v3` 的 `areaMm2` 是 `—`：它跑在「质量门丢明细」修复之前（降级路径会把过孔/
   走线/面积全写成 None），`boost_v7` 是修后跑的，降级也保留了明细（面积 315.6）。
   历史值不补写，保留原样。
5. 升压输出 >23.3V（库内 22µF 最高 35V，1.5 倍降额需 36V+）仍会被 R02 明确拦下。
6. 跑批工具：`python tools/stability_run.py --runs 3`（串行、落 `out/_stability/summary.json`）。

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

## 没有入库的

- 完整 `eda_project.json`、Gerber、PCB 工程 UUID —— 体积与隐私考量，留在本机 `out/`
- `docs/2026-12-14_0200_*` 等审计文档里提到的历史命令输出 —— 以 `runs.json` 为准
- 离线单测（`tests/`）不依赖本文件；本文件只用来核对真机历史
- `other_wishes.json` 只收 `tools/export_runs.py` 里 `OTHER_RUNS` 显式列出的目录（不做通配扫描）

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

## 非 DS1 需求的两次真机跑（`other_wishes.json`）

同一套代码换一句需求还灵不灵？2026-12-18 各跑一次，都是 `交付达成/READY/exit 0`：

| 跑次 | 需求 | 板型 | 元件 | 引脚复核 | 板框 | DRC | 覆铜 |
|---|---|---|---|---|---|---|---|
| `boost_v1` | 5V输入转12V输出，输出电流1A的升压模块 | boost（MT3608） | 7/7 | 17/17 | 19.70×18.04mm | 0 | 2/2 |
| `buck24_v1` | 24V输入，5V/1A降压输出 | buck（MP1584） | 10/10 | 26/26 | 23.09×24.34mm | 0 | 2/2 |

两声明的边界：这两次都是**单次**跑，不能当成功率；升压输出 >23.3V（库内 22µF 最高 35V，
1.5 倍降额需 36V+）仍会被 R02 拦下。

## 字段（只列会用来核对的）

| 字段 | 含义 |
|---|---|
| `run` / `n` | 跑次目录名与序号（`ds1_v43` → `n=43`） |
| `verdict` | `pcb_verdict`（`PASS` / `FAILED` / `null`） |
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

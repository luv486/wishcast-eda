# 包更名：wish2hw → wishcast，image2pcb → gild

时间：2026-12-08 16:00　起因：报名表要填项目名称，两个包名都不适合对外

## 一、为什么改

`wish2hw` 三条都不利：

1. **念不出来**。中文场合只能读"wish 二 h w"，四个音节里两个是字母。
2. **`2hw` 把东西说小了**。`A2B` 天然读作格式转换器，而实际能力是
   需求解析 → 选型 → 电气校验 → 落图 → 自愈 → 经验沉淀，被一个 `2` 压成脚本。
3. **`hw` 有歧义**。hardware / homework 都可能是它。

`image2pcb` 问题小一些（描述准确），但它和主项目不成体系，
且 `image2pcb` 这种"输入2输出"命名同样像转换器。

## 二、撞名核查（2026-12-08，网页实查）

| 名字 | 结果 |
|---|---|
| **WishForge**（原拟用） | **已占**：一家游戏礼物平台（wishforge 独立站点）+ Weinel Ventures 同名游戏。作废 |
| wish2hw | 无撞名，但也无记忆点 |
| wishcast | 未见同名硬件产品，仅个别许愿类小站点 |
| gild | 沉金＝gilding，一词即工序；未见同名 EDA 工具 |

同赛道同类产品（用于区分命名，不作命名依据）：`wishflip.com` 的 Maker 线
（"Describe a circuit in a sentence... deterministic planner assigns real GPIO pins"）、
`bananaboard.app`（一句话 → 原理图 + 布线 + Gerber）、论文 Words2Wires（2023，GPT-4 生成可用电路）。

**因此明确不采用 `words2board`**：那等于主动站到 Words2Wires 的影子下，
评委第一个问题就会是"你和那篇论文有什么区别"。

## 三、新名

| 旧 | 新 | 中文 | 含义 |
|---|---|---|---|
| `wish2hw` | **`wishcast`** | 许愿铸造 | wish + cast（铸造/投出），一句话铸造一块板 |
| `image2pcb` | **`gild`** | 镀金/沉金 | 沉金＝gilding，一道工序的名字 |

两者构成"铸造 → 镀金"的工艺家族，都是动词而非"a2b"转换器命名。

## 四、实际改动

1. **目录**：`git mv wish2hw wishcast`、`git mv image2pcb gild`、
   `tests/test_image2pcb_preprocess.py` → `tests/test_gild_preprocess.py`（保留 git 改名历史）。
2. **文本替换**：74 个文件 314 处（.py/.md/.js/.json/.txt/.toml/.sh/.bat），
   规则按长度优先：`IMAGE2PCB_DEPS` → `GILD_DEPS`、`WISH2HW_` → `WISHCAST_`、
   `wish2hw` → `wishcast`、`image2pcb` → `gild`。
3. **JS 全局名**：`var WISH2HW_ROUTER/LAYOUT/INFER/REPAIR = (function(){...})()`
   统一改为 `WISHCAST_*`（定义处与引用处一起改，node 单测与 EDA 注入共用同一份源码）。
4. **外部依赖目录**：`D:/ai_work/deps/image2pcb` → `D:/ai_work/deps/gild`。
5. **环境变量向后兼容**（`gild/{__main__,eda,preprocess}.py`）：

   ```python
   _DEPS = (os.environ.get("GILD_DEPS") or os.environ.get("IMAGE2PCB_DEPS")
            or "D:/ai_work/deps/gild")
   ```

   旧变量保留兜底，避免别人机器上还设着 `IMAGE2PCB_DEPS` 的脚本一夜失效。
   这三处是本仓库唯一有意保留旧名的地方。

## 五、踩到的坑：`.mjs` 后缀不在替换清单里

第一轮替换只覆盖 `.py/.md/.js/.json/.txt/.toml`，漏了 `.mjs`。
`tests/*.mjs` 用的是**文件路径**而不是包名：

```js
const src = fs.readFileSync(path.join(here, '..', 'wish2hw', 'router.js'), 'utf8');
```

目录一改，`wishcast.accept --level quick` 立刻报 L0「布线器单测」失败，
底层是 `ENOENT`。补替换 6 个 `.mjs` 后恢复。

**教训**：改包名要先按"全仓库文字普查"找残留，不要按后缀猜。
`grep -rl 旧名 . | grep -v .git` 这一步必须做，且要在跑测试之前做。

## 六、验证

| 项 | 结果 |
|---|---|
| `python -m wishcast.accept --level quick` | **L0 9 项 + L1 2 项全 PASS**（含布线器/规则推断/事实导出三个 node 单测、立创编号真机回查 22.77s、mock 端到端） |
| `python tests/test_gild_preprocess.py` | **32 项 PASS，0 FAIL**（ALL PASS） |
| `python -m gild <八角盘> --preview-only` | 正常出图：画稿 80×80mm、板 84×84mm、138 形状、沉金 7.1% |
| `python -m gild --help` / `python -m wishcast --help` | 两个入口均正常 |
| PIL 从新依赖目录加载 | 13.0.0 |

## 七、有意没改的

- **历史文档文件名**：如 `2026-12-07_1745_image2pcb全面优化与出厂自检.md`。
  按项目约定"存量文件不追溯改名"，文件名保留记录当时的名字，
  正文里的命令已替换为 `python -m gild`，照抄仍能跑。
- **git 历史**：旧提交信息里的 `image2pcb(...)` 保留原样，这是事实记录。
- **远端仓库名**：`jialichuang-aifuzhuguajia-shiyan-001` 未动（改名会影响赛事登记链接），
  如需一致要另行决定。

## 八、报名表要跟着改的两处

原稿里的命令已过时，报名文案中如出现请替换：

- `python -m wish2hw "<一句中文需求>"` → `python -m wishcast "<一句中文需求>"`
- `python -m image2pcb <图片>` → `python -m gild <图片>`

项目名称建议：**wishcast 许愿铸造 —— 一句话铸造可投板的原理图与 PCB**

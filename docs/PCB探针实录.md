# PCB 真机探针实录（P0-1，2026-12-06）

> 目的：半天成本确认"原理图 → PCB → Gerber"运行时是否可通。
> 结论：**四步全通**。主体故事可升级为"许愿 → 可下单的制版文件"。
> 探针脚本：`tools/pcb_probe/run_probe*.py`（可用 CH340 工程 534c8f86... 重跑）。
> **第六发全闭环已 PASS**：autoLayout → 板框 → autoRouting 9/9 → DRC 0 条 → Gerber 37KB（见 §6）。

## 1. 全链路实测（一次性跑通，无需写一行占位代码）

| 步骤 | API | 结果 |
|---|---|---|
| 建 PCB 文档 | `dmt_Pcb.createPcb()` | ✓ 返回 uuid |
| 原理图↔PCB 关联建板 | `dmt_Board.createBoard(schUuid, pcbUuid)` | ✓ 返回板名 `Board1_1` |
| 打开 PCB 文档 | `dmt_EditorControl.openDocument(pcbUuid)` + `waitForDocumentReady(tabId)` | ✓ |
| 从关联原理图导入 | `pcb_Document.importChanges(undefined, true)`（force=true 跳弹窗） | ✓ **44 个焊盘全部带真实网络**（GND/V3…），`pad.net.name` 可读 |
| 画板框 | `pcb_PrimitivePolyline.create('', 11, polygon, 0.2, false)` + `pcb_MathPolygon.createPolygon([x0,y0,'L',x1,y0,x1,y1,x0,y1,x0,y0])` | ✓ GKO 精确落矩形 |
| DRC | `pcb_Drc.check(false, false, true)` | ✓ 返回明细数组（未布线报 Connection Error，预期） |
| 导制版文件 | `pcb_ManufactureData.getGerberFile('名', false)` → `sys_FileSystem.saveFileToFileSystem(path, file)` | ✓ **33KB 完整制版包** |

## 2. Gerber 包内容（嘉立创下单格式，实测文件清单）

```
Gerber_TopLayer.GTL / Gerber_BottomLayer.GBL        铜层
Gerber_TopSilkscreenLayer.GTO / GBO                 丝印
Gerber_TopSolderMaskLayer.GTS / GBS                 阻焊
Gerber_TopPasteMaskLayer.GTP                        锡膏
Gerber_BoardOutlineLayer.GKO                        板框（含我们画的矩形）
Gerber_DocumentLayer.GDL / DrillDrawingLayer.GDD    文档/钻孔图
Drill_PTH_Through.DRL / Drill_NPTH_Through.DRL      钻孔
FlyingProbeTesting.json + 坐标 txt                  飞针/贴片
```

## 3. 关键坑（新增 5 条实测结论）

1. **`pcb_PrimitiveLine.create` 在非铜层全部崩溃**（API 0.3.99）：板框层 11、
   多层 12、机械层 14 统一报 `Cannot read properties of undefined (reading 'primitiveId')`；
   铜层 1/2 完全正常（与线宽 0.2/10、坐标量级、primitiveLock 是否缺省均无关）。
   **板框必须走 `pcb_PrimitivePolyline`**（官方 `pcb_MathPolygon.createPolygon` 套路实测可用）。
2. **画布坐标单位是 mil**：GKO 里 `X2743200`（0.00001mm 口径）= 27.432mm = 1080mil，
   与探针画的 X0=1080 逐值吻合。选型/布局换算全部按 mil 来。
3. `importChanges` 导入后元件堆在 x≈1100-1250, y≈-344 附近（mil），焊盘网络可直接读。
4. `pcb_PrimitiveComponent.getAllPins` 不是静态方法（实例方法）；数焊盘用
   `pcb_PrimitivePad.getAll()`。
5. `sys_FileSystem.saveFileToFileSystem(uri, file, fileName?)`：uri 传全路径或
   以 `\` 结尾的目录均可；CLI 启动的会话（带 session id）不受路径白名单限制，实测落盘成功。

## 4. 对故事的影响

- 之前：PCB 深度 3.0 分，"make_plan S5/S6/S7 占位，mock manufacturing 是模拟文件"。
- 现在：**建板→导入→板框→Gerber 的确定性路径全部实证**，剩余工作只剩两件：
  1. 元件布局（有官方 `pcb_Document.autoLayout` / `startAutoLayout` 可探）；
  2. 布线（有官方 `autoRouting` / `startAutoRouting` 可探；自研布线器也可平移到 PCB）。
- Phase 1 的"PCB 最小闭环"从"能不能做"变成"按实测 API 接线即可"，风险等级大幅下降。

## 5. 复跑方式

```bash
python D:/ai_work/tmp/pcb_probe/run_probe.py    # 全链路（建板→导入→板框→Gerber）
```

探针会新建 PCB/板子并在结束时删除，只动新建对象，不碰 CH340 原理图。
产物：`D:/ai_work/tmp/pcb_probe/`（probe_result.json、Gerber.zip、probe4.zip）。


## 6. 第六发：全闭环 PASS（2026-12-06 15:41，社区学习后）

学习来源：官方文档站 prodocs.lceda.cn（作业模型/900s 上限）+ 社区成功案例
github.com/ParticleG/omp-config 的 easyeda-api skill（SKILL.md 沉淀了 AI 调用
EDA 的全部关键坑，与本项目 README 踩坑节高度互证）。

| 步骤 | 结果 |
|---|---|
| `startAutoLayout()` 作业 + 轮询 `getAutoJobStatus` | ✓ completed/100%（jobId: autoroute-1） |
| 布局后焊盘 bbox | 44 焊盘铺开 x:237~1619, y:-515~-233（mil） |
| Polyline 板框（bbox 外扩 100mil） | ✓ |
| `pcb_Document.autoRouting()` | ✓ **9/9 网络布通，耗时 20.6s**，无 failed |
| `pcb_Drc.check` | ✓ **空数组——0 条问题**（布线前是 Connection Error） |
| Gerber | ✓ 37KB，15 个文件；顶层铜 70 段走线、新增 `Drill_PTH_Through_Via.DRL`（自动布线打过孔） |

### 社区互证的关键结论（可直接写进主线）

1. **单位表（官方级确认）**：PCB 画布 1 单位=1mil；原理图 1 单位=0.01inch(10mil)。
   与我们 GKO 逐值实测一致；社区 skill 称这是"AI 调 EDA 的头号错误源"。
2. **修改图元用异步模式**：`prim = await get([id])` → `prim.toAsync()` →
   `setState_*` → `prim.done()`。主线把布线器平移到 PCB 时按这个模式写回。
3. **操作前校验文档类型**：`dmt_SelectControl.getCurrentDocumentInfo().documentType`
   必须 === `EDMT_EditorDocumentType.PCB`，否则 PCB API 报错/返回 null（静默）。
4. **autoRouting 注意事项**（官方文档明示）：内部 900s 硬上限，CLI --timeout 盖不过；
   超时中间结果不提交，要保留改用 `startAutoRouting` 作业模型；
   `props.layers` 必须传启用层，停用层被静默忽略；不传 props = 布所有未布网络。
5. **布局用作业模型**：`startAutoLayout()` 立即返回 jobId，轮询
   `getAutoJobStatus`（state: queued/running/completed/failed，progress 0-100），
   官方推荐"轮询作业进度与终态，避免靠超时猜测"。
6. 枚举值（EPCB_LayerId 等）在脚本上下文未全局暴露，传数字可用（1=TOP, 11=BOARD_OUTLINE
   已实证），但社区规范建议对照 d.ts 注释用枚举。

### 对主线的影响

`make_plan` 的 S5（布局）/S6（布线）/S7（制造文件）三步占位现在全部有实测通路：
S5 = startAutoLayout 作业轮询；S6 = autoRouting（或自研布线器 toAsync 写回）；
S7 = getGerberFile + saveFileToFileSystem。PCB 最小闭环进入"按实测接线"阶段。


## 7. 第七发：生产级增量 PASS（2026-12-06 15:52，参数化布线 + 覆铜 + 丝印 + BOM/坐标）

API 证据来源：api-types.d.ts（pro-api 0.3.99）逐条核对后一次真机 PASS，未试错。

| 步骤 | 实测结果 |
|---|---|
| 布局作业 | ✓ completed/100% |
| **参数化布线** `autoRouting({optimization:1, cornerStyle:0})` | ✓ 9/9 布通 45.8s（props 生效：optimization 1=布通率优先，cornerStyle 0=45度） |
| **GND 双面覆铜** `pcb_PrimitivePour.create('GND', 层, polygon, 'solid', false, 名, 5, 10, false)` 顶层+底层 | ✓ 2 条边框创建成功 |
| **灌铜重建** `rebuildAllCopperRegions()` | ✓ 返回 2 个 Poured，layers=[1,2]（覆铜结果无 create，只能重建生成） |
| **丝印标注** `pcb_PrimitiveString.create(3, x, y, 文本, 'default', 60, 6, 5, 0, false, 0, false, false)` | ✓ 2 条（板名 60mil / 版本 40mil），alignMode 5=中心 |
| **DRC 复查（覆铜后）** | ✓ **空数组——0 条问题**：覆铜避让正确，无短路。这是覆铜能否进主线的硬判据 |
| **BOM** `getBomFile('probe7_bom','xlsx')` | ✓ 7165B 落盘 |
| **坐标** `getPickAndPlaceFile('probe7_pnp','xlsx','mm')` | ✓ 7611B 落盘（unit 是字符串枚举 "mm"；csv 坐标是 UTF-16LE+TAB 无扩展名，官方注明，用 xlsx 规避） |
| Gerber | ✓ 46KB（六发 37KB → 覆铜铜皮入包：顶层铜 70 段走线 → 928 行含铜皮） |

### 新增实测结论（第八批，写进主线）

1. **枚举数值表（脚本上下文直接传数字/字符串）**：布线 cornerStyle 0=45度/1=90度；
   optimization 0=速度/1=布通率/**2=极速仅作业模型可用，阻塞接口传 2 直接报错**；
   pourFillMethod 是字符串枚举 `'solid'|'45grid'|'90grid'`；文字 alignMode 1-9（5=中心）；
   层 ID TOP=1 BOTTOM=2 顶层丝印=3 板框=11；ESYS_Unit 传字符串 `"mm"`。
2. **覆铜 = Pour（边框）+ rebuild（灌铜）两段式**：`pcb_PrimitivePour.create(net, layer, polygon, 'solid', ...)`
   画边框 → `pcb_PrimitivePour.rebuildAllCopperRegions()` 出灌铜结果；覆铜结果（Poured）
   本身无 create API。边框 polygon 用板框同款数据即可，避让由规则负责。
3. **覆铜后必须复查 DRC**：空数组才是避让成功的硬判据（本发 0 问题）。
4. **PCB 文字是 `pcb_PrimitiveString` 不是 Text**（原理图才是 sch_PrimitiveText）；
   13 参全量必传，官方示例字体名 `'default'`。
5. **制造三件套齐了**：Gerber + BOM(xlsx) + 贴片坐标(xlsx, "mm")。CSV 坐标有
   UTF-16LE+TAB 无扩展名坑，主线统一走 xlsx。
6. **参数化布线生效**：props 版比无参版慢（45.8s vs 20.6s），是 optimization=布通率优先
   的正常代价；主线 S6 直接用 `{optimization:1, cornerStyle:0}`。

### 对主线的影响（S5-S7 全部去占位化）

- S6 布线 = `autoRouting({optimization:1, cornerStyle:0})`（小板够用；大板换 startAutoRouting 作业模型）
- S6.5 覆铜 = Pour 创建（GND，顶层+底层）→ rebuildAllCopperRegions → DRC 复查非空即回滚
- S6.6 丝印 = PrimitiveString.create（板名+版本，居中）
- S7 制造文件 = getGerberFile + getBomFile('xlsx') + getPickAndPlaceFile('xlsx','mm') 三件套


## 8. 主线接入完成：S5-S7 去占位化（2026-12-06 16:02，真机 E2E PASS）

第七发流程原样搬进生成链路：`wishcast/js/pcb_stage.js`（外置模板 + 显式占位符，
残留即报错，与 repair/revise 同一约定）+ `LcedaBackend._run_pcb_stage`。

- **默认输出改变**：`python -m wishcast "..." --backend lceda` 现在一句话直接产
  `manufacturing/`（gerber.zip + bom.xlsx + pnp.xlsx，嘉立创下单格式）；`--no-pcb` 退回只出原理图
- 与探针的唯一区别：PCB/板子保留为交付物，不做清理；PCB 失败不回滚原理图，
  verdict=FAILED + 原因如实上报
- **真机 E2E**（"做一个USB转串口的小板，引出TXD和RXD"，工程 8bbad309…）：
  原理图 27/27 引脚复核 → PCB 布局 completed → 布线 9/9（19.9s）→ GND 双面覆铜
  2 面 → 丝印 2 条 → 覆铜后 DRC 0 → gerber.zip 48KB / bom.xlsx / pnp.xlsx 全落盘，
  全程 83s
- `eda_project.json` 新增 pcb_uuid / pcb_verdict / pcb_routing / pcb_drc /
  pcb_manufacturing_dir——重开复核与验收报告直接可用
- quick 验收全绿后提交。评分：PCB 深度 6.5 → 8.5（可投板），均值 7.0 → 7.4


## 9. 遗留小项攻克：多层板 + 覆铜回滚 + 验收纳入 PCB（2026-12-06 16:36）

**第八发探针：多层板 PASS（probe8，api-types.d.ts 逐条核对后一次真机通过）**

- `pcb_Layer.setTheNumberOfCopperLayers(4)`：新建 PCB 默认 2 层；设 4 层后
  **INNER_1(15)/INNER_2(16) 自动启用（layerStatus=1），无需 setLayerVisible**
- `autoRouting({layers:[1,2,15,16]})`：9/9 布通 29.5s，**内层真吃到走线**
  （层15=8 段、层16=2 段 + 6 个 Via 换层）
- **GND 内层平面**：层 15 覆铜 + `rebuildCopperRegionsByLayer(15)` 1 个灌铜结果，DRC 0
- EPCB_LayerStatus：0=NOT_USED（布线静默忽略）1=SHOW 2=HIDDEN；启用层清单必须
  从 getAllLayers 现读，不能写死

**主线增强（pcb_stage.js + backends.py + cli.py）**

- `--pcb-layers 2|4|6…16`（默认 2）：>2 时先设层数再布线，布线层传现读启用清单；
  4 层时覆铜 = 顶层 + 底层 + **GND 内层平面（层 15）**
- **覆铜回滚策略**：灌铜后 DRC 不清零 → 删全部覆铜边框（`Pour.delete(ids)`）→
  重建空灌铜 → 复查 DRC → 清零则 PASS + `pour.rolled_back`（降级无覆铜可投板），
  仍不清零才 FAILED。回滚不吞：CLI 明示"覆铜已回滚"
- 真机四层 E2E（--pcb-layers 4，全程 102s）：布线 9/9（26.6s）→ 覆铜 3 面 [1,2,15]
  → DRC 0 → **gerber.zip 54KB 17 文件（含 Gerber_InnerLayer1.G1 / InnerLayer2.G2
  内层铜 + Via 钻孔）** + bom.xlsx + pnp.xlsx，verdict PASS
- 工程记录：eda_project.json 持续带 pcb_uuid/pcb_verdict/pcb_routing/pcb_drc

**accept full 层纳入 PCB 指标（accept.py）**

- 新增 `_pcb_metrics(base_dir)`：verdict + 布线/覆铜/DRC + 制造三件套**实体校验**
  （文件存在且非空、gerber.zip 含顶层铜 .GTL / 钻孔 .DRL、文件数）
- L2 增加一条 item「真机 PCB 阶段」，verdict 或实体校验不过 → L2 FAIL、L3 不执行；
  MD 报告"真机关键指标"带 PCB 行
- 残余风险清单同步更新（多层电源平面未自动化、回滚只覆盖 DRC 可检出问题）

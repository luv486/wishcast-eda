# PCB 真机探针实录（P0-1，2026-12-06）

> 目的：半天成本确认"原理图 → PCB → Gerber"运行时是否可通。
> 结论：**四步全通**。主体故事可升级为"许愿 → 可下单的制版文件"。
> 探针脚本：`tools/pcb_probe/run_probe*.py`（可用 CH340 工程 534c8f86... 重跑）。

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

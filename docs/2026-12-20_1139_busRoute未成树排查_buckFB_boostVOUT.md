# busRoute 未成树排查：buck FB 与 boost VOUT（2026-12-20 11:39）

对应任务 #79（buck FB 3 脚未成总线树）与 #80（boost VOUT 3 脚未成总线树）。
**本次只排查、未改源码**；结论用真机工程回读几何 + 离线 `planRoutes` 复现验证，数值与真机一致。

## 复现基线

- buck8 工程 `a9517fa6…`：`busNets=2`（VOUT 9 段、SW 12 段），FB 为 3 个标签短线；
  `routed=19/points=84/directWired=2`，flags 11。
- boost7 工程 `778033db…`：`busNets=2`（VIN 10 段、SW 9 段），VOUT 为 3 个 Power 符号；
  `routed=12/points=58`，flags 8。
- 几何回读：`tmp/sch_bus_diag/{buck8,boost7}_dump.json`；离线 `build_input + planRoutes(busWiring:true)`
  得到与真机 `eda_project.json` 完全相同的 stats。

## #79 buck FB：上方撞芯片相邻出脚，下方必穿 SW 干线

FB 三脚：U1.4 `(380,500)` 右出（逃逸列 400）、R_FB1.2 `(700,315)` 右出（列 720）、
R_FB2.1 `(850,315)` 左出（列 830）。

- **候选干线在行上方（y≤295）**：`trunkBlocked` 直接拒绝。FB 脚在 U1 右侧 4 脚最下，
  同列上方紧挨 U1 右缘的 SW/VIN/COMP 三脚（y=470/480/490），竖线从上走会穿过这些相邻脚。
- **候选干线在行下方（y≥520）**：所有 y 都在竖向支线处被拒。SW 总线干线在 y=450
  横跨 x=400..880，FB 两条上排电阻的竖线 x=720、x=830 都严格十字穿过 SW 干线
  （`segMeet=1`，`pathCost +300`；`scoreSegs` 要求代价为 0 → null）。
- 两条上排支线都在 SW 干线跨度内，U1.FB 又无法向上（被自身相邻脚挡），
  所以只要保持当前摆位，FB 树与 SW 干线交叉无法避免；当前代码是"零交叉"门禁，故退回 3 标签。

## #80 boost VOUT：候选 y 缺行间带，且上下两侧都被挡

VOUT 三脚：D1.K `(870,490)` 左出（逃逸列 850）、R_FB1.1 `(450,325)` 左出（列 430）、
C_OUT.1 `(830,325)` 左出（列 810）。

- **候选 y 只生成在 [yLo,yHi] 外侧**（`yLo=325, yHi=490`，按 ±20k 取点），
  行间 345..485 根本没有候选；且 `bxLo/bxHi` 也只向外扩。
- **上方（y≤305）**：`trunkBlocked` 拒绝。D1.K 的 pin.x=870 与 C_OUT.2(GND) 的 pin.x=870 同列；
  实际竖向列 x=850 又正好穿过 C_OUT 本体框（x 839.5..860.5，y 316.5..333.5）。
- **下方（y≥510）**：`trunkBlocked` 拒绝。R_FB1.1 的 pin.x=450 与 U1 左缘 NC/IN/EN
  （y=480/490/500）同列；实际列 x=430 会撞 U1 左缘逃逸脚，还压到 VIN 总线的 x=430 竖线/ y=520 干线。
- 结论：当前候选集合里 VOUT 没有任何可用干线高度。

## 试验一：只补行间候选 y（仍然零交叉）

在 `busRoute` 里补 `yLo+STUB..yHi-STUB` 候选后：

- boost VOUT 可在 y=365 成树（9 段，整树 1 个 Power 符号），但它的竖线 x=850(365..490)
  与 SW 现有干线 y=460(x=550..930) 严格交叉 → SW 随后被零交叉门禁拒掉，退化成 3 个 SW 标签；
  结果只是把"VIN+SW"换成"VIN+VOUT"，`busNets` 仍为 2。
- buck FB 仍不成树（上方仍 `trunkBlocked`，下方仍被 SW 干线 + U1 相邻脚卡死）。

## 试验二：总线回退允许严格十字（仅总线候选，仍禁止搭接/共线/压脚/穿框）

原型：`tmp/sch_bus_diag/router_fallback.js`（零交叉候选优先；没有才放开严格十字并补行间候选；
`segMeet=2` 搭接、共线、压引脚/符号/元件框、越界仍严格拒绝）。离线结果：

| 板 | 原版 | 回退版原型 | 新增交叉 |
|---|---|---|---|
| buck8 | VOUT 9 + SW 12，FB 3 标签 | VOUT 9 + SW 12 + **FB 9**（30 段），busNets 3 | 2 处：FB 竖线 x720/x830 穿 SW 干线 y450；BST 失去 2 脚直连（退 2 标签） |
| boost7 | VIN 10 + SW 9，VOUT 3 符号 | VIN 10 + **VOUT 9** + SW 9（28 段），busNets 3，flags 8→6 | 1 处：VOUT 竖线 x850 穿 SW 干线 y460 |
| uart4 | 无总线，direct 3 | **完全一致**（无总线，direct 3） | 0 |

原型 lint：只有 `wire_cross`（buck 2、boost 1），其余 `flag/label over comp/flag/pin` 都是 0。

## 试验三：boost 零交叉 3 总线方案（需改摆向 + 布线候选）

把 boost 的 D1 旋转 180°（K 右/A 左，符合升压 SW→D1→VOUT 左到右的信号流向）后，
VOUT 的 D1 列变为 x=930，位于 SW 干线右端（x=850）之外；再给 `busRoute` 补行间候选时，
VOUT 在 y=365 成树且不碰 SW/VIN：

- VIN 10 + VOUT 9 + SW 9 = 28 段，busNets 3，**0 交叉**，lint 全 0。
- 代价：需要摆位层对升压 D1 单独旋转（当前只有连接器/功率芯片有自动旋转）；
  buck 用 720 种上下行顺序组合穷举，仍未找到零交叉的 FB+SW+VOUT 三树布局。

## 建议（待用户拍板，再改源码/真机复验）

1. **推荐**：`busRoute` 加"零交叉优先、允许严格十字的回退"（加行间 y 候选）。buck 得到 FB 树
   （2 处交叉）、boost 得到 VOUT 树（1 处交叉），三块板引脚/电气不变；需同步更新总线单测与
   G50/G51 说明（"零交叉"改为"零搭接/零压脚，严格十字仅在回退时允许并计数"），并真机复验。
2. **只做 boost 零交叉**：加行间候选 + boost D1 180°，boost 三总线零交叉；buck FB 维持 3 标签。
3. 保持现状，记录为结构限制（不改代码）。

## 已处置（2026-12-20 19:34）

用户拍板方案 1+2 一起改：`router.js` 补行间候选 + 严格零交叉优先/严格十字回退，
`backends.py` 新增 `_diode_rot`（升压整流二极管 A=SW、K=VOUT 转 180°）。
真机复验：buck `busNets=3`（FB 9+SW 12+VOUT 9，4 处严格十字、0 搭接）、
boost `busNets=3`（VIN 10+VOUT 9+SW 9，0 交叉）、uart 零回归。
详见 `docs/2026-12-20_1934_busRoute成树_行间候选与十字回退_升压D1旋转.md`、验收表 G52。

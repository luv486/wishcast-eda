"""设计规划与选型：DesignSpec -> 任务 DAG + BOM。

选型采用"规则 + 约束推导"：电压、电流、压差、散热都会影响器件选择，
所有选择都记录理由（reason），便于评审复现判断依据。
"""
from __future__ import annotations

import math
from typing import Any

from . import lcsc
from .spec import DesignSpec

# 常用件价格（人民币，参考嘉立创商城小批量单价，用于成本估算）
PRICE = {
    "NE555": 0.85,
    "TP4056": 0.62,
    "MT3608": 0.75,
    "MP1584EN": 1.35,
    "AMS1117-3.3": 0.35,
    "STM32F103C8T6": 5.60,
    "SHT30": 6.20,
    "SSD1306-0.96": 7.80,
    "TYPE-C-16P": 0.45,
    "SS34": 0.18,
    "LED-0805": 0.05,
    "R-0402": 0.01,
    "C-0402": 0.02,
    "L-22uH": 0.35,
    "L-10uH": 0.30,
    "JST-2P": 0.25,
    "CH340C": 1.10,
    "HDR-4P": 0.08,
}

E24 = [1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0,
       3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1]


def e24_nearest(value: float) -> float:
    """把任意阻值/容值吸附到最近的 E24 档位（数量级保持）。"""
    if value <= 0:
        return value
    decade = 10 ** math.floor(math.log10(value))
    norm = value / decade
    best = min(E24, key=lambda x: abs(x - norm))
    return best * decade


def _fmt_res_value(v: float) -> str:
    """欧姆值 -> BOM 串（75000 -> 75k，8200 -> 8.2k，470 -> 470）。"""
    if v >= 1e6:
        return f"{v / 1e6:g}M"
    if v >= 1e3:
        return f"{v / 1e3:g}k"
    return f"{v:g}"


# E24 电阻候选：10Ω ~ 910kΩ
_E24_RES_VALUES = [round(b * (10 ** k), 6) for k in (1, 2, 3, 4, 5) for b in E24]


def divider_pair(vout: float, vfb: float, r2_max: float = 40_000.0,
                 r2_min: float = 1_000.0, r1_min: float = 10_000.0,
                 r1_max: float = 1_000_000.0) -> tuple[float, float, float]:
    """按目标输出电压选 E24 反馈分压 (R1 上、R2 下、实际输出)，而不是只把 R2 吸附 E24。

    旧做法固定 R1=100k、把理想 R2 吸附到最近 E24：3.3V 用 MP1584（Vref=0.8V）时
    理想 R2 = 100k/(3.3/0.8-1) = 32.0k，E24 最近档是 33k -> 实际 3.224V，偏低 2.3%。
    改为一对一对在 E24 里搜误差最小：75k/24k 正好 3.300V（2026-12-29 仿真核对时发现）。

    r2_max=40k 来自 MP1584 数据手册「Setting the Output Voltage」：FB 脚外有约 20µA
    电流，R2 需小于 40kΩ。对 0.6V 基准的 MT3608 取同一上限更保守。
    返回 (r1, r2, vout_calc)。
    """
    best: tuple[tuple[float, float], float, float, float] | None = None
    for r2 in _E24_RES_VALUES:
        if r2 < r2_min or r2 > r2_max:
            continue
        for r1 in _E24_RES_VALUES:
            if r1 < r1_min or r1 > r1_max:
                continue
            vo = vfb * (1.0 + r1 / r2)
            err = abs(vo - vout)
            # 误差相同（如 110k/15k 与 220k/30k 都等于 5.000V）时取阻值大的那对：分压电流更小
            key = (round(err, 6), -r1)
            if best is None or key < best[0]:
                best = (key, r1, r2, vo)
    if best is None:
        raise ValueError(
            f"E24 组合里找不到满足 R2 ∈ [{r2_min:g},{r2_max:g}]、R1 ∈ [{r1_min:g},{r1_max:g}] 的分压对")
    return best[1], best[2], best[3]


def make_plan(spec: DesignSpec) -> list[dict[str, Any]]:
    """生成设计任务 DAG。"""
    steps = [
        {"id": "S1", "title": "需求结构化与约束确认", "depends_on": [], "output": "spec.json"},
        {"id": "S2", "title": "器件选型与 BOM 生成", "depends_on": ["S1"], "output": "bom.csv"},
        {"id": "S3", "title": "原理图生成（EDA 工程）", "depends_on": ["S2"], "output": "*.eprj3"},
        {"id": "S4", "title": "电气规则校验 ERC", "depends_on": ["S3"], "output": "checks.json"},
        {"id": "S5", "title": "PCB 布局布线", "depends_on": ["S4"], "output": "pcb"},
        {"id": "S6", "title": "可制造性检查 DFM", "depends_on": ["S5"], "output": "dfm.json"},
        {"id": "S7", "title": "制造文件导出（Gerber/BOM/坐标）", "depends_on": ["S6"], "output": "manufacturing/"},
        {"id": "S8", "title": "指标复验与验收表对齐", "depends_on": ["S7"], "output": "acceptance.md"},
    ]
    return steps


def _cap(value: str, rated_v: float, ref: str, rail_v: float, package: str = "0402") -> dict[str, Any]:
    """电容条目。rail_v 记录该电容实际承受的轨电压，用于耐压降额校验。"""
    return {"ref": ref, "value": value, "part": f"CAP {value}/{rated_v}V",
            "package": package, "qty": 1, "unit_price": PRICE["C-0402"],
            "kind": "capacitor", "rated_v": rated_v, "rail_v": rail_v}


def _in_cap(rail_in: float, ref: str = "C_IN") -> dict[str, Any]:
    """输入滤波电容：按 1.5 倍降额挑**表里真有**的件，而不是写死 25V。

    写死 25V 时，`24V 输入，5V/1A 降压输出` 这句 preflight 说 ready，到数据层校验
    却因「C_IN=10uF/25V（轨压 24V）耐压不足」判 FAIL（2026-12-18 实测）。
    已核验的 1206 电容只有 25V / 35V 两档；24V 轨按 1.5 倍需 36V，只能换 50V
    贴片电解（C51139772）—— 它本来就在高耐压替身表里，只是选型没去问。
    """
    need = rail_in * 1.5
    if need <= 25.0:
        c = _cap("10uF", 25.0, ref, rail_in, package="1206")
        c["reason"] = "输入滤波；1206 的 100uF 只有 6.3/10V，改用 10uF/25V 标准件满足降额"
    elif need <= 35.0:
        c = _cap("10uF", 35.0, ref, rail_in, package="1206")
        c["reason"] = (f"输入 {rail_in:g}V 轨按 1.5 倍降额需 ≥{need:g}V；"
                       "10uF/1206 换 35V 高耐压件")
    else:
        c = _cap("100uF", 50.0, ref, rail_in, package="SMD,D6.3xL7.7mm")
        c["reason"] = (f"输入 {rail_in:g}V 轨按 1.5 倍降额需 ≥{need:g}V；"
                       "10uF/1206 最高只有 35V，改用 100uF/50V 贴片电解")
    return c


def _res(value: str, ref: str, purpose: str) -> dict[str, Any]:
    return {"ref": ref, "value": value, "part": f"RES {value}", "package": "0402",
            "qty": 1, "unit_price": PRICE["R-0402"], "kind": "resistor", "purpose": purpose}


def build_bom(spec: DesignSpec) -> list[dict[str, Any]]:
    """按功能与电源约束生成 BOM，每项带选型理由。"""
    bom: list[dict[str, Any]] = []
    fns = set(spec.functions)
    vin = spec.power.input_voltage_v or 5.0
    vout = spec.power.output_voltage_v
    iout = spec.power.output_current_a
    rail_in = vin
    rail_out = vout or 3.3

    if "typec" in spec.interfaces or spec.power.charging or spec.power.source == "usb_c":
        bom.append({"ref": "J1", "value": "TYPE-C-16P", "part": "Type-C 母座 16Pin 卧贴",
                    "package": "SMD", "qty": 1, "unit_price": PRICE["TYPE-C-16P"],
                    "kind": "connector", "reason": "USB-C 供电/充电接口"})
        # USB-C 作为受电端必须在 CC1/CC2 各接 5.1k 下拉
        bom += [_res("5.1k", "R_CC1", "Type-C CC 下拉（受电端标识）"),
                _res("5.1k", "R_CC2", "Type-C CC 下拉（受电端标识）")]

    # ---- 555 呼吸灯 ----
    if "timer_555" in fns:
        target_s = (spec.period_ms or 2000.0) / 1000.0
        c1_uf = 10.0
        # T = 1.44 * (R1 + 2*R2) * C
        need_r = target_s / (1.44 * c1_uf * 1e-6)
        r1 = 10_000.0
        r2_raw = (need_r - r1) / 2
        r2 = e24_nearest(r2_raw)
        bom.append({"ref": "U1", "value": "NE555", "part": "NE555 定时器",
                    "package": "SOIC-8", "qty": 1, "unit_price": PRICE["NE555"],
                    "kind": "ic", "reason": f"无 MCU 的呼吸灯振荡源，目标周期 {target_s:.2f}s"})
        bom.append({"ref": "C1", "value": "10uF", "part": "CAP 10uF/16V",
                    "package": "0805", "qty": 1, "unit_price": 0.05,
                    "kind": "capacitor", "rated_v": 16.0,
                    "reason": "定时电容，决定呼吸周期"})
        bom += [_res(f"{r1/1000:g}k", "R1", "定时电阻 R1"),
                _res(f"{r2/1000:g}k", "R2", "定时电阻 R2（按目标周期反算并吸附 E24）")]
        vf = 2.0
        vcc = 5.0 if spec.power.source == "usb_c" else (vin or 3.7)
        i_led = 0.008
        r_led = e24_nearest((vcc - vf) / i_led)
        bom.append({"ref": "D1", "value": "LED-RED", "part": "红色 LED 0805",
                    "package": "0805", "qty": 1, "unit_price": PRICE["LED-0805"],
                    "kind": "led", "reason": "呼吸指示"})
        bom += [_res(f"{r_led:g}", "R3", f"LED 限流，目标 {i_led*1000:.0f}mA")]
        bom.append(_cap("100nF", 16.0, "C2", 5.0))
        # 10uF 在 0402 里耐压普遍只有 6.3~10V，5V 轨要 16V 降额就得升到 0805（基础库有 25V）
        bom.append(_cap("10uF", 16.0, "C3", 5.0, package="0805"))
        bom[-1]["reason"] = "电源去耦"

    # ---- USB 转串口（CH340C）----
    # 引脚/编号均为器件库实测：CH340C=C84681（SOP-16，引脚名 GND/TXD/RXD/V3/
    # D+/D-/NC./OUT#/CTS#…RTS#/R232/VCC），排针=C2887121（1*4P 2.54mm）。
    if "usb_uart" in fns:
        bom.append({"ref": "U1", "value": "CH340C", "part": "CH340C USB 转串口",
                    "package": "SOP-16", "qty": 1, "unit_price": PRICE["CH340C"],
                    "kind": "ic", "reason": "USB 转 UART，内置时钟无需外部晶振"})
        bom.append(_cap("100nF", 16.0, "C_VCC", 5.0))
        bom[-1]["reason"] = "VCC 电源去耦"
        bom.append(_cap("100nF", 16.0, "C_V3", 3.3))
        bom[-1]["reason"] = "V3 内部 3.3V LDO 输出稳压（5V 供电时必接）"
        bom.append({"ref": "J2", "value": "HDR-4P", "part": "单排直插排针 1*4P 2.54mm",
                    "package": "THT", "qty": 1, "unit_price": PRICE["HDR-4P"],
                    "kind": "connector", "reason": "串口引出：5V/TXD/RXD/GND"})

    # ---- 锂电池充电 ----
    if spec.power.battery and spec.power.charging:
        bom.append({"ref": "U2", "value": "TP4056", "part": "TP4056 线性锂电充电管理",
                    "package": "SOP-8", "qty": 1, "unit_price": PRICE["TP4056"],
                    "kind": "ic", "reason": "单节锂电恒流恒压充电，带 C/10 截止"})
        bom += [_res("1.2k", "R_PROG", "充电电流设定（约 1A）"),
                _cap("10uF", 16.0, "C4", 5.0, package="0805")]
        bom.append({"ref": "BT1", "value": "JST-2P", "part": "JST 2Pin 电池座",
                    "package": "THT", "qty": 1, "unit_price": PRICE["JST-2P"],
                    "kind": "connector", "reason": "单节锂电池接入"})

    # ---- 升压 ----
    if "boost" in fns:
        bom.append({"ref": "U1", "value": "MT3608", "part": "MT3608 升压转换器",
                    "package": "SOT23-6", "qty": 1, "unit_price": PRICE["MT3608"],
                    "kind": "ic", "reason": "小功率升压，支持 2A 开关电流"})
        bom.append({"ref": "L1", "value": "22uH", "part": "功率电感 22uH",
                    "package": "CD54", "qty": 1, "unit_price": PRICE["L-22uH"],
                    "kind": "inductor", "reason": "升压储能电感"})
        bom.append({"ref": "D1", "value": "SS34", "part": "肖特基 SS34",
                    "package": "SMA", "qty": 1, "unit_price": PRICE["SS34"],
                    "kind": "diode", "reason": "升压整流，低正向压降"})
        r1, r2, vset = divider_pair(vout or 12.0, 0.6)
        _why = f"E24 配对选值，Vout 设定 {vset:.3f}V"
        bom += [_res(_fmt_res_value(r1), "R_FB1", f"反馈上分压（{_why}）"),
                _res(_fmt_res_value(r2), "R_FB2", f"反馈下分压（{_why}）")]
        # 1206 封装的 100uF MLCC 在库里只有 6.3V/10V，12V 轨过不了 2 倍降额。
        # 实测有 10uF/25V 与 22uF/25V 的 1206 标准件（C3839999 / C2835562），
        # 用它们替代，既不降额失守，也不用来源不明的 C99 扩展编号。
        bom.append(_in_cap(rail_in))
        # 输出滤波：25V 只够 16.6V 以下的输出轨，更高换 35V 高耐压件（22uF/1206）。
        out_v = 25.0 if rail_out * 1.5 <= 25.0 else 35.0
        bom.append(_cap("22uF", out_v, "C_OUT", rail_out, package="1206"))
        bom[-1]["reason"] = f"输出滤波，{rail_out:g}V 轨按 1.5 倍降额选 {out_v:g}V"

    # ---- 降压 ----
    if "buck" in fns:
        need_drop = (vin or 12.0) - (vout or 3.3)
        power_loss_ldo = need_drop * (iout or 0.3)
        use_ldo = need_drop < 1.5 and power_loss_ldo < 0.6
        if use_ldo:
            bom.append({"ref": "U1", "value": "AMS1117-3.3", "part": "AMS1117-3.3 LDO",
                        "package": "SOT-223", "qty": 1, "unit_price": PRICE["AMS1117-3.3"],
                        "kind": "ic",
                        "reason": f"压差仅 {need_drop:.1f}V，LDO 足够且更便宜"})
            # 0805 的 10uF/22uF 表内件实际都是 25V（CL21A106KAYNNNE / CC0805X5R25V226MN），
            # 以前这里写 16V/10V 是两个旧标签：校验按标签算，比真实件更严也更假。
            bom.append(_cap("10uF", 25.0, "C_IN", rail_in, package="0805"))
            bom.append(_cap("22uF", 25.0, "C_OUT", rail_out, package="0805"))
            bom[-1]["value"] = "22uF"
            bom[-1]["part"] = "CAP 22uF/25V"
        else:
            bom.append({"ref": "U1", "value": "MP1584EN", "part": "MP1584EN 同步降压",
                        "package": "SOIC-8", "qty": 1, "unit_price": PRICE["MP1584EN"],
                        "kind": "ic",
                        "reason": (f"压差 {need_drop:.1f}V、LDO 线性损耗 {power_loss_ldo:.1f}W 过大，"
                                   "改用开关降压")})
            bom.append({"ref": "L1", "value": "10uH", "part": "功率电感 10uH",
                        "package": "CD54", "qty": 1, "unit_price": PRICE["L-10uH"],
                        "kind": "inductor", "reason": "降压储能电感"})
            bom.append({"ref": "D1", "value": "SS34", "part": "肖特基 SS34",
                        "package": "SMA", "qty": 1, "unit_price": PRICE["SS34"],
                        "kind": "diode", "reason": "续流二极管"})
            r1, r2, vset = divider_pair(vout or 3.3, 0.8)
            _why = f"E24 配对选值，Vout 设定 {vset:.3f}V"
            bom += [_res(_fmt_res_value(r1), "R_FB1", f"反馈上分压（{_why}）"),
                    _res(_fmt_res_value(r2), "R_FB2", f"反馈下分压（{_why}）")]
            # 输入滤波按 1.5 倍降额选实际耐压（12V 轨 25V 件，24V 轨换 50V 电解）。
            bom.append(_in_cap(rail_in))
            bom.append(_cap("22uF", 25.0, "C_OUT", rail_out, package="0805"))
            # 自举电容与 COMP 补偿网络是 MP1584 的必接项：缺 BST 电容上管驱动不了，
            # 缺 COMP 补偿环路不稳。两者都跨在非电源轨上，接线规则里要单独给网络名。
            # 自举电容跨在 VIN 上，按 1.5 倍降额选耐压：12V 轨要 50V 件（0402/100nF 基础库只有 16V）
            bst_v = 16.0 if vin * 1.5 <= 16.0 else 50.0
            bom.append(_cap("100nF", bst_v, "C_BST", vin))
            bom[-1]["reason"] = "自举电容，跨接 BST-SW，驱动内部上管"
            bom.append(_res("10k", "R_COMP", "COMP 补偿电阻"))
            bom.append(_cap("10nF", 16.0, "C_COMP", 5.0))
            bom[-1]["reason"] = "COMP 补偿电容，与 R_COMP 串联到地"
            # 开关频率不是悬空就能「默认」的：手册 «Programmable Oscillator» 写明频率由
            # FREQ 到地电阻设定 R(kΩ)=180000/f_s(kHz)^1.1（100k -> ≈900kHz），没定义悬空值。
            # 2026-12-29 仿真核对发现板上 FREQ 脚悬空、BOM 无 R_FREQ，频点不确定，补上这颗。
            bom.append(_res("100k", "R_FREQ", "开关频率设定：FREQ 到地，100k ≈ 900 kHz（手册 R=180000/f^1.1）"))

    # ---- 主控 / 显示 / 传感器 ----
    if "mcu" in fns:
        bom.append({"ref": "U3", "value": "STM32F103C8T6", "part": "STM32F103C8T6",
                    "package": "LQFP-48", "qty": 1, "unit_price": PRICE["STM32F103C8T6"],
                    "kind": "ic", "reason": "需要 I2C 主控驱动外设"})
        for _r in ("C_MCU1", "C_MCU2"):
            _c = _cap("100nF", 10.0, _r, 3.3)
            # 声明这颗电容服务谁：PCB 阶段据此把它挪到 U3 电源脚 2mm 内。
            # 不声明的话 3V3 上同时挂着 MCU 和传感器，PCB 侧无法判断该贴哪个，
            # 只能不挪（2026-12-10 实测：不声明时 6 颗电容 0 颗能配对）。
            _c["for"] = "U3"
            bom.append(_c)
    if "display_oled" in fns:
        bom.append({"ref": "DS1", "value": "SSD1306-0.96", "part": "0.96 寸 OLED I2C",
                    "package": "MODULE", "qty": 1, "unit_price": PRICE["SSD1306-0.96"],
                    "kind": "module", "reason": "本地数据显示"})
    if "sensor_temp_humidity" in fns:
        bom.append({"ref": "U4", "value": "SHT30", "part": "SHT30 温湿度传感器",
                    "package": "DFN-8", "qty": 1, "unit_price": PRICE["SHT30"],
                    "kind": "ic", "reason": "I2C 数字温湿度，精度 ±2%RH"})
    if "bus_i2c" in fns:
        bom += [_res("4.7k", "R_PU1", "I2C SDA 上拉"),
                _res("4.7k", "R_PU2", "I2C SCL 上拉")]

    # 去耦兜底：任何有源板都至少一颗
    if not any(b["kind"] == "capacitor" for b in bom):
        bom.append(_cap("100nF", 16.0, "C1", max(rail_in, rail_out)))

    for i, item in enumerate(bom, start=1):
        item.setdefault("idx", i)
        item.setdefault("reason", "")

    # 成本约束：写了预算上限的，先按「已验证的同规格便宜替身」试降级，再算最终价。
    # 必须排在 annotate 之前：降级会换封装（10uF/0805 → 0402），立创编号与耐压要跟着重查。
    limit = (spec.constraints or {}).get("max_cost_cny")
    if limit is not None:
        max_rail = max([v for v in (vin, vout) if v] or [5.0])
        apply_budget(bom, float(limit), max_rail=max_rail)

    # 立创编号定位：选型定完再统一解析，保证每行都带可精确取件的信息
    lcsc.annotate(bom)
    return bom


def bom_total_cost(bom: list[dict[str, Any]]) -> float:
    return round(sum(b["unit_price"] * b["qty"] for b in bom), 3)


# ---------------------------------------------------------------- 成本约束（预算降级）
# 官方挑战目标「成本与结构约束」里的成本一半：一句话写了预算时，选型不能装作没看见。
# 做法：① build_bom 末尾 apply_budget() 超预算就按替身表逐项降级、把省的逐行记进 BOM；
#       ② verify.R10 用 budget_plan() 落结论（达标/仍超多少），不靠"BOM 估算"一句话糊过去。
# 替身表的形态照 lcsc.CAP_LCSC_HV（同需求的替代件表），但只收**电气等价**的被动件降配：
# 换 IC 要同步改网表规则（backends._net_rules）、符号引脚与封装，那不属于成本层能决定的，
# 所以不在这里编造便宜芯片——编一个接不上的替身，省下来的钱还不够返修。
COST_DOWNGRADES: list[dict[str, Any]] = [
    {
        "id": "cap_10uF_0805_to_0402",
        "kind": "capacitor", "value": "10uF", "package": "0805",
        "rail_max_v": 6.0,
        "to": {"package": "0402", "part": "CAP 10uF/10V", "rated_v": 10.0,
               "unit_price": 0.01, "lcsc": "C962143"},
        "why": ("10uF/0805 在 ≤6V 轨上可换 10uF/0402 10V（C962143，基础库小封装）："
                "仍满足 1.5 倍降额，小封装更便宜"),
    },
]


def _pkg_key(pkg: Any) -> str:
    return str(pkg or "").strip().upper().replace(" ", "")


def _downgrade_applies(item: dict[str, Any], alt: dict[str, Any],
                       max_rail: float | None) -> bool:
    """替身是否适用于这一行：同 kind/value/封装、没被外部锁定、确实更便宜、耐压倒额仍够。"""
    if item.get("_locked"):
        return False
    if item.get("kind") != alt.get("kind") or str(item.get("value")) != str(alt.get("value")):
        return False
    if _pkg_key(item.get("package")) != _pkg_key(alt.get("package")):
        return False
    to = alt.get("to") or {}
    old_price = float(item.get("unit_price") or 0)
    new_price = float(to.get("unit_price") or 0)
    if old_price - new_price <= 1e-9:
        return False
    rail = item.get("rail_v")
    if rail is None:
        rail = max_rail
    if rail is None:
        return False
    rail = float(rail)
    if rail > float(alt.get("rail_max_v") or 0) + 1e-9:
        return False
    rated = to.get("rated_v")
    if rated is not None and float(rated) + 1e-9 < 1.5 * rail:
        return False
    return True


def apply_budget(bom: list[dict[str, Any]], limit: float, max_rail: float | None = None) -> dict[str, Any]:
    """超预算时按 COST_DOWNGRADES 降级（每行最多降一次、挑省钱最多的），就地改 BOM。

    返回 budget_plan() 结果；预算没超时一行都不动。找不到可换的件就停，
    差额如实留给 R10 —— 不静默放行，也不拿不存在的便宜件凑数。
    """
    for _ in range(len(bom) * max(1, len(COST_DOWNGRADES)) + 1):
        if bom_total_cost(bom) <= float(limit) + 1e-9:
            break
        best: tuple[float, dict[str, Any], dict[str, Any]] | None = None
        for item in bom:
            if item.get("cost_swap"):
                continue
            for alt in COST_DOWNGRADES:
                if not _downgrade_applies(item, alt, max_rail):
                    continue
                save = float(item.get("unit_price") or 0) - float(alt["to"].get("unit_price") or 0)
                if best is None or save > best[0] + 1e-9:
                    best = (save, item, alt)
        if best is None:
            break
        save, item, alt = best
        to = alt["to"]
        old_desc = f"{item.get('value')}/{item.get('package')}"
        new_desc = f"{to.get('value') or item.get('value')}/{to.get('package')}"
        old_price = float(item.get("unit_price") or 0)
        for k in ("value", "part", "package", "rated_v", "unit_price", "lcsc"):
            if k in to:
                item[k] = to[k]
        if "lcsc" in to:
            item["lcsc_via"] = "table"
            item["lcsc_note"] = f"预算降级为 {new_desc}（{to['lcsc']}）"
        item["cost_swap"] = {
            "id": alt["id"], "from": old_desc, "to": new_desc,
            "price_before": old_price, "price_after": float(to.get("unit_price") or 0),
            "save_cny": round(save, 4), "why": alt.get("why", ""),
        }
        item["reason"] = (str(item.get("reason") or "").rstrip("；") +
                          f"；预算降级 {old_desc}→{new_desc}（省 ¥{save:.2f}）").strip("；")
    return budget_plan(bom, limit)


def budget_plan(bom: list[dict[str, Any]], limit: float | None) -> dict[str, Any] | None:
    """从 BOM 上的降级标记还原预算结算：限价 / 原价 / 现价 / 省了多少 / 是否达标 / 还差多少。

    纯函数，不改 BOM。没写预算时返回 None——那是没有约束，不是"预算 0 元且达标"。
    """
    if limit is None:
        return None
    limit = float(limit)
    after = bom_total_cost(bom)
    swaps = [dict(b["cost_swap"], ref=b.get("ref")) for b in bom if b.get("cost_swap")]
    saved = round(sum(float(s.get("save_cny") or 0) for s in swaps), 2)
    before = round(after + saved, 2)
    within = after <= limit + 1e-9
    shortfall = 0.0 if within else round(after - limit, 2)
    if within:
        note = (f"预算 ¥{limit:g}：BOM ¥{after:.2f}"
                + (f"（已降级 {len(swaps)} 项省 ¥{saved:.2f}，原 ¥{before:.2f}）" if swaps else "")
                + "，在预算内")
    else:
        note = (f"预算 ¥{limit:g}："
                + (f"降级 {len(swaps)} 项省 ¥{saved:.2f} 后" if swaps else "")
                + f"BOM ¥{after:.2f} 仍超 ¥{shortfall:.2f}（无更多已验证的同规格便宜件）")
    return {"limit_cny": limit, "before_cny": before, "after_cny": after,
            "saved_cny": saved, "within": within, "shortfall_cny": shortfall,
            "swaps": swaps, "note": note}

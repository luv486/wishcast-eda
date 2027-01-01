"""设计规则校验：BOM + 约束 -> 可解释的检查报告。

每条规则都输出证据（算出来的数值），评审可逐项复核，
对应赛事要求的"可核验结果"。
"""
from __future__ import annotations

import re
from typing import Any

from .design import bom_total_cost, budget_plan
from .spec import DesignSpec


def _parse_cap(value: str) -> float | None:
    """'10uF' -> 10e-6 F"""
    m = re.match(r"([\d.]+)\s*(p|n|u|m)?[fF]", value)
    if not m:
        return None
    num = float(m.group(1))
    unit = (m.group(2) or "").lower()
    scale = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1.0}[unit]
    return num * scale


def _parse_res(value: str) -> float | None:
    """'5.1k' -> 5100, '300' -> 300"""
    m = re.match(r"([\d.]+)\s*([kKmM]?)", value)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2).lower()
    return num * {"": 1, "k": 1e3, "m": 1e6}[unit]


def _find(bom: list[dict[str, Any]], **kw) -> list[dict[str, Any]]:
    out = []
    for b in bom:
        if all(b.get(k) == v for k, v in kw.items()):
            out.append(b)
    return out


def run_checks(spec: DesignSpec, bom: list[dict[str, Any]]) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def add(rule: str, level: str, passed: bool, detail: str, evidence: Any = None):
        checks.append({"rule": rule, "level": level, "passed": passed,
                       "detail": detail, "evidence": evidence})

    vin = spec.power.input_voltage_v
    vout = spec.power.output_voltage_v
    iout = spec.power.output_current_a
    rails = [v for v in (vin, vout) if v] or [5.0]
    max_rail = max(rails)

    # R01 输入电压范围
    if vin is None:
        add("R01_输入电压", "warn", False, "未从需求中识别到输入电压，已按默认值处理")
    else:
        ok = 3.0 <= vin <= 24.0
        add("R01_输入电压", "error", ok,
            f"输入 {vin}V 在 3–24V 常规范围" if ok else f"输入 {vin}V 超出 3–24V，需隔离或特殊器件",
            {"vin": vin})

    # R02 电容耐压降额（≥1.5×最高轨压）
    caps = [b for b in bom if b.get("kind") == "capacitor"]
    bad = []
    for c in caps:
        rated = c.get("rated_v")
        if rated is None:
            continue
        rail = c.get("rail_v", max_rail)
        if rated < 1.5 * rail:
            bad.append(f"{c['ref']}={c['value']}/{rated}V（轨压 {rail}V）")
    add("R02_电容降额", "error", not bad,
        "所有电容耐压 ≥ 1.5×最高轨压" if not bad else f"耐压不足：{', '.join(bad)}",
        {"max_rail_v": max_rail, "cap_count": len(caps)})

    # R03 555 定时周期
    if "timer_555" in spec.functions:
        r1 = _find(bom, purpose="定时电阻 R1")
        r2 = _find(bom, purpose="定时电阻 R2（按目标周期反算并吸附 E24）")
        c1 = _find(bom, ref="C1")
        if r1 and r2 and c1:
            r1v = _parse_res(r1[0]["value"]) or 0
            r2v = _parse_res(r2[0]["value"]) or 0
            c1v = _parse_cap(c1[0]["value"]) or 0
            t = 1.44 * (r1v + 2 * r2v) * c1v
            target = (spec.period_ms or 2000) / 1000.0
            err = abs(t - target) / target
            ok = err <= 0.15
            add("R03_定时周期", "error", ok,
                f"计算周期 {t:.3f}s / 目标 {target:.3f}s，偏差 {err*100:.1f}%"
                + ("" if ok else "，超出 15% 容差"),
                {"t_calc_s": round(t, 4), "t_target_s": target,
                 "R1": r1v, "R2": r2v, "C1": c1v})

    # R04 LED 限流电流
    led_r = _find(bom, purpose="LED 限流，目标 8mA")
    led = _find(bom, kind="led")
    if led and led_r:
        rv = _parse_res(led_r[0]["value"]) or 0
        vcc = 5.0 if spec.power.source == "usb_c" else (vin or 3.7)
        i_ma = (vcc - 2.0) / rv * 1000 if rv else 0
        ok = 1.0 <= i_ma <= 20.0
        add("R04_LED限流", "error", ok,
            f"LED 电流 {i_ma:.2f}mA（限流电阻 {led_r[0]['value']}）" + ("" if ok else "，超出 1–20mA 安全区"),
            {"i_ma": round(i_ma, 3), "r": rv})

    # R05 Type-C CC 下拉（凡 USB-C 供电的板都算：接口写了 typec、要充电、
    # 或 parser 判定 source=usb_c——CH340 串口板没写"Type-C"三个字也是受电端）
    if "typec" in spec.interfaces or spec.power.charging or spec.power.source == "usb_c":
        cc = [b for b in bom if b.get("purpose", "").startswith("Type-C CC")]
        ok = len(cc) >= 2
        add("R05_TypeC_CC", "error", ok,
            f"CC1/CC2 共 {len(cc)} 个 5.1k 下拉（受电端各接一个）" if ok
            else "缺少 CC 下拉电阻，Type-C 电源不会输出",
            {"cc_resistors": [c["ref"] for c in cc]})

    # R06 锂电充电管理
    if spec.power.battery and spec.power.charging:
        has = bool([b for b in bom if b.get("value") == "TP4056"])
        add("R06_充电管理", "error", has,
            "已配置 TP4056 恒流恒压充电" if has else "锂电池充电缺少充电管理 IC",
            {"charger": "TP4056" if has else None})

    # R07 升压比
    if "boost" in spec.functions and vin and vout:
        ratio = vout / vin
        ok = ratio <= 12
        add("R07_升压比", "warn", ok,
            f"升压比 {ratio:.2f}×" + ("" if ok else "，超过 12× 效率与稳定性风险高"),
            {"ratio": round(ratio, 2)})

    # R08 LDO 压差与热耗
    ldo = [b for b in bom if b.get("value", "").startswith("AMS1117")]
    if ldo and vin and vout:
        drop = vin - vout
        loss = drop * (iout or 0.3)
        ok = drop >= 0.9 and loss <= 1.0
        add("R08_LDO压差/热耗", "error", ok,
            f"压差 {drop:.2f}V，线性损耗 {loss:.2f}W" + ("" if ok else "，压差或热耗超限，应改开关方案"),
            {"drop_v": round(drop, 2), "loss_w": round(loss, 2)})

    # R09 I2C 上拉
    if "bus_i2c" in spec.functions:
        pu = [b for b in bom if b.get("purpose", "").startswith("I2C")]
        add("R09_I2C上拉", "error", len(pu) >= 2,
            f"I2C 上拉 {len(pu)} 个 4.7k" if len(pu) >= 2 else "I2C 总线缺少上拉电阻",
            {"pullups": [p["ref"] for p in pu]})

    # R10 成本约束：没写预算 = 只报 BOM 估算；写了预算 = 拿 "预算结算" 判，
    # 超预算按 error 判失败（选型层已先按替身表降级过一轮，还超就是真超，不许静默放行）
    cost = bom_total_cost(bom)
    limit = spec.constraints.get("max_cost_cny")
    plan = budget_plan(bom, limit)
    if plan is None:
        add("R10_成本估算", "info", True, f"BOM 估算 ¥{cost:.2f}",
            {"cost_cny": cost, "limit_cny": None})
    else:
        add("R10_成本估算", "error" if not plan["within"] else "info", plan["within"],
            plan["note"],
            {"cost_cny": cost, "limit_cny": limit, "saved_cny": plan["saved_cny"],
             "shortfall_cny": plan["shortfall_cny"],
             "swaps": [s.get("ref") for s in plan["swaps"]]})

    # ---- R11 反馈分压的设定点：拿 BOM 里实际贴的 R_FB1/R_FB2 反算 Vout，与目标比 ----
    # 2026-12-29 仿真核对发现：固定 R1=100k、R2 吸附 E24 会给 3.3V 板配成 100k/33k ->
    # 实际 3.224V（偏低 2.3%）。选型已改成 E24 配对搜索（75k/24k → 3.300V），
    # 这条规则负责把"实际设定点"算出来并拦住以后再被改偏。
    _parts_u = " ".join(str(b.get("part") or "") + " " + str(b.get("value") or "")
                        for b in bom).upper()
    has_mp = "MP1584" in _parts_u
    has_mt = "MT3608" in _parts_u
    vref = 0.8 if has_mp else (0.6 if has_mt else None)
    rfb1 = _find(bom, ref="R_FB1")
    rfb2 = _find(bom, ref="R_FB2")
    r1v = _parse_res(rfb1[0]["value"]) if rfb1 else None
    r2v = _parse_res(rfb2[0]["value"]) if rfb2 else None
    if vref is not None and vout and r1v and r2v and r1v > 0 and r2v > 0:
        vset = vref * (1.0 + r1v / r2v)
        err = abs(vset - vout) / vout
        ok = err <= 0.02
        add("R11_输出设定点", "error", ok,
            f"分压 {rfb1[0]['value']}/{rfb2[0]['value']}（Vref {vref}V）设定 {vset:.3f}V，"
            f"目标 {vout}V，偏差 {err*100:.2f}%" + ("" if ok else "，超出 ±2%"),
            {"vset": round(vset, 4), "target": vout, "err_pct": round(err * 100, 2),
             "vref": vref, "r1": r1v, "r2": r2v})
        # R12 只在 MP1584 上判：手册要求 R2 < 40kΩ（吸收 FB 脚约 20µA 电流）
        if has_mp:
            ok_r2 = r2v <= 40_000.0
            add("R12_反馈下电阻上限", "warn", ok_r2,
                f"R_FB2={rfb2[0]['value']}（{r2v:g}Ω）" + ("≤ 40kΩ，符合手册" if ok_r2
                                                        else "，超过 MP1584 手册建议的 40kΩ"),
                {"r2": r2v, "limit": 40_000})

    # ---- R13 开关频率设定电阻（MP1584 FREQ 脚不能悬空）----
    if has_mp:
        rf = _find(bom, ref="R_FREQ")
        rfv = _parse_res(rf[0]["value"]) if rf else None
        if not rf:
            add("R13_开关频率设定", "error", False,
                "缺少 R_FREQ：MP1584 的 FREQ 脚悬空，开关频率没有定义（手册要求 FREQ 经电阻到地）",
                {"r_freq": None})
        elif not rfv or rfv <= 0:
            add("R13_开关频率设定", "error", False,
                f"R_FREQ 的值无法解析：{rf[0].get('value')!r}", {"r_freq": rf[0].get("value")})
        else:
            f_khz = (180000.0 / (rfv / 1000.0)) ** (1.0 / 1.1)
            ok = 100.0 <= f_khz <= 1500.0
            add("R13_开关频率设定", "error", ok,
                f"R_FREQ={rf[0]['value']} → fsw≈{f_khz:.0f}kHz（手册可编程范围 100k–1.5MHz）"
                + ("" if ok else "，超出范围"),
                {"r_freq": rfv, "fsw_khz": round(f_khz, 1)})

    errors = [c for c in checks if not c["passed"] and c["level"] == "error"]
    warns = [c for c in checks if not c["passed"] and c["level"] == "warn"]

    return {
        "checks": checks,
        "summary": {
            "total": len(checks),
            "passed": len([c for c in checks if c["passed"]]),
            "errors": len(errors),
            "warnings": len(warns),
            "verdict": "PASS" if not errors else "FAIL",
            "bom_cost_cny": cost,
        },
        # 预算结算（没写预算为 None）：checks.json / --json / 前端都读这一份，不另算
        "budget": plan,
    }

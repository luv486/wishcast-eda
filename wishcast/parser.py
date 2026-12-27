"""需求解析：自然语言 -> DesignSpec。

当前为规则解析器（零依赖、可离线、结果可解释）。
LLM 解析器后续以同一接口接入（见 backends/providers 设计），
两者输出同一 DesignSpec，下游无感知。
"""
from __future__ import annotations

import re

from .spec import DesignSpec, PowerSpec

# ---- 词表：功能 / 接口 ----
FUNCTION_WORDS: dict[str, list[str]] = {
    "timer_555": ["555", "定时器"],
    "breathing_led": ["呼吸灯", "呼吸"],
    "boost": ["升压", "boost"],
    "buck": ["降压", "稳压", "ldo", "buck", "step-down"],
    "usb_uart": ["usb转串口", "串口", "uart", "ch340", "ch341", "txd", "rxd"],
    "display_oled": ["oled", "显示屏", "屏幕"],
    "bus_i2c": ["i2c", "i²c"],
    "sensor_temp_humidity": ["温湿度", "传感器", "sensor"],
    "mcu": ["单片机", "mcu", "主控", "esp32", "stm32"],
    "motor_driver": ["电机", "马达", "motor"],
    "relay": ["继电器", "relay"],
}

INTERFACE_WORDS: dict[str, list[str]] = {
    "typec": ["type-c", "typec", "type c", "usb-c"],
    "usb_a": ["usb-a", "usb a"],
    "header": ["排针", "杜邦", "端子"],
}

_V_IN = re.compile(r"(\d+(?:\.\d+)?)\s*[vV]\s*(?:输入|供电|input|进)", re.I)
_V_OUT = re.compile(r"(\d+(?:\.\d+)?)\s*[vV]\s*(?:输出|out)", re.I)# "3.3V/500mA 稳压输出" 这类写法
# 正序字段写法：「输入电压 12V / 输入：5V / Vin=12V」「输出电压 3.3V / Vout=3.3V」。
# 旧正则只认「12V输入 / 3.3V输出」这种数字在前、关键词在后的写法；2026-12-28 多模型
# 实测里模型按字段名报值（「输入电压 12V，输出电压 3.3V，输出电流 500mA」）内容全对
# 却判缺参——这里补上反序写法，仅在原正则抓不到时兜底，不改变旧写法的解析结果。
_V_IN_FIELD = re.compile(r"(?:输入电压|输入|vin|供电电压|供电)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*[vV]", re.I)
_V_OUT_FIELD = re.compile(r"(?:输出电压|输出|vout)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*[vV]", re.I)
_V_SLASH = re.compile(r"(\d+(?:\.\d+)?)\s*[vV]\s*/\s*(\d+(?:\.\d+)?)\s*(?:ma|mA|A)", re.I)
_V_TRANS = re.compile(r"(\d+(?:\.\d+)?)\s*[vV]?\s*转\s*(\d+(?:\.\d+)?)\s*[vV]", re.I)
_V_ANY = re.compile(r"(\d+(?:\.\d+)?)\s*[vV]\b")
_I_OUT = re.compile(r"(\d+(?:\.\d+)?)\s*(?:a|A)(?![A-Za-z0-9])")
_I_MA = re.compile(r"(\d+(?:\.\d+)?)\s*(?:ma|mA|毫安)")
_PERIOD = re.compile(r"(\d+(?:\.\d+)?)\s*(秒|s\b|ms|毫秒)")

# 成本 / 结构约束（官方"挑战目标"里的两项）。
# 原来 constraints 被硬编码成 {"max_cost_cny": None, "layers": 2, "board_size_mm": None}，
# 字段在、能力不在。这里补解析，原则是**没说到就保持 None**：
# 臆造一个上限会让 R10 拿假上限判失败，比不支持更糟。
# 三个成本写法分开列，宁可漏抓也不要抓错数字（"5V"不是 5 块）。
_COST_UNIT = re.compile(
    r"(?:成本|价格|造价|预算|费用|BOM)[^\d\n¥￥]{0,8}?"
    r"(\d+(?:\.\d+)?)\s*(?:元|块钱|块|rmb|人民币)", re.I)
_COST_SYM = re.compile(r"[¥￥]\s*(\d+(?:\.\d+)?)")
_COST_CAP = re.compile(r"(\d+(?:\.\d+)?)\s*(?:元|块钱|块)\s*(?:以内|以下|之内|封顶|上限)", re.I)
# 尺寸必须带尺寸类关键词才认："30x25mm" 单看可能是别的参数。
_SIZE = re.compile(
    r"(?:尺寸|大小|板框|外形|板子|不超过|不大于|控制在|限制在)[^\d\n]{0,6}?"
    r"(\d+(?:\.\d+)?)\s*(?:mm|毫米)?\s*[x×*]\s*(\d+(?:\.\d+)?)\s*(?:mm|毫米)", re.I)


def _find_constraints(text: str) -> dict:
    """从需求里抽成本上限与板框上限；抽不到就是 None，不做默认值填充。"""
    cost = None
    for pat in (_COST_UNIT, _COST_SYM, _COST_CAP):
        m = pat.search(text)
        if m:
            try:
                v = float(m.group(1))
            except (TypeError, ValueError):
                continue
            if v > 0:
                cost = round(v, 2)
                break
    size = None
    m = _SIZE.search(text)
    if m:
        try:
            w, h = float(m.group(1)), float(m.group(2))
        except (TypeError, ValueError):
            w = h = 0.0
        if w > 0 and h > 0:
            # 排序存：布局可以把板子转 90°，判据按"长边配长边、短边配短边"更合理
            size = [round(max(w, h), 2), round(min(w, h), 2)]
    return {"max_cost_cny": cost, "board_size_mm": size}

# 通用词：只表达"要做个板子"这类意图，不携带电气信息。命中即从"未识别"里剔除。
_GENERIC_WORDS: tuple[str, ...] = (
    "电路", "原理图", "电路图", "板子", "板", "扩展坞", "拓展坞", "转接板", "模块",
    "设计", "生成", "做一个", "做", "画", "我要", "我想", "帮我", "请", "需要",
    "用来", "使用", "支持", "带有", "带", "要求", "希望", "可以", "能够", "功能",
    "产品", "项目", "东西", "设备", "方案", "东西", "通过", "实现",
    # 虚词与量词：只表达语气/数量，不携带电气信息
    "一块", "一块板", "一个", "两个", "要能", "能", "可以", "显示和", "和",
    "以及", "还有", "带个", "带一个", "加上", "外加", "另外",
    "引出", "引脚", "脚", "接口", "pin",
    "小", "的", "大", "点",
    # 显示类板子常写「OLED显示」：单独一个「显示」只是通用词，不该报「未识别」
    # （2026-12-28 扩题 20 道时 t1e 暴露：参数全对却因「显示」被判 needs_align）
    "显示",
    # 模型按字段填空时常见的占位词：不是功能也不是参数，别当未知词报
    "未指定", "未知", "待定",
    # 「OLED显示数据」里的「数据」只是通用宾语，不指向具体功能
    # （2026-12-28 Kimi k3 实测 t1e：参数全对，却因「数据」被判未识别）
    "数据",
    # 「I2C 接口连接温湿度传感器」里的「连接」只是接线动词
    "连接",
    # 「温湿度传感器采集数据」里的「采集」也是通用动词（传感器板语境）
    # （2026-12-28 Kimi k3 同题第 3 种译法；「做个数据采集板」仍认不出功能→unsupported）
    "采集",
    # 「555 定时呼吸灯」里的「定时」是定时器的简写（用户原话「555 定时器」）
    # （2026-12-28 方舟 Coze 实测 t1c：参数全对却因「定时」被判未识别→needs_align）
    "定时",
)

# 已知词（含所有词表条目 + 电源/接口常见说法）。用于判断"这句话里哪些片段没被认出来"。
_KNOWN_WORDS: frozenset[str] = frozenset(
    w.lower()
    for words in list(FUNCTION_WORDS.values()) + list(INTERFACE_WORDS.values())
    for w in words
) | frozenset(w.lower() for w in _GENERIC_WORDS) | {
    "输入", "输出", "供电", "电压", "电流", "电压", "电源", "充电", "电池",
    "锂电池", "锂电", "lipo", "18650", "聚合物电池", "type-c", "typec",
    "type c", "usb-c", "usb_a", "usb-a", "usb a", "排针", "杜邦", "端子",
    "周期", "秒", "毫秒", "ms", "呼吸周期", "稳压", "降压", "升压", "压差",
    # 直流/交流这类供电性质修饰词：只说明是 DC 还是 AC，不是没认出的功能（AC-DC 另算）
    "直流",
    # 拓扑的完整叫法（模型会写「buck 开关降压」）；只认整词，不把「开关」两字泛化，
    # 这样「做个开关电路」这类真没认出的说法仍会进 unknown_terms
    "开关降压", "开关升压",
    # 约束类说法：被 _find_constraints 认领，不该再算"未识别"
    "成本", "价格", "造价", "预算", "费用", "元", "块钱", "rmb", "人民币",
    "以内", "以下", "之内", "封顶", "上限", "不超过", "不大于", "控制在", "限制在",
    "尺寸", "大小", "板框", "外形", "mm", "毫米",
}

# 未识别片段的切分单元：中英混排按词切，中文按 2-4 字滑窗（中文没有空格分词）。
_SEG_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_+-]*|[\u4e00-\u9fff]{2,}")


def _find_terms(text: str, table: dict[str, list[str]]) -> list[str]:
    low = text.lower()
    hits = []
    for key, words in table.items():
        if any(w.lower() in low for w in words):
            hits.append(key)
    return hits


def _first_float(pattern: re.Pattern, text: str) -> float | None:
    m = pattern.search(text)
    return float(m.group(1)) if m else None


def _find_unknown(text: str) -> list[str]:
    """找出需求里"工具认不出来"的片段。

    做法：把已知词在原文上做**贪心最长匹配覆盖**（像分词器的正向最大匹配），
    标出哪些字符已被认领；剩下未被认领的连续片段就是未知。
    这样不会把"555呼吸灯板"切成"吸灯板"这种碎片——因为"呼吸灯"整体命中已知词，
    整段都被覆盖，只剩下真正认不出的部分。
    """
    low = text.lower()
    n = len(low)
    covered = [False] * n

    # 按长度降序贪心匹配，保证"呼吸灯"优先于"呼吸"、"type-c"优先于"type"
    words = sorted(_KNOWN_WORDS, key=len, reverse=True)
    for w in words:
        if not w:
            continue
        start = 0
        while True:
            i = low.find(w, start)
            if i < 0:
                break
            for k in range(i, min(i + len(w), n)):
                covered[k] = True
            start = i + len(w)

    # 收集未覆盖的连续片段
    found: list[str] = []
    seen: set[str] = set()
    i = 0
    while i < n:
        if covered[i]:
            i += 1
            continue
        j = i
        while j < n and not covered[j]:
            j += 1
        frag = text[i:j].strip()
        i = j
        if not frag:
            continue
        # 片段里可能混着数字/标点/单位（如 "5V"、"1A"、"、"），剥掉后剩余才是词
        for tok in _SEG_RE.findall(frag):
            t = tok.strip()
            if not t or t.lower() in _KNOWN_WORDS:
                continue
            if _is_numeric(t):
                continue
            # "30x25mm" 里的 "x25" 是尺寸乘号的连写，剥掉乘号后是纯数字，不算未知词
            if _is_numeric(t.lstrip("xX×*")):
                continue
            key = t.lower()
            if key not in seen:
                seen.add(key)
                found.append(t)
    return found


def _is_numeric(s: str) -> bool:
    """纯数字/带单位的片段（如 5V、1A、500mA）不算"认不出的功能词"。"""
    if re.fullmatch(r"[0-9.]+", s):
        return True
    # 单独的电压/电流单位符号（数字已被相邻片段切走时常见）
    return bool(re.fullmatch(r"(v|a|ma|μa|ua|mw|w|s|ms|k|Ω|ohm|%)+", s, re.I))


def _is_ascii(s: str) -> bool:
    return all(ord(c) < 128 for c in s)


def parse_wish(text: str) -> DesignSpec:
    """把一句话需求解析为 DesignSpec。"""
    text = (text or "").strip()
    if not text:
        raise ValueError("需求文本为空")

    functions = _find_terms(text, FUNCTION_WORDS)
    interfaces = _find_terms(text, INTERFACE_WORDS)

    power = PowerSpec()
    # 电压：优先 "X输入 / Y输出 / A转B"；抓不到再试正序字段写法「输入电压 X / 输出电压 Y」
    v_in = _first_float(_V_IN, text)
    if v_in is None:
        v_in = _first_float(_V_IN_FIELD, text)
    v_out = _first_float(_V_OUT, text)
    if v_out is None:
        v_out = _first_float(_V_OUT_FIELD, text)
    m_slash = _V_SLASH.search(text)
    if m_slash:
        v_out = float(m_slash.group(1))
    m = _V_TRANS.search(text)
    if m:
        v_in = float(m.group(1))
        v_out = float(m.group(2))
    if v_in is None and v_out is None:
        any_v = [_V_ANY.findall(text)]
        flat = any_v[0] if any_v else []
        if len(flat) == 1:
            v_in = float(flat[0])

    power.input_voltage_v = v_in
    power.output_voltage_v = v_out

    i_a = _first_float(_I_OUT, text)
    i_ma = _first_float(_I_MA, text)
    if i_ma is not None:
        power.output_current_a = i_ma / 1000.0
    elif i_a is not None:
        power.output_current_a = i_a

    low = text.lower()
    if any(w in low for w in ["锂电池", "锂电", "lipo", "18650", "聚合物电池"]):
        power.battery = True
        power.source = "battery_lipo"
    if any(w in low for w in ["type-c", "typec", "type c", "usb-c"]):
        power.source = "usb_c" if not power.battery else power.source
    if any(w in low for w in ["充电", "charge"]):
        power.charging = True
    if power.battery and power.input_voltage_v is None:
        power.input_voltage_v = 3.7
    if power.source == "usb_c" and power.input_voltage_v is None:
        power.input_voltage_v = 5.0

    # 周期
    period_ms = None
    pm = _PERIOD.search(text)
    if pm:
        val = float(pm.group(1))
        unit = pm.group(2).lower()
        period_ms = val * 1000 if unit in ("秒", "s") else val
    elif "呼吸" in text:
        period_ms = 2000.0

    # 板型判定
    board_type = "generic"
    if "timer_555" in functions and "breathing_led" in functions:
        board_type = "timer_led"
    elif "boost" in functions:
        board_type = "boost"
    elif "buck" in functions:
        # 词表里「稳压」归在 buck 关键词里（历史口径），但升压板也常写「稳压输出」：
        # 「5V输入，12V/300mA稳压输出」——电压关系明确是升压，却因「稳压」被判成 buck。
        # 当 v_out > v_in 且文中没有显式的降压词（降压/ldo/buck/step-down）时，以电压方向为准。
        explicit_buck = any(w in low for w in ("降压", "ldo", "buck", "step-down"))
        if v_in is not None and v_out is not None and v_out > v_in and not explicit_buck:
            board_type = "boost"
            functions = [f for f in functions if f != "buck"] + ["boost"]
        else:
            board_type = "buck"
    elif "sensor_temp_humidity" in functions or "display_oled" in functions:
        board_type = "sensor_node"
    elif "usb_uart" in functions:
        board_type = "usb_uart"
    elif v_in is not None and v_out is not None and v_in != v_out:
        # 没写"降压/升压"这类词，但电压关系本身已经说明了拓扑：
        # "12V转3.3V" 就是降压，"5V转12V" 就是升压。
        # 此前这里漏判，板型停在 generic，导致这类需求拿不到降压选型。
        board_type = "buck" if v_out < v_in else "boost"
        functions.append(board_type)

    # USB 转串口：USB 供电是唯一实际场景（CH340 直挂 5V VBUS），
    # 输入电压与来源直接给默认值，用户不必写"5V供电"
    if board_type == "usb_uart":
        if power.source == "unknown":
            power.source = "usb_c"
        if power.input_voltage_v is None:
            power.input_voltage_v = 5.0

    # 隐含依赖：显示屏 / I2C 外设 需要主控
    if ("display_oled" in functions or "bus_i2c" in functions) and "mcu" not in functions:
        functions.append("mcu")

    # 标题
    title = text[:28] + ("…" if len(text) > 28 else "")

    matched = len(functions) + len(interfaces) + (1 if power.input_voltage_v else 0)
    unknown = _find_unknown(text)
    confidence = min(1.0, 0.45 + 0.12 * matched)

    # 认不出的片段是实打实的信息缺失，置信度必须降下来——
    # 之前 confidence 只看"认出了几个功能"，用户说"做个USB拓展坞"也能拿 0.45，
    # 而这个词表外的需求根本做不出来，0.45 是虚高。
    if unknown:
        confidence = max(0.1, confidence - 0.15 * len(unknown))

    cons = _find_constraints(text)

    return DesignSpec(
        title=title,
        raw_text=text,
        board_type=board_type,
        functions=sorted(set(functions)),
        interfaces=sorted(set(interfaces)),
        power=power,
        period_ms=period_ms,
        constraints={"max_cost_cny": cons["max_cost_cny"], "layers": 2,
                     "board_size_mm": cons["board_size_mm"]},
        unknown_terms=unknown,
        confidence=round(confidence, 2),
    )

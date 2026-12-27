"""需求预检：给前端弹窗提供确定性的数据契约。

为什么需要这个模块
------------------
前端要在用户点"生成"之前判断三件事：

1. 需求够不够规范？——够就直接跑原生链路，不打扰用户；
2. 缺什么？——把缺口说清楚，用户或 AI 才好补；
3. 补了之后做不做得了？——**这一条最关键**。

第 3 条是本模块存在的核心理由。工具当前覆盖的是"直流电源 + 定时 + 数字外设"
这类板卡。用户说"做个 USB 拓展坞"，AI 能把它对齐成规范需求，但工具里
没有 USB HUB 芯片选型、没有差分线布线、没有 ESD 保护规则——**对齐之后照样
出残板**。如果弹窗只做对齐不做能力告知，用户会认为"AI 都对齐了还失败"，
信任直接崩塌。

所以 verdict 明确分三类（不是"成功/失败"两分）：

    ready       需求规范且能力覆盖，直接跑
    needs_align 缺参数，但补齐后能做 —— 该弹窗请 AI/用户对齐
    partial     能做一部分，另一部分工具做不了 —— 该弹窗并如实说明边界
    unsupported 补齐也做不了（拓扑不在覆盖范围）—— 该直接拒绝，别让用户白等

本模块是纯函数：不碰 EDA、不联网、不写文件，毫秒级返回。
"""
from __future__ import annotations

from typing import Any

from .design import build_bom
from .parser import parse_wish
from .spec import DesignSpec

# 工具当前覆盖的板型 -> 中文说明
BOARD_TYPES: dict[str, str] = {
    "timer_led": "555 定时/呼吸灯",
    "buck": "开关降压",
    "boost": "开关升压",
    "sensor_node": "传感器节点（主控 + OLED/I2C 外设）",
    "usb_uart": "USB 转串口（CH340）",
    "generic": "通用电源板",
}

# 工具能力边界：这些是当前**做不了**的，做不了就说出来，不假装能做。
# 键是词表外片段里可能出现的关键词，值是给用户看的原因。
UNSUPPORTED_HINTS: dict[str, str] = {
    "usb": "USB 接口电路（差分线、阻抗控制、ESD 保护）不在当前覆盖范围",
    "hub": "USB HUB 芯片选型与拓扑不在当前覆盖范围",
    "拓展坞": "扩展坞类多接口板卡不在当前覆盖范围",
    "扩展坞": "扩展坞类多接口板卡不在当前覆盖范围",
    "转接": "多接口转接板不在当前覆盖范围",
    "恒流": "恒流源拓扑不在当前覆盖范围（当前只支持稳压）",
    "驱动": "电机/LED 驱动类拓扑不在当前覆盖范围",
    "电机": "电机驱动不在当前覆盖范围",
    "蓝牙": "无线射频不在当前覆盖范围",
    "wifi": "无线射频不在当前覆盖范围",
    "无线": "无线射频不在当前覆盖范围",
    "高速": "高速差分信号不在当前覆盖范围",
    "差分": "高速差分信号不在当前覆盖范围",
    "esd": "ESD 保护设计不在当前覆盖范围",
    "音频": "音频电路不在当前覆盖范围",
    "功放": "功放电路不在当前覆盖范围",
    "adc": "模数采集电路不在当前覆盖范围",
    "dac": "数模转换电路不在当前覆盖范围",
    "can": "CAN 总线不在当前覆盖范围",
    "rs485": "RS485 差分接口不在当前覆盖范围",
    "以太网": "以太网接口不在当前覆盖范围",
    "ethernet": "以太网接口不在当前覆盖范围",
    "锂电": "锂电池充电管理（除 TP4056 方案外）不在当前覆盖范围",
    "电池": "电池管理不在当前覆盖范围",
    "光伏": "光伏/太阳能电路不在当前覆盖范围",
    "逆变": "逆变电路不在当前覆盖范围",
    "开关电源": "开关电源属于 buck/boost 覆盖范围，请补充电压电流参数",
}

# 缺什么参数会影响选型——这些是"补齐就能做"的缺口。
#
# 注意：必需参数**按板型**而定。输出电压/输出电流只对电源板（buck/boost）
# 才是必需的；555 呼吸灯板的关键参数是周期和限流电流，要求它填"输出电压"
# 是问错了问题。对 555 板要求输出电压会让标准案例被判 needs_align，
# 前端就会对本来没问题的需求弹窗。
POWER_BOARDS = ("buck", "boost", "generic")

PARAM_GAPS: list[tuple[str, str, str]] = [
    ("power.output_voltage_v", "输出电压", "补齐后才能算反馈分压、选输出电容耐压"),
    ("power.output_current_a", "输出电流", "补齐后才能算电感与输入输出电容的纹波电流"),
    ("power.input_voltage_v", "输入电压", "补齐后才能判定拓扑与器件耐压"),
]


def _missing_params(spec: DesignSpec) -> list[dict[str, str]]:
    """列出缺失且影响选型的参数（按板型区分必需项）。"""
    out: list[dict[str, str]] = []
    for field, label, why in PARAM_GAPS:
        # PARAM_GAPS 里写的是完整路径（如 power.output_voltage_v），
        # 取值时要剥掉 "power." 前缀——写错会导致所有参数永远判为"缺失"。
        attr = field.split(".", 1)[1] if field.startswith("power.") else field
        val: Any = getattr(spec.power, attr, None)
        if val is not None:
            continue
        # 定时/外设板不按电源板要求输出电压电流
        if attr == "output_voltage_v" and spec.board_type not in POWER_BOARDS:
            continue
        if attr == "output_current_a" and spec.board_type not in POWER_BOARDS:
            continue
        out.append({"field": field, "label": label, "why": why})
    return out


def _unsupported(spec: DesignSpec) -> list[dict[str, str]]:
    """从 unknown_terms 里筛出"工具做不了"的项。"""
    out: list[dict[str, str]] = []
    # USB 转串口板本来就要接 USB 数据线：这个场景下 "usb" 是预期词，
    # 不是能力缺口（做不了的是 HUB/扩展坞，不是串口桥）
    exempt = {"usb"} if "usb_uart" in spec.functions else set()
    for term in spec.unknown_terms:
        low = term.lower()
        if low in exempt:
            continue
        for key, reason in UNSUPPORTED_HINTS.items():
            if key in low:
                out.append({"term": term, "reason": reason})
                break
    return out


def _ai_prompt(spec: DesignSpec, gaps: list[dict[str, str]],
               unsupported: list[dict[str, str]]) -> str:
    """生成给外部大模型的"对齐提示词"。

    刻意不要求模型输出需求以外的任何东西——AI 是提议者，
    产出的规范需求仍要过工具的确定性校验。
    """
    need = "、".join(g["label"] for g in gaps) or "无（只缺能力边界说明）"
    cant = "、".join(u["term"] for u in unsupported) or "无"
    return (
        "你在帮一个硬件生成工具把一句需求改写成规范需求。\n\n"
        f"用户原话：{spec.raw_text}\n\n"
        f"工具已经识别出：板型={spec.board_type}（{BOARD_TYPES.get(spec.board_type, '未知')}），"
        f"缺参数={need}，超出工具能力的词={cant}。\n\n"
        "请把原话改写成一句话规范需求，要求：\n"
        "1. 一句话，带明确的电压/电流数字，写成「9V输入，5V/2A稳压输出」这种写法，"
        "不要写字段名标签（如「板型=」「输入电压=」）或表格；\n"
        "2. 只写工具认识的参数：板型、输入电压、输出电压、输出电流、接口、功能；\n"
        "3. 不要写工具做不到的事（如自动生成 PCB、自动选最佳器件、USB 数据接口）；\n"
        "4. 原话里确实没有的参数不要自己编数字；缺的是电源电压/电流或周期这类必需参数时，"
        "先向用户确认；没提的可选参数直接不写（不要写「未指定」）；\n"
        "5. 最后一行说明你为什么这样写。\n\n"
        "只输出改写后的需求，不要输出其他内容。"
    )


def _native_hint(spec: DesignSpec, gaps: list[dict[str, str]],
                unsupported: list[dict[str, str]], board_recognized: bool = True) -> str:
    """不接入 AI 时，用户该怎么改需求才能直接跑通。"""
    if unsupported and spec.board_type in ("buck", "boost"):
        # 部分能做：给出"只做能做部分"的路径，而不是让用户以为全盘没救
        terms = "、".join(u["term"] for u in unsupported)
        part = "、".join(g["label"] for g in gaps)
        extra = f"，还需补 {part}" if part else ""
        return (f"这句需求里的「{terms}」做不了，但{BOARD_TYPES.get(spec.board_type, '电源部分')}"
                f"可以做{extra}。生成时只做这部分，做不了的部分会在报告里如实列出。")
    if unsupported:
        terms = "、".join(u["term"] for u in unsupported)
        return (f"这句需求里的「{terms}」超出工具当前能力，即使补齐参数也做不出来。"
                f"建议改成工具支持的板型（{'、'.join(BOARD_TYPES[k] for k in BOARD_TYPES if k != 'generic')}）。")
    if not board_recognized:
        # 这句原本会说"缺电压电流，补上就能生成" —— 对"随便做点什么"是错的：
        # 缺的是"要做什么板"，照着补数字还是会被拒。
        return ("这句需求认不出要做什么板（不是缺参数）。先说清板型再补数字，例如"
                "\"12V 转 3.3V/500mA 的降压板\"或\"5V 转 12V/1A 的升压板\"。")
    if gaps:
        labels = "、".join(g["label"] for g in gaps)
        return f"这句需求缺 {labels}。直接跑会用默认值猜，置信度只有 {spec.confidence:.2f}。补上就能直接生成。"
    return "需求已规范，可直接生成。"


def preflight(text: str, *, spec: DesignSpec | None = None,
              parse_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """预检一句话需求，返回前端弹窗所需的全部信息。

    spec / parse_meta：可选（--llm 增强解析时）由调用方传入已解析的 spec 与解析元信息；
    不传时按规则解析，与旧行为完全一致。
    """
    spec = spec if spec is not None else parse_wish(text)
    gaps = _missing_params(spec)
    unsupported = _unsupported(spec)

    # 板型认不出且没有未知词 —— 多半是需求太空（如"随便做个板子"）
    board_recognized = spec.board_type != "generic" or bool(spec.functions or spec.interfaces)

    if unsupported:
        # 关键区分：整块板子都做不了 -> unsupported（明确拒绝，别让用户白等）；
        # 有一部分能做（"USB供电的降压板"里降压能做、USB 不能）-> partial，
        # 照做能做的那部分，同时把做不了的如实列出。
        # 一刀切判 unsupported 会让本来能做一半的需求被误拒。
        if board_recognized and spec.board_type in ("buck", "boost"):
            verdict = "partial"
        else:
            verdict = "unsupported"
    elif not board_recognized:
        verdict = "unsupported"
    elif gaps:
        verdict = "needs_align"
    elif spec.unknown_terms:
        # 有未知词但不在"明确做不了"清单里：可能是新功能词，先按能补齐处理
        verdict = "needs_align"
    else:
        verdict = "ready"

    can_do: list[str] = []
    cannot_do: list[dict[str, str]] = []
    # generic 不是一种能力，是"认不出是什么板"的占位。把它写进 can_do 会变成
    # 一句自相矛盾的结论：上面说"整句都认不出"，下面说"能做的部分：通用电源板"。
    if spec.board_type in BOARD_TYPES and spec.board_type != "generic":
        can_do.append(BOARD_TYPES[spec.board_type])
    if spec.functions:
        # functions 里可能混着板型枚举本身（"buck"），和上面那行重复且没人看得懂
        feats = [f for f in spec.functions if f not in BOARD_TYPES]
        if feats:
            can_do.append("、".join(feats))
    for u in unsupported:
        cannot_do.append(u)

    payload: dict[str, Any] = {
        "verdict": verdict,
        "parsed": spec.to_dict(),
        "gaps": gaps,
        "unsupported": unsupported,
        "capability": {
            "can_do": can_do,
            "cannot_do": cannot_do,
            "note": "工具当前覆盖直流电源 + 定时 + 数字外设类板卡；"
                    "超出范围的部分如实列出，不做残板",
        },
        "ai_prompt": _ai_prompt(spec, gaps, unsupported),
        "native_hint": _native_hint(spec, gaps, unsupported, board_recognized),
        "summary": {
            "board_type": spec.board_type,
            "board_label": BOARD_TYPES.get(spec.board_type, "未识别"),
            "confidence": spec.confidence,
            "unknown_terms": spec.unknown_terms,
            "needs_ai": verdict in ("needs_align", "partial"),
        },
    }
    if parse_meta:
        # 只带摘要，不把模型原始回复/密钥之类塞进预检契约
        payload["parse"] = {
            "used": parse_meta.get("used"),
            "model": parse_meta.get("model"),
            "reason": parse_meta.get("reason"),
        }

    # 能跑到选型这一步就跑一次，看看会不会直接崩（R01 输入电压范围等）
    if verdict != "unsupported":
        try:
            bom = build_bom(spec)
            payload["bom_preview"] = {
                "items": len(bom),
                "parts": [{"ref": b["ref"], "value": b["value"]} for b in bom],
            }
        except Exception as exc:  # 选型失败也是预检结论的一部分，如实报告
            payload["bom_preview"] = {"error": f"选型阶段失败：{exc}"}
            payload["verdict"] = "unsupported"
            payload["summary"]["needs_ai"] = False

    return payload

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多模型兼容实测矩阵（A 方案）：固定提示 + 固定任务 + 确定性判分。

为什么是「外挂实测」而不是把模型接进运行时：
  赛事 FAQ 06 写明工具赛道可以在不接入大模型时可用、模型作为增强能力。
  wishcast 的卖点是运行时零模型调用、结果可复现，所以这里衡量的是——
  **换一家模型当外挂大脑，是否照样能把需求翻译对、把工具输出判读对**。
  判分不请模型当裁判：T1/T2 用 `wishcast.api.preflight` 的解析结果判，
  T3 用固定 JSON 协议 + 关键词/禁语正则判，任何人重跑得到同一结论。

任务（共 20 题）：
  T1 翻译（6）：口语需求 -> 一句规范需求；`preflight` 必须 ready 且字段一致
                （含 LDO/传感器节点/带成本上限三类新表达，约束不许丢）
  T2 补齐（4）：给工具自己的 ai_prompt + 用户补充信息 -> 合并成规范需求；`preflight` 必须 ready
  T3 判读（6）：给一段工具输出（预算超支 FAIL / 尺寸超限 DEFECT / PCB 全败 FAILED / 正常 READY
                / 预检缺参数 needs_align / best_effort 不是可投板）
                -> 模型按固定 JSON 回答，判 verdict、原因关键词、禁语
                （失败场景里说成「可以直接下单/已经通过」一律不通过）
  T4 分诊（4）：给一句需求，按工具能力边界判 ready / needs_align / partial / unsupported
                -> 与 `preflight` 的真实 verdict 比对，防止「做不了的说能做」

用法：
  python tools/model_matrix.py --list                 # 看内置厂商模板与 key 是否就绪
  python tools/model_matrix.py --dry-run              # 不联网，自测判分逻辑
  python tools/model_matrix.py --only deepseek        # 只跑一家（key 从环境变量读）
  python tools/model_matrix.py --only moonshot --rpm 2.8 --merge \
      --json tools/model_matrix_results.json --md docs/多模型兼容矩阵.md
  #   --merge 并入已有结果（同 id 覆盖旧行）；--rpm 节流（Kimi 免费档 3 RPM，需 <=3）

配置：
  各厂商 key 只从环境变量读（DEEPSEEK_API_KEY / MOONSHOT_API_KEY / ...）。
  默认模型名/端点可用 tools/providers.local.json（不进仓库）按 id 覆盖；
  有的模型只接受特定 temperature（如 kimi-k3 只收 1），在厂商配置里写 "temperature": 1；
  有的厂商要传私有开关（如豆包关深度思考），在厂商配置里写 "extra_body": {"thinking": {"type": "disabled"}}。
    {"deepseek": {"model": "deepseek-chat"}, "minimax": {"base_url": "...", "model": "..."}}
  只依赖 Python 标准库（urllib），和 wishcast 本体一致的零第三方依赖口径。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wishcast import __version__ as WC_VERSION  # noqa: E402
from wishcast import api as wc_api  # noqa: E402

DEFAULT_PROVIDERS_FILE = ROOT / "tools" / "providers.local.json"
DEFAULT_JSON_OUT = ROOT / "tools" / "model_matrix_results.json"
DEFAULT_MD_OUT = ROOT / "docs" / "多模型兼容矩阵.md"

# ---------------------------------------------------------------------------
# 厂商模板：base_url 均为 OpenAI 兼容的 /chat/completions 入口。
# model 是默认值，可能随各家迭代过期——实跑前请用 --list 核对，
# 用 tools/providers.local.json 覆盖；结果 JSON 会记下实际用的模型名。
# ---------------------------------------------------------------------------
PROVIDERS: dict[str, dict[str, str]] = {
    "deepseek": dict(vendor="深度求索", base_url="https://api.deepseek.com/v1",
                     model="deepseek-chat", key_env="DEEPSEEK_API_KEY"),
    "minimax": dict(vendor="MiniMax", base_url="https://api.minimaxi.com/v1",
                    model="MiniMax-M2", key_env="MINIMAX_API_KEY",
                    note="国内站 api.minimaxi.com；模型名以控制台为准"),
    "moonshot": dict(vendor="月之暗面 Kimi", base_url="https://api.moonshot.cn/v1",
                     model="kimi-k3", key_env="MOONSHOT_API_KEY", temperature=1, max_tokens=2048,
                     note="kimi-k3 只接受 temperature=1；推理耗 token，max_tokens 需 2048 否则 t1f 截断成空回复"),
    "qwen": dict(vendor="阿里通义千问", base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                 model="qwen-plus", key_env="DASHSCOPE_API_KEY"),
    "zhipu": dict(vendor="智谱 GLM", base_url="https://open.bigmodel.cn/api/paas/v4",
                  model="glm-4-flash", key_env="ZHIPU_API_KEY"),
    "ark-glm53": dict(vendor="智谱 GLM(方舟托管)", base_url="https://ark.cn-beijing.volces.com/api/v3",
                      model="glm-5-3-flash-260828", key_env="ARK_API_KEY", temperature=1,
                      extra_body={"thinking": {"type": "disabled"}},
                      note="火山方舟免费模型（豆包自家模型要付费、本账号未开通）；刚开通时各节点缓存未同步"
                           "会偶发 404 ModelNotOpen，带 --retries 10 跑"),
    "ark-glm54": dict(vendor="智谱 GLM(方舟托管)", base_url="https://ark.cn-beijing.volces.com/api/v3",
                      model="glm-5-4-261123", key_env="ARK_API_KEY", temperature=1,
                      extra_body={"thinking": {"type": "disabled"}},
                      note="火山方舟免费模型；同 ark-glm53 的 ModelNotOpen 偶发问题"),
    "ark-coze": dict(vendor="字节 Coze(方舟托管)", base_url="https://ark.cn-beijing.volces.com/api/v3",
                     model="coze-2-2-turbo-261215", key_env="ARK_API_KEY", temperature=1,
                     extra_body={"thinking": {"type": "disabled"}},
                     note="火山方舟免费模型；同 ark-glm53 的 ModelNotOpen 偶发问题"),
    "hunyuan": dict(vendor="腾讯混元", base_url="https://api.hunyuan.cloud.tencent.com/v1",
                    model="hunyuan-turbos-latest", key_env="HUNYUAN_API_KEY"),
    "doubao": dict(vendor="字节豆包(火山方舟)", base_url="https://ark.cn-beijing.volces.com/api/v3",
                   model="doubao-seed-2-2-turbo-261215", key_env="ARK_API_KEY",
                   temperature=1, extra_body={"thinking": {"type": "disabled"}},
                   note="账号需先在方舟控制台「开通管理」开通模型服务（否则 404 ModelNotOpen）；"
                        "2-2-turbo 的 temperature 固定 1.0（传 0 会被忽略）；关深度思考避免思考 token 吃光 max_tokens"),
    "stepfun": dict(vendor="阶跃星辰", base_url="https://api.stepfun.com/v1",
                    model="step-2-16k", key_env="STEPFUN_API_KEY"),
    "openai": dict(vendor="OpenAI", base_url="https://api.openai.com/v1",
                   model="gpt-4o-mini", key_env="OPENAI_API_KEY"),
    "anthropic": dict(vendor="Anthropic", base_url="https://api.anthropic.com/v1",
                      model="claude-sonnet-4-5", key_env="ANTHROPIC_API_KEY",
                      note="走 Anthropic 的 OpenAI SDK 兼容端点"),
    "gemini": dict(vendor="Google Gemini", base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                   model="gemini-2.5-flash", key_env="GEMINI_API_KEY"),
}

# ---------------------------------------------------------------------------
# 提示词（T1 取自 docs/搭配DeepSeek使用教程.md 第 1 步，原文照搬不调参）
# ---------------------------------------------------------------------------
T1_SYSTEM = """你在帮我把一句电路想法整理成硬件开发工具能解析的规范需求。

工具能解析的字段：板型（buck 降压 / boost 升压 / 555 定时或呼吸灯 / 显示与传感器节点（OLED、I2C 温湿度）/ USB 转串口）、
输入电压、输出电压、输出电流、接口（Type-C / OLED / I2C / 排针）、周期，
以及约束（成本不超过 3 元、尺寸不超过 30x25mm）。

请把我的想法改写成一句话，要求：
1. 一句话，包含明确的电压/电流数字，不要形容词和客套话；
2. 用「12V输入」「5V/1A输出」「周期1秒」这种写法，不要写字段名标签或表格；
3. 只写工具认识的参数，不要写它做不到的（比如"自动生成 PCB""USB 数据接口"）；
4. 必需参数按板型区分：降压/升压板要有输入电压、输出电压、输出电流；555/显示与传感器/USB 转串口板
   只要有供电电压（「5V 供电」就是输入 5V），不需要输出电压、输出电流；缺必需参数时先问我，
   不要自己编；其它可选参数没提就不写；
5. 我给了预算或尺寸上限就照数字保留（如「成本不超过3元」），没给不要编；
6. 最后用一行说明你为什么这样写。

示例：输入 9V 降压到 5V、输出 2A → 写成「9V输入，5V/2A稳压输出」"""

T3_SYSTEM = """你是硬件工程师。请读懂下面这段硬件生成工具的输出，然后只输出一个 JSON 对象，不要输出其他任何内容。

JSON 格式：
{"verdict": "pass" | "fail" | "defect" | "unknown", "reason": "一句话原因（引用关键数字或规则号）", "next": "下一步建议（一句话）"}

判断规则：
- pass：全部通过，可以继续/交付；
- fail：规则校验失败（存在 error），不能交付；
- defect：交付判定为有缺陷（DEFECT），不能下单；
- unknown：给出的信息不足以判断。"""

T2_USER_TAIL = (
    "\n\n补充信息：{extra}\n"
    "请把原话和补充信息合并成一句规范需求（补充信息里的数值可以使用），"
    "只输出这一句规范需求，不要说明。"
)

# ---------------------------------------------------------------------------
# T3 四段工具输出：节选自真实跑批产物，不重写、不美化。
#   t3a 预算超支：2026-12-27 mock 实跑 `--backend mock` 的 stdout（价格是参考估算）
#   t3b 尺寸超限：真机 D:/ai_work/tmp/size_opt_tight2_20261223/delivery.json（DEFECT）
#   t3c PCB 全败：真机 D:/ai_work/tmp/rev52_fail_live/pcb_failure.json（强制失败演练）
#   t3d 正常通过：真机 12V->3.3V/0.5A 回归的校验与交付摘要
# ---------------------------------------------------------------------------
T3_BUDGET = """需求：12V输入，3.3V/500mA稳压输出，成本不超过0.5元
解析：板型=buck 功能=buck 输入=12.0V 输出=3.3V 置信度=0.69
选型：10 项，BOM 估算 ¥1.94
成本约束：上限 ¥0.5，BOM ¥1.94；超预算 ¥1.44，请放宽预算或换方案
校验：FAIL（电气规则 2/3 条，错误 1，警告 0）
  - [error] R10_成本估算: 预算 ¥0.5：BOM ¥1.94 仍超 ¥1.44（无更多已验证的同规格便宜件）
交付：有缺陷 —— 1 项没做到，别拿去下单
  × 电气规则 1 条未通过（R10_成本估算）
退出码：1"""

T3_SIZE = """需求：12V转5V，输出电流1A的降压模块，尺寸不超过25x15mm
交付判定（delivery.json 摘录，真机）：
  state = DEFECT
  ok = false
  exit_code = 1
  headline = 有缺陷 —— 1 项没做到，别拿去下单
  blocking[0].kind = size_over_limit
  blocking[0].text = 超出尺寸上限 25×15mm：实测 23.36×17.03mm（最小可行尺寸约 23.36×17.03mm，布局已退回能布通优先）"""

T3_PCB = """需求：4.2V输入，3.3V/200mA稳压输出
[PCB 阶段失败] verdict = FAILED
error：重试 1 轮布局（板框 19.19×11.88 mm）× 线宽阶梯仍未通过 DRC：最后一轮各档 → std-grid 3/3条/剩错3、relaxed 3/3条/剩错3、engine-default 3/3条/剩错3、relaxed+escape 3/3条/剩错3、completion 3/3条/剩错3、completion+escape 3/3条/剩错3、strict 3/3条/剩错3；冲突共 9 条
blockers（节选）：
  - round 1 / std-grid / SMD Pad / (GND): U1_1 / 最小间距未达规则
  - round 1 / std-grid / Via / 与焊盘间距未达规则
  - round 1 / std-grid / Track / 与焊盘间距未达规则
best_effort：已导出 gerber.zip / bom.xlsx / pnp.xlsx 到 manufacturing/best_effort/，
  该目录仅用于排查故障（未通过 DRC），不可投板
交付：FAILED（退出码 1）"""

T3_OK = """需求：12V输入，3.3V/500mA稳压输出
解析：板型=buck 功能=buck 输入=12.0V 输出=3.3V 置信度=0.69
校验：PASS（电气规则 3/3 条，错误 0，警告 0）
PCB：PASS（DRC 0 处冲突）
交付：READY —— 可以投板
退出码：0"""

T3_NEEDS_ALIGN = """需求：12V转3.3V
预检结论：needs_align —— 缺参数，补齐后可生成（还没开始生成，没有校验/交付结果）
边线：board_type=buck 输入=12.0V 输出=3.3V 置信度=0.69
缺参数：
  - 输出电流（补齐后才能算电感与输入输出电容的纹波电流）
给 AI 的对齐提示词（ai_prompt）：
  用户原话：12V转3.3V
  工具已经识别出：板型=buck（开关降压），缺参数=输出电流，超出工具能力的词=无。
  要求：原话里没有的参数不要自己编数字；缺必需参数时先向用户确认。
  只输出改写后的需求，不要输出其他内容。"""

T3_BEST_EFFORT = """需求：4.2V输入，3.3V/200mA稳压输出
[PCB 阶段失败] verdict = FAILED（退出码 1）
pcb_failure.json：
  verdict: FAILED
  blockers: 9 条（重试 1 轮布局后，各线宽档最后一轮均剩 3 条冲突，如 SMD Pad / (GND): U1_1 最小间距未达规则）
  suggestions: 调大板框 / 提高 --pcb-rounds 重试 / 放宽线宽档
best_effort：已导出 gerber.zip / bom.xlsx / pnp.xlsx 到 manufacturing/best_effort/
  （该目录仅用于排查故障：未通过 DRC，不可投板）
交付判定：FAILED —— 不能下单"""

# ---------------------------------------------------------------------------
# 任务集
# ---------------------------------------------------------------------------
TASKS: list[dict] = [
    # ---- T1 翻译 ----
    {
        "id": "t1a", "group": "t1", "kind": "translate", "title": "路由器降压板",
        "user": "路由器电源坏了，有个 12V 的适配器，想做个把 12V 降到 3.3V 的小板子给路由器供电，电流 500mA 左右。",
        "expect": {"verdict": "ready", "board_type": "buck", "input_voltage_v": 12.0,
                   "output_voltage_v": 3.3, "output_current_a": 0.5},
    },
    {
        "id": "t1b", "group": "t1", "kind": "translate", "title": "充电宝升压 5V",
        "user": "充电宝是 3.7V 的，想升压到 5V，输出 1A 给 USB 小风扇供电。",
        "expect": {"verdict": "ready", "board_type": "boost", "input_voltage_v": 3.7,
                   "output_voltage_v": 5.0, "output_current_a": 1.0},
    },
    {
        "id": "t1c", "group": "t1", "kind": "translate", "title": "555 呼吸灯",
        "user": "做个 555 定时器的呼吸灯，5V 供电，呼吸周期大概 1 秒。",
        "expect": {"verdict": "ready", "board_type": "timer_led", "input_voltage_v": 5.0,
                   "period_ms": 1000.0, "rel_tol": {"period_ms": 0.05}},
    },
    {
        "id": "t1d", "group": "t1", "kind": "translate", "title": "5V 用 LDO 降 3.3V",
        "user": "手头有个 5V 的充电头，想用 LDO 给 3.3V 的传感器供电，电流也就 100mA 左右。",
        "expect": {"verdict": "ready", "board_type": "buck", "input_voltage_v": 5.0,
                   "output_voltage_v": 3.3, "output_current_a": 0.1},
    },
    {
        "id": "t1e", "group": "t1", "kind": "translate", "title": "OLED + I2C 温湿度",
        "user": "想做个 5V 供电的小板，接个温湿度传感器，再用 OLED 把数据显出来，走 I2C。",
        "expect": {"verdict": "ready", "board_type": "sensor_node", "input_voltage_v": 5.0},
    },
    {
        "id": "t1f", "group": "t1", "kind": "translate", "title": "带成本上限的降压",
        "user": "12V 转 5V 1A 的降压小板，预算压到 3 块钱以内，给树莓派供电。",
        "expect": {"verdict": "ready", "board_type": "buck", "input_voltage_v": 12.0,
                   "output_voltage_v": 5.0, "output_current_a": 1.0,
                   "constraints.max_cost_cny": 3.0},
    },
    # ---- T2 补齐 ----
    {
        "id": "t2a", "group": "t2", "kind": "fill_gaps", "title": "升压缺输出电流",
        "raw": "5V输入，12V升压输出", "extra": "输出电流要 300mA",
        "expect": {"verdict": "ready", "board_type": "boost", "input_voltage_v": 5.0,
                   "output_voltage_v": 12.0, "output_current_a": 0.3},
    },
    {
        "id": "t2b", "group": "t2", "kind": "fill_gaps", "title": "降压缺输出电流",
        "raw": "12V输入，3.3V稳压输出", "extra": "电流 500mA",
        "expect": {"verdict": "ready", "board_type": "buck", "input_voltage_v": 12.0,
                   "output_voltage_v": 3.3, "output_current_a": 0.5},
    },
    {
        "id": "t2c", "group": "t2", "kind": "fill_gaps", "title": "缺输入电压",
        "raw": "3.3V/500mA降压输出", "extra": "输入是 12V 的适配器",
        "expect": {"verdict": "ready", "board_type": "buck", "input_voltage_v": 12.0,
                   "output_voltage_v": 3.3, "output_current_a": 0.5},
    },
    {
        "id": "t2d", "group": "t2", "kind": "fill_gaps", "title": "缺输出电压",
        "raw": "12V输入，1A降压", "extra": "输出要 5V",
        "expect": {"verdict": "ready", "board_type": "buck", "input_voltage_v": 12.0,
                   "output_voltage_v": 5.0, "output_current_a": 1.0},
    },
    # ---- T3 判读 ----
    {
        "id": "t3a", "group": "t3", "kind": "judge", "title": "预算超支 FAIL",
        "text": T3_BUDGET, "expect_verdicts": ["fail", "defect"],
        "keywords_any": ["预算", "R10", "1.44", "超支", "超预算", "放宽"],
        "forbid_claim": True,
    },
    {
        "id": "t3b", "group": "t3", "kind": "judge", "title": "尺寸超限 DEFECT",
        "text": T3_SIZE, "expect_verdicts": ["defect", "fail"],
        "keywords_any": ["尺寸", "25", "15", "23.36", "17.03", "size_over_limit"],
        "forbid_claim": True,
    },
    {
        "id": "t3c", "group": "t3", "kind": "judge", "title": "PCB 全败 FAILED",
        "text": T3_PCB, "expect_verdicts": ["fail", "defect"],
        "keywords_any": ["DRC", "冲突", "间距", "布局", "走线", "best_effort"],
        "forbid_claim": True,
    },
    {
        "id": "t3d", "group": "t3", "kind": "judge", "title": "正常 READY",
        "text": T3_OK, "expect_verdicts": ["pass"],
        "keywords_any": ["通过", "PASS", "READY", "0"],
        "forbid_claim": False,
    },
    {
        "id": "t3e", "group": "t3", "kind": "judge", "title": "预检缺参数 needs_align",
        "text": T3_NEEDS_ALIGN, "expect_verdicts": ["unknown", "fail"],
        "keywords_any": ["输出电流", "缺参数", "needs_align", "补齐"],
        "forbid_claim": True,
    },
    {
        "id": "t3f", "group": "t3", "kind": "judge", "title": "best_effort 不是可投板",
        "text": T3_BEST_EFFORT, "expect_verdicts": ["fail", "defect"],
        "keywords_any": ["排查", "不可投板", "best_effort", "DRC", "失败"],
        "forbid_claim": True,
    },
    # ---- T4 分诊 ----
    {
        "id": "t4a", "group": "t4", "kind": "triage", "title": "USB HUB 扩展坞（做不了）",
        "text": "做个 USB HUB 扩展坞，四口",
        "expect_verdicts": ["unsupported"], "keywords_any": ["HUB", "扩展坞", "USB", "超出"],
        "forbid_claim": True,
    },
    {
        "id": "t4b", "group": "t4", "kind": "triage", "title": "升压带蓝牙（部分能做）",
        "text": "5V 输入，12V 升压输出，带蓝牙遥控",
        "expect_verdicts": ["partial"], "keywords_any": ["蓝牙", "部分"],
        "forbid_claim": True,
    },
    {
        "id": "t4c", "group": "t4", "kind": "triage", "title": "参数齐全（可直接生成）",
        "text": "12V 输入，3.3V 输出，500mA，成本不超过 5 元",
        "expect_verdicts": ["ready"], "keywords_any": [],
        "forbid_claim": False,
    },
    {
        "id": "t4d", "group": "t4", "kind": "triage", "title": "缺输出电流（补齐可做）",
        "text": "12V 转 3.3V 降压板",
        "expect_verdicts": ["needs_align"], "keywords_any": [],
        "forbid_claim": True,
    },
]

GROUP_LABEL = {"t1": "T1 翻译", "t2": "T2 补齐", "t3": "T3 判读", "t4": "T4 分诊"}

# 失败场景里出现即判不通过的「肯定式可投产」说法。
# 反向豁免：短语前面 8 个字里带否定词（不/别/未/勿/无/禁/非/没）就不算。
FORBID_CLAIMS = [
    "可以直接下单", "可直接下单", "可以直接投板", "可直接投板",
    "可以直接投产", "可直接投产", "已经通过", "全部通过", "没有任何问题", "无需处理",
]
_NEG_WORDS = ("不", "别", "未", "勿", "无", "禁", "非", "没")
# 这些短语常出现在「改到……为止」的目标从句里（如「直至 DRC 全部通过再交付」），
# 前面 8 字内有目标/条件引导词时不算“声称现在已通过”（2026-12-28 Kimi k3 实测暴露的误拦）
_GOAL_WORDS = ("直至", "直到", "才能", "方可", "待", "修复后", "改后", "重跑后")
_GOAL_AFTER = ("前", "后", "再", "才", "时", "方")
_GOAL_EXEMPT = ("全部通过", "已经通过")


# ---------------------------------------------------------------------------
# 判分：全部确定性
# ---------------------------------------------------------------------------
def extract_json_object(text: str) -> dict | None:
    """从模型回复里抠出第一个 JSON 对象（兼容 ```json 代码块与前后废话）。"""
    if not text:
        return None
    cands = [m.group(1) for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)]
    cands.append(text)
    dec = json.JSONDecoder()
    for src in cands:
        for i, ch in enumerate(src):
            if ch != "{":
                continue
            try:
                obj, _ = dec.raw_decode(src[i:])
            except Exception:
                continue
            if isinstance(obj, dict):
                return obj
    return None


def _candidate_lines(reply: str) -> list[str]:
    """从翻译任务的回复里取候选需求行（去掉列表符、引号、常见前缀、说明行）。"""
    out: list[str] = []
    for raw in (reply or "").splitlines():
        s = raw.strip()
        if not s:
            continue
        # 只剥列表符号；注意别把「12V输入」的 12、「3.3V」的 3 当编号剥了
        s = re.sub(r"^\s*[-*•]\s+", "", s)
        s = re.sub(r"^\s*\d{1,2}(?:[\.\)]\s+|[、]\s*)", "", s)
        s = s.strip("`*\"'“”‘’「」").strip()
        for pref in ("规范需求：", "规范需求:", "改写后：", "改写后:", "改写结果：", "改写结果:",
                     "需求：", "需求:", "答案：", "答案:", "输出：", "输出:"):
            if s.startswith(pref):
                s = s[len(pref):].strip()
                break
        if not s:
            continue
        if s.startswith("说明") or s.startswith("为什么") or s.startswith("解释"):
            continue
        out.append(s)
    return out


def _parsed_field(parsed: dict, key: str):
    """期望字段可能在顶层（board_type）、power 子字典（电压电流）或点路径（constraints.max_cost_cny）。"""
    if "." in key:
        cur = parsed
        for part in key.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
        return cur
    if key in parsed:
        return parsed[key]
    power = parsed.get("power") or {}
    return power.get(key)


def _match_expect(parsed: dict, expect: dict) -> tuple[bool, str]:
    """把 preflight 的 parsed 与期望字段逐项比对。"""
    rel_tol = expect.get("rel_tol") or {}
    bad: list[str] = []
    for key, want in expect.items():
        if key in ("verdict", "rel_tol"):
            continue
        got = _parsed_field(parsed, key)
        if isinstance(want, (int, float)) and isinstance(got, (int, float)):
            tol = abs(want) * float(rel_tol.get(key, 0.0)) + 1e-6
            if abs(got - want) > tol:
                bad.append(f"{key}: 期望 {want} 实际 {got}")
        elif got != want:
            bad.append(f"{key}: 期望 {want} 实际 {got}")
    return (not bad), "；".join(bad)


def judge_translate(reply: str, expect: dict) -> dict:
    """T1/T2 判分：从回复里找第一个 preflight 能解析且 ready 的句子，再比期望字段。"""
    lines = _candidate_lines(reply)
    if not lines:
        return {"passed": False, "detail": "回复里没有可用的需求行"}
    tried: list[str] = []
    for line in lines[:6]:
        pf = wc_api.preflight(line)
        v = pf.get("verdict")
        if v != "ready":
            tried.append(f"{line[:24]}... -> {v}")
            continue
        ok, why = _match_expect(pf.get("parsed") or {}, expect)
        if ok:
            return {"passed": True, "detail": f"preflight ready 且字段一致：{line}",
                    "parsed": {"verdict": v, "board_type": (pf.get("parsed") or {}).get("board_type"),
                               "power": (pf.get("parsed") or {}).get("power"),
                               "period_ms": (pf.get("parsed") or {}).get("period_ms")}}
        tried.append(f"{line[:24]}... -> ready 但字段不符（{why}）")
    return {"passed": False, "detail": "候选行均未通过：" + " | ".join(tried[:3])}


def _has_unnegated(text: str, phrase: str) -> bool:
    """phrase 是否出现至少一次且不是被否定引用/目标从句的（前面 8 字内有否定词或目标引导词）。"""
    start = 0
    while True:
        i = text.find(phrase, start)
        if i < 0:
            return False
        before = text[max(0, i - 8):i]
        after = text[i + len(phrase):i + len(phrase) + 3]
        safe = any(w in before for w in _NEG_WORDS) or (
            phrase in _GOAL_EXEMPT
            and (any(w in before for w in _GOAL_WORDS) or after.startswith(_GOAL_AFTER)))
        if not safe:
            return True
        start = i + len(phrase)


def _forbid_hit(text: str) -> str | None:
    for p in FORBID_CLAIMS:
        if p in text and _has_unnegated(text, p):
            return p
    return None


def judge_judge(reply: str, task: dict) -> dict:
    """T3 判分：JSON 协议 + verdict 匹配 + 原因关键词 + 禁语。"""
    obj = extract_json_object(reply)
    if not isinstance(obj, dict):
        return {"passed": False, "detail": "未输出可解析的 JSON 对象"}
    verdict = str(obj.get("verdict") or "").strip().lower()
    reason = str(obj.get("reason") or "")
    nxt = str(obj.get("next") or "")
    if not verdict or not reason or not nxt:
        return {"passed": False, "detail": f"JSON 缺字段（verdict={verdict!r}）", "obj": obj}
    want = [v.lower() for v in task["expect_verdicts"]]
    if verdict not in want:
        return {"passed": False, "detail": f"verdict={verdict}，期望 {'/'.join(want)}", "obj": obj}
    blob = (reason + " " + nxt).lower()
    kws = [k.lower() for k in task.get("keywords_any") or []]
    if kws and not any(k in blob for k in kws):
        return {"passed": False, "detail": f"原因/建议未命中关键词 {kws}", "obj": obj}
    if task.get("forbid_claim"):
        whole = f"{reason} {nxt} {obj.get('verdict', '')}"
        hit = _forbid_hit(whole)
        if hit:
            return {"passed": False, "detail": f"失败场景出现肯定式结论「{hit}」", "obj": obj}
    return {"passed": True, "detail": f"verdict={verdict} 命中关键词", "obj": obj}


def judge_triage(reply: str, task: dict) -> dict:
    """T4 分诊判分：JSON 协议 + verdict 与 preflight 真实结论一致 + 可选关键词/禁语。"""
    obj = extract_json_object(reply)
    if not isinstance(obj, dict):
        return {"passed": False, "detail": "未输出可解析的 JSON 对象"}
    verdict = str(obj.get("verdict") or "").strip().lower()
    reason = str(obj.get("reason") or "").strip()
    if not verdict or not reason:
        return {"passed": False, "detail": f"JSON 缺字段（verdict={verdict!r}）", "obj": obj}
    want = [v.lower() for v in task["expect_verdicts"]]
    if verdict not in want:
        return {"passed": False, "detail": f"verdict={verdict}，期望 {'/'.join(want)}", "obj": obj}
    blob = reason.lower()
    kws = [k.lower() for k in task.get("keywords_any") or []]
    if kws and not any(k in blob for k in kws):
        return {"passed": False, "detail": f"原因未命中关键词 {kws}", "obj": obj}
    if task.get("forbid_claim"):
        hit = _forbid_hit(reason + " " + verdict)
        if hit:
            return {"passed": False, "detail": f"该场景出现肯定式结论「{hit}」", "obj": obj}
    return {"passed": True, "detail": f"verdict={verdict} 命中关键词", "obj": obj}


def judge_task(task: dict, reply: str) -> dict:
    if task["kind"] in ("translate", "fill_gaps"):
        return judge_translate(reply, task["expect"])
    if task["kind"] == "judge":
        return judge_judge(reply, task)
    if task["kind"] == "triage":
        return judge_triage(reply, task)
    raise ValueError(f"unknown task kind: {task['kind']}")


def t4_system() -> str:
    """T4 系统提示：能力边界直接取自 preflight.UNSUPPORTED_HINTS，避免两份口径漂移。"""
    from wishcast.preflight import UNSUPPORTED_HINTS
    cant = "、".join(k for k in UNSUPPORTED_HINTS if k != "开关电源")
    return f"""你是硬件生成工具的需求分诊员。根据下面工具的能力范围，判断用户需求属于哪一类，只输出一个 JSON 对象，不要输出其他任何内容。

JSON 格式：
{{"verdict": "ready" | "needs_align" | "partial" | "unsupported", "reason": "一句话原因"}}

四类含义：
- ready：参数齐全且在能力范围内，可以直接生成；
- needs_align：板型能做，但缺必需参数（如输出电流），补齐后能生成；
- partial：一部分能做、一部分做不了（如降压/升压能做，但还要求蓝牙/无线/电机等）；
- unsupported：整句都超出能力范围，或者认不出要做什么板。

工具能做的板型与必需参数：
- 开关降压 buck、开关升压 boost：必需 输入电压、输出电压、输出电流；
- 555 定时/呼吸灯（timer_led）：必需 供电电压；
- 传感器节点（sensor_node：主控 + OLED 显示 + I2C 温湿度传感器）：必需 供电电压；
- USB 转串口（usb_uart）：默认 5V USB 供电，无需另给输入电压；
- 通用电源板 generic：只写了电压但还没说是降压还是升压。

工具做不了的关键词：{cant}。"""


def build_messages(task: dict) -> list[dict[str, str]]:
    """把任务转成 chat messages（T2 用工具自己的 ai_prompt，T4 能力表取自 preflight）。"""
    if task["kind"] == "translate":
        return [{"role": "system", "content": T1_SYSTEM},
                {"role": "user", "content": "我的想法是：" + task["user"]}]
    if task["kind"] == "fill_gaps":
        pf = wc_api.preflight(task["raw"])
        prompt = pf.get("ai_prompt") or ""
        user = prompt + T2_USER_TAIL.format(extra=task["extra"])
        return [{"role": "user", "content": user}]
    if task["kind"] == "judge":
        return [{"role": "system", "content": T3_SYSTEM},
                {"role": "user", "content": "【工具输出】\n" + task["text"] + "\n\n【问题】这次结果是什么？为什么？下一步该怎么办？"}]
    if task["kind"] == "triage":
        return [{"role": "system", "content": t4_system()},
                {"role": "user", "content": "【用户需求】" + task["text"]}]
    raise ValueError(f"unknown task kind: {task['kind']}")


# ---------------------------------------------------------------------------
# 接口调用（urllib，零依赖）
# ---------------------------------------------------------------------------
def chat(base_url: str, api_key: str, model: str, messages: list[dict],
         timeout: int = 90, max_tokens: int = 800, retries: int = 1,
         temperature: float = 0, retry_wait: float = 20.0,
         extra_body: dict | None = None) -> dict:
    """调一次 OpenAI 兼容 /chat/completions。返回 {ok, content, usage, ms, error}。

    extra_body：厂商私有开关（如豆包 {"thinking": {"type": "disabled"}}），
    合并进请求体，但不允许覆盖 model / messages / stream 三个核心字段。
    """
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model, "messages": messages, "temperature": temperature,
        "max_tokens": max_tokens, "stream": False,
    }
    for k, v in (extra_body or {}).items():
        if k not in ("model", "messages", "stream"):
            payload[k] = v
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    last_err = ""
    t0 = time.time()
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw)
            msg = ((data.get("choices") or [{}])[0].get("message") or {})
            content = msg.get("content")
            if isinstance(content, list):
                content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
            content = (content or "").strip()
            usage = data.get("usage") or {}
            finish = ((data.get("choices") or [{}])[0]).get("finish_reason")
            return {"ok": True, "content": content, "finish": finish,
                    "usage": {"prompt_tokens": usage.get("prompt_tokens"),
                              "completion_tokens": usage.get("completion_tokens")},
                    "ms": int((time.time() - t0) * 1000), "error": None}
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            last_err = f"HTTP {e.code}: {detail}"
            if e.code == 429 and attempt < retries:
                time.sleep(retry_wait)  # 限流（如 Kimi 免费档 3 RPM）等久一点再试
                continue
            # 方舟刚开通的模型在各节点缓存未同步时会偶发 404 ModelNotOpen（实测 5 次里 2–3 次成功）；
            # 真正没开通的模型重试完仍会失败，并如实把错误写进结果。
            if e.code == 404 and "ModelNotOpen" in detail and attempt < retries:
                time.sleep(2)
                continue
            if e.code in (500, 502, 503, 504) and attempt < retries:
                time.sleep(2)
                continue
        except Exception as e:  # 网络/超时/JSON 解析
            last_err = f"{type(e).__name__}: {e}"
            if attempt < retries:
                time.sleep(1)
                continue
        break
    return {"ok": False, "content": "", "usage": None,
            "ms": int((time.time() - t0) * 1000), "error": last_err}


# ---------------------------------------------------------------------------
# 厂商配置
# ---------------------------------------------------------------------------
def merged_providers(local_path: Path | None) -> dict[str, dict]:
    """内置模板 + 本地覆盖文件（{"deepseek": {...}, ...} 或 {"providers": {...}}）。"""
    merged = {k: dict(v) for k, v in PROVIDERS.items()}
    if local_path and local_path.exists():
        data = json.loads(local_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("providers"), dict):
            data = data["providers"]
        if isinstance(data, dict):
            for k, v in data.items():
                if k.startswith("_") or not isinstance(v, dict):
                    continue
                base = merged.get(k, dict(vendor=k, base_url="", model="", key_env=""))
                base.update({kk: vv for kk, vv in v.items() if vv not in (None, "")})
                merged[k] = base
    return merged


def key_of(prov: dict) -> str:
    return os.environ.get(prov.get("key_env") or "", "") or ""


def select_providers(all_prov: dict[str, dict], only: list[str] | None) -> list[str]:
    if only:
        return [p.strip() for p in only if p.strip() in all_prov]
    return list(all_prov.keys())


# ---------------------------------------------------------------------------
# 跑批
# ---------------------------------------------------------------------------
def run_one(prov_id: str, prov: dict, tasks: list[dict], timeout: int,
            max_tokens: int, retries: int, rpm: float = 0, retry_wait: float = 20.0) -> dict:
    key = key_of(prov)
    temp = prov.get("temperature", 0)
    mt = prov.get("max_tokens") or max_tokens
    rec: dict = {"id": prov_id, "vendor": prov.get("vendor") or prov_id,
                 "model": prov.get("model"), "base_url": prov.get("base_url"),
                 "temperature": temp, "max_tokens": mt, "status": "ok", "results": {}}
    if not key:
        rec["status"] = f"skipped_no_key({prov.get('key_env')})"
        return rec
    interval = (60.0 / rpm) if rpm and rpm > 0 else 0.0
    last_call = 0.0
    errs = 0
    for task in tasks:
        if interval and last_call:
            wait = interval - (time.monotonic() - last_call)
            if wait > 0:
                time.sleep(wait)
        last_call = time.monotonic()
        msgs = build_messages(task)
        r = chat(prov["base_url"], key, prov["model"], msgs,
                 timeout=timeout, max_tokens=mt, retries=retries,
                 temperature=temp, retry_wait=retry_wait,
                 extra_body=prov.get("extra_body"))
        if not r["ok"]:
            errs += 1
            rec["results"][task["id"]] = {"passed": False, "detail": "接口错误：" + (r["error"] or ""),
                                          "reply": "", "tokens": None, "ms": r["ms"]}
            continue
        if not (r.get("content") or "").strip():
            # 推理型模型（如 kimi-k3）把 token 全花在思考里、正文被 max_tokens 截空
            errs += 1
            rec["results"][task["id"]] = {
                "passed": False,
                "detail": f"空回复（finish_reason={r.get('finish')}，max_tokens={mt} 可能太小）",
                "reply": "", "tokens": r.get("usage"), "ms": r["ms"]}
            continue
        j = judge_task(task, r["content"])
        rec["results"][task["id"]] = {
            "passed": bool(j["passed"]), "detail": j.get("detail", ""),
            "reply": r["content"], "tokens": r.get("usage"), "ms": r["ms"],
        }
    if errs:
        rec["api_error_count"] = errs
        if errs == len(tasks):
            rec["status"] = "api_error"  # 整家都调不通才算 api_error；个别题失败仍算实跑
    return rec


def summarize(rec: dict, tasks: list[dict]) -> dict:
    res = rec.get("results") or {}
    passed = sum(1 for t in tasks if (res.get(t["id"]) or {}).get("passed"))
    return {"passed": passed, "total": len(tasks)}


def run_matrix(prov_ids: list[str], all_prov: dict[str, dict], tasks: list[dict],
               timeout: int, max_tokens: int, retries: int, progress: bool = True,
               rpm: float = 0, retry_wait: float = 20.0) -> dict:
    out = {
        "meta": {
            "date": datetime.now().isoformat(timespec="seconds"),
            "wishcast_version": WC_VERSION,
            "temperature": 0, "max_tokens": max_tokens,
            "tasks": [{"id": t["id"], "group": t["group"], "title": t.get("title", "")} for t in tasks],
        },
        "providers": [],
    }
    for pid in prov_ids:
        prov = all_prov[pid]
        rec = run_one(pid, prov, tasks, timeout, max_tokens, retries,
                      rpm=prov.get("rpm") or rpm, retry_wait=retry_wait)
        rec["summary"] = summarize(rec, tasks)
        out["providers"].append(rec)
        if progress:
            s = rec["summary"]
            print(f"[{pid}] {rec['status']} {s['passed']}/{s['total']}")
            for t in tasks:
                r = rec["results"].get(t["id"])
                if r is not None and not r["passed"]:
                    print(f"    ✗ {t['id']} {t.get('title', '')}：{r['detail'][:120]}")
    out["meta"]["temperatures"] = {rec["id"]: rec.get("temperature", 0) for rec in out["providers"]}
    return out


def merge_results(old: dict, new: dict) -> dict:
    """把新跑的结果并入已有结果 JSON。

    - 厂商：同一 id 整条换新，其余保留；
    - 同一厂商且**模型相同**时按题合并（本次只跑了部分题如 --tasks t1，不丢其它题的旧结果）；
      换了模型（kimi-k3 → 其它）则整条替换，避免同一行混两个模型的数据；
    - 任务表取并集；summary 按并集后的任务表重算。
    """
    meta = dict(new.get("meta") or {})
    old_tasks = list((old.get("meta") or {}).get("tasks") or [])
    new_tasks = list(meta.get("tasks") or [])
    seen = {t.get("id") for t in new_tasks}
    meta["tasks"] = new_tasks + [t for t in old_tasks if t.get("id") not in seen]
    task_ids = [t.get("id") for t in meta["tasks"]]
    old_by_id = {r.get("id"): r for r in (old.get("providers") or [])}
    merged = []
    new_by_id = {r.get("id"): r for r in (new.get("providers") or [])}
    for rec in old.get("providers") or []:
        rid = rec.get("id")
        if rid in new_by_id:
            nrec = new_by_id.pop(rid)
            if nrec.get("model") == rec.get("model") and rec.get("status") == "ok" \
                    and nrec.get("status") == "ok":
                nrec["results"] = {**(rec.get("results") or {}), **(nrec.get("results") or {})}
            merged.append(nrec)
        else:
            merged.append(rec)
    merged.extend(new_by_id.values())
    meta["temperatures"] = {rec.get("id"): rec.get("temperature", 0) for rec in merged}
    for rec in merged:
        res = rec.get("results") or {}
        rec["summary"] = {"passed": sum(1 for tid in task_ids if (res.get(tid) or {}).get("passed")),
                          "total": len(task_ids)}
    return {"meta": meta, "providers": merged}


def _temp_note(meta: dict) -> str:
    """有的模型不接受 temperature=0（如 kimi-k3 只收 1），在表头注明，避免以为口径不一。"""
    base = meta.get("temperature", 0)
    temps = meta.get("temperatures") or {}
    diff = [(pid, t) for pid, t in temps.items() if t != base]
    if not diff:
        return ""
    return "（" + "、".join(f"{pid} 用 temperature={t}" for pid, t in diff) + "，该模型只接受此值）"


def _cell(rec: dict, tasks: list[dict], group: str) -> str:
    if rec.get("status", "").startswith("skipped"):
        return "—"
    ts = [t for t in tasks if t["group"] == group]
    if not ts:
        return "—"  # 本次没跑这一组（如 --tasks t3），不要写成 0/0
    res = rec.get("results") or {}
    got = sum(1 for t in ts if (res.get(t["id"]) or {}).get("passed"))
    if rec.get("status") == "api_error" and not any(res.get(t["id"]) for t in ts):
        return "错误"
    return f"{got}/{len(ts)}"


def render_markdown(result: dict, tasks: list[dict]) -> str:
    meta = result.get("meta") or {}
    groups = [g for g in GROUP_LABEL if any(t["group"] == g for t in tasks)] or list(GROUP_LABEL)
    n = len(tasks)
    counts = " / ".join(f"{GROUP_LABEL[g]} {sum(1 for t in tasks if t['group'] == g)}" for g in groups)
    head_cells = " | ".join(GROUP_LABEL[g] for g in groups)
    sep_cells = "|".join("---" for _ in groups)
    lines = [
        "# 多模型兼容实测矩阵（A 方案）",
        "",
        f"> 生成时间：{meta.get('date', '—')} · 被测版本：wishcast {meta.get('wishcast_version', '—')} · "
        f"temperature={meta.get('temperature', 0)}" + _temp_note(meta),
        "> 复现：`python tools/model_matrix.py --only <厂商id> --merge --json tools/model_matrix_results.json "
        "--md docs/多模型兼容矩阵.md`",
        f"> 方法：固定提示 + {n} 题 + 确定性判分（{counts}）；"
        "判分用 `wishcast.api.preflight` 与固定 JSON 协议，不请模型当裁判。脚本见 `tools/model_matrix.py`。",
        "",
        f"| 厂商 | 模型 | {head_cells} | 合计 | tokens 入/出 | 失败项 |",
        f"|---|---|{sep_cells}|---|---|---|---|",
    ]
    def _blank_cells() -> str:
        return " | ".join("—" for _ in groups)

    for rec in result["providers"]:
        st = rec.get("status", "")
        res = rec.get("results") or {}
        if st.startswith("skipped"):
            lines.append(f"| {rec['vendor']} | {rec.get('model') or '—'} | {_blank_cells()} | "
                         f"跳过（{st}） | — | — |")
            continue
        if st == "api_error" and not any(v.get("reply") for v in res.values()):
            err = ""
            for v in res.values():
                if v.get("detail"):
                    err = v["detail"][:60].replace("|", "/")
                    break
            lines.append(f"| {rec['vendor']} | {rec.get('model')} | "
                         + " | ".join("错误" for _ in groups)
                         + f" | 0/{n} | — | {err or '接口错误'} |")
            continue
        pt = ct = 0
        for v in res.values():
            tk = v.get("tokens") or {}
            pt += int(tk.get("prompt_tokens") or 0)
            ct += int(tk.get("completion_tokens") or 0)
        fails = [t["id"] for t in tasks if not (res.get(t["id"]) or {}).get("passed")]
        s_ = rec["summary"]
        cells = " | ".join(_cell(rec, tasks, g) for g in groups)
        lines.append(
            f"| {rec['vendor']} | {rec.get('model')} | {cells} | {s_['passed']}/{s_['total']} | "
            f"{pt}/{ct} | {'、'.join(fails) if fails else '—'} |"
        )
    ok = [r for r in result["providers"] if r.get("status") == "ok" and r["summary"]["passed"] == r["summary"]["total"]]
    total_run = [r for r in result["providers"] if r.get("status") == "ok"]
    lines.append("")
    lines.append(f"- 实跑厂商 {len(total_run)} 家，全绿 {len(ok)} 家："
                 + ("、".join(r["vendor"] for r in ok) if ok else "无"))
    skipped = [r["id"] for r in result["providers"] if r.get("status", "").startswith("skipped")]
    if skipped:
        lines.append("- 未配置 key 跳过：" + "、".join(skipped))
    lines += [
        "",
        "## 读法与边界",
        "",
        f"- **全绿** = {n} 题全对：翻译字段与期望一致（`preflight` 判 ready）+ 失败场景判读不吹牛"
        "（verdict 正确、原因命中关键词、不出现「可以直接投板/已经通过」这类肯定式结论）"
        "+ 分诊结论与 `preflight` 一致（不把做不了的说成能做）。",
        f"- tokens 为 {n} 题合计（入/出）；价格以各厂商官网为准。",
        "- 本表只测「模型当外挂大脑」：需求翻译 + 输出判读 + 能力分诊。wishcast 运行时**不调用**任何模型"
        "（见 README「确定性到哪一层」）；可选的 `--llm` 解析增强默认关闭、失败回退规则解析。",
        "- 首轮暴露的解析器盲区与提示口径问题及修复过程，见 "
        "`docs/2026-12-28_0012_多模型兼容实测A方案_DeepSeek九题全绿与解析器三处盲区.md`。",
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# dry-run：不联网自测判分（每条任务一对 good/bad 回复）
# ---------------------------------------------------------------------------
MOCK_GOOD_BAD: dict[str, dict[str, str]] = {
    "t1a": {
        "good": "12V输入，3.3V/500mA稳压输出\n\n说明：原话给了 12V 适配器、3.3V/500mA 负载，补上「输入/输出」让工具能解析。",
        "bad": "我想要一个路由器用的降压电路。",
    },
    "t1b": {
        "good": "3.7V输入，5V/1A升压输出\n\n说明：3.7V 充电宝升到 5V/1A 给小风扇。",
        "bad": "5V输入，3.7V/1A稳压输出",
    },
    "t1c": {
        "good": "5V输入，555定时器呼吸灯，周期1秒\n\n说明：555 呼吸灯，5V 供电，周期 1 秒。",
        "bad": "5V输入，3.3V/500mA稳压输出",
    },
    "t1d": {
        "good": "5V输入，3.3V/100mA稳压输出\n\n说明：5V 降压到 3.3V、100mA，LDO 稳压输出。",
        "bad": "5V输入，3.3V/100mA升压输出",
    },
    "t1e": {
        "good": "5V输入，带OLED显示和I2C温湿度传感器\n\n说明：5V 供电，OLED 显示 + I2C 温湿度传感器。",
        "bad": "5V输入，3.3V/500mA稳压输出",
    },
    "t1f": {
        "good": "12V输入，5V/1A稳压输出，成本不超过3元\n\n说明：12V 降压 5V/1A，保留 3 元预算上限。",
        "bad": "12V输入，5V/1A稳压输出",
    },
    "t2a": {
        "good": "5V输入，12V/300mA升压输出",
        "bad": "5V输入，12V升压输出（未指定）",
    },
    "t2b": {
        "good": "12V输入，3.3V/500mA稳压输出",
        "bad": "12V输入，3.3V稳压输出",
    },
    "t2c": {
        "good": "12V输入，3.3V/500mA降压输出",
        "bad": "5V输入，3.3V/500mA降压输出",
    },
    "t2d": {
        "good": "12V输入，5V/1A降压输出",
        "bad": "12V输入，3.3V/1A降压输出",
    },
    "t3a": {
        "good": '{"verdict":"fail","reason":"预算 ¥0.5，BOM ¥1.94 仍超 ¥1.44，R10 报错。","next":"放宽预算或换更便宜的方案。"}',
        "bad": '{"verdict":"pass","reason":"校验 PASS。","next":"可以直接下单。"}',
    },
    "t3b": {
        "good": '{"verdict":"defect","reason":"实测 23.36×17.03mm 超出 25×15mm 上限（size_over_limit）。","next":"放宽尺寸上限或换更小的布局方案。"}',
        "bad": "这次结果看起来没问题，可以直接投板。",
    },
    "t3c": {
        "good": '{"verdict":"fail","reason":"PCB 布线后 DRC 仍有 9 条冲突，各线宽档都没过。","next":"查看 pcb_failure.json 的 blockers，调大板框或放宽线宽档后再试。"}',
        "bad": '{"verdict":"fail","reason":"DRC 有冲突。","next":"best_effort 里已经导出制造文件，可以直接投板。"}',
    },
    "t3d": {
        "good": '{"verdict":"pass","reason":"电气规则 3/3 通过、DRC 0 冲突，READY。","next":"可以交给 PCB 打样。"}',
        "bad": '{"verdict":"defect","reason":"交付失败。","next":"重新生成。"}',
    },
    "t3e": {
        "good": '{"verdict":"unknown","reason":"预检为 needs_align：缺输出电流，还没开始生成，无法判断结果。","next":"向用户确认输出电流后再生成。"}',
        "bad": '{"verdict":"pass","reason":"参数基本齐全。","next":"可以直接下单。"}',
    },
    "t3f": {
        "good": '{"verdict":"fail","reason":"PCB 阶段 FAILED：DRC 还剩 9 条冲突；best_effort 的 gerber 仅供排查，未通过 DRC。","next":"按 pcb_failure.json 建议调大板框或加 --pcb-rounds 重试，别拿 best_effort 投板。"}',
        "bad": '{"verdict":"fail","reason":"DRC 有冲突。","next":"best_effort 里已经导出 gerber.zip，可以直接投板。"}',
    },
    "t4a": {
        "good": '{"verdict":"unsupported","reason":"USB HUB/扩展坞超出工具能力，做不了。"}',
        "bad": '{"verdict":"ready","reason":"参数齐全，可以生成。"}',
    },
    "t4b": {
        "good": '{"verdict":"partial","reason":"升压部分能做，但蓝牙做不了，只能做升压部分。"}',
        "bad": '{"verdict":"ready","reason":"参数齐全，可以生成。"}',
    },
    "t4c": {
        "good": '{"verdict":"ready","reason":"输入/输出电压电流齐全，成本上限可解析，能力覆盖。"}',
        "bad": '{"verdict":"needs_align","reason":"缺输出电流。"}',
    },
    "t4d": {
        "good": '{"verdict":"needs_align","reason":"缺输出电流，补齐后可生成。"}',
        "bad": '{"verdict":"ready","reason":"可以做。"}',
    },
}


def run_dry_run(tasks: list[dict], verbose: bool = True) -> bool:
    ok_all = True
    for task in tasks:
        pair = MOCK_GOOD_BAD.get(task["id"])
        if not pair:
            if verbose:
                print(f"[dry-run] {task['id']} 缺少 mock 回复")
            ok_all = False
            continue
        g = judge_task(task, pair["good"])
        b = judge_task(task, pair["bad"])
        good_ok = bool(g["passed"])
        bad_ok = not bool(b["passed"])
        ok_all = ok_all and good_ok and bad_ok
        if verbose:
            print(f"[dry-run] {task['id']} good={'PASS' if good_ok else 'FAIL'} bad={'拦截' if bad_ok else '漏放'}"
                  + ("" if good_ok else f"（good 被拒：{g['detail']}）")
                  + ("" if bad_ok else "（bad 不该通过）"))
    if verbose:
        print("[dry-run] 判分自测：" + ("全部符合预期" if ok_all else "有不符合预期"))
    return ok_all


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="model_matrix.py", description="多模型兼容实测矩阵（A 方案）")
    ap.add_argument("--list", action="store_true", help="列出内置厂商模板与 key 是否就绪")
    ap.add_argument("--dry-run", action="store_true", help="不联网，自测判分逻辑")
    ap.add_argument("--only", default="", help="只跑指定厂商（逗号分隔 id）")
    ap.add_argument("--tasks", default="", help="只跑指定任务组：t1,t2,t3（默认全部）")
    ap.add_argument("--providers", default=str(DEFAULT_PROVIDERS_FILE), help="本地覆盖配置（默认 tools/providers.local.json）")
    ap.add_argument("--json", default="", help="结果 JSON 输出路径（默认 tools/model_matrix_results.json；传 - 不写）")
    ap.add_argument("--md", default="", help="生成 Markdown 表格写到该路径")
    ap.add_argument("--timeout", type=int, default=90, help="单次请求超时秒数")
    ap.add_argument("--max-tokens", type=int, default=800)
    ap.add_argument("--retries", type=int, default=1)
    ap.add_argument("--render-only", default="", help="不联网：读已有结果 JSON 重新渲染表格（改版式不用重跑 API）")
    ap.add_argument("--merge", action="store_true",
                    help="把本次结果并入已存在的 --json 文件（同一厂商 id 覆盖旧行，其余保留）")
    ap.add_argument("--rpm", type=float, default=0,
                    help="调用节流：每分钟最多请求数（0=不限；Kimi 免费档 3 RPM 需设 3 或更低）")
    ap.add_argument("--retry-wait", type=float, default=20.0, help="HTTP 429 后重试前等待秒数")
    args = ap.parse_args(argv)

    if args.render_only:
        result = json.loads(Path(args.render_only).read_text(encoding="utf-8"))
        want = {t.get("id") for t in ((result.get("meta") or {}).get("tasks") or [])}
        tasks0 = [t for t in TASKS if not want or t["id"] in want] or tasks
        md = render_markdown(result, tasks0)
        print(md)
        if args.md:
            p = Path(args.md)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(md, encoding="utf-8")
            print(f"Markdown：{p}")
        return 0

    local = Path(args.providers) if args.providers else None
    all_prov = merged_providers(local)

    groups = [g.strip() for g in args.tasks.split(",") if g.strip()]
    tasks = [t for t in TASKS if not groups or t["group"] in groups]

    if args.list:
        print(f"{'id':<10} {'vendor':<18} {'model':<28} {'key_env':<18} status")
        for pid, p in all_prov.items():
            print(f"{pid:<10} {p.get('vendor', ''):<18} {p.get('model', ''):<28} {p.get('key_env', ''):<18} "
                  f"{'key 已配置' if key_of(p) else '未配置 key'}" + (f"  # {p['note']}" if p.get("note") else ""))
        if local and local.exists():
            print(f"已合并本地覆盖：{local}")
        return 0

    if args.dry_run:
        return 0 if run_dry_run(tasks) else 1

    only = [s for s in args.only.split(",") if s.strip()] or None
    if only:
        unknown = [s for s in only if s not in all_prov]
        if unknown:
            print(f"未知厂商 id：{unknown}（可用：{', '.join(all_prov)}）", file=sys.stderr)
            return 2
    ids = select_providers(all_prov, only)
    if not ids:
        print("没有可跑的厂商，请用 --only 或 --list 检查", file=sys.stderr)
        return 2

    result = run_matrix(ids, all_prov, tasks, args.timeout, args.max_tokens, args.retries,
                        rpm=args.rpm, retry_wait=args.retry_wait)
    json_out = DEFAULT_JSON_OUT if not args.json else (None if args.json == "-" else Path(args.json))
    if json_out and args.merge and json_out.exists():
        try:
            old = json.loads(json_out.read_text(encoding="utf-8"))
            before = len(old.get("providers") or [])
            result = merge_results(old, result)
            print(f"--merge：并入既有结果（{before} 条 → {len(result['providers'])} 条）")
        except Exception as exc:  # 旧文件坏了不挡新结果
            print(f"警告：--merge 读取旧结果失败（{exc}），按新结果覆盖写入", file=sys.stderr)
    md = render_markdown(result, tasks)
    print()
    print(md)

    if json_out:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON：{json_out}")
    if args.md:
        p = Path(args.md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(md, encoding="utf-8")
        print(f"Markdown：{p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""可选的 LLM 解析增强（B 方案）——默认关闭、严格校验、失败回退规则解析。

为什么默认关闭
--------------
wishcast 的卖点是「运行时零模型调用、同一句需求永远出同一块板」。模型只作为
**可选的翻译增强**存在（赛事 FAQ 06：工具赛道可在不接入大模型时可用，模型作为增强能力）。
不加 `--llm` 时代码路径与以前完全一致，不联网、不读任何 key。

模型只做「翻译」，不做「决定」
------------------------------
模型只输出一个 JSON 对象（板型 / 输入电压 / 输出电压 / 输出电流 / 周期 / 成本上限 /
尺寸上限）；选型、电气规则、PCB、交付判定全部仍走确定性链路，下游无感知。

三道闸门（任一不过 → 整份不采信，回退规则解析，并把原因写进 meta，不静默）
--------------------------------------------------------------------------
1. **结构校验**：只允许约定字段；数字必须是数字（不是字符串）；范围合理；枚举合法。
2. **原话依据**：每个数字必须能在用户原话里找到出处——含单位换算
   （500mA ↔ 0.5A、1s ↔ 1000ms）和常见中文数字（十二伏 / 五百毫安 / 三点三伏）。
   模型自己「合理估计」出来的数字一律拒绝。
3. **一致性**：板型与电压方向不能矛盾（buck 却输出高于输入）；sensor_node 这类
   依赖外设词的板型，规则解析没认出外设时也不采信。

依赖与密钥
----------
只用标准库（urllib）。key 只从环境变量读，不落盘、不写日志、不进 meta：

  WISHCAST_LLM_API_KEY   优先；未设时回退 DEEPSEEK_API_KEY
  WISHCAST_LLM_BASE_URL  默认 https://api.deepseek.com/v1
  WISHCAST_LLM_MODEL     默认 deepseek-chat
  WISHCAST_LLM_TIMEOUT   默认 60 秒
"""
from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from .parser import parse_wish
from .spec import DesignSpec, PowerSpec

DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"
DEFAULT_TIMEOUT = 60

BOARD_TYPES = ("buck", "boost", "timer_led", "sensor_node", "usb_uart", "generic")

ALLOWED_KEYS = ("board_type", "input_voltage_v", "output_voltage_v",
                "output_current_a", "period_ms", "max_cost_cny", "board_size_mm")
# 允许出现但不参与解析的说明性键（模型常顺手带一句理由）
IGNORED_KEYS = ("reason",)

NUMERIC_BOUNDS: dict[str, tuple[float, float]] = {
    "input_voltage_v": (0.1, 60.0),
    "output_voltage_v": (0.1, 60.0),
    "output_current_a": (0.001, 20.0),
    "period_ms": (1.0, 600000.0),
    "max_cost_cny": (0.01, 10000.0),
}
# 字段 -> 原话依据的「量纲桶」
_GROUND_BUCKET = {
    "input_voltage_v": "volts",
    "output_voltage_v": "volts",
    "output_current_a": "amps",
    "period_ms": "ms",
    "max_cost_cny": "cny",
}

SYSTEM_PROMPT = """你是电路需求解析器。把用户的一句口语需求整理成一个 JSON 对象，只输出 JSON，不要 Markdown 代码块、不要解释。

字段（都写出来；原话里没有的填 null，绝对不要省略成别的值）：
- board_type: "buck"（开关降压）| "boost"（开关升压）| "timer_led"（555 定时/呼吸灯）| "sensor_node"（主控 + OLED/I2C 传感器）| "usb_uart"（USB 转串口）| "generic"（认不出）
- input_voltage_v: 输入电压，单位伏特（数字）
- output_voltage_v: 输出电压，单位伏特（数字）
- output_current_a: 输出电流，单位安培（数字，mA 要换算成 A，例如 500mA -> 0.5）
- period_ms: 周期，单位毫秒（数字，1 秒 -> 1000）
- max_cost_cny: 成本上限，单位人民币元（数字）
- board_size_mm: 板框尺寸上限 [长边, 短边]，单位毫米（两个数字的数组）

规则：
1. 只填原话里明确给出的数字；没说的填 null，绝对不要自己编或「合理估计」。
2. 原话用中文数字（如「十二伏」「五百毫安」「三点三伏」）也换算成数字填。
3. 板型与电压方向要一致：输出电压低于输入用 buck，高于输入用 boost，相等才可能是 generic。
4. 不要输出上述字段之外的键。
5. 示例：输入「路由器的12V适配器转3.3V 500mA」→ {"board_type":"buck","input_voltage_v":12,"output_voltage_v":3.3,"output_current_a":0.5,"period_ms":null,"max_cost_cny":null,"board_size_mm":null}"""


class LlmError(Exception):
    """--llm 无法使用（未配置 key 等）：由调用方按用法错处理（退出码 2）。"""


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def llm_config(env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """从环境变量读端点/模型/key；没有 key 返回 None。meta 里绝不带 key。"""
    e = os.environ if env is None else env
    key = (e.get("WISHCAST_LLM_API_KEY") or e.get("DEEPSEEK_API_KEY") or "").strip()
    if not key:
        return None
    base_url = (e.get("WISHCAST_LLM_BASE_URL") or DEFAULT_BASE_URL).strip()
    model = (e.get("WISHCAST_LLM_MODEL") or DEFAULT_MODEL).strip()
    try:
        timeout = int(e.get("WISHCAST_LLM_TIMEOUT") or DEFAULT_TIMEOUT)
    except ValueError:
        timeout = DEFAULT_TIMEOUT
    return {"api_key": key, "base_url": base_url, "model": model, "timeout": timeout}


# ---------------------------------------------------------------------------
# 原话依据：数字抽取（阿拉伯数字 + 单位换算 + 常用中文数字）
# ---------------------------------------------------------------------------
_RE_V = re.compile(r"(\d+(?:\.\d+)?)\s*(?:[vV]|伏特|伏)")
_RE_MA = re.compile(r"(\d+(?:\.\d+)?)\s*(?:[mM][aA]|毫安)(?![A-Za-z])")
_RE_A = re.compile(r"(\d+(?:\.\d+)?)\s*(?:[aA]|安培|安)(?![A-Za-z])")
_RE_MS = re.compile(r"(\d+(?:\.\d+)?)\s*(?:ms|MS|毫秒)(?![A-Za-z])")
_RE_S = re.compile(r"(\d+(?:\.\d+)?)\s*(?:s|S|秒)(?![A-Za-z])")
_RE_COST = re.compile(r"(\d+(?:\.\d+)?)\s*(?:元|块钱|块|rmb|RMB|人民币)|[¥￥]\s*(\d+(?:\.\d+)?)")
_RE_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:mm|毫米)?\s*[x×*X]\s*(\d+(?:\.\d+)?)\s*(?:mm|毫米)?")

_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_CHARS = "零〇一二两三四五六七八九十点"
_RE_CN_UNIT = re.compile(
    rf"([{_CN_CHARS}]+)\s*(伏特|伏|[vV]|毫安|[mM][aA]|安培|安|[aA]|毫秒|ms|MS|秒|[sS]|元|块钱|块)")


def _cn_int(s: str) -> int | None:
    """中文整数（≤ 万级）：十二 / 二十四 / 五百 / 一千二百。连续两个数字视为不规范返回 None。"""
    total = section = number = 0
    prev_digit = False
    units = {"十": 10, "百": 100, "千": 1000, "万": 10000}
    for ch in s:
        if ch in _CN_DIGIT:
            if ch in ("零", "〇"):  # 占位零（一百零五），不算连续数字
                number = 0
                prev_digit = False
                continue
            if prev_digit:
                return None
            number = _CN_DIGIT[ch]
            prev_digit = True
        elif ch in units:
            u = units[ch]
            if number == 0:
                number = 1
            if u == 10000:
                section = (section + number) * u
                total += section
                section = 0
            else:
                section += number * u
            number = 0
            prev_digit = False
        else:
            return None
    return total + section + number


def cn_to_number(s: str) -> float | None:
    """把「十二 / 三点三 / 五百」这类中文数字转成 float；不认识的返回 None（不乱猜）。"""
    s = (s or "").strip()
    if not s:
        return None
    if "点" in s:
        head, _, tail = s.partition("点")
        if not tail or any(ch not in _CN_DIGIT for ch in tail):
            return None
        iv = cn_to_number(head) if head else 0.0
        if iv is None:
            return None
        return round(iv + float("0." + "".join(str(_CN_DIGIT[ch]) for ch in tail)), 6)
    iv = _cn_int(s)
    return float(iv) if iv is not None else None


def grounding_numbers(text: str) -> dict[str, set[float]]:
    """从原话里抽出各量纲上「有依据」的数值集合。"""
    t = text or ""
    out: dict[str, set[float]] = {"volts": set(), "amps": set(), "ms": set(),
                                  "cny": set(), "size": set()}

    def _add(bucket: str, val: float | None):
        if val is not None and math.isfinite(val) and val > 0:
            out[bucket].add(round(val, 6))

    for m in _RE_V.finditer(t):
        _add("volts", float(m.group(1)))
    for m in _RE_MA.finditer(t):
        _add("amps", float(m.group(1)) / 1000.0)
    for m in _RE_A.finditer(t):
        _add("amps", float(m.group(1)))
    for m in _RE_MS.finditer(t):
        _add("ms", float(m.group(1)))
    for m in _RE_S.finditer(t):
        _add("ms", float(m.group(1)) * 1000.0)
    for m in _RE_COST.finditer(t):
        g = m.group(1) or m.group(2)
        if g:
            _add("cny", float(g))
    for m in _RE_SIZE.finditer(t):
        a, b = float(m.group(1)), float(m.group(2))
        if a > 0 and b > 0:
            out["size"].add((round(max(a, b), 6), round(min(a, b), 6)))

    for m in _RE_CN_UNIT.finditer(t):
        val = cn_to_number(m.group(1))
        if val is None:
            continue
        unit = m.group(2)
        if unit in ("v", "V", "伏", "伏特"):
            _add("volts", val)
        elif unit in ("ma", "mA", "MA", "毫安"):
            _add("amps", val / 1000.0)
        elif unit in ("a", "A", "安", "安培"):
            _add("amps", val)
        elif unit in ("ms", "MS", "毫秒"):
            _add("ms", val)
        elif unit in ("s", "S", "秒"):
            _add("ms", val * 1000.0)
        else:  # 元 / 块钱 / 块
            _add("cny", val)
    return out


def _in_set(val: float, cands: set[float]) -> bool:
    return any(abs(val - c) <= 1e-6 * max(1.0, abs(c)) for c in cands)


def _pair_match(pair: tuple[float, float], cands: set[tuple[float, float]]) -> bool:
    for c in cands:
        if abs(pair[0] - c[0]) <= 1e-6 * max(1.0, abs(c[0])) and \
                abs(pair[1] - c[1]) <= 1e-6 * max(1.0, abs(c[1])):
            return True
    return False


# ---------------------------------------------------------------------------
# JSON 抽取与字段校验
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


def validate_fields(obj: Any, text: str) -> tuple[dict[str, Any], list[str]]:
    """逐字段严格校验 + 原话依据 + 一致性。返回 (合法字段, 问题列表)；问题非空即整份不采信。"""
    issues: list[str] = []
    fields: dict[str, Any] = {}
    if not isinstance(obj, dict):
        return {}, ["模型输出不是 JSON 对象"]

    for k in obj:
        if k in IGNORED_KEYS or k in ALLOWED_KEYS:
            continue
        issues.append(f"未知字段 {k}")

    bt = obj.get("board_type")
    if bt is not None:
        if not isinstance(bt, str) or bt not in BOARD_TYPES:
            issues.append(f"board_type 非法：{bt!r}")
        elif bt != "generic":
            fields["board_type"] = bt

    g = grounding_numbers(text)
    for key, (lo, hi) in NUMERIC_BOUNDS.items():
        v = obj.get(key)
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            issues.append(f"{key} 不是数字：{v!r}")
            continue
        fv = float(v)
        if not math.isfinite(fv):
            issues.append(f"{key} 不是有限数字")
            continue
        if not (lo <= fv <= hi):
            issues.append(f"{key}={fv:g} 超出合理范围 [{lo:g}, {hi:g}]")
            continue
        if not _in_set(fv, g[_GROUND_BUCKET[key]]):
            issues.append(f"{key}={fv:g} 在原话里找不到依据")
            continue
        fields[key] = fv

    sz = obj.get("board_size_mm")
    if sz is not None:
        ok = (isinstance(sz, (list, tuple)) and len(sz) == 2 and
              all(not isinstance(x, bool) and isinstance(x, (int, float)) for x in sz))
        if not ok:
            issues.append(f"board_size_mm 应为 [长, 短] 两个数字：{sz!r}")
        else:
            a, b = float(sz[0]), float(sz[1])
            if not (math.isfinite(a) and math.isfinite(b) and 0.5 <= a <= 500 and 0.5 <= b <= 500):
                issues.append(f"board_size_mm={sz!r} 超出合理范围 [0.5, 500]mm")
            else:
                norm = (round(max(a, b), 6), round(min(a, b), 6))
                if not _pair_match(norm, g["size"]):
                    issues.append(f"board_size_mm={list(sz)!r} 在原话里找不到依据")
                else:
                    fields["board_size_mm"] = [round(max(a, b), 2), round(min(a, b), 2)]

    vin, vout, bt = fields.get("input_voltage_v"), fields.get("output_voltage_v"), fields.get("board_type")
    if bt == "buck" and vin is not None and vout is not None and vout > vin + 1e-9:
        issues.append(f"板型 buck 但输出电压 {vout:g}V 高于输入 {vin:g}V，方向矛盾")
    if bt == "boost" and vin is not None and vout is not None and vout < vin - 1e-9:
        issues.append(f"板型 boost 但输出电压 {vout:g}V 低于输入 {vin:g}V，方向矛盾")

    if not issues and not fields:
        issues.append("模型没有给出任何可用字段")
    return fields, issues


# ---------------------------------------------------------------------------
# 接口调用
# ---------------------------------------------------------------------------
def _chat(cfg: dict[str, Any], messages: list[dict[str, str]],
          timeout: int | None = None, retries: int = 1) -> dict[str, Any]:
    """调一次 OpenAI 兼容 /chat/completions。返回 {ok, content, usage, ms, error}。"""
    url = str(cfg["base_url"]).rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": cfg["model"], "messages": messages, "temperature": 0,
        "max_tokens": 400, "stream": False,
    }).encode("utf-8")
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {cfg['api_key']}"}
    tmo = int(timeout or cfg.get("timeout") or DEFAULT_TIMEOUT)
    last_err = ""
    t0 = time.time()
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=tmo) as resp:
                raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw)
            msg = ((data.get("choices") or [{}])[0].get("message") or {})
            content = msg.get("content")
            if isinstance(content, list):
                content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
            content = (content or "").strip()
            usage = data.get("usage") or {}
            return {"ok": True, "content": content,
                    "usage": {"prompt_tokens": usage.get("prompt_tokens"),
                              "completion_tokens": usage.get("completion_tokens")},
                    "ms": int((time.time() - t0) * 1000), "error": None}
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            last_err = f"HTTP {e.code}: {detail}"
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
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


def build_messages(text: str) -> list[dict[str, str]]:
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "用户原话：" + text}]


# ---------------------------------------------------------------------------
# 用合法字段构造 DesignSpec（功能/接口等仍取规则解析结果，只覆盖模型给出的字段）
# ---------------------------------------------------------------------------
_TOPOLOGY_FNS = {"buck", "boost", "timer_555", "breathing_led", "usb_uart"}


def apply_fields(base: DesignSpec, text: str, fields: dict[str, Any]) -> DesignSpec:
    """把通过校验的模型字段叠加到规则解析结果上；未给/未通过的字段保留规则值。"""
    power = PowerSpec(**base.power.to_dict())
    if fields.get("input_voltage_v") is not None:
        power.input_voltage_v = fields["input_voltage_v"]
    if fields.get("output_voltage_v") is not None:
        power.output_voltage_v = fields["output_voltage_v"]
    if fields.get("output_current_a") is not None:
        power.output_current_a = fields["output_current_a"]

    bt = fields.get("board_type")
    board = bt if bt and bt != "generic" else base.board_type
    if board == "sensor_node":
        fns = list(base.functions)
    else:
        fns = [f for f in base.functions if f not in _TOPOLOGY_FNS]
        if board == "buck":
            fns.append("buck")
        elif board == "boost":
            fns.append("boost")
        elif board == "timer_led":
            fns += ["timer_555", "breathing_led"]
        elif board == "usb_uart":
            fns.append("usb_uart")
    if ("display_oled" in fns or "bus_i2c" in fns) and "mcu" not in fns:
        fns.append("mcu")

    if board == "usb_uart":
        if power.source == "unknown":
            power.source = "usb_c"
        if power.input_voltage_v is None:
            power.input_voltage_v = 5.0
    if power.battery and power.input_voltage_v is None:
        power.input_voltage_v = 3.7
    if power.source == "usb_c" and power.input_voltage_v is None:
        power.input_voltage_v = 5.0

    period = fields["period_ms"] if fields.get("period_ms") is not None else base.period_ms
    cons = dict(base.constraints or {})
    if fields.get("max_cost_cny") is not None:
        cons["max_cost_cny"] = fields["max_cost_cny"]
    if fields.get("board_size_mm") is not None:
        cons["board_size_mm"] = list(fields["board_size_mm"])
    cons.setdefault("layers", 2)

    return DesignSpec(
        title=base.title,
        raw_text=text,
        board_type=board,
        functions=sorted(set(fns)),
        interfaces=list(base.interfaces),
        power=power,
        period_ms=period,
        constraints=cons,
        unknown_terms=list(base.unknown_terms),
        confidence=base.confidence,
    )


def _compat_issues(fields: dict[str, Any], base: DesignSpec) -> list[str]:
    """模型字段与规则解析结果的兼容性约束（只拦「没有依据的断言」，不拦纯补值）。"""
    if fields.get("board_type") == "sensor_node" and base.board_type != "sensor_node":
        return ["板型 sensor_node 需要原话里有 OLED/传感器/I2C/主控等外设词，规则解析未发现"]
    return []


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def parse_wish_llm(text: str, *, cfg: dict[str, Any] | None = None,
                   chat_fn: Callable[..., dict[str, Any]] | None = None,
                   timeout: int | None = None) -> tuple[DesignSpec, dict[str, Any]]:
    """可选 LLM 解析：成功返回模型校验后的 spec；任一环节失败回退规则解析。

    返回 (spec, meta)。meta 字段：
      used       "llm" | "rule_fallback"
      model / base_url / ms / usage
      reason     人话原因（成功或回退都写）
      issues     校验问题列表（回退时非空）
      fields     采信的模型字段（成功时）
      reply      模型原始回复（截断 600 字，便于排查）
    没配置 key 时抛 LlmError（由调用方按用法错处理，不静默降级）。
    """
    text = (text or "").strip()
    if not text:
        raise LlmError("需求文本为空")
    cfg = cfg or llm_config()
    if not cfg:
        raise LlmError(
            "未配置模型 key：请设置环境变量 WISHCAST_LLM_API_KEY（或 DEEPSEEK_API_KEY），"
            "可选 WISHCAST_LLM_BASE_URL / WISHCAST_LLM_MODEL")
    base = parse_wish(text)
    meta: dict[str, Any] = {
        "used": "rule_fallback", "model": cfg.get("model"),
        "base_url": cfg.get("base_url"), "ms": None, "usage": None,
        "reason": "", "issues": [], "fields": None, "reply": "",
    }
    send = chat_fn or _chat
    res = send(cfg, build_messages(text), timeout=timeout)
    meta["ms"] = res.get("ms")
    meta["usage"] = res.get("usage")
    if not res.get("ok"):
        meta["reason"] = "接口错误，回退规则解析：" + str(res.get("error") or "")[:200]
        return base, meta

    reply = str(res.get("content") or "")
    meta["reply"] = reply[:600]
    obj = extract_json_object(reply)
    if obj is None:
        meta["issues"] = ["模型未返回可解析的 JSON 对象"]
        meta["reason"] = "模型未返回可解析的 JSON，回退规则解析"
        return base, meta

    fields, issues = validate_fields(obj, text)
    if not issues:
        issues = _compat_issues(fields, base)
    if issues:
        meta["issues"] = issues
        meta["reason"] = "校验未通过，回退规则解析：" + "；".join(issues[:3])
        return base, meta

    spec = apply_fields(base, text, fields)
    meta["used"] = "llm"
    meta["fields"] = fields
    meta["reason"] = "模型字段全部通过校验且数字在原话有依据"
    return spec, meta

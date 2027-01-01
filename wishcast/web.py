"""本地 Web 前端（P0-3 最小版）：单页应用 + 标准库 HTTP 服务。

为什么不用框架：运行时零第三方依赖是项目承诺（`pyproject.toml` 里
`dependencies = []`），前后端都用标准库，装完直接 `python -m wishcast.web`
打开浏览器就能试。

端点（前端对接契约见 README「需求预检（前端对接契约）」）：

  GET  /                              单页应用（wishcast/webui/index.html）
  GET  /api/health                    {ok, version, runs_dir}
  POST /api/preflight  {wish}         预检 JSON（ready/needs_align/partial/unsupported）
  POST /api/generate   {wish, backend?="lceda", pcb?=true, out?, from_job?} -> {job}
                                      from_job：在上一版任务上按口语追改（输出改成 5V 等），
                                      Python 把口语合进上一版参数后重新生成一版；
                                      离线 mock 走 CLI `--revise-from` 增量改版，真机整板重出
  GET  /api/job/<id>                  进度 / 日志 / 结果（轮询）
  GET  /api/job/<id>/artifact?name=   读取该次产物目录里的文件（防目录穿越；&download=1 强制下载）
  POST /api/job/<id>/open-dir         在系统文件管理器里打开该次产物目录

为什么 `generate` 走子进程而不是进程内调 `api.generate`：

  lceda 真机一次 1~3 分钟，期间进度打在 stderr（`backends._progress` 带
  flush=True）。进程内调用会被 `api.generate` 的 `redirect_stdout` 整段攒到结束
  才拿到，前端只能干等；子进程逐行读才能把"到了哪一步、跑了多久"实时推给页面。
  另一个好处是 EDA 进程崩了只会带倒子进程，不会把服务本身带死 —— 结果从落盘
  的 `delivery.json` 读，和 CLI / SDK 永远是同一份口径（`api._read_result`）。
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from . import __version__

_PKG_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _PKG_DIR.parent
_UI_HTML = _PKG_DIR / "webui" / "index.html"

_BACKENDS = ("lceda", "mock")
_MAX_LOG_LINES = 4000
_MAX_BODY = 64 * 1024

_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


# ---------------------------------------------------------------- 任务与落盘


def _default_runs_dir() -> Path:
    """默认跑批目录放在仓库 `out/web_runs`（`.gitignore` 已忽略，且在 D 盘）。

    可用 `WISHCAST_WEB_RUNS` 覆盖；不写系统 temp —— 那会落到 C 盘用户目录。
    """
    env = os.environ.get("WISHCAST_WEB_RUNS", "").strip()
    if env:
        return Path(env)
    return _REPO_ROOT / "out" / "web_runs"


def _list_files(out_dir: Path, limit: int = 200) -> list[str]:
    out: list[str] = []
    if not out_dir.is_dir():
        return out
    for p in sorted(out_dir.rglob("*")):
        if p.is_file():
            out.append(p.relative_to(out_dir).as_posix())
            if len(out) >= limit:
                break
    return out


def _collect_result(out_dir: Path, code: int, log_text: str) -> dict[str, Any]:
    """从落盘读回结构化结果（复用 api._read_result，口径与 SDK 一致）再加前端要的几项。"""
    from .api import _read_result

    res = _read_result(out_dir, code, log_text)
    eda = res.get("eda") if isinstance(res.get("eda"), dict) else {}
    res["spice"] = eda.get("spice_check")
    res["archive_check"] = eda.get("pcb_archive_check")
    # 真实板图优先（lceda 后端的 pcb 阶段抓的 board_preview.png），mock 的示意图兜底
    if (out_dir / "board_preview.png").is_file():
        res["preview"] = "board_preview.png"
    elif (out_dir / "board_preview.svg").is_file():
        res["preview"] = "board_preview.svg"
    else:
        res["preview"] = None
    res["files"] = _list_files(out_dir)
    # 立创编号以 EDA 侧定位结果为准（bom_effective.json 里部分行 lcsc 为 null，
    # 真正按值+封装查到的编号写在 bom_lcsc.json：ref -> lcsc）
    lcsc_map: dict[str, str] = {}
    for row in _read_json_list(out_dir / "bom_lcsc.json"):
        if isinstance(row, dict) and row.get("ref") and row.get("lcsc"):
            lcsc_map[str(row["ref"])] = str(row["lcsc"])
    res["lcsc_map"] = lcsc_map
    # 改版信息（--revise-from 的产物）：前端用它展示"这一版只动了哪几颗、其余不变"
    rev_rep = _read_json_obj(out_dir / "revision_report.json")
    rev_plan = _read_json_obj(out_dir / "revision_plan.json")
    if rev_rep or rev_plan:
        sub = rev_plan.get("subgraph") if isinstance(rev_plan.get("subgraph"), dict) else {}
        res["revision"] = {
            "verdict": rev_rep.get("verdict") or rev_plan.get("verdict"),
            "changed_refs": rev_rep.get("changed_refs") or sub.get("changed_refs") or [],
            "reused_refs": rev_rep.get("reused_refs") or sub.get("preserved_refs") or [],
            "affected_nets": rev_rep.get("affected_nets") or sub.get("affected_nets") or [],
            "reuse_ratio": rev_rep.get("reuse_ratio") or sub.get("reuse_ratio"),
            "diff": rev_rep.get("diff"),
            "note": rev_rep.get("note") or "",
            "simulated": bool(rev_rep.get("simulated")),
        }
    return res


def _read_json_obj(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _read_json_list(path: Path) -> list[Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    return data if isinstance(data, list) else []


# ---------------------------------------------------------------- 追改：口语 -> 完整需求
#
# "许愿式"体验的关键一环是改一版不用重新写整句：用户看着上一版说
# "输出改成 5V" / "电流加到 1A"，前端把这句话交给这里，和上一版 spec 合成
# 一句完整需求，再交给 CLI 重出一版（mock 走 `--revise-from` 增量改版；
# 真机走整板重出，见 cli_revise_from）。
#
# 只做确定性的数值抽取，不做语义猜测：抽不出、听出额外要求（加器件/换功能）
# 就明确报错让用户改说法，绝不悄悄忽略半句话当没听见。

_RE_VOLT = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:v(?:olts?)?|伏特|伏)(?![a-z])", re.I)
_RE_CURR = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:毫安|安培|ma|amps?|安|a)(?![a-z])", re.I)
_ALLOWED_WORDS = (
    "改成", "改为", "改到", "调到", "调成", "变成", "输出", "输入", "电流", "电压",
    "升压", "降压", "稳压", "供电", "毫安", "安培", "可以", "也行", "帮我", "一下",
    "加到", "升到", "提到", "提高到", "降到", "降为", "减到", "减为", "上调到", "下调到",
    "增加", "减少", "增大", "减小", "提高", "降低", "上调", "下调", "加",
    "换", "转", "到", "为", "改", "调", "变", "把", "将", "要", "只", "的", "了",
    "板", "和", "跟", "与", "及", "个", "吧", "呢", "啊", "嘛", "也", "就", "请",
    "我", "它", "伏",
)
_RE_ALLOWED = re.compile("|".join(map(re.escape, sorted(_ALLOWED_WORDS, key=len, reverse=True))))


def _num_str(v: float) -> str:
    s = f"{float(v):.3f}".rstrip("0").rstrip(".")
    return s or "0"


def compose_revision_wish(base_spec: dict[str, Any], followup: str) -> str:
    """把追改口语（"输出改成 5V"）合进上一版 spec，返回完整需求句。

    失败抛 ValueError，message 直接给用户看。只支持 buck/boost 电源板的
    输入/输出电压与输出电流改写；其它板型/额外要求明确拒绝。
    """
    text = (followup or "").strip()
    if not text:
        raise ValueError("说说想怎么改，比如：输出改成 5V / 电流改成 1A")
    base_type = str((base_spec or {}).get("board_type") or "")
    if base_type not in ("buck", "boost"):
        raise ValueError("这块板还听不懂按参数追改；想换需求请直接在上面重新许愿")
    pw = (base_spec or {}).get("power") or {}
    try:
        vin0 = float(pw["input_voltage_v"])
        vout0 = float(pw["output_voltage_v"])
        iout0 = float(pw["output_current_a"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("上一版缺少电压/电流参数，没法在它上面改；请重新许愿") from None

    low = text.lower()
    spans: list[tuple[int, int]] = []
    new_vin: float | None = None
    new_vout: float | None = None
    new_iout: float | None = None

    volts = list(_RE_VOLT.finditer(low))
    if len(volts) > 2:
        raise ValueError("一次只说一个电压吧，比如：输出改成 5V")
    if len(volts) == 2:
        vin0_guess, vout0_guess = float(volts[0].group(1)), float(volts[1].group(1))
        # 明确带"输入/输出"就按标注，否则按“输入在前输出在后”（如 12V转5V）
        roles = []
        for m in volts:
            ctx = low[max(0, m.start() - 5):m.end() + 5]
            roles.append("in" if ("输入" in ctx or "供电" in ctx) else
                         ("out" if "输出" in ctx else ""))
        if roles == ["in", "out"] or roles == ["", ""]:
            new_vin, new_vout = vin0_guess, vout0_guess
        elif roles == ["out", "in"]:
            new_vout, new_vin = vin0_guess, vout0_guess
        else:
            raise ValueError("没分清哪个是输入、哪个是输出，加个词试试：输入 12V，输出 5V")
        spans += [m.span() for m in volts]
    elif len(volts) == 1:
        m = volts[0]
        val = float(m.group(1))
        ctx = low[max(0, m.start() - 5):m.end() + 5]
        if "输入" in ctx and "输出" not in ctx:
            new_vin = val
        else:
            new_vout = val
        spans.append(m.span())

    currs = list(_RE_CURR.finditer(low))
    if currs:
        vals = {round(float(m.group(1)) / (1000.0 if m.group(0).strip().lower().endswith(("ma", "毫安")) else 1.0), 6)
                for m in currs}
        if len(vals) > 1:
            raise ValueError("一次只说一个电流吧，比如：电流改成 1A")
        m = currs[0]
        if "输入" in low[max(0, m.start() - 5):m.end() + 5]:
            raise ValueError("现在只能改输出电流，输入电流不归它管")
        new_iout = vals.pop()
        spans += [m.span() for m in currs]

    # 剩余文字：只允许连接词，出现别的诉求（加器件、换功能）就明说做不来
    rest = list(low)
    for a, b in spans:
        for i in range(a, b):
            rest[i] = " "
    leftover = _RE_ALLOWED.sub("", "".join(rest))
    leftover = re.sub(r"[\s,，;；.。:：!！?？、/]+", "", leftover)
    if new_vin is None and new_vout is None and new_iout is None:
        if leftover:
            if re.search(r"\d", leftover):
                raise ValueError("没听出要改的数值：电压用 V、电流用 A，比如：输出改成 5V")
            raise ValueError(f"现在只听得懂改电压/电流，这句话里没听出要改什么：「{leftover}」")
        raise ValueError("没听出要改什么，试试：输出改成 5V / 电流改成 1A")
    if leftover:
        if re.search(r"\d", leftover):
            raise ValueError("数字要带单位（V 或 A），比如：输出改成 5V")
        raise ValueError(f"现在只听得懂改电压/电流，其它改动还做不了：「{leftover}」。"
                         "可以换种说法只改数值，或者回上面重新许个愿")

    vin = vin0 if new_vin is None else new_vin
    vout = vout0 if new_vout is None else new_vout
    iout = iout0 if new_iout is None else new_iout
    if vin <= 0 or vout <= 0 or iout <= 0:
        raise ValueError("电压电流都要是正数")
    if abs(vin - vout) < 1e-9:
        raise ValueError("输入和输出不能一样；想要隔离电源这类需求当前还做不来")
    topo = "升压" if vout > vin else "稳压"
    wish = f"{_num_str(vin)}V输入，{_num_str(vout)}V/{_num_str(iout)}A{topo}输出"

    from .parser import parse_wish
    sp = parse_wish(wish)
    p = sp.power
    got = (p.input_voltage_v, p.output_voltage_v, p.output_current_a)
    if any(g is None or abs(float(g) - want) > 1e-6
           for g, want in zip(got, (vin, vout, iout))):
        raise ValueError("没能把这句话合进原需求，换个说法试试：输出改成 5V")
    return wish


def _job_id() -> str:
    return time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]


def _snapshot(job: dict[str, Any]) -> dict[str, Any]:
    """给前端的只读快照（去掉 Popen 等不可序列化字段）。"""
    t_end = job.get("t_end") or time.time()
    snap = {
        "id": job["id"],
        "wish": job["wish"],
        "backend": job["backend"],
        "pcb": job["pcb"],
        "out_dir": str(job["out_dir"]),
        "status": job["status"],
        "exit": job["exit"],
        "elapsed_s": round(t_end - job["t0"], 1),
        "lines": list(job["lines"]),
        "error": job.get("error"),
        "result": job.get("result"),
        "followup": job.get("followup"),
        "from_job": job.get("from_job"),
        "base_wish": job.get("base_wish") or "",
    }
    return snap


def cli_revise_from(backend: str, base_out_dir: str) -> str | None:
    """追改时是否给 CLI 传 `--revise-from`（增量改版）。

    真机（lceda）的增量改版只在已有工程上换原理图元件，不重画 PCB、不出新制造
    文件，页面上就成了"改完了却没有板图和 gerber"；所以真机追改整板重出一版
    （约 1~2 分钟，板图画出来、gerber 也能下）。离线模拟（mock）仍走增量改版，
    保留"只动受影响器件、其余沿用"的差异。
    """
    return str(base_out_dir) if backend == "mock" else None


def start_job(wish: str, *, backend: str = "lceda", pcb: bool = True,
              out: str | None = None, runs_dir: Path | None = None,
              revise_from: str | None = None, followup: str | None = None,
              from_job: str | None = None, base_wish: str = "") -> dict[str, Any]:
    """起一次生成（子进程 `python -m wishcast`）。返回任务快照。

    revise_from 非空时给 CLI 追加 `--revise-from <上一版产物目录>`（增量改版）；
    wish 必须是已经合好的完整需求（见 compose_revision_wish）。
    """
    wish = (wish or "").strip()
    if not wish:
        raise ValueError("需求文本不能为空")
    if backend not in _BACKENDS:
        raise ValueError(f"backend 只能是 {' / '.join(_BACKENDS)}")
    jid = _job_id()
    base = Path(runs_dir) if runs_dir else _default_runs_dir()
    out_dir = Path(out).expanduser() if out else base / jid
    out_dir = out_dir.resolve()
    out_dir.parent.mkdir(parents=True, exist_ok=True)

    argv = [sys.executable, "-u", "-m", "wishcast", wish,
            "--out", str(out_dir), "--backend", backend]
    if not pcb:
        argv.append("--no-pcb")
    if revise_from:
        argv += ["--revise-from", str(Path(revise_from).resolve())]
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    job: dict[str, Any] = {
        "id": jid, "wish": wish, "backend": backend, "pcb": bool(pcb),
        "out_dir": out_dir, "status": "running", "exit": None,
        "t0": time.time(), "t_end": None, "lines": [], "result": None,
        "error": None, "proc": None,
        "followup": followup, "from_job": from_job, "base_wish": base_wish or "",
    }
    try:
        proc = subprocess.Popen(
            argv, cwd=str(_REPO_ROOT), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        job["status"] = "done"
        job["exit"] = 127
        job["t_end"] = time.time()
        job["error"] = f"无法启动 wishcast 子进程：{exc}"
        with _JOBS_LOCK:
            _JOBS[jid] = job
        return _snapshot(job)

    job["proc"] = proc
    with _JOBS_LOCK:
        _JOBS[jid] = job

    def _pump() -> None:
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                with _JOBS_LOCK:
                    job["lines"].append(line)
                    if len(job["lines"]) > _MAX_LOG_LINES:
                        del job["lines"][: len(job["lines"]) - _MAX_LOG_LINES]
            rc = proc.wait()
        except Exception as exc:  # 读管道异常不能把线程静默死掉
            rc = proc.poll() if proc.poll() is not None else 1
            job["error"] = f"读取子进程输出失败：{type(exc).__name__}: {exc}"
        with _JOBS_LOCK:
            log_text = "\n".join(job["lines"])
            job["exit"] = int(rc)
            job["t_end"] = time.time()
            try:
                job["result"] = _collect_result(job["out_dir"], int(rc), log_text)
            except Exception as exc:
                job["result"] = None
                job["error"] = f"读取产物失败：{type(exc).__name__}: {exc}"
            job["status"] = "done"

    threading.Thread(target=_pump, name=f"wishcast-job-{jid}", daemon=True).start()
    return _snapshot(job)


def get_job(jid: str) -> dict[str, Any] | None:
    with _JOBS_LOCK:
        job = _JOBS.get(jid)
        return _snapshot(job) if job else None


def safe_artifact(out_dir: Path, name: str) -> Path | None:
    """把 `?name=` 限定在产物目录内：拒绝绝对路径、`..` 与指向目录之外的符号链接。"""
    if not name or "\x00" in name:
        return None
    base = out_dir.resolve()
    try:
        p = (base / name).resolve()
        p.relative_to(base)
    except (ValueError, OSError):
        return None
    return p if p.is_file() else None


def open_folder(path: Path) -> tuple[bool, str]:
    """在系统文件管理器里打开目录。返回 (ok, err)。"""
    p = Path(path).resolve()
    if not p.is_dir():
        return False, f"目录不存在：{p}"
    try:
        if os.name == "nt":
            os.startfile(str(p))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""


# ---------------------------------------------------------------- HTTP


def _mime_for(path: Path) -> str:
    if path.suffix.lower() in (".json", ".csv", ".md", ".txt", ".net", ".log",
                               ".gbr", ".svg", ".js"):
        ext = path.suffix.lower()
        if ext == ".svg":
            return "image/svg+xml; charset=utf-8"
        return "text/plain; charset=utf-8"
    return mimetypes.guess_type(str(path))[0] or "application/octet-stream"


class _Handler(BaseHTTPRequestHandler):
    server_version = "wishcast-web"
    protocol_version = "HTTP/1.1"

    # 轮询每秒一发，默认访问日志会把终端刷爆
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _send(self, status: int, body: bytes, ctype: str,
              headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _body_json(self) -> dict[str, Any]:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return {}
        if n > _MAX_BODY:
            raise ValueError("请求体过大")
        raw = self.rfile.read(n)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"请求体不是合法 JSON：{exc}") from exc
        return data if isinstance(data, dict) else {}

    @property
    def _runs_dir(self) -> Path:
        return getattr(self.server, "runs_dir", _default_runs_dir())

    def _load_job(self, jid: str) -> dict[str, Any] | None:
        """内存里的任务优先；服务重启后按任务号回落到 `runs_dir/<任务号>` 的落盘产物。"""
        job = get_job(jid)
        if job:
            return job
        if not re.fullmatch(r"[A-Za-z0-9_]+", jid or ""):
            return None
        base = self._runs_dir.resolve()
        d = (base / jid).resolve()
        try:
            d.relative_to(base)
        except ValueError:
            return None
        if not d.is_dir():
            return None
        try:
            res = _collect_result(d, 0, "")
        except Exception:  # noqa: BLE001
            return None
        now = time.time()
        return {"id": jid, "wish": "", "backend": "lceda", "pcb": True,
                "out_dir": str(d), "status": "done", "exit": 0,
                "t0": now, "t_end": now, "lines": [], "result": res,
                "error": None}

    def do_GET(self) -> None:  # noqa: N802
        u = urlsplit(self.path)
        path = u.path
        if path in ("/", "/index.html"):
            try:
                html = _UI_HTML.read_bytes()
            except OSError:
                self._json({"error": "前端页面缺失（wishcast/webui/index.html）"}, 500)
                return
            self._send(200, html, "text/html; charset=utf-8")
            return
        if path == "/api/health":
            self._json({"ok": True, "version": __version__,
                        "runs_dir": str(self._runs_dir),
                        "backend_default": "lceda"})
            return
        if path.startswith("/api/job/"):
            rest = path[len("/api/job/"):]
            parts = rest.split("/", 1)
            jid = parts[0]
            if len(parts) == 2 and parts[1] == "artifact":
                job = self._load_job(jid)
                if not job:
                    self._json({"error": "任务不存在"}, 404)
                    return
                qs = parse_qs(u.query)
                name = (qs.get("name") or [""])[0]
                p = safe_artifact(Path(job["out_dir"]), name)
                if not p:
                    self._json({"error": "产物不存在或路径不合法"}, 404)
                    return
                headers = None
                if (qs.get("download") or [""])[0] in ("1", "true"):
                    headers = {"Content-Disposition":
                               f"attachment; filename*=UTF-8''{quote(p.name)}"}
                try:
                    self._send(200, p.read_bytes(), _mime_for(p), headers)
                except OSError as exc:
                    self._json({"error": f"读取产物失败：{exc}"}, 500)
                return
            if len(parts) == 1:
                job = self._load_job(jid)
                if not job:
                    self._json({"error": "任务不存在"}, 404)
                    return
                self._json(job)
                return
        self._json({"error": f"未知路径：{path}"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        try:
            data = self._body_json()
        except ValueError as exc:
            self._json({"error": str(exc)}, 400)
            return
        if path.startswith("/api/job/") and path.endswith("/open-dir"):
            jid = path[len("/api/job/"):-len("/open-dir")]
            job = self._load_job(jid)
            if not job:
                self._json({"error": "任务不存在"}, 404)
                return
            ok, err = open_folder(Path(job["out_dir"]))
            if not ok:
                self._json({"error": f"打开目录失败：{err}"}, 500)
                return
            self._json({"ok": True, "out_dir": str(job["out_dir"])})
            return
        if path == "/api/preflight":
            wish = str(data.get("wish") or "").strip()
            if not wish:
                self._json({"error": "需求文本不能为空"}, 400)
                return
            try:
                from . import api
                self._json(api.preflight(wish))
            except Exception as exc:
                self._json({"error": f"预检失败：{type(exc).__name__}: {exc}"}, 500)
            return
        if path == "/api/generate":
            wish = str(data.get("wish") or "").strip()
            backend = str(data.get("backend") or "lceda").strip()
            pcb = bool(data.get("pcb", True))
            out = data.get("out") or None
            from_job = str(data.get("from_job") or "").strip() or None
            revise_from = None
            followup = None
            base_wish = ""
            if from_job:
                base = self._load_job(from_job)
                if not base:
                    self._json({"error": "上一版任务不存在，没法在它上面改"}, 404)
                    return
                if base.get("status") != "done":
                    self._json({"error": "上一版还在生成，等它跑完再改"}, 400)
                    return
                base_spec = _read_json_obj(Path(base["out_dir"]) / "spec.json")
                if not base_spec:
                    self._json({"error": "上一版缺少 spec.json，没法追改；请重新许愿"}, 400)
                    return
                try:
                    wish = compose_revision_wish(base_spec, wish)
                except ValueError as exc:
                    self._json({"error": str(exc)}, 400)
                    return
                revise_from = cli_revise_from(backend, str(base["out_dir"]))
                followup = str(data.get("wish") or "").strip()
                base_wish = str(base_spec.get("raw_text") or base.get("wish") or "")
                out = None  # 改版一律新建任务目录，绝不覆盖上一版
            try:
                snap = start_job(wish, backend=backend, pcb=pcb,
                                 out=str(out) if out else None,
                                 runs_dir=self._runs_dir,
                                 revise_from=revise_from, followup=followup,
                                 from_job=from_job, base_wish=base_wish)
            except ValueError as exc:
                self._json({"error": str(exc)}, 400)
                return
            self._json(snap)
            return
        self._json({"error": f"未知路径：{path}"}, 404)


def make_server(host: str = "127.0.0.1", port: int = 8765,
                runs_dir: Path | None = None) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, int(port)), _Handler)
    srv.daemon_threads = True
    srv.runs_dir = Path(runs_dir) if runs_dir else _default_runs_dir()  # type: ignore[attr-defined]
    return srv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m wishcast.web",
        description="wishcast 本地前端：浏览器里输入一句话 → 预检弹窗 → 生成 → 看报告",
    )
    ap.add_argument("--host", default="127.0.0.1", help="监听地址（默认只绑本机）")
    ap.add_argument("--port", type=int, default=8765, help="端口（默认 8765；0 = 随机空闲端口）")
    ap.add_argument("--runs-dir", default=None,
                    help=f"每次生成的输出根目录（默认 {_default_runs_dir()}）")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = ap.parse_args(argv)

    srv = make_server(args.host, args.port, Path(args.runs_dir) if args.runs_dir else None)
    host, port = srv.server_address[0], srv.server_address[1]
    url = f"http://{host}:{port}/"
    print(f"wishcast 前端已启动：{url}")
    print(f"  输出目录：{srv.runs_dir}")  # type: ignore[attr-defined]
    print("  Ctrl+C 退出")
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

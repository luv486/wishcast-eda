"""跨进程互斥：同一时刻只允许一个 wishcast 进程驱动 EDA 客户端。

为什么必须有（问题清单 E7）：代码里此前没有任何 lock / 单实例判断，而 lceda 后端是
**驱动同一个桌面 EDA 客户端**（同一会话里的文档、活动页、保存时序）。两个进程同时跑：

- 一个在注入规则 / 画线，另一个 openProject 切走文档 → 前一个的自愈把后一个的线删了；
- 两个都在等 `waitForAllDocsConsistent`，互相抢同一个活动文档；
- 产物目录各写各的（还好），但 EDA 工程里已经串了。

这类故障不报错、只是"结果不对"，比崩溃难查得多 —— 所以宁可让第二个进程直接报忙并
给出可行动的提示（等多久、pid 是谁），也不要让它悄悄把第一个的工程搅坏。

锁放在系统临时目录（一个不足 200 字节的小 JSON 文件，不占 D 盘空间），内容记 pid、
开始时间与 cwd，便于人判断是谁占着。三条规则：

1. **活得久的不算占用**：pid 已退出 / 超过 `stale_seconds`（默认 2 小时）→ 视为残留锁，
   直接收回（进程被 kill / 断电后不会永远卡住下一个人）。
2. **本进程自己持有的锁不能被自己抢**（会死锁在"我自己占着"上）；
3. **释放只删自己写的那把**（token 比对），进程 A 绝不能把进程 B 的锁删了。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

LOCK_NAME = "wishcast-eda.lock"
DEFAULT_STALE_SECONDS = 2 * 3600


class EdaBusy(RuntimeError):
    """另一个进程正占着 EDA。带上占用者信息，报错要能让人知道在等谁。"""

    def __init__(self, holder: dict, waited: float = 0.0):
        self.holder = holder or {}
        self.waited = waited
        pid = self.holder.get("pid")
        started = self.holder.get("started_at") or "未知时间"
        waited_txt = f"，已等 {waited:.0f}s" if waited >= 0.5 else ""
        super().__init__(
            f"EDA 客户端正被另一个 wishcast 进程占用（pid {pid}，开始于 {started}{waited_txt}）。"
            f"同一时刻只能有一个进程驱动同一个 EDA 客户端，否则两个工程会互相抢文档。"
            f"等它结束再跑，或加 --wait-lock <秒> 等一会。"
        )


def default_lock_path() -> Path:
    return Path(tempfile.gettempdir()) / LOCK_NAME


def _pid_alive(pid: int) -> bool:
    """pid 是否还活着。Windows 不能用 os.kill(pid, 0)（会杀进程），走 Win32 API。"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            # 5 = ERROR_ACCESS_DENIED：进程存在但无权查询（按存在处理，别误收别人的锁）
            return kernel32.GetLastError() == 5
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class EdaLock:
    """一把可等待、可识别残留的文件锁。见模块 docstring。"""

    def __init__(self, path: Path | str | None = None,
                 stale_seconds: float = DEFAULT_STALE_SECONDS):
        self.path = Path(path) if path is not None else default_lock_path()
        self.stale_seconds = stale_seconds
        self._holder: dict | None = None

    # ---- 对外 ---------------------------------------------------------

    def acquire(self, wait_seconds: float = 0.0) -> dict:
        """拿到锁返回占用信息；等满 wait_seconds 仍被占则抛 EdaBusy。"""
        wait_seconds = max(0.0, float(wait_seconds or 0))
        t0 = time.monotonic()
        deadline = t0 + wait_seconds
        while True:
            info = self._try_acquire()
            if info is not None:
                return info
            if time.monotonic() >= deadline:
                raise EdaBusy(self._read_holder(), time.monotonic() - t0)
            time.sleep(0.25)

    def release(self) -> None:
        if self._holder is None:
            return
        try:
            cur = self._read_holder()
            if (cur.get("pid") == os.getpid()
                    and cur.get("started_ts") == self._holder.get("started_ts")):
                self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
        self._holder = None

    @property
    def held(self) -> bool:
        return self._holder is not None

    def __enter__(self) -> "EdaLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()

    # ---- 内部 ---------------------------------------------------------

    def _read_holder(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _try_acquire(self) -> dict | None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": os.getpid(),
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "started_ts": time.time(),
            "cwd": os.getcwd(),
        }
        body = json.dumps(payload, ensure_ascii=False)
        # 最多两轮：第一轮撞上残留锁就收回、重试一次
        for _ in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                holder = self._read_holder()
                if not self._is_stale(holder):
                    return None
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    return None  # 删不掉（权限/被占）就别假装拿到了
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(body)
            self._holder = payload
            return payload
        return None

    def _is_stale(self, holder: dict) -> bool:
        if not holder:
            return True  # 空文件 / 写坏的锁不认
        pid = holder.get("pid")
        if not isinstance(pid, int) or pid <= 0:
            return True
        started = holder.get("started_ts")
        if isinstance(started, (int, float)) and (time.time() - started) > self.stale_seconds:
            return True
        if pid == os.getpid():
            # 自己占着还来抢：不是残留，是真占用（同进程重入/重复调用要报忙）
            return False
        return not _pid_alive(pid)

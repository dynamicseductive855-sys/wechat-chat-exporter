"""``wx_key.dll`` 的 ctypes 封装（从微信进程内存提取数据库密钥）。

DLL 的导出接口是一套"启动 Hook -> 轮询密钥 -> 清理 Hook"的状态机：

* ``InitializeHook(pid)``：把 Hook 注入目标进程；
* ``PollKeyData(buf, buflen)``：非阻塞取一次结果，成功时 buffer 内是 64 位十六进制密钥；
* ``GetStatusMessage(buf, buflen, &level)``：取一行人类可读状态（用于界面日志）；
* ``CleanupHook()``：解除 Hook。**无论成功失败都必须调用**，否则微信进程可能残留钩子。

白盒审查 R1 的三条约束在这里收口：

* **P1-2** 进度回调只发固定阶段码，绝不输出密钥片段或 DLL 原文；
* **P1-3** ``InitializeHook`` 一旦被调用就进 ``try/finally`` 保证 ``CleanupHook``；
  进程级锁保证同一时刻只有一个 Hook（并发请求抛 ``CONFLICT``）；
  ``timeout_seconds`` 必须是 ``1.0 ~ 300.0`` 的有限正数（NaN/inf 抛 ``INVALID_ARGUMENT``）；
* **P1-5** 失败统一抛 ``ExporterError`` 子类，不再把裸 ``OSError``/DLL 文本透给上层。
"""

from __future__ import annotations

import ctypes
import math
import re
import threading
import time
from ctypes import POINTER, byref, c_char_p, c_int32, c_uint32
from pathlib import Path
from typing import Any, Callable

from app.core.native.loader import resolve_binary
from app.core.wechat.models import ErrorCode, ExporterError, KeyExtractionResult

#: 微信 4.x 主进程名（新版）与旧版进程名
WECHAT_PROCESS_NAMES: tuple[str, ...] = ("Weixin.exe", "WeChat.exe")

KEY_BUFFER_SIZE = 65  # 64 位十六进制 + '\0'
STATUS_BUFFER_SIZE = 256
POLL_INTERVAL_SECONDS = 0.2

#: 允许的超时区间（秒）
MIN_TIMEOUT_SECONDS = 1.0
MAX_TIMEOUT_SECONDS = 300.0

#: 进度回调只能收到这些固定阶段码（不含任何密钥/路径信息）
STAGE_SELECTING_PROCESS = "selecting_process"
STAGE_HOOK_INITIALIZING = "hook_initializing"
STAGE_HOOK_READY = "hook_ready"
STAGE_WAITING_KEY = "waiting_key"
STAGE_KEY_FOUND = "key_found"
STAGE_HOOK_CLEANED = "hook_cleaned"
#: 清理失败：Hook 可能仍挂在微信进程里，必须让调用方看见（不是"已清理"）
STAGE_HOOK_CLEANUP_FAILED = "hook_cleanup_failed"
SAFE_STAGES: frozenset[str] = frozenset(
    {
        STAGE_SELECTING_PROCESS,
        STAGE_HOOK_INITIALIZING,
        STAGE_HOOK_READY,
        STAGE_WAITING_KEY,
        STAGE_KEY_FOUND,
        STAGE_HOOK_CLEANED,
        STAGE_HOOK_CLEANUP_FAILED,
    }
)

StatusCallback = Callable[[str, int], None]
CancelCheck = Callable[[], bool]

#: 进程级单飞锁：wx_key.dll 的 Hook 状态是全局的，两个任务并发会互相关掉对方的钩子
_HOOK_LOCK = threading.Lock()

_HEX_RUN = re.compile(r"[0-9a-fA-F]{16,}")
_WINDOWS_PATH = re.compile(r"[A-Za-z]:\\[^\s\"']*")


class WxKeyError(ExporterError, RuntimeError):
    """提取密钥失败。"""

    def __init__(self, message: str, code: ErrorCode = ErrorCode.SOURCE_UNAVAILABLE) -> None:
        super().__init__(code, message)


class WxKeyUnavailable(WxKeyError):
    """wx_key.dll 不可用。"""


class WxKeyConflict(WxKeyError):
    """已有其它任务持有着 Hook。"""

    def __init__(self, message: str = "另一个密钥提取任务正在进行，请等它结束后再试") -> None:
        super().__init__(message, ErrorCode.CONFLICT)


def normalize_timeout(timeout_seconds: Any) -> float:
    """校验并归一化超时；NaN / inf / 越界一律 ``INVALID_ARGUMENT``。"""

    try:
        value = float(timeout_seconds)
    except (TypeError, ValueError):
        raise WxKeyError("timeout_seconds 必须是数字", ErrorCode.INVALID_ARGUMENT) from None
    if not math.isfinite(value):
        raise WxKeyError("timeout_seconds 必须是有限数字（不接受 NaN / inf）", ErrorCode.INVALID_ARGUMENT)
    if value < MIN_TIMEOUT_SECONDS or value > MAX_TIMEOUT_SECONDS:
        raise WxKeyError(
            f"timeout_seconds 必须在 {MIN_TIMEOUT_SECONDS:.0f} ~ {MAX_TIMEOUT_SECONDS:.0f} 秒之间",
            ErrorCode.INVALID_ARGUMENT,
        )
    return value


def sanitize_status_text(text: str, *, limit: int = 120) -> str:
    """把 DLL/AI 给的文本降级成安全短句：抹掉疑似密钥与本机绝对路径。"""

    if not text:
        return ""
    cleaned = _HEX_RUN.sub("[REDACTED]", str(text))
    cleaned = _WINDOWS_PATH.sub("[PATH]", cleaned)
    cleaned = cleaned.replace("\x00", " ").strip()
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "…"
    return cleaned


def _stage_ascii_dll(dll_path: Path) -> Path:
    """将 wx_key.dll 复制到纯 ASCII 临时目录加载，避免路径含中文导致远程注入失败。"""
    raw_str = str(dll_path)
    if raw_str.isascii():
        return dll_path
    import hashlib
    import os
    import shutil
    import tempfile

    src_hash = hashlib.sha256(dll_path.read_bytes()).hexdigest()[:12]
    stage_dir = Path(tempfile.gettempdir()) / "wechat_ai_exporter_native"
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged = stage_dir / f"wx_key_{src_hash}.dll"
    if not staged.is_file() or staged.stat().st_size != dll_path.stat().st_size:
        tmp = stage_dir / f"wx_key_{src_hash}.{os.getpid()}.tmp"
        shutil.copy2(dll_path, tmp)
        os.replace(tmp, staged)
    return staged


class _WxKeyLib:
    def __init__(self, dll_path: Path) -> None:
        self.dll_path = dll_path
        load_path = _stage_ascii_dll(dll_path)
        lib = ctypes.WinDLL(str(load_path))
        self._lib = lib

        lib.InitializeHook.argtypes = [c_uint32]
        lib.InitializeHook.restype = ctypes.c_bool

        lib.PollKeyData.argtypes = [c_char_p, c_int32]
        lib.PollKeyData.restype = ctypes.c_bool

        lib.GetStatusMessage.argtypes = [c_char_p, c_int32, POINTER(c_int32)]
        lib.GetStatusMessage.restype = ctypes.c_bool

        lib.CleanupHook.argtypes = []
        lib.CleanupHook.restype = ctypes.c_bool

        lib.GetLastErrorMsg.argtypes = []
        lib.GetLastErrorMsg.restype = c_char_p

    @property
    def lib(self):  # pragma: no cover - 调试用
        return self._lib


_LIB: _WxKeyLib | None = None
_LIB_ERROR: str | None = None


def _lib() -> _WxKeyLib:
    global _LIB, _LIB_ERROR
    if _LIB is not None:
        return _LIB
    if _LIB_ERROR is not None:
        raise WxKeyUnavailable(_LIB_ERROR)
    path = resolve_binary("wx_key.dll")
    if path is None:
        _LIB_ERROR = "未找到 wx_key.dll（请检查 native_bin 目录）"
        raise WxKeyUnavailable(_LIB_ERROR)
    try:
        _LIB = _WxKeyLib(path)
    except OSError:
        _LIB_ERROR = "加载 wx_key.dll 失败（文件可能损坏或被占用）"
        raise WxKeyUnavailable(_LIB_ERROR) from None
    return _LIB


def wx_key_available() -> bool:
    try:
        _lib()
        return True
    except WxKeyUnavailable:
        return False


def last_error() -> str:
    """DLL 最近一次错误（已脱敏：不含密钥片段与绝对路径）。"""

    try:
        lib = _lib().lib
    except WxKeyUnavailable:
        return ""
    raw = lib.GetLastErrorMsg()
    if not raw:
        return ""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    return sanitize_status_text(text)


def find_wechat_pids() -> list[dict[str, Any]]:
    """列出本机正在运行的微信进程（pid、名称、可执行路径、创建时间）。"""

    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil 已在环境内
        return []

    targets = {name.lower() for name in WECHAT_PROCESS_NAMES}
    found: list[dict[str, Any]] = []
    for proc in psutil.process_iter(["pid", "name", "exe", "create_time", "cmdline"]):
        info = proc.info or {}
        name = (info.get("name") or "").strip()
        if name.lower() not in targets:
            continue
        cmdline = info.get("cmdline") or []
        is_child = any(str(arg).startswith("--type=") for arg in cmdline)
        entry: dict[str, Any] = {
            "pid": int(info.get("pid") or 0),
            "name": name,
            "exe": info.get("exe") or "",
            "create_time": info.get("create_time"),
            "is_main": not is_child,
        }
        try:
            entry["memory_mb"] = round(proc.memory_info().rss / 1024 / 1024, 1)
        except Exception:  # noqa: BLE001 - 进程可能刚好退出
            entry["memory_mb"] = None
        found.append(entry)
    found.sort(key=lambda item: (0 if item.get("is_main") else 1, -(item.get("memory_mb") or 0), item["pid"]))
    return found


def _looks_like_hex_key(value: str) -> bool:
    text = (value or "").strip()
    return len(text) in (32, 64, 96) and all(ch in "0123456789abcdefABCDEF" for ch in text)


class WxKeyExtractor:
    """一次密钥提取会话。"""

    def __init__(self, dll_path: str | Path | None = None) -> None:
        if dll_path is None:
            self._lib = _lib()
            self.dll_path = self._lib.dll_path
        else:
            self.dll_path = Path(dll_path)
            self._lib = _WxKeyLib(self.dll_path)
        #: 上一次真正选中的微信进程 PID（自动选择时对调用方可见）
        self.last_target_pid: int = 0
        #: 上一次 Hook 清理是否被 DLL 确认（False 表示可能仍有残留钩子）
        self.last_cleanup_ok: bool = True

    def _status(self, status_cb: StatusCallback | None, stage: str, level: int = 0) -> None:
        """只把白名单里的阶段码交给回调——绝不带密钥片段或 DLL 原文。"""

        if status_cb is None:
            return
        if stage not in SAFE_STAGES:  # 防御性：调用方写错阶段名也不外泄
            stage = STAGE_WAITING_KEY
        try:
            status_cb(stage, level)
        except Exception:  # noqa: BLE001 - 回调异常不应打断提取
            pass

    def _dll_status(self) -> tuple[str, int]:
        """读取 DLL 状态并**就地脱敏**（仅用于内部日志，不外发原文）。"""

        buf = ctypes.create_string_buffer(STATUS_BUFFER_SIZE)
        level = c_int32(0)
        try:
            ok = self._lib.lib.GetStatusMessage(buf, STATUS_BUFFER_SIZE, byref(level))
        except Exception:  # noqa: BLE001 - DLL 内部异常不应打断主流程
            return "", 0
        if not ok:
            return "", 0
        text = buf.value.decode("utf-8", "replace") if buf.value else ""
        return sanitize_status_text(text), int(level.value)

    def extract_key(
        self,
        target_pid: int | None = None,
        timeout_seconds: float = 45.0,
        status_cb: StatusCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> str:
        """提取 64 位十六进制密钥。

        :param target_pid: 指定进程；``None`` 时自动选择内存占用最大的微信进程
        :param timeout_seconds: 总超时（1.0 ~ 300.0 秒，必须是有限正数）
        :param status_cb: ``(stage, level)`` 回调，stage 只会是固定阶段码
        :param cancel_check: 返回 True 时提前中止
        :raises WxKeyError: 未找到进程、超时、被取消或 DLL 报错
        :raises WxKeyConflict: 已有其它任务持有着 Hook
        """

        budget = normalize_timeout(timeout_seconds)
        lib = self._lib.lib

        if target_pid is None:
            self._status(status_cb, STAGE_SELECTING_PROCESS)
            processes = find_wechat_pids()
            if not processes:
                raise WxKeyError("没有找到正在运行的微信进程，请先登录微信桌面版")
            processes.sort(
                key=lambda item: (0 if item.get("is_main", True) else 1, -(item.get("memory_mb") or 0))
            )
            target_pid = int(processes[0]["pid"])

        pid = int(target_pid)
        if pid <= 0:
            raise WxKeyError("无效的进程号", ErrorCode.INVALID_ARGUMENT)
        self.last_target_pid = pid

        # 单飞：DLL 的 Hook 是进程级全局状态，并发会互相关掉对方的钩子
        if not _HOOK_LOCK.acquire(blocking=False):
            raise WxKeyConflict()
        hook_attempted = False
        try:
            self._status(status_cb, STAGE_HOOK_INITIALIZING)
            hook_attempted = True  # 一旦调用就必须在 finally 里清理
            try:
                started = bool(lib.InitializeHook(c_uint32(pid)))
            except Exception:  # noqa: BLE001 - 统一收敛成领域错误
                raise WxKeyError("初始化 Hook 失败（DLL 调用异常）", ErrorCode.KEY_INVALID) from None
            if not started:
                detail = last_error()
                suffix = f"：{detail}" if detail else ""
                raise WxKeyError(f"初始化 Hook 失败（PID {pid}）{suffix}", ErrorCode.KEY_INVALID)

            self._status(status_cb, STAGE_HOOK_READY)
            deadline = time.monotonic() + budget
            buffer = ctypes.create_string_buffer(KEY_BUFFER_SIZE)
            last_dll_note = ""
            try:
                while time.monotonic() < deadline:
                    if cancel_check is not None and cancel_check():
                        raise WxKeyError("用户取消了密钥提取", ErrorCode.CANCELLED)
                    if lib.PollKeyData(buffer, KEY_BUFFER_SIZE):
                        value = buffer.value.decode("ascii", "ignore").strip()
                        if _looks_like_hex_key(value):
                            self._status(status_cb, STAGE_KEY_FOUND)
                            return value
                        # 可疑格式只记阶段码，不输出任何片段
                        self._status(status_cb, STAGE_WAITING_KEY, 1)
                    note, _level = self._dll_status()
                    if note and note != last_dll_note:
                        last_dll_note = note  # 仅内部留存，不外发
                    self._status(status_cb, STAGE_WAITING_KEY)
                    time.sleep(POLL_INTERVAL_SECONDS)
                raise WxKeyError(
                    f"等待密钥超时（{budget:.0f} 秒）：请确认微信已登录并打开过聊天窗口",
                    ErrorCode.SOURCE_UNAVAILABLE,
                )
            finally:
                buffer = None  # noqa: F841 - 立刻释放密钥缓冲区
        finally:
            try:
                if hook_attempted:
                    self._cleanup_hook(status_cb)
            finally:
                # 即便清理抛错也必须放锁，否则后续任务永远拿不到 Hook
                _HOOK_LOCK.release()

    def _cleanup_hook(self, status_cb: StatusCallback | None) -> None:
        """解除 Hook：失败时**绝不**报 cleaned，而是给出可见的脱敏失败终态。

        如果清理时正有异常在传播（初始化失败/超时/取消），保留原异常，只把失败状态
        记到 ``last_cleanup_ok`` 与阶段码里；如果流程本来要正常返回，则改抛
        :class:`WxKeyError`，因为"Hook 还在微信进程里"不能被当成成功。
        """

        import sys

        ok = True
        try:
            result = self._lib.lib.CleanupHook()
            ok = bool(result)
        except Exception:  # noqa: BLE001 - 清理失败要显式上报，不能吞
            ok = False
        self.last_cleanup_ok = ok
        if ok:
            self._status(status_cb, STAGE_HOOK_CLEANED)
            return
        self._status(status_cb, STAGE_HOOK_CLEANUP_FAILED)
        if sys.exc_info()[0] is None:
            raise WxKeyError(
                "Hook 清理未确认（微信进程里可能还挂着钩子），请重启微信后重试",
                ErrorCode.KEY_INVALID,
            )

    def extract(
        self,
        target_pid: int | None = None,
        timeout_seconds: float = 45.0,
        progress: StatusCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> KeyExtractionResult:
        """契约版入口（PROJECT.md §2）：返回 :class:`KeyExtractionResult`。"""

        started = time.monotonic()
        key_hex = self.extract_key(
            target_pid=target_pid,
            timeout_seconds=timeout_seconds,
            status_cb=progress,
            cancel_check=cancel_check,
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        # 自动选择时 target_pid 由 extract_key 内部解析，这里回报真实 PID
        resolved_pid = self.last_target_pid or (int(target_pid) if target_pid is not None else 0)
        return KeyExtractionResult(key_hex=key_hex, target_pid=resolved_pid, elapsed_ms=elapsed_ms)

    def cleanup(self) -> None:
        """显式解除 Hook；失败不再被吞掉，而是抛 :class:`WxKeyError`。"""

        self._cleanup_hook(None)


def extract_key(
    target_pid: int | None = None,
    timeout_seconds: float = 45.0,
    status_cb: StatusCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> str:
    """模块级便捷函数（返回密钥字符串，保持旧签名兼容）。"""

    return WxKeyExtractor().extract_key(
        target_pid=target_pid,
        timeout_seconds=timeout_seconds,
        status_cb=status_cb,
        cancel_check=cancel_check,
    )


def extract(
    target_pid: int | None = None,
    timeout_seconds: float = 45.0,
    progress: StatusCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> KeyExtractionResult:
    """模块级契约入口：返回 :class:`KeyExtractionResult`。"""

    return WxKeyExtractor().extract(
        target_pid=target_pid,
        timeout_seconds=timeout_seconds,
        progress=progress,
        cancel_check=cancel_check,
    )


def wx_key_info() -> dict[str, Any]:
    """诊断信息：只给状态与标签，不暴露本机绝对路径。"""

    return {
        "available": wx_key_available(),
        "lib": "wx_key.dll",
        "wechat_processes": find_wechat_pids(),
    }


__all__ = [
    "WECHAT_PROCESS_NAMES",
    "KEY_BUFFER_SIZE",
    "MIN_TIMEOUT_SECONDS",
    "MAX_TIMEOUT_SECONDS",
    "SAFE_STAGES",
    "STAGE_SELECTING_PROCESS",
    "STAGE_HOOK_INITIALIZING",
    "STAGE_HOOK_READY",
    "STAGE_WAITING_KEY",
    "STAGE_KEY_FOUND",
    "STAGE_HOOK_CLEANED",
    "WxKeyError",
    "WxKeyUnavailable",
    "WxKeyConflict",
    "WxKeyExtractor",
    "wx_key_available",
    "find_wechat_pids",
    "last_error",
    "normalize_timeout",
    "sanitize_status_text",
    "extract_key",
    "extract",
    "wx_key_info",
]

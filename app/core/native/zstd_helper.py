"""``zstd.dll`` 的 ctypes 封装。

微信 4.x 会把部分消息内容（``compress_content``）以 Zstd 帧存储。这里提供：

* 一次性压缩/解压（已知帧大小，走 ``ZSTD_decompress``）
* 流式解压（帧头未记录原始大小，走 ``ZSTD_decompressStream``）
* 面向消息字段的 ``maybe_decompress_text``，非 Zstd 数据原样返回

安全约束（白盒审查 R1 P1-1）：**解压前必须知道输出上限**。
已知帧大小时先比较再分配，流式解压逐块累计，一旦超过 ``max_output_bytes``
立刻释放并抛 :class:`ZstdError`（``ErrorCode.DB_READ_FAILED``），
不会出现"压缩炸弹把内存吃满"的情况。所有失败都不返回半截数据。
"""

from __future__ import annotations

import ctypes
from ctypes import POINTER, c_size_t, c_ubyte, c_void_p
from pathlib import Path
from typing import Any, Final

from app.core.native.loader import resolve_binary
from app.core.wechat.models import ErrorCode, ExporterError

#: Zstd 帧魔数（小端 0xFD2FB528）
ZSTD_MAGIC: Final[bytes] = b"\x28\xb5\x2f\xfd"

ZSTD_CONTENTSIZE_UNKNOWN: Final[int] = 0xFFFFFFFFFFFFFFFF
ZSTD_CONTENTSIZE_ERROR: Final[int] = 0xFFFFFFFFFFFFFFFE
ZSTD_DSTREAM_OUT_SIZE: Final[int] = 131072  # 128 KiB，够用且省内存
ZSTD_WINDOWLOG_MAX_32: Final[int] = 31

#: 单次解压允许的最大输出字节数（32 MB，与 PROJECT.md §2 契约一致）
DEFAULT_MAX_OUTPUT_BYTES: Final[int] = 32_000_000

#: 硬上限：任何调用方都不许把预算调过这个值（压缩炸弹防护的最后一道闸）
HARD_MAX_OUTPUT_BYTES: Final[int] = 32_000_000

#: 单次压缩允许的最大输入字节数（64 MB，避免先全量复制超大输入）
MAX_INPUT_BYTES: Final[int] = 64 * 1024 * 1024


class ZstdError(ExporterError, RuntimeError):
    """Zstd 调用失败（同时是 :class:`ExporterError`，便于 API 层统一映射）。"""

    def __init__(self, message: str, code: ErrorCode = ErrorCode.DB_READ_FAILED) -> None:
        super().__init__(code, message)


class ZstdLimitError(ZstdError):
    """解压输出超过预算（压缩炸弹防护）。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, ErrorCode.DB_READ_FAILED)


def _normalize_budget(max_output_bytes: int | None) -> int:
    """把预算收敛成 ``1..HARD_MAX_OUTPUT_BYTES`` 的严格整数（bool/浮点/字符串一律拒绝）。"""

    if max_output_bytes is None:
        return DEFAULT_MAX_OUTPUT_BYTES
    if isinstance(max_output_bytes, bool):
        raise ZstdError(
            "max_output_bytes 必须是正整数，不接受布尔值", ErrorCode.INVALID_ARGUMENT
        )
    if isinstance(max_output_bytes, float):
        raise ZstdError(
            "max_output_bytes 必须是整数，不接受浮点数", ErrorCode.INVALID_ARGUMENT
        )
    if isinstance(max_output_bytes, str) or not isinstance(max_output_bytes, int):
        raise ZstdError(
            f"max_output_bytes 必须是整数（收到 {type(max_output_bytes).__name__}）",
            ErrorCode.INVALID_ARGUMENT,
        )
    if max_output_bytes <= 0:
        raise ZstdError("max_output_bytes 必须是正整数", ErrorCode.INVALID_ARGUMENT)
    if max_output_bytes > HARD_MAX_OUTPUT_BYTES:
        raise ZstdError(
            f"max_output_bytes 不能超过硬上限 {HARD_MAX_OUTPUT_BYTES} 字节",
            ErrorCode.VALIDATION_ERROR,
        )
    return max_output_bytes


class _ZstdInBuffer(ctypes.Structure):
    _fields_ = [("src", c_void_p), ("size", c_size_t), ("pos", c_size_t)]


class _ZstdOutBuffer(ctypes.Structure):
    _fields_ = [("dst", c_void_p), ("size", c_size_t), ("pos", c_size_t)]


class _ZstdLib:
    """惰性加载的 zstd.dll 句柄。"""

    def __init__(self, dll_path: Path) -> None:
        self.dll_path = dll_path
        lib = ctypes.WinDLL(str(dll_path))
        self._lib = lib

        lib.ZSTD_compressBound.argtypes = [c_size_t]
        lib.ZSTD_compressBound.restype = c_size_t

        lib.ZSTD_compress.argtypes = [c_void_p, c_size_t, c_void_p, c_size_t, ctypes.c_int]
        lib.ZSTD_compress.restype = c_size_t

        lib.ZSTD_decompress.argtypes = [c_void_p, c_size_t, c_void_p, c_size_t]
        lib.ZSTD_decompress.restype = c_size_t

        lib.ZSTD_getFrameContentSize.argtypes = [c_void_p, c_size_t]
        lib.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong

        lib.ZSTD_isError.argtypes = [c_size_t]
        lib.ZSTD_isError.restype = ctypes.c_uint

        lib.ZSTD_getErrorName.argtypes = [c_size_t]
        lib.ZSTD_getErrorName.restype = ctypes.c_char_p

        lib.ZSTD_createDStream.argtypes = []
        lib.ZSTD_createDStream.restype = c_void_p

        lib.ZSTD_freeDStream.argtypes = [c_void_p]
        lib.ZSTD_freeDStream.restype = c_size_t

        lib.ZSTD_initDStream.argtypes = [c_void_p]
        lib.ZSTD_initDStream.restype = c_size_t

        lib.ZSTD_decompressStream.argtypes = [
            c_void_p,
            POINTER(_ZstdOutBuffer),
            POINTER(_ZstdInBuffer),
        ]
        lib.ZSTD_decompressStream.restype = c_size_t

        lib.ZSTD_DStreamOutSize.argtypes = []
        lib.ZSTD_DStreamOutSize.restype = c_size_t

    # -- helpers ---------------------------------------------------------
    def _check(self, code: int) -> int:
        if self._lib.ZSTD_isError(c_size_t(code)):
            name = self._lib.ZSTD_getErrorName(c_size_t(code))
            detail = name.decode("utf-8", "replace") if name else str(int(code))
            raise ZstdError(f"zstd 调用失败（{detail}）")
        return code

    # -- api -------------------------------------------------------------
    def compress_bound(self, size: int) -> int:
        return int(self._lib.ZSTD_compressBound(c_size_t(size)))

    def compress(self, data: bytes, level: int = 3) -> bytes:
        bound = self.compress_bound(len(data))
        dst = ctypes.create_string_buffer(bound)
        src = ctypes.create_string_buffer(data, len(data))
        written = self._check(
            self._lib.ZSTD_compress(dst, c_size_t(bound), src, c_size_t(len(data)), ctypes.c_int(level))
        )
        return dst.raw[:written]

    def content_size(self, data: bytes) -> int:
        src = ctypes.create_string_buffer(data, len(data))
        return int(self._lib.ZSTD_getFrameContentSize(src, c_size_t(len(data))))

    def decompress_known(self, data: bytes, expected: int, max_output_bytes: int) -> bytes:
        """已知帧大小的解压：**先比较上限再分配**。"""

        budget = _normalize_budget(max_output_bytes)
        if expected > budget:
            raise ZstdLimitError(
                f"Zstd 帧声明解压后 {expected} 字节，超过上限 {budget} 字节，已拒绝分配"
            )
        if expected <= 0:
            raise ZstdError("Zstd 帧声明的解压大小为 0，数据可能已损坏")
        dst = ctypes.create_string_buffer(expected)
        src = ctypes.create_string_buffer(data, len(data))
        try:
            written = self._check(self._lib.ZSTD_decompress(dst, c_size_t(expected), src, c_size_t(len(data))))
            return dst.raw[:written]
        finally:
            del dst, src

    def decompress_streaming(self, data: bytes, max_output_bytes: int) -> bytes:
        """流式解压：逐块累计，超限立刻释放 stream 并抛错。"""

        budget = _normalize_budget(max_output_bytes)
        stream = self._lib.ZSTD_createDStream()
        if not stream:
            raise ZstdError("ZSTD_createDStream 返回空指针（内存不足）")
        try:
            self._check(self._lib.ZSTD_initDStream(stream))
            out_size = max(int(self._lib.ZSTD_DStreamOutSize()) or ZSTD_DSTREAM_OUT_SIZE, 4096)
            out_size = min(out_size, max(budget, 4096))
            src = ctypes.create_string_buffer(data, len(data))
            in_buf = _ZstdInBuffer(ctypes.cast(src, c_void_p), c_size_t(len(data)), c_size_t(0))
            chunks: list[bytes] = []
            total = 0
            while True:
                out_raw = ctypes.create_string_buffer(out_size)
                out_buf = _ZstdOutBuffer(ctypes.cast(out_raw, c_void_p), c_size_t(out_size), c_size_t(0))
                remaining = self._check(
                    self._lib.ZSTD_decompressStream(stream, ctypes.byref(out_buf), ctypes.byref(in_buf))
                )
                if out_buf.pos:
                    total += int(out_buf.pos)
                    if total > budget:
                        chunks.clear()
                        raise ZstdLimitError(
                            f"Zstd 流式解压输出超过上限 {budget} 字节，已中止（疑似压缩炸弹）"
                        )
                    chunks.append(bytes(out_raw.raw[: out_buf.pos]))
                if remaining == 0:
                    break
                if in_buf.pos >= in_buf.size and out_buf.pos == 0:
                    # 输入耗尽但没有结束标记：数据被截断
                    raise ZstdError("Zstd 数据不完整（输入已耗尽但未遇到帧结束标记）")
            return b"".join(chunks)
        finally:
            self._lib.ZSTD_freeDStream(stream)


_LIB: _ZstdLib | None = None
_LIB_ERROR: str | None = None


def _lib() -> _ZstdLib:
    global _LIB, _LIB_ERROR
    if _LIB is not None:
        return _LIB
    if _LIB_ERROR is not None:
        raise ZstdError(_LIB_ERROR)
    path = resolve_binary("zstd.dll")
    if path is None:
        _LIB_ERROR = "未找到 zstd.dll（请检查 native_bin 目录）"
        raise ZstdError(_LIB_ERROR)
    try:
        _LIB = _ZstdLib(path)
    except OSError:
        _LIB_ERROR = "加载 zstd.dll 失败（文件可能损坏或被占用）"
        raise ZstdError(_LIB_ERROR) from None
    return _LIB


def zstd_available() -> bool:
    """zstd.dll 是否可用（不抛异常）。"""

    try:
        _lib()
        return True
    except ZstdError:
        return False


def is_zstd(data: bytes | bytearray | memoryview | None) -> bool:
    """判断数据是否以 Zstd 魔数开头。"""

    if not data:
        return False
    raw = bytes(data[:4]) if not isinstance(data, bytes) else data[:4]
    return raw == ZSTD_MAGIC


def _buffer_size(data: bytes | bytearray | memoryview) -> int:
    """缓冲区真实字节数。

    多字节 itemsize 的 ``memoryview``（如 ``array("Q")``）的 ``len()`` 是**元素个数**，
    不是字节数 —— 拿它比上限会让 8 字节元素的大缓冲轻松绕过 MAX_INPUT_BYTES，
    然后在 ``bytes(value)`` 时整份拷贝。``nbytes`` 才是真实占用。
    """

    if isinstance(data, memoryview):
        return int(data.nbytes)
    return len(data)


def _check_input_size(data: bytes | bytearray | memoryview, what: str) -> None:
    """压缩/解压输入自身的长度上限（避免"先 bytes(data) 全量复制"放大内存）。"""

    size = _buffer_size(data)
    if size > MAX_INPUT_BYTES:
        raise ZstdError(
            f"{what} 输入 {size} 字节超过上限 {MAX_INPUT_BYTES} 字节",
            ErrorCode.VALIDATION_ERROR,
        )


def compress_bytes(data: bytes, level: int = 3) -> bytes:
    """压缩为单个 Zstd 帧。"""

    if data is None:
        raise ZstdError("compress_bytes 收到 None")
    _check_input_size(data, "compress_bytes")
    return _lib().compress(bytes(data), level=level)


def decompress_bytes(data: bytes | bytearray | memoryview, max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES) -> bytes:
    """解压单个 Zstd 帧，自动兼容"帧头未记录大小"的情况。"""

    if not data:
        raise ZstdError("decompress_bytes 收到空数据")
    budget = _normalize_budget(max_output_bytes)
    _check_input_size(data, "decompress_bytes")
    raw = bytes(data)
    lib = _lib()
    expected = lib.content_size(raw)
    if expected == ZSTD_CONTENTSIZE_ERROR:
        raise ZstdError("不是合法的 Zstd 帧（无法读取帧头）")
    if expected == ZSTD_CONTENTSIZE_UNKNOWN or expected <= 0:
        return lib.decompress_streaming(raw, budget)
    return lib.decompress_known(raw, expected, budget)


def maybe_decompress_text(
    value: bytes | bytearray | memoryview | str | None,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> str:
    """把可能是 Zstd 压缩的消息字段还原成可读文本。

    * ``None`` -> ``""``
    * ``str`` 原样返回
    * Zstd 帧 -> 解压后按 UTF-8 解码（非法字节替换，不抛错）
    * 其它 bytes -> 直接按 UTF-8 解码

    解压路径同样受 ``max_output_bytes`` 约束。
    """

    if value is None:
        return ""
    if isinstance(value, str):
        return value
    # R5 P2：先量长度再复制。SQLite 里取出来的 BLOB 可能是 memoryview/bytearray，
    # ``bytes(value)`` 会先整份拷贝一次 —— 超大缓冲在这一步就已经把内存吃掉了，
    # 所以必须在复制之前用 len() 拦下来（这三种类型都支持 O(1) 的 len）。
    if isinstance(value, (bytes, bytearray, memoryview)):
        size = _buffer_size(value)
        if size > MAX_INPUT_BYTES:
            raise ExporterError(
                ErrorCode.DB_READ_FAILED,
                f"消息字段过大（{size} 字节，上限 {MAX_INPUT_BYTES} 字节），已拒绝处理",
                details={"size": size, "max_input_bytes": MAX_INPUT_BYTES},
            )
    raw = bytes(value)
    if not raw:
        return ""
    if is_zstd(raw):
        raw = decompress_bytes(raw, max_output_bytes=max_output_bytes)
    return raw.decode("utf-8", "replace")


def zstd_info() -> dict[str, Any]:
    """诊断信息：只给状态与标签，不暴露本机绝对路径。"""

    path = resolve_binary("zstd.dll")
    return {
        "available": zstd_available(),
        "lib": "zstd.dll",
        "found": path is not None,
        "magic": ZSTD_MAGIC.hex(),
        "max_output_bytes": DEFAULT_MAX_OUTPUT_BYTES,
    }


class ZstdHelper:
    """契约版薄封装（PROJECT.md §2）：``ZstdHelper.decompress(data, max_output_bytes=..)``。"""

    def __init__(self, max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES) -> None:
        self.max_output_bytes = _normalize_budget(max_output_bytes)

    def available(self) -> bool:
        return zstd_available()

    def compress(self, data: bytes, level: int = 3) -> bytes:
        return compress_bytes(data, level=level)

    def decompress(self, data: bytes, max_output_bytes: int | None = None) -> bytes:
        budget = self.max_output_bytes if max_output_bytes is None else max_output_bytes
        return decompress_bytes(data, max_output_bytes=budget)

    def decompress_text(self, value: bytes | str, max_output_bytes: int | None = None) -> str:
        budget = self.max_output_bytes if max_output_bytes is None else max_output_bytes
        return maybe_decompress_text(value, max_output_bytes=budget)


__all__ = [
    "ZSTD_MAGIC",
    "ZSTD_CONTENTSIZE_UNKNOWN",
    "ZSTD_CONTENTSIZE_ERROR",
    "DEFAULT_MAX_OUTPUT_BYTES",
    "HARD_MAX_OUTPUT_BYTES",
    "MAX_INPUT_BYTES",
    "ZstdError",
    "ZstdLimitError",
    "ZstdHelper",
    "zstd_available",
    "is_zstd",
    "compress_bytes",
    "decompress_bytes",
    "maybe_decompress_text",
    "zstd_info",
]

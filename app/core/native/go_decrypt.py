"""``go_decrypt.dll`` 的 ctypes 封装（SQLCipher 数据库解密）。

DLL 导出的都是 Cgo 风格字符串接口：返回 ``*C.char``（可能为 NULL），
调用方必须自己读取内容并回传 :func:`FreeString`，否则会泄漏 Go 侧分配的内存。
本模块用 :func:`_GoDecryptLib.read_and_free` 统一收口，任何分支都不会漏掉释放。

白盒审查 R1 的约束：

* **P0-1** 输出路径与源库同一文件（含硬链接/符号链接）、或输出目录落在微信数据树内，
  一律 ``PATH_REJECTED``——绝不允许覆盖用户的原始聊天记录；
* **P1-6** DLL 只往"同目录临时文件"写，校验 SQLite 头通过后才 ``os.replace``；
  失败/校验不过必删临时文件，原有有效目标不受影响；
* **P1-7** 任何异常文本先脱敏（去掉绝对路径与疑似密钥）再进结果/日志。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from app.core.native.loader import resolve_binary
from app.core.native.pathguard import (
    commit_temp_file,
    ensure_distinct,
    ensure_outside,
    make_temp_file,
    resolved,
)
from app.core.wechat.models import DecryptResult, ErrorCode, ExporterError

#: SQLite 明文文件头，用于判断解密是否真正成功
SQLITE_HEADER = b"SQLite format 3\x00"

#: 解密时应当跳过的文件后缀/名字片段（SQLite 的日志与全文索引附属文件）
_SKIP_SUFFIXES = ("-wal", "-shm", "-journal", "-fts")
_SKIP_NAME_PARTS = ("_fts",)

#: 批量解密的规模上限（防跑飞：微信 db_storage 正常只有几十个库）
MAX_DB_FILES = 500
MAX_SCAN_DEPTH = 4

ProgressCallback = Callable[[int, int, str, str], None]
CancelCheck = Callable[[], bool]


class GoDecryptError(ExporterError, RuntimeError):
    """go_decrypt.dll 调用失败或返回错误。"""

    def __init__(self, message: str, code: ErrorCode = ErrorCode.DECRYPT_FAILED) -> None:
        super().__init__(code, message)


def sanitize_detail(text: str, *, limit: int = 160) -> str:
    """脱敏 DLL/OS 文本：抹掉绝对路径与疑似长十六进制串。"""

    import re

    if not text:
        return ""
    cleaned = re.sub(r"[A-Za-z]:\\[^\s\"']*", "[PATH]", str(text))
    cleaned = re.sub(r"[0-9a-fA-F]{16,}", "[REDACTED]", cleaned)
    cleaned = cleaned.replace("\x00", " ").strip()
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "…"
    return cleaned


def _validate_sqlite(path: Path) -> None:
    """校验临时文件确实是一份**可读且通过完整性检查**的明文 SQLite 库。

    只查 16 字节文件头不够：截断或损坏的库照样带合法头部。这里再用只读 URI 打开，
    跑 ``sqlite_master`` 计数与 ``PRAGMA quick_check(1)``，任何一步失败都抛错，
    调用方随之删掉临时文件。
    """

    try:
        size = path.stat().st_size
    except OSError:
        raise GoDecryptError("解密输出不可读，已放弃写入") from None
    if size < len(SQLITE_HEADER):
        raise GoDecryptError("解密输出过小，不像是完整的 SQLite 数据库")
    with open(path, "rb") as handle:
        head = handle.read(len(SQLITE_HEADER))
    if head != SQLITE_HEADER:
        raise GoDecryptError("输出不是明文 SQLite（密钥可能不正确）")

    # 真开一遍：只读 + immutable，绝不写回临时库也不产生 -wal/-shm 伴生文件
    uri = "file:" + path.as_posix() + "?mode=ro&immutable=1"
    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("PRAGMA query_only=ON")
        tables = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        if not tables or int(tables[0]) <= 0:
            raise GoDecryptError("解密输出里没有任何表，视为损坏")
        check = conn.execute("PRAGMA quick_check(1)").fetchone()
        if not check or str(check[0]).lower() != "ok":
            raise GoDecryptError("解密输出的完整性检查未通过，视为损坏")
    except GoDecryptError:
        raise
    except sqlite3.DatabaseError:
        raise GoDecryptError("解密输出无法作为 SQLite 打开（可能被截断或损坏）") from None
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


@dataclass
class _GoDecryptLib:
    dll_path: Path

    def __post_init__(self) -> None:
        import ctypes
        from ctypes import c_char_p, c_int32, c_void_p

        self._ctypes = ctypes
        lib = ctypes.WinDLL(str(self.dll_path))
        self._lib = lib

        lib.ValidateKey.argtypes = [c_char_p, c_char_p]
        lib.ValidateKey.restype = c_int32

        lib.DecryptDatabase.argtypes = [c_char_p, c_char_p, c_char_p]
        lib.DecryptDatabase.restype = c_void_p

        lib.ForceUnlockFile.argtypes = [c_char_p]
        lib.ForceUnlockFile.restype = c_void_p

        lib.CloseSelfFileHandles.argtypes = [c_char_p]
        lib.CloseSelfFileHandles.restype = c_void_p

        lib.FreeString.argtypes = [c_void_p]
        lib.FreeString.restype = None

    def read_and_free(self, ptr: int | None) -> str:
        """读取 Cgo 字符串并释放，NULL -> ``""``。"""

        if not ptr:
            return ""
        try:
            raw = self._ctypes.string_at(ptr)
        finally:
            self._lib.FreeString(ptr)
        return raw.decode("utf-8", "replace")

    @property
    def lib(self):  # pragma: no cover - 仅调试用
        return self._lib


_LIB: _GoDecryptLib | None = None
_LIB_ERROR: str | None = None


def _lib() -> _GoDecryptLib:
    global _LIB, _LIB_ERROR
    if _LIB is not None:
        return _LIB
    if _LIB_ERROR is not None:
        raise GoDecryptError(_LIB_ERROR)
    path = resolve_binary("go_decrypt.dll")
    if path is None:
        _LIB_ERROR = "未找到 go_decrypt.dll（请检查 native_bin 目录）"
        raise GoDecryptError(_LIB_ERROR)
    try:
        _LIB = _GoDecryptLib(path)
    except OSError:
        _LIB_ERROR = "加载 go_decrypt.dll 失败（文件可能损坏或被占用）"
        raise GoDecryptError(_LIB_ERROR) from None
    return _LIB


def go_decrypt_available() -> bool:
    try:
        _lib()
        return True
    except GoDecryptError:
        return False


@dataclass
class BatchResult:
    """批量解密结果。"""

    total: int = 0
    decrypted: int = 0
    skipped: int = 0
    failed: int = 0
    output_dir: str = ""
    files: list[dict[str, Any]] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None

    @property
    def elapsed_seconds(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.time()
        return round(end - self.started_at, 3)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "decrypted": self.decrypted,
            "skipped": self.skipped,
            "failed": self.failed,
            "output_dir": self.output_dir,
            "elapsed_seconds": self.elapsed_seconds,
            "files": self.files,
        }


def _should_skip(path: Path) -> bool:
    name = path.name.lower()
    if any(name.endswith(suffix) for suffix in _SKIP_SUFFIXES):
        return True
    return any(part in name for part in _SKIP_NAME_PARTS)


def _iter_db_files(root: Path, *, max_files: int = MAX_DB_FILES, max_depth: int = MAX_SCAN_DEPTH) -> list[Path]:
    """遍历 ``db_storage`` 下的库文件：跳符号链接、限深度、限数量。"""

    if not root.is_dir():
        return []
    root_resolved = resolved(root)
    found: list[Path] = []
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack and len(found) < max_files:
        current, depth = stack.pop()
        try:
            entries = sorted(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    if depth < max_depth:
                        stack.append((entry, depth + 1))
                    continue
            except OSError:
                continue
            if entry.suffix.lower() != ".db" or _should_skip(entry):
                continue
            try:
                candidate = resolved(entry)
            except OSError:
                continue
            if root_resolved in candidate.parents and entry.is_file():
                found.append(entry)
    return found[:max_files]


class GoDecryptor:
    """契约版解密器（PROJECT.md §2）：所有输出都是 ``DecryptResult``。"""

    def __init__(self, dll_path: str | Path | None = None) -> None:
        if dll_path is None:
            self._lib = _lib()
            self.dll_path = self._lib.dll_path
        else:
            self.dll_path = Path(dll_path)
            self._lib = _GoDecryptLib(self.dll_path)

    # -- 单库 ------------------------------------------------------------
    def validate_key(self, db_path: str | Path, hex_key: str) -> bool:
        """校验密钥是否匹配该数据库（True 表示可用）。"""

        if not hex_key:
            return False
        try:
            rc = self._lib.lib.ValidateKey(str(db_path).encode("utf-8"), hex_key.encode("utf-8"))
        except OSError:
            raise GoDecryptError("校验密钥失败（数据库不可读）", ErrorCode.DB_READ_FAILED) from None
        return int(rc) == 1

    def decrypt_database(self, input_path: str | Path, output_path: str | Path, hex_key: str) -> DecryptResult:
        """解密单个数据库：临时文件 → 校验 → 原子替换。"""

        if not hex_key:
            raise GoDecryptError("解密数据库需要 64 位十六进制密钥", ErrorCode.KEY_INVALID)
        source = Path(input_path)
        target = Path(output_path)
        if not source.is_file():
            raise GoDecryptError("源数据库不存在或不可读", ErrorCode.DB_READ_FAILED)

        ensure_distinct(source, target, what="解密输出")
        ensure_outside(target.parent, [source.parent, source.parent.parent], what="解密输出目录")

        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = make_temp_file(target)
        try:
            try:
                message = self._lib.read_and_free(
                    self._lib.lib.DecryptDatabase(
                        str(source).encode("utf-8"),
                        str(tmp_path).encode("utf-8"),
                        hex_key.encode("utf-8"),
                    )
                )
            except OSError:
                raise GoDecryptError("调用解密库失败（源库可能被占用）", ErrorCode.DECRYPT_FAILED) from None

            detail = sanitize_detail(message)
            if detail and "error" in detail.lower() and not tmp_path.exists():
                raise GoDecryptError(f"解密失败（{detail}）", ErrorCode.DECRYPT_FAILED)

            commit_temp_file(tmp_path, target, validator=_validate_sqlite)
        except BaseException:
            # commit_temp_file 已负责删临时文件；这里兜住更早的分支
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        stat = target.stat()
        return DecryptResult(
            source=str(source),
            output=str(target),
            bytes_written=int(stat.st_size),
            sha256=_sha256_file(target),
            success=True,
        )

    def decrypt_database_message(self, input_path: str | Path, output_path: str | Path, hex_key: str) -> str:
        """兼容旧接口：返回脱敏后的 DLL 消息（成功通常为空串）。"""

        result = self.decrypt_database(input_path, output_path, hex_key)
        return "" if result.success else "解密失败"

    def force_unlock_file(self, file_path: str | Path) -> None:
        """强制释放文件占用（显式调用；PROJECT §2 锁定返回 ``None``）。"""

        try:
            ptr = self._lib.lib.ForceUnlockFile(str(file_path).encode("utf-8"))
        except OSError:
            raise GoDecryptError("释放文件占用失败", ErrorCode.DB_READ_FAILED) from None
        self._lib.read_and_free(ptr)
        return None

    def close_self_file_handles(self, file_path: str | Path) -> None:
        """关闭本进程对该文件的残留句柄（显式调用；返回 ``None``）。"""

        try:
            ptr = self._lib.lib.CloseSelfFileHandles(str(file_path).encode("utf-8"))
        except OSError:
            raise GoDecryptError("关闭残留句柄失败", ErrorCode.DB_READ_FAILED) from None
        self._lib.read_and_free(ptr)
        return None

    # -- 批量 ------------------------------------------------------------
    def batch_decrypt(
        self,
        wechat_data_dir: str | Path,
        output_dir: str | Path,
        hex_key: str,
        *,
        force: bool = False,
        unlock_handles: bool = False,
        progress_cb: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> dict[str, Any]:
        """批量解密 ``db_storage`` 下的全部数据库。

        增量策略：把源库的 ``size + mtime_ns`` 记录在 ``output_dir/.decrypt_manifest.json``，
        未变化的库直接跳过（``force=True`` 可强制重解）。

        安全默认：**不对源库做任何句柄副作用**（不调用 ``ForceUnlockFile`` /
        ``CloseSelfFileHandles``）；确实需要时显式传 ``unlock_handles=True``。
        """

        data_root = Path(wechat_data_dir)
        if (data_root / "db_storage").is_dir():
            data_root = data_root / "db_storage"
        out_root = Path(output_dir)

        # P0-1：输出目录绝不能落在源数据树里
        ensure_outside(out_root, [data_root, data_root.parent, data_root.parent.parent], what="解密输出目录")
        out_root.mkdir(parents=True, exist_ok=True)

        result = BatchResult(output_dir=str(out_root))
        db_files = _iter_db_files(data_root)
        result.total = len(db_files)
        if not db_files:
            result.finished_at = time.time()
            return result.to_dict()

        manifest = _load_manifest(out_root)
        manifest_dirty = False

        for index, src in enumerate(db_files, start=1):
            if cancel_check is not None and cancel_check():
                break
            rel = src.relative_to(data_root).as_posix()
            try:
                stat = src.stat()
            except OSError:
                result.failed += 1
                result.files.append({"path": rel, "status": "error", "message": "读取源文件失败"})
                if progress_cb is not None:
                    progress_cb(index, result.total, rel, "error")
                continue

            entry = manifest.get(rel)
            unchanged = (
                entry is not None
                and int(entry.get("size", -1)) == stat.st_size
                and int(entry.get("mtime_ns", -1)) == stat.st_mtime_ns
                and (out_root / rel).is_file()
            )
            if unchanged and not force:
                result.skipped += 1
                result.files.append({"path": rel, "status": "skipped", "message": "源库未变化"})
                if progress_cb is not None:
                    progress_cb(index, result.total, rel, "skipped")
                continue

            dst = out_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                # 默认绝对零副作用：不解锁、不关句柄，源库只读。
                # 仅当调用方显式 unlock_handles=True 时才动用这两个 DLL 导出。
                if unlock_handles:
                    self.force_unlock_file(src)
                    self.close_self_file_handles(src)
                self.decrypt_database(src, dst, hex_key)
            except ExporterError as exc:
                result.failed += 1
                result.files.append({"path": rel, "status": "error", "message": sanitize_detail(exc.message)})
                if progress_cb is not None:
                    progress_cb(index, result.total, rel, "error")
                continue
            except OSError:
                result.failed += 1
                result.files.append({"path": rel, "status": "error", "message": "文件读写失败"})
                if progress_cb is not None:
                    progress_cb(index, result.total, rel, "error")
                continue

            result.decrypted += 1
            try:
                output_size = dst.stat().st_size
            except OSError:
                output_size = 0
            manifest[rel] = {
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "decrypted_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "output_size": output_size,
            }
            manifest_dirty = True
            result.files.append({"path": rel, "status": "decrypted", "message": ""})
            if progress_cb is not None:
                progress_cb(index, result.total, rel, "decrypted")

        if manifest_dirty:
            _save_manifest(out_root, manifest)

        result.finished_at = time.time()
        return result.to_dict()


#: 旧名字，保留以便既有调用方平滑迁移
GoDecryptClient = GoDecryptor


def _looks_decrypted(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False
        with path.open("rb") as handle:
            return handle.read(len(SQLITE_HEADER)) == SQLITE_HEADER
    except OSError:
        return False


def _load_manifest(out_root: Path) -> dict[str, dict[str, Any]]:
    path = out_root / ".decrypt_manifest.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return {}


def _save_manifest(out_root: Path, manifest: dict[str, dict[str, Any]]) -> None:
    path = out_root / ".decrypt_manifest.json"
    tmp: Path | None = None
    try:
        # 唯一临时名：并行批次不会互相覆盖/删除对方的临时文件
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=".decrypt_manifest.", suffix=".part"
        )
        tmp = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(manifest, ensure_ascii=False, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        tmp = None
    except OSError:
        # 清单只是加速用的缓存，写失败不影响解密结果
        pass
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


# -- 模块级便捷函数（共用默认实例） --------------------------------------
_DEFAULT_DECRYPTOR: GoDecryptor | None = None


def _default() -> GoDecryptor:
    global _DEFAULT_DECRYPTOR
    if _DEFAULT_DECRYPTOR is None:
        _DEFAULT_DECRYPTOR = GoDecryptor()
    return _DEFAULT_DECRYPTOR


def validate_key(db_path: str | Path, hex_key: str) -> bool:
    return _default().validate_key(db_path, hex_key)


def decrypt_database(input_path: str | Path, output_path: str | Path, hex_key: str) -> DecryptResult:
    return _default().decrypt_database(input_path, output_path, hex_key)


def force_unlock_file(file_path: str | Path) -> None:
    return _default().force_unlock_file(file_path)


def close_self_file_handles(file_path: str | Path) -> None:
    return _default().close_self_file_handles(file_path)


def batch_decrypt(
    wechat_data_dir: str | Path,
    output_dir: str | Path,
    hex_key: str,
    *,
    force: bool = False,
    unlock_handles: bool = False,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> dict[str, Any]:
    return _default().batch_decrypt(
        wechat_data_dir,
        output_dir,
        hex_key,
        force=force,
        unlock_handles=unlock_handles,
        progress_cb=progress_cb,
        cancel_check=cancel_check,
    )


def go_decrypt_info() -> dict[str, Any]:
    """诊断信息：只给状态与标签，不暴露本机绝对路径。"""

    return {"available": go_decrypt_available(), "lib": "go_decrypt.dll"}


__all__ = [
    "SQLITE_HEADER",
    "MAX_DB_FILES",
    "GoDecryptError",
    "GoDecryptor",
    "GoDecryptClient",
    "BatchResult",
    "go_decrypt_available",
    "sanitize_detail",
    "validate_key",
    "decrypt_database",
    "force_unlock_file",
    "close_self_file_handles",
    "batch_decrypt",
    "go_decrypt_info",
]

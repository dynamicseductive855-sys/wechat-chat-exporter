"""M1 路径安全工具：源/目标别名判定与原子落盘。

白盒审查 R1 的三条硬约束都靠这里收口：

* **P0-1** 解密输出绝不能与源文件同一（同路径 / 硬链接 / 符号链接），也不能落进
  微信数据目录树里——否则等于覆盖用户的原始聊天记录。
* **P1-6** 任何产出先写同目录临时文件，校验通过后再 ``os.replace`` 原子替换；
  失败必须删掉临时文件并保留原有有效目标。
* **P2** 所有路径先 ``expanduser().resolve()`` 再比较，避免 ``..`` 与符号链接绕过。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Callable, Iterable, Sequence

from app.core.wechat.models import ErrorCode, ExporterError

PathLike = str | os.PathLike[str]

_TEMP_PREFIX = ".wxexp-"
_TEMP_SUFFIX = ".tmp"


def resolved(path: PathLike) -> Path:
    """规范化路径（不要求存在）。"""

    return Path(path).expanduser().resolve(strict=False)


def same_file(left: PathLike, right: PathLike) -> bool:
    """两个路径是否指向同一个文件（含硬链接与符号链接）。"""

    left_path = Path(left).expanduser()
    right_path = Path(right).expanduser()
    try:
        if left_path.exists() and right_path.exists():
            return os.path.samefile(left_path, right_path)
    except OSError:  # 权限不足等情况下退回字符串比较
        pass
    try:
        return resolved(left_path) == resolved(right_path)
    except OSError:
        return False


def ensure_distinct(source: PathLike, target: PathLike, *, what: str = "输出文件") -> None:
    """拒绝把产物写到源文件本身。"""

    if same_file(source, target):
        raise ExporterError(
            ErrorCode.PATH_REJECTED,
            f"{what}与源文件指向同一份数据（含硬链接/符号链接），已拒绝以免覆盖微信原始记录",
        )


def is_within(child: PathLike, parent: PathLike) -> bool:
    """``child`` 是否等于或位于 ``parent`` 之内。"""

    try:
        child_path = resolved(child)
        parent_path = resolved(parent)
    except OSError:
        return False
    return child_path == parent_path or parent_path in child_path.parents


def ensure_outside(target: PathLike, roots: Iterable[PathLike | None], *, what: str = "输出目录") -> None:
    """拒绝把产物写进受保护的源目录树（例如 ``db_storage``）。"""

    for root in roots:
        if root is None or str(root) == "":
            continue
        if is_within(target, root):
            raise ExporterError(
                ErrorCode.PATH_REJECTED,
                f"{what}不能放在微信数据目录内（{Path(root).name or root}），否则会覆盖原始数据",
            )


def ensure_within(target: PathLike, root: PathLike, *, what: str = "目标路径") -> Path:
    """要求 ``target`` 落在 ``root`` 之内，返回规范化路径。"""

    target_path = resolved(target)
    root_path = resolved(root)
    if not (target_path == root_path or root_path in target_path.parents):
        raise ExporterError(ErrorCode.PATH_REJECTED, f"{what}超出了允许的目录范围")
    return target_path


def make_temp_file(target: PathLike, *, suffix: str = _TEMP_SUFFIX) -> Path:
    """在目标同目录创建一个临时文件并返回路径（父目录自动创建）。"""

    target_path = Path(target).expanduser()
    target_path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(
        prefix=_TEMP_PREFIX, suffix=suffix, dir=str(target_path.parent)
    )
    os.close(handle)
    return Path(name)


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def atomic_write_bytes(
    target: PathLike,
    data: bytes,
    *,
    validator: Callable[[Path], None] | None = None,
    what: str = "输出文件",
) -> Path:
    """把 ``data`` 原子写入 ``target``（临时文件 → 校验 → ``os.replace``）。"""

    target_path = Path(target).expanduser()
    tmp_path = make_temp_file(target_path)
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if validator is not None:
            validator(tmp_path)
        os.replace(tmp_path, target_path)
        return target_path
    except BaseException:
        _unlink_quietly(tmp_path)
        raise


def commit_temp_file(
    tmp_path: PathLike,
    target: PathLike,
    *,
    validator: Callable[[Path], None] | None = None,
) -> Path:
    """校验已写好的临时文件并原子替换目标；失败时删除临时文件。"""

    tmp = Path(tmp_path)
    target_path = Path(target).expanduser()
    try:
        if validator is not None:
            validator(tmp)
        os.replace(tmp, target_path)
        return target_path
    except BaseException:
        _unlink_quietly(tmp)
        raise


def safe_label(path: PathLike | None) -> str | None:
    """把路径降级成"来源标签"，用于不暴露绝对路径的状态输出。"""

    if path is None:
        return None
    text = str(path)
    if not text:
        return None
    return Path(text).name or "unknown"


__all__ = [
    "PathLike",
    "resolved",
    "same_file",
    "ensure_distinct",
    "is_within",
    "ensure_outside",
    "ensure_within",
    "make_temp_file",
    "atomic_write_bytes",
    "commit_temp_file",
    "safe_label",
]

"""原生二进制定位层。

微信数据解密依赖若干随项目分发的原生库（zstd / go_decrypt / wx_key 等）。
本模块只负责"找到并把关它们"，不做任何 DLL 加载，方便上层在启动时统一做健康检查。

查找顺序：
1. ``<项目根>/native_bin/``（随仓库分发的副本，优先级最高）
2. ``D:\\Agent协助区\\tools\\EchoTrace\\``（参考实现目录）
3. ``.../EchoTrace/data/flutter_assets/assets/``
4. ``.../EchoTrace/assets/dll/``

白盒审查 R1 P2-5 / P2-6 的约束：

* 每个二进制都带 **SHA-256 清单**，``validate()`` 会校验哈希是否与已知一致；
* 对外的状态输出只给"标签 + 是否就绪 + 哈希是否匹配"，**不回显本机绝对路径**。
"""

from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from app.core.wechat.models import ErrorCode, ExporterError, NativeStatus

# app/core/native/loader.py -> parents[0]=native, [1]=core, [2]=app, [3]=项目根
PROJECT_ROOT: Path = Path(__file__).resolve().parents[3]
NATIVE_BIN_DIR: Path = PROJECT_ROOT / "native_bin"

#: 参考实现（EchoTrace）可能存放同名二进制的位置
ECHOTRACE_ROOT: Path = Path(r"D:\Agent协助区\tools\EchoTrace")
FALLBACK_DIRS: tuple[Path, ...] = (
    ECHOTRACE_ROOT,
    ECHOTRACE_ROOT / "data" / "flutter_assets" / "assets",
    ECHOTRACE_ROOT / "assets" / "dll",
)

#: 已知二进制的 SHA-256 清单（随项目分发的 native_bin 版本）
KNOWN_SHA256: dict[str, str] = {
    "zstd.dll": "383cec607334c1bed5eb360cc71abc13c5b5df79e5b04258aa0d8f48920b4648",
    "go_decrypt.dll": "021b52e6c91c099745be540328f84329db0f3421d95b07b9ff3722a9f632ecdf",
    "wx_key.dll": "f946ef8cb2a59bc03ce0b6ae0e22ed905a57e4c8228ed6b1c2b07fd54ecb9a05",
    "mp3lame.dll": "0f85d3e90f5d8abe38f20d9033d0c0ea2446e04f378218f9f73259f51332ed6f",
    "silk_v3_decoder.exe": "afe908fdf8bb5ddc3566caef224a365159a6216e517d8a915db50ce5ecf86d1b",
}


@dataclass(frozen=True)
class BinarySpec:
    """一个原生二进制的期望信息。"""

    name: str
    purpose: str
    required: bool = True


#: 项目 M1 阶段需要的全部原生二进制
NATIVE_SPECS: tuple[BinarySpec, ...] = (
    BinarySpec("zstd.dll", "解压微信 4.x 的 compress_content（Zstd 帧）"),
    BinarySpec("go_decrypt.dll", "校验密钥并解密 SQLCipher 数据库"),
    BinarySpec("wx_key.dll", "从运行中的微信进程内存提取密钥"),
    BinarySpec("mp3lame.dll", "语音消息 silk -> mp3 转码（后续阶段使用）", False),
    BinarySpec("silk_v3_decoder.exe", "silk 语音解码（后续阶段使用）", False),
)

_SPEC_BY_NAME: dict[str, BinarySpec] = {spec.name: spec for spec in NATIVE_SPECS}


def _candidate_dirs() -> list[Path]:
    dirs: list[Path] = [NATIVE_BIN_DIR]
    dirs.extend(FALLBACK_DIRS)
    return dirs


def sha256_file(path: Path) -> str:
    """计算文件 SHA-256（读失败返回空串）。"""

    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def resolve_binary(name: str) -> Path | None:
    """按优先级查找名为 ``name`` 的原生二进制，找不到返回 ``None``。"""

    if not name:
        return None
    for directory in _candidate_dirs():
        candidate = directory / name
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:  # 目录不可访问时静默跳过，属于正常情况
            continue
    return None


def resolve_dir_with(files: tuple[str, ...] | list[str]) -> Path | None:
    """查找同时包含 ``files`` 的目录（用于 WCDB 这类成组文件）。"""

    for directory in _candidate_dirs():
        try:
            if all((directory / f).is_file() for f in files):
                return directory
        except OSError:
            continue
    return None


def _source_label(path: Path) -> str:
    try:
        if path.parent == NATIVE_BIN_DIR:
            return "native_bin"
        if path.parent == ECHOTRACE_ROOT:
            return "echotrace"
        for index, fallback in enumerate(FALLBACK_DIRS):
            if path.parent == fallback:
                return f"echotrace#{index}"
    except OSError:
        pass
    return "other"


def get_native_status() -> dict[str, dict[str, Any]]:
    """返回每个原生二进制的现状（**不含绝对路径**，供界面健康检查使用）。"""

    status: dict[str, dict[str, Any]] = {}
    for spec in NATIVE_SPECS:
        path = resolve_binary(spec.name)
        entry: dict[str, Any] = {
            "name": spec.name,
            "purpose": spec.purpose,
            "required": spec.required,
            "found": path is not None,
            "lib": spec.name,
            "source": _source_label(path) if path else None,
            "size": None,
            "sha256_ok": None,
        }
        if path is not None:
            try:
                entry["size"] = path.stat().st_size
            except OSError:
                entry["size"] = None
            expected = KNOWN_SHA256.get(spec.name)
            if expected:
                entry["sha256_ok"] = sha256_file(path) == expected
        status[spec.name] = entry
    return status


def missing_required_binaries() -> list[str]:
    """返回缺失的必需二进制名列表。"""

    return [
        spec.name
        for spec in NATIVE_SPECS
        if spec.required and resolve_binary(spec.name) is None
    ]


class NativeBinaryLoader:
    """契约版原生库装载器（PROJECT.md §2）。"""

    def __init__(self, target_dir: str | Path | None = None) -> None:
        self.target_dir = Path(target_dir) if target_dir is not None else NATIVE_BIN_DIR

    # -- 查找 ------------------------------------------------------------
    def locate(self, name: str) -> Path:
        """定位二进制；缺失抛 ``SOURCE_UNAVAILABLE``（不泄露本机路径）。"""

        path = resolve_binary(name)
        if path is None:
            raise ExporterError(
                ErrorCode.SOURCE_UNAVAILABLE,
                f"缺少原生库 {name}，请确认 native_bin 目录完整",
                details={"binary": name},
            )
        return path

    def verify(self, name: str, path: Path | None = None) -> dict[str, Any]:
        """校验单个二进制的存在性与哈希。"""

        target = path or resolve_binary(name)
        entry: dict[str, Any] = {
            "name": name,
            "found": target is not None,
            "size": None,
            "sha256_ok": None,
            "source": _source_label(target) if target else None,
        }
        if target is None:
            return entry
        try:
            entry["size"] = target.stat().st_size
        except OSError:
            return entry
        expected = KNOWN_SHA256.get(name)
        if expected:
            entry["sha256_ok"] = sha256_file(target) == expected
        return entry

    # -- 契约接口 --------------------------------------------------------
    def validate(self) -> NativeStatus:
        """整体健康检查，返回 :class:`NativeStatus`。"""

        binaries: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        for spec in NATIVE_SPECS:
            info = self.verify(spec.name)
            info["required"] = spec.required
            info["purpose"] = spec.purpose
            binaries[spec.name] = info
            if info["found"] is False and spec.required:
                missing.append(spec.name)
        ready = not missing and all(
            binaries[spec.name].get("sha256_ok") is not False for spec in NATIVE_SPECS if spec.required
        )
        return NativeStatus(ready=ready, binaries=binaries, missing=missing)

    def sync_to_project(self, names: Sequence[str] | None = None) -> list[Path]:
        """把散落在 EchoTrace 目录里的二进制复制进项目 ``native_bin``。

        复制过程是原子的（临时文件 + ``os.replace``），并在落盘后校验哈希，
        不一致立即删除副本并抛 ``DB_READ_FAILED``。
        """

        wanted = list(names) if names is not None else [spec.name for spec in NATIVE_SPECS]
        self.target_dir.mkdir(parents=True, exist_ok=True)
        copied: list[Path] = []
        for name in wanted:
            if name not in _SPEC_BY_NAME:
                raise ExporterError(ErrorCode.INVALID_ARGUMENT, f"未知的原生库名：{name}")
            source = resolve_binary(name)
            if source is None:
                raise ExporterError(
                    ErrorCode.SOURCE_UNAVAILABLE,
                    f"找不到原生库 {name}，无法同步",
                    details={"binary": name},
                )
            target = self.target_dir / name
            try:
                if target.exists() and source.samefile(target):
                    copied.append(target)
                    continue
            except OSError:
                pass
            tmp = target.with_name(target.name + ".tmp")
            try:
                shutil.copyfile(source, tmp)
                # 只读句柄上 fsync 在 Windows 会抛 EINVAL，用 rb+ 打开再刷盘
                with open(tmp, "rb+") as handle:
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, target)
            except OSError:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise ExporterError(
                    ErrorCode.DB_READ_FAILED,
                    f"同步原生库 {name} 失败",
                    details={"binary": name},
                ) from None
            expected = KNOWN_SHA256.get(name)
            if expected and sha256_file(target) != expected:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
                raise ExporterError(
                    ErrorCode.DB_READ_FAILED,
                    f"原生库 {name} 的哈希与清单不一致，已删除副本",
                    details={"binary": name},
                )
            copied.append(target)
        return copied


def sync_native_binaries(names: Iterable[str] | None = None) -> list[Path]:
    """模块级便捷函数（同步原生库到项目目录）。"""

    return NativeBinaryLoader().sync_to_project(list(names) if names is not None else None)


__all__ = [
    "PROJECT_ROOT",
    "NATIVE_BIN_DIR",
    "ECHOTRACE_ROOT",
    "FALLBACK_DIRS",
    "NATIVE_SPECS",
    "KNOWN_SHA256",
    "BinarySpec",
    "NativeBinaryLoader",
    "resolve_binary",
    "resolve_dir_with",
    "sha256_file",
    "get_native_status",
    "missing_required_binaries",
    "sync_native_binaries",
]

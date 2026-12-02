"""环境探测：微信 4.x 数据目录、EchoTrace 复用信息、原生库状态。

设计原则：
* **只读**——不修改注册表、不写微信目录、不启动任何进程；
* **不泄露密钥**——:func:`discover_environment` 只返回 ``has_decrypt_key`` 之类的布尔，
  真实密钥由 :func:`load_echotrace_secrets` 在用户显式点击「一键导入」时才读取；
* **不跑飞**（白盒审查 R1 P2-4）——扫描限定递归深度与文件数，跳过 UNC 网络路径；
* **错误净面**（R1 P1-7）——不把 OS 异常原文、注册表原值 dump 塞进结果。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from app.core.native.loader import (
    ECHOTRACE_ROOT,
    NativeBinaryLoader,
    get_native_status,
    missing_required_binaries,
)
from app.core.wechat.models import AccountInfo, DiscoveryResult, EchoTraceConfig, NativeStatus

#: 扫描限制（防跑飞）
MAX_ACCOUNT_DIRS = 20
MAX_DB_FILES_PER_ACCOUNT = 300
MAX_DB_SCAN_DEPTH = 3

#: 微信写数据的注册表位置（4.x 在 HKCU，3.x 在 HKCU\\Software\\Tencent\\WeChat）
REGISTRY_KEYS: tuple[tuple[int, str], ...] = (
    ("HKCU", r"Software\Tencent\Weixin"),
    ("HKCU", r"Software\Tencent\WeChat"),
)

#: 注册表里可能是"数据目录"的值名（小写比较）
_PATH_VALUE_NAMES = (
    "filesavepath",
    "filepath",
    "datapath",
    "savepath",
    "installpath",
    "install dir",
    "datadir",
)

#: EchoTrace 配置路径
ECHOTRACE_PREFS: Path = Path(os.environ.get("APPDATA", "")) / "com.example" / "echotrace" / "shared_preferences.json"

#: EchoTrace 配置里可能的密钥字段名（会去掉 ``flutter.`` 前缀后比较）
_DECRYPT_KEY_NAMES = ("decryptkey", "decrypt_key", "dbkey", "db_key", "key", "sqlcipherkey")
_IMAGE_KEY_NAMES = ("imageaeskey", "image_aes_key", "imagekey", "image_key", "aeskey", "aes_key")

_DECRYPTED_DIR_NAMES = ("decrypted", "decrypted_db", "decrypted_dbs", "output", "decrypt_output")

#: EchoTrace 配置里可能是"数据目录"的字段名
_DATA_DIR_NAMES = ("datadir", "data_dir", "datapath", "data_path", "filesavepath", "savepath", "wechatdatadir")


def _is_network_path(path: Path | str) -> bool:
    """判断是否 UNC / 网络路径（``\\\\server\\share``、``//server/share``）。"""

    text = str(path)
    return text.startswith("\\\\") or text.startswith("//")


def _count_db_files(db_dir: Path, *, max_files: int = MAX_DB_FILES_PER_ACCOUNT, max_depth: int = MAX_DB_SCAN_DEPTH) -> tuple[int, int, float]:
    """统计 ``db_storage`` 下的库文件（限深度、限数量、跳符号链接）。"""

    if not db_dir.is_dir():
        return 0, 0, 0.0
    count = 0
    total = 0
    latest = 0.0
    stack: list[tuple[Path, int]] = [(db_dir, 0)]
    while stack and count < max_files:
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
                if entry.suffix.lower() != ".db":
                    continue
                stat = entry.stat()
            except OSError:
                continue
            count += 1
            total += stat.st_size
            latest = max(latest, stat.st_mtime)
            if count >= max_files:
                break
    return count, total, latest


def _registry_read() -> dict[str, Any]:
    result: dict[str, Any] = {"readable": False, "entries": {}, "error": None}
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover - 非 Windows
        result["error"] = "当前系统不支持 winreg（非 Windows）"
        return result

    roots = {"HKCU": winreg.HKEY_CURRENT_USER, "HKLM": winreg.HKEY_LOCAL_MACHINE}
    for hive, subkey in REGISTRY_KEYS:
        try:
            with winreg.OpenKey(roots[hive], subkey) as handle:
                count = winreg.QueryInfoKey(handle)[1]
                values: dict[str, str] = {}
                for index in range(count):
                    name, value, _kind = winreg.EnumValue(handle, index)
                    if not isinstance(value, str):
                        continue
                    lowered = name.strip().lower()
                    if lowered in _PATH_VALUE_NAMES or "path" in lowered or "dir" in lowered:
                        values[name] = value
                result["readable"] = True
                result["entries"][f"{hive}\\{subkey}"] = values
        except OSError:
            continue
    return result


def _candidate_data_roots(registry: dict[str, Any]) -> list[Path]:
    roots: list[Path] = []
    install_dirs: list[Path] = []
    for values in (registry.get("entries") or {}).values():
        for value in values.values():
            if not isinstance(value, str) or not value:
                continue
            candidate = Path(value)
            if not candidate.is_dir():
                continue
            if (candidate / "xwechat_files").is_dir():
                roots.append(candidate / "xwechat_files")
            elif (candidate / "WeChat Files").is_dir():
                roots.append(candidate / "WeChat Files")
            elif (candidate / "Weixin.exe").is_file() or (candidate / "WeChat.exe").is_file():
                # 这是安装目录（例如 D:\Huorong\Weixin），不是数据目录
                install_dirs.append(candidate)

    home = Path.home()
    # 微信 4.x 自定义「文件管理」路径保存在 %APPDATA%\Tencent\xwechat\config\*.ini 中
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        xwechat_cfg = Path(appdata) / "Tencent" / "xwechat" / "config"
        if xwechat_cfg.is_dir():
            try:
                for ini_file in sorted(xwechat_cfg.glob("*.ini")):
                    if ini_file.is_symlink() or ini_file.stat().st_size == 0 or ini_file.stat().st_size > 4096:
                        continue
                    raw_text = ini_file.read_text(encoding="utf-8", errors="ignore").strip()
                    for line in raw_text.splitlines():
                        cleaned = line.strip().strip('"').strip("'")
                        if not cleaned or _is_network_path(cleaned):
                            continue
                        cand = Path(cleaned)
                        if not cand.is_dir():
                            continue
                        if (cand / "xwechat_files").is_dir():
                            roots.append(cand / "xwechat_files")
                        elif cand.name.lower() in ("xwechat_files", "wechat files"):
                            roots.append(cand)
            except OSError:
                pass

    for documents in (home / "Documents", home / "文档", home / "OneDrive" / "Documents"):
        for name in ("xwechat_files", "WeChat Files"):
            candidate = documents / name
            if candidate.is_dir():
                roots.append(candidate)

    # 微信允许把「文件管理」目录放到任意盘符根下
    for drive in "CDEFGH":
        for name in ("xwechat_files", "WeChat Files"):
            candidate = Path(f"{drive}:\\") / name
            try:
                if candidate.is_dir():
                    roots.append(candidate)
            except OSError:
                continue

    # 安装目录里也可能混着数据（老版本会写在安装盘），只在确实存在账号目录时采纳
    for install_dir in install_dirs:
        for name in ("xwechat_files", "WeChat Files"):
            candidate = install_dir / name
            if candidate.is_dir():
                roots.append(candidate)

    # 去重并保持顺序
    seen: set[str] = set()
    unique: list[Path] = []
    for root in roots:
        try:
            key = str(root.resolve()).lower()
        except OSError:
            key = str(root).lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(root)
    return unique


def _find_install_dir(registry: dict[str, Any]) -> str | None:
    """从注册表值里挑出微信安装目录（含 Weixin.exe / WeChat.exe）。"""

    for values in (registry.get("entries") or {}).values():
        for value in values.values():
            if not isinstance(value, str) or not value:
                continue
            candidate = Path(value)
            if (candidate / "Weixin.exe").is_file() or (candidate / "WeChat.exe").is_file():
                return str(candidate)
    return None


def _scan_accounts(data_root: Path, limit: int = MAX_ACCOUNT_DIRS) -> list[dict[str, Any]]:
    """扫描一个数据根下的账号目录。

    R1 P2-4：``db_storage`` 的统计走 :func:`_count_db_files`（限深度、限文件数、
    跳符号链接），不再 ``rglob`` 整棵树；网络路径直接跳过。
    """

    accounts: list[dict[str, Any]] = []
    if _is_network_path(data_root):
        return accounts
    try:
        children = sorted(p for p in data_root.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return accounts
    for child in children[: max(0, int(limit))]:
        db_storage = child / "db_storage"
        if not db_storage.is_dir() or _is_network_path(db_storage):
            continue
        db_count, total_size, latest = _count_db_files(db_storage)
        accounts.append(
            {
                "wxid": child.name,
                "account_dir": str(child),
                "db_storage": str(db_storage),
                "db_count": db_count,
                "db_size_mb": round(total_size / 1024 / 1024, 2),
                "last_modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(latest)) if latest else None,
            }
        )
    return accounts


def _read_prefs() -> dict[str, Any]:
    """读取 EchoTrace 的 shared_preferences.json（可能不存在）。"""

    result: dict[str, Any] = {"exists": False, "raw": {}, "error": None}
    try:
        if not ECHOTRACE_PREFS.is_file():
            return result
        raw = json.loads(ECHOTRACE_PREFS.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            result["error"] = "配置文件不是 JSON 对象"
            return result
        result["exists"] = True
        result["raw"] = raw
    except OSError:
        # R1 P1-7：不回显 OS 异常原文（可能含绝对路径）
        result["error"] = "读取 EchoTrace 配置失败（文件不可读）"
    except ValueError:
        result["error"] = "读取 EchoTrace 配置失败（JSON 格式非法）"
    return result


def _strip_flutter_prefix(key: str) -> str:
    text = key.strip()
    if text.startswith("flutter."):
        text = text[len("flutter."):]
    return text


def _pick_value(raw: dict[str, Any], names: tuple[str, ...]) -> str:
    for key, value in raw.items():
        if _strip_flutter_prefix(key).strip().lower() in names and isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _pick_decrypted_dir(raw: dict[str, Any]) -> str:
    for key, value in raw.items():
        if not isinstance(value, str) or not value.strip():
            continue
        lowered = _strip_flutter_prefix(key).strip().lower()
        text = value.strip()
        if any(name in lowered for name in ("decrypt", "output")) and Path(text).is_dir():
            return text
        if any(part in text.lower() for part in _DECRYPTED_DIR_NAMES) and Path(text).is_dir():
            return text
    return ""


def _local_processes() -> list[dict[str, Any]]:
    try:
        from app.core.native.wx_key import find_wechat_pids

        return find_wechat_pids()
    except Exception:  # noqa: BLE001 - 探测失败不影响整体结果
        return []


def discover_environment() -> dict[str, Any]:
    """汇总本机微信/EchoTrace/原生库现状（不含任何明文密钥）。

    R1 P1-7 / P2-6：结果里不再 dump 注册表原值、不再回显 EchoTrace 配置文件的
    绝对路径；错误文本统一用固定文案。
    """

    registry = _registry_read()
    data_roots = _candidate_data_roots(registry)
    accounts: list[dict[str, Any]] = []
    for root in data_roots:
        accounts.extend(_scan_accounts(root))

    prefs = _read_prefs()
    raw_prefs = prefs.get("raw") or {}
    decrypt_key = _pick_value(raw_prefs, _DECRYPT_KEY_NAMES)
    image_key = _pick_value(raw_prefs, _IMAGE_KEY_NAMES)

    native = get_native_status()
    missing = missing_required_binaries()

    warnings: list[str] = []
    if not data_roots:
        if _find_install_dir(registry):
            warnings.append(
                "找到了微信安装目录，但没找到聊天数据目录；"
                "请在微信「设置 → 文件管理」里确认保存位置，或先登录并打开过聊天"
            )
        else:
            warnings.append("未找到微信数据目录（xwechat_files / WeChat Files），请先在微信里登录并打开过聊天")
    if data_roots and not accounts:
        warnings.append("找到数据目录但没有发现 db_storage，可能尚未产生聊天数据")
    if not prefs.get("exists"):
        warnings.append("未发现 EchoTrace 配置（可忽略，首次使用本来就没有）")
    if missing:
        warnings.append(f"缺少必需的原生库：{', '.join(missing)}")
    if not _local_processes():
        warnings.append("当前没有运行中的微信进程（提取密钥时需要微信已登录）")

    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "wechat": {
            "registry": {
                "readable": bool(registry.get("readable")),
                "error": registry.get("error"),
            },
            "install_found": _find_install_dir(registry) is not None,
            "data_roots": [str(root) for root in data_roots],
            "accounts": accounts,
            "processes": _local_processes(),
        },
        "echotrace": {
            "config_exists": bool(prefs.get("exists")),
            "config_error": prefs.get("error"),
            "install_found": ECHOTRACE_ROOT.is_dir(),
            "decrypted_dir": _pick_decrypted_dir(raw_prefs),
            "has_decrypt_key": bool(decrypt_key),
            "has_image_aes_key": bool(image_key),
        },
        "native": native,
        "warnings": warnings,
    }


def read_echotrace_config() -> EchoTraceConfig | None:
    """读取 EchoTrace 配置并转成契约模型（密钥只给布尔位）。"""

    prefs = _read_prefs()
    if not prefs.get("exists"):
        return None
    raw = prefs.get("raw") or {}
    decrypt_key = _pick_value(raw, _DECRYPT_KEY_NAMES)
    image_key = _pick_value(raw, _IMAGE_KEY_NAMES)
    data_dir = _pick_value(raw, _DATA_DIR_NAMES)
    decrypted_dir = _pick_decrypted_dir(raw)
    config = EchoTraceConfig(
        found=True,
        data_dir=data_dir,
        decrypted_db_dir=decrypted_dir,
        documents_path="",
        manual_wxid="",
        database_mode="",
        image_xor_key="",  # 不把密钥写进模型，只用下面的布尔位
        has_decrypt_key=bool(decrypt_key),
        has_image_aes_key=bool(image_key),
        has_image_xor_key=bool(image_key),
    )
    return config


class EnvironmentDiscoverer:
    """契约版环境探测器（PROJECT.md §2）。"""

    def __init__(self, loader: NativeBinaryLoader | None = None) -> None:
        self.loader = loader or NativeBinaryLoader()

    def read_echotrace_config(self) -> EchoTraceConfig | None:
        """契约入口：读取 EchoTrace 配置（密钥只以 ``has_*`` 布尔体现）。"""

        return read_echotrace_config()

    def discover(self) -> DiscoveryResult:
        """返回 :class:`DiscoveryResult`（账号、EchoTrace、原生库、进程、告警）。"""

        registry = _registry_read()
        accounts: list[AccountInfo] = []
        for root in _candidate_data_roots(registry):
            for index, item in enumerate(_scan_accounts(root)):
                accounts.append(
                    AccountInfo(
                        wxid=str(item.get("wxid") or ""),
                        nickname="",
                        data_dir=str(item.get("account_dir") or ""),
                        db_dir=str(item.get("db_storage") or ""),
                        is_current=not accounts and index == 0,
                        source="wechat",
                    )
                )

        echotrace = read_echotrace_config() or EchoTraceConfig(found=False)
        native = self.loader.validate()

        warnings: list[str] = []
        if not accounts:
            warnings.append("未发现微信账号目录（请先登录微信并打开过聊天）")
        if not native.ready:
            warnings.append(f"原生库未就绪：{', '.join(native.missing) or '哈希不匹配'}")

        return DiscoveryResult(
            wechat_accounts=accounts,
            echotrace=echotrace,
            native=native,
            wechat_pids=_local_processes(),
            warnings=warnings,
        )


def load_echotrace_secrets() -> dict[str, str]:
    """读取 EchoTrace 里保存的密钥（**只在用户显式点击「一键导入」时调用**）。

    返回值只包含非空项，调用方应立即写入内存/系统凭据存储，不要落日志。
    """

    prefs = _read_prefs()
    raw = prefs.get("raw") or {}
    secrets: dict[str, str] = {}
    decrypt_key = _pick_value(raw, _DECRYPT_KEY_NAMES)
    image_key = _pick_value(raw, _IMAGE_KEY_NAMES)
    if decrypt_key:
        secrets["decrypt_key"] = decrypt_key
    if image_key:
        secrets["image_aes_key"] = image_key
    return secrets


def summarize_environment(info: dict[str, Any] | None = None) -> str:
    """把探测结果压成一行中文摘要（供日志/界面使用）。"""

    data = info or discover_environment()
    accounts = data.get("wechat", {}).get("accounts") or []
    native = data.get("native") or {}
    ok_count = sum(1 for item in native.values() if item.get("found"))
    return (
        f"微信账号目录 {len(accounts)} 个，原生库 {ok_count}/{len(native)} 就绪，"
        f"EchoTrace 配置{'已找到' if data.get('echotrace', {}).get('config_exists') else '未找到'}"
    )


__all__ = [
    "REGISTRY_KEYS",
    "ECHOTRACE_PREFS",
    "MAX_ACCOUNT_DIRS",
    "MAX_DB_FILES_PER_ACCOUNT",
    "MAX_DB_SCAN_DEPTH",
    "EnvironmentDiscoverer",
    "discover_environment",
    "read_echotrace_config",
    "load_echotrace_secrets",
    "summarize_environment",
]

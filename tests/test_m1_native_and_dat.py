"""M1 阶段的物理单测：原生 FFI 加载、Zstd 往返、.dat 三种格式、环境探测。

这里的断言都建立在"真实调用原生库 / 真实构造加密数据"之上，
不使用 mock DLL，避免出现"测试绿但真机跑不起来"的假象。
"""

from __future__ import annotations

import ctypes
import json
import struct
from pathlib import Path

import pytest

from app.core.decrypt import dat_decryptor as dat
from app.core.native import go_decrypt, loader, wx_key, zstd_helper
from app.core import discovery

PROJECT_ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIR = PROJECT_ROOT / "native_bin"

# 一段"看起来像 JPEG"的明文：FF D8 FF 开头、FF D9 结尾，中间是可读中文
JPG_HEAD = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
JPG_BODY = "微信图片测试-内容分隔-😀".encode("utf-8") * 6


def make_jpg(size_hint: int = 96) -> bytes:
    body = (JPG_BODY * max(1, size_hint // max(1, len(JPG_BODY))))[: max(0, size_hint - len(JPG_HEAD) - 2)]
    return JPG_HEAD + body + b"\xff\xd9"


def make_png(size_hint: int = 128) -> bytes:
    head = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 8
    tail = b"IEND\xaeB`\x82"
    body = ("PNG中文测试" * 40).encode("utf-8")[: max(0, size_hint - len(head) - len(tail))]
    return head + body + tail


# ---------------------------------------------------------------------------
# 1. loader
# ---------------------------------------------------------------------------
def test_native_bin_dir_exists_and_required_binaries_present():
    assert NATIVE_DIR.is_dir(), "native_bin 目录必须随项目分发"
    for name in ("zstd.dll", "go_decrypt.dll", "wx_key.dll"):
        path = loader.resolve_binary(name)
        assert path is not None, f"未找到 {name}"
        assert path.is_file() and path.stat().st_size > 0


def test_get_native_status_shape():
    status = loader.get_native_status()
    assert set(status) >= {"zstd.dll", "go_decrypt.dll", "wx_key.dll"}
    for name, entry in status.items():
        assert entry["name"] == name
        assert isinstance(entry["found"], bool)
        assert isinstance(entry["required"], bool)
        # R1 P2-6：状态输出不得回显本机绝对路径
        assert "path" not in entry
        if entry["found"]:
            assert entry["size"] and entry["size"] > 0
            assert entry["source"] in {"native_bin", "echotrace", "echotrace#0", "echotrace#1", "echotrace#2", "other"}
            assert entry["sha256_ok"] is True, f"{name} 的哈希与清单不一致"
    assert loader.missing_required_binaries() == []


def test_native_status_has_no_absolute_paths():
    dumped = json.dumps(loader.get_native_status(), ensure_ascii=False)
    assert str(loader.NATIVE_BIN_DIR) not in dumped
    assert str(loader.ECHOTRACE_ROOT) not in dumped


def test_native_binary_loader_validate_and_locate():
    from app.core.native.loader import NativeBinaryLoader

    instance = NativeBinaryLoader()
    status = instance.validate()
    assert status.ready is True
    assert status.missing == []
    assert set(status.binaries) >= {"zstd.dll", "go_decrypt.dll", "wx_key.dll"}
    located = instance.locate("zstd.dll")
    assert located.is_file()


def test_native_binary_loader_locate_missing_raises_exporter_error():
    from app.core.native.loader import NativeBinaryLoader
    from app.core.wechat.models import ErrorCode, ExporterError

    with pytest.raises(ExporterError) as excinfo:
        NativeBinaryLoader().locate("no_such_binary_xyz.dll")
    assert excinfo.value.code is ErrorCode.SOURCE_UNAVAILABLE


def test_native_binary_loader_sync_to_project_verifies_hash(tmp_path: Path):
    from app.core.native.loader import NativeBinaryLoader

    instance = NativeBinaryLoader(target_dir=tmp_path)
    copied = instance.sync_to_project(["zstd.dll"])
    assert len(copied) == 1
    assert copied[0].is_file()
    assert instance.verify("zstd.dll", copied[0])["sha256_ok"] is True


def test_resolve_binary_unknown_name_returns_none():
    assert loader.resolve_binary("definitely_not_exists.dll") is None
    assert loader.resolve_binary("") is None


# ---------------------------------------------------------------------------
# 2. zstd.dll 真实往返
# ---------------------------------------------------------------------------
def test_zstd_roundtrip_chinese_xml():
    assert zstd_helper.zstd_available(), "zstd.dll 必须可加载"
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        "<msg><appmsg><title>订单已发货，请注意查收</title>"
        "<des>中文内容 + emoji 🚚 + 特殊符号 &amp; &lt;tag&gt;</des></appmsg></msg>"
    ).encode("utf-8")
    compressed = zstd_helper.compress_bytes(xml)
    assert zstd_helper.is_zstd(compressed)
    assert zstd_helper.decompress_bytes(compressed) == xml
    assert zstd_helper.maybe_decompress_text(compressed) == xml.decode("utf-8")


def test_zstd_roundtrip_large_text():
    large = ("第{n}条消息：这是一段用于测试大文本压缩的微信聊天内容。".format(n=i) for i in range(4000))
    raw = "\n".join(large).encode("utf-8")
    assert len(raw) > 100_000
    compressed = zstd_helper.compress_bytes(raw, level=9)
    assert len(compressed) < len(raw)
    assert zstd_helper.decompress_bytes(compressed) == raw


def test_zstd_streaming_path_matches_known_path():
    raw = ("流式解压测试" * 3000).encode("utf-8")
    compressed = zstd_helper.compress_bytes(raw)
    lib = zstd_helper._lib()
    assert lib.content_size(compressed) == len(raw)
    assert lib.decompress_streaming(compressed, zstd_helper.DEFAULT_MAX_OUTPUT_BYTES) == raw


def test_zstd_helpers_on_non_zstd_input():
    assert zstd_helper.is_zstd(b"plain text") is False
    assert zstd_helper.is_zstd(b"") is False
    assert zstd_helper.maybe_decompress_text(None) == ""
    assert zstd_helper.maybe_decompress_text("abc") == "abc"
    assert zstd_helper.maybe_decompress_text(b"abc") == "abc"
    with pytest.raises(zstd_helper.ZstdError):
        zstd_helper.decompress_bytes(b"")


# ---------------------------------------------------------------------------
# 3. go_decrypt.dll / wx_key.dll 绑定
# ---------------------------------------------------------------------------
GO_DECRYPT_EXPORTS = ("ValidateKey", "DecryptDatabase", "ForceUnlockFile", "CloseSelfFileHandles", "FreeString")
WX_KEY_EXPORTS = ("InitializeHook", "PollKeyData", "GetStatusMessage", "CleanupHook", "GetLastErrorMsg")


def test_go_decrypt_dll_loads_and_binds_all_exports():
    path = loader.resolve_binary("go_decrypt.dll")
    assert path is not None
    lib = ctypes.WinDLL(str(path))
    for name in GO_DECRYPT_EXPORTS:
        assert hasattr(lib, name), f"go_decrypt.dll 缺少导出 {name}"
    client = go_decrypt.GoDecryptClient()
    assert client.dll_path == path
    assert go_decrypt.go_decrypt_available() is True
    # 不传密钥时必须直接拒绝，绝不调用 DLL
    assert client.validate_key(str(path), "") is False
    with pytest.raises(go_decrypt.GoDecryptError):
        client.decrypt_database(str(path), str(path.with_suffix(".out")), "")


def test_wx_key_dll_loads_and_binds_all_exports():
    path = loader.resolve_binary("wx_key.dll")
    assert path is not None
    lib = ctypes.WinDLL(str(path))
    for name in WX_KEY_EXPORTS:
        assert hasattr(lib, name), f"wx_key.dll 缺少导出 {name}"
    assert wx_key.wx_key_available() is True
    processes = wx_key.find_wechat_pids()
    assert isinstance(processes, list)
    for item in processes:
        assert set(item) >= {"pid", "name", "exe"}
        assert item["name"].lower() in {n.lower() for n in wx_key.WECHAT_PROCESS_NAMES}


def test_wx_key_extractor_rejects_bad_pid():
    extractor = wx_key.WxKeyExtractor()
    with pytest.raises(wx_key.WxKeyError):
        extractor.extract_key(target_pid=0, timeout_seconds=0.5)


def test_wx_key_cleanup_runs_even_when_timeout(monkeypatch):
    """超时也必须调用 CleanupHook（否则微信进程残留钩子）。"""

    calls: list[str] = []
    extractor = wx_key.WxKeyExtractor()
    lib = extractor._lib.lib
    monkeypatch.setattr(lib, "InitializeHook", lambda pid: calls.append("init") or True)
    monkeypatch.setattr(lib, "PollKeyData", lambda buf, size: False)
    monkeypatch.setattr(lib, "GetStatusMessage", lambda buf, size, level: False)
    monkeypatch.setattr(lib, "CleanupHook", lambda: calls.append("cleanup") or True)
    with pytest.raises(wx_key.WxKeyError):
        extractor.extract_key(target_pid=1234, timeout_seconds=1.0)
    assert calls == ["init", "cleanup"]


# ---------------------------------------------------------------------------
# 4. .dat 三种格式
# ---------------------------------------------------------------------------
def test_v3_xor_roundtrip_with_auto_derived_key(tmp_path: Path):
    plain = make_jpg(400)
    key = 0x5A
    encrypted = dat.build_v3_dat(plain, key)

    assert dat.detect_dat_version(encrypted) == dat.VERSION_V3
    assert dat.guess_v3_xor_key(encrypted) == key
    decrypted, ext = dat.decrypt_dat_bytes(encrypted)  # 不传 key，走自动推导
    assert decrypted == plain
    assert ext == ".jpg"

    # 源 .dat 放在"微信数据树"里，解码产物必须写到树外（R3 M1-P1-1 后不再允许同目录）
    src_dir = tmp_path / "wechat" / "msg" / "image"
    src_dir.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "export" / "images"
    out_dir.mkdir(parents=True, exist_ok=True)
    source = src_dir / "v3.dat"
    source.write_bytes(encrypted)
    data, ext2 = dat.decrypt_dat_file(source, out_dir / "v3.jpg")
    assert data == plain and ext2 == ".jpg"
    assert (out_dir / "v3.jpg").read_bytes() == plain


def test_v3_png_detection():
    plain = make_png(256)
    encrypted = dat.build_v3_dat(plain, 0x11)
    decrypted, ext = dat.decrypt_dat_bytes(encrypted)
    assert decrypted == plain
    assert ext == ".png"


def test_v4_v1_roundtrip_multiple_alignment_branches():
    plain = make_jpg(600)
    for aes_len in (32, 20, 48):  # 32/48 命中"余数 0 再加一块"，20 命中普通补齐
        encrypted = dat.build_v4_dat(
            plain, aes_key=dat.DEFAULT_V1_AES_KEY, version=dat.VERSION_V4_V1, aes_plain_len=aes_len
        )
        assert encrypted[:6] == dat.V4_MAGIC_V1
        assert dat.detect_dat_version(encrypted) == dat.VERSION_V4_V1
        probe = dat.probe_dat(encrypted)
        assert probe.aes_size == aes_len
        decrypted, ext = dat.decrypt_dat_bytes(encrypted)
        assert decrypted == plain, f"aes_plain_len={aes_len} 时解密结果不一致"
        assert ext == ".jpg"


def test_v4_v2_roundtrip_with_custom_key():
    plain = make_png(512)
    aes_key = bytes.fromhex("00112233445566778899aabbccddeeff")
    encrypted = dat.build_v4_dat(plain, aes_key=aes_key, version=dat.VERSION_V4_V2, aes_plain_len=24)
    assert encrypted[:6] == dat.V4_MAGIC_V2
    decrypted, ext = dat.decrypt_dat_bytes(encrypted, aes_key=aes_key.hex())
    assert decrypted == plain
    assert ext == ".png"

    with pytest.raises(dat.DatDecryptError, match="V4-V2"):
        dat.decrypt_dat_bytes(encrypted)  # 缺密钥必须报错而不是瞎解


def test_v4_wrong_key_raises_instead_of_returning_garbage():
    plain = make_jpg(256)
    encrypted = dat.build_v4_dat(plain, aes_key=dat.DEFAULT_V1_AES_KEY, aes_plain_len=32)
    with pytest.raises(dat.DatDecryptError):
        dat.decrypt_dat_bytes(encrypted, aes_key=b"0123456789abcdef")


def test_derive_v4_xor_key_from_jpg_tail():
    plain = make_jpg(200)
    encrypted = dat.build_v4_dat(plain, aes_key=dat.DEFAULT_V1_AES_KEY, xor_key=0x9C)
    assert dat.derive_v4_xor_key(encrypted) == 0x9C


def test_parse_xor_key_accepts_common_forms():
    assert dat.parse_xor_key(0x37) == 0x37
    assert dat.parse_xor_key("0x37") == 0x37
    assert dat.parse_xor_key("55") == 55
    assert dat.parse_xor_key(b"\x37") == 0x37
    assert dat.parse_xor_key("#37") == 0x37
    assert dat.parse_xor_key(None) is None
    assert dat.parse_xor_key(True) is None
    assert dat.parse_xor_key("zzz") is None
    assert dat.parse_xor_key(300) is None


def test_detect_image_ext_known_magic():
    assert dat.detect_image_ext(make_jpg(64)) == ".jpg"
    assert dat.detect_image_ext(make_png(64)) == ".png"
    assert dat.detect_image_ext(b"GIF89a.....") == ".gif"
    assert dat.detect_image_ext(b"RIFF....WEBP") == ".webp"
    assert dat.detect_image_ext(b"BM....") == ".bmp"
    assert dat.detect_image_ext(b"not-an-image") == ""


def test_dat_header_layout_is_15_bytes():
    plain = make_jpg(300)
    encrypted = dat.build_v4_dat(plain, aes_key=dat.DEFAULT_V1_AES_KEY, aes_plain_len=32)
    aes_size, xor_size = struct.unpack("<II", encrypted[6:14])
    assert encrypted[14:15] == b"\x00"
    assert dat.V4_HEADER_SIZE == 15
    assert aes_size == 32
    assert xor_size == 2
    # 正文长度 = AES(32 + 16 填充) + raw + xor
    assert len(encrypted) - 15 == 48 + (len(plain) - 32 - 2) + 2


# ---------------------------------------------------------------------------
# 5. discovery
# ---------------------------------------------------------------------------
def test_discover_environment_structure_and_no_secret_leak(tmp_path: Path, monkeypatch):
    secret = "0123456789abcdef0123456789abcdef" * 2
    image_key = "00112233445566778899aabbccddeeff"
    prefs = tmp_path / "shared_preferences.json"
    prefs.write_text(
        json.dumps(
            {
                "flutter.decryptKey": secret,
                "flutter.imageAesKey": image_key,
                "flutter.dataPath": str(tmp_path),
                "flutter.decryptedDir": str(tmp_path),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(discovery, "ECHOTRACE_PREFS", prefs)

    info = discovery.discover_environment()
    assert set(info) == {"generated_at", "wechat", "echotrace", "native", "warnings"}
    assert set(info["wechat"]) >= {"registry", "data_roots", "accounts", "processes"}
    assert isinstance(info["wechat"]["data_roots"], list)
    assert isinstance(info["wechat"]["accounts"], list)
    assert set(info["echotrace"]) >= {
        "config_exists",
        "decrypted_dir",
        "has_decrypt_key",
        "has_image_aes_key",
    }
    # R1 P1-7 / P2-6：不回显配置文件绝对路径、不 dump 注册表原值
    assert "config_path" not in info["echotrace"]
    assert "entries" not in info["wechat"]["registry"]
    assert "install_path" not in info["wechat"]
    assert "install_dir" not in info["echotrace"]
    assert info["echotrace"]["config_exists"] is True
    assert info["echotrace"]["has_decrypt_key"] is True
    assert info["echotrace"]["has_image_aes_key"] is True
    assert info["echotrace"]["decrypted_dir"] == str(tmp_path)
    assert isinstance(info["native"], dict) and info["native"]

    text = json.dumps(info, ensure_ascii=False)
    assert secret not in text
    assert image_key not in text
    assert "decryptKey" not in text
    assert "imageAesKey" not in text

    secrets = discovery.load_echotrace_secrets()
    assert secrets["decrypt_key"] == secret
    assert secrets["image_aes_key"] == image_key


def test_discover_environment_without_prefs(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(discovery, "ECHOTRACE_PREFS", tmp_path / "missing.json")
    info = discovery.discover_environment()
    assert info["echotrace"]["config_exists"] is False
    assert info["echotrace"]["has_decrypt_key"] is False
    assert info["echotrace"]["has_image_aes_key"] is False
    assert discovery.load_echotrace_secrets() == {}
    assert isinstance(info["warnings"], list) and info["warnings"]
    assert "原生库" in discovery.summarize_environment(info)


def test_install_dir_is_reported_separately_not_as_data_root(tmp_path: Path, monkeypatch):
    """注册表里存的可能是安装目录（本机就是 D:\\Huorong\\Weixin），不能当成数据目录。"""

    install = tmp_path / "Weixin"
    install.mkdir()
    (install / "Weixin.exe").write_bytes(b"MZ" + b"\x00" * 32)
    fake_registry = {
        "readable": True,
        "entries": {r"HKCU\Software\Tencent\Weixin": {"InstallPath": str(install)}},
        "error": None,
    }
    monkeypatch.setattr(discovery, "_registry_read", lambda: fake_registry)
    monkeypatch.setattr(discovery, "_local_processes", lambda: [])
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty_appdata"))

    info = discovery.discover_environment()
    assert info["wechat"]["install_found"] is True
    assert str(install) not in info["wechat"]["data_roots"]
    assert info["wechat"]["accounts"] == []


def test_accounts_are_discovered_under_xwechat_files(tmp_path: Path, monkeypatch):
    root = tmp_path / "xwechat_files"
    db_storage = root / "wxid_demo123" / "db_storage"
    db_storage.mkdir(parents=True)
    (db_storage / "session.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * (1024 * 1024))
    (db_storage / "contact.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * 128)
    # 附属文件应被计入 db_count（这里只统计 *.db），但不应影响账号识别
    (db_storage / "session.db-wal").write_bytes(b"\x00" * 16)

    monkeypatch.setattr(discovery, "_candidate_data_roots", lambda registry: [root])
    monkeypatch.setattr(discovery, "_local_processes", lambda: [])
    info = discovery.discover_environment()
    accounts = info["wechat"]["accounts"]
    assert len(accounts) == 1
    assert accounts[0]["wxid"] == "wxid_demo123"
    assert accounts[0]["db_count"] == 2
    assert accounts[0]["db_size_mb"] > 0


# ---------------------------------------------------------------------------
# 8. 白盒审查 R1 回归：路径别名 / 原子写 / Zstd 预算 / Hook 并发与脱敏
# ---------------------------------------------------------------------------
def _write_fake_sqlite(path: Path, payload: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"SQLite format 3\x00" + payload)
    return path


def test_pathguard_rejects_same_file(tmp_path: Path):
    from app.core.native import pathguard
    from app.core.wechat.models import ErrorCode, ExporterError

    target = tmp_path / "a.dat"
    target.write_bytes(b"x")
    with pytest.raises(ExporterError) as excinfo:
        pathguard.ensure_distinct(target, target, what="解密")
    assert excinfo.value.code is ErrorCode.PATH_REJECTED


def test_pathguard_rejects_output_inside_source_tree(tmp_path: Path):
    from app.core.native import pathguard
    from app.core.wechat.models import ErrorCode, ExporterError

    source_root = tmp_path / "db_storage"
    source_root.mkdir()
    target = source_root / "decrypted" / "session.db"
    with pytest.raises(ExporterError) as excinfo:
        pathguard.ensure_outside(target, [source_root], what="解密产物")
    assert excinfo.value.code is ErrorCode.PATH_REJECTED


def test_atomic_write_keeps_old_content_when_validator_fails(tmp_path: Path):
    from app.core.native import pathguard
    from app.core.wechat.models import ErrorCode, ExporterError

    target = tmp_path / "out.bin"
    target.write_bytes(b"OLD-CONTENT")

    def _never(_path: Path) -> None:
        raise ExporterError(ErrorCode.DB_READ_FAILED, "校验失败")

    with pytest.raises(ExporterError):
        pathguard.atomic_write_bytes(target, b"NEW-CONTENT", validator=_never, what="测试写盘")
    assert target.read_bytes() == b"OLD-CONTENT"
    assert not list(tmp_path.glob(".wxexp-*.tmp"))


def test_go_decrypt_rejects_same_source_and_target(tmp_path: Path):
    from app.core.wechat.models import ErrorCode, ExporterError

    source = _write_fake_sqlite(tmp_path / "db_storage" / "session.db")
    client = go_decrypt.GoDecryptor()
    with pytest.raises(ExporterError) as excinfo:
        client.decrypt_database(source, source, "ab" * 16)
    assert excinfo.value.code is ErrorCode.PATH_REJECTED


def test_go_decrypt_batch_rejects_output_dir_in_source_tree(tmp_path: Path):
    from app.core.wechat.models import ErrorCode, ExporterError

    data_root = tmp_path / "xwechat_files"
    _write_fake_sqlite(data_root / "wxid_demo" / "db_storage" / "session.db")
    out_dir = data_root / "wxid_demo" / "db_storage" / "decrypted"
    client = go_decrypt.GoDecryptor()
    with pytest.raises(ExporterError) as excinfo:
        client.batch_decrypt(data_root, out_dir, "ab" * 16)
    assert excinfo.value.code is ErrorCode.PATH_REJECTED


def test_dat_decrypt_rejects_same_path(tmp_path: Path):
    from app.core.wechat.models import ErrorCode, ExporterError

    raw = make_jpg(256)
    dat_file = tmp_path / "same.dat"
    dat_file.write_bytes(dat.build_v4_dat(raw, aes_key=dat.DEFAULT_V1_AES_KEY, xor_key=0x37))
    with pytest.raises(ExporterError) as excinfo:
        dat.decrypt_dat_file(dat_file, dat_file, xor_key=0x37)
    assert excinfo.value.code is ErrorCode.PATH_REJECTED


def test_dat_decrypt_rejects_oversized_input(tmp_path: Path, monkeypatch):
    from app.core.wechat.models import ErrorCode, ExporterError

    monkeypatch.setattr(dat, "MAX_DAT_BYTES", 16)
    big = tmp_path / "big.dat"
    big.write_bytes(b"\xff\xd8\xff" + b"0" * 64)
    with pytest.raises(ExporterError) as excinfo:
        dat.read_dat_bytes(big)
    assert excinfo.value.code is ErrorCode.DB_READ_FAILED


def test_zstd_known_size_budget_rejected_before_alloc():
    raw = b"A" * 500_000
    compressed = zstd_helper.compress_bytes(raw)
    with pytest.raises(zstd_helper.ZstdLimitError):
        zstd_helper.decompress_bytes(compressed, max_output_bytes=1024)
    assert zstd_helper.decompress_bytes(compressed, max_output_bytes=1_000_000) == raw


def test_zstd_streaming_budget_rejected():
    raw = b"B" * 500_000
    compressed = zstd_helper.compress_bytes(raw)
    lib = zstd_helper._lib()
    with pytest.raises(zstd_helper.ZstdLimitError):
        lib.decompress_streaming(compressed, 2048)


def test_normalize_timeout_rejects_non_finite_and_out_of_range():
    from app.core.wechat.models import ErrorCode, ExporterError

    for bad in (0.0, 0.5, -1.0, float("nan"), float("inf"), 301.0, 1e9):
        with pytest.raises(ExporterError) as excinfo:
            wx_key.normalize_timeout(bad)
        assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT
    assert wx_key.normalize_timeout(45) == 45.0
    assert wx_key.normalize_timeout(1.0) == 1.0
    assert wx_key.normalize_timeout(300.0) == 300.0


def test_wx_key_conflict_when_hook_already_held():
    extractor = wx_key.WxKeyExtractor()
    assert wx_key._HOOK_LOCK.acquire(blocking=False) is True
    try:
        with pytest.raises(wx_key.WxKeyConflict):
            extractor.extract_key(target_pid=4321, timeout_seconds=1.0)
    finally:
        wx_key._HOOK_LOCK.release()


def test_wx_key_init_failure_still_cleans_up(monkeypatch):
    calls: list[str] = []
    extractor = wx_key.WxKeyExtractor()
    lib = extractor._lib.lib
    monkeypatch.setattr(lib, "InitializeHook", lambda pid: calls.append("init") or False)
    monkeypatch.setattr(lib, "GetStatusMessage", lambda buf, size, level: False)
    monkeypatch.setattr(lib, "CleanupHook", lambda: calls.append("cleanup") or True)
    with pytest.raises(wx_key.WxKeyError):
        extractor.extract_key(target_pid=1234, timeout_seconds=1.0)
    assert calls == ["init", "cleanup"]


def test_wx_key_status_callback_never_leaks_key_material(monkeypatch):
    secret = "9f" * 32
    stages: list[str] = []
    extractor = wx_key.WxKeyExtractor()
    lib = extractor._lib.lib

    def _poll(buffer, size):
        ctypes.memmove(buffer, secret.encode("ascii") + b"\x00", len(secret) + 1)
        return True

    monkeypatch.setattr(lib, "InitializeHook", lambda pid: True)
    monkeypatch.setattr(lib, "PollKeyData", _poll)
    monkeypatch.setattr(lib, "GetStatusMessage", lambda buf, size, level: False)
    monkeypatch.setattr(lib, "CleanupHook", lambda: True)

    key = extractor.extract_key(target_pid=999, timeout_seconds=5.0, status_cb=lambda stage, _level: stages.append(stage))
    assert key == secret
    assert stages and set(stages) <= wx_key.SAFE_STAGES
    assert all(secret not in item for item in stages)
    assert secret[:8] not in " ".join(stages)


# ---------------------------------------------------------------------------
# 第 9 节：Codex R3 复审的 M1 收口反例（源树边界 / 硬预算 / 清理失败 / 完整性）
# ---------------------------------------------------------------------------


def _fake_wx_key_extractor(monkeypatch, *, init_ok=True, poll_key=None, cleanup_ok=True):
    """构造一个可控的 WxKeyExtractor（真实 ctypes 对象，只替换 DLL 导出行为）。"""

    extractor = wx_key.WxKeyExtractor()
    lib = extractor._lib.lib
    monkeypatch.setattr(lib, "InitializeHook", lambda pid: init_ok)
    monkeypatch.setattr(lib, "GetStatusMessage", lambda buf, size, level: False)
    monkeypatch.setattr(lib, "CleanupHook", lambda: cleanup_ok)
    if poll_key is None:
        monkeypatch.setattr(lib, "PollKeyData", lambda buf, size: False)
    else:

        def _poll(buffer, size):
            ctypes.memmove(buffer, poll_key.encode("ascii") + b"\x00", len(poll_key) + 1)
            return True

        monkeypatch.setattr(lib, "PollKeyData", _poll)
    return extractor


def test_dat_decrypt_rejects_output_inside_source_tree(tmp_path: Path):
    """R3 M1-P1-1：DAT 产物换个文件名也不许落回源 .dat 所在目录。"""

    from app.core.wechat.models import ErrorCode, ExporterError

    src_dir = tmp_path / "msg" / "image" / "2024-06"
    src_dir.mkdir(parents=True)
    dat_file = src_dir / "abc.dat"
    dat_file.write_bytes(dat.build_v4_dat(make_jpg(256), aes_key=dat.DEFAULT_V1_AES_KEY, xor_key=0x37))

    with pytest.raises(ExporterError) as excinfo:
        dat.decrypt_dat_file(dat_file, src_dir / "renamed.jpg", xor_key=0x37)
    assert excinfo.value.code is ErrorCode.PATH_REJECTED
    assert not (src_dir / "renamed.jpg").exists()


def test_dat_image_decryptor_rejects_source_tree_output(tmp_path: Path):
    """R3 M1-P1-1：契约入口 ``DatImageDecryptor.decrypt`` 同样受源树约束。"""

    from app.core.wechat.models import ErrorCode, ExporterError

    src_dir = tmp_path / "wechat" / "msg" / "attach"
    src_dir.mkdir(parents=True)
    dat_file = src_dir / "x.dat"
    dat_file.write_bytes(dat.build_v4_dat(make_png(256), aes_key=dat.DEFAULT_V1_AES_KEY, xor_key=0x37))

    decryptor = dat.DatImageDecryptor()
    with pytest.raises(ExporterError) as excinfo:
        decryptor.decrypt(dat_file, src_dir / "copy.png", xor_key=0x37)
    assert excinfo.value.code is ErrorCode.PATH_REJECTED


def test_dat_image_decryptor_writes_outside_source_tree(tmp_path: Path):
    """反向验证：写到源树外仍然正常工作（约束不能把正常路径也挡掉）。"""

    src_dir = tmp_path / "msg" / "image"
    src_dir.mkdir(parents=True)
    plain = make_jpg(256)
    dat_file = src_dir / "ok.dat"
    dat_file.write_bytes(dat.build_v4_dat(plain, aes_key=dat.DEFAULT_V1_AES_KEY, xor_key=0x37))

    out_dir = tmp_path / "export" / "images"
    out_dir.mkdir(parents=True)
    result = dat.DatImageDecryptor().decrypt(dat_file, out_dir / "ok.jpg", xor_key=0x37)
    assert result.success is True
    assert Path(result.output).read_bytes() == plain


def test_zstd_budget_hard_cap_is_not_raisable():
    """R3 M1-P1-2：32 MB 是硬上限，调用方不许抬高。"""

    from app.core.wechat.models import ErrorCode, ExporterError

    assert zstd_helper.HARD_MAX_OUTPUT_BYTES == 32_000_000
    with pytest.raises(ExporterError) as excinfo:
        zstd_helper.decompress_bytes(b"\x28\xb5\x2f\xfd", max_output_bytes=32_000_001)
    assert excinfo.value.code is ErrorCode.VALIDATION_ERROR


@pytest.mark.parametrize("bad", [True, 1.5, "1000", 0, -1])
def test_zstd_budget_rejects_loose_types(bad):
    """R3 M1-P1-2 / M1 P2：bool、浮点、字符串、非正数一律拒绝（不再 int() 强转）。"""

    from app.core.wechat.models import ErrorCode, ExporterError

    with pytest.raises(ExporterError) as excinfo:
        zstd_helper.decompress_bytes(b"\x28\xb5\x2f\xfd", max_output_bytes=bad)
    assert excinfo.value.code is ErrorCode.INVALID_ARGUMENT


def test_zstd_helper_constructor_rejects_oversized_budget():
    from app.core.wechat.models import ExporterError

    with pytest.raises(ExporterError):
        zstd_helper.ZstdHelper(max_output_bytes=100_000_000)


def test_zstd_rejects_oversized_input(monkeypatch):
    """R3 M1-P1-2：压缩输入也设上限，避免先 bytes(data) 全量复制。"""

    from app.core.wechat.models import ErrorCode, ExporterError

    monkeypatch.setattr(zstd_helper, "MAX_INPUT_BYTES", 16)
    with pytest.raises(ExporterError) as excinfo:
        zstd_helper.compress_bytes(b"C" * 64)
    assert excinfo.value.code is ErrorCode.VALIDATION_ERROR
    with pytest.raises(ExporterError) as excinfo:
        zstd_helper.decompress_bytes(b"\x28\xb5\x2f\xfd" + b"C" * 64)
    assert excinfo.value.code is ErrorCode.VALIDATION_ERROR


def test_wx_key_cleanup_failure_after_success_raises(monkeypatch):
    """R3 M1-P1-3：提取成功但清理未确认 → 不报 cleaned，改抛错。"""

    secret = "ab" * 32
    stages: list[str] = []
    extractor = _fake_wx_key_extractor(monkeypatch, poll_key=secret, cleanup_ok=False)

    with pytest.raises(wx_key.WxKeyError) as excinfo:
        extractor.extract_key(target_pid=1234, timeout_seconds=5.0, status_cb=lambda s, _l: stages.append(s))
    assert "清理未确认" in str(excinfo.value)
    assert extractor.last_cleanup_ok is False
    assert wx_key.STAGE_HOOK_CLEANUP_FAILED in stages
    assert wx_key.STAGE_HOOK_CLEANED not in stages


def test_wx_key_cleanup_failure_preserves_original_error(monkeypatch):
    """R3 M1-P1-3：原本就在抛异常时保留原异常，同时留下可观测的清理失败状态。"""

    stages: list[str] = []
    extractor = _fake_wx_key_extractor(monkeypatch, init_ok=False, cleanup_ok=False)

    with pytest.raises(wx_key.WxKeyError) as excinfo:
        extractor.extract_key(target_pid=1234, timeout_seconds=1.0, status_cb=lambda s, _l: stages.append(s))
    assert "初始化 Hook 失败" in str(excinfo.value)
    assert extractor.last_cleanup_ok is False
    assert wx_key.STAGE_HOOK_CLEANUP_FAILED in stages
    assert wx_key.STAGE_HOOK_CLEANED not in stages


def test_wx_key_cleanup_failure_when_cleanup_raises(monkeypatch):
    """R3 M1-P1-3：CleanupHook 直接抛异常也算清理失败，不能伪报 cleaned。"""

    stages: list[str] = []
    extractor = _fake_wx_key_extractor(monkeypatch, poll_key="cd" * 32)
    lib = extractor._lib.lib

    def _boom():
        raise OSError("cleanup failed")

    monkeypatch.setattr(lib, "CleanupHook", _boom)

    with pytest.raises(wx_key.WxKeyError):
        extractor.extract_key(target_pid=4321, timeout_seconds=5.0, status_cb=lambda s, _l: stages.append(s))
    assert extractor.last_cleanup_ok is False
    assert wx_key.STAGE_HOOK_CLEANED not in stages


def test_wx_key_cleanup_ok_still_reports_cleaned(monkeypatch):
    """反向验证：清理成功时仍发 cleaned，且不抛错。"""

    secret = "ef" * 32
    stages: list[str] = []
    extractor = _fake_wx_key_extractor(monkeypatch, poll_key=secret, cleanup_ok=True)
    key = extractor.extract_key(target_pid=999, timeout_seconds=5.0, status_cb=lambda s, _l: stages.append(s))
    assert key == secret
    assert extractor.last_cleanup_ok is True
    assert wx_key.STAGE_HOOK_CLEANED in stages
    assert wx_key.STAGE_HOOK_CLEANUP_FAILED not in stages


def test_wx_key_extract_reports_auto_selected_pid(monkeypatch):
    """R3 M1 P2：自动选择 PID 时 ``KeyExtractionResult.target_pid`` 必须是真实 PID。"""

    monkeypatch.setattr(
        wx_key,
        "find_wechat_pids",
        lambda: [{"pid": 1111, "memory_mb": 10.0}, {"pid": 4321, "memory_mb": 900.0}],
    )
    extractor = _fake_wx_key_extractor(monkeypatch, poll_key="12" * 32, cleanup_ok=True)
    result = extractor.extract(target_pid=None, timeout_seconds=5.0)
    assert result.target_pid == 4321
    assert result.key_hex == "12" * 32


def test_go_decrypt_handle_ops_return_none(monkeypatch):
    """R3 M1-P1-4：``force_unlock_file`` / ``close_self_file_handles`` 对齐 §2 返回 None。"""

    client = go_decrypt.GoDecryptor()
    stub = type("StubLib", (), {})()
    stub.lib = type("Inner", (), {})()
    stub.lib.ForceUnlockFile = lambda path: 0
    stub.lib.CloseSelfFileHandles = lambda path: 0
    stub.read_and_free = lambda ptr: ""
    stub.dll_path = client._lib.dll_path
    monkeypatch.setattr(client, "_lib", stub)

    assert client.force_unlock_file("D:/www/x.db") is None
    assert client.close_self_file_handles("D:/www/x.db") is None


def test_go_decrypt_batch_skips_handle_ops_by_default(tmp_path: Path, monkeypatch):
    """R3 M1-P1-4：``batch_decrypt`` 默认对源库零副作用；显式 ``unlock_handles`` 才动手。"""

    data_root = tmp_path / "xwechat_files"
    _write_fake_sqlite(data_root / "wxid_demo" / "db_storage" / "session.db")
    import tempfile

    out_dir = Path(tempfile.mkdtemp(prefix="wxout-"))

    client = go_decrypt.GoDecryptor()
    unlock_calls: list[str] = []
    handle_calls: list[str] = []
    monkeypatch.setattr(client, "force_unlock_file", lambda p: unlock_calls.append(str(p)))
    monkeypatch.setattr(client, "close_self_file_handles", lambda p: handle_calls.append(str(p)))
    # 真解密必然失败（没有合法密钥/真实库），但句柄副作用是否发生与结果无关
    monkeypatch.setattr(client, "decrypt_database", lambda *a, **k: None)

    client.batch_decrypt(data_root, out_dir, "ab" * 16)
    assert unlock_calls == []
    assert handle_calls == []

    client.batch_decrypt(data_root, out_dir, "ab" * 16, unlock_handles=True)
    assert unlock_calls
    assert handle_calls


def test_go_decrypt_rejects_truncated_sqlite(tmp_path: Path):
    """R3 M1-P1-5：文件头合法但正文截断的库必须被判损坏。"""

    import sqlite3

    from app.core.wechat.models import ExporterError

    good = tmp_path / "good.db"
    conn = sqlite3.connect(good)
    conn.execute("CREATE TABLE t(a INTEGER)")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    conn.close()

    broken = tmp_path / "broken.db"
    raw = good.read_bytes()
    broken.write_bytes(raw[: len(go_decrypt.SQLITE_HEADER) + 8])

    assert broken.read_bytes().startswith(go_decrypt.SQLITE_HEADER)
    with pytest.raises(ExporterError):
        go_decrypt._validate_sqlite(broken)


def test_go_decrypt_accepts_valid_sqlite(tmp_path: Path):
    import sqlite3

    good = tmp_path / "ok.db"
    conn = sqlite3.connect(good)
    conn.execute("CREATE TABLE t(a INTEGER)")
    conn.execute("INSERT INTO t VALUES (7)")
    conn.commit()
    conn.close()
    go_decrypt._validate_sqlite(good)  # 不抛错即通过


def test_go_decrypt_manifest_uses_unique_temp(tmp_path: Path):
    """R3 M1 P2：清单用唯一临时名，写完不留 ``.part`` 残渣。"""

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    go_decrypt._save_manifest(out_dir, {"a/session.db": {"size": 1, "mtime_ns": 2}})
    target = out_dir / ".decrypt_manifest.json"
    assert target.is_file()
    assert json.loads(target.read_text(encoding="utf-8"))["a/session.db"]["size"] == 1
    assert list(out_dir.glob("*.part")) == []


def test_environment_discoverer_exposes_read_echotrace_config():
    """R3 M1 P2：``EnvironmentDiscoverer`` 补齐 ``read_echotrace_config()``。"""

    discoverer = discovery.EnvironmentDiscoverer()
    assert hasattr(discoverer, "read_echotrace_config")
    config = discoverer.read_echotrace_config()
    assert config is None or isinstance(config, type(discovery.read_echotrace_config()) if config else type(None))


# ---------------------------------------------------------------- R5（M1 最后两处）


def test_r5_decrypt_dat_file_none_output_returns_in_memory_without_writing_source_dir(
    tmp_path: Path,
) -> None:
    """R5 P1：``output_path=None`` 必须是纯内存解密，绝不往源目录写文件。"""
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF" + b"payload" * 5 + b"\xff\xd9"
    encrypted = dat.build_v4_dat(jpeg, aes_key=dat.DEFAULT_V1_AES_KEY)
    src = tmp_path / "src_dir"
    src.mkdir()
    dat_path = src / "image.dat"
    dat_path.write_bytes(encrypted)
    before = {p.name for p in src.iterdir()}

    plain, ext = dat.decrypt_dat_file(str(dat_path))

    assert plain == jpeg
    assert ext == ".jpg"
    # 源目录里一个新文件都不许出现（旧实现会写 image.jpg，再被 ensure_outside 拒掉）
    assert {p.name for p in src.iterdir()} == before


def test_r5_maybe_decompress_text_rejects_oversized_buffers_before_copy(monkeypatch) -> None:
    """R5 P2：超限缓冲要在 ``bytes(value)`` 之前被拒（不能先全量复制一份）。"""
    from app.core.wechat.models import ErrorCode, ExporterError

    monkeypatch.setattr(zstd_helper, "MAX_INPUT_BYTES", 16)

    for oversized in (bytearray(b"x" * 64), memoryview(b"y" * 64), b"z" * 64):
        with pytest.raises(ExporterError) as exc:
            zstd_helper.maybe_decompress_text(oversized)
        assert exc.value.code == ErrorCode.DB_READ_FAILED

    # 边界内仍然正常工作
    assert zstd_helper.maybe_decompress_text(b"hello") == "hello"


def test_r6_memoryview_uses_nbytes_not_len(monkeypatch: pytest.MonkeyPatch) -> None:
    """R6 M1-P2-1：多字节 itemsize 的 memoryview 的 ``len()`` 是元素数。

    ``len(view) <= cap < view.nbytes`` 时若用 ``len()`` 判上限，8 字节元素的大缓冲
    会被放行，然后在 ``bytes(view)`` 里整份复制 —— 必须在复制前按 ``nbytes`` 拒绝。
    """

    import array

    from app.core.wechat.models import ExporterError

    monkeypatch.setattr(zstd_helper, "MAX_INPUT_BYTES", 64)

    big = array.array("Q", [7] * 64)  # 64 个元素 = 512 字节
    view = memoryview(big)
    assert len(view) == 64 and view.nbytes == 512

    with pytest.raises(ExporterError) as exc:
        zstd_helper.maybe_decompress_text(view)
    assert "已拒绝处理" in exc.value.message

    # 解压入口同样要在复制前拒绝
    with pytest.raises(ExporterError):
        zstd_helper.decompress_bytes(view)

    # 单字节 memoryview 行为不变
    small = memoryview(b"hello")
    assert zstd_helper.maybe_decompress_text(small) == "hello"

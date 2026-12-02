"""微信 ``.dat`` 图片解密（V3 单字节 XOR / V4-V1 / V4-V2）。

三种格式的判定与解密规则（与 EchoTrace ``ImageDecryptCore`` 及社区实现一致）：

===========  ==========================  ==========================================
格式          文件头                       加密方式
===========  ==========================  ==========================================
V3（旧版）    无                          整文件单字节 XOR（密钥由图片魔数反推）
V4-V1        ``07 08 56 31 08 07``       AES-128-ECB（固定密钥） + 尾部 XOR
V4-V2        ``07 08 56 32 08 07``       AES-128-ECB（进程内存密钥） + 尾部 XOR
===========  ==========================  ==========================================

V4 的 15 字节头部布局::

    0..5    6 字节签名
    6..9    uint32 LE  aes_size   —— AES 段**未填充前**的长度
    10..13  uint32 LE  xor_size   —— 尾部 XOR 段长度
    14      1 字节填充（保留）

正文（``data[15:]``）由三段拼成：``[AES-ECB 密文][明文 raw][XOR 密文]``。
AES 段的密文长度需按 16 字节对齐还原：``aligned = aes_size + (16 - aes_size % 16)``，
未余数时再加一个完整块（``aes_size + 16``），这与微信实际写入的 PKCS7 结果一致。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.core.native.pathguard import atomic_write_bytes, ensure_distinct, ensure_outside
from app.core.wechat.models import DecryptResult, ErrorCode, ExporterError

#: V4-V1 固定 AES 密钥（16 字节）
DEFAULT_V1_AES_KEY: Final[bytes] = b"cfcd208495d565ef"

#: 单个 ``.dat`` 允许的最大字节数（白盒审查 R1 P2-3：禁止整文件无上限读入）
MAX_DAT_BYTES: Final[int] = 128 * 1024 * 1024

#: V4 尾部 XOR 的默认密钥（缩略图 ``_t.dat`` 可反推出真实值）
V4_DEFAULT_XOR_KEY: Final[int] = 0x37

V4_MAGIC_V1: Final[bytes] = b"\x07\x08\x56\x31\x08\x07"
V4_MAGIC_V2: Final[bytes] = b"\x07\x08\x56\x32\x08\x07"
V4_HEADER_SIZE: Final[int] = 15

VERSION_V3: Final[int] = 0
VERSION_V4_V1: Final[int] = 1
VERSION_V4_V2: Final[int] = 2

VERSION_LABELS: Final[dict[int, str]] = {
    VERSION_V3: "V3-XOR",
    VERSION_V4_V1: "V4-V1",
    VERSION_V4_V2: "V4-V2",
}

#: 图片魔数 -> 扩展名（按最长魔数优先匹配）
IMAGE_SIGNATURES: Final[tuple[tuple[bytes, str], ...]] = (
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89\x50\x4e\x47", ".png"),
    (b"\x47\x49\x46\x38", ".gif"),
    (b"\x52\x49\x46\x46", ".webp"),
    (b"\x42\x4d", ".bmp"),
    (b"\x49\x49\x2a\x00", ".tiff"),
    (b"\x77\x78\x67\x66", ".wxgf"),
    (b"\x00\x00\x00\x18ftypheic", ".heic"),
    (b"\x00\x00\x00\x18ftypheix", ".heic"),
    (b"\x00\x00\x00\x18ftypmif1", ".heic"),
)

JPG_TAIL: Final[bytes] = b"\xff\xd9"

AES_BLOCK_SIZE = 16


class DatDecryptError(ExporterError, RuntimeError):
    """``.dat`` 解密失败（格式非法、密钥错误、填充损坏等）。"""

    def __init__(self, message: str, code: ErrorCode = ErrorCode.DECRYPT_FAILED) -> None:
        super().__init__(code, message)


@dataclass(frozen=True)
class DatProbe:
    """一个 ``.dat`` 文件的格式探测结果（只读，不解密）。"""

    version: int
    label: str
    aes_size: int = 0
    xor_size: int = 0
    payload_size: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "label": self.label,
            "aes_size": self.aes_size,
            "xor_size": self.xor_size,
            "payload_size": self.payload_size,
        }


# --------------------------------------------------------------------------
# 探测
# --------------------------------------------------------------------------
def detect_dat_version(data: bytes) -> int:
    """返回 0=V3 / 1=V4-V1 / 2=V4-V2；无法识别时按 V3 处理。"""

    head = data[:6]
    if head == V4_MAGIC_V1:
        return VERSION_V4_V1
    if head == V4_MAGIC_V2:
        return VERSION_V4_V2
    return VERSION_V3


def probe_dat(data: bytes) -> DatProbe:
    """读取头部信息，不解密。"""

    version = detect_dat_version(data)
    if version == VERSION_V3:
        return DatProbe(version=version, label=VERSION_LABELS[version], payload_size=len(data))
    if len(data) < V4_HEADER_SIZE:
        raise DatDecryptError(f"V4 头部不足 15 字节（实际 {len(data)} 字节）")
    aes_size = int.from_bytes(data[6:10], "little")
    xor_size = int.from_bytes(data[10:14], "little")
    return DatProbe(
        version=version,
        label=VERSION_LABELS[version],
        aes_size=aes_size,
        xor_size=xor_size,
        payload_size=len(data) - V4_HEADER_SIZE,
    )


def detect_image_ext(data: bytes) -> str:
    """按魔数识别图片扩展名，无法识别返回 ``""``。"""

    if not data:
        return ""
    for signature, ext in IMAGE_SIGNATURES:
        if data.startswith(signature):
            return ext
    return ""


def parse_xor_key(raw: object) -> int | None:
    """把各种形态的 XOR 密钥统一成 0-255 的整数。

    支持 ``int``、``"0x37"``、``"55"``、``b"\\x37"``、``"#37"``；
    非法输入返回 ``None``。
    """

    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw & 0xFF if 0 <= raw <= 0xFF else None
    if isinstance(raw, (bytes, bytearray)):
        if len(raw) == 1:
            return raw[0]
        try:
            return parse_xor_key(raw.decode("ascii", "ignore"))
        except Exception:  # noqa: BLE001 - 统一走下面的 None
            return None
    if isinstance(raw, str):
        text = raw.strip().lower()
        if not text:
            return None
        if text.startswith("0x"):
            text, is_hex = text[2:], True
        elif text.startswith("#"):
            text, is_hex = text[1:], True
        else:
            is_hex = any(ch in "abcdef" for ch in text)
        if not text:
            return None
        try:
            value = int(text, 16) if is_hex else int(text, 10)
        except ValueError:
            return None
        return value if 0 <= value <= 0xFF else None
    return None


def guess_v3_xor_key(data: bytes) -> int | None:
    """由已知图片魔数反推 V3 的单字节 XOR 密钥。

    对每个候选魔数计算 ``data[0] ^ magic[0]``，再校验整段魔数是否都一致；
    一致才认为命中，避免误判。
    """

    if len(data) < 8:
        return None
    for signature, _ext in IMAGE_SIGNATURES:
        if len(data) < len(signature):
            continue
        key = data[0] ^ signature[0]
        if all((data[i] ^ signature[i]) == key for i in range(len(signature))):
            return key
    return None


def derive_v4_xor_key(data: bytes) -> int | None:
    """从 V4 文件尾部反推 XOR 密钥（假设图片以 ``FF D9`` 结尾）。"""

    if len(data) < 2:
        return None
    tail = data[-2:]
    key0 = tail[0] ^ JPG_TAIL[0]
    key1 = tail[1] ^ JPG_TAIL[1]
    return key0 if key0 == key1 else None


# --------------------------------------------------------------------------
# 加解密
# --------------------------------------------------------------------------
def _aes_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    if len(key) != AES_BLOCK_SIZE:
        raise DatDecryptError(f"AES-128 密钥必须是 16 字节（当前 {len(key)} 字节）")
    if len(ciphertext) % AES_BLOCK_SIZE:
        raise DatDecryptError("AES 密文长度不是 16 的整数倍")
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return decryptor.update(ciphertext) + decryptor.finalize()


def _aes_ecb_encrypt(plaintext: bytes, key: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(plaintext) + encryptor.finalize()


def _strict_unpad_pkcs7(data: bytes) -> bytes:
    """严格校验 PKCS#7 填充（长度不合法或字节不一致都报错）。"""

    if not data:
        raise DatDecryptError("AES 明文为空，无法去填充")
    pad = data[-1]
    if pad < 1 or pad > AES_BLOCK_SIZE:
        raise DatDecryptError(f"PKCS7 填充值非法：{pad}")
    if len(data) < pad:
        raise DatDecryptError("PKCS7 填充超出数据长度")
    if data[-pad:] != bytes([pad]) * pad:
        raise DatDecryptError("PKCS7 填充字节不一致（密钥可能不正确）")
    return data[:-pad]


def _aligned_aes_size(aes_size: int) -> int:
    """还原 AES 密文段真实长度（微信存的是填充前的长度）。"""

    if aes_size <= 0:
        return 0
    remainder = aes_size % AES_BLOCK_SIZE
    if remainder == 0:
        return aes_size + AES_BLOCK_SIZE
    return aes_size + (AES_BLOCK_SIZE - remainder)


def decrypt_dat_bytes(
    data: bytes,
    xor_key: int | str | bytes | None = None,
    aes_key: bytes | str | None = None,
) -> tuple[bytes, str]:
    """解密 ``.dat`` 内容，返回 ``(明文图片字节, 扩展名)``。

    :param xor_key: V3 的异或密钥；V4 的尾部异或密钥。缺省时 V3 自动反推、V4 用 0x37
    :param aes_key: V4-V2 必须提供 16 字节密钥；V4-V1 缺省用固定密钥
    """

    if not data:
        raise DatDecryptError("空的 .dat 数据")

    version = detect_dat_version(data)
    if version == VERSION_V3:
        key = parse_xor_key(xor_key)
        if key is None:
            key = guess_v3_xor_key(data)
        if key is None:
            raise DatDecryptError("无法识别 V3 格式的 XOR 密钥（文件头不匹配任何已知图片魔数）")
        plain = bytes(byte ^ key for byte in data)
        ext = detect_image_ext(plain)
        if not ext:
            raise DatDecryptError("V3 解密后仍无法识别图片格式（XOR 密钥可能不正确）")
        return plain, ext

    # ---- V4 ----
    probe = probe_dat(data)
    payload = data[V4_HEADER_SIZE:]
    aligned = _aligned_aes_size(probe.aes_size)
    if aligned > len(payload):
        raise DatDecryptError(f"AES 段长度 {aligned} 超过正文长度 {len(payload)}")

    if version == VERSION_V4_V1:
        key_bytes = _coerce_aes_key(aes_key) or DEFAULT_V1_AES_KEY
        if key_bytes == DEFAULT_V1_AES_KEY and aes_key not in (None, "", b""):
            raise DatDecryptError("V4-V1 只接受固定密钥（不要传入自定义 AES Key）")
    else:
        key_bytes = _coerce_aes_key(aes_key)
        if key_bytes is None:
            raise DatDecryptError("V4-V2 需要提供 16 字节图片 AES 密钥（可在设置里填写或从微信进程提取）")

    aes_plain = b""
    if aligned:
        aes_plain = _strict_unpad_pkcs7(_aes_ecb_decrypt(payload[:aligned], key_bytes))

    rest = payload[aligned:]
    if probe.xor_size > len(rest):
        raise DatDecryptError(f"XOR 段长度 {probe.xor_size} 超过剩余正文 {len(rest)}")
    raw_len = len(rest) - probe.xor_size
    raw_part = rest[:raw_len]
    xor_part = rest[raw_len:]

    xor_byte = parse_xor_key(xor_key)
    if xor_byte is None:
        xor_byte = V4_DEFAULT_XOR_KEY
    plain_xor = bytes(byte ^ xor_byte for byte in xor_part)

    plain = aes_plain + raw_part + plain_xor
    ext = detect_image_ext(plain)
    if not ext:
        raise DatDecryptError("V4 解密后无法识别图片格式（AES 密钥或 XOR 密钥可能不正确）")
    return plain, ext


def _coerce_aes_key(value: bytes | str | None) -> bytes | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            raw = bytes.fromhex(text) if all(c in "0123456789abcdefABCDEF" for c in text) and len(text) % 2 == 0 else text.encode("utf-8")
        except ValueError:
            raw = text.encode("utf-8")
    else:
        raise DatDecryptError(f"不支持的 AES 密钥类型：{type(value)!r}")
    if len(raw) >= AES_BLOCK_SIZE:
        return raw[:AES_BLOCK_SIZE]
    raise DatDecryptError(f"AES 密钥长度不足 16 字节（当前 {len(raw)} 字节）")


def read_dat_bytes(path: Path, *, max_bytes: int | None = None) -> bytes:
    """读取 ``.dat`` 源文件：先查大小上限，再整体读入。

    ``max_bytes`` 缺省时取模块级 ``MAX_DAT_BYTES``（运行期可调，便于配置与测试）。
    """

    budget = MAX_DAT_BYTES if max_bytes is None else int(max_bytes)
    try:
        size = path.stat().st_size
    except OSError:
        raise DatDecryptError("源 .dat 文件不可读", ErrorCode.DB_READ_FAILED) from None
    if size == 0:
        raise DatDecryptError("源 .dat 文件是空的", ErrorCode.DB_READ_FAILED)
    if size > budget:
        raise DatDecryptError(
            f"源 .dat 文件 {size} 字节，超过单文件上限 {budget} 字节",
            ErrorCode.DB_READ_FAILED,
        )
    try:
        return path.read_bytes()
    except OSError:
        raise DatDecryptError("读取源 .dat 文件失败", ErrorCode.DB_READ_FAILED) from None


def decrypt_dat_file(
    input_path: str | Path,
    output_path: str | Path | None = None,
    xor_key: int | str | bytes | None = None,
    aes_key: bytes | str | None = None,
) -> tuple[bytes, str]:
    """解密单个 ``.dat`` 文件。

    两种用法（R5 P1）：

    * ``output_path=None`` —— **纯内存解密**：只在内存里还原字节并返回
      ``(plain_bytes, ext)``，**一个文件都不写**。这是公开默认调用，因此它必须
      永远可用；绝不能悄悄拼一个 ``src.with_suffix(ext)`` 再写盘 —— 那正是源
      数据树，会被只读保护拒绝，默认调用就必然失败。
    * 显式传 ``output_path`` —— 落盘模式：拒绝源/目标同文件，且目标必须位于
      源 ``.dat`` 所在目录树**之外**（只写临时文件，通过魔数校验后原子替换）。
    """

    src = Path(input_path)
    data = read_dat_bytes(src)
    plain, ext = decrypt_dat_bytes(data, xor_key=xor_key, aes_key=aes_key)
    if output_path is None:
        # 纯内存：不落盘，调用方自己决定写到哪里（或压根不写）。
        return plain, ext

    requested = Path(output_path)
    # 先按调用方给的原样路径判别名，再做扩展名归一，避免"同名源文件被覆盖"
    ensure_distinct(src, requested, what="解码后的图片")
    dst = requested
    if dst.suffix.lower() != ext.lower():
        dst = dst.with_suffix(ext)

    ensure_distinct(src, dst, what="解码后的图片")
    # 源数据树只读：解码产物不许落回 .dat 所在目录（换名字也不行）
    ensure_outside(dst.parent, [src.parent], what="解码后的图片")

    def _validate(tmp: Path) -> None:
        try:
            head = tmp.open("rb").read(16)
        except OSError:
            raise DatDecryptError("写入解码图片失败", ErrorCode.DECRYPT_FAILED) from None
        if not detect_image_ext(head):
            raise DatDecryptError("解码结果不是可识别的图片（写入已回滚）", ErrorCode.DECRYPT_FAILED)

    atomic_write_bytes(dst, plain, validator=_validate, what="解码后的图片")
    return plain, ext


class DatImageDecryptor:
    """契约版 ``.dat`` 图片解密器（PROJECT.md §2）。"""

    def __init__(self, max_bytes: int = MAX_DAT_BYTES) -> None:
        self.max_bytes = max_bytes

    def decrypt(
        self,
        source: str | Path,
        destination: str | Path,
        xor_key: int | str | bytes | None = None,
        aes_key: bytes | str | None = None,
    ) -> DecryptResult:
        """按契约返回 :class:`DecryptResult`（目标路径会按真实图片后缀补齐）。"""

        src = Path(source)
        data = read_dat_bytes(src, max_bytes=self.max_bytes)
        plain, ext = decrypt_dat_bytes(data, xor_key=xor_key, aes_key=aes_key)

        dst = Path(destination)
        if dst.suffix.lower() != ext.lower():
            dst = dst.with_suffix(ext)
        ensure_distinct(src, dst, what="解码后的图片")
        # 同一约束：契约入口也不许把解码产物写回源 .dat 目录树
        ensure_outside(dst.parent, [src.parent], what="解码后的图片")

        def _validate(tmp: Path) -> None:
            try:
                with tmp.open("rb") as handle:
                    head = handle.read(16)
            except OSError:
                raise DatDecryptError("写入解码图片失败", ErrorCode.DECRYPT_FAILED) from None
            if not detect_image_ext(head):
                raise DatDecryptError("解码结果不是可识别的图片（写入已回滚）", ErrorCode.DECRYPT_FAILED)

        atomic_write_bytes(dst, plain, validator=_validate, what="解码后的图片")
        return DecryptResult(
            source=str(src),
            output=str(dst),
            bytes_written=len(plain),
            sha256=hashlib.sha256(plain).hexdigest(),
            success=True,
            ext=ext,
        )


# --------------------------------------------------------------------------
# 测试/工具用途：把明文封装成三种 .dat（仅用于自测，不参与生产流程）
# --------------------------------------------------------------------------
def build_v3_dat(plain: bytes, xor_key: int) -> bytes:
    """构造 V3 单字节 XOR 的 ``.dat``。"""

    key = parse_xor_key(xor_key)
    if key is None:
        raise DatDecryptError("非法 XOR 密钥")
    return bytes(byte ^ key for byte in plain)


def build_v4_dat(
    plain: bytes,
    *,
    aes_key: bytes,
    version: int = VERSION_V4_V1,
    xor_key: int = V4_DEFAULT_XOR_KEY,
    aes_plain_len: int | None = None,
    xor_tail_len: int = 2,
) -> bytes:
    """构造 V4 的 ``.dat``（AES 段 + 明文 raw 段 + XOR 尾段）。

    ``aes_plain_len`` 默认取 32（16 的整数倍，用来覆盖"余数为 0 要再加一块"的分支）；
    传 20 之类的非整倍数值可覆盖另一条分支。
    """

    if version not in (VERSION_V4_V1, VERSION_V4_V2):
        raise DatDecryptError("build_v4_dat 只支持 V4-V1 / V4-V2")
    magic = V4_MAGIC_V1 if version == VERSION_V4_V1 else V4_MAGIC_V2
    if len(plain) < 32:
        raise DatDecryptError("构造 V4 样本至少需要 32 字节明文")

    length = aes_plain_len if aes_plain_len is not None else min(32, len(plain) - xor_tail_len)
    if length <= 0 or length + xor_tail_len > len(plain):
        raise DatDecryptError("aes_plain_len 超出明文长度")
    if length % AES_BLOCK_SIZE == 0:
        padded = plain[:length] + bytes([AES_BLOCK_SIZE]) * AES_BLOCK_SIZE
    else:
        pad = AES_BLOCK_SIZE - (length % AES_BLOCK_SIZE)
        padded = plain[:length] + bytes([pad]) * pad
    aes_cipher = _aes_ecb_encrypt(padded, aes_key)
    raw_part = plain[length: len(plain) - xor_tail_len]
    xor_part = bytes(byte ^ (xor_key & 0xFF) for byte in plain[len(plain) - xor_tail_len:])

    header = magic + length.to_bytes(4, "little") + len(xor_part).to_bytes(4, "little") + b"\x00"
    return header + aes_cipher + raw_part + xor_part


__all__ = [
    "DEFAULT_V1_AES_KEY",
    "MAX_DAT_BYTES",
    "V4_DEFAULT_XOR_KEY",
    "V4_MAGIC_V1",
    "V4_MAGIC_V2",
    "V4_HEADER_SIZE",
    "VERSION_V3",
    "VERSION_V4_V1",
    "VERSION_V4_V2",
    "VERSION_LABELS",
    "IMAGE_SIGNATURES",
    "DatDecryptError",
    "DatImageDecryptor",
    "DatProbe",
    "detect_dat_version",
    "probe_dat",
    "detect_image_ext",
    "parse_xor_key",
    "guess_v3_xor_key",
    "derive_v4_xor_key",
    "decrypt_dat_bytes",
    "read_dat_bytes",
    "decrypt_dat_file",
    "build_v3_dat",
    "build_v4_dat",
]

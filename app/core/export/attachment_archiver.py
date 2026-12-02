"""Attachment archiving with strict path safety and hash dedup (PROJECT.md §4.4).

Guarantees:
* every rendered path segment is validated (no ``..``, no drive/UNC, no ADS, no Windows
  device names, no control characters) and the final resolved path must stay inside the
  export root — otherwise ``PATH_REJECTED``;
* content is copied/decrypted to a temporary file and atomically renamed;
* identical content is stored once (SHA-256) and re-used only when the recorded relative
  path still lives inside the export root.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Sequence

from app.core.export.formatters import escape_excel_cell
from app.core.wechat.models import AttachmentMeta, ChatMessage, ErrorCode, ExporterError

ALLOWED_TOKENS = frozenset({"{session}", "{category}", "{YYYY-MM}", "{YYYYMMDD}", "{sender}", "{filename}"})
_TOKEN_RE = re.compile(r"\{[^{}]{1,32}\}")
_ILLEGAL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
MAX_SEGMENT = 100
MAX_COPY_BYTES = 512 * 1024 * 1024


class ArchiverError(ExporterError):
    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(code, message)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _mkstemp(target: Path, *, suffix: str = ".bin") -> Path:
    """Create a unique (``O_EXCL``) temp file next to ``target`` and return its path."""
    fd, name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.stem}.", suffix=suffix)
    os.close(fd)
    return Path(name)


def sanitize_segment(value: str, *, fallback: str = "unnamed") -> str:
    """Make one safe path segment (no separators, no device names, bounded length)."""
    text = _ILLEGAL_CHARS.sub("_", str(value or "")).strip().strip(".")
    text = re.sub(r"\s+", " ", text)
    text = text.replace("..", "_")
    if not text:
        text = fallback
    stem, ext = os.path.splitext(text)
    if stem.lower() in _RESERVED_NAMES:
        stem = f"_{stem}"
    if len(stem) > MAX_SEGMENT:
        stem = stem[:MAX_SEGMENT]
    if len(ext) > MAX_SEGMENT:
        ext = ext[:MAX_SEGMENT]
    return f"{stem}{ext}" if ext else stem


def validate_template(template: str) -> str:
    text = (template or "").strip()
    if not text:
        raise ArchiverError(ErrorCode.INVALID_ARGUMENT, "附件路径模板不能为空")
    for token in _TOKEN_RE.findall(text):
        if token not in ALLOWED_TOKENS:
            raise ArchiverError(
                ErrorCode.INVALID_ARGUMENT,
                f"附件路径模板包含不支持的占位符：{token}（仅允许 {' '.join(sorted(ALLOWED_TOKENS))}）",
            )
    if len(text) > 400:
        raise ArchiverError(ErrorCode.INVALID_ARGUMENT, "附件路径模板过长（上限 400 字符）")
    # 模板本身必须是相对路径：绝对路径 / 盘符 / `..` 一律拒绝，绝不静默改写，
    # 否则用户写 `C:\x\{filename}` 会得到一份落在别处（或被悄悄改写）的清单。
    if text.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", text):
        raise ArchiverError(ErrorCode.PATH_REJECTED, "附件路径模板不允许绝对路径或盘符")
    if any(seg in (".", "..") for seg in re.split(r"[\\/]+", text)):
        raise ArchiverError(ErrorCode.PATH_REJECTED, "附件路径模板不允许 `..` / `.` 段")
    return text


def _render_template(
    template: str,
    *,
    session_name: str,
    category: str,
    sender: str,
    filename: str,
    timestamp: int,
) -> list[str]:
    stamp = time.gmtime(max(0, int(timestamp)))
    rendered = template
    rendered = rendered.replace("{session}", sanitize_segment(session_name, fallback="session"))
    rendered = rendered.replace("{category}", sanitize_segment(category, fallback="misc"))
    rendered = rendered.replace("{YYYY-MM}", time.strftime("%Y-%m", stamp))
    rendered = rendered.replace("{YYYYMMDD}", time.strftime("%Y%m%d", stamp))
    rendered = rendered.replace("{sender}", sanitize_segment(sender, fallback="unknown"))
    rendered = rendered.replace("{filename}", sanitize_segment(filename, fallback="file"))
    parts = [p for p in rendered.replace("\\", "/").split("/") if p != ""]
    if any(part in (".", "..") for part in parts):
        raise ArchiverError(ErrorCode.PATH_REJECTED, "附件路径包含非法的相对段（..）")
    return [sanitize_segment(p) for p in parts]


class AttachmentArchiver:
    """Archive attachments into ``export_root`` with dedup + manifest generation."""

    def __init__(
        self,
        export_root: Path | str,
        state: Any = None,
        resolver: Any = None,
        xor_key: int | str | bytes | None = None,
        aes_key: bytes | str | None = None,
    ) -> None:
        self.export_root = Path(export_root)
        self.state = state
        self.resolver = resolver
        # 生产接线：`.dat` 图片的 XOR/AES 密钥来自用户配置，必须能传进来，
        # 否则真实微信数据（非默认 0x37/默认 AES key）会解不出来。
        self.xor_key = xor_key
        self.aes_key = aes_key
        self.profile_id = "default"

    # -- path safety ----------------------------------------------------------

    def safe_target(self, parts: Sequence[str]) -> Path:
        if not parts:
            raise ArchiverError(ErrorCode.PATH_REJECTED, "附件路径为空")
        current = self.export_root
        for part in parts:
            if not part or part in (".", ".."):
                raise ArchiverError(ErrorCode.PATH_REJECTED, "附件路径包含非法的相对段（..）")
            if part.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", part):
                raise ArchiverError(ErrorCode.PATH_REJECTED, "附件路径不允许绝对路径或盘符")
            if ":" in part:
                raise ArchiverError(ErrorCode.PATH_REJECTED, "附件路径不允许数据流（ADS）写法")
            if part.split(".")[0].lower() in _RESERVED_NAMES:
                raise ArchiverError(ErrorCode.PATH_REJECTED, f"附件路径命中 Windows 设备名：{part}")
            current = current / part
        root_resolved = self.export_root.resolve()
        target_resolved = current.resolve()
        try:
            target_resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise ArchiverError(ErrorCode.PATH_REJECTED, "附件路径越出导出目录（已拦截）") from exc
        return target_resolved

    # -- archiving ------------------------------------------------------------

    def archive(
        self,
        message: ChatMessage,
        attachment: AttachmentMeta,
        template: str,
    ) -> AttachmentMeta:
        if attachment is None:
            return AttachmentMeta(kind="file", status="missing")
        source = Path(attachment.local_source_path) if attachment.local_source_path else None
        voice_from_db = (
            attachment.kind == "voice"
            and (source is None or not source.is_file())
            and self.resolver is not None
        )
        if not voice_from_db and (source is None or not source.is_file()):
            return replace(attachment, status="missing")

        validate_template(template)
        source_tag = (
            f"{message.server_id or message.local_id}_{message.create_time}"
            if voice_from_db
            else _sha256_file(source)[:12]  # type: ignore[arg-type]
        )
        ext = attachment.file_ext or ""
        if attachment.kind == "voice":
            ext = ".wav"  # decoded output, never the raw .silk container
        filename = attachment.file_name or f"{attachment.kind}_{source_tag}{ext}"
        if attachment.kind == "voice" and filename and not filename.lower().endswith(".wav"):
            filename = f"{os.path.splitext(filename)[0]}.wav"
        parts = _render_template(
            template,
            session_name=message.session_id or "session",
            category=attachment.kind or "misc",
            sender=message.sender_name or message.sender_wxid or "unknown",
            filename=filename,
            timestamp=message.create_time,
        )

        target = self.safe_target(parts)
        target.parent.mkdir(parents=True, exist_ok=True)

        # 先把归档实体写进唯一临时文件，再按"落地字节"的哈希去重：
        # `.dat` 解密与语音转码后的字节与源文件不同，用源哈希去重会把两份不同的
        # 内容当成同一个（更糟的是让清单里的 sha256 与实际文件对不上）。
        tmp, final_target = self._stage(source, target, attachment, message)
        try:
            archived_sha = _sha256_file(tmp)
            rel_posix = final_target.relative_to(self.export_root.resolve()).as_posix()

            existing = self._lookup(archived_sha)
            if existing is not None:
                rel, size = existing
                return replace(
                    attachment,
                    sha256=archived_sha,
                    archived_rel_path=rel,
                    file_size=size,
                    deduplicated=True,
                    status="archived",
                )

            if self.state is not None and hasattr(self.state, "claim_attachment"):
                claimed = self.state.claim_attachment(
                    self.profile_id, archived_sha, rel_posix, {"kind": attachment.kind}
                )
                if not claimed:
                    # Another writer claimed the hash between our check and claim.
                    existing = self._lookup(archived_sha)
                    if existing is not None:
                        rel, size = existing
                        return replace(
                            attachment,
                            sha256=archived_sha,
                            archived_rel_path=rel,
                            file_size=size,
                            deduplicated=True,
                            status="archived",
                        )

            os.replace(tmp, final_target)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

        landed = _sha256_file(final_target)
        if landed != archived_sha:
            raise ArchiverError(ErrorCode.INTERNAL_ERROR, "附件落盘校验失败（哈希不一致）")
        return replace(
            attachment,
            sha256=archived_sha,
            archived_rel_path=rel_posix,
            file_size=final_target.stat().st_size,
            deduplicated=False,
            status="archived",
        )

    def _lookup(self, archived_sha: str) -> tuple[str, int] | None:
        """Return ``(rel_path, size)`` of an already-archived blob, if it still exists.

        R4 P2：状态库里记着"这个 SHA 已归档"，不等于磁盘上那个文件还是当初那份。
        导出根目录是用户可写的，文件被替换/半截写入后如果直接复用，manifest 里的
        SHA 就与真实内容脱节。所以复用前必须重算落盘文件的 SHA-256 并比对。
        """
        if self.state is None or not hasattr(self.state, "get_attachment"):
            return None
        record = self.state.get_attachment(self.profile_id, archived_sha)
        if not record:
            return None
        rel = str(record.get("rel_path") or "")
        candidate = self._existing_target(rel)
        if candidate is None:
            return None
        try:
            actual = _sha256_file(candidate)
        except OSError:
            return None
        if actual != archived_sha:
            # 记录与磁盘不一致：当作"没归档过"，让上层重新落地一份。
            return None
        return rel, candidate.stat().st_size

    def archive_many(
        self,
        items: Iterable[tuple[ChatMessage, AttachmentMeta]],
        template: str,
    ) -> list[AttachmentMeta]:
        return [self.archive(message, attachment, template) for message, attachment in items]

    def _existing_target(self, rel: str) -> Path | None:
        if not rel:
            return None
        candidate = (self.export_root / rel).resolve()
        try:
            candidate.relative_to(self.export_root.resolve())
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def _stage(
        self,
        source: Path | None,
        target: Path,
        attachment: AttachmentMeta,
        message: ChatMessage | None = None,
    ) -> tuple[Path, Path]:
        """Write the archived bytes into a unique temp file; return ``(tmp, final)``.

        ``final`` may differ from ``target`` for encrypted ``.dat`` images, whose decoded
        payload is a JPEG/PNG/... and must carry the matching extension.
        """
        if attachment.kind == "voice" and self.resolver is not None and message is not None:
            tmp = _mkstemp(target, suffix=".wav")
            decoded = self.resolver.extract_voice_to_wav(message, tmp)
            if decoded is None:
                tmp.unlink(missing_ok=True)
                raise ArchiverError(ErrorCode.ATTACHMENT_MISSING, "语音解码失败（缺少 SILK 数据或解码器）")
            if Path(decoded) != tmp:
                os.replace(decoded, tmp)
            return tmp, target

        if source is None:
            raise ArchiverError(ErrorCode.ATTACHMENT_MISSING, "附件源文件不存在")

        if attachment.is_encrypted_dat and self._is_image(attachment):
            from app.core.decrypt.dat_decryptor import decrypt_dat_bytes, read_dat_bytes

            data = read_dat_bytes(source)
            plain, ext = decrypt_dat_bytes(data, xor_key=self.xor_key, aes_key=self.aes_key)
            if not plain:
                raise ArchiverError(ErrorCode.DECRYPT_FAILED, "图片解密失败（文件可能损坏）")
            final = target if not ext or target.suffix.lower() == ext.lower() else target.with_suffix(ext)
            final = self._ensure_inside(final)
            final.parent.mkdir(parents=True, exist_ok=True)
            tmp = _mkstemp(final, suffix=ext or ".bin")
            with tmp.open("wb") as handle:
                handle.write(plain)
                handle.flush()
                os.fsync(handle.fileno())
            return tmp, final

        size = source.stat().st_size
        if size > MAX_COPY_BYTES:
            raise ArchiverError(ErrorCode.INVALID_ARGUMENT, "附件过大（超过 512MB 限制），已跳过")
        tmp = _mkstemp(target, suffix=target.suffix or ".bin")
        with source.open("rb") as src, tmp.open("wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        return tmp, target

    def _ensure_inside(self, path: Path) -> Path:
        resolved = path.resolve()
        try:
            resolved.relative_to(self.export_root.resolve())
        except ValueError as exc:
            raise ArchiverError(ErrorCode.PATH_REJECTED, "附件路径越出导出目录（已拦截）") from exc
        return resolved

    @staticmethod
    def _is_image(attachment: AttachmentMeta) -> bool:
        return attachment.kind in ("image", "emoji") or attachment.file_ext.lower() in (
            ".dat",
            ".jpg",
            ".jpeg",
            ".png",
            ".gif",
            ".webp",
        )

    # -- manifest -------------------------------------------------------------

    def write_manifest(
        self,
        items: Sequence[dict[str, Any] | Any],
        output_path: Path | str,
    ) -> list[str]:
        """Write ``attachments_manifest.json`` + ``.xlsx`` next to each other."""
        base = Path(output_path)
        rows = [self._manifest_row(item) for item in items]
        json_path = base.with_suffix(".json")
        xlsx_path = base.with_suffix(".xlsx")

        from app.core.export.formatters import atomic_write_bytes

        atomic_write_bytes(json_path, json.dumps(rows, ensure_ascii=False, indent=2).encode("utf-8"))

        written: list[str] = [str(json_path)]
        try:
            from openpyxl import Workbook

            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "附件清单"
            headers = [
                "会话ID",
                "会话名",
                "发送人",
                "时间",
                "类型",
                "文件名",
                "扩展名",
                "大小",
                "SHA256",
                "相对路径",
                "去重",
                "状态",
                "前文",
                "后文",
            ]
            sheet.append(headers)
            for row in rows:
                sheet.append([escape_excel_cell(row.get(h, "")) for h in _MANIFEST_KEYS])
            import io

            buffer = io.BytesIO()
            workbook.save(buffer)
            atomic_write_bytes(xlsx_path, buffer.getvalue())
            written.append(str(xlsx_path))
        except ImportError:  # pragma: no cover
            pass
        return written

    @staticmethod
    def _manifest_row(item: dict[str, Any] | Any) -> dict[str, Any]:
        if isinstance(item, dict):
            data = dict(item)
        elif hasattr(item, "to_dict"):
            data = item.to_dict()
        else:  # pragma: no cover - defensive
            data = {}
        return {
            "session_id": data.get("session_id", ""),
            "session_name": data.get("session_name", ""),
            "sender": data.get("sender_name", "") or data.get("sender_wxid", ""),
            "created_at": data.get("created_at", ""),
            "kind": data.get("kind", ""),
            "original_name": data.get("original_name", ""),
            "file_ext": data.get("file_ext", ""),
            "file_size": data.get("file_size", 0),
            "sha256": data.get("sha256", ""),
            "archived_rel_path": data.get("archived_rel_path", ""),
            "deduplicated": data.get("deduplicated", False),
            "status": data.get("status", ""),
            "context_before": data.get("context_before", ""),
            "context_after": data.get("context_after", ""),
        }


_MANIFEST_KEYS = [
    "session_id",
    "session_name",
    "sender",
    "created_at",
    "kind",
    "original_name",
    "file_ext",
    "file_size",
    "sha256",
    "archived_rel_path",
    "deduplicated",
    "status",
    "context_before",
    "context_after",
]


__all__ = [
    "ALLOWED_TOKENS",
    "ArchiverError",
    "AttachmentArchiver",
    "sanitize_segment",
    "validate_template",
]

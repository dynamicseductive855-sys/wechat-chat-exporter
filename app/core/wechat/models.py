"""Shared data models, strong-typed DTOs, and domain error contracts for WeChat AI Exporter.

Locked against docs/PROJECT.md (R0) by Codex & Antigravity.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Literal


MsgCategory = Literal[
    "text",
    "image",
    "voice",
    "video",
    "file",
    "emoji",
    "link",
    "quote",
    "forward",
    "system",
    "unknown",
]

RoleType = Literal["user", "assistant", "system"]


def epoch_to_utc_iso(epoch_seconds: int) -> str:
    """Deterministic UTC RFC 3339 timestamp from Unix seconds (never falls back to now())."""
    ts = int(epoch_seconds)
    if ts < 0:
        ts = 0
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_external_message_id(
    account_wxid: str,
    session_id: str,
    local_id: int,
    server_id: int = 0,
) -> str:
    """Build stable local-tracking source message identifier."""
    acct = (account_wxid or "unknown").strip()
    sess = (session_id or "unknown").strip()
    return f"wx:{acct}:{sess}:{int(local_id)}:{int(server_id)}"


# ---------------------------------------------------------------------------
# Unified Error Codes & Domain Exception (PROJECT.md §1.1)
# ---------------------------------------------------------------------------


class ErrorCode(StrEnum):
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    CONFLICT = "CONFLICT"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    KEY_INVALID = "KEY_INVALID"
    DECRYPT_FAILED = "DECRYPT_FAILED"
    DB_READ_FAILED = "DB_READ_FAILED"
    ATTACHMENT_MISSING = "ATTACHMENT_MISSING"
    PATH_REJECTED = "PATH_REJECTED"
    CANCELLED = "CANCELLED"
    PUSH_AUTH_FAILED = "PUSH_AUTH_FAILED"
    PUSH_FAILED = "PUSH_FAILED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


ERROR_HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.INVALID_ARGUMENT: 400,
    ErrorCode.UNAUTHENTICATED: 401,
    ErrorCode.FORBIDDEN: 403,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.VALIDATION_ERROR: 422,
    ErrorCode.CONFLICT: 409,
    ErrorCode.SOURCE_UNAVAILABLE: 503,
    ErrorCode.KEY_INVALID: 422,
    ErrorCode.DECRYPT_FAILED: 422,
    ErrorCode.DB_READ_FAILED: 422,
    ErrorCode.ATTACHMENT_MISSING: 200,
    ErrorCode.PATH_REJECTED: 403,
    ErrorCode.CANCELLED: 409,
    ErrorCode.PUSH_AUTH_FAILED: 502,
    ErrorCode.PUSH_FAILED: 502,
    ErrorCode.INTERNAL_ERROR: 500,
}


class ExporterError(Exception):
    """Structured domain exception mapped deterministically to API errors."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = dict(details or {})

    @property
    def http_status(self) -> int:
        return ERROR_HTTP_STATUS.get(self.code, 500)

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "error": {
                "code": str(self.code),
                "message": self.message,
                "details": self.details,
            }
        }


# ---------------------------------------------------------------------------
# Configuration & Secret Protection (PROJECT.md §7.4 & §8.6)
# ---------------------------------------------------------------------------


SECRET_CONFIG_FIELDS: frozenset[str] = frozenset(
    {"db_key", "image_xor_key", "image_aes_key", "aics_password"}
)


def mask_secret_value(val: str) -> str:
    """Return masked preview of a secret value."""
    s = str(val or "")
    if not s:
        return ""
    if len(s) > 8:
        return s[:4] + "*" * (len(s) - 8) + s[-4:]
    return "*" * len(s)


def is_masked_placeholder(val: str) -> bool:
    """Detect whether a submitted string looks like a masked secret placeholder."""
    s = str(val or "").strip()
    if not s:
        return True
    return "*" in s and set(s.replace("*", "")).issubset(
        set("0123456789abcdefABCDEFabcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-!@#$%^&()")
    ) and s.count("*") >= 3


@dataclass
class AppConfig:
    """Persisted application configuration. Secrets are masked by default when serialized."""

    data_mode: Literal["decrypted_dir", "wechat_raw"] = "decrypted_dir"
    wechat_data_dir: str = ""
    decrypted_db_dir: str = ""
    db_key: str = ""
    image_xor_key: str = ""
    image_aes_key: str = ""
    my_wxid: str = ""
    my_nickname: str = "我"
    default_export_dir: str = ""
    attachment_path_template: str = "{session}/{category}/{YYYY-MM}/{YYYYMMDD}_{sender}_{filename}"
    aics_base_url: str = "http://127.0.0.1:8000"
    aics_account_id: str = ""
    aics_password: str = ""
    mask_pii_default: bool = False
    merge_window_seconds: int = 900

    def to_dict(self, mask_secrets: bool = True) -> dict[str, Any]:
        """Serialize configuration. Defaults to mask_secrets=True to prevent accidental leaks."""
        raw = asdict(self)
        if mask_secrets:
            out: dict[str, Any] = {}
            for k, v in raw.items():
                if k in SECRET_CONFIG_FIELDS:
                    secret_str = str(v or "")
                    out[k] = mask_secret_value(secret_str)
                    out[f"has_{k}"] = bool(secret_str)
                else:
                    out[k] = v
            return out
        return raw

    def to_storage_dict(self) -> dict[str, Any]:
        """Explicit internal-only dict for local state persistence."""
        return asdict(self)


# ---------------------------------------------------------------------------
# M1 Strong-Typed Result DTOs (PROJECT.md §2 & §8.5)
# ---------------------------------------------------------------------------


@dataclass
class AccountInfo:
    """Discovered or active WeChat 4.x account metadata (strictly no secrets)."""

    wxid: str
    nickname: str = ""
    data_dir: str = ""
    db_dir: str = ""
    is_current: bool = False
    source: str = "wechat"  # wechat | echotrace | manual

    def to_dict(self) -> dict[str, Any]:
        return {
            "wxid": self.wxid,
            "nickname": self.nickname,
            "data_dir": self.data_dir,
            "db_dir": self.db_dir,
            "is_current": self.is_current,
            "source": self.source,
        }


@dataclass
class NativeStatus:
    ready: bool
    binaries: dict[str, dict[str, Any]] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "binaries": self.binaries,
            "missing": list(self.missing),
        }


@dataclass
class DecryptResult:
    source: str
    output: str
    bytes_written: int = 0
    sha256: str = ""
    success: bool = True
    ext: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "output": self.output,
            "bytes_written": self.bytes_written,
            "sha256": self.sha256,
            "success": self.success,
            "ext": self.ext,
        }


@dataclass
class KeyExtractionResult:
    key_hex: str
    target_pid: int
    elapsed_ms: int = 0

    def to_safe_dict(self) -> dict[str, Any]:
        """Never serialize raw key_hex in status/log payloads."""
        return {
            "has_key": bool(self.key_hex),
            "key_masked": mask_secret_value(self.key_hex),
            "target_pid": self.target_pid,
            "elapsed_ms": self.elapsed_ms,
        }


@dataclass
class EchoTraceConfig:
    found: bool = False
    data_dir: str = ""
    decrypted_db_dir: str = ""
    documents_path: str = ""
    manual_wxid: str = ""
    database_mode: str = ""
    image_xor_key: str = ""
    has_image_xor_key: bool = False
    has_decrypt_key: bool = False
    has_image_aes_key: bool = False

    def __post_init__(self) -> None:
        if self.image_xor_key:
            self.has_image_xor_key = True

    def to_dict(self) -> dict[str, Any]:
        """Never expose raw image_xor_key; emit only presence flag and masked preview."""
        return {
            "found": self.found,
            "data_dir": self.data_dir,
            "decrypted_db_dir": self.decrypted_db_dir,
            "documents_path": self.documents_path,
            "manual_wxid": self.manual_wxid,
            "database_mode": self.database_mode,
            "image_xor_key": mask_secret_value(self.image_xor_key) if self.image_xor_key else "",
            "has_image_xor_key": bool(self.has_image_xor_key or self.image_xor_key),
            "has_decrypt_key": self.has_decrypt_key,
            "has_image_aes_key": self.has_image_aes_key,
        }


@dataclass
class DiscoveryResult:
    wechat_accounts: list[AccountInfo] = field(default_factory=list)
    echotrace: EchoTraceConfig = field(default_factory=EchoTraceConfig)
    native: NativeStatus = field(default_factory=lambda: NativeStatus(ready=False))
    wechat_pids: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "wechat_accounts": [a.to_dict() for a in self.wechat_accounts],
            "echotrace": self.echotrace.to_dict(),
            "native": self.native.to_dict(),
            "wechat_pids": list(self.wechat_pids),
            "warnings": list(self.warnings),
        }


# ---------------------------------------------------------------------------
# M2 Normalized Domain Models (PROJECT.md §3.1 & §8)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Cursor:
    """Stable strictly-increasing pagination / incremental export cursor."""

    sort_seq: int
    create_time: int
    local_id: int

    def as_tuple(self) -> tuple[int, int, int]:
        return (int(self.sort_seq), int(self.create_time), int(self.local_id))

    def __gt__(self, other: "Cursor") -> bool:
        return self.as_tuple() > other.as_tuple()

    def __ge__(self, other: "Cursor") -> bool:
        return self.as_tuple() >= other.as_tuple()

    def to_dict(self) -> dict[str, int]:
        return {
            "sort_seq": int(self.sort_seq),
            "create_time": int(self.create_time),
            "local_id": int(self.local_id),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Cursor":
        if not isinstance(data, dict):
            raise ExporterError(ErrorCode.VALIDATION_ERROR, "cursor 必须是对象")
        vals: dict[str, int] = {}
        for key in ("sort_seq", "create_time", "local_id"):
            raw = data.get(key, 0)
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ExporterError(
                    ErrorCode.VALIDATION_ERROR,
                    f"cursor.{key} 必须是整数",
                    details={"field": f"cursor.{key}"},
                )
            if raw < 0:
                raise ExporterError(
                    ErrorCode.INVALID_ARGUMENT,
                    f"cursor.{key} 不能为负数",
                    details={"field": f"cursor.{key}"},
                )
            vals[key] = raw
        return cls(
            sort_seq=vals["sort_seq"],
            create_time=vals["create_time"],
            local_id=vals["local_id"],
        )


@dataclass
class ContactInfo:
    """WeChat contact or group member."""

    username: str
    nick_name: str = ""
    remark: str = ""
    alias: str = ""
    avatar_url: str = ""
    is_group: bool = False

    @property
    def display_name(self) -> str:
        return (self.remark or self.nick_name or self.alias or self.username).strip()

    def to_dict(self) -> dict[str, Any]:
        return {
            "username": self.username,
            "nick_name": self.nick_name,
            "remark": self.remark,
            "alias": self.alias,
            "avatar_url": self.avatar_url,
            "is_group": self.is_group,
            "display_name": self.display_name,
        }


@dataclass
class ChatSession:
    """A WeChat conversation (1-on-1 or group)."""

    username: str
    display_name: str
    is_group: bool = False
    nick_name: str = ""
    remark: str = ""
    last_timestamp: int = 0
    last_summary: str = ""
    unread_count: int = 0
    message_count: int = 0
    attachment_count: int = 0
    last_exported_at: str = ""
    last_exported_seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AttachmentMeta:
    """Metadata describing a file/image/video/voice attachment on a message."""

    kind: Literal["file", "image", "video", "voice", "emoji"]
    file_name: str = ""
    file_ext: str = ""
    file_size: int = 0
    md5: str = ""
    voice_duration_ms: int = 0
    local_source_path: str = ""        # internal-only physical source path (never exported)
    is_encrypted_dat: bool = False
    archived_rel_path: str = ""        # relative POSIX path inside export root
    sha256: str = ""
    deduplicated: bool = False
    status: Literal["pending", "resolved", "archived", "missing", "error"] = "pending"

    def to_dict(self, *, include_internal: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "kind": self.kind,
            "file_name": self.file_name,
            "file_ext": self.file_ext,
            "file_size": self.file_size,
            "md5": self.md5,
            "voice_duration_ms": self.voice_duration_ms,
            "is_encrypted_dat": self.is_encrypted_dat,
            "archived_rel_path": self.archived_rel_path,
            "sha256": self.sha256,
            "deduplicated": self.deduplicated,
            "status": self.status,
        }
        if include_internal:
            data["local_source_path"] = self.local_source_path
        return data


@dataclass
class ParsedMessageContent:
    """Result of parsing a WeChat 4.x message XML/text payload."""

    category: MsgCategory
    content: str
    quoted_sender: str = ""
    quoted_content: str = ""
    attachment: AttachmentMeta | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedAppMessage:
    """Result of parsing a WeChat <appmsg> payload."""

    appmsg_type: int = 0
    title: str = ""
    des: str = ""
    url: str = ""
    file_ext: str = ""
    total_len: int = 0
    md5: str = ""
    refer_sender: str = ""
    refer_content: str = ""
    refer_type: str = ""


@dataclass
class ChatMessage:
    """Normalized WeChat 4.x message with enforced role/is_send invariants."""

    local_id: int
    sort_seq: int
    create_time: int                   # UTC Unix epoch seconds
    created_at_iso: str                # Deterministic RFC 3339 UTC (YYYY-MM-DDTHH:MM:SSZ)
    session_id: str
    local_type: int
    category: MsgCategory
    sender_wxid: str
    sender_name: str
    is_send: bool
    role: RoleType                     # enforced by __post_init__
    content: str
    account_wxid: str = ""
    external_message_id: str = ""
    raw_xml: str = ""                  # internal only, excluded from to_dict / to_export_dict
    quoted_sender: str = ""
    quoted_content: str = ""
    attachment: AttachmentMeta | None = None
    source_db: str = ""                # internal only, excluded from to_dict / to_export_dict
    server_id: int = 0

    def __post_init__(self) -> None:
        self.create_time = int(self.create_time)
        expected_iso = epoch_to_utc_iso(self.create_time)
        if not self.created_at_iso:
            self.created_at_iso = expected_iso
        elif self.created_at_iso != expected_iso:
            raise ExporterError(
                ErrorCode.INVALID_ARGUMENT,
                "created_at_iso must match create_time UTC timestamp",
            )
        # Enforce strict role <-> is_send invariant (PROJECT.md §3.1 & §5.2)
        if self.category == "system":
            self.is_send = False
            self.role = "system"
        elif self.is_send:
            self.role = "assistant"
        else:
            self.role = "user"
        if not self.external_message_id:
            self.external_message_id = build_external_message_id(
                self.account_wxid, self.session_id, self.local_id, self.server_id
            )

    @property
    def cursor(self) -> Cursor:
        return Cursor(
            sort_seq=int(self.sort_seq),
            create_time=int(self.create_time),
            local_id=int(self.local_id),
        )

    @classmethod
    def create(
        cls,
        *,
        local_id: int,
        sort_seq: int,
        create_time: int,
        session_id: str,
        local_type: int,
        category: MsgCategory,
        sender_wxid: str,
        sender_name: str,
        is_send: bool,
        content: str,
        account_wxid: str = "",
        raw_xml: str = "",
        quoted_sender: str = "",
        quoted_content: str = "",
        attachment: AttachmentMeta | None = None,
        source_db: str = "",
        server_id: int = 0,
    ) -> "ChatMessage":
        """Canonical factory ensuring deterministic UTC ISO time, role, and external_message_id."""
        resolved_is_send = False if category == "system" else bool(is_send)
        resolved_role: RoleType = (
            "system" if category == "system" else ("assistant" if resolved_is_send else "user")
        )
        return cls(
            local_id=int(local_id),
            sort_seq=int(sort_seq),
            create_time=int(create_time),
            created_at_iso=epoch_to_utc_iso(int(create_time)),
            session_id=session_id,
            local_type=int(local_type),
            category=category,
            sender_wxid=sender_wxid,
            sender_name=sender_name,
            is_send=resolved_is_send,
            role=resolved_role,
            content=content,
            account_wxid=account_wxid,
            external_message_id=build_external_message_id(
                account_wxid, session_id, int(local_id), int(server_id)
            ),
            raw_xml=raw_xml,
            quoted_sender=quoted_sender,
            quoted_content=quoted_content,
            attachment=attachment,
            source_db=source_db,
            server_id=int(server_id),
        )

    def to_dict(self) -> dict[str, Any]:
        """Safe API/UI preview serialization (whitelist: excludes raw_xml, source_db, local_source_path)."""
        return {
            "local_id": self.local_id,
            "sort_seq": self.sort_seq,
            "create_time": self.create_time,
            "created_at_iso": self.created_at_iso,
            "session_id": self.session_id,
            "account_wxid": self.account_wxid,
            "external_message_id": self.external_message_id,
            "local_type": self.local_type,
            "category": self.category,
            "sender_wxid": self.sender_wxid,
            "sender_name": self.sender_name,
            "is_send": self.is_send,
            "from_me": self.is_send,
            "role": self.role,
            "content": self.content,
            "quoted_sender": self.quoted_sender,
            "quoted_content": self.quoted_content,
            "attachment": self.attachment.to_dict(include_internal=False) if self.attachment else None,
            "server_id": self.server_id,
        }

    def to_export_dict(
        self,
        *,
        is_group: bool = False,
        content_override: str | None = None,
    ) -> dict[str, Any]:
        """Strict wechat-ai-cs compatible whitelist export payload (PROJECT.md §5.1)."""
        msg_type = "text" if self.category in ("text", "quote") else str(self.category)
        return {
            "contact_id": self.session_id,
            "sender_id": self.sender_wxid or self.sender_name or self.session_id,
            "sender_name": self.sender_name or self.sender_wxid,
            "role": self.role,
            "from_me": bool(self.is_send),
            "content": self.content if content_override is None else content_override,
            "created_at": self.created_at_iso,
            "is_group": bool(is_group),
            "msg_type": msg_type,
            "external_message_id": self.external_message_id,
        }


# ---------------------------------------------------------------------------
# M3 Export, Style Learning, Filtering, Progress & Push DTOs
# ---------------------------------------------------------------------------


@dataclass
class StylePair:
    """Extracted customer->me QA pair for AI customer service style learning."""

    contact_id: str
    session_name: str
    is_group: bool
    question: str
    answer: str
    timestamp: str
    context_prev: list[dict[str, str]] = field(default_factory=list)
    question_turns: int = 1
    answer_turns: int = 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StyleProcessingResult:
    messages: list[ChatMessage] = field(default_factory=list)
    pairs: list[StylePair] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "messages_count": len(self.messages),
            "pairs": [p.to_dict() for p in self.pairs],
            "stats": dict(self.stats),
        }


@dataclass
class ExportArtifact:
    path: str
    format: str
    record_count: int = 0
    sha256: str = ""
    bytes_written: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AttachmentManifestItem:
    session_id: str
    session_name: str
    sender_wxid: str
    sender_name: str
    created_at: str
    kind: str
    original_name: str
    file_ext: str
    file_size: int
    sha256: str
    archived_rel_path: str
    deduplicated: bool
    status: str
    context_before: str = ""
    context_after: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PushConnectionResult:
    ok: bool
    version: str = ""
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PushSessionResult:
    contact_id: str
    inserted_messages: int = 0
    skipped_duplicates: int = 0
    extracted_style_pairs: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TaskError:
    """Sanitized structured error recorded on a task (never contains secrets/raw messages)."""

    code: str
    message: str
    session_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.session_id:
            out["session_id"] = self.session_id
        return out


@dataclass
class ProgressEvent:
    """Monotonic SSE progress event (PROJECT.md §6.3)."""

    task_id: str
    sequence: int
    phase: str
    event_type: Literal["progress", "warning", "error", "completed", "cancelled"] = "progress"
    current_session_id: str = ""
    sessions_done: int = 0
    sessions_total: int = 0
    messages_done: int = 0
    messages_total: int = 0
    attachments_done: int = 0
    attachments_total: int = 0
    counters: dict[str, Any] = field(default_factory=dict)
    error: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "sequence": self.sequence,
            "phase": self.phase,
            "event_type": self.event_type,
            "current_session_id": self.current_session_id,
            "sessions_done": self.sessions_done,
            "sessions_total": self.sessions_total,
            "messages_done": self.messages_done,
            "messages_total": self.messages_total,
            "attachments_done": self.attachments_done,
            "attachments_total": self.attachments_total,
            "counters": dict(self.counters),
            "error": self.error,
        }


VALID_EXPORT_FORMATS: frozenset[str] = frozenset(
    {"ai_cs_json", "style_jsonl", "persona_md", "markdown", "excel", "csv", "attachments"}
)

VALID_SENDER_MODES: frozenset[str] = frozenset({"all", "only_me", "only_others"})


def _parse_strict_bool(value: Any, field_name: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ExporterError(
        ErrorCode.VALIDATION_ERROR,
        f"字段 {field_name} 必须是布尔值",
        details={"field": field_name},
    )


def _parse_strict_int(
    value: Any,
    field_name: str,
    *,
    allow_none: bool = True,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int | None:
    if value is None:
        if allow_none:
            return None
        raise ExporterError(
            ErrorCode.VALIDATION_ERROR,
            f"字段 {field_name} 不能为空",
            details={"field": field_name},
        )
    if isinstance(value, bool) or not isinstance(value, int):
        raise ExporterError(
            ErrorCode.VALIDATION_ERROR,
            f"字段 {field_name} 必须是整数",
            details={"field": field_name},
        )
    if min_value is not None and value < min_value:
        raise ExporterError(
            ErrorCode.INVALID_ARGUMENT,
            f"字段 {field_name} 不能小于 {min_value}",
            details={"field": field_name},
        )
    if max_value is not None and value > max_value:
        raise ExporterError(
            ErrorCode.INVALID_ARGUMENT,
            f"字段 {field_name} 不能大于 {max_value}",
            details={"field": field_name},
        )
    return value


def _parse_strict_str_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ExporterError(
            ErrorCode.VALIDATION_ERROR,
            f"字段 {field_name} 必须是字符串数组",
            details={"field": field_name},
        )
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ExporterError(
                ErrorCode.VALIDATION_ERROR,
                f"字段 {field_name} 的元素必须是字符串",
                details={"field": field_name},
            )
        cleaned = item.strip()
        if cleaned:
            out.append(cleaned)
    return out


@dataclass
class MessageFilter:
    """Advanced filter criteria for preview & export."""

    start_time: int | None = None
    end_time: int | None = None
    sender_mode: Literal["all", "only_me", "only_others"] = "all"
    sender_keyword: str = ""
    include_keywords: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    file_extensions: list[str] = field(default_factory=list)
    min_file_size_bytes: int | None = None
    max_file_size_bytes: int | None = None
    exclude_system: bool = False
    after_cursor: Cursor | None = None
    after_sort_seq: int | None = None
    after_create_time: int | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "MessageFilter":
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise ExporterError(ErrorCode.VALIDATION_ERROR, "filters 必须是对象")
        start_time = _parse_strict_int(data.get("start_time"), "start_time", min_value=0)
        end_time = _parse_strict_int(data.get("end_time"), "end_time", min_value=0)
        if start_time is not None and end_time is not None and start_time > end_time:
            raise ExporterError(ErrorCode.INVALID_ARGUMENT, "start_time 不能大于 end_time")
        raw_sender_mode = data.get("sender_mode")
        if raw_sender_mode is None:
            sender_mode = "all"
        elif isinstance(raw_sender_mode, str):
            sender_mode = raw_sender_mode.strip() or "all"
        else:
            raise ExporterError(ErrorCode.VALIDATION_ERROR, "sender_mode 必须是字符串")
        if sender_mode not in VALID_SENDER_MODES:
            raise ExporterError(
                ErrorCode.INVALID_ARGUMENT,
                "sender_mode 取值非法",
                details={"field": "sender_mode"},
            )
        min_size = _parse_strict_int(data.get("min_file_size_bytes"), "min_file_size_bytes", min_value=0)
        max_size = _parse_strict_int(data.get("max_file_size_bytes"), "max_file_size_bytes", min_value=0)
        if min_size is not None and max_size is not None and min_size > max_size:
            raise ExporterError(ErrorCode.INVALID_ARGUMENT, "min_file_size_bytes 不能大于 max_file_size_bytes")
        raw_cursor = data.get("after_cursor")
        cursor: Cursor | None = None
        if raw_cursor is not None:
            if not isinstance(raw_cursor, dict):
                raise ExporterError(ErrorCode.VALIDATION_ERROR, "after_cursor 必须是对象")
            cursor = Cursor.from_dict(raw_cursor)
        include_keywords = _parse_strict_str_list(data.get("include_keywords"), "include_keywords")
        exclude_keywords = _parse_strict_str_list(data.get("exclude_keywords"), "exclude_keywords")
        categories = [x.lower() for x in _parse_strict_str_list(data.get("categories"), "categories")]
        file_extensions = [
            (x if x.startswith(".") else f".{x}").lower()
            for x in _parse_strict_str_list(data.get("file_extensions"), "file_extensions")
        ]
        return cls(
            start_time=start_time,
            end_time=end_time,
            sender_mode=sender_mode,  # type: ignore[arg-type]
            sender_keyword=str(data.get("sender_keyword") or "").strip(),
            include_keywords=include_keywords,
            exclude_keywords=exclude_keywords,
            categories=categories,
            file_extensions=file_extensions,
            min_file_size_bytes=min_size,
            max_file_size_bytes=max_size,
            exclude_system=_parse_strict_bool(data.get("exclude_system"), "exclude_system", False),
            after_cursor=cursor,
            after_sort_seq=_parse_strict_int(data.get("after_sort_seq"), "after_sort_seq", min_value=0),
            after_create_time=_parse_strict_int(data.get("after_create_time"), "after_create_time", min_value=0),
        )


@dataclass
class ExportRequest:
    """Parameters describing a batch export task."""

    session_ids: list[str]
    export_dir: str
    formats: list[str] = field(
        default_factory=lambda: ["ai_cs_json", "style_jsonl", "persona_md", "markdown"]
    )
    incremental: bool = True
    profile_id: str = "default"
    mask_pii: bool = False
    merge_window_seconds: int = 900
    filter_injection: bool = True
    export_images: bool = True
    export_documents: bool = True
    export_videos: bool = True
    export_voices: bool = True
    dedup_attachments: bool = True
    attachment_path_template: str = "{session}/{category}/{YYYY-MM}/{YYYYMMDD}_{sender}_{filename}"
    push_to_aics: bool = False
    filters: MessageFilter = field(default_factory=MessageFilter)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ExportRequest":
        if not isinstance(data, dict):
            raise ExporterError(ErrorCode.VALIDATION_ERROR, "ExportRequest 必须是对象")
        session_ids = _parse_strict_str_list(data.get("session_ids"), "session_ids")
        raw_formats = data.get("formats")
        if raw_formats is None:
            formats = ["ai_cs_json", "style_jsonl", "persona_md", "markdown"]
        else:
            formats = [f.lower() for f in _parse_strict_str_list(raw_formats, "formats")]
        unknown_formats = [f for f in formats if f not in VALID_EXPORT_FORMATS]
        if unknown_formats:
            raise ExporterError(
                ErrorCode.INVALID_ARGUMENT,
                "包含不支持的导出格式",
                details={"unknown_formats": unknown_formats},
            )
        merge_window = _parse_strict_int(
            data.get("merge_window_seconds", 900),
            "merge_window_seconds",
            allow_none=False,
            min_value=1,
            max_value=86400,
        )
        assert merge_window is not None
        return cls(
            session_ids=session_ids,
            export_dir=str(data.get("export_dir") or "").strip(),
            formats=formats,
            incremental=_parse_strict_bool(data.get("incremental"), "incremental", True),
            profile_id=str(data.get("profile_id") or "default").strip() or "default",
            mask_pii=_parse_strict_bool(data.get("mask_pii"), "mask_pii", False),
            merge_window_seconds=merge_window,
            filter_injection=_parse_strict_bool(data.get("filter_injection"), "filter_injection", True),
            export_images=_parse_strict_bool(data.get("export_images"), "export_images", True),
            export_documents=_parse_strict_bool(data.get("export_documents"), "export_documents", True),
            export_videos=_parse_strict_bool(data.get("export_videos"), "export_videos", True),
            export_voices=_parse_strict_bool(data.get("export_voices"), "export_voices", True),
            dedup_attachments=_parse_strict_bool(data.get("dedup_attachments"), "dedup_attachments", True),
            attachment_path_template=str(
                data.get("attachment_path_template")
                or "{session}/{category}/{YYYY-MM}/{YYYYMMDD}_{sender}_{filename}"
            ),
            push_to_aics=_parse_strict_bool(data.get("push_to_aics"), "push_to_aics", False),
            filters=MessageFilter.from_dict(data.get("filters")),
        )


@dataclass
class ExportTaskProgress:
    """Snapshot of current running task progress."""

    task_id: str
    status: Literal["pending", "running", "completed", "cancelled", "failed"] = "pending"
    phase: str = "init"
    sessions_done: int = 0
    sessions_total: int = 0
    messages_done: int = 0
    attachments_done: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ExportTaskResult:
    """Summary returned when an export task finishes."""

    task_id: str
    status: Literal["pending", "running", "completed", "cancelled", "failed"] = "pending"
    export_dir: str = ""
    sessions_total: int = 0
    sessions_done: int = 0
    messages_exported: int = 0
    style_pairs_extracted: int = 0
    attachments_archived: int = 0
    attachments_deduped: int = 0
    attachments_missing: int = 0
    output_files: list[str] = field(default_factory=list)
    artifacts: list[ExportArtifact] = field(default_factory=list)
    aics_push_summary: dict[str, Any] = field(default_factory=dict)
    errors: list[TaskError] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""

    def add_error(self, code: str | ErrorCode, message: str, session_id: str = "") -> None:
        self.errors.append(TaskError(code=str(code), message=message, session_id=session_id))

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "export_dir": self.export_dir,
            "sessions_total": self.sessions_total,
            "sessions_done": self.sessions_done,
            "messages_exported": self.messages_exported,
            "style_pairs_extracted": self.style_pairs_extracted,
            "attachments_archived": self.attachments_archived,
            "attachments_deduped": self.attachments_deduped,
            "attachments_missing": self.attachments_missing,
            "output_files": list(self.output_files),
            "artifacts": [a.to_dict() for a in self.artifacts],
            "aics_push_summary": dict(self.aics_push_summary),
            "errors": [
                e.to_dict() if isinstance(e, TaskError) else dict(e)
                for e in self.errors
            ],
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }

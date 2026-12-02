"""Read-only access to WeChat 4.x databases (PROJECT.md §3.2).

Every SQLite connection is opened with ``mode=ro`` and ``PRAGMA query_only=ON`` so a
bug can never corrupt the user's live chat databases.  Messages are read from the
per-shard ``message_*.db`` files, merged on ``(sort_seq, create_time, local_id)`` and
normalized into :class:`ChatMessage` (role/`is_send` invariant enforced by the model).
"""

from __future__ import annotations

import hashlib
import heapq
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from app.core.wechat.models import (
    AccountInfo,
    AttachmentMeta,
    ChatMessage,
    ChatSession,
    ContactInfo,
    Cursor,
    ErrorCode,
    ExporterError,
    MessageFilter,
)
from app.core.wechat.xml_parser import SYSTEM_LOCAL_TYPES, WeChatXmlParser

DEFAULT_BATCH_SIZE = 1000
MAX_BATCH_SIZE = 5000
_MIN_BATCH_SIZE = 1
_MAX_TEXT_BYTES = 64 * 1024


def _normalize_batch_size(value: Any) -> int:
    """Clamp ``batch_size`` into a sane window (R4 P2).

    上界不是性能洁癖：`fetchmany(10**9)` 等于把整表一次性读回内存，
    正是 P1-9 要消灭的行为，所以越界一律拒绝而不是"悄悄夹住"。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ExporterError(
            ErrorCode.INVALID_ARGUMENT,
            "batch_size 必须是 1 到 5000 之间的整数",
            details={"batch_size": str(value)},
        )
    if value < _MIN_BATCH_SIZE or value > MAX_BATCH_SIZE:
        raise ExporterError(
            ErrorCode.INVALID_ARGUMENT,
            f"batch_size 必须在 {_MIN_BATCH_SIZE} 到 {MAX_BATCH_SIZE} 之间，收到 {value}",
            details={"batch_size": value, "min": _MIN_BATCH_SIZE, "max": MAX_BATCH_SIZE},
        )
    return value

_MSG_TABLE_PREFIX = "Msg_"
_SENDER_TABLES = ("Name2Id", "name2id", "Name2ID")
_SESSION_TABLES = ("SessionTable", "session", "Session", "SessionInfo")
_CONTACT_TABLES = ("Contact", "contact", "ContactInfo")


class DbReadError(ExporterError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(ErrorCode.DB_READ_FAILED, message, details=details)


@dataclass
class SessionFilter:
    """Lightweight filter for :meth:`WeChatDbReader.list_sessions`."""

    search: str = ""
    kind: str = "all"  # all | dm | group

    @classmethod
    def from_value(cls, value: Any) -> "SessionFilter":
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        if isinstance(value, dict):
            return cls(search=str(value.get("search") or ""), kind=str(value.get("kind") or "all"))
        return cls(
            search=str(getattr(value, "search", "") or ""),
            kind=str(getattr(value, "kind", "all") or "all"),
        )


@dataclass
class _Shard:
    path: Path
    conn: sqlite3.Connection
    table: str
    sender_map: dict[int, str] = field(default_factory=dict)


def _connect_readonly(path: Path) -> sqlite3.Connection:
    uri = f"file:{path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA trusted_schema=OFF")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(r[0]) for r in rows}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    except sqlite3.DatabaseError:
        return set()
    return {str(r[1]) for r in rows}


def _pick_table(existing: set[str], candidates: tuple[str, ...]) -> str | None:
    lowered = {name.lower(): name for name in existing}
    for candidate in candidates:
        if candidate in existing:
            return candidate
        hit = lowered.get(candidate.lower())
        if hit:
            return hit
    return None


def msg_table_name(session_id: str) -> str:
    digest = hashlib.md5((session_id or "").encode("utf-8")).hexdigest().upper()
    return f"{_MSG_TABLE_PREFIX}{digest}"


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _canonical_category(category: str) -> str:
    return category if category else "unknown"


_MESSAGE_SHARD_RE = re.compile(r"^message_\d+\.db$", re.IGNORECASE)
_WXID_SUFFIX_RE = re.compile(r"^(wxid_[A-Za-z0-9_-]+)_[0-9a-fA-F]{4}$")


def _wxid_candidates(wxid: str) -> set[str]:
    """WeChat 4.x account folders append a 4-hex suffix (e.g. wxid_xxx_cda6)
    while Name2Id inside message_*.db stores the canonical wxid_xxx."""
    cleaned = (wxid or "").strip()
    if not cleaned:
        return set()
    out = {cleaned}
    m = _WXID_SUFFIX_RE.match(cleaned)
    if m:
        out.add(m.group(1))
    return out


def _find_db_file(root: Path, filename: str, subdir: str) -> Path:
    """Locate a decrypted DB in either flat layout or WeChat 4.x subdir layout."""
    for cand in (
        root / filename,
        root / subdir / filename,
        root / "db_storage" / subdir / filename,
        root / "db_storage" / filename,
    ):
        if cand.is_file():
            return cand
    return root / filename


def _find_message_shards(root: Path) -> list[Path]:
    """Locate message_0.db .. message_N.db in flat or WeChat 4.x message/ subdir."""
    found: dict[Path, Path] = {}
    search_dirs = (
        root,
        root / "message",
        root / "db_storage" / "message",
        root / "db_storage",
    )
    for d in search_dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("message_*.db")):
            if p.is_file() and _MESSAGE_SHARD_RE.match(p.name):
                found[p.resolve()] = p
    return sorted(found.values(), key=lambda p: p.name.lower())


class WeChatDbReader:
    """Read-only, incremental reader over a decrypted WeChat 4.x ``db_storage`` tree."""

    def __init__(self, db_dir: Path | str | None = None, my_wxid: str = "") -> None:
        self._db_dir: Path | None = Path(db_dir) if db_dir else None
        self._account: AccountInfo | None = (
            AccountInfo(wxid=my_wxid) if my_wxid else None
        )
        self._shards: list[_Shard] = []
        self._contacts: dict[str, ContactInfo] = {}
        self._sessions_meta: dict[str, dict[str, Any]] = {}
        self._parser = WeChatXmlParser()
        self._opened = False

    # -- lifecycle ------------------------------------------------------------

    @property
    def db_dir(self) -> Path | None:
        return self._db_dir

    @property
    def account(self) -> AccountInfo | None:
        return self._account

    def open(self, db_dir: Path | str, account: AccountInfo) -> None:
        if self._opened:
            self.close()
        path = Path(db_dir)
        if not path.exists() or not path.is_dir():
            raise DbReadError(f"数据库目录不存在：{path.name}")
        candidates = _find_message_shards(path)
        session_db = _find_db_file(path, "session.db", "session")
        contact_db = _find_db_file(path, "contact.db", "contact")
        if not candidates and not session_db.exists() and not contact_db.exists():
            raise DbReadError("目录中没有找到微信数据库文件（session.db / message_*.db）")

        self._db_dir = path
        self._account = account
        self._contacts = self._load_contacts(contact_db)
        self._sessions_meta = self._load_session_meta(session_db)
        self._shards = []
        try:
            for shard_path in candidates:
                conn = _connect_readonly(shard_path)
                self._shards.append(_Shard(path=shard_path, conn=conn, table=""))
        except sqlite3.DatabaseError as exc:
            self.close()
            raise DbReadError(f"无法打开消息数据库：{exc}") from exc
        if not self._shards and session_db.exists():
            # A decrypted tree with only session.db is valid but has no messages yet.
            pass
        self._opened = True

    def close(self) -> None:
        for shard in self._shards:
            try:
                shard.conn.close()
            except sqlite3.Error:
                pass
        self._shards = []
        self._opened = False

    def __enter__(self) -> "WeChatDbReader":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- metadata -------------------------------------------------------------

    def get_status(self) -> dict[str, Any]:
        return {
            "open": self._opened,
            "db_dir": str(self._db_dir) if self._db_dir else "",
            "my_wxid": self._account.wxid if self._account else "",
            "shards": len(self._shards),
            "contacts": len(self._contacts),
            "shard_files": [s.path.name for s in self._shards],
        }

    def list_contacts(self) -> list[ContactInfo]:
        self._require_open()
        return sorted(self._contacts.values(), key=lambda c: (c.display_name.lower(), c.username))

    def list_sessions(self, filter: SessionFilter | dict[str, Any] | None = None) -> list[ChatSession]:
        self._require_open()
        criteria = SessionFilter.from_value(filter)
        sessions: list[ChatSession] = []
        known: set[str] = set()
        for username, meta in self._sessions_meta.items():
            contact = self._contacts.get(username)
            session = self._build_session(username, contact, meta)
            sessions.append(session)
            known.add(username)

        # Contacts that own a Msg_ table but are missing from session.db are still real
        # conversations (decrypted trees can be partial).
        for username, contact in self._contacts.items():
            if username in known:
                continue
            if not self._has_message_table(username):
                continue
            sessions.append(self._build_session(username, contact, {}))

        if criteria.kind == "group":
            sessions = [s for s in sessions if s.is_group]
        elif criteria.kind == "dm":
            sessions = [s for s in sessions if not s.is_group]

        if criteria.search:
            needle = criteria.search.strip().lower()
            sessions = [
                s
                for s in sessions
                if needle in s.display_name.lower()
                or needle in s.username.lower()
                or needle in (s.nick_name or "").lower()
                or needle in (s.remark or "").lower()
            ]

        sessions.sort(key=lambda s: (-s.last_timestamp, s.display_name.lower(), s.username))
        return sessions

    def get_session(self, session_id: str) -> ChatSession | None:
        for session in self.list_sessions():
            if session.username == session_id:
                return session
        return None

    def resolve_sender(self, session_id: str, real_sender_id: int) -> str:
        """Map ``real_sender_id`` to a wxid using the shard's ``Name2Id`` table."""
        for shard in self._shards:
            if not shard.table:
                continue
            table = self._msg_table_for(shard, session_id)
            if not table:
                continue
            if not shard.sender_map:
                shard.sender_map = self._load_sender_map(shard.conn)
            return shard.sender_map.get(int(real_sender_id), "")
        return ""

    # -- messages -------------------------------------------------------------

    def iter_messages(
        self,
        session_id: str,
        filters: MessageFilter | dict[str, Any] | None = None,
        after: Cursor | None = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> Iterator[ChatMessage]:
        self._require_open()
        criteria = filters if isinstance(filters, MessageFilter) else MessageFilter.from_dict(filters)
        cursor = after or criteria.after_cursor
        batch_size = _normalize_batch_size(batch_size)
        for batch in self._iter_batches(session_id, criteria, cursor, batch_size):
            yield from batch

    def query_messages(
        self,
        session_id: str,
        filters: MessageFilter | dict[str, Any] | None = None,
        *,
        limit: int | None = None,
        offset: int = 0,
        order: str = "asc",
    ) -> list[ChatMessage]:
        rows: list[ChatMessage] = []
        descending = (order or "asc").lower() == "desc"
        start = max(0, int(offset))
        wanted = None if limit is None else max(0, int(limit))
        if descending:
            # Newest-first *with* a limit must select from the tail, so the whole slice is
            # materialized before reversing (offset/limit are applied in display order).
            everything = list(self.iter_messages(session_id, filters))
            everything.reverse()
            rows = everything[start:] if wanted is None else everything[start : start + wanted]
            return rows

        skipped = 0
        for message in self.iter_messages(session_id, filters):
            if skipped < start:
                skipped += 1
                continue
            rows.append(message)
            if wanted is not None and len(rows) >= wanted:
                break
        return rows

    def count_messages(
        self,
        session_id: str,
        filters: MessageFilter | dict[str, Any] | None = None,
    ) -> int:
        return sum(1 for _ in self.iter_messages(session_id, filters))

    def latest_cursor(self, session_id: str) -> Cursor | None:
        last: Cursor | None = None
        for message in self.iter_messages(session_id):
            last = message.cursor
        return last

    # -- internals ------------------------------------------------------------

    def _require_open(self) -> None:
        if not self._opened:
            raise DbReadError("数据库尚未打开，请先调用 open(db_dir, account)")

    def _load_contacts(self, contact_db: Path) -> dict[str, ContactInfo]:
        if not contact_db.exists():
            return {}
        try:
            conn = _connect_readonly(contact_db)
        except sqlite3.DatabaseError:
            return {}
        try:
            table = _pick_table(_table_names(conn), _CONTACT_TABLES)
            if not table:
                return {}
            cols = _columns(conn, table)
            wanted = [
                c
                for c in ("username", "user_name", "nick_name", "nickname", "remark", "alias", "local_type")
                if c in cols
            ]
            if not wanted:
                return {}
            rows = conn.execute(f'SELECT {", ".join(wanted)} FROM "{table}"').fetchall()
            contacts: dict[str, ContactInfo] = {}
            for row in rows:
                data = dict(row)
                username = str(data.get("username") or data.get("user_name") or "").strip()
                if not username:
                    continue
                local_type = _int(data.get("local_type"), 0)
                contacts[username] = ContactInfo(
                    username=username,
                    nick_name=str(data.get("nick_name") or data.get("nickname") or ""),
                    remark=str(data.get("remark") or ""),
                    alias=str(data.get("alias") or ""),
                    is_group=bool(local_type & 0x08) or "@chatroom" in username,
                )
            return contacts
        except sqlite3.DatabaseError:
            return {}
        finally:
            conn.close()

    def _load_session_meta(self, session_db: Path) -> dict[str, dict[str, Any]]:
        if not session_db.exists():
            return {}
        try:
            conn = _connect_readonly(session_db)
        except sqlite3.DatabaseError:
            return {}
        try:
            table = _pick_table(_table_names(conn), _SESSION_TABLES)
            if not table:
                return {}
            cols = _columns(conn, table)
            id_col = next(
                (c for c in ("username", "user_name", "str_username", "session_id") if c in cols), None
            )
            if not id_col:
                return {}
            wanted = [
                c
                for c in (
                    id_col,
                    "sort_timestamp",
                    "last_timestamp",
                    "timestamp",
                    "summary",
                    "last_msg",
                    "unread_count",
                    "unread",
                )
                if c in cols
            ]
            rows = conn.execute(f'SELECT {", ".join(dict.fromkeys(wanted))} FROM "{table}"').fetchall()
            meta: dict[str, dict[str, Any]] = {}
            for row in rows:
                data = dict(row)
                username = str(data.get(id_col) or "").strip()
                if not username:
                    continue
                ts = _int(data.get("sort_timestamp") or data.get("last_timestamp") or data.get("timestamp"))
                meta[username] = {
                    "last_timestamp": ts,
                    "last_summary": str(data.get("summary") or data.get("last_msg") or ""),
                    "unread_count": _int(data.get("unread_count") or data.get("unread")),
                }
            return meta
        except sqlite3.DatabaseError:
            return {}
        finally:
            conn.close()

    def _build_session(
        self,
        username: str,
        contact: ContactInfo | None,
        meta: dict[str, Any],
    ) -> ChatSession:
        display = (contact.display_name if contact else "") or username
        return ChatSession(
            username=username,
            display_name=display,
            is_group=bool(contact.is_group) if contact else "@chatroom" in username,
            nick_name=contact.nick_name if contact else "",
            remark=contact.remark if contact else "",
            last_timestamp=_int(meta.get("last_timestamp")),
            last_summary=str(meta.get("last_summary") or ""),
            unread_count=_int(meta.get("unread_count")),
        )

    def _load_sender_map(self, conn: sqlite3.Connection) -> dict[int, str]:
        table = _pick_table(_table_names(conn), _SENDER_TABLES)
        if not table:
            return {}
        cols = _columns(conn, table)
        name_col = next((c for c in ("user_name", "username", "str_username") if c in cols), None)
        if not name_col:
            return {}
        try:
            rows = conn.execute(f'SELECT rowid, "{name_col}" FROM "{table}"').fetchall()
        except sqlite3.DatabaseError:
            return {}
        return {int(r[0]): str(r[1] or "") for r in rows}

    def _msg_table_for(self, shard: _Shard, session_id: str) -> str | None:
        target = msg_table_name(session_id)
        existing = _table_names(shard.conn)
        lowered = {name.lower(): name for name in existing}
        return lowered.get(target.lower())

    def _has_message_table(self, session_id: str) -> bool:
        for shard in self._shards:
            if self._msg_table_for(shard, session_id):
                return True
        return False

    def _iter_batches(
        self,
        session_id: str,
        criteria: MessageFilter,
        cursor: Cursor | None,
        batch_size: int,
    ) -> Iterator[list[ChatMessage]]:
        active: list[_Shard] = []
        for shard in self._shards:
            table = self._msg_table_for(shard, session_id)
            if not table:
                continue
            shard.table = table
            if not shard.sender_map:
                shard.sender_map = self._load_sender_map(shard.conn)
            active.append(shard)
        if not active:
            return

        # 每个分片一个流式迭代器：每次只把当前一批（batch_size 行）读进内存，
        # 而不是把整张 Msg_* 表 fetchall() 下来再归并。
        streams = [
            self._iter_shard(shard, session_id, cursor, batch_size) for shard in active
        ]
        heads: list[ChatMessage | None] = [next(stream, None) for stream in streams]
        heap: list[tuple[tuple[int, int, int], int, ChatMessage]] = []
        for index, head in enumerate(heads):
            if head is not None:
                heap.append((head.cursor.as_tuple(), index, head))
        heapq.heapify(heap)

        emitted: list[ChatMessage] = []
        while heap:
            _key, index, message = heapq.heappop(heap)
            nxt = next(streams[index], None)
            if nxt is not None:
                heapq.heappush(heap, (nxt.cursor.as_tuple(), index, nxt))
            if not self._matches(message, criteria):
                continue
            emitted.append(message)
            if len(emitted) >= batch_size:
                yield emitted
                emitted = []
        if emitted:
            yield emitted

    def _iter_shard(
        self,
        shard: _Shard,
        session_id: str,
        cursor: Cursor | None,
        batch_size: int,
    ) -> Iterator[ChatMessage]:
        cols = _columns(shard.conn, shard.table)
        if not cols:
            return
        select_cols = [
            c
            for c in (
                "local_id",
                "server_id",
                "local_type",
                "sort_seq",
                "real_sender_id",
                "create_time",
                "message_content",
                "compress_content",
                "origin_source",
                "source",
            )
            if c in cols
        ]
        if "local_id" not in select_cols and "create_time" not in select_cols:
            return

        order_parts = [c for c in ("sort_seq", "create_time", "local_id") if c in cols]
        where = ""
        params: list[Any] = []
        if cursor is not None and len(order_parts) == 3:
            where = " WHERE (sort_seq, create_time, local_id) > (?, ?, ?)"
            params = [int(cursor.sort_seq), int(cursor.create_time), int(cursor.local_id)]

        sql = f'SELECT {", ".join(select_cols)} FROM "{shard.table}"{where}'
        if order_parts:
            sql += f' ORDER BY {", ".join(order_parts)}'

        my_wxid = (self._account.wxid if self._account else "").strip()
        step = max(1, int(batch_size))
        try:
            result = shard.conn.execute(sql, params)
        except sqlite3.DatabaseError as exc:
            raise DbReadError(f"读取消息失败（{shard.path.name}）：{exc}") from exc
        try:
            while True:
                try:
                    rows = result.fetchmany(step)
                except sqlite3.DatabaseError as exc:
                    raise DbReadError(f"读取消息失败（{shard.path.name}）：{exc}") from exc
                if not rows:
                    break
                for row in rows:
                    yield self._build_message(shard, session_id, row, my_wxid)
        finally:
            try:
                result.close()
            except sqlite3.Error:
                pass

    def _build_message(
        self,
        shard: _Shard,
        session_id: str,
        row: Any,
        my_wxid: str,
    ) -> ChatMessage:
        data = dict(row)
        local_type = _int(data.get("local_type"))
        payload = data.get("message_content")
        if payload in (None, ""):
            payload = data.get("compress_content")
        # 单条文本/XML 必须有上限：一条被写坏的超大 payload 会直接撑爆解析器。
        if isinstance(payload, (bytes, bytearray)) and len(payload) > _MAX_TEXT_BYTES:
            payload = b""
        elif isinstance(payload, str) and len(payload.encode("utf-8", "ignore")) > _MAX_TEXT_BYTES:
            payload = ""
        parsed = self._parser.parse(local_type, payload)
        # 解压后的正文同样要受 _MAX_TEXT_BYTES 约束（压缩比很高时上面的预检拦不住）
        if parsed is not None and parsed.content and len(parsed.content.encode("utf-8", "ignore")) > _MAX_TEXT_BYTES:
            clipped = parsed.content.encode("utf-8", "ignore")[:_MAX_TEXT_BYTES]
            parsed = replace(parsed, content=clipped.decode("utf-8", "ignore"))
        sender_wxid = shard.sender_map.get(_int(data.get("real_sender_id")), "")
        if not sender_wxid:
            sender_wxid = str(parsed.metadata.get("group_sender") or "")
        my_ids = _wxid_candidates(my_wxid)
        is_send = bool(my_ids) and sender_wxid in my_ids
        if local_type in SYSTEM_LOCAL_TYPES:
            is_send = False
        contact = self._contacts.get(sender_wxid or session_id)
        sender_name = (contact.display_name if contact else "") or sender_wxid or "我"
        if is_send and self._account is not None:
            sender_name = self._account.nickname or "我"

        attachment: AttachmentMeta | None = parsed.attachment
        return ChatMessage.create(
            local_id=_int(data.get("local_id")),
            sort_seq=_int(data.get("sort_seq")),
            create_time=_int(data.get("create_time")),
            session_id=session_id,
            local_type=local_type,
            category=_canonical_category(parsed.category),  # type: ignore[arg-type]
            sender_wxid=sender_wxid,
            sender_name=sender_name,
            is_send=is_send,
            content=parsed.content,
            account_wxid=my_wxid,
            raw_xml="",
            quoted_sender=parsed.quoted_sender,
            quoted_content=parsed.quoted_content,
            attachment=attachment,
            source_db=shard.path.name,
            server_id=_int(data.get("server_id")),
        )

    @staticmethod
    def _matches(message: ChatMessage, criteria: MessageFilter) -> bool:
        if criteria.exclude_system and message.category == "system":
            return False
        if criteria.start_time is not None and message.create_time < int(criteria.start_time):
            return False
        if criteria.end_time is not None and message.create_time > int(criteria.end_time):
            return False
        if criteria.after_cursor is not None and message.cursor <= criteria.after_cursor:
            return False
        if criteria.after_sort_seq is not None and int(message.sort_seq) <= int(criteria.after_sort_seq):
            return False
        if criteria.after_create_time is not None and int(message.create_time) < int(criteria.after_create_time):
            return False

        if criteria.sender_mode == "only_me" and not message.is_send:
            return False
        if criteria.sender_mode == "only_others" and message.is_send:
            return False
        if criteria.sender_keyword:
            needle = criteria.sender_keyword.lower()
            haystack = f"{message.sender_name} {message.sender_wxid}".lower()
            if needle not in haystack:
                return False

        text = (message.content or "").lower()
        for keyword in criteria.include_keywords:
            if keyword.lower() not in text:
                return False
        for keyword in criteria.exclude_keywords:
            if keyword and keyword.lower() in text:
                return False

        if criteria.categories and message.category not in criteria.categories:
            return False

        attachment = message.attachment
        if criteria.file_extensions:
            ext = (attachment.file_ext if attachment else "").lower()
            if not ext:
                return False
            if ext not in criteria.file_extensions:
                return False
        if criteria.min_file_size_bytes is not None:
            size = attachment.file_size if attachment else 0
            if int(size) < int(criteria.min_file_size_bytes):
                return False
        if criteria.max_file_size_bytes is not None:
            size = attachment.file_size if attachment else 0
            if int(size) > int(criteria.max_file_size_bytes):
                return False
        return True


__all__ = ["DbReadError", "SessionFilter", "WeChatDbReader", "msg_table_name"]

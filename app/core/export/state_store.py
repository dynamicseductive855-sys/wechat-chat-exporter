"""Local state store for export cursors, tasks and attachment dedup (PROJECT.md §4.1).

The store is the only place allowed to *write* SQLite during an export; it never touches
the WeChat data directory.  Secrets are persisted verbatim only when the caller supplies a
new plaintext value — masked placeholders and empty strings preserve the stored secret.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from app.core.wechat.models import (
    SECRET_CONFIG_FIELDS,
    AppConfig,
    Cursor,
    ErrorCode,
    ExporterError,
    ExportTaskResult,
    is_masked_placeholder,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS export_cursors (
    profile_id TEXT NOT NULL,
    account_wxid TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL,
    sort_seq INTEGER NOT NULL DEFAULT 0,
    create_time INTEGER NOT NULL DEFAULT 0,
    local_id INTEGER NOT NULL DEFAULT 0,
    total_exported INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, account_wxid, session_id)
);
CREATE TABLE IF NOT EXISTS exported_attachments (
    profile_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, sha256)
);
CREATE TABLE IF NOT EXISTS export_tasks (
    task_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    payload TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS internal_kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

#: Secret config fields — 唯一来源是 models.SECRET_CONFIG_FIELDS，
#: 这里另抄一份的代价是「新增了 image_xor_key 而状态库里还在原样落盘」。
_SECRET_FIELDS = tuple(sorted(SECRET_CONFIG_FIELDS))


class StateStoreError(ExporterError):
    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.INTERNAL_ERROR, message)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class ExportStateStore:
    """Thread-safe SQLite state store (WAL) for one exporter installation."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    # -- lifecycle ------------------------------------------------------------

    def initialize(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=15.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            conn.commit()
            self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def __enter__(self) -> "ExportStateStore":
        self.initialize()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.initialize()
        assert self._conn is not None
        return self._conn

    # -- internal secrets -----------------------------------------------------

    def get_or_create_pii_salt(self) -> bytes:
        """本机安装级的 PII HMAC 密钥（首次自动生成，之后保持不变）。

        为什么要落盘而不是每次进程随机：脱敏标签要跨多次导出、跨多次启动保持稳定，
        否则同一个联系人今天叫 `[PHONE_ab12…]`、明天叫 `[PHONE_cd34…]`，历史导出
        就对不上了。

        为什么必须带盐（HMAC）而不是裸 SHA-256：11 位手机号的候选空间只有约
        10^10，裸哈希用彩虹表/暴力枚举几秒就能反查出号码；加了本机随机盐之后
        攻击者还得多拿到这本状态库。

        **绝不进 `AppConfig`**：它不参与 `to_dict()`、不出现在任何 API 响应与日志里，
        只存这张内部 KV 表。
        """
        with self._lock:
            conn = self.conn
            row = conn.execute(
                "SELECT value FROM internal_kv WHERE key='pii_hmac_salt'"
            ).fetchone()
            if row:
                try:
                    salt = bytes.fromhex(str(row["value"]))
                except ValueError:
                    salt = b""
                if len(salt) >= 32:
                    return salt
            new_salt = secrets.token_bytes(32)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR IGNORE INTO internal_kv(key, value, updated_at) "
                    "VALUES('pii_hmac_salt', ?, ?)",
                    (new_salt.hex(), _now()),
                )
                row2 = conn.execute(
                    "SELECT value FROM internal_kv WHERE key='pii_hmac_salt'"
                ).fetchone()
                stored = bytes.fromhex(str(row2["value"])) if row2 else b""
                if len(stored) < 32:
                    conn.execute(
                        "UPDATE internal_kv SET value=?, updated_at=? WHERE key='pii_hmac_salt'",
                        (new_salt.hex(), _now()),
                    )
                    stored = new_salt
                conn.commit()
                return stored
            except (sqlite3.DatabaseError, ValueError) as exc:
                conn.rollback()
                raise StateStoreError(f"初始化脱敏盐失败：{exc}") from exc

    # -- config ---------------------------------------------------------------

    def get_config(self) -> AppConfig:
        with self._lock:
            row = self.conn.execute("SELECT value FROM config WHERE key='app'").fetchone()
            if not row:
                return AppConfig()
            try:
                data = json.loads(row["value"])
            except (TypeError, json.JSONDecodeError):
                return AppConfig()
            valid = {f for f in asdict(AppConfig())}
            return AppConfig(**{k: v for k, v in data.items() if k in valid})

    def update_config(self, patch: AppConfig | dict[str, Any]) -> AppConfig:
        """Merge a patch, preserving existing secrets when the patch carries no new value."""
        incoming = asdict(patch) if isinstance(patch, AppConfig) else dict(patch or {})
        with self._lock:
            current = asdict(self.get_config())
            merged = dict(current)
            for key, value in incoming.items():
                if key not in current:
                    continue
                if key in _SECRET_FIELDS:
                    text = "" if value is None else str(value)
                    if not text.strip() or is_masked_placeholder(text):
                        continue  # keep the stored secret
                    merged[key] = text
                    continue
                merged[key] = value
            # `clear_secrets` 支持 True（清全部）或字段名列表（精确清除）
            requested = incoming.pop("clear_secrets", None)
            if requested:
                if requested is True:
                    targets = list(_SECRET_FIELDS)
                else:
                    wanted = {str(name) for name in requested}
                    targets = [key for key in _SECRET_FIELDS if key in wanted]
                for key in targets:
                    merged[key] = ""
            payload = json.dumps(merged, ensure_ascii=False)
            self.conn.execute(
                "INSERT INTO config(key, value) VALUES('app', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (payload,),
            )
            self.conn.commit()
            return AppConfig(**{k: v for k, v in merged.items() if k in current})

    # -- cursors --------------------------------------------------------------

    def get_cursor(
        self,
        profile_id: str,
        account_wxid: str,
        session_id: str,
    ) -> Cursor | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT sort_seq, create_time, local_id FROM export_cursors "
                "WHERE profile_id=? AND account_wxid=? AND session_id=?",
                (profile_id, account_wxid, session_id),
            ).fetchone()
            if not row:
                return None
            return Cursor(
                sort_seq=int(row["sort_seq"]),
                create_time=int(row["create_time"]),
                local_id=int(row["local_id"]),
            )

    def commit_session_cursor(
        self,
        profile_id: str,
        account_wxid: str,
        session_id: str,
        cursor: Cursor,
        export_id: str = "",
        messages_exported: int = 0,
    ) -> None:
        """Atomically record a finished session and advance its cursor.

        Callers must only invoke this after every artifact for the session has been
        written (and the push, if enabled, has succeeded) — see PROJECT.md §4.1.
        """
        with self._lock:
            conn = self.conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO export_cursors"
                    "(profile_id, account_wxid, session_id, sort_seq, create_time, local_id,"
                    " total_exported, updated_at) VALUES(?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(profile_id, account_wxid, session_id) DO UPDATE SET "
                    "sort_seq=excluded.sort_seq, create_time=excluded.create_time, "
                    "local_id=excluded.local_id, "
                    "total_exported=export_cursors.total_exported + excluded.total_exported, "
                    "updated_at=excluded.updated_at "
                    # 游标只许前进：一个慢任务（或重放的旧任务）带着更小的三元组回来时
                    # 必须被丢弃，否则会让下一轮把已经导过的消息再导一遍。
                    "WHERE (excluded.sort_seq, excluded.create_time, excluded.local_id) >= "
                    "(export_cursors.sort_seq, export_cursors.create_time, export_cursors.local_id)",
                    (
                        profile_id,
                        account_wxid,
                        session_id,
                        int(cursor.sort_seq),
                        int(cursor.create_time),
                        int(cursor.local_id),
                        int(messages_exported),
                        _now(),
                    ),
                )
                conn.commit()
            except sqlite3.DatabaseError as exc:
                conn.rollback()
                raise StateStoreError(f"写入导出游标失败：{exc}") from exc

    def list_cursors(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM export_cursors ORDER BY updated_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    # -- attachments ----------------------------------------------------------

    def claim_attachment(
        self,
        profile_id: str,
        sha256: str,
        rel_path: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Claim a content hash. Returns True when this hash was new (not a duplicate)."""
        digest = (sha256 or "").strip().lower()
        if not digest:
            return True
        with self._lock:
            conn = self.conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "INSERT OR IGNORE INTO exported_attachments"
                    "(profile_id, sha256, rel_path, metadata, created_at) VALUES(?,?,?,?,?)",
                    (
                        profile_id,
                        digest,
                        str(rel_path),
                        json.dumps(metadata or {}, ensure_ascii=False),
                        _now(),
                    ),
                )
                inserted = cur.rowcount == 1
                conn.commit()
                return inserted
            except sqlite3.DatabaseError as exc:
                conn.rollback()
                raise StateStoreError(f"记录附件去重失败：{exc}") from exc

    def get_attachment(self, profile_id: str, sha256: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM exported_attachments WHERE profile_id=? AND sha256=?",
                (profile_id, (sha256 or "").lower()),
            ).fetchone()
            if not row:
                return None
            data = dict(row)
            try:
                data["metadata"] = json.loads(data.get("metadata") or "{}")
            except json.JSONDecodeError:
                data["metadata"] = {}
            return data

    # -- tasks ----------------------------------------------------------------

    def record_task(self, result: ExportTaskResult) -> None:
        payload = json.dumps(result.to_dict(), ensure_ascii=False)
        with self._lock:
            self.conn.execute(
                "INSERT INTO export_tasks(task_id, status, payload, updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(task_id) DO UPDATE SET status=excluded.status, "
                "payload=excluded.payload, updated_at=excluded.updated_at",
                (result.task_id, result.status, payload, _now()),
            )
            self.conn.commit()

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT payload FROM export_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if not row:
                return None
            try:
                return json.loads(row["payload"])
            except json.JSONDecodeError:
                return None

    def cancel_task(self, task_id: str) -> bool:
        with self._lock:
            cur = self.conn.execute(
                "UPDATE export_tasks SET status='cancelled', updated_at=? WHERE task_id=?",
                (_now(), task_id),
            )
            self.conn.commit()
            return cur.rowcount > 0

    def is_cancelled(self, task_id: str) -> bool:
        with self._lock:
            row = self.conn.execute(
                "SELECT status FROM export_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            return bool(row and row["status"] == "cancelled")


#: PROJECT.md §4.1 refers to the store as both ``ExportStateStore`` and ``StateStore``.
StateStore = ExportStateStore

__all__ = ["ExportStateStore", "StateStore", "StateStoreError"]

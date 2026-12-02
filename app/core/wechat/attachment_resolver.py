"""Attachment location & voice decoding for WeChat 4.x (PROJECT.md §3.3).

The resolver intentionally never raises while resolving a single attachment: a missing
file must downgrade to ``status="missing"`` so one photo cannot abort a whole export.
All lookups are read-only and confined to the account directory.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import tempfile
import wave
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable

from app.core.wechat.models import AttachmentMeta, ChatMessage, ErrorCode, ExporterError

MAX_DECODED_BYTES = 32 * 1024 * 1024
MAX_VOICE_BYTES = 8 * 1024 * 1024
MAX_SCAN_FILES = 20_000
MAX_SCAN_DEPTH = 6
_MEDIA_SUBDIRS = ("file", "attach", "image", "video")
_HARDLINK_TABLES = (
    "file_hardlink_info_v4",
    "file_hardlink_info_v3",
    "file_hardlink_info",
    "image_hardlink_info_v4",
    "image_hardlink_info_v3",
    "video_hardlink_info_v4",
    "video_hardlink_info_v3",
)
_VOICE_TABLES = ("VoiceMedia", "VoiceInfo", "Media", "voice_media")


class AttachmentError(ExporterError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(ErrorCode.ATTACHMENT_MISSING, message, details=details)


def _connect_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(conn: sqlite3.Connection, table: str) -> dict[str, str]:
    try:
        rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    except sqlite3.DatabaseError:
        return {}
    return {str(r[1]).lower(): str(r[1]) for r in rows}


def _pick(table_names: set[str], candidates: Iterable[str]) -> str | None:
    lowered = {t.lower(): t for t in table_names}
    for candidate in candidates:
        hit = lowered.get(candidate.lower())
        if hit:
            return hit
    return None


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


class AttachmentResolver:
    """Resolve attachment metadata to real files inside an account directory."""

    def __init__(self, account_dir: Path | str | None = None, db_dir: Path | str | None = None) -> None:
        self.account_dir = Path(account_dir) if account_dir else None
        self.db_dir = Path(db_dir) if db_dir else None
        self._by_md5: dict[str, Path] = {}
        self._by_name: dict[str, list[Path]] = {}
        self._scanned = False

    # -- indexing -------------------------------------------------------------

    def build_index(self, account_dir: Path | str | None = None, db_dir: Path | str | None = None) -> dict[str, int]:
        if account_dir is not None:
            self.account_dir = Path(account_dir)
        if db_dir is not None:
            self.db_dir = Path(db_dir)
        self._by_md5.clear()
        self._by_name.clear()
        hardlink_count = self._load_hardlink()
        self._scan_media(self.account_dir)
        return {"hardlink": hardlink_count, "by_md5": len(self._by_md5), "by_name": len(self._by_name)}

    def _load_hardlink(self) -> int:
        candidates: list[Path] = []
        if self.db_dir:
            candidates.extend([
                self.db_dir / "hardlink.db",
                self.db_dir / "hardlink" / "hardlink.db",
                self.db_dir / "db_storage" / "hardlink" / "hardlink.db",
            ])
        if self.account_dir:
            candidates.extend([
                self.account_dir / "db_storage" / "hardlink" / "hardlink.db",
                self.account_dir / "db_storage" / "hardlink.db",
                self.account_dir / "hardlink.db",
            ])
        db_path = next((p for p in candidates if p.is_file()), None)
        if db_path is None:
            return 0

        try:
            conn = _connect_readonly(db_path)
        except sqlite3.DatabaseError:
            return 0
        try:
            existing = _tables(conn)
            tables = _pick_all(existing, _HARDLINK_TABLES)
            if not tables:
                return 0

            dir_map: dict[int, str] = {}
            dir_table = _pick(existing, ("dir2id", "Dir2Id"))
            if dir_table:
                dcols = _columns(conn, dir_table)
                text_col = next((dcols[k] for k in dcols if k not in {"id", "rowid"}), None)
                if text_col:
                    try:
                        for row in conn.execute(f'SELECT rowid, "{text_col}" FROM "{dir_table}"'):
                            dir_map[int(row[0])] = str(row[1] or "")
                    except sqlite3.DatabaseError:
                        dir_map = {}

            count = 0
            for table in tables:
                cols = _columns(conn, table)
                md5_col = cols.get("md5")
                name_col = cols.get("file_name") or cols.get("filename")
                dir_col = cols.get("dir_id") or cols.get("dirid") or cols.get("dir1")
                dir2_col = cols.get("dir2")
                size_col = cols.get("file_size") or cols.get("size")
                if not md5_col:
                    continue
                select = [c for c in (md5_col, name_col, dir_col, dir2_col, size_col) if c]
                cols_sql = ", ".join('"' + c + '"' for c in select)
                rows = conn.execute(f'SELECT {cols_sql} FROM "{table}"').fetchall()
                kind_hint = "file" if "file" in table.lower() else ("video" if "video" in table.lower() else "image")
                for row in rows:
                    data = {k.lower(): v for k, v in dict(row).items()}
                    md5 = str(data.get("md5") or "").strip().lower()
                    if not md5:
                        continue
                    name = str(data.get("file_name") or data.get("filename") or "").strip()
                    if not name or not self.account_dir:
                        continue
                    d1_raw = data.get("dir_id") if data.get("dir_id") is not None else (
                        data.get("dirid") if data.get("dirid") is not None else data.get("dir1")
                    )
                    d2_raw = data.get("dir2")
                    d1 = dir_map.get(int(d1_raw), "") if d1_raw is not None else ""
                    d2 = dir_map.get(int(d2_raw), "") if d2_raw is not None else ""
                    rel_candidates: list[Path] = []
                    if kind_hint == "image":
                        # 微信 4.x 图片实测路径：msg/attach/<chat_md5>/<YYYY-MM>/Img/<file_name>
                        if d1 and d2:
                            rel_candidates.append(self.account_dir / "msg" / "attach" / d1 / d2 / "Img" / name)
                            rel_candidates.append(self.account_dir / "msg" / "attach" / d1 / d2 / name)
                            rel_candidates.append(self.account_dir / d1 / d2 / name)
                        if d1:
                            rel_candidates.append(self.account_dir / d1 / name)
                    else:
                        # 微信 4.x 文件/视频实测路径：msg/file/<YYYY-MM>/<file_name>、msg/video/<YYYY-MM>/<file_name>
                        if d1:
                            rel_candidates.append(self.account_dir / "msg" / kind_hint / d1 / name)
                            rel_candidates.append(self.account_dir / d1 / name)
                        if d1 and d2:
                            rel_candidates.append(self.account_dir / "msg" / "attach" / d1 / d2 / name)
                            rel_candidates.append(self.account_dir / d1 / d2 / name)
                        if d2:
                            rel_candidates.append(self.account_dir / "msg" / kind_hint / d2 / name)
                    for candidate in rel_candidates:
                        if candidate.is_file() and _is_within(candidate, self.account_dir):
                            existing = self._by_md5.get(md5)
                            # 同一 md5 往往同时有 _t.dat（缩略图）和原图 .dat / _h.dat：优先保留原图
                            if existing is None or (existing.name.lower().endswith("_t.dat") and not name.lower().endswith("_t.dat")):
                                self._by_md5[md5] = candidate
                            self._by_name.setdefault(name.lower(), []).append(candidate)
                            count += 1
                            break
            return count
        except sqlite3.DatabaseError:
            return 0
        finally:
            conn.close()

    def _scan_media(self, account_dir: Path | None) -> None:
        if not account_dir or not account_dir.is_dir():
            return
        root = account_dir / "msg"
        if not root.is_dir() or root.is_symlink():
            return
        seen = 0
        for sub in _MEDIA_SUBDIRS:
            base = root / sub
            # os.walk 的 followlinks=False 只保证不"顺着"链接走，起点自己是链接时
            # 它照样会遍历过去，所以起点必须先判一次。
            if not base.is_dir() or base.is_symlink():
                continue
            if not _is_within(base, account_dir):
                continue
            for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
                depth = len(Path(dirpath).relative_to(base).parts)
                if depth >= MAX_SCAN_DEPTH:
                    dirnames[:] = []
                dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
                for name in filenames:
                    seen += 1
                    if seen > MAX_SCAN_FILES:
                        return
                    path = Path(dirpath) / name
                    if path.is_symlink() or not _is_within(path, account_dir):
                        continue
                    self._by_name.setdefault(name.lower(), []).append(path)
                    stem = name.split(".")[0].lower()
                    if len(stem) == 32 and all(c in "0123456789abcdef" for c in stem):
                        self._by_md5.setdefault(stem, path)

    # -- resolution -----------------------------------------------------------

    def resolve(self, message: ChatMessage, account_dir: Path | str | None = None) -> AttachmentMeta:
        if account_dir is not None:
            self.account_dir = Path(account_dir)
        meta = message.attachment
        if meta is None:
            return AttachmentMeta(kind="file", status="missing", file_name="")
        if not self._scanned:
            self.build_index()
            self._scanned = True

        found = self._find(meta)
        if found is None:
            return replace(meta, status="missing")
        size = 0
        try:
            size = found.stat().st_size
        except OSError:
            size = 0
        ext = found.suffix.lower() or meta.file_ext
        return replace(
            meta,
            file_name=meta.file_name or found.name,
            file_ext=ext,
            file_size=size or meta.file_size,
            local_source_path=str(found),
            status="resolved",
        )

    def resolve_many(
        self,
        messages: Iterable[ChatMessage],
        account_dir: Path | str | None = None,
    ) -> list[AttachmentMeta]:
        return [self.resolve(m, account_dir) for m in messages]

    def _find(self, meta: AttachmentMeta) -> Path | None:
        md5 = (meta.md5 or "").strip().lower()
        if md5:
            hit = self._by_md5.get(md5)
            if hit and hit.is_file():
                return hit
        name = (meta.file_name or "").strip().lower()
        if name:
            for candidate in self._by_name.get(name, []):
                if candidate.is_file():
                    return candidate
        if md5:
            for key, paths in self._by_name.items():
                if key.startswith(md5):
                    for candidate in paths:
                        if candidate.is_file():
                            return candidate
        return None

    # -- voice ----------------------------------------------------------------

    def extract_voice_to_wav(self, message: ChatMessage, output_wav: Path | str) -> Path | None:
        """Decode a SILK voice message into a real WAV file (bounded output size)."""
        output = Path(output_wav)
        silk_bytes = self._read_voice_bytes(message)
        if not silk_bytes:
            return None
        decoder = self._decoder_path()
        if decoder is None:
            return None

        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="wxvoice_") as tmp:
            silk_path = Path(tmp) / "voice.silk"
            pcm_path = Path(tmp) / "voice.pcm"
            silk_path.write_bytes(silk_bytes)
            if not self._run_decoder(decoder, silk_path, pcm_path):
                return None
            if not pcm_path.is_file():
                return None
            if pcm_path.stat().st_size > MAX_DECODED_BYTES:
                return None
            pcm = pcm_path.read_bytes()
            if not pcm or len(pcm) > MAX_DECODED_BYTES:
                return None
            tmp_wav = output.with_suffix(".wav.tmp")
            try:
                with open(tmp_wav, "wb") as raw_fp:
                    with wave.open(raw_fp, "wb") as handle:
                        handle.setnchannels(1)
                        handle.setsampwidth(2)
                        handle.setframerate(24000)
                        handle.writeframes(pcm)
                    raw_fp.flush()
                    os.fsync(raw_fp.fileno())
                os.replace(tmp_wav, output)
            finally:
                tmp_wav.unlink(missing_ok=True)
        return output

    def _decoder_path(self) -> Path | None:
        try:
            from app.core.native.loader import resolve_binary

            resolved = resolve_binary("silk_v3_decoder.exe")
            return Path(resolved) if resolved else None
        except Exception:
            return None

    @staticmethod
    def _run_decoder(decoder: Path, silk_path: Path, pcm_path: Path) -> bool:
        variants = (
            [str(decoder), str(silk_path), str(pcm_path)],
            [str(decoder), "-i", str(silk_path), "-o", str(pcm_path)],
        )
        for argv in variants:
            try:
                proc = subprocess.run(argv, capture_output=True, timeout=30, check=False)
            except (OSError, subprocess.SubprocessError):
                continue
            if proc.returncode == 0 and pcm_path.is_file():
                return True
        return False

    def _read_voice_bytes(self, message: ChatMessage) -> bytes:
        if not self.db_dir or not self.db_dir.is_dir():
            return b""
        media_dbs: list[Path] = []
        for search_dir in (self.db_dir, self.db_dir / "message", self.db_dir / "db_storage" / "message"):
            if search_dir.is_dir():
                media_dbs.extend(sorted(search_dir.glob("media_*.db")))
        for media_db in media_dbs:
            try:
                conn = _connect_readonly(media_db)
            except sqlite3.DatabaseError:
                continue
            try:
                for table in _pick_all(_tables(conn), _VOICE_TABLES):
                    blob = self._query_voice_table(conn, table, message)
                    if blob:
                        return blob
            except sqlite3.DatabaseError:
                continue
            finally:
                conn.close()
        return b""

    @staticmethod
    def _query_voice_table(conn: sqlite3.Connection, table: str, message: ChatMessage) -> bytes:
        cols = _columns(conn, table)
        if not cols:
            return b""
        blob_col = next((cols[k] for k in cols if k in {"silk_data", "voice_data", "data", "content", "blob"}), None)
        if not blob_col:
            return b""
        row = None
        svr_col = cols.get("svr_id") or cols.get("server_id")
        if svr_col and int(message.server_id or 0) > 0:
            row = conn.execute(
                f'SELECT "{blob_col}" FROM "{table}" WHERE "{svr_col}" = ?'
                f' AND length("{blob_col}") <= ? LIMIT 1',
                (int(message.server_id), MAX_VOICE_BYTES),
            ).fetchone()
        if row is None:
            key_col = next(
                (cols[k] for k in cols if k in {"local_id", "msg_id", "message_id"}),
                None,
            )
            time_col = cols.get("create_time")
            if key_col and time_col and int(message.create_time or 0) > 0:
                row = conn.execute(
                    f'SELECT "{blob_col}" FROM "{table}" WHERE "{key_col}" = ? AND "{time_col}" = ?'
                    f' AND length("{blob_col}") <= ? LIMIT 1',
                    (int(message.local_id), int(message.create_time), MAX_VOICE_BYTES),
                ).fetchone()
            if row is None and key_col:
                row = conn.execute(
                    f'SELECT "{blob_col}" FROM "{table}" WHERE "{key_col}" = ?'
                    f' AND length("{blob_col}") <= ? LIMIT 1',
                    (int(message.local_id), MAX_VOICE_BYTES),
                ).fetchone()
            elif row is None and not key_col:
                row = conn.execute(
                    f'SELECT "{blob_col}" FROM "{table}"'
                    f' WHERE length("{blob_col}") <= ? LIMIT 1',
                    (MAX_VOICE_BYTES,),
                ).fetchone()
        if not row or row[0] is None:
            return b""
        data = row[0]
        if isinstance(data, (bytes, bytearray, memoryview)):
            return bytes(data)
        return b""


def _pick_all(tables: set[str], candidates: Iterable[str]) -> list[str]:
    lowered = {t.lower(): t for t in tables}
    return [lowered[c.lower()] for c in candidates if c.lower() in lowered]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


__all__ = ["AttachmentResolver", "sha256_file", "MAX_DECODED_BYTES"]

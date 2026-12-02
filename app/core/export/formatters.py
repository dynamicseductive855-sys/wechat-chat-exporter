"""Export formatters with atomic writes (PROJECT.md §4.3).

Every formatter writes to a sibling temporary file, fsyncs it, then ``os.replace``-s it
into place, so a crash can never leave a half-written export that the next incremental
run would treat as complete.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from app.core.wechat.models import (
    ChatMessage,
    ChatSession,
    ErrorCode,
    ExportArtifact,
    ExporterError,
    StylePair,
)

CSV_COLUMNS = [
    "contact_id",
    "sender_id",
    "sender_name",
    "role",
    "from_me",
    "content",
    "created_at",
    "is_group",
    "msg_type",
    "external_message_id",
]

#: Characters that make Excel interpret a cell as a formula.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class FormatterError(ExporterError):
    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.VALIDATION_ERROR, message)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def atomic_write_bytes(path: Path | str, data: bytes) -> tuple[str, int]:
    """Write ``data`` to ``path`` atomically; return ``(sha256, bytes_written)``.

    The temporary file name is unique (``mkstemp`` + ``O_EXCL``) so two concurrent
    exports targeting the same path can never clobber each other's temp file.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    handle = tempfile.NamedTemporaryFile(
        mode="wb",
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".part",
        delete=False,
    )
    tmp = Path(handle.name)
    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return digest, len(data)


def escape_excel_cell(value: Any) -> Any:
    """Neutralise spreadsheet formula injection (``=cmd|...``)."""
    if value is None:
        return ""
    if isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text


def escape_markdown(text: str) -> str:
    """Escape text so Markdown renderers cannot execute raw HTML from chat content."""
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    raw = raw.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return raw


@dataclass
class ExportContext:
    """Extra data a formatter may need (style pairs, attachment root, ...)."""

    pairs: list[StylePair] | None = None
    export_root: str = ""
    persona_guide: str = ""

    @classmethod
    def from_mapping(cls, value: Any) -> "ExportContext":
        if isinstance(value, cls):
            return value
        if isinstance(value, dict):
            return cls(
                pairs=value.get("pairs"),
                export_root=str(value.get("export_root") or ""),
                persona_guide=str(value.get("persona_guide") or ""),
            )
        return cls()


class ExporterFormatter:
    """Base class: subclasses only implement :meth:`render`."""

    fmt: str = "base"

    def export(
        self,
        session: ChatSession,
        messages: Sequence[ChatMessage],
        output_path: Path | str,
        context: Any = None,
    ) -> ExportArtifact:
        ctx = ExportContext.from_mapping(context)
        payload = self.render(session, messages, ctx)
        digest, written = atomic_write_bytes(output_path, payload)
        return ExportArtifact(
            path=str(output_path),
            format=self.fmt,
            record_count=len(messages),
            sha256=digest,
            bytes_written=written,
        )

    def render(self, session: ChatSession, messages: Sequence[ChatMessage], ctx: ExportContext) -> bytes:
        raise NotImplementedError


class WeChatAiCsJsonExporter(ExporterFormatter):
    """Single-session JSON that the ``wechat-ai-cs`` importer accepts verbatim (§5.1)."""

    fmt = "ai_cs_json"

    def render(self, session: ChatSession, messages: Sequence[ChatMessage], ctx: ExportContext) -> bytes:
        payload = {
            "contact_id": session.username,
            "nickname": session.display_name,
            "is_group": bool(session.is_group),
            "exported_at": _now_iso(),
            "messages": [m.to_export_dict(is_group=session.is_group) for m in messages],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


class CsvExporter(ExporterFormatter):
    fmt = "csv"

    def render(self, session: ChatSession, messages: Sequence[ChatMessage], ctx: ExportContext) -> bytes:
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(CSV_COLUMNS)
        for message in messages:
            row = message.to_export_dict(is_group=session.is_group)
            # Every string cell here originates from the WeChat database (contact ids,
            # display names, sender ids...), so all of them need the same formula guard —
            # a CSV is routinely opened in Excel and `=cmd|...` in a nickname is enough.
            writer.writerow(
                [
                    escape_excel_cell(row["contact_id"]),
                    escape_excel_cell(row["sender_id"]),
                    escape_excel_cell(row["sender_name"]),
                    escape_excel_cell(row["role"]),
                    "true" if row["from_me"] else "false",
                    escape_excel_cell(row["content"]),
                    escape_excel_cell(row["created_at"]),
                    "true" if row["is_group"] else "false",
                    escape_excel_cell(row["msg_type"]),
                    escape_excel_cell(row["external_message_id"]),
                ]
            )
        # UTF-8-SIG keeps Excel from mangling Chinese; downstream importer also accepts it.
        return ("\ufeff" + buffer.getvalue()).encode("utf-8")


class StylePairsJsonlExporter(ExporterFormatter):
    fmt = "style_jsonl"

    def render(self, session: ChatSession, messages: Sequence[ChatMessage], ctx: ExportContext) -> bytes:
        pairs = ctx.pairs or []
        lines: list[str] = []
        for pair in pairs:
            lines.append(
                json.dumps(
                    {
                        "question": pair.question,
                        "answer": pair.answer,
                        "session_name": pair.session_name or session.display_name,
                        "contact_id": pair.contact_id or session.username,
                        "timestamp": pair.timestamp,
                        "is_group": bool(pair.is_group),
                        "context_prev": pair.context_prev,
                    },
                    ensure_ascii=False,
                )
            )
        body = "\n".join(lines)
        if body:
            body += "\n"
        return body.encode("utf-8")


class MarkdownExporter(ExporterFormatter):
    fmt = "markdown"

    def render(self, session: ChatSession, messages: Sequence[ChatMessage], ctx: ExportContext) -> bytes:
        title = session.remark or session.display_name or session.username
        lines = [
            f"# {escape_markdown(title)}",
            "",
            f"- 会话 ID：`{session.username}`",
            f"- 类型：{'群聊' if session.is_group else '单聊'}",
            f"- 消息数：{len(messages)}",
            f"- 导出时间：{_now_iso()}",
            "",
            "---",
            "",
        ]
        for message in messages:
            who = "我" if message.is_send else (message.sender_name or message.sender_wxid or "对方")
            when = message.created_at_iso
            body = escape_markdown(message.content)
            if message.attachment is not None and message.attachment.archived_rel_path:
                rel = message.attachment.archived_rel_path
                safe_rel = rel.replace("(", "%28").replace(")", "%29").replace(" ", "%20")
                body = f"{body}\n\n[附件：{escape_markdown(message.attachment.file_name)}](<{safe_rel}>)"
            lines.append(f"**{escape_markdown(who)}** · {when}")
            lines.append("")
            lines.append(body or "_（空）_")
            lines.append("")
        if ctx.persona_guide:
            # 话术样例里是原始聊天文本：先做 HTML/Markdown 转义，再塞进更长的代码围栏，
            # 否则一句 "```" 就能把整篇 Markdown 的结构搞乱（甚至注入 HTML）。
            guide = escape_markdown(ctx.persona_guide).replace("```", "'''")
            lines.extend(["---", "", "``````text", guide.rstrip(), "``````", ""])
        return "\n".join(lines).encode("utf-8")


class ExcelExporter(ExporterFormatter):
    fmt = "excel"

    def render(self, session: ChatSession, messages: Sequence[ChatMessage], ctx: ExportContext) -> bytes:
        try:
            from openpyxl import Workbook
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise FormatterError("缺少 openpyxl 依赖，无法导出 Excel") from exc

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "聊天记录"
        sheet.append(
            [
                "时间",
                "发送人",
                "角色",
                "类型",
                "内容",
                "附件",
                "外部消息ID",
            ]
        )
        for message in messages:
            row = message.to_export_dict(is_group=session.is_group)
            sheet.append(
                [
                    escape_excel_cell(row["created_at"]),
                    escape_excel_cell(row["sender_name"]),
                    escape_excel_cell(row["role"]),
                    escape_excel_cell(row["msg_type"]),
                    escape_excel_cell(row["content"]),
                    escape_excel_cell(message.attachment.file_name if message.attachment else ""),
                    escape_excel_cell(row["external_message_id"]),
                ]
            )

        pairs_sheet = workbook.create_sheet("话术对")
        pairs_sheet.append(["客户问题", "我的回复", "时间", "群聊", "会话"])
        for pair in ctx.pairs or []:
            pairs_sheet.append(
                [
                    escape_excel_cell(pair.question),
                    escape_excel_cell(pair.answer),
                    escape_excel_cell(pair.timestamp),
                    escape_excel_cell("是" if pair.is_group else "否"),
                    escape_excel_cell(pair.session_name or session.display_name),
                ]
            )

        for column, width in (("A", 22), ("B", 18), ("C", 10), ("D", 10), ("E", 60), ("F", 24), ("G", 40)):
            sheet.column_dimensions[column].width = width

        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()


FORMATTER_REGISTRY: dict[str, type[ExporterFormatter]] = {
    "ai_cs_json": WeChatAiCsJsonExporter,
    "json": WeChatAiCsJsonExporter,
    "csv": CsvExporter,
    "style_jsonl": StylePairsJsonlExporter,
    "jsonl": StylePairsJsonlExporter,
    "markdown": MarkdownExporter,
    "md": MarkdownExporter,
    "excel": ExcelExporter,
    "xlsx": ExcelExporter,
}

FORMAT_EXTENSIONS: dict[str, str] = {
    "ai_cs_json": ".json",
    "csv": ".csv",
    "style_jsonl": ".jsonl",
    "markdown": ".md",
    "excel": ".xlsx",
}

# 合法导出格式 = 真实格式 + 两个"伪格式"开关（attachments 触发附件归档，
# persona_md 生成话术指南）。CLI/API 的格式校验统一用它，避免"只认 registry
# 而把 attachments 判非法"这类错。
VALID_EXPORT_FORMATS: frozenset[str] = frozenset(
    set(FORMATTER_REGISTRY) | {"attachments", "attachment", "persona_md", "persona"}
)


def build_formatter(name: str) -> ExporterFormatter:
    cls = FORMATTER_REGISTRY.get((name or "").strip().lower())
    if cls is None:
        raise FormatterError(f"不支持的导出格式：{name}")
    return cls()


def extension_for(name: str) -> str:
    return FORMAT_EXTENSIONS.get((name or "").strip().lower(), ".txt")


__all__ = [
    "CSV_COLUMNS",
    "CsvExporter",
    "ExcelExporter",
    "ExportContext",
    "ExporterFormatter",
    "FORMATTER_REGISTRY",
    "VALID_EXPORT_FORMATS",
    "FormatterError",
    "MarkdownExporter",
    "StylePairsJsonlExporter",
    "WeChatAiCsJsonExporter",
    "atomic_write_bytes",
    "build_formatter",
    "escape_excel_cell",
    "escape_markdown",
    "extension_for",
]

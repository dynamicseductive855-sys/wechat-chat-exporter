"""WeChat 4.x message payload parser (PROJECT.md §3.1).

Parsing order:
1. zstd-decompress the payload when it is a zstd frame (`message_content` is often compressed).
2. Parse the XML with a hardened parser (DTD / external entity declarations are rejected).
3. Map the WeChat ``local_type`` onto a normalized :class:`ParsedMessageContent`.

The parser never touches the network and never writes to the WeChat data directory.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

from app.core.wechat.models import (
    AttachmentMeta,
    ErrorCode,
    ExporterError,
    ParsedAppMessage,
    ParsedMessageContent,
)

# ---------------------------------------------------------------------------
# local_type table (WeChat 4.x)
# ---------------------------------------------------------------------------

LOCAL_TYPE_TEXT = 1
LOCAL_TYPE_IMAGE = 3
LOCAL_TYPE_VOICE = 34
LOCAL_TYPE_VIDEO = 43
LOCAL_TYPE_EMOJI = 47
LOCAL_TYPE_APPMSG = 49
LOCAL_TYPE_REFERENCE = 244813135921  # 4.x 引用消息
LOCAL_TYPE_SYSTEM = 10000
LOCAL_TYPE_RECALL = 10002

SYSTEM_LOCAL_TYPES = frozenset({LOCAL_TYPE_SYSTEM, LOCAL_TYPE_RECALL})

#: ``<appmsg type=...>`` values we understand.
APPMSG_FILE = 6
APPMSG_LINK = 5
APPMSG_MINIPROGRAM = 33
APPMSG_FORWARD = 19
APPMSG_QUOTE = 57
APPMSG_CHANNEL = 36

_ILLEGAL_XML_DECL = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_WS = re.compile(r"[ \t\u00a0]+")
_GROUP_PREFIX = re.compile(r"^(?P<sender>[^\s:：][^:：\n]{0,63})[:：]\n(?P<body>.*)$", re.DOTALL)


class XmlParseError(ExporterError):
    """Raised when a payload is not parseable XML (mapped to INVALID_ARGUMENT)."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(ErrorCode.INVALID_ARGUMENT, message, details=details)


def _decode(payload: bytes | str | None) -> str:
    """Decode bytes, transparently unzipping zstd frames."""
    if payload is None:
        return ""
    if isinstance(payload, (bytes, bytearray, memoryview)):
        raw = bytes(payload)
        if not raw:
            return ""
        try:
            from app.core.native import zstd_helper

            if zstd_helper.is_zstd(raw):
                return zstd_helper.maybe_decompress_text(raw)
        except Exception:  # pragma: no cover - zstd unavailable must not crash parsing
            pass
        for enc in ("utf-8", "utf-8-sig", "gb18030"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")
    text = str(payload)
    stripped = text.strip()
    if stripped[:1] == "\x28":  # zstd magic smuggled through a str
        try:
            from app.core.native import zstd_helper

            return zstd_helper.maybe_decompress_text(stripped.encode("latin-1"))
        except Exception:  # pragma: no cover
            return text
    return text


def _safe_parse(xml_text: str) -> ET.Element | None:
    """Parse XML with DTD/entity declarations rejected (XXE hardening)."""
    if not xml_text or not xml_text.strip():
        return None
    if _ILLEGAL_XML_DECL.search(xml_text):
        raise XmlParseError("消息 XML 中不允许出现 DOCTYPE / ENTITY 声明（已拒绝）")
    cleaned = _CONTROL_CHARS.sub("", xml_text).strip()
    try:
        return ET.fromstring(cleaned)
    except ET.ParseError:
        # Non-standard payloads (truncated tail, bare text with stray '&') fall back
        # to a tolerant pass that escapes naked ampersands and retries once.
        repaired = _escape_bare_ampersands(cleaned)
        if repaired != cleaned:
            try:
                return ET.fromstring(repaired)
            except ET.ParseError:
                pass
        return None


def _escape_bare_ampersands(text: str) -> str:
    return re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", text)


def _attr(node: ET.Element | None, name: str, default: str = "") -> str:
    if node is None:
        return default
    value = node.get(name)
    return default if value is None else str(value)


def _first(node: ET.Element | None, path: str) -> ET.Element | None:
    if node is None:
        return None
    return node.find(path)


def _attr_or_child(node: ET.Element | None, name: str, default: str = "") -> str:
    """Read a value that WeChat writes either as an attribute or as a child element."""
    if node is None:
        return default
    value = node.get(name)
    if value not in (None, ""):
        return str(value)
    child = node.find(f".//{name}")
    if child is None:
        return default
    text = "".join(child.itertext()).strip()
    return text or default


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _clean_text(text: str) -> str:
    return _WS.sub(" ", (text or "").replace("\r\n", "\n").replace("\r", "\n")).strip()


def split_group_sender_prefix(text: str) -> tuple[str | None, str]:
    """Split the ``wxid_xxx:\\n<content>`` prefix WeChat writes for group messages.

    Only a very narrow shape is accepted (no scheme, no spaces, short token) so that
    ordinary text such as ``https://example.com`` or ``注意：明天放假`` is left intact.
    """
    raw = text or ""
    if "\n" not in raw:
        return None, raw
    match = _GROUP_PREFIX.match(raw)
    if not match:
        return None, raw
    sender = match.group("sender").strip()
    body = match.group("body")
    if not sender or "://" in sender or " " in sender:
        return None, raw
    if sender.endswith(("。", "，", "！", "？", ".", ",", "!", "?")):
        return None, raw
    return sender, body


class WeChatXmlParser:
    """Parser for WeChat 4.x ``message_content`` payloads."""

    def parse(self, local_type: int, payload: bytes | str | None) -> ParsedMessageContent:
        local_type = _int(local_type, 0)
        text = _decode(payload)

        if local_type in SYSTEM_LOCAL_TYPES:
            return ParsedMessageContent(
                category="system",
                content=_clean_text(_strip_tags(text)) or self._system_fallback(local_type),
                metadata={"local_type": local_type},
            )

        if local_type == LOCAL_TYPE_TEXT:
            return self._parse_text(text)

        # 群聊里图片/文件/视频/引用/应用消息的 XML 也常带 ``wxid_xxx:\n<msg>...`` 前缀；
        # 先剥离发送者前缀再交给各 XML 解析器，避免整条 XML 触发 ParseError 丢失附件元数据。
        group_sender, xml_body = split_group_sender_prefix(text)
        base_type = local_type & 0xFFFFFFFF

        result: ParsedMessageContent | None = None
        if local_type == LOCAL_TYPE_IMAGE:
            result = self._parse_image(xml_body)
        elif local_type == LOCAL_TYPE_VOICE:
            result = self._parse_voice(xml_body)
        elif local_type == LOCAL_TYPE_VIDEO:
            result = self._parse_video(xml_body)
        elif local_type == LOCAL_TYPE_EMOJI:
            result = self._parse_emoji(xml_body)
        elif local_type == LOCAL_TYPE_REFERENCE:
            result = self._parse_reference(xml_body)
        elif base_type == LOCAL_TYPE_APPMSG:
            # 微信 4.x 把 appmsg 子类型编码在高 32 位：``(sub_type << 32) | 49``
            # （例如文件 25769803825 = (6<<32)|49、链接 (5<<32)|49、小程序 (33<<32)|49、合并转发 (19<<32)|49）。
            result = self._parse_appmsg_content(xml_body, sub_type_hint=(local_type >> 32))

        if result is not None:
            if group_sender and "group_sender" not in result.metadata:
                result.metadata["group_sender"] = group_sender
            return result

        # Unknown type: keep the raw text but never pretend it is a chat reply.
        cleaned = _clean_text(_strip_tags(xml_body)) or f"[未知消息类型 {local_type}]"
        meta: dict[str, Any] = {"local_type": local_type}
        if group_sender:
            meta["group_sender"] = group_sender
        return ParsedMessageContent(
            category="unknown",
            content=cleaned,
            metadata=meta,
        )

    # -- individual categories ------------------------------------------------

    def _parse_text(self, text: str) -> ParsedMessageContent:
        root = _safe_parse(text) if text.lstrip().startswith("<") else None
        body = text
        if root is not None:
            # NOTE: never use ``a or b`` on Element objects — an element without child
            # nodes is falsy, which would silently pick the wrong node and blank the text.
            node = _first(root, ".//content")
            if node is None:
                node = _first(root, ".//msg")
            if node is not None:
                body = "".join(node.itertext())
        sender, body = split_group_sender_prefix(body)
        metadata: dict[str, Any] = {}
        if sender:
            metadata["group_sender"] = sender
        return ParsedMessageContent(
            category="text",
            content=_clean_text(body),
            metadata=metadata,
        )

    def _parse_image(self, text: str) -> ParsedMessageContent:
        root = _safe_parse(text)
        node = _first(root, ".//img") if root is not None else None
        md5 = _attr(node, "md5") or _attr(node, "cdnbigimgurl")
        size = _int(_attr(node, "hdlength") or _attr(node, "length"))
        meta = AttachmentMeta(
            kind="image",
            file_name="",
            file_ext=".dat" if md5 else "",
            file_size=size,
            md5=md5,
            is_encrypted_dat=True,
            status="pending",
        )
        return ParsedMessageContent(
            category="image",
            content="[图片]",
            attachment=meta,
            metadata={"md5": md5, "local_type": LOCAL_TYPE_IMAGE},
        )

    def _parse_voice(self, text: str) -> ParsedMessageContent:
        root = _safe_parse(text)
        node = _first(root, ".//voicemsg") if root is not None else None
        duration = _int(_attr(node, "voicelength") or _attr(node, "length"))
        md5 = _attr(node, "md5")
        meta = AttachmentMeta(
            kind="voice",
            file_name="",
            file_ext=".silk",
            md5=md5,
            voice_duration_ms=duration,
            status="pending",
        )
        return ParsedMessageContent(
            category="voice",
            content="[语音]",
            attachment=meta,
            metadata={"duration_ms": duration, "local_type": LOCAL_TYPE_VOICE},
        )

    def _parse_video(self, text: str) -> ParsedMessageContent:
        root = _safe_parse(text)
        node = _first(root, ".//videomsg") if root is not None else None
        duration = _int(_attr(node, "playlength") or _attr(node, "length"))
        size = _int(_attr(node, "length"))
        md5 = _attr(node, "md5") or _attr(node, "rawmd5")
        meta = AttachmentMeta(
            kind="video",
            file_name="",
            file_ext=".mp4",
            file_size=size,
            md5=md5,
            voice_duration_ms=duration,
            status="pending",
        )
        return ParsedMessageContent(
            category="video",
            content="[视频]",
            attachment=meta,
            metadata={"duration_ms": duration, "local_type": LOCAL_TYPE_VIDEO},
        )

    def _parse_emoji(self, text: str) -> ParsedMessageContent:
        root = _safe_parse(text)
        node = _first(root, ".//emoji") if root is not None else None
        md5 = _attr(node, "md5")
        meta = AttachmentMeta(
            kind="emoji",
            file_name="",
            file_ext=".gif",
            md5=md5,
            status="pending",
        )
        return ParsedMessageContent(
            category="emoji",
            content="[表情]",
            attachment=meta,
            metadata={"md5": md5, "local_type": LOCAL_TYPE_EMOJI},
        )

    def _parse_appmsg_content(self, text: str, *, sub_type_hint: int = 0) -> ParsedMessageContent:
        app = self.parse_appmsg(text)
        effective_type = app.appmsg_type or sub_type_hint
        metadata: dict[str, Any] = {
            "appmsg_type": effective_type,
            "title": app.title,
            "url": app.url,
            "local_type": LOCAL_TYPE_APPMSG,
        }
        if app.refer_sender or app.refer_content:
            metadata["quoted_sender"] = app.refer_sender
            metadata["quoted_content"] = app.refer_content
        quoted_sender = app.refer_sender
        quoted_content = app.refer_content

        if effective_type == APPMSG_FILE:
            ext = f".{app.file_ext.lstrip('.').lower()}" if app.file_ext else ""
            meta = AttachmentMeta(
                kind="file",
                file_name=app.title,
                file_ext=ext,
                file_size=_int(app.total_len),
                md5=app.md5,
                status="pending",
            )
            return ParsedMessageContent(
                category="file",
                content=app.title or "[文件]",
                quoted_sender=quoted_sender,
                quoted_content=quoted_content,
                attachment=meta,
                metadata=metadata,
            )

        if effective_type in (APPMSG_LINK, APPMSG_MINIPROGRAM, APPMSG_CHANNEL, 51):
            label = app.title or ("[视频号]" if effective_type == 51 else "[链接]")
            return ParsedMessageContent(
                category="link",
                content=label,
                quoted_sender=quoted_sender,
                quoted_content=quoted_content,
                metadata=metadata,
            )

        if effective_type == APPMSG_FORWARD:
            return ParsedMessageContent(
                category="forward",
                content=app.title or "[合并转发]",
                quoted_sender=quoted_sender,
                quoted_content=quoted_content,
                metadata=metadata,
            )

        if effective_type == APPMSG_QUOTE:
            body = app.title or app.des or "[引用]"
            return ParsedMessageContent(
                category="quote",
                content=body,
                quoted_sender=quoted_sender,
                quoted_content=quoted_content,
                metadata=metadata,
            )

        if effective_type in (2000, 2001):
            label = app.title or app.des or ("[转账]" if effective_type == 2000 else "[红包]")
            return ParsedMessageContent(
                category="text",
                content=label,
                quoted_sender=quoted_sender,
                quoted_content=quoted_content,
                metadata=metadata,
            )

        return ParsedMessageContent(
            category="link" if app.url else "text",
            content=app.title or app.des or "[应用消息]",
            quoted_sender=quoted_sender,
            quoted_content=quoted_content,
            metadata=metadata,
        )

    def _parse_reference(self, text: str) -> ParsedMessageContent:
        """WeChat 4.x quote message (local_type 244813135921)."""
        root = _safe_parse(text)
        quoted_sender = ""
        quoted_content = ""
        body = ""
        if root is not None:
            refer = _first(root, ".//refermsg")
            if refer is None:
                refer = _first(root, ".//refer")
            if refer is not None:
                quoted_sender = _clean_text(
                    _attr_or_child(refer, "displayname") or _attr_or_child(refer, "fromusr")
                )
                content_node = _first(refer, ".//content")
                if content_node is not None:
                    quoted_content = _clean_text("".join(content_node.itertext()))
            title = _first(root, ".//title")
            if title is not None:
                body = _clean_text("".join(title.itertext()))
            content_node = _first(root, ".//content")
            if not body and content_node is not None:
                body = _clean_text("".join(content_node.itertext()))
        return ParsedMessageContent(
            category="quote",
            content=body or "[引用消息]",
            quoted_sender=quoted_sender,
            quoted_content=quoted_content,
            metadata={"local_type": LOCAL_TYPE_REFERENCE},
        )

    def parse_appmsg(self, xml: str | bytes | None) -> ParsedAppMessage:
        text = _decode(xml)
        root = _safe_parse(text)
        if root is None:
            return ParsedAppMessage(title=_clean_text(_strip_tags(text)))

        appmsg = _first(root, ".//appmsg")
        if appmsg is None:
            appmsg = root
        # The type is normally a child element (``<type>6</type>``) but older clients put
        # it on the attribute; read both instead of trusting one shape.
        type_value = _attr(appmsg, "type")
        if type_value in (None, ""):
            type_node = _first(appmsg, ".//type")
            type_value = "".join(type_node.itertext()) if type_node is not None else ""
        app_type = _int(type_value, 0)

        def node_text(tag: str) -> str:
            node = _first(appmsg, f".//{tag}")
            if node is None:
                return ""
            return _clean_text("".join(node.itertext()))

        refer = _first(appmsg, ".//refermsg")

        def refer_text(tag: str) -> str:
            if refer is None:
                return ""
            node = _first(refer, f".//{tag}")
            if node is None:
                return ""
            return _clean_text("".join(node.itertext()))

        return ParsedAppMessage(
            appmsg_type=app_type,
            title=node_text("title"),
            des=node_text("des"),
            url=node_text("url"),
            file_ext=node_text("fileext"),
            total_len=_int(node_text("totallen")),
            md5=node_text("md5"),
            refer_sender=_clean_text(
                _attr_or_child(refer, "displayname") or _attr_or_child(refer, "fromusr")
            ),
            refer_content=refer_text("content"),
            refer_type=refer_text("type"),
        )

    @staticmethod
    def _system_fallback(local_type: int) -> str:
        if local_type == LOCAL_TYPE_RECALL:
            return "[消息已撤回]"
        return "[系统消息]"


def _strip_tags(text: str) -> str:
    """Best-effort tag stripper used when the payload is not well-formed XML."""
    if not text:
        return ""
    without_cdata = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", text, flags=re.DOTALL)
    without_tags = re.sub(r"<[^>]{1,400}>", " ", without_cdata)
    return without_tags.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&").replace("&quot;", '"')


__all__ = [
    "APPMSG_CHANNEL",
    "APPMSG_FILE",
    "APPMSG_FORWARD",
    "APPMSG_LINK",
    "APPMSG_MINIPROGRAM",
    "APPMSG_QUOTE",
    "LOCAL_TYPE_APPMSG",
    "LOCAL_TYPE_EMOJI",
    "LOCAL_TYPE_IMAGE",
    "LOCAL_TYPE_REFERENCE",
    "LOCAL_TYPE_RECALL",
    "LOCAL_TYPE_SYSTEM",
    "LOCAL_TYPE_TEXT",
    "LOCAL_TYPE_VIDEO",
    "LOCAL_TYPE_VOICE",
    "SYSTEM_LOCAL_TYPES",
    "WeChatXmlParser",
    "XmlParseError",
    "split_group_sender_prefix",
]

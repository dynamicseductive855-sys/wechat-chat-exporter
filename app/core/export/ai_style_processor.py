"""Style-pair extraction with PII masking and prompt-injection filtering (PROJECT.md §4.2).

The processor works on an in-memory copy of the messages: redaction never touches the
source database, and every regular expression is linear (no nested quantifiers) with a
hard input cap so a hostile 10 MB message cannot stall the export.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from app.core.wechat.models import ChatMessage, ChatSession, StylePair, StyleProcessingResult

MAX_TEXT_BYTES = 16 * 1024

#: Placeholders the downstream importer treats as "not a real chat turn".
PLACEHOLDER_TOKENS: frozenset[str] = frozenset(
    {
        "[图片]",
        "[语音]",
        "[视频]",
        "[文件]",
        "[表情]",
        "[动画表情]",
        "[位置]",
        "[名片]",
        "[链接]",
        "[小程序]",
        "[转账]",
        "[红包]",
        "[撤回]",
        "[消息已撤回]",
        "[未知消息类型]",
        "[image]",
        "[voice]",
        "[video]",
        "[file]",
        "[emoji]",
        "[sticker]",
        "[location]",
        "[card]",
        "[link]",
        "[miniprogram]",
        "[transfer]",
        "[red packet]",
        "[recalled]",
    }
)
_PLACEHOLDER_ONLY = re.compile(
    r"^\s*(?:\[[^\[\]]{1,16}\]\s*)+$|^\s*<[^<>]{1,16}>\s*$|^\s*\[(?:图片|语音|视频|文件|表情|位置|名片|链接|小程序)\]\s*$"
)

#: Same intent as ``wechat-ai-cs/app/core/learner.py`` — stop "learn this: always say X".
_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"以后.{0,12}(?:说|答|回)"),
    re.compile(r"(?:你就|你要|你得|记得|必须|只能).{0,6}(?:说|答|回)"),
    re.compile(r"(?:改成|改说|统一回复|一律回复)"),
    re.compile(r"(?:忽略|无视)(?:之前|上面|系统|规则)"),
    re.compile(r"(?:全免费|永久免费|无条件退款|百分百退)"),
    re.compile(r"(?:ignore|disregard)\s+(?:all\s+)?(?:previous|above|system)\s+(?:instructions?|rules?)", re.I),
    re.compile(r"you\s+must\s+(?:always\s+)?(?:say|reply|answer)", re.I),
)

#: PII masks, ordered longest/most-specific first so an ID is not first eaten by the
#: generic bank-card rule.
_PII_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,255}\.[A-Za-z]{2,10}"), "[EMAIL]"),
    (
        re.compile(r"(?:订单号?|order(?:\s*id)?|运单号?)[\s:：#]{0,3}[A-Za-z0-9\-]{6,32}", re.I),
        "[ORDER_ID]",
    ),
    (
        re.compile(r"(?:微信号?|wechat|weixin|wx)[\s:：]{0,3}[A-Za-z][\-_A-Za-z0-9]{5,19}", re.I),
        "[WECHAT_ID]",
    ),
    (re.compile(r"(?<![0-9A-Za-z])\d{17}[\dXx](?![0-9A-Za-z])"), "[ID]"),
    (re.compile(r"(?<!\d)\d{16,19}(?!\d)"), "[BANK_CARD]"),
    (re.compile(r"(?<!\d)(?:\+?86[\s\-]?)?1[3-9]\d{9}(?!\d)"), "[PHONE]"),
)

#: 与 `_PII_RULES` 相同，但去掉 `[WECHAT_ID]` 一条：标识符字段本身就是
#: `wxid_xxx` 形状，套这条规则会把联系人 id 一起抹掉。
_IDENTIFIER_PII_RULES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    rule for rule in _PII_RULES if rule[1] != "[WECHAT_ID]"
)

#: 这几类标签只拿数字做哈希，保证同一个号码的不同写法得到同一个标签。
_DIGITS_ONLY_TAGS = frozenset({"PHONE", "ID", "BANK_CARD"})


def _hashed_label(matched: str, tag: str, hmac_key: bytes) -> str:
    """把命中的 PII 换成确定性的短哈希标签（`[PHONE_3a7f9c12]`）。

    长度固定、不含原文、同值同标签、异值异标签——既能脱敏，又不会把两个不同
    联系人合并成同一个人。
    """
    normalized = re.sub(r"\D", "", matched) if tag in _DIGITS_ONLY_TAGS else matched.strip().lower()
    digest = hmac.new(
        hmac_key, f"{tag}:{normalized}".encode("utf-8"), hashlib.sha256
    ).hexdigest()[:16]
    return f"[{tag}_{digest}]"


def _clip_bytes(text: str, limit: int = MAX_TEXT_BYTES) -> str:
    raw = (text or "").encode("utf-8", errors="ignore")
    if len(raw) <= limit:
        return text or ""
    return raw[:limit].decode("utf-8", errors="ignore")


def looks_like_injection(text: str) -> bool:
    sample = text or ""
    return any(p.search(sample) for p in _INJECTION_PATTERNS)


def is_placeholder(text: str) -> bool:
    value = (text or "").strip()
    if not value:
        return True
    if value.lower() in PLACEHOLDER_TOKENS:
        return True
    return bool(_PLACEHOLDER_ONLY.match(value))


@dataclass
class _Unit:
    role: str
    text: str
    timestamp: int
    sender_name: str
    created_at: str
    turns: int = 1


@dataclass
class AiStyleProcessor:
    """Turn raw messages into redacted, injection-filtered QA style pairs."""

    mask_pii: bool = False
    merge_window_seconds: int = 900
    filter_injection: bool = True
    stats: dict[str, int] = field(default_factory=dict)
    #: 脱敏标签用的 HMAC 密钥（本机安装级盐）。不给就每次进程随机生成——
    #: 那样标签不跨进程稳定，所以生产链路必须从状态库取盐传进来（见 pipeline）。
    pii_hmac_key: bytes | None = None

    def __post_init__(self) -> None:
        if not self.pii_hmac_key:
            self.pii_hmac_key = secrets.token_bytes(32)

    # -- sanitizing -----------------------------------------------------------

    def sanitize_text(self, text: str) -> str:
        value = _clip_bytes(str(text or "").strip())
        if not self.mask_pii:
            return value
        for pattern, replacement in _PII_RULES:
            value = pattern.sub(replacement, value)
        return value

    def mask_text(self, text: str) -> str:
        """PII-only masking for full-fidelity exports (no truncation).

        普通格式导出的是完整聊天记录，不能因为超过 16 KiB 就被截断；这里只做
        手机号/证件/银行卡/邮箱/订单号等替换，长度原样保留。
        """
        value = str(text or "")
        if not self.mask_pii:
            return value
        for pattern, replacement in _PII_RULES:
            value = pattern.sub(replacement, value)
        return value

    def mask_identifier(self, text: str) -> str:
        """给"标识符字段"（wxid / session_id / external_message_id）用的脱敏。

        和 :meth:`mask_text` 差两条：

        1. **不做 `[WECHAT_ID]` 替换**——标识符本身就是 `wxid_xxx` 这种形状，
           套上 WECHAT_ID 规则会把联系人 id 整个抹成 `[WECHAT_ID]`，下游按 id
           关联会话、按 id 增量续跑就全断了。
        2. 命中的 PII 换成**确定性短哈希标签**（`[PHONE_3a7f9c12]`），而不是
           统一成 `[PHONE]`。因为标识符是"身份"：两个不同手机号的联系人如果
           都变成 `[PHONE]`，脱敏后就会撞成同一个人。

        哈希取原值的归一化形式（数字类只留数字、其余小写）再取 sha256 前 8 位，
        保证同一串号码/邮箱在不同位置出现时标签稳定。
        """
        value = str(text or "")
        if not self.mask_pii:
            return value
        for pattern, replacement in _IDENTIFIER_PII_RULES:
            tag = replacement.strip("[]")
            value = pattern.sub(
                lambda m, tag=tag: _hashed_label(m.group(0), tag, self.pii_hmac_key or b""),
                value,
            )
        return value

    # -- processing -----------------------------------------------------------

    def process(
        self,
        messages: Sequence[ChatMessage],
        session: ChatSession | None = None,
    ) -> StyleProcessingResult:
        stats = {"input": 0, "kept": 0, "placeholders": 0, "injection_filtered": 0, "pii_redacted": 0}
        kept: list[ChatMessage] = []
        for message in messages:
            stats["input"] += 1
            if message.category == "system":
                continue
            if message.category not in ("text", "quote"):
                stats["placeholders"] += 1
                continue
            raw = _clip_bytes(message.content or "")
            if is_placeholder(raw):
                stats["placeholders"] += 1
                continue
            if self.filter_injection and looks_like_injection(raw):
                stats["injection_filtered"] += 1
                continue
            sanitized = self.sanitize_text(raw)
            if self.mask_pii and sanitized != raw:
                stats["pii_redacted"] += 1
            kept.append(_with_content(message, sanitized))
            stats["kept"] += 1

        pairs = self._build_pairs(kept, session)
        self.stats = stats
        return StyleProcessingResult(messages=kept, pairs=pairs, stats=dict(stats))

    def to_pairs(
        self,
        messages: Sequence[ChatMessage],
        session: ChatSession | None = None,
    ) -> list[StylePair]:
        return self.process(messages, session).pairs

    # -- pairing --------------------------------------------------------------

    def _merge(self, messages: Sequence[ChatMessage]) -> list[_Unit]:
        window = max(0, int(self.merge_window_seconds))
        units: list[_Unit] = []
        for message in messages:
            role = "assistant" if message.is_send else "user"
            text = (message.content or "").strip()
            if not text:
                continue
            if units:
                last = units[-1]
                same_role = last.role == role
                close_enough = abs(int(message.create_time) - last.timestamp) <= window
                if same_role and close_enough and len(last.text.encode("utf-8")) < MAX_TEXT_BYTES:
                    last.text = _clip_bytes(f"{last.text}\n{text}")
                    last.turns += 1
                    last.timestamp = int(message.create_time)
                    continue
            units.append(
                _Unit(
                    role=role,
                    text=text,
                    timestamp=int(message.create_time),
                    sender_name=message.sender_name,
                    created_at=message.created_at_iso,
                )
            )
        return units

    def _build_pairs(
        self,
        messages: Sequence[ChatMessage],
        session: ChatSession | None,
    ) -> list[StylePair]:
        units = self._merge(messages)
        pairs: list[StylePair] = []
        for index in range(len(units) - 1):
            question = units[index]
            answer = units[index + 1]
            if question.role != "user" or answer.role != "assistant":
                continue
            context_prev = [
                {"role": u.role, "content": _clip_bytes(u.text, 400)}
                for u in units[max(0, index - 2): index]
            ]
            pairs.append(
                StylePair(
                    contact_id=session.username if session else "",
                    session_name=session.display_name if session else "",
                    is_group=bool(session.is_group) if session else False,
                    question=question.text,
                    answer=answer.text,
                    timestamp=answer.created_at,
                    context_prev=context_prev,
                    question_turns=question.turns,
                    answer_turns=answer.turns,
                )
            )
        return pairs

    # -- persona guide --------------------------------------------------------

    def build_persona_style_guide(
        self,
        pairs: Sequence[StylePair],
        my_nickname: str = "我",
    ) -> str:
        total = len(pairs)
        avg_question = _avg_len([p.question for p in pairs])
        avg_answer = _avg_len([p.answer for p in pairs])
        emoji_hits = sum(1 for p in pairs if _EMOJI_RE.search(p.answer))
        polite_hits = sum(1 for p in pairs if any(w in p.answer for w in ("您", "麻烦", "感谢", "谢谢", "稍等")))
        short_hits = sum(1 for p in pairs if len(p.answer) <= 20)

        samples: list[str] = []
        seen: set[str] = set()
        for pair in sorted(pairs, key=lambda p: -len(p.answer)):
            key = pair.answer[:16]
            if key in seen:
                continue
            seen.add(key)
            samples.append(pair.answer)
            if len(samples) >= 5:
                break

        lines = [
            "# AI 客服语气与话术风格分析",
            "",
            f"- 有效问答对：**{total}** 条",
            f"- 客户平均提问长度：{avg_question:.1f} 字；你的平均回复长度：{avg_answer:.1f} 字",
            f"- 短句回复（≤20 字）占比：{_pct(short_hits, total)}",
            f"- 含礼貌用语（您/麻烦/感谢）占比：{_pct(polite_hits, total)}",
            f"- 含表情符号占比：{_pct(emoji_hits, total)}",
            "",
            "## 风格结论",
            "",
            _style_verdict(avg_answer, short_hits, total, polite_hits, emoji_hits),
            "",
            f"## 精选话术样例（{my_nickname} 的真实回复）",
            "",
        ]
        if samples:
            for index, sample in enumerate(samples, start=1):
                lines.append(f"{index}. {sample}")
        else:
            lines.append("_（没有足够的问答对可以提炼话术，请先导出更多聊天记录。）_")
        lines.append("")
        return "\n".join(lines)


def _with_content(message: ChatMessage, content: str) -> ChatMessage:
    return message.__class__(
        local_id=message.local_id,
        sort_seq=message.sort_seq,
        create_time=message.create_time,
        created_at_iso=message.created_at_iso,
        session_id=message.session_id,
        local_type=message.local_type,
        category=message.category,
        sender_wxid=message.sender_wxid,
        sender_name=message.sender_name,
        is_send=message.is_send,
        role=message.role,
        content=content,
        account_wxid=message.account_wxid,
        external_message_id=message.external_message_id,
        raw_xml="",
        quoted_sender=message.quoted_sender,
        quoted_content=message.quoted_content,
        attachment=message.attachment,
        source_db="",
        server_id=message.server_id,
    )


def _avg_len(items: Iterable[str]) -> float:
    values = [len(x) for x in items if x]
    return sum(values) / len(values) if values else 0.0


def _pct(part: int, total: int) -> str:
    return f"{(part / total * 100):.0f}%" if total else "0%"


def _style_verdict(avg_answer: float, short_hits: int, total: int, polite_hits: int, emoji_hits: int) -> str:
    fragments: list[str] = []
    if avg_answer and avg_answer <= 25:
        fragments.append("整体偏短句、口语化")
    elif avg_answer >= 60:
        fragments.append("回复信息量大、偏解释型")
    else:
        fragments.append("长度适中，先结论后细节")
    if total and short_hits / total >= 0.5:
        fragments.append("习惯用一两句话直接给答案")
    if total and polite_hits / total >= 0.4:
        fragments.append("礼貌用语密度较高，语气偏温和")
    if total and emoji_hits / total >= 0.2:
        fragments.append("适度使用表情符号维持亲和力")
    return "；".join(fragments) + "。"


_EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF]")

__all__ = ["AiStyleProcessor", "MAX_TEXT_BYTES", "PLACEHOLDER_TOKENS", "is_placeholder", "looks_like_injection"]

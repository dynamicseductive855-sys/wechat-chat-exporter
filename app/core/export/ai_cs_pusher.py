"""Push exported sessions into a local ``wechat-ai-cs`` instance (PROJECT.md §4.5 / §5.3).

Only loopback HTTP or explicit HTTPS endpoints are accepted; the Bearer token lives in
memory for the duration of a push and is never written to logs or the state store.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any, Callable, Sequence
from urllib.parse import urlparse

import httpx

from app.core.export.ai_style_processor import AiStyleProcessor
from app.core.wechat.models import (
    ChatMessage,
    ChatSession,
    ErrorCode,
    ExporterError,
    PushConnectionResult,
    PushSessionResult,
)
from app.core.export.formatters import ExportContext, WeChatAiCsJsonExporter

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


class PushError(ExporterError):
    """Raised with PUSH_AUTH_FAILED / PUSH_FAILED semantics."""


def _secret_value(value: Any) -> str:
    if value is None:
        return ""
    getter = getattr(value, "get_secret_value", None)
    if callable(getter):
        try:
            return str(getter())
        except Exception:  # pragma: no cover - defensive
            return ""
    return str(value)


def validate_base_url(base_url: str) -> str:
    raw = (base_url or "").strip()
    if not raw:
        raise PushError(ErrorCode.INVALID_ARGUMENT, "推送地址不能为空")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        raise PushError(ErrorCode.INVALID_ARGUMENT, "推送地址必须是 http(s):// 形式的完整 URL")
    if parsed.username or parsed.password:
        raise PushError(
            ErrorCode.INVALID_ARGUMENT,
            "推送地址不允许携带用户名/密码（凭据请用「账号 ID + 密码」，不要写进 URL）",
        )
    if parsed.fragment:
        raise PushError(ErrorCode.INVALID_ARGUMENT, "推送地址不允许包含 # 片段")
    if scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise PushError(
            ErrorCode.INVALID_ARGUMENT,
            "出于安全考虑，明文 HTTP 只允许本机地址（127.0.0.1 / localhost / ::1）；远程请使用 HTTPS",
        )
    return raw.rstrip("/")


@dataclass
class AiCsPusher:
    base_url: str
    account_id: str = ""
    password: Any = ""
    timeout: float = 15.0
    client_factory: Callable[..., httpx.Client] | None = None

    def __post_init__(self) -> None:
        self.base_url = validate_base_url(self.base_url)
        self._token = ""
        self._client: httpx.Client | None = None

    # -- transport ------------------------------------------------------------

    def _make_client(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        factory = self.client_factory or httpx.Client
        self._client = factory(timeout=self.timeout, trust_env=False)
        return self._client

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            finally:
                self._client = None
        self._token = ""

    def __enter__(self) -> "AiCsPusher":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- api ------------------------------------------------------------------

    def login(self) -> str:
        password = _secret_value(self.password)
        if not password:
            raise PushError(ErrorCode.PUSH_AUTH_FAILED, "未配置下游管理员密码，无法推送")
        client = self._make_client()
        try:
            resp = client.post(f"{self.base_url}/api/auth/login", json={"password": password})
        except httpx.HTTPError as exc:
            raise PushError(ErrorCode.PUSH_FAILED, f"连接下游服务失败：{type(exc).__name__}") from exc
        if resp.status_code in (401, 403):
            raise PushError(ErrorCode.PUSH_AUTH_FAILED, "下游管理员密码不正确，推送被拒绝")
        if resp.status_code >= 400:
            raise PushError(ErrorCode.PUSH_FAILED, f"下游登录接口返回 HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise PushError(ErrorCode.PUSH_FAILED, "下游登录接口返回了非 JSON 响应") from exc
        token = str(data.get("token") or "").strip()
        if not token:
            raise PushError(ErrorCode.PUSH_AUTH_FAILED, "下游登录成功但未返回 token")
        self._token = token
        return token

    def test_connection(self) -> PushConnectionResult:
        client = self._make_client()
        try:
            health = client.get(f"{self.base_url}/api/health")
        except httpx.HTTPError as exc:
            return PushConnectionResult(ok=False, message=f"无法连接下游服务：{type(exc).__name__}")
        if health.status_code != 200:
            return PushConnectionResult(ok=False, message=f"健康检查返回 HTTP {health.status_code}")
        version = ""
        try:
            payload = health.json()
            version = str(payload.get("version") or "")
        except ValueError:
            return PushConnectionResult(ok=False, message="健康检查返回了非 JSON 响应")
        try:
            self.login()
        except PushError as exc:
            return PushConnectionResult(ok=False, version=version, message=exc.message)
        return PushConnectionResult(ok=True, version=version, message="连接正常")

    def push_session(
        self,
        session: ChatSession,
        messages: Sequence[ChatMessage],
        *,
        mask_pii: bool = False,
        extract_style_pairs: bool = True,
    ) -> PushSessionResult:
        if not self._token:
            self.login()
        exporter = WeChatAiCsJsonExporter()
        payload = list(messages)
        if mask_pii:
            # 推送也是一次"离开本机"的数据流动，脱敏必须真的作用在推送副本上，
            # 而不是把 flag 收下就算完（源消息对象保持原样）。
            processor = AiStyleProcessor(mask_pii=True, filter_injection=False)
            payload = [replace(message, content=processor.mask_text(message.content)) for message in messages]
        payload_bytes = exporter.render(session, payload, ExportContext())
        content = payload_bytes.decode("utf-8")

        body = {
            "contact_id": session.username,
            "fmt": "json",
            "is_group": bool(session.is_group),
            "extract_style_pairs": bool(extract_style_pairs),
            "nickname": session.display_name,
            "content": content,
        }
        params = {"account_id": self.account_id} if self.account_id else None
        client = self._make_client()
        headers = {"Authorization": f"Bearer {self._token}"}
        try:
            resp = client.post(
                f"{self.base_url}/api/import/chat-history",
                params=params,
                json=body,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise PushError(ErrorCode.PUSH_FAILED, f"推送会话失败：{type(exc).__name__}") from exc

        if resp.status_code in (401, 403):
            raise PushError(ErrorCode.PUSH_AUTH_FAILED, "下游拒绝了推送凭证（token 过期或无效）")
        if resp.status_code >= 400:
            raise PushError(ErrorCode.PUSH_FAILED, f"下游导入接口返回 HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise PushError(ErrorCode.PUSH_FAILED, "下游导入接口返回了非 JSON 响应") from exc

        return PushSessionResult(
            contact_id=str(data.get("contact_id") or session.username),
            inserted_messages=int(data.get("inserted_messages", data.get("inserted", 0)) or 0),
            skipped_duplicates=int(data.get("skipped_duplicates", data.get("skipped", 0)) or 0),
            extracted_style_pairs=int(data.get("extracted_style_pairs", 0) or 0),
        )


__all__ = ["AiCsPusher", "PushError", "validate_base_url"]

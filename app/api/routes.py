"""M4 服务层：FastAPI 应用工厂、鉴权中间件与全部 REST/SSE 路由。

安全基线（PROJECT.md §6.1 / §7）：

* 只绑定 ``127.0.0.1``（由启动方决定 host，本模块不监听公网）；
* 每次启动一个 256-bit Session Token：REST 用 ``X-Session-Token``，SSE 用 ``?token=``；
* 校验用 :func:`hmac.compare_digest`，token 不写日志、不进 URL（SSE 除外）；
* 拒绝非 loopback 的 Host/Origin（测试客户端 ``testclient``/``testserver`` 放行）；
* CORS 默认关闭（不注入任何 ``Access-Control-Allow-*``）；
* ``/api/system/open-path`` 只能打开导出根目录内已存在的路径。
"""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field, replace
from collections import deque
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.core import discovery
from app.core.decrypt.dat_decryptor import DatImageDecryptor, decrypt_dat_file  # noqa: F401  (对外暴露)
from app.core.export.ai_cs_pusher import AiCsPusher, PushError, validate_base_url
from app.core.export.pipeline import ExportPipeline
from app.core.export.state_store import ExportStateStore
from app.core.native import go_decrypt, wx_key, zstd_helper
from app.core.wechat.db_reader import WeChatDbReader
from app.core.wechat.models import (
    AccountInfo,
    AppConfig,
    ErrorCode,
    ExporterError,
    ExportRequest,
    MessageFilter,
    Cursor,
    SECRET_CONFIG_FIELDS,
    is_masked_placeholder,
)

WEB_DIR = Path(__file__).resolve().parents[2] / "web"

#: 允许的 loopback Host 名（含 FastAPI TestClient 的虚拟主机）
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "testclient", "testserver"}
_TERMINAL_STATUSES = {"completed", "cancelled", "failed"}


# ---------------------------------------------------------------------------
# 请求体模型（schema 错误交给 FastAPI 原生 422）
# ---------------------------------------------------------------------------
class ConfigPatch(BaseModel):
    patch: dict[str, Any] = Field(default_factory=dict)


class KeyExtractBody(BaseModel):
    target_pid: int | None = None
    timeout_seconds: float = 60.0


class DecryptRunBody(BaseModel):
    source_dir: str
    output_dir: str
    hex_key: str | None = None
    deep: bool = True


class SessionQuery(BaseModel):
    search: str = ""
    kind: str = "all"


class AicsTestBody(BaseModel):
    base_url: str | None = None
    account_id: str | None = None
    password: str | None = None


class AicsPushBody(BaseModel):
    session_ids: list[str] = Field(min_length=1)
    base_url: str | None = None
    account_id: str | None = None
    password: str | None = None
    mask_pii: bool = False


class OpenPathBody(BaseModel):
    path: str


# ---------------------------------------------------------------------------
# 简易任务总线（状态独立于 SSE 连接，支持 Last-Event-ID 补发）
# ---------------------------------------------------------------------------
@dataclass
class _TaskTrack:
    task_id: str
    kind: str
    status: str = "pending"
    sequence: int = 0
    #: 有界环形缓冲：长任务也不会把事件无限堆在内存里
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=2000))
    error: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    created_at: float = field(default_factory=time.time)


#: 终态任务最多保留多少个（超出按创建时间淘汰最旧的）
_MAX_TERMINAL_TASKS = 50
#: 终态任务最长保留秒数
_TERMINAL_TASK_TTL = 3600.0


class TaskHub:
    """线程安全的任务与事件总线。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tasks: dict[str, _TaskTrack] = {}

    def _prune_locked(self, now: float) -> None:
        """清理过旧的终态任务（调用方必须已持锁）。"""

        terminal = [t for t in self._tasks.values() if t.status in _TERMINAL_STATUSES or t.status == "failed"]
        stale = [t for t in terminal if now - t.created_at > _TERMINAL_TASK_TTL]
        for track in stale:
            self._tasks.pop(track.task_id, None)
        terminal = [t for t in terminal if t.task_id in self._tasks]
        if len(terminal) > _MAX_TERMINAL_TASKS:
            terminal.sort(key=lambda t: t.created_at)
            for track in terminal[: len(terminal) - _MAX_TERMINAL_TASKS]:
                self._tasks.pop(track.task_id, None)

    def create(self, kind: str, task_id: str | None = None) -> _TaskTrack:
        tid = task_id or f"{kind}-{secrets.token_hex(8)}"
        track = _TaskTrack(task_id=tid, kind=kind)
        with self._lock:
            self._prune_locked(time.time())
            self._tasks[tid] = track
        return track

    def get(self, task_id: str) -> _TaskTrack | None:
        with self._lock:
            return self._tasks.get(task_id)

    def publish(
        self,
        task_id: str,
        event_type: str,
        *,
        phase: str = "",
        counters: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        with self._lock:
            track = self._tasks.get(task_id)
            if track is None:
                return {}
            track.sequence += 1
            payload = {
                "task_id": task_id,
                "sequence": track.sequence,
                "phase": phase,
                "current_session_id": fields.get("current_session_id"),
                "sessions_done": fields.get("sessions_done", 0),
                "sessions_total": fields.get("sessions_total", 0),
                "messages_done": fields.get("messages_done", 0),
                "messages_total": fields.get("messages_total", 0),
                "attachments_done": fields.get("attachments_done", 0),
                "attachments_total": fields.get("attachments_total", 0),
                "counters": counters or {},
                "error": error,
            }
            record = {"id": track.sequence, "event": event_type, "data": payload}
            track.events.append(record)
            if event_type in _TERMINAL_STATUSES or event_type == "error":
                track.status = event_type
                if error:
                    track.error = error
            elif event_type == "progress":
                track.status = "running"
            return record

    def snapshot(self, task_id: str) -> dict[str, Any] | None:
        track = self.get(task_id)
        if track is None:
            return None
        return {
            "task_id": track.task_id,
            "kind": track.kind,
            "status": track.status,
            "sequence": track.sequence,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(track.created_at)),
            "error": track.error,
            "result": track.result,
        }

    def events_since(self, task_id: str, last_id: int = 0) -> list[dict[str, Any]]:
        track = self.get(task_id)
        if track is None:
            return []
        with self._lock:
            return [item for item in track.events if item["id"] > last_id]

    def cancel(self, task_id: str) -> bool:
        track = self.get(task_id)
        if track is None:
            return False
        track.cancel_event.set()
        return True


def _sse_frame(event: str, data: dict[str, Any], sequence: int) -> str:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"id: {sequence}\nevent: {event}\ndata: {payload}\n\n"


async def _stream_track(hub: TaskHub, task_id: str, last_event_id: int) -> AsyncIterator[str]:
    """把总线里的事件转成 SSE 帧；终态后结束。"""

    sent = last_event_id
    while True:
        batch = hub.events_since(task_id, sent)
        for item in batch:
            sent = item["id"]
            yield _sse_frame(item["event"], item["data"], item["id"])
            if item["event"] in _TERMINAL_STATUSES or item["event"] == "error":
                return
        track = hub.get(task_id)
        if track is None:
            return
        if track.status in _TERMINAL_STATUSES or track.status == "error":
            return
        await asyncio.sleep(0.05)


async def _stream_pipeline(pipeline: ExportPipeline, task_id: str, last_event_id: int) -> AsyncIterator[str]:
    """把 M3 管线的 ``ProgressEvent`` 转成 SSE 帧。"""

    from app.core.wechat.models import ProgressEvent  # 局部导入避免循环

    sent = last_event_id
    async for event in pipeline.subscribe(task_id, last_event_id=last_event_id or None):
        if not isinstance(event, ProgressEvent):
            continue
        sequence = int(getattr(event, "sequence", 0) or 0)
        if sequence and sequence <= sent:
            continue
        data = event.to_dict() if hasattr(event, "to_dict") else dict(event.__dict__)
        event_type = data.get("event_type") or "progress"
        sent = sequence or sent + 1
        yield _sse_frame(event_type, data, sent)
        if event_type in _TERMINAL_STATUSES:
            return


# ---------------------------------------------------------------------------
# 应用上下文
# ---------------------------------------------------------------------------
@dataclass
class AppContext:
    state_db_path: Path
    store: ExportStateStore
    token: str = ""
    export_root_allowlist: list[Path] = field(default_factory=list)
    hub: TaskHub = field(default_factory=TaskHub)
    reader: WeChatDbReader | None = None
    reader_lock: threading.RLock = field(default_factory=threading.RLock)
    background_tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    # -- 允许的导出根 ---------------------------------------------------
    def allowed_roots(self) -> list[Path]:
        roots = list(self.export_root_allowlist)
        try:
            cfg = self.store.get_config()
            if cfg.default_export_dir:
                roots.append(Path(cfg.default_export_dir))
        except ExporterError:
            pass
        result: list[Path] = []
        for root in roots:
            try:
                resolved = Path(root).expanduser().resolve(strict=False)
            except OSError:
                continue
            if resolved not in result:
                result.append(resolved)
        return result

    def check_path_allowed(self, target: str | Path, *, must_exist: bool) -> Path:
        """把用户路径收进允许根，越界 403、不存在 404。"""

        try:
            resolved = Path(target).expanduser().resolve(strict=False)
        except OSError:
            raise HTTPException(status_code=400, detail={"code": "INVALID_ARGUMENT", "message": "路径非法"})
        roots = self.allowed_roots()
        inside = any(resolved == root or root in resolved.parents for root in roots)
        if not inside:
            raise HTTPException(
                status_code=403,
                detail={"code": "PATH_REJECTED", "message": "目标路径不在允许的导出目录内"},
            )
        if must_exist and not resolved.exists():
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "目标路径不存在"})
        # 逐级检查 symlink/junction，避免"根内软链指向根外"
        current = resolved
        while True:
            with contextlib.suppress(OSError):
                if current.is_symlink():
                    real = current.resolve(strict=False)
                    if not any(real == root or root in real.parents for root in roots):
                        raise HTTPException(
                            status_code=403,
                            detail={"code": "PATH_REJECTED", "message": "目标路径包含越界的符号链接"},
                        )
            if current.parent == current:
                break
            current = current.parent
        return resolved

    # -- 微信数据目录 ---------------------------------------------------
    def resolve_account(self) -> AccountInfo:
        """定位一个可读的账号目录。

        优先用配置里已解密目录（快、也不需要磁盘扫描），只有配置缺失时才
        回落到环境探测——探测会扫盘，绝不能在每次请求里重跑。
        """

        with self.reader_lock:
            if self.reader is not None and self.reader.account is not None:
                return self.reader.account
        cfg = self.store.get_config()
        decrypted = str(getattr(cfg, "decrypted_db_dir", "") or "")
        if decrypted:
            root = Path(decrypted)
            if root.is_dir():
                wechat_raw = str(getattr(cfg, "wechat_data_dir", "") or "")
                data_dir = Path(wechat_raw) if wechat_raw and Path(wechat_raw).is_dir() else root.parent
                return AccountInfo(
                    wxid=str(getattr(cfg, "my_wxid", "") or ""),
                    nickname=str(getattr(cfg, "my_nickname", "") or ""),
                    data_dir=data_dir,
                    db_dir=root,
                    is_current=True,
                    source="config",
                )
        result = discovery.EnvironmentDiscoverer().discover()
        if not result.wechat_accounts:
            raise ExporterError(
                ErrorCode.SOURCE_UNAVAILABLE,
                "未发现可用的数据库目录：请先在「数据源与解密」里填好解密输出目录",
            )
        return result.wechat_accounts[0]

    def get_reader(self) -> WeChatDbReader:
        with self.reader_lock:
            if self.reader is None:
                account = self.resolve_account()
                reader = WeChatDbReader()
                reader.open(Path(account.db_dir), account)
                self.reader = reader
            return self.reader

    def close(self) -> None:
        with contextlib.suppress(Exception):
            if self.reader is not None:
                self.reader.close()
        with contextlib.suppress(Exception):
            self.store.close()


# ---------------------------------------------------------------------------
# 错误映射
# ---------------------------------------------------------------------------
@asynccontextmanager
async def _lifespan(app: FastAPI):
    """进程退出时取消后台任务、关掉只读连接（不留半截任务）。"""

    try:
        yield
    finally:  # pragma: no cover - 由 uvicorn / TestClient 的上下文管理触发
        ctx = getattr(app.state, "ctx", None)
        if ctx is not None:
            for task in list(ctx.background_tasks):
                task.cancel()
            ctx.close()


def _error_response(exc: ExporterError) -> JSONResponse:
    payload = exc.to_api_dict()
    return JSONResponse(status_code=exc.http_status, content=payload)


def _http_detail(exc: ExporterError) -> HTTPException:
    return HTTPException(status_code=exc.http_status, detail=exc.to_api_dict()["error"])


# ---------------------------------------------------------------------------
# 应用工厂
# ---------------------------------------------------------------------------
def create_app(
    state_db_path: str | Path | None = None,
    session_token: str | None = None,
    export_root_allowlist: Iterable[str | Path] | None = None,
    *,
    token_required: bool | None = None,
) -> FastAPI:
    """创建 FastAPI 应用。

    :param state_db_path: 状态库路径，缺省为 ``<项目根>/data/exporter_state.db``
    :param session_token: 会话 token；``None`` 时自动生成 256-bit 随机 token
    :param export_root_allowlist: 允许打开/写入的导出根目录
    :param token_required: 是否强制校验 token（缺省：给了 token 就校验）
    """

    project_root = Path(__file__).resolve().parents[2]
    db_path = Path(state_db_path) if state_db_path else project_root / "data" / "exporter_state.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = ExportStateStore(db_path)
    store.initialize()

    if export_root_allowlist is None:
        default_exports = project_root / "exports"
        default_exports.mkdir(parents=True, exist_ok=True)
        resolved_allowlist = [default_exports]
    else:
        resolved_allowlist = [Path(p) for p in export_root_allowlist]

    token = session_token if session_token is not None else secrets.token_urlsafe(32)
    ctx = AppContext(
        state_db_path=db_path,
        store=store,
        token=token,
        export_root_allowlist=resolved_allowlist,
    )
    ctx.enforce_token = bool(token) if token_required is None else bool(token_required)  # type: ignore[attr-defined]

    app = FastAPI(
        title="WeChat AI Exporter",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )
    app.state.ctx = ctx
    app.state.pipeline = ExportPipeline(reader=_LazyReader(ctx), state=store)

    # -- 统一错误信封：{"error": {"code", "message", "details"}} ----------
    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """schema 422 也走统一信封，且**绝不回显调用方输入**（可能是密钥明文）。"""

        fields: list[dict[str, Any]] = []
        for item in exc.errors() or []:
            loc = item.get("loc") or ()
            fields.append(
                {
                    "loc": [str(part) for part in loc],
                    "type": str(item.get("type") or "value_error"),
                }
            )
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "请求参数结构不合法",
                    "details": {"fields": fields},
                }
            },
        )

    @app.exception_handler(HTTPException)
    async def _http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict) and "code" in detail:
            return JSONResponse(status_code=exc.status_code, content={"error": detail})
        fallback = "INTERNAL_ERROR" if exc.status_code >= 500 else "INVALID_ARGUMENT"
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": fallback, "message": str(detail), "details": {}}},
        )

    # -- Host/Origin 校验 ------------------------------------------------
    @app.middleware("http")
    async def _guard(request: Request, call_next):
        host = (request.headers.get("host") or "").split(":")[0].strip().lower()
        if host and host not in _LOOPBACK_HOSTS:
            return JSONResponse(
                status_code=403,
                content={"error": {"code": "FORBIDDEN", "message": "只允许 loopback Host", "details": {}}},
            )
        origin = request.headers.get("origin")
        if origin:
            # 畸形 Origin（坏端口、坏括号等）也一律 403，绝不让它冒成 500
            try:
                parsed = urlsplit(origin)
                origin_host = (parsed.hostname or "").lower()
            except ValueError:
                origin_host = ""
            if origin_host not in _LOOPBACK_HOSTS:
                return JSONResponse(
                    status_code=403,
                    content={"error": {"code": "FORBIDDEN", "message": "只允许 loopback Origin", "details": {}}},
                )
        try:
            return await call_next(request)
        except ExporterError as exc:
            return _error_response(exc)

    # -- token 校验 ------------------------------------------------------
    def _token_ok(candidate: str | None) -> bool:
        if not getattr(ctx, "enforce_token", True):
            return True
        if not candidate or not ctx.token:
            return False
        import hmac

        return hmac.compare_digest(candidate, ctx.token)

    def require_token(x_session_token: str | None = Header(default=None)) -> None:
        if not _token_ok(x_session_token):
            raise HTTPException(
                status_code=401,
                detail={"code": "UNAUTHENTICATED", "message": "缺少或无效的 X-Session-Token"},
            )

    def require_query_token(token: str | None = Query(default=None)) -> None:
        if not _token_ok(token):
            raise HTTPException(
                status_code=401,
                detail={"code": "UNAUTHENTICATED", "message": "缺少或无效的 token 参数"},
            )

    # -- 基础 ------------------------------------------------------------
    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "service": "wechat-ai-exporter", "version": "1.0.0"}

    @app.get("/api/env/discover", dependencies=[Depends(require_token)])
    def env_discover() -> dict[str, Any]:
        data = discovery.EnvironmentDiscoverer().discover().to_dict()
        roots = ctx.allowed_roots()
        data["default_export_root"] = str(roots[0]) if roots else ""
        return data

    @app.get("/api/env/native", dependencies=[Depends(require_token)])
    def env_native() -> dict[str, Any]:
        return {"native": zstd_helper.zstd_info(), "binaries": discovery.EnvironmentDiscoverer().discover().native.to_dict()}

    # -- 配置 ------------------------------------------------------------
    @app.get("/api/config", dependencies=[Depends(require_token)])
    def get_config() -> dict[str, Any]:
        cfg = ctx.store.get_config()
        raw = cfg.to_dict()
        presence = {f"has_{name}": bool(getattr(cfg, name, "")) for name in ("db_key", "image_xor_key", "image_aes_key", "aics_password")}
        return {"config": raw, "secrets": presence}

    def _apply_config(payload: dict[str, Any]) -> dict[str, Any]:
        """配置更新（PROJECT §6.2）：秘密字段必须显式替换 / 按字段清除。"""

        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail={"code": "VALIDATION_ERROR", "message": "配置必须是对象"})
        body = payload.get("patch") if set(payload.keys()) == {"patch"} else payload
        if not isinstance(body, dict):
            raise HTTPException(status_code=422, detail={"code": "VALIDATION_ERROR", "message": "配置必须是对象"})
        body = dict(body)

        # ① 显式替换开关：默认 False，明文密钥不写库
        raw_replace = body.pop("replace_secret", False)
        if isinstance(raw_replace, str):
            replace_secret = raw_replace.strip().lower() in {"1", "true", "yes", "on"}
        else:
            replace_secret = bool(raw_replace)

        # ② 按字段清除：只接受字段名列表，且必须在 allowlist 内
        raw_clear = body.pop("clear_secrets", None)
        clear_list: list[str] = []
        if raw_clear not in (None, False, [], ""):
            if raw_clear is True or isinstance(raw_clear, (str, int, float, dict)):
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "INVALID_ARGUMENT",
                        "message": "clear_secrets 必须是字段名列表（不支持 true）",
                    },
                )
            try:
                names = [str(item) for item in raw_clear]
            except TypeError:
                raise HTTPException(
                    status_code=400,
                    detail={"code": "INVALID_ARGUMENT", "message": "clear_secrets 必须是字段名列表"},
                ) from None
            invalid = [name for name in names if name not in SECRET_CONFIG_FIELDS]
            if invalid:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "INVALID_ARGUMENT",
                        "message": f"clear_secrets 含未知字段：{', '.join(sorted(invalid))}",
                        "fields": sorted(invalid),
                    },
                )
            clear_list = names

        # ③ 秘密字段：掩码/空/缺省 → 保持原值；明文但未 replace_secret → 也保持原值
        for name in SECRET_CONFIG_FIELDS:
            if name not in body:
                continue
            value = body.get(name)
            text = "" if value is None else str(value)
            if not text.strip() or is_masked_placeholder(text):
                body.pop(name, None)
                continue
            if not replace_secret:
                body.pop(name, None)

        if clear_list:
            body["clear_secrets"] = clear_list

        try:
            cfg = ctx.store.update_config(body)
        except ExporterError as exc:
            raise _http_detail(exc) from None
        return {"config": cfg.to_dict()}

    @app.post("/api/config", dependencies=[Depends(require_token)])
    def post_config(body: dict[str, Any]) -> dict[str, Any]:
        return _apply_config(body)

    @app.put("/api/config", dependencies=[Depends(require_token)])
    def put_config(body: dict[str, Any]) -> dict[str, Any]:
        return _apply_config(body)

    # -- 密钥提取（后台线程 + SSE） ---------------------------------------
    @app.post("/api/key/extract", status_code=202, dependencies=[Depends(require_token)])
    async def key_extract(body: KeyExtractBody) -> dict[str, Any]:
        track = ctx.hub.create("key")

        async def _run() -> None:
            def _worker() -> None:
                try:
                    extractor = wx_key.WxKeyExtractor()
                    result = extractor.extract(
                        target_pid=body.target_pid,
                        timeout_seconds=body.timeout_seconds,
                        progress=lambda stage, _level: ctx.hub.publish(track.task_id, "progress", phase=stage),
                    )
                    if result.key_hex:
                        ctx.store.update_config({"db_key": result.key_hex})
                    ctx.hub.publish(
                        track.task_id,
                        "completed",
                        phase="done",
                        counters={"has_key": bool(result.key_hex), "target_pid": result.target_pid},
                    )
                    track.result = result.to_safe_dict()
                except ExporterError as exc:
                    ctx.hub.publish(track.task_id, "error", phase="failed", error=exc.to_api_dict()["error"])
                except Exception:  # noqa: BLE001
                    ctx.hub.publish(
                        track.task_id,
                        "error",
                        phase="failed",
                        error={"code": "INTERNAL_ERROR", "message": "密钥提取失败"},
                    )

            await asyncio.to_thread(_worker)

        task = asyncio.create_task(_run())
        ctx.background_tasks.add(task)
        task.add_done_callback(ctx.background_tasks.discard)
        return {"task_id": track.task_id, "events_url": f"/api/key/extract/{track.task_id}/events"}

    @app.get("/api/key/extract/{task_id}/events")
    async def key_events(task_id: str, request: Request, token: str | None = Query(default=None)):
        if not _token_ok(token):
            raise HTTPException(status_code=401, detail={"code": "UNAUTHENTICATED", "message": "缺少或无效的 token 参数"})
        if ctx.hub.get(task_id) is None:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "任务不存在"})
        last_id = _last_event_id(request)
        return StreamingResponse(
            _stream_track(ctx.hub, task_id, last_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    def _check_source_dir(raw_path: str) -> Path:
        """校验只读微信源数据目录：必须为本机已存在目录，拒绝 UNC 网络路径与符号链接。"""
        text = (raw_path or "").strip()
        if not text:
            raise ExporterError(ErrorCode.INVALID_ARGUMENT, "请先选择或填写微信数据目录（源）")
        if text.startswith("\\\\") or text.startswith("//"):
            raise ExporterError(ErrorCode.PATH_REJECTED, "不允许读取网络/UNC 路径作为源目录")
        cand = Path(text)
        if cand.is_symlink():
            raise ExporterError(ErrorCode.PATH_REJECTED, "不允许符号链接作为源目录")
        if not cand.exists() or not cand.is_dir():
            raise ExporterError(ErrorCode.NOT_FOUND, "微信数据目录不存在，请检查路径")
        resolved = cand.resolve()
        # 如果用户选的是 xwechat_files 根且其下恰好只有一个含 db_storage 的账号目录，自动下钻
        if not (resolved / "db_storage").is_dir():
            acct_dirs = [
                sub for sub in sorted(resolved.iterdir())
                if sub.is_dir() and not sub.is_symlink() and (sub / "db_storage").is_dir()
            ]
            if len(acct_dirs) == 1:
                resolved = acct_dirs[0].resolve()
        return resolved

    # -- 解密任务 ---------------------------------------------------------
    @app.post("/api/decrypt/run", status_code=202, dependencies=[Depends(require_token)])
    async def decrypt_run(body: DecryptRunBody) -> dict[str, Any]:
        source = _check_source_dir(body.source_dir)
        out_raw = (body.output_dir or "").strip()
        if not out_raw:
            roots = ctx.allowed_roots()
            if roots:
                out_raw = str(roots[0] / "decrypted" / source.name)
        target = ctx.check_path_allowed(out_raw, must_exist=False)
        hex_key = (body.hex_key or "").strip() or (ctx.store.get_config().db_key or "")
        if not hex_key:
            raise HTTPException(status_code=422, detail={"code": "KEY_INVALID", "message": "缺少 64 位数据库密钥，请先完成第 2 步提取或填写密钥"})
        track = ctx.hub.create("decrypt")

        def _worker() -> None:
            try:
                client = go_decrypt.GoDecryptor()
                ctx.hub.publish(track.task_id, "progress", phase="decrypting", counters={"processed": 0, "total": 0})
                batch = client.batch_decrypt(
                    source,
                    target,
                    hex_key,
                    progress_cb=lambda idx, total, _rel, status: ctx.hub.publish(
                        track.task_id,
                        "progress",
                        phase="decrypting",
                        counters={
                            "processed": int(idx),
                            "total": int(total),
                            "status": str(status),
                        },
                    ),
                )
                batch_dict = (
                    batch if isinstance(batch, dict)
                    else (batch.to_dict() if hasattr(batch, "to_dict") else {"decrypted": int(getattr(batch, "decrypted", 0) or 0)})
                )
                track.result = {
                    "total": int(batch_dict.get("total", 0) or 0),
                    "decrypted": int(batch_dict.get("decrypted", 0) or 0),
                    "skipped": int(batch_dict.get("skipped", 0) or 0),
                    "failed": int(batch_dict.get("failed", 0) or 0),
                }
                if track.result["total"] > 0 and track.result["decrypted"] == 0 and track.result["skipped"] == 0 and track.result["failed"] > 0:
                    ctx.hub.publish(
                        track.task_id,
                        "error",
                        phase="failed",
                        error={"code": "DECRYPT_FAILED", "message": "所有数据库均未解密成功，请核对 64 位密钥是否正确或确认文件未被独占锁定"},
                    )
                    return
                # 自动保存已解密目录与账号信息，便于立即切到「会话筛选与预览」
                cfg_patch: dict[str, Any] = {
                    "data_mode": "decrypted_dir",
                    "wechat_data_dir": str(source),
                    "decrypted_db_dir": str(target),
                }
                if source.name and source.name.lower() not in ("xwechat_files", "db_storage"):
                    cfg_patch["my_wxid"] = source.name
                ctx.store.update_config(cfg_patch)
                with ctx.reader_lock:
                    if ctx.reader is not None:
                        with contextlib.suppress(Exception):
                            ctx.reader.close()
                        ctx.reader = None
                ctx.hub.publish(track.task_id, "completed", phase="done", counters=track.result)
            except ExporterError as exc:
                ctx.hub.publish(track.task_id, "error", phase="failed", error=exc.to_api_dict()["error"])
            except Exception:  # noqa: BLE001
                ctx.hub.publish(
                    track.task_id, "error", phase="failed", error={"code": "DECRYPT_FAILED", "message": "解密失败，请核对密钥与微信数据目录"}
                )

        task = asyncio.create_task(asyncio.to_thread(_worker))
        ctx.background_tasks.add(task)
        task.add_done_callback(ctx.background_tasks.discard)
        return {"task_id": track.task_id, "events_url": f"/api/decrypt/tasks/{track.task_id}/events"}

    @app.get("/api/decrypt/tasks/{task_id}/events")
    async def decrypt_events(task_id: str, request: Request, token: str | None = Query(default=None)):
        if not _token_ok(token):
            raise HTTPException(status_code=401, detail={"code": "UNAUTHENTICATED", "message": "缺少或无效的 token 参数"})
        if ctx.hub.get(task_id) is None:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "任务不存在"})
        return StreamingResponse(
            _stream_track(ctx.hub, task_id, _last_event_id(request)),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # -- 会话 ------------------------------------------------------------
    @app.get("/api/sessions", dependencies=[Depends(require_token)])
    def list_sessions(search: str = "", kind: str = "all", limit: int = 200) -> dict[str, Any]:
        reader = ctx.get_reader()
        sessions = reader.list_sessions({"search": search, "kind": kind})
        cursors: dict[str, dict[str, Any]] = {}
        with contextlib.suppress(Exception):
            for row in ctx.store.list_cursors():
                cursors[str(row.get("session_id"))] = row
        out: list[dict[str, Any]] = []
        for item in sessions[: max(0, min(limit, 1000))]:
            payload = item.to_dict() if hasattr(item, "to_dict") else dict(item.__dict__)
            payload["last_exported_at"] = (cursors.get(item.username) or {}).get("updated_at")
            out.append(payload)
        return {"sessions": out, "total": len(sessions)}

    @app.get("/api/sessions/{session_id}/messages", dependencies=[Depends(require_token)])
    def session_messages(
        session_id: str,
        limit: int = 100,
        offset: int = 0,
        search: str = "",
        mask_pii: bool = False,
    ) -> dict[str, Any]:
        return _session_preview(
            ctx,
            session_id,
            limit=limit,
            offset=offset,
            search=search,
            mask_pii=mask_pii,
        )

    @app.post("/api/sessions/{session_id}/preview", dependencies=[Depends(require_token)])
    def session_preview(session_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        return _session_preview(
            ctx,
            session_id,
            limit=int(body.get("limit", 100) or 100),
            offset=int(body.get("offset", 0) or 0),
            search=str(body.get("search") or ""),
            want_pairs=bool(body.get("style_pairs", True)),
            mask_pii=bool(body.get("mask_pii", False)),
        )

    # -- 导出任务 ---------------------------------------------------------
    @app.post("/api/export/tasks", status_code=202, dependencies=[Depends(require_token)])
    def create_export(body: dict[str, Any]) -> dict[str, Any]:
        try:
            request = ExportRequest.from_dict(body or {})
        except ExporterError as exc:
            raise _http_detail(exc) from None
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail={"code": "VALIDATION_ERROR", "message": "导出参数格式非法"})
        if not request.session_ids:
            raise HTTPException(status_code=422, detail={"code": "VALIDATION_ERROR", "message": "至少选择一个会话"})
        if not request.formats:
            raise HTTPException(status_code=422, detail={"code": "VALIDATION_ERROR", "message": "至少选择一种导出格式"})
        ctx.check_path_allowed(request.export_dir, must_exist=False)
        task_id = app.state.pipeline.start_background(request)
        return {
            "task_id": task_id,
            "status": "accepted",
            "events_url": f"/api/export/tasks/{task_id}/events",
        }

    @app.get("/api/export/tasks/{task_id}", dependencies=[Depends(require_token)])
    def export_status(task_id: str) -> dict[str, Any]:
        status = app.state.pipeline.get_status(task_id)
        if status is None:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "任务不存在"})
        return {"task": status}

    @app.get("/api/export/tasks/{task_id}/events")
    async def export_events(task_id: str, request: Request, token: str | None = Query(default=None)):
        if not _token_ok(token):
            raise HTTPException(status_code=401, detail={"code": "UNAUTHENTICATED", "message": "缺少或无效的 token 参数"})
        if app.state.pipeline.get_status(task_id) is None:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "任务不存在"})
        return StreamingResponse(
            _stream_pipeline(app.state.pipeline, task_id, _last_event_id(request)),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/export/tasks/{task_id}/cancel", dependencies=[Depends(require_token)])
    def cancel_export(task_id: str) -> dict[str, Any]:
        status = app.state.pipeline.get_status(task_id)
        if status is None:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "任务不存在"})
        current = str(status.get("status") or "")
        if current in _TERMINAL_STATUSES:
            raise HTTPException(status_code=409, detail={"code": "CONFLICT", "message": f"任务已是终态（{current}）"})
        accepted = app.state.pipeline.cancel(task_id)
        if not accepted:
            # 取消被拒（例如正好处在最后一段不可中断的提交态）：如实回报当前状态，
            # 不能继续声称 "cancelling"，否则前端会一直转圈等一个不会到来的取消。
            latest = app.state.pipeline.get_status(task_id) or status
            return {"accepted": False, "status": str(latest.get("status") or current)}
        return {"accepted": True, "status": "cancelling"}

    @app.get("/api/export/history", dependencies=[Depends(require_token)])
    def export_history(limit: int = 50) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            cursor = ctx.store.conn.execute(
                "SELECT task_id, status, sessions_total, messages_exported, export_dir, updated_at FROM export_tasks ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            )
            rows = [dict(item) for item in cursor.fetchall()]
        return {"tasks": rows}

    @app.delete("/api/export/cursors", dependencies=[Depends(require_token)])
    def clear_cursors() -> dict[str, Any]:
        with ctx.store.conn:
            deleted = ctx.store.conn.execute("DELETE FROM export_cursors").rowcount
        return {"deleted": int(deleted or 0)}

    # -- AI 客服直推 ------------------------------------------------------
    def _push_client(body_base: str | None, account_id: str | None, password: str | None) -> AiCsPusher:
        cfg = ctx.store.get_config()
        base = (body_base or cfg.aics_base_url or "").strip()
        if not base:
            raise HTTPException(status_code=400, detail={"code": "INVALID_ARGUMENT", "message": "缺少 AI 客服地址"})
        try:
            validate_base_url(base)
        except ExporterError as exc:
            raise _http_detail(exc) from None
        return AiCsPusher(
            base_url=base,
            account_id=(account_id if account_id is not None else cfg.aics_account_id) or "",
            password=(password if password else cfg.aics_password) or "",
        )

    @app.post("/api/aics/test", dependencies=[Depends(require_token)])
    def aics_test(body: AicsTestBody | None = None) -> dict[str, Any]:
        body = body or AicsTestBody()
        pusher = _push_client(body.base_url, body.account_id, body.password)
        try:
            result = pusher.test_connection()
        except PushError as exc:
            return _error_response(exc)
        finally:
            with contextlib.suppress(Exception):
                pusher.close()
        return {"ok": True, "result": result.to_dict() if hasattr(result, "to_dict") else {"reachable": True}}

    @app.post("/api/aics/push", dependencies=[Depends(require_token)])
    def aics_push(body: AicsPushBody) -> dict[str, Any]:
        pusher = _push_client(body.base_url, body.account_id, body.password)
        reader = ctx.get_reader()
        pushed: list[dict[str, Any]] = []
        try:
            for session_id in body.session_ids:
                session = reader.get_session(session_id)
                if session is None:
                    raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": f"会话不存在：{session_id}"})
                messages = list(reader.iter_messages(session_id, filters=MessageFilter(exclude_system=True)))
                result = pusher.push_session(session, messages, mask_pii=body.mask_pii)
                pushed.append(result.to_dict() if hasattr(result, "to_dict") else {"contact_id": session.username})
        except PushError as exc:
            return _error_response(exc)
        finally:
            with contextlib.suppress(Exception):
                pusher.close()
        return {"ok": True, "sessions": pushed}

    # -- 系统 ------------------------------------------------------------
    @app.post("/api/system/open-path", dependencies=[Depends(require_token)])
    def open_path(body: OpenPathBody) -> dict[str, Any]:
        target = ctx.check_path_allowed(body.path, must_exist=True)
        opened = _open_in_explorer(target)
        if not opened:
            raise HTTPException(status_code=500, detail={"code": "INTERNAL_ERROR", "message": "无法打开该路径"})
        return {"ok": True, "opened": str(target)}

    # -- 静态资源 --------------------------------------------------------
    @app.get("/", include_in_schema=False)
    def index() -> Any:
        html = _render_index(ctx.token)
        if html is None:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "未找到前端页面"})
        return _HTMLResponse(html)

    if WEB_DIR.is_dir():
        app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")

    return app


_HTMLResponse = HTMLResponse


def _render_index(token: str) -> str | None:
    """读取前端首页并把本次会话 token 注入 meta 标签。

    token 只在本机 loopback 页面里出现（不进 URL、不进日志），供前端以
    ``X-Session-Token`` 头调用 REST、以 ``?token=`` 建立 SSE。
    """

    index_path = WEB_DIR / "index.html"
    if not index_path.is_file():
        return None
    html = index_path.read_text(encoding="utf-8")
    meta = f'<meta name="session-token" content="{_escape_attr(token)}" />'
    if '<meta name="session-token"' in html:
        return html
    return html.replace("<head>", f"<head>\n    {meta}", 1)


def _escape_attr(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _last_event_id(request: Request) -> int:
    raw = request.headers.get("last-event-id") or request.query_params.get("last_event_id") or "0"
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _open_in_explorer(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:  # pragma: no cover
            import subprocess
            import sys

            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen([opener, str(path)])
        return True
    except OSError:
        return False


def _session_preview(
    ctx: AppContext,
    session_id: str,
    *,
    limit: int = 100,
    offset: int = 0,
    search: str = "",
    want_pairs: bool = True,
    mask_pii: bool = False,
) -> dict[str, Any]:
    reader = ctx.get_reader()
    session = reader.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "会话不存在"})
    limit = max(1, min(int(limit), 500))
    filters = None
    if search:
        # MessageFilter 没有自由文本槽位，用"包含关键词"近似预览搜索
        filters = MessageFilter(include_keywords=[search])
    messages = list(reader.iter_messages(session_id, filters=filters))
    total = len(messages)
    page = messages[offset : offset + limit]
    view_session = session
    view_page = page
    if mask_pii:
        # 预览也支持脱敏：UI 里给用户看一眼"导出后长什么样"，不落任何副本。
        from app.core.export.ai_style_processor import AiStyleProcessor

        processor = AiStyleProcessor(mask_pii=True)
        view_session = replace(
            session,
            username=processor.mask_identifier(session.username or ""),
            display_name=processor.mask_text(session.display_name or ""),
            nick_name=processor.mask_text(session.nick_name or ""),
            remark=processor.mask_text(session.remark or ""),
            last_summary=processor.mask_text(session.last_summary or ""),
        )
        view_page = [
            replace(
                item,
                content=processor.mask_text(item.content or ""),
                sender_name=processor.mask_text(item.sender_name or ""),
                sender_wxid=processor.mask_identifier(item.sender_wxid or ""),
                session_id=processor.mask_identifier(item.session_id or ""),
                quoted_sender=processor.mask_text(item.quoted_sender or ""),
                quoted_content=processor.mask_text(item.quoted_content or ""),
            )
            for item in page
        ]
    payload = [item.to_export_dict(is_group=view_session.is_group) for item in view_page]
    attachments = [
        {"message_id": item.external_message_id, **(item.attachment.to_dict() if item.attachment else {})}
        for item in view_page
        if item.attachment
    ]
    pairs: list[dict[str, Any]] = []
    if want_pairs:
        from app.core.export.ai_style_processor import AiStyleProcessor

        processor = AiStyleProcessor()
        result = processor.process(messages, view_session)
        pairs = [pair.to_dict() if hasattr(pair, "to_dict") else dict(pair.__dict__) for pair in result.pairs[:20]]
    return {
        "session": session.to_dict() if hasattr(session, "to_dict") else dict(session.__dict__),
        "messages": payload,
        "attachments": attachments,
        "style_pairs": pairs,
        "pagination": {"limit": limit, "offset": offset, "total": total},
    }


class _LazyReader:
    """把 :class:`AppContext` 的懒加载 reader 适配成管线需要的接口。"""

    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx

    @property
    def account(self) -> Any:  # pragma: no cover - 仅管线内部使用
        return self._ctx.get_reader().account

    def list_sessions(self, filter: Any = None) -> Any:  # noqa: A002
        return self._ctx.get_reader().list_sessions(filter)

    def iter_messages(self, session_id: str, filters: Any = None, after: Any = None, batch_size: int = 1000) -> Any:
        return self._ctx.get_reader().iter_messages(session_id, filters=filters, after=after, batch_size=batch_size)

    def count_messages(self, session_id: str, filters: Any = None) -> int:
        return self._ctx.get_reader().count_messages(session_id, filters=filters)

    def get_session(self, session_id: str) -> Any:
        return self._ctx.get_reader().get_session(session_id)


__all__ = ["create_app", "TaskHub", "AppContext"]

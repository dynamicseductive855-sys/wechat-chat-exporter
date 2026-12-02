"""Export orchestration: per-session task pipeline + cancellable progress events.

The one invariant that matters most (PROJECT.md §4.1): a session cursor is advanced only
after every artifact for that session has been written *and* the optional push succeeded,
and never after a cancellation.  A failure therefore re-exports the same slice next time,
which is safe because the downstream import is idempotent on the dedup tuple.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable, Sequence

from app.core.export.ai_style_processor import AiStyleProcessor
from app.core.export.ai_cs_pusher import AiCsPusher
from app.core.export.attachment_archiver import (
    AttachmentArchiver,
    ArchiverError,
    sanitize_segment,
)
from app.core.export.formatters import (
    FORMAT_EXTENSIONS,
    ExportArtifact,
    ExportContext,
    atomic_write_bytes,
    build_formatter,
    extension_for,
)
from app.core.wechat.models import (
    ChatMessage,
    ChatSession,
    ErrorCode,
    ExportRequest,
    ExportTaskResult,
    ExporterError,
    ProgressEvent,
)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class PipelineError(ExporterError):
    def __init__(self, message: str, code: ErrorCode = ErrorCode.INTERNAL_ERROR) -> None:
        super().__init__(code, message)


@dataclass
class _TaskState:
    task_id: str
    cancel: threading.Event = field(default_factory=threading.Event)
    events: list[ProgressEvent] = field(default_factory=list)
    sequence: int = 0
    result: ExportTaskResult | None = None
    thread: threading.Thread | None = None
    done: bool = False
    cond: threading.Condition = field(default_factory=threading.Condition)
    #: Guards the two flags below only. It is *never* held across the SQLite
    #: commit, so :meth:`TaskManager.cancel` can answer immediately (R4 P1-7).
    state_lock: threading.RLock = field(default_factory=threading.RLock)
    #: True from "we are about to move the cursor" until the commit returns.
    committing: bool = False
    #: True once the task has reached a terminal state (cancel is then a no-op).
    terminal: bool = False

    @property
    def commit_lock(self) -> threading.RLock:
        """Backwards-compatible alias for :attr:`state_lock`."""
        return self.state_lock

    def next_event(self, phase: str, event_type: str = "progress", **kwargs: Any) -> ProgressEvent:
        self.sequence += 1
        event = ProgressEvent(
            task_id=self.task_id,
            sequence=self.sequence,
            phase=phase,
            event_type=event_type,  # type: ignore[arg-type]
            **kwargs,
        )
        with self.cond:
            self.events.append(event)
            self.cond.notify_all()
        return event


class TaskManager:
    """In-memory task registry: background threads, cancellation, event replay."""

    def __init__(self) -> None:
        self._tasks: dict[str, _TaskState] = {}
        self._lock = threading.RLock()

    def create(self, task_id: str | None = None) -> _TaskState:
        ident = task_id or uuid.uuid4().hex
        state = _TaskState(task_id=ident)
        with self._lock:
            self._tasks[ident] = state
        return state

    def get(self, task_id: str) -> _TaskState | None:
        with self._lock:
            return self._tasks.get(task_id)

    def run_background(self, task_id: str, target: Callable[[_TaskState], None]) -> str:
        state = self.create(task_id)

        def _runner() -> None:
            try:
                target(state)
            finally:
                with state.state_lock:
                    state.terminal = True
                with state.cond:
                    state.done = True
                    state.cond.notify_all()

        thread = threading.Thread(target=_runner, name=f"wxexport-{state.task_id}", daemon=True)
        state.thread = thread
        thread.start()
        return state.task_id

    def run_inline(self, task_id: str, target: Callable[[_TaskState], None]) -> str:
        state = self.create(task_id)
        try:
            target(state)
        finally:
            with state.state_lock:
                state.terminal = True
            state.done = True
        return state.task_id

    def cancel(self, task_id: str) -> bool:
        state = self.get(task_id)
        if state is None or state.done:
            return False
        # R4 P1-7：只用"快速状态锁"判一次标志位就返回，绝不等待正在进行的
        # 游标提交。旧实现把 cancel() 排在提交锁上，提交耗时长时会阻塞接口，
        # 释放后再返回 True —— 那就是"回了已取消、游标其实已推进"的自相矛盾。
        with state.state_lock:
            if state.committing or state.terminal:
                return False
            state.cancel.set()
        return True

    def is_cancelled(self, task_id: str) -> bool:
        state = self.get(task_id)
        return bool(state and state.cancel.is_set())

    def status(self, task_id: str) -> dict[str, Any] | None:
        state = self.get(task_id)
        if state is None:
            return None
        if state.result is not None:
            return state.result.to_dict()
        return {
            "task_id": task_id,
            "status": "running" if not state.done else "completed",
            "phase": state.events[-1].phase if state.events else "init",
            "events": [e.to_dict() for e in state.events],
        }

    # -- event streaming ------------------------------------------------------

    def replay(self, task_id: str, last_event_id: int | None = None) -> list[ProgressEvent]:
        state = self.get(task_id)
        if state is None:
            return []
        with state.cond:
            events = list(state.events)
        if last_event_id is None:
            return events
        return [e for e in events if e.sequence > int(last_event_id)]

    async def subscribe(
        self,
        task_id: str,
        last_event_id: int | None = None,
        poll_interval: float = 0.05,
        timeout: float = 600.0,
    ) -> AsyncIterator[ProgressEvent]:
        """Yield events (in sequence order) until the task reaches a terminal state."""
        state = self.get(task_id)
        if state is None:
            return
        cursor = int(last_event_id or 0)
        deadline = time.monotonic() + timeout
        while True:
            pending = [e for e in state.events if e.sequence > cursor]
            for event in pending:
                cursor = event.sequence
                yield event
                if event.event_type in ("completed", "cancelled", "error"):
                    return
            if state.done and not pending:
                return
            if time.monotonic() > deadline:
                return
            await asyncio.sleep(poll_interval)


class ExportPipeline:
    """Drive one export request over a decrypted WeChat account."""

    def __init__(
        self,
        reader: Any,
        resolver: Any = None,
        processor: AiStyleProcessor | None = None,
        formatters: dict[str, Any] | None = None,
        archiver: AttachmentArchiver | None = None,
        state: Any = None,
        pusher: Any = None,
        task_manager: TaskManager | None = None,
    ) -> None:
        self.reader = reader
        self.resolver = resolver
        self.processor = processor or AiStyleProcessor()
        self.formatters = formatters or {}
        self.archiver = archiver
        self.state = state
        self.pusher = pusher
        self.tasks = task_manager or TaskManager()

    # -- public api -----------------------------------------------------------

    def start(self, request: ExportRequest) -> ExportTaskResult:
        """Run a request synchronously and return its final result."""
        result_box: list[ExportTaskResult] = []

        def _run(state: _TaskState) -> None:
            result_box.append(self._run(request, state))

        task_id = self.tasks.run_inline(uuid.uuid4().hex, _run)
        state = self.tasks.get(task_id)
        if result_box:
            result = result_box[0]
        else:  # pragma: no cover - defensive
            result = ExportTaskResult(task_id=task_id, status="failed")
        if state is not None:
            state.result = result
        self._record(result)
        return result

    def start_background(self, request: ExportRequest, task_id: str | None = None) -> str:
        ident = task_id or uuid.uuid4().hex

        def _run(state: _TaskState) -> None:
            state.result = self._run(request, state)
            self._record(state.result)

        return self.tasks.run_background(ident, _run)

    def cancel(self, task_id: str) -> bool:
        cancelled = self.tasks.cancel(task_id)
        if cancelled and self.state is not None and hasattr(self.state, "cancel_task"):
            try:
                self.state.cancel_task(task_id)
            except Exception:  # pragma: no cover - best effort
                pass
        return cancelled

    def get_status(self, task_id: str) -> dict[str, Any] | None:
        return self.tasks.status(task_id)

    def subscribe(self, task_id: str, last_event_id: int | None = None) -> AsyncIterator[ProgressEvent]:
        return self.tasks.subscribe(task_id, last_event_id)

    # -- implementation -------------------------------------------------------

    def _record(self, result: ExportTaskResult) -> None:
        if self.state is not None and hasattr(self.state, "record_task"):
            try:
                self.state.record_task(result)
            except Exception:  # pragma: no cover - state failures must not mask result
                pass

    def _run(self, request: ExportRequest, task: _TaskState) -> ExportTaskResult:
        started = _now_iso()
        result = ExportTaskResult(
            task_id=task.task_id,
            status="running",
            export_dir=request.export_dir,
            started_at=started,
        )
        export_root = Path(request.export_dir or "")
        if not request.export_dir:
            result.status = "failed"
            result.add_error(ErrorCode.INVALID_ARGUMENT, "未指定导出目录")
            result.finished_at = _now_iso()
            return result
        export_root.mkdir(parents=True, exist_ok=True)

        sessions = self._select_sessions(request)
        result.sessions_total = len(sessions)
        task.next_event("scan", sessions_total=len(sessions), counters={"sessions": len(sessions)})

        # R6 生产接线：routes/CLI 只传 reader+state，过去因此走进"archiver is None"
        # 的早退分支，附件一条都不归档。这里按本次任务从配置**就地装配**需要的组件，
        # 且只作为 _run 的局部变量 —— 决不回写 self.*，否则并发跑两个不同导出目录的
        # 任务会互相踩对方的 export_root。
        config: Any = None
        if self.state is not None and hasattr(self.state, "get_config"):
            try:
                config = self.state.get_config()
            except Exception:  # pragma: no cover - 配置坏了也不该让导出整体失败
                config = None

        resolver = self.resolver
        archiver = self.archiver
        pusher = self.pusher
        owned_pusher = False
        if config is not None:
            if resolver is None:
                resolver = self._build_resolver(config)
            if archiver is None:
                archiver = AttachmentArchiver(
                    export_root=export_root,
                    state=self.state,
                    resolver=resolver,
                    xor_key=getattr(config, "image_xor_key", None) or None,
                    aes_key=getattr(config, "image_aes_key", None) or None,
                )
            if request.push_to_aics and pusher is None:
                base_url = getattr(config, "aics_base_url", "") or ""
                if base_url:
                    pusher = AiCsPusher(
                        base_url=base_url,
                        account_id=getattr(config, "aics_account_id", "") or "",
                        password=getattr(config, "aics_password", "") or "",
                    )
                    owned_pusher = True

        style_pairs_box: list[Any] = []
        try:
            self._drive_sessions(
                request,
                task,
                result,
                export_root,
                sessions,
                archiver,
                resolver,
                pusher,
                style_pairs_box,
            )
        finally:
            if owned_pusher and pusher is not None:
                try:
                    pusher.close()
                except Exception:  # pragma: no cover - 关闭失败不影响导出结果
                    pass

        # 学习对是"每任务一份"的数据集文件：多会话各写一份同名文件会让下游与验收
        # 取到哪一份变成文件系统顺序的运气，因此统一在任务级聚合后写一次。
        if style_pairs_box and any(
            (fmt or "").strip().lower() in ("style_jsonl", "jsonl") for fmt in request.formats
        ):
            self._write_style_pairs(export_root, style_pairs_box, result)

        if result.status == "running":
            result.status = "completed"
        result.finished_at = _now_iso()
        if result.status == "completed":
            task.next_event("completed", "completed", counters={"messages": result.messages_exported})
        elif result.status == "cancelled":
            task.next_event("cancelled", "cancelled", counters={"messages": result.messages_exported})
        else:
            task.next_event("error", "error", counters={"messages": result.messages_exported})
        return result

    def _select_sessions(self, request: ExportRequest) -> list[ChatSession]:
        all_sessions = {s.username: s for s in self.reader.list_sessions()}
        if not request.session_ids:
            return list(all_sessions.values())
        selected: list[ChatSession] = []
        for session_id in request.session_ids:
            session = all_sessions.get(session_id)
            if session is not None:
                selected.append(session)
        return selected

    @staticmethod
    def _build_resolver(config: Any) -> Any:
        """按配置就地装配 ``AttachmentResolver``（索引失败不阻断导出）。"""
        from app.core.wechat.attachment_resolver import AttachmentResolver

        account_dir = getattr(config, "wechat_data_dir", "") or None
        db_dir = getattr(config, "decrypted_db_dir", "") or None
        resolver = AttachmentResolver(account_dir=account_dir, db_dir=db_dir)
        if account_dir:
            try:
                resolver.build_index()
            except Exception:  # pragma: no cover - 索引是加速手段，失败退回逐条查找
                pass
        return resolver

    def _write_style_pairs(
        self,
        export_root: Path,
        pairs: Sequence[Any],
        result: ExportTaskResult,
    ) -> None:
        """把本任务所有会话的学习对写到 ``<export_root>/style_pairs.jsonl``。"""
        lines: list[str] = []
        for pair in pairs:
            lines.append(
                json.dumps(
                    {
                        "question": pair.question,
                        "answer": pair.answer,
                        "session_name": pair.session_name or pair.contact_id,
                        "contact_id": pair.contact_id,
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
        target = export_root / "style_pairs.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        digest, written = atomic_write_bytes(target, body.encode("utf-8"))
        result.artifacts.append(
            ExportArtifact(
                path=str(target),
                format="style_jsonl",
                record_count=len(pairs),
                sha256=digest,
                bytes_written=written,
            )
        )
        result.output_files.append(str(target))

    def _drive_sessions(
        self,
        request: ExportRequest,
        task: _TaskState,
        result: ExportTaskResult,
        export_root: Path,
        sessions: Sequence[ChatSession],
        archiver: Any,
        resolver: Any,
        pusher: Any,
        style_pairs_box: list[Any] | None = None,
    ) -> None:
        for index, session in enumerate(sessions):
            if task.cancel.is_set():
                result.status = "cancelled"
                task.next_event("cancelled", "cancelled", current_session_id=session.username)
                break
            try:
                self._export_one(
                    session,
                    request,
                    task,
                    result,
                    export_root,
                    archiver,
                    resolver,
                    pusher,
                    style_pairs_box,
                    is_last=index == len(sessions) - 1,
                )
                result.sessions_done += 1
            except ExporterError as exc:
                if str(exc.code) in {str(ErrorCode.CANCELLED), ErrorCode.CANCELLED.value}:
                    # A cancel raised inside the session loop is a normal stop, not a failure;
                    # the session cursor is left untouched so the next run resumes it.
                    result.status = "cancelled"
                    task.next_event("cancelled", "cancelled", current_session_id=session.username)
                    break
                result.add_error(exc.code, exc.message, session_id=session.username)
                result.status = "failed"
                task.next_event(
                    "error",
                    "error",
                    current_session_id=session.username,
                    error={"code": str(exc.code), "message": exc.message},
                )
            except Exception as exc:  # pragma: no cover - unexpected bug
                result.add_error(ErrorCode.INTERNAL_ERROR, f"导出会话时发生异常：{type(exc).__name__}")
                result.status = "failed"
                task.next_event(
                    "error",
                    "error",
                    current_session_id=session.username,
                    error={"code": str(ErrorCode.INTERNAL_ERROR), "message": type(exc).__name__},
                )

    def _export_one(
        self,
        session: ChatSession,
        request: ExportRequest,
        task: _TaskState,
        result: ExportTaskResult,
        export_root: Path,
        archiver: Any = None,
        resolver: Any = None,
        pusher: Any = None,
        style_pairs_box: list[Any] | None = None,
        is_last: bool = False,
    ) -> None:
        task.next_event(
            "session",
            current_session_id=session.username,
            sessions_done=result.sessions_done,
            sessions_total=result.sessions_total,
        )

        cursor = None
        if request.incremental and self.state is not None and hasattr(self.state, "get_cursor"):
            cursor = self.state.get_cursor(request.profile_id, self._account_wxid(), session.username)

        messages: list[ChatMessage] = list(
            self.reader.iter_messages(session.username, request.filters, after=cursor)
        )
        if task.cancel.is_set():
            raise ExporterError(ErrorCode.CANCELLED, "任务已取消")
        if not messages:
            task.next_event("session_skip", current_session_id=session.username, counters={"empty": 1})
            return

        # 每个任务用自己的处理器实例：mask_pii / merge_window / filter_injection 都是
        # 请求级参数，共享一个默认实例会让并发的两次导出互相污染。
        processor = self._make_processor(request)
        # R4 P1-2：会话头（昵称/备注/显示名）也要跟着脱敏，下游的话术对
        # session_name、归档目录名、manifest 的 session_name 全部取自这里。
        masked_session = self._masked_session(session, processor, request)
        processed = processor.process(messages, masked_session)
        learning = processed.messages  # 学习对与推送用：已过滤占位符/注入样本
        pairs = processed.pairs

        # 普通格式与附件归档消费**完整源消息**（按需脱敏），绝不因为"学不到话术"
        # 就把一条正常的图片/文件消息从聊天记录里删掉。
        export_messages = self._export_view(messages, processor, request)

        archive_stats = self._archive_attachments(
            export_messages,
            masked_session,
            request,
            export_root,
            archiver,
            resolver,
            originals=messages,
        )
        export_messages = archive_stats.pop("messages")
        result.attachments_archived += archive_stats["archived"]
        result.attachments_deduped += archive_stats["deduplicated"]
        result.attachments_missing += archive_stats["missing"]

        active_archiver = archiver if archiver is not None else self.archiver
        if archive_stats["manifest_items"] and active_archiver is not None:
            session_dir = self._session_dir(export_root, masked_session, prefer_username=request.mask_pii)
            active_archiver.write_manifest(
                archive_stats["manifest_items"], session_dir / "attachments_manifest"
            )

        if task.cancel.is_set():
            raise ExporterError(ErrorCode.CANCELLED, "任务已取消")

        persona_guide = ""
        if "persona_md" in request.formats or "persona" in request.formats:
            persona_guide = processor.build_persona_style_guide(pairs, my_nickname="我")

        session_dir = self._session_dir(export_root, masked_session, prefer_username=request.mask_pii)
        ctx = ExportContext(pairs=pairs, export_root=str(export_root), persona_guide=persona_guide)

        for fmt in request.formats:
            normalized = (fmt or "").strip().lower()
            if normalized in ("persona_md", "persona"):
                target = session_dir / f"persona_style_{sanitize_segment(masked_session.username)}.md"
                digest, written = atomic_write_bytes(target, persona_guide.encode("utf-8"))
                artifact = ExportArtifact(
                    path=str(target),
                    format="persona_md",
                    record_count=len(pairs),
                    sha256=digest,
                    bytes_written=written,
                )
            elif normalized in ("attachments", "attachment"):
                # "attachments" 只是"启用附件归档"的开关，本身不是一个文件格式。
                continue
            else:
                formatter = self.formatters.get(normalized) or self.formatters.get(fmt) or build_formatter(normalized)
                if normalized in ("style_jsonl", "jsonl"):
                    # 由任务级聚合统一写一次（见 _write_style_pairs）。
                    if style_pairs_box is not None:
                        style_pairs_box.extend(pairs)
                    continue
                else:
                    filename = f"{sanitize_segment(masked_session.username)}_{normalized}{extension_for(normalized)}"
                    payload = export_messages
                artifact = formatter.export(masked_session, payload, session_dir / filename, ctx)
            result.artifacts.append(artifact)
            result.output_files.append(artifact.path)

        result.messages_exported += len(export_messages)
        result.style_pairs_extracted += len(pairs)

        if request.push_to_aics:
            pushed = self._push(masked_session, learning, request, processor, pusher)
            result.aics_push_summary = {
                "contact_id": pushed.contact_id,
                "inserted_messages": pushed.inserted_messages,
                "skipped_duplicates": pushed.skipped_duplicates,
                "extracted_style_pairs": pushed.extracted_style_pairs,
            }
            task.next_event(
                "push",
                current_session_id=session.username,
                counters={"inserted": pushed.inserted_messages, "skipped": pushed.skipped_duplicates},
            )

        if self.state is None or not hasattr(self.state, "commit_session_cursor"):
            task.next_event(
                "messages",
                current_session_id=session.username,
                messages_done=result.messages_exported,
                attachments_done=result.attachments_archived,
            )
            return

        # 游标取"本轮完整读取到的源消息最大三元组"：即使过滤后一条学习话术都没留下，
        # 也不能 IndexError，更不能让下轮把同一批尾部非文本消息重复拉一遍。
        last = messages[-1]
        # 只在"翻转标志位"的瞬间持锁；真正的 SQLite 提交在锁外执行，
        # 保证 cancel() 永远不需要等待写得慢的提交（R4 P1-7）。
        with task.state_lock:
            if task.cancel.is_set():
                # Cancelled after files were written but before commit: the cursor stays put,
                # so the next run re-exports this slice (downstream dedup keeps it idempotent).
                raise ExporterError(ErrorCode.CANCELLED, "任务已取消")
            task.committing = True
        try:
            self.state.commit_session_cursor(
                request.profile_id,
                self._account_wxid(),
                session.username,
                last.cursor,
                export_id=task.task_id,
                messages_exported=len(export_messages),
            )
        finally:
            with task.state_lock:
                # R6 M3-P2-1：最后一个会话提交完成后立刻关掉"提交完成 → 任务终态"
                # 这段窄窗口，cancel() 在这之后必定返回 False（不再出现"回了已取消、
                # 实际全部完成"的自相矛盾）。
                if is_last:
                    task.terminal = True
                task.committing = False

        task.next_event(
            "messages",
            current_session_id=session.username,
            messages_done=result.messages_exported,
            attachments_done=result.attachments_archived,
        )

    def _make_processor(self, request: ExportRequest) -> AiStyleProcessor:
        return AiStyleProcessor(
            mask_pii=bool(request.mask_pii),
            merge_window_seconds=int(request.merge_window_seconds),
            filter_injection=bool(request.filter_injection),
            pii_hmac_key=self._pii_hmac_key(require_persistent=bool(request.mask_pii)),
        )

    def _pii_hmac_key(self, *, require_persistent: bool = False) -> bytes | None:
        """本机安装级的脱敏盐；开启 mask_pii 且有状态库时采用 fail-closed，绝不静默切换随机盐。"""
        if not require_persistent:
            return None
        if self.state is None or not hasattr(self.state, "get_or_create_pii_salt"):
            return None
        try:
            return self.state.get_or_create_pii_salt()
        except Exception as exc:
            raise ExporterError(
                ErrorCode.INTERNAL_ERROR,
                "读取脱敏盐失败，为避免联系人标识漂移已中止脱敏导出",
            ) from exc

    @staticmethod
    def _export_view(
        messages: Sequence[ChatMessage],
        processor: AiStyleProcessor,
        request: ExportRequest,
    ) -> list[ChatMessage]:
        """Full-fidelity copies of the source messages, PII-masked when requested.

        R4 P1-2：脱敏不能只盖正文。发送人昵称、引用块、附件文件名同样是
        攻击者可控字段（"客户13800001111"、"报价单_13800001111.pdf" 都很常见），
        导出副本里必须一起替换，但**源对象一个字都不能改**。
        """
        if not request.mask_pii:
            return [replace(message) for message in messages]

        masked: list[ChatMessage] = []
        for message in messages:
            attachment = message.attachment
            if attachment is not None:
                attachment = replace(
                    attachment,
                    file_name=processor.mask_text(attachment.file_name),
                )
            masked.append(
                replace(
                    message,
                    content=processor.mask_text(message.content),
                    sender_name=processor.mask_text(message.sender_name),
                    # R6 M3-P1-1：会话 id / 发送人 wxid 也可能是 PII（有人拿手机号
                    # 或邮箱当微信号），产物里同样要打码；不透明的 wxid_xxx 原样保留。
                    session_id=processor.mask_identifier(message.session_id or ""),
                    sender_wxid=processor.mask_identifier(message.sender_wxid or ""),
                    # external_message_id 是建消息时用原始 id 拼出来的
                    # （wx:<账号>:<会话>:<local>:<server>），只改 session_id 不会带着它变，
                    # 这里必须单独打码，否则手机号会借道这条 id 泄漏到所有产物里。
                    external_message_id=processor.mask_identifier(message.external_message_id or ""),
                    quoted_sender=processor.mask_text(message.quoted_sender or ""),
                    quoted_content=processor.mask_text(message.quoted_content or ""),
                    attachment=attachment,
                )
            )
        return masked

    @staticmethod
    def _masked_session(session: ChatSession, processor: AiStyleProcessor, request: ExportRequest) -> ChatSession:
        """PII-masked copy of the session header (nickname / remark / display name)."""
        if not request.mask_pii or not isinstance(session, ChatSession):
            return session
        return replace(
            session,
            username=processor.mask_identifier(session.username or ""),
            display_name=processor.mask_text(session.display_name or ""),
            nick_name=processor.mask_text(session.nick_name or ""),
            remark=processor.mask_text(session.remark or ""),
            last_summary=processor.mask_text(session.last_summary or ""),
        )

    def _push(
        self,
        session: ChatSession,
        messages: Sequence[ChatMessage],
        request: ExportRequest,
        processor: AiStyleProcessor | None = None,
        pusher: Any = None,
    ):
        active_pusher = pusher if pusher is not None else self.pusher
        if active_pusher is None:
            raise ExporterError(ErrorCode.PUSH_FAILED, "未配置下游推送客户端")
        # R4 P1-2：推送体同样是"导出副本"，发送人昵称/引用块也要跟着脱敏，
        # 否则下游库里会出现"正文已打码、昵称还挂着手机号"的怪状态。
        payload: Sequence[ChatMessage] = messages
        if request.mask_pii and processor is not None:
            payload = self._export_view(messages, processor, request)
        return active_pusher.push_session(
            session,
            payload,
            mask_pii=request.mask_pii,
            extract_style_pairs=True,
        )

    def _archive_attachments(
        self,
        messages: Sequence[ChatMessage],
        session: ChatSession,
        request: ExportRequest,
        export_root: Path,
        archiver: Any = None,
        resolver: Any = None,
        originals: Sequence[ChatMessage] | None = None,
    ) -> dict[str, Any]:
        stats: dict[str, Any] = {
            "archived": 0,
            "deduplicated": 0,
            "missing": 0,
            "manifest_items": [],
            "messages": list(messages),
        }
        active_archiver = archiver if archiver is not None else self.archiver
        active_resolver = resolver if resolver is not None else self.resolver
        if active_archiver is None or active_resolver is None:
            return stats

        wanted = {
            "image": request.export_images,
            "emoji": request.export_images,
            "file": request.export_documents,
            "video": request.export_videos,
            "voice": request.export_voices,
        }
        # "attachments" 是一个伪格式：出现在 formats 里就等于"把附件都归档一份"。
        if any((fmt or "").strip().lower() in ("attachments", "attachment") for fmt in request.formats):
            wanted = {kind: True for kind in wanted}

        for index, message in enumerate(messages):
            attachment = message.attachment
            if attachment is None or not wanted.get(attachment.kind, False):
                continue
            # 源消息用于"定位文件"，导出副本用于"命名产物"：
            # mask_pii 会把 file_name 里的手机号打码，若拿打码后的文件名去索引查找，
            # 按文件名建索引的附件就会全部变成 missing；而归档路径又必须是不含 PII 的。
            # 所以先用**原始消息**定位真实文件，再把真实路径合并进脱敏副本。
            lookup = originals[index] if originals is not None and index < len(originals) else message
            resolved = active_resolver.resolve(lookup)
            if resolved.status == "missing" and attachment.kind != "voice":
                stats["missing"] += 1
                message.attachment = replace(attachment, status="missing")
                continue
            source_att = replace(
                attachment,
                local_source_path=resolved.local_source_path,
                is_encrypted_dat=resolved.is_encrypted_dat,
                file_ext=resolved.file_ext,
                md5=resolved.md5 or attachment.md5,
                status="resolved" if resolved.status != "missing" else "pending",
            )
            message.attachment = source_att
            try:
                archived = active_archiver.archive(message, source_att, request.attachment_path_template)
            except ExporterError as exc:
                if exc.code == ErrorCode.ATTACHMENT_MISSING:
                    stats["missing"] += 1
                    message.attachment = replace(resolved, status="missing")
                    continue
                if exc.code == ErrorCode.DECRYPT_FAILED:
                    # 单张 V2 加密 .dat 缺少图片 AES 密钥或损坏时，标记单条失败并继续导出其余消息/附件，
                    # 绝不因单张图片打断整段聊天记录导出。
                    stats["missing"] += 1
                    message.attachment = replace(resolved, status="decrypt_failed")
                    continue
                raise
            message.attachment = archived
            if archived.deduplicated:
                stats["deduplicated"] += 1
            else:
                stats["archived"] += 1
            stats["manifest_items"].append(
                {
                    "session_id": session.username,
                    "session_name": session.display_name,
                    "sender_wxid": message.sender_wxid,
                    "sender_name": message.sender_name,
                    "created_at": message.created_at_iso,
                    "kind": archived.kind,
                    "original_name": archived.file_name,
                    "file_ext": archived.file_ext,
                    "file_size": archived.file_size,
                    "sha256": archived.sha256,
                    "archived_rel_path": archived.archived_rel_path,
                    "deduplicated": archived.deduplicated,
                    "status": archived.status,
                    "context_before": messages[max(0, index - 2)].content[:120] if index else "",
                    "context_after": (
                        messages[index + 1].content[:120] if index + 1 < len(messages) else ""
                    ),
                }
            )
        return stats

    @staticmethod
    def _session_dir(
        export_root: Path, session: ChatSession, *, prefer_username: bool = False
    ) -> Path:
        # mask_pii 时目录名取**脱敏后的 username**：display_name 里可能就带着
        # 手机号/邮箱，目录名同样算"落盘明文"。
        source = session.username if prefer_username else (session.display_name or session.username)
        name = sanitize_segment(source, fallback="session")
        target = export_root / name
        target.mkdir(parents=True, exist_ok=True)
        return target

    def _account_wxid(self) -> str:
        account = getattr(self.reader, "account", None)
        return getattr(account, "wxid", "") if account else ""


__all__ = ["ExportPipeline", "PipelineError", "TaskManager"]

"""WeChat AI Exporter 命令行（不启动 WebView、不打印任何密钥）。

退出码（PROJECT.md §6.4）：

====  ==========================================
0     全部成功
1     部分失败（有会话报错，但其余已完成）
2     参数错误
3     数据源不可用或解密失败
4     用户取消
5     推送到 AI 客服失败
====  ==========================================
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from app.core.discovery import discover_environment
from app.core.export.pipeline import ExportPipeline
from app.core.export.state_store import ExportStateStore
from app.core.native.go_decrypt import GoDecryptor
from app.core.wechat.db_reader import SessionFilter, WeChatDbReader
from app.core.wechat.models import AccountInfo, ErrorCode, ExporterError, ExportRequest

EXIT_OK = 0
EXIT_PARTIAL = 1
EXIT_USAGE = 2
EXIT_SOURCE = 3
EXIT_CANCELLED = 4
EXIT_PUSH = 5

_SOURCE_CODES = {
    ErrorCode.SOURCE_UNAVAILABLE,
    ErrorCode.DB_READ_FAILED,
    ErrorCode.DECRYPT_FAILED,
    ErrorCode.KEY_INVALID,
    ErrorCode.INTERNAL_ERROR,
}
_PUSH_CODES = {ErrorCode.PUSH_FAILED, ErrorCode.PUSH_AUTH_FAILED}
_USAGE_CODES = {ErrorCode.INVALID_ARGUMENT, ErrorCode.VALIDATION_ERROR}


def _default_state_db() -> Path:
    return Path(__file__).resolve().parent / "data" / "exporter_state.db"


def _print(text: str = "") -> None:
    print(text)


def _exit_for(exc: BaseException) -> int:
    if isinstance(exc, ExporterError):
        if exc.code in _PUSH_CODES:
            return EXIT_PUSH
        if exc.code in _USAGE_CODES:
            return EXIT_USAGE
        if exc.code == ErrorCode.CANCELLED:
            return EXIT_CANCELLED
        if exc.code in _SOURCE_CODES:
            return EXIT_SOURCE
    return EXIT_SOURCE


def _open_store(path: str | None) -> ExportStateStore:
    store = ExportStateStore(Path(path) if path else _default_state_db())
    store.initialize()
    return store


def _reader_for(store: ExportStateStore, db_dir: str | None) -> WeChatDbReader:
    """打开只读库读取器；优先用参数，其次用状态库配置里的解密目录。"""

    config = store.get_config()
    target = db_dir or getattr(config, "decrypted_db_dir", "") or ""
    if not target:
        raise ExporterError(
            ErrorCode.SOURCE_UNAVAILABLE,
            "没有可用的解密目录：请先运行 decrypt，或用 --db-dir 指定",
        )
    root = Path(target)
    if not root.exists():
        raise ExporterError(ErrorCode.SOURCE_UNAVAILABLE, "解密目录不存在")

    account = AccountInfo(
        wxid=getattr(config, "my_wxid", "") or "",
        nickname=getattr(config, "my_nickname", "") or "",
        data_dir=root.parent,
        db_dir=root,
        is_current=True,
        source="cli",
    )
    reader = WeChatDbReader()
    reader.open(root, account)
    return reader


# ---------------------------------------------------------------- 子命令


def cmd_discover(args: argparse.Namespace) -> int:
    result = discover_environment()
    payload = result.to_dict() if hasattr(result, "to_dict") else dict(result)
    accounts = payload.get("wechat_accounts") or payload.get("accounts") or []
    native = payload.get("native") or {}

    _print("== 环境探测 ==")
    _print(f"原生库就绪：{'是' if native.get('ready') else '否'}")
    if not native.get("ready"):
        missing = native.get("missing") or []
        _print(f"缺少原生库：{'、'.join(missing) if missing else '未知'}")
    _print(f"微信账号：{len(accounts)} 个")
    for account in accounts:
        nickname = account.get("nickname") or account.get("wxid") or "未命名"
        _print(f"  - {nickname}  数据库 {account.get('db_count', 0)} 个")
    for warning in payload.get("warnings") or []:
        _print(f"警告：{warning}")
    return EXIT_OK if accounts else EXIT_SOURCE


def cmd_decrypt(args: argparse.Namespace) -> int:
    store = _open_store(args.state_db)
    config = store.get_config()
    source = Path(args.source or getattr(config, "wechat_data_dir", "") or "")
    if not str(source) or not source.exists():
        raise ExporterError(ErrorCode.SOURCE_UNAVAILABLE, "微信数据目录不存在")
    output = Path(args.output or getattr(config, "decrypted_db_dir", "") or "")
    if not str(output):
        raise ExporterError(ErrorCode.INVALID_ARGUMENT, "缺少 --output 解密输出目录")

    key = args.key or getattr(config, "db_key", "") or ""
    client = GoDecryptor()
    result = client.batch_decrypt(source, output, key)

    _print("== 解密结果 ==")
    _print(f"总文件：{result.total}")
    _print(f"已解密：{result.decrypted}")
    _print(f"跳过：{result.skipped}")
    _print(f"失败：{result.failed}")
    for item in result.files:
        if not item.success:
            _print(f"  ! {item.source.name if item.source else '?'}：{item.message}")
    if result.failed and not result.decrypted:
        return EXIT_SOURCE
    if result.failed:
        return EXIT_PARTIAL
    return EXIT_OK


def cmd_sessions(args: argparse.Namespace) -> int:
    store = _open_store(args.state_db)
    reader = _reader_for(store, args.db_dir)
    try:
        sessions = reader.list_sessions(SessionFilter(search=args.search or "", kind=args.kind or "all"))
        limit = max(1, int(args.limit or 50))
        _print(f"== 会话（共 {len(sessions)} 个，显示前 {min(limit, len(sessions))} 个）==")
        for session in sessions[:limit]:
            flag = "群" if session.is_group else "私"
            _print(f"  [{flag}] {session.display_name or session.username}  {session.username}")
    finally:
        reader.close()
    return EXIT_OK


def _collect_formats(raw: list[str] | None) -> list[str]:
    """``--format``/``--formats`` 都支持，且允许一次逗号分隔多个（PROJECT §6.4）。"""

    from app.core.export.formatters import VALID_EXPORT_FORMATS

    items: list[str] = []
    for chunk in raw or []:
        items.extend(part.strip() for part in str(chunk).split(",") if part.strip())
    if not items:
        items = ["ai_cs_json"]
    unknown = [name for name in items if name not in VALID_EXPORT_FORMATS]
    if unknown:
        raise ExporterError(ErrorCode.INVALID_ARGUMENT, f"未知导出格式：{'、'.join(unknown)}")
    return items


def _emit(args: argparse.Namespace, payload: dict[str, Any]) -> None:
    """``--json-progress`` 时每条进度输出单行 JSON，否则保持原来的中文行。"""

    if getattr(args, "json_progress", False):
        print(json.dumps(payload, ensure_ascii=False), flush=True)


def cmd_export(args: argparse.Namespace) -> int:
    store = _open_store(args.state_db)
    reader = _reader_for(store, args.db_dir)
    formats = _collect_formats(getattr(args, "format", None))
    try:
        sessions = reader.list_sessions(SessionFilter())
        wanted = [item.strip() for item in (args.sessions or "").split(",") if item.strip()]
        if wanted:
            known = {session.username for session in sessions}
            missing = [item for item in wanted if item not in known]
            if missing:
                raise ExporterError(ErrorCode.INVALID_ARGUMENT, f"未知会话：{'、'.join(missing)}")
            session_ids = wanted
        else:
            session_ids = [session.username for session in sessions]

        request = ExportRequest.from_dict(
            {
                "session_ids": session_ids,
                "export_dir": args.out,
                "formats": formats,
                "incremental": bool(getattr(args, "incremental", True)),
                "mask_pii": bool(args.mask_pii),
                "push_to_aics": bool(args.push),
            }
        )
        _emit(
            args,
            {
                "event": "start",
                "sessions": len(session_ids),
                "formats": formats,
                "export_dir": str(args.out),
            },
        )
        pipeline = ExportPipeline(reader=reader, state=store)
        result = pipeline.start(request)

        _print("== 导出结果 ==")
        _print(f"状态：{result.status}")
        _print(f"会话：{result.sessions_done}/{result.sessions_total}")
        _print(f"消息：{result.messages_exported}")
        _print(f"话术对：{result.style_pairs_extracted}")
        _print(f"输出文件：{len(result.output_files)} 个")
        for err in result.errors:
            _print(f"  ! {err.code}: {err.message}")
            _emit(args, {"event": "error", "code": err.code, "message": err.message})
        _emit(
            args,
            {
                "event": "done",
                "status": result.status,
                "sessions_done": result.sessions_done,
                "sessions_total": result.sessions_total,
                "messages": result.messages_exported,
                "style_pairs": result.style_pairs_extracted,
                "errors": [err.code for err in result.errors],
            },
        )

        if result.status == "cancelled":
            return EXIT_CANCELLED
        push_codes = {"PUSH_FAILED", "PUSH_AUTH_FAILED"}
        if any(str(err.code) in push_codes for err in result.errors):
            return EXIT_PUSH
        if result.status == "failed" and not result.sessions_done:
            return EXIT_SOURCE
        if result.errors:
            return EXIT_PARTIAL
        return EXIT_OK
    finally:
        reader.close()


def cmd_push(args: argparse.Namespace) -> int:
    from app.core.export.ai_cs_pusher import AiCsPusher
    from app.core.export.ai_style_processor import AiStyleProcessor

    store = _open_store(args.state_db)
    config = store.get_config()
    reader = _reader_for(store, args.db_dir)
    base_url = args.base_url or getattr(config, "aics_base_url", "") or ""
    password = args.password or getattr(config, "aics_password", "") or ""
    account_id = args.account or getattr(config, "aics_account_id", "") or ""
    if not base_url:
        raise ExporterError(ErrorCode.INVALID_ARGUMENT, "缺少 --base-url")
    try:
        sessions = reader.list_sessions(SessionFilter())
        wanted = [item.strip() for item in (args.sessions or "").split(",") if item.strip()]
        chosen = [s for s in sessions if not wanted or s.username in wanted]
        if not chosen:
            raise ExporterError(ErrorCode.INVALID_ARGUMENT, "没有可推送的会话")

        pusher = AiCsPusher(base_url=base_url, account_id=account_id, password=password)
        try:
            processor = AiStyleProcessor()
            total = 0
            for session in chosen:
                messages = list(reader.iter_messages(session.username))
                processed = processor.process(messages, session)
                result = pusher.push_session(session, processed.messages)
                total += int(getattr(result, "inserted_messages", 0) or 0)
                _print(f"  {session.display_name or session.username}: 新增 {result.inserted_messages} 条")
            _print(f"== 推送完成，共新增 {total} 条 ==")
            return EXIT_OK
        finally:
            # 无论成功失败都要释放 HTTP 客户端
            pusher.close()
    finally:
        reader.close()


# ---------------------------------------------------------------- 入口


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="exporter_cli",
        description="WeChat AI Exporter 命令行（只读导出，不启动界面）",
    )
    parser.add_argument("--state-db", default=None, help="状态库路径（默认 data/exporter_state.db）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("discover", help="探测微信环境与原生库")

    p_decrypt = sub.add_parser("decrypt", help="增量解密数据库")
    p_decrypt.add_argument("--source", default=None, help="微信数据目录")
    p_decrypt.add_argument("--output", default=None, help="解密输出目录")
    p_decrypt.add_argument("--key", default=None, help="数据库密钥（缺省用配置里的）")

    p_sessions = sub.add_parser("sessions", help="列出会话")
    p_sessions.add_argument("--db-dir", default=None, help="解密后的 db_storage 目录")
    p_sessions.add_argument("--search", default="", help="按昵称/备注搜索")
    p_sessions.add_argument("--kind", default="all", choices=["all", "friend", "group"])
    p_sessions.add_argument("--limit", type=int, default=50)

    p_export = sub.add_parser("export", help="导出会话")
    p_export.add_argument("--db-dir", default=None, help="解密后的 db_storage 目录")
    p_export.add_argument("--out", required=True, help="导出根目录")
    p_export.add_argument("--sessions", default="", help="逗号分隔的会话 id（缺省=全部）")
    p_export.add_argument(
        "--format",
        "--formats",
        dest="format",
        action="append",
        metavar="FORMAT",
        help="导出格式，可重复或用逗号分隔（ai_cs_json/csv/markdown/style_jsonl/excel），缺省 ai_cs_json",
    )
    p_export.add_argument(
        "--incremental",
        dest="incremental",
        action="store_true",
        help="增量导出（默认开启）",
    )
    p_export.add_argument(
        "--no-incremental",
        dest="incremental",
        action="store_false",
        help="关闭增量（全量重导）",
    )
    p_export.set_defaults(incremental=True)
    p_export.add_argument(
        "--json-progress",
        dest="json_progress",
        action="store_true",
        help="每条进度输出单行 JSON（便于脚本解析）",
    )
    p_export.add_argument("--mask-pii", action="store_true", help="导出时脱敏手机号/邮箱等")
    p_export.add_argument("--push", action="store_true", help="导出后直推 AI 客服")

    p_push = sub.add_parser("push", help="推送到本地 AI 客服")
    p_push.add_argument("--db-dir", default=None)
    p_push.add_argument("--sessions", default="")
    p_push.add_argument("--base-url", default=None)
    p_push.add_argument("--account", default=None)
    p_push.add_argument("--password", default=None)

    return parser


_HANDLERS = {
    "discover": cmd_discover,
    "decrypt": cmd_decrypt,
    "sessions": cmd_sessions,
    "export": cmd_export,
    "push": cmd_push,
}


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:  # argparse：--help 用 0，参数错误用 2
        code = exc.code
        if code is None:
            return EXIT_USAGE
        return int(code)

    handler = _HANDLERS.get(args.command)
    if handler is None:
        parser.print_usage(sys.stderr)
        return EXIT_USAGE

    try:
        return handler(args)
    except KeyboardInterrupt:
        print("已取消", file=sys.stderr)
        return EXIT_CANCELLED
    except ExporterError as exc:
        print(f"错误（{exc.code}）：{exc.message}", file=sys.stderr)
        return _exit_for(exc)
    except Exception as exc:  # noqa: BLE001 - CLI 兜底，不泄露堆栈细节
        print(f"未预期的错误：{type(exc).__name__}", file=sys.stderr)
        return EXIT_SOURCE


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

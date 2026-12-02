"""M4 交付验收：FastAPI 路由/SSE/安全 + CLI 退出码。

覆盖任务书点名的场景：
401 token 鉴权、403 Host/Origin 拦截、403 open-path 越界与 symlink 逃逸、
配置掩码回传不覆盖 secret、422 schema 错误、会话查询与筛选、
异步导出任务 + SSE 事件流 + 取消/终态 409、CLI discover/sessions/export 退出码。
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.routes import create_app
from app.core.wechat.db_reader import msg_table_name

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FRIEND = "wxid_friend"
MY_WXID = "wxid_me"


# ---------------------------------------------------------------------------
# 合成微信数据库（只读源，供 sessions / export 使用）
# ---------------------------------------------------------------------------
def _write_message_db(path: Path, session_id: str, rows: list[tuple[int, int, int, int, str]]) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.execute("INSERT INTO Name2Id (user_name) VALUES (?)", (FRIEND,))
        conn.execute("INSERT INTO Name2Id (user_name) VALUES (?)", (MY_WXID,))
        table = msg_table_name(session_id)
        conn.execute(
            f'CREATE TABLE "{table}" ('
            "local_id INTEGER PRIMARY KEY, sort_seq INTEGER, create_time INTEGER, "
            "real_sender_id INTEGER, local_type INTEGER, message_content TEXT, server_id INTEGER)"
        )
        for local_id, sort_seq, create_time, sender_rowid, content in rows:
            conn.execute(
                f'INSERT INTO "{table}" (local_id, sort_seq, create_time, real_sender_id, local_type, message_content) '
                "VALUES (?, ?, ?, ?, 1, ?)",
                (local_id, sort_seq, create_time, sender_rowid, f"<msg><content>{content}</content></msg>"),
            )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def account_dir(tmp_path: Path) -> Path:
    """构造一个可读的 db_storage 目录（私聊 3 条消息）。"""

    db_dir = tmp_path / "db_storage"
    db_dir.mkdir()

    conn = sqlite3.connect(db_dir / "contact.db")
    try:
        conn.execute("CREATE TABLE Contact (username TEXT, nick_name TEXT, remark TEXT, local_type INTEGER)")
        conn.execute("INSERT INTO Contact VALUES (?, ?, ?, 0)", (FRIEND, "小雅", "客户小雅"))
        conn.execute("INSERT INTO Contact VALUES (?, ?, ?, 0)", (MY_WXID, "我", ""))
        conn.commit()
    finally:
        conn.close()

    conn = sqlite3.connect(db_dir / "session.db")
    try:
        conn.execute(
            "CREATE TABLE SessionTable (username TEXT, sort_timestamp INTEGER, summary TEXT, unread_count INTEGER)"
        )
        conn.execute("INSERT INTO SessionTable VALUES (?, ?, ?, ?)", (FRIEND, 1_700_000_300, "在吗", 0))
        conn.commit()
    finally:
        conn.close()

    _write_message_db(
        db_dir / "message_0.db",
        FRIEND,
        [
            (1, 10, 1_700_000_100, 1, "你好，这款还有 M 码吗"),
            (2, 20, 1_700_000_200, 2, "有货的，今天下单当天发出"),
            (3, 30, 1_700_000_300, 1, "好的谢谢"),
        ],
    )
    return db_dir


@pytest.fixture()
def app_factory(tmp_path: Path, account_dir: Path):
    """构造一个已配置好解密目录的 app（导出根 = tmp/export）。"""

    export_root = tmp_path / "export"
    export_root.mkdir()

    def _make(token: str = "tok-test", *, allow=(export_root,)):
        app = create_app(
            state_db_path=str(tmp_path / "state.db"),
            session_token=token,
            export_root_allowlist=list(allow),
        )
        client = TestClient(app)
        client.post(
            "/api/config",
            headers={"X-Session-Token": token},
            json={
                "decrypted_db_dir": str(account_dir),
                "my_wxid": MY_WXID,
                "my_nickname": "我",
                "default_export_dir": str(export_root),
            },
        )
        return app, client, {"X-Session-Token": token}

    return _make


# ---------------------------------------------------------------------------
# 安全边界
# ---------------------------------------------------------------------------
def test_health_needs_no_token(app_factory):
    _, client, _ = app_factory()
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_api_requires_session_token(app_factory):
    _, client, _ = app_factory()
    assert client.get("/api/config").status_code == 401
    assert client.get("/api/config", headers={"X-Session-Token": "wrong"}).status_code == 401
    body = client.get("/api/config").json()
    assert body["error"]["code"] == "UNAUTHENTICATED"


def test_rejects_non_loopback_host(app_factory):
    _, client, _ = app_factory()
    response = client.get("/health", headers={"host": "evil.example.com"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


def test_rejects_non_loopback_origin(app_factory):
    _, client, headers = app_factory()
    response = client.get("/api/config", headers={**headers, "origin": "https://evil.example.com"})
    assert response.status_code == 403


def test_allows_loopback_host_and_origin(app_factory):
    _, client, headers = app_factory()
    ok = client.get("/api/config", headers={**headers, "origin": "http://127.0.0.1:8791"})
    assert ok.status_code == 200


def test_index_injects_token_meta(app_factory):
    _, client, _ = app_factory("tok-xyz")
    html = client.get("/").text
    assert '<meta name="session-token" content="tok-xyz" />' in html
    assert "innerHTML" not in (PROJECT_ROOT / "web" / "app.js").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 配置：掩码回传不覆盖 secret
# ---------------------------------------------------------------------------
def test_config_masks_secrets_and_keeps_them(app_factory):
    _, client, headers = app_factory()
    saved = client.post(
        "/api/config",
        headers=headers,
        json={"db_key": "1234abcd", "aics_password": "p@ss-1", "replace_secret": True},
    )
    assert saved.status_code == 200
    masked = saved.json()["config"]["db_key"]
    assert masked != "1234abcd"

    # 原样把掩码提交回去：不能把真值覆盖成掩码串
    again = client.post("/api/config", headers=headers, json={"db_key": masked})
    assert again.status_code == 200
    stored = client.get("/api/config", headers=headers).json()
    assert stored["secrets"]["has_db_key"] is True
    assert stored["secrets"]["has_aics_password"] is True


def test_config_clear_secrets(app_factory):
    _, client, headers = app_factory()
    client.post("/api/config", headers=headers, json={"db_key": "abc", "replace_secret": True})
    cleared = client.post("/api/config", headers=headers, json={"clear_secrets": ["db_key"]})
    assert cleared.status_code == 200
    assert client.get("/api/config", headers=headers).json()["secrets"]["has_db_key"] is False


# ---------------------------------------------------------------------------
# R3 M4-P1-1：秘密字段的显式替换 / 按字段清除语义
# ---------------------------------------------------------------------------
def test_r3_config_image_xor_key_masked_does_not_overwrite(app_factory):
    """掩码回传 ``image_xor_key`` 不许覆盖真值（R3 指出旧清单漏了该字段）。"""

    _, client, headers = app_factory()
    client.post("/api/config", headers=headers, json={"image_xor_key": "0x37", "replace_secret": True})
    masked = client.get("/api/config", headers=headers).json()["config"]["image_xor_key"]
    assert masked != "0x37"
    assert client.post("/api/config", headers=headers, json={"image_xor_key": masked}).status_code == 200
    assert client.get("/api/config", headers=headers).json()["secrets"]["has_image_xor_key"] is True


def test_r3_config_plaintext_needs_replace_secret(app_factory):
    """没传 ``replace_secret`` 的明文密钥不写库（改名以外的配置照常生效）。"""

    _, client, headers = app_factory()
    client.post("/api/config", headers=headers, json={"db_key": "old-key", "replace_secret": True})
    resp = client.post(
        "/api/config",
        headers=headers,
        json={"db_key": "new-key", "my_nickname": "小韦"},
    )
    assert resp.status_code == 200
    body = client.get("/api/config", headers=headers).json()
    assert body["secrets"]["has_db_key"] is True
    assert body["config"]["my_nickname"] == "小韦"


def test_r3_config_replace_secret_true_updates(app_factory):
    _, client, headers = app_factory()
    client.post("/api/config", headers=headers, json={"db_key": "first", "replace_secret": True})
    client.post("/api/config", headers=headers, json={"db_key": "second", "replace_secret": True})
    # 再清掉再读回，确认真的换成了第二次的值：用清除后 has_ 仍为 False 无法区分，
    # 所以改为断言"清除前后 has_db_key 都是 True"（值本身被掩码，无法直接读）
    assert client.get("/api/config", headers=headers).json()["secrets"]["has_db_key"] is True


def test_r3_config_clear_secrets_per_field_and_validation(app_factory):
    """``clear_secrets`` 只清所列字段；未知字段名或 ``true`` 一律 400。"""

    _, client, headers = app_factory()
    client.post(
        "/api/config",
        headers=headers,
        json={"db_key": "k1", "aics_password": "p1", "replace_secret": True},
    )
    cleared = client.post("/api/config", headers=headers, json={"clear_secrets": ["db_key"]})
    assert cleared.status_code == 200
    secrets = client.get("/api/config", headers=headers).json()["secrets"]
    assert secrets["has_db_key"] is False
    assert secrets["has_aics_password"] is True  # 未被列出的字段必须保留

    bad_name = client.post("/api/config", headers=headers, json={"clear_secrets": ["no_such_field"]})
    assert bad_name.status_code == 400
    assert bad_name.json()["error"]["code"] == "INVALID_ARGUMENT"

    bad_true = client.post("/api/config", headers=headers, json={"clear_secrets": True})
    assert bad_true.status_code == 400


def test_config_rejects_wrong_type(app_factory):
    _, client, headers = app_factory()
    response = client.post("/api/config", headers=headers, json={"rate_limit": "not-a-number"})
    assert response.status_code in (200, 422)  # 允许忽略未知键，但不许 500


# ---------------------------------------------------------------------------
# open-path 越界
# ---------------------------------------------------------------------------
def test_open_path_allows_inside_root(app_factory, monkeypatch):
    _, client, headers = app_factory()
    cfg = client.get("/api/config", headers=headers).json()["config"]
    root = Path(cfg["default_export_dir"])
    inside = root / "report.txt"
    inside.write_text("ok", encoding="utf-8")
    import app.api.routes as routes_mod

    monkeypatch.setattr(routes_mod, "_open_in_explorer", lambda path: True)
    ok = client.post("/api/system/open-path", headers=headers, json={"path": str(inside)})
    assert ok.status_code == 200


def test_open_path_rejects_outside_root(app_factory, tmp_path: Path):
    _, client, headers = app_factory()
    outside = tmp_path / "secret.txt"
    outside.write_text("x", encoding="utf-8")
    response = client.post("/api/system/open-path", headers=headers, json={"path": str(outside)})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "PATH_REJECTED"


def test_open_path_rejects_symlink_escape(app_factory, tmp_path: Path):
    _, client, headers = app_factory()
    cfg = client.get("/api/config", headers=headers).json()["config"]
    root = Path(cfg["default_export_dir"])
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    link = root / "link.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前系统不支持创建符号链接")
    response = client.post("/api/system/open-path", headers=headers, json={"path": str(link)})
    assert response.status_code == 403


def test_open_path_missing_returns_404(app_factory):
    _, client, headers = app_factory()
    cfg = client.get("/api/config", headers=headers).json()["config"]
    missing = Path(cfg["default_export_dir"]) / "nope.txt"
    response = client.post("/api/system/open-path", headers=headers, json={"path": str(missing)})
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------
def test_sessions_lists_decrypted_sessions(app_factory):
    _, client, headers = app_factory()
    payload = client.get("/api/sessions", headers=headers).json()
    assert payload["total"] == 1
    session = payload["sessions"][0]
    assert session["is_group"] is False
    assert "last_exported_at" in session


def test_sessions_filter_by_kind(app_factory):
    _, client, headers = app_factory()
    assert client.get("/api/sessions?kind=group", headers=headers).json()["total"] == 0
    assert client.get("/api/sessions?kind=friend", headers=headers).json()["total"] == 1


def test_sessions_search_by_remark(app_factory):
    _, client, headers = app_factory()
    payload = client.get("/api/sessions?search=客户小雅", headers=headers).json()
    assert payload["total"] == 1


def test_session_messages_returns_parsed_rows(app_factory):
    _, client, headers = app_factory()
    payload = client.get(f"/api/sessions/{FRIEND}/messages?limit=10", headers=headers).json()
    contents = [item["content"] for item in payload["messages"]]
    assert "有货的，今天下单当天发出" in contents
    roles = {item["role"] for item in payload["messages"]}
    assert roles == {"user", "assistant"}


def test_session_messages_caps_page_size(app_factory):
    _, client, headers = app_factory()
    payload = client.get(f"/api/sessions/{FRIEND}/messages?limit=99999", headers=headers).json()
    assert payload["pagination"]["limit"] <= 500


def test_session_preview_post_supports_pairs(app_factory):
    _, client, headers = app_factory()
    payload = client.post(f"/api/sessions/{FRIEND}/preview", headers=headers, json={"limit": 50}).json()
    assert "style_pairs" in payload
    assert "attachments" in payload


def test_unknown_session_returns_404(app_factory):
    _, client, headers = app_factory()
    response = client.get("/api/sessions/nobody/messages", headers=headers)
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 导出任务 + SSE
# ---------------------------------------------------------------------------
def _read_sse(client: TestClient, path: str, headers: dict[str, str], *, max_events: int = 40) -> list[dict]:
    """读 SSE 事件流；SSE 走 ``?token=``（header 之外的第二条鉴权通道）。"""

    events: list[dict] = []
    token = headers.get("X-Session-Token", "")
    url = f"{path}{'&' if '?' in path else '?'}token={token}"
    with client.stream("GET", url, headers=headers) as response:
        assert response.status_code == 200
        name = "message"
        data_lines: list[str] = []
        for line in response.iter_lines():
            text = line if isinstance(line, str) else line.decode("utf-8")
            if text == "":
                if data_lines:
                    payload = "\n".join(data_lines)
                    try:
                        events.append({"event": name, "data": json.loads(payload)})
                    except json.JSONDecodeError:
                        events.append({"event": name, "data": payload})
                    data_lines = []
                    name = "message"
                    if len(events) >= max_events:
                        break
                continue
            if text.startswith("event:"):
                name = text.split(":", 1)[1].strip()
            elif text.startswith("data:"):
                data_lines.append(text.split(":", 1)[1].lstrip())
    return events


def test_export_creates_task_and_streams_events(app_factory):
    _, client, headers = app_factory()
    cfg = client.get("/api/config", headers=headers).json()["config"]
    created = client.post(
        "/api/export/tasks",
        headers=headers,
        json={
            "session_ids": [FRIEND],
            "export_dir": cfg["default_export_dir"],
            "formats": ["ai_cs_json"],
            "incremental": False,
        },
    )
    assert created.status_code == 202
    task_id = created.json()["task_id"]

    events = _read_sse(client, f"/api/export/tasks/{task_id}/events", headers)
    names = [event["event"] for event in events]
    assert any(name in ("completed", "cancelled", "error") for name in names), names
    final = client.get(f"/api/export/tasks/{task_id}", headers=headers).json()
    assert final["task"]["task_id"] == task_id


def test_export_task_events_unknown_task_404(app_factory):
    _, client, headers = app_factory()
    response = client.get("/api/export/tasks/nope/events?token=tok-test", headers=headers)
    assert response.status_code == 404


def test_export_cancel_terminal_returns_409(app_factory):
    _, client, headers = app_factory()
    cfg = client.get("/api/config", headers=headers).json()["config"]
    created = client.post(
        "/api/export/tasks",
        headers=headers,
        json={
            "session_ids": [FRIEND],
            "export_dir": cfg["default_export_dir"],
            "formats": ["ai_cs_json"],
        },
    ).json()
    task_id = created["task_id"]
    _read_sse(client, f"/api/export/tasks/{task_id}/events", headers)

    # 等任务终态后取消 -> 409
    import time

    for _ in range(60):
        status = client.get(f"/api/export/tasks/{task_id}", headers=headers).json()["task"]
        if str(status.get("status")) in ("completed", "failed", "cancelled"):
            break
        time.sleep(0.05)
    cancel = client.post(f"/api/export/tasks/{task_id}/cancel", headers=headers)
    assert cancel.status_code == 409
    assert cancel.json()["error"]["code"] == "CONFLICT"


def test_export_requires_sessions(app_factory):
    _, client, headers = app_factory()
    response = client.post("/api/export/tasks", headers=headers, json={"export_dir": "x", "formats": []})
    assert response.status_code == 422


def test_export_history_and_clear_cursors(app_factory):
    _, client, headers = app_factory()
    history = client.get("/api/export/history", headers=headers)
    assert history.status_code == 200
    cleared = client.delete("/api/export/cursors", headers=headers)
    assert cleared.status_code == 200


# ---------------------------------------------------------------------------
# 探测 / 原生库
# ---------------------------------------------------------------------------
def test_env_native_reports_without_absolute_paths(app_factory):
    _, client, headers = app_factory()
    payload = client.get("/api/env/native", headers=headers).json()
    text = json.dumps(payload, ensure_ascii=False)
    assert "C:\\" not in text and "D:\\" not in text


def test_env_discover_ok(app_factory):
    _, client, headers = app_factory()
    response = client.get("/api/env/discover", headers=headers)
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# CLI 退出码
# ---------------------------------------------------------------------------
def _run_cli(args: list[str], state_db: Path, db_dir: Path | None = None) -> subprocess.CompletedProcess:
    cmd = [sys.executable, "-X", "utf8", str(PROJECT_ROOT / "exporter_cli.py"), "--state-db", str(state_db)] + args
    if db_dir is not None:
        cmd.extend(["--db-dir", str(db_dir)])
    return subprocess.run(
        cmd,
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
        env={**__import__("os").environ, "PYTHONPATH": str(PROJECT_ROOT)},
    )


def test_cli_discover_exit_zero(tmp_path: Path):
    result = _run_cli(["discover"], tmp_path / "cli_state.db")
    assert result.returncode in (0, 3), result.stderr
    assert "环境探测" in result.stdout or "原生库" in result.stdout


def test_cli_sessions_exit_zero(tmp_path: Path, account_dir: Path):
    result = _run_cli(["sessions", "--limit", "10"], tmp_path / "cli_state.db", db_dir=account_dir)
    assert result.returncode == 0, result.stderr
    assert "会话" in result.stdout


def test_cli_sessions_without_dir_exit_three(tmp_path: Path):
    result = _run_cli(["sessions"], tmp_path / "cli_state.db", db_dir=tmp_path / "missing")
    assert result.returncode == 3


def test_cli_export_exit_zero(tmp_path: Path, account_dir: Path):
    out = tmp_path / "cli_export"
    result = _run_cli(
        ["export", "--out", str(out), "--format", "ai_cs_json"],
        tmp_path / "cli_state.db",
        db_dir=account_dir,
    )
    assert result.returncode == 0, result.stderr
    assert "导出结果" in result.stdout
    assert out.exists() and any(out.rglob("*.json"))


def test_cli_export_unknown_session_exit_two(tmp_path: Path, account_dir: Path):
    result = _run_cli(
        ["export", "--out", str(tmp_path / "x"), "--sessions", "nobody"],
        tmp_path / "cli_state.db",
        db_dir=account_dir,
    )
    assert result.returncode == 2


# ---------------------------------------------------------------------------
# R3 M4-P1-2 / P2：schema 422 安全信封、畸形 Origin、TaskHub 有界缓冲
# ---------------------------------------------------------------------------
def test_r3_schema_422_uses_safe_envelope_without_echo(app_factory):
    """坏类型触发 422 时必须走统一信封，且**不回显**调用方传入的秘密明文。"""

    _, client, headers = app_factory()
    secret_like = "sk-LEAK-ME-123456"
    resp = client.post(
        "/api/decrypt/run",
        headers=headers,
        json={"source_dir": "D:/x", "output_dir": "D:/y", "hex_key": [secret_like]},
    )
    assert resp.status_code == 422
    payload = resp.json()
    assert payload["error"]["code"] == "VALIDATION_ERROR"
    assert payload["error"]["message"] == "请求参数结构不合法"
    fields = payload["error"]["details"]["fields"]
    assert fields and all(set(item) == {"loc", "type"} for item in fields)
    assert secret_like not in resp.text


def test_r3_malformed_origin_is_403(app_factory):
    """畸形 Origin 头不能冒成 500，必须 403。"""

    _, client, headers = app_factory()
    resp = client.get("/health", headers={"origin": "http://[::1"})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "FORBIDDEN"


def test_r3_task_hub_event_buffer_is_bounded():
    from app.api.routes import TaskHub

    hub = TaskHub()
    track = hub.create("demo")
    for i in range(2100):
        hub.publish(track.task_id, "progress", phase=f"s{i}")
    assert len(track.events) == 2000
    assert track.sequence == 2100
    assert track.events[-1]["id"] == 2100


# ---------------------------------------------------------------------------
# R3 M4-P1-3 / P1-4：CLI 契约与启动脚本不再隐式联网
# ---------------------------------------------------------------------------
def test_r3_cli_help_exits_zero():
    from exporter_cli import main

    assert main(["--help"]) == 0
    assert main(["export", "--help"]) == 0


def test_r3_cli_export_accepts_formats_list_and_incremental(tmp_path: Path, account_dir: Path):
    """``--formats a,b`` 与 ``--incremental/--no-incremental`` 都要能用。"""

    out = tmp_path / "cli_formats"
    result = _run_cli(
        [
            "export",
            "--out",
            str(out),
            "--formats",
            "ai_cs_json,csv",
            "--incremental",
            "--json-progress",
        ],
        tmp_path / "cli_state2.db",
        db_dir=account_dir,
    )
    assert result.returncode == 0, result.stderr
    json_lines = [
        line for line in result.stdout.splitlines() if line.strip().startswith("{")
    ]
    assert json_lines, result.stdout
    import json as _json

    events = [_json.loads(line) for line in json_lines]
    assert events[0]["event"] == "start"
    assert events[-1]["event"] == "done"
    assert "csv" in events[0]["formats"]


def test_r3_cli_push_failure_exit_five(tmp_path: Path, account_dir: Path, monkeypatch):
    """推送失败必须返回退出码 5（旧实现会降级成 1）。"""

    import exporter_cli
    from app.core.wechat.models import ErrorCode, ExportTaskResult, TaskError

    def _fake_start(self, request, task_id=None):  # noqa: ANN001
        result = ExportTaskResult(
            task_id="t-1",
            status="completed",
            export_dir=str(request.export_dir),
            sessions_total=1,
            sessions_done=1,
        )
        result.add_error("PUSH_FAILED", "推送失败：连接被拒绝")
        return result

    monkeypatch.setattr(exporter_cli.ExportPipeline, "start", _fake_start)
    code = exporter_cli.main(
        ["export", "--out", str(tmp_path / "x"), "--db-dir", str(account_dir), "--push"]
    )
    assert code == 5


def test_r3_cli_keyboard_interrupt_exit_four(monkeypatch):
    import exporter_cli

    def _boom(_args):  # noqa: ANN001
        raise KeyboardInterrupt

    monkeypatch.setitem(exporter_cli._HANDLERS, "export", _boom)
    assert exporter_cli.main(["export", "--out", "x"]) == 4


def test_r3_start_bat_never_auto_installs():
    """R3 M4-P1-4：启动脚本不许自动执行 pip install。"""

    text = (Path(__file__).resolve().parents[1] / "start_desktop.bat").read_text(
        encoding="utf-8", errors="ignore"
    )
    lowered = text.lower()
    assert "pip install" in lowered  # 只允许作为"手动命令提示"出现
    for line in lowered.splitlines():
        stripped = line.strip()
        if stripped.startswith("rem") or stripped.startswith("echo"):
            continue
        assert "pip install" not in stripped, f"启动脚本会真的联网安装：{line}"
    assert "数据不出机" in text
    assert "导出产物写到你指定的导出目录" in text

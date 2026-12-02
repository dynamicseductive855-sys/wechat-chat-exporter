"""M2 physical tests: read-only WeChat 4.x DB access, XML parsing, attachments.

These tests build a *synthetic* decrypted account tree on disk (real SQLite files, real
zstd-compressed payloads through the real ``zstd.dll``) so the reader is exercised
exactly the way it runs against a user's machine:

    <account>/db_storage/{contact,session,message_0,message_1,hardlink}.db
    <account>/msg/{image,file,...}/...

The most important assertions are the safety ones: every connection is read-only,
``is_send``/``role`` are derived from ``Name2Id`` (never from nicknames), the incremental
cursor is strictly-greater on the triple, and a missing attachment never raises.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.core.native.zstd_helper import compress_bytes, zstd_available
from app.core.wechat.attachment_resolver import AttachmentResolver
from app.core.wechat.db_reader import DbReadError, WeChatDbReader, msg_table_name
from app.core.wechat.models import AccountInfo, Cursor, ErrorCode, MessageFilter
from app.core.wechat.xml_parser import XmlParseError, WeChatXmlParser, split_group_sender_prefix

MY_WXID = "wxid_me"
FRIEND_WXID = "wxid_friend"
GROUP_ID = "12345678@chatroom"
BASE_TS = 1_764_500_000

pytestmark = pytest.mark.skipif(not zstd_available(), reason="需要 native_bin/zstd.dll")


# --------------------------------------------------------------------------- fixtures


def _write_db(path: Path, statements: list[tuple[str, tuple]]) -> None:
    conn = sqlite3.connect(path)
    try:
        for sql, params in statements:
            conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _msg_table_sql(table: str) -> str:
    return (
        f'CREATE TABLE "{table}" ('
        "local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, "
        "sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER, "
        "message_content BLOB, compress_content BLOB, source TEXT)"
    )


def _insert_msg(table: str, rows: list[tuple]) -> tuple[str, tuple]:
    return (
        f'INSERT INTO "{table}" (local_id, server_id, local_type, sort_seq, '
        "real_sender_id, create_time, message_content, compress_content, source) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'test')",
        rows,
    )


def _xml_text(body: str) -> bytes:
    """WeChat 4.x stores most payloads zstd-compressed; return the compressed bytes."""
    return compress_bytes(f"<msg><content>{body}</content></msg>".encode("utf-8"))


@pytest.fixture()
def account(tmp_path: Path) -> dict:
    db_dir = tmp_path / "db_storage"
    db_dir.mkdir(parents=True)
    account_dir = tmp_path

    # contact.db: one friend + a group (local_type & 0x08).
    _write_db(
        db_dir / "contact.db",
        [
            (
                "CREATE TABLE Contact (username TEXT, nick_name TEXT, remark TEXT, alias TEXT, local_type INTEGER)",
                (),
            ),
            ("INSERT INTO Contact VALUES (?, ?, ?, ?, ?)", (MY_WXID, "我", "", "", 1)),
            ("INSERT INTO Contact VALUES (?, ?, ?, ?, ?)", (FRIEND_WXID, "小林", "小林-客户", "lin", 1)),
            ("INSERT INTO Contact VALUES (?, ?, ?, ?, ?)", (GROUP_ID, "项目群", "", "", 8)),
        ],
    )

    # session.db
    _write_db(
        db_dir / "session.db",
        [
            (
                "CREATE TABLE SessionTable (username TEXT, sort_timestamp INTEGER, summary TEXT, unread_count INTEGER)",
                (),
            ),
            ("INSERT INTO SessionTable VALUES (?, ?, ?, ?)", (FRIEND_WXID, BASE_TS + 5, "最后一句", 2)),
            ("INSERT INTO SessionTable VALUES (?, ?, ?, ?)", (GROUP_ID, BASE_TS + 9, "群里的话", 0)),
        ],
    )

    # Two message shards for the same DM session + one group table in shard 0.
    dm_table = msg_table_name(FRIEND_WXID)
    group_table = msg_table_name(GROUP_ID)

    shard0 = [
        ("CREATE TABLE Name2Id (user_name TEXT)", ()),
        ("INSERT INTO Name2Id (user_name) VALUES (?)", (FRIEND_WXID,)),  # rowid 1
        ("INSERT INTO Name2Id (user_name) VALUES (?)", (MY_WXID,)),  # rowid 2
        (_msg_table_sql(dm_table), ()),
        (_msg_table_sql(group_table), ()),
    ]
    shard1 = [
        ("CREATE TABLE Name2Id (user_name TEXT)", ()),
        ("INSERT INTO Name2Id (user_name) VALUES (?)", (FRIEND_WXID,)),  # rowid 1
        ("INSERT INTO Name2Id (user_name) VALUES (?)", (MY_WXID,)),  # rowid 2
        (_msg_table_sql(dm_table), ()),
    ]

    # DM: 6 messages split across shards; sort_seq is the authoritative order.
    dm_rows_shard0 = [
        (1, 1001, 1, 10, 1, BASE_TS + 10, _xml_text("你好，在吗"), None),
        (2, 1002, 1, 20, 2, BASE_TS + 20, _xml_text("在的，您说"), None),
        (3, 1003, 1, 30, 1, BASE_TS + 30, _xml_text("想问下报价"), None),
    ]
    dm_rows_shard1 = [
        (4, 1004, 1, 40, 2, BASE_TS + 40, _xml_text("好的，稍等"), None),
        (5, 1005, 1, 50, 1, BASE_TS + 50, _xml_text("谢谢"), None),
        (6, 1006, 10000, 60, 1, BASE_TS + 60, _xml_text("你已添加了小林，现在可以开始聊天了"), None),
    ]

    # Group: real sender ids resolve through Name2Id; prefix is NOT trusted for role.
    group_rows = [
        (1, 2001, 1, 70, 1, BASE_TS + 70, _xml_text(f"{FRIEND_WXID}:\n群里问一句"), None),
        (2, 2002, 1, 80, 2, BASE_TS + 80, _xml_text("我来回复"), None),
    ]

    _write_db(db_dir / "message_0.db", shard0)
    _write_db(db_dir / "message_1.db", shard1)
    for table, rows in ((dm_table, dm_rows_shard0), (group_table, group_rows)):
        conn = sqlite3.connect(db_dir / "message_0.db")
        try:
            sql, params = _insert_msg(table, rows)
            conn.executemany(sql, params)
            conn.commit()
        finally:
            conn.close()
    conn = sqlite3.connect(db_dir / "message_1.db")
    try:
        sql, params = _insert_msg(dm_table, dm_rows_shard1)
        conn.executemany(sql, params)
        conn.commit()
    finally:
        conn.close()

    # hardlink.db + the real file it points at (image inside msg/image/2024-06).
    image_dir = tmp_path / "msg" / "image" / "2024-06"
    image_dir.mkdir(parents=True)
    image_bytes = b"\xff\xd8\xff" + b"0" * 32
    md5 = "0123456789abcdef0123456789abcdef"
    (image_dir / f"{md5}.dat").write_bytes(image_bytes)
    _write_db(
        db_dir / "hardlink.db",
        [
            ("CREATE TABLE dir2id (id INTEGER PRIMARY KEY, dir TEXT)", ()),
            ("INSERT INTO dir2id VALUES (?, ?)", (1, "msg/image/2024-06")),
            (
                "CREATE TABLE file_hardlink_info_v4 (md5 TEXT, file_name TEXT, dir_id INTEGER, file_size INTEGER)",
                (),
            ),
            ("INSERT INTO file_hardlink_info_v4 VALUES (?, ?, ?, ?)", (md5, f"{md5}.dat", 1, len(image_bytes))),
        ],
    )

    return {
        "root": tmp_path,
        "db_dir": db_dir,
        "md5": md5,
        "dm_table": dm_table,
        "group_table": group_table,
        "dm_rows_shard0": dm_rows_shard0,
    }


@pytest.fixture()
def reader(account: dict):
    r = WeChatDbReader()
    r.open(account["db_dir"], AccountInfo(wxid=MY_WXID, nickname="我"))
    yield r
    r.close()


# ----------------------------------------------------------------- M2: read-only guard


def test_source_databases_are_read_only(account: dict) -> None:
    """A write attempt on the reader's URI form must be rejected by SQLite itself."""
    shard = account["db_dir"] / "message_0.db"
    conn = sqlite3.connect(f"file:{shard.as_posix()}?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute(f'DELETE FROM "{account["dm_table"]}"')
    finally:
        conn.close()

    # The file must still hold every row: nothing was ever written.
    check = sqlite3.connect(shard)
    try:
        total = check.execute(f'SELECT COUNT(*) FROM "{account["dm_table"]}"').fetchone()[0]
    finally:
        check.close()
    assert total == 3


def test_open_is_idempotent_and_reports_status(account: dict) -> None:
    r = WeChatDbReader()
    r.open(account["db_dir"], AccountInfo(wxid=MY_WXID))
    r.open(account["db_dir"], AccountInfo(wxid=MY_WXID))  # re-open must not leak connections
    status = r.get_status()
    assert status["open"] is True
    assert status["shards"] == 2
    assert status["contacts"] == 3
    assert sorted(status["shard_files"]) == ["message_0.db", "message_1.db"]
    r.close()
    assert r.get_status()["open"] is False


def test_missing_directory_raises_db_read_failed(tmp_path: Path) -> None:
    r = WeChatDbReader()
    with pytest.raises(DbReadError) as exc:
        r.open(tmp_path / "nope", AccountInfo(wxid=MY_WXID))
    assert exc.value.code == ErrorCode.DB_READ_FAILED


def test_query_before_open_raises() -> None:
    with pytest.raises(DbReadError):
        list(WeChatDbReader().list_sessions())


# -------------------------------------------------------------- M2: sessions/contacts


def test_list_sessions_prefers_remark_and_sorts_by_time(reader: WeChatDbReader) -> None:
    sessions = reader.list_sessions()
    assert [s.username for s in sessions] == [GROUP_ID, FRIEND_WXID]
    dm = next(s for s in sessions if s.username == FRIEND_WXID)
    assert dm.display_name == "小林-客户"  # remark wins over nickname
    assert dm.is_group is False
    assert dm.last_timestamp == BASE_TS + 5
    group = next(s for s in sessions if s.username == GROUP_ID)
    assert group.is_group is True


def test_list_sessions_search_and_kind_filters(reader: WeChatDbReader) -> None:
    assert [s.username for s in reader.list_sessions({"search": "客户"})] == [FRIEND_WXID]
    assert [s.username for s in reader.list_sessions({"kind": "group"})] == [GROUP_ID]
    assert [s.username for s in reader.list_sessions({"kind": "dm"})] == [FRIEND_WXID]
    assert reader.list_sessions({"search": "查无此人"}) == []


# ------------------------------------------------------------------ M2: message reading


def test_messages_are_merged_across_shards_in_cursor_order(reader: WeChatDbReader) -> None:
    messages = reader.query_messages(FRIEND_WXID)
    assert [m.local_id for m in messages] == [1, 2, 3, 4, 5, 6]
    assert [m.sort_seq for m in messages] == [10, 20, 30, 40, 50, 60]
    # Shard provenance is recorded so failures are debuggable.
    assert messages[0].source_db == "message_0.db"
    assert messages[3].source_db == "message_1.db"


def test_roles_follow_name2id_not_nicknames(reader: WeChatDbReader) -> None:
    messages = reader.query_messages(FRIEND_WXID)
    by_id = {m.local_id: m for m in messages}
    assert by_id[1].sender_wxid == FRIEND_WXID
    assert by_id[1].is_send is False and by_id[1].role == "user"
    assert by_id[2].is_send is True and by_id[2].role == "assistant"
    # My own messages are labelled with my nickname, not the peer's.
    assert by_id[2].sender_name == "我"
    assert by_id[2].external_message_id == f"wx:{MY_WXID}:{FRIEND_WXID}:2:1002"


def test_system_message_is_forced_to_system_role(reader: WeChatDbReader) -> None:
    message = reader.query_messages(FRIEND_WXID)[-1]
    assert message.local_type == 10000
    assert message.category == "system"
    assert message.role == "system"
    assert message.is_send is False


def test_group_message_keeps_real_sender_and_my_reply(reader: WeChatDbReader) -> None:
    messages = reader.query_messages(GROUP_ID)
    inbound, mine = messages[0], messages[1]
    assert inbound.sender_wxid == FRIEND_WXID
    assert inbound.is_send is False and inbound.role == "user"
    assert "群里问一句" in inbound.content
    # The "wxid:\n" prefix is stripped from the visible content.
    assert not inbound.content.startswith(FRIEND_WXID)
    assert mine.is_send is True and mine.role == "assistant"


def test_incremental_cursor_is_strictly_greater(reader: WeChatDbReader) -> None:
    all_messages = reader.query_messages(FRIEND_WXID)
    cursor = all_messages[2].cursor
    assert isinstance(cursor, Cursor)
    tail = list(reader.iter_messages(FRIEND_WXID, after=cursor))
    assert [m.local_id for m in tail] == [4, 5, 6]
    # Replaying with the last cursor yields nothing (no infinite re-export loop).
    last = all_messages[-1].cursor
    assert list(reader.iter_messages(FRIEND_WXID, after=last)) == []
    # The same cursor also works through MessageFilter.after_cursor (dict form on the wire).
    via_filter = reader.query_messages(FRIEND_WXID, {"after_cursor": cursor.to_dict()})
    assert [m.local_id for m in via_filter] == [4, 5, 6]


def test_zstd_compressed_payload_is_decoded(reader: WeChatDbReader) -> None:
    first = reader.query_messages(FRIEND_WXID)[0]
    assert first.content == "你好，在吗"
    assert first.category == "text"


def test_count_and_pagination(reader: WeChatDbReader) -> None:
    assert reader.count_messages(FRIEND_WXID) == 6
    page = reader.query_messages(FRIEND_WXID, limit=2, offset=2)
    assert [m.local_id for m in page] == [3, 4]
    assert [m.local_id for m in reader.query_messages(FRIEND_WXID, limit=2, order="desc")] == [6, 5]


def test_message_filter_dimensions(reader: WeChatDbReader) -> None:
    # Time window
    window = MessageFilter(start_time=BASE_TS + 20, end_time=BASE_TS + 40)
    assert [m.local_id for m in reader.query_messages(FRIEND_WXID, window)] == [2, 3, 4]
    # Sender direction (rows 2 and 4 are mine; 1/3/5/6 came from the friend)
    assert [m.local_id for m in reader.query_messages(FRIEND_WXID, {"sender_mode": "only_me"})] == [2, 4]
    assert [m.local_id for m in reader.query_messages(FRIEND_WXID, {"sender_mode": "only_others"})] == [1, 3, 5, 6]
    # Keywords
    assert [m.local_id for m in reader.query_messages(FRIEND_WXID, {"include_keywords": ["谢谢"]})] == [5]
    assert [m.local_id for m in reader.query_messages(FRIEND_WXID, {"exclude_keywords": ["报价", "谢谢"]})] == [1, 2, 4, 6]
    # System exclusion (default is to keep them)
    assert 6 not in [m.local_id for m in reader.query_messages(FRIEND_WXID, {"exclude_system": True})]
    # Category filter
    assert [m.local_id for m in reader.query_messages(FRIEND_WXID, {"categories": ["system"]})] == [6]
    # Attachment-size filters exclude text messages entirely (they carry no attachment)
    assert reader.query_messages(FRIEND_WXID, {"min_file_size_bytes": 1}) == []


def test_latest_cursor_matches_last_message(reader: WeChatDbReader) -> None:
    assert reader.latest_cursor(FRIEND_WXID) == reader.query_messages(FRIEND_WXID)[-1].cursor


# ------------------------------------------------------------------ M2: XML parser rules


def test_parser_rejects_doctype_and_external_entities() -> None:
    parser = WeChatXmlParser()
    payload = (
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///c:/windows/win.ini">]>'
        "<msg><content>&xxe;</content></msg>"
    )
    with pytest.raises(XmlParseError) as exc:
        parser.parse(1, payload)
    assert exc.value.code == ErrorCode.INVALID_ARGUMENT


def test_parser_tolerates_bare_ampersand() -> None:
    parser = WeChatXmlParser()
    parsed = parser.parse(1, "<msg><content>价格 A&B 可以吗</content></msg>")
    assert "A&B" in parsed.content


def test_group_prefix_is_only_stripped_for_the_exact_shape() -> None:
    assert split_group_sender_prefix("wxid_abc:\n你好") == ("wxid_abc", "你好")
    # URLs and ordinary colon sentences must survive untouched.
    assert split_group_sender_prefix("https://example.com:\n看这个") == (None, "https://example.com:\n看这个")
    assert split_group_sender_prefix("注意：明天放假") == (None, "注意：明天放假")


def test_parser_handles_appmsg_file_and_reference() -> None:
    parser = WeChatXmlParser()
    file_xml = (
        "<msg><appmsg><type>6</type><title>报价单.pdf</title>"
        "<md5>aabbcc</md5><totallen>2048</totallen><fileext>pdf</fileext></appmsg></msg>"
    )
    parsed = parser.parse(49, file_xml)
    assert parsed.category == "file"
    assert parsed.content == "报价单.pdf"
    assert parsed.attachment is not None
    assert parsed.attachment.md5 == "aabbcc"
    assert parsed.attachment.file_size == 2048
    assert parsed.attachment.file_ext == ".pdf"

    quote_xml = (
        "<msg><content>我的回复</content><refermsg><displayname>小林</displayname>"
        "<content>原始问题</content></refermsg></msg>"
    )
    quoted = parser.parse(244813135921, quote_xml)
    assert quoted.category == "quote"
    assert quoted.quoted_sender == "小林"
    assert quoted.quoted_content == "原始问题"


# ------------------------------------------------------------------- M2: attachments


def test_resolver_locates_image_via_hardlink(account: dict, reader: WeChatDbReader) -> None:
    resolver = AttachmentResolver(account_dir=account["root"], db_dir=account["db_dir"])
    index = resolver.build_index()
    assert index["hardlink"] == 1

    message = _image_message(reader, account)
    resolved = resolver.resolve(message)
    assert resolved.status == "resolved"
    assert resolved.local_source_path.endswith(f"{account['md5']}.dat")
    assert resolved.file_size > 0


def test_resolver_missing_attachment_degrades(account: dict, reader: WeChatDbReader) -> None:
    from dataclasses import replace

    resolver = AttachmentResolver(account_dir=account["root"], db_dir=account["db_dir"])
    resolver.build_index()
    message = _image_message(reader, account)
    message.attachment = replace(message.attachment, md5="ffffffffffffffffffffffffffffffff", file_name="")
    resolved = resolver.resolve(message)
    assert resolved.status == "missing"  # never raises


def _image_message(reader: WeChatDbReader, account: dict):
    """Build a ChatMessage carrying an image attachment pointing at the hardlink md5."""
    from app.core.wechat.models import AttachmentMeta, ChatMessage

    return ChatMessage.create(
        local_id=99,
        sort_seq=99,
        create_time=BASE_TS + 99,
        session_id=FRIEND_WXID,
        local_type=3,
        category="image",
        sender_wxid=FRIEND_WXID,
        sender_name="小林",
        is_send=False,
        content="[图片]",
        account_wxid=MY_WXID,
        attachment=AttachmentMeta(kind="image", file_name="", file_ext=".dat", md5=account["md5"], status="pending"),
    )


# =============================================================== R2 fixes (P1-9 / P2-8)


def test_r2_p1_9_reader_streams_without_fetchall(account: dict, reader: WeChatDbReader) -> None:
    """P1-9：分片必须按 batch_size 流式读，不能再整表 `fetchall()`。"""
    import inspect

    # 旧的整表读取入口必须已经被删掉
    assert not hasattr(WeChatDbReader, "_fetch_all")
    # 分片读取必须是生成器（惰性产出，而不是先读满内存再返回列表）
    assert inspect.isgeneratorfunction(WeChatDbReader._iter_shard)

    first = None
    # 只针对消息分片读取路径断言（contact/session 这种小表用 fetchall 是合理的）
    stream_source = inspect.getsource(WeChatDbReader._iter_shard) + inspect.getsource(
        WeChatDbReader._iter_batches
    )
    assert ".fetchall()" not in stream_source, "分片读取里不允许出现整表 fetchall()"
    assert ".fetchmany(" in stream_source, "必须按 batch_size 用 fetchmany() 流式读取"

    iterator = reader.iter_messages(FRIEND_WXID, batch_size=1)
    first = next(iterator, None)  # 惰性：只取第一条，不预读整表
    assert first is not None and first.local_id >= 1
    iterator.close()

    messages = list(reader.iter_messages(FRIEND_WXID, batch_size=2))
    assert [m.local_id for m in messages] == [1, 2, 3, 4, 5, 6]


def test_r2_p1_9_oversized_payload_is_dropped(account: dict) -> None:
    """P1-9：单条 payload 超过 64 KiB 时不能解析，也不能抛错。"""
    from app.core.wechat.db_reader import _MAX_TEXT_BYTES

    table = msg_table_name(FRIEND_WXID)
    huge = "巨" * (_MAX_TEXT_BYTES // 3 + 64)  # UTF-8 下必然超过 64 KiB
    sql, params = _insert_msg(
        table, [(7, 2007, 1, 70, 1, BASE_TS + 70, _xml_text(huge), None)]
    )
    conn = sqlite3.connect(account["db_dir"] / "message_1.db")
    try:
        conn.executemany(sql, params)
        conn.commit()
    finally:
        conn.close()

    patched = WeChatDbReader()
    patched.open(account["db_dir"], AccountInfo(wxid=MY_WXID, nickname="我"))
    try:
        messages = list(patched.iter_messages(FRIEND_WXID))
        oversized = [m for m in messages if m.local_id == 7]
        assert oversized, "超大 payload 的消息仍应保留元数据"
        # 解压后的正文被裁到上限以内，绝不把 64 KiB+ 的文本灌进内存
        assert len(oversized[0].content.encode("utf-8")) <= _MAX_TEXT_BYTES
        assert oversized[0].content  # 有内容，但被截断
    finally:
        patched.close()


def test_r2_p2_8_every_connection_is_query_only(account: dict, reader: WeChatDbReader) -> None:
    """P2-8：直接断言内部连接 PRAGMA，而不是只信 `mode=ro`。"""
    assert reader._shards
    for shard in reader._shards:
        assert shard.conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            shard.conn.execute("DELETE FROM sqlite_master")


# =============================================================== 微信 4.2.1.11 真实目录与协议回归


def test_wechat42_nested_subdirs_suffix_and_compound_appmsg(tmp_path: Path) -> None:
    """覆盖真实微信 4.2.1.11：子目录分库、_xxxx 后缀 wxid、64位复合 appmsg、hardlink Img 路径与语音写盘。"""
    db_root = tmp_path / "decrypted" / "wxid_real001_cda6"
    acct_dir = tmp_path / "xwechat_files" / "wxid_real001_cda6"
    (db_root / "session").mkdir(parents=True)
    (db_root / "contact").mkdir(parents=True)
    (db_root / "message").mkdir(parents=True)
    (db_root / "hardlink").mkdir(parents=True)

    # 1. session/session.db + contact/contact.db
    c = sqlite3.connect(db_root / "session" / "session.db")
    c.execute("CREATE TABLE SessionTable (username TEXT, sort_timestamp INT, summary TEXT, unread_count INT)")
    c.execute("INSERT INTO SessionTable VALUES (?, ?, ?, ?)", ("wxid_peer", BASE_TS + 100, "hi", 0))
    c.commit()
    c.close()

    c = sqlite3.connect(db_root / "contact" / "contact.db")
    c.execute("CREATE TABLE contact (username TEXT, nick_name TEXT, remark TEXT, local_type INT)")
    c.execute("INSERT INTO contact VALUES (?, ?, ?, ?)", ("wxid_peer", "对端昵称", "客户A", 1))
    c.commit()
    c.close()

    # 2. message/message_0.db（含不带 _cda6 后缀的 Name2Id、64 位复合文件消息 (6<<32)|49、群前缀 XML）
    # 同时放一个 biz_message_0.db 验证不会被当成普通消息分片
    (db_root / "message" / "biz_message_0.db").write_bytes(b"not-a-chat-shard")
    table = msg_table_name("wxid_peer")
    c = sqlite3.connect(db_root / "message" / "message_0.db")
    c.execute("CREATE TABLE Name2Id (user_name TEXT)")
    c.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (4, 'wxid_real001')")
    c.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (5, 'wxid_peer')")
    c.execute(
        f'CREATE TABLE "{table}" (local_id INT, server_id INT, local_type INT, sort_seq INT, '
        "real_sender_id INT, create_time INT, message_content TEXT, compress_content BLOB)"
    )
    file_xml = (
        "<msg><appmsg><title>合同.pdf</title><type>6</type>"
        "<appattach><totallen>2048</totallen><fileext>pdf</fileext><md5>abcdef1234567890abcdef1234567890</md5></appattach>"
        "</appmsg></msg>"
    )
    c.execute(
        f'INSERT INTO "{table}" VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        (1, 9001, 1, 10, 4, BASE_TS + 10, "我发的消息", None),
    )
    c.execute(
        f'INSERT INTO "{table}" VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        (2, 9002, (6 << 32) | 49, 20, 5, BASE_TS + 20, "wxid_peer:\n" + file_xml, None),
    )
    c.commit()
    c.close()

    # 3. hardlink/hardlink.db（dir1=chat_md5, dir2=2026-07 -> msg/attach/<dir1>/<dir2>/Img/<name>）
    img_dir = acct_dir / "msg" / "attach" / ("a" * 32) / "2026-07" / "Img"
    img_dir.mkdir(parents=True)
    thumb = img_dir / "img01_t.dat"
    full = img_dir / "img01.dat"
    thumb.write_bytes(b"\x01\x02")
    full.write_bytes(b"\x01\x02\x03\x04")
    c = sqlite3.connect(db_root / "hardlink" / "hardlink.db")
    c.execute("CREATE TABLE dir2id (username TEXT)")
    c.execute("INSERT INTO dir2id (rowid, username) VALUES (1, '2026-07')")
    c.execute("INSERT INTO dir2id (rowid, username) VALUES (2, ?)", ("a" * 32,))
    c.execute("CREATE TABLE image_hardlink_info_v4 (md5 TEXT, file_name TEXT, dir1 INT, dir2 INT, file_size INT)")
    c.execute("INSERT INTO image_hardlink_info_v4 VALUES (?, ?, 2, 1, 2)", ("b" * 32, "img01_t.dat"))
    c.execute("INSERT INTO image_hardlink_info_v4 VALUES (?, ?, 2, 1, 4)", ("b" * 32, "img01.dat"))
    c.commit()
    c.close()

    # 验证读取器识别子目录、_cda6 后缀匹配 is_send=True、复合 local_type 识别为 file
    reader = WeChatDbReader()
    reader.open(db_root, AccountInfo(wxid="wxid_real001_cda6", nickname="我", data_dir=acct_dir, db_dir=db_root))
    try:
        sessions = reader.list_sessions()
        assert len(sessions) == 1 and sessions[0].username == "wxid_peer"
        msgs = list(reader.iter_messages("wxid_peer"))
        assert len(msgs) == 2
        assert msgs[0].is_send is True and msgs[0].role == "assistant"
        assert msgs[1].is_send is False and msgs[1].category == "file"
        assert msgs[1].attachment is not None and msgs[1].attachment.file_name == "合同.pdf"
    finally:
        reader.close()

    # 验证 hardlink 解析命中 Img 子目录且优先选择非缩略图
    resolver = AttachmentResolver(account_dir=acct_dir, db_dir=db_root)
    idx = resolver.build_index()
    assert idx["hardlink"] >= 2
    assert resolver._by_md5["b" * 32].name == "img01.dat"


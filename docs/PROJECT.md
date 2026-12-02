# WeChat Chat Exporter 工程契约总纲

版本：R0（架构与接口契约锁定）  
状态：作为 M1–M4 实现、代码审查与黑盒验收的唯一项目级契约；若实现方案与本文冲突，以本文为准，必须先提交契约变更。  
范围：本地 Windows 桌面应用；微信 4.x 数据只读解析、筛选、导出、附件归档，并可选推送至 `wechat-ai-cs`。

## 1. 架构边界与通用约定

依赖方向固定为 `M1 → M2 → M3 → M4` 的调用编排方向；M1 不依赖上层。M2 仅将数据源规范化，不写应用状态或导出物。M3 调用 M2、M1 的服务接口，不直接处理 HTTP/UI。M4 负责协议校验、鉴权、调度和展示，不承载解密、SQL、导出或学习算法。跨层只传本文件定义的模型、DTO、结果和错误对象。

除本地状态库、应用配置及用户明确指定的导出目标外，任何模块不得改写微信原始库、解密源库或 EchoTrace 文件。时间戳内部统一使用 UTC Unix 秒整数；对外 JSON 使用 RFC 3339 UTC（末尾 `Z`）。文本统一 UTF-8。分页排序键为 `(sort_seq, create_time, local_id)` 升序且稳定。

### 1.1 错误对象与错误码

领域层抛出 `ExporterError(code: ErrorCode, message: str, retryable: bool = False, details: dict[str, Any] = {})`。`message` 面向用户且不得包含密钥、原始聊天正文或完整本地敏感路径；`details` 只允许非敏感诊断字段。API 将其序列化为 `{"error":{"code":"...","message":"...","details":{}}}`。未知异常映射 `INTERNAL_ERROR`，只在受控日志保存 traceback，且日志不得写聊天正文、凭据或密钥。

| ErrorCode | 语义 | HTTP 映射 |
|---|---|---:|
| `INVALID_ARGUMENT` | 参数、筛选器、格式或命名模板非法 | 400 |
| `UNAUTHENTICATED` | 缺少/无效/过期 Session Token | 401 |
| `FORBIDDEN` | Token 有效但路径、资源或操作不在授权边界内 | 403 |
| `NOT_FOUND` | 会话、任务、文件或资源不存在 | 404 |
| `VALIDATION_ERROR` | 请求结构/字段类型不符合 schema | 422 |
| `CONFLICT` | 重复任务、状态冲突、游标版本冲突 | 409 |
| `SOURCE_UNAVAILABLE` | 微信目录、库或原生依赖不可用 | 503 |
| `KEY_INVALID` | 密钥格式错误或无法验证 | 422 |
| `DECRYPT_FAILED` | 原生解密失败 | 422 |
| `DB_READ_FAILED` | SQLite 只读查询或 schema 不兼容 | 422 |
| `ATTACHMENT_MISSING` | 附件未定位；作为部分结果时不使任务整体失败 | 200/任务完成摘要 |
| `PATH_REJECTED` | 路径越界、链接逃逸或非法文件名 | 403 |
| `CANCELLED` | 任务已取消 | 任务状态 `cancelled` |
| `PUSH_AUTH_FAILED` | 下游登录拒绝 | 502 |
| `PUSH_FAILED` | 下游连接/导入失败 | 502 |
| `INTERNAL_ERROR` | 未分类服务端错误 | 500 |

输入 schema 错误统一 422；业务参数值非法 400；身份认证 401；已认证但资源越界/禁止操作 403；资源不存在 404。不能将所有异常压成 400。

## 2. M1：`native/decrypt/discovery`

边界：原生 DLL/EXE 生命周期、密钥提取、数据库解密、zstd 解压、`.dat` 图片解密及本机数据源/EchoTrace 探测。原生层不得解析消息业务语义；文件操作须校验源/目标边界，并且任何密钥仅在内存短时使用。

| 类/函数 | 精确接口 | 返回契约 |
|---|---|---|
| `NativeBinaryLoader` | `locate(name: str) -> Path`; `validate() -> NativeStatus`; `sync_to_project(names: Sequence[str]) -> list[Path]` | 优先项目 `native_bin/`，再按批准方案探测 EchoTrace；状态含 `ready`, `binaries: dict[str, str]`（仅状态/版本，不含密钥）, `missing: list[str]`。复制必须原子落盘且校验哈希。 |
| `GoDecryptor` | `validate_key(db_path: Path, hex_key: str) -> bool`; `decrypt_database(input_path: Path, output_path: Path, hex_key: str) -> DecryptResult`; `force_unlock_file(file_path: Path) -> None`; `close_self_file_handles(file_path: Path) -> None` | `DecryptResult={source, output, bytes_written, sha256, success}`；失败分别 `KEY_INVALID`/`DECRYPT_FAILED`，不留下可被误认为完整的目标库。不得对源库调用写接口。 |
| `WxKeyExtractor` | `extract(target_pid: int, timeout_seconds: float, progress: ProgressCallback | None = None) -> KeyExtractionResult`; `cleanup() -> None` | `{key_hex, target_pid, elapsed_ms}`；密钥只供调用者内存接收，进度事件不得携带 key；所有退出路径执行 `cleanup()`。 |
| `ZstdHelper` | `decompress(data: bytes, max_output_bytes: int = 32_000_000) -> bytes` | 解压字节；超上限、损坏帧或不支持帧抛 `DB_READ_FAILED`，不得无限分配。 |
| `DatImageDecryptor` | `decrypt(source: Path, destination: Path, xor_key: int | None = None, aes_key: bytes | None = None) -> DecryptResult` | 只接受已识别 V3/V4 头型，按魔数验证输出格式；密钥缺失/错误分别 `KEY_INVALID`/`DECRYPT_FAILED`。目标写入采用临时文件+原子替换。 |
| `EnvironmentDiscoverer` | `discover() -> DiscoveryResult`; `read_echotrace_config() -> EchoTraceConfig | None` | `{wechat_accounts: list[AccountInfo], echotrace: {found, data_dir, decrypted_db_dir}, native: NativeStatus, warnings: list[str]}`；配置预览禁止返回密钥原值，只给 `has_*` 与掩码。 |

`ProgressCallback` 形式为 `Callable[[ProgressEvent], None]`，事件结构见 §7。M1 不负责决定“自己/客户”角色，不更新增量导出游标。

## 3. M2：`wechat 4.x db_reader/xml_parser/attachment_resolver`

边界：从已解密 SQLite 只读连接读取微信 4.x schema，将多库数据转为 §3.1 规范模型，并定位附件。所有 SQLite URI 必须用 `mode=ro`；连接设置 `PRAGMA query_only=ON`，不得执行 `ATTACH` 到可写库或任何 DDL/DML。每个查询使用有界批次。

### 3.1 规范数据模型

以 `app/core/wechat/models.py` 为共享模型定义位置。必需类：`AccountInfo`, `ContactInfo`, `ChatSession`, `AttachmentMeta`, `ChatMessage`, `StylePair`, `MessageFilter`, `ExportRequest`, `ExportTaskProgress`, `ExportTaskResult`, `AppConfig`。字段以现有 `models.py` 初稿为基础，增加 §8 所列稳定来源字段。

关键约束：

- `ChatMessage.is_send` 是微信数据库方向位；`role` 由 `is_send=True → assistant`，系统消息类型优先 `system`，其他消息为 `user`。群聊发送人由 `real_sender_id/Name2Id` 映射，不得用昵称或别名推断发送方向。`from_me` 对外严格等于 `is_send`。
- `created_at_iso` 必须由数据库 UTC epoch 秒确定性生成；同一源消息的导出重试不得产生新的当前时间。
- 原始压缩/XML 内容只供解析和故障诊断，不进入 AI-CS 导出或常规日志。解析失败可以保留原消息基本元数据，`content` 为空、`category=unknown` 并记录非敏感错误码。
- `AttachmentMeta.status` 仅允许 `pending|resolved|archived|missing|error`；档案路径为相对 POSIX 路径，不得以绝对路径输出。

### 3.2 接口

| 类 | 方法签名 | 返回契约 |
|---|---|---|
| `WeChatXmlParser` | `parse(local_type: int, payload: bytes | str) -> ParsedMessageContent`; `parse_appmsg(xml: str) -> ParsedAppMessage` | 返回 `{category, content, quoted_sender, quoted_content, attachment: AttachmentMeta | None, metadata: dict}`。压缩 XML 先调用 `ZstdHelper`；XML 使用安全解析器，禁用外部实体/DTD。 |
| `WeChatDbReader` | `open(db_dir: Path, account: AccountInfo) -> None`; `list_sessions(filter: SessionFilter | None = None) -> list[ChatSession]`; `iter_messages(session_id: str, filters: MessageFilter | None = None, after: Cursor | None = None, batch_size: int = 1000) -> Iterator[ChatMessage]`; `count_messages(session_id: str, filters: MessageFilter | None = None) -> int`; `close() -> None` | 会话依联系人备注/昵称/账号名稳定排序；消息按 `(sort_seq, create_time, local_id)` 严格升序。无效库/schema 抛 `DB_READ_FAILED`。打开与关闭需可重复，异常时关闭所有连接。 |
| `AttachmentResolver` | `resolve(message: ChatMessage, account_dir: Path) -> AttachmentMeta`; `resolve_many(messages: Iterable[ChatMessage], account_dir: Path) -> Iterator[tuple[ChatMessage, AttachmentMeta]]`; `build_index(account_dir: Path) -> AttachmentIndexResult` | 精确优先 hardlink/hash/name/时间映射，回退扫描必须限制在该账号允许的 `msg/{file,attach,image,video}` 根目录；无命中返回 `status=missing`，不抛全任务异常。 |

`Cursor={sort_seq: int, create_time: int, local_id: int}`。过滤采用闭区间起止时间、明确的 sender/category/关键词/附件扩展名规则；`after` 使用严格大于三元组，防分页重复和遗漏。

## 4. M3：`export/state_store/ai_style_processor/formatters/attachment_archiver/ai_cs_pusher/pipeline`

### 4.1 持久化与游标

`ExportStateStore(path: Path)` 提供：`initialize() -> None`; `get_config() -> AppConfig`; `update_config(patch: ConfigPatch) -> AppConfig`; `get_cursor(profile_id: str, account_wxid: str, session_id: str) -> Cursor | None`; `commit_session_cursor(profile_id: str, account_wxid: str, session_id: str, cursor: Cursor, export_id: str) -> None`; `record_task(result: ExportTaskResult) -> None`; `get_task(task_id: str) -> ExportTaskResult | None`; `cancel_task(task_id: str) -> bool`; `claim_attachment(profile_id: str, sha256: str, rel_path: str, metadata: AttachmentMeta) -> bool`。

游标更新必须与该会话的完整输出原子提交：先写临时产物、flush/fsync、验证可读，再原子替换最终产物并在同一 SQLite 事务记录完成和推进游标。会话未完成、输出异常、推送失败（当推送是任务必需步骤）、或收到取消时不得推进该会话游标。取消检查点在会话间及有界消息/附件批次间；已完整提交的前序会话可以保留游标，当前未完整会话重跑应幂等覆盖/去重。禁止先推进全局游标后写文件。

### 4.2 话术清洗

`AiStyleProcessor(mask_pii: bool = False, merge_window_seconds: int = 900, filter_injection: bool = True)`：`process(messages: Iterable[ChatMessage]) -> StyleProcessingResult`; `to_pairs(messages: Iterable[ChatMessage]) -> list[StylePair]`; `sanitize_text(text: str) -> str`。

输出 `StyleProcessingResult={messages: list[ChatMessage], pairs: list[StylePair], stats: {input, kept, placeholders, injection_filtered, pii_redacted}}`。仅 `text` 类型的 user→assistant 连续轮次形成话术对；15 分钟默认是相邻同角色碎片合并上限，时间差超过窗口或遇到 system/非文本/方向反转就截断，不跨会话。占位符按下游 `importer.py` 的图片、语音、视频、文件、表情、动画表情、位置、名片、链接、小程序、转账、红包、撤回中英标记过滤。过滤消息不删除原始普通聊天导出，只从学习对与 AI-CS 推送文本中排除。

过滤规则必须兼容下游 `learner.py` 的 `looks_like_injection` / `is_substantive` 意图，并在导出端加有界防护：规范化后文本最大长度 16 KiB；正则必须为线性/有界量词、禁止灾难性回溯；对外部文本不编译动态正则。拒绝明显要求模型忽略规则、泄露提示、执行指令或固定改口的样本，拒绝应记录计数而非原文。PII 脱敏为可选且默认尊重用户配置；手机号、身份证、银行卡、邮箱、微信号、订单/快递号按各自有界正则处理，按长模式优先，使用 `[PHONE]`、`[ID]`、`[BANK_CARD]`、`[EMAIL]`、`[WECHAT_ID]`、`[ORDER_ID]`。不得把脱敏结果用于覆盖源数据。

### 4.3 导出器

各导出器均实现 `ExporterFormatter`：`export(session: ChatSession, messages: Iterable[ChatMessage], output_path: Path, context: ExportContext) -> ExportArtifact`；`ExportArtifact={path: Path, format: str, record_count: int, sha256: str, bytes_written: int}`。全部输出 UTF-8；CSV 使用 UTF-8-SIG 以兼容 Excel，列头固定英文契约名。

- `WeChatAiCsJsonExporter`: 一个会话一个 JSON 文档，格式见 §5.1。
- `CsvExporter`: 一行一消息，列为 `contact_id,sender_id,sender_name,role,from_me,content,created_at,is_group,msg_type,external_message_id`，日期 ISO UTC，布尔值 `true/false`。满足下游导入器的 `_CSV_*_KEYS`；解析器未识别的 `from_me` 不可替代 `role`。
- `StylePairsJsonlExporter`: 一行一 `StylePair`，JSONL UTF-8；字段为 `question,answer,session_name,contact_id,timestamp,is_group,context_prev`。这是训练/阅读格式，不可当聊天记录批量导入格式。
- `MarkdownExporter`: 按日期与消息顺序输出，附件链接使用相对路径；正文按普通文本转义，不允许把聊天内容解释为 HTML。
- `ExcelExporter`: 聊天和附件各独立表；单元格公式注入防护（首字符 `= + - @` 加前置单引号）。

### 4.4 附件归档

`AttachmentArchiver(export_root: Path, state: ExportStateStore)`：`archive(message: ChatMessage, attachment: AttachmentMeta, template: str) -> AttachmentMeta`; `archive_many(items: Iterable[tuple[ChatMessage, AttachmentMeta]], template: str) -> ArchiveResult`; `write_manifest(items: Iterable[AttachmentManifestItem], output_path: Path) -> ExportArtifact`。

命名模板仅允许 `{session}`, `{category}`, `{YYYY-MM}`, `{YYYYMMDD}`, `{sender}`, `{filename}`。模板结果经净化后必须 `resolve()` 到 `export_root` 子孙目录；拒绝绝对路径、`..`、盘符/UNC、替代数据流、设备名、控制字符、保留分隔符、符号链接/junction 逃逸和空结果。最终路径逐级验证，文件以临时路径+原子替换写入。SHA-256 去重只复用已验证、仍位于 export_root 内的相对路径；manifest 每次消息引用均单独记录发送者、时间和前后各 2 条上下文。

### 4.5 下游推送与任务管线

`AiCsPusher(base_url: str, account_id: str, password: SecretStr, timeout: float = 15.0)`：`test_connection() -> PushConnectionResult`; `push_session(session: ChatSession, messages: Sequence[ChatMessage], extract_style_pairs: bool = True) -> PushSessionResult`; `close() -> None`。仅允许配置为 loopback 的 HTTP，或用户明确配置且经验证的 HTTPS 地址；不得将聊天数据发送到任意明文远端。先通过下游登录取得 Bearer Token，内存持有且不落日志/状态库；推送返回 `{contact_id, inserted_messages, skipped_duplicates, extracted_style_pairs}`。下游 API 不接受 `external_message_id`，详见 §5.3。

`ExportPipeline(reader: WeChatDbReader, resolver: AttachmentResolver, processor: AiStyleProcessor, formatters: Mapping[str, ExporterFormatter], archiver: AttachmentArchiver, state: ExportStateStore, pusher: AiCsPusher | None = None)`：`start(request: ExportRequest) -> ExportTaskResult`; `cancel(task_id: str) -> bool`; `get_status(task_id: str) -> ExportTaskResult | None`; `subscribe(task_id: str) -> AsyncIterator[ProgressEvent]`。每会话独立处理并提交；事件必须单调带 `sequence`，结束事件唯一。任务摘要包含完成/失败会话、消息数、话术对数、附件归档/去重/缺失数、输出文件与脱敏错误摘要。

## 5. `wechat-ai-cs` 严格数据契约

### 5.1 JSON 与 CSV

JSON 顶层每文件对应一个会话：

```json
{
  "contact_id": "wxid_or_chatroom_id",
  "nickname": "会话显示名",
  "is_group": false,
  "exported_at": "2026-12-01T00:00:00Z",
  "messages": [
    {
      "contact_id": "wxid_or_chatroom_id",
      "sender_id": "真实发送者 wxid",
      "sender_name": "备注/昵称/微信号",
      "role": "user",
      "from_me": false,
      "content": "消息正文或占位文本",
      "created_at": "2026-11-30T10:12:05Z",
      "is_group": false,
      "msg_type": "text",
      "external_message_id": "wx:account:session:local_id:server_id"
    }
  ]
}
```

顶层 `contact_id` 是微信联系人 wxid 或群聊 ID；`nickname` 用备注优先、昵称次之、原始 ID 兜底。消息字段直接映射 `ChatMessage.session_id/sender_wxid/sender_name/role/is_send/content/created_at_iso/category`；`msg_type` 采用下游可识别的 `text`，其它类型用稳定小写值（如 `image`, `file`, `voice`）。只有纯文字/引用中的可读正文参与话术学习；无文字媒体应输出对应下游占位符，且 `msg_type` 保留真实类别。

CSV 按同一消息字段逐列映射；导出器用上述固定列头，确保下游 `_CSV_*_KEYS` 能识别 `contact_id`, `sender_id`, `sender_name`, `role`, `content`, `created_at`, `is_group`, `msg_type`。`from_me` 与 `external_message_id` 作为扩展列保留。

### 5.2 角色真值

微信 `is_send=True` 唯一表示本机账号发送，导出为 `from_me=true, role="assistant"`。对方消息导出为 `false/user`；微信 system 类型导出为 `false/system`，且不可产生学习对。不得用显示名、bot alias、关键词或内容推断替代 `is_send`。下游当前 `_parse_json` 在 `role` 非空时优先按 `role` 解析，`from_me` 只在 role 缺失时作为 fallback，因此导出必须同时写入一致的 `role` 和 `from_me`；CSV 也必须始终有 role。

### 5.3 防注入与幂等推送

导出端筛除下游 `importer.py` 中占位符及疑似注入话术样本；普通消息原文是否纳入普通档案由导出选项决定。推送不得将消息拼接进 system prompt；它们只作为导入样本数据。脱敏在构造推送 body 前执行，日志只记计数。

请求为 `POST {base_url}/api/import/chat-history?account_id={account_id}`，请求头 `Authorization: Bearer <登录所得 token>`、`Content-Type: application/json`。Body：

```json
{
  "contact_id": "wxid_or_chatroom_id",
  "fmt": "json",
  "is_group": false,
  "extract_style_pairs": true,
  "nickname": "会话显示名",
  "content": "<上面单会话 JSON 文档的 UTF-8 JSON 字符串>"
}
```

这是当前 `wechat-ai-cs` 路由实际接受的 JSON 形态；也接受 multipart `file`，但本项目固定使用 JSON。成功响应读取 `inserted_messages`, `skipped_duplicates`, `extracted_style_pairs`, `contact_id`（兼容响应别名 `inserted`/`skipped`）。登录失败为 `PUSH_AUTH_FAILED`；连接、超时、非成功 HTTP 或无效响应为 `PUSH_FAILED`，不得无限自动重试。

幂等保证边界：下游现有 `ChatHistoryImporter` 对已带稳定 `created_at` 的消息按 `account_id + contact_id + role + sender_name + msg_type + content + created_at` 计算 SHA-256 dedup hash，并在导入中计为 inserted 或 skipped。故本项目必须稳定输出源消息时间、序列化字段和正文，同一会话同一批消息重试应保持 hash 输入一致；按下游数据库去重约束，重试不会重复插入相同哈希消息。`external_message_id` 是本地来源追踪字段，不会被当前下游 importer 持久化；不得声称下游具备以该 ID 去重的保证。两个不同源消息若六元组完全相同会被下游合并，这是其当前去重语义的限制。无时间戳回退的下游 occurrence 计数不具备跨不同批次强幂等性，因此导出严禁留空 `created_at`。

## 6. M4：HTTP API、SSE、桌面 UI 与 CLI

### 6.1 服务安全

Uvicorn 仅绑定 `127.0.0.1` 随机空闲端口。每次启动以安全随机源生成至少 256-bit Session Token；随机端口及 token 仅注入本次桌面 UI/CLI 启动上下文。除 `/health` 外所有 API 要求 `X-Session-Token: <token>`；SSE 使用 `?token=<token>`（浏览器 EventSource 无法设自定义头），校验前不得建立订阅。拒绝非 loopback Host/Origin；CORS 默认关闭。Token 使用常量时间比较，不写日志，不放 URL（SSE 除外），页面关闭即停服务并作废 token。`/api/system/open-path` 只允许打开经验证的项目输出根目录内路径，不接受任意本机路径。

### 6.2 路由清单与状态码

所有路径均以 `/api` 开头。成功响应 JSON；SSE 为 `text/event-stream`。

| 方法与路径 | 成功 | 用途/约束 |
|---|---:|---|
| `GET /health` | 200 | 存活探针，不返回路径、密钥或数据。 |
| `GET /api/env/discover` | 200 | 探测摘要；不回显秘密。 |
| `GET /api/config` | 200 | 密钥字段永远掩码并附 `has_*`；不可用返回空配置默认值。 |
| `POST /api/config` | 200 | schema 校验；掩码/空/缺省 secret 表示“保持已保存值”，只有显式 `replace_secret=true` 且给非空明文才更新；显式清除用独立 `clear_secrets` 列表。 |
| `POST /api/key/extract` | 202 | 接受提取任务，返回 `task_id, events_url`。 |
| `GET /api/key/extract/{task_id}/events` | 200 SSE | 进度及完成事件。 |
| `POST /api/decrypt/run` | 202 | 接受解密任务，返回任务 ID。 |
| `GET /api/decrypt/tasks/{task_id}/events` | 200 SSE | 解密进度。 |
| `GET /api/sessions` | 200 | 查询会话；分页/类型/附件/搜索筛选。 |
| `GET /api/sessions/{session_id}/messages` | 200 | 消息预览及可选话术对预览，分页上限 500。 |
| `POST /api/export/tasks` | 202 | 创建导出任务；无会话/格式等 schema 错误 422，值域非法 400。 |
| `GET /api/export/tasks/{task_id}` | 200 | 任务状态摘要。 |
| `GET /api/export/tasks/{task_id}/events?token=...` | 200 SSE | 实时事件，未知 task 404。 |
| `POST /api/export/tasks/{task_id}/cancel` | 200 | `{accepted: bool, status: ...}`；终态取消冲突 409。 |
| `POST /api/aics/test` | 200 | 验证地址可达及认证；不得推送消息。 |
| `POST /api/aics/push` | 200 | 按会话推送并返回各会话计数。 |
| `POST /api/system/open-path` | 200 | 只打开输出根目录内部且已存在路径；越界 403。 |

所有受保护路径还可能返回：400 参数值非法；401 token 缺失/无效；403 资源越界或来源 Origin/Host 非法；404 task/session/path 不存在；409 状态冲突；422 请求 schema 错误/密钥或数据库校验失败；500 未预期服务错误；502 下游推送失败；503 本机数据源/依赖暂不可用。FastAPI 自动 schema 422 保留，不得重写为 400。

### 6.3 SSE 事件

每条事件为 `id: <monotonic sequence>`、`event: progress|warning|error|completed|cancelled`、`data: <UTF-8 JSON>`。基础 data：`{task_id, sequence, phase, current_session_id, sessions_done, sessions_total, messages_done, messages_total, attachments_done, attachments_total, counters, error}`。不得含聊天正文、密钥或绝对敏感路径。断线重连按 `Last-Event-ID` 补发尚存任务事件；任务状态存储必须独立于 SSE 连接生命周期。

### 6.4 PyWebView 与 CLI

`DesktopBridge` 只暴露 `pick_directory() -> str | None`, `pick_file(filters: list[dict[str,str]] | None = None) -> str | None`, `open_in_explorer(path: str) -> bool`。后端仍须对桥接传回的路径重新授权验证；JS 桥接不是安全边界。

CLI 公开 `discover`, `decrypt`, `sessions`, `export`, `push` 子命令；参数映射到相同 DTO/服务层，禁止自行实现第二套格式或游标逻辑。`exporter_cli.py export --sessions ... --formats ... --incremental --out ... --json-progress` 的退出码：0 全部成功，1 部分失败，2 参数错误，3 数据源/解密错误，4 用户取消，5 下游推送失败。CLI 不启动 WebView；token 只用于本机 API 子进程且不可打印。

## 7. 安全与隐私红线（白盒审查必查）

1. **回环与鉴权**：仅 `127.0.0.1` + 随机端口；256-bit 每启动 token；REST Header、SSE query 单独校验；无通配 CORS；Host/Origin 校验；常量时间比较；停止时失效。
2. **只读 SQLite**：所有微信与解密输入库严格 `mode=ro` + `query_only`；任何写入语句、可写 ATTACH、输出覆盖源库均为 P0。
3. **路径穿越**：所有用户路径规范化后按允许根 `resolve()` containment 检查；附件模板严格 allowlist；拒绝 symlink/junction/UNC/ADS/设备名/编码绕过；`open-path` 只访问导出根以内现存路径，不允许调用者指定任意可执行文件。
4. **秘密处理**：GET 配置仅掩码、附存在标记；前端回传掩码不得覆盖真实 secret；更新采用字段级 patch 与显式替换/清除；日志、SSE、异常、崩溃报告不得包含 DB/AES key、管理员密码、Bearer token。
5. **增量原子性**：会话完整成功后才推进该会话三元游标；临时文件、原子 rename、状态事务保持一致；中途取消不得推进当前会话；失败重跑同一源消息不得漏/重；新增更早历史的重新扫描策略显式可配置，不能假定只增尾部。
6. **PII 与 ReDoS**：PII 正则有界、无灾难性回溯；长度上限先于正则；对照手机号、证件号、银行卡、邮箱、微信号、订单/快递号样例；不记录命中原文。
7. **提示词注入**：聊天内容永远是不可信数据；不得拼入 system prompt；话术学习前运行注入/投毒和占位符过滤；规则正则不能从用户输入动态构造；过滤行为需可计数、可解释，不得暗改原始导出。
8. **附件完整性**：哈希校验源与目标；归档 manifest 路径相对化；媒体解码输出限大小；文件名作安全净化；禁止超限压缩炸弹。
9. **外联约束**：默认无网络；推送显式用户触发，地址限 loopback HTTP 或 HTTPS；超时、限次、不重试不确定的非幂等请求；TLS 验证开启。
10. **UI 注入**：聊天正文通过 textContent/等价安全文本接口显示；Markdown/HTML/Excel 输出分别作转义与公式注入防护。

## 8. `models.py` 草稿审查与必须补充项

当前草稿提供主要规范化模型，但作为跨模块与跨项目契约仍缺少以下字段/类型，M2 实现前必须纳入：

1. `AccountInfo` 尚未定义；新增 `wxid`, `nickname`, `data_dir`, `db_dir`, `is_current`, `source`，密钥不得成为可序列化字段。
2. `ChatMessage.external_message_id: str` 稳定源消息 ID（如 `wx:<account_wxid>:<session_id>:<local_id>:<server_id>`），以及 `account_wxid: str`；用于本地追踪/回归比对。说明：当前下游不保存此 ID。
3. `ChatMessage` 时间列命名存在 `create_time` 与 `created_at_iso` 双表示，补 `created_at: str` 或明确 formatter 统一从 `created_at_iso` 输出；建议删除冗余 `create_time` 字符串语义，保留 epoch 秒整数 `create_time` 与 ISO `created_at_iso`。
4. `ChatMessage` 增加 `source_db: str` 仅作内部定位，不得默认 `to_dict()` 导出；另定义公开 `to_export_dict()` 白名单，避免 `raw_xml`、本地源路径、数据库路径随 `asdict()` 泄漏。
5. 加入强类型 `Cursor(sort_seq, create_time, local_id)`、`ProgressEvent`、`NativeStatus`、`DiscoveryResult`、`DecryptResult`、`ExportArtifact`、`PushSessionResult` 与 `ErrorCode/ExporterError`，现有代码多处只有隐式字典约定。
6. `AppConfig.to_dict(mask_secrets=True)` 当前只掩码三个 secret，需将所有未来凭据纳入统一 `SecretField`/白名单策略；避免 `asdict()` 无条件复制秘密给 API/UI。
7. `ExportTaskResult.errors: list[str]` 应改为结构化脱敏错误列表 `{code,message,session_id?}`；`ChatMessage.role` 与 `is_send` 不能由调用方各自赋值，提供工厂/校验确保一致。

这是契约层字段修订建议，不代表本轮直接修改 `models.py`；R0 交付范围只新增本总纲文档。

## 9. 验收契约

### 9.1 自动与人工验收范围

- M1：密钥成功/失败、原生库缺失、Hook 超时与异常 cleanup；解密源哈希保持不变；损坏/超限 zstd 和 DAT 样本安全失败。
- M2：每个 SQLite 打开 URI 证据含 `mode=ro`，写操作探针失败；跨分片、多会话排序稳定；分页无重无漏；群聊真实发送者与 `is_send` 正确；XML XXE 被拒；附件硬链接命中及缺失回退。
- M3：JSON/CSV 可被下游现有 importer 解析；所有消息角色与 `from_me` 一致；稳定 timestamp；注入/占位符过滤和 PII 脱敏覆盖；中断/异常后当前会话游标不动；完成会话重试不重复消息/附件；manifest 上下文与 hash 正确。
- M4：完整 API 状态语义、token/Origin/Host、SSE 重连、任务取消、UI 文本渲染安全、CLI 退出码；配置掩码回传不覆盖 secret；`open-path` 越界与 symlink 测试被拒绝。

### 9.2 跨项目集成断言

对 `wechat-ai-cs` 当前 importer/API 建立真实或隔离测试实例，至少断言：

1. 单会话 JSON 按 `fmt=json` 导入成功；`contact_id`, `nickname`, `is_group` 传播正确；中文、换行、emoji 与 UTC 时间往返无损。
2. 客服自己发送消息始终落为 `assistant/from_me=true`；客户消息始终 `user/false`；群聊 `sender_id/name` 保留真实发言人；system 不进入 style_pair。
3. 完全相同的 payload 连续推送两次：第一次 inserted 数与有效消息相符，第二次 inserted 为 0、skipped_duplicates 对应重复数；DB 中没有新增重复行。该断言限定稳定时间和下游 dedup 六元组，不误称使用 `external_message_id`。
4. 15 分钟内连续同角色文本按下游可接受的问答顺序生成 style_pair；角色反转、超时、系统/非文本边界不错误跨轮合并；占位符、空串和注入投毒样本不被学习。
5. 下游拒绝认证、超时、返回非 JSON/5xx 时导出任务显示推送失败与可恢复状态，不重复推进尚未完成的会话游标。
6. PII 开关开启时，手机号/邮箱/证件/银行卡/订单号仅在导出副本和推送 body 替换，源 DB 与原始消息不变；日志与错误响应均无原文/secret。

### 9.3 交付门槛

M1 实现者自测需给出测试命令、退出码、摘要与关键路径哈希；本总纲不授权把自测结果称为 Codex 独立复验。M2–M4 接口或字段需与本文逐条映射；Antigravity 黑盒验收须使用 §6 路由和 §9.2 集成断言。任何安全红线失败、角色颠倒、数据源被写、游标先于完整提交、或推送重试产生重复消息均为阻断缺陷。


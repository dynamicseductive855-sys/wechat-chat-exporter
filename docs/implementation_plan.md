# WeChat AI Exporter（专属微信聊天与文件导出台）技术实施方案

## Goal Description

参考 **EchoTrace v3.1.0** 的底层微信 4.x 解密与解析能力，在 `D:\Agent协助区\wechat-chat-exporter\` 构建一款**专属的独立桌面端微信聊天记录与文件导出应用**，核心服务于两大高价值场景：

1. **无缝对接你的 AI 客服（`wechat-ai-cs`）学习语气与话术**：精准区分「客户 (`user`)」与「我/客服 (`assistant`)」，过滤无效占位符与疑似注入内容，自动合并连续对话轮次，导出 100% 原生兼容 `wechat-ai-cs` 的导入文件（JSON / CSV / Markdown / JSONL / Excel），并支持**一键直推**到运行中的 `wechat-ai-cs` 历史导入接口（`/api/import/chat-history`）。
2. **聊天文件/附件专项归档与增量管理**：补足 EchoTrace v3.1.0 对文档/视频/附件归档较弱的短板，支持 `.dat`（V3/V4）图片解密、SILK 语音转码、聊天文档/视频精确定位、按会话/日期/类型自动重命名归档、MD5/SHA-256 去重、附件上下文索引清单、**增量游标导出**以及多维度高级筛选。

> [!NOTE]
> **为什么选择 `Python 3.13 + FastAPI + PyWebView` 独立桌面架构？**
> - 本机已预装 `Python 3.13.14`、`pywebview 6.2.1`（Windows 原生 Edge WebView2 窗口）、`fastapi`、`uvicorn`、`cryptography`、`pandas`、`pillow`、`psutil`、`pyinstaller`，无需下载数百 MB 的 Electron 或配置 Flutter SDK；
> - Python `ctypes` 可**零损耗直接调用** `D:\Agent协助区\tools\EchoTrace` 中经过实战验证的 Windows x64 原生 DLL（`go_decrypt.dll`、`wx_key.dll`、`zstd.dll`、`silk_v3_decoder.exe`）；
> - 同时可无缝复刻 `wechat-ai-cs` 的导入与话术提取校验逻辑，并在测试阶段直接做跨项目端到端联调。

---

## Architecture Overview

```mermaid
flowchart TB
    subgraph Desktop["独立桌面端 (PyWebView Native Window)"]
        UI["现代单页 UI (HTML/CSS/JS)<br/>数据源配置 · 会话浏览 · 高级筛选 · 导出台 · AI客服直推"]
        Bridge["JS-Python 桥接 (原生目录选择器 / 打开导出目录)"]
    end

    subgraph Backend["本地回环服务 (FastAPI + Uvicorn 127.0.0.1:随机端口)"]
        API["REST API + SSE 实时进度推送"]
        Config["配置与 EchoTrace 自动探测服务"]
        Decrypt["离线解密与密钥服务"]
        Reader["微信 4.x 只读 SQLite 解析器"]
        Media["附件定位 · 图片.dat解密 · 语音转码 · 去重归档"]
        Exporter["多格式导出引擎 + 增量游标管理"]
        AIBridge["AI 客服话术提炼 & wechat-ai-cs 直推适配器"]
    end

    subgraph Native["原生二进制复用层 (native_bin/)"]
        GoDecrypt["go_decrypt.dll<br/>(V4 SQLCipher 解密 / 解锁句柄)"]
        WxKey["wx_key.dll<br/>(微信 4.x 密钥提取)"]
        Zstd["zstd.dll<br/>(compress_content 解压)"]
        Silk["silk_v3_decoder.exe + mp3lame.dll<br/>(语音解码)"]
    end

    subgraph Data["本地数据源 (严格只读)"]
        WeChat["xwechat_files/&lt;wxid&gt;/<br/>db_storage/ &amp; msg/{file,attach,image,video}"]
        EchoData["EchoTrace 已有配置与已解密库<br/>(%APPDATA%/com.example/echotrace &amp; Documents)"]
    end

    subgraph Outputs["导出产物与联动目标"]
        OutAI["wechat-ai-cs JSON / style_pairs.jsonl / persona_corpus.md"]
        OutDocs["Markdown / Excel(.xlsx) / CSV / JSONL"]
        OutFiles["附件归档目录 + attachments_manifest.xlsx"]
        CS["wechat-ai-cs API<br/>POST /api/import/chat-history"]
    end

    UI <--> API
    UI <--> Bridge
    API --> Config & Decrypt & Reader & Media & Exporter & AIBridge
    Config --> EchoData & WeChat
    Decrypt --> GoDecrypt & WxKey
    Reader --> Zstd & WeChat & EchoData
    Media --> Silk & WeChat
    Exporter --> OutAI & OutDocs & OutFiles
    AIBridge --> OutAI & CS
```

---

## User Review Required

> [!IMPORTANT]
> **原生 DLL 复用与免重复配置策略**
> 1. 项目启动时会优先从项目内 `native_bin/` 加载原生依赖；初始化阶段将自动从 `D:\Agent协助区\tools\EchoTrace` 复制所需的 `go_decrypt.dll`、`wx_key.dll`、`zstd.dll`、`silk_v3_decoder.exe`、`mp3lame.dll` 到项目目录 `native_bin/`，保证项目完全独立可移植、且不修改 `tools/EchoTrace` 原文件。
> 2. 支持**一键检测并导入 EchoTrace 已有配置**：自动读取 `%APPDATA%\com.example\echotrace\shared_preferences.json` 中的数据路径/已解密目录，用户无需重复解密即可直接开始筛选导出。

> [!WARNING]
> **隐私与安全边界**
> - 本工具**全程 100% 本地运行**（FastAPI 仅绑定 `127.0.0.1` 并附带每次启动随机生成的 Session Token），不向任何外部云端上传聊天记录；
> - 读取微信原始目录与已解密 SQLite 时全部采用**只读模式（`mode=ro`）**，绝不写回或篡改微信数据库；
> - 导出给 AI 客服/大模型前，提供可选的**敏感信息自动脱敏开关**（手机号、身份证号、银行卡号、邮箱、订单号等按正则替换为占位符）。

> [!NOTE]
> **依赖补齐说明**
> - 本机 Python 3.13 已安装 `pywebview`、`fastapi`、`uvicorn`、`cryptography`、`pandas`、`pillow`、`psutil`、`httpx`、`pyinstaller`；
> - 仅导出 `.xlsx`（Excel 工作簿与附件清单表）需要 `openpyxl`（若未安装将在执行阶段通过 `py -m pip install openpyxl` 补齐，其余依赖几乎全部就绪）。

---

## Open Questions

以下 2 个小细节可直接在批准方案时一并确认（如无特别要求，将按括号内默认方案执行）：

1. **项目英文目录名**：默认使用 `D:\Agent协助区\wechat-chat-exporter\`，是否符合你的预期？
2. **话术提取默认清洗规则**：导出给 `wechat-ai-cs` 学习语气时，默认过滤 `[图片]/[语音]/[视频]/[撤回]` 纯占位符、合并同一角色 15 分钟内的连续多条发言、并可选开启手机号/订单号脱敏。是否需要额外排除某些群聊或特定关键词？

---

## Proposed Changes

所有新建文件严格位于 `D:\Agent协助区\wechat-chat-exporter\`，绝不在 `D:\Agent协助区\` 根目录散落任何文件。

### 1. 项目骨架与启动入口

#### [NEW] `wechat-chat-exporter/README.md`
项目说明、快速启动方式、EchoTrace 复用指引、AI 客服对接教程与 CLI 参数说明。

#### [NEW] `wechat-chat-exporter/requirements.txt`
锁定核心依赖：`fastapi`、`uvicorn`、`pywebview`、`cryptography`、`httpx`、`openpyxl`、`pillow`、`psutil`、`pydantic`。

#### [NEW] `wechat-chat-exporter/start_desktop.bat`
双击启动独立桌面窗口（自动检测 `py -3.13` 启动 `app/desktop.py`）。

#### [NEW] `wechat-chat-exporter/exporter_cli.py`
命令行导出入口，支持定时/批处理增量导出，例如：
```bash
py exporter_cli.py export --sessions "客户A,VIP群" --formats ai_cs_json,style_jsonl,markdown,attachments --incremental --out ./exports
```

#### [NEW] `wechat-chat-exporter/app/desktop.py`
独立桌面主入口：
- 在后台线程启动 `Uvicorn`（绑定 `127.0.0.1:0` 自动分配空闲端口，注入一次性随机 `X-Session-Token`）；
- 使用 `pywebview.create_window("WeChat AI Exporter", url, width=1280, height=820, min_size=(1024, 680), js_api=DesktopBridge())` 启动原生窗口；
- `DesktopBridge` 暴露 `pick_directory()`、`pick_file()`、`open_in_explorer(path)` 给前端 JS 调用。

---

### 2. 原生 FFI 封装与数据解密层 (`app/core/native/` & `app/core/decrypt/`)

参考 EchoTrace v3.1.0 的 `go_decrypt_ffi.dart`、`wx_key_remote_hook_controller.dart`、`image_decrypt_core.dart` 与 `app_path_service.dart`。

#### [NEW] `wechat-chat-exporter/app/core/native/loader.py`
统一查找原生二进制路径（优先级：`项目/native_bin/` -> `D:\Agent协助区\tools\EchoTrace\` 及其 `data/flutter_assets/assets/dll/`），并提供一键同步初始化函数。

#### [NEW] `wechat-chat-exporter/app/core/native/go_decrypt.py`
封装 `go_decrypt.dll` 的 C FFI 绑定（`ctypes.CDLL`）：
- `validate_key(db_path: str, hex_key: str) -> bool`
- `decrypt_database(input_path: str, output_path: str, hex_key: str) -> None`
- `force_unlock_file(file_path: str) -> None` / `close_self_file_handles(file_path: str) -> None`
- 支持批量扫描 `db_storage` 下核心库（`session/session.db`、`contact/contact.db`、`message/message_*.db`、`hardlink/hardlink.db`、`message/media_*.db`），并通过**源库 mtime + 文件大小**比对跳过未变化的库，极大加快增量解密速度。

#### [NEW] `wechat-chat-exporter/app/core/native/wx_key.py`
封装 `wx_key.dll` 的 C FFI 绑定：
- `InitializeHook(target_pid)`、`PollKeyData(buf, 65)`、`GetStatusMessage(buf, 256, &level)`、`CleanupHook()`、`GetLastErrorMsg()`；
- 配合 `psutil` 查找本机 `Weixin.exe` 主进程，提供可控超时、实时状态日志回传（SSE）与退出自动清理 Hook。

#### [NEW] `wechat-chat-exporter/app/core/native/zstd_helper.py`
封装 `zstd.dll` 的 `ZSTD_getFrameContentSize` 与 `ZSTD_decompress`（自动处理 `0x28 0xB5 0x2F 0xFD` Zstd 魔数，并兼容流式未知帧大小场景），用于解压微信 4.x `compress_content` BLOB 字段。

#### [NEW] `wechat-chat-exporter/app/core/decrypt/dat_decryptor.py`
纯 Python 实现微信 `.dat` 图片解密（完整对齐 EchoTrace `ImageDecryptCore`）：
- **V3 XOR 模式**：支持传入已知 XOR Key，也支持通过 JPEG (`FF D8 FF`) / PNG (`89 50 4E 47`) / GIF (`47 49 46 38`) / WEBP (`52 49 46 46`) / BMP (`42 4D`) 魔数**自动推导 XOR Key**；
- **V4-V1 模式**（文件头 `07 08 56 31 08 07`）：使用默认 AES-128-ECB 密钥 `cfcd208495d565ef` + 严格 PKCS7 去填充 + 尾部 XOR；
- **V4-V2 模式**（文件头 `07 08 56 32 08 07`）：使用用户配置的 16 字节图片 AES 密钥 + 尾部 XOR；
- 自动根据解密后文件头识别真实扩展名（`.jpg` / `.png` / `.gif` / `.webp` / `.bmp`）。

#### [NEW] `wechat-chat-exporter/app/core/discovery.py`
自动环境与 EchoTrace 复用探测器：
- 读取 Windows 注册表 `HKCU\Software\Tencent\Weixin` 与 `Documents\xwechat_files` 定位微信 4.x 账号目录；
- 读取 `%APPDATA%\com.example\echotrace\shared_preferences.json`（处理 Flutter `flutter.` 前缀键名）自动发现 EchoTrace 已保存的数据路径、已解密目录与脱敏预览状态（密钥仅在内存中按需加载，界面默认掩码展示）。

---

### 3. 微信 4.x 只读数据库解析与附件定位层 (`app/core/wechat/`)

参考 EchoTrace v3.1.0 的 `database_service.dart`、`message.dart`、`xml_message_parser.dart`。

#### [NEW] `wechat-chat-exporter/app/core/wechat/models.py`
定义统一数据模型：`AccountInfo`、`ContactInfo`、`ChatSession`、`ChatMessage`（含 `local_id`, `sort_seq`, `create_time`, `local_type`, `sender_wxid`, `sender_name`, `is_send`, `role`, `content`, `quoted_content`, `attachment: AttachmentMeta | None`）、`AttachmentMeta`、`ExportFilter`、`ExportTaskProgress`。

#### [NEW] `wechat-chat-exporter/app/core/wechat/xml_parser.py`
解析微信 4.x 各类结构化消息（兼容 Zstd 压缩后的 XML）：
- `local_type = 1`：纯文本消息；
- `local_type = 3`：图片消息（提取 `md5`、`length`、`hdlength`、`cdnmidimgurl`）；
- `local_type = 34`：语音消息（提取时长 `voicelength`、`clientmsgid`）；
- `local_type = 43`：视频消息（提取 `md5`、`length`、`playlength`）；
- `local_type = 47`：动画表情；
- `local_type = 49`（及复合 `appmsg` 子类型）：
  - `type = 6`：**聊天文件附件**（精准提取 `<title>` 原始文件名、`<totallen>` 文件大小、`<fileext>` 扩展名、`<md5>`）；
  - `type = 57` / `local_type = 244813135921`：**引用回复消息**（提取 `<title>` 当前回复内容 + `<refermsg>` 被引用人/内容）；
  - `type = 5 / 33 / 36`：链接/小程序卡片（提取标题、描述、URL）；
  - `type = 19`：合并转发聊天记录；
- `local_type = 10000 / 10002`：系统消息 / 撤回 / 拍一拍。

#### [NEW] `wechat-chat-exporter/app/core/wechat/db_reader.py`
微信 4.x 多库只读聚合引擎：
- 读取 `session.db`（`SessionTable`）和 `contact.db`（`contact` / `chatroom`）构建会话列表、备注名、昵称、群成员映射；
- 计算 `Msg_<md5(username)>` 精准定位跨 `message_0.db ~ message_N.db` 的消息分表，按 `sort_seq / create_time / local_id` 多路归并排序；
- 通过 `Name2Id` 表匹配 `real_sender_id == my_rowid` 精准判定 `is_send`（自己发送 -> `role="assistant"`，他人发送 -> `role="user"`），并在群聊中准确解析发言人真实昵称/备注；
- 支持按**增量游标 (`after_sort_seq`, `after_create_time`)**、时间范围、发送人、关键词、消息类型、文件后缀进行高性能分页查询与统计。

#### [NEW] `wechat-chat-exporter/app/core/wechat/attachment_resolver.py`
聊天附件与媒体全量定位器：
- 解析 `hardlink.db`（`file_hardlink_info_v3`/`v4`、`video_hardlink_info_v3`/`v4`、`image_hardlink_info_v3`/`v4` 与 `dir2id` 映射表），根据文件 MD5 / `file_name` / `modify_time` 定位到 `xwechat_files\<wxid>\msg\{file,attach,video,image}` 真实物理文件；
- 当 `hardlink.db` 缺失或条目未命中时，提供按 `YYYY-MM` 子目录 + 文件名/大小/MD5 的二级回退索引缓存；
- 解析 `media_*.db` 提取语音 SILK 字节流，并调用 `silk_v3_decoder.exe` 解码为 `.wav` / `.mp3`。

---

### 4. 专属导出引擎、增量游标与 AI 客服适配层 (`app/core/export/`)

#### [NEW] `wechat-chat-exporter/app/core/export/state_store.py`
SQLite 本地状态库（`data/exporter_state.db`）：
- 存储应用配置（微信路径、密钥、导出模板、脱敏规则、AI 客服地址）；
- 存储**增量导出游标表** `export_cursors(profile_id, account_wxid, session_id, last_sort_seq, last_create_time, last_local_id, total_exported, updated_at)`；
- 存储**附件哈希去重表** `exported_attachments(profile_id, sha256, archived_rel_path, original_name, file_size)`；
- 存储**导出任务历史与统计**，支持断点追踪与一键重置某会话游标。

#### [NEW] `wechat-chat-exporter/app/core/export/ai_style_processor.py`
专为**AI 客服学习语气话术**设计的清洗与提炼管线：
1. **敏感信息脱敏（可选）**：对手机号、微信号、身份证、银行卡、邮箱、快递/订单号按规则脱敏；
2. **噪音过滤**：过滤系统提示、撤回消息、纯占位符（`[图片]`、`[表情]` 等），并复用 `wechat-ai-cs/app/core/learner.py` 同源的**指令注入/投毒句式检测**，避免脏数据污染 AI 客服；
3. **多轮对话归并（Turn Merging）**：在可配置窗口（默认 15 分钟）内，将客户连续发出的碎片消息合并为一条完整 `question`，将“我/客服”连续回复的多条短消息合并为一条完整 `answer`，精准提取高质量 `(question, answer)` 话术对；
4. **语气特征摘要（Style Profile）**：自动统计你的平均回复字数、常用开场白/结尾语、高频口头禅、emoji/标点习惯，生成 `persona_style_guide.md`，可直接贴入 AI 客服的 `system_prompt`！

#### [NEW] `wechat-chat-exporter/app/core/export/formatters.py`
多格式导出器集合：
- **`WeChatAiCsJsonExporter`**：输出 100% 对齐 `wechat-ai-cs/app/core/importer.py` 格式的 JSON：
  ```json
  {
    "contact_id": "wxid_xxx",
    "nickname": "客户张三",
    "is_group": false,
    "exported_at": "2026-12-01T14:00:00Z",
    "messages": [
      {
        "contact_id": "wxid_xxx",
        "sender_id": "wxid_xxx",
        "sender_name": "客户张三",
        "role": "user",
        "from_me": false,
        "content": "请问这个怎么收费呀？",
        "created_at": "2026-11-30T10:12:05Z",
        "is_group": false,
        "msg_type": "text"
      }
    ]
  }
  ```
- **`StylePairsJsonlExporter`**：输出 `style_pairs.jsonl`（每行含 `question`, `answer`, `session_name`, `contact_id`, `timestamp`, `is_group`, `context_prev`），兼顾大模型微调、RAG 知识库与直接阅读；
- **`MarkdownExporter`**：按日期分组的整洁 Markdown（含引用块、附件相对路径链接与顶部元数据 YAML Frontmatter）；
- **`ExcelExporter` & `CsvExporter`**：基于 `openpyxl` 生成带表头样式、筛选与自适应列宽的聊天记录表 + 附件清单表（`attachments_manifest.xlsx`）。

#### [NEW] `wechat-chat-exporter/app/core/export/attachment_archiver.py`
聊天附件专项归档器：
- 按自定义命名模板归档：`{session}/{category}/{YYYY-MM}/{YYYYMMDD}_{sender}_{filename}`（`category` 为 `documents` / `images` / `videos` / `voices`）；
- 自动完成 `.dat` 图片解密与 `.silk` 语音转码；
- **SHA-256 去重**：内容完全相同的文件仅保存一份实体，同时在 `attachments_manifest.xlsx` 和 `attachments_manifest.json` 中完整记录每一次发送记录、发送人、发送时间及**前后 2 条聊天上下文**（彻底解决“只看到文件名却不知道谁发的、什么背景下发的”痛点）。

#### [NEW] `wechat-chat-exporter/app/core/export/ai_cs_pusher.py`
可选的 **`wechat-ai-cs` 一键直推客户端**（使用 `httpx`）：
- 支持配置本地 `wechat-ai-cs` 地址（默认 `http://127.0.0.1:8000`）与管理员密码；
- 先调用 `POST /api/auth/login` 获取 Bearer Token，再按会话分批调用 `POST /api/import/chat-history`（`fmt="json"`, `extract_style_pairs=True`），实时回显「新增消息数 / 去重跳过数 / 新提取话术对数」。

#### [NEW] `wechat-chat-exporter/app/core/export/pipeline.py`
导出任务编排引擎：
- 异步后台任务执行 + 取消支持 + SSE 进度事件流（当前会话、消息进度、附件解密进度、去重计数、耗时与错误汇总）；
- 增量模式下，仅在会话完整导出成功后原子更新 `export_cursors`，避免中途取消导致漏导。

---

### 5. FastAPI 后端接口与独立桌面 UI (`app/api/` & `web/`)

#### [NEW] `wechat-chat-exporter/app/api/routes.py` & `wechat-chat-exporter/app/main.py`
提供完整本地 REST API（附带单次启动 Token 鉴权中间件）：
- `GET /api/env/discover`：探测本机微信 4.x 目录、EchoTrace 配置与原生 DLL 就绪状态；
- `POST /api/config` / `GET /api/config`：保存/读取数据源模式、解密目录、密钥与默认导出规则；
- `POST /api/key/extract`：调用 `wx_key.dll` 一键提取密钥（附 SSE 状态流）；
- `POST /api/decrypt/run`：调用 `go_decrypt.dll` 执行全量/增量离线解密（附 SSE 进度）；
- `GET /api/sessions`：列出所有单聊/群聊（含消息数、附件数、上次增量导出时间、搜索与分组筛选）；
- `GET /api/sessions/{session_id}/messages`：按高级筛选条件预览聊天记录、提取出的 `style_pair` 预览与附件列表；
- `POST /api/export/tasks` & `GET /api/export/tasks/{task_id}/events`：创建导出任务并订阅实时进度；
- `POST /api/export/tasks/{task_id}/cancel`：安全取消任务；
- `POST /api/aics/test` & `POST /api/aics/push`：测试连通性并一键推送到 `wechat-ai-cs`。

#### [NEW] `wechat-chat-exporter/web/index.html`, `web/styles.css`, `web/app.js`
参考 EchoTrace 的清爽桌面侧边栏风格，围绕“聊天导出 + AI 客服话术学习 + 附件归档”设计 4 大主工作区：
1. **数据源与解密**：一键导入 EchoTrace 配置 / 自动探测微信目录 / 一键提取密钥 / 增量解密数据库状态卡片；
2. **会话筛选与预览**：左侧会话列表（支持按单聊/群聊/有附件/未增量同步筛选 + 批量勾选），右侧双标签页——「消息 & 附件列表」与「AI 话术对预览（高亮展示提炼出的客户问 -> 我的答 + 语气特征统计）」；
3. **导出与归档台**：勾选导出格式（`wechat-ai-cs JSON` / `style_pairs.jsonl` / `语气指南 MD` / `Markdown` / `Excel` / `聊天附件归档`）、配置增量导出开关、敏感信息脱敏、附件后缀/大小过滤、目录命名模板、实时进度条与一键打开导出目录；
4. **AI 客服直推 & 历史记录**：直连本地 `wechat-ai-cs` 一键推送同步、查看历次导出记录与各会话增量游标管理（可单独重置游标）。

---

## Verification Plan

### Automated Tests

在 `D:\Agent协助区\wechat-chat-exporter\tests\` 构建完整的 `pytest` 自动化测试套件（使用隔离的合成微信 4.x SQLite 测试夹具，不依赖真实私人聊天记录）：

```powershell
py -m pytest D:\Agent协助区\wechat-chat-exporter\tests -v
```

覆盖范围：
1. **`tests/test_dat_decryptor.py`**：构造 V3 XOR、V4-V1（AES-128-ECB + PKCS7 + XOR）、V4-V2 加密测试图片，验证解密后字节与原始 PNG/JPEG 完全一致，并验证未知 XOR Key 自动推导；
2. **`tests/test_wechat_reader.py`**：构造符合微信 4.x 结构的合成 `session.db`、`contact.db`、`message_0.db`（含 `Name2Id`、真实 `zstd.dll` 压缩的 `compress_content` XML 文件/引用/图片消息）、`hardlink.db`，验证会话读取、`is_send` / `role` 归属、XML 附件解析与高级筛选（时间、关键词、后缀、大小）；
3. **`tests/test_export_and_incremental.py`**：验证 Markdown / Excel / JSONL / 附件归档（按模板重命名 + SHA-256 去重 + 附件清单含上下文）以及二次增量导出仅导新增消息、不重复导出已归档文件；
4. **`tests/test_aics_compatibility.py`（跨项目集成测试）**：直接导入 `D:\Agent协助区\wechat-ai-cs` 的真实 `ChatHistoryImporter`，把本工具导出的 JSON 喂给 `ChatHistoryImporter.import_history()`（使用临时 SQLite DB），断言解析成功率 100%、`role` 映射准确、`style_pairs` 正确提取且重复导入 100% 幂等去重；
5. **`tests/test_api_and_cli.py`**：通过 FastAPI `TestClient` 验证全部 API 鉴权、会话查询、筛选、异步导出任务与 CLI 命令行导出流程。

### Manual Verification

执行完成后，将向用户提供以下真机端到端验收步骤：
1. 双击 `D:\Agent协助区\wechat-chat-exporter\start_desktop.bat`，确认原生桌面窗口正常打开、无控制台报错；
2. 在「数据源与解密」页点击「自动检测 EchoTrace 配置 / 微信目录」，验证能自动识别本地环境并加载会话列表；
3. 选中 1~2 个真实客户会话，在「AI 话术对预览」页检查“客户问 -> 我的答”角色归属与脱敏效果；
4. 执行一次全量导出（开启 `wechat-ai-cs JSON` + `style_pairs.jsonl` + `聊天附件归档`），检查导出目录中的文件分类、去重与 `attachments_manifest.xlsx`；
5. 点击「一键推送到 AI 客服」（或手动将导出的 JSON 上传至 `wechat-ai-cs`），验证 `wechat-ai-cs` 知识库成功新增对应 `style_pair` 话术；
6. 再次点击增量导出，验证显示「无新增消息 / 仅导出新增条数」。

# R3 白盒审查报告：M1 修复复审与 M4 全量审查

审查日期：2026-12-01  
范围：`docs/PROJECT.md` §§1–2、6–7；R1 报告；M1 指定源码及 `models.py`；M4 API、入口、桌面桥、Web、CLI、启动脚本、依赖、README 与测试源码。  
方式：静态阅读；未运行测试、未修改业务代码。DeepSeek 自报 121/121 未独立验证。

## 结论

**总体结论：暂不签收。M1 的 R1 修复大部分落实，但仍有源树写入边界、Hook 清理失败静默和错误契约缺口；M4 的回环绑定、随机 token、常量时间校验、SSE token/重连、open-path 越界拦截及前端文本写入总体实现正确。M4 仍有 P1 配置密钥更新语义、422 错误信封/输入泄露、CLI 契约偏差和启动时隐式联网问题。未确认 P0。**

## M1 修复复审

### 已落实的 R1 项

- `pathguard.py:24-57,73-90` 规范化路径、检测同文件（含现存硬/软链接），并提供源树 containment；`go_decrypt.py:267-298,357-364` 在单库及批量解密前拒绝输出落入源树，使用唯一临时文件、SQLite 头校验和原子替换。
- `dat_decryptor.py:348-369,372-407,410-451` 对 DAT 输入设大小上限，拒绝源/目标同文件，以临时文件验证图片魔数后原子替换。DAT 输出目录 containment 仍未闭环，见 M1-P1-1。
- `zstd_helper.py:34,143-196,249-287,304-322` 已给已知大小和流式分支都加输出预算；默认是 32,000,000 bytes，超限会释放 DStream 并抛 `DB_READ_FAILED`。但显式调用可把预算任意调大，见 M1-P1-2。
- `wx_key.py:90-117,236-246,292-343` 拒绝 NaN/inf/越界 timeout，回调阶段码固定白名单，进程级非阻塞单飞锁和 `finally` cleanup 已加入，初始化失败也会尝试清理。清理异常仍被吞并且随后报告 `HOOK_CLEANED`，见 M1-P1-3。
- `models.py:353-377,887-942,968-1009` 已拒绝 cursor 负值/非整数及字符串数组的错误类型；R2 P2-9 指定的严格 list/Cursor 修复通过静态检查。

### M1 P1：签收前必须修复

#### M1-P1-1：DAT 解密仍允许把产物写回源数据目录树

`decrypt_dat_file()` 与 `DatImageDecryptor.decrypt()` 只调用 `ensure_distinct(src, dst)`，没有 `ensure_outside(dst.parent, [src.parent, ...])`（`dat_decryptor.py:372-406,416-443`）。调用者可以把 DAT 图片输出到微信 DAT 源树中的另一个文件名；这不覆盖输入文件，却违反 `PROJECT.md §1/§2/§7.2` 的源数据不得改写边界。现有测试只覆盖同路径，不覆盖 DAT 输出落在源树（`test_m1_native_and_dat.py:485-505`）。

#### M1-P1-2：Zstd 的 32 MB 不是不可提升的硬上限

`_normalize_budget()` 只做 `int()` 与正数检查（`zstd_helper.py:51-62`）；`decompress_bytes()` 将调用者预算直接传给 known/streaming 两支（`:249-263`），`ZstdHelper` 构造参数与每次调用也可任意提高预算（`:307-322`）。默认 32 MB 有效，但不可信调用方/误配置可传数 GB 预算并重新触发内存耗尽。若 §2 的 32 MB 是安全上限，应把有效预算上限钳在 32,000,000，而不是只设默认值。函数还会先 `bytes(data)` 全量复制压缩输入（`:258`），压缩输入自身没有长度上限，属于后续资源边界项。

#### M1-P1-3：Hook 清理失败会被静默伪报成功

`extract_key()` 的 `finally` 捕获并丢弃 `CleanupHook()` 的所有异常，然后无条件发 `STAGE_HOOK_CLEANED`（`wx_key.py:336-343`）；显式 `cleanup()` 同样吞异常（`:365-371`）。DLL 初始化可能部分安装 Hook 后失败，清理失败时应用仍把状态呈现为已清理，可能在微信进程残留 Hook。应保留原始异常，同时把 cleanup 失败作为可观测脱敏终态，不能发送 cleaned 成功阶段。

#### M1-P1-4：解密批处理中仍对微信源文件调用副作用不明的句柄操作

`batch_decrypt()` 每个源 DB 解密前都会调用 `force_unlock_file(src)` 与 `close_self_file_handles(src)`（`go_decrypt.py:403-408`）。虽然实际解密写临时目标，现有代码和测试未证明这两个 DLL 导出只影响本进程且绝不修改/破坏源库或其他进程状态。R1 指明的“源绝对只读”因此尚不能白盒签收；应提供原生接口语义/实现证据，或将这些操作限制到安全且明确的句柄范围。

#### M1-P1-5：SQLite 成功校验仍只有文件头

`_validate_sqlite()` 只检查文件大小和 `SQLite format 3\0` 头（`go_decrypt.py:73-85`），随后即原子提交。截断或损坏但保留头部的数据库会被接受，无法满足 R1 修复要求中的可读性/完整性验证，也会让批量 manifest 记录无效库为成功。应在临时库上执行只读打开及适当完整性校验，再替换旧目标。

### M1 P2：建议在联调前收口

- **契约仍有漂移**：`EnvironmentDiscoverer` 只有 `discover()`，`read_echotrace_config()` 仍为模块函数（`discovery.py:356-379,382-421`）；`GoDecryptor.force_unlock_file()` / `close_self_file_handles()` 返回脱敏字符串而 PROJECT §2 锁定 `None`（`go_decrypt.py:322-338`）。旧 `discover_environment()` 仍返回自由 dict（`:292-353`），CLI 继续调用它。应统一契约入口与返回类型，避免各层猜测兼容方式。
- **自动选择 PID 的结果不准确**：`WxKeyExtractor.extract(target_pid=None)` 最终把 `KeyExtractionResult.target_pid` 写成 0（`wx_key.py:345-363`），而 Hook 内选择的真实 PID 未传回 DTO。
- **manifest 临时名固定**：`_save_manifest()` 使用固定 `.decrypt_manifest.json.tmp`（`go_decrypt.py:470-481`），并行批次可相互覆盖/删除临时文件；使用唯一临时文件并校验后提交。
- **Zstd 预算类型被宽松强转**：`int(1.5)`、`int(True)` 可成为有效预算（`zstd_helper.py:56-62`）；应按 DTO 的严格整数规则拒绝 bool/浮点/字符串。

## M4 审查

### 已通过的主要安全项

- **loopback 与 token**：`main.py:27-41,71-79,145-150` 始终绑定 `127.0.0.1`；`routes.py:408` 以 `secrets.token_urlsafe(32)` 生成 256-bit 随机 token；`:464-471` 使用 `hmac.compare_digest`。所有受保护 REST 路由有 Header 鉴权；SSE 端点先核 token 再查任务/创建 stream（`:564-575,607-615,678-688`）。
- **Host/Origin 与 CORS**：`:52-53,440-461` 拒绝非 loopback Host/Origin；没有安装 CORS 中间件。异常 Origin 的解析边界可补强，列于 P2。
- **SSE 重连**：TaskHub 保存单调序号并按 ID 补发（`:133-170,186-222`）；pipeline SSE 读取 `Last-Event-ID` 并过滤旧序号（`:225-242,820-825`）。查询 token 在订阅前校验。
- **open-path**：`AppContext.check_path_allowed()` 先 `resolve()` 并按允许根 containment 检查，拒绝越界及不存在路径（`routes.py:278-308`）；路由仅把校验后的 path 交给系统文件管理器（`:768-774,828-842`）。现有测试含外部 symlink 逃逸反例（`test_m4_api_and_cli.py:217-246`）。
- **UI 注入**：对 `web/app.js` 静态搜索未发现 `innerHTML`、`outerHTML`、`insertAdjacentHTML`、`document.write`；动态聊天/服务端文本通过 `textContent`，元素使用 `createElement`（如 `app.js:14-16,127-140,412`）。HTML 没有外部脚本/iframe 或内联事件处理器。
- **桌面桥**：`DesktopBridge` 只暴露目录选择、文件选择、受限 explorer 打开（`desktop.py:27-111`），后端重新校验，符合 §6.4 基本要求。

### M4 P1：签收前必须修复

#### M4-P1-1：配置更新没有遵循显式替换/按字段清除契约，且漏保护 image_xor_key

`state_store.py:59` 的 `_SECRET_FIELDS` 只有 `db_key/image_aes_key/aics_password`，漏掉 `image_xor_key`；因此掩码回传 `image_xor_key` 会被当普通字段写入，覆盖原值。`:130-156` 对任何非空 secret 明文都直接覆盖，没有要求 `replace_secret=true`；`clear_secrets` 只按 truthy 清空所有已知密钥，既不校验列表成员，也不只清指定字段。M4 `POST/PUT /api/config` 把 body 原样交给该更新逻辑（`routes.py:508-524`）。这违反 `PROJECT.md §6.2/§7.4`，也会使用户“只更新其他配置”时掩码 XOR key 覆盖真实密钥。应统一 secrets allowlist，掩码/空/缺省只保留，明文须显式替换，清除只作用于所列密钥；PUT 语义也应明确。

#### M4-P1-2：schema 422 未走统一安全错误信封，可能回显敏感输入

应用只注册 `HTTPException` 处理器（`routes.py:428-438`），没有 `RequestValidationError` handler。Pydantic/FastAPI 自动 422 因而走默认 `{"detail": [...]}`，不符合统一 `{"error":{...}}` 契约；验证错误项可能带回原始 `input`。例如 `/api/decrypt/run` 的 `hex_key` 或 `/api/aics/test` 的 password 类型错误时，未经核对就可能在响应中回显调用者传入内容。应把 schema 422 转成固定安全消息与 allowlist 字段详情，不序列化 `input`、请求体或密钥。

#### M4-P1-3：CLI 的公开参数与 §6.4 不一致，导出推送失败码也会降级

`PROJECT.md §6.4` 锁定 `--formats ... --incremental --json-progress`；实现只有重复 `--format`、默认增量和 `--no-incremental`，没有 `--json-progress`（`exporter_cli.py:276-285`）。此外 `cmd_export()` 把任何 `result.errors` 一律返回 `EXIT_PARTIAL=1`（`:203-212`），若任务的 push 失败被 pipeline 收集进 errors，会违反下游失败退出码 5。增加兼容契约参数，并区分 PUSH_FAILED/PUSH_AUTH_FAILED 与普通会话部分失败。

#### M4-P1-4：桌面启动脚本首次启动会自动联网安装依赖

`start_desktop.bat:21-29` 首次缺依赖时直接执行 `py -3 -m pip install -r requirements.txt`，没有用户确认；这与 `PROJECT.md §7.9` 默认无网络约束不符。应将安装作为明确用户操作，或提供离线依赖方案。脚本同时宣称“所有写入都在本目录内”（`:7-10`），但导出目录由用户配置，文案也不准确。

### M4 P2：后续收口

- **SSE 事件无上限**：`TaskHub.publish()` 永久 append `track.events`（`routes.py:107-108,133-170`），没有每任务容量/终态清理；长任务会导致事件列表随进度无限增长。加有界环形缓冲/持久队列，并明确 Last-Event-ID 早于保留区间时的重同步行为。
- **open-path 检查的 TOCTOU**：路径经 `resolve()` 后 containment 已可拦当前 symlink 逃逸，随后逐级 `is_symlink()` 检查的是已解析路径（`routes.py:281-308`），无法阻止校验与 `os.startfile()` 之间路径被替换。桌面本机风险较低，建议基于实际句柄/Windows reparse-point 检查或降低该段伪保障表述。
- **坏 Origin 的错误映射**：`urlsplit(origin)`/访问 `.hostname` 对畸形括号或非法端口可能抛 `ValueError`，目前中间件只捕获 `ExporterError`（`routes.py:449-461`），可能返回 500 而非 403。将 malformed Origin 明确拒绝。
- **CLI `--help` 返回码错误**：`main()` 对 `SystemExit(0)` 执行 `int(exc.code or EXIT_USAGE)`（`exporter_cli.py:306-312`），0 被替换为 2。帮助请求应返回 0。
- **CLI 取消与资源清理未闭环**：`cmd_export()` 未接收取消信号/传入 cancel callback，因而退出码 4 没有实际取消入口；`cmd_push()` 在异常路径未用 `finally` 关闭 pusher（`:236-249`）。
- **Hook 成功结果的 key 出口边界**：内部 `extract()` DTO 含明文 `key_hex` 是调用契约所需，但需确保只有明确的密钥提取请求响应能取得该值；当前 key task SSE 只发 `has_key`，`track.result` 保存 safe dict（`routes.py:540-546`），这部分通过。
- **Token 构造器可接受短 token**：生产默认随机生成满足 256-bit；测试/嵌入调用若传入 `session_token` 则不校验长度（`routes.py:388-415`）。生产入口没有传入短 token，但建议限制仅测试可注入或校验最小熵，避免未来接线误用。

## 测试源码覆盖与复验要求

- M1 新增测试源码覆盖两种 Zstd 超限分支、DAT 同路径/大文件、DB 输出树拒绝、Hook 初始化失败 cleanup、冲突锁与状态密钥过滤等；但未见超出 32 MB 的预算反例、cleanup 自身失败后的终态断言、DAT 输出落在源树、损坏 SQLite 头部有效但正文截断的反例。
- M4 测试源码覆盖 token、Host/Origin、open-path 越界/symlink、基础掩码回传、SSE 和 CLI 基础码；未覆盖 image_xor_key/显式替换与按字段清除、验证 422 不泄漏输入、CLI 契约参数与 push exit 5、`--help` exit 0、首次运行不自动联网。
- 测试文件报告的用例数量不构成独立运行证据。本轮未运行测试；DeepSeek 的 121/121 记为实现方自报。

## 修复与复验顺序

1. 修 M1-P1-1 至 P1-5，确保 DAT 不写源树、Zstd 硬预算、Hook 清理失败可见、句柄操作副作用有证据、SQLite 临时库完整性校验后才替换。
2. 修 M4-P1-1/2：补全 secret patch 语义与 422 安全错误处理，包含所有 secret 字段与输入回显断言。
3. 修 M4-P1-3/4：锁定 CLI 参数/退出码；安装依赖改为显式网络动作。
4. 新增报告所列反例后由实现方运行并记录命令/退出码；再做独立静态复审。

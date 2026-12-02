# R1 白盒审查报告：models.py 与 M1

审查日期：2026-12-01  
审查范围：`docs/PROJECT.md` R0 契约；`app/core/wechat/models.py`；M1 的 `loader.py`、`zstd_helper.py`、`go_decrypt.py`、`wx_key.py`、`dat_decryptor.py`、`discovery.py`；`tests/test_m1_native_and_dat.py`（仅静态阅读）。  
审查方式：未修改业务代码、未加载/执行 DLL、未运行测试。DeepSeek 报告的 24/24 未独立复跑。

## 结论

**结论：退回修复，当前不能签收 M1。** 存在 P0 源数据可被覆盖风险、P1 解压炸弹/密钥片段泄露/Hook 清理与并发问题，以及多个 M1 函数与 R0 签名/DTO/错误契约不一致。`FreeString` 正常的非空返回路径使用 `finally` 释放，这一点通过静态检查；`discovery.discover_environment()` 当前返回对象未直接序列化 EchoTrace 的 decrypt/AES 明文密钥，但模型与状态日志仍存在相关暴露面。

## P0：必须先修复

### P0-1：数据库与 DAT 解密没有阻止源/目标别名，存在覆盖微信源文件的路径

- `app/core/native/go_decrypt.py:179-189` 将调用者提供的 `output_path` 原样传给 DLL，未先创建临时目标，也未解析路径/文件身份验证输入输出不同。
- `app/core/native/go_decrypt.py:220-224,263-269` 的批量目标是 `out_root / rel`。未拒绝 `output_dir` 等于/位于微信 `db_storage` 源目录的情况；目标可就是 `src`。此时 `DecryptDatabase(src, dst, ...)` 会直接以同一路径读写，可能破坏加密源库。`ForceUnlockFile(src)` / `CloseSelfFileHandles(src)` 也在解密前直接对源路径调用，调用行为和对活跃微信库的副作用没有隔离或审计边界。
- `app/core/decrypt/dat_decryptor.py:338-357` 直接 `read_bytes()` 后 `write_bytes()` 到计算出的目标；传入与源相同的输出路径（或源后缀已经是解密所得扩展名）会覆盖输入 `.dat`。也没有拒绝符号链接/硬链接别名。

**修复要求：** 规范化并解析 source/output，按路径与 Windows 文件身份确认不可别名；显式拒绝输出落入源微信数据树。解密始终写入同一目标目录的随机临时文件，成功校验后原子替换；不得把源句柄交给会变更源文件状态的流程，至少需要证明 unlock API 仅释放允许的句柄并且不写源库。增加“同路径、硬链接、符号链接、输出目录等于源目录”回归覆盖。

## P1：高优先级，M2/M3 开发前应修复

### P1-1：Zstd 已知大小与流式解压均无 `max_output_bytes` 上限

- `app/core/native/zstd_helper.py:111-115` 按输入帧声明的 `expected` 直接 `create_string_buffer(expected)`，没有上限验证。
- `:117-140` 流式输出不断 append 到 `chunks`，循环内不累计/限制总字节数；最后 `b"".join(chunks)` 又会额外申请一份完整副本。恶意或损坏的本地数据库压缩 BLOB 可造成内存耗尽。
- `decompress_bytes(data)` 与 `maybe_decompress_text(value)`（`:194-226`）没有暴露预算参数。它与 `PROJECT.md §2` 的 `decompress(data, max_output_bytes=32_000_000)` 契约不符。

**修复要求：** 将强制默认预算落实在 known/streaming 两条路径；验证 `expected` 后再分配，流式按每个 chunk 累加并超限立即释放 stream/抛 `DB_READ_FAILED`。同时限制输入长度及帧窗口/解压工作量；不能只依赖消息调用方提供上限。

### P1-2：`wx_key` 把疑似密钥片段送进状态回调，并直接透传 DLL 状态文本

- `app/core/native/wx_key.py:214-223`：非预期格式的 `value` 被格式化进状态日志，`value[:16]` 明文暴露提取缓冲区前 16 字符。即使该值最终被判为无效，也不能保证它不是密钥片段。
- `:164-171,220-223` 将 DLL 状态原文直接发给 UI/SSE 回调；未过滤密钥形态或凭据。
- `last_error()` (`:98-108`) 的 DLL 返回文本也会进入 Hook 初始化错误消息 (`:203-205`)；未进行安全归一化。

**修复要求：** 所有状态仅发固定阶段码/经 allowlist 的无敏感文本；绝不把缓冲区、截断缓冲区或原生 DLL 文本直接写日志/API/SSE。错误统一为安全 `ExporterError` 消息，原始诊断不得包含 key。

### P1-3：Hook 初始化失败不会执行 `CleanupHook()`；全局 Hook 没有并发保护

- `app/core/native/wx_key.py:202-205` 在 `try/finally`（`:210-232`）开始前调用 `InitializeHook`。初始化返回 False 时直接抛异常，不会 cleanup；若 DLL 在返回失败前已部分安装 Hook，将留下残留状态。
- Hook 通过模块级共享 DLL 状态工作（`:68-87`），每个 `WxKeyExtractor` 没有锁或单飞限制；两个任务并发时可能互相轮询、让其中一个 cleanup 另一个正在使用的 Hook。
- `timeout_seconds` 仅用 `max(value, 1.0)` (`:207`) 下限裁剪；`inf` 可让轮询没有超时，NaN 的行为也不定义。调用者可传极大值。

**修复要求：** 将初始化、轮询和清理统一纳入状态机；初始化调用一旦开始即保证 cleanup（并保持原异常）；以进程级锁/单飞拒绝并发；校验 timeout 为有限数且设定合理最大值。清理失败必须产生可观测但脱敏的终态，不得静默宣称 Hook 已清理。

### P1-4：配置与 EchoTrace DTO 的 `image_xor_key` 未纳入秘密掩码

- `app/core/wechat/models.py:131-133` 的 `SECRET_CONFIG_FIELDS` 漏掉 `image_xor_key`；`AppConfig.to_dict()` 默认掩码 (`:176-189`) 因此原样输出该值。
- `EchoTraceConfig` 含 `image_xor_key` (`:273-286`)，`to_dict()` 直接 `asdict()`。该字段确实是用于解密媒体的 key，不应被一般配置/发现 DTO 序列化。
- `AppConfig.to_storage_dict()` (`:191-193`) 是未区分写入凭据存储的明文副本；虽标成 internal-only，但类型本身不能约束调用者误用。

**修复要求：** 把所有解密密钥统一定义在秘密字段 allowlist，`EchoTraceConfig.to_dict()` 不输出 XOR key 原值（改为 `has_image_xor_key` 或经掩码预览）；明文持久化只通过显式、受控存储接口，不以普通 DTO 暴露。

### P1-5：M1 当前函数签名、返回类型、异常与 R0 契约不兼容

`PROJECT.md §1.1/§2` 锁定 `ExporterError(ErrorCode, ..., details)` 和强类型结果。当前 M1 仍各自定义 `GoDecryptError`、`WxKeyError`、`WxKeyUnavailable`、`ZstdError`、`DatDecryptError`，没有统一映射 `ErrorCode`。关键接口偏差：

- 契约 `GoDecryptor.decrypt_database(...) -> DecryptResult`；实现 `GoDecryptClient.decrypt_database(...) -> str` (`go_decrypt.py:179-189`)。
- 契约 `WxKeyExtractor.extract(...) -> KeyExtractionResult`；实现 `extract_key(...) -> str` (`wx_key.py:173-179`)。
- 契约 `DatImageDecryptor.decrypt(...) -> DecryptResult`；实现为自由函数 `decrypt_dat_file(...) -> tuple[bytes,str]` (`dat_decryptor.py:338-357`)，且未采用统一领域异常。
- 契约 `EnvironmentDiscoverer.discover() -> DiscoveryResult`；实现 `discover_environment() -> dict[str, Any]` (`discovery.py:231-292`)。
- 契约 `NativeBinaryLoader.locate/validate/sync_to_project`；实现模块级 `resolve_binary/get_native_status/missing_required_binaries`，并返回包含路径的自由字典。

**修复要求：** DeepSeek 在进入 M2 连接前统一 adapter 名称/签名/DTO/异常；任何底层异常须映射到 `ErrorCode`，`message/details` 必须安全净化。否则 M2/M4 会各自猜测兼容方式，破坏本轮锁定的架构边界。

### P1-6：解密失败会在最终目标留下部分文件，且可能破坏上次有效导出

- `go_decrypt.py:184-189,263-295` DLL 直接写最终目标。失败路径只递增 `failed` 并 `continue`，未删除/隔离残留输出；若原本有有效目标也可能已被截断覆盖。
- `dat_decryptor.py:355-357` `write_bytes()` 写最终目标非原子，磁盘满/进程中断可留下半文件或截断原文件。
- `go_decrypt.py:277-295` SQLite header 检查失败只标失败，未删除错误输出。

此项与 P0 源/目标别名风险不同：即便目标确实在导出目录内，失败仍会留下不完整/毁坏的最终文件。

**修复要求：** 临时文件写入并做完整性校验后原子替换；异常、取消、验证不通过时清理临时文件且保留旧有效目标。数据库至少验证 SQLite header 及可读性/完整性，再更新 manifest。

### P1-7：关键解密异常仍返回/持久化未经净化的底层文本

- `go_decrypt.py:243-245,270-273,291-295` 把 `str(exc)` 或 DLL 返回消息写进 `result.files[].message`。OS 异常可含绝对路径；DLL 消息未保证不含输入路径或 key。
- `wx_key.py:203-205` 将 `last_error()` 原文插入领域异常。
- `discovery.py:177-192,267-289` 把异常文本、注册表路径和本地完整目录放进结果。`models.py:95-123` 的 `ExporterError.to_api_dict()` 会原样序列化 `details/message`；`TaskError.to_dict()` 也信任调用者传入文本 (`:697-709`)。

**修复要求：** 对用户端只返回稳定错误码、固定安全消息及白名单详情；绝对路径仅在显式本机诊断页显示且不进入 SSE/普通日志。异常对象不能默认 `str()` 后跨层。

## P2：中优先级，进入 M2/M4 联调前收口

1. **`ChatMessage` 时间戳可自相矛盾**：`models.py:482-485` 只在 `created_at_iso` 为空时从 `create_time` 生成，直接构造时允许任意 ISO 时间，与 Unix 秒不同步，导致下游去重哈希不稳定。应始终重算或严格验证 ISO 与 epoch 一致；建议禁止无来源的空 `account_wxid` 生成 `wx:unknown` ID (`:39-48,494-497`)。
2. **`ProgressEvent.to_dict()` 丢掉 `event_type`**：`models.py:713-744` DTO 有事件类型字段但序列化遗漏；SSE 终态/错误事件无法由此 DTO 完整表达。`counters`/`error` 又是任意字典，可能装入原文/路径，需改受限 DTO 并净化。
3. **DAT 输入无文件大小上限且全量复制**：`dat_decryptor.py:338-348` `read_bytes()`，后续解密又创建多个同级完整 bytes (`:252-315`)；对超大文件会产生高峰内存。应流式处理或先对文件大小设上限，并设输出上限。
4. **数据库扫描与发现无充分资源边界**：`go_decrypt.py:147-154` 对全树 `rglob` 并累积所有路径；`discovery.py:144-174` 对每个账号全量递归 `*.db`、再逐个 stat。外部注册表路径还可能指向 UNC (`discovery.py:74-114`)。限制遍历深度、总文件数、根路径和网络路径，避免探测卡死/资源耗尽。
5. **原生库来源无完整性验证**：`loader.resolve_binary()` 只验证存在且非空 (`loader.py:57-69`)，调用端随后对命中路径 `WinDLL`。Fallback 文件被替换或目录被污染时会加载任意同名 DLL；发布物需哈希/签名清单和依赖 DLL 搜索路径约束。
6. **发现与原生状态暴露绝对路径**：`loader.py:96-116`、`zstd_info()`、`go_decrypt_info()`、`wx_key_info()` 返回本机完整路径；`discovery.py:267-290` 又直接组合返回。限定为用户显式诊断字段，常规 UI/API 返回路径状态标签即可。
7. **筛选 DTO 输入类型/值域未经校验**：`MessageFilter.from_dict()` 与 `ExportRequest.from_dict()` (`models.py:766-843`) 用 `bool()`/`int()` 直接转换，字符串 `"false"` 会变 True，负数窗口、未知格式、反向时间区间等也能通过。应由 API schema 或 DTO validator 拒绝并映射 `VALIDATION_ERROR/INVALID_ARGUMENT`。
8. **部分默认接口结果不一致**：`NativeStatus.binaries` 类型是嵌套 dict (`models.py:223-234`)；`get_native_status()` 返回以文件名为 key 的原始 map，`DiscoveryResult.native` 又声明 `NativeStatus`。`ExportTaskResult.to_dict()` 输出完整 `export_dir/output_files` (`:862-907`)，API 暴露时应按白名单处理路径。

## 安全检查逐项结果

| 检查项 | 结论 | 证据/备注 |
|---|---|---|
| Zstd 解压上限/流式内存 | **失败** | P1-1。known size 可直接分配任意长度；stream 无累计限制且 `join` 再复制。 |
| go_decrypt 源只读与原子落盘 | **失败** | P0-1、P1-6。可源/目标同路径，DLL 直写最终目标；unlock API 对源路径的副作用需明确。 |
| DAT 源只读与原子落盘 | **失败** | P0-1、P1-6。直接 `write_bytes`，输出可与输入别名。 |
| Go C 字符串释放 | **基本通过** | `go_decrypt.py:58-67` 非空 pointer 在 `finally` 调 `FreeString`；需由 ABI 文档确认所有返回指针均由该 DLL 的 `FreeString` 释放。 |
| wx_key Hook cleanup | **失败** | 初始化失败发生在 finally 之前；并发没有互斥，见 P1-3。 |
| wx_key 密钥不进状态日志 | **失败** | 明确输出 `value[:16]`，并透传 DLL 文本，见 P1-2。 |
| Discovery 不输出明文密钥 | **当前主发现函数通过，模型不完全通过** | `discover_environment()` 只输出 `has_*`；`load_echotrace_secrets()` 是显式秘密读取入口。但 `EchoTraceConfig.to_dict()` 暴露 `image_xor_key` 字段、`AppConfig` 掩码也遗漏该字段，见 P1-4。 |
| 注册表/路径异常 | **部分通过** | 注册表只读，缺失 key 捕获 `OSError`；但搜索会访问任意注册表给出的路径/UNC、递归统计无资源上限，错误可能带完整路径，见 P1-7/P2-4。 |
| 红线：SQLite `mode=ro` | **本轮无法签通过** | M1 是原生解密/发现层，不含 db_reader；本轮确认解密函数存在源输出混淆风险。M2 必须单独证明 SQLite URI `mode=ro` + `query_only`。 |
| 红线：路径穿越/安全边界 | **未闭环** | M1 输出参数没有源目标 containment / symlink identity 检查；命名模板与 `open-path` 尚属 M3/M4。 |
| PII/注入/ReDoS | **不在本轮实现文件中** | 由 M3 的 processor 与 M4 渲染承担；上线前按 R0 §7 单独审查。 |

## 测试源码静态覆盖观察

`tests/test_m1_native_and_dat.py` 包含真实 DLL 加载、正常 Zstd 往返、DAT 正常样本、超时后清理和发现结果不含两种 key 的断言；未运行这些测试。当前测试没有覆盖：Zstd 声明巨量输出与 unknown-size 解压预算、DAT/DB 源输出别名及失败原子性、磁盘写入中断/旧文件保留、Hook 初始化返回 False 时 cleanup、同时启动两个 Hook、key 片段不进入回调、无穷/极大 timeout、`image_xor_key` DTO 序列化泄漏、错误对象路径/正文净化及 R0 DTO/异常映射。

## 修复顺序建议

1. 先完成 P0-1 路径身份防护（先阻止任何源文件写入）。
2. 同步完成 P1-1、P1-2、P1-3、P1-4、P1-6，再开放 M1 给 M2 调用。
3. 完成 P1-5、P1-7 的共享契约收口，避免 M2/M4 再造兼容层。
4. P2 资源预算、DTO 校验、诊断字段边界和回归缺口纳入 M1 修复复验。


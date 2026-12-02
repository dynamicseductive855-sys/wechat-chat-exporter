# R5 白盒终审报告：M1 + M4

审查范围：对照 `docs/reviews/R3_codex_M1_recheck_M4_review.md` 及本轮点名文件进行只读复核。未修改业务代码，未运行测试；实现方自报 172/172，不作为本次独立运行证据。以下测试文件检查仅确认反例源码存在。

## 结论

- **M1：暂不签收。** R3 的 P1 修复（DAT 源树限制、Zstd 不可提升的 32 MB 输出上限、Hook 清理失败可观测、默认不调用句柄解锁、SQLite 只读完整性验证、唯一 manifest 临时文件）均能在实现中找到；但发现一个新的 P1 接口回归：`decrypt_dat_file()` 的无目标参数默认行为与源树限制互相矛盾，见 M1-P1-1。
- **M4：正式签收。** R3 的四项 P1 与点名的 P2 修复在路由、CLI、启动脚本及测试源码中均有对应实现/断言。保留 3 项低风险 P2 跟踪项，不阻断本轮签收；详见 M4-P2-1 至 P2-3。

## M1 复核

### 已闭环

1. **DAT 解密不写回源树**：`decrypt_dat_file()` 与 `DatImageDecryptor.decrypt()` 均调用 `ensure_outside(dst.parent, [src.parent])`，并保留 distinct 检查、临时写入、魔数校验及原子替换（`app/core/decrypt/dat_decryptor.py:372-451`）。反例测试覆盖树内拒绝及树外成功（`tests/test_m1_native_and_dat.py`）。
2. **Zstd 输出硬上限与参数类型**：`HARD_MAX_OUTPUT_BYTES` 固定为 32,000,000；预算规范化拒绝 bool、浮点、字符串、非正数和超限值。known-size 与 streaming 路径都接收有界预算；压缩/解压入口检查输入长度（`app/core/native/zstd_helper.py:34-40,51-82,261-295`）。反例测试覆盖预算不可抬高、严格类型及超大输入。
3. **Hook 清理**：清理异常或失败会发 `CLEANUP_FAILED`，不报告 `CLEANED`；存在原始异常时保留原始失败，外层 finally 释放单飞锁。自动选 PID 会写入实际 PID。对应反例见 `tests/test_m1_native_and_dat.py` 的 cleanup 失败、锁冲突和自动 PID 用例。
4. **解密 DLL 与 SQLite 验证**：批量解密默认 `unlock_handles=False`；只有显式启用才调用句柄操作。输出临时库以 `mode=ro`、`query_only=ON` 执行 `sqlite_master` 查询及 `PRAGMA quick_check(1)` 后再提交（`app/core/native/go_decrypt.py:79-106,380-445`）。manifest 使用唯一 `mkstemp` 文件并原子替换（同文件 `:_save_manifest`）。
5. **发现器契约**：`EnvironmentDiscoverer.read_echotrace_config()` 已提供类方法并委托到模块函数（`app/core/discovery.py:356-391`）；密钥配置读取需继续以脱敏 DTO 为边界。

### P1：签收前必须修复

#### M1-P1-1：DAT 解密便捷函数的默认输出必然被自身拒绝

`decrypt_dat_file()` 文档和分支仍规定 `output_path=None` 时使用 `src.with_suffix(ext)`，即写到 DAT 源目录；紧接着的 `ensure_outside(dst.parent, [src.parent])` 又必然拒绝该目标（`app/core/decrypt/dat_decryptor.py:372-399`）。因此省略 `output_path` 的既有公开用法会稳定失败。建议保留源树红线，同时把该便捷函数的默认输出改到明确的源树外安全目录，或要求目标必填并同步修改文档/调用方；增加默认路径反例及成功路径断言。当前测试只覆盖显式目标路径，未覆盖此默认行为。

## M1 P2

- **M1-P2-1：文本包装器在输入限长检查前复制**。`maybe_decompress_text()` 对 bytes/bytearray/memoryview 先执行 `raw = bytes(value)`，之后才进入带 `MAX_INPUT_BYTES` 检查的 `decompress_bytes()`。超过输入上限的压缩数据仍会先分配一份完整副本。应在复制前对 bytes-like 输入调用长度检查；该项不改变上述 P1 结论。

## M4 复核与签收

### R3 P1 全部闭环

- **配置密钥更新**：`_apply_config()` 默认不写入明文密钥，掩码/空值保留原值；只有 `replace_secret` 显式开启才替换；`clear_secrets` 只接受字段列表且按 allowlist 校验。secret presence 单独返回（`app/api/routes.py` 配置处理段）。测试源码覆盖掩码不覆盖、显式替换和逐字段清除。
- **422 安全信封**：`RequestValidationError` 处理器只输出字段位置和错误类型，不序列化 `input`、请求体或密钥。测试源码包含敏感输入不回显断言。
- **Host/Origin**：Host/Origin 都限制 loopback；`urlsplit` 的畸形输入捕获 `ValueError` 并映射 403。token 使用常量时间比较，SSE 使用查询 token 并处理 Last-Event-ID。
- **CLI 契约**：`--format/--formats`、`--incremental/--no-incremental`、`--json-progress` 均存在；help 的 SystemExit 0 映射为 0；push 认证/业务失败映射退出码 5；KeyboardInterrupt 映射 4；`cmd_push` 在 finally 关闭 pusher。对应的 R3 反例用例均在 `tests/test_m4_api_and_cli.py`。
- **桌面脚本**：`start_desktop.bat` 不自动联网安装依赖，只打印手动安装命令。
- **事件缓存**：TaskHub 使用 `deque(maxlen=2000)`，终态任务亦有数量/时间清理；测试源码确认事件缓冲有界。

### M4 P2：不阻断签收，保留跟踪

- **M4-P2-1（低）：SSE 重连早于缓存窗口**。固定大小 deque 会丢弃旧事件；当 Last-Event-ID 早于最早保留序号时，当前 `events_since()` 直接返回窗口内事件，没有明确的 gap/reset 信号。长期任务重连可能漏掉历史进度，建议在协议中告知客户端重同步状态快照。
- **M4-P2-2（低）：open-path 的检查与打开之间存在 TOCTOU**。`check_path_allowed()` 使用 resolve/containment 检查后，路由再调用 explorer；两步之间路径仍可能被本机并发替换。现有 symlink 逃逸测试能覆盖静态越界链路，不能证明抵御检查后替换。当前是本机 loopback 桌面应用，作为 P2 跟踪。
- **M4-P2-3（低）：注入式应用构造参数可传入弱 token**。生产默认通过 `secrets.token_urlsafe(32)` 生成足够随机的 token，但 `create_app(session_token=...)` 接受调用方任意长度。生产入口当前使用默认值；建议校验显式 token 长度或仅在测试工厂中开放该注入点。

## 安全审查边界及验证说明

- 静态核对了本轮点名的 M1/M4 实现、R3 报告及 M1/M4 测试源码；未运行测试、未执行解密/Hook/桌面进程。
- M1 高优先级安全控制（源库只读、SQLite 校验、原子替换、Zstd 硬预算、Hook 清理）源码闭环；DAT 便捷函数的默认目标矛盾阻止 M1 整体签收。
- M4 核心安全项通过静态复核；以上 3 项 P2 明确保留，不影响 M4 本轮正式签收。
- “172/172 通过”为实现方提供的信息，本报告不将其表述为独立复跑结果。

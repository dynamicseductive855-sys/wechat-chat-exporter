# R8 全模块白盒终审：M1–M4

复核日期：2026-12-01  
范围：R8 声明的 M1/M3 修复与生产接线，结合 R5–R7 报告及此前已审查的 M2/M4 契约。只读静态审查；未修改业务代码、未运行测试。201 passed / EXIT=0 为派发方报告，包含的 sandbox/E2E 测试源码已检查部分调用与断言，但本轮未独立复跑。

## 总结裁定

**不予 M1–M4 全模块最终签收。**

| 模块 | 裁定 | 本轮依据 |
|---|---|---|
| M1 | **正式签收** | DAT 默认模式已纯内存返回；Zstd 对 memoryview 使用 nbytes，压缩/解压入口共用输入限长；多字节 array('Q') 反例源码覆盖两条入口。 |
| M2 | **有条件通过，保留 P2** | 既有复核的只读 SQLite、流式读取、批次上限与排序检查无新增回归；附件语音解码仍通过 capture_output=True 无界收集子进程输出，且只在结束后检查 PCM 文件大小（P2-1）。 |
| M3 | **不签收** | 两项 P1：普通导出文件名仍含原始 session.username；标识符脱敏将不同手机号/邮箱联系人统一变成固定占位符，破坏 contact_id 唯一性。另有会话级全量 materialize 的资源 P2。 |
| M4 | **R5 原签收保留，新增 P2 跟踪** | 与新 terminal 标志交互时，取消 API 可能报告 accepted=false 但 status=cancelling；需修正状态响应。 |

## 已验证修复

### M1

- `decrypt_dat_file(output_path=None)` 立即返回解密字节和扩展名，不创建文件；显式落盘路径仍校验源目标不同、禁止写回源树、临时写入、校验并原子替换。
- `_buffer_size()` 对 memoryview 使用 `int(data.nbytes)`；`_check_input_size()` 和 `maybe_decompress_text()` 在 `bytes(value)` 前调用对应字节数检查。新增 `array('Q')` 视图测试分别覆盖 maybe-text 和 decompress 入口，且单字节视图有边界内用例。
- 对应源码/用例：`app/core/native/zstd_helper.py:261-280,323-345`、`tests/test_m1_native_and_dat.py:910-937`、`app/core/decrypt/dat_decryptor.py`、`tests/test_m1_native_and_dat.py:875-893`。

### M3 提交与生产接线

- 最后一个会话提交的 finally 在短 `state_lock` 内先置 terminal 再清 committing；真实后台任务并发用例等待提交窗口并验证提交后取消拒绝、游标存在（`pipeline.py:650-662`、`tests/test_m3_export_and_aics.py:1423-1460`）。
- REST 创建任务及 CLI 导出均使用标准 ExportPipeline。Pipeline 在 `_run()` 局部按配置创建 AttachmentResolver、带 XOR/AES 密钥的 AttachmentArchiver 和按需 AiCsPusher，避免向共享实例回写 per-task export_root；owned pusher 在 finally 关闭。
- 附件 resolver 使用原始消息定位源文件，再把路径合并进脱敏导出副本；归档文件名和附件清单消费脱敏字段。style_jsonl 改为任务级聚合一次输出。
- 测试源码包含 live-uvicorn API 导出、真实下游导入与 CLI subprocess 用例；这是静态确认，不是本轮运行证据。

## M3 阻断项

### P1-1：普通导出与 persona 文件名泄露原始联系人标识

Pipeline 已生成 `masked_session`，但普通格式文件名仍使用 `sanitize_segment(session.username)`，persona 文件名也同样使用原始 session.username（`app/core/export/pipeline.py:581,601`）。当 username 是手机号时，文件路径以及返回的 artifact/output_files 路径仍含明文。R6 新测试只读取文件内容，没有检查 `str(path)` 或 artifact 路径，因此当前测试可通过而路径仍泄露。

请让所有导出文件名只使用脱敏后且唯一的任务内标识，并增加断言扫描文件名、完整路径、返回 DTO 与日志/SSE，而不只扫描文件内容。

### P1-2：固定占位符会合并不同联系人

`mask_identifier()` 对手机号/邮箱调用普通 `_PII_RULES`，输出固定的 `[PHONE]`、`[EMAIL]`。不同联系人因此得到同一个 `session.username/contact_id`，推送到 wechat-ai-cs 后可能被当作同一联系人；多个不同外部标识也会丢失唯一性。现有回归用例只有一个手机号联系人和一个邮箱 sender，没有测试两个不同联系人的映射是否冲突。

请采用稳定、不可逆且不会跨标识碰撞的映射（例如按账户/配置密钥作域隔离的 HMAC 标识），并确保 JSON/CSV/推送及增量逻辑对映射语义一致。只有 PII 消失不足以证明数据契约正确。

## 其他遗留项

### P2-1：语音解码器输出捕获无界（M2）

`attachment_resolver.py:305` 仍使用 `subprocess.run(..., capture_output=True, timeout=30)`；PCM 文件大小在进程结束后才检查。解码器可在超时内写大量 stdout/stderr 或扩张临时 PCM 文件，事后上限无法防止资源耗尽。R4 已列该边界，本轮未看到流式限额/硬性输出约束或相应资源反例。

### P2-2：Pipeline 全会话消息与全局 style pair 聚合占内存（M3）

`pipeline.py:524` 仍把 `iter_messages()` 全量转成 list；启用 style_jsonl 时 `style_pairs_box` 继续累积所有会话 pairs 到任务结束。M2 Reader 的 fetchmany 有界不等于端到端有界。建议分块产出或设定并验证任务级硬预算。

### P2-3：取消 API 响应与 pipeline terminal 标记短暂不一致（M4 交互）

Pipeline 在最后 cursor commit 后即可置 `task.terminal=True`，但 background runner 只有在整个 `_run()`（包括任务级 style_jsonl 写出和终态事件）返回后才设置 `state.result/done`。此间 `TaskManager.status()` 可能仍回报 running；`routes.py:819-827` 随后会返回 `accepted=false, status="cancelling"`。这不是终态 API 的一致响应。建议暴露 finishing 状态，或在拒绝取消时返回真实状态/冲突语义，并用路由级屏障用例覆盖该窗口。

## 最终签收状态

- **M1：签收。**
- **M2：P1 核心项通过，保留语音解码资源 P2；本轮不作无保留签收。**
- **M3：不签收，P1-1 与 P1-2 必须先收口。**
- **M4：保留 R5 签收，新增 R8-P2-3 API 终态响应跟踪。**
- 因 M3 未签收，项目不能标记为 M1–M4 全模块最终白盒签收。

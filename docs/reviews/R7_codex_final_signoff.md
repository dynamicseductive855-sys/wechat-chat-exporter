# R7 最终白盒签收复核：M1–M4

复核日期：2026-12-01  
范围：`app/core/decrypt/dat_decryptor.py`、`app/core/native/zstd_helper.py`、`tests/test_m1_native_and_dat.py`，并结合 R5/R6 签收报告汇总模块状态。只读静态检查；未运行测试、未改业务代码。DeepSeek 自报 189/189 未独立复跑。

## 结论

**M1 暂不正式签收。** R5 的 DAT 默认落盘 P1 已修复；但 Zstd 输入限长对某些受支持的 `memoryview` 视图仍以元素数而不是字节数计量，超大缓冲仍可能通过检查后在 `bytes(value)` 复制。该项是剩余 P2，需补齐并增加反例。

## 本轮修复复核

### R5 M1-P1：DAT 无输出路径

**通过。** `decrypt_dat_file(output_path=None)` 现在直接返回 `(plain, ext)`，不构造默认目标、不写盘；显式提供路径时仍执行 distinct、源树外检查、临时文件、魔数校验与原子替换（`app/core/decrypt/dat_decryptor.py`）。新增测试覆盖解密结果正确以及源目录文件集合保持不变（`tests/test_m1_native_and_dat.py::test_r5_decrypt_dat_file_none_output_returns_in_memory_without_writing_source_dir`）。

### R5 M1-P2：文本解压前输入限长

**部分通过，仍有 P2。** `maybe_decompress_text()` 现于 `bytes(value)` 前检查 bytes/bytearray/memoryview；普通 byte-format 的 bytes、bytearray 与 memoryview 用例覆盖了拒绝和边界内成功。但实现以 `len(value)` 判断长度。对 itemsize 大于 1 的 memoryview（例如由多字节数组导出的 view），`len(view)` 表示元素数，而复制的 `bytes(view)` 按 `view.nbytes` 产生字节。该输入因此可能低估至多若干倍并绕过 `MAX_INPUT_BYTES`。底层 `_check_input_size()` 对 memoryview 也使用 `len(data)`，解压入口存在同一问题。

#### M1-P2-1：memoryview 字节数上限可被非字节格式绕过

在限长前对 memoryview 使用 `nbytes`，对 bytes/bytearray 使用字节长度，并让所有调用入口共用该判定。新增反例应构造多字节格式且 `len(view) <= cap < view.nbytes` 的视图，确认在复制前拒绝；同时覆盖 `maybe_decompress_text()` 与 `decompress_bytes()`。

## M1–M4 当前白盒状态

| 模块 | 状态 | 依据 |
|---|---|---|
| M1 native/decrypt/discovery | **暂不签收** | R5 P1 已闭环；本轮确认 DAT 默认行为修复，但 Zstd 对非字节格式 memoryview 的输入硬上限仍可绕过，见 M1-P2-1。 |
| M2 db_reader/xml_parser/attachment_resolver | **尚无独立模块签收结论** | R4/R6 范围内，DB batch_size 边界等复核通过；R6 对外给出的交付结论为 M2+M3 整体暂不签收，不能据此宣称 M2 单独完成正式终审签收。 |
| M3 export/state_store/formatters/archiver/pusher/pipeline | **暂不签收** | R6 P1：PII 开关未遮蔽 session.username/contact_id 与 sender_wxid，仍可泄露到导出、推送和附件清单。R6 另记录提交之后、任务进入 terminal 之前的取消状态窗口。 |
| M4 API/SSE/desktop/UI/CLI | **已签收** | R5 正式签收；保留的三项低风险 P2 已在 R5 报告中披露。 |

## 验证边界

- 对照了 R5/R6 报告及本轮三个文件；只核验反例测试源码，不运行测试。
- 189/189 为实现方自报，不能视为本次独立测试结果。

# R9 最终白盒签收复核：M1–M4

复核日期：2026-12-01  
范围：R9 点名的 ai_style_processor.py、pipeline.py、routes.py、test_m3_export_and_aics.py，并核对 R8 状态与既有 M1/M2/M4 报告。只读静态复核；未改业务代码、未运行测试。203 passed / EXIT=0 为派发方及 Antigravity 报告，本轮未独立复跑。

## 总结

**M1–M4 暂不能全部最终签收。** R9 已闭环 R8 文件路径明文泄露与 cancel 状态文案问题；但 mask_identifier 当前输出未加密钥、仅 32 位的 SHA-256 标签，既可枚举手机号反查，也不能满足“不同联系人绝不碰撞”。此项仍阻止 M3 签收。

| 模块 | 裁定 | 当前状态 |
|---|---|---|
| M1 | **正式签收** | R7 遗留 memoryview 字节上限由 nbytes 校验，array('Q') 两入口反例已在源码中。 |
| M2 | **有条件签收，保留 P2** | 既有 SQLite 只读、消息归并、batch_size 边界通过；attachment_resolver 仍使用 capture_output=True 且仅在进程结束后检查 PCM 大小，解码器输出资源无硬上限。 |
| M3 | **不签收** | 输出目录和常规/persona 文件名已改用脱敏 username；R8 的两项新路径/双联系人测试源码齐备。但标识哈希仅 32 bit 且无密钥，存在低熵 PII 可枚举反查及大联系人集碰撞风险。 |
| M4 | **正式签收，保留既有 P2** | R5 已签收；R9 cancel 拒绝时返回最新任务状态，不再固定报告 cancelling。 |

## R9 修复复核

### 文件/目录名脱敏

通过静态检查：常规格式和 persona 文件名均从 masked_session.username 生成；mask_pii 开启时 session 目录优先使用该脱敏 username。新增用例扫描导出根下完整相对路径并检查文本产物内容，覆盖手机号和邮箱。源 session_id 仍用于 reader 查询和游标提交，避免破坏数据库定位。

### cancel 状态

routes.py 在 cancel 返回 False 时再次读取任务状态，返回 latest.status；只有 accepted=True 才返回 cancelling。能避免 R8 报告的“accepted=false 但 status=cancelling”矛盾。此项只作源码复核，未运行 API 屏障测试。

### 两联系人反例

新增测试用两个手机号 session，验证导出 contact_id 不相同且源对象/增量游标仍用原始 ID。它证明这两个 fixture 没有碰撞，不证明短哈希对任意 ID 集都不碰撞。

## M3 阻断项 P1：短、无密钥哈希不是可靠身份映射

ai_style_processor.py 的 _hashed_label 将手机号等值规范化后计算 SHA-256，并只取前 8 个十六进制字符（32 bit）；没有秘密密钥或账户域隔离。

1. **可枚举反查**：手机号空间低熵且格式范围有限。攻击者可对候选号码计算同一 SHA-256 前缀，恢复标签对应的号码。因此输出不含原文不等于标识已匿名化。
2. **碰撞并非绝无**：32 bit 标签在联系人较多时可能映射到同一 contact_id。两联系人测试只验证一对固定号码，不能证明全域唯一；碰撞会让下游导入把不同联系人混为一体。

建议使用持久、随机且不随导出变化的本地秘密，以 HMAC 对账户/配置域和规范化标识生成足够长的 token（至少 128 bit 输出），并加入映射碰撞处理与跨次导出稳定性测试。需同时断言导出、推送、style_pairs 及附件清单字段一致，源对象与游标仍保留原始 ID。

## 既有资源边界 P2

- **M2 解码器输出**：attachment_resolver.py 的 subprocess.run(capture_output=True, timeout=30) 会在进程结束后才返回；PCM 大小检查位于结束之后。超时不等于 stdout/stderr 或临时 PCM 有字节上限，仍有资源耗尽边界。
- **M3 全任务内存**：pipeline.py 将每会话 iter_messages 立即 list 化，启用 style_jsonl 时再把各会话 pairs 聚合在内存列表后统一写出。Reader 的 fetchmany 有界不能使端到端内存有界。
- **M4 已签收 P2**：R5 报告保留了 SSE 旧 Last-Event-ID 缓存窗口重同步、open-path 检查/打开 TOCTOU、测试/嵌入构造器弱 token 三项跟踪风险；R9 未修改相关路径。

## 最终意见

- M1：正式签收。
- M2：既有功能白盒检查通过，保留解码资源 P2。
- M3：不签收；先解决标识哈希的反查与碰撞语义，再复审。
- M4：正式签收；R9 cancel 状态返回修复通过源码复核，保留 R5 已披露 P2。
- 因 M3 尚有 P1，项目当前**不满足 M1–M4 全模块最终白盒签收**。

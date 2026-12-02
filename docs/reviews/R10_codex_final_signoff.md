# R10 全模块最终白盒签收复核：M1–M4

复核日期：2026-12-01  
范围：state_store.py、ai_style_processor.py、pipeline.py、test_m3_export_and_aics.py，以及 R5–R9 历史签收状态。只读静态复核；未修改业务代码、未运行测试。205 passed / EXIT=0 为 Antigravity/DeepSeek 报告，不是本轮独立复跑结果。

## 总裁定

**暂不能给出 M1–M4 全模块无保留最终签收。** R9 的裸短 SHA 问题已改为 HMAC-SHA256；密钥没有进入 AppConfig、配置 API 或显式日志路径。但 M3 持久标识还有一个 P1 fail-open：Pipeline 取持久盐失败时吞掉异常并生成临时随机 key，之后仍可生成导出/推送数据；重试会产生不同 contact_id。首次并发初始化也有跨 StateStore 实例的盐覆盖竞态，见 P2-1。

| 模块 | 当前签收状态 | 说明 |
|---|---|---|
| M1 | **正式签收** | R7 修复及 array('Q') memoryview 字节数限长反例源码通过静态复核。 |
| M2 | **有条件通过，保留 P2** | 既有只读、流式归并、batch_size 检查通过；语音解码 subprocess stdout/stderr 捕获和临时 PCM 输出仍缺执行期间硬上限。 |
| M3 | **不签收** | HMAC、文件路径脱敏及 R9 cancel 文案修复已落地；但盐读取失败会静默退回随机 key，破坏跨次稳定 contact_id。另有首次并发初始化和 64-bit 截断风险。 |
| M4 | **正式签收** | R5 已签收；R9 accepted=False 时返回最新状态的补丁经源码核对。保留 R5 已报告的低风险 P2。 |

## R10 声称修复复核

### 内部盐存储

通过项：schema 增加独立 internal_kv 表；pii_hmac_salt 以随机 32-byte 值的 hex 形式持久化，不写入 config 表、AppConfig 或 API DTO。get_config/update_config 仍只读写 config；静态搜索未见盐值输出日志。

风险项：get_or_create_pii_salt() 仅持有当前 Python 对象的 RLock，执行 SELECT → 生成盐 → UPSERT，没有跨连接事务锁。两个独立 ExportStateStore 实例/进程若同时首次初始化，可能同时 SELECT 到空值，各自返回不同盐，后写入者会覆盖前一个盐；对应任务会生成不同联系人标签。

### HMAC 标识符

通过项：使用 HMAC-SHA256、tag 命名空间、手机号等数值类规范化；内存默认 key 为随机 32 bytes；pipeline 正常情况从 StateStore 获取持久 key。测试源码覆盖同盐稳定、换盐变化、不是裸 SHA 和两个固定号码标签不同。

剩余边界：输出截断为 16 个 hex 字符（64 bit），不是 R9 建议的 128 bit。对常见本地联系人集碰撞概率很低，但不满足数学上的“绝不碰撞”；标签跨导出稳定也会允许持有标签的接收方跨文件关联同一联系人。这是 P2，不单独阻断签收。

### 文件名/取消返回

通过项：R9 已让 masked_session.username 同时用于 session 目录、普通格式文件名和 persona 文件名；路径测试检查相对路径与文本产物。cancel 被拒时，routes.py 重取 latest 状态并返回其 status，不再固定返回 cancelling。

## M3 阻断项 P1-1：持久盐读取失败时静默使用临时 key

pipeline.py 的 _pii_hmac_key() 在 state 缺失时返回 None 可以作为测试/无状态调用的 fallback；但当已配置 state 且 get_or_create_pii_salt() 抛出异常时，当前也捕获并返回 None。AiStyleProcessor 随即生成进程随机 key，pipeline 没有终止任务，仍可能导出或推送该临时 contact_id。

如果推送已发生而游标提交随后失败，重试恢复持久盐后会得到不同 contact_id，造成下游联系人分裂及重复学习数据。建议区分“无 StateStore”与“已配置 StateStore 但盐读取失败”：后者应 fail closed，在任何导出/推送副作用之前返回安全错误。增加 StateStore 盐读取失败反例，断言无文件产物、无推送、游标不变。

## P2 跟踪

1. **M3 首次并发建盐**：用 SQLite 写事务或 INSERT OR IGNORE 后回读赢家值，确保多进程共享状态库时所有调用返回同一个 key；增加两个独立 store 同步首次初始化测试。
2. **M3 HMAC 标签宽度**：建议从 64 bit 扩至至少 128 bit；增加长集合或可注入 digest 的碰撞处理断言。当前两手机号测试只是固定样例，不足以证明全域不碰撞。
3. **M2 解码资源**：attachment_resolver.py 的 subprocess.run(capture_output=True, timeout=30) 仍会把 stdout/stderr 收集到进程结束；PCM 大小也在结束后才检查，保留执行期间资源耗尽 P2。
4. **M3 内存预算**：pipeline 仍把每会话全部消息 list 化，并把所有 style pairs 聚合在任务级内存列表后写出；Reader fetchmany 不能限制端到端峰值内存。
5. **M4 历史 P2**：R5 的 SSE 旧 Last-Event-ID 窗口、open-path 检查/使用 TOCTOU、嵌入测试构造器弱 token 项保持跟踪；R10 未改动这些区域。

## 最终状态

- M1：正式签收。
- M2：核心功能通过，保留资源 P2。
- M3：暂不签收，须先修复 StateStore 盐读取失败时 fail-open。
- M4：正式签收，保留既有 P2。
- 因 M3 尚有 P1，当前项目**不满足 M1–M4 全模块最终白盒签收**。

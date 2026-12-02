# R6 白盒终审报告：M2 + M3

复核范围：按 R4 报告及本轮要求，只读检查 `pipeline.py`、`attachment_archiver.py`、`db_reader.py` 与 `test_m3_export_and_aics.py`。未修改业务代码、未运行测试。DeepSeek 自报 187/187 未独立验证。

## 结论

**M2 + M3 暂不正式签收。** 本轮确认 R4 的两个目标 P1 已有实质修复，两个 P2 也有对应实现与回归用例；但 P1-2 全链路脱敏仍有可证实的字段遗漏：接触人/发送人标识未遮蔽，仍会进入常规导出、推送及附件清单。另发现提交完成到任务终态之间存在窄取消竞态，列为 P2 跟踪。

## R4 问题复核

| 项目 | 结论 | 证据 |
|---|---|---|
| P1-2 元数据 PII 脱敏 | **未完全闭环** | Pipeline 创建脱敏副本时处理消息正文、发送人/引用姓名、附件文件名和会话显示名等；但 `_masked_session()` 不处理 `session.username`，`_export_view()` 不处理 `message.sender_wxid`。白名单序列化仍将它们写为 JSON/CSV 的 `contact_id`、`sender_id`；Markdown 输出会话 ID；推送复用同一 DTO。附件清单也直接记录 `session.username` 与 `message.sender_wxid`，归档模板在没有发送人姓名时还会回退使用 sender_wxid（`app/core/export/pipeline.py`、`app/core/export/formatters.py`、`app/core/wechat/models.py`、`app/core/export/ai_cs_pusher.py`）。现有 R4 脱敏测试把手机号放入正文、姓名、会话显示名和文件名，没有在 username/contact_id 或 sender_wxid 中放手机号，故未覆盖遗漏。
| P1-7 取消/提交互斥 | **核心阻塞已修复，另有终态边界 P2** | `committing` 状态只在短锁内切换，SQLite 游标提交在锁外执行；提交期间取消可快速返回 False，提交前取消保持游标不推进（`pipeline.py`）。测试启动后台导出线程，以 Event 阻塞真实提交，再断言取消不阻塞且拒绝；另有提交前取消反例（`test_m3_export_and_aics.py`）。但提交返回后先清 `committing`，任务稍后才在 runner 的 finally 标记 terminal；在该间隙，取消可返回 True，尽管当前会话游标已提交。单会话任务可能最终显示 completed。见 P2-1。
| P2 DB batch 上限 | **通过** | `MAX_BATCH_SIZE=5000`；公开 `iter_messages()` 在读取前调用严格整数和值域校验，拒绝 bool、浮点、字符串、None、非正数及超过 5000。测试源码覆盖上下界和非法值。
| P2 附件去重落盘校验 | **通过** | `_lookup()` 找到状态库记录后会重新计算归档文件 SHA-256，仅实际哈希与索引键相同时复用；文件被同长度篡改时按未归档处理。新增测试源码覆盖替换文件的反例。

## 必须修复

### P1-1：联系人/发送人标识未进入请求级脱敏路径

当前脱敏覆盖了显示姓名与正文等字段，但标识字段仍以原文进入产物。若微信联系人的 username 或发送者 wxid 实际包含手机号、邮箱等受支持 PII，`mask_pii=True` 仍会泄露：

- `ChatMessage.to_export_dict()` 将 session_id/sender_wxid 输出为 contact_id/sender_id。
- JSON、CSV、Markdown、推送都消费这些未遮蔽字段；推送外层 `contact_id` 同样来自 session.username。
- 附件清单写入 session_id 与 sender_wxid；归档模板可将 sender_wxid 用作路径字段。

请在不改变 `mask_pii=False` 行为的前提下，补齐请求级脱敏映射，并确定直推时脱敏 contact_id 的下游身份语义（若需保留身份关联，使用稳定的隐私安全映射并写清契约）。增加 username/contact_id、sender_wxid 含手机号的测试，对所有 JSON/CSV/Markdown/Excel/manifest/推送 body 检查无原值，且检查源 DTO 未改变。

## P2 跟踪

### P2-1：游标提交后、任务 terminal 前的取消窗口

`_export_one()` 在提交后清除 `committing`，之后才回到任务循环；TaskManager 在整个 pipeline 返回后才设置 `terminal`。取消若恰好在该窗口到达，会设置 cancel 并返回 True，但游标已经提交；单会话任务可能最终仍为 completed。可通过显式的 finishing/terminal 状态或在提交后原子更新任务状态解决。补充屏障用例，卡在 commit 返回与 terminal 转换之间并断言取消返回值、最终状态和游标一致。

现有测试确实使用后台任务线程和同步 Event 形成双线程交错，覆盖“commit 正在运行时 cancel 不等待/返回 False”；这里指出的是测试未覆盖的提交后窄窗口。

## 验证范围

- 已静态核对四个指定文件、R4 报告相关条目及新增反例源码；未运行测试。
- M2 的 batch_size 上限与 M3 的落盘哈希复核可签收；M3 P1-2 遗留阻止 M2+M3 整体签收。
- 187/187 为实现方自报，不代表本次独立复跑。

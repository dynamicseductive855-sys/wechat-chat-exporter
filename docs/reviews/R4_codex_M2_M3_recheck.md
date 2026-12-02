# R4 白盒复核报告：M2 + M3

审查日期：2026-12-01  
对照：docs/reviews/R2_codex_M2_M3_review.md 的 9 项 P1、10 项 P2。  
范围：本轮指定的 M2/M3 源码及两份测试源码。  
方式：仅静态阅读；未运行测试、未修改业务代码。DeepSeek 自报 138/138 未独立验证。

## 结论

**暂不正式签收 M2 + M3。** R2 的大多数 P1/P2 修复已落地；但仍确认两项 P1：请求级 mask_pii 仅遮蔽消息正文，姓名/联系人标识/附件名称等仍可通过多种格式和推送带出 PII；取消请求与游标提交的锁设计存在等待后误接受竞态。另有数项 P2 资源与路径完整性问题待收口。

未确认 P0。SQLite 生产连接使用 mode=ro + query_only，跨分片消息读取现在用 fetchmany 惰性流式归并；附件 DAT 的落盘扩展名/实体哈希、CSV 全字符串公式转义和游标单调约束均已改善。

## R2 的 9 项 P1 逐项复核

| R2 项 | 复核结果 | 静态证据 |
|---|---|---|
| P1-1 普通导出/学习解耦与源游标 | **通过（适用于请求筛选后的消息集）** | pipeline.py:363-381 保留原始请求消息供普通格式/附件用，processed.messages 仅用于学习与推送；游标取 messages[-1]（:452-469），不受 AI 过滤影响。无学习样本的用例见 M3 测试 :764-779。若请求筛选后结果为空，当前不推进游标并会重复扫描，作为 P2 记录。 |
| P1-2 请求级 mask_pii 全产物/推送 | **未通过** | pipeline.py:481-497 对普通导出副本只遮蔽 ChatMessage.content；学习样本也只在正文清洗。序列化仍直接输出 contact_id/nickname/sender_id/sender_name（formatters.py:159-167,203-217），Markdown 标题/发送人及附件文件名也原样输出（:230-259）；附件归档路径从 session/sender/filename 生成（attachment_archiver.py:180-190）。AiCsPusher 同样只替换消息正文（ai_cs_pusher.py:161-168），推送外层 contact_id/nickname 保持原值（:171-178）。新增测试只把手机号放在 message content 中（test_m3_export_and_aics.py:782-819），不能证明“全产物”脱敏。 |
| P1-3 清除不存在的 AttachmentMeta.metadata 写入 | **通过** | pipeline.py:537-555 直接 resolve/替换 attachment，不再读写不存在的 metadata；真实附件端到端静态用例见 M3 测试 :822-865。 |
| P1-4 DAT 解密归档扩展名 | **通过** | attachment_archiver.py:282-309 在 archiver 内调用 decrypt_dat_bytes()，按真实 ext 计算最终路径并将明文写到唯一临时文件；测试检查 JPEG 实际落为 .jpg 且哈希与落地字节相同（test_m3_export_and_aics.py:868-897）。 |
| P1-5 StateStore secret 清单对齐模型 | **通过** | state_store.py:18-25,59-62 直接导入并由 SECRET_CONFIG_FIELDS 派生；掩码保留、显式设置和按字段清除有源码路径（:133-166）及测试（test_m3_export_and_aics.py:900-918）。 |
| P1-6 移除 0.0.0.0 loopback | **通过** | _LOOPBACK_HOSTS 仅包含 127.0.0.1/localhost/::1（ai_cs_pusher.py:25-28）；HTTP 非 allowlist 拒绝且 userinfo/fragment 拒绝（:46-67）；反例见测试 :921-930。 |
| P1-7 取消/游标提交互斥 | **未通过** | pipeline.py:455-471 在 commit_lock 内将 committing=True、执行提交，再于释放锁之前将其设回 False。并发 cancel() 在 TaskManager.cancel() 的同一把锁上等待（:125-135），拿到锁时 committing 已为 False，仍会设置 cancel 并返回 True；单会话提交完成后可能报“取消已接受”却最终成功。现有测试只手工预设 committing=True 后再调用 cancel（test_m3_export_and_aics.py:933-950），没有复现取消线程在提交锁上阻塞的真实交错。 |
| P1-8 CSV 全字符串列公式防护 | **通过** | formatters.py:43-45,87-97,173-197 对输出中的每个字符串字段调用 escape_excel_cell，布尔值单独写 true/false；测试覆盖 session/sender/content 等不可信列（test_m3_export_and_aics.py:953-977）。 |
| P1-9 DB reader 有界 fetchmany 流式归并 | **通过，默认调用有界** | db_reader.py:467-511 每 shard 建惰性生成器，heap 只暂存各 shard 的当前行；:513-573 使用 fetchmany(step) 并关闭 cursor；:587-596 限制单条原始/解压正文至 64 KiB。测试检查生成器与无消息路径 fetchall（test_m2_wechat_reader.py:455-479）。调用者可传任意大的 batch_size，另列 P2。 |

## R2 的 10 项 P2 逐项复核

| R2 项 | 复核结果 | 静态证据 |
|---|---|---|
| P2-1 媒体根目录 symlink | **基本通过** | attachment_resolver.py:160-185 在 walk 前检查 msg 根、每个媒体 base、子目录及文件 symlink，并检查 resolved containment。尚未看到对 Windows junction/reparse point 的显式拒绝与对应反例，建议纳入 P2 加固。 |
| P2-2 语音 BLOB/解码器输出端资源限制 | **未完全通过** | BLOB 查询按 MAX_VOICE_BYTES 限长（attachment_resolver.py:331-360），PCM 文件大小只在子进程退出后检查（:267-273）；subprocess.run(..., capture_output=True, timeout=30) 没有 stdout/stderr 体积限制（:297-310），解码器也可在 30 秒内持续扩展 PCM 临时文件。事后检查不能防止临时磁盘/捕获输出资源耗尽。 |
| P2-3 唯一临时名与 TOCTOU | **部分通过** | archiver/formatter 临时文件已用 mkstemp 唯一命名，目标落盘哈希校验已增加（attachment_archiver.py:60-64,192-240; formatters.py:56-84）。safe_target() 只在创建目录/临时文件前 resolve 检查一次（attachment_archiver.py:139-159），没有拒绝逐级 junction/reparse point 或在 replace 前重验父链；同权限本机进程可利用路径替换窗口。 |
| P2-4 绝对路径/.. 拒绝而非改写 | **通过** | validate_template() 对绝对路径、盘符、.、.. 返回 PATH_REJECTED（attachment_archiver.py:84-102）；测试覆盖绝对路径和 traversal（test_m3_export_and_aics.py:979-996）。 |
| P2-5 归档实体 SHA-256 | **部分通过** | 先 staging 后按归档实体字节计算 SHA，去重键与 manifest 使用此值，并校验刚落盘文件（attachment_archiver.py:195-249）；测试检查哈希等于归档字节（test_m3_export_and_aics.py:999-1025）。但 _lookup() 对已存在文件只检查路径和大小（:252-263），不重算其 SHA；文件被后续篡改但大小不变时仍会被当作完整去重目标。 |
| P2-6 正则前限长/防 ReDoS | **通过** | 所有规则为固定编译模式；process() 在 placeholder/injection 正则前对正文 _clip_bytes（ai_style_processor.py:84-103,154-170），合并过程也限制单元长度（:189-215）。 |
| P2-7 Markdown/persona 样例注入 | **通过** | persona guide 先 HTML 转义，并放入更长 fenced block、替换内部三反引号（formatters.py:99-103,255-260）；测试检查 HTML 转义及围栏（test_m3_export_and_aics.py:1081-1091）。 |
| P2-8 只读测试验证生产连接 | **通过** | 测试现在检查 reader._shards 实际连接的 PRAGMA query_only=1 并尝试写操作（test_m2_wechat_reader.py:510-516）；生产入口为 mode=ro + query_only（db_reader.py:75-82）。 |
| P2-9 DTO 严格类型与 attachments 格式 | **通过** | 复核模型的 list/非负 cursor 校验已在 R3 报告确认；pipeline 将 attachments 作为归档开关（pipeline.py:415-417,526-535），测试验证实际归档（test_m3_export_and_aics.py:1029-1065）。 |
| P2-10 游标不回退/并发临时写 | **基本通过** | SQLite UPSERT 仅在新 tuple >= 当前 tuple 时更新（state_store.py:204-232）；附件/格式器临时路径已唯一。相等游标并发提交仍会累加 total_exported，但不造成游标倒退。 |

## 新发现及额外边界

### P2-1：流式 Reader 的调用方仍把全会话累积到内存

虽然 M2 _iter_shard() 分批读取，M3 _export_one() 仍立即执行 list(self.reader.iter_messages(...))，随后又创建完整 export_messages 副本（pipeline.py:363-365,381）。面对超长会话，端到端峰值内存仍随会话总消息数增长；建议把 pipeline 改为受界分块输出，或设明确的会话消息/总字节上限。

### P2-2：用户可把 Reader batch_size 设成无界大值

iter_messages() 只做 max(1, int(batch_size))（db_reader.py:269-281），下游将该值直接交给 fetchmany()（:553-568）。默认值安全，但内部调用者若传入极大值，单 shard 和 heap 预取量仍可变成无界级别；应夹到硬上限并拒绝 bool/非整数。

### P2-3：空筛选批次不会保存扫描进度

pipeline.py:363-370 把请求筛选后的消息全部 materialize；如果本轮无匹配消息即 session_skip 返回，不记录扫描 frontier。这个做法避免用户后续放宽筛选时漏掉旧消息，但同一个空结果筛选会每次重扫全会话。若要推进游标，必须将筛选策略纳入 cursor scope/重扫策略，不能直接提交全库末尾游标。

## 签收意见

**不签收。** 至少先修复并新增反例覆盖：

1. P1 脱敏覆盖所有对外字符串字段/文件名/推送 metadata；或明确定义脱敏范围并在 UI/CLI 让用户确认保留未遮蔽标识。
2. P1 取消与“提交不可取消态”使用可正确观察的状态机；测试需用两线程/barrier 精确制造 cancel 等待 commit lock 的交错，并断言返回值、最终状态、cursor 三者一致。
3. 收口未完成的 P2-2/P2-3/P2-5，并确定 P2-1 的 Windows junction 边界。

测试源码新增反例总体有价值，但本轮没有执行任何测试；138/138 仅记录为实现方自报。独立复验应至少提供完整命令、退出码和上述新增竞争/PII/语音资源反例。

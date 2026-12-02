# R2 白盒审查报告：M2、M3 与 models.py 复核

审查日期：2026-12-01  
范围：`docs/PROJECT.md` §§3–5、7、9；本轮指定的 `models.py`、M2/M3 模块及 `test_m2_wechat_reader.py` / `test_m3_export_and_aics.py`。  
方式：仅静态阅读；未运行测试、未改业务代码。DeepSeek 报告的 72/72 与 6 条跨项目断言未独立复跑。

## 结论

**结论：退回修复。未发现本轮可确认的 P0，但当前至少有多项 P1 会使隐私选项失效、主聊天/附件导出不完整或使会话游标无法正确推进。** M2 的 SQLite 只读连接与 XML DTD/ENTITY 拦截实现方向正确；`models.py` R1 的密钥掩码、ISO 时间一致性、SSE `event_type` 和主要 bool/int 校验已落实。完整问题与建议如下。

## P0

未确认 P0。此结论不等于可签收；下列 P1 需先修复并复验。

## P1：必须修复后再签收 M2/M3

### P1-1：Pipeline 把学习过滤后的消息用于普通导出，并据此推进游标

- `app/core/export/pipeline.py:355-368` 先收集源消息，接着 `processed = self.processor.process(messages, session)`，并将 `processed.messages` 赋给 `kept`。
- `app/core/export/ai_style_processor.py:145-160` 会剔除 system、非 `text/quote`（包括所有图片/文件/视频/语音）、占位符及注入文本。
- `pipeline.py:387-402` 的 JSON/CSV/Markdown/Excel/附件归档与 `:410` 的推送均使用这个 `kept`；这违反 `PROJECT.md §4.2` 的明确约束“过滤消息不删除原始普通聊天导出，只从学习对与 AI-CS 推送文本中排除”。普通聊天记录会丢消息，附件归档也拿不到消息。
- `pipeline.py:428-437` 还用 `kept[-1]` 推游标。若一个增量批次只含附件、system 或被过滤文本，`kept` 为空会触发 `IndexError`；若尾部源消息被过滤，游标停在较早的文本消息，重复读取尾部数据。

**修复要求：** 将 `source_messages` 与 `learning/push_messages` 分开。普通格式和附件归档消费完整源消息（应用 mask 配置的副本），学习对/推送才应用占位符与注入过滤。游标由本轮完整读取/成功导出的源消息最大三元组确定，不得由过滤后的消息推导；空输出仍应可完成并正确处理游标语义。

### P1-2：`ExportRequest.mask_pii` 未实际控制导出与推送，存在明文 PII 外发/落盘风险

- `pipeline.py:364` 调用 processor 时只传 `messages, session`，没有用 `request.mask_pii`、`request.merge_window_seconds` 或 `request.filter_injection` 配置 processor。
- `AiStyleProcessor` 仅在实例字段 `mask_pii=True` 时脱敏 (`ai_style_processor.py:119-132`)；pipeline 默认实例为 `AiStyleProcessor()` (`pipeline.py:201`)，因此请求体里的 `mask_pii=true` 不会生效。
- `_push()` 把 `mask_pii` 传给 `AiCsPusher.push_session()` (`pipeline.py:449-454`)，但 `ai_cs_pusher.py:143-164` 从未读取该参数，渲染的仍是原文消息。
- 普通导出同样取 `kept` 内容，且没有请求级脱敏。

**修复要求：** 每任务以不可共享的 processor/config 快照应用请求的 PII、merge window、injection 选项；推送前必须使用脱敏后的消息副本。增加端到端测试：通过 `ExportRequest.from_dict({"mask_pii": true})` 启动 pipeline，断言 JSON、CSV、persona、推送 body 和下游临时库均无 PII，源对象/源库保持原文。

### P1-3：Pipeline 访问 `AttachmentMeta.metadata`，但该字段不存在；附件批次会失败

- `pipeline.py:474-481` 对每个有附件的消息执行 `attachment.metadata = dict(attachment.metadata or {})`。
- 当前 `models.py:410-425` 的 `AttachmentMeta` 没有 `metadata` 字段；第一次附件消息会抛 `AttributeError`，在 `pipeline.py:304-312` 被捕获为 `INTERNAL_ERROR`，任务失败。
- 目前 M3 测试的 pipeline fixture `_conversation()` 只构造文本消息 (`tests/test_m3_export_and_aics.py:91-97`)，因此自测不覆盖此路径。

**修复要求：** 删除不需要的 metadata 写入，或在模型中明确增加有类型/白名单字段；不能用动态给 dataclass 加属性的方式。增加带 `AttachmentMeta` 的真实 pipeline 测试，断言 resolver、归档、manifest 和导出串联成功。

### P1-4：`.dat` 图片归档把解密结果写到另一个扩展名路径，随后替换找不到临时文件

- `AttachmentArchiver._write_atomic()` 的临时名为 `.{target.name}.tmp` (`attachment_archiver.py:243`)；调用 `decrypt_dat_file(source, tmp)` (`:245-250`)。
- `dat_decryptor.decrypt_dat_file()` 若传入输出后缀与图片真实扩展名不一致，会执行 `dst = dst.with_suffix(ext)` (`app/core/decrypt/dat_decryptor.py:352-357`)。传入 `.photo.jpg.tmp` 会实际写成 `.photo.jpg.jpg`，而不是 archiver 期待的 `tmp`。
- 随后 `attachment_archiver.py:265` 执行 `os.replace(tmp, target)`，临时文件不存在，导出失败；旁边还可能遗留额外 `.jpg` 文件。

**修复要求：** 解密 API 应写精确指定的临时目标并仅返回格式元信息；或 archiver 接收实际返回路径并在同一导出目录原子替换。失败时清理所有派生临时文件。补 V3/V4 图片经真实 `AttachmentArchiver.archive()` 的测试。

### P1-5：状态库的 secret 字段清单漏掉 `image_xor_key`

R1 已在 `models.py:131-133` 将 `image_xor_key` 加入 `SECRET_CONFIG_FIELDS`；但 `app/core/export/state_store.py:59` 的 `_SECRET_FIELDS` 仍只有 `db_key,image_aes_key,aics_password`。`update_config()` 对遗漏字段按普通配置合并 (`state_store.py:130-156`)，masked placeholder 会覆盖有效 XOR key；明文更新也没有和其他 secret 一致的保留/清除语义。

**修复要求：** StateStore 从模型唯一秘密字段定义派生，不保留第二套过时清单；覆盖“GET 掩码后原样 PUT 不覆盖密钥”“显式替换”“显式清除”三个行为。

### P1-6：HTTP `0.0.0.0` 被当作允许的 loopback 下游地址

`app/core/export/ai_cs_pusher.py:26` 把 `0.0.0.0` 放进 `_LOOPBACK_HOSTS`，且 `validate_base_url()` 对该 host 的 HTTP 放行 (`:45-59`)。`0.0.0.0` 是未指定/通配绑定地址，不是 loopback 地址，违反 `PROJECT.md §4.5/§7.9` 的“仅 loopback HTTP 或 HTTPS”。这会把“仅本机 HTTP”规则错误放宽。

**修复要求：** 从允许集移除 `0.0.0.0`；验证 `localhost` 解析后确实只指向 loopback；拒绝 URL userinfo 与无必要的片段/凭据参数。保持 HTTPS 默认 TLS 验证开启、`trust_env=False` 与非 2xx 映射逻辑。

### P1-7：取消与提交之间有竞态，取消确认后仍可能推进游标

- pipeline 在 `pipeline.py:423` 检查 `task.cancel.is_set()`，之后才调用 `state.commit_session_cursor()` (`:428-437`)。
- 取消请求在该检查之后、游标提交之前到达时，`cancel()` 会成功设置 Event (`TaskManager.cancel`, `:122-127`)，但 `_export_one()` 不再检查，仍然提交游标。
- 当前 `test_pipeline_cancel_does_not_advance_cursor` (`tests/test_m3_export_and_aics.py:563-590`) 在读迭代阶段触发取消，只覆盖早期检查，不覆盖该提交窗口。

**修复要求：** 将“取消生效/进入提交不可取消态/提交游标”序列化到同一个任务锁或状态迁移；提交后到达的取消应返回未接受/明确终态，不得返回 accepted 后仍提交。增加在最后检查与 commit 之间精确触发取消的回归断言。

### P1-8：CSV 公式注入仅保护 `content` 列

- `formatters.py:165-181` 只对 `row["content"]` 调用 `escape_excel_cell()`；`contact_id,sender_id,sender_name,role,created_at,msg_type,external_message_id` 等其余字符串原样写入 CSV。
- 聊天室 ID、显示名、发送人字段受源数据库控制，若以 `=`, `+`, `-`, `@`, tab 或 CR 开头，Excel 打开 CSV 时仍可能解释为公式。测试 `test_csv_export_has_bom_fixed_header_and_escaped_formula` (`tests/test_m3_export_and_aics.py:147-172`) 只把恶意值放在 content。

**修复要求：** 对每个用户/源控制的字符串单元格统一作公式转义，数值/布尔字段保持原类型/契约表示；测试逐列覆盖公式前缀。

### P1-9：多分片“k 路归并”先把每片整会话 fetchall，内存无界

- `db_reader.py:486-489` 为每个活动 shard 调用 `_fetch_all()` 并保存完整 `list[ChatMessage]`；`:557-604` 对整个消息表 `fetchall()` 后再构造全部模型对象。
- `_iter_batches()` 到之后才按 `batch_size` 产出 (`:491-517`)；因此 `DEFAULT_BATCH_SIZE=1000` 只限制 yield 大小，并未限制 SQL 拉取量或峰值内存。读取大客户群的数百万条会话可直接占满 RAM。模块还定义 `_MAX_TEXT_BYTES=64 KiB` (`:33`) 但没有实际使用。

**修复要求：** 每个 shard 使用有界 `fetchmany`/keyset cursor，heap 中每片只保留当前一行或有限小批次；对 XML/文本字节数也执行上限。按三元组排序与严格 `>` 保持不变。

## P2：应在联调/发布前收口

### P2-1：AttachmentResolver 的根目录符号链接没有在 walk 前拒绝

`attachment_resolver.py:159-174` 拒绝 `msg` 根为 symlink，也在遍历中剔除子目录 symlink，但 `base = root / sub` 没有 `is_symlink()` 检查。若 `msg/file`、`attach`、`image` 或 `video` 本身是指向账号树外部的 symlink，`os.walk(base, followlinks=False)` 以该路径作为遍历起点，仍可能枚举外部树（后续 `_is_within` 会拒绝取用的路径，但遍历本身已发生）。对 `base` 本身须先拒绝 symlink/reparse point，再走访。

### P2-2：语音 BLOB 与解码器输出的限制不在产生端

`attachment_resolver.py:305-348` 对数据库 BLOB 直接转成完整 `bytes`，没有长度检查；`:298` 捕获 stdout/stderr 且没有设置 `max_output`，解码器可在 30 秒内写出大量 PCM 到临时盘。`MAX_DECODED_BYTES` 只在进程完成后读入整个 PCM 再检查 (`:264-266`)，挡不住内存/磁盘耗尽。应在 SQL 端限制/先取 length、限制子进程输出与临时文件增长。

### P2-3：AttachmentArchiver 确认路径在内，但存在并发临时名冲突与 TOCTOU

模板分段净化、ADS/设备名检查及最终 `resolve()` containment (`attachment_archiver.py:59-73,123-143`) 大体正确；不过 `_write_atomic()` 和 `formatters.atomic_write_bytes()` 使用固定 `.{target}.tmp` (`attachment_archiver.py:243`, `formatters.py:55-70`)，两个并行任务写相同目标时会互相覆盖/替换临时文件。检查路径后再 `mkdir/open` 也存在 symlink 交换窗口。改用唯一 O_EXCL 临时文件，逐级拒绝 reparse point，并在替换前重验目标父链。

### P2-4：模板中的绝对路径/`..` 被悄悄改写而不是拒绝

`_render_template()` 将反斜线换成 `/` 并过滤空段和 `.` (`attachment_archiver.py:108-109`)，`sanitize_segment()` 又把 `..` 改写成 `_` (`:63`)。这降低了越界结果的可能性，但与 §4.4 的明确规则“拒绝绝对路径、`..`”不一致；危险/非法模板应返回 `PATH_REJECTED`，不可静默变形。

### P2-5：SHA-256 记的是源文件，不一定是归档实体

`archive()` 先对源文件哈希 (`attachment_archiver.py:155-160`)，`.dat` 解密后归档的是明文图片、voice 归档的是 WAV (`:162-165,236-265`)，manifest 中仍写源内容 SHA。对解密/转码结果而言该值不是归档实体哈希；普通 copy 也没有回读验证目标哈希。应区分 `source_sha256` 与 `archived_sha256`，去重与 manifest 按明确的实体字节定义一致。

### P2-6：PII/注入正则是有界且固定模式，但 16 KiB 上限没有先于每个正则

`ai_style_processor.py:56-80` 的模式为固定、无嵌套无界量词；当前看不到典型灾难性回溯。但 `process()` 在 `sanitize_text()` 裁剪至 16 KiB 之前，先把完整 `raw` 传给 `is_placeholder()` 和 `looks_like_injection()` (`:150-157`)，故任意大消息仍可被多轮正则扫描；`_merge()` 后合并文本也没有总长度上限 (`:176-200`)。应先做输入 byte cap 再执行所有 pattern，并给合并问答总长加上限。当前固定模式本身未发现可确认的 ReDoS。

### P2-7：Markdown/话术样例的用户文本仍可构造 Markdown 语义

`formatters.escape_markdown()` 只转义 `&<>` (`formatters.py:87-91`)；`MarkdownExporter` 直接拼接 `ctx.persona_guide` (`:241-243`)，而 guide 的 `samples` 是原始问答文本 (`ai_style_processor.py:249-280`)。普通消息正文的原始 HTML 已转义，但 persona 样例可带入 HTML/链接/标题等 Markdown 结构。聊天内容属于不可信输入，需对 persona 逐项按纯文本 fence/适当转义后再写 Markdown。

### P2-8：`WeChatDbReader` 的只读测试没有验证 reader 自己的连接配置

`test_source_databases_are_read_only` (`test_m2_wechat_reader.py:199-215`) 新建独立连接并手写 `mode=ro`，随后证明该独立连接不能 DELETE；它没有检查 `WeChatDbReader._connect_readonly()` 创建的连接是否 `query_only=1`，也没有直接通过 reader 内部连接尝试写入。生产实现确实有 `mode=ro` 和 `PRAGMA query_only=ON` (`db_reader.py:75-81`，附件 DB 同样在 `attachment_resolver.py:35-39`)，但测试不能证明这些实际连接设置一直生效。

### P2-9：模型值域校验已改善，但仍有容器与游标入口可绕开严格类型

- `MessageFilter.from_dict()` 对 `include_keywords/exclude_keywords/categories/file_extensions` 未先要求 list (`models.py:873-892`)；传字符串会按字符拆分，非 iterable 可报原生 TypeError。
- `Cursor.from_dict()` 仍直接 `int()` 转换 (`models.py:353-359`)，`after_cursor` 因而接受字符串数值和 bool；`cursor` 三字段也没有非负约束。
- `ExportRequest.from_dict()` 的 `session_ids` 同样未检查 list，`formats` 列表成员用 `str()` 隐式转换 (`:918-964`)。
- `VALID_EXPORT_FORMATS` 包含 `attachments` (`:771-773`)，但 `FORMATTER_REGISTRY` 没有 `attachments` 且 pipeline 未对该格式作特殊处理；该值会被 schema 接受，执行时再失败。格式集需与实际 pipeline/exporter 能力同源。

### P2-10：StateStore 允许旧任务把游标回退，且原子写临时名限制并行导出

`commit_session_cursor()` 无条件覆盖游标 (`state_store.py:197-218`)，没有检查新游标不小于旧游标；同一 profile/account/session 的重叠任务若较慢的旧批次最后提交，会把游标倒退。固定临时名另见 P2-3。应对会话提交做 single-flight 或 compare-and-set/最大游标规则，并覆盖并发两任务顺序。

## 对指定安全项的逐项结论

| 项目 | 结果 | 证据 |
|---|---|---|
| SQLite `mode=ro` + `query_only` | 实现通过；测试断言不充分 | reader `db_reader.py:75-81`；resolver `:35-39`；测试独立开了另一连接。 |
| XML XXE | DTD/ENTITY 文字声明被拒绝；建议后续补载荷大小/深度限制 | `xml_parser.py:50,96-114`；基于 ElementTree，未发现主动外部网络解析路径。 |
| k 路归并、三元游标严格大于 | 三元组 heap 顺序及 SQL tuple `>` 已实现；“k 路”不具备有界读取 | `db_reader.py:486-517,546-555`；各 shard 预先 `fetchall`。 |
| 群聊真实发送人、role/is_send | 基本符合 | `db_reader.py:441-453,562-601` 依据 `Name2Id`/`real_sender_id`，模型 `:509-516` 强制方向角色；需继续覆盖映射缺失情况。 |
| 附件扫描 symlink/深度/数量 | 部分通过 | 限制文件数/深度且拒绝 msg root/子目录 symlink；未拒绝各媒体 base 自身 symlink，见 P2-1。 |
| 游标失败/取消不推进 | 大体“先输出后提交”，但存在过滤后游标错误与取消竞态 | P1-1、P1-7；`state_store.py:180-221` 自身事务完整。 |
| PII 与 ReDoS | 正则模式固定有界；请求开关未生效，长输入扫描上限顺序错误 | P1-2、P2-6。 |
| CSV/Excel 公式注入 | Excel 所有字符串单元格有防护；CSV 仅 content | `formatters.py:75-84,165-181,269-280`；P1-8。 |
| 附件模板/ADS/设备名/逃逸 | 基本有 containment 与 ADS/设备名检查；拒绝语义及并发路径需收口 | `attachment_archiver.py:59-143`；P2-3、P2-4。 |
| SHA-256 去重 | 状态表唯一键与文件 hash 存在；哈希定义与归档字节不一致 | `state_store.py:43-49,232-278`、`attachment_archiver.py:155-190`；P2-5。 |
| 下游 push | 401/403→`PUSH_AUTH_FAILED`、其他 >=400/非 JSON/网络错误→`PUSH_FAILED`；token 仅保存在内存，`trust_env=False` | `ai_cs_pusher.py:77-90,100-121,168-185`。唯有 `0.0.0.0` HTTP 放行不符合 loopback，见 P1-6。 |

## 测试源码覆盖与偏差

- M2 测试覆盖排序、真实 sender、三元游标和 DTD/ENTITY；但“只读”用例测试的是另一个手工打开的 `mode=ro` 连接，未断言 reader 的实际 SQLite handle 与 `query_only`。
- M3 测试包含 CSV content 公式值、PII processor、模板 traversal/ADS/设备名、单线程取消、push 错误映射及真实 importer 的重复导入。跨项目 round-trip 在测试中直接调用 `AiStyleProcessor(mask_pii=pii)` 后导出 (`test_m3_export_and_aics.py:646-701`)，没有验证 `ExportRequest.mask_pii` 是否驱动 pipeline/pusher，因此漏掉 P1-2。
- pipeline 测试会话只含纯文本 (`:91-97`)，漏掉 AttachmentMeta metadata AttributeError、DAT 真实归档路径、被过滤后 `kept=[]` 的增量批次、尾部非文本游标及取消临界竞态。
- 没有发现本轮测试源代码能证明 DeepSeek 报告的 72/72 实际运行结果；该结果保持为实现者报告，非本审查独立验证。

## 修复与复验顺序

1. 优先修 P1-1/2/3/4/6/7：保护完整导出语义、PII、附件通路、push 地址和取消游标不变量。
2. 修 P1-5/8/9：密钥更新边界、CSV 全字段公式防护、有界 SQLite merge。
3. 收口 P2 路径/reparse、子进程资源、格式器/状态库并发和严格 DTO 值域。
4. 新测试至少针对本报告每个 P1 建立反例，并由 DeepSeek 给运行命令/退出码；Codex 在取得修复版本后再独立静态复审。


# WeChat AI Exporter · 微信聊天与文件专属导出台

把本机微信 4.x 的聊天记录、图片、文件**只读**导出成多种格式，并可以一键推送给本地 AI 客服。
**所有数据都留在你自己的电脑上**：服务只监听 `127.0.0.1`，不联网、不上传、不改源数据库。

---

## 1. 三步开始（技术小白版）

1. **双击 `start_desktop.bat`**
   第一次会自动安装依赖（1–2 分钟），之后会弹出桌面窗口。
2. 左侧点「**数据源与解密**」→ 点右上角「**一键探测环境**」
   能看到你的微信账号和数据库数量，就说明找到数据了。
3. 点「**提取数据库密钥**」→ 再点「**开始增量解密**」
   解密完成后，到「会话筛选与预览」就能看到聊天记录了。

> 如果桌面窗口打不开，用浏览器模式：
> ```
> py -3 -X utf8 -m app.main --web-only
> ```
> 终端会打印 `http://127.0.0.1:<端口>/`，复制到浏览器打开即可（仅本机可访问）。

---

## 2. 四个工作区在做什么

| 工作区 | 作用 |
| --- | --- |
| 1. 数据源与解密 | 自动探测本机微信 4.x 目录、一键提取或粘贴 64 位密钥、增量只读解密数据库 |
| 2. 会话筛选与预览 | 按昵称/备注/私聊/群聊筛选会话，三栏实时预览聊天记录、AI 话术对与附件 |
| 3. 导出与归档 | 导出 AI 客服 JSON / 话术对 JSONL / 语气风格指南 MD / Markdown / CSV / Excel / 附件与语音 WAV |
| 4. AI 客服与游标 | 保存并测试本地 `wechat-ai-cs` 连接、手动直推选中会话、查看与清空增量游标 |

导出产物默认在「导出根目录」下，按会话分文件夹；点「打开导出目录」可直接在资源管理器里看。

---

## 3. 命令行（不开窗口，适合批处理）

```bat
py -3 -X utf8 exporter_cli.py discover
py -3 -X utf8 exporter_cli.py decrypt --source "D:\WeChat\xwechat_files" --output "D:\WeChatExport\decrypted"
py -3 -X utf8 exporter_cli.py sessions --db-dir "D:\WeChatExport\decrypted" --kind friend
py -3 -X utf8 exporter_cli.py export   --db-dir "D:\WeChatExport\decrypted" --out "D:\WeChatExport" --format ai_cs_json --format csv
py -3 -X utf8 exporter_cli.py push     --db-dir "D:\WeChatExport\decrypted" --base-url http://127.0.0.1:8000
```

退出码含义（脚本里可以直接判断）：

| 退出码 | 含义 |
| --- | --- |
| 0 | 全部成功 |
| 1 | 部分失败（有会话报错，其余已完成） |
| 2 | 参数错误 |
| 3 | 数据源不可用，或解密失败 |
| 4 | 用户取消 |
| 5 | 推送到 AI 客服失败 |

---

## 4. 安全边界（为什么可以放心用）

- **只读**：所有 SQLite 都以 `mode=ro` + `PRAGMA query_only=ON` 打开，代码里没有任何 DDL/DML。
- **不覆盖源文件**：解密/导出前会用 `samefile` 判别名，输出绝不允许落进微信数据目录，且一律"先写临时文件 → 校验 → 原子替换"。
- **不许越界**：附件归档做路径穿越、设备名（`CON`、`NUL`…）、UNC、ADS 拦截；「打开目录」只认导出根内已存在的路径。
- **不泄露**：密钥/密码只存本机状态库，界面与日志只显示 `has_xxx` 布尔和掩码；错误信息不会带出绝对路径。
- **不外联**：服务只绑 `127.0.0.1`，每次启动生成一次性 token；推送只在你手动点击时发生，且只允许 loopback 或 HTTPS。
- **不自动发送**：导出台不会替你发消息、不会模拟点击微信、不做任何反检测。

---

## 5. 常见问题

**Q：提示「未发现可用的数据库目录」？**
先在「数据源与解密」里填好解密输出目录，再回来点「查询会话」。

**Q：提取密钥失败？**
确保微信已登录并停留在聊天界面，然后再点一次；杀软拦截 `wx_key.dll` 时会提示，把项目目录加入白名单即可。

**Q：解密很慢？**
默认是增量解密，只会处理有变化的新库；第一次全量会比较久，之后会快很多。

**Q：导出的 Excel 打开有黄色小三角？**
那是公式注入防护（首字符 `= + - @` 前加 `'`），属于正常保护，不是错误。

**Q：会不会把我微信弄坏？**
不会。程序全程只读，且拒绝把任何输出写进微信数据目录。

---

## 6. 开发者：跑测试

```bat
cd /d <path-to-wechat-chat-exporter>
py -3 -X utf8 -m pytest tests -v
```

测试覆盖：原生库/解密（M1）、数据库读取与微信 4.2.1.11 协议解析（M2）、导出/HMAC 脱敏/推送（M3）、API/SSE/CLI（M4）与端到端沙箱边界验证，共 206 条自动化测试。

---

## 7. 目录结构

```
wechat-chat-exporter/
├─ app/
│  ├─ core/native/      # 原生库封装：zstd / go_decrypt / wx_key / loader / pathguard
│  ├─ core/decrypt/     # .dat 图片解密
│  ├─ core/wechat/      # 数据库只读读取、XML/复合 local_type 解析、附件定位与 SILK 解码、数据模型
│  ├─ core/export/      # 状态库、话术清洗与 HMAC 脱敏、多种格式化、附件归档、AI 客服推送、管线
│  ├─ api/routes.py     # FastAPI 路由与 SSE
│  ├─ main.py           # 服务入口（--web-only）
│  └─ desktop.py        # pywebview 桌面壳 + JS 桥
├─ web/                 # 零依赖前端（HTML/CSS/JS）
├─ tests/               # pytest：M1–M4 + 沙箱边界 E2E（206 tests）
├─ native_bin/          # 原生库放置目录（见 native_bin/README.md，仓库不含二进制）
├─ exporter_cli.py      # 命令行
├─ start_desktop.bat    # 双击启动
└─ docs/PROJECT.md      # 接口契约（唯一权威）
```

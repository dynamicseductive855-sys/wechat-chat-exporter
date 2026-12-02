# `native_bin/` 原生库说明

出于开源仓库体积与第三方二进制合规考虑，本仓库仅分发源码，不包含编译后的 `.dll` / `.exe`。

在本地运行解密、密钥提取与语音转码前，请将以下 5 个 Windows x64 原生文件放入本目录（可从开源项目 [EchoTrace](https://github.com/ycccccccy/echotrace) 发布包中获取，或自行编译）：

| 文件名 | 用途 |
| --- | --- |
| `go_decrypt.dll` | 微信 4.x SQLCipher 数据库只读解密 |
| `wx_key.dll` | 本地微信进程内存密钥监听提取 |
| `zstd.dll` | 微信 4.x `message_content` Zstd 压缩正文解压 |
| `silk_v3_decoder.exe` | 微信 SILK 语音解码为 PCM/WAV |
| `mp3lame.dll` | 语音 MP3 编码（可选扩展） |

放置后双击根目录 `start_desktop.bat`，页面右上角显示 **「原生库就绪（5/5）」** 即表示环境完整。

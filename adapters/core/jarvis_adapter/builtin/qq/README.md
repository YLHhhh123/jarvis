# QQ 适配器插件（OneBot v11）

Jarvis 适配器框架的**内置插件**：把 QQ 消息接进来，把回复发回去。

```
QQ
 ↕
NapCat / SnowLuma        OneBot v11 实现，WS **客户端**
 ↕  WebSocket（反向 WS）
本插件                    WS **服务端**，监听 :6221/ws
 ↕  IncomingMessage / OutgoingMessage
Jarvis 框架                Router / Session / Brain / 分段
```

## 文件

| 文件 | 职责 |
|---|---|
| `plugin.toml` | 插件清单：name / version / entry / config_schema |
| `__init__.py` | 包说明。**不导出 adapter**，保证 `convert` 能被单独 import |
| `adapter.py` | `QQAdapter`：起反向 WS、注册事件、`send()` |
| `onebot.py` | OneBot v11 线格式 ↔ 纯文本（纯函数） |
| `convert.py` | 事件 → `IncomingMessage`（本插件唯一独有的语义） |

## 依赖

```bash
pip install -r jarvis_adapter/builtin/qq/requirements.txt   # aiocqhttp
```

框架本身只需要 aiohttp；aiocqhttp（Quart + hypercorn）只为 QQ 插件装。

## 配置

```toml
[adapters.qq]
enabled = true
port = 6221
bind = "0.0.0.0"
path = "/ws"
access_token = "YOUR_ONEBOT_ACCESS_TOKEN"
group_prefix = "/"
```

`access_token` 是**必填**。它由 aiocqhttp 自己校验（认 `Authorization:
Bearer <token>` / `Token <token>`）。不配等于把这个端口对全网开放。

NapCat 侧对应配置：

```json
{ "ws": { "enable": true, "host": "127.0.0.1", "port": 6221,
          "messageFormat": "array" } }
```

`messageFormat` 必须是 `array`。配成 `string` 时本插件不会解析 CQ 码，
而是整串当纯文本（会打一条 WARNING）。

## 分层：插件做了什么、没做什么

**做了**：

- 连 OneBot（反向 WS 服务端）、接受连接、断线由客户端重连
- `message.group` / `message.private` → `IncomingMessage`
- 算三个布尔标记：`is_group` / `mentions_me` / `is_command`
- 群聊去掉指令前缀（`/help` → `help`），私聊保留原文
- 显示名（群名片 > 昵称 > QQ 号）
- 媒体段 → `attachments`（`record`/`image`/`video`/`file`），**只搬元信息不下载**
- `OutgoingMessage` → `send_msg`，`reply_to_id` 非空时带 `reply` 段
- `send_voice()`：把音频塞进 OneBot 的 `record` 段（`base64://`）

**没做**（框架的事）：

- 要不要回（Router）
- session_id（框架统一 `qq:group:<gid>` / `qq:private:<uid>`）
- 调 Jarvis、长回复分段、发送重试
- **语音转文字**（框架的 `MediaProcessor` 调 `/v1/audio/transcriptions`）
- **文字转语音**（框架调 `/v1/audio/speech`，插件只管发）

## 语音

### 收：用户发语音

`record` 段被解析成两样东西：

```
text:        "听这个[语音]"     ← 占位符保留（向后兼容）
attachments: (MediaAttachment(kind="audio", key="ABCDEF.amr",
                             url="http://...", content_type="audio/silk",
                             size=1234, duration_ms=3500),)
```

框架的 `MediaProcessor` 拿 `attachments` 里的字节/URL 去调转写，把
`text` 变成 `"听这个[语音] 用户说的话"`。

**只填元信息，不在这里下载**：插件在事件读循环里下载会被一个慢 CDN 拖住，
那会拖垮整个账号的消息处理。下载属于框架（有超时、大小限制、统一降级）。

### 发：`send_voice()`

框架合成好的音频经 `base64` 编码后塞进 OneBot 的 `record` 段：

```json
{"action": "send_msg",
 "params": {"message_type": "group", "group_id": 20002,
            "message": [{"type": "record", "data": {"file": "base64://UklGR..."}}]}}
```

### ⚠️ 语音格式：不做 SILK 转码

QQ 的原生语音格式是 **SILK v3**，不是 WAV/MP3。要把 Jarvis 合成的 WAV 转成
SILK 需要额外依赖（`pilk` / `silk-python`，后者还要 native 编译）。

**这一版明确不做转码**，WAV 原样交给 NapCat。实测行为：

| NapCat 侧 | 结果 |
|---|---|
| 带 ffmpeg（默认） | 自己转成 SILK，客户端显示正常语音条 |
| 不带 ffmpeg / 转码失败 | 退化成发一个音频文件，用户仍能播放 |

两种情况用户都**收得到东西**，不存在「消息消失」。想强制走文字就配
`voice_reply = "never"`（默认值）。

要做真转码的话，入口在 `adapter.py::send_voice`：把 `audio` 先过一遍
`pilk` 再 base64。**不要**在 `onebot.py` 里加，那是纯格式层，不引依赖。

### 已知限制（语音相关）

1. **SILK 入站转写取决于上游**：`record` 段的 MIME 填的是 `audio/silk`，
   whisper 系模型**不认** SILK，会返回 400 或一段乱码。要么让上游支持
   SILK（多数网关不支持），要么在框架侧加解码（需要 `silk-python`）。
   当前行为：转写失败 → `[语音]（转写失败）`，消息照常处理。

2. **入站 `record` 的字节可能拿不到**：OneBot 的 `record` 段有时只有
   `file_id` 没有 `url`（临时链接过期、或实现没开 `url` 上报）。这时
   `is_fetchable=False`，框架直接标「转写失败」而不发请求。

3. **`base64://` 会让消息体膨胀 33%**：一条 100 KB 的语音变成 ~133 KB 的
   action 报文。NapCat 的 WS 单帧上限通常是几 MB，正常语音（<60 秒）够用；
   超长合成文本（几千字）可能触发上限。`max_reply_chars` 会先切段，
   实际风险很低。

## 已知限制

### 1. `at` 段的显示名是 QQ 号，不是人名

OneBot v11 标准里 `at` 段只有 `qq` 字段。NapCat 会额外塞一个 `name`，
但那是非标准扩展、不同版本行为不一致。本插件**有意忽略** `name`，
统一输出 `@123456`，以保证「同一条消息在不同 OneBot 实现下转出同样的文本」。

代价：模型看到的是号不是人名。要真名只能走 `raw` 自己查群成员列表
（一次额外的 API 往返，高峰期会放大延迟）。`convert.py` 与 `onebot.py`
的模块注释里都写明了这一点。

### 2. `path` 配置不生效

aiocqhttp 硬编码注册 `/ws`、`/ws/event`、`/ws/api`。配成别的路径会打 WARNING
并按 `/ws` 工作。改路径需要在 `server_app` 上额外加路由，不为罕见需求做。

### 3. 类身份不能跨加载路径比较

框架通过合成包 `_JARVIS_plugin_qq` 动态加载 `adapter.py`。如果测试文件里又静态
`import jarvis_adapter.builtin.qq.adapter`，同一个源文件会被导入两次，得到**两个
不同的类对象**。插件代码不能依赖 `issubclass(x, QQAdapter)` 这类跨路径身份判断；
按 `x.name == "qq"` 或 `isinstance(x, AdapterPlugin)` 判断。

### 4. `--` 群聊里只 @ 时不剥前缀

`is_command` 是「整条消息 strip 后以 `group_prefix` 开头」。`@bot /help` 这种
消息的正文是 `@bot /help`，开头是 `@` 不是 `/`，所以不算指令——但它算
`mentions_me`，框架照样会回。这个行为与 v1 一致。

### 5. 不支持 CQ 码字符串、不支持讨论组

`messageFormat: "string"` 时整串当文本；`message_type: "discuss"` 直接丢弃
（讨论组已从 OneBot v11 移除）。

## 测试

```bash
cd adapters/core
.venv/bin/python -m pytest tests/test_qq_plugin.py -v
```

单测全程不占端口（用假 `CQHttp`）。真实起停另有一个脚本：

```bash
cd adapters/core
.venv/bin/python _smoke_qq_plugin.py
```

它会真的起 hypercorn、真做 WS 握手（验 token）、真走一次 `send_msg`
的 action 往返，然后验证 `stop()` 幂等且端口释放。

## 与 v1（`adapters/qq/`）的差异

| | v1 单体 | 本插件 |
|---|---|---|
| 判定「要不要回」 | `dispatcher.decide()` 硬编码 | 框架 Router，插件只交布尔标记 |
| session_id | `session.py` 自己拼 | 框架 `make_session_id()` |
| 调 Jarvis | `JARVIS_client.py` | 框架 `BrainClient` |
| 长回复分段 | `dispatcher.split_reply()` | 框架 `split_text()` |
| 并发控制 | `dispatcher` 的 per-session 锁 | 框架 Pipeline |
| 群聊加发言者前缀 | dispatcher 里拼 | 框架 `format_for_brain()` |
| `at` 显示名 | 优先用 NapCat 的 `name` | 一律 `@qq号`（见限制 1） |
| 发送前剥群前缀 | 是 | 是（同 v1） |
| 心跳看门狗 | server.py 自建 | 无（NapCat 自己重连） |
| 端口被占 | 启动后才发现 | `start()` 里确定性失败 |

v1 保留在 `adapters/qq/` 作为参考实现，新部署请用插件版。

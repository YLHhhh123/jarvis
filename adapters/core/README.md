# jarvis-adapter-core

Jarvis 适配器框架。**接入一个新消息平台 = 写一个插件。**

框架只管三件事：**收消息 → 问 Jarvis → 发回复**。协议细节全归插件。

设计文档：[`../../ADAPTER-FRAMEWORK.md`](../../ADAPTER-FRAMEWORK.md)

---

## 快速开始

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt

# 只列插件
.venv/bin/python -m jarvis_adapter.main --list-plugins

# 校验配置
.venv/bin/python -m jarvis_adapter.main --config config.toml --check-config

# 启动
.venv/bin/python -m jarvis_adapter.main --config config.toml
```

跑测试：

```bash
.venv/bin/pytest -v
```

---

## 写一个插件

最小实现只有一个类：

```python
# plugins/myproto/adapter.py
from jarvis_adapter import AdapterPlugin, IncomingMessage, OutgoingMessage


class MyAdapter(AdapterPlugin):
    name = "myproto"          # ^[a-z][a-z0-9_]*$，会进 session_id 与配置节名
    version = "1.0.0"
    description = "我的协议适配器"

    async def start(self) -> None:
        """起连接。不允许阻塞。长时间跑的东西自己 create_task。"""
        self.ctx.logger.info("listening on %s", self.ctx.config["port"])

    async def stop(self) -> None:
        """收尾。必须幂等——框架给 5 秒预算，可能因超时再调一次。"""

    async def send(self, msg: OutgoingMessage) -> None:
        """发一段回复。失败要抛异常，框架会重试一次。"""
```

收到消息时：

```python
    async def _on_event(self, raw: dict) -> None:
        await self.emit(IncomingMessage(
            platform=self.name,
            channel_id=str(raw["room"]),      # 群聊时是群 id
            user_id=str(raw["from"]),
            text=raw["text"],
            is_group=raw.get("is_group", False),
            mentions_me=raw.get("to_bot", False),
            is_command=raw["text"].startswith("/"),
            user_name=raw.get("nick", ""),
            message_id=str(raw.get("id", "")),
            raw=raw,                          # 原始事件，框架不看
        ))
```

`plugin.toml`：

```toml
name = "myproto"
version = "1.0.0"
description = "我的协议适配器"
entry = "adapter:MyAdapter"

[config_schema]
port = { type = "integer", required = true }
token = { type = "secret", required = true }
bind = { type = "string", default = "0.0.0.0" }
```

配置：

```toml
[adapters.myproto]
enabled = true
port = 9100
token = "abc"
```

**不用改框架任何代码。**

---

## 三种插件来源

| 来源 | 位置 | 用途 |
|---|---|---|
| `builtin` | `jarvis_adapter/builtin/<name>/plugin.toml` | 随框架发布 |
| `entry_point` | `[project.entry-points."Jarvis.adapters"]` | `pip install` 的独立包 |
| `directory` | `core.plugin_dirs` 下的子目录 | 本地开发 / 私有插件 |

优先级：**builtin > entry_point > directory**。同名只保留第一个。

为什么是这个顺序：内置的是「框架的一部分」，不该被随手放的目录顶掉；
entry_point 是「正式安装的」，优先级高于「本地放了个目录」——否则开发机上
一个忘删的 `plugins/qq` 会静默替换掉线上实现，日志里还看不出来。

---

## 配置

优先级 **环境变量 > TOML > 内置默认值**。

```toml
[core.behavior]
group_respond_all = false    # 群聊不看 @ 就回（默认关，开了等于刷屏）
max_reply_chars = 1500       # 单段回复上限，按字符不按字节
max_concurrency = 8          # 并发 Jarvis 调用上限
voice_reply = "never"        # 语音回复策略，见下节

[core.Jarvis]
base_url = "http://127.0.0.1:8787"
timeout_seconds = 180        # 读超时（长任务要 3 分钟）
connect_timeout_seconds = 5  # 连接超时
max_retries = 2              # 只重试 5xx / 网络错误

[core.audio]
stt_enabled = true           # 入站语音转文字
max_audio_bytes = 26214400   # 单条语音上限（25 MiB）
stt_timeout_seconds = 60     # 单次转写超时
stt_language = ""            # 空 = 上游自动识别
tts_timeout_seconds = 90     # 单次合成超时
tts_voice = ""               # 空 = Jarvis / 上游默认音色

[core.logging]
level = "INFO"
file = "logs/adapter.log"

[core]
plugin_dirs = ["plugins"]    # 相对路径按配置文件所在目录解析

[adapters.qq]
enabled = true
access_token = "xxx"
```

环境变量（双下划线走层级，单下划线留在字段名里）：

```bash
export jarvis_adapter__CORE__JARVIS__BASE_URL=http://10.0.0.5:8787
export jarvis_adapter__CORE__BEHAVIOR__GROUP_RESPOND_ALL=1
export jarvis_adapter__ADAPTERS__QQ__ACCESS_TOKEN=xxx
```

**配置文件不存在**不算错误：全默认 + 一条 WARNING，方便直接试跑。

---

## 判断逻辑（框架唯一有 if 的地方）

顺序不能换：

```
空正文 → 跳过 (empty)
自己发的 → 跳过 (bot_self)
私聊 → 回 (private)
群聊 + mentions_me → 回 (被点名)
群聊 + is_command → 回 (指令前缀)
群聊 + group_respond_all → 回 (群全量)
否则 → 跳过 (group_not_mentioned)
```

`mentions_me` / `is_command` 是**布尔标记，不是判断逻辑**。插件负责把
「Telegram 怎么 @ 人」「QQ 群名片长什么样」算成 True/False，Router 因此
平台无关。

---

## 会话隔离

```
私聊：  {platform}:private:{user_id}
群聊：  {platform}:group:{channel_id}
```

群聊共享一份历史（bot 像群成员），私聊彼此隔离（否则是隐私事故）。
群聊时框架自动给正文加 `[显示名(user_id)] ` 前缀，把发言者身份写进文本。

---

## 媒体与语音

### 消息契约

插件把媒体填进 `IncomingMessage.attachments`，`text` 里的占位符**照旧保留**：

```python
IncomingMessage(
    text="[语音]",                                  # 占位符（向后兼容）
    attachments=(MediaAttachment(
        kind="audio",                               # image | audio | video | file
        url="http://...",                           # 或者 data=b"..."
        content_type="audio/silk",
        filename="voice.amr",
        key="file_id",                              # 平台侧 id
        duration_ms=3500,
        size=1234,
    ),),
)
```

不填 `attachments` 的插件行为一字不变（`text` 里还是占位符）。

### 入站：听懂语音

```
收到 msg
  → MediaProcessor.enrich(msg)    语音 → /v1/audio/transcriptions → 文字
  → decide()                      ← 必须在转写之后，否则纯语音会被判空
  → brain.chat()
```

转写结果拼成 `"[语音] 用户说的话"`。**失败绝不中断**：

| 情况 | `text` 里变成 |
|---|---|
| 成功 | `[语音] 转写结果` |
| 上游 4xx/5xx / 空结果 | `[语音]（转写失败）` |
| 音频超过 `max_audio_bytes` | `[语音（过大）]` |
| 超时 | `[语音]（转写失败）` |
| `stt_enabled = false` | 原样（完全不碰网络） |

多段语音按出现顺序**逐个替换**对应的 `[语音]` 占位符；占位符不够就追加到末尾。

### 出站：用语音回复

`voice_reply` 三档：

| 值 | 行为 |
|---|---|
| `never`（默认） | 永远发文字 |
| `always` | 永远发语音（失败降级） |
| `when_input_is_voice` | 用户发语音才回语音 |

判定「用户发了语音」看 `attachments` 里有没有 `audio`，**不看正文里的
`[语音]` 字样**——那会把「正文碰巧写了 [语音]」的文本消息误判。

发送流程：

```
brain.synthesize(text)  →  /v1/audio/speech  →  (音频字节, "audio/wav")
  → plugin.send_voice(msg, audio)
```

**四条降级路径，一条消息都不会丢**：

1. 插件 `supports_voice == False` → 直接发文字（**连 TTS 都不调**）
2. 合成失败 / 超时 / 空音频 → 发文字
3. `send_voice` 抛异常 → 重试一次 → 仍失败发文字
4. （降级发的永远是 `msg.text`，也就是模型本来要说的原话）

长回复分段时，**只有最后一段**用语音——前面几段先说清上下文，最后收尾。

### 写一个支持语音的插件

```python
class MyAdapter(AdapterPlugin):
    @property
    def supports_voice(self) -> bool:
        return True                      # 必须返回 True 才会被调 send_voice

    async def send_voice(self, msg: OutgoingMessage, audio: bytes) -> None:
        await self._upload_audio(msg.channel_id, audio)   # 插件负责上传
```

基类的 `send_voice` 默认实现是**降级成文字**，所以不覆盖 `supports_voice`
的插件永远不会收到音频——不会出现「声明不支持却抛 NotImplementedError」。

---

## 分段

`split_text(text, limit)` 三级策略：

1. 按句末标点切（`。！？.!?\n`）
2. 单句超长 → 按逗号切（`，,、；;：:`）
3. 仍超长 → 按**字符**硬切（不按字节，绝不会切坏 UTF-8）

保证：`"".join(parts) == text`，每段 `len <= limit`。

---

## 目录

```
jarvis_adapter/
├── __init__.py     公开 API
├── message.py      IncomingMessage / OutgoingMessage / MediaAttachment
├── plugin.py       AdapterPlugin 基类（含 supports_voice / send_voice）
├── context.py      PluginContext
├── router.py       要不要回 + 分段 + voice_reply 策略
├── session.py      session_id + 喂给大脑的文本
├── media.py        MediaProcessor（语音转文字）
├── brain.py        Jarvis HTTP 客户端（chat / transcribe / synthesize）
├── pipeline.py     消息处理管线（转写→判断→调用→分段→发送/合成语音）
├── manager.py      插件发现/加载/生命周期
├── config.py       配置加载与校验
├── errors.py       异常类型
├── main.py         CLI 入口
└── builtin/        内置插件
```

`manager` 与 `pipeline` 刻意分开：管理器只管「插件存在、配置合法、起来了」，
管线只管「一条消息进来之后发生什么」。两边都能独立测。

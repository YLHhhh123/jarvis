# 语音助手集成

把 Jarvis 当成语音助手的**后端**：App 发来一段录音，拿回一段语音。

Jarvis 在这一层只说 **OpenAI 协议**，所以任何已经支持 OpenAI 的语音客户端
（自研 App、开源前端、curl 脚本）都能直接连，不用改协议。

---

## 一、架构

```
┌──────────────┐   ① 录音 WAV/MP3     ┌────────────────────────────────┐
│  语音 App     │ ───────────────────▶ │  Jarvis :8787                   │
│  （客户端）    │                      │                                │
│              │                      │  /v1/audio/transcriptions      │
│              │ ◀─── ② 文本 ──────── │   └ STT 上游（whisper 等）      │
│              │                      │                                │
│              │   ③ 文本对话         │  /v1/chat/completions          │
│              │ ───────────────────▶ │   └ 决策部 → LLM 上游           │
│              │ ◀─── ④ 回复文本 ──── │       （带记忆、人格、工具）     │
│              │                      │                                │
│              │   ⑤ 要语音回复       │  /v1/audio/speech              │
│              │ ───────────────────▶ │   └ TTS 上游（sambert 等）      │
│              │ ◀─── ⑥ 音频字节 ──── │                                │
└──────────────┘                      └────────────────────────────────┘
```

**为什么分三步而不是一个「语音对话」端点**

1. 三个动作的**上游可能完全不同**：STT 走 whisper（OpenAI 兼容渠道）、
   TTS 走阿里云语音桥、对话走另一个模型。合成一个端点等于把三家的
   参数硬绑在一起。
2. 客户端可以在三步之间插入自己的逻辑（显示中间文本、改写、打断）。
3. 每一步都能单独替换/降级：TTS 挂了照样能看文字回复。

**Jarvis 不做的事**：不做 VAD（静音检测）、不做流式音频、不做打断。
那些是客户端的职责 —— 服务端做这些需要长连接和音频编解码，收益不抵复杂度。

---

## 二、配置

语音的配置分两处，**不要搞混**：

| 在哪 | 配什么 | 为什么在这 |
|---|---|---|
| **Jarvis** `jarvis.toml` 的 `[audio.stt]` / `[audio.tts]` | 上游地址、模型名、凭据、默认语言/音色 | 只有 Jarvis 调上游 |
| **适配器** `config.toml` 的 `[core.audio]` | 是否转写入站语音、体积/超时上限 | 只有适配器处理入站附件 |

直接对接语音 App（不经适配器）时，**只需要配 Jarvis 这一侧**。

### 2.1 Jarvis 侧（必配）

```toml
# 语音识别（入站）
[audio.stt]
base_url = "http://127.0.0.1:3000/v1"   # 可只到 /v1，也可给完整 /v1/audio/transcriptions
api_key  = ""                            # 留空则读 JARVIS_AUDIO_STT_KEY
model    = "whisper-1"
language = "zh"                          # 省略 = 交给上游自动识别

# 语音合成（出站）
[audio.tts]
base_url = "http://127.0.0.1:3000/v1"
api_key  = ""                            # 留空则读 JARVIS_AUDIO_TTS_KEY
model    = "sambert-zhide-v1"
voice    = "zhide"                       # 请求没给 voice 时用这个
```

**多后端 STT（新写法）** —— 按顺序降级，第一个成功的胜出：

```toml
[audio.stt]
backends = ["local", "openai"]

[audio.stt.local]
command = "/usr/local/bin/whisper-cli"
model   = "/models/ggml-large-v3.bin"
timeout_seconds = 120

[audio.stt.openai]
model = "paraformer-v2"                  # 其余继承 [audio.stt] 扁平字段
```

**这条新写法对 `/v1/audio/transcriptions` 目前不生效**：
`openai_compat::build_audio_provider` 构造的是 `AudioClient`（单 openai 后端），
`SttRouter` 只挂在 `Orchestrator` 上供 `handle_turn_with_media` 使用，
而 HTTP 层没有音频入口。见第 7.2 节。

`[audio]` 整节缺省是合法的 —— 那是「纯文本部署」，语音端点会返回
`400 audio_not_configured` 并说明缺什么。

**两个方向各自独立**：只配 STT（只听）或只配 TTS（只说）都能工作。
TTS 目前只有单后端（四个扁平字段），没有 `backends`。

**凭据的三套写法**（优先级从高到低）：

```bash
JARVIS_AUDIO_STT_KEY=sk-xxx          # 专用变量，最简
JARVIS_AUDIO__STT__API_KEY=sk-xxx    # 语音专用前缀（带层级）
JARVIS__AUDIO__STT__API_KEY=sk-xxx   # 通用前缀（四个下划线连着，不好看但能用）
```

TTS 同理（`JARVIS_AUDIO_TTS_KEY` / `JARVIS_AUDIO__TTS__API_KEY`）。
数组字段也能用环境变量：`JARVIS_AUDIO__STT__BACKENDS=local,openai`。
嵌套字段也能覆盖：`JARVIS_AUDIO__STT__LOCAL__COMMAND=/usr/bin/whisper-cli`。

### 2.2 `[server.api_keys]`（对外开放时必配）

```toml
[server.api_keys]
keys = ["sk-jarvis-phone", "sk-jarvis-web"]
```

空表 = **不鉴权**。仅建议内网直连。绑 `0.0.0.0` 又不配 key，
等于把模型额度交给整个局域网（启动时会打 WARNING）。

多个 key 的意义：每个 key 在会话命名空间里是独立前缀（`k<8位哈希>:`），
所以不同设备的对话历史天然隔离。

### 2.3 适配器侧（只有走消息平台时才需要）

```toml
[core.behavior]
voice_reply = "when_input_is_voice"    # never（默认）| always | when_input_is_voice

[core.audio]
stt_enabled = true                     # 入站语音是否转写
max_audio_bytes = 26214400             # 25MB，与 Jarvis 的 body 上限一致
stt_timeout_seconds = 60
stt_language = ""                      # 空 = 用 Jarvis 配置里的 default_language
tts_timeout_seconds = 90
tts_voice = ""                         # 空 = 用 Jarvis 配置里的默认音色
```

`voice_reply` 判定「用户发了语音」看的是 `IncomingMessage.has_voice`
（结构化 `audio` 附件），**不是**正文里的 `[语音]` 字样 ——
后者会把「正文里碰巧写了 [语音]」的文本消息误判成语音输入。

---

## 三、接口

四个端点，全部 OpenAI 协议形状。鉴权：`Authorization: Bearer <key>`。

### 3.1 `GET /v1/models`

```json
{
  "object": "list",
  "data": [
    {"id": "sensenova-6.8-flash-lite", "object": "model", "created": 1700000000, "owned_by": "jarvis"},
    {"id": "whisper-1",               "object": "model", "created": 1700000000, "owned_by": "jarvis"},
    {"id": "sambert-zhide-v1",        "object": "model", "created": 1700000000, "owned_by": "jarvis"}
  ]
}
```

**语音模型只在真的配了的时候出现**。客户端会拿这个列表决定要不要开语音按钮 ——
列一个调不通的模型只会让它每次都失败一次。

`created` 是固定常量 `1700000000`（不是 `now()`）：同一个部署每次查都返回一样的值，
客户端做缓存不会莫名其妙失效。

### 3.2 `POST /v1/audio/transcriptions`

`multipart/form-data`。**body 上限 25MB**。

| 字段 | 必填 | 说明 |
|---|---|---|
| `file` | ✅ | 音频字节。文件名参与上游 multipart（部分上游按扩展名判容器） |
| `language` | | ISO-639-1（`zh` / `en`）。省略则用配置里的 `language`，再没有就上游自动识别 |
| `response_format` | | `json`（默认）/ `text`。`verbose_json` / `srt` / `vtt` **静默降级成 json** |
| `model` / `prompt` / 其他 | | 读掉丢弃（不读掉会让 multipart 解析器错位） |

响应：

```json
{"text": "今天天气怎么样"}
```

`response_format = "text"` 时返回 `text/plain; charset=utf-8` 的裸文本。

**为什么 `verbose_json` 静默降级而不是报错**：它需要词级时间戳（上游不一定给），
`srt` / `vtt` 是字幕格式（要自己排版）。静默降级比报错好 ——
客户端拿到的仍是合法响应，只是少了细节。

**音频不解码、不重采样**，原样转发给上游。格式支持取决于上游模型。

### 3.3 `POST /v1/audio/speech`

JSON 入参，**二进制出参**。

```json
{"model": "sambert-zhide-v1", "input": "今天天气不错", "voice": "zhide"}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `input` | ✅ | 要合成的文字。纯空白会被拒（`invalid_input`） |
| `voice` | | 音色。省略则用配置里的 `voice`；两者都空则交给上游默认 |
| `model` | | 忽略（Jarvis 用自己的 `tts_model`）。留着是为了兼容客户端习惯 |
| `speed` / `response_format` | | 忽略（当前不透传给上游） |

响应：`Content-Type` 由上游给（`audio/wav` / `audio/mpeg` / …），
body 是音频字节。**直接当二进制写文件**，不要当 JSON 解 ——
WAV 的 `RIFF` 头会让 `json.loads` 报一个与真实原因无关的错。

### 3.4 `POST /v1/chat/completions`

标准 OpenAI chat completion。语音助手相关的字段：

| 字段 | 作用 |
|---|---|
| `messages` | 至少一条。取**最后一条** `role=user` 当本轮输入 |
| `messages[].role = "system" / "developer"` | **拼进人格**，不是拼进 user_text |
| `audio` | **内联音频**（base64）。见 [3.5](#35-直接带音频一次请求走完语音对话) |
| `messages[].content[]` 里的 `input_audio` | 同上，OpenAI 习惯的写法 |
| `user` | 会话隔离键（见下） |
| `metadata.session_id` | 会话隔离键，**优先级高于 `user`** |
| `stream` | `true` → SSE（**伪流式**，见第六节） |
| `model` / `temperature` / `max_tokens` / `tools` | 忽略（用 Jarvis 自己的配置） |

**会话 id 推导**（与 AstrBot 一致）：

```
metadata.session_id  →  user  →  空（则 "openai-{key_id}"）
最终： "{key_id}:{上面那个}" 或 "openai-{key_id}"
```

**顶层的 `session_id` 字段不参与**，即使传了也不认。

响应带一个私有扩展字段（客户端可忽略，排查很有用）：

```json
"jarvis": {"executed": false, "elapsed_ms": 1234, "session_id": "kee1fb122:my-sess"}
```

请求里带了音频时，`jarvis` 里多一个 `transcription`：

```json
"jarvis": {
  "executed": false,
  "elapsed_ms": 1234,
  "session_id": "kee1fb122:my-sess",
  "transcription": {
    "backend": "local",
    "duration_ms": 3500,
    "original_had_audio": true,
    "failed": 0
  }
}
```

**没音频时这个键根本不存在**（不是 `null`）：客户端可以靠
`"transcription" in jarvis` 判断这一轮是不是语音轮次。

### 3.5 直接带音频：一次请求走完语音对话

**这是本文档最短的语音路径**：不用先调 `/v1/audio/transcriptions`，
音频直接塞进 chat 请求，一次往返拿到回复。

#### 写法一：顶层 `audio` 字段（推荐）

```json
{
  "messages": [{"role": "user", "content": "这段话是什么意思"}],
  "audio": {
    "data": "<base64 编码的音频字节>",
    "format": "wav",
    "language": "zh"
  }
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `audio.data` | ✅ | base64。**允许带** `data:audio/wav;base64,` 前缀（浏览器 `FileReader` 默认形状），也允许省略尾部 `=` |
| `audio.format` | | `wav` / `mp3` / `m4a` / `mp4` / `ogg` / `oga` / `opus` / `flac` / `webm` / `amr` / `aac` / `silk` / `pcm` / `raw`。缺省 `wav` |
| `audio.language` | | ISO-639-1 提示。省略则用 `[audio.stt]` 里的 `language` |

#### 写法二：`content` 数组里的 `input_audio`（OpenAI 习惯）

```json
{
  "messages": [
    {
      "role": "user",
      "content": [
        {"type": "text", "text": "这段话是什么意思"},
        {"type": "input_audio", "input_audio": {"data": "<base64>", "format": "wav"}}
      ]
    }
  ]
}
```

两种写法可以同时用（在同一条消息里既写文字又给顶层 `audio`），
音频按顺序转写后与文字拼接：**文字在前、语音在后**。

#### 为什么是 base64 而不是 multipart

`/v1/chat/completions` 是 **JSON 端点**。改成 multipart 等于让所有现存
OpenAI 客户端（官方 SDK、AstrBot、各家语音助手）全部失效 ——
它们只会 `JSON.stringify` 一个对象再 POST。base64 让音频能塞进标准 JSON，
代价是体积 +33%：25MB 音频 → 约 33MB 请求体。所以这个端点的 body
上限是 `CHAT_BODY_LIMIT`（≈34MB），比纯文本时的 2MB 宽得多。

#### 转写失败怎么办（重要）

| 情况 | 行为 |
|---|---|
| 转写失败，但有文字 | **降级成纯文本**，200，`jarvis.transcription.failed ≥ 1` |
| 转写失败，且只有音频 | 400，`code = "audio_unusable"` |
| 没配任何 STT，但带了音频 | 400，`code = "audio_not_configured"` |
| `audio.data` 不是合法 base64 | 400，`code = "invalid_audio_data"`，报错里带字段名 |
| `format` 不认识 | 400，`code = "invalid_audio_format"`，报错里列出支持的格式 |
| 音频超过 25MB | 400，`code = "audio_too_large"`，报错里给出实际字节数与上限 |

**为什么「有文字就降级」**：用户「打字 + 语音」混合输入是真实场景
（边说话边补一句术语、或在嘈杂环境里补打一句）。语音链路挂了不该让
整条消息丢掉 —— 用户至少敲了字，那部分必须被处理。
`failed` 字段让上层知道「有一段没转出来」，而不是以为一切正常。

#### 错误码速查

| `error.code` | HTTP | 含义 |
|---|---|---|
| `audio_not_configured` | 400 | 带音频但没配 `[audio.stt]` |
| `invalid_audio_data` | 400 | base64 解不开 / 解出来是空 |
| `invalid_audio_format` | 400 | `format` 不在白名单 |
| `audio_too_large` | 400 | 解码后超过 25MB |
| `audio_unusable` | 400 | 转写全失败且没有可用文字 |
| `invalid_messages` | 400 | `messages` 为空 / 最后一条 user 的 content 为空（且没音频） |

### 3.6 `DELETE /v1/session/{session_id}`

```json
{"ok": true, "cleared": 7}
```

`session_id` 要带 `key_id` 前缀（就是响应里 `jarvis.session_id` 那一串）。
不存在的会话返回 `cleared: 0`，不是 404。

**注意**：`{session_id}` 会进 URL 路径。所以会话 id 里不要放 `/`、空格、`?`。

---

## 四、客户端调用示例

### 4.0 两种路径的选择（先看这个）

语音进对话有**两条路**，选错会白跑一个来回：

```text
两步法（3.2 + 3.4）
  录音 ──multipart──▶ /v1/audio/transcriptions ──▶ "文本"
                                                      │
                                          自己拼进 messages
                                                      ▼
                          /v1/chat/completions（纯 JSON 文本）
  ─────────────────────────────────────────────────────────
  优点：任何 OpenAI 客户端都能用；转写结果可以自己缓存 / 改写 / 显示
  缺点：两次往返；音频要传两遍（一次给转写、一次是你自己重放的信令）

一步法（3.5）
  录音 ──base64 进 JSON──▶ /v1/chat/completions ──▶ 回复
  ─────────────────────────────────────────────────────────
  优点：一次往返；会话历史里记的是转写文本（与打字完全等价）
  缺点：需要客户端会 base64 编码；不能在中途读到转写文本
```

**什么时候必须用两步法**：客户端要在发对话之前**显示识别结果让用户确认**，
或者要把转写文本同时写进别的地方（日志、搜索框、字幕）。

**什么时候用一步法**：纯语音助手（说完就等回复），或者根本没有独立的
转写 UI。这也是 `/v1/audio/transcriptions` 依然保留的原因 —— 两者不是替代关系。

### 4.1 curl（最短验证路径）

```bash
BASE=http://127.0.0.1:8787
KEY=sk-jarvis-phone

# 0. 看有哪些模型（确认语音配好了）
curl -s -H "Authorization: Bearer $KEY" $BASE/v1/models | jq -r '.data[].id'

# 1. 转写
curl -s -X POST $BASE/v1/audio/transcriptions \
     -H "Authorization: Bearer $KEY" \
     -F "file=@recording.wav" -F "language=zh" | jq -r .text

# 2. 对话（把上一步的文本塞进去）
TEXT=$(curl -s -X POST $BASE/v1/audio/transcriptions \
       -H "Authorization: Bearer $KEY" -F "file=@recording.wav" | jq -r .text)

curl -s -X POST $BASE/v1/chat/completions \
     -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
     -d "{\"messages\":[{\"role\":\"user\",\"content\":$(jq -Rn --arg t "$TEXT" '$t')}],\"user\":\"phone-1\"}" \
     | jq -r '.choices[0].message.content'

# 3. 合成语音（二进制直接落盘）
curl -s -X POST $BASE/v1/audio/speech \
     -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
     -d '{"model":"sambert-zhide-v1","input":"今天天气不错","voice":"zhide"}' \
     -o reply.wav

file reply.wav     # → RIFF (little-endian) data, WAVE audio
```

#### 一步法（音频直接进 chat）

`base64` 一行就够，然后拼进 JSON。注意 `jq` 的 `-Rs`（原始串读入）
比在 shell 里手动转义可靠 —— WAV 的字节里什么都有。

```bash
BASE=http://127.0.0.1:8787
KEY=sk-jarvis-phone

# recording.wav → base64 字符串（不带换行）
B64=$(base64 -w0 recording.wav)

# 拼请求体。用 jq 生成，避免手写转义
jq -n --arg b "$B64" '{
  messages: [{role: "user", content: "这段话是什么意思"}],
  audio: {data: $b, format: "wav", language: "zh"}
}' > body.json

curl -s -X POST $BASE/v1/chat/completions \
     -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
     --data-binary @body.json \
     | jq '{reply: .choices[0].message.content, stt: .jarvis.transcription}'
```

输出（实测）：

```json
{
  "reply": "我听到你说的了，这是语音回复。",
  "stt": {
    "backend": "local",
    "duration_ms": 3,
    "original_had_audio": true,
    "failed": 0
  }
}
```

**纯语音（不写任何文字）**也是合法的，把 `content` 换成音频分片即可：

```bash
jq -n --arg b "$B64" '{
  messages: [{role: "user", content: [
    {type: "input_audio", input_audio: {data: $b, format: "wav"}}
  ]}]
}' > body.json
```

**Windows PowerShell 注意**：`curl.exe` 在 PowerShell 里对双引号的处理和 bash 不同，
`-d '{"a":"b"}'` 里的内层引号会被吃掉。稳妥做法是写进文件再用 `--data-binary "@body.json"`：

```powershell
Set-Content -Path body.json -Value '{"input":"你好","voice":"zhide"}' -Encoding utf8 -NoNewline
curl.exe -s -X POST http://127.0.0.1:8787/v1/audio/speech `
  -H "Content-Type: application/json" --data-binary "@body.json" -o out.wav
```

带音频时同理，而且**必须**走文件：base64 串动辄几十万字符，
放在命令行参数里会撞上 Windows 的 32K 命令行上限。

```powershell
$b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes("recording.wav"))
$body = @{ messages = @(@{ role = "user"; content = "这段话是什么意思" });
           audio = @{ data = $b64; format = "wav"; language = "zh" } } | ConvertTo-Json -Depth 6
[IO.File]::WriteAllText("body.json", $body, [Text.UTF8Encoding]::new($false))
curl.exe -s -X POST http://127.0.0.1:8787/v1/chat/completions `
  -H "Content-Type: application/json" --data-binary "@body.json"
```

### 4.2 Python（完整语音往返）

```python
"""一句话语音往返：录音 → 转写 → 对话 → 合成。

依赖：pip install aiohttp
用法：python voice_roundtrip.py recording.wav
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import aiohttp

BASE = "http://127.0.0.1:8787"
KEY = "sk-jarvis-phone"
HEADERS = {"Authorization": f"Bearer {KEY}"}


async def transcribe(session: aiohttp.ClientSession, audio: Path) -> str:
    form = aiohttp.FormData()
    form.add_field("file", audio.read_bytes(), filename=audio.name,
                   content_type="audio/wav")
    form.add_field("language", "zh")
    async with session.post(f"{BASE}/v1/audio/transcriptions", data=form) as r:
        r.raise_for_status()
        return (await r.json())["text"]


async def chat(session: aiohttp.ClientSession, text: str, user: str) -> str:
    body = {"messages": [{"role": "user", "content": text}], "user": user}
    async with session.post(f"{BASE}/v1/chat/completions", json=body) as r:
        r.raise_for_status()
        data = await r.json()
        return data["choices"][0]["message"]["content"]


async def speak(session: aiohttp.ClientSession, text: str) -> tuple[bytes, str]:
    body = {"model": "sambert-zhide-v1", "input": text, "voice": "zhide"}
    async with session.post(f"{BASE}/v1/audio/speech", json=body) as r:
        r.raise_for_status()
        return await r.read(), r.headers.get("Content-Type", "audio/wav")


async def main(audio_path: str) -> None:
    async with aiohttp.ClientSession(headers=HEADERS) as s:
        said = await transcribe(s, Path(audio_path))
        print(f"[你] {said}")

        reply = await chat(s, said, user="phone-1")
        print(f"[Jarvis] {reply}")

        audio, ctype = await speak(s, reply)
        ext = {"audio/wav": "wav", "audio/mpeg": "mp3", "audio/ogg": "ogg"}.get(ctype, "bin")
        out = Path(f"reply.{ext}")
        out.write_bytes(audio)
        print(f"[语音] {out} ({len(audio)} 字节, {ctype})")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "recording.wav"))
```

**两个易踩点**：

1. `form.add_field("file", bytes, filename=..., content_type=...)` ——
   **必须给 `filename`**。不给的话 aiohttp 会把它当成普通字段，
   上游收到的是一个没有文件名的 part，多数实现会 400。
2. **TTS 响应是二进制**：用 `await r.read()`，不要 `await r.json()`。

### 4.3 JavaScript（浏览器 / Node）

```javascript
const BASE = "http://127.0.0.1:8787";
const KEY = "sk-jarvis-phone";
const H = { Authorization: `Bearer ${KEY}` };

// 浏览器里直接用 MediaRecorder 录的 webm/opus 也能传（上游认不认看模型）
async function transcribe(blob, filename = "speech.webm") {
  const fd = new FormData();
  fd.append("file", blob, filename);
  fd.append("language", "zh");
  const r = await fetch(`${BASE}/v1/audio/transcriptions`, {
    method: "POST", headers: H, body: fd,
  });
  if (!r.ok) throw new Error(`STT ${r.status}: ${await r.text()}`);
  return (await r.json()).text;
}

async function chat(text, user = "web-1") {
  const r = await fetch(`${BASE}/v1/chat/completions`, {
    method: "POST",
    headers: { ...H, "Content-Type": "application/json" },
    body: JSON.stringify({ messages: [{ role: "user", content: text }], user }),
  });
  if (!r.ok) throw new Error(`CHAT ${r.status}: ${await r.text()}`);
  const data = await r.json();
  return data.choices[0].message.content;
}

async function speak(text, voice = "zhide") {
  const r = await fetch(`${BASE}/v1/audio/speech`, {
    method: "POST",
    headers: { ...H, "Content-Type": "application/json" },
    body: JSON.stringify({ model: "sambert-zhide-v1", input: text, voice }),
  });
  if (!r.ok) throw new Error(`TTS ${r.status}: ${await r.text()}`);
  return await r.blob();            // 二进制，不要 .json()
}

// 完整往返：录音 → 转写 → 对话 → 播放
export async function voiceTurn(blob) {
  const said = await transcribe(blob);
  const reply = await chat(said);
  const audio = await speak(reply);
  const url = URL.createObjectURL(audio);
  new Audio(url).play();
  return { said, reply, url };
}
```

**浏览器跨域**：Jarvis 的 CORS 是 `allow_origin(Any)` + `allow_methods(Any)`
+ `allow_headers(Any)`，所以直接从网页调不会撞 CORS。

**流式渲染**（伪流式，见第六节）：

```javascript
const r = await fetch(`${BASE}/v1/chat/completions`, {
  method: "POST",
  headers: { ...H, "Content-Type": "application/json" },
  body: JSON.stringify({ messages: [{ role: "user", content: text }], stream: true }),
});
const reader = r.body.getReader();
const dec = new TextDecoder();
let buf = "";
while (true) {
  const { done, value } = await reader.read();
  if (done) break;
  buf += dec.decode(value, { stream: true });
  const lines = buf.split("\n");
  buf = lines.pop();                       // 最后一行可能不完整
  for (const line of lines) {
    if (!line.startsWith("data: ")) continue;
    const payload = line.slice(6);
    if (payload === "[DONE]") return;
    const chunk = JSON.parse(payload);
    process.stdout.write(chunk.choices[0].delta?.content ?? "");
  }
}
```

---

### 5.4 一步法的时间轴（音频直接进 chat）

```
App                          Jarvis                       上游
 │                             │                           │
 │ POST /v1/chat/completions   │                           │
 │  { messages, audio: {...} } │                           │
 ├────────────────────────────▶│                           │
 │                             │ auth → key_id             │
 │                             │ 解析 content + audio       │
 │                             │ 校验 format / base64 / 体积 │
 │                             │ orch.resolve_turn_input   │
 │                             │  ├ 有 STT 路由 → 逐个转写   │
 │                             │  │   POST {stt}/audio/transcriptions
 │                             │  │   ├────────────────────▶│
 │                             │  │   ◀── {"text":"..."} ──┤
 │                             │  └ 无路由 → 400 audio_not_configured
 │                             │ 文本 = 用户文字 + "\n" + 转写文本
 │                             │                           │
 │                             │ 后续与纯文本完全一致：       │
 │                             │ 历史 → 召回 → 提示词 → LLM  │
 │                             │ POST {llm.base_url}/chat/completions
 │                             ├──────────────────────────▶│
 │                             │ ◀── decision JSON ────────┤
 │                             │ 推一轮历史（记转写文本）    │
 │ ◀── choices + jarvis.        │                           │
 │      transcription ─────────┤                           │
```

**三个必须记住的不变量**：

1. **历史里存转写文本，不存 `[语音]` 占位符**。所以下一轮模型能接上话，
   反思器也能理解；语音轮次与打字轮次在会话数据里完全等价。
2. **文字在前、语音在后**。用户边打字边补一句语音时，打的是主句。
3. **转写失败但有文字 → 降级继续**，`jarvis.transcription.failed ≥ 1` 留痕。

---

## 五、时序图

### 5.1 完整一轮（客户端驱动）

```
App                          Jarvis                       上游
 │                             │                           │
 │ ① POST /v1/audio/transcriptions (multipart, ≤25MB)     │
 ├────────────────────────────▶│                           │
 │                             │ 校验 auth → has_stt?       │
 │                             │ multipart 解析 file/language
 │                             │ POST {stt.base_url}/audio/transcriptions
 │                             ├──────────────────────────▶│
 │                             │ ◀──── {"text": "..."} ─────┤
 │ ◀──── {"text":"..."} ───────┤                           │
 │                             │                           │
 │ ② POST /v1/chat/completions │                           │
 ├────────────────────────────▶│                           │
 │                             │ auth → key_id             │
 │                             │ session = derive(user/metadata)
 │                             │ get_or_create → 锁住会话   │
 │                             │ 记忆召回（top_k，半衰期衰减）│
 │                             │ 拼提示词（人格+记忆+历史）  │
 │                             │ POST {llm.base_url}/chat/completions
 │                             ├──────────────────────────▶│
 │                             │ ◀── decision JSON ────────┤
 │                             │ needs_execution?          │
 │                             │  ├ 否 → reply = direct_reply
 │                             │  └ 是 → 下发执行部（见 5.2）│
 │                             │ 推一轮历史 → 解锁          │
 │ ◀── choices[0].message ─────┤                           │
 │                             │                           │
 │ ③ POST /v1/audio/speech     │                           │
 ├────────────────────────────▶│                           │
 │                             │ auth → has_tts?           │
 │                             │ POST {tts.base_url}/audio/speech
 │                             ├──────────────────────────▶│
 │                             │ ◀──── WAV/MP3 bytes ──────┤
 │ ◀──── audio/wav + 字节 ─────┤                           │
```

### 5.2 需要执行时（决策部 ↔ 执行部）

```
Jarvis 决策部                                       执行部子进程
     │                                                  │
     │ Frame::Task { task_id, objective=用户原话逐字, ... }│
     ├─────────────────────────────────────────────────▶│
     │ ◀──────────── Frame::Ack { accepted: true } ──────┤
     │ ◀──────────── Frame::Stage { 阶段1 } ─────────────┤
     │ ◀──────────── Frame::Output { 片段 }  ────────────┤
     │ ◀──────────── Frame::Stage { 阶段2 } ─────────────┤
     │ ◀──────────── Frame::Done { 结果, 耗时 } ──────────┤
     │                                                  │
   推历史，返回 reply                                     │
```

**关键不变量**：`objective` 逐字等于用户原话，**任何一层都不改**
（工具调用路径、降级路径都不改）。原因见 `ARCHITECTURE.md` 2.3。

### 5.3 伪流式的时间轴

```
客户端                     Jarvis                       上游
  │ POST stream:true         │                           │
  ├─────────────────────────▶│                           │
  │                          │ 完整跑一轮（这里最慢）      │
  │                          ├──────────────────────────▶│
  │                          │ ◀──── 完整 reply ─────────┤
  │                          │                           │
  │                          │ 按字符切块（已有全部内容）  │
  │ ◀── data: {delta:"你好"} ─┤  ← t=0（首字节 = 整轮耗时）│
  │ ◀── data: {delta:"呀"} ───┤  ← t=12ms                │
  │ ◀── data: {delta:"，"} ───┤  ← t=24ms                │
  │ ◀── data: {delta:{}} ─────┤  ← finish_reason: stop   │
  │ ◀── data: [DONE] ─────────┤                           │
```

**首字节延迟等于完整一轮的耗时**。这是当前实现的硬限制（见第六节）。

---

## 六、常见问题

### 6.1 音频格式

**Jarvis 不解码、不重采样**，字节原样转发给上游。所以：

| 上游 | 通常吃什么 |
|---|---|
| OpenAI `whisper-1` | `flac` `m4a` `mp3` `mp4` `mpeg` `mpga` `oga` `ogg` `wav` `webm`（≤25MB） |
| 阿里云 paraformer | `wav`（16k 单声道）、`mp3`、`m4a` 等，具体看渠道 |
| 自建 faster-whisper | 通常 ffmpeg 能解的都能吃 |

**建议客户端统一转成 16kHz 单声道 WAV**：兼容性最好，体积也可控
（1 分钟约 1.9MB）。

**文件名要带正确扩展名**：部分上游按 `filename` 的扩展名判容器，
不看 `Content-Type`。`file.bin` 这种名字在某些渠道上会 400。

**`audio/silk`（QQ 语音）**：多数上游不认。适配器把附件原样上传，
转写失败会降级成 `[语音]（转写失败）`。要支持得在客户端先转码。

### 6.2 延迟

分解一轮的耗时（实测参考值，非线性）：

| 阶段 | 典型耗时 | 主要影响因素 |
|---|---|---|
| STT | 0.5 – 3s | 音频长度、上游排队、模型大小 |
| 记忆召回 | 10 – 100ms | 记忆条数、是否走向量 |
| LLM | 1 – 30s | 模型、prompt 长度、是否触发工具 |
| 执行（如需要） | 秒 – 分钟 | 命令本身 |
| TTS | 0.5 – 3s | 文本长度、上游排队 |

**优化手段按收益排序**：

1. **调小 `[memory] top_k`**（默认 8）。prompt 短一点，LLM 快一截。
   代价是召回率下降。
2. **缩短 `max_tokens`**。语音助手不需要 4096 token 的回答。
3. **STT / TTS 换更快的上游或更小的模型**。
4. **关掉语音回复**（`voice_reply = "never"`），省掉整个 TTS 阶段。
5. **客户端做 VAD**：别把静音也传上来。

**并发**：

- Jarvis 侧：同一 `session_id` 的请求**串行**（锁），不同 session 并行。
  所以同一个用户连续说话时，第二句会等第一句跑完。
- 适配器侧：`[core.behavior] max_concurrency`（默认 8）是**排队**不是拒绝。
- 上游侧：`[llm] timeout_seconds`（默认 120）/ `[audio]` 语音默认 180s。
  **没有总时长上限**（`aiohttp` 那边刻意不用 `total=`）——
  一个 3 分钟的工具调用不会被误杀。

**TTS 长文本**：一次请求的文本越长，上游越慢，而且有失败风险。
客户端可以在句号处切分，逐句合成再拼接（Jarvis 不做这一步）。

### 6.3 为什么首字节那么慢

因为 `stream: true` 是**伪流式**：Jarvis 先跑完完整一轮拿到完整回复，
再按字符切块逐帧发出。

```
首字节延迟 = 完整一轮的耗时（LLM 全部输出完）
后续帧间隔 = 12ms
```

`Orchestrator::handle_turn` 是整体返回的，内部没有 token 级回调。
要真流式，得从 `LlmClient` 一路把增量透出来（现在是一次性 `resp.json()`），
还要处理「流到一半决定要执行工具」。当前没做。

**客户端该怎么用**：伪流式对「等首字动画」类 UI 有价值（不会看着空屏），
但对「边听边说」的语音场景价值有限 —— 反正要等完整文本才能合成。

### 6.4 并发上限与 429

Jarvis **自己不做限流**。429 只会来自上游。

`[llm] max_retries`（默认 2）会重试 429 与 5xx，退避 0.5s / 1s。
4xx 里除 429 都不重试（参数错了重试一百次也还是错）。

适配器的 `[core.jarvis] max_retries` 是**另一层**（对 Jarvis 的重试），
同样只重试 5xx 与网络错误。两层别搞混。

### 6.5 音频上传 >25MB 被拒

```
{"error":{"code":"bad_request","message":"读取 file 字段失败: Error parsing `multipart/form-data` request",...}}
```

25MB 是 `DefaultBodyLimit` 挂在语音路由组上的硬限制（`AUDIO_BODY_LIMIT`）。
超了在 multipart 解析阶段就断，所以错误信息是「解析失败」而不是「太大」。

25MB ≈ 16kHz 单声道 WAV 约 13 分钟。更长的音频请客户端切段。

**这个限制刻意不挂到整个 Router**：`/v1/chat` 只接受几百字节 JSON，
放开到 25MB 等于给它开后门。

### 6.6 未配置语音时返回什么

```
POST /v1/audio/transcriptions
→ 400 {"error":{"code":"audio_not_configured",
        "message":"未配置语音识别（STT）：请先在 jarvis.toml 里补上 [audio.stt]（base_url + model）",...}}

POST /v1/audio/speech
→ 400 {"error":{"code":"audio_not_configured",
        "message":"未配置语音合成（TTS）：请先在 jarvis.toml 里补上 [audio.tts]（base_url + model）",...}}
```

**这是正常状态**（纯文本部署），不是故障。handler 明确说明缺什么，
不是 500。

### 6.7 上游 500 怎么办

```
→ 502 {"error":{"code":"upstream_error","message":"上游转写失败 HTTP 500: do_request_failed",...}}
```

Jarvis 把上游的失败翻译成 `502 upstream_error`，并在 message 里带上游原文。
排查顺序：

1. 直接打上游端点，确认它自己活着；
2. 看 `jarvis.toml` 的 `[audio.stt] base_url` 是否指对（带不带 `/v1` 都行）；
3. 看模型名是否在上游真实存在（写错要到调用时才报）。

### 6.8 会话串了 / 记忆混乱

检查两处：

1. **`user` 或 `metadata.session_id` 是否稳定**。每次请求换一个值 =
   每次都开新会话，表现是「它不记得刚才说过什么」。
2. **`key_id` 是否被多个设备共用**。同一个 key 的会话命名空间是共享的。
   多设备要隔离就给每个设备一个 key。

`jarvis.session_id` 字段是排查入口 —— 它就是实际用的那个 id。

### 6.9 适配器语音不工作

按顺序查：

1. `[core.audio] stt_enabled` 是不是 `true`（默认就是 true）；
2. 插件的 `IncomingMessage` 有没有填 `attachments=[MediaAttachment(kind="audio", ...)]`
   —— 只有 `text="[语音]"` 是不够的，那只是个占位符；
3. 看日志里 `语音能力: voice_reply=... stt=True max_audio=...` 那行；
4. TTS 方向：插件有没有实现 `send_voice` + `supports_voice`。
   **当前只有 QQ 插件实现了**，其他四个平台会降级成文字（框架默认行为）。

### 6.10 为什么音频用 base64 而不是 URL 引用

常见的替代方案是「先上传拿到一个 `audio_url`，chat 请求里引用它」。
Jarvis 没这么做，三个原因：

1. **没有可持久化的文件存储**。Jarvis 是单进程内核心，会话状态都在内存里
   （重启即丢）。要支持 URL 引用就得先落盘或上对象存储，还要处理
   过期清理、鉴权、路径穿越 —— 那是一整套新子系统。
2. **两次请求反而更慢**。音频本来就在客户端内存里，多传一次到 Jarvis
   只是多一个网络往返和一个失败点。
3. **base64 的代价可算**。25MB 音频 → 33MB 请求体，本地内网一次传完，
   比「上传 + 轮询 + 引用」的复杂度低得多。

**什么时候该用 URL**：跨机房、音频很大（比如 1 小时会议录音）、
或者多个会话要复用同一段音频。这些场景请先用
`/v1/audio/transcriptions` 拿到文本，再走纯文本 chat。

### 6.11 音频转写为什么慢 / 能不能并发

一轮里有多段音频时，Jarvis **串行**转写。原因不是性能，是**可诊断性**：
串行时「第几段失败」有稳定顺序，日志能对上；并发时两段同时挂，
你只能看到两条交织的 WARN。

真要更快：客户端自己并发调用 `/v1/audio/transcriptions`（它无状态、
无会话），把结果拼成一句再发 chat。一步法的便利与转写端点的吞吐
分别属于两条路，按需选。

---

## 七、实现状态与差异记录

写这份文档时按**设计契约**写；以下是实测核对的结果。

### 7.1 已落地且实测通过

| 能力 | 证据 |
|---|---|
| `/v1/models` 按配置动态列语音模型 | 配了 STT+TTS 时返回 3 个模型；只配 chat 时返回 1 个 |
| `/v1/audio/transcriptions` multipart 转写 | 真上传 WAV → `{"text":"..."}`；`response_format=text` 返回裸文本 |
| `/v1/audio/speech` 二进制合成 | 返回 `200 audio/wav`，8044 字节合法 RIFF |
| 鉴权（Bearer / ApiKey / X-API-Key / 裸 key） | 四种写法均通过；错 key 返回 401 `invalid_api_key` |
| 会话推导（`metadata.session_id` > `user` > 默认） | `kee1fb122:my-sess` / `openai-kee1fb122` |
| 顶层 `session_id` 被忽略 | 传了 `top-level-ignored`，实际用的是 `my-sess` |
| 伪流式 SSE 帧序列 | `chat.completion.chunk` × N + 空 delta（`finish_reason:stop`）+ `[DONE]` |
| 多轮会话累积 + 清空 | 两轮后 `DELETE` 返回 `cleared: 2` |
| 未配置语音的 400 + 明确提示 | `audio_not_configured` |
| 25MB body 上限 | 28MB 上传在 multipart 解析阶段被拒 |
| 空文件 / 非 multipart 的 400 | `上传的音频为空` / `请求必须是 multipart/form-data` |
| **一步法：`audio` 字段直接进 chat** | 真发 3244 字节 WAV → 200，`jarvis.transcription.backend=local`、`failed=0` |
| **一步法：`content[].input_audio`** | 同上，两种写法结果一致 |
| **纯语音（content 里只有音频分片）** | 200，转写文本单独构成这一轮输入 |
| **`data:` 前缀的 base64** | `data:audio/wav;base64,...` 与裸 base64 都能解 |
| **非法 base64 → 400** | `invalid_audio_data`，报错含字段名 `audio.data` |
| **不认的 format → 400** | `invalid_audio_format`，报错列出 14 种支持的格式 |
| **>25MB 音频 → 400** | 33.3MB 请求体进得来（`CHAT_BODY_LIMIT`），解码后 26214401 字节被拒，`audio_too_large` |
| **转写失败 + 有文字 → 降级 200** | `jarvis.transcription.failed=1`，回复按文字正常产出 |
| **转写失败 + 无文字 → 400** | `audio_unusable`，`语音转写未产出可用文本（1 段音频全部失败或为空）` |
| **没配 STT + 有音频 → 400** | `audio_not_configured`，提示配 `[audio.stt]` |
| **没配 STT + 纯文本 → 正常** | 200，行为与改造前完全一致；`/v1/models` 只列 chat 模型 |
| **纯文本不带 `jarvis.transcription`** | `jarvis` 里只有 3 个键，没有 `transcription`（不是 null） |
| 适配器入站转写（`MediaProcessor`） | `[语音] 转写结果` 拼回 text；失败降级 `[语音]（转写失败）` |
| 适配器出站合成（`Pipeline._send_voice_with_fallback`） | 四条降级路径，绝不丢消息 |

### 7.2 与设计契约的差异 / 限制

| 项 | 设计契约 | 实际 | 影响 |
|---|---|---|---|
| **真流式** | — | 伪流式（整轮完成后切块） | 首字节 = 整轮耗时。已在 4.1、5.3、6.3 明确写出 |
| **`speed` / `response_format`（TTS）** | OpenAI 支持 | 忽略，不透传 | 语速调整要改上游默认 |
| **`verbose_json` / `srt` / `vtt`（STT）** | OpenAI 支持 | 静默降级成 `json` | 客户端拿不到时间戳 |
| **`prompt`（STT）** | OpenAI 支持 | HTTP 层不透传（`BrainAudio::transcribe` 固定传 `None`） | 专有名词提示用不了 |
| **`model` 字段（TTS）** | 客户端指定 | 忽略，用配置里的 `tts_model` | 一个部署只能用一个 TTS 模型 |
| **适配器 `send_voice`** | 五平台通用 | **只有 QQ 实现**，其他降级成文字 | 想在 Telegram/Discord 发语音要补插件 |
| **`error` 的 `param` 字段** | 规范要求 | 恒为 `null` | 客户端做字段级错误提示时会退化 |
| **`usage`** | token 计数 | 恒为 0（拿不到） | 按 token 计费的客户端会算错 |
| **`[audio.tts]` 多后端** | 与 STT 对称 | 只有四个扁平字段 | 一个部署只能配一个 TTS 上游 |
| **`[memory] top_k`** | 召回条数 | `assemble.rs` 用 `RecallConfig::default()` | 改配置不影响召回 |

### 7.2.1 已修复的历史差异（2026-12-04）

这几条曾列在上面那张表里，现在**已经从「差异」变成「已落地」**：

| 原差异 | 现状 | 怎么验证的 |
|---|---|---|
| `[audio.stt]` 多后端在 HTTP 端点上用不到 | `/v1/audio/transcriptions` 改走 `SttRouter`，本地后端与降级链在转写端点上同样生效 | 配 `backends = ["local"]`，真打 multipart → `{"text":"..."}`，日志 `转写完成（多后端路由） backend=local` |
| `ChatRequest` 没有 `audio` 字段 | 顶层 `audio` + `messages[].content[].input_audio` 两种写法都支持 | 真起服务，两种写法各打一次，`jarvis.transcription.backend=local`、`failed=0` |
| `run_turn` 只调纯文本入口 | 音频非空时改调 `handle_turn_in_session_with_media`（会话语义与纯文本完全一致） | LLM 请求体里能看到转写文本排在用户打字之后，第二轮历史里也带着它 |
| 大脑侧转写能力没有 HTTP 出口 | 现在有：`POST /v1/chat/completions` + `audio` | 见 3.5 与 5.4 |

**依然存在的限制**（不属于本次范围）：

- `/v1/chat/completions` 的**流式响应不带 `jarvis.transcription`** ——
  SSE 帧只发 `choices[].delta`，私有字段在流式模式下没有地方放。
  需要转写信息就用非流式请求。
- `prompt`（whisper 的上下文提示）依然不透传：`BrainAudio::transcribe` 与
  转写端点都固定传 `None`。理由是 Jarvis 没有可靠的上下文来源，
  编一个反而干扰识别。
- 一次请求里的多段音频是**串行**转写（不是并发）。多段场景罕见，
  串行让「哪一段失败」的日志顺序稳定。

### 7.4 `local` 后端的行为（如果直接调库）

`LocalSttBackend` 的执行方式：音频先落成一个**临时文件**，把 `args` 模板里的
`{input}`（临时文件路径）/ `{model}` / `{language}` 替换后 spawn `command`，
**从 stdout 取文本**。

- `args` 留空 → 用 whisper.cpp 的常用组合 `-m {model} -f {input} -nt`
- 临时文件在 `TempAudio` 的 `Drop` 里清理（进程崩溃时会留在
  `std::env::temp_dir()`）
- `timeout_seconds = 0` 会被抬到 1（不是「不超时」）
- 后端 `is_available() == false`（`command` 为空）时**直接跳过不算失败**，
  不刷日志 —— 这是「配置层面就知道用不了」与「试了但挂了」的区别
- 全后端失败时返回**最后一个**错误（最近一次失败通常最有诊断价值：
  前一个可能是「本地没装」，最后一个是「上游 500」——后者才是要修的）
- 不重试同一个后端、不合并多后端结果、不缓存

### 7.3 上游实测记录（2026-12-03）

`api.example.com:3000`（newapi）的 `/v1/audio/transcriptions` 与 `/v1/audio/speech`
**均返回 500 `do_request_failed`**，根因是该渠道指向的
`ali-voice-bridge:6210` 未运行（直连被拒）。

因此 `jarvis-brain` 的 `audio` 层按「上游可替换」设计：所有地址都来自配置，
不在代码里写死任何一家。bridge 恢复后只需改配置。

本文档的所有示例用本地桩上游验证过，不依赖真实语音服务。
桩在 `adapters/core/deploy/mock-upstream.py`：

```bash
python adapters/core/deploy/mock-upstream.py --port 18401
# → mock upstream on http://127.0.0.1:18401

# 把 jarvis.toml 里 [llm]/[embedding]/[audio.*] 的 base_url 都指向它
#   base_url = "http://127.0.0.1:18401/v1"
jarvis serve --bind 127.0.0.1:8787 --config jarvis.toml --data-dir ./data
```

它提供四个端点：`/v1/chat/completions`（固定 decision JSON）、
`/v1/audio/transcriptions`（解析 multipart 里有没有 `file`，有就回固定文本）、
`/v1/audio/speech`（回一段真 WAV：8kHz 单声道 0.5s 静音）、`/v1/models`。
用它可以在没有真实语音服务的情况下把整条链路跑通。

# 语音转文字（STT）配置与运维

本文覆盖 `[audio.stt]` 的三种形态、环境变量、降级链行为，以及 `jarvis doctor`
能看到什么。TTS 部分见 `jarvis.toml.example`，本次未改动。

---

## 1. 三种配置形态

### 形态一：只走 OpenAI 兼容 HTTP（老写法，完全兼容）

```toml
[audio.stt]
base_url = "http://api.example.com:3000/v1"
api_key  = ""                 # 留空读 JARVIS_AUDIO_STT_KEY
model    = "paraformer-v2"    # 用 GET /v1/models 查实际有哪些
language = "zh"
```

不写 `backends`、不写任何嵌套节时，扁平字段就等价于「一个 openai 后端」。
改造前的部署与全部现有测试都是这个形态，行为一字未改。

### 形态二：只走本地 CLI（不需要任何 HTTP 上游）

```toml
[audio.stt]
backends = ["local"]

[audio.stt.local]
command = "/usr/local/bin/whisper-cli"
model   = "/models/ggml-large-v3.bin"
timeout_seconds = 120
args = ["-m", "{model}", "-f", "{input}", "-nt", "-otxt"]
```

此时 `base_url` 允许为空 —— 本地后端不用 HTTP，逼用户填一个假端点是纯粹的形式主义。

**不绑定 whisper.cpp**：只要求「可执行文件 + 参数模板，转写文本打到 stdout」。
`faster-whisper` 的 CLI、自己写的 python 脚本、任何 wrapper 都能当后端。

模板占位符：

| 占位符 | 替换成 |
|---|---|
| `{input}` | 临时音频文件路径（扩展名继承原始文件名） |
| `{model}` | `[audio.stt.local].model`（模板用了它却没配 → 启动即报配置错） |
| `{language}` | 请求里的语言；没有则 `auto` |

`args` 不写时的默认值 = whisper.cpp 的常用组合 `["-m", "{model}", "-f", "{input}", "-nt"]`。
`-nt` 是刻意加的：whisper.cpp 默认输出带 `[00:00:00.000 --> …]` 时间戳，
直接拼进对话会把一堆方括号念给用户。

### 形态三：本地优先，HTTP 兜底（推荐）

```toml
[audio.stt]
backends = ["local", "openai"]

[audio.stt.openai]
base_url = "http://api.example.com:3000/v1"
model    = "paraformer-v2"

[audio.stt.local]
command = "/usr/local/bin/whisper-cli"
model   = "/models/ggml-large-v3.bin"
```

`[audio.stt.openai]` 的字段都可以留空，留空就继承 `[audio.stt]` 的扁平字段。
这样「只换模型名」时不必把 `base_url` 抄一遍 —— 抄错端点的概率远高于漏抄。

---

## 2. 推导规则（不写 backends 时）

| 配置情况 | 生效后端链 |
|---|---|
| `backends` 非空 | 照它来，但只保留**配置完整**的项（写了 `local` 却没 `command` 等于没写） |
| 只有 `[audio.stt.local]` | `["local"]` |
| `[audio.stt.local]` + `[audio.stt.openai]` | `["local", "openai"]`（本地优先） |
| 两个嵌套节都没写（老写法） | `["openai"]`，由扁平字段决定 |
| 嵌套节都在但都不完整 | 空 → STT 关闭 |
| 认不出的名字（`mock` / 拼错） | 丢弃（不让不存在的后端占位，否则日志会出现「mock 失败」这种无从解释的行） |

---

## 3. 降级链行为

```
local（is_available=false） ──跳过（debug，不刷 warn）──▶ openai ✅
local（跑起来但退出码非 0） ──warn!──▶ openai ✅            ← 降级接手成功
local（失败）──▶ openai（503）                             ← 全失败，报 openai 的 503
```

三条规则：

1. **`is_available()==false` 直接跳过，不算失败**。本地二进制不在是静态可知的，
   为它打 `warn!` 会把日志刷满，还误导运维去查一个本来就没打算用的后端。
2. **运行期失败记 `warn!`，带后端名 + 错误 + 是否可重试**。
3. **全失败返回最后一个错误**。前一个可能是「本地没装」，最后一个是「上游 500」——
   后者才是要修的那一个。

实测日志（`examples/voice_fallback_demo.rs`，`RUST_LOG=jarvis_brain=debug`）：

```
DEBUG 启动本地 STT 进程 command=cmd args=["/C", "exit 7"] bytes=144
DEBUG 已清理临时音频 path=...\Temp\jarvis-stt-7216....wav
 WARN 语音后端失败，尝试下一个 backend=local error=本地语音命令失败（cmd）: 退出码 7，stderr:  retryable=false
DEBUG 发送 STT 请求 endpoint=http://127.0.0.1:10863/v1/audio/transcriptions model=paraformer-v2 ...
 WARN 语音后端降级成功 backend=openai skipped_or_failed=1
★ 降级接手成功: text="这是 openai 后端转出来的字" backend="openai"
```

---

## 4. 环境变量

```text
JARVIS_AUDIO__STT__BACKENDS=local,openai
JARVIS_AUDIO__STT__BASE_URL=http://api.example.com:3000/v1
JARVIS_AUDIO__STT__MODEL=paraformer-v2
JARVIS_AUDIO__STT__LOCAL__COMMAND=/usr/local/bin/whisper-cli
JARVIS_AUDIO__STT__LOCAL__MODEL=/models/ggml-large-v3.bin
JARVIS_AUDIO__STT__LOCAL__TIMEOUT_SECONDS=120
JARVIS_AUDIO__STT__OPENAI__MODEL=paraformer-v2
JARVIS_AUDIO_STT_KEY=sk-...            # 专用凭据，优先级最高
```

通用前缀 `JARVIS__AUDIO__STT__*` 同样有效（老部署的写法），专用前缀后应用、冲突时赢。

---

## 5. `jarvis doctor` 能看到什么

```text
[OK]   语音识别(STT): 后端链 local(/usr/local/bin/whisper-cli) → openai(paraformer-v2 @ http://api.example.com:3000/v1)
[WARN] STT 本地后端: 找不到可执行文件 "/usr/local/bin/whisper-cli"（该后端会被跳过，降级到下一个）
[OK]   STT 模型探测: paraformer-v2 在上游模型列表中
```

模型探测是**唯一联网**的检查项，三态输出：

- `在上游模型列表中` → OK
- `上游没有 X；可用: a, b, c` → WARN（这才是要改的那种）
- `无法查询上游模型列表（原因）` → WARN，但文案明确说「这不代表配置有错」

把它与静态 `checks()` 分开，是因为一次断网不该变成一屏暗示配置错误的红字。

---

## 6. 资源与清理

- 临时音频写在系统临时目录（`jarvis-stt-<uuid>.<ext>`），**成功、失败、超时三条路径
  都会删除**（`Drop` 守卫，不是手动删 —— 多一个 `?` 就漏文件，而漏掉的是用户语音）。
- 单音频上限 25 MiB（与 OpenAI 一致，绝大多数网关也抄了这个值）。
- 超时：`timeout_seconds`（默认 120）。超时后 `kill_on_drop` 保证孙进程一起结束，
  不留孤儿 whisper 吃 CPU。
- 并发：一段一轮串行转写；多段轮次之间也是串行（同一用户的两句话顺序有意义）。

---

## 7. 已知限制

1. **HTTP 后端的识别语言不回报**：`/audio/transcriptions` 的响应体只有 `text`，
   `SttResponse.language` 因此填的是「请求里给的语言」或配置默认值，不是模型识别的。
2. **不做结果合并**：多后端是「谁成功用谁」，不是投票或拼接 —— 短句上拼接会制造幻觉。
3. **不缓存**：同一句话重说一遍会重新转写。缓存会让「重说一遍」拿到旧结果。
4. **本地后端不探测模型文件**：只检查可执行文件在不在；`model` 路径写错要到第一次
   转写才由 CLI 的 stderr 暴露（会以 `LocalFailed` 带上截断后的 stderr）。
5. **`backends` 里的 `mock` 会被丢弃**：`MockSttBackend` 只供测试使用，写进配置无效。
6. **TTS 未多后端化**：本次只改了 STT；`AudioClient::speak` 仍是单 HTTP 后端。

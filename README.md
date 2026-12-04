# Nexus

**一个「决策部 / 执行部」分离的智能体内核，加一层消息平台适配器。**

决策部负责想清楚要干什么，执行部负责真的去干，适配器负责把 QQ / Telegram /
Discord / 企业微信的对话接进来。三个部分可以跑在一个进程组里，也可以拆开部署。

---

## 一、这是什么

一句话：**你自己的常驻 AI 助手，带记忆、带人格、能执行命令、能接消息平台。**

```
┌──────────────────────────────────────────────────────────────────────┐
│  消息平台                                                             │
│  QQ          Telegram      Discord      企业微信      微信 iLink      │
└───┬─────────────┬─────────────┬──────────────┬──────────────┬────────┘
    │ OneBot v11  │ Bot API     │ Gateway WS   │ 回调 HTTP     │ 长轮询
    ▼             ▼             ▼              ▼              ▼
┌──────────────────────────────────────────────────────────────────────┐
│  适配器进程（Python）  nexus-adapter                                  │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │ 插件层    qq / telegram / discord / wecom / ilink              │  │
│  │   ↓ IncomingMessage          ↑ OutgoingMessage                 │  │
│  │ 框架层    Router → Session → BrainClient → 分段 → 语音         │  │
│  └────────────────────────────────────────────────────────────────┘  │
└───────────────────────────────┬──────────────────────────────────────┘
                                │ HTTP  POST /v1/chat
                                ▼
┌──────────────────────────────────────────────────────────────────────┐
│  Nexus 内核（Rust，单二进制）                                         │
│  ┌───────────────────────────┐   ┌────────────────────────────────┐  │
│  │ 决策部 brain              │   │ 执行部 exec                    │  │
│  │  LLM 调用 / 人格 / 记忆   │◀─▶│  沙箱 / 子进程 / 工具调度      │  │
│  │  会话 / 反思 / 编排       │JSON│  阶段汇报 / 流式输出           │  │
│  │                           │Line│                                │  │
│  │  记忆库 SQLite + 向量索引  │s   │  命令白名单 / 超时 / 并发       │  │
│  │  人格库（只读核心+演化层） │stdi│                                │  │
│  └───────────────────────────┘o  └────────────────────────────────┘  │
│                                                                      │
│  HTTP: /v1/chat  /v1/health  /v1/session/{id}                        │
│        /v1/chat/completions  /v1/models  /v1/audio/*（OpenAI 兼容）   │
└──────────────────────────────────────────────────────────────────────┘
```

三个进程/三层，各自能单独重启：

| 部分 | 语言 | 产物 | 端口 |
|---|---|---|---|
| Nexus 内核 | Rust | 单文件二进制（musl 静态） | 8787（HTTP） |
| 适配器 | Python 3.11+ | venv + 插件包 | 6221 / 8890 / 8891（按平台） |
| 消息平台客户端 | 各自 | NapCat / SnowLuma 等 | 由平台决定 |

---

## 二、能做什么

**对话与记忆**

- 多轮会话，按 `session_id` 隔离；同一会话串行、不同会话并行
- 长期记忆：SQLite 存正文 + 向量索引算相似度，按半衰期做时效衰减
- 记忆工具：模型可以主动 `search_memory` / `remember`
- 人格两层：**只读核心**（导入后 sha256 校验，改不动）+ **受限演化层**
  （最多 12 条特质，总量权重上限 0.8，永远压不过核心）
- 可选的「人格反思」：积累若干轮后自我调整演化层（默认关闭，要显式开）

**执行**

- 真跑命令：`run_command` 工具 + 独立执行部子进程
- 沙箱：工作目录、单任务超时（默认 1800s）、并发上限、命令白名单
- 阶段汇报：执行部逐阶段回传，上层能看到「跑到哪一步了」
- 抓网页：`fetch_url`

**接入**

- 五个内置平台插件，装插件就接入新平台
- 群聊策略：@ 才回 / 全量回 / 逐群覆盖 / 黑白名单 / 循环保护（防 bot 对喷）
- 长回复自动分段（按句末标点 → 逗号 → 字符三级切，保证不丢字）

**接口**

- 私有契约 `POST /v1/chat`（给自家适配器）
- **OpenAI 兼容**：`/v1/chat/completions`、`/v1/models`、`/v1/audio/transcriptions`、
  `/v1/audio/speech` —— 任何 OpenAI 客户端都能直接连
- 语音：STT 入站转写 + TTS 出站合成（详见 `VOICE-ASSISTANT.md`）

---

## 三、快速开始

前提：一台 Linux（x86_64），一个 OpenAI 兼容的上游（newapi / one-api / vLLM / 官方 API）。

### 3.0 先看一眼发布产物状态（重要）

`dist/` 里的二进制是**早期构建**（`2026-12-04 04:47`），它只有
`exec / brain / run / wired / doctor / chat` 六条子命令，**没有 `serve`、没有 `persona`、
没有 OpenAI 兼容层和语音**。

```
$ ./dist/nexus-linux-musl-x86_64 --help
Commands:
  exec  brain  run  wired  doctor  chat  help        ← 没有 serve
$ ./dist/nexus-linux-musl-x86_64 serve
error: unrecognized subcommand 'serve'
```

原因是 `crates/nexus/src/server_mode.rs` 与 `openai_compat.rs`（6:28 之后）比它新。
**要接适配器 / 用语音 / 用 OpenAI 兼容接口，必须从源码重新构建。**

`deploy/nexus.service` 与 `dist/install.sh` 里的 `ExecStart` 也都写的是 `run`
（run 模式只跑 stdio 执行部，不开 HTTP）—— 装完要改成 `serve`，见 3.3。

### 3.1 从源码构建（推荐）

```bash
# 需要 Rust 1.75+
git clone <repo> && cd nexus
./scripts/build-linux.sh --musl          # → dist/nexus-linux-musl-x86_64
```

没有 Rust 环境时用容器（跨平台章节有完整说明）：

```bash
docker run --rm -v "$PWD":/src -w /src \
  messense/rust-musl-cross:x86_64-musl \
  cargo build --release --target x86_64-unknown-linux-musl
cp target/x86_64-unknown-linux-musl/release/nexus dist/nexus-linux-musl-x86_64
```

### 3.2 三条命令跑起来

```bash
# 1. 装内核（解包后进目录跑）
tar xzf nexus-linux-x86_64.tar.gz && cd nexus-*/
sudo ./install.sh

# 2. 填两个 key（其他都能用默认值）
sudo sed -i 's|^base_url = .*|base_url = "http://127.0.0.1:3000/v1"|' /etc/nexus/nexus.toml
sudo sh -c 'printf "NEXUS_LLM_KEY=sk-your-key\nNEXUS_EMBED_KEY=sk-your-key\n" > /etc/nexus/nexus.env'
sudo chmod 600 /etc/nexus/nexus.env

# 3. 自检（不启动服务，只验配置、数据层、协议、执行器）
sudo -u nexus /usr/local/bin/nexus doctor --config /etc/nexus/nexus.toml --data-dir /var/lib/nexus
```

`doctor` 期望全部 `[OK]`。`[WARN]` 里「api_key 未配置」属正常，配完就消失。

### 3.3 把服务切成 HTTP 模式并启动

`nexus run` 不开 HTTP。适配器要的是 `nexus serve`。用 systemd drop-in 改，不动原 unit：

```bash
sudo mkdir -p /etc/systemd/system/nexus.service.d
sudo tee /etc/systemd/system/nexus.service.d/serve.conf >/dev/null <<'EOF'
[Service]
ExecStart=
ExecStart=/usr/local/bin/nexus serve --config /etc/nexus/nexus.toml --data-dir /var/lib/nexus --bind 127.0.0.1:8787 --cwd /var/lib/nexus
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now nexus
sudo journalctl -u nexus -f
```

（`ExecStart=` 空行是必须的：systemd 的 drop-in 是**追加**语义，
不清空会变成两条 ExecStart。）

看到 `Nexus HTTP 服务` 就通了。试一下：

```bash
curl -s http://127.0.0.1:8787/v1/health
# {"ok":true,"version":"0.1.0","model":"...","persona":"none"}

curl -s -X POST http://127.0.0.1:8787/v1/chat \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"test:private:1","text":"你好","user_id":"1","platform":"test"}'
# {"reply":"...","executed":false,"task_id":null,"elapsed_ms":1234}
```

`--bind` 默认 `127.0.0.1:8787`（仅本机）。要让别的机器连，改 `0.0.0.0:8787`，
并且**先配 `[server.api_keys]`** —— 不配等于任何来源都能用你的模型额度（启动时会打 WARNING）。

### 3.4 接一个消息平台

```bash
cd adapters/core/deploy
sudo ./install.sh --platform telegram

# 改一行 token
sudo sed -i 's|^bot_token = .*|bot_token = "123456789:AAH..."|' /etc/nexus-adapter/config.toml

# 校验 → 启动
sudo -u nexus env PYTHONPATH=/opt/nexus-adapter/app \
     /opt/nexus-adapter/venv/bin/python -m nexus_adapter.main \
     --config /etc/nexus-adapter/config.toml --check-config
sudo systemctl enable --now nexus-adapter
```

详细步骤见 [`adapters/core/deploy/README.md`](adapters/core/deploy/README.md)。

### 3.5 不用装：Docker

仓库**当前没有**官方 Dockerfile —— 内核是静态二进制，容器化只需三行：

```dockerfile
FROM debian:bookworm-slim
COPY nexus /usr/local/bin/nexus
COPY nexus.toml /etc/nexus/nexus.toml
VOLUME /var/lib/nexus
EXPOSE 8787
ENTRYPOINT ["nexus", "serve", "--config", "/etc/nexus/nexus.toml", "--data-dir", "/var/lib/nexus", "--bind", "0.0.0.0:8787"]
```

用 `nexus-linux-musl-x86_64`（静态链接，`debian:slim` / `alpine` 都能跑）。
**不要**用 glibc 版 —— 见下面「关键坑」第 1 条。

---

## 四、目录结构

```
nexus/
├── crates/                      内核（Rust workspace）
│   ├── nexus-proto/             协议帧：JSON Lines over stdio
│   ├── nexus-core/              存储 / 向量 / 人格模型（纯逻辑，无 I/O 循环）
│   ├── nexus-cvec/              向量运算（Rust + C 双实现，逐位一致）
│   ├── nexus-brain/             ★ 决策部：LLM / 记忆 / 人格 / 工具 / 会话 / 反思
│   ├── nexus-exec/              执行部：沙箱 / 子进程 / 工具调度
│   └── nexus/                   CLI + HTTP 服务
├── adapters/core/               适配器框架（Python）
│   ├── nexus_adapter/           框架：插件管理 / 路由 / 会话 / 管线 / 媒体
│   │   └── builtin/             五个内置插件：qq wecom telegram discord ilink
│   ├── tests/                   923 测试（11,048 行）
│   ├── scripts/                 三个端到端验证脚本
│   └── deploy/                  ★ 适配器部署包（install.sh + unit + 配置样例 + 本地桩上游）
├── deploy/                      内核部署文件（nexus.service + 人格模板）
├── scripts/                     构建与验证脚本
├── dist/                        发布产物
├── nexus.toml.example           内核配置样例
├── README.md                    本文件
├── ARCHITECTURE.md              架构总览与设计取舍
├── VOICE-ASSISTANT.md           语音助手集成
├── CROSS-PLATFORM.md            跨平台评估
├── LINUX-VERIFY.md              Linux 验证报告
├── ADAPTER-FRAMEWORK.md         适配器框架设计
├── ADAPTERS-RESEARCH.md         各平台调研
├── ILINK-RESEARCH.md            iLink 研究
└── DEPLOY-QQ.md                 QQ 部署（单体版旧文档）
```

**内核 vs 适配器，一句话分清**：

- `crates/` 里是**内核**：决策、记忆、人格、执行。编译成一个二进制。
- `adapters/core/` 里是**适配器**：收发消息、判断要不要回。Python，独立进程。
- 两者之间**只有 HTTP**（`/v1/chat`），没有共享内存、没有数据库直连。

---

## 五、配置

### 5.1 两份配置，各管一个进程

| 文件 | 属主 | 管什么 |
|---|---|---|
| `/etc/nexus/nexus.toml` | 内核 | 上游模型、embedding、记忆/人格路径、执行部、语音上游 |
| `/etc/nexus/nexus.env` | 内核 | 凭据（`NEXUS_LLM_KEY` / `NEXUS_EMBED_KEY` / `NEXUS_AUDIO_STT_KEY` / `NEXUS_AUDIO_TTS_KEY`） |
| `/etc/nexus-adapter/config.toml` | 适配器 | 接哪些平台、连哪个 Nexus、群聊策略、语音策略 |
| `/etc/nexus-adapter/adapter.env` | 适配器 | 凭据（`bot_token` 等，也可以写在 config.toml 里） |

**唯一的连接点**：适配器 `[core.nexus] base_url` 指向内核 `nexus serve` 的监听地址。

```
nexus.toml                          config.toml
  [llm]      ──┐                      [core.nexus]
  [embedding]──┤                        base_url ─────────┐
  [memory]     │                        [core.behavior]   │
  [persona]    │  （内核自己用）          voice_reply      │
  [exec]       │                        [core.audio]      │
  [audio.stt]  │                        [adapters.qq] ... │
  [audio.tts]  │                                          │
               └──────────────┐                           │
                              ▼                           ▼
                        ┌──────────┐              ┌──────────────┐
                        │  nexus   │◀── HTTP ─────│ nexus-adapter│
                        └──────────┘  /v1/chat    └──────────────┘
```

### 5.2 内核：最少要改什么

```toml
[llm]
base_url = "http://127.0.0.1:3000/v1"   # ← 你的上游
model    = "sensenova-6.8-flash-lite"   # ← 上游真实存在的模型名

[embedding]
base_url = "http://127.0.0.1:3000/v1"
model    = "nvidia/nemotron-3.5-embed-8b"

[memory]
db_path    = "/var/lib/nexus/memory.db"     # 生产必须写绝对路径
index_path = "/var/lib/nexus/vectors.bin"
```

其余全有默认值。

**注意样例文件覆盖到哪**：仓库根 `nexus.toml.example` 只写了
`llm / embedding / memory / persona / exec / logging` 六节，
**没有 `[audio.*]` 和 `[server.api_keys]`**（这两块是后加的能力）。
它们的字段与解释见：

- `[audio.stt]` / `[audio.tts]` → 本文第七节 + [`VOICE-ASSISTANT.md`](VOICE-ASSISTANT.md#二配置)
- `[server.api_keys]` → 本文 5.2 末尾 + [`VOICE-ASSISTANT.md`](VOICE-ASSISTANT.md#22-serverapi_keys对外开放时必配)

`dist/nexus.toml.example` 是更完整的一份（带逐字段注释），但同样不含这两节。

**三个必须知道的规则**：

1. **环境变量覆盖**：`NEXUS__<节>__<字段>`（双下划线）。
   `NEXUS__LLM__MODEL=xxx` 覆盖 `llm.model`。
   两个特例（兼容早期写法）：`NEXUS_LLM_KEY` / `NEXUS_EMBED_KEY`。
   语音有独立的短前缀：`NEXUS_AUDIO__STT__API_KEY` / `NEXUS_AUDIO__TTS__API_KEY`
   （也支持 `NEXUS__AUDIO__STT__API_KEY` 这种通用写法，两者冲突时专用前缀赢）。
2. **相对路径相对配置文件所在目录**，不是 cwd。所以 `db_path = "nexus-data/memory.db"`
   在 `/etc/nexus/nexus.toml` 下会落到 `/etc/nexus/nexus-data/` —— 生产环境写绝对路径。
3. **配置只在启动时读一次**。改完 `systemctl restart nexus`。

**已知的解析行为（写错时会怎样）**：

- 未知键：`warn_unknown_keys` 打 WARNING（不会静默丢弃，也不会拒绝启动）。
  这与适配器侧「未知键直接报错」不同 —— 两边口径不一致，见「不一致清单」。
- `--config` 指定的文件不存在 → **报错退出**（显式指了文件就别静默换默认）。
  没指定且所有候选位置都没有 → 用内置默认 + 一条 INFO。
- 候选位置顺序：`--config` > `NEXUS_CONFIG` 环境变量 > `XDG_CONFIG_HOME/nexus/nexus.toml`
  > `/etc/nexus/nexus.toml` > `~/.config/nexus/nexus.toml` > `./nexus.toml`。

### 5.3 适配器：最少要改什么

```toml
[core.nexus]
base_url = "http://127.0.0.1:8787"      # ← 指向内核

[adapters.qq]
enabled = true
access_token = "换成随机串"               # NapCat 那边也要一致
bot_self_id = "你的机器人QQ号"            # 不填会和自己的消息对喷
```

其余平台的 `[adapters.X]` 默认 `enabled = false`，要用再改。
完整字段见 [`adapters/core/deploy/config.toml.example`](adapters/core/deploy/config.toml.example)。

**适配器的环境变量覆盖**用 `NEXUS_ADAPTER__` 前缀：

```bash
NEXUS_ADAPTER__CORE__NEXUS__BASE_URL=http://10.0.0.5:8787
NEXUS_ADAPTER__ADAPTERS__QQ__ACCESS_TOKEN=xxxxx
```

### 5.4 人格

人格是**只读**的：导入时算一次 sha256，之后每次读取都重算比对，对不上就拒绝启动。
这是刻意的 —— 宁可停机，也不带着被改过的自我设定回答。

```bash
# 三个模板随安装包提供
ls /etc/nexus/personas/
#   assistant.txt  companion.txt  engineer.txt

sudo -u nexus /usr/local/bin/nexus persona import main /etc/nexus/personas/assistant.txt \
     --config /etc/nexus/nexus.toml
# → 已导入核心人格: main（419 字）
#     来源: file:/etc/nexus/personas/assistant.txt
#     完整性: 通过

sudo -u nexus /usr/local/bin/nexus persona show main --config /etc/nexus/nexus.toml
# → 完整性: 通过（sha256 与导入时一致）

# 启用
sudo sed -i 's|^default_persona_id = .*|default_persona_id = "main"|' /etc/nexus/nexus.toml
sudo systemctl restart nexus
```

**注意 `persona` 的位置**：它是全局参数之后的子命令，`--config` 写在
`persona` 前后都能解析（clap 的 `global = true`），但**人格 id 与文件路径
必须按 `import <ID> <FILE>` 的顺序**，反了会把路径当 id。

人格库路径来自 `nexus.toml` 的 `[persona] db_path`，`--data-dir` 对它**不生效**
（`doctor` 的输出里明确写了这一点）。所以 `persona import` 和 `nexus serve`
必须读同一份配置，否则会出现「导入了但说没有人格」。

---

## 六、接平台

| 平台 | 接入方式 | 必填 | 需公网 | 额外依赖 | 详细文档 |
|---|---|---|---|---|---|
| **QQ** | OneBot v11 反向 WS（本端是服务端 `:6221`） | `access_token`、`bot_self_id` | 否 | `aiocqhttp` | [qq/README.md](adapters/core/nexus_adapter/builtin/qq/README.md) |
| **Telegram** | Bot API 长轮询（默认）/ Webhook | `bot_token` | 仅 webhook | 无 | [telegram/README.md](adapters/core/nexus_adapter/builtin/telegram/README.md) |
| **Discord** | Gateway WS + REST | `bot_token` + 开 MESSAGE_CONTENT | 否 | 无 | [discord/README.md](adapters/core/nexus_adapter/builtin/discord/README.md) |
| **企业微信** | 回调 HTTP（`:8890`）+ 主动发消息 | 五件套（见下） | **是** | 无 | [wecom/README.md](adapters/core/nexus_adapter/builtin/wecom/README.md) |
| **微信 iLink** | 扫码登录 + 长轮询（实验性，仅私聊） | `login_mode = "qrcode"` | 否 | 无 | [ilink/README.md](adapters/core/nexus_adapter/builtin/ilink/README.md) |

端口占用表：

| 端口 | 用途 | 冲突提示 |
|---|---|---|
| 8787 | 内核 HTTP | `nexus serve --bind` 可改 |
| 6221 | QQ 反向 WS | **与 AstrBot 的 OneBot 适配器冲突**，同机只能有一个 |
| 8890 | 企业微信回调 | |
| 8891 | Telegram webhook | 仅 webhook 模式 |

五个平台的配置、后台操作步骤、已知限制，见
[`adapters/core/deploy/README.md` 第四节](adapters/core/deploy/README.md#四接平台)。

---

## 七、语音

**两条链路**，但只有一条是「Nexus 自己转写」的：

```
路线 A（适配器转写，当前默认）
  语音附件 → MediaProcessor → Nexus /v1/audio/transcriptions
           → 转写文本拼回 text（前缀 [语音]）→ POST /v1/chat

路线 B（大脑自己转写，新能力）
  TurnInput.audio → Orchestrator::handle_turn_with_media
                 → SttRouter（local / openai 多后端降级）→ 同一条流水线

出站（回复用语音）
  Nexus 回复 → [core.behavior] voice_reply 判定
             → Nexus /v1/audio/speech → plugin.send_voice()
```

**路线 B 的接线现状**：`assemble.rs` 已经把 `cfg.audio.stt.build_router()`
挂到 `Orchestrator::with_stt(...)` 上，但 **HTTP 层（`/v1/chat`、
`/v1/chat/completions`）仍只传文本**（`ChatRequest` 没有 `audio` 字段，
`server_mode::run_turn` 调的是纯文本入口）。也就是说：能力在库里，
**没有 HTTP 入口能喂它音频**。想用路线 B 得直接调库（或等 HTTP 层补字段）。

### 7.1 内核侧配置（`nexus.toml`）

**老写法**（扁平，等于只有一个 OpenAI 后端，仍然有效）：

```toml
[audio.stt]
base_url = "http://127.0.0.1:3000/v1"
api_key  = ""                 # 留空读 NEXUS_AUDIO_STT_KEY
model    = "whisper-1"
language = "zh"               # 省略 = 上游自动识别

[audio.tts]
base_url = "http://127.0.0.1:3000/v1"
model    = "sambert-zhide-v1"
voice    = "zhide"
```

**新写法**（多后端，按顺序降级）：

```toml
[audio.stt]
backends = ["local", "openai"]      # 顺序即优先级

[audio.stt.local]                    # 本地 CLI 后端（whisper.cpp / faster-whisper / 任何打 stdout 的）
command = "/usr/local/bin/whisper-cli"
model   = "/models/ggml-large-v3.bin"
# args    = ["-m", "{model}", "-f", "{input}", "-nt"]   # 省略则用这组默认
timeout_seconds = 120

[audio.stt.openai]                   # 缺的项继承 [audio.stt] 的扁平字段
base_url = "http://127.0.0.1:3000/v1"
model    = "paraformer-v2"
```

**合并规则**（`SttSection::resolve_backends`，四条）：

1. `backends` 非空 → 照它来，但只保留**真正配全**的项（写了 `local` 却没给
   `command` 等于没写）。
2. `backends` 为空、配了 `[audio.stt.local]` → local 参与；同时有
   `[audio.stt.openai]` 则 openai 也参与，**local 在前**。
3. `backends` 为空、两个嵌套节都没写 → **老写法**：扁平字段 = 单个 openai 后端。
   这条不能删 —— 删了现有部署一升级就失聪。
4. 配了嵌套节但都不完整 → 空列表 = STT 关闭。

**TTS 目前只有单后端**（只有 `base_url`/`api_key`/`model`/`voice` 四个扁平字段），
没有 `backends` / 嵌套节。

**环境变量**（两套前缀都认，专用前缀优先级更高）：

```bash
NEXUS_AUDIO_STT_KEY=sk-xxx                    # 最简：只给 key
NEXUS_AUDIO__STT__API_KEY=sk-xxx              # 语音专用前缀（带层级）
NEXUS__AUDIO__STT__API_KEY=sk-xxx             # 通用前缀
NEXUS_AUDIO__STT__BACKENDS=local,openai       # 数组也支持逗号分隔
NEXUS_AUDIO__STT__LOCAL__COMMAND=/usr/bin/whisper-cli   # 嵌套字段能覆盖
```

### 7.2 适配器侧策略（`config.toml`）

```toml
[core.behavior]
voice_reply = "when_input_is_voice"    # never（默认）| always | when_input_is_voice

[core.audio]
stt_enabled = true                     # 入站语音是否走 MediaProcessor 转写
max_audio_bytes = 26214400             # 25MB，与 Nexus body 上限一致
stt_timeout_seconds = 60
stt_language = ""                      # 空 = 交给 Nexus 配置
tts_timeout_seconds = 90
tts_voice = ""                         # 空 = 用 Nexus 的默认音色
```

出站语音有四条降级路径（`Pipeline._send_voice_with_fallback`），
每条记不同级别日志，**任何一条都不丢消息**：

| 路径 | 触发 | 行为 |
|---|---|---|
| 1 | 插件 `supports_voice == False` | 直接发文字，**连 TTS 都不调**（省钱省延迟） |
| 2 | 合成失败 / 超时 | 降级文字 |
| 3 | 合成返回空字节 | 降级文字 |
| 4 | `send_voice` 重试用尽 | 降级文字（最后一道，防止回复凭空消失） |

### 7.3 验证

```bash
# 列出模型：配了 STT/TTS 才会出现 whisper-1 / sambert-zhide-v1
curl -s -H "Authorization: Bearer <key>" http://127.0.0.1:8787/v1/models

# 转写
curl -s -X POST http://127.0.0.1:8787/v1/audio/transcriptions \
     -H "Authorization: Bearer <key>" \
     -F "file=@test.wav" -F "language=zh"

# 合成（二进制出参，直接重定向到文件）
curl -s -X POST http://127.0.0.1:8787/v1/audio/speech \
     -H "Authorization: Bearer <key>" -H "Content-Type: application/json" \
     -d '{"model":"sambert-zhide-v1","input":"你好","voice":"zhide"}' \
     -o out.wav
```

没有真实语音上游时用包里自带的桩：

```bash
python adapters/core/deploy/mock-upstream.py --port 18401
# 然后把 nexus.toml 里 [audio.*].base_url 指向 http://127.0.0.1:18401/v1
```

完整接口契约、四种客户端示例、时序图、延迟与并发调优见
**[`VOICE-ASSISTANT.md`](VOICE-ASSISTANT.md)**。

> **实现状态**：`/v1/audio/*` 两个端点已实测通过（真 WAV 往返）。
> 适配器入站转写与出站合成也已接通；但**只有 QQ 插件实现了 `send_voice`**，
> 其他四个平台走降级路径 1，直接发文字。

---

## 八、关键坑（照抄会踩的）

### 1. glibc 版二进制在多数发行版上跑不起来

`dist/` 里有两个二进制：

| 文件 | 链接 | 实测 GLIBC 下限 |
|---|---|---|
| `nexus-linux-gnu-x86_64` | 动态 | **GLIBC_2.39** |
| `nexus-linux-musl-x86_64` | 静态（static-pie） | 无（`ldd` 显示 statically linked） |

`objdump -T` 实测：glibc 版要求 `GLIBC_2.39`，来自 Ubuntu 26.04 的构建机工具链。
Ubuntu 24.04 是 2.39（**边缘，能跑**），Debian 12 是 2.36（跑不起来），
Ubuntu 22.04 是 2.35（跑不起来）。

**结论：用 musl 静态版。** `install.sh` 的选包顺序是
`glibc-<arch>` → `musl-<arch>` → `glibc-x86_64` → `musl-x86_64`，
取第一个 `file` 输出匹配架构的。所以在 Debian 12（glibc 2.36）/ Ubuntu 22.04（2.35）
这类目标机上它会装上 glibc 版，然后在冒烟步骤以
`✘ <BIN_PATH> --version 执行失败（架构或链接问题）` 停下
（`set -e` + `die`，不会留半成品），意味着你要手动选包：

```bash
# 方案 A：把 gnu 版挪走，让脚本只能选到 musl
mv dist/nexus-linux-gnu-x86_64 dist/nexus-linux-gnu-x86_64.bak
sudo ./install.sh

# 方案 B：直接装 musl 版，配置与 unit 手动处理
sudo install -m 0755 dist/nexus-linux-musl-x86_64 /usr/local/bin/nexus
```

### 2. 6221 端口冲突

QQ 插件的反向 WS 监听 6221。AstrBot 的 OneBot 适配器默认也是 6221。
同机跑着 AstrBot 时，先停掉它：

```bash
ss -tlnp | grep 6221          # 先看是谁占着
sudo systemctl stop astrbot    # 或者改端口，NapCat 那边同步改
```

### 3. Discord 必须开 MESSAGE_CONTENT 特权 intent

`intents = 37377` 里含 `MESSAGE_CONTENT(1<<15 = 32768)`。
这是**特权 intent**，必须在 Developer Portal →
你的应用 → Bot → **Privileged Gateway Intents** 手动打开。

不给的现象：**消息事件能收到，但 `content` 是空串** ——
「bot 在线、日志有事件、从没回过一句完整的话」。Plugin 启动时会打 WARNING。

不需要 Presence Intent，也不需要 Server Members Intent。

### 4. `python -m nexus_adapter.main` 需要 PYTHONPATH

代码在 `/opt/nexus-adapter/app`，没装进 site-packages。`-m` 要求包在 `sys.path` 上，
而 systemd 的 cwd 是状态目录 —— 所以手工跑命令时要带：

```bash
sudo -u nexus env PYTHONPATH=/opt/nexus-adapter/app \
     /opt/nexus-adapter/venv/bin/python -m nexus_adapter.main --config ...
```

systemd unit 里已经设了 `Environment=PYTHONPATH=`，服务方式启动不用管。

### 5. 相对路径一律相对**配置文件所在目录**

内核：`nexus.toml` 里写 `db_path = "nexus-data/memory.db"`，
落在 `/etc/nexus/nexus-data/` 而不是你敲命令的目录。生产写绝对路径。

适配器：`plugin_dirs = ["plugins"]` 相对 `/etc/nexus-adapter/`。

### 6. 配置改完要 restart

两边都是「启动时读一次，不热重载」。适配器的 `AppConfig` 是 frozen dataclass，
内核的 TOML 也只在 `load()` 时读。

```bash
sudo systemctl restart nexus nexus-adapter
```

### 7. 适配器探活失败**不**阻止启动

Nexus 可能比适配器晚起来。适配器启动时探活失败只打 WARNING，
首条消息会自然重试。日志里看到这条不是错误：

```
[WARNING] Nexus 探活失败（继续启动，首条消息会再试）: ...
```

### 8. 语音端点没配时返回 400 而不是 500

```
{"error":{"code":"audio_not_configured","message":"未配置语音识别（STT）：请先在 nexus.toml 里补上 [audio.stt]（base_url + model）",...}}
```

这是**正常状态**（纯文本部署很常见），不是故障。

---

## 九、常见问题

**Q: `nexus serve` 报 `unrecognized subcommand 'serve'`**
`dist/` 里的二进制比源码旧。`serve` / `persona` / OpenAI 兼容层是后加的。
从源码重新构建（见第十节），或者确认你用的是最新发布包。

**Q: 内核起来了但对话返回 500**
看 `journalctl -u nexus -f`。最常见是上游 `base_url` 或 `model` 写错
（模型名写错会在第一次对话时才报 404，启动时不会）。

**Q: 适配器 `--check-config` 报「配置里有 [adapters.xxx] 但没有发现同名插件」**
插件名拼错了。`telegrm` ≠ `telegram`。日志会列出实际发现的名字。

**Q: 群聊里 @ 了但不回**
1. `[core.behavior] group_respond_all = false` 且 `default_group_require_mention = true`（默认）→ 必须 @；
2. QQ 侧：`@` 在 OneBot 里是独立 segment，插件据此算 `mentions_me`；
3. `bot_self_id` 写成机器人自己的号会把所有消息挡掉（`skip=bot_self`）。

**Q: 回复被切成好几条**
`max_reply_chars = 1500`（字符）。调大它，但注意平台上限：Discord 2000、Telegram 4096。

**Q: 记忆库/人格库在哪个文件**
`/var/lib/nexus/memory.db`、`/var/lib/nexus/persona.db`、`/var/lib/nexus/vectors.bin`
（以 `nexus.toml` 为准）。备份这三个就是备份了全部状态。

**Q: 会话历史存在哪**
**内存里**。重启内核 = 所有会话清空（记忆库不动）。
见 `ARCHITECTURE.md` 第六节「为什么不做会话持久化」。

**Q: 能同时接多个平台吗**
能。适配器一个进程可加载多个插件（各自独立端口/连接），
`config.toml` 里多个 `[adapters.X] enabled = true` 即可。会话按平台名隔离。

**Q: `[memory] top_k` / `half_life_hours` 改了没效果**
当前**没接线**。这两个字段只被 `doctor` 读来展示，`assemble.rs` 装配召回后端时
用的是 `RecallConfig::default()`（`limit=8`、`half_life_hours=168.0`）并且
没有调 `orchestrator.with_recall_config(...)`。改配置不会影响实际召回。
见下文「十、已知不一致」。

**Q: `[exec] allowed_commands` 填了但还能跑任意命令**
`nexus serve` 装配执行部时（`assemble.rs`）只传 `--timeout` 和 `--cwd`，
**没传 `--allow`**，所以 `allowed_commands` 在 serve 模式下不生效。
`nexus run` / `nexus exec` 也不读这个字段（它们用命令行 `--allow`）。
只有手动 `nexus exec --allow ls` 才真的生效。

---

## 十、已知不一致（文档 vs 代码）

这一节是核对代码时发现的**实际行为与配置/文档不符**的地方。
发现时间 `2026-12-04`，源码正在被多路并行修改，下列结论以当时读到的代码为准。

### 10.1 配置写了但不生效

| 配置项 | 声明的行为 | 实际 |
|---|---|---|
| `[memory] top_k` | 召回条数 | 只被 `doctor` 展示。`assemble.rs` 用 `RecallConfig::default()`（8），没调 `with_recall_config` |
| `[memory] half_life_hours` | 时效衰减半衰期 | 同上，实际恒为 `168.0` |
| `[memory] index_path` | 向量索引文件 | 只被校验与展示；`assemble.rs` 装配的是 `KeywordRecallBackend`，不读这个文件 |
| `[embedding]`（整节） | 向量化用 | `assemble.rs` 打开了 `MemoryStore` 但没构造 vector 后端；`build` 阶段只校验凭据非空 |
| `[exec] max_concurrent` | 执行部并发上限 | `ProcessTable::new(4)` 是硬编码的，`serve`/`run`/`exec` 都是 4 |
| `[exec] allowed_commands` | 命令白名单 | `serve`/`run`/`exec` 都不读它；只有 `nexus exec --allow` 生效 |
| `[persona] evolve*`（四个） | 演化节奏 | 生效（`cfg.persona.to_evolve_config()`）——这条是对的 |

### 10.2 接口层差异

| 项 | 契约 | 实际 |
|---|---|---|
| 路线 B（大脑转写） | 任何入口把音频交给 `handle_turn_with_media` | HTTP 层没有音频入口：`ChatRequest` 无 `audio` 字段，`run_turn` 调纯文本 `handle_turn_in_session`。能力在库里但没接出来 |
| `[audio.stt]` 多后端 | `backends` + `local`/`openai` 嵌套节 | 配置解析与 `build_router()` 都已实现并挂到 `Orchestrator`；但 `/v1/audio/transcriptions` 走的是 `AudioClient`（单 openai 后端），**不走 router**，所以 `local` 后端在 HTTP 端点上用不到 |
| `[audio.tts]` | 对称多后端 | 只有扁平四字段，无 `backends` |
| `nexus.toml.example` | 「完整配置样例」 | 缺 `[audio.*]` 与 `[server.api_keys]`（`dist/` 那份也一样） |

### 10.3 文档口径不一致

| 项 | 内核侧 | 适配器侧 |
|---|---|---|
| 未知配置键 | `warn_unknown_keys` 打 WARNING，继续启动 | `ConfigError`，退出码 2 |
| 配置缺文件 | `--config` 指定则**报错**；未指定则用默认 | 一律 WARNING + 默认 |
| 默认配置文件位置 | 6 个候选（`XDG_CONFIG_HOME` / `/etc/nexus` / `~/.config/nexus` / `./nexus.toml` …） | 只有 `--config`，没有则全默认 |

两边的严格程度不同是有理由的（适配器的配置键少、拼错代价高；
内核的节多、允许渐进式加字段），但**同一个人调两边时会觉得别扭**。
如果将来统一，建议都取「告警 + 继续」（可用性优先）。

### 10.4 发布产物

`dist/` 里的二进制（`2026-12-04 04:47`）**不含** `serve` / `persona` /
OpenAI 兼容层 / 语音——它只有六条子命令。`dist/install.sh` 与
`deploy/nexus.service` 的 `ExecStart` 也写的是 `run`。
要部署 HTTP 形态必须重新构建并改 `ExecStart`（见 3.1 / 3.3）。

---

## 十一、开发

### 11.1 内核（Rust）

需要 Rust 1.75+。工作区六个 crate。

```bash
cargo build --workspace              # 调试构建
cargo test --workspace               # 全量测试
cargo test -p nexus-cvec --features c-native   # C 后端一致性（9 组逐位比对）
```

Linux 发布产物：

```bash
./scripts/build-linux.sh --musl      # → dist/nexus-linux-musl-x86_64
./scripts/build-linux.sh --both      # glibc + musl
```

全量验证（构建 + 测试 + C 一致性 + FMA 反向对照 + CLI 冒烟 + 静态产物检查）：

```bash
./scripts/verify-linux.sh
./scripts/verify-linux.sh --quick    # 跳过构建与 FMA 对照
```

`--musl` 需要 `x86_64-linux-musl-gcc`（或 `messense/rust-musl-cross` 容器）。
`ring` 和 `libsqlite3-sys` 在 musl 下能直接编过，不需要额外 CC 环境变量。

**Windows 上构建的坑**：`cargo check` 默认 target 是 gnu，需要 `gcc`；
切 `--target x86_64-pc-windows-msvc` 需要 `cl.exe`（VS Build Tools）。
两个都没有时 `ring` 的 build script 会失败。装 VS Build Tools 或用 WSL/Docker。

### 11.2 适配器（Python）

需要 Python 3.11+。

```bash
cd adapters/core
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pytest -q                  # 实测 923 passed
```

三个端到端脚本（不进 pytest —— 要占端口 / 真 WS / 真子进程）：

```bash
.venv/bin/python scripts/verify_discovery.py   # 三种插件来源与优先级
.venv/bin/python scripts/verify_e2e.py         # 假 OneBot → 插件 → 管线 → mock Nexus
.venv/bin/python scripts/verify_startup.py     # 真启动 + SIGTERM + 收尾
```

### 11.3 加一个新平台插件

最小实现一个类 + 一个 `plugin.toml`：

```python
# plugins/myproto/adapter.py
from nexus_adapter import AdapterPlugin, IncomingMessage, OutgoingMessage

class MyAdapter(AdapterPlugin):
    name = "myproto"                 # ^[a-z][a-z0-9_]*$，进 session_id 与配置节名
    version = "1.0.0"

    async def start(self) -> None: ...                    # 起连接，不允许阻塞
    async def stop(self) -> None: ...                     # 收尾，必须幂等
    async def send(self, msg: OutgoingMessage) -> None: ...  # 发一段

    async def _on_event(self, raw):
        await self.emit(IncomingMessage(
            platform=self.name, channel_id=str(raw["room"]),
            user_id=str(raw["from"]), text=raw["text"],
            is_group=raw.get("is_group", False),
            mentions_me=raw.get("to_bot", False),
            is_command=raw["text"].startswith("/"),
        ))
```

放到 `core.plugin_dirs` 指向的目录（默认 `plugins/`），配
`[adapters.myproto] enabled = true`。**不用改框架代码。**

写插件的完整契约见 [`adapters/core/README.md`](adapters/core/README.md)，
框架设计见 [`ADAPTER-FRAMEWORK.md`](ADAPTER-FRAMEWORK.md)。

### 11.4 加一个新内核能力

- 新工具：`crates/nexus-brain/src/tools.rs` 里注册 `ToolSpec`，实现 `ToolHandler`
- 新记忆后端：实现 `nexus_brain::memory::RecallBackend`
- 新协议帧：`crates/nexus-proto/src/lib.rs` 的 `Frame` 枚举 + `direction()`
- 新 HTTP 路由：`crates/nexus/src/server_mode.rs` 的 `router()`

---

## 十二、文档索引

| 文档 | 读它干什么 |
|---|---|
| **本文件** | 操作手册：装、配、跑、排障 |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | 架构总览 + **为什么这么设计**（决策/执行分离、会话不持久化、伪流式…） |
| [`VOICE-ASSISTANT.md`](VOICE-ASSISTANT.md) | 把 Nexus 当语音助手后端：接口、示例、时序、调优 |
| [`adapters/core/deploy/README.md`](adapters/core/deploy/README.md) | 适配器部署包详解 + 五个平台的坑 |
| [`ADAPTER-FRAMEWORK.md`](ADAPTER-FRAMEWORK.md) | 适配器框架设计（插件契约、消息管线、发现机制） |
| [`ADAPTERS-RESEARCH.md`](ADAPTERS-RESEARCH.md) | 五个平台的协议调研与取舍 |
| [`ILINK-RESEARCH.md`](ILINK-RESEARCH.md) | 微信 iLink 协议逆向笔记 |
| [`CROSS-PLATFORM.md`](CROSS-PLATFORM.md) | 跨平台（Windows/Linux）评估与构建方式 |
| [`LINUX-VERIFY.md`](LINUX-VERIFY.md) | Linux 验证报告（含 glibc 2.39 实测） |
| [`DEPLOY-QQ.md`](DEPLOY-QQ.md) | QQ 部署（**单体版旧文档**，适配器版请看 deploy/README.md） |
| `nexus.toml.example` | 内核配置全字段注释 |
| `adapters/core/deploy/config.toml.example` | 适配器配置全字段注释（五平台） |

---

## 十三、许可

AGPL-3.0-or-later。

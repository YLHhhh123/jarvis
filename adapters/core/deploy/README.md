# Jarvis 适配器部署包

把 QQ / Telegram / Discord / 企业微信 / 微信 iLink 的消息接进 Jarvis 决策部。

```
消息平台  ──协议──▶  本适配器（插件）  ──HTTP──▶  Jarvis :8787
                        ↑ 路由 / 会话 / 分段 / 重试 / 语音
```

这套东西只管三件事：**收消息 → 问 Jarvis → 发回复**。协议细节全在各插件里。
它**不做**决策、不存记忆、不调模型 —— 那些在 Jarvis 里。

---

## 一、包里有什么

| 文件 | 作用 |
|---|---|
| `install.sh` | 一键安装：复制代码 → 建 venv → 装依赖 → 建用户 → 装 unit。幂等，不覆盖配置，不自动启动 |
| `jarvis-adapter.service` | systemd 单元，安装时按实际路径改写 |
| `config.toml.example` | 完整配置样例，五个平台全写了一遍（默认只开 QQ） |
| `config.minimal.toml` | 最小可用配置：只接 Telegram，改一行 token 就能跑 |
| `mock-upstream.py` | 本地 OpenAI 兼容桩：chat / STT / TTS / models，无外部依赖。用来在没有真实语音服务时跑通链路 |
| `README.md` | 本文件（安装时复制为 `$PREFIX/app/DEPLOY.md`，unit 的 `Documentation=` 指向它） |

---

## 二、安装

### 2.1 最短路径

```bash
# 在 adapters/core/deploy/ 下
sudo ./install.sh
```

默认值：

```
代码        /opt/jarvis-adapter/app
虚拟环境    /opt/jarvis-adapter/venv
配置        /etc/jarvis-adapter/config.toml
环境变量    /etc/jarvis-adapter/adapter.env     (600)
状态目录    /var/lib/jarvis-adapter
systemd     /etc/systemd/system/jarvis-adapter.service
用户        Jarvis（不存在则创建为系统用户）
```

装完**不会** enable / start —— 先填凭据。脚本最后会打印下一步指令。

### 2.2 常用参数

```bash
# 换安装位置与运行用户
sudo ./install.sh --prefix /srv/jarvis-adapter --user bot

# 只给 QQ 装额外依赖（aiocqhttp）
sudo ./install.sh --platform qq

# 装多个
sudo ./install.sh --platform qq,telegram

# 全部内置插件的依赖
sudo ./install.sh --platform all

# 指定解释器（默认 python3，需要 3.11+）
sudo ./install.sh --python /usr/bin/python3.12

# 离线演练：不跑 pip install
sudo ./install.sh --skip-deps

# 在临时目录里彩排，不碰宿主 /etc
sudo ./install.sh --prefix /tmp/x --etc-dir /tmp/x/etc \
     --state-dir /tmp/x/state --platform qq
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--prefix` | `/opt/jarvis-adapter` | 代码与 venv 的根 |
| `--user` | `Jarvis` | 运行用户，不存在则建系统用户 |
| `--etc-dir` | `/etc/jarvis-adapter` | 配置目录（750） |
| `--state-dir` | `/var/lib/jarvis-adapter` | 状态目录：日志、iLink 登录态（750） |
| `--unit-dir` | `/etc/systemd/system` | 显式给 `--prefix` 时默认跟着 prefix 走，避免彩排污染宿主 |
| `--platform` | 空 | `qq` / `telegram` / `discord` / `wecom` / `ilink` / `all`，逗号分隔 |
| `--python` | `python3` | 建 venv 用 |
| `--skip-deps` | 关 | 跳过 pip install |

### 2.3 幂等性（重要）

重跑 `install.sh` 是安全的：

- **配置不覆盖**：`config.toml` 已存在就一个字都不动；
- **venv 不重建**：目录已存在就复用，不会把已装的依赖冲掉；
- **用户不重建**：`id -u` 能查到就跳过；
- **代码会覆盖**：这是升级路径 —— 重跑脚本换掉 `$PREFIX/app`，然后 `systemctl restart`。

实测验证过：往 `config.toml` 里塞一行 `SENTINEL=1`，重跑脚本后那一行还在。

### 2.3.1 权限口径（踩过）

| 路径 | 属主 | 权限 | 为什么 |
|---|---|---|---|
| `$PREFIX/app` | `root:root` | `go-w` | 运行用户不该能改自己的代码 |
| `$PREFIX/venv` | `root:root` | 默认 | 同上 |
| `$ETC_DIR` | **运行用户** | `0750` | 里面有 token。**属主必须是运行用户**：root:root + 0750 时 Jarvis 用户连目录都进不去 |
| `$ETC_DIR/config.toml` | 运行用户 | `0640` | |
| `$ETC_DIR/adapter.env` | 运行用户 | `0600` | 含凭据 |
| `$STATE_DIR` | 运行用户 | `0750` | 日志、iLink 登录态 |

配置目录属主搞错时的现象特别隐蔽：进程能起来，日志里只有一条

```
配置文件不存在，使用默认配置: /etc/jarvis-adapter/config.toml
```

然后以「没有任何插件启用」退出 —— 看起来像配置写错了，实际是读不到。
（第一版脚本就栽在这儿，已修。）

### 2.4 前置条件

| 项 | 要求 | 检查 |
|---|---|---|
| Python | **3.11+**（`tomllib` 自 3.11 起进标准库） | `python3 -V` |
| `venv` / `ensurepip` | 必须可用 | `python3 -c 'import venv,ensurepip'` |
| root | 需要（建用户、写 `/etc`） | 脚本自己检查 |
| systemd | 可选。没有也能装（只放 unit，不 reload） | 脚本自己判断 |

Debian/Ubuntu 缺 venv 时：`sudo apt install python3-venv`。

---

## 三、配置

### 3.1 两个配置文件的关系

```
/etc/jarvis-adapter/config.toml      ← 本适配器：接哪些平台、连哪个 Jarvis
/etc/jarvis-adapter/adapter.env      ← 环境变量（可只放 token，权限 600）
/etc/Jarvis/jarvis.toml               ← Jarvis 自己的：上游模型、`[audio]`、数据路径
```

**适配器不读 `jarvis.toml`。** 两份配置各管各的进程，唯一的连接点是
`[core.Jarvis] base_url` 指向 `Jarvis serve` 的监听地址（默认 `127.0.0.1:8787`）。

优先级：**环境变量 > `config.toml` > 内置默认值**。

### 3.2 改哪几行

至少三处：

```toml
[core.Jarvis]
base_url = "http://127.0.0.1:8787"      # ← 指向你的 Jarvis

[adapters.qq]                            # ← 只留你实际要用的平台
enabled = true
access_token = "换成你自己的随机串"
bot_self_id = "你的机器人QQ号"            # 不填会和自己的消息对喷
```

其他平台默认 `enabled = false`，要用再改。

### 3.3 环境变量覆盖

双下划线走层级，单下划线留在字段名里：

```bash
# 指向另一台机器上的 Jarvis
jarvis_adapter__CORE__JARVIS__BASE_URL=http://10.0.0.5:8787

# 并发调到 16
jarvis_adapter__CORE__BEHAVIOR__MAX_CONCURRENCY=16

# token 不落盘
jarvis_adapter__ADAPTERS__QQ__ACCESS_TOKEN=xxxxx
jarvis_adapter__ADAPTERS__TELEGRAM__BOT_TOKEN=123:abc
```

值为空串的变量被忽略（`export FOO=` 太容易误触发，不能当成「显式清空」）。

### 3.4 未知键会被拒绝

`[core.behavior]` 里的键名写错一个字母，启动就报错并列出可选值：

```
配置错误: core.behavior 含未知键 ['require_mentions']，
可选 ['allow_from', 'default_group_enabled', 'default_group_require_mention',
      'deny_from', 'group_respond_all', 'group_rules', 'loop_guard_threshold',
      'max_concurrency', 'max_reply_chars', 'voice_reply']
```

这条错误信息是本框架最值钱的东西之一 —— 「这个群怎么还在乱回」查半天，
最后发现是拼写错误的成本，远高于启动时报一条错。

同理，`[adapters.telegrm]` 这种**插件名拼错**会打一条 WARNING：

```
配置里有 [adapters.telegrm] 但没有发现同名插件（拼写错误？已发现: [...])
```

---

## 四、接平台

五个内置插件，配置字段与后台操作都在各自的 `README.md` 里（`jarvis_adapter/builtin/<name>/README.md`）。
这里只给「最少要填什么」和「最容易踩的坑」。

### 4.1 总览

| 平台 | 接入方式 | 必填 | 需公网 | 额外依赖 |
|---|---|---|---|---|
| QQ | OneBot v11 **反向 WS**，本插件是服务端 `:6221` | `access_token`、`bot_self_id` | 否（同机） | `aiocqhttp` |
| Telegram | Bot API 长轮询（默认）/ Webhook | `bot_token` | webhook 模式需要 | 无 |
| Discord | Gateway WS + REST | `bot_token` + **开 MESSAGE_CONTENT** | 否（出网即可） | 无 |
| 企业微信 | 回调（HTTP 服务 `:8890`）+ 主动发消息 | `corp_id`/`corp_secret`/`agent_id`/`callback_token`/`encoding_aes_key` | **是** | 无（`cryptography` 已随框架装） |
| iLink | 扫码登录 + 长轮询（实验性，仅私聊） | `login_mode = "qrcode"` | 否 | 无 |

端口占用：

| 端口 | 谁 |
|---|---|
| 6221 | QQ 反向 WS（**与 AstrBot 的 OneBot 适配器冲突**） |
| 8787 | Jarvis HTTP（不是适配器占的） |
| 8890 | 企业微信回调 |
| 8891 | Telegram webhook（仅 webhook 模式） |

### 4.2 QQ

```toml
[adapters.qq]
enabled = true
bind = "0.0.0.0"
port = 6221
path = "/ws"
access_token = "CHANGE_ME"
group_prefix = "/"
bot_self_id = "10001"
```

插件是 WS **服务端**，NapCat / SnowLuma 作为客户端连进来：

```json
{ "ws": { "enable": true, "host": "127.0.0.1", "port": 6221,
          "messageFormat": "array" } }
```

**坑：**

1. `messageFormat` 必须是 `array`。配成 `string` 时插件不解析 CQ 码，整串当纯文本（会打 WARNING）。
2. `access_token` 必填，两侧必须一致。不配等于把这个端口对全网开放。
3. **6221 只能有一个服务占用**。同机跑着 AstrBot 的 OneBot 适配器时先停掉它。
4. `bot_self_id` 不填 → 挡不住自己发的消息 → 自问自答死循环。这是适配器最经典的线上事故。
5. `path` 填别的值不生效：`aiocqhttp` 硬编码注册 `/ws`、`/ws/event`、`/ws/api`。插件会打 WARNING 说明。

### 4.3 Telegram

```toml
[adapters.telegram]
enabled = true
bot_token = "123456789:AAH..."     # @BotFather → /newbot
mode = "polling"                    # 默认，不需要公网
command_prefix = "/"
```

**坑：**

1. `bot_token` 等于这个 bot 的密码，拿到的人能以 bot 身份收发所有消息。
2. 群聊默认开着 **privacy mode**：bot 只能看到 `/指令` 和 @ 它的消息。
   想让它读懂群聊上下文要 `@BotFather` → `/setprivacy` → `Disable`。
3. webhook 模式下 `webhook_url` 留空 = 本进程只监听、不自动 setWebhook。
   这是有意的：猜错域名会让 Telegram 一直重试失败。

### 4.4 Discord

```toml
[adapters.discord]
enabled = true
bot_token = "MTIzNDU2Nzg5.GHIJKL...."
command_prefix = "!"
intents = 37377                     # 一般不用改
```

**坑（最容易卡住的一个）：**

`intents = 37377` = `GUILDS(1) | GUILD_MESSAGES(512) | DIRECT_MESSAGES(4096) | MESSAGE_CONTENT(32768)`。

`MESSAGE_CONTENT` 是**特权 intent**，必须在 Developer Portal →
你的应用 → Bot → **Privileged Gateway Intents** 里手动打开。

不给的话现象是：**消息能收到（事件有），但 `content` 是空串** ——
表现为「bot 在线、日志有事件、但从没回过一句完整的话」，非常难查。
插件在启动时如果发现 intents 里没有这一位，会打 WARNING。

不需要 `Presence Intent`，也不需要 `Server Members Intent`。

### 4.5 企业微信

```toml
[adapters.wecom]
enabled = true
corp_id = "ww..."
corp_secret = "..."
agent_id = 1000002
callback_token = "自己定的字符串"
encoding_aes_key = "43位字符串"
bind = "0.0.0.0"
port = 8890
path = "/wecom/callback"
```

**坑：**

1. 企业微信后台填的 URL / Token / EncodingAESKey 必须与这里**完全一致**，
   否则回调验签失败（后台保存 URL 那一步就会报错）。
2. 回调需要**公网可达**的地址。内网机器要么走反代，要么用内网穿透。
3. `encoding_aes_key` 必须是 43 位。长度不对在验签阶段才会炸。
4. 群机器人 `webhook_key` 是**只发不收**的另一条通道，与应用消息不是一回事。

### 4.6 iLink（实验性）

```toml
[adapters.ilink]
enabled = true
login_mode = "qrcode"
qrcode_output = "terminal"
state_file = "ilink-state.json"
```

首次启动会在 `WorkingDirectory`（默认 `/var/lib/jarvis-adapter`）下写
`ilink-qrcode.json`，或者直接在终端画 ASCII 二维码。

**风险先读：**

1. 绑定的是「微信 ClawBot」——腾讯账号体系里一个**真实微信号**。
   判定异常时后果落在这个号上（轻则解绑，重则限制登录）。不要用主力号。
2. **token 没有续期机制**。收到 `-14` 只能人工重新扫码；插件会打 ERROR 并暂停 10 分钟。
   没人看着的部署等于掉线后永远掉线。
3. 服务端对 `channel_version` 有版本门禁。将来窗口收窄时需要跟着改 ——
   这是唯一会「突然全挂」的点。

---

## 五、语音

适配器支持语音的**两个方向**，但配置分在两边：

```
入站（用户发语音）：
   插件把 audio 附件交给框架 → MediaProcessor 调 Jarvis
   /v1/audio/transcriptions → 转写文本拼回 [语音] 后的话 → 问 Jarvis

出站（回复用语音）：
   Jarvis 的回复 → 按 [core.behavior] voice_reply 决定
   → 调 Jarvis /v1/audio/speech → plugin.send_voice()
```

**关键：适配器不配 STT/TTS 的上游。** 上游地址、模型名、key 都在
**Jarvis 的 `jarvis.toml` 的 `[audio.stt]` / `[audio.tts]`** 里。
适配器这边只有三个参数：

```toml
[core.behavior]
# 什么时候用语音回复：never（默认）/ always / when_input_is_voice
voice_reply = "when_input_is_voice"

[core.audio]
stt_enabled = true                 # 入站语音是否转写
max_audio_bytes = 26214400         # 25MB，与 Jarvis 侧 body 上限一致
stt_timeout_seconds = 60
stt_language = ""                  # 空 = 上游自动识别
tts_timeout_seconds = 90
tts_voice = ""                     # 空 = 上游默认音色
```

关掉语音的做法：`voice_reply = "never"` + `stt_enabled = false`。
此时 `text` 里原样保留 `[语音]` 占位符，零网络调用。

完整链路、接口契约、客户端示例见仓库根的 **`VOICE-ASSISTANT.md`**。

**当前实现状态**：QQ 插件已实现 `send_voice`（`record` 段）；
其他四个平台的 `supports_voice` 仍是默认 `False`，框架会自动降级成文字。

**另一个必须知道的点**：适配器的 `[core.audio]` 只控制「入站要不要转写」，
**上游地址/模型/凭据全在 Jarvis 的 `[audio.stt]`/`[audio.tts]`**。
适配器调的是 Jarvis 的 `/v1/audio/transcriptions` 与 `/v1/audio/speech`，
从不直连语音上游。

**多后端 STT（local / openai 降级）目前只在库内部生效**：
`Jarvis-brain` 的 `SttRouter` 已实现并挂到 `Orchestrator`，但
`/v1/audio/transcriptions` 走的是单后端的 `AudioClient`，
`[audio.stt.local]` 在那条路上用不到。见仓库根 README「已知不一致」。

---

## 六、启动与运维

```bash
# 只校验配置，不启动（CI 里应该跑这条）
sudo -u Jarvis env PYTHONPATH=/opt/jarvis-adapter/app \
     /opt/jarvis-adapter/venv/bin/python -m jarvis_adapter.main \
     --config /etc/jarvis-adapter/config.toml --check-config

# 列出发现的插件与启用状态
sudo -u Jarvis env PYTHONPATH=/opt/jarvis-adapter/app \
     /opt/jarvis-adapter/venv/bin/python -m jarvis_adapter.main \
     --config /etc/jarvis-adapter/config.toml --list-plugins

# 启动
sudo systemctl enable --now jarvis-adapter
sudo systemctl status jarvis-adapter --no-pager
sudo journalctl -u jarvis-adapter -f
```

**为什么命令里要带 `PYTHONPATH`**：代码在 `/opt/jarvis-adapter/app`，没有 pip 装进
site-packages（那样重跑 `install.sh` 覆盖的是副本而不是真正被加载的那份，
升级会静默失效）。systemd unit 里已经设了 `Environment=PYTHONPATH=...`，
手动跑命令时要自己带上。

### 6.1 日志

只输出 stdout，由 journald 收（`SyslogIdentifier=jarvis-adapter`）。
每行带插件名前缀：

```
2026-12-04 06:41:13 [INFO] [qq] 处理消息 session=qq:group:123456 reason=被点名 len=42
```

`[core.logging] file` 可以额外写文件，但服务化部署建议留空 ——
轮转交给 journald，不用自己管 logrotate。

### 6.2 健康检查

```bash
# 适配器活着吗
systemctl is-active jarvis-adapter

# 它连的 Jarvis 活着吗
curl -s http://127.0.0.1:8787/v1/health

# 端口在听吗
ss -tlnp | grep -E '6221|8890|8891'
```

适配器启动时会打一条 Jarvis 探活结果。**探活失败不阻止启动** ——
Jarvis 可能比适配器晚起来，首条消息会自然重试。

### 6.3 升级

```bash
cd adapters/core/deploy
sudo ./install.sh                    # 覆盖 $PREFIX/app，保留配置
sudo systemctl restart jarvis-adapter
```

`install.sh` 每次都会清掉 `__pycache__`：不清会让 Python 加载到过期字节码，
升级后的行为和新代码对不上。

---

## 七、常见问题

### Q1: `ModuleNotFoundError: No module named 'jarvis_adapter'`

`-m` 要求包在 `sys.path` 上。cwd 是状态目录不是代码目录，所以要：

```bash
PYTHONPATH=/opt/jarvis-adapter/app /opt/jarvis-adapter/venv/bin/python -m jarvis_adapter.main ...
```

systemd 下已由单元里的 `Environment=PYTHONPATH=` 处理。

### Q2: 插件能发现但没反应

按顺序查：

1. `--list-plugins` 那行有没有 `[已启用]`；
2. 有没有 `[adapters.X]` 但报「没有发现同名插件」（拼写错误）；
3. 群聊里是否 @ 了（默认 `group_respond_all = false`，`require_mention = true`）；
4. `bot_self_id` 是不是写成了机器人自己的号（那会把所有消息都当成自己发的挡掉）。

### Q3: 6221 端口被占用

```bash
ss -tlnp | grep 6221
```

同机跑着 AstrBot 的 OneBot 适配器时只能有一个。停掉另一个，或者改端口
（NapCat 那边也要同步改）。

### Q4: Discord 收得到事件但不回话

九成是 `MESSAGE_CONTENT` 特权 intent 没开。见 4.4。

### Q5: QQ 连上了但一条都没回

1. `messageFormat` 是不是 `array`；
2. 群消息有没有 @（`@` 段在 OneBot 里是独立 segment，插件据此算 `mentions_me`）；
3. 看 `[qq] 跳过消息 ... skip=group_not_mentioned` 这条 DEBUG 日志（要 `level = "DEBUG"`）。

### Q6: 配置改了没生效

配置**只在进程启动时读一次**，不做热重载（`AppConfig` 是 frozen 的）。
改完必须 `systemctl restart jarvis-adapter`。

### Q7: 回复被切成好多条

`max_reply_chars = 1500` 是单段上限，超长回复会按「句末标点 → 逗号 → 字符」
三级切分后按顺序发。要少几条就调大它（注意平台自己的上限：
Discord 2000、Telegram 4096、QQ 侧限制更宽松）。

### Q8: 启动后立刻退出，日志说「没有启用的插件」

`--check-config` 和真实启动都把「0 个插件启用」当成失败（退出码 2）——
一份不接任何平台的配置跑起来也没有意义，CI 里应该是红灯而不是绿灯。

---

## 八、开发

### 8.1 跑测试

```bash
cd adapters/core
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pytest -q
```

当前实测：**923 passed**（27s，25 个测试文件）。

### 8.2 三个端到端验证脚本

不进 pytest（要占端口、要真 WS 或真子进程），人工跑一遍看日志：

```bash
.venv/bin/python scripts/verify_discovery.py   # 三种插件来源与优先级
.venv/bin/python scripts/verify_e2e.py         # 假 OneBot 客户端 → 插件 → 管线 → mock Jarvis
.venv/bin/python scripts/verify_startup.py     # 真启动进程再发 SIGTERM，验证收尾
```

### 8.3 写一个新插件

最小实现只有一个类：

```python
# plugins/myproto/adapter.py
from jarvis_adapter import AdapterPlugin, IncomingMessage, OutgoingMessage


class MyAdapter(AdapterPlugin):
    name = "myproto"        # ^[a-z][a-z0-9_]*$，会进 session_id 与配置节名
    version = "1.0.0"
    description = "我的协议适配器"

    async def start(self) -> None:
        """起连接。不允许阻塞——长时间跑的东西自己 create_task。"""

    async def stop(self) -> None:
        """收尾。必须幂等——框架给 5 秒预算，可能因超时再调一次。"""

    async def send(self, msg: OutgoingMessage) -> None:
        """发一段。失败要抛异常，框架会重试一次。"""

    async def _on_event(self, raw: dict) -> None:
        await self.emit(IncomingMessage(
            platform=self.name,
            channel_id=str(raw["room"]),
            user_id=str(raw["from"]),
            text=raw["text"],
            is_group=raw.get("is_group", False),
            mentions_me=raw.get("to_bot", False),
            is_command=raw["text"].startswith("/"),
            user_name=raw.get("nick", ""),
            message_id=str(raw.get("id", "")),
            raw=raw,
        ))
```

配 `plugin.toml`：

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

放进 `core.plugin_dirs` 指向的目录（默认 `plugins/`，相对配置文件所在目录），
配 `[adapters.myproto] enabled = true` 即可。**不用改框架任何代码。**

插件名在**类定义的那一刻**校验（`__init_subclass__`）：写错大小写会在 import
期就炸，而不是部署到服务器才发现「配置对不上插件」。

### 8.4 加语音回复

插件想发语音，覆盖两个成员：

```python
@property
def supports_voice(self) -> bool:
    return True

async def send_voice(self, msg: OutgoingMessage, audio: bytes) -> None:
    ...
```

不覆盖时框架的默认 `send_voice` 是「降级成文字」，绝不丢消息。

---

## 九、设计要点（为什么这样）

- **插件不兼容 AstrBot 插件**。AstrBot 的插件是「事件处理器 + 命令注册」，
  拿到的是平台原始事件；这里的插件是「连接器」，只负责协议 ↔ `IncomingMessage`。
  两者抽象层次不同，强行兼容会得到一个谁都不好用的中间层。
- **框架不做热重载**。配置 frozen、插件不重载。运行期改配置是最常见的事故源。
- **一条消息处理失败绝不抛回插件的事件循环**。抛出会把整条连接带崩，
  一条脏数据不该导致断线。
- **同一 session 串行、不同 session 并行**。交错的两轮对话会让 Jarvis 的
  会话历史乱掉（用户问「我叫什么」可能答「你没说过」）。
- **发送失败重试一次就放弃后续分段**。用户看到残缺的回答，比看到一条
  「发送失败」更容易误判成模型出错。

更完整的设计取舍见 `../../ADAPTER-FRAMEWORK.md` 与仓库根 `ARCHITECTURE.md`。

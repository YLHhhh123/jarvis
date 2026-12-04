# Jarvis QQ 适配器

> 本目录是 v1 单体实现，已被 adapters/core/jarvis_adapter/builtin/qq/ 取代。
> 保留作为参考，新部署请用插件版。

OneBot v11 **反向 WebSocket** 适配器：把 QQ 消息转发给 Jarvis（Rust 内核）的 HTTP
接口，并把回复发回 QQ。

```
QQ 服务器
   ↕
NapCat / SnowLuma          OneBot v11 实现，WS **客户端**，主动连过来
   ↕  WebSocket（反向 WS）
本适配器                   WS **服务端**，监听 :6221/ws
   ↕  HTTP POST /v1/chat
Jarvis                      Rust 内核
```

## 为什么是「反向」WebSocket

NapCat 不监听端口，它是**客户端**，主动连到配置里写的地址。所以适配器必须是
**服务端**。这就是 OneBot v11 的「反向 WS」模式，也是 AstrBot 现在用的模式——
两者可以直接互换，NapCat 侧一行配置都不用改。

## 目录结构

```
adapters/qq/
├── README.md                 本文
├── requirements.txt          运行期 + 测试依赖
├── pyproject.toml            打包与 pytest 配置
├── config.toml.example       配置模板
├── JARVIS_qq_adapter/
│   ├── __init__.py           包说明与版本号
│   ├── config.py             配置加载（TOML + 环境变量，frozen dataclass）
│   ├── onebot.py             OneBot v11 事件与消息段解析（纯函数）
│   ├── session.py            会话 id 生成（群共享 / 私聊隔离）
│   ├── JARVIS_client.py       Jarvis HTTP 客户端（超时、重试、退避）
│   ├── dispatcher.py         处理判定、并发控制、长回复分段
│   ├── server.py             反向 WS 服务端（继承 aiocqhttp）
│   └── main.py               入口、日志、生命周期
└── tests/
    ├── conftest.py           sys.path 引导
    ├── test_onebot.py        事件解析（68 项中约 30 项）
    ├── test_session.py       会话 id
    ├── test_dispatcher.py    处理判定、并发串行、分段、失败降级
    ├── test_JARVIS_client.py  超时、重试、4xx 不重试（真实本地 HTTP 服务）
    ├── test_server.py        WS 鉴权、事件收发、心跳看门狗、echo 匹配
    ├── test_integration.py   端到端：WS → dispatcher → HTTP → 回包
    └── test_config.py        配置解析与校验
```

## 关键设计

### 1. 为什么用 `aiocqhttp` 而不是自己写 WS 服务端

反向 WS 的难点不在「接一个 websocket」，而在：`echo` 匹配（每个 action 请求带
唯一 echo，回包靠它找回 Future）、`X-Self-ID` / `X-Client-Role` 头语义、多账号
连接隔离、action 超时、断线清理。

`aiocqhttp` 这些都处理好了，AstrBot 生产环境跑的就是它。自建等于把这些坑重踩
一遍，且没有任何收益。所以 `server.py` **继承并覆盖**，只增强三件事：

| 增强 | 原生行为 | 本适配器 |
|---|---|---|
| accessToken | 只认 `Authorization` 头 | 头 + `?access_token=` query |
| 非法 JSON | 静默 continue | 记 warning，**连接保持** |
| 心跳假死 | 无检测 | 看门狗，超时主动 close |

### 2. 会话 id：记忆隔离的唯一开关

| 场景 | session_id | 记忆语义 |
|---|---|---|
| 群聊 | `qq:group:{group_id}` | **整群共享**一份 |
| 私聊 | `qq:private:{user_id}` | **每人独立** |

**为什么这么分：**

- 群里如果按人隔离，bot 就成了「同时和 50 个人各聊各的」。张三说的话李四那段
  上下文里没有，表现出来就是「刚说的事它立刻忘了」——不像群里的一个成员。
- 私聊如果不隔离，A 跟它说的私事会出现在 B 的对话里。这不是体验问题，是事故。

群聊正文还会带发言者前缀，因为 Jarvis 只拿到一个 session_id，没法反查是谁说的：

```
[张三(10001)] 用户说的话
```

`card`（群名片）优先于 `nickname`，都没有才退化成 QQ 号。这样至少在群里能
区分人。

### 3. 并发模型

```
全局 Semaphore(max_concurrency=8)    ← 排队，不拒绝
    └── per-session Lock             ← 同一 session 严格串行
```

**同一 session 必须串行**：用户连发「我叫什么」和「我刚才说了什么」，如果并发
进 Jarvis，第二问可能在第一问写入历史之前就被处理，模型会答「你没说过」。

**不同 session 必须并行**：A 群在等 60 秒长任务时，B 群的私聊不该被堵住。

**全局上限用排队而不是拒绝**：Jarvis 背后只有一块模型，堆到 200 并发只会让所有
人都超时。用户宁可慢一点，也不要收不到回话。

锁表用引用计数清理——跑一个月不会攒下几万个空 `Lock`。

### 4. Jarvis 客户端

- **aiohttp** 而非 httpx：`ClientTimeout` 能把 `connect`（5s）和 `sock_read`
  （180s）拆开，正好对应需求。而且不与 aiocqhttp 内部的 httpx 连接池混在一起，
  排查问题时不互相污染。
- **不用 `total`**：`total` 会把连接+传输+处理全算进去，长任务必然被误杀。
- **重试策略**：只重试传输层失败（连不上/超时）和 5xx。**4xx 一律不重试**——
  字段写错再发 100 次也是 400，只会刷满日志。
- `max_retries=2` = 总共最多 3 次尝试，退避 0.5s / 1s。

### 5. 长回复分段

算法两级：

1. 先按句末标点（`。！？!?；;` + 换行）切句；
2. 再把句子贪心装箱到 `max_reply_chars`（默认 1500）。

单句本身超长时（一整段没标点的英文），在逗号/空格处兜底切分，实在没有才硬切。
**保证每段 ≤ limit，且尽量不切断句子。**

### 6. 处理判定顺序

不可调换，每步的理由不同：

1. `post_type != "message"` → 丢（notice/meta_event 只记日志）
2. `self_id == user_id` → 丢（防自问自答死循环，NapCat 配了
   `reportSelfMessage=false`，这是最后一道保险）
3. 私聊 → 一律处理
4. 群聊 → 只有「被艾特 / 命中前缀 / 开了全量响应」才处理
5. 文本为空 → 丢（纯图片/纯表情不喂给 Jarvis）

第 5 步放最后，是为了让「被艾特了但只发了个表情」的日志原因是 `empty_text`
而不是 `group_not_addressed`——排障时原因要准确。

## 安装

```bash
cd adapters/qq
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

需要 **Python 3.11+**（用 `tomllib`；3.10 及以下需装 `tomli`，requirements 里
已带条件依赖）。

## 配置

```bash
cp config.toml.example config.toml
# 编辑 config.toml，至少填 access_token
```

所有项都能用**环境变量覆盖**（优先级：环境变量 > TOML > 默认值）。推荐把
token 放环境变量，避免落盘：

| 环境变量 | 对应配置 |
|---|---|
| `ADAPTER_BIND` | `server.bind` |
| `ADAPTER_PORT` | `server.port` |
| `ADAPTER_PATH` | `server.path` |
| `ADAPTER_ACCESS_TOKEN` | `server.access_token` |
| `JARVIS_BASE_URL` | `Jarvis.base_url` |
| `JARVIS_TIMEOUT_SECONDS` | `Jarvis.timeout_seconds` |
| `JARVIS_CONNECT_TIMEOUT_SECONDS` | `Jarvis.connect_timeout_seconds` |
| `JARVIS_MAX_RETRIES` | `Jarvis.max_retries` |
| `GROUP_PREFIX` | `behavior.group_prefix` |
| `GROUP_RESPOND_ALL` | `behavior.group_respond_all` |
| `MAX_REPLY_CHARS` | `behavior.max_reply_chars` |
| `MAX_CONCURRENCY` | `behavior.max_concurrency` |
| `HEARTBEAT_TIMEOUT_SECONDS` | `behavior.heartbeat_timeout_seconds` |
| `STRIP_GROUP_PREFIX` | `behavior.strip_group_prefix` |
| `LOG_LEVEL` | `logging.level` |
| `LOG_FILE` | `logging.file` |

检查配置是否生效（不启动服务）：

```bash
.venv/bin/python -m JARVIS_qq_adapter.main --check
```

## 运行

```bash
.venv/bin/python -m JARVIS_qq_adapter.main -c config.toml
```

或装成命令：

```bash
.venv/bin/pip install -e .
.venv/bin/jarvis-qq-adapter -c config.toml
```

启动后日志应该长这样：

```
配置检查通过：bind=0.0.0.0:6221/ws token=set Jarvis=http://127.0.0.1:8787 ...
Jarvis 就绪：ok=True version=0.1.0 model=... persona=main
心跳看门狗已启动 timeout=300s
监听 ws://0.0.0.0:6221/ws （等待 NapCat 主动连接）
NapCat 已连接 self_id=xxxxx role=universal peer=127.0.0.1:5xxxx（当前 1 条连接）
已连接（lifecycle.connect）self_id=xxxxx
```

## 测试

```bash
.venv/bin/pytest -v
```

测试不连生产环境：Jarvis 用本地假 HTTP 服务，NapCat 用 aiohttp WS 客户端扮演。
全部走 127.0.0.1。

## 部署到 `api.example.com`

### 前置：确认端口占用

```bash
ssh ru@api.example.com
sudo ss -tlnp | grep 6221      # 应该看到 AstrBot 占着
systemctl status astrbot --no-pager
```

### 步骤

```bash
# 1. 传代码
rsync -av --exclude .venv --exclude __pycache__ \
  adapters/qq/ ru@api.example.com:~/jarvis-qq-adapter/

# 2. 建虚拟环境
ssh ru@api.example.com
cd ~/jarvis-qq-adapter
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt

# 3. 配置
cp config.toml.example config.toml
$EDITOR config.toml
#   [server] access_token = "YOUR_ONEBOT_ACCESS_TOKEN"   ← 必须与 NapCat 一致
#   [Jarvis]  base_url = "http://127.0.0.1:8787"  ← Jarvis 实际地址
.venv/bin/python -m JARVIS_qq_adapter.main --check

# 4. 停 AstrBot（释放 6221）
sudo systemctl stop astrbot
sudo ss -tlnp | grep 6221      # 应该空了

# 5. 起适配器（先前台跑，看日志）
.venv/bin/python -m JARVIS_qq_adapter.main -c config.toml
```

前台确认这三行出现后再转 systemd：

```
已连接（lifecycle.connect）self_id=...
```

然后在 QQ 里给自己发一条私聊，或在小群里 @ 一下 bot。

### systemd 单元

`/etc/systemd/system/jarvis-qq-adapter.service`：

```ini
[Unit]
Description=Jarvis QQ Adapter (OneBot v11 reverse WS)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ru
WorkingDirectory=/home/YOUR_USER/jarvis-qq-adapter
Environment="ADAPTER_ACCESS_TOKEN=YOUR_ONEBOT_ACCESS_TOKEN"
Environment="JARVIS_BASE_URL=http://127.0.0.1:8787"
Environment="LOG_LEVEL=INFO"
ExecStart=/home/YOUR_USER/jarvis-qq-adapter/.venv/bin/python -m JARVIS_qq_adapter.main -c config.toml
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now jarvis-qq-adapter
journalctl -u jarvis-qq-adapter -f
```

> **注意**：token 写进 `Environment=` 会出现在 `systemctl show` 的输出里。更严格的
> 做法是 `EnvironmentFile=/etc/jarvis-qq-adapter.env`（`chmod 600`，属主 root）。

## 与 AstrBot 共存 / 切换

### A. 临时切换（推荐先这么试）

```bash
# 切到适配器
sudo systemctl stop astrbot
sudo systemctl start jarvis-qq-adapter
journalctl -u jarvis-qq-adapter -f     # 观察 30 秒

# 观察期确认：
#   1. 日志出现 "已连接（lifecycle.connect）"
#   2. 私聊发一条消息能收到回复
#   3. 群里 @ bot 能收到回复
#   4. 不 @ 时 bot 不插嘴

# 不满意就回滚（30 秒内可完成）
sudo systemctl stop jarvis-qq-adapter
sudo systemctl start astrbot
```

**NapCat 侧不需要改任何配置**——端口还是 6221，路径还是 `/ws`，token 还是
`YOUR_ONEBOT_ACCESS_TOKEN`。NapCat 发现连接断了会自动重连，重连到的就是新起来的进程。

切回 AstrBot 的关键：**先停适配器再起 AstrBot**。反过来的话 AstrBot 会因端口被
占用而失败。

### B. 长期并存（两个 bot 同时在线）

NapCat 支持配置多个 `wsClients`，每个都能独立收发。让 AstrBot 留 6221，适配器
用 6222：

1. 改适配器配置：`port = 6222`
2. 改 NapCat `~/napcat22/config/onebot.json`，在 `wsClients` 数组里**追加**一项：

```json
{
  "name": "jarvis-adapter",
  "url": "ws://127.0.0.1:6222/ws",
  "accessToken": "YOUR_ONEBOT_ACCESS_TOKEN",
  "messageFormat": "array",
  "reportSelfMessage": false,
  "heartbeatInterval": 30000,
  "reconnectInterval": 3000
}
```

3. 重启 NapCat（`systemctl restart snowluma` 或对应的服务）
4. 两边同时在线

**并存的代价**：同一条 QQ 消息会**同时**被 AstrBot 和 Jarvis 适配器处理，两个 bot
都会回复。所以并存只适合「迁移期观察」，不适合长期。真要长期并行，得在
NapCat 侧或 QQ 侧做分流（比如只让其中一个响应 @，另一个只响应前缀）。

### C. 彻底切回 AstrBot

```bash
sudo systemctl disable --now jarvis-qq-adapter
sudo systemctl start astrbot
sudo systemctl enable astrbot
```

如果并存时改过 NapCat 的 `onebot.json`，记得把追加的那项删掉再重启 NapCat。

### D. 改 NapCat 配置要动哪些字段

`~/napcat22/config/onebot.json` 的 `wsClients[0]`：

```json
{
  "name": "astrbot",
  "url": "ws://127.0.0.1:6221/ws",        ← 端口不变就不用改
  "accessToken": "YOUR_ONEBOT_ACCESS_TOKEN",      ← 适配器配置里必须填这个
  "messageFormat": "array",               ← 千万别改成 string
  "reportSelfMessage": false,             ← 保持 false，否则 bot 会看到自己
  "heartbeatInterval": 30000              ← 不变
}
```

| 字段 | 什么时候要改 | 说明 |
|---|---|---|
| `url` | 适配器换了端口 | 端口一致就不动。路径必须是 `/ws` |
| `accessToken` | 适配器换了 token | 两边必须**逐字节相同** |
| `messageFormat` | 永远别改 | 必须是 `array`。改成 `string` 后适配器会打警告并按纯文本处理，at/图片全部失效 |
| `reportSelfMessage` | 保持 `false` | 改成 `true` 会让 bot 收到自己发的消息（适配器有兜底判断，但没必要多绕一圈） |
| `role` | 一般是 `Universal` | `Universal` 表示同一条连接既收事件也收 action 回包，这是本适配器期望的模式 |

## 已知限制

1. **单机单实例**：适配器是内存态（session 锁、连接登记、统计）。多副本部署会
   导致同一 session 在两个副本里并行处理，破坏串行保证。要水平扩展得先把锁
   换成 Redis 之类的分布式锁。

2. **不做多模态**：图片/语音/视频只转占位符（`[图片]` 等），不下载、不 OCR、
   不上传。Jarvis 侧拿不到媒体内容。

3. **不做上下文拼接**：`reply` 段只记录被回复的消息 id（`ParsedMessage.
   replied_message_id`），没有把它展开成原文。引用回复时模型看不到被引用的
   那条消息。要做得再调一次 `get_msg`，是一条额外 API 往返。

4. **没有消息去重**：NapCat 在重连窗口内可能重发同一事件。目前没有基于
   `message_id` 的去重表。实际影响很小（重连是秒级），但如果 Jarvis 有计费或
   副作用（写文件、执行命令），需要考虑加一层 LRU 去重。

5. **`message_sent` 只记日志**：`reportSelfMessage=true` 时自己发的会收到，
   适配器忽略它。这意味着如果别的 bot 用同一个 QQ 号发消息，Jarvis 不会知道。

6. **长回复分段不考虑 QQ 的富文本**：每段都是纯 text 段。如果 Jarvis 返回
   markdown 或代码块，QQ 侧会原样显示（不渲染）。

7. **没有 `/v1/health` 的周期性探活**：只在启动时探一次。Jarvis 中途挂掉后
   适配器不会主动告警，只在每次 `chat` 失败时记 error 日志。要监控得靠外部
   日志告警或 Prometheus（本适配器不暴露 metrics 端点）。

8. **群聊里同一个人的连续发言不做合并**：用户连发三条短消息，会触发三次 Jarvis
   调用（串行）。好处是每条都有回复，坏处是 token 消耗和延迟都翻三倍。真实
   场景里可以考虑加 1-2 秒的 debounce 窗口。

9. **`group_respond_all=true` 慎用**：群活跃时会应答每一句，既刷屏又烧 token。
   默认值是 `false`（只响应艾特和前缀）。

10. **aiocqhttp 的 `EventBus` 被绕开**：`server.py` 覆盖了 `_handle_event`，
    直接把原始 dict 交给 dispatcher，不构造 `Event` 对象。这意味着
    `bot.on_message(...)` 这类装饰器注册的 handler **不会生效**。要加自定义
    逻辑，挂在 `AdapterApp._on_event` 里，或者包一层 `Dispatcher`。

## 排障

| 现象 | 检查 |
|---|---|
| 日志只有「监听…」没有「已连接」 | NapCat 是否在跑？`ss -tlnp \| grep 6221` 确认端口；NapCat 的 `onebot.json` 里 url 是否指向本机 |
| 「WebSocket 鉴权失败：header token 不匹配」 | 两边 token 逐字节对比（注意 CRLF、全角字符） |
| 之后立刻断开（403） | token 错，或 `X-Client-Role` 不是 universal/api/event |
| 连接正常但不回话 | `journalctl` 找 `Jarvis 调用失败`；`curl http://127.0.0.1:8787/v1/health` |
| 群里不响应 | 是否 @ 了 bot？或以 `/` 开头？或 `group_respond_all=true`？看 `跳过事件 reason=group_not_addressed` |
| bot 自己跟自己说话 | `reportSelfMessage` 应为 `false`；检查日志里 `reason=self_message` |
| 长回复只发了一段 | 看 `发送失败，放弃后续分段` 的 error 日志，通常是 NapCat 侧风控或消息过长 |
| 连接反复断 | 心跳超时太短（3600s 以内的 NapCat 心跳都正常）；或网络抖动，看 `NapCat 断开` 的存活时长 |

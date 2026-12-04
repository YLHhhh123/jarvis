# Jarvis + Python 适配器 部署指南

> 2026-12-05
> 目标：把 Jarvis（Rust 内核）接到 QQ，替换/并列 AstrBot。

---

## 一、架构

```
QQ 服务器
   ↕
NapCat / SnowLuma        OneBot v11 实现，WebSocket **客户端**
   ↕  反向 WS
Python 适配器             WS **服务端**，监听 6221
   ↕  HTTP
Jarvis (Rust)             POST /v1/chat，监听 8787
   ↕  stdio
执行部                   子进程，跑命令
```

**为什么是「反向 WS」**：NapCat 主动连上来，不是适配器去连它。
这是 OneBot v11 的标准做法，好处是 NapCat 重启后会自动重连。

---

## 二、Jarvis 侧

### 2.1 构建

```bash
# Linux（推荐 musl 静态版，零依赖）
./scripts/build-linux.sh --musl
# 产物：dist/jarvis-linux-musl-x86_64
```

### 2.2 配置 `jarvis.toml`

最小可用配置：

```toml
[llm]
base_url = "http://api.example.com:3000/v1"
api_key = "sk-xxx"
model = "sensenova-6.8-flash-lite"
timeout_seconds = 120
max_retries = 2

[embedding]
base_url = "http://api.example.com:3000/v1"
api_key = "sk-xxx"
model = "nvidia/nemotron-3.5-embed-8b"

[memory]
db_path = "jarvis-data/memory.db"
index_path = "jarvis-data/vector.nxvx"
recall_limit = 8

[persona]
db_path = "jarvis-data/persona.db"
default_persona_id = "main"

[exec]
timeout_seconds = 1800
max_concurrent = 4

[logging]
level = "INFO"
```

### 2.3 导入人格（可选但推荐）

```bash
jarvis persona import main /etc/jarvis/personas/engineer.txt
jarvis persona show main          # 验证完整性
```

不导入也能跑，用的是空人格（AI 没有固定自我设定）。

### 2.4 起服务

```bash
jarvis serve --bind 0.0.0.0:8787 --config /etc/jarvis/jarvis.toml --data-dir /var/lib/jarvis
```

输出：
```
Jarvis HTTP 服务
  监听: http://0.0.0.0:8787
  模型: sensenova-6.8-flash-lite @ http://api.example.com:3000/v1
  人格: main
  执行部: 已连接（并发 4）
  会话: 上限 1000，空闲 120 分钟淘汰
  接口: POST /v1/chat · GET /v1/health · DELETE /v1/session/{id}
```

### 2.5 验证

```bash
curl -s http://127.0.0.1:8787/v1/health
# {"ok":true,"version":"0.1.0","model":"...","persona":"main"}

curl -s -X POST http://127.0.0.1:8787/v1/chat \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"test","text":"你好"}'
# {"reply":"...","executed":false,"task_id":null,"elapsed_ms":1234}
```

---

## 三、适配器侧

### 3.1 安装

```bash
cd /opt/jarvis-qq
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 3.2 配置 `config.toml`

```toml
[server]
bind = "0.0.0.0"
port = 6221
path = "/ws"
access_token = "YOUR_ONEBOT_ACCESS_TOKEN"      # 与 NapCat 配置一致

[jarvis]
base_url = "http://127.0.0.1:8787"
timeout_seconds = 180
max_retries = 2

[behavior]
group_prefix = "/"
group_respond_all = false
max_reply_chars = 1500
max_concurrency = 8

[logging]
level = "INFO"
file = "/var/log/jarvis-qq/adapter.log"
```

### 3.3 起服务

```bash
.venv/bin/python -m jarvis_qq_adapter.main --config config.toml
```

---

## 四、切换：从 AstrBot 换到 Jarvis

**关键前提**：6221 端口只能有一个服务占用。

### 4.1 方案 A：完全替换

```bash
# 1. 停 AstrBot（释放 6221）
sudo systemctl stop astrbot

# 2. 起适配器
cd /opt/jarvis-qq
.venv/bin/python -m jarvis_qq_adapter.main --config config.toml &

# 3. 看日志确认 NapCat 连上了
tail -f /var/log/jarvis-qq/adapter.log
# 应看到：NapCat 已连接（self_id=xxx）
```

**NapCat 不用改配置** —— 它连的还是 `ws://127.0.0.1:6221/ws`，只是对面换了人。

### 4.2 方案 B：并存（推荐先这样试）

改 `~/napcat22/config/onebot.json`，加第二个 wsClient：

```json
{
  "networks": {
    "wsClients": [
      {
        "name": "astrbot",
        "enabled": true,
        "url": "ws://127.0.0.1:6221/ws",
        "accessToken": "YOUR_ONEBOT_ACCESS_TOKEN",
        "messageFormat": "array",
        "role": "Universal"
      },
      {
        "name": "jarvis",
        "enabled": true,
        "url": "ws://127.0.0.1:6231/ws",     ← 换个端口
        "accessToken": "另一个token",
        "messageFormat": "array",
        "role": "Universal"
      }
    ]
  }
}
```

然后适配器监听 6231。

**注意**：两个 bot 会同时响应同一条消息，群里会看到双回复。
只在测试时用，验证通了就切方案 A。

### 4.3 回滚

```bash
# 停适配器
pkill -f jarvis_qq_adapter

# 起 AstrBot
sudo systemctl start astrbot
```

NapCat 会自动重连回 AstrBot，30 秒内恢复。

---

## 五、验证清单

按顺序验，每步都要看到预期结果再往下：

| # | 检查 | 预期 |
|---|---|---|
| 1 | `curl /v1/health` | `ok:true` |
| 2 | `curl POST /v1/chat`（terminal） | 有 `reply` |
| 3 | 适配器日志 | `NapCat 已连接` |
| 4 | QQ 私聊 bot | 收到回复 |
| 5 | QQ 群里 @bot | 收到回复 |
| 6 | QQ 群里不 @ 只说普通话 | **无回复**（正确） |
| 7 | QQ 群里发 `/你好` | 收到回复（前缀触发） |
| 8 | 连续两轮相关提问 | 第二轮记得第一轮 |
| 9 | 私聊 A 和私聊 B | 内容不串 |

**第 6 条最容易判错**：群里不 @ 不回复是**设计如此**（避免刷屏），不是 bug。

---

## 六、常见问题

### Q: 适配器起不来，6221 被占用

```bash
ss -tlnp | grep 6221
# 看是谁占着。如果是 astrbot，先 stop 它
```

### Q: NapCat 连不上，日志里没「已连接」

1. 检查 accessToken 是否一致（NapCat 配置文件 vs 适配器配置）
2. 检查端口：`ss -tlnp | grep 6221` 确认适配器在听
3. 看 NapCat 日志：`~/napcat22/logs/` 下找最近的

### Q: QQ 里发消息没反应

按这个顺序查：
1. 适配器日志有没有收到事件？（没有 → NapCat 没连上）
2. 收到了但没处理？（看日志里的「忽略」原因）
3. 处理了但 Jarvis 报错？（看 `curl` 能不能通）
4. Jarvis 回了但没发出？（看日志里的发送错误）

### Q: 回复很慢

Jarvis 一次对话要调 2-3 次 LLM（判断 + 汇总），每次 1-3 秒。
如果走了执行部还要等命令跑完。

想快可以：
- 换更快的模型
- 调小 `max_tokens`
- 简单问答直接用 `direct_reply`（Jarvis 已经这么做了）

### Q: 记忆不生效

检查：
1. `jarvis.toml` 里 `[memory] db_path` 指向哪里
2. 文件是否存在且有内容
3. 现在用的是关键词召回（子串匹配），同义词查不到。要语义检索得切向量后端。

---

## 七、已知限制

1. **图片不处理** —— 收到图片只记 `[图片]`，不做 OCR/多模态
2. **关键词召回** —— 依赖字面匹配，「服务器怎么登录」查不到「SSH 端口」
3. **会话纯内存** —— Jarvis 重启后所有对话历史丢失（记忆库是持久的）
4. **无鉴权** —— `/v1/chat` 裸奔，只能内网用。要暴露公网必须加反代鉴权
5. **单进程** —— 不能多实例负载均衡（会话在进程内存里）

---

## 八、文件位置

```
/opt/jarvis-qq/                适配器
├── .venv/
├── config.toml
├── jarvis_qq_adapter/
└── tests/

/etc/jarvis/                   Jarvis 配置
├── jarvis.toml
└── personas/

/var/lib/jarvis/               Jarvis 数据
├── jarvis-data/
│   ├── memory.db             记忆库
│   ├── vector.nxvx           向量索引
│   └── persona.db            人格库
└── ...

/var/log/jarvis-qq/            适配器日志
```

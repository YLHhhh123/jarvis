# dsh_relay —— DSH 中转服务

> 由 `astrbot_plugin_dsh_relay` v1.0.0（386 行 Python + 289 行 Node）移植。

## 状态：`complete`

8 个 API 端点、通道隔离、API Key 认证、命令队列、一次性消费 / 非消耗读
两种取结果语义、健康统计、优雅关闭全部实现。

唯一没搬的是控制面板前端（`relay.html`，13 KB 的浏览器页面）—— 它是可选 UI，
不影响中转能力。

## 原插件做什么

在那台机器上托管一个公网可达的 HTTP 中转端点，让手机 / DSH 桌面端 /
任意客户端交换「命令」与「状态」—— 双方都不用暴露入站端口。

**通道模型**：一个 `channel` 就是一个隔离的消息域（名字兼密钥）。

| 端点 | 作用 |
| --- | --- |
| `GET /api/health` | 健康检查 |
| `GET /api/info` | 通道统计 |
| `GET /api/state` | 读状态快照 + **一次性取走**结果 |
| `POST /api/state` | 写状态快照 |
| `GET\|POST /api/command` | 命令入队 |
| `GET /api/poll` | 拉取并**消费**待执行命令 |
| `POST /api/result` | 回报命令结果 |
| `GET /api/result?id=` | 按 id **非消耗式**读单个结果（同步等待用） |
| `GET /` | 手机端控制面板 |

## AstrBot 的什么机制迫使它那样实现

| 现象 | AstrBot 的原因 |
| --- | --- |
| 服务本体是 Node（`relay-server.js`，289 行） | AstrBot 只负责 `asyncio.create_subprocess_exec` 拉起它、写 `relay-config.json`、`SIGTERM` 停掉 |
| HTTP 调用绕了个 `curl` 子进程 | `_http()` 组装 `curl -s -m N -X GET <url> -H "x-api-key: ..."`，`--data-binary @-` 从 stdin 喂 body。只想要「发个请求拿 JSON」，不想管会话生命周期 |
| `initialize()` 里拉子进程、`terminate()` 里杀 | AstrBot 的 `Star` 有这两个生命周期钩子 —— 这是它敢「插件即服务」的前提 |
| 配置靠写 JSON 文件传下去（`RELAY_CONFIG` 环境变量） | 子进程隔了一层，不能传对象 |

## 在 Jarvis 里换成什么

- **服务本体用标准库重写。** `ThreadingHTTPServer` + `threading`，零依赖。
  端点语义逐条对齐，包括两个容易搞错的：
  - `GET /api/poll` **一次性消费**（取完队列就空）
  - `GET /api/result?id=` **非消耗**（可以反复轮询等结果）
- **分层：`RelayStore`（状态+锁）→ `RelayApi`（纯路由）→ HTTP handler。**
  `RelayApi` 不碰 socket，测试直接构造 `RelayRequest` 调它；
  HTTP 层只是把 socket 上的东西搬进 `RelayRequest`。
- **不再起子进程，也没有 curl。** 工具里调 `server.call(...)` 直接在进程内
  走 `RelayApi`。省掉进程创建，错误也从「curl 返回空」变成具体原因。
- **生命周期靠懒启动 + `atexit`。** 宿主 `loader` 只做 `record.cls()`
  无参实例化，没有 AstrBot 的 `initialize` / `terminate` 钩子。
  所以：第一次调工具时 `ensure_started()` 起线程，同时
  `atexit.register(stop)` 保证进程退出时收摊；`Thread(daemon=True)`
  保证不阻塞退出。`stop()` 幂等。
- **端口占用返回人话，不抛异常。** `bind` 失败在 `start()` 里被吞成
  返回字符串 —— 抛出去会让宿主把整条工具调用记成 `panic`，而「端口被占」
  是最常见的、用户自己能修的失败。
- **`allow_reuse_address = False`（`RelayHTTPServer`）。** 这是 Windows 上的坑：
  `HTTPServer` 默认 `SO_REUSEADDR`，允许**两个进程绑同一个端口**（后来的
  劫持），于是「端口被占」不报错，请求随机落到其中一个实例上。
  中转服务只该有一个，显式关掉。
- **`RelayStore` 加锁。** Node 版是单线程事件循环所以没锁；
  这里每个请求一个线程，poll 与 command 并发会丢命令。
- **`GET /` 不再返回控制面板**，改返回端点清单与认证方式。

## 缺什么

| 缺口 | 原因 |
| --- | --- |
| 手机端控制面板（`relay.html`） | 13 KB 前端页面，靠浏览器 JS 工作。本移植只做 API；`relay_help` 工具与 `GET /` 都会说明 |

## 配置

```toml
[config]
port = 8787                 # 原插件默认 8787
api_key = ""                # 留空 = 不认证（通道名即凭据，与原 Node 版语义一致）
host = "0.0.0.0"            # 所有网卡（原 Node 版 server.listen(PORT) 的行为）
default_channel = "dsh-mobile"
```

> 原插件在 `_build_config()` 里写死了一个默认密钥。
> 移植版**默认留空**，由部署方自己填 —— 继承一个公开在源码里的密钥没有意义。

## 9 个工具

| 工具 | 作用 |
| --- | --- |
| `relay_health` | 状态 + 监听地址 + 通道名列表 |
| `relay_status` | 通道明细（队列深度 / 待取结果 / 命令数 / 最后活跃） |
| `relay_command` | 命令入队 |
| `relay_poll` | 拉取并消费（给对端执行者用） |
| `relay_push_result` | 写结果 |
| `relay_result` | 按 id 读结果（非消耗） |
| `relay_state` | 读状态 + 一次性取走结果 |
| `relay_restart` | 停了再起 |
| `relay_help` | 端点清单与认证方式 |

## 测试

75 条。`python -m unittest plugins.dsh_relay.test_main`

**全部进程内 / loopback，不打外部地址。**

- `RelayApi` 纯路由：认证（无 key / 头 / query / header 大小写 / 401 先于通道校验）、
  通道校验（缺失 / query 传入 / 超长 / 隔离）、命令（GET 与 POST / id 递增 /
  cmd 截断 / 坏 JSON / 405）、结果（一次性 vs 非消耗）、状态（写读 / 读走清空）、
  `has_state` 标志、404；
- `RelayStore` 并发：producer + consumer 各 200 次，验证不丢命令；
- 真 socket（`port=0`）：CORS 头、OPTIONS 预检、401、缺通道 400、根路径说明、
  404、重启后仍可访问；
- 生命周期：幂等 stop、未 start 就 stop、端口被占返回人话而不是抛异常；
- 9 个工具的完整闭环；
- 静态断言：代码里无 `subprocess` / `curl` / `relay-server.js`，
  且确实注册了 `atexit`。

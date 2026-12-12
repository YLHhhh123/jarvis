# 平台能力位：执行部直连适配器

> 状态：**已实施 + 已拆分 + v5 宿主能力已接通**（24 个平台动作全部有实现；
> 4 个宿主能力按「谁有能力回答」落到内核或执行部）。
> 上一轮把混在一起的三类拆开；本轮（v5）把宿主能力的实现补上。
> 剩下的缺口见文末「明确缺口」，都已落到可执行的状态表里。

## v5 做了什么（摘要）

| 改动 | 结果 |
| --- | --- |
| 新协议帧 | `HostCall` / `HostResult`（协议 4 → **5**）。方向与 `PlatformCall` 一样是宿主发起，但**到内核就停** |
| 内核侧实现 | `jarvis/src/host_abilities.rs` 的 `KernelHostAbilities`：工具表 / 人格库 / 配置三个数据源 |
| 执行部实现 | `jarvis-exec/src/builtin/media.rs`：媒体下载（路径 / 大小 / 超时三道边界 + 原子写） |
| 宿主侧客户端 | `adapters/plugin-host-py/host_client.py`（照 `platform_client.py` 的结构） |
| 测试 | 新增 **73 条**（Rust 47 + Python 26） |

## 本轮做了什么（摘要）

| 改动 | 结果 |
| --- | --- |
| 拆分 `CATALOG` | `platform_api.CATALOG` **29 → 24**（纯平台动作）；新建 `host_api.py`（4 个宿主能力 + 1 条明确 unsupported） |
| 兼容转发 | `platform_api.call/supports/require/spec/missing_actions/describe_actions` 未命中自动转 `host_api`，**61 个插件零改动** |
| 出站媒体载体 | 新增 `OutgoingMedia`（`data` > `path` > `url` 三个载体），`OutgoingMessage.media` 追加在末尾 |
| 框架层翻译 | 两层拆分：动作名 →（框架翻译表）→ 原生方法名 + 参数 →（平台 `call_action`）→ 平台 |
| 平台动作实现 | QQ 9 / Telegram 8 / 微信 3 + 媒体 2 + 通用 2 = **24 个全部可执行** |
| 测试 | 新增 4 个测试文件，共 **+134 条**（详见「测试」一节） |

## 决策（来自项目负责人）

> 在执行部搭一个分支到适配器部分，让针对适配器的工具执行进行实际调用

**不是**让内核代理转发动作为（我原先提的方案 C），而是：
**执行部新增一个 `adapter` 分支，工具执行时直连适配器**。

## 为什么这个方向更对

`jarvis-exec` 的本职就是「干活」——它已经有 `builtin/local.rs`（本地命令）与
`builtin/mcp/`（MCP 服务）两个执行分支。适配器动作是**同一类东西**：
「把某个动作发出去，拿回结果」。

让内核再代理一层（`/v1/platform/{action}`）是多余的：内核的职责是**决策**，
不是转发。转发是执行部的事。

## 现状（勘察结果）

```
┌─────────────┐   PluginFrame   ┌──────────────┐
│ Rust 内核    │ ←───stdio────→  │ Python 宿主   │
└─────────────┘                 └──────────────┘
      ↑                                  
      │ HTTP /v1/chat                    
      │                                  
┌─────┴───────┐                    ✗ 宿主想发消息，
│ 适配器进程   │                      但没有通道
│ (QQ/TG/…)   │                      
└─────────────┘                      
```

- `platform_api.py` 的 `CATALOG` 已定义 **29 个动作**（拆分后 24 个平台动作），
  改造当时全抛 `PlatformCapabilityMissing`（`UnsupportedPlatformClient` 是默认实现）
- `set_client()` 是注入点，**插件侧零改动**
- `adapters/core/jarvis_adapter/` 有 9 个平台实现，各自能发消息
  （`pipeline.py::_deliver`），但那是**适配器进程内部**的能力
- 缺的不是抽象层，是**实现**，以及一条通往适配器的路径

## 设计

### 一、执行部新增 `builtin/adapter/`

```
crates/jarvis-exec/src/builtin/
  local.rs      已有：本地命令
  mcp/          已有：MCP 服务
  adapter/      新增：适配器动作
    mod.rs
    client.rs   连适配器的传输
    registry.rs 动作注册表（哪个适配器支持哪些动作）
```

### 二、适配器侧：注册「我支持哪些动作」

复用现有的 `/v1/adapter/register`（`adapter_registry.rs`），请求体加一个可选字段：

```rust
pub struct AdapterRegisterRequest {
    // ... 现有字段
    /// 这个适配器支持的动作名（`platform_api.CATALOG` 里的键）。
    /// 空 = 不支持任何动作（老适配器，行为不变）。
    #[serde(default)]
    pub actions: Vec<String>,
}
```

老适配器不填 → `actions` 为空 → 该适配器不可被调用，行为与改造前一致。

### 三、适配器侧：接收动作并执行

新建一个端点（或复用 `/v1/adapter/{id}` 的 POST）：

```
POST /v1/adapter/{adapter_id}/action
{ "action": "message.send_text", "params": { "session_id": "...", "text": "..." } }
→ { "ok": true, "result": {...} } | { "ok": false, "error": "..." }
```

**适配器要实现这个端点**。9 个适配器各自把 `CATALOG` 里的动作映射到已有的
发送/管理函数上（`pipeline.py::_deliver` 之类）。

### 四、Python 宿主侧：注入真实客户端

宿主的 `platform_api.set_client()` 注入一个客户端，它把动作打包成
**工具调用**（或新的帧类型）发给内核/执行部。

**两条路可选**：
- **(a) 走现有工具能力位**：宿主注册 `platform_call` 工具，内部转成执行部的
  adapter 分支。简单，但工具调用有语义开销（要过模型）。
- **(b) 加新的 `PluginFrame::PlatformCall`**：宿主直接发，不经模型。更直接。

**倾向 (b)**：插件调平台动作是**明确意图**，不该绕道模型决策。

### 五、动作分发到哪个适配器

一个会话属于哪个适配器？从 `session_id` 的前缀（`qq:group:123` → `qq`）。
执行部查 `adapter_registry`，找到支持该动作且在线的适配器。

**多个适配器都支持同一动作时**：按 `session_id` 的 platform 前缀选。
没有前缀或不匹配 → 报错（不猜）。

## 不做的事

- **不让内核代理转发** —— 那是执行部的活
- **不给适配器加假实现** —— 不支持的动作继续抛 `PlatformCapabilityMissing`，
  且必须说清「缺什么」+「插件该怎么降级」
- **不动 `CATALOG` 的既有动作名** —— 插件已经按这些名字写了（本轮只**搬走**
  5 个非平台动作，且用转发保住了兼容）

---

## 拆分：三类动作必须分开（本轮核心）

### 为什么必须拆

`CATALOG` 一开始混了三种**实现路径完全不同**的东西：

| 类别 | 动作 | 链路 | 归属 |
| --- | --- | --- | --- |
| **平台动作**（24） | `message.*` / `session.context` / `qq.*` / `telegram.*` / `weixin.*` | 宿主 → 内核 → 执行部 → **适配器** | `platform_api.CATALOG` |
| **宿主能力**（4） | `host.list_commands` / `host.list_personas` / `media.download` / `auth.resolve_tier` | 宿主 → **内核查询** | `host_api.CATALOG` |
| **内核概念**（1） | `command.dispatch_in_group` | **不存在** | `host_api.UNSUPPORTED` |

混在一起的代价是具体的：插件作者按名字调用却看不出背后走哪条路；运维看到
一条 `PlatformCapabilityMissing` 不知道该查适配器还是查宿主配置。

### 拆分前后

| | 拆分前 | 拆分后 |
| --- | --- | --- |
| `platform_api.CATALOG` | 29 | **24**（+1 个新增的 `message.send_file`，实际平台动作净 23 → 24） |
| `host_api.CATALOG` | — | **4** |
| `host_api.UNSUPPORTED` | — | **1** |
| 合计 | 29 | 29 |

### 兼容性：61 个插件一行不改

它们的调用点写的是 `platform_api.call("host.list_commands")`。保住的办法
不是「把名字留在 CATALOG」，而是**转发**：

```text
platform_api.call(action)
   ├─ action 在 CATALOG          → 走平台客户端（原路径，一个字节没变）
   ├─ action 在 host_api 有归属  → 转发 + 记一条 deprecation（每动作只记一次）
   └─ 两边都没有                  → KeyError（与改造前完全一致）
```

`supports` / `require` / `spec` / `missing_actions` / `describe_actions`
全都同一条转发规则。**为什么 `supports` 必须转发**：它是插件的降级决策点
（`if supports("host.list_commands"): 用真实命令表 else: 走内置`）。回 False
会让插件静默走降级分支 —— 功能"能用"但永远拿不到真实数据，且没有报错。

异常类型也保住了：`HostCapabilityMissing` 是 `PlatformCapabilityMissing` 的
**子类**，老的 `except` 照样接住，但它可区分（日志能看出是宿主侧还是平台侧）。

### 两个内核能力怎么办

**`auth.resolve_tier`** —— 设计文档原先假设「内核有 `AdminsConfig` / `tier_ids`
（见 `config_file.rs`）」。**核实结果：不存在。** `crates/jarvis/src/config_file.rs`
里 `admin` 出现 0 次，整个 `crates/jarvis/src` 也没有 `AdminsConfig`。
分级权限只存在于 AstrBot 的插件数据格式里（`account-link` 插件的
`admins_id` + 三级 `tier_ids`）。

所以它实现成**宿主能力**（`host_api.CATALOG`，参数 `user_id`，返回 0-3 的
等级数），落点是「宿主注入一个实现」。在没有注入的部署里它抛
`HostCapabilityMissing` 并说清「等宿主注入」—— **不伪造分级**：猜一个
`0` 会让所有 `require_tier(2)` 的插件永久失效且毫无线索；猜一个 `3` 会让
任何人拿到超管权限。两种都比报错糟。

**`command.dispatch_in_group`** —— **明确 unsupported**。Jarvis 没有命令
分发器：命令不是一等公民，插件是**钩子**（hook）。缺的是「命令注册表 +
前缀解析 + 权限门 + 结果回传」整条链，而它是被**刻意设计掉**的。
异常里直接给出降级路径（改写成钩子，或 `message.send_text` 发结果）。

---

## 实现状态表（24 个平台动作，逐个）

判据：**框架层翻译 + 平台层传输** 两段都通才算 `complete`。
「平台层传输」只有三个适配器有：QQ（OneBot `call_action`）、
Telegram（通用 `POST /bot<token>/<method>`）、iLink（扫码三段）。

### 通用（框架层直接实现，4 个）

| 动作 | 状态 | 平台侧要求 |
| --- | --- | --- |
| `message.send_text` | **complete** | 只要 `send`（9 个平台都有） |
| `session.context` | **complete** | 纯函数，无平台要求 |
| `message.send_image` | **complete** | `supports_media` + `send_media`（QQ / Telegram 已实现） |
| `message.send_file` | **complete** | 同上 |

### QQ（9 个，全部 complete）

| 动作 | 原生 OneBot action | 状态 |
| --- | --- | --- |
| `qq.send_group_at_all` | `send_group_msg`（拼 `at` 段 `qq=all`） | complete |
| `qq.get_group_member_role` | `get_group_member_info` → 投影取 `role` | complete |
| `qq.send_like` | `send_like` | complete |
| `qq.get_stranger_info` | `get_stranger_info` | complete |
| `qq.get_profile_like` | `get_profile_like` | complete |
| `qq.set_qq_avatar` | `set_qq_avatar`（`image → file`） | complete |
| `qq.set_qq_profile` | `set_qq_profile` | complete |
| `qq.set_self_longnick` | `set_self_longnick`（`longnick → longNick`） | complete |
| `qq.set_online_status` | `set_online_status` | complete |

### Telegram（8 个，全部 complete，但媒体载体受限）

| 动作 | Bot API method | 状态 |
| --- | --- | --- |
| `telegram.set_message_reaction` | `setMessageReaction`（空 emoji → `reaction: []` 即撤销） | complete |
| `telegram.send_poll` | `sendPoll`（options 包成 `[{text}]`） | complete |
| `telegram.pin_chat_message` | `pinChatMessage`（`disable_notification: true`） | complete |
| `telegram.unpin_chat_message` | `unpinChatMessage` | complete |
| `telegram.create_forum_topic` | `createForumTopic` | complete |
| `telegram.send_url_button` | `sendMessage` + `inline_keyboard` | complete |
| `telegram.delete_my_commands` | `deleteMyCommands`（`scope: default`） | complete |
| `telegram.set_my_commands` | `setMyCommands`（`scope: default`） | complete |

`message.send_image` / `message.send_file` 在 Telegram 上**只支持 URL / file_id
载体**：本地路径与原始字节会抛 `PlatformCapabilityMissing` 并说明「缺 multipart
上传，而请求层只发 JSON（限流/429/错误翻译都在那一层）」。

### 微信（3 个，全部 complete）

| 动作 | 实现的协议 | 状态 |
| --- | --- | --- |
| `weixin.request_login_qr` | `POST ilink/bot/get_bot_qrcode?bot_type=N` | complete |
| `weixin.poll_login` | `GET ilink/bot/get_qrcode_status?qrcode=...`（长轮询；`confirmed` 时顺手装凭证） | complete |
| `weixin.create_bot` | **协议层没有这个动作** —— 语义是「把扫码得到的凭证装进适配器并热生效」 | complete（限制见下） |

`weixin.create_bot` 的真实约束：iLink 的 bot 凭证**只能来自扫码**（
`poll_login` 的 `confirmed` 结果）。传一个没有 `weixin_oc_token` 的 config
会抛 `ValueError` 并说明原因 —— 伪造一个 bot 是没有凭证的。

### 宿主能力（4 个）与明确不支持（1 个）

**协议 v5 已把四个宿主能力接通。** 落点按「谁有能力回答」分：

| 动作 | 状态 | 落点 | 为什么在那里 |
| --- | --- | --- | --- |
| `host.list_commands` | **complete** | **内核**（`jarvis/src/host_abilities.rs` 的 `KernelHostAbilities::list_commands`，数据源 `ToolRegistry`） | 适配器与执行部都不知道内核注册了什么工具 |
| `host.list_personas` | **complete** | **内核**（同上，`PersonaStore::list_core_ids`） | 人格库由装配层打开，只有它知道路径 |
| `media.download` | **complete** | **执行部**（`jarvis-exec/src/builtin/media.rs`） | 只有它同时有网络与**受约束**的文件系统 |
| `auth.resolve_tier` | **如实报 unsupported** | **内核**（`KernelHostAbilities::resolve_tier`） | 内核没有权限分级系统；见下 |
| `command.dispatch_in_group` | **unsupported（设计如此）** | —— | Jarvis 没有命令分发器；改用钩子表达 |

#### 三条链，一张图

```text
宿主（插件进程）                 内核（jarvis）                    执行部
   │ HostCall(action) ─────────────>│                                │
   │                                ├─ host.list_commands  → ToolRegistry
   │                                ├─ host.list_personas  → PersonaStore
   │                                ├─ auth.resolve_tier   → 配置（或明确报错）
   │                                └─ media.download ───────────────>│ builtin/media.rs
   │<─────────── HostResult ────────│<──── PlatformResultFrame ───────│
```

**`HostCall` 到内核就停。** 它不进执行部 —— 与 `PlatformCall`（v4，宿主 →
内核 → 执行部 → 适配器）是两条不同的路，用两对不同的帧。理由：把宿主能力
塞进 `PlatformCall` 会让执行部必须按 action 名分支，且失败时给出「没有在线
适配器」这种与真实原因无关的错。

`media.download` 是唯一需要执行部的一个，那一次转手由内核完成，宿主看不到。

#### `auth.resolve_tier` 为什么如实报错

**核实结果：Jarvis 没有权限分级系统。** `crates/jarvis/src/config_file.rs` 里
`admin` 出现 **0 次**，整个 `crates/jarvis/src` 没有 `AdminsConfig`。分级权限
只存在于 AstrBot 的插件数据格式里（`account-link` 的 `admins_id` + 三级
`tier_ids`）。

所以正确实现是：**检查配置里有没有可用的管理员信息，没有就报错**。

- 猜 `0` → 所有 `require_tier(2)` 的插件永久失效，且插件作者拿不到线索
  （他会以为是自己传错了 user_id）；
- 猜 `3` → 任何能发消息的人拿到超管。

两种都比一条明确的 `ok=false` 糟。当前实现分两种子情形给出**不同的**原因：

1. 配了 `[server.api_keys]` → `KeysAreNotTiers{n}`：解释「那是**调用方**的
   key，不是**平台用户**」——一个 key 可能服务整个适配器，背后有几百个用户，
   把它当 user_id 比对会让所有经过适配器的用户都变成超管；
2. 没配 → `NotConfigured`：给出「需要先在配置里定义管理员名单」。

`TierSource::Configured(Vec<(user_id, tier)>)` 这个变体已经写好并有测试
（`resolve_tier_uses_configured_list_when_present`），等有人加了 `[admin]`
配置节就能接上 —— 不需要再改读循环。

#### `media.download` 的三道安全边界

| 边界 | 判据 | 挡什么 |
| --- | --- | --- |
| **路径** | `target_path` 的**任何 `..` 组件一律拒绝**（不做「算完再判」）；父目录 `canonicalize` 后必须仍在 `root` 内 | 越界写、符号链接逃逸（`root/link -> /etc`） |
| **大小** | 边下边数，超过 `MAX_MEDIA_BYTES`（16 MiB）立刻中断；先看 `Content-Length` 做快速拒绝 | 磁盘被一个 10 GB 的地址填满 |
| **超时** | 整次下载一个总预算（`DEFAULT_MEDIA_TIMEOUT` 30 秒） | 慢网/挂死的连接 |

另有两处细节：

- **URL 只认 http/https**（`parse_media_url`）。`file://` 配上「下载到沙箱里的
  一个文件」等于给插件一条读任意本地文件的原语；`data:` 同理。
- **原子写**：先写 `<target>.part-<uuid>` 再 `rename`。失败/超时时磁盘上不会
  留一个「看起来能用、其实是半个文件」的缓存；`rename` 也不跟随目标位置上的
  符号链接。

#### 内核怎么拿到 `ToolRegistry` / persona

**加了 `Arc<dyn HostAbilities>` 句柄**（`jarvis-brain/src/plugin/host_abilities.rs`
的 trait，实现是 `jarvis/src/host_abilities.rs` 的 `KernelHostAbilities`）。

为什么不是「`Orchestrator` 提供回调」：

1. **`Orchestrator` 拿不到人格库。** 它只有 `ToolRegistry`；人格库是在
   `jarvis` 的装配阶段打开的（`PersonaStore::open(cfg.persona.db_path)`），
   编排器那一层从来看不见它。让编排器提供回调，就要先把人格库塞给它 ——
   那是为一个只读查询而扩大编排器的依赖面。
2. **它不该是可变回调。** 宿主能力是**装配期定死**的，读循环在
   `tokio::spawn` 里拿一个 `Arc<dyn HostAbilities>` 之后没有任何路径能换掉它。
   这个性质让「谁答宿主能力」只有一个答案。

为什么 `jarvis-brain` 只定义 trait、实现在 `jarvis`：三个数据源分属三层
（`ToolRegistry` 在 brain、`PersonaStore` 在 core、`AppConfig` 在 jarvis）。
把实现放进 brain 会让它反向依赖 `AppConfig` 与 SQLite 打开逻辑 —— 而它现在
连 `jarvis-core` 都是 optional。

---

## 明确缺口（按可执行程度排序）

1. ~~**宿主能力的内核侧端点在不存在**~~ —— **v5 已关闭**。原先设想的补法是
   `GET /v1/commands` / `GET /v1/personas` / `GET /v1/auth/tier?user_id=`，
   实际采用的是**帧**（`HostCall` / `HostResult`）而不是 HTTP 端点。理由：
   发起方是**宿主进程**，它与内核之间本来就有 JSON Lines 通道；让它再走一次
   HTTP（还要处理端口、鉴权、内核未起监听时怎么办）是凭空多一层。
   四个动作现在的落点见上文「宿主能力（4 个）」表。

2. ~~**`media.download` 的落点**~~ —— **v5 已关闭**。选的是「执行部自己做」
   （`jarvis-exec/src/builtin/media.rs`），不是「宿主自己下载」。
   理由：宿主跑在插件沙箱里，让它写 `target_path` 等于给每个插件进程一份
   无约束的文件写权限；而执行部是唯一同时有网络与**受约束**文件系统的层。

3. **Telegram 的 multipart 上传**。要支持本地文件/字节发图，需要给
   `TelegramAPI._post` 加一条 multipart 分支。代价是限流、429 重试、错误翻译
   三段逻辑各多一套。目前明确拒绝并说明原因。

4. **`qq.set_online_status` 的枚举号**。OneBot 的 `status` / `ext_status`
   是客户端定义的数字枚举，不同实现不一致。框架原样透传（不猜映射）——
   插件要自己按目标客户端填值。

5. **`auth.resolve_tier` 没有权威数据源**。见上文：内核无管理员配置。
   `TierSource::Configured` 的落点已写好并有测试，等有人加 `[admin]` 配置节
   就能接上 —— 在那之前它**如实报错**，不伪造分级。

6. **`host.list_personas` 不返回人格正文**。`list_core_ids` 只给 id；取正文要
   逐个人格 `get_core`（几十次 SQL + 每次都重算 sha256）。「列人格」的用途是
   「让插件知道有哪些 id 可选」，正文不属于这个问题的答案。需要正文的场景
   该有另一个动作。

---

## 收益

`partial` 插件的缺口现在是**可分类**的（见 `docs/PLUGIN-STATUS.md`）：
「缺平台动作」这一类基本清零，「缺宿主注入」与「缺能力位」各自有明确清单。
以前混在一起时，读者会以为「平台动作补完了 49 个就都能用了」—— 实际不是。

而且**插件侧一行不用改** —— `platform_api` 的抽象层已经把「我要做什么」
和「怎么调平台」切开了。

---

## 测试（v5 新增 73 条）

| 文件 | 条数 | 钉住什么 |
| --- | --- | --- |
| `crates/jarvis-proto/src/plugin.rs` | 5 | `HostCall` / `HostResult` 的线上形状、缺字段容忍、方向分类、**与平台帧不是同一对帧** |
| `crates/jarvis-brain/src/plugin/host_abilities.rs` | 3 | `HostAbilityOutcome` 的三态（成功 / 失败 / 失败必带原因） |
| `crates/jarvis-brain/src/plugin/remote_hooks.rs` | 7 | `HostCall` **本地处理**（不转执行部）、参数透传、失败原因原样回、无实现时报装配问题、重复 attach 只用第一份、`media.download` 被分流给执行部 |
| `crates/jarvis-brain/tests/py_host_abilities_e2e.rs` | 6 | **真起 Python 宿主**：工具 → 宿主 → 内核 → 宿主 → 工具，断言真实工具清单穿回来；失败原因穿过三层翻译；无实现时立刻失败（不等超时） |
| `crates/jarvis/src/host_abilities.rs` | 14 | 三个本地动作：工具表形状（`cmd-index` 认的五个键）、人格列表 / 读库失败可行动、**`auth.resolve_tier` 不许猜 0 或 3**、配置有 key 时解释「为什么它不是权限源」、`Configured` 变体的语义 |
| `crates/jarvis-exec/src/builtin/media.rs` | 11 | 路径策略（`..` 一律拒、根外绝对路径拒、符号链接复核）、大小上限透传并报两个数字、**路径被拒时一次网络都不发**、原子写无临时文件残留、URL 只认 http/https |
| `adapters/plugin-host-py/tests/test_v5.py` | 26 | 帧形状、注入 / 撤销、超时与写失败、跨线程 `deliver`、四个动作各一轮、**真起子进程**的成功与失败两条链 |
| `adapters/plugin-host-py/plugins/_platform/test_action_status.py` | +2 | 落点契约收紧成「执行部只落 `media.download`」，并断言内核实现了另外三个 |

**三份基线实际输出**

```text
# Rust（全量，不跳过任何测试）
cargo test --workspace
→ 14 组 test result，合计 2253 passed / 0 failed
   （基线 2206，本轮 +47）

# Python 宿主
cd adapters/plugin-host-py && python -m unittest discover -s tests -q
→ Ran 223 tests ... OK      （基线 192，本轮 +31）

# Python 插件（64 个插件的 test_main + _platform 两份契约）
python -m unittest plugins.<64 个>.test_main plugins._platform.test_platform_api plugins._platform.test_action_status
→ Ran 5527 tests ... OK     （基线 5469，本轮 +58：test_action_status +2，
                              _platform 断言口径收紧后其余不变）
```

---

## 优先级（按插件的真实需求统计）

统计 61 个已移植插件的 README，按「有多少插件需要这个动作」排序：

| 动作 | 需求插件数 | 类别 |
| --- | --- | --- |
| `session.context` | **23** | 会话元信息 |
| `message.send_text` | **22** | 发文本 |
| `host.list_commands` | 11 | **不是平台动作**（见下） |
| `message.send_image` | 6 | 发图 |
| `qq.send_like` | 6 | QQ 专属 |

| `command.dispatch_in_group` | 6 | **不是平台动作** |
| `telegram.set_message_reaction` | 4 | TG 专属 |
| `host.list_personas` | 4 | **不是平台动作** |

### 前两个动作就是大半壁江山

`session.context` + `message.send_text` 覆盖 **23 / 22 个插件**。
先做这两个，收益远大于做剩下 27 个。

### 三类动作要分清（**已完成拆分**）

这个统计当初暴露的设计混淆 —— `CATALOG` 里混了三种东西 —— 本轮已经拆开：

1. **平台动作**（要发给适配器执行）→ `platform_api.CATALOG`（24 个）
2. **宿主能力**（宿主自己能答，不必过适配器）→ `host_api.CATALOG`（4 个）
3. **内核概念**（内核自己的概念）→ `host_api.UNSUPPORTED`（1 个，明确不支持）

兼容靠转发保住（见上文「兼容性：61 个插件一行不改」）。**61 个插件的
4974 条测试在本轮改动后全绿**，插件源码零改动。

现在两类目录各回答一个清晰的问题：

- `platform_api.CATALOG` 里的动作 —— **必须有对应平台的适配器在线**；
- `host_api.CATALOG` 里的动作 —— **没有平台也能用**（问的是宿主/内核自己
  知道的事实），缺的只是宿主进程里的一次 `set_client` 注入。

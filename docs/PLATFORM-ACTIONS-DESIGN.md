# 平台能力位：执行部直连适配器

> 状态：**已实施**（`message.send_text` + `session.context` 端到端打通）。
> 其余 27 个动作按第「剩余动作」一节逐个补即可，无需再动架构。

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

- `platform_api.py` 的 `CATALOG` 已定义 **29 个动作**，但全抛
  `PlatformCapabilityMissing`（`UnsupportedPlatformClient` 是默认实现）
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
- **不给适配器加假实现** —— 不支持的动作继续抛 `PlatformCapabilityMissing`
- **不改 `CATALOG` 的既有 29 个动作名** —— 插件已经按这些名字写了

## 剩余动作（不改变架构，逐个补即可）

`message.send_text` 与 `session.context` 已通。剩下 27 个动作分三类：

### 一、纯框架派生（只需在 `actions.PlatformActionHandler` 加一个分支）

不需要任何平台适配器改代码 —— 它们只依赖 `send` / `send_voice`。
`message.send_image` 属这一类（`OutgoingMessage` 已有附件通道），
但需要先确认 `OutgoingMessage` 表达图片的方式（见下节「已知缺口」）。

### 二、平台专属（平台实现 `extra` 里挂一个 async 函数）

| 动作 | 归属 | 平台侧要做的事 |
|---|---|---|
| `qq.send_group_at_all` | QQ | 拼 `at` 段（OneBot `message` 数组里加 `{"type":"at","data":{"qq":"all"}}`），走既有 `send_msg` |
| `qq.get_group_member_role` | QQ | `get_group_member_info`，取 `role` |
| `qq.send_like` / `qq.get_stranger_info` / `qq.get_profile_like` | QQ | OneBot 对应 action |
| `qq.set_qq_avatar` / `set_qq_profile` / `set_self_longnick` / `set_online_status` | QQ | OneBot 对应 action |
| `telegram.*`（8 个） | Telegram | Bot API 对应方法（reaction / poll / pin / forum topic / url button / commands） |
| `weixin.*`（3 个） | 微信 | 扫码登录三段（request QR / poll / create bot） |

**这三类都只是「加一个 async 函数并从 `extra` 挂进去」**，
`PlatformActionHandler.call` 的分派、错误翻译、HTTP 端点、执行部路由
一个字都不用改。

### 三、宿主自身（不进适配器，走 `host.*`）

| 动作 | 归属 |
|---|---|
| `host.list_commands` | Python 宿主自己答（它持有 `Registry`） |
| `host.list_personas` | 同上（或决策部答） |
| `auth.resolve_tier` | 决策部答（它有人格与权限配置） |
| `command.dispatch_in_group` | 决策部答（它才是命令执行者） |
| `media.download` | 执行部本地完成（`local` 后端已有下载能力） |

这一类**不走适配器**，所以它们的 `PlatformCall` 需要一条「不走
adapter 后端」的分支 —— 见下节。

## 已知缺口（下一步要补的两处）

1. **`host.*` / `auth.*` / `command.*` 五类动作没有落点**。
   它们不该进适配器（宿主/决策部自己就能答），但目前的实现里
   `PlatformCall` 一律路由到执行部的 adapter 后端，于是这五个动作会
   得到「没有在线适配器」—— 错误信息是对的（确实没人能做），
   但**落点缺失**。补法：在 `jarvis-exec` 的 `on_platform_call` 里
   **先问本地处理器**（一个 `HashMap<&str, fn>`），未命中再转 adapter。

2. **`message.send_image` 的载体**。`OutgoingMessage` 目前只有
   `text` / `attachments`（后者是入站的 `MediaAttachment`）。
   动作通道要传「图片 URL 或本地路径」，需要确认是复用 `attachments`
   还是给 `OutgoingMessage` 加一个明确的出站媒体字段 —— 这会影响
   9 个平台的 `send` 实现，所以要单独决策。

## 收益

现在 **52 个 `partial` 插件**里约 35 个的缺口是「宿主没有平台调用能力」。
这条路径打通后，它们从「逻辑对但发不出消息」变成「真能用」。

而且**插件侧一行不用改** —— `platform_api` 的抽象层已经把「我要做什么」
和「怎么调平台」切开了。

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

### 三类动作要分清

统计暴露了一个设计上的混淆 —— `CATALOG` 里混了三种东西：

1. **平台动作**（要发给适配器执行）：`message.*` / `qq.*` / `telegram.*` /
   `weixin.*` / `session.context`
2. **宿主能力**（宿主自己能答，不必过适配器）：
   - `host.list_commands` —— 命令表在内核里
   - `host.list_personas` —— 人格库在内核里
   - `host.invoke_tool` —— 工具互调
3. **内核能力**（内核自己的概念）：
   - `auth.resolve_tier` —— 权限分级
   - `command.dispatch_in_group` —— 命令分发器

**这三类的实现路径完全不同。** 平台动作走执行部 → 适配器；宿主能力走
宿主 → 内核的查询帧；内核能力要在内核里加对应接口。

把它们混在一个 `CATALOG` 里已经造成困扰：插件作者按名字调用，却不知道
背后要走哪条路。**建议后续拆分**：

- `platform_api.CATALOG` —— 只留第 1 类
- `host_api.CATALOG` —— 第 2 类
- 第 3 类并入内核已有的接口

这次实施先做第 1 类里的前两个（`message.send_text` / `session.context`），
第 2、3 类留待后续。

# 平台能力位：执行部直连适配器

> 状态：**设计已定，未实施**。先在记忆库之后做。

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

## 收益

现在 **52 个 `partial` 插件**里约 35 个的缺口是「宿主没有平台调用能力」。
这条路径打通后，它们从「逻辑对但发不出消息」变成「真能用」。

而且**插件侧一行不用改** —— `platform_api` 的抽象层已经把「我要做什么」
和「怎么调平台」切开了。

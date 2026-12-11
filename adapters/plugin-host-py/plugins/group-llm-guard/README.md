# group-llm-guard —— 群聊 LLM 开关

> 由 `astrbot_plugin_group_llm_guard` v1.0.0（436 行）移植。
> 状态：**partial**。

## 原插件解决什么问题

按**群**维度控制 AI 要不要参与对话：

- **黑名单模式（默认）**：`disabled_group_ids` 里的群不再触发 AI 对话
- **白名单模式**：仅 `enabled_group_ids` 里的群可以用 AI，其余一律拦截

被拦群里的 `/` 指令默认仍可执行（`allow_command_llm`），拦截提示可自定义或
完全静默。管理员用 `/groullm off|on|mode|status|list` 实时操作。

### 名单条目支持四种形态（精细设计，不是随手写的）

原插件 `_is_group_listed` 拿**五个候选**去比对：

```python
candidates = {
    group_id,
    event.session_id,
    event.unified_msg_origin,
    f"{event.get_platform_name()}:{group_id}",
    f"{event.get_platform_id()}:{group_id}",
}
```

所以名单里填 `123456`、`aiocqhttp:123456`、`qq_official:123456` 或完整 UMO 都能
命中。**理由**：同一个平台可能挂了多个机器人实例，`aiocqhttp:123456` 与
`qq_official:123456` 是不同的会话但群号相同 —— 只按群号匹配会让「只想关掉其中一个
机器人」做不到。

## AstrBot 的什么缺陷迫使它那样实现

1. **群标识得从 `event` 上凑。** AstrBot 没有统一的「会话身份」对象，群号、平台名、
   平台 ID、UMO、session_id 分散在 `event` 的**五个不同属性**上，`_is_group_listed`
   只能把它们全塞进一个 set 去试。这是 `event` 接口碎片化的直接后果。
2. **「这是不是指令」只能从 `activated_handlers` 侧证。** 与 `cmd_llm_guard` 同一个
   坑：拿不到「这条消息是命令」这个事实，只能遍历被激活的处理器，把
   `type(event_filter).__name__ in {"CommandFilter", "CommandGroupFilter"}`
   当判据 —— **用类名字符串比较**，因为过滤器类在插件侧的 import 路径不稳定。
3. **拦截动作是 `event.stop_event()`，天然静默。** 配了 `blocked_reply` 才
   `await event.send(...)` 发一句。所以原插件的「静默拦截」是免费的 —— 它是
   「发不发消息」的选择，不是「发什么内容」的选择。
4. **配置读写在 `ScopedConfig` 里绕一圈。** `_scoped.py` 把根 `AstrBotConfig` 的
   某个子键包成 dict-like 并带 `save_config()` —— 因为「独立插件」与「聚合插件
   `group_admin` 的子模块」两种部署形态共用同一份代码，配置的**层级不同**
   （一个是根，一个是 `config["group_llm_guard"]`）。这层包装纯粹为兼容两种形态。

## 在 Jarvis 里为什么可以换个做法

| | AstrBot | Jarvis |
|---|---|---|
| 群标识来源 | `event.get_group_id()` / `session_id` / UMO / 平台名 / 平台 ID | **没有**。payload 只有 `{"user_text": ...}` |
| 「是不是指令」 | `activated_handlers` 的过滤器类名 | 文本形态（与 `cmd-guard` 同一口径） |
| 拦截动作 | `event.stop_event()`（天然静默） | `Blocked(reason)`（**空 reason 会被内核换成一句话**） |
| 配置 | `ScopedConfig` 包一层 | `plugin.toml` `[config]`，扁平读 |
| 管理命令 | `/groullm off\|on\|mode\|status\|list` | 四个工具 |

判定逻辑与名单存储**原样搬**：`is_group_listed` 的候选集、黑白模式的语义、
「白名单为空则全拦」、指令放行 —— 全是纯逻辑，与 AstrBot 无关。

群标识改为**可选输入**：`resolve_group(payload)` 依次试 `group_id` / `group` /
`chat_id` / `chat` / `session_id` 五个键名，再退到从 `user_text` 里捞群号形态的
数字（`[群 1098173324] 你好` 这种桥接层常见格式）。宿主哪天把群号塞进 payload，
立刻生效，不用改代码。

## ⚠️ 缺什么（这是 partial 的两个原因）

### 1. 宿主不在钩子 payload 里给群标识（硬缺口）

`orchestrator.rs` 两个钩子都只传文本相关字段：

```rust
serde_json::json!({ "user_text": user_text })                 // on_turn_begin
serde_json::json!({ "stage": stage, "messages": [...] })      // on_llm_request
```

没有 `group_id`、没有 `session_id`、没有 sender。后果：

- 黑白名单判定代码**完整**（五候选比对、模式语义、指令放行全部可测、都已测）
- 但它需要群号作输入。宿主不给 → 走 `no_group` 分支
- 默认 `block_when_no_group=false`：**拿不到群号就放行**。理由：没有群号时
  「这个群该不该拦」无从判断，乱拦会让所有会话都不能用 AI，比不拦糟得多
- 想要「全局停机」效果时把 `block_when_no_group` 设 `true`，等价于原插件的
  `scope=all`
- 从消息文本捞群号是**兜底通路**，只在桥接层把群号写进消息时有效，
  不能替代真正的 `group_id`

`group_llm_status` 的 `group_scoped` 字段如实报「这一轮有没有真的拿到群号」。

### 2. 无法静默拦截

```rust
// orchestrator.rs
let reply = if reason.trim().is_empty() {
    "（本轮已被拦下）".to_string()
} else { reason };
```

`Blocked(reason="")` **不是静默**。原插件 `blocked_reply` 留空时一条消息都不发。
本插件只能给一句得体的话：留空时用 `DEFAULT_BLOCKED_REPLY`
（「这个群没有开启 AI 对话。」），并把 `silent_requested` / `silent_supported`
暴露在状态里。

要真静默需要内核新增「拦下且不回复」的结论（如 `HookOutcome::Silent`，
或在 `Blocked` 上加 `silent: bool`）。协议目前没这个位置。

### 3. 名单改动不持久化

宿主不注入可写配置，插件没有回写 `plugin.toml` 的通道。`group_llm_set` /
`group_llm_switch_mode` 改的是**进程内状态**，返回 `persisted: false` 并附说明。
要持久化请手工改 `plugin.toml` 的 `[config]`。

（`feature-toggle` 与本插件的差别：那个用独立 `state.json` 存状态，所以能持久化；
本插件的名单是配置项本身，没有第二份存储。这是刻意的 —— 名单属于部署配置，
不该被运行时改得和 `plugin.toml` 不一致。）

## 判定语义（与原插件逐条对齐）

### 黑名单模式

```
群在 disabled_groups 里 → 检查 allow_command_llm
    allow_command_llm 且是指令 → 放行
    否则 → 拦
群不在名单里 → 放行
```

### 白名单模式

```
群在 enabled_groups 里 → 放行（不看指令）
群不在名单里 → 检查 allow_command_llm
    allow_command_llm 且是指令 → 放行
    否则 → 拦
```

⚠️ **白名单为空 = 所有群都拦**（原插件 README 里明说：「白名单为空，当前所有群的
LLM 聊天均被关闭」）。这条容易被当成 bug，测试里专门锁住了。

## 钩子

| 钩子 | priority | 作用 |
|---|---|---|
| `on_turn_begin` | 25 | 主拦截点，命中则不调模型 |
| `on_llm_request` | 25 | 兜底点 |

两个都挂的理由与原插件一致：前面的钩子可能改写文本（把指令改成普通话或反之），
而换入口进来的请求（OpenAI 兼容层）不经过 `on_turn_begin`。

`priority=25`：排在 `cmd-guard`（5）、`reply-dedup` 标记（10）、`feature-toggle`
（20）之后 —— 群级开关比功能级更「粗」，让它先被更细的判定筛过一遍；
但早于 `cascade-router`（60）与注入类（100），省掉它们的工作。

## 工具

| 工具 | 用途 |
|---|---|
| `group_llm_status` | 不带群号：模式 + 两个名单 + 统计 + `missing[]`；带群号：该群状态与命中形态 |
| `group_llm_set` | `group_id` + `enabled`，按当前模式增删名单 |
| `group_llm_switch_mode` | 查看/切换黑白模式 |
| `group_llm_check` | 判定某群（可带平台名与模拟文本）会不会被拦，返回命中形态 |

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `enabled` | bool | `true` | 总开关 |
| `whitelist_mode` | bool | `false` | `true` = 白名单模式 |
| `disabled_group_ids` | list | `[]` | 黑名单 |
| `enabled_group_ids` | list | `[]` | 白名单 |
| `allow_command_llm` | bool | `true` | 被拦群里的指令放行 |
| `blocked_reply` | str | `""` → 默认人话 | 拦截提示 |
| `block_when_no_group` | bool | `false` | 拿不到群号时是否仍拦（等价 `scope=all`） |
| `log_blocked` | bool | `true` | 拦截日志走 stderr |

## 与原插件的差异（如实记录）

| 项 | 原插件 | 本插件 |
|---|---|---|
| 群标识 | `event` 五属性拼凑 | payload 五个可选键 + 文本捞取；**通常拿不到** |
| 候选集 | 5 个（含 `session_id` / UMO） | 3 个（群号 / 平台名:群号 / 平台ID:群号）—— 另两个宿主不提供 |
| 指令判定 | `activated_handlers` 类名 | 文本前缀（与 `cmd-guard` 一致） |
| 静默拦截 | 支持（不发消息） | **不支持** |
| 写操作权限 | `PermissionType.ADMIN` | **无** —— 缺用户身份 |
| 名单持久化 | `ScopedConfig.save_config()` 写回配置 | **不持久化**，返回 `persisted: false` |
| 命令组 `/groullm` + 5 个子命令 | 4 个工具 |

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.group-llm-guard.test_main -v
```

63 条，覆盖：名单归一化（负数 chat_id / 分隔符 / 去重）、模式归一化六种写法、
候选集生成、`is_group_listed`（纯群号 / 平台前缀命中 / **错平台不命中** / 空名单）、
黑白模式判定（含**白名单为空全拦**）、群号文本捞取（前缀格式 / 负数 / 4 位数不算）、
`resolve_group` 五键优先级 + 文本兜底 + `messages` 兜底 + 无群上下文、指令判定、
`judge` 十项（黑/白 / 指令放行 / 不允许时拦 / `messages` 里识别 / **无群默认放行** /
`block_when_no_group` 拦截 / 停用 / 平台特定名单）、两级钩子独立工作 + 双阶段计数 +
文本捞取通路上钩子、四个工具（含 `persisted: false` 的诚实性）、无网络依赖。

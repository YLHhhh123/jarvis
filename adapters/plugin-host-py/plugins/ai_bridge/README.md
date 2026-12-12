# ai_bridge —— AI 插件调用桥

> 由 `astrbot_plugin_ai_bridge` v1.0.0（515 行）移植。
> 状态：**partial**。

## 原插件做什么

用户不发指令，AI 自己决定「这时候该调某个插件」：

```
用户：帮我看看家里几度
AI  （调 invoke_plugin_command(command="客厅温度", args="")）
     ← 客厅 26.4℃
AI：家里客厅现在 26.4℃。
```

四个工具：

| 工具 | 作用 |
|---|---|
| `invoke_plugin_command` | 执行一条插件命令，返回文本输出 |
| `list_plugin_commands` | 列出当前可调用的命令 |
| `invoke_plugin_tool` | 调其他插件的 LLM 工具（兜底 `require_tier` 包装等场景） |
| `list_plugin_tools` | 列出可调用的工具 |

外加一份 `DANGEROUS_COMMANDS` 黑名单（52 条：禁言/踢人/拉黑/重启/删文件/插件管理/
权限变更……），默认禁止，可用 `allowed_commands` 显式放行；`run_as_bot` 决定
「以机器人身份执行（绕过发送者权限校验）」还是「按发送者权限」。

## 原插件的核心：一段分发循环

```python
for handler in star_handlers_registry.get_handlers_by_event_type(EventType.AdapterMessageEvent):
    has_cmd = any(isinstance(f, CommandFilter) for f in handler.event_filters)
    ...
    for f in handler.event_filters:
        if not f.filter(inv_ev, config):
            passed = False; break
    result = handler.handler(inv_ev, **params)
```

配套的 `_InvokeEvent` 是个**包装器**：只覆盖 `message_str` 与
`is_at_or_wake_command`，其余 `__getattr__` 透传给原事件 —— 于是 `event.send()` /
`get_sender_id()` / `unified_msg_origin` 全都还是真事件。`run_as_bot` 就是覆盖
`is_admin()` 让它返回 `True`。

返回形态三种都要吃：async generator（逐条取文本）/ awaitable / 普通值；
`_result_text()` 再从 `MessageEventResult` 的组件链里抽 `text`。

## Jarvis 缺的正是那个「命令分发器」

**上面那套在 Jarvis 里一个都没有**：没有 handler 注册表、没有 `CommandFilter`、
没有 `event_filters.filter()`、也没有能跑这些 handler 的调度器、更没有可以包装的
`event` 对象。

`platform_api` 里最接近的是 `command.dispatch_in_group(group_id, command_text)` ——
它确实在 `CATALOG` 里，但：

1. **需要适配器实现**（动作登记了，客户端默认 `UnsupportedPlatformClient` 一律抛）；
2. 返回的是「该命令产生的文本结果」，不是 `MessageEventResult` 组件链；
3. **`group_id` 必填**，私聊没有等价通道。

## 三条缺口（逐个说清，不糊过去）

### 1. 命令分发器

`invoke_plugin_command` 先查 `platform_api.supports("command.dispatch_in_group")`，
不支持就返回：

```json
{"ok": false,
 "error_kind": "platform_capability_missing",
 "action": "command.dispatch_in_group",
 "in_catalog": true,
 "required_params": ["group_id", "command_text"],
 "requested_identity": "bot"}
```

**不假装执行成功**。缺的是适配器侧的实现，不是动作目录的登记。

### 2. 工具互调

`platform_api.CATALOG` 里**没有** `host.invoke_tool` 这个动作。所以
`invoke_plugin_tool` 一律返回 `error_kind="no_tool_dispatch_action"`，
并说明一件重要的事：

> **Jarvis 的工具表本来就是共享的** —— 各插件自己 `@tool` 注册，模型在同一次
> 对话里就看到了全部工具名，可以直接按名字调，**不需要一层转发桥**。
> 原插件的 `invoke_plugin_tool` 存在是因为 AstrBot 的工具需要 `ContextWrapper`
> 与 event，而某些用 `require_tier` 包装过的 async generator 工具**没被自动
> 加进 AI 工具列表**，只能靠桥兜底。Jarvis 没有那个缺陷。

`list_plugin_tools` 同理，返回 `no_tool_catalog_action` 并附 `workaround`。

### 3. 权限旁路（`run_as_bot`）

原插件靠覆盖 `is_admin()` 实现「以机器人身份执行」。Jarvis 的
`command.dispatch_in_group` 参数里**没有身份字段** —— 身份由适配器决定。

所以本插件把这件事**转成配置 + 说明**，而不是假装做到了：

- `run_as_bot=true` 时，`dispatch_command()` 的返回里带一条 `warning`：
  「`run_as_bot` 只是本插件的**身份诉求**；`command.dispatch_in_group` 的参数里
  没有身份字段，实际身份由适配器决定」；
- `ai_bridge_status` 的 `capability_gap.permission_bypass` 同样这么写。

## 真正完整的那部分

| 能力 | 状态 | 依据 |
|---|---|---|
| 命令表发现 | **完整** | `host.list_commands` 在 CATALOG 里，真调 |
| 顶层名归并（含 `parent`） | **完整** | 纯逻辑，可单测 |
| 危险命令判定（52 条） | **完整** | 一字未改 |
| 黑名单 / 白名单 / 两种模式 | **完整** | 原文 `_is_allowed` 三条逐条照抄 |
| 参数校验（`args` 必须是 JSON 对象） | **完整** | |
| 超时（`max_exec_time`） | **完整** | `asyncio.wait_for` |
| 文本抽取（三种返回形状） | **完整** | `extract_text()` |
| 跨组命令执行 | **partial** | 缺适配器实现 |
| 工具互调 | **partial** | CATALOG 里没动作 |
| 身份旁路 | **partial** | 参数里没身份字段 |

### 顶层名归并的一个细节

原插件 `_build_command_index` 用 `name.split(" ", 1)[0]` 建索引。但
`{"name": "禁言", "parent": "群管"}` 在 AstrBot 里的**完整名**是
`群管 禁言`，顶层名是 `群管`。直接拿 `name` 会得到 `禁言`，与
`get_complete_command_names()` 返回的东西不一致。

本插件先拼完整名（`parent` + `name` / `parent` + `alias`），再取顶层名 ——
这样 `禁言` 与 `闭嘴` 都归到 `群管` 桶里，和原文索引的形状对得上。
记录里额外保存 `full_name`，调用方需要精确名时能拿到。

## 工具清单（5 个）

| 工具 | 参数 | 说明 |
|---|---|---|
| `list_plugin_commands` | — | 可调用命令（已过滤）+ **被挡下的及原因** |
| `invoke_plugin_command` | `command`*, `args`*, `group_id`* | 跨组执行 |
| `list_plugin_tools` | — | **如实报缺**：`no_tool_catalog_action` |
| `invoke_plugin_tool` | `tool_name`*, `args` | 校验参数后**如实报缺**：`no_tool_dispatch_action` |
| `ai_bridge_status` | — | 命令数 / 被挡原因 / 三个动作的可用性 / 缺口自述 |

失败统一 `error_kind`：`unknown_command` / `command_not_allowed` /
`group_id_required` / `platform_capability_missing` / `timeout` /
`dispatch_failed` / `missing_command` / `disabled` / `no_tool_catalog_action` /
`no_tool_dispatch_action` / `bad_args_json` / `bad_args_type` /
`missing_tool_name`。

失败也是**正常回答**（`ToolResult.ok=false`）：模型要能看到「试过了但没成」，
据此换个说法回用户，而不是等协议超时。

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | |
| `mode` | `blocklist` | `blocklist`（默认放行）/ `allowlist`（只有白名单） |
| `allowed_commands` | `""` | 可覆盖危险命令黑名单 |
| `blocked_commands` | `""` | 与内置危险表叠加 |
| `run_as_bot` | `true` | 只是身份诉求（见缺口 3） |
| `max_exec_time` | `30` | 夹 5–300 |
| `include_aliases` | `false` | 别名是否也算可调用命令 |
| `index_ttl_sec` | `30` | 命令表缓存过期；0 = 每次都刷 |
| `log_enabled` | `false` | |

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.ai_bridge.test_main -v
```

67 条，不联网（`RecordingClient` 只记调用）：

- 纯逻辑：`top_name`、`index_commands`（含 `parent` 折叠到顶层、禁用跳过）、
  `is_allowed` 六种组合（危险/白名单覆盖/黑名单/两种模式/全名匹配）、
  `extract_text` 六种形状；
- 命令表：不支持客户端 / 有命令 / 裸数组 / 客户端抛异常 / 非数组 /
  `index_ttl` 的两种行为；
- 分发：未知命令 / 不允许 / 缺 `group_id` / 缺动作 / **成功（带文本 / 无文本 /
  组件数组）** / `run_as_bot` 警告的有无 / 超时 / 客户端抛异常 /
  `supports` 说支持但 `call` 抛 `PlatformCapabilityMissing`；
- 缺口：`list_plugin_tools` / `invoke_plugin_tool`（含参数校验）/ `ai_bridge_status`
  的 `capability_gap` 四项；
- 形状：工具 5 个、清单、**`command.dispatch_in_group` 真的在 CATALOG 里**、
  **`host.invoke_tool` 真的不在**（钉住缺口：哪天宿主补了，这条会红）。

## 缺什么（partial 的具体内容）

1. **命令分发器** —— `command.dispatch_in_group` 缺适配器实现；
2. **工具互调动作** —— CATALOG 里没有 `host.invoke_tool`（虽然 Jarvis 的工具表
   本来就共享，实际不需要这层）；
3. **身份旁路** —— `command.dispatch_in_group` 没有身份参数，`run_as_bot` 只能
   是诉求；
4. **私聊执行** —— `group_id` 必填，私聊无等价动作。

## 踩过的坑

1. **`parent` 折叠算错了。** 第一版 `index_commands` 直接拿 `name` 取顶层名，
   于是 `{"name": "禁言", "parent": "群管"}` 被归到 `禁言` 而不是 `群管`，
   与原文 `get_complete_command_names()` 的形状不一致。改成先拼完整名。
2. **`include_aliases` 的语义。** 原文这个开关控制「别名是否也算可调用命令」，
   而索引本身**总是**把别名放进去（否则 `invoke_plugin_command("点播")` 找不到）。
   第一版把它放在 `index_commands` 里，等于把索引与可见性混成一件事。
3. **`DANGEROUS_COMMANDS` 数了 52 条不是 55。** 原文那个集合手工敲的，我第一版
   凭印象写了 55。逐条对着源码数出来是 52，测试钉住这个数字。
4. **测「`supports` 说支持、`call` 却抛缺能力」不能用 `RecordingClient`。**
   它对「支持但没给 results」的动作返回 `None`（成功），不是抛
   `PlatformCapabilityMissing`。要手写一个 `HalfClient`。

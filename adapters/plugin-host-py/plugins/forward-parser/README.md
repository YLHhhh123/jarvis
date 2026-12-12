# forward-parser —— 转发聊天记录解析

> 由 `astrbot_plugin_forward_parser` v2.1.0（653 行）移植。
> 状态：**partial** —— **仍缺** `message.get_forward`（目录里没有这个动作）。

## 原插件做什么

QQ 的「合并转发消息」在 AI 眼里只是一个 `[转发消息]` 占位符，于是模型反问
用户「能说说转发的什么内容吗」。原插件把这条链路补上：

```
/解析转发 [摘要条数]     （别名 /转发解析 /解析聊天记录）
```

输出四件事：

1. **参与人列表**：按时间序，含每人条数；
2. **对话发起人**：转发记录里第一条消息的发送者（时间最早 = 谁先开口）；
3. **发起人是否在记录里**：记录是否完整；
4. **转发者是否在记录里**：把记录转发给机器人的那个人，有没有出现在记录中。

然后把整段记录注入紧随的 LLM 请求（带 TTL，默认 10 分钟），AI 直接读到全文。

```
📋 转发记录解析：共 4 条消息（11-15 06:13 ~ 11-15 06:16）
👥 参与人（2 人）：
  1. 小明（1001）：2 条 👈 发起人
  2. 小红（1002）：2 条
💬 对话发起人：小明（1001）—— 转发记录中第一条消息的发送者
✅ 发起人在记录中：是（2 条发言）
ℹ️ 转发者 小明 在记录中：是
--- 内容摘要（前 2 条）---
[06:13] 小明: 有人会修路由器吗
[06:14] 小红: 先看看是不是网线松了
```

## v2 重写的那段历史（为什么触发决策要那样写）

v1 的触发门是「非 @ 即退 / 有字即退」，把 QQ 真实报文全挡死了 ——
**675 次触发，0 次成功**，而且因为都是静默 `return`，长时间查不出原因。

v2 的应对是把判定改成**可解释的**：

- 拆成 `skip` / `report` / `silent_inject` 三种动作；
- 每个 `skip` 都必须能说出**为什么**跳过（`decide_ex` 返回 `(动作, 原因)`）；
- 「@机器人 + 普通文字 + 转发」不再放弃，而是**静默注入**（不回话，把记录塞进
  紧随的 LLM 请求），这样 AI 不会反问「转发的什么」。

这三条在这里**全部照搬**（`decide_action()` 返回 `(动作, 原因)`，判定顺序一字未改）。

## Jarvis 里怎么移植

| 原实现 | 这里 | 说明 |
|---|---|---|
| `collector.collect_nodes(event)` | **平台缺口** | 见下 |
| `analyzer.analyze()` | `analyze()`，输出行**逐字一致** | 纯函数 |
| `injector.build_text()` | `build_forward_block()`，`<system_reminder>` / BEGIN / END 标记**逐字一致** | |
| `ContextInjector`（TTL） | `ForwardStash`，时钟可注入 | 工具 `forward_collect_status` 能看到 `evicted` |
| `@filter.on_llm_request(priority=-150)` 拼 `system_prompt` | 同名钩子，`priority=-150`，拼第一条 system 消息 | 没有 system 就插一条 |
| `trigger.decide_ex()` | `decide_action()` | 判定表逐条照抄 |
| `GroupContextArchiver` | `archive_records()` | 默认关闭（原插件也默认 false） |
| `/解析转发` 命令 | `forward_parse` 工具 | 内核 v3 只有 `ToolCall` |

### 会话键怎么取

原实现用 `event.unified_msg_origin`。Jarvis 的 payload 带 `ident`，取值优先级：

1. `ident.session_id`（适配器侧的稳定会话 id）；
2. `ident.sender_id`（私聊场景常见）；
3. **都没有 → 不注入**。

第 3 条是刻意的：**绝不编一个键**。编出来的键会让所有会话的转发记录挤在同一个
槽位里，症状是「A 群的转发记录出现在 B 群的对话里」—— 比不注入糟得多
（`PLUGIN-HOOKS.md` 也写了：键缺席表示「不知道」，不是空字符串）。

## 平台缺口（partial 的唯一原因）

**Jarvis 没有「拉转发消息节点」这个动作。**

`platform_api.CATALOG` 有 `session.context` / `message.send_text` / `qq.*` /
`telegram.*` 等 30 个动作，但**没有** `message.get_forward` 这类读取历史消息或
拉取转发节点的动作。而且 `CATALOG` 是宿主的契约，插件无权往里加（`spec()` 对
未登记动作直接 `KeyError`，这正是那道闸）。

所以：

- `forward_collect_status` 工具会如实回答：
  `{"platform_action": "message.get_forward", "catalog_has_action": false,
    "collect_available": false, "note": "…插件无权往宿主的动作目录里加东西…"}`；
- 插件**不伪造节点、不返回空成功**；
- 有一条测试专门钉住这个事实（`test_missing_action_not_in_catalog`）：
  哪天宿主补上了这个动作，那条测试会红，提醒把 partial 标记去掉。

要真正接通，宿主得做两件事：

1. 往 `platform_api.CATALOG` 加 `message.get_forward(chat_id, message_id) -> nodes[]`；
2. 在适配器侧实现它（OneBot 就是 `call_action("get_forward_msg", ...)`）。

### 但分析与注入是完整的

只要调用方把节点交进来，剩下的全部可用：

```json
{"nodes": [
  {"sender_id": "1001", "nickname": "小明", "time": 1700000000, "text": "有人会修路由器吗"},
  {"sender_id": "1002", "nickname": "小红", "time": 1700000060, "text": "先看看是不是网线松了"}
]}
```

- 参与人 / 发起人 / 摘要 / 转发者是否在记录里 —— 全部算出；
- `forward_parse` 会把整理好的块**真的暂存**进会话上下文，紧接的
  `on_llm_request` **真的改 `messages`**（有测试钉住这条）；
- OneBot 原样结构（`sender` + `message` 段落数组）也认，非文本段落折成
  `[图片]` / `[表情]` / `[At:42]` 等占位（与原文一致）。

## 工具清单（5 个）

| 工具 | 参数 | 说明 |
|---|---|---|
| `forward_parse` | `nodes`*, `forwarder_id`, `forwarder_name`, `summary_lines`, `stash` | 解析 + （可选）暂存 |
| `forward_inject_text` | `nodes`*, `max_messages` | 只生成注入块，不动会话状态 |
| `forward_trigger_decide` | `has_forward`*, `plain`, `is_at_or_wake`, `is_private`, `mode` | 返回 `skip`/`report`/`silent_inject` + 原因 |
| `forward_collect_status` | — | 缺口自检 + TTL/注入统计 |
| `forward_archive` | `group_id`*, `nodes`* | 写 `<archive_dir>/<group_id>.jsonl` |

`group_id` 有白名单校验（`[0-9A-Za-z_-]{1,64}`）—— 归档路径是拼出来的，
不校验就等于给了一条路径穿越。

失败统一带 `error_kind`：`no_nodes` / `empty_record` / `archive_disabled` /
`bad_group_id`。

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 默认 | 说明 |
|---|---|---|
| `auto_parse` | `true` | 自动解析总开关 |
| `summary_lines` | `5` | 摘要条数，夹 1–20 |
| `max_messages` | `60` | 单次显示上限，夹 10–200 |
| `enable_context_injection` | `true` | 是否注入 |
| `context_ttl_minutes` | `10` | TTL，夹 1–1440 |
| `max_inject_messages` | `50` | 注入条数上限，夹 5–200 |
| `trigger_mode` | `at_or_private` | `at_or_private` / `all` / `private_only` |
| `silent_inject` | `true` | 带文字转发时静默注入 |
| `archive_dir` | `""` | 归档目录；空 = 不归档 |
| `log_enabled` | `false` | 详细日志（stderr） |

## 缺什么（partial 的具体内容）

1. **自动收集节点** —— 需要宿主扩 `platform_api.CATALOG` 加 `message.get_forward`；
2. **自动触发** —— 原插件的 `@filter.platform_adapter_type` + `event_message_type`
   是「每条消息都过一遍」的钩子。Jarvis 的 `on_turn_begin` 能拿到 `user_text`
   与 `ident`，但**拿不到消息链**，所以看不到「有没有转发组件」，
   也就无法自己判断 `has_forward`。这一条与 (1) 是同一个根因：都需要「读消息的
   结构」，而宿主只给了文本。`forward_trigger_decide` 因此是**纯判定**，要调用方
   把 `has_forward` 告诉它。
3. **主动推通知** —— 无出站通道（与其它插件同）。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.forward-parser.test_main -v
```

74 条，**不联网**（本插件根本不联网）：

- 节点归一化三种形状 + 段落占位符 + JSON 字符串入参 + 丢弃下标；
- 排序（稳定性 / 无时间不排 / 不改入参）、参与人统计、分析输出行、摘要截断；
- 注入块标记 / 省略提示 / 条数夹紧；
- 触发决策表 11 条（含「命令消息优先跳过」这条门序）；
- `ForwardStash` 的 TTL（假时钟）、`prune`、`drop`；
- 钩子：注入进已有 system / 插新 system / 无 ident 不注入 / 空 messages 不改 /
  过期不注入 / `sender_id` 兜底；
- 工具 5 个全覆盖 + 归档拒绝坏 `group_id`；
- 形状：清单 id/能力位、钩子优先级 `-150`、**缺口仍然存在**。

## 踩过的坑

1. **`unsupported_platform()` 不是上下文管理器。** `plugin_test_support` 里那个
   函数返回 `None`（它只调 `reset_client()`），写成 `with unsupported_platform():`
   会 `TypeError`。直接调 `platform_api.reset_client()`。
2. **`PLUGIN_ID` 用下划线还是连字符。** 目录名 `forward-parser`，第一版把
   `PLUGIN_ID` 写成 `forward_parser`，`plugin.toml` 的 `id` 是 `forward-parser`，
   于是清单与代码对不上。统一成连字符（与目录名、`plugin.toml` 一致）——
   宿主用 `_sanitize()` 处理模块名，连字符不影响加载。
3. **`note` 里手写动作名会与常量脱节。** 第一版 `note` 里写「没有拉转发节点的
   动作」，测试断言 `message.get_forward` 找不到。改成 f-string 把
   `MISSING_PLATFORM_ACTION` 拼进去 —— 常量只有一个来源。

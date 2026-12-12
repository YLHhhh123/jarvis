# cmd-index —— 指令索引层

> 由 `astrbot_plugin_cmd_index` v1.0.0（581 行）移植。
> 状态：**partial**。

## 原插件解决什么问题

一条命令执行完，用户还会收到一段莫名其妙的 AI 回复。根因在 AstrBot 内核
`pipeline/process_stage/stage.py:56-66`：

```python
if not event._has_send_oper and event.is_at_or_wake_command and not event.call_llm:
    async for _ in self.agent_sub_stage.process(event):   # ← 默认 LLM 请求
        yield
```

`event._has_send_oper` **只在 `event.send()` / `send_streaming()` 被调用时**置位。
用 `bot.api.call_action("send_group_msg", ...)` 直发消息的命令（典型：需要拿
`message_id` 做后续关联，比如给消息贴表情、点赞）不会置位 → 内核认为「这条命令
什么都没输出」→ 把命令文本（唤醒前缀已剥）再走一遍默认 LLM。

### 既有两套兜底各有盲区（原文的评估表）

| 机制 | 盲区 |
|---|---|
| `wakepro.block_prefix_llm` | ① 只覆盖「以唤醒前缀开头」的消息；② 命令集合只取 `command_name`，**漏掉 alias 与父组前缀** |
| `cmd_llm_guard` | 依赖 `event.extra["activated_handlers"]`，而带 `CommandGroupFilter` 的 handler **不进该列表** |

`cmd_index` 的解法是**用注册表索引**：数据源是
`CommandFilter / CommandGroupFilter.get_complete_command_names()`（自带别名与父组
前缀），匹配语义与内核 `CommandFilter.filter()` 严格对齐。

## 与 `plugins/cmd-guard` 的分工（DECISIONS 反例 1 的那一对）

两者都「拦命令消息」，判定依据完全不同：

| | `cmd-guard` | `cmd-index`（本插件） |
|---|---|---|
| 依据 | **文本形态**：首字符是前缀（`/ ! #`），或首词在配置的指令名清单里 | **命令索引**：命令全名（含别名与父组前缀）精确匹配 |
| 覆盖 | 任意前缀形态，**不需要知道有哪些命令** | 只有**已注册**的命令；`/未知` 不算命中 |
| 盲区 | 无前缀裸命令要靠配置列举 | 不在索引里的前缀命令识别不到 |
| 原文 | `astrbot_plugin_cmd_llm_guard`（122 行） | `astrbot_plugin_cmd_index`（581 行） |

`DECISIONS.md` 第四节的反例 1 正是这一对，结论是「不同问题，都要做」。
所以本插件**不重复实现前缀判定**，也不在 `mode=either` 时去猜前缀。

## AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `star_handlers_registry`（全局 handler 表） | 遍历它、按 `EventType.AdapterMessageEvent` 过滤、再认 `CommandFilter` |
| `flt.get_complete_command_names()` | 别名与父组前缀的唯一来源 |
| `on_plugin_loaded` / `on_plugin_unloaded` | 只**置脏**（`_sig_len = -1`），重建推迟到首次使用 —— 否则启动期每个插件加载都全量遍历一次 |
| `on_astrbot_loaded` | 全量重建一次 |
| WebUI 改命令名不改变注册表长度 | 只能靠**时间兜底**（默认 60 秒）+ 手动 `/索引 重建` |
| `HOOK_PRIORITY = 940_000`（晚于拦截段、早于注入段） | `call_event_hook` 遇 `is_stopped()` 就中断后续 handler，抢在前面会静默漏掉别人的副作用 |
| `event.is_at_or_wake_command` | 只对「唤醒/被 @ 的消息」判命令，否则群聊每句话都被拦 |

## Jarvis 里换成什么

| 原实现 | 这里 | 说明 |
|---|---|---|
| `star_handlers_registry` 遍历 | **没有等价物** | 索引来源改三条，见下 |
| `CommandFilter.get_complete_command_names()` | 同上 | 别名与父组前缀要由**宿主**报 |
| `event.stop_event()` | `Blocked(reason=...)` | 内核语义 |
| `event.is_at_or_wake_command` | **payload 里没有** | 见「缺口」 |
| `on_waiting_llm_request` + `on_llm_request` | `on_turn_begin` + `on_llm_request` | 前者省整轮，后者兜底 |
| `@filter.on_plugin_loaded` 置脏 | `mark_dirty()` | 同语义，供宿主调用 |
| `/索引 [重建]` 命令 | `cmd_index_match` / `cmd_index_rebuild` / `cmd_index_status` | |
| 唤醒前缀容错（默认关） | `strip_wake_prefix` + `wake_prefixes` | 默认关，理由与原文相同 |

### 索引的三个来源（逐个可测）

1. **配置** `commands = ["抽卡", "点歌", ...]`：无别名/父组信息，但至少可用；
2. **平台动作** `host.list_commands`：这个动作在 `platform_api.CATALOG` 里
   **真实存在**，描述是「列出宿主当前注册的全部命令及其元数据（name /
   description / aliases / admin_only / parent / enabled / plugin_active）」。
   本插件**真去调它**，然后把三条信息还原成原文 `get_complete_command_names()`
   想要的那份数据：
   - `name` → `抽卡`
   - `aliases` → 与 name 同层（`gacha`）
   - `parent` + `name` → **多词命令** `群管 禁言`
   - `enabled=false` / `plugin_active=false` → **跳过**（禁用插件的命令不该命中）
3. **工具入参**：`cmd_index_match` / `cmd_index_rebuild` 的 `commands` 参数，
   用于「宿主还没报上来」时手工灌入（也是测试的主要入口）。

调用是 **async** 的（`platform_api.call` 是协程），而判定要保持同步以便直测。
所以拆成两层：`refresh_host_commands()` 异步刷缓存，`judge()` 只读缓存。
钩子里先 `await self.maybe_refresh()`（按 `rebuild_interval_sec` 节流），再判。

## 一个**故意改掉的原文缺陷**

原文 `_match_text()` 先查单词桶（O(1)），再扫多词：

```python
first = text.split(" ", 1)[0]
if first in self._exact:
    return first        # ← 群管 会把「群管 禁言」抢掉
for cmd in self._multi:
    ...
```

于是「父组前缀永远轮不到」：`群管 禁言 100` 命中 `群管` 而不是 `群管 禁言`。
而原文之所以要 `get_complete_command_names()`（拿父组前缀），正是为了让
「群管 禁言」能命中 —— 前半段功夫被后半段的顺序抵消了。

这里**先多词、后单词**（多词桶按长度倒序），并有一条测试钉住：

```python
index = build("群管", "群管 禁言")
index.match("群管 禁言 100")   # → "群管 禁言"（原文会返回 "群管"）
```

代价：每次判定要扫一遍多词桶。多词命令（父组前缀）数量很少（个位数到几十），
而单词桶仍是 O(1)。这个代价换「父组前缀真的生效」，值。

## 平台缺口（partial 的原因）

**`is_at_or_wake_command` 在 Jarvis 里不存在。**

原文只在「这条消息确实触发了唤醒」时判命令 —— 否则群聊里每句话都会被当命令拦掉。

Jarvis 的 `on_turn_begin` 只给 `user_text` + `ident`。这个钩子**本身**是「已经
决定要走一轮」时才调（`orchestrator.rs` 里在收到消息、判定要响应之后），所以
「钩子被调到」已隐含「这一轮要跑」；但它**没告诉插件是不是 @ 或唤醒词触发**。

两种策略，都实现了：

- `require_wake_signal = false`（**默认**）：完全相信钩子的调用时机；
- `require_wake_signal = true`：只有 payload 里出现 `ident.is_at_or_wake` /
  `ident.awakened` / `is_at_or_wake_command` 才判命令。当前宿主都不报，所以打开它
  **会导致索引永不生效** —— 这个开关存在是为了「等宿主补字段」，不是为了现在用。
  `cmd_index_status` 的 `capability_gap` 会把这条如实写出来。

**这就是 partial 的那一条：唤醒信号缺失，不是判定逻辑缺失。**

## 判定顺序（每条都有原因串）

`judge()` 返回 `{matched, would_block, reason, text, text_source, wake_signal, ...}`：

1. `enabled=false` → 放行；
2. payload 里没有可用文本 → 放行（空文本不该拦）；
3. `require_wake_signal=true` 且宿主没报信号 → 放行（**附 `missing` 常量**）；
4. `ensure_fresh()`（脏标记 / 时间兜底）；
5. 索引匹配（多词优先）；
6. `strip_wake_prefix=true` 时再拿剥前缀的文本试一次；
7. 白名单 → 放行；
8. 否则 `would_block=true`。

## 工具清单（3 个）

| 工具 | 参数 | 说明 |
|---|---|---|
| `cmd_index_match` | `text`*, `commands[]` | 判定一段文本；给 `commands` 时用**临时索引**，不污染持久索引 |
| `cmd_index_rebuild` | `commands[]`, `refresh_host` | 重建（可选先拉宿主命令表） |
| `cmd_index_status` | — | 条目数 / 来源 / 模式 / 白名单 / 命中统计 / 能力缺口 |

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | |
| `log_blocked` | `true` | 命中时写 stderr |
| `mode` | `index` | `index` / `either`（当前等价，留作兼容） |
| `whitelist_commands` | `""` | 这些命令**允许**触发 AI |
| `commands` | `""` | 命令清单（逗号/顿号/换行分隔） |
| `rebuild_interval_sec` | `60` | 0 = 只在脏标记时重建 |
| `strip_wake_prefix` | `false` | 前缀容错（默认关） |
| `wake_prefixes` | `""` | |
| `blocked_reply` | `这条看起来是命令，我不插话。` | 给用户看的话 |
| `require_wake_signal` | `false` | 打开后当前宿主下永不拦截 |
| `use_host_command_list` | `true` | 是否请求 `host.list_commands` |
| `log_enabled` | `false` | 重建等详细日志 |

## 缺什么（partial 的具体内容）

1. **唤醒信号** —— `ident.is_at_or_wake` 不存在。要补得改 `PLUGIN-HOOKS.md` 的
   payload 契约（宿主侧），插件无权加；
2. **全局 handler 表** —— Jarvis 没有，所以别名/父组前缀只能靠
   `host.list_commands` 报上来；客户端没注入时只能用配置里的裸命令名；
3. **命令分发** —— 与原 `cmd-guard` 同样的缺口：拦下之后没有东西承接这条消息。
   本插件的定位是「别让命令文本污染对话、别花这一轮的钱」，不是「让命令工作」。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.cmd-index.test_main -v
```

60 条，不联网（`RecordingClient` 只记调用，不发请求）：

- `expand_host_commands`：name / aliases / parent 展开、禁用跳过、空白归一、
  去重保序；
- `CommandIndex.match`：单词边界（`抽卡10连` 不算）、多词、**多词优先**、
  空文本、计数、重建替换而非合并；
- 索引构建：三来源合并与统计、覆盖、脏标记、时间兜底、`rebuild_interval=0`
  不重建；
- `host.list_commands` 真调：不支持 / 支持并返回条目 / 客户端抛异常 /
  返回非数组 / 裸数组 / 开关关掉时不调 / 钩子触发时自动刷；
- `judge()` 的 11 条分支（含白名单、`require_wake_signal` 两种、前缀容错开关）；
- 钩子：`on_turn_begin` / `on_llm_request` 命中即 `Blocked`、优先级、
  **拦截日志走 stderr 且 stdout 为空**；
- 工具 3 个 + 清单 + 「`host.list_commands` 真的在 CATALOG 里」。

## 踩过的坑

1. **`platform_api.call_sync` 不存在。** 判定逻辑要同步（测试直跑），但拉命令表
   必须 `await platform_api.call(...)`。第一版写了 `call_sync`，`AttributeError`。
   拆成「异步刷新缓存 + 同步读缓存」。
2. **`reconfigure()` 改了 `commands` 却不重建索引。** 测试里
   `instance.reconfigure({"commands": "抽卡"})` 之后 `judge()` 仍然未命中。
   在 `reconfigure()` 末尾补一次 `rebuild_index(reason="reconfigure")` ——
   置脏不够，`cmd_index_status` 这种只读工具会看到过期数字。
3. **`HOOK_PRIORITY` 的符号。** 原文是「大的先跑」（940_000 = 晚于拦截段）；
   Jarvis 是「小的先跑」。直接照抄数字会让本插件垫在**最后**，与原文意图相反。
   取负 `-940_000` 让它最先跑（判定最便宜，该排在人格注入这类重活之前）。
4. **拦截日志刷屏。** `log_blocked` 默认 `true`，60 条测试的 stderr 被刷满。
   测试助手默认关掉它，另加一条专门验「日志走 stderr、stdout 保持空」。

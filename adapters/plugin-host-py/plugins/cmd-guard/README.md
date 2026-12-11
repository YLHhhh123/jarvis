# cmd-guard —— 指令免打扰

> 由 `astrbot_plugin_cmd_llm_guard` v1.0.0（122 行）移植。
> 状态：**partial**。

## 原插件解决什么问题

命令消息执行完，用户还会收到一段莫名其妙的 AI 回复：

```
[1] （命令自己的回复，例如一张抽卡结果图）
[2] 抱歉，我不太明白你的意思……
```

原插件堵住这类「命令执行完又走一遍默认 LLM」。

## AstrBot 的什么缺陷迫使它那样实现

内核 `pipeline/process_stage/stage.py` 第 56–66 行：

```python
if not event._has_send_oper and event.is_at_or_wake_command and not event.call_llm:
    if (event.get_result() and not event.is_stopped()) or not event.get_result():
        async for _ in self.agent_sub_stage.process(event):   # ← 默认 LLM 请求
            yield
```

`event._has_send_oper` **只在 `event.send()` / `event.send_streaming()` 被调用时**
置位（`astr_message_event.py` 第 495 行）。命令处理器若用
`bot.api.call_action("send_group_msg", ...)` **直发**消息 —— 典型场景是需要拿
`message_id` 做后续关联，比如给消息贴表情、点赞 —— 该标志不会置位。内核据此
认为「这条命令什么都没输出」，于是把命令文本（唤醒前缀已剥离）当普通消息再
走一次默认 LLM 请求。

这带来三个**被迫**的设计：

1. **只能挂在 `OnLLMRequestEvent`**，因为缺陷发生在「默认 LLM 请求」这一步，
   更早的位置看不到它。
2. **只能从 `activated_handlers` 侧证这是命令**。插件拿不到「这条消息是一条
   命令」这个事实本身，只能遍历被激活的处理器，看有没有 `CommandFilter` /
   `CommandGroupFilter`，把过滤器类型名当判据。
3. **不能用 `provider_request` extra 做放行**。README 专门记了这条坑：
   实测该 extra 在**每条** LLM 请求上都存在（部分插件对消息返回
   `ProviderRequest`，ProcessStage 无条件写入），用它放行会让插件恒不生效。
4. **`on_waiting_llm_request` + `on_llm_request` 双钩子**，`priority=980_000`。
   同一个缺陷在两个时机各兜一次，因为两个时机之间还有别的插件在改状态。

## 在 Jarvis 里为什么可以换个做法

**Jarvis 没有那套 pipeline，也没有「命令」这个概念。** 内核只有「一轮对话」：

```
on_turn_begin → decide（on_llm_request）→ 工具/执行 → summarize（on_llm_request）→ on_llm_response → on_turn_end
```

没有 `_has_send_oper`，没有 `activated_handlers`，不存在「命令执行完再走一遍 AI」。

所以移植的是**意图**：一条看起来是指令的消息，不该被当作「用户在跟 AI 说话」
而花掉一整轮模型调用。判定依据从「哪些过滤器被激活」换成「**文本本身长什么样**」：

| | AstrBot | Jarvis |
|---|---|---|
| 判定依据 | `activated_handlers` 里的 `CommandFilter` / `CommandGroupFilter` 类名 | 首字符是前缀，或首词在已知指令名清单里 |
| 判定时机 | `on_waiting_llm_request` + `on_llm_request` | `on_turn_begin`（主）+ `on_llm_request`（兜底） |
| 拦截动作 | `event.stop_event()`，静默不发消息 | `Blocked(reason=...)` |
| 省不省钱 | 请求已构造、排队等锁时才拦 | `on_turn_begin` 的 `Blocked` 让 `orchestrator` **一次模型都不调** |

`on_turn_begin` 比原插件更早，这是净收益：`orchestrator.rs` 里
`hook_turn_begin` 返回 `Err(reason)` 时直接构造 `TurnOutcome` 返回，
`decide` 那次调用完全不发生。

`on_llm_request` 上仍挂一份：`on_turn_begin` 拿到的是**原始** `user_text`，
前面的钩子可能把它改写成指令形态；另外从 OpenAI 兼容层进来的请求也只经过
`on_llm_request`。两级都挂，任一级失效另一级兜住 —— 与原插件的双钩子是同一考虑。

## 判定规则

命中任一条即判为指令：

1. **前缀**：首字符属于 `prefixes`（默认 `/ ! # ／ ！ ＃`，全角一并给上，因为
   中文输入法下很容易打出全角斜杠）。前缀后面取连续的名字字符（`[0-9A-Za-z_一-鿿\-]+`），
   取不到就**不拦**（光一个 `/` 是正文，不是指令）。
2. **已知指令名**：无前缀，但**首词**在 `command_names` 里。只有首词算 ——
   句中出现不算，否则「我想抽卡」这种正常对话会被误拦。

另外两道闸：

- 超过 4000 字的文本不当指令（它更可能是一段正文，误拦代价比漏拦大）。
- 命中 `whitelist_commands` 的指令名**放行**。

## ⚠️ 缺什么（这是 partial 的原因）

### 1. 宿主没有指令分发器

原插件拦下是因为**命令处理器已经回复过了** —— 它只是阻止「再走一遍 AI」。
Jarvis 里没有任何东西会去执行 `/抽卡`：没有 `command_registry`，没有
「注册 → 匹配 → 分发 → 回复」这一层。

所以本插件拦下之后，**这条消息就到此为止**。它的实际作用是：

- ✅ 别让指令文本污染对话历史、别让它进模型上下文
- ✅ 别为一条指令花掉一整轮模型调用
- ❌ **不等于「让指令正常工作」**

需要宿主补的能力（本插件没有假装有）：

```
命令注册：插件/内核声明 command(name, aliases, handler, permission)
命令匹配：按前缀 + 名字找到 handler
命令分发：在 on_turn_begin 之前跑，跑完直接回复、不进 LLM
```

在那之前，`command_names` 配置项的实际含义是「**这些词不要送给模型**」，
而不是「这些指令会被执行」。

### 2. 内核的 `Blocked` 做不到静默

`orchestrator.rs`：

```rust
let reply = if reason.trim().is_empty() {
    "（本轮已被拦下）".to_string()      // ← 空 reason 会被替换成这句
} else { reason };
```

`Blocked(reason="")` **不是静默**，用户会看到「（本轮已被拦下）」。
原插件在 `blocked_reply` 留空时是真静默（`event.stop_event()`，一条消息都不发）。

Jarvis 侧只能靠「配一句得体的话」逼近，所以：`blocked_reply` 的默认值是一句
人话而不是空串；配了空串时 `silent_requested=true` 但 `silent_supported=false`，
`cmd_guard_status` 里如实写出来。

要真静默需要内核支持一种「拦下且不回复」的结论（例如
`HookOutcome::Silent`，或在 `Blocked` 上加 `silent: bool`）。协议目前没有。

## 钩子

| 钩子 | priority | 作用 |
|---|---|---|
| `on_turn_begin` | 5 | 主拦截。命中即 `Blocked`，内核一次模型都不调 |
| `on_llm_request` | 5 | 兜底。`payload` 没有 `user_text`，从最后一条 `user` 消息取文本 |

`priority=5`：指令判定是**最便宜**的一道闸（几次字符串比较），该排在人格注入、
上下文拼接这些重活之前。

## 工具

| 工具 | 用途 |
|---|---|
| `cmd_guard_check` | 判定一段文本会不会被拦，返回命中详情与将要说的话 |
| `cmd_guard_status` | 开关、前缀、已知指令名、白名单、累计次数、最近判定，以及 `missing` 里缺什么 |

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `enabled` | bool | `true` | 总开关 |
| `log_blocked` | bool | `true` | 拦截时走 stderr 记一行 |
| `prefixes` | list | `["/","!","#","／","！","＃"]` | 指令前缀，全角一并给上 |
| `command_names` | str | `""` | 已知指令名（逗号/顿号/分号/换行分隔，不带前缀） |
| `whitelist_commands` | str | `""` | 这些指令名不拦，仍允许触发 AI |
| `blocked_reply` | str | 一句人话 | 拦下时给用户的话。留空会被替换成默认值 —— 内核不支持静默 |

分隔符集合（`[\n,，、;；]+`）与原插件 `_parse_list` 完全一致，从 AstrBot
配置迁移过来不用改写。

## 与原插件的差异（如实记录）

| 项 | 原插件 | 本插件 |
|---|---|---|
| 判定依据 | `activated_handlers` 的过滤器类型名 | 文本形态（前缀 / 已知指令名） |
| 判定输入 | 命令名（内核已解析） | 原始文本（自己解析） |
| 拦下后的事 | 命令处理器**已经回复过**，只是不再走 AI | **什么都没发生** —— 没有指令处理器 |
| 静默拦截 | 支持（`event.stop_event()`） | **不支持**（内核会把空 reason 换成一句话） |
| 白名单粒度 | 命令名 | 指令名（解析出来的那个词） |
| 两处兜底 | `on_waiting_llm_request` + `on_llm_request` | `on_turn_begin` + `on_llm_request` |

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.cmd-guard.test_main -v
```

37 条，覆盖：前缀识别（半角/全角/`!`/`#`/前缀后带空格）、中文与 ASCII 指令名、
光前缀不拦、无前缀已知指令名（且只认首词）、超长文本不拦、分隔符解析、
白名单放行、两级钩子各自独立工作、`on_llm_request` 从 `messages` 取最后一条 user、
`user_text` 优先于 `messages`、空 reply 降级、工具返回形状、
`cmd_guard_status.missing` 如实声明缺什么、钩子优先级 `< 100`、无网络依赖。

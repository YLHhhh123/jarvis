# ignore-user —— 屏蔽指定对象

> 由 `astrbot_plugin_ignore_user` v2.1.0（540 行）移植。
> 状态：**partial**。

## 原插件解决什么问题

对指定对象**停止处理任何行为** —— 指令、AI 对话、其它插件 handler 一律不执行。

两个维度，任一命中即生效：

| 维度 | 名单 | 管理命令 |
|---|---|---|
| 用户 | `ignore_list`（QQ 号 / 平台 openid） | `/忽略QQ`、`/取消忽略QQ` |
| 群聊 | `group_list`（群号 / chat_id，支持负数） | `/忽略群`、`/取消忽略群` |

两档强度：

| mode | 效果 |
|---|---|
| `full`（默认） | 停止处理任何行为（指令 + LLM + 其它 handler + 出站回复全部阻断） |
| `chat` | 仅阻断 AI 对话；指令与其它插件功能照常 |

两个范围：

| scope | 效果 |
|---|---|
| `user`（默认） | 仅名单内对象 |
| `all` | **全局静默 / 停机模式**：对**所有**消息生效 |

群维度命中时该群**所有成员**的消息都按 `mode` 处理。解封唯一通道：在**私聊**
执行 `/取消忽略群 <群号>` —— 私聊没有 group_id，不受群屏蔽影响。

名单与开关存在插件目录的 `ignore_list.json`，**按 mtime 热加载**，直接改文件即时
生效 —— 这是「完全不例外」策略下的唯一自救通道：把管理员自己加进名单而被锁死时，
编辑 JSON 即可恢复，不用重启。

## AstrBot 的什么缺陷迫使它那样实现

原版的「**三层拦截**」是被内核结构逼出来的，每一层都在赌「总有一层能赶上」：

1. **层1 事件级（主）**：`event_message_type(ALL, priority=maxsize-2)` 的超高优先级
   handler，命中即 `stop_event()`。之所以要 `maxsize-2` 这么大：内核
   `star_handler.py` 按 `-priority` 降序排序，而 `star_request.py` 在**执行每个
   handler 前**检查 `if event.is_stopped(): break`。只有排到最前面，才能让后续
   **所有** handler（含命令处理器）被跳过。这是「**靠排序抢第一**」。
2. **层2 LLM 兜底**：`on_waiting_llm_request` + `on_llm_request` 双钩子，
   `priority=1_000_000`。层1 若被别的插件抢先发出回复，这一层还能挡住 LLM。
3. **层3 出站兜底**：`on_decorating_result` 清空 `result.chain` 并 `stop_event()`，
   防止优先级更高的插件抢跑发出回复。
4. **命令名从 `activated_handlers` 抠。** `_activated_commands` 遍历被激活的处理器，
   读 `CommandFilter.command_name` / `CommandGroupFilter.group_name` —— 因为拿不到
   「这条消息命中了哪些命令」这个事实，只能从过滤器对象上反查。这也是
   `_ESCAPE_COMMANDS = {"全局静默", "忽略开关"}` 能按命令名豁免的唯一途径。
5. **QQ 号要从消息组件里抠。** `_extract_qq` 优先读 `At` 组件，再正则抠
   `<@openid>` 与五位以上数字 —— 因为 QQ 官方通道的「@别人」不是 `At` 段，
   而是正文里的 `<@openid>` 纯文本。

三层的本质是「**同一个判定在不同时机重复执行**」，而不是三层各有不同职责。

## 在 Jarvis 里为什么可以换个做法

Jarvis 没有 handler 流水线、没有 `stop_event`、没有 `activated_handlers`、
没有 `At` 组件，也没有「装饰结果」这个阶段。**层1 与层3 赖以存在的基础都不在了。**

映射关系：

| 原层 | AstrBot 机制 | Jarvis 对应 | 状态 |
|---|---|---|---|
| 层1 事件级 | 最高 priority handler + `stop_event()` | `on_turn_begin` 的 `Blocked`（内核直接 return，不调模型） | ✅ 等效 |
| 层2 LLM 兜底 | `on_waiting_llm_request` + `on_llm_request` | `on_llm_request` 的 `Blocked` | ✅ 等效 |
| 层3 出站兜底 | `on_decorating_result` 清空消息链 | `on_llm_response` 把 `text` 改成空串 | ⚠️ 近似 |

层3 只能**近似**：`hook_llm_response` 的 `Modified{text}` 会被内核原样采用，所以
`text=""` 是最接近「不发」的手段。但适配器会不会把空串当成一条空消息发出去，
取决于适配器实现 —— 协议里没有「丢弃回复」这个结论。

热加载、名单语义、模式与范围、自救豁免全部保留，因为它们是纯逻辑。

## ⚠️ 缺什么（这是 partial 的三个原因）

### 1. 宿主不在钩子 payload 里给发送者与群标识（最核心缺口）

`orchestrator.rs` 传给钩子的只有文本：

```rust
serde_json::json!({ "user_text": user_text })                 // on_turn_begin
serde_json::json!({ "stage": stage, "messages": [...] })      // on_llm_request
serde_json::json!({ "text": text, "user_text": user_text })   // on_llm_response
```

**没有 `sender_id`、没有 `group_id`、没有 `session_id`。** 后果：

| 能力 | 状态 |
|---|---|
| `ignore_list`（用户维度） | **完全没法用** —— 判定需要「谁发的」，这个信息在宿主侧就丢了。从消息文本里抠自己的 QQ 号无意义（用户不会在消息里写自己的号） |
| `group_list`（群维度） | **用不了** —— 同样原因。只能靠桥接层把群号写进文本（`[群 1098173324] 你好`），属于兜底 |
| `scope=all`（全局静默） | ✅ **完全可用** —— 不需要任何身份信息 |

代码里留了 `identity_from(payload)`：依次试 `sender_id` / `user_id` / `sender` /
`author` / `uid` / `qq` 六个键名，以及 `group_id` / `group` / `chat_id` / `chat` /
`session_id` 五个群键名。宿主哪天补上，**立刻生效，不用改插件**。
`ignore_user_status` 的 `identity_available` 字段如实报当前有没有拿到。

拿不到身份时 `matched()` 的 `reason` 是「拿不到发送者与群标识，用户/群维度的
名单无法判定（宿主需在钩子 payload 里补身份）」—— 不假装判过了。

### 2. 无法真正「不发消息」

原插件层3 的做法是 `result.chain = []` + `stop_event()` —— 一条消息都不发。
Jarvis 的 `on_llm_response` 三个结论：

- `Continue` → 原样发
- `Modified{text}` → 用新文本发（`text=""` 最接近「不发」，但可能变成一条空消息）
- `Blocked{reason}` → **用 reason 替换回复**（一定会发出去，正好与意图相反）

所以「彻底静默」在协议层没有位置。本插件用 `Modified{text=""}` 逼近，
`silent_outbound=false` 时退回 `Blocked`，状态里报 `silent_supported: false`。

要真静默需要内核支持「丢弃回复」（例如 `HookOutcome::Silent`）。

### 3. 无法阻断「指令」与「其它插件」

原插件 `full` 模式连**指令**都不执行，靠层1 的 `stop_event()` 让内核在执行每个
handler 前 `break`。Jarvis 没有 handler 分发器（`cmd-guard` 的 README 也记了这条），
所以：

- `full` 在 Jarvis 里的实际语义是「**不让这一轮进入 AI**」
- 「指令不执行」无从谈起 —— 没有东西会执行指令
- 「其它插件 handler 不执行」也无从谈起 —— 插件只在四个钩子上被调用，
  本插件只能影响**自己**在这四个钩子上的结论，不能阻止别的插件被调用

这不是本插件的缺陷，是宿主还没有「插件级调度」这层。要真做到，需要宿主在调用
其它插件前提供一个「这轮被全局屏蔽」的查询入口（类似 `feature-toggle` 的协作式
`is_enabled`）。

## 判定语义（与原插件逐条对齐）

`matched(payload)`：

```
1. 插件停用 → 不命中
2. scope=all → 命中（全局静默，不看名单）
3. 群标识在 group_list 里 → 命中（该群所有成员）
4. 发送者在 ignore_list 里 → 命中
5. 两者都拿不到 → 不命中，reason 说明「判不了」
6. 其余 → 不命中
```

`_should_block(payload)`（层1/层2）：

```
matched 且 scope/mode 允许 &&
非自救指令（/全局静默、/忽略开关）&&
mode == full
```

`chat` 模式不拦整轮 —— 它只该影响 AI 对话。原插件 `_should_block` 也是这么写的
（`if self.mode != MODE_FULL: return False`），但层1 另有分支。Jarvis 里
「只影响 AI」正好等价于「不拦整轮」，所以 `chat` 直接放行，由层2/层3 负责。

## 钩子

| 钩子 | priority | 作用 |
|---|---|---|
| `on_turn_begin` | 1 | 命中即拦，内核一次模型都不调 |
| `on_llm_request` | 1 | 兜底（层1 可能被改写文本绕开，或换入口进来） |
| `on_llm_response` | 1 | 出站兜底：`text=""`（近似静默） |

三个都是 `priority=1` —— 「完全不例外」要求它排在所有判定类钩子之前
（`cmd-guard` 5、`reply-dedup` 10、`feature-toggle` 20、`group-llm-guard` 25、
`model-switch` 30、`cascade-router` 60）。被屏蔽的人连「这条是不是指令」都不该
被判定。

## 状态文件

`plugins/ignore-user/ignore_list.json`（**与原插件同名**，方便直接搬文件）：

```json
{
  "enabled": true,
  "scope": "user",
  "mode": "full",
  "ignore_list": ["123456789"],
  "group_list": ["-1004294040703"]
}
```

四条性质（全部与原插件一致）：

- **mtime 热加载** —— 外部改文件即时生效，不用重启
- **原子写**（`.json.tmp` + `os.replace`）—— 不会留半截 JSON
- **容忍 BOM**（`utf-8-sig`）—— 记事本保存的文件也能读
- **解析失败沿用内存状态** —— 不清空，否则「一改文件人就被永久屏蔽」

## 工具

| 工具 | 对应原命令 |
|---|---|
| `ignore_user_list` | `/忽略名单` |
| `ignore_user_add` | `/忽略QQ`、`/忽略群` |
| `ignore_user_remove` | `/取消忽略QQ`、`/取消忽略群` |
| `ignore_user_toggle` | `/忽略开关 on\|off`、`/忽略模式 full\|chat`、`/全局静默 on\|off` |
| `ignore_user_check` | 新增：判定某个 sender/group 会不会被屏蔽 |
| `ignore_user_status` | `/忽略状态` |

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `enabled` | bool | `true` | 总开关（状态文件不存在时的初值） |
| `mode` | str | `full` | `full` / `chat` |
| `scope` | str | `user` | `user` / `all`（全局静默） |
| `ignore_list` | list | `[]` | 屏蔽的用户 |
| `group_list` | list | `[]` | 屏蔽的群（支持负数） |
| `log_blocked` | bool | `true` | 拦截日志走 stderr |
| `silence_outbound` | bool | `true` | 层3 用清空文本还是 `Blocked` |
| `state_path` | str | `""` | 状态文件路径，留空 = 插件目录 `ignore_list.json` |

## 与原插件的差异（如实记录）

| 项 | 原插件 | 本插件 |
|---|---|---|
| 三层 | handler priority + 双钩子 + decorating_result | 三个钩子，语义对应，层3 近似 |
| 身份 | `event.get_sender_id()` / `get_group_id()` | **没有** —— payload 不带 |
| 指令名 | `activated_handlers` 的 `CommandFilter.command_name` | 文本首部解析（与 `cmd-guard` 同一口径） |
| QQ 号提取 | `At` 组件 + `<@openid>` 正则 | 工具参数直接给 `ids`（没有消息组件可解析） |
| 静默 | `chain=[]` + `stop_event()` | `text=""` 近似 |
| 阻断指令/其它插件 | `stop_event()` 让内核 `break` | **做不到** |
| 权限 | `require_tier(1)` | **无** —— 缺用户身份 |
| 命令 | 9 条 `/` 命令 | 6 个工具 |

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.ignore-user.test_main -v
```

73 条，覆盖：模式/范围归一化（含中文）、名单清洗（负数/去重/分隔符）、
身份解析（6 个 sender 键 + 5 个 group 键 + 空值）、群号文本捞取（前缀格式/
负数/4 位数不算）、命令名解析、自救豁免、状态存储 11 项（默认值/增删/持久化/
热加载/BOM/坏 JSON 保留/非对象拒绝/模式范围 setter/无残留 tmp/快照）、
`matched` 八项（用户/群/群覆盖全部成员/`scope=all`/停用/**无身份时说明原因**/
文本捞取/未命中）、`_should_block` 四项（`full` 拦 / `chat` 不拦 / 豁免 /
非豁免仍拦）、三个钩子各 4–5 项（含层3 清空文本、保留其它 payload 字段、
`silence_outbound=false` 时用 `Blocked`）、计数、6 个工具（含 `identity_available:
false` 与 `silent_supported: false` 的诚实性、跨实例持久化）、
优先级全部为 1、状态文件名与原插件一致、无网络依赖。

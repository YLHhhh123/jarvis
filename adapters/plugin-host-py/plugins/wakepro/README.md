# wakepro —— 唤醒流水线

> 由 `astrbot_plugin_wakepro` v2.2.5（1990 行）移植。
> 状态：**partial**（七个阶段与流水线完整；缺「撤回已发出的请求」「按群分键」「真静默」）。

## 一、原插件做什么

「这条消息该不该唤起机器人」不是一个判断，是**七道关**串成的一条流水线。
顺序写死（`Pipeline.STEP_REGISTRY`，README 明说「不再支持通过配置调整阶梯顺序」）：

| 顺序 | 阶段 | 一句话职责 |
|---|---|---|
| 1 | `debounce` 消息防抖 | 同一用户的连续消息合并进上一条尚未输出的请求 |
| 2 | `block` 阻塞判断 | 唤醒 CD / QQ 机器人号段 / 复读 / 违禁词 |
| 3 | `mention` 提及唤醒 | @Bot、引用 Bot、通用唤醒词、管理员专属唤醒词 |
| 4 | `wake` 智能唤醒 | 相关性 / 答疑 / 无聊 / 兴趣 / 唤醒延长 / 概率兜底 |
| 5 | `jev` JEV 唤醒 | 群聊上下文 + JEV `systemone` 接口判概率 |
| 6 | `command` 指令屏蔽 | 内置指令、前缀指令、前缀 LLM |
| 7 | `silence` 沉默检测 | 闭嘴 / 辱骂 / 人机三类信号进入沉默期 |

每道关三种结论：`wake=True`（唤醒，后续语义判断跳过）、`wake=False`
（丢弃，`stop_event()`）、`wake=None`（不表态）。外加 `pipeline` 的**步骤级
白黑名单**与 `global_blacklist`。

## 二、原插件的实现为什么长成那样

四条硬约束，全部来自 AstrBot 的事件模型：

1. **「唤醒」是藏在 event 上的布尔。** 靠 `event.is_at_or_wake_command = True`
   表达唤醒、`event.stop_event()` 表达丢弃 —— 都是**副作用**，不是返回值。
   所以整条流水线只能挤在「事件处理中」这一段，且必须靠 `priority=99999`
   抢在别人前面。
2. **防抖窗口要靠 `asyncio.Task` 续命。** 待合并消息进 `PendingWakeRequest`，
   配一个 `asyncio.create_task(_expire_pending_request)` 在窗口结束时清；
   合并时还要 `_stop_previous_event()` + 从
   `process_follow_up._ACTIVE_AGENT_RUNNERS` 里**摘掉正在跑的 agent** ——
   因为 AstrBot 已经把第一次请求发出去了，只能把旧的拽回来。
3. **指令识别只能从处理器表反查。** `_get_all_commands()` 遍历
   `star_handlers_registry` 读 `CommandFilter.command_name` /
   `CommandGroupFilter.group_name`；而且必须**每次消息重新遍历并与初始快照取并集**
   —— wakepro 加载靠前，后加载插件的命令不在快照里，不合并就会被当普通消息拦死。
4. **复读判定要自己维护 bot 消息队列。** `GroupState.bot_msgs` 在
   `on_decorating_result`（发送前）追加，`members[uid].last_reply` 也在那里
   打时间戳 —— 因为内核不给「Bot 刚说过什么」这个查询。

## 三、在 Jarvis 里怎么落

### 3.1 流水线天然落在一个钩子里

Jarvis 的一轮对话有**明确的开头**：`on_turn_begin`，最先跑，`Blocked` 会让内核
**一次模型都不调**。所以整条流水线进一个钩子，结论也只有三种：

| 流水线结论 | Jarvis 动作 |
|---|---|
| 唤醒 / 放行 | `Continue()`（或 `Modified(user_text=合并文本)`） |
| 丢弃 | `Blocked(reason, silent=True)` |
| 不表态 | 流水线继续下一关 |

**状态全在插件进程内存里**：`time.monotonic()` + 自己维护的「上次说话时间」
（`MemberState.last_reply`），不再需要 `stop_event()` / `is_at_or_wake_command`。

| 原插件机制 | 本插件 |
|---|---|
| `event.is_at_or_wake_command = True` | `Ctx.awake` 标志 |
| `event.stop_event()` | `Blocked(reason, silent=True)`（**SilentBlocked**） |
| `_stop_previous_event()` + 摘 agent runner | 窗口内后续消息 → `Modified(user_text=合并文本)` |
| `on_decorating_result` 追加 `bot_msgs` | `on_llm_response`（回复定稿，等价时机） |
| `star_handlers_registry` 反查指令名 | 文本形态判定（与 `cmd-guard` 同一口径） |
| `time.time()` | `time.monotonic()`（可注入假时钟） |

### 3.2 流水线驱动

`run_pipeline()` 按 `STEP_ORDER` 逐一跑：

```
for step in STEP_ORDER:
    if 未启用:           记录「未启用」，跳过
    elif 命中步骤白/黑名单: 记录跳过原因，跳过
    else:               跑这一步
      wake is True  → ctx.awake = True，记 last_wake，开防抖窗口，**继续**
      wake is False → 立刻 abort，丢弃整轮
      wake is None  → 不表态，继续
      abort         → 跳出
```

**短路顺序**（原插件语义，逐条对齐）：

- `block` 命中 → 后面**全部不跑**（连 mention 都不判）
- `mention` 唤醒 → `ctx.awake=True`，但**继续跑**（`command` 阶段还要用这个状态；
  `silence` 也需要「已唤醒」才生效）
- `wake` 里的沉默闸（`shutup_until` / `silence_until`）→ `abort`，直接丢弃
- `command` 命中禁用 → `abort`
- `silence` 只在 `ctx.awake` 为真时动作（原插件等价于
  `if not event.is_at_or_wake_command: return`）

### 3.3 「指令屏蔽」与 `cmd-guard` 的重叠（按 DECISIONS.md 硬规则 3 报告）

**判定：两者都做，不淘汰。**

依据 `DECISIONS.md` 簇二「LLM 请求拦截 —— 全部 PORT（无淘汰）」，里面点名
`wakepro` 与 `cmd_llm_guard`（已移植为 `cmd-guard`）是**不同问题**。

具体到 `command` 阶段：

| | `cmd-guard` | 本插件的 `command` 阶段 |
|---|---|---|
| 目的 | 指令消息别**花掉一整轮模型调用** | 指令消息别被当成**普通聊天**走唤醒判断 |
| 位置 | 独立插件，`on_turn_begin` priority 5 | 流水线第 6 关（在 mention/wake/jev 之后） |
| 可关 | 关插件即关 | `pipeline.steps` 去掉 `command` 即关 |
| 额外能力 | 白名单指令名放行 | 前缀唤醒、前缀 LLM 屏蔽 |

**为防两份判定分叉，口径完全一致**：同一组前缀（`/ ! # ／ ！ ＃`）、
同样「前缀后必须还有名字字符」、同样只认首词。

**同时装着时的实际顺序**：`cmd-guard`（p5）先跑；它拦下则本插件（p10）
`on_turn_begin` 根本不会被调用；它放行则本插件 `command` 阶段再按自己配置判一次。
**不冲突、不重复拦截** —— 先拦的那个赢。

一处必要的收窄：原插件「前缀指令」靠内核命令注册表判定
（`activated_handlers` 里有 `CommandFilter`）。Jarvis 没有注册表，所以用
`builtin_cmds` 清单代偿：**名字在清单里才算「前缀指令」**，不在清单里就是
「前缀 + 正文」，归 `block_prefix_llm` 管。否则两个开关会同时命中同一字符串，
配置就失去区分能力。

## 四、`group_id` 降级策略（重点）

### 4.1 协议现状

`docs/PLUGIN-HOOKS.md` 写明三个入口都没有群 id 字段，`session_id`
（`qq:123456`）也区分不了私聊与群号，内核一律留 `None`。
v4 硬规则第 2 条：**`group_id` 缺席 ≠ 私聊**。

### 4.2 本插件的做法

| 项 | 原插件 | 本插件 |
|---|---|---|
| 状态分键 | `(platform_id, bot_id, gid)` 三元组 | **`(session_id,)`** 单键 |
| 群状态持有者 | `GroupState`（真群） | `SessionState`（会话，私聊也是会话） |
| 平台区分 | 键里带 `platform_id` | 存在 `Ctx.platform`，**不进分键** |

`SessionState` 完整保留原 `GroupState` 的三样东西：

- `members`（`FixedDict(maxlen=15)` → 字典 + 满时丢最旧）
- `bot_msgs`（`deque(maxlen=5)` → 列表 + 截断）
- `history`（`deque(maxlen=30)` → 列表 + 截断，供 JEV）

### 4.3 降级后果（如实记录）

| 想做的事 | 能不能 |
|---|---|
| 一个群一个状态（复读检测、群级沉默、JEV 历史） | ✅ 只要适配器给稳定 `session_id` |
| 同一个群在 QQ 与 TG 各自独立 | ✅ 两平台 `session_id` 前缀不同 |
| 同一个群被两个 Bot 实例分别服务 | ❌ 分不开（原插件靠 `bot_id` 进分键） |
| 私聊不维护状态 | ❌ 私聊也会被当「一个会话」维护（复读检测在私聊里同样有意义，无害但不精确） |
| 按群号查状态 | ❌ 只有 `session_id` |

`wakepro_status.missing` 里列出这一条。

## 五、静默拦截：用上了，但到不了线上

### 5.1 代码怎么写

所有丢弃走**唯一出口** `_block_outcome()`，`silent_block=true` 时返回
`SilentBlocked`（`Blocked` 子类，`to_json()` 带 `silent: True`）。已验证：
`frames.encode_frame(v3.HookResult(outcome=SilentBlocked(...)))` 产出
`{"decision":"blocked",...,"silent":true}`。

### 5.2 为什么线上收不到

协议（Rust `HookOutcome::Blocked { reason, silent }`）**已支持**，
`PLUGIN-HOOKS.md` 也写清了语义。Python 宿主这一侧两处没接上（只读，未改）：

1. `frames_v3.Blocked` 只有 `reason: str` —— 实测
   `Blocked(reason="x", silent=True)` → `TypeError`；`from_json` 会丢 `silent`。
2. `host.py` 的 `_run_hooks` 收尾**重建**结论：
   `return v3.Blocked(reason=result.reason)` —— `silent` 在这里被拍平。

### 5.3 现在的表现

`silent` 拍平 → 用 `blocked_reply`。本插件缺省 `""` → 内核那句中性文案
（`（本轮已被拦下）`）。即**静默降级成一句话**。

### 5.4 宿主补上之后

`frames_v3.Blocked` 加 `silent: bool = False`、`from_json` 读它、
`_run_hooks` 改成 `v3.Blocked(reason=..., silent=getattr(result,"silent",False))`。
本插件**不用改一个字**。`wakepro_status.silent_supported` 报 `false`。

## 六、缺什么（汇总）

### 6.1 防抖撤回不了已发出的请求（**净损失**）

原插件在窗口内收到第二条消息时，把**上一条已进入 agent 流程的事件**
`stop_event()` 并从 `_ACTIVE_AGENT_RUNNERS` 摘掉 —— AstrBot 已把第一次请求
发出去了，它必须把旧的拽回来。

Jarvis 的钩子模型里没有「撤回」：`on_turn_begin` 返回 `Continue` 之后那一轮
就会跑到模型调用。所以本插件的防抖语义是：

- 窗口内的**后到消息** → `Modified(user_text=上一条 + 本条)`，让这一轮带上
  合并后的完整文本；
- **先到的那一轮已经发生了，收不回来。**

原插件省掉一次模型调用，本插件省不掉。要做到一模一样，需要宿主提供
「延迟 N 秒再决定要不要进 LLM」（可阻塞的等待窗口），协议目前没有。

### 6.2 提及的信号源退化

payload **没有消息组件**（没有 `At` / `Reply` 段），所以：

| 原插件判据 | 本插件 |
|---|---|
| `At` 段指向 Bot | 文本里 `@<bot_id>` 或 `@<唤醒词>` ✅ 近似 |
| `Reply` 段指向 Bot 的消息 | **判不出** ❌ |
| `At` 段指向别人 | **判不出** ❌ → `disable_at_other_wake` 不生效 |
| `Reply` 段指向别人 | **判不出** ❌ → `disable_reply_other_wake` 不生效 |

`disable_reply_wake` 也因此没有作用对象。三个 `disable_*` 开关保留在配置里
（迁移时不用删），`wakepro_status.mention.component_signals` 报 `false`。

### 6.3 智能唤醒的语义信号是词表，不是模型

零第三方依赖 → 不能用 `jieba`。所以：

- `similar`（相关性）：改**字符 bigram + TF-IDF 余弦**。中文不分词也能算，
  阈值语义一致，**数值不逐位对齐**；
- `ask` / `bored` / `shutup` / `insult` / `ai`：原实现的**词表 + 权重 +
  否定/反问降权 + Sigmoid + 0.99 上限逐条搬**，只把 `jieba.lcut` 换成
  「词表最长匹配」（词表本身就是分词单位，等价）；
- `interest`：关键词权重 + 位置权重 + 半命中，**逐条搬**。

六种信号的**判定顺序与原实现一致**（注意 `prolong` 在相关性之前）。

### 6.4 其它

- `block_qqbot` 是 QQ 特化：`int(uid)` 失败（Telegram openid / 用户名）→ False，
  与原型在 `qq_official` 通道上的行为一致。
- 「沉默检测」的「上次说话时间」自己维护：`on_llm_response` 记
  `last_reply`，`on_turn_end` 补记回复文本（同一句不重复记）。
- JEV 用 `urllib.request` 而非 aiohttp，且放在 `asyncio.to_thread` 里 ——
  宿主是单线程读 stdin，钩子里做同步 HTTP 会堵住后续所有帧。

## 七、配置（`plugin.toml` 的 `[config]`）

顶层标量：

| 键 | 默认 | 说明 |
|---|---|---|
| `global_blacklist` | `[]` | 命中即丢弃整轮 |
| `bot_id` | `""` | 用于「@我」判定 |
| `silent_block` | `true` | 丢弃时不回复 |
| `blocked_reply` | `""` | 丢弃时的话（留空 = 内核中性文案） |
| `log_debug` | `false` | 阶段日志 + JEV 失败日志 |
| `wake_prefix` | `["/","!","#","／","！","＃"]` | 前缀唤醒判定 |

子表与原插件 `_conf_schema.json` 一一对应（`pipeline` / `debounce` / `block` /
`mention` / `wake` / `command` / `silence` / `jev`），键名与默认值原样保留：

| 子表 | 关键默认值 |
|---|---|
| `pipeline.steps` | 七阶段全开 |
| `pipeline.whitelist_steps` | `["block","command","silence"]` |
| `pipeline.blacklist_steps` | `["mention","wake","jev"]` |
| `debounce` | `listen_seconds=3.0`、`max_merge_count=3`、`message_types=["normal","at","reply"]` |
| `block` | `wake_cd=0.5`、`block_qqbot=true`、`reread=true` |
| `mention` | `admin_names=["宝贝","宝宝"]` |
| `wake` | `prolong=8.0`、`similar=0.49`、`ask=0.88`、`bored=0.6`、`interest=0.53`、`prob=0.0005` |
| `command` | 三种屏蔽默认全 `false`、`builtin_cmds` 22 条 |
| `silence` | 三阈值 `0.69`、`multiple=500` |
| `jev` | `jev-latest`、`threshold=0.7`、`history_messages=10` |

`steps` 里的名字可以带中文注解（`"debounce(消息防抖)"`），解析时按 `(` 切 ——
与原插件 `_parse_steps` 一致，从 AstrBot 配置直接搬过来能用。

## 八、工具

| 工具 | 用途 |
|---|---|
| `wakepro_status` | 各阶段开关、阈值、防抖窗口、沉默到期、统计、缺什么 |
| `wakepro_trace` | **纯读**试跑：返回每个阶段的结论链，不改任何状态 |
| `wakepro_session` | 查看 / 清空某个会话的运行态 |
| `wakepro_unsilence` | 提前解除沉默（会话级 / 用户级） |
| `wakepro_steps` | 查看 / 临时切换阶段开关（只改内存） |

`wakepro_trace` 的「纯读」是硬要求：调阈值时会反复试跑，如果试跑把防抖窗口
计数翻倍、把沉默期重置、把 Bot 消息队列塞进试跑过的句子，那调出来的阈值
在真实运行里一定不对。所以它做全量快照（成员 / 沉默 / Bot 消息 / 历史 /
防抖窗口）并在跑完后完整还原，连试跑期间新建的会话也会删掉。有专门的
`test_trace_does_not_pollute_state` 钉这条。

## 九、测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.wakepro.test_main -v
```

139 条，七块：

1. **文本工具** —— 半角/全角前缀、光前缀不算指令、机器人号段边界（含 6 个
   区间端点与 4 个非数字输入）、复读归一化
2. **语义打分** —— 五张词表的强/弱/否定/空/上限、长词优先、兴趣噪声与位置
   权重与半命中、相关性的高/低/隔离/噪声/模板句过滤
3. **状态** —— 成员惰性创建、成员上限淘汰最旧、Bot 消息队列截断、历史截断、
   会话按需创建、`reset`
4. **七个阶段** —— 防抖（零窗口/无发送者/窗口内合并/窗口外不合并/条数上限/
   命令重算/类型过滤）、阻塞（CD/过期/防抖绕过/机器人/复读/违禁词）、
   提及（@Bot/@唤醒词/@别人/通用/管理员/指令跳过/防抖跳过）、
   智能唤醒（沉默闸/指令跳过/延长/答疑/无聊/兴趣/相关性/概率/全不中/
   **延长先于相关性**）、指令（内置/前缀指令/前缀 LLM/前缀唤醒/无前缀/
   防抖跳过）、沉默（未唤醒不动作/三类触发/二次方缩放）
5. **流水线短路** —— 顺序写死、block 中断、mention 唤醒后继续、未启用跳过、
   步骤白名单/黑名单、`awake` 落盘、沉默在唤醒后生效
6. **防抖时间窗（端到端）** —— 假时钟推进：开窗 → 合并 → 过期、跨用户隔离、
   跨会话隔离、统计
7. **钩子与工具** —— 三个钩子（含全局黑名单、`silent` 标志、回复记录去重）、
   五个工具（含 `trace` 纯读、`unsilence` 两档、`steps` 切换）、
   清单默认值与原型一致、`SilentBlocked` 帧编码

## 十、与原插件的差异（速查）

| 项 | 原插件 | 本插件 |
|---|---|---|
| 触发时机 | `priority=99999` 的 `ALL` handler | `on_turn_begin` priority 10 |
| 唤醒表达 | `is_at_or_wake_command = True` | `Ctx.awake` |
| 丢弃表达 | `stop_event()` | `Blocked(silent=True)` |
| 防抖撤回 | `stop_event` + 摘 agent runner | **做不到**（只能合并后到者） |
| 状态分键 | `(platform_id, bot_id, gid)` | `(session_id,)` |
| Bot 消息记录 | `on_decorating_result` | `on_llm_response` + `on_turn_end` 兜底 |
| 指令名来源 | 处理器表反查 | `builtin_cmds` 清单 + 文本前缀 |
| 相关性 | jieba + TF-IDF | 字符 bigram + TF-IDF |
| 组件信号 | `At` / `Reply` | 文本 `@`（`Reply` 判不出） |
| HTTP 客户端 | aiohttp | urllib + `asyncio.to_thread` |
| 时钟 | `time.time()` | `time.monotonic()`（可注入） |

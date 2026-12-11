# promise-keeper

「言而有信」：记下群友的承诺，到点提醒、过半再提醒一次。
**状态：`partial`** —— 检测、存储、到期判定、文案都是真的；缺「主动出站」三件套（见文末）。

---

## 原插件做什么

`astrbot_plugin_promise_keeper`（353 行）。群里有人说「明天下午三点我把文档发你」，
说过就忘。插件做两件事：

1. **检测**：判断一句话是不是承诺，抽出「承诺内容」+「提醒时间」
2. **提醒**：到点提醒本人；行程过半再提醒一次

## AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 | 代价 |
|---|---|---|
| 本地训了小模型（`PromiseDetector`，`promise_detector/models/`） | `@filter.event_message_type(ALL)` 拦**每条**群消息，NN 粗筛（`confidence > 0.85`）才进下一步 | 模型文件缺失 → `self.detector = None` → 整个功能静默失效 |
| `context.get_using_provider()` | NN 过了再调 LLM **二次确认**（要 JSON 输出） | 白拿 AstrBot 的 LLM 路由 |
| `dateparser.parse(..., PREFER_DATES_FROM="future")` | 一行解析中文时间 | 第三方依赖 |
| `asyncio.create_task` + `while True: sleep(60)` | 自建 60 秒轮询发提醒 | 要进程常驻 + 主动发送通道 |
| `context.send_message(umo, chain)` | 提醒靠 `unified_msg_origin` 回原会话 | umo 是 AstrBot 的会话地址 |
| `self.html_render(tmpl, data)` + `image_result(url)` | 排行榜/承诺列表渲染成**图片** | 要内核的模板渲染与图片发送 |
| `Comp.At` vs qq_official 的 `<@openid>` | 提醒要兼容两种 @ 表达（`_build_reminder_chain` 专门分叉） | 平台差异处理 |

## 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 差在哪 |
|---|---|---|
| 本地 NN 检测 | **规则打分** `detect_promise()`：承诺动词 + 第一人称 + 时间表达 + 强承诺词 | 零依赖、可解释、能单测；**召回不如模型** |
| LLM 二次确认 | 保留配置项 `llm_confirm`，但没有可用的调用通道 | 宿主没有「插件主动调 LLM」的能力位 |
| `dateparser` | 自带 `timeparse.parse_due()`（纯标准库） | 模糊表达（「过两天」「月底」）→ 返回 `None`（当没定时间） |
| 60 秒轮询 | **内核 cron 调 `promise_check_due`** | 宿主无常驻调度器 |
| `context.send_message` | **不发**：把 `{kind, text, session_id}` 交出去 | 宿主无主动出站通道 |
| `html_render` 出图 | 纯文本 `format_ranking` / `format_user_promises` | 无模板渲染、无图片发送 |
| 双向 @ 兼容 | 统一纯文本 `@昵称` | 没有 At 组件 |

### 检测为什么能接受"规则代替模型"

原插件的 NN 是为了在**每条群消息**上跑（成本必须极低）。Jarvis 的钩子只在
「这一轮真被处理」时触发，量级完全不同，于是不需要粗筛。

规则的可解释性在这里是优势：`detect_promise` 返回 `signals`（`verb:答应` /
`first_person` / `due:day_word` / `strong_commitment`），用户问「为什么把我这句记下来了」
能直接答。模型的 0.87 概率答不了。

打分表（累加，上限 1.0）：

| 信号 | 分 | 理由 |
|---|---|---|
| 命中承诺动词 | +0.35 | 「会做某事」的词汇证据 |
| 第一人称 | +0.20 | 承诺必须是「我」做的 |
| 解析出明确时间 | +0.25 | 有 deadline 才可提醒 |
| 强承诺词（答应/保证/发誓/一定会） | +0.20 | 这类词几乎不用于玩笑 |
| 否定/疑问/转述 | **直接判否** | 「我才不」「他说他明天交」 |
| 疑问句尾（吗/呢/吧/？） | **直接判否** | 「我明天给你吗」是提问 |

两条额外的门：

- **弱承诺 + 没时间 → 不记**。「我帮你看看」记下来只会天天提醒废话。
  强承诺（「我保证处理」）没时间也记。
- **`min_confidence`** 可调门槛。测试里抬到 0.9 就能把 0.8 的弱承诺挡掉。

### 提醒为什么"只判定不标记"

`due_reminders()` 是**纯函数、只读**。标记 `reminded` 必须发生在**发送成功之后**
（`promise_ack_reminder`）。反过来做的话，一条消息发送失败就永久丢失提醒 ——
而发送失败在真实环境里是常态（用户退群、平台限流）。

冷却（`remind_cooldown_seconds`）防内核 cron 设太密时刷屏。

### 过半提醒的两个细节

- 总时长 < `halfway_min_seconds`（120 秒）**不发过半**：否则一个 2 分钟的承诺
  会在 1 分钟和 2 分钟各响一次。
- 到点了就**不再发过半**（`due_reminders` 里 `due` 分支后面是 `continue`）。

### 中文时间解析（`timeparse.py`）

支持：`3天后` / `半小时后` / `2个小时后` / `明天下午3点` / `今晚8点半` /
`下周五` / `周三` / `3月15日 14:00` / `18点` / `下午三点` / ISO 字面量。

两个实测踩过的坑（都有测试守着）：

1. **「2个小时后」** —— 量词「个」不进食正则的话，`num` 匹配不到，
   退化成「1小时后」。
2. **「今晚8点半」** —— 日词匹配走的是 `今晚` 分支，时刻部分只看到 `8点半`，
   会被当成早上 8 点。得把日词隐含的时段补进时刻（`_inject_period`）。

模糊表达（`过两天`、`月底`、`年底`、`有空的时候`）返回 `None`，**不猜**。

## 配置

| 键 | 缺省 | 说明 |
|---|---|---|
| `state_dir` | `""`（插件目录下 `var/`） | 承诺库落盘位置 |
| `max_due_days` | `365` | 解析事故保护：超过这个天数当没定时间 |
| `halfway_min_seconds` | `120` | 总时长小于它不发过半提醒 |
| `min_confidence` | `0.6` | 规则打分门槛 |
| `llm_confirm` | `true` | 预留（当前无 LLM 通道，只影响记录意愿） |
| `remind_cooldown_seconds` | `30` | 两次取提醒的最小间隔 |
| `kb_base_url` / `kb_api_key` / `request_timeout` | — | 预留（当前本插件不发 HTTP） |

## 工具与钩子

| 名称 | 类型 | 什么时候用 |
|---|---|---|
| `promise_observe` | tool | 「记一下我答应的事」「我明天三点交文档」 |
| `promise_check_due` | tool | **cron 周期调**：取待发提醒（不发） |
| `promise_ack_reminder` | tool | 真的发出去之后再调，标记已提醒 |
| `promise_ranking` | tool | 「谁最不靠谱」「承诺排行」 |
| `promise_list` | tool | 「我答应过什么」 |
| `promise_status` | tool | 「言而有信在跑吗」 |
| `on_turn_begin` | hook | 自动检测：每轮开始看一眼，是承诺就静默记下 |

钩子**永远返回 `Continue()`**：记录承诺不该改变对话走向；存储失败也不拦。

## 缺什么（如实）

三样「主动出站」能力，缺了它们这个插件只能"记"不能"催"：

1. **定时触发**。宿主没有常驻调度器。要内核 cron 周期性调 `promise_check_due`。
2. **主动发消息**。工具只能把 `{text, session_id}` 返回给调用方。
   需要内核侧「按 session_id 主动推送」的能力。
3. **图片渲染**。原插件的排行榜/列表是 `html_render` 出图，这里纯文本。

另外：**规则检测的召回低于原插件的 NN + LLM 双段**。明确漏掉的表达：

- 「回头弄」「等忙完这阵」这类口语（没有承诺动词也没有时间）
- 依赖上下文才能判定的承诺（"那我就这个了"）
- 多句复合承诺（只取第一条时间表达）

要补召回，最直接的路是给宿主加 LLM 能力位，让 `llm_confirm` 真正跑起来做二次判定。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins -p "test_*.py" -v
```

70 条。覆盖：中文数字（含全角）、时间解析全 11 类表达 + 模糊表达返回 None +
`max_days` 保护、检测的六类判否信号 + 强度门槛 + 内容抽取去时间、到期判定
（到点/过半/短承诺不提醒/已提醒不再发/不修改输入）、提醒文案、排行榜与列表渲染、
存储（重载/唯一 id/损坏降级/删空桶）、插件工具契约（取提醒不标记、
ack 分 kind、冷却）、钩子永远放行且存储炸了也不拦。

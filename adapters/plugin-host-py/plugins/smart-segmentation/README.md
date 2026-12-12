# smart-segmentation —— 智能分段

> 由 `astrbot_plugin_smart_segmentation` v1.0.0（680 行：`main.py` 532 /
> `smart_segmentation_logic.py` 267，去重后约 680）移植。
> 状态：**partial**。

## 原插件做什么

真人发消息是一条一条的，模型却写一大段。原插件把这大段按语义切成多条，
模拟「像朋友聊天那样」的节奏，并刻意处理括号里的动作/神态：

```
[1] 今天这台路由器的问题我查了一下，是电源适配器坏了。灯完全不亮，说明供电那一级就断了。
[2] 你可以先用别的 12V 适配器试一下，接口是 5.5×2.1 的。
[3] （笑）。
```

**第 3 条必须是独立的** —— 括号内容合进正文里读起来很怪，这是原文提示词里
写明的一条规则（「括号内的内容必须作为独立的一条消息单独发送」）。

## 原文的四段式（每一段都由一个 AstrBot 机制逼出来）

| 阶段 | 钩子 | 干什么 | 为什么必须分开 |
|---|---|---|---|
| 1 | `on_llm_response` | **再调一次模型**分段，结果按 `(session, sha1(文本))` 缓存 60 秒 | 只有这里拿得到「这条回复的完整文本」 |
| 2 | `on_decorating_result` | 把消息链替换成**首段**，其余登记为待补发 | 唯一能改消息链的时机 |
| 3 | `after_message_sent` | 首段发出后起后台任务，按延迟逐条补发 | 早发会乱序 |
| 4 | `_send_segment` | 补发时**复用原 event**，失败才 `context.send_message` | QQ 对「主动消息」限制严格：`event=None` 走主动通道会被 NapCat 拒（`retcode=1200`「无法获取用户信息」），症状是**只输出第一句** |

外加两个缓存陷阱：

- `_prepared_segments` 用 `(session, sha1(归一化文本))` 当键 —— 「拿到回复」与
  「发送前改写」是两个不同时机，中间只能靠文本哈希配对；
- `_send_guards` 计数防止补发期间又被 `on_decorating_result` 抓一遍（自噬）。

## Jarvis 里只能做一半：这里说清哪一半

**Jarvis 的一条回复只能是一个 `text`。** `on_llm_response` 的 `modified` payload
只有 `{"text": "..."}`：没有消息链、没有「多次发送」、没有 event 可以复用。

| 原阶段 | Jarvis 对应 | 结论 |
|---|---|---|
| 1 再调模型分段 | 插件 API **没有「插件调用模型」的通道**（`chat_provider` 的语义是「我提供一个模型」，不是「我调用别处的模型」） | 改成**本地确定性切分** |
| 2 替换消息链为首段 | 无消息链 | 改成把各段用 `\n---\n` **拼回一个 text** |
| 3 后台补发 | 无出站通道 | **缺口** |
| 4 复用 event 走被动回复 | 无 event | **缺口** |

所以本插件的交付契约是：

```
text: "第一段\n---\n第二段\n---\n（笑）。"
```

**适配器必须按 `SEGMENT_SEPARATOR`（`"\n---\n"`）拆开逐条发送**，
两条之间按 `calculate_send_delay` 的公式 sleep。

**这不是「假装切分生效」**：切分算得对、可单测、内容不丢；但「真的发多条」
不在插件能做的范围里，所以输出里带着明确标记，README、`status` 工具、
代码注释三处都写清了这条契约。

### 换成「本地确定性切分」而不是「假装调了模型」

原文的分段质量来自第二次模型调用（`build_segmentation_prompt`）。两条路：

1. 假装调了模型 → **假实现，不做**；
2. 把原文那套**规则**（括号独立成条、不在逗号处断、条数上限、去句号）做成
   确定性算法 → 质量不如模型，但**可复现、可单测、不花钱、不占延迟**。

选 2。原文的提示词与三种风格说明**完整保留**（`build_segmentation_prompt` /
`STYLE_GUIDES`），并通过 `smart_segmentation_prompt` 工具交出去 ——
需要模型级质量的调用方自己拿提示词去调模型，再把结果交给
`smart_segmentation_parse`。这条链路的三个工具是配套的。

## 原文逻辑函数：全部保留，一字未改

| 原文 | 这里 |
|---|---|
| `strip_thinking_content` | 同名，正则一字未改 |
| `is_action_only_text` | 同名 |
| `has_unbalanced_brackets` | 同名 |
| `merge_segments_balancing_brackets` | 同名 |
| `split_text_at_brackets` | 同名（含「未闭合括号不拆」的行为） |
| `split_segments_at_bracket_boundaries` | 同名 |
| `normalize_segments` | 同名（非列表/空列表抛 `ValueError`） |
| `extract_json_array_text` | 同名 |
| `parse_segments_from_model_output` | 同名（解析失败回退原文单段） |
| `build_segmentation_prompt` / `STYLE_GUIDES` | 同名 |
| `calculate_send_delay` | 同名（含 0–0.15s 抖动） |
| `hash_normalized_text` / `normalize_response_text_for_key` | 同名（sha1，只当键用） |

**新增**的是本地切分这一层：

| 函数 | 作用 |
|---|---|
| `split_sentences` | 按 `。！？!?…` 与换行断句，**不按逗号** |
| `pack_sentences` | 按 `target_chars` 贪心打包；超长单句独占一段（不硬切） |
| `merge_short_segments` | 短段并回；纯动作段（`（笑）`、`（笑）。`）例外，保持独立 |
| `is_action_like` | 剥掉尾随标点后判 `is_action_only_text` |
| `segment_locally` | 上面四步 + 括号独立 + 条数上限 |
| `join_segments` / `split_joined_text` | 用标记拼/拆（适配器与测试共用） |

## 与 `reply-dedup` 的顺序（重要）

两个插件都改 `on_llm_response` 的 `text`，方向相反：

| | `reply-dedup` | 本插件 |
|---|---|---|
| 动作 | **删**：只留最终答复，丢掉中间说明 | **切**：长文按语义拆段 |
| 方向 | 收缩 | 展开 |
| 优先级 | `90` | **`95`（晚于它）** |

顺序必须**先去重、再切分**。反过来的话，模型写的「好的，我来查一下。\n\n今天
家里晴。」会先被切成两条，`reply-dedup` 再看到两段也就无从判断哪段是中间说明，
最后把过渡语也发出去。

有一条测试钉住这个顺序（`test_priority_later_than_reply_dedup`）。

## 不切的情况（每条都有原因串）

`should_segment()` 返回 `(bool, 原因)`，`smart_segmentation_preview` 会把原因
交出来。判定顺序：

1. `enabled=false`；
2. 正文为空；
3. **整段是括号动作/神态** → 不切（原文规则，与长短无关，所以排在长度前）；
4. `only_when_longer_than_min_length` 且短于 `min_length`；
5. **正文里已含 `---` 标记** → 不切（避免自己的输出被二次切分）。

## 工具清单（5 个）

| 工具 | 参数 | 说明 |
|---|---|---|
| `smart_segmentation_preview` | `text`*, `max_segments`, `target_chars` | 试切，返回 `segments` / `would_rewrite` / `skip_reason` |
| `smart_segmentation_prompt` | `text`*, `style`, `max_segments` | 返回原文那套模型提示词 |
| `smart_segmentation_parse` | `raw`*, `original`, `max_segments` | 解析模型输出（含括号规则、失败回退） |
| `smart_segmentation_status` | — | 状态 + **能力缺口自述** |
| `smart_segmentation_delay` | `segment`* | 按原文公式算间隔 |

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | |
| `style` | `natural` | `natural` / `conservative` / `active` |
| `min_length` | `15` | 短于此不切 |
| `max_segments` | `8` | 最多几段，超出合并进最后一段 |
| `target_chars` | `60` | 每段目标字符（本地打包粒度） |
| `delay_base` / `delay_per_char` / `delay_max` | `0.35` / `0.015` / `1.2` | 延迟公式 |
| `show_segment_notice` | `true` | 每段末尾标 `（i/n）` |
| `only_when_longer_than_min_length` | `true` | |
| `log_enabled` | `false` | |

原 `provider_id` / `temperature` / `max_tokens` / `timeout_seconds` 四项
**已删** —— 它们只对「再调一次模型」有意义，而那条通道不存在。留着会让
运维以为调了模型。

## 缺什么（partial 的具体内容）

1. **真的发多条** —— 需适配器按 `SEGMENT_SEPARATOR` 拆开逐条 `send`，中间按
   `calculate_send_delay` sleep。插件侧到「交出带标记的 text」为止；
2. **模型级分段质量** —— 无「插件调模型」通道，只能本地规则；需要质量时用
   三件套（`prompt` → 外部模型 → `parse`）；
3. **延迟与「首段被动回复」的等价物** —— 原文复用原 event 走被动通道解决
   NapCat `retcode=1200`；Jarvis 侧没有 event，这条完全归适配器负责。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.smart-segmentation.test_main -v
```

78 条，不联网、不调模型：

- 原文纯函数 12 个全覆盖（thinking 剥离、六种括号函数、`normalize_segments`
  的两种抛错、哈希归一化、延迟公式与夹紧）；
- 模型输出解析（裸 JSON / ```json 围栏 / 垃圾回退 / 括号规则）；
- 本地切分（断句不按逗号、打包、超长单句独占、短段并回、动作段例外、
  条数上限、**内容不丢**、拼拆往返）；
- 钩子（切长文、短文不切、纯动作不切、二次不切、关开关、通知可关、
  其它 payload 键保留、优先级 95 > 90）；
- 工具 5 个 + 配置夹紧 + 清单。

## 踩过的坑

1. **`（笑）。` 不是「纯括号」。** `is_action_only_text("（笑）。")` 为 `False`
   （末尾是句号不是 `）`），于是短段合并把它并回正文，正好违反原文那条
   「括号内容必须独立成条」。加了 `is_action_like()`：剥掉尾随标点再判。
2. **`split_text_at_brackets` 遇到未闭合括号不拆。** 第一版测试以为它会拆成
   `["你好", "（没闭合"]`，实际是把剩余整段塞回 buffer 一起返回 —— 那是**对的**
   （拆一个没闭合的括号比留着它更糟）。改测试。
3. **`PLUGIN_ID` 与目录名不一致。** 第一版 `PLUGIN_ID = "smart_segmentation"`，
   目录与 `plugin.toml` 是 `smart-segmentation`，清单测试直接红。统一连字符。
4. **判定顺序影响原因串。** 纯动作检查原本排在长度门槛之后，于是
   `should_segment("（动作）")` 返回的是「字数不够」而不是「括号不切」。
   把纯动作提到长度之前 —— 它「结构上就不该切」，与长短无关。
5. **`pack_sentences` 的边界是 `<=`。** 三段各 4 字、target=12 时正好装下，
   期望两段是错的。改成用 target=8 才断开。

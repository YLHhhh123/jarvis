# emoji-like

按情绪给消息贴表情。

**状态：`partial`** —— TG 反应**已实现**，**仍缺**：QQ 贴表情与主动调模型。

`telegram.set_message_reaction` 已实现（翻译成 Bot API `setMessageReaction`），
实测 `emoji_apply` 返回 `applied=true`。

**仍缺**：
- `qq.set_msg_emoji_like` 不在 `CATALOG` —— QQ 上贴不出去，只能走 TG；
- 判情绪若要用模型，需要「插件主动调模型」的能力位（现退化为关键词规则）。

---

原状态说明（保留）：情绪判定（模型输出解析 + 关键词规则）、表情挑选、
跟随判定、状态表情计划全部可用；**QQ 侧贴不出去**（缺
`qq.set_msg_emoji_like`），Telegram 侧能贴（`telegram.set_message_reaction` 有）。

## 原插件做什么

`astrbot_plugin_emoji_like`（705 行）：

- 群消息进来时按概率给消息贴表情；情绪由一次 LLM 调用判断（返回
  `{"emotion": "开心"}`），再按「情绪 → QQ 表情 id」映射随机挑；
- 跟随群友已经贴的表情（看 `group_msg_emoji_like` notice）；
- `/贴表情 <数量>` 给被引用的消息贴表情；
- 「思考中 / 用工具 / 完成 / 出错」四个状态各贴一个表情（合并自 `iamthinking`）。

## AstrBot 的什么机制迫使它那样实现

1. **情绪只能问模型**，且**要缓存**（`event.extra["emotion"]`）—— 一条消息里
   多个环节要情绪时只调一次。
2. **表情 id 是 QQ 的私有编号（1–434）**，配置里用 `"开心：1 2 3"` 字符串表达。
   TG 只能用原生 emoji reaction，所以有 `TG_EMOTION_EMOJI` 那张表。
3. **`set_msg_emoji_like` 一次只能贴一个**，要循环 + `sleep(emoji_interval)` 防限流。
4. **跟随别人的表情要看原始 notice**：`post_type == "notice"` +
   `notice_type == "group_msg_emoji_like"` + `is_add != False`，
   还要排掉自己（否则自己贴完又触发自己）。

## Jarvis 里换成什么

| 原来的东西 | 现在 |
|---|---|
| `_build_prompt` | `build_emotion_prompt()`，返回 `{system, user}` |
| `_parse_llm_response` | `parse_emotion_json()`，剥 ``` 围栏，**坏 JSON 抛异常不吞** |
| `parse_mapping_list` | `parse_emotion_mapping()`，中英文冒号、id 范围过滤、去重 |
| `get_emoji_ids` | `pick_emoji_ids()`，`rng` 可注入 |
| `EmotionJudger.judge_emotion` | 拆成「有模型输出就解析 / 没有就关键词」两条路 |
| `random.random() < prop` | `decide_should_like(prob, rng=)` |
| `_follow_reaction_notice` | `should_follow_reaction()`，返回 `(follow, ids, reason)` |
| `_followed_reactions` dict | `DedupeWindow` 对象，时钟注入 |
| `TG_EMOTION_EMOJI` | `EMOTION_TO_TG_EMOJI` + `emotion_to_tg_emoji()`（带别名归一） |

**新增一层「关键词降级」**：`guess_emotion_by_keywords()`。宿主没有
`llm.generate`，所以除了吃模型输出，还给一套纯规则。这不是假装 AI ——
返回值里 `source` 会明确写 `"provided"` / `"keywords"` / `"none"`，
调用方一眼能看出情绪从哪来。

**修了一个原实现的隐患**：`get_emoji_ids` 里 `random.sample(pool, k=min(...))`
在 `pool` 为空（情绪映射写坏）时会抛 `ValueError`。现在先判空。

## 需要的平台动作

| 动作 | 语义 | 现状 |
|---|---|---|
| `session.context` | 平台名、chat_id | ✅ |
| `telegram.set_message_reaction` | 加 emoji reaction | ✅ |
| `qq.set_msg_emoji_like` | 给消息贴 QQ 表情 | ❌ 缺 → `unsupported` 里如实列出 |
| `llm.generate` | 插件主动判情绪 | ❌ 缺 → 用 `emoji_emotion_prompt` 拿 prompt，交给内核 |

QQ 侧的降级不是「假成功」：`emoji_apply` 返回 `ok=false` +
`unsupported=["qq.set_msg_emoji_like"]` + `reason` 里写清原因。

## 工具

| 工具 | 说明 |
|---|---|
| `emoji_emotion_prompt` | 拼判情绪的 prompt（不调模型） |
| `emoji_parse_emotion` | 解析模型返回的 JSON |
| `emoji_guess_emotion` | 关键词降级判情绪 |
| `emoji_pick` | 挑表情 id（`seed` 可复现） |
| `emoji_apply` | 贴表情（TG 走 reaction） |
| `emoji_follow_reaction` | 判断要不要跟随别人的表情（含去重） |
| `emoji_thinking_state` | 四种状态的表情计划（只出计划） |
| `emoji_mapping` | 查看情绪映射 |
| `emoji_capabilities` | 缺口 |

## 测试

```
python -m unittest discover -s plugins/emoji-like -p "test_*.py"
```

94 条。**所有随机都用 `random.Random(seed)`** —— 没有一条用例靠运气。
去重窗口用注入时钟。

覆盖：情绪归一 5、prompt 3、解析 9、关键词 5、映射 9、挑选 9、TG 映射 3、
概率 4、跟随 13、去重 9、工具 24、清单 4。

## 缺什么（一句话）

判情绪（两条路）、挑表情、判定跟随、规划状态表情都是真的；**QQ 上贴不出去**
（缺 `qq.set_msg_emoji_like`），Telegram 能贴。

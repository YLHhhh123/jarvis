# msg-search

在历史里找「倒数第 N 条 @了我 / 含某段话」的消息。
**状态：`partial`** —— 平台群历史读取与引用发送这两块能力在 Jarvis 里没有对应实现，
见文末「缺什么」。

---

## 原插件做什么

`astrbot_plugin_msg_search`（160 行）两个命令：

- `/谁at我 [序号] [轮数]` —— 往前翻，找**倒数第 N 条 @ 了我**的消息，引用它
- `/搜消息 <文本> [序号] [轮数]` —— 同上，按文本找

关键是**倒数第 N**：不是"第一条"，是第 N 条。所以要能跨页累计命中数。

## AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 | 为什么 |
|---|---|---|
| `event.bot.api.call_action("get_group_msg_history", ...)` | 历史**不在** AstrBot 里，要经 OneBot 协议向 NapCat 要 | AstrBot 只持有当前消息，历史在 QQ 侧 |
| `message_seq` 游标 + `reverseOrder=True` | 每轮取 200 条，用**本批最旧一条**的 `message_id` 当下一轮游标 | 服务端游标语义是"从这个 seq 往回"，用最新那条会原地打转 |
| 段数组（`[{"type":"at","data":{"qq":...}}, {"type":"text",...}]`） | 逐段扫、只认 `type=="at"` | @ 不是文本，是独立段类型 |
| `event.chain_result([Reply(id=...), Plain("↑")])` | 结论是**引用**那条消息 | 引用要 `message_id`，复述内容不等于引用 |
| `AiocqhttpMessageEvent` 类型标注 | 整个插件绑死 aiocqhttp | 只有这个平台有 `call_action` |

## 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 结果 |
|---|---|---|
| `get_group_msg_history` | **没有等价能力** | 缺 |
| `message_id` + `Reply` | **帧协议里没有"引用一条平台消息"** | 缺 |
| 段结构（at / image / text） | `GET /v1/session/{id}` 只给拼好的纯文本 | 缺 |
| 群维度 | 会话按 `session_id` 分，没有「群」这一层 | 缺 |
| 反向后翻页 | 会话历史一次全给，无分页 | 不需要 |

所以这个插件**不是**原功能的搬运，而是**换数据源的降级实现**：

### 可用的部分：`msg_search_history`

对 `GET /v1/session/{id}` 的 `turns` 做子串检索。响应形状（`server_mode::SessionInfoResponse`）：

```json
{"ok": true, "session_id": "qq:1", "exists": true, "turn_count": 3,
 "turns": [{"user": "...", "assistant": "...", "at_ms": 1700000000000, "executed": false}],
 "summary": {"text": "...", "covered_turns": 6},
 "last_active_ms": 1700000000000}
```

能回答：「我们之前是不是聊过 X」「那次说的原话是什么」「什么时候说的」。
**不能**回答：「谁 at 我」（turns 里没有发送者 id，也没 @ 段）。

两个细节：

- `exists: false` 是 **200**，不是 404（沿用 `DELETE /v1/session/{id}` 的幂等口径）。
  所以「会话不存在」和「后端挂了」在文案上是分开的两句。
- `summary` 是被压缩掉的更早历史。它命中时**单独报一段**：说明"更早聊过"，
  但给不出具体轮次 —— 混进 `hits` 会让人以为能定位到某一句。

### 保留的算法：`find_nth_hit`

原插件的核心算法与平台无关，留在 `main.py` 里并单测覆盖：
`nth` 从 1 起、跳过命令自身、`target_id` 优先于 `target_text`。

**一处有意偏离**：原实现写 `for msg in reversed(round_messages)`，但
`reverseOrder=True` 的返回**已经是新的在前**，再 `reversed` 就变成从最旧往新数 ——
`nth=1` 返回的是"这一页里最早"那条。那是 bug，不是意图（用户要"最近那条"）。
这里按文档意图实现（从新往旧数），测试里 `test_first_from_the_end` 守着。

### 显式的缺口：`PlatformHistory`

```python
class PlatformHistory:
    available = False
    def fetch_page(self, group_id, *, cursor="", count=200): raise PlatformHistoryUnavailable(...)
```

刻意不实现、也不假装实现：调用直接抛 `PlatformHistoryUnavailable`，
工具回「这个功能在 Jarvis 里还缺一块」而不是空结果 —— 空结果会被误读成
「群里没人 at 你」。

## 配置

| 键 | 缺省 | 说明 |
|---|---|---|
| `page_size` | `200` | 原插件的每轮条数（保留作参照；当前用不上） |
| `max_query_rounds` | `10` | 原插件的最大轮数（保留作参照） |
| `allow_session_fallback` | `true` | 关了之后工具只报缺口，不去查会话历史 |
| `session_id` | `""` | 缺省会话；留空则每次调用都要显式传 |
| `kb_base_url` | `http://127.0.0.1:8787` | Jarvis 服务地址（会话端点也在这个服务上） |
| `kb_api_key` | `""` | `[server.api_keys]` 非空时必须给 |
| `request_timeout` | `15.0` | 单次 HTTP 超时 |

## 工具

| 工具 | 什么时候该用 |
|---|---|
| `msg_search_history` | 「我们之前是不是聊过 X」「那次说的原话」 |
| `msg_search_capability` | 「你能帮我翻群聊天记录吗」「能引用那条消息吗」—— 如实说缺口 |
| `msg_search_find_nth` | 手上已有一批消息数组，要找倒数第 N 条命中 |

## 缺什么（如实）

要让这个插件变成 `complete`，宿主侧要补三样：

1. **读平台群消息历史的能力位**。建议形状：
   `{"type": "history_query", "group_id": "...", "cursor": "...", "count": 200}`
   → `{"messages": [{"message_id", "sender_id", "sender_name", "at_ms", "segments": [...]}]}`
2. **`message_id` 的透传**。段协议里得能带平台消息标识，否则引用不了。
3. **引用发送的表达**。当前 `ToolResult` 只能回文本，没有"引用某条消息"的语义。

在这三样补齐之前，任何声称"能翻群记录并引用"的实现都是假的。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins -p "test_*.py" -v
```

43 条。覆盖：段匹配（at / text / image 不误命中）、倒数第 N 的边界
（N 超出、N=0、跳过自身、别人的 @ 不算）、跨页累计、游标取最旧一条、
会话检索、`exists=false` 口径、会话服务不可达、能力报告如实、命中侧展示。

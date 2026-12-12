# tattle

LLM 告状机：模型决定告状时把内容私聊发给接收人，附证据；同一人反复违规自动封禁。

**状态：`partial`** —— 平台部分**已实现**，**仍缺**：拉历史与合并转发。

**原缺什么**：告状消息发不出去（`message.send_text` 没人实现）。
**现在**：已通 —— 实测 `complain_to_receivers` 给两个接收人各发一条。

**仍缺**（都不是「没实现」，是**目录里没有这个动作**）：
- `qq.get_group_msg_history` —— 拉最近消息当证据；现状是证据由调用方传；
- 合并转发卡片 —— `ToolResult` 只有 `content` 字符串，证据只能内联（原插件也有这条 fallback）。

**另**：`session.context` 受 P0-1 影响（宿主 `session_id` 为空），
拿不到发信人时告状里的「来源」会是空的。

---

原状态说明（保留）：文案模板、证据格式化、封禁/解禁/列表、禁言钩子全部
实现并测试；**证据只能内联成文本**（没有合并转发），**历史要调用方给**
（没有拉历史）。

## 原插件做什么

`astrbot_plugin_tattle`（909 行）：

| 入口 | 作用 |
|---|---|
| LLM 工具 `complain_to_receivers` | 模型觉得某群友过分时调用；私聊发给接收人 + 附最近消息证据 |
| `on_turn_begin` 级拦截（`priority=10000`） | 被封的人消息直接 `stop_event` |
| `/tattle_bans` | 管理员看封禁列表 |
| `/tattle_unban <uid>` | 管理员解禁 |

## AstrBot 的什么机制迫使它那样实现

1. **没有「禁止某人交互」的抽象。** 只有「抢在一切 handler 之前
   `stop_event()`」这一条路 —— 所以 `priority=10000`，封禁状态自己写
   `ban_state.json`。
2. **发私聊有两条路。** 首选
   `context.send_message("<umo>:FriendMessage:<uid>")`，失败退回 OneBot
   `send_private_msg`。两条都失败才算失败。
3. **证据卡片自己拼。** `send_private_forward_msg` 要 node 列表，
   `{"type":"node","data":{"id":message_id}}` 能原样渲染图片和 @；
   客户端不认 id node 就手工重建每个段。
4. **模板占位符自己替换。** 七个 `{...}`，正则替换，未知占位符原样保留。

## Jarvis 里换成什么

| 原来的东西 | 现在 |
|---|---|
| `_format_hours` | `format_hours()`，含「极小正数抬到 0.1」那条细节 |
| `_render_safe_template` | `render_template()`，未知占位符**原样保留** |
| `_render_message` | `render_complaint()`，模板缺 `{evidence}` 时追加 |
| `_flatten_message_segments` | `flatten_segments()`，标签表驱动 |
| `_format_evidence*` | `format_evidence()` / `format_evidence_entry()` |
| `_is_newest_first` / `entries[-count:]` | `is_newest_first()` / `normalize_history()` |
| `_violations` / `_bans` 两个 dict | `BanTable` 对象，时钟注入，含 JSON 往返 |
| `_record_violation` | `BanTable.record_violation()`，滑动窗口 + 封禁期不累计 |
| `_lift_ban` | `BanTable.lift()`，`qq:123` 与 `123` 都认 |
| `stop_event()` | `Blocked(reason=...)` —— **不用 `silent`** |
| `send_private_msg` 兜底 | 不需要：`message.send_text` 一步到位 |

**为什么钩子不用 `silent`**：原插件 `event.stop_event()` 之外还会
`yield event.plain_result(封禁提示)`。也就是「拦下 + 告诉他为什么」。
`Blocked(reason=...)` 正好是 Jarvis 里这个语义；用 `silent=True` 会让用户
以为机器人坏了。这是一条刻意的选择，测试里有一条
`test_banned_reason_is_not_silent` 钉住它。

## 需要的平台动作

| 动作 | 语义 | 现状 |
|---|---|---|
| `session.context` | 发送者、平台、会话 | ✅ |
| `message.send_text` | 私聊发文本 | ✅ |
| `qq.get_group_msg_history` | 拉最近消息当证据 | ❌ 缺 → 证据由调用方传 `evidence` |
| `qq.send_forward_card` | 合并转发卡片 | ❌ 缺 → 证据一律内联 |

降级不是假的：`complain_to_receivers` 返回的 `missing` 里明确列出这两个，
`note` 里也写明「证据已内联成文本发出，没有做成卡片」。

## 工具与钩子

| 入口 | 说明 |
|---|---|
| `complain_to_receivers` | 告状（逐接收人容错，一个失败不影响其他人） |
| `tattle_bans` | 封禁列表 |
| `tattle_unban` | 解禁（清违规记录） |
| `tattle_ban_status` | 查单人状态（不改状态） |
| `tattle_render` | 只渲染不发（也不记违规） |
| `tattle_capabilities` | 缺口 |
| `on_turn_begin`（priority 10000） | 封禁闸 |

## 测试

```
python -m unittest discover -s plugins/tattle -p "test_*.py"
```

111 条。封禁时钟注入（`clock=lambda: 1000.0`），不真等一小时。

覆盖：小时格式 5、模板 8、清理 1、接收人 5、段压平 10、证据 18、封禁表 22、
键 4、封禁列表 2、钩子 10、工具 22、清单 4。

## 缺什么（一句话）

告状文案、封禁、解禁全是真的；**证据只能内联文本**（缺合并转发），
**历史要别人给**（缺拉历史）。

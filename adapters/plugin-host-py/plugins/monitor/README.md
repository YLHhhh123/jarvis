# monitor

群消息转发监控：把被监听群的新消息转发到监听群。
**状态：`partial`** —— 判定与状态是真的；**每一个平台动作都缺**。

---

## 原插件做什么

`astrbot_plugin_monitor`（163 行，**无配置项**）四个功能：

| 命令 | 作用 |
|---|---|
| `/监听 [群号]` | 让当前群开始监听另一个群 |
| `/取消监听` | 停掉 |
| `/抽消息 [群号] [数量]` | 管理员把某群最近 N 条历史以合并转发搬到当前群 |
| `/回复 (引用群号) 内容` | 管理员借 bot 往指定群发一句话 |

外加 `@filter.event_message_type(ALL)` 钩子：被监听群有人说话 → 自动转发到所有
监听它的群，转发完 `event.stop_event()` 让这条消息不再进 LLM。

## AstrBot 的什么机制迫使它那样实现

**这个插件 100% 是平台能力，没有一丝业务逻辑。** 每行都在调 AstrBot 的平台通道：

| 机制 | 用在哪 |
|---|---|
| `event.get_group_id()` / `get_sender_name()` | 「这条消息属于哪个群、谁说的」 |
| `event.get_messages()` 找 `Reply` 段 | 「是不是引用回复」（是就不转发，防循环） |
| `event.message_str` | 转发正文 |
| `bot.get_group_msg_history(group_id, count)` | `/抽消息` |
| `bot.send_group_msg(group_id, message)` | 转发与 `/回复` |
| `bot.send_group_forward_msg` / `send_private_forward_msg` | `/抽消息` 的合并转发 |
| `Comp.Node` | 转发节点载荷 |
| `filter.permission_type(ADMIN)` | `/抽消息` 与 `/回复` 的管理员门 |
| `event.stop_event()` | 转发完阻止消息继续进 LLM |
| ``re.findall(r"\d{6,10}", text)`` | 从引用文本/命令文本里抠群号 |

`monitor_map` 是**内存字典**（`dict[int, int]`）：重启即丢，原插件没做持久化。

## 在 Jarvis 里换成什么做法

**没有一行能照搬。** 宿主的能力边界：

- **收**：只有 `HookCall`，payload 里没有 `group_id`、没有 `sender_name`、没有段结构
- **发**：只有 `ToolResult.content` 一个字符串。没有「发到指定群」、没有「合并转发」、
  没有「引用」、没有「阻止传播」

所以只保留**判定与状态**，平台动作全部抽象掉：

| 原实现 | Jarvis | 状态 |
|---|---|---|
| `monitor_map` 内存字典 | `MonitorStore` 落 JSON | 可用（**改进**：重启不丢） |
| 从文本抠群号 | `extract_group_ids()` | 可用 |
| 该不该转发（有引用就不转） | `should_forward()` | 可用 |
| 转发文案 `[来自群X的Y]\n正文` | `build_forward_text()` | 可用 |
| 监听方查询 | `listeners_for()` | 可用 |
| `bot.send_group_msg` | `PlatformChannel.send_group_text()` | **缺** |
| `bot.get_group_msg_history` | `PlatformChannel.fetch_history()` | **缺** |
| `send_group_forward_msg` + `Comp.Node` | `build_forward_nodes()` 产出节点结构（**不发**） | **降级** |
| `event.stop_event()` | 没有等价钩子结论 | **缺** |
| `filter.permission_type(ADMIN)` | 钩子 payload 里没有权限位 | **缺** |

### `PlatformChannel` 为什么不假装可用

```python
@dataclass
class PlatformChannel:
    available: bool = False
    def send_group_text(self, group_id, text): raise PlatformUnavailable(...)
    def fetch_history(self, group_id, *, count=20): raise PlatformUnavailable(...)
    def send_forward(self, group_id, nodes, *, private_user=""): raise PlatformUnavailable(...)
```

如果 `send` 假装成功返回 `None`，调用方会以为消息发出去了 —— 而用户什么都收不到。
那比明说缺口糟得多。所以三个方法**全部抛** `PlatformUnavailable`，文案里带
「原实现走 OneBot 的 get_group_msg_history / send_group_forward_msg」。

### 钩子为什么永远 `Continue()`

`on_turn_begin` 只做一件事：把"本该转发什么"记进 `_last_decision`，供
`monitor_last_decision` 查询。它**不拦**，两个理由：

1. 宿主没有「阻止传播」的钩子结论。`Blocked` 是拦下当代请求让用户看到一句
   拒绝 —— 语义完全不同（那是"我不回答"，不是"这条别进 LLM 但消息照发"）。
2. 就算拦下也发不出去 —— 平台通道不可用。拦了只会让用户的正常提问石沉大海。

## 已知行为（如实）

**`\d{6,10}` 会从更长的数字串里截前 10 位。** `"12345678901"` → `1234567890`。
这是原实现的正则行为，我没有改成 `\b\d{6,10}\b` —— 原插件正是靠这个宽松匹配
从「群 123456 的消息」这种文本里抠号的，收紧会破坏那个用法。
`test_long_run_takes_first_ten_digits` 如实记录。

## 配置

| 键 | 缺省 | 说明 |
|---|---|---|
| `state_dir` | `""`（插件目录下 `var/`） | 监听关系落盘位置 |
| `max_history` | `1000` | 一次抽查的条数上限 |
| `max_text_bytes` | `1200` | 转发文案字节上限 |
| `skip_quoted` | `true` | 引用回复不转发（防循环） |
| `kb_base_url` / `kb_api_key` / `request_timeout` | — | 预留（当前不发 HTTP） |

## 工具与钩子

| 名称 | 类型 | 什么时候用 |
|---|---|---|
| `monitor_follow` | tool | 「监听 123456」 |
| `monitor_unfollow` | tool | 「取消监听」 |
| `monitor_list` | tool | 「现在在转哪些群」 |
| `monitor_decide` | tool | 「这条会不会被转走」—— 只判定 |
| `monitor_extract_history` | tool | 整理历史成节点（不发） |
| `monitor_capability` | tool | 「能不能把那个群的消息转过来」—— 如实说缺口 |
| `monitor_last_decision` | tool | 排查：最近一次钩子判定 |
| `on_turn_begin` | hook | 记录判定（永远放行） |

## 缺什么（如实）

要让这个插件变 `complete`，宿主/内核侧要补六样：

1. **按群号发消息**。`{"type":"send", "group_id": ..., "segments": [...]}` →
   `{"ok": bool, "message_id": ...}`。
2. **读群历史**。`{"type":"history", "group_id", "count", "cursor"}`。
3. **合并转发**。帧里要有 `node` / `nodes` 段类型。
4. **阻止传播**。钩子结论要能表达「这条消息不发、但不要给用户看到拒绝」——
   现在的 `Blocked` 会回一句 reason 给用户，语义不对。
5. **会话元信息**。钩子 payload 要带 `group_id` / `sender_id` / `sender_name` / `segments`。
6. **权限位**。payload 里要有「这个发送人是不是管理员」。

前四条是平台协议，后两条是上下文补全。在这六样补齐之前，任何声称"能转发群消息"
的实现都是假的。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins -p "test_*.py" -v
```

56 条。覆盖：群号提取（单个/多个/太短/超长截断/空/非字符串）、引用段识别
（reply/quote 别名/纯文本/空/非 mapping）、转发判定（正常/空正文/私聊/引用/
关闭 skip_quoted/早退顺序）、文案格式（逐字对齐原实现/空昵称占位/字节截断）、
监听方查询、节点结构（OneBot 形态/按用户过滤/纯文本兜底/缺 sender/非 mapping）、
群号解析优先级（引用文本优先）、存储（重载/覆盖返回旧值/删除/损坏降级）、
插件（follow 落盘/自监听拒绝/缺参/替换/unfollow 两种/decide 三种/截断/
extract_history 缺口两种/channel 三个方法都抛/能力报告/钩子放行且记判定/
钩子无群号跳过/钩子异常不拦）。

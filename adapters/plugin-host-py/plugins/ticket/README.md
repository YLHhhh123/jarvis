# ticket

工单系统：`/工单 <内容>` 全员可提交 → 投递到管理员群 → 管理员批处理 → 提交人收执。
**状态：`partial`** —— 平台部分**已实现**，问题出在接线。

**原缺什么**：`message.send_text` 没人实现，提交能记账但 `delivered=false`。
**现在**：该动作是框架层通用动作，实测 `ticket_submit` 走到
`platform_api.call` 并拿到 `delivered=true`（假客户端注入下）。

**仍缺**：宿主注入的 `session_id` 为空 → 真实部署里选路失败（P0-1）。

另有一条**不是缺口**：`is_admin` 由调用方传入 —— `ToolCall` 帧不带 `ident`，
插件无从自己判定（有意的边界，不猜权限）。

---

## 原插件做什么

`astrbot_plugin_ticket` v2.1.0（901 行）。七条命令：

| 命令 | 谁能用 | 作用 |
|---|---|---|
| `/工单 <内容>` | 全员 | 提交，每人最多 `max_open_tickets` 条未处理 |
| `/我的工单` | 全员 | 看自己的未处理工单与剩余额度 |
| `/工单详情 <编号>` | 本人或管理员 | 看完整内容 |
| `/撤销工单 <编号>` | 本人 | 撤回未处理的，释放额度 |
| `/处理工单 <编号...>` | 管理员 | 批量标记已处理（一次最多 20 条） |
| `/工单列表` | 管理员 | 全部未处理工单 |
| `/工单报告 [范围]` | 管理员 | 统计报告，推到报告群体 |

工单投递到**固定群**，而提交可能来自任意会话 —— 所以必须能用
「指定会话发送」的接口，`event.send()` 不够。

## AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| `context.send_message(session, chain)` | 唯一能「往别的会话发」的接口。原插件所有投递都走它 |
| `event.unified_msg_origin` | 工单里必须存 `origin_umo`，处理完按它回执 |
| `client.call_action("get_group_list")` | **平台侧没有「按名字找群」的 API**，只能拉全量群列表自己匹配群名/群号，还要 TTL 缓存 |
| `get_kv_data` / `put_kv_data` | 工单表是插件 KV，读改写要 `asyncio.Lock` |
| `GreedyStr` | 普通 `str` 参数只取第一个空格前的词，正文会被截断 |
| `@filter.command` | 七条命令注册 |

第三条是最别扭的：`_find_ticket_group()` 遍历所有 aiocqhttp 适配器实例 →
`get_client()` → `call_action("get_group_list")` → 逐个比 `group_name == target or group_id == target`，
还要处理「客户端未就绪」「取群列表失败」「一个适配器都没加载」三种失败，
最后拼一句人话原因。这段代码存在的唯一理由是**平台缺一个按名查群的 API**。

## 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 语义差异 |
|---|---|---|
| `get_kv_data` / `put_kv_data` | 插件目录 `var/tickets.json`，`threading.Lock` + `.tmp` 原子替换 | 宿主是单进程；`threading.Lock` 同时覆盖事件循环线程与工具线程 |
| 拉全量群列表按名匹配 | **直接配 `ticket_group_id`**，走 `message.send_text` 直投 | 「按名找群」整套逻辑删掉 —— 那是平台缺陷的绕法，这里没有那个缺陷 |
| `context.send_message(umo)` | `platform_api.call("message.send_text", chat_id=..., text=...)` | 缺能力时如实报差什么，不吞异常 |
| `asyncio.Lock` | `threading.Lock` | 钩子在事件循环线程、工具在线程池，asyncio 锁只能覆盖一半 |
| `@filter.command` 七条 | 八个 `@tool`（七个命令 + 一个状态查询） | 内核 v3 只有 `ToolCall` |
| `MessageChain([Plain(text)])` | 纯文本 | 工具只返回字符串，不再需要包装 |

### 哪些是纯逻辑，一行没减

- `next_id` 分配与持久化
- `max_open_tickets` 配额（按用户、只算未处理）
- 状态机 `open` / `done` / `cancelled`
- 批量处理：编号解析（`3 4 5`、`#3，4、5` 混排）、保序去重、跳不存在与已结束、`BATCH_MAX=20`
- `archive_keep_done` 归档裁剪（未处理一条不丢，已结束留最近 N 条）
- 报告：范围归一化（`all`/`open`/`today` + 中文别名）、处理率、来源平台分布、提交排行前 5、未处理明细、`report_show_content` 开关
- `_brief` 摘要（空白折叠 + 34 字截断）
- 权限：`manage_admin_only` / `report_admin_only` / 本人才能撤销与详情

### 投递失败的处理

**不回滚、不假装成功、不吞异常。** 提交时投递失败返回：

```json
{"ok": true, "ticket_id": 1, "delivered": false,
 "delivery_note": "平台能力缺失：message.send_text（宿主未注入平台客户端）",
 "message": "工单 #1 已记录，但投递失败：…"}
```

`ok=true` 是因为**工单确实记账了**（`/我的工单` 能查到）；`delivered=false` 让
调用方能区分「提交成功」与「提交并通知成功」。这两个维度不能混成一个布尔 ——
混了以后用户会以为提交失败而重复提交，撞配额。

## 配置

`plugin.toml` 的 `[config]`：

| 键 | 缺省 | 说明 |
|---|---|---|
| `enabled` | `true` | 总开关 |
| `ticket_group_id` | `""` | 投递目标（群号 / chat_id）。**留空 = 能记账但投不出去** |
| `ticket_group_name` | `""` | 仅展示用，不参与匹配 |
| `max_open_tickets` | `5` | 每人未处理上限（1–100） |
| `manage_admin_only` | `true` | 处理/列表是否仅管理员 |
| `notify_group_on_handle` | `true` | 处理与撤销后通知工单群 |
| `notify_reporter_on_handle` | `true` | 处理完给提交人回执 |
| `list_limit` | `30` | 列表与报告最多展示几条（1–200） |
| `max_content_chars` | `800` | 单条正文上限（10–5000） |
| `archive_keep_done` | `200` | 已结束工单保留条数（0 = 不裁剪） |
| `report_admin_only` | `true` | 报告是否仅管理员 |
| `report_show_content` | `true` | 报告里是否带正文摘要 |
| `state_path` | `var/tickets.json` | 工单表落盘路径（相对插件目录） |

环境变量覆盖：`JARVIS_PLUGIN_TICKET_<KEY>`。

## 工具

| 工具 | 什么时候该用 |
|---|---|
| `ticket_submit` | 「我要反馈 / 提个工单 / 报个问题」 |
| `ticket_mine` | 「我提过什么 / 我的工单 / 还有几条额度」 |
| `ticket_detail` | 「看看工单 3 写了什么」 |
| `ticket_cancel` | 「撤销工单 3」 |
| `ticket_handle` | 管理员「处理工单 3 4 5」 |
| `ticket_list` | 管理员「工单列表 / 还有什么没处理」 |
| `ticket_report` | 管理员「出个工单报告」 |
| `ticket_status` | 排查「工单提交了没反应」 |

工具参数里的 `user_id` / `user_name` / `chat_id` / `group_id` / `platform` /
`is_admin` 都由**内核侧**根据会话上下文填写。内核不给 `user_id` 时提交会被拒
（`reason=no_identity`）—— 工单不能匿名，匿名就没法回执。

## 缺什么（如实）

1. **`message.send_text` 需要宿主注入平台客户端。** 当前宿主只提供
   `chat`/`hooks`/`tools`，没有平台通道。没注入时：
   - 提交能记账，但 `delivered=false`，`delivery_note` 写明缺哪个动作
   - 处理/撤销能改状态，但群通知与提交人回执发不出去
   - `ticket_status` 的 `can_deliver` 为 `false`，`notes` 里写清原因

   接上平台后由 `platform_api.set_client()` 注入一次，**本插件一行不用改**。

2. **`is_admin` 由调用方传入，不由插件判定。** 原插件的 `event.is_admin()`
   读的是平台事件里的 `role`。Jarvis 的钩子/工具没有这个字段，本插件不猜 ——
   传 `is_admin=false` 就按非管理员处理。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins/ticket -p "test_*.py" -v
```

69 条。覆盖：编号解析（`#` / 全角 `＃` / 混排分隔符 / 去重）、`brief` 折叠与截断、
范围归一化、归档裁剪（未处理不丢 / 已结束留最近 N / `0` 不裁）、提交与配额
（按用户隔离 / 空内容 / 超长 / 缺身份 / 停用）、投递四种结局（缺能力 / 空目标 /
成功 / 客户端抛异常）、我的与详情权限、撤销（配额回收 / 他人 / 已处理 / 重复）、
批量处理（跳过原因 / 上限 / 权限 / 操作者记录 / 回执投递 / 无 origin_chat 跳过）、
列表（分页提示 / 权限 / 排除已结束）、报告（计数 / 三种范围 / 平台与用户排行 /
隐藏正文 / 非法范围 / 投递）、状态、存储（坏文件备份 / 原子持久化 / 归档生效）、
注册表（八个工具名 / 描述非空 / schema 形状）。

投递全部走 `plugin_test_support.RecordingClient`，**不发任何外部 HTTP**。

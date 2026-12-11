# tg-kit

Telegram 工具集：命令菜单过滤 + TG 专属能力（reaction / 投票 / 置顶 / 论坛话题 / URL 按钮）。

**状态：`partial`** —— 纯逻辑全部实现并测试，平台动作全部走 `platform_api` 抽象层。

## 原插件做什么

`astrbot_plugin_tg_kit`（487 行，合并自 `tg_menu` 与 `tg_toolkit`）：

1. **菜单过滤**：Telegram 的 `/` 菜单会把所有命令都列出来，包括一堆管理员命令。
   插件把菜单重设成「只留普通用户能用的」。
2. **TG 工具箱**：`/react`、`/投票`、`/置顶`、`/取消置顶`、`/话题`、`/网页按钮`。

## AstrBot 的什么机制迫使它那样实现

| 机制 | 后果 |
|---|---|
| `collect_commands()` 只看插件是否启用、**不按权限过滤** | 管理员命令全冒进菜单，只能靠遍历 `star_handlers_registry` 反查 `PermissionTypeFilter(ADMIN)` |
| 适配器每 `telegram_command_register_interval`（默认 300s）重注册 | 插件设过的菜单会被冲掉 → 必须「延迟覆盖 + 周期复查」 |
| `event.client` 是 python-telegram-bot 的 `ExtBot`，未初始化时读任何属性都抛 | 原实现用「读 `client.token` 是否抛异常」探测就绪 |
| 超级群 group_id 形如 `<chat_id>#<message_thread_id>` | 真 chat_id 要砍 `#` 后缀 |
| 适配器只注册 `MessageHandler`，没有 `CallbackQueryHandler` | 只能做 URL 按钮，做不了回调按钮 |

## Jarvis 里换成什么

- **菜单过滤的判定逻辑原样保留为纯函数** `select_menu_commands()`：
  判定顺序（插件不活跃 → 禁用的 → 子命令 → 名字不合法 → deny → admin_only → 取首个描述）
  与原实现逐条对齐，`clean_desc()` 也是（首行 / 压空白 / 截 30 / `Command:` 占位兜底）。
- **调度抽成 `MenuSyncLoop`**：`delay` 与 `sleep` 可注入，所以「先等 20 秒 →
  覆盖一次 → 每 240 秒复查」这个顺序本身能被测试断言，不用真睡。
- **就绪探测换成能力探测**：不再猜 `ExtBot` 有没有初始化，而是问
  `platform_api.supports("telegram.send_poll")`。缺能力时给的是**动作名**，
  不是"客户端未就绪"这种和用户无关的话。
- **chat_id / message_id 提取**保留 TG 的 `#` 砍尾与「引用优先」。

## 需要的平台动作（宿主当前一个都没有）

| 动作 | 语义 |
|---|---|
| `session.context` | 当前会话上下文（platform / chat_id / sender_id / message_id / reply_message_id） |
| `host.list_commands` | 宿主注册的全部命令及元数据（name / aliases / description / admin_only / parent / enabled / plugin_active） |
| `telegram.delete_my_commands` | 清空机器人命令菜单 |
| `telegram.set_my_commands` | 覆盖设置命令菜单（`[{command, description}]`，≤32 字符、仅 `[a-z0-9_]`） |
| `telegram.set_message_reaction` | 给消息加 emoji 反应；`emoji=None` 表示撤销 |
| `telegram.send_poll` | 创建投票（2~10 选项） |
| `telegram.pin_chat_message` | 置顶消息 |
| `telegram.unpin_chat_message` | 取消置顶 |
| `telegram.create_forum_topic` | 论坛群建话题 |
| `telegram.send_url_button` | 带内联 URL 按钮的消息 |

缺任何一个 → 对应工具抛 `PlatformCapabilityMissing`，异常里写明动作名、
必需参数、以及「当前宿主只有 chat/hooks/tools」。

## 工具

| 工具 | 需要平台 | 说明 |
|---|---|---|
| `tg_kit_capabilities` | 否 | 列出必需动作与缺哪些 |
| `tg_kit_menu_preview` | `host.list_commands` | 预览过滤结果，不改菜单 |
| `tg_kit_menu_apply` | + `telegram.delete/set_my_commands` | 真改菜单 |
| `tg_kit_react` | `session.context` + `telegram.set_message_reaction` | 加/撤反应 |
| `tg_kit_poll` | + `telegram.send_poll` | 建投票 |
| `tg_kit_pin` | + `pin` / `unpin` | 置顶 / 取消 |
| `tg_kit_topic` | + `telegram.create_forum_topic` | 建话题 |
| `tg_kit_url_button` | + `telegram.send_url_button` | 发 URL 按钮 |

## 测试

`python -m unittest discover -s plugins/tg-kit -p "test_*.py"` → 56 条。
覆盖：菜单过滤 13 条判定路径、描述清洗 6 条、chat_id/message_id 提取 8 条、
参数解析 8 条、调度顺序 3 条、工具层 18 条（含缺能力抛异常与参数断言）。
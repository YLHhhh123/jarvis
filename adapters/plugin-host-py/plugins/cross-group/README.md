# cross-group

`/跨群 <群号> <命令>` —— 在任意群的上下文里执行原命令，结果回显到当前会话。

**状态：`partial`** —— 解析、权限阈值、命令匹配、防递归全部实现并测试；
只有「在目标群执行」这一步依赖平台动作。

## 原插件做什么

`astrbot_plugin_cross_group`（222 行，从 `astrbot_plugin_core_admin` 拆出）。
超管在自己的群或私聊里发 `/跨群 123456 禁言 @小明 30`，那条命令就去群 123456 执行。

## AstrBot 的什么机制迫使它那样实现

- **「在哪个群执行」编码在 event 对象里**（`get_group_id()` / `unified_msg_origin` /
  `message_str`）。所以只能造一个 `_RedirectEvent` 包住原事件、覆写这几个成员、
  其余属性透传。
- **命令 handler 全在一个全局注册表里**，每个挂一串 `event_filters`。
  于是插件得自己遍历注册表、自己跑 filter 链、自己 `await handler.handler(...)`、
  自己从返回的 `MessageChain` 里抠文本。
- 由此产生三条它自己代码里写明的经验：
  1. **必须挡递归** —— 它自己也在注册表里，不跳过就「跨群调跨群」无限套娃
  2. **必须只挑命令类 handler** —— 纯事件钩子没有命令名，任何消息都匹配
  3. **`GreedyStr` 不能带默认值** —— 否则 `CommandFilter` 把它当普通参数，
     只捕获到群号、命令串被丢掉
- **权限是 `@require_tier(2)`**（中级超管及以上），未装 `builtin_commands_extension`
  时退化成「必须是管理员」。

## Jarvis 里换成什么

- **「执行哪条命令」变成纯函数** `match_command()`：在命令表上按名字/别名匹配，
  跳过禁用项、跳过所属插件未激活的项、跳过 `blocked`（默认含 `跨群`/`xq`/`crossgroup`，
  防递归）。命令表来自 `host.list_commands` —— 与 tg-kit 用的是同一个动作，
  但两插件**互不依赖**。
- **「在目标群执行」变成一个动作** `command.dispatch_in_group(group_id, command_text)`。
  不再造 `_RedirectEvent`、不再自己跑 filter 链 —— 那是宿主的事。
- **权限用 `auth.resolve_tier(user_id)`**，阈值仍是 2。`tier_allows()` 对非法输入
  一律判 0（不给「猜出来」的机会）。
- **参数解析 `parse_cross_group_args()`** 保留原实现的宽松度：
  `re.search(r"\d{5,}")` 抠群号、只按**第一个空白**切一刀（`禁言 @小明 30`
  不能被切成三段）。

## 需要的平台动作（宿主当前都没有）

| 动作 | 语义 | 缺了会怎样 |
|---|---|---|
| `session.context` | 拿发送者 id | 无法校验权限 |
| `auth.resolve_tier` | 查用户分级权限（0=无，2=中级超管及以上） | 无法判权限，直接拒绝执行 |
| `host.list_commands` | 宿主命令表（name / aliases / enabled / plugin_active） | 无法判断命令是否存在 |
| `command.dispatch_in_group` | 在目标群上下文执行命令串，返回该命令的文本结果 | **无法执行** —— 这就是整插件缺的那一步 |

`dry_run=true` 只要 `host.list_commands`，不碰 `auth` 与 `dispatch`，
所以在当前宿主上**可以先用它验证解析与匹配对不对**。

## 工具

| 工具 | 需要平台 | 说明 |
|---|---|---|
| `cross_group_run` | 全部四个（`dry_run` 时只要命令表） | 主入口 |
| `cross_group_parse` | 无 | 只解析群号 + 命令串 |
| `cross_group_capabilities` | 无 | 列出必需动作与缺哪些 |

## 测试

`python -m unittest discover -s plugins/cross-group -p "test_*.py"` → 36 条。
覆盖：参数解析 7 条、命令匹配 10 条（含防递归三条）、权限阈值 4 条、
工具层 13 条（含「缺 `auth.resolve_tier` 抛哪个」「缺 `dispatch` 抛哪个」
与 dry-run 不碰执行）、清单一致性 1 条。
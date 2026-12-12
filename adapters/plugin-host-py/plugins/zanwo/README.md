# zanwo

给群友的 QQ 名片点赞：`赞我` / `@某人 赞`、订阅每日自动点赞、查谁赞了我。

**状态：`partial`** —— 平台部分**已实现**，问题出在接线，不在本插件。

`qq.send_like` / `qq.get_stranger_info` / `qq.get_profile_like` 三个动作此前
「登记了但没人实现」；现在框架层已把它们翻译成 OneBot 原生调用
（`send_like` / `get_stranger_info` / `get_profile_like`），实测能真发。

**仍缺**：宿主注入的 `session_id` 是空串，执行部对每个动作都报 `NoPlatform`，
于是 `session.context` 拿不到「我是谁」。详见 `docs/PLUGIN-STATUS.md` 的 P0-1。
**谁能补**：`host.py` 把当前帧的 `ident.session_id` 写进平台客户端。
**影响**：不传 `user_id` 的「赞我」路径失效；显式传 `user_id` 的路径正常。

## 原插件做什么

`astrbot_plugin_zanwo`（239 行，从 `astrbot_plugin_entertainment` 拆出）：

- `^赞.*` 正则触发 → 给自己或 @ 到的人点赞（一次 10 个、最多 5 轮 = 50）
- `/订阅点赞` / `/取消订阅点赞` / `/订阅点赞列表`，靠 `zanwo_date` 记「今天做过没」
- `/谁赞了bot`（管理员）—— 查点赞明细并渲染成图

三套回复语池（成功 11 条 / 已达上限 8 条 / 陌生人 8 条）随机挑一句，
带 `{username}` / `{total_likes}` 占位符。

## AstrBot 的什么机制迫使它那样实现

1. **点赞没有幂等接口，上限也没规范错误码。**
   OneBot 的 `send_like` 一次最多 10 个，凑 50 要连调 5 次；上限怎么表达各实现
   （NapCat / go-cqhttp / LLOneBot）都只在错误 message 里写人话。原实现只能
   `except ActionFailed` 后 `if "已达" in msg / elif "权限" in msg / else` 猜语义。
2. **每天一次靠自写配置。** AstrBot 没给这个量级的插件定时钩子，所以每次点赞后
   `config.save_config()` 写当天日期，下次比对。
3. **`@filter.regex(r"^赞.*")` 当触发**：用户不会规规矩矩打 `/赞我`，
   而是「赞我」「赞一下」「赞赞」，正则比命令名宽容。
4. **`Comp.At` 的 `qq` 是字符串**，还要排掉 `self_id`（自己）。

## Jarvis 里换成什么

- **「错误文案 → 结局」做成表** `LIKE_ERROR_SIGNALS = (("已达","limit"), ("权限","permission"), ...)`。
  原实现的分支语义一字不改，只是从 if-else 变成数据，以后加信号不用改代码。
- **`like_user()` 显式返回 `LikeOutcome`**：`total_likes` / `rounds` /
  `category` / `terminated_by` / `error` 全都有确定值。
  原实现在「第一次就抛异常」的路径上有个可能未定义的 `error_reply`，这里没有。
- **`category` 的口径与原实现一致**：`reply = success if total_likes > 0 else error_reply`
  —— 只要赞出去一个就算成功；中途撞上限的事实单独记在 `terminated_by`。
- **`PlatformCapabilityMissing` 不参与错误分类**：否则「宿主没接平台」会被
  报成「对方是陌生人」，两个完全不同的原因混成一个。
- **`DailyGuard`** 注入时钟，`should_run(has_subscribers=)` 纯判定。
- **`targets_from_context()`** 保留原规则：`赞我` → 自己；否则取 @ 列表并排掉自己；
  两者都没有 → 空（不猜）。
- **`is_trigger()`** 保留 `^赞` 正则。

## 需要的平台动作（宿主当前都没有）

| 动作 | 语义 | 缺了会怎样 |
|---|---|---|
| `session.context` | 会话身份、`self_id`、`at_ids`、消息文本 | 不知道赞谁 |
| `qq.get_stranger_info` | 查 QQ 资料（至少 `nickname`） | **可降级** —— 拿不到昵称只是文案难看，不阻断点赞 |
| `qq.send_like` | 给某人名片点赞 `times` 次；已达上限/无权限时必须抛异常 | **无法点赞** |
| `qq.get_profile_like` | 查机器人收到的点赞明细 | `/谁赞了bot` 不可用 |

注意 `qq.send_like` 的错误**必须是异常**（`raise`），不能返回 `{"ok": False}`：
原实现靠 `ActionFailed` 的文案判断结局，本插件保留了这个契约，
写进动作语义里（`CATALOG` 的 `qq.send_like` 说明）。

## 工具

| 工具 | 需要平台 | 说明 |
|---|---|---|
| `like_qq_profile` | `session.context` + `qq.send_like` | 主入口（`target=self` 或明确 QQ 号） |
| `like_qq_profile_from_message` | 同上（`dry_run` 只要上下文） | 按消息算目标，模拟原正则触发 |
| `like_subscribe` / `like_unsubscribe` / `like_list_subscriptions` | `session.context`（可传 `user_id`） | 订阅管理 |
| `like_run_daily` | `qq.send_like` | 手动跑一次每日订阅 |
| `like_who_liked_me` | `qq.get_profile_like` | 点赞明细 |
| `like_capabilities` | 无 | 必需动作与缺哪些 |

## 测试

`python -m unittest discover -s plugins/zanwo -p "test_*.py"` → 56 条。
覆盖：语池 4（含 11/8/8 条计数与关键原句）、错误分类 6、文案渲染 5、
点赞轮次 9（含断点、零轮、缺能力不归类）、目标解析 7、每日守卫 5、
工具层 19、清单 1。
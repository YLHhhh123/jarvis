# bot-guard

刷屏识别：1 小时限流 → 文本验证码 → bot 标记 → 永久禁 LLM → 每日一次提醒 → 管理员解封。
**状态：`partial`**（四条降级在文末，都写清了缺什么）

---

## 原插件做什么

`astrbot_plugin_bot_guard` 1.0.0（1016 行）。四道防线：

1. **重复消息兜底**：按 OneBot `message_id` 去重，挡 bridge 多实例重复上报
2. **1 小时滑窗计数**：只统计**主动行为**（引用 / 艾特机器人 / 私聊 / 指令）；
   群聊里被关键词、情感分析被动触发的不计；戳一戳不算
3. **GIF 验证码**：Pillow 逐帧画 12 帧（干扰线 9 条 + 噪点 120 个 + 数字抖动）
4. **判定 bot**：答错 2 次或超时 → 打标记 → **永久禁用该用户 LLM** →
   每个自然日只提醒一次 → 管理员 `/botguard release` 解除

## AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| 内核 handler 按 `-priority` 降序排，每个 handler 前检查 `is_stopped()` | 层1 必须用 `priority=2_147_483_640` 抢**最早**，否则命令处理器已经先跑了 |
| `event.stop_event()` | 唯一能拦断后续一切的手段，天然静默 |
| `result.chain = []` | 出站兜底：清空消息链 = 不发 |
| 四个钩子点（事件级 / waiting_llm / llm_request / decorating_result） | **同一个判定要重复执行四遍**，赌「总有一层能赶上」 |
| `event.is_private_chat()` / `is_wake_up()` / `At` 组件 / `Reply` 组件 | 「这是不是主动行为」只能从事件对象上四下拼 |
| `message_obj.raw_message` 字典 | `message_id` 藏在原始事件里，还要三级兜底（属性 → 原始字典 → 内容哈希+秒） |
| Pillow | 动态 GIF 必须依赖第三方库 |

「四层重复判定」是这个插件最显著的特征。它不是在解决四个问题 ——
是**同一个问题在四个时机各解决一次**。

## 在 Jarvis 里换成什么做法

Jarvis 只有 4 个钩子、没有 handler 流水线、没有 `stop_event`、没有消息链。
所以四层塌成**两个钩子**：

| 原层 | Jarvis | 等效性 |
|---|---|---|
| 层1 事件级 `stop_event()` | `on_turn_begin` 的 `Blocked` | **更彻底**：内核直接结束整轮，一次模型都不调 |
| 层2 waiting_llm + llm_request | `on_llm_request` 的 `Blocked` | 等效，且 `stage != decide` 时主动跳过（见下） |
| 层3 decorating_result 清链 | **无对应物** | Jarvis 没有「结果装饰」阶段 |
| 层4 出站 | 无 | 同上 |

`on_llm_request` 在 `stage=summarize` / `summarize_internal` 时**主动放行**：
那一轮的 `decide` 已经判定过，在汇总阶段再拦会让「模型回答到一半被掐断」，
用户看到的是残缺回复而不是拒绝。

### 完整保留的纯逻辑

| 组件 | 说明 | 原实现 |
|---|---|---|
| `SlidingWindow` | 1 小时滑窗，按窗口裁剪，`maxlen=1000` 上限 | `deque(maxlen=1000)` + 手动 `popleft` |
| `SeenSet` | 去重环形队列，超 2000 条淘汰最老 | `seen_ids` 列表 + `del seen[:n-2000]` |
| `message_id_of` | `message_id` 优先，否则内容哈希 + **秒级**时间 + 用户键 | 三级兜底，第三级同口径 |
| `Pending` | 验证码状态：`code` / `ts` / `fails` | `pending[uid] = {code, ts, fails}` |
| `evaluate()` | 六条分支：停用 / 已标记 / 验证中 / 重复 / 非主动 / 超阈值 | 分散在 `guard_message` 与 `_handle_captcha_reply` |
| `BotState` | `counts` / `marked` / `pending` / `notified_day` / `notified_once` / `seen_ids` | 同名字段全保留 |
| `NotifyLog` | 每日一次通知的独立记账文件 | 原实现的 `admin_notify.json` |

`evaluate()` 把判定从钩子里**抽出来**：钩子只有两个返回点但分支有六条，
混在一起以后「为什么这条被拦」只能靠日志猜。现在它返回一个带
`kind` / `count` / `duplicate` / `proactive_signal` 的诊断字典，测试直接断言它。

### 验证码不过滤去重（关键细节）

原实现注释：验证码回复**不走去重**，避免连续输错被当成重复消息。
本插件保留这条：`pending` 存在时优先消费，完全绕开 `SeenSet`。
否则 `fails` 永远到不了 `MAX_FAILS`，人就永久卡在验证里。

### 每日一次通知先落盘再返回

`NotifyLog.should_notify()` 在返回 `True` 之前就写进了 `sent_day`。
理由是并发下两个请求可能同时问「今天通知过吗」，先落盘才能保证只回一次。

## 配置

| 键 | 缺省 | 说明 |
|---|---|---|
| `enabled` | `true` | 总开关 |
| `hourly_limit` | `60` | 1 小时允许的主动行为条数 |
| `captcha_ttl` | `180` | 验证码有效期（秒） |
| `captcha_length` | `4` | 位数（1–8） |
| `max_fails` | `2` | 连续答错几次判定 bot |
| `unban_group` | `""` | 告知去哪个群申请解封 |
| `admin_contact` | `机器人管理员` | 告知联系谁 |
| `state_path` | `var/state.json` | 状态文件（相对插件目录） |
| `notify_path` | `var/admin_notify.json` | 通知账（与状态分开） |
| `log_blocked` | `true` | 拦截日志（走 stderr） |
| `proactive_private` | `true` | 把「`group_id` 缺席且有 `sender_id`」算主动 |
| `proactive_command` | `true` | 指令前缀算主动 |
| `proactive_at` | `true` | 文本里的 `@token` 算主动 |

环境变量：`JARVIS_PLUGIN_BOT_GUARD_<KEY>`。

## 工具

| 工具 | 什么时候该用 |
|---|---|
| `botguard_status` | 「我怎么被限流了 / 我的状态 / 防护开着吗」（含降级项自查） |
| `botguard_list` | 管理员「有多少人被拦了 / 名单」 |
| `botguard_release` | 管理员「给他解封 / 恢复某人」 |
| `botguard_mark` | 管理员人工确认刷屏账号 |
| `botguard_reset` | 管理员「误触发了，清一下计数」 |

## 缺什么（四条，如实）

### 1. GIF 验证码做不到（零依赖）

原实现用 Pillow 逐帧画 12 帧。宿主是**零第三方依赖**，不引 Pillow。
降级为**文本验证码**：

```
请回复下面这 4 位数字完成验证（无需加空格）：

    3 8 4 1
```

- 同一套 `code` 生成、同一套 TTL、同一套失败计数与判定 —— 只有「呈现方式」变了
- 代价：脚本能直接读文本码。所以真正的防线是**频率 + 去重**，验证码是提醒不是墙
- `botguard_status` 的 `captcha_kind="text"` / `captcha_gif_supported=false` 如实报

### 2. 钩子 payload 里没有 `group_id`

`docs/PLUGIN-HOOKS.md` 写明三个入口的请求体**都没有群 id**，内核一律留 `None`。
所以**按群判定不可用**（原插件其实也没按群判，它按「是否私聊 + 是否主动」判）。

分键降级为：

- **滑窗按 `session_id`**（协议里唯一稳定的会话标识）
- 没有 `session_id` 就用 `platform:sender_id`
- 两个都没有 → **全局单桶 `"_"`**，并在 `botguard_status` 报 `identity_available=false`
- **标记按人**（`platform:sender_id`）而不是按会话 —— 同一个人在私聊和群里
  该被同一份标记拦住

### 3. 「主动行为」拿不到消息组件

原插件的四个判据里两个（`At` 段 / `Reply` 段）需要消息组件，payload 只有
`user_text`。降级口径：

| 原判据 | 降级判据 | 是否守住原意 |
|---|---|---|
| `event.is_private_chat()` | `group_id` 缺席 **且** 有 `sender_id` | 近似（协议说「缺席 ≠ 私聊」，所以只在有 sender 时成立） |
| `event.is_wake_up()` | 文本以 `/` `!` `#` `／` `！` `＃` 开头 | 等效（与 `cmd-guard` 同口径） |
| `At` 段指向机器人 | 文本里有 `@token` 或 `@全体成员` | 近似（段已被适配器渲染成文本） |
| `Reply` 段 | **无对应** → 判不出来，按非主动 | 少算一条 |

取舍方向是**宁可少算一次，也不要误伤正常用户** —— 原注释也写「被动触发不计入」。
`botguard_status` 的 `proactive_signals` 列清当前能识别哪几种。

### 4. 没有「真正不发消息」

原插件层3/层4 能一条消息都不发。`docs/PLUGIN-HOOKS.md` 的 v4 加了
`Blocked.silent`，但宿主 `frames_v3.Blocked` **还没有这个字段**
（`to_json()` 只输出 `decision` + `reason`）。

所以本插件的静默路径（已标记用户当天已提醒过 / 重复消息）：
- 返回 `Blocked(reason="")`，并在诊断里标 `silent=True`
- `botguard_status` 报 `silent_supported=false`

宿主补上 `Blocked.silent` 后，只需在 `_outcome()` 里多传一个字段 —— 出口已经
留好了（`_outcome` 里读 `result["silent"]`）。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins/bot-guard -p "test_*.py" -v
```

71 条。覆盖：`ident` 三规则（只留有值的键 / 缺 ident 为空 / 顶层平铺兼容 /
三种分键降级）、四条主动判据（含「群聊纯文本算被动」「引用判不出来」）、
去重（同秒同文碰撞 / 跨秒不碰 / 跨用户不碰 / 环形淘汰）、滑窗（窗口边界 /
裁剪 / `maxlen` / 死桶清理）、验证码全路径（出题 / 答对重置 / 容忍夹杂文字 /
答错重出 / 两次答错判定 bot / 超时重出 / 验证中不去重）、标记与永久禁
（当日只提醒一次 / 隔天再提醒 / 解封恢复 / 标记清计数）、两个钩子的结论形状
（含 `summarize` 跳过、`messages` 回退、静默空 reason）、五个工具、两个持久化
文件（含坏文件降级与 `seen_ids` 裁到 2000）、注册表（钩子 priority < 100）。

测试用**注入假时钟**（`plugin.clock`），不 sleep、不依赖真实时间。

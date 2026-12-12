# 插件状态总表

> 64 个已移植插件。**这份表是唯一真源**：`plugins/_platform/test_action_status.py`
> 会校验它覆盖了每一个插件、且每个 `partial` 都被归进一个缺口组。

## 一、这份表为什么存在

`partial` 这个标记此前混着两种完全不同的意思：

| 含义 | 例子 | 现在好了吗 |
| --- | --- | --- |
| **缺平台能力** —— 逻辑对，但宿主没有调用通道 | `ticket` 发不出工单通知 | ✅ 已通 |
| **缺协议 / 能力位** —— 宿主根本没有那类数据或事件 | `monitor` 拿不到别人的群消息 | ❌ 还没有 |
| **缺目录外动作** —— 要的动作不在 `platform_api.CATALOG` | `music.send_card` | ❌ 还没有 |
| **缺宿主注入** —— 动作在 `host_api`，但没人注入实现 | `host.list_commands` | ⚠️ 待接线 |

不分开写，读者会以为「平台动作补完了，49 个就都能用了」。**实际不是。**

## 二、当前平台能力（唯一权威）

| 层 | 动作数 | 内容 |
| --- | --- | --- |
| 框架层通用（`GENERIC_ACTIONS`） | 2 | `message.send_text` / `session.context` |
| 框架层媒体（`MEDIA_ACTIONS`） | 2 | `message.send_image` / `message.send_file`（要平台 `supports_media`） |
| 平台专属 | 20 | QQ 9 / Telegram 8 / 微信 3（要平台实现 `call_action`） |
| **`platform_api.CATALOG` 合计** | **24** | 全部有实现 |
| 宿主能力（`host_api.CATALOG`） | 4 | `host.list_commands` / `host.list_personas` / `media.download` / `auth.resolve_tier` |
| 明确不存在 | 1 | `command.dispatch_in_group` —— Jarvis 没有命令分发器 |

**这 24 个动作在适配器层已逐个实测可执行**（`adapters/core/tests/test_action_errors.py`
对每个动作都断言它真的走到了平台的原生调用）。

**但「实现了」不等于「插件能发出去」** —— 见第五节的两条未修阻断。

## 三、状态总表

组别：**A**=平台已通（仍有非平台缺口） · **B**=要宿主注入 · **C**=缺目录外动作或能力位

| 插件 | 状态 | 组 | 仍缺什么 |
| --- | --- | --- | --- |
| `account-link` | `partial` | A | `session.context` 已实现，但生产链路拿不到 `session_id` → 见 P0-1。 |
| `at-all` | `partial` | A | `qq.send_group_at_all` + `message.send_text` 均已实测能真发；无剩余平台缺口。仍缺：`qq_official` 通道的 at 段降级由适配器自报。 |
| `broadcast` | `partial` | A | 文本广播 `message.send_text` 已通。仍缺：列目标/转发原消息/撤回/拉历史四个动作不在 CATALOG（`forwarded=false`）。 |
| `forward-parser` | `partial` | A | `message.get_forward` 不在 CATALOG；且钩子只给 `user_text`，看不到消息链结构。 |
| `kb-inbox` | `partial` | A | 审批通知 `message.send_text` 已通（实测 `notified` 路径走通）。仍缺：引用消息入口（要适配器喂 `inbox_normalize`）、主动调模型（只出 prompt）、`yt-dlp` 代下载。 |
| `music` | `partial` | A | 文本模式 `message.send_text` 已通。仍缺：`music.send_card` / `send_record` 不在 CATALOG、歌词图片渲染无图像库、多轮等待无 `session_waiter`。 |
| `portrayal` | `partial` | A | `qq.get_stranger_info` 已通（实测拿到 profile）。仍缺：翻群历史、把 prompt 装进会话人格、主动调模型三项都不在目录。 |
| `quote-timer` | `partial` | A | `message.send_text` / `message.send_image` 均已实现。仍缺：语音/视频段无动作；**没有自走定时器**（需内核 cron 驱动 `timer_run_due`）。 |
| `tattle` | `partial` | A | 告状 `message.send_text` 已通（实测两个接收人各一条）。仍缺：`qq.get_group_msg_history`（证据靠调用方给）、合并转发（证据只能内联）。 |
| `ticket` | `partial` | A | 投递 `message.send_text` 已通（实测 `delivered=true`）。仍缺：`is_admin` 需调用方传入（工具帧不带身份）。 |
| `update-notice` | `partial` | A | 发布 `message.send_text` 已通。仍缺：`qq.get_group_info`（绑定时取群名，可手填降级）。 |
| `webchat` | `partial` | A | 发消息 `message.send_text` 已通。仍缺：`qq.list_conversations` / `qq.get_message_history` 不在 CATALOG；WebSocket 降级为 2 秒轮询。 |
| `wx-binder` | `partial` | A | `weixin.request_login_qr` / `poll_login` / `create_bot` + `message.send_image` 全部实现。仍缺：写完配置后的热加载需宿主提供平台重载通道。 |
| `zanwo` | `partial` | A | `qq.send_like` / `get_stranger_info` / `get_profile_like` 全部实现（实测真发）。仍缺：无。 |
| `cmd-index` | `partial` | B | `host.list_commands` 已迁到 `host_api`（有实现），等宿主注入 `HostCapability`；另缺唤醒信号 `ident.is_at_or_wake`。 |
| `qqprofile` | `partial` | B | 4 个 `qq.*` 资料写入动作全部实现（实测 `set_qq_profile` 真发）；`host.list_personas` / `media.download` 已进 `host_api`，等注入。 |
| `tg-kit` | `partial` | B | 8 个 `telegram.*` 全部实现；`host.list_commands` 已进 `host_api`，等注入。 |
| `ai_bridge` | `partial` | C | `command.dispatch_in_group` 不存在；`host.invoke_tool` 不在任何目录；私聊无等价通道。 |
| `bot-guard` | `partial` | C | 缺消息组件（`At` / `Reply` 段）与 `group_id`；GIF 需 Pillow（零依赖已降级为文本码）。真静默已可用。 |
| `cascade-router` | `partial` | C | 换模型需要内核在构造请求时吃 `on_llm_request` 返回的 `model` 字段（协议已支持，内核侧待接）。 |
| `chat-memory-kb` | `partial` | C | 缺调度器；KB 无取全文 API（滚动档案退化）；门控退化；不能主动调模型。 |
| `cmd-guard` | `partial` | C | 拦得下但没有命令分发器承接；真静默已可用（`Blocked.silent` 已落地）。 |
| `cross-group` | `partial` | C | `auth.resolve_tier` / `host.list_commands` 已进 `host_api`；`command.dispatch_in_group` 明确不存在（无命令分发器）。 |
| `emoji-like` | `partial` | C | `telegram.set_message_reaction` 已通（实测 `applied=true`）。仍缺：QQ 贴表情 `qq.set_msg_emoji_like` 不在 CATALOG；判情绪需主动调模型（可退关键词规则）。 |
| `feature-toggle` | `partial` | C | 只能拦整轮，不能按插件跳过；`group_id` 缺失；写操作无权限门。 |
| `game_vm` | `partial` | C | 14 个 `vm.*` 动作全不在 CATALOG（缺 VM 控制桥）。 |
| `group-llm-guard` | `partial` | C | 判定完整；缺 `group_id`（拿不到就放行）。 |
| `group_album` | `partial` | C | 业务完整；缺 NapCat 扩展 API（相册列表/上传）与消息链取图。 |
| `ignore-user` | `partial` | C | `scope=all` 可用；用户/群维度需 `ident.group_id`（`ident` 里 `sender_id` 有，`group_id` 靠调用方显式传）。 |
| `jm_downloader` | `partial` | C | 下载/打包可用；投递与 AES 加密 zip 无能力。 |
| `kb-topic-ask` | `partial` | C | 缺 `ident.sender_name`（展示名）；单库；文档不分页；片段拼正文。 |
| `mm-router` | `partial` | C | `host.list_providers` 与 `llm.generate` 不在任何目录；换模型靠 `on_llm_request` 的 `model` 字段。 |
| `model-switch` | `partial` | C | 同上：判定/规则/日志都对，切换能否真发生取决于内核是否消费 `payload.model`。 |
| `monitor` | `partial` | C | 六样全缺：按群发/读历史/合并转发/真阻止/会话元信息/权限位。 |
| `msg-search` | `partial` | C | 缺群历史读取、`message_id` 透传、引用发送；`ident.sender_name` 也缺（见下）。 |
| `payqr` | `partial` | C | 找图/配文可用；发图要 `message.send_image`（已实现）且适配器声明 `supports_media`。 |
| `pc-remote` | `partial` | C | `host.pc_agent` 不在目录（需真 Agent）；截图/键鼠未做。 |
| `pokepro` | `partial` | C | 发戳走自带 `PokeTransport`（`qq.group_poke` 不在 CATALOG）；无 notice 事件入口；command 模块不自动执行。 |
| `promise-keeper` | `partial` | C | 只能记不能催：缺定时触发、按 session 主动推送（`message.send_text` 有，缺「到点自己发」）、图片渲染。 |
| `quote_pool` | `partial` | C | `message.send_image` 已实现。仍缺：引用快照与贴表情是「宿主没有这项数据」、`message_id` 不回传、语音/视频段无动作。 |
| `qzone-share-resolver` | `partial` | C | 缺引用消息入口、`get_msg` 等价能力、合并转发出口。 |
| `relationship` | `partial` | C | 8 个好友/群管理动作全不在 CATALOG。 |
| `self-iterative` | `partial` | C | `host.reload_plugin` / `uninstall_plugin` / `stream_logs` 不在目录（无热加载、无内存日志）。 |
| `session-gate` | `partial` | C | 拦不了别的插件（无插件级调度）；`group_id` 恒 None；工具无权限校验。真静默已可用。 |
| `smart-segmentation` | `partial` | C | 到「交出带标记 text」为止；真拆条要适配器做；无模型级分段；无延迟等价物。 |
| `video_vision` | `partial` | C | 缺私聊判定与消息链；需 ffmpeg；需部署方提供视觉模型。 |
| `wakepro` | `partial` | C | 防抖收不回已发出的请求；缺消息组件（At/Reply 段）；语义信号是词表不是模型。 |
| `wbank` | `partial` | C | `need_prefix` 落在内核唤醒逻辑、`recall_time` 无删除消息接口、配置页无 HTTP 路由。 |
| `web_learner` | `partial` | C | 视频/PDF/订阅/批量需外部解析；无服务端 LLM 整理；无持久历史与主动通知。 |
| `account-bind` | `complete` | C |  |
| `add_supplier` | `complete` | C |  |
| `anysearch` | `complete` | C |  |
| `azurlane-assistant` | `complete` | C |  |
| `context-pipeline` | `unknown` | C | 编排器完整；`llm_perception` 缺农历/节假日，`prompt_compress` 缺 LLM 摘要，`self_learning` 占位。 |
| `dsh-memory-sync` | `complete` | C |  |
| `dsh_relay` | `complete` | C |  |
| `hutao-panel` | `complete` | C |  |
| `points_shop` | `complete` | C |  |
| `reply-dedup` | `complete` | C |  |
| `txapi_status` | `complete` | C |  |
| `workflow-learner` | `complete` | C |  |
| `parser` | `partial` | A | 11 个平台的解析全部可用（`parse_text` 出结构化结果）。仍缺：`message.send_video` / `message.send_audio` / `message.send_forward` 三个动作不在 CATALOG（视频/音频要转码，合并转发要平台多节点）；9 个平台（twitter/instagram/pixiv/nga/iwara/qzone/xiaoheihe/allcpp/shipinhao）要登录态或签名算法，未搬 —— 贴这些链接会落到 `generic` 兜底拿标题摘要。 |
| `phigros` | `partial` | C | 七条查询链路（存档 / Best30 / RKS 历史 / 排行榜 / 名次区间 / 搜歌 / 新曲速递）全部可用，服务端成绩图走 `message.send_image` 按原始字节发出。仍缺：本地图片渲染（原插件 220KB 的 Pillow 渲染器，零依赖做不到）、TapTap 扫码登录、曲绘同步 —— 都是非平台缺口。 |
| `disaster_warning` | `partial` | A | 15 个解析器 + 去重 + 融合 + 格式化全部可用；`poll_once()` 供内核 cron 驱动。仍缺：**10 个 WS-only 源取不到数**（`fan_studio` 家族 8 个 + `global_quake` 2 个，需宿主提供 WS 客户端或代理端点）；地图/卡片渲染与 WebUI 在第三层放弃。`ws_only` 每次轮询如实列出。 |

## 四、按缺口类型分组

### A 组：平台已通，仍有非平台缺口（16 个）

- `account-link` —— `session.context` 已实现，但生产链路拿不到 `session_id` → 见 P0-1。
- `at-all` —— `qq.send_group_at_all` + `message.send_text` 均已实测能真发；无剩余平台缺口。仍缺：`qq_official` 通道的 at 段降级由适配器自报。
- `broadcast` —— 文本广播 `message.send_text` 已通。仍缺：列目标/转发原消息/撤回/拉历史四个动作不在 CATALOG（`forwarded=false`）。
- `forward-parser` —— `message.get_forward` 不在 CATALOG；且钩子只给 `user_text`，看不到消息链结构。
- `kb-inbox` —— 审批通知 `message.send_text` 已通（实测 `notified` 路径走通）。仍缺：引用消息入口（要适配器喂 `inbox_normalize`）、主动调模型（只出 prompt）、`yt-dlp` 代下载。
- `music` —— 文本模式 `message.send_text` 已通。仍缺：`music.send_card` / `send_record` 不在 CATALOG、歌词图片渲染无图像库、多轮等待无 `session_waiter`。
- `portrayal` —— `qq.get_stranger_info` 已通（实测拿到 profile）。仍缺：翻群历史、把 prompt 装进会话人格、主动调模型三项都不在目录。
- `quote-timer` —— `message.send_text` / `message.send_image` 均已实现。仍缺：语音/视频段无动作；**没有自走定时器**（需内核 cron 驱动 `timer_run_due`）。
- `tattle` —— 告状 `message.send_text` 已通（实测两个接收人各一条）。仍缺：`qq.get_group_msg_history`（证据靠调用方给）、合并转发（证据只能内联）。
- `ticket` —— 投递 `message.send_text` 已通（实测 `delivered=true`）。仍缺：`is_admin` 需调用方传入（工具帧不带身份）。
- `update-notice` —— 发布 `message.send_text` 已通。仍缺：`qq.get_group_info`（绑定时取群名，可手填降级）。
- `webchat` —— 发消息 `message.send_text` 已通。仍缺：`qq.list_conversations` / `qq.get_message_history` 不在 CATALOG；WebSocket 降级为 2 秒轮询。
- `wx-binder` —— `weixin.request_login_qr` / `poll_login` / `create_bot` + `message.send_image` 全部实现。仍缺：写完配置后的热加载需宿主提供平台重载通道。
- `zanwo` —— `qq.send_like` / `get_stranger_info` / `get_profile_like` 全部实现（实测真发）。仍缺：无。
- `parser` —— 11 个平台解析全通（`message.send_text` / `send_image` / `send_file` 都实测能真发）。仍缺：`message.send_video` / `send_audio` / `send_forward` 不在 CATALOG；9 个要登录态或签名的平台未搬。
- `disaster_warning` —— 15 个解析器 + 去重 + 融合 + 格式化全部可用。仍缺：10 个 WS-only 源没有 HTTP 取数通道。

### B 组：动作在 `host_api`，等宿主注入（3 个）

- `cmd-index` —— `host.list_commands` 已迁到 `host_api`（有实现），等宿主注入 `HostCapability`；另缺唤醒信号 `ident.is_at_or_wake`。
- `qqprofile` —— 4 个 `qq.*` 资料写入动作全部实现（实测 `set_qq_profile` 真发）；`host.list_personas` / `media.download` 已进 `host_api`，等注入。
- `tg-kit` —— 8 个 `telegram.*` 全部实现；`host.list_commands` 已进 `host_api`，等注入。

### C 组：缺目录外动作或协议能力位（33 个）

- `ai_bridge` —— `command.dispatch_in_group` 不存在；`host.invoke_tool` 不在任何目录；私聊无等价通道。
- `bot-guard` —— 缺消息组件（`At` / `Reply` 段）与 `group_id`；GIF 需 Pillow（零依赖已降级为文本码）。真静默已可用。
- `cascade-router` —— 换模型需要内核在构造请求时吃 `on_llm_request` 返回的 `model` 字段（协议已支持，内核侧待接）。
- `chat-memory-kb` —— 缺调度器；KB 无取全文 API（滚动档案退化）；门控退化；不能主动调模型。
- `cmd-guard` —— 拦得下但没有命令分发器承接；真静默已可用（`Blocked.silent` 已落地）。
- `cross-group` —— `auth.resolve_tier` / `host.list_commands` 已进 `host_api`；`command.dispatch_in_group` 明确不存在（无命令分发器）。
- `emoji-like` —— `telegram.set_message_reaction` 已通（实测 `applied=true`）。仍缺：QQ 贴表情 `qq.set_msg_emoji_like` 不在 CATALOG；判情绪需主动调模型（可退关键词规则）。
- `feature-toggle` —— 只能拦整轮，不能按插件跳过；`group_id` 缺失；写操作无权限门。
- `game_vm` —— 14 个 `vm.*` 动作全不在 CATALOG（缺 VM 控制桥）。
- `group-llm-guard` —— 判定完整；缺 `group_id`（拿不到就放行）。
- `group_album` —— 业务完整；缺 NapCat 扩展 API（相册列表/上传）与消息链取图。
- `ignore-user` —— `scope=all` 可用；用户/群维度需 `ident.group_id`（`ident` 里 `sender_id` 有，`group_id` 靠调用方显式传）。
- `jm_downloader` —— 下载/打包可用；投递与 AES 加密 zip 无能力。
- `kb-topic-ask` —— 缺 `ident.sender_name`（展示名）；单库；文档不分页；片段拼正文。
- `mm-router` —— `host.list_providers` 与 `llm.generate` 不在任何目录；换模型靠 `on_llm_request` 的 `model` 字段。
- `model-switch` —— 同上：判定/规则/日志都对，切换能否真发生取决于内核是否消费 `payload.model`。
- `monitor` —— 六样全缺：按群发/读历史/合并转发/真阻止/会话元信息/权限位。
- `msg-search` —— 缺群历史读取、`message_id` 透传、引用发送；`ident.sender_name` 也缺（见下）。
- `payqr` —— 找图/配文可用；发图要 `message.send_image`（已实现）且适配器声明 `supports_media`。
- `pc-remote` —— `host.pc_agent` 不在目录（需真 Agent）；截图/键鼠未做。
- `pokepro` —— 发戳走自带 `PokeTransport`（`qq.group_poke` 不在 CATALOG）；无 notice 事件入口；command 模块不自动执行。
- `promise-keeper` —— 只能记不能催：缺定时触发、按 session 主动推送（`message.send_text` 有，缺「到点自己发」）、图片渲染。
- `quote_pool` —— `message.send_image` 已实现。仍缺：引用快照与贴表情是「宿主没有这项数据」、`message_id` 不回传、语音/视频段无动作。
- `qzone-share-resolver` —— 缺引用消息入口、`get_msg` 等价能力、合并转发出口。
- `relationship` —— 8 个好友/群管理动作全不在 CATALOG。
- `self-iterative` —— `host.reload_plugin` / `uninstall_plugin` / `stream_logs` 不在目录（无热加载、无内存日志）。
- `session-gate` —— 拦不了别的插件（无插件级调度）；`group_id` 恒 None；工具无权限校验。真静默已可用。
- `smart-segmentation` —— 到「交出带标记 text」为止；真拆条要适配器做；无模型级分段；无延迟等价物。
- `video_vision` —— 缺私聊判定与消息链；需 ffmpeg；需部署方提供视觉模型。
- `wakepro` —— 防抖收不回已发出的请求；缺消息组件（At/Reply 段）；语义信号是词表不是模型。
- `wbank` —— `need_prefix` 落在内核唤醒逻辑、`recall_time` 无删除消息接口、配置页无 HTTP 路由。
- `web_learner` —— 视频/PDF/订阅/批量需外部解析；无服务端 LLM 整理；无持久历史与主动通知。
- `phigros` —— 七条查询链路全通，服务端成绩图按原始字节发出。仍缺：本地 Pillow 渲染器、Tap2 扫码登录、曲绘同步（都是非平台缺口）。
## 五、四个已确认的链路阻断

| # | 阻断 | 状态 | 覆盖测试 |
| --- | --- | --- | --- |
| P0-1 | 宿主注入 `session_id=""` → 所有动作选不到路 | **未修**（在禁改的 `host.py`） | `plugins/_platform/test_chain_blockers.py` |
| P0-2 | `session.context` 的 `session_id` 被执行部剥掉 | **未修**（Rust，本机无可用工具链） | 同上 |
| P0-3 | `ActionServer` 从未被生产代码实例化 | 已修 | `adapters/core/tests/test_action_wiring.py` |
| P0-4 | 错误里的动作名是原生方法名 | 已修 | `adapters/core/tests/test_action_errors.py` |

> 前两条**未修**的原因写在每节末尾。它们的测试是「断言当前坏了」，
> 修好之后会立刻变红，提醒同步上调插件状态。

### P0-1 宿主注入的 `session_id` 是空串 —— **所有**动作都选不到路

```text
host.py:489   platform_client.install_into(self.writer.write, session_id="", actions=None)
                ↓
插件  platform_api.call("message.send_text", chat_id=..., text=...)   # 不带 session_id
                ↓
HostPlatformClient.call()  用 self._session_id = ""
                ↓
PlatformCall.session_id = ""
                ↓
执行部 route(): session_id.split(':')[0] == ""  →  RouteError::NoPlatform
```

**实测：`platform_api.CATALOG` 里 24 个动作，无一例外全部选不到平台。**
对照：插件显式带 `session_id="qq:group:123"` 时立刻正常选路到 `qq`。

这意味着**「平台动作已经实现」和「插件能发出去」之间还差这一环**。
修法在 `host.py`（本批次禁止修改）：把当前帧 `ident.session_id` 写进
`HostPlatformClient._session_id`，或在每次 `call` 时作为参数传入。

### P0-2 `session.context` 依赖的 `session_id` 被中途丢弃

执行部 `backend.rs` 会从 params 里删掉 `session_id`（理由：「适配器收到
`chat_id` 就够了」）。但 `session.context` 恰恰要靠它把 `qq:group:123` 解成
`platform/scope/chat_id`：

```text
适配器 PlatformActionHandler.call("session.context", {})
  → PlatformActionError: 参数 session_id 必须是非空字符串，收到 None
```

影响：`account-link` / `tattle` / `quote-timer` / `update-notice` 等所有靠
`session.context` 拿「我是谁」的插件，在真实部署里拿不到发信人。

### P0-3 `ActionServer` 此前从未被生产代码实例化（**已修**）

`actions.py` / `action_server.py` 写好了、测试全绿，但 `main.py` 里**没有**
任何一处构造它，`AdapterRegistrar` 也没传 `actions=`。于是注册请求里
`actions` 恒为 `[]` → 执行部按「老适配器」处理 → **永不选中** → 插件调用
一直等到 30 秒超时。

本轮已修：新增 `config.ActionsConfig`（`[core.actions] port`）、
`main.ActionRegistry`、接到 `AdapterRegistrar(actions=...)`；
`action_server` 支持多插件按路径 `adapter_id` 选路。
覆盖测试：`adapters/core/tests/test_action_wiring.py`。

### P0-4 错误里的动作名是原生方法名（**已修**）

框架把 `qq.send_like` 翻译成原生 `send_like` 再交给平台。平台不认识时抛的是
「不支持动作 **send_like**」—— 那既不在 CATALOG 里，也不是插件写过的字符串，
插件用 `exc.action == "qq.send_like"` 做降级判断永远不命中。

本轮已修：`actions._rebase_action()` 把异常里的动作名改回 CATALOG 名。
覆盖测试：`adapters/core/tests/test_action_errors.py`。

## 六、`partial` 的两种写法（新的标注规范）

```markdown
**状态：`complete`**（v2：平台能力位已通，`message.send_text` 可用）

**状态：`partial`** —— 平台部分已通，**仍缺**：需要内核在 `ident` 里加 `sender_name`
```

要求：`partial` 必须一行说清**还缺什么、谁能补、影响什么**。只写「平台没实现」
已经不够了 —— 平台现在实现了 24 个动作。
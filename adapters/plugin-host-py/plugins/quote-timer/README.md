# quote-timer

引用一条消息 + 指定时间，到点把它转发到目标群。

**状态：`partial`** —— 文本 + 图片**已实现**，**仍缺**：语音/视频段与自走定时器。

**原缺什么**：转发时文本与图片都发不出去。
**现在**：`message.send_text` 与 `message.send_image` 都已实现并实测能真发。

**仍缺**：
- `message.send_record` / `message.send_video` 不在 `CATALOG` —— 只能列在
  `unsupported` 里如实上报；
- **没有自走定时器** —— 到期判定是纯函数，需内核 cron 驱动 `timer_run_due`。

**另**：`session.context` 受 P0-1 影响。

---

原状态说明（保留）：时间解析、快照、消息链重建、调度表、历史裁剪全部实现
并测试；**到点真正转发需要平台动作**，且宿主没有调度器转发通道（见下）。

## 原插件做什么

`astrbot_plugin_quote_timer`（1185 行，含 `core/`）三个指令：

| 指令 | 作用 |
|---|---|
| `/定时 <目标群号> <时间>` | 引用一条消息，到点转发到目标群（不带群号则发回当前会话） |
| `/定时列表` | 看自己的任务（管理员看全部） |
| `/取消定时 <ID>` | 取消任务 |

时间支持五种写法，精确到分钟，最远 30 天，至少提前 1 分钟。

## AstrBot 的什么机制迫使它那样实现

1. **没有可用的调度器。** 原实现起一个 `asyncio` 循环每 30 秒扫任务表；
   `initialize()` 里先 cancel 上一次的循环（防热重载出两个循环重复发）；
   `_sending` 集合防同一任务并发重入。
2. **被引用消息必须当时快照。** `Reply.chain` 只在这一刻存在，媒体 URL 稍后
   失效。所以创建任务时就把 11 类组件抽成 dict、媒体下载进
   `cache/<task_id>/`，路径写进任务。
3. **qq_official 出站只认 Plain / 单 Image / 单 Record / 单 Video / 单 File。**
   At/Json/Share/Face/Forward/Music 全丢；「图 + 文件」同链时 File 覆盖图片。
   于是 `build_chains()` 在官方通道降级成「最多 4 条消息，每条一个媒体段，
   落不下的折成文本占位」。
4. **`\s+` 被内核压成单空格**，参数里换行进不来。

## Jarvis 里换成什么

| 原来的东西 | 现在 |
|---|---|
| `_parse_time` / `_validate_time` 方法 | `parse_time(spec, now=)` / `validate_time()` 纯函数，`now` 可注入 |
| `_tasks` dict + `_scheduler_loop` | `TaskTable`：`due()` / `claim()` / `mark_sent()` / `prune_candidates()` |
| `_sending` set | `TaskTable.claim()` / `release()` |
| `_last_prune_day` 每日清理 | `prune_candidates(now=)` 纯判定，由调用方触发 |
| `Snapshotter.snapshot_reply` | `snapshot_segments()` 吃 dict 段；`MediaCache.snapshot()` 落盘 |
| `cache_media` 里 `httpx` | `MediaCache.fetch` 可注入；默认标准库 `urllib` |
| `build_chain` 返回 AstrBot 组件 | `build_chain_rich` / `build_chains_degraded` 返回纯 dict |
| `_new_task_id` | `new_task_id()`，`now` 可注入 |
| `_is_admin` 按平台分流 | `check_admin()`，两条路径 + openid 回显逐字保留 |

**cron 复用说明**：内核有 `cron.rs`（3200 行），但 Python 宿主**拿不到**
「把这个任务交给内核定时」的接口 —— 宿主的帧只有 chat / hooks / tools 三类，
没有调度帧。所以本插件自己算到期时间，由调用方定期驱动 `timer_run_due`。
这比原插件的 `asyncio` 循环更可控（谁触发、多久触发都在外面），
但确实没有真正「自己跑起来」的定时器。

## 需要的平台动作

| 动作 | 语义 | 现状 |
|---|---|---|
| `session.context` | 会话身份、平台名 | ✅ |
| `message.send_text` | 发文本 | ✅ |
| `message.send_image` | 发图片（URL 或本地路径） | ✅ |
| `message.send_file` | 发文件 | ❌ 缺 → 文件段上报 `unsupported` |
| `message.send_record` | 发语音 | ❌ 缺 → 同上 |
| `message.send_video` | 发视频 | ❌ 缺 → 同上 |
| `media.download_local` | 下载到指定目录 | ❌ 缺 → 用 `MediaCache` 自带 urllib 兜住 |

`timer_run_due` 的返回值里，`failed[].unsupported` 会列出**这次没发出去的
段类型**。不假装发成功。

## 工具

| 工具 | 需要平台 | 说明 |
|---|---|---|
| `timer_parse_time` | 无 | 只解析时间 |
| `timer_create` | `session.context`（管理员判定用） | 建任务，`cache_media` 控制是否落盘 |
| `timer_list` | 无 | 列表（普通用户 / 管理员） |
| `timer_cancel` | 无 | 取消（只能取消自己的） |
| `timer_run_due` | `message.send_text` / `send_image` | 到点执行；`dry_run` 只预览 |
| `timer_prune_history` | 无 | 归档清理（待发送任务永不清理） |
| `timer_capabilities` | 无 | 缺口与「哪些段发不出去」 |

## 测试

```
python -m unittest discover -s plugins/quote-timer -p "test_*.py"
```

126 条。时间全部靠注入的 `now`（`2026-08-30 14:00`），媒体全部用假 fetch 或
临时文件 —— **一条都不联网、不依赖真实时钟**。

覆盖：时间解析 16、边界校验 2、快照 17、消息链 11、媒体缓存 14、任务 id 2、
参数拆分 7、任务表 19、状态文案 3、管理员 5、任务组装 3、工具层 26。

## 缺什么（一句话）

到点能算出「发什么」，也能把文本与图片真发出去；**语音/视频/文件段发不出去**
（如实上报），且**没有自走的定时器**，需要外部按 `scheduler_interval` 驱动
`timer_run_due`。

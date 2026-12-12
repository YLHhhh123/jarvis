# quote_pool —— 引用投稿混合池

> 由 `astrbot_plugin_quote_pool` v2.0.0（1,634 行 `main.py`）移植。

## 状态：`partial`

池子、稀有度、抽取、冷却、每日免费次数、投稿上限、封禁、统计 —— **全部完整**。
两处平台缺口：引用消息快照、贴表情点赞；另有两处发送能力不足（语音/视频/文件）。

## 原插件做什么

1. 群友**引用**一条消息后发 `/投池`，内容进全局池；
2. 别人 `/抽取`：先消耗每日免费次数（默认 3/天），用完扣摩拉（默认 50/次）；
3. 内容分 N / R / SR / SSR 四级，**按点赞数排名自动确认**（分位数 + 最小点赞门槛）；
4. 点赞两种方式：给机器人的投稿确认消息**贴表情**，或 `/点赞 <编号>`；
5. 抽中的内容留在池里，但 24 小时内不会被再抽到（冷却保护）；
6. 抽取结果发到指令所在会话。

稀有度规则（点赞降序排名，同赞数同级）：

```
前 5%  → SSR（且点赞 ≥ 5）
前 20% → SR （且点赞 ≥ 3）
前 50% → R  （且点赞 ≥ 1）
其余   → N
```

排名实时重算：被超车会掉级、后来居上会升级。管理员 `/池子改级` 指定的内容会
**锁定**，不再参与自动重排。

## AstrBot 的什么机制迫使它那样实现

| 现象 | 原因 |
| --- | --- |
| `_snapshot(reply, entry_id)` 遍历十一类消息段 | 引用消息在 AstrBot 里是一个 `Reply` 对象，带 `chain`；只有遍历它才能把 Plain/Image/Record/Video/At/File/Json/Share/Face/Forward/Music 各自抽出来 |
| 媒体要下载/复制进 `media/<id>/` | NapCat 的临时文件会被系统清理，只存 URL 或原路径等于抽出来是一条空消息 |
| `_send_text` 绕过 `event.send()` 直接 `call_action` | 只为了从响应里抠 `message_id`，才能建立「确认消息 → 条目」索引供贴表情点赞反查 |
| 手动置 `event._has_send_oper = True` | 内核 `ProcessStage` 用这个标志判断「命令是否已自行回复」；走 `call_action` 不经过 `event.send()`，不置位的话内核会把命令文本再喂一遍 LLM，导致「投稿成功 + 一段莫名其妙的 AI 回复」双发 |
| `on_reaction_notice` 读 `raw_message` | 贴表情是**入站事件**（`group_msg_emoji_like`），插件被动收 |
| `_get_points_shop()` 拿另一个插件的**实例** | 直接改它的 `points.json` 会被对方内存态覆盖，所以走实例方法 |
| 同赞数用「组内最好位次」算占比 | 否则列表里同赞的两条会出现一个 SSR 一个 SR |

## 换成什么

### 1. 核心全部纯逻辑

```
merge_int_map / merge_float_map        配置部分覆盖
has_content / normalize_content        内容形状
recompute_rarities / rarity_for        稀有度排名（同赞数共享位次）
rank_of / rarity_reason                排名与判定说明
available_groups / weighted_rarity     冷却过滤 + 加权随机
pick_entry                             两层兜底（忽略冷却）
daily_counter / bump_daily_counter     每日计数器
Store                                  原子读写 + 坏文件留档
QuotePoolPlugin                        拼起来 + 9 个工具
```

### 2. 稀有度算法逐条对齐

关键在**同赞数共享位次**：

```python
index = 0
while index < total:
    current = likes[ranks[index]]
    end = index
    while end < total and likes[ranks[end]] == current:
        end += 1
    percentile = index / total          # 组内最好位次
    rarity = rarity_for(current, percentile, ...)
    for position in range(index, end):
        ranks[position]["rarity"] = rarity
    index = end
```

`test_same_likes_share_rarity` 钉住这条。排序键是
`(-likes, created_at)` —— 同赞数时投稿更早的在前，保证结果稳定可复现。

### 3. 抽取：两层兜底

```python
groups = available_groups(..., cooldown_seconds=cooldown)   # 正常路径
if not groups:
    groups = available_groups(..., ignore_cooldown=True)    # 全在冷却里
    ignored = True
```

`ignored` 一路传到返回值（`ignored_cooldown`），由调用方在页脚提示
「⚠️ 池中内容都在冷却，本次已忽略冷却保护」。

**选条目在扣费之前**：池子空的时候不该先扣钱。原实现的顺序也是这个，
但它把判定、扣费、落盘全塞在一个 `async with lock` 里；这里锁内只做
判定与落盘，异常路径不会漏锁。

### 4. 摩拉改成注入的后端

```python
class MoraBackend(Protocol):
    def balance(self, uid: str) -> int | None: ...
    def spend(self, uid: str, amount: int) -> tuple[bool, int | None, str]: ...
```

`None` 表示「经济系统不可用」→ 付费抽取被拒绝、免费次数仍可用
（与原实现取不到 points_shop 实例时的行为逐字一致）。
默认 `MemoryMora`；接 points_shop 时实现两个方法即可。

### 5. 投稿内容：文本 + 附件清单

原实现从 `Reply` 段抽十一类消息段。Jarvis 的工具**拿不到「被引用那条消息」
这个对象** —— 那不是权限问题，是交互模型差异：工具收到的只有模型整理过的参数。

所以 `pool_submit` 收的是：

```json
{"user_id": "u1", "text": "正文", "images": ["https://.../a.png"]}
```

内容结构仍保留原实现的字段名（`text` / `images` / `records` / `videos` /
`ats` / `files` / `shares` / `faces` / `forwards`），所以将来若拿到引用消息，
填进去就行，下游渲染与抽取逻辑一行不用改。

### 6. 点赞：改成显式调用

贴表情是入站事件（`group_msg_emoji_like`），宿主不推给插件。所以：

- 点赞数据本身是纯数据，`pool_like` 工具直接调；
- 排名逻辑完整可用 —— **点赞数从哪来不影响稀有度算法**；
- 若将来宿主透传反应事件，调用方拿到 `message_id` 后调 `pool_like` 即可。

### 7. 持久化：原子写 + 坏文件留档

四个文件（`pool.json` / `users.json` / `likes.json` / `logs.json`）各自走
`Store`（写 `.tmp` 再 `os.replace`）。坏 JSON 留档成 `.bad` 并收集警告，
不静默当成空数据 —— 原实现是 `except Exception: logger.error` 后当空，
那会让整个池子凭空消失。

`seq` 恢复时额外做了一次 `max(seq, max(id))`：手工编辑过 `pool.json` 后
`seq` 可能比最大 id 小，那会导致新投稿撞号覆盖旧条目。

## 缺什么（精确列表）

| 缺的 | 类别 | 动作名 | 说明 |
| --- | --- | --- | --- |
| 引用消息快照 | **宿主没有的能力** | `message.reply_context` | 工具拿不到「被引用那条消息」对象；内容是调用方整理的文本 + 附件清单 |
| 贴表情点赞 | **宿主没有的能力** | `message.reaction_notice` | `group_msg_emoji_like` 是入站事件，不是平台动作；点赞改由调用方显式调 `pool_like` |
| 确认消息的 `message_id` | 动作能力不足 | `message.send_text` | 动作在目录里、**真的能发**，但返回值不带 `message_id`，无法建立「消息 → 条目」索引，所以贴表情路径整体不可用 |
| 语音发送 | 动作缺失 | `message.send_record` | 目录里没有；语音只能列在附件清单里 |
| 视频发送 | 动作缺失 | `message.send_video` | 同上 |
| 文件发送 | 动作缺失 | `message.send_file` | 同上 |
| 图片发送 | 动作可用 | `message.send_image` | **在目录里**，抽到带图内容时能真发 |

前两个动作**刻意没有登记进 `platform_api.CATALOG`**：把它们写成平台动作是错的
（它们不是「调平台接口」，是「宿主没有这项数据」）。`test_missing_actions_not_in_catalog`
钉住这条，`pool_capabilities` 里也逐条写明原因。

## 与原实现的差异（都是修 bug，不是改需求）

1. **`seq` 恢复加下界**：`max(seq, max(id))`，防止手改文件后撞号。
2. **每日计数器显式落盘**：原实现 `_submit_count` 在日期变化时重置 `submit`
   但不立刻 `_save_users`，靠后续某次顺手写掉；漏写就丢。
3. **锁内不 `yield`**：原 `cmd_draw` 在锁内 `yield`，异常路径会漏锁。
4. **`rank_of` 的分母不含锁定条目**：锁定条目不在排名里，不应拉大分母
   （原实现同样只对 `_eligible_entries()` 排序）。

## 工具

| 工具 | 用途 |
| --- | --- |
| `pool_submit` | 投稿（文本 + 附件清单） |
| `pool_browse` | 浏览（点赞降序，分页） |
| `pool_draw` | 抽一次（免费 → 摩拉） |
| `pool_draw_status` | 今日剩余免费次数、累计抽卡、累计消耗 |
| `pool_like` | 点赞 / 取消点赞 |
| `pool_entry` | 单条详情（稀有度、排名、判定说明、内容） |
| `pool_admin` | 改级锁定 / 解锁 / 重排 / 删除 / 清空 / 封禁 / 解封（要求 `is_admin`） |
| `pool_stats` | 统计 |
| `pool_capabilities` | 完整度自述（含四条缺口与原因、稀有度规则、权重、冷却） |

## 配置

```toml
[config]
enabled = true
daily_free = 3
draw_price = 50
daily_submit_limit = 5
cooldown_hours = 24.0
show_author = true
data_dir = ""

[config.rarity_weights]   # 抽取权重（只在有内容的稀有度间归一化）
N = 60
R = 25
SR = 12
SSR = 3

[config.rank_ratio]       # 分位线
SSR = 0.05
SR = 0.20
R = 0.50

[config.like_min]         # 最小点赞门槛
SSR = 5
SR = 3
R = 1
```

> TOML 语义提醒：一旦写了 `[config.xxx]` 子表，**后面所有键都归那张子表**。
> 所以标量键必须全写在最前面 —— 这一点在 `plugin.toml` 的注释里也标了。

`rank_ratio` 只接受 `(0, 1]` 内的值，非法值静默退回缺省（`merge_float_map`）——
把它配成 `0` 会让所有内容永远拿不到该等级，那是个很难查的配置错误。

## 测试

160 条。`python -m unittest plugins.quote_pool.test_main`

**不发任何外部请求**：全部纯逻辑，持久化用 `tempfile` 真写本地文件。
随机性用注入的 `rng_choice` / `rng_uniform` 固定，不靠概率撞。

| 分组 | 覆盖 |
| --- | --- |
| `MergeMapTests` | 部分覆盖、小写键、未知键忽略、负数夹紧、`rank_ratio` 越界拒绝 |
| `ContentTests` | 空判定、类型提取、字符串→列表、空白丢弃、合并去重、渲染与截断 |
| `RarityForTests` | SSR 双条件（赞够但位次不够 → SR）、0 赞恒 N、四条分位线的边界值 |
| `RankedEntriesTests` | 赞降序、同赞按时间、eligible 过滤（未发布/锁定） |
| `RecomputeTests` | **同赞数同级**、空池、全 0 赞、40 条梯度分布、锁定跳过、升降级、自定义门槛 |
| `RankOfTests` | 排名、未知名、空池、锁定不进分母 |
| `RarityReasonTests` | 锁定 / 未参与 / 正常三种说明 |
| `AvailableGroupsTests` | 分组、未知稀有度归 N、未发布与空内容跳过、冷却过滤、忽略冷却、冷却 0 |
| `WeightedRarityTests` | 权重两端、0 权重排除、全 0 兜底、空输入抛错、中点 59.9/60.1 |
| `PickEntryTests` | 正常挑选、全在冷却时忽略、空池、全无内容 |
| `DailyCounterTests` | 缺失/同日/跨日、累加、跨日重置、负数地板 |
| `EmptyPluginTests` | 初始状态、空池抽取、开关关闭 |
| `SubmitTests` | 基本、id 自增、空内容拒绝、无 uid、每日上限与重置、封禁、仅图片、seq 跨重载、seq 从最大 id 恢复 |
| `LikeTests` | 点赞/重复/未知条目/空 uid、取消、**点赞当场触发重算**、持久化 |
| `RerankTests` | 变化计数、改级锁定、坏值、未知条目、锁定跨重排、解锁 |
| `DrawTests` | 免费、免费用完转付费、付费关闭、摩拉不可用、余额不足、**空池不扣钱**、冷却标记与阻止、冷却过期、权重生效、流水、隐藏作者、页眉、持久化、免费跨日重置、累计消耗 |
| `BrowseTests` | 空池、赞降序、分页、页码夹紧、锁定列出、预览与类型 |
| `StatsTests` | 空、分级计数、付费统计 |
| `StoreTests` | 无 `.tmp`、坏 JSON 留档（三处）、缺 content 规范化、坏条目跳过、流水上限、写失败 |
| `AdminTests` | 删除（连带点赞）、清空、空 uid、封禁持久化 |
| `ToolTests` | 9 个工具闭环 + 权限拒绝 + 图片路由在 CATALOG 里的断言 |
| `RegistrationTests` | 9 个工具都注册、零第三方导入、无 `except: pass`、缺口动作确实不在 CATALOG |
| `ConfigTests` | 缺省、负数夹紧、垃圾值、data_dir 三态、**TOML 子表真的能读到** |

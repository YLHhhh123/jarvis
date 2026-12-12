# points_shop —— 原神经济系统（摩拉 / 原石 / 商店 / 特殊任务）

> 由 `astrbot_plugin_points_shop` v2.0.0（1,822 行 `main.py`）移植。

## 状态：`complete`

账户、双货币、兑换/回收、商店组合支付、背包、好感度、猜大小、板砖、特殊任务
（三模式 + 全部约束）、管理员发奖/扣除/设置、汇率与胜场配置 —— **全部实现且有测试**。

唯一与原文的差异是**触发点**：行为积分从「每条消息自动结算」变成显式调用
`award_behavior`。理由见下面第三节。

## 原插件做什么

| 玩法 | 说明 |
| --- | --- |
| 行为赚摩拉 | 发言 +1~3，@机器人 ×1.5，发图 +1；冷却 60 秒，每日上限 200 |
| 兑换 | 500 摩拉 = 1 原石（零头不退） |
| 回收 | 1 原石 = 500 摩拉 |
| 商店 | 12 件料理/特产，买一件加好感度；高档商品要「摩拉 + 原石」组合支付 |
| 猜大小 | 两人对赌，随机 0~100，`>50` 为大；胜方拿走押注 + 额外原石 |
| 板砖 | 自罚 1 小时，期间行为摩拉被屏蔽 |
| 特殊任务 | 三种模式（即发 / 人工验收 / 公示），支持共享名额、每人限领、有效期、限定群、好感 Lv 门槛 |
| 管理员 | 发奖 / 扣除 / 设置摩拉、发原石、改汇率、改胜场原石、增删商品 |

## AstrBot 的什么机制迫使它那样实现

| 现象 | 原因 |
| --- | --- |
| 行为积分挂在 `@filter.event_message_type(ALL)` | 靠「每条消息跑一遍 handler」积累摩拉。Jarvis 的钩子是「一轮对话的分歧点」，不是消息级事件 |
| 好感度写别人的 `affection.json` | 直接读写 `astrbot_plugin_account_bind` 的数据目录，跨插件共享一个 JSON 是 AstrBot 生态做法 |
| 猜大小用 `asyncio.Lock` + 内存字典挂 5 分钟 | 没有多轮抽象，只能把对局状态塞进 `self._pending_games` 再靠时间戳过期 |
| 五份 JSON 各自 `json.dump` 直写 | 没有事务，所以 `cmd_buy` 里必须写「好感度写失败就回滚货币」的分支 |
| 权限靠 `builtin_commands_extension.tier_api.require_tier` | 那是另一个插件提供的分级底座，缺失时回退 `event.is_admin()` |

## 换成什么

### 1. 整块做成纯逻辑 + JSON 持久化

没有任何平台调用，所以是 `complete`。分层：

```
BehaviorRules / should_award_behavior   行为积分的算术与三道判定（纯函数）
Ledger                                  账户表（纯内存，时间由 now 注入）
find_item / check_purchase / buy        商店（纯函数 + 一次状态变更）
parse_task_spec / task_block_reason     任务解析与领取判定（纯函数）
Store                                   单文件原子读写 + 坏 JSON 留档
PointsShopPlugin                        把上面几块拼起来 + 15 个工具
```

`now` 是构造参数（默认 `time.time`），所以冷却、每日重置、板砖过期、对局过期
全部可以在测试里精确推进，不用睡。

### 2. 好感度改成注入的后端

```python
class AffectionBackend(Protocol):
    def add(self, key: str, points: int) -> int: ...
    def get(self, key: str) -> int: ...
```

默认 `MemoryAffection`。接 `account_bind` 时写一个两方法的适配器即可，
**插件本身一行都不用改**。

保留的语义：

- `build_binding_map({"main": ["alt"]})` → `{"main": "main", "alt": "main"}`
  （小号 → 主号，主号映射到自己）
- `affection_level(points) = points // 100 + 1`（与原实现一致，0 点也是 Lv.1）
- 分账：`affection_key(owner, group_id, scope="global" | "group")`

### 3. 行为积分：判定保留，触发变成显式

原实现在每条消息上跑一遍。Jarvis 的钩子拿不到「群里有条消息」这个事件，
所以改成：

```python
plugin.award_behavior("uid", mentioned=True, has_image=True)
# -> {"awarded": False, "reason": "冷却中", ...}   被拦也返回原因，不静默
```

三道判定的**顺序**保留（板砖 → 冷却 → 每日上限）：同一条消息同时命中三个条件时，
用户该看到「你在板砖」而不是「已达上限」。`test_brick_has_priority` 钉住这条。

`int(points * 1.5)` 的**向下取整**也保留：3 点 @ 之后是 4 而不是 5
（`test_mention_multiplier`）。

### 4. 猜大小：显式状态机

```python
open_guess(uid, opponent, bet, side, group_id=...)   # 建局，返回 expected_side
accept_guess(uid, initiator, side, group_id=..., roll=None)  # 应战开奖
```

保留：授权群检查、大小必须相反、双方余额检查（发起人破产 → 直接取消对局）、
`0~100` 共 101 个值、`>50` 为大、胜方拿押注 + 额外原石。

`roll` 可注入（测试用），省略时 `random.randint(0, 100)`。

### 5. 特殊任务：逐条对齐

`parse_task_spec` 的**每一处校验与报错文案**与原实现逐字一致 —— 那些文案
已经贴到用户面前很久了，改了没有收益。

`task_block_reason` 的判定顺序：状态 → 开始时间 → 结束时间 → 限定群 →
好感门槛 → 全群名额 → 每人限领。

三种模式的状态转移：

| 模式 | 领取 | 提交 | 发奖 |
| --- | --- | --- | --- |
| 1 即发到账 | `claimed+1`、`done+1`、原石到账 | 报「无需再提交」 | — |
| 2 人工验收 | `claimed+1` | `submitted=1` | `award_task` → `done+1`、原石到账 |
| 3 公示+直接发 | `claimed+1` | `done+1`、`submitted=1`、原石到账 | — |

`cancel_task` 只减 `claimed`，**不动 `done`** —— 否则「领了又取消」能把
每人限领次数无限刷新。

### 6. 一处刻意的修正：群号过滤

原实现把「限定群」过滤成 `x.isdigit()`。那是 QQ-only 的假设：Telegram 的
群 id 是 `-1001234567890`，`isdigit()` 为假 → 整条被丢掉 → **「限定群」在
TG 上永远不生效，所有任务都变成不限群**。

移植版只丢空串，保留任意非空标识。`test_group_seg_keeps_non_numeric` 钉住它。
这是唯一一处行为与原实现不同，且是修 bug 而不是改需求。

### 7. 持久化：原子写 + 坏文件留档

```python
Store.save()   # 写 .tmp 再 os.replace
Store.load()   # 坏 JSON → 留档 .bad + 收集警告，不静默丢数据
```

原实现直接 `open(..., "w")` 覆盖写，写一半崩了就把用户余额截断；
解析失败则 `except Exception: logger.error` 后当成空 —— **用户的余额凭空消失**。
这里坏文件会被复制一份 `.bad`，`load()` 返回 `{文件名: [警告]}` 交给调用方。

## 工具

| 工具 | 用途 |
| --- | --- |
| `points_balance` | 余额、今日已赚、可兑换数 |
| `points_behavior` | 结算一次行为（返回是否成功与原因） |
| `points_exchange` / `points_recycle` | 双向兑换 |
| `points_shop` / `points_buy` / `points_bag` | 商店、购买、背包 |
| `points_affection` | 好感点数与等级（支持主号折算与按群分账） |
| `points_guess` | `action=open/accept/status` |
| `points_brick` | `action=start/status/cancel` |
| `points_task_publish` / `points_task_list` / `points_task` | 任务发布、列表、领/交/退/验收/删 |
| `points_admin` | 11 个管理员动作（全部要求 `is_admin`） |
| `points_stats` | 总览 |

## 缺什么

**没有缺口。** 这个插件不依赖任何平台能力。

需要调用方（宿主 / 上层插件）配合的两件事，都不是"缺能力"而是**职责边界**：

| 事项 | 谁来定 |
| --- | --- |
| 谁是管理员 | 宿主。`points_admin` / `points_task(award/delete)` 收 `is_admin` 参数，插件不自己查 `tier_api` |
| 何时结算行为积分 | 宿主。原实现在每条消息上跑，Jarvis 里由调用方显式调 `points_behavior` |
| 好感度存哪 | 部署方。默认内存；接 account_bind 时实现 `AffectionBackend` 两方法 |

## 配置

```toml
[config]
enabled = true
exchange_rate = 500        # N 摩拉 = 1 原石
guess_win_primo = 2        # 猜大小胜场额外原石（0=关闭）
daily_behavior_cap = 200   # 每日行为摩拉上限
behavior_cooldown = 60     # 行为冷却秒数
data_dir = ""              # 留空 = <插件目录>/data
```

## 测试

247 条。`python -m unittest plugins.points_shop.test_main`

**不发任何外部请求**：全部纯逻辑，持久化用 `tempfile` 真写本地文件
（这样原子写与坏 JSON 留档这两条路径过的是真文件系统）。

| 分组 | 覆盖 |
| --- | --- |
| `AffectionLevelTests` / `BindingMapTests` / `MemoryAffectionTests` | 等级换算边界（0/99/100/199/200）、垃圾值、主号映射、别名清理 |
| `ShouldAwardTests` | 三道判定的优先级、冷却边界（刚好等于就放行）、每日上限 |
| `BehaviorComputeTests` | 基础范围、@ 的向下取整、发图 +1、两者叠加 |
| `NormalizeItemTests` / `FindItemTests` / `CheckPurchaseTests` / `RenderShopTests` | 商品规范化、精确/唯一部分/多义/无命中、摩拉优先于原石、成本文案 |
| `ParseTaskSpecTests` | 21 条：最简、缺奖励、完整、坏模式、标题超长、奖励范围、次数段三种形态、时间段四种形态、群号（含负数 TG id）、好感门槛、简介超长与含竖线 |
| `ParseDatetimeTests` | 6 种格式、空值、垃圾、溢出 |
| `TaskBlockReasonTests` | 判定顺序与每一条分支（含「别的用户超限不影响我」） |
| `LedgerTests` | 下界夹 0、`set_mora`、每日重置与累加、坏 daily 形状 |
| `StoreTests` | 往返、无 `.tmp` 残留、坏 JSON 留档、负数夹 0、坏条目跳过、空 shop 回退、过期板砖丢弃、任务 seq 持久化、写失败返回 False |
| `BehaviorTests` | 发放、冷却、每日上限、板砖拦截与过期、@+图、空 uid、持久化 |
| `ExchangeTests` | 基本、零头、不足、非正、垃圾、不足一个原石时拿 0、回收、改汇率双向生效 |
| `BuyTests` | 纯摩拉、组合支付、两种不足、未知名、多义名、叠放、主号折算、按群分账、**好感度失败回滚**、持久化 |
| `ItemAdminTests` / `CurrencyAdminTests` | 增删改商品、发奖/扣除/设置的上限、`award_primo` 权限拒绝 |
| `GuessTests` | 未授权群、授权/取消、建局四种拒绝、发起人赢/应战方赢、原石奖励开/关、大小必须相反、过期、双方破产、roll 边界 50/51、roll 夹紧 |
| `BrickTests` | 开启、重复开启、状态、过期、取消、过期后可重启、持久化 |
| `TaskTests` | 发布默认群、id 自增与跨重载、三模式领取/提交、重复接取、名额耗尽、限定群、好感门槛、取消保留 done、验收、删除、列表过滤/进度/排序/上限、渲染 |
| `ToolTests` | 15 个工具的闭环，含权限拒绝路径与 `roll` 注入 |
| `RegistrationTests` | 15 个工具都注册；零第三方导入；**无 `except: pass`**；不调任何平台动作 |
| `ConfigTests` | 缺省值、下界夹紧、垃圾值回退、data_dir 三态 |

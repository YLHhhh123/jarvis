# pokepro

专业戳一戳：定时/随机戳、戳回去、统计。
**状态：`partial`** —— 判定 / 冷却 / 权重 / 权限 / 统计 / cron 全部 `complete`，
「把戳发出去」需要平台能力或注入传输层。

---

## 原插件做什么

`astrbot_plugin_pokepro` v1.0.0（1028 行）。QQ 的「戳一戳」做成一套响应系统：

1. **戳回去**：被戳就反戳 1..N 次，带用户级 + 群级双层冷却
2. **7 种响应模块**，按权重随机抽一个：
   `antipoke` 反戳 / `llm` 让模型说话 / `face` 回 QQ 表情 / `meme` 回表情包 /
   `record` 回语音 / `ban` 禁言 / `command` 触发命令
3. **别人被戳时随机跟戳**（`follow_prob`）
4. **定时戳**：cron 表达式 + `群:QQ` 目标列表
5. **指令戳**：`/戳 @某人 3`，支持 `我` / `全体成员` / 无目标时按群历史兜底
6. **LLM 工具**：让模型主动戳

## AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
|---|---|
| aiocqhttp 的 notice 事件 | `PokeEvent.from_event()` 要从 `message_obj.raw_message` 这个**嵌套字典**里判三层：`post_type=notice` → `notice_type=notify` → `sub_type=poke` |
| `client.group_poke` / `friend_poke` | 群戳与私戳是**两个不同 API**，`_normalize_id` 还要把 `0`/`""`/`None` 统一成 `None` |
| `event.get_messages()` 取 `At` 段 | `/戳` 的目标靠遍历消息段 + 正则兜底（`@12345` 纯文本形态） |
| `client.get_group_member_list` | `全体成员` 要拉群成员列表 + `random.sample` |
| `client.get_group_msg_history` | 没有目标时**按最近群消息的发言人兜底** —— 「戳上一条说话的人」的隐式语义 |
| `ChatMember.role` 三级 | 禁言前必须查**机器人自己**和**目标**两边角色，四种拒绝理由 |
| `APScheduler` + `CronTrigger.from_crontab` | 定时戳；进程常驻是前提 |
| `context.get_event_queue().put_nowait(evt)` | `command` 模块要把伪造事件塞回队列 —— 唯一能「让插件触发另一个命令」的手段 |
| `ConfigNode` + 类型注解自省 | 聚合插件与独立插件共用代码，配置层级不同 |

## 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 差异 |
|---|---|---|
| `PokeEvent.from_event`（读 `raw_message`） | `PokeEvent.from_dict` 接普通 dict | 形状不变，来源变了：宿主没有 notice 事件，由适配器转成 dict 喂进来 |
| `client.group_poke` / `friend_poke` | `PokeSender` + 可注入的 `PokeTransport`（见下） | **不用 `platform_api`**，因为 `CATALOG` 里没登记戳动作 |
| `Cooldown`（`time.monotonic`） | 同左，注入 `clock` | 测试不 sleep |
| 7 模块权重抽取 | 同左（`random.choices`） | 纯逻辑 |
| `check_ban_permission` | 拆成「取角色」（平台）+「判角色」（纯函数） | 权限矩阵可穷举测试 |
| `APScheduler` cron | `poke_schedule_tick` 工具 + `should_fire` 纯函数 | 宿主无调度器 |
| `context.get_event_queue()` | **做不到** → 只产出 `suggested_command` | 见「缺什么 3」 |
| `@filter.command` / `@filter.llm_tool` | 七个工具 | 内核 v3 只有 `ToolCall` |

### 完整保留的纯逻辑

| 组件 | 说明 | 原实现 |
|---|---|---|
| `PokeEvent.from_dict` | 三层判定 + 四个语义属性（`is_self_poked` / `is_self_send` / `is_group_poke` / `is_private_poke`） | 逐字保留 |
| `Cooldown` | 用户级 + 群级双层；`allow()` 带副作用、`remaining()` 只读 | 逐字保留 |
| `build_pool` / `pick_module` | 权重池过滤（`<= 0` 不进池）+ `random.choices` | 逐字保留 |
| `parse_targets` | `At` 段 + `@12345` 文本 + 排除自己 + 保序去重 | 逐字保留 |
| `parse_schedule_targets` | `群:QQ`，格式错的条目跳过而非整条报废 | 逐字保留 |
| `normalize_times` | 夹到 `[1, poke_max_times]` | 逐字保留 |
| `check_ban_permission` | 9 种角色组合的权限矩阵 | 逐字保留 |
| `ban_seconds` | 基准 ± 随机抖动，夹到 `>= 0` | 逐字保留 |
| `parse_cron` / `cron_matches` / `should_fire` | 标准 5 段 cron | 新写的等价物（见下） |
| `collect_images` / `resolve_asset` | 素材路径解析 + 递归扫目录 + 扩展名过滤 | 逐字保留 |
| `Stats` | 总数 / 按模块 / 按目标 / 按发起方 / 最近时间 | 新写的（原实现在 `cfg` 里没有统计） |

### 定时戳：为什么不是 `APScheduler`

宿主没有常驻调度器。做法是**纯函数 + 工具**：

```
poke_schedule_tick(now=...)
  → 逐个目标算 should_fire(cron, last_fired_at, now)
  → 到点的发戳，把触发时刻落盘
```

`should_fire` 挡住三种情况：

1. **cron 非法** → 不触发，原因写明「需要 5 段：分 时 日 月 周」
2. **这一分钟已触发过** → 不重复。内核 cron 可能一分钟调两次（重启 / 双实例）
3. **当前分钟不匹配** → 不触发

**缺能力时也落盘触发时刻**：否则每分钟重试一次刷日志，一旦接上平台会把
错过的全补一遍（`APScheduler` 的 `misfire` 行为就是这个坑）。

真正的定时交给内核 cron 每分钟调一次这个工具。

### 为什么不用 `platform_api`

`platform_api.CATALOG` 里**没有**戳一戳动作（现有 28 个：会话、消息、群管理、
点赞、Telegram、微信…）。而 `platform_api` 的硬约束是「动作只能加在 CATALOG 里」，
插件不能自己往里塞，也不该为了让一个动作能跑就去改宿主。

所以本插件立了**自己的传输协议**：

```python
class PokeTransport:
    def supports(self, action: str) -> bool: ...
    def poke(self, *, group_id, user_id): ...   # 同步或 async 都行
```

- 默认没有传输层 → 如实报「平台能力缺失：qq.group_poke」
- 适配器实现后 `sender.set_transport(impl)` 注入一次，插件侧零改动
- **如果 `CATALOG` 将来补上这两个动作，`_action_available()` 会自动优先走平台层**
  —— 两条路都通，不需要改代码

## 配置

| 键 | 缺省 | 说明 |
|---|---|---|
| `enabled` | `true` | 总开关 |
| `on_poke` | `true` | 是否响应收到的戳事件 |
| `poke_cd` | `3` | 用户级冷却（秒） |
| `group_poke_cd` | `10` | 群级冷却（秒） |
| `follow_prob` | `0.15` | 别人被戳时跟戳的概率 |
| `poke_max_times` | `5` | 单次最多几下（夹紧工具入参） |
| `weight_<模块>` | 见 toml | 七个模块的权重，`0` = 关闭 |
| `antipoke_max_times` | `3` | 反戳上限 |
| `face_pool` / `face_max_copy` | `[1]` / `3` | QQ 表情 id 池与重复上限 |
| `meme_pool` / `meme_paths` | `[]` | 表情包（文件或目录，相对插件目录） |
| `record_pool` | `[]` | 语音池 |
| `ban_duration` / `ban_delta` | `60` / `10` | 禁言基准 ± 抖动 |
| `command_pool` | `["盒"]` | `command` 模块的建议命令池 |
| `llm_template` | `（{username} 戳了你一下）` | `llm` 模块的提示模板 |
| `schedule_enabled` | `false` | 定时戳总开关 |
| `schedule_cron` | `0 12 * * *` | 标准 5 段 cron |
| `schedule_targets` | `[]` | `["群:QQ", ...]` |
| `schedule_times` | `1` | 每个目标几下 |
| `state_path` | `var/state.json` | 统计与触发时刻 |

环境变量：`JARVIS_PLUGIN_POKEPRO_<KEY>`。

## 工具

| 工具 | 什么时候该用 |
|---|---|
| `poke_send` | 「戳他一下 / 帮我戳戳某人」 |
| `poke_respond` | 适配器收到 poke notice 时调用（参数是 OneBot notice 字典） |
| `poke_schedule_tick` | 内核 cron 每分钟调一次 |
| `poke_settings` | 「戳一戳怎么配的」（含能力自查） |
| `poke_stats` | 「戳了多少次 / 谁最爱戳」 |
| `poke_cooldown` | 「我什么时候能再戳」 |
| `poke_ban_check` | 「能不能禁言他」（纯权限判定） |

## 缺什么（四条，如实）

### 1. 发戳需要平台能力

`platform_api` 没有戳动作，本插件用自带的 `PokeTransport`。没注入时：

```json
{"ok": true, "delivered": 0, "delivered_all": false,
 "missing_actions": ["qq.group_poke"],
 "message": "决策完成（1 人 × 1 次），但一次都没发出去：缺平台动作 qq.group_poke"}
```

`ok=true` 因为**决策确实做了**（冷却通过、目标合法、次数正常）；
`delivered=false` 才是「话没送出去」。两个维度不压成一个布尔。

### 2. 没有 notice 事件入口

Jarvis 的钩子只有 4 个，**没有「戳一戳」事件类型**。所以「被戳 → 自动响应」
在协议层没有入口。

做法：`poke_respond` 工具吃一个 `PokeEvent` 形状的 dict，由**适配器**在收到
notice 时转成工具调用。`PokeEvent.from_dict` 的三层判定与语义属性逐字保留 ——
适配器只要按原形状喂进来，判定逻辑一行不用改。`poke_settings` 的
`event_entry_supported=false` 如实报。

### 3. `command` 模块做不到「伪造事件塞回队列」

原实现复制 event、改消息、`put_nowait` 进事件队列 → 戳一戳能触发任意命令。
Jarvis 没有事件队列，插件也拿不到「执行命令」的通道。

降级：`command` 模块**不自动执行**，只把「该执行的命令」放进
`tool_respond` 的返回值里（`suggested_command`），由调用方决定要不要执行。
`poke_settings` 的 `command_module_supported=false`。

### 4. 素材在磁盘上

`meme_pool` / `record_pool` 的路径解析保留了（相对/绝对、单文件/目录递归、
扩展名过滤），但**插件目录里不放二进制**。缺素材时如实回
`reason=no_asset` + 跳过原因，不拿空字符串去发。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins/pokepro -p "test_*.py" -v
```

103 条。覆盖：事件三层判定与四个语义属性、坏 id 不崩、冷却（用户级/群级/
私聊不适用群冷却/只读查询/`include_group` 两种 reset）、权重池（`<=0` 不进池/
空池/大权重压制/`weight_map` 缺键）、目标解析（`At` 段/文本 `@`/排除自己/
去重/非数字）、禁言权限九宫格 + 抖动夹零、cron（`*`/区间/步长/列表/七种非法/
周日映射/同分钟不重复/跨分钟可再触发）、素材（目录递归/不存在上报/去重）、
统计（计数/排序/往返/坏值跳过）、响应决策（停用/`on_poke` 关/空池/自己发的/
冷却/抽模块/跟戳/概率不命中）、七个工具、两个持久化（坏文件降级）。

发戳全部走 `FakeTransport`，**不发任何外部 HTTP**。假时钟 `FakeClock` 驱动冷却与 cron。

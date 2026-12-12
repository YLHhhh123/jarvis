# broadcast

广播助手：把一条消息群发到多个群/好友，带查重、随机延迟、取证记录与撤回计划。

**状态：`partial`** —— 文本广播**已实现**，**仍缺**：转发原消息 / 撤回 / 拉历史。

**原缺什么**：连文本广播都发不出去。
**现在**：已通 —— 实测 `broadcast_send` 真的调 `message.send_text`。

**仍缺**（四个动作不在 `CATALOG`）：`qq.list_targets` / `qq.forward_message` /
`qq.delete_message` / `qq.get_message_history`。现状是目标由调用方给、
`forwarded=false`、撤回只出清单、查重退化为「按上次记录判断」。

---

原状态说明（保留）：目标解析、查重判定、状态持久化、取证记录、撤回清单
全部实现并测试；**实际投递与撤回依赖平台能力**（见下表）。

## 原插件做什么

`astrbot_plugin_broadcast`（1451 行，从 `astrbot_plugin_group_admin` 拆出）
提供六个指令：

| 指令 | 作用 |
|---|---|
| `/广播 <群聊\|私聊\|全部> <true\|false>` | 引用一条消息，转发到全部开了广播的会话 |
| `/开启广播` / `/关闭广播` | 按序号或当前会话开关单个目标的广播 |
| `/广播列表` | 列出开启/关闭广播的会话 |
| `/撤回广播` | 引用源消息，批量撤回该批次 |
| `/取消广播` | 取消进行中的广播任务 |

三个关键行为：

1. **防风控**：每个目标发送前 `random.uniform(0, broadcast_max_delay)` 秒延迟。
2. **防重复刷屏**：发之前抓目标最近 `history_check_count` 条消息，若上次广播的
   消息 id 还在里面就跳过该目标。
3. **取证**：转发接口不返回 message_id，所以发前/发后各抓一次历史，用
   「差集 + 发送者是自己 + 时间不早于 sent_at-2 + 消息指纹唯一」定位新消息 id，
   写进 `broadcast_state.json`，`/撤回广播` 才有 id 可用。

## AstrBot 的什么机制迫使它那样实现

- 转发、撤回、拉历史**全是 OneBot action**，插件只拼参数。
- 转发**拿不到 message_id** —— 整套差分取证逻辑因此存在。
- 「定时广播」实际是 `asyncio.create_task` 起后台任务 + 另一个 task 等它跑完
  再发汇总；`terminate()` 里取消。
- 目标开关直接存插件配置（`disable_gids` / `disable_uids`），每次改都
  `save_config()`。

## Jarvis 里换成什么

| 原来的东西 | 现在 |
|---|---|
| `BroadcastScope` 枚举 | `parse_scope()` + `SCOPE_ALIASES` 表 |
| `BroadcastTarget` dataclass | `normalize_target()` 返回纯 dict（JSON 友好） |
| `BroadcastService.broadcast()` 一大段 | 拆成 `plan_broadcast()`（纯逻辑）+ `execute_broadcast()`（唯一碰平台） |
| `asyncio.sleep(random...)` | 计划里每个 step 带 `delay` 字段，`rng` 可注入 |
| `BroadcastState` 直接读写文件 | `to_dict`/`from_dict` 纯函数 + `load`/`save` 薄封装 |
| 配置里的 `disable_gids` | `DisabledTargets` 对象（可独立测） |
| `_message_fingerprint` | `message_fingerprint()`，逐字保留剔字段规则 |
| if-else 判重 | `decide_duplicate()` 返回 `(bool, reason)`，reason 进返回值 |

**故意保留的细节**：`parse_target_and_index()` 里「只给一个数字时按群聊序号」
这条隐式规则；`message_fingerprint` 剔除 `cache`/`proxy`/`timeout` 与
`reply.id`；`trim` 按批次最晚时间裁剪。

## 需要的平台动作

| 动作 | 语义 | 现状 |
|---|---|---|
| `session.context` | 拿发送者/群/self_id | ✅ 在 CATALOG 里 |
| `message.send_text` | 发一条文本 | ✅ 在 CATALOG 里 |
| `qq.list_targets` | 列群 + 列好友 | ❌ 缺 → `targets` 必须由调用方给 |
| `qq.forward_message` | 转发原消息 | ❌ 缺 → 降级发文本，`forwarded=false` |
| `qq.delete_message` | 撤回 | ❌ 缺 → 撤回只出清单 |
| `qq.get_message_history` | 拉历史（查重） | ❌ 缺 → 查重退化为「无历史则照发」 |

**为什么不往 CATALOG 里加**：`platform_api.py` 是宿主契约文件，本批任务不许改。
这四个动作写进 `MISSING_ACTIONS` 常量，测试里有一条
`test_missing_actions_absent_from_catalog` 钉住「缺口必须是真的缺口」——
哪天宿主补上了，那条测试会失败，提醒改写调用点。

## 工具

| 工具 | 需要平台 | 说明 |
|---|---|---|
| `broadcast_plan` | 无（`session.context` 可选） | 出计划：发给谁、隔多久、谁被跳过 |
| `broadcast_send` | `message.send_text` | 按计划真发，逐目标容错 |
| `broadcast_toggle_target` | 无 | 开关单个目标的广播 |
| `broadcast_list_targets` | 无 | 渲染开启/关闭两段清单 |
| `broadcast_recall_plan` | 无 | 列出要撤的消息（不真撤） |
| `broadcast_capabilities` | 无 | 必需动作与缺口 |

## 测试

```
python -m unittest plugins.broadcast.test_main
```

85 条。覆盖：范围解析 4、目标/序号解析 7、目标归一 6、指纹 5、排序 4、
记录 5、状态 15、开关 4、判重 6、计划 12、文案 4、执行 12、清单 3。

## 缺什么（一句话）

宿主没有「列会话 / 转发原消息 / 撤回 / 拉历史」四个动作，所以本插件能算、
能记、能出撤回清单，但**发出去的是文本而不是原消息转发**，撤回也只是清单。

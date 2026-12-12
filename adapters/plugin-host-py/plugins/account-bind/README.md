# account-bind

大小号绑定：会话合并 + 好感度按主号累计。

**状态：`complete`** —— 绑定、解绑、验证码、会话合并判定、好感度累计/查询/注入
全部可用，**且不需要任何平台动作**（纯状态机）。`requires_actions = []` 是刻意的。

> `DECISIONS.md` 第五节明说：本插件与 `account_link` **都要保留**。
> bind 合并同类账号的**会话**，link 打通**跨平台身份 + 管理员权限同步**。
> 能力不同，不是子集关系。

## 原插件做什么

`astrbot_plugin_account_bind`（531 行）：

| 指令 | 作用 |
|---|---|
| `/绑定 <账号ID>` | 主号发起，生成验证码 |
| `/绑定确认 [验证码]` | 小号确认（可带验证码，也可不带） |
| `/绑定直连 <主号> <小号>` | 管理员直接绑 |
| `/解绑 <账号ID>` | 主号解绑 |
| `/绑定列表` | 看绑定关系 |
| `/好感 [@某人]` | 查好感度 |

三件事：

1. **会话级合并**：小号**私聊**时 `session_id` 归一化成主号 —— 真共用聊天记录。
2. **好感度按主号累计**：小号发言算到主号头上。
3. **LLM 注入**：按等级拼一句「好感度越高可以越亲近」。

## AstrBot 的什么机制迫使它那样实现

1. **会话合并只能改写 `event.session_id`。** 但只在「发送目标不依赖 session_id」
   的平台成立 —— `weixin_oc` 的发目标就是 session_id，改了会把回复投错人。
   于是 `SESSION_MERGE_PLATFORMS = ("aiocqhttp", "telegram")`，
   `qq_official` 也排除（官方通道回发依赖原始 session_id）。
2. **`qq_official` 连 @ 都不一样。** 入站不写 `role`（`is_admin()` 恒 False），
   @ 别人是正文里的 `<@openid>` 纯文本，openid 不是纯数字。所以提取规则要三套。
3. **好感度两种口径。** `affection_scope` 决定 key 是 `owner` 还是 `gid:owner`；
   `affection_separate_groups` 里的群永远按群独立。历史存过 `gid:owner`，
   切到 global 要一次迁移合并。
4. **累计要冷却。** 60 秒内同一 key 只记一次。

## Jarvis 里换成什么

| 原来的东西 | 现在 |
|---|---|
| `bindings` dict 线性扫 | `BindingTable` 双表（正向 + 反向），`canonical()` O(1) |
| `canonical()` 遍历所有 owner | 同上 |
| `pending` dict | `PendingBind` 对象 + `find_pending_for` / `confirm_pending` / `prune_pending` |
| `_extract_qq` 一长串 if-else | `extract_account_ids()`，三套规则写在 docstring 表里 |
| `affection` dict + `_last_affect` | `AffectionLedger`，时钟注入，含 `migrate_global` |
| `_migrate_affection_global` | `AffectionLedger.migrate_global()`，返回审计表 |
| `event.session_id = owner` | 钩子返回 `Modified(payload={"ident": {...}})` |
| `req.system_prompt += block` | 钩子返回 `Modified(payload={"system_append": ...})` |

**两个钩子的 priority 都是照抄原插件的**：`on_turn_begin` 用 `1000000`
（会话合并必须在一切「按会话读状态」的钩子之前），`on_llm_request` 用 `-160`
（好感度要比人格注入更早，才不会被覆盖）。

**修了原实现的两个问题**：

1. `bindings` 只有正向表，每次 `canonical()` 都要线性扫。现在反向表同步维护。
2. `qq_official` 提取时对原文跑 `\d{5,}`，而 openid 里常含连续数字
   （`<@ABCDEF0123456789ABCD>`）→ 会多抠出一个假账号 id。现在先把 openid
   段从正文抹掉再抠数字。

## 平台能力

**零需求。** `requires_actions = []`，`plugin.toml` 里也是空数组。
`account_capabilities` 工具和测试都会核对这一点 —— 有一条
`test_everything_works_without_platform` 在默认（不支持任何动作）客户端下
跑完整流程（绑定 → 累计 → 查询）。

这不代表它「不需要平台」才能**用起来**（消息还是平台送进来的），
而是它**不调用任何平台动作**：所有状态都在插件自己手里。

## 平台支持矩阵（工具会原样返回）

| 平台 | 绑定/好感度 | 会话合并 |
|---|---|---|
| `aiocqhttp` | ✅ | ✅ |
| `telegram` | ✅ | ✅ |
| `weixin_oc` | ✅ | ❌（发目标依赖 session_id） |
| `qq_official` | ✅ | ❌（回发依赖原始 session_id） |

## 工具与钩子

| 入口 | 说明 |
|---|---|
| `account_bind_request` | 发起绑定（管理员直接绑，普通用户出验证码） |
| `account_bind_confirm` | 小号确认（验证码制 / 确认制） |
| `account_bind_direct` | 管理员直连 |
| `account_unbind` | 解绑（小号不能解） |
| `account_bind_list` | 绑定关系（主号看小号，小号看主号） |
| `account_canonical` | 归一化查询 |
| `account_affection` | 好感度（自动归一到主号） |
| `account_add_affection` | 累计好感（冷却 + 指令过滤） |
| `account_affection_scope` | 口径查询 |
| `account_capabilities` | 能力边界 |
| `on_turn_begin`（1000000） | 会话合并 |
| `on_llm_request`（-160） | 好感度注入 |

## 测试

```
python -m unittest discover -s plugins/account-bind -p "test_*.py"
```

135 条。**全部在没有任何平台客户端的情况下跑通** —— 这就是 `complete` 的证据。

覆盖：id 提取 10、平台表 3、绑定表 24、好感度 key 5、等级 2、账本 24、
渲染 5、会话合并 4、@ 检测 5、指令判定 2、合并钩子 9、注入钩子 9、工具 31、清单 2。

## 有意留下的边界

`decide_session_merge` 把「私聊」定义为 `group_id is None` 或
`group_id == sender_id`。按 `PLUGIN-HOOKS.md`，`group_id` 缺席只表示
「不知道」，所以这条判定是保守的：不知道群号的会话才合并。宁可少合并，
也不能把群消息的会话错并到私聊上。

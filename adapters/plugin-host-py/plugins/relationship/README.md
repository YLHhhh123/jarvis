# relationship —— 人际关系管理（审批 + 图谱）

> 由 `astrbot_plugin_relationship` v1.0.0（1,995 行：`main.py` 262 + `relationship_lib/` 1,700+）移植。

## 状态：`partial`

**审批状态机、卡片文本往返、自动决策、通知判定、关系图谱、批量输入、权限判定
全部完整**；**八个平台动作全是缺口**（同意/拒绝申请、加好友、删好友、退群、
查群列表/好友列表/群成员、发联系人卡片）。

## 原插件做什么

机器人自己收到的**好友申请**与**群邀请**先拦下来交给审批员，而不是默默通过：

1. 申请到达 → 渲染成一张**审批卡**私聊给审批员；
2. 审批员**引用那张卡**发 `/同意` `/拒绝` `/拉黑`；
3. 插件解析卡片文本 → 回传 `flag` 给平台执行审批；
4. 自动规则可覆盖人工：全局自动拒绝 / 黑名单直接拒并拉黑 / 自动同意；
5. 群通知（被设为管理员、被禁言、被踢、被拉进新群）走另一套判定：
   禁言超过阈值退群、被踢把群/人拉黑、被拉进新群过四道检查；
6. `/群列表` `/好友列表` `/退群` `/删好友` `/推荐` `/抽查` 这批运维命令。

## AstrBot 的什么机制迫使它那样实现

**1. 「把结构化数据渲染成文本、再解析回来」** —— 这是这个插件最值得看的设计：

```
【好友申请】同意/拒绝/拉黑：
昵称：小明
QQ号：12345678
flag：1755...==
验证信息：你好
```

审批员引用的是一条**消息**，插件只能拿到它的文本。所以「审批卡 = 序列化格式」。
`to_display_text()` 输出、`from_display_text()` 解析，中间靠那个 `flag` 字段
把一次性凭据带回来。

**2. `flag` 是 OneBot 的一次性凭据。** `set_friend_add_request(flag=..., approve=...)`
必须原样回传，所以它必须被塞进卡里 —— 这也是为什么「文本即序列化」不是设计洁癖
而是被迫的。

**3. 通知是 `post_type=notice` 的入站事件。** `NoticeMessage.from_raw(raw)` 从
`raw_message` 读 `notice_type` / `sub_type` / `duration`，`is_self_notice()` 判定
「是否针对我自己」。入站事件不是平台动作。

**4. 审批员身份来自宿主配置。** `PluginConfig.__init__` 把
`context.get_config()["admins_id"][0]` 塞进 `manage_users` —— 在 AstrBot 里
「审批员」= 平台管理员 + 手工加的名单。

**5. 判「我已在该群」要查群列表**（`get_group_list()`），已在群里就**不**回
`approve`（避免平台报 1200）—— 这不是可选的优化，是必须的：我明明在群里，
再同意一次会得到一个错误码，而用户看到的「已同意」会让他以为多了条记录。

**6. 退群前 `asyncio.sleep(5)`。** 先回一句话再等 5 秒退 —— 不退这么快的话
用户看不到那句话（消息发不出去，因为已经不在群里了）。

## 换成什么

### 1. 卡片文本往返完整保留

```python
request.display()                     # → 那张审批卡
parse_request_text(card_text)         # ← 解析回 Request（不登记）
```

解析必须容忍三件事（都是真实会遇到的情况）：

- **前后有多余内容**（引用前缀、空行）—— 按 `label：` 取，不按行号；
- **字段顺序打乱** —— 同上；
- **缺 `验证信息`** —— 原实现 `setdefault("comment", "无")`，照搬。

必需字段不全就返回 `None`：宁可提示「无法解析」也**别用半条数据去审批**。
`test_missing_flag_rejected` / `test_missing_group_id_rejected` 钉住这两条。

全角与半角冒号都认（`：` 与 `:`）—— 卡片是我们自己渲染的，但转发/手打时
可能被改。

### 2. 审批状态机

```
pending ──approve──> approved
   │──reject───> rejected
   │──block────> blocked   （同时进黑名单）
   │──TTL──────> rejected   （decided_by = "ttl"）
```

`decide()` 返回 `need_action` 与要发的 `action` + `params`，**不自己调平台**：

```json
{"ok": true, "state": "approved", "need_action": true,
 "action": "qq.set_friend_add_request",
 "params": {"flag": "1755...==", "approve": true}}
```

`already_friend` / `already_in_group` 时返回 `need_action: false` 且**状态不变**
（原实现把 `approve` 置 `None` 正是这个语义）。

**新增 TTL**（原实现没有）：`request_ttl_hours` 默认 72 小时。理由：`flag` 是
一次性凭据，过期后回传必然失败，留着只会让审批员点出一个错误。

同意时**自动解除黑名单**（原实现 `block_* is False` 时 `remove_*`）；
拉黑时**自动加入**。

### 3. 通知判定做成纯函数

```python
decide_notice(notice, *, group_name, group_member_count, my_group_count,
              mutual_members, max_ban_seconds, ...)  ->  NoticeResult
```

入参全是**已经查好的事实** —— 判定本身不需要平台。查群名、查群人数、
查群成员列表是平台动作，由调用方先做。

四类分支与判定顺序照搬：

| notice_type | sub_type | 判定 |
| --- | --- | --- |
| `group_admin` | `set` / 其它 | 被设为 / 撤了管理员 |
| `group_ban` | — | `duration=0` 解除；`> max_ban_seconds` 退群 |
| `group_decrease` | `kick_me` | 被踢；可选把群/人拉黑 |
| `group_increase` | `invite` | 审批员拉的直接放行；否则过四道检查 |

「被拉进新群」的四道检查顺序：**黑名单群 → 群人数（小/大）→ 我的群容量 →
群内互斥成员**。顺序有意义：容量先命中就报容量，不会同时抱怨人数。
`test_mutual_checked_after_capacity` 钉住。

**互斥成员排除两种人**：我自己（原实现 `mutual.discard(user_id)`）与
**操作者**（把我拉进群的人）。后者是原实现没有的 —— 把我拉进群的人如果恰好
也在互斥名单里，我会立刻退群，那让「谁拉我」和「谁在群里」纠缠在一起。
`test_mutual_excludes_operator` 钉住。

### 4. 关系图谱（新增）

原插件只有 `/群列表` `/好友列表` 两个「拍平打印」的命令 —— 它能回答
「我有哪些群」，回答不了「这两个群有几个共同成员」。图谱补这一层：

```
节点：user:123 / group:456（带 name）
边：  friend（用户-用户）、member（用户-群）
```

能力：邻居（可按 kind 过滤）、度数、`friends_of` / `groups_of` / `members_of`、
**共同好友**、**共同群**、**连通分量**、统计。

连通分量**只走 `friend` 边** —— 「通过同一个群连得上」不是好友关系，
混进来会让「谁和谁是一伙的」失去意义。`test_components_only_friend_edges` 钉住。

### 5. 批量输入解析

`parse_multi_input("1 3-5 999999", total=5)` → `({0,2,3,4}, {"999999"})`

边界规则照搬：数字落在 `1..total` 内当序号，否则当 ID（群号/QQ 号通常 6+ 位，
所以「超出范围的数字」几乎必然是 ID 而不是打错的序号）。

### 6. 权限

```python
is_approver(uid, *, is_admin=False) -> bool
```

`is_admin` **由宿主给**（平台管理员身份是平台事实，插件不自己查）。
原实现从 `context.get_config()["admins_id"]` 拿 —— 那是宿主配置，
在 Jarvis 里对应 `platform_api` 的 `auth.resolve_tier`，是平台动作。

## 缺什么（精确列表）

| 缺的 | 动作名 | 影响 |
| --- | --- | --- |
| 同意/拒绝好友申请 | `qq.set_friend_add_request` | `decide()` 给出 action+params，但发不出去 |
| 同意/拒绝群邀请 | `qq.set_group_add_request` | 同上（`sub_type=invite`） |
| 加好友 / 删好友 | `qq.delete_friend` | `/删好友` 与 `/加好友` 不可用 |
| 退群 | `qq.set_group_leave` | 通知判定给出 `leave_group`，但执行不了 |
| 查群列表 | `qq.get_group_list` | 「我已经在群里」需调用方自己提供 `already_in_group` |
| 查好友列表 | `qq.get_friend_list` | 「已经是好友」需调用方自己提供 `already_friend` |
| 查群成员 | `qq.get_group_member_list` | 互斥成员检查需调用方自己算好传进来 |
| 发联系人卡片 | `qq.send_contact_card` | `/推荐` 不可用（OneBot `contact` 段） |

**全部 8 个动作都不在 `platform_api.CATALOG` 里** —— 那正是缺口本身。
`test_actions_absent_from_catalog` 断言它们确实不在；`rel_capabilities`
逐条列出「缺什么 + 为什么」。

**一处设计取舍**：本插件**完全不调** `platform_api`（只调
`platform_api.missing_actions()` 做自述）—— 因为八个动作一个都不可用，
写 `platform_api.call` 只会得到一堆必然抛异常的代码。判定逻辑与动作的边界
用返回值划清：

```python
result = plugin.decide("f1", "approve", is_admin=True)
# result["need_action"] == True
# result["action"] == "qq.set_friend_add_request"
# result["params"] == {"flag": "...", "approve": True}
# → 调用方拿着这三样去调平台
```

这样接上平台时**插件一行不用改**，只是调用方多了一步。

## 工具

| 工具 | 用途 |
| --- | --- |
| `rel_request` | 登记申请（`raw` 事件体或直接给字段），跑自动规则 |
| `rel_parse` | 试跑卡片解析（不登记） |
| `rel_pending` | 待审批队列（含卡片文本与 flag） |
| `rel_decide` | 审批（flag 或整张卡文本都行） |
| `rel_blacklist` | 黑名单（user / group） |
| `rel_approver` | 审批员名单 |
| `rel_notice` | 群通知判定（返回该做什么，不执行） |
| `rel_graph` | 关系图谱（10 个 action） |
| `rel_batch` | 批量输入解析 |
| `rel_capabilities` | 完整度自述 |

## 配置

```toml
[config]
manage_group = ""          # 审批群号（空 = 只私聊审批员）
manage_users = []          # 审批员（平台管理员由宿主传 is_admin）

auto_agree_friend = false
auto_reject_friend = false
auto_agree_group = false
auto_reject_group = false

user_blacklist = []
group_blacklist = []

request_ttl_hours = 72.0   # 新增：待审批多久失效（0 = 永不）

max_ban_hours = 24.0       # 原 max_ban_days，换成小时避免浮点
block_small_group = false
min_group_size = 5
max_group_size = 0
max_group_capacity = 200
kick_block_user = false
kick_block_group = false
mutual_blacklist = []

data_dir = ""
```

`max_ban_days` → `max_ban_hours`：原实现是 `self.max_ban_days * 24 * 60 * 60`，
配成 `0.5` 天会得到 43200 秒但读起来不直观。换成小时，`1.5` 就是 5400 秒
（`test_ban_hours_to_seconds`）。

## 测试

178 条。`python -m unittest plugins.relationship.test_main`

**不发外部请求**：全部纯逻辑，持久化用 `tempfile` 真写本地文件。没有平台调用，
所以也不需要假平台客户端。

| 分组 | 覆盖 |
| --- | --- |
| `FormatDurationTests` | 各单位、组合、负数/垃圾、数字字符串 |
| `DisplayTests` / `ParseTextTests` | 两种卡片的渲染；**往返**、乱序字段、缺 comment 容忍、缺 flag/群号拒绝、无标题、半角冒号、双标题优先群邀请 |
| `ParseEventTests` / `FillNamesTests` | friend / group+invite / group+add 拒绝、非 request、缺 id；未知昵称/群名、优先给定 |
| `AutoDecideTests` | 默认人工、**自动拒绝优先**、**黑名单压过自动同意**、两条 group 分支、空黑名单项 |
| `DecideManualTests` | 同意/拒绝/拉黑（两种 kind）、extra 备注、already_* 不改状态、未知动作、无昵称回退到 id |
| `NoticeFromRawTests` | 自我通知、我自己操作自己、非通知、缺 self_id、垃圾、duration 缺省 |
| `DecideNoticeTests` | 管理员设/撤、禁言（含边界 `==` 不退）、禁言上限关闭、解除、被踢（含拉黑两项）、被拉进群六种分支（干净/审批员放行/黑名单/小群边界/大群/容量边界/互斥）、判定顺序、未知通知 |
| `ParseMultiInputTests` | 单序号、超范围转 ID、区间两种分隔符、反序、裁剪、混合、空、垃圾、total=0 |
| `GraphTests` | 加边去重、自环拒绝、双向邻居、kind 过滤、共同好友/共同群、**连通分量只走 friend 边**、删节点连带删边、往返、五种坏输入 |
| `PermissionTests` | 管理员直通、名单、空 uid、增删、黑白名单增删与拒绝 |
| `RequestFlowTests` | 登记/重复/缺 flag、自动同意与自动拉黑入名单、补昵称、队列排序、TTL 失效与关闭、审批权限、同意/拒绝/拉黑、解/入黑名单、重复审批、already_*、持久化、坏条目过滤 |
| `NoticeFlowTests` | 拉黑落到名单、**互斥排除操作者**、审批员跳过检查、未知通知 |
| `ToolTests` | 10 个工具闭环（含用整张卡文本审批、拿不到 flag 的拒绝、`leave_action`） |
| `RegistrationTests` | 10 个工具都注册、零第三方导入、无 `except: pass`、8 个动作不在 CATALOG、**不调 `platform_api.call`** |
| `StoreTests` / `ConfigTests` | 原子写、坏 JSON 留档、写失败；缺省、小时换秒、垃圾值、负数夹紧 |

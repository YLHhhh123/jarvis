# 记忆归属（Owner）、混合维度、群聊隐私决议与四态生命周期

这份文档解释记忆库的**归属模型**：谁写的记忆归谁、检索时谁能看到什么、
**在群里能不能说出口**，以及记忆怎么老去。
改动 `crates/jarvis-core/src/store/{identity,memory,backend,settings,life}.rs`
或 `crates/jarvis-brain/src/memory/privacy.rs` 之前请先读完。

---

## 0. 这一版改了什么（v1 → v2）

| 维度 | v1 | v2 |
|---|---|---|
| 归属 | `{user, group, scope}`，私聊/群**二选一** | `{user, groups}`，**混合维度**，可同时有 |
| 可见性 | `match owner.scope` | 由「有哪个维度」推导，两维各算一档取 max |
| 群聊隐私 | 只靠可见性（自己的私聊记忆在群里可见=可说） | 可见性 **+ 群聊隐私决议**（三态：带入/脱敏/不带） |
| 生命周期 | 无（全部永远 Active） | 四态 `Active/Silent/Disabled/已删除`，cron 驱动 |
| 用户级设置 | 无 | `user_settings`（`recall_fail_mode`） |

**`OwnerScope` 已废弃**，只剩两个用途：迁移时读 v1 的 `owner_scope` 列
（`OwnerScope::to_owner`），以及 `row_to_memory` 在 `owner_groups` 为空时
的降级兜底。生产代码不该再出现 `match scope`。

---

## 1. 为什么用内部 id，而不是 raw id

外部世界的 id 不稳定，这是平台的属性而不是偶发事故：

| 事件 | raw id 会怎样 |
|---|---|
| 用户换绑手机号 / 改 QQ 号 | 同一串数字换了一个人 |
| 换平台（QQ → Telegram） | 同一个人换了一串数字 |
| 大小号 | 同一个人有多串数字 |
| 群升级 / 迁移 | 群号变，历史消息号段不变 |
| 微信 openid | 同一用户在不同 appid 下 openid 不同 |

如果 `memories.owner_user` 直接存 `"123456"`，那么上面任意一行发生，
记忆归属就**静默**错了 —— 没有人会收到报错，只是某天张三打开对话，
发现 AI 记得李四的私事。

所以引入一层对照表：

```
(platform, raw_id, kind)  ──►  internal_id  ──►  memories.owner_user
        外部                    稳定                只认这个
```

变更发生时只改一行对照表，几万条记忆一个字都不用动。

**副作用（好的那种）**：记忆库里没有真实 QQ 号。要追溯是谁，
得同时拿到 `identities` 表 —— 而那张表可以单独加密或单独备份。

### 内部 id 的格式

```
usr_3f9a1c2b7d4e4a8f5c6d7e8f9a0b1c2d
grp_7b2e4f6a8c0d1e3f5a7b9c1d3e5f7a9b
```

- 前缀 `usr_` / `grp_`：**不是装饰**。内部 id 会出现在日志、导出、
  未来的记忆库 UI 上；一串裸 uuid 无法一眼看出「这是人还是群」，
  排查时只能去对照表反查。
- 32 位十六进制（uuid v4 的 simple 形式）：122 位熵。比完整 36 字符短，
  在几万条记忆的量级上存储差异可观，碰撞概率仍然可忽略。

---

## 2. 对照表结构

```sql
CREATE TABLE identities (
    internal_id TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,       -- 'user' | 'group'
    created_at  INTEGER NOT NULL
);

CREATE TABLE identity_aliases (
    platform    TEXT NOT NULL,       -- 'qq' | 'telegram' | 'weixin' | …
    raw_id      TEXT NOT NULL,       -- QQ 号 / openid / 群号
    kind        TEXT NOT NULL,       -- 'user' | 'group'
    internal_id TEXT NOT NULL REFERENCES identities(internal_id) ON DELETE CASCADE,
    created_at  INTEGER NOT NULL,
    PRIMARY KEY (platform, raw_id, kind)
);
CREATE INDEX idx_alias_internal ON identity_aliases(internal_id);
```

### 三个设计点

**① 两张表而不是一张宽表。** 一对多：接大小号绑定后，一个 `internal_id`
有 N 条别名。宽表要存 `raw_id_1..raw_id_n`（无法查询）或 JSON 数组
（无法建唯一约束 —— 而唯一约束正是幂等的保证）。

**② 主键含 `kind`。** QQ 号与群号都是纯数字，形状上无法分辨。
不带 `kind` 的话「用户 789 的私聊」与「群 789 的记忆」会撞成同一个内部 id
—— 一次跨边界的可见性泄漏。

**③ `PRIMARY KEY (platform, raw_id, kind)` 是幂等的载体。**
写入走 `INSERT ... ON CONFLICT DO NOTHING` + 回查（不是 `INSERT OR REPLACE`：
后者会 delete 再 insert，并发下抹掉另一线程刚建的行，还会**级联删除**别名）。

### 解析流程（`SqliteIdentityBackend::resolve`）

1. 先查 → 命中就返回（热路径，几乎总是命中）
2. 插入 `identities` 行（`DO NOTHING`）
3. 插入 `identity_aliases` 行（`DO NOTHING`）
4. **回查**：并发下赢家可能不是我，必须读回库里那条的 id
5. 若我建的 `identities` 行没被用上，删掉这个孤儿

第 4 步不能省。直接用本地生成的 uuid 会造出两个内部 id 指向同一个 raw id，
而记忆散落在两个 id 上 —— 用户看到的是「AI 完全失忆」。

### 大小号绑定

两个动作，语义不同：

- `bind_to(platform, raw_id, kind, internal_id)`：只接受**没见过**的别名。
  已有归属时**报错**。理由：一条已存在的别名突然指向别人，会让它名下
  全部历史记忆瞬间归到另一个人头上 —— 一个手滑的绑定命令就能合并
  两个人的记忆，且不可逆。
- `reassign(...)`：明确表达「我知道它有归属，我要搬走」，返回旧 id。
  调用方据此决定记忆要不要一起迁 —— 那个决定不该由身份层替它做，
  因为答案完全不同：大小号合并要迁，绑错人要把记忆还回去。

`purge_orphan_identities()` 清理没别名指向的身份，**只删空的**
（`WHERE NOT EXISTS (SELECT 1 FROM identity_aliases ...)`）。
上层没把记忆迁完之前不能调它。

---

## 3. 迁移策略

### 版本号

用 SQLite 的 `PRAGMA user_version`，不用「有没有这一列」自省。
理由是后者在多步演进时会退化：第 3 步依赖第 2 步建的索引时，
「列在不在」无法表达「第 2 步跑过了没有」。

```rust
pub const SCHEMA_VERSION: i64 = 2;
const MIGRATIONS: &[Migration] = &[migrate_v1_add_ownership, migrate_v2_mixed_ownership];
```

### 每个步骤必须幂等

`user_version` 的写入与 DDL **不在同一个事务里**
（`PRAGMA user_version = N` 不能在 `execute_batch` 的多语句事务中可靠回滚），
进程在两者之间被杀掉是完全可能的。下一次启动会重跑那一步，
而它必须什么都不做。

所以 v1 的做法是：

```rust
for (col, decl) in additions {
    if has_column(conn, "memories", col)? {
        continue;               // 幂等：已经加过了
    }
    conn.execute(&format!("ALTER TABLE memories ADD COLUMN {col} {decl}"), [])?;
}
```

`has_column` 走 `PRAGMA table_info(x)`。需要它是因为
`ALTER TABLE ADD COLUMN` **没有** `IF NOT EXISTS` 语法。

### v1 → v2：混合维度 + 四态

`migrate_v2_mixed_ownership` 做四件事：

**① 加新列**（`has_column` 幂等）

```
owner_groups   TEXT NOT NULL DEFAULT '[]'    -- JSON 数组
state          TEXT NOT NULL DEFAULT 'active'
last_used_at   INTEGER NOT NULL DEFAULT 0
```

**② 补齐基础列**。`SCHEMA` 的 `CREATE TABLE IF NOT EXISTS` 在老库上
会被整句跳过 —— 于是一个真正古老的库（连 `title` 都没有）走完迁移
之后仍然缺列，打开不报错、**第一次查询才炸**。实测抓到过这个：
造一个 5 列的最小老表，迁移全绿，然后 `get()` 报
`no such column: title`。所以 v2 顺手把 8 个基础列补到最小可用形状，
默认值与 `SCHEMA` 逐字对齐。

**③ 翻译归属**

| v1 | v2 |
|---|---|
| `owner_scope='group'` + `owner_group='grp_x'` | `owner_groups='["grp_x"]'`、`owner_user` **清空** |
| `owner_scope='private'` + `owner_user='usr_x'` | `owner_user` 保留、`owner_groups='[]'` |
| `owner_scope='global'` | 两者都空（= `None`） |

**为什么 `group` 作用域要清空 `owner_user`**：这一步是实测抓出来的。
只改 `owner_groups` 的话，`row_to_memory` 会用「非空 `owner_groups` +
原始 `owner_user`」拼出归属 —— 于是 v1 的「A 群的事，发言人是张三」
迁上来就变成 `{user: 张三, groups: [A]}`，**凭空多出一个人维度**。

后果不是数据不整齐，而是**行为变了**：所有历史群记忆会突然开始过
群聊隐私决议，意味着「上周群里说的事」今天被判定成「不该说」——
AI 在自己的群里突然装傻。v1 语义是「group 只按群匹配，
user 仅作追溯」，迁移必须保持它。

**④ 索引**：`idx_mem_state`、`idx_mem_scope_legacy`。

`owner_groups` **没有索引**：它是 JSON 数组，SQLite 建不了普通索引。
检索走 Rust 侧的 `tier_of`（与改造前一致的 O(n) 路径）。
留下这条注释是为了让「为什么没有 `idx_mem_owner_groups`」
在下次改 schema 时不成为一个疑问。

### `owner_group` 老列保留不删

SQLite 删列要重写整张表（中途失败会留半成品）。更实际的理由：
**留着能回滚**。回滚到 v1 二进制时 `owner_scope` 与 `owner_group`
都还在，老代码读到的是它当初写的那份数据。

为了让回滚也不出错，v2 的 `upsert` **继续维护这两个老列**：
`owner_group` 写维度里的第一个群，`owner_scope` 由维度推导
（`legacy_scope_of`）。否则一条 `owner_groups=['g']` 的记忆在 v1
眼里会变成 `owner_scope='global'`（读不出来 ⇒ 全局），
那是**一次可见性放宽**。

### 版本前进的方向

- `from <  SCHEMA_VERSION`：逐级跑迁移
- `from == SCHEMA_VERSION`：什么都不做
- `from >  SCHEMA_VERSION`：**报错**。用户回滚了二进制，
  新版本可能已经写了老代码读不懂的数据。硬读会得到一堆静默错误的记录
  —— 那比「启动失败」糟得多：启动失败会被人看见，错误的记忆不会。

### v0 老数据的语义

全部落成：

```
owner_user     = NULL
owner_group    = NULL
owner_scope    = 'global'
owner_groups   = '[]'
state          = 'active'
last_used_at   = 0
origin_*       = NULL
```

意思是「这些是加归属之前写的，当全局记忆处理」。**行为与改造前完全一致**：
改造前所有记忆对所有人可见，改造后它们仍然对所有人可见，
也仍然是 `Active`（参与检索）。

### 一个踩到的坑：索引不能放进 `SCHEMA`

第一版把 `CREATE INDEX ... ON memories(owner_user)` 写进了 `SCHEMA` 常量。
`SCHEMA` 是**先于**迁移跑的（它负责给新库建表），于是老库上
`CREATE INDEX` 引用了还不存在的列 → **连打开都失败**。

所以归属相关的索引放在 `migrate_v1_add_ownership` 里，那个位置保证
「列刚被加上」。代价是**光跑 `SCHEMA` 得不到完整结构**：

> `SCHEMA` 建表，`migrate` 补列与索引，两者都必须跑。

---

## 4. 混合维度：谁能看到什么

### 两个维度，不是一个枚举

```rust
pub struct MemoryOwner {
    /// 个人维度：这条记忆是不是「某个人的事」。**一个。**
    pub user: Option<String>,
    /// 群维度：这条记忆在哪些群共知。**复数。**
    pub groups: Vec<String>,
}
```

**没有 `scope` 字段。** 它是冗余的：可见性完全由「有哪个维度」推导，
而一个枚举会与维度字段自相矛盾（`scope=Group` 但 `groups` 为空）。

现实里两维不互斥：

| 场景 | v1 只能选一个 | v2 |
|---|---|---|
| 张三在 A 群说他下月换工作 | `group`（丢掉「这是张三的事」）或 `private`（A 群其他人看不到） | `{user: 张三, groups: [A]}` |
| 张三的过敏史在 A、B 两群都提过 | `group` 只能一个群 | `{user: 张三, groups: [A, B]}` |
| 纯群规（周五不加班） | `group` | `{user: null, groups: [A]}` |
| 人设（说话简洁） | `global` | 两维都空 = `None` |

`groups` 是**复数**：同一件事在多个群共知是常态（转发、跨群同步）。
用 `Option<String>` 会让它变成两条内容/时间/重要度都相同的重复记忆，
而重复条目会互相稀释召回分数。

### 唯一判定入口

`OwnerFilter::tier_of(&Memory) -> Option<OwnerTier>`：

- 返回 `None` = **不可见**
- 返回 `Some(tier)` = 可见，且该档位参与排序

**两个后端与召回后端都只调这一个函数。** 不各写一份 `if scope == Private` ——
两份判定迟早会分叉，而分叉的那一侧就是泄漏。

### 可见性规则：任一维度命中即可见，两维取**较高**档位

```text
个人维度命中（owner.user == filter.user）
  私聊上下文 → 3（Current：本人的事，就在这场对话里）
  群聊上下文 → 2（Secondary：可参考，但不该抢当前这场的话头）
群维度命中（owner.groups 与当前场景有交集）
  群聊上下文且命中当前群 → 3（Current）
  私聊上下文且命中参与过的群 → 2（Secondary）
  其他 → 不贡献
两维都没命中 → 不可见
```

**为什么取 max 而不是 min**：「张三在 A 群里说的事」在 A 群被召回时，
群维度给 3、个人维度给 2。取 min 会把它降到「跨场景」，
而它明明就是**当前这个群刚刚说过的话**。

**取 max 会不会让本该低的变高**？不会 —— max 只在两维**各自都命中**
时起作用，而「都命中」说明这条记忆与当前场景有两条独立的相关性证据。

**「不知道谁在说话」时**（`filter.user == None`）个人维度**一处都不放行**。
群聊丢掉 `sender_id` 时，一条私聊记忆都不会被放出来。

### 可见性矩阵（v2）

| 记忆的归属 | 私聊（本人） | 私聊（别人） | 群聊（本群成员） | 群聊（没参与的群） |
|---|---|---|---|---|
| 全局（两维空） | ✅ 1 | ✅ 1 | ✅ 1 | ✅ 1 |
| 只有 `user=本人` | ✅ 3 | ❌ | ✅ 2 | ❌ |
| 只有 `user=别人` | ❌ | ❌ | ❌ | ❌ |
| 只有 `groups=[A]`，我在 A | ✅ 2 | ✅ 2 | ✅ 3 | ❌ |
| 只有 `groups=[A]`，我不在 A | ❌ | ❌ | ❌ | ❌ |
| `user=本人` + `groups=[A]`，我在 A | ✅ 3（个人维度赢） | — | ✅ 3（群维度赢） | ❌ |
| `user=别人` + `groups=[A]`，我在 A | — | — | ✅ 3 | ❌ |

**关键区分**：可见性回答「这件事他本来就知不知道」。
「张三在 A 群说的事」对李四（A 群成员）是**可见**的（档位 2/3）——
他本来就在场。但**能不能被 AI 当众复述**是另一个问题，由第 5 节的
群聊隐私决议回答。把两者混在一处，要么该知道的不知道（AI 装傻），
要么不该说出口的说了（泄漏）。

**两个后端与召回后端都只调这一个函数。** 不各写一份 `if scope == Private` ——
两份判定迟早分叉，而分叉的那一侧就是泄漏。

### 一个需要说清的取舍：群聊里能看到自己的私聊记忆

按上表，在群里说话时，模型掌握着你的私房话（档位 2）。

这是刻意的：

- 同一个人，不是别人 → 不构成「张三被李四看到」那类事故。
- 有实用价值：你在私聊里说过「我对花生过敏」，群里有人劝你吃坚果时，
  这个信息有用。
- 它被降了一档（2 而不是 3），所以不会抢「当前这场」的话头。

**但 v2 补上了 v1 缺的那一半：可见 ≠ 可以说。**
v1 只做到「模型知道这件事」，然后指望提示词管住它的嘴 —— 那是
**没有保证的**。v2 在注入之前多了一道决议（第 5 节），
把「模型知道但不能说」这件事变成「模型根本不知道」。

这条行为被契约测试钉死（`owner_filter_hides_other_peoples_private`
与 `mixed_dimension_visibility`），既防止它被当成 bug 改掉，
也防止它在没意识到的时候被放宽。

反过来，如果 `OwnerFilter` 里**没有 user**（不知道谁在说话），
一条私聊记忆都不放出来 —— 那是纯粹的降低风险。

---

## 5. 群聊隐私决议（v2 新增，最关键）

### 问题

一条 `user=张三` 的私聊记忆（「张三对花生过敏，前天刚从医院回来」）
在 A 群被检索到。张三在群里问「中午吃啥」，模型答：

> 你前几天不是刚从医院回来吗，别吃花生了。

**这不违反可见性规则**（张三自己的记忆，张三自己在看）。
但它当着全群的面把张三的病史说了出来。**这是泄漏。**

### 方案：检索时过滤，不是注入后标记

```text
检索候选集
  ↓
对每条含「个人维度」且当前是群聊的候选：
  ├─ 规则判定（不问 LLM）
  └─ 规则判不了的 → 问 LLM
  ↓
只有通过的才进上下文
```

**硬要求：被 omit 的记忆，模型根本看不到。**
不是「看到了但被要求别说」—— 提示词约束不是硬保证，
模型可以违反它，而违反一次就是一次当众泄漏。

代码落点：`jarvis_brain::memory::privacy::filter_candidates{,_arc}`。
`Omit` 的记忆**不进 `kept`**，而 `kept` 是唯一被渲染的来源。

### 三种结果（不是二元）

```rust
pub enum RecallDecision {
    BringIn,    // 直接带入
    Omit,       // 不带入 —— 模型根本看不到
    Anonymize,  // 带入但脱敏：不含姓名，说成「有群友」
}
```

`Anonymize` 是必要的：很多情况不是「不能说」，而是「别指名道姓」。
二元开关会把它归到 Omit，于是 AI 在群里表现得像完全不认识这个人；
或者归到 BringIn，于是它复述「张三对花生过敏」—— 而群里可能就有
张三不想让知道的人。

### 规则优先（省 LLM 调用）

召回跑在**每轮对话的必经路径**上，而一次 LLM 往返是几百毫秒 + 一次
token 成本。所以能靠规则判的绝不问模型：

| 判据 | 结论 | 为什么不需要 LLM |
|---|---|---|
| 记忆含敏感词（病史/住址/联系方式/收入/身份证件/家庭关系） | `Omit` | 这类信息在任何群里都不该被复述，没有「看情况」 |
| 记忆的 `groups` 含当前群 | `BringIn` | 它就是在这个群说的，群里的人本来就知道 |
| `kind == Pref` 且群聊在讨论该偏好对象 | `BringIn` | 「他喜欢简洁回答」不是隐私 |
| 其余 | 问 LLM | 这才会出现「看情况」 |

**顺序就是优先级**：一条记忆可能同时命中「本群说过」与「含病史」，
后者必须赢。

「群聊在讨论该偏好对象」用 **2-gram 重合**判定（不去引分词器）。
代价是**假阳性**：一条「他喜欢简洁回答」在聊「回答」时也会被判定为
「在讨论」。这个方向是安全的 —— 后果是「多带了一条偏好进来」，
不是「泄漏了隐私」。

### 规则可配置

```rust
pub struct PrivacyRules {
    pub sensitive: Vec<SensitiveCategory>,   // {label, terms} —— 带类别名
    pub trust_own_group: bool,               // 默认 true
    pub trust_pref_when_discussed: bool,     // 默认 true
    pub max_content_chars_for_llm: usize,    // 默认 300
}
```

词表**必须**可配：一个技术群的敏感词是「工资 / 离职 / 面试」，
一个家长群的是「成绩 / 排名」。硬编码一份词表意味着所有部署都在用
别人家的判断，而那份判断只可能错在两个方向：该拦的没拦（泄漏），
或不该拦的拦了（AI 突然变哑）。

`SensitiveCategory` 带**类别名**（不只是扁平词表）：命中时日志里要能
写出「因为涉及『病史』」，否则运维看到「命中『糖尿病』」时不知道
是词表漏了还是规则太宽。

默认词表是**保守的种子**，六个类别：病史、住址、联系方式、收入、
身份证件、家庭关系。

### LLM 调用点

记忆层（`jarvis-core`）**不能**依赖 LLM 客户端 —— 那会破坏分层
（core 是纯数据层，拉 `reqwest` 进来会让「只读一个 SQLite 库」
变成「必须能连外网」）。所以决议在 `jarvis-brain`：

```rust
#[async_trait]
pub trait PrivacyDecider: Send + Sync {
    async fn decide(&self, ctx: &DecideContext) -> RecallDecision;
    fn fail_mode(&self) -> FailMode { FailMode::Open }
    async fn decide_or_fail(&self, ctx: &DecideContext) -> RecallDecision { self.decide(ctx).await }
}
```

`DecideContext` 含：群聊上下文摘要、候选记忆、当前群、当前说话人、
记忆的归属者。

两个实现：

| 实现 | 行为 | 何时用 |
|---|---|---|
| `RuleBasedDecider` | 只走规则，判不了按 `fail_mode` | **默认**。没有 LLM 判定的部署 |
| `LlmPrivacyDecider` | 规则优先，判不了问 LLM，解析失败按 `fail_mode` | 需要「看情况」判定的部署 |

`LlmPrivacyDecider` 通过 `DecisionChat` 抽象拿模型回答（不是直接吃
`LlmClient`）—— 因为测试要验「超时怎么办」「返回乱码怎么办」，
而那用一个闭包就能覆盖；依赖具象客户端会逼每个测试起一个假 HTTP 服务。

真实实现 `LlmDecisionChat` 用 `LlmClient::chat`。

**解析**（`parse_decision`）按「包含」而不是「相等」：
模型会输出 `` `omit` ``、`omit.`、`**omit**`、`答案：omit`，
要求精确相等会让这些全部落到「解析失败」→ 触发 fail_mode ——
而 fail-open 下那就是一次**静默的泄漏**。

### fail-open + 用户可设置

决议失败（LLM 超时 / 格式错 / 不可用）时：

- 默认 **fail-open**（`BringIn`）；
- 但**每个用户可自己设** `closed`（`FailMode::Closed` → `Omit`）。

映射写在一处（`FailMode::on_failure`）：三个地方各写一次
`if closed { omit } else { bring }`，迟早在某处写反 ——
而写反的那一处就是泄漏。

**为什么默认是 open**：

1. 决议失败是**基础设施问题**（超时、返回乱码），不是隐私事件 ——
   把基础设施问题当成隐私事件处理，会让 AI 因为一次网络抖动突然失忆，
   而用户完全不知道为什么。
2. 「什么都不说」的代价是**不可解释的失忆**；想更严的人可以自己改
   `closed`，那是**显式选择**，不是默认。

### 用户级配置表

```sql
CREATE TABLE IF NOT EXISTS user_settings (
    user_internal    TEXT PRIMARY KEY,
    -- 'open' = 决议失败时带入（默认）；'closed' = 失败时不带
    recall_fail_mode TEXT NOT NULL DEFAULT 'open',
    updated_at       INTEGER NOT NULL
);
```

读写 API：`get_recall_fail_mode(user) -> FailMode` /
`set_recall_fail_mode(user, mode)`（`jarvis_core::store::settings`）。

**`user_internal` 是内部 id（`usr_xxx`），不是 raw id。** 调用方负责先
`resolve()`。理由与记忆归属完全一致：raw id 会随换绑/换平台漂移，
把它当主键等于让「甲的隐私设置在乙换号后变成乙的」。

三个设计点：

1. **`get` 没设置过时返回默认值而不是 `Option`** —— 调用方要的是
   「该怎么做」，不是「设置过没有」。返回 `Option` 会让每个调用点写
   `unwrap_or(default())`，而有几个调用点就有几处「忘了 unwrap」的机会。
   要区分用 `get_recall_fail_mode_raw`。
2. **库里的值坏了降级成默认，不报错** —— 一次「设置读不出来」不该让
   整轮对话失败。
3. **不加 `identities` 外键** —— 设置要能在「身份还没建」时写得进去
   （导入旧配置），而悬空的设置行无害（没有查询会读它）。

### panic 隔离

决议器可能是插件代码，跑在每轮必经路径上。一个 panic 会让用户
「说任何话都回不出来」。生产路径用 `filter_candidates_arc`
（走 `plugin::guard::guard_async`），崩了按 `fail_mode` 处理 ——
与「决议失败」同一条路。`filter_candidates`（`&dyn` 版）没有隔离，
仅供不需要它的场合。

---

## 6. 排序：四级键

```text
① match_score 降序   ← 相关性优先（原有逻辑，一字未改）
② tier 降序          ← 新增：归属档位（仅 query.owner 有值时生效）
③ created_at 降序    ← 原有
④ id 升序            ← 原有（稳定 tiebreak）
```

### 档位表

| 场景 | 层级 | 档位 |
|---|---|---|
| 私聊 | 本人私聊记忆 | **3** |
| 群聊 | 本群记忆 | **3** |
| 群聊 | 本人私聊记忆 | **2** |
| 私聊 | 参与过的其他群记忆 | **2** |
| 任意 | 全局记忆 | **1** |

### 为什么 tier 排在得分**之后**

打分 `match_score` 是整数（命中词在正文 ×2 + 标题 ×1）。
如果拿浮点权重去乘它，会出现「1 词命中的私聊记忆（2 × 1.2 = 2.4）
压过 3 词命中的全局记忆（6 × 0.8 = 4.8）」这类结果 —— 但更糟的是
它**不可预测**：两个浮点的相对大小取决于具体得分，调参时你无法
用一句话说清规则。

反过来说，如果身份权重压过相关性：用户问 A，系统拿一条只是碰巧含 A
的私房话去回答，而真正讲 A 的人设记忆被挤到后面。

> **相关性是「这条说的是不是这件事」，身份是「这是谁说的」。**
> 前者错了整段回答就跑偏，后者错了只是排序不够贴心。

### 为什么是整数而不是浮点

整数没有比较边界问题，测试里能直接断言 `tier == 3`。
`OwnerTier::rank()` 返回 `u8`，排序直接用它，不做任何换算。

### 为什么全局给 1 而不是 0

给它 0 的话，同分同档时它会被**更老的**记忆靠 `created_at` 挤掉 ——
而全局记忆（人设、偏好）恰恰是最不该被时间淘汰的。给 1 保证它
永远在候选里，只是排在「当前场景」之后。

### 为什么「私聊的本人」与「群聊的本群」同档 3

它们都是**当前这一场**的直接相关记忆。不该让「我在别处说过」
压过「当前这一场」。

---

## 7. 「用户参与过哪些群」怎么解

### 问题

私聊场景要放宽到「他参与过的群的记忆」。这个关系**不在记忆里，
也不在身份层** —— 它是消息历史的派生事实。

### 曾经考虑的三个方案

| 方案 | 做法 | 问题 |
|---|---|---|
| **A** | 建 `user_groups` 参与表 | 要维护（每轮群聊一次 upsert） |
| B | 检索时反查 `SELECT DISTINCT owner_group FROM memories WHERE owner_user = ?` | **全表扫描 + 去重**，每条记忆都可能被读到一遍，而它本来只需返回 8 条 |
| C | `OwnerFilter` 加 `groups: Vec<String>`，由调用方填 | 列表可能不全（但方向是安全的） |

### 采用的方案：A + C

```sql
CREATE TABLE user_groups (
    user_internal  TEXT NOT NULL,
    group_internal TEXT NOT NULL,
    last_seen_at   INTEGER NOT NULL,
    PRIMARY KEY (user_internal, group_internal)
);
CREATE INDEX idx_user_groups_user ON user_groups(user_internal);
```

- **写**：每轮群聊一次 `note_participation(user, group)`，主键 upsert，
  幂等。代价可忽略。
- **读**：`groups_of_user(user)` 是一次索引查找，O(参与群数)，
  与记忆总量无关。调用方把结果填进 `OwnerFilter::groups`。

### 已知代价（如实说）

1. **列表可能不全。** 如果 `user_groups` 还没记到某个群（用户第一次
   在别的设备上发言、或者数据是从旧库迁移过来而没有参与关系），
   那个群的记忆在私聊里看不见。
   **方向是安全的**：空列表的后果是「少看到几条群记忆」，
   不是「看到不该看的」。
2. **`rank_memories` 仍然是 O(n) 全表扫描。** 加了 `owner` 之后，
   候选集还要过一遍 `tier_of`。万级库可接受（与原有 `search` 的代价同级），
   但更大的库应当由 `capabilities().full_text_search == true` 的后端
   换成倒排索引 + SQL 侧的 `WHERE owner_scope = ...`。
3. **参与关系没有过期机制。** 用户退群后 `user_groups` 那一行还在，
   于是他在私聊里仍能看到那个群的旧记忆。这**通常是对的**（他确实参与过），
   但如果业务上要求「退群即失忆」，得加一个 `left_at` 列并在这里过滤。
4. **迁移老库时 `user_groups` 是空的。** 老记忆全是 global，不依赖它；
   但老用户的「参与过哪些群」无从恢复 —— 只能从今往后积累。

---

## 8. 来源标注（`origin`）

```rust
pub struct MemoryOrigin {
    pub platform: Option<String>,    // "qq" / "telegram" / …
    pub group_name: Option<String>,  // 群/会话的**展示名**（"A群"），不是 id
}
```

### 只存展示名，不存 id

模型需要的是「你在 A 群提过」，不是「你在群 789 里说过」——
一串数字对模型没有信息量，反而会被它原样复述给用户。

更实际的考虑：**id 会进提示词，而提示词会进日志与第三方 API。**
把群号写进去，等于让「脱敏」这件事从设计上就不可能做到。

要追溯「哪条消息来自哪个群」，用 `memories.source` 与 `identities`
对照表 —— 那是运维路径，不是提示词路径。

### 注入位置

`Recaller::render` 在该条**尾部**追加一行：

```
1. [event] A群讨论过部署方案（相关度 0.82）
   （这条来自：QQ 群「A群」）
```

三个选择：

- **尾部而不是头部**：头部是正文。把来源塞在最前面会让每条记忆都以
  「（来自…）」开头，8 条下来提示词里全是重复前缀，挤掉真正的内容。
- **独立一行而不是行内**：行内会让长正文把来源挤到视觉末尾，
  或者在 `max_content_chars` 截断时连来源一起截掉。
- **没有 origin 就整行不出现**：老数据渲染出的字节与改造前**完全相同**。

渲染规则本身在 `MemoryOrigin::render_hint`（core 侧），
`core_adapter::origin_display` 只负责剥掉全角括号外壳。
**不重写一份** —— 两处各写一份，迟早会在「微信」写成「wechat」
这种细节上分叉，而那种分叉没有任何测试会抓。

---

## 9. 四态生命周期

### 四态

```text
           相对频率 < 5% 且 30 天未用          相对频率 < 1% 且 90 天未用
  Active ────────────────────────────► Silent ────────────────────────► Disabled
     ▲                                    │                                │
     └──── 用户又用了它（touch）──────────┘                                │
                                                                          │
                     allow_delete=true 且 Disabled 满 120 天              ▼
                                                                     物理删除
```

```rust
pub enum MemoryState {
    Active,    // 活跃。正常参与检索。
    Silent,    // 原文静默：还在库里，检索默认跳过。
    Disabled,  // 彻底禁用：不检索、不简化、不合并。
}
```

**删除不用状态表达** —— 它是物理删除，库里不留 `Deleted` 变体。
一个能表达「已删除」的枚举，迟早会有一条查询忘了排除它。

### 为什么是四态而不是「启用 / 停用」两态

两态下只有两个动作：留着、删掉。现实里三个诉求各不相同：

- **「最近老是想不起它，但别删」** → `Silent`：换个说法它可能又有用。
  与 `Disabled` 的区别是**它还在参与简化/合并的候选**。
- **「彻底别用了」** → `Disabled`：不检索、不简化、不合并。
  只剩「还能被管理员看见 / 被导出」这一个用途。
- **「删了」** → 物理删除，**不是状态**。

`participates_in_recall` 只有 `Active` 返回 true；
`participates_in_maintenance` 是 `Active | Silent`。

### 阈值（默认值，可配）

| 转换 | 条件 |
|---|---|
| `Active → Silent` | 相对频率 < **5%** 且 **30** 天未被召回 |
| `Silent → Disabled` | 相对频率 < **1%** 且 **90** 天未被召回 |
| `Disabled → 删除` | `allow_delete = true` 且 Disabled 满 **120** 天 |

```rust
pub struct LifecycleConfig {
    pub silent_freq_pct: f32,       // 5.0
    pub silent_idle_days: u32,      // 30
    pub disabled_freq_pct: f32,     // 1.0
    pub disabled_idle_days: u32,    // 90
    pub allow_delete: bool,         // false  ← 默认关闭
    pub delete_after_days: u32,     // 120
    pub min_sessions: usize,        // 20     ← 最小样本量
    pub batch_size: usize,          // 200
}
```

判定是**纯函数** `plan_for(&LifecycleFacts, &LifecycleConfig, now_ms) -> LifecyclePlan`，
`1. 频` / `2. 时间` / `3. 样本量` 三个条件全部满足才降级。
边界语义是严格的 `<` 与 `>=`：恰好 5% **不**降级，恰好 30 天**要**降级。

### 相对频率按**会话**算，不按轮数

```text
频率 = (召回这条记忆的不同会话数) / (与该 owner 相关的总会话数)
```

**分母不能是「总轮数」**：`Session.max_turns` 会裁掉旧轮次，于是分母
随时间**缩水**，而分子（会话数）只会增长 —— 一条老记忆的频率会
**自己往上飘**，它永远不被降级。

分子也不按轮数：同一场对话里被召回 50 次说明「这个话题聊了很久」，
不是「这条记忆很重要」。按会话去重才表达「它在这几场对话里都有用」。

落点：`recall_log` 表，主键 `(memory_id, session_id)` —— 同一会话
召回一百次只算一次（幂等，这是按会话统计的必要条件）。

```sql
CREATE TABLE IF NOT EXISTS recall_log (
    memory_id  TEXT NOT NULL,
    session_id TEXT NOT NULL,
    owner_user TEXT,
    at_ms      INTEGER NOT NULL,
    PRIMARY KEY (memory_id, session_id)
);
```

`owner_user` 冗余存一份：算分母要按 owner 分组，join `memories` 太贵。

### 最小样本量

```rust
min_sessions: 20
```

只有 3 个会话的 owner 上算出的「频率 33%」是噪声：一次误召回就能
让它翻倍。低于 20 个会话时**一律不降级** —— 宁可留着，也不要因为
样本不够而误杀。

样本不足的记忆在 `LifecycleOutcome::skipped_thin_sample` 里**单独计数**，
不混进 `Keep`：混进去会让运维以为「这个库很健康」，而实际是
「这个库太新，生命周期还没法工作」。

### 删除的默认行为：`allow_delete = false`

真删不可逆，而 SQLite 存文本很便宜。一条被误判成「死了」的记忆，
用户下次提起时 AI 的失忆是**不可解释的**（用户不知道这是因为
120 天没人提它）。所以默认只降到 `Disabled` 就停住，清理由人决定。

**即使 `allow_delete = true`，也只删 `Summary` / `Kernel`，
`Full` 原文永不真删。**

这条硬约束的落点有两处，两处都必须守住：

1. `LifecycleConfig::allows_physical_delete` —— 检查
   `resolution_of(memory) != Resolution::Full`。
2. `plan_for` 的 `Disabled` 分支 —— `if facts.resolution.is_original() { return Keep }`。

`resolution_of` 现在**恒返回 `Full`**（`Memory` 上还没有记录分辨率的地方），
所以现实中一条都删不掉。这不是「还没做完」，而是**刻意把保守的那一侧
写死**：一条写错的删除不可逆，一条没删的过期记忆只占几百字节。

### `last_used_at` 与 `last_hit_at` 的区别

- `last_hit_at`（`touch_many`）：模型**真的看到了**它。
- `last_used_at`（`mark_used_many`）：它**进了候选集**。

被隐私决议 `omit` 掉的记忆模型没看到（不该算命中），但它确实被
检索用到了 —— 生命周期不该因此判它「没人要」。所以两列分开。

新记忆的 `last_used_at` 是 **0**（从未用过），不是 `now`：
写成 `now` 会让一条刚写入就没人读的记忆白等 30 天才显老。

### 空闲检测：用真实负载信号，不用「深夜时间」

```text
空闲 = active_turns == 0
      AND 最近 N 分钟无新请求（滑动窗口，默认 5 分钟）
      AND（可选）适配器空闲时长 > 阈值（默认 10 分钟）
```

「凌晨 3 点跑」看起来自然，但深夜也可能有人在用 —— 那是**假设**
而不是观测。三个条件都是可观测的，且都偏向「不动」：
cron 晚一小时跑没关系，忙碌时跑会占写锁、拖慢对话。

`adapter_idle_ms` 是 `Option`：提供了就必须满足，不提供就跳过这条判据。
反过来（没提供就当不空闲）会让所有未接入该信号的部署永不 sweep。

`last_request_at == 0`（刚启动，从未有请求）**算空闲** ——
那正是最适合跑维护的时刻。

### 简化（LLM 压缩）走 trait

```
Full → Summary → Kernel
```

记忆层不依赖 LLM，所以：

```rust
// jarvis-core::store::life
#[async_trait]
pub trait MemorySimplifier: Send + Sync {
    async fn simplify(&self, memory: &Memory, target: Resolution) -> Result<String>;
}
```

默认实现 `NoopSimplifier` 返回原文 —— 「这个部署不做简化」是正常状态，
让调用方每轮处理一个「已知不会成功」的错误是不必要的。

**原文留在 `superseded_by` 链里，不删。** 简化产出的是**新的一条记忆**，
原文被 `mark_superseded` 指向它。这是「`Full` 永不真删」的另一半：
连简化都不销毁它。

---

## 10. 向后兼容怎么保证

| 要求 | 保证方式 | 测试 |
|---|---|---|
| `SearchQuery::new("x")` → `owner: None` 结果与改造前相同 | 排序第 ② 级在 `owner == None` 时两边都是 0，恒等 | `owner_none_is_byte_identical_to_legacy` |
| `Memory::new(c, k)` → `owner: None`、`state: Active` 写入行为相同 | upsert 的新参数在 `None`/默认值时绑定 `NULL`/`'[]'`/`'active'` | 同上 + 全部原契约测试 |
| `remember` 工具不传 owner → 记成 global | `write_owner: None` 时**一个字段都不动** | `remember_*` 系列原测试 |
| 老库能打开且数据完好 | `user_version` 迁移 + `has_column` 幂等 | `migrates_legacy_db_*` / `migrates_v1_to_v2_*` / `v0_db_runs_both_migration_steps` |
| 迁移后**检索行为**不变 | 同一批查询在「v1 迁上来的数据」与「新 API 写的等价数据」上对比 | `v1_migration_preserves_visibility_behavior` |
| 无 origin 时渲染字节相同 | 少一个 `if` 分支就少一行 | `render_without_origin_is_byte_identical_to_legacy` |
| 非 Active 默认不进结果 | `rank_memories` 的 `include_inactive` 分支；老数据全是 `Active`，该分支恒不触发 | `lifecycle_state_filters_recall` |

`owner_none_is_byte_identical_to_legacy` 与
`v1_migration_preserves_visibility_behavior` 是最重要的两条：
它们不比对代码，比对**结果** —— 七组不同形态的查询（过滤、软删除、
空关键词、翻页、类型过滤、各归属分支、含非活跃）各断言一次
**精确的 id 序列**。

---

## 11. 改动检查清单

改 `memories` 表结构时：

1. 加到 `SCHEMA` 的 `CREATE TABLE`（新库）
2. 加一条 `Migration` 函数（老库），**不动**已有步骤
3. `MIGRATIONS` 里 push，`SCHEMA_VERSION` +1
4. `COLUMNS` 常量 + `row_to_memory` 的索引号 ← **最容易忘，且不会报错**
5. `upsert` 的 INSERT 列、VALUES 占位符、`ON CONFLICT DO UPDATE SET`
6. 内存后端（`in_memory.rs`）的对应字段与归一化
7. 归一路径（`normalize_owner` / `cleaned`）如果新增维度，两处都要改

第 4 步的风险：列序漂移会让 `row_to_memory` 静默取错字段，
而类型相同（都是 TEXT）时 SQL 不会报错。

改可见性判定时：

1. **只改** `OwnerFilter::tier_of`，别在别处加第二个判定
2. 跑 `memory_contract` —— 两个后端共用同一套断言
3. 隐私边界测试（`owner_filter_hides_other_peoples_private`）与
   混合维度测试（`mixed_dimension_visibility`）必须仍然绿

改隐私决议时：

1. 规则表改动要在 `PrivacyRules`，别散到调用点
2. 「被 omit 的不在上下文里」由 `omitted_memory_is_not_in_context` 钉住，
   它必须仍然绿
3. 动 fail_mode 语义时同步改 `FailMode::on_failure` —— 那是唯一映射点

---

## 12. 已知代价（如实说）

### LLM 决议的延迟与成本

`LlmPrivacyDecider` 在**规则判不了的每一条候选**上打一次 LLM 往返：

- **延迟**：一次几百毫秒。而召回跑在每轮对话的必经路径上 ——
  3 条判不了就是 1 秒以上。所以默认实现是 `RuleBasedDecider`
  （零 LLM 调用），要用 LLM 必须显式装配。
- **成本**：每次判定约 `300 字记忆 + 群聊摘要`。判定请求本身也走
  重试逻辑（`LlmClient` 的 `max_retries`），失败重试会放大成本。
- **并发**：当前是**串行**判定（`filter_candidates*` 是 `for` 循环）。
  10 条候选 × 300ms = 3 秒。要并发得等 `filter_candidates_arc`
  改成 `join_all`，而那会让「哪条被 omit」的日志顺序变得不确定。

**缓解**：`max_content_chars_for_llm`（默认 300）限制单次请求体积；
规则优先把大部分候选挡在 LLM 之前。

### 规则表的维护

敏感词表是**静态字符串匹配**，没有语义：

- 「我家人生病了」会被判成病史（对）。
- 「他今天生病请假了」在技术群里也会被判成病史（过度保守 ——
  代价是 AI 少说一句，不是泄漏）。
- 「H2O」不会命中「血糖」，但「血压高了一点」会命中「高血压」的
  子串判定 —— 这类**假阳性**只能靠词表调整，不能靠算法。

每个部署都要各自维护词表。没有「一份通用词表」：
一个技术群与一个家长群的敏感词几乎不重叠。

### 相对频率的冷启动

`min_sessions = 20` 意味着新部署**头 20 个会话里生命周期完全不工作**。
这是刻意的（样本不足时降级会误杀），但它也意味着「刚上线时记忆库
会一直涨」。运维需要知道这一点，否则会以为 sweep 没跑。

### `recall_log` 的增长

增长速度是「每次召回 × 命中条数」。`prune_recall_log(before_ms)`
清旧行，但**谁调它、多久调一次**是部署的事 —— 没人调的话它会长到
比记忆表大一个量级。生命周期只需要最近 90 天的数据。


# 记忆归属（Owner）、混合维度、群聊隐私决议、四态生命周期与压缩链

这份文档解释记忆库的**归属模型**：谁写的记忆归谁、检索时谁能看到什么、
**在群里能不能说出口**，记忆怎么老去，以及**怎么被压缩到只剩一句话、
什么时候才真的可以删**。
改动 `crates/jarvis-core/src/store/{identity,memory,backend,settings,life}.rs`、
`crates/jarvis-brain/src/memory/{privacy,compress}.rs`
或 `crates/jarvis/src/compress_cron.rs` 之前请先读完。

---

## 0. 这一版改了什么

### v1 → v2

| 维度 | v1 | v2 |
|---|---|---|
| 归属 | `{user, group, scope}`，私聊/群**二选一** | `{user, groups}`，**混合维度**，可同时有 |
| 可见性 | `match owner.scope` | 由「有哪个维度」推导，两维各算一档取 max |
| 群聊隐私 | 只靠可见性（自己的私聊记忆在群里可见=可说） | 可见性 **+ 群聊隐私决议**（三态：带入/脱敏/不带） |
| 生命周期 | 无（全部永远 Active） | 四态 `Active/Silent/Disabled/已删除`，cron 驱动 |
| 用户级设置 | 无 | `user_settings`（`recall_fail_mode`） |

### v2 → v3（本次）

| 维度 | v2 | v3 |
|---|---|---|
| 文本分辨率 | 不存在（所有记忆都是「原文」，但**没有字段记录这件事**） | `memories.resolution`：`full` / `summary` / `kernel` |
| 物理删除 | **永不发生**（`resolution_of` 恒返回 `Full`，把所有记录都拦住了） | 只有 `summary` / `kernel` 可以被删（`Disabled` 满 120 天） |
| 原文保护 | 靠「一条都不删」实现 | 靠 `memory_originals` 表：原文正文逐字归档，**永不被覆盖** |
| 库的增长 | 只增不减 | 空闲时压缩 + 合并，**行数与字节都下降** |

**`OwnerScope` 已废弃**，只剩两个用途：迁移时读 v1 的 `owner_scope` 列
（`OwnerScope::to_owner`），以及 `row_to_memory` 在 `owner_groups` 为空时
的降级兜底。生产代码不该再出现 `match scope`。

**`Resolution` 搬到了 `model::memory`**。上一轮它住在 `store::life`，
因为「原文不能被标成 Summary 然后删掉」这条规则要求 `Memory` 上没有
可伪造的分辨率字段。现在 `resolution` 是真的一列，于是它必须和
`kind` / `state` 一样待在模型层 —— 否则「从库里读出来的」与
「life 里算出来的」会分叉。`store::life::Resolution` 保留为**路径别名**
（同一个类型，不是新类型），所以旧代码一行都不用改。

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

---

## 9.5 压缩链：`Resolution` 三档、LLM 压缩、合并与删除分级

> 这一节是 v3 新增的。它接着第 9 节的「四态生命周期」往下讲：
> 四态把记忆降到 `Disabled`，但**物理删除从来没发生过** ——
> 因为 `resolution_of` 恒返回 `Full`，而「原文永不真删」把所有记录
> 都拦住了。压缩链补上了最后那一块。

### 三档的语义与转换条件

| 档位 | 是什么 | 转过去的条件 | 能不能真删 |
|---|---|---|---|
| `Full`（原文） | 逐字保留 | 默认（所有新记忆、所有老数据） | **永不** |
| `Summary`（摘要） | LLM 压出来，保留「谁、什么、关键约束」 | `Full` 且空闲 ≥ 60 天 | 可以（`Disabled` + `allow_delete` + 满 120 天） |
| `Kernel`（内核） | 一句话甚至几个关键词 | `Summary` 且空闲 ≥ 120 天 | 可以（同上） |

```text
                   空闲 60 天                 空闲 120 天
   Full ──────────────────────► Summary ──────────────────────► Kernel
     │                             │                              │
     └──── 永不真删 ───────────────┴──── 满 120 天 + allow_delete ─┴──► 物理删除
```

「空闲」的口径与生命周期**同一份**（`last_used_at` 为 0 时用
`created_at`）。两处口径不同会让「生命周期说它 61 天没用了、
压缩器说它 0 天」这种矛盾出现，而那两个判断都写在同一张表的同一行上。

**不压的五种情况**（`compression_plan_for`）：

| 情况 | 为什么不压 |
|---|---|
| `state == Disabled` | 用户明确说别动了，压它是白烧 token |
| `resolution == Kernel` | 已经到底了 |
| `superseded_by` 非空 | 它是历史记录，压它会产生「历史的历史」 |
| `content` < 30 字（`Full` 档） | 没有叙述可压，「不吃香菜」→「香菜：不吃」是纯亏一次往返 |
| `content` < 8 字（`Summary` 档） | 摘要本来就短，再压没收益 |

**两档的长度门槛不同**，这一条是被测试抓出来的：一开始两档都用 30 字，
结果「16 字的摘要」永远进不了 `Kernel` 档，而**那正是这一档最典型的
输入形态**（压过一次之后剩下十来字）。

### 压缩提示词：保什么、丢什么

`crates/jarvis-brain/src/memory/compress.rs` 里有三条提示词
（`SUMMARY_SYSTEM_PROMPT` / `KERNEL_SYSTEM_PROMPT` / `MERGE_SYSTEM_PROMPT`）。

**`Full → Summary` 保「谁、什么、关键约束」**：

```text
原文：我之前跟你说过我对花生过敏，小学三年级的时候在学校食堂吃过一次
      花生酱三明治，结果全身起疹子差点送医院，从那以后就再也不敢碰了
摘要：对花生严重过敏（曾因误食险些送医）
```

丢掉的：时间场景（小学三年级 / 学校食堂）、情绪（再也不敢碰了，
它隐含在「严重」里）、重复表述。
保住的：过敏原（花生）、程度（严重）、后果（险些送医）。

**`Summary → Kernel` 只剩核心事实**：

```text
内核：花生过敏（严重）
```

连「曾因误食险些送医」都丢了 —— 这一档的用途是「让模型知道这个事实
存在」，不是「让它复述细节」。

**四类绝对不能丢的信息**（提示词里写成硬约束，不是「尽量」）：

| 类别 | 例子 | 丢了会怎样 |
|---|---|---|
| 否定词 | 不、没、别、无、未、禁 | **语义反转**：「不吃辣」→「吃辣」 |
| 程度词 | 严重、轻微、偶尔、经常、绝不 | 风险被低估：「严重过敏」→「过敏」 |
| 数字 | 0.5mg、3 次、2024 年、X570 | 剂量/日期/次数全部失真 |
| 专有名词 | 花生、青霉素、张三、5600X | 事实主语消失，摘要变成废话 |

提示词还把「只输出摘要本身，不要前言」写死 —— 模型加一句
「好的，这是压缩结果：」会让压缩率不达标，白浪费一次往返。

### 「关键信息没丢」怎么验证

**两层闸，一层是提示词，一层是纯函数。**

纯函数是 `store::life::key_tokens(text) -> KeyTokens`：从原文里按四类
提取 token，压缩结果必须**全部包含**它们（子串匹配）。

```rust
let tokens = key_tokens("我对花生过敏，从来不吃花生酱");
tokens.negations    // ["不", "不"]（去重后 ["不"]）
tokens.numbers      // []
tokens.proper_nouns // ["花生酱"]（后缀法抓到的三元词）

tokens.missing_from("对花生过敏，可以吃花生酱");
// → MissingTokens { negations: ["不"], .. }  ← is_fatal() == true
```

`MissingTokens::is_fatal()` 只对**否定词**与**数字**返回 true：
这两类让摘要与原文**说反话**或**剂量失真**。程度词与专有名词的丢失是
信息衰减，同样算「缺」，但分级不同。

**一个真实例子**（`llm_output_that_drops_negation_is_rejected_by_core_checks`）：

```text
原文：我对花生过敏，从来不吃花生酱，也不敢碰花生油
模型吐出：对花生过敏，可以吃花生酱        ← 看起来很像摘要
core 判：Skipped { reason: "关键信息丢失：否定词[\"不\"]" }
记忆状态：保持 Full，一个字节都没动
```

这条测试是**整个特性最重要的一条**：它证明「模型返回了一段读起来
合理但语义反转的文本」时，系统不会把它当事实存进去。

**已知缺口（如实说）**：`key_tokens` 是**词表 + 字符类**的纯函数，
不是 NER。它抓不到：

- 「花生」这种不含后缀的食物名（`素酶醇胺酸碱林芬唑` 都不匹配）；
- 语义改写（「花生」→「坚果」）；
- 「布洛芬」这类不在后缀表里的药名（`芬` 在表里，所以这个其实抓得到）。

这些只能靠**提示词**守住，而提示词不是硬保证。所以默认实现
（`RuleBasedDecider` 那个位置的角色）是 `NoopSimplifier` ——
**没有 LLM 就不压缩**，而不是用一个猜的压缩器。

### 原文保留策略：选了「原地压缩 + 归档表」，为什么

规格给了两条路，这里选 **(B)**：

| | (A) 新记录 + `superseded_by` 链 | (B) 原地改 + `memory_originals` 归档 ← **选这个** |
|---|---|---|
| 原文记录 | 留在 `memories` 里，`state = Disabled` | 正文搬进 `memory_originals` |
| 记忆 id | **变**（新记录的 id） | **不变** |
| 行数 | 每条记忆的每个版本都占一行 | 一行 |
| `doc_id` | 每次压缩要重嵌 + 改写 | 只需重嵌（id 不变） |
| `recall_log` | 历史行指向已 Disabled 的旧记录，统计要跨链求和 | 连续 |

**三条理由**：

1. **`memory_id` 的稳定性比「记录条的完整性」更重要**。
   `Memory.doc_id`（向量库 id）、`recall_log.memory_id`、
   `memory_originals.memory_id`、以及人格侧的 `evidence` 都指向
   **记忆 id**。走 (A) 的话每次压缩都要重写 `doc_id`（= 一次 embedding
   调用），且历史 `recall_log` 行的 `memory_id` 会指向一条已停用的记录
   —— 「这条记忆被召回了几次」从此要跨链求和才算得出来。

2. **「一条原文 + 它的一串摘要」在 (A) 里长得像一堆独立记忆**。
   `search` 是 O(n) 全表扫，而 (A) 让每个版本都成为一个扫描对象 ——
   压缩本该**减少**库的体积，结果行数翻了倍（只是被 `state=Disabled`
   过滤掉）。`memory_originals` 不参与检索路径（没有 content 索引），
   所以它对召回零影响。

3. **`superseded_by` 的语义会被污染**。它现在的意思是「这条结论被那条
   更新的结论取代了」（知识演化：旧结论错了 / 过时了）。拿它表达
   「这是同一条记忆的压缩版本」会让「这条记忆是否已被取代」这个判断
   在检索侧产生歧义 —— 而那条判断决定它**要不要进候选集**。

**代价（如实说）**：(B) 丢掉了「同一条记忆的历史版本并存」。
两次压缩之后，`memory_originals` 里仍然是**最初那份原文**
（`ON CONFLICT DO NOTHING` 保证不被覆盖），但「中间那代 `Summary` 的
文本」永久丢失。这个取舍可接受：中间代的价值在于「它能被读」，
而它被读的时刻正是被压缩的时刻。

**`memory_originals` 的三个性质**：

- **幂等**：`memory_id` 是主键，`ON CONFLICT DO NOTHING`；
- **永不覆盖**：同一条原文被压两次（`Full→Summary→Kernel`）时，
  档案里仍然是第一份；
- **只在压缩成功后写**：压缩失败时**不归档**（一张没有对应压缩记录的
  档案行是纯垃圾，且会让「这条记忆压过没有」变得不可判定）。

### 合并规则

**同 owner 有 ≥ 3 条 `Kernel` 时合并成一条。**

```text
Kernel：花生过敏（严重）
Kernel：不吃香菜
Kernel：喜欢甜食
        ↓
Kernel：饮食：花生严重过敏；不吃香菜；喜欢甜食
```

**为什么按 owner 分组，不是按内容相似度**：合并的前提是「这些记忆在讲
同一个人的事」。把张三的「花生过敏」与李四的「不吃香菜」合进一条会让
归属变得无法表达 —— 而归属是**权限**。权限不能靠「内容里提到了谁」推导。

**分组的键是完整的 `MemoryOwner`**（含 `groups` 列表），不是只比 `user`：
「张三私聊」与「张三在 A 群」的可见范围不同，合并会让范围悄悄改变。
这条由 `group_by_owner_treats_different_group_sets_as_different` 钉住。

**合并也走 LLM**（`MemorySimplifier::merge`），但**标准比压缩更严**：

| | 压缩 | 合并 |
|---|---|---|
| 目的 | **丢**信息（保留关键） | **组织**信息（一条都不丢） |
| 校验 | 比例 ≤ 80% + token 检查 | 每条 Kernel 的 token **全部**要在新文本里 |
| 长度上限 | 原文的 80% | 各条之和 + 每条 2 字（分隔符与前缀的预算） |

**合并后旧记录被删**（不是 `Disabled`）—— 这是全库**唯一**一个不等
120 天就物理删除的地方。理由：合并结果**逐字包含**了每一条的关键信息
（已经校验过），留下的那几条是纯重复。这条路径**不碰 `Full`**
（`should_merge` 要求全部是 `Kernel`），所以「原文永不真删」不受影响。

一次合并只取前 `merge_threshold`（3）条 —— 一次吞 20 条会让结果变成
一锅粥，而「每条事实都在」的校验几乎必然失败。

### 调度：独立定时器，不是 cron job

规格给了两条路，这里选**独立定时器**（`crates/jarvis/src/compress_cron.rs`）。

**三条理由**：

1. **cron 的调度单位是「日历」，「空闲」不是日历事件**。
   `cron::Schedule` 的全部能力是「每天 9 点 / 每 30 分钟 / 每周一」。
   而压缩要的条件是「**现在没人在用**」—— 与几点钟无关。把空闲检测
   塞进 cron 的 `prompt` 里意味着：任务「跑了」但什么都没做（统计失真）、
   空闲窗口落在两次 tick 之间被浪费、每轮都打日志。

2. **cron job 的执行语义是「把 prompt 交给决策部」**。一个内置 cron job
   会走 `handle_turn` —— 一次 LLM 对话（模型可能决定「不需要压缩」）、
   一个独立会话（会写 `recall_log`）、一次完整编排（人格/工具表/召回）。
   而压缩要的只是「调 N 次 `simplify`」。

3. **cron job 是用户可见、可编辑的**。用户能在 `/v1/cron` 里删掉任何任务。
   删掉「记忆压缩」不会报错，只会让库慢慢涨 —— 那是**静默失效**。
   独立定时器由 `[memory.compress] enabled` 控制，删不掉。

**空闲检测（三个可观测信号，与 `IdleGate` 同一套）**：

```text
空闲 = active_turns == 0
      AND 最近 N 分钟无新请求（默认 5 分钟）
      AND（可选）适配器空闲时长 > 阈值（默认 10 分钟）
```

「凌晨 3 点跑」看起来自然，但深夜也可能有人在用 —— 那是**假设**而不是
**观测**。三个条件都偏向「不动」：误判的代价只是压缩晚一小时跑。

信号由入口写（`run_turn` 开始时与结束时各一次）。**结束时也要写**：
一轮可能跑几分钟，只在开始时写会让压缩在它跑到一半时「看到静默够了」。

**三层幂等**（`apply_decay` 的教训）：

| 层 | 机制 | 挡住什么 |
|---|---|---|
| 1 | `compression_gate` 探测（忙 / 间隔 / 正在跑） | 绝大多数不该跑的时刻 |
| 2 | `CompressionGuard::try_begin` 拿票（原子 CAS） | 「探测通过但两个 tick 同时进来」的竞态 |
| 3 | 数据层（压过的记录 `resolution` 变了） | 前两层都漏掉时的重复处理 |

第 2 层的票是 **RAII**（drop 时清 `running`）：`begin()` 之后忘了 `end()`
会让压缩**永久卡死**，而那种故障在日志里只表现为「压缩不再跑了」。
`compression_guard_releases_on_panic` 钉住了「panic 也释放」。

**热重载**：循环里每轮读一次 `[memory.compress] enabled`。页面上关掉
立刻生效（循环不退出 —— 退出了就再也开不回来）。

**默认关闭**（`[memory.compress] enabled = false`）。压缩要调 LLM ——
那是**成本**与**延迟**，不该由升级动作替用户决定。关闭时：不起定时器、
不调 LLM、`resolution` 全保持 `Full`、没有一条记忆会被删 ——
**行为与改造前逐字一致**。

### 配置

```toml
[memory.compress]
enabled = false                 # 默认关
batch_size = 20                 # 单轮最多处理多少条
max_ratio = 0.8                 # 压缩结果最多占原文的比例
check_key_tokens = true         # 关键信息检查（关掉 = 放弃「否定词不丢」）
merge_threshold = 3             # 攒够几条 Kernel 才合并
summary_after_idle_days = 60    # Full → Summary 的空闲门槛
kernel_after_idle_days = 120    # Summary → Kernel 的空闲门槛
min_interval_hours = 1.0        # 两轮压缩的最小间隔
```

### 压缩链的代价（如实说）

**LLM 延迟与成本**：
- 一次压缩 = 一次 LLM 往返（几百毫秒）。`batch_size = 20` 时一轮
  ≈ 几秒到十几秒 —— 只在空闲窗口里跑，所以对话看不到这个延迟。
- 成本是「每条候选记忆一次请求」。一个万级库、全部 `Full` 且全部空闲
  60 天以上时，首轮会花 20 条 × 每条约 300 字 ≈ 6000 字输入。
  这个数字与 `batch_size` 成正比。
- 用**主对话的 LLM 客户端**，所以压缩会占主模型的额度。
  真要省的话该配一个便宜模型 —— 那是「加一个新配置节」的事。

**压缩本身可能出错**：三层防线，但**不是零风险**：
1. 提示词（硬约束）—— 不是硬保证，模型可以违反；
2. `compression_is_sane`（比例 + token 检查）—— 抓得住「丢否定词」，
   抓不住「语义改写」（花生→坚果）；
3. 人看 —— `memory_originals` 里的原文永远可回溯。

**最坏情况**：一条摘要通过了所有检查但语义有微妙的偏移。
后果是模型基于它做出略微错误的判断 —— 而不是「记忆被删了」
（原文在档案里）或「记忆变成垃圾」（垃圾会被比例/token 检查拦住）。

**`recall_log` 的连带影响**：压缩不删记录，所以 `recall_log` 的行
继续有效（`memory_id` 不变）。但合并**会**删 Kernel —— 那些 Kernel 的
`recall_log` 行成为孤儿。它们不影响正确性（没有任何查询按已删 id 取值），
但 `prune_recall_log` 之外的清理是部署的事。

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

v3 追加：

| 要求 | 保证方式 | 测试 |
|---|---|---|
| v2 库升级后老数据全 `Full` | 列默认值 `'full'`（SQLite 按 schema 默认值回答老行，不重写页面） | `migrates_v2_to_v3_landing_every_legacy_row_on_full` |
| 迁移**不改坏**其他字段 | 迁移只做 `ADD COLUMN` + `CREATE TABLE/INDEX IF NOT EXISTS`，没有任何 `UPDATE` | 同上（逐字段断言 owner / state） |
| v3 迁移幂等 | `has_column` + `IF NOT EXISTS` | `v3_migration_is_idempotent`（五次重开）/ `v3_migration_step_is_rerunnable_in_isolation` |
| 不设 `resolution` 时**检索行为**逐字一致 | 七组查询在「v2 迁上来的数据」与「不调 `with_resolution` 的新数据」上对比精确 id 序列 | `v3_migration_preserves_recall_behavior` |
| `Full` 的一批行为不变（不可删） | 四态 × 六档时间的 24 种组合，全部断言不可删 | `legacy_full_records_are_never_deletable` |
| 两个后端对 `resolution` / 归档**答案相同** | 契约测试 | `resolution_roundtrips_and_degrades_to_full`（经 `sqlite_passes_contract` / `in_memory_passes_contract`） |
| 未知 / NULL 分辨率降级成 `Full`（保守侧） | `row_to_memory` 的兜底 + 列默认值 | `unknown_resolution_degrades_to_full` |
| 压缩默认关闭 → 零足迹 | `[memory.compress] enabled = false` 时装配期不构造压缩器、入口不起定时器 | `disabled_flag_makes_tick_a_noop` + `Compressor::spawn` 的 `None` 分支 |

`owner_none_is_byte_identical_to_legacy`、
`v1_migration_preserves_visibility_behavior` 与
`v3_migration_preserves_recall_behavior` 是最重要的三条：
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

改压缩链时：

1. **「`Full` 永不真删」只有一个实现点**：`resolution_of` 与
   `LifecycleConfig::allows_physical_delete`。别在别处加第二个
   `if resolution == Full` 判断 —— 漏改一处就是一次不可逆的删除。
2. 提示词改动要同时改 `SUMMARY_SYSTEM_PROMPT` 里的
   「四类不能丢」清单，并且**跑 `sane_rejects_summary_that_dropped_the_negation`**
   —— 它是「丢否定词会被拒」的唯一保证。
3. 调 `max_ratio` / `check_key_tokens` 之前先读
   `token_check_can_be_disabled_but_that_is_a_conscious_tradeoff`：
   关掉检查是**有后果的**，那条测试把这个后果钉住了。
4. 改 `CompressionGuard` 时保持 RAII 形态 —— `begin()` / `end()` 分离会
   引入「忘了 end 就永久卡死」的故障模式（
   `compression_guard_releases_on_panic` 守着这一条）。
5. 合并路径**不许碰 `Full`**：`should_merge` 要求全部是 `Kernel`。
   放宽这一条会让一条原文被当成合并素材删掉。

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

### 压缩链自己的代价

见 [9.5 节的「压缩链的代价」](#压缩链的代价如实说)：LLM 延迟与成本、
「压缩本身可能出错」的三层防线与最坏情况、以及 `memory_originals`
里正文的磁盘占用（它永不收缩 —— 归档的原文没有删除路径，
因为删它就等于删原文）。


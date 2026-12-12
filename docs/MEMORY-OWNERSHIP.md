# 记忆归属（Owner）与分层累加检索

这份文档解释记忆库的**归属模型**：谁写的记忆归谁、检索时谁能看到什么、
以及为什么这么设计。改动 `crates/jarvis-core/src/store/{identity,memory,backend}.rs`
之前请先读完。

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
pub const SCHEMA_VERSION: i64 = 1;
const MIGRATIONS: &[Migration] = &[migrate_v1_add_ownership];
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

### 版本前进的方向

- `from <  SCHEMA_VERSION`：逐级跑迁移
- `from == SCHEMA_VERSION`：什么都不做
- `from >  SCHEMA_VERSION`：**报错**。用户回滚了二进制，
  新版本可能已经写了老代码读不懂的数据。硬读会得到一堆静默错误的记录
  —— 那比「启动失败」糟得多：启动失败会被人看见，错误的记忆不会。

### 老数据的语义

全部落成：

```
owner_user   = NULL
owner_group  = NULL
owner_scope  = 'global'
origin_*     = NULL
```

意思是「这些是加归属之前写的，当全局记忆处理」。**行为与改造前完全一致**：
改造前所有记忆对所有人可见，改造后它们仍然对所有人可见。

### 一个踩到的坑：索引不能放进 `SCHEMA`

第一版把 `CREATE INDEX ... ON memories(owner_user)` 写进了 `SCHEMA` 常量。
`SCHEMA` 是**先于**迁移跑的（它负责给新库建表），于是老库上
`CREATE INDEX` 引用了还不存在的列 → **连打开都失败**。

所以归属相关的索引放在 `migrate_v1_add_ownership` 里，那个位置保证
「列刚被加上」。代价是**光跑 `SCHEMA` 得不到完整结构**：

> `SCHEMA` 建表，`migrate` 补列与索引，两者都必须跑。

---

## 4. 分层累加：谁能看到什么

### 归属的三个作用域

```rust
pub enum OwnerScope {
    Global,   // 所有人可见（人设、通用事实）
    Private,  // 只在该用户的私聊里可见
    Group,    // 该群所有成员可见
}
```

`owner: None` 与 `Some{scope: Global}` 语义**完全等价**，只有 `None` 这一种
规范形式入库（`normalize_owner` 负责抹平）。这让「读回来跟写进去一样」
成为可断言的事实，而不是靠约定。

### 可见性矩阵

| 记忆的归属 | 私聊（本人） | 群聊（本群成员） | 群聊（其他人） |
|---|---|---|---|
| 全局 | ✅ 可见（档位 1） | ✅ 可见（档位 1） | ✅ 可见（档位 1） |
| 本人私聊 | ✅ 可见（档位 3） | ✅ 可见（档位 2） | ❌ 不可见 |
| 别人的私聊 | ❌ 不可见 | ❌ 不可见 | ❌ 不可见 |
| 本群 | ✅ 可见（档位 2） | ✅ 可见（档位 3） | ✅ 可见（档位 3） |
| 别人参与、我没参与的群 | ❌ 不可见 | ❌ 不可见 | ❌ 不可见 |

「私聊（本人）」列里的「本群 = 档位 2」指的是**我参与过**的群。

### 唯一判定入口

`OwnerFilter::tier_of(&Memory) -> Option<OwnerTier>`：

- 返回 `None` = **不可见**
- 返回 `Some(tier)` = 可见，且该档位参与排序

**两个后端与召回后端都只调这一个函数。** 不各写一份 `if scope == Private` ——
两份判定迟早分叉，而分叉的那一侧就是泄漏。

### 一个需要说清的取舍：群聊里能看到自己的私聊记忆

按上表，在群里说话时，模型掌握着你的私房话（档位 2）。

这是刻意的：

- 同一个人，不是别人 → 不构成「张三被李四看到」那类事故。
- 有实用价值：你在私聊里说过「我对花生过敏」，群里有人劝你吃坚果时，
  这个信息有用。
- 它被降了一档（2 而不是 3），所以不会抢「当前这场」的话头。

**但它确实意味着「在群里说话」比「在私聊说话」暴露得更多。**
这条行为被契约测试钉死（`owner_filter_hides_other_peoples_private`），
既防止它被当成 bug 改掉，也防止它在没意识到的时候被放宽。

反过来，如果 `OwnerFilter` 里**没有 user**（不知道谁在说话），
一条私聊记忆都不放出来 —— 那是纯粹的降低风险。

---

## 5. 排序：四级键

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

## 6. 「用户参与过哪些群」怎么解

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

## 7. 来源标注（`origin`）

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

## 8. 向后兼容怎么保证

三条硬要求，每一条都有测试：

| 要求 | 保证方式 | 测试 |
|---|---|---|
| `SearchQuery::new("x")` 出来 `owner: None` → 结果与改造前相同 | 排序第 ② 级在 `owner == None` 时两边都是 0，恒等 | `owner_none_is_byte_identical_to_legacy` |
| `Memory::new(c, k)` 出来 `owner: None` → 写入行为相同 | upsert 的 5 个新参数在 `None` 时绑定 `NULL` / `'global'` | 同上 + 全部原契约测试 |
| `remember` 工具不传 owner → 记成 global | `write_owner: None` 时**一个字段都不动** | `remember_*` 系列原测试 |
| 老库能打开且数据完好 | `user_version` 迁移 + `has_column` 幂等 | `migrates_legacy_db_*` 系列 |
| 无 origin 时渲染字节相同 | 少一个 `if` 分支就少一行 | `render_without_origin_is_byte_identical_to_legacy` |

`owner_none_is_byte_identical_to_legacy` 是其中最重要的一条：
它不比对代码，比对**结果** —— 五组不同形态的查询（过滤、软删除、
空关键词、翻页、类型过滤）各断言一次**精确的 id 序列**。

---

## 9. 改动检查清单

改 `memories` 表结构时：

1. 加到 `SCHEMA` 的 `CREATE TABLE`（新库）
2. 加一条 `Migration` 函数（老库），**不动**已有步骤
3. `MIGRATIONS` 里 push，`SCHEMA_VERSION` +1
4. `COLUMNS` 常量 + `row_to_memory` 的索引号 ← **最容易忘，且不会报错**
5. `upsert` 的 INSERT 列、VALUES 占位符、`ON CONFLICT DO UPDATE SET`

第 4 步的风险：列序漂移会让 `row_to_memory` 静默取错字段，
而类型相同（都是 TEXT）时 SQL 不会报错。

改可见性判定时：

1. **只改** `OwnerFilter::tier_of`，别在别处加第二个判定
2. 跑 `memory_contract` —— 两个后端共用同一套断言
3. 隐私边界那条测试（`owner_filter_hides_other_peoples_private`）必须仍然绿

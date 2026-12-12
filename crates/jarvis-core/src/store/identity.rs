//! 内部身份对照表：把外部世界的 raw id 换成**稳定的内部 id**。
//!
//! # 为什么记忆不能直接认 raw id
//!
//! 外部 id 不稳定，这是平台的属性而不是偶发事故：
//!
//! | 事件 | raw id 会怎样 |
//! |---|---|
//! | 用户改 QQ 号绑定 / 换手机号 | 同一串数字换了一个人 |
//! | 换平台（QQ → Telegram） | 同一个人换了一串数字 |
//! | 大小号 | 同一个人有多串数字 |
//! | 群升级/迁移 | 群号变，历史消息号段不变 |
//! | 微信 openid | 同一用户在不同 appid 下 openid 不同 |
//!
//! 如果 `Memory.owner.user` 存 `"123456"`，那么上面任意一行发生，
//! 记忆的归属就错了 —— 而且是**静默**错：没有人会收到报错，
//! 只是某天张三打开对话，发现 AI 记得李四的私事。
//!
//! 存内部 id 之后，同样的变更只需要改一行对照表：
//! `(qq, 123456) → usr_a1b2` 变成 `(telegram, 98765) → usr_a1b2`，
//! 几万条记忆一个字都不用动。
//!
//! # 幂等是硬要求
//!
//! 「查不到就创建」这件事每轮对话都要做（每条消息都要把 sender 翻成内部 id）。
//! 如果它不幂等，就会出现「同一个 QQ 号每次生成一个新内部 id」，
//! 而记忆全部散落在这些 id 上 —— 用户看到的是「AI 完全失忆」。
//!
//! 所以 `(platform, raw_id, kind)` 上有**唯一约束**，写入走
//! `INSERT ... ON CONFLICT DO NOTHING` + 回查，并发下也只会有一个赢家。

use std::sync::{Mutex, MutexGuard};

use rusqlite::{params, Connection, OptionalExtension};

use crate::error::{CoreError, Result};
use crate::model::now_ms;
use crate::store::{init_connection, sqlite_target};

/// 身份的种类。
///
/// 分成 user / group 两类而不是靠「id 长什么样」区分：
/// QQ 号与群号都是纯数字，形状上无法分辨。混在一张表里而不带 kind，
/// 会让「用户 789 发的私聊」与「群 789 的记忆」撞成同一个内部 id ——
/// 那就是一次跨边界的可见性泄漏。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum IdentityKind {
    /// 人（平台账号）。
    User,
    /// 群 / 频道。
    Group,
}

impl IdentityKind {
    /// 入库用的稳定字符串。
    pub fn as_str(self) -> &'static str {
        match self {
            IdentityKind::User => "user",
            IdentityKind::Group => "group",
        }
    }

    /// 中文展示名。
    pub fn label_zh(self) -> &'static str {
        match self {
            IdentityKind::User => "用户",
            IdentityKind::Group => "群",
        }
    }

    /// 内部 id 的前缀。`usr_` / `grp_`。
    ///
    /// 前缀不是装饰：内部 id 会出现在日志、导出文件、未来的记忆库 UI 上。
    /// 一串裸 uuid 无法一眼看出「这是人还是群」，排查时只能去对照表反查。
    pub fn prefix(self) -> &'static str {
        match self {
            IdentityKind::User => "usr_",
            IdentityKind::Group => "grp_",
        }
    }
}

impl std::str::FromStr for IdentityKind {
    type Err = CoreError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            "user" => Ok(IdentityKind::User),
            "group" => Ok(IdentityKind::Group),
            other => Err(CoreError::Invalid(format!("未知的 identity kind: {other}"))),
        }
    }
}

/// 一个内部身份。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Identity {
    /// 内部 id，形如 `usr_3f9a1c2b7d4e4a8f`。
    pub internal_id: String,
    /// 种类。
    pub kind: IdentityKind,
    /// 创建时间（unix 毫秒）。
    pub created_at: i64,
}

/// 一条别名：(平台, raw id) → 内部 id。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IdentityAlias {
    /// 平台标识（`qq` / `telegram` / …）。
    pub platform: String,
    /// 平台侧的原始 id（QQ 号、openid、群号）。
    pub raw_id: String,
    /// 种类。同一个 raw_id 在 user 与 group 两个命名空间里互不干扰。
    pub kind: IdentityKind,
    /// 指向的内部 id。
    pub internal_id: String,
}

/// 表结构。
///
/// `identities` 与 `identity_aliases` 分两张表而不是一张宽表：
/// **一对多**。以后接「大小号绑定」时，一个 internal_id 会有 N 条别名，
/// 宽表就得存 `raw_id_1..raw_id_n` 或者 JSON 数组 —— 前者无法查询，
/// 后者无法建唯一约束（而唯一约束正是幂等的保证）。
const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS identities (
    internal_id TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS identity_aliases (
    platform    TEXT NOT NULL,
    raw_id      TEXT NOT NULL,
    kind        TEXT NOT NULL,
    internal_id TEXT NOT NULL REFERENCES identities(internal_id) ON DELETE CASCADE,
    created_at  INTEGER NOT NULL,
    PRIMARY KEY (platform, raw_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_alias_internal ON identity_aliases(internal_id);

-- 参与关系：某人在某个群里发过言。
--
-- 为什么必须有这张表（而不是检索时去扫记忆）：
-- 「这个用户参与过哪些群」是**分层累加检索**的输入。私聊场景要放宽到
-- 「他参与过的群的记忆」，而如果每次私聊都去 `SELECT DISTINCT owner_group
-- FROM memories WHERE owner_user = ?`，那是**全表扫描 + 去重**，
-- 每条记忆都可能被读到一遍 —— 而它本来只需返回 8 条。
--
-- 建表之后查询是 `WHERE user_internal = ?` 的一次索引查找，O(参与群数)，
-- 与记忆总量无关。写入侧是每轮群聊一次 upsert，代价可忽略。
CREATE TABLE IF NOT EXISTS user_groups (
    user_internal  TEXT NOT NULL,
    group_internal TEXT NOT NULL,
    last_seen_at   INTEGER NOT NULL,
    PRIMARY KEY (user_internal, group_internal)
);
CREATE INDEX IF NOT EXISTS idx_user_groups_user ON user_groups(user_internal);
"#;

/// 内部身份库（SQLite）。
pub struct SqliteIdentityBackend {
    conn: Mutex<Connection>,
}

impl SqliteIdentityBackend {
    /// 打开（必要时创建）并建表。
    pub fn open(path: impl AsRef<std::path::Path>) -> Result<Self> {
        let target = sqlite_target(path.as_ref());
        let conn = Connection::open(&target)?;
        init_connection(&conn)?;
        conn.execute_batch(SCHEMA)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    /// 内存库。测试用。
    pub fn open_in_memory() -> Result<Self> {
        let conn = Connection::open_in_memory()?;
        init_connection(&conn)?;
        conn.execute_batch(SCHEMA)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    fn lock(&self) -> Result<MutexGuard<'_, Connection>> {
        self.conn
            .lock()
            .map_err(|_| CoreError::Invalid("身份库锁已中毒（先前有线程 panic）".into()))
    }

    /// 解析 `(platform, raw_id, kind)` → 内部 id，**不存在就建**。
    ///
    /// 这是整个模块的主入口，也是每轮对话都要走的一次查询。
    ///
    /// # 幂等怎么保证
    ///
    /// 三步，每一步都不能省：
    ///
    /// 1. **先查**。命中就返回 —— 这是热路径，几乎总是命中。
    /// 2. **插入用 `ON CONFLICT DO NOTHING`**，不用 `INSERT OR REPLACE`。
    ///    `REPLACE` 会 delete 再 insert，在并发下会把另一个线程刚建的
    ///    行的 `created_at` 抹掉；更要命的是它会**级联删除**
    ///    （`identity_aliases` 有 `ON DELETE CASCADE`），把绑定关系一起弄丢。
    /// 3. **插完回查**。`DO NOTHING` 在冲突时返回 0 行受影响，
    ///    此时库里那一行是别的线程写的，必须读回它的 id ——
    ///    直接用本地生成的 uuid 会造出两个内部 id 指向同一个 raw id。
    pub fn resolve(
        &self,
        platform: &str,
        raw_id: &str,
        kind: IdentityKind,
    ) -> Result<String> {
        let platform = normalize_component(platform, "platform")?;
        let raw_id = normalize_component(raw_id, "raw_id")?;
        let guard = self.lock()?;

        if let Some(id) = lookup_alias(&guard, &platform, &raw_id, kind)? {
            return Ok(id);
        }

        let id = new_internal_id(kind);
        let now = now_ms();
        // 先建 identities 行（外键指向它），再建别名。
        // 顺序不能反：`foreign_keys=ON` 下先插别名会直接报错。
        guard.execute(
            "INSERT INTO identities (internal_id, kind, created_at) VALUES (?1, ?2, ?3) \
             ON CONFLICT(internal_id) DO NOTHING",
            params![id, kind.as_str(), now],
        )?;
        guard.execute(
            "INSERT INTO identity_aliases (platform, raw_id, kind, internal_id, created_at) \
             VALUES (?1, ?2, ?3, ?4, ?5) ON CONFLICT(platform, raw_id, kind) DO NOTHING",
            params![platform, raw_id, kind.as_str(), id, now],
        )?;

        // 回查：并发下赢家可能不是我，必须用库里那条。
        let won = lookup_alias(&guard, &platform, &raw_id, kind)?.ok_or_else(|| {
            CoreError::Invalid(format!(
                "身份解析失败：刚写入 ({platform}, {raw_id}, {}) 却查不到",
                kind.as_str()
            ))
        })?;

        // 我建的 identities 行若没被用上，留成孤儿。清掉它 ——
        // 孤儿本身无害（没人引用），但会污染「有哪些身份」的统计。
        if won != id {
            let _ = guard.execute(
                "DELETE FROM identities WHERE internal_id = ?1 \
                 AND NOT EXISTS (SELECT 1 FROM identity_aliases WHERE internal_id = ?1)",
                params![id],
            );
        }
        Ok(won)
    }

    /// 只查不建。`None` = 没见过这个 raw id。
    ///
    /// 与 [`Self::resolve`] 分开的理由很实际：**导出/统计**路径不该有副作用。
    /// 一个「列出我认识的所有 QQ 号」的管理命令，如果顺手给每个号都建了
    /// 内部 id，会把对照表撑成一堆没人用的空壳。
    pub fn lookup(
        &self,
        platform: &str,
        raw_id: &str,
        kind: IdentityKind,
    ) -> Result<Option<String>> {
        let platform = normalize_component(platform, "platform")?;
        let raw_id = normalize_component(raw_id, "raw_id")?;
        let guard = self.lock()?;
        lookup_alias(&guard, &platform, &raw_id, kind)
    }

    /// 把 `(platform, raw_id, kind)` 绑到**已有**的内部 id 上。
    ///
    /// 这是「大小号绑定」的落点：主号先 `resolve` 出 `usr_x`，
    /// 小号再 `bind_to` 到同一个 `usr_x`，此后两个号共享全部记忆。
    ///
    /// # 冲突语义：**不静默改绑**
    ///
    /// 如果这条别名已经指向**另一个**内部 id，直接报错而不是覆盖。
    /// 覆盖的后果是「这条 raw id 的历史记忆全部归到别人名下」——
    /// 一个手滑的绑定命令就能把两个人的记忆合并，而且是不可逆的
    /// （旧的 internal_id 还在库里，但你不知道该把哪些记忆还回去）。
    ///
    /// 要真的改绑，调用方必须先 [`Self::unbind`] 再 bind，
    /// 让「我正在断开一条已有绑定」成为显式动作。
    pub fn bind_to(
        &self,
        platform: &str,
        raw_id: &str,
        kind: IdentityKind,
        internal_id: &str,
    ) -> Result<()> {
        let platform = normalize_component(platform, "platform")?;
        let raw_id = normalize_component(raw_id, "raw_id")?;
        let internal_id = normalize_component(internal_id, "internal_id")?;
        let guard = self.lock()?;

        // 目标内部 id 必须存在：否则会写出一条指向空气的别名，
        // 而它的记忆永远查不出来（`Memory.owner.user` 匹配不上任何身份）。
        let exists: bool = guard
            .query_row(
                "SELECT 1 FROM identities WHERE internal_id = ?1",
                params![internal_id],
                |_| Ok(true),
            )
            .optional()?
            .unwrap_or(false);
        if !exists {
            return Err(CoreError::Invalid(format!(
                "内部 id {internal_id} 不存在，不能把别名绑到它上面"
            )));
        }

        if let Some(current) = lookup_alias(&guard, &platform, &raw_id, kind)? {
            if current == internal_id {
                return Ok(()); // 幂等：已经是这个绑定
            }
            return Err(CoreError::Invalid(format!(
                "({platform}, {raw_id}, {}) 已绑定到 {current}，\
                 不能直接改绑到 {internal_id}；先解绑再绑",
                kind.as_str()
            )));
        }

        guard.execute(
            "INSERT INTO identity_aliases (platform, raw_id, kind, internal_id, created_at) \
             VALUES (?1, ?2, ?3, ?4, ?5)",
            params![platform, raw_id, kind.as_str(), internal_id, now_ms()],
        )?;
        Ok(())
    }

    /// 把一个**已经解析过**的别名改指到另一个内部 id，并返回它原来的内部 id。
    ///
    /// # 为什么与 [`Self::bind_to`] 分开
    ///
    /// `bind_to` 拒绝改指，因为「一条已经存在的别名突然指向别人」
    /// 会让它名下全部历史记忆瞬间归到另一个人头上 —— 一个手滑的绑定命令
    /// 就能合并两个人的记忆。但**大小号合并**恰恰需要这件事，而且必须能做成。
    ///
    /// 所以它变成两个动作：
    ///
    /// - `bind_to`：只接受**没见过**的别名。安全、无歧义。
    /// - `reassign`：明确表达「我知道这条别名已经有归属，我要把它搬走」。
    ///   返回旧 id，调用方据此决定「旧 id 名下的记忆要不要一起迁」
    ///   —— 那个决定不该由身份层替它做，因为两者的答案完全不同：
    ///   大小号合并要迁，绑定错人要把记忆还回去。
    ///
    /// 幂等：已经指向目标时返回 `Ok(None)`，什么都不做。
    ///
    /// # 不会删除旧身份
    ///
    /// 旧 `internal_id` 那一行留着。它名下的记忆还在（`owner_user` 指向它），
    /// 删了就是悬空引用。清理是上层的事（迁移完记忆之后再调
    /// [`Self::purge_orphan_identities`]）。
    pub fn reassign(
        &self,
        platform: &str,
        raw_id: &str,
        kind: IdentityKind,
        internal_id: &str,
    ) -> Result<Option<String>> {
        let platform = normalize_component(platform, "platform")?;
        let raw_id = normalize_component(raw_id, "raw_id")?;
        let internal_id = normalize_component(internal_id, "internal_id")?;
        let guard = self.lock()?;

        let exists: bool = guard
            .query_row(
                "SELECT 1 FROM identities WHERE internal_id = ?1",
                params![internal_id],
                |_| Ok(true),
            )
            .optional()?
            .unwrap_or(false);
        if !exists {
            return Err(CoreError::Invalid(format!(
                "内部 id {internal_id} 不存在，不能把别名改指到它上面"
            )));
        }

        let current = lookup_alias(&guard, &platform, &raw_id, kind)?;
        match current {
            Some(cur) if cur == internal_id => Ok(None), // 幂等
            Some(cur) => {
                guard.execute(
                    "UPDATE identity_aliases SET internal_id = ?1 \
                     WHERE platform = ?2 AND raw_id = ?3 AND kind = ?4",
                    params![internal_id, platform, raw_id, kind.as_str()],
                )?;
                Ok(Some(cur))
            }
            None => {
                // 没见过：退化成普通绑定，旧 id 是 None。
                guard.execute(
                    "INSERT INTO identity_aliases (platform, raw_id, kind, internal_id, created_at) \
                     VALUES (?1, ?2, ?3, ?4, ?5)",
                    params![platform, raw_id, kind.as_str(), internal_id, now_ms()],
                )?;
                Ok(None)
            }
        }
    }

    /// 删除没有任何别名指向的身份（迁移/合并之后的清理）。
    ///
    /// **只删空的**：一条 `WHERE NOT EXISTS (SELECT 1 FROM identity_aliases ...)`
    /// 是这里唯一安全的形状。加上「顺便看看还有没有记忆」会让它需要
    /// 跨表依赖（identity 层不该知道 memories 表）。
    ///
    /// 返回删除条数。
    pub fn purge_orphan_identities(&self) -> Result<usize> {
        let guard = self.lock()?;
        let n = guard.execute(
            "DELETE FROM identities \
             WHERE NOT EXISTS (SELECT 1 FROM identity_aliases WHERE internal_id = identities.internal_id)",
            [],
        )?;
        Ok(n)
    }

    /// 解绑一条别名。返回是否真删掉了。
    ///
    /// 只删别名，**不删 identities 行**：那条内部 id 上还挂着记忆，
    /// 删了它（级联）会把记忆的归属变成悬空引用。
    /// 清理孤儿身份是单独的维护任务，不该混在「解绑一个号」里。
    pub fn unbind(&self, platform: &str, raw_id: &str, kind: IdentityKind) -> Result<bool> {
        let platform = normalize_component(platform, "platform")?;
        let raw_id = normalize_component(raw_id, "raw_id")?;
        let guard = self.lock()?;
        let n = guard.execute(
            "DELETE FROM identity_aliases WHERE platform = ?1 AND raw_id = ?2 AND kind = ?3",
            params![platform, raw_id, kind.as_str()],
        )?;
        Ok(n > 0)
    }

    /// 一个内部 id 上的全部别名（升序，供展示）。
    pub fn aliases_of(&self, internal_id: &str) -> Result<Vec<IdentityAlias>> {
        let guard = self.lock()?;
        let mut stmt = guard.prepare(
            "SELECT platform, raw_id, kind, internal_id FROM identity_aliases \
             WHERE internal_id = ?1 ORDER BY platform ASC, raw_id ASC, kind ASC",
        )?;
        let rows = stmt.query_map(params![internal_id], |r| {
            let kind_s: String = r.get(2)?;
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                kind_s,
                r.get::<_, String>(3)?,
            ))
        })?;
        let mut out = Vec::new();
        for r in rows {
            let (platform, raw_id, kind_s, internal_id) = r?;
            // 未知 kind 说明库被手改过：跳过并告警，不让整次查询失败。
            match kind_s.parse::<IdentityKind>() {
                Ok(kind) => out.push(IdentityAlias {
                    platform,
                    raw_id,
                    kind,
                    internal_id,
                }),
                Err(_) => tracing::warn!(kind = %kind_s, "跳过未知 kind 的别名行"),
            }
        }
        Ok(out)
    }

    /// 取一个身份。不存在返回 `Ok(None)`。
    pub fn get(&self, internal_id: &str) -> Result<Option<Identity>> {
        let guard = self.lock()?;
        let row = guard
            .query_row(
                "SELECT internal_id, kind, created_at FROM identities WHERE internal_id = ?1",
                params![internal_id],
                |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, i64>(2)?,
                    ))
                },
            )
            .optional()?;
        match row {
            None => Ok(None),
            Some((id, kind_s, created_at)) => {
                let kind = kind_s.parse::<IdentityKind>().map_err(|_| {
                    CoreError::Invalid(format!("身份 {id} 的 kind 非法: {kind_s}"))
                })?;
                Ok(Some(Identity {
                    internal_id: id,
                    kind,
                    created_at,
                }))
            }
        }
    }

    /// 身份总数（含没有别名的孤儿）。供运维面板。
    pub fn count(&self) -> Result<usize> {
        let guard = self.lock()?;
        let n: i64 = guard.query_row("SELECT COUNT(*) FROM identities", [], |r| r.get(0))?;
        Ok(n as usize)
    }

    /// 别名总数。
    pub fn alias_count(&self) -> Result<usize> {
        let guard = self.lock()?;
        let n: i64 = guard.query_row("SELECT COUNT(*) FROM identity_aliases", [], |r| r.get(0))?;
        Ok(n as usize)
    }

    // -----------------------------------------------------------------------
    // 参与关系
    // -----------------------------------------------------------------------

    /// 记一次「某人在某个群里出现过」。
    ///
    /// 幂等：同一对 `(user, group)` 反复调用只更新 `last_seen_at`。
    /// 每轮群聊调一次，代价是一次主键 upsert。
    pub fn note_participation(&self, user_internal: &str, group_internal: &str) -> Result<()> {
        let u = normalize_component(user_internal, "user_internal")?;
        let g = normalize_component(group_internal, "group_internal")?;
        let guard = self.lock()?;
        guard.execute(
            "INSERT INTO user_groups (user_internal, group_internal, last_seen_at) \
             VALUES (?1, ?2, ?3) \
             ON CONFLICT(user_internal, group_internal) DO UPDATE SET last_seen_at = excluded.last_seen_at",
            params![u, g, now_ms()],
        )?;
        Ok(())
    }

    /// 某用户参与过的群（内部 id）。最近的在前。
    ///
    /// 这是 [`crate::store::backend::OwnerFilter::groups`] 的数据源。
    ///
    /// **只返回已知的**：调用方在第一轮就拿到空列表是正常的
    /// （他还没在任何一个群里说过话）。空列表的后果是「少看到群记忆」，
    /// 不是「看到不该看的」—— 这个方向的降级是安全的。
    pub fn groups_of_user(&self, user_internal: &str) -> Result<Vec<String>> {
        let u = normalize_component(user_internal, "user_internal")?;
        let guard = self.lock()?;
        let mut stmt = guard.prepare(
            "SELECT group_internal FROM user_groups WHERE user_internal = ?1 \
             ORDER BY last_seen_at DESC, group_internal ASC",
        )?;
        let rows = stmt.query_map(params![u], |r| r.get::<_, String>(0))?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    /// 某群里有记录的成员数。运维用。
    pub fn group_member_count(&self, group_internal: &str) -> Result<usize> {
        let g = normalize_component(group_internal, "group_internal")?;
        let guard = self.lock()?;
        let n: i64 = guard.query_row(
            "SELECT COUNT(*) FROM user_groups WHERE group_internal = ?1",
            params![g],
            |r| r.get(0),
        )?;
        Ok(n as usize)
    }
}

/// 查一条别名。
fn lookup_alias(
    conn: &Connection,
    platform: &str,
    raw_id: &str,
    kind: IdentityKind,
) -> Result<Option<String>> {
    let v = conn
        .query_row(
            "SELECT internal_id FROM identity_aliases \
             WHERE platform = ?1 AND raw_id = ?2 AND kind = ?3",
            params![platform, raw_id, kind.as_str()],
            |r| r.get::<_, String>(0),
        )
        .optional()?;
    Ok(v)
}

/// 生成内部 id：`usr_` / `grp_` + 32 位十六进制随机串。
///
/// 用 uuid v4 的简化形式而不是完整 36 字符：内部 id 会出现在每条记忆上
/// （几万条时长度差是可观的存储），32 位 hex 的碰撞概率仍然可以忽略
/// （122 位熵）。
pub fn new_internal_id(kind: IdentityKind) -> String {
    let h = uuid::Uuid::new_v4().simple().to_string();
    format!("{}{}", kind.prefix(), h)
}

/// 归一化一个 id 分量：去空白，拒绝空串与含控制字符的值。
///
/// 为什么拒绝控制字符：raw id 来自外部（平台协议、HTTP 体）。
/// 一个含 `\n` 的 id 会把日志切成两行，让「谁访问了谁的记忆」的审计
/// 记录变得不可信 —— 那是安全事件里最需要完整的那份证据。
fn normalize_component(v: &str, field: &str) -> Result<String> {
    let t = v.trim();
    if t.is_empty() {
        return Err(CoreError::Invalid(format!("{field} 不能为空")));
    }
    if t.chars().any(|c| c.is_control()) {
        return Err(CoreError::Invalid(format!(
            "{field} 含控制字符（会破坏日志与审计记录）"
        )));
    }
    Ok(t.to_string())
}

/// 一次会话的归属上下文：把「这一轮是谁、在哪儿说」解析成三个东西。
///
/// 这是身份层与检索层的**唯一接缝**：上面是平台 id（可能缺失、可能是
/// 大小号、可能刚换过），下面是三个已经归一化好的值。
///
/// 为什么打包成一个结构体而不是让调用方自己调三次 `resolve`：
/// 三次调用之间可能各自成功/失败，调用方要写三个 `if`，
/// 而漏掉任何一个都是一类具体的故障 ——
/// 漏 `filter` 是隐私事故，漏 `write_owner` 是记忆写成全局，
/// 漏 `origin` 是模型不知道自己在哪儿说话。
/// 一个结构体让「漏」变成一个编译错误。
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct SessionOwnership {
    /// 检索时的可见范围。
    ///
    /// `None` = 不过滤，**只在完全没有身份信息时**才成立（直连 CLI、cron、
    /// 健康检查）。身份能证明时必须给出 `Some` —— 见 [`Self::from_parts`]。
    pub filter: Option<crate::store::backend::OwnerFilter>,
    /// 写入时该记在谁名下。`None` = 写成全局。
    pub write_owner: Option<crate::model::MemoryOwner>,
    /// 写入时该带上的来源展示信息。
    pub write_origin: Option<crate::model::MemoryOrigin>,
}

impl SessionOwnership {
    /// 从已经解析好的内部 id 组装。
    ///
    /// # 身份不明时怎么办 —— 这是本文件最重要的一个判断
    ///
    /// `user == None && group == None`（比如直连 CLI、健康检查、cron 触发）
    /// 时返回 **`filter: None`**，也就是「不过滤」，等于改造前的行为。
    ///
    /// 看起来这是「身份不明就放行」，很危险。但它其实是唯一正确的选择：
    ///
    /// - 这类入口**从来就没有身份**，它们读到的记忆全部是全局的
    ///   （加归属之前的每一条、以及所有显式写成 global 的）。
    ///   过一个「谁都不匹配」的过滤器不会让结果更安全，
    ///   只会让 CLI 突然看不见任何人设 —— 一个纯粹的功能退化。
    /// - 真正危险的是**「以为有身份但其实没有」**：群聊消息丢掉了
    ///   `sender_id`。那种情况下 `group` 还在，于是 filter 会被建出来、
    ///   按「本群 + 全局」过滤 —— 正确行为。
    ///   如果连 `group` 都没有，那就退化成「没身份」，与 CLI 同待遇。
    ///
    /// 换句话说：**能证明的场景严格过滤，无法证明的场景退回改造前的行为。**
    /// 不存在「以为是 A 其实是 B」的窗口，因为内部 id 是由
    /// `(platform, raw_id)` 唯一决定的。
    pub fn from_parts(
        user: Option<String>,
        group: Option<String>,
        groups_of_user: Vec<String>,
        origin: Option<crate::model::MemoryOrigin>,
    ) -> Self {
        use crate::model::MemoryOwner;
        use crate::store::backend::OwnerFilter;

        let filter = match (&user, &group) {
            // 群聊：本群 + 全局（+ 自己的私聊，档位 2）
            (u, Some(g)) => {
                let mut f = OwnerFilter::in_group(g.clone());
                f.user = u.clone();
                Some(f)
            }
            // 私聊：全局 + 自己的私聊 + 参与过的群
            (Some(u), None) => Some(
                OwnerFilter::private(u.clone()).with_groups(groups_of_user),
            ),
            // 什么身份都没有：不过滤（见上）
            (None, None) => None,
        };

        let write_owner = match (&user, &group) {
            // 群聊：记成「本群 + 发言人」—— **两个维度都写**。
            //
            // 混合维度下这不是「记录谁说的」这么简单：`user` 一维
            // 会让这条记忆在**群聊隐私决议**里被审（见
            // `jarvis_brain::memory::privacy`）。也就是说
            //
            //     张三在 A 群说他下月换工作
            //
            // 这条记忆被带到 B 群时会被决议，而不是原样复述。
            // v1 时代它是 `scope=Group`、`user` 只作追溯，于是
            // 同一句话在 B 群会被当成「群共识」直接说出来。
            (Some(u), Some(g)) => Some(MemoryOwner::group_by(g.clone(), u.clone())),
            (None, Some(g)) => Some(MemoryOwner::in_group(g.clone())),
            // 私聊：记成该用户的私聊记忆
            (Some(u), None) => Some(MemoryOwner::private(u.clone())),
            // 没身份：全局
            (None, None) => None,
        };

        Self {
            filter,
            write_owner,
            write_origin: origin.filter(|o| !o.is_empty()),
        }
    }

    /// 是否带任何归属信息。
    pub fn is_empty(&self) -> bool {
        self.filter.is_none() && self.write_owner.is_none() && self.write_origin.is_none()
    }
}

#[cfg(test)]
mod ownership_tests {
    use super::*;
    use crate::model::MemoryOrigin;

    #[test]
    fn private_session_reads_own_and_writes_private() {
        let o = SessionOwnership::from_parts(
            Some("usr_a".into()),
            None,
            vec!["grp_1".into()],
            Some(MemoryOrigin::qq()),
        );
        let f = o.filter.as_ref().expect("私聊必须有过滤器");
        assert!(f.context.is_private());
        assert_eq!(f.user.as_deref(), Some("usr_a"));
        assert_eq!(f.groups, vec!["grp_1".to_string()]);

        assert_eq!(
            o.write_owner,
            Some(crate::model::MemoryOwner::private("usr_a")),
            "私聊写入应记成该用户的私聊记忆"
        );
        assert!(o.write_origin.is_some());
    }

    #[test]
    fn group_session_reads_only_that_group_and_writes_group() {
        let o = SessionOwnership::from_parts(
            Some("usr_a".into()),
            Some("grp_1".into()),
            vec!["grp_2".into()], // 参与过的别的群，群聊场景下**不该**被用上
            Some(MemoryOrigin::qq().with_group_name("A群")),
        );
        let f = o.filter.as_ref().unwrap();
        assert!(f.context.is_group());
        assert_eq!(f.group.as_deref(), Some("grp_1"));
        assert!(
            f.groups.is_empty(),
            "群聊场景不该把参与过的群塞进过滤器: {:?}",
            f.groups
        );
        assert_eq!(
            o.write_owner,
            Some(crate::model::MemoryOwner::group_by("grp_1", "usr_a")),
            "群聊写入应带群 + 发言人"
        );
    }

    #[test]
    fn anonymous_session_does_not_filter() {
        // CLI / cron / 健康检查：从来没有身份。
        let o = SessionOwnership::from_parts(None, None, vec![], None);
        assert!(o.filter.is_none(), "无身份应退回改造前的行为（不过滤）");
        assert!(o.write_owner.is_none(), "无身份应写成全局");
        assert!(o.write_origin.is_none());
        assert!(o.is_empty());
    }

    #[test]
    fn blank_origin_is_dropped() {
        let o = SessionOwnership::from_parts(
            Some("usr_a".into()),
            None,
            vec![],
            Some(MemoryOrigin::default()),
        );
        assert!(o.write_origin.is_none(), "空 origin 应被抹掉");
    }

    #[test]
    fn group_session_without_sender_still_filters_to_group() {
        // 适配器只给了群号、没给发送人。这仍然是一个**能证明**的群聊场景，
        // 所以必须严格过滤 —— 不能因为缺 sender 就退化成「不过滤」。
        let o = SessionOwnership::from_parts(None, Some("grp_1".into()), vec![], None);
        let f = o.filter.as_ref().expect("有群就必须过滤");
        assert!(f.context.is_group());
        assert_eq!(f.group.as_deref(), Some("grp_1"));
        assert!(f.user.is_none());
        assert_eq!(
            o.write_owner,
            Some(crate::model::MemoryOwner::in_group("grp_1"))
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn db() -> SqliteIdentityBackend {
        SqliteIdentityBackend::open_in_memory().unwrap()
    }

    // -----------------------------------------------------------------------
    // 幂等：同一 (platform, raw_id) 永远同一内部 id
    // -----------------------------------------------------------------------

    #[test]
    fn resolve_is_idempotent() {
        let d = db();
        let a = d.resolve("qq", "123456", IdentityKind::User).unwrap();
        let b = d.resolve("qq", "123456", IdentityKind::User).unwrap();
        let c = d.resolve("qq", "123456", IdentityKind::User).unwrap();
        assert_eq!(a, b, "重复解析必须拿到同一个内部 id");
        assert_eq!(b, c);
        assert_eq!(d.alias_count().unwrap(), 1, "不该产生多条别名");
        assert_eq!(d.count().unwrap(), 1, "不该产生孤儿身份");
    }

    #[test]
    fn different_raw_ids_get_different_internals() {
        let d = db();
        let a = d.resolve("qq", "123456", IdentityKind::User).unwrap();
        let b = d.resolve("qq", "654321", IdentityKind::User).unwrap();
        assert_ne!(a, b);
    }

    #[test]
    fn different_platforms_are_separate_namespaces() {
        // 同一个 raw id 在两个平台上是两个人 —— 除非显式绑定。
        let d = db();
        let qq = d.resolve("qq", "123456", IdentityKind::User).unwrap();
        let tg = d.resolve("telegram", "123456", IdentityKind::User).unwrap();
        assert_ne!(qq, tg, "不同平台不该共享内部 id");
    }

    #[test]
    fn user_and_group_namespaces_do_not_collide() {
        // QQ 号与群号都是纯数字。不按 kind 分命名空间就会撞。
        let d = db();
        let u = d.resolve("qq", "789", IdentityKind::User).unwrap();
        let g = d.resolve("qq", "789", IdentityKind::Group).unwrap();
        assert_ne!(u, g, "用户 789 与群 789 必须是两个身份");
        assert!(u.starts_with("usr_"), "{u}");
        assert!(g.starts_with("grp_"), "{g}");
    }

    #[test]
    fn internal_id_has_prefix_and_is_hex() {
        let d = db();
        let u = d.resolve("qq", "1", IdentityKind::User).unwrap();
        assert!(u.starts_with("usr_"));
        assert_eq!(u.len(), 4 + 32, "前缀 4 字符 + 32 位 hex: {u}");
        assert!(u[4..].chars().all(|c| c.is_ascii_hexdigit()));

        let g = d.resolve("qq", "2", IdentityKind::Group).unwrap();
        assert!(g.starts_with("grp_"));
    }

    #[test]
    fn resolve_trims_whitespace_and_rejects_empty() {
        let d = db();
        let a = d.resolve(" qq ", " 123456 ", IdentityKind::User).unwrap();
        let b = d.resolve("qq", "123456", IdentityKind::User).unwrap();
        assert_eq!(a, b, "去空白后应是同一条");

        assert!(d.resolve("", "1", IdentityKind::User).is_err());
        assert!(d.resolve("qq", "   ", IdentityKind::User).is_err());
    }

    #[test]
    fn resolve_rejects_control_characters() {
        let d = db();
        // 含换行的 raw id 会把审计日志切成两行。
        assert!(d.resolve("qq", "12\n3456", IdentityKind::User).is_err());
        assert!(d.resolve("qq", "12\t3456", IdentityKind::User).is_err());
    }

    #[test]
    fn lookup_does_not_create() {
        let d = db();
        assert!(d.lookup("qq", "999", IdentityKind::User).unwrap().is_none());
        assert_eq!(d.count().unwrap(), 0, "lookup 不该产生副作用");

        let id = d.resolve("qq", "999", IdentityKind::User).unwrap();
        assert_eq!(
            d.lookup("qq", "999", IdentityKind::User).unwrap(),
            Some(id)
        );
        assert_eq!(d.count().unwrap(), 1);
    }

    // -----------------------------------------------------------------------
    // 绑定：两个 raw id → 同一个内部 id
    // -----------------------------------------------------------------------

    #[test]
    fn bind_two_raw_ids_to_one_internal() {
        let d = db();
        let main = d.resolve("qq", "123456", IdentityKind::User).unwrap();

        // 真实场景：小号可能**已经聊过天**（早就 resolve 过，有自己的记忆）。
        // 此时普通 `bind_to` 会拒绝（那条别名已有归属）—— 这是刻意的，
        // 因为「悄悄改指」会让小号的历史记忆瞬间归到主号名下。
        let alt = d.resolve("qq", "999888", IdentityKind::User).unwrap();
        assert_ne!(main, alt);

        let err = d
            .bind_to("qq", "999888", IdentityKind::User, &main)
            .expect_err("已有归属的别名不该被静默改指");
        assert!(err.to_string().contains("已绑定"), "{err}");

        // 合并走 `reassign`：显式、返回旧 id，让调用方决定记忆怎么迁。
        let old = d
            .reassign("qq", "999888", IdentityKind::User, &main)
            .unwrap();
        assert_eq!(old.as_deref(), Some(alt.as_str()), "应返回旧内部 id 供上层迁移记忆");
        assert_eq!(
            d.resolve("qq", "999888", IdentityKind::User).unwrap(),
            main,
            "合并后小号必须解析到主号"
        );

        // 幂等：再合一次是 no-op
        assert!(d
            .reassign("qq", "999888", IdentityKind::User, &main)
            .unwrap()
            .is_none());

        let aliases = d.aliases_of(&main).unwrap();
        assert_eq!(aliases.len(), 2, "主号名下应有两条别名: {aliases:?}");
        assert!(aliases.iter().all(|a| a.internal_id == main));

        // 旧身份成了孤儿（没有别名指向它）。purge 会清掉它 ——
        // 但在上层把记忆迁完之前**不能**清，所以这一步是显式的。
        assert!(d.get(&alt).unwrap().is_some(), "旧身份仍在");
        assert_eq!(d.purge_orphan_identities().unwrap(), 1);
        assert!(d.get(&alt).unwrap().is_none(), "清理后旧身份消失");
    }

    #[test]
    fn bind_fresh_alias_works_without_reassign() {
        // 没见过的别名用 `bind_to` 就够了 —— 它无歧义，不需要 reassign。
        let d = db();
        let main = d.resolve("qq", "123456", IdentityKind::User).unwrap();
        d.bind_to("qq", "999888", IdentityKind::User, &main).unwrap();
        assert_eq!(
            d.resolve("qq", "999888", IdentityKind::User).unwrap(),
            main
        );
    }

    #[test]
    fn reassign_creates_binding_when_alias_is_new() {
        let d = db();
        let main = d.resolve("qq", "1", IdentityKind::User).unwrap();
        assert!(d
            .reassign("qq", "2", IdentityKind::User, &main)
            .unwrap()
            .is_none());
        assert_eq!(d.alias_count().unwrap(), 2);
    }

    #[test]
    fn reassign_requires_existing_target() {
        let d = db();
        let _ = d.resolve("qq", "1", IdentityKind::User).unwrap();
        assert!(d
            .reassign("qq", "1", IdentityKind::User, "usr_deadbeef")
            .is_err());
        // 被拒绝的改指不该留下痕迹
        assert_eq!(d.alias_count().unwrap(), 1);
    }

    #[test]
    fn bind_across_platforms_works() {
        let d = db();
        let qq = d.resolve("qq", "123456", IdentityKind::User).unwrap();
        d.bind_to("telegram", "98765", IdentityKind::User, &qq)
            .unwrap();
        assert_eq!(
            d.resolve("telegram", "98765", IdentityKind::User).unwrap(),
            qq,
            "跨平台绑定：换平台只改对照表，记忆不动"
        );
    }

    #[test]
    fn bind_to_same_target_is_idempotent() {
        let d = db();
        let main = d.resolve("qq", "1", IdentityKind::User).unwrap();
        d.bind_to("qq", "2", IdentityKind::User, &main).unwrap();
        d.bind_to("qq", "2", IdentityKind::User, &main).unwrap();
        assert_eq!(d.alias_count().unwrap(), 2);
    }

    #[test]
    fn bind_refuses_to_silently_repoint() {
        let d = db();
        let a = d.resolve("qq", "111", IdentityKind::User).unwrap();
        let b = d.resolve("qq", "222", IdentityKind::User).unwrap();
        // 111 已经指向 a，改指 b 必须报错（否则 a 的记忆全归到 b 名下）
        let err = d
            .bind_to("qq", "111", IdentityKind::User, &b)
            .expect_err("改绑必须显式拒绝");
        assert!(err.to_string().contains("已绑定"), "{err}");
        assert_eq!(
            d.resolve("qq", "111", IdentityKind::User).unwrap(),
            a,
            "被拒绝的绑定不该留下痕迹"
        );
    }
    #[test]
    fn bind_requires_existing_internal_id() {
        let d = db();
        assert!(d
            .bind_to("qq", "1", IdentityKind::User, "usr_deadbeef")
            .is_err());
        assert_eq!(d.alias_count().unwrap(), 0);
    }

    #[test]
    fn unbind_reports_presence_and_keeps_identity() {
        let d = db();
        let id = d.resolve("qq", "1", IdentityKind::User).unwrap();
        assert!(d.unbind("qq", "1", IdentityKind::User).unwrap());
        assert!(!d.unbind("qq", "1", IdentityKind::User).unwrap(), "重复解绑报 false");
        assert!(
            d.get(&id).unwrap().is_some(),
            "解绑不该删身份（它名下可能还有记忆）"
        );
        // 解绑后重新解析会新建一个内部 id（旧的那个还留着记忆）
        let again = d.resolve("qq", "1", IdentityKind::User).unwrap();
        assert_ne!(again, id);
    }

    #[test]
    fn aliases_of_is_ordered_and_empty_for_unknown() {
        let d = db();
        assert!(d.aliases_of("usr_nope").unwrap().is_empty());
        let id = d.resolve("qq", "2", IdentityKind::User).unwrap();
        d.bind_to("qq", "1", IdentityKind::User, &id).unwrap();
        d.bind_to("telegram", "1", IdentityKind::User, &id).unwrap();
        let a = d.aliases_of(&id).unwrap();
        assert_eq!(a.len(), 3);
        // 排序：platform ASC → raw_id ASC
        assert_eq!(a[0].platform, "qq");
        assert_eq!(a[0].raw_id, "1");
        assert_eq!(a[1].raw_id, "2");
        assert_eq!(a[2].platform, "telegram");
    }

    // -----------------------------------------------------------------------
    // 并发：resolve 不能造出两个内部 id
    // -----------------------------------------------------------------------

    #[test]
    fn concurrent_resolve_yields_exactly_one_identity() {
        use std::sync::Arc;
        let d = Arc::new(db());
        let handles: Vec<_> = (0..8)
            .map(|_| {
                let d = d.clone();
                std::thread::spawn(move || d.resolve("qq", "777", IdentityKind::User).unwrap())
            })
            .collect();
        let ids: Vec<String> = handles.into_iter().map(|h| h.join().unwrap()).collect();
        let first = ids[0].clone();
        assert!(ids.iter().all(|i| *i == first), "并发解析出了多个内部 id: {ids:?}");
        assert_eq!(d.alias_count().unwrap(), 1);
        assert_eq!(d.count().unwrap(), 1, "不该留下孤儿身份");
    }

    #[test]
    fn survives_reopen_on_disk() {
        let dir = std::env::temp_dir().join(format!("jarvis-ident-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("ident.db");

        let id = {
            let d = SqliteIdentityBackend::open(&path).unwrap();
            d.resolve("qq", "123456", IdentityKind::User).unwrap()
        };

        let d2 = SqliteIdentityBackend::open(&path).unwrap();
        assert_eq!(
            d2.resolve("qq", "123456", IdentityKind::User).unwrap(),
            id,
            "落盘的对照表重开后必须还在"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // 参与关系
    // -----------------------------------------------------------------------

    #[test]
    fn participation_is_idempotent_and_ordered() {
        let d = db();
        assert!(d.groups_of_user("usr_a").unwrap().is_empty(), "没记录就是空");

        d.note_participation("usr_a", "grp_1").unwrap();
        d.note_participation("usr_a", "grp_1").unwrap();
        d.note_participation("usr_a", "grp_2").unwrap();
        let g = d.groups_of_user("usr_a").unwrap();
        assert_eq!(g.len(), 2, "重复记录不该产生重复行: {g:?}");
        assert!(g.contains(&"grp_1".to_string()) && g.contains(&"grp_2".to_string()));

        // 别人的参与关系不该串
        assert!(d.groups_of_user("usr_b").unwrap().is_empty());
    }

    #[test]
    fn participation_rejects_blank_ids() {
        let d = db();
        assert!(d.note_participation("", "grp_1").is_err());
        assert!(d.note_participation("usr_a", "  ").is_err());
        assert!(d.groups_of_user("").is_err());
    }

    #[test]
    fn group_member_count_is_per_group() {
        let d = db();
        d.note_participation("usr_a", "grp_1").unwrap();
        d.note_participation("usr_b", "grp_1").unwrap();
        d.note_participation("usr_a", "grp_2").unwrap();
        assert_eq!(d.group_member_count("grp_1").unwrap(), 2);
        assert_eq!(d.group_member_count("grp_2").unwrap(), 1);
        assert_eq!(d.group_member_count("grp_x").unwrap(), 0);
    }
}

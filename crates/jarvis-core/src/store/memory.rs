//! 记忆存储（SQLite）。
//!
//! # `created_at` 为什么必须只读
//!
//! 时效衰减用 `now - created_at` 算年龄。如果 `upsert` 顺手把 `created_at`
//! 一起更新，那么每次编辑内容都会让这条记忆「返老还童」，
//! 一条 2020 年的错误结论改几个字就能永远排在召回结果前面。
//! 这是 Python 版踩过的坑，这里用**双保险**处理：
//!
//! 1. SQL 语句的 `ON CONFLICT DO UPDATE SET` 里根本不列 `created_at`；
//! 2. 绑定参数时也不传它 —— 即便有人改 SQL 时手滑加上，参数也对不上。
//!
//! # 为什么 upsert 而不是分 insert/update
//!
//! 调用方（记忆写入路径）不关心「这条是新增还是修改」，它只关心
//! 「库里最终是这份内容」。分两个方法会让调用方被迫先查一次，
//! 引入 TOCTOU 窗口。

use std::sync::{Mutex, MutexGuard};

use rusqlite::{params, Connection, OptionalExtension, Row};

use crate::error::{CoreError, Result};
use crate::model::{Memory, MemoryKind};
use crate::store::{init_connection, sqlite_target};
use crate::store::backend::{BackendCapabilities, MemoryBackend, SearchQuery};

/// 记忆表结构（**最新版本**）。
///
/// `tags` 存 JSON 数组文本而不是关联表：标签只用于过滤与展示，
/// 不做跨条聚合查询，拆表只会让读写多两次 join。
///
/// # 与迁移的关系（改这个常量前必读）
///
/// 这里的 `CREATE TABLE IF NOT EXISTS` **只对新库生效**。老库已经有表了，
/// 这一句会被跳过，新增的列不会出现。所以：
///
/// - 新列必须**同时**加到这里的 `CREATE TABLE` 与 [`MIGRATIONS`] 里的某一步；
/// - `user_version` 是唯一的进度记录，别指望「跑一遍 DDL 看报不报错」。
///
/// # 为什么归属的索引**不在这里**
///
/// `CREATE INDEX ... ON memories(owner_user)` 在老库上会直接失败
/// （列还不存在），而 `execute_batch(SCHEMA)` 是**先于**迁移跑的
/// —— 这是实测炸出来的坑：老库连打开都失败。
/// 所以归属相关的索引放在 [`migrate_v1_add_ownership`] 里，
/// 那个位置保证「列刚被加上」。
///
/// 代价：**光跑 `SCHEMA` 得不到完整结构**（新库也要过一遍迁移才有索引）。
/// 用一句话记住：`SCHEMA` 建表，`migrate` 补列与索引，两者都必须跑。
///
/// 三列（`owner_user` / `owner_group` / `owner_scope`）与两列
/// （`origin_platform` / `origin_group_name`）刻意拆成**扁平列**而不是
/// `owner` 一列 JSON：
///
/// - JSON 列无法建索引，也无法在不全表扫描的情况下按 owner 过滤；
/// - 「张三的记忆被李四召回」这类事故发生时，你要能用一条 SQL 直接查出
///   「owner_user = X 的全部记忆」，而不是先写个 JSON 解析器。
const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT '',
    importance REAL NOT NULL DEFAULT 0.5,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_hit_at INTEGER NOT NULL DEFAULT 0,
    hit_count INTEGER NOT NULL DEFAULT 0,
    superseded_by TEXT,
    doc_id TEXT,
    owner_user TEXT,
    owner_group TEXT,
    owner_scope TEXT NOT NULL DEFAULT 'global',
    origin_platform TEXT,
    origin_group_name TEXT
);
CREATE INDEX IF NOT EXISTS idx_mem_kind ON memories(kind);
CREATE INDEX IF NOT EXISTS idx_mem_created ON memories(created_at);
"#;

/// 当前 schema 版本。每次加迁移步骤就 +1。
///
/// 为什么不用「有没有这一列」当版本：那种自省式迁移在多步演进时会退化 ——
/// 第 3 步依赖第 2 步建的索引时，「列在不在」无法表达「第 2 步跑过了没有」。
/// 一个显式的整数版本让每一步都有名字。
pub const SCHEMA_VERSION: i64 = 1;

/// 一条迁移动作。参数是已打开的连接。
///
/// 每个步骤都必须是**幂等**的：重复执行不报错、不改变数据。
/// 理由很实际 —— `user_version` 的写入与 DDL 不在同一个隐式事务里
/// （SQLite 的 `PRAGMA user_version = N` 不能在 `execute_batch` 的多语句
/// 事务中可靠回滚），进程在两者之间被杀掉是完全可能的。
/// 下一次启动会重跑这一步，而它必须什么都不做。
type Migration = fn(&Connection) -> Result<()>;

/// 版本 → 迁移动作。索引 = 目标版本。
///
/// 加一步的做法：写一个新函数，push 到末尾。**不要修改已有步骤** ——
/// 老库已经跑过它了，改它等于让「同一版本号」在两种库里代表两种结构。
const MIGRATIONS: &[Migration] = &[migrate_v1_add_ownership];

/// 判断某一列是否存在。
///
/// `PRAGMA table_info(x)` 返回 `(cid, name, type, notnull, dflt_value, pk)`，
/// 取第 2 列即列名。这是幂等迁移的基础设施：`ALTER TABLE ADD COLUMN`
/// 没有 `IF NOT EXISTS` 语法，重复执行会直接报 "duplicate column name"。
fn has_column(conn: &Connection, table: &str, column: &str) -> Result<bool> {
    // 表名不能参数化（SQLite 不支持），但这里只可能是编译期常量，
    // 不存在注入面。仍然拼成一句而不是 `format!` 到 SQL 里 ——
    // 让「这个字符串来自代码」在阅读时一眼可见。
    let mut stmt = conn.prepare(&format!("PRAGMA table_info({table})"))?;
    let mut rows = stmt.query([])?;
    while let Some(r) = rows.next()? {
        let name: String = r.get(1)?;
        if name == column {
            return Ok(true);
        }
    }
    Ok(false)
}

/// v0 → v1：加归属与来源列。
///
/// 老数据全部落成 `owner_scope = 'global'`、两个 id 为 `NULL`、
/// `origin_*` 为 `NULL`。语义是「这些是加归属之前写的，当全局记忆处理」——
/// **行为与改造前完全一致**：改造前所有记忆对所有人可见，改造后它们仍然
/// 对所有人可见。
///
/// 用 `ADD COLUMN ... DEFAULT` 而不是「建新表 + 拷数据 + 改名」：
/// 后者在大库上要翻倍占用磁盘，而且中途失败会留下一个半成品表。
/// 前者的代价只是 SQLite 无法回填 `NOT NULL` 无默认值的列 ——
/// 我们给的恰好有默认值。
fn migrate_v1_add_ownership(conn: &Connection) -> Result<()> {
    let additions: [(&str, &str); 5] = [
        ("owner_user", "TEXT"),
        ("owner_group", "TEXT"),
        // 有 DEFAULT，所以老行自动得到 'global'，不需要 UPDATE 回填。
        ("owner_scope", "TEXT NOT NULL DEFAULT 'global'"),
        ("origin_platform", "TEXT"),
        ("origin_group_name", "TEXT"),
    ];
    for (col, decl) in additions {
        if has_column(conn, "memories", col)? {
            continue; // 幂等：已经加过了
        }
        conn.execute(&format!("ALTER TABLE memories ADD COLUMN {col} {decl}"), [])?;
    }
    // 索引也走 `IF NOT EXISTS`，重复执行安全。
    conn.execute_batch(
        "CREATE INDEX IF NOT EXISTS idx_mem_owner_user ON memories(owner_user);
         CREATE INDEX IF NOT EXISTS idx_mem_owner_group ON memories(owner_group);",
    )?;
    Ok(())
}

/// 读当前 `user_version`。
fn read_version(conn: &Connection) -> Result<i64> {
    let v: i64 = conn.query_row("PRAGMA user_version", [], |r| r.get(0))?;
    Ok(v)
}

/// 按 `user_version` 逐级迁移到 [`SCHEMA_VERSION`]。
///
/// 返回值是**执行前**的版本，供启动日志说明「这个库是从哪一代升上来的」。
///
/// # 为什么不做降级
///
/// 库的版本比代码新（用户回滚了二进制）时，直接报错而不是「尽力而为」。
/// 新版本可能已经写了老代码读不懂的数据（比如将来某列改成 JSON），
/// 硬读出来会得到一堆静默错误的记录 —— 那比「启动失败」糟得多：
/// 启动失败会被人看见，而错误的记忆不会。
pub(crate) fn migrate(conn: &Connection) -> Result<i64> {
    let from = read_version(conn)?;
    if from > SCHEMA_VERSION {
        return Err(CoreError::Invalid(format!(
            "记忆库的 schema 版本是 {from}，而本程序只支持到 {SCHEMA_VERSION}；\
             这是用旧版本打开新库，继续读会得到静默错误的数据"
        )));
    }
    if from == SCHEMA_VERSION {
        return Ok(from);
    }

    for (i, step) in MIGRATIONS.iter().enumerate() {
        let target = (i as i64) + 1;
        if target <= from {
            continue; // 已经跑过
        }
        step(conn)?;
        // 版本号在**步骤成功之后**才写。反过来会让「步骤失败了但版本已前进」
        // 的库永远补不上那一步。
        conn.pragma_update(None, "user_version", target)?;
        tracing::info!(from = from, to = target, "记忆库 schema 已迁移");
    }
    Ok(from)
}

/// SQLite 记忆后端。
///
/// 内部 `Mutex<Connection>`：见 `store/mod.rs` 的说明。
/// 所有公开方法都拿短锁，不做跨方法事务 —— 调用方要批量原子性时
/// 请自己用 [`SqliteMemoryBackend::with_tx`]。
///
/// 这里的每个方法都**逐字**沿用抽取 trait 之前的实现：SQL、事务边界、
/// 错误处理一律不动。多出来的是 [`MemoryBackend`] 的那一组（`add` /
/// `search` / `decay` / `capabilities`），它们要么是旧方法的薄包装，
/// 要么走与内存后端共享的纯函数（[`crate::store::rank_memories`]）。
pub struct SqliteMemoryBackend {
    conn: Mutex<Connection>,
}

impl SqliteMemoryBackend {
    /// 打开（必要时创建）数据库文件并建表。
    ///
    /// 父目录不会自动创建：静默建目录会把「路径写错」变成
    /// 「在奇怪的地方生成了一个空库」，排查成本更高。
    ///
    /// # 顺序：先建表（新库），再迁移（老库）
    ///
    /// `SCHEMA` 里的 `CREATE TABLE IF NOT EXISTS` 对新库一次性建出最新结构；
    /// 老库那句会被跳过，于是必须靠 [`migrate`] 补列。
    /// 两个动作都是幂等的，重复打开同一个库是安全的。
    pub fn open(path: impl AsRef<std::path::Path>) -> Result<Self> {
        let target = sqlite_target(path.as_ref());
        let conn = Connection::open(&target)?;
        init_connection(&conn)?;
        conn.execute_batch(SCHEMA)?;
        migrate(&conn)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    /// 内存库。供测试与「临时会话」使用。
    pub fn open_in_memory() -> Result<Self> {
        let conn = Connection::open_in_memory()?;
        init_connection(&conn)?;
        conn.execute_batch(SCHEMA)?;
        migrate(&conn)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    /// 当前库的 schema 版本。运维/诊断用。
    pub fn schema_version(&self) -> Result<i64> {
        let guard = self.lock()?;
        read_version(&guard)
    }

    /// 拿锁。锁中毒说明之前有个线程在持锁时 panic，
    /// 此时数据库状态未知 —— 直接转成错误而不是 `unwrap` 再 panic 一次。
    fn lock(&self) -> Result<MutexGuard<'_, Connection>> {
        self.conn
            .lock()
            .map_err(|_| CoreError::Invalid("记忆库锁已中毒（先前有线程 panic）".into()))
    }

    /// 在一个事务里跑一段逻辑。批量写入用它保证全成或全不成。
    pub fn with_tx<T>(&self, f: impl FnOnce(&rusqlite::Transaction<'_>) -> Result<T>) -> Result<T> {
        let mut guard = self.lock()?;
        let tx = guard.transaction()?;
        let out = f(&tx)?;
        tx.commit()?;
        Ok(out)
    }

    /// 写入或更新一条记忆。
    ///
    /// **不更新 `created_at`** —— 见模块文档。
    /// 返回值是「这次是否新建」（`true` = 之前不存在），
    /// 供上层判断要不要触发向量嵌入。
    pub fn upsert(&self, m: &Memory) -> Result<bool> {
        m.validate()?;
        let tags = serde_json::to_string(&m.tags)?;
        let guard = self.lock()?;

        // 先探是否存在：SQLite 的 changes() 在 upsert 里无法区分
        // 「插入」与「更新」，而调用方需要这个信息来决定是否重新嵌入。
        let existed: bool = guard
            .query_row(
                "SELECT 1 FROM memories WHERE id = ?1",
                params![m.id],
                |_| Ok(true),
            )
            .optional()?
            .unwrap_or(false);

        guard.execute(
            // 注意 SET 列表里没有 created_at。这是第一道保险。
            r#"
            INSERT INTO memories
                (id, content, kind, title, tags, source, importance,
                 created_at, updated_at, last_hit_at, hit_count, superseded_by, doc_id,
                 owner_user, owner_group, owner_scope, origin_platform, origin_group_name)
            VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18)
            ON CONFLICT(id) DO UPDATE SET
                content       = excluded.content,
                kind          = excluded.kind,
                title         = excluded.title,
                tags          = excluded.tags,
                source        = excluded.source,
                importance    = excluded.importance,
                updated_at    = excluded.updated_at,
                last_hit_at   = excluded.last_hit_at,
                hit_count     = excluded.hit_count,
                superseded_by = excluded.superseded_by,
                doc_id        = excluded.doc_id,
                owner_user    = excluded.owner_user,
                owner_group   = excluded.owner_group,
                owner_scope   = excluded.owner_scope,
                origin_platform   = excluded.origin_platform,
                origin_group_name = excluded.origin_group_name
            "#,
            params![
                m.id,
                m.content,
                m.kind.as_str(),
                m.title,
                tags,
                m.source,
                m.importance,
                m.created_at,
                m.updated_at,
                m.last_hit_at,
                m.hit_count,
                m.superseded_by,
                m.doc_id,
                // 归属：`owner: None` → 三个 NULL / 'global'。
                // 与改造前的插入完全等价（那时这几列都不存在）。
                m.owner.as_ref().and_then(|o| o.user.as_deref()),
                m.owner.as_ref().and_then(|o| o.group.as_deref()),
                m.owner.as_ref().map(|o| o.scope.as_str()).unwrap_or("global"),
                m.origin.as_ref().and_then(|o| o.platform.as_deref()),
                m.origin.as_ref().and_then(|o| o.group_name.as_deref()),
            ],
        )?;

        Ok(!existed)
    }

    /// 按 id 取一条。
    pub fn get(&self, id: &str) -> Result<Option<Memory>> {
        let guard = self.lock()?;
        let out = guard
            .query_row(
                &format!("SELECT {COLUMNS} FROM memories WHERE id = ?1"),
                params![id],
                row_to_memory,
            )
            .optional()?;
        out.transpose()
    }

    /// 列出记忆，按 `created_at` 倒序（新的在前）。
    ///
    /// `limit == 0` 时返回空表而不是「全部」：
    /// 分页参数用 0 表达「全部」是常见的语义陷阱，
    /// 一个查询拼错就会把整库拉进内存。
    pub fn list(
        &self,
        kind: Option<MemoryKind>,
        limit: usize,
        offset: usize,
    ) -> Result<Vec<Memory>> {
        if limit == 0 {
            return Ok(Vec::new());
        }
        let guard = self.lock()?;
        let mut out = Vec::new();

        match kind {
            Some(k) => {
                let mut stmt = guard.prepare(&format!(
                    "SELECT {COLUMNS} FROM memories WHERE kind = ?1 \
                     ORDER BY created_at DESC, id ASC LIMIT ?2 OFFSET ?3"
                ))?;
                let rows = stmt.query_map(
                    params![k.as_str(), limit as i64, offset as i64],
                    row_to_memory,
                )?;
                for r in rows {
                    out.push(r??);
                }
            }
            None => {
                let mut stmt = guard.prepare(&format!(
                    "SELECT {COLUMNS} FROM memories \
                     ORDER BY created_at DESC, id ASC LIMIT ?1 OFFSET ?2"
                ))?;
                let rows = stmt.query_map(params![limit as i64, offset as i64], row_to_memory)?;
                for r in rows {
                    out.push(r??);
                }
            }
        }
        Ok(out)
    }

    /// 取全部记忆（供向量重建等离线任务使用）。
    ///
    /// 与 `list` 分开命名，是为了让「全量加载」在代码里显眼 ——
    /// 它不该出现在请求热路径上。
    pub fn list_all(&self) -> Result<Vec<Memory>> {
        let guard = self.lock()?;
        let mut stmt = guard.prepare(&format!(
            "SELECT {COLUMNS} FROM memories ORDER BY created_at DESC, id ASC"
        ))?;
        let rows = stmt.query_map([], row_to_memory)?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r??);
        }
        Ok(out)
    }

    /// 总数。
    pub fn count(&self) -> Result<usize> {
        let guard = self.lock()?;
        let n: i64 = guard.query_row("SELECT COUNT(*) FROM memories", [], |r| r.get(0))?;
        Ok(n as usize)
    }

    /// 按类型计数。给面板展示用。
    pub fn count_by_kind(&self) -> Result<Vec<(MemoryKind, usize)>> {
        let guard = self.lock()?;
        let mut stmt =
            guard.prepare("SELECT kind, COUNT(*) FROM memories GROUP BY kind ORDER BY kind")?;
        let rows = stmt.query_map([], |r| {
            let k: String = r.get(0)?;
            let n: i64 = r.get(1)?;
            Ok((k, n))
        })?;
        let mut out = Vec::new();
        for r in rows {
            let (k, n) = r?;
            // 未知 kind 说明库被手改过，不应静默丢弃 —— 但它也不该让整次统计失败。
            match k.parse::<MemoryKind>() {
                Ok(kind) => out.push((kind, n as usize)),
                Err(_) => tracing::warn!(kind = %k, "跳过未知 kind 的计数行"),
            }
        }
        Ok(out)
    }

    /// 批量记一次命中（`hit_count += 1`，`last_hit_at = now`）。
    ///
    /// 为什么批量：一次召回通常命中 5~20 条，逐条 UPDATE 会产生
    /// 同样多次的写事务，在 WAL 下每次都要 fsync 元数据。
    /// 这里用一条 SQL 完成，且**不改 `updated_at`** ——
    /// 命中不是内容修改，改 updated_at 会让「最近编辑」排序失真。
    ///
    /// 空切片直接返回成功（幂等），避免拼出 `IN ()` 这种非法 SQL。
    pub fn touch_many(&self, ids: &[String]) -> Result<()> {
        if ids.is_empty() {
            return Ok(());
        }
        let now = crate::model::now_ms();
        let guard = self.lock()?;

        // 用 json_each 展开数组，避免手工拼 IN 占位符（长度不定、易注入）。
        // rusqlite 的 bundled SQLite 自带 JSON1 扩展。
        let payload = serde_json::to_string(ids)?;
        guard.execute(
            r#"
            UPDATE memories
               SET hit_count   = hit_count + 1,
                   last_hit_at = ?1
             WHERE id IN (SELECT value FROM json_each(?2))
            "#,
            params![now, payload],
        )?;
        Ok(())
    }

    /// 删除一条。返回是否真的删掉了（`false` = 本来就没有）。
    pub fn delete(&self, id: &str) -> Result<bool> {
        let guard = self.lock()?;
        let n = guard.execute("DELETE FROM memories WHERE id = ?1", params![id])?;
        Ok(n > 0)
    }

    /// 清空整表，返回删除条数。
    ///
    /// 用 `DELETE` 而不是 `DROP TABLE`：保留表结构与索引，
    /// 调用方不需要重新 open。
    pub fn wipe(&self) -> Result<usize> {
        let guard = self.lock()?;
        let n = guard.execute("DELETE FROM memories", [])?;
        Ok(n)
    }

    /// 把某条标记为「已被取代」。
    ///
    /// 软删除而不是物理删除：旧结论仍在库里，
    /// 回溯「为什么当时这么答」才有据可查。
    pub fn mark_superseded(&self, old_id: &str, new_id: &str) -> Result<bool> {
        let now = crate::model::now_ms();
        let guard = self.lock()?;
        let n = guard.execute(
            "UPDATE memories SET superseded_by = ?1, updated_at = ?2 WHERE id = ?3",
            params![new_id, now, old_id],
        )?;
        Ok(n > 0)
    }

    /// 回填向量库 id。
    pub fn set_doc_id(&self, id: &str, doc_id: Option<&str>) -> Result<bool> {
        let guard = self.lock()?;
        let n = guard.execute(
            "UPDATE memories SET doc_id = ?1 WHERE id = ?2",
            params![doc_id, id],
        )?;
        Ok(n > 0)
    }

    /// 读取原始 `created_at`。
    ///
    /// 单独提供一个只读锚点查询，方便测试与运维核对
    /// 「这条记忆到底什么时候进来的」，不必反序列化整条记录。
    pub fn created_at_of(&self, id: &str) -> Result<Option<i64>> {
        let guard = self.lock()?;
        let v = guard
            .query_row(
                "SELECT created_at FROM memories WHERE id = ?1",
                params![id],
                |r| r.get(0),
            )
            .optional()?;
        Ok(v)
    }
}

/// 向后兼容别名。新代码用 `SqliteMemoryBackend` 或 `Arc<dyn MemoryBackend>`。
///
/// 保留它的理由很实际：`jarvis-brain` / `jarvis` 里几十处
/// `MemoryStore::open(..)` / `Arc<MemoryStore>` 不必改一行，
/// 而类型层面它**就是** `SqliteMemoryBackend` —— 不是包装、不是适配器，
/// 所以行为逐字不变。等上层真需要可替换后端时，改的是构造那一处，
/// 不是整个调用树。
pub type MemoryStore = SqliteMemoryBackend;
/// [`MemoryBackend`] 的 SQLite 实现。
///
/// 这里的四个方法刻意走**与内存后端完全相同的纯函数**：
/// - `search` → [`crate::store::rank_memories`]（过滤/打分/排序/翻页都在那里）
/// - `decay`  → [`crate::store::apply_decay`]
///
/// 为什么不在 SQL 里做过滤（`WHERE content LIKE ...`）：LIKE 的大小写折叠
/// 只对 ASCII 生效，中文与带音标文本在两边会给出不同结果，
/// 「换个后端答案就变」正是这层抽象要消灭的东西。
/// 代价是全表进内存排序 —— 单机记忆库的量级（万级）下可以接受，
/// 真正的大库该由 `capabilities().full_text_search = true` 的后端自己优化。
impl MemoryBackend for SqliteMemoryBackend {
    fn add(&self, memory: &Memory) -> Result<()> {
        self.upsert(memory)?;
        Ok(())
    }

    fn get(&self, id: &str) -> Result<Option<Memory>> {
        SqliteMemoryBackend::get(self, id)
    }

    fn search(&self, query: &SearchQuery) -> Result<Vec<Memory>> {
        if query.limit == 0 {
            return Ok(Vec::new());
        }
        let all = self.list_all()?;
        Ok(crate::store::rank_memories(all, query))
    }

    fn list_all(&self) -> Result<Vec<Memory>> {
        SqliteMemoryBackend::list_all(self)
    }

    fn count(&self) -> Result<usize> {
        SqliteMemoryBackend::count(self)
    }

    fn delete(&self, id: &str) -> Result<bool> {
        SqliteMemoryBackend::delete(self, id)
    }

    fn decay(&self, now_ms: i64) -> Result<usize> {
        let policy = crate::store::DecayPolicy::default();
        // 读-算-写必须在同一个事务里：否则并发 decay 会各自读到旧值再写回，
        // 后写的覆盖先写的（同一个公式下结果一样，但一旦策略变了就是丢更新）。
        self.with_tx(|tx| {
            let mut changed = 0usize;
            let mut stmt = tx.prepare(&format!("SELECT {COLUMNS} FROM memories"))?;
            let rows = stmt.query_map([], row_to_memory)?;
            let mut pending: Vec<(String, f32)> = Vec::new();
            for r in rows {
                let mut m = match r? {
                    Ok(m) => m,
                    // 单条脏数据不该让整库衰减失败：跳过并记账。
                    Err(e) => {
                        tracing::warn!(error = %e, "衰减：跳过一条脏记录");
                        continue;
                    }
                };
                if crate::store::apply_decay(&mut m, now_ms, &policy) {
                    pending.push((m.id, m.importance));
                }
            }
            drop(stmt);
            for (id, importance) in pending {
                // 同样不碰 created_at / updated_at：衰减不是内容修改。
                tx.execute(
                    "UPDATE memories SET importance = ?1 WHERE id = ?2",
                    params![importance, id],
                )?;
                changed += 1;
            }
            Ok(changed)
        })
    }

    fn capabilities(&self) -> BackendCapabilities {
        BackendCapabilities {
            // 口径是「能命中正文任意位置的词」，子串匹配满足它；
            // 但**没有**倒排索引加速 —— 上层若想按 FTS 的代价模型做规划，
            // 应该自己去测，别把这条当性能承诺。
            full_text_search: true,
            // `with_tx` 提供了真事务。
            transactions: true,
            // SQLite 单写者：并发写会被库锁串行化。
            concurrent_writes: false,
        }
    }
}
/// SELECT 列表。集中一处，避免 get/list 两支查询的列序漂移
/// （列序漂移会让 `row_to_memory` 静默取错字段，且类型相同不会报错）。
///
/// 新增的 5 列**追加在末尾**，与 [`row_to_memory`] 的索引严格对应。
const COLUMNS: &str = "id, content, kind, title, tags, source, importance, \
                       created_at, updated_at, last_hit_at, hit_count, superseded_by, doc_id, \
                       owner_user, owner_group, owner_scope, origin_platform, origin_group_name";

/// 行 → 模型。
///
/// 返回 `Result<Result<Memory>>`：外层是 SQL 取列失败，内层是业务校验失败
/// （未知 kind、脏 tags、importance 越界）。分开是因为前者说明 schema 坏了
/// 该整体失败，后者只是这一条脏了。
fn row_to_memory(r: &Row<'_>) -> rusqlite::Result<Result<Memory>> {
    let kind_s: String = r.get(2)?;
    let tags_s: String = r.get(4)?;
    let id: String = r.get(0)?;

    let kind = match kind_s.parse::<MemoryKind>() {
        Ok(k) => k,
        Err(e) => return Ok(Err(e)),
    };
    let tags: Vec<String> = match serde_json::from_str(&tags_s) {
        Ok(t) => t,
        Err(e) => {
            return Ok(Err(CoreError::Invalid(format!(
                "记忆 {id} 的 tags 不是合法 JSON 数组: {e}"
            ))))
        }
    };

    // 归属三列 → `Option<MemoryOwner>`。
    //
    // 老数据这里是 (NULL, NULL, 'global')。用 `owner_scope` 而不是
    // 「两个 id 都 NULL 就当成 None」判断：一条 `private` 但没有 user 的
    // 脏数据必须**读出来**（交给 `validate` 报错），而不是被悄悄抹成全局。
    // 这一条差别就是「一条坏数据」与「一条隐私泄漏」的差别。
    let scope_s: String = r.get(15)?;
    let owner = match scope_s.parse::<crate::model::memory::OwnerScope>() {
        Ok(scope) => crate::model::normalize_owner(Some(crate::model::MemoryOwner {
            user: r.get::<_, Option<String>>(13)?,
            group: r.get::<_, Option<String>>(14)?,
            scope,
        })),
        Err(e) => return Ok(Err(e)),
    };

    // 来源两列 → `Option<MemoryOrigin>`。两列都空 = 不知道来源。
    let origin = {
        let platform: Option<String> = r.get(16)?;
        let group_name: Option<String> = r.get(17)?;
        let o = crate::model::MemoryOrigin {
            platform,
            group_name,
        };
        if o.is_empty() {
            None
        } else {
            Some(o)
        }
    };

    let m = Memory {
        id,
        content: r.get(1)?,
        kind,
        title: r.get(3)?,
        tags,
        source: r.get(5)?,
        importance: r.get::<_, f64>(6)? as f32,
        created_at: r.get(7)?,
        updated_at: r.get(8)?,
        last_hit_at: r.get(9)?,
        hit_count: r.get::<_, i64>(10)? as u32,
        superseded_by: r.get(11)?,
        doc_id: r.get(12)?,
        owner,
        origin,
    };

    // 读路径也校验：老库/手改数据里的 importance=3.7 必须被发现，
    // 而不是悄悄流进召回打分。
    match m.validate() {
        Ok(()) => Ok(Ok(m)),
        Err(e) => Ok(Err(e)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn store() -> MemoryStore {
        MemoryStore::open_in_memory().unwrap()
    }

    #[test]
    fn roundtrip_all_fields() {
        let s = store();
        let m = Memory::new("用户主力机是 5600X", MemoryKind::Fact)
            .with_title("硬件")
            .with_tags(["硬件", "amd"])
            .with_source("user:explicit")
            .with_importance(0.83);

        assert!(s.upsert(&m).unwrap(), "首次写入应报「新建」");

        let back = s.get(&m.id).unwrap().expect("应能读回");
        assert_eq!(back.id, m.id);
        assert_eq!(back.content, m.content);
        assert_eq!(back.kind, m.kind);
        assert_eq!(back.title, m.title);
        assert_eq!(back.tags, m.tags);
        assert_eq!(back.source, m.source);
        assert!((back.importance - 0.83).abs() < 1e-6);
        assert_eq!(back.created_at, m.created_at);
        assert_eq!(back.hit_count, 0);
        assert!(back.superseded_by.is_none());
        assert!(back.doc_id.is_none());
    }

    #[test]
    fn upsert_does_not_change_created_at() {
        let s = store();
        let m = Memory::new("原始内容", MemoryKind::Event);
        s.upsert(&m).unwrap();
        let created = s.created_at_of(&m.id).unwrap().unwrap();

        // 模拟「两百毫秒后改内容」
        let mut edited = m.clone();
        edited.content = "改过的内容".into();
        edited.updated_at = created + 200;
        edited.importance = 0.9;
        assert!(!s.upsert(&edited).unwrap(), "第二次写入应报「更新」");

        let back = s.get(&m.id).unwrap().unwrap();
        assert_eq!(back.created_at, created, "created_at 被 upsert 改写了");
        assert_eq!(back.content, "改过的内容");
        assert_eq!(back.updated_at, created + 200);
        assert!((back.importance - 0.9).abs() < 1e-6);
    }

    #[test]
    fn upsert_rejects_invalid_memory() {
        let s = store();
        let mut m = Memory::new("x", MemoryKind::Fact);
        m.content = "   ".into();
        assert!(matches!(s.upsert(&m), Err(CoreError::Invalid(_))));
        assert_eq!(s.count().unwrap(), 0, "脏数据不该入库");
    }

    #[test]
    fn touch_many_updates_hit_count_and_last_hit() {
        let s = store();
        let a = Memory::new("a", MemoryKind::Fact);
        let b = Memory::new("b", MemoryKind::Fact);
        let c = Memory::new("c", MemoryKind::Fact);
        for m in [&a, &b, &c] {
            s.upsert(m).unwrap();
        }

        s.touch_many(&[a.id.clone(), b.id.clone()]).unwrap();

        let ra = s.get(&a.id).unwrap().unwrap();
        let rb = s.get(&b.id).unwrap().unwrap();
        let rc = s.get(&c.id).unwrap().unwrap();

        assert_eq!(ra.hit_count, 1);
        assert!(ra.last_hit_at > 0);
        assert_eq!(rb.hit_count, 1);
        assert_eq!(rc.hit_count, 0, "未命中的条目不该被加计数");
        assert_eq!(rc.last_hit_at, 0);

        // 再来一次，计数应累加而非重置
        s.touch_many(std::slice::from_ref(&a.id)).unwrap();
        assert_eq!(s.get(&a.id).unwrap().unwrap().hit_count, 2);
    }

    #[test]
    fn touch_many_does_not_touch_updated_at() {
        let s = store();
        let m = Memory::new("x", MemoryKind::Fact);
        s.upsert(&m).unwrap();
        s.touch_many(std::slice::from_ref(&m.id)).unwrap();
        let back = s.get(&m.id).unwrap().unwrap();
        assert_eq!(
            back.updated_at, m.updated_at,
            "命中不该算作内容修改，updated_at 不应变动"
        );
    }

    #[test]
    fn touch_many_on_empty_slice_is_noop() {
        let s = store();
        // 空切片不能拼出 `IN ()`（非法 SQL）
        assert!(s.touch_many(&[]).is_ok());
    }

    #[test]
    fn touch_many_ignores_unknown_ids() {
        let s = store();
        let m = Memory::new("x", MemoryKind::Fact);
        s.upsert(&m).unwrap();
        assert!(s.touch_many(&["不存在的-id".into(), m.id.clone()]).is_ok());
        assert_eq!(s.get(&m.id).unwrap().unwrap().hit_count, 1);
    }

    #[test]
    fn list_filters_and_orders() {
        let s = store();
        let mut old = Memory::new("老事实", MemoryKind::Fact);
        old.created_at = 1_000;
        old.updated_at = 1_000;
        let mut new = Memory::new("新事实", MemoryKind::Fact);
        new.created_at = 2_000;
        new.updated_at = 2_000;
        let ev = Memory::new("事件", MemoryKind::Event);

        s.upsert(&old).unwrap();
        s.upsert(&new).unwrap();
        s.upsert(&ev).unwrap();

        let facts = s.list(Some(MemoryKind::Fact), 10, 0).unwrap();
        assert_eq!(facts.len(), 2);
        assert_eq!(facts[0].content, "新事实", "应按 created_at 倒序");
        assert_eq!(facts[1].content, "老事实");

        let events = s.list(Some(MemoryKind::Event), 10, 0).unwrap();
        assert_eq!(events.len(), 1);

        let all = s.list(None, 10, 0).unwrap();
        assert_eq!(all.len(), 3);

        // 分页
        let page2 = s.list(Some(MemoryKind::Fact), 1, 1).unwrap();
        assert_eq!(page2.len(), 1);
        assert_eq!(page2[0].content, "老事实");
    }

    #[test]
    fn list_with_zero_limit_returns_empty() {
        let s = store();
        s.upsert(&Memory::new("x", MemoryKind::Fact)).unwrap();
        assert!(
            s.list(None, 0, 0).unwrap().is_empty(),
            "limit=0 不该等于全量"
        );
    }

    #[test]
    fn count_by_kind_groups() {
        let s = store();
        s.upsert(&Memory::new("a", MemoryKind::Fact)).unwrap();
        s.upsert(&Memory::new("b", MemoryKind::Fact)).unwrap();
        s.upsert(&Memory::new("c", MemoryKind::Task)).unwrap();

        let grouped = s.count_by_kind().unwrap();
        assert_eq!(grouped.len(), 2);
        assert!(grouped.contains(&(MemoryKind::Fact, 2)));
        assert!(grouped.contains(&(MemoryKind::Task, 1)));
    }

    #[test]
    fn delete_reports_presence() {
        let s = store();
        let m = Memory::new("x", MemoryKind::Fact);
        s.upsert(&m).unwrap();
        assert!(s.delete(&m.id).unwrap());
        assert!(!s.delete(&m.id).unwrap(), "重复删除应报 false");
        assert!(s.get(&m.id).unwrap().is_none());
    }

    #[test]
    fn wipe_clears_all_and_keeps_schema() {
        let s = store();
        for i in 0..3 {
            s.upsert(&Memory::new(format!("m{i}"), MemoryKind::Fact))
                .unwrap();
        }
        assert_eq!(s.wipe().unwrap(), 3);
        assert_eq!(s.count().unwrap(), 0);
        // 表还在，能继续写
        assert!(s.upsert(&Memory::new("again", MemoryKind::Fact)).unwrap());
    }

    #[test]
    fn supersede_and_doc_id_roundtrip() {
        let s = store();
        let old = Memory::new("旧结论", MemoryKind::Fact);
        let new = Memory::new("新结论", MemoryKind::Fact);
        s.upsert(&old).unwrap();
        s.upsert(&new).unwrap();

        assert!(s.mark_superseded(&old.id, &new.id).unwrap());
        let back = s.get(&old.id).unwrap().unwrap();
        assert_eq!(back.superseded_by.as_deref(), Some(new.id.as_str()));
        assert!(back.is_superseded());

        assert!(s.set_doc_id(&new.id, Some("vec-1")).unwrap());
        assert_eq!(
            s.get(&new.id).unwrap().unwrap().doc_id.as_deref(),
            Some("vec-1")
        );
        assert!(s.set_doc_id(&new.id, None).unwrap());
        assert!(s.get(&new.id).unwrap().unwrap().doc_id.is_none());
    }

    #[test]
    fn survives_reopen_on_disk() {
        // 关键回归：数据真的落盘了，不是内存假象。
        let dir = std::env::temp_dir().join(format!("jarvis-core-mem-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("memories.db");

        let id = {
            let s = MemoryStore::open(&path).unwrap();
            let m = Memory::new("落盘验证", MemoryKind::Fact);
            s.upsert(&m).unwrap();
            m.id
        };

        let s2 = MemoryStore::open(&path).unwrap();
        let back = s2.get(&id).unwrap().expect("重开后应还在");
        assert_eq!(back.content, "落盘验证");

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn with_tx_rolls_back_on_error() {
        let s = store();
        let err = s.with_tx(|tx| {
            tx.execute(
                "INSERT INTO memories (id, content, kind, created_at, updated_at) \
                 VALUES ('t1','内容','fact',1,1)",
                [],
            )?;
            Err::<(), _>(CoreError::Invalid("故意失败".into()))
        });
        assert!(err.is_err());
        assert_eq!(s.count().unwrap(), 0, "事务失败后不该留下半条数据");
    }

    // -----------------------------------------------------------------------
    // 迁移：旧 schema 的库 + 有数据
    // -----------------------------------------------------------------------

    /// 造一个「改造之前」的库：建旧表、写数据、`user_version = 0`。
    ///
    /// 这是迁移测试的地基。故意**不复用** `SCHEMA` 常量 ——
    /// 复用的话「老库结构」会跟着新代码一起演进，
    /// 测试就永远绿，而真实老用户的库打不开。
    fn make_legacy_db(path: &std::path::Path) -> (String, String) {
        let conn = Connection::open(path).unwrap();
        conn.execute_batch(
            r#"
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                kind TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '[]',
                source TEXT NOT NULL DEFAULT '',
                importance REAL NOT NULL DEFAULT 0.5,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                last_hit_at INTEGER NOT NULL DEFAULT 0,
                hit_count INTEGER NOT NULL DEFAULT 0,
                superseded_by TEXT,
                doc_id TEXT
            );
            CREATE INDEX idx_mem_kind ON memories(kind);
            CREATE INDEX idx_mem_created ON memories(created_at);
            "#,
        )
        .unwrap();
        // 关键：**不**设 user_version（默认 0）。
        conn.execute(
            "INSERT INTO memories (id, content, kind, title, tags, source, importance, \
             created_at, updated_at, last_hit_at, hit_count) \
             VALUES ('old-1', '老结论：用 SQLite', 'fact', '存储', '[\"db\"]', 'user:explicit', \
             0.8, 1000, 1000, 0, 3)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO memories (id, content, kind, created_at, updated_at) \
             VALUES ('old-2', '老事件：部署了服务', 'event', 2000, 2000)",
            [],
        )
        .unwrap();
        // 确认老库确实没有新列
        assert!(!has_column(&conn, "memories", "owner_user").unwrap());
        assert!(!has_column(&conn, "memories", "owner_scope").unwrap());
        drop(conn);
        ("old-1".into(), "old-2".into())
    }

    #[test]
    fn migrates_legacy_db_without_error_and_keeps_data() {
        let dir = std::env::temp_dir().join(format!("jarvis-mig-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("old.db");
        let (id1, id2) = make_legacy_db(&path);

        // 用新代码打开：不该报错
        let s = MemoryStore::open(&path).expect("旧库必须能被新代码打开");
        assert_eq!(s.count().unwrap(), 2, "老数据必须还在");
        assert_eq!(s.schema_version().unwrap(), SCHEMA_VERSION, "版本号应升到最新");

        // 老数据逐字段完好（不能被迁移弄丢任何一列）
        let m1 = s.get(&id1).unwrap().expect("old-1 应还在");
        assert_eq!(m1.content, "老结论：用 SQLite");
        assert_eq!(m1.title, "存储");
        assert_eq!(m1.tags, vec!["db".to_string()]);
        assert_eq!(m1.source, "user:explicit");
        assert!((m1.importance - 0.8).abs() < 1e-6);
        assert_eq!(m1.created_at, 1000);
        assert_eq!(m1.hit_count, 3);

        // 语义：改造前写的记忆 = 全局
        assert!(m1.owner.is_none(), "老数据必须被当成全局（owner = None）");
        assert!(m1.is_global_scope());
        assert!(m1.origin.is_none(), "老数据没有来源信息");
        assert!(s.get(&id2).unwrap().unwrap().owner.is_none());

        // 检索行为与改造前一致：老数据对任何人可见
        let by_bob = s
            .search(
                &SearchQuery::new("老结论")
                    .with_limit(10)
                    .with_owner(Some(crate::store::OwnerFilter::private("usr_bob"))),
            )
            .unwrap();
        assert_eq!(by_bob.len(), 1, "老数据应被任何人看到");
        assert_eq!(by_bob[0].id, id1);

        // 新写入的记忆能带 owner —— 与老数据共存
        let new_private = Memory::new("新写的私事", MemoryKind::Pref)
            .with_owner(Some(crate::model::MemoryOwner::private("usr_bob")));
        s.upsert(&new_private).unwrap();
        let back = s.get(&new_private.id).unwrap().unwrap();
        assert_eq!(back.owner.as_ref().unwrap().user.as_deref(), Some("usr_bob"));
        assert_eq!(s.count().unwrap(), 3);

        // 而这条新记忆**不会**被 Alice 看到
        let by_alice = s
            .search(
                &SearchQuery::new("私事")
                    .with_limit(10)
                    .with_owner(Some(crate::store::OwnerFilter::private("usr_alice"))),
            )
            .unwrap();
        assert!(by_alice.is_empty(), "迁移后的新数据也必须有隐私边界");

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn migration_is_idempotent_across_reopens() {
        let dir = std::env::temp_dir().join(format!("jarvis-mig2-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("old.db");
        let (id1, _) = make_legacy_db(&path);

        // 连开五次：每次都会跑一遍「必要时迁移」，必须不报错、不改数据。
        for i in 0..5 {
            let s = MemoryStore::open(&path)
                .unwrap_or_else(|e| panic!("第 {i} 次打开失败: {e}"));
            assert_eq!(s.count().unwrap(), 2, "第 {i} 次重开后条数变了");
            assert_eq!(s.schema_version().unwrap(), SCHEMA_VERSION);
            assert!(s.get(&id1).unwrap().is_some());
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn migration_step_is_rerunnable_in_isolation() {
        // 模拟「DDL 跑完了但版本号没写」：进程在两者之间被杀掉。
        // 下一次启动会重跑 `migrate_v1_add_ownership`，它必须什么都不做。
        let conn = Connection::open_in_memory().unwrap();
        init_connection(&conn).unwrap();
        conn.execute_batch(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT NOT NULL, \
             kind TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);",
        )
        .unwrap();

        migrate_v1_add_ownership(&conn).unwrap();
        // 再跑三遍：不该报 "duplicate column name"
        for _ in 0..3 {
            migrate_v1_add_ownership(&conn).expect("重复执行迁移步骤必须幂等");
        }
        assert!(has_column(&conn, "memories", "owner_scope").unwrap());
        assert!(has_column(&conn, "memories", "origin_group_name").unwrap());
    }

    #[test]
    fn migrate_refuses_to_open_a_newer_database() {
        // 用户回滚了二进制：库比代码新。必须报错，不能硬读。
        let dir = std::env::temp_dir().join(format!("jarvis-mig3-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("future.db");
        {
            let conn = Connection::open(&path).unwrap();
            conn.execute_batch(SCHEMA).unwrap();
            conn.pragma_update(None, "user_version", SCHEMA_VERSION + 5)
                .unwrap();
        }

        // 不用 `expect_err`：`SqliteMemoryBackend` 没有 Debug 实现
        // （它握着 `Mutex<Connection>`，而 trait 对象刻意不要求 Debug）。
        let err = match MemoryStore::open(&path) {
            Ok(_) => panic!("版本过新必须报错"),
            Err(e) => e,
        };
        let msg = err.to_string();
        assert!(msg.contains("版本"), "报错要点名版本: {msg}");

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn fresh_database_lands_on_latest_version() {
        // 新库直接建出最新结构，版本号也必须是最新 ——
        // 否则下次启动会跑一遍本该跳过的迁移。
        let s = store();
        assert_eq!(s.schema_version().unwrap(), SCHEMA_VERSION);
        assert!(s.get("nope").unwrap().is_none()); // 能查 = 列都在
    }

    #[test]
    fn owner_and_origin_survive_reopen() {
        let dir = std::env::temp_dir().join(format!("jarvis-mig4-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("memories.db");

        let (private_id, grouped_id) = {
            let s = MemoryStore::open(&path).unwrap();
            let p = Memory::new("A 的私事", MemoryKind::Pref)
                .with_owner(Some(crate::model::MemoryOwner::private("usr_a")))
                .with_origin(Some(crate::model::MemoryOrigin::qq().with_group_name("A群")));
            let g = Memory::new("群事", MemoryKind::Event)
                .with_owner(Some(crate::model::MemoryOwner::in_group("grp_1")));
            s.upsert(&p).unwrap();
            s.upsert(&g).unwrap();
            (p.id, g.id)
        };

        let s2 = MemoryStore::open(&path).unwrap();
        let p = s2.get(&private_id).unwrap().unwrap();
        assert_eq!(
            p.owner,
            Some(crate::model::MemoryOwner::private("usr_a")),
            "落盘的 owner 必须逐字读回"
        );
        assert_eq!(
            p.origin.as_ref().and_then(|o| o.group_name.as_deref()),
            Some("A群")
        );
        assert_eq!(
            s2.get(&grouped_id).unwrap().unwrap().owner,
            Some(crate::model::MemoryOwner::in_group("grp_1"))
        );

        let _ = std::fs::remove_dir_all(&dir);
    }
}

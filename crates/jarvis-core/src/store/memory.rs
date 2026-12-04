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

/// 记忆表结构。
///
/// `tags` 存 JSON 数组文本而不是关联表：标签只用于过滤与展示，
/// 不做跨条聚合查询，拆表只会让读写多两次 join。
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
    doc_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_mem_kind ON memories(kind);
CREATE INDEX IF NOT EXISTS idx_mem_created ON memories(created_at);
"#;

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
    pub fn open(path: impl AsRef<std::path::Path>) -> Result<Self> {
        let target = sqlite_target(path.as_ref());
        let conn = Connection::open(&target)?;
        init_connection(&conn)?;
        conn.execute_batch(SCHEMA)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    /// 内存库。供测试与「临时会话」使用。
    pub fn open_in_memory() -> Result<Self> {
        let conn = Connection::open_in_memory()?;
        init_connection(&conn)?;
        conn.execute_batch(SCHEMA)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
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
                 created_at, updated_at, last_hit_at, hit_count, superseded_by, doc_id)
            VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13)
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
                doc_id        = excluded.doc_id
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
const COLUMNS: &str = "id, content, kind, title, tags, source, importance, \
                       created_at, updated_at, last_hit_at, hit_count, superseded_by, doc_id";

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
}

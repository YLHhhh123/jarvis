//! 纯内存后端：不需要任何外部资源的 `MemoryBackend` / `PersonaBackend` 实现。
//!
//! # 为什么要有它
//!
//! 两个理由，第二个更重要：
//!
//! 1. **测试不该依赖 SQLite 文件**。并行跑测试时每个用例建/删库文件既慢又
//!    容易互相踩；内存后端让「记忆」这件事在测试里变成纯数据操作。
//! 2. **它能证明 trait 是真的可替换**。只有一个实现时，trait 可能只是把
//!    具体类型包了一层 —— 把所有方法转手调用旧类型也能编过。有了第二个
//!    独立实现，并且让**同一套契约测试**跑在两者之上，抽象才是有内容的。
//!
//! # 与 SQLite 实现的等价性从哪来
//!
//! 不是「尽量写得像」，而是共用同一批纯函数：
//! - 检索的过滤/打分/排序/翻页 → [`crate::store::rank_memories`]
//! - 衰减公式 → [`crate::store::apply_decay`]
//!
//! 两个实现只负责「怎么存」和「怎么取」，语义只写一份。契约测试
//! （`store::contract`）会把同一组操作在两个后端上各跑一遍并逐条比对。

use std::collections::HashMap;
use std::sync::{RwLock, RwLockReadGuard, RwLockWriteGuard};

use crate::error::{CoreError, Result};
use crate::model::persona::{compose as compose_model, rebalance};
use crate::model::{CorePersona, EvolvedTrait, Memory, MemoryKind, MAX_TRAITS};
use crate::store::backend::{
    apply_decay, rank_memories, BackendCapabilities, DecayPolicy, MemoryBackend, PersonaBackend,
    SearchQuery,
};

// ---------------------------------------------------------------------------
// 记忆
// ---------------------------------------------------------------------------

/// 纯内存记忆后端。
///
/// `RwLock<HashMap>` 而不是 `Mutex`：读多写少（召回远多于写入），
/// 读锁能并发。这里不存在「读到一半被写坏」的问题 —— 我们是整条替换，
/// 不是就地改字段。
///
/// `recall_log` 也在这里（`HashSet<(memory_id, session_id)>` + 时间戳）：
/// 没有它，生命周期在内存后端上无法做「按会话算相对频率」这件事 ——
/// 而那正是两个后端「给出相同结果」这条契约的一部分。
pub struct InMemoryBackend {
    items: RwLock<HashMap<String, Memory>>,
    /// `(memory_id, session_id) → (owner_user, at_ms)`。
    /// 主键语义与 SQLite 的 `recall_log` 一致：同一对只留一行。
    recall_log: RwLock<HashMap<(String, String), (Option<String>, i64)>>,
    /// 简化链的原文归档。键 = 当初那条记忆的 id。
    ///
    /// 与 SQLite 的 `memory_originals` 表同名同义：压缩成功后原文正文
    /// 搬到这里，`memories` 里那条记录才允许被删。**值不含 `archived_at`** ——
    /// 内存后端不需要它（SQLite 那边存它是为了审计「什么时候归档的」），
    /// 而契约测试只比 `content`。
    originals: RwLock<HashMap<String, String>>,
}

impl Default for InMemoryBackend {
    fn default() -> Self {
        Self::new()
    }
}

impl InMemoryBackend {
    /// 空库。
    pub fn new() -> Self {
        Self {
            items: RwLock::new(HashMap::new()),
            recall_log: RwLock::new(HashMap::new()),
            originals: RwLock::new(HashMap::new()),
        }
    }

    /// 批量灌入（测试与「临时会话」的便捷入口）。返回灌入条数。
    ///
    /// 逐条走 [`MemoryBackend::add`]，所以校验规则与单条写入完全一致 ——
    /// 不能因为「是测试数据」就绕过 `validate()`。
    pub fn seed(&self, memories: &[Memory]) -> Result<usize> {
        for m in memories {
            self.add(m)?;
        }
        Ok(memories.len())
    }

    /// 读锁。中毒说明之前有线程持锁时 panic —— 状态未知，转成错误而不是再 panic。
    fn read(&self) -> Result<RwLockReadGuard<'_, HashMap<String, Memory>>> {
        self.items
            .read()
            .map_err(|_| CoreError::Invalid("内存记忆库读锁已中毒（先前有线程 panic）".into()))
    }

    /// 写锁。理由同上。
    fn write(&self) -> Result<RwLockWriteGuard<'_, HashMap<String, Memory>>> {
        self.items
            .write()
            .map_err(|_| CoreError::Invalid("内存记忆库写锁已中毒（先前有线程 panic）".into()))
    }

    fn read_log(
        &self,
    ) -> Result<RwLockReadGuard<'_, HashMap<(String, String), (Option<String>, i64)>>> {
        self.recall_log
            .read()
            .map_err(|_| CoreError::Invalid("内存召回日志读锁已中毒（先前有线程 panic）".into()))
    }

    fn write_log(
        &self,
    ) -> Result<RwLockWriteGuard<'_, HashMap<(String, String), (Option<String>, i64)>>> {
        self.recall_log
            .write()
            .map_err(|_| CoreError::Invalid("内存召回日志写锁已中毒（先前有线程 panic）".into()))
    }
}

impl MemoryBackend for InMemoryBackend {
    fn add(&self, memory: &Memory) -> Result<()> {
        // 与 SQLite 版一致：先校验，脏数据一律不入库。
        memory.validate()?;
        // 归属也走同一个归一化：`Some(Global)` 抹成 `None`。
        // 不这么做的话，两个后端读回同一条写入会得到不同的 `Memory`
        // （`Some(Global)` vs `None`），`backends_agree` 立刻炸。
        let mut memory = memory.clone();
        memory.owner = crate::model::normalize_owner(memory.owner);
        memory.origin = memory.origin.filter(|o| !o.is_empty());
        let mut guard = self.write()?;
        match guard.get_mut(&memory.id) {
            // 同 id 覆盖，但**保留原来的 created_at** ——
            // 这是那一整段「返老还童」讨论的落点，两个后端必须一致。
            Some(existing) => {
                let created = existing.created_at;
                let mut next = memory;
                next.created_at = created;
                *existing = next;
            }
            None => {
                guard.insert(memory.id.clone(), memory);
            }
        }
        Ok(())
    }

    fn get(&self, id: &str) -> Result<Option<Memory>> {
        Ok(self.read()?.get(id).cloned())
    }

    fn search(&self, query: &SearchQuery) -> Result<Vec<Memory>> {
        if query.limit == 0 {
            return Ok(Vec::new());
        }
        let all: Vec<Memory> = self.read()?.values().cloned().collect();
        Ok(rank_memories(all, query))
    }

    fn list_all(&self) -> Result<Vec<Memory>> {
        let mut out: Vec<Memory> = self.read()?.values().cloned().collect();
        // 与 SQL 的 `ORDER BY created_at DESC, id ASC` 逐字对齐。
        out.sort_by(|a, b| b.created_at.cmp(&a.created_at).then_with(|| a.id.cmp(&b.id)));
        Ok(out)
    }

    fn count(&self) -> Result<usize> {
        Ok(self.read()?.len())
    }

    fn delete(&self, id: &str) -> Result<bool> {
        Ok(self.write()?.remove(id).is_some())
    }

    fn decay(&self, now_ms: i64) -> Result<usize> {
        let policy = DecayPolicy::default();
        let mut guard = self.write()?;
        let mut changed = 0usize;
        for m in guard.values_mut() {
            if apply_decay(m, now_ms, &policy) {
                changed += 1;
            }
        }
        Ok(changed)
    }

    fn capabilities(&self) -> BackendCapabilities {
        BackendCapabilities {
            // 子串匹配，满足「命中任意位置」，但没有倒排索引。
            full_text_search: true,
            // 单条写入天然原子；没有跨条事务（没有 with_tx 那种入口）。
            transactions: false,
            // RwLock 允许并发读 + 串行写。写是串行的，所以这里报 false。
            concurrent_writes: false,
        }
    }
}

// ---------------------------------------------------------------------------
// 人格
// ---------------------------------------------------------------------------

/// 一个人格的全部状态：核心里那份 + 演化层。
///
/// 把两者放在同一个条目里而不是两张表：人格的约束（演化层不得压过核心、
/// `compose` 以核心开头）都是**单个人格内部**的性质，
/// 拆开只会让「同一个 id 的核心里在、特质没了」这种撕裂状态变得可表达。
#[derive(Default)]
struct PersonaEntry {
    /// `None` = 该人格尚未导入核心。理论上不该出现（特质需要核心），
    /// 但类型上允许，读取时统一报 `PersonaNotFound`。
    core: Option<CorePersona>,
    /// key → 特质。用 HashMap 而不是 Vec：按 key 覆盖是主路径。
    traits: HashMap<String, EvolvedTrait>,
}

/// 纯内存人格后端。
///
/// 约束与 SQLite 版一致，但落地手段不同：
/// - SQLite 靠**触发器**挡住对核心的 UPDATE/DELETE；
/// - 这里靠**没有那条代码路径** —— `import_core` 检查已存在即报错，
///   而 `SqlitePersonaBackend::with_tx` 那种「拿连接自己发 SQL」的入口
///   在这里根本不存在，所以外部无法绕过类型发一条 UPDATE。
pub struct InMemoryPersonaBackend {
    entries: RwLock<HashMap<String, PersonaEntry>>,
}

impl Default for InMemoryPersonaBackend {
    fn default() -> Self {
        Self::new()
    }
}

impl InMemoryPersonaBackend {
    /// 空库。
    pub fn new() -> Self {
        Self {
            entries: RwLock::new(HashMap::new()),
        }
    }

    fn read(&self) -> Result<RwLockReadGuard<'_, HashMap<String, PersonaEntry>>> {
        self.entries
            .read()
            .map_err(|_| CoreError::Invalid("内存人格库读锁已中毒（先前有线程 panic）".into()))
    }

    fn write(&self) -> Result<RwLockWriteGuard<'_, HashMap<String, PersonaEntry>>> {
        self.entries
            .write()
            .map_err(|_| CoreError::Invalid("内存人格库写锁已中毒（先前有线程 panic）".into()))
    }

    /// 取核心并强制校验。等价于 SQLite 版的 `load_verified_core`。
    fn core_or_err(&self, id: &str) -> Result<CorePersona> {
        let guard = self.read()?;
        let entry = guard
            .get(id)
            .ok_or_else(|| CoreError::PersonaNotFound(id.to_string()))?;
        let core = entry
            .core
            .as_ref()
            .ok_or_else(|| CoreError::PersonaNotFound(id.to_string()))?;
        // 内存里的对象原则上改不动（`CorePersona` 字段私有），
        // 但校验不能省：它是「不可扭曲」这条约束的唯一运行期出口，
        // 哪天 `CorePersona` 多了构造入口，只有这里能兜住。
        if !core.verify() {
            return Err(CoreError::PersonaTampered);
        }
        Ok(core.clone())
    }
}

impl PersonaBackend for InMemoryPersonaBackend {
    fn import_core(&self, id: &str, content: &str) -> Result<CorePersona> {
        self.import_core_with_source(id, content, "user:explicit")
    }

    fn import_core_with_source(
        &self,
        id: &str,
        content: &str,
        source: &str,
    ) -> Result<CorePersona> {
        // 构造即校验：空 id / 空内容在这里就被拒。
        let persona = CorePersona::new(id, content, source)?;
        let mut guard = self.write()?;
        let entry = guard.entry(id.to_string()).or_default();
        if entry.core.is_some() {
            // write-once：没有「覆盖核心」的路径。要换人格请换 id。
            return Err(CoreError::PersonaExists(id.to_string()));
        }
        entry.core = Some(persona.clone());
        Ok(persona)
    }

    fn get_core(&self, id: &str) -> Result<Option<CorePersona>> {
        Ok(self.read()?.get(id).and_then(|e| e.core.clone()))
    }

    fn list_core_ids(&self) -> Result<Vec<String>> {
        let guard = self.read()?;
        let mut out: Vec<(i64, String)> = guard
            .iter()
            .filter_map(|(id, e)| e.core.as_ref().map(|c| (c.imported_at(), id.clone())))
            .collect();
        // 与 SQL 的 `ORDER BY imported_at ASC` 对齐；
        // 同一毫秒导入的多个人格再按 id 排，保证顺序稳定。
        out.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
        Ok(out.into_iter().map(|(_, id)| id).collect())
    }

    fn add_trait(
        &self,
        persona_id: &str,
        key: &str,
        value: &str,
        evidence: Vec<String>,
        confidence: f32,
    ) -> Result<EvolvedTrait> {
        if key.trim().is_empty() {
            return Err(CoreError::Invalid("特质 key 不能为空".into()));
        }
        if value.trim().is_empty() {
            return Err(CoreError::Invalid("特质 value 不能为空".into()));
        }

        // 先拿核心（含完整性校验）——顺序与 SQLite 版一致：
        // 核心不可信时连「是否冲突」都无从判断，必须拒绝。
        let core = self.core_or_err(persona_id)?;

        let mut guard = self.write()?;
        let entry = guard
            .get_mut(persona_id)
            .ok_or_else(|| CoreError::PersonaNotFound(persona_id.to_string()))?;

        let existing: Vec<EvolvedTrait> = entry.traits.values().cloned().collect();
        let is_update = existing.iter().any(|t| t.key == key);
        if !is_update && existing.len() >= MAX_TRAITS {
            return Err(CoreError::TraitLimitReached(MAX_TRAITS));
        }

        // 冲突探测与 SQLite 版同源（`CorePersona::detects_conflict`）。
        let probe = format!("{key}={value}");
        let conflict = core.detects_conflict(&probe);

        // 把「本条 + 旧条目」拼成待分配列表；同名旧条目先剔除，避免重复计入预算。
        let mut keys: Vec<String> = Vec::with_capacity(existing.len() + 1);
        let mut reqs: Vec<f32> = Vec::with_capacity(existing.len() + 1);
        for t in &existing {
            if t.key == key {
                continue;
            }
            keys.push(t.key.clone());
            reqs.push(t.confidence);
        }
        keys.push(key.to_string());
        reqs.push(confidence);

        let final_conf = rebalance(&reqs);

        // 旧条目只改置信度，本条全字段写入 —— 与 SQLite 版的事务内循环一一对应。
        for (i, k) in keys.iter().enumerate() {
            let c = final_conf[i];
            if k == key {
                let t = EvolvedTrait {
                    key: key.to_string(),
                    value: value.to_string(),
                    evidence: evidence.clone(),
                    confidence: c,
                    created_at: crate::model::now_ms(),
                    violates_core: conflict.is_some(),
                    guard_reason: conflict.clone().unwrap_or_default(),
                };
                entry.traits.insert(k.clone(), t);
            } else if let Some(old) = entry.traits.get_mut(k) {
                old.confidence = c;
            }
        }

        // 回读最终值（而不是把中间态直接返回）——与 SQLite 版一致。
        entry
            .traits
            .get(key)
            .cloned()
            .ok_or_else(|| CoreError::Invalid("特质写入后回读失败".into()))
    }

    fn get_trait(&self, persona_id: &str, key: &str) -> Result<Option<EvolvedTrait>> {
        Ok(self
            .read()?
            .get(persona_id)
            .and_then(|e| e.traits.get(key).cloned()))
    }

    fn get_traits(&self, persona_id: &str) -> Result<Vec<EvolvedTrait>> {
        let guard = self.read()?;
        let mut out: Vec<EvolvedTrait> = guard
            .get(persona_id)
            .map(|e| e.traits.values().cloned().collect())
            .unwrap_or_default();
        // 与 SQL 的 `ORDER BY confidence DESC, key ASC` 对齐。
        out.sort_by(|a, b| {
            b.confidence
                .partial_cmp(&a.confidence)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.key.cmp(&b.key))
        });
        Ok(out)
    }

    fn trait_count(&self, persona_id: &str) -> Result<usize> {
        Ok(self
            .read()?
            .get(persona_id)
            .map(|e| e.traits.len())
            .unwrap_or(0))
    }

    fn remove_trait(&self, persona_id: &str, key: &str) -> Result<bool> {
        let mut guard = self.write()?;
        let Some(entry) = guard.get_mut(persona_id) else {
            return Ok(false);
        };
        if entry.traits.remove(key).is_none() {
            return Ok(false);
        }

        // 腾出来的预算必须重新分配，否则删到只剩 1 条时它还停在 0.0667，
        // 白白浪费 0.13 的可用权重（与 SQLite 版同一条规则）。
        let mut rest: Vec<EvolvedTrait> = entry.traits.values().cloned().collect();
        rest.sort_by(|a, b| a.key.cmp(&b.key));
        let reqs: Vec<f32> = rest.iter().map(|t| t.confidence).collect();
        for (t, c) in rest.iter().zip(rebalance(&reqs)) {
            if let Some(stored) = entry.traits.get_mut(&t.key) {
                stored.confidence = c;
            }
        }
        Ok(true)
    }

    fn clear_traits(&self, persona_id: &str) -> Result<usize> {
        let mut guard = self.write()?;
        let Some(entry) = guard.get_mut(persona_id) else {
            return Ok(0);
        };
        let n = entry.traits.len();
        entry.traits.clear();
        Ok(n)
    }

    fn compose(&self, persona_id: &str) -> Result<String> {
        let core = self.load_verified_core(persona_id)?;
        let traits = self.get_traits(persona_id)?;
        Ok(compose_model(&core, &traits))
    }

    fn capabilities(&self) -> BackendCapabilities {
        BackendCapabilities {
            full_text_search: false,
            // 单个人格的「读-算-写」在写锁内完成，是原子的；
            // 但没有跨人格/跨方法的事务语义，所以这里报 false 更诚实。
            transactions: false,
            // 写锁串行。
            concurrent_writes: false,
        }
    }
}

/// 只读辅助：某类型记忆的条数。面板用，不属于 trait 契约。
impl InMemoryBackend {
    /// 按类型计数。与 SQLite 版 `count_by_kind` 的语义一致，
    /// 但未知 kind 不可能出现（内存里存的都是枚举值）。
    pub fn count_by_kind(&self) -> Result<Vec<(MemoryKind, usize)>> {
        let guard = self.read()?;
        let mut buckets: HashMap<MemoryKind, usize> = HashMap::new();
        for m in guard.values() {
            *buckets.entry(m.kind).or_insert(0) += 1;
        }
        let mut out: Vec<(MemoryKind, usize)> = buckets.into_iter().collect();
        // 与 SQL 的 `ORDER BY kind` 对齐（按 `as_str` 的字典序）。
        out.sort_by(|a, b| a.0.as_str().cmp(b.0.as_str()));
        Ok(out)
    }

    // -----------------------------------------------------------------------
    // 生命周期：与 SQLite 版同名同义
    // -----------------------------------------------------------------------

    /// 设置状态。返回是否真的改了。
    pub fn set_state(&self, id: &str, state: crate::model::MemoryState) -> Result<bool> {
        let now = crate::model::now_ms();
        let mut guard = self.write()?;
        match guard.get_mut(id) {
            Some(m) if m.state != state => {
                m.state = state;
                m.updated_at = now;
                Ok(true)
            }
            _ => Ok(false),
        }
    }

    /// 当前状态。
    pub fn state_of(&self, id: &str) -> Result<Option<crate::model::MemoryState>> {
        Ok(self.read()?.get(id).map(|m| m.state))
    }

    /// 只改分辨率。返回是否真的改了。
    ///
    /// 与 SQLite 版同语义：不碰 `updated_at`（分辨率变更不是内容编辑，
    /// 刷新它会污染「最近编辑」的排序）。
    pub fn set_resolution(
        &self,
        id: &str,
        resolution: crate::model::Resolution,
    ) -> Result<bool> {
        let mut guard = self.write()?;
        match guard.get_mut(id) {
            Some(m) if m.resolution != resolution => {
                m.resolution = resolution;
                Ok(true)
            }
            _ => Ok(false),
        }
    }

    /// 归档一条原文正文。已存在则**不覆盖**（原文只有一份）。
    pub fn archive_original(&self, id: &str, content: &str, _created_at: i64) -> Result<bool> {
        let mut guard = self
            .originals
            .write()
            .map_err(|_| CoreError::Invalid("内存原文归档写锁已中毒".into()))?;
        if guard.contains_key(id) {
            return Ok(false);
        }
        guard.insert(id.to_string(), content.to_string());
        Ok(true)
    }

    /// 读一条已归档的原文。
    pub fn original_of(&self, id: &str) -> Result<Option<String>> {
        let guard = self
            .originals
            .read()
            .map_err(|_| CoreError::Invalid("内存原文归档读锁已中毒".into()))?;
        Ok(guard.get(id).cloned())
    }

    /// 已归档原文的条数。
    pub fn archived_count(&self) -> Result<usize> {
        let guard = self
            .originals
            .read()
            .map_err(|_| CoreError::Invalid("内存原文归档读锁已中毒".into()))?;
        Ok(guard.len())
    }

    /// 按分辨率列出 id（压缩扫描用）。顺序与 SQLite 版一致：
    /// `created_at DESC, id ASC`。
    pub fn list_ids_by_resolution(
        &self,
        resolution: crate::model::Resolution,
        limit: usize,
    ) -> Result<Vec<String>> {
        if limit == 0 {
            return Ok(Vec::new());
        }
        let guard = self.read()?;
        let mut hits: Vec<&Memory> = guard.values().filter(|m| m.resolution == resolution).collect();
        hits.sort_by(|a, b| b.created_at.cmp(&a.created_at).then_with(|| a.id.cmp(&b.id)));
        Ok(hits.into_iter().take(limit).map(|m| m.id.clone()).collect())
    }

    /// 给一批记忆打「被检索用到过」的标记。
    pub fn mark_used_many(&self, ids: &[String], now_ms: i64) -> Result<usize> {
        let mut guard = self.write()?;
        let mut n = 0usize;
        for id in ids {
            if let Some(m) = guard.get_mut(id) {
                m.last_used_at = now_ms;
                n += 1;
            }
        }
        Ok(n)
    }

    /// 记一次召回打点（幂等：同一对 `(memory, session)` 只留一行）。
    pub fn log_recall(
        &self,
        memory_id: &str,
        session_id: &str,
        owner_user: Option<&str>,
        now_ms: i64,
    ) -> Result<()> {
        self.write_log()?.insert(
            (memory_id.to_string(), session_id.to_string()),
            (owner_user.map(|s| s.to_string()), now_ms),
        );
        Ok(())
    }

    /// 批量版。
    pub fn log_recall_many(
        &self,
        memory_ids: &[String],
        session_id: &str,
        owner_user: Option<&str>,
        now_ms: i64,
    ) -> Result<usize> {
        let mut guard = self.write_log()?;
        for id in memory_ids {
            guard.insert(
                (id.clone(), session_id.to_string()),
                (owner_user.map(|s| s.to_string()), now_ms),
            );
        }
        Ok(memory_ids.len())
    }

    /// 一条记忆在多少个不同会话里被召回过。
    pub fn recall_session_count(&self, memory_id: &str) -> Result<usize> {
        let guard = self.read_log()?;
        let mut seen: std::collections::HashSet<&str> = std::collections::HashSet::new();
        for (mid, sid) in guard.keys() {
            if mid == memory_id {
                seen.insert(sid.as_str());
            }
        }
        Ok(seen.len())
    }

    /// 某个 owner 相关的总会话数。
    pub fn total_recall_sessions(&self, owner_user: Option<&str>) -> Result<usize> {
        let guard = self.read_log()?;
        let mut seen: std::collections::HashSet<&str> = std::collections::HashSet::new();
        for ((_, sid), (owner, _)) in guard.iter() {
            if owner.as_deref() == owner_user {
                seen.insert(sid.as_str());
            }
        }
        Ok(seen.len())
    }

    /// 清理旧的打点。
    pub fn prune_recall_log(&self, before_ms: i64) -> Result<usize> {
        let mut guard = self.write_log()?;
        let before = guard.len();
        guard.retain(|_, (_, at)| *at >= before_ms);
        Ok(before - guard.len())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;

    #[test]
    fn seed_goes_through_validation() {
        let b = InMemoryBackend::new();
        let good = Memory::new("合法", MemoryKind::Fact);
        assert_eq!(b.seed(std::slice::from_ref(&good)).unwrap(), 1);

        // 脏数据必须被拒，而且不能因为「前面还有合法条目」就写进去半批。
        let mut bad = Memory::new("x", MemoryKind::Fact);
        bad.content = "  ".into();
        assert!(b.seed(&[bad]).is_err());
        assert_eq!(b.count().unwrap(), 1, "被拒的条目不该入库");
    }

    #[test]
    fn count_by_kind_matches_sqlite_semantics() {
        let b = InMemoryBackend::new();
        b.add(&Memory::new("a", MemoryKind::Fact)).unwrap();
        b.add(&Memory::new("b", MemoryKind::Fact)).unwrap();
        b.add(&Memory::new("c", MemoryKind::Task)).unwrap();

        let grouped = b.count_by_kind().unwrap();
        assert_eq!(grouped.len(), 2);
        assert!(grouped.contains(&(MemoryKind::Fact, 2)));
        assert!(grouped.contains(&(MemoryKind::Task, 1)));
    }

    #[test]
    fn instances_are_isolated() {
        // 两个实例共享零状态：这是「测试之间互不污染」的前提，
        // 一旦哪天改成全局静态表，并行测试就会开始随机失败。
        let a = InMemoryBackend::new();
        let b = InMemoryBackend::new();
        a.add(&Memory::new("只在 a", MemoryKind::Fact)).unwrap();
        assert_eq!(a.count().unwrap(), 1);
        assert_eq!(b.count().unwrap(), 0, "两个实例共享了状态");
    }

    #[test]
    fn persona_backend_rejects_overwrite_and_keeps_core_after_clear() {
        use crate::store::backend::PersonaBackend;
        let p: Arc<dyn PersonaBackend> = Arc::new(InMemoryPersonaBackend::new());
        p.import_core("main", "核心原文").unwrap();
        assert!(p.import_core("main", "换一份").is_err(), "核心必须 write-once");

        p.add_trait("main", "tone", "terse", vec![], 0.2).unwrap();
        assert_eq!(p.clear_traits("main").unwrap(), 1);
        assert!(
            p.get_core("main").unwrap().is_some(),
            "清演化层不该动核心"
        );
        assert!(p.compose("main").unwrap().starts_with("核心原文"));
    }
}
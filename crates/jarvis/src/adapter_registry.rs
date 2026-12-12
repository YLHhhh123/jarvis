//! 适配器注册表：让 `/v1/health` 知道「外面到底接了几个适配器、它们还活着吗」。
//!
//! # 为什么需要这一层
//!
//! 适配器（Python 侧）是**独立进程**，`jarvis serve` 与它们之间只有 HTTP 调用，
//! 没有任何进程级关系。于是前端连线图上的「适配器」节点长期只能显示
//! 「未接（0/5）」—— 它连「该问谁」都不知道。
//!
//! 注册表把这件事倒过来：**适配器主动报到**，服务端只负责记账。这样
//! 前端一个 `GET /v1/adapters` 就能拿到真实清单，一个 `GET /v1/health`
//! 就能拿到摘要，不需要去猜 `[adapters.qq] enabled = true` 这种配置层的事实
//! —— 配置写着启用、进程其实崩了，是最常见的「界面说在线、实际没人回」。
//!
//! # 为什么用心跳而不是「注册后永久有效」
//!
//! 适配器进程会崩、会被 `kill -9`、会被 OOM killer 挑中，这些都来不及调
//! `DELETE /v1/adapter/{id}`。没有心跳的注册表会永远显示「在线」，
//! 而**显示一个已经死掉的适配器比显示「未知」更有害**：用户会以为
//! 「发了没人回」是模型的问题，实际是进程根本不存在。
//!
//! # 时间为什么必须可注入
//!
//! 过期阈值 90 秒。如果测试要真等 90 秒才能验证「过期」，
//! 这条测试会被所有人从 CI 里删掉。所以 [`Clock`] 是一个 trait：
//! 生产用 [`SystemClock`]，测试用 [`ManualClock`] 手动拨表。
//! 这不是为了测试好看，而是**「过期」这条规则必须真的被测到**。
//!
//! # 锁的选择
//!
//! `std::sync::RwLock` 而不是 tokio 的：临界区里只有 HashMap 操作，
//! 一个 `await` 都没有。用异步锁会让「查表」这种纳秒级操作去排队等调度，
//! 而且 handler 里就必须写 `.await`，凭空多一层状态机。
//! **约定：这把锁内部绝不能出现 `.await`。**

use std::collections::HashMap;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, RwLock};

use serde::{Deserialize, Serialize};

// ---------------------------------------------------------------------------
// 时间参数
// ---------------------------------------------------------------------------

/// 心跳过期阈值：90 秒。
///
/// 心跳建议 30 秒一次（见 [`DEFAULT_HEARTBEAT_SECS`]），90 秒正好容忍
/// **连丢两次**。三个数字的取舍：
///
/// - 太短（比如 2 个周期 = 60 秒）：一次网络抖动 + 一次 GC 停顿就会误判，
///   界面开始闪「上线 / 下线」，比不显示更烦人。
/// - 太长（比如 10 分钟）：进程被 `kill -9` 之后，界面要挂十分钟才认账，
///   这期间用户发的每条消息都石沉大海，而界面说「在线」。
/// - 90 秒 = 3 个心跳周期：一次正常的重试完全覆盖得了，而人眼对
///   「一分半才变灰」基本无感。
pub const LIVENESS_TTL_MS: i64 = 90_000;

/// 建议的心跳间隔（秒）。30 秒 = 阈值的三分之一。
///
/// 为什么不是 10 秒：适配器可能是几百个进程的部署，10 秒一次的心跳
/// 会让「注册」这条路径的 QPS 变成纯噪音，而它对「在线状态」的分辨率
/// 提升是零 —— 状态变化的时间粒度由阈值决定，不由心跳频率决定。
pub const DEFAULT_HEARTBEAT_SECS: u64 = 30;

/// 后台清理间隔（秒）。
///
/// 15 秒一次：比阈值小一个数量级，保证「过期」到「被清掉」之间的
/// 窗口最多 15 秒。`list_live` 本身也会过滤过期条目，所以清理任务
/// 只解决「内存里攒着死条目」，不承担正确性。
pub const REAP_INTERVAL_SECS: u64 = 15;

// ---------------------------------------------------------------------------
// 时钟
// ---------------------------------------------------------------------------

/// 单调可读的墙上时钟。
///
/// 抽成 trait 的唯一目的：**让「90 秒后过期」可以在毫秒内被测试**。
pub trait Clock: Send + Sync {
    /// 当前 unix 毫秒。
    fn now_ms(&self) -> i64;
}

/// 生产时钟：系统时间。
#[derive(Debug, Default, Clone, Copy)]
pub struct SystemClock;

impl Clock for SystemClock {
    fn now_ms(&self) -> i64 {
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_millis() as i64)
            .unwrap_or(0)
    }
}

/// 测试时钟：手动拨表。
///
/// 起点默认 1_700_000_000_000（2023-11），而不是 0：
/// 0 会让 `registered_at_ms` 这类字段在调试打印时看起来像「没赋值」，
/// 排查时容易误判。
#[derive(Debug)]
pub struct ManualClock {
    now: AtomicI64,
}

impl ManualClock {
    /// 从给定起点造。`None` = 用默认起点。
    pub fn new(start_ms: Option<i64>) -> Self {
        Self {
            now: AtomicI64::new(start_ms.unwrap_or(1_700_000_000_000)),
        }
    }

    /// 往前拨 `ms` 毫秒，返回拨后的时间。
    pub fn advance(&self, ms: i64) -> i64 {
        self.now.fetch_add(ms, Ordering::SeqCst) + ms
    }
}

impl Default for ManualClock {
    fn default() -> Self {
        Self::new(None)
    }
}

impl Clock for ManualClock {
    fn now_ms(&self) -> i64 {
        self.now.load(Ordering::SeqCst)
    }
}

// ---------------------------------------------------------------------------
// 数据结构
// ---------------------------------------------------------------------------

/// 一个已注册的适配器。
///
/// 字段全部是「适配器自己报的」+「服务端补的两个时间戳」。刻意不含
/// 任何服务端推断（比如「它上次报的 active_sessions 是多少」）：
/// 心跳是覆盖写，保留历史只会让「现在到底几个会话」变得含糊。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AdapterRegistration {
    /// 唯一 id，如 `"qq-main"` / `"tg-bot"`。
    ///
    /// 会出现在 `DELETE /v1/adapter/{id}` 的路径里，所以服务端校验它
    /// 只含 `[A-Za-z0-9._-]`（见 [`validate_adapter_id`]）。
    pub id: String,
    /// 平台名，如 `"qq"` / `"telegram"`。
    pub platform: String,
    /// 显示名（界面上的人类可读名字）。
    pub display_name: String,
    /// 版本。
    pub version: String,
    /// 能收语音。
    pub voice_input: bool,
    /// 能发语音。
    pub voice_output: bool,
    /// 当前处理的会话数。
    pub active_sessions: usize,
    /// 这个适配器支持哪些平台动作（`platform_api.CATALOG` 的键）。
    ///
    /// # 为什么它与展示字段放在一起是合理的
    ///
    /// 它是**适配器自己报的事实**（与 `voice_output` 同类），不是服务端推断。
    /// 唯一的使用者是「推给执行部」那一步 —— 但把它留在这里而不是另开一张表，
    /// 是因为它随心跳一起更新，再拆一张表就要维护两份过期逻辑。
    ///
    /// 空 = 老适配器 / 没开动作端点。**执行部永远不会选中它**，于是行为与
    /// 改造前完全一致。
    #[serde(default)]
    pub actions: Vec<String>,
    /// 最后一次心跳时间（unix ms）。
    pub last_seen_ms: i64,
    /// 首次注册时间（unix ms）。**心跳不刷新它** ——
    /// 「这个适配器跑了多久」和「它最近还活着吗」是两个问题。
    pub registered_at_ms: i64,
}

impl AdapterRegistration {
    /// 造一条「除时间戳外都已填好」的注册记录。
    ///
    /// 时间戳由注册表在 [`AdapterRegistry::register`] 里填，调用方不该
    /// 自己算 —— 否则「服务端时钟」与「适配器时钟」会打架，
    /// 而两台机器的时钟差几秒是常态。
    pub fn new(
        id: impl Into<String>,
        platform: impl Into<String>,
        display_name: impl Into<String>,
        version: impl Into<String>,
    ) -> Self {
        Self {
            id: id.into(),
            platform: platform.into(),
            display_name: display_name.into(),
            version: version.into(),
            voice_input: false,
            voice_output: false,
            active_sessions: 0,
            actions: Vec::new(),
            last_seen_ms: 0,
            registered_at_ms: 0,
        }
    }

    /// 是否在 `now_ms` 这一刻还算活着。
    pub fn is_live_at(&self, now_ms: i64) -> bool {
        // 允许「未来时间戳」（适配器时钟比服务端快几秒）：只判下界。
        // 判上界会把「时钟快 5 秒的适配器」永久判死，那是纯粹的误伤。
        now_ms.saturating_sub(self.last_seen_ms) <= LIVENESS_TTL_MS
    }
}

/// `/v1/health` 里的精简摘要。
///
/// 为什么不直接回完整 [`AdapterRegistration`]：health 是**每次探活都要
/// 拉一遍**的端点（前端 10 秒一轮），把 `last_seen_ms` / `registered_at_ms`
/// / `active_sessions` 全塞进去，会让响应体随适配器数量线性膨胀，
/// 而这三个字段对「连线图上那个节点」毫无用处。要看细节走 `/v1/adapters`。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AdapterSummary {
    pub id: String,
    pub platform: String,
    pub display_name: String,
    pub voice_input: bool,
    pub voice_output: bool,
}

impl From<&AdapterRegistration> for AdapterSummary {
    fn from(r: &AdapterRegistration) -> Self {
        Self {
            id: r.id.clone(),
            platform: r.platform.clone(),
            display_name: r.display_name.clone(),
            voice_input: r.voice_input,
            voice_output: r.voice_output,
        }
    }
}

/// 校验适配器 id。
///
/// 规则比「非空」严：id 会拼进 `DELETE /v1/adapter/{id}` 的路径。
/// 带 `/` 的 id 会让那条 URL 变成两条路径段，带空格的 id 在 URL 编码
/// 之后与原文对不上 —— 两种都会表现成「删不掉，但也不报错」。
///
/// 允许 `.` 和 `-`：`qq-main`、`tg.bot` 都是人写得出来的自然名字。
pub fn validate_adapter_id(id: &str) -> Result<(), String> {
    if id.trim().is_empty() {
        return Err("id 不能为空".to_string());
    }
    if id.len() > 64 {
        return Err(format!("id 过长（{} 字符，上限 64）", id.len()));
    }
    if !id
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_' || c == '.')
    {
        return Err(format!(
            "id {id:?} 含非法字符：只允许 ASCII 字母/数字与 - _ .（它要拼进 URL 路径）"
        ));
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// 注册表
// ---------------------------------------------------------------------------

/// 适配器注册表。
///
/// 一个进程一份（挂在 `AppState` 上），所有 HTTP 请求共享。
pub struct AdapterRegistry {
    entries: RwLock<HashMap<String, AdapterRegistration>>,
    clock: Arc<dyn Clock>,
}

impl std::fmt::Debug for AdapterRegistry {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let n = self.lock_read().len();
        f.debug_struct("AdapterRegistry")
            .field("entries", &n)
            .finish()
    }
}

impl Default for AdapterRegistry {
    fn default() -> Self {
        Self::new()
    }
}

impl AdapterRegistry {
    /// 用系统时钟造一个空表。
    pub fn new() -> Self {
        Self::with_clock(Arc::new(SystemClock))
    }

    /// 用指定时钟造一个空表（测试用）。
    pub fn with_clock(clock: Arc<dyn Clock>) -> Self {
        Self {
            entries: RwLock::new(HashMap::new()),
            clock,
        }
    }

    fn lock_read(&self) -> std::sync::RwLockReadGuard<'_, HashMap<String, AdapterRegistration>> {
        self.entries.read().expect("适配器表读锁未中毒")
    }

    fn lock_write(&self) -> std::sync::RwLockWriteGuard<'_, HashMap<String, AdapterRegistration>> {
        self.entries.write().expect("适配器表写锁未中毒")
    }

    /// 注册或更新（心跳）。已存在则刷新 `last_seen_ms`，保留 `registered_at_ms`。
    ///
    /// 返回落表之后的记录（时间戳已由服务端填好），调用方可以据此确认
    /// 「服务端认为我是几点几分活的」—— 排查时钟漂移时这是第一手证据。
    pub fn register(&self, mut reg: AdapterRegistration) -> AdapterRegistration {
        let now = self.clock.now_ms();
        let mut w = self.lock_write();
        let registered_at = match w.get(&reg.id) {
            // 心跳：首次注册时间来自**第一次**，不是这一次。
            Some(old) => old.registered_at_ms,
            // 新注册：两个时间戳都取现在。
            None => now,
        };
        reg.last_seen_ms = now;
        reg.registered_at_ms = registered_at;
        w.insert(reg.id.clone(), reg.clone());
        reg
    }

    /// 下线。返回「本来是否存在」。
    ///
    /// 不存在的 id 返回 `false` 而不是报错：DELETE 是幂等操作，
    /// 适配器重启后重放一次 DELETE 不该收到错误。
    pub fn unregister(&self, id: &str) -> bool {
        self.lock_write().remove(id).is_some()
    }

    /// 列出未过期的，按 id 排序。
    ///
    /// 为什么排序：HashMap 的迭代顺序每个进程都不同，前端做 diff 时会
    /// 把「顺序变了」误判成「适配器换了」。排序是最便宜的稳定化。
    pub fn list_live(&self) -> Vec<AdapterRegistration> {
        let now = self.clock.now_ms();
        let mut out: Vec<AdapterRegistration> = self
            .lock_read()
            .values()
            .filter(|r| r.is_live_at(now))
            .cloned()
            .collect();
        out.sort_by(|a, b| a.id.cmp(&b.id));
        out
    }

    /// 清理过期条目，返回清掉的条数。定时任务调用。
    ///
    /// 与 [`Self::list_live`] 的分工：后者保证**读**的正确性（过期的不出现），
    /// 前者保证**内存**不攒死条目。两个都要有 —— 只有 list 过滤，
    /// 一张跑一个月的表会攒下几万个再也不会回来的 id。
    pub fn reap(&self) -> usize {
        let now = self.clock.now_ms();
        let mut w = self.lock_write();
        let before = w.len();
        w.retain(|_, r| r.is_live_at(now));
        before - w.len()
    }

    /// 表里的总条数（含已过期未清理的）。测试与运维用。
    pub fn len(&self) -> usize {
        self.lock_read().len()
    }

    /// 表是否为空。
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// 一条记录的只读副本（不过期判断）。
    pub fn get(&self, id: &str) -> Option<AdapterRegistration> {
        self.lock_read().get(id).cloned()
    }

    /// 全部在线记录（按 id 排序）。装配阶段用它把现有适配器推给执行部。
    pub fn list_all_live_sorted(&self) -> Vec<AdapterRegistration> {
        self.list_live()
    }
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc as StdArc;

    fn reg(id: &str) -> AdapterRegistration {
        let mut r = AdapterRegistration::new(id, "qq", format!("QQ {id}"), "1.0.0");
        r.voice_output = true;
        r.active_sessions = 3;
        r
    }

    /// 1. 注册新增：字段与时间戳都落表。
    #[test]
    fn register_inserts_new_entry() {
        let clock = StdArc::new(ManualClock::default());
        let registry = AdapterRegistry::with_clock(clock.clone());

        let saved = registry.register(reg("qq-main"));

        assert_eq!(registry.len(), 1);
        assert_eq!(saved.last_seen_ms, clock.now_ms());
        assert_eq!(saved.registered_at_ms, clock.now_ms());
        let live = registry.list_live();
        assert_eq!(live.len(), 1);
        assert_eq!(live[0].id, "qq-main");
        assert_eq!(live[0].platform, "qq");
        assert!(live[0].voice_output);
        assert_eq!(live[0].active_sessions, 3);
    }

    /// 2. 重复注册（心跳）：刷新 last_seen，保留 registered_at。
    #[test]
    fn register_existing_refreshes_last_seen_only() {
        let clock = StdArc::new(ManualClock::default());
        let registry = AdapterRegistry::with_clock(clock.clone());

        let first = registry.register(reg("qq-main"));
        clock.advance(30_000);
        let mut beat = reg("qq-main");
        beat.active_sessions = 7;
        let second = registry.register(beat);

        assert_eq!(registry.len(), 1, "心跳不该多出一条");
        assert_eq!(second.registered_at_ms, first.registered_at_ms);
        assert_eq!(second.last_seen_ms, first.last_seen_ms + 30_000);
        assert_eq!(second.active_sessions, 7, "会话数应被最新心跳覆盖");
    }

    /// 3. 下线：存在 true / 不存在 false。
    #[test]
    fn unregister_reports_whether_it_existed() {
        let registry = AdapterRegistry::new();
        registry.register(reg("a"));
        assert!(registry.unregister("a"));
        assert!(!registry.unregister("a"), "重复下线是幂等的");
        assert!(!registry.unregister("never-seen"));
        assert!(registry.is_empty());
    }

    /// 4. list_live 过滤过期。
    #[test]
    fn list_live_hides_expired() {
        let clock = StdArc::new(ManualClock::default());
        let registry = AdapterRegistry::with_clock(clock.clone());
        registry.register(reg("alive"));
        registry.register(reg("dying"));

        // 只给 dying 续命：alive 一直没心跳。
        clock.advance(LIVENESS_TTL_MS - 1);
        registry.register(reg("dying"));
        assert_eq!(registry.list_live().len(), 2, "阈值内都算活");

        // 再走 2 毫秒：alive 超过 90 秒，dying 才 2 毫秒。
        clock.advance(2);
        let live = registry.list_live();
        assert_eq!(live.len(), 1, "过期的应从 list_live 消失");
        assert_eq!(live[0].id, "dying");
        assert_eq!(registry.len(), 2, "list_live 不清表");
    }

    /// 5. reap 返回清理数。
    #[test]
    fn reap_returns_removed_count() {
        let clock = StdArc::new(ManualClock::default());
        let registry = AdapterRegistry::with_clock(clock.clone());
        for i in 0..3 {
            registry.register(reg(&format!("old{i}")));
        }
        clock.advance(LIVENESS_TTL_MS + 1);
        registry.register(reg("fresh"));

        assert_eq!(registry.reap(), 3, "三条过期的应被清掉");
        assert_eq!(registry.reap(), 0, "再清一次是 0");
        assert_eq!(registry.len(), 1);
        assert_eq!(registry.list_live()[0].id, "fresh");
    }

    /// 6. 并发注册不出错（真实线程，不是伪并发）。
    #[test]
    fn concurrent_registers_are_safe() {
        let registry = StdArc::new(AdapterRegistry::new());
        let mut handles = Vec::new();
        for t in 0..8 {
            let r = registry.clone();
            handles.push(std::thread::spawn(move || {
                for i in 0..50 {
                    r.register(reg(&format!("t{t}-{i}")));
                }
            }));
        }
        for h in handles {
            h.join().expect("线程不该 panic");
        }
        assert_eq!(registry.len(), 8 * 50);
        assert_eq!(registry.list_live().len(), 8 * 50);
    }

    /// 额外：id 校验挡住「拼进 URL 会出事」的名字。
    #[test]
    fn adapter_id_validation_rejects_path_and_space() {
        assert!(validate_adapter_id("qq-main").is_ok());
        assert!(validate_adapter_id("tg.bot_1").is_ok());
        assert!(validate_adapter_id("").is_err());
        assert!(validate_adapter_id("   ").is_err());
        assert!(validate_adapter_id("a/b").is_err(), "斜杠会变成两段路径");
        assert!(validate_adapter_id("a b").is_err());
        assert!(validate_adapter_id("中文").is_err());
        assert!(validate_adapter_id(&"x".repeat(65)).is_err());
    }

    /// 额外：摘要只带 health 需要的五个字段。
    #[test]
    fn summary_drops_timestamps_and_counters() {
        let mut r = reg("qq-main");
        r.last_seen_ms = 123;
        r.registered_at_ms = 100;
        let s = AdapterSummary::from(&r);
        assert_eq!(s.id, "qq-main");
        assert_eq!(s.display_name, "QQ qq-main");
        assert!(s.voice_output);
        // 结构体上根本没有这三个字段，序列化也就不可能出现。
        let json = serde_json::to_value(&s).expect("摘要应能序列化");
        assert!(json.get("last_seen_ms").is_none());
        assert!(json.get("registered_at_ms").is_none());
        assert!(json.get("active_sessions").is_none());
    }
}

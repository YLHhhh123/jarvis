//! HTTP 服务模式：供外部适配器（Python / QQ / Telegram …）调用。
//!
//! # 为什么要有这一层
//!
//! `jarvis chat` 是 REPL，输入输出绑死在终端上。适配器（Python 侧）需要的是
//! 「一个进程长期活着 + 按会话发消息」的形态，所以这里把**同一套装配**
//! （[`crate::assemble`]）挂到一个 HTTP 路由上，不复制任何决策逻辑。
//!
//! # 并发模型（本文件最重要的设计）
//!
//! 分三层，层次决定锁的粒度：
//!
//! ```text
//! 进程级共享（无锁）   Orchestrator / LlmClient / StdioExecutor / Persona
//!                      —— 内部只有 Arc / 原子量 / 只读配置，天然 Send+Sync
//! 会话表（std RwLock） RwLock<HashMap<String, Arc<SessionEntry>>>
//!                      —— 只在「查表 / 插表 / 淘汰」时短暂持有，绝不跨 await
//! 会话内（tokio Mutex） SessionEntry.inner: Mutex<Session + EvolveState>
//!                      —— 同一会话的两轮必须串行，跨 await 持有
//! ```
//!
//! 三条权衡：
//!
//! 1. **会话表用 `std::sync::RwLock`**：临界区里只有 HashMap 操作，没有
//!    `.await`。用 tokio 的读写锁会让「查表」这种纳秒级操作去排队异步唤醒，
//!    白白多一次调度。**任何情况下都不能在这把锁里 await** —— 那会阻塞整个
//!    runtime 的 worker 线程。
//! 2. **会话内用 `tokio::sync::Mutex`**：一轮对话要 await LLM 和子进程，
//!    必须在 await 期间持有锁，`std::sync::Mutex` 的 guard 不是 Send，
//!    编译期就过不去（这是好事，它逼我们把选择写对）。
//! 3. **会话表存 `Arc<SessionEntry>`**：淘汰时从表里移除只是「不再被新请求
//!    找到」，正在跑的那一轮仍然握着 Arc，不会被中途抽走状态。
//!    代价是「已淘汰但仍在飞行中」的会话会多活一小会儿 —— 这是刻意的，
//!    半路清空历史比多占几 KB 危险得多。
//!
//! 不同会话之间完全并行：A 在等 LLM 时 B 照样能进来，两者不共享任何可变状态。

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, RwLock};

use anyhow::Result;
use axum::extract::rejection::JsonRejection;
use axum::extract::{Path, State};
use axum::http::StatusCode;
use axum::response::IntoResponse;
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use serde::{Deserialize, Serialize};
use tracing::{info, warn};

use crate::assemble;
use crate::config_file::AppConfig;

// ---------------------------------------------------------------------------
// 容量与淘汰参数
// ---------------------------------------------------------------------------

/// 会话空闲多久后淘汰（2 小时）。
///
/// 为什么是 2 小时而不是 30 分钟：QQ 群里一次对话常常中间隔很久再续上，
/// 太短会让「刚才说到哪了」这种追问突然失忆，用户体感是「AI 傻了」。
/// 2 小时足以覆盖一轮完整交互，又远小于「一天」那种会积累到内存吃紧的量级。
pub const IDLE_TTL_MS: i64 = 2 * 60 * 60 * 1000;

/// 会话数上限。
///
/// 1000 个会话 × 每会话最多 20 轮 × 每轮几百字符 ≈ 单进程几十 MB，
/// 对长期运行的服务是可接受的上界；再大就该考虑把历史外置到存储层了。
pub const MAX_SESSIONS: usize = 1000;

/// 后台清理间隔：每 5 分钟扫一次空闲会话。
///
/// 为什么既做「访问时顺手清」又要后台定时扫：访问时清能保证容量不会因为
/// 一批新会话涌入而突破上限（那是必须即时生效的）；但一个彻底没人访问的
/// 空闲会话只有定时器能收走 —— 少了它，服务在「夜里没人用」之后会一直
/// 占着内存直到下一个请求进来。
///
/// `pub(crate)`：`ingress::run_all` 的清理任务复用同一个间隔，
/// 两处各写一个数字迟早会漂移。
pub(crate) const SWEEP_INTERVAL_SECS: u64 = 300;

// ---------------------------------------------------------------------------
// 外壳类型
// ---------------------------------------------------------------------------

/// 进程级共享依赖。**不含任何会话状态**，可以安全地被所有请求共用。
///
/// `exec` 是 `Option`：生产路径一定 `Some`（`jarvis exec` 子进程），
/// 测试路径构造的是假执行部（`TaskExecutor` 的另一份实现），
/// 此时不需要进程句柄。用 `Option` 而不是让测试也去起子进程 ——
/// 测试不该依赖外部可执行文件。
pub struct Deps {
    pub orch: Arc<jarvis_brain::Orchestrator>,
    /// 插件启停的热切换。
    ///
    /// # 为什么它在这里而不是 `AppState`
    ///
    /// 每轮对话都要取一次快照（`run_turn` 的边界），而 `run_turn` 拿的是
    /// `&Deps` 而不是 `AppState`。放在 `Deps` 里，任务边界的语义就落在
    /// 用它的人手边。它内部是 `ArcSwap` + 原子量，`&self` 就能读，
    /// 不破坏「`Deps` 不含可变状态」那条约定的实质 —— 变的只是插件开关，
    /// 不是「这轮用哪个模型」这类装配期事实。
    pub switches: Arc<jarvis_brain::plugin::switches::PluginSwitches>,
    /// 运行中任务的插件引用登记。卸载保护靠它判断「有谁在用」。
    ///
    /// 与 `switches` 放在一起：两者都是「任务边界的插件视图」，
    /// 一个记「该用哪些」，一个记「谁正在用」。
    pub active_turns: Arc<jarvis_brain::plugin::active_turns::ActiveTurns>,
    pub exec: Option<Arc<jarvis_brain::StdioExecutor>>,
    pub persona: jarvis_brain::persona::Persona,
    /// 宿主能力的内核侧实现。
    ///
    /// # 为什么要从 `Assembled` 一路带到这里
    ///
    /// 它必须和**钩子宿主**住在同一个进程里：宿主发来的 `HostCall` 由
    /// `RemoteHookHost` 的读循环处理，那个读循环需要一个
    /// `Arc<dyn HostAbilities>`。而装配（`assemble`）是唯一一处同时看得见
    /// 工具表、人格库路径与配置的地方 —— 所以在那里造好、跟着 `Deps` 走。
    ///
    /// 用法（未来/测试里起钩子宿主时）：
    /// `crate::host_abilities::attach(&host, deps.host_abilities.clone())`。
    ///
    /// # 为什么现在它还没人读
    ///
    /// 钩子宿主在装配层还没起（`RemoteHookHost` 目前只有测试在构造）。
    /// 这条在接通的那一刻就是它的取用处；现在它由 `assemble` 填、
    /// 由测试的假宿主间接验证（见 `jarvis-brain/tests/py_host_abilities_e2e.rs`）。
    #[allow(dead_code)] // 钩子宿主接通装配时的取用处
    pub host_abilities:
        Arc<dyn jarvis_brain::plugin::host_abilities::HostAbilities>,
    pub evolve_cfg: jarvis_brain::EvolveConfig,
    pub guard: jarvis_brain::Guard,
    pub reflector: Option<Arc<jarvis_brain::Reflector>>,
    /// 供 `/v1/health` 回报，便于适配器确认「对面挂的是哪个模型」。
    pub model: String,
    /// 人格 id（未启用人格时是 `"none"`）。
    pub persona_id: String,
    /// 装配期实测的「配置生效性」事实。
    ///
    /// 放进 `Deps` 是为了让 `/v1/health` 也能回报召回条数与后端 ——
    /// serve 模式下没有 doctor 可跑，而那正是「配置改了没生效」
    /// 最难被发现的地方（服务重启了，没人知道 reads 的还是默认值）。
    pub applied: crate::config_file::AppliedFacts,
    /// OpenAI 兼容层的配置（key 表、模型 id、语音后端）。
    ///
    /// 放在 `Deps` 里而不是 `AppState` 里：它是**启动期确定的只读约定**，
    /// 与 orch / persona 同一性质；`AppState` 只装「每进程一份的可变外壳」
    /// （会话表）。混在一起会让「哪些东西会变」这件事变得含糊。
    pub openai: Arc<crate::openai_compat::CompatState>,
    /// 多智能体团队。`None` = 未启用，走原来的单大脑路径。
    ///
    /// # 为什么 orch 与 team 同时存在
    ///
    /// 两者不是「二选一」的替代品：`team` 只是一个**可选的分诊层**，
    /// 而 `orch` 仍然是执行层（团队退化路径、以及 `handle_turn_in_session`
    /// 的签名都需要它）。同 `Deps` 里放两个字段比把它做成一个 enum 简单：
    /// enum 会让每个调用点都多一层 match，而分支只有一处（`run_turn`）。
    pub team: Option<Arc<jarvis_brain::team::Supervisor>>,
    /// 团队装配摘要（`/v1/health` 用它回报，让适配器一眼看到团队组成）。
    pub team_summary: Option<String>,
    /// 插件层的健康状态（隔离形态、宿主死活）。
    ///
    /// # 为什么它必须是 `Deps` 的字段而不是 `health()` 里现算
    ///
    /// 「隔离开没开」是**装配期的事实** —— 打开之后进程内就没有
    /// `LlmClient` 了，这件事不能靠运行时推断。`health()` 只负责读。
    pub plugin_health: crate::plugin_health::PluginHealthState,
    /// 定时任务调度器的插座。
    ///
    /// # 为什么是「插座」而不是 `Option<Arc<Scheduler>>`
    ///
    /// 装配发生在 `jarvis serve` 最前面，那时还没有 `data_dir` 与
    /// `BrainHandle`（调度器要两者才能建）。而 `CronToolHandler` 必须在
    /// 装配期就挂进 `ToolDispatcher` —— dispatcher 构造后不能再加 handler。
    ///
    /// 所以装配时塞一个**空的、可后填的**插座，运行时再插上。工具调用
    /// 发生在请求期，那时它必然有值。`Deps` 的文档说它「不含可变状态」，
    /// 这里需要说明：插座是 `OnceLock`，写入只发生一次（启动期），
    /// 之后的所有读取都是纯读 —— 与 `orch` 内部那些 `Arc` 同性质。
    pub cron_slot: crate::cron::CronSlot,
    /// 知识库状态（`[knowledge] enabled`）。
    ///
    /// 它是**启动期定死的只读依赖**：装配时把 SQLite 连接、嵌入客户端、
    /// 分块参数一次定好，之后全进程只读。与 `orch` / `persona` 同性质，
    /// 而 `AppState` 装的是「每进程一份的可变外壳」（会话表、适配器表）。
    ///
    /// # 为什么必须只有一份
    ///
    /// `SqliteKbBackend` 内部是 `Mutex<Connection>`。两个入口各开一个连接
    /// 指向同一个 `.db`，SQLite 的跨连接写锁会让上传偶发
    /// `database is locked` —— 而那种错误在生产里几乎无法复现。
    pub kb: crate::kb_state::KbState,
    /// 记忆压缩器。`None` = 未启用（见 `assemble::Assembled::compressor`）。
    ///
    /// # 为什么在 `Deps` 而不是 `AppState`
    ///
    /// 它与 `kb` 同性质：**启动期装配、之后就只读**。压缩器内部的
    /// `guard` / `last_report` 是可变的，但它们由 `compress_cron` 的
    /// `CompressorState` 承载（那个是 `Arc`，与 `cron_slot` 同一形态）。
    ///
    /// 放 `Deps` 让「入口能不能起定时器」只取决于一处 ——
    /// 而放 `AppState` 会让 REPL 入口也要构造一份（它不需要）。
    pub compressor: Option<std::sync::Arc<crate::compress_cron::Compressor>>,
    /// 压缩器状态（空闲信号 + 闸门 + 最近报告）。
    ///
    /// 即使 `compressor` 是 `None` 也存在 —— 入口要往里写「最近请求
    /// 时间」与「活跃轮数」，而那两个信号在不压缩时也该被记录。
    pub compressor_state: std::sync::Arc<crate::compress_cron::CompressorState>,
}

impl Deps {
    /// 从装配结果构造。`persona_id` 取配置里的原始值，不做 trim ——
    /// health 是给人看的，如实回报比漂亮更重要。
    pub fn from_assembled(a: assemble::Assembled, cfg: &AppConfig) -> Self {
        let persona_id = if cfg.persona.default_persona_id.trim().is_empty() {
            "none".to_string()
        } else {
            cfg.persona.default_persona_id.clone()
        };
        Self {
            switches: a.switches.clone(),
            active_turns: a.active_turns.clone(),
            orch: a.orch,
            exec: Some(a.exec),
            persona: a.persona,
            host_abilities: a.host_abilities,
            evolve_cfg: a.evolve_cfg,
            guard: a.guard,
            reflector: a.reflector,
            model: cfg.llm.model.clone(),
            persona_id,
            applied: a.applied,
            openai: Arc::new(crate::openai_compat::CompatState::from_config(cfg)),
            plugin_health: a.plugin_health,
            team: a.team,
            team_summary: a.team_summary,
            // 装配期只是建一个空插座；调度器由入口在拿到 data_dir 与
            // brain 之后插上（见 `cron::CronSlot` 的文档）。
            cron_slot: a.cron_slot,
            kb: a.kb,
            compressor: a.compressor,
            compressor_state: a.compressor_state,
        }
    }
}

/// 一个会话的全部可变状态。
///
/// 为什么 `Session` 和 `EvolveState` 放在同一把锁里：它们虽然语义不同，
/// 但**总是成对推进**（推一轮历史 + 可能反思一次）。拆成两把锁会出现
/// 「历史推了、反思没跑」的中间态，而反思的触发条件恰恰是轮数 ——
/// 那种错位只能在事后靠日志猜。合并锁让「一轮」成为原子操作。
pub(crate) struct SessionInner {
    session: jarvis_brain::Session,
    evolve: jarvis_brain::EvolveState,
}

/// 会话表里的一项。
///
/// `last_active` 用原子量而不是放进 Mutex：空闲淘汰扫描时不能去抢每会话的
/// 对话锁 —— 那会把「后台清理」变成「阻塞正在进行的对话」。
/// 一个 i64 的时间戳用原子读写就够，不需要和对话状态保持严格一致。
pub(crate) struct SessionEntry {
    inner: tokio::sync::Mutex<SessionInner>,
    last_active: AtomicI64,
}impl SessionEntry {
    fn new(now_ms: i64) -> Self {
        Self {
            inner: tokio::sync::Mutex::new(SessionInner {
                session: jarvis_brain::Session::with_default_config(),
                evolve: jarvis_brain::EvolveState::new(),
            }),
            last_active: AtomicI64::new(now_ms),
        }
    }

    fn touch(&self, now_ms: i64) {
        self.last_active.store(now_ms, Ordering::Relaxed);
    }

    fn last_active(&self) -> i64 {
        self.last_active.load(Ordering::Relaxed)
    }
}

/// 多会话状态。
///
/// 懒创建 + 空闲淘汰 + 容量上限，三条策略都集中在 [`Self::get_or_create`]
/// 这一个入口上：调用方只表达「我要这个会话」，不关心它是新建的还是复用的，
/// 也不关心刚刚顺手清掉了谁。
pub(crate) struct Sessions {
    map: RwLock<HashMap<String, Arc<SessionEntry>>>,
    idle_ttl_ms: i64,
    max_sessions: usize,
}

impl Sessions {
    pub(crate) fn new(max_sessions: usize, idle_ttl_ms: i64) -> Self {
        Self {
            map: RwLock::new(HashMap::new()),
            idle_ttl_ms,
            // 0 会被解释成「立刻清空一切」，那是配置事故而不是意图，兜底成 1。
            max_sessions: max_sessions.max(1),
        }
    }

    /// 取会话，没有就建。
    ///
    /// 顺序：**先清空闲 → 再查 → 插入 → 超限淘汰最久未用**。
    /// 先清空闲再判容量，是为了让「一夜没人用」的服务不必为已经死掉的会话
    /// 挤掉活着的会话。
    pub(crate) fn get_or_create(&self, id: &str) -> Arc<SessionEntry> {
        let now = now_ms();
        self.sweep_idle(now);

        // 读锁快路径：绝大多数请求都命中已存在的会话。
        if let Some(e) = self.map.read().expect("会话表读锁未中毒").get(id) {
            e.touch(now);
            return e.clone();
        }

        // 写锁慢路径：这里必须重新查一次 —— 两次加锁之间可能有另一个
        // 请求已经把这个 id 插进去了（并发首访同一会话是很常见的，
        // 比如适配器重试）。
        let mut w = self.map.write().expect("会话表写锁未中毒");
        if let Some(e) = w.get(id) {
            e.touch(now);
            return e.clone();
        }
        let entry = Arc::new(SessionEntry::new(now));
        w.insert(id.to_string(), entry.clone());
        self.evict_over_capacity(&mut w, id);
        entry
    }

    /// 超限时丢掉最久未活动的会话。`keep` 是刚插入的 id，永不淘汰。
    ///
    /// 为什么用 LRU 而不是「随机丢一个」：适配器侧的 session_id 是稳定的
    /// （`qq:123456`），丢随机一个的后果是「某个用户突然失忆」且无法预测；
    /// LRU 至少保证「最近还在说话的人不会被踢掉」。
    fn evict_over_capacity(&self, map: &mut HashMap<String, Arc<SessionEntry>>, keep: &str) {
        while map.len() > self.max_sessions {
            let victim = map
                .iter()
                .filter(|(k, _)| k.as_str() != keep)
                .min_by_key(|(_, v)| v.last_active())
                .map(|(k, _)| k.clone());
            match victim {
                Some(k) => {
                    // 只从表里移除；若该会话正在飞行中，它手里的 Arc 仍然有效。
                    map.remove(&k);
                    info!(session = %k, "会话数超限，淘汰最久未用");
                }
                // 只剩 keep 自己（max_sessions=1 且刚插入）：不能再删了。
                None => break,
            }
        }
    }

    /// 清掉所有空闲超过 TTL 的会话。
    ///
    /// 返回被清掉的 id 数量。这个函数是同步的（不 await），因为它只动表。
    ///
    /// `pub(crate)`：`ingress::run_all` 的后台清理任务要用它 ——
    /// 两个入口跑在同一个进程里时，只清一次就够，不该由每个入口各起一个定时器
    /// （那会让「空闲淘汰」的节奏取决于起了几个入口）。
    pub(crate) fn sweep_idle(&self, now_ms: i64) -> usize {
        let mut w = self.map.write().expect("会话表写锁未中毒");
        let before = w.len();
        let ttl = self.idle_ttl_ms;
        w.retain(|_, v| now_ms.saturating_sub(v.last_active()) <= ttl);
        let removed = before - w.len();
        if removed > 0 {
            info!(removed, remaining = w.len(), "空闲会话已清理");
        }
        removed
    }

    /// 删除一个会话并返回它原有的轮数。
    ///
    /// 不存在时返回 0 —— 契约要求「不存在的会话回 cleared: 0」，而不是 404。
    /// 理由：清理是幂等操作，适配器重试 / 双端同时清理都不该报错。
    ///
    /// `pub(crate)`：`brain_stdin` 的 `cancel` 帧要用它（stdio 侧的
    /// 「清会话」与 HTTP 侧是同一份语义，不能各写一遍）。
    pub(crate) async fn clear(&self, id: &str) -> usize {
        let removed = self
            .map
            .write()
            .expect("会话表写锁未中毒")
            .remove(id);
        match removed {
            Some(e) => {
                // 锁住是为了读出「清掉了几轮」；拿不到锁说明还有一轮在飞，
                // 这里等它结束 —— 清空语义必须是确定的，不能报一个估算值。
                let g = e.inner.lock().await;
                g.session.len()
            }
            None => 0,
        }
    }

    /// 只读地取一个已存在的会话（**不创建**）。
    ///
    /// # 为什么必须和 `get_or_create` 分开
    ///
    /// 查询接口的语义是「看看有没有」，而 `get_or_create` 是「没有就建一个」。
    /// 用后者实现查询会让「查一个不存在的会话」在表里留下一条空记录 ——
    /// 空闲淘汰与容量上限都要多管一个本来不该存在的东西，而且第二次查
    /// 会从「不存在」变成「存在但 0 轮」，前端的状态判断直接失真。
    ///
    /// # 锁的两层
    ///
    /// 表锁只在 `map.read()` 里做一次 HashMap 查找，不跨 await；
    /// 会话锁（tokio Mutex）跨 await 持有 —— 因为要等正在飞行的那一轮
    /// 结束才能读到确定的历史，这与 `clear` 是同一条理由。
    ///
    /// 返回 `(历史快照, 最近活跃时间戳)`。会话不存在时返回 `None`。
    pub(crate) async fn peek(&self, id: &str) -> Option<(SessionSnapshot, i64)> {
        let entry = self
            .map
            .read()
            .expect("会话表读锁未中毒")
            .get(id)
            .cloned()?;
        let last_active = entry.last_active();
        let g = entry.inner.lock().await;
        Some((SessionSnapshot::from(&g.session), last_active))
    }

    /// 只在测试里用：断言淘汰后表的大小。
    ///
    /// `pub(crate)`：`ingress` 的测试要断言「两个入口共享同一张会话表」。
    #[cfg(test)]
    pub(crate) fn len(&self) -> usize {
        self.map.read().expect("会话表读锁未中毒").len()
    }
}

/// 一个会话历史的只读快照。
///
/// 为什么不直接把 `Vec<Turn>` 传出去：`Turn` 是 `jarvis-brain` 的类型，
/// HTTP 层的线路契约不该反向依赖内核的具体类型（改内核字段名会破坏协议）。
/// 多一层自己的结构体，字段名就成了**契约**而不是实现细节。
#[derive(Debug, Clone)]
pub(crate) struct SessionSnapshot {
    pub turns: Vec<SessionTurnWire>,
    pub summary: Option<SessionSummaryWire>,
}

impl From<&jarvis_brain::Session> for SessionSnapshot {
    fn from(s: &jarvis_brain::Session) -> Self {
        Self {
            turns: s
                .turns()
                .iter()
                .map(|t| SessionTurnWire {
                    user: t.user.clone(),
                    assistant: t.assistant.clone(),
                    at_ms: t.at_ms,
                    executed: t.executed,
                })
                .collect(),
            summary: s.summary().map(|sum| SessionSummaryWire {
                text: sum.text.clone(),
                covered_turns: sum.covered_turns,
            }),
        }
    }
}

// ---------------------------------------------------------------------------
// 线路契约
// ---------------------------------------------------------------------------

#[derive(Debug, Deserialize)]
struct ChatRequest {
    /// 会话标识（适配器侧稳定 id，如 `qq:123456`）。
    #[serde(default)]
    session_id: String,
    #[serde(default)]
    text: String,
    /// 以下三个只用于日志与钩子身份，当前不影响决策。
    #[serde(default)]
    user_id: String,
    #[serde(default)]
    platform: String,
    /// 群 / 频道 id。私聊时省略或留空。
    ///
    /// # 为什么这个字段必须由适配器显式给
    ///
    /// `session_id` 的形状是 `qq:123456` —— 那一串**既可能是私聊对方，
    /// 也可能是一个群号**，内核无从区分。从里面猜哪一段是群是危险的：
    /// 猜错的后果是「按群白黑名单」类插件把私聊当成群，
    /// 或者把群当成私聊绕过了限制。
    ///
    /// 所以不猜。适配器知道这条消息来自哪里，由它显式填。
    /// 不填就是不知道，插件据此走「无法判定」分支。
    #[serde(default)]
    group_id: String,
}

#[derive(Debug, Serialize)]
struct ChatResponse {
    reply: String,
    executed: bool,
    task_id: Option<String>,
    elapsed_ms: u64,
    /// 这一轮要不要真的发出去。
    ///
    /// # 为什么 `/v1/chat` 必须带这个键
    ///
    /// 适配器（QQ / Telegram / CLI）都走这个端点。静默拦截
    /// （`ignore-user` / `group-llm-guard`）的全部意义就是「别发」——
    /// 而适配器只靠 `reply` 是否为空分不清「静默」与「模型说了个空串」。
    /// 显式一个布尔，适配器只需要判它。
    ///
    /// **这个键始终存在**（缺省 `true`），与 `usage` 同一条约定：
    /// 老适配器读不到它时按「发」处理，行为逐字不变。
    spoken: bool,
    /// 本轮累计的 LLM 用量。
    ///
    /// # 为什么 `/v1/chat` 也要带
    ///
    /// 这个端点与 `/v1/chat/completions` 共用同一份 `run_turn`，
    /// 也就是说「一轮对话」的成本是同一个东西。只在一个端点报、
    /// 另一个不报，会让按入口分别统计的适配器侧算出的账对不上。
    ///
    /// 字段名与 OpenAI 的 `usage` 一致（`prompt_tokens` /
    /// `completion_tokens` / `total_tokens`），并在有明细时附带
    /// `prompt_tokens_details` / `completion_tokens_details` ——
    /// 适配器不需要为两个端点写两套解析。
    ///
    /// **这个键始终存在**（哪怕全 0）：它是计量契约的一部分，
    /// 不是「可选扩展」。客户端读不到它时会以为服务端不支持计量，
    /// 而实际上只是这一轮没拿到计数。「全 0 存在」= 明确的「我不知道」。
    usage: UsageWire,
    /// 本轮委派记录。**没有委派时整键不出现**（不是空数组）——
    /// 与 `jarvis.transcription` 同一条约定：向后兼容靠的是「键不存在」，
    /// 不是「键存在但为空」。
    #[serde(skip_serializing_if = "Vec::is_empty")]
    delegations: Vec<DelegationWire>,
}

/// `usage` 在 `/v1/chat` 响应里的形状。
///
/// 与 `/v1/chat/completions` 的 `usage` **逐字段一致**，
/// 只是这里是强类型而不是 `serde_json::Value`。
#[derive(Debug, Serialize)]
struct UsageWire {
    prompt_tokens: u64,
    completion_tokens: u64,
    /// 与 OpenAI 一致：`prompt + completion`（不含 reasoning / cached，
    /// 那两个是子集，加进来就是重复计数）。
    total_tokens: u64,
    /// 缓存命中量。上游没报时整键不出现（区别于「报了 0」）。
    #[serde(skip_serializing_if = "Option::is_none")]
    prompt_tokens_details: Option<CachedTokensWire>,
    /// 推理 token。上游没报时整键不出现。
    #[serde(skip_serializing_if = "Option::is_none")]
    completion_tokens_details: Option<ReasoningTokensWire>,
}

#[derive(Debug, Serialize)]
struct CachedTokensWire {
    cached_tokens: u64,
}

#[derive(Debug, Serialize)]
struct ReasoningTokensWire {
    reasoning_tokens: u64,
}

impl From<&jarvis_brain::LlmUsage> for UsageWire {
    fn from(u: &jarvis_brain::LlmUsage) -> Self {
        Self {
            prompt_tokens: u.prompt_tokens,
            completion_tokens: u.completion_tokens,
            total_tokens: u.total(),
            // 0 表示「上游没给」。给 `None` 让整键消失，
            // 客户端因此能区分「这个网关不报缓存」与「这次没命中缓存」。
            prompt_tokens_details: (u.cache_hit_tokens > 0).then_some(CachedTokensWire {
                cached_tokens: u.cache_hit_tokens,
            }),
            completion_tokens_details: (u.reasoning_tokens > 0).then_some(ReasoningTokensWire {
                reasoning_tokens: u.reasoning_tokens,
            }),
        }
    }
}

/// 委派记录在响应里的形状。
///
/// 只带四个字段（agent / elapsed_ms / executed / ok），**不带 task 与 output**：
/// 那是智能体的内部工作内容，出现在每条对话的响应里会让响应体膨胀
/// 且泄漏中间过程。要排查细节看日志（`agent=` 字段）。
#[derive(Debug, Serialize)]
struct DelegationWire {
    agent: String,
    elapsed_ms: u64,
    executed: bool,
    ok: bool,
}

impl From<&jarvis_brain::team::DelegationResult> for DelegationWire {
    fn from(d: &jarvis_brain::team::DelegationResult) -> Self {
        Self {
            agent: d.agent_id.clone(),
            elapsed_ms: d.elapsed_ms,
            executed: d.executed,
            ok: d.is_ok(),
        }
    }
}

#[derive(Debug, Serialize)]
struct HealthResponse {
    ok: bool,
    version: &'static str,
    model: String,
    persona: String,
    /// 召回条数上限的**生效值**（不是配置值）。
    ///
    /// serve 模式下没有 doctor 可跑，而「配置改了没生效」恰恰在这里
    /// 最难被发现：服务重启了，配置看着也对，但读的还是默认值。
    /// 把这个值放进 health，适配器或运维一个 curl 就能核对。
    #[serde(skip_serializing_if = "Option::is_none")]
    recall_limit: Option<usize>,
    /// 实际使用的召回后端（`vector` / `keyword`）。
    #[serde(skip_serializing_if = "Option::is_none")]
    recall_backend: Option<String>,
    /// 执行部报告的并发上限。
    #[serde(skip_serializing_if = "Option::is_none")]
    exec_max_concurrent: Option<u32>,
    /// 执行部自报的可用 shell 列表（握手 `Ready.capabilities.shells`）。
    ///
    /// 为什么要单独加这个键：前端此前只能写死 `cmd · powershell`，
    /// 而真实的 shell 取决于执行部跑在什么平台上（Windows / Linux / 容器）。
    /// 写死一个值比不显示更糟 —— 用户会以为「它只能用 cmd」。
    /// `None`（键不出现）= 执行部没连上（测试替身就是这种形态）。
    #[serde(skip_serializing_if = "Option::is_none")]
    exec_shells: Option<Vec<String>>,
    /// 团队装配摘要。`None` = 团队未启用（键不出现）。
    ///
    /// 放进 health 的理由与 `recall_backend` 一样：serve 模式下没有 doctor，
    /// 而「团队开了没有、有哪几个智能体」是排查「为什么它没有分诊」的第一问。
    #[serde(skip_serializing_if = "Option::is_none")]
    team: Option<String>,
    /// 插件层健康：panic 计数、熔断列表、隔离形态。
    ///
    /// # 为什么这些必须报出来
    ///
    /// 崩溃防护做了三层，但此前**没有任何出口能看见它们的实际状态**：
    /// 插件崩了 10 次日志里有、熔断之后调用全被拒但从外部看只是「变慢了」、
    /// 隔离开没开只能翻配置。这三件事都该在一个 GET 里看到。
    plugins: crate::ingress::PluginHealth,
    /// 已注册且在线的适配器。
    ///
    /// # 为什么是 `Option` 而不是空数组
    ///
    /// `None`（键不出现）= **一个适配器都没注册过**，与 `Some(vec![])`
    /// 是同一件事，但前者让「这个版本的后端根本不支持注册表」与
    /// 「支持但没人接」在响应形状上区分得开 —— 前端判断版本时不必
    /// 去嗅探别的字段。
    ///
    /// 空数组也照发：它表达「注册表在，但此刻一个都不在线」，
    /// 这比「键不存在」更有信息量（后者会被误读成「后端太旧」）。
    #[serde(skip_serializing_if = "Option::is_none")]
    adapters: Option<Vec<crate::adapter_registry::AdapterSummary>>,
}

#[derive(Debug, Serialize)]
struct ClearResponse {
    ok: bool,
    cleared: usize,
}

/// `GET /v1/session/{id}` 里的一轮历史。
///
/// 字段名与 `jarvis_brain::Turn` 一一对应（`at_ms` 是 unix 毫秒），
/// 不做重命名：前端要按时间排序，名字对不上就得靠猜。
#[derive(Debug, Clone, Serialize)]
struct SessionTurnWire {
    user: String,
    assistant: String,
    at_ms: i64,
    executed: bool,
}

/// 被压缩掉的更早历史（`Session::summary()`）。
///
/// `None` = 这个会话还没做过摘要（轮数没到阈值），此时 `turns` 就是全部历史。
#[derive(Debug, Clone, Serialize)]
struct SessionSummaryWire {
    text: String,
    covered_turns: usize,
}

/// `GET /v1/session/{id}` 的响应。
///
/// `session_id` 回的是**后端真正使用的那个 id**（可能带 key 命名空间前缀），
/// 而不是 URL 里的那段 —— 调用方据此才知道「我查的到底是哪一份历史」。
#[derive(Debug, Serialize)]
struct SessionInfoResponse {
    ok: bool,
    session_id: String,
    exists: bool,
    turn_count: usize,
    turns: Vec<SessionTurnWire>,
    #[serde(skip_serializing_if = "Option::is_none")]
    summary: Option<SessionSummaryWire>,
    /// 最近一次活跃的 unix 毫秒。前端可以据此判断「这份历史是不是已经凉了」。
    last_active_ms: i64,
}

#[derive(Debug, Serialize)]
struct ErrorBody {
    error: String,
    code: &'static str,
}

/// 统一错误响应：`(HTTP 状态, {"error": ..., "code": ...})`。
///
/// `code` 用 `&'static str` 而不是 `String`：错误码是**协议的一部分**，
/// 应该是编译期常量，避免随手拼出 `"Internal"` / `"internal"` 两种写法
/// 让适配器侧的大小写匹配失效。
pub(crate) fn error_response(
    status: StatusCode,
    msg: impl Into<String>,
    code: &'static str,
) -> impl IntoResponse {
    (status, Json(ErrorBody { error: msg.into(), code }))
}

// ---------------------------------------------------------------------------
// 一轮对话的执行（两条路由共用）
// ---------------------------------------------------------------------------

/// 在给定会话上跑一轮。
///
/// 抽出来的原因：`/v1/chat` 与 `/v1/chat/completions` 的**决策逻辑完全一样**，
/// 差别只在请求/响应的形状。如果各写一份，某天修了锁粒度或超时，
/// 另一条路就会悄悄落后 —— 而这类分叉在线上表现为「一个接口正常、另一个偶发卡死」。
///
/// `system_prompt` 是 OpenAI 协议里 `role=system` 的那几段。
/// 它被**拼进人格核心**而不是拼进 `user_text`：jarvis 的提示词模板把人格段和
/// 用户发言段放在不同位置，塞错地方会让模型把系统指令当成「用户在提要求」。
///
/// # 音频分流（`audio` 非空时）
///
/// 纯文本走 [`jarvis_brain::handle_turn_in_session`]（老路径，零改动）；
/// 带音频走 [`jarvis_brain::handle_turn_in_session_with_media`] —— 后者内部
/// 先转写再走**同一套**「取历史 → 调编排 → 记入会话 → 反思」流程，
/// 所以两条路的会话语义完全一致（历史里存的是转写文本，不是占位符）。
///
/// 为什么分流点放在这里而不是 handler 里：`/v1/chat` 与 `/v1/chat/completions`
/// 共用这一个函数，分流放在这里，两条协议入口就自动都支持音频，
/// 也不会出现「一条修了另一条忘了」的分叉。
pub(crate) async fn run_turn(
    deps: &Deps,
    entry: &SessionEntry,
    system_prompt: Option<&str>,
    user_text: &str,
    audio: Vec<jarvis_brain::AudioInput>,
) -> jarvis_brain::Result<TurnResult> {
    run_turn_streaming(deps, entry, system_prompt, user_text, audio, None).await
}

/// 带身份信息的一轮。
///
/// # 为什么身份要单独一个入口而不是加进 `run_turn` 的参数表
///
/// `run_turn` 有 4 个调用点（`/v1/chat`、stdio 帧、OpenAI 兼容 ×2）。
/// 其中 `/v1/chat` 与 stdio 帧**手里就有** `user_id` / `platform`，
/// 而 OpenAI 兼容那条路只有 `user`（它同时被当成 session 的一部分）。
/// 把身份做成可选参数，让每个入口自己决定能报什么，而不是逼所有
/// 调用点传一个 `TurnIdentity::default()`。
///
/// # 身份从哪来（如实说明）
///
/// | 字段 | `/v1/chat` | stdio 帧 | OpenAI 兼容 |
/// |---|---|---|---|
/// | `sender_id` | `req.user_id` | `req.user_id` | `req.user` |
/// | `platform` | `req.platform` | `req.platform` | `metadata.platform` |
/// | `group_id` | **没有** | **没有** | **没有** |
/// | `session_id` | 有 | 有 | 有 |
///
/// `group_id` 在三个入口的协议里**都不存在** —— 现有协议只有
/// `session_id`，而它的形状（`qq:123456`）无法区分私聊与群。
/// 所以这里只透传调用方能给的，`group_id` 一律留 `None`。
pub(crate) async fn run_turn_with_ident(
    deps: &Deps,
    entry: &SessionEntry,
    system_prompt: Option<&str>,
    user_text: &str,
    audio: Vec<jarvis_brain::AudioInput>,
    ident: jarvis_brain::TurnIdentity,
) -> jarvis_brain::Result<TurnResult> {
    run_turn_streaming_with_ident(
        deps,
        entry,
        system_prompt,
        user_text,
        audio,
        None,
        ident,
    )
    .await
}

/// 带流式的一轮。
///
/// # `sink` 为 `None` 时行为与 [`run_turn`] 逐字相同
///
/// 这不是巧合 —— `run_turn` 就是它的薄包装。这样两条路径的会话历史、
/// 反思、活跃轮次登记全部走同一份代码，不存在「流式下漏了什么」的
/// 分叉风险。
///
/// # 哪些分支能真流式
///
/// * **团队路径**：透传给 `handle_team_turn_in_session_streaming`；
/// * **纯文本路径**：透传给 `handle_turn_in_session_streaming`；
/// * **带音频路径**：**不能** —— 转写要先跑完才知道用户说了什么，
///   而那时回复还没开始生成。这里退化成非流式，拿到结果后整段交给
///   sink。语音用户看不到逐字效果，但他本来就等了一段转写时间。
#[allow(clippy::too_many_arguments)]
pub(crate) async fn run_turn_streaming(
    deps: &Deps,
    entry: &SessionEntry,
    system_prompt: Option<&str>,
    user_text: &str,
    audio: Vec<jarvis_brain::AudioInput>,
    sink: Option<&mut (dyn for<'a> FnMut(&'a str) + Send)>,
) -> jarvis_brain::Result<TurnResult> {
    run_turn_streaming_with_ident(
        deps,
        entry,
        system_prompt,
        user_text,
        audio,
        sink,
        jarvis_brain::TurnIdentity::default(),
    )
    .await
}

/// 带身份信息的 [`run_turn_streaming`]。
///
/// `ident` 逐个透传给会话层的每个入口 —— 钩子的 `ident` 字段就是从这里来的。
#[allow(clippy::too_many_arguments)]
pub(crate) async fn run_turn_streaming_with_ident(
    deps: &Deps,
    entry: &SessionEntry,
    system_prompt: Option<&str>,
    user_text: &str,
    audio: Vec<jarvis_brain::AudioInput>,
    mut sink: Option<&mut (dyn for<'a> FnMut(&'a str) + Send)>,
    ident: jarvis_brain::TurnIdentity,
) -> jarvis_brain::Result<TurnResult> {
    // 每轮按需拼一份人格副本：`Persona` 只有几个字段 + 一个小 Vec，
    // clone 的代价远小于在共享 `Deps` 上挂一把可写锁。
    let persona_owned;
    let persona: &jarvis_brain::persona::Persona = match system_prompt {
        Some(sys) if !sys.trim().is_empty() => {
            let mut p = deps.persona.clone();
            p.core = if p.core.trim().is_empty() {
                sys.trim().to_string()
            } else {
                format!("{}\n\n【本次会话的额外指令】\n{}", p.core.trim(), sys.trim())
            };
            persona_owned = p;
            &persona_owned
        }
        _ => &deps.persona,
    };

    // 本轮插件的快照。任务边界锁定，中途改动不影响这一轮。
    //
    // `guard` 在这里只是个提醒：真正要用插件状态的地方从 `turn.plugins()`
    // 取，不要读 `deps.switches.current()` —— 那会在跑到一半时看到新值，
    // 与「任务边界同步」的语义矛盾。见 `plugin::switches` 的模块文档。
    let turn = deps.switches.begin_turn("turn");
    let plugins = turn.plugins();

    // 登记「这个任务正在用这些插件」。
    //
    // # 为什么要单独登记，`turn` 已经持有快照了不是吗
    //
    // 快照只在**本任务内部**可见。卸载操作在别的地方发起（HTTP handler），
    // 它需要回答「现在能不能卸 X」—— 那必须有一个跨任务可见的登记表。
    //
    // # 登记的是「启用的插件」而不是「全部插件」
    //
    // 卸载一个本任务根本没用的插件，不该被拦住。只有「正在用」才拦。
    let turn_id = format!("turn-{}", uuid::Uuid::new_v4());
    let enabled: Vec<String> = plugins.filter_enabled(plugins.all_ids());
    deps.active_turns.begin(&turn_id, enabled);

    // 喂空闲信号给记忆压缩定时器：这一轮开始了，所以「现在不空闲」。
    //
    // # 为什么是两处（开始 + 结束）而不是只在开始时
    //
    // 压缩的判据是 `active_turns == 0` **且** 静默窗口已过。只写开始
    // 会让 `last_request_at` 停在这一轮的开头 —— 而那一轮可能跑几分钟
    // （LLM 慢），压缩会在它跑到一半时「看到静默够了」并开跑。
    // 结束时再记一次把窗口往后推，两个信号合起来才是「真的没人用」。
    //
    // 轮数用 `active_turns.len()` 读回来（而不是自己维护计数）：
    // 那一份是**权威**（卸载保护也在用它），自己再数一遍迟早对不上。
    deps.compressor_state.note_request(now_ms());
    deps.compressor_state
        .set_active_turns(deps.active_turns.len());

    // 注销用**独立函数**做，不依赖 RAII 的 drop 时机。
    //
    // # 为什么不用守卫对象
    //
    // 实测三次尝试全部失败：`let _x = Guard{..}`、加 `touch()` 造使用点、
    // `Vec<Guard>` 加末尾 drain —— 编译器在 async 状态机里都把「此后不再
    // 被读取」的局部变量提前结束掉了。证据很硬：begin 写入 n=3，
    // 紧接着 HTTP 查询读到 n=0，两次打印的 Arc 指针完全相同（同一对象）。
    //
    // 那说明问题不是「两份数据」，纯粹是 **drop 发生在 begin 之后立刻**。
    //
    // # 这个函数没有提前返回
    //
    // `run_turn` 的返回路径只有末尾一处 `result`（中间只有 `match`
    // 兜住所有分支，没有 `?` 也没有 `return`）。所以「末尾调一次 end」
    // 就覆盖了全部路径 —— 不需要 RAII 那样的守卫。
    //
    // 如果将来这个函数加了 `?` 或 `return`，这行 end 就会漏 ——
    // 那时的做法是把它包进一个 `async` 内层函数，由外层统一 end。

    // 锁住本会话：同一 session_id 的并发请求在这里排队，不同会话互不影响。
    let mut guard = entry.inner.lock().await;
    let SessionInner { session, evolve } = &mut *guard;

    // 团队启用时走团队路径；否则走原来的单大脑路径。
    //
    // 用 `match` 分两支而不是套 `Option`：未启用那支与改造前**逐字相同**，
    // 这样「不配 [team] 时行为不变」在 code review 里是可以肉眼看出来的，
    // 而不是靠「我相信 Option 分支不会执行」。
    let result = match deps.team.as_deref() {
        Some(sup) => {
            let mut input = if audio.is_empty() {
                jarvis_brain::TurnInput::text(user_text)
            } else {
                let mut i = jarvis_brain::TurnInput::text(user_text);
                i.audio = audio;
                i
            };
            // 身份从 `TurnInput` 走：`handle_team_turn_in_session*` 从
            // `input.ident` 取它，再透传给主管与编排器。
            input.ident = ident.clone();
            // 团队路径同样支持流式：sink 只接主代理的最终生成，
            // 子智能体的产出照旧汇总成 delegations（见 supervisor 文档）。
            match sink.as_mut() {
                Some(s) => {
                    jarvis_brain::handle_team_turn_in_session_streaming(
                        sup,
                        session,
                        evolve,
                        &deps.evolve_cfg,
                        &deps.guard,
                        deps.reflector.as_deref(),
                        &persona.core,
                        persona,
                        input,
                        &mut **s,
                    )
                    .await
                }
                None => {
                    jarvis_brain::handle_team_turn_in_session(
                        sup,
                        session,
                        evolve,
                        &deps.evolve_cfg,
                        &deps.guard,
                        deps.reflector.as_deref(),
                        &persona.core,
                        persona,
                        input,
                    )
                    .await
                }
            }
            .map(|out| TurnResult {
                outcome: out.clone().into_turn_outcome(),
                delegations: out.delegations,
            })
        }
        None => {
            if audio.is_empty() {
                // 纯文本。有 sink 走流式入口，没有就走原来的 ——
                // 两条路的会话历史/反思逻辑在同一份代码里（见 session.rs）。
                match sink.as_deref_mut() {
                    Some(s) => {
                        jarvis_brain::handle_turn_in_session_streaming(
                            &deps.orch,
                            session,
                            evolve,
                            &deps.evolve_cfg,
                            &deps.guard,
                            deps.reflector.as_deref(),
                            &persona.core,
                            persona,
                            {
                                let mut i = jarvis_brain::TurnInput::text(user_text);
                                i.ident = ident.clone();
                                i
                            },
                            s,
                        )
                        .await
                    }
                    None => {
                        // 非流式路径没有 `TurnInput` 入口（老 API 收 `&str`），
                        // 所以走带 ident 的变体。
                        jarvis_brain::handle_turn_in_session_with_ident(
                            &deps.orch,
                            session,
                            evolve,
                            &deps.evolve_cfg,
                            &deps.guard,
                            deps.reflector.as_deref(),
                            &persona.core,
                            persona,
                            user_text,
                            &ident,
                        )
                        .await
                    }
                }
                .map(|outcome| TurnResult {
                    outcome,
                    delegations: Vec::new(),
                })
            } else {
                // 带音频：文本 + 音频一起交给大脑，由它转写并拼成这一轮的原话。
                // `TurnInput::text` 保证文本原样（可能为空 —— 纯语音输入是合法的）。
                let mut input = jarvis_brain::TurnInput::text(user_text);
                input.audio = audio;
                input.ident = ident.clone();
                jarvis_brain::handle_turn_in_session_with_media(
                    &deps.orch,
                    session,
                    evolve,
                    &deps.evolve_cfg,
                    &deps.guard,
                    deps.reflector.as_deref(),
                    &persona.core,
                    persona,
                    input,
                )
                .await
                .map(|outcome| TurnResult {
                    outcome,
                    delegations: Vec::new(),
                })
            }
        }
    };

    if result.is_ok() {
        entry.touch(now_ms());
    }

    // 手动注销（不用 RAII —— 见上面关于 drop 时机的说明）。
    deps.active_turns.end(&turn_id);

    // 这一轮结束了：再喂一次空闲信号。
    //
    // # 为什么结束时要再写一次 `note_request`
    //
    // 一轮可能跑几分钟。只在开始时写的话，`last_request_at` 会停留在
    // 那一轮的开头 —— 于是「跑了 6 分钟的一轮」在第 5 分钟就满足了
    // 「静默 5 分钟」，压缩会在它还在跑时开跑（抢写锁）。
    // 结束时把窗口往后推，才真的是「这一轮结束之后又静默了 N 分钟」。
    //
    // 轮数读 `active_turns.len()`（权威值），不自己维护计数。
    deps.compressor_state.note_request(now_ms());
    deps.compressor_state
        .set_active_turns(deps.active_turns.len());

    result
}

/// 一轮的结果：通用形状 + 团队专属的委派明细。
///
/// # 为什么不直接把 `delegations` 塞进 `TurnOutcome`
///
/// `TurnOutcome` 是「一轮对话」的通用形状，所有非团队路径（chat / 适配器 /
/// 773 个测试）都在用它。给它加一个恒为空的 `Vec` 字段，会让每个构造点
/// 都要多写一行，而且没人知道它什么时候该有值。
///
/// 所以这里用一个**薄包装**：通用部分保持原样（`outcome`），
/// 团队专属部分（`delegations`）单列。代价是调用方多写一层 `.outcome`，
/// 换来的是「委派是可选能力」在类型上是显式的。
pub(crate) struct TurnResult {
    pub outcome: jarvis_brain::TurnOutcome,
    pub delegations: Vec<jarvis_brain::team::DelegationResult>,
}

// ---------------------------------------------------------------------------
// 路由
// ---------------------------------------------------------------------------

#[derive(Clone)]
pub(crate) struct AppState {
    pub(crate) deps: Arc<Deps>,
    pub(crate) sessions: Arc<Sessions>,
    /// 可热重载的配置。
    ///
    /// # 为什么 `deps` 里还有一份配置
    ///
    /// 迁移是渐进的（见 [`Deps::model`] 等字段）。`deps` 里那些是**启动期
    /// 定死的生效值**（模型名、人格 id、CompatState 的 key 表），
    /// 它们在本次改造范围内换不掉。`ReloadableState` 是**文件里现在写着什么**。
    ///
    /// 两者刻意同时存在：`/v1/health` 报的是「实际在用的」（`deps`），
    /// `/v1/config` 报的是「文件里的」（`state`）。混成一份会让
    /// 「改了配置但需要重启」这件事没法表达。
    pub(crate) state: Arc<crate::config_api::ReloadableState>,
    /// 配置文件路径。`None` = 这个进程没从文件读配置（全默认），
    /// 此时 `PATCH` 会拒绝而不是凭空造一个文件。
    pub(crate) config_path: Option<PathBuf>,
    /// 适配器注册表（进程级一份，所有请求共享）。
    ///
    /// # 为什么放在 `AppState` 而不是 `Deps`
    ///
    /// `Deps` 的契约是「不含任何可变状态」—— 那是它可以被所有请求
    /// 无锁共享的前提。注册表**每 30 秒都在变**，塞进去就打破那条约定。
    /// 放这里与 `sessions` 同级：两者都是「这个进程的运行时状态」。
    ///
    /// # 为什么不是 `Option`
    ///
    /// 「没有注册表」不是一个合法状态：注册表本身零成本（一张空
    /// HashMap），给它加 `Option` 只会让每个 handler 多一层
    /// 「没有就跳过」的分支，而那个分支永远不该执行。
    pub(crate) adapters: Arc<crate::adapter_registry::AdapterRegistry>,
    /// 本进程内已经成功的连接（from, to）。
    ///
    /// # 为什么只存内存、不落盘
    ///
    /// 连接本身会落进配置文件（决策部给的 changes 走 `PATCH /v1/config` 那条路
    /// 写回）。这里存的只是「判重用的一份索引」，重启后重建即可 ——
    /// 它丢了最坏结果是多问一次 LLM，而多存一份磁盘状态就多一处可能与配置
    /// 不一致的真相。
    /// 连接历史（连线图用）。
    ///
    /// 只用于判重（「这条边是不是已经连过了」），不参与持久化 ——
    /// 见 `link_gates` 的说明。
    pub(crate) links: Arc<std::sync::RwLock<Vec<(String, String)>>>,
    /// 知识库状态（`[knowledge] enabled`）。
    ///
    /// `Disabled` 是**一等状态**而不是 `None`：HTTP 端点要对它回
    /// 「503 + 怎么开」而不是 404，工具也不注册。见 [`crate::kb_state`]。
    pub(crate) kb: crate::kb_state::KbState,
}

impl AppState {
    /// 测试用构造：配置取 `AppConfig::default()`，无配置文件路径。
    ///
    /// 现有 40+ 个测试都只写 `deps` + `sessions`；加两个字段会逼它们
    /// 全部改一遍，而它们对新功能毫无兴趣。这个构造函数让它们一行不用动。
    #[cfg(test)]
    pub(crate) fn for_test(deps: Arc<Deps>, sessions: Arc<Sessions>) -> Self {
        Self {
            deps,
            sessions,
            state: Arc::new(crate::config_api::ReloadableState::new(
                AppConfig::default(),
            )),
            config_path: None,
            adapters: Arc::new(crate::adapter_registry::AdapterRegistry::new()),
            links: Arc::new(std::sync::RwLock::new(Vec::new())),
            // 默认关闭 —— 与 `AppConfig::default()` 一致。
            kb: crate::kb_state::KbState::Disabled,
        }
    }

    /// 把状态包成 [`crate::ingress::BrainHandle`]。
    ///
    /// 为什么要包一层而不是让 handler 直接用 `deps` / `sessions`：
    /// 「处理一轮对话」「报健康」「清会话」三件事的语义只该写一遍 ——
    /// HTTP 与 REPL 两个入口必须走**同一份**实现，否则某天修了
    /// 锁粒度或超时，另一边会悄悄落后。
    ///
    /// 成本是两个 `Arc` 的 clone（非原子递增以外的开销都在 `Arc::clone`
    /// 里，且 handler 每请求只调一次）。`BrainHandle` 不持有任何独有状态，
    /// 所以这样包出来的句柄与入口层的那个是**同一份**依赖与会话表。
    /// 已成功的连接（用于判重）。
    pub(crate) fn link_history(&self) -> Vec<(String, String)> {
        self.links.read().map(|v| v.clone()).unwrap_or_default()
    }

    /// 记一条成功的连接。
    ///
    /// 只记 `ok = true` 的：失败的请求不该挡住用户重试 ——
    /// 他可能刚补上目标地址又连一次，那是一次**新的**请求。
    pub(crate) fn record_link(&self, from: &str, to: &str) {
        if let Ok(mut v) = self.links.write() {
            let pair = (from.to_string(), to.to_string());
            if !v.contains(&pair) {
                v.push(pair);
            }
        }
    }

    pub(crate) fn brain(&self) -> crate::ingress::BrainHandle {
        // 必须把 `state` / `adapters` 换成本进程的那一份：`new()` 造的是
        // `AppConfig::default()` + 空注册表，与 `AppState` 里的（`PATCH`
        // 改的、适配器报到的）是两个游标。不换的后果是「页面上改完配置，
        // 对话那条路还在用默认值」—— 见 `with_shared_state` 的文档。
        crate::ingress::BrainHandle::new(self.deps.clone(), self.sessions.clone())
            .with_shared_state(self.state.clone(), self.adapters.clone())
    }
}

/// 组装路由。**不含监听** —— 监听在 [`serve`] 里，测试用 `oneshot` 直接打路由。
///
/// OpenAI 兼容层用 [`crate::openai_compat::routes`] 以 `merge` 的方式挂进来：
/// 两条路径共用同一个 `AppState`（同一批 session、同一份决策部），
/// 但路由表各写各的，互不污染。
pub(crate) fn router(state: AppState) -> Router {
    use tower_http::cors::{Any, CorsLayer};
    use tower_http::trace::TraceLayer;

    // CORS 放开：适配器可能跑在浏览器调试页 / 不同端口的小工具里。
    // 这个服务不做认证（内网单机部署），鉴权应该在外层反代做 ——
    // 在这里塞一个半吊子的 token 校验只会给人「已经安全了」的错觉。
    let cors = CorsLayer::new()
        .allow_origin(Any)
        .allow_methods(Any)
        .allow_headers(Any);

    Router::new()
        .route("/v1/chat", post(handle_chat))
        .route("/v1/health", get(handle_health))
        // 适配器注册表：报到（带心跳）/ 下线 / 列表。
        //
        // 三条路径刻意不在 `/v1/config` 的鉴权口径下：适配器注册是
        // 「自己人报到」，而 `[server.api_keys]` 是给**调用方**用的
        // 模型 key。让 Python 适配器为了报个心跳去配一个 key，
        // 只会有两种结果：没人配（于是状态永远是 0）或所有人共用一把
        // （于是 key 泄漏面从「调模型」扩大到「报在线」）。
        // 真正的访问控制应该在外层反代上，与 chat 端点同一套。
        .route("/v1/adapter/register", post(handle_adapter_register))
        .route("/v1/adapters", get(handle_adapter_list))
        .route("/v1/adapter/{adapter_id}", axum::routing::delete(handle_adapter_unregister))
        // 配置管理：读 / 元数据 / 局部更新 / 从盘重载。
        //
        // 四个端点共用一份鉴权口径（`authorize_config`）：`[server.api_keys]`
        // 非空时验 key，空则放行 —— 与 OpenAI 兼容层同一个判据，
        // 否则会出现「兼容层要 key、配置页不用」这种更危险的不一致。
        .route(
            "/v1/config",
            get(handle_config_get).patch(handle_config_patch),
        )
        .route("/v1/config/schema", get(handle_config_schema))
        .route("/v1/config/reload", post(handle_config_reload))
        // 连线图上的「把 A 和 B 打通」请求。
        //
        // 为什么它不是 PATCH /v1/config：那一个是「按字段改值」，
        // 这一个是「按意图判断该改什么」。用户说不清要改哪个字段，
        // 他只知道要让两个东西接上 —— 判断该改哪里是决策部的活。
        .route("/v1/link", post(handle_link))
        // 插件启停状态。改动**不影响正在跑的任务** —— 下一个任务看到新值。
        .route(
            "/v1/plugins",
            get(handle_plugins_get).patch(handle_plugins_patch),
        )
        // 卸载插件。有运行中的任务在用 → 409 + 列出是哪些任务。
        .route("/v1/plugins/{plugin_id}", delete(handle_plugins_uninstall))
        // 运行中的任务及其插件占用。用户要「强制停止」时先看这个。
        .route("/v1/plugins/active", get(handle_plugins_active))
        // 同一条路径挂两个方法。axum 0.8 的 `route` 只收 `MethodRouter`，
        // 用 `get(..).delete(..)` 链起来才是「两个方法都挂上」；
        // 只写 `.delete(..)` 时 GET 会落到 405 Method Not Allowed ——
        // 那正是前端会话检查器此前拿到的结果。
        .route(
            "/v1/session/{session_id}",
            get(handle_session_info).delete(handle_clear),
        )
        // 知识库：上传 / 列表 / 详情 / 删除 / 检索 / 统计 / 补嵌。
        //
        // 全部走 `authorize_config` 同一口径：这些端点会读用户上传的
        // 文档内容，不该比 `/v1/config` 更宽松。
        .route(
            "/v1/kb/documents",
            post(crate::kb_api::handle_upload).get(crate::kb_api::handle_list),
        )
        .route(
            "/v1/kb/documents/{id}",
            get(crate::kb_api::handle_detail).delete(crate::kb_api::handle_delete),
        )
        .route(
            "/v1/kb/documents/{id}/reembed",
            post(crate::kb_api::handle_reembed),
        )
        .route("/v1/kb/search", post(crate::kb_api::handle_search))
        .route("/v1/kb/stats", get(crate::kb_api::handle_stats))
        // 定时任务：列表 / 新建 / 改 / 删 / 手动跑一次。
        //
        // 与配置端点共用同一份鉴权口径（`authorize_config`）：它们都改
        // 「进程接下来会做什么」，让一个不验 key 的入口能创建定时任务，
        // 等于给了任何人一个「每小时烧你的额度」的开关。
        .route(
            "/v1/cron",
            get(crate::cron::handle_list).post(crate::cron::handle_create),
        )
        .route(
            "/v1/cron/{id}",
            axum::routing::patch(crate::cron::handle_patch)
                .delete(crate::cron::handle_delete),
        )
        .route("/v1/cron/{id}/run", post(crate::cron::handle_run))
        // OpenAI 兼容层：`/v1/models`、`/v1/chat/completions`、`/v1/audio/*`。
        // merge 而不是 nest：这些路径与上面三条**同级**（都是 /v1/xxx），
        // 没有共同前缀可以 nest；而且 nest 会在中间多一层 Router，状态要传两遍。
        .merge(crate::openai_compat::routes())
        .with_state(state)
        .layer(TraceLayer::new_for_http())
        .layer(cors)
}

// ---------------------------------------------------------------------------
// 配置管理端点
// ---------------------------------------------------------------------------

/// 配置端点的鉴权。
///
/// # 为什么 key 表从**可热重载的配置**里取
///
/// `[server.api_keys]` 本身是可改字段（见 `config_api::FIELDS`）。如果这里
/// 读启动期冻结的 `deps.openai.api_keys`，就会出现「用户刚在页面上加了
/// 一个新 key，但页面的鉴权还在用旧表」—— 而在 `PATCH` 之后需要重启才生效
/// 的语义下，那个新 key 也不该立刻能用。读同一份快照保证两边一致。
///
/// `Ok(())` = 放行，`Err(Response)` = 直接回 401。
pub(crate) fn authorize_config(st: &AppState, headers: &axum::http::HeaderMap) -> Result<(), axum::response::Response> {
    let cfg = st.state.config();
    let keys: Vec<String> = cfg
        .server
        .api_keys
        .keys
        .iter()
        .map(|k| k.trim().to_string())
        .filter(|k| !k.is_empty())
        .collect();
    crate::openai_compat::authorize_keys(&keys, headers).map(|_| ())
}

/// `GET /v1/config`：读配置，敏感值脱敏。
async fn handle_config_get(
    State(st): State<AppState>,
    headers: axum::http::HeaderMap,
) -> axum::response::Response {
    use axum::response::IntoResponse;
    if let Err(resp) = authorize_config(&st, &headers) {
        return resp;
    }
    let cfg = st.state.config();
    let mut body = crate::config_api::read_masked(&cfg);
    // 把「配置文件在哪」一并回出去：前端要显示「你改的是哪个文件」。
    if let Some(obj) = body.as_object_mut() {
        obj.insert(
            "config_path".to_string(),
            match &st.config_path {
                Some(p) => serde_json::Value::String(p.display().to_string()),
                None => serde_json::Value::Null,
            },
        );
    }
    Json(body).into_response()
}

/// `GET /v1/config/schema`：可改字段元数据。
async fn handle_config_schema(
    State(st): State<AppState>,
    headers: axum::http::HeaderMap,
) -> axum::response::Response {
    use axum::response::IntoResponse;
    if let Err(resp) = authorize_config(&st, &headers) {
        return resp;
    }
    let cfg = st.state.config();
    let mut body = crate::config_api::schema(&cfg);
    if let Some(obj) = body.as_object_mut() {
        obj.insert(
            "config_path".to_string(),
            match &st.config_path {
                Some(p) => serde_json::Value::String(p.display().to_string()),
                None => serde_json::Value::Null,
            },
        );
    }
    Json(body).into_response()
}

/// config_api 的错误 → HTTP 响应。
///
/// `BadRequest`（未知字段 / 类型不符 / 语义非法）→ 400；
/// `Io`（读写文件失败）→ 500。这个分界让前端能区分「我传错了」与
/// 「服务端文件系统出问题了」。
fn config_error_response(e: crate::config_api::PatchError) -> axum::response::Response {
    use axum::response::IntoResponse;
    let (status, kind) = match e {
        crate::config_api::PatchError::BadRequest(_) => (StatusCode::BAD_REQUEST, "invalid_request"),
        crate::config_api::PatchError::Io(_) => (StatusCode::INTERNAL_SERVER_ERROR, "io_error"),
    };
    let body = serde_json::json!({
        "error": {
            "message": e.to_string(),
            "type": kind,
        }
    });
    (status, Json(body)).into_response()
}

/// `PATCH /v1/config`：局部更新 → 校验 → 备份 → 原子写 → 热应用。
async fn handle_config_patch(
    State(st): State<AppState>,
    headers: axum::http::HeaderMap,
    body: std::result::Result<Json<serde_json::Value>, JsonRejection>,
) -> axum::response::Response {
    use axum::response::IntoResponse;
    if let Err(resp) = authorize_config(&st, &headers) {
        return resp;
    }
    // 请求体不是合法 JSON → 400（而不是 axum 默认的 422）。
    let Json(patch) = match body {
        Ok(v) => v,
        Err(rej) => {
            return config_error_response(crate::config_api::PatchError::BadRequest(format!(
                "请求体不是合法 JSON: {rej}"
            )))
        }
    };
    // 没有配置文件路径就不能写回：凭空造一个 `./jarvis.toml` 会让用户
    // 完全不知道改动落到哪去了。
    let Some(path) = st.config_path.clone() else {
        return config_error_response(crate::config_api::PatchError::BadRequest(
            "本进程没有配置文件（用内置默认配置启动），无法写回。\
             请用 --config 或 JARVIS_CONFIG 指定一个路径后重启。"
                .to_string(),
        ));
    };

    match crate::config_api::patch(&st.state, &path, &patch) {
        Ok(report) => {
            info!(
                applied = ?report.applied,
                needs_restart = ?report.needs_restart,
                failed = report.failed.len(),
                backup = ?report.backup_path,
                "配置已更新"
            );
            Json(report).into_response()
        }
        Err(e) => config_error_response(e),
    }
}

/// `POST /v1/config/reload`：从文件重载（不写文件）。
async fn handle_config_reload(
    State(st): State<AppState>,
    headers: axum::http::HeaderMap,
) -> axum::response::Response {
    use axum::response::IntoResponse;
    if let Err(resp) = authorize_config(&st, &headers) {
        return resp;
    }
    let Some(path) = st.config_path.clone() else {
        return config_error_response(crate::config_api::PatchError::BadRequest(
            "本进程没有配置文件（用内置默认配置启动），无从重载。".to_string(),
        ));
    };
    match crate::config_api::reload_from_file(&st.state, &path) {
        Ok(report) => {
            info!(
                applied = ?report.applied,
                needs_restart = ?report.needs_restart,
                "配置已从文件重载"
            );
            Json(report).into_response()
        }
        Err(e) => config_error_response(e),
    }
}

/// `GET /v1/plugins`：当前插件启停状态。
///
/// # 为什么要暴露 `epoch`
///
/// 前端要能判断「我改了之后有没有生效」。`epoch` 变了就说明配置换过。
/// 正在跑的任务用的是旧 `epoch`，这个数字能让「为什么这轮用了禁用的插件」
/// 有据可查。
async fn handle_plugins_get(State(st): State<AppState>) -> axum::response::Response {
    use axum::response::IntoResponse;
    let snap = st.deps.switches.current();
    let plugins: Vec<serde_json::Value> = crate::brain_plugins::merge_configs(&st.state.config())
        .keys()
        .map(|id| {
            serde_json::json!({
                "id": id,
                "enabled": snap.is_enabled(id),
            })
        })
        .collect();
    Json(serde_json::json!({
        "ok": true,
        "epoch": snap.epoch(),
        "enabled_count": snap.enabled_count(),
        "plugins": plugins,
        "note": "改动对正在跑的任务不生效，下一个任务开始时生效",
    }))
    .into_response()
}

/// `PATCH /v1/plugins`：改插件启停。
///
/// 请求体：`{"changes": {"tools-builtin": false, "recall-vector": true}}`
///
/// # 为什么是 PATCH 而不是 PUT
///
/// 增量语义：只改给出的那几个，没提到的保持原状。PUT 的「整体替换」
/// 会让「只想关一个插件」的调用方必须先把全部状态读出来再发回去 ——
/// 中间有竞态窗口。
async fn handle_plugins_patch(
    State(st): State<AppState>,
    headers: axum::http::HeaderMap,
    Json(body): Json<serde_json::Value>,
) -> axum::response::Response {
    use axum::response::IntoResponse;
    if let Err(resp) = authorize_config(&st, &headers) {
        return resp;
    }

    let Some(changes) = body.get("changes").and_then(|v| v.as_object()) else {
        return (
            axum::http::StatusCode::BAD_REQUEST,
            Json(serde_json::json!({
                "error": "请求体要形如 {\"changes\": {\"插件id\": true|false}}",
                "code": "bad_request",
            })),
        )
            .into_response();
    };

    let mut pairs: Vec<(String, bool)> = Vec::new();
    for (id, v) in changes {
        let Some(flag) = v.as_bool() else {
            return (
                axum::http::StatusCode::BAD_REQUEST,
                Json(serde_json::json!({
                    "error": format!("插件 {id:?} 的值必须是 true 或 false"),
                    "code": "bad_request",
                })),
            )
                .into_response();
        };
        pairs.push((id.clone(), flag));
    }

    if pairs.is_empty() {
        return (
            axum::http::StatusCode::BAD_REQUEST,
            Json(serde_json::json!({
                "error": "changes 为空，没有要改的插件",
                "code": "bad_request",
            })),
        )
            .into_response();
    }

    let before = st.deps.switches.epoch();
    let changed = pairs.len();
    st.deps.switches.set_many(pairs);
    let after = st.deps.switches.epoch();

    info!(changed, before, after, "插件开关已更新（下一个任务生效）");

    Json(serde_json::json!({
        "ok": true,
        "changed": changed,
        "epoch": after,
        "note": "已保存。正在跑的任务不受影响，下一个任务开始生效。",
    }))
    .into_response()
}

/// `GET /v1/plugins/active`：哪些任务正在用哪些插件。
///
/// # 为什么它单独一个端点
///
/// 用户在「卸载被拒」之后需要知道**该停哪个任务**。
/// 把这份信息塞进 `GET /v1/plugins` 会让那个响应对「只想看开关状态」
/// 的人过于啰嗦；单独一个端点，需要时才查。
async fn handle_plugins_active(State(st): State<AppState>) -> axum::response::Response {
    use axum::response::IntoResponse;
    let uses = st.deps.active_turns.snapshot();
    tracing::debug!(
        active = st.deps.active_turns.len(),
        uses = ?uses.iter().map(|u| &u.plugin).collect::<Vec<_>>(),
        ptr = ?Arc::as_ptr(&st.deps.active_turns),
        "查询 active_turns"
    );
    let turns: Vec<serde_json::Value> = uses
        .iter()
        .map(|u| serde_json::json!({"turn": u.turn, "plugin": u.plugin}))
        .collect();
    Json(serde_json::json!({
        "ok": true,
        "count": st.deps.active_turns.len(),
        "uses": turns,
    }))
    .into_response()
}

/// `DELETE /v1/plugins/{id}`：卸载一个插件。
///
/// # 有任务在用就拒绝（409）
///
/// 这是本模块最重要的一条约束。理由见
/// [`jarvis_brain::plugin::active_turns`] 的模块文档：
/// 卸载会让「任务还在用、注册表里却没有」这个怪状态出现，
/// 而那个状态的排查成本极高（`doctor` 说不存在，实际还在跑）。
///
/// 要强行卸载，先停掉那些任务。这不是刁难 ——
/// 「正在自我迭代的 agent 用着插件 X，同时把 X 卸了」在语义上
/// 就是矛盾的。
async fn handle_plugins_uninstall(
    State(st): State<AppState>,
    axum::extract::Path(plugin_id): axum::extract::Path<String>,
    headers: axum::http::HeaderMap,
) -> axum::response::Response {
    use axum::response::IntoResponse;
    if let Err(resp) = authorize_config(&st, &headers) {
        return resp;
    }

    // 1) 有任务在用 → 拒绝。
    if let Err(users) = st.deps.active_turns.check_uninstall(&plugin_id) {
        let blocked = jarvis_brain::plugin::active_turns::UninstallBlocked {
            plugin: plugin_id.clone(),
            users: users.clone(),
        };
        warn!(
            plugin = %plugin_id,
            users = ?users,
            "卸载被拒：有运行中的任务在用这个插件"
        );
        return (
            axum::http::StatusCode::CONFLICT,
            Json(serde_json::json!({
                "error": blocked.to_string(),
                "code": "plugin_in_use",
                "plugin": plugin_id,
                "users": users,
                "hint": "先停止这些任务（POST /v1/session/{id}/abort 或等它们跑完），再卸载",
            })),
        )
            .into_response();
    }

    // 2) 没人用 → 从开关表里摘掉（这就是当前的「卸载」语义）。
    //
    // # 为什么是摘开关而不是改注册表
    //
    // 注册表是装配期构造的，运行期摘掉一个实例会让 `doctor` 与
    // 实际行为分叉。而开关表是运行期的权威 —— 把它从表里删掉，
    // 下一个任务就不会看到它，`GET /v1/plugins` 也列不出来。
    //
    // 真正的「从注册表卸载」要等装配改成走注册表之后才能安全做。
    let mut map = st.deps.switches.current();
    let before = map.len();
    st.deps.switches.replace(
        map.all_ids()
            .into_iter()
            .filter(|id| id != &plugin_id)
            .map(|id| (id.clone(), map.is_enabled(&id)))
            .collect(),
    );
    let after = st.deps.switches.current().len();

    info!(plugin = %plugin_id, before, after, "插件已卸载");

    Json(serde_json::json!({
        "ok": true,
        "plugin": plugin_id,
        "removed": before > after,
        "note": "已从开关表移除。正在跑的任务不受影响（它们持有自己的快照）。",
    }))
    .into_response()
}

/// `POST /v1/link`：连线图上的「把 A 和 B 打通」。
///
/// # 为什么需要 `BrainHandle`
///
/// 判断「能不能接、要改哪里」要 LLM。`link_api::handle_link` 拿它去问决策部。
///
/// # 为什么这里也要鉴权
///
/// 这个端点会让决策部**改配置**。放开等于让任何人都能重新编排 agent 的能力边界
/// —— 比读配置危险得多。判据与 `/v1/config` 一致：配了 key 就必须带。
async fn handle_link(
    State(st): State<AppState>,
    headers: axum::http::HeaderMap,
    Json(body): Json<crate::link_api::LinkRequestBody>,
) -> axum::response::Response {
    use axum::response::IntoResponse;

    if let Err(resp) = authorize_config(&st, &headers) {
        return resp;
    }

    // 已存在的连接（用于本地规则判「重复」）。
    //
    // 数据来源是 `config_path` 指向的文件里已经落地的东西吗？不是 ——
    // 那需要解析配置才知道谁接了谁，而配置里的形状与画布上的块不是一一对应。
    // 所以这里只看**本次进程内已经成功的连接**。
    // 前端的画布状态是权威的：同一条连线在前端点过一次就会拦住（重复连接
    // 的拒绝在前端也有一份），服务端这一份挡的是「绕过前端直接打接口」。
    let existing = st.link_history();

    // 先把两端记下来，成功后写入历史（判重用）。
    let (from, to) = (body.from.clone(), body.to.clone());
    let resp = crate::link_api::handle_link(st.deps.clone(), body, existing).await;
    if resp.ok {
        st.record_link(&from, &to);
    }

    if resp.ok {
        info!(detail = %resp.detail, by = resp.decided_by, "链接请求已通过");
    } else {
        info!(detail = %resp.detail, by = resp.decided_by, "链接请求被拒");
    }

    let status = if resp.ok {
        axum::http::StatusCode::OK
    } else {
        // 用 200 + ok:false 而不是 4xx：
        // 「连不上」是一个**业务判断结果**，不是协议错误。
        // 前端要拿到 decision 的正文来显示原因，4xx 会让它走异常分支。
        axum::http::StatusCode::OK
    };
    (status, Json(resp)).into_response()
}

async fn handle_health(State(st): State<AppState>) -> Json<HealthResponse> {
    // 健康信息的**唯一口径**在 `BrainHandle::health()`：HTTP 与将来的
    // 其它入口（stdio / gRPC 探针）必须报同一份事实，否则会出现
    // 「HTTP 说 recall=12、脚本说默认值」这种对不上的情况。
    let h = st.brain().health().await;
    Json(HealthResponse {
        ok: h.ok,
        version: h.version,
        model: h.model,
        persona: h.persona,
        recall_limit: h.recall_limit,
        recall_backend: h.recall_backend,
        exec_max_concurrent: h.exec_max_concurrent,
        exec_shells: h.exec_shells,
        team: h.team,
        plugins: h.plugins,
        // 只有**在线**的进 health：过期的条目在界面上等于不存在，
        // 报出来会让前端重新画一个「幽灵节点」。
        adapters: Some(
            st.adapters
                .list_live()
                .iter()
                .map(crate::adapter_registry::AdapterSummary::from)
                .collect(),
        ),
    })
}

// ---------------------------------------------------------------------------
// 适配器注册表端点
// ---------------------------------------------------------------------------

/// `POST /v1/adapter/register` 的请求体。
///
/// 时间戳**不在请求里**：由服务端填。让适配器报自己的时钟会引入
/// 「两台机器差 30 秒」这种无解问题，而服务端本来就掌握唯一权威时间。
#[derive(Debug, Deserialize)]
struct AdapterRegisterRequest {
    #[serde(default)]
    id: String,
    #[serde(default)]
    platform: String,
    /// 显示名。省略时用 `platform` 兜底 —— 适配器漏填不该让它注册失败。
    #[serde(default)]
    display_name: String,
    #[serde(default)]
    version: String,
    #[serde(default)]
    voice_input: bool,
    #[serde(default)]
    voice_output: bool,
    #[serde(default)]
    active_sessions: usize,
    /// 这个适配器支持的动作名（`platform_api.CATALOG` 的键）。
    ///
    /// # 为什么是 `#[serde(default)]`
    ///
    /// 老适配器不填 → 空数组 → 它不被任何平台动作选中。
    /// **行为与改造前一字不差**，这是整条链的向后兼容落点。
    #[serde(default)]
    actions: Vec<String>,
    /// 动作端点的基地址（如 `http://127.0.0.1:8788`）。
    ///
    /// 与 `actions` 一起用：没有地址就等于「支持动作但没有入口」，
    /// 执行部会连不上。两个都空（老适配器）时什么都不会发生。
    #[serde(default)]
    base_url: String,
}

/// 一条已上线适配器的信息。
#[derive(Debug, Serialize)]
struct AdapterInfoResponse {
    ok: bool,
    adapter: crate::adapter_registry::AdapterRegistration,
    /// 建议的心跳间隔（秒）。服务端说了算，适配器照着发就永远不会过期。
    ///
    /// 为什么在响应里回这个值：阈值与间隔必须是**一份**知识。
    /// 让适配器把 30 秒写死在自己代码里，某天服务端把阈值调到 60 秒，
    /// 所有适配器都还在按老节奏发 —— 不会坏，但也没人知道该改什么。
    heartbeat_interval_secs: u64,
    /// 过期阈值（毫秒）。诊断「为什么我一直被判下线」时第一眼看它。
    liveness_ttl_ms: i64,
}

/// `POST /v1/adapter/register`
///
/// 幂等：同一个 id 反复调用就是心跳。这是刻意的 —— 适配器不需要区分
/// 「首次注册」与「续命」，两条路径合成一条，重试逻辑就不用写了。
async fn handle_adapter_register(
    State(st): State<AppState>,
    payload: Result<Json<AdapterRegisterRequest>, JsonRejection>,
) -> axum::response::Response {
    use axum::response::IntoResponse;

    let Json(req) = match payload {
        Ok(v) => v,
        Err(rej) => {
            return error_response(
                StatusCode::BAD_REQUEST,
                format!("请求体不是合法 JSON: {rej}"),
                "bad_request",
            )
            .into_response();
        }
    };

    // 校验顺序固定：id → platform → version。
    // 为什么 id 先：它是主键，缺了它整条记录没有意义；
    // 而 platform 缺了还能用 id 推，version 缺了只是显示空。
    if let Err(msg) = crate::adapter_registry::validate_adapter_id(&req.id) {
        return error_response(StatusCode::BAD_REQUEST, msg, "bad_request").into_response();
    }
    if req.platform.trim().is_empty() {
        return error_response(StatusCode::BAD_REQUEST, "platform 不能为空", "bad_request")
            .into_response();
    }
    // version 缺省填 "unknown" 而不是拒绝：一个版本号写错的适配器
    // 仍然能收消息，为它拒绝注册等于「因为看不到版本所以不显示在线」。
    let version = if req.version.trim().is_empty() {
        "unknown".to_string()
    } else {
        req.version.trim().to_string()
    };
    let display_name = if req.display_name.trim().is_empty() {
        req.platform.trim().to_string()
    } else {
        req.display_name.trim().to_string()
    };
    // 预先 trim，供后面「推给执行部」用（`req` 在那之后已被部分 move）。
    let req_base_url_trimmed = req.base_url.trim().trim_end_matches('/').to_string();

    let mut reg = crate::adapter_registry::AdapterRegistration::new(
        req.id.trim(),
        req.platform.trim(),
        display_name,
        version,
    );
    reg.voice_input = req.voice_input;
    reg.voice_output = req.voice_output;
    reg.active_sessions = req.active_sessions;
    reg.actions = req.actions
        .iter()
        .map(|a| a.trim().to_string())
        .filter(|a| !a.is_empty())
        .collect();

    let saved = st.adapters.register(reg);
    tracing::debug!(
        adapter = %saved.id,
        platform = %saved.platform,
        sessions = saved.active_sessions,
        actions = saved.actions.len(),
        "适配器心跳"
    );

    // ---- 推给执行部 ----
    //
    // # 为什么在这里（而不是等动作来时再查）
    //
    // 执行部是另一个进程，它一开始对适配器一无所知。推送时机选在**每次心跳**
    // 而不是「首次注册」：心跳是覆盖写，顺带刷新执行部那边的 `last_seen_ms`；
    // 少推一次会让执行部的 90 秒 TTL 到点后把活着的适配器判死。
    //
    // 失败只 warn：注册本身已经成功（适配器能收消息），推不动只是「平台动作
    // 暂时不可用」，不该让适配器收到一个失败响应 —— 那会让它以为没注册上。
    if !saved.actions.is_empty() && !req_base_url_trimmed.is_empty() {
        if let Some(exec) = st.deps.exec.clone() {
            let upsert = jarvis_proto::AdapterUpsert {
                id: saved.id.clone(),
                platform: saved.platform.clone(),
                base_url: req_base_url_trimmed,
                actions: saved.actions.clone(),
            };
            tokio::spawn(async move {
                match exec.adapter_upsert(upsert).await {
                    Ok(()) => tracing::debug!("适配器已推送给执行部"),
                    Err(e) => {
                        tracing::warn!(error = %e, "适配器推送给执行部失败（平台动作暂不可用）");
                    }
                }
            });
        }
    }

    Json(AdapterInfoResponse {
        ok: true,
        adapter: saved,
        heartbeat_interval_secs: crate::adapter_registry::DEFAULT_HEARTBEAT_SECS,
        liveness_ttl_ms: crate::adapter_registry::LIVENESS_TTL_MS,
    })
    .into_response()
}

/// `DELETE /v1/adapter/{id}`
///
/// 不存在的 id 回 `200 + removed:false`（不是 404）：与
/// `DELETE /v1/session/{id}` 的 `cleared: 0` 同一条口径 —— 下线是幂等的，
/// 适配器重启后重放一次不该收到错误。
async fn handle_adapter_unregister(
    State(st): State<AppState>,
    Path(adapter_id): Path<String>,
) -> axum::response::Response {
    use axum::response::IntoResponse;

    let removed = st.adapters.unregister(&adapter_id);
    info!(adapter = %adapter_id, removed, "适配器下线");
    Json(serde_json::json!({ "ok": true, "id": adapter_id, "removed": removed }))
        .into_response()
}

/// `GET /v1/adapters`：列出所有**在线**适配器（带完整字段）。
///
/// 与 health 的差别只在「详略」：这里是给连线图节点用的，
/// 所以要 `last_seen_ms` / `active_sessions` / `registered_at_ms`；
/// health 是每 10 秒轮询一次的探活，只要身份卡。
///
/// 响应里同时回 `ttl_ms` 与 `heartbeat_interval_secs`：前端据此告诉用户
/// 「这个适配器还有 N 秒不发心跳就会变灰」，比干巴巴一个列表有用。
async fn handle_adapter_list(State(st): State<AppState>) -> Json<serde_json::Value> {
    let live = st.adapters.list_live();
    Json(serde_json::json!({
        "ok": true,
        "count": live.len(),
        "adapters": live,
        "liveness_ttl_ms": crate::adapter_registry::LIVENESS_TTL_MS,
        "heartbeat_interval_secs": crate::adapter_registry::DEFAULT_HEARTBEAT_SECS,
    }))
}

async fn handle_clear(
    State(st): State<AppState>,
    Path(session_id): Path<String>,
) -> Json<ClearResponse> {
    let cleared = st.brain().clear_session(&session_id).await.unwrap_or(0);
    info!(session = %session_id, cleared, "会话已清空");
    Json(ClearResponse { ok: true, cleared })
}

/// `GET /v1/session/{id}`：只读地查一份会话历史。
///
/// # 为什么「不存在」也回 200
///
/// 契约上 `DELETE /v1/session/{id}` 对不存在的会话回 `cleared: 0` 而不是 404
/// （清理是幂等的）。查询沿用同一条口径：`exists: false` 已经把「不存在」
/// 说清楚了，404 只会让调用方多写一个错误分支，而它与「后端挂了」在
/// 前端是同一个 `!res.ok` 分支 —— 两种完全不同的情况会混成一种。
///
/// # 命名空间
///
/// `/v1/chat` 用 URL 里的 id 原样建会话；`/v1/chat/completions` 会给 id 加
/// `{key_id}:` 前缀（按 key 隔离，见 `openai_compat::derive_session`）。
/// 所以同一个「看起来一样」的 id 在两条路上是两份历史。这里**不猜**：
/// 先按原样查，查不到再按匿名 key（`anon:` 前缀）查一次，
/// 命中哪个就把哪个的完整 id 回报出来。
async fn handle_session_info(
    State(st): State<AppState>,
    Path(session_id): Path<String>,
) -> Json<SessionInfoResponse> {
    let brain = st.brain();
    let hit = match brain.peek_session(&session_id).await {
        Some(v) => Some((session_id.clone(), v)),
        // 匿名 key 下的同名会话：没配 api_keys 时所有 OpenAI 兼容请求
        // 都落在 `anon:{id}` 上（见 `openai_compat::authenticate`）。
        None => brain
            .peek_session(&format!("anon:{session_id}"))
            .await
            .map(|v| (format!("anon:{session_id}"), v)),
    };

    match hit {
        Some((real_id, (snap, last_active_ms))) => {
            let turn_count = snap.turns.len();
            Json(SessionInfoResponse {
                ok: true,
                session_id: real_id,
                exists: true,
                turn_count,
                turns: snap.turns,
                summary: snap.summary,
                last_active_ms,
            })
        }
        None => Json(SessionInfoResponse {
            ok: true,
            session_id,
            exists: false,
            turn_count: 0,
            turns: Vec::new(),
            summary: None,
            last_active_ms: 0,
        }),
    }
}

/// `POST /v1/chat`
///
/// 参数用 `Result<Json<..>, JsonRejection>`：默认的 `Json` 提取器在 body 不是
/// 合法 JSON 时会返回 axum 自己的错误体（`{"message": ...}`），与契约里的
/// `{"error","code"}` 不一致。适配器只会按契约写解析，形状不一致就是解析失败，
/// 所以这里把 reject 也翻译成契约形状。
async fn handle_chat(
    State(st): State<AppState>,
    payload: Result<Json<ChatRequest>, JsonRejection>,
) -> axum::response::Response {
    let Json(req) = match payload {
        Ok(v) => v,
        Err(rej) => {
            return error_response(
                StatusCode::BAD_REQUEST,
                format!("请求体不是合法 JSON: {rej}"),
                "bad_request",
            )
            .into_response();
        }
    };

    // 校验顺序：text 优先。契约里只把 text 的错误写在明面上，
    // 适配器侧的单元测试也按这条断言，先校验它能保证错误信息稳定。
    if req.text.trim().is_empty() {
        return error_response(StatusCode::BAD_REQUEST, "text 不能为空", "bad_request")
            .into_response();
    }
    if req.session_id.trim().is_empty() {
        return error_response(
            StatusCode::BAD_REQUEST,
            "session_id 不能为空",
            "bad_request",
        )
        .into_response();
    }

    tracing::debug!(
        session = %req.session_id,
        platform = %req.platform,
        user = %req.user_id,
        chars = req.text.chars().count(),
        "收到对话请求"
    );

    let started = std::time::Instant::now();

    // 走共用的一轮执行（与 /v1/chat/completions 同一份逻辑）。
    // 本接口没有 system 消息的概念，所以传 None；也没有音频语法，传空。
    // 会话的懒创建与 touch 在 handle 内部完成（与 REPL 入口同一份实现）。
    let result = st
        .brain()
        .chat_turn_with_ident(
            &req.session_id,
            None,
            &req.text,
            Vec::new(),
            // 身份：三个字段都由适配器显式给，如实透传。
            // `group_id` 空了就是私聊或适配器没报 —— 内核不猜。
            jarvis_brain::TurnIdentity::session(req.session_id.clone())
                .with_sender(req.user_id.clone())
                .with_platform(req.platform.clone())
                .with_group(req.group_id.clone()),
        )
        .await;

    let elapsed_ms = started.elapsed().as_millis() as u64;

    match result {
        Ok(r) => Json(ChatResponse {
            reply: r.outcome.reply,
            executed: r.outcome.executed,
            task_id: r.outcome.task_id,
            elapsed_ms,
            // 静默轮把 `spoken` 报成 false，适配器据此跳过发送。
            spoken: r.outcome.spoken,
            // 与 `/v1/chat/completions` 同一个来源：`TurnOutcome.usage`，
            // 都是上游真实计数逐层累加的结果。上游不给就如实全 0，不估算。
            usage: UsageWire::from(&r.outcome.usage),
            delegations: r.delegations.iter().map(DelegationWire::from).collect(),
        })
        .into_response(),
        Err(e) => {
            // 一轮失败不影响会话本身：历史里没有 push 失败的一轮，
            // 用户可以直接重问。这里只回报错误，不动会话状态。
            warn!(session = %req.session_id, error = %e, "对话失败");
            error_response(StatusCode::INTERNAL_SERVER_ERROR, e.to_string(), "internal")
                .into_response()
        }
    }
}

// ---------------------------------------------------------------------------
// 启动
// ---------------------------------------------------------------------------

/// 启动 HTTP 服务。
///
/// **实现已搬到 `ingress::http`**（入口插件化）。本函数保留为薄转发，
/// 因为它是既有的公开入口（`main.rs` 与文档都指着它），
/// 迁走它会让「找不到 `serve` 在哪」变成一次无谓的考古。
///
/// 参数：
/// * `cfg`：配置（LLM / 记忆 / 人格 / 执行部超时都从这里来）；
/// * `data_dir`：数据目录，只用于「确保存在」与日志；
/// * `bind`：监听地址，如 `127.0.0.1:8787`（配置里写了 `[server] bind` 时以配置为准）；
/// * `cwd`：执行部的工作目录（沙箱根）；
/// * `config_path`：这次启动实际读的配置文件（`PATCH /v1/config` 写回它）。
pub async fn serve(
    cfg: &AppConfig,
    data_dir: PathBuf,
    bind: &str,
    cwd: PathBuf,
    config_path: Option<PathBuf>,
) -> Result<()> {
    crate::ingress::http::serve_with(cfg, data_dir, bind, cwd, config_path).await
}

pub(crate) fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use axum::body::Body;
    use axum::http::Request;
    use jarvis_brain::orchestrator::{Orchestrator, OrchestratorConfig, TaskExecutor};
    use jarvis_proto::{Ack, Frame, TaskRequest};
    use std::sync::atomic::AtomicUsize;
    use std::sync::Mutex as StdMutex;
    use tower::ServiceExt;

    // -----------------------------------------------------------------------
    // 配置端点（阶段 5 验收）
    // -----------------------------------------------------------------------

    /// 造一份不联网的最小 `Deps`。
    ///
    /// 配置端点完全不碰 LLM / 执行部，所以这里只需要一个**能构造出来**的
    /// `Orchestrator`：`LlmClient::new` 只在构造时校验字符串，不发请求。
    /// 用 `MockLlm` 会多一个监听的 socket，纯属浪费。
    fn cfg_deps() -> Arc<Deps> {
        let llm = jarvis_brain::LlmClient::new("http://127.0.0.1:1/v1", "sk-test", "cfg-model")
            .expect("构造 LLM 客户端");
        let executor: Arc<dyn TaskExecutor> = MockExec::new();
        let orch = Orchestrator::new(Arc::new(llm), executor, OrchestratorConfig::default());
        Arc::new(Deps {
            switches: Arc::new(jarvis_brain::plugin::switches::PluginSwitches::new()),
            active_turns: Arc::new(jarvis_brain::plugin::active_turns::ActiveTurns::new()),
            orch: Arc::new(orch),
            exec: None,
            // 测试夹具不挂钩子宿主 —— 宿主能力在真实装配里由 `assemble` 造，
            // 这里给一个空实现（它的三个动作在测试里不被调用）。
            host_abilities: std::sync::Arc::new(crate::host_abilities::KernelHostAbilities::empty()),
            persona: jarvis_brain::persona::Persona::new("我是测试人格。"),
            evolve_cfg: jarvis_brain::EvolveConfig {
                enabled: false,
                ..Default::default()
            },
            guard: jarvis_brain::Guard::default(),
            reflector: None,
            model: "cfg-model".to_string(),
            persona_id: "main".to_string(),
            applied: crate::config_file::AppliedFacts::default(),
            openai: Arc::new(crate::openai_compat::CompatState {
                api_keys: Vec::new(),
                chat_model: "cfg-model".to_string(),
                stt_model: String::new(),
                tts_model: String::new(),
                tts_voice: String::new(),
                audio: Arc::new(crate::openai_compat::NoAudio),
                stt_router: None,
                stream_delay: std::time::Duration::ZERO,
            }),
            team: None,
            team_summary: None,
            // 默认进程内形态（隔离开关为 false 时就是这个）。
            plugin_health: crate::plugin_health::PluginHealthState::in_process(),
            cron_slot: crate::cron::CronSlot::new(),
            // 测试不测知识库，给关闭态。
            kb: crate::kb_state::KbState::Disabled,
            compressor: None,
            compressor_state: std::sync::Arc::new(crate::compress_cron::CompressorState::new()),
        })
    }

    /// 造一个带真实配置文件的 `AppState`。
    ///
    /// `keys` 非空 = 开了鉴权。返回 `(state, path)`，调用方负责删临时目录。
    fn config_state(keys: &[&str]) -> (AppState, PathBuf) {
        let dir = std::env::temp_dir().join(format!(
            "jarvis-cfg-endpoint-{}",
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&dir).expect("建临时目录");
        let path = dir.join("jarvis.toml");
        std::fs::write(
            &path,
            "[llm]\nmodel = \"file-model\"\n[server.api_keys]\nkeys = []\n",
        )
        .expect("写初始配置");

        let mut cfg = AppConfig::default();
        cfg.llm.model = "file-model".to_string();
        for k in keys {
            cfg.server.api_keys.keys.push((*k).to_string());
        }

        let mut state = AppState::for_test(cfg_deps(), Arc::new(Sessions::new(8, IDLE_TTL_MS)));
        state.state = Arc::new(crate::config_api::ReloadableState::new(cfg));
        state.config_path = Some(path.clone());
        (state, path)
    }

    /// 打一个 GET，返回 (状态码, JSON)。
    async fn get_json(app: Router, uri: &str, key: Option<&str>) -> (StatusCode, serde_json::Value) {
        let mut b = Request::builder().uri(uri);
        if let Some(k) = key {
            b = b.header("authorization", format!("Bearer {k}"));
        }
        let resp = app.oneshot(b.body(Body::empty()).unwrap()).await.unwrap();
        let status = resp.status();
        let bytes = axum::body::to_bytes(resp.into_body(), 1 << 20).await.unwrap();
        let v = serde_json::from_slice(&bytes).unwrap_or(serde_json::Value::Null);
        (status, v)
    }

    /// 10a. `GET /v1/config` 有正确响应，且不含明文 key。
    #[tokio::test]
    async fn config_get_returns_masked_config() {
        let (state, path) = config_state(&[]);
        let dir = path.parent().unwrap().to_path_buf();
        let app = router(state);
        let (status, v) = get_json(app, "/v1/config", None).await;

        assert_eq!(status, StatusCode::OK);
        assert_eq!(v["llm"]["model"], "file-model");
        // 敏感字段是对象，不是字符串。
        assert!(v["llm"]["api_key"]["api_key_set"].is_boolean());
        assert!(v["llm"]["api_key"].as_str().is_none(), "不能回明文");
        // 路径要如实回报。
        assert!(v["config_path"].as_str().unwrap().contains("jarvis.toml"));

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 10b. `GET /v1/config/schema` 有正确响应。
    #[tokio::test]
    async fn config_schema_returns_fields() {
        let (state, path) = config_state(&[]);
        let dir = path.parent().unwrap().to_path_buf();
        let app = router(state);
        let (status, v) = get_json(app, "/v1/config/schema", None).await;

        assert_eq!(status, StatusCode::OK);
        let fields = v["fields"].as_array().expect("fields 必须是数组");
        assert!(!fields.is_empty());

        // 逐字段断言 reload 级别，而不是只挑一个看。
        //
        // 为什么：`llm.model` 现在是真的 hot（`ArcSwap<LlmSettings>`），
        // 而 `llm.temperature` 仍是 restart。只断言一个字段的话，
        // 「把某个字段误标成 hot」这类回归永远抓不到 —— 线上表现是
        // 运维改完配置，页面报绿色，实际请求还在用旧值。
        let want = [
            ("llm.model", "hot"),
            ("llm.base_url", "hot"),
            ("llm.api_key", "hot"),
            ("llm.timeout_seconds", "hot"),
            ("llm.max_retries", "hot"),
            ("llm.temperature", "restart"),
            ("llm.max_tokens", "restart"),
            ("team.max_delegations", "hot"),
            ("server.bind", "restart"),
        ];
        for (p, expected) in want {
            let f = fields
                .iter()
                .find(|f| f["path"] == serde_json::json!(p))
                .unwrap_or_else(|| panic!("schema 缺字段 {p}"));
            assert_eq!(
                f["reload"],
                serde_json::json!(expected),
                "{p} 的 reload 标注不符"
            );
        }

        let model = fields
            .iter()
            .find(|f| f["path"] == "llm.model")
            .expect("schema 必须含 llm.model");
        assert_eq!(model["current"], "file-model");

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 10c. `PATCH /v1/config` 写回并回报分类。
    #[tokio::test]
    async fn config_patch_writes_and_reports() {
        let (state, path) = config_state(&[]);
        let dir = path.parent().unwrap().to_path_buf();
        let app = router(state);

        let resp = app
            .oneshot(
                Request::builder()
                    .method("PATCH")
                    .uri("/v1/config")
                    .header("content-type", "application/json")
                    .body(Body::from(r#"{"llm.model":"patched-model"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert!(v["needs_restart"]
            .as_array()
            .unwrap()
            .iter()
            .any(|x| x == "llm.model"));
        assert!(v["backup_path"].as_str().is_some(), "必须回报备份路径");

        let text = std::fs::read_to_string(&path).unwrap();
        assert!(text.contains("patched-model"), "文件应被写回: {text}");

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 10d. `PATCH /v1/config` 传非法字段值 → 400。
    #[tokio::test]
    async fn config_patch_bad_value_is_400() {
        let (state, path) = config_state(&[]);
        let dir = path.parent().unwrap().to_path_buf();
        let app = router(state);

        let resp = app
            .oneshot(
                Request::builder()
                    .method("PATCH")
                    .uri("/v1/config")
                    .header("content-type", "application/json")
                    .body(Body::from(r#"{"nope.field":"x"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 10e. `POST /v1/config/reload` 从盘重载。
    #[tokio::test]
    async fn config_reload_rereads_file() {
        let (state, path) = config_state(&[]);
        let dir = path.parent().unwrap().to_path_buf();
        // 模拟「有人在编辑器里改了文件」。
        std::fs::write(&path, "[llm]\nmodel = \"disk-model\"\n").unwrap();
        let app = router(state);

        let resp = app
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/v1/config/reload")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert!(v["needs_restart"]
            .as_array()
            .unwrap()
            .iter()
            .any(|x| x == "llm.model"));

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 11. 配了 key 时无 key → 401（四个端点全都要拦）。
    #[tokio::test]
    async fn config_endpoints_require_key_when_configured() {
        for uri in ["/v1/config", "/v1/config/schema"] {
            let (state, path) = config_state(&["k-secret"]);
            let app = router(state);
            let dir = path.parent().unwrap().to_path_buf();
            let (status, _) = get_json(app, uri, None).await;
            assert_eq!(status, StatusCode::UNAUTHORIZED, "{uri} 应要求 key");
            let _ = std::fs::remove_dir_all(&dir);
        }

        // PATCH 与 reload 也要拦。
        let (state, path) = config_state(&["k-secret"]);
        let dir = path.parent().unwrap().to_path_buf();
        let app = router(state);
        let resp = app
            .oneshot(
                Request::builder()
                    .method("PATCH")
                    .uri("/v1/config")
                    .header("content-type", "application/json")
                    .body(Body::from(r#"{"llm.model":"x"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        let _ = std::fs::remove_dir_all(&dir);

        let (state, path) = config_state(&["k-secret"]);
        let dir = path.parent().unwrap().to_path_buf();
        let app = router(state);
        let resp = app
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/v1/config/reload")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        let _ = std::fs::remove_dir_all(&dir);

        // 带对的 key 就通。
        let (state, path) = config_state(&["k-secret"]);
        let dir = path.parent().unwrap().to_path_buf();
        let app = router(state);
        let (status, _) = get_json(app, "/v1/config", Some("k-secret")).await;
        assert_eq!(status, StatusCode::OK, "带对的 key 应放行");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 无 key 时放行（阶段 5 验收 12 的一部分）。
    ///
    /// 与 `hot_field_applies_to_live_budget` 的区别：那条验的是
    /// `config_api` 内部逻辑，这条验的是**装配真的把钩子挂对了** ——
    /// `BrainHandle::with_config` 里那句 `sup.factory().budget()`。
    /// 只验前者的话，装配路径上把预算挂错地方（比如挂到
    /// `Supervisor::budget` 那种私有不存在的路径）测试照样绿。
    #[tokio::test]
    async fn config_patch_reaches_live_team_budget() {
        // 造一个启用了团队的真实 Deps。
        let llm = jarvis_brain::LlmClient::new("http://127.0.0.1:1/v1", "sk-test", "cfg-model")
            .expect("构造 LLM 客户端");
        let executor: Arc<dyn TaskExecutor> = MockExec::new();
        let registry = Arc::new(jarvis_brain::AgentRegistry::with_builtins());
        let (team_orch, factory) = jarvis_brain::Supervisor::wire(
            Arc::new(llm.clone()),
            executor.clone(),
            OrchestratorConfig::default(),
            registry.clone(),
            jarvis_brain::ToolRegistry::with_builtins(),
            jarvis_brain::ToolDispatcher::new(),
            jarvis_brain::Stats::new(),
        );
        let sup = jarvis_brain::Supervisor::new(Arc::new(team_orch), registry, Arc::new(factory))
            .with_config(jarvis_brain::SupervisorConfig {
                max_delegations: 3,
                enable_delegation: true,
            });
        // 装配方拿到的就是这一份预算 —— 断言的对象必须是它。
        let budget = sup.factory().budget().clone();
        assert_eq!(budget.max(), 3, "前提：预算从 3 开始");

        let mut deps = cfg_deps();
        let d = Arc::get_mut(&mut deps).expect("唯一持有");
        d.team = Some(Arc::new(sup));

        // 走真实的 `with_config`（装配路径的入口）。
        let dir = std::env::temp_dir().join(format!("jarvis-cfg-live-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("jarvis.toml");
        std::fs::write(&path, "[team]\nenable = true\nmax_delegations = 3\n").unwrap();

        let mut cfg = AppConfig::default();
        cfg.team.enable = true;
        cfg.team.max_delegations = 3;

        let handle = crate::ingress::BrainHandle::new(deps, Arc::new(Sessions::new(8, IDLE_TTL_MS)))
            .with_config(&cfg, Some(path.clone()));
        let state = AppState {
            deps: handle.deps().clone(),
            sessions: handle.sessions().clone(),
            state: handle.state().clone(),
            config_path: handle.config_path().cloned(),
            adapters: handle.adapters().clone(),
            links: handle.links().clone(),
            // 测试路径不启用知识库。
            kb: crate::kb_state::KbState::Disabled,
        };
        let app = router(state);

        let resp = app
            .oneshot(
                Request::builder()
                    .method("PATCH")
                    .uri("/v1/config")
                    .header("content-type", "application/json")
                    .body(Body::from(r#"{"team.max_delegations":11}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["applied"], serde_json::json!(["team.max_delegations"]));

        assert_eq!(
            budget.max(),
            11,
            "运行时预算必须真的变了（装配路径的钩子挂错了）"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 12. 未配 key 时放行。
    #[tokio::test]
    async fn config_endpoints_open_when_no_keys() {
        let (state, path) = config_state(&[]);
        let dir = path.parent().unwrap().to_path_buf();
        let app = router(state);
        let (status, _) = get_json(app, "/v1/config", None).await;
        assert_eq!(status, StatusCode::OK, "没配 key 应放行");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 没有配置文件路径时 PATCH 拒绝（而不是凭空造一个文件）。
    #[tokio::test]
    async fn config_patch_without_path_is_400() {
        let state = AppState::for_test(cfg_deps(), Arc::new(Sessions::new(8, IDLE_TTL_MS)));
        assert!(state.config_path.is_none(), "前提：没有路径");
        let app = router(state);

        let resp = app
            .oneshot(
                Request::builder()
                    .method("PATCH")
                    .uri("/v1/config")
                    .header("content-type", "application/json")
                    .body(Body::from(r#"{"llm.model":"x"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
    }

    // -----------------------------------------------------------------------
    // 测试替身
    // -----------------------------------------------------------------------

    /// 假执行部：收任务就回执，但不真跑。
    ///
    /// 这些测试全部走「模型判断不需要执行」的路径，执行部只是为了让
    /// `Orchestrator::new` 有东西可填 —— 不起子进程，不依赖外部二进制，
    /// 这是「测试不该依赖部署环境」的具体落地。
    struct MockExec {
        submitted: StdMutex<Vec<TaskRequest>>,
    }

    impl MockExec {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                submitted: StdMutex::new(Vec::new()),
            })
        }
    }

    #[async_trait::async_trait]
    impl TaskExecutor for MockExec {
        async fn submit(&self, task: TaskRequest) -> jarvis_brain::Result<Ack> {
            let task_id = task.task_id.clone();
            self.submitted.lock().unwrap().push(task);
            Ok(Ack {
                task_id,
                accepted: true,
                estimated_seconds: 0,
                reason: String::new(),
            })
        }

        async fn cancel(&self, _task_id: &str) -> jarvis_brain::Result<()> {
            Ok(())
        }

        fn subscribe(&self, _task_id: &str) -> tokio::sync::broadcast::Receiver<Frame> {
            let (tx, rx) = tokio::sync::broadcast::channel(1);
            // 立刻 drop tx：订阅者会收到 Closed，`collect` 据此收尾。
            drop(tx);
            rx
        }
    }

    /// 极简 OpenAI 兼容桩：记录每个请求体，回一条固定的 decision JSON。
    ///
    /// 为什么记录请求体：会话隔离无法从回复内容直接看出（回复是固定的），
    /// 但**历史会被渲染进提示词**，所以「B 的请求体里有没有 A 的话」
    /// 就是隔离是否生效的直接证据。这比去读会话内部结构更接近真实行为。
    pub(crate) struct MockLlm {
        base_url: String,
        bodies: Arc<StdMutex<Vec<String>>>,
        hits: Arc<AtomicUsize>,
    }

    impl MockLlm {
        pub(crate) async fn start() -> Self {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
                .await
                .expect("绑定回环端口");
            let addr = listener.local_addr().expect("取本地地址");
            let bodies = Arc::new(StdMutex::new(Vec::new()));
            let hits = Arc::new(AtomicUsize::new(0));

            let sink = bodies.clone();
            let counter = hits.clone();
            tokio::spawn(async move {
                loop {
                    let Ok((mut sock, _)) = listener.accept().await else {
                        return;
                    };
                    let sink = sink.clone();
                    let counter = counter.clone();
                    tokio::spawn(async move {
                        use tokio::io::AsyncWriteExt;
                        // 必须读到完整请求体，不能只 read 一次：
                        // 回环上一次 read 通常只拿到头（几 KB 的历史渲染会分多段），
                        // 单次读会让「历史是否被注入」这类断言随机失败。
                        let req = read_http_request(&mut sock).await;
                        sink.lock().unwrap().push(req);
                        counter.fetch_add(1, Ordering::SeqCst);

                        // 固定回复：不执行，直接答一句。
                        let content = serde_json::json!({
                            "needs_execution": false,
                            "direct_reply": "好的",
                            "annotation": "",
                            "constraints": [],
                            "context": "",
                            "estimated_seconds": 0,
                            "reasoning": "测试",
                            "tool_calls": []
                        })
                        .to_string();

                        let body = serde_json::json!({
                            "choices": [{
                                "message": {"role": "assistant", "content": content},
                                "finish_reason": "stop"
                            }]
                        })
                        .to_string();
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\
                             Content-Length: {}\r\nConnection: close\r\n\r\n{}",
                            body.len(),
                            body
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                        let _ = sock.shutdown().await;
                    });
                }
            });

            Self {
                base_url: format!("http://{addr}/v1"),
                bodies,
                hits,
            }
        }

        pub(crate) fn request_bodies(&self) -> Vec<String> {
            self.bodies.lock().unwrap().clone()
        }

        /// 至今收到几个请求（用来断言「一次 LLM 都没调」）。
        pub(crate) fn hit_count(&self) -> usize {
            self.hits.load(Ordering::SeqCst)
        }

        /// 桩的端点（`http://127.0.0.1:PORT/v1`）。
        ///
        /// 热重载的夹具要用它构造一份「与客户端一致」的配置，
        /// 否则配置与 `LlmClient` 初值分叉，就造出了装配不会产生的状态。
        pub(crate) fn base_url(&self) -> &str {
            &self.base_url
        }

        fn client(&self) -> Arc<jarvis_brain::LlmClient> {
            Arc::new(
                jarvis_brain::LlmClient::new(&self.base_url, "", "mock")
                    .expect("配置合法")
                    .with_max_retries(0),
            )
        }
    }

    /// 读一个完整的 HTTP/1.1 请求（头 + Content-Length 指明的体）。
    ///
    /// 为什么要写这个小解析器：桩服务只关心「请求体里有没有某段历史」，
    /// 但必须拿到**完整的体**才能断言。回环上单次 `read` 不能保证这一点
    /// —— reqwest 常常先发头、再发体，两个 TCP 段到达时间不同。
    async fn read_http_request(sock: &mut tokio::net::TcpStream) -> String {
        use tokio::io::AsyncReadExt;

        let mut buf = Vec::new();
        let mut chunk = [0u8; 8192];
        let mut header_end = None;

        // 阶段一：读到 \r\n\r\n
        loop {
            let n = match sock.read(&mut chunk).await {
                Ok(0) | Err(_) => break,
                Ok(n) => n,
            };
            buf.extend_from_slice(&chunk[..n]);
            if let Some(pos) = find_subslice(&buf, b"\r\n\r\n") {
                header_end = Some(pos + 4);
                break;
            }
            if buf.len() > 4 << 20 {
                break; // 防御：不该有这么大的头
            }
        }

        let Some(header_end) = header_end else {
            return String::from_utf8_lossy(&buf).to_string();
        };

        // 阶段二：按 Content-Length 补足体
        let head = String::from_utf8_lossy(&buf[..header_end]).to_string();
        let want = content_length(&head).unwrap_or(0);
        let mut have = buf.len() - header_end;
        while have < want {
            let n = match sock.read(&mut chunk).await {
                Ok(0) | Err(_) => break,
                Ok(n) => n,
            };
            buf.extend_from_slice(&chunk[..n]);
            have += n;
        }

        String::from_utf8_lossy(&buf).to_string()
    }

    /// 从请求头里取 `Content-Length`（大小写不敏感）。
    fn content_length(head: &str) -> Option<usize> {
        head.lines()
            .find_map(|l| {
                let (k, v) = l.split_once(':')?;
                if k.trim().eq_ignore_ascii_case("content-length") {
                    v.trim().parse::<usize>().ok()
                } else {
                    None
                }
            })
    }

    fn find_subslice(hay: &[u8], needle: &[u8]) -> Option<usize> {
        hay.windows(needle.len()).position(|w| w == needle)
    }

    /// 构造测试用 deps：mock LLM + mock 执行部，不碰数据库、不起子进程。
    ///
    /// `pub(crate)`：`brain_stdin` 的测试复用它 —— 一旦各造一份，
    /// 「HTTP 侧能跑、stdio 侧跑不了」这类分叉就会在测试里先出现而没人发现。
    pub(crate) fn test_deps(llm: &MockLlm) -> Arc<Deps> {
        let executor: Arc<dyn TaskExecutor> = MockExec::new();
        let orch = Orchestrator::new(llm.client(), executor, OrchestratorConfig::default());
        Arc::new(Deps {
            switches: Arc::new(jarvis_brain::plugin::switches::PluginSwitches::new()),
            active_turns: Arc::new(jarvis_brain::plugin::active_turns::ActiveTurns::new()),
            orch: Arc::new(orch),
            exec: None,
            // 测试夹具不挂钩子宿主 —— 宿主能力在真实装配里由 `assemble` 造，
            // 这里给一个空实现（它的三个动作在测试里不被调用）。
            host_abilities: std::sync::Arc::new(crate::host_abilities::KernelHostAbilities::empty()),
            persona: jarvis_brain::persona::Persona::new("我是测试人格。"),
            evolve_cfg: jarvis_brain::EvolveConfig {
                enabled: false,
                ..Default::default()
            },
            guard: jarvis_brain::Guard::default(),
            reflector: None,
            model: "mock-model".to_string(),
            persona_id: "main".to_string(),
            applied: crate::config_file::AppliedFacts::default(),
            // 既有用例不测 OpenAI 兼容层，给一份「无 key、无语音」的最小配置。
            openai: Arc::new(crate::openai_compat::CompatState {
                api_keys: Vec::new(),
                chat_model: "mock-model".to_string(),
                stt_model: String::new(),
                tts_model: String::new(),
                tts_voice: String::new(),
                audio: Arc::new(crate::openai_compat::NoAudio),
                stt_router: None,
                stream_delay: std::time::Duration::ZERO,
            }),
            // 既有用例不测团队：`None` = 走原来的单大脑路径，
            // 正是「不配 [team] 时行为不变」在测试里的落点。
            team: None,
            team_summary: None,
            // 默认进程内形态（隔离开关为 false 时就是这个）。
            plugin_health: crate::plugin_health::PluginHealthState::in_process(),
            cron_slot: crate::cron::CronSlot::new(),
            // 测试不测知识库，给关闭态。
            kb: crate::kb_state::KbState::Disabled,
            compressor: None,
            compressor_state: std::sync::Arc::new(crate::compress_cron::CompressorState::new()),
        })
    }

    /// 一个「永远回同一个结果」的钩子宿主，供本 crate 的端到端测试用。
    ///
    /// # 为什么在这里重写一份，而不复用 `jarvis_brain` 的 `test_support`
    ///
    /// 那个模块挂在 `#[cfg(test)]` 下 —— 它只在 **jarvis-brain 自己的**
    /// 测试构建里存在，跨 crate 不可见（`jarvis` 的测试编译的是
    /// jarvis-brain 的**非测试**产物）。所以这里用一个最小的本地实现：
    /// 握手帧 + 一个固定的 `HookResult`。
    ///
    /// 只需要 ver保证「轮到钩子时会返回什么」，不需要剧本、超时、panic 那些
    /// —— 那些在 jarvis-brain 内部测过了。
    pub(crate) struct FixedOutcomeHost {
        outcome: std::sync::Mutex<jarvis_proto::plugin::HookOutcome>,
        /// 握手阶段待交出的帧。
        handshake: std::sync::Mutex<Vec<jarvis_proto::plugin::PluginFrame>>,
        hooks: Vec<String>,
        /// 收到的 `HookCall` 载荷，按 (钩子名, payload) 记录。
        ///
        /// # 为什么需要它
        ///
        /// 这个假宿主原本只回固定 `outcome`，不看请求 —— 够测「拦下/放行」
        /// 这类行为，但测不了「内核到底给钩子送了什么」。而身份透传
        /// （`group_id` 到钩子 payload）恰恰只能靠「看请求」来验证。
        seen: std::sync::Mutex<Vec<(String, serde_json::Value)>>,
    }

    impl FixedOutcomeHost {
        pub(crate) fn new(
            hooks: &[&str],
            outcome: jarvis_proto::plugin::HookOutcome,
        ) -> Arc<Self> {
            use jarvis_proto::plugin::{
                HookListResponse, HookSpec, PluginFrame, PluginReady, PROTOCOL_VERSION,
            };
            let specs: Vec<HookSpec> = hooks
                .iter()
                .map(|h| HookSpec {
                    hook: (*h).to_string(),
                    priority: 0,
                })
                .collect();
            Arc::new(Self {
                outcome: std::sync::Mutex::new(outcome),
                handshake: std::sync::Mutex::new(vec![
                    PluginFrame::Ready(PluginReady {
                        protocol_version: PROTOCOL_VERSION,
                        host_id: "fixed-outcome-host".into(),
                        loaded: vec!["test".into()],
                        notes: vec![],
                    }),
                    PluginFrame::HookListOk(HookListResponse {
                        request_id: "hook-0".into(),
                        hooks: specs,
                    }),
                    PluginFrame::ToolListOk(jarvis_proto::plugin::ToolListResponse {
                        request_id: "hook-1".into(),
                        tools: vec![],
                    }),
                ]),
                hooks: hooks.iter().map(|h| (*h).to_string()).collect(),
                seen: std::sync::Mutex::new(Vec::new()),
            })
        }

        /// 某个钩子最后一次收到的 payload。
        pub(crate) fn last_payload(&self, hook: &str) -> Option<serde_json::Value> {
            self.seen
                .lock()
                .unwrap()
                .iter()
                .rev()
                .find(|(h, _)| h == hook)
                .map(|(_, p)| p.clone())
        }

        pub(crate) async fn into_dispatcher(
            self: Arc<Self>,
        ) -> jarvis_brain::plugin::remote_hooks::HookDispatcher {
            let host = jarvis_brain::plugin::remote_hooks::RemoteHookHost::handshake(self)
                .await
                .expect("固定宿主应当握手成功");
            jarvis_brain::plugin::remote_hooks::HookDispatcher::new(Arc::new(host))
        }
    }

    #[async_trait::async_trait]
    impl jarvis_proto::transport::FrameTransport<jarvis_proto::plugin::PluginFrame>
        for FixedOutcomeHost
    {
        async fn send(
            &self,
            frame: &jarvis_proto::plugin::PluginFrame,
        ) -> jarvis_proto::transport::Result<()> {
            use jarvis_proto::plugin::{HookResultFrame, PluginFrame};
            // 只有 `HookCall` 需要回帧。`Hello` / `ToolList` 由 `recv` 侧
            // 的预置队列覆盖；发出去就够。
            if let PluginFrame::HookCall(c) = frame {
                // 先记下请求再回包 —— 这个顺序让 `last_payload` 在
                // 调用方拿到响应时一定已经能看到它。
                self.seen
                    .lock()
                    .unwrap()
                    .push((c.hook.clone(), c.payload.clone()));
                let outcome = self.outcome.lock().unwrap().clone();
                self.handshake
                    .lock()
                    .unwrap()
                    .push(PluginFrame::HookResult(HookResultFrame {
                        request_id: c.request_id.clone(),
                        outcome,
                    }));
            }
            Ok(())
        }

        async fn recv(
            &self,
        ) -> jarvis_proto::transport::Result<Option<jarvis_proto::plugin::PluginFrame>> {
            // 队列空时**不能返回 `Ok(None)`** —— 读循环会把它当成 EOF，
            // 于是宿主被标记死亡，后续钩子调用全部走快速失败分支。
            //
            // 正确做法是「活着但暂时没有帧」：睡足，让调用方撞上它自己的
            // 超时（本测试不会等到那一步）。
            loop {
                {
                    let mut q = self.handshake.lock().unwrap();
                    if !q.is_empty() {
                        let next = q.remove(0);
                        return Ok(Some(next));
                    }
                }
                tokio::time::sleep(std::time::Duration::from_millis(5)).await;
            }
        }

        async fn close(&self) -> jarvis_proto::transport::Result<()> {
            Ok(())
        }
    }

    /// 带自定义编排器的 `Deps` —— 用来在端到端测试里挂钩子。
    ///
    /// # 为什么需要它
    ///
    /// `test_deps` 内部 `Orchestrator::new(...)` 建一个新的编排器，钩子
    /// 是在那之后用 `with_hooks` 挂上去的（builder 模式）。想测「静默拦截
    /// 真的到达适配器出口」，就必须把挂了钩子的编排器塞进 `Deps`。
    ///
    /// `Deps` 不可 `Clone`（里面是 `Arc` 与几个非 Clone 的状态），所以
    /// 这里整体重建一份而不是改字段 —— 与 `test_deps` 逐字段对齐，
    /// 只把 `orch` 换掉。
    pub(crate) fn test_deps_with_orch(
        llm: &MockLlm,
        hooks: jarvis_brain::plugin::remote_hooks::HookDispatcher,
    ) -> Arc<Deps> {
        let base = test_deps(llm);
        let executor: Arc<dyn TaskExecutor> = MockExec::new();
        let orch = Orchestrator::new(
            llm.client(),
            executor,
            OrchestratorConfig::default(),
        )
        .with_hooks(hooks);
        Arc::new(Deps {
            orch: Arc::new(orch),
            switches: base.switches.clone(),
            active_turns: base.active_turns.clone(),
            exec: base.exec.clone(),
            // 测试夹具不挂钩子宿主 —— 宿主能力在真实装配里由 `assemble` 造，
            // 这里给一个空实现（它的三个动作在测试里不被调用）。
            host_abilities: std::sync::Arc::new(crate::host_abilities::KernelHostAbilities::empty()),
            persona: base.persona.clone(),
            evolve_cfg: base.evolve_cfg.clone(),
            guard: base.guard.clone(),
            reflector: base.reflector.clone(),
            model: base.model.clone(),
            persona_id: base.persona_id.clone(),
            applied: base.applied.clone(),
            openai: base.openai.clone(),
            team: base.team.clone(),
            team_summary: base.team_summary.clone(),
            plugin_health: base.plugin_health.clone(),
            cron_slot: base.cron_slot.clone(),
            kb: base.kb.clone(),
            compressor: None,
            compressor_state: std::sync::Arc::new(crate::compress_cron::CompressorState::new()),
        })
    }

    /// 按脚本返回内容的 OpenAI 桩：用来驱动「主代理委派 → 智能体跑 → 汇总」。
    ///
    /// 与 [`MockLlm`] 的差别只在「回什么」：那个永远回同一句「好的」，
    /// 无法让主代理做出委派决定。这里按请求次序回预设 content。
    struct ScriptedLlm {
        base_url: String,
        bodies: Arc<StdMutex<Vec<String>>>,
    }

    impl ScriptedLlm {
        async fn start(script: Vec<String>) -> Self {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
                .await
                .expect("绑定回环端口");
            let addr = listener.local_addr().expect("取本地地址");
            let bodies = Arc::new(StdMutex::new(Vec::new()));
            let sink = bodies.clone();
            let counter = Arc::new(AtomicUsize::new(0));
            let idx_src = counter.clone();

            tokio::spawn(async move {
                loop {
                    let Ok((mut sock, _)) = listener.accept().await else {
                        return;
                    };
                    let sink = sink.clone();
                    let idx = idx_src.fetch_add(1, Ordering::SeqCst);
                    let content = script
                        .get(idx)
                        .or_else(|| script.last())
                        .cloned()
                        .unwrap_or_default();
                    tokio::spawn(async move {
                        use tokio::io::AsyncWriteExt;
                        let req = read_http_request(&mut sock).await;
                        sink.lock().unwrap().push(req);
                        let body = serde_json::json!({
                            "choices": [{
                                "message": {"role": "assistant", "content": content},
                                "finish_reason": "stop"
                            }]
                        })
                        .to_string();
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\
                             Content-Length: {}\r\nConnection: close\r\n\r\n{}",
                            body.len(),
                            body
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                        let _ = sock.shutdown().await;
                    });
                }
            });

            Self {
                base_url: format!("http://{addr}/v1"),
                bodies,
            }
        }

        fn client(&self) -> Arc<jarvis_brain::LlmClient> {
            Arc::new(
                jarvis_brain::LlmClient::new(&self.base_url, "", "mock")
                    .expect("配置合法")
                    .with_max_retries(0),
            )
        }

        fn request_bodies(&self) -> Vec<String> {
            self.bodies.lock().unwrap().clone()
        }
    }

    /// 造一份「团队启用」的 deps：主代理 + 三个内置智能体。
    ///
    /// 所有零件都与生产路径一致（`Supervisor::wire` + 共享预算），
    /// 只有 LLM 是桩。这样 HTTP 层测的才是真的接线，而不是另一套假实现。
    fn team_deps(llm: &ScriptedLlm) -> Arc<Deps> {
        let executor: Arc<dyn TaskExecutor> = MockExec::new();
        let registry = Arc::new(jarvis_brain::AgentRegistry::with_builtins());
        let (orch, factory) = jarvis_brain::Supervisor::wire(
            llm.client(),
            executor,
            OrchestratorConfig::default(),
            registry.clone(),
            jarvis_brain::ToolRegistry::with_builtins(),
            jarvis_brain::ToolDispatcher::new(),
            jarvis_brain::Stats::new(),
        );
        let sup = jarvis_brain::Supervisor::new(Arc::new(orch), registry, Arc::new(factory));
        Arc::new(Deps {
            // 团队路径不会用这个 orch（`run_turn` 优先走 team），
            // 但 `Deps` 的形状要求它存在。用同一个 LLM 桩，保证
            // 「万一真的走了单大脑路径」也不会去连外网。
            switches: Arc::new(jarvis_brain::plugin::switches::PluginSwitches::new()),
            active_turns: Arc::new(jarvis_brain::plugin::active_turns::ActiveTurns::new()),
            orch: Arc::new(Orchestrator::new(
                llm.client(),
                MockExec::new() as Arc<dyn TaskExecutor>,
                OrchestratorConfig::default(),
            )),
            exec: None,
            // 测试夹具不挂钩子宿主 —— 宿主能力在真实装配里由 `assemble` 造，
            // 这里给一个空实现（它的三个动作在测试里不被调用）。
            host_abilities: std::sync::Arc::new(crate::host_abilities::KernelHostAbilities::empty()),
            persona: jarvis_brain::persona::Persona::new("我是测试人格。"),
            evolve_cfg: jarvis_brain::EvolveConfig {
                enabled: false,
                ..Default::default()
            },
            guard: jarvis_brain::Guard::default(),
            reflector: None,
            model: "mock-model".to_string(),
            persona_id: "main".to_string(),
            applied: crate::config_file::AppliedFacts::default(),
            openai: Arc::new(crate::openai_compat::CompatState {
                api_keys: Vec::new(),
                chat_model: "mock-model".to_string(),
                stt_model: String::new(),
                tts_model: String::new(),
                tts_voice: String::new(),
                audio: Arc::new(crate::openai_compat::NoAudio),
                stt_router: None,
                stream_delay: std::time::Duration::ZERO,
            }),
            team: Some(Arc::new(sup)),
            team_summary: Some("已启用，max_delegations=3，智能体：coder / researcher / ops".to_string()),
            // 默认进程内形态（隔离开关为 false 时就是这个）。
            plugin_health: crate::plugin_health::PluginHealthState::in_process(),
            cron_slot: crate::cron::CronSlot::new(),
            // 测试不测知识库，给关闭态。
            kb: crate::kb_state::KbState::Disabled,
            compressor: None,
            compressor_state: std::sync::Arc::new(crate::compress_cron::CompressorState::new()),
        })
    }

    fn decision(reply: &str, tool_calls: &str) -> String {
        format!(
            r#"{{"needs_execution":false,"direct_reply":"{}","annotation":"","constraints":[],"context":"","estimated_seconds":0,"reasoning":"t","tool_calls":{}}}"#,
            reply, tool_calls
        )
    }

    // -----------------------------------------------------------------------
    // 团队：HTTP 响应里的 jarvis.delegations
    // -----------------------------------------------------------------------

    /// 委派发生时，`/v1/chat` 的响应里必须有 `delegations` 数组。
    #[tokio::test]
    async fn chat_reports_delegations_when_team_delegates() {
        let llm = ScriptedLlm::start(vec![
            // 主代理：委派 coder
            decision(
                "",
                r#"[{"tool":"delegate_task","args":{"agent":"coder","task":"修 bug"}}]"#,
            ),
            // coder：直接给答案（不再委派）
            decision("改好了", "[]"),
            // 主代理汇总
            "汇总：coder 改好了".to_string(),
        ])
        .await;

        let app = router(AppState::for_test(team_deps(&llm), Arc::new(Sessions::new(8, IDLE_TTL_MS))));

        let resp = app
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"s1","text":"帮我修 bug"}"#,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
        let v = body_json(resp).await;

        let d = &v["delegations"];
        assert!(d.is_array(), "应回报委派数组: {v}");
        let arr = d.as_array().unwrap();
        assert_eq!(arr.len(), 1);
        assert_eq!(arr[0]["agent"], "coder");
        assert_eq!(arr[0]["executed"], false);
        assert!(arr[0]["elapsed_ms"].is_number(), "应带耗时");
        assert_eq!(v["reply"], "汇总：coder 改好了");
    }

    // -----------------------------------------------------------------------
    // 身份透传：`group_id` 从请求体一路到钩子 payload
    // -----------------------------------------------------------------------

    /// **`/v1/chat` 的 `group_id` 必须出现在钩子 payload 里。**
    ///
    /// # 为什么这条必须存在
    ///
    /// 「按群白黑名单」类插件（`group-llm-guard` / `session-gate` /
    /// `feature-toggle`）的判定完全依赖这个字段。它断了不会报错 ——
    /// 只会让那些插件永远走「不知道是哪个群」的降级分支，
    /// 表现为「配置了白名单但不生效」。
    ///
    /// 而 `session_id` 的形状 `qq:123456` 无法区分私聊与群，
    /// 所以这个字段**必须由适配器显式给**，内核不猜。
    #[tokio::test]
    async fn chat_passes_group_id_to_hook_payload() {
        use jarvis_proto::plugin::{HookOutcome, HOOK_ON_TURN_BEGIN};

        let llm = MockLlm::start().await;
        let host = FixedOutcomeHost::new(&[HOOK_ON_TURN_BEGIN], HookOutcome::Continue);
        // 必须用带钩子的 deps —— `team_deps` 建出来的编排器上没挂 host，
        // 钩子一次都不会被调用，`last_payload` 永远是 None。
        let deps = test_deps_with_orch(&llm, host.clone().into_dispatcher().await);
        let app = router(AppState::for_test(deps, Arc::new(Sessions::new(8, IDLE_TTL_MS))));

        let resp = app
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"qq:g123","text":"你好","user_id":"u1","platform":"qq","group_id":"g123"}"#,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);

        let payload = host
            .last_payload(HOOK_ON_TURN_BEGIN)
            .expect("应当调过 on_turn_begin");
        let ident = payload
            .get("ident")
            .expect("payload 里应当有 ident（三个字段都给了）");
        assert_eq!(ident["group_id"], "g123", "群 id 要从请求体透传上来");
        assert_eq!(ident["sender_id"], "u1");
        assert_eq!(ident["platform"], "qq");
        assert_eq!(ident["session_id"], "qq:g123");
    }

    /// **不传 `group_id` 时，`ident` 里这个键不该出现。**
    ///
    /// `TurnIdentity::to_payload` 把空值归一成「键缺席」而不是
    /// `"group_id": ""` —— 插件用「键在不在」判断有没有群信息，
    /// 而不是靠「值是不是空串」猜。两种写法混用是 bug 的温床。
    #[tokio::test]
    async fn chat_omits_group_id_when_not_provided() {
        use jarvis_proto::plugin::{HookOutcome, HOOK_ON_TURN_BEGIN};

        let llm = MockLlm::start().await;
        let host = FixedOutcomeHost::new(&[HOOK_ON_TURN_BEGIN], HookOutcome::Continue);
        let deps = test_deps_with_orch(&llm, host.clone().into_dispatcher().await);
        let app = router(AppState::for_test(deps, Arc::new(Sessions::new(8, IDLE_TTL_MS))));

        let resp = app
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"qq:u1","text":"你好","user_id":"u1"}"#,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);

        let payload = host
            .last_payload(HOOK_ON_TURN_BEGIN)
            .expect("应当调过 on_turn_begin");
        // 没有 group_id 时 ident 仍可能存在（sender/platform 有值），
        // 但里面不该有 group_id 键。
        if let Some(ident) = payload.get("ident") {
            assert!(
                ident.get("group_id").is_none(),
                "没传群 id 时不该凭空造一个: {ident}"
            );
        }
    }

    /// 没有委派时**键不出现**（不是空数组）—— 向后兼容的判据。
    #[tokio::test]
    async fn chat_omits_delegations_when_not_delegating() {
        let llm = ScriptedLlm::start(vec![decision("直接答", "[]")]).await;
        let app = router(AppState::for_test(team_deps(&llm), Arc::new(Sessions::new(8, IDLE_TTL_MS))));

        let resp = app
            .oneshot(post_chat("/v1/chat", r#"{"session_id":"s1","text":"你好"}"#))
            .await
            .unwrap();
        let v = body_json(resp).await;
        assert!(
            v.get("delegations").is_none(),
            "没委派时这个键必须不存在: {v}"
        );
    }

    /// `/v1/chat/completions` 的 `jarvis.delegations` 与 `/v1/chat` 同形。
    #[tokio::test]
    async fn completions_reports_JARVIS_delegations() {
        let llm = ScriptedLlm::start(vec![
            decision(
                "",
                r#"[{"tool":"delegate_task","args":{"agent":"ops","task":"看负载"}}]"#,
            ),
            decision("负载 3.2", "[]"),
            "汇总：负载 3.2".to_string(),
        ])
        .await;

        let mut deps = team_deps(&llm);
        // 这个入口需要 key 表非空（否则 `authenticate` 直接放行也走通，但为稳妥给个 key）
        let app = router(AppState::for_test(
            {
                let d = Arc::get_mut(&mut deps).expect("唯一持有");
                d.openai = Arc::new(crate::openai_compat::CompatState {
                    api_keys: vec!["k-test".to_string()],
                    chat_model: "mock-model".to_string(),
                    stt_model: String::new(),
                    tts_model: String::new(),
                    tts_voice: String::new(),
                    audio: Arc::new(crate::openai_compat::NoAudio),
                    stt_router: None,
                    stream_delay: std::time::Duration::ZERO,
                });
                deps.clone()
            },
            Arc::new(Sessions::new(8, IDLE_TTL_MS)),
        ));

        let req = Request::builder()
            .method("POST")
            .uri("/v1/chat/completions")
            .header("content-type", "application/json")
            .header("authorization", "Bearer k-test")
            .body(Body::from(
                r#"{"model":"mock-model","messages":[{"role":"user","content":"看下负载"}]}"#,
            ))
            .unwrap();

        let resp = app.oneshot(req).await.unwrap();
        assert_eq!(resp.status(), 200);
        let v = body_json(resp).await;

        let d = &v["jarvis"]["delegations"];
        assert!(d.is_array(), "应回报委派数组: {v}");
        assert_eq!(d[0]["agent"], "ops");
        assert_eq!(v["choices"][0]["message"]["content"], "汇总：负载 3.2");
    }

    /// 团队没启用时，`/v1/health` 不带 `team` 键（与其它可选键一致）。
    #[tokio::test]
    async fn health_omits_team_when_disabled() {
        let llm = MockLlm::start().await;
        let app = router(AppState::for_test(test_deps(&llm), Arc::new(Sessions::new(8, IDLE_TTL_MS))));
        let resp = app
            .oneshot(
                Request::builder()
                    .uri("/v1/health")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        let v = body_json(resp).await;
        assert!(v.get("team").is_none(), "未启用时不该有 team 键: {v}");
    }

    /// 团队启用时，`/v1/health` 带一份摘要。
    #[tokio::test]
    async fn health_reports_team_when_enabled() {
        let llm = ScriptedLlm::start(vec![decision("ok", "[]")]).await;
        let app = router(AppState::for_test(team_deps(&llm), Arc::new(Sessions::new(8, IDLE_TTL_MS))));
        let resp = app
            .oneshot(
                Request::builder()
                    .uri("/v1/health")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        let v = body_json(resp).await;
        let team = v["team"].as_str().expect("team 应是字符串");
        assert!(team.contains("coder"), "{team}");
    }
    async fn body_json(resp: axum::response::Response) -> serde_json::Value {
        let bytes = axum::body::to_bytes(resp.into_body(), 1 << 20)
            .await
            .expect("读响应体");
        serde_json::from_slice(&bytes).expect("响应应是 JSON")
    }

    fn get_req(uri: &str) -> Request<Body> {
        Request::builder()
            .method("GET")
            .uri(uri)
            .body(Body::empty())
            .unwrap()
    }

    // -----------------------------------------------------------------------
    // 2.5 GET /v1/session/{id}（会话查询）
    // -----------------------------------------------------------------------

    /// 查一个从未存在过的会话：200 + `exists: false`，**不是 404**。
    ///
    /// 口径与 `DELETE` 一致（幂等，不为「不存在」制造错误分支）——
    /// 见 `handle_session_info` 的文档。
    #[tokio::test]
    async fn session_info_missing_is_200_not_404() {
        let llm = MockLlm::start().await;
        let app = router(AppState::for_test(test_deps(&llm), Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS))));

        let resp = app
            .oneshot(get_req("/v1/session/never-seen"))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["ok"], true);
        assert_eq!(v["exists"], false);
        assert_eq!(v["turn_count"], 0);
        assert_eq!(v["session_id"], "never-seen");
        assert!(v["turns"].as_array().unwrap().is_empty());
    }

    /// 查询**不能**创建会话：查完表里仍然是空的。
    ///
    /// 这是 `peek` 与 `get_or_create` 必须分开的那条理由 ——
    /// 用后者实现查询会让「查不存在的 id」在表里留下一条空记录。
    #[tokio::test]
    async fn session_info_does_not_create_session() {
        let llm = MockLlm::start().await;
        let sessions = Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS));
        let app = router(AppState::for_test(test_deps(&llm), sessions.clone()));

        let _ = app.oneshot(get_req("/v1/session/ghost")).await.unwrap();
        assert_eq!(sessions.len(), 0, "查询不该创建会话");
    }

    /// 聊两轮后查：拿到的历史必须与真的发进 LLM 的那两句一致，
    /// 且 `executed` 字段如实带回。
    #[tokio::test]
    async fn session_info_returns_real_history() {
        let llm = MockLlm::start().await;
        let sessions = Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS));
        let app = router(AppState::for_test(test_deps(&llm), sessions.clone()))
        .clone();

        for text in ["第一句-标记", "第二句-标记"] {
            let resp = app
                .clone()
                .oneshot(post_chat(
                    "/v1/chat",
                    &format!(r#"{{"session_id":"probe","text":"{text}"}}"#),
                ))
                .await
                .unwrap();
            assert_eq!(resp.status(), StatusCode::OK);
        }

        let resp = app.oneshot(get_req("/v1/session/probe")).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["exists"], true);
        assert_eq!(v["turn_count"], 2);
        assert_eq!(v["session_id"], "probe", "原样 id 应直接命中");
        let turns = v["turns"].as_array().expect("turns 应是数组");
        assert_eq!(turns[0]["user"], "第一句-标记");
        assert_eq!(turns[1]["user"], "第二句-标记");
        assert_eq!(turns[0]["assistant"], "好的");
        assert_eq!(turns[0]["executed"], false);
        assert!(turns[0]["at_ms"].as_i64().unwrap() > 0, "应带时间戳");
        assert!(v["last_active_ms"].as_i64().unwrap() > 0);
    }

    /// 会话隔离在查询接口上同样成立：A 的历史里不该出现 B 的话。
    #[tokio::test]
    async fn session_info_is_isolated_per_session() {
        let llm = MockLlm::start().await;
        let app = router(AppState::for_test(test_deps(&llm), Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS))))
        .clone();

        for (sid, text) in [("A", "AAA-独特标记"), ("B", "BBB-独特标记")] {
            let _ = app
                .clone()
                .oneshot(post_chat(
                    "/v1/chat",
                    &format!(r#"{{"session_id":"{sid}","text":"{text}"}}"#),
                ))
                .await
                .unwrap();
        }

        let v = body_json(app.clone().oneshot(get_req("/v1/session/A")).await.unwrap()).await;
        let dump = v.to_string();
        assert!(dump.contains("AAA-独特标记"), "A 自己的历史要在: {dump}");
        assert!(!dump.contains("BBB-独特标记"), "A 的历史里混进了 B: {dump}");
    }

    /// 清空之后查：`exists: false`（会话被移出表，不是「存在但 0 轮」）。
    #[tokio::test]
    async fn session_info_after_clear_reports_missing() {
        let llm = MockLlm::start().await;
        let app = router(AppState::for_test(test_deps(&llm), Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS))))
        .clone();

        let _ = app
            .clone()
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"gone","text":"一句话"}"#,
            ))
            .await
            .unwrap();

        let _ = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("DELETE")
                    .uri("/v1/session/gone")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();

        let v = body_json(app.oneshot(get_req("/v1/session/gone")).await.unwrap()).await;
        assert_eq!(v["exists"], false, "清空后该会话不在表里: {v}");
    }

    /// GET 与 DELETE 挂在同一条路径上：两个方法都必须还能用。
    ///
    /// 这条守的是「加 GET 时把 DELETE 弄丢了」—— 那种回归在
    /// 只测 GET 的用例里永远发现不了。
    #[tokio::test]
    async fn session_path_serves_both_get_and_delete() {
        let llm = MockLlm::start().await;
        let app = router(AppState::for_test(test_deps(&llm), Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS))))
        .clone();

        let _ = app
            .clone()
            .oneshot(post_chat("/v1/chat", r#"{"session_id":"both","text":"hi"}"#))
            .await
            .unwrap();

        let g = app.clone().oneshot(get_req("/v1/session/both")).await.unwrap();
        assert_eq!(g.status(), StatusCode::OK, "GET 必须可用");

        let d = app
            .oneshot(
                Request::builder()
                    .method("DELETE")
                    .uri("/v1/session/both")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(d.status(), StatusCode::OK, "DELETE 必须仍可用");
        let v = body_json(d).await;
        assert_eq!(v["cleared"], 1);
    }

    /// `/v1/chat/completions` 的会话带 key 命名空间：查询要能命中它，
    /// 并把**真实的** id（含前缀）回报出来。
    ///
    /// 没配 api_keys 时前缀是 `anon:`（见 `openai_compat::authenticate`）。
    #[tokio::test]
    async fn session_info_finds_namespaced_openai_session() {
        let llm = MockLlm::start().await;
        let app = router(AppState::for_test(test_deps(&llm), Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS))))
        .clone();

        // test_deps 的 api_keys 为空 → 不鉴权 → key_id = "anon"。
        let _ = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/v1/chat/completions")
                    .header("content-type", "application/json")
                    .body(Body::from(
                        r#"{"messages":[{"role":"user","content":"OPENAI-标记"}],
                            "metadata":{"session_id":"ns"}}"#,
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();

        let v = body_json(app.oneshot(get_req("/v1/session/ns")).await.unwrap()).await;
        assert_eq!(v["exists"], true, "应命中命名空间会话: {v}");
        assert_eq!(v["session_id"], "anon:ns", "应回报真实 id");
        assert!(v.to_string().contains("OPENAI-标记"));
    }

    fn post_chat(uri: &str, body: &str) -> Request<Body> {
        Request::builder()
            .method("POST")
            .uri(uri)
            .header("content-type", "application/json")
            .body(Body::from(body.to_string()))
            .unwrap()
    }

    // -----------------------------------------------------------------------
    // 1. 空 text → 400
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn empty_text_returns_400_bad_request() {
        let llm = MockLlm::start().await;
        let app = router(AppState::for_test(test_deps(&llm), Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS))));

        let resp = app
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"s1","text":"   ","user_id":"1","platform":"qq"}"#,
            ))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let v = body_json(resp).await;
        assert_eq!(v["code"], "bad_request");
        assert_eq!(v["error"], "text 不能为空");
    }

    /// 空 text 校验必须**先于** LLM 调用：连请求都不该发出去。
    #[tokio::test]
    async fn empty_text_does_not_touch_llm() {
        let llm = MockLlm::start().await;
        let app = router(AppState::for_test(test_deps(&llm), Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS))));
        let _ = app
            .oneshot(post_chat("/v1/chat", r#"{"session_id":"s1","text":""}"#))
            .await
            .unwrap();
        assert_eq!(llm.hits.load(Ordering::SeqCst), 0, "不该发 LLM 请求");
    }

    // -----------------------------------------------------------------------
    // 2. health
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn health_reports_version_and_model() {
        let llm = MockLlm::start().await;
        let app = router(AppState::for_test(test_deps(&llm), Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS))));

        let resp = app
            .oneshot(
                Request::builder()
                    .method("GET")
                    .uri("/v1/health")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["ok"], true);
        assert_eq!(v["version"], env!("CARGO_PKG_VERSION"));
        assert_eq!(v["model"], "mock-model");
        assert_eq!(v["persona"], "main");
        assert!(!v["version"].as_str().unwrap().is_empty());
    }

    // -----------------------------------------------------------------------
    // 3. 清空不存在的会话 → cleared: 0
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn clear_unknown_session_returns_zero() {
        let llm = MockLlm::start().await;
        let app = router(AppState::for_test(test_deps(&llm), Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS))));

        let resp = app
            .oneshot(
                Request::builder()
                    .method("DELETE")
                    .uri("/v1/session/never-seen")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["ok"], true);
        assert_eq!(v["cleared"], 0);
    }

    /// 清空已存在的会话：cleared 等于清掉的轮数，之后同一 id 是全新会话。
    #[tokio::test]
    async fn clear_existing_session_reports_turn_count() {
        let llm = MockLlm::start().await;
        let sessions = Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS));
        let app = router(AppState::for_test(test_deps(&llm), sessions.clone()))
        .clone();

        // 先真的聊两轮，让会话里有两轮历史
        for _ in 0..2 {
            let resp = app
                .clone()
                .oneshot(post_chat(
                    "/v1/chat",
                    r#"{"session_id":"qq:1","text":"你好"}"#,
                ))
                .await
                .unwrap();
            assert_eq!(resp.status(), StatusCode::OK);
        }

        let resp = app
            .oneshot(
                Request::builder()
                    .method("DELETE")
                    .uri("/v1/session/qq:1")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        let v = body_json(resp).await;
        assert_eq!(v["cleared"], 2, "两轮对话应报 cleared=2");
        assert_eq!(sessions.len(), 0, "会话应从表里移除");
    }

    // -----------------------------------------------------------------------
    // 4. 会话隔离
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn sessions_do_not_share_history() {
        let llm = MockLlm::start().await;
        let app = router(AppState::for_test(test_deps(&llm), Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS))))
        .clone();

        // A 说一句带独特标记的话
        let r = app
            .clone()
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"A","text":"AAA-独特标记"}"#,
            ))
            .await
            .unwrap();
        assert_eq!(r.status(), StatusCode::OK);

        // B 说另一句
        let r = app
            .clone()
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"B","text":"BBB-独特标记"}"#,
            ))
            .await
            .unwrap();
        assert_eq!(r.status(), StatusCode::OK);

        // A 再问一句（会带上 A 的历史，但绝不该有 B 的）
        let r = app
            .clone()
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"A","text":"A-第三句"}"#,
            ))
            .await
            .unwrap();
        assert_eq!(r.status(), StatusCode::OK);

        let bodies = llm.request_bodies();
        assert_eq!(bodies.len(), 3, "三轮对话应发三次 LLM 请求");

        // 第二、三次请求里，历史渲染的位置含有 A 的话，绝不含 B 的
        assert!(
            !bodies[2].contains("BBB-独特标记"),
            "A 的请求里混进了 B 的历史：{}",
            bodies[2]
        );
        assert!(
            bodies[2].contains("AAA-独特标记"),
            "A 的第二轮应带上自己的历史"
        );
        assert!(
            bodies[1].contains("BBB-独特标记") || !bodies[1].contains("AAA-独特标记"),
            "B 的请求不该带 A 的历史"
        );
        assert!(
            !bodies[1].contains("AAA-独特标记"),
            "B 的首轮不该看见 A 的话"
        );
    }

    // -----------------------------------------------------------------------
    // 5. 淘汰
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn capacity_evicts_least_recently_used() {
        // TTL 设成极大：本测试只验证容量淘汰，不该被空闲清理干扰。
        // （第一版用了 1000/2000 这类小时间戳，相对真实时钟等于「几十年前」，
        //   于是 get_or_create 里的 sweep_idle 先把两个会话清光了 —— 测试
        //   反而证明了空闲淘汰是对的，但验不到容量淘汰。）
        let sessions = Sessions::new(2, i64::MAX / 4);
        let base = now_ms();

        let a = sessions.get_or_create("a");
        let b = sessions.get_or_create("b");
        // 手动把活动时间锚定到「刚刚」附近，让 LRU 有确定答案
        a.touch(base - 2_000);
        b.touch(base - 1_000);
        assert_eq!(sessions.len(), 2);

        // 插入第三个 → 应淘汰 a（last_active 最小）
        let _c = sessions.get_or_create("c");
        assert_eq!(sessions.len(), 2, "不应超上限");
        assert!(
            sessions.map.read().unwrap().get("a").is_none(),
            "最久未用的 a 应被淘汰"
        );
        assert!(sessions.map.read().unwrap().get("b").is_some());
        assert!(sessions.map.read().unwrap().get("c").is_some());
    }

    /// 被淘汰的会话再访问时是**全新**的：历史归零，而不是「复活旧历史」。
    #[tokio::test]
    async fn evicted_session_restarts_empty() {
        let llm = MockLlm::start().await;
        let sessions = Arc::new(Sessions::new(1, IDLE_TTL_MS));
        let app = router(AppState::for_test(test_deps(&llm), sessions.clone()))
        .clone();

        let _ = app
            .clone()
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"old","text":"OLD-标记"}"#,
            ))
            .await
            .unwrap();

        // 插入新会话把 old 挤掉（容量 1）
        let _ = app
            .clone()
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"new","text":"NEW-标记"}"#,
            ))
            .await
            .unwrap();
        assert!(sessions.map.read().unwrap().get("old").is_none());

        // old 再进来：应是空历史
        let _ = app
            .clone()
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"old","text":"OLD-第二句"}"#,
            ))
            .await
            .unwrap();

        let bodies = llm.request_bodies();
        let last = bodies.last().unwrap();
        // 直接查全文，不做字节切片：切片可能切在 UTF-8 字符中间而 panic。
        assert!(
            !last.contains("OLD-标记"),
            "被淘汰后不该还记得旧历史"
        );
    }

    #[tokio::test]
    async fn idle_sessions_are_swept() {
        let sessions = Sessions::new(MAX_SESSIONS, 1_000);
        // 时间戳必须相对「当前」：`sweep_idle` 收到的是真实 now_ms，
        // 直接写 1_000 / 10_000 会让 TTL 判断落在几十年前，
        // 测出来的是「远古时间必然过期」这种没有意义的结论。
        let base = now_ms();
        let e = sessions.get_or_create("s");
        e.touch(base);

        // 未超时：不清
        assert_eq!(sessions.sweep_idle(base + 500), 0);
        assert_eq!(sessions.len(), 1);

        // 超时：清掉
        assert_eq!(sessions.sweep_idle(base + 10_000), 1);
        assert_eq!(sessions.len(), 0);
    }

    /// 同一会话的并发请求必须串行：模型侧看到的请求体里，
    /// 第二轮之前一定已经有第一轮的历史（说明锁生效、历史没丢）。
    #[tokio::test]
    async fn same_session_requests_are_serialized() {
        let llm = MockLlm::start().await;
        let app = router(AppState::for_test(test_deps(&llm), Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS))));

        let (r1, r2) = tokio::join!(
            app.clone().oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"same","text":"第一句"}"#
            )),
            app.clone().oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"same","text":"第二句"}"#
            )),
        );
        assert_eq!(r1.unwrap().status(), StatusCode::OK);
        assert_eq!(r2.unwrap().status(), StatusCode::OK);

        let bodies = llm.request_bodies();
        assert_eq!(bodies.len(), 2);
        // 串行执行 → 两次请求里必有一次带上了「第一句」作为历史
        let with_history = bodies.iter().filter(|b| b.contains("第一句")).count();
        assert!(with_history >= 1, "同会话的两轮不该互相覆盖");
    }

    // -----------------------------------------------------------------------
    // 适配器注册表端点
    // -----------------------------------------------------------------------

    /// 造一个「时钟可拨」的 `AppState` —— 过期测试不能真等 90 秒。
    fn adapter_state() -> (AppState, Arc<crate::adapter_registry::ManualClock>) {
            let clock = Arc::new(crate::adapter_registry::ManualClock::default());
        let mut state = AppState::for_test(cfg_deps(), Arc::new(Sessions::new(8, IDLE_TTL_MS)));
        state.adapters = Arc::new(crate::adapter_registry::AdapterRegistry::with_clock(
            clock.clone(),
        ));
        (state, clock)
    }

    /// 直接读时钟（`Clock` trait 只在模块内 import 一次）。
    fn now_of(clock: &crate::adapter_registry::ManualClock) -> i64 {
        use crate::adapter_registry::Clock;
        clock.now_ms()
    }

    fn post_json(uri: &str, body: &str) -> Request<Body> {
        Request::builder()
            .method("POST")
            .uri(uri)
            .header("content-type", "application/json")
            .body(Body::from(body.to_string()))
            .unwrap()
    }

    fn delete_req(uri: &str) -> Request<Body> {
        Request::builder()
            .method("DELETE")
            .uri(uri)
            .body(Body::empty())
            .unwrap()
    }

    /// 一条合法的注册体（字段名与 Python 侧 `registrar.py` 完全一致）。
    const QQ_REG: &str = r#"{
        "id":"qq-main","platform":"qq","display_name":"QQ 主号",
        "version":"2.0.0","voice_input":true,"voice_output":true,
        "active_sessions":4
    }"#;

    /// 7. `POST /v1/adapter/register` 回 200，并带回服务端时间戳与阈值。
    #[tokio::test]
    async fn adapter_register_returns_200_with_timestamps() {
        let (state, clock) = adapter_state();
        let app = router(state);

        let resp = app
            .oneshot(post_json("/v1/adapter/register", QQ_REG))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;

        assert_eq!(v["ok"], true);
        assert_eq!(v["adapter"]["id"], "qq-main");
        assert_eq!(v["adapter"]["platform"], "qq");
        assert_eq!(v["adapter"]["display_name"], "QQ 主号");
        assert_eq!(v["adapter"]["version"], "2.0.0");
        assert_eq!(v["adapter"]["voice_input"], true);
        assert_eq!(v["adapter"]["voice_output"], true);
        assert_eq!(v["adapter"]["active_sessions"], 4);
        // 时间戳由服务端填（请求里没给）。
        assert_eq!(
            v["adapter"]["last_seen_ms"],
            serde_json::json!(now_of(&clock))
        );
        assert_eq!(
            v["adapter"]["registered_at_ms"],
            serde_json::json!(now_of(&clock))
        );
        // 阈值与间隔必须回给适配器，否则它会自己写死一个值。
        assert_eq!(v["heartbeat_interval_secs"], 30);
        assert_eq!(v["liveness_ttl_ms"], 90_000);
    }

    /// 8. 缺必填字段（id / platform）回 400，且带契约形状的错误码。
    #[tokio::test]
    async fn adapter_register_missing_fields_is_400() {
        let (state, _clock) = adapter_state();
        let app = router(state);

        // 缺 id
        let resp = app
            .clone()
            .oneshot(post_json(
                "/v1/adapter/register",
                r#"{"platform":"qq"}"#,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let v = body_json(resp).await;
        assert_eq!(v["code"], "bad_request");
        assert!(v["error"].as_str().unwrap().contains("id"));

        // 缺 platform
        let resp = app
            .clone()
            .oneshot(post_json("/v1/adapter/register", r#"{"id":"x"}"#))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        assert_eq!(body_json(resp).await["code"], "bad_request");

        // 非法 id（带斜杠会污染 URL 路径）
        let resp = app
            .clone()
            .oneshot(post_json(
                "/v1/adapter/register",
                r#"{"id":"a/b","platform":"qq"}"#,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);

        // body 根本不是 JSON
        let resp = app
            .oneshot(post_json("/v1/adapter/register", "not json"))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
    }

    /// 9. `GET /v1/adapters` 返回在线列表 + 计数。
    #[tokio::test]
    async fn adapter_list_returns_registered_adapters() {
        let (state, _clock) = adapter_state();
        let app = router(state);

        let _ = app
            .clone()
            .oneshot(post_json("/v1/adapter/register", QQ_REG))
            .await
            .unwrap();
        let _ = app
            .clone()
            .oneshot(post_json(
                "/v1/adapter/register",
                r#"{"id":"tg-bot","platform":"telegram","version":"1.0.0"}"#,
            ))
            .await
            .unwrap();

        let (status, v) = get_json(app, "/v1/adapters", None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(v["ok"], true);
        assert_eq!(v["count"], 2);
        let arr = v["adapters"].as_array().expect("adapters 应是数组");
        // 按 id 排序：`qq-main` < `tg-bot`。
        assert_eq!(arr[0]["id"], "qq-main");
        assert_eq!(arr[1]["id"], "tg-bot");
        // 精简字段之外的完整字段也要在（这是给连线图节点用的）。
        assert!(arr[1]["last_seen_ms"].is_number());
        assert!(arr[1]["registered_at_ms"].is_number());
        // display_name 缺省时用 platform 兜底，而不是空串。
        assert_eq!(arr[1]["display_name"], "telegram");
        // version 缺省时不是空串。
        assert_eq!(arr[1]["version"], "1.0.0");
    }

    /// 10. DELETE 之后列表少一个；重复 DELETE 仍 200 且 `removed:false`。
    #[tokio::test]
    async fn adapter_delete_removes_from_list() {
        let (state, _clock) = adapter_state();
        let app = router(state);

        let _ = app
            .clone()
            .oneshot(post_json("/v1/adapter/register", QQ_REG))
            .await
            .unwrap();
        let (_, v) = get_json(app.clone(), "/v1/adapters", None).await;
        assert_eq!(v["count"], 1);

        let resp = app
            .clone()
            .oneshot(delete_req("/v1/adapter/qq-main"))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["removed"], true);
        assert_eq!(v["id"], "qq-main");

        let (_, v) = get_json(app.clone(), "/v1/adapters", None).await;
        assert_eq!(v["count"], 0, "下线后列表应少一个");

        // 幂等：再删一次不是 404。
        let resp = app
            .oneshot(delete_req("/v1/adapter/qq-main"))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(body_json(resp).await["removed"], false);
    }

    /// 11. `health.adapters` 反映真实注册（且只带精简字段）。
    #[tokio::test]
    async fn health_adapters_reflect_registry() {
        let (state, _clock) = adapter_state();
        let app = router(state);

        // 没注册时是**空数组**而不是缺键：空数组表达「注册表在，但没人接」，
        // 比缺键（会被误读成「后端太旧」）更有信息量。
        let (_, v) = get_json(app.clone(), "/v1/health", None).await;
        assert_eq!(v["adapters"], serde_json::json!([]));

        let _ = app
            .clone()
            .oneshot(post_json("/v1/adapter/register", QQ_REG))
            .await
            .unwrap();

        let (status, v) = get_json(app, "/v1/health", None).await;
        assert_eq!(status, StatusCode::OK);
        let arr = v["adapters"].as_array().expect("adapters 应是数组");
        assert_eq!(arr.len(), 1);
        assert_eq!(arr[0]["id"], "qq-main");
        assert_eq!(arr[0]["voice_output"], true);
        // 精简：不要把时间戳与会话数塞进每 10 秒一轮的探活里。
        assert!(arr[0].get("last_seen_ms").is_none());
        assert!(arr[0].get("active_sessions").is_none());
    }

    /// 12. 心跳刷新；拨过 90 秒之后 health 与列表都不再报它。
    #[tokio::test]
    async fn adapters_expire_after_ttl_without_heartbeat() {
        let (state, clock) = adapter_state();
        let app = router(state);

        let _ = app
            .clone()
            .oneshot(post_json("/v1/adapter/register", QQ_REG))
            .await
            .unwrap();

        // 89.999 秒：还活着。
        clock.advance(crate::adapter_registry::LIVENESS_TTL_MS - 1);
        let (_, v) = get_json(app.clone(), "/v1/health", None).await;
        assert_eq!(v["adapters"].as_array().unwrap().len(), 1);

        // 再过 2 毫秒：越过 90 秒阈值，两个端点同时不再报它。
        clock.advance(2);
        let (_, v) = get_json(app.clone(), "/v1/health", None).await;
        assert_eq!(v["adapters"].as_array().unwrap().len(), 0, "过期后 health 不该再报");
        let (_, v) = get_json(app.clone(), "/v1/adapters", None).await;
        assert_eq!(v["count"], 0, "过期后列表不该再报");

        // 补一次心跳就回来了 —— 这正是「崩溃后重启会自动恢复」的路径。
        let _ = app
            .clone()
            .oneshot(post_json("/v1/adapter/register", QQ_REG))
            .await
            .unwrap();
        let (_, v) = get_json(app, "/v1/adapters", None).await;
        assert_eq!(v["count"], 1, "心跳应让它重新上线");
    }

    /// 额外：注册表是**进程级一份**，HTTP 请求之间共享。
    #[tokio::test]
    async fn registry_is_shared_across_requests() {
        let (state, _clock) = adapter_state();
        let registry = state.adapters.clone();
        let app = router(state);

        let _ = app
            .oneshot(post_json("/v1/adapter/register", QQ_REG))
            .await
            .unwrap();
        // 绕过 HTTP 直接查同一张表：说明 handler 用的就是 `AppState` 那份，
        // 而不是每次请求新建一个。
        assert_eq!(registry.len(), 1);
        assert_eq!(registry.list_live()[0].id, "qq-main");
    }

    // -----------------------------------------------------------------------
    // llm.* 热重载的端到端验证
    //
    // 这一组守的是「配置真的生效」，而不是「字段变了」。
    // 只断言 `GET /v1/config` 返回新值，证明的是文件/快照层面；
    // 中间还隔着 ConfigApi → ArcSwap<LlmSettings> → send_once 构造请求体
    // 三层，任何一层读错字段都过。所以这里断言的是**桩服务器收到的请求体**。
    // -----------------------------------------------------------------------

    /// 造一个「PATCH 能真改到运行时」的 `AppState`。
    ///
    /// 与 `test_deps` 的差别只有两点，其余逐字相同：
    /// 1. 把 `LlmClient` 的 `Arc` 留一份出来（热重载的改写目标）；
    /// 2. 配置快照与客户端初值**一致**，并把 llm 钩子挂上。
    ///
    /// 第 2 点是硬要求：`apply_llm_hot` 从「合并后的配置」取全部五个字段
    /// （保证一次 swap 内同源、无竞态），前提就是「配置即事实来源」——
    /// 与 `assemble` 的构造方式一致。夹具若让两者分叉，就会造出装配
    /// 永远不会产生的状态。
    fn llm_hot_state(
        llm: &MockLlm,
    ) -> (AppState, PathBuf, Arc<jarvis_brain::LlmClient>) {
        let dir = std::env::temp_dir().join(format!(
            "jarvis-llm-hot-{}",
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&dir).expect("建临时目录");
        let path = dir.join("jarvis.toml");

        // `MockLlm::client()` 自带 model="mock" / 空 key，配置照抄它。
        let client = llm.client();
        let endpoint = llm.base_url();
        let cfg = crate::config_file::from_toml_str(&format!(
            "[llm]\nbase_url = \"{endpoint}\"\napi_key = \"\"\nmodel = \"mock\"\n"
        ))
        .expect("测试配置应合法");
        std::fs::write(
            &path,
            format!(
                "[llm]\nbase_url = \"{endpoint}\"\napi_key = \"\"\nmodel = \"mock\"\n"
            ),
        )
        .expect("写初始配置");

        let executor: Arc<dyn TaskExecutor> = MockExec::new();
        let orch = Orchestrator::new(client.clone(), executor, OrchestratorConfig::default());

        // 与 `test_deps` 逐字段相同，只把 `orch` 换成挂在同一个 `LlmClient`
        // 上的那一份。不直接改 `test_deps` 的产物：`Deps` 不是 `Clone`，
        // 而且那些字段本来就是「启动期定死的只读约定」，复制一份语义更清楚。
        let deps = Deps {
            switches: Arc::new(jarvis_brain::plugin::switches::PluginSwitches::new()),
            active_turns: Arc::new(jarvis_brain::plugin::active_turns::ActiveTurns::new()),
            orch: Arc::new(orch),
            exec: None,
            // 测试夹具不挂钩子宿主 —— 宿主能力在真实装配里由 `assemble` 造，
            // 这里给一个空实现（它的三个动作在测试里不被调用）。
            host_abilities: std::sync::Arc::new(crate::host_abilities::KernelHostAbilities::empty()),
            persona: jarvis_brain::persona::Persona::new("我是测试人格。"),
            evolve_cfg: jarvis_brain::EvolveConfig {
                enabled: false,
                ..Default::default()
            },
            guard: jarvis_brain::Guard::default(),
            reflector: None,
            model: "mock-model".to_string(),
            persona_id: "main".to_string(),
            applied: crate::config_file::AppliedFacts::default(),
            openai: Arc::new(crate::openai_compat::CompatState {
                api_keys: Vec::new(),
                chat_model: "mock-model".to_string(),
                stt_model: String::new(),
                tts_model: String::new(),
                tts_voice: String::new(),
                audio: Arc::new(crate::openai_compat::NoAudio),
                stt_router: None,
                stream_delay: std::time::Duration::ZERO,
            }),
            team: None,
            team_summary: None,
            // 默认进程内形态（隔离开关为 false 时就是这个）。
            plugin_health: crate::plugin_health::PluginHealthState::in_process(),
            cron_slot: crate::cron::CronSlot::new(),
            // 测试不测知识库，给关闭态。
            kb: crate::kb_state::KbState::Disabled,
            compressor: None,
            compressor_state: std::sync::Arc::new(crate::compress_cron::CompressorState::new()),
        };

        let state = Arc::new(crate::config_api::ReloadableState::new(cfg));
        state.attach_llm(client.clone());

        let mut st = AppState::for_test(Arc::new(deps), Arc::new(Sessions::new(8, IDLE_TTL_MS)));
        st.state = state;
        st.config_path = Some(path.clone());
        (st, path, client)
    }

    /// 改 model → 下一次真实请求带新 model。
    #[tokio::test]
    async fn model_change_reaches_actual_request() {
        let llm = MockLlm::start().await;
        let (state, path, _client) = llm_hot_state(&llm);
        let app = router(state);

        // 第一轮：用初始 model。
        let resp = app
            .clone()
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"hot-1","text":"第一句","user_id":"1","platform":"qq"}"#,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        {
            let bodies = llm.request_bodies();
            assert_eq!(bodies.len(), 1, "应恰好调用一次模型");
            assert!(
                bodies[0].contains("\"model\":\"mock\""),
                "初始请求应带初始 model: {}",
                bodies[0]
            );
        }

        // PATCH llm.model。
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("PATCH")
                    .uri("/v1/config")
                    .header("content-type", "application/json")
                    .body(Body::from(r#"{"llm.model":"brand-new-model"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert!(
            v["applied"]
                .as_array()
                .unwrap()
                .iter()
                .any(|x| x == "llm.model"),
            "llm.model 必须进 applied（有活的客户端时它就是 hot）: {v}"
        );
        assert!(
            !v["needs_restart"]
                .as_array()
                .unwrap()
                .iter()
                .any(|x| x == "llm.model"),
            "有活的客户端时不该要求重启: {v}"
        );

        // 第二轮：请求体里必须是新 model —— 这是「真的生效」的唯一证据。
        let resp = app
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"hot-2","text":"第二句","user_id":"1","platform":"qq"}"#,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);

        let bodies = llm.request_bodies();
        assert_eq!(bodies.len(), 2, "第二轮也要真的发请求");
        assert!(
            bodies[1].contains("\"model\":\"brand-new-model\""),
            "换 model 后真实请求必须带新值: {}",
            bodies[1]
        );
        assert!(
            !bodies[1].contains("\"model\":\"mock\""),
            "旧 model 不该再出现在请求里: {}",
            bodies[1]
        );

        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    /// 改 api_key → 下一次真实请求带新 Authorization。
    #[tokio::test]
    async fn api_key_change_reaches_actual_request() {
        let llm = MockLlm::start().await;
        let (state, path, _client) = llm_hot_state(&llm);
        let app = router(state);

        app.clone()
            .oneshot(post_chat(
                "/v1/chat",
                r#"{"session_id":"k1","text":"一","user_id":"1","platform":"qq"}"#,
            ))
            .await
            .unwrap();
        {
            let bodies = llm.request_bodies();
            assert!(
                !bodies[0].contains("Authorization:"),
                "初始空 key 不该带 Authorization 头: {}",
                bodies[0]
            );
        }

        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("PATCH")
                    .uri("/v1/config")
                    .header("content-type", "application/json")
                    .body(Body::from(r#"{"llm.api_key":"sk-hot-reloaded"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);

        app.oneshot(post_chat(
            "/v1/chat",
            r#"{"session_id":"k2","text":"二","user_id":"1","platform":"qq"}"#,
        ))
        .await
        .unwrap();

        let bodies = llm.request_bodies();
        assert_eq!(bodies.len(), 2);
        assert!(
            bodies[1].contains("Bearer sk-hot-reloaded"),
            "换 key 后请求必须带新 key: {}",
            bodies[1]
        );

        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    /// 多字段一起 PATCH → 只 swap 一次，且第二轮请求同时带新 model 与新 key。
    #[tokio::test]
    async fn multi_field_patch_swaps_once_and_all_take_effect() {
        let llm = MockLlm::start().await;
        let (state, path, client) = llm_hot_state(&llm);
        let app = router(state);
        let before = client.swap_generation();

        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("PATCH")
                    .uri("/v1/config")
                    .header("content-type", "application/json")
                    .body(Body::from(
                        r#"{"llm.model":"combo-model","llm.api_key":"sk-combo"}"#,
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;

        assert_eq!(
            client.swap_generation(),
            before + 1,
            "两个字段必须合并成一次 swap，否则读者会看到中间态"
        );
        assert_eq!(
            v["applied"]
                .as_array()
                .unwrap()
                .iter()
                .filter(|x| x.as_str().unwrap().starts_with("llm."))
                .count(),
            2,
            "两个字段都要逐个进 applied: {v}"
        );

        app.oneshot(post_chat(
            "/v1/chat",
            r#"{"session_id":"c1","text":"组合","user_id":"1","platform":"qq"}"#,
        ))
        .await
        .unwrap();

        let bodies = llm.request_bodies();
        assert_eq!(bodies.len(), 1);
        assert!(
            bodies[0].contains("\"model\":\"combo-model\""),
            "新 model 必须进请求: {}",
            bodies[0]
        );
        assert!(
            bodies[0].contains("Bearer sk-combo"),
            "新 key 必须进请求: {}",
            bodies[0]
        );

        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    /// `GET /v1/health` 报的模型名也必须跟着变。
    ///
    /// `/v1/health` 读的是 `Deps.model`（启动期写死的字符串），而热重载
    /// 改的是 `LlmClient`。这条测试刻意**不**要求 health 跟着变 ——
    /// 它就是把「health 报的是启动值」这件事钉住，避免有人误以为那里
    /// 是实时口径。真正的实时口径是请求体，由上面三条覆盖。
    #[tokio::test]
    async fn health_still_reports_startup_model_after_hot_swap() {
        let llm = MockLlm::start().await;
        let (state, path, _client) = llm_hot_state(&llm);
        let app = router(state);

        let _ = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("PATCH")
                    .uri("/v1/config")
                    .header("content-type", "application/json")
                    .body(Body::from(r#"{"llm.model":"after-swap"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();

        let (status, v) = get_json(app, "/v1/health", None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            v["model"], "mock-model",
            "health 报的是 Deps 里的启动值，不是 LlmClient 的实时值"
        );

        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    // -----------------------------------------------------------------------
    // 插件启停端点（`/v1/plugins`）
    // -----------------------------------------------------------------------

    /// 打一个 PATCH /v1/plugins。
    async fn patch_plugins(
        app: Router,
        body: &str,
        key: Option<&str>,
    ) -> (StatusCode, serde_json::Value) {
        let mut b = Request::builder()
            .method("PATCH")
            .uri("/v1/plugins")
            .header("content-type", "application/json");
        if let Some(k) = key {
            b = b.header("authorization", format!("Bearer {k}"));
        }
        let resp = app
            .oneshot(b.body(Body::from(body.to_string())).unwrap())
            .await
            .unwrap();
        let status = resp.status();
        let v = body_json(resp).await;
        (status, v)
    }

    #[tokio::test]
    async fn plugins_get_lists_configured_and_says_when_effective() {
        let (state, path) = config_state(&[]);
        let app = router(state);
        let (status, v) = get_json(app, "/v1/plugins", None).await;
        assert_eq!(status, StatusCode::OK);
        assert!(v["ok"].as_bool().unwrap());
        assert!(v["plugins"].is_array());
        // 「改动何时生效」必须写清 —— 否则用户改了没反应会以为坏了。
        assert!(
            v["note"].as_str().unwrap_or("").contains("下一个任务"),
            "{}",
            v["note"]
        );
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[tokio::test]
    async fn plugins_patch_changes_epoch() {
        let (state, path) = config_state(&[]);
        let app = router(state);
        let (s0, v0) = get_json(app.clone(), "/v1/plugins", None).await;
        assert_eq!(s0, StatusCode::OK);
        let before = v0["epoch"].as_u64().unwrap();

        let (status, v) = patch_plugins(
            app.clone(),
            r#"{"changes":{"tools-builtin":false}}"#,
            None,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert!(v["ok"].as_bool().unwrap());
        assert_eq!(v["changed"], 1);

        let (_, v1) = get_json(app, "/v1/plugins", None).await;
        let after = v1["epoch"].as_u64().unwrap();
        assert!(after > before, "改过之后 epoch 必须前进");
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[tokio::test]
    async fn plugins_patch_rejects_missing_changes() {
        let (state, path) = config_state(&[]);
        let app = router(state);
        let (status, v) = patch_plugins(app, r#"{"foo":1}"#, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        // 错误信息要说清该长什么样
        assert!(
            v["error"].as_str().unwrap_or("").contains("changes"),
            "{}",
            v["error"]
        );
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[tokio::test]
    async fn plugins_patch_rejects_non_bool() {
        let (state, path) = config_state(&[]);
        let app = router(state);
        let (status, v) = patch_plugins(
            app,
            r#"{"changes":{"tools-builtin":"yes"}}"#,
            None,
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert!(
            v["error"].as_str().unwrap_or("").contains("true 或 false"),
            "{}",
            v["error"]
        );
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[tokio::test]
    async fn plugins_patch_rejects_empty_changes() {
        let (state, path) = config_state(&[]);
        let app = router(state);
        let (status, v) = patch_plugins(app, r#"{"changes":{}}"#, None).await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert!(
            v["error"].as_str().unwrap_or("").contains("为空"),
            "{}",
            v["error"]
        );
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[tokio::test]
    async fn plugins_patch_requires_key_when_configured() {
        // 改插件开关等于改能力边界，与改配置同级，必须鉴权。
        let (state, path) = config_state(&["k-secret"]);
        let app = router(state);
        let (status, _) = patch_plugins(
            app,
            r#"{"changes":{"tools-builtin":false}}"#,
            None,
        )
        .await;
        assert_eq!(status, StatusCode::UNAUTHORIZED);

        let (state2, path2) = config_state(&["k-secret"]);
        let app2 = router(state2);
        let (status2, _) = patch_plugins(
            app2,
            r#"{"changes":{"tools-builtin":false}}"#,
            Some("k-secret"),
        )
        .await;
        assert_eq!(status2, StatusCode::OK, "带对的 key 应放行");
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
        let _ = std::fs::remove_dir_all(path2.parent().unwrap());
    }
}

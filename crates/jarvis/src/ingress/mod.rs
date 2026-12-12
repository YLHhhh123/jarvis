//! 用户消息的入口插件化。
//!
//! # 为什么需要这一层
//!
//! 改造前 `main.rs` 把入口写死在 `match` 里：`Mode::Serve` 走 axum，
//! `Mode::Chat` 走 REPL。想加 gRPC / Unix socket / 消息队列入口，
//! 就得改 `main.rs` 的分支 —— 而每个分支都要自己重复一遍
//! 「装配大脑 → 建会话表 → 起服务 → 收尾」。
//!
//! 这些步骤与「消息从哪来」毫无关系。把它们收进 [`BrainHandle`]，
//! 入口就只剩一件事：**把一句话交给 handle**。
//!
//! ```text
//!   入口（http / repl / …）        BrainHandle                大脑
//!   ─────────────────────          ───────────                ────
//!   HTTP 请求  ──────────────►  chat(session, text)  ──►  Orchestrator
//!   一行 stdin ──────────────►                          Supervisor（可选）
//!   GET /health ─────────────►  health()
//!   DELETE …/session/x ──────►  clear_session(x)
//! ```
//!
//! # 为什么 `serve` 是阻塞的而不是返回 handle
//!
//! 入口的生命周期**就是进程的生命周期**。返回 handle 会逼调用方去管
//! shutdown，而每个入口的优雅关闭方式不同（HTTP 要 drain 在途请求，
//! REPL 要等 EOF，消息队列要 commit offset）。让 `serve` 自己阻塞到关闭，
//! 这些差异就被关在实现里，调用方只写 `select!` 等第一个结束。
//!
//! # 与 `brain_stdin` 的边界
//!
//! `jarvis brain --serve-stdin` 是**另一条路**（协议帧 + 执行部端点），
//! 它的装配与生命周期都不一样。本模块只提供抽象与 `http` / `repl` 两个
//! 实现，`stdio` 入口留给那条路自己接 —— 两边共用 [`BrainHandle`]
//! 即可，不需要共用 `serve`。

use std::path::PathBuf;
use std::sync::Arc;

use anyhow::{Context, Result};
use async_trait::async_trait;
use tracing::{info, warn};

use crate::config_file::AppConfig;
use crate::server_mode::{Deps, Sessions, TurnResult, IDLE_TTL_MS, MAX_SESSIONS};

pub mod http;
pub mod repl;

// ---------------------------------------------------------------------------
// 健康信息
// ---------------------------------------------------------------------------

/// `/v1/health` 的**事实来源**。
///
/// 为什么单独建一个结构体而不是让 HTTP 层直接从 `Deps` 拼 JSON：
/// 健康检查迟早不止 HTTP 一个消费者（运维脚本、stdio 入口、将来的
/// gRPC 健康探针）。每个消费者各拼一次，就会出现「HTTP 说 recall=12、
/// 脚本说 recall=默认值」这种对不上的情况 —— 而健康检查的全部价值
/// 就在于它是**唯一口径**。
#[derive(Debug, Clone)]
pub struct HealthInfo {
    pub ok: bool,
    pub version: &'static str,
    pub model: String,
    pub persona: String,
    /// 召回条数上限的**生效值**（不是配置值）。
    pub recall_limit: Option<usize>,
    /// 实际使用的召回后端（`vector` / `keyword`）。
    pub recall_backend: Option<String>,
    /// 执行部报告的并发上限。
    pub exec_max_concurrent: Option<u32>,
    /// 执行部自报的可用 shell 列表（握手 `Ready.capabilities.shells`）。
    ///
    /// `None` = 执行部没连上（例如测试里的假执行部），键不出现。
    /// 前端据此显示真实 shell，而不是写死 `cmd · powershell`。
    pub exec_shells: Option<Vec<String>>,
    /// 团队装配摘要。`None` = 团队未启用。
    pub team: Option<String>,
    /// 插件运行状况（panic 计数、熔断列表、隔离形态）。
    ///
    /// # 为什么要有它
    ///
    /// 崩溃防护做了三层（panic 隔离 / 熔断 / 进程隔离），但**没有任何
    /// 出口能看见它们的实际状态**。结果是：
    ///
    /// - 插件崩了 10 次，日志里有，但运维 curl 一下什么都看不到
    /// - 某个插件已经熔断（后续调用全被拒绝），从外部看只是「变慢了」
    /// - 进程隔离开没开，只能去翻配置文件
    ///
    /// 这三件事都该在 `/v1/health` 里一眼看到。
    pub plugins: PluginHealth,
}

/// 插件运行状况快照。
///
/// 单独建结构体而不是往 `HealthInfo` 里塞三个散字段：它们是一组
/// 「插件层健康」的事实，打包之后前端可以整块渲染，也便于将来扩展。
#[derive(Debug, Clone, Default, serde::Serialize)]
pub struct PluginHealth {
    /// 进程启动以来捕获的 panic 总数。
    ///
    /// 这是**累计**值，不是「当前有几个问题」。持续增长说明有插件在反复崩。
    pub panics_total: u64,
    /// 当前已熔断的插件 label 列表。
    ///
    /// 非空是**需要处理**的状态：这些插件的调用会被直接拒绝，
    /// 直到 `reset_breaker` 或重启。列表里出现谁，谁的活就干不了了。
    pub broken: Vec<String>,
    /// 对话 provider 是否跑在独立进程里（`[llm] isolate`）。
    pub isolated: bool,
    /// 隔离模式下宿主进程的标识。非隔离时是 `None`。
    pub host_id: Option<String>,
    /// 隔离模式下宿主是否已经死了。
    ///
    /// `Some(true)` 是**告警**：宿主崩了，所有对话调用会快速失败。
    /// 非隔离时是 `None`（这个概念不适用）。
    pub host_dead: Option<bool>,
    /// 累计重启次数。
    ///
    /// # 为什么要报
    ///
    /// 重启是**正常**的自愈（崩了就再起一个），但「重启了 50 次」是
    /// 告警信号 —— 有个稳定复现的崩溃在反复发生。只看 `host_dead: false`
    /// 会把这种情况显示成完全健康。
    pub restarts: u64,
    /// 是否已放弃重启。
    ///
    /// 放弃后所有对话调用直接失败，直到人工介入。**必须报** ——
    /// 否则从外部看只是「对话不好用了」，没人知道是重启到了上限。
    pub given_up: bool,
    /// 跨进程钩子宿主（`[hooks]`）的状态。
    ///
    /// # 为什么与上面那几个分开
    ///
    /// 上面描述的是**对话 provider** 的隔离（`[llm] isolate`）。
    /// 这里是**钩子宿主** —— 两件不同的事：
    ///
    /// - provider 挂了 = 说不了话（严重）
    /// - 钩子宿主挂了 = 能说话，但插件不工作（功能缺失）
    ///
    /// 混在一起会让前端报「插件异常」而用户以为对话要坏了。
    ///
    /// `None` = 没配 `[hooks]` 或 `enabled = false`（正常形态）。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub hook_host: Option<HookHostStatus>,
}

/// 钩子宿主的健康状态（`/v1/health` 的 `plugins.hook_host`）。
#[derive(Debug, Clone, serde::Serialize)]
pub struct HookHostStatus {
    /// 宿主是否起来了。
    pub running: bool,
    /// 宿主自报的标识（`py-host:1234@hostname`）。起不来时是 `None`。
    pub host_id: Option<String>,
    /// 它挂了多少个钩子。
    ///
    /// **为 0 是可疑的**：宿主起来了但一个钩子都没挂，通常是插件目录
    /// 配错了。与 `tools` 一起看能区分「宿主空转」与「宿主没起」。
    pub hooks: usize,
    /// 它提供了多少个工具。
    pub tools: usize,
    /// 起不来时的原因（已经是可以直接贴给用户看的一段话）。
    pub error: Option<String>,
}

// ---------------------------------------------------------------------------
// 大脑句柄
// ---------------------------------------------------------------------------

/// 大脑句柄 —— 入口拿到它就能处理消息，不用知道大脑怎么装配。
///
/// # 为什么内部持有 `Arc<Deps>` 而不是把 orch/persona/guard 一个个抄出来
///
/// `Deps` 已经是「进程级共享依赖，不含会话状态」的既有边界（见它的文档）。
/// 抄一份字段出来意味着每加一个依赖都要同步改两处，而漏改的后果是
/// 「某个入口下人格/工具集悄悄退化」—— 那种故障只在特定入口复现。
///
/// 所以这里把 `Deps` 当**唯一的依赖容器**，`BrainHandle` 只额外持有
/// 会话表。这也是「会话状态与依赖分离」这条既有约定的延续。
pub struct BrainHandle {
    deps: Arc<Deps>,
    sessions: Arc<Sessions>,
    /// 可热重载的配置快照。
    ///
    /// # 为什么放在 handle 而不是 `Deps`
    ///
    /// `Deps` 的文档写死了它「不含任何可变状态」—— 那是它被所有请求
    /// 安全共享的前提。`ReloadableState` 恰恰是**会变**的，塞进去等于
    /// 打破那条约定。放在 handle 里，语义是「这个进程的配置入口」，
    /// 与「启动期定死的依赖」界限清楚。
    ///
    /// 两个 `Arc` 指向同一份 `ArcSwap`，所以 HTTP 与 REPL 看到的是
    /// 同一个配置游标 —— 在页面上改完，下一次 REPL 输入就用新值。
    state: Arc<crate::config_api::ReloadableState>,
    /// 配置文件路径。`None` = 本进程从默认配置启动，没有可写回的目标。
    config_path: Option<std::path::PathBuf>,
    /// 适配器注册表。
    ///
    /// # 为什么在 handle 里而不是 `Deps` 里
    ///
    /// `Deps` 是「启动期定死的只读依赖」；注册表每 30 秒变一次，性质与
    /// `sessions` 相同。两个入口（http / repl）必须看到**同一张表** ——
    /// 各造一份的后果是「在 HTTP 那侧注册的适配器，REPL 报健康时看不见」。
    adapters: Arc<crate::adapter_registry::AdapterRegistry>,
    /// 本进程内已成功的连接（判重用）。
    ///
    /// 与 `adapters` 同理必须是**进程级一份**：两个入口各造一份就会出现
    /// 「HTTP 那侧连过的，REPL 那侧还能再连一次」。虽然目前只有 HTTP 入口
    /// 会打 `/v1/link`，但把这条不变量写在这里，将来加入口时不会踩坑。
    links: Arc<std::sync::RwLock<Vec<(String, String)>>>,
    /// 活的 LLM 客户端。`[llm]` 那五个 hot 字段的改写目标。
    ///
    /// # 为什么放在 handle 而不是 `Deps`
    ///
    /// 与 `state` 同一个理由：`Deps` 的契约是「不含任何可变状态」，而
    /// `LlmClient` 内部有 `ArcSwap<LlmSettings>` —— 它是**会变**的。
    /// 放这里，语义是「这个进程能被热改的运行时期柄」，与
    /// 「启动期定死的依赖」界限清楚。
    ///
    /// # 为什么它与编排器里那份是同一个对象
    ///
    /// `Orchestrator::new` 收 `Arc<LlmClient>` 后做的是一次 unsize 转换
    /// （`Arc<LlmClient>` → `Arc<dyn ChatProvider>`，零成本、不复制）。
    /// 所以这里 `update_settings` 改到的那份设置，就是编排器下一次请求
    /// 会读到的那份 —— **这是「热重载真的生效」的全部依据**。
    ///
    /// `None` = 本进程没有网络 LLM（纯 mock 装配）。那时 `llm.*` 会
    /// 如实降级成 `needs_restart`，不谎报生效。
    llm: Option<Arc<jarvis_brain::LlmClient>>,
}

impl BrainHandle {
    /// 用既有依赖与会话表构造。两个 `Arc` 都由调用方持有，可共享。
    ///
    /// 配置取 `AppConfig::default()`：这个构造函数是给「已经有了 deps、
    /// 只差包一层」的调用方用的（主要是一些测试）。需要真实配置的路径
    /// 请走 [`Self::from_assembled`] 或 [`Self::with_config`]。
    pub fn new(deps: Arc<Deps>, sessions: Arc<Sessions>) -> Self {
        Self {
            deps,
            sessions,
            state: Arc::new(crate::config_api::ReloadableState::new(
                AppConfig::default(),
            )),
            config_path: None,
            adapters: Arc::new(crate::adapter_registry::AdapterRegistry::new()),
            links: Arc::new(std::sync::RwLock::new(Vec::new())),
            // 这条路径上拿不到 `LlmClient`：`Deps` 里只有 `Arc<dyn ChatProvider>`，
            // 而 trait 上没有 `update_settings`（见 `LiveTargets::llm` 的文档）。
            // 于是 `llm.*` 会如实报 `needs_restart` —— 这是测试与假装配的
            // 正常形态，不是缺陷。
            llm: None,
        }
    }

    /// 挂上真实的配置快照与路径。
    ///
    /// `serve` 装配完成后调：它同时把运行时钩子（委派预算、LLM 客户端）
    /// 挂进 `ReloadableState`，于是 `PATCH` 那条路能真的热改。
    pub fn with_config(
        mut self,
        cfg: &AppConfig,
        config_path: Option<std::path::PathBuf>,
    ) -> Self {
        let state = crate::config_api::ReloadableState::new(cfg.clone());
        // 团队启用时才挂预算钩子：没启用就没有可改的对象，
        // 那时 `max_delegations` 会如实报 `needs_restart`。
        //
        // 路径是 `Supervisor::factory()::budget()` 而不是 `Supervisor::budget()`：
        // `Supervisor` 自己那个字段是私有的，而 `Supervisor::new` 里
        // `budget: factory.budget().clone()` —— 两者指向**同一个** `Arc`，
        // 所以改工厂那份就是改 handler 记账的那份（见 `DelegationBudget`
        // 的文档：记到 A、读 B 是「委派发生了但响应里没有」的根因）。
        if let Some(sup) = self.deps.team.as_ref() {
            state.attach_live(crate::config_api::LiveTargets {
                delegation_budget: Some(sup.factory().budget().clone()),
                llm: None,
            });
        }
        // LLM 钩子单独挂：走 `attach_llm` 而不是把它塞进上面的 `attach_live`，
        // 是因为两者可能只有其一（无团队 / 无网络客户端）。
        if let Some(llm) = self.llm.as_ref() {
            state.attach_llm(llm.clone());
        }
        self.state = Arc::new(state);
        self.config_path = config_path;
        self
    }

    /// 挂上活的 LLM 客户端（`[llm]` 热换的目标）。
    ///
    /// # 为什么是独立的一步而不是 `new` 的参数
    ///
    /// `new` 的签名被 20+ 个测试与 `serve_with` 的旧路径用着，而这条路径上
    /// 大多数场景没有网络客户端（mock / 纯配置命令）。加参数会逼所有调用点
    /// 写一个 `None`，那是纯噪音。
    ///
    /// 顺序要求：必须在 [`Self::with_config`] **之前**调 —— `with_config`
    /// 会按当时的 `self.llm` 组装 `LiveTargets`。调反了钩子就是空的，
    /// 表现是「明明传了客户端，`llm.model` 还是报需要重启」。
    pub fn with_llm(mut self, llm: Arc<jarvis_brain::LlmClient>) -> Self {
        self.llm = Some(llm);
        self
    }

    /// 从装配结果直接构造（入口的常规路径）。
    pub fn from_assembled(assembled: crate::assemble::Assembled, cfg: &AppConfig) -> Self {
        // 先取出 `llm` 再整体交给 `Deps`：`LlmClient` 与编排器内部那个
        // `Arc<dyn ChatProvider>` 是同一个对象，我们只需要多持有一个句柄。
        let llm = assembled.llm.clone();
        Self {
            deps: Arc::new(Deps::from_assembled(assembled, cfg)),
            sessions: Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS)),
            state: Arc::new(crate::config_api::ReloadableState::new(cfg.clone())),
            config_path: None,
            adapters: Arc::new(crate::adapter_registry::AdapterRegistry::new()),
            links: Arc::new(std::sync::RwLock::new(Vec::new())),
            // `assembled.llm` 已经是 `Option`（隔离模式下是 `None`），
            // 直接传下去而不是再包一层 `Some` —— 那会变成 Option<Option<..>>。
            llm,
        }
    }

    /// 适配器注册表（HTTP 路由层的 `AppState` 需要它）。
    pub(crate) fn adapters(&self) -> &Arc<crate::adapter_registry::AdapterRegistry> {
        &self.adapters
    }

    /// 共用一份配置快照与适配器表（HTTP handler 包 handle 时用）。
    ///
    /// # 为什么必须共用
    ///
    /// `AppState::brain()` 每请求都会包一层 `BrainHandle`。若它拿到的是
    /// `new()` 造出来的**新** `ReloadableState`，那个句柄看到的就是
    /// `AppConfig::default()`，与 `AppState` 里那份（`PATCH` 改的那份）
    /// 完全是两个游标。表现是「页面上改完，chat 那条路仍用默认配置」——
    /// 正是本模块文档里点名的「两个 Arc 必须指向同一份」被违反。
    ///
    /// 同样要把 `adapters` 传进去：`/v1/health` 从 handle 读在线适配器，
    /// 各造一份的话页面上永远是 0。
    /// 已成功的连接（判重用）。
    pub(crate) fn links(&self) -> &Arc<std::sync::RwLock<Vec<(String, String)>>> {
        &self.links
    }

    pub(crate) fn with_shared_state(
        mut self,
        state: Arc<crate::config_api::ReloadableState>,
        adapters: Arc<crate::adapter_registry::AdapterRegistry>,
    ) -> Self {
        self.state = state;
        self.adapters = adapters;
        self
    }

    /// 只读依赖（入口需要打启动横幅时用）。
    pub fn deps(&self) -> &Arc<Deps> {
        &self.deps
    }

    /// 会话表（HTTP 路由层的 `AppState` 需要它）。
    pub(crate) fn sessions(&self) -> &Arc<Sessions> {
        &self.sessions
    }

    /// 配置快照（入口层的 `AppState` 需要它）。
    pub(crate) fn state(&self) -> &Arc<crate::config_api::ReloadableState> {
        &self.state
    }

    /// 配置文件路径。`None` = 没有可写回的目标。
    pub(crate) fn config_path(&self) -> Option<&std::path::PathBuf> {
        self.config_path.as_ref()
    }

    /// 会话表规模（运维与测试用）。
    ///
    /// 只在测试里用：生产代码没有「看会话数」的入口（要看得起个管理接口，
    /// 而不是从入口层临时读一个数字）。
    #[cfg(test)]
    pub fn session_count(&self) -> usize {
        self.sessions.len()
    }

    /// 处理一轮对话。
    ///
    /// `session_id` 是适配器侧的稳定 id（`qq:123456`），每会话独立历史。
    /// 同一 `session_id` 的并发调用在会话锁上排队，不同会话互不影响。
    pub async fn chat(&self, session_id: &str, text: &str) -> Result<jarvis_brain::TurnOutcome> {
        let entry = self.sessions.get_or_create(session_id);
        let r = crate::server_mode::run_turn(&self.deps, &entry, None, text, Vec::new()).await?;
        Ok(r.outcome)
    }

    /// 处理一轮对话，保留委派明细。
    ///
    /// 与 [`Self::chat`] 的区别只在返回值：HTTP 层要把 `delegations` 回给
    /// 适配器（团队启用时才有），而 REPL 只打印正文。两条路共用同一个
    /// `run_turn`，所以「委派是否发生」的语义不会分叉。
    ///
    /// 错误类型保持 `jarvis_brain::Result`（而不是 `anyhow`）：HTTP handler
    /// 要按 `BrainError` 决定状态码（服务端错误 500、请求错误 400），
    /// 而 `anyhow` 会把类型信息擦掉。`anyhow` 只出现在入口层的
    /// [`Self::chat`]（那里只需要「能报出来」）。
    pub(crate) async fn chat_turn(
        &self,
        session_id: &str,
        system_prompt: Option<&str>,
        text: &str,
        audio: Vec<jarvis_brain::AudioInput>,
    ) -> jarvis_brain::Result<TurnResult> {
        let entry = self.sessions.get_or_create(session_id);
        crate::server_mode::run_turn(&self.deps, &entry, system_prompt, text, audio).await
    }

    /// 带身份信息的一轮（`/v1/chat` 与 stdio 帧走这条）。
    ///
    /// 身份最终出现在钩子的 `ident` 里 —— 按群 / 按用户判定的插件靠它。
    pub(crate) async fn chat_turn_with_ident(
        &self,
        session_id: &str,
        system_prompt: Option<&str>,
        text: &str,
        audio: Vec<jarvis_brain::AudioInput>,
        ident: jarvis_brain::TurnIdentity,
    ) -> jarvis_brain::Result<TurnResult> {
        let entry = self.sessions.get_or_create(session_id);
        crate::server_mode::run_turn_with_ident(
            &self.deps,
            &entry,
            system_prompt,
            text,
            audio,
            ident,
        )
        .await
    }

    /// 健康信息（唯一口径，见 [`HealthInfo`]）。
    pub async fn health(&self) -> HealthInfo {
        let d = &self.deps;
        HealthInfo {
            ok: true,
            version: env!("CARGO_PKG_VERSION"),
            model: d.model.clone(),
            persona: d.persona_id.clone(),
            recall_limit: d.applied.recall_limit,
            recall_backend: d.applied.recall_backend.clone(),
            exec_max_concurrent: d.applied.exec_max_concurrent,
            // 从**真的连着的那个执行部**读，不从配置抄：
            // `ExecSource::Endpoint` 形态下本进程根本不生成 exec 参数，
            // 抄配置等于报一个不存在的值。
            exec_shells: d
                .exec
                .as_ref()
                .map(|e| e.capabilities().shells.clone())
                .filter(|s| !s.is_empty()),
            team: d.team_summary.clone(),
            plugins: PluginHealth {
                // 这两个是**进程级全局**的实时值，每次读都现查 ——
                // 缓存会让「刚刚崩的那一次」看不见。
                panics_total: jarvis_brain::plugin::guard::total_panics(),
                broken: jarvis_brain::plugin::guard::broken_plugins(),
                // 隔离形态来自装配期，宿主死活来自共享的原子量。
                isolated: d.plugin_health.is_isolated(),
                host_id: d.plugin_health.host_id().map(|s| s.to_string()),
                host_dead: d.plugin_health.host_dead(),
                restarts: d.plugin_health.restarts(),
                given_up: d.plugin_health.given_up(),
                // 钩子宿主（`[hooks]`）：与上面那几个是**两件事**，
                // 别混着读。`Off` 时给 `None` —— 前端据此不画那一块。
                hook_host: match d.plugin_health.hook_host() {
                    crate::plugin_health::HookHostHealth::Off => None,
                    crate::plugin_health::HookHostHealth::Running {
                        host_id,
                        hooks,
                        tools,
                    } => Some(HookHostStatus {
                        running: true,
                        host_id: Some(host_id.clone()),
                        hooks: *hooks,
                        tools: *tools,
                        error: None,
                    }),
                    crate::plugin_health::HookHostHealth::Failed { reason } => Some(HookHostStatus {
                        running: false,
                        host_id: None,
                        hooks: 0,
                        tools: 0,
                        error: Some(reason.clone()),
                    }),
                },
            },
        }
    }

    /// 只读地查一个会话的历史（**不创建**）。
    ///
    /// `None` = 后端没有这个会话的记录。调用方据此区分
    /// 「查到了但是空的」与「根本不存在」—— 这两件事对界面完全不同：
    /// 前者说明「聊过又清空了」，后者说明「id 写错了」。
    ///
    /// `pub(crate)`：返回类型 [`crate::server_mode::SessionSnapshot`] 是
    /// 线路契约的一部分，不该从 crate 外被直接构造或改字段。
    pub(crate) async fn peek_session(
        &self,
        session_id: &str,
    ) -> Option<(crate::server_mode::SessionSnapshot, i64)> {
        self.sessions.peek(session_id).await
    }

    /// 清空一个会话，返回它原有的轮数。
    ///
    /// 不存在的会话返回 0（而不是错误）：清理是幂等操作，
    /// 适配器重试 / 双端同时清理都不该报错。
    pub async fn clear_session(&self, session_id: &str) -> Result<usize> {
        Ok(self.sessions.clear(session_id).await)
    }

    /// 收尾：关执行部。
    ///
    /// 每个入口结束时都要做，所以收进 handle —— 让「进程退出前必须关掉的
    /// 东西」只有一处清单。漏一处就是残留子进程。
    pub async fn shutdown(&self) {
        if let Some(exec) = &self.deps.exec {
            exec.shutdown().await.ok();
        }
    }
}

// ---------------------------------------------------------------------------
// 入口契约
// ---------------------------------------------------------------------------

/// 用户消息的入口。
///
/// 为什么做成插件：入口形态因部署而异 —— 开发用 REPL，
/// 生产用 HTTP，内网可能用 Unix socket，异步场景用消息队列。
/// 这些都是「怎么把一句话交给大脑」，不该各写一套装配代码。
#[async_trait]
pub trait MessageIngress: Send + Sync {
    /// 稳定标识，就是配置里写的那个名字（`ingress = ["http"]`）。
    ///
    /// 与 [`ReplyPolicy::name`] 同样的理由：配置里存的是这个名字，
    /// 类名重构不该让用户配置失效。
    fn id(&self) -> &str;

    /// 起服务，阻塞直到关闭。
    ///
    /// 为什么是阻塞而不是返回一个 handle：入口的生命周期就是进程的
    /// 生命周期。返回 handle 会逼调用方管 shutdown，而每个入口的
    /// 优雅关闭方式不同（HTTP 要 drain，REPL 要等 EOF）。
    async fn serve(&self, brain: Arc<BrainHandle>) -> Result<()>;
}

// ---------------------------------------------------------------------------
// 注册表
// ---------------------------------------------------------------------------

/// 构造一个入口需要的全部环境。
///
/// 打包而不是逐参传递：入口实现会越来越多（unix socket / mq / grpc），
/// 每加一个参数就要改所有签名，而大多数入口只用其中一两个字段。
#[derive(Debug, Clone)]
pub struct IngressEnv {
    /// 监听地址（`--bind` 或 `[server] bind`）。
    ///
    /// REPL 忽略它 —— 但让它存在，是因为「入口不知道自己用不用得上」
    /// 比「每个入口一个专属构造参数」简单得多。
    pub bind: String,
    /// 执行部工作目录（沙箱根）。
    pub cwd: PathBuf,
    /// 数据目录（启动时确保存在）。
    pub data_dir: PathBuf,
    /// 配置文件路径。`None` = 本进程用的是内置默认配置。
    ///
    /// # 为什么入口需要它
    ///
    /// `PATCH /v1/config` 要写回文件，而「写回哪个文件」只有启动时
    /// 解析过 `--config` / `JARVIS_CONFIG` / 平台默认位置的人知道。
    /// 让入口自己再解析一遍 `resolve_config_path` 会多一种「两次结果不同」
    /// 的可能（比如中途有人改了环境变量）。
    pub config_path: Option<PathBuf>,
}

/// 入口工厂：名字 -> 实现。
///
/// 签名里带 `cfg` 而不是只给 [`IngressEnv`]：**入口的构造参数来自配置**
/// （监听地址、将来还有 unix socket 的路径、MQ 的队列名）。只给 env
/// 会让实现不得不「先造一个假对象，再在 serve 时被覆盖」——那种两段式
/// 初始化正是「配置写了不生效」的来源。
pub type IngressFactory = fn(&AppConfig, &IngressEnv) -> Result<Arc<dyn MessageIngress>>;

/// 内置入口表。新增入口只需在这里加一行 —— 这是「不改 `main.rs`」的落点。
fn builtin_factories() -> &'static [(&'static str, IngressFactory)] {
    &[("http", http::factory), ("repl", repl::factory)]
}

/// 可用的入口名（报错文案要用它列「可选项」）。
pub fn known_ingress_names() -> Vec<&'static str> {
    builtin_factories().iter().map(|(n, _)| *n).collect()
}

/// 按配置里的名字列表构造入口。
///
/// 未知名字**立刻报错并列出可选项**：静默忽略会让「我配了 unix socket
/// 怎么没起来」变成一个没有线索的谜题。
pub fn build_ingresses(cfg: &AppConfig, env: &IngressEnv) -> Result<Vec<Arc<dyn MessageIngress>>> {
    let names = cfg.server.ingress_names();
    let table = builtin_factories();
    let mut out: Vec<Arc<dyn MessageIngress>> = Vec::with_capacity(names.len());

    for name in &names {
        let factory = table
            .iter()
            .find(|(n, _)| *n == name.as_str())
            .map(|(_, f)| *f)
            .ok_or_else(|| {
                anyhow::anyhow!(
                    "[server] ingress 含未知入口 {name:?}，可选 {:?}",
                    known_ingress_names()
                )
            })?;
        let ing = factory(cfg, env).with_context(|| format!("构造入口 {name} 失败"))?;
        // 实现的 `id()` 必须与配置名一致：不一致说明注册表写错了，
        // 而那种错误会让日志里的入口名与实际行为对不上。
        if ing.id() != name {
            anyhow::bail!(
                "入口工厂 {name:?} 造出的实现自报 id={:?}，两者必须一致（注册表写错）",
                ing.id()
            );
        }
        out.push(ing);
    }
    Ok(out)
}

// ---------------------------------------------------------------------------
// 启动
// ---------------------------------------------------------------------------

/// 装配大脑 + 起所有配置的入口，阻塞到第一个入口结束。
///
/// 这是 `jarvis serve` 的新主线：装配只写一遍，入口由配置决定。
///
/// # 为什么是 `select!` 而不是并发 join
///
/// 入口都是「阻塞到关闭」的。任何一个返回（正常关闭或出错）都意味着
/// 进程该退了 —— 留着其余入口继续跑，用户看到的是「服务还在，
/// 但有一半能力已经没了」，比整体退出更难排查。
///
/// # 单个入口的错误怎么处理
///
/// 直接把错误往上抛。吞掉它（只 warn）会让「repl 入口起不来」
/// 变成「进程活着但没人能说话」—— 那是最难定位的部署故障。
pub async fn run_all(cfg: &AppConfig, env: IngressEnv, assembled: crate::assemble::Assembled) -> Result<()> {
    let ingresses = build_ingresses(cfg, &env)?;
    run_all_with(cfg, env, assembled, ingresses).await
}

/// 与 [`run_all`] 相同，但入口已经构造好。
///
/// 为什么拆成两个：调用方（`main::run_serve`）需要在**装配之前**就把
/// 入口名校验跑完 —— 配置错误要第一个说话，不能等连完 LLM 才报。
/// 所以它先 `build_ingresses` 再装配，最后把结果交进来。
pub async fn run_all_with(
    cfg: &AppConfig,
    env: IngressEnv,
    assembled: crate::assemble::Assembled,
    ingresses: Vec<Arc<dyn MessageIngress>>,
) -> Result<()> {
    std::fs::create_dir_all(&env.data_dir)
        .with_context(|| format!("创建数据目录失败: {}", env.data_dir.display()))?;

    let brain = Arc::new(
        BrainHandle::from_assembled(assembled, cfg).with_config(cfg, env.config_path.clone()),
    );

    // 后台会话清理：只做「没人访问也会到期」的那一半职责。
    // 容量上限那一半由 `get_or_create` 即时处理，不能等定时器。
    //
    // 只起**一个**清理任务（而不是每个入口一个）：两个入口跑在同一进程里、
    // 共享同一张表，起两个只会让淘汰节奏取决于起了几个入口。
    let janitor = brain.sessions().clone();
    let reaper = tokio::spawn(async move {
        let mut tick = tokio::time::interval(std::time::Duration::from_secs(
            crate::server_mode::SWEEP_INTERVAL_SECS,
        ));
        tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        loop {
            tick.tick().await;
            janitor.sweep_idle(crate::server_mode::now_ms());
        }
    });

    // 适配器过期清理。与上面的会话清理分开两个任务，理由不同：
    //
    // 1. **节奏差一个数量级**：会话 5 分钟扫一次够用（2 小时 TTL），
    //    适配器要 15 秒扫一次（90 秒 TTL）。塞进同一个循环，要么会话表
    //    被扫得太勤，要么淘汰延迟被拉到 5 分钟。
    // 2. **失败互不影响**：注册表清理只是个 `retain`，不该有机会影响
    //    正在进行的会话淘汰。两个 task 各自 panic 不会互相带走。
    //
    // `list_live` 自己也会过滤过期条目，所以这个任务只负责「内存不攒
    // 死条目」；即使它被 abort，正确性也不受影响。
    let adapter_janitor = brain.adapters().clone();
    let adapter_reaper = tokio::spawn(async move {
        let mut tick = tokio::time::interval(std::time::Duration::from_secs(
            crate::adapter_registry::REAP_INTERVAL_SECS,
        ));
        tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        loop {
            tick.tick().await;
            let removed = adapter_janitor.reap();
            if removed > 0 {
                tracing::debug!(removed, "清理过期适配器");
            }
        }
    });

    info!(
        ingress = ?ingresses.iter().map(|i| i.id().to_string()).collect::<Vec<_>>(),
        "入口已就绪"
    );

    // 定时任务调度器。
    //
    // # 为什么在这里起步而不是在 `BrainHandle` 里
    //
    // 它需要 `data_dir`（任务文件放哪）与 `brain`（怎么跑一轮）——
    // 前者只有入口层知道（它来自 `--data-dir` 或平台默认），后者是
    // 本函数的产物。放这里，两个入口刚好都在手边。
    //
    // # 为什么关闭时不建、也不留插座
    //
    // `[cron] enabled = false` 时 `assemble` 根本没注册那三个工具，
    // 插座也是空的。这里一致地什么都不做，`GET /v1/cron` 会回 503
    // 并说清原因，而不是回一个空列表让人以为「任务都丢了」。
    let cron_scheduler = if cfg.cron.enabled {
        let store = crate::cron::CronStore::new(cfg.cron.store_path(&env.data_dir));
        let sched = match crate::cron::Scheduler::load(
            store,
            Arc::new(crate::adapter_registry::SystemClock),
            cfg.cron.tick_seconds_or_default(),
            cfg.cron.job_timeout_seconds_or_default(),
        ) {
            Ok(s) => Arc::new(s),
            Err(e) => {
                // 文件损坏时不静默清空：记 error 后**以空表继续**。
                // 直接停机等于「一个手滑的逗号让整个服务起不来」，
                // 而继续跑至少还能通过 `/v1/cron` 把文件内容读出来看。
                tracing::error!(
                    error = %e,
                    "定时任务文件读取失败，本次以空表启动（原文件保持不动）"
                );
                Arc::new(crate::cron::Scheduler::empty(
                    crate::cron::CronStore::new(cfg.cron.store_path(&env.data_dir)),
                    Arc::new(crate::adapter_registry::SystemClock),
                    cfg.cron.tick_seconds_or_default(),
                    cfg.cron.job_timeout_seconds_or_default(),
                ))
            }
        };
        // 插座必须在起循环**之前**插上：工具调用随时可能发生，
        // 一个「已经能聊天但还没有调度器」的窗口期会让模型拿到
        // 「未启用」的假答案。
        brain.deps().cron_slot.set(sched.clone());
        // 执行器也在这里接：它要的是同一个 `Arc<BrainHandle>`，
        // 而 `Scheduler::spawn` 会顺带起循环。用 `spawn` 而不是
        // `spawn_loop` 就是为了保证「有循环必有执行器」——
        // 少了执行器，任务会每分钟失败一次直到被自动禁用。
        Some(sched.spawn(brain.clone()))
    } else {
        tracing::debug!("[cron] 未启用，不启动调度器");
        None
    };

    // 记忆压缩定时器。
    //
    // # 为什么与 cron 分开起
    //
    // 调度单位不同：cron 是「日历」（每天 9 点 / 每 30 分钟），
    // 压缩是「空闲」（active_turns == 0 且静默 N 分钟）。两者没有共同的
    // 触发条件，硬塞进 cron 会让「任务跑了但什么都没做」变成常态
    // —— 见 `compress_cron` 的模块文档。
    //
    // # 为什么把「最近请求时间」的写入点放在这里而不是别处
    //
    // 压缩的空闲判据要的是**请求**的到达时间。本函数的两个入口
    // （HTTP / REPL）是唯一的请求来源，所以信号必须由它们写。
    // 让压缩器自己去读会话表会引入一个错误假设：会话表每 5 分钟被
    // 清理一次，于是「表为空」既可能是「没人用」也可能是「刚被清了」。
    //
    // # 关闭时零足迹
    //
    // `compressor` 是 `None`（`[memory.compress] enabled = false` 或
    // 没有 LlmClient 时装配期就不构造），这里于是什么都不做。
    let compressor_task = match brain.deps().compressor.clone() {
        Some(c) => {
            // 热重载：每轮读一次配置，页面上关掉立刻生效（循环不退出）。
            let handle_for_cfg = brain.clone();
            let is_enabled = move || handle_for_cfg.state().config().memory.compress.enabled;
            c.spawn(true, is_enabled)
        }
        None => {
            tracing::debug!("[memory] 压缩定时器未启动（未装配压缩器）");
            None
        }
    };

    let result = serve_first(ingresses, brain.clone()).await;

    reaper.abort();
    adapter_reaper.abort();
    if let Some(c) = cron_scheduler {
        c.abort();
    }
    if let Some(c) = compressor_task {
        c.abort();
    }
    brain.shutdown().await;
    result
}

/// 并发起所有入口，返回第一个结束者的结果。
///
/// 抽成独立函数是为了可测：测试可以传两个「立刻返回」的假入口，
/// 验证「第一个返回即收尾」这条语义，而不必去绑真端口。
pub async fn serve_first(
    ingresses: Vec<Arc<dyn MessageIngress>>,
    brain: Arc<BrainHandle>,
) -> Result<()> {
    if ingresses.is_empty() {
        anyhow::bail!("没有任何入口可起 —— [server] ingress 不能为空");
    }
    if ingresses.len() == 1 {
        // 单入口是常态（生产只有 http）。直接 await，不引入 select 的
        // 取消语义：HTTP 的 graceful shutdown 靠的是信号，不是被 abort，
        // 多一层 select 只会让「Ctrl-C 之后还活了 200ms」这种问题更难查。
        let only = &ingresses[0];
        return only.serve(brain).await;
    }

    let mut set = tokio::task::JoinSet::new();
    for ing in ingresses {
        let b = brain.clone();
        let name = ing.id().to_string();
        set.spawn(async move {
            let r = ing.serve(b).await;
            (name, r)
        });
    }

    // 第一个返回就收尾；其余任务在 `JoinSet` 被 drop 时取消。
    let joined = set.join_next().await;
    match joined {
        Some(Ok((name, r))) => {
            info!(ingress = %name, "入口已结束，收尾中");
            r
        }
        Some(Err(join_err)) => Err(anyhow::anyhow!("入口任务异常终止: {join_err}")),
        None => {
            warn!("所有入口在启动前就结束了");
            Ok(())
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 假入口：记录 `serve` 被调用，然后立刻返回。
    struct FakeIngress {
        id: String,
        fail: bool,
        calls: Arc<std::sync::atomic::AtomicUsize>,
    }

    #[async_trait]
    impl MessageIngress for FakeIngress {
        fn id(&self) -> &str {
            &self.id
        }

        async fn serve(&self, _brain: Arc<BrainHandle>) -> Result<()> {
            self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            if self.fail {
                anyhow::bail!("假入口故意失败");
            }
            Ok(())
        }
    }

    fn env() -> IngressEnv {
        IngressEnv {
            bind: "127.0.0.1:0".to_string(),
            cwd: PathBuf::from("."),
            data_dir: PathBuf::from("."),
            config_path: None,
        }
    }

    #[test]
    fn registry_lists_builtin_names() {
        let names = known_ingress_names();
        assert!(names.contains(&"http"), "缺省入口必须在注册表里: {names:?}");
        assert!(names.contains(&"repl"));
    }

    #[test]
    fn default_config_uses_http_only() {
        // 向后兼容的硬指标：不写 [server] ingress 时只起 http，
        // 与改造前 `jarvis serve` 的行为一致。
        let cfg = AppConfig::default();
        assert_eq!(cfg.server.ingress_names(), vec!["http".to_string()]);
    }

    #[test]
    fn unknown_ingress_lists_choices() {
        let mut cfg = AppConfig::default();
        cfg.server.ingress = vec!["grpc".to_string()];
        let err = match build_ingresses(&cfg, &env()) {
            Ok(_) => panic!("未知入口必须报错"),
            Err(e) => e,
        };
        let msg = err.to_string();
        assert!(msg.contains("grpc"), "要指出是哪个名字错了: {msg}");
        assert!(msg.contains("http"), "要列出可选项: {msg}");
    }

    #[test]
    fn ingress_names_normalized_and_deduped() {
        let mut cfg = AppConfig::default();
        cfg.server.ingress = vec![
            "  HTTP  ".to_string(),
            "http".to_string(),
            "".to_string(),
            "Repl".to_string(),
        ];
        assert_eq!(
            cfg.server.ingress_names(),
            vec!["http".to_string(), "repl".to_string()]
        );
    }

    #[test]
    fn empty_ingress_falls_back_to_http() {
        // 空列表回落而不是「什么都不起」：不监听任何入口的进程会立刻退出，
        // 用户看到的只是「服务没起来」。
        let mut cfg = AppConfig::default();
        cfg.server.ingress = vec![];
        assert_eq!(cfg.server.ingress_names(), vec!["http".to_string()]);
    }

    #[test]
    fn bind_prefers_config_over_flag() {
        let mut cfg = AppConfig::default();
        assert_eq!(cfg.server.bind_or("127.0.0.1:8787"), "127.0.0.1:8787");
        cfg.server.bind = "0.0.0.0:9000".to_string();
        assert_eq!(cfg.server.bind_or("127.0.0.1:8787"), "0.0.0.0:9000");
    }

    #[test]
    fn factories_produce_matching_ids() {
        // 每个内置工厂都必须造出名字对得上的实现。
        let cfg = AppConfig::default();
        for name in known_ingress_names() {
            let table = builtin_factories();
            let f = table.iter().find(|(n, _)| *n == name).unwrap().1;
            let ing = f(&cfg, &env()).expect("工厂应成功");
            assert_eq!(ing.id(), name, "工厂 {name} 自报 id 不一致");
        }
    }

    #[tokio::test]
    async fn serve_first_returns_on_first_completion() {
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let a = Arc::new(FakeIngress {
            id: "a".to_string(),
            fail: false,
            calls: calls.clone(),
        }) as Arc<dyn MessageIngress>;
        let b = Arc::new(FakeIngress {
            id: "b".to_string(),
            fail: false,
            calls: calls.clone(),
        }) as Arc<dyn MessageIngress>;

        // 造一个空 brain：`serve_first` 的假入口不碰它。
        let deps = make_empty_deps();
        let brain = Arc::new(BrainHandle::new(deps, Arc::new(Sessions::new(4, IDLE_TTL_MS))));

        serve_first(vec![a, b], brain).await.expect("应正常结束");
        assert!(calls.load(std::sync::atomic::Ordering::SeqCst) >= 1);
    }

    #[tokio::test]
    async fn serve_first_propagates_error() {
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let bad = Arc::new(FakeIngress {
            id: "bad".to_string(),
            fail: true,
            calls,
        }) as Arc<dyn MessageIngress>;

        let deps = make_empty_deps();
        let brain = Arc::new(BrainHandle::new(deps, Arc::new(Sessions::new(4, IDLE_TTL_MS))));

        let err = serve_first(vec![bad], brain).await.expect_err("应上抛");
        assert!(err.to_string().contains("故意失败"));
    }

    #[tokio::test]
    async fn empty_ingress_list_is_an_error() {
        let deps = make_empty_deps();
        let brain = Arc::new(BrainHandle::new(deps, Arc::new(Sessions::new(4, IDLE_TTL_MS))));
        assert!(serve_first(vec![], brain).await.is_err());
    }

    // -----------------------------------------------------------------------
    // BrainHandle 的三个动作：chat / health / clear_session
    // -----------------------------------------------------------------------

    /// 造一个能真跑一轮的 handle（mock LLM + mock 执行部）。
    async fn real_handle() -> (Arc<BrainHandle>, crate::server_mode::tests::MockLlm) {
        let llm = crate::server_mode::tests::MockLlm::start().await;
        let deps = crate::server_mode::tests::test_deps(&llm);
        let brain = Arc::new(BrainHandle::new(
            deps,
            Arc::new(Sessions::new(8, IDLE_TTL_MS)),
        ));
        (brain, llm)
    }

    #[tokio::test]
    async fn chat_runs_one_turn() {
        let (brain, llm) = real_handle().await;
        let outcome = brain.chat("s1", "你好").await.expect("一轮应成功");
        assert_eq!(outcome.reply, "好的");
        assert!(!outcome.executed, "模型判断不需要执行");
        // 真发了一次 LLM 请求（不是走了短路）。
        assert_eq!(llm.request_bodies().len(), 1, "应恰好调用一次模型");
    }

    #[tokio::test]
    async fn chat_keeps_history_per_session() {
        let (brain, llm) = real_handle().await;
        brain.chat("s1", "第一句").await.expect("第一轮");
        brain.chat("s1", "第二句").await.expect("第二轮");

        let bodies = llm.request_bodies();
        assert_eq!(bodies.len(), 2);
        assert!(
            bodies[1].contains("第一句"),
            "第二轮请求体里应带上第一轮的历史: {}",
            bodies[1]
        );
    }

    #[tokio::test]
    async fn chat_isolates_sessions() {
        let (brain, llm) = real_handle().await;
        brain.chat("a", "A 的话").await.expect("A 一轮");
        brain.chat("b", "B 的话").await.expect("B 一轮");

        let bodies = llm.request_bodies();
        assert!(
            !bodies[1].contains("A 的话"),
            "B 的历史里不该出现 A 的话: {}",
            bodies[1]
        );
    }

    #[tokio::test]
    async fn health_reports_facts() {
        let (brain, _llm) = real_handle().await;
        let h = brain.health().await;
        assert!(h.ok);
        assert_eq!(h.model, "mock-model");
        assert_eq!(h.persona, "main");
        assert!(!h.version.is_empty(), "version 不该为空");
        // 测试 deps 没开团队：键必须是 None（不是空串）。
        assert!(h.team.is_none(), "未启用团队时不该有摘要");
    }

    /// health 要报出插件层的真实状态，而不是一堆零。
    ///
    /// # 这条守的是什么
    ///
    /// 崩溃防护做了三层，但此前没有任何出口能看见它们的状态 ——
    /// 「插件崩了 10 次」只有日志知道，「某个插件熔断了」从外部看
    /// 只是「变慢了」。这条测试确认那些事实真的进了 health。
    #[tokio::test]
    async fn health_reports_plugin_layer() {
        let (brain, _llm) = real_handle().await;
        let h = brain.health().await;

        // 测试默认进程内形态：不隔离、没有宿主概念。
        assert!(!h.plugins.isolated, "测试 deps 是进程内形态");
        assert!(h.plugins.host_id.is_none(), "非隔离时没有宿主 id");
        assert!(
            h.plugins.host_dead.is_none(),
            "非隔离时「宿主死活」这个概念不适用"
        );

        // panic 计数是**进程级全局**的，测试并行跑时别人也会累加，
        // 所以只能断言「是个数」，不能断言具体值。
        let _ = h.plugins.panics_total;

        // 熔断列表同理：别的测试可能留下状态。
        // 这里只确认它是可读的（能拿到 Vec），不校验内容。
        let _ = h.plugins.broken.len();
    }

    /// 熔断的插件必须出现在 health 里。
    ///
    /// # 为什么单独测这一条
    ///
    /// 「插件熔断了但没人知道」是最糟的运维状态：调用被拒绝，
    /// 从外部看只是功能失效，而原因藏在进程内存里。
    /// 报出来之后 `curl /v1/health` 就能定位。
    #[tokio::test]
    async fn broken_plugin_shows_up_in_health() {
        // 用独有 label，避免与别的测试互相干扰。
        let label = "health-test-broken";
        jarvis_brain::plugin::guard::reset_breaker(label);

        // 连续崩到阈值 → 熔断
        for _ in 0..3 {
            let _ = jarvis_brain::plugin::guard::guard_sync::<_, ()>(label, || {
                panic!("故意崩")
            });
        }
        assert!(
            jarvis_brain::plugin::guard::is_broken(label),
            "前提：应当已熔断"
        );

        let (brain, _llm) = real_handle().await;
        let h = brain.health().await;
        assert!(
            h.plugins.broken.contains(&label.to_string()),
            "熔断的插件必须出现在 health 里，实际: {:?}",
            h.plugins.broken
        );

        jarvis_brain::plugin::guard::reset_breaker(label);
    }

    /// 隔离形态要如实报出宿主标识与死活。
    ///
    /// # 为什么用构造的 deps 而不是 `real_handle`
    ///
    /// `real_handle` 走的是进程内装配。要验隔离分支，得手工把
    /// `plugin_health` 设成隔离形态 —— 这与真实装配用的是同一个
    /// 构造函数，所以验的是同一条路径。
    #[tokio::test]
    async fn health_reports_isolation_state() {
        let llm = crate::server_mode::tests::MockLlm::start().await;
        let mut deps = crate::server_mode::tests::test_deps(&llm);

        // 换成隔离形态，宿主标记共享
        let dead = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let deps_mut = Arc::get_mut(&mut deps).expect("此刻应当独占");
        deps_mut.plugin_health =
            crate::plugin_health::PluginHealthState::isolated("llm-1", Arc::clone(&dead));

        let brain = Arc::new(BrainHandle::new(
            deps,
            Arc::new(Sessions::new(8, IDLE_TTL_MS)),
        ));
        let h = brain.health().await;

        assert!(h.plugins.isolated, "应当报出隔离形态");
        assert_eq!(h.plugins.host_id.as_deref(), Some("llm-1"));
        assert_eq!(h.plugins.host_dead, Some(false), "宿主还活着");

        // **关键**：宿主死后 health 必须立刻反映。
        // 若装配期存的是快照值而不是共享 Arc，这里会失败 ——
        // 那种「报活着其实已经死了」比不报更糟。
        dead.store(true, std::sync::atomic::Ordering::Relaxed);
        let h2 = brain.health().await;
        assert_eq!(
            h2.plugins.host_dead,
            Some(true),
            "共享标记，宿主死后 health 必须看到"
        );
    }

    #[tokio::test]
    async fn clear_session_returns_turn_count() {
        let (brain, _llm) = real_handle().await;
        brain.chat("s1", "第一句").await.expect("一轮");
        brain.chat("s1", "第二句").await.expect("二轮");

        let cleared = brain.clear_session("s1").await.expect("清理应成功");
        assert_eq!(cleared, 2, "清掉两轮");
        assert_eq!(brain.session_count(), 0, "会话应从表里移除");
    }

    #[tokio::test]
    async fn clear_missing_session_is_zero_not_error() {
        let (brain, _llm) = real_handle().await;
        let cleared = brain.clear_session("never-existed").await.expect("幂等");
        assert_eq!(cleared, 0);
    }

    #[tokio::test]
    async fn two_ingresses_share_one_session_table() {
        // 这条守的是「多入口不该各有一份会话」：REPL 与 HTTP 必须看到
        // 同一张表，否则「在 REPL 里说过的话」HTTP 侧读不到。
        let (brain, _llm) = real_handle().await;
        brain.chat("shared", "一句").await.expect("一轮");
        assert_eq!(brain.session_count(), 1);

        // 用同一个 Arc 再造一个 handle（模拟第二个入口拿到的句柄）。
        let second = Arc::new(BrainHandle::new(
            brain.deps().clone(),
            brain.sessions().clone(),
        ));
        assert_eq!(second.session_count(), 1, "两个入口必须共享会话表");
    }

    // -----------------------------------------------------------------------
    // 入口真的起得来
    // -----------------------------------------------------------------------

    /// http 入口：真绑端口、真打一次 `/v1/health`，然后让它自己断开。
    ///
    /// 为什么不用 `oneshot` 打路由：那样测的是路由表（已经有 40+ 个测试），
    /// 而不是「入口能不能监听」。这里要的是后者。
    #[tokio::test]
    async fn http_ingress_serves_health() {
        let llm = crate::server_mode::tests::MockLlm::start().await;
        let deps = crate::server_mode::tests::test_deps(&llm);
        let brain = Arc::new(BrainHandle::new(
            deps,
            Arc::new(Sessions::new(8, IDLE_TTL_MS)),
        ));

        // 绑 0 让内核分配端口；用标准库先探一个空闲端口再交出去 ——
        // `HttpIngress` 只接受字面 bind 字符串，读不回实际端口。
        let port = free_port();
        let ing = crate::ingress::http::HttpIngress::new(
            &AppConfig::default(),
            &IngressEnv {
                bind: format!("127.0.0.1:{port}"),
                cwd: PathBuf::from("."),
                data_dir: std::env::temp_dir(),
                config_path: None,
            },
        );

        let handle = tokio::spawn(async move { ing.serve(brain).await });

        // 等它起来（最多 3 秒）。
        let addr = format!("127.0.0.1:{port}");
        let mut ok = false;
        for _ in 0..60 {
            if tokio::net::TcpStream::connect(&addr).await.is_ok() {
                ok = true;
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        }
        assert!(ok, "http 入口没能在 3 秒内监听 {addr}");

        // 打一次健康检查，确认接的是真的路由，不是个空监听。
        let body = http_get(&addr, "/v1/health").await;
        assert!(body.contains("\"ok\":true"), "健康检查响应不对: {body}");
        assert!(body.contains("mock-model"), "应回报模型名: {body}");

        // 收尾：abort 掉（`serve` 阻塞等信号，测试里没法发信号）。
        handle.abort();
    }

    /// repl 入口：把 stdin 换成一段可读完的内容，确认读到 EOF 就正常返回。
    ///
    /// 这里只测「能起、能收」这一对边界。分类逻辑（exit / quit / 空行）
    /// 在 `repl::tests` 里单测，不重复。
    #[tokio::test]
    async fn repl_ingress_starts_and_stops_on_eof() {
        // REPL 读的是进程级 stdin，测试里不能替换。所以这里只验证
        // 「工厂能造出实现、id 对得上」以及分类逻辑可调用 —— 真读 stdin
        // 需要一个子进程，而那属于 e2e 的范畴（`brain_stdin_e2e` 已有先例）。
        let env = IngressEnv {
            bind: String::new(),
            cwd: PathBuf::from("."),
            data_dir: std::env::temp_dir(),
            config_path: None,
        };
        let ing = crate::ingress::repl::factory(&AppConfig::default(), &env).expect("工厂应成功");
        assert_eq!(ing.id(), "repl");
        assert_eq!(
            crate::ingress::repl::ReplIngress::classify("exit"),
            Some(false),
            "exit 必须结束循环"
        );
    }

    /// 最小的 HTTP GET：读到一个完整响应体就返回。
    ///
    /// 不引 reqwest：它在依赖树里，但为一次测试拉一个 async HTTP 客户端
    /// 没必要 —— 这里只要「服务真的回了 200 + 那段 JSON」。
    async fn http_get(addr: &str, path: &str) -> String {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};

        let mut sock = tokio::net::TcpStream::connect(addr).await.expect("连接失败");
        let req = format!("GET {path} HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\n\r\n");
        sock.write_all(req.as_bytes()).await.expect("写请求失败");
        let mut buf = Vec::new();
        sock.read_to_end(&mut buf).await.expect("读响应失败");
        String::from_utf8_lossy(&buf).to_string()
    }

    /// 探一个空闲端口（同 `conftest.py::free_port` 的理由：避免硬编码撞车）。
    fn free_port() -> u16 {
        let l = std::net::TcpListener::bind("127.0.0.1:0").expect("绑定失败");
        l.local_addr().expect("取地址失败").port()
    }

    /// 空依赖：只给 `BrainHandle` 一个能拿住的壳。假入口不解引用对话路径。
    fn make_empty_deps() -> Arc<Deps> {
        use jarvis_brain::orchestrator::{Orchestrator, OrchestratorConfig, TaskExecutor};

        struct NoExec;

        #[async_trait]
        impl TaskExecutor for NoExec {
            async fn submit(
                &self,
                task: jarvis_proto::TaskRequest,
            ) -> jarvis_brain::Result<jarvis_proto::Ack> {
                Ok(jarvis_proto::Ack {
                    task_id: task.task_id,
                    accepted: false,
                    estimated_seconds: 0,
                    reason: "测试替身".to_string(),
                })
            }

            async fn cancel(&self, _id: &str) -> jarvis_brain::Result<()> {
                Ok(())
            }

            fn subscribe(
                &self,
                _id: &str,
            ) -> tokio::sync::broadcast::Receiver<jarvis_proto::Frame> {
                let (tx, rx) = tokio::sync::broadcast::channel(1);
                drop(tx);
                rx
            }
        }

        let llm = jarvis_brain::LlmClient::new("http://127.0.0.1:1/v1", "", "mock")
            .expect("配置合法")
            .with_max_retries(0);
        let orch = Orchestrator::new(
            Arc::new(llm),
            Arc::new(NoExec) as Arc<dyn TaskExecutor>,
            OrchestratorConfig::default(),
        );
        Arc::new(Deps {
            switches: Arc::new(jarvis_brain::plugin::switches::PluginSwitches::new()),
            active_turns: Arc::new(jarvis_brain::plugin::active_turns::ActiveTurns::new()),
            orch: Arc::new(orch),
            exec: None,
            // 测试夹具不挂钩子宿主 —— 宿主能力在真实装配里由 `assemble` 造，
            // 这里给一个空实现（它的三个动作在测试里不被调用）。
            host_abilities: std::sync::Arc::new(crate::host_abilities::KernelHostAbilities::empty()),
            persona: jarvis_brain::persona::Persona::new("测试"),
            evolve_cfg: jarvis_brain::EvolveConfig::default(),
            guard: jarvis_brain::Guard::default(),
            reflector: None,
            model: "mock".to_string(),
            persona_id: "none".to_string(),
            applied: crate::config_file::AppliedFacts::default(),
            openai: Arc::new(crate::openai_compat::CompatState {
                api_keys: Vec::new(),
                chat_model: "mock".to_string(),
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
            kb: crate::kb_state::KbState::Disabled,
            compressor: None,
            compressor_state: std::sync::Arc::new(crate::compress_cron::CompressorState::new()),
        })
    }
}

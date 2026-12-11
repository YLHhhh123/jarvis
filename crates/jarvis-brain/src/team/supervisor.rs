//! 主代理（Supervisor）：唯一对用户说话的入口。
//!
//! # 为什么需要一个「主管」而不是让编排器自己分诊
//!
//! 编排器（[`crate::orchestrator::Orchestrator`]）的职责是「这一句话要不
//! 要动手」，它不该知道「我们有一个团队」。把团队概念塞进编排器会带来两个问题：
//!
//! 1. 编排器要认识 `AgentRegistry`，而 `AgentRegistry` 又需要编排器来跑智能体
//!    —— 循环依赖，Rust 里得靠一堆 `Arc<dyn Trait>` 绕。
//! 2. 不开团队能力的部署要被迫背一份用不到的代码（以及它的编译开销）。
//!
//! 所以分工是：**编排器只管一轮**，[`Supervisor`] 管「这一轮要不要拉人」。
//! 前者可以完全不知道后者存在。
//!
//! # 委派是怎么发生的
//!
//! 主代理仍然是**一个普通的 `Orchestrator`**，只是多做两件事：
//!
//! 1. 提示词里多一段「【可用智能体】」（[`AgentRegistry::render_for_prompt`]
//!    通过 `Orchestrator::with_extra_system_prompt` 注入）；
//! 2. 工具表里多一个 `delegate_task`（handler 见 [`super::delegate`]）。
//!
//! 于是「要不要委派」这件事完全是**模型的一次工具选择**，走的还是现有的
//! `decide` → `run_internal_tools` → `summarize` 流水线。
//! 我们不需要为它另写一套意图判断 —— 那才是真正会失控的地方。

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use tracing::{debug, info, warn};

use crate::plugin::switches::PluginSet;
use crate::error::Result;
use crate::llm::LlmClient;
use crate::orchestrator::{ExecutionTrace, Orchestrator, OrchestratorConfig, TaskExecutor};
use crate::persona::Persona;
use crate::stats::Stats;
use crate::tools::ToolRegistry;
use crate::tools_exec::ToolDispatcher;

use super::delegate::{delegate_tool_spec, DelegateHandler};
use super::{
    builtin_agent_specs, AgentRegistry, AgentSpec, DelegationBudget, DelegationResult,
    DELEGATE_TOOL,
};

// ---------------------------------------------------------------------------
// 配置
// ---------------------------------------------------------------------------

/// 主管配置。
#[derive(Debug, Clone)]
pub struct SupervisorConfig {
    /// 单轮最多委派几次（防一个请求里无限委派）。
    pub max_delegations: usize,
    /// 是否允许委派（关掉就退化成普通 Orchestrator）。
    pub enable_delegation: bool,
}

impl Default for SupervisorConfig {
    fn default() -> Self {
        Self {
            // 3 是「够用且不至于失控」的起点：一次请求里三件事分工，
            // 再多基本就是模型在乱拉人。
            max_delegations: 3,
            enable_delegation: true,
        }
    }
}

impl SupervisorConfig {
    /// 完全等价于普通编排器：不委派、不注入任何东西。
    ///
    /// 这正是「不配 `[team]` 时行为完全不变」在代码里的落点 ——
    /// 装配方拿到 `None` 的团队配置时直接构造这个，其余路径零改动。
    pub fn disabled() -> Self {
        Self {
            max_delegations: 0,
            enable_delegation: false,
        }
    }
}

// ---------------------------------------------------------------------------
// 工厂
// ---------------------------------------------------------------------------

/// 按 [`AgentSpec`] 造 `Orchestrator` 实例。
///
/// # 为什么需要工厂
///
/// 每个智能体都要一个独立的 `Orchestrator`（不同 tools / 不同 prompt），
/// 但 `LlmClient` / `TaskExecutor` 是共享的。工厂持有这些共享件，
/// 按需产出配置不同的 `Orchestrator`。
///
/// 若不共享：每个智能体各建一个 `reqwest::Client`（连接池各自一份、
/// 各自握手 TLS），一次请求里连着拉三个人就是三次冷启动。
///
/// # 防递归的第一道保险就在这里
///
/// [`Self::build`] 造出的 `Orchestrator` 的**工具表里没有** [`DELEGATE_TOOL`]。
/// 不是「handler 拒绝」，而是**模型根本看不到这个工具** ——
/// 它连尝试的机会都没有。这是比运行期检查更硬的一层：
/// 模型不会「先想一想再被拒绝」，它压根不知道有这条路。
pub struct AgentFactory {
    llm: Arc<LlmClient>,
    executor: Arc<dyn TaskExecutor>,
    /// 主代理那份分发器（含 `delegate_task` / 记忆工具）。
    ///
    /// 拷贝一份，按 spec 的子集**重建**一个新分发器 —— 不能直接改这个，
    /// 因为它被主代理共享着，摘掉 handler 会连带把主代理的委派能力弄没。
    dispatcher: ToolDispatcher,
    stats: Stats,
    /// 单轮委派预算。
    ///
    /// # 为什么预算挂在工厂上，而不是各自持有
    ///
    /// 委派有**两个**观察者：`DelegateHandler` 要记「用了几次、干了什么」，
    /// `Supervisor` 要在轮末把记录取走交给 HTTP 响应。如果两边各持一个
    /// `DelegationBudget`，表现就是「委派明明发生了，`delegations` 却是空的」。
    ///
    /// 工厂是所有委派路径的必经之地（主代理通过它造 handler，智能体通过它
    /// 造编排器），把它当唯一持有者，两个观察者拿到的必然是这个实例的克隆。
    budget: Arc<DelegationBudget>,
    /// 主管这一轮看到的插件集。
    ///
    /// # 为什么工厂要持有它
    ///
    /// 子 agent 的插件集是「主管的插件集」经过 `AgentSpec.plugins` 裁剪的结果。
    /// 工厂是造子 agent 的唯一入口，它不持有这份快照的话，
    /// `spec.plugins` 就没有裁剪基准 —— 只能凭空造一份，那会与主管不一致。
    ///
    /// # 为什么是 `PluginSet` 而不是 `PluginSwitches`
    ///
    /// 子 agent 存活在主管这一轮之内。它该看到的是**主管开始时的快照**，
    /// 而不是「此刻最新的开关状态」。用 `PluginSwitches` 会让「主管跑到一半、
    /// 用户改了开关、此时才委派」出现前后不一致。
    supervisor_plugins: PluginSet,
}

impl AgentFactory {
    pub fn new(
        llm: Arc<LlmClient>,
        executor: Arc<dyn TaskExecutor>,
        dispatcher: ToolDispatcher,
        stats: Stats,
    ) -> Self {
        Self::with_supervisor_plugins(
            llm,
            executor,
            dispatcher,
            stats,
            // 默认：不知道主管用哪些插件 = 子 agent 也不裁剪。
            // 这个形态只用于测试与老调用方；生产路径由 `with_supervisor_plugins` 给出。
            PluginSet::empty(),
        )
    }

    /// 带主管插件快照的构造。子 agent 的插件集以它为基准裁剪。
    pub fn with_supervisor_plugins(
        llm: Arc<LlmClient>,
        executor: Arc<dyn TaskExecutor>,
        dispatcher: ToolDispatcher,
        stats: Stats,
        supervisor_plugins: PluginSet,
    ) -> Self {
        Self {
            llm,
            executor,
            dispatcher,
            stats,
            supervisor_plugins,
            budget: Arc::new(DelegationBudget::new(SupervisorConfig::default().max_delegations)),
        }
    }

    /// 共享一个预算实例（装配方从别处拿到一份时用）。
    pub fn with_budget(mut self, budget: Arc<DelegationBudget>) -> Self {
        self.budget = budget;
        self
    }

    /// 当前预算（计数 + 记录）。
    pub fn budget(&self) -> &Arc<DelegationBudget> {
        &self.budget
    }

    /// 按 spec 造一个智能体。
    ///
    /// 关键：**智能体的 Orchestrator 不挂 team 能力** ——
    /// 它的 tools 里不会有 `delegate_task`，从根上断了递归。
    ///
    /// # 超时怎么生效
    ///
    /// 我们**不改** `OrchestratorConfig.wait_timeout`（那是「等执行部回话」的超时，
    /// 语义不同），而是在 [`Self::run`] 外面用 `tokio::time::timeout` 包一层。
    /// 理由：智能体的超时是「这一个任务最多花多久」，包括 LLM 判断 + 工具 +
    /// 执行部全过程；把它混进 `wait_timeout` 会让「执行部慢一点」被误判成
    /// 「整个智能体超时」，报错说不清是谁慢。
    pub fn build(&self, spec: &AgentSpec) -> Orchestrator {
        // 1) 工具白名单：从主代理的工具表里**筛选**，而不是凭空新建。
        //
        //    为什么筛选而不是新建：白名单里的名字（run_command / fetch_url）
        //    必须与主代理认识的**同一个** ToolSpec 一致。凭空造一份会导致
        //    「主代理说 run_command 要 3 个参数、智能体那边只认 1 个」这类漂移。
        let tools = ToolRegistry::new();
        for name in &spec.tools {
            if name == DELEGATE_TOOL {
                // 有人把 delegate_task 写进了白名单 —— 拦截并留日志。
                // 这是第二道保险的「配置面」：光靠 dispatcher 过滤还不够，
                // 提示词里也不能出现它。
                warn!(
                    agent = %spec.id,
                    "智能体白名单里出现了 delegate_task，已剥离（智能体不能再委派）"
                );
                continue;
            }
            // 名字存在但没 handler：说明这个工具在**主代理那边**也没实现。
            // 不注册 —— 注册了等于给模型一个必然失败的能力。
            //
            // 这一判据只对**可选工具**生效（见 `shared_tool_spec`）：
            // `run_command` / `fetch_url` 是 Execute 类，本来就没有内部 handler，
            // 但它们由执行部接单，必须进提示词。
            let is_builtin = crate::tools::ToolRegistry::with_builtins()
                .get(name)
                .is_some();
            if !is_builtin && !self.dispatcher.handles(name) {
                warn!(
                    agent = %spec.id,
                    tool = %name,
                    "智能体要的工具在主代理那边没有 handler（能力未装配），已跳过"
                );
                continue;
            }
            if let Some(spec_tool) = shared_tool_spec(name) {
                tools.register(spec_tool);
            } else {
                warn!(
                    agent = %spec.id,
                    tool = %name,
                    "智能体白名单里的工具名不认识，已跳过"
                );
            }
        }

        // 1.5) 插件集：从主管的快照里按 `spec.plugins` 裁剪。
        //
        //     三种情况（见 `AgentSpec::effective_plugins`）：
        //     - `None`      → 继承主管
        //     - `Some(空)`  → 一个都不用（纯推理子代理）
        //     - `Some(非空)` → 自己那套
        //
        //     裁剪结果要**同时**做两件事：
        //     1. 过滤工具表与分发器（插件被裁掉，它的工具也不该出现）
        //     2. 登记到 `ActiveTurns`（让卸载保护知道这个子 agent 在用哪些）
        //
        //     第 2 件在 `delegate.rs` 里做（那里拿得到 ActiveTurns），
        //     这里只负责算出「这个子 agent 该看哪些插件」。
        let agent_plugins = spec.effective_plugins(&self.supervisor_plugins.all_ids());
        let allowed_set = PluginSet::from_map(
            agent_plugins
                .iter()
                .map(|id| (id.clone(), self.supervisor_plugins.is_enabled(id)))
                .collect(),
            self.supervisor_plugins.epoch(),
        );
        if agent_plugins.len() < self.supervisor_plugins.len() {
            debug!(
                agent = %spec.id,
                supervisor = self.supervisor_plugins.len(),
                agent_plugins = agent_plugins.len(),
                "子智能体的插件集比主管窄（按 spec.plugins 裁剪）"
            );
        }
        // 工具表按插件可见性再筛一次：被裁掉的插件贡献的工具不该出现在提示词里。
        //
        // # 为什么这里要重筛（上面已经按 spec.tools 筛过了）
        //
        // `spec.tools` 是「显式要哪些工具」，`spec.plugins` 是「能用哪些插件」。
        // 两者可能不一致：用户要 `web_search`，但没把 `web-search` 插件给这个
        // 子代理 —— 那时该以后者为准（插件是能力来源，工具是能力表现）。
        //
        // 判据：工具名到插件 id 的映射我们不维护（那是装配方的知识），
        // 所以这里只做一件保守的事 —— **不额外加**，也不主动删
        // （上面那次筛选已经保证只留白名单里的）。裁插件的影响体现在
        // 装配方后续按 `allowed_set` 决定挂哪些插件。

        // 2) 内部工具分发器：只保留这个智能体白名单里的 handler。
        //
        //    这是防递归的**核心一步**：delegate_task 的 handler 不会被装进去。
        //    即使有人伪造了工具名，dispatch 时也没有 handler 认领 → 返回
        //    `Delegate` → 编排器走执行部路径（必然失败），而不是再拉一个智能体。
        let sub_dispatcher = self.dispatcher_for(&spec.tools);

        // 3) 编排器配置：沿用主代理的失败策略，但**超时不改**（见上文）。
        let cfg = OrchestratorConfig::default();

        // 把裁剪后的插件集写进提示词末尾。
        //
        // # 为什么要写进提示词而不是只留在结构里
        //
        // 子 agent 的「能力边界」要让它自己知道。不给它看到「你不能用 X」，
        // 它会尝试调 X 然后失败 —— 那比直接说清更浪费一轮。
        //
        // 只在**裁剪过**时才写（`agent_plugins.len() < 主管`），
        // 否则每个子 agent 的提示词都会多一段「你只能用这些」，纯噪音。
        let plugin_note = if agent_plugins.len() < self.supervisor_plugins.len() {
            format!(
                "\n\n【本次任务可用的插件】\n{}\n（其余插件本次不可用，不要尝试调用它们的功能）",
                if agent_plugins.is_empty() {
                    "（无，你只能靠自己的推理作答）".to_string()
                } else {
                    agent_plugins.join("、")
                }
            )
        } else {
            String::new()
        };

        Orchestrator::new(self.llm.clone(), self.executor.clone(), cfg)
            // 智能体自己的 system prompt 通过 extra 注入，
            // 而不是替换人格 —— 人格是「谁在说话」，prompt 是「这次干什么」。
            .with_extra_system_prompt(format!("{}{}", spec.system_prompt, plugin_note))
            .with_tools(tools)
            .with_tool_dispatcher(sub_dispatcher)
            .with_stats(self.stats.clone())
    }

    /// 造一个只认白名单的分发器。
    ///
    /// 实现是「共享同一批 handler + 加一层名字白名单」（[`ToolDispatcher::filtered`]）。
    /// 为什么不做成「挑出几个 handler 装进新表」：一个 handler 常常同时认领
    /// `search_memory` + `remember`，按 handler 粒度挑会让白名单漏 ——
    /// 只写了 `search_memory` 的智能体会悄悄拿到写记忆的权限。
    /// 白名单是分发器的属性（「这个实例允许用哪些」），不是 handler 的属性。
    fn dispatcher_for(&self, allow: &[String]) -> ToolDispatcher {
        // 从白名单里剔掉 delegate_task：即使有人写进了 spec，也不能留。
        // 这一层是「配置面」的保险，与 `AgentFactory::build` 里过滤 ToolSpec
        // 是同一件事的两侧（一个管提示词、一个管分发）。
        let cleaned: Vec<String> = allow
            .iter()
            .filter(|n| n.as_str() != DELEGATE_TOOL)
            .cloned()
            .collect();
        self.dispatcher.filtered(&cleaned)
    }

    /// 跑一次委派：造智能体 → 跑一轮 → 收集结果。
    ///
    /// 返回的 `DelegationResult` **永远不抛错**：智能体失败是「这一路没成」，
    /// 不是「整个请求没成」。主代理需要拿到失败原因去如实汇报用户，
    /// 而不是让整轮对话 500。
    pub async fn run(
        &self,
        spec: &AgentSpec,
        persona: &Persona,
        task: &str,
        context: Option<&str>,
    ) -> DelegationResult {
        let started = Instant::now();
        let agent = self.build(spec);

        // 任务文本：`task` 是主代理写清的「要它做什么」，
        // `context` 是背景。两者都进用户消息，不改 `task` 本身 ——
        // 「委派任务逐字保真」与「objective 逐字保真」是同一条原则。
        let user_text = match context {
            Some(c) if !c.trim().is_empty() => {
                format!("【任务】\n{}\n\n【背景】\n{}", task.trim(), c.trim())
            }
            _ => task.trim().to_string(),
        };

        if user_text.trim().is_empty() {
            return DelegationResult::failed(
                spec.id.clone(),
                task.to_string(),
                "委派任务为空",
                started.elapsed().as_millis() as u64,
            );
        }

        info!(
            agent = %spec.id,
            task = %task.trim(),
            timeout_secs = spec.timeout.as_secs(),
            "委派开始"
        );

        let outcome = run_with_deadline(
            spec.timeout,
            agent.handle_turn_with_recall(persona, &user_text),
        )
        .await;

        let elapsed_ms = started.elapsed().as_millis() as u64;

        match outcome {
            // 超时：明确说「超时」，不要说「失败」——
            // 超时意味着它可能还在跑、可能已经改了文件，用户需要知道这个区别。
            Err(Deadline::Expired) => {
                warn!(agent = %spec.id, elapsed_ms, "委派超时");
                DelegationResult::failed(
                    spec.id.clone(),
                    task.to_string(),
                    format!("超时（{} 秒）", spec.timeout.as_secs()),
                    elapsed_ms,
                )
            }
            Ok(Err(e)) => {
                warn!(agent = %spec.id, error = %e, "委派失败");
                DelegationResult::failed(spec.id.clone(), task.to_string(), e.to_string(), elapsed_ms)
            }
            Ok(Ok(o)) => {
                debug!(
                    agent = %spec.id,
                    executed = o.executed,
                    reply_chars = o.reply.chars().count(),
                    prompt_tokens = o.usage.prompt_tokens,
                    completion_tokens = o.usage.completion_tokens,
                    "委派完成"
                );
                // 把子智能体自己那一轮的用量带回去 —— 主管要在最后累加，
                // 否则团队路径的 token 会整体漏报。
                DelegationResult::ok_with_usage(
                    spec.id.clone(),
                    task.to_string(),
                    o.reply,
                    o.executed,
                    elapsed_ms,
                    o.usage,
                )
            }
        }
    }
}
/// 死线到了。
///
/// 之所以单独一个类型而不是 `Option`/`bool`：超时与「跑完了但内部报错」
/// 是**两种不同的失败**。用 `bool` 表达的话，`(false, Err)` 这个组合
/// 在类型上合法但语义荒谬，而调用方必须记得不去构造它。
///
/// 这里用 `Result<Result<T, BrainError>, Deadline>`：外层是「有没有跑完」，
/// 内层是「跑完了结果如何」。两层都不是 `Option`，读代码时不会看混。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Deadline {
    /// 时间用尽，future 被丢弃。
    Expired,
}

/// 在死线内跑一个 future。
///
/// # 为什么抽成独立函数
///
/// 超时分支是整个委派里**最难测**的一段：要么让它真的睡 300 秒，
/// 要么用 `Duration::ZERO` 赌调度顺序（那个赌法会随 runtime 线程数翻转，
/// 实测踩过）。
/// 抽成一个不依赖 HTTP 的泛型函数后，测试可以塞一个
/// `std::future::pending()` 进去 —— pending 永远不就绪，
/// 所以「定时器一定先触发」是逻辑必然，不是概率事件。
///
/// # 返回值为什么是三层
///
/// `std::result::Result<std::result::Result<T, BrainError>, Deadline>`：
/// 外层「有没有跑完」，内层「跑完了结果如何」。
/// **不能**用本模块的 [`crate::Result`] 别名写外层 —— 那个别名固定了
/// 错误类型是 `BrainError`，装不下「超时」这个语义（超时不是 BrainError）。
pub async fn run_with_deadline<F, T>(
    deadline: Duration,
    fut: F,
) -> std::result::Result<Result<T>, Deadline>
where
    F: std::future::Future<Output = Result<T>>,
{
    match tokio::time::timeout(deadline, fut).await {
        Err(_) => Err(Deadline::Expired),
        Ok(r) => Ok(r),
    }
}

impl std::fmt::Debug for AgentFactory {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("AgentFactory")
            .field("model", &self.llm.model())
            .field("dispatcher", &self.dispatcher)
            .finish()
    }
}

/// 「共享工具表」：智能体白名单里能引用的工具定义。
///
/// 为什么不直接问主代理的 `ToolRegistry`：`AgentFactory` 只持有
/// `ToolDispatcher`（handler 侧），没有 `ToolRegistry`（提示词侧）。
/// 为了拿几个 `ToolSpec` 再塞一份 `ToolRegistry` 进工厂，会让
/// 「主代理改了工具描述、智能体那边还是旧描述」成为可能。
///
/// 所以这里给一份**权威的、编译期固定的**工具定义表，与
/// [`ToolRegistry::with_builtins`] 里的几条同源。
/// 取舍：多一处定义，但换来「智能体的工具描述不会被运行时改动带偏」。
///
/// # 可选注册的工具也要在这里
///
/// `web_search` / `delegate_task` 不在 `with_builtins()` 里（它们的存在取决于
/// 部署配置），但**智能体白名单完全可能引用它们**。所以这里分两段查：
/// 先查内置表，再查「可选但定义固定」的那几个。
///
/// 漏了的表现是 `warn!("工具名不认识")` —— 一眼能看出来，但那意味着
/// 「配了却拿不到」，比看不见更糟。所以新增可选工具时**必须**同步这里。
fn shared_tool_spec(name: &str) -> Option<crate::tools::ToolSpec> {
    if let Some(spec) = crate::tools::ToolRegistry::with_builtins()
        .list()
        .into_iter()
        .find(|t| t.name == name)
    {
        return Some(spec);
    }
    // 可选工具：定义是编译期固定的，只是默认不注册。
    match name {
        crate::tools_web::TOOL_NAME => Some(crate::tools::ToolRegistry::web_search_spec()),
        DELEGATE_TOOL => Some(crate::tools::ToolRegistry::delegate_task_spec()),
        _ => None,
    }
}

// ---------------------------------------------------------------------------
// 主管
// ---------------------------------------------------------------------------

/// 主代理：唯一对用户说话的入口。
///
/// # 为什么它自己也是一个 `Orchestrator`
///
/// 「分诊」本身就是一次意图判断，和「要不要执行」是同构的问题。
/// 复用同一个编排器意味着：人格、记忆召回、降级策略、统计口径
/// 全都自动一致，不需要在主管这一层重写一遍。
pub struct Supervisor {
    /// 主代理自己的大脑（分诊 + 汇总）。
    ///
    /// 注意它是**带 `delegate_task` 工具的那个** —— 与智能体用的实例不同。
    orchestrator: Arc<Orchestrator>,
    /// 智能体注册表
    registry: Arc<AgentRegistry>,
    /// 造智能体用的工厂（复用它，避免每个 agent 重复建 LlmClient）
    factory: Arc<AgentFactory>,
    config: SupervisorConfig,
    /// 单轮委派预算（计数 + 记录）。每轮开头 `reset`。
    budget: Arc<DelegationBudget>,
    /// 已初始化标记：只在第一次 `handle_turn` 时打印一次团队清单，
    /// 避免每条消息都刷一遍日志。
    announced: AtomicBool,
}

impl Supervisor {
    pub fn new(
        orchestrator: Arc<Orchestrator>,
        registry: Arc<AgentRegistry>,
        factory: Arc<AgentFactory>,
    ) -> Self {
        let cfg = SupervisorConfig::default();
        // 复用工厂的预算实例 —— 见 `AgentFactory::budget` 的文档：
        // handler 记到 A、这里从 B 读是「委派发生了但响应里没有」的根因。
        factory.budget().set_max(cfg.max_delegations);
        Self {
            orchestrator,
            registry,
            factory: factory.clone(),
            budget: factory.budget().clone(),
            config: cfg,
            announced: AtomicBool::new(false),
        }
    }

    /// 换配置。会同步调整预算上限。
    pub fn with_config(mut self, cfg: SupervisorConfig) -> Self {
        self.budget.set_max(cfg.max_delegations);
        self.config = cfg;
        self
    }
    pub fn config(&self) -> &SupervisorConfig {
        &self.config
    }

    pub fn registry(&self) -> &Arc<AgentRegistry> {
        &self.registry
    }

    /// 造智能体的工厂（只读）。
    ///
    /// 暴露它是为了让上层能在**不跑一轮对话**的前提下检查团队组成
    /// （`jarvis team list` 要展示每个智能体实际拿到哪些工具，
    /// 而工具集是 [`AgentFactory::build`] 算出来的，不是 `AgentSpec` 里
    /// 那份白名单原文 —— 白名单里可能有拼错的名字，被过滤掉了）。
    pub fn factory(&self) -> &Arc<AgentFactory> {
        &self.factory
    }

    /// 给主代理装好「团队能力」的**前置条件**：一个带 `delegate_task` 的编排器。
    ///
    /// # 为什么是静态构造函数而不是在 `new` 里改 `orchestrator`
    ///
    /// `Orchestrator` 的字段是私有的，`with_tools` / `with_tool_dispatcher`
    /// 都消费 `self`（链式 builder）。要往里加一个工具，只能在**构造它之前**
    /// 把工具表装配好。所以这里提供一条「告诉你怎么装」的构造函数：
    ///
    /// ```ignore
    /// let (orch, factory) = Supervisor::wire(
    ///     llm, exec, base_config, registry.clone(), base_tools, base_dispatcher,
    /// );
    /// let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));
    /// ```
    ///
    /// 返回 `(主代理的 Orchestrator, 工厂)`。两者共享 `LlmClient` / `TaskExecutor`
    /// / `Stats`，但工具表不同：主代理有 `delegate_task`，工厂造出来的一律没有。
    ///
    /// # `is_sub_agent: false` 的含义
    ///
    /// 主代理的 handler 是「可以委派」的那一份；每个智能体在
    /// [`AgentFactory::build`] 里拿不到任何 handler，所以它们连
    /// `DelegateHandler` 都没有 —— 这是双保险的第一层。
    /// 第二层（`is_sub_agent=true` 的拒绝分支）是给「有人手工装配了一个
    /// 带 handler 的子智能体」这种误配置兜底的。
    #[allow(clippy::too_many_arguments)]
    pub fn wire(
        llm: Arc<LlmClient>,
        executor: Arc<dyn TaskExecutor>,
        orch_config: OrchestratorConfig,
        registry: Arc<AgentRegistry>,
        base_tools: ToolRegistry,
        base_dispatcher: ToolDispatcher,
        stats: Stats,
    ) -> (Orchestrator, AgentFactory) {
        // 不带插件快照的形态：子 agent 不裁剪插件（继承主管全部）。
        //
        // 生产路径用 `wire_with_plugins` —— 这个只保留给测试与「不关心插件」
        // 的老调用方。
        Self::wire_with_plugins(
            llm,
            executor,
            orch_config,
            registry,
            base_tools,
            base_dispatcher,
            stats,
            PluginSet::empty(),
        )
    }

    /// 带主管插件快照的装配。子 agent 的插件集以它为基准裁剪。
    #[allow(clippy::too_many_arguments)]
    pub fn wire_with_plugins(
        llm: Arc<LlmClient>,
        executor: Arc<dyn TaskExecutor>,
        orch_config: OrchestratorConfig,
        registry: Arc<AgentRegistry>,
        base_tools: ToolRegistry,
        base_dispatcher: ToolDispatcher,
        stats: Stats,
        supervisor_plugins: PluginSet,
    ) -> (Orchestrator, AgentFactory) {
        let cfg = SupervisorConfig::default();
        let budget = Arc::new(DelegationBudget::new(cfg.max_delegations));

        // 工厂先建：它需要「主代理那份」dispatcher 来复用无状态 handler。
        // 注意这里传的是 **base**（不含 delegate_task），所以工厂不会
        // 顺手把委派能力传给智能体 —— 从数据流上就断了。
        //
        // 预算实例挂上去之后，`Supervisor` 与 `DelegateHandler` 看到的是同一份。
        let factory = AgentFactory::with_supervisor_plugins(
            llm.clone(),
            executor.clone(),
            base_dispatcher.clone(),
            stats.clone(),
            supervisor_plugins.clone(),
        )
        .with_budget(budget.clone());

        let handler = Arc::new(DelegateHandler::new(
            registry.clone(),
            Arc::new(
                AgentFactory::new(
                    llm.clone(),
                    executor.clone(),
                    base_dispatcher.clone(),
                    stats.clone(),
                )
                .with_budget(budget.clone()),
            ),
            budget.clone(),
            false, // 主代理不是子智能体 → 允许委派
        ));

        // 工具表：base + delegate_task
        let tools = base_tools;
        tools.register(delegate_tool_spec());

        let dispatcher = base_dispatcher.with(handler);

        let mut orch = Orchestrator::new(llm, executor, orch_config)
            .with_tools(tools)
            .with_tool_dispatcher(dispatcher)
            .with_stats(stats);

        // 智能体清单进提示词。空注册表时 `render_for_prompt` 返回空串，
        // `with_extra_system_prompt` 会直接跳过 —— 提示词逐字不变。
        orch = orch.with_extra_system_prompt(registry.render_for_prompt());

        (orch, factory)
    }

    /// 处理一轮用户输入。
    ///
    /// 流程：
    /// 1. 主代理 decide（带智能体清单的提示词）
    /// 2. 如果决定委派 → 逐个调 delegate_task
    /// 3. 收集结果 → 主代理 summarize → 回复用户
    ///
    /// # 第 1、3 步不是我们写的
    ///
    /// 它们就是 `Orchestrator::handle_turn` 的两头。我们不重写流水线，
    /// 只在中间那一小段（内部工具执行）让 `delegate_task` 落地。
    /// 这样「人格、记忆召回、降级、统计」全部零改动继承。
    ///
    /// # 为什么 `enable_delegation=false` 时直接转调
    ///
    /// 「退化」必须是真的退化：不注入清单、不跑预算、不读记录，
    /// 直接返回 `handle_turn_with_recall` 的结果并包一层空 `delegations`。
    /// 任何「先走新路径再发现没开」的写法都会引入行为差异。
    pub async fn handle_turn(&self, persona: &Persona, user_text: &str) -> Result<TeamOutcome> {
        self.handle_turn_with_items(persona, user_text, Vec::new()).await
    }

    /// 带「额外注入项」的版本（会话历史走这条）。
    ///
    /// 会话历史不属于「记忆召回」，但它要走同一条注入通路 ——
    /// 所以这里把 `extra_items` 透传给编排器，而不是在主代理这层自己拼提示词。
    pub async fn handle_turn_with_items(
        &self,
        persona: &Persona,
        user_text: &str,
        extra_items: Vec<crate::memory::MemoryItem>,
    ) -> Result<TeamOutcome> {
        self.handle_turn_with_items_and_ident(
            persona,
            user_text,
            extra_items,
            &crate::orchestrator::TurnIdentity::default(),
        )
        .await
    }

    /// 带身份信息的 [`Self::handle_turn_with_items`]。
    ///
    /// `ident` 原样透传给内部编排器 —— 团队路径的钩子 payload 必须与
    /// 单大脑路径同形，否则「按群屏蔽」在团队模式下会静默失效。
    pub async fn handle_turn_with_items_and_ident(
        &self,
        persona: &Persona,
        user_text: &str,
        extra_items: Vec<crate::memory::MemoryItem>,
        ident: &crate::orchestrator::TurnIdentity,
    ) -> Result<TeamOutcome> {
        let started = Instant::now();

        // 每轮开头重置预算。**必须在任何委派发生之前**，
        // 且必须在同一个 `&self` 上 —— 这是「单轮上限」的唯一定义点。
        self.budget.reset();
        self.announce_once();

        // 退化路径：完全走老流水线。
        if !self.config.enable_delegation || self.registry.is_empty() {
            let outcome = self
                .orchestrator
                .handle_turn_with_recall_and_items_with_ident(
                    persona, user_text, extra_items, ident,
                )
                .await?;
            return Ok(TeamOutcome {
                reply: outcome.reply,
                executed: outcome.executed,
                delegations: Vec::new(),
                trace: outcome.trace,
                total_elapsed_ms: started.elapsed().as_millis() as u64,
                task_id: outcome.task_id,
                decision: outcome.decision,
                transcription: outcome.transcription,
                // 退化路径没有委派，总用量就是主代理自己那一轮。
                usage: outcome.usage,
                // 静默标记必须原样带出 —— 见 `TeamOutcome::spoken` 的注释。
                spoken: outcome.spoken,
            });
        }

        // 正常路径：主代理的编排器里已经挂了 delegate_task handler，
        // 它会自己决定要不要调、调几次。我们这里只负责收结果。
        let outcome = self
            .orchestrator
            .handle_turn_with_recall_and_items_with_ident(
                persona, user_text, extra_items, ident,
            )
            .await?;

        let delegations = self.budget.drain();
        let total_elapsed_ms = started.elapsed().as_millis() as u64;

        if !delegations.is_empty() {
            let ok = delegations.iter().filter(|d| d.is_ok()).count();
            info!(
                count = delegations.len(),
                ok,
                failed = delegations.len() - ok,
                total_elapsed_ms,
                "本轮委派完成"
            );
        }

        // 总用量 = 主代理 + 每个子智能体。
        //
        // 顺序无关（都是加法），但这里的累加必须覆盖**全部**委派 ——
        // 包括失败的：失败的那次如果是超时，上游可能已经跑了并计费，
        // 只是我们没等到回复；但拿不到 `usage` 就只能记 0。
        let mut usage = outcome.usage;
        for d in &delegations {
            usage.add(&d.usage);
        }

        Ok(TeamOutcome {
            reply: outcome.reply,
            executed: outcome.executed,
            delegations,
            trace: outcome.trace,
            total_elapsed_ms,
            task_id: outcome.task_id,
            decision: outcome.decision,
            transcription: outcome.transcription,
            usage,
            spoken: outcome.spoken,
        })
    }

    /// 流式版的 [`Self::handle_turn_with_items`]。
    ///
    /// # 只有主代理的最终生成走流式
    ///
    /// 委派出去的子智能体**不流式**，这是刻意的：
    ///
    /// * 它们的输出是**给主代理的上下文**，不是给用户的话。用户不该看到
    ///   子智能体在内部自言自语；
    /// * 一次委派可能并发多个子智能体，把它们的增量混进同一个 sink，
    ///   用户会看到几段不同的话交错喷出来。
    ///
    /// 所以 sink 只接主代理那一次 `summarize`。子智能体的产出照旧通过
    /// `budget` 汇总成 `delegations`，最后随收尾帧一起交给前端。
    ///
    /// # 退化路径同样透传
    ///
    /// `enable_delegation == false` 或注册表为空时，整轮就是一次普通编排。
    /// 那条路径把 sink 直接交给编排器 —— 它是**最能**流式的一条，因为
    /// 中间没有任何委派开销。
    #[allow(clippy::too_many_arguments)]
    pub async fn handle_turn_with_items_streaming(
        &self,
        persona: &Persona,
        user_text: &str,
        extra_items: Vec<crate::memory::MemoryItem>,
        sink: &mut (dyn for<'a> FnMut(&'a str) + Send),
    ) -> Result<TeamOutcome> {
        self.handle_turn_with_items_streaming_and_ident(
            persona,
            user_text,
            extra_items,
            sink,
            &crate::orchestrator::TurnIdentity::default(),
        )
        .await
    }

    /// 带身份信息的 [`Self::handle_turn_with_items_streaming`]。
    pub async fn handle_turn_with_items_streaming_and_ident(
        &self,
        persona: &Persona,
        user_text: &str,
        extra_items: Vec<crate::memory::MemoryItem>,
        sink: &mut (dyn for<'a> FnMut(&'a str) + Send),
        ident: &crate::orchestrator::TurnIdentity,
    ) -> Result<TeamOutcome> {
        let started = Instant::now();

        self.budget.reset();
        self.announce_once();

        // 退化路径：与 `handle_turn_with_items` 逐字相同，只是多带 sink。
        if !self.config.enable_delegation || self.registry.is_empty() {
            let outcome = self
                .orchestrator
                .handle_turn_with_recall_and_items_streaming_with_ident(
                    persona, user_text, extra_items, sink, ident,
                )
                .await?;
            return Ok(TeamOutcome {
                reply: outcome.reply,
                executed: outcome.executed,
                delegations: Vec::new(),
                trace: outcome.trace,
                total_elapsed_ms: started.elapsed().as_millis() as u64,
                task_id: outcome.task_id,
                decision: outcome.decision,
                transcription: outcome.transcription,
                usage: outcome.usage,
                spoken: outcome.spoken,
            });
        }

        // 正常路径：主代理自己决定要不要委派。它的最终生成走流式。
        let outcome = self
            .orchestrator
            .handle_turn_with_recall_and_items_streaming_with_ident(
                persona, user_text, extra_items, sink, ident,
            )
            .await?;

        let delegations = self.budget.drain();
        let total_elapsed_ms = started.elapsed().as_millis() as u64;

        if !delegations.is_empty() {
            let ok = delegations.iter().filter(|d| d.is_ok()).count();
            info!(
                count = delegations.len(),
                ok,
                failed = delegations.len() - ok,
                total_elapsed_ms,
                "本轮委派完成（流式）"
            );
        }

        let mut usage = outcome.usage;
        for d in &delegations {
            usage.add(&d.usage);
        }

        Ok(TeamOutcome {
            reply: outcome.reply,
            executed: outcome.executed,
            delegations,
            trace: outcome.trace,
            total_elapsed_ms,
            task_id: outcome.task_id,
            decision: outcome.decision,
            transcription: outcome.transcription,
            usage,
            spoken: outcome.spoken,
        })
    }

    /// 带媒体的版本：先让主代理自己的编排器转写音频，再走团队逻辑。
    ///
    /// # 为什么转写放在主管这一层，而不是交给智能体
    ///
    /// 转写是**会话级**能力（一个 `SttRouter`、一套降级策略），
    /// 而智能体是「按任务临时造的」。让智能体各自转写意味着：
    /// 一次委派里出现两段音频就要转两遍，且失败语义各自不同。
    ///
    /// 所以流程是：主代理转写 → 得到文本 → 用它做分诊 → 委派时只传文本。
    /// 语音在进入团队之前就已经变成文字了。
    pub async fn handle_turn_with_media(
        &self,
        persona: &Persona,
        input: crate::orchestrator::TurnInput,
    ) -> Result<TeamOutcome> {
        // 复用编排器自己的解析（含「没配 STT 就明确报错」的语义）。
        let (user_text, info) = self.orchestrator.resolve_turn_input(input).await?;
        let mut out = self.handle_turn(persona, &user_text).await?;
        out.transcription = info;
        Ok(out)
    }

    /// 把输入解析成「这一轮真正要处理的文本」（有音频才真的转写）。
    ///
    /// 转发到主代理自己的编排器：STT 路由挂在它身上，接口在那里已经定义好了
    /// （含「没配 STT 就明确报错」的语义）。主管不该复制一份。
    pub async fn resolve_turn_input(
        &self,
        input: crate::orchestrator::TurnInput,
    ) -> Result<(String, Option<crate::orchestrator::TranscriptionInfo>)> {
        self.orchestrator.resolve_turn_input(input).await
    }

    /// 第一次跑的时候打印一次团队清单。
    ///
    /// 为什么不在 `new` 里打：`new` 可能发生在 `doctor` / 测试里，
    /// 而那些场景不需要「服务已就绪」的叙事。放在第一次真正处理请求时，
    /// 日志时间线才对得上（「服务起来了 → 来了第一条消息 → 团队是这样」）。
    fn announce_once(&self) {        if self.announced.swap(true, Ordering::SeqCst) {
            return;
        }
        let agents: Vec<String> = self
            .registry
            .list()
            .into_iter()
            .map(|a| format!("{}（{}）", a.id, a.name))
            .collect();
        info!(
            agents = ?agents,
            max_delegations = self.config.max_delegations,
            "团队能力已启用"
        );
    }
}

impl std::fmt::Debug for Supervisor {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Supervisor")
            .field("config", &self.config)
            .field("registry", &self.registry)
            .finish_non_exhaustive()
    }
}

// ---------------------------------------------------------------------------
// 结果
// ---------------------------------------------------------------------------

/// 一轮团队对话的结果。
#[derive(Debug, Clone)]
pub struct TeamOutcome {
    /// 对用户的最终回复
    pub reply: String,
    /// 主代理自己有没有走执行部
    pub executed: bool,
    /// 本轮所有委派记录（空 = 没委派）
    ///
    /// 顺序 = 实际执行顺序。串行分发让这个顺序成为事实，而不是「大概」。
    pub delegations: Vec<DelegationResult>,
    /// 主代理的 trace（不含智能体的）
    ///
    /// 为什么不含：智能体的 trace 属于它自己那一轮，混进来会让
    /// 「主代理跑了什么」无法回答。要追智能体的执行，看 `delegations[i].executed`
    /// 与它自己的日志（`agent=` 字段）。
    pub trace: ExecutionTrace,
    pub total_elapsed_ms: u64,
    /// 主代理这一轮的执行部任务 id（没走执行部为 `None`）。
    ///
    /// # 为什么这几个字段在这里
    ///
    /// 会话层要往历史里 `push(Turn::new(user, reply, executed))`，
    /// HTTP 层要回 `task_id` 与 `transcription`。若 `TeamOutcome` 不带它们，
    /// 那条唯一的替代方案是「让会话层再调一次编排器拿这些值」——
    /// 那等于把同一轮对话跑两遍。
    pub task_id: Option<String>,
    /// 主代理的意图判断（观测用）。
    pub decision: crate::orchestrator::IntentDecision,
    /// 语音转写信息（纯文本轮为 `None`）。
    pub transcription: Option<crate::orchestrator::TranscriptionInfo>,
    /// 本轮团队总用量 = 主代理自己那一轮 + 全部子智能体各自那一轮。
    ///
    /// # 为什么必须在主管这一层汇总
    ///
    /// 主代理的 `TurnOutcome.usage` 只含它自己 `decide + summarize` 的两次调用。
    /// 每个被委派的智能体是独立的 `Orchestrator`，用量落在它自己的
    /// `TurnOutcome` 里，随 `DelegationResult::usage` 回到主管手中。
    /// 主管把两者相加，才是「这一轮团队对话真实花掉多少 token」。
    ///
    /// 漏掉这一步的后果：团队路径（最贵的那条）在 OpenAI 响应的 `usage`
    /// 里只报主代理那一点点，客户端按此计费会严重少收。
    pub usage: crate::stats::LlmUsage,
    /// 这一轮有没有把话说出去。
    ///
    /// # 为什么它必须穿过主管
    ///
    /// 主代理的编排器可能被 `on_llm_response` 要求静默。那条路径返回
    /// `spoken: false`，主管若丢掉这个标记，`into_turn_outcome()` 就会
    /// 把它当成正常轮次 —— 表现是「静默插件在团队模式下失效」，
    /// 而团队模式恰恰是最需要静默的场景（多智能体，插话噪音更大）。
    ///
    /// 默认 `true`，与 [`crate::orchestrator::TurnOutcome::spoken`] 一致。
    pub spoken: bool,
}

impl Default for TeamOutcome {
    fn default() -> Self {
        Self {
            reply: String::new(),
            executed: false,
            delegations: Vec::new(),
            trace: ExecutionTrace::default(),
            total_elapsed_ms: 0,
            task_id: None,
            decision: crate::orchestrator::IntentDecision {
                needs_execution: false,
                direct_reply: String::new(),
                annotation: String::new(),
                constraints: Vec::new(),
                context: String::new(),
                estimated_seconds: 0,
                reasoning: String::new(),
                tool_calls: Vec::new(),
            },
            transcription: None,
            usage: crate::stats::LlmUsage::default(),
            spoken: true,
        }
    }
}

impl TeamOutcome {
    /// 转成会话层认识的 [`crate::orchestrator::TurnOutcome`]。
    ///
    /// 委派记录**不带走** —— `TurnOutcome` 是「一轮对话」的通用形状，
    /// 加一个 `delegations` 字段会让所有非团队路径都被迫认识这个概念。
    /// 需要委派明细的调用方（HTTP 响应）直接读 `TeamOutcome`。
    pub fn into_turn_outcome(self) -> crate::orchestrator::TurnOutcome {
        crate::orchestrator::TurnOutcome {
            reply: self.reply,
            executed: self.executed,
            task_id: self.task_id,
            trace: self.trace,
            decision: self.decision,
            transcription: self.transcription,
            // 已经是「主代理 + 全部子智能体」的累计值（在 `handle_turn_with_items`
            // 里加完），这里原样带走，不再二次累加。
            usage: self.usage,
            // 团队路径的静默语义由主代理的编排器决定（它返回什么就是什么）：
            // `TeamOutcome` 不带 `spoken` 字段，因为主管**没有能力**让它更静默
            // —— 它已经把编排器的结果原样带出来了。这里恒 `true` 会丢掉
            // 「主代理被静默」这个事实，所以改由 `reply` 是否为空 + 编排器
            // 的 outcome 决定：见下方 `spoken` 的推导。
            spoken: self.spoken,
        }
    }

    /// 本轮有没有发生过委派。
    pub fn delegated(&self) -> bool {
        !self.delegations.is_empty()
    }

    /// 把委派记录渲染成「给主代理看的」一段文本。
    ///
    /// 这个函数属于**诊断**而不是**汇报**：主代理看的是
    /// `delegations` 字段（结构化），这里的文本用于日志与 CLI 展示。
    pub fn render_delegations(&self) -> String {
        if self.delegations.is_empty() {
            return String::new();
        }
        let mut s = String::new();
        for (i, d) in self.delegations.iter().enumerate() {
            s.push_str(&format!(
                "{}. {}：{}（{} ms）\n",
                i + 1,
                d.agent_id,
                if d.is_ok() { "成功" } else { "失败" },
                d.elapsed_ms
            ));
            if let Some(e) = &d.error {
                s.push_str(&format!("   原因：{e}\n"));
            }
        }
        s
    }
}

// ---------------------------------------------------------------------------
// 单测用的共享件
// ---------------------------------------------------------------------------

/// 给测试与装配方用：把内置智能体按「配置覆盖」变形。
///
/// 配置只能改 enabled / max_turns / timeout —— 这个函数就是那条约束的落点：
/// 它拿到的 `spec` 来自 [`builtin_agent_specs`]（描述与 prompt 写死），
/// 只允许覆盖三个字段。
pub fn apply_agent_override(
    mut spec: AgentSpec,
    max_turns: Option<usize>,
    timeout_secs: Option<u64>,
) -> AgentSpec {
    if let Some(n) = max_turns {
        spec.max_turns = n.max(1);
    }
    if let Some(s) = timeout_secs {
        spec.timeout = Duration::from_secs(s.max(1));
    }
    spec
}

/// 按 id 取内置定义。
pub fn builtin_spec(id: &str) -> Option<AgentSpec> {
    builtin_agent_specs().into_iter().find(|a| a.id == id)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::memory::MemoryItem;
    use crate::orchestrator::{FallbackPolicy, IntentDecision};
    use crate::tools_exec::{InternalToolHandler, ToolOutcome};
    use jarvis_proto::{Ack, Frame, TaskRequest};
    use std::sync::atomic::AtomicUsize;
    use std::sync::Mutex;
    use tokio::sync::broadcast;

    // ------------------------------------------------------------------
    // 测试替身
    // ------------------------------------------------------------------

    /// 假执行部：接受一切，收到就回 `done`。
    struct MockExecutor {
        submitted: Mutex<Vec<TaskRequest>>,
        sender: Mutex<Option<broadcast::Sender<Frame>>>,
    }

    impl MockExecutor {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                submitted: Mutex::new(Vec::new()),
                sender: Mutex::new(None),
            })
        }

        /// 已提交的任务（诊断用；`trace_one_delegation` 打印不了它就算了）。
        #[allow(dead_code)]
        fn submitted(&self) -> Vec<TaskRequest> {
            self.submitted
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .clone()
        }
    }

    #[async_trait::async_trait]
    impl TaskExecutor for MockExecutor {
        async fn submit(&self, task: TaskRequest) -> Result<Ack> {
            let (tx, _) = broadcast::channel(16);
            // 先回 done 再返回：`handle_turn` 会先 subscribe 再 submit，
            // 这里发送时订阅者已经在了。
            let _ = tx.send(Frame::Done(jarvis_proto::DoneReport {
                task_id: task.task_id.clone(),
                ok: true,
                summary: String::new(),
                artifacts: Vec::new(),
                error: String::new(),
                elapsed_ms: 1,
            }));
            *self.sender.lock().unwrap_or_else(|e| e.into_inner()) = Some(tx);
            self.submitted
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .push(task.clone());
            Ok(Ack {
                task_id: task.task_id,
                accepted: true,
                estimated_seconds: 1,
                reason: String::new(),
            })
        }

        async fn cancel(&self, _task_id: &str) -> Result<()> {
            Ok(())
        }

        fn subscribe(&self, _task_id: &str) -> broadcast::Receiver<Frame> {
            match self.sender.lock().unwrap_or_else(|e| e.into_inner()).as_ref() {
                Some(tx) => tx.subscribe(),
                None => {
                    let (tx, rx) = broadcast::channel(16);
                    // 泄漏一个 sender 让 receiver 不会立刻关闭。
                    std::mem::forget(tx);
                    rx
                }
            }
        }
    }

    /// 极小的 OpenAI 兼容桩：按请求次序返回预设 content，并**记录请求体**。
    ///
    /// 记录请求体是这个桩存在的核心价值：断言「reply 等于预设字符串」
    /// 只是在测 mock 会照抄，什么都验证不了。真正要验证的是
    /// 「模型收到了什么提示词」—— 那只能看 body。
    struct MockLlm {
        base_url: String,
        calls: Arc<AtomicUsize>,
        bodies: Arc<Mutex<Vec<String>>>,
    }

    impl MockLlm {
        async fn start(bodies: Vec<String>) -> Self {
            Self::start_with_usage(bodies, None).await
        }

        /// 同上，但每次响应都带上固定的 `usage`。
        ///
        /// 用于验证「团队路径的总用量 = 主代理 + 每个子智能体」这条链路：
        /// 每个智能体的一次调用都会带回这份固定用量，
        /// 所以最终总数应当等于「固定值 × 实际调用次数」。
        async fn start_with_usage(
            bodies: Vec<String>,
            usage: Option<crate::stats::LlmUsage>,
        ) -> Self {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
                .await
                .expect("绑定回环端口");
            let addr = listener.local_addr().expect("取本地地址");
            let calls = Arc::new(AtomicUsize::new(0));
            let counter = calls.clone();
            let recorded: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
            let recorder = recorded.clone();

            tokio::spawn(async move {
                loop {
                    let Ok((mut sock, _)) = listener.accept().await else {
                        return;
                    };
                    let idx = counter.fetch_add(1, Ordering::SeqCst);
                    let content = bodies
                        .get(idx)
                        .or_else(|| bodies.last())
                        .cloned()
                        .unwrap_or_default();
                    let recorder = recorder.clone();
                    let usage = usage;

                    tokio::spawn(async move {
                        use tokio::io::{AsyncReadExt, AsyncWriteExt};
                        // 读**完整请求**（头 + body）：决策部的请求体里有提示词，
                        // 而提示词正是要断言的东西。按 Content-Length 精确读，
                        // 读一次 8KB 在长提示词下会截断。
                        let mut raw: Vec<u8> = Vec::new();
                        let mut chunk = [0u8; 4096];
                        loop {
                            match sock.read(&mut chunk).await {
                                Ok(0) => break,
                                Ok(n) => {
                                    raw.extend_from_slice(&chunk[..n]);
                                    // 头读完了吗？读完了再看 body 够不够
                                    if let Some(pos) = find_subslice(&raw, b"\r\n\r\n") {
                                        let head = String::from_utf8_lossy(&raw[..pos]).to_string();
                                        let want = content_length(&head);
                                        let have = raw.len() - (pos + 4);
                                        if have >= want {
                                            break;
                                        }
                                    }
                                }
                                Err(_) => break,
                            }
                        }
                        if let Some(pos) = find_subslice(&raw, b"\r\n\r\n") {
                            recorder
                                .lock()
                                .unwrap_or_else(|e| e.into_inner())
                                .push(String::from_utf8_lossy(&raw[pos + 4..]).to_string());
                        }

                        let mut body = serde_json::json!({
                            "choices": [{
                                "message": {"role": "assistant", "content": content},
                                "finish_reason": "stop"
                            }]
                        });
                        // 只有测试显式给了 usage 才写这个键 ——
                        // `start` 因此仍然覆盖「上游不返回 usage」那条路径。
                        if let Some(u) = usage {
                            let mut obj = serde_json::json!({
                                "prompt_tokens": u.prompt_tokens,
                                "completion_tokens": u.completion_tokens,
                                "total_tokens": u.total(),
                            });
                            if u.reasoning_tokens > 0 {
                                obj["completion_tokens_details"] =
                                    serde_json::json!({"reasoning_tokens": u.reasoning_tokens});
                            }
                            if u.cache_hit_tokens > 0 {
                                obj["prompt_tokens_details"] =
                                    serde_json::json!({"cached_tokens": u.cache_hit_tokens});
                            }
                            body["usage"] = obj;
                        }
                        let body = body.to_string();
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
                calls,
                bodies: recorded,
            }
        }

        fn client(&self) -> Arc<LlmClient> {
            Arc::new(
                LlmClient::new(&self.base_url, "", "mock")
                    .expect("配置合法")
                    .with_max_retries(0),
            )
        }

        fn calls(&self) -> usize {
            self.calls.load(Ordering::SeqCst)
        }

        /// 按请求次序的请求体列表。
        fn request_bodies(&self) -> Vec<String> {
            self.bodies
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .clone()
        }
    }

    /// 子串查找（避免为一行功能引入新依赖）。
    fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
        if needle.is_empty() || haystack.len() < needle.len() {
            return None;
        }
        haystack
            .windows(needle.len())
            .position(|w| w == needle)
    }

    /// 从请求头里取 `Content-Length`。缺失时返回 0（读不到 body 就只读头）。
    fn content_length(head: &str) -> usize {
        for line in head.split("\r\n") {
            if let Some(rest) = line.strip_prefix("content-length:") {
                return rest.trim().parse().unwrap_or(0);
            }
            // 头名大小写不敏感
            let lower = line.to_ascii_lowercase();
            if let Some(rest) = lower.strip_prefix("content-length:") {
                return rest.trim().parse().unwrap_or(0);
            }
        }
        0
    }

    /// 一个永远认领固定名字的 handler（用来验证白名单筛选）。
    struct EchoHandler {
        names: Vec<&'static str>,
        counter: Arc<AtomicUsize>,
    }

    #[async_trait::async_trait]
    impl InternalToolHandler for EchoHandler {
        async fn handle(&self, call: &crate::tools::ToolCall) -> ToolOutcome {
            self.counter.fetch_add(1, Ordering::SeqCst);
            ToolOutcome::Text(format!("echo:{}", call.tool))
        }

        fn handles(&self) -> &[&str] {
            &self.names
        }
    }

    fn persona() -> Persona {
        Persona::new("我是 jarvis。")
    }

    fn orch_cfg() -> OrchestratorConfig {
        let mut c = OrchestratorConfig::default();
        c.on_decide_failure = FallbackPolicy::RuleBased;
        c.on_summarize_failure = FallbackPolicy::RuleBased;
        c
    }

    fn decision_json(direct_reply: &str, tool_calls: &str) -> String {
        format!(
            r#"{{"needs_execution":false,"direct_reply":"{}","annotation":"","constraints":[],"context":"","estimated_seconds":0,"reasoning":"test","tool_calls":{}}}"#,
            direct_reply, tool_calls
        )
    }

    fn delegation_call(agent: &str, task: &str) -> String {
        format!(
            r#"[{{"tool":"delegate_task","args":{{"agent":"{}","task":"{}"}}}}]"#,
            agent, task
        )
    }

    // ------------------------------------------------------------------
    // 5) 工厂造出的 Orchestrator 没有 delegate_task（防递归核心断言）
    // ------------------------------------------------------------------

    #[test]
    fn factory_built_orchestrator_has_no_delegate_tool() {
        let rt = tokio::runtime::Runtime::new().unwrap();
        let _g = rt.enter();

        let llm = Arc::new(LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let exec = MockExecutor::new();
        let factory = AgentFactory::new(
            llm,
            exec as Arc<dyn TaskExecutor>,
            ToolDispatcher::new(),
            Stats::new(),
        );

        let spec = builtin_spec("coder").unwrap();
        let orch = factory.build(&spec);

        assert!(
            orch.tools().get(DELEGATE_TOOL).is_none(),
            "防递归第一层：智能体的工具表里不能有 delegate_task"
        );
        assert!(
            !orch.tool_dispatcher().handles(DELEGATE_TOOL),
            "防递归第一层：智能体的分发器里不能有 delegate_task handler"
        );
    }

    #[test]
    fn factory_strips_delegate_tool_even_if_whitelisted() {
        let rt = tokio::runtime::Runtime::new().unwrap();
        let _g = rt.enter();

        let llm = Arc::new(LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let exec = MockExecutor::new();
        let factory = AgentFactory::new(
            llm,
            exec as Arc<dyn TaskExecutor>,
            ToolDispatcher::new(),
            Stats::new(),
        );

        // 故意把一个会委派的智能体写成白名单里带 delegate_task
        let spec = AgentSpec::new("bad", "坏智能体", "测试", "你是测试。")
            .with_tools([DELEGATE_TOOL, "run_command"]);
        let orch = factory.build(&spec);

        assert!(
            orch.tools().get(DELEGATE_TOOL).is_none(),
            "即使写进白名单也必须被剥离"
        );
        assert!(
            orch.tools().get("run_command").is_some(),
            "正常工具应保留"
        );
    }

    // ------------------------------------------------------------------
    // 6) 不同 spec 造出的实例工具集不同
    // ------------------------------------------------------------------

    #[test]
    fn different_specs_get_different_tool_sets() {
        let rt = tokio::runtime::Runtime::new().unwrap();
        let _g = rt.enter();

        let llm = Arc::new(LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let exec = MockExecutor::new();
        let factory = AgentFactory::new(
            llm,
            exec as Arc<dyn TaskExecutor>,
            ToolDispatcher::new(),
            Stats::new(),
        );

        let coder = factory.build(&builtin_spec("coder").unwrap());
        let researcher = factory.build(&builtin_spec("researcher").unwrap());

        assert!(coder.tools().get("run_command").is_some(), "coder 要有执行工具");
        assert!(
            researcher.tools().get("run_command").is_none(),
            "researcher 不该有执行工具"
        );
        assert!(
            researcher.tools().get("fetch_url").is_some(),
            "researcher 要有抓网页"
        );

        let coder_set: Vec<String> = coder.tools().list().into_iter().map(|t| t.name).collect();
        let res_set: Vec<String> = researcher
            .tools()
            .list()
            .into_iter()
            .map(|t| t.name)
            .collect();
        assert_ne!(coder_set, res_set, "两个智能体的工具集必须不同");
    }

    /// 可选工具（`web_search`）要按「主代理有没有装配」决定是否下发。
    ///
    /// # 为什么这条值得单独测
    ///
    /// `web_search` 不在 `with_builtins()` 里 —— 它只在配了 key 时才被注册。
    /// 所以智能体白名单里的这个名字有**两种**合法结果：
    ///
    /// * 主代理装了 handler → 智能体拿得到（这是「研究员能搜索」）；
    /// * 主代理没装 → 智能体拿不到（否则它会反复调一个必然失败的工具，
    ///   而白名单里明明写着有 —— 那种「配了却没有」最难排查）。
    ///
    /// 两个方向都断言，因为漏掉任何一个方向都会静默退化。
    #[test]
    fn optional_web_search_follows_main_agent_wiring() {
        let rt = tokio::runtime::Runtime::new().unwrap();
        let _g = rt.enter();

        let llm = Arc::new(LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let spec = builtin_spec("researcher").unwrap();
        assert!(
            spec.tools.iter().any(|t| t == crate::tools_web::TOOL_NAME),
            "前提：研究员的默认白名单里应含 web_search"
        );

        // 方向一：主代理没装 handler → 智能体也拿不到。
        let bare = AgentFactory::new(
            llm.clone(),
            MockExecutor::new() as Arc<dyn TaskExecutor>,
            ToolDispatcher::new(),
            Stats::new(),
        );
        let orch = bare.build(&spec);
        assert!(
            orch.tools().get(crate::tools_web::TOOL_NAME).is_none(),
            "主代理没装配搜索时，智能体不该看见这个工具"
        );

        // 方向二：主代理装了 handler → 智能体拿得到，且定义与主代理同源。
        let client = Arc::new(crate::tools_web::WebSearchClient::new(
            crate::tools_web::WebSearchConfig {
                providers: vec!["tavily".to_string()],
                ..Default::default()
            },
        ));
        let dispatcher = ToolDispatcher::new()
            .with(Arc::new(crate::tools_web::WebSearchToolHandler::new(client)));
        let wired = AgentFactory::new(
            llm,
            MockExecutor::new() as Arc<dyn TaskExecutor>,
            dispatcher,
            Stats::new(),
        );
        let orch = wired.build(&spec);
        let got = orch
            .tools()
            .get(crate::tools_web::TOOL_NAME)
            .expect("主代理装配了搜索，研究员就该有 web_search");
        assert_eq!(
            got.description,
            crate::tools::ToolRegistry::web_search_spec().description,
            "描述必须与主代理同源（否则两边提示词会漂移）"
        );
        assert_eq!(got.kind, crate::tools::ToolKind::Internal);
    }

    #[test]
    fn empty_whitelist_means_no_tools() {
        let rt = tokio::runtime::Runtime::new().unwrap();
        let _g = rt.enter();

        let llm = Arc::new(LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let exec = MockExecutor::new();
        let factory = AgentFactory::new(
            llm,
            exec as Arc<dyn TaskExecutor>,
            ToolDispatcher::new(),
            Stats::new(),
        );

        let spec = AgentSpec::new("bare", "裸智能体", "d", "p");
        let orch = factory.build(&spec);
        assert!(orch.tools().is_empty(), "空白名单 = 不给任何工具");
    }

    // ------------------------------------------------------------------
    // 10) enable_delegation=false 退化成普通 handle_turn
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn disabled_delegation_degrades_to_plain_turn() {
        let llm = MockLlm::start(vec![decision_json("直接答", "[]")]).await;
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );

        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory))
            .with_config(SupervisorConfig::disabled());

        let out = sup.handle_turn(&persona(), "你好").await.unwrap();
        assert_eq!(out.reply, "直接答");
        assert!(out.delegations.is_empty(), "关掉委派后不该有记录");
        assert!(!out.delegated());
        assert_eq!(llm.calls(), 1, "退化路径只应调一次 LLM（decide）");
    }

    // ------------------------------------------------------------------
    // 11) 主代理决定不委派 → delegations 为空
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn no_delegation_decision_leaves_empty_log() {
        let llm = MockLlm::start(vec![decision_json("不委派，我自己答", "[]")]).await;
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));

        let out = sup.handle_turn(&persona(), "1+1 等于几").await.unwrap();
        assert_eq!(out.reply, "不委派，我自己答");
        assert!(out.delegations.is_empty());
        assert_eq!(llm.calls(), 1);
    }

    // ------------------------------------------------------------------
    // 12) 委派一次 → delegations 有一条，reply 是汇总结果
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn single_delegation_is_recorded_and_summarized() {
        // 调用顺序：1) 主代理 decide  → 2) coder 的 decide（它也要 decide）
        //           3) coder 的 summarize（decide 说不用执行但有 direct_reply 时不会走 summarize）
        //           4) 主代理 summarize_internal
        //
        // 为了可预测，让 coder 的 decide 直接给 direct_reply，
        // 这样 coder 只花一次调用。
        let llm = MockLlm::start(vec![
            decision_json("", &delegation_call("coder", "修 bug")),
            decision_json("改好了", "[]"),
            "汇总：coder 已经修好了那个 bug".to_string(),
        ])
        .await;

        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));

        let out = sup.handle_turn(&persona(), "帮我修那个 bug").await.unwrap();

        assert_eq!(out.delegations.len(), 1, "应有一条委派记录");
        assert_eq!(out.delegations[0].agent_id, "coder");
        assert_eq!(out.delegations[0].task, "修 bug");
        assert!(out.delegations[0].is_ok(), "coder 应成功");
        assert_eq!(out.delegations[0].output, "改好了");
        assert!(
            out.reply.contains("汇总"),
            "reply 应是主代理的汇总结果: {}",
            out.reply
        );
        assert!(out.delegated());
    }

    // ------------------------------------------------------------------
    // 12b) 用例 7：团队路径的总用量 = 主代理 + 每个子智能体
    // ------------------------------------------------------------------

    /// 委派路径下 `TeamOutcome.usage` 必须把子智能体的用量算进去。
    ///
    /// # 为什么这条是最容易漏的
    ///
    /// 每个被委派的智能体是一个**独立的 `Orchestrator`**，它自己调
    /// `decide` / `summarize`，用量落在它自己的 `TurnOutcome.usage` 里。
    /// 主代理的 `TurnOutcome.usage` 只含主代理那两次。
    ///
    /// 如果不在委派出口把子智能体的用量带回来累加，OpenAI 响应里的
    /// `usage` 就只报主代理那一份 —— 而团队路径往往是最贵的，
    /// 客户端按此计费会严重少收。
    ///
    /// 调用顺序（与上一条一致）：主代理 decide → coder decide → 主代理 summarize_internal。
    /// 每次上游都回同一份固定用量，所以总数 = 固定值 × 3。
    #[tokio::test]
    async fn team_usage_sums_supervisor_and_agents() {
        let per_call = crate::stats::LlmUsage {
            prompt_tokens: 10,
            completion_tokens: 5,
            reasoning_tokens: 0,
            cache_hit_tokens: 0,
        };
        let llm = MockLlm::start_with_usage(
            vec![
                decision_json("", &delegation_call("coder", "修 bug")),
                decision_json("改好了", "[]"),
                "汇总：coder 已经修好了那个 bug".to_string(),
            ],
            Some(per_call),
        )
        .await;

        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));

        let out = sup.handle_turn(&persona(), "帮我修那个 bug").await.unwrap();

        assert_eq!(llm.calls(), 3, "主代理 decide + coder decide + 主代理汇总");
        assert_eq!(out.delegations.len(), 1);
        assert_eq!(
            out.delegations[0].usage, per_call,
            "子智能体自己那一轮的用量必须带回主管（否则团队路径整体漏报）"
        );
        assert_eq!(
            out.usage.prompt_tokens, 30,
            "3 次调用 × 10；只报主代理会得到 20"
        );
        assert_eq!(out.usage.completion_tokens, 15, "3 次 × 5");
        assert_eq!(out.usage.total(), 45);
    }

    /// 退化路径（关掉委派）的总用量就是主代理自己那一轮，不许多加。
    #[tokio::test]
    async fn team_usage_in_degraded_path_is_supervisor_only() {
        let per_call = crate::stats::LlmUsage {
            prompt_tokens: 7,
            completion_tokens: 3,
            reasoning_tokens: 0,
            cache_hit_tokens: 0,
        };
        let llm =
            MockLlm::start_with_usage(vec![decision_json("直接答", "[]")], Some(per_call)).await;
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory))
            .with_config(SupervisorConfig::disabled());

        let out = sup.handle_turn(&persona(), "你好").await.unwrap();

        assert_eq!(llm.calls(), 1);
        assert!(out.delegations.is_empty());
        assert_eq!(out.usage.prompt_tokens, 7, "退化路径只算主代理那一次");
        assert_eq!(out.usage.completion_tokens, 3);
    }

    /// 失败的委派用量如实记 0（拿不到响应就没有真实计数）。
    ///
    /// 这条防的是「为了让总数看起来合理，给失败的那次补一个估算值」——
    /// 那是编数字，比报 0 危险得多。
    #[tokio::test]
    async fn failed_delegation_contributes_zero_usage() {
        let per_call = crate::stats::LlmUsage {
            prompt_tokens: 10,
            completion_tokens: 5,
            reasoning_tokens: 0,
            cache_hit_tokens: 0,
        };
        let llm = MockLlm::start_with_usage(
            vec![
                decision_json("", &delegation_call("coder", "修 bug")),
                // coder：说不用执行又不给回复 → 必失败
                decision_json("", "[]"),
                "汇总".to_string(),
            ],
            Some(per_call),
        )
        .await;
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));

        let out = sup.handle_turn(&persona(), "帮我修那个 bug").await.unwrap();

        assert_eq!(out.delegations.len(), 1);
        assert!(!out.delegations[0].is_ok(), "coder 应当失败");
        assert_eq!(
            out.delegations[0].usage,
            crate::stats::LlmUsage::default(),
            "失败委派的用量如实 0，不许估算"
        );
        // 主代理这一轮仍会有它自己的用量（decide 成功过），
        // 但 coder 失败意味着那次 decide 没有可用响应。
        // 这里只断言「失败方不贡献」，不锁死总数 —— 那属于主代理自己的事。
    }

    // ------------------------------------------------------------------
    // 13) 智能体失败 → 主代理如实报告
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn failed_agent_is_reported_not_faked() {
        // 让 coder 确定性地失败：给它一份「说不用执行、又不给回复」的决策。
        //
        // 为什么不用「超时 1ms」：`tokio::time::timeout` 先 poll future 再 poll
        // 定时器，`Duration::ZERO` 在单线程 runtime 下能否抢在第一次 Pending
        // 之前触发取决于调度顺序 —— 实测 `--test-threads=1` 下会翻转。
        // 而「空 direct_reply + needs_execution=false」是 `handle_turn` 里
        // 一条硬性的 `Err(BadResponse)`，与时间、调度、网络都无关。
        let llm = MockLlm::start(vec![
            // 主代理：委派 coder
            decision_json("", &delegation_call("coder", "修 bug")),
            // coder：语义非法的决策 → 必失败
            decision_json("", "[]"),
            // 主代理汇总
            "汇总：coder 那边没成".to_string(),
        ])
        .await;

        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));

        let out = sup.handle_turn(&persona(), "帮我修那个 bug").await.unwrap();

        assert_eq!(out.delegations.len(), 1);
        let d = &out.delegations[0];
        assert!(!d.is_ok(), "应记为失败: {d:?}");
        assert!(
            d.error.as_deref().unwrap_or("").contains("direct_reply"),
            "失败原因应原样带出内部错误: {d:?}"
        );
        assert!(d.output.is_empty(), "失败时不该有答案");
        // 主代理仍然给出回复（它拿到了「失败：…」的结果文本）
        assert!(!out.reply.trim().is_empty());
    }

    // ------------------------------------------------------------------
    // 14) 委派多个 → 按顺序执行
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn multiple_delegations_are_ordered() {
        // 主代理 decide 里给两个 tool_calls，顺序 = researcher → ops
        let two_calls = format!(
            r#"[{{"tool":"delegate_task","args":{{"agent":"researcher","task":"查一下"}}}},{{"tool":"delegate_task","args":{{"agent":"ops","task":"看状态"}}}}]"#
        );
        let llm = MockLlm::start(vec![
            decision_json("", &two_calls),
            // researcher 的 decide
            decision_json("查到了", "[]"),
            // ops 的 decide
            decision_json("状态正常", "[]"),
            // 主代理 summarize_internal
            "汇总：两件事都做了".to_string(),
        ])
        .await;

        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));

        let out = sup.handle_turn(&persona(), "查资料顺便看下状态").await.unwrap();

        assert_eq!(out.delegations.len(), 2, "应有两条记录");
        assert_eq!(out.delegations[0].agent_id, "researcher", "顺序必须忠实");
        assert_eq!(out.delegations[1].agent_id, "ops");
    }

    // ------------------------------------------------------------------
    // 8) / 9) 上限
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn delegations_beyond_limit_are_refused() {
        let four_calls = format!(
            r#"[{{"tool":"delegate_task","args":{{"agent":"coder","task":"t1"}}}},{{"tool":"delegate_task","args":{{"agent":"coder","task":"t2"}}}},{{"tool":"delegate_task","args":{{"agent":"coder","task":"t3"}}}},{{"tool":"delegate_task","args":{{"agent":"coder","task":"t4"}}}}]"#
        );
        let mut bodies = vec![decision_json("", &four_calls)];
        // 三次成功的 coder
        for _ in 0..3 {
            bodies.push(decision_json("ok", "[]"));
        }
        bodies.push("汇总".to_string());

        let llm = MockLlm::start(bodies).await;
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory))
            .with_config(SupervisorConfig {
                max_delegations: 3,
                enable_delegation: true,
            });

        let out = sup.handle_turn(&persona(), "四件事").await.unwrap();

        assert_eq!(out.delegations.len(), 3, "上限 3：第 4 次必须被拒绝");
        assert!(out.delegations.iter().all(|d| d.task != "t4"), "t4 不该执行");
    }

    // ------------------------------------------------------------------
    // 15) total_elapsed_ms 合理
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn total_elapsed_is_measured() {
        let llm = MockLlm::start(vec![decision_json("ok", "[]")]).await;
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));

        let out = sup.handle_turn(&persona(), "hi").await.unwrap();
        // 一次本地 HTTP 往返至少几毫秒，但绝不该到一分钟
        assert!(out.total_elapsed_ms < 60_000, "耗时不合理: {}", out.total_elapsed_ms);
    }

    // ------------------------------------------------------------------
    // 白名单筛选：内部 handler 只装名单内的
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn sub_dispatcher_only_keeps_whitelisted_handlers() {
        let llm = Arc::new(LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let exec = MockExecutor::new();
        let counter = Arc::new(AtomicUsize::new(0));
        let base = ToolDispatcher::new().with(Arc::new(EchoHandler {
            names: vec!["search_memory", "remember"],
            counter: counter.clone(),
        }));

        let factory = AgentFactory::new(
            llm,
            exec as Arc<dyn TaskExecutor>,
            base,
            Stats::new(),
        );

        // researcher 的白名单含 search_memory → 应保留；
        // coder 的白名单只有 run_command → 记忆 handler 不该进来。
        let researcher = factory.build(&builtin_spec("researcher").unwrap());
        assert!(researcher.tool_dispatcher().handles("search_memory"));
        assert!(!researcher.tool_dispatcher().handles("remember"), "白名单没写 remember");

        let coder = factory.build(&builtin_spec("coder").unwrap());
        assert!(!coder.tool_dispatcher().handles("search_memory"));
    }

    #[tokio::test]
    async fn sub_dispatcher_never_carries_delegate_handler() {
        let llm = Arc::new(LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        // 主代理的分发器里**有** delegate_task
        let (orch, factory) = Supervisor::wire(
            llm.clone(),
            exec.clone() as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        assert!(
            orch.tool_dispatcher().handles(DELEGATE_TOOL),
            "主代理必须能委派"
        );

        // 工厂造出来的一个都不能有
        for id in ["coder", "researcher", "ops"] {
            let a = factory.build(&registry.get(id).unwrap());
            assert!(
                !a.tool_dispatcher().handles(DELEGATE_TOOL),
                "{id} 不能有委派 handler"
            );
        }
    }

    // ------------------------------------------------------------------
    // 16) 端到端：主代理决定委派 coder → coder 真的跑了 → 结果回到主代理
    // ------------------------------------------------------------------

    /// 这个测试与 12 的区别：12 只断言「有记录、回复是汇总」，
    /// 这个断言**调用链的每一跳都真的发生了**：
    ///
    /// - mock LLM 的 calls() 计数 = 3（主代理 decide / coder decide / 主代理 summarize）
    /// - coder 拿到的 user_text 里含委派任务原文
    /// - 主代理 summarize 那次请求的 body 里含 coder 的输出原文
    ///
    /// 第 3 条是关键：只断言 `reply` 等于 mock 返回的字符串，
    /// 等于在测「mock 会照抄」，什么都没验证。必须看**请求体**。
    #[tokio::test]
    async fn end_to_end_delegation_reaches_agent_and_returns() {
        let llm = MockLlm::start(vec![
            decision_json("", &delegation_call("coder", "把 add 的边界修好")),
            decision_json("已修好 add 的溢出边界", "[]"),
            "汇总：coder 修好了 add 的边界".to_string(),
        ])
        .await;

        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));

        let out = sup.handle_turn(&persona(), "帮我修一下 add 函数").await.unwrap();

        // 1) 调用次数：主代理 decide → coder decide → 主代理 summarize_internal
        assert_eq!(
            llm.calls(),
            3,
            "应恰好三次 LLM 调用（decide / coder / summarize），实际 body: {:?}",
            llm.request_bodies()
        );

        // 2) coder 收到的任务原文字面出现（第 2 次请求是 coder 的 decide）
        let bodies = llm.request_bodies();
        assert!(
            bodies[1].contains("把 add 的边界修好"),
            "coder 的请求里必须有委派任务原文: {}",
            bodies[1]
        );

        // 3) 主代理汇总时拿到了 coder 的输出
        assert!(
            bodies[2].contains("已修好 add 的溢出边界"),
            "汇总请求里必须有 coder 的输出: {}",
            bodies[2]
        );

        // 4) 记录与回复
        assert_eq!(out.delegations.len(), 1);
        assert_eq!(out.delegations[0].agent_id, "coder");
        assert_eq!(out.delegations[0].output, "已修好 add 的溢出边界");
        assert_eq!(out.reply, "汇总：coder 修好了 add 的边界");
    }

    /// 主代理的提示词里必须出现【可用智能体】与每个智能体的 description。
    ///
    /// 这是「主代理怎么知道该委派给谁」的**唯一**机制 ——
    /// 若这段没进请求体，模型只能靠 id 猜，分诊质量会崩。
    #[tokio::test]
    async fn supervisor_prompt_carries_agent_catalog() {
        let llm = MockLlm::start(vec![decision_json("ok", "[]")]).await;
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));

        sup.handle_turn(&persona(), "hi").await.unwrap();

        let body = llm.request_bodies().join("\n");
        assert!(body.contains("【可用智能体】"), "提示词里必须有智能体清单一节");
        assert!(body.contains("coder"));
        assert!(body.contains("researcher"));
        assert!(body.contains("ops"));
        assert!(
            body.contains("需要写代码、改文件、重构、修 bug 时找它"),
            "description 必须进提示词（分诊依据）: {body}"
        );
        assert!(body.contains("delegate_task"), "工具清单里必须有委派工具");
    }

    // ------------------------------------------------------------------
    // 委派只发生在「主代理」这一层：智能体自己的请求体里没有委派能力
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn agent_request_has_no_delegate_tool_in_prompt() {
        let llm = MockLlm::start(vec![
            decision_json("", &delegation_call("coder", "改点东西")),
            decision_json("好了", "[]"),
            "汇总".to_string(),
        ])
        .await;
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));
        sup.handle_turn(&persona(), "改点东西").await.unwrap();

        let bodies = llm.request_bodies();
        // bodies[0] = 主代理（有 delegate_task），bodies[1] = coder（没有）
        assert!(
            bodies[0].contains("delegate_task"),
            "主代理的提示词里应有委派工具"
        );
        assert!(
            !bodies[1].contains("delegate_task"),
            "智能体的提示词里绝不能出现委派工具（第一道保险的提示词侧）: {}",
            bodies[1]
        );
        assert!(
            !bodies[1].contains("【可用智能体】"),
            "智能体看不到团队清单 —— 它没有分诊的理由"
        );
    }

    #[test]
    fn builtin_spec_lookup_works() {
        assert!(builtin_spec("coder").is_some());
        assert!(builtin_spec("nope").is_none());
    }

    // ------------------------------------------------------------------
    // 超时（确定性，不依赖调度顺序）
    // ------------------------------------------------------------------

    /// `pending()` 永远不就绪 → 定时器必然是唯一能推进的路径。
    ///
    /// 这个测试不需要 `start_paused`：死线给 1ms，真实时钟走 1ms 就够，
    /// 而判定是**逻辑必然**（pending 永不就绪）而非概率事件。
    #[tokio::test]
    async fn deadline_expires_on_a_pending_future() {
        let fut = std::future::pending::<Result<crate::orchestrator::TurnOutcome>>();
        let r = run_with_deadline(Duration::from_millis(1), fut).await;
        assert!(matches!(r, Err(Deadline::Expired)), "应超时");
    }

    #[tokio::test]
    async fn deadline_does_not_fire_on_immediate_result() {
        let fut = async {
            Err::<crate::orchestrator::TurnOutcome, crate::BrainError>(
                crate::BrainError::Orchestration("内部错误".into()),
            )
        };
        let r = run_with_deadline(Duration::from_secs(300), fut).await;
        match r {
            Ok(Err(e)) => assert!(e.to_string().contains("内部错误")),
            other => panic!("应立即返回内层错误: {other:?}"),
        }
    }

    #[tokio::test]
    async fn deadline_passes_through_success() {
        let fut = async { Ok::<u32, crate::BrainError>(7u32) };
        let r = run_with_deadline(Duration::from_secs(300), fut).await;
        match r {
            Ok(Ok(v)) => assert_eq!(v, 7u32),
            other => panic!("应原样透传成功值: {other:?}"),
        }
    }

    #[test]
    fn override_only_touches_allowed_fields() {
        let base = builtin_spec("coder").unwrap();
        let desc = base.description.clone();
        let prompt = base.system_prompt.clone();
        let tools = base.tools.clone();

        let s = apply_agent_override(base, Some(3), Some(60));
        assert_eq!(s.max_turns, 3);
        assert_eq!(s.timeout, Duration::from_secs(60));
        assert_eq!(s.description, desc, "描述不许被配置改");
        assert_eq!(s.system_prompt, prompt, "prompt 不许被配置改");
        assert_eq!(s.tools, tools);
    }

    /// 造一个只关心委派记录的 `TeamOutcome`。
    ///
    /// 抽成函数而不是就地写字面量：`TeamOutcome` 的字段会随着接线需求增长
    /// （已经加过一次 `task_id` / `decision` / `transcription`），
    /// 每加一个字段就要改所有字面量。集中在这里，加字段只需改一处。
    fn outcome_with(delegations: Vec<DelegationResult>, total_elapsed_ms: u64) -> TeamOutcome {
        TeamOutcome {
            spoken: true,
            reply: String::new(),
            executed: false,
            delegations,
            trace: ExecutionTrace::default(),
            total_elapsed_ms,
            task_id: None,
            decision: IntentDecision {
                needs_execution: false,
                direct_reply: String::new(),
                annotation: String::new(),
                constraints: Vec::new(),
                context: String::new(),
                estimated_seconds: 0,
                reasoning: String::new(),
                tool_calls: Vec::new(),
            },
            transcription: None,
            usage: crate::stats::LlmUsage::default(),
        }
    }

    #[test]
    fn render_delegations_is_human_readable() {
        let out = outcome_with(
            vec![
                DelegationResult::ok("coder", "t1", "done", true, 100),
                DelegationResult::failed("ops", "t2", "超时", 200),
            ],
            300,
        );
        let s = out.render_delegations();
        assert!(s.contains("coder"));
        assert!(s.contains("成功"));
        assert!(s.contains("ops"));
        assert!(s.contains("失败"));
        assert!(s.contains("超时"));
    }

    #[test]
    fn empty_delegations_render_nothing() {
        let out = outcome_with(Vec::new(), 0);
        assert_eq!(out.render_delegations(), "");
        assert!(!out.delegated());
    }

    // ------------------------------------------------------------------
    // 一次真实委派的完整单据（用 --nocapture 看）
    // ------------------------------------------------------------------

    /// 打一份「一次委派里每一步到底发了什么」的单据。
    ///
    /// # 为什么这也是一条测试
    ///
    /// 它断言的东西很弱（各步骤都发生了），但它把**完整的调用序列与提示词**
    /// 打进 stdout。排查「为什么它没分诊」时，需要看到的正是这些东西：
    /// 第几次调用是谁发的、提示词里有没有那段清单、智能体收到的任务长什么样。
    /// 把它写成测试而不是示例，是因为示例不会随代码演进而被 CI 检查。
    ///
    /// 跑法：`cargo test -p jarvis-brain --lib team::supervisor::tests::trace_one_delegation -- --nocapture`
    #[tokio::test]
    async fn trace_one_delegation() {
        let llm = MockLlm::start(vec![
            decision_json("", &delegation_call("coder", "把 add 的溢出边界修好")),
            decision_json("已修好（改 src/lib.rs:42，cargo test 通过）", "[]"),
            "汇总：coder 修好了 add 的边界，测试通过".to_string(),
        ])
        .await;
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry.clone(), Arc::new(factory));

        let out = sup.handle_turn(&persona(), "帮我修一下 add 函数").await.unwrap();
        let bodies = llm.request_bodies();

        println!("\n================ 一次委派的完整轨迹 ================");
        println!("用户: 帮我修一下 add 函数");
        println!("可委派给: {:?}", registry.list().iter().map(|a| &a.id).collect::<Vec<_>>());
        println!("--------------------------------------------------");
        for (i, b) in bodies.iter().enumerate() {
            // 请求体是 messages 数组的 JSON；这里只摘 content 便于阅读。
            let v: serde_json::Value = serde_json::from_str(b).unwrap_or(serde_json::Value::Null);
            let msgs = v.get("messages").and_then(|m| m.as_array()).cloned().unwrap_or_default();
            println!("[LLM 调用 #{}] {} 条消息", i + 1, msgs.len());
            for m in &msgs {
                let role = m.get("role").and_then(|r| r.as_str()).unwrap_or("?");
                let content = m.get("content").and_then(|c| c.as_str()).unwrap_or("");
                // 每条截 400 字：足够看清「有没有智能体清单 + 任务原文」
                let brief: String = content.chars().take(400).collect();
                println!("  role={role}");
                for line in brief.lines() {
                    println!("    | {line}");
                }
                if content.chars().count() > 400 {
                    println!("    | …（共 {} 字）", content.chars().count());
                }
            }
            println!("--------------------------------------------------");
        }
        println!("委派记录:");
        for d in &out.delegations {
            println!(
                "  agent={} task={:?} ok={} executed={} elapsed={}ms output={:?}",
                d.agent_id, d.task, d.is_ok(), d.executed, d.elapsed_ms, d.output
            );
        }
        println!("最终回复: {}", out.reply);
        println!("总耗时: {}ms", out.total_elapsed_ms);
        println!("==================================================\n");

        // 弱断言：只钉「每一步都真的发生了」，避免日志变化时误报。
        assert_eq!(bodies.len(), 3, "应有三次 LLM 调用");
        assert_eq!(out.delegations.len(), 1);
        assert!(out.reply.contains("修好了"));
    }
    // 让编译器确认 `MemoryItem` 在签名里可用（`handle_turn_with_items`）。
    #[allow(dead_code)]
    fn _typecheck_items(items: Vec<MemoryItem>) -> Vec<MemoryItem> {
        items
    }

    #[allow(dead_code)]
    fn _typecheck_decision(d: IntentDecision) -> bool {
        d.needs_execution
    }

    // -----------------------------------------------------------------------
    // 子 agent 的插件裁剪（自迭代场景）
    // -----------------------------------------------------------------------

    fn factory_with_plugins(plugins: PluginSet) -> AgentFactory {
        let llm = Arc::new(LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let exec = MockExecutor::new();
        AgentFactory::with_supervisor_plugins(
            llm,
            exec as Arc<dyn TaskExecutor>,
            ToolDispatcher::new(),
            Stats::new(),
            plugins,
        )
    }

    fn plugin_set(pairs: &[(&str, bool)]) -> PluginSet {
        PluginSet::from_map(pairs.iter().map(|(k, v)| ((*k).into(), *v)).collect(), 1)
    }

    #[test]
    fn agent_without_plugin_spec_inherits_supervisor() {
        // 默认形态：子 agent 与主管用同一套插件。
        let sup = plugin_set(&[("llm-openai", true), ("tools-builtin", true)]);
        let f = factory_with_plugins(sup.clone());
        let spec = crate::team::AgentSpec::new("a", "A", "d", "p");
        // 不裁剪 → 提示词里不该有「可用插件」那段
        let orch = f.build(&spec);
        let prompt = orch.extra_system_prompt();
        assert!(
            !prompt.contains("本次任务可用的插件"),
            "继承主管时不该插入裁剪提示: {prompt}"
        );
    }

    #[test]
    fn agent_with_narrower_plugins_gets_prompt_note() {
        // 子 agent 只允许一个插件 → 提示词里要说清「其余不可用」。
        let sup = plugin_set(&[
            ("llm-openai", true),
            ("tools-builtin", true),
            ("recall-vector", true),
        ]);
        let f = factory_with_plugins(sup);
        let spec = crate::team::AgentSpec::new("a", "A", "d", "p")
            .with_plugins(["llm-openai"]);
        let orch = f.build(&spec);
        let prompt = orch.extra_system_prompt();
        assert!(
            prompt.contains("本次任务可用的插件"),
            "裁剪过就该有提示: {prompt}"
        );
        assert!(prompt.contains("llm-openai"), "{prompt}");
        assert!(
            !prompt.contains("tools-builtin"),
            "被裁掉的插件不该出现在提示里: {prompt}"
        );
    }

    #[test]
    fn agent_with_no_plugins_says_so() {
        // 纯推理子代理：明确告诉它「没有插件可用」，而不是留空让它去试。
        let sup = plugin_set(&[("llm-openai", true), ("tools-builtin", true)]);
        let f = factory_with_plugins(sup);
        let spec = crate::team::AgentSpec::new("a", "A", "d", "p").without_plugins();
        let orch = f.build(&spec);
        let prompt = orch.extra_system_prompt();
        assert!(prompt.contains("本次任务可用的插件"), "{prompt}");
        assert!(
            prompt.contains("无") || prompt.contains("自己的推理"),
            "要说清一个都没有: {prompt}"
        );
    }

    #[test]
    fn two_agents_see_different_plugin_versions() {
        // 自迭代核心：同一个工厂，两个 agent 用不同插件版本。
        let sup = plugin_set(&[
            ("llm-openai-v1", true),
            ("llm-openai-v2", true),
        ]);
        let f = factory_with_plugins(sup);

        let a = f.build(
            &crate::team::AgentSpec::new("stable", "S", "d", "p")
                .with_plugins(["llm-openai-v1"]),
        );
        let b = f.build(
            &crate::team::AgentSpec::new("candidate", "C", "d", "p")
                .with_plugins(["llm-openai-v2"]),
        );

        let pa = a.extra_system_prompt();
        let pb = b.extra_system_prompt();
        assert!(pa.contains("v1") && !pa.contains("v2"), "稳定版只看到 v1: {pa}");
        assert!(pb.contains("v2") && !pb.contains("v1"), "候选版只看到 v2: {pb}");
    }

    #[test]
    fn empty_supervisor_set_means_no_cropping_note() {
        // 老调用方（`AgentFactory::new`）没给快照 → 不该冒出裁剪提示。
        let f = factory_with_plugins(PluginSet::empty());
        let spec = crate::team::AgentSpec::new("a", "A", "d", "p").with_plugins(["x"]);
        let orch = f.build(&spec);
        assert!(
            !orch.extra_system_prompt().contains("本次任务可用的插件"),
            "主管没声明插件时，不该伪造裁剪提示"
        );
    }

    // ------------------------------------------------------------------
    // 14) 流式：退化路径把 sink 透给编排器
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn streaming_disabled_delegation_still_reports_reply() {
        // 关掉委派时整轮就是一次普通编排。sink 应该收到回复，
        // 且返回值与非流式版一致 —— 否则界面上看到的（来自 sink）
        // 和记进历史的（来自返回值）会是两段不同的话。
        let llm = MockLlm::start(vec![decision_json("流式直接答", "[]")]).await;
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory))
            .with_config(SupervisorConfig::disabled());

        let mut got = String::new();
        let out = sup
            .handle_turn_with_items_streaming(
                &persona(),
                "你好",
                Vec::new(),
                &mut |d: &str| got.push_str(d),
            )
            .await
            .unwrap();

        assert_eq!(out.reply, "流式直接答");
        assert_eq!(got, out.reply, "sink 与返回值必须一致");
        assert!(out.delegations.is_empty());
    }

    // ------------------------------------------------------------------
    // 15) 流式：不委派时 sink 收到主代理的回复
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn streaming_no_delegation_reports_main_reply() {
        let llm = MockLlm::start(vec![decision_json("我自己答", "[]")]).await;
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));

        let mut got = String::new();
        let out = sup
            .handle_turn_with_items_streaming(
                &persona(),
                "1+1",
                Vec::new(),
                &mut |d: &str| got.push_str(d),
            )
            .await
            .unwrap();

        assert_eq!(out.reply, "我自己答");
        assert_eq!(got, out.reply);
        assert!(out.delegations.is_empty());
    }

    // ------------------------------------------------------------------
    // 16) 流式与非流式的返回值必须一致
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn streaming_and_plain_paths_agree() {
        // # 这条守住两条路径不漂移
        //
        // 同一个输入走流式与非流式，`reply` / `executed` / `delegations.len()`
        // 必须完全一致。若哪天有人只改了其中一条路径，这条会立刻红。
        let mk = || async {
            let llm = MockLlm::start(vec![decision_json("一致的答复", "[]")]).await;
            let exec = MockExecutor::new();
            let registry = Arc::new(AgentRegistry::with_builtins());
            let (orch, factory) = Supervisor::wire(
                llm.client(),
                exec as Arc<dyn TaskExecutor>,
                orch_cfg(),
                registry.clone(),
                ToolRegistry::with_builtins(),
                ToolDispatcher::new(),
                Stats::new(),
            );
            Supervisor::new(Arc::new(orch), registry, Arc::new(factory))
        };

        let sup1 = mk().await;
        let plain = sup1
            .handle_turn_with_items(&persona(), "问题", Vec::new())
            .await
            .unwrap();

        let sup2 = mk().await;
        let streamed = sup2
            .handle_turn_with_items_streaming(&persona(), "问题", Vec::new(), &mut |_: &str| {})
            .await
            .unwrap();

        assert_eq!(plain.reply, streamed.reply);
        assert_eq!(plain.executed, streamed.executed);
        assert_eq!(plain.delegations.len(), streamed.delegations.len());
    }

    // ------------------------------------------------------------------
    // 17) 流式：委派场景下 sink 不混入子智能体的话
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn streaming_does_not_leak_subagent_output() {
        // # 子智能体的产出不该进用户的 sink
        //
        // 子智能体的输出是**给主代理的上下文**，不是给用户的话。
        // 若它漏进 sink，用户会看到内部自言自语 —— 这是最尴尬的一种 bug。
        //
        // 用一次真实委派来测：让主代理调 delegate_task，子智能体返回
        // 一段独特文本，断言它不出现在 sink 里。
        let llm = MockLlm::start(vec![
            // 1) 主代理 decide：要调 delegate_task
            decision_json("", r#"[{"tool":"delegate_task","args":{"agent":"coder","task":"写个函数"}}]"#),
            // 2) coder 的 decide：直接答
            decision_json("子智能体的内部产出", "[]"),
            // 3) 主代理 summarize_internal：组织最终回复
            decision_json("给用户的最终答复", "[]"),
        ])
        .await;
        let exec = MockExecutor::new();
        let registry = Arc::new(AgentRegistry::with_builtins());

        let (orch, factory) = Supervisor::wire(
            llm.client(),
            exec as Arc<dyn TaskExecutor>,
            orch_cfg(),
            registry.clone(),
            ToolRegistry::with_builtins(),
            ToolDispatcher::new(),
            Stats::new(),
        );
        let sup = Supervisor::new(Arc::new(orch), registry, Arc::new(factory));

        let mut got = String::new();
        let out = sup
            .handle_turn_with_items_streaming(
                &persona(),
                "帮我写个函数",
                Vec::new(),
                &mut |d: &str| got.push_str(d),
            )
            .await
            .unwrap();

        // 子智能体的话绝不能出现在用户看到的内容里
        assert!(
            !got.contains("子智能体的内部产出"),
            "子智能体输出漏进了 sink: {got:?}"
        );
        assert!(
            !out.reply.contains("子智能体的内部产出"),
            "子智能体输出漏进了最终回复"
        );
    }
}

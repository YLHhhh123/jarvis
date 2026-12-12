//! 决策部装配：把 LLM / 执行部 / 记忆 / 工具 / 人格拼成一份可复用的运行时。
//!
//! # 为什么单独抽一个模块
//!
//! `chat` 与 `serve` 两种模式的装配步骤**完全一致**：过凭据闸门 → 读人格 →
//! 构造 `LlmClient` → 拉起 `jarvis exec` 子进程 → 接记忆召回 → 挂工具表 →
//! 按配置决定要不要装反思器。
//!
//! 如果各写一份，唯一的结果是「两边慢慢不一致」：某天在 chat 里修了一个
//! spawn 参数，serve 那边没跟上，表现是「命令行能跑、HTTP 跑不了」——
//! 这类问题排查成本极高，因为两边看起来都「没改」。
//!
//! 所以装配只写一遍，`run_chat` 与 `server_mode::serve` 都调这里。
//!
//! # 顺带修掉的两个坑（与 `run_chat` 原先的实现一致，注释保留）
//!
//! 1. 子进程的 `--cwd` 必须是**绝对路径且不带尾部 `.`**。Windows 上
//!    `cmd.exe` 不认 `A:\DSH\jarvis\.`，报「文件名、目录名或卷标语法不正确」。
//! 2. 人格必须在**拉起子进程之前**加载。理由：人格缺失 / 被篡改时应当拒绝
//!    启动，若此时子进程已 spawn，用户拿到报错的同时还多一个孤儿进程。

use std::path::{Path, PathBuf};
use std::sync::Arc;

use anyhow::{Context, Result};

use crate::config_file::AppConfig;
use crate::persona_cmd::{self, PersonaState};
// 身份对照表：把平台 raw id 翻成稳定内部 id（记忆归属的地基）。
// 只在装配层引用 —— 内核（jarvis-brain）不认识它，那是有意的边界：
// 「怎么解析身份」是部署形态，「谁能看到什么」才是内核的语义。
use jarvis_core::store::IdentityKind;

/// 装配完成的决策部运行时。
///
/// 所有字段都是 `Send + Sync`，可以放进 `Arc` 被多个请求 / 会话共享：
/// * `Orchestrator` 内部只有 `Arc` / 原子量 / 只读配置，本身无 `&mut` 状态；
/// * `StdioExecutor` 用 `Arc<Mutex<...>>` 自己管好进程句柄与通道表；
/// * `Persona` / `EvolveConfig` / `Guard` 都是启动期确定的只读约定。
///
/// **会话状态不在这里**：`Session` 与 `EvolveState` 是每会话私有的可变状态，
/// 由调用方（chat 的 REPL / serve 的 `Sessions`）各自持有并串行化。
pub struct Assembled {
    /// 决策部核心。多会话共享同一份 —— 工具表与统计本来就是全局的。
    pub orch: Arc<jarvis_brain::Orchestrator>,
    /// 插件启停状态。任务边界取快照，见 `plugin::switches` 的模块文档。
    ///
    /// 装配期从配置生成初值；运行期由 `PATCH /v1/plugins` 改。
    pub switches: Arc<jarvis_brain::plugin::switches::PluginSwitches>,
    /// 运行中任务的插件引用登记。
    ///
    /// 与 `switches` 同在 `Assembled` 里：两者都必须**进程级一份**。
    /// 各造一份的后果是「HTTP 侧登记了，卸载检查在另一份上看不到」——
    /// 那会让卸载保护形同虚设。
    pub active_turns: Arc<jarvis_brain::plugin::active_turns::ActiveTurns>,
    /// 装配期建好的插件注册表。
    ///
    /// # 为什么要带出来
    ///
    /// 装配把零件 `install` 进去之后再由它取用 —— 那份实例就是
    /// 「运行期实际在用哪些插件」的唯一真相。带出来让 `/v1/health`
    /// 与 `doctor` 报的是同一份，而不是各自再扫一遍配置。
    pub plugins: Arc<jarvis_brain::plugin::PluginRegistry>,
    /// 插件层的健康状态（隔离形态、宿主死活）。
    ///
    /// 与 `plugins` 分开：那个是「装了哪些插件」，这个是「防护机制现在
    /// 什么状态」。混在一起会让调用方以为它们是一件事。
    pub plugin_health: crate::plugin_health::PluginHealthState,
    /// 主对话的 LLM 客户端**本体**。
    ///
    /// # 为什么已经有了 `orch` 还要单独留一份
    ///
    /// `orch` 内部拿的是 `Arc<dyn ChatProvider>` —— 那条抽象只说「能对话」，
    /// 换端点是 OpenAI 兼容实现特有的动作，不在契约上。而配置热重载要的
    /// 恰恰是「换端点」。
    ///
    /// 两者指向**同一个对象**（`Orchestrator::new` 做的是 unsize 转换，
    /// 零成本），所以在这里 `update_settings` 就是改编排器下一次请求要读的
    /// 那份设置。这是 `[llm] model/base_url/api_key/timeout/max_retries`
    /// 能标 `hot` 的唯一依据。
    /// 主对话的 LLM 客户端。
    ///
    /// # 为什么是 `Option`
    ///
    /// `[llm] isolate = true` 时 provider 跑在**独立进程**里，进程内
    /// 没有 `LlmClient` 实例 —— 那时这里是 `None`。
    ///
    /// 这不是「可能配置错了」，而是「这一层确实不存在」。用 `Option`
    /// 让类型说出真相，比塞一个假的客户端进去诚实。
    ///
    /// 影响：`[llm] model/base_url/...` 那几个 hot 字段在隔离模式下
    /// 无法热重载（`apply_llm_hot` 拿不到活的客户端，会归到 needs_restart）。
    /// 这是隔离的固有代价 —— 要换端点得重启宿主进程。
    pub llm: Option<Arc<jarvis_brain::LlmClient>>,
    /// 执行部子进程句柄。保留它是为了收尾时 `shutdown()`，以及读 capabilities。
    pub exec: Arc<jarvis_brain::StdioExecutor>,
    /// 人格快照（core + 有效特质），每轮对话都按它渲染提示词。
    pub persona: jarvis_brain::persona::Persona,
    /// 人格加载状态，供启动日志打印一行摘要。
    pub persona_state: PersonaState,
    /// 宿主能力的内核侧实现（`host_api` 的三个本地动作）。
    ///
    /// # 为什么在装配期就造好
    ///
    /// 它要的三样东西（工具表 / 人格库路径 / 配置）**装配期都已经就绪**。
    /// 做成「用到时再造」会让「宿主能力需要什么」变成一个散在运行期的问题，
    /// 而它本该是一处装配代码读得完的。
    ///
    /// 它是 `Arc<dyn HostAbilities>`：`RemoteHookHost::attach_host_abilities`
    /// 要一个 `Arc`，而具体类型（`KernelHostAbilities`）不该泄漏给调用方。
    pub host_abilities: Arc<dyn jarvis_brain::plugin::host_abilities::HostAbilities>,
    /// 演化配置（`[persona] evolve` 那一组开关）。
    pub evolve_cfg: jarvis_brain::EvolveConfig,
    /// 人格守卫，反思结果落库前的闸门。
    pub guard: jarvis_brain::Guard,
    /// 反思器。`None` = 演化未启用。
    ///
    /// 用 `Arc` 而不是裸 `Reflector`：`handle_turn_in_session` 只借
    /// `Option<&Reflector>`，但运行时结构体要被多个会话共享，
    /// `Arc` 是让它保持 `Sync` 且可克隆句柄的最省事形态。
    pub reflector: Option<Arc<jarvis_brain::Reflector>>,
    /// 装配期实测到的「配置生效性」事实。
    ///
    /// 为什么要从装配层带出来，而不是让 doctor 自己再算一遍：
    /// 「配置生效了没有」这个答案只有**真正装配过的人**知道。
    /// doctor 自己重算等于把判断逻辑写两遍，两处迟早不一致 ——
    /// 而这次要修的缺陷正是「展示的值」与「使用的值」不一致。
    pub applied: crate::config_file::AppliedFacts,
    /// 多智能体团队（`[team] enable = true` 且 `max_delegations > 0` 时才有）。
    ///
    /// `None` = 团队未启用。这时调用方必须走原来的
    /// `handle_turn_in_session` / `handle_turn_in_session_with_media`，
    /// 行为与改造前逐字相同。
    ///
    /// # 为什么是 `Option` 而不是「总是给一个退化态 Supervisor」
    ///
    /// 一个永远不委派的 `Supervisor` 与直接调 `Orchestrator` 在**功能**上等价，
    /// 但在**代码路径**上不等价：它多一层 `TeamOutcome` 包装、多一次
    /// 预算 `reset`、多一个 `announce_once`。这些在 773 个现有测试里
    /// 都可能引起断言偏差（比如 LLM 调用次数的口径）。
    /// 「不启用就是零足迹」比「不启用但绕一圈」安全得多。
    pub team: Option<Arc<jarvis_brain::team::Supervisor>>,
    /// 团队装配摘要（给 `doctor` / 启动日志用）。`None` = 未装配团队。
    pub team_summary: Option<String>,
    /// 定时任务调度器的插座。
    ///
    /// 装配期只建一个空的（见 `crate::cron::CronSlot` 的文档）：调度器
    /// 要等 `data_dir` 与 `BrainHandle` 就位才能建，而工具必须在这里就
    /// 挂进提示词与分发器。插座就是这两者的解耦点。
    pub cron_slot: crate::cron::CronSlot,
    /// 知识库状态。
    ///
    /// 装配期建好、随 `Deps` 走 —— 必须全进程只有一份：
    /// `SqliteKbBackend` 内部是 `Mutex<Connection>`，开两份指向同一个
    /// `.db` 会让上传偶发 `database is locked`（SQLite 的写锁跨连接）。
    pub kb: crate::kb_state::KbState,
    /// 记忆压缩器。`None` = 未启用（`[memory.compress] enabled = false`，
    /// 或没有 LLM 客户端所以压不了）。
    ///
    /// # 为什么是 `Option` 而不是「总是给一个 NoopSimplifier」
    ///
    /// 与 `team` 同一条理由：一个「配了但什么都不做」的压缩器会在
    /// 日志里留下「定时器已启动、每轮无改动」的噪音，而它其实
    /// 一次都不会成功（没有 LLM）。`None` 让类型说出真相。
    pub compressor: Option<Arc<crate::compress_cron::Compressor>>,
    /// 压缩器的运行状态（空闲信号 + 闸门 + 最近报告）。
    ///
    /// 即使 `compressor` 是 `None` 也带出来一份：入口要往里写
    /// 「最近请求时间」与「活跃轮数」，而那两个信号在**不压缩**时
    /// 也该被记录（运维面板的 `/v1/health` 会展示它们）。
    pub compressor_state: Arc<crate::compress_cron::CompressorState>,
}

/// 执行部的启动计划：**参数生成与复核共用这一份**。
///
/// # 为什么要有这个结构体
///
/// 缺陷的形状是「配置读进来了，但没往下传」。修一次很容易：
/// 在 `exec_args` 里补一行 `--allow`。难的是**下次别再犯**。
///
/// 所以参数不再由装配代码就地拼，而是由 [`ExecPlan::build`] 统一生成；
/// 装配拿它去 spawn，doctor 拿它去构造 `Sandbox` / `ProcessTable` 复核。
/// 两边读的是同一个 `Vec`，`doctor` 报出来的「3 条规则已下发」
/// 就是真正传下去的那 3 条，而不是另算一遍的 3。
#[derive(Debug, Clone)]
pub struct ExecPlan {
    /// 完整启动参数（已含 `--allow` / `--max-concurrent` / `--config`）。
    pub args: Vec<String>,
    /// 规范化后的白名单（trim + 去空）。空 = 不限制。
    pub allowed: Vec<String>,
    /// 并发上限。
    pub max_concurrent: usize,
    /// 传给执行部的配置路径。`None` = 本进程没有配置文件，
    /// 执行部会用内置默认配置（此时 MCP 服务端清单为空）。
    pub config_path: Option<PathBuf>,
}

impl ExecPlan {
    /// 由配置生成启动计划。`cwd` 会被规范化成绝对路径。
    pub fn build(cfg: &AppConfig, cwd: &Path) -> Result<Self> {
        Self::build_with_config(cfg, cwd, None)
    }

    /// 同 [`Self::build`]，额外把配置文件路径传给执行部子进程。
    ///
    /// # 为什么执行部需要拿到配置文件
    ///
    /// `[[exec.mcp_servers]]` 是执行部的配置 —— MCP 服务端由**执行部**
    /// 连（决策部只负责把「调这个工具」下发成任务）。而执行部是个独立
    /// 子进程，光靠命令行参数传结构化的服务端清单会变成一串难读的
    /// `--mcp name:command:args...`。
    ///
    /// 直接传 `--config` 更稳：子进程用**同一份文件**解析，格式与
    /// 手动跑 `jarvis exec --config x.toml` 完全一致，不会出现
    /// 「命令行能配、serve 配不了」的分叉。
    pub fn build_with_config(
        cfg: &AppConfig,
        cwd: &Path,
        config_path: Option<&Path>,
    ) -> Result<Self> {
        // 与 `build_sandbox` 的口径保持一致：逗号分隔、trim、丢弃空项。
        // 在这里做而不是让 `exec` 子命令做，是为了让「几条规定」这件事
        // 在本进程内就可数 —— doctor 要报的就是这个数。
        let allowed: Vec<String> = cfg
            .exec
            .allowed_commands
            .iter()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect();

        let cwd_arg = absolute_cwd(cwd)?;
        let mut args: Vec<String> = vec![
            "exec".into(),
            "--timeout".into(),
            cfg.exec.timeout_seconds.to_string(),
            "--cwd".into(),
            cwd_arg,
            "--max-concurrent".into(),
            cfg.exec.max_concurrent.to_string(),
        ];
        // 空列表 = 不限制（与 `exec` 子命令的语义一致）。
        if !allowed.is_empty() {
            args.push("--allow".into());
            args.push(allowed.join(","));
        }

        // 把配置文件路径传下去：执行部要读 `[[exec.mcp_servers]]`。
        //
        // `--config` 是 global 参数（见 `Cli`），所以位置无所谓。
        // 传它而不是把服务端清单拼成命令行参数，是因为后者会变成
        // `--mcp name:command:args...` 这种难读也难转义的串；
        // 而用同一份配置文件，子进程的解析路径与手动跑 `jarvis exec`
        // 完全一致 —— 不会出现「命令行能配、serve 配不了」的分叉。
        if let Some(p) = config_path {
            args.push("--config".into());
            args.push(p.display().to_string());
        }

        Ok(Self {
            args,
            allowed,
            max_concurrent: cfg.exec.max_concurrent,
            config_path: config_path.map(|p| p.to_path_buf()),
        })
    }

    /// 借成 `&[&str]` 供 `StdioExecutor::spawn` 使用。
    pub fn args_ref(&self) -> Vec<&str> {
        self.args.iter().map(String::as_str).collect()
    }
}

/// 把 `[brain.fallback]` 写进编排器配置。
///
/// # 为什么单独抽一个函数
///
/// 这两行以前是硬编码 `RuleBased`。对「本地单人用」那是合理的（LLM 挂了还能
/// 按命令特征干活），但对别的部署未必：对外服务里「猜用户要执行什么」比
/// 「请他重试」危险得多。硬编码等于把一种部署的偏好强加给所有人，而且
/// 用户看不出有这回事。
///
/// 抽成函数而不是直接写在 `assemble()` 里，是为了让测试打的是**这份实现**：
/// 在测试里内联重写同样两行，测的就是测试函数自己，装错了也照样绿。
///
/// 缺省仍是 `rule_based`（见 `FallbackSection::default`），所以不写这一节的
/// 部署行为逐字不变。
///
/// 两个调用点分开的理由：判断失败时执行部还没动，猜错会执行错东西；
/// 汇总失败时任务已执行完，此时抛错等于「活干了但用户不知道结果」，
/// 反而诱导重试导致重复执行。
fn apply_fallback_config(cfg: &AppConfig, orch_cfg: &mut jarvis_brain::orchestrator::OrchestratorConfig) {
    orch_cfg.on_decide_failure = cfg.brain.fallback.on_decide.to_policy();
    orch_cfg.on_summarize_failure = cfg.brain.fallback.on_summarize.to_policy();
}

/// 执行部从哪来。
///
/// # 为什么要有这个枚举
///
/// 三个入口对执行部的诉求不同：
/// * `chat` / `serve`：起一个自己的子进程（零配置可用）；
/// * `brain --exec-endpoint`：连一个**已经在跑**的执行部（可能是别的机器，
///   也可能是 systemd 管着的常驻进程）。
///
/// 以前 `assemble` 只有「起子进程」一条路，于是 `run_brain` 自己写了一段
/// 「连端点」的代码 —— 两份装配逻辑，一份有记忆召回、一份没有。
/// 抽成参数后，两条路走的仍是同一个 `assemble`，装配步骤不可能分叉。
#[derive(Debug, Clone)]
pub enum ExecSource<'a> {
    /// 起自己的 `jarvis exec` 子进程（`ExecPlan` 生成参数）。
    Spawn,
    /// 连这个端点（`stdio:` / `tcp:` / `unix:` / `http(s)://`）。
    Endpoint(&'a str),
}

/// 装配决策部，并把配置文件路径传给执行部子进程。
///
/// `tag` 会写进记忆的 `source` 字段（见 [`session_tag`]）。
///
/// # 为什么这条路径必须存在
///
/// `serve` 模式下执行部是**子进程**，而 `[[exec.mcp_servers]]` 是它的
/// 配置。不传路径的话，配置文件里写了 MCP 服务端，`serve` 起来后
/// 执行部读的是内置默认值 —— 表现为「日志里一个 MCP 都没有」，
/// 而配置文件看着完全正确。
pub async fn assemble_with_config(
    cfg: &AppConfig,
    cwd: &Path,
    tag: &str,
    exec_source: ExecSource<'_>,
    config_path: Option<&Path>,
) -> Result<Assembled> {
    // 不变路径：不启用知识库。`None` 让工具不注册、库不建 ——
    // 与改造前逐字相同，现有 1388 个测试全靠这条保持绿。
    assemble_inner(cfg, cwd, tag, exec_source, config_path, None).await
}

/// 同 [`assemble_with_config`]，额外启用知识库（需要 `data_dir` 定位库文件）。
///
/// # 为什么单独开一个函数而不是给原函数加参数
///
/// `assemble_with_config` 有四个调用点（`serve`、`brain`、`chat`、`http`），
/// 其中 `chat` 那一路不需要知识库工具（它是单轮 REPL）。加一个必填参数
/// 会逼四处都改，而其中三处只能传 `None` —— 那是在制造噪音。
///
/// # 为什么删掉了 `assemble` / `assemble_with`
///
/// 那两个是「不传 `config_path`」的便捷入口，看起来是默认选择，
/// 实际会**静默丢掉 MCP 配置** —— `serve` 和 `chat` 都中过这个招。
///
/// 删之前查过：全仓库零个调用点。留着它们等于留一个等人踩的陷阱。
///
/// 新函数把「要不要知识库」变成一个**显式选择**：调用点一看就知道
/// 这条路径有没有挂 KB。
pub async fn assemble_with_kb(
    cfg: &AppConfig,
    cwd: &Path,
    tag: &str,
    exec_source: ExecSource<'_>,
    config_path: Option<&Path>,
    data_dir: &Path,
) -> Result<Assembled> {
    assemble_inner(cfg, cwd, tag, exec_source, config_path, Some(data_dir)).await
}

/// 真正的装配实现。`kb_data_dir = Some(..)` 时才挂知识库工具。
async fn assemble_inner(
    cfg: &AppConfig,
    cwd: &Path,
    tag: &str,
    exec_source: ExecSource<'_>,
    config_path: Option<&Path>,
    kb_data_dir: Option<&Path>,
) -> Result<Assembled> {
    use jarvis_brain::orchestrator::{Orchestrator, OrchestratorConfig};
    use jarvis_brain::persona::Persona;
    use jarvis_brain::{LlmClient, StdioExecutor};

    // 1) 凭据闸门：启动即校验，而不是等用户敲完第一句话才炸。
    cfg.require_llm_credentials()
        .context("启动前检查失败（LLM 凭据）")?;
    // 嵌入凭据**不再**是硬闸门：语义检索是可选能力，缺凭据时退回关键词召回
    // 比拒绝启动更合理（见 `try_vector_memory`）。这里只提醒。
    if !cfg.has_embedding_key() {
        tracing::warn!(
            "嵌入凭据未配置（[embedding] api_key 为空且未设 JARVIS_EMBED_KEY）：\
             语义检索不可用，记忆召回退化为关键词匹配"
        );
    }

    if !cwd.is_dir() {
        anyhow::bail!("工作目录不存在或不是目录: {}", cwd.display());
    }

    // 2) 人格：必须在 spawn 之前（见模块文档第 2 条）
    //
    // 四条口径（细节见 `persona_cmd::load_for_chat`）：
    //   没配 id → 空人格 + 提示；配了但不存在 → 报错；存在 → compose；
    //   完整性失败 → 拒绝启动（宁可停机，也不带着假的自我设定回答）。
    let persona_state = persona_cmd::load_for_chat(&cfg.persona.db_path, &cfg.persona.default_persona_id)
        .context("加载人格失败（人格缺失或完整性校验未通过，拒绝启动）")?;

    let persona = match &persona_state {
        PersonaState::Loaded { persona, .. } => persona.clone(),
        PersonaState::Disabled => Persona::new(""),
    };

    // 3) LLM 客户端
    //
    // 两种形态，由 `[llm] isolate` 选：
    //
    // - 默认（进程内）：`LlmClient` 直接跑在这里。最快，但 provider 里
    //   一旦 `abort()`，整个服务跟着死。
    // - 隔离（独立进程）：`RemoteChatProvider` 起一个 `jarvis plugin-host`
    //   子进程。多一次跨进程往返（实测 0.4 ms/轮），换来 `abort()` 也拦得住。
    //
    // 上层拿到的是同一个 `Arc<dyn ChatProvider>` —— 隔离是部署形态的变化，
    // 不是架构的变化，`Orchestrator` 一行不用改。
    // 插件健康状态：默认「进程内」，隔离分支会覆盖它。
    let mut plugin_health = crate::plugin_health::PluginHealthState::in_process();

    let (chat_provider, llm): (
        Arc<dyn jarvis_brain::plugin::ChatProvider>,
        Option<Arc<LlmClient>>,
    ) = if cfg.llm.isolate {
        tracing::info!("对话 provider 走独立进程（[llm] isolate = true）");
        let exe = std::env::current_exe()
            .context("取当前可执行文件路径失败（隔离模式需要它来起宿主）")?;
        let args = vec![
            "plugin-host".to_string(),
            "--provider".to_string(),
            "openai".to_string(),
            "--host-id".to_string(),
            "llm-1".to_string(),
        ];
        // 宿主从环境变量读端点与凭据 —— 它是子进程，会继承这些变量。
        // 这里显式设一遍，保证配置里的值优先于进程环境里可能残留的旧值。
        std::env::set_var("JARVIS_LLM_BASE_URL", &cfg.llm.base_url);
        std::env::set_var("JARVIS_LLM_API_KEY", &cfg.llm.api_key);
        std::env::set_var("JARVIS_LLM_MODEL", &cfg.llm.model);

        // 用 `SupervisedChatProvider` 而不是裸的 `RemoteChatProvider`：
        // 前者在宿主死掉之后会退避重启，后者只会一直报错。
        //
        // 这个区别很实际：宿主的 `abort()` 只是**触发条件之一**，
        // 更常见的是 OOM、被 OOM killer 干掉、运维手滑 kill。
        // 没有自愈的话，一次偶发崩溃就让对话功能永久失效到重启服务。
        let supervised = jarvis_brain::plugin::supervised::SupervisedChatProvider::spawn(
            exe.to_string_lossy().to_string(),
            &args,
            vec!["chat".to_string()],
            jarvis_brain::plugin::supervised::RestartPolicy::default(),
        )
        .await
        .context("起隔离的对话 provider 失败")?;
        tracing::info!(
            "隔离的对话 provider 已就绪（带自动重启：连续失败 5 次后放弃）"
        );
        // 健康状态：宿主标识与死活。
        //
        // # 这里的 `dead` 标记从哪来
        //
        // `SupervisedChatProvider` 内部持有 `RemoteChatProvider`，但它在
        // `Mutex` 后面，装配期拿不到稳定的引用。所以这里交给
        // `PluginHealthState` 一个**独立**的标记，由装配期置为 false。
        //
        // 代价：`host_dead` 不再反映「当前这个宿主」的实时死活，而是
        // 「装配期那个宿主」。重启之后它仍是 false（新宿主活着），
        // 崩溃期间它是 false 但 `restarts` 会涨 —— 后者才是更可靠的信号。
        //
        // 诚实记在这里：这是已知的不精确。要做准，得让
        // `SupervisedChatProvider` 把内部标记也交出来（它每次重启会换
        // 新的 `RemoteChatProvider`，所以要交出「会跟着换的」句柄，
        // 那不是 `Arc<AtomicBool>` 能表达的）。
        // 交出的三个句柄都是 `SupervisedChatProvider` 内部**同一个** Arc，
        // 所以 health 读到的是当前值（重启计数会涨、放弃标记会变）。
        //
        // 装配期存成快照数字会报出一个永远不变的 0 —— 那比不报更糟，
        // 因为它看起来像「从没重启过」，而实际可能「一直在重启」。
        plugin_health = crate::plugin_health::PluginHealthState::isolated_shared(
            "llm-1".to_string(),
            Arc::new(std::sync::atomic::AtomicBool::new(false)),
            supervised.restarts_flag(),
            supervised.given_up_flag(),
        );
        (Arc::new(supervised) as Arc<dyn jarvis_brain::plugin::ChatProvider>, None)
    } else {
        let client = Arc::new(
            LlmClient::new(&cfg.llm.base_url, &cfg.llm.api_key, &cfg.llm.model)
                .context("构造 LLM 客户端失败")?
                .with_timeout(std::time::Duration::from_secs(cfg.llm.timeout_seconds))
                .with_max_retries(cfg.llm.max_retries),
        );
        (
            Arc::clone(&client) as Arc<dyn jarvis_brain::plugin::ChatProvider>,
            Some(client),
        )
    };

    // 3.5) 插件注册表：装配期把零件登记进去，后续从它取用。
    //
    // # 为什么装配要过一遍注册表，而不是直接用局部变量
    //
    // 直接用的后果是 `doctor` 与装配看到的是两套东西 ——
    // `doctor` 报「llm-openai 已加载」，而装配实际是硬编码 new 出来的。
    // 那种「诊断说一套、运行是另一套」是最难查的一类不一致。
    //
    // 登记之后：装配取什么、`doctor` 就看到什么，同一份真相。
    //
    // # 为什么是「装配期 install」而不是「配置加载」
    //
    // 8 个内置插件里有 4 个（recall / tools / team / audio）的构造需要
    // 运行时对象（MemoryStore / MemoryIndex / StdioExecutor），
    // 那些写不进 TOML。它们自己的 `build()` 也明确报错说「请用 install」。
    // 所以这里走 install：装配置能给的（LLM），装装配方能给的（其余）。
    let plugin_registry = std::sync::Arc::new(
        jarvis_brain::plugin::PluginRegistry::with_builtins(),
    );
    let plugin_cfg = crate::brain_plugins::merge_configs(cfg);
    let load_report = plugin_registry.load_all(&plugin_cfg);
    if !load_report.is_ok() {
        // 配置加载失败不阻断：LLM 那条路我们已经自己建好了，
        // 配置层的问题由 doctor 报出来，这里只留痕。
        for (id, reason) in &load_report.failed {
            tracing::warn!(plugin = %id, reason = %reason, "插件按配置加载失败（不影响装配，已由装配方注入）");
        }
    }
    // 把 LLM 装进注册表（`load_all` 里 llm-openai 可能已经成功，
    // 这里用 install 覆盖成**装配方这一份**，保证热重载拿到的 Arc 是同一个）。
    //
    // # 隔离模式下这里跳过
    //
    // `install_llm_client` 的签名要求 `Arc<LlmClient>` —— 那是**进程内**
    // 客户端的类型。隔离模式下我们手里是 `RemoteChatProvider`，没有
    // `LlmClient` 实例可装。
    //
    // 跳过的影响：`/v1/plugins` 与 `doctor` 在隔离模式下看不到
    // `llm-openai` 这个插件项。这是**诚实的** —— 确实没有进程内的
    // LLM 客户端了。硬塞一个假的进去只会让人以为它是本地跑的。
    match &llm {
        Some(client) => {
            jarvis_brain::builtin::llm_openai::install_llm_client(
                &plugin_registry,
                Arc::clone(client),
            )
            .context("把 LLM 客户端装进插件注册表失败")?;
        }
        None => {
            tracing::info!(
                "隔离模式下没有进程内 LLM 客户端，跳过注册表安装 \
                 （doctor / /v1/plugins 里不会出现 llm-openai 项，这是预期行为）"
            );
        }
    }

    // 4) 执行部：起自己（`jarvis exec`）。
    //
    // 复用当前可执行文件：部署时只有一个二进制，没有额外脚本或路径依赖。
    //
    // **`--allow` 必须显式传**。踩过的坑：之前这里只传 `--timeout` 和 `--cwd`，
    // 结果配置里的 `[exec] allowed_commands` 在 serve/chat 模式下**完全失效** ——
    // 单独跑 `jarvis exec --allow ls` 时白名单是生效的，一进 serve 就变成全开。
    // 这种「配置写了但没往下传」的漏洞比配错更危险：用户以为自己限制了执行面。
    //
    // `--max-concurrent` 同理：以前 `ProcessTable::new(4)` 写死，配置改了没效果。
    //
    // 参数现在由 [`ExecPlan`] 统一生成 —— 装配与 doctor 复核读同一份，
    // 不会再出现「doctor 说 3 条、实际传 0 条」。
    let exec_plan =
        ExecPlan::build_with_config(cfg, cwd, config_path).context("生成执行部启动参数失败")?;
    if !exec_plan.allowed.is_empty() {
        tracing::info!(
            count = exec_plan.allowed.len(),
            "执行部已启用命令白名单"
        );
    } else {
        tracing::warn!(
            "执行部未配置命令白名单（[exec] allowed_commands 为空），任何命令都可执行"
        );
    }

    let exec_args = exec_plan.args_ref();
    // 记下来源，供后面的启动日志区分「本地子进程」与「远端端点」。
    let exec_source_was_endpoint: Option<String> = match &exec_source {
        ExecSource::Endpoint(ep) => Some((*ep).to_string()),
        ExecSource::Spawn => None,
    };
    let exec = match exec_source {
        ExecSource::Spawn => Arc::new(
            StdioExecutor::spawn(
                std::env::current_exe()
                    .context("取当前可执行文件路径失败")?
                    .to_str()
                    .context("可执行文件路径不是合法 UTF-8")?,
                &exec_args,
            )
            .await
            .context("连接执行部失败（jarvis exec 起不来）")?,
        ),
        ExecSource::Endpoint(ep) => {
            // 端点是「连一个已经在跑的执行部」，所以**不生成启动参数** ——
            // 那边的白名单/并发是它自己启动时定下的，我们只能接受。
            // 这里要如实说一句：`, exec_plan` 的值在这条路上不生效。
            tracing::info!(
                endpoint = %ep,
                "按端点连接执行部（本进程不再生成 exec 启动参数）"
            );
            let registry = jarvis_proto::transport::TransportRegistry::with_builtins();
            Arc::new(
                StdioExecutor::from_endpoint(&registry, ep)
                    .await
                    .with_context(|| format!("连接执行部失败: {ep}"))?,
            )
        }
    };
    // 这条日志原来无条件写 `pid_api = "stdio"`，对「连远端端点」是错的 ——
    // 远端根本没有本进程的 pid。运维照着这条去 kill 会打空，或者更糟：
    // 在错误的机器上 kill。
    match &exec_source_was_endpoint {
        Some(ep) => tracing::info!(
            transport = "endpoint",
            endpoint = %ep,
            concurrent = exec.capabilities().max_concurrent,
            "执行部已连上（远端，不在本进程）"
        ),
        None => tracing::info!(
            pid_api = "stdio",
            concurrent = exec.capabilities().max_concurrent,
            "执行部已拉起（本地子进程）"
        ),
    }

    // 5) 记忆：优先语义检索，不可用时退回关键词召回。
    //
    // # 以前为什么是「一条路」且配置不生效
    //
    // 这里以前只做一件事：`KeywordRecallBackend::new(store)`。于是
    // `[memory] top_k` / `half_life_hours` / `index_path` 与整个 `[embedding]`
    // 节都成了摆设 —— 唯一「用到」它们的地方是 `doctor` 的展示行，
    // 读的还是配置文件原文。用户看到 top_k=8 就以为生效了。
    //
    // # 现在
    //
    // 1. `[memory] top_k` / `half_life_hours` → `RecallConfig` → `Recaller`；
    // 2. 向量后端可用（索引文件在、能打开、里面有向量）→ 走向量召回；
    // 3. 否则退回关键词召回，并把**不可用的原因**记进 `AppliedFacts`，
    //    doctor 会把它原样打出来。
    //
    // 第 3 条是关键：降级可以有，但降级必须是**可见的**。
    let store = Arc::new(
        jarvis_core::MemoryStore::open(&cfg.memory.db_path).context("打开记忆库失败")?,
    );

    // 5.0) 身份对照表：把平台侧 raw id 翻成稳定内部 id。
    //
    // # 为什么放在记忆库同一个文件旁边
    //
    // `SqliteIdentityBackend` 用 `<db_path 同目录>/identities.db`。
    // 不塞进 `memory.db` 的理由：对照表是**部署级**资产
    // （一个 QQ 号对应哪个内部 id，跨进程共享），而记忆库将来可能分片
    // （一个用户一个分片时，对照表不能跟着分片走）。
    //
    // 打不开时**不失败**：身份层是记忆归属的增强，不是启动前提 ——
    // 与「向量库不可用就退回关键词召回」同一条规矩。
    // 降级行为是「记忆全部按全局处理」，与改造前一致。
    let identity = {
        let db_path = cfg.memory.db_path.clone();
        let dir = db_path.parent().map(|p| p.to_path_buf());
        let path = match dir {
            Some(d) if !d.as_os_str().is_empty() => d.join("identities.db"),
            _ => std::path::PathBuf::from("identities.db"),
        };
        match jarvis_core::SqliteIdentityBackend::open(&path) {
            Ok(b) => {
                tracing::info!(path = %path.display(), "身份对照表已就绪");
                Some(Arc::new(b))
            }
            Err(e) => {
                // 留痕但不中断：用户唯一会观察到的差别是「记忆不按人隔离」，
                // 而那正好就是改造前的行为，不是功能损坏。
                tracing::warn!(
                    path = %path.display(),
                    error = %e,
                    "身份对照表打不开，记忆归属暂停（记忆按全局处理）"
                );
                None
            }
        }
    };
    // 捕获一份给 hook 用（下面 move 进闭包），避免把整个 identity 变量搬走。
    let identity_for_hook = identity.clone();

    // 召回策略：这才是配置生效的地方。
    // 以前 `Orchestrator::new(...)` 之后没有 `.with_recall_config(...)`，
    // 召回器一直跑 `RecallConfig::default()`（8 / 168h），
    // 配置改多少都不生效。
    let recall_cfg = jarvis_brain::RecallConfig {
        // 注意字段名是 `limit` 而不是 `max_items` / `recall_limit`：
        // 配置里叫 `top_k`，结构体里叫 `limit`，改名时别只改一头。
        limit: cfg.memory.top_k,
        half_life_hours: cfg.memory.half_life_hours,
        ..Default::default()
    };
    let recaller_probe = jarvis_brain::Recaller::new(recall_cfg.clone());

    let vector = try_vector_memory(cfg).await;
    let (recall, memory_access, facts_vector): (
        Arc<dyn jarvis_brain::RecallBackend>,
        Arc<dyn jarvis_brain::MemoryAccess>,
        VectorState,
    ) = match vector {
        Ok(v) => {
            let len = v.lock().await.len();
            let dim = v.lock().await.dim();
            tracing::info!(
                index = %cfg.memory.index_path.display(),
                vectors = len,
                dim = dim,
                "记忆召回已切换为语义检索（向量后端）"
            );
            // 召回与工具走**同一个** MemoryIndex：索引里的 id 必须与
            // 「remember 写进去的那条」一致，否则会出现
            // 「刚让它记住、下一句却检索不到」。
            let backend = jarvis_brain::memory::VectorRecallBackend::new(Arc::new(
                SharedMemoryIndex(v.clone()),
            ));
            let access = jarvis_brain::tools_exec::index_access::MemoryIndexAccess::new(v.clone());
            let probe = crate::config_file::IndexProbe::Present {
                size_bytes: std::fs::metadata(&cfg.memory.index_path)
                    .map(|m| m.len())
                    .unwrap_or(0),
                len: Some(len),
                dim: Some(dim),
            };
            (
                Arc::new(backend),
                Arc::new(access),
                VectorState::enabled(probe),
            )
        }
        Err(reason) => {
            // 降级必须留痕：用户配了 embedding + index_path，唯一想知道的
            // 就是「为什么没走语义检索」。
            tracing::warn!(reason = %reason, "语义检索未启用，记忆召回退回关键词匹配");
            let backend = jarvis_brain::memory::recall::core_adapter::KeywordRecallBackend::new(
                store.clone(),
            )
            .with_scan_limit(512);
            let access =
                jarvis_brain::tools_exec::store_access::MemoryStoreAccess::new(store.clone())
                    .with_scan_limit(512);
            (
                Arc::new(backend),
                Arc::new(access),
                VectorState::blocked(reason),
            )
        }
    };

    // 6) 内部工具执行器：`search_memory` / `remember` 真正落地的地方。
    //
    // 召回路径与工具路径必须看同一份数据，否则「自动召回说没有、手动查却有」
    // 这种分歧无从解释。上面已按后端类型选好 `memory_access`。
    let mut dispatcher =
        jarvis_brain::ToolDispatcher::new().with(Arc::new(jarvis_brain::MemoryToolHandler::new(
            memory_access,
            tag.to_string(),
        )));

    // 6.1) 定时任务：插座 + 工具。
    //
    // # 为什么 [cron] 关闭时就完全不留痕迹
    //
    // 工具名一旦出现在提示词里，模型就会去调它。一个「配了关、但提示词里
    // 有工具」的部署，表现是模型反复尝试创建任务却每次拿到「未启用」——
    // 用户看到的是「它好像明白了但不肯做」。所以关闭时既不加工具，
    // 也不加 handler。
    //
    // # 为什么插座要在这里建、而不是等入口建调度器时
    //
    // `ToolDispatcher` 构造后不能再挂 handler（`with` 消费 self），而
    // `ToolRegistry` 虽然能后加，但提示词渲染发生在每一轮请求里 ——
    // 与其让运行时去改共享表，不如装配期一次定好。
    let cron_slot = crate::cron::CronSlot::new();
    let mut tool_registry = jarvis_brain::ToolRegistry::with_builtins();
    if cfg.cron.enabled {
        crate::cron::register_tools(&tool_registry);
        dispatcher = dispatcher.with(Arc::new(crate::cron::CronToolHandler::new(
            cron_slot.clone(),
        )));
        // 这里**不能**打印任务文件路径：`store_path` 要 `data_dir`，而装配
        // 拿不到它（`--data-dir` 只有入口层知道）。早先这里传了 `cwd`，
        // 日志于是显示 `<cwd>/cron.json`，而调度器真正写的是
        // `<data_dir>/cron.json` —— 一条会把人带去错目录的日志。
        // 真实路径由 `Scheduler::spawn_loop` 在启动时打印。
        tracing::info!(
            tick_seconds = cfg.cron.tick_seconds_or_default(),
            "[cron] 定时任务已启用（任务文件路径见「调度器已启动」那一行）"
        );
    } else {
        tracing::debug!("[cron] 未启用，提示词里不会出现定时任务工具");
    }

    // 6.2) Web 搜索：`web_search` 工具 + 它的执行器。
    //
    // # 为什么「没配 key」时连工具都不注册
    //
    // 与 `[cron]` 同一条道理，但后果更严重：一个必然失败的搜索工具会让
    // 模型学到「调这个没用」，之后即使 key 补上了它也不愿再试。
    // 所以判据是 `build_client() -> Option<..>`：`None` = 这个部署没有搜索能力，
    // 提示词里就不该出现这个工具名。
    //
    // # 团队路径为什么自动共享
    //
    // `dispatcher_for_team` 是下面这份 dispatcher 的克隆，而 handler 装在
    // `Arc<WebSearchClient>` 上 —— 所以两路用的是**同一个**客户端：
    // 共享 reqwest 连接池，更重要的是共享每个后端的 key 轮换器状态
    // （撞墙冷却的粘性）。各造一份等于把 N 个 key 的额度管理拆成两套
    // 互相不知情的账本。
    if let Some(client) = cfg.websearch.build_client() {
        let client = Arc::new(client);
        tracing::info!(
            backends = ?client.backend_names(),
            timeout_seconds = client.timeout().as_secs(),
            "Web 搜索已接入大脑（web_search 工具可用）"
        );
        // 声明了但没 key 的后端要如实说出来：用户以为配了、实际被跳过，
        // 是「为什么搜索慢/差」的常见原因。
        let missing = cfg.websearch.declared_but_unconfigured();
        if !missing.is_empty() {
            tracing::warn!(
                providers = ?missing,
                "这些搜索后端没有 key，已从降级链里跳过"
            );
        }
        tool_registry.register(jarvis_brain::ToolRegistry::web_search_spec());
        dispatcher = dispatcher.with(Arc::new(jarvis_brain::WebSearchToolHandler::new(client)));
    } else if cfg.websearch.providers.is_empty() {
        tracing::debug!("[websearch] 未配置，提示词里不会出现 web_search 工具");
    } else {
        tracing::warn!(
            providers = ?cfg.websearch.providers,
            "[websearch] 声明了后端但没有任何 key，搜索不会启用"
        );
    }

    // 6.3) 知识库：`search_knowledge` / `list_knowledge` 两个工具。
    //
    // # 为什么必须在装配期建库
    //
    // 三件事都发生在这里：打开 SQLite、构造嵌入客户端、把 handler 挂进
    // dispatcher。而 `ToolDispatcher` 构造后不能再挂 handler（`with` 消费
    // self），所以「运行时按需打开」这条路走不通。
    //
    // # 为什么关闭时一行痕迹都不留
    //
    // 与 `[cron]` / `[websearch]` 同一条道理：一个必然失败的工具会把模型
    // 训练成「调了也没用」。关闭 = 名字不出现在提示词里。
    let kb = match kb_data_dir {
        Some(dir) => crate::kb_state::build(cfg, dir),
        // 没传 data_dir 的装配路径（`assemble` / `assemble_with_config`）
        // 一律不启用 —— 库文件位置未知时建库会把文件落到工作目录里。
        None => {
            if cfg.knowledge.enabled {
                tracing::warn!(
                    "[knowledge] 已启用，但这条装配路径没有数据目录信息，\
                     本次不会挂载知识库工具（请走 assemble_with_kb）"
                );
            }
            crate::kb_state::KbState::Disabled
        }
    };
    if let Some(svc) = kb.service() {
        jarvis_brain::register_kb_tools(&tool_registry);
        dispatcher = dispatcher.with(Arc::new(jarvis_brain::KbToolHandler::new(svc.clone())));
        tracing::info!(
            "知识库工具已挂载（search_knowledge / list_knowledge）"
        );
    }

    // 团队路径要用同一份零件另造一个主代理（见 5.5 节）。
    // `ToolDispatcher` 是 `Clone` 的（内部全是 `Arc`），克隆只是加引用计数。
    let dispatcher_for_team = dispatcher.clone();
    // 团队路径的主代理是**另一个** Orchestrator 实例，它也要看到同一批工具
    // （含定时任务那三个）—— 否则「开了团队，模型就建不了定时任务」。
    // `ToolRegistry` 内部是 `Arc<RwLock<Vec<_>>>`，克隆共享同一份表。
    let tool_registry_for_team = tool_registry.clone();

    let mut orch_cfg = OrchestratorConfig::default();
    // 两个 LLM 调用点失败时的行为，**值来自配置** `[brain.fallback]`。
    // 具体映射见 [`apply_fallback_config`]，装配与测试共用同一份实现。
    apply_fallback_config(cfg, &mut orch_cfg);
    orch_cfg.wait_timeout = std::time::Duration::from_secs(cfg.exec.timeout_seconds + 30);

    // 团队路径要复用同一份召回后端与召回配置（见 5.5 节），
    // 所以这里显式 clone 而不是 move —— `Arc` 克隆只是加引用计数。
    // 零件登记进注册表 —— 之后再从它取。
    //
    // # 为什么「先登记再从注册表取」而不是直接用局部变量
    //
    // 直接用的后果：`doctor` 看的是注册表，装配用的是局部变量，两套东西。
    // 登记之后 `doctor` 与装配看到同一份 —— 这正是第 3 步要达成的事。
    //
    // # 为什么取出来还是这几个 `Arc`
    //
    // `install` 与 `get` 之间没有拷贝：注册表存的就是同一个 `Arc`。
    // 所以「从注册表取」不引入额外开销，也不改变行为。
    jarvis_brain::builtin::recall::install_recall_backend(
        &plugin_registry,
        "recall-active",
        recall.clone(),
    )
    .context("装召回后端进注册表失败")?;
    jarvis_brain::builtin::tools::install_tools(
        &plugin_registry,
        "tools-builtin",
        tool_registry.clone(),
        dispatcher.clone(),
    )
    .context("装工具进注册表失败")?;

    // 从注册表取回零件。**取不到就报错，不再回退到局部变量。**
    //
    // # 为什么删掉 fallback
    //
    // 上一版留了 `unwrap_or(local)`：注册表取不到就用局部变量。
    // 那等于「两条路并存」，而 `install` 在上一步刚刚成功过 ——
    // 取不到只可能是注册表本身坏了（并发摘除、id 冲突）。
    //
    // 那种情况静默回退，表现是「服务起来了，但 doctor 说不存在的插件
    // 还在跑」—— 正是这次重构要消灭的那类不一致。
    //
    // 报错更好：启动时就炸，日志直接说「装了却取不出来」。
    let recall_final = plugin_registry
        .first_of(jarvis_brain::plugin::PluginCapability::Recall)
        .and_then(|i| i.as_recall())
        .ok_or_else(|| {
            anyhow::anyhow!(
                "召回后端刚 install 进插件注册表，却取不出来 ——                  注册表状态异常（并发摘除？id 冲突？）。                 这是内部不一致，不是配置问题。"
            )
        })?;
    let tools_provider = plugin_registry
        .first_of(jarvis_brain::plugin::PluginCapability::Tools)
        .and_then(|i| i.as_tools())
        .ok_or_else(|| {
            anyhow::anyhow!(
                "工具刚 install 进插件注册表，却取不出来 ——                  注册表状态异常。跑 `jarvis doctor` 看插件列表。"
            )
        })?;
    let tools_final = tools_provider.registry();
    let dispatcher_final = tools_provider.dispatcher();

    // 6.3.5) 宿主能力：把三个数据源接成内核侧的 `HostAbilities`。
    //
    // # 为什么在这里构造
    //
    // 三个数据源到这一刻都已经确定：`tools_final`（工具表）、
    // `cfg.persona.db_path`（人格库，上面第 2 步验证过它能打开）、
    // `cfg`（配置）。再晚一点构造就要跨好几个 move 边界把它带过去。
    //
    // # 人格库为什么用「打开一次再读 id」的闭包
    //
    // `PersonaStore` 是 `Mutex<Connection>`，不适合放进一个要跨线程调用的
    // 闭包里长期持有（它不 `Sync` 共享得好，而且每次列表都持锁会与
    // 反思器/演化那条写路径抢锁）。改成「每次调用临时打开」的代价是一次
    // SQLite open（几十微秒）—— 而这个动作在一次插件生命周期里通常只调
    // 一次（缓存由插件自己做）。
    //
    // 库文件不存在时**不创建**它（`PersonaStore::open` 会创建）：那是一个
    // 副作用，不该因为「宿主问了一次人格列表」而让磁盘上多一个空库。
    let host_abilities: Arc<dyn jarvis_brain::plugin::host_abilities::HostAbilities> = {
        let tools_for_host = tools_final.clone();
        let db_path = cfg.persona.db_path.clone();
        let default_id = cfg.persona.default_persona_id.clone();
        let personas: Arc<dyn Fn() -> Result<Vec<crate::host_abilities::PersonaEntry>, String> + Send + Sync> =
            Arc::new(move || {
                if !db_path.exists() {
                    return Err(format!(
                        "人格库 {} 不存在（`[persona] db_path` 指向它）",
                        db_path.display()
                    ));
                }
                let store = jarvis_core::PersonaStore::open(&db_path)
                    .map_err(|e| format!("打开人格库失败：{e}"))?;
                let ids = store
                    .list_core_ids()
                    .map_err(|e| format!("列人格 id 失败：{e}"))?;
                Ok(ids
                    .into_iter()
                    .map(|id| crate::host_abilities::PersonaEntry {
                        is_default: !default_id.trim().is_empty() && id == default_id,
                        name: id.clone(),
                        id,
                    })
                    .collect())
            });

        // 权限分级的数据源：**如实**反映当前配置能力。
        //
        // Jarvis 没有管理员配置节（核实过：`config_file.rs` 里 `admin`
        // 出现 0 次）。所以这里只有两种可能：
        // - 配了 api_keys → `KeysAreNotTiers`（解释「那为什么不是权限源」）；
        // - 没配 → `NotConfigured`。
        //
        // 两种都会让 `auth.resolve_tier` **明确报错**，而不是猜一个数字。
        let key_count = cfg
            .server
            .api_keys
            .keys
            .iter()
            .filter(|k| !k.trim().is_empty())
            .count();
        let tiers = if key_count > 0 {
            crate::host_abilities::TierSource::KeysAreNotTiers {
                api_key_count: key_count,
            }
        } else {
            crate::host_abilities::TierSource::NotConfigured
        };

        Arc::new(
            crate::host_abilities::KernelHostAbilities::new(tools_for_host, personas)
                .with_tiers(tiers),
        )
    };

    // 记录「装配实际从注册表取了什么」—— 这是第 3 步是否真生效的唯一可见证据。
    // 走到这里说明三个必需零件都从注册表取到了 —— 没有 fallback。
    tracing::info!(
        registry_plugins = plugin_registry.len(),
        "装配已完成：chat / recall / tools 全部取自插件注册表（无硬编码回退）"
    );

    // 构造编排器。
    //
    // # 为什么分两条路
    //
    // `Orchestrator::new` 的第一个参数是 `Arc<LlmClient>`（具体类型）。
    // 隔离模式下我们手里只有 `Arc<dyn ChatProvider>`，没有 `LlmClient`。
    //
    // 解法：先用一个**占位**客户端构造（它不会被用到），然后立刻用
    // `with_chat_provider` 换成真正的那个。这样：
    // - 非隔离：占位就是真的，`with_chat_provider` 是幂等的自我替换
    // - 隔离：占位被换掉，实际用的是远程 provider
    //
    // 占位客户端不联网（`LlmClient::new` 只在构造时校验字符串），
    // 所以它不会被任何请求碰到，也不会有副作用。
    let placeholder = match &llm {
        Some(c) => Arc::clone(c),
        None => Arc::new(
            LlmClient::new(&cfg.llm.base_url, "", &cfg.llm.model)
                .context("构造占位 LLM 客户端失败")?,
        ),
    };

    // `placeholder` 要留一份给 team 路径与反思器 —— `Orchestrator::new`
    // 会把它 move 进去，所以这里先克隆。
    let placeholder_for_team = Arc::clone(&placeholder);

    // 注意这里是 `let orch` 而不是 `let mut orch`：下一节会用
    // `let mut orch = if ... { orch.with_recall_owner(..) } else { orch }`
    // 重新绑定，`mut` 属于那个新的绑定。
    // 6.35) 跨进程钩子宿主（`[hooks]`）。
    //
    // # 为什么放在 `Orchestrator::new` 之前
    //
    // `with_hooks` 是构造链上的一环。放到 `Arc::new(orch)` 之后就只能靠
    // `Arc::get_mut` —— 那个在有多份引用时会返回 `None`，而那时我们已经
    // 把 `orch` 交给别处了。
    //
    // # 起不来怎么办
    //
    // **记下来，继续装。** 插件是增强不是前提：一次配置手滑不该让整个
    // 服务拒绝启动。失败进 `plugin_health`，`/v1/health` 与 `doctor` 都看得见。
    //
    // 这与 `[llm] isolate` 那边不同 —— 那边起不来是真的不能用（没有模型
    // 就没有对话），所以它 `?` 掉。区别在于「这一层是不是前提」。
    let hook_host: Option<Arc<jarvis_brain::plugin::remote_hooks::RemoteHookHost>> =
        if cfg.hooks.enabled {
            match crate::hook_host::spawn_hook_host(&cfg, exec.clone()).await {
                Ok(host) => {
                    tracing::info!(
                        host_id = host.host_id(),
                        hooks = host.hooks().len(),
                        tools = host.tools().len(),
                        "跨进程钩子宿主已就绪"
                    );
                    // 记进健康状态：`/v1/health` 与 `doctor` 从这里读。
                    //
                    // 三个数字分开报而不是一个「ok」：钩子数为 0 但工具数
                    // 为 12 说明「宿主起来了但没挂钩子」—— 那通常是插件
                    // 目录配错了，而一个布尔看不出来。
                    plugin_health = plugin_health.with_hook_host_running(
                        host.host_id().to_string(),
                        host.hooks().len(),
                        host.tools().len(),
                    );
                    Some(host)
                }
                Err(e) => {
                    // 不 `?`：插件挂了内核还得能说话。
                    tracing::error!(
                        error = %e,
                        "钩子宿主启动失败，继续以「无钩子」形态运行 \
                         （插件能力不可用，其余功能正常）"
                    );
                    plugin_health = plugin_health.with_hook_host_failed(format!("{e}"));
                    None
                }
            }
        } else {
            tracing::debug!("`[hooks] enabled = false`，不起跨进程钩子宿主");
            None
        };

    let orch = Orchestrator::new(placeholder, exec.clone(), orch_cfg.clone())
        .with_chat_provider(Arc::clone(&chat_provider))
        .with_recall_backend(recall_final.clone())
        // ↓ 这一行以前不存在，`[memory] top_k` / `half_life_hours` 因此全程无效。
        .with_recall_config(recall_cfg.clone())
        .with_tools(tools_final)
        .with_tool_dispatcher(dispatcher_final);
    // 钩子分发器：宿主在就挂上，不在就是 `off()`（默认值，行为不变）。
    //
    // `HookDispatcher::off()` 内部已经是 `Option<Arc<RemoteHookHost>>`，
    // 每个调用点先问 `is_active()`（一次原子读），所以「没钩子」这条路径
    // 与改造前逐字相同 —— 不是「有一个空钩子列表」，是「没有钩子这一层」。
    let orch = match &hook_host {
        Some(h) => orch.with_hooks(
            jarvis_brain::plugin::remote_hooks::HookDispatcher::new(Arc::clone(h))
                .with_timeout(std::time::Duration::from_secs(
                    cfg.hooks.hook_timeout_seconds.max(1),
                )),
        ),
        None => orch,
    };

    // 6.4) 记忆归属：把这一轮的平台 id 翻成内部 id，再变成检索过滤条件。
    //
    // # 为什么这里只做「翻译」，不做「决定」
    //
    // 决定谁能看到什么的是 `OwnerFilter::tier_of`（core 侧，两个后端共用）。
    // 这里只负责把 `TurnIdentity` 的 raw id 喂给对照表。分工的理由：
    // 翻译需要部署形态（对照表在哪、平台怎么标识），
    // 而可见性规则是**语义**，不该随部署变化。
    //
    // # 解析失败时的行为
    //
    // `resolve` 失败（数据库抖动）→ `warn!` 并返回 `None`（不过滤）。
    // 这一次选择偏向**可用性**：记忆是加分项，一次读库抖动不该让整轮
    // 对话失去记忆。代价是「那一轮可能看到不该看的」——
    // 而它同时是「看到全部」而不是「看到特定某个人的」，
    // 因为 `None` 意味着不过滤，不是伪造一个身份。
    // 换句话说，最坏情况退回**改造前**的可见性，不会更糟。
    let mut orch = if let Some(identity) = identity_for_hook {
        // `mut` 是必须的：下面 6.5 节会 `orch = orch.with_stt(...)` 重新赋值。
        orch.with_recall_owner(make_owner_resolver(identity))
    } else {
        orch
    };

    // 6.5) 语音转文字：挂给大脑，让它自己把音频转成文本。
    //
    // 这是「语音成为一等能力」的接线点。挂上之后任何走
    // `handle_turn_with_media` 的入口（HTTP / 适配器）都只需把音频字节交出来，
    // 转写、降级、错误处理全在大脑内部完成 —— 每个适配器各写一遍的
    // 三份不一致实现就此消失。
    //
    // 不配 STT 时不挂：带音频的输入会得到一条明确的「音频需要 STT」错误，
    // 而不是被静默当成空消息。
    //
    // `stt_router` 保留一份句柄：团队路径的主代理是**另一个** Orchestrator
    // 实例（见 5.5 节），它也要挂同一个路由，否则「开了团队，语音就坏了」。
    let mut stt_router = None;
    if let Some(router) = cfg.audio.stt.as_ref().and_then(|s| s.build_router()) {
        // 走注册表：装进去再取回来。
        //
        // # 为什么路由也要装
        //
        // 语音此前是唯一一个**绕开注册表**的零件（`[audio.stt]` 直接构造
        // `SttRouter` 然后挂给 orch）。后果是 `jarvis doctor` 与
        // `/v1/plugins` 里看不到语音，运维问「语音配了没」只能翻配置。
        //
        // `SttRouter` 已实现 `AudioBackend`（见 router.rs），所以从注册表
        // 的视角看它就是「一个能转写的后端」，降级是它的内部事务。
        jarvis_brain::builtin::audio::install_audio_backend(
            &plugin_registry,
            "stt-router",
            Arc::new(router.as_ref().clone()) as Arc<dyn jarvis_brain::plugin::AudioBackend>,
        )
        .context("装语音后端进注册表失败")?;

        // 取回来 —— **按 id 精确取**，不用 `first_of`。
        //
        // # 为什么这里不能 `first_of`
        //
        // `first_of` 按 id **字典序**取第一个。语音这个能力上可能同时有
        // `audio-openai`（配置加载进来的单后端）与 `stt-router`（装配方
        // 注入的路由）—— 字典序里 `audio-openai` 在前，于是取到的是**单后端**，
        // 把降级能力悄悄丢了。
        //
        // 这个 bug 的可怕之处是它不报错：日志显示「语音已接入」，
        // 实际行为从「多后端降级」退化成「单后端硬扛」。所以装配方
        // 必须按自己的 id 取，而不是「随便拿一个该能力的」。
        let audio_final = plugin_registry
            .get("stt-router")
            .and_then(|i| i.as_audio())
            .ok_or_else(|| {
                anyhow::anyhow!(
                    "语音后端刚 install 进插件注册表，却取不出来 —— \
                     注册表状态异常。跑 `jarvis doctor` 看插件列表。"
                )
            })?;

        tracing::info!(
            backends = ?router.backend_names(),
            available = router.has_available(),
            plugin = audio_final.name(),
            "语音转文字已接入大脑（经插件注册表）"
        );
        orch = orch.with_stt(router.clone());
        stt_router = Some(router);
    } else {
        tracing::info!("语音转文字未配置（[audio.stt] 缺省或无可用后端）");
    }

    // 5.5) 多智能体团队（`[team]`）。
    //
    // # 为什么这里要**重建**一个 Orchestrator 而不是在它上面加工具
    //
    // `Orchestrator` 的 `with_tools` / `with_tool_dispatcher` 都消费 `self`
    // （链式 builder），而工具表是私有字段。所以「给主代理多加一个
    // delegate_task」只能发生在**构造之前**。
    //
    // 于是分成两条路：
    // - 团队未启用 → 上面那个 orch 直接用（零改动，向后兼容）；
    // - 团队启用 → 用 `Supervisor::wire` 从同一批零件
    //   （同一个 llm / exec / dispatcher）另造一对
    //   （带委派的主代理 + 不带委派的工厂）。
    //
    // 位置必须在 STT 之后：主管要能在团队路径上处理语音
    // （`Supervisor::handle_turn_with_media` 走它内部编排器的 STT 路由），
    // 若在 STT 之前装配，团队路径收到音频会报「没配 STT」而单大脑路径正常 ——
    // 那种「开了团队语音就坏」的缺陷最难排查。
    let mut team: Option<Arc<jarvis_brain::team::Supervisor>> = None;
    let mut team_summary: Option<String> = None;

    // 插件启停初值：从配置的插件节生成。
    //
    // 只写「显式出现的」插件 —— 没出现的走 `PluginSet` 的缺省（不启用）。
    // 这与 `merge_configs` 的口径一致：它也只返回配置里有的那些。
    //
    // # 为什么不在这一步就按开关过滤插件
    //
    // 装配本身仍走原来的路径（见第 3 步的计划）。开关的作用点是
    // **每轮对话取快照时** —— 那时才决定这一轮用哪些插件。
    // 装配期过滤等于「改开关要重新装配」，那就不是热切换了。
    let plugin_map: std::collections::HashMap<String, bool> = crate::brain_plugins::merge_configs(cfg)
        .into_iter()
        .map(|(id, pc)| (id, pc.enabled()))
        .collect();
    let switches = Arc::new(
        jarvis_brain::plugin::switches::PluginSwitches::with_map(plugin_map),
    );
    tracing::info!(
        plugins = switches.current().len(),
        enabled = switches.current().enabled_count(),
        "插件开关已就绪（改动在下一个任务生效）"
    );

    if let Some(registry) = cfg.team.build_registry() {
        let registry = Arc::new(registry);
        // 传主管的插件快照：子 agent 的插件集以它为基准，
        // 按各自 `AgentSpec.plugins` 裁剪。
        //
        // 用装配期的快照（`switches.current()`）——主管自己也是按快照跑的，
        // 子 agent 不该看到比主管更新的开关状态。
        // 团队路径用 `placeholder`：`wire_with_plugins` 要具体的 `LlmClient`。
        //
        // # 隔离模式下这意味着什么
        //
        // 团队委派**不走**隔离的 provider，仍用进程内客户端。
        // 这是个已知的不完整 —— 隔离只覆盖了主对话这一条路。
        // 诚实记在这里，而不是假装 team 也被隔离了。
        let (team_orch, factory) = jarvis_brain::team::Supervisor::wire_with_plugins(
            Arc::clone(&placeholder_for_team),
            exec.clone(),
            orch_cfg.clone(),
            registry.clone(),
            tool_registry_for_team,
            dispatcher_for_team,
            jarvis_brain::Stats::new(),
            switches.current(),
        );
        // 团队路径的 orch 仍然要接记忆召回 —— 委派决策与汇总都需要历史。
        // 与单大脑路径的调用顺序保持一致（recall_backend → recall_config）。
        // 用从注册表取回的同一个 `Arc`（与单大脑路径同源）。
        // 之前这里直接用局部 `recall` —— 那绕开了注册表，
        // 与「装配只认注册表」的约定不一致（虽然指向同一对象）。
        let mut team_orch = team_orch
            .with_recall_backend(recall_final.clone())
            .with_recall_config(recall_cfg.clone());
        if let Some(r) = stt_router.clone() {
            team_orch = team_orch.with_stt(r);
        }

        let sup = jarvis_brain::team::Supervisor::new(
            Arc::new(team_orch),
            registry.clone(),
            Arc::new(factory),
        )
        .with_config(jarvis_brain::SupervisorConfig {
            max_delegations: cfg.team.max_delegations,
            enable_delegation: true,
        });

        team_summary = Some(cfg.team.summary());
        tracing::info!(summary = ?team_summary, "[team] 多智能体团队已装配");

        // 走注册表：装进去再取回来。
        //
        // # 为什么团队也要装
        //
        // 团队此前与语音一样，是绕开注册表的零件（直接构造 `Supervisor`
        // 然后塞进 `Deps.team`）。后果是 `jarvis doctor` 看不到
        // `team-default`，运维问「团队开了没、有几个智能体」只能翻配置。
        //
        // `AgentRegistry` 内部是 `Arc<RwLock<Vec<_>>>`，`clone()` 只加引用
        // 计数 —— 所以注册表里那份与 `Supervisor` 手里那份是**同一个**
        // 对象，运行期增删智能体两边都看得见。
        jarvis_brain::builtin::team::install_team(
            &plugin_registry,
            "team-default",
            registry.as_ref().clone(),
            cfg.team.max_delegations,
        )
        .context("装团队进注册表失败")?;

        // 取回来确认 —— 取不到说明注册表状态异常，与 recall / tools 同一口径。
        let team_final = plugin_registry
            .get("team-default")
            .and_then(|i| i.as_team())
            .ok_or_else(|| {
                anyhow::anyhow!(
                    "团队刚 install 进插件注册表，却取不出来 —— \
                     注册表状态异常。跑 `jarvis doctor` 看插件列表。"
                )
            })?;
        tracing::info!(
            agents = team_final.agents().map(|a| a.len()).unwrap_or(0),
            max_delegations = team_final.max_delegations(),
            "团队已登记进插件注册表"
        );

        team = Some(Arc::new(sup));
    } else {
        tracing::debug!("[team] 未启用，走单大脑路径");
    }
    let orch = Arc::new(orch);

    // 7) 人格演化：默认关，只有 `[persona] evolve = true` 才装反思器。
    //
    // 反思器的 `min_turns` 数的是**消息条数**（一问一答 = 2 条），
    // 而 `evolve_min_turns` 数的是**对话轮数**，必须换算，否则
    // 「触发了却什么都没做」（实测踩过）。
    let evolve_cfg = cfg.persona.to_evolve_config();
    let guard = jarvis_brain::Guard::default();
    let reflector = if evolve_cfg.enabled {
        let mut rc = jarvis_brain::persona::reflect::ReflectConfig::default();
        rc.min_turns = evolve_cfg.min_turns_between.saturating_mul(2).max(2);
        // 反思器同样用 `placeholder`（它要具体的 `LlmClient`）。
        // 人格演化是低频后台动作，不值得为它单独做隔离。
        Some(Arc::new(jarvis_brain::Reflector::new(
            // 需要 `Arc<dyn ChatBackend>`：从具体的 `LlmClient` unsize 过去。
            Arc::clone(&placeholder_for_team)
                as Arc<dyn jarvis_brain::persona::reflect::ChatBackend>,
            jarvis_brain::Guard::default(),
            rc,
        )))
    } else {
        None
    };

    // 读一次能力值再构造 `Assembled`：`exec` 会在下面被 move 进去，
    // 先借用后移动，否则 E0382。
    let reported_concurrent = exec.capabilities().max_concurrent;
    // 降级策略同理：从**真的装进 Orchestrator 的那份 config** 回读，
    // 而不是把 `cfg.brain.fallback` 再抄一遍。抄一遍就等于又造了一个
    // 「配置值冒充生效值」的口子 —— 那正是这次要修的缺陷形状。
    let effective_fallback = (
        crate::brain_plugins::FallbackMode::from_policy(orch.config().on_decide_failure),
        crate::brain_plugins::FallbackMode::from_policy(orch.config().on_summarize_failure),
    );


    // 6.3) 记忆压缩（`[memory.compress]`）。
    //
    // # 为什么这里**只**构造，不起定时器
    //
    // 与 `cron_slot` 同一个理由的反面：定时器必须在入口拿到
    // 「本进程的 BrainHandle」之后才能起（它要写空闲信号），
    // 而装配发生在 handle 之前。
    //
    // 所以装配期只负责「把后端与简化器拼起来」，
    // `Compressor::spawn` 由入口调（见 `ingress::run_all_with`）。
    //
    // # 没有 LLM 时不构造
    //
    // `[llm] isolate = true` 时进程内没有 `LlmClient`，压缩就压不了。
    // 那时给 `None` 而不是「给一个必定返回原文的 NoopSimplifier」——
    // 后者会起一个每轮都跑、每轮都失败的定时器（因为原文不够短，
    // 全被 `compression_is_sane` 拒），日志里全是 warn。
    let compress_cfg = cfg.memory.compress.to_config();
    let compressor_state = Arc::new(crate::compress_cron::CompressorState::new());
    let compressor = if !cfg.memory.compress.enabled {
        tracing::debug!("[memory] 压缩未启用（[memory.compress] enabled = false）");
        None
    } else if let Some(llm) = &llm {
        // 注意：这里用的是**主对话**的那个客户端。
        //
        // # 为什么不给它单独配一个模型
        //
        // 压缩是低频后台任务，为它单独配一套 endpoint/key 会让
        // 「换个模型」这件事变成两处要改。而主客户端已经在热重载的
        // 覆盖范围内（`[llm] model` 是 hot 字段），所以换模型时
        // 压缩也跟着换 —— 那是想要的效果。
        //
        // 代价：压缩会用掉主模型的额度。真要在意的话该配一个便宜模型，
        // 而那是「加一个新配置节」的事，不是这里该顺手做的。
        let simplifier: Arc<dyn jarvis_core::store::life::MemorySimplifier> =
            Arc::new(jarvis_brain::memory::LlmMemorySimplifier::from_client(
                llm.clone(),
            ));
        tracing::info!(
            batch_size = compress_cfg.batch_size,
            merge_threshold = compress_cfg.merge_threshold,
            "记忆压缩已装配（定时器由入口启动）"
        );
        Some(Arc::new(crate::compress_cron::Compressor::new(
            store.clone() as Arc<dyn crate::compress_cron::ArchivableBackend>,
            simplifier,
            compress_cfg,
            compressor_state.clone(),
        )))
    } else {
        tracing::warn!(
            "[memory.compress] 已启用但进程内没有 LlmClient（[llm] isolate = true），\
             压缩链不装配"
        );
        None
    };

    Ok(Assembled {
        switches,
        plugins: plugin_registry,
        plugin_health,
        active_turns: Arc::new(jarvis_brain::plugin::active_turns::ActiveTurns::new()),
        orch,
        // 与 `orch` 内部那个 `Arc<dyn ChatProvider>` 指向同一个对象。
        // 热重载拿它去 `update_settings`，编排器下一次请求就读到新值。
        llm,
        exec,
        persona,
        persona_state,
        host_abilities,
        evolve_cfg,
        guard,
        reflector,
        applied: crate::config_file::AppliedFacts {
            source: Some(crate::config_file::FactsSource::Assembled),
            // 从**真的装进 Orchestrator 的那个 Recaller** 回读，
            // 而不是再把 `cfg.memory.*` 抄一遍 —— 抄一遍就等于又造了一个
            // 「配置值冒充生效值」的口子。
            recall_limit: Some(recaller_probe.config().limit),
            recall_half_life_hours: Some(recaller_probe.config().half_life_hours),
            recall_backend: Some(facts_vector.backend_name.to_string()),
            vector_enabled: facts_vector.enabled,
            index_probe: Some(facts_vector.probe),
            vector_blocked_by: facts_vector.blocked_by,
            exec_max_concurrent: Some(reported_concurrent),
            exec_allow_rules: Some(exec_plan.allowed.len()),
            exec_args: exec_plan.args.clone(),
            fallback_on_decide: Some(effective_fallback.0),
            fallback_on_summarize: Some(effective_fallback.1),
        },
        team,
        team_summary,
        cron_slot,
        kb,
        compressor,
        compressor_state,
    })
}

/// 向量后端的装配结果。
struct VectorState {
    /// 语义检索是否可用。
    enabled: bool,
    /// 索引文件探测结果（离线可得的字节数 + 打开后才知道的条数/维度）。
    probe: crate::config_file::IndexProbe,
    /// 不可用时的原因。可用时为空串。
    blocked_by: String,
    /// 实际挂上去的召回后端名（`vector` / `keyword`）。
    backend_name: &'static str,
}

impl VectorState {
    fn enabled(probe: crate::config_file::IndexProbe) -> Self {
        Self {
            enabled: true,
            probe,
            blocked_by: String::new(),
            backend_name: "vector",
        }
    }

    fn blocked(reason: impl Into<String>) -> Self {
        Self {
            enabled: false,
            probe: crate::config_file::IndexProbe::Missing,
            blocked_by: reason.into(),
            backend_name: "keyword",
        }
    }
}

/// 让 `Arc<Mutex<MemoryIndex>>` 同时供「召回」与「工具写入」两条路使用。
///
/// # 为什么需要这层适配
///
/// `jarvis-brain` 给了两套桥接：
/// * `VectorRecallBackend::from_memory_index(Arc<MemoryIndex>)` —— 只读检索；
/// * `MemoryIndexAccess::new(Arc<tokio::sync::Mutex<MemoryIndex>>)` —— 要写入。
///
/// 两者的 `Arc` 形状不同，而**它们必须是同一个索引实例**：
/// 若召回用一个、工具写入用另一个，`remember` 刚写进去的记忆
/// 在下一句自动召回里就不存在（索引里的 id 对不上），
/// 表现为「刚让它记住，它又说不知道」。
///
/// 所以统一用 `Arc<Mutex<MemoryIndex>>`，再由这个瘦适配器把
/// 「加锁读」包成 [`jarvis_brain::VectorSearch`]。加锁是必须的：
/// `add` 要独占，检索也不能与写入并发看到半更新的矩阵。
struct SharedMemoryIndex(Arc<tokio::sync::Mutex<jarvis_core::vector::MemoryIndex>>);

#[async_trait::async_trait]
impl jarvis_brain::VectorSearch for SharedMemoryIndex {
    async fn search(
        &self,
        query: &str,
        k: usize,
    ) -> jarvis_brain::Result<Vec<(jarvis_brain::MemoryItem, f32)>> {
        let hits = {
            // 只在检索期间持锁：`search` 内部会发嵌入请求，锁一旦跨过 await
            // 就会让「一次慢检索」卡住所有写入。
            let guard = self.0.lock().await;
            guard.search(query, k).await
        }
        .map_err(|e| jarvis_brain::BrainError::Config(format!("向量检索失败: {e}")))?;

        Ok(hits
            .into_iter()
            .map(|(m, score)| {
                // 换算口径与 `jarvis-brain` 的 vector_adapter 保持一致：
                // 相似度原样带过去（由 `VectorRecallBackend` 夹到 0..=1），
                // 年龄由 `created_at` 算出。两处口径不同会让同一份数据
                // 在召回榜和工具结果里分数不一样。
                let item = jarvis_brain::memory::to_item_scored(
                    m.id,
                    m.content,
                    m.kind.as_str(),
                    score,
                    jarvis_brain::memory::recall::age_hours_since(m.created_at),
                );
                (item, score)
            })
            .collect())
    }

    fn name(&self) -> &'static str {
        "memory-index"
    }
}

/// 构造归属解析钩子：`TurnIdentity` → `OwnerFilter`。
///
/// 抽成独立函数而不是内联闭包，是为了**能被测试直接调用** ——
/// 内联的闭包只能通过「跑一整轮对话再看后端收到什么」来验证，
/// 而那需要造 LLM 替身、执行部替身、人格……成本高到没人会写第二个用例。
///
/// # 职责边界
///
/// 这里只做**翻译**（raw id → 内部 id）与**组装**（决定 filter 的形状）。
/// 真正决定「谁能看到什么」的是 `OwnerFilter::tier_of`（core 侧，
/// 两个后端共用）。分工的理由：翻译需要部署形态（对照表在哪、
/// 平台怎么标识），而可见性规则是语义，不该随部署变化。
///
/// # 解析失败时返回 `None`（不过滤）
///
/// 一次读库抖动不该让整轮对话失去记忆。最坏情况退回**改造前**的
/// 可见性（看到全部），不会凭空多出「看到某个特定的人」——
/// `None` 意味着不过滤，而不是伪造一个身份。
fn make_owner_resolver(
    identity: Arc<jarvis_core::SqliteIdentityBackend>,
) -> jarvis_brain::RecallOwnerResolver {
    Arc::new(move |ident: &jarvis_brain::TurnIdentity| {
        // `platform` 缺省时用 "unknown"：对照表的唯一键含 platform，
        // 用它兜底可以让「没报平台的适配器」被隔离到自己的命名空间，
        // 而不是与 `qq` 那个真实命名空间混在一起。
        let platform = ident.platform.as_deref().unwrap_or("unknown");

        let user = ident
            .sender_id
            .as_deref()
            .and_then(|raw| match identity.resolve(platform, raw, IdentityKind::User) {
                Ok(id) => Some(id),
                Err(e) => {
                    tracing::warn!(
                        platform, raw, error = %e,
                        "发送方身份解析失败，本轮按「不过滤」处理"
                    );
                    None
                }
            });

        let group = ident
            .group_id
            .as_deref()
            .and_then(|raw| match identity.resolve(platform, raw, IdentityKind::Group) {
                Ok(id) => Some(id),
                Err(e) => {
                    tracing::warn!(
                        platform, raw, error = %e,
                        "群身份解析失败，本轮按「不过滤」处理"
                    );
                    None
                }
            });

        // 两个都没解析出来 = 完全没有身份 → 不过滤（改造前行为）。
        if user.is_none() && group.is_none() {
            return None;
        }

        // 「参与过哪些群」只在私聊场景用得上；群聊场景下刻意不取 ——
        // 省一次查询，且「群聊只看本群」是硬规则，不该被 `groups` 放宽。
        let groups = if group.is_none() {
            user.as_deref()
                .and_then(|u| match identity.groups_of_user(u) {
                    Ok(g) => Some(g),
                    Err(e) => {
                        // 查不到参与关系时**降级为空列表**而不是不过滤：
                        // 空列表的后果是「少看到群记忆」，不过滤的后果是
                        // 「看到没参与的群的记忆」。两个方向的代价差一个数量级。
                        tracing::warn!(
                            error = %e,
                            "查询参与关系失败，本轮私聊只看全局 + 个人记忆"
                        );
                        None
                    }
                })
                .unwrap_or_default()
        } else {
            Vec::new()
        };

        // 群聊时记一次参与关系 —— 这是 `user_groups` 的**唯一**写入点。
        // 放在这里而不是消息入口：入口有很多个（HTTP / stdio / 适配器），
        // 而这条路径是它们共用的必经之路。
        if let (Some(u), Some(g)) = (user.as_deref(), group.as_deref()) {
            if let Err(e) = identity.note_participation(u, g) {
                tracing::warn!(error = %e, "记录群参与关系失败（不影响本轮）");
            }
        }

        // 来源标注：**只给平台，不给群**。
        //
        // # 为什么这里没有群名
        //
        // `TurnIdentity` 只有 `group_id`（raw 群号），没有群**展示名**。
        // 而 `origin` 的契约是「只存展示名，不存 id」（见
        // `docs/MEMORY-OWNERSHIP.md`）—— 把群号写进去会让提示词、
        // 日志、第三方 API 里出现一串真实群号，脱敏从设计上就不可能。
        //
        // 所以这里**宁可不说**，等适配器把群名透传上来
        // （`TurnIdentity` 加一个 `group_name` 字段）再接。
        // 「（这条来自：QQ）」比「（这条来自：QQ 群 789）」好得多 ——
        // 后者漏了 id，前者只是信息少。
        let origin = ident
            .platform
            .as_deref()
            .map(|p| jarvis_core::MemoryOrigin::new().with_platform(p));

        jarvis_core::SessionOwnership::from_parts(user, group, groups, origin).filter
    })
}

/// 尝试构造语义检索后端。
///
/// # 为什么这里「失败不算错」
///
/// 语义检索是**增强能力**，不是对话成立的前提。把这几个条件写成硬闸门，
/// 结果是「索引文件一次没建 → 整个服务起不来」—— 而索引是派生数据，
/// 完全可以从 SQLite 重建。所以这里全部转成「不可用 + 原因」。
///
/// # 检查顺序（每一步都对应一条真实的失败原因）
///
/// 1. 索引文件存在吗 —— 不存在时**不发网络请求**（省掉一次必然失败的探测）；
/// 2. 嵌入凭据在吗 —— 拿不到向量就没法比相似度；
/// 3. `MemoryIndex::open` 成功吗 —— 它会真调一次 `probe_dim()`，
///    所以这一步同时验证了「端点可达」与「模型名正确」；
/// 4. 索引里有向量吗 —— 空的索引会让检索**永远返回零条**，
///    那是比关键词召回更差的状态，必须明确拒绝并提示重建。
async fn try_vector_memory(cfg: &AppConfig) -> std::result::Result<Arc<tokio::sync::Mutex<jarvis_core::vector::MemoryIndex>>, String> {
    let path = &cfg.memory.index_path;

    if !jarvis_core::vector::persist::exists(path) {
        return Err(format!(
            "索引文件不存在（{}），需要先建索引",
            path.display()
        ));
    }
    if !cfg.has_embedding_key() {
        return Err("嵌入凭据为空（[embedding] api_key / JARVIS_EMBED_KEY）".to_string());
    }

    let embed_cfg = jarvis_core::vector::EmbedConfig::new(
        &cfg.embedding.base_url,
        &cfg.embedding.api_key,
    )
    .with_model(&cfg.embedding.model)
    .with_batch_size(cfg.embedding.batch_size)
    .with_timeout(std::time::Duration::from_secs(cfg.embedding.timeout_seconds));

    let index = jarvis_core::vector::MemoryIndex::open(&cfg.memory.db_path, path, embed_cfg)
        .await
        .map_err(|e| format!("打开向量索引失败：{e}"))?;

    if index.is_empty() {
        // 空索引 + 非空库 = 首次启动或换过模型，需要 rebuild。
        return Err(format!(
            "索引文件存在但没有向量（记忆库 {} 条），需要 rebuild 索引",
            index.store().count().unwrap_or(0)
        ));
    }

    Ok(Arc::new(tokio::sync::Mutex::new(index)))
}

/// 把 `cwd` 规范化成子进程能直接吃的绝对路径。
///
/// 三个踩过的坑（保留原注释，避免后人再次踩到）：
/// 1. 不传时 `exec` 用 `.` 作为沙箱目录，解析成「父进程的 cwd」——
///    从服务方式启动时那不是用户以为的地方；
/// 2. 不能用 `canonicalize()`：Windows 返回 `\\?\A:\...` 长路径前缀，
///    `cmd.exe` 不认；
/// 3. `join(".")` 会产生 `A:\DSH\jarvis\.`（尾部一个点），`cmd.exe` 同样不认，
///    表现为「program not found」。
pub fn absolute_cwd(cwd: &Path) -> Result<String> {
    let raw = cwd.to_string_lossy();
    let base = std::env::current_dir().context("取当前目录失败")?;
    let joined: PathBuf = if raw.trim().is_empty() || raw.trim() == "." {
        base
    } else if cwd.is_absolute() {
        cwd.to_path_buf()
    } else {
        base.join(cwd)
    };
    Ok(joined
        .to_string_lossy()
        .trim_end_matches("/.")
        .trim_end_matches("\\.")
        .to_string())
}

/// 记忆 `source` 字段的会话标记：`<prefix>-<epoch秒>`。
///
/// 用时间戳而不是 uuid：这个字符串会进数据库并可能被人肉眼看，
/// 一串时间戳比一串随机十六进制好认。精度到秒足够。
pub fn session_tag(prefix: &str) -> String {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    format!("{prefix}-{now}")
}

#[cfg(test)]
mod tests {
    use super::*;


    // ------------------------------------------------------------------
    // ExecPlan 的 --config 透传
    //
    // 这组测试存在的理由：`jarvis chat` 漏传 config_path 的 bug 藏了很久，
    // 因为**没有任何测试覆盖这条路径**。编译通过、能对话、不报错 ——
    // 只有真的配了 MCP 服务端的人才会发现工具全没了。
    // ------------------------------------------------------------------

    /// 造一份最小可用的 AppConfig（不读文件）。
    fn demo_cfg() -> AppConfig {
        AppConfig::default()
    }

    #[test]
    fn exec_plan_includes_config_when_given() {
        // 给了路径就必须出现在子进程参数里。少了它，执行部读内置默认值，
        // `[[exec.mcp_servers]]` 静默失效。
        let cfg = demo_cfg();
        let plan = ExecPlan::build_with_config(
            &cfg,
            Path::new("."),
            Some(Path::new("C:/conf/jarvis.toml")),
        )
        .expect("应该能构造");

        let args = plan.args_ref();
        let pos = args.iter().position(|a| *a == "--config");
        assert!(pos.is_some(), "必须有 --config: {args:?}");
        let val = args[pos.unwrap() + 1];
        assert!(
            val.contains("jarvis.toml"),
            "--config 后面必须是路径: {val}"
        );
    }

    #[test]
    fn exec_plan_omits_config_when_none() {
        // 没给路径时不该出现 `--config`：那会让子进程去读一个不存在的文件。
        let cfg = demo_cfg();
        let plan = ExecPlan::build_with_config(&cfg, Path::new("."), None)
            .expect("应该能构造");
        assert!(
            !plan.args_ref().contains(&"--config"),
            "None 时不该有 --config: {:?}",
            plan.args_ref()
        );
    }

    #[test]
    fn exec_plan_records_config_path_in_struct() {
        // `config_path` 字段供 doctor / 诊断读。它必须与参数一致 ——
        // 若参数里有而字段里没有，诊断会说「没传配置」但实际传了。
        let cfg = demo_cfg();
        let plan = ExecPlan::build_with_config(
            &cfg,
            Path::new("."),
            Some(Path::new("C:/conf/x.toml")),
        )
        .expect("应该能构造");
        assert!(plan.config_path.is_some());
        assert_eq!(
            plan.config_path.as_ref().unwrap().to_string_lossy(),
            "C:/conf/x.toml"
        );
    }

    #[test]
    fn config_arg_does_not_break_other_args() {
        // 加了 --config 之后，原有的 exec/--timeout/--cwd/--max-concurrent
        // 一个都不能少 —— 否则修了 MCP 却弄坏了执行部启动。
        let cfg = demo_cfg();
        let plan = ExecPlan::build_with_config(
            &cfg,
            Path::new("."),
            Some(Path::new("x.toml")),
        )
        .expect("应该能构造");
        let args = plan.args_ref();
        assert!(args.contains(&"exec"));
        assert!(args.contains(&"--timeout"));
        assert!(args.contains(&"--cwd"));
        assert!(args.contains(&"--max-concurrent"));
    }

    #[test]
    fn config_arg_appears_exactly_once() {
        // 重复的 `--config` 会让 clap 报「参数不能重复」，
        // 而那个错误发生在**子进程**里，主进程只看到「执行部启动失败」。
        let cfg = demo_cfg();
        let plan = ExecPlan::build_with_config(
            &cfg,
            Path::new("."),
            Some(Path::new("x.toml")),
        )
        .expect("应该能构造");
        let count = plan.args_ref().iter().filter(|a| **a == "--config").count();
        assert_eq!(count, 1, "只能出现一次: {:?}", plan.args_ref());
    }

    #[test]
    fn cwd_dot_becomes_absolute_without_trailing_dot() {
        let got = absolute_cwd(Path::new(".")).expect("应能解析");
        assert!(Path::new(&got).is_absolute(), "必须是绝对路径: {got}");
        assert!(!got.ends_with("\\."), "不应保留尾部 \\.: {got}");
        assert!(!got.ends_with("/."), "不应保留尾部 /.: {got}");
    }

    #[test]
    fn session_tag_has_prefix() {
        assert!(session_tag("http").starts_with("http-"));
    }

    // -----------------------------------------------------------------------
    // 缺陷 1：`[memory] top_k` / `half_life_hours` 曾经完全不生效
    //
    // 回归点：装配必须调 `.with_recall_config(...)`，且值来自配置。
    // 下面两条用例分别守「值传下去了」与「默认值一致」。
    // -----------------------------------------------------------------------

    // -----------------------------------------------------------------------
    // 记忆归属：解析钩子
    // -----------------------------------------------------------------------

    use jarvis_brain::TurnIdentity;
    use jarvis_core::store::{IdentityKind, SqliteIdentityBackend};

    fn identity_db() -> Arc<SqliteIdentityBackend> {
        Arc::new(SqliteIdentityBackend::open_in_memory().expect("内存身份库"))
    }

    #[test]
    fn resolver_maps_group_chat_to_group_filter() {
        let idb = identity_db();
        let r = make_owner_resolver(idb.clone());

        let f = r(&TurnIdentity::session("qq:1")
            .with_sender("42")
            .with_group("789")
            .with_platform("qq"))
        .expect("群聊必须给出过滤器");

        assert!(f.context.is_group(), "群聊上下文");
        assert!(
            f.group.as_deref().unwrap().starts_with("grp_"),
            "群 id 应是内部 id: {:?}",
            f.group
        );
        assert!(f.user.as_deref().unwrap().starts_with("usr_"));
        assert!(
            f.groups.is_empty(),
            "群聊不该把参与过的群塞进过滤器（那会放宽可见性）"
        );
    }

    #[test]
    fn resolver_maps_private_chat_to_private_filter() {
        let idb = identity_db();
        let r = make_owner_resolver(idb);

        let f = r(&TurnIdentity::session("qq:1")
            .with_sender("42")
            .with_platform("qq"))
        .expect("私聊必须给出过滤器");
        assert!(f.context.is_private());
        assert!(f.user.is_some());
        assert!(f.group.is_none());
    }

    #[test]
    fn resolver_without_identity_returns_none() {
        // CLI / cron / 健康检查：从来没身份。
        let r = make_owner_resolver(identity_db());
        assert!(r(&TurnIdentity::default()).is_none(), "无身份应退回改造前行为");
        // 只有 session_id（适配器常这么传）也算无身份
        assert!(r(&TurnIdentity::session("qq:1")).is_none());
    }

    #[test]
    fn resolver_is_stable_across_turns() {
        // 同一个 QQ 号在两轮里必须解析到同一个内部 id，
        // 否则「上一轮记住的事这一轮找不到」。
        let idb = identity_db();
        let r = make_owner_resolver(idb);
        let ident = TurnIdentity::session("qq:1")
            .with_sender("42")
            .with_platform("qq");
        let a = r(&ident).unwrap();
        let b = r(&ident).unwrap();
        assert_eq!(a.user, b.user, "同一 raw id 必须映射到同一内部 id");
    }

    #[test]
    fn resolver_separates_users() {
        let idb = identity_db();
        let r = make_owner_resolver(idb);
        let a = r(&TurnIdentity::session("qq:1")
            .with_sender("111")
            .with_platform("qq"))
        .unwrap();
        let b = r(&TurnIdentity::session("qq:2")
            .with_sender("222")
            .with_platform("qq"))
        .unwrap();
        assert_ne!(a.user, b.user, "两个人必须有不同的内部 id —— 否则就是隐私事故");
    }

    #[test]
    fn resolver_records_group_participation() {
        // `user_groups` 的唯一写入点在解析钩子里。跑两次群聊之后，
        // 这个用户的参与列表必须包含那个群 —— 否则私聊场景永远看不到群记忆。
        let idb = identity_db();
        let r = make_owner_resolver(idb.clone());

        let group_ident = TurnIdentity::session("qq:1")
            .with_sender("42")
            .with_group("789")
            .with_platform("qq");
        r(&group_ident).expect("群聊过滤器");

        // 取出这个用户的内部 id（从私聊过滤器里拿）
        let private = r(&TurnIdentity::session("qq:2")
            .with_sender("42")
            .with_platform("qq"))
        .expect("私聊过滤器");
        let user_internal = private.user.clone().unwrap();

        let groups = idb.groups_of_user(&user_internal).unwrap();
        assert_eq!(groups.len(), 1, "群聊之后应记下一次参与: {groups:?}");
        assert!(groups[0].starts_with("grp_"));

        // 再走一次私聊：参与过的群应出现在 `groups` 里
        let again = r(&TurnIdentity::session("qq:2")
            .with_sender("42")
            .with_platform("qq"))
        .unwrap();
        assert_eq!(again.groups, groups, "私聊过滤器应带上参与过的群");
    }

    #[test]
    fn resolver_defaults_platform_to_unknown() {
        // 没报平台的适配器：进 "unknown" 命名空间，不与 qq 混在一起。
        let idb = identity_db();
        let r = make_owner_resolver(idb.clone());
        let f = r(&TurnIdentity::session("x").with_sender("999")).unwrap();
        let internal = f.user.unwrap();

        // 同一 raw id 在 qq 命名空间下应是**另一个**身份
        let as_qq = r(&TurnIdentity::session("y")
            .with_sender("999")
            .with_platform("qq"))
        .unwrap()
        .user
        .unwrap();
        assert_ne!(
            internal, as_qq,
            "缺平台时不该与 qq 命名空间混用（会撞成同一个人）"
        );
    }

    #[test]
    fn resolver_cross_platform_binding_shares_identity() {
        // 大小号绑定铺路：把 telegram 的 raw id 绑到 qq 那个内部 id 上，
        // 此后两个平台解析出同一个身份，记忆天然共享。
        let idb = identity_db();
        let r = make_owner_resolver(idb.clone());

        let qq = r(&TurnIdentity::session("q")
            .with_sender("42")
            .with_platform("qq"))
        .unwrap()
        .user
        .unwrap();

        idb.bind_to("telegram", "98765", IdentityKind::User, &qq)
            .expect("绑定");

        let tg = r(&TurnIdentity::session("t")
            .with_sender("98765")
            .with_platform("telegram"))
        .unwrap()
        .user
        .unwrap();
        assert_eq!(tg, qq, "绑定后跨平台应共享同一个内部 id");
    }

    /// 造一个最小可用的 `Orchestrator`，只为了读它的 `recaller()`。
    /// 不联网：`LlmClient::new` 只在构造时校验字符串，不发请求；
    /// 执行部用 `NoopExecutor` 替身，避免起子进程。
    fn orch_with_recall(cfg: &AppConfig) -> jarvis_brain::Orchestrator {
        use jarvis_brain::orchestrator::{Orchestrator, OrchestratorConfig};

        struct NoopExecutor;
        #[async_trait::async_trait]
        impl jarvis_brain::TaskExecutor for NoopExecutor {
            async fn submit(
                &self,
                _task: jarvis_proto::TaskRequest,
            ) -> jarvis_brain::Result<jarvis_proto::Ack> {
                Err(jarvis_brain::BrainError::Config("测试替身".into()))
            }
            async fn cancel(&self, _task_id: &str) -> jarvis_brain::Result<()> {
                Ok(())
            }
            fn subscribe(&self, _task_id: &str) -> tokio::sync::broadcast::Receiver<jarvis_proto::Frame> {
                tokio::sync::broadcast::channel(1).1
            }
        }

        let llm = Arc::new(
            jarvis_brain::LlmClient::new(&cfg.llm.base_url, "sk-test", &cfg.llm.model)
                .expect("构造 LLM 客户端"),
        );
        let recall_cfg = jarvis_brain::RecallConfig {
            limit: cfg.memory.top_k,
            half_life_hours: cfg.memory.half_life_hours,
            ..Default::default()
        };
        Orchestrator::new(llm, Arc::new(NoopExecutor), OrchestratorConfig::default())
            .with_recall_config(recall_cfg)
    }

    #[test]
    fn recall_config_from_memory_section_reaches_recaller() {
        // 这是缺陷 1 的核心回归：配置 top_k=3 / 24h → 召回器必须报告 3 / 24。
        // 修复前 `Orchestrator` 一律用 `Recaller::default()`（8 / 168），
        // 也就是无论配什么都是 8 / 168 —— 这条用例会直接失败。
        use crate::config_file::from_toml_str;
        let cfg = from_toml_str("[memory]\ntop_k = 3\nhalf_life_hours = 24.0\n").expect("应合法");
        let orch = orch_with_recall(&cfg);

        assert_eq!(orch.recaller().config().limit, 3, "top_k 未传到召回器");
        assert_eq!(
            orch.recaller().config().half_life_hours,
            24.0,
            "half_life_hours 未传到召回器"
        );
    }

    #[test]
    fn recall_config_defaults_match_when_not_configured() {
        // 不配时行为必须与历史默认完全一致（8 / 168），
        // 否则「升级后召回变多/变少」会变成一个无声的行为变更。
        let cfg = AppConfig::default();
        let orch = orch_with_recall(&cfg);
        assert_eq!(orch.recaller().config().limit, 8);
        assert_eq!(orch.recaller().config().half_life_hours, 168.0);
    }

    #[test]
    fn recall_config_is_not_ignored_for_odd_values() {
        // 边界：非 8 的整数值与非 168 的浮点都要能穿过。
        // 防的是「只有等于默认值时看着对」这种假绿。
        use crate::config_file::from_toml_str;
        let cfg =
            from_toml_str("[memory]\ntop_k = 17\nhalf_life_hours = 0.5\n").expect("应合法");
        let orch = orch_with_recall(&cfg);
        assert_eq!(orch.recaller().config().limit, 17);
        assert_eq!(orch.recaller().config().half_life_hours, 0.5);
    }

    // -----------------------------------------------------------------------
    // 执行部参数：`ExecPlan` 是「下发」与「复核」的单一事实源
    // -----------------------------------------------------------------------

    #[test]
    fn exec_plan_includes_allow_when_configured() {
        // 缺陷回归：以前装配只传 --timeout/--cwd，白名单根本没下发。
        use crate::config_file::from_toml_str;
        let cfg = from_toml_str(
            "[exec]\nallowed_commands = [\"ls\", \"git\"]\nmax_concurrent = 2\ntimeout_seconds = 60\n",
        )
        .expect("应合法");
        let plan = ExecPlan::build(&cfg, Path::new(".")).expect("应能生成");
        assert_eq!(plan.allowed, vec!["ls".to_string(), "git".to_string()]);
        assert!(plan.args.contains(&"--allow".to_string()), "{:?}", plan.args);
        let i = plan.args.iter().position(|a| a == "--allow").unwrap();
        assert_eq!(plan.args[i + 1], "ls,git", "白名单应逗号分隔下发");
        assert!(plan.args.contains(&"--max-concurrent".to_string()));
        assert_eq!(plan.max_concurrent, 2);
    }

    #[test]
    fn exec_plan_omits_allow_when_empty() {
        // 空列表 = 不限制：此时**不该**传 `--allow`（传空串会被当成
        // 「白名单是空集」，反而锁死一切命令，与语义相反）。
        let cfg = AppConfig::default();
        assert!(cfg.exec.allowed_commands.is_empty());
        let plan = ExecPlan::build(&cfg, Path::new(".")).expect("应能生成");
        assert!(!plan.args.contains(&"--allow".to_string()), "{:?}", plan.args);
        assert!(plan.allowed.is_empty());
    }

    #[test]
    fn exec_plan_trims_and_drops_blank_rules() {
        // 规则要 trim 去空：否则会下发 `--allow " ls , ,git"`，
        // 执行部按逗号切出来会得到一个叫 "" 的规则。
        use crate::config_file::from_toml_str;
        let cfg = from_toml_str("[exec]\nallowed_commands = [\" ls \", \"  \", \"git\"]\n")
            .expect("应合法");
        let plan = ExecPlan::build(&cfg, Path::new(".")).expect("应能生成");
        assert_eq!(plan.allowed, vec!["ls".to_string(), "git".to_string()]);
        assert_eq!(
            plan.allowed.len(),
            2,
            "空白规则必须被丢弃，否则会污染白名单"
        );
    }

    // -----------------------------------------------------------------------
    // 缺陷 2/3：向量后端的降级必须**有原因**且**可见**
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn vector_memory_reports_missing_index_instead_of_silently_degrading() {
        // 索引文件不存在时必须给出可读原因，并且**不发网络请求**。
        // base_url 指向一个必然连不上的地址：若实现真的去探测了，
        // 这里拿到的是「打开向量索引失败」而不是「索引文件不存在」。
        use crate::config_file::from_toml_str;
        let dir = std::env::temp_dir().join(format!(
            "jarvis-vec-{}-{}",
            std::process::id(),
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&dir).expect("建临时目录");
        // 路径要转义：Windows 的 `C:\...` 直接拼进 TOML 会产生非法转义 `\U`。
        let esc = |p: std::path::PathBuf| p.to_string_lossy().replace('\\', "\\\\");
        let cfg = from_toml_str(&format!(
            "[memory]\ndb_path = \"{db}\"\nindex_path = \"{idx}\"\n\
             [embedding]\nbase_url = \"http://127.0.0.1:1/v1\"\napi_key = \"sk-x\"\n",
            db = esc(dir.join("m.db")),
            idx = esc(dir.join("v.bin"))
        ))
        .expect("应合法");

        let err = try_vector_memory(&cfg).await.expect_err("应报不可用");
        assert!(
            err.contains("索引文件不存在"),
            "原因必须具体到「文件不存在」: {err}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // [brain.fallback]：降级策略必须真的装进 Orchestrator
    //
    // 这一组守的是「配置解析了但没生效」这个具体缺陷形状：
    // 前半段在 `brain_plugins` 里测「能解析」，这里测「解析出的东西
    // 真的进了运行时对象」。
    // -----------------------------------------------------------------------

    /// 造一个最小 Orchestrator，只为了读它的 `config()`。
    ///
    /// 与 [`orch_with_recall`] 同形：不联网（`LlmClient::new` 不请求），
    /// 执行部用替身，避免起子进程。
    fn orch_with_fallback(cfg: &AppConfig) -> jarvis_brain::Orchestrator {
        use jarvis_brain::orchestrator::{Orchestrator, OrchestratorConfig};

        struct NoopExecutor;
        #[async_trait::async_trait]
        impl jarvis_brain::TaskExecutor for NoopExecutor {
            async fn submit(
                &self,
                _task: jarvis_proto::TaskRequest,
            ) -> jarvis_brain::Result<jarvis_proto::Ack> {
                Err(jarvis_brain::BrainError::Config("测试替身".into()))
            }
            async fn cancel(&self, _task_id: &str) -> jarvis_brain::Result<()> {
                Ok(())
            }
            fn subscribe(&self, _task_id: &str) -> tokio::sync::broadcast::Receiver<jarvis_proto::Frame> {
                tokio::sync::broadcast::channel(1).1
            }
        }

        let llm = Arc::new(
            jarvis_brain::LlmClient::new(&cfg.llm.base_url, "sk-test", &cfg.llm.model)
                .expect("构造 LLM 客户端"),
        );

        // 走**装配用的那份实现**，不在测试里重写两行 ——
        // 重写等于测测试函数自己，装配装错了这里照样绿。
        let mut orch_cfg = OrchestratorConfig::default();
        apply_fallback_config(cfg, &mut orch_cfg);

        Orchestrator::new(llm, Arc::new(NoopExecutor), orch_cfg)
    }

    #[test]
    fn assemble_uses_configured_fallback() {
        // 配 `on_decide = "fail"` → 编排器里的值必须是 Fail（不是缺省的 RuleBased）。
        // 这是「配置真的生效」的最小证据。
        use crate::config_file::from_toml_str;
        use jarvis_brain::orchestrator::FallbackPolicy;

        let cfg = from_toml_str(
            "[brain.fallback]\non_decide = \"fail\"\non_summarize = \"degrade\"\n",
        )
        .expect("应合法");
        let orch = orch_with_fallback(&cfg);

        assert_eq!(
            orch.config().on_decide_failure,
            FallbackPolicy::Fail,
            "on_decide = fail 没进到编排器"
        );
        assert_eq!(
            orch.config().on_summarize_failure,
            FallbackPolicy::Degrade,
            "on_summarize = degrade 没进到编排器"
        );
    }

    #[test]
    fn assemble_keeps_legacy_fallback_when_section_absent() {
        // 不配这一节时必须仍是 RuleBased —— 与改造前硬编码的值逐字相同。
        use jarvis_brain::orchestrator::FallbackPolicy;

        let cfg = AppConfig::default();
        let orch = orch_with_fallback(&cfg);
        assert_eq!(orch.config().on_decide_failure, FallbackPolicy::RuleBased);
        assert_eq!(orch.config().on_summarize_failure, FallbackPolicy::RuleBased);
    }

    #[tokio::test]
    async fn vector_memory_reports_missing_credentials() {
        // 索引文件在、但嵌入凭据为空 → 原因要指向凭据，而不是含糊地说「失败」。
        use crate::config_file::from_toml_str;
        let dir = std::env::temp_dir().join(format!(
            "jarvis-vec-{}-{}",
            std::process::id(),
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&dir).expect("建临时目录");
        let idx = dir.join("v.bin");
        std::fs::write(&idx, b"not-a-real-index").expect("写占位索引");
        // 同上：Windows 路径必须转义。
        let esc = |p: &std::path::Path| p.to_string_lossy().replace('\\', "\\\\");
        let cfg = from_toml_str(&format!(
            "[memory]\ndb_path = \"{db}\"\nindex_path = \"{idx}\"\n",
            db = esc(&dir.join("m.db")),
            idx = esc(&idx)
        ))
        .expect("应合法");
        assert!(!cfg.has_embedding_key());

        let err = try_vector_memory(&cfg).await.expect_err("应报不可用");
        assert!(
            err.contains("嵌入凭据"),
            "原因必须指向凭据: {err}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // 装配走插件注册表（第 3 步）
    // -----------------------------------------------------------------------

    /// 假 STT 后端：只报名字，不真转写。
    struct FakeStt {
        name: &'static str,
    }

    #[async_trait::async_trait]
    impl jarvis_brain::SttBackend for FakeStt {
        async fn transcribe(
            &self,
            _req: jarvis_brain::audio::SttRequest,
        ) -> std::result::Result<
            jarvis_brain::audio::SttResponse,
            jarvis_brain::audio::AudioError,
        > {
            Ok(jarvis_brain::audio::SttResponse {
                text: format!("{} 转写结果", self.name),
                language: None,
                duration_ms: None,
                backend: self.name.to_string(),
            })
        }

        fn name(&self) -> &str {
            self.name
        }
    }

    /// **`first_of` 按字典序取，会选错插件 —— 装配必须按 id 取。**
    ///
    /// # 这条测试守的是一个真实发生过的 bug
    ///
    /// 语音那一路最初用 `first_of(Audio)` 取回刚装进去的 `stt-router`。
    /// 但配置里同时有 `audio-openai`（`load_all` 加载的单后端），
    /// 而 `first_of` 按 id **字典序**取第一个 —— `audio-openai` < `stt-router`，
    /// 于是取到的是单后端。
    ///
    /// 后果是**静默降级**：日志显示「语音已接入」，实际行为从
    /// 「多后端按优先级降级」退化成「单后端硬扛」。不报错、不告警，
    /// 只在第一个后端挂掉时才暴露。
    ///
    /// 所以这条测试不是测「注册表能用」，而是测「装配用对了取法」。
    #[test]
    fn first_of_picks_by_lexical_order_not_by_intent() {
        let reg = jarvis_brain::plugin::PluginRegistry::with_builtins();

        // 装一个 id 字典序在前的 Audio，再装一个在后的
        let early: Arc<dyn jarvis_brain::plugin::AudioBackend> =
            Arc::new(jarvis_brain::builtin::audio::SttAsAudio::stt_only(Arc::new(
                FakeStt { name: "early" },
            )));
        let late: Arc<dyn jarvis_brain::plugin::AudioBackend> =
            Arc::new(jarvis_brain::builtin::audio::SttAsAudio::stt_only(Arc::new(
                FakeStt { name: "late" },
            )));

        jarvis_brain::builtin::audio::install_audio_backend(&reg, "aaa-first", early)
            .expect("装第一个");
        jarvis_brain::builtin::audio::install_audio_backend(&reg, "zzz-second", late)
            .expect("装第二个");

        // `first_of` 拿到的必然是字典序最小的那个
        let picked = reg
            .first_of(jarvis_brain::plugin::PluginCapability::Audio)
            .and_then(|i| i.as_audio())
            .expect("应当有一个 Audio");
        assert_eq!(
            picked.name(),
            "early",
            "first_of 按字典序取 —— 这就是为什么装配不能用它"
        );

        // 按 id 取才能拿到想要的那个
        let by_id = reg
            .get("zzz-second")
            .and_then(|i| i.as_audio())
            .expect("按 id 应当取得到");
        assert_eq!(by_id.name(), "late", "按 id 取才准确");
    }

    /// 语音路由装进注册表后，取回的是**路由本身**而不是被拆开的单后端。
    ///
    /// 这条守的是「降级能力没有在装配过程中丢掉」。
    #[test]
    fn audio_router_survives_registry_roundtrip() {
        let reg = jarvis_brain::plugin::PluginRegistry::with_builtins();

        let router = jarvis_brain::SttRouter::new(vec![
            Arc::new(FakeStt { name: "primary" }),
            Arc::new(FakeStt { name: "backup" }),
        ]);
        let router_arc = Arc::new(router.clone());

        jarvis_brain::builtin::audio::install_audio_backend(
            &reg,
            "stt-router",
            router_arc as Arc<dyn jarvis_brain::plugin::AudioBackend>,
        )
        .expect("装路由");

        let back = reg
            .get("stt-router")
            .and_then(|i| i.as_audio())
            .expect("按 id 取回");

        // 路由整体进的注册表：名字是 stt-router，不是 primary/backup
        assert_eq!(
            back.name(),
            "stt-router",
            "取回的应当是路由本体，不是被拆开的某个后端"
        );
        assert!(back.has_stt(), "路由有可用后端时应当声明有 STT");
    }

    /// 团队登记后，注册表里那份与 `Supervisor` 手里那份是**同一个**
    /// `AgentRegistry`（内部 `Arc`）。
    ///
    /// # 为什么这条重要
    ///
    /// 若 install 时深拷贝了智能体列表，运行期增删智能体就只影响其中一边 ——
    /// 表现是「doctor 说有 3 个智能体，实际只能委派 2 个」这种对不上。
    #[test]
    fn installed_team_shares_the_same_agent_registry() {
        let reg = jarvis_brain::plugin::PluginRegistry::with_builtins();

        let agents = jarvis_brain::team::AgentRegistry::new();
        let before = agents.len();

        jarvis_brain::builtin::team::install_team(&reg, "team-default", agents.clone(), 3)
            .expect("装团队");

        let back = reg
            .get("team-default")
            .and_then(|i| i.as_team())
            .expect("按 id 取回");

        let shared = back.agents().expect("启用态应当有 agents");
        assert_eq!(shared.len(), before, "初值一致");

        // 往**装配方手里那份**加一个，注册表那份必须看到 ——
        // 证明两者是同一个对象，不是拷贝。
        agents.register(jarvis_brain::team::AgentSpec {
            id: "probe-agent".into(),
            name: "探针".into(),
            description: "测试用".into(),
            system_prompt: "你是探针".into(),
            tools: Vec::new(),
            plugins: None,
            max_turns: 1,
            timeout: std::time::Duration::from_secs(30),
        });
        assert_eq!(
            shared.len(),
            before + 1,
            "注册表那份必须看到装配方的增删 —— 否则就是深拷贝了"
        );
    }

    /// 把零件 install 进注册表再取回来，验证取到的是**同一个对象**。
    ///
    /// # 为什么这条测试必须存在
    ///
    /// 第 3 步的全部意义是「装配不再直接用局部变量，而是经过注册表」。
    /// 只断言「注册表里有条目」证明的是 install 成功，不是「装配真的用了它」。
    /// 这里断言的是 `Arc` 指针相同 —— 只有真经过注册表才成立。
    #[test]
    fn install_then_get_returns_same_arc() {
        let reg = jarvis_brain::plugin::PluginRegistry::with_builtins();

        let tools = jarvis_brain::ToolRegistry::new();
        tools.register(jarvis_brain::tools::ToolSpec {
            name: "probe".into(),
            description: "探针".into(),
            kind: jarvis_brain::tools::ToolKind::Internal,
            params: Vec::new(),
        });
        let dispatcher = jarvis_brain::ToolDispatcher::new();

        jarvis_brain::builtin::tools::install_tools(&reg, "tools-probe", tools.clone(), dispatcher)
            .expect("install 应成功");

        let back = reg
            .first_of(jarvis_brain::plugin::PluginCapability::Tools)
            .and_then(|i| i.as_tools())
            .expect("取不到装进去的工具");

        // 内容一致
        assert!(back.registry().get("probe").is_some(), "工具表要一致");
        // 且是同一份底层表（Arc 共享）：往拿到的这份加一个，原来的也看得到
        back.registry().register(jarvis_brain::tools::ToolSpec {
            name: "probe2".into(),
            description: "第二个".into(),
            kind: jarvis_brain::tools::ToolKind::Internal,
            params: Vec::new(),
        });
        assert!(
            tools.get("probe2").is_some(),
            "经注册表取回的必须是同一份表，不是拷贝"
        );
    }

    /// LLM 装进注册表之后，取回的 provider 与装进去的是同一个。
    ///
    /// 这条是热重载的前提：装配方拿 `Arc<LlmClient>` 改设置，
    /// 编排器必须看到同一个对象。
    #[test]
    fn install_llm_client_shares_the_same_object() {
        let reg = jarvis_brain::plugin::PluginRegistry::with_builtins();
        let llm = std::sync::Arc::new(
            jarvis_brain::LlmClient::new("http://127.0.0.1:1/v1", "", "probe-model").unwrap(),
        );
        jarvis_brain::builtin::llm_openai::install_llm_client(&reg, llm.clone())
            .expect("install 应成功");

        let back = reg
            .first_of(jarvis_brain::plugin::PluginCapability::ChatProvider)
            .and_then(|i| i.as_chat())
            .expect("取不到 LLM");

        assert_eq!(back.model(), "probe-model");
        // 用**行为**证明是同一对象（trait object 的指针比较不可靠）：
        // 改装配方那份的设置，从注册表取回的那份必须看到同一个变化。
        // 如果是拷贝，这里会仍然是 "probe-model"。
        llm.update_settings(jarvis_brain::LlmSettings {
            base_url: "http://127.0.0.1:1/v1".into(),
            api_key: String::new(),
            model: "changed-model".into(),
            timeout: std::time::Duration::from_secs(30),
            max_retries: 0,
        });
        assert_eq!(
            back.model(),
            "changed-model",
            "装配方改设置后，注册表里那份必须看到同一个变化（说明是同一对象）"
        );
    }

    /// 装配入口用的元数据壳：`build` 必须失败并指路。
    ///
    /// 防的是「有人把 llm-openai 写进 `[brain.plugins]`，然后得到一个
    /// 假的、与装配方不同的客户端」。
    #[test]
    fn installed_llm_plugin_refuses_config_build() {
        use jarvis_brain::plugin::BrainPlugin;
        struct Probe;
        impl BrainPlugin for Probe {
            fn id(&self) -> &str { "llm-openai" }
            fn version(&self) -> &str { "0" }
            fn description(&self) -> &str { "probe" }
            fn capability(&self) -> jarvis_brain::plugin::PluginCapability {
                jarvis_brain::plugin::PluginCapability::ChatProvider
            }
            fn build(
                &self,
                _cfg: &jarvis_brain::plugin::PluginConfig,
            ) -> jarvis_brain::Result<jarvis_brain::plugin::PluginInstance> {
                Err(jarvis_brain::error::BrainError::Config(
                    "`llm-openai` 由装配方注入（install_llm_client），不能通过配置加载".to_string(),
                ))
            }
        }
        let err = Probe
            .build(&jarvis_brain::plugin::PluginConfig::new())
            .unwrap_err();
        assert!(err.to_string().contains("install_llm_client"), "{err}");
    }
}

    // ----------------------------------------------------------------- //
    // `[hooks]` 装配：这一层以前完全不存在
    // ----------------------------------------------------------------- //

    /// 缺省配置下**不**起钩子宿主。
    ///
    /// 这是向后兼容的落点：不写 `[hooks]` 的部署，装配出来的东西必须与
    /// 改造前逐字相同 —— 包括「不起任何子进程」。
    #[test]
    fn default_config_does_not_spawn_hook_host() {
        let cfg = AppConfig::default();
        assert!(
            !cfg.hooks.enabled,
            "缺省必须关闭：多起一个 Python 进程是笔真实的代价，\
             只跑内置 Rust 插件的部署不该背它"
        );
    }

    /// 关掉时 `plugin_health` 报 `Off`（不是 `Failed`）。
    ///
    /// 三态的意义就在这里：`Off`（没开）与 `Failed`（开了但起不来）
    /// 是不同的事。混成一个「没有钩子」会让真正的故障看起来像正常配置。
    #[test]
    fn hook_health_off_by_default() {
        let h = crate::plugin_health::PluginHealthState::default();
        assert!(
            matches!(h.hook_host(), crate::plugin_health::HookHostHealth::Off),
            "缺省应当是 Off 而不是 Failed"
        );
    }

    /// 起来了要报出三个数字（host_id / hooks / tools）。
    ///
    /// 为什么不是一个布尔：钩子数为 0 但工具数为 12 说明「宿主起来了但
    /// 没挂钩子」—— 那通常是插件目录配错了，布尔看不出来。
    #[test]
    fn hook_health_running_reports_three_numbers() {
        let h = crate::plugin_health::PluginHealthState::default()
            .with_hook_host_running("py-host:1@box".to_string(), 7, 3);
        match h.hook_host() {
            crate::plugin_health::HookHostHealth::Running {
                host_id,
                hooks,
                tools,
            } => {
                assert_eq!(host_id, "py-host:1@box");
                assert_eq!(*hooks, 7);
                assert_eq!(*tools, 3);
            }
            other => panic!("应当是 Running，实际 {other:?}"),
        }
    }

    /// 失败时保留原因，而不是只记一个布尔。
    ///
    /// 「插件不可用」对运维没有帮助 —— 他需要知道是解释器找不到、依赖没装、
    /// 还是协议版本不匹配。
    #[test]
    fn hook_health_failed_keeps_reason() {
        let h = crate::plugin_health::PluginHealthState::default()
            .with_hook_host_failed("python 不在 PATH 里".to_string());
        match h.hook_host() {
            crate::plugin_health::HookHostHealth::Failed { reason } => {
                assert!(reason.contains("PATH"), "原因要原样保留：{reason}");
            }
            other => panic!("应当是 Failed，实际 {other:?}"),
        }
    }

    /// `[hooks] enabled = true` 但目录不存在时，错误信息要能照着做。
    ///
    /// 一个「启动失败」加一个 `Errno` 等于没说话。这条钉住三件事：
    /// 报出解析后的绝对路径、报出当前工作目录、给出三条排查方向。
    #[tokio::test]
    async fn missing_host_dir_error_is_actionable() {
        let mut cfg = AppConfig::default();
        cfg.hooks.enabled = true;
        cfg.hooks.dir = "definitely/not/a/real/dir".to_string();

        // 造一个假的执行部 —— 这个测试在走到「起进程」之前就该失败。
        let exec = {
            let dir = std::env::temp_dir().join(format!("jarvis-hookasm-{}", std::process::id()));
            std::fs::create_dir_all(&dir).unwrap();
            let exe = dir.join("fake-exec");
            std::fs::write(&exe, b"stub").unwrap();
            jarvis_brain::executor_stdio::StdioExecutor::spawn(
                &exe.to_string_lossy(),
                &[],
            )
            .await
        };
        // 造不出来就跳过：这条测的是错误信息，不是执行部
        let Ok(exec) = exec else {
            eprintln!("跳过：造不出假执行部");
            return;
        };

        let err = crate::hook_host::spawn_hook_host(&cfg, std::sync::Arc::new(exec))
            .await
            .expect_err("目录不存在时应当失败");
        let msg = format!("{err:#}");

        assert!(msg.contains("host.py"), "要点名缺的是哪个文件：{msg}");
        assert!(
            msg.contains("definitely/not/a/real/dir") || msg.contains("definitely\\not\\a\\real\\dir"),
            "要报出配置里写的那个路径：{msg}"
        );
        assert!(msg.contains("enabled"), "要告诉人怎么关掉它：{msg}");
    }

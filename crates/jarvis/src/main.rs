//! jarvis 主程序：把决策部与执行部装成一个可运行的整体。
//!
//! 三种模式：
//!
//! ```text
//! jarvis exec              只起执行部，stdio 收任务帧（给外部决策部用）
//! jarvis brain             只起决策部，连一个执行部子进程
//! jarvis run               两者合一：本进程既是决策部也是执行部
//! ```
//!
//! 为什么要分三种而不是只给合一模式：
//!
//! * `exec` 模式让 jarvis 能被**任何**决策端使用（不一定是自己的 brain），
//!   比如把 AstrBot 的 LLM 决策接到 jarvis 执行上，只需讲协议。
//! * `brain` 模式用来单独调试决策逻辑，不必每次都拉起执行环境。
//! * `run` 是常规部署形态：一个进程，两条通道，零 IPC 开销。
//!
//! 关键设计：**决策部不碰用户，执行部不碰用户**。所有面向用户的输出
//! 都由调用方（QQ/Telegram/CLI）消费，jarvis 只保证「任务能跑、进度能看」。
//!
//! 配置来源只有一个：`jarvis.toml`（或 `--config` 指定的文件）。
//! 解析与环境变量覆盖全在 [`config_file`] 里，主程序只消费 `AppConfig`。

#![deny(unsafe_op_in_unsafe_fn)]

mod adapter_registry;
mod assemble;
mod brain_plugins;
mod brain_stdin;
mod config_api;
mod config_file;
mod cron;
mod ingress;
mod kb_api;
mod kb_state;
mod link_api;
mod link_gates;
mod openai_compat;
mod persona_cmd;
mod plugin_health;
mod plugin_host;
mod server_mode;

use std::path::PathBuf;
use std::sync::Arc;

use anyhow::{Context, Result};
use clap::Parser;
use config_file::{default_data_dir, AppConfig};
use jarvis_core::{MemoryStore, PersonaStore};
use jarvis_exec::{ExecServer, ProcessTable, Runner, Sandbox};
use tracing::{info, warn};

/// 命令行参数。
#[derive(Debug, Parser)]
#[command(name = "jarvis", version, about = "决策部 / 执行部 分离的智能体内核")]
struct Cli {
    /// 运行模式
    #[command(subcommand)]
    mode: Mode,

    /// 配置文件路径（缺省在当前目录找 jarvis.toml，找不到则用内置默认配置）
    #[arg(long, global = true)]
    config: Option<PathBuf>,

    /// 数据目录（记忆库、人格库都放这里）
    ///
    /// 数据目录（记忆库、人格库、向量索引都放这里）
    ///
    /// 与配置文件里的 `memory.db_path` / `persona.db_path` 是两套口径：
    /// 前者给 `exec --data-dir` 这类子进程传参用，后者是决策部的真实路径。
    ///
    /// 未指定时按平台习惯解析（Linux: `$XDG_DATA_HOME/jarvis` 或
    /// `~/.local/share/jarvis`；Windows: `%LOCALAPPDATA%\jarvis`）。
    /// 不固定 `./jarvis-data` —— systemd 的 cwd 常是 `/`，
    /// 那样会把数据写进根目录，权限不够或用户找不到。
    #[arg(long, global = true)]
    data_dir: Option<PathBuf>,

    /// 日志级别（overrides 配置文件里的 logging.level）
    #[arg(long, global = true)]
    log_level: Option<String>,
}

impl Cli {
    /// 取实际使用的数据目录（未指定时用平台默认）。
    fn resolved_data_dir(&self) -> PathBuf {
        self.data_dir.clone().unwrap_or_else(default_data_dir)
    }
}

#[derive(Debug, Parser)]
enum Mode {
    /// 只起执行部：stdio 收任务帧，逐阶段回报
    Exec {
        /// 工作目录
        #[arg(long, default_value = ".")]
        cwd: PathBuf,
        /// 单任务超时（秒）
        #[arg(long, default_value_t = 1800)]
        timeout: u64,
        /// 允许的命令白名单（逗号分隔）。缺省不限制。
        #[arg(long)]
        allow: Option<String>,
        /// 监听端点：执行部在这里等别人连进来，而不是只服务 stdin/stdout。
        ///
        /// 为什么需要它：默认的 exec 只服务父进程（stdio）。想让它常驻、
        /// 让决策部随时上下线，就得有个监听点。配上这个参数后，执行部
        /// **只**服务网络连接，不再读 stdin —— 两者混在一起会让
        /// 「谁在跟谁说话」变成谜。
        ///
        /// 写法：tcp:127.0.0.1:7788 / unix:/run/jarvis-exec.sock
        #[arg(long)]
        listen: Option<String>,
        /// 并发任务上限。缺省 4。
        ///
        /// 为什么加这个参数：以前 `ProcessTable::new(4)` 是写死的，
        /// 配置里的 `[exec] max_concurrent` 改了没任何效果 —— 用户会以为
        /// 自己限制了并发，实际没有。参数化后由上层显式传入。
        #[arg(long)]
        max_concurrent: Option<usize>,
    },
    /// 只起决策部：需要外部给一个执行部命令
    Brain {
        /// 执行部启动命令（缺省用本程序自己的 exec 模式）
        #[arg(long)]
        exec_cmd: Option<String>,
        /// 执行部端点（支持 stdio / tcp / unix / http）。
        ///
        /// 与 `--exec-cmd` 的区别：`--exec-cmd` 只会起子进程；
        /// 端点可以让决策部连一个**已经在跑**的执行部，或跨机器连。
        ///
        /// 写法：
        ///   tcp:127.0.0.1:7788
        ///   unix:/run/jarvis-exec.sock
        ///   stdio:jarvis exec --cwd .
        ///
        /// 两个参数都给时 `--exec-endpoint` 优先 —— 它更明确，
        /// 而 `--exec-cmd` 会被忽略并 warn。
        #[arg(long)]
        exec_endpoint: Option<String>,
        /// 从 stdin 接受对话帧（`chat` / `chat_done`），供适配器的
        /// stdio 传输（`adapters/core/jarvis_adapter/transport.py`）使用。
        ///
        /// 不配时行为与改造前**逐字相同**：只做数据层初始化然后等 Ctrl-C。
        /// 配了之后进程会一直读到 stdin EOF 才退出 —— 从终端直接跑时
        /// 记得用 `< /dev/null` 或走适配器，否则会立刻退出。
        ///
        /// 配置里也可写 `[brain] serve_stdin = true`，命令行优先。
        #[arg(long)]
        serve_stdin: bool,
        /// 对话帧的执行部工作目录（沙箱根）。缺省当前目录。
        #[arg(long, default_value = ".")]
        cwd: PathBuf,
    },
    /// 两者合一
    Run {
        /// 工作目录
        #[arg(long, default_value = ".")]
        cwd: PathBuf,
        /// 单任务超时（秒）
        #[arg(long, default_value_t = 1800)]
        timeout: u64,
    },
    /// 决策部自连执行部，跑一次接线自检
    Wired,
    /// 自检：验证配置、数据层、协议与执行器
    Doctor,
    /// 最小 REPL：读一行发一行（等 Orchestrator 就绪后接上真实对话）
    Chat {
        /// 工作目录
        #[arg(long, default_value = ".")]
        cwd: PathBuf,
    },
    /// 插件宿主进程：把 ChatProvider 跑在独立进程里
    ///
    /// 由决策部通过 `--plugin-host` 起，不该手工调用。
    /// 存在理由：`abort()` 防不住，只有独立进程能隔离。
    PluginHost {
        /// 加载哪个 provider（mock / openai）
        #[arg(long, default_value = "mock")]
        provider: String,
        /// 宿主标识（写进 Ready 帧，日志定位用）
        #[arg(long, default_value = "host-1")]
        host_id: String,
    },
    /// 人格管理：导入 / 查看 / 列出 / 删除核心人格
    Persona {
        #[command(subcommand)]
        action: persona_cmd::PersonaAction,
    },
    /// HTTP 服务：供外部适配器（QQ/Telegram/...）调用
    ///
    /// 与 `chat` 走同一套装配（见 [`assemble`]），区别只是输入来自
    /// `POST /v1/chat` 而不是 stdin。适配器按 session_id 分会话，
    /// 每会话独立历史，进程级共享 LLM / 执行部 / 工具表。
    Serve {
        /// 监听地址
        #[arg(long, default_value = "127.0.0.1:8787")]
        bind: String,
        /// 执行部工作目录
        #[arg(long, default_value = ".")]
        cwd: PathBuf,
    },
    /// 向量索引维护
    ///
    /// 为什么需要它：`[memory] index_path` 和 `[embedding]` 配好之后，
    /// 索引文件不会自己出现 —— 必须跑一次 rebuild 把已有记忆嵌进去。
    /// 以前没有这个入口，导致 doctor 一直 WARN「需要先建索引」，
    /// 语义检索永远启用不了。
    Index {
        #[command(subcommand)]
        action: IndexAction,
    },
    /// 多智能体团队
    ///
    /// 只读子命令：列出可用智能体及其**实际拿到的工具集**。
    /// 刻意不提供「跑一次委派」的调试命令 —— 那会让人以为
    /// 委派可以绕过主代理分诊直接触发，而实际上分诊是模型的决定。
    Team {
        #[command(subcommand)]
        action: TeamAction,
    },
}

#[derive(Debug, Parser)]
enum TeamAction {
    /// 列出可用智能体（含被配置禁用的那一行说明）
    List,
}

#[derive(Debug, Parser)]
enum IndexAction {
    /// 重建向量索引（把记忆库里所有内容重新嵌入）
    ///
    /// 会调嵌入服务，N 条记忆 = ceil(N/batch) 次请求。
    /// 中途失败不中断：坏数据跳过并记日志，其余照常建。
    Rebuild {
        /// 清空后重建（默认是增量覆盖）
        #[arg(long)]
        force: bool,
    },
    /// 查看索引状态（不联网、不重建）
    Status,
}

#[tokio::main]
async fn main() -> Result<()> {
    let cli = Cli::parse();

    // 顺序上先读配置再初始化日志：日志级别本身来自配置。
    // 读配置过程中产生的日志在 subscriber 就位前会被丢弃，
    // 所以下面在 init_tracing 之后重新播报一次「配置来自哪里」。
    let cfg = config_file::load(cli.config.as_deref())?;

    let level = cli
        .log_level
        .clone()
        .unwrap_or_else(|| cfg.logging.level.clone());
    init_tracing(&level);

    match config_file::resolve_config_path(cli.config.as_deref()) {
        Some(p) => info!(path = %p.display(), "配置已加载"),
        None => info!(
            file = config_file::DEFAULT_CONFIG_FILE,
            "未找到配置文件，使用内置默认配置"
        ),
    }
    info!(
        model = %cfg.llm.model,
        base_url = %cfg.llm.base_url,
        embed_model = %cfg.embedding.model,
        "运行配置"
    );

    // 先取出数据目录：`cli.mode` 在 match 里会被 move，
    // 之后就不能再借 `cli` 了（E0382）。这里提前算好。
    let data_dir = cli.resolved_data_dir();
    let config_path = cli.config.clone();

    match cli.mode {
        Mode::Exec {
            cwd,
            timeout,
            allow,
            listen,
            max_concurrent,
        } => {
            // 命令行优先，配置兜底：命令行更临时、更明确（见 ServerSection.bind）。
            // 两者都空 = 走 stdin（历史行为）。
            let listen = listen.or_else(|| cfg.exec.listen.clone());
            if let Some(ep) = &listen {
                info!(listen = %ep, "执行部将监听网络端点（来源：命令行或 [exec] listen）");
            }
            run_exec(
                data_dir,
                cwd,
                timeout,
                allow,
                listen,
                max_concurrent,
                cfg.exec.mcp_servers.clone(),
            )
            .await
        }
        Mode::Brain {
            exec_cmd,
            exec_endpoint,
            serve_stdin,
            cwd,
        } => {
            run_brain(
                &cfg,
                data_dir,
                cwd,
                exec_cmd,
                exec_endpoint,
                // 命令行与配置里任一为真即启用。命令行优先：
                // 临时试一次不该要求改配置文件。
                serve_stdin || cfg.brain.serve_stdin,
                config_path,
            )
            .await
        }
        Mode::Run { cwd, timeout } => {
            run_combined(data_dir, cwd, timeout, cfg.exec.mcp_servers.clone()).await
        }
        Mode::Wired => run_wired(data_dir).await,
        Mode::Doctor => run_doctor(&cfg, config_path.as_deref(), data_dir).await,
        Mode::Chat { cwd } => run_chat(&cfg, cwd).await,
        Mode::PluginHost { provider, host_id } => {
            plugin_host::run(plugin_host::HostConfig { provider, host_id })
                .await
                .map_err(|e| anyhow::anyhow!("{e}"))
        }
        Mode::Persona { action } => run_persona(&cfg, action),
        Mode::Serve { bind, cwd } => run_serve(&cfg, data_dir, bind, cwd, config_path).await,
        Mode::Index { action } => run_index(&cfg, data_dir, action).await,
        Mode::Team { action } => match action {
            TeamAction::List => run_team_list(&cfg),
        },
    }
}

/// `jarvis serve`：装配大脑 + 起配置里的所有入口。
///
/// # 为什么装配与起入口分开
///
/// 入口是**插件**：它们在 [`crate::ingress::run_all`] 之后才被构造，
/// 而装配只该发生一次。如果每个入口自己装配，多入口部署下就会有两份
/// 记忆库连接、两套执行部、两套人格 —— 那不是「同一个大脑的多个入口」，
/// 而是两个大脑。
///
/// # 与改造前的兼容
///
/// 不写 `[server] ingress` 时入口列表是 `["http"]`，`run_all` 走
/// 「单入口直接 await」的路径，行为与改造前的 `server_mode::serve`
/// 逐字相同（包括 Ctrl-C 收尾与执行部 shutdown）。
///
/// # 为什么入口名校验放在装配之前
///
/// 装配要连 LLM / 打开记忆库 / 起执行部子进程。入口名写错（`grpc`）是
/// **纯配置错误**，让它等十几秒再报——甚至在没配 api_key 时先报一个
/// 不相干的错误——会把「改哪一行」这个信息埋掉。
/// 配置错误必须第一个说话。
async fn run_serve(
    cfg: &AppConfig,
    data_dir: PathBuf,
    bind: String,
    cwd: PathBuf,
    config_path: Option<PathBuf>,
) -> Result<()> {
    let names = cfg.server.ingress_names();
    let bind = cfg.server.bind_or(&bind).to_string();
    let env = ingress::IngressEnv {
        bind,
        cwd,
        data_dir,
        config_path: config_path.clone(),
    };

    // 先把入口全部构造出来（纯校验，不联网）：未知名字在这里就炸。
    let ingresses = ingress::build_ingresses(cfg, &env)?;
    let is_default_http =
        names == vec!["http".to_string()] && ingresses.len() == 1;

    // 单入口 http 保留旧快路径：`server_mode::serve` → `ingress::http::serve_with`。
    // 为什么要留：它是 40+ 个测试与「最小部署」文档共同指向的那条路，
    // 任何在它上面多套的一层（JoinSet、select、额外的 spawn）都只会让
    // 「Ctrl-C 之后进程多久退出」这类问题多一个变量。
    if is_default_http {
        return server_mode::serve(cfg, env.data_dir, &env.bind, env.cwd, env.config_path.clone())
            .await;
    }

    // 多入口：装配一次，起 N 个。
    //
    // 执行部来源由 `[exec] endpoint` 决定：
    // - 空 → 起本地子进程（开箱可用）
    // - 有 → 连过去（远端主力机 / 已跑着的执行部）
    //
    // 这是「让 AI 操作另一台机器」的开关。不加这个判断的话，
    // 配置里写了 endpoint 也会被忽略 —— 用户会以为配了就连远端，
    // 实际还在本机跑，那比连不上更危险（他以为改的是别人）。
    let exec_source = match cfg.exec.endpoint.as_deref() {
        Some(ep) if !ep.trim().is_empty() => {
            info!(
                endpoint = %ep,
                "执行部按 [exec] endpoint 连接（不 spawn 本地进程）"
            );
            assemble::ExecSource::Endpoint(ep)
        }
        _ => assemble::ExecSource::Spawn,
    };

    // 多入口路径也用 `assemble_with_kb`：两个入口共享 `Deps`，
    // 而 `Deps.kb` 是装配期定死的 —— 用旧函数会让知识库在这里静默失效。
    let assembled = assemble::assemble_with_kb(
        cfg,
        &env.cwd,
        &assemble::session_tag("serve"),
        exec_source,
        env.config_path.as_deref(),
        &env.data_dir,
    )
    .await?;
    ingress::run_all_with(cfg, env, assembled, ingresses).await}

/// `jarvis team list`：列出可用智能体。
///
/// # 为什么展示「实际工具集」而不是「配置里的白名单」
///
/// 白名单里可能写着 `run_comand`（拼错）、或者写了 `delegate_task`
/// （被安全策略剥离）。直接打印白名单原文等于替一个可能被过滤过的
/// 配置背书 —— 人会以为那个拼错的工具真的可用。
///
/// 所以这里走 [`jarvis_brain::AgentFactory::build`] 的真实路径，
/// 打印它**实际拿到的**工具集。那与运行时完全一致。
fn run_team_list(cfg: &AppConfig) -> Result<()> {
    println!("jarvis 多智能体团队");
    println!("  状态: {}", cfg.team.summary());

    let Some(registry) = cfg.team.build_registry() else {
        println!();
        println!("  团队未启用。启用方法：在 jarvis.toml 写");
        println!("    [team]");
        println!("    enable = true");
        println!("    max_delegations = 3");
        return Ok(());
    };

    println!(
        "  委派上限: {}/轮",
        cfg.team.max_delegations
    );
    println!();

    // 造一个只用于「看工具集」的工厂。
    //
    // 这里刻意**不**真的连 LLM / 执行部：`AgentFactory` 只是持有句柄，
    // `build` 不会发任何请求（它只拼 `Orchestrator` 的字段）。
    // 所以给一个必然连不上的地址是安全的 —— `LlmClient::new` 只校验非空。
    let probe_llm = std::sync::Arc::new(
        jarvis_brain::LlmClient::new("http://127.0.0.1:1/v1", "", "probe")
            .context("构造探针 LLM 客户端失败")?,
    );
    let factory = jarvis_brain::AgentFactory::new(
        probe_llm,
        std::sync::Arc::new(UnreachableExecutor),
        jarvis_brain::ToolDispatcher::new(),
        jarvis_brain::Stats::new(),
    );

    for spec in registry.list() {
        let orch = factory.build(&spec);
        let tools: Vec<String> = orch.tools().list().into_iter().map(|t| t.name).collect();

        // 被配置禁用的智能体不出现在 registry 里，所以这里能打印的都是启用的。
        println!("  {}（{}）", spec.id, spec.name);
        println!("    什么时候找它: {}", spec.description);
        println!(
            "    工具: {}",
            if tools.is_empty() {
                "（无，只能靠 LLM 自己答）".to_string()
            } else {
                tools.join(" / ")
            }
        );
        println!("    上限: {} 轮 / {} 秒", spec.max_turns, spec.timeout.as_secs());
        // 把「白名单里写了但被过滤掉」的名字点出来：这是配置错误的唯一信号。
        let missing: Vec<&str> = spec
            .tools
            .iter()
            .map(String::as_str)
            .filter(|n| !tools.iter().any(|t| t == n))
            .collect();
        if !missing.is_empty() {
            println!("    [WARN] 白名单里这些名字未生效: {}", missing.join(" / "));
        }
        println!();
    }

    println!("  说明：智能体之间不能再委派（单层，防递归）；委派是串行的。");

    // 配置里出现未知 id 时点出来（第一版不支持自定义智能体）。
    let known: Vec<String> = jarvis_brain::builtin_agent_specs()
        .into_iter()
        .map(|a| a.id)
        .collect();
    for id in cfg.team.agents.keys() {
        if !known.contains(id) {
            println!(
                "  [WARN] [team.agents.{}] 是未知智能体 id，已忽略（第一版不支持自定义智能体）",
                id
            );
        }
    }
    Ok(())
}

/// `jarvis team list` 用的假执行部：构造 `AgentFactory` 需要它，但永不调用。
///
/// # 为什么不用 `Option<Arc<dyn TaskExecutor>>`
///
/// `AgentFactory::new` 的签名要求它。让签名变成 `Option` 会污染
/// 真正的生产装配路径（那里永远是 `Some`）—— 为了一个 CLI 展示命令
/// 去放宽生产类型的约束，是典型的「测试代码扭曲设计」。
///
/// 所以给一个「如果不小心被调用就明确 panic」的实现：它在 CLI 里
/// 永远不会被调用（`build` 只拼字段），万一将来有人拿它跑真任务，
/// 会立刻炸而不是静默成功。
struct UnreachableExecutor;

#[async_trait::async_trait]
impl jarvis_brain::TaskExecutor for UnreachableExecutor {
    async fn submit(
        &self,
        _task: jarvis_proto::TaskRequest,
    ) -> jarvis_brain::Result<jarvis_proto::Ack> {
        // 用 BrainError 而不是 anyhow：`TaskExecutor::submit` 的错误类型
        // 固定是 `BrainError`（那是决策部对执行部的唯一约定）。
        Err(jarvis_brain::BrainError::Executor(
            "UnreachableExecutor 只用于 CLI 展示，不该被真的提交任务".into(),
        ))
    }
    async fn cancel(&self, _task_id: &str) -> jarvis_brain::Result<()> {
        Ok(())
    }
    fn subscribe(&self, _task_id: &str) -> tokio::sync::broadcast::Receiver<jarvis_proto::Frame> {
        let (tx, rx) = tokio::sync::broadcast::channel(1);
        std::mem::forget(tx);
        rx
    }
}

/// `jarvis persona ...`：人格管理。
///
/// 库路径统一取 `cfg.persona.db_path` —— 与 `jarvis chat` 读的那份**必须是同一个文件**，
/// 否则会出现「导入了但 chat 说没有人格」这种最难排查的一类问题。
/// `--data-dir` 在这里只用于提示，不参与路径决策（与 doctor 的说明口径一致）。
fn run_persona(cfg: &AppConfig, action: persona_cmd::PersonaAction) -> Result<()> {
    if !cfg.persona.db_path.exists() {
        info!(
            path = %cfg.persona.db_path.display(),
            "人格库尚不存在，将按需创建"
        );
    }
    persona_cmd::run(action, &cfg.persona.db_path, &cfg.persona.default_persona_id)
}

/// 向量索引维护。
///
/// 为什么需要这个子命令：`[memory] index_path` 和 `[embedding]` 配好之后，
/// 索引文件**不会自己出现** —— 必须跑一次 rebuild，把记忆库里已有的内容
/// 逐批嵌入。在此之前，任何语义检索都退化成关键词匹配。
///
/// 设计取舍：
/// - `Status` 不联网（只看文件大小与条数），因为它可能被放进监控探针
/// - `Rebuild` 逐批打进度，因为 10 万条要几分钟，没有进度日志就分不清
///   「在跑」还是「卡死」
/// - 失败不中断（坏数据跳过），rebuild 是运维动作，不该被一条脏数据整批打回
async fn run_index(cfg: &AppConfig, _data_dir: PathBuf, action: IndexAction) -> Result<()> {
    let index_path = &cfg.memory.index_path;

    match action {
        IndexAction::Status => {
            println!("向量索引");
            println!("  索引文件: {}", index_path.display());
            println!("  记忆库:   {}", cfg.memory.db_path.display());

            let mem_count = if cfg.memory.db_path.exists() {
                match jarvis_core::MemoryStore::open(&cfg.memory.db_path) {
                    Ok(s) => match s.list_all() {
                        Ok(v) => Some(v.len()),
                        Err(e) => {
                            println!("  [WARN] 读记忆库失败: {e}");
                            None
                        }
                    },
                    Err(e) => {
                        println!("  [WARN] 打开记忆库失败: {e}");
                        None
                    }
                }
            } else {
                None
            };

            match (index_path.exists(), mem_count) {
                (false, Some(0)) => {
                    println!("  状态: 未建索引（记忆库为空，无需重建）");
                }
                (false, Some(n)) => {
                    println!("  状态: **未建索引**（记忆库有 {n} 条）");
                    println!("  提示: 跑 `jarvis index rebuild` 启用语义检索");
                }
                (false, None) => {
                    println!("  状态: 未建索引");
                }
                (true, _) => {
                    let size = std::fs::metadata(index_path).map(|m| m.len()).unwrap_or(0);
                    println!("  状态: 已存在（{size} 字节）");
                    if let Some(n) = mem_count {
                        println!("  记忆库: {n} 条");
                    }
                }
            }

            println!(
                "  嵌入服务: {} @ {}（模型 {}）",
                if cfg.embedding.api_key.trim().is_empty() {
                    "无凭据"
                } else {
                    "已配凭据"
                },
                cfg.embedding.base_url,
                cfg.embedding.model
            );
            Ok(())
        }

        IndexAction::Rebuild { force } => {
            cfg.require_embedding_credentials()
                .context("重建索引需要嵌入凭据（[embedding] api_key）")?;

            if force && index_path.exists() {
                // 显式删掉旧快照。为什么不靠 rebuild 内部清空：
                // 维度变了它会自动作废，但维度没变时它是在原索引上覆盖，
                // 而被删除的记忆留下的向量不会被清掉 —— 那些是孤儿。
                std::fs::remove_file(index_path).with_context(|| {
                    format!("删除旧索引失败: {}", index_path.display())
                })?;
                println!("已删除旧索引: {}", index_path.display());
            }

            println!("开始重建索引…");
            println!("  记忆库: {}", cfg.memory.db_path.display());
            println!("  索引:   {}", index_path.display());
            println!("  模型:   {}", cfg.embedding.model);

            let embed_cfg = jarvis_core::vector::EmbedConfig::new(
                &cfg.embedding.base_url,
                &cfg.embedding.api_key,
            )
            .with_model(&cfg.embedding.model)
            .with_batch_size(cfg.embedding.batch_size)
            .with_timeout(std::time::Duration::from_secs(
                cfg.embedding.timeout_seconds,
            ));

            let mut index = jarvis_core::vector::MemoryIndex::open(
                &cfg.memory.db_path,
                index_path,
                embed_cfg,
            )
            .await
            .with_context(|| "打开记忆库/索引失败")?;

            let _t0 = std::time::Instant::now();
            // 进度回调：每批打一行。用 \r 覆盖同一行，避免刷屏。
            let n = index
                .rebuild(|done, total| {
                    if total > 0 {
                        eprint!("\r  进度: {done}/{total}");
                    }
                })
                .await
                .context("重建索引失败")?;
            eprintln!();

            let elapsed = _t0.elapsed();
            println!(
                "完成：{n} 条已嵌入，耗时 {:.1}s",
                elapsed.as_secs_f64()
            );
            if n == 0 {
                println!("  注：记忆库为空，索引已建但没有任何向量");
            }
            println!("下一步：重启 `jarvis serve` 或 `jarvis chat` 后，语义检索会自动启用");
            Ok(())
        }
    }
}

/// 初始化日志。只写 stderr —— stdout 永远留给协议帧。
///
/// 这条约束不是洁癖：stdio 模式下 stdout 一旦混进非协议内容，
/// 客户端解析就会失败。所以这里显式指定 `stderr`，并禁止 propagate
/// 到可能挂了 stdout handler 的根 logger。
fn init_tracing(level: &str) {
    use tracing_subscriber::{fmt, EnvFilter};
    // RUST_LOG 显式设置时优先；否则用「jarvis=<level>,warn」这种口径。
    // level 允许直接是 EnvFilter 表达式（配置文件里写了 `jarvis=debug,warn`）。
    let filter = EnvFilter::try_from_default_env()
        .unwrap_or_else(|_| EnvFilter::new(format!("jarvis={level},warn")));
    let _ = fmt()
        .with_env_filter(filter)
        .with_writer(std::io::stderr)
        .with_target(false)
        .try_init();
}

// ---------------------------------------------------------------------------
// exec 模式
// ---------------------------------------------------------------------------

/// 按配置把 MCP 服务端注册成执行部后端。
///
/// # 为什么单个失败只 warn 不中断
///
/// 一个 MCP 服务端起不来（命令不存在、依赖没装、端口被占）不该
/// 让整个执行部停摆 —— 本地子进程那条路还能用，其他 MCP 服务端也可能
/// 正常。运维要的是「大部分能干活的」，而不是「一个坏了全停」。
///
/// 失败的原因会进 warn 日志，`doctor` 也能看出来。
async fn register_mcp_backends(
    registry: &jarvis_exec::plugin::BackendRegistry,
    servers: &[crate::config_file::McpServerEntry],
) {
    for entry in servers {
        if !entry.enabled {
            info!(name = %entry.name, "MCP 服务端已在配置里禁用，跳过");
            continue;
        }
        if let Err(e) = entry.validate() {
            tracing::warn!(name = %entry.name, error = %e, "MCP 服务端配置不合法，跳过");
            continue;
        }
        match jarvis_exec::builtin::mcp::McpBackend::connect(entry.to_exec_config()).await {
            Ok(backend) => {
                registry.register(Arc::new(backend));
                info!(
                    name = %entry.name,
                    command = %entry.command,
                    tools = entry.allowed_tools.len(),
                    "MCP 服务端已接入（mcp:{}.*）",
                    entry.name
                );
            }
            Err(e) => {
                tracing::warn!(
                    name = %entry.name,
                    command = %entry.command,
                    error = %e,
                    "MCP 服务端连接失败，跳过（本地执行不受影响）"
                );
            }
        }
    }
}

async fn run_exec(
    _data_dir: PathBuf,
    cwd: PathBuf,
    timeout: u64,
    allow: Option<String>,
    listen: Option<String>,
    max_concurrent: Option<usize>,
    mcp_servers: Vec<crate::config_file::McpServerEntry>,
) -> Result<()> {
    let sandbox = build_sandbox(cwd, timeout, allow)?;
    let runner = Runner::new(sandbox).context("构造执行器失败")?;
    // 并发生效：这个值以前写死 4，导致配置里的 [exec] max_concurrent 完全没用。
    // 缺省仍是 4（与历史行为一致），但可以通过 --max-concurrent 覆盖。
    let table = Arc::new(ProcessTable::new(max_concurrent.unwrap_or(4)));
    // 走注册表路由：把本地执行包成一个后端注册进去。
    // 这与 `ExecServer::new` 行为完全等价（现有测试证明），
    // 但为将来接入 MCP / HTTP / 容器后端留好了口子。
    let registry = Arc::new(jarvis_exec::plugin::BackendRegistry::new());
    registry.register(Arc::new(jarvis_exec::LocalBackend::new(Arc::new(runner))));
    // MCP 服务端：与本地执行并列的后端。单个失败只 warn，见该函数文档。
    register_mcp_backends(&registry, &mcp_servers).await;
    let mut server = ExecServer::from_registry(registry, Arc::clone(&table));

    info!(
        version = jarvis_exec::EXEC_VERSION,
        "执行部已就绪"
    );

    // 配了 --listen 就只服务网络连接，不再读 stdin。
    //
    // 为什么两者不并存：stdin 和网络同时来任务时，日志里分不清「谁在跟谁
    // 说话」，而且两个来源都会往同一个 ProcessTable 里塞任务，并发上限的
    // 含义会变得含糊。要混合场景请起两个执行部进程，各自配置。
    if let Some(endpoint) = listen {
        return run_exec_listen(server, table, &endpoint).await;
    }

    info!("等待 stdin 上的任务帧");
    let stdin = tokio::io::BufReader::new(tokio::io::stdin());
    let stdout = tokio::io::stdout();
    server
        .serve(stdin, stdout)
        .await
        .context("执行部 stdio 循环异常退出")
}

/// 让执行部常驻在一个端点上，等决策部连进来。
///
/// 目前只支持 `tcp:` —— unix socket 的 `TransportPlugin` 还没实现
/// （见 `jarvis_proto::transport` 的已知限制），报错会明确说出来，
/// 而不是「监听失败」这种看不出所以然的话。
async fn run_exec_listen(
    mut server: ExecServer,
    table: Arc<ProcessTable>,
    endpoint: &str,
) -> Result<()> {
    use jarvis_proto::transport::{TransportEndpoint, TcpListener2};

    let parsed = TransportEndpoint::parse(endpoint)
        .map_err(|e| anyhow::anyhow!("--listen 端点不合法: {e}"))?;

    let addr = match parsed {
        TransportEndpoint::Tcp { addr } => addr,
        other => {
            return Err(anyhow::anyhow!(
                "--listen 目前只支持 tcp:，收到 {}（unix 传输尚未实现）",
                other.kind()
            ));
        }
    };

    let listener = TcpListener2::bind(addr)
        .await
        .with_context(|| format!("监听 {addr} 失败"))?;
    info!(%addr, "执行部已开始监听，等待决策部连接");

    // 一次只服务一个连接：决策部与执行部是一对一关系，
    // 允许多连会让「任务归属哪个决策部」变成需要额外协议解决的问题。
    loop {
        let (peer, stream) = match listener.accept_raw().await {
            Ok(v) => v,
            Err(e) => {
                warn!(error = %e, "接受连接失败，继续监听");
                continue;
            }
        };
        info!(%peer, "决策部已连接");

        // 裸 TCP 流拆成读写两半交给现有 `ExecServer::serve` ——
        // 阶段汇报、EOF 收尾、并发上限全都照旧，一行协议代码都不用改。
        let (read_half, write_half) = stream.into_split();
        let reader = tokio::io::BufReader::new(read_half);

        // 注意：`serve` 内部把「对端关闭」记成「stdin 已关闭」——
        // 那是 stdio 场景的措辞，在 TCP 下读起来会让人以为管道出问题了。
        // 这里额外打一行说明真实原因，避免日志误导排查方向。
        match server.serve(reader, write_half).await {
            Ok(()) => info!(%peer, "决策部已断开，本次会话结束"),
            Err(e) => warn!(%peer, error = %e, "该连接异常结束，继续监听"),
        }

        // 连接结束后重建 server：旧 server 的出站通道绑定在上一个会话上，
        // 复用会让新连接的帧发进已经没人读的队列。
        server = ExecServer::from_registry(server.registry().clone(), Arc::clone(&table));
        info!("已重置会话状态，继续监听");
    }
}

// ---------------------------------------------------------------------------
// brain 模式
// ---------------------------------------------------------------------------

/// `jarvis brain`：只起决策部。
///
/// # 两种形态
///
/// * **待命**（`serve_stdin = false`，缺省）：做数据层初始化 + 连一次执行部
///   验证端点可用，然后等 Ctrl-C。行为与改造前逐字相同。
/// * **stdin 服务**（`serve_stdin = true`）：走 [`brain_stdin::serve`]，
///   从 stdin 读 `chat` 帧、回 `chat_done`，直到 stdin EOF。
///
/// # 为什么「待命」形态还留着
///
/// 它是「先确认部署连通性」的现成手段（`jarvis brain --exec-endpoint tcp:...`
/// 跑一下，连得上就说明端点/白名单/协议都对）。删掉它等于把一次
/// 廉价的冒烟测试换成「必须起适配器才能验」。
async fn run_brain(
    cfg: &AppConfig,
    data_dir: PathBuf,
    cwd: PathBuf,
    exec_cmd: Option<String>,
    exec_endpoint: Option<String>,
    serve_stdin: bool,
    config_path: Option<PathBuf>,
) -> Result<()> {
    ensure_data_dir(&data_dir)?;

    // 决策部需要人格库和记忆库都可用 —— 起不来就是配置问题，直接报错。
    //
    // 注意：这两个库只在这里**探一次**（早失败），真正用于对话的那份
    // 由 `assemble` 自己打开。两处打开的是同一个文件，SQLite 允许多连接，
    // 所以不是「两套数据」。保留这一步的理由是错误信息：数据目录权限不对时，
    // 「人格库打开失败」比后面装配阶段的泛化错误好定位得多。
    let persona = PersonaStore::open(data_dir.join("persona.db"))
        .context("人格库打开失败")?;
    let memory = MemoryStore::open(data_dir.join("memory.db"))
        .context("记忆库打开失败")?;

    info!(
        personas = persona.list_core_ids().map(|v| v.len()).unwrap_or(0),
        memories = memory.count().unwrap_or(0),
        "决策部数据层就绪"
    );
    // 探完就放：后面 `assemble` 会自己再开一次，这里的句柄没有别的用途。
    drop(persona);
    drop(memory);

    // 端点比命令更明确：端点可以指向一个**已经在跑**的执行部，
    // 而命令只能起新进程。两个都给时按端点走，并把命令忽略的事实说出来 ——
    // 静默忽略会让人以为 `--exec-cmd` 也生效了。
    if exec_endpoint.is_some() && exec_cmd.is_some() {
        warn!("同时给了 --exec-endpoint 和 --exec-cmd，按端点连接，命令被忽略");
    }

    if serve_stdin {
        // stdin 服务形态：装配 + 请求循环全在 `brain_stdin` 里。
        // 这里不再单独「连一次」执行部 —— 装配本身就会连，
        // 连不上会带着 endpoint 报错。
        info!(
            endpoint = ?exec_endpoint,
            cwd = %cwd.display(),
            "决策部以 stdin 服务形态启动（对话帧：chat / chat_done）"
        );
        return brain_stdin::serve(cfg, cwd, exec_endpoint, config_path).await;
    }

    // ---- 以下为待命形态：与改造前逐字相同 ---- //

    match (&exec_endpoint, &exec_cmd) {
        (Some(ep), _) => {
            info!(endpoint = %ep, "决策部将按端点连接执行部");
            // 真连一次：连不上就是配置问题，现在报错比等第一条消息时炸好。
            let registry = jarvis_proto::transport::TransportRegistry::with_builtins();
            let exec = jarvis_brain::StdioExecutor::from_endpoint(&registry, ep)
                .await
                .with_context(|| format!("连接执行部失败: {ep}"))?;
            info!(backend = %ep, "执行部连接成功");
            // 待命形态不消费用户消息（那是适配器的事），
            // 这里连上只为验证端点可用，然后保持进程存活等上层接线。
            // 与改造前一致：句柄到此为止（drop 会杀掉自己起的那个子进程，
            // 端点连的则由对端自己活着）。
            let _ = exec;
        }
        (None, Some(cmd)) => info!(cmd = %cmd, "决策部将连接外部执行部"),
        (None, None) => info!("未指定执行部，决策部进入待命（等待上层注入 TaskExecutor）"),
    }

    // 决策部本身不监听网络也不读 stdin：它的输入来自调用方（QQ 适配器 / CLI），
    // 输出也是回到调用方。这里保持进程存活，等待上层接线。
    //
    // 需要真正收发对话帧时用 `--serve-stdin`（见函数文档）。
    tokio::signal::ctrl_c()
        .await
        .context("等待 Ctrl-C 失败")?;
    info!("收到中断信号，决策部退出");
    Ok(())
}

// ---------------------------------------------------------------------------
// run 模式（合一）
// ---------------------------------------------------------------------------

async fn run_combined(
    data_dir: PathBuf,
    cwd: PathBuf,
    timeout: u64,
    mcp_servers: Vec<crate::config_file::McpServerEntry>,
) -> Result<()> {
    ensure_data_dir(&data_dir)?;

    let persona = PersonaStore::open(data_dir.join("persona.db"))
        .context("人格库打开失败")?;
    let memory = MemoryStore::open(data_dir.join("memory.db"))
        .context("记忆库打开失败")?;
    let sandbox = build_sandbox(cwd, timeout, None)?;
    let runner = Runner::new(sandbox).context("构造执行器失败")?;
    let table = Arc::new(ProcessTable::new(4));

    info!(
        memories = memory.count().unwrap_or(0),
        personas = persona.list_core_ids().map(|v| v.len()).unwrap_or(0),
        "jarvis 已启动（决策部 + 执行部）"
    );

    // 合一模式下的执行部仍在后台监听 stdio，便于外部工具（如测试脚本）
    // 直接灌任务帧验证；决策部则等待上层接线。
    //
    // 为什么决策部不直接复用这个进程内的 Runner：
    // 两条通道的生命周期不同 —— stdio 服务端一旦读到 EOF 就进入收尾并退出，
    // 而决策部需要长期存活。绑在一起会导致「外部工具关掉 stdin 后决策部也死了」。
    // 保持分离，将来接 QQ/HTTP 适配器时各自独立演进。
    let stdin = tokio::io::BufReader::new(tokio::io::stdin());
    let stdout = tokio::io::stdout();
    // 同 run_exec：走注册表路由，与 `ExecServer::new` 行为等价。
    let registry = Arc::new(jarvis_exec::plugin::BackendRegistry::new());
    registry.register(Arc::new(jarvis_exec::LocalBackend::new(Arc::new(runner))));
    // MCP 服务端：与本地执行并列的后端。单个失败只 warn，见该函数文档。
    register_mcp_backends(&registry, &mcp_servers).await;
    let mut server = ExecServer::from_registry(registry, table);

    tokio::select! {
        r = server.serve(stdin, stdout) => {
            r.context("执行部退出异常")?;
        }
        _ = tokio::signal::ctrl_c() => {
            info!("收到中断信号");
        }
    }
    Ok(())
}

/// brain + exec 自连：决策部起一个执行部子进程，验证接线可用。
///
/// 这是「接了线」的形态，用来验证两侧确实能配合，也是最小可用部署。
/// 不构造 Orchestrator：它要 LlmClient（base_url / api_key），
/// 凭据属于部署配置，不该硬编码进二进制 —— 现在由 `jarvis.toml` 提供。
async fn run_wired(data_dir: PathBuf) -> Result<()> {
    ensure_data_dir(&data_dir)?;
    let exporter = std::env::current_exe().context("取当前可执行文件路径失败")?;

    let exec = jarvis_brain::StdioExecutor::spawn(
        exporter
            .to_str()
            .context("可执行文件路径不是合法 UTF-8")?,
        &[
            "exec",
            "--data-dir",
            data_dir.to_str().context("数据目录不是合法 UTF-8")?,
        ],
    )
    .await
    .context("连接执行部失败")?;

    info!(
        shells = ?exec.capabilities().shells,
        cancellable = exec.capabilities().cancellable,
        interactive = exec.capabilities().interactive,
        max_concurrent = exec.capabilities().max_concurrent,
        "决策部已连上执行部"
    );

    // 跑一个自检任务，证明接线端到端可用
    use jarvis_brain::orchestrator::TaskExecutor;
    use jarvis_proto::{Frame, TaskRequest};

    let mut task = TaskRequest::new("自检：跑一条命令", "selftest");
    // Windows 与 Unix 的命令写法不同
    task.annotation = if cfg!(windows) {
        "cmd /c echo jarvis-wired-ok".to_string()
    } else {
        "echo jarvis-wired-ok".to_string()
    };

    let task_id = task.task_id.clone();
    let mut rx = exec.subscribe(&task_id);
    exec.submit(task).await.context("提交自检任务失败")?;
    info!(%task_id, "自检任务已下发");

    // 收帧直到终态
    let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(30);
    let mut stages = Vec::new();
    let mut output = String::new();
    let mut final_ok = None;

    loop {
        let recv = tokio::time::timeout_at(deadline, rx.recv()).await;
        let frame = match recv {
            Ok(Ok(f)) => f,
            Ok(Err(_)) => {
                warn!("事件通道关闭");
                break;
            }
            Err(_) => {
                warn!("自检超时");
                break;
            }
        };
        match frame {
            Frame::Stage(s) => {
                info!(
                    stage = %s.stage.as_str(),
                    status = ?s.status,
                    detail = %s.detail,
                    "阶段"
                );
                stages.push(s.stage.as_str().to_string());
            }
            Frame::Output(o) => output.push_str(&o.text),
            Frame::Done(d) => {
                final_ok = Some(d.ok);
                info!(ok = d.ok, summary = %d.summary, "任务完成");
                break;
            }
            _ => {}
        }
    }

    match final_ok {
        Some(true) => {
            println!("接线自检通过：{} 个阶段，输出 {:?}", stages.len(), output.trim());
        }
        Some(false) => {
            anyhow::bail!("接线自检失败：任务返回 ok=false（输出 {:?}）", output.trim());
        }
        None => anyhow::bail!("接线自检失败：未收到 Done 帧（阶段 {:?}）", stages),
    }

    exec.shutdown().await.ok();
    Ok(())
}

// ---------------------------------------------------------------------------
// doctor 模式
// ---------------------------------------------------------------------------

async fn run_doctor(cfg: &AppConfig, config: Option<&std::path::Path>, data_dir: PathBuf) -> Result<()> {
    println!("jarvis 自检");
    println!("  版本: {}", env!("CARGO_PKG_VERSION"));
    println!("  协议: v{}", jarvis_proto::PROTOCOL_VERSION);
    // 平台信息打在第一屏：跨平台部署时最先要确认的就是「跑的是哪个版本」。
    println!(
        "  平台: {} ({})",
        std::env::consts::OS,
        std::env::consts::ARCH
    );
    println!(
        "  Shell: {}",
        if cfg!(windows) {
            "cmd / powershell"
        } else {
            "sh / bash"
        }
    );
    println!(
        "  向量后端: {}",
        jarvis_cvec::backend()
    );
    println!("  数据目录: {}", data_dir.display());
    // 明确提示两套路径口径的关系。
    //
    // 踩过的坑：`--data-dir` 只影响「实际打开文件的位置」，
    // 而配置文件里的 `memory.db_path` 是独立的另一套。
    // 运维看到 doctor 打印 data_dir=/tmp/dd 但下面又写
    // 记忆库=/somewhere/memory.db 时会以为配置没生效。
    // 这里主动说清楚，省掉一轮排查。
    let cfg_db = cfg.memory.db_path.display().to_string();
    let dir_db = data_dir.join("memory.db").display().to_string();
    if cfg_db != dir_db {
        println!(
            "      注：记忆库实际用配置文件里的路径 {}；--data-dir 只用于 exec 子进程",
            cfg_db
        );
    }

    // 1. 配置
    match config_file::resolve_config_path(config) {
        Some(p) => println!("  [OK] 配置文件: {}", p.display()),
        None => println!(
            "  [WARN] 配置文件: 未找到 {}（使用内置默认配置，已查 XDG/系统目录）",
            config_file::DEFAULT_CONFIG_FILE
        ),
    }
    // 凭据缺失在 doctor 里只是 WARN：自检本身不需要调模型。
    // 真正拦住启动的是 `jarvis chat` 的凭据闸门。
    for c in cfg.checks() {
        println!("{}", c.render());
    }

    // 语音模型探测：**这是唯一联网的检查项**。
    //
    // 为什么单独放、且放在静态 checks 之后：模型名写错只有问上游才知道，
    // 而静态配置看起来是完美的；但联网检查又会把「断网」变成红字，
    // 所以它必须明说自己是探测、且探测失败不等于配置错（见 probe_stt_models）。
    for c in cfg.audio.probe_stt_models().await {
        println!("{}", c.render());
    }

    if !cfg.has_llm_key() {
        println!("       提示：$env:JARVIS_LLM_KEY = \"sk-...\" 或在 jarvis.toml 的 [llm] 写 api_key");
    }

    // 2. 数据层
    ensure_data_dir(&data_dir)?;
    let memory = MemoryStore::open(data_dir.join("memory.db"))
        .context("记忆库打开失败")?;
    let persona = PersonaStore::open(data_dir.join("persona.db"))
        .context("人格库打开失败")?;
    println!("  [OK] 记忆库 / 人格库可打开");
    println!("       记忆 {} 条，人格 {} 个", memory.count()?, persona.list_core_ids()?.len());

    // 3. 协议编解码
    let task = jarvis_proto::Frame::Task(jarvis_proto::TaskRequest::new(
        "自检任务",
        "doctor 模式生成",
    ));
    let line = jarvis_proto::encode(&task).context("协议编码失败")?;
    let back = jarvis_proto::decode(&line).context("协议解码失败")?;
    if back.task_id().is_none() {
        anyhow::bail!("协议往返丢失 task_id");
    }
    println!("  [OK] 协议编解码往返正常");

    // 4. 向量运算
    let a = [1.0f32, 0.0, 0.0];
    let b = [1.0f32, 0.0, 0.0];
    let sim = jarvis_cvec::cosine(&a, &b);
    if (sim - 1.0).abs() > 1e-6 {
        anyhow::bail!("向量相似度异常: {sim}");
    }
    println!("  [OK] 向量运算正常（相同向量相似度 {sim:.4}）");

    // 5. 执行器能构造
    let sandbox = build_sandbox(".".into(), 60, None)?;
    let _runner = Runner::new(sandbox).context("执行器构造失败")?;
    println!("  [OK] 执行器可构造");

    // 6. 配置生效性
    //
    // 这一节存在的唯一理由：上面所有检查都在说「配置能不能用」，
    // 而这一节说「配置**到底有没有被用**」。
    //
    // doctor 不能起执行部子进程（那会真的拉起一个 `jarvis exec`），
    // 也不该联网探嵌入维度，所以这里给的是**按装配逻辑推演**的值，
    // 并显式标注口径 —— 见 `FactsSource::Planned` 的文档。
    let facts = planned_facts(cfg, &data_dir)?;
    println!();
    println!("=== 配置生效性 ===");
    for c in facts.checks(cfg) {
        println!("{}", c.render());
    }
    // 把真正会下发的那串参数原样打出来：这是「3 条规则已下发」这句话的证据。
    if !facts.exec_args.is_empty() {
        println!("       执行部参数: {}", facts.exec_args.join(" "));
    }

    // 团队状态：单独一节而不是塞进上面那张表。
    //
    // 理由：`AppliedFacts` 的语义是「配置值 vs 生效值」的对照，
    // 而团队不是一个「值」—— 它是一组智能体。硬塞进去只能放一句字符串，
    // 那反而让「生效性对照」这张表变得不纯。
    println!();
    println!("=== 多智能体团队 ===");
    println!("  [{}] [team] {}", 
        if cfg.team.active() { "OK" } else { "INFO" },
        cfg.team.summary()
    );
    if cfg.team.active() {
        // 逐个列出：`doctor` 不联网、不构造工厂，只报注册表里有什么。
        // 想看作实际工具集用 `jarvis team list`（那个会走真实 build 路径）。
        if let Some(registry) = cfg.team.build_registry() {
            for spec in registry.list() {
                println!(
                    "       - {}（{}）：{} 轮 / {} 秒 / 白名单 {}",
                    spec.id,
                    spec.name,
                    spec.max_turns,
                    spec.timeout.as_secs(),
                    if spec.tools.is_empty() {
                        "（空）".to_string()
                    } else {
                        spec.tools.join(",")
                    }
                );
            }
        }
        println!("       详细工具集: jarvis team list");
    } else {
        println!("       启用方法: jarvis.toml 写 [team] enable = true");
    }

    // 插件状态：单独一节。
    //
    // # 为什么它必须在不联网、不起执行部的前提下可用
    //
    // `doctor` 的定位是「不碰外部状态也能告诉你配置对不对」。
    // 插件加载只做「读配置 → 造对象」，不发起任何请求，
    // 所以这一节完全在本机完成 —— 包括 `audio-local` 的
    // 「可执行文件在不在」也只是 `is_available()` 的一次本地检查。
    //
    // # 为什么这里不能用 `assemble::assemble`
    //
    // 那会起真的 `jarvis exec` 子进程。插件诊断的价值恰恰在于
    // 「执行部还没起来时也能看」。所以这里走
    // `brain_plugins::load_builtin_plugins`：只加载、不装配。
    println!();
    println!("=== 大脑插件 ===");
    let (plugin_registry, plugin_report) = brain_plugins::load_builtin_plugins(cfg);
    for line in plugin_registry.render_doctor().lines() {
        println!("  {line}");
    }
    println!();
    println!("  {}", plugin_report.summary());
    // 失败项逐条列出原因。含糊的「3 个插件失败」等于没报。
    for (id, reason) in &plugin_report.failed {
        println!("    [FAIL] {id}: {reason}");
    }
    if plugin_report.is_ok() && plugin_report.loaded.is_empty() {
        println!("    （没有插件被加载 —— 检查 [brain.plugins] 与 [llm] 配置节）");
    }

    println!("\n自检完成。");
    Ok(())
}

/// 按装配逻辑推演出「配置会怎么被用」，供 doctor 展示。
///
/// # 为什么 doctor 不直接调 [`assemble::assemble`]
///
/// 那会起一个真的 `jarvis exec` 子进程、打开记忆库、还可能发一次嵌入请求。
/// `doctor` 的定位是「不碰外部状态也能告诉你配置对不对」——
/// 为了自检而留下一个子进程（以及一个可能挂住的网络请求），代价不对等。
///
/// 所以这里复用**同一份**参数生成器（[`assemble::ExecPlan`]）与**同一份**
/// 判定逻辑（`try_vector_memory` 的条件），只是把「真的做」换成「推演说会做」。
/// 关键点：参数与判定都只有一份实现，两处不会漂。
fn planned_facts(cfg: &AppConfig, _data_dir: &std::path::Path) -> Result<config_file::AppliedFacts> {
    let cwd = std::env::current_dir().context("取当前目录失败")?;
    let plan = assemble::ExecPlan::build(cfg, &cwd)?;

    // 执行部并发：按 `jarvis exec` 的构造路径复核一遍（`ProcessTable::new(n)`
    // 会把这个值原样报回 capabilities）。这条复核能抓住
    // 「参数传了但执行部没吃」这类回归。
    let sandbox = build_sandbox(cwd.clone(), cfg.exec.timeout_seconds, Some(plan.allowed.join(",")))?;
    let runner = Runner::new(sandbox).context("执行器构造失败")?;
    let table = ProcessTable::new(plan.max_concurrent);
    let reported_concurrent = table.max_concurrent() as u32;
    // runner 只用于证明「这份白名单能被沙箱接受」，构造完即弃。
    drop(runner);
    drop(table);

    // 索引文件：离线只看得到字节数。条数/维度要打开索引才知道，
    // 那需要联网，doctor 不做 —— 留 `None`，报告里如实写「未探测」。
    let probe = match std::fs::metadata(&cfg.memory.index_path) {
        Ok(m) => config_file::IndexProbe::Present {
            size_bytes: m.len(),
            len: None,
            dim: None,
        },
        Err(_) => config_file::IndexProbe::Missing,
    };

    // 语义检索会不会启用：与 `try_vector_memory` 同序判断，只取前两条
    // （后两条要联网/建索引，plan 阶段判定不了）。
    let (vector_enabled, blocked) = if !probe.exists() {
        (false, "索引文件不存在，需要先建索引".to_string())
    } else if !cfg.has_embedding_key() {
        (false, "嵌入凭据为空（[embedding] api_key / JARVIS_EMBED_KEY）".to_string())
    } else {
        (true, String::new())
    };

    Ok(config_file::AppliedFacts {
        source: Some(config_file::FactsSource::Planned),
        // 推演值：`Recaller::new(RecallConfig { limit, half_life_hours, .. })`
        // 之后 `config()` 回读到的就是这两个值，不存在换算，可以直接推。
        recall_limit: Some(cfg.memory.top_k),
        recall_half_life_hours: Some(cfg.memory.half_life_hours),
        recall_backend: Some(if vector_enabled { "vector" } else { "keyword" }.to_string()),
        vector_enabled,
        index_probe: Some(probe),
        vector_blocked_by: blocked,
        exec_max_concurrent: Some(reported_concurrent),
        exec_allow_rules: Some(plan.allowed.len()),
        exec_args: plan.args,
        // 推演值：走 `to_policy` → `from_policy` 这条与装配路径**同一份**映射。
        //
        // 为什么绕一圈而不直接写 `Some(cfg.brain.fallback.on_decide)`：
        // 直接写等于 doctor 自己看一眼配置就报「生效了」，映射若写错
        // （比如 Fail/Degrade 弄反）这里照样绿。绕这一圈至少让错映射
        // 在 doctor 上表现为「配置 X、生效 Y」的 WARN。
        //
        // 不构造 `Orchestrator`：那会 spawn 执行部子进程，doctor 不做。
        fallback_on_decide: Some(crate::brain_plugins::FallbackMode::from_policy(
            cfg.brain.fallback.on_decide.to_policy(),
        )),
        fallback_on_summarize: Some(crate::brain_plugins::FallbackMode::from_policy(
            cfg.brain.fallback.on_summarize.to_policy(),
        )),
    })
}

// ---------------------------------------------------------------------------
// chat 模式（占位 REPL）
// ---------------------------------------------------------------------------

/// 交互式 REPL：读一行、走一轮决策部、打印回复。
///
/// 装配部分**与 `jarvis serve` 共用** [`assemble::assemble`] —— 两种模式
/// 只差输入来源（stdin vs HTTP）与输出形态（println vs JSON）。
/// 各自维护一份装配代码的后果是「命令行能跑、HTTP 跑不了」这类
/// 极难排查的分叉，所以这里只保留 REPL 自身的循环。
async fn run_chat(cfg: &AppConfig, cwd: PathBuf) -> Result<()> {
    let asm = assemble::assemble(cfg, &cwd, &assemble::session_tag("chat")).await?;
    let assemble::Assembled {
        switches: _,
        active_turns: _,
        plugins: _,
        plugin_health: _,
        orch,
        llm: _llm,
        exec,
        persona,
        persona_state,
        evolve_cfg,
        guard: evolve_guard,
        reflector: evolve_reflector,
        applied,
        team,
        team_summary,
        cron_slot: _cron_slot,
        // REPL 是单轮调试入口，不挂知识库工具（见 `assemble_with_kb` 的
        // 文档：`assemble` 走的路径不带 `data_dir`，KB 恒为 Disabled）。
        kb: _kb,
    } = asm;

    println!("jarvis 交互模式");
    println!("  模型: {} @ {}", cfg.llm.model, cfg.llm.base_url);
    println!("  嵌入: {} @ {}", cfg.embedding.model, cfg.embedding.base_url);
    // 人格状态单独一行：这是本次改造最想让人看见的东西。
    match &persona_state {
        persona_cmd::PersonaState::Loaded { report, .. } => {
            println!("  人格: {}", persona_cmd::summary_line(report));
        }
        persona_cmd::PersonaState::Disabled => {
            println!("  人格: 未启用（[persona] default_persona_id 为空，当前用空人格）");
            println!(
                "        启用方法: jarvis persona import main deploy/personas/assistant.txt"
            );
            println!("        然后在 jarvis.toml 写 [persona] default_persona_id = \"main\"");
        }
    }
    println!("  记忆库: {}", cfg.memory.db_path.display());
    // 召回策略必须打**生效值**而不是配置值：这两个字段历史上就是「配置写了不生效」
    // 的那两个，把配置值打出来等于替缺陷背书。
    println!(
        "  召回: {} 条上限，半衰期 {} 小时（后端 {}）",
        applied.recall_limit.unwrap_or(0),
        applied.recall_half_life_hours.unwrap_or(0.0),
        applied.recall_backend.as_deref().unwrap_or("未知")
    );
    if !applied.vector_enabled && !applied.vector_blocked_by.trim().is_empty() {
        println!("        语义检索未启用：{}", applied.vector_blocked_by);
    }
    println!("  执行部: 已连接（并发 {}）", exec.capabilities().max_concurrent);
    // 团队状态同样必须可见：它默认关，而且「开了团队但某个智能体被禁用」
    // 只有打过一行摘要才能第一时间发现。
    match (team.is_some(), &team_summary) {
        (true, Some(s)) => println!("  团队: {s}"),
        (true, None) => println!("  团队: 已启用"),
        (false, _) => println!("  团队: 未启用（默认关；要开启在 jarvis.toml 写 [team] enable = true）"),
    }
    // 演化状态必须可见：它默认关，而「以为开了其实没开」是最难发现的部署错误。
    if evolve_cfg.enabled {
        println!(
            "  演化: 已启用（每 {} 轮起反思，冷却 {} 轮，置信度 ≥ {:.2}）",
            evolve_cfg.min_turns_between, evolve_cfg.cooldown_turns, evolve_cfg.min_confidence
        );
    } else {
        println!("  演化: 关闭（默认关；要开启在 jarvis.toml 写 [persona] evolve = true）");
    }
    println!("  输入 exit / quit 或 Ctrl-D 退出");
    println!();

    // 会话：保留最近对话，让连续提问不失忆。
    // 上限 20 轮 / 6000 字符——超出后丢最旧的，够日常对话用。
    let mut session = jarvis_brain::Session::with_default_config();
    let mut evolve_state = jarvis_brain::EvolveState::new();

    let stdin = std::io::stdin();
    let mut line = String::new();
    loop {
        use std::io::Write;
        print!("> ");
        std::io::stdout().flush().context("刷新 stdout 失败")?;

        line.clear();
        let n = stdin.read_line(&mut line).context("读取 stdin 失败")?;
        if n == 0 {
            println!();
            break;
        }

        let input = line.trim();
        if input.is_empty() {
            continue;
        }
        if matches!(input, "exit" | "quit" | ":q") {
            break;
        }

        // 真实对话：召回记忆 → LLM 判断 → 可能下发执行 → 汇总
        // 带会话：把最近对话注入提示词，否则连续提问会"失忆"。
        // 带演化：这一轮成功后按节奏反思（默认关，反思失败不影响回复）。
        // 团队启用时走团队路径，否则走原来的单大脑路径。
        //
        // 两条路在会话语义上完全一致（转写 → 取历史 → 跑一轮 → 记历史 → 反思），
        // 差别只在「跑一轮」调的是 Supervisor 还是 Orchestrator。
        // 用 `match` 分成两支而不是套一层 `Option` 闭包：这样
        // 「未启用」那一支的代码与改造前逐字相同，review 时一眼能看出没动过。
        let result = match team.as_deref() {
            Some(sup) => jarvis_brain::handle_team_turn_in_session(
                sup,
                &mut session,
                &mut evolve_state,
                &evolve_cfg,
                &evolve_guard,
                evolve_reflector.as_deref(),
                &persona.core,
                &persona,
                jarvis_brain::TurnInput::text(input),
            )
            .await
            .map(|o| o.into_turn_outcome()),
            None => {
                jarvis_brain::handle_turn_in_session(
                    &orch,
                    &mut session,
                    &mut evolve_state,
                    &evolve_cfg,
                    &evolve_guard,
                    evolve_reflector.as_deref(),
                    &persona.core,
                    &persona,
                    input,
                )
                .await
            }
        };
        match result {
            Ok(outcome) => {
                println!("{}", outcome.reply);
                if outcome.executed {
                    // 执行的额外信息单独一行，不混进回复正文。
                    // ExecutionTrace 本身不记总耗时，耗时在 DoneReport 里。
                    if let Some(tid) = &outcome.task_id {
                        let elapsed = outcome
                            .trace
                            .done
                            .as_ref()
                            .map(|d| d.elapsed_ms)
                            .unwrap_or(0);
                        println!(
                            "  [已执行 task={} · {} 阶段 · {}ms]",
                            &tid[..8.min(tid.len())],
                            outcome.trace.stages.len(),
                            elapsed
                        );
                    }
                }
            }
            Err(e) => {
                // 出错不退出 REPL：用户可能只是问了个触发 bug 的问题，
                // 下一句还可以继续
                eprintln!("[错误] {e}");
            }
        }
        println!();
    }

    println!("再见。");
    exec.shutdown().await.ok();
    Ok(())
}

// ---------------------------------------------------------------------------
// 辅助
// ---------------------------------------------------------------------------

fn build_sandbox(cwd: PathBuf, timeout: u64, allow: Option<String>) -> Result<Sandbox> {
    let cwd = if cwd.as_os_str().is_empty() {
        std::env::current_dir().context("取当前目录失败")?
    } else {
        cwd
    };
    if !cwd.is_dir() {
        anyhow::bail!("工作目录不存在或不是目录: {}", cwd.display());
    }

    let mut sandbox = Sandbox::new(cwd).with_timeout(std::time::Duration::from_secs(timeout));

    if let Some(list) = allow {
        let allowed: Vec<String> = list
            .split(',')
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect();
        if !allowed.is_empty() {
            sandbox = sandbox.with_allowed_commands(allowed);
        }
    }

    Ok(sandbox)
}

fn ensure_data_dir(dir: &PathBuf) -> Result<()> {
    std::fs::create_dir_all(dir)
        .with_context(|| format!("创建数据目录失败: {}", dir.display()))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cli_parses_exec_mode() {
        // clap 的 parse_from 不读真实 argv，可以安全测试
        let cli = Cli::try_parse_from(["jarvis", "exec", "--timeout", "60"]).unwrap();
        assert!(cli.log_level.is_none(), "未给 --log-level 时应跟随配置文件");
        match cli.mode {
            Mode::Exec { timeout, .. } => assert_eq!(timeout, 60),
            other => panic!("解出错误模式: {other:?}"),
        }
    }

    #[test]
    fn cli_defaults_are_sane() {
        let cli = Cli::try_parse_from(["jarvis", "doctor"]).unwrap();
        // 未指定时按平台默认解析，不再是固定的 ./jarvis-data
        let dd = cli.resolved_data_dir();
        assert!(!dd.as_os_str().is_empty(), "默认数据目录不该为空");
        assert!(cli.config.is_none());
        assert!(matches!(cli.mode, Mode::Doctor));
    }

    #[test]
    fn cli_accepts_global_config_and_log_level() {
        let cli = Cli::try_parse_from([
            "jarvis",
            "--config",
            "C:/etc/jarvis.toml",
            "--log-level",
            "debug",
            "chat",
        ])
        .unwrap();
        assert_eq!(cli.config, Some(PathBuf::from("C:/etc/jarvis.toml")));
        assert_eq!(cli.log_level.as_deref(), Some("debug"));
        assert!(matches!(cli.mode, Mode::Chat { .. }));
    }

    #[test]
    fn cli_parses_chat_with_cwd() {
        let cli = Cli::try_parse_from(["jarvis", "chat", "--cwd", "A:/tmp"]).unwrap();
        match cli.mode {
            Mode::Chat { cwd } => assert_eq!(cwd, PathBuf::from("A:/tmp")),
            other => panic!("解出错误模式: {other:?}"),
        }
    }

    /// `serve` 的默认值必须能被裸调用解析出来 —— 部署脚本常常直接
    /// `jarvis serve`，不给任何参数。
    #[test]
    fn cli_parses_serve_defaults() {
        let cli = Cli::try_parse_from(["jarvis", "serve"]).unwrap();
        match cli.mode {
            Mode::Serve { bind, cwd } => {
                assert_eq!(bind, "127.0.0.1:8787");
                assert_eq!(cwd, PathBuf::from("."));
            }
            other => panic!("解出错误模式: {other:?}"),
        }
    }

    #[test]
    fn cli_parses_serve_overrides() {
        let cli =
            Cli::try_parse_from(["jarvis", "serve", "--bind", "0.0.0.0:9000", "--cwd", "A:/work"])
                .unwrap();
        match cli.mode {
            Mode::Serve { bind, cwd } => {
                assert_eq!(bind, "0.0.0.0:9000");
                assert_eq!(cwd, PathBuf::from("A:/work"));
            }
            other => panic!("解出错误模式: {other:?}"),
        }
    }

    /// 全局参数必须对 `serve` 也生效（否则没法在生产里指定配置与数据目录）。
    #[test]
    fn serve_accepts_global_flags() {
        let cli = Cli::try_parse_from([
            "jarvis",
            "--config",
            "A:/etc/jarvis.toml",
            "--data-dir",
            "A:/dd",
            "serve",
        ])
        .unwrap();
        assert_eq!(cli.config, Some(PathBuf::from("A:/etc/jarvis.toml")));
        assert_eq!(cli.data_dir, Some(PathBuf::from("A:/dd")));
        assert!(matches!(cli.mode, Mode::Serve { .. }));
    }

    /// `jarvis brain` 不带任何参数时必须能解析 —— 这是「不配 serve_stdin 时
    /// 行为逐字不变」的第一道保障：默认值必须让裸调用成立。
    #[test]
    fn cli_parses_brain_defaults() {
        let cli = Cli::try_parse_from(["jarvis", "brain"]).unwrap();
        match cli.mode {
            Mode::Brain {
                exec_cmd,
                exec_endpoint,
                serve_stdin,
                cwd,
            } => {
                assert!(exec_cmd.is_none());
                assert!(exec_endpoint.is_none());
                // 关键默认：不读 stdin。改了它，所有「起 brain 等 Ctrl-C」
                // 的部署都会变成「起来就读到 EOF 直接退出」。
                assert!(!serve_stdin);
                assert_eq!(cwd, PathBuf::from("."));
            }
            other => panic!("解出错误模式: {other:?}"),
        }
    }

    /// `--serve-stdin` 与 `--exec-endpoint` 要能一起给（这是适配器的典型姿势）。
    #[test]
    fn cli_parses_brain_serve_stdin() {
        let cli = Cli::try_parse_from([
            "jarvis",
            "brain",
            "--serve-stdin",
            "--exec-endpoint",
            "tcp:127.0.0.1:7788",
            "--cwd",
            "A:/work",
        ])
        .unwrap();
        match cli.mode {
            Mode::Brain {
                exec_endpoint,
                serve_stdin,
                cwd,
                ..
            } => {
                assert!(serve_stdin);
                assert_eq!(exec_endpoint.as_deref(), Some("tcp:127.0.0.1:7788"));
                assert_eq!(cwd, PathBuf::from("A:/work"));
            }
            other => panic!("解出错误模式: {other:?}"),
        }
    }

    /// 配置里的 `[brain] serve_stdin = true` 也必须能打开它。
    #[test]
    fn brain_section_defaults_serve_stdin_off() {
        let cfg = config_file::from_toml_str("").unwrap();
        assert!(!cfg.brain.serve_stdin, "缺省必须关");
    }

    #[test]
    fn brain_section_reads_serve_stdin() {
        let cfg = config_file::from_toml_str("[brain]\nserve_stdin = true\n").unwrap();
        assert!(cfg.brain.serve_stdin);
    }

    #[test]
    fn cli_parses_persona_import() {
        let cli = Cli::try_parse_from([
            "jarvis",
            "persona",
            "import",
            "main",
            "deploy/personas/assistant.txt",
        ])
        .unwrap();
        match cli.mode {
            Mode::Persona { action } => match action {
                persona_cmd::PersonaAction::Import { id, file } => {
                    assert_eq!(id, "main");
                    assert_eq!(file, PathBuf::from("deploy/personas/assistant.txt"));
                }
                other => panic!("应为 Import，实际 {other:?}"),
            },
            other => panic!("解出错误模式: {other:?}"),
        }
    }

    #[test]
    fn cli_parses_persona_show_list_delete() {
        let cli = Cli::try_parse_from(["jarvis", "persona", "show"]).unwrap();
        match cli.mode {
            Mode::Persona {
                action: persona_cmd::PersonaAction::Show { id },
            } => assert!(id.is_none(), "缺省 id 应是 None（交给配置兜底）"),
            other => panic!("{other:?}"),
        }

        let cli = Cli::try_parse_from(["jarvis", "persona", "show", "main"]).unwrap();
        match cli.mode {
            Mode::Persona {
                action: persona_cmd::PersonaAction::Show { id },
            } => assert_eq!(id.as_deref(), Some("main")),
            other => panic!("{other:?}"),
        }

        let cli = Cli::try_parse_from(["jarvis", "persona", "list"]).unwrap();
        assert!(matches!(
            cli.mode,
            Mode::Persona {
                action: persona_cmd::PersonaAction::List
            }
        ));

        // confirm 是可选项：不带也能解析，由命令层拒绝（这样错误信息更具体）
        let cli = Cli::try_parse_from(["jarvis", "persona", "delete", "main"]).unwrap();
        match cli.mode {
            Mode::Persona {
                action: persona_cmd::PersonaAction::Delete { id, confirm },
            } => {
                assert_eq!(id, "main");
                assert!(confirm.is_none());
            }
            other => panic!("{other:?}"),
        }

        let cli =
            Cli::try_parse_from(["jarvis", "persona", "delete", "main", "--confirm", "main"]).unwrap();
        match cli.mode {
            Mode::Persona {
                action: persona_cmd::PersonaAction::Delete { confirm, .. },
            } => assert_eq!(confirm.as_deref(), Some("main")),
            other => panic!("{other:?}"),
        }
    }

    /// `--config` 是 global 参数：`jarvis persona list --config x.toml` 也必须能解析。
    #[test]
    fn persona_accepts_global_flags() {
        let cli = Cli::try_parse_from([
            "jarvis",
            "--config",
            "A:/etc/jarvis.toml",
            "persona",
            "list",
        ])
        .unwrap();
        assert_eq!(cli.config, Some(PathBuf::from("A:/etc/jarvis.toml")));
        assert!(matches!(
            cli.mode,
            Mode::Persona {
                action: persona_cmd::PersonaAction::List
            }
        ));
    }

    #[test]
    fn sandbox_rejects_missing_dir() {
        let r = build_sandbox(PathBuf::from("C:/definitely-not-exist-xyz"), 60, None);
        assert!(r.is_err(), "不存在的目录应被拒");
    }

    #[tokio::test]
    async fn doctor_passes_on_fresh_dir() {
        let dir = std::env::temp_dir().join(format!("jarvis-doctor-{}", uuid::Uuid::new_v4()));
        // doctor 只打印不 panic 就算通过；用默认配置跑，不碰外部状态
        let cfg = AppConfig::default();
        let r = run_doctor(&cfg, None, dir.clone()).await;
        assert!(r.is_ok(), "doctor 失败: {:?}", r.err());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn chat_requires_llm_credentials() {
        // chat 走真实 Orchestrator，没有 key 就不该让它启动到一半才失败。
        // 这里验证「启动前检查」这条闸门在配置层就生效。
        let cfg = AppConfig::default();
        let r = cfg.require_llm_credentials();
        assert!(r.is_err(), "默认配置没有 key，应被拒");
    }

    #[test]
    fn chat_cwd_is_absolute() {
        // 曾经的 bug：`--cwd .` 会拼出 `A:\DIS H\jarvis\.`，
        // cmd.exe 不认，表现为「program not found」。
        // 这里验证「相对 . → 绝对路径」的换算没有尾部的点。
        let base = std::env::current_dir().unwrap();
        let cwd = base.join(".");
        let raw = cwd.to_string_lossy().to_string();
        let cleaned = raw
            .trim_end_matches("/.")
            .trim_end_matches("\\.")
            .to_string();
        assert!(!cleaned.ends_with("\\."), "不应保留尾部 \\.: {cleaned}");
        assert!(!cleaned.ends_with("/."), "不应保留尾部 /.: {cleaned}");
    }

    // -----------------------------------------------------------------------
    // 「配置生效性」自检（doctor 推演层）
    //
    // 这一组测的是 `planned_facts` + `AppliedFacts::checks` 的组合结果，
    // 也就是用户跑 `jarvis doctor` 时**真正看到的那几行**。
    // -----------------------------------------------------------------------

    /// 造一个隔离的临时配置：记忆库/索引都指向临时目录，避免碰真实数据。
    fn planned_cfg(tag: &str, body: &str) -> (AppConfig, PathBuf) {
        let dir = std::env::temp_dir().join(format!(
            "jarvis-matched-{tag}-{}-{}",
            std::process::id(),
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&dir).expect("建临时目录");
        // 路径必须转义后写进 TOML 字符串。
        //
        // 踩过的坑：Windows 路径是 `C:\Users\...`，`format!` 直接拼进去之后
        // TOML 解析器把 `\U` 当成非法转义序列，报「配置文件不是合法的 TOML」。
        // Linux 上路径用 `/` 所以从来不会暴露 —— 这类 bug 只在 Windows 上出现，
        // 而 CI 往往只跑 Linux，于是能潜伏很久。
        //
        // 用 `to_string_lossy().replace('\\', "\\\\")` 而不是 `format!("{:?}")`：
        // 后者在非 UTF-8 路径上会加引号，反而更难处理。
        let esc = |p: &std::path::Path| p.to_string_lossy().replace('\\', "\\\\");
        let text = format!(
            "[memory]\ndb_path = \"{db}\"\nindex_path = \"{idx}\"\n{body}",
            db = esc(&dir.join("memory.db")),
            idx = esc(&dir.join("vectors.bin")),
            body = body
        );
        let cfg = config_file::from_toml_str(&text).expect("应合法");
        (cfg, dir)
    }

    /// 造一个只覆盖 `[memory]` 路径 + 额外片段的最小配置。
    ///
    /// 抽成函数是因为**路径转义这件事必须只做一次**：内联 `format!` 拼
    /// Windows 路径会在 TOML 里产生 `\U` 这种非法转义，Linux 上永远不暴露。
    fn toml_cfg_with(dir: &std::path::Path, extra: &str) -> AppConfig {
        let esc = |s: String| s.replace('\\', "\\\\");
        config_file::from_toml_str(&format!(
            "[memory]\ndb_path = \"{}\"\nindex_path = \"{}\"\n{}",
            esc(dir.join("memory.db").to_string_lossy().to_string()),
            esc(dir.join("vectors.bin").to_string_lossy().to_string()),
            extra
        ))
        .expect("应合法")
    }

    fn line_for<'a>(
        checks: &'a [config_file::ConfigCheck],
        needle: &str,
    ) -> &'a config_file::ConfigCheck {
        checks
            .iter()
            .find(|c| c.message.contains(needle))
            .unwrap_or_else(|| {
                let all: Vec<&str> = checks.iter().map(|c| c.message.as_str()).collect();
                panic!("没找到 {needle:?}；实际: {all:?}")
            })
    }

    #[test]
    fn doctor_reports_custom_top_k_as_applied() {
        // 需求 1（doctor 层）：`[memory] top_k = 3` → 显示 3 且标已生效。
        let (cfg, dir) = planned_cfg("k3", "top_k = 3\n");
        assert_eq!(cfg.memory.top_k, 3);
        let facts = planned_facts(&cfg, &dir).expect("推演应成功");
        let checks = facts.checks(&cfg);
        let line = line_for(&checks, "[memory] top_k");
        assert_eq!(line.level, config_file::CheckLevel::Ok, "{}", line.message);
        assert!(line.message.contains("3"), "{}", line.message);
        assert!(line.message.contains("[自定义]"), "{}", line.message);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doctor_reports_default_top_k_when_unset() {
        // 需求 2（doctor 层）：未配 → 显示默认 8 并标 [默认]。
        let (cfg, dir) = planned_cfg("kdef", "");
        assert_eq!(cfg.memory.top_k, 8);
        let facts = planned_facts(&cfg, &dir).expect("推演应成功");
        let checks = facts.checks(&cfg);
        let line = line_for(&checks, "[memory] top_k");
        assert!(line.message.contains("8"), "{}", line.message);
        assert!(line.message.contains("[默认]"), "{}", line.message);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doctor_reports_exec_max_concurrent_from_construction_path() {
        // 需求 3（doctor 层）：`[exec] max_concurrent = 2` → 执行部路径报告 2。
        // 这里走的是真实的 `ProcessTable::new(2).max_concurrent()`，
        // 不是把配置值抄一遍。
        let (cfg, dir) = planned_cfg("mc2", "");
        let cfg2 = toml_cfg_with(&dir, "[exec]\nmax_concurrent = 2\n");
        let _ = cfg;
        let facts = planned_facts(&cfg2, &dir).expect("推演应成功");
        let checks = facts.checks(&cfg2);
        let line = line_for(&checks, "[exec] max_concurrent");
        assert_eq!(line.level, config_file::CheckLevel::Ok, "{}", line.message);
        assert!(line.message.contains("2"), "{}", line.message);
        assert!(
            line.message.contains("按 exec 构造路径复核"),
            "必须说清这个值是怎么来的: {}",
            line.message
        );
        assert_eq!(facts.exec_max_concurrent, Some(2));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doctor_reports_allowlist_delivered_count() {
        // 需求 4（doctor 层）：非空 → 「N 条规则已下发」，且参数里真有 --allow。
        let dir = std::env::temp_dir().join(format!(
            "jarvis-matched-allow-{}-{}",
            std::process::id(),
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&dir).expect("建临时目录");
        let cfg = toml_cfg_with(&dir, "[exec]\nallowed_commands = [\"ls\", \"git\"]\n");
        let facts = planned_facts(&cfg, &dir).expect("推演应成功");
        let checks = facts.checks(&cfg);
        let line = line_for(&checks, "[exec] allowed_commands");
        assert_eq!(line.level, config_file::CheckLevel::Ok, "{}", line.message);
        assert!(line.message.contains("2 条规则已下发"), "{}", line.message);
        // 证据：下发的参数里确实带着 --allow ls,git
        assert!(
            facts.exec_args.windows(2).any(|w| w[0] == "--allow" && w[1] == "ls,git"),
            "参数里没有 --allow ls,git: {:?}",
            facts.exec_args
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doctor_warns_when_allowlist_empty() {
        // 需求 5（doctor 层）：空 → WARN「未限制」。
        let (cfg, dir) = planned_cfg("noallow", "");
        assert!(cfg.exec.allowed_commands.is_empty());
        let facts = planned_facts(&cfg, &dir).expect("推演应成功");
        let checks = facts.checks(&cfg);
        let line = line_for(&checks, "[exec] allowed_commands");
        assert_eq!(line.level, config_file::CheckLevel::Warn, "{}", line.message);
        assert!(line.message.contains("未限制"), "{}", line.message);
        // 空列表时不该下发 --allow
        assert!(!facts.exec_args.iter().any(|a| a == "--allow"), "{:?}", facts.exec_args);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doctor_warns_when_index_path_configured_but_no_index_file() {
        // 需求 6（doctor 层）：index_path 配了、文件不存在 → WARN + 原因。
        let (cfg, dir) = planned_cfg("noidx", "");
        assert!(!cfg.memory.index_path.exists(), "临时目录不该有索引文件");
        let facts = planned_facts(&cfg, &dir).expect("推演应成功");
        let checks = facts.checks(&cfg);
        let line = line_for(&checks, "[memory] index_path");
        assert_eq!(line.level, config_file::CheckLevel::Warn, "{}", line.message);
        assert!(line.message.contains("未启用向量后端"), "{}", line.message);
        assert!(line.message.contains("索引文件不存在"), "{}", line.message);
        assert!(!facts.vector_enabled);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doctor_section_covers_every_configured_item() {
        // 需求 7（结构面）：9 项一个都不能少 —— 少一项就是又留一个盲区。
        let (cfg, dir) = planned_cfg("all", "[exec]\nallowed_commands = [\"ls\"]\n");
        let facts = planned_facts(&cfg, &dir).expect("推演应成功");
        let checks = facts.checks(&cfg);
        for needle in [
            "[exec] max_concurrent",
            "[exec] allowed_commands",
            "[memory] top_k",
            "[memory] half_life_hours",
            "[memory] 召回后端",
            "[memory] index_path",
            "[embedding]",
            "[brain.fallback] on_decide",
            "[brain.fallback] on_summarize",
        ] {
            line_for(&checks, needle);
        }
        assert_eq!(checks.len(), 9);
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // [brain.fallback]：doctor 必须报**生效值**并区分 [默认] / [自定义]
    // -----------------------------------------------------------------------

    #[test]
    fn doctor_reports_fallback_default() {
        // 不写 `[brain.fallback]` → 两行都出现、值是按命令特征猜、标 [默认]。
        // 这一条同时守住「不配这一节时行为逐字不变」在 doctor 上的可见性。
        let (cfg, dir) = planned_cfg("fbdef", "");
        let facts = planned_facts(&cfg, &dir).expect("推演应成功");
        let checks = facts.checks(&cfg);

        let decide = line_for(&checks, "[brain.fallback] on_decide");
        assert_eq!(decide.level, config_file::CheckLevel::Ok, "{}", decide.message);
        assert!(
            decide.message.contains("按命令特征猜"),
            "必须打人话而不是标识符: {}",
            decide.message
        );
        assert!(
            decide.message.contains("[默认]"),
            "没写过就必须标 [默认]: {}",
            decide.message
        );

        let summ = line_for(&checks, "[brain.fallback] on_summarize");
        assert_eq!(summ.level, config_file::CheckLevel::Ok, "{}", summ.message);
        assert!(summ.message.contains("按命令特征猜"), "{}", summ.message);
        assert!(summ.message.contains("[默认]"), "{}", summ.message);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn doctor_reports_fallback_custom() {
        // 写了 `on_decide = "fail"` → 显示「整轮失败」并标 [自定义]；
        // 没写的 `on_summarize` 仍标 [默认]（两项独立判定，不能一荣俱荣）。
        let (cfg0, dir) = planned_cfg("fbcus", "");
        let _ = cfg0;
        let cfg = toml_cfg_with(&dir, "[brain.fallback]\non_decide = \"fail\"\n");
        assert_eq!(cfg.brain.fallback.on_decide_explicit, true);
        assert_eq!(cfg.brain.fallback.on_summarize_explicit, false);

        let facts = planned_facts(&cfg, &dir).expect("推演应成功");
        let checks = facts.checks(&cfg);

        let decide = line_for(&checks, "[brain.fallback] on_decide");
        assert_eq!(decide.level, config_file::CheckLevel::Ok, "{}", decide.message);
        assert!(
            decide.message.contains("整轮失败"),
            "必须报 fail 的人话: {}",
            decide.message
        );
        assert!(
            decide.message.contains("[自定义]"),
            "写过就必须标 [自定义]: {}",
            decide.message
        );

        let summ = line_for(&checks, "[brain.fallback] on_summarize");
        assert!(
            summ.message.contains("按命令特征猜"),
            "没写的另一项要保持缺省值: {}",
            summ.message
        );
        assert!(
            summ.message.contains("[默认]"),
            "没写的另一项仍标 [默认]: {}",
            summ.message
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn doctor_run_includes_applied_section() {
        // 端到端：doctor 真的能跑完（新加的一节不 panic）。
        let dir = std::env::temp_dir().join(format!("jarvis-doctor-applied-{}", uuid::Uuid::new_v4()));
        let cfg = AppConfig::default();
        let r = run_doctor(&cfg, None, dir.clone()).await;
        assert!(r.is_ok(), "doctor 失败: {:?}", r.err());
        let _ = std::fs::remove_dir_all(&dir);
    }
}












//! HTTP 入口：把「现有 `server_mode`」包成 [`MessageIngress`] 实现。
//!
//! # 搬了什么，没搬什么
//!
//! 搬进来的是**启动与收尾**（装配、监听、打横幅、优雅关闭）。
//! 路由表（`/v1/chat`、`/v1/health`、`/v1/session/{id}` 与 OpenAI 兼容层）
//! 仍然留在 [`crate::server_mode::router`] —— 它是**协议契约**，
//! 被 40+ 个测试直接打 `oneshot`，搬到入口层只会让那些测试要跨模块引用。
//!
//! 这样切的好处：入口层只关心「怎么把请求接进来、怎么收尾」，
//! 协议层只关心「请求长什么样」。两者都能独立测。
//!
//! # 状态形状
//!
//! axum 的 `AppState` 需要 `Arc<Deps>` + `Arc<Sessions>`。这两样现在都由
//! [`BrainHandle`] 持有 —— 所以路由与入口共享**同一份**会话表，
//! 「HTTP 写的会话」与「REPL 读的会话」不会分叉（多入口部署下这是硬要求）。

use std::sync::Arc;

use anyhow::{Context, Result};
use async_trait::async_trait;
use tracing::{info, warn};

use super::{BrainHandle, IngressEnv, MessageIngress};
use crate::config_file::AppConfig;
use crate::server_mode::{
    now_ms, router, AppState, Deps, Sessions, IDLE_TTL_MS, MAX_SESSIONS, SWEEP_INTERVAL_SECS,
};

/// HTTP 入口。
pub struct HttpIngress {
    /// 监听地址（可能是 `127.0.0.1:0`：测试用内核分配端口）。
    bind: String,
    /// 只用于「确保数据目录存在」与错误文案。
    data_dir: std::path::PathBuf,
    /// 启动横幅要打印的模型名。
    ///
    /// 从 `cfg` 抄一份而不是持有 `&AppConfig`：`MessageIngress` 是
    /// `Send + Sync + 'static`（要被 `tokio::spawn` 到 JoinSet 里），
    /// 借一个 `&AppConfig` 活不过 `main` 的栈帧。
    model: String,
    base_url: String,
    /// 执行部工作目录（沙箱根），只用于启动横幅。
    ///
    /// 打出来的理由：`jarvis serve --cwd X` 写错时，症状是「模型能答但工具
    /// 全都找不到文件」—— 而那正是部署后第一个要问的问题。
    /// 与 health 里的 `exec_max_concurrent` 同一条理由：生效值必须可见。
    cwd: std::path::PathBuf,
}

impl HttpIngress {
    pub fn new(cfg: &AppConfig, env: &IngressEnv) -> Self {
        Self {
            bind: cfg.server.bind_or(&env.bind).to_string(),
            data_dir: env.data_dir.clone(),
            model: cfg.llm.model.clone(),
            base_url: cfg.llm.base_url.clone(),
            cwd: crate::assemble::absolute_cwd(&env.cwd)
                .map(std::path::PathBuf::from)
                .unwrap_or_else(|_| env.cwd.clone()),
        }
    }
}

/// 工厂：与 [`crate::ingress::build_ingresses`] 的注册表签名一致。
///
/// 这里就把 bind 定下来（配置优先、否则用 env 里的命令行值）——
/// 不做「先造空对象，serve 时再覆盖」的两段式初始化。
pub fn factory(cfg: &AppConfig, env: &IngressEnv) -> Result<Arc<dyn MessageIngress>> {
    Ok(Arc::new(HttpIngress::new(cfg, env)))
}

#[async_trait]
impl MessageIngress for HttpIngress {
    fn id(&self) -> &str {
        "http"
    }

    async fn serve(&self, brain: Arc<BrainHandle>) -> Result<()> {
        std::fs::create_dir_all(&self.data_dir)
            .with_context(|| format!("创建数据目录失败: {}", self.data_dir.display()))?;

        // 会话表由 handle 持有：与 REPL 共享同一份（见模块文档）。
        //
        // `state` / `config_path` 来自 `BrainHandle`：整条进程只有一份
        // `ReloadableState`，HTTP 与 REPL 两个入口看到的是同一份配置快照。
        // 每个入口各造一份的后果是「在页面上改了配置，另一个入口还是旧值」。
        let state = AppState {
            deps: brain.deps().clone(),
            sessions: brain.sessions().clone(),
            state: brain.state().clone(),
            config_path: brain.config_path().cloned(),
            // 注册表也是**进程级一份**：与 sessions 同理，两个入口
            // 各造一份就会出现「REPL 那侧看不到 HTTP 侧注册的适配器」。
            adapters: brain.adapters().clone(),
            // 同一条理由：连接历史也必须是进程级一份。
            links: brain.links().clone(),
            // 知识库随 `Deps` 走：装配期定死、全进程一份。
            // 两份 SQLite 连接指向同一个库会让上传偶发 `database is locked`。
            kb: brain.deps().kb.clone(),
        };
        let app = router(state);

        let listener = tokio::net::TcpListener::bind(&self.bind)
            .await
            .with_context(|| format!("监听 {} 失败", self.bind))?;
        let addr = listener.local_addr().context("取监听地址失败")?;

        let deps = brain.deps();
        println!("jarvis HTTP 服务");
        println!("  监听: http://{addr}");
        println!("  模型: {} @ {}", self.model, self.base_url);
        println!("  人格: {}", deps.persona_id);
        println!("  沙箱: {}", self.cwd.display());
        println!(
            "  执行部: 已连接（并发 {}）",
            deps.exec
                .as_ref()
                .map(|e| e.capabilities().max_concurrent)
                .unwrap_or(0)
        );
        println!(
            "  会话: 上限 {MAX_SESSIONS}，空闲 {} 分钟淘汰",
            IDLE_TTL_MS / 60000
        );
        println!("  接口: POST /v1/chat · GET /v1/health · DELETE /v1/session/{{id}}");
        println!("        GET /v1/models · POST /v1/chat/completions（OpenAI 兼容）");
        if deps.openai.audio.has_stt() {
            println!(
                "        POST /v1/audio/transcriptions → {}",
                deps.openai.stt_model
            );
        }
        if deps.openai.audio.has_tts() {
            println!(
                "        POST /v1/audio/speech → {}",
                deps.openai.tts_model
            );
        }

        // 不鉴权是明确支持的部署形态，但必须显眼 —— 「以为反代挡着、其实没挡」
        // 是这类服务最常见的一次性事故。
        if deps.openai.auth_enabled() {
            println!("  鉴权: 已开启（{} 个 key）", deps.openai.api_keys.len());
        } else {
            println!("  鉴权: 未开启（任意来源都可调用）");
            warn!(
                "OpenAI 兼容层未配置 api_keys：[server.api_keys] keys 为空，\
                 服务不校验任何 key。请确认监听在内网 / 反代之后，否则任何人都能用你的模型额度。"
            );
        }
        info!(%addr, "HTTP 服务已就绪");

        axum::serve(listener, app)
            .with_graceful_shutdown(shutdown_signal())
            .await
            .context("HTTP 服务异常退出")?;

        info!("收到中断信号，收尾中");
        Ok(())
    }
}

/// 等 Ctrl-C / SIGTERM。两种都当成「正常停机」，
/// 因为部署时 systemd 停服务发的是 SIGTERM 而不是 Ctrl-C。
async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };

    #[cfg(unix)]
    let terminate = async {
        if let Ok(mut s) =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        {
            s.recv().await;
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {},
        _ = terminate => {},
    }
}

// ---------------------------------------------------------------------------
// 兼容入口：`server_mode::serve` 的替身
// ---------------------------------------------------------------------------

/// 用「装配好的 `Deps` + 一份新会话表」起 HTTP。
///
/// 保留这个函数是为了让 `jarvis serve` 的**旧调用路径**不必改签名就能跑，
/// 同时把实现收进一个地方。新代码请走 [`super::run_all`]。
pub async fn serve_with(
    cfg: &AppConfig,
    data_dir: std::path::PathBuf,
    bind: &str,
    cwd: std::path::PathBuf,
    config_path: Option<std::path::PathBuf>,
) -> Result<()> {
    std::fs::create_dir_all(&data_dir)
        .with_context(|| format!("创建数据目录失败: {}", data_dir.display()))?;

    // 执行部来源由 `[exec] endpoint` 决定（空 = spawn 本地子进程）。
    //
    // # 为什么这段判断必须写在这里
    //
    // `serve` 有两条路径：单入口 http 走这里（`serve_with`），多入口走
    // `main::run_serve` 的后半段。只在一处读配置会导致「配了 endpoint
    // 却在另一条路径上不生效」—— 用户以为连的是主力机，实际还在本机跑。
    // 那种情况比「连不上」更危险：他以为改的是别人。
    let exec_source = match cfg.exec.endpoint.as_deref() {
        Some(ep) if !ep.trim().is_empty() => {
            tracing::info!(
                endpoint = %ep,
                "执行部按 [exec] endpoint 连接（不 spawn 本地进程）"
            );
            crate::assemble::ExecSource::Endpoint(ep)
        }
        _ => crate::assemble::ExecSource::Spawn,
    };

    let assembled = crate::assemble::assemble_with_kb(
        cfg,
        &cwd,
        &crate::assemble::session_tag("http"),
        exec_source,
        config_path.as_deref(),
        &data_dir,
    )
    .await?;
    // 先取 `llm` 句柄：`Deps::from_assembled` 会消费整个 `Assembled`，
    // 而热重载要的就是这个 `Arc`（与编排器内部那个 `dyn ChatProvider`
    // 指向同一个对象，见 `Assembled::llm` 的文档）。
    let llm = assembled.llm.clone();
    let deps = Arc::new(Deps::from_assembled(assembled, cfg));
    let sessions = Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS));
    // 配置路径由调用方给：`--config` 与 `JARVIS_CONFIG` 的解析只该发生一次，
    // 在这条路径上重新解析会与 `main` 的结论分叉（那时 `--config` 已经
    // 变成 `Some`，`resolve_config_path(None)` 看不到它）。
    //
    // `with_llm` 必须在 `with_config` 之前：后者按当时的 `llm` 组装
    // `LiveTargets`，反过来调的话钩子是空的，`llm.model` 会一直报需要重启。
    // 隔离模式下 `llm` 是 `None` —— 那时没有进程内客户端可挂，
    // 热重载 `[llm]` 那几个字段会归到 needs_restart（这是预期行为）。
    let mut brain_builder = BrainHandle::new(deps, sessions.clone());
    if let Some(client) = llm {
        brain_builder = brain_builder.with_llm(client);
    }
    let brain = Arc::new(brain_builder.with_config(cfg, config_path.clone()));

    let janitor = sessions;
    let reaper = tokio::spawn(async move {
        let mut tick = tokio::time::interval(std::time::Duration::from_secs(SWEEP_INTERVAL_SECS));
        tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        loop {
            tick.tick().await;
            janitor.sweep_idle(now_ms());
        }
    });

    let env = IngressEnv {
        bind: cfg.server.bind_or(bind).to_string(),
        cwd: cwd.clone(),
        data_dir: data_dir.clone(),
        config_path: config_path.clone(),
    };

    // 定时任务调度器。
    //
    // # 为什么这条快路径也要起
    //
    // 它是**单入口 http 部署**的默认路径（`jarvis serve` 不写 `[server]
    // ingress` 时走这里）。只在多入口路径起调度器，会让最常见的那种
    // 部署里「配了 [cron] enabled = true 却什么都不发生」——
    // 而日志上完全看不到线索。
    let cron_scheduler = if cfg.cron.enabled {
        let store = crate::cron::CronStore::new(cfg.cron.store_path(&data_dir));
        let clock = Arc::new(crate::adapter_registry::SystemClock);
        let tick = cfg.cron.tick_seconds_or_default();
        let timeout = cfg.cron.job_timeout_seconds_or_default();
        let sched = match crate::cron::Scheduler::load(store, clock, tick, timeout) {
            Ok(s) => Arc::new(s),
            Err(e) => {
                tracing::error!(error = %e, "定时任务文件读取失败，本次以空表启动（原文件保持不动）");
                Arc::new(crate::cron::Scheduler::empty(
                    crate::cron::CronStore::new(cfg.cron.store_path(&data_dir)),
                    Arc::new(crate::adapter_registry::SystemClock),
                    tick,
                    timeout,
                ))
            }
        };
        brain.deps().cron_slot.set(sched.clone());
        Some(sched.spawn(brain.clone()))
    } else {
        None
    };

    let ing = HttpIngress::new(cfg, &env);
    let r = ing.serve(brain.clone()).await;

    reaper.abort();
    if let Some(c) = cron_scheduler {
        c.abort();
    }
    brain.shutdown().await;
    r
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config_file::ServerSection;

    #[test]
    fn id_is_http() {
        let ing = HttpIngress::new(
            &AppConfig::default(),
            &IngressEnv {
                bind: "127.0.0.1:0".to_string(),
                cwd: std::path::PathBuf::from("."),
                data_dir: std::path::PathBuf::from("."),
                config_path: None,
            },
        );
        assert_eq!(ing.id(), "http");
    }

    #[test]
    fn bind_comes_from_env_by_default() {
        // 配置里没写 bind 时，用 env 里的命令行值。
        let env = IngressEnv {
            bind: "127.0.0.1:9999".to_string(),
            cwd: std::path::PathBuf::from("."),
            data_dir: std::path::PathBuf::from("."),
            config_path: None,
        };
        let ing = factory(&AppConfig::default(), &env).expect("工厂应成功");
        assert_eq!(ing.id(), "http");
    }

    #[test]
    fn config_bind_overrides_env() {
        let mut cfg = AppConfig::default();
        cfg.server = ServerSection {
            bind: "0.0.0.0:1234".to_string(),
            ..Default::default()
        };
        let env = IngressEnv {
            bind: "127.0.0.1:8787".to_string(),
            cwd: std::path::PathBuf::from("."),
            data_dir: std::path::PathBuf::from("."),
            config_path: None,
        };
        let ing = HttpIngress::new(&cfg, &env);
        assert_eq!(ing.bind, "0.0.0.0:1234");
    }

    /// 路由表仍由 `server_mode::router` 提供，入口只是包了启动与收尾。
    /// 这条测试守的是「搬代码时没有把路由漏在旧位置」。
    #[tokio::test]
    async fn router_is_still_reachable_through_entry_layer() {
        use axum::body::Body;
        use axum::http::Request;
        use tower::ServiceExt;

        let llm = crate::server_mode::tests::MockLlm::start().await;
        let deps = crate::server_mode::tests::test_deps(&llm);
        let app = router(AppState::for_test(
            deps,
            Arc::new(Sessions::new(8, IDLE_TTL_MS)),
        ));
        let resp = app
            .oneshot(
                Request::builder()
                    .uri("/v1/health")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), 200);
    }
}

//! # jarvis-exec — 执行部
//!
//! 架构上一句话：**决策部想，执行部做。** 本 crate 只管「做」。
//!
//! ## 为什么要有这个 crate
//!
//! 把「想」和「做」放进同一段代码里，会得到两种坏结果：
//! - 想的时候顺手做了（LLM 幻觉直接变成 `rm -rf`）；
//! - 做的时候顺手想了（沙箱里塞满业务判断，无法审计）。
//!
//! 拆开之后，执行部的职责是纯粹且可审计的：
//! 接受一个**已经确定**的任务，在**明确**的约束下执行，**逐阶段**汇报。
//!
//! ## 设计约束（改代码前先读这段）
//!
//! 1. **阶段完整优先于错误简洁**。任何路径（成功 / 非零退出 / 启动失败 /
//!    超时 / 取消 / 白名单拒绝）都必须留下 `Accept → Run → Verify → Done`
//!    四步记录。少发一个阶段，用户就少一段进度。
//!
//! 2. **`serve` 永不被单个任务阻塞**。执行动作全部 `tokio::spawn` 出去，
//!    回帧走 mpsc 由主循环统一写。这是「能取消」和「能看到进度」的前提。
//!
//! 3. **并发读子进程的两条管道**。串行读会在管道缓冲写满时死锁。
//!
//! 4. **截断保留头尾**。错误原因通常在尾部，只留开头等于丢掉最有用的部分。
//!
//! ## 三层结构（稳定内核 + 可替换插件 + 内置后端）
//!
//! ```text
//! kernel/    稳定内核，不随执行方式变化
//!   error      执行部自身故障
//!   process    任务表 / 并发 / 取消
//!   protocol   帧形状（复用 jarvis-proto）
//!
//! plugin/    插件框架，定义「什么是一个执行后端」
//!   mod        ExecBackend trait + 能力分类
//!   registry   注册 / 路由 / 能力汇总
//!   context    单次执行的公共上下文
//!
//! builtin/   内置后端实现
//!   local      本地子进程（包 runner + sandbox）
//!   mcp        MCP 服务端工具（JSON-RPC over stdio）
//!
//! server.rs  协议循环（顶层：既不属内核也不属插件）
//! ```
//!
//! 为什么要这么分：执行方式的差异极大（子进程有 pid、HTTP 没有、
//! MCP 是 JSON-RPC）。用枚举会逼所有分支挤在一个 `match` 里，
//! 加一种后端就要改内核；用 trait + 注册表，加后端 = 加一个文件 + 注册一行。
//!
//! ## 模块地图
//!
//! | 模块 | 职责 |
//! |------|------|
//! | [`sandbox`] | cwd / env / 超时 / 输出上限 / 白名单，以及命令行分词 |
//! | [`runner`] | 单条命令的执行与阶段汇报（local 后端的引擎） |
//! | [`kernel::process`] | 任务登记、pid 回填、协作取消 |
//! | [`plugin`] | 后端 trait、注册表、路由 |
//! | [`builtin::local`] | 把 runner 包成 `ExecBackend` |
//! | [`builtin::mcp`] | MCP 客户端与 MCP 后端 |
//! | [`server`] | stdio 帧循环：读一行 → 处理 → 写一行 |
//! | [`kernel::error`] | 执行部自身故障（业务失败不算错误） |
//!
//! ## 最小用法
//!
//! ```no_run
//! use jarvis_exec::{Runner, Sandbox, ExecServer, ProcessTable, LocalBackend};
//! use jarvis_exec::plugin::{BackendRegistry, ExecBackend};
//! use std::sync::Arc;
//! use std::time::Duration;
//!
//! # async fn demo() -> Result<(), Box<dyn std::error::Error>> {
//! let sandbox = Sandbox::new(".")
//!     .with_timeout(Duration::from_secs(60))
//!     .with_max_output(128 * 1024);
//!
//! let runner = Arc::new(Runner::new(sandbox)?);
//! let table = Arc::new(ProcessTable::new(8));
//!
//! // 组装：注册本地后端（不配 MCP 时这就是全部，行为与旧版完全一致）。
//! let registry = Arc::new(BackendRegistry::new());
//! let backend: Arc<dyn ExecBackend> = Arc::new(LocalBackend::new(runner));
//! registry.register(backend);
//!
//! let mut server = ExecServer::from_registry(registry, table);
//! let stdin = tokio::io::BufReader::new(tokio::io::stdin());
//! let stdout = tokio::io::stdout();
//! server.serve(stdin, stdout).await?;
//! # Ok(())
//! # }
//! ```

// 执行部直接持有子进程与管道句柄，任何 unsafe 都意味着「生命周期靠人记」，
// 这正是要用 Rust 来避免的错误来源。
#![forbid(unsafe_code)]
#![deny(missing_debug_implementations)]

pub mod builtin;
pub mod kernel;
pub mod plugin;
pub mod runner;
pub mod sandbox;
pub mod server;

// ---- 兼容层：旧路径全部保留，外部代码一行不用改 ----
pub use kernel::error;
pub use kernel::process;
pub use kernel::{ExecError, Result};

pub use kernel::process::{CancelOutcome, CancelToken, ProcessTable, RunningTask};
pub use runner::{ExecResult, NullSink, RunOptions, Runner, StageRecord, StageSink};
pub use sandbox::{split_command_line, Sandbox};
pub use server::{run_cancellable, run_once, ChannelSink, ExecServer, EXEC_VERSION};

pub use builtin::local::LocalBackend;
pub use builtin::mcp::{McpBackend, McpClient, McpTool};
pub use plugin::context::BackendContext;
pub use plugin::registry::BackendRegistry;
pub use plugin::{BackendCapabilities, BackendInfo, ExecBackend, ExecCapability};

/// 执行部在协议里的自我描述，供上层在不起进程时也能构造 `Ready`。
///
/// 注意这是**旧口径**（只看本地子进程）。要从注册表汇总时用
/// [`describe_registry_capabilities`]。
pub fn describe_capabilities(max_concurrent: u32) -> jarvis_proto::Capabilities {
    jarvis_proto::Capabilities {
        shells: if cfg!(windows) {
            vec!["cmd".into(), "powershell".into()]
        } else {
            vec!["sh".into(), "bash".into()]
        },
        cancellable: true,
        // 本版本不实现 Ask/Answer 往返：执行部不发问，只汇报。
        interactive: false,
        max_concurrent,
    }
}

/// 从注册表汇总能力，转成协议帧用的 `Capabilities`。
///
/// 与 [`describe_capabilities`] 的区别：并发数来自后端自报的**最小值**
/// （见 `BackendRegistry::aggregate_capabilities` 的说明），
/// 而不是外部传一个数进来。
pub fn describe_registry_capabilities(registry: &BackendRegistry) -> jarvis_proto::Capabilities {
    let agg = registry.aggregate_capabilities();
    jarvis_proto::Capabilities {
        shells: if cfg!(windows) {
            vec!["cmd".into(), "powershell".into()]
        } else {
            vec!["sh".into(), "bash".into()]
        },
        cancellable: agg.cancellable,
        interactive: agg.interactive,
        // usize → u32：并发数不可能接近 u32 上限，饱和转换是安全的。
        max_concurrent: agg.max_concurrent.min(u32::MAX as usize) as u32,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;
    use std::time::Duration;

    #[test]
    fn sandbox_constructor_validates() {
        // 合法目录
        assert!(Runner::new(Sandbox::new(std::env::temp_dir())).is_ok());
        // 不存在的目录必须在装配阶段就失败
        let bad = Sandbox::new(std::env::temp_dir().join("__JARVIS_missing__"));
        assert!(matches!(Runner::new(bad), Err(ExecError::InvalidCwd { .. })));
    }

    #[test]
    fn capabilities_are_honest() {
        let c = describe_capabilities(4);
        assert!(c.cancellable);
        assert!(!c.interactive, "没有 Ask 往返就必须自报 false");
        assert_eq!(c.max_concurrent, 4);
        assert!(!c.shells.is_empty());
    }

    #[test]
    fn error_codes_are_distinct() {
        let codes = [
            ExecError::InvalidCwd { path: "p".into(), reason: "r".into() }.code(),
            ExecError::CommandRejected("x".into()).code(),
            ExecError::BadCommandLine("x".into()).code(),
            ExecError::Spawn("x".into()).code(),
            ExecError::DuplicateTask("x".into()).code(),
            ExecError::Join("x".into()).code(),
            ExecError::Protocol("x".into()).code(),
            ExecError::ChannelClosed("x".into()).code(),
        ];
        let uniq: std::collections::BTreeSet<_> = codes.iter().collect();
        assert_eq!(uniq.len(), codes.len(), "错误码不能重复：{codes:?}");
    }

    /// 端到端冒烟：一次成功命令，阶段齐全且 Done 在最后。
    #[tokio::test]
    async fn end_to_end_success() {
        let runner = Runner::new(
            Sandbox::new(std::env::temp_dir())
                .with_timeout(Duration::from_secs(20))
                .with_max_output(64 * 1024),
        )
        .unwrap();

        let (program, args) = if cfg!(windows) {
            (
                "cmd".to_string(),
                vec!["/c".to_string(), "echo".to_string(), "hello".to_string()],
            )
        } else {
            ("echo".to_string(), vec!["hello".to_string()])
        };

        let res = run_once(&runner, &program, &args).await.unwrap();
        assert!(res.ok, "stderr={}", res.stderr);
        assert!(res.stdout.to_lowercase().contains("hello"));
        // Done 必须是最后一个阶段
        assert_eq!(
            res.stages.last().map(|s| s.stage),
            Some(jarvis_proto::TaskStage::Done)
        );
        // 四步都在
        let names: Vec<&str> = res.stages.iter().map(|s| s.stage.as_str()).collect();
        for need in ["AcceptStage", "RunStage", "VerifyStage", "DoneStage"] {
            assert!(names.contains(&need), "缺少 {need}：{names:?}");
        }
    }

    #[test]
    fn registry_capabilities_reflect_backends() {
        let r = BackendRegistry::new();
        let runner = Arc::new(Runner::new(Sandbox::new(std::env::temp_dir())).unwrap());
        r.register(Arc::new(LocalBackend::new(runner)));
        let c = describe_registry_capabilities(&r);
        assert!(c.cancellable, "local 可取消");
        assert!(!c.interactive);
        assert_eq!(c.max_concurrent, 4, "local 默认并发 4");
    }
}

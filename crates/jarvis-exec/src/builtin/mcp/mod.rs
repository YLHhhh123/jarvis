//! MCP 执行后端：把一个 MCP 服务端声明的工具包成 [`ExecBackend`]。
//!
//! ## annotation 格式
//!
//! ```text
//! mcp:<server>.<tool> <JSON 参数>
//! ```
//!
//! 例：
//!
//! ```text
//! mcp:filesystem.read_file {"path": "/tmp/a.txt"}
//! mcp:github.create_issue {"repo": "x/y", "title": "修好了"}
//! mcp:filesystem.list_directory
//! ```
//!
//! 三条规则：
//! - 无参数时**整个 JSON 段可以省略**，等价于 `{}`（很多工具的 inputSchema
//!   允许空对象，强制写 `{}` 只是噪音）。
//! - JSON 必须是一个**对象**（`tools/call` 的 `arguments` 就是对象）。
//!   传数组/字符串会在解析阶段被拒 —— 那种错在服务端只会得到一句
//!   「invalid params」，很难反推是写法问题。
//! - 工具名里**不含点**（MCP 工具名通常是 `snake_case`），
//!   所以 `server.tool` 按**第一个点**切分是安全的。
//!
//! ## 为什么一个服务端一个后端实例
//!
//! `id()` 是 `mcp:<server>` 而不是 `mcp`：注册表用它做重复检测，
//! 也让日志能直接认出「这条是哪个服务端跑的」。多个服务端 = 多个实例，
//! 彼此独立启停 —— 一个起不来不影响其它的。

pub mod client;
pub mod framing;
pub mod protocol;

pub use client::{McpClient, Transport, DEFAULT_CALL_TIMEOUT};
pub use protocol::{
    CallToolResult, ContentBlock, ListToolsResult, McpTool, Notification, Request, Response,
    RpcError, PROTOCOL_VERSION,
};

use crate::kernel::error::{ExecError, Result};
use crate::kernel::process::CancelToken;
use crate::plugin::context::BackendContext;
use crate::plugin::{BackendCapabilities, ExecBackend, ExecCapability};
use crate::runner::{ExecResult, StageRecord, StageSink};
use async_trait::async_trait;
use jarvis_proto::{StageStatus, TaskRequest, TaskStage};
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::Mutex;

/// 起一个 MCP 服务端所需的全部信息。
///
/// 独立成结构体是为了「断线重连」：客户端作废后要能重新拉起同一个服务端，
/// 而 spawn 参数必须留在后端里，不能只活在一次握手调用里。
#[derive(Debug, Clone)]
pub struct McpServerConfig {
    pub name: String,
    pub command: String,
    pub args: Vec<String>,
    pub env: Vec<(String, String)>,
    /// 只允许调这些工具（空 = 全部）。
    pub allowed_tools: Vec<String>,
    /// 单次调用等待上限。
    pub call_timeout: Duration,
}

impl McpServerConfig {
    pub fn new(name: impl Into<String>, command: impl Into<String>) -> Self {
        Self {
            name: name.into(),
            command: command.into(),
            args: Vec::new(),
            env: Vec::new(),
            allowed_tools: Vec::new(),
            call_timeout: DEFAULT_CALL_TIMEOUT,
        }
    }

    pub fn with_args(mut self, args: Vec<String>) -> Self {
        self.args = args;
        self
    }

    pub fn with_env(mut self, env: Vec<(String, String)>) -> Self {
        self.env = env;
        self
    }

    pub fn with_allowed_tools(mut self, tools: Vec<String>) -> Self {
        self.allowed_tools = tools;
        self
    }

    pub fn with_call_timeout(mut self, d: Duration) -> Self {
        self.call_timeout = d;
        self
    }
}

/// MCP 后端。
pub struct McpBackend {
    server_name: String,
    /// spawn 参数。`None` = 由外部注入已建好的客户端，断线后不能自愈。
    config: Option<McpServerConfig>,
    /// 当前客户端。`None` 表示「作废，需要（重新）握手」。
    ///
    /// 为什么是 `tokio::sync::Mutex`：里面要跨 `.await` 持有
    /// （一次 `tools/call` 全程独占这条连接，因为 JSON-RPC 的
    /// request/response 是靠 id 顺序配对的，并发写同一管道会串味）。
    client: Arc<Mutex<Option<McpClient>>>,
    /// 握手时拿到的工具清单（只读快照，供 `list_tools` / 诊断用）。
    tools: Arc<std::sync::RwLock<Vec<McpTool>>>,
    allowed_tools: Vec<String>,
}

impl std::fmt::Debug for McpBackend {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("McpBackend")
            .field("server", &self.server_name)
            .field("tools", &self.tools.read().map(|g| g.len()).unwrap_or(0))
            .field("allowed_tools", &self.allowed_tools)
            .finish_non_exhaustive()
    }
}

impl McpBackend {
    /// 起服务端、握手、构造后端。
    ///
    /// 失败直接返回错误（由装配层决定「这个服务端起不来，其它照旧」）。
    pub async fn connect(config: McpServerConfig) -> Result<Self> {
        let client = McpClient::spawn_with_timeout(
            &config.name,
            &config.command,
            &config.args,
            &config.env,
            config.call_timeout,
        )
        .await
        .map_err(|e| {
            ExecError::Spawn(format!("MCP 服务端 `{}` 连接失败：{e}", config.name))
        })?;
        let tools = client.tools().to_vec();
        Ok(Self {
            server_name: config.name.clone(),
            allowed_tools: config.allowed_tools.clone(),
            config: Some(config),
            client: Arc::new(Mutex::new(Some(client))),
            tools: Arc::new(std::sync::RwLock::new(tools)),
        })
    }

    /// 用一个已握手的客户端构造（测试 / 外部管理连接时用）。
    pub fn from_client(server_name: impl Into<String>, client: McpClient) -> Self {
        let tools = client.tools().to_vec();
        Self {
            server_name: server_name.into(),
            config: None,
            client: Arc::new(Mutex::new(Some(client))),
            tools: Arc::new(std::sync::RwLock::new(tools)),
            allowed_tools: Vec::new(),
        }
    }

    pub fn with_allowed_tools(mut self, tools: Vec<String>) -> Self {
        self.allowed_tools = tools;
        self
    }

    pub fn server_name(&self) -> &str {
        &self.server_name
    }

    /// 握手时拿到的工具清单。
    pub fn tools(&self) -> Vec<McpTool> {
        match self.tools.read() {
            Ok(g) => g.clone(),
            Err(p) => p.into_inner().clone(),
        }
    }

    /// 工具是否被 `allowed_tools` 放行。
    ///
    /// 空列表 = 全部放行。这是刻意的：配置里不写 `allowed_tools` 的人
    /// 期望「全都能用」，而不是「一个都不能用」。
    pub fn is_tool_allowed(&self, tool: &str) -> bool {
        self.allowed_tools.is_empty() || self.allowed_tools.iter().any(|t| t == tool)
    }

    /// 解析本服务端的 annotation。
    ///
    /// 返回 `(tool, arguments)`。不是本服务端的格式 → `Ok(None)`；
    /// 是本服务端但格式坏了 → `Err`（要能区分「不归我管」与「归我管但写错了」）。
    pub fn parse_annotation(&self, annotation: &str) -> Result<Option<(String, serde_json::Value)>> {
        let a = annotation.trim();
        let Some(rest) = a.strip_prefix("mcp:") else {
            return Ok(None);
        };

        // 服务端名与工具名之间用第一个点分隔，之后到空白是工具名。
        let (head, args_text) = match rest.find(char::is_whitespace) {
            Some(i) => (&rest[..i], rest[i..].trim()),
            None => (rest, ""),
        };

        let Some((server, tool)) = head.split_once('.') else {
            // `mcp:foo` 没有点 → 不是本后端能解释的形状。
            // 但它以 mcp: 开头，说明决策部意图是 MCP，写错了。报错比静默放过好。
            return Err(ExecError::BadCommandLine(format!(
                "MCP 批注缺少 `<server>.<tool>`：`{a}`。\
                 正确格式：mcp:server.tool {{\"arg\": 1}}"
            )));
        };

        if server != self.server_name {
            return Ok(None);
        }
        if tool.is_empty() {
            return Err(ExecError::BadCommandLine(format!(
                "MCP 批注缺少工具名：`{a}`"
            )));
        }

        let arguments = if args_text.is_empty() {
            // 无参数 → 空对象。不做这一步的话，很多工具的 inputSchema
            // 会因为没有 arguments 字段而拒绝（它们要求对象存在）。
            serde_json::json!({})
        } else {
            let v: serde_json::Value = serde_json::from_str(args_text).map_err(|e| {
                ExecError::BadCommandLine(format!(
                    "MCP 批注的参数不是合法 JSON：{e}。原文：{args_text}"
                ))
            })?;
            if !v.is_object() {
                return Err(ExecError::BadCommandLine(format!(
                    "MCP 参数必须是 JSON 对象，实际是 {}：{args_text}",
                    json_kind(&v)
                )));
            }
            v
        };

        Ok(Some((tool.to_string(), arguments)))
    }

    /// 拿客户端（必要时重连）。调用方持有锁。
    async fn ensure_client(&self, guard: &mut Option<McpClient>) -> Result<()> {
        if guard.is_some() {
            return Ok(());
        }
        let Some(cfg) = &self.config else {
            return Err(ExecError::Protocol(
                "MCP 连接已作废且没有重连参数（后端由外部注入客户端），需重建后端".into(),
            ));
        };
        tracing::info!(server = %cfg.name, "重建 MCP 连接");
        let c = McpClient::spawn_with_timeout(
            &cfg.name,
            &cfg.command,
            &cfg.args,
            &cfg.env,
            cfg.call_timeout,
        )
        .await?;
        if let Ok(mut g) = self.tools.write() {
            *g = c.tools().to_vec();
        }
        *guard = Some(c);
        Ok(())
    }
}

fn json_kind(v: &serde_json::Value) -> &'static str {
    match v {
        serde_json::Value::Null => "null",
        serde_json::Value::Bool(_) => "bool",
        serde_json::Value::Number(_) => "number",
        serde_json::Value::String(_) => "string",
        serde_json::Value::Array(_) => "array",
        serde_json::Value::Object(_) => "object",
    }
}

#[async_trait]
impl ExecBackend for McpBackend {
    fn id(&self) -> &str {
        &self.server_name
    }

    fn capability(&self) -> ExecCapability {
        ExecCapability::McpTool
    }

    /// 认 `mcp:<本服务端名>.…`。
    ///
    /// 用 `"{name}."` 而不是裸 `"{name}"`：服务端 `fs` 与 `fs2` 并存时，
    /// 裸前缀会让两条都命中同一个后端，后者永远收不到自己的任务。
    fn can_handle(&self, task: &TaskRequest) -> bool {
        let a = task.annotation.trim();
        match a.strip_prefix("mcp:") {
            Some(rest) => {
                // 前置：必须以 `name.` 开头；`mcp:name` 单独出现（缺工具名）
                // 也算「归本后端管」，好让 preflight 给出准确错误。
                rest.starts_with(&format!("{}.", self.server_name))
                    || rest == self.server_name
                    || rest.starts_with(&format!("{} ", self.server_name))
            }
            None => false,
        }
    }

    fn capabilities(&self) -> BackendCapabilities {
        BackendCapabilities {
            cancellable: true,
            interactive: false,
            // MCP 是一次请求一次响应，服务端内部能不能并行我们不知道。
            // 报 1 是保守且诚实的：不承诺我们没验证过的并发。
            max_concurrent: 1,
            // 没有中间输出可流式转发（tools/call 只在结束时给整块结果）。
            supports_streaming: false,
        }
    }

    /// 接单前自查：annotation 能解析吗？工具被允许吗？
    ///
    /// 两者都要查 —— 越权工具如果等到执行阶段才拒，决策部已经收到
    /// `Ack(true)` 了，用户会看到「已接受」然后「失败了」。
    fn preflight(&self, task: &TaskRequest) -> Result<()> {
        let Some((tool, _args)) = self.parse_annotation(&task.annotation)? else {
            return Err(ExecError::BadCommandLine(format!(
                "任务不属于 MCP 服务端 `{}`：{}",
                self.server_name,
                task.annotation.trim()
            )));
        };
        if !self.is_tool_allowed(&tool) {
            return Err(ExecError::CommandRejected(format!(
                "MCP 工具 `{tool}` 不在允许列表内（允许：{}）",
                self.allowed_tools.join(", ")
            )));
        }
        Ok(())
    }

    async fn execute(
        &self,
        task: &TaskRequest,
        sink: Arc<dyn StageSink>,
        cancel: CancelToken,
    ) -> Result<ExecResult> {
        let ctx = BackendContext::new(self.id(), &task.task_id);
        self.execute_with_ctx(task, sink, cancel, &ctx).await
    }

    async fn execute_with_ctx(
        &self,
        task: &TaskRequest,
        sink: Arc<dyn StageSink>,
        cancel: CancelToken,
        ctx: &BackendContext,
    ) -> Result<ExecResult> {
        let started = std::time::Instant::now();
        // 包一层记录器：所有出口都能把阶段补回 `ExecResult.stages`，
        // 而后者「永不为空」是上层依赖的契约。
        let rec = Arc::new(RecordingSink::new(Arc::clone(&sink)));
        let out = self.run_inner(task, rec.as_ref(), cancel, ctx, started).await;
        let mut result = out?;
        result.stages = rec.take();
        Ok(result)
    }
}

impl McpBackend {
    /// 真正的执行体。`sink` 是记录器（阶段会被回填到结果里）。
    async fn run_inner(
        &self,
        task: &TaskRequest,
        sink: &RecordingSink,
        cancel: CancelToken,
        ctx: &BackendContext,
        started: std::time::Instant,
    ) -> Result<ExecResult> {
        // ---------- Accept ----------
        let accept_at = std::time::Instant::now();
        let parsed = match self.parse_annotation(&task.annotation) {
            Ok(Some(v)) => v,
            Ok(None) => {
                let detail = format!(
                    "任务不属于 MCP 服务端 `{}`：{}",
                    self.server_name,
                    task.annotation.trim()
                );
                return Ok(fail_with_stages(
                    sink,
                    &detail,
                    accept_at.elapsed().as_millis() as u64,
                ));
            }
            Err(e) => {
                return Ok(fail_with_stages(
                    sink,
                    &e.to_string(),
                    accept_at.elapsed().as_millis() as u64,
                ));
            }
        };
        let (tool, arguments) = parsed;

        if !self.is_tool_allowed(&tool) {
            let detail = format!(
                "MCP 工具 `{tool}` 不在允许列表内（允许：{}）",
                if self.allowed_tools.is_empty() {
                    "*".to_string()
                } else {
                    self.allowed_tools.join(", ")
                }
            );
            return Ok(fail_with_stages(
                sink,
                &detail,
                accept_at.elapsed().as_millis() as u64,
            ));
        }

        sink.on_stage(
            StageRecord::new(
                TaskStage::Accept,
                StageStatus::Ok,
                format!(
                    "MCP 调用校验通过：{} → {tool}（参数 {} 字节）",
                    self.server_name,
                    arguments.to_string().len()
                ),
            )
            .with_elapsed(accept_at.elapsed().as_millis() as u64),
        );

        // ---------- Run ----------
        let run_at = std::time::Instant::now();
        sink.on_stage(StageRecord::new(
            TaskStage::Run,
            StageStatus::Running,
            format!("调用 MCP 工具 {tool}"),
        ));

        // 超时预算：任务的剩余时间与后端自己的 call_timeout 取小。
        // 取小是双向的保护 —— 任务不该超时跑，后端也不该被一次调用永久占住。
        let budget = {
            let backend_limit = self
                .config
                .as_ref()
                .map(|c| c.call_timeout)
                .unwrap_or(DEFAULT_CALL_TIMEOUT);
            match ctx.remaining() {
                Some(rem) => rem.min(backend_limit),
                None => backend_limit,
            }
        };

        if budget.is_zero() {
            let detail = "任务已超时（无剩余预算），未发起 MCP 调用".to_string();
            sink.on_stage(
                StageRecord::new(TaskStage::Run, StageStatus::Stopped, detail.clone())
                    .with_elapsed(run_at.elapsed().as_millis() as u64),
            );
            return Ok(finish_failed(sink, &detail, started));
        }

        // ---------- 实际调用 ----------
        enum CallOutcome {
            Done(Result<CallToolResult>),
            Cancelled,
            TimedOut,
        }

        let mut guard = self.client.lock().await;
        if let Err(e) = self.ensure_client(&mut guard).await {
            drop(guard);
            let detail = format!("MCP 客户端不可用：{e}");
            sink.on_stage(
                StageRecord::new(TaskStage::Run, StageStatus::Failed, detail.clone())
                    .with_elapsed(run_at.elapsed().as_millis() as u64),
            );
            return Ok(finish_failed(sink, &detail, started));
        }

        let outcome = {
            // 借用范围刻意收紧：select 结束后 c 的借用必须结束，
            // 下面才能 take() 整个客户端。
            let c = guard.as_mut().expect("ensure_client 之后必然 Some");
            tokio::select! {
                r = tokio::time::timeout(budget, c.call_tool_typed(&tool, arguments.clone())) => {
                    match r {
                        Ok(v) => CallOutcome::Done(v),
                        Err(_) => CallOutcome::TimedOut,
                    }
                }
                _ = cancel.cancelled() => CallOutcome::Cancelled,
            }
        };

        match outcome {
            CallOutcome::Done(Ok(result)) => {
                sink.on_stage(
                    StageRecord::new(
                        TaskStage::Run,
                        if result.is_error {
                            StageStatus::Failed
                        } else {
                            StageStatus::Ok
                        },
                        format!(
                            "MCP 工具返回：{} 个内容块（非文本 {} 个）",
                            result.content.len(),
                            result.non_text_count()
                        ),
                    )
                    .with_elapsed(run_at.elapsed().as_millis() as u64),
                );

                let text = result.text();
                let elapsed_ms = started.elapsed().as_millis() as u64;

                // Verify：MCP 没有「退出码」，判定依据是工具自报的 isError。
                // 空结果不算失败（很多工具成功时无输出）。
                let verify_at = std::time::Instant::now();
                let detail = if result.is_error {
                    "工具自报失败（isError=true）".to_string()
                } else {
                    format!(
                        "工具执行完成；文本 {} 字节{}",
                        text.len(),
                        if result.non_text_count() > 0 {
                            "（含被忽略的非文本内容）"
                        } else {
                            ""
                        }
                    )
                };
                sink.on_stage(
                    StageRecord::new(
                        TaskStage::Verify,
                        if result.is_error {
                            StageStatus::Failed
                        } else {
                            StageStatus::Ok
                        },
                        detail,
                    )
                    .with_elapsed(verify_at.elapsed().as_millis() as u64),
                );

                // MCP 没有 exit code。给 Some(0) 会让上层误以为「有进程退出了」，
                // 所以保持 None，只靠 ok 表达成败。
                let ok = !result.is_error;
                sink.on_stage(
                    StageRecord::new(
                        TaskStage::Done,
                        if ok {
                            StageStatus::Ok
                        } else {
                            StageStatus::Failed
                        },
                        format!(
                            "{} · 4 个阶段 · {elapsed_ms}ms · MCP {}",
                            if ok { "成功" } else { "失败" },
                            self.server_name
                        ),
                    )
                    .with_elapsed(elapsed_ms),
                );

                Ok(ExecResult {
                    ok,
                    exit_code: None,
                    stdout: text,
                    stderr: if ok {
                        String::new()
                    } else {
                        "MCP 工具返回 isError=true".to_string()
                    },
                    stages: Vec::new(),
                    elapsed_ms,
                    truncated: false,
                })
            }
            CallOutcome::Done(Err(e)) => {
                let detail = format!("MCP 调用失败：{e}");
                sink.on_stage(
                    StageRecord::new(TaskStage::Run, StageStatus::Failed, detail.clone())
                        .with_elapsed(run_at.elapsed().as_millis() as u64),
                );
                Ok(finish_failed(sink, &detail, started))
            }
            CallOutcome::TimedOut => {
                // 超时后连接不可信：那条响应的 id 仍然未知，
                // 之后的任何响应都可能属于它。整个客户端作废，下次重连。
                let old = guard.take();
                drop(guard);
                if let Some(o) = old {
                    o.shutdown().await;
                }
                let detail = format!(
                    "MCP 调用超时（预算 {}ms），连接已作废并将在下次调用时重建",
                    budget.as_millis()
                );
                sink.on_stage(
                    StageRecord::new(TaskStage::Run, StageStatus::Stopped, detail.clone())
                        .with_elapsed(run_at.elapsed().as_millis() as u64),
                );
                Ok(finish_failed(sink, &detail, started))
            }
            CallOutcome::Cancelled => {
                let old = guard.take();
                drop(guard);
                if let Some(o) = old {
                    o.shutdown().await;
                }
                let detail = "收到取消请求，已断开 MCP 连接".to_string();
                sink.on_stage(
                    StageRecord::new(TaskStage::Run, StageStatus::Stopped, detail.clone())
                        .with_elapsed(run_at.elapsed().as_millis() as u64),
                );
                Ok(finish_failed(sink, &detail, started))
            }
        }
    }
}

/// 记录经过的阶段，同时转发给真正的 sink。
///
/// 为什么要它：MCP 路径不像 runner 那样在局部 `Vec` 里攒阶段
/// （它有多条提前返回的出口），而 `ExecResult.stages` 的契约是**永不为空**。
/// 包一层记录器，所有出口都能在返回前把阶段补回结果里，不必每个分支各记一遍。
struct RecordingSink {
    inner: Arc<dyn StageSink>,
    log: std::sync::Mutex<Vec<StageRecord>>,
}

impl std::fmt::Debug for RecordingSink {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("RecordingSink").finish_non_exhaustive()
    }
}

impl RecordingSink {
    fn new(inner: Arc<dyn StageSink>) -> Self {
        Self {
            inner,
            log: std::sync::Mutex::new(Vec::new()),
        }
    }

    fn take(&self) -> Vec<StageRecord> {
        match self.log.lock() {
            Ok(mut g) => std::mem::take(&mut *g),
            Err(p) => std::mem::take(&mut *p.into_inner()),
        }
    }
}

impl StageSink for RecordingSink {
    fn on_stage(&self, rec: StageRecord) {
        if let Ok(mut g) = self.log.lock() {
            g.push(rec.clone());
        }
        self.inner.on_stage(rec);
    }

    fn finish(&self, task_id: &str, result: ExecResult) {
        self.inner.finish(task_id, result);
    }
}

/// 生成一个「四步齐全」的失败结果并逐阶段回调。
fn fail_with_stages(sink: &dyn StageSink, detail: &str, accept_ms: u64) -> ExecResult {
    let stages = vec![
        StageRecord::new(
            TaskStage::Accept,
            StageStatus::Failed,
            detail.to_string(),
        )
        .with_elapsed(accept_ms),
        StageRecord::new(TaskStage::Run, StageStatus::Skipped, "前置校验未通过"),
        StageRecord::new(TaskStage::Verify, StageStatus::Skipped, "无可校验的调用"),
        StageRecord::new(TaskStage::Done, StageStatus::Failed, detail.to_string()),
    ];
    for rec in &stages {
        sink.on_stage(rec.clone());
    }
    ExecResult {
        ok: false,
        exit_code: None,
        stdout: String::new(),
        stderr: detail.to_string(),
        stages,
        elapsed_ms: accept_ms,
        truncated: false,
    }
}

/// Run 阶段已发出、后续需补 Verify + Done 的失败收尾。
fn finish_failed(sink: &dyn StageSink, detail: &str, started: std::time::Instant) -> ExecResult {
    let elapsed_ms = started.elapsed().as_millis() as u64;
    sink.on_stage(StageRecord::new(
        TaskStage::Verify,
        StageStatus::Skipped,
        "调用未完成，无结果可校验",
    ));
    sink.on_stage(
        StageRecord::new(TaskStage::Done, StageStatus::Failed, detail.to_string())
            .with_elapsed(elapsed_ms),
    );
    ExecResult {
        ok: false,
        exit_code: None,
        stdout: String::new(),
        stderr: detail.to_string(),
        stages: Vec::new(),
        elapsed_ms,
        truncated: false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::runner::NullSink;
    use jarvis_proto::StageStatus;
    use std::sync::Mutex as StdMutex;

    fn make_backend(server: &str) -> McpBackend {
        // 只测解析/路由时不需要真连接：用一个空的假客户端占位。
        McpBackend {
            server_name: server.to_string(),
            config: None,
            client: Arc::new(Mutex::new(None)),
            tools: Arc::new(std::sync::RwLock::new(Vec::new())),
            allowed_tools: Vec::new(),
        }
    }

    fn task(annotation: &str) -> TaskRequest {
        TaskRequest::new("obj", annotation)
    }

    #[test]
    fn id_is_server_name() {
        assert_eq!(make_backend("filesystem").id(), "filesystem");
    }

    #[test]
    fn capability_is_mcp_tool() {
        assert_eq!(
            make_backend("fs").capability(),
            ExecCapability::McpTool
        );
    }

    #[test]
    fn default_capabilities_are_conservative() {
        let c = make_backend("fs").capabilities();
        assert!(c.cancellable, "MCP 调用可以中途放弃（断开连接）");
        assert_eq!(c.max_concurrent, 1, "不承诺未验证过的并发");
        assert!(!c.supports_streaming);
    }

    #[test]
    fn can_handle_exact_prefix() {
        let b = make_backend("filesystem");
        assert!(b.can_handle(&task("mcp:filesystem.read_file {}")));
        assert!(b.can_handle(&task("  mcp:filesystem.list_directory")));
    }

    #[test]
    fn can_handle_rejects_other_server() {
        let b = make_backend("filesystem");
        assert!(!b.can_handle(&task("mcp:github.create_issue {}")));
        assert!(!b.can_handle(&task("echo hi")));
        assert!(!b.can_handle(&task("http:GET https://x")));
    }

    #[test]
    fn can_handle_does_not_confuse_prefix_siblings() {
        // fs 与 fs2 并存：fs 不能认领 fs2 的任务。
        let b = make_backend("fs");
        assert!(b.can_handle(&task("mcp:fs.read {}")));
        assert!(
            !b.can_handle(&task("mcp:fs2.read {}")),
            "前缀相同的另一个服务端不能被误认领"
        );
    }

    #[test]
    fn can_handle_bare_server_name() {
        // `mcp:fs` 缺工具名 → 仍归本后端管，好让 preflight 报准确错误。
        let b = make_backend("fs");
        assert!(b.can_handle(&task("mcp:fs")));
    }

    #[test]
    fn parse_basic() {
        let b = make_backend("filesystem");
        let (tool, args) = b
            .parse_annotation(r#"mcp:filesystem.read_file {"path": "/tmp/a.txt"}"#)
            .unwrap()
            .unwrap();
        assert_eq!(tool, "read_file");
        assert_eq!(args["path"], "/tmp/a.txt");
    }

    #[test]
    fn parse_without_args_defaults_to_empty_object() {
        let b = make_backend("filesystem");
        let (tool, args) = b
            .parse_annotation("mcp:filesystem.list_directory")
            .unwrap()
            .unwrap();
        assert_eq!(tool, "list_directory");
        assert_eq!(args, serde_json::json!({}));
        assert!(args.is_object());
    }

    #[test]
    fn parse_empty_object() {
        let b = make_backend("fs");
        let (tool, args) = b.parse_annotation("mcp:fs.ping {}").unwrap().unwrap();
        assert_eq!(tool, "ping");
        assert!(args.is_object());
    }

    #[test]
    fn parse_nested_and_unicode_args() {
        let b = make_backend("github");
        let (tool, args) = b
            .parse_annotation(r#"mcp:github.create_issue {"repo":"x/y","title":"修好了 bug","labels":["a","b"]}"#)
            .unwrap()
            .unwrap();
        assert_eq!(tool, "create_issue");
        assert_eq!(args["title"], "修好了 bug");
        assert_eq!(args["labels"].as_array().unwrap().len(), 2);
    }

    #[test]
    fn parse_other_server_returns_none() {
        let b = make_backend("filesystem");
        assert!(b
            .parse_annotation("mcp:github.create_issue {}")
            .unwrap()
            .is_none());
        assert!(b.parse_annotation("echo hi").unwrap().is_none());
    }

    #[test]
    fn parse_invalid_json_errors() {
        let b = make_backend("fs");
        let e = b
            .parse_annotation("mcp:fs.read {not json}")
            .unwrap_err();
        let s = e.to_string();
        assert!(s.contains("不是合法 JSON"), "{s}");
        assert!(s.contains("not json"), "错误里应带上原文：{s}");
    }

    #[test]
    fn parse_non_object_args_errors() {
        let b = make_backend("fs");
        let e = b.parse_annotation(r#"mcp:fs.read ["a"]"#).unwrap_err();
        assert!(e.to_string().contains("必须是 JSON 对象"), "{e}");
        assert!(e.to_string().contains("array"), "{e}");

        let e2 = b.parse_annotation(r#"mcp:fs.read "str""#).unwrap_err();
        assert!(e2.to_string().contains("string"), "{e2}");
    }

    #[test]
    fn parse_missing_dot_errors() {
        let b = make_backend("fs");
        let e = b.parse_annotation("mcp:read_file").unwrap_err();
        assert!(e.to_string().contains("<server>.<tool>"), "{e}");
    }

    #[test]
    fn parse_missing_tool_errors() {
        let b = make_backend("fs");
        let e = b.parse_annotation("mcp:fs.").unwrap_err();
        assert!(e.to_string().contains("缺少工具名"), "{e}");
    }

    #[test]
    fn allowed_tools_empty_means_all() {
        let b = make_backend("fs");
        assert!(b.is_tool_allowed("anything"));
        assert!(b.is_tool_allowed("read_file"));
    }

    #[test]
    fn allowed_tools_filters() {
        let b = make_backend("fs").with_allowed_tools(vec!["read_file".into()]);
        assert!(b.is_tool_allowed("read_file"));
        assert!(!b.is_tool_allowed("write_file"));
    }

    #[test]
    fn preflight_rejects_disallowed_tool() {
        let b = make_backend("fs").with_allowed_tools(vec!["read_file".into()]);
        let e = b
            .preflight(&task(r#"mcp:fs.write_file {"path":"/x"}"#))
            .unwrap_err();
        assert!(matches!(e, ExecError::CommandRejected(_)), "{e:?}");
        assert!(e.to_string().contains("write_file"), "{e}");
        assert!(b.preflight(&task(r#"mcp:fs.read_file {"path":"/x"}"#)).is_ok());
    }

    #[test]
    fn preflight_rejects_bad_json() {
        let b = make_backend("fs");
        assert!(b.preflight(&task("mcp:fs.read {bad}")).is_err());
    }

    #[test]
    fn preflight_rejects_other_server() {
        let b = make_backend("fs");
        assert!(b.preflight(&task("mcp:other.read {}")).is_err());
    }

    #[tokio::test]
    async fn execute_bad_annotation_yields_four_stages() {
        let b = make_backend("fs");
        let r = b
            .execute(&task("mcp:fs.read {bad}"), Arc::new(NullSink), CancelToken::new())
            .await
            .unwrap();
        assert!(!r.ok);
        assert_eq!(r.stages.len(), 4, "{:?}", r.stages);
        assert_eq!(r.stages[0].stage, TaskStage::Accept);
        assert_eq!(r.stages[0].status, StageStatus::Failed);
        assert_eq!(r.stages.last().unwrap().stage, TaskStage::Done);
    }

    #[tokio::test]
    async fn execute_disallowed_tool_fails_before_call() {
        let b = make_backend("fs").with_allowed_tools(vec!["read_file".into()]);
        let r = b
            .execute(
                &task(r#"mcp:fs.delete_everything {}"#),
                Arc::new(NullSink),
                CancelToken::new(),
            )
            .await
            .unwrap();
        assert!(!r.ok);
        assert!(r.stderr.contains("不在允许列表"), "{}", r.stderr);
        assert_eq!(r.stages.len(), 4);
    }

    #[tokio::test]
    async fn execute_without_client_fails_cleanly() {
        // 没有客户端也没有重连参数 → 明确报错，不挂死。
        let b = make_backend("fs");
        let started = std::time::Instant::now();
        let r = b
            .execute(
                &task("mcp:fs.ping"),
                Arc::new(NullSink),
                CancelToken::new(),
            )
            .await
            .unwrap();
        assert!(!r.ok);
        assert!(r.stderr.contains("不可用"), "{}", r.stderr);
        assert!(started.elapsed() < Duration::from_secs(2));
    }

    #[tokio::test]
    async fn stage_sink_sees_ordered_stages() {
        #[derive(Default)]
        struct Rec(StdMutex<Vec<TaskStage>>);
        impl StageSink for Rec {
            fn on_stage(&self, r: StageRecord) {
                self.0.lock().unwrap().push(r.stage);
            }
            fn finish(&self, _: &str, _: ExecResult) {}
        }
        let rec = Arc::new(Rec::default());
        let b = make_backend("fs");
        b.execute(&task("mcp:fs.ping"), rec.clone(), CancelToken::new())
            .await
            .unwrap();
        let got = rec.0.lock().unwrap().clone();
        // Run 阶段可能发两条（Running → 终态），所以不比较整个序列，
        // 而是断言：四步都在、首是 Accept、尾是 Done、相对顺序不乱。
        assert_eq!(got.first().copied(), Some(TaskStage::Accept), "{got:?}");
        assert_eq!(got.last().copied(), Some(TaskStage::Done), "{got:?}");
        for need in [
            TaskStage::Accept,
            TaskStage::Run,
            TaskStage::Verify,
            TaskStage::Done,
        ] {
            assert!(got.contains(&need), "缺少 {need:?}：{got:?}");
        }
        let pos = |s: TaskStage| got.iter().position(|x| *x == s).unwrap();
        assert!(pos(TaskStage::Accept) < pos(TaskStage::Run));
        assert!(pos(TaskStage::Run) < pos(TaskStage::Verify));
        assert!(pos(TaskStage::Verify) < pos(TaskStage::Done));
    }

    #[test]
    fn json_kind_names() {
        assert_eq!(json_kind(&serde_json::json!(null)), "null");
        assert_eq!(json_kind(&serde_json::json!(true)), "bool");
        assert_eq!(json_kind(&serde_json::json!(1)), "number");
        assert_eq!(json_kind(&serde_json::json!("s")), "string");
        assert_eq!(json_kind(&serde_json::json!([])), "array");
        assert_eq!(json_kind(&serde_json::json!({})), "object");
    }
}

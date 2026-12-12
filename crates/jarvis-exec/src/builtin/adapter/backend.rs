//! 适配器动作后端：执行部里「把动作发给平台适配器」的那条分支。
//!
//! # 为什么它是 `ExecBackend` 而不是别的形状
//!
//! `jarvis-exec` 的本职是「干活」，它已有 `local`（跑命令）与 `mcp`（调
//! 服务）两个分支，两者都是 `ExecBackend`。适配器动作是同一类东西：
//! 「把一个动作发给某个外部进程，拿回结果」。既然形状一样，就不要再造
//! 第四种调度路径 —— 加一个后端 = 加一个文件 + 注册一行，内核一行不改。
//!
//! # 两条入口，一个执行体
//!
//! ```text
//! ① 协议帧：Frame::PlatformCall ──┐
//!                                 ├──> AdapterBackend::call_action()
//! ② 任务帧：TaskRequest           ──┘      （统一的选路 + 阶段汇报）
//!      annotation = "adapter:message.send_text {...}"
//! ```
//!
//! ① 是**端到端那条链**：宿主发 `PlatformCall`，执行部的 `server.rs` 直接
//! 把它交给这里的 `call_action`，结果是 `PlatformResult` 帧。
//!
//! ② 是给决策部的工具路径留的入口：模型选中一个「发消息」工具时，决策部
//! 会把任务下发成 `TaskRequest`。它的 `annotation` 以 `adapter:` 开头，
//! 于是 `can_handle` 认领它，走与 ① 完全相同的选路与执行。
//!
//! **两条入口共用同一段实现**，否则「模型发的消息」与「插件发的消息」
//! 会在某天悄悄分叉成两种行为。
//!
//! # 为什么阶段汇报在这里是必要的
//!
//! 一条动作的失败原因可能是「没有适配器」「适配器超时」「平台拒绝」。
//! 如果不报阶段，用户只看到「失败」——而这三种的处理方式完全不同
//! （改配置 / 重试 / 改内容）。四阶段是执行部对所有后端的统一语言。

use std::sync::Arc;

use async_trait::async_trait;
use jarvis_proto::{PlatformCallRequest, PlatformResultFrame, TaskRequest, TaskStage};

use super::client::{AdapterClient, DEFAULT_ACTION_TIMEOUT};
use super::registry::{AdapterEndpoint, AdapterRouteTable};
use crate::kernel::error::Result;
use crate::kernel::process::CancelToken;
use crate::plugin::context::BackendContext;
use crate::plugin::{BackendCapabilities, ExecBackend, ExecCapability};
use crate::runner::{ExecResult, StageRecord, StageSink};

/// `annotation` 的前缀。决策部的工具路径用它认领任务。
pub const ADAPTER_PREFIX: &str = "adapter:";

/// 适配器后端。
pub struct AdapterBackend {
    table: Arc<AdapterRouteTable>,
    client: AdapterClient,
}

impl std::fmt::Debug for AdapterBackend {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("AdapterBackend")
            .field("table", &self.table)
            .field("timeout_ms", &self.client.timeout.as_millis())
            .finish()
    }
}

impl AdapterBackend {
    pub fn new(table: Arc<AdapterRouteTable>) -> Self {
        Self {
            table,
            client: AdapterClient::new(),
        }
    }

    /// 覆盖动作超时。
    pub fn with_timeout(mut self, t: std::time::Duration) -> Self {
        self.client = self.client.clone().with_timeout(t);
        self
    }

    /// 换掉客户端（测试注入发送器用）。
    pub fn with_client(mut self, client: AdapterClient) -> Self {
        self.client = client;
        self
    }

    pub fn table(&self) -> &Arc<AdapterRouteTable> {
        &self.table
    }

    /// 一份可独立持有的表句柄。
    ///
    /// # 为什么需要它
    ///
    /// 协议层拿到的是 `&AdapterBackend`（借自注册表里的 `Arc<dyn ExecBackend>`）。
    /// 返回 `Arc` 之后调用方先 clone 出来，借用立刻结束，后续读写与
    /// `self.reply(...)` 都不冲突。
    pub fn table_handle(&self) -> Arc<AdapterRouteTable> {
        Arc::clone(&self.table)
    }

    /// **端到端那条链的执行体。**
    ///
    /// 选路 → 调适配器 → 组装 `PlatformResultFrame`。阶段也照报（用
    /// `request_id` 当任务 id），于是 `/v1/exec` 的追踪里同样看得到它。
    ///
    /// # 为什么失败不返回 `Err`
    ///
    /// `PlatformResult.ok=false` 是**业务结果**：动作没成，但协议没问题。
    /// 返回 `Err` 会让协议层把它当成执行部故障（回 `ProtoError`），而
    /// 宿主的等待表是按 `request_id` 收 `PlatformResult` 的 —— 它会等到
    /// 超时，然后报一个跟真实原因无关的错。
    pub async fn call_action(&self, call: &PlatformCallRequest) -> PlatformResultFrame {
        let action = call.action.trim();
        if action.is_empty() {
            return PlatformResultFrame {
                request_id: call.request_id.clone(),
                ok: false,
                result: serde_json::Value::Null,
                error: "动作名为空（`action` 必须是 platform_api.CATALOG 里的键）".into(),
            };
        }

        match self.table.route(action, &call.session_id) {
            Ok(endpoint) => {
                let started = std::time::Instant::now();
                let outcome = self.client.call(&endpoint, action, &call.params).await;
                tracing::debug!(
                    action,
                    adapter = %endpoint.id,
                    ok = outcome.ok,
                    elapsed_ms = started.elapsed().as_millis() as u64,
                    "平台动作完成"
                );
                PlatformResultFrame {
                    request_id: call.request_id.clone(),
                    ok: outcome.ok,
                    result: outcome.result,
                    error: outcome.error,
                }
            }
            Err(e) => {
                // 选路失败是**可预期的业务失败**，日志用 warn 而不是 error：
                // 它最常见的成因是「这个平台的适配器还没实现这个动作」。
                tracing::warn!(action, session = %call.session_id, reason = %e, "平台动作选路失败");
                PlatformResultFrame {
                    request_id: call.request_id.clone(),
                    ok: false,
                    result: serde_json::Value::Null,
                    error: e.to_string(),
                }
            }
        }
    }

    /// 解析 `adapter:<action> {json}` 形式的 annotation。
    ///
    /// 格式与 `mcp:` 那一套保持一致（同样的心智模型，用户不用记两套）：
    ///
    /// ```text
    /// adapter:message.send_text {"chat_id":"123","text":"你好","session_id":"qq:group:123"}
    /// ```
    ///
    /// `session_id` 从参数里取（它决定选路），取不到就用空串 —— 那时
    /// 选路会报「没有平台前缀」，错误信息会直接告诉调用方缺什么。
    pub fn parse_annotation(annotation: &str) -> Option<ParsedAction> {
        let rest = annotation.trim().strip_prefix(ADAPTER_PREFIX)?;
        let rest = rest.trim();
        if rest.is_empty() {
            return None;
        }
        // action 与 JSON 之间用空白分隔；action 本身不含空格。
        let (action, tail) = match rest.find(char::is_whitespace) {
            Some(i) => (&rest[..i], rest[i..].trim()),
            None => (rest, ""),
        };
        if action.is_empty() {
            return None;
        }
        let params: serde_json::Value = if tail.is_empty() {
            serde_json::json!({})
        } else {
            serde_json::from_str(tail).ok()?
        };
        let session_id = params
            .get("session_id")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        // session_id 是自己的参数，不该继续传给适配器（适配器不需要知道
        // 它从哪个会话来的 —— 它收到的 `chat_id` 已经足够）。
        let mut clean = params.clone();
        if let Some(obj) = clean.as_object_mut() {
            obj.remove("session_id");
        }
        Some(ParsedAction {
            action: action.to_string(),
            session_id,
            params: clean,
        })
    }
}

/// 解析出来的动作（从 `TaskRequest.annotation`）。
#[derive(Debug, Clone, PartialEq)]
pub struct ParsedAction {
    pub action: String,
    pub session_id: String,
    pub params: serde_json::Value,
}

#[async_trait]
impl ExecBackend for AdapterBackend {
    fn id(&self) -> &str {
        "adapter"
    }

    fn capability(&self) -> ExecCapability {
        // 复用 `RemoteNode`：适配器是一个**远端节点**（另一个进程 / 另一台
        // 机器），与 local（本机子进程）/ mcp（本机 stdio 服务）在形态上
        // 不同。新加一个枚举值会让所有已有 match 都要加分支，而这个分类
        // 只用于展示与粗筛，`RemoteNode` 的语义正好对上。
        ExecCapability::RemoteNode
    }

    /// 只认 `adapter:` 前缀。
    ///
    /// **必须**这么窄：local 后端认「所有不带 mcp:/http: 前缀的」，如果
    /// 这里也宽，两条路由会重叠，谁先注册谁赢 —— 那是一个不可见的优先级
    /// 规则，改一次注册顺序就换一种行为。
    fn can_handle(&self, task: &TaskRequest) -> bool {
        task.annotation.trim().starts_with(ADAPTER_PREFIX)
    }

    fn capabilities(&self) -> BackendCapabilities {
        BackendCapabilities {
            // 动作可以被取消：取消 = 不再等它的结果（已经不发的请求收不回来，
            // 但至少调用方不会继续挂着）。
            cancellable: true,
            interactive: false,
            // 适配器都是异步 HTTP，能并发。给 8 是保守值：一条动作通常几十
            // 毫秒，8 并发已经能吃掉正常群聊的峰值。
            max_concurrent: 8,
            supports_streaming: false,
        }
    }

    fn preflight(&self, task: &TaskRequest) -> Result<()> {        // 解析失败必须在**接单之前**说出来：否则协议层会回 Ack(true)，
        // 然后决策部等一个永远不会来的 Done。
        let parsed = Self::parse_annotation(&task.annotation);
        match parsed {
            Some(p) => {
                // 提前选一次路：找不到适配器也是「这条我跑不了」。
                // 注意这里**不缓存**结果（TaskRequest 是不可变引用），
                // execute 里会再选一次 —— 但两次选路之间状态可能变（适配器
                // 上线/下线），所以以 execute 那次为准是正确行为。
                self.table
                    .route(&p.action, &p.session_id)
                    .map(|_endpoint| ())
                    .map_err(|e| crate::kernel::error::ExecError::CommandRejected(e.to_string()))
            }
            None => Err(crate::kernel::error::ExecError::CommandRejected(format!(
                "annotation 不是合法的适配器动作：期望 `{ADAPTER_PREFIX}<action> {{json}}`，\
                 实际：{}",
                task.annotation.trim().chars().take(80).collect::<String>()
            ))),
        }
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

    /// 协议层用它拿到「直接调 `call_action`」的入口（`Frame::PlatformCall`）。
    fn as_adapter(&self) -> Option<&AdapterBackend> {
        Some(self)
    }

    async fn execute_with_ctx(
        &self,
        task: &TaskRequest,
        sink: Arc<dyn StageSink>,
        cancel: CancelToken,
        ctx: &BackendContext,
    ) -> Result<ExecResult> {
        let started = std::time::Instant::now();

        // ---- Accept ----
        let parsed = match Self::parse_annotation(&task.annotation) {
            Some(p) => p,
            None => {
                return Ok(fail_all(
                    sink,
                    "annotation 不是合法的适配器动作",
                    started,
                ))
            }
        };
        sink.on_stage(StageRecord::new(
            TaskStage::Accept,
            jarvis_proto::StageStatus::Ok,
            format!("动作 {} 会话 {}", parsed.action, parsed.session_id),
        ));

        if cancel.is_cancelled() {
            sink.on_stage(StageRecord::new(
                TaskStage::Run,
                jarvis_proto::StageStatus::Skipped,
                "已取消",
            ));
            sink.on_stage(StageRecord::new(
                TaskStage::Verify,
                jarvis_proto::StageStatus::Skipped,
                "无可校验",
            ));
            sink.on_stage(StageRecord::new(
                TaskStage::Done,
                jarvis_proto::StageStatus::Failed,
                "已取消",
            ));
            return Ok(cancelled_result(started));
        }

        // ---- Run ----
        let endpoint = match self.table.route(&parsed.action, &parsed.session_id) {
            Ok(e) => e,
            Err(e) => return Ok(fail_after_accept(sink, &e.to_string(), started)),
        };
        sink.on_stage(StageRecord::new(
            TaskStage::Run,
            jarvis_proto::StageStatus::Ok,
            format!("-> 适配器 {}", endpoint.id),
        ));

        // 预算：任务声明、后端上下文、客户端缺省三者取小（与 local 同一条口径）。
        let budget = ctx
            .remaining_or(DEFAULT_ACTION_TIMEOUT)
            .min(DEFAULT_ACTION_TIMEOUT);
        let outcome = tokio::select! {
            biased;
            _ = cancel.cancelled() => {
                sink.on_stage(StageRecord::new(
                    TaskStage::Run,
                    jarvis_proto::StageStatus::Failed,
                    "执行中被取消",
                ));
                sink.on_stage(StageRecord::new(TaskStage::Verify,
                    jarvis_proto::StageStatus::Skipped, "已取消"));
                sink.on_stage(StageRecord::new(TaskStage::Done,
                    jarvis_proto::StageStatus::Failed, "已取消"));
                return Ok(cancelled_result(started));
            }
            r = self.client.call_with_budget(&endpoint, &parsed.action, &parsed.params, budget) => r,
        };

        // ---- Verify ----
        if outcome.ok {
            sink.on_stage(StageRecord::new(
                TaskStage::Verify,
                jarvis_proto::StageStatus::Ok,
                "适配器确认已执行",
            ));
            sink.on_stage(StageRecord::new(
                TaskStage::Done,
                jarvis_proto::StageStatus::Ok,
                format!("动作 {} 完成", parsed.action),
            ));
            return Ok(exec_ok(
                &parsed.action,
                &outcome.result,
                started.elapsed(),
            ));
        }

        sink.on_stage(StageRecord::new(
            TaskStage::Verify,
            jarvis_proto::StageStatus::Failed,
            truncate(&outcome.error, 200),
        ));
        sink.on_stage(StageRecord::new(
            TaskStage::Done,
            jarvis_proto::StageStatus::Failed,
            format!("动作 {} 失败", parsed.action),
        ));
        let mut res = ExecResult::failure(format!("动作 {} 失败：{}", parsed.action, outcome.error));
        res.elapsed_ms = started.elapsed().as_millis() as u64;
        Ok(res)
    }
}

fn truncate(s: &str, n: usize) -> String {
    if s.chars().count() <= n {
        return s.to_string();
    }
    s.chars().take(n).collect::<String>() + "…"
}

impl AdapterClient {
    /// 带预算的调用。预算 <= 0 时用默认值（否则 `timeout(0)` 会立刻超时，
    /// 那是「配置忘了填」被误读成「平台拒绝」）。
    async fn call_with_budget(
        &self,
        endpoint: &AdapterEndpoint,
        action: &str,
        params: &serde_json::Value,
        budget: std::time::Duration,
    ) -> super::client::ActionOutcome {
        let effective = if budget.is_zero() {
            self.timeout
        } else {
            budget.min(self.timeout)
        };
        self.clone()
            .with_timeout_keep_sender(effective)
            .call(endpoint, action, params)
            .await
    }
}

/// 在 Accept 之后失败：补齐四阶段（Run/Verify 都标 Skipped）。
fn fail_after_accept(sink: Arc<dyn StageSink>, reason: &str, started: std::time::Instant) -> ExecResult {
    sink.on_stage(StageRecord::new(
        TaskStage::Run,
        jarvis_proto::StageStatus::Skipped,
        "选路失败，未发出请求",
    ));
    sink.on_stage(StageRecord::new(
        TaskStage::Verify,
        jarvis_proto::StageStatus::Failed,
        truncate(reason, 200),
    ));
    sink.on_stage(StageRecord::new(
        TaskStage::Done,
        jarvis_proto::StageStatus::Failed,
        truncate(reason, 200),
    ));
    let mut res = ExecResult::failure(reason.to_string());
    res.elapsed_ms = started.elapsed().as_millis() as u64;
    res
}

/// Accept 就失败：同样补齐四阶段。
fn fail_all(sink: Arc<dyn StageSink>, reason: &str, started: std::time::Instant) -> ExecResult {
    sink.on_stage(StageRecord::new(
        TaskStage::Accept,
        jarvis_proto::StageStatus::Failed,
        truncate(reason, 200),
    ));
    sink.on_stage(StageRecord::new(
        TaskStage::Run,
        jarvis_proto::StageStatus::Skipped,
        "未通过接单前校验",
    ));
    sink.on_stage(StageRecord::new(
        TaskStage::Verify,
        jarvis_proto::StageStatus::Skipped,
        "无请求可校验",
    ));
    sink.on_stage(StageRecord::new(
        TaskStage::Done,
        jarvis_proto::StageStatus::Failed,
        truncate(reason, 200),
    ));
    let mut res = ExecResult::failure(reason.to_string());
    res.elapsed_ms = started.elapsed().as_millis() as u64;
    res
}

fn cancelled_result(started: std::time::Instant) -> ExecResult {
    let mut res = ExecResult::failure("已取消");
    res.elapsed_ms = started.elapsed().as_millis() as u64;
    res
}

/// 构造一个成功结果。
///
/// # 为什么不用 `ExecResult::success`
///
/// `runner::ExecResult` 刻意只有 `failure` 一个构造器：对 local 后端来说，
/// 「成功」的唯一判据是子进程退出码为 0，由 runner 在跑完之后填。适配器
/// 动作没有退出码 —— 成功就是「适配器回 ok:true」，所以由本后端自己造。
///
/// `exit_code: None` 是诚实的：这类执行确实没有退出码，填 0 会让上层
/// 以为「有个进程正常退出了」。
fn exec_ok(action: &str, result: &serde_json::Value, elapsed: std::time::Duration) -> ExecResult {
    ExecResult {
        ok: true,
        exit_code: None,
        stdout: if result.is_null() {
            String::new()
        } else {
            result.to_string()
        },
        stderr: String::new(),
        stages: vec![
            StageRecord::new(
                TaskStage::Accept,
                jarvis_proto::StageStatus::Ok,
                format!("动作 {action}"),
            ),
            StageRecord::new(TaskStage::Run, jarvis_proto::StageStatus::Ok, "已发给适配器"),
            StageRecord::new(
                TaskStage::Verify,
                jarvis_proto::StageStatus::Ok,
                "适配器确认已执行",
            ),
            StageRecord::new(
                TaskStage::Done,
                jarvis_proto::StageStatus::Ok,
                format!("动作 {action} 完成"),
            ),
        ],
        elapsed_ms: elapsed.as_millis() as u64,
        truncated: false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::builtin::adapter::client::{ActionSender, ClientError, RawResponse};
    use crate::runner::NullSink;
    use std::sync::Mutex;
    use std::time::Duration;

    /// 记录调用的发送器。
    #[derive(Debug)]
    struct Recorder {
        seen: Mutex<Vec<(String, serde_json::Value)>>,
        ok: bool,
        error: String,
        result: serde_json::Value,
    }

    impl Recorder {
        fn ok() -> Self {
            Self {
                seen: Mutex::new(Vec::new()),
                ok: true,
                error: String::new(),
                result: serde_json::json!({"message_id": 1}),
            }
        }
        fn fail(msg: &str) -> Self {
            Self {
                seen: Mutex::new(Vec::new()),
                ok: false,
                error: msg.into(),
                result: serde_json::Value::Null,
            }
        }
    }

    #[async_trait]
    impl ActionSender for Recorder {
        async fn post(
            &self,
            url: &str,
            payload: &serde_json::Value,
            _t: Duration,
        ) -> std::result::Result<RawResponse, ClientError> {
            self.seen
                .lock()
                .unwrap()
                .push((url.to_string(), payload.clone()));
            let body = if self.ok {
                serde_json::json!({"ok": true, "result": self.result}).to_string()
            } else {
                serde_json::json!({"ok": false, "error": self.error}).to_string()
            };
            Ok(RawResponse { status: 200, body })
        }
    }

    /// 记录阶段的 sink。
    #[derive(Debug, Default)]
    struct StageLog {
        seen: Mutex<Vec<TaskStage>>,
    }

    impl StageSink for StageLog {
        fn on_stage(&self, rec: StageRecord) {
            self.seen.lock().unwrap().push(rec.stage);
        }
        fn finish(&self, _task_id: &str, _result: ExecResult) {}
    }

    fn table_with(platform: &str, id: &str, actions: &[&str]) -> Arc<AdapterRouteTable> {
        let t = Arc::new(AdapterRouteTable::new());
        t.register(
            AdapterEndpoint::new(id, platform, "http://127.0.0.1:9").with_actions(actions.iter().copied()),
        );
        t
    }

    fn backend(table: Arc<AdapterRouteTable>, sender: Arc<dyn ActionSender>) -> AdapterBackend {
        AdapterBackend::new(table).with_client(AdapterClient::new().with_sender(sender))
    }

    #[test]
    fn id_and_capability() {
        let b = AdapterBackend::new(Arc::new(AdapterRouteTable::new()));
        assert_eq!(b.id(), "adapter");
        assert_eq!(b.capability(), ExecCapability::RemoteNode);
    }

    #[test]
    fn can_handle_only_adapter_prefix() {
        let b = AdapterBackend::new(Arc::new(AdapterRouteTable::new()));
        assert!(b.can_handle(&TaskRequest::new("x", "adapter:message.send_text {}")));
        assert!(!b.can_handle(&TaskRequest::new("x", "echo hi")));
        assert!(!b.can_handle(&TaskRequest::new("x", "mcp:fs.read {}")));
    }

    #[test]
    fn parse_annotation_extracts_action_and_params() {
        let p = AdapterBackend::parse_annotation(
            r#"adapter:message.send_text {"chat_id":"123","text":"hi","session_id":"qq:group:1"}"#,
        )
        .expect("应当解析成功");
        assert_eq!(p.action, "message.send_text");
        assert_eq!(p.session_id, "qq:group:1");
        assert_eq!(p.params["text"], "hi");
        assert!(
            p.params.get("session_id").is_none(),
            "session_id 是自己的参数，不该传给适配器"
        );
    }

    #[test]
    fn parse_annotation_without_params() {
        let p = AdapterBackend::parse_annotation("adapter:session.context").unwrap();
        assert_eq!(p.action, "session.context");
        assert_eq!(p.session_id, "");
        assert_eq!(p.params, serde_json::json!({}));
    }

    #[test]
    fn parse_annotation_rejects_bad_json() {
        assert!(AdapterBackend::parse_annotation("adapter:x {not json}").is_none());
        assert!(AdapterBackend::parse_annotation("adapter:").is_none());
        assert!(AdapterBackend::parse_annotation("not-adapter x").is_none());
    }

    #[test]
    fn preflight_rejects_unknown_action() {
        let t = table_with("qq", "qq-main", &["message.send_text"]);
        let b = AdapterBackend::new(t);
        let err = b
            .preflight(&TaskRequest::new(
                "x",
                r#"adapter:qq.send_like {"user_id":1,"session_id":"qq:group:1"}"#,
            ))
            .unwrap_err();
        assert!(err.to_string().contains("qq.send_like"), "{err}");
    }

    #[test]
    fn preflight_accepts_known_action() {
        let t = table_with("qq", "qq-main", &["message.send_text"]);
        let b = AdapterBackend::new(t);
        b.preflight(&TaskRequest::new(
            "x",
            r#"adapter:message.send_text {"text":"hi","session_id":"qq:group:1"}"#,
        ))
        .expect("应当接单");
    }

    /// 端到端（任务入口）：解析 → 选路 → 调适配器 → 四阶段。
    #[tokio::test]
    async fn execute_calls_adapter_and_reports_four_stages() {
        let t = table_with("qq", "qq-main", &["message.send_text"]);
        let rec = Arc::new(Recorder::ok());
        let b = backend(t, rec.clone());
        let log = Arc::new(StageLog::default());

        let task = TaskRequest::new(
            "x",
            r#"adapter:message.send_text {"chat_id":"1","text":"你好","session_id":"qq:group:1"}"#,
        );
        let res = b
            .execute(&task, log.clone(), CancelToken::new())
            .await
            .expect("执行本身不该 Err");
        assert!(res.ok, "{}", res.stderr);
        assert_eq!(res.stdout, r#"{"message_id":1}"#);

        let stages = log.seen.lock().unwrap().clone();
        assert_eq!(
            stages,
            vec![
                TaskStage::Accept,
                TaskStage::Run,
                TaskStage::Verify,
                TaskStage::Done
            ],
            "四阶段必须齐全且有序"
        );

        let seen = rec.seen.lock().unwrap();
        assert_eq!(seen.len(), 1);
        assert_eq!(seen[0].1["action"], "message.send_text");
        assert_eq!(seen[0].1["params"]["text"], "你好");
        assert!(
            seen[0].1["params"].get("session_id").is_none(),
            "session_id 不该被转发给适配器"
        );
    }

    /// 端到端（帧入口）：`call_action` 是宿主那条链的执行体。
    #[tokio::test]
    async fn call_action_returns_platform_result() {
        let t = table_with("qq", "qq-main", &["message.send_text"]);
        let rec = Arc::new(Recorder::ok());
        let b = backend(t, rec);

        let out = b
            .call_action(&PlatformCallRequest {
                request_id: "p-1".into(),
                action: "message.send_text".into(),
                session_id: "qq:group:1".into(),
                params: serde_json::json!({"chat_id": "1", "text": "hi"}),
            })
            .await;

        assert!(out.ok, "{}", out.error);
        assert_eq!(out.request_id, "p-1");
        assert_eq!(out.result["message_id"], 1);
    }

    /// 选路失败时 `call_action` 给可读原因，而不是空错误。
    #[tokio::test]
    async fn call_action_reports_route_failure_clearly() {
        let t = Arc::new(AdapterRouteTable::new());
        let b = backend(t, Arc::new(Recorder::ok()));

        let out = b
            .call_action(&PlatformCallRequest {
                request_id: "p-2".into(),
                action: "message.send_text".into(),
                session_id: "qq:group:1".into(),
                params: serde_json::json!({}),
            })
            .await;

        assert!(!out.ok);
        assert!(out.error.contains("message.send_text"), "{}", out.error);
        assert!(out.error.contains("qq"), "{}", out.error);
    }

    #[tokio::test]
    async fn call_action_rejects_empty_action() {
        let b = backend(Arc::new(AdapterRouteTable::new()), Arc::new(Recorder::ok()));
        let out = b
            .call_action(&PlatformCallRequest {
                request_id: "p".into(),
                action: "  ".into(),
                session_id: "qq:group:1".into(),
                params: serde_json::json!({}),
            })
            .await;
        assert!(!out.ok);
        assert!(out.error.contains("动作名为空"), "{}", out.error);
    }

    /// 适配器报业务失败 → 任务失败，但**执行部不报错**。
    #[tokio::test]
    async fn adapter_business_failure_is_task_failure_not_exec_error() {
        let t = table_with("qq", "qq-main", &["message.send_text"]);
        let b = backend(t, Arc::new(Recorder::fail("群号不存在")));
        let log = Arc::new(StageLog::default());
        let task = TaskRequest::new(
            "x",
            r#"adapter:message.send_text {"text":"hi","session_id":"qq:group:1"}"#,
        );
        let res = b
            .execute(&task, log.clone(), CancelToken::new())
            .await
            .expect("业务失败不是 ExecError");
        assert!(!res.ok);
        assert!(res.stderr.contains("群号不存在"), "{}", res.stderr);
        let stages = log.seen.lock().unwrap().clone();
        assert_eq!(stages.len(), 4, "失败也要四阶段：{stages:?}");
    }

    /// 取消：Run 之后立刻返回，阶段齐全。
    #[tokio::test]
    async fn cancel_short_circuits() {
        let t = table_with("qq", "qq-main", &["message.send_text"]);
        // 一个永不返回的发送器
        #[derive(Debug)]
        struct Hang;
        #[async_trait]
        impl ActionSender for Hang {
            async fn post(
                &self,
                _u: &str,
                _p: &serde_json::Value,
                _t: Duration,
            ) -> std::result::Result<RawResponse, ClientError> {
                tokio::time::sleep(Duration::from_secs(60)).await;
                unreachable!()
            }
        }
        let b = backend(t, Arc::new(Hang));
        let log = Arc::new(StageLog::default());
        let cancel = CancelToken::new();
        cancel.cancel();

        let task = TaskRequest::new(
            "x",
            r#"adapter:message.send_text {"text":"hi","session_id":"qq:group:1"}"#,
        );
        let started = std::time::Instant::now();
        let res = b
            .execute(&task, log.clone(), cancel)
            .await
            .expect("取消不是 Err");
        assert!(!res.ok);
        assert!(
            started.elapsed() < Duration::from_secs(2),
            "取消后应立刻返回"
        );
    }

    /// 阶段用 NullSink 也不能 panic（后端被单独调用时的常见情况）。
    #[tokio::test]
    async fn null_sink_is_safe() {
        let t = table_with("qq", "qq-main", &["message.send_text"]);
        let b = backend(t, Arc::new(Recorder::ok()));
        let task = TaskRequest::new(
            "x",
            r#"adapter:message.send_text {"text":"hi","session_id":"qq:group:1"}"#,
        );
        let res = b
            .execute(&task, Arc::new(NullSink), CancelToken::new())
            .await
            .unwrap();
        assert!(res.ok);
    }
}

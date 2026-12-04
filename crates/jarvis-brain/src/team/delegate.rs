//! `delegate_task` 的内部工具实现。
//!
//! # 这个文件是「委派」唯一真正干活的地方
//!
//! 它接三个东西：智能体注册表（谁能被叫）、工厂（怎么造一个）、预算（还能叫几次）。
//! 其余逻辑全在 [`super::supervisor`]，这里只负责**一次**委派。
//!
//! # 防递归的两道保险，各自的位置
//!
//! **第一道（结构性）**：[`supervisor::AgentFactory::build`] 造出的
//! `Orchestrator` 既没有 `delegate_task` 的 `ToolSpec`（提示词里看不见），
//! 也没有 [`DelegateHandler`]（dispatch 时没人认领）。
//! 模型连「有这个工具」都不知道，谈不上调用。
//!
//! **第二道（运行期）**：本文件的 [`DelegateHandler::handle`] 第一段就检查
//! `is_sub_agent`。这是给「有人手工装配了一个带 handler 的子智能体」
//! 这种误配置兜底的 —— 只要那个 handler 被标成子智能体，调用就会被拒。
//!
//! 为什么需要两道：第一道是「不应该发生」，第二道是「万一发生了也不会炸」。
//! 只留第一道，一次装配失误就是无限递归；只留第二道，模型会浪费一次
//! 调用机会在必然被拒的工具上，还可能在拒绝后反复重试。

use std::sync::Arc;
use std::time::Instant;
use tracing::{debug, info, warn};

use crate::persona::Persona;
use crate::tools::{ToolCall, ToolSpec};
use crate::tools_exec::{InternalToolHandler, ToolOutcome};

use super::supervisor::AgentFactory;
use super::{AgentRegistry, DelegationBudget, DelegationResult, DELEGATE_TOOL};

/// 委派工具的定义。转发到 [`crate::tools::ToolRegistry::delegate_task_spec`]。
///
/// 为什么要这一层转发而不是各写一份：`ToolSpec` 的字段（尤其参数名）
/// 必须与 handler 读取的键**逐字一致**。定义只有一份，读的人在这里，
/// 提示词里渲染的也是这一份，不存在「文档说 agent、代码读 agent_id」的可能。
pub fn delegate_tool_spec() -> ToolSpec {
    crate::tools::ToolRegistry::delegate_task_spec()
}

/// `delegate_task` 的处理者。
pub struct DelegateHandler {
    registry: Arc<AgentRegistry>,
    factory: Arc<AgentFactory>,
    /// 当前是否已经是子智能体（防递归）
    is_sub_agent: bool,
    /// 单轮预算（计数 + 记录）
    budget: Arc<DelegationBudget>,
}

impl DelegateHandler {
    /// 主代理用的构造：`is_sub_agent = false`。
    pub fn new(
        registry: Arc<AgentRegistry>,
        factory: Arc<AgentFactory>,
        budget: Arc<DelegationBudget>,
        is_sub_agent: bool,
    ) -> Self {
        Self {
            registry,
            factory,
            is_sub_agent,
            budget,
        }
    }

    /// 造一个「子智能体版本」的 handler（`is_sub_agent = true`）。
    ///
    /// # 为什么这个方法存在，而工厂里又不用它
    ///
    /// 生产路径上智能体**根本拿不到** handler（第一道保险）。这个方法的存在
    /// 是为了让第二道保险**能被测试**：不造一个 `is_sub_agent=true` 的实例，
    /// 那段拒绝分支就永远跑不到，也就等于没写。
    ///
    /// 顺带它也是一份可用的兜底：将来若真有人要做「智能体 A 让智能体 B 干活」
    /// 的多层拓扑（本版本明确不做），他至少能看到这里已经是「默认关闭，
    /// 打开要先想清楚递归」的形态。
    pub fn as_sub_agent(
        registry: Arc<AgentRegistry>,
        factory: Arc<AgentFactory>,
        budget: Arc<DelegationBudget>,
    ) -> Self {
        Self::new(registry, factory, budget, true)
    }

    pub fn is_sub_agent(&self) -> bool {
        self.is_sub_agent
    }
}

impl std::fmt::Debug for DelegateHandler {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("DelegateHandler")
            .field("is_sub_agent", &self.is_sub_agent)
            .field("registry", &self.registry)
            .field("max_delegations", &self.budget.max())
            .finish_non_exhaustive()
    }
}

#[async_trait::async_trait]
impl InternalToolHandler for DelegateHandler {
    async fn handle(&self, call: &ToolCall) -> ToolOutcome {
        // ------------------------------------------------------------------
        // 1) 防递归（第二道保险）
        //
        // 放在**最前面**：任何参数解析之前。理由是「这个 handler 根本不该
        // 被调用」比「参数写错了」严重得多，先报前者。
        // ------------------------------------------------------------------
        if self.is_sub_agent {
            warn!(
                tool = %call.tool,
                "子智能体尝试委派，已拒绝（防递归）"
            );
            return ToolOutcome::Failed("智能体不能再委派（防递归）".into());
        }

        // ------------------------------------------------------------------
        // 2) 次数上限
        //
        // `try_begin` 内部是原子「判定+占位」，不存在两个并行委派同时
        // 看到「还剩 1 次」的窗口。超额时它自己会回滚计数。
        // ------------------------------------------------------------------
        if !self.budget.try_begin() {
            warn!(
                max = self.budget.max(),
                "委派次数已用尽，已拒绝"
            );
            return ToolOutcome::Failed(format!(
                "本轮委派次数已达上限（{} 次）。请基于已有信息直接回答，或让用户把任务拆成两轮。",
                self.budget.max()
            ));
        }

        // ------------------------------------------------------------------
        // 3) 参数与注册表
        // ------------------------------------------------------------------
        let agent_id = match call.require("agent") {
            Ok(v) => v.trim().to_string(),
            Err(e) => {
                // 参数错要退还名额：模型写错参数是它的失误，
                // 不该消耗用户的预算。
                self.refund();
                return ToolOutcome::Failed(e.to_string());
            }
        };
        let task = match call.require("task") {
            Ok(v) => v.trim().to_string(),
            Err(e) => {
                self.refund();
                return ToolOutcome::Failed(e.to_string());
            }
        };
        if task.is_empty() {
            self.refund();
            return ToolOutcome::Failed("参数 `task` 不能为空：请写清要它做什么".into());
        }

        let Some(spec) = self.registry.get(&agent_id) else {
            self.refund();
            // 列出所有可用 id：模型下一次调用就不会再猜错。
            let ids: Vec<String> = self
                .registry
                .list()
                .into_iter()
                .map(|a| a.id)
                .collect();
            return ToolOutcome::Failed(format!(
                "没有 id 为 `{agent_id}` 的智能体。可用：{}",
                if ids.is_empty() {
                    "（无）".to_string()
                } else {
                    ids.join(" / ")
                }
            ));
        };

        let context = call.arg("context").map(|s| s.trim().to_string()).filter(|s| !s.is_empty());

        // ------------------------------------------------------------------
        // 4) 造智能体并跑
        //
        // 传空 persona 而不是主代理的人格：智能体的身份由它自己的
        // system prompt 定义，继承主代理人格会让「代码工程师」用
        // 「客服语气」写代码。人格与职能是两件事。
        // ------------------------------------------------------------------
        let started = Instant::now();
        let result = self
            .factory
            .run(&spec, &Persona::new(""), &task, context.as_deref())
            .await;

        info!(
            agent = %agent_id,
            used = self.budget.used(),
            max = self.budget.max(),
            elapsed_ms = result.elapsed_ms,
            ok = result.is_ok(),
            "委派结束"
        );

        self.budget.record(result.clone());
        ToolOutcome::Text(render_result(&result, started))
    }

    fn handles(&self) -> &[&str] {
        &[DELEGATE_TOOL]
    }
}

impl DelegateHandler {
    /// 退还一个名额（参数写错时用）。
    ///
    /// `try_begin` 已经 `fetch_add` 过一次，这里把那一次退回去。
    /// 下界保护在 `DelegationBudget::refund_one` 里（CAS 循环，不会回绕）。
    fn refund(&self) {
        self.budget.refund_one();
    }
}

/// 把一次委派结果渲染成**给主代理读**的文本。
///
/// # 为什么成功和失败的格式不一样
///
/// 主代理需要一眼看出「这一路成了没有」。成功时给输出正文；
/// 失败时给 `失败：<原因>` —— 与 `run_internal_tools` 里其他内部工具的
/// 失败格式**逐字一致**（`失败：…` 前缀）。一致性让主代理的
/// `summarize_internal` 提示词只需要一条规则就能覆盖所有工具。
fn render_result(r: &DelegationResult, _started: Instant) -> String {
    match &r.error {
        Some(e) => format!("失败：{}", e),
        None => {
            let mut s = r.output.trim().to_string();
            if s.is_empty() {
                // 智能体跑完了但没说话。这不能当成成功静默掉 ——
                // 主代理会以为「它答了但不重要」，而真相是「它什么都没说」。
                s = "（智能体没有给出任何内容）".to_string();
            }
            if r.executed {
                debug!(agent = %r.agent_id, "智能体走了执行部");
            }
            s
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::llm::LlmClient;
    use crate::orchestrator::{Orchestrator, OrchestratorConfig, TaskExecutor};
    use crate::stats::Stats;
    use crate::tools_exec::ToolDispatcher;
    use jarvis_proto::{Ack, Frame, TaskRequest};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Mutex;
    use tokio::sync::broadcast;

    struct MockExecutor {
        sender: Mutex<Option<broadcast::Sender<Frame>>>,
    }

    impl MockExecutor {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                sender: Mutex::new(None),
            })
        }
    }

    #[async_trait::async_trait]
    impl TaskExecutor for MockExecutor {
        async fn submit(&self, task: TaskRequest) -> crate::Result<Ack> {
            let (tx, _) = broadcast::channel(16);
            let _ = tx.send(Frame::Done(jarvis_proto::DoneReport {
                task_id: task.task_id.clone(),
                ok: true,
                summary: String::new(),
                artifacts: Vec::new(),
                error: String::new(),
                elapsed_ms: 1,
            }));
            *self.sender.lock().unwrap_or_else(|e| e.into_inner()) = Some(tx);
            Ok(Ack {
                task_id: task.task_id,
                accepted: true,
                estimated_seconds: 1,
                reason: String::new(),
            })
        }
        async fn cancel(&self, _: &str) -> crate::Result<()> {
            Ok(())
        }
        fn subscribe(&self, _: &str) -> broadcast::Receiver<Frame> {
            match self.sender.lock().unwrap_or_else(|e| e.into_inner()).as_ref() {
                Some(tx) => tx.subscribe(),
                None => {
                    let (tx, rx) = broadcast::channel(16);
                    std::mem::forget(tx);
                    rx
                }
            }
        }
    }

    struct MockLlm {
        base_url: String,
        calls: Arc<AtomicUsize>,
    }

    impl MockLlm {
        async fn start(bodies: Vec<String>) -> Self {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
                .await
                .expect("绑定回环端口");
            let addr = listener.local_addr().expect("取本地地址");
            let calls = Arc::new(AtomicUsize::new(0));
            let counter = calls.clone();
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
                    tokio::spawn(async move {
                        use tokio::io::{AsyncReadExt, AsyncWriteExt};
                        let mut buf = vec![0u8; 8192];
                        let _ = sock.read(&mut buf).await;
                        let body = serde_json::json!({
                            "choices": [{"message": {"role": "assistant", "content": content},
                                         "finish_reason": "stop"}]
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
                calls,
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
    }

    fn factory_with(llm: Arc<LlmClient>) -> Arc<AgentFactory> {
        Arc::new(AgentFactory::new(
            llm,
            MockExecutor::new() as Arc<dyn TaskExecutor>,
            ToolDispatcher::new(),
            Stats::new(),
        ))
    }

    fn call(agent: &str, task: &str) -> ToolCall {
        let mut args = std::collections::HashMap::new();
        args.insert("agent".to_string(), agent.to_string());
        args.insert("task".to_string(), task.to_string());
        ToolCall {
            tool: DELEGATE_TOOL.to_string(),
            args,
        }
    }

    // ------------------------------------------------------------------
    // 7) 子智能体调 delegate_task → Failed
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn sub_agent_delegation_is_refused() {
        let llm = MockLlm::start(vec!["x".into()]).await;
        let registry = Arc::new(AgentRegistry::with_builtins());
        let budget = Arc::new(DelegationBudget::new(3));
        let h = DelegateHandler::as_sub_agent(registry, factory_with(llm.client()), budget.clone());

        let out = h.handle(&call("coder", "改代码")).await;
        match out {
            ToolOutcome::Failed(msg) => {
                assert!(msg.contains("不能再委派"), "文案应说清原因: {msg}");
            }
            other => panic!("子智能体委派必须被拒绝，实际: {other:?}"),
        }
        assert_eq!(budget.used(), 0, "被拒绝的委派不该消耗预算");
    }

    // ------------------------------------------------------------------
    // 8) 超过上限 → 拒绝
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn budget_exhaustion_refuses_before_calling_llm() {
        let llm = MockLlm::start(vec![r#"{"needs_execution":false,"direct_reply":"ok","annotation":"","constraints":[],"context":"","estimated_seconds":0,"reasoning":"","tool_calls":[]}"#.into()]).await;
        let registry = Arc::new(AgentRegistry::with_builtins());
        let budget = Arc::new(DelegationBudget::new(1));
        let h = DelegateHandler::new(
            registry,
            factory_with(llm.client()),
            budget.clone(),
            false,
        );

        // 第 1 次成功
        let first = h.handle(&call("coder", "任务一")).await;
        assert!(matches!(first, ToolOutcome::Text(_)), "第 1 次应成功: {first:?}");
        let calls_after_first = llm.calls();

        // 第 2 次被拒
        let second = h.handle(&call("coder", "任务二")).await;
        match second {
            ToolOutcome::Failed(msg) => assert!(msg.contains("上限"), "应说明达上限: {msg}"),
            other => panic!("第 2 次必须被拒绝: {other:?}"),
        }
        assert_eq!(
            llm.calls(),
            calls_after_first,
            "被拒绝的委派不该产生任何 LLM 调用"
        );
    }

    // ------------------------------------------------------------------
    // 参数错误：退名额 + 说清哪个参数
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn unknown_agent_lists_available_ids() {
        let llm = MockLlm::start(vec!["x".into()]).await;
        let registry = Arc::new(AgentRegistry::with_builtins());
        let budget = Arc::new(DelegationBudget::new(3));
        let h = DelegateHandler::new(registry, factory_with(llm.client()), budget.clone(), false);

        let out = h.handle(&call("nobody", "干点什么")).await;
        match out {
            ToolOutcome::Failed(msg) => {
                assert!(msg.contains("nobody"));
                assert!(msg.contains("coder"), "应列出可用 id: {msg}");
                assert!(msg.contains("researcher"));
                assert!(msg.contains("ops"));
            }
            other => panic!("未知智能体应失败: {other:?}"),
        }
        assert_eq!(budget.used(), 0, "参数错误应退名额");
    }

    #[tokio::test]
    async fn missing_agent_param_fails_with_param_name() {
        let llm = MockLlm::start(vec!["x".into()]).await;
        let registry = Arc::new(AgentRegistry::with_builtins());
        let budget = Arc::new(DelegationBudget::new(3));
        let h = DelegateHandler::new(registry, factory_with(llm.client()), budget.clone(), false);

        let call = ToolCall {
            tool: DELEGATE_TOOL.to_string(),
            args: std::collections::HashMap::new(),
        };
        match h.handle(&call).await {
            ToolOutcome::Failed(msg) => assert!(msg.contains("agent"), "应指出缺哪个参数: {msg}"),
            other => panic!("缺参数应失败: {other:?}"),
        }
        assert_eq!(budget.used(), 0);
    }

    #[tokio::test]
    async fn blank_task_is_rejected() {
        let llm = MockLlm::start(vec!["x".into()]).await;
        let registry = Arc::new(AgentRegistry::with_builtins());
        let budget = Arc::new(DelegationBudget::new(3));
        let h = DelegateHandler::new(registry, factory_with(llm.client()), budget.clone(), false);

        let mut args = std::collections::HashMap::new();
        args.insert("agent".into(), "coder".into());
        args.insert("task".into(), "   ".into());
        let out = h
            .handle(&ToolCall {
                tool: DELEGATE_TOOL.into(),
                args,
            })
            .await;
        assert!(matches!(out, ToolOutcome::Failed(_)));
        assert_eq!(budget.used(), 0);
    }

    // ------------------------------------------------------------------
    // 成功路径
    // ------------------------------------------------------------------

    #[tokio::test]
    async fn successful_delegation_records_and_returns_text() {
        let llm = MockLlm::start(vec![
            r#"{"needs_execution":false,"direct_reply":"改好了","annotation":"","constraints":[],"context":"","estimated_seconds":0,"reasoning":"","tool_calls":[]}"#.into(),
        ])
        .await;
        let registry = Arc::new(AgentRegistry::with_builtins());
        let budget = Arc::new(DelegationBudget::new(3));
        let h = DelegateHandler::new(registry, factory_with(llm.client()), budget.clone(), false);

        let out = h.handle(&call("coder", "修 bug")).await;
        match out {
            ToolOutcome::Text(t) => assert_eq!(t, "改好了"),
            other => panic!("应成功: {other:?}"),
        }
        let log = budget.snapshot();
        assert_eq!(log.len(), 1);
        assert_eq!(log[0].agent_id, "coder");
        assert!(log[0].is_ok());
        assert_eq!(budget.used(), 1);
    }

    #[tokio::test]
    async fn empty_output_is_not_silently_success() {
        let llm = MockLlm::start(vec![
            r#"{"needs_execution":false,"direct_reply":"","annotation":"","constraints":[],"context":"","estimated_seconds":0,"reasoning":"","tool_calls":[]}"#.into(),
        ])
        .await;
        let registry = Arc::new(AgentRegistry::with_builtins());
        let budget = Arc::new(DelegationBudget::new(3));
        let h = DelegateHandler::new(registry, factory_with(llm.client()), budget.clone(), false);

        // 模型说「不用执行」但 direct_reply 是空 → handle_turn 报错
        // → 工厂收敛成 DelegationResult::failed → 这里渲染成「失败：…」
        let out = h.handle(&call("coder", "修 bug")).await;
        match out {
            ToolOutcome::Text(t) => {
                assert!(t.starts_with("失败："), "空回复必须暴露成失败: {t}");
            }
            ToolOutcome::Failed(t) => panic!("工厂不该直接抛，应返回失败文本: {t}"),
            other => panic!("意外结果: {other:?}"),
        }
    }

    #[test]
    fn handler_declares_exactly_one_tool() {
        let rt = tokio::runtime::Runtime::new().unwrap();
        let _g = rt.enter();
        let llm = Arc::new(LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let h = DelegateHandler::new(
            Arc::new(AgentRegistry::with_builtins()),
            factory_with(llm),
            Arc::new(DelegationBudget::new(1)),
            false,
        );
        assert_eq!(h.handles(), &[DELEGATE_TOOL]);
        assert!(!h.is_sub_agent());
    }

    #[test]
    fn spec_declares_agent_and_task_as_required() {
        let s = delegate_tool_spec();
        assert_eq!(s.name, DELEGATE_TOOL);
        let required: Vec<&str> = s
            .params
            .iter()
            .filter(|p| p.required)
            .map(|p| p.name.as_str())
            .collect();
        assert_eq!(required, vec!["agent", "task"]);
        let optional: Vec<&str> = s
            .params
            .iter()
            .filter(|p| !p.required)
            .map(|p| p.name.as_str())
            .collect();
        assert_eq!(optional, vec!["context"]);
    }

    #[test]
    fn orchestrator_type_is_constructible_from_factory() {
        // 编译期确认：工厂的 build 返回的确实是 Orchestrator
        let rt = tokio::runtime::Runtime::new().unwrap();
        let _g = rt.enter();
        let llm = Arc::new(LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let f = factory_with(llm);
        let spec = AgentSpec::new("x", "X", "d", "p");
        let o: Orchestrator = f.build(&spec);
        assert!(o.tools().is_empty());
        let _ = OrchestratorConfig::default();
    }

    use crate::team::AgentSpec;
}

//! 从插件实例集合装配 `Orchestrator`。
//!
//! # 这个模块解决什么问题
//!
//! `assemble.rs` 现在是硬编码装配：直接 `LlmClient::new(...)`、
//! `ToolRegistry::with_builtins()`、`Supervisor::wire(...)`。
//! 插件系统虽然存在（`PluginRegistry`），但装配完全绕开它 ——
//! 写一个新插件不会被用上。
//!
//! 这个模块是两者之间的桥：**把一堆 `PluginInstance` 变成装好的 `Orchestrator`**。
//!
//! # 为什么先有桥、再切换
//!
//! 第 2 步只写桥、装配仍走旧路。这样：
//!
//! - 桥可以用测试单独验证（「给它这几个实例，它装出来的东西对不对」）
//! - 旧路一个字节不动，出问题零影响
//!
//! 第 3 步才把 `assemble.rs` 切过来，那时新旧两条路可以并排对照。
//!
//! # 多实例的合并规则
//!
//! | 能力 | 规则 | 为什么 |
//! |------|------|--------|
//! | `ChatProvider` | 只取第一个 | 一轮对话只能有一个模型说话，两个会互相覆盖 |
//! | `Tools` | **全部合并** | 多个插件各自贡献工具，合成一张表才对 |
//! | `Recall` | 只取第一个 | 召回是一条路，两套算法混合排序没有意义 |
//! | `Audio` | 只取第一个 | 同上 |
//! | `Persona` | 只取第一个 | 人格只有一个 |
//! | `Team` | 只取第一个 | 委派层只有一个 |
//!
//! 「只取第一个」按 id 字典序（`PluginRegistry::first_of` 的既有语义），
//! 保证可预测、可复现。

use std::sync::Arc;

use crate::kernel::orchestrator::{Orchestrator, OrchestratorConfig};
use crate::plugin::{PluginCapability, PluginInstance, PluginRegistry};
use crate::tools::ToolRegistry;
use crate::tools_exec::ToolDispatcher;

/// 从插件装出来的零件。与 `assemble.rs` 里硬编码产出的那批同形。
///
/// # 为什么要单独一个结构而不是直接返回 Orchestrator
///
/// 装配还要用这些零件做别的事：`Deps` 要持有 `llm`（热重载）、
/// `team` 要另建一个 orchestrator、`health` 要报 `recall_backend`。
/// 直接返回装好的 Orchestrator 会让这些拿不到。
#[derive(Clone)]
pub struct PluginParts {
    /// LLM 对话。热重载的改写目标。
    pub chat: Arc<dyn crate::plugin::ChatProvider>,
    /// 合并后的工具表。
    pub tools: ToolRegistry,
    /// 合并后的分发器。
    pub dispatcher: ToolDispatcher,
    /// 记忆召回。没有 Recall 插件时为 None。
    pub recall: Option<Arc<dyn crate::memory::RecallBackend>>,
    /// 人格钩子。没有 Persona 插件时为 None。
    pub persona: Option<Arc<dyn crate::plugin::PersonaHook>>,
    /// 团队协调器。没有 Team 插件时为 None。
    pub team: Option<Arc<dyn crate::plugin::TeamCoordinator>>,
    /// 装配过程中产生的诊断信息（哪些插件缺了、哪些合并了）。
    ///
    /// # 为什么要带出来
    ///
    /// 「装出来的 orchestrator 少了 recall」这件事必须能被看到。
    /// 静默降级会让人以为配了召回却发现永远走关键词 —— 那是最难查的一类问题。
    pub notes: Vec<String>,
}

/// 装配失败的原因。
#[derive(Debug)]
pub enum WireError {
    /// 没有可用的 ChatProvider。这是**唯一的致命缺失** ——
    /// 没有模型，整个决策部跑不起来。
    NoChatProvider,
    /// 注册表里连一个实例都没有（插件全失败了）。
    NoPluginsAtAll,
}

impl std::fmt::Debug for PluginParts {
    /// 手写 Debug：内部是 trait object，不能 derive。
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("PluginParts")
            .field("tools", &self.tools.len())
            .field("has_recall", &self.recall.is_some())
            .field("has_persona", &self.persona.is_some())
            .field("has_team", &self.team.is_some())
            .field("notes", &self.notes.len())
            .finish()
    }
}

impl std::fmt::Display for WireError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            WireError::NoChatProvider => write!(
                f,
                "没有可用的 ChatProvider 插件 —— 模型是决策部的必需能力。\
                 检查 [llm] 配置与 doctor 输出（llm-openai 插件加载失败？）"
            ),
            WireError::NoPluginsAtAll => write!(
                f,
                "一个插件都没加载成功 —— 检查 [brain.plugins] 配置，或跑 jarvis doctor 看失败原因"
            ),
        }
    }
}

impl std::error::Error for WireError {}

/// 从注册表收集零件。
///
/// # 为什么 ChatProvider 缺失是致命的、其他缺失不是
///
/// - 没有模型：一个字都答不出来，服务没有意义
/// - 没有召回：退化成「不记得历史」，但还能对话
/// - 没有团队：走单大脑路径，本来也是默认形态
/// - 没有人格：用空人格，是合法配置
/// - 没有工具：模型只能对话不能动手，仍然可用
///
/// 所以只有第一个 `bail`。
pub fn collect_parts(registry: &PluginRegistry) -> Result<PluginParts, WireError> {
    let mut notes = Vec::new();

    // ---- ChatProvider：必需，取第一个 ----
    let chat = match registry.first_of(PluginCapability::ChatProvider) {
        Some(PluginInstance::Chat(c)) => c,
        _ => {
            // 区分「注册表是空的」与「有插件但没有 Chat」
            if registry.is_empty() {
                return Err(WireError::NoPluginsAtAll);
            }
            return Err(WireError::NoChatProvider);
        }
    };

    let chat_ids = registry.ids_of(PluginCapability::ChatProvider);
    if chat_ids.len() > 1 {
        // 多模型只能取一个 —— 两个同时说话会互相覆盖输出。
        // 说出「用了哪个、忽略了哪些」，否则运维会以为全生效了。
        notes.push(format!(
            "有 {} 个 ChatProvider 插件（{}），只用了字典序第一个；其余未生效",
            chat_ids.len(),
            chat_ids.join(" / ")
        ));
    }

    // ---- Tools：全部合并 ----
    let tools = ToolRegistry::new();
    let dispatcher = ToolDispatcher::new();
    let mut dispatcher_mut = dispatcher;
    let mut tool_plugin_count = 0usize;
    for id in registry.ids_of(PluginCapability::Tools) {
        let Some(PluginInstance::Tools(provider)) = registry.get(&id) else {
            continue;
        };
        // 防护：`registry()` / `dispatcher()` 是插件实现的同步方法。
        //
        // # 为什么纯取句柄也要防
        //
        // 它们不该 panic，但「不该」不等于「不会」—— 第三方实现里
        // 一个 RwLock 用错、一个 `expect` 写错就会。而这里一崩，
        // 整个装配就中断了，服务根本起不来。
        //
        // 所以：单个插件取句柄失败 → 跳过它并留痕，其余插件照常合并。
        let reg = match super::guard::guard_sync(&id, || provider.registry()) {
            Ok(v) => v,
            Err(p) => {
                notes.push(format!("插件 {id} 取工具表时崩溃，已跳过：{}", p.message));
                continue;
            }
        };
        let disp = match super::guard::guard_sync(&id, || provider.dispatcher()) {
            Ok(v) => v,
            Err(p) => {
                notes.push(format!("插件 {id} 取分发器时崩溃，已跳过：{}", p.message));
                continue;
            }
        };
        tools.merge(&reg);
        dispatcher_mut.merge(&disp);
        tool_plugin_count += 1;
    }
    if tool_plugin_count == 0 {
        notes.push("没有 Tools 插件 —— 模型只能对话，不能调用任何工具".into());
    } else {
        notes.push(format!(
            "合并了 {tool_plugin_count} 个 Tools 插件，共 {} 个工具",
            tools.len()
        ));
    }

    // ---- Recall：取第一个 ----
    let recall = match registry.first_of(PluginCapability::Recall) {
        Some(PluginInstance::Recall(r)) => Some(r),
        _ => {
            notes.push(
                "没有 Recall 插件 —— 记忆召回不可用，模型不会记得历史对话".into(),
            );
            None
        }
    };

    // ---- Persona：取第一个 ----
    let persona = match registry.first_of(PluginCapability::Persona) {
        Some(PluginInstance::Persona(p)) => Some(p),
        _ => None,
    };

    // ---- Team：取第一个 ----
    let team = match registry.first_of(PluginCapability::Team) {
        Some(PluginInstance::Team(t)) => Some(t),
        _ => None,
    };

    // Audio 不在这里取：语音走 `SttRouter`，与 `AudioBackend` 不是同一层，
    // 中间的适配要单独做（见 `assemble.rs` 的 audio 段）。
    if registry.has(PluginCapability::Audio) {
        notes.push(
            "有 Audio 插件，但语音路由（SttRouter）需要单独接线，本桥暂不处理".into(),
        );
    }

    Ok(PluginParts {
        chat,
        tools,
        dispatcher: dispatcher_mut,
        recall,
        persona,
        team,
        notes,
    })
}

/// 用零件装一个 `Orchestrator`。
///
/// # 为什么不用 `Orchestrator::from_registry`
///
/// 那个方法已存在，但它的 `tools` 只取 `first_of(Tools)` ——
/// **多个 Tools 插件只有第一个生效**，其余的工具全丢。
///
/// 这在一个插件一个能力时没问题。但真实部署里工具本来就是分散的：
/// 内置工具一个插件、搜索一个插件、知识库一个插件。只取第一个
/// 等于「装了知识库插件，run_command 就没了」。
///
/// 所以这里走 `with_tools` + `with_tool_dispatcher` 显式挂**合并后**的
/// 那一份 —— 那正是 [`collect_parts`] 干的事。`assemble.rs` 里的
/// 硬编码路径也是这么挂的，两条路挂的东西同形。
///
/// # 执行器从哪来
///
/// 从 `parts` 里拿不到（执行器是 host 层的东西，不是插件）。
/// 所以这个函数要求调用方传进来 —— 它属于「装配方的知识」，
/// 与 `PluginContext` 是同一类。
pub fn build_orchestrator(
    parts: &PluginParts,
    executor: Arc<dyn crate::kernel::orchestrator::TaskExecutor>,
    cfg: OrchestratorConfig,
) -> Orchestrator {
    let mut orch = Orchestrator::new_with_chat(parts.chat.clone(), executor, cfg)
        .with_tools(parts.tools.clone())
        .with_tool_dispatcher(parts.dispatcher.clone());

    if let Some(recall) = &parts.recall {
        orch = orch.with_recall_backend(recall.clone());
    }

    orch
}

/// 一步到位：从注册表装出 Orchestrator + 零件。
///
/// 大多数调用方要的是这个 —— 它同时需要装好的编排器和那几个 `Arc`
/// （热重载要 `chat`、团队要另建编排器）。
pub fn wire(
    registry: &PluginRegistry,
    executor: Arc<dyn crate::kernel::orchestrator::TaskExecutor>,
    cfg: OrchestratorConfig,
) -> Result<(Orchestrator, PluginParts), WireError> {
    let parts = collect_parts(registry)?;
    let orch = build_orchestrator(&parts, executor, cfg);
    Ok((orch, parts))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::plugin::{ConfigField, PluginConfig, PluginCapability};
    use async_trait::async_trait;

    // -----------------------------------------------------------------------
    // 测试替身：最小可用的假插件
    // -----------------------------------------------------------------------

    struct FakeChat {
        model: String,
    }

    impl FakeChat {
        fn new(model: &str) -> Self {
            Self {
                model: model.to_string(),
            }
        }
    }

    #[async_trait]
    impl crate::plugin::ChatProvider for FakeChat {
        fn model(&self) -> String {
            self.model.clone()
        }
        async fn chat(&self, _m: &[crate::llm::Message]) -> crate::Result<String> {
            Ok(format!("reply from {}", self.model))
        }
        async fn chat_json_value(
            &self,
            _m: &[crate::llm::Message],
        ) -> crate::Result<serde_json::Value> {
            Ok(serde_json::json!({}))
        }
    }

    struct FakeChatPlugin {
        id: &'static str,
        provider: Arc<dyn crate::plugin::ChatProvider>,
    }

    impl crate::plugin::BrainPlugin for FakeChatPlugin {
        fn id(&self) -> &str {
            self.id
        }
        fn version(&self) -> &str {
            "0"
        }
        fn description(&self) -> &str {
            "假 LLM"
        }
        fn capability(&self) -> PluginCapability {
            PluginCapability::ChatProvider
        }
        fn config_schema(&self) -> Vec<ConfigField> {
            Vec::new()
        }
        fn build(&self, _c: &PluginConfig) -> crate::Result<PluginInstance> {
            Ok(PluginInstance::Chat(self.provider.clone()))
        }
    }

    /// 可配置的假工具提供者。
    struct FakeTools {
        name: &'static str,
        tools: Vec<&'static str>,
    }

    #[async_trait]
    impl crate::tools_exec::InternalToolHandler for FakeTools {
        async fn handle(&self, _c: &crate::tools::ToolCall) -> crate::tools_exec::ToolOutcome {
            crate::tools_exec::ToolOutcome::Delegate
        }
        fn handles(&self) -> &[&str] {
            &self.tools
        }
    }

    impl crate::plugin::ToolProvider for FakeToolsHandle {
        fn registry(&self) -> ToolRegistry {
            self.reg.clone()
        }
        fn dispatcher(&self) -> ToolDispatcher {
            self.disp.clone()
        }
        fn name(&self) -> &str {
            self.name
        }
    }

    struct FakeToolsHandle {
        name: &'static str,
        reg: ToolRegistry,
        disp: ToolDispatcher,
    }

    struct FakeToolsPlugin {
        id: &'static str,
        tools: Vec<&'static str>,
    }

    impl crate::plugin::BrainPlugin for FakeToolsPlugin {
        fn id(&self) -> &str {
            self.id
        }
        fn version(&self) -> &str {
            "0"
        }
        fn description(&self) -> &str {
            "假工具"
        }
        fn capability(&self) -> PluginCapability {
            PluginCapability::Tools
        }
        fn config_schema(&self) -> Vec<ConfigField> {
            Vec::new()
        }
        fn build(&self, _c: &PluginConfig) -> crate::Result<PluginInstance> {
            let reg = ToolRegistry::new();
            for t in &self.tools {
                reg.register(crate::tools::ToolSpec {
                    name: (*t).to_string(),
                    description: format!("{} 的 {}", self.id, t),
                    kind: crate::tools::ToolKind::Internal,
                    params: Vec::new(),
                });
            }
            let disp = ToolDispatcher::new()
                .with(Arc::new(FakeTools {
                    name: self.id,
                    tools: self.tools.clone(),
                }));
            Ok(PluginInstance::Tools(Arc::new(FakeToolsHandle {
                name: self.id,
                reg,
                disp,
            })))
        }
    }

    fn minimal_chat_registry() -> PluginRegistry {
        let r = PluginRegistry::new();
        let provider = Arc::new(FakeChat::new("fake-model"));
        let plugin: Arc<dyn crate::plugin::BrainPlugin> = Arc::new(FakeChatPlugin {
            id: "llm-openai",
            provider: provider.clone(),
        });
        r.install(plugin, PluginInstance::Chat(provider)).unwrap();
        r
    }

    fn install_tools(r: &PluginRegistry, id: &'static str, tools: Vec<&'static str>) {
        let plugin: Arc<dyn crate::plugin::BrainPlugin> =
            Arc::new(FakeToolsPlugin { id, tools });
        let inst = plugin.build(&PluginConfig::new()).unwrap();
        r.install(plugin, inst).unwrap();
    }

    fn orch_cfg() -> OrchestratorConfig {
        OrchestratorConfig::default()
    }

    /// 装配要一个执行器，这些测试只关心「零件挂对了没有」，
    /// 不需要真执行部。这个 noop 提交任务时直接报错 —— 测试不会走到那。
    struct NoopExec {
        /// `subscribe` 要返回一个 receiver，得留一个 sender 让它活着。
        tx: tokio::sync::broadcast::Sender<jarvis_proto::Frame>,
    }

    impl NoopExec {
        fn new() -> Self {
            let (tx, _rx) = tokio::sync::broadcast::channel(1);
            Self { tx }
        }
    }

    #[async_trait]
    impl crate::kernel::orchestrator::TaskExecutor for NoopExec {
        async fn submit(
            &self,
            _task: jarvis_proto::TaskRequest,
        ) -> crate::Result<jarvis_proto::Ack> {
            Err(crate::error::BrainError::Orchestration("noop executor".into()))
        }
        async fn cancel(&self, _task_id: &str) -> crate::Result<()> {
            Ok(())
        }
        fn subscribe(
            &self,
            _task_id: &str,
        ) -> tokio::sync::broadcast::Receiver<jarvis_proto::Frame> {
            self.tx.subscribe()
        }
    }

    fn noop_exec() -> Arc<dyn crate::kernel::orchestrator::TaskExecutor> {
        Arc::new(NoopExec::new())
    }

    // -----------------------------------------------------------------------
    // 收集
    // -----------------------------------------------------------------------

    #[test]
    fn empty_registry_reports_no_plugins() {
        let r = PluginRegistry::new();
        let err = collect_parts(&r).unwrap_err();
        assert!(matches!(err, WireError::NoPluginsAtAll));
        // 错误文案要说清「去查哪里」
        let msg = err.to_string();
        assert!(msg.contains("doctor") || msg.contains("配置"), "{msg}");
    }

    #[test]
    fn tools_only_registry_reports_missing_chat() {
        // 有插件但没有 ChatProvider —— 这是与「完全空」不同的失败。
        let r = PluginRegistry::new();
        install_tools(&r, "tools-builtin", vec!["run_command"]);
        let err = collect_parts(&r).unwrap_err();
        assert!(matches!(err, WireError::NoChatProvider));
        let msg = err.to_string();
        assert!(msg.contains("ChatProvider"), "{msg}");
        assert!(msg.contains("llm-openai"), "要指出去查哪个插件: {msg}");
    }

    #[test]
    fn collect_takes_first_chat_provider() {
        let r = minimal_chat_registry();
        let parts = collect_parts(&r).unwrap();
        // `model()` 是 ChatProvider 的必需方法，热重载也靠它。
        assert_eq!(parts.chat.model(), "fake-model");
    }

    #[test]
    fn collect_warns_when_multiple_chat_providers() {
        let r = minimal_chat_registry();
        // 再装一个不同 id 的 ChatProvider
        struct P2;
        impl crate::plugin::BrainPlugin for P2 {
            fn id(&self) -> &str {
                "llm-other"
            }
            fn version(&self) -> &str {
                "0"
            }
            fn description(&self) -> &str {
                "第二个"
            }
            fn capability(&self) -> PluginCapability {
                PluginCapability::ChatProvider
            }
            fn config_schema(&self) -> Vec<ConfigField> {
                Vec::new()
            }
            fn build(&self, _c: &PluginConfig) -> crate::Result<PluginInstance> {
                Ok(PluginInstance::Chat(Arc::new(FakeChat::new("other"))))
            }
        }
        let p2: Arc<dyn crate::plugin::BrainPlugin> = Arc::new(P2);
        r.install(p2, PluginInstance::Chat(Arc::new(FakeChat::new("other"))))
            .unwrap();

        let parts = collect_parts(&r).unwrap();
        let joined = parts.notes.join("\n");
        assert!(joined.contains("2 个 ChatProvider"), "{joined}");
        assert!(joined.contains("只用了"), "要说清只用了第一个: {joined}");
    }

    #[test]
    fn collect_merges_all_tool_plugins() {
        let r = minimal_chat_registry();
        install_tools(&r, "tools-a", vec!["alpha"]);
        install_tools(&r, "tools-b", vec!["beta"]);

        let parts = collect_parts(&r).unwrap();
        assert!(parts.tools.get("alpha").is_some(), "a 的工具要在");
        assert!(parts.tools.get("beta").is_some(), "b 的工具也要在");
        assert_eq!(parts.tools.len(), 2);
    }

    #[test]
    fn collect_merges_dispatchers_from_all_tool_plugins() {
        let r = minimal_chat_registry();
        install_tools(&r, "tools-a", vec!["alpha"]);
        install_tools(&r, "tools-b", vec!["beta"]);

        let parts = collect_parts(&r).unwrap();
        assert!(parts.dispatcher.handles("alpha"), "a 的 handler 要能认领");
        assert!(parts.dispatcher.handles("beta"), "b 的 handler 也要能认领");
    }

    #[test]
    fn collect_notes_tool_count() {
        let r = minimal_chat_registry();
        install_tools(&r, "tools-a", vec!["alpha", "beta"]);

        let parts = collect_parts(&r).unwrap();
        let joined = parts.notes.join("\n");
        assert!(joined.contains("1 个 Tools 插件"), "{joined}");
        assert!(joined.contains("2 个工具"), "{joined}");
    }

    #[test]
    fn collect_notes_missing_tools() {
        let r = minimal_chat_registry();
        let parts = collect_parts(&r).unwrap();
        let joined = parts.notes.join("\n");
        assert!(joined.contains("没有 Tools 插件"), "{joined}");
        assert!(parts.tools.is_empty());
    }

    #[test]
    fn collect_notes_missing_recall() {
        let r = minimal_chat_registry();
        let parts = collect_parts(&r).unwrap();
        let joined = parts.notes.join("\n");
        assert!(joined.contains("没有 Recall 插件"), "{joined}");
        assert!(parts.recall.is_none());
    }

    #[test]
    fn collect_recall_and_persona_are_optional() {
        // 没有 Recall / Persona / Team 时不该失败。
        let r = minimal_chat_registry();
        let parts = collect_parts(&r).unwrap();
        assert!(parts.recall.is_none());
        assert!(parts.persona.is_none());
        assert!(parts.team.is_none());
    }

    // -----------------------------------------------------------------------
    // 装配
    // -----------------------------------------------------------------------

    #[test]
    fn build_orchestrator_attaches_tools() {
        let r = minimal_chat_registry();
        install_tools(&r, "tools-a", vec!["alpha"]);
        let parts = collect_parts(&r).unwrap();

        let orch = build_orchestrator(&parts, noop_exec(), orch_cfg());
        // 编排器能看到装进去的工具
        assert!(orch.tools().get("alpha").is_some());
    }

    #[test]
    fn build_orchestrator_without_tools_still_works() {
        let r = minimal_chat_registry();
        let parts = collect_parts(&r).unwrap();
        let orch = build_orchestrator(&parts, noop_exec(), orch_cfg());
        assert!(orch.tools().is_empty());
    }

    #[test]
    fn wire_returns_both_orchestrator_and_parts() {
        let r = minimal_chat_registry();
        install_tools(&r, "tools-a", vec!["alpha"]);
        let (orch, parts) = wire(&r, noop_exec(), orch_cfg()).unwrap();
        // 两边的工具表是同一份内容
        assert!(orch.tools().get("alpha").is_some());
        assert!(parts.tools.get("alpha").is_some());
    }

    #[test]
    fn wire_fails_without_chat() {
        let r = PluginRegistry::new();
        install_tools(&r, "tools-a", vec!["alpha"]);
        assert!(wire(&r, noop_exec(), orch_cfg()).is_err());
    }

    // -----------------------------------------------------------------------
    // 取句柄时的崩溃防护
    // -----------------------------------------------------------------------

    /// 取 `registry()` 就 panic 的坏插件。
    struct PanicToolsPlugin;

    struct PanicToolsHandle;

    impl crate::plugin::ToolProvider for PanicToolsHandle {
        fn registry(&self) -> ToolRegistry {
            panic!("取工具表时故意的崩溃");
        }
        fn dispatcher(&self) -> ToolDispatcher {
            ToolDispatcher::new()
        }
        fn name(&self) -> &str {
            "panic-tools"
        }
    }

    impl crate::plugin::BrainPlugin for PanicToolsPlugin {
        fn id(&self) -> &str {
            "tools-panic"
        }
        fn version(&self) -> &str {
            "0"
        }
        fn description(&self) -> &str {
            "坏插件"
        }
        fn capability(&self) -> PluginCapability {
            PluginCapability::Tools
        }
        fn config_schema(&self) -> Vec<ConfigField> {
            Vec::new()
        }
        fn build(&self, _c: &PluginConfig) -> crate::Result<PluginInstance> {
            Ok(PluginInstance::Tools(Arc::new(PanicToolsHandle)))
        }
    }

    /// 一个插件取工具表时崩了，**其余插件照常合并**。
    ///
    /// # 为什么这条重要
    ///
    /// 装配是启动期一次性动作。一个坏插件让装配中断，等于「装了个坏插件
    /// 就再也起不来服务」—— 而用户可能根本不知道是它的问题。
    /// 跳过它并留痕，才是可用的行为。
    #[test]
    fn panicking_tool_plugin_is_skipped_others_still_merge() {
        crate::plugin::guard::reset_panic_count();
        let r = minimal_chat_registry();

        // 先装一个坏的
        let bad: Arc<dyn crate::plugin::BrainPlugin> = Arc::new(PanicToolsPlugin);
        r.install(
            bad,
            PluginInstance::Tools(Arc::new(PanicToolsHandle)),
        )
        .unwrap();
        // 再装一个好的
        install_tools(&r, "tools-good", vec!["good_tool"]);

        let parts = collect_parts(&r).expect("坏插件不该让收集失败");

        // 好的那个进来了
        assert!(
            parts.tools.get("good_tool").is_some(),
            "好插件的工具必须在"
        );
        // 坏的留下痕迹
        let notes = parts.notes.join("\n");
        assert!(
            notes.contains("崩溃") || notes.contains("跳过"),
            "坏插件要留痕: {notes}"
        );
        // panic 被记了
        assert!(crate::plugin::guard::total_panics() > 0);
    }
}

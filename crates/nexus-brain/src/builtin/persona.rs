//! `persona-default`：人格守卫 + 反思器。
//!
//! # 为什么守卫和反思器在同一个插件里
//!
//! 因为它们的产品是**同一个东西的两半**：反思器提议一条特质，
//! 守卫裁决它能不能落地。把两者拆成两个插件，装配方就得自己保证
//! 「反思器的每一条候选都过了守卫」—— 而那正是最容易漏的一步。
//!
//! 放在一起之后，[`PersonaHook::reflector`] 返回的 `Reflector`
//! **内部已经持有同一个 `Guard`**（`Reflector::new(llm, guard, cfg)`
//! 的签名就要求这样），所以「忘记过守卫」在类型上就不可能发生。
//!
//! # 为什么 `guard` 和 `reflector` 都可选
//!
//! 守卫是纯函数，不需要任何依赖 —— 任何部署都能有守卫。
//! 反思器需要 LLM，而有的部署明确不许人格自动演化（只许人工审批）。
//! 所以：`guard` 总是 `Some`，`reflector` 按配置给。

use std::sync::Arc;

use crate::persona::{ChatBackend, Guard, GuardConfig, ReflectConfig, Reflector};
use crate::plugin::{
    BrainPlugin, ConfigField, PersonaHook, PluginCapability, PluginConfig, PluginInstance,
};

/// 默认人格钩子。
pub struct DefaultPersonaHook {
    guard: Guard,
    reflector: Option<Arc<Reflector>>,
}

impl std::fmt::Debug for DefaultPersonaHook {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("DefaultPersonaHook")
            .field("has_reflector", &self.reflector.is_some())
            .finish_non_exhaustive()
    }
}

impl DefaultPersonaHook {
    /// 只有守卫（不演化）。
    pub fn guard_only(guard: Guard) -> Self {
        Self {
            guard,
            reflector: None,
        }
    }

    /// 守卫 + 反思器。
    ///
    /// `reflector` 的守卫**必须**是同一个 `guard`：见模块文档。
    pub fn new(guard: Guard, reflector: Option<Arc<Reflector>>) -> Self {
        Self { guard, reflector }
    }

    /// 用给定的 LLM 后端造一个默认钩子。
    ///
    /// 关键：`Reflector::new(llm, guard.clone(), cfg)` 里的 `guard`
    /// 与 `self.guard` 是同一个配置的两份拷贝（`Guard` 无状态且 `Clone` 便宜），
    /// 所以「反思 → 守卫」的判定口径必然一致。
    pub fn with_llm(
        llm: Arc<dyn ChatBackend>,
        guard: Guard,
        cfg: ReflectConfig,
    ) -> Self {
        let reflector = Arc::new(Reflector::new(llm, guard.clone(), cfg));
        Self {
            guard,
            reflector: Some(reflector),
        }
    }
}

impl PersonaHook for DefaultPersonaHook {
    fn guard(&self) -> Option<Guard> {
        Some(self.guard.clone())
    }

    fn reflector(&self) -> Option<Arc<Reflector>> {
        self.reflector.as_ref().map(Arc::clone)
    }

    fn name(&self) -> &str {
        "default"
    }
}

/// 插件壳。
#[derive(Debug, Default, Clone, Copy)]
pub struct PersonaDefaultPlugin;

impl BrainPlugin for PersonaDefaultPlugin {
    fn id(&self) -> &str {
        "persona-default"
    }

    fn version(&self) -> &str {
        "0.1.0"
    }

    fn description(&self) -> &str {
        "默认人格守卫 + 反思器（守卫是纯函数，反思需要 LLM）"
    }

    fn capability(&self) -> PluginCapability {
        PluginCapability::Persona
    }

    fn config_schema(&self) -> Vec<ConfigField> {
        vec![
            ConfigField::optional(
                "min_confidence",
                "特质置信度下限；低于此值直接拒。留空用内置默认",
            ),
            ConfigField::optional(
                "max_trait_confidence",
                "单条特质置信度上限。留空用内置默认",
            ),
            ConfigField::optional(
                "max_total_confidence",
                "全部特质置信度总预算上限。留空用内置默认",
            ),
            ConfigField::optional("reflect_min_turns", "少于这么多轮不反思。留空用内置默认"),
            ConfigField::optional("reflect_max_candidates", "每次最多接受几条候选"),
            ConfigField::optional("reflect_max_turns_in_prompt", "提示词里最多放几轮对话"),
        ]
    }

    fn build(&self, cfg: &PluginConfig) -> crate::error::Result<PluginInstance> {
        // 从默认配置出发，只覆盖「写了」的项。
        //
        // 为什么不用 `unwrap_or(default)` 逐个写字面量：`GuardConfig::default()`
        // 里那五个值有各自的推导理由（见 `persona/guard.rs` 的注释），
        // 在这里重抄一遍等于把同一份知识维护两处，改一处忘另一处就会分叉。
        let mut guard_cfg = GuardConfig::default();
        if let Some(v) = cfg.optional_f32("min_confidence")? {
            guard_cfg.min_confidence = v;
        }
        if let Some(v) = cfg.optional_f32("max_trait_confidence")? {
            guard_cfg.max_trait_confidence = v;
        }
        if let Some(v) = cfg.optional_f32("max_total_confidence")? {
            guard_cfg.max_total_confidence = v;
        }

        // 反思器需要 LLM。这一步拿不到（配置里没有、上下文里也没有），
        // 所以**只给守卫**。这不是降级，是「纯守卫部署」这个合法形态。
        //
        // 要反思器的人走 `install_persona_with_llm`（装配方手里有 chat 时才建得出来）。
        let _ = cfg.optional_u64("reflect_min_turns")?;
        let _ = cfg.optional_u64("reflect_max_candidates")?;
        let _ = cfg.optional_u64("reflect_max_turns_in_prompt")?;

        Ok(PluginInstance::Persona(Arc::new(
            DefaultPersonaHook::guard_only(Guard::new(guard_cfg)),
        )))
    }
}

/// 造一个带反思器的人格钩子。
///
/// # 为什么不在插件 `build` 里做
///
/// 因为反思器需要一个 `Arc<dyn ChatBackend>`，而它来自**另一个插件**
/// （`llm-openai`）。插件之间不应该互相查找 —— 那会让加载顺序变成
/// 隐藏契约（「必须先加载 llm 再加载 persona」），而加载顺序
/// 取决于 `load_all` 的遍历次序，是个实现细节。
///
/// 正确做法：装配方先加载 chat，再把它传给这个函数。依赖关系显式、
/// 顺序在代码里看得见。
pub fn install_persona_with_llm(
    registry: &crate::plugin::PluginRegistry,
    chat: Arc<dyn ChatBackend>,
    guard_cfg: GuardConfig,
    reflect_cfg: ReflectConfig,
) -> crate::error::Result<()> {
    let hook = DefaultPersonaHook::with_llm(chat, Guard::new(guard_cfg), reflect_cfg);
    registry.install(
        Arc::new(PersonaDefaultPlugin),
        PluginInstance::Persona(Arc::new(hook)),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::llm::{LlmClient, Message};
    use async_trait::async_trait;

    /// 固定回一段合法 JSON 的 chat 后端。
    struct StubChat;

    #[async_trait]
    impl ChatBackend for StubChat {
        async fn complete(&self, _messages: &[Message]) -> crate::error::Result<String> {
            Ok(r#"{"traits":[]}"#.to_string())
        }
    }

    #[test]
    fn metadata_is_complete() {
        let p = PersonaDefaultPlugin;
        assert_eq!(p.id(), "persona-default");
        assert_eq!(p.capability(), PluginCapability::Persona);
        // 反思相关的三个配置项必须能被看到，否则运维不知道该调什么
        let keys: Vec<String> = p.config_schema().into_iter().map(|f| f.key).collect();
        assert!(keys.contains(&"reflect_max_candidates".to_string()));
    }

    #[test]
    fn build_gives_guard_only() {
        let inst = PersonaDefaultPlugin.build(&PluginConfig::new()).unwrap();
        let hook = inst.as_persona().expect("应该是 Persona 实例");
        assert!(hook.guard().is_some(), "守卫必须总是有");
        assert!(
            hook.reflector().is_none(),
            "没有 LLM 时不该凭空造反思器"
        );
        assert_eq!(hook.name(), "default");
    }

    #[test]
    fn guard_config_can_be_overridden() {
        let inst = PersonaDefaultPlugin
            .build(&PluginConfig::new().set("min_confidence", "0.42"))
            .unwrap();
        let hook = inst.as_persona().unwrap();
        let g = hook.guard().unwrap();
        assert!((g.config().min_confidence - 0.42).abs() < 1e-6);
    }

    #[test]
    fn bad_numeric_config_fails() {
        let err = PersonaDefaultPlugin
            .build(&PluginConfig::new().set("min_confidence", "高"))
            .unwrap_err();
        assert!(err.to_string().contains("min_confidence"), "{err}");
    }

    #[test]
    fn install_with_llm_adds_reflector() {
        let r = crate::plugin::PluginRegistry::new();
        install_persona_with_llm(
            &r,
            Arc::new(StubChat),
            GuardConfig::default(),
            ReflectConfig::default(),
        )
        .unwrap();

        let inst = r.first_of(PluginCapability::Persona).unwrap();
        let hook = inst.as_persona().unwrap();
        assert!(hook.guard().is_some());
        assert!(hook.reflector().is_some(), "装了 LLM 就该有反思器");
    }

    #[test]
    fn reflector_shares_the_same_guard_config() {
        // 关键不变量：反思器内部用的守卫，配置必须与 hook 暴露的一致。
        // 不一致会造成「反思器认为可以、守卫拒绝」的诡异现象。
        let r = crate::plugin::PluginRegistry::new();
        let mut gc = GuardConfig::default();
        gc.min_confidence = 0.33;
        install_persona_with_llm(&r, Arc::new(StubChat), gc, ReflectConfig::default()).unwrap();

        let hook = r
            .first_of(PluginCapability::Persona)
            .unwrap()
            .as_persona()
            .unwrap();
        let outer = hook.guard().unwrap();
        let inner = hook.reflector().unwrap();
        assert!((outer.config().min_confidence - 0.33).abs() < 1e-6);
        assert!(
            (inner.guard().config().min_confidence - 0.33).abs() < 1e-6,
            "反思器内部的守卫配置必须与外部一致"
        );
    }

    #[test]
    fn llm_client_implements_chat_backend() {
        // 这条是兼容性契约：`LlmClient` 必须仍然能当 `ChatBackend` 用。
        // 如果将来有人给 `LlmClient` 换成别的 chat 抽象，这条会红。
        fn assert_impl(_: Arc<dyn ChatBackend>) {}
        let c = LlmClient::new("http://127.0.0.1:1/v1", "k", "m").unwrap();
        assert_impl(Arc::new(c));
    }
}

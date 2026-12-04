//! 内置插件：把已有的实现包成插件，**不改任何现有行为**。
//!
//! # 这一层干什么，不干什么
//!
//! | 做 | 不做 |
//! |---|---|
//! | 实现 [`BrainPlugin`]（元数据 + `build`） | 重新实现后端逻辑 |
//! | 把 [`PluginConfig`] 解析成现有类型的构造参数 | 改现有类型的签名 |
//! | 交回 [`PluginInstance`] | 决定「用哪个插件」（那是装配方的事） |
//!
//! 每个壳都很薄（50–150 行），因为真正的代码在 `llm/` `audio/` `memory/`
//! `persona/` `team/` `tools_exec.rs` 里，**一行都不动**。
//! 这是「把现有实现注册成插件」而不是「重写现有实现」的具体含义。
//!
//! # 为什么 `with_builtins` 是自由函数而不是 `PluginRegistry` 的方法
//!
//! 规格里写的是 `PluginRegistry::with_builtins()`。但那要求
//! `plugin/registry.rs` 引 `builtin::` —— **抽象层反向依赖适配层**，
//! 分层就白做了：`plugin/` 一旦 `use crate::builtin::...`，
//! 换掉整套内置插件就得改 `plugin/`。
//!
//! 折中做法：[`registry_with_builtins`] 是自由函数，
//! 同时在本模块里写 `impl PluginRegistry { pub fn with_builtins() }` ——
//! Rust 允许在同一 crate 内跨模块 `impl`。于是**调用方看到的 API
//! 与规格完全一致**（`PluginRegistry::with_builtins()`），
//! 而依赖方向仍然是 `builtin → plugin`，单向。

pub mod audio;
pub mod llm_openai;
pub mod persona;
pub mod recall;
pub mod team;
pub mod tools;

use std::sync::Arc;

use crate::plugin::{BrainPlugin, PluginRegistry};

/// 全部内置插件（按 id 字典序，便于 doctor 稳定输出）。
///
/// 为什么返回 `Vec<Arc<dyn BrainPlugin>>` 而不是直接注册：
/// 测试要能单独拿到某个插件验证它的元数据（`config_schema` 是否完整），
/// 直接注册会让「注册」和「构造」耦合在一起，测不了前者。
pub fn builtin_plugins() -> Vec<Arc<dyn BrainPlugin>> {
    vec![
        // Audio
        Arc::new(audio::AudioLocalPlugin),
        Arc::new(audio::AudioOpenAiPlugin),
        // ChatProvider
        Arc::new(llm_openai::LlmOpenAiPlugin),
        // Persona
        Arc::new(persona::PersonaDefaultPlugin),
        // Recall
        Arc::new(recall::RecallKeywordPlugin),
        Arc::new(recall::RecallVectorPlugin),
        // Team
        Arc::new(team::TeamDefaultPlugin),
        // Tools
        Arc::new(tools::ToolsBuiltinPlugin),
    ]
}

/// 注册全部内置插件到一个新注册表。
///
/// 只注册、**不加载**：加载需要配置，而配置是装配方的知识。
/// 分开之后，`doctor` 可以在没有任何配置的情况下列出「有哪些插件可用」。
pub fn registry_with_builtins() -> PluginRegistry {
    let registry = PluginRegistry::new();
    register_all(&registry);
    registry
}

/// 把全部内置插件注册进给定注册表。
///
/// 用于「先注册内置、再注册自定义」的装配流程：后注册的同 id 会覆盖，
/// 所以部署方可以用它自己的 `llm-openai` 实现顶掉内置的。
pub fn register_all(registry: &PluginRegistry) {
    for plugin in builtin_plugins() {
        registry.register(plugin);
    }
}

impl PluginRegistry {
    /// 规格要求的入口：内置插件全注册。
    ///
    /// 见模块文档末尾关于「为什么这个 `impl` 写在 `builtin/` 而不是
    /// `plugin/registry.rs`」的说明 —— 一句话：保持依赖单向。
    pub fn with_builtins() -> Self {
        registry_with_builtins()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::plugin::PluginCapability;
    use std::collections::HashSet;

    #[test]
    fn all_builtins_register() {
        let r = registry_with_builtins();
        // 8 个内置插件：llm×1 + recall×2 + audio×2 + tools×1 + persona×1 + team×1
        assert_eq!(r.len(), 8);
        for id in [
            "llm-openai",
            "recall-keyword",
            "recall-vector",
            "audio-openai",
            "audio-local",
            "tools-builtin",
            "persona-default",
            "team-default",
        ] {
            assert!(r.contains(id), "缺少内置插件 `{id}`");
        }
    }

    #[test]
    fn builtins_cover_every_capability() {
        // 规格硬要求：6 种能力各有至少一个实现。
        // 这条测试是「加了新能力但忘了加实现」的守门人。
        let r = registry_with_builtins();
        let covered: HashSet<PluginCapability> =
            r.list().iter().map(|i| i.capability).collect();
        for cap in PluginCapability::all() {
            assert!(covered.contains(cap), "能力 `{cap}` 没有任何内置实现");
        }
        assert_eq!(covered.len(), 6);
    }

    #[test]
    fn ids_are_unique() {
        // 重复 id 会静默覆盖 —— 那会让 `builtins_cover_every_capability`
        // 因为「少了一个插件」而变红，但真正的原因很难看出来。
        let mut seen = HashSet::new();
        for p in builtin_plugins() {
            assert!(seen.insert(p.id().to_string()), "重复的插件 id: {}", p.id());
        }
    }

    #[test]
    fn every_plugin_declares_required_config_matching_its_needs() {
        // 声明了必填项的插件，`build` 里必须真的用上它们 ——
        // 这条测不了「用没用」，但能测「声明是否为空」这种低级遗漏：
        // 一个需要 api_key 的插件如果 `config_schema()` 返回空，
        // 注册表就没法在加载前拦住它，错误会推迟到第一次请求。
        let ps = builtin_plugins();
        let llm = ps.iter().find(|p| p.id() == "llm-openai").unwrap();
        let schema = llm.config_schema();
        let keys: Vec<&str> = schema.iter().map(|f| f.key.as_str()).collect();
        assert!(keys.contains(&"base_url"), "llm-openai 必须声明 base_url");
        assert!(keys.contains(&"model"), "llm-openai 必须声明 model");
        // api_key 是敏感项，必须标出来否则 doctor 会明文回显
        let api = schema
            .iter()
            .find(|f| f.key == "api_key")
            .expect("llm-openai 必须声明 api_key");
        assert!(api.secret, "api_key 必须标记 secret，否则 doctor 会明文显示");
    }

    #[test]
    fn with_builtins_is_reachable_as_registry_method() {
        // 规格要求的 API 形态：`PluginRegistry::with_builtins()`
        let r = PluginRegistry::with_builtins();
        assert_eq!(r.len(), 8);
    }

    #[test]
    fn register_all_is_idempotent() {
        let r = PluginRegistry::new();
        register_all(&r);
        let first = r.len();
        register_all(&r);
        assert_eq!(r.len(), first, "重复注册同一批不该让数量翻倍");
    }
}

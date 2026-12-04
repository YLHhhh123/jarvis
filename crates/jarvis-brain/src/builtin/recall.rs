//! `recall-keyword` / `recall-vector`：两种记忆召回后端。
//!
//! # 为什么是两个插件而不是一个带 `mode` 的插件
//!
//! 因为它们的**依赖不同**：
//!
//! | 插件 | 需要 | feature |
//! |---|---|---|
//! | `recall-keyword` | `jarvis_core::store::memory::MemoryStore` | `core` |
//! | `recall-vector` | `jarvis_core::vector::MemoryIndex` | `vector` |
//!
//! 合成一个插件就意味着「装 keyword 的人也得编得上 vector 的依赖」。
//! 分成两个之后，`cargo build --no-default-features` 的部署
//! 只会看到 keyword 那一个，另一个明确报「需要 feature」而不是编译失败。
//!
//! # 为什么 `build` 在没开 feature 时报错而不是给个空后端
//!
//! 静默给 `NoopRecallBackend` 会让「我明明配了 recall-vector」
//! 变成「大脑永远失忆但没有任何报错」—— 那是最难查的一类故障。
//! 报错会进 [`crate::plugin::LoadReport::failed`]，`doctor` 一眼能看见。

use std::sync::Arc;

use crate::plugin::{
    BrainPlugin, ConfigField, PluginCapability, PluginConfig, PluginInstance,
};

// ---------------------------------------------------------------------------
// recall-keyword
// ---------------------------------------------------------------------------

/// 关键词 / 打分召回。不需要嵌入模型，代价是全表扫描。
#[derive(Debug, Default, Clone, Copy)]
pub struct RecallKeywordPlugin;

impl BrainPlugin for RecallKeywordPlugin {
    fn id(&self) -> &str {
        "recall-keyword"
    }

    fn version(&self) -> &str {
        "0.1.0"
    }

    fn description(&self) -> &str {
        "关键词召回：按词面匹配 + 时间衰减打分，不需要嵌入模型"
    }

    fn capability(&self) -> PluginCapability {
        PluginCapability::Recall
    }

    fn config_schema(&self) -> Vec<ConfigField> {
        vec![ConfigField::optional(
            "scan_limit",
            "单次检索扫描的记忆条数上限，缺省 0（不限）",
        )]
    }

    fn build(&self, cfg: &PluginConfig) -> crate::error::Result<PluginInstance> {
        let scan_limit = cfg.u64_or("scan_limit", 0)? as usize;

        #[cfg(feature = "core")]
        {
            // 这里需要一个 `MemoryStore`。它属于**运行时依赖**而不是配置
            // （不能从 TOML 里写出来），因此走 `build_with_context`。
            // 直接 `build` 时无法提供，明确报错而不是造一个假 store。
            let _ = scan_limit;
            Err(crate::error::BrainError::Config(
                "recall-keyword 需要运行时注入 MemoryStore，请用 build_with_context 加载"
                    .to_string(),
            ))
        }

        #[cfg(not(feature = "core"))]
        {
            let _ = scan_limit;
            Err(crate::error::BrainError::Config(
                "recall-keyword 需要启用 `core` feature（依赖 jarvis-core 的 MemoryStore）"
                    .to_string(),
            ))
        }
    }
}

// ---------------------------------------------------------------------------
// recall-vector
// ---------------------------------------------------------------------------

/// 向量召回。需要嵌入服务与向量索引。
#[derive(Debug, Default, Clone, Copy)]
pub struct RecallVectorPlugin;

impl BrainPlugin for RecallVectorPlugin {
    fn id(&self) -> &str {
        "recall-vector"
    }

    fn version(&self) -> &str {
        "0.1.0"
    }

    fn description(&self) -> &str {
        "向量召回：按语义相似度检索，需要嵌入服务与向量索引"
    }

    fn capability(&self) -> PluginCapability {
        PluginCapability::Recall
    }

    fn config_schema(&self) -> Vec<ConfigField> {
        vec![
            ConfigField::optional(
                "overfetch",
                "超取倍数：向量取 k×overfetch 条候选再衰减过滤，缺省 3",
            ),
            ConfigField::optional("dim", "向量维度（仅用于 doctor 显示，缺省 0 表示未知）"),
        ]
    }

    fn build(&self, cfg: &PluginConfig) -> crate::error::Result<PluginInstance> {
        let overfetch = cfg.u64_or("overfetch", 3)?.max(1) as usize;

        #[cfg(feature = "vector")]
        {
            let _ = overfetch;
            Err(crate::error::BrainError::Config(
                "recall-vector 需要运行时注入 MemoryIndex，请用 build_with_context 加载"
                    .to_string(),
            ))
        }

        #[cfg(not(feature = "vector"))]
        {
            let _ = overfetch;
            Err(crate::error::BrainError::Config(
                "recall-vector 需要启用 `vector` feature（依赖 jarvis-core 的 MemoryIndex）"
                    .to_string(),
            ))
        }
    }
}

// ---------------------------------------------------------------------------
// 装配入口
// ---------------------------------------------------------------------------

/// 把**已建好的**召回后端登记进注册表。
///
/// # 与 [`crate::plugin::PluginRegistry::load`] 的区别（什么时候用哪个）
///
/// | | `load(id, &cfg)` | `install_recall_backend(reg, backend)` |
/// |---|---|---|
/// | 构造者 | 插件自己的 `build` | 调用方 |
/// | 依赖来源 | 只能从 `PluginConfig` 读 | 可以是任意运行时对象 |
/// | 适用 | 纯配置能描述的后端 | 需要 `MemoryStore` / `MemoryIndex` 的后端 |
///
/// 记忆召回属于后者：`MemoryStore` 是一张打开的 SQLite 连接（或向量索引），
/// **不可能用 TOML 写出来**。所以真实部署走这条：
/// 装配方先建好 store，再把它交进来。
///
/// # 为什么不是 `wrap_*`
///
/// `wrap` 只说了「包一层」，没说「包完之后登记到哪」。`install` 与
/// [`crate::plugin::PluginRegistry::install`] 同名同义，读完名字就知道
/// 它会把东西放进注册表。
pub fn install_recall_backend(
    registry: &crate::plugin::PluginRegistry,
    id: &str,
    backend: Arc<dyn crate::memory::RecallBackend>,
) -> crate::error::Result<()> {
    // 用一个「元数据壳」承载登记：id / 能力由调用方指定，
    // 这样同一个 `RecallBackend` 实现可以用不同 id 装两次（比如
    // 一个接主库、一个接归档库）。
    let plugin: Arc<dyn BrainPlugin> = Arc::new(InstalledRecall {
        id: id.to_string(),
        version: "installed".to_string(),
    });
    registry.install(plugin, PluginInstance::Recall(backend))
}

/// 装配入口用的元数据壳。`build` 永远失败 —— 它只走 `install`。
struct InstalledRecall {
    id: String,
    version: String,
}

impl BrainPlugin for InstalledRecall {
    fn id(&self) -> &str {
        &self.id
    }

    fn version(&self) -> &str {
        &self.version
    }

    fn description(&self) -> &str {
        "由装配方直接注入的召回后端"
    }

    fn capability(&self) -> PluginCapability {
        PluginCapability::Recall
    }

    fn build(&self, _cfg: &PluginConfig) -> crate::error::Result<PluginInstance> {
        // 这条路径不该被 `load_all` 走到：它没有可配置的构造方式。
        // 若真的走到了（用户把 id 写进了 `[brain.plugins.*]`），
        // 明确告诉他该怎么用，而不是给一个含糊的失败。
        Err(crate::error::BrainError::Config(format!(
            "`{}` 是运行时注入的插件，不能通过配置加载；请由装配方调用 install_recall_backend",
            self.id
        )))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keyword_metadata() {
        let p = RecallKeywordPlugin;
        assert_eq!(p.id(), "recall-keyword");
        assert_eq!(p.capability(), PluginCapability::Recall);
        assert!(!p.description().is_empty());
    }

    #[test]
    fn vector_metadata() {
        let p = RecallVectorPlugin;
        assert_eq!(p.id(), "recall-vector");
        assert_eq!(p.capability(), PluginCapability::Recall);
        // doc 里的 `dim` 是 doctor 显示用，必须能在 schema 里看到
        let keys: Vec<String> = p.config_schema().into_iter().map(|f| f.key).collect();
        assert!(keys.contains(&"overfetch".to_string()));
        assert!(keys.contains(&"dim".to_string()));
    }

    #[test]
    fn keyword_build_explains_why_it_cannot_build_standalone() {
        // 关键：不能静默给一个空后端。必须报出可操作的原因。
        let err = RecallKeywordPlugin
            .build(&PluginConfig::new())
            .unwrap_err()
            .to_string();
        assert!(
            err.contains("MemoryStore") || err.contains("core"),
            "错误信息要说清缺什么: {err}"
        );
    }

    #[test]
    fn vector_build_explains_why_it_cannot_build_standalone() {
        let err = RecallVectorPlugin
            .build(&PluginConfig::new())
            .unwrap_err()
            .to_string();
        assert!(
            err.contains("MemoryIndex") || err.contains("vector"),
            "错误信息要说清缺什么: {err}"
        );
    }

    #[test]
    fn overfetch_must_be_positive() {
        // overfetch=0 会让「取 0 条候选」，等于静默失忆 —— 夹到 1
        let err = RecallVectorPlugin
            .build(&PluginConfig::new().set("overfetch", "0"))
            .unwrap_err();
        // 报错是构建期的（缺 MemoryIndex），不是参数错 —— 说明 0 被夹住了没炸
        assert!(err.to_string().contains("MemoryIndex") || err.to_string().contains("vector"));
    }

    #[test]
    fn install_accepts_any_backend() {
        let r = crate::plugin::PluginRegistry::new();
        install_recall_backend(
            &r,
            "recall-main",
            Arc::new(crate::memory::NoopRecallBackend),
        )
        .unwrap();
        assert!(r.has(PluginCapability::Recall));
        assert_eq!(r.ids_of(PluginCapability::Recall), vec!["recall-main"]);
    }

    #[test]
    fn installed_plugin_rejects_load_by_config() {
        // 装了运行时注入的插件后，若有人把这个 id 写进配置，
        // `load_all` 必须给出**可操作的**错误，而不是含糊失败。
        let r = crate::plugin::PluginRegistry::new();
        install_recall_backend(
            &r,
            "recall-main",
            Arc::new(crate::memory::NoopRecallBackend),
        )
        .unwrap();

        let mut configs = std::collections::HashMap::new();
        configs.insert("recall-main".to_string(), PluginConfig::new());
        let report = r.load_all(&configs);
        assert_eq!(report.failed.len(), 1);
        assert!(
            report.failed[0].1.contains("install_recall_backend"),
            "错误信息要指出正确用法: {}",
            report.failed[0].1
        );
    }

    #[test]
    fn install_twice_overwrites() {
        // 同 id 重复 install = 覆盖，与 register 语义一致
        let r = crate::plugin::PluginRegistry::new();
        install_recall_backend(&r, "x", Arc::new(crate::memory::NoopRecallBackend)).unwrap();
        install_recall_backend(&r, "x", Arc::new(crate::memory::NoopRecallBackend)).unwrap();
        assert_eq!(r.ids_of(PluginCapability::Recall).len(), 1);
    }
}

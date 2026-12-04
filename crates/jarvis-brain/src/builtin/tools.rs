//! `tools-builtin`：内置工具集（注册表 + 内部执行器）。
//!
//! # 为什么注册表和执行器在同一个插件里但分别可取
//!
//! 因为它们是两种不同的东西：
//!
//! - **注册表**决定「提示词里声明哪些工具」—— 它影响模型**想什么**
//! - **执行器**决定「Internal 类调用真的执行还是交给执行部」—— 它影响**做什么**
//!
//! 可以只要前者：先观察模型会不会正确选择工具，但不让它真写记忆。
//! 这个组合是合法的（见 `Orchestrator::with_tools` 的文档），
//! 所以 `ToolProvider` 把两者拆成两个方法。
//!
//! # 为什么执行器默认是空的
//!
//! `ToolDispatcher::new()` 是空表，此时所有 `Internal` 调用都拿不到认领者，
//! 退回「交给执行部」的老语义 —— 与「内部工具还没实现」时行为**完全一致**。
//! 这条默认值是刻意的：链式可选字段不该改变任何现有部署的语义。

use std::sync::Arc;

use crate::plugin::{BrainPlugin, ConfigField, PluginCapability, PluginConfig, PluginInstance};
use crate::plugin::ToolProvider;
use crate::tools::ToolRegistry;
use crate::tools_exec::ToolDispatcher;

/// 内置工具提供者。
#[derive(Debug, Clone, Default)]
pub struct BuiltinToolProvider {
    registry: ToolRegistry,
    dispatcher: ToolDispatcher,
}

impl BuiltinToolProvider {
    /// 只有注册表、没有执行器。
    pub fn registry_only(registry: ToolRegistry) -> Self {
        Self {
            registry,
            dispatcher: ToolDispatcher::new(),
        }
    }

    /// 注册表 + 执行器。
    pub fn new(registry: ToolRegistry, dispatcher: ToolDispatcher) -> Self {
        Self {
            registry,
            dispatcher,
        }
    }

    /// 标准内置工具集（`run_command` / `search_memory` / `remember` / `fetch_url`）。
    pub fn with_standard_tools() -> Self {
        Self::registry_only(ToolRegistry::with_builtins())
    }
}

impl ToolProvider for BuiltinToolProvider {
    fn registry(&self) -> ToolRegistry {
        self.registry.clone()
    }

    fn dispatcher(&self) -> ToolDispatcher {
        self.dispatcher.clone()
    }

    fn name(&self) -> &str {
        "builtin"
    }
}

/// 插件壳。
#[derive(Debug, Default, Clone, Copy)]
pub struct ToolsBuiltinPlugin;

impl BrainPlugin for ToolsBuiltinPlugin {
    fn id(&self) -> &str {
        "tools-builtin"
    }

    fn version(&self) -> &str {
        "0.1.0"
    }

    fn description(&self) -> &str {
        "内置工具集：run_command / search_memory / remember / fetch_url"
    }

    fn capability(&self) -> PluginCapability {
        PluginCapability::Tools
    }

    fn config_schema(&self) -> Vec<ConfigField> {
        vec![
            ConfigField::optional(
                "include_delegate",
                "是否加入 delegate_task 工具。true 表示这是团队部署；缺省 false",
            ),
            ConfigField::optional(
                "allow",
                "内部工具白名单，逗号分隔。留空 = 不限制",
            ),
        ]
    }

    fn build(&self, cfg: &PluginConfig) -> crate::error::Result<PluginInstance> {
        // 从标准工具集出发
        let mut registry = ToolRegistry::with_builtins();

        // `delegate_task` 的存在与否**改变系统拓扑**：
        // 它出现 = 这是一个团队，不出现 = 单体大脑。
        // 所以由配置显式决定，而不是默认带上（否则模型会调用一个
        // 没人在听的工具）。
        if cfg.bool_or("include_delegate", false)? {
            registry.register(ToolRegistry::delegate_task_spec());
        }

        let dispatcher = ToolDispatcher::new();

        // 白名单：给了就过滤，没给就不限制。
        //
        // `filtered` 返回一个新的 dispatcher 而不是改原来的 ——
        // 那是既有 API 的语义（克隆出来的分发器可以各自白名单不同），
        // 这里只是照用。
        let allow = cfg.list_or("allow", ',');
        let dispatcher = if allow.is_empty() {
            dispatcher
        } else {
            dispatcher.filtered(&allow)
        };

        Ok(PluginInstance::Tools(Arc::new(BuiltinToolProvider::new(
            registry, dispatcher,
        ))))
    }
}

/// 把**已建好的**注册表 + 执行器登记进注册表。
///
/// 与 [`crate::plugin::PluginRegistry::load`] 的区别：`load` 只能从配置
/// 构造出「标准工具集 + 空执行器」；这里由调用方交出运行时对象 ——
/// 真实部署的 `ToolDispatcher` 往往已经挂了 `MemoryToolHandler`
/// （需要 `MemoryAccess` 实现），那不是 `build(&cfg)` 造得出来的。
pub fn install_tools(
    registry: &crate::plugin::PluginRegistry,
    id: &str,
    tools: ToolRegistry,
    dispatcher: ToolDispatcher,
) -> crate::error::Result<()> {
    let plugin: Arc<dyn BrainPlugin> = Arc::new(InstalledTools {
        id: id.to_string(),
    });
    registry.install(
        plugin,
        PluginInstance::Tools(Arc::new(BuiltinToolProvider::new(tools, dispatcher))),
    )
}

/// 装配入口用的元数据壳。`build` 永远失败 —— 它只走 `install`。
struct InstalledTools {
    id: String,
}

impl BrainPlugin for InstalledTools {
    fn id(&self) -> &str {
        &self.id
    }
    fn version(&self) -> &str {
        "installed"
    }
    fn description(&self) -> &str {
        "由装配方直接注入的工具集"
    }
    fn capability(&self) -> PluginCapability {
        PluginCapability::Tools
    }
    fn build(&self, _cfg: &PluginConfig) -> crate::error::Result<PluginInstance> {
        Err(crate::error::BrainError::Config(format!(
            "`{}` 是运行时注入的插件，不能通过配置加载；请由装配方调用 install_tools",
            self.id
        )))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn metadata_is_complete() {
        let p = ToolsBuiltinPlugin;
        assert_eq!(p.id(), "tools-builtin");
        assert_eq!(p.capability(), PluginCapability::Tools);
        let keys: Vec<String> = p.config_schema().into_iter().map(|f| f.key).collect();
        assert!(keys.contains(&"include_delegate".to_string()));
    }

    #[test]
    fn build_gives_standard_tools() {
        let inst = ToolsBuiltinPlugin.build(&PluginConfig::new()).unwrap();
        let tp = inst.as_tools().unwrap();
        let reg = tp.registry();
        assert!(reg.get("run_command").is_some());
        assert!(reg.get("search_memory").is_some());
        assert!(reg.get("remember").is_some());
        assert!(reg.get("fetch_url").is_some());
        // 默认不带宽 delegate_task —— 单体大脑不该看到这个工具名
        assert!(
            reg.get(crate::team::DELEGATE_TOOL).is_none(),
            "默认不该带委派工具"
        );
    }

    #[test]
    fn delegate_tool_is_opt_in() {
        let inst = ToolsBuiltinPlugin
            .build(&PluginConfig::new().set("include_delegate", "true"))
            .unwrap();
        let reg = inst.as_tools().unwrap().registry();
        assert!(reg.get(crate::team::DELEGATE_TOOL).is_some());
    }

    #[test]
    fn dispatcher_starts_empty() {
        // 空执行器 = 所有 Internal 调用退回「交给执行部」的老语义。
        // 这条默认值必须保持，否则「不配也变行为」。
        let inst = ToolsBuiltinPlugin.build(&PluginConfig::new()).unwrap();
        let tp = inst.as_tools().unwrap();
        assert!(tp.dispatcher().is_empty());
    }

    #[test]
    fn allowlist_filters_dispatcher() {
        let inst = ToolsBuiltinPlugin
            .build(&PluginConfig::new().set("allow", "search_memory,remember"))
            .unwrap();
        let d = inst.as_tools().unwrap().dispatcher();
        assert_eq!(
            d.allowlist().map(|a| a.to_vec()),
            Some(vec!["search_memory".to_string(), "remember".to_string()])
        );
    }

    #[test]
    fn install_tools_accepts_prebuilt() {
        let r = crate::plugin::PluginRegistry::new();
        let reg = ToolRegistry::with_builtins();
        let d = ToolDispatcher::new();
        install_tools(&r, "tools-main", reg, d).unwrap();
        assert!(r.has(PluginCapability::Tools));
        let inst = r.first_of(PluginCapability::Tools).unwrap();
        assert!(inst.as_tools().unwrap().registry().get("run_command").is_some());
    }

    #[test]
    fn bad_bool_config_fails() {
        let err = ToolsBuiltinPlugin
            .build(&PluginConfig::new().set("include_delegate", "也许"))
            .unwrap_err();
        assert!(err.to_string().contains("include_delegate"), "{err}");
    }
}

//! `team-default`：默认多智能体团队。
//!
//! # 为什么只交原料，不交 `Supervisor`
//!
//! `Supervisor::new` 需要一个 `Arc<Orchestrator>`，而 `Orchestrator`
//! 又要从注册表构建（`from_registry`）。如果这个插件直接返回
//! `Supervisor`，依赖环就闭死了：
//!
//! ```text
//! 注册表 → team 插件 → Supervisor → Orchestrator → 注册表
//! ```
//!
//! 所以插件只交三样**原料**：是否启用、委派上限、智能体注册表。
//! 装配方在编排器建好之后再组装 `Supervisor` —— 顺序在代码里显式可见，
//! 而不是藏在一个「插件加载顺序」的隐式契约里。
//!
//! # 为什么 `enabled` 默认是 false
//!
//! 「不配就是关」是整次改造的向后兼容基石。没有 `[team]` 节的部署
//! 升级后行为必须逐字不变 —— 团队能力会让提示词多出一整段
//! 「【可用智能体】」，模型的分诊行为随之改变。

use std::sync::Arc;

use crate::plugin::{BrainPlugin, ConfigField, PluginCapability, PluginConfig, PluginInstance};
use crate::plugin::TeamCoordinator;
use crate::team::{builtin_agent_specs, AgentRegistry};

/// 默认团队协调者。
#[derive(Debug, Clone)]
pub struct DefaultTeamCoordinator {
    enabled: bool,
    max_delegations: usize,
    agents: AgentRegistry,
}

impl DefaultTeamCoordinator {
    /// 不启用（返回一个空壳，`agents()` 为 `None`）。
    pub fn disabled() -> Self {
        Self {
            enabled: false,
            max_delegations: 0,
            agents: AgentRegistry::new(),
        }
    }

    /// 启用，用全部内置智能体。
    pub fn enabled(max_delegations: usize) -> Self {
        let agents = AgentRegistry::new();
        for spec in builtin_agent_specs() {
            agents.register(spec);
        }
        Self {
            enabled: true,
            max_delegations,
            agents,
        }
    }
}

impl TeamCoordinator for DefaultTeamCoordinator {
    fn name(&self) -> &str {
        "default"
    }

    fn enabled(&self) -> bool {
        // 与 `TeamSection::active()` 同一条判据：开了 **且** 委派上限 > 0。
        // `max_delegations = 0` 时团队永远无法委派，挂上它只会让提示词
        // 多一段噪音并浪费一次工具选择的注意力 —— 所以按「没开」处理。
        self.enabled && self.max_delegations > 0
    }

    fn max_delegations(&self) -> usize {
        self.max_delegations
    }

    fn agents(&self) -> Option<AgentRegistry> {
        if self.enabled() {
            Some(self.agents.clone())
        } else {
            None
        }
    }
}

/// 插件壳。
#[derive(Debug, Default, Clone, Copy)]
pub struct TeamDefaultPlugin;

impl BrainPlugin for TeamDefaultPlugin {
    fn id(&self) -> &str {
        "team-default"
    }

    fn version(&self) -> &str {
        "0.1.0"
    }

    fn description(&self) -> &str {
        "默认多智能体团队（coder / researcher / ops），缺省关闭"
    }

    fn capability(&self) -> PluginCapability {
        PluginCapability::Team
    }

    fn config_schema(&self) -> Vec<ConfigField> {
        vec![
            ConfigField::optional("enabled", "是否启用团队能力；缺省 false"),
            ConfigField::optional("max_delegations", "单轮最多委派几次；缺省 3"),
            ConfigField::optional(
                "agents",
                "要启用的智能体 id，逗号分隔；留空 = 全部内置",
            ),
        ]
    }

    fn build(&self, cfg: &PluginConfig) -> crate::error::Result<PluginInstance> {
        // 缺省关闭。这条默认值不能用「配置节是否存在」来推断，
        // 因为 `build` 只看到 `PluginConfig`，看不到「节在不在」。
        let enabled = cfg.bool_or("enabled", false)?;
        if !enabled {
            return Ok(PluginInstance::Team(Arc::new(
                DefaultTeamCoordinator::disabled(),
            )));
        }

        let max_delegations = cfg.u64_or("max_delegations", 3)? as usize;

        // 只启用指定的智能体；留空 = 全部内置。
        //
        // 注意这里用**白名单**而不是黑名单：一个拼错的 agent id
        // 在白名单下等于「这个智能体不启用」，行为可预测；
        // 在黑名单下等于「没匹配上，全部启用」，与意图相反。
        let wanted = cfg.list_or("agents", ',');
        let agents = AgentRegistry::new();
        let mut registered = 0usize;
        for spec in builtin_agent_specs() {
            let keep = wanted.is_empty() || wanted.iter().any(|w| w == &spec.id);
            if keep {
                agents.register(spec);
                registered += 1;
            }
        }

        if registered == 0 {
            return Err(crate::error::BrainError::Config(format!(
                "team-default 启用了但没有任何智能体（agents = {:?}，内置只有 coder/researcher/ops）",
                wanted
            )));
        }

        Ok(PluginInstance::Team(Arc::new(DefaultTeamCoordinator {
            enabled: true,
            max_delegations,
            agents,
        })))
    }
}

/// 把**已建好的**智能体注册表登记进注册表。
///
/// 与 [`crate::plugin::PluginRegistry::load`] 的区别：`load` 只能从配置
/// 造出「内置智能体 + 逐项覆盖」；这里由调用方交出运行时对象 ——
/// 比如一个已经按 `[team.agents.*]` 应用过覆盖、
/// 甚至动态增删过智能体的 `AgentRegistry`。
pub fn install_team(
    registry: &crate::plugin::PluginRegistry,
    id: &str,
    agents: AgentRegistry,
    max_delegations: usize,
) -> crate::error::Result<()> {
    let plugin: Arc<dyn BrainPlugin> = Arc::new(InstalledTeam {
        id: id.to_string(),
    });
    registry.install(
        plugin,
        PluginInstance::Team(Arc::new(DefaultTeamCoordinator {
            enabled: true,
            max_delegations,
            agents,
        })),
    )
}

/// 装配入口用的元数据壳。`build` 永远失败 —— 它只走 `install`。
struct InstalledTeam {
    id: String,
}

impl BrainPlugin for InstalledTeam {
    fn id(&self) -> &str {
        &self.id
    }
    fn version(&self) -> &str {
        "installed"
    }
    fn description(&self) -> &str {
        "由装配方直接注入的智能体注册表"
    }
    fn capability(&self) -> PluginCapability {
        PluginCapability::Team
    }
    fn build(&self, _cfg: &PluginConfig) -> crate::error::Result<PluginInstance> {
        Err(crate::error::BrainError::Config(format!(
            "`{}` 是运行时注入的插件，不能通过配置加载；请由装配方调用 install_team",
            self.id
        )))
    }
}

/// 单个智能体的运行参数覆盖。
///
/// # 为什么这里自己定义一份而不是用 `crates/jarvis` 的 `AgentOverride`
///
/// 因为依赖方向必须是 `jarvis → jarvis-brain`，不能反过来。
/// `AgentOverride` 是**配置文件的形状**（属于 `jarvis` crate），
/// 而这里是**决策部的配置面**。两者字段相同但归属不同 ——
/// 若让 `jarvis-brain` 去引用 `jarvis` 的类型，就成了循环依赖。
///
/// 转换成本是一行：`jarvis` 侧把 `AgentOverride` 摊成这三个字段传进来。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct AgentTuning {
    /// 是否启用。`false` = 从注册表里摘掉。
    pub enabled: bool,
    /// 最多干几轮。`None` = 保持内置默认。
    pub max_turns: Option<usize>,
    /// 单次任务超时秒数。`None` = 保持内置默认。
    pub timeout_seconds: Option<u64>,
}

impl AgentTuning {
    /// 启用 + 不改参数。
    pub fn keep() -> Self {
        Self {
            enabled: true,
            ..Default::default()
        }
    }

    /// 摘掉这个智能体。
    pub fn disable() -> Self {
        Self {
            enabled: false,
            ..Default::default()
        }
    }
}

/// 应用逐智能体覆盖。
///
/// `overrides` 的键是智能体 id（`coder` / `researcher` / `ops`）。
/// 表里出现未知 id 会被**忽略** —— 不创建新智能体（自定义智能体要人写
/// `system_prompt` 与 `description`，那不该是配置文件的职责）。
pub fn apply_overrides(
    agents: &AgentRegistry,
    overrides: &std::collections::BTreeMap<String, AgentTuning>,
) {
    for spec in builtin_agent_specs() {
        let Some(ov) = overrides.get(&spec.id) else {
            continue;
        };
        if !ov.enabled {
            agents.unregister(&spec.id);
            continue;
        }
        // 覆盖运行参数（不改描述与 prompt）
        let mut updated = spec.clone();
        if let Some(t) = ov.max_turns {
            updated.max_turns = t;
        }
        if let Some(secs) = ov.timeout_seconds {
            updated.timeout = std::time::Duration::from_secs(secs);
        }
        agents.register(updated);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn metadata() {
        let p = TeamDefaultPlugin;
        assert_eq!(p.id(), "team-default");
        assert_eq!(p.capability(), PluginCapability::Team);
        let keys: Vec<String> = p.config_schema().into_iter().map(|f| f.key).collect();
        assert!(keys.contains(&"enabled".to_string()));
        assert!(keys.contains(&"max_delegations".to_string()));
    }

    #[test]
    fn defaults_to_disabled() {
        // 向后兼容基石：不配 = 关
        let inst = TeamDefaultPlugin.build(&PluginConfig::new()).unwrap();
        let t = inst.as_team().unwrap();
        assert!(!t.enabled(), "缺省必须关闭");
        assert!(t.agents().is_none());
    }

    #[test]
    fn enabled_gives_all_builtin_agents() {
        let inst = TeamDefaultPlugin
            .build(&PluginConfig::new().set("enabled", "true"))
            .unwrap();
        let t = inst.as_team().unwrap();
        assert!(t.enabled());
        let agents = t.agents().unwrap();
        let ids: Vec<String> = agents.list().into_iter().map(|a| a.id).collect();
        assert!(ids.contains(&"coder".to_string()));
        assert!(ids.contains(&"researcher".to_string()));
        assert!(ids.contains(&"ops".to_string()));
    }

    #[test]
    fn zero_delegations_means_off() {
        // 开了但上限 0 → 按「没开」处理（与 TeamSection::active 同判据）
        let inst = TeamDefaultPlugin
            .build(
                &PluginConfig::new()
                    .set("enabled", "true")
                    .set("max_delegations", "0"),
            )
            .unwrap();
        let t = inst.as_team().unwrap();
        assert!(!t.enabled());
        assert!(t.agents().is_none());
    }

    #[test]
    fn agent_whitelist_limits_registry() {
        let inst = TeamDefaultPlugin
            .build(
                &PluginConfig::new()
                    .set("enabled", "true")
                    .set("agents", "coder"),
            )
            .unwrap();
        let t = inst.as_team().unwrap();
        let ids: Vec<String> = t.agents().unwrap().list().into_iter().map(|a| a.id).collect();
        assert_eq!(ids, vec!["coder"]);
    }

    #[test]
    fn unknown_agent_id_is_an_error_not_silent() {
        // 拼错 id 在白名单下会让「零个智能体」—— 那必须报错，
        // 否则部署方会以为团队开着，实际什么都不会发生
        let err = TeamDefaultPlugin
            .build(
                &PluginConfig::new()
                    .set("enabled", "true")
                    .set("agents", "codr"),
            )
            .unwrap_err();
        assert!(err.to_string().contains("codr"), "{err}");
    }

    #[test]
    fn max_delegations_is_respected() {
        let inst = TeamDefaultPlugin
            .build(
                &PluginConfig::new()
                    .set("enabled", "true")
                    .set("max_delegations", "7"),
            )
            .unwrap();
        assert_eq!(inst.as_team().unwrap().max_delegations(), 7);
    }

    #[test]
    fn overrides_can_disable_an_agent() {
        let agents = AgentRegistry::new();
        for s in builtin_agent_specs() {
            agents.register(s);
        }
        let mut ov = std::collections::BTreeMap::new();
        ov.insert("ops".to_string(), AgentTuning::disable());
        apply_overrides(&agents, &ov);
        let ids: Vec<String> = agents.list().into_iter().map(|a| a.id).collect();
        assert!(!ids.contains(&"ops".to_string()));
        assert!(ids.contains(&"coder".to_string()));
    }

    #[test]
    fn overrides_can_tune_turns_and_timeout() {
        let agents = AgentRegistry::new();
        for s in builtin_agent_specs() {
            agents.register(s);
        }
        let mut ov = std::collections::BTreeMap::new();
        ov.insert(
            "coder".to_string(),
            AgentTuning {
                enabled: true,
                max_turns: Some(5),
                timeout_seconds: Some(60),
            },
        );
        apply_overrides(&agents, &ov);
        let coder = agents
            .list()
            .into_iter()
            .find(|a| a.id == "coder")
            .unwrap();
        assert_eq!(coder.max_turns, 5);
        assert_eq!(coder.timeout, std::time::Duration::from_secs(60));
    }
}

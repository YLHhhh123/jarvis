//! `[brain.plugins]` 配置节 —— 旧配置节的**覆盖层**。
//!
//! # 为什么需要这一层
//!
//! 插件化之后，「LLM 用哪个端点、语音用哪个命令」这类信息有两个来源：
//!
//! | 来源 | 现状 | 谁在用 |
//! |---|---|---|
//! | `[llm]` `[embedding]` `[audio.*]` | 已存在，线上部署都在用 | 所有人 |
//! | `[brain.plugins.*]` | 本次新增 | 需要覆盖或换实现的人 |
//!
//! **强行迁移会破坏所有现有部署** —— 一个跑得好好的 `jarvis.toml`
//! 升级后突然因为「少了 `[brain.plugins.llm-openai]`」而起不来，
//! 是不可接受的。
//!
//! 所以这一层的语义是：**旧节是底座，新节是覆盖**。
//! 写了就覆盖，没写就把旧节转换过去。
//!
//! ```toml
//! # 老配置照旧有效
//! [llm]
//! base_url = "http://127.0.0.1:3000/v1"
//! model = "sensenova-6.8"
//!
//! # 想换实现时，只写要改的部分
//! [brain.plugins.recall-vector]
//! enabled = true
//! dim = 4096
//! ```
//!
//! # 为什么单独一个文件而不是塞进 `config_file.rs`
//!
//! `config_file.rs` 已经有 3,871 行、9 个配置节、以及一整套环境变量覆盖
//! 逻辑。插件配置是一个**独立关注点**（它描述的是「装什么能力」，
//! 而不是「某个能力的参数」），混进去只会让它更难读。
//!
//! 代价是 `AppConfig` 要多一个字段 + 一行 `Default` —— 那是 2 行改动，
//! 换来 400 行独立、可单测的逻辑。

use std::collections::{BTreeMap, HashMap};

use jarvis_brain::plugin::{PluginConfig, PluginRegistry};
use serde::{Deserialize, Serialize};

use crate::config_file::AppConfig;

// ---------------------------------------------------------------------------
// 配置结构
// ---------------------------------------------------------------------------

/// `[brain]` 节。目前只装插件配置，将来可扩。
#[derive(Debug, Clone, Default, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct BrainSection {
    /// `[brain.plugins.<id>]`：按插件 id 组织的覆盖配置。
    ///
    /// 用 `BTreeMap` 而不是 `HashMap`：序列化回文件时顺序稳定，
    /// 导出/对比配置不会因为哈希顺序产生无意义 diff。
    pub plugins: BTreeMap<String, PluginEntry>,
}

/// 单个插件的配置节（`[brain.plugins.<id>]`）。
///
/// # 为什么用 `toml::Value` 装每个值
///
/// 因为插件的配置项类型各不相同（字符串 / 整数 / 布尔 / 列表），
/// 而这里**不该**为每个插件定义一个 struct —— 那会让「新增一个插件」
/// 变成「改三处代码」。
///
/// 用 `toml::Value` 收下原始形态，到 [`PluginConfig`] 那一层统一
/// 转成字符串（见 `PluginConfig` 的文档：统一字符串是刻意的取舍）。
///
/// # 为什么手写 `Default`
///
/// `bool::default()` 是 `false`，但这里 `enabled` 缺省必须是 `true` ——
/// 写了 `[brain.plugins.llm-openai]` 却不写 `enabled` 的人，
/// 意图显然是「用」而不是「禁用」。
///
/// 这个差别不是理论问题：`derive(Default)` 会让每一个
/// 「只想改 model 名」的配置节都被判定成禁用，而用户完全无从察觉
/// （禁用是静默的，`load_all` 只记一条 `skipped`）。
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct PluginEntry {
    /// 是否启用。缺省 `true` —— 写了这一节就是想用。
    pub enabled: bool,
    /// 其余键值。`flatten` 让它们与 `enabled` 平级书写。
    #[serde(flatten)]
    pub values: BTreeMap<String, toml::Value>,
}

impl Default for PluginEntry {
    fn default() -> Self {
        Self {
            // 缺省启用 —— 见类型文档
            enabled: true,
            values: BTreeMap::new(),
        }
    }
}

impl PluginEntry {
    /// 转成插件层认识的 [`PluginConfig`]。
    ///
    /// 值是 `toml::Value` 时按类型分别展开：
    /// - 字符串 → 原样（不 trim，因为参数模板里可能有尾随空格）
    /// - 整数 / 浮点 / 布尔 → `to_string()`
    /// - 数组 → 逗号连接（与 `PluginConfig::list_or` 的解析方向一致）
    /// - 表 → 跳过并 warn（插件配置不该嵌套表；嵌套说明写错了）
    pub fn to_plugin_config(&self, id: &str) -> PluginConfig {
        let mut cfg = PluginConfig::new().with_enabled(self.enabled);
        for (k, v) in &self.values {
            match v {
                toml::Value::String(s) => cfg.insert(k.clone(), s.clone()),
                toml::Value::Integer(i) => cfg.insert(k.clone(), i.to_string()),
                toml::Value::Float(f) => cfg.insert(k.clone(), f.to_string()),
                toml::Value::Boolean(b) => cfg.insert(k.clone(), b.to_string()),
                toml::Value::Array(items) => {
                    let joined = items
                        .iter()
                        .filter_map(|it| match it {
                            toml::Value::String(s) => Some(s.clone()),
                            toml::Value::Integer(i) => Some(i.to_string()),
                            toml::Value::Float(f) => Some(f.to_string()),
                            toml::Value::Boolean(b) => Some(b.to_string()),
                            _ => None,
                        })
                        .collect::<Vec<_>>()
                        .join(",");
                    cfg.insert(k.clone(), joined);
                }
                toml::Value::Table(_) | toml::Value::Datetime(_) => {
                    // 不做静默丢弃：留一条 warn，否则「我明明写了这个键」
                    // 会变成一个查不出来的谜。
                    tracing::warn!(
                        plugin = %id,
                        key = %k,
                        "插件配置不接受嵌套表 / 日期类型，已忽略"
                    );
                }
            }
        }
        cfg
    }
}

// ---------------------------------------------------------------------------
// 旧节 → 插件配置的转换
// ---------------------------------------------------------------------------

/// 从旧配置节推导出的插件配置。
///
/// # 这是「向后兼容」的全部实现
///
/// 每个内置插件在这里有一条转换规则：把 `[llm]` / `[audio.stt]` 这些
/// 已有字段搬成插件认的键名。搬的时候**不改语义** ——
/// 同一个 `llm.base_url` 转成 `llm-openai.base_url`，值逐字不变。
///
/// # 什么时候不该生成某个插件的配置
///
/// 「旧节没配全」时**不生成**。例如 `[audio.stt]` 不存在，
/// 就不该造一个 `audio-openai` 的配置 —— 否则 `load_all` 会把它
/// 当成「配了但缺必填项」记成 `Failed`，而实际意图是「我不需要语音」。
/// 这就是 `skipped` 与 `failed` 的分界线。
pub fn configs_from_legacy(app: &AppConfig) -> HashMap<String, PluginConfig> {
    let mut out = HashMap::new();

    // ---- llm-openai ← [llm] ----
    // 总是生成：`[llm]` 有 `Default`（指向 127.0.0.1:3000），
    // 而决策部**没有 LLM 就跑不起来**，所以这里不该「因为没写就不生成」。
    // 配错了会在 `load` 时报缺必填项，那是有用的错误。
    out.insert(
        "llm-openai".to_string(),
        PluginConfig::new()
            .with_enabled(true)
            .set("base_url", app.llm.base_url.clone())
            .set("model", app.llm.model.clone())
            .set("api_key", app.llm.api_key.clone())
            .set("timeout_seconds", app.llm.timeout_seconds.to_string())
            .set("max_retries", app.llm.max_retries.to_string())
            .set("temperature", app.llm.temperature.to_string())
            .set("max_tokens", app.llm.max_tokens.to_string()),
    );

    // ---- audio-openai ← [audio.stt]（扁平写法）----
    // 只在 `[audio.stt]` 存在且配了 openai 那一路时生成。
    if let Some(stt) = &app.audio.stt {
        let base_url = stt
            .openai
            .as_ref()
            .map(|o| o.base_url.clone())
            .unwrap_or_else(|| stt.base_url.clone());
        let model = stt
            .openai
            .as_ref()
            .map(|o| o.model.clone())
            .unwrap_or_else(|| stt.model.clone());
        let api_key = stt
            .openai
            .as_ref()
            .map(|o| o.api_key.clone())
            .unwrap_or_else(|| stt.api_key.clone());

        // 三样都空 = 这一路根本没配，不该生成
        if !base_url.trim().is_empty() && !model.trim().is_empty() {
            let mut c = PluginConfig::new()
                .with_enabled(true)
                .set("base_url", base_url)
                .set("model", model)
                .set("api_key", api_key);
            if let Some(lang) = &stt.language {
                c.insert("language", lang.clone());
            }
            out.insert("audio-openai".to_string(), c);
        }

        // ---- audio-local ← [audio.stt.local] ----
        if let Some(local) = &stt.local {
            if !local.command.trim().is_empty() {
                let mut c = PluginConfig::new()
                    .with_enabled(true)
                    .set("command", local.command.clone())
                    .set("timeout_seconds", local.timeout_seconds.to_string());
                if !local.args.is_empty() {
                    c.insert("args", local.args.join(","));
                }
                if !local.model.trim().is_empty() {
                    c.insert("model", local.model.clone());
                }
                out.insert("audio-local".to_string(), c);
            }
        }
    }

    // ---- team-default ← [team] ----
    // 只在 `[team]` 真的开了时生成。没开 = 不生成 = skipped，
    // 而不是「生成一个 enabled=false 的」（后者会让 doctor 显示 OFF
    // 而不是「未配置」，两者对运维的含义不同）。
    if app.team.active() {
        let enabled_ids: Vec<String> = app
            .team
            .agents
            .iter()
            .filter(|(_, ov)| ov.enabled)
            .map(|(id, _)| id.clone())
            .collect();
        let mut c = PluginConfig::new()
            .with_enabled(true)
            .set("enabled", "true")
            .set("max_delegations", app.team.max_delegations.to_string());
        if !enabled_ids.is_empty() {
            c.insert("agents", enabled_ids.join(","));
        }
        out.insert("team-default".to_string(), c);
    }

    // ---- persona-default ← [persona] ----
    // 总是生成：守卫是纯函数，任何部署都该有。
    // 反思器的开关由「有没有 LLM」决定，不由这里决定（见 builtin/persona.rs）。
    out.insert(
        "persona-default".to_string(),
        PluginConfig::new().with_enabled(true),
    );

    // ---- tools-builtin ----
    // 总是生成：内置工具集是「有什么能力」的声明，不配也该有。
    // 注意 `include_delegate` 由团队是否开启决定 —— 单体大脑不该
    // 看到 `delegate_task` 这个工具名。
    out.insert(
        "tools-builtin".to_string(),
        PluginConfig::new()
            .with_enabled(true)
            .set("include_delegate", app.team.active().to_string()),
    );

    // ---- recall-keyword / recall-vector ----
    // **不在这里生成**。它们的依赖是运行时对象（MemoryStore / MemoryIndex），
    // 配置里能写的只有行为参数，而「用哪个」由装配方按
    // `[memory]` 的实际形态决定。见 `assemble.rs` 的接线。

    out
}

// ---------------------------------------------------------------------------
// 合并：旧节底座 + 新节覆盖
// ---------------------------------------------------------------------------

/// 把旧配置节与 `[brain.plugins]` 合并成最终的插件配置表。
///
/// # 合并规则（逐键，不是逐插件）
///
/// ```text
/// 结果 = configs_from_legacy(app)
/// for (id, entry) in app.brain.plugins:
///     若不是「只写了 enabled = false」：
///         结果[id] 逐键覆盖 entry 里的值（没写的键保留旧值）
///     若 entry.enabled == false：
///         结果[id] 整体禁用（旧值不再有意义）
/// ```
///
/// **为什么是逐键覆盖而不是整个插件替换**：
/// 想改模型名的人不该被迫把 `base_url` / `timeout` 全部重抄一遍。
/// 逐键覆盖让「只写要改的那一个」成为可能 —— 那正是「覆盖层」的含义。
///
/// **为什么 `enabled = false` 要整体处理**：
/// 禁用之后旧值没有意义。若还留着逐键合并的结果，
/// 一旦有人把 `enabled` 改回 `true` 而忘了重写参数，
/// 就会得到一个「用着旧 base_url 的新配置」—— 那是很难解释的状态。
///
/// # `[brain.plugins.<id>]` 里出现未知 id 怎么办
///
/// 照样进结果表。理由：插件可能来自第三方（`register` 进来的），
/// 这里不认识不代表注册表不认识。真正不存在的 id 会在
/// `load_all` 里被忽略（`configs` 里有、`plugins` 里没有 → 不会出现在报告里）。
pub fn merge_configs(app: &AppConfig) -> HashMap<String, PluginConfig> {
    let mut merged = configs_from_legacy(app);

    for (id, entry) in &app.brain.plugins {
        let overlay = entry.to_plugin_config(id);

        if !entry.enabled {
            // 禁用：整体覆盖为「禁用 + 只留这次写的值」
            merged.insert(id.clone(), overlay);
            continue;
        }

        match merged.get_mut(id) {
            Some(base) => {
                // 逐键覆盖，保留 base 里没被提到的键
                *base = base.clone().with_enabled(true);
                for (k, v) in overlay.entries() {
                    base.insert(k.to_string(), v.to_string());
                }
            }
            None => {
                merged.insert(id.clone(), overlay);
            }
        }
    }

    merged
}

/// 加载全部内置插件并返回报告。装配方启动时调一次。
///
/// # 为什么这里只加载、不构造 `Orchestrator`
///
/// 因为「加载插件」与「用这些插件造出编排器」是两件事：
/// 前者只依赖配置，后者还要 `TaskExecutor`（那要连执行部）。
/// 分开之后，`doctor` 可以在**不连执行部**的情况下报告插件状态 ——
/// 那正是诊断命令该有的行为。
pub fn load_builtin_plugins(app: &AppConfig) -> (PluginRegistry, jarvis_brain::plugin::LoadReport) {
    let registry = PluginRegistry::with_builtins();
    let configs = merge_configs(app);
    let report = registry.load_all(&configs);
    (registry, report)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn base() -> AppConfig {
        AppConfig::default()
    }

    #[test]
    fn llm_section_is_always_convertible() {
        // `[llm]` 有默认值，且没有 LLM 决策部跑不起来 ——
        // 所以这一条必须永远生成。
        let c = configs_from_legacy(&base());
        let llm = c.get("llm-openai").expect("必须有 llm-openai");
        assert!(llm.enabled());
        assert_eq!(
            llm.required_str("base_url").unwrap(),
            base().llm.base_url,
            "base_url 必须逐字搬过来"
        );
        assert_eq!(llm.required_str("model").unwrap(), base().llm.model);
    }

    #[test]
    fn llm_values_survive_roundtrip() {
        let mut app = base();
        app.llm.base_url = "http://example.test/v1".into();
        app.llm.model = "my-model".into();
        app.llm.api_key = "sk-xyz".into();
        app.llm.timeout_seconds = 42;
        app.llm.max_retries = 7;
        app.llm.temperature = 0.35;
        app.llm.max_tokens = 999;

        let c = configs_from_legacy(&app);
        let llm = c.get("llm-openai").unwrap();
        assert_eq!(llm.required_str("base_url").unwrap(), "http://example.test/v1");
        assert_eq!(llm.required_str("model").unwrap(), "my-model");
        assert_eq!(llm.optional_str("api_key").unwrap(), "sk-xyz");
        assert_eq!(llm.optional_u64("timeout_seconds").unwrap(), Some(42));
        assert_eq!(llm.optional_u64("max_retries").unwrap(), Some(7));
        assert!((llm.optional_f32("temperature").unwrap().unwrap() - 0.35).abs() < 1e-6);
        assert_eq!(llm.optional_u64("max_tokens").unwrap(), Some(999));
    }

    #[test]
    fn audio_not_generated_when_absent() {
        // 没配语音 = 不需要语音。不该生成一个注定 Failed 的配置。
        let c = configs_from_legacy(&base());
        assert!(!c.contains_key("audio-openai"), "没配 [audio.stt] 就不该有 audio-openai");
        assert!(!c.contains_key("audio-local"));
    }

    #[test]
    fn audio_generated_from_legacy_stt() {
        let mut app = base();
        app.audio.stt = Some(crate::config_file::SttSection {
            base_url: "http://asr.test/v1".into(),
            api_key: "k1".into(),
            model: "whisper-1".into(),
            language: Some("zh".into()),
            ..Default::default()
        });
        let c = configs_from_legacy(&app);
        let a = c.get("audio-openai").expect("该生成 audio-openai");
        assert_eq!(a.required_str("base_url").unwrap(), "http://asr.test/v1");
        assert_eq!(a.required_str("model").unwrap(), "whisper-1");
        assert_eq!(a.optional_str("language").unwrap(), "zh");
    }

    #[test]
    fn team_not_generated_when_disabled() {
        // `[team]` 缺省关闭 → 不生成配置 → 在 load_all 里是 skipped
        let c = configs_from_legacy(&base());
        assert!(!c.contains_key("team-default"));
    }

    #[test]
    fn team_generated_when_active() {
        let mut app = base();
        app.team.enable = true;
        app.team.max_delegations = 5;
        let c = configs_from_legacy(&app);
        let t = c.get("team-default").expect("该生成 team-default");
        assert_eq!(t.optional_bool("enabled").unwrap(), Some(true));
        assert_eq!(t.optional_u64("max_delegations").unwrap(), Some(5));
    }

    #[test]
    fn tools_include_delegate_follows_team() {
        // 单体大脑不该看到 delegate_task 这个工具名
        let c = configs_from_legacy(&base());
        let t = c.get("tools-builtin").unwrap();
        assert_eq!(t.optional_bool("include_delegate").unwrap(), Some(false));

        let mut app = base();
        app.team.enable = true;
        let c = configs_from_legacy(&app);
        let t = c.get("tools-builtin").unwrap();
        assert_eq!(t.optional_bool("include_delegate").unwrap(), Some(true));
    }

    // -----------------------------------------------------------------------
    // 覆盖层
    // -----------------------------------------------------------------------

    #[test]
    fn overlay_overrides_single_key_only() {
        // 覆盖层最重要的性质：只写要改的那个键，别的保留旧值
        let mut app = base();
        app.llm.base_url = "http://old.test/v1".into();
        app.llm.model = "old-model".into();
        app.llm.api_key = "old-key".into();

        let mut vals = BTreeMap::new();
        vals.insert(
            "model".to_string(),
            toml::Value::String("new-model".to_string()),
        );
        app.brain.plugins.insert(
            "llm-openai".to_string(),
            PluginEntry {
                enabled: true,
                values: vals,
            },
        );

        let merged = merge_configs(&app);
        let llm = merged.get("llm-openai").unwrap();
        assert_eq!(llm.required_str("model").unwrap(), "new-model", "被覆盖的键");
        assert_eq!(
            llm.required_str("base_url").unwrap(),
            "http://old.test/v1",
            "没写的键必须保留旧值"
        );
        assert_eq!(llm.optional_str("api_key").unwrap(), "old-key");
    }

    #[test]
    fn overlay_can_disable_a_plugin() {
        let mut app = base();
        app.brain.plugins.insert(
            "llm-openai".to_string(),
            PluginEntry {
                enabled: false,
                values: BTreeMap::new(),
            },
        );
        let merged = merge_configs(&app);
        let llm = merged.get("llm-openai").unwrap();
        assert!(!llm.enabled(), "禁用要生效");
        // 禁用后不该还留着旧值 —— 否则改回 true 时会静默用旧配置
        assert!(llm.get("base_url").is_none(), "禁用后不该保留旧键");
    }

    #[test]
    fn overlay_can_introduce_unknown_plugin() {
        // 第三方插件可能在这里配；这里不认识不代表注册表不认识
        let mut app = base();
        let mut vals = BTreeMap::new();
        vals.insert("foo".to_string(), toml::Value::Integer(7));
        app.brain.plugins.insert(
            "third-party-plugin".to_string(),
            PluginEntry {
                enabled: true,
                values: vals,
            },
        );
        let merged = merge_configs(&app);
        let p = merged.get("third-party-plugin").expect("该出现在结果里");
        assert_eq!(p.optional_u64("foo").unwrap(), Some(7));
    }

    #[test]
    fn overlay_value_types_are_flattened() {
        // 各种 TOML 类型都要能变成字符串
        let mut vals = BTreeMap::new();
        vals.insert("s".to_string(), toml::Value::String("abc".into()));
        vals.insert("i".to_string(), toml::Value::Integer(42));
        vals.insert("f".to_string(), toml::Value::Float(0.5));
        vals.insert("b".to_string(), toml::Value::Boolean(true));
        vals.insert(
            "arr".to_string(),
            toml::Value::Array(vec![
                toml::Value::String("x".into()),
                toml::Value::String("y".into()),
            ]),
        );
        let entry = PluginEntry {
            enabled: true,
            values: vals,
        };
        let cfg = entry.to_plugin_config("t");

        assert_eq!(cfg.optional_str("s").unwrap(), "abc");
        assert_eq!(cfg.optional_u64("i").unwrap(), Some(42));
        assert!((cfg.optional_f32("f").unwrap().unwrap() - 0.5).abs() < 1e-6);
        assert_eq!(cfg.optional_bool("b").unwrap(), Some(true));
        assert_eq!(cfg.list_or("arr", ','), vec!["x", "y"]);
    }

    #[test]
    fn nested_table_is_skipped_not_panicking() {
        // 嵌套表说明写错了。跳过 + warn，不许 panic
        let mut vals = BTreeMap::new();
        vals.insert("bad".to_string(), toml::Value::Table(Default::default()));
        let entry = PluginEntry {
            enabled: true,
            values: vals,
        };
        let cfg = entry.to_plugin_config("t");
        assert!(cfg.get("bad").is_none());
    }

    // -----------------------------------------------------------------------
    // 端到端：解析 TOML → 加载插件
    // -----------------------------------------------------------------------

    #[test]
    fn toml_roundtrip_of_brain_section() {
        let toml_src = r#"
[llm]
base_url = "http://legacy.test/v1"
model = "legacy-model"

[brain.plugins.llm-openai]
model = "overridden-model"

[brain.plugins.recall-vector]
enabled = true
dim = 4096
"#;
        let app: AppConfig = toml::from_str(toml_src).expect("应当能解析");
        let merged = merge_configs(&app);
        let llm = merged.get("llm-openai").unwrap();
        assert_eq!(llm.required_str("model").unwrap(), "overridden-model");
        assert_eq!(
            llm.required_str("base_url").unwrap(),
            "http://legacy.test/v1",
            "没覆盖的键仍走旧节"
        );

        let rv = merged.get("recall-vector").unwrap();
        assert_eq!(rv.optional_u64("dim").unwrap(), Some(4096));
    }

    #[test]
    fn load_builtin_plugins_reports_status() {
        // 端到端：默认配置下，llm-openai / persona-default / tools-builtin 该成功，
        // recall-* 因为依赖运行时对象该失败并给出可操作的说明。
        let app = base();
        let (registry, report) = load_builtin_plugins(&app);

        assert!(
            report.loaded.contains(&"llm-openai".to_string()),
            "{:?}",
            report.failed
        );
        assert!(report.loaded.contains(&"persona-default".to_string()));
        assert!(report.loaded.contains(&"tools-builtin".to_string()));

        // 没有配置的插件是 skipped，不是 failed
        assert!(report.skipped.contains(&"team-default".to_string()));

        // 注册表能按能力取到东西
        assert!(registry.has(jarvis_brain::plugin::PluginCapability::ChatProvider));
        assert!(registry.has(jarvis_brain::plugin::PluginCapability::Persona));
        assert!(registry.has(jarvis_brain::plugin::PluginCapability::Tools));
    }
}

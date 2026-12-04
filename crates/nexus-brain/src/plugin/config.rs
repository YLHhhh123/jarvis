//! 单个插件的配置容器。
//!
//! # 为什么不用 `serde_json::Value` 直接传
//!
//! 因为每个插件都得写一遍「取这个键 / 转成 u64 / 缺了怎么办」，
//! 一遍写错就是运行期 panic。这里把「取值 + 类型转换 + 缺省」收成方法，
//! 插件壳里只剩一行 `cfg.required_str("base_url")?`。
//!
//! # 为什么值统一是字符串
//!
//! 配置来源有三个（TOML 文件、环境变量、旧配置节转换），
//! 它们的原生类型不同。统一成字符串再按需解析，
//! 比维护一套「可能是整数也可能是字符串」的联合类型简单得多 ——
//! 代价是插件要多调用一次 `parse`，而那在启动时只发生一次。

use std::collections::BTreeMap;

use crate::error::{BrainError, Result};

/// 单个插件的配置。
///
/// `enabled` 单独成字段而不是放进 `values`：它是**注册表**的语义
/// （要不要加载），不是插件的语义（怎么构造）。
/// 混在一起会让插件被迫知道「我被禁用了」这件事，而它那时压根不该被构造。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct PluginConfig {
    /// 是否启用。`false` = 注册表跳过（记进 `LoadReport::skipped`）。
    ///
    /// 默认为 `true`：写了配置节却不写 `enabled` 的人，意图显然是「用」。
    /// 「不配就是关」的语义由**配置节是否出现**承担，不由这个字段承担。
    enabled: bool,
    /// 键值对。用 `BTreeMap` 保证遍历顺序稳定 ——
    /// doctor 输出与错误信息里的字段顺序不该随哈希变化。
    values: BTreeMap<String, String>,
    /// 出错信息里用来指认「是谁的配置」。由注册表在加载前设置。
    scope: String,
}

impl PluginConfig {
    /// 空配置，默认启用。
    pub fn new() -> Self {
        Self {
            enabled: true,
            values: BTreeMap::new(),
            scope: String::new(),
        }
    }

    /// 显式设置启用状态。
    pub fn with_enabled(mut self, enabled: bool) -> Self {
        self.enabled = enabled;
        self
    }

    /// 设置一个键值（链式）。
    pub fn set(mut self, key: impl Into<String>, value: impl Into<String>) -> Self {
        self.values.insert(key.into(), value.into());
        self
    }

    /// 就地设置一个键值。
    pub fn insert(&mut self, key: impl Into<String>, value: impl Into<String>) {
        self.values.insert(key.into(), value.into());
    }

    /// 是否启用。
    pub fn enabled(&self) -> bool {
        self.enabled
    }

    /// 读一个键（不做类型转换）。空白值视同缺失 ——
    /// TOML 里 `api_key = ""` 与「没写这一行」在使用者看来是一回事。
    pub fn get(&self, key: &str) -> Option<&str> {
        self.values
            .get(key)
            .map(|s| s.as_str())
            .filter(|s| !s.trim().is_empty())
    }

    /// 必填字符串。缺失时报 [`BrainError::Config`]，信息里带插件 id 与键名。
    pub fn required_str(&self, key: &str) -> Result<String> {
        self.get(key).map(|s| s.to_string()).ok_or_else(|| {
            BrainError::Config(format!("缺少必填配置项 `{key}`（插件 `{}`）", self.scope))
        })
    }

    /// 可选字符串。
    pub fn optional_str(&self, key: &str) -> Option<String> {
        self.get(key).map(|s| s.to_string())
    }

    /// 可选字符串，缺失时用给定默认值。
    pub fn str_or(&self, key: &str, default: impl Into<String>) -> String {
        self.get(key)
            .map(|s| s.to_string())
            .unwrap_or_else(|| default.into())
    }

    /// 可选整数。**存在但解析失败时报错**，不静默退回默认值 ——
    /// `max_delegations = "三"` 是配置错误，不该被当成「没配」。
    pub fn optional_u64(&self, key: &str) -> Result<Option<u64>> {
        match self.get(key) {
            None => Ok(None),
            Some(raw) => raw.trim().parse::<u64>().map(Some).map_err(|e| {
                BrainError::Config(format!(
                    "配置项 `{key}` 不是合法整数（值 `{raw}`，插件 `{}`）: {e}",
                    self.scope
                ))
            }),
        }
    }

    /// 可选整数，带默认值。
    pub fn u64_or(&self, key: &str, default: u64) -> Result<u64> {
        Ok(self.optional_u64(key)?.unwrap_or(default))
    }

    /// 可选布尔。接受 `true/false/1/0/yes/no`（大小写不敏感）。
    ///
    /// 为什么这么宽松：配置可能来自环境变量（`"1"`）或 TOML（`true`），
    /// 两边写法的习惯不同，强行只认一种会让运维反复踩坑。
    pub fn optional_bool(&self, key: &str) -> Result<Option<bool>> {
        match self.get(key) {
            None => Ok(None),
            Some(raw) => match raw.trim().to_ascii_lowercase().as_str() {
                "true" | "1" | "yes" | "on" => Ok(Some(true)),
                "false" | "0" | "no" | "off" => Ok(Some(false)),
                other => Err(BrainError::Config(format!(
                    "配置项 `{key}` 不是合法布尔值（值 `{other}`，插件 `{}`）",
                    self.scope
                ))),
            },
        }
    }

    /// 可选布尔，带默认值。
    pub fn bool_or(&self, key: &str, default: bool) -> Result<bool> {
        Ok(self.optional_bool(key)?.unwrap_or(default))
    }

    /// 可选浮点。
    pub fn optional_f32(&self, key: &str) -> Result<Option<f32>> {
        match self.get(key) {
            None => Ok(None),
            Some(raw) => raw.trim().parse::<f32>().map(Some).map_err(|e| {
                BrainError::Config(format!(
                    "配置项 `{key}` 不是合法数字（值 `{raw}`，插件 `{}`）: {e}",
                    self.scope
                ))
            }),
        }
    }

    /// 可选列表。分隔符默认逗号，空项被丢弃。
    ///
    /// 注意：参数模板里可能含逗号（少见），需要时用别的分隔符。
    pub fn list_or(&self, key: &str, sep: char) -> Vec<String> {
        self.get(key)
            .map(|raw| {
                raw.split(sep)
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty())
                    .collect()
            })
            .unwrap_or_default()
    }

    /// 全部键值（doctor 回显用，顺序稳定）。
    pub fn entries(&self) -> impl Iterator<Item = (&str, &str)> {
        self.values.iter().map(|(k, v)| (k.as_str(), v.as_str()))
    }

    /// 配置键数量。
    pub fn len(&self) -> usize {
        self.values.len()
    }

    /// 是否一项都没配。
    pub fn is_empty(&self) -> bool {
        self.values.is_empty()
    }

    /// 打上归属标记（错误信息用）。注册表内部调用。
    pub fn with_scope(mut self, id: impl Into<String>) -> Self {
        self.scope = id.into();
        self
    }

    /// 当前归属标记。
    pub fn scope(&self) -> &str {
        &self.scope
    }

    /// 校验必填项是否齐全。返回缺失的键列表（空 = 齐了）。
    ///
    /// 独立成一个方法而不是在 `build` 里零散检查：注册表要在
    /// **调用插件代码之前**判失败，这样「插件忘了查」不会漏网。
    pub fn missing_required(&self, schema: &[super::ConfigField]) -> Vec<String> {
        schema
            .iter()
            .filter(|f| f.required && self.get(&f.key).is_none())
            .map(|f| f.key.clone())
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg() -> PluginConfig {
        PluginConfig::new()
            .with_scope("test-plugin")
            .set("base_url", "http://127.0.0.1:1/v1")
            .set("model", "m")
            .set("retries", "3")
            .set("flag", "yes")
            .set("ratio", "0.25")
            .set("list", "a, b ,,c")
    }

    #[test]
    fn enabled_defaults_to_true() {
        // 写了配置节却不写 enabled，意图是「用」
        assert!(PluginConfig::new().enabled());
        assert!(!PluginConfig::new().with_enabled(false).enabled());
    }

    #[test]
    fn blank_value_is_treated_as_missing() {
        let c = PluginConfig::new().set("api_key", "   ");
        assert!(c.get("api_key").is_none());
        assert!(c.optional_str("api_key").is_none());
    }

    #[test]
    fn required_str_reports_scope_and_key() {
        let c = PluginConfig::new().with_scope("llm-openai");
        let err = c.required_str("api_key").unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains("api_key"), "{msg}");
        assert!(msg.contains("llm-openai"), "{msg}");
    }

    #[test]
    fn typed_accessors() {
        let c = cfg();
        assert_eq!(c.required_str("model").unwrap(), "m");
        assert_eq!(c.optional_u64("retries").unwrap(), Some(3));
        assert_eq!(c.u64_or("missing", 7).unwrap(), 7);
        assert_eq!(c.optional_bool("flag").unwrap(), Some(true));
        assert_eq!(c.bool_or("missing", false).unwrap(), false);
        assert!((c.optional_f32("ratio").unwrap().unwrap() - 0.25).abs() < f32::EPSILON);
        assert_eq!(c.list_or("list", ','), vec!["a", "b", "c"]);
    }

    #[test]
    fn bad_int_is_an_error_not_a_default() {
        // 「存在但解析失败」与「没配」是两件事，不能混
        let c = PluginConfig::new().set("n", "三");
        assert!(c.optional_u64("n").is_err());
        // 但 `u64_or` 也不该把它当没配
        assert!(c.u64_or("n", 5).is_err());
    }

    #[test]
    fn bad_bool_is_an_error() {
        let c = PluginConfig::new().set("f", "maybe");
        assert!(c.optional_bool("f").is_err());
    }

    #[test]
    fn missing_required_lists_all_gaps() {
        use crate::plugin::ConfigField;
        let schema = vec![
            ConfigField::required("base_url", "端点"),
            ConfigField::required("model", "模型"),
            ConfigField::optional("api_key", "凭据"),
        ];
        let c = PluginConfig::new().set("base_url", "u");
        let missing = c.missing_required(&schema);
        assert_eq!(missing, vec!["model".to_string()]);
    }

    #[test]
    fn entries_are_ordered() {
        let c = PluginConfig::new().set("b", "2").set("a", "1");
        let keys: Vec<&str> = c.entries().map(|(k, _)| k).collect();
        // BTreeMap → 字典序，doctor 输出可对比
        assert_eq!(keys, vec!["a", "b"]);
    }
}

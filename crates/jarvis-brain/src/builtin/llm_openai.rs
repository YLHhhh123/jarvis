//! `llm-openai`：把 [`LlmClient`] 包成 [`ChatProvider`] 插件。
//!
//! # 为什么适配器而不是让 `LlmClient` 直接实现
//!
//! 两个理由：
//!
//! 1. **`LlmClient` 有 `chat_with_usage` / `chat_json_with_usage` 等
//!    内核用不到的方法**。让它实现 `ChatProvider` 是可行的（只需两个方法），
//!    但那样 `plugin` 层就认识了 `LlmClient` 这个具体类型，
//!    与「内核只依赖 trait」的目标相反 —— 适配层正是为了把这条依赖隔开。
//!
//! 2. **实测细节要保留在实现层**。`chat_json` 的「带 `response_format`
//!    → 400 就摘掉重试」是踩过坑的逻辑，它在 `LlmClient` 里。
//!    适配器只负责把 `chat_json_value` 转成「拿到 JSON 值」，
//!    不重复一遍降级策略。

use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;

use crate::error::Result;
use crate::llm::{LlmClient, Message};
use crate::plugin::{
    BrainPlugin, ChatProvider, ConfigField, PluginCapability, PluginConfig, PluginInstance,
};

/// OpenAI 兼容的对话提供者。
///
/// 内部只有一次转发：所有决策（重试、format 降级、解析修复）都在
/// `LlmClient` 里，这里不复制任何一份。
#[derive(Debug)]
pub struct OpenAiChatProvider {
    inner: LlmClient,
    /// 实现名。固定 `"openai"` —— 它标识的是**协议**而不是厂商。
    name: String,
}

impl OpenAiChatProvider {
    /// 从已有客户端包装。装配方已经有一个 `LlmClient` 时用这个。
    pub fn from_client(client: LlmClient) -> Self {
        Self {
            inner: client,
            name: "openai".to_string(),
        }
    }

    /// 取内部客户端（需要 `chat_with_usage` 这类内核用不到的能力时）。
    pub fn client(&self) -> &LlmClient {
        &self.inner
    }
}

#[async_trait]
impl ChatProvider for OpenAiChatProvider {
    async fn chat(&self, messages: &[Message]) -> Result<String> {
        self.inner.chat(messages).await
    }

    async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value> {
        // 走 `chat_json::<serde_json::Value>`：`Value` 是任意 JSON 都能
        // 反序列化的类型，因此这一步等价于「拿到解析后的 JSON，不做类型检查」，
        // 同时**白拿了** `LlmClient::parse_json_payload` 的梯级修复
        // （去 markdown 围栏、截取首尾大括号等）。
        self.inner.chat_json::<serde_json::Value>(messages).await
    }

    /// 覆盖默认实现：真的把上游的 usage 传出来。
    ///
    /// 这一步是**统计口径不变**的关键。若不覆盖，`Stats::record_llm_success`
    /// 收到的永远是零用量，token 面板会突然全变成 0 —— 而那是
    /// 「重构把监控打断了」这类最难被发现的回归。
    async fn chat_with_usage(
        &self,
        messages: &[Message],
    ) -> Result<(String, crate::stats::LlmUsage)> {
        self.inner.chat_with_usage(messages).await
    }

    /// 同上，JSON 那一侧。
    async fn chat_json_value_with_usage(
        &self,
        messages: &[Message],
    ) -> Result<(serde_json::Value, crate::stats::LlmUsage)> {
        // 注意这里用 `chat_json_with_usage::<serde_json::Value>`：
        // 与 `chat_json_value` 走同一套解析修复，但保留 usage。
        self.inner
            .chat_json_with_usage::<serde_json::Value>(messages)
            .await
    }

    /// 覆盖默认实现：走真的 SSE 流，而不是「拿全文再一次性给出」。
    ///
    /// 默认实现会让首字节延迟等于完整一轮的耗时 —— 那是伪流式，
    /// 界面上的表现是「一直转圈，然后整段话突然出现」。这里接上
    /// `LlmClient::chat_stream` 之后才是逐字出来。
    async fn chat_stream(
        &self,
        messages: &[Message],
        on_delta: &mut (dyn for<'a> FnMut(&'a str) + Send),
    ) -> Result<crate::llm::StreamOutcome> {
        // `LlmClient::chat_stream` 要的是 `FnMut`（按值），这里把
        // `&mut dyn FnMut` 包一层转发过去。不能直接传 `on_delta`：
        // 那要求它 `Sized`，而 trait 对象不是。
        let mut forward = |d: &str| on_delta(d);
        self.inner.chat_stream(messages, &mut forward).await
    }

    fn model(&self) -> String {
        self.inner.model()
    }

    fn name(&self) -> &str {
        &self.name
    }

    fn base_url(&self) -> Option<String> {
        Some(self.inner.base_url())
    }
}

/// 插件壳。
#[derive(Debug, Default, Clone, Copy)]
pub struct LlmOpenAiPlugin;

/// 把装配方建好的 `LlmClient` 装进注册表。
///
/// # 为什么需要它（而不是让 `build` 自己建）
///
/// 装配方要拿到那个 `Arc<LlmClient>` 做热重载（`update_settings`）——
/// 它必须是**同一个对象**。`build` 内部 new 一个的话，热重载改的是
/// 装配方手里那份，而编排器用的是 `build` 建的另一份，改了不生效。
///
/// 所以：装配方 new 一次，install 进来，注册表与编排器指向同一个 `Arc`。
pub fn install_llm_client(
    registry: &crate::plugin::PluginRegistry,
    client: Arc<LlmClient>,
) -> Result<()> {
    registry.install(
        Arc::new(InstalledLlm),
        PluginInstance::Chat(client as Arc<dyn crate::plugin::ChatProvider>),
    )
}

/// 装配入口用的元数据壳。`build` 永远失败 —— 它只走 `install`。
///
/// 与 `recall` / `tools` / `team` / `audio` 的同名结构同一个套路：
/// 「这个插件存在，但只能由装配方注入」。
struct InstalledLlm;

impl BrainPlugin for InstalledLlm {
    fn id(&self) -> &str {
        "llm-openai"
    }
    fn version(&self) -> &str {
        env!("CARGO_PKG_VERSION")
    }
    fn description(&self) -> &str {
        "OpenAI 兼容对话（由装配方注入客户端）"
    }
    fn capability(&self) -> crate::plugin::PluginCapability {
        crate::plugin::PluginCapability::ChatProvider
    }
    fn build(&self, _cfg: &PluginConfig) -> Result<PluginInstance> {
        Err(crate::error::BrainError::Config(
            "`llm-openai` 由装配方注入（install_llm_client），不能通过配置加载".to_string(),
        ))
    }
}

impl BrainPlugin for LlmOpenAiPlugin {
    fn id(&self) -> &str {
        "llm-openai"
    }

    fn version(&self) -> &str {
        "0.1.0"
    }

    fn description(&self) -> &str {
        "OpenAI 兼容的 LLM 对话提供者（sensenova / openai / newapi 等）"
    }

    fn capability(&self) -> PluginCapability {
        PluginCapability::ChatProvider
    }

    fn config_schema(&self) -> Vec<ConfigField> {
        vec![
            ConfigField::required("base_url", "OpenAI 兼容端点，带不带 /v1 都可以"),
            ConfigField::required("model", "模型名，如 sensenova-6.8-flash-lite"),
            // 不是必填：部分内网网关不校验凭据（`LlmClient::new` 允许空 key）
            ConfigField::optional("api_key", "凭据；内网网关可能不需要").secret(),
            ConfigField::optional("timeout_seconds", "单次请求超时秒数，缺省 120"),
            ConfigField::optional("max_retries", "可重试错误的次数，缺省 2"),
            ConfigField::optional("temperature", "采样温度，缺省 0.2"),
            ConfigField::optional("max_tokens", "单次输出上限，缺省不限"),
        ]
    }

    fn build(&self, cfg: &PluginConfig) -> Result<PluginInstance> {
        let base_url = cfg.required_str("base_url")?;
        let model = cfg.required_str("model")?;
        let api_key = cfg.optional_str("api_key").unwrap_or_default();

        let mut client = LlmClient::new(base_url, api_key, model)?
            // 决策部多数场景要确定性：缺省温度低，与 `LlmClient` 的
            // 默认值（0.2）保持一致 —— 这里显式写出来是为了让配置项
            // 缺失时的行为不依赖 upstream 的默认值。
            .with_temperature(cfg.optional_f32("temperature")?.unwrap_or(0.2));

        if let Some(t) = cfg.optional_u64("timeout_seconds")? {
            client = client.with_timeout(Duration::from_secs(t));
        }
        if let Some(r) = cfg.optional_u64("max_retries")? {
            client = client.with_max_retries(r as u32);
        }
        if let Some(m) = cfg.optional_u64("max_tokens")? {
            client = client.with_max_tokens(m as u32);
        }

        Ok(PluginInstance::Chat(Arc::new(OpenAiChatProvider::from_client(
            client,
        ))))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::plugin::PluginRegistry;
    use std::collections::HashMap;

    fn cfg() -> PluginConfig {
        PluginConfig::new()
            .set("base_url", "http://127.0.0.1:1/v1")
            .set("model", "test-model")
            .set("api_key", "sk-test")
    }

    #[test]
    fn metadata_is_complete() {
        let p = LlmOpenAiPlugin;
        assert_eq!(p.id(), "llm-openai");
        assert_eq!(p.capability(), PluginCapability::ChatProvider);
        assert!(!p.description().is_empty());
        assert!(!p.config_schema().is_empty());
    }

    #[test]
    fn build_succeeds_with_minimal_config() {
        let inst = LlmOpenAiPlugin.build(&cfg()).unwrap();
        let chat = inst.as_chat().expect("应该是 Chat 实例");
        assert_eq!(chat.model(), "test-model");
        assert_eq!(chat.name(), "openai");
    }

    #[test]
    fn build_reports_missing_required() {
        let bare = PluginConfig::new().set("model", "m");
        let err = LlmOpenAiPlugin.build(&bare).unwrap_err();
        assert!(err.to_string().contains("base_url"), "{err}");
    }

    #[test]
    fn config_fields_are_applied() {
        let inst = LlmOpenAiPlugin
            .build(
                &cfg()
                    .set("temperature", "0.9")
                    .set("max_tokens", "128")
                    .set("max_retries", "5"),
            )
            .unwrap();
        // 这里只能验「构造没报错」：具体值在 `LlmClient` 私有字段里，
        // 而为了一个测试去加 getter 会为了测试污染 API。
        // 行为正确性由 `llm/client.rs` 自己的测试保证。
        assert!(inst.as_chat().is_some());
    }

    #[test]
    fn bad_numeric_config_fails_loudly() {
        // 「配了但写错」必须报错，不能静默退回默认值
        let err = LlmOpenAiPlugin
            .build(&cfg().set("max_retries", "很多"))
            .unwrap_err();
        assert!(err.to_string().contains("max_retries"), "{err}");
    }

    #[test]
    fn registry_can_load_it() {
        let r = PluginRegistry::new();
        r.register(Arc::new(LlmOpenAiPlugin));
        let mut configs = HashMap::new();
        configs.insert("llm-openai".to_string(), cfg());
        let report = r.load_all(&configs);
        assert!(report.is_ok(), "{:?}", report.failed);
        assert_eq!(r.ids_of(PluginCapability::ChatProvider), vec!["llm-openai"]);
    }
}

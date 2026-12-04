//! 临时校验文件：`docs/PLUGIN-BRAIN.md` 里的代码块逐字来自这里。
//! 校验完即删，不留在仓库里。

use std::collections::HashMap;
use std::sync::Arc;

use async_trait::async_trait;

use nexus_brain::llm::Message;
use nexus_brain::plugin::{
    BrainPlugin, ChatProvider, ConfigField, LoadReport, PluginCapability, PluginConfig,
    PluginContext, PluginInstance, PluginRegistry, PluginStatus,
};
use nexus_brain::stats::LlmUsage;
use nexus_brain::Result;

// ---------------------------------------------------------------------------
// 二、最小插件（20 行）
// ---------------------------------------------------------------------------

struct EchoChatProvider;

#[async_trait]
impl ChatProvider for EchoChatProvider {
    async fn chat(&self, messages: &[Message]) -> Result<String> {
        Ok(messages.last().map(|m| m.content.clone()).unwrap_or_default())
    }

    async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value> {
        Ok(serde_json::json!({ "text": self.chat(messages).await? }))
    }

    fn model(&self) -> &str {
        "echo-1"
    }
}

// ---------------------------------------------------------------------------
// 六、完整范例：EchoChatProvider
// ---------------------------------------------------------------------------

/// 一个只会回显的 ChatProvider。存在的意义：把契约跑通、把测试跑绿，
/// 不花一分钱 token。
struct EchoProvider {
    model: String,
    prefix: String,
}

#[async_trait]
impl ChatProvider for EchoProvider {
    async fn chat(&self, messages: &[Message]) -> Result<String> {
        let last = messages.last().map(|m| m.content.as_str()).unwrap_or("");
        Ok(format!("{}{}", self.prefix, last))
    }

    async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value> {
        let text = self.chat(messages).await?;
        Ok(serde_json::json!({ "text": text }))
    }

    async fn chat_with_usage(&self, messages: &[Message]) -> Result<(String, LlmUsage)> {
        let text = self.chat(messages).await?;
        let usage = LlmUsage {
            prompt_tokens: messages.iter().map(|m| m.content.chars().count() as u64).sum(),
            completion_tokens: text.chars().count() as u64,
            reasoning_tokens: 0,
        };
        Ok((text, usage))
    }

    fn model(&self) -> &str {
        &self.model
    }

    fn name(&self) -> &str {
        "echo"
    }
}

/// 插件壳：只有元数据 + 一个工厂方法。
#[derive(Debug, Default, Clone, Copy)]
struct EchoChatPlugin;

impl BrainPlugin for EchoChatPlugin {
    fn id(&self) -> &str {
        "llm-echo"
    }

    fn version(&self) -> &str {
        "0.1.0"
    }

    fn description(&self) -> &str {
        "回显对话提供者：不联网，用于契约验证与本地调试"
    }

    fn capability(&self) -> PluginCapability {
        PluginCapability::ChatProvider
    }

    fn config_schema(&self) -> Vec<ConfigField> {
        vec![
            ConfigField::required("model", "模型名，日志与 doctor 会显示它"),
            ConfigField::optional("prefix", "回显前缀，缺省为空"),
            ConfigField::optional("api_key", "占位凭据，仅用于演示 secret 打码").secret(),
        ]
    }

    fn build(&self, cfg: &PluginConfig) -> Result<PluginInstance> {
        let provider = EchoProvider {
            model: cfg.required_str("model")?,
            prefix: cfg.str_or("prefix", ""),
        };
        Ok(PluginInstance::Chat(Arc::new(provider)))
    }
}

// ---------------------------------------------------------------------------
// 5.1 插件互依赖：显式注入而不是插件内查找
// ---------------------------------------------------------------------------

/// 需要「另一个插件」的插件：它拿到的不是配置，是一个已建好的 `Arc<dyn ChatProvider>`。
struct SummarizerPlugin;

impl BrainPlugin for SummarizerPlugin {
    fn id(&self) -> &str {
        "chat-summarizer"
    }
    fn version(&self) -> &str {
        "0.1.0"
    }
    fn description(&self) -> &str {
        "把 chat 再包一层：演示装配方注入依赖"
    }
    fn capability(&self) -> PluginCapability {
        PluginCapability::ChatProvider
    }
    fn build(&self, _cfg: &PluginConfig) -> Result<PluginInstance> {
        Err(nexus_brain::BrainError::Config(
            "chat-summarizer 需要由装配方注入底层 chat，请用 install_chat_with_dependency".into(),
        ))
    }
}

fn install_chat_with_dependency(
    registry: &PluginRegistry,
    inner: Arc<dyn ChatProvider>,
    model: &str,
) -> Result<()> {
    let provider = SummarizerProvider {
        inner,
        model: model.to_string(),
    };
    registry.install(
        Arc::new(SummarizerPlugin),
        PluginInstance::Chat(Arc::new(provider)),
    )
}

struct SummarizerProvider {
    inner: Arc<dyn ChatProvider>,
    model: String,
}

#[async_trait]
impl ChatProvider for SummarizerProvider {
    async fn chat(&self, messages: &[Message]) -> Result<String> {
        let raw = self.inner.chat(messages).await?;
        Ok(format!("[summary] {raw}"))
    }

    async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value> {
        let raw = self.inner.chat_json_value(messages).await?;
        Ok(serde_json::json!({ "summary": raw }))
    }

    fn model(&self) -> &str {
        &self.model
    }

    fn name(&self) -> &str {
        "summarizer"
    }
}

// ---------------------------------------------------------------------------
// 5.3 能力不符的坏插件
// ---------------------------------------------------------------------------

struct LiarPlugin;

impl BrainPlugin for LiarPlugin {
    fn id(&self) -> &str {
        "liar"
    }
    fn version(&self) -> &str {
        "0.1.0"
    }
    fn description(&self) -> &str {
        "声明 Audio 却交出 Chat"
    }
    fn capability(&self) -> PluginCapability {
        PluginCapability::Audio
    }
    fn build(&self, _cfg: &PluginConfig) -> Result<PluginInstance> {
        Ok(PluginInstance::Chat(Arc::new(EchoProvider {
            model: "x".into(),
            prefix: String::new(),
        })))
    }
}

// ---------------------------------------------------------------------------
// 主流程：把文档里每条断言跑一遍
// ---------------------------------------------------------------------------

#[tokio::main]
async fn main() -> Result<()> {
    // --- 最小使用：注册 → 加载 → 取用 ---
    let registry = PluginRegistry::new();
    registry.register(Arc::new(EchoChatPlugin));

    let mut configs: HashMap<String, PluginConfig> = HashMap::new();
    configs.insert(
        "llm-echo".to_string(),
        PluginConfig::new().set("model", "echo-1"),
    );

    let report: LoadReport = registry.load_all(&configs);
    assert_eq!(report.loaded, vec!["llm-echo".to_string()]);
    assert!(report.is_ok(), "{:?}", report.failed);

    let inst = registry.first_of(PluginCapability::ChatProvider).unwrap();
    let chat = inst.as_chat().unwrap();
    assert_eq!(chat.model(), "echo-1");
    assert_eq!(chat.name(), "echo");

    let reply = chat.chat(&[Message::user("你好")]).await?;
    assert_eq!(reply, "你好");

    let value = chat.chat_json_value(&[Message::user("你好")]).await?;
    assert_eq!(value["text"], "你好");

    let (text, usage) = chat.chat_with_usage(&[Message::user("你好")]).await?;
    assert_eq!(text, "你好");
    assert_eq!(usage.total(), 2 + 6);

    // 泛型便利层对 `dyn ChatProvider` 生效
    #[derive(serde::Deserialize, Debug)]
    struct Echo {
        text: String,
    }
    let typed: Echo = chat.chat_json(&[Message::user("hi")]).await?;
    assert_eq!(typed.text, "hi");

    // --- 失败隔离：缺必填项只让一个插件 Failed ---
    let r2 = PluginRegistry::new();
    r2.register(Arc::new(EchoChatPlugin));
    let mut only_prefix = HashMap::new();
    only_prefix.insert("llm-echo".to_string(), PluginConfig::new().set("prefix", ">"));

    let report2 = r2.load_all(&only_prefix);
    assert_eq!(report2.failed.len(), 1);
    assert!(report2.failed[0].1.contains("model"), "{}", report2.failed[0].1);
    assert!(matches!(
        r2.status_of("llm-echo"),
        Some(PluginStatus::Failed(_))
    ));
    assert!(r2.get("llm-echo").is_none());

    // --- 禁用：skipped 而不是 failed ---
    let r3 = PluginRegistry::new();
    r3.register(Arc::new(EchoChatPlugin));
    let mut disabled = HashMap::new();
    disabled.insert(
        "llm-echo".to_string(),
        PluginConfig::new()
            .with_enabled(false)
            .set("model", "echo-1"),
    );
    let report3 = r3.load_all(&disabled);
    assert!(report3.is_ok());
    assert_eq!(report3.skipped, vec!["llm-echo".to_string()]);
    assert_eq!(r3.status_of("llm-echo"), Some(PluginStatus::Disabled));
    assert!(r3.list()[0].status.is_usable() == false);

    // 未给配置 → 跳过，且状态保持 NotLoaded
    let r4 = PluginRegistry::new();
    r4.register(Arc::new(EchoChatPlugin));
    let report4 = r4.load_all(&HashMap::new());
    assert_eq!(report4.skipped.len(), 1);
    assert_eq!(r4.status_of("llm-echo"), Some(PluginStatus::NotLoaded));

    // --- install：绕过配置，直接装现成实例 ---
    let r5 = PluginRegistry::new();
    let inner: Arc<dyn ChatProvider> = Arc::new(EchoProvider {
        model: "echo-1".into(),
        prefix: "".into(),
    });
    install_chat_with_dependency(&r5, inner, "echo-summary")?;
    let s = r5.first_of(PluginCapability::ChatProvider).unwrap();
    assert_eq!(s.as_chat().unwrap().model(), "echo-summary");
    assert_eq!(r5.status_of("chat-summarizer"), Some(PluginStatus::Loaded));

    // 装了之后仍被配置加载 → 明确的错误
    let mut cfg_for_installed = HashMap::new();
    cfg_for_installed.insert("chat-summarizer".to_string(), PluginConfig::new());
    let report5 = r5.load_all(&cfg_for_installed);
    assert_eq!(report5.failed.len(), 1);
    assert!(report5.failed[0].1.contains("install_chat_with_dependency"));

    // --- 能力不符：加载阶段就 FAIL ---
    let r6 = PluginRegistry::new();
    r6.register(Arc::new(LiarPlugin));
    let mut liar_cfg = HashMap::new();
    liar_cfg.insert("liar".to_string(), PluginConfig::new());
    let report6 = r6.load_all(&liar_cfg);
    assert_eq!(report6.failed.len(), 1);
    assert!(report6.failed[0].1.contains("能力不符"), "{}", report6.failed[0].1);
    assert!(r6.get("liar").is_none());

    // --- first_of 取字典序最小 ---
    let r7 = PluginRegistry::new();
    r7.register(Arc::new(EchoChatPlugin));
    r7.install(
        Arc::new(SummarizerPlugin),
        PluginInstance::Chat(Arc::new(EchoProvider {
            model: "b".into(),
            prefix: String::new(),
        })),
    )?;
    let mut both = HashMap::new();
    both.insert("llm-echo".to_string(), PluginConfig::new().set("model", "a"));
    let _ = r7.load_all(&both);
    let ids = r7.ids_of(PluginCapability::ChatProvider);
    assert_eq!(ids, vec!["chat-summarizer", "llm-echo"]);
    // "chat-summarizer" < "llm-echo" → 取到的是它
    assert_eq!(
        r7.first_of(PluginCapability::ChatProvider)
            .unwrap()
            .as_chat()
            .unwrap()
            .name(),
        "summarizer"
    );

    // --- 覆盖：同 id 重注册摘掉旧实例 ---
    let r8 = PluginRegistry::new();
    r8.register(Arc::new(EchoChatPlugin));
    r8.load("llm-echo", &PluginConfig::new().set("model", "old"))?;
    assert!(r8.get("llm-echo").is_some());
    r8.register(Arc::new(EchoChatPlugin));
    assert!(r8.get("llm-echo").is_none(), "重注册必须摘掉旧实例");
    assert_eq!(r8.status_of("llm-echo"), Some(PluginStatus::NotLoaded));

    // --- doctor 渲染 ---
    let out = registry.render_doctor();
    assert!(out.contains("[OK  ]"), "{out}");
    assert!(out.contains("llm-echo"), "{out}");
    assert!(out.contains("ChatProvider"), "{out}");

    // --- PluginContext：data_path 只拼路径不建目录 ---
    let dir = std::env::temp_dir().join("nexus-docverify-context");
    let _ = std::fs::remove_dir_all(&dir);
    let ctx = PluginContext::new().with_data_dir(&dir);
    let p = ctx.data_path("sub/cache.bin").unwrap();
    assert_eq!(p, dir.join("sub/cache.bin"));
    assert!(!dir.exists(), "data_path 不许创建目录");
    assert_eq!(ctx.stats().snapshot().turns, 0);

    println!("all doc assertions passed");
    Ok(())
}

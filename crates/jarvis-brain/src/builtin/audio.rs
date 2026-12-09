//! `audio-openai` / `audio-local`：两个语音后端。
//!
//! # 为什么语音放在最后做
//!
//! 它不在主链路上：一次对话的必经路径是「LLM 判断 → 执行 → 汇总」，
//! 语音只在「用户发了一条语音」时才被调用。所以即使这两个插件完全不可用，
//! 纯文本部署的行为也一个字不变 —— 这正是可以最后做它的原因。
//!
//! # 两个插件而不是一个
//!
//! 因为它们的配置项完全不同：HTTP 后端要 `base_url` + `model`，
//! 本地后端要 `command` + `args` 模板。合成一个会让 schema 里
//! 一半的必填项对当前选中的实现毫无意义，而「必填」的语义会被稀释掉。

use std::sync::Arc;

use async_trait::async_trait;

use crate::audio::{
    AudioError, AudioOutput, LocalSttBackend, LocalSttConfig, OpenAiSttBackend, SttBackend,
    SttConfig, SttRequest, SttResponse,
};
use crate::plugin::{
    AudioBackend, BrainPlugin, ConfigField, PluginCapability, PluginConfig, PluginInstance,
};

// ---------------------------------------------------------------------------
// 适配器：SttBackend → AudioBackend
// ---------------------------------------------------------------------------

/// 把只做识别的 [`SttBackend`] 提升成 [`AudioBackend`]。
///
/// # 为什么不直接让 `SttBackend` 实现 `AudioBackend`
///
/// 因为 `AudioBackend` 还有 `speak`（合成），而 `SttBackend` 只做识别。
/// 给它一个永远返回「未配置」的 `speak` 是可行的，但那会让
/// **每个** `SttBackend` 实现都多背一个它不提供的方法 ——
/// 将来若有一个只做合成、不做识别的后端，就得再写一遍同样的空实现。
///
/// 用适配器：`SttBackend` 保持原样（零改动），转换在这里发生一次。
/// 这符合「声明的能力 = 实际提供的能力」这条原则。
pub struct SttAsAudio {
    inner: Arc<dyn SttBackend>,
    /// 是否提供合成。默认否 —— 见上。
    tts: Option<Arc<dyn TtsAdapter>>,
}

impl std::fmt::Debug for SttAsAudio {
    /// 手写 `Debug`：内部是 trait object，不能 derive。
    /// 打印两个实现自报的名字就够排查了。
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SttAsAudio")
            .field("stt", &self.inner.name())
            .field("tts", &self.tts.as_ref().map(|t| t.model()))
            .finish()
    }
}

/// 合成能力的极简抽象。
///
/// 单独定义而不是复用 `audio::AudioClient`：`AudioClient` 同时持有
/// STT 与 TTS 两份配置，而这里的适配器只想持有一份合成能力。
/// 用一个 8 行 trait 隔开，比让适配器依赖整个 `AudioClient` 干净。
#[async_trait]
pub trait TtsAdapter: Send + Sync {
    /// 合成。
    async fn speak(&self, text: &str, voice: Option<&str>)
        -> Result<AudioOutput, AudioError>;

    /// 模型名（doctor 用）。
    fn model(&self) -> &str;
}

impl SttAsAudio {
    /// 只做识别。
    pub fn stt_only(inner: Arc<dyn SttBackend>) -> Self {
        Self { inner, tts: None }
    }

    /// 识别 + 合成。
    pub fn with_tts(mut self, tts: Arc<dyn TtsAdapter>) -> Self {
        self.tts = Some(tts);
        self
    }
}

#[async_trait]
impl AudioBackend for SttAsAudio {
    async fn transcribe(&self, req: SttRequest) -> Result<SttResponse, AudioError> {
        self.inner.transcribe(req).await
    }

    async fn speak(
        &self,
        text: &str,
        voice: Option<&str>,
    ) -> Result<AudioOutput, AudioError> {
        match &self.tts {
            Some(t) => t.speak(text, voice).await,
            None => Err(AudioError::NotConfigured(
                "该语音后端只做识别，不提供合成".to_string(),
            )),
        }
    }

    fn name(&self) -> &str {
        self.inner.name()
    }

    fn has_stt(&self) -> bool {
        self.inner.is_available()
    }

    fn has_tts(&self) -> bool {
        self.tts.is_some()
    }

    fn model(&self) -> Option<&str> {
        self.tts
            .as_ref()
            .map(|t| t.model())
            .or_else(|| self.inner.model())
    }
}

// ---------------------------------------------------------------------------
// audio-openai
// ---------------------------------------------------------------------------

/// OpenAI 兼容的 HTTP 语音后端。
#[derive(Debug, Default, Clone, Copy)]
pub struct AudioOpenAiPlugin;

impl BrainPlugin for AudioOpenAiPlugin {
    fn id(&self) -> &str {
        "audio-openai"
    }

    fn version(&self) -> &str {
        "0.1.0"
    }

    fn description(&self) -> &str {
        "OpenAI 兼容的语音识别（whisper / paraformer 等）"
    }

    fn capability(&self) -> PluginCapability {
        PluginCapability::Audio
    }

    fn config_schema(&self) -> Vec<ConfigField> {
        vec![
            ConfigField::required("base_url", "OpenAI 兼容端点"),
            ConfigField::required("model", "模型名，如 whisper-1 / paraformer-v2"),
            // 不是必填：`SttConfig::is_complete` 允许空 key（内网网关）
            ConfigField::optional("api_key", "凭据；内网网关可能不需要").secret(),
            ConfigField::optional("language", "默认语言，如 zh；留空交给上游识别"),
        ]
    }

    fn build(&self, cfg: &PluginConfig) -> crate::error::Result<PluginInstance> {
        let mut stt = SttConfig::new(
            cfg.required_str("base_url")?,
            cfg.optional_str("api_key").unwrap_or_default(),
            cfg.required_str("model")?,
        );
        if let Some(lang) = cfg.optional_str("language") {
            stt.default_language = Some(lang);
        }

        // `SttConfig::is_complete` 是「配全了没」的唯一判据，
        // 这里提前判一次：配置半截的插件不该被当作加载成功，
        // 否则第一次转写才 500，而 doctor 显示 [OK]。
        if !stt.is_complete() {
            return Err(crate::error::BrainError::Config(
                "audio-openai 配置不完整（base_url 与 model 都必须非空）".to_string(),
            ));
        }

        let backend: Arc<dyn SttBackend> = Arc::new(OpenAiSttBackend::new(stt));
        Ok(PluginInstance::Audio(Arc::new(SttAsAudio::stt_only(
            backend,
        ))))
    }
}

// ---------------------------------------------------------------------------
// audio-local
// ---------------------------------------------------------------------------

/// 本地 CLI 语音识别（whisper-cli / funasr 等）。
#[derive(Debug, Default, Clone, Copy)]
pub struct AudioLocalPlugin;

impl BrainPlugin for AudioLocalPlugin {
    fn id(&self) -> &str {
        "audio-local"
    }

    fn version(&self) -> &str {
        "0.1.0"
    }

    fn description(&self) -> &str {
        "本地 CLI 语音识别：调外部命令，不依赖网络与云端 API"
    }

    fn capability(&self) -> PluginCapability {
        PluginCapability::Audio
    }

    fn config_schema(&self) -> Vec<ConfigField> {
        vec![
            ConfigField::required("command", "可执行文件路径或命令名（走 PATH）"),
            ConfigField::optional(
                "args",
                "参数模板，逗号分隔；{input} / {model} / {language} 会被替换",
            ),
            ConfigField::optional("model", "模型路径（可选，有些 CLI 自带默认）"),
            ConfigField::optional("timeout_seconds", "超时秒数，缺省 120"),
        ]
    }

    fn build(&self, cfg: &PluginConfig) -> crate::error::Result<PluginInstance> {
        let command = cfg.required_str("command")?;
        let mut local = LocalSttConfig::new(command.clone());

        // 用 `,` 分隔参数模板。注意模板里若含逗号会被切碎 ——
        // 这在实践中罕见（参数通常是 `--model` `{model}` 这类形态），
        // 真遇到时需要换分隔符，那属于配置格式演进，不是这里能解决的。
        let args = cfg.list_or("args", ',');
        if !args.is_empty() {
            local.args = args;
        }
        local.model = cfg.optional_str("model");
        local.timeout_seconds = cfg.u64_or("timeout_seconds", 120)?;

        let backend: Arc<dyn SttBackend> = Arc::new(LocalSttBackend::new(local));
        Ok(PluginInstance::Audio(Arc::new(SttAsAudio::stt_only(
            backend,
        ))))
    }
}

/// 把**已建好的** STT 后端登记进注册表。
///
/// 与 [`crate::plugin::PluginRegistry::load`] 的区别：`load` 走插件自己的
/// `build`（只能从配置读参数）；这里由调用方交出运行时对象 ——
/// 比如一个已经设好 `temp_dir` 的 `LocalSttBackend`，它的临时目录
/// 是容器挂载点，配置里写不出来。
pub fn install_stt_backend(
    registry: &crate::plugin::PluginRegistry,
    id: &str,
    backend: Arc<dyn SttBackend>,
) -> crate::error::Result<()> {
    let plugin: Arc<dyn BrainPlugin> = Arc::new(InstalledAudio {
        id: id.to_string(),
    });
    registry.install(plugin, PluginInstance::Audio(Arc::new(SttAsAudio::stt_only(backend))))
}

/// 把**已经是** `AudioBackend` 的对象登记进注册表。
///
/// 与 [`install_stt_backend`] 的区别：那个接受 `SttBackend` 并包一层
/// [`SttAsAudio`]（只做识别）；这个直接收 `AudioBackend` —— 用于
/// 本身就已经同时具备（或明确不具备）识别与合成能力的对象，
/// 比如 `SttRouter`（多后端降级，无合成）。
///
/// # 为什么需要两个入口
///
/// `SttAsAudio` 的语义是「把纯 STT 后端适配成 Audio 后端」，它**主动**
/// 声明 `has_tts() == false`。如果先包一层再装，`SttRouter` 就要被
/// 拆成单个后端（丢掉降级能力）。
///
/// 直接收 `AudioBackend`，路由作为一个整体进注册表 —— 从注册表视角
/// 看它就是「一个后端」，降级是它自己的事。
pub fn install_audio_backend(
    registry: &crate::plugin::PluginRegistry,
    id: &str,
    backend: Arc<dyn crate::plugin::AudioBackend>,
) -> crate::error::Result<()> {
    let plugin: Arc<dyn BrainPlugin> = Arc::new(InstalledAudio {
        id: id.to_string(),
    });
    registry.install(plugin, PluginInstance::Audio(backend))
}

/// 装配入口用的元数据壳。`build` 永远失败 —— 它只走 `install`。
struct InstalledAudio {
    id: String,
}

impl BrainPlugin for InstalledAudio {
    fn id(&self) -> &str {
        &self.id
    }
    fn version(&self) -> &str {
        "installed"
    }
    fn description(&self) -> &str {
        "由装配方直接注入的语音后端"
    }
    fn capability(&self) -> PluginCapability {
        PluginCapability::Audio
    }
    fn build(&self, _cfg: &PluginConfig) -> crate::error::Result<PluginInstance> {
        Err(crate::error::BrainError::Config(format!(
            "`{}` 是运行时注入的插件，不能通过配置加载；请由装配方调用 install_stt_backend",
            self.id
        )))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::plugin::PluginRegistry;
    use std::collections::HashMap;

    fn openai_cfg() -> PluginConfig {
        PluginConfig::new()
            .set("base_url", "http://127.0.0.1:1/v1")
            .set("model", "whisper-1")
    }

    #[test]
    fn openai_metadata() {
        let p = AudioOpenAiPlugin;
        assert_eq!(p.id(), "audio-openai");
        assert_eq!(p.capability(), PluginCapability::Audio);
        let keys: Vec<String> = p.config_schema().into_iter().map(|f| f.key).collect();
        assert!(keys.contains(&"base_url".to_string()));
        assert!(keys.contains(&"api_key".to_string()));
    }

    #[test]
    fn openai_builds_from_config() {
        let inst = AudioOpenAiPlugin.build(&openai_cfg()).unwrap();
        let audio = inst.as_audio().expect("应该是 Audio 实例");
        assert_eq!(audio.name(), "openai");
        assert!(audio.has_stt());
        // 纯 STT：不该声称能合成
        assert!(!audio.has_tts());
    }

    #[test]
    fn openai_rejects_incomplete_config() {
        // 只有 base_url、没有 model → 必须拒，否则第一次转写才 500
        let err = AudioOpenAiPlugin
            .build(&PluginConfig::new().set("base_url", "http://x/v1"))
            .unwrap_err();
        assert!(err.to_string().contains("model"), "{err}");
    }

    #[test]
    fn local_metadata() {
        let p = AudioLocalPlugin;
        assert_eq!(p.id(), "audio-local");
        let keys: Vec<String> = p.config_schema().into_iter().map(|f| f.key).collect();
        assert!(keys.contains(&"command".to_string()));
        assert!(keys.contains(&"args".to_string()));
    }

    #[test]
    fn local_requires_command() {
        let err = AudioLocalPlugin.build(&PluginConfig::new()).unwrap_err();
        assert!(err.to_string().contains("command"), "{err}");
    }

    #[test]
    fn local_builds_even_if_binary_missing() {
        // 构造阶段不探测可执行文件是否存在：那是 `is_available()` 的事，
        // 而 `is_available` 只在真正要用时才被问。启动时不探，
        // 是为了让「装了容器但没装 whisper」也能起得来、doctor 里显示不可用。
        let inst = AudioLocalPlugin
            .build(&PluginConfig::new().set("command", "/nonexistent/whisper-cli"))
            .unwrap();
        let audio = inst.as_audio().unwrap();
        assert_eq!(audio.name(), "local");
        assert!(!audio.has_stt(), "不可执行的命令应报不可用");
    }

    #[test]
    fn local_parses_args_template() {
        let inst = AudioLocalPlugin
            .build(
                &PluginConfig::new()
                    .set("command", "whisper-cli")
                    .set("args", "-m,{model},-f,{input}")
                    .set("timeout_seconds", "60"),
            )
            .unwrap();
        assert!(inst.as_audio().is_some());
    }

    #[test]
    fn speak_without_tts_is_not_configured() {
        let inst = AudioOpenAiPlugin.build(&openai_cfg()).unwrap();
        let audio = inst.as_audio().unwrap();
        let rt = tokio::runtime::Runtime::new().unwrap();
        let err = rt.block_on(audio.speak("hi", None)).unwrap_err();
        assert!(matches!(err, AudioError::NotConfigured(_)));
    }

    #[test]
    fn install_stt_accepts_any_backend() {
        let r = PluginRegistry::new();
        let b: Arc<dyn SttBackend> = Arc::new(crate::audio::MockSttBackend::new("ok"));
        install_stt_backend(&r, "stt-mock", b).unwrap();
        assert_eq!(r.ids_of(PluginCapability::Audio), vec!["stt-mock"]);
    }

    #[test]
    fn registry_loads_both_audio_plugins() {
        let r = PluginRegistry::new();
        r.register(Arc::new(AudioOpenAiPlugin));
        r.register(Arc::new(AudioLocalPlugin));
        let mut configs = HashMap::new();
        configs.insert("audio-openai".to_string(), openai_cfg());
        configs.insert(
            "audio-local".to_string(),
            PluginConfig::new().set("command", "whisper-cli"),
        );
        let report = r.load_all(&configs);
        assert!(report.is_ok(), "{:?}", report.failed);
        assert_eq!(r.ids_of(PluginCapability::Audio).len(), 2);
    }
}
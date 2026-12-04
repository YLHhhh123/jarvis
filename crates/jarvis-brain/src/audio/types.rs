//! 语音能力的请求 / 响应 / 错误类型。
//!
//! 为什么语音单独一套错误类型而不复用 [`crate::error::BrainError`]：
//!
//! 1. `BrainError` 的 `ApiStatus` / `BadResponse` 语义是「LLM 返回体不对劲」，
//!    而语音这一侧最核心的两类失败是「音频太大」和「转写结果是空的」——
//!    后者尤其关键：空文本不是成功，它意味着上游静音 / 采样率不对 / 渠道挂了，
//!    调用方必须能和「用户确实没说话」区分开。
//! 2. `BrainError::Http` 包的是 `reqwest::Error`，语音这边要把「连不上」
//!    与「连上了但响应体是二进制垃圾」分开，前者可重试、后者重试无用。
//!
//! 到了跨模块边界（编排器 / 未来 HTTP 层）再用 [`From`] 转成 `BrainError`，
//! 转换处集中在一处，上层不用认识 `AudioError`。

use std::fmt;

use crate::error::BrainError;

/// 单次转写请求的体积上限：25 MiB。
///
/// 这个数字来自 OpenAI `/v1/audio/transcriptions` 的硬限制。抄它而不是自己定，
/// 是因为绝大多数 OpenAI 兼容网关（newapi / one-api / vLLM）都直接照抄了这个值；
/// 我们若定得更大，请求会在**上游**被拒，错误信息还不如本地这条清楚。
pub const MAX_AUDIO_BYTES: usize = 25 * 1024 * 1024;

/// 单次 TTS 合成的音频体积上限（防止某个渠道把 1 秒语音返回成几百 MB 的糊状数据）。
///
/// 与 [`MAX_AUDIO_BYTES`] 分开：入参限制是「OpenAI 的规定」，
/// 出参限制是「我们自己扛不住」的工程门槛，两者含义不同、调法也不同。
pub const MAX_AUDIO_OUTPUT_BYTES: usize = 50 * 1024 * 1024;

/// 语音层错误。
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum AudioError {
    /// 对应方向（STT 或 TTS）没有配置，或配置不全。
    ///
    /// 这是**正常路径**而不是故障：`[audio]` 整节可以不存在，
    /// 此时其他所有功能都必须照常工作，所以它必须是可 `match` 的独立分支。
    #[error("语音能力未配置: {0}")]
    NotConfigured(String),

    /// 配置写错了（空 base_url、空 model 之类）。不该重试。
    #[error("语音配置错误: {0}")]
    Config(String),

    /// 音频超过体积上限。`size` / `limit` 都是字节数，直接进日志和报错文案。
    #[error("音频过大: {size} 字节，上限 {limit} 字节")]
    TooLarge { size: usize, limit: usize },

    /// 上游返回非 2xx。`body` 已截断，够定位但不至于刷屏。
    #[error("语音上游返回 {status}: {body}")]
    Upstream { status: u16, body: String },

    /// 转写成功但文本为空。**不是成功**，理由见模块注释。
    #[error("转写结果为空（上游可能没收到有效音频）")]
    EmptyResult,

    /// 请求本身就缺内容（例如 TTS 的 input 是空串 / 纯空白）。
    #[error("语音请求缺少有效内容: {0}")]
    EmptyInput(&'static str),

    /// 响应体结构不对：既不是 JSON 也不是纯文本，或者二进制不像任何已知音频。
    #[error("语音响应不可用: {0}")]
    BadResponse(String),

    /// 传输层失败（连接、超时、TLS）。存字符串而不是 `reqwest::Error`：
    /// `reqwest::Error` 不是 `Clone`，而这一层经常要跨 `tokio::spawn`
    /// 搬运错误，字符串是更省事的选择。
    #[error("语音请求失败: {0}")]
    Http(String),

    /// 本地后端（子进程）非零退出。
    ///
    /// **不**折进 [`AudioError::Http`]：本地进程失败时最该看的是 stderr
    /// （模型没加载 / 音频格式不认），而 HTTP 那条路上没有 stderr 这个概念。
    /// 混成一个变体会让排查时先猜错方向。
    #[error("本地语音命令失败（{command}）: {detail}")]
    LocalFailed { command: String, detail: String },

    /// 某个后端超时。
    ///
    /// 带 `backend` 是因为降级链上「本地超时后回落到 HTTP」与
    /// 「HTTP 自己也超时」需要区分：前者说明有救，后者说明整条链路都慢。
    #[error("语音后端 {backend} 超时（{seconds}s）")]
    Timeout { backend: String, seconds: u64 },
}

impl AudioError {
    /// 这个错误是否值得原样重试一次。
    ///
    /// 只认「网络抖动」和「上游临时过载」：
    /// 401/413/400 重试一万次也不会变，空转写更是重试同一个坏音频。
    pub fn is_retryable(&self) -> bool {
        match self {
            AudioError::Http(_) => true,
            AudioError::Upstream { status, .. } => *status == 429 || *status >= 500,
            // 超时值得重试一次（换个后端或等上游缓过来）；本地命令失败不值得 ——
            // 同一个坏参数重跑一万次还是同一个退出码。
            AudioError::Timeout { .. } => true,
            _ => false,
        }
    }
}

/// 从上游错误体里尽量挖出一句人能读的原因。
///
/// newapi 的失败体有两种形态（实测都见过）：
/// - `{"error":{"message":"...","type":"new_api_error","code":"..."}}`
/// - `{"error":{"code":"model_not_found","message":"..."}}`
///
/// 挖不出来就退回原文截断 —— 报错里带原文是排查的前提。
pub(crate) fn extract_upstream_message(body: &[u8]) -> String {
    let text = String::from_utf8_lossy(body);
    if let Ok(v) = serde_json::from_str::<serde_json::Value>(text.trim()) {
        for ptr in ["/error/message", "/message", "/detail", "/msg"] {
            if let Some(s) = v.pointer(ptr).and_then(|x| x.as_str()) {
                if !s.trim().is_empty() {
                    return truncate_chars(s, 400);
                }
            }
        }
    }
    truncate_chars(text.trim(), 400)
}

/// 截断到 `max` 个字符（不是字节），保证不会切坏 UTF-8。
pub(crate) fn truncate_chars(s: &str, max: usize) -> String {
    if s.chars().count() <= max {
        return s.to_string();
    }
    let mut out: String = s.chars().take(max).collect();
    out.push('…');
    out
}

/// STT（语音转文字）连接配置。
///
/// 字段刻意与 `jarvis.toml` 的 `[audio.stt]` 一一对应，但**不共享类型**：
/// 配置文件要能 `Serialize`（写回 / 导出），而运行期配置不该带序列化能力。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SttConfig {
    /// OpenAI 兼容端点，可带 `/audio/transcriptions` 也可只到 `/v1`。
    pub base_url: String,
    /// 凭据。空串表示匿名（某些内网网关不校验）。
    pub api_key: String,
    /// 模型名，例如 `whisper-1` / `paraformer-v2`。
    pub model: String,
    /// 默认语言。请求里没给 `language` 时用这个；`None` 表示交给上游自动识别。
    pub default_language: Option<String>,
}

impl SttConfig {
    /// 构造。空 `base_url` / 空 `model` 不在这里报错 ——
    /// 由 [`SttConfig::is_complete`] 与调用点判定，这样「配了半截」的配置
    /// 在 `doctor` 里能被如实报告，而不是在构造时被吞掉。
    pub fn new(
        base_url: impl Into<String>,
        api_key: impl Into<String>,
        model: impl Into<String>,
    ) -> Self {
        Self {
            base_url: base_url.into(),
            api_key: api_key.into(),
            model: model.into(),
            default_language: None,
        }
    }

    /// 设置默认语言。
    pub fn with_language(mut self, language: Option<impl Into<String>>) -> Self {
        self.default_language = language
            .map(Into::into)
            .map(|s: String| s.trim().to_string())
            .filter(|s| !s.is_empty());
        self
    }

    /// 三个必填项是否都就位。
    pub fn is_complete(&self) -> bool {
        !self.base_url.trim().is_empty() && !self.model.trim().is_empty()
    }

    /// 端点是否可能真的可用（`api_key` 为空也放行，内网网关常这样）。
    pub(crate) fn check(&self) -> Result<(), AudioError> {
        if !self.is_complete() {
            return Err(AudioError::NotConfigured(
                "STT 缺少 base_url 或 model".to_string(),
            ));
        }
        Ok(())
    }

    pub(crate) fn endpoint(&self) -> String {
        join_endpoint(&self.base_url, "/audio/transcriptions")
    }
}

/// TTS（文字转语音）连接配置。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TtsConfig {
    /// OpenAI 兼容端点。
    pub base_url: String,
    /// 凭据。
    pub api_key: String,
    /// 模型名，例如 `sambert-zhide-v1` / `tts-1`。
    pub model: String,
    /// 默认音色。请求里没给 `voice` 时用这个。
    pub default_voice: String,
}

impl TtsConfig {
    /// 构造。
    pub fn new(
        base_url: impl Into<String>,
        api_key: impl Into<String>,
        model: impl Into<String>,
        default_voice: impl Into<String>,
    ) -> Self {
        Self {
            base_url: base_url.into(),
            api_key: api_key.into(),
            model: model.into(),
            default_voice: default_voice.into(),
        }
    }

    /// 必填项是否就位。
    ///
    /// `default_voice` 空也算完整：OpenAI 官方接口的 `voice` 是可选的，
    /// 不给就走上游默认音色。硬要求它非空只会让「只想试一下」的用户卡住。
    pub fn is_complete(&self) -> bool {
        !self.base_url.trim().is_empty() && !self.model.trim().is_empty()
    }

    pub(crate) fn check(&self) -> Result<(), AudioError> {
        if !self.is_complete() {
            return Err(AudioError::NotConfigured(
                "TTS 缺少 base_url 或 model".to_string(),
            ));
        }
        Ok(())
    }

    pub(crate) fn endpoint(&self) -> String {
        join_endpoint(&self.base_url, "/audio/speech")
    }
}

/// TTS 合成结果。
///
/// `content_type` 由上游 header 或字节魔数判定，调用方直接拿去当 HTTP 响应的
/// `Content-Type`，不需要再猜一次。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AudioOutput {
    /// 音频字节（WAV / MP3 / OGG…）。
    pub bytes: Vec<u8>,
    /// MIME，例如 `audio/wav`、`audio/mpeg`。
    pub content_type: String,
}

impl AudioOutput {
    /// 字节数。日志与体积统计用。
    pub fn len(&self) -> usize {
        self.bytes.len()
    }

    /// 是否为空。理论上不会为 `Some(空)` —— 空体在 [`crate::audio::tts`]
    /// 里已经被判成 `BadResponse`，这里保留是为了让 clippy 不抱怨 `len`。
    pub fn is_empty(&self) -> bool {
        self.bytes.is_empty()
    }
}

/// 拼端点：`base` 已经以 `suffix` 结尾就原样返回。
///
/// 用户把完整路径填进 `base_url` 是常态（从文档里直接复制），
/// 与其在文档里写「必须只到 /v1」，不如这里容错 —— 与 `LlmClient::endpoint` 同一取舍。
pub(crate) fn join_endpoint(base: &str, suffix: &str) -> String {
    let b = base.trim().trim_end_matches('/');
    if b.ends_with(suffix) {
        b.to_string()
    } else {
        format!("{b}{suffix}")
    }
}

/// 按文件扩展名给 `file` part 定 Content-Type。
///
/// 服务端（whisper / paraformer）靠这个 + 文件名判断容器格式，
/// 两者都给才稳。认不出就 `application/octet-stream`，让上游自己嗅探。
pub fn mime_for_filename(filename: &str) -> &'static str {
    let ext = filename
        .rsplit_once('.')
        .map(|(_, e)| e.to_ascii_lowercase())
        .unwrap_or_default();
    match ext.as_str() {
        "wav" | "wave" => "audio/wav",
        "mp3" => "audio/mpeg",
        "m4a" | "mp4" => "audio/mp4",
        "ogg" | "oga" => "audio/ogg",
        "opus" => "audio/opus",
        "flac" => "audio/flac",
        "webm" => "audio/webm",
        "amr" => "audio/amr",
        "aac" => "audio/aac",
        "silk" => "audio/silk",
        "pcm" | "raw" => "audio/pcm",
        _ => "application/octet-stream",
    }
}

/// 从字节魔数判断音频格式。
///
/// 用武之地：上游没给 `Content-Type`（newapi 的某些渠道会把 header 吃掉），
/// 此时只能看字节。**只看文件头**，不解析容器 —— 我们只需要一个 MIME，
/// 解析 WAV 的 chunk 结构属于播放器的事。
pub fn sniff_audio_mime(bytes: &[u8]) -> Option<&'static str> {
    // RIFF....WAVE
    if bytes.len() >= 12 && &bytes[0..4] == b"RIFF" && &bytes[8..12] == b"WAVE" {
        return Some("audio/wav");
    }
    // ID3v2 头
    if bytes.starts_with(b"ID3") {
        return Some("audio/mpeg");
    }
    // MPEG-1/2 audio frame sync（0xFFE0 掩码）
    if bytes.len() >= 2 && bytes[0] == 0xFF && (bytes[1] & 0xE0) == 0xE0 {
        return Some("audio/mpeg");
    }
    if bytes.starts_with(b"OggS") {
        return Some("audio/ogg");
    }
    if bytes.starts_with(b"fLaC") {
        return Some("audio/flac");
    }
    // AMR-NB / AMR-WB（微信语音常见载体之一）
    if bytes.starts_with(b"#!AMR") {
        return Some("audio/amr");
    }
    // EBML（webm/mkv 容器）
    if bytes.starts_with(&[0x1A, 0x45, 0xDF, 0xA3]) {
        return Some("audio/webm");
    }
    None
}

/// 把语音层错误折进决策部统一错误，供跨模块调用点使用。
///
/// 映射原则：「没配」和「配错」都是配置问题；上游非 2xx 保留状态码与原文；
/// 其余归到 `BadResponse`（上层对它的反应都是「这次算了，别重试」）。
impl From<AudioError> for BrainError {
    fn from(e: AudioError) -> Self {
        match e {
            AudioError::Http(m) => BrainError::BadResponse(format!("语音请求失败: {m}")),
            AudioError::Upstream { status, body } => BrainError::ApiStatus { status, body },
            AudioError::NotConfigured(m) => BrainError::Config(format!("语音未配置: {m}")),
            AudioError::Config(m) => BrainError::Config(m),
            other => BrainError::BadResponse(other.to_string()),
        }
    }
}

/// 让 `AudioError` 能直接 `{}` 进日志（与 `Display` 同源，避免两套文案）。
impl fmt::Display for AudioOutput {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} ({} 字节)", self.content_type, self.bytes.len())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn join_endpoint_is_idempotent() {
        assert_eq!(
            join_endpoint("http://h:3000/v1", "/audio/speech"),
            "http://h:3000/v1/audio/speech"
        );
        // 末尾斜杠不该拼出 `//`
        assert_eq!(
            join_endpoint("http://h:3000/v1/", "/audio/speech"),
            "http://h:3000/v1/audio/speech"
        );
        // 用户直接填了完整路径
        assert_eq!(
            join_endpoint("http://h:3000/v1/audio/speech", "/audio/speech"),
            "http://h:3000/v1/audio/speech"
        );
    }

    #[test]
    fn mime_follows_extension() {
        assert_eq!(mime_for_filename("a.wav"), "audio/wav");
        assert_eq!(mime_for_filename("A.MP3"), "audio/mpeg");
        assert_eq!(mime_for_filename("noext"), "application/octet-stream");
        assert_eq!(mime_for_filename("dots.in.name.ogg"), "audio/ogg");
    }

    #[test]
    fn sniffs_wav_and_mp3() {
        let mut wav = b"RIFF".to_vec();
        wav.extend_from_slice(&[0, 0, 0, 0]);
        wav.extend_from_slice(b"WAVEfmt ");
        assert_eq!(sniff_audio_mime(&wav), Some("audio/wav"));

        assert_eq!(sniff_audio_mime(b"ID3\x04\x00"), Some("audio/mpeg"));
        assert_eq!(sniff_audio_mime(b"\xFF\xFB\x90\x00"), Some("audio/mpeg"));
        assert_eq!(sniff_audio_mime(b"OggS\x00\x02"), Some("audio/ogg"));
        // 短到判不了
        assert_eq!(sniff_audio_mime(b"RI"), None);
        assert_eq!(sniff_audio_mime(b"not audio at all"), None);
    }

    #[test]
    fn config_completeness() {
        assert!(SttConfig::new("http://x/v1", "", "whisper-1").is_complete());
        assert!(!SttConfig::new("", "", "whisper-1").is_complete());
        assert!(!SttConfig::new("http://x/v1", "", "").is_complete());
        // voice 可以空
        assert!(TtsConfig::new("http://x/v1", "k", "tts-1", "").is_complete());
        assert!(!TtsConfig::new("  ", "k", "tts-1", "alloy").is_complete());
    }

    #[test]
    fn with_language_normalizes_blank() {
        let c = SttConfig::new("http://x/v1", "", "m").with_language(Some("  "));
        assert_eq!(c.default_language, None);
        let c = SttConfig::new("http://x/v1", "", "m").with_language(Some("zh"));
        assert_eq!(c.default_language.as_deref(), Some("zh"));
    }

    #[test]
    fn upstream_message_is_extracted() {
        let body = br#"{"error":{"message":"No available channel for model whisper-1","type":"new_api_error"}}"#;
        let m = extract_upstream_message(body);
        assert!(m.contains("No available channel"), "{m}");

        // 不是 JSON 就退回原文
        let m = extract_upstream_message(b"  boom  ");
        assert_eq!(m, "boom");
    }

    #[test]
    fn retryable_classification() {
        assert!(AudioError::Upstream {
            status: 503,
            body: String::new()
        }
        .is_retryable());
        assert!(!AudioError::Upstream {
            status: 401,
            body: String::new()
        }
        .is_retryable());
        assert!(!AudioError::EmptyResult.is_retryable());
    }

    #[test]
    fn converts_into_brain_error() {
        let e: BrainError = AudioError::Upstream {
            status: 503,
            body: "down".into(),
        }
        .into();
        assert!(matches!(e, BrainError::ApiStatus { status: 503, .. }));

        let e: BrainError = AudioError::NotConfigured("STT".into()).into();
        assert!(matches!(e, BrainError::Config(_)));
    }

    #[test]
    fn truncate_keeps_utf8_boundary() {
        assert_eq!(truncate_chars("语音合成失败", 2), "语音…");
        assert_eq!(truncate_chars("ab", 5), "ab");
    }
}

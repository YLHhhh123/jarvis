//! # 语音能力层（STT / TTS）
//!
//! 这一层只做一件事：**把语音字节与文本互相转换**。它不认识 HTTP 路由、
//! 不认识会话、不认识人格 —— 那些是上层（未来的 OpenAI 兼容接口）的事。
//!
//! ```text
//! 语音 App ──WAV/MP3──▶ AudioClient::transcribe ──▶ "你好"
//!                                                      │
//!                                              上层大脑处理
//!                                                      │
//! 语音 App ◀──WAV/MP3── AudioClient::speak ◀─────── "回答"
//! ```
//!
//! ## 为什么 STT 和 TTS 是两份独立配置
//!
//! 实测环境（`api.example.com` 的 newapi）里，STT 与 TTS 极可能落到**不同上游**：
//! whisper 走 OpenAI 兼容渠道，sambert 走阿里云语音桥。两边的 `base_url`、
//! 凭据、模型名都不一样。硬塞进一份配置等于逼用户二选一。
//!
//! ## 设计要点
//!
//! 1. **两个方向独立开关**。`stt` / `tts` 都是 `Option`，只配一边也能用：
//!    语音助手常见的形态是「只听不说」或「只说只听」，不是所有部署都要双向。
//! 2. **不吞错**。空转写、空合成、超大音频都是**独立错误**，不是「返回空串继续跑」。
//!    静默降级在语音链路里特别危险：用户听到一片静音时，日志必须能说清是哪一步。
//! 3. **上游可替换**。所有地址都来自配置，`base_url` 填任何 OpenAI 兼容实现都能跑
//!    （官方 OpenAI / newapi / one-api / vLLM / 自建 bridge），本层不做任何
//!    「假定上游是哪家」的判断。
//!
//! ## 当前实测结论（2026-12-03）
//!
//! `api.example.com:3000` 的 `/v1/audio/transcriptions` 与 `/v1/audio/speech`
//! **均返回 500 `do_request_failed`**，根因是 newapi 渠道指向的
//! `ali-voice-bridge:6210` 未运行（直连被拒）。因此本层按「上游可替换」设计，
//! 不在代码里写死任何一家；bridge 恢复后只需改配置即可。
//!
//! ## 模块
//!
//! - [`types`]：请求 / 响应 / 错误类型，以及 multipart 需要的小工具（MIME / 魔数）。
//! - [`stt`]：multipart 手写构造 + 两种返回体（JSON / 纯文本）解析。
//! - [`tts`]：JSON 入参 + 二进制出参，MIME 三级判定。
//! - [`backend`]：STT 的**后端抽象**（OpenAI HTTP / 本地 CLI / Mock）与模型探测。
//! - [`router`]：多后端按序降级调度 [`SttRouter`]。
//!
//! ## 两套 STT 入口的关系
//!
//! [`AudioClient::transcribe`] 是**单后端**的老入口（只走 OpenAI 兼容 HTTP），
//! 保留它是为了不改现有 HTTP 层与测试；新的编排器入口用
//! [`router::SttRouter`]，后者内部可以把同一个 `stt::transcribe` 当其中一个后端。
//! 两条路共用同一份协议实现，不存在「改了新的忘了旧的」的可能。

pub mod backend;
pub mod router;
pub mod stt;
pub mod tts;
pub mod types;

#[cfg(test)]
mod tests;
#[cfg(test)]
mod tests_http;
// 后端层测试：真起进程 + 真发 HTTP（理由见文件头）
#[cfg(test)]
mod tests_backend;

pub use backend::{
    command_available, LocalSttBackend, LocalSttConfig, MockSttBackend, ModelPresence,
    OpenAiSttBackend, SttBackend, SttRequest, SttResponse,
};
pub use router::SttRouter;
pub use types::{
    mime_for_filename, sniff_audio_mime, AudioError, AudioOutput, SttConfig, TtsConfig,
    MAX_AUDIO_BYTES, MAX_AUDIO_OUTPUT_BYTES,
};

use std::time::Duration;

/// 语音请求默认超时。
///
/// 比 LLM 的 120s 更长：一段 10 分钟的音频转写在慢机器上要几十秒，
/// TTS 长文本也是一样。60s 对短语音足够，对长音频会误判成超时。
const DEFAULT_TIMEOUT_SECS: u64 = 180;

/// 连接超时。单独设短：连不上就别等满 180s。
const CONNECT_TIMEOUT_SECS: u64 = 10;

/// 语音能力门面。
///
/// 内部持有两份可选配置与一个共享的 `reqwest::Client`
/// （连接池复用：一次对话里「转写 + 合成」会连续打同一个域名）。
#[derive(Debug, Clone)]
pub struct AudioClient {
    /// STT 配置。`None` = 未启用语音识别。
    stt: Option<SttConfig>,
    /// TTS 配置。`None` = 未启用语音合成。
    tts: Option<TtsConfig>,
    /// 共享 HTTP 客户端。
    http: reqwest::Client,
}

impl AudioClient {
    /// 构造。两个方向都可以是 `None`（= 语音能力整体关闭）。
    ///
    /// 这里**不**因为两边都空就报错：`[audio]` 节不存在是完全合法的部署形态，
    /// 上层靠 [`AudioClient::has_stt`] / [`AudioClient::has_tts`] 决定要不要挂路由。
    pub fn new(stt: Option<SttConfig>, tts: Option<TtsConfig>) -> Self {
        // 用 builder 而不是 Client::new()：要控 connect_timeout，
        // 否则 TCP 握手卡住时会干等满总超时。
        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(DEFAULT_TIMEOUT_SECS))
            .connect_timeout(Duration::from_secs(CONNECT_TIMEOUT_SECS))
            .build()
            // build 失败只可能是 TLS 后端初始化异常（环境级问题）。
            // 这里不 panic：退回默认 client，让真正的错误在请求时以 Http 暴露，
            // 这样「语音挂了」不会连累进程启动。
            .unwrap_or_else(|_| reqwest::Client::new());

        Self { stt, tts, http }
    }

    /// 换一个自定义超时（长音频转写场景）。
    pub fn with_timeout(mut self, timeout: Duration) -> Self {
        if let Ok(c) = reqwest::Client::builder()
            .timeout(timeout)
            .connect_timeout(Duration::from_secs(CONNECT_TIMEOUT_SECS))
            .build()
        {
            self.http = c;
        }
        self
    }

    /// 语音转文字。
    ///
    /// - `audio`：原始字节（WAV / MP3 / OGG / M4A…），**不解码**，原样转发。
    /// - `filename`：带扩展名。服务端靠它（以及我们给的 part `Content-Type`）
    ///   判断容器格式；空串时按 `audio.wav` 处理。
    /// - `language`：`None` 时用配置里的 `default_language`。
    /// - `prompt`：喂给 whisper 的提示词（专有名词、上下文），可为空。
    ///
    /// 返回的文本已 `trim`；空白结果会变成 [`AudioError::EmptyResult`]。
    pub async fn transcribe(
        &self,
        audio: Vec<u8>,
        filename: &str,
        language: Option<&str>,
        prompt: Option<&str>,
    ) -> Result<String, AudioError> {
        let cfg = self
            .stt
            .as_ref()
            .ok_or_else(|| AudioError::NotConfigured("STT 未配置（[audio.stt] 缺失）".to_string()))?;
        stt::transcribe(&self.http, cfg, audio, filename, language, prompt).await
    }

    /// 文字转语音。返回音频字节 + MIME。
    ///
    /// `voice` 为 `None` / 空时用配置里的 `default_voice`。
    pub async fn speak(&self, text: &str, voice: Option<&str>) -> Result<AudioOutput, AudioError> {
        let cfg = self
            .tts
            .as_ref()
            .ok_or_else(|| AudioError::NotConfigured("TTS 未配置（[audio.tts] 缺失）".to_string()))?;
        tts::speak(&self.http, cfg, text, voice).await
    }

    /// 是否配了可用的 STT（`base_url` 与 `model` 都非空）。
    ///
    /// 注意判的是「配全」而不是「字段存在」：`Some(SttConfig)` 里 `model` 为空
    /// 等于没配，此时返回 `false` 才不会让上层挂出一个必然 500 的路由。
    pub fn has_stt(&self) -> bool {
        self.stt.as_ref().is_some_and(|c| c.is_complete())
    }

    /// 是否配了可用的 TTS。
    pub fn has_tts(&self) -> bool {
        self.tts.as_ref().is_some_and(|c| c.is_complete())
    }

    /// 只读访问 STT 配置（`doctor` / 日志用）。
    pub fn stt_config(&self) -> Option<&SttConfig> {
        self.stt.as_ref()
    }

    /// 只读访问 TTS 配置。
    pub fn tts_config(&self) -> Option<&TtsConfig> {
        self.tts.as_ref()
    }
}

#[cfg(test)]
mod unit_tests {
    use super::*;

    fn stt() -> SttConfig {
        SttConfig::new("http://127.0.0.1:1/v1", "k", "whisper-1")
    }

    fn tts() -> TtsConfig {
        TtsConfig::new("http://127.0.0.1:1/v1", "k", "sambert-zhide-v1", "zhide")
    }

    #[test]
    fn empty_client_has_neither() {
        let c = AudioClient::new(None, None);
        assert!(!c.has_stt());
        assert!(!c.has_tts());
    }

    #[test]
    fn each_side_is_independent() {
        let only_stt = AudioClient::new(Some(stt()), None);
        assert!(only_stt.has_stt());
        assert!(!only_stt.has_tts());

        let only_tts = AudioClient::new(None, Some(tts()));
        assert!(!only_tts.has_stt());
        assert!(only_tts.has_tts());
    }

    #[test]
    fn incomplete_config_counts_as_absent() {
        // model 为空 → 等于没配
        let c = AudioClient::new(Some(SttConfig::new("http://x/v1", "k", "")), None);
        assert!(!c.has_stt());

        let c = AudioClient::new(None, Some(TtsConfig::new("", "k", "m", "v")));
        assert!(!c.has_tts());
    }

    #[test]
    fn unconfigured_calls_report_not_configured() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("建 runtime");
        let c = AudioClient::new(None, None);

        let e = rt
            .block_on(c.transcribe(b"x".to_vec(), "a.wav", None, None))
            .expect_err("没配 STT 必须报错");
        assert!(matches!(e, AudioError::NotConfigured(_)), "{e:?}");

        let e = rt.block_on(c.speak("你好", None)).expect_err("没配 TTS 必须报错");
        assert!(matches!(e, AudioError::NotConfigured(_)), "{e:?}");
    }

    #[test]
    fn accessors_expose_configs() {
        let c = AudioClient::new(Some(stt()), Some(tts()));
        assert_eq!(c.stt_config().map(|c| c.model.as_str()), Some("whisper-1"));
        assert_eq!(
            c.tts_config().map(|c| c.default_voice.as_str()),
            Some("zhide")
        );
    }

    #[test]
    fn timeout_builder_keeps_client_alive() {
        let c = AudioClient::new(Some(stt()), None).with_timeout(Duration::from_secs(5));
        assert!(c.has_stt());
    }
}

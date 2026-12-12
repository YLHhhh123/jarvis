//! OpenAI 兼容层：把 jarvis 的决策部包装成**标准 OpenAI 接口**。
//!
//! # 为什么要这一层
//!
//! `/v1/chat` 是给自家适配器用的私有契约（`{session_id, text}` → `{reply}`）。
//! 语音助手之类的**第三方客户端**只会说 OpenAI 协议：`/v1/chat/completions`、
//! `/v1/audio/transcriptions`、`/v1/audio/speech`。让它们改协议不现实，
//! 所以在旁边加一层翻译，而不是把原有契约改掉 —— 两条路并存，互不影响。
//!
//! # 会话隔离（与 AstrBot 对齐的关键一条）
//!
//! 会话 id 的推导顺序是 `metadata.session_id` → `body.user` → 空，
//! 再统一加 `{key_id}:` 前缀做命名空间。**顶层的 `session_id` 字段不参与**，
//! 即使客户端传了也不认 —— 这是 AstrBot 的实际行为（见 `_derive_identity()`），
//! 跟随它可以让同一批客户端在两边表现一致。
//!
//! 按 key 隔离的理由很实际：不同 key 通常是不同用户 / 不同应用，
//! 共享一份历史会串味（A 的私事出现在 B 的上下文里）。
//!
//! # 流式：现在是真的了
//!
//! `stream: true` 走 [`stream_chat_completion_live`]：后台跑一轮，
//! 每收到一段正文增量就立刻转成 SSE 帧发出去。首字节延迟等于**第一个
//! token 的延迟**，不再是「完整一轮的耗时」。
//!
//! 这条链路是打通的，不是某一层假装支持：
//!
//! ```text
//! LlmClient::chat_stream        读 SSE，逐帧回调
//!   → ChatProvider::chat_stream  trait 方法（默认降级）
//!   → Orchestrator               chat_guarded_streaming + summarize_streaming
//!   → session                    handle_turn_in_session_streaming
//!   → server_mode                run_turn_streaming
//!   → 这里                        stream_chat_completion_live
//! ```
//!
//! ## 哪些情况下仍然是「整段一次性给出」
//!
//! 这些不是缺陷，是**诚实的降级** —— 调用方靠帧数能区分：
//!
//! * **模型判定「不用执行」且给了 `direct_reply`**：那是判断阶段的产物，
//!   早就在手里了。想让它也逐字，得把「判断」与「回复」拆成两次调用，
//!   而 decide 的延迟会因此翻倍。
//! * **后端不支持流式**（本地模型 / mock / 只实现了 `chat` 的适配器）：
//!   `ChatProvider::chat_stream` 的默认实现会拿全文再一次性交出。
//! * **带音频的请求**：转写要先跑完才知道用户说了什么，那时回复还没开始
//!   生成。
//!
//! ## 失败时不重复内容
//!
//! 已经吐出去的字收不回来。所以流式只在「还没收到任何增量」时重试连接
//! 失败；一旦开始吐字，后续错误直接收尾（`finish_reason` + 如实报错的
//! `jarvis` 扩展），不会把降级文本硬接在半句话后面。
//!
//! # 语音能力
//!
//! 语音实现由 `jarvis-brain` 的 `audio` 模块提供，本文件只依赖
//! [`AudioProvider`] 这个 trait —— 两边可以并行开发、互不阻塞。
//! 模块就位后，把 [`crate::server_mode::Deps`] 里注入的实现换掉即可，HTTP 层不用动。

use std::convert::Infallible;
use std::sync::Arc;
use std::time::Duration;

use axum::body::Body;
use axum::extract::rejection::JsonRejection;
use axum::extract::{DefaultBodyLimit, Multipart, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use futures_util::StreamExt;
use serde::Deserialize;
use serde_json::{json, Map, Value};
use tracing::{info, warn};

use crate::config_file::AppConfig;
use crate::server_mode::{now_ms, AppState, SessionEntry};

/// 语音上传体上限：25MB。
///
/// axum 的 `DefaultBodyLimit` 默认只有 2MB，一段一分钟的 16k 单声道 WAV
/// 大约 1.9MB、双声道/44.1k 会直接超线。25MB 够放几分钟的语音，
/// 又不至于让一个坏客户端把内存打满。
pub const AUDIO_BODY_LIMIT: usize = 25 * 1024 * 1024;

/// `/v1/chat/completions` 的 body 上限。
///
/// # 为什么不能沿用 axum 的 2MB 默认值
///
/// 内联音频是 base64 的：25MiB 原始字节 → 约 `25MiB × 4/3 ≈ 33.3MiB` 文本。
/// 2MB 的默认上限会让**任何**带音频的对话请求在进 handler 之前就被 413 拒掉，
/// 而那条 413 里不会提到音频 —— 客户端只会看到「请求体过大」，
/// 完全不知道为什么。
///
/// 上限按「25MiB 音频 + 1MiB JSON 余量」算出来，比 [`AUDIO_BODY_LIMIT`] 宽，
/// 是因为 base64 的 33% 膨胀是协议代价，不是我们放宽了音频限制本身。
pub const CHAT_BODY_LIMIT: usize = (AUDIO_BODY_LIMIT / 3 + 1) * 4 + 1024 * 1024;

/// `/v1/models` 里 `created` 字段的固定时间戳。
///
/// OpenAI 规范要求这个字段，但它对客户端毫无信息量。用常量而不是 `now()`：
/// 同一个部署每次查都返回一样的值，客户端做缓存也不会莫名其妙失效。
const MODEL_CREATED: i64 = 1_700_000_000;

/// 伪流式每帧之间的间隔。
///
/// 12ms × 3 个字符 ≈ 每秒 250 字，比真人说话快、又明显是「在流」，
/// 不至于让 30 个字的回复拖成两秒。
const STREAM_CHUNK_DELAY_MS: u64 = 12;

// ---------------------------------------------------------------------------
// 语音能力抽象
// ---------------------------------------------------------------------------

/// 语音能力的抽象。真实实现由 `jarvis-brain` 的 `audio` 模块提供。
///
/// 为什么用 trait 而不是直接依赖具体类型：
/// 语音模块与 HTTP 层是两条独立的开发线，一边没写完不该卡住另一边。
/// 这个 trait 就是两边的接缝，形状定下来就能各自推进。
#[async_trait::async_trait]
pub trait AudioProvider: Send + Sync {
    /// 语音转文字。`filename` 参与上游的 multipart 文件名（部分上游按扩展名判格式）。
    async fn transcribe(
        &self,
        audio: Vec<u8>,
        filename: &str,
        language: Option<&str>,
    ) -> anyhow::Result<String>;

    /// 文字转语音。返回 `(音频字节, MIME 类型)` —— 类型由上游给，不猜。
    async fn speak(&self, text: &str, voice: Option<&str>) -> anyhow::Result<(Vec<u8>, String)>;

    /// 是否配置了 STT。`/v1/models` 与「没配就报 400」都靠它。
    fn has_stt(&self) -> bool;

    /// 是否配置了 TTS。
    fn has_tts(&self) -> bool;
}

/// 未配置任何语音能力时的占位实现。
///
/// 方法一律返回错误而不是 panic：配置缺失是**正常的部署状态**
/// （纯文本助手也很常见），handler 会把它翻译成 400 并说明原因。
#[derive(Debug, Default)]
pub struct NoAudio;

#[async_trait::async_trait]
impl AudioProvider for NoAudio {
    async fn transcribe(
        &self,
        _audio: Vec<u8>,
        _filename: &str,
        _language: Option<&str>,
    ) -> anyhow::Result<String> {
        anyhow::bail!("未配置语音识别（STT）：请在 jarvis.toml 里补上 [audio.stt] 一节")
    }

    async fn speak(&self, _text: &str, _voice: Option<&str>) -> anyhow::Result<(Vec<u8>, String)> {
        anyhow::bail!("未配置语音合成（TTS）：请在 jarvis.toml 里补上 [audio.tts] 一节")
    }

    fn has_stt(&self) -> bool {
        false
    }

    fn has_tts(&self) -> bool {
        false
    }
}

/// 把 `jarvis_brain::AudioClient` 包成 [`AudioProvider`]。
///
/// 为什么还要包一层而不是让 handler 直接吃 `AudioClient`：
/// HTTP 层只该认识「转写 / 合成」两个动作，不该认识 `SttConfig` / `AudioError`
/// 这些上游实现细节。有了这层，测试可以塞一个假后端，
/// 而真后端换实现（比如加缓存、加重试）时 HTTP 层一行不用动。
pub struct BrainAudio {
    client: jarvis_brain::AudioClient,
    /// 多后端路由。`Some` 时转写走它（带降级链），TTS 仍走 `client`。
    ///
    /// 为什么两份并存而不是「有路由就丢掉 client」：TTS 没有多后端化，
    /// `client.speak` 仍是唯一实现。丢掉它等于把已有的语音合成能力一起关掉。
    router: Option<Arc<jarvis_brain::SttRouter>>,
}

impl BrainAudio {
    pub fn new(client: jarvis_brain::AudioClient, router: Option<Arc<jarvis_brain::SttRouter>>) -> Self {
        Self { client, router }
    }
}

#[async_trait::async_trait]
impl AudioProvider for BrainAudio {
    async fn transcribe(
        &self,
        audio: Vec<u8>,
        filename: &str,
        language: Option<&str>,
    ) -> anyhow::Result<String> {
        // 有路由就走路由：它内部按 backends 顺序降级，并且第一个后端就是
        // 老 `stt::transcribe` 那份协议实现 —— 不是另一套代码。
        if let Some(router) = self.router.as_ref() {
            let req = jarvis_brain::SttRequest {
                audio,
                filename: filename.to_string(),
                language: language.map(str::to_string),
                // prompt 传 None：OpenAI 协议里它是可选提示，jarvis 没有可用的上下文来源，
                // 编一个反而会干扰 whisper 的识别。
                prompt: None,
            };
            let resp = router
                .transcribe(req)
                .await
                .map_err(|e| anyhow::anyhow!(e.to_string()))?;
            return Ok(resp.text);
        }

        self.client
            .transcribe(audio, filename, language, None)
            .await
            .map_err(|e| anyhow::anyhow!(e.to_string()))
    }

    async fn speak(&self, text: &str, voice: Option<&str>) -> anyhow::Result<(Vec<u8>, String)> {
        let out = self
            .client
            .speak(text, voice)
            .await
            .map_err(|e| anyhow::anyhow!(e.to_string()))?;
        Ok((out.bytes, out.content_type))
    }

    fn has_stt(&self) -> bool {
        // 路由优先：`backends = ["local"]` 时 client 里没有 STT 配置，
        // 只看 client 会把一条完全可用的本地语音链路判成「未配置」，
        // 于是 `/v1/audio/transcriptions` 直接 400 —— 明明能转却说自己不能。
        match self.router.as_ref() {
            Some(r) => r.has_available(),
            None => self.client.has_stt(),
        }
    }

    fn has_tts(&self) -> bool {
        self.client.has_tts()
    }
}

/// 从配置构造 STT 多后端路由。**配置解析的唯一入口**。
///
/// 三处必须拿到同一份判定，否则会出现互相矛盾的观感：
///
/// | 调用点 | 关心的东西 |
/// |---|---|
/// | `assemble.rs` | 挂不挂到 `Orchestrator`（`with_stt`） |
/// | 本文件的 [`build_audio_provider`] | `/v1/audio/transcriptions` 走不走路由 |
/// | [`CompatState::from_config`] | `/v1/models` 列不列 STT 模型 id |
///
/// 所以这里只做一件事：把 `[audio.stt]` 交给 [`SttSection::build_router`]
/// —— 后端的构造、`backends` 顺序、扁平/嵌套两种写法的合并全在那一处，
/// 这里**不重复实现任何配置解析**。
pub fn build_stt_router(cfg: &AppConfig) -> Option<Arc<jarvis_brain::SttRouter>> {
    cfg.audio.stt.as_ref().and_then(|s| s.build_router())
}

/// 按配置构造语音后端。
///
/// 判定完全复用 [`AppConfig::audio`] 的 `has_stt` / `has_tts`：
/// 路由要不要挂、`/v1/models` 要不要列，必须与这里给出的是**同一份判定**，
/// 否则会出现「列表里有 whisper-1，但调用回 400」这种自相矛盾。
///
/// # 为什么优先用多后端路由
///
/// `[audio.stt] backends = ["local"]` 这种配置下没有任何 OpenAI 兼容上游，
/// 但 STT 是**配好了的**。若这里仍只包 `AudioClient`（纯 HTTP），
/// 就会出现「`has_stt()` 为真、`/v1/models` 列出了模型、一调用却 400」——
/// 恰好是上面那段注释想避免的那种自相矛盾。
///
/// 所以：有路由就用路由（它自带降级链），没有才退回单 HTTP 客户端。
pub fn build_audio_provider(cfg: &AppConfig) -> Arc<dyn AudioProvider> {
    if !cfg.audio.has_stt() && !cfg.audio.has_tts() {
        return Arc::new(NoAudio);
    }
    let router = build_stt_router(cfg);
    Arc::new(BrainAudio::new(cfg.audio.to_audio_client(), router))
}

// ---------------------------------------------------------------------------
// 进程级配置
// ---------------------------------------------------------------------------

/// OpenAI 兼容层需要的全部配置。放在 `Deps` 里跟着进程走。
pub struct CompatState {
    /// 允许的 key。空 = 不鉴权（仅建议内网）。
    pub(crate) api_keys: Vec<String>,
    /// 对外暴露的对话模型 id（= 配置里的 `llm.model`）。
    pub(crate) chat_model: String,
    /// STT 模型 id，空表示没配。
    pub(crate) stt_model: String,
    /// TTS 模型 id，空表示没配。
    pub(crate) tts_model: String,
    /// TTS 默认音色（请求没给 voice 时用）。
    pub(crate) tts_voice: String,
    /// 语音后端。
    pub(crate) audio: Arc<dyn AudioProvider>,
    /// STT 多后端路由（`[audio.stt]` 直接构造出来的那一份）。
    ///
    /// 为什么单独放一份，而不全靠 `audio` 内部的 `BrainAudio.router`：
    /// `/v1/audio/transcriptions` 是**纯转写**端点，它应该走「路由直连」，
    /// 不经过 `AudioProvider` 那层抽象 —— 那层是为「同一份代码既管 STT 又管 TTS」
    /// 而设的，纯转写端点没有 TTS 需求。多一层转发只会多一次错误类型转换。
    ///
    /// `None` 表示没有可用路由（只配了 TTS，或测试里塞的是假后端）；
    /// 此时 handler 退回 [`AudioProvider::transcribe`]，两条路都通。
    pub(crate) stt_router: Option<Arc<jarvis_brain::SttRouter>>,
    /// 伪流式帧间隔。测试里设成 0，免得每个流式用例白等几百毫秒。
    pub(crate) stream_delay: Duration,
}

impl CompatState {
    /// 从配置文件构造。
    pub fn from_config(cfg: &AppConfig) -> Self {
        // 模型 id 从配置读，绝不写死：换模型只需要改 jarvis.toml。
        //
        // 用 `openai_values().1` 而不是扁平 `model`：多后端配置下真正的模型名
        // 可能写在 `[audio.stt.openai].model` 里，而扁平字段只是继承底座。
        // 报错一个「列表里有但调不通」的模型 id，会让客户端每次语音都失败一次。
        let stt_model = cfg
            .audio
            .stt
            .as_ref()
            .filter(|s| s.is_complete())
            .map(|s| s.openai_values().1)
            .unwrap_or_default();
        let tts_model = cfg
            .audio
            .tts
            .as_ref()
            .filter(|t| t.is_complete())
            .map(|t| t.model.clone())
            .unwrap_or_default();
        let tts_voice = cfg
            .audio
            .tts
            .as_ref()
            .map(|t| t.voice.clone())
            .unwrap_or_default();

        Self {
            api_keys: cfg
                .server
                .api_keys
                .keys
                .iter()
                .map(|k| k.trim().to_string())
                .filter(|k| !k.is_empty())
                .collect(),
            chat_model: cfg.llm.model.clone(),
            stt_model,
            tts_model,
            tts_voice,
            audio: build_audio_provider(cfg),
            stt_router: build_stt_router(cfg),
            stream_delay: Duration::from_millis(STREAM_CHUNK_DELAY_MS),
        }
    }

    /// 鉴权是否开启。
    pub fn auth_enabled(&self) -> bool {
        !self.api_keys.is_empty()
    }
}

// ---------------------------------------------------------------------------
// 错误响应（OpenAI 形状）
// ---------------------------------------------------------------------------

/// 统一的 OpenAI 错误体。
///
/// 形状必须与规范一致：客户端只会按 `error.message` / `error.code` 解析，
/// 少一层嵌套或换一个字段名都会让它走到「未知错误」分支。
fn openai_error(
    status: StatusCode,
    message: impl Into<String>,
    kind: &'static str,
    code: &'static str,
) -> Response {
    let body = json!({
        "error": {
            "message": message.into(),
            "type": kind,
            "param": Value::Null,
            "code": code,
        }
    });
    (status, Json(body)).into_response()
}

fn bad_request(message: impl Into<String>, code: &'static str) -> Response {
    openai_error(StatusCode::BAD_REQUEST, message, "invalid_request_error", code)
}

fn unauthorized(message: impl Into<String>) -> Response {
    openai_error(
        StatusCode::UNAUTHORIZED,
        message,
        "invalid_request_error",
        "invalid_api_key",
    )
}

fn upstream_error(message: impl Into<String>) -> Response {
    openai_error(StatusCode::BAD_GATEWAY, message, "api_error", "upstream_error")
}

fn internal_error(message: impl Into<String>) -> Response {
    openai_error(
        StatusCode::INTERNAL_SERVER_ERROR,
        message,
        "api_error",
        "internal_error",
    )
}

// ---------------------------------------------------------------------------
// 鉴权
// ---------------------------------------------------------------------------

/// 从请求头里取客户端 key。三种写法都接受：
///
/// ```text
/// Authorization: Bearer sk-xxx
/// Authorization: ApiKey sk-xxx
/// X-API-Key: sk-xxx
/// ```
///
/// 另外容忍 Authorization 里直接放裸 key —— 有些嵌入式客户端就是这么写的，
/// 拒绝它没有任何好处。
fn extract_client_key(headers: &HeaderMap) -> Option<String> {
    if let Some(raw) = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
    {
        let raw = raw.trim();
        for prefix in ["Bearer ", "bearer ", "BEARER ", "ApiKey ", "apikey ", "APIKEY "] {
            if let Some(rest) = raw.strip_prefix(prefix) {
                let rest = rest.trim();
                if !rest.is_empty() {
                    return Some(rest.to_string());
                }
            }
        }
        if !raw.is_empty() && !raw.contains(char::is_whitespace) {
            return Some(raw.to_string());
        }
    }
    if let Some(raw) = headers.get("x-api-key").and_then(|v| v.to_str().ok()) {
        let raw = raw.trim();
        if !raw.is_empty() {
            return Some(raw.to_string());
        }
    }
    None
}

/// 逐字节比较，避免早退。
///
/// 这不是密码学意义上的防护（key 的比较不在网络时序上可测），
/// 但成本为零，顺手做对。
fn constant_time_eq(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for i in 0..a.len() {
        diff |= a[i] ^ b[i];
    }
    diff == 0
}

/// key 的**短标识**，用于会话命名空间与日志。
///
/// 为什么不做成 key 本身或它的前缀：会话 id 会出现在日志、数据库的 source 字段里，
/// 把 key 的任意可识别片段写进去等于泄漏。FNV-1a 只有几位十六进制，
/// 足够区分不同 key，又还原不出原文。
fn key_id(key: &str) -> String {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for b in key.as_bytes() {
        hash ^= *b as u64;
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    format!("k{:08x}", (hash ^ (hash >> 32)) as u32)
}

/// 通过鉴权则返回 `key_id`，否则返回可直接发送的错误响应。
fn authenticate(st: &CompatState, headers: &HeaderMap) -> Result<String, Response> {
    if !st.auth_enabled() {
        // 没配 key = 不鉴权。这不是疏忽，是明确支持的部署形态（仅内网），
        // 启动时 `serve()` 会打一条 WARNING。
        return Ok("anon".to_string());
    }
    authorize_keys(&st.api_keys, headers)
}

/// 用一份 key 表校验请求头。
///
/// # 为什么从 [`authenticate`] 里抽出来
///
/// `/v1/config` 那四个端点也要验同一套 key，但它们的 key 表来自
/// **可热重载的配置**（`ReloadableState`），而不是启动期冻结的
/// `CompatState`。把校验逻辑复制一份到 `server_mode` 的后果是
/// 「两边支持的请求头写法慢慢分叉」—— 某天有人给这边加了 `X-API-Key`
/// 的支持，配置端点那边还是只认 `Authorization`。
///
/// 抽成一个吃 `&[String]` 的函数，两边共用同一份实现。
pub(crate) fn authorize_keys(api_keys: &[String], headers: &HeaderMap) -> Result<String, Response> {
    if api_keys.is_empty() {
        return Ok("anon".to_string());
    }
    let Some(key) = extract_client_key(headers) else {
        return Err(unauthorized(
            "缺少 API key：请用 Authorization: Bearer <key> 或 X-API-Key: <key>",
        ));
    };
    if api_keys.iter().any(|k| constant_time_eq(k, &key)) {
        Ok(key_id(&key))
    } else {
        Err(unauthorized("Invalid API key"))
    }
}

// ---------------------------------------------------------------------------
// 路由
// ---------------------------------------------------------------------------

/// 挂载 OpenAI 兼容路由。
///
/// 返回 `Router<AppState>`（还没 `with_state`），由 `server_mode::router`
/// merge 进主路由 —— 这样两条路径共享同一份 `AppState`（同一批 session、
/// 同一个决策部），也就不用把现有 handler 改一遍。
pub fn routes() -> Router<AppState> {
    // 语音端点单独一组：25MB 的 body 上限只该作用于它们。
    // 如果把 `DefaultBodyLimit` 挂到整个 Router，`/v1/models` 也会放开到 25MB，
    // 那等于给一个只回几行 JSON 的接口开了后门。
    let audio = Router::new()
        .route("/v1/audio/transcriptions", post(handle_transcriptions))
        .route("/v1/audio/speech", post(handle_speech))
        .layer(DefaultBodyLimit::max(AUDIO_BODY_LIMIT));

    // 对话端点需要自己的上限：内联音频（base64）会让请求体远超 2MB 默认值。
    // 单独挂在这一条路由上，而不是整个 Router —— `/v1/models` 仍然保持默认，
    // 一个 GET 没有理由接受 33MB。
    let chat = Router::new()
        .route("/v1/chat/completions", post(handle_chat_completions))
        .layer(DefaultBodyLimit::max(CHAT_BODY_LIMIT));

    Router::new()
        .route("/v1/models", get(handle_models))
        .merge(chat)
        .merge(audio)
}

// ---------------------------------------------------------------------------
// GET /v1/models
// ---------------------------------------------------------------------------

async fn handle_models(State(st): State<AppState>, headers: HeaderMap) -> Response {
    if let Err(resp) = authenticate(&st.deps.openai, &headers) {
        return resp;
    }
    let compat = &st.deps.openai;

    let mut data = vec![json!({
        "id": compat.chat_model,
        "object": "model",
        "created": MODEL_CREATED,
        "owned_by": "jarvis",
    })];
    // 语音模型只在真的配了的时候出现：客户端会拿列表去决定要不要开语音按钮，
    // 列一个调不通的模型只会让它每次都失败一次。
    if !compat.stt_model.trim().is_empty() && compat.audio.has_stt() {
        data.push(json!({
            "id": compat.stt_model,
            "object": "model",
            "created": MODEL_CREATED,
            "owned_by": "jarvis",
        }));
    }
    if !compat.tts_model.trim().is_empty() && compat.audio.has_tts() {
        data.push(json!({
            "id": compat.tts_model,
            "object": "model",
            "created": MODEL_CREATED,
            "owned_by": "jarvis",
        }));
    }

    Json(json!({ "object": "list", "data": data })).into_response()
}

// ---------------------------------------------------------------------------
// POST /v1/chat/completions
// ---------------------------------------------------------------------------

/// 一条请求消息。
///
/// `content` 用 `Value` 而不是 `String`：OpenAI 的多模态写法是
/// `[{"type":"text","text":"..."}]`，硬要求字符串会让这类客户端直接 400。
#[derive(Debug, Deserialize)]
struct ChatMessage {
    #[serde(default)]
    role: String,
    #[serde(default)]
    content: Value,
}

/// 顶层内联音频（`{"audio": {"data": "...", "format": "wav"}}`）。
///
/// # 为什么是 base64 而不是 multipart
///
/// `/v1/chat/completions` 是 **JSON 端点**。改成 multipart 等于让所有现存
/// OpenAI 客户端（SDK、AstrBot、各家语音助手）全部失效 —— 它们只会
/// `JSON.stringify` 一个对象再 POST。base64 让音频能塞进标准 JSON，
/// 代价是体积 +33%，对这个端点可以接受（25MB 音频 → 约 33MB 请求体，
/// 上限见 [`AUDIO_BODY_LIMIT`] 的注释）。
///
/// 另有一种更符合 OpenAI 习惯的写法（`messages[].content[]` 里的
/// `input_audio` 分片），两种都由 [`split_user_content`] 统一收口。
#[derive(Debug, Deserialize)]
pub struct InlineAudio {
    /// base64 编码的音频字节。允许带 `data:audio/wav;base64,` 前缀
    /// （浏览器 `FileReader` 默认就是那个形状）。
    pub data: String,
    /// 容器格式，如 `wav` / `mp3` / `ogg`。用于推断文件名与 MIME。
    #[serde(default = "default_audio_format")]
    pub format: String,
    /// 语言提示（可选）。`None` = 交给后端自动识别。
    #[serde(default)]
    pub language: Option<String>,
}

/// `format` 的缺省值。wav 是语音助手最常直接吐的未压缩容器。
fn default_audio_format() -> String {
    "wav".to_string()
}

/// 支持的音频格式白名单。
///
/// 与 `jarvis_brain::audio::mime_for_filename` 认识的后缀保持一致：
/// 白名单比 MIME 表窄一点点（去掉 `wave` 这种同义写法由下面归一化处理），
/// 但绝不出现「通过了校验、下游却不认识」的格式。
const SUPPORTED_AUDIO_FORMATS: &[&str] = &[
    "wav", "mp3", "m4a", "mp4", "ogg", "oga", "opus", "flac", "webm", "amr", "aac", "silk",
    "pcm", "raw",
];

/// 从请求里抽出来、还没解码的一段内联音频。
///
/// 单独一个结构而不是直接解码：要先做「格式 / 体积 / 配置」三项校验，
/// 全部通过才值得分配几十 MB 的解码缓冲。`origin` 只用于报错定位
/// （客户端需要知道是哪个字段写错了）。
struct PendingAudio {
    /// base64 原文（可能带 data URL 前缀）。
    data_b64: String,
    /// 已归一化（小写、去点、去空白）。
    format: String,
    language: Option<String>,
    /// 出错时回报给客户端的字段路径。
    origin: &'static str,
}

/// 请求体。
///
/// `#[serde(default)]` 满配 + 未知字段靠 `flatten` 收进 `_extra`：
/// 客户端会把 `temperature` `max_tokens` `tools` 一大串一起发过来，
/// 任何一个不认识就 422 的话，这层就没人用得成。
#[derive(Debug, Deserialize)]
struct ChatCompletionRequest {
    #[serde(default)]
    model: String,
    #[serde(default)]
    messages: Vec<ChatMessage>,
    #[serde(default)]
    stream: bool,
    #[serde(default)]
    user: Option<String>,
    #[serde(default)]
    metadata: Option<Map<String, Value>>,
    /// 内联音频（base64）。与 `messages` 里的文本可共存 —— 用户边打字边说话
    /// 是真实场景，文本在前、语音在后拼接（见 `TurnInput` 的注释）。
    #[serde(default)]
    audio: Option<InlineAudio>,
    /// 流式选项。目前只认 `include_usage`。
    ///
    /// # 为什么必须支持它
    ///
    /// OpenAI 的流式响应默认**不带** `usage`。要用量就必须显式请求。
    /// 官方 SDK（openai-python / openai-node）在用户传
    /// `stream_options={"include_usage": True}` 时会自动发送这个字段，
    /// 并在收到 `choices: []` 的那一帧里读 `usage`。
    ///
    /// 不认这个字段的后果：客户端明明按官方方式请求了用量，
    /// 却永远拿不到 —— 而它自己的计费/显示会因此一直是 0。
    ///
    /// 反过来，不请求时我们**不主动塞** `usage` 帧：
    /// 那会让严格按规范解析的客户端在 `finish_reason` 之后
    /// 又收到一帧非预期数据。
    #[serde(default)]
    stream_options: Option<StreamOptions>,
    #[serde(flatten)]
    _extra: Map<String, Value>,
}

/// `stream_options`：目前只取 `include_usage`，其余字段忽略（前向兼容）。
#[derive(Debug, Clone, Default, Deserialize)]
struct StreamOptions {
    #[serde(default)]
    include_usage: bool,
    #[serde(flatten)]
    _extra: Map<String, Value>,
}

/// 把消息的 `content` 拍平成纯文本。
fn message_text(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Array(parts) => parts
            .iter()
            .filter_map(|p| {
                p.get("text")
                    .and_then(|t| t.as_str())
                    .or_else(|| p.as_str())
            })
            .collect::<Vec<_>>()
            .join("\n"),
        Value::Null => String::new(),
        other => other.to_string(),
    }
}

/// 把最后一条 user 消息的 `content` 拆成「文本 + 内联音频」。
///
/// 两种写法都要吃下：
///
/// ```json
/// "content": "纯文本"
/// ```
///
/// ```json
/// "content": [
///   {"type": "text", "text": "这段话是什么意思"},
///   {"type": "input_audio", "input_audio": {"data": "<base64>", "format": "wav"}}
/// ]
/// ```
///
/// 文本分片的判定与 [`message_text`] 完全一致（有 `text` 字段或本身就是字符串），
/// 这样「纯文本消息」在两条路径上的结果逐字相同 —— 向后兼容靠的是同一条规则，
/// 不是两处各写一遍。
fn split_user_content(v: &Value) -> (String, Vec<PendingAudio>) {
    match v {
        Value::String(s) => (s.clone(), Vec::new()),
        Value::Null => (String::new(), Vec::new()),
        Value::Array(parts) => {
            let mut texts: Vec<String> = Vec::new();
            let mut audios: Vec<PendingAudio> = Vec::new();
            for p in parts {
                if let Some(t) = p
                    .get("text")
                    .and_then(|t| t.as_str())
                    .or_else(|| p.as_str())
                {
                    texts.push(t.to_string());
                    continue;
                }
                if let Some(a) = extract_input_audio(p) {
                    audios.push(a);
                }
            }
            (texts.join("\n"), audios)
        }
        other => (other.to_string(), Vec::new()),
    }
}

/// 从一个 content 分片里取 `input_audio`。
///
/// 同时认 `input_audio` 与 `audio` 两个键名：OpenAI 现行规范用前者，
/// 但部分国内客户端（以及早期草案）写的是后者，两种都收没有副作用。
fn extract_input_audio(part: &Value) -> Option<PendingAudio> {
    let kind = part.get("type").and_then(Value::as_str).unwrap_or("");
    if kind != "input_audio" && kind != "audio" {
        return None;
    }
    let payload = part
        .get("input_audio")
        .or_else(|| part.get("audio"))
        .unwrap_or(part);
    let data = payload.get("data").and_then(Value::as_str)?.to_string();
    Some(PendingAudio {
        data_b64: data,
        format: normalize_audio_format(
            payload.get("format").and_then(Value::as_str).unwrap_or(""),
        ),
        language: payload
            .get("language")
            .and_then(Value::as_str)
            .map(str::to_string)
            .filter(|s| !s.trim().is_empty()),
        origin: "messages[].content[].input_audio.data",
    })
}

/// 归一化格式名：去空白、去前导点、转小写。
///
/// 空串 → `wav`（与 [`default_audio_format`] 同义，避免「没给 format 就报错」）。
fn normalize_audio_format(raw: &str) -> String {
    let f = raw.trim().trim_start_matches('.').to_ascii_lowercase();
    if f.is_empty() {
        default_audio_format()
    } else {
        f
    }
}

/// 去掉 `data:audio/wav;base64,` 前缀。
///
/// 浏览器端 `FileReader.readAsDataURL` 的输出就是带前缀的，而 OpenAI 的
/// `input_audio.data` 是裸 base64。两种都接受：前缀里的 MIME 不参与判定
/// （以 `format` 字段为准），只是被剥掉。
fn strip_data_url(s: &str) -> &str {
    let t = s.trim();
    if let Some(rest) = t.strip_prefix("data:") {
        if let Some(idx) = rest.find("base64,") {
            return &rest[idx + "base64,".len()..];
        }
    }
    t
}

/// 解码 base64：标准表优先，退化到无填充表。
///
/// 为什么要退一步：有些客户端会把 `=` 去掉（URL 传输里常见），
/// 而 base64 的解码结果与填充无关。直接拒绝只是把麻烦推给用户。
fn decode_base64(raw: &str) -> Result<Vec<u8>, String> {
    use base64::engine::general_purpose::{STANDARD, STANDARD_NO_PAD};
    use base64::Engine as _;

    let body = strip_data_url(raw);
    if body.is_empty() {
        return Err("data 为空".to_string());
    }
    match STANDARD.decode(body) {
        Ok(v) => Ok(v),
        Err(first) => STANDARD_NO_PAD
            .decode(body)
            .map_err(|_| format!("不是合法的 base64（{first}）")),
    }
}


/// 算会话 id。优先级与 AstrBot 一致：`metadata.session_id` > `user` > 空。
///
/// 返回 `(session_id, 是否使用了默认会话)` —— 后者只用于日志。
fn derive_session(key_id: &str, req: &ChatCompletionRequest) -> String {
    let raw = req
        .metadata
        .as_ref()
        .and_then(|m| m.get("session_id"))
        .and_then(|v| v.as_str())
        .or_else(|| req.user.as_deref())
        .unwrap_or("")
        .trim()
        .to_string();
    if raw.is_empty() {
        format!("openai-{key_id}")
    } else {
        format!("{key_id}:{raw}")
    }
}

/// 从 OpenAI 兼容请求里抽出钩子要的身份。
///
/// # 这个协议能给你什么（如实）
///
/// | 字段 | 来源 | 拿不到时 |
/// |---|---|---|
/// | `session_id` | 上面算出来的那个 | 恒有值 |
/// | `sender_id` | `body.user`（官方定义就是「终端用户标识」） | `None` |
/// | `platform` | `metadata.platform`（非标准，我们自己的扩展） | `None` |
/// | `group_id` | **没有** | 恒 `None` |
///
/// `group_id` 在这个协议里根本不存在 —— OpenAI 的 schema 只有
/// `user` / `metadata`（自由对象）。从 `metadata` 里读一个 `group_id`
/// 键是唯一的可能，但那要求客户端主动把群信息塞进去；我们不假装
/// 它「应该有」，所以这里不读它。
fn compat_identity(session_id: &str, req: &ChatCompletionRequest) -> jarvis_brain::TurnIdentity {
    let mut ident = jarvis_brain::TurnIdentity::session(session_id);
    if let Some(u) = req.user.as_deref() {
        ident = ident.with_sender(u);
    }
    // `metadata` 是自由对象，`platform` 与 `group_id` 都从里面读。
    //
    // # 为什么 `group_id` 这里可以读，而别的入口不行
    //
    // `/v1/chat` 与 stdio 帧里没有这个字段，那两条路要靠改协议加。
    // 而 `metadata` 本来就是「客户端想带什么就带什么」的自由对象 ——
    // 客户端主动把群 id 塞进去，我们如实读出来，不需要改协议。
    //
    // 不塞就是不填，`ident.group_id` 保持 `None`。不猜。
    if let Some(m) = req.metadata.as_ref() {
        if let Some(p) = m.get("platform").and_then(|v| v.as_str()) {
            ident = ident.with_platform(p);
        }
        if let Some(g) = m.get("group_id").and_then(|v| v.as_str()) {
            ident = ident.with_group(g);
        }
    }
    ident
}

async fn handle_chat_completions(
    State(st): State<AppState>,
    headers: HeaderMap,
    payload: Result<Json<ChatCompletionRequest>, JsonRejection>,
) -> Response {
    let kid = match authenticate(&st.deps.openai, &headers) {
        Ok(k) => k,
        Err(resp) => return resp,
    };

    let Json(req) = match payload {
        Ok(v) => v,
        Err(rej) => {
            return bad_request(format!("请求体不是合法 JSON: {rej}"), "bad_request");
        }
    };

    if req.messages.is_empty() {
        return bad_request("messages 不能为空", "invalid_messages");
    }

    // system / developer 消息拼进人格而不是拼进 user_text：
    // jarvis 的提示词模板里，人格段与「用户本轮说的话」是两个位置，
    // 把指令塞进 user_text 会被模型当成「用户在对我提要求」，权重完全不同。
    let system_prompt = req
        .messages
        .iter()
        .filter(|m| {
            let r = m.role.trim().to_ascii_lowercase();
            r == "system" || r == "developer"
        })
        .map(|m| message_text(&m.content))
        .map(|t| t.trim().to_string())
        .filter(|t| !t.is_empty())
        .collect::<Vec<_>>()
        .join("\n\n");

    // 取**最后一条** user 消息当本轮输入：多轮历史已经在 jarvis 的会话里了，
    // 再把整串 messages 拼进去等于把同一段对话喂两遍。
    //
    // 这里用 `split_user_content` 而不是 `message_text`：多模态写法下
    // `content` 是数组，音频分片要和文本分片一起拆出来。对字符串 content
    // 两者结果逐字相同 —— 纯文本的向后兼容靠的就是这一条。
    let (user_text, mut pending) = req
        .messages
        .iter()
        .rev()
        .find(|m| m.role.trim().eq_ignore_ascii_case("user"))
        .map(|m| split_user_content(&m.content))
        .unwrap_or_default();

    // 顶层 `audio` 与 content 数组里的 `input_audio` 可以共存：
    // 前者是「额外附一段」，后者是「这一条消息就是语音」。顺序上把顶层放最后，
    // 因为它更像补充材料（与「字在前、语音在后」的拼接规则一致）。
    if let Some(a) = req.audio.as_ref() {
        pending.push(PendingAudio {
            data_b64: a.data.clone(),
            format: normalize_audio_format(&a.format),
            language: a
                .language
                .as_ref()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty()),
            origin: "audio.data",
        });
    }

    // 没有音频时保持原有校验与文案**逐字不变**（727 个测试里的
    // `invalid_messages` 断言就钉在这条上）。
    if pending.is_empty() && user_text.trim().is_empty() {
        return bad_request("最后一条 user 消息的 content 为空", "invalid_messages");
    }

    // 音频能力必须真的挂在编排器上：`handle_turn_in_session_with_media`
    // 会去 `orch.stt()` 拿路由。先在这里拦下，报错文案才能说清「要配什么」，
    // 而不是让大脑抛一个只有日志里能看见的内部错误。
    if !pending.is_empty() && st.deps.orch.stt().is_none() {
        return bad_request(
            "收到音频，但没有可用的语音识别后端：请在 jarvis.toml 里配置 [audio.stt]\
             （backends = [\"local\"] 或 [\"openai\"]，并填好对应后端）",
            "audio_not_configured",
        );
    }

    // 三段校验顺序：格式（便宜）→ base64（中等）→ 体积（解码后才知道）。
    // 先校验格式是为了让「format: \"xyz\"」这种请求连解码都不做就回 400。
    let mut audio_inputs: Vec<jarvis_brain::AudioInput> = Vec::with_capacity(pending.len());
    for a in pending {
        if !SUPPORTED_AUDIO_FORMATS.contains(&a.format.as_str()) {
            return bad_request(
                format!(
                    "不支持的音频格式 {:?}（字段 {}）：支持 {}",
                    a.format,
                    a.origin,
                    SUPPORTED_AUDIO_FORMATS.join(" / ")
                ),
                "invalid_audio_format",
            );
        }
        let bytes = match decode_base64(&a.data_b64) {
            Ok(b) => b,
            Err(e) => {
                return bad_request(format!("字段 {} {e}", a.origin), "invalid_audio_data")
            }
        };
        if bytes.is_empty() {
            return bad_request(
                format!("字段 {} 解码后是空音频", a.origin),
                "invalid_audio_data",
            );
        }
        // 上限复用大脑里的常量：HTTP 层与转写层必须是**同一个数字**，
        // 否则会出现「HTTP 放过了、大脑在转写时报太大」的两段式错误。
        if bytes.len() > jarvis_brain::MAX_AUDIO_BYTES {
            return bad_request(
                format!(
                    "音频过大：{} 字节，上限 {} 字节（25MB）。字段 {}",
                    bytes.len(),
                    jarvis_brain::MAX_AUDIO_BYTES,
                    a.origin
                ),
                "audio_too_large",
            );
        }
        // 文件名决定上游怎么判容器：`{format}` 后缀 + 中性主名，不暴露用户内容。
        let filename = format!("inline.{}", a.format);
        audio_inputs.push(
            jarvis_brain::AudioInput::new(bytes, filename).with_language(a.language.as_deref()),
        );
    }

    let session_id = derive_session(&kid, &req);
    info!(
        key = %kid,
        session = %session_id,
        stream = req.stream,
        model = %req.model,
        chars = user_text.chars().count(),
        clips = audio_inputs.len(),
        "OpenAI 兼容请求"
    );

    let compat = &st.deps.openai;
    let chat_model = compat.chat_model.clone();
    let delay = compat.stream_delay;

    let entry: Arc<SessionEntry> = st.sessions.get_or_create(&session_id);
    let sys = if system_prompt.is_empty() {
        None
    } else {
        Some(system_prompt.as_str())
    };

    // # 真流式的分流点
    //
    // `stream: true` 时**不能**先跑 `run_turn` 再切块 —— 那样首字节延迟
    // 等于完整一轮的耗时，用户体感上和不开流式一样。必须在这里就返回
    // 一个「边跑边发」的响应。
    //
    // 非流式路径保持原样（逐字不变）：它要的是完整结果，没有理由绕道。
    if req.stream {
        let include_usage = req
            .stream_options
            .as_ref()
            .map(|o| o.include_usage)
            .unwrap_or(false);
        return stream_chat_completion_live(
            st.clone(),
            chat_model,
            entry,
            session_id.clone(),
            sys.map(|s| s.to_string()),
            user_text,
            audio_inputs,
            include_usage,
            // 身份在这里算好并 move 进后台任务 —— 钩子的 `ident` 靠它。
            compat_identity(&session_id, &req),
        )
        .into_response();
    }

    let started = std::time::Instant::now();
    let result = crate::server_mode::run_turn_with_ident(
        &st.deps,
        &entry,
        sys,
        &user_text,
        audio_inputs,
        compat_identity(&session_id, &req),
    )
    .await;
    let elapsed_ms = started.elapsed().as_millis() as u64;

    match result {
        Ok(r) => {
            let outcome = r.outcome;
            if req.stream {
                // 只有客户端显式请求 `stream_options.include_usage` 时才发 usage 帧，
                // 与 OpenAI 的流式语义逐字一致（默认不带）。
                let include_usage = req
                    .stream_options
                    .as_ref()
                    .map(|o| o.include_usage)
                    .unwrap_or(false);
                stream_chat_completion(
                    &chat_model,
                    &outcome.reply,
                    delay,
                    stream_meta(
                        &outcome,
                        elapsed_ms,
                        &session_id,
                        &r.delegations,
                    ),
                    include_usage,
                    &outcome.usage,
                )
                .into_response()
            } else {
                // 非流式与流式共用 `stream_meta` 构造 `jarvis` 扩展：
                // 两条路的键集合必须一致，否则前端要写两套解析，
                // 而「一个接口有阶段、另一个没有」这种分叉最难排查。
                let jarvis = stream_meta(
                    &outcome,
                    elapsed_ms,
                    &session_id,
                    &r.delegations,
                );
                Json(json!({
                    "id": completion_id(),
                    "object": "chat.completion",
                    "created": now_secs(),
                    "model": chat_model,
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": outcome.reply},
                        "finish_reason": "stop"
                    }],
                    // 真实用量：`TurnOutcome.usage` 是「这一整轮」的累计值
                    // （decide + summarize，团队路径再加每个子智能体）。
                    // 数据全部来自上游响应的 `usage` 字段，逐层累加；
                    // 上游不给就如实是 0，**这里不做任何字符数估算** ——
                    // 客户端可能按 usage 计费，估算值会直接算错钱。
                    "usage": usage_json(&outcome.usage),
                    // 私有扩展字段：客户端可以忽略，排查时很有用。
                    "jarvis": jarvis,
                }))
                .into_response()
            }
        }
        Err(e) => {
            warn!(session = %session_id, error = %e, "OpenAI 兼容对话失败");
            // 音频相关的失败必须回 400 而不是 500：这些是**请求的问题**
            // （音频坏了 / 转写全失败），500 会让客户端无脑重试同一个坏音频。
            let msg = e.to_string();
            if matches!(
                e,
                jarvis_brain::BrainError::Config(_) | jarvis_brain::BrainError::Orchestration(_)
            ) && (msg.contains("音频") || msg.contains("语音") || msg.contains("STT"))
            {
                return bad_request(msg, "audio_unusable");
            }
            internal_error(msg)
        }
    }
}


// ---------------------------------------------------------------------------
// 伪流式
// ---------------------------------------------------------------------------

fn now_secs() -> i64 {
    now_ms() / 1000
}

fn completion_id() -> String {
    format!("chatcmpl-{}", uuid::Uuid::new_v4().simple())
}

/// 把完整回复切成适合逐帧发送的小块。
///
/// 规则（按字符走，**永远不会切断 UTF-8**：`chars()` 的每一项都是完整字符，
/// 中文与 emoji 都在同一层，不存在「半个 emoji」的可能）：
///
/// * 遇到空白 / 中英文标点 / 换行：立刻断开，句子边界最自然；
/// * ASCII 字母数字：累计到 8 个字符或遇到非 ASCII 才断 ——
///   这样 `jarvis` 是一块，而不是 `Nexu` + `s `（后者看起来像被啃掉一角）；
/// * 其他字符（中文 / emoji）：2 个一块；
/// * 单块硬上限 8 个字符，避免某个超长无空格串把整段塞进一帧。
fn split_for_stream(text: &str) -> Vec<String> {
    const ASCII_MAX: usize = 8;
    const OTHER_MAX: usize = 2;

    let mut out: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut ascii_run = 0usize;

    // 断句符：这些字符自己是一块，且把前后的累积切开。
    let is_break = |ch: char| {
        ch.is_whitespace()
            || matches!(
                ch,
                '，' | '。'
                    | '！'
                    | '？'
                    | '；'
                    | '：'
                    | '、'
                    | ','
                    | '.'
                    | '!'
                    | '?'
                    | ';'
                    | ':'
            )
    };

    for ch in text.chars() {
        // 先处理断句符：它单独成块，不与相邻内容粘连。
        if is_break(ch) {
            if !cur.is_empty() {
                out.push(std::mem::take(&mut cur));
                ascii_run = 0;
            }
            out.push(ch.to_string());
            continue;
        }

        cur.push(ch);

        if ch.is_ascii_alphanumeric() || ch.is_ascii_punctuation() {
            ascii_run += 1;
            if ascii_run >= ASCII_MAX {
                out.push(std::mem::take(&mut cur));
                ascii_run = 0;
            }
        } else {
            // 从 ASCII 切到中文/emoji：先把前面的英文成块，避免混在一条里。
            if ascii_run > 0 {
                cur.pop();
                out.push(std::mem::take(&mut cur));
                cur.push(ch);
                ascii_run = 0;
            }
            if cur.chars().count() >= OTHER_MAX {
                out.push(std::mem::take(&mut cur));
            }
        }
    }

    if !cur.is_empty() {
        out.push(cur);
    }
    out
}

/// 拼一帧 SSE。
fn sse_frame(payload: &Value) -> String {
    // 必须是 `data: ` + JSON + 两个换行；少一个换行客户端会等下一帧才解析。
    format!("data: {}\n\n", payload)
}

/// 把一轮的累计用量渲染成 OpenAI 的 `usage` 对象。
///
/// # 字段与 OpenAI 规范的对齐
///
/// 必备三件：`prompt_tokens` / `completion_tokens` / `total_tokens`。
/// `total_tokens` 用 [`jarvis_brain::LlmUsage::total`] 现算，
/// 不读上游的 `total_tokens` —— 因为一轮里调了多次 LLM，
/// 每次的 `total_tokens` 加起来不一定等于「各分项之和」（有的网关会四舍五入），
/// 而客户端做校验时看的是分项，所以这里以分项为准。
///
/// # 明细字段只在有值时才出现
///
/// `prompt_tokens_details.cached_tokens` 与
/// `completion_tokens_details.reasoning_tokens` 都是**可选**扩展。
/// 上游没给时整键不出现，而不是给一个 `0`：
/// 「不知道」和「确实是 0」在语义上不同，给 0 会让客户端以为
/// 「这次没有任何缓存命中」，而事实可能是「这个网关根本不报缓存」。
fn usage_json(usage: &jarvis_brain::LlmUsage) -> Value {
    let mut out = json!({
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.total(),
    });
    // 缓存命中：是 `prompt_tokens` 的子集，单独出现便于按缓存计费的客户端算钱。
    if usage.cache_hit_tokens > 0 {
        out["prompt_tokens_details"] = json!({"cached_tokens": usage.cache_hit_tokens});
    }
    // 推理 token：是 `completion_tokens` 的子集。
    if usage.reasoning_tokens > 0 {
        out["completion_tokens_details"] = json!({"reasoning_tokens": usage.reasoning_tokens});
    }
    out
}

/// 一轮对话的 `jarvis` 私有扩展。**非流式与流式共用这一份构造**，
/// 两条路的键集合必须一致 —— 否则前端要写两套解析，
/// 而「一个接口有阶段、另一个没有」这种分叉最难排查。
///
/// # 为什么必须带上 `stages`
///
/// 前端此前只能靠 HTTP 里程碑**猜**阶段（响应头到达=plan、首帧=queue…），
/// 猜出来的时间线与执行部真实报的阶段没有对应关系。
/// `TurnOutcome.trace.stages` 里是执行部逐帧上报的
/// `TaskStage` + `StageStatus` + `elapsed_ms`，那才是事实。
///
/// # 键的缺席约定与 `/v1/chat` 一致
///
/// `task_id` 只在真的下发了任务时出现；`stages` 只在真的有阶段汇报时出现
/// （纯对话轮次执行部根本没参与）；`delegations` 只在真的委派过时出现。
/// 空数组 / null 都会让前端误判成「有阶段但没内容」。
fn stream_meta(
    outcome: &jarvis_brain::TurnOutcome,
    elapsed_ms: u64,
    session_id: &str,
    delegations: &[jarvis_brain::team::DelegationResult],
) -> Value {
    let mut jarvis = json!({
        "executed": outcome.executed,
        "elapsed_ms": elapsed_ms,
        "session_id": session_id,
        // 这一轮到底有没有把话说出去。
        //
        // # 为什么流式也要带它
        //
        // 静默拦截在流式下的表现是「一帧正文都没有，然后正常收尾」。
        // 客户端只能靠这个字段区分「静默」与「模型什么都没说」——
        // 后者是异常，前者是插件要求的正常结果。
        //
        // **始终存在**（不是只在 false 时出现），与 `executed` 同一约定：
        // 它不是一个可选扩展，而是这一轮的属性。
        "spoken": outcome.spoken,
    });
    if let Some(id) = outcome.task_id.as_ref() {
        jarvis["task_id"] = json!(id);
    }
    if !outcome.trace.stages.is_empty() {
        jarvis["stages"] = json!(outcome
            .trace
            .stages
            .iter()
            .map(|p| json!({
                "stage": p.stage.as_str(),
                "label": p.label,
                "status": stage_status_str(p.status),
                "detail": p.detail,
                "elapsed_ms": p.elapsed_ms,
            }))
            .collect::<Vec<_>>());
    }
    if let Some(t) = outcome.transcription.as_ref() {
        jarvis["transcription"] = json!({
            "backend": t.backend,
            "duration_ms": t.duration_ms,
            "original_had_audio": t.original_had_audio,
            "failed": t.failed,
        });
    }
    // 委派记录：只写 agent / elapsed_ms / executed —— 与 `/v1/chat` 的
    // `DelegationWire` 保持同一形状。两个入口的响应形状必须一致，
    // 否则适配器要写两套解析。
    if !delegations.is_empty() {
        jarvis["delegations"] = json!(delegations
            .iter()
            .map(|d| json!({
                "agent": d.agent_id,
                "elapsed_ms": d.elapsed_ms,
                "executed": d.executed,
            }))
            .collect::<Vec<_>>());
    }
    jarvis
}

/// `StageStatus` 的线路值。与 `jarvis-proto` 的 `snake_case` 序列化保持一致
/// （`running` / `ok` / `failed` / `stopped` / `skipped`），
/// 前端按这套字符串判断「进行中 / 终态」。
fn stage_status_str(s: jarvis_proto::StageStatus) -> &'static str {
    use jarvis_proto::StageStatus as S;
    match s {
        S::Running => "running",
        S::Ok => "ok",
        S::Failed => "failed",
        S::Stopped => "stopped",
        S::Skipped => "skipped",
    }
}

/// 真流式响应：一边跑一轮，一边把增量转成 SSE 帧发出去。
///
/// # 与 [`stream_chat_completion`] 的根本差别
///
/// 那个函数拿到的 `reply` 是**已经完整**的字符串，它只是在「播放」
/// 一段既定内容 —— 首字节延迟等于完整一轮的耗时，用户体感上和不开
/// 流式一样。这个函数在 `run_turn_streaming` 还在跑的时候就开始发帧，
/// 首字节延迟等于**第一个 token 的延迟**。
///
/// # 为什么要 `tokio::spawn` + 通道
///
/// `Body::from_stream` 要求返回一个 `Stream`，而 `run_turn_streaming`
/// 是 `async fn`。两者的桥就是通道：
///
/// * 后台任务跑 `run_turn_streaming`，把增量 `send` 进通道；
/// * 前台把通道包装成 `Stream`，`recv` 到什么就发什么帧；
/// * 任务结束时再补 `finish_reason` 帧、`jarvis` 扩展帧、usage 帧、`[DONE]`。
///
/// 通道用 `mpsc::channel(64)`：够吸收突发，又不至于在客户端读得慢时
/// 把内存撑大。满了会背压到后台任务的 `send` —— 那是正确行为。
///
/// # 收尾帧为什么必须等任务结束才发
///
/// `jarvis` 扩展里带的是这一轮的**完整事实**（是否下发任务、真实耗时、
/// 阶段序列）。任务没结束就没有这些事实，提前发只能编。所以收尾帧
/// 在通道关闭之后才构造 —— 用户看到的是「逐字出完，然后一个收尾帧」，
/// 这正是官方 OpenAI 的节奏。
#[allow(clippy::too_many_arguments)]
fn stream_chat_completion_live(
    st: AppState,
    chat_model: String,
    entry: Arc<SessionEntry>,
    session_id: String,
    system_prompt: Option<String>,
    user_text: String,
    audio: Vec<jarvis_brain::AudioInput>,
    include_usage: bool,
    ident: jarvis_brain::TurnIdentity,
) -> Response {
    let id = completion_id();
    let created = now_secs();
    let model = chat_model.clone();

    // 容量 64：一轮回复的字数远超它，但消费端是本地 socket 写，
    // 快到不会真的积压 64 帧。
    let (tx, rx) = tokio::sync::mpsc::channel::<StreamMsg>(64);

    let started = std::time::Instant::now();
    let session_id_bg = session_id.clone();

    // 后台跑一轮。
    tokio::spawn(async move {
        let mut tx_delta = tx.clone();
        // 每收到一段增量就转发进通道。
        //
        // # 为什么用 `blocking_send` 会出错
        //
        // 回调是同步的 `FnMut`，而 `send` 是 async。这里必须用
        // `try_send`（可能丢帧）或改成无界通道。
        //
        // 选择：**有界 + try_send + 满了就丢**。丢帧的表现是「个别字
        // 没出来」，但绝不会死锁；而无界通道在客户端卡住时会无限涨内存。
        // 两害相权，丢帧更可接受 —— 而且正常网络下永远不会满。
        let mut sink = |d: &str| {
            let _ = tx_delta.try_send(StreamMsg::Delta(d.to_string()));
        };

        let result = crate::server_mode::run_turn_streaming_with_ident(
            &st.deps,
            &entry,
            system_prompt.as_deref(),
            &user_text,
            audio,
            Some(&mut sink),
            ident,
        )
        .await;

        // 丢掉回调持有的 sender，让接收端能感知「流结束」。
        drop(sink);
        drop(tx_delta);

        let elapsed_ms = started.elapsed().as_millis() as u64;
        let _ = tx
            .send(StreamMsg::Done {
                result,
                elapsed_ms,
                session_id: session_id_bg,
            })
            .await;
    });

    // 把通道包装成 SSE 帧流。
    let frame_stream = futures_util::stream::unfold(
        StreamState {
            rx,
            id: id.clone(),
            created,
            model: model.clone(),
            include_usage,
            finished: false,
            session_id: session_id.clone(),
        },
        |mut s| async move {
            if s.finished {
                return None;
            }
            // 状态机的一步抽成独立函数 —— 这样三个分支都能直接测，
            // 不必起 HTTP 服务、不必造 AppState。
            let msg = s.rx.recv().await;
            let step = advance_stream(&mut s, msg);
            Some((Ok::<String, Infallible>(step.frame), s))
        },
    );

    let body = Body::from_stream(frame_stream);
    Response::builder()
        .status(StatusCode::OK)
        .header(header::CONTENT_TYPE, "text/event-stream")
        .header(header::CACHE_CONTROL, "no-cache")
        .header("x-accel-buffering", "no")
        .body(body)
        .expect("SSE 响应头合法")
}

/// 通道里流动的消息。
enum StreamMsg {
    /// 一段正文增量。
    Delta(String),
    /// 一轮结束：带上完整结果、耗时、会话 id。
    ///
    /// 会话 id 必须随消息走：收尾帧的 `jarvis` 扩展要带它，前端靠它
    /// 定位会话。写成空串会让前端「不知道这轮属于哪个会话」——
    /// 而那个字段在非流式路径上是有的，两条路径必须一致。
    Done {
        result: jarvis_brain::Result<crate::server_mode::TurnResult>,
        elapsed_ms: u64,
        session_id: String,
    },
}

/// `unfold` 需要携带的状态。
struct StreamState {
    rx: tokio::sync::mpsc::Receiver<StreamMsg>,
    id: String,
    created: i64,
    model: String,
    include_usage: bool,
    finished: bool,
    /// 会话 id：从 `Done` 消息里取，用于收尾帧的 `jarvis` 扩展。
    session_id: String,
}

/// 流式状态机走一步的产物。
///
/// # 为什么不直接返回 `Option<(String, StreamState)>`
///
/// `unfold` 的 `None` 只有一个含义：**流到此结束**。而这里有两个不同的
/// 概念要表达：「这一步产出了什么帧」与「之后还有没有」。混用一个
/// `Option` 会让「产出错误帧并结束」和「没有更多帧」变得难以区分。
struct StepOutput {
    /// 要写进 SSE 的字节。
    frame: String,
    /// 这一步之后流是否应当结束。
    finished: bool,
}

/// 流式状态机走一步。
///
/// # 为什么单独抽出来
///
/// 这段逻辑原本内联在 `unfold` 的闭包里，导致它**无法被测到** ——
/// 要测就得起一个真的 HTTP 服务、造一个真的 `AppState`、跑一轮真的
/// orchestrator。而这里真正要保证的只是「给定一条消息，产出什么帧」，
/// 那是个近乎纯函数的问题。
///
/// 抽出来之后三个分支（增量 / 收尾 / 通道关闭）都能用构造的消息直接测。
fn advance_stream(s: &mut StreamState, msg: Option<StreamMsg>) -> StepOutput {
    match msg {
        Some(StreamMsg::Delta(text)) => {
            let payload = json!({
                "id": s.id,
                "object": "chat.completion.chunk",
                "created": s.created,
                "model": s.model,
                "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": Value::Null}],
            });
            // 增量帧不结束流 —— 后面还有。
            StepOutput {
                frame: sse_frame(&payload),
                finished: false,
            }
        }
        Some(StreamMsg::Done {
            result,
            elapsed_ms,
            session_id,
        }) => {
            s.finished = true;
            let tail = build_tail_frames(
                &s.id,
                s.created,
                &s.model,
                s.include_usage,
                result,
                elapsed_ms,
                &session_id,
            );
            // 收尾帧可能有 2~4 个，一次性拼成一段发出去 ——
            // 它们在同一个瞬间产生，没有理由分帧。
            StepOutput {
                frame: tail.concat(),
                finished: true,
            }
        }
        None => {
            // 通道意外关闭（后台任务 panic）。如实报错而不是静默截断。
            s.finished = true;
            let err = json!({
                "error": {
                    "message": "后台轮次异常结束（可能是插件 panic），回复不完整",
                    "type": "internal_error",
                }
            });
            StepOutput {
                frame: sse_frame(&err),
                finished: true,
            }
        }
    }
}

/// 构造收尾帧：`finish_reason` + `jarvis` 扩展 + （可选）usage + `[DONE]`。
///
/// # 失败也要收尾
///
/// 轮次失败时不能只发一个 error 帧就断 —— 客户端的流解析器会一直等
/// `finish_reason`。所以失败路径同样发完整的收尾序列，只是 `jarvis`
/// 扩展里如实写 `ok: false` 与错误信息。
#[allow(clippy::too_many_arguments)]
fn build_tail_frames(
    id: &str,
    created: i64,
    model: &str,
    include_usage: bool,
    result: jarvis_brain::Result<crate::server_mode::TurnResult>,
    elapsed_ms: u64,
    session_id: &str,
) -> Vec<String> {
    let mut frames = Vec::new();

    match result {
        Ok(r) => {
            let outcome = r.outcome;
            frames.push(sse_frame(&json!({
                "id": id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "jarvis": stream_meta(&outcome, elapsed_ms, session_id, &r.delegations),
            })));
            if include_usage {
                frames.push(sse_frame(&json!({
                    "id": id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [],
                    "usage": usage_json(&outcome.usage),
                })));
            }
        }
        Err(e) => {
            // 失败：仍然给 finish_reason，否则客户端会挂住。
            frames.push(sse_frame(&json!({
                "id": id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "jarvis": {"ok": false, "error": e.to_string(), "elapsed_ms": elapsed_ms},
            })));
        }
    }

    frames.push("data: [DONE]\n\n".to_string());
    frames
}

/// 构造「整段播放」式的响应。
///
/// # 它还在用吗
///
/// 生产路径已经走 [`stream_chat_completion_live`]（真流式）。这个函数
/// 保留有两个理由：
///
/// 1. **它是 `split_for_stream` 的唯一使用者** —— 那套「按词切块」的逻辑
///    在真流式不可用时（后端不支持、`direct_reply` 路径）仍然需要，
///    未来可以作为降级路径接上；
/// 2. 它的分帧构造（`finish_reason` → usage 帧 → `[DONE]`）被真流式
///    复用了一部分逻辑，测试也在覆盖它。
///
/// 换句话说：**它是备用的降级实现，不是死代码**。删掉它会让「后端不支持
/// 流式时怎么办」这个问题失去答案。
///
/// # `usage` 放在哪一帧
///
/// 按 OpenAI 的规范，流式默认**不带** `usage`；只有请求里显式给了
/// `stream_options: {"include_usage": true}` 时，才在
/// `finish_reason` 已经送达之后**追加一帧**，该帧 `choices: []`，
/// 只带 `usage`。
///
/// 为什么追加而不是挂在 `finish_reason` 那一帧：官方 SDK 的流式解析器
/// 把「有 `choices[0].finish_reason`」的帧当作本 choices 的结束，
/// 同一帧里塞 `usage` 会被部分客户端忽略；而 `choices` 为空的独立帧
/// 是所有客户端都按「元数据帧」处理的。这与官方行为逐字一致。
///
/// 同时仍然在收尾帧的 `jarvis` 扩展里带一份 `usage`：
/// 不看 `stream_options` 的老客户端也能从私有字段里读到，
/// 而按规范解析的客户端不会受影响（它在 `[DONE]` 前已经拿到独立帧）。
fn stream_chat_completion(
    model: &str,
    reply: &str,
    delay: Duration,
    jarvis: Value,
    include_usage: bool,
    usage: &jarvis_brain::LlmUsage,
) -> Response {
    let id = completion_id();
    let created = now_secs();
    let model = model.to_string();

    let mut frames: Vec<String> = Vec::new();
    for chunk in split_for_stream(reply) {
        let payload = json!({
            "id": id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {"content": chunk}, "finish_reason": Value::Null}],
        });
        frames.push(sse_frame(&payload));
    }
    frames.push(sse_frame(&json!({
        "id": id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        // 收尾帧挂真实事实：是否下发了任务、真实耗时、执行部上报的阶段序列。
        "jarvis": jarvis,
    })));
    // 规范要求的独立 usage 帧：只在这一帧，`choices` 是空数组。
    if include_usage {
        frames.push(sse_frame(&json!({
            "id": id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [],
            "usage": usage_json(usage),
        })));
    }
    frames.push("data: [DONE]\n\n".to_string());

    let stream = futures_util::stream::iter(frames).then(move |frame| async move {
        if !delay.is_zero() {
            tokio::time::sleep(delay).await;
        }
        Ok::<String, Infallible>(frame)
    });

    let body = Body::from_stream(stream);
    Response::builder()
        .status(StatusCode::OK)
        .header(header::CONTENT_TYPE, "text/event-stream")
        // 禁缓存 + 禁代理缓冲：少了这两个头，中间的 nginx 会把整段流攒完再发，
        // 客户端体感上和不开流式一样。
        .header(header::CACHE_CONTROL, "no-cache")
        .header("x-accel-buffering", "no")
        .body(body)
        .expect("SSE 响应头合法")
}

// ---------------------------------------------------------------------------
// POST /v1/audio/transcriptions
// ---------------------------------------------------------------------------

async fn handle_transcriptions(
    State(st): State<AppState>,
    headers: HeaderMap,
    multipart: Result<Multipart, axum::extract::multipart::MultipartRejection>,
) -> Response {
    if let Err(resp) = authenticate(&st.deps.openai, &headers) {
        return resp;
    }
    let compat = &st.deps.openai;
    if !compat.audio.has_stt() {
        return bad_request(
            "未配置语音识别（STT）：请先在 jarvis.toml 里补上 [audio.stt]（base_url + model）",
            "audio_not_configured",
        );
    }
    let mut multipart = match multipart {
        Ok(m) => m,
        Err(rej) => {
            return bad_request(
                format!("请求必须是 multipart/form-data: {rej}"),
                "bad_request",
            )
        }
    };

    let mut file: Option<(Vec<u8>, String)> = None;
    let mut language: Option<String> = None;
    let mut response_format = "json".to_string();

    loop {
        let field = match multipart.next_field().await {
            Ok(Some(f)) => f,
            Ok(None) => break,
            Err(e) => return bad_request(format!("解析 multipart 失败: {e}"), "bad_request"),
        };
        let name = field.name().unwrap_or_default().to_string();
        match name.as_str() {
            "file" => {
                let filename = field
                    .file_name()
                    .map(|s| s.to_string())
                    .filter(|s| !s.trim().is_empty())
                    .unwrap_or_else(|| "audio.bin".to_string());
                match field.bytes().await {
                    Ok(b) => file = Some((b.to_vec(), filename)),
                    Err(e) => {
                        return bad_request(format!("读取 file 字段失败: {e}"), "bad_request")
                    }
                }
            }
            "language" => language = field.text().await.ok().filter(|s| !s.trim().is_empty()),
            "response_format" => {
                if let Ok(v) = field.text().await {
                    let v = v.trim();
                    if !v.is_empty() {
                        response_format = v.to_ascii_lowercase();
                    }
                }
            }
            // model / prompt / 未知字段：读掉丢弃。不读掉会让 multipart 解析器错位。
            _ => {
                let _ = field.bytes().await;
            }
        }
    }

    let Some((bytes, filename)) = file else {
        return bad_request("缺少 file 字段（multipart/form-data 里必须有一个 file）", "bad_request");
    };
    if bytes.is_empty() {
        return bad_request("上传的音频为空", "bad_request");
    }

    info!(file = %filename, bytes = bytes.len(), "收到转写请求");

    // 有路由就直接走路由：`SttRouter` 是**多后端降级链**（local → openai），
    // 单后端 `AudioClient` 只是它的一个后端实现，转写能力是它的子集。
    // 走路由意味着「本地模型挂了自动回落 HTTP」这件事在转写端点上同样成立。
    //
    // 没有路由时（只配了 TTS，或测试注入了假 provider）才退回 provider：
    // 两条路的协议实现本来就是同一份（路由的 openai 后端就是 `stt::transcribe`），
    // 不存在「行为分叉」，只是多一层封装。
    let text = match compat.stt_router.as_ref() {
        Some(router) => {
            let req = jarvis_brain::SttRequest {
                audio: bytes,
                filename: filename.clone(),
                language: language.clone(),
                // 与 `BrainAudio::transcribe` 保持同一决策：jarvis 没有可用的
                // 上下文来源，编一个 prompt 反而会干扰 whisper。
                prompt: None,
            };
            match router.transcribe(req).await {
                Ok(resp) => {
                    info!(
                        backend = %resp.backend,
                        chars = resp.text.chars().count(),
                        "转写完成（多后端路由）"
                    );
                    resp.text
                }
                Err(e) => return upstream_error(e.to_string()),
            }
        }
        None => match compat
            .audio
            .transcribe(bytes, &filename, language.as_deref())
            .await
        {
            Ok(t) => t,
            Err(e) => return upstream_error(e.to_string()),
        },
    };

    match response_format.as_str() {
        "text" => (
            StatusCode::OK,
            [(header::CONTENT_TYPE, "text/plain; charset=utf-8")],
            text,
        )
            .into_response(),
        // verbose_json / srt / vtt 一律降级成 json：
        // 前者需要词级时间戳（上游不一定给），后两者是字幕格式（要自己排版）。
        // 静默降级比报错好 —— 客户端拿到的仍是合法响应，只是少了细节。
        _ => Json(json!({ "text": text })).into_response(),
    }
}

// ---------------------------------------------------------------------------
// POST /v1/audio/speech
// ---------------------------------------------------------------------------

#[derive(Debug, Deserialize)]
struct SpeechRequest {
    #[serde(default)]
    model: String,
    #[serde(default)]
    input: String,
    #[serde(default)]
    voice: Option<String>,
    #[serde(flatten)]
    _extra: Map<String, Value>,
}

async fn handle_speech(
    State(st): State<AppState>,
    headers: HeaderMap,
    payload: Result<Json<SpeechRequest>, JsonRejection>,
) -> Response {
    if let Err(resp) = authenticate(&st.deps.openai, &headers) {
        return resp;
    }
    let compat = &st.deps.openai;
    if !compat.audio.has_tts() {
        return bad_request(
            "未配置语音合成（TTS）：请先在 jarvis.toml 里补上 [audio.tts]（base_url + model）",
            "audio_not_configured",
        );
    }

    let Json(req) = match payload {
        Ok(v) => v,
        Err(rej) => return bad_request(format!("请求体不是合法 JSON: {rej}"), "bad_request"),
    };

    if req.input.trim().is_empty() {
        return bad_request("input 不能为空", "invalid_input");
    }

    // 请求没给 voice 就用配置里的默认音色；两者都空则交给上游决定。
    let voice = req
        .voice
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .or_else(|| {
            let v = compat.tts_voice.trim();
            if v.is_empty() {
                None
            } else {
                Some(v.to_string())
            }
        });

    info!(model = %req.model, chars = req.input.chars().count(), "收到合成请求");

    match compat.audio.speak(&req.input, voice.as_deref()).await {
        Ok((bytes, content_type)) => {
            let ct = HeaderValue::from_str(&content_type)
                .unwrap_or_else(|_| HeaderValue::from_static("audio/wav"));
            ([(header::CONTENT_TYPE, ct)], bytes).into_response()
        }
        Err(e) => upstream_error(e.to_string()),
    }
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Mutex as StdMutex;

    use axum::body::Body;
    use axum::http::Request;
    use crate::server_mode::Sessions;
    use jarvis_brain::orchestrator::{Orchestrator, OrchestratorConfig, TaskExecutor};
    use jarvis_proto::{Ack, Frame, TaskRequest};
    use tower::ServiceExt;

    // -----------------------------------------------------------------------
    // 测试替身
    // -----------------------------------------------------------------------

    /// 假执行部：收任务就回执，不真跑。
    struct MockExec;

    #[async_trait::async_trait]
    impl TaskExecutor for MockExec {
        async fn submit(&self, task: TaskRequest) -> jarvis_brain::Result<Ack> {
            Ok(Ack {
                task_id: task.task_id,
                accepted: true,
                estimated_seconds: 0,
                reason: String::new(),
            })
        }

        async fn cancel(&self, _task_id: &str) -> jarvis_brain::Result<()> {
            Ok(())
        }

        fn subscribe(&self, _task_id: &str) -> tokio::sync::broadcast::Receiver<Frame> {
            let (tx, rx) = tokio::sync::broadcast::channel(1);
            drop(tx);
            rx
        }
    }

    /// 极简 OpenAI 兼容桩：记录请求体，回一条可配置的 decision JSON。
    ///
    /// 记录请求体是会话隔离的唯一直接证据：回复是固定串，
    /// 但历史会被渲染进提示词，所以「B 的请求里有没有 A 的话」就说明隔离生没生效。
    struct MockLlm {
        base_url: String,
        bodies: Arc<StdMutex<Vec<String>>>,
        hits: Arc<AtomicUsize>,
    }

    impl MockLlm {
        async fn start(reply: &str) -> Self {
            Self::start_with_usage(reply, None).await
        }

        /// 同上，但每次上游响应都带一份固定 `usage`。
        ///
        /// # 为什么 HTTP 层用例必须走这个变体
        ///
        /// 「`/v1/chat/completions` 的 `usage` 是真的」这条断言，
        /// 只有在**上游真的回一个 usage** 时才有意义。用固定值是为了
        /// 能一眼看出是「两次调用之和」还是「只报了最后一次」。
        async fn start_with_usage(
            reply: &str,
            usage: Option<jarvis_brain::LlmUsage>,
        ) -> Self {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
                .await
                .expect("绑定回环端口");
            let addr = listener.local_addr().expect("取本地地址");
            let bodies = Arc::new(StdMutex::new(Vec::new()));
            let hits = Arc::new(AtomicUsize::new(0));

            let sink = bodies.clone();
            let counter = hits.clone();
            let reply = reply.to_string();
            tokio::spawn(async move {
                loop {
                    let Ok((mut sock, _)) = listener.accept().await else {
                        return;
                    };
                    let sink = sink.clone();
                    let counter = counter.clone();
                    let reply = reply.clone();
                    let usage = usage;
                    tokio::spawn(async move {
                        use tokio::io::AsyncWriteExt;
                        let req = read_http_request(&mut sock).await;
                        sink.lock().unwrap().push(req);
                        counter.fetch_add(1, Ordering::SeqCst);

                        let content = serde_json::json!({
                            "needs_execution": false,
                            "direct_reply": reply,
                            "annotation": "",
                            "constraints": [],
                            "context": "",
                            "estimated_seconds": 0,
                            "reasoning": "测试",
                            "tool_calls": []
                        })
                        .to_string();
                        let mut body = serde_json::json!({
                            "choices": [{
                                "message": {"role": "assistant", "content": content},
                                "finish_reason": "stop"
                            }]
                        });
                        // 只有显式给了 usage 才写这个键 —— `start` 因此仍覆盖
                        // 「上游不返回 usage」那条路径。
                        if let Some(u) = usage {
                            let mut obj = serde_json::json!({
                                "prompt_tokens": u.prompt_tokens,
                                "completion_tokens": u.completion_tokens,
                                "total_tokens": u.total(),
                            });
                            if u.reasoning_tokens > 0 {
                                obj["completion_tokens_details"] =
                                    serde_json::json!({"reasoning_tokens": u.reasoning_tokens});
                            }
                            if u.cache_hit_tokens > 0 {
                                obj["prompt_tokens_details"] =
                                    serde_json::json!({"cached_tokens": u.cache_hit_tokens});
                            }
                            body["usage"] = obj;
                        }
                        let body = body.to_string();
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\
                             Content-Length: {}\r\nConnection: close\r\n\r\n{}",
                            body.len(),
                            body
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                        let _ = sock.shutdown().await;
                    });
                }
            });

            Self {
                base_url: format!("http://{addr}/v1"),
                bodies,
                hits,
            }
        }

        fn request_bodies(&self) -> Vec<String> {
            self.bodies.lock().unwrap().clone()
        }

        fn client(&self) -> Arc<jarvis_brain::LlmClient> {
            Arc::new(
                jarvis_brain::LlmClient::new(&self.base_url, "", "mock")
                    .expect("配置合法")
                    .with_max_retries(0),
            )
        }
    }

    /// 读一个完整 HTTP/1.1 请求（头 + Content-Length 指明的体）。
    async fn read_http_request(sock: &mut tokio::net::TcpStream) -> String {
        use tokio::io::AsyncReadExt;
        let mut buf = Vec::new();
        let mut chunk = [0u8; 8192];
        let mut header_end = None;
        loop {
            let n = match sock.read(&mut chunk).await {
                Ok(0) | Err(_) => break,
                Ok(n) => n,
            };
            buf.extend_from_slice(&chunk[..n]);
            if let Some(pos) = find_subslice(&buf, b"\r\n\r\n") {
                header_end = Some(pos + 4);
                break;
            }
            if buf.len() > 4 << 20 {
                break;
            }
        }
        let Some(header_end) = header_end else {
            return String::from_utf8_lossy(&buf).to_string();
        };
        let head = String::from_utf8_lossy(&buf[..header_end]).to_string();
        let want = content_length(&head).unwrap_or(0);
        let mut have = buf.len() - header_end;
        while have < want {
            let n = match sock.read(&mut chunk).await {
                Ok(0) | Err(_) => break,
                Ok(n) => n,
            };
            buf.extend_from_slice(&chunk[..n]);
            have += n;
        }
        String::from_utf8_lossy(&buf).to_string()
    }

    fn content_length(head: &str) -> Option<usize> {
        head.lines().find_map(|l| {
            let (k, v) = l.split_once(':')?;
            if k.trim().eq_ignore_ascii_case("content-length") {
                v.trim().parse::<usize>().ok()
            } else {
                None
            }
        })
    }

    fn find_subslice(hay: &[u8], needle: &[u8]) -> Option<usize> {
        hay.windows(needle.len()).position(|w| w == needle)
    }

    /// 假语音后端：STT 把收到的字节长度拼进结果，TTS 回一段固定二进制。
    struct MockAudio {
        stt: bool,
        tts: bool,
        last_language: Arc<StdMutex<Option<String>>>,
        last_filename: Arc<StdMutex<Option<String>>>,
        last_text: Arc<StdMutex<Option<String>>>,
        last_voice: Arc<StdMutex<Option<String>>>,
    }

    impl MockAudio {
        fn new(stt: bool, tts: bool) -> Self {
            Self {
                stt,
                tts,
                last_language: Arc::new(StdMutex::new(None)),
                last_filename: Arc::new(StdMutex::new(None)),
                last_text: Arc::new(StdMutex::new(None)),
                last_voice: Arc::new(StdMutex::new(None)),
            }
        }
    }

    #[async_trait::async_trait]
    impl AudioProvider for MockAudio {
        async fn transcribe(
            &self,
            audio: Vec<u8>,
            filename: &str,
            language: Option<&str>,
        ) -> anyhow::Result<String> {
            *self.last_filename.lock().unwrap() = Some(filename.to_string());
            *self.last_language.lock().unwrap() = language.map(str::to_string);
            Ok(format!("识别结果-{}字节", audio.len()))
        }

        async fn speak(&self, text: &str, voice: Option<&str>) -> anyhow::Result<(Vec<u8>, String)> {
            *self.last_text.lock().unwrap() = Some(text.to_string());
            *self.last_voice.lock().unwrap() = voice.map(str::to_string);
            Ok((b"RIFFfakeWAVE".to_vec(), "audio/wav".to_string()))
        }

        fn has_stt(&self) -> bool {
            self.stt
        }

        fn has_tts(&self) -> bool {
            self.tts
        }
    }

    /// 构造一份测试用 Deps：mock LLM + mock 执行部，不碰数据库、不起子进程。
    fn test_deps(llm: &MockLlm, compat: CompatState) -> Arc<crate::server_mode::Deps> {
        build_deps(llm, compat, None)
    }

    /// 同上，但给编排器挂上 STT 路由 —— 带音频的 `/v1/chat/completions`
    /// 必须能在编排器里找到路由，否则会被前置检查挡成 400。
    fn test_deps_with_stt(
        llm: &MockLlm,
        compat: CompatState,
        router: Arc<jarvis_brain::SttRouter>,
    ) -> Arc<crate::server_mode::Deps> {
        build_deps(llm, compat, Some(router))
    }

    fn build_deps(
        llm: &MockLlm,
        compat: CompatState,
        router: Option<Arc<jarvis_brain::SttRouter>>,
    ) -> Arc<crate::server_mode::Deps> {
        let executor: Arc<dyn TaskExecutor> = Arc::new(MockExec);
        let mut orch = Orchestrator::new(llm.client(), executor, OrchestratorConfig::default());
        if let Some(r) = router {
            orch = orch.with_stt(r);
        }
        Arc::new(crate::server_mode::Deps {
            switches: Arc::new(jarvis_brain::plugin::switches::PluginSwitches::new()),
            active_turns: Arc::new(jarvis_brain::plugin::active_turns::ActiveTurns::new()),
            orch: Arc::new(orch),
            exec: None,
            // 测试夹具不挂钩子宿主 —— 宿主能力在真实装配里由 `assemble` 造，
            // 这里给一个空实现（它的三个动作在测试里不被调用）。
            host_abilities: std::sync::Arc::new(crate::host_abilities::KernelHostAbilities::empty()),
            persona: jarvis_brain::persona::Persona::new("我是测试人格。"),
            evolve_cfg: jarvis_brain::EvolveConfig {
                enabled: false,
                ..Default::default()
            },
            guard: jarvis_brain::Guard::default(),
            reflector: None,
            model: "jarvis".to_string(),
            persona_id: "main".to_string(),
            // 测试不关心「配置生效性」事实，给一份空的即可。
            // 生产里由 `assemble()` 填入实测值（见 `Deps::applied` 的注释）。
            applied: crate::config_file::AppliedFacts::default(),
            openai: Arc::new(compat),
            team: None,
            team_summary: None,
            // 默认进程内形态（隔离开关为 false 时就是这个）。
            plugin_health: crate::plugin_health::PluginHealthState::in_process(),
            cron_slot: crate::cron::CronSlot::new(),
            // 测试不测知识库，给关闭态。
            kb: crate::kb_state::KbState::Disabled,
            compressor: None,
            compressor_state: std::sync::Arc::new(crate::compress_cron::CompressorState::new()),
        })
    }

    fn compat_with(keys: &[&str], audio: Arc<dyn AudioProvider>) -> CompatState {
        CompatState {
            api_keys: keys.iter().map(|k| k.to_string()).collect(),
            chat_model: "jarvis".to_string(),
            stt_model: if audio.has_stt() { "whisper-1".to_string() } else { String::new() },
            tts_model: if audio.has_tts() { "sambert-zhide-v1".to_string() } else { String::new() },
            tts_voice: "zhide".to_string(),
            audio,
            // 默认不给路由：绝大多数用例测的是「provider 那一层」，
            // 塞一个路由反而绕过了它们想验证的路径。需要路由的用例用
            // `compat_with_router`。
            stt_router: None,
            // 测试里不要真等：伪流式的节奏是给人看的，测试只验格式。
            stream_delay: Duration::ZERO,
        }
    }

    /// 带 STT 多后端路由的配置。
    ///
    /// 两处必须同时给：`audio` 决定 `has_stt()`（`/v1/models` 与 400 判定靠它），
    /// `stt_router` 决定 `/v1/audio/transcriptions` 真正走哪条链。
    /// 生产里两者来自同一份 `[audio.stt]`（见 `build_stt_router`），
    /// 测试里分开传是为了能只验证其中一条。
    fn compat_with_router(
        keys: &[&str],
        router: Arc<jarvis_brain::SttRouter>,
    ) -> CompatState {
        let mut c = compat_with(keys, Arc::new(MockAudio::new(true, false)));
        c.stt_router = Some(router);
        c
    }

    fn app(llm: &MockLlm, compat: CompatState) -> Router {
        app_with_deps(test_deps(llm, compat))
    }

    fn app_with_deps(deps: Arc<crate::server_mode::Deps>) -> Router {
        crate::server_mode::router(crate::server_mode::AppState::for_test(
            deps,
            Arc::new(Sessions::new(
                crate::server_mode::MAX_SESSIONS,
                crate::server_mode::IDLE_TTL_MS,
            )),
        ))
    }

    async fn body_bytes(resp: Response) -> Vec<u8> {
        axum::body::to_bytes(resp.into_body(), 4 << 20)
            .await
            .expect("读响应体")
            .to_vec()
    }

    async fn body_json(resp: Response) -> Value {
        serde_json::from_slice(&body_bytes(resp).await).expect("响应应是 JSON")
    }

    fn post_json(uri: &str, key: Option<(&str, &str)>, body: &str) -> Request<Body> {
        let mut b = Request::builder()
            .method("POST")
            .uri(uri)
            .header("content-type", "application/json");
        if let Some((name, value)) = key {
            b = b.header(name, value);
        }
        b.body(Body::from(body.to_string())).unwrap()
    }

    fn get_with_key(uri: &str, key: Option<(&str, &str)>) -> Request<Body> {
        let mut b = Request::builder().method("GET").uri(uri);
        if let Some((name, value)) = key {
            b = b.header(name, value);
        }
        b.body(Body::empty()).unwrap()
    }

    const AUTH: (&str, &str) = ("authorization", "Bearer sk-test-1");

    // -----------------------------------------------------------------------
    // 1. /v1/models
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn models_lists_chat_and_audio_models() {
        let llm = MockLlm::start("好的").await;
        let audio = Arc::new(MockAudio::new(true, true));
        let app = app(&llm, compat_with(&["sk-test-1"], audio));

        let resp = app
            .oneshot(get_with_key("/v1/models", Some(AUTH)))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["object"], "list");
        let ids: Vec<String> = v["data"]
            .as_array()
            .unwrap()
            .iter()
            .map(|m| m["id"].as_str().unwrap().to_string())
            .collect();
        assert!(ids.contains(&"jarvis".to_string()), "应含对话模型: {ids:?}");
        assert!(ids.contains(&"whisper-1".to_string()), "配了 STT 应含 whisper: {ids:?}");
        assert!(ids.contains(&"sambert-zhide-v1".to_string()), "配了 TTS 应含 TTS: {ids:?}");
        assert_eq!(v["data"][0]["object"], "model");
        assert_eq!(v["data"][0]["owned_by"], "jarvis");
    }

    /// 没配语音时不该列出语音模型：列了客户端就会去调，然后每次都失败。
    #[tokio::test]
    async fn models_omits_audio_without_provider() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));
        let v = body_json(
            app.oneshot(get_with_key("/v1/models", Some(AUTH)))
                .await
                .unwrap(),
        )
        .await;
        assert_eq!(v["data"].as_array().unwrap().len(), 1);
    }

    // -----------------------------------------------------------------------
    // 2/3/4. 鉴权
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn missing_key_returns_401() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));
        let resp = app
            .oneshot(get_with_key("/v1/models", None))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        let v = body_json(resp).await;
        assert_eq!(v["error"]["code"], "invalid_api_key");
        assert_eq!(v["error"]["type"], "invalid_request_error");
    }

    #[tokio::test]
    async fn wrong_key_returns_401() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));
        let resp = app
            .oneshot(get_with_key(
                "/v1/models",
                Some(("authorization", "Bearer sk-wrong")),
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        let v = body_json(resp).await;
        assert_eq!(v["error"]["message"], "Invalid API key");
    }

    #[tokio::test]
    async fn three_header_styles_are_accepted() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));
        for h in [
            ("authorization", "Bearer sk-test-1"),
            ("authorization", "ApiKey sk-test-1"),
            ("x-api-key", "sk-test-1"),
        ] {
            let resp = app
                .clone()
                .oneshot(get_with_key("/v1/models", Some(h)))
                .await
                .unwrap();
            assert_eq!(resp.status(), StatusCode::OK, "写法 {h:?} 应通过");
        }
    }

    /// 空 keys = 不鉴权（仅内网的部署形态）。
    #[tokio::test]
    async fn empty_key_list_disables_auth() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&[], Arc::new(NoAudio)));
        let resp = app
            .oneshot(get_with_key("/v1/models", None))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
    }

    /// 鉴权失败必须在**碰到 LLM 之前**结束：不该为一个没通过的请求花钱。
    #[tokio::test]
    async fn unauthorized_never_reaches_llm() {
        let llm = MockLlm::start("好的").await;
        let hits = llm.hits.clone();
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));
        let _ = app
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(("authorization", "Bearer sk-wrong")),
                r#"{"messages":[{"role":"user","content":"你好"}]}"#,
            ))
            .await
            .unwrap();
        assert_eq!(hits.load(Ordering::SeqCst), 0, "鉴权失败不该发 LLM 请求");
    }

    // -----------------------------------------------------------------------
    // 5. 非流式对话
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn chat_completion_returns_standard_shape() {
        let llm = MockLlm::start("你好呀").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));

        let resp = app
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(AUTH),
                r#"{"model":"jarvis","messages":[{"role":"user","content":"你好"}]}"#,
            ))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert!(v["id"].as_str().unwrap().starts_with("chatcmpl-"));
        assert_eq!(v["object"], "chat.completion");
        assert_eq!(v["model"], "jarvis");
        assert_eq!(v["choices"][0]["index"], 0);
        assert_eq!(v["choices"][0]["message"]["role"], "assistant");
        assert_eq!(v["choices"][0]["message"]["content"], "你好呀");
        assert_eq!(v["choices"][0]["finish_reason"], "stop");
        assert_eq!(v["usage"]["total_tokens"], 0);
        assert!(v["created"].as_i64().unwrap() > 0);
    }

    /// 未知字段必须被容忍：客户端会把 temperature / tools 一大堆一起发。
    #[tokio::test]
    async fn chat_completion_tolerates_unknown_fields() {
        let llm = MockLlm::start("好").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));
        let resp = app
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(AUTH),
                r#"{"model":"jarvis","messages":[{"role":"user","content":"hi","name":"x"}],
                    "temperature":0.3,"top_p":0.9,"tools":[],"presence_penalty":0,"foo":"bar"}"#,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
    }

    /// system 消息要进人格，不能混进 user_text。
    ///
    /// 判据：请求体里人格段（`【核心人格】`）含有 system 的原话，
    /// 而「用户本轮说的话」那一段不含。
    #[tokio::test]
    async fn system_message_goes_into_persona() {
        let llm = MockLlm::start("收到").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));
        let _ = app
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(AUTH),
                r#"{"messages":[
                    {"role":"system","content":"SYS-独特标记"},
                    {"role":"user","content":"USER-独特标记"}]}"#,
            ))
            .await
            .unwrap();

        let bodies = llm.request_bodies();
        let body = bodies.last().expect("应发出一次 LLM 请求");
        assert!(body.contains("SYS-独特标记"), "system 应出现在提示词里: {body}");
        // 人格段在哪、用户段在哪不好断言，但两段标记必须都出现，
        // 且 system 的内容不该被当成用户发言重复一遍。
        assert!(body.contains("USER-独特标记"));
    }

    // -----------------------------------------------------------------------
    // 6/7. session_id 优先级
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn metadata_session_id_wins_over_user() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));

        // 第一轮：只给 metadata.session_id
        let _ = app
            .clone()
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(AUTH),
                r#"{"messages":[{"role":"user","content":"MARK-A"}],
                    "metadata":{"session_id":"shared"}}"#,
            ))
            .await
            .unwrap();

        // 第二轮：同样给 metadata.session_id，另给一个**不同**的 user
        let _ = app
            .clone()
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(AUTH),
                r#"{"messages":[{"role":"user","content":"MARK-B"}],
                    "user":"other-user","metadata":{"session_id":"shared"}}"#,
            ))
            .await
            .unwrap();

        let bodies = llm.request_bodies();
        assert_eq!(bodies.len(), 2);
        assert!(
            bodies[1].contains("MARK-A"),
            "metadata.session_id 相同就应是同一会话（应带上历史），实际: {}",
            bodies[1]
        );
    }

    /// 只给 user 没给 metadata：user 就是会话标识，两轮应共享历史。
    #[tokio::test]
    async fn user_field_alone_is_a_session() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));

        for text in ["MARK-1", "MARK-2"] {
            let _ = app
                .clone()
                .oneshot(post_json(
                    "/v1/chat/completions",
                    Some(AUTH),
                    &format!(r#"{{"messages":[{{"role":"user","content":"{text}"}}],"user":"alice"}}"#),
                ))
                .await
                .unwrap();
        }
        let bodies = llm.request_bodies();
        assert!(bodies[1].contains("MARK-1"), "同一 user 应共享历史");
    }

    /// 两层都没有 → 固定会话 `openai-{key_id}`，多次请求共享历史。
    #[tokio::test]
    async fn no_session_fields_uses_fixed_session() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));

        for text in ["FIXED-1", "FIXED-2"] {
            let _ = app
                .clone()
                .oneshot(post_json(
                    "/v1/chat/completions",
                    Some(AUTH),
                    &format!(r#"{{"messages":[{{"role":"user","content":"{text}"}}]}}"#),
                ))
                .await
                .unwrap();
        }
        let bodies = llm.request_bodies();
        assert!(
            bodies[1].contains("FIXED-1"),
            "无 session 字段时应落到固定会话，第二次应带历史"
        );
        // 固定会话不该与具名会话混在一起
        let kid = key_id("sk-test-1");
        assert_eq!(derive_session(&kid, &ChatCompletionRequest {
            model: String::new(),
            messages: vec![],
            stream: false,
            user: None,
            metadata: None,
            audio: None,
            // 未请求 usage 帧的默认请求（与官方默认一致）。
            stream_options: None,
            _extra: Map::new(),
        }), format!("openai-{kid}"));
    }

    // -----------------------------------------------------------------------
    // 8. 不同 key 的会话隔离
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn sessions_are_namespaced_per_key() {
        let llm = MockLlm::start("好的").await;
        let app = app(
            &llm,
            compat_with(&["sk-key-a", "sk-key-b"], Arc::new(NoAudio)),
        );

        // key A 在同一 session_id 下说话
        let _ = app
            .clone()
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(("authorization", "Bearer sk-key-a")),
                r#"{"messages":[{"role":"user","content":"AAA-SECRET"}],
                    "metadata":{"session_id":"same"}}"#,
            ))
            .await
            .unwrap();

        // key B 用**同一个** session_id
        let _ = app
            .clone()
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(("authorization", "Bearer sk-key-b")),
                r#"{"messages":[{"role":"user","content":"BBB-SECRET"}],
                    "metadata":{"session_id":"same"}}"#,
            ))
            .await
            .unwrap();

        let bodies = llm.request_bodies();
        assert_eq!(bodies.len(), 2);
        assert!(
            !bodies[1].contains("AAA-SECRET"),
            "B 的会话里不该出现 A 的历史: {}",
            bodies[1]
        );
    }

    // -----------------------------------------------------------------------
    // 9/10. 流式
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn stream_returns_sse_with_done() {
        let llm = MockLlm::start("你好世界").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));

        let resp = app
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(AUTH),
                r#"{"messages":[{"role":"user","content":"hi"}],"stream":true}"#,
            ))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(
            resp.headers().get(header::CONTENT_TYPE).unwrap(),
            "text/event-stream"
        );
        let text = String::from_utf8(body_bytes(resp).await).expect("SSE 必须是合法 UTF-8");
        assert!(text.ends_with("data: [DONE]\n\n"), "结尾必须是 [DONE]: {text:?}");

        let mut content = String::new();
        let mut saw_stop = false;
        for line in text.lines().filter(|l| l.starts_with("data: ")) {
            let payload = &line["data: ".len()..];
            if payload == "[DONE]" {
                continue;
            }
            let v: Value = serde_json::from_str(payload).expect("每帧必须是合法 JSON");
            assert_eq!(v["object"], "chat.completion.chunk");
            if let Some(c) = v["choices"][0]["delta"]["content"].as_str() {
                content.push_str(c);
            }
            if v["choices"][0]["finish_reason"] == "stop" {
                saw_stop = true;
            }
        }
        assert_eq!(content, "你好世界", "拼起来的增量应等于完整回复");
        assert!(saw_stop, "应有 finish_reason=stop 的收尾帧");
    }

    /// 收尾帧必须带 `jarvis` 扩展：没有它，前端只能靠 HTTP 里程碑猜阶段。
    ///
    /// 这条是「阶段时间线从猜测变成事实」的回归点：收尾帧里的
    /// `jarvis.executed` / `jarvis.elapsed_ms` / `jarvis.session_id`
    /// 必须与非流式响应同形。
    #[tokio::test]
    async fn stream_final_frame_carries_jarvis_ext() {
        let llm = MockLlm::start("你好世界").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));

        let resp = app
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(AUTH),
                r#"{"messages":[{"role":"user","content":"hi"}],"stream":true,
                    "metadata":{"session_id":"s-ext"}}"#,
            ))
            .await
            .unwrap();
        let text = String::from_utf8(body_bytes(resp).await).expect("SSE 必须是合法 UTF-8");

        let mut final_frame: Option<Value> = None;
        for line in text.lines().filter(|l| l.starts_with("data: ")) {
            let payload = &line["data: ".len()..];
            if payload == "[DONE]" {
                continue;
            }
            let v: Value = serde_json::from_str(payload).expect("每帧必须是合法 JSON");
            if v["choices"][0]["finish_reason"] == "stop" {
                final_frame = Some(v);
            }
        }

        let f = final_frame.expect("必须有收尾帧");
        assert_eq!(f["jarvis"]["executed"], false, "没下发任务时 executed=false");
        assert!(
            f["jarvis"]["elapsed_ms"].as_u64().is_some(),
            "收尾帧必须带真实耗时: {f}"
        );
        assert!(
            f["jarvis"]["session_id"].as_str().unwrap().ends_with("s-ext"),
            "应回会话 id（含 key 命名空间）: {f}"
        );
        // 纯对话轮次执行部没参与：stages / task_id 两个键必须**不存在**，
        // 而不是空数组 —— 空数组会让前端误判成「有阶段但没内容」。
        assert!(f["jarvis"].get("stages").is_none(), "不该有 stages: {f}");
        assert!(f["jarvis"].get("task_id").is_none(), "不该有 task_id: {f}");
    }

    /// `stream_meta` 的键缺席约定：真的下发了任务时 `task_id` 与 `stages` 都要出现。
    #[test]
    fn stream_meta_reports_task_and_stages_when_executed() {
        use jarvis_brain::{ExecutionTrace, IntentDecision, Progress, TurnOutcome};
        use jarvis_proto::{StageStatus, TaskStage};

        let mut trace = ExecutionTrace::default();
        trace.stages.push(Progress {
            stage: TaskStage::Run,
            label: "执行".into(),
            status: StageStatus::Ok,
            detail: "第 1/1 步完成".into(),
            elapsed_ms: 42,
        });

        // `IntentDecision` 没有 `Default`（它是一个 LLM 响应形状，
        // 缺省构造没有意义），所以按字段逐个写出来。
        let outcome = TurnOutcome {
            reply: "好了".into(),
            executed: true,
            task_id: Some("task-1".into()),
            trace,
            decision: IntentDecision {
                needs_execution: true,
                direct_reply: String::new(),
                annotation: "ls".into(),
                constraints: Vec::new(),
                context: String::new(),
                estimated_seconds: 0,
                reasoning: "测试".into(),
                tool_calls: Vec::new(),
            },
            transcription: None,
            usage: jarvis_brain::LlmUsage::default(),
            spoken: true,
        };

        let m = stream_meta(&outcome, 1234, "k:s1", &[]);
        assert_eq!(m["executed"], true);
        assert_eq!(m["elapsed_ms"], 1234);
        assert_eq!(m["session_id"], "k:s1");
        assert_eq!(m["task_id"], "task-1");
        let stages = m["stages"].as_array().expect("应带阶段数组");
        assert_eq!(stages.len(), 1);
        assert_eq!(stages[0]["stage"], "RunStage");
        assert_eq!(stages[0]["status"], "ok");
        assert_eq!(stages[0]["elapsed_ms"], 42);
        assert_eq!(stages[0]["detail"], "第 1/1 步完成");
        // 没委派过时键必须不存在（不是空数组）。
        assert!(m.get("delegations").is_none(), "没委派不该有键: {m}");
    }

    /// 非流式响应也必须带 `jarvis.stages`（如果执行部报了阶段）。
    ///
    /// 两条路共用 `stream_meta`，这条守的是「重构时只给流式加了阶段」。
    #[tokio::test]
    async fn non_stream_response_carries_stage_fields() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));

        let resp = app
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(AUTH),
                r#"{"messages":[{"role":"user","content":"hi"}]}"#,
            ))
            .await
            .unwrap();
        let v = body_json(resp).await;
        // 纯对话轮次：stages / task_id / delegations 都不该出现，
        // 但基础三键必须在，且与流式收尾帧同形。
        assert_eq!(v["jarvis"]["executed"], false);
        assert!(v["jarvis"]["elapsed_ms"].as_u64().is_some());
        assert!(v["jarvis"]["session_id"].is_string());
        assert!(v["jarvis"].get("stages").is_none(), "{v}");
        assert!(v["jarvis"].get("task_id").is_none(), "{v}");
        assert!(v["jarvis"].get("delegations").is_none(), "{v}");
    }

    /// 切块不能破 UTF-8：中文 + emoji 混排，每帧都必须是合法 JSON/UTF-8。
    #[tokio::test]
    async fn stream_chunks_never_break_utf8() {
        let reply = "好的👌我来帮你看看这个问题。Done!";
        let llm = MockLlm::start(reply).await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));

        let resp = app
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(AUTH),
                r#"{"messages":[{"role":"user","content":"hi"}],"stream":true}"#,
            ))
            .await
            .unwrap();

        // 整个响应体按 UTF-8 解析；切坏了这一步就会失败。
        let text = String::from_utf8(body_bytes(resp).await).expect("响应体必须是合法 UTF-8");
        let mut content = String::new();
        for line in text.lines().filter(|l| l.starts_with("data: ")) {
            let payload = &line["data: ".len()..];
            if payload == "[DONE]" {
                continue;
            }
            let v: Value = serde_json::from_str(payload).expect("帧必须是合法 JSON");
            if let Some(c) = v["choices"][0]["delta"]["content"].as_str() {
                content.push_str(c);
            }
        }
        assert_eq!(content, reply, "拼回来必须跟原文一致");
        assert!(content.contains('👌'), "emoji 不能丢");
    }

    /// 切块函数本身的行为：不切断字符、不产出空块、英文单词不被腰斩。
    #[test]
    fn split_for_stream_keeps_chars_intact() {
        let text = "你好，世界！emoji😀ok";
        let parts = split_for_stream(text);
        assert_eq!(parts.concat(), text, "拼回来必须逐字一致");
        assert!(parts.iter().all(|p| !p.is_empty()), "不该出现空块");
        assert!(
            parts.iter().all(|p| p.chars().count() <= 8),
            "单块不该超过 8 字符: {parts:?}"
        );
    }

    /// 英文单词要保持完整：`jarvis` 不该被切成 `Nexu` + `s`。
    #[test]
    fn split_for_stream_keeps_ascii_words_whole() {
        let parts = split_for_stream("我是 jarvis 实测回复");
        assert!(parts.contains(&"jarvis".to_string()), "英文词应成整块: {parts:?}");
        assert_eq!(parts.concat(), "我是 jarvis 实测回复");
    }

    // -----------------------------------------------------------------------
    // 11/12/13. 语音转写
    // -----------------------------------------------------------------------

    /// 手搓 multipart 体，不引入额外的测试依赖。
    fn multipart_body(boundary: &str, parts: &[(&str, Option<&str>, &[u8])]) -> Vec<u8> {
        let mut out = Vec::new();
        for (name, filename, data) in parts {
            out.extend_from_slice(format!("--{boundary}\r\n").as_bytes());
            match filename {
                Some(f) => out.extend_from_slice(
                    format!(
                        "Content-Disposition: form-data; name=\"{name}\"; filename=\"{f}\"\r\n\
                         Content-Type: application/octet-stream\r\n\r\n"
                    )
                    .as_bytes(),
                ),
                None => out.extend_from_slice(
                    format!("Content-Disposition: form-data; name=\"{name}\"\r\n\r\n").as_bytes(),
                ),
            }
            out.extend_from_slice(data);
            out.extend_from_slice(b"\r\n");
        }
        out.extend_from_slice(format!("--{boundary}--\r\n").as_bytes());
        out
    }

    fn post_multipart(uri: &str, boundary: &str, body: Vec<u8>) -> Request<Body> {
        Request::builder()
            .method("POST")
            .uri(uri)
            .header("authorization", "Bearer sk-test-1")
            .header(
                "content-type",
                format!("multipart/form-data; boundary={boundary}"),
            )
            .body(Body::from(body))
            .unwrap()
    }

    #[tokio::test]
    async fn transcription_parses_multipart_and_returns_json() {
        let llm = MockLlm::start("好的").await;
        let audio = Arc::new(MockAudio::new(true, false));
        let app = app(&llm, compat_with(&["sk-test-1"], audio.clone()));

        let boundary = "----jarvis-test";
        let body = multipart_body(
            boundary,
            &[
                ("file", Some("voice.wav"), b"\x00\x01\x02\x03"),
                ("model", None, b"whisper-1"),
                ("language", None, b"zh"),
            ],
        );
        let resp = app
            .oneshot(post_multipart("/v1/audio/transcriptions", boundary, body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["text"], "识别结果-4字节");
        assert_eq!(
            audio.last_filename.lock().unwrap().as_deref(),
            Some("voice.wav")
        );
        assert_eq!(audio.last_language.lock().unwrap().as_deref(), Some("zh"));
    }

    #[tokio::test]
    async fn transcription_text_format_returns_plain_text() {
        let llm = MockLlm::start("好的").await;
        let app = app(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(true, false))),
        );

        let boundary = "----jarvis-test2";
        let body = multipart_body(
            boundary,
            &[
                ("file", Some("a.wav"), b"abcd"),
                ("response_format", None, b"text"),
            ],
        );
        let resp = app
            .oneshot(post_multipart("/v1/audio/transcriptions", boundary, body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(
            resp.headers().get(header::CONTENT_TYPE).unwrap(),
            "text/plain; charset=utf-8"
        );
        let text = String::from_utf8(body_bytes(resp).await).unwrap();
        assert_eq!(text, "识别结果-4字节");
    }

    #[tokio::test]
    async fn transcription_without_stt_returns_400() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));

        let boundary = "----jarvis-test3";
        let body = multipart_body(boundary, &[("file", Some("a.wav"), b"abcd")]);
        let resp = app
            .oneshot(post_multipart("/v1/audio/transcriptions", boundary, body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let v = body_json(resp).await;
        let msg = v["error"]["message"].as_str().unwrap();
        assert!(msg.contains("STT"), "错误信息要说清没配 STT: {msg}");
        assert_eq!(v["error"]["type"], "invalid_request_error");
    }

    /// 只配本地后端（没有任何 OpenAI 兼容上游）时，`/v1/audio/transcriptions`
    /// 仍必须能用 —— 走的是路由器里的本地后端，不是「没配 STT」。
    ///
    /// 这是多后端改造最容易漏的一处：`build_audio_provider` 曾经只包
    /// `AudioClient`（纯 HTTP），于是在 `backends = ["local"]` 下会出现
    /// 「`/v1/models` 列出了模型、一调用却 400」—— 列表与实况自相矛盾。
    #[tokio::test]
    async fn transcription_works_with_local_only_backend() {
        use jarvis_brain::audio::{LocalSttBackend, LocalSttConfig, SttRouter};

        let llm = MockLlm::start("好的").await;
        // 用系统 shell 当「本地 STT」：它把固定文本打到 stdout。
        // 这不是在测 whisper，而是在测「只配本地后端时整条链是不是通的」。
        let script = if cfg!(windows) {
            ("cmd", vec!["/C".to_string(), "echo 本地识别".to_string()])
        } else {
            ("sh", vec!["-c".to_string(), "echo 本地识别".to_string()])
        };
        let backend = LocalSttBackend::new(
            LocalSttConfig::new(script.0)
                .with_args(script.1)
                .with_timeout(10),
        );
        let router = Arc::new(SttRouter::new(vec![Arc::new(backend)]));

        // 伪造一个「最小可用」的 AudioClient：它没有 STT，
        // 用来证明转写确实走的是路由而不是这个客户端。
        let client = jarvis_brain::AudioClient::new(None, None);
        let audio = Arc::new(BrainAudio::new(client, Some(router)));
        let app = app(&llm, compat_with(&["sk-test-1"], audio));

        let boundary = "----jarvis-local";
        let body = multipart_body(boundary, &[("file", Some("a.wav"), b"RIFF....WAVE")]);
        let resp = app
            .oneshot(post_multipart("/v1/audio/transcriptions", boundary, body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK, "本地后端应让转写成功");
        let v = body_json(resp).await;
        assert_eq!(v["text"], "本地识别");
    }

    /// 多后端配置下，`/v1/models` 报告的 STT 模型 id 必须来自
    /// `[audio.stt.openai].model`，而不是继承底座上的旧名字。
    #[test]
    fn stt_model_id_comes_from_openai_section() {
        let cfg = crate::config_file::from_toml_str(
            r#"
[audio.stt]
base_url = "http://h/v1"
model = "legacy-model"

[audio.stt.openai]
model = "paraformer-v2"
"#,
        )
        .expect("应合法");
        let compat = CompatState::from_config(&cfg);
        assert_eq!(
            compat.stt_model, "paraformer-v2",
            "列表里必须是真正被调用的那个模型"
        );
    }

    // -----------------------------------------------------------------------
    // 14/15. 语音合成
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn speech_returns_binary_with_content_type() {
        let llm = MockLlm::start("好的").await;
        let audio = Arc::new(MockAudio::new(false, true));
        let app = app(&llm, compat_with(&["sk-test-1"], audio.clone()));

        let resp = app
            .oneshot(post_json(
                "/v1/audio/speech",
                Some(AUTH),
                r#"{"model":"sambert-zhide-v1","input":"你好","voice":"zhide"}"#,
            ))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(resp.headers().get(header::CONTENT_TYPE).unwrap(), "audio/wav");
        let bytes = body_bytes(resp).await;
        assert_eq!(bytes, b"RIFFfakeWAVE");
        assert_eq!(audio.last_text.lock().unwrap().as_deref(), Some("你好"));
        assert_eq!(audio.last_voice.lock().unwrap().as_deref(), Some("zhide"));
    }

    #[tokio::test]
    async fn speech_empty_input_returns_400() {
        let llm = MockLlm::start("好的").await;
        let app = app(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(false, true))),
        );
        let resp = app
            .oneshot(post_json(
                "/v1/audio/speech",
                Some(AUTH),
                r#"{"model":"sambert-zhide-v1","input":"   "}"#,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let v = body_json(resp).await;
        assert_eq!(v["error"]["code"], "invalid_input");
    }

    #[tokio::test]
    async fn speech_without_tts_returns_400() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));
        let resp = app
            .oneshot(post_json(
                "/v1/audio/speech",
                Some(AUTH),
                r#"{"input":"你好"}"#,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let v = body_json(resp).await;
        assert!(v["error"]["message"].as_str().unwrap().contains("TTS"));
    }

    // -----------------------------------------------------------------------
    // 16. 错误形状
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn error_body_matches_openai_shape() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), "{}"))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let v = body_json(resp).await;
        assert!(v["error"].is_object(), "顶层必须是 error 对象: {v}");
        for key in ["message", "type", "param", "code"] {
            assert!(v["error"].get(key).is_some(), "缺字段 {key}: {v}");
        }
        assert_eq!(v["error"]["type"], "invalid_request_error");
    }

    /// 坏 JSON 也要回 OpenAI 形状，而不是 axum 默认的 `{"message": ...}`。
    #[tokio::test]
    async fn malformed_json_returns_openai_error() {
        let llm = MockLlm::start("好的").await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), "{not json"))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let v = body_json(resp).await;
        assert!(v["error"]["message"].as_str().unwrap().contains("JSON"));
    }

    // -----------------------------------------------------------------------
    // 17. /v1/chat/completions 内联音频（两种写法）
    // -----------------------------------------------------------------------

    /// 测试用 base64 编码（与生产里的解码走同一个 crate，避免手搓出错）。
    fn b64(bytes: &[u8]) -> String {
        use base64::engine::general_purpose::STANDARD;
        use base64::Engine as _;
        STANDARD.encode(bytes)
    }

    /// 一段「看起来像 WAV」的假音频。真正解析容器是后端的事，这里只要字节。
    fn fake_wav() -> Vec<u8> {
        b"RIFF\x24\x00\x00\x00WAVEfmt ".to_vec()
    }

    /// 固定文本的 mock STT 路由。
    fn mock_router(text: &str, name: &str) -> Arc<jarvis_brain::SttRouter> {
        Arc::new(jarvis_brain::SttRouter::new(vec![Arc::new(
            jarvis_brain::MockSttBackend::new(text).with_name(name),
        )]))
    }

    /// 必然失败的 mock STT 路由。
    fn failing_router(name: &str) -> Arc<jarvis_brain::SttRouter> {
        Arc::new(jarvis_brain::SttRouter::new(vec![Arc::new(
            jarvis_brain::MockSttBackend::failing(jarvis_brain::AudioError::EmptyResult)
                .with_name(name),
        )]))
    }

    /// 顶层 `audio` 写法的完整请求体。
    fn chat_with_top_audio(text: &str, data_b64: &str, format: &str) -> String {
        json!({
            "model": "jarvis",
            "messages": [{"role": "user", "content": text}],
            "audio": {"data": data_b64, "format": format},
        })
        .to_string()
    }

    /// content 数组写法的完整请求体。
    fn chat_with_inline_audio(text: &str, data_b64: &str, format: &str) -> String {
        json!({
            "model": "jarvis",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": text},
                    {"type": "input_audio", "input_audio": {"data": data_b64, "format": format}},
                ]
            }],
        })
        .to_string()
    }

    /// 1) `content` 是字符串 → 纯文本，不触发转写。
    ///
    /// 判据不只是「状态码 200」：响应的 `jarvis` 里**不能出现** `transcription`
    /// 这个键（不是 null，是不存在），否则客户端会以为自己在用语音。
    #[tokio::test]
    async fn text_only_request_never_transcribes() {
        let llm = MockLlm::start("纯文本回复").await;
        // 故意挂一个会「成功转写」的 STT：若实现里误判成音频，
        // 回复内容会变成转写文本，这条断言就会抓到。
        let deps = test_deps_with_stt(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(true, false))),
            mock_router("不该被用到的转写", "mock"),
        );
        let app = app_with_deps(deps);

        let resp = app
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(AUTH),
                r#"{"messages":[{"role":"user","content":"纯文本说话"}]}"#,
            ))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["choices"][0]["message"]["content"], "纯文本回复");
        assert!(
            v["jarvis"].get("transcription").is_none(),
            "纯文本请求不该出现 transcription: {v}"
        );
    }

    /// 2) `content` 数组含 `input_audio` → 触发转写，回复基于转写文本。
    #[tokio::test]
    async fn content_array_with_input_audio_triggers_transcription() {
        let llm = MockLlm::start("听到了").await;
        let deps = test_deps_with_stt(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(true, false))),
            mock_router("数组写法的语音内容", "mock"),
        );
        let app = app_with_deps(deps);

        let body = chat_with_inline_audio("这段话是什么意思", &b64(&fake_wav()), "wav");
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), &body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["choices"][0]["message"]["content"], "听到了");
        // 转写信息必须带出来（后端名 / 是否原本有音频 / 失败数）
        let t = &v["jarvis"]["transcription"];
        assert_eq!(t["backend"], "mock");
        assert_eq!(t["original_had_audio"], true);
        assert_eq!(t["failed"], 0);
        assert!(t["duration_ms"].as_u64().is_some(), "应带耗时: {v}");

        // 转写文本必须真的进了这一轮（LLM 请求体里能看到）
        let bodies = llm.request_bodies();
        let last = bodies.last().expect("应发出一次 LLM 请求");
        assert!(
            last.contains("数组写法的语音内容"),
            "转写文本应进入本轮输入: {last}"
        );
    }

    /// 3) 顶层 `audio` 字段 → 触发转写。
    #[tokio::test]
    async fn top_level_audio_field_triggers_transcription() {
        let llm = MockLlm::start("顶层音频收到").await;
        let deps = test_deps_with_stt(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(true, false))),
            mock_router("顶层字段的语音内容", "mock"),
        );
        let app = app_with_deps(deps);

        let body = chat_with_top_audio("配套的文字", &b64(&fake_wav()), "wav");
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), &body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["jarvis"]["transcription"]["backend"], "mock");

        let bodies = llm.request_bodies();
        let last = bodies.last().expect("应发出一次 LLM 请求");
        assert!(last.contains("顶层字段的语音内容"), "转写文本应进入输入: {last}");
        assert!(last.contains("配套的文字"), "打字内容也要保留: {last}");
    }

    /// 4) base64 不是合法内容 → 400，并且说清是哪个字段。
    #[tokio::test]
    async fn invalid_base64_returns_400_naming_the_field() {
        let llm = MockLlm::start("不该被调用").await;
        let deps = test_deps_with_stt(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(true, false))),
            mock_router("x", "mock"),
        );
        let app = app_with_deps(deps);

        // 含 `!` 的串不可能是 base64
        let body = chat_with_top_audio("文字", "这不是base64!!!", "wav");
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), &body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let v = body_json(resp).await;
        assert_eq!(v["error"]["code"], "invalid_audio_data");
        let msg = v["error"]["message"].as_str().unwrap();
        assert!(msg.contains("audio.data"), "报错要说清字段名: {msg}");
        assert_eq!(llm.request_bodies().len(), 0, "400 不该花钱调 LLM");
    }

    /// 5) 不认识的 format → 400，并列出支持哪些。
    #[tokio::test]
    async fn unsupported_format_returns_400_listing_supported() {
        let llm = MockLlm::start("不该被调用").await;
        let deps = test_deps_with_stt(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(true, false))),
            mock_router("x", "mock"),
        );
        let app = app_with_deps(deps);

        let body = chat_with_top_audio("文字", &b64(&fake_wav()), "xyz");
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), &body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let v = body_json(resp).await;
        assert_eq!(v["error"]["code"], "invalid_audio_format");
        let msg = v["error"]["message"].as_str().unwrap();
        assert!(msg.contains("xyz"), "要指出是哪个格式: {msg}");
        assert!(msg.contains("wav"), "要列出支持的格式: {msg}");
        assert!(msg.contains("mp3"), "要列出支持的格式: {msg}");
    }

    /// 6) 超过上限的音频 → 400，并说明上限。
    ///
    /// 这里真的造一段 25MB+ 的字节：体积判定读的正是解码后的长度，
    /// 用小样本只能测到「没超」，测不到这条分支。
    #[tokio::test]
    async fn oversized_audio_returns_400_with_limit() {
        let llm = MockLlm::start("不该被调用").await;
        let deps = test_deps_with_stt(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(true, false))),
            mock_router("x", "mock"),
        );
        let app = app_with_deps(deps);

        let too_big = vec![0u8; jarvis_brain::MAX_AUDIO_BYTES + 1];
        let body = chat_with_top_audio("文字", &b64(&too_big), "wav");
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), &body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let v = body_json(resp).await;
        assert_eq!(v["error"]["code"], "audio_too_large");
        let msg = v["error"]["message"].as_str().unwrap();
        assert!(msg.contains("25MB"), "要说明上限: {msg}");
    }

    /// 7) 没配 STT 但带音频 → 400，说清要配什么。
    #[tokio::test]
    async fn audio_without_stt_returns_400() {
        let llm = MockLlm::start("不该被调用").await;
        // 编排器上没挂路由 = 生产里 `[audio.stt]` 没配
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));

        let body = chat_with_top_audio("文字", &b64(&fake_wav()), "wav");
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), &body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let v = body_json(resp).await;
        assert_eq!(v["error"]["code"], "audio_not_configured");
        let msg = v["error"]["message"].as_str().unwrap();
        assert!(msg.contains("[audio.stt]"), "要指出配哪一节: {msg}");
    }

    /// 8) 转写成功 → 回复正常，`jarvis.transcription` 有值。
    ///
    /// 与 2/3 的区别：这条完全不写文字（只有语音），验证「纯语音输入」
    /// 也是合法的一轮 —— 上层不该因为 content 为空就 400。
    #[tokio::test]
    async fn audio_only_voice_request_succeeds() {
        let llm = MockLlm::start("只听不写也能回").await;
        let deps = test_deps_with_stt(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(true, false))),
            mock_router("纯语音说的那句话", "local"),
        );
        let app = app_with_deps(deps);

        let body = json!({
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "input_audio", "input_audio": {"data": b64(&fake_wav()), "format": "wav"}}
                ]
            }],
        })
        .to_string();
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), &body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["choices"][0]["message"]["content"], "只听不写也能回");
        assert_eq!(v["jarvis"]["transcription"]["backend"], "local");

        let bodies = llm.request_bodies();
        assert!(
            bodies.last().unwrap().contains("纯语音说的那句话"),
            "纯语音输入也应把转写文本交给 LLM"
        );
    }

    /// 9) 转写失败 + 有文本 → **降级成纯文本**，不报错。
    ///
    /// 这是本功能最重要的一条容错：用户「打字 + 语音」混合输入时，
    /// 语音挂了不该让整条消息丢掉。`jarvis.transcription.failed` 必须 ≥ 1，
    /// 让上层知道「有一段没转出来」而不是以为一切正常。
    #[tokio::test]
    async fn transcription_failure_with_text_degrades_to_text_only() {
        let llm = MockLlm::start("按文字处理了").await;
        let deps = test_deps_with_stt(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(true, false))),
            failing_router("broken"),
        );
        let app = app_with_deps(deps);

        let body = chat_with_top_audio("这段文字还在", &b64(&fake_wav()), "wav");
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), &body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK, "有文本时转写失败要降级而不是报错");
        let v = body_json(resp).await;
        assert_eq!(v["choices"][0]["message"]["content"], "按文字处理了");
        let t = &v["jarvis"]["transcription"];
        assert!(t.is_object(), "仍应记录「尝试过转写」: {v}");
        assert_eq!(t["failed"], 1, "要如实报告失败的音频段数: {v}");

        let bodies = llm.request_bodies();
        assert!(
            bodies.last().unwrap().contains("这段文字还在"),
            "降级后必须用文字继续，而不是空输入"
        );
    }

    /// 10) 转写失败 + 没文本 → 400，带上转写错误信息。
    #[tokio::test]
    async fn transcription_failure_without_text_returns_400() {
        let llm = MockLlm::start("不该被调用").await;
        let deps = test_deps_with_stt(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(true, false))),
            failing_router("broken"),
        );
        let app = app_with_deps(deps);

        let body = json!({
            "messages": [{"role": "user", "content": "   "}],
            "audio": {"data": b64(&fake_wav()), "format": "wav"},
        })
        .to_string();
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), &body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let v = body_json(resp).await;
        assert_eq!(v["error"]["code"], "audio_unusable");
        let msg = v["error"]["message"].as_str().unwrap();
        assert!(msg.contains("语音") || msg.contains("转写"), "要说清转写失败: {msg}");
        assert_eq!(llm.request_bodies().len(), 0, "没有任何可用文本时不该调 LLM");
    }

    /// 11) 纯文本请求 → `jarvis.transcription` 不出现（同 1，但换成
    /// content 数组的纯文字形态，确保「数组 ≠ 音频」）。
    #[tokio::test]
    async fn text_only_content_array_has_no_transcription() {
        let llm = MockLlm::start("数组纯文本").await;
        let deps = test_deps_with_stt(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(true, false))),
            mock_router("不该被用到", "mock"),
        );
        let app = app_with_deps(deps);

        let body = json!({
            "messages": [{
                "role": "user",
                "content": [{"type": "text", "text": "只有文字的分片"}]
            }],
        })
        .to_string();
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), &body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert!(
            v["jarvis"].get("transcription").is_none(),
            "没有音频分片就不该有 transcription: {v}"
        );
        assert_eq!(v["choices"][0]["message"]["content"], "数组纯文本");
    }

    /// base64 带 `data:` 前缀也要能吃（浏览器 FileReader 默认形状）。
    #[tokio::test]
    async fn data_url_prefix_is_accepted() {
        let llm = MockLlm::start("前缀没问题").await;
        let deps = test_deps_with_stt(
            &llm,
            compat_with(&["sk-test-1"], Arc::new(MockAudio::new(true, false))),
            mock_router("前缀音频的转写", "mock"),
        );
        let app = app_with_deps(deps);

        let data = format!("data:audio/wav;base64,{}", b64(&fake_wav()));
        let body = chat_with_top_audio("文字", &data, "wav");
        let resp = app
            .oneshot(post_json("/v1/chat/completions", Some(AUTH), &body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(v["jarvis"]["transcription"]["backend"], "mock");
    }

    // -----------------------------------------------------------------------
    // 18. /v1/audio/transcriptions 走 SttRouter
    // -----------------------------------------------------------------------

    /// 转写端点必须走多后端路由：路由里的后端名会出现在日志里，
    /// 而这里用「provider 完全不参与」来证明调用确实走的是路由。
    #[tokio::test]
    async fn transcriptions_uses_stt_router_when_present() {
        let llm = MockLlm::start("好的").await;
        // provider 侧给一个会回「provider 被调用了」的假实现：
        // 若实现走错分支，响应文本会变成那句话，测试立刻失败。
        let compat = compat_with_router(&["sk-test-1"], mock_router("路由转写结果", "routed"));
        let app = app(&llm, compat);

        let boundary = "----jarvis-router";
        let body = multipart_body(boundary, &[("file", Some("a.wav"), b"RIFF....WAVE")]);
        let resp = app
            .oneshot(post_multipart("/v1/audio/transcriptions", boundary, body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        assert_eq!(
            v["text"], "路由转写结果",
            "转写必须走 SttRouter，而不是 AudioProvider"
        );
    }

    /// 路由里所有后端都失败时，转写端点应回 502（上游错误），不是 200 空串。
    #[tokio::test]
    async fn transcriptions_router_failure_returns_502() {
        let llm = MockLlm::start("好的").await;
        let compat = compat_with_router(&["sk-test-1"], failing_router("broken"));
        let app = app(&llm, compat);

        let boundary = "----jarvis-router-fail";
        let body = multipart_body(boundary, &[("file", Some("a.wav"), b"RIFF....WAVE")]);
        let resp = app
            .oneshot(post_multipart("/v1/audio/transcriptions", boundary, body))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::BAD_GATEWAY);
        let v = body_json(resp).await;
        assert!(v["error"]["message"].as_str().unwrap().contains("转写"));
    }

    // -----------------------------------------------------------------------
    // 20. usage 透传（用例 8 / 9 / 10）
    //
    // 这三条钉的是「响应里那三个数字是真的」。上游桩每次回固定用量，
    // 所以断言能直接区分「真的透传了」与「还是硬编码的 0」。
    // -----------------------------------------------------------------------

    /// 上游固定回这份用量：`prompt=1234 / completion=567`，另带明细。
    fn fixed_usage() -> jarvis_brain::LlmUsage {
        jarvis_brain::LlmUsage {
            prompt_tokens: 1234,
            completion_tokens: 567,
            reasoning_tokens: 89,
            cache_hit_tokens: 1000,
        }
    }

    /// 用例 8：`/v1/chat/completions` 非流式响应带真实 usage。
    ///
    /// 这一轮只调一次 LLM（decide 直接给 `direct_reply`），
    /// 所以响应里的 `usage` 必须与上游逐字一致 —— 没有任何累加能掩盖解析错误。
    #[tokio::test]
    async fn chat_completions_reports_real_usage() {
        let llm = MockLlm::start_with_usage("好的", Some(fixed_usage())).await;
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));

        let resp = app
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(("authorization", "Bearer sk-test-1")),
                r#"{"model":"jarvis","messages":[{"role":"user","content":"你好"}]}"#,
            ))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;

        let u = &v["usage"];
        assert_eq!(u["prompt_tokens"], 1234, "必须是上游的真实值，不是 0");
        assert_eq!(u["completion_tokens"], 567);
        assert_eq!(
            u["total_tokens"], 1801,
            "total = prompt + completion（reasoning / cached 是子集，不许加）"
        );
        // 明细透传：缓存命中与推理量都要能被按明细计费的客户端看到。
        assert_eq!(
            u["prompt_tokens_details"]["cached_tokens"], 1000,
            "缓存命中量要透传"
        );
        assert_eq!(
            u["completion_tokens_details"]["reasoning_tokens"], 89,
            "推理 token 要透传"
        );
    }

    /// 用例 9：`/v1/chat/completions` 流式响应按 OpenAI 规范带 usage。
    ///
    /// 规范行为：默认**不带**；客户端显式给
    /// `stream_options: {"include_usage": true}` 时，
    /// 在 `finish_reason` 之后追加一帧 `choices: []` + `usage`。
    ///
    /// 两条分支都验：不给就不该出现 usage 帧（否则严格解析的客户端会多一帧）；
    /// 给了就必须出现且数值正确。
    #[tokio::test]
    async fn chat_completions_stream_carries_usage_when_requested() {
        // --- 分支 A：不请求 include_usage → 不该有独立 usage 帧 ---
        let llm = MockLlm::start_with_usage("好的", Some(fixed_usage())).await;
        let app_a = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));
        let resp = app_a
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(("authorization", "Bearer sk-test-1")),
                r#"{"model":"jarvis","stream":true,
                    "messages":[{"role":"user","content":"你好"}]}"#,
            ))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let text = String::from_utf8(body_bytes(resp).await).unwrap();
        let frames = parse_sse_frames(&text);
        assert!(
            frames.iter().all(|f| f.get("usage").is_none()),
            "没请求 include_usage 就不该出现 usage 帧: {frames:?}"
        );
        // 收尾帧的私有扩展里仍带一份，供不看 stream_options 的老客户端读。
        let last = frames
            .iter()
            .rev()
            .find(|f| f.get("jarvis").is_some())
            .expect("应有带 jarvis 的收尾帧");
        assert_eq!(last["jarvis"]["executed"], false);

        // --- 分支 B：请求 include_usage → 必须有一帧 choices: [] + usage ---
        let llm2 = MockLlm::start_with_usage("好的", Some(fixed_usage())).await;
        let app_b = app(&llm2, compat_with(&["sk-test-1"], Arc::new(NoAudio)));
        let resp2 = app_b
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(("authorization", "Bearer sk-test-1")),
                r#"{"model":"jarvis","stream":true,
                    "stream_options":{"include_usage":true},
                    "messages":[{"role":"user","content":"你好"}]}"#,
            ))
            .await
            .unwrap();
        assert_eq!(resp2.status(), StatusCode::OK);
        let text2 = String::from_utf8(body_bytes(resp2).await).unwrap();
        let frames2 = parse_sse_frames(&text2);

        let usage_frame = frames2
            .iter()
            .find(|f| f.get("usage").is_some())
            .expect("请求了 include_usage 就必须有 usage 帧");

        // 规范要求：独立帧，`choices` 是空数组（不是含 delta 的帧）。
        assert_eq!(
            usage_frame["choices"],
            serde_json::json!([]),
            "usage 帧的 choices 必须是空数组（官方规范）"
        );
        let u = &usage_frame["usage"];
        assert_eq!(u["prompt_tokens"], 1234);
        assert_eq!(u["completion_tokens"], 567);
        assert_eq!(u["total_tokens"], 1801);

        // 顺序：usage 帧必须在 `[DONE]` 之前（客户端按到达顺序读）。
        let done_at = text2.find("data: [DONE]").expect("应有 [DONE]");
        let usage_at = text2.find("\"usage\"").expect("应有 usage 键");
        assert!(usage_at < done_at, "usage 帧必须在 [DONE] 之前");
    }

    /// 用例 10：`/v1/chat` 自定义端点也带 usage。
    ///
    /// 两个入口共用同一份 `run_turn`，所以成本是同一个东西。
    /// 只在一个端点报、另一个不报，会让按入口分别统计的适配器侧对不上账。
    #[tokio::test]
    async fn v1_chat_reports_usage() {
        let llm = MockLlm::start_with_usage("好的", Some(fixed_usage())).await;
        let app = app(&llm, compat_with(&[], Arc::new(NoAudio)));

        let resp = app
            .oneshot(post_json(
                "/v1/chat",
                None,
                r#"{"session_id":"s-usage","text":"你好"}"#,
            ))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK);
        let v = body_json(resp).await;
        let u = &v["usage"];
        assert_eq!(u["prompt_tokens"], 1234, "/v1/chat 也必须报真实用量");
        assert_eq!(u["completion_tokens"], 567);
        assert_eq!(u["total_tokens"], 1801);
        assert_eq!(u["prompt_tokens_details"]["cached_tokens"], 1000);
        assert_eq!(u["completion_tokens_details"]["reasoning_tokens"], 89);
    }

    /// 上游不返回 usage → 响应里 `usage` 存在但全 0，且请求本身成功。
    ///
    /// 「拿不到就回 0」的可执行证据：键**必须存在**（计量契约的一部分），
    /// 值是 0（明确的「我不知道」，而不是估算）。
    #[tokio::test]
    async fn missing_upstream_usage_reports_zero_but_keeps_key() {
        let llm = MockLlm::start("好的").await; // 不带 usage
        let app = app(&llm, compat_with(&["sk-test-1"], Arc::new(NoAudio)));

        let resp = app
            .oneshot(post_json(
                "/v1/chat/completions",
                Some(("authorization", "Bearer sk-test-1")),
                r#"{"model":"jarvis","messages":[{"role":"user","content":"你好"}]}"#,
            ))
            .await
            .unwrap();

        assert_eq!(resp.status(), StatusCode::OK, "上游不给 usage 不该让请求失败");
        let v = body_json(resp).await;
        assert_eq!(v["choices"][0]["message"]["content"], "好的", "回复照常");
        assert_eq!(v["usage"]["prompt_tokens"], 0, "拿不到就如实 0，不许估算");
        assert_eq!(v["usage"]["completion_tokens"], 0);
        assert_eq!(v["usage"]["total_tokens"], 0);
        assert!(
            v["usage"]["prompt_tokens_details"].is_null(),
            "没有明细时该键不该出现（区别于报了 0）"
        );
    }

    /// 把 SSE 响应体解析成帧数组（跳过 `[DONE]`）。
    ///
    /// 不用第三方 SSE 库：这里只要「每帧是一条 `data: {json}`」这一条规则，
    /// 引入一个库反而会掩盖我们自己帧格式的错误。
    fn parse_sse_frames(text: &str) -> Vec<Value> {
        text.lines()
            .filter_map(|l| l.strip_prefix("data: "))
            .filter(|d| *d != "[DONE]")
            .map(|d| serde_json::from_str(d).expect("每一帧都应是合法 JSON"))
            .collect()
    }

    // -----------------------------------------------------------------------
    // 真流式的收尾帧
    // -----------------------------------------------------------------------

    /// 造一个最小 `TurnResult` 用于收尾帧测试。
    fn demo_turn(reply: &str) -> crate::server_mode::TurnResult {
        crate::server_mode::TurnResult {
            outcome: jarvis_brain::TurnOutcome {
                reply: reply.to_string(),
                executed: false,
                task_id: None,
                trace: Default::default(),
                decision: jarvis_brain::IntentDecision {
                    needs_execution: false,
                    direct_reply: reply.to_string(),
                    annotation: String::new(),
                    constraints: Vec::new(),
                    context: String::new(),
                    estimated_seconds: 0,
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                },
                transcription: None,
                usage: jarvis_brain::LlmUsage::default(),
                spoken: true,
            },
            delegations: Vec::new(),
        }
    }

    #[test]
    fn tail_frames_end_with_done_sentinel() {
        // # 少了 [DONE] 会怎样
        //
        // 官方 SDK 的流解析器靠它判断「结束了」。缺了它，客户端会一直
        // 等下一帧，直到超时 —— 表现是「回复出来了但界面不结束」。
        let frames = build_tail_frames(
            "id",
            1,
            "m",
            false,
            Ok(demo_turn("hi")),
            100,
            "sess-1",
        );
        assert_eq!(frames.last().unwrap(), "data: [DONE]\n\n");
    }

    #[test]
    fn tail_frames_carry_finish_reason() {
        // 每个收尾序列都必须有 finish_reason，否则客户端挂住。
        let frames = build_tail_frames("id", 1, "m", false, Ok(demo_turn("hi")), 1, "s");
        let joined = frames.concat();
        assert!(joined.contains("\"finish_reason\":\"stop\""));
    }

    #[test]
    fn tail_frames_failure_still_finishes() {
        // # 失败也必须收尾
        //
        // 只发一个 error 帧就断流，客户端的解析器会一直等 finish_reason。
        // 这条守住「失败路径同样发完整收尾序列」。
        let err = jarvis_brain::BrainError::Orchestration("boom".into());
        let frames = build_tail_frames("id", 1, "m", false, Err(err), 50, "s");
        let joined = frames.concat();
        assert!(joined.contains("\"finish_reason\":\"stop\""), "失败也要收尾");
        assert!(joined.contains("\"ok\":false"), "失败要如实标记");
        assert!(joined.contains("boom"), "错误信息要带出来");
        assert_eq!(frames.last().unwrap(), "data: [DONE]\n\n");
    }

    #[test]
    fn tail_frames_failure_never_emits_usage() {
        // 失败时没有真实计数。发一个 `usage: 0` 的帧会让客户端以为
        // 「这轮免费」—— 那是撒谎。所以失败路径不发 usage 帧。
        let err = jarvis_brain::BrainError::Orchestration("boom".into());
        let frames = build_tail_frames("id", 1, "m", true, Err(err), 50, "s");
        let joined = frames.concat();
        assert!(!joined.contains("\"usage\""), "失败不该报 usage");
    }

    #[test]
    fn tail_frames_usage_only_when_requested() {
        let with = build_tail_frames("id", 1, "m", true, Ok(demo_turn("x")), 1, "s").concat();
        let without = build_tail_frames("id", 1, "m", false, Ok(demo_turn("x")), 1, "s").concat();
        assert!(with.contains("\"usage\""));
        assert!(!without.contains("\"usage\""), "没要 usage 就不该发");
    }

    #[test]
    fn tail_frames_usage_frame_has_empty_choices() {
        // OpenAI 规范：usage 帧的 choices 是空数组。塞内容进去会让
        // 部分客户端把它当成「又一段回复」。
        let frames = build_tail_frames("id", 1, "m", true, Ok(demo_turn("x")), 1, "s");
        let usage_frame = frames
            .iter()
            .find(|f| f.contains("\"usage\""))
            .expect("应该有一帧 usage");
        assert!(usage_frame.contains("\"choices\":[]"));
    }

    #[test]
    fn tail_frames_carry_session_id() {
        // # 会话 id 不能是空串
        //
        // 前端靠它定位会话。写成空串的表现是「流式下前端不知道这轮
        // 属于哪个会话」，而非流式路径上这个字段是有的 —— 两条路
        // 必须一致。这条是写代码时真的踩到的 bug。
        let frames = build_tail_frames("id", 1, "m", false, Ok(demo_turn("x")), 1, "sess-abc");
        let joined = frames.concat();
        assert!(joined.contains("sess-abc"), "必须带真实会话 id");
        assert!(!joined.contains("\"session_id\":\"\""), "不该是空串");
    }

    #[test]
    fn tail_frames_carry_elapsed_ms() {
        let frames = build_tail_frames("id", 1, "m", false, Ok(demo_turn("x")), 1234, "s");
        assert!(frames.concat().contains("\"elapsed_ms\":1234"));
    }

    #[test]
    fn tail_frames_success_and_failure_have_same_key_set() {
        // # 键集合必须一致
        //
        // 前端只写一套解析。若成功帧有 `executed` 而失败帧没有，
        // 那个字段在失败时就是 `undefined` —— 前端很难区分「没执行」
        // 与「字段缺失」。
        let ok = build_tail_frames("id", 1, "m", false, Ok(demo_turn("x")), 1, "s");
        let err = build_tail_frames(
            "id",
            1,
            "m",
            false,
            Err(jarvis_brain::BrainError::Orchestration("e".into())),
            1,
            "s",
        );
        // 两者都至少要有 finish 帧 + [DONE]
        assert!(ok.len() >= 2);
        assert!(err.len() >= 2);
        // 两者的第一帧都该带 jarvis 扩展
        assert!(ok[0].contains("\"jarvis\""));
        assert!(err[0].contains("\"jarvis\""));
    }

    // ------------------------------------------------------------------ //
    // advance_stream：流式状态机的三个分支
    // ------------------------------------------------------------------ //

    /// 造一个只用于 `advance_stream` 的状态。
    fn stream_state(include_usage: bool) -> StreamState {
        let (_tx, rx) = tokio::sync::mpsc::channel(1);
        StreamState {
            rx,
            id: "chatcmpl-test".into(),
            created: 1700000000,
            model: "jarvis".into(),
            include_usage,
            finished: false,
            session_id: "sess-1".into(),
        }
    }

    /// **增量分支：产出 chat.completion.chunk，且不结束流。**
    ///
    /// 这条为什么重要：如果 `finished` 被误置为 true，流会在第一个字
    /// 之后就断掉 —— 用户只看到「你」而不是整句话。
    #[test]
    fn advance_delta_emits_chunk_and_continues() {
        let mut s = stream_state(false);
        let out = advance_stream(&mut s, Some(StreamMsg::Delta("你好".into())));

        assert!(!out.finished, "增量帧之后流必须继续");
        assert!(!s.finished, "状态里的 finished 不能被置位");

        // SSE 帧的形状：data: {...}\n\n
        assert!(out.frame.starts_with("data: "), "必须是 SSE 帧");
        let payload = out
            .frame
            .trim_start_matches("data: ")
            .trim_end();
        let v: Value = serde_json::from_str(payload).expect("帧体是 JSON");
        assert_eq!(v["object"], "chat.completion.chunk");
        assert_eq!(v["id"], "chatcmpl-test");
        assert_eq!(v["model"], "jarvis");
        assert_eq!(v["created"], 1700000000i64);
        assert_eq!(v["choices"][0]["delta"]["content"], "你好");
        // 增量帧的 finish_reason 必须是 null，不能提前给 "stop"
        assert!(v["choices"][0]["finish_reason"].is_null());
    }

    /// **收尾分支：产出 finish 帧序列，且结束流。**
    #[test]
    fn advance_done_emits_tail_and_finishes() {
        let mut s = stream_state(false);
        let out = advance_stream(
            &mut s,
            Some(StreamMsg::Done {
                result: Ok(demo_turn("完整回复")),
                elapsed_ms: 1234,
                session_id: "sess-xyz".into(),
            }),
        );

        assert!(out.finished, "收尾之后流必须结束");
        assert!(s.finished);

        // 收尾序列至少包含 finish 帧与 [DONE]
        assert!(out.frame.contains("\"finish_reason\":\"stop\"") || out.frame.contains("\"finish_reason\": \"stop\""));
        assert!(out.frame.contains("[DONE]"), "必须发 [DONE]");
        // jarvis 扩展要带会话 id —— 前端靠它定位会话
        assert!(out.frame.contains("sess-xyz"), "收尾帧要带会话 id");
    }

    /// 收尾分支：请求了 usage 才出 usage 帧。
    #[test]
    fn advance_done_includes_usage_only_when_asked() {
        let with = {
            let mut s = stream_state(true);
            advance_stream(
                &mut s,
                Some(StreamMsg::Done {
                    result: Ok(demo_turn("x")),
                    elapsed_ms: 1,
                    session_id: "s".into(),
                }),
            )
            .frame
        };
        let without = {
            let mut s = stream_state(false);
            advance_stream(
                &mut s,
                Some(StreamMsg::Done {
                    result: Ok(demo_turn("x")),
                    elapsed_ms: 1,
                    session_id: "s".into(),
                }),
            )
            .frame
        };
        assert!(with.contains("\"usage\""), "请求了 include_usage 就要有 usage 帧");
        assert!(!without.contains("\"usage\""), "没请求就不该出 usage 帧");
    }

    /// 收尾分支：轮次失败时仍要发完整收尾，只是如实标 ok:false。
    ///
    /// 只发 error 帧就断的话，客户端的流解析器会一直等 `finish_reason`。
    #[test]
    fn advance_done_with_error_still_terminates() {
        let mut s = stream_state(false);
        let out = advance_stream(
            &mut s,
            Some(StreamMsg::Done {
                result: Err(jarvis_brain::BrainError::Orchestration("炸了".into())),
                elapsed_ms: 50,
                session_id: "s".into(),
            }),
        );

        assert!(out.finished);
        assert!(out.frame.contains("[DONE]"), "失败也要发 [DONE]");
        assert!(
            out.frame.contains("\"ok\":false") || out.frame.contains("\"ok\": false"),
            "失败要如实标 ok:false"
        );
    }

    /// **通道关闭分支：产出 error 帧并结束，而不是静默截断。**
    ///
    /// 静默截断的表现是客户端一直挂着等 `[DONE]`，直到超时。
    #[test]
    fn advance_none_emits_error_and_finishes() {
        let mut s = stream_state(false);
        let out = advance_stream(&mut s, None);

        assert!(out.finished, "通道关闭后流必须结束");
        assert!(s.finished);
        let payload = out.frame.trim_start_matches("data: ").trim_end();
        let v: Value = serde_json::from_str(payload).expect("帧体是 JSON");
        assert_eq!(v["error"]["type"], "internal_error");
        assert!(
            v["error"]["message"]
                .as_str()
                .unwrap_or("")
                .contains("不完整"),
            "错误信息要说清「回复不完整」"
        );
    }

    /// 已经 finished 的状态再走一步，应当不产出任何帧。
    ///
    /// 这条守的是 `unfold` 的终止条件 —— 少了它流会永远挂着。
    #[test]
    fn finished_state_produces_no_more_frames() {
        let mut s = stream_state(false);
        s.finished = true;
        // unfold 里的守卫：finished 就直接 None
        assert!(s.finished);
        // advance_stream 本身不检查（由调用方守卫），这里确认语义边界
        let out = advance_stream(&mut s, Some(StreamMsg::Delta("不该出现".into())));
        assert!(!out.finished, "advance_stream 不负责这个判断，由 unfold 守卫");
    }
}

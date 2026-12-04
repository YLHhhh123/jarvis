//! 语音转文字（STT）。
//!
//! 协议形态：`POST {base}/audio/transcriptions`，`multipart/form-data`。
//!
//! 为什么不引 `reqwest::multipart`：
//!
//! 1. 它要开 reqwest 的 `multipart` feature，而这个 feature 又会带进
//!    `mime_guess` / `multer` 两条链 —— 为一个「把几个字段拼成字节」的需求
//!    加三四个 crate，不符合本项目「热路径手写、别乱加依赖」的取向。
//! 2. 手写 multipart 只有三条规则（`--boundary` 分隔、每个 part 的 header 块、
//!    结尾 `--boundary--`），而且**我们完全控制 form 结构**（固定 4 个字段），
//!    不需要通用实现。
//!
//! 关键陷阱（写在这里省得以后踩）：
//!
//! - 请求体是**二进制**，音频里出现 `\r\n--boundary` 才能被误判，boundary
//!   用随机 32 位十六进制基本不可能撞上（概率约 2^-128 量级）。
//! - `Content-Length` 必须由 reqwest 按实际 body 长度算，所以只能用 `Vec<u8>`
//!    作为 body（`.body(Vec<u8>)`），不能用 `Body::wrap_stream` 否则会走 chunked，
//!    部分网关对 chunked 的 multipart 支持很差。
//! - 每个 part 之间用 `\r\n`，最后一行是 `--boundary--\r\n`，少一个 `\r\n`
//!    有些严格实现的解析器会认为请求被截断。

use reqwest::header::{AUTHORIZATION, CONTENT_TYPE};
use tracing::debug;

use crate::audio::types::{
    extract_upstream_message, mime_for_filename, truncate_chars, AudioError, SttConfig,
    MAX_AUDIO_BYTES,
};

/// 返回体形态。上游 `response_format` 有两种常见的：
///
/// - `json`（默认）：`{"text":"..."}`，whisper 官方与绝大多数网关；
/// - `text`：整个 body 就是纯文本，一个引号都没有。
///
/// 我们不主动要 `text`（默认 json 信息更多），但**必须能解析**：
/// newapi 的某些渠道会无视 `response_format` 强行回纯文本。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ResponseShape {
    Json,
    Plain,
}

/// 一个已经拼好的 multipart 请求体。
///
/// 抽成类型而不是就地拼字符串，是为了让测试能直接断言边界、字段名、
/// 文件头 —— 「multipart 格式对不对」这件事只在字节层面可验证。
#[derive(Debug, Clone)]
pub struct MultipartBody {
    /// 实际写进 `Content-Type: multipart/form-data; boundary=...` 的 boundary。
    pub boundary: String,
    /// 完整请求体。
    pub body: Vec<u8>,
}

impl MultipartBody {
    /// `Content-Type` header 的完整值。
    pub fn content_type(&self) -> String {
        format!("multipart/form-data; boundary={}", self.boundary)
    }
}

/// 手写 multipart 构造器。
///
/// 用法固定为「若干文本 part + 一个文件 part」，够用且不给通用性付代价。
#[derive(Debug)]
struct MultipartBuilder {
    boundary: String,
    buf: Vec<u8>,
    /// 是否已经写过至少一个 part（决定写 part 前要不要补 `\r\n`）。
    started: bool,
}

impl MultipartBuilder {
    fn new() -> Self {
        // boundary 只允许 token 字符，十六进制天然合法，且不含 `--` 前缀歧义
        Self {
            boundary: format!("----JarvisAudioBoundary{:016x}", rand_u64()),
            buf: Vec::with_capacity(4096),
            started: false,
        }
    }

    /// 写分隔行。每个 part 之前调用一次。
    fn write_separator(&mut self) {
        if self.started {
            // 上一个 part 的 body 之后要补一个 CRLF 才是分隔行的开头
            self.buf.extend_from_slice(b"\r\n");
        }
        self.buf.extend_from_slice(b"--");
        self.buf.extend_from_slice(self.boundary.as_bytes());
        self.buf.extend_from_slice(b"\r\n");
        self.started = true;
    }

    /// 追加一个纯文本字段。
    fn text_field(mut self, name: &str, value: &str) -> Self {
        self.write_separator();
        let head = format!("Content-Disposition: form-data; name=\"{name}\"\r\n\r\n");
        self.buf.extend_from_slice(head.as_bytes());
        self.buf.extend_from_slice(value.as_bytes());
        self
    }

    /// 追加文件字段。
    ///
    /// 文件名里的引号和反斜杠必须转义/替换：不处理会让上游解析器把
    /// `filename="a"b.wav"` 解析成 `a`，然后按错误格式处理音频。
    /// 这里用「替换成下划线」而非转义 —— 服务端只看扩展名，名字本就可以随意。
    fn file_field(mut self, name: &str, filename: &str, content_type: &str, bytes: &[u8]) -> Self {
        self.write_separator();
        let safe_name: String = filename
            .chars()
            .map(|c| match c {
                '"' | '\\' | '\r' | '\n' => '_',
                other => other,
            })
            .collect();
        let head = format!(
            "Content-Disposition: form-data; name=\"{name}\"; filename=\"{safe_name}\"\r\n\
             Content-Type: {content_type}\r\n\r\n"
        );
        self.buf.extend_from_slice(head.as_bytes());
        self.buf.extend_from_slice(bytes);
        self
    }

    /// 收尾：`--boundary--\r\n`。
    fn finish(mut self) -> MultipartBody {
        if self.started {
            self.buf.extend_from_slice(b"\r\n");
        }
        self.buf.extend_from_slice(b"--");
        self.buf.extend_from_slice(self.boundary.as_bytes());
        self.buf.extend_from_slice(b"--\r\n");
        MultipartBody {
            boundary: self.boundary,
            body: self.buf,
        }
    }
}

/// 一个足够随机的 u64。
///
/// 不用 `rand` crate（又一个依赖），也不需要密码学强度：
/// boundary 只要「不与音频字节撞上」即可。这里混入进程 id、系统时间纳秒、
/// 栈地址（`&local` 的地址）与一个自增计数器，四项合起来足以避免同一进程内
/// 连续两次请求撞 boundary。
fn rand_u64() -> u64 {
    use std::hash::{Hash, Hasher};
    use std::sync::atomic::{AtomicU64, Ordering};
    static COUNTER: AtomicU64 = AtomicU64::new(0);

    let mut h = std::collections::hash_map::DefaultHasher::new();
    std::process::id().hash(&mut h);
    COUNTER.fetch_add(1, Ordering::Relaxed).hash(&mut h);
    if let Ok(d) = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH) {
        d.as_nanos().hash(&mut h);
        d.subsec_nanos().hash(&mut h);
    }
    let local = 0u8;
    (&local as *const u8 as usize).hash(&mut h);
    h.finish()
}

/// 拼转写请求体。
///
/// 字段顺序按 OpenAI 文档：`file` 在前（部分网关解析器见到非 file 字段在前会先
/// 建一个空记录），随后是 `model`，再是可选字段。
fn build_transcription_body(
    cfg: &SttConfig,
    audio: &[u8],
    filename: &str,
    language: Option<&str>,
    prompt: Option<&str>,
) -> MultipartBody {
    let mut b = MultipartBuilder::new()
        .file_field("file", filename, mime_for_filename(filename), audio)
        .text_field("model", &cfg.model);

    if let Some(lang) = language.map(str::trim).filter(|s| !s.is_empty()) {
        b = b.text_field("language", lang);
    }
    if let Some(p) = prompt.map(str::trim).filter(|s| !s.is_empty()) {
        b = b.text_field("prompt", p);
    }
    b.finish()
}

/// 调一次 STT。
///
/// 参数与 [`crate::audio::AudioClient::transcribe`] 对齐，单独暴露是为了让
/// 单元测试能绕过门面直接验证「请求长什么样」。
pub(crate) async fn transcribe(
    http: &reqwest::Client,
    cfg: &SttConfig,
    audio: Vec<u8>,
    filename: &str,
    language: Option<&str>,
    prompt: Option<&str>,
) -> Result<String, AudioError> {
    cfg.check()?;

    // 空音频直接拒：发出去只会拿到一个 400，本地拦下来错误信息更准
    if audio.is_empty() {
        return Err(AudioError::EmptyInput("audio 字节为空"));
    }
    if audio.len() > MAX_AUDIO_BYTES {
        return Err(AudioError::TooLarge {
            size: audio.len(),
            limit: MAX_AUDIO_BYTES,
        });
    }

    // 显式给的 language 优先于配置里的默认值
    let lang: Option<String> = language
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .or_else(|| cfg.default_language.clone());

    let final_name = if filename.trim().is_empty() {
        // 没有文件名时上游无法判断容器，给个中性的
        "audio.wav".to_string()
    } else {
        filename.trim().to_string()
    };

    let form = build_transcription_body(cfg, &audio, &final_name, lang.as_deref(), prompt);
    let endpoint = cfg.endpoint();

    debug!(
        endpoint = %endpoint,
        model = %cfg.model,
        filename = %final_name,
        bytes = audio.len(),
        boundary = %form.boundary,
        "发送 STT 请求"
    );

    let mut req = http
        .post(&endpoint)
        .header(CONTENT_TYPE, form.content_type())
        .body(form.body);
    if !cfg.api_key.trim().is_empty() {
        req = req.header(AUTHORIZATION, format!("Bearer {}", cfg.api_key.trim()));
    }

    let resp = req.send().await.map_err(|e| AudioError::Http(e.to_string()))?;
    let status = resp.status();
    let content_type = resp
        .headers()
        .get(CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_ascii_lowercase();
    let raw = resp
        .bytes()
        .await
        .map_err(|e| AudioError::Http(e.to_string()))?;

    if !status.is_success() {
        return Err(AudioError::Upstream {
            status: status.as_u16(),
            body: extract_upstream_message(&raw),
        });
    }

    let shape = detect_shape(&content_type, &raw);
    let text = parse_transcription(&raw, shape)?;
    let text = text.trim().to_string();

    // 空文本不是成功：上游可能收到了静音、或者渠道把 body 吞了
    if text.is_empty() {
        return Err(AudioError::EmptyResult);
    }
    Ok(text)
}

/// 判返回体形态。
///
/// 优先看 `Content-Type`；header 缺失（newapi 某些渠道会漏）时看首字节：
/// `{` / `[` 且能被 JSON 解析 → json，否则按纯文本。
fn detect_shape(content_type: &str, raw: &[u8]) -> ResponseShape {
    if content_type.contains("application/json") || content_type.contains("+json") {
        return ResponseShape::Json;
    }
    if content_type.starts_with("text/") {
        return ResponseShape::Plain;
    }
    // header 说不出所以然 → 看字节
    let head: Vec<u8> = raw
        .iter()
        .copied()
        .skip_while(|b| b.is_ascii_whitespace())
        .take(1)
        .collect();
    if matches!(head.first(), Some(b'{') | Some(b'[')) {
        if serde_json::from_slice::<serde_json::Value>(raw).is_ok() {
            return ResponseShape::Json;
        }
    }
    ResponseShape::Plain
}

/// 从返回体取文本。
fn parse_transcription(raw: &[u8], shape: ResponseShape) -> Result<String, AudioError> {
    match shape {
        ResponseShape::Json => {
            // `{"text": "..."}` 是标准形态；也见过 `{"data":{"text":...}}` 的包装
            let v: serde_json::Value = serde_json::from_slice(raw).map_err(|e| {
                AudioError::BadResponse(format!(
                    "STT 返回体不是 JSON（{e}）: {}",
                    truncate_chars(&String::from_utf8_lossy(raw), 300)
                ))
            })?;

            if let Some(t) = v.get("text").and_then(|x| x.as_str()) {
                return Ok(t.to_string());
            }
            if let Some(t) = v
                .pointer("/data/text")
                .or_else(|| v.pointer("/result/text"))
                .and_then(|x| x.as_str())
            {
                return Ok(t.to_string());
            }
            // 有些网关把错误体也回 200，这里必须挖出来而不是报「结构不对」
            if let Some(msg) = v
                .pointer("/error/message")
                .and_then(|x| x.as_str())
                .or_else(|| v.get("error").and_then(|x| x.as_str()))
            {
                return Err(AudioError::BadResponse(format!("STT 上游报错: {msg}")));
            }
            Err(AudioError::BadResponse(format!(
                "STT 返回体缺少 text 字段: {}",
                truncate_chars(&String::from_utf8_lossy(raw), 300)
            )))
        }
        ResponseShape::Plain => {
            let text = String::from_utf8_lossy(raw).to_string();
            // 兜底：形态被判成 plain，但内容明显是一坨坏 JSON 错误体 ——
            // 直接当转写结果返回会让调用方把 `{"error":...}` 念给用户听。
            let probe = text.trim();
            if probe.starts_with('{') && probe.contains("\"error\"") {
                return Err(AudioError::BadResponse(format!(
                    "STT 返回了无法解析的错误体: {}",
                    truncate_chars(probe, 300)
                )));
            }
            Ok(text)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg() -> SttConfig {
        SttConfig::new("http://127.0.0.1:1/v1", "sk-test", "whisper-1")
    }

    #[test]
    fn multipart_has_boundary_and_required_fields() {
        let audio = b"RIFF....WAVEfake".to_vec();
        let form = build_transcription_body(&cfg(), &audio, "voice.wav", None, None);
        let text = String::from_utf8_lossy(&form.body).to_string();

        // 分隔行必须是 --boundary
        assert!(
            text.starts_with(&format!("--{}\r\n", form.boundary)),
            "首个分隔行不对: {text}"
        );
        // 收尾
        assert!(
            text.ends_with(&format!("--{}--\r\n", form.boundary)),
            "结尾分隔行不对"
        );
        // 文件 part
        assert!(text.contains("Content-Disposition: form-data; name=\"file\"; filename=\"voice.wav\""));
        assert!(text.contains("Content-Type: audio/wav"));
        // model 字段
        assert!(text.contains("Content-Disposition: form-data; name=\"model\""));
        assert!(text.contains("\r\n\r\nwhisper-1"));
        // 没给的可选字段不该出现
        assert!(!text.contains("name=\"language\""));
        assert!(!text.contains("name=\"prompt\""));
        // Content-Type header 值
        assert_eq!(
            form.content_type(),
            format!("multipart/form-data; boundary={}", form.boundary)
        );
    }

    #[test]
    fn multipart_carries_optional_fields() {
        let form = build_transcription_body(&cfg(), b"x", "a.mp3", Some("zh"), Some("专有名词"));
        let text = String::from_utf8_lossy(&form.body).to_string();
        assert!(text.contains("name=\"language\""));
        assert!(text.contains("zh"));
        assert!(text.contains("name=\"prompt\""));
        assert!(text.contains("专有名词"));
        // 扩展名决定 part 的 Content-Type
        assert!(text.contains("Content-Type: audio/mpeg"));
    }

    #[test]
    fn boundary_differs_between_calls() {
        let a = MultipartBuilder::new().finish();
        let b = MultipartBuilder::new().finish();
        assert_ne!(a.boundary, b.boundary, "两次构造必须用不同 boundary");
    }

    #[test]
    fn boundary_only_has_token_chars() {
        let b = MultipartBuilder::new().finish();
        assert!(b
            .boundary
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-'));
        assert!(b.boundary.len() >= 20);
    }

    #[test]
    fn filename_quotes_are_neutralized() {
        let form = build_transcription_body(&cfg(), b"x", "we\"ird\\name.wav", None, None);
        let text = String::from_utf8_lossy(&form.body).to_string();
        // 原始引号不能出现在 filename 里，否则解析器会截断
        assert!(!text.contains("filename=\"we\"ird"));
        assert!(text.contains("filename=\"we_ird_name.wav\""));
    }

    #[test]
    fn empty_audio_is_rejected_before_sending() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("建 runtime");
        let http = reqwest::Client::new();
        // 用不可达地址也无所谓：校验在建连之前
        let e = rt
            .block_on(transcribe(&http, &cfg(), Vec::new(), "a.wav", None, None))
            .expect_err("空音频必须报错");
        assert!(matches!(e, AudioError::EmptyInput(_)), "{e:?}");
    }

    #[test]
    fn oversized_audio_is_rejected() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("建 runtime");
        let http = reqwest::Client::new();
        let big = vec![0u8; MAX_AUDIO_BYTES + 1];
        let e = rt
            .block_on(transcribe(&http, &cfg(), big, "a.wav", None, None))
            .expect_err("超限必须报错");
        match e {
            AudioError::TooLarge { size, limit } => {
                assert_eq!(size, MAX_AUDIO_BYTES + 1);
                assert_eq!(limit, MAX_AUDIO_BYTES);
            }
            other => panic!("类型不对: {other:?}"),
        }
    }

    #[test]
    fn unconfigured_is_reported() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("建 runtime");
        let http = reqwest::Client::new();
        let bad = SttConfig::new("", "", "");
        let e = rt
            .block_on(transcribe(&http, &bad, b"x".to_vec(), "a.wav", None, None))
            .expect_err("没配必须报错");
        assert!(matches!(e, AudioError::NotConfigured(_)), "{e:?}");
    }

    #[test]
    fn parses_json_shape() {
        let t = parse_transcription(r#"{"text":"你好世界"}"#.as_bytes(), ResponseShape::Json)
            .unwrap();
        assert_eq!(t, "你好世界");
    }

    #[test]
    fn parses_plain_shape() {
        let t = parse_transcription("纯文本结果".as_bytes(), ResponseShape::Plain).unwrap();
        assert_eq!(t, "纯文本结果");
    }

    #[test]
    fn json_without_text_is_bad_response() {
        let e = parse_transcription(br#"{"foo":1}"#, ResponseShape::Json).unwrap_err();
        assert!(matches!(e, AudioError::BadResponse(_)), "{e:?}");
    }

    #[test]
    fn json_error_body_is_surfaced() {
        let e = parse_transcription(
            br#"{"error":{"message":"model_not_found"}}"#,
            ResponseShape::Json,
        )
        .unwrap_err();
        match e {
            AudioError::BadResponse(m) => assert!(m.contains("model_not_found"), "{m}"),
            other => panic!("类型不对: {other:?}"),
        }
    }

    #[test]
    fn json_shape_broken_body_is_bad_response() {
        let e = parse_transcription(b"{not json", ResponseShape::Json).unwrap_err();
        assert!(matches!(e, AudioError::BadResponse(_)), "{e:?}");
    }

    #[test]
    fn detect_shape_uses_header_then_bytes() {
        assert_eq!(
            detect_shape("application/json; charset=utf-8", b"x"),
            ResponseShape::Json
        );
        assert_eq!(detect_shape("text/plain", br#"{"text":"a"}"#), ResponseShape::Plain);
        // header 缺失 + 合法 JSON → json
        assert_eq!(detect_shape("", br#"{"text":"a"}"#), ResponseShape::Json);
        // header 缺失 + 非 JSON → plain
        assert_eq!(detect_shape("", b"hello"), ResponseShape::Plain);
        // 注意：以 { 开头但解析不了 → 也按 plain（避免把坏 JSON 当错误体）
        assert_eq!(detect_shape("", b"{oops"), ResponseShape::Plain);
    }
}

//! 文字转语音（TTS）。
//!
//! 协议形态：`POST {base}/audio/speech`，JSON 入参、**二进制出参**。
//!
//! 这里最容易踩的坑只有一个，但踩中必炸：**响应体不是 JSON**。
//!
//! 一个「统一处理返回体」的封装很容易在这里写出
//! `resp.json::<Value>()`，然后拿到 `error decoding response body`，
//! 让人以为是上游坏了。实际是 WAV 的 `RIFF` 头没法当 JSON 解。
//! 所以本模块的返回路径完全不碰 `serde_json` 反序列化 ——
//! 只有**出错**的时候（4xx/5xx）才尝试把 body 当 JSON 解释一句原因。
//!
//! MIME 的判定顺序：
//! 1. 上游 `Content-Type`（最准，渠道自己知道它给的是什么）；
//! 2. 字节魔数（newapi 有渠道会把 Content-Type 吞掉或写成
//!    `application/octet-stream`）；
//! 3. 兜底 `audio/wav` —— 与 OpenAI 社区约定一致（`response_format` 缺省为
//!    wav 的部署是绝大多数）。

use reqwest::header::{ACCEPT, AUTHORIZATION, CONTENT_TYPE};
use serde::Serialize;
use tracing::debug;

use crate::audio::types::{
    extract_upstream_message, sniff_audio_mime, truncate_chars, AudioError, AudioOutput, TtsConfig,
    MAX_AUDIO_OUTPUT_BYTES,
};

/// `/audio/speech` 的请求体。
///
/// 只带三个字段：OpenAI 允许 `response_format` / `speed` 等，
/// 但各家网关对它们的支持极不一致（newapi 的 sambert 渠道直接忽略甚至报错），
/// 少发就是最大的兼容性。需要时再按渠道加。
#[derive(Debug, Clone, Serialize)]
pub struct SpeechRequest<'a> {
    /// 模型名。
    pub model: &'a str,
    /// 待合成文本。
    pub input: &'a str,
    /// 音色。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub voice: Option<&'a str>,
}

/// 调一次 TTS。
pub(crate) async fn speak(
    http: &reqwest::Client,
    cfg: &TtsConfig,
    text: &str,
    voice: Option<&str>,
) -> Result<AudioOutput, AudioError> {
    cfg.check()?;

    let input = text.trim();
    if input.is_empty() {
        // 空 input 上游会返回 400 甚至合成一段静音，两种都比本地报错难查
        return Err(AudioError::EmptyInput("tts input 为空"));
    }

    // 空 input 之后立刻查长度：超长文本（整本书）会让上游超时而不是报错，
    // 这里不设上限（那是调用方的事），只把体积上限用在**响应**上。
    let chosen_voice: Option<String> = voice
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .or_else(|| {
            let v = cfg.default_voice.trim();
            if v.is_empty() {
                None
            } else {
                Some(v.to_string())
            }
        });

    let payload = SpeechRequest {
        model: &cfg.model,
        input,
        voice: chosen_voice.as_deref(),
    };
    let endpoint = cfg.endpoint();

    debug!(
        endpoint = %endpoint,
        model = %cfg.model,
        voice = ?chosen_voice,
        chars = input.chars().count(),
        "发送 TTS 请求"
    );

    let mut req = http
        .post(&endpoint)
        // 明确要音频：有的网关按 Accept 决定给 JSON 还是给二进制
        .header(ACCEPT, "audio/*")
        .header(CONTENT_TYPE, "application/json")
        .json(&payload);
    if !cfg.api_key.trim().is_empty() {
        req = req.header(AUTHORIZATION, format!("Bearer {}", cfg.api_key.trim()));
    }

    let resp = req.send().await.map_err(|e| AudioError::Http(e.to_string()))?;
    let status = resp.status();
    let header_ct = resp
        .headers()
        .get(CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .trim()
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

    if raw.is_empty() {
        return Err(AudioError::BadResponse(
            "TTS 返回了空 body（上游可能没合成出音频）".to_string(),
        ));
    }
    if raw.len() > MAX_AUDIO_OUTPUT_BYTES {
        return Err(AudioError::TooLarge {
            size: raw.len(),
            limit: MAX_AUDIO_OUTPUT_BYTES,
        });
    }

    // 有的网关 200 但回的是 JSON 错误体（例如额度不足），先拦住
    if is_json_content_type(&header_ct) {
        let msg = extract_upstream_message(&raw);
        return Err(AudioError::BadResponse(format!(
            "TTS 期望音频却收到 JSON: {}",
            truncate_chars(&msg, 300)
        )));
    }

    let content_type = resolve_mime(&header_ct, &raw);

    // 长度兜底：一条 20 字节的「音频」不可能是正常合成结果
    if raw.len() < MIN_AUDIO_BYTES {
        return Err(AudioError::BadResponse(format!(
            "TTS 返回的 body 只有 {} 字节，不像音频",
            raw.len()
        )));
    }

    Ok(AudioOutput {
        bytes: raw.to_vec(),
        content_type,
    })
}

/// 一条「音频」的最小可信长度。
///
/// 44 字节 = 空 WAV 的头。短于这个长度的响应必然是错误体或占位符。
const MIN_AUDIO_BYTES: usize = 44;

fn is_json_content_type(ct: &str) -> bool {
    ct.contains("application/json") || ct.contains("+json")
}

/// 定 MIME：上游 header 可信就用它，否则看魔数，最后按 WAV 兜底。
fn resolve_mime(header_ct: &str, bytes: &[u8]) -> String {
    // 1. header 给出了明确的 audio/* —— 最可信
    if header_ct.starts_with("audio/") {
        return header_ct.to_string();
    }
    // 2. 魔数
    if let Some(m) = sniff_audio_mime(bytes) {
        return m.to_string();
    }
    // 3. header 有值但不是 audio/*（例如 application/octet-stream）：仍按魔数失败，
    //    此时保留 header 比瞎猜更有信息量，但 WAV 兜底更可能对 —— 取兜底。
    let _ = header_ct;
    "audio/wav".to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg() -> TtsConfig {
        TtsConfig::new("http://127.0.0.1:1/v1", "sk-test", "sambert-zhide-v1", "zhide")
    }

    fn wav_stub() -> Vec<u8> {
        let mut v = b"RIFF".to_vec();
        v.extend_from_slice(&[0x24, 0, 0, 0]);
        v.extend_from_slice(b"WAVEfmt ");
        v.extend_from_slice(&[16, 0, 0, 0, 1, 0, 1, 0]);
        v.extend(std::iter::repeat(0u8).take(40));
        v
    }

    #[test]
    fn mime_prefers_audio_header() {
        assert_eq!(resolve_mime("audio/mpeg", b"RIFF"), "audio/mpeg");
        assert_eq!(resolve_mime("audio/wav; charset=binary", b"xx"), "audio/wav; charset=binary");
    }

    #[test]
    fn mime_falls_back_to_magic() {
        // header 是 octet-stream，魔数说是 WAV
        assert_eq!(resolve_mime("application/octet-stream", &wav_stub()), "audio/wav");
        // header 为空，魔数说是 MP3
        assert_eq!(resolve_mime("", b"ID3\x04\x00\x00"), "audio/mpeg");
    }

    #[test]
    fn mime_defaults_to_wav() {
        assert_eq!(resolve_mime("", b"garbage-not-audio-but-long-enough-..............."), "audio/wav");
    }

    #[test]
    fn empty_input_is_rejected() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("建 runtime");
        let http = reqwest::Client::new();
        let e = rt
            .block_on(speak(&http, &cfg(), "   \n\t ", None))
            .expect_err("空 input 必须报错");
        assert!(matches!(e, AudioError::EmptyInput(_)), "{e:?}");
    }

    #[test]
    fn unconfigured_is_reported() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("建 runtime");
        let http = reqwest::Client::new();
        let bad = TtsConfig::new("", "k", "", "");
        let e = rt
            .block_on(speak(&http, &bad, "你好", None))
            .expect_err("没配必须报错");
        assert!(matches!(e, AudioError::NotConfigured(_)), "{e:?}");
    }

    #[test]
    fn request_body_shape() {
        let req = SpeechRequest {
            model: "sambert-zhide-v1",
            input: "你好",
            voice: Some("zhide"),
        };
        let s = serde_json::to_string(&req).expect("序列化");
        assert!(s.contains("\"model\":\"sambert-zhide-v1\""));
        assert!(s.contains("\"input\":\"你好\""));
        assert!(s.contains("\"voice\":\"zhide\""));

        // voice 缺省时不该出现该字段（有的网关见到 null 会报类型错）
        let req = SpeechRequest {
            model: "m",
            input: "x",
            voice: None,
        };
        let s = serde_json::to_string(&req).expect("序列化");
        assert!(!s.contains("voice"), "{s}");
    }

    #[test]
    fn json_200_but_error_body_is_bad_response() {
        // 模拟「上游 200 但回 JSON」的分支逻辑
        let ct = "application/json; charset=utf-8";
        assert!(is_json_content_type(ct));
        let msg = extract_upstream_message(br#"{"error":{"message":"quota exceeded"}}"#);
        assert!(msg.contains("quota exceeded"));
    }
}

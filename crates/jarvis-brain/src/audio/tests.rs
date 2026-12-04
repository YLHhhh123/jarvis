//! 语音层测试用例（10 条，对应交付清单）。
//!
//! 全部跑真实的 `reqwest` → 本地桩服务，不使用任何 mock 框架。

use super::tests_http::{MockServer, Reply};
use super::*;

// ---------------------------------------------------------------------------
// 公共素材
// ---------------------------------------------------------------------------

/// 一段合法的 44 字节 WAV 头（够 `MIN_AUDIO_BYTES` 的判定）。
fn wav_bytes() -> Vec<u8> {
    let mut v = b"RIFF".to_vec();
    v.extend_from_slice(&[0x24, 0, 0, 0]); // chunk size（随便）
    v.extend_from_slice(b"WAVEfmt ");
    v.extend_from_slice(&[16, 0, 0, 0]); // fmt chunk size
    v.extend_from_slice(&[1, 0]); // PCM
    v.extend_from_slice(&[1, 0]); // mono
    v.extend_from_slice(&16000u32.to_le_bytes());
    v.extend_from_slice(&32000u32.to_le_bytes()); // byte rate
    v.extend_from_slice(&[2, 0]); // block align
    v.extend_from_slice(&[16, 0]); // bits
    v.extend_from_slice(b"data");
    v.extend_from_slice(&[0, 0, 0, 0]);
    assert!(v.len() >= 44, "WAV 头至少 44 字节，实际 {}", v.len());
    v
}

fn stt_cfg(base: &str, model: &str) -> SttConfig {
    SttConfig::new(format!("{base}/v1"), "sk-test", model)
}

fn tts_cfg(base: &str) -> TtsConfig {
    TtsConfig::new(format!("{base}/v1"), "sk-test", "sambert-zhide-v1", "zhide")
}

// ---------------------------------------------------------------------------
// 1. STT 成功 → 返回文本
// ---------------------------------------------------------------------------

#[tokio::test]
async fn stt_success_returns_text() {
    let srv = MockServer::start(Reply::json(r#"{"text":"你好，世界"}"#)).await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);

    let got = c
        .transcribe(wav_bytes(), "speech.wav", Some("zh"), None)
        .await
        .expect("应成功");
    assert_eq!(got, "你好，世界");

    // 确认打的是转写端点、带了 Bearer
    let req = srv.request(0);
    assert_eq!(req.path(), "/v1/audio/transcriptions");
    assert_eq!(req.header("authorization").as_deref(), Some("Bearer sk-test"));
    assert_eq!(srv.count(), 1);
}

#[tokio::test]
async fn stt_trims_surrounding_whitespace() {
    let srv = MockServer::start(Reply::json(r#"{"text":"  有空格  \n"}"#)).await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);
    assert_eq!(
        c.transcribe(wav_bytes(), "a.wav", None, None).await.unwrap(),
        "有空格"
    );
}

// ---------------------------------------------------------------------------
// 2. STT 返回纯文本（response_format=text）→ 也能解析
// ---------------------------------------------------------------------------

#[tokio::test]
async fn stt_plain_text_response_is_parsed() {
    // 上游无视 response_format，直接回纯文本
    let srv = MockServer::start(Reply::text("这是一段纯文本转写结果")).await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);

    let got = c
        .transcribe(wav_bytes(), "a.wav", None, None)
        .await
        .expect("纯文本形态也应成功");
    assert_eq!(got, "这是一段纯文本转写结果");
}

#[tokio::test]
async fn stt_plain_text_without_content_type_is_parsed() {
    // 最恶劣的情况：header 里连 Content-Type 都没有，body 是裸文本
    let srv = MockServer::start(Reply {
        status: 200,
        content_type: String::new(),
        body: "没有 header 的文本结果".as_bytes().to_vec(),
    })
    .await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);
    assert_eq!(
        c.transcribe(wav_bytes(), "a.wav", None, None)
            .await
            .unwrap(),
        "没有 header 的文本结果"
    );
}

// ---------------------------------------------------------------------------
// 3. STT 空 text → EmptyResult
// ---------------------------------------------------------------------------

#[tokio::test]
async fn stt_empty_text_is_empty_result_not_success() {
    let srv = MockServer::start(Reply::json(r#"{"text":""}"#)).await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);

    let e = c
        .transcribe(wav_bytes(), "a.wav", None, None)
        .await
        .expect_err("空文本不能当成功");
    assert!(matches!(e, AudioError::EmptyResult), "{e:?}");
}

#[tokio::test]
async fn stt_whitespace_only_text_is_empty_result() {
    // 上游返回 "   " 也是空 —— 用户听到静音时日志要说得清
    let srv = MockServer::start(Reply::json(r#"{"text":"   \n\t  "}"#)).await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);
    let e = c.transcribe(wav_bytes(), "a.wav", None, None).await.unwrap_err();
    assert!(matches!(e, AudioError::EmptyResult), "{e:?}");
}

// ---------------------------------------------------------------------------
// 4. STT 401 → Upstream{401}
// ---------------------------------------------------------------------------

#[tokio::test]
async fn stt_401_maps_to_upstream_error() {
    let srv = MockServer::start(Reply::status_json(
        401,
        r#"{"error":{"message":"Incorrect API key provided.","type":"invalid_request_error"}}"#,
    ))
    .await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);

    let e = c.transcribe(wav_bytes(), "a.wav", None, None).await.unwrap_err();
    match &e {
        AudioError::Upstream { status, body } => {
            assert_eq!(*status, 401);
            assert!(body.contains("Incorrect API key"), "{body}");
        }
        other => panic!("类型不对: {other:?}"),
    }
    // 401 不该被判定为可重试
    assert!(!e.is_retryable());

    // 转换到 BrainError 时保留状态码（上层能据此决定「换 key」）
    let be: crate::error::BrainError = e.into();
    assert!(matches!(be, crate::error::BrainError::ApiStatus { status: 401, .. }));
}

#[tokio::test]
async fn stt_503_is_retryable_upstream_error() {
    // 实测见过：模型没有可用渠道 → 503 model_not_found
    let srv = MockServer::start(Reply::status_json(
        503,
        r#"{"error":{"code":"model_not_found","message":"No available channel for model whisper-1"}}"#,
    ))
    .await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);

    let e = c.transcribe(wav_bytes(), "a.wav", None, None).await.unwrap_err();
    match &e {
        AudioError::Upstream { status, body } => {
            assert_eq!(*status, 503);
            assert!(body.contains("No available channel"), "{body}");
        }
        other => panic!("类型不对: {other:?}"),
    }
    assert!(e.is_retryable(), "503 应可重试");
}

// ---------------------------------------------------------------------------
// 5. STT 超大文件 → TooLarge
// ---------------------------------------------------------------------------

#[tokio::test]
async fn stt_oversized_audio_is_rejected_locally() {
    let srv = MockServer::start(Reply::json(r#"{"text":"不该到这里"}"#)).await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);

    let big = vec![0u8; MAX_AUDIO_BYTES + 1];
    let e = c
        .transcribe(big, "big.wav", None, None)
        .await
        .expect_err("超限必须本地拒");
    match e {
        AudioError::TooLarge { size, limit } => {
            assert_eq!(size, MAX_AUDIO_BYTES + 1);
            assert_eq!(limit, MAX_AUDIO_BYTES);
        }
        other => panic!("类型不对: {other:?}"),
    }
    assert_eq!(srv.count(), 0, "超限请求不该发出去");
}

// ---------------------------------------------------------------------------
// 6. TTS 成功 → 返回字节 + content_type
// ---------------------------------------------------------------------------

#[tokio::test]
async fn tts_success_returns_bytes_and_mime() {
    let wav = wav_bytes();
    let srv = MockServer::start(Reply::audio("audio/wav", wav.clone())).await;
    let c = AudioClient::new(None, Some(tts_cfg(&srv.base)));

    let out = c.speak("你好，我是 jarvis", None).await.expect("应成功");
    assert_eq!(out.content_type, "audio/wav");
    assert_eq!(out.bytes, wav);
    assert_eq!(out.len(), wav.len());
    assert!(!out.is_empty());

    // 请求侧：JSON 入参，字段齐全
    let req = srv.request(0);
    assert_eq!(req.path(), "/v1/audio/speech");
    let ct = req.header("content-type").unwrap_or_default();
    assert!(ct.starts_with("application/json"), "实际 Content-Type: {ct}");
    assert_eq!(req.header("authorization").as_deref(), Some("Bearer sk-test"));

    let body: serde_json::Value = serde_json::from_slice(&req.body).expect("TTS body 应是 JSON");
    assert_eq!(body["model"], "sambert-zhide-v1");
    assert_eq!(body["input"], "你好，我是 jarvis");
    assert_eq!(body["voice"], "zhide", "没给 voice 时应取配置默认值");
}

#[tokio::test]
async fn tts_explicit_voice_overrides_config() {
    let srv = MockServer::start(Reply::audio("audio/mpeg", {
        let mut v = b"ID3\x04\x00\x00\x00\x00\x00\x00".to_vec();
        v.extend(std::iter::repeat(0u8).take(64));
        v
    }))
    .await;
    let c = AudioClient::new(None, Some(tts_cfg(&srv.base)));

    let out = c.speak("测试", Some("zhiyan")).await.expect("应成功");
    assert_eq!(out.content_type, "audio/mpeg");
    let body: serde_json::Value = serde_json::from_slice(&srv.request(0).body).unwrap();
    assert_eq!(body["voice"], "zhiyan");
}

// ---------------------------------------------------------------------------
// 7. TTS 没给 content_type → 按魔数识别 WAV
// ---------------------------------------------------------------------------

#[tokio::test]
async fn tts_missing_content_type_falls_back_to_magic() {
    let wav = wav_bytes();
    let srv = MockServer::start(Reply {
        status: 200,
        content_type: String::new(),
        body: wav.clone(),
    })
    .await;
    let c = AudioClient::new(None, Some(tts_cfg(&srv.base)));

    let out = c.speak("你好", None).await.expect("应成功");
    assert_eq!(out.content_type, "audio/wav", "RIFF/WAVE 魔数应识别成 wav");
    assert_eq!(out.bytes, wav);
}

#[tokio::test]
async fn tts_octet_stream_header_falls_back_to_magic() {
    // newapi 某些渠道会把音频写成 application/octet-stream
    let wav = wav_bytes();
    let srv = MockServer::start(Reply::audio("application/octet-stream", wav.clone())).await;
    let c = AudioClient::new(None, Some(tts_cfg(&srv.base)));
    let out = c.speak("你好", None).await.expect("应成功");
    assert_eq!(out.content_type, "audio/wav");
}

#[tokio::test]
async fn tts_garbage_without_magic_defaults_to_wav() {
    // 魔数也认不出时按约定兜底 wav（不 panic、不报错）
    let body = b"totally unknown container format but long enough to pass length check"
        .to_vec();
    let srv = MockServer::start(Reply {
        status: 200,
        content_type: String::new(),
        body,
    })
    .await;
    let c = AudioClient::new(None, Some(tts_cfg(&srv.base)));
    let out = c.speak("你好", None).await.expect("应成功");
    assert_eq!(out.content_type, "audio/wav");
}

#[tokio::test]
async fn tts_json_200_body_is_reported_as_bad_response() {
    // 200 但其实是额度不足的错误体 —— 不能把这段 JSON 当音频返回给用户
    let srv = MockServer::start(Reply::json(
        r#"{"error":{"message":"quota exceeded for this token"}}"#,
    ))
    .await;
    let c = AudioClient::new(None, Some(tts_cfg(&srv.base)));
    let e = c.speak("你好", None).await.expect_err("JSON 不能当音频");
    match e {
        AudioError::BadResponse(m) => assert!(m.contains("JSON"), "{m}"),
        other => panic!("类型不对: {other:?}"),
    }
}

#[tokio::test]
async fn tts_500_maps_to_upstream_error() {
    let srv = MockServer::start(Reply::status_json(
        500,
        r#"{"error":{"message":"upstream error: do request failed","type":"new_api_error","code":"do_request_failed"}}"#,
    ))
    .await;
    let c = AudioClient::new(None, Some(tts_cfg(&srv.base)));
    let e = c.speak("你好", None).await.unwrap_err();
    match &e {
        AudioError::Upstream { status, body } => {
            assert_eq!(*status, 500);
            assert!(body.contains("do request failed"), "{body}");
        }
        other => panic!("类型不对: {other:?}"),
    }
}

// ---------------------------------------------------------------------------
// 8. TTS input 空 → 拒绝
// ---------------------------------------------------------------------------

#[tokio::test]
async fn tts_empty_input_is_rejected() {
    let srv = MockServer::start(Reply::audio("audio/wav", wav_bytes())).await;
    let c = AudioClient::new(None, Some(tts_cfg(&srv.base)));

    for bad in ["", "   ", "\n\t\r\n"] {
        let e = c.speak(bad, None).await.expect_err("空 input 必须拒");
        assert!(matches!(e, AudioError::EmptyInput(_)), "input={bad:?} → {e:?}");
    }
    assert_eq!(srv.count(), 0, "空 input 不该发出请求");
}

// ---------------------------------------------------------------------------
// 9. 没配 STT → NotConfigured
// ---------------------------------------------------------------------------

#[tokio::test]
async fn unconfigured_stt_and_tts() {
    let c = AudioClient::new(None, None);
    assert!(!c.has_stt());
    assert!(!c.has_tts());

    let e = c.transcribe(wav_bytes(), "a.wav", None, None).await.unwrap_err();
    assert!(matches!(e, AudioError::NotConfigured(_)), "{e:?}");

    let e = c.speak("你好", None).await.unwrap_err();
    assert!(matches!(e, AudioError::NotConfigured(_)), "{e:?}");
}

#[tokio::test]
async fn half_configured_stt_is_not_configured() {
    // model 空 → has_stt()=false，调用时也不该发请求
    let c = AudioClient::new(Some(SttConfig::new("http://127.0.0.1:1/v1", "k", "")), None);
    assert!(!c.has_stt());
    let e = c.transcribe(wav_bytes(), "a.wav", None, None).await.unwrap_err();
    assert!(matches!(e, AudioError::NotConfigured(_)), "{e:?}");
}

// ---------------------------------------------------------------------------
// 10. multipart 格式正确
// ---------------------------------------------------------------------------

#[tokio::test]
async fn multipart_body_is_well_formed() {
    let srv = MockServer::start(Reply::json(r#"{"text":"ok"}"#)).await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);
    let audio = wav_bytes();

    c.transcribe(audio.clone(), "clip.wav", Some("zh"), Some("jarvis 项目"))
        .await
        .expect("应成功");

    let req = srv.request(0);
    let ct = req.header("content-type").expect("必须有 Content-Type");
    // 1) Content-Type 带 boundary
    let boundary = ct
        .strip_prefix("multipart/form-data; boundary=")
        .unwrap_or_else(|| panic!("Content-Type 形态不对: {ct}"));
    assert!(!boundary.is_empty());

    // 2) Content-Length 必须等于真实 body 长度（不匹配会被网关截断）
    let cl: usize = req
        .header("content-length")
        .expect("必须有 Content-Length")
        .parse()
        .expect("Content-Length 应是数字");
    assert_eq!(cl, req.body.len(), "Content-Length 与实际 body 不一致");

    let body = req.body_lossy();

    // 3) 首个分隔行
    assert!(
        body.starts_with(&format!("--{boundary}\r\n")),
        "body 开头不是 --boundary"
    );
    // 4) 结尾分隔行
    assert!(
        body.ends_with(&format!("--{boundary}--\r\n")),
        "body 结尾不是 --boundary--"
    );
    // 5) file part：字段名、文件名、part 的 Content-Type
    assert!(body.contains(&format!(
        "--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"clip.wav\"\r\nContent-Type: audio/wav"
    )));
    // 6) model 字段
    assert!(body.contains(&format!(
        "--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\nwhisper-1"
    )));
    // 7) 可选字段
    assert!(body.contains("name=\"language\"\r\n\r\nzh"));
    assert!(body.contains("name=\"prompt\"\r\n\r\njarvis 项目"));

    // 8) 音频字节必须原样出现在 body 里（没被转义/截断）
    let pos = find_subslice(&req.body, &audio).expect("音频原始字节必须完整出现在 body 中");
    assert!(pos > 0, "音频应在 header 之后");

    // 9) part 数量 = 4（file + model + language + prompt），分隔行各一次 + 结尾一次
    let sep_count = body.matches(&format!("--{boundary}")).count();
    assert_eq!(sep_count, 5, "4 个 part + 1 个结尾分隔行，实际 {sep_count}");
}

#[tokio::test]
async fn multipart_omits_optional_fields_when_absent() {
    let srv = MockServer::start(Reply::json(r#"{"text":"ok"}"#)).await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);
    c.transcribe(wav_bytes(), "a.wav", None, None).await.unwrap();

    let body = srv.request(0).body_lossy();
    assert!(!body.contains("name=\"language\""), "没给 language 不该出现该字段");
    assert!(!body.contains("name=\"prompt\""));
    assert!(body.contains("name=\"model\""));
    assert!(body.contains("name=\"file\""));
}

#[tokio::test]
async fn stt_uses_config_default_language_when_not_given() {
    let srv = MockServer::start(Reply::json(r#"{"text":"ok"}"#)).await;
    let mut cfg = stt_cfg(&srv.base, "whisper-1");
    cfg.default_language = Some("ja".to_string());
    let c = AudioClient::new(Some(cfg), None);

    c.transcribe(wav_bytes(), "a.wav", None, None).await.unwrap();
    let body = srv.request(0).body_lossy();
    assert!(body.contains("name=\"language\"\r\n\r\nja"), "{body}");
}

#[tokio::test]
async fn stt_explicit_language_beats_config_default() {
    let srv = MockServer::start(Reply::json(r#"{"text":"ok"}"#)).await;
    let mut cfg = stt_cfg(&srv.base, "whisper-1");
    cfg.default_language = Some("ja".to_string());
    let c = AudioClient::new(Some(cfg), None);

    c.transcribe(wav_bytes(), "a.wav", Some("zh"), None).await.unwrap();
    let body = srv.request(0).body_lossy();
    assert!(body.contains("name=\"language\"\r\n\r\nzh"));
    assert!(!body.contains("\r\nja"), "配置默认值不该覆盖显式参数");
}

#[tokio::test]
async fn stt_extension_drives_part_content_type() {
    let srv = MockServer::start(Reply::json(r#"{"text":"ok"}"#)).await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);

    c.transcribe(b"ID3fake-mp3-bytes".to_vec(), "voice.mp3", None, None)
        .await
        .unwrap();
    let body = srv.request(0).body_lossy();
    assert!(body.contains("filename=\"voice.mp3\""));
    assert!(body.contains("Content-Type: audio/mpeg"));
}

#[tokio::test]
async fn stt_empty_filename_falls_back() {
    let srv = MockServer::start(Reply::json(r#"{"text":"ok"}"#)).await;
    let c = AudioClient::new(Some(stt_cfg(&srv.base, "whisper-1")), None);
    c.transcribe(wav_bytes(), "   ", None, None).await.unwrap();
    let body = srv.request(0).body_lossy();
    assert!(body.contains("filename=\"audio.wav\""), "{body}");
}

fn find_subslice(hay: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || hay.len() < needle.len() {
        return None;
    }
    hay.windows(needle.len()).position(|w| w == needle)
}

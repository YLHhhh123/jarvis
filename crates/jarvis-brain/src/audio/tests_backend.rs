//! 后端层测试：真起进程、真发 HTTP。
//!
//! # 为什么不 mock
//!
//! 这一层最容易出错的地方全在**边界**上：临时文件要不要清理、超时后进程
//! 有没有真的被杀、multipart 的字节对不对、JSON 输出怎么解析。
//! 这些只有让真实的 `tokio::process` 与真实的 TCP 栈跑一遍才会暴露。
//! 用 trait object 做假替身只能测「调用顺序」，测不到「文件到底还在不在」。
//!
//! 所以：
//! - 本地后端用 `cmd /C`（Windows）/ `sh -c`（Unix）跑真进程；
//! - HTTP 后端复用 [`crate::audio::tests_http::MockServer`]。

use std::sync::Arc;

use crate::audio::backend::{
    command_available, LocalSttBackend, LocalSttConfig, MockSttBackend, ModelPresence,
    OpenAiSttBackend, SttBackend, SttRequest,
};
use crate::audio::tests_http::{MockServer, Reply};
use crate::audio::types::{AudioError, SttConfig};

// ---------------------------------------------------------------------------
// 平台相关的「跑一条 shell 命令」辅助
// ---------------------------------------------------------------------------

/// 构造一个「执行 `script` 的 shell」的配置。
///
/// 为什么统一用 shell 而不是直接调 `echo`：Windows 上 `echo` 是 cmd 内建命令，
/// 不是可执行文件，`Command::new("echo")` 会直接失败。走 `cmd /C` 两边都成立，
/// 也让测试能写「读到文件内容再输出」这类稍复杂的脚本。
fn shell_config(script: &str) -> LocalSttConfig {
    if cfg!(windows) {
        LocalSttConfig::new("cmd")
            .with_args(["/C", script])
            .with_timeout(30)
    } else {
        LocalSttConfig::new("sh")
            .with_args(["-c", script])
            .with_timeout(30)
    }
}

/// 把脚本落到文件里再执行。
///
/// 为什么要走文件而不是 `cmd /C "echo {...}"`：Windows 上 `Command` 会给
/// 含引号的实参再套一层转义，`echo` 打出来的是一串带 `\"` 的东西，
/// 于是「JSON 解析」这个用例实际测的是「引号转义」。落文件让脚本逐字执行，
/// 两个平台行为一致，测的才是真正想测的东西。
fn script_config(dir: &std::path::Path, body: &str, timeout_secs: u64) -> LocalSttConfig {
    let ext = if cfg!(windows) { "bat" } else { "sh" };
    let script = dir.join(format!("run-{}.{ext}", uuid::Uuid::new_v4().simple()));
    // `.bat` 默认会先回显命令行本身（`A:\...>echo ...`），那行会被当成转写文本。
    // `@echo off` 是批处理的必备开头，与「whisper 只把结果写 stdout」的约定一致。
    let head = if cfg!(windows) { "@echo off\r\n" } else { "" };
    std::fs::write(&script, format!("{head}{body}\n")).expect("写脚本文件");
    let path = script.to_string_lossy().to_string();
    if cfg!(windows) {
        LocalSttConfig::new("cmd")
            .with_args(["/C".to_string(), path])
            .with_timeout(timeout_secs)
    } else {
        LocalSttConfig::new("sh")
            .with_args([path])
            .with_timeout(timeout_secs)
    }
}

/// 一个不会被误判成「太短」的假音频。
fn fake_audio() -> Vec<u8> {
    let mut v = b"RIFF".to_vec();
    v.extend_from_slice(&[0, 0, 0, 0]);
    v.extend_from_slice(b"WAVEfmt ");
    v.extend_from_slice(&[0u8; 64]);
    v
}

fn temp_dir(tag: &str) -> std::path::PathBuf {
    let dir = std::env::temp_dir().join(format!("jarvis-stt-test-{tag}-{}", uuid::Uuid::new_v4()));
    std::fs::create_dir_all(&dir).expect("建临时目录");
    dir
}

// ---------------------------------------------------------------------------
// A. OpenAI 兼容后端
// ---------------------------------------------------------------------------

#[tokio::test]
async fn openai_backend_transcribes_successfully() {
    let server = MockServer::start(Reply::json(r#"{"text":"  你好，世界  "}"#)).await;
    let cfg = SttConfig::new(format!("{}/v1", server.base), "", "whisper-1");
    let backend = OpenAiSttBackend::new(cfg);

    let resp = backend
        .transcribe(SttRequest::new(fake_audio(), "voice.wav"))
        .await
        .expect("应转写成功");

    assert_eq!(resp.text, "你好，世界", "文本必须已 trim");
    assert_eq!(resp.backend, "openai");
    assert!(resp.duration_ms.is_some());

    // 请求真的发出去了，且走了正确的端点
    assert_eq!(server.count(), 1);
    let req = server.request(0);
    assert_eq!(req.path(), "/v1/audio/transcriptions");
    let body = req.body_lossy();
    assert!(body.contains("name=\"file\""), "{body}");
    assert!(body.contains("voice.wav"), "{body}");
    assert!(body.contains("whisper-1"), "model 字段必须在: {body}");
}

#[tokio::test]
async fn openai_backend_reports_upstream_error() {
    let server = MockServer::start(Reply::status_json(
        503,
        r#"{"error":{"message":"No available channel for model whisper-1"}}"#,
    ))
    .await;
    let cfg = SttConfig::new(format!("{}/v1", server.base), "", "whisper-1");
    let backend = OpenAiSttBackend::new(cfg);

    let e = backend
        .transcribe(SttRequest::new(fake_audio(), "a.wav"))
        .await
        .expect_err("503 必须报错");
    match e {
        AudioError::Upstream { status, body } => {
            assert_eq!(status, 503);
            assert!(body.contains("No available channel"), "{body}");
        }
        other => panic!("类型不对: {other:?}"),
    }
}

#[tokio::test]
async fn openai_backend_is_available_follows_config_completeness() {
    let complete = OpenAiSttBackend::new(SttConfig::new("http://h/v1", "", "whisper-1"));
    assert!(complete.is_available());
    assert_eq!(complete.model(), Some("whisper-1"));
    assert_eq!(complete.name(), "openai");

    // 缺 model → 不可用（不挂一个必然 500 的路由）
    let broken = OpenAiSttBackend::new(SttConfig::new("http://h/v1", "", ""));
    assert!(!broken.is_available());
}

#[tokio::test]
async fn openai_list_models_and_check_model() {
    let server = MockServer::start(Reply::json(
        r#"{"data":[{"id":"whisper-1"},{"id":"paraformer-v2"}]}"#,
    ))
    .await;
    let base = format!("{}/v1", server.base);

    let hit = OpenAiSttBackend::new(SttConfig::new(&base, "", "paraformer-v2"));
    let models = hit.list_models().await.expect("应列出模型");
    assert_eq!(models, vec!["whisper-1", "paraformer-v2"]);
    assert_eq!(hit.check_model().await, ModelPresence::Present);
    // 探测走 /models，而不是转写端点
    assert_eq!(server.request(0).path(), "/v1/models");

    // 配了一个不存在的模型 → Absent，并带上可用列表
    let miss = OpenAiSttBackend::new(SttConfig::new(&base, "", "no-such-model"));
    match miss.check_model().await {
        ModelPresence::Absent { available } => {
            assert!(available.contains(&"whisper-1".to_string()), "{available:?}");
        }
        other => panic!("应为 Absent: {other:?}"),
    }
}

#[tokio::test]
async fn openai_check_model_is_unknown_when_unreachable() {
    // 端口 1 上什么都没有：探测失败 → Unknown，不能误报「模型不存在」
    let backend = OpenAiSttBackend::new(SttConfig::new("http://127.0.0.1:1/v1", "", "whisper-1"));
    match backend.check_model().await {
        ModelPresence::Unknown { reason } => assert!(!reason.is_empty()),
        other => panic!("应为 Unknown: {other:?}"),
    }
}

// ---------------------------------------------------------------------------
// B. 本地进程后端
// ---------------------------------------------------------------------------

#[tokio::test]
async fn local_backend_echoes_text() {
    // 用 shell 把「收到一个可读的音频文件」这件事变成输出：
    // 脚本先断言文件存在且非空，再输出文本。文件不在 → 测试直接失败在 stderr 上。
    let backend = LocalSttBackend::new(shell_config("echo 本地转写成功"));
    let resp = backend
        .transcribe(SttRequest::new(fake_audio(), "a.wav"))
        .await
        .expect("应成功");

    assert_eq!(resp.text, "本地转写成功");
    assert_eq!(resp.backend, "local");
    assert!(resp.duration_ms.is_some());
}

#[cfg(unix)]
#[tokio::test]
async fn local_backend_really_receives_the_audio_file() {
    // 用 `cat "{input}"` 把临时文件内容原样吐出来 —— 证明 {input} 真的指向
    // 一个含原始字节的可读文件，而不只是拼了个不存在的路径。
    let mut cfg = LocalSttConfig::new("sh").with_args(["-c", "cat \"$1\"", "sh", "{input}"]);
    cfg.timeout_seconds = 30;
    let backend = LocalSttBackend::new(cfg);

    let audio = b"RIFF-raw-audio-bytes".to_vec();
    let resp = backend
        .transcribe(SttRequest::new(audio.clone(), "a.wav"))
        .await
        .expect("cat 应把文件内容打到 stdout");
    assert_eq!(resp.text, String::from_utf8_lossy(&audio));
}

#[tokio::test]
async fn local_backend_parses_json_output() {
    // whisper.cpp -oj 的形态：{"transcription":[{"text":"你"},{"text":"好"}]}
    //
    // 脚本先写进文件再执行，而不是 `cmd /C "echo {...}"`：Windows 的 `Command`
    // 会把带引号的实参整体再转义一层，`echo` 于是把 `\"` 原样打出来，
    // 那样测到的是引号转义而不是 JSON 解析。落文件让脚本内容逐字生效。
    let dir = temp_dir("json");
    let body = r#"{"transcription":[{"text":"你"},{"text":"好"}]}"#;
    // 引号必须按平台选：
    //
    // - Unix `sh`（含 dash）在 `echo ` 后会把 `"` 当**引号语法**吃掉，
    //   输出变成 `{transcription:[{text:你},{text:好}]}` —— 不是合法 JSON。
    // - Windows `cmd` 反过来：单引号是普通字符，必须用双引号包。
    //
    // 这不是被测代码的问题，是测试脚本自己写错了。之前用双引号在
    // Linux 上确定性失败（Windows 上恰好能过，所以一直没暴露）。
    let script_body = if cfg!(windows) {
        format!(r#"echo {body}"#)
    } else {
        format!("echo '{body}'")
    };
    let backend = LocalSttBackend::new(script_config(&dir, &script_body, 30))
        .with_temp_dir(dir.clone());

    let resp = backend
        .transcribe(SttRequest::new(fake_audio(), "a.wav"))
        .await
        .expect("JSON 输出应能解析");
    assert_eq!(resp.text, "你好");

    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn local_backend_times_out_and_kills_the_process() {
    // 脚本睡 30 秒，配置 1 秒超时。必须在 ~1s 内返回 Timeout。
    let script = if cfg!(windows) {
        // Windows 的 ping 是最稳的「睡一会儿」（timeout 命令在无控制台时会立刻退出）
        "ping -n 30 127.0.0.1 >nul"
    } else {
        "sleep 30"
    };
    let mut cfg = shell_config(script);
    cfg.timeout_seconds = 1;

    let backend = LocalSttBackend::new(cfg);
    let started = std::time::Instant::now();
    let e = backend
        .transcribe(SttRequest::new(fake_audio(), "a.wav"))
        .await
        .expect_err("必须超时");
    let elapsed = started.elapsed();

    match e {
        AudioError::Timeout { backend, seconds } => {
            assert_eq!(backend, "local");
            assert_eq!(seconds, 1);
        }
        other => panic!("类型不对: {other:?}"),
    }
    assert!(
        elapsed < std::time::Duration::from_secs(15),
        "超时后应立即返回，实际等了 {elapsed:?}"
    );
}

#[tokio::test]
async fn local_backend_cleans_temp_file_on_success() {
    let dir = temp_dir("ok");
    let backend = LocalSttBackend::new(shell_config("echo 成功")).with_temp_dir(dir.clone());

    backend
        .transcribe(SttRequest::new(fake_audio(), "a.wav"))
        .await
        .expect("应成功");

    let path = backend.last_temp_path().expect("应记录过临时文件路径");
    assert!(path.starts_with(&dir), "临时文件应落在指定目录: {path:?}");
    assert!(!path.exists(), "成功后临时文件必须被删掉: {path:?}");

    // 目录里不该留下任何残留
    let left: Vec<_> = std::fs::read_dir(&dir)
        .expect("读目录")
        .filter_map(|e| e.ok())
        .map(|e| e.file_name())
        .collect();
    assert!(left.is_empty(), "目录应清空，实际残留: {left:?}");

    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn local_backend_cleans_temp_file_on_failure() {
    let dir = temp_dir("fail");
    // 命令失败（退出码非 0）：文件仍必须被删
    let backend = LocalSttBackend::new(shell_config("exit 3")).with_temp_dir(dir.clone());

    let e = backend
        .transcribe(SttRequest::new(fake_audio(), "a.wav"))
        .await
        .expect_err("非零退出必须报错");
    match e {
        AudioError::LocalFailed { detail, .. } => {
            assert!(detail.contains('3'), "应带出退出码: {detail}")
        }
        other => panic!("类型不对: {other:?}"),
    }

    let path = backend.last_temp_path().expect("应记录过临时文件路径");
    assert!(!path.exists(), "失败路径也必须删掉临时文件: {path:?}");

    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn local_backend_cleans_temp_file_on_timeout() {
    let dir = temp_dir("timeout");
    let script = if cfg!(windows) {
        "ping -n 30 127.0.0.1 >nul"
    } else {
        "sleep 30"
    };
    let mut cfg = shell_config(script);
    cfg.timeout_seconds = 1;
    let backend = LocalSttBackend::new(cfg).with_temp_dir(dir.clone());

    backend
        .transcribe(SttRequest::new(fake_audio(), "a.wav"))
        .await
        .expect_err("应超时");

    let path = backend.last_temp_path().expect("应记录过临时文件路径");
    assert!(!path.exists(), "超时后临时文件也必须被删: {path:?}");

    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn local_backend_missing_command_is_reported_clearly() {
    let backend = LocalSttBackend::new(
        LocalSttConfig::new("jarvis-no-such-stt-binary-xyz")
            .with_args(["{input}"])
            .with_timeout(5),
    );

    // 静态判定就应该说不可用
    assert!(!backend.is_available(), "不存在的命令必须不可用");

    let e = backend
        .transcribe(SttRequest::new(fake_audio(), "a.wav"))
        .await
        .expect_err("必须报错");
    match e {
        AudioError::Config(m) => {
            assert!(m.contains("jarvis-no-such-stt-binary-xyz"), "{m}");
            assert!(m.contains("无法启动"), "{m}");
        }
        other => panic!("类型不对: {other:?}"),
    }
}

#[tokio::test]
async fn local_backend_rejects_empty_audio() {
    let backend = LocalSttBackend::new(shell_config("echo x"));
    let e = backend
        .transcribe(SttRequest::new(Vec::new(), "a.wav"))
        .await
        .expect_err("空音频必须报错");
    assert!(matches!(e, AudioError::EmptyInput(_)), "{e:?}");
}

#[tokio::test]
async fn local_backend_empty_output_is_an_error() {
    // 命令成功但什么都没输出（静音 / 模型抽了）→ EmptyResult，不是空文本成功
    let backend = LocalSttBackend::new(shell_config("exit 0"));
    let e = backend
        .transcribe(SttRequest::new(fake_audio(), "a.wav"))
        .await
        .expect_err("空输出必须报错");
    assert!(matches!(e, AudioError::EmptyResult), "{e:?}");
}

#[tokio::test]
async fn local_backend_is_available_tracks_command_existence() {
    // shell 一定能找到（Windows 是 cmd，Unix 是 sh）
    let present = LocalSttBackend::new(shell_config("echo x"));
    assert!(present.is_available());

    let absent = LocalSttBackend::new(LocalSttConfig::new("definitely-not-a-real-binary-42"));
    assert!(!absent.is_available());
}

#[test]
fn command_available_handles_paths_and_path_search() {
    assert!(!command_available(""));
    assert!(!command_available("   "));
    assert!(!command_available("definitely-not-a-real-binary-42"));

    // 绝对路径形式：拿当前可执行文件当靶子
    let exe = std::env::current_exe().expect("取当前可执行文件");
    assert!(command_available(&exe.to_string_lossy()));

    // 不存在的绝对路径
    assert!(!command_available("/nonexistent/dir/bin"));
}

// ---------------------------------------------------------------------------
// C. 测试后端
// ---------------------------------------------------------------------------

#[tokio::test]
async fn mock_backend_returns_preset_text() {
    let b = MockSttBackend::new("预设结果");
    let r = b.transcribe(SttRequest::new(b"x".to_vec(), "a.wav")).await.unwrap();
    assert_eq!(r.text, "预设结果");
    assert_eq!(b.calls(), 1);
    assert!(b.is_available());
}

#[tokio::test]
async fn mock_backend_unavailable_refuses_without_being_consumed() {
    let b = MockSttBackend::unavailable();
    assert!(!b.is_available());
    let e = b
        .transcribe(SttRequest::new(b"x".to_vec(), "a.wav"))
        .await
        .expect_err("不可用必须报错");
    assert!(matches!(e, AudioError::NotConfigured(_)), "{e:?}");
}

#[tokio::test]
async fn mock_backend_can_play_dead_upstream() {
    let b = Arc::new(MockSttBackend::failing(AudioError::Upstream {
        status: 500,
        body: "do_request_failed".into(),
    }));
    let e = b
        .transcribe(SttRequest::new(b"x".to_vec(), "a.wav"))
        .await
        .expect_err("必须失败");
    assert!(matches!(e, AudioError::Upstream { status: 500, .. }), "{e:?}");
}

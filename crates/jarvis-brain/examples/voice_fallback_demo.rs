//! 降级链实测：本地后端失败 → openai 后端接手。
//!
//! 跑法：
//!
//! ```powershell
//! $env:RUST_LOG = "jarvis_brain=debug"
//! cargo run -p jarvis-brain --example voice_fallback_demo
//! ```
//!
//! 这个 example 存在的意义：**降级链是这一层最核心的行为**，而它只有在
//! 真有两个后端、第一个真失败的时候才看得出来。单测里用 `MockSttBackend`
//! 验证了控制流，这里用「真进程 + 真 HTTP」验证一次，并且把
//! `warn!` 日志原样打出来 —— 运维在线上要看到的就是这几行。
//!
//! 三个场景：
//!
//! 1. `local`（命令存在但运行失败）→ `openai`（桩服务成功）：**降级接手成功**
//! 2. `local`（命令存在，退出码非 0）→ `openai`（桩服务 503）：全失败，报最后一个
//! 3. `local`（可执行文件不存在）单独配：没有可试的后端，明确的 NotConfigured
//!
//! 场景 1 是最该看的一个：它证明 `is_available()` 只判「能不能试」，
//! 真正的失败（模型没加载、音频格式不认）在运行期才暴露，而那时降级链必须接住。

use std::sync::Arc;

use jarvis_brain::audio::{
    LocalSttBackend, LocalSttConfig, OpenAiSttBackend, SttConfig, SttRequest, SttRouter,
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

/// 一个只回固定响应的最小 HTTP 桩（够 reqwest 用）。
async fn stub_http(status: u16, body: &'static str) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("绑定端口");
    let addr = listener.local_addr().expect("取地址");
    tokio::spawn(async move {
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                return;
            };
            tokio::spawn(async move {
                let mut buf = vec![0u8; 16384];
                let _ = sock.read(&mut buf).await;
                let resp = format!(
                    "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n\
                     Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = sock.write_all(resp.as_bytes()).await;
                let _ = sock.shutdown().await;
            });
        }
    });
    format!("http://{addr}/v1")
}

fn fake_audio() -> Vec<u8> {
    let mut v = b"RIFF".to_vec();
    v.extend_from_slice(&[0, 0, 0, 0]);
    v.extend_from_slice(b"WAVEfmt ");
    v.extend_from_slice(&[0u8; 128]);
    v
}

/// 一个「真存在、会真跑、但一定失败」的本地后端配置。
///
/// 用 shell（`cmd /C exit 7` / `sh -c exit 7`）：`is_available()` 为真，
/// 于是路由会**真的调用它**，然后在退出码上失败 —— 这才是降级链要接住的形态。
/// 用不存在的路径测不到这点：那种情况连试都不试，走的是「跳过」分支。
fn failing_local_config(script: &str) -> LocalSttConfig {
    if cfg!(windows) {
        LocalSttConfig::new("cmd")
            .with_args(["/C".to_string(), script.to_string()])
            .with_timeout(5)
    } else {
        LocalSttConfig::new("sh")
            .with_args(["-c".to_string(), script.to_string()])
            .with_timeout(5)
    }
}

#[tokio::main]
async fn main() {
    // 让 warn!/debug! 真的打到屏幕上（否则「实测日志」无从展示）
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "jarvis_brain=debug".into()),
        )
        .with_target(false)
        .without_time()
        .init();

    println!("=== 场景 1：local 运行失败 → openai 接手成功（核心） ===");
    // local 用真存在的 shell（is_available=true，会被真的尝试），
    // 但脚本以非零码退出 —— 模拟「whisper 装了但模型文件没加载」。
    let base = stub_http(200, r#"{"text":"这是 openai 后端转出来的字"}"#).await;
    let router = SttRouter::new(vec![
        Arc::new(LocalSttBackend::new(
            failing_local_config("exit 7"),
        )),
        Arc::new(OpenAiSttBackend::new(SttConfig::new(
            base,
            "",
            "paraformer-v2",
        ))),
    ]);
    println!("后端链: {:?}", router.backend_names());
    match router
        .transcribe(SttRequest::new(fake_audio(), "voice.wav"))
        .await
    {
        Ok(r) => println!("★ 降级接手成功: text={:?} backend={:?}\n", r.text, r.backend),
        Err(e) => println!("失败: {e}\n"),
    }

    println!("=== 场景 2：local 非零退出 → openai 503（全失败） ===");
    let base2 = stub_http(503, r#"{"error":{"message":"do_request_failed"}}"#).await;
    let router = SttRouter::new(vec![
        Arc::new(LocalSttBackend::new(failing_local_config("exit 7"))),
        Arc::new(OpenAiSttBackend::new(SttConfig::new(
            base2,
            "",
            "paraformer-v2",
        ))),
    ]);
    match router
        .transcribe(SttRequest::new(fake_audio(), "voice.wav"))
        .await
    {
        Ok(r) => println!("意外成功: {:?}", r.text),
        Err(e) => println!("失败（应为最后一个错误 = openai 的 503）: {e}\n"),
    }

    println!("=== 场景 3：只有不可用的本地后端 ===");
    let router = SttRouter::new(vec![Arc::new(LocalSttBackend::new(
        LocalSttConfig::new("/definitely/missing/whisper-cli"),
    ))]);
    println!("has_available={}", router.has_available());
    match router
        .transcribe(SttRequest::new(fake_audio(), "voice.wav"))
        .await
    {
        Ok(r) => println!("意外成功: {:?}", r.text),
        Err(e) => println!("失败: {e}\n"),
    }

    println!("=== 场景 4：模型探测（openai 后端） ===");
    let base3 = stub_http(
        200,
        r#"{"data":[{"id":"whisper-1"},{"id":"paraformer-v2"}]}"#,
    )
    .await;
    let ok = OpenAiSttBackend::new(SttConfig::new(&base3, "", "paraformer-v2"));
    println!("配 paraformer-v2 → {:?}", ok.check_model().await);
    let miss = OpenAiSttBackend::new(SttConfig::new(&base3, "", "whisper-large-v9"));
    println!("配 whisper-large-v9 → {:?}", miss.check_model().await);
}

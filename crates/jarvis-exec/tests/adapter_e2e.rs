//! **跨进程 + 跨语言**的端到端：真实执行部 ↔ 真实 HTTP 适配器。
//!
//! # 这个文件为什么必须存在
//!
//! 单元测试里的 `SpySender` 把 HTTP 换掉了 —— 它证明「选路对了、参数对了」，
//! 但证明不了**真正发出去的字节能被一个真实 HTTP 服务端理解**。真实的失败点
//! 恰恰在那里：
//!
//! - `Content-Length` 算成字符数而不是字节数（中文 payload 必错）；
//! - 请求行写成 `POST /path/ HTTP/1.1`（多一个斜杠，某些服务端 404）；
//! - body 与 header 之间少了空行；
//! - 读响应时不等 `Content-Length` 声明的字节数，把 JSON 截断一半。
//!
//! 所以这里**起一个真的 TCP 服务端**，让它按 HTTP/1.1 解析请求、回一个真实
//! 响应，再断言执行部拿到的结果。
//!
//! # 它覆盖的完整链路
//!
//! ```text
//! Hello ──> AdapterUpsert ──> PlatformCall
//!                                 │
//!                                 ▼
//!                    选路（按 session_id 平台前缀）
//!                                 │
//!                                 ▼
//!              POST /v1/adapter/{id}/action  （真实 TCP）
//!                                 │
//!                                 ▼
//!                    PlatformResult{ok:true}
//! ```

use std::sync::Arc;
use std::time::Duration;

use jarvis_exec::builtin::adapter::{AdapterBackend, AdapterRouteTable};
use jarvis_exec::plugin::registry::BackendRegistry;
use jarvis_exec::{ExecServer, ProcessTable};
use jarvis_proto::{
    AdapterUpsert, Frame, Hello, PlatformCallRequest, PlatformResultFrame, PROTOCOL_VERSION,
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

/// 一个真实的、只服务 action 端点的假适配器。
///
/// 返回它监听的端口与「收到的请求体」的共享槽 —— 后者用来断言执行部真的
/// 把 `action` / `params` 发过来了。
async fn spawn_fake_adapter(
    reply: &'static str,
) -> (
    u16,
    Arc<tokio::sync::Mutex<Vec<(String, String)>>>,
    tokio::task::JoinHandle<()>,
) {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("绑定端口");
    let port = listener.local_addr().unwrap().port();
    let seen: Arc<tokio::sync::Mutex<Vec<(String, String)>>> =
        Arc::new(tokio::sync::Mutex::new(Vec::new()));
    let seen_task = Arc::clone(&seen);

    let handle = tokio::spawn(async move {
        // 只服务一个请求：测试里的执行部也只会发一次。
        let Ok((mut sock, _)) = listener.accept().await else {
            return;
        };
        let mut buf = vec![0u8; 16384];
        let mut total = 0usize;
        // 读到 header 结束 + Content-Length 声明的 body 为止。
        //
        // 不能只 `read()` 一次：TCP 是流，第一次 read 可能只拿到头的一半。
        // 这正是「真实服务端」与「注入 sender」的差别所在。
        loop {
            let n = sock.read(&mut buf[total..]).await.unwrap_or(0);
            if n == 0 {
                break;
            }
            total += n;
            let text = String::from_utf8_lossy(&buf[..total]).to_string();
            if let Some(head_end) = text.find("\r\n\r\n") {
                let head = &text[..head_end];
                let declared = head
                    .lines()
                    .find_map(|l| {
                        let (k, v) = l.split_once(':')?;
                        if k.eq_ignore_ascii_case("content-length") {
                            v.trim().parse::<usize>().ok()
                        } else {
                            None
                        }
                    })
                    .unwrap_or(0);
                let body_have = total - (head_end + 4);
                if body_have >= declared {
                    let request_line = head.lines().next().unwrap_or("").to_string();
                    let body = text[head_end + 4..].to_string();
                    seen_task.lock().await.push((request_line, body));
                    break;
                }
            }
        }

        let resp = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            reply.len(),
            reply
        );
        let _ = sock.write_all(resp.as_bytes()).await;
        let _ = sock.flush().await;
    });

    (port, seen, handle)
}

fn server_with_adapter(table: Arc<AdapterRouteTable>) -> ExecServer {
    let registry = Arc::new(BackendRegistry::new());
    registry.register(Arc::new(AdapterBackend::new(table)));
    ExecServer::from_registry(registry, Arc::new(ProcessTable::new(4)))
}

fn hello() -> Frame {
    Frame::Hello(Hello {
        protocol_version: PROTOCOL_VERSION,
        brain_version: "e2e".into(),
        report_level: jarvis_proto::ReportLevel::Stages,
    })
}

async fn next_frame(s: &mut ExecServer, what: &str) -> Frame {
    tokio::time::timeout(Duration::from_secs(10), s.recv_frame())
        .await
        .unwrap_or_else(|_| panic!("等 {what} 超时"))
        .unwrap_or_else(|| panic!("等 {what} 时通道关闭"))
}

/// **端到端主链**：`message.send_text` 真的被 POST 到一个真实 HTTP 端点。
///
/// 断言三件事：
/// 1. 请求行是 `POST /v1/adapter/qq-main/action HTTP/1.1`（路径正确）；
/// 2. body 里的 `action` / `params` 与调用一致（含中文，验证字节长度）；
/// 3. `PlatformResult` 带回了适配器给的 `result`。
#[tokio::test]
async fn send_text_reaches_real_http_adapter() {
    let (port, seen, adapter) =
        spawn_fake_adapter(r#"{"ok":true,"result":{"message_id":4242}}"#).await;

    let table = Arc::new(AdapterRouteTable::new());
    let mut s = server_with_adapter(Arc::clone(&table));

    s.dispatch(hello()).unwrap();
    let _ = next_frame(&mut s, "Ready").await;

    // 决策部把适配器推给执行部（真实部署里这一步由内核的注册处理函数做）
    s.dispatch(Frame::AdapterUpsert(AdapterUpsert {
        id: "qq-main".into(),
        platform: "qq".into(),
        base_url: format!("http://127.0.0.1:{port}"),
        actions: vec!["message.send_text".into(), "session.context".into()],
    }))
    .unwrap();
    match next_frame(&mut s, "AdapterUpsertOk").await {
        Frame::AdapterUpsertOk(ok) => assert_eq!(ok.known, 1),
        other => panic!("期望 AdapterUpsertOk，实际 {other:?}"),
    }

    s.dispatch(Frame::PlatformCall(PlatformCallRequest {
        request_id: "p-e2e-1".into(),
        action: "message.send_text".into(),
        session_id: "qq:group:123".into(),
        params: serde_json::json!({"chat_id": "123", "text": "你好，世界"}),
    }))
    .unwrap();

    let frame: PlatformResultFrame = match next_frame(&mut s, "PlatformResult").await {
        Frame::PlatformResult(r) => r,
        other => panic!("期望 PlatformResult，实际 {other:?}"),
    };

    adapter.abort();
    let requests = seen.lock().await.clone();

    assert!(frame.ok, "动作应当成功：{}", frame.error);
    assert_eq!(frame.request_id, "p-e2e-1");
    assert_eq!(frame.result["message_id"], 4242, "适配器的 result 要原样带回");

    assert_eq!(requests.len(), 1, "应当只发一次请求");
    let (request_line, body) = &requests[0];
    assert_eq!(
        request_line, "POST /v1/adapter/qq-main/action HTTP/1.1",
        "请求行不对 —— 路径或方法写错了"
    );

    let payload: serde_json::Value = serde_json::from_str(body).expect("body 应当是 JSON");
    assert_eq!(payload["action"], "message.send_text");
    assert_eq!(payload["params"]["chat_id"], "123");
    // 中文：如果 Content-Length 按字符数算而不是字节数，服务端会读到半个
    // 字符串，这条断言就会失败（而不是静默通过）。
    assert_eq!(payload["params"]["text"], "你好，世界");
}

/// 适配器回 `ok:false` 时，执行部把它变成 `PlatformResult{ok:false}`。
///
/// 关键是**不能**变成 `ProtoError`：那会让宿主的等待表等到超时，
/// 报出与真实原因无关的错。
#[tokio::test]
async fn adapter_business_failure_is_reported_not_raised() {
    let (port, _seen, adapter) =
        spawn_fake_adapter(r#"{"ok":false,"error":"群号不存在或机器人不在群里"}"#).await;

    let table = Arc::new(AdapterRouteTable::new());
    let mut s = server_with_adapter(Arc::clone(&table));
    s.dispatch(hello()).unwrap();
    let _ = next_frame(&mut s, "Ready").await;

    s.dispatch(Frame::AdapterUpsert(AdapterUpsert {
        id: "qq-main".into(),
        platform: "qq".into(),
        base_url: format!("http://127.0.0.1:{port}"),
        actions: vec!["message.send_text".into()],
    }))
    .unwrap();
    let _ = next_frame(&mut s, "AdapterUpsertOk").await;

    s.dispatch(Frame::PlatformCall(PlatformCallRequest {
        request_id: "p-e2e-2".into(),
        action: "message.send_text".into(),
        session_id: "qq:group:999".into(),
        params: serde_json::json!({"chat_id": "999", "text": "hi"}),
    }))
    .unwrap();

    let frame = match next_frame(&mut s, "PlatformResult").await {
        Frame::PlatformResult(r) => r,
        other => panic!("期望 PlatformResult（而不是 ProtoError），实际 {other:?}"),
    };
    adapter.abort();

    assert!(!frame.ok);
    assert_eq!(frame.request_id, "p-e2e-2");
    assert!(
        frame.error.contains("群号不存在"),
        "适配器给的原因要原样带回来：{}",
        frame.error
    );
}

/// 适配器地址连不上时，**快速**返回 `ok:false` 而不是挂到超时。
#[tokio::test]
async fn unreachable_adapter_fails_fast_with_reason() {
    // 探一个端口再立刻释放，保证没人监听。
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    drop(listener);

    let table = Arc::new(AdapterRouteTable::new());
    let mut s = server_with_adapter(Arc::clone(&table));
    s.dispatch(hello()).unwrap();
    let _ = next_frame(&mut s, "Ready").await;

    s.dispatch(Frame::AdapterUpsert(AdapterUpsert {
        id: "qq-main".into(),
        platform: "qq".into(),
        base_url: format!("http://127.0.0.1:{port}"),
        actions: vec!["message.send_text".into()],
    }))
    .unwrap();
    let _ = next_frame(&mut s, "AdapterUpsertOk").await;

    let started = std::time::Instant::now();
    s.dispatch(Frame::PlatformCall(PlatformCallRequest {
        request_id: "p-e2e-3".into(),
        action: "message.send_text".into(),
        session_id: "qq:group:1".into(),
        params: serde_json::json!({"chat_id": "1", "text": "hi"}),
    }))
    .unwrap();

    let frame = match next_frame(&mut s, "PlatformResult").await {
        Frame::PlatformResult(r) => r,
        other => panic!("期望 PlatformResult，实际 {other:?}"),
    };
    assert!(!frame.ok);
    assert!(
        started.elapsed() < Duration::from_secs(5),
        "连不上应当立刻报错，实际花了 {:?}",
        started.elapsed()
    );
    assert!(!frame.error.is_empty(), "失败必须带原因");
}

/// **真实 stdio 往返**：把帧写成 JSON 行喂给 `serve()`，从 stdout 读回来。
///
/// 前面几条走的是 `dispatch()`（绕过了编码/解码）。这条走完整的
/// `serve()` —— 于是「帧的 JSON 形状」与「写回的顺序」也一起被验证。
#[tokio::test]
async fn platform_call_survives_full_stdio_roundtrip() {
    let (port, seen, adapter) =
        spawn_fake_adapter(r#"{"ok":true,"result":{"message_id":7}}"#).await;

    let table = Arc::new(AdapterRouteTable::new());
    let mut s = server_with_adapter(table);

    let mut input = String::new();
    input.push_str(&jarvis_proto::encode(&hello()).unwrap());
    input.push('\n');
    input.push_str(
        &jarvis_proto::encode(&Frame::AdapterUpsert(AdapterUpsert {
            id: "qq-main".into(),
            platform: "qq".into(),
            base_url: format!("http://127.0.0.1:{port}"),
            actions: vec!["message.send_text".into()],
        }))
        .unwrap(),
    );
    input.push('\n');
    input.push_str(
        &jarvis_proto::encode(&Frame::PlatformCall(PlatformCallRequest {
            request_id: "p-stdio".into(),
            action: "message.send_text".into(),
            session_id: "qq:group:5".into(),
            params: serde_json::json!({"chat_id": "5", "text": "行内中文"}),
        }))
        .unwrap(),
    );
    input.push('\n');

    let reader = tokio::io::BufReader::new(std::io::Cursor::new(input.into_bytes()));
    let mut output: Vec<u8> = Vec::new();
    // EOF 之后 serve 会收尾退出；平台动作是 spawn 出去的，收尾逻辑会等它。
    s.serve(reader, &mut output).await.expect("serve 不该失败");
    adapter.abort();

    let text = String::from_utf8_lossy(&output);
    assert!(text.contains("\"type\":\"ready\""), "输出：{text}");
    assert!(
        text.contains("\"type\":\"platform_result\""),
        "应当回一帧 platform_result，实际输出：{text}"
    );
    assert!(text.contains("\"request_id\":\"p-stdio\""), "输出：{text}");
    assert!(text.contains("4242") || text.contains("\"message_id\":7"), "输出：{text}");

    let requests = seen.lock().await.clone();
    assert_eq!(requests.len(), 1, "适配器应当收到一次请求");
    let payload: serde_json::Value =
        serde_json::from_str(&requests[0].1).expect("body 是 JSON");
    assert_eq!(payload["params"]["text"], "行内中文");
}

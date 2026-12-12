//! **跨语言端到端**：真实 Python 宿主 ↔ 真实 Rust 执行部。
//!
//! # 这条测试补的是哪一段
//!
//! `adapter_e2e.rs` 已经把「执行部 → 真实 HTTP 适配器」跑通了（4 条）。
//! Python 侧 `tests/test_v4.py` 已经把「插件 → 宿主 → 写出 PlatformCall 帧」
//! 跑通了（21 条，含真实子进程）。
//!
//! 两边各自绿，**中间那一段仍然没人验**：一帧由 Python 写出的
//! `{"type":"platform_call",...}` 究竟能不能被 Rust 的 `PlatformCallRequest`
//! 解开？字段名、`params` 的形状、中文的字节编码 —— 这些用假件测一辈子也
//! 测不出来（Python 侧模块头已经把这条理由写过一次，这里沿用）。
//!
//! 所以本文件真的起一个 Python 进程，让它调一次平台动作，同时起一个真实
//! HTTP 假适配器，然后断言**适配器收到的 JSON**。
//!
//! ```text
//! platform_driver 插件       Python 宿主          本测试（扮演内核+执行部）      假适配器
//!    │ platform_api.call ────>│                                    │                  │
//!    │                        │ PlatformCall ─────────────────────>│                  │
//!    │                        │                                    │ POST .../action >│
//!    │                        │<────────────────────── PlatformResult                 │
//!    │<───── result ──────────│                                    │                  │
//! ```
//!
//! # 怎么跳过
//!
//! PATH 里没有 python 就整体跳过（打印原因），而不是让 CI 变红 ——
//! 那是环境问题，不是代码问题。这与 `py_host_e2e.rs` 同一条口径。

use std::process::Command;
use std::time::Duration;

use jarvis_proto::plugin::{PlatformCallRequest, PlatformResultFrame};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::TcpListener;

/// 找能用的 python。
fn python() -> Option<String> {
    for candidate in ["python", "python3", "py"] {
        let ok = Command::new(candidate)
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false);
        if ok {
            return Some(candidate.to_string());
        }
    }
    None
}

/// `adapters/plugin-host-py` 目录（相对 workspace 根往上找）。
fn host_dir() -> std::path::PathBuf {
    let mut p = std::env::current_dir().expect("取当前目录");
    loop {
        let candidate = p.join("adapters").join("plugin-host-py");
        if candidate.exists() {
            return candidate;
        }
        if !p.pop() {
            panic!("从当前目录往上找不到 adapters/plugin-host-py");
        }
    }
}

/// 起一个真实 HTTP 适配器，只回一个固定响应并把收到的请求体交出来。
async fn spawn_fake_adapter(
    reply: &'static str,
) -> (u16, tokio::task::JoinHandle<Option<String>>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("绑定端口");
    let port = listener.local_addr().unwrap().port();

    let handle = tokio::spawn(async move {
        let Ok((mut sock, _)) = listener.accept().await else {
            return None;
        };
        let mut buf = vec![0u8; 16384];
        let mut total = 0usize;
        loop {
            let n = sock.read(&mut buf[total..]).await.unwrap_or(0);
            if n == 0 {
                break;
            }
            total += n;
            let text = String::from_utf8_lossy(&buf[..total]).to_string();
            if let Some(head_end) = text.find("\r\n\r\n") {
                let declared = text[..head_end]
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
                if total - (head_end + 4) >= declared {
                    let body = text[head_end + 4..].to_string();
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        reply.len(),
                        reply
                    );
                    let _ = sock.write_all(resp.as_bytes()).await;
                    let _ = sock.flush().await;
                    return Some(body);
                }
            }
        }
        None
    });

    (port, handle)
}

/// **跨语言主链**：Python 插件调 `message.send_text`，假适配器真的收到请求。
///
/// 断言的是**适配器那一端看到的东西**，因为那就是「消息真的发出去了」的
/// 唯一证据。
#[tokio::test]
async fn python_host_platform_call_reaches_real_adapter() {
    let Some(py) = python() else {
        eprintln!("跳过：PATH 里没有 python");
        return;
    };

    let dir = host_dir();
    let host_py = dir.join("host.py");
    assert!(host_py.exists(), "找不到 {}", host_py.display());

    let (port, adapter) =
        spawn_fake_adapter(r#"{"ok":true,"result":{"message_id":8888}}"#).await;

    // 起宿主：`--plugins-dir` 指向 examples 的**父目录**（loader.discover 扫子目录）。
    let mut child = tokio::process::Command::new(&py)
        .arg(host_py.to_string_lossy().to_string())
        .arg("--plugins-dir")
        .arg(dir.join("examples").to_string_lossy().to_string())
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .expect("起 Python 宿主");

    let mut stdin = child.stdin.take().expect("stdin");
    let stdout = child.stdout.take().expect("stdout");
    let mut lines = BufReader::new(stdout).lines();

    // 握手
    let hello = serde_json::json!({
        "type": "hello",
        "protocol_version": 5,
        "wants": ["tools"],
    });
    stdin
        .write_all((hello.to_string() + "\n").as_bytes())
        .await
        .expect("写 hello");
    stdin.flush().await.ok();

    // 等 Ready
    let ready = tokio::time::timeout(Duration::from_secs(20), lines.next_line())
        .await
        .expect("等 Ready 超时")
        .expect("读 Ready 出错")
        .expect("Ready 前就 EOF");
    let ready: serde_json::Value = serde_json::from_str(&ready).expect("Ready 是 JSON");
    assert_eq!(ready["type"], "ready", "实际：{ready}");
    // 协议版本随能力位前进：4 = 平台动作，5 = 宿主能力。宿主要跑到当前版本。
    //
    // # 为什么不写死数字
    //
    // 这条测试要验的是「两侧版本协商一致」，不是「版本号等于某个数」。
    // 写死 4 会让每次协议前进都变成一次假失败 —— 而它掩盖的东西
    // （协商真的成功了）恰恰是这条测试的价值。
    assert!(
        ready["protocol_version"].as_u64().unwrap_or(0) >= 4,
        "宿主要跑到至少 v4（平台动作）：{ready}"
    );

    // 触发一次工具调用 —— 驱动插件里的 platform_api.call
    let tool_call = serde_json::json!({
        "type": "tool_call",
        "request_id": "t-e2e",
        "tool": "platform_probe",
        "arguments": {
            "chat_id": "123",
            "text": "跨语言你好",
            "session_id": "qq:group:123",
        },
    });
    stdin
        .write_all((tool_call.to_string() + "\n").as_bytes())
        .await
        .expect("写 tool_call");
    stdin.flush().await.ok();

    // 读帧：先应当是 platform_call（插件要发消息），我们扮演内核+执行部：
    // 把它转成真实 HTTP 请求发给假适配器，再回一帧 platform_result。
    let mut saw_platform_call = false;
    let mut tool_result: Option<serde_json::Value> = None;

    for _ in 0..10 {
        let line = match tokio::time::timeout(Duration::from_secs(20), lines.next_line()).await {
            Ok(Ok(Some(l))) => l,
            _ => break,
        };
        let frame: serde_json::Value = match serde_json::from_str(&line) {
            Ok(v) => v,
            Err(_) => continue,
        };

        match frame["type"].as_str() {
            Some("platform_call") => {
                saw_platform_call = true;
                // **这一步就是执行部做的事**：解帧、拿 action/params、
                // 按 session_id 选路、POST 出去。
                let call: PlatformCallRequest =
                    serde_json::from_value(frame.clone()).expect("Rust 侧应当能解 Python 写的帧");
                assert_eq!(call.action, "message.send_text");
                assert_eq!(call.session_id, "qq:group:123");
                assert_eq!(call.params["text"], "跨语言你好");
                assert_eq!(call.params["chat_id"], "123");

                let body = serde_json::json!({
                    "action": call.action,
                    "params": call.params,
                });
                let client = reqwest::Client::new();
                let resp = client
                    .post(format!("http://127.0.0.1:{port}/v1/adapter/qq-main/action"))
                    .json(&body)
                    .timeout(Duration::from_secs(10))
                    .send()
                    .await
                    .expect("调假适配器");
                let payload: serde_json::Value = resp.json().await.expect("适配器响应是 JSON");

                let result = PlatformResultFrame {
                    request_id: call.request_id,
                    ok: payload["ok"].as_bool().unwrap_or(false),
                    result: payload["result"].clone(),
                    error: payload["error"].as_str().unwrap_or("").to_string(),
                };
                // 手工拼帧：`PluginFrame` 在 `jarvis-proto` 里，而本测试只
                // 依赖执行部协议。拼 JSON 反而更直接地证明「线上形状」是
                // 约定的那一个（而不是靠类型序列化掩盖了字段名）。
                let line = serde_json::json!({
                    "type": "platform_result",
                    "request_id": result.request_id,
                    "ok": result.ok,
                    "result": result.result,
                    "error": result.error,
                })
                .to_string();
                stdin
                    .write_all((line + "\n").as_bytes())
                    .await
                    .expect("回 platform_result");
                stdin.flush().await.ok();
            }
            Some("tool_result") => {
                tool_result = Some(frame);
                break;
            }
            _ => {}
        }
    }

    // 收尾：发 Bye 并关 stdin（否则宿主阻塞在 readline 上）
    let bye = serde_json::json!({"type": "bye", "reason": "test done"});
    let _ = stdin.write_all((bye.to_string() + "\n").as_bytes()).await;
    let _ = stdin.flush().await;
    drop(stdin);
    let _ = tokio::time::timeout(Duration::from_secs(10), child.wait()).await;

    // ---- 断言 ----
    assert!(
        saw_platform_call,
        "Python 宿主没有写出 platform_call —— 插件调 platform_api.call 的那一段没通"
    );

    let body = tokio::time::timeout(Duration::from_secs(10), adapter)
        .await
        .expect("等假适配器超时")
        .expect("假适配器 task 失败")
        .expect("假适配器没收到请求");
    let payload: serde_json::Value = serde_json::from_str(&body).expect("请求体是 JSON");
    assert_eq!(
        payload["action"], "message.send_text",
        "适配器看到的 action 不对：{payload}"
    );
    // 中文的字节长度：如果 Python 侧按字符数算 Content-Length，
    // 这里就会读到半个字符串。
    assert_eq!(
        payload["params"]["text"], "跨语言你好",
        "适配器看到的文本不对（可能是 Content-Length 按字符数算的）：{payload}"
    );

    let tr = tool_result.expect("应当收到 tool_result");
    assert_eq!(tr["ok"], true, "工具结果应当成功：{tr}");
    assert!(
        tr["content"].as_str().unwrap_or("").contains("8888"),
        "工具结果里应当带上适配器返回的 message_id：{tr}"
    );
}

// --------------------------------------------------------------------------- //
// **session_id 从钩子 ident 一路传到帧里**
// --------------------------------------------------------------------------- //

/// 这条补的是同目录下另一条测试的漏洞。
///
/// `python_adapter_e2e` 那条在帧里**硬编码**了 `session_id`：
///
/// ```ignore
/// {"type": "platform_call", ..., "session_id": "qq:group:123", ...}
/// ```
///
/// 于是它验的是「给一个 session_id，执行部能路由」—— 而**没验**
/// 「宿主自己能不能从钩子载荷里取到 session_id」。
///
/// 那个缺口是真实存在的：宿主曾把 `session_id=""` 一路带到执行部，
/// 24 个平台动作全部 `NoPlatform`。而每一层都「正常工作」——
/// 插件调了、帧写了、内核转了、执行部路由了，只有最后一跳选不到人。
///
/// 所以这条测试**先发一个钩子帧带 `ident.session_id`，再让插件发消息**，
/// 断言帧里的 session_id 是那个值而不是空串。
#[tokio::test]
async fn session_id_flows_from_hook_ident_to_platform_frame() {
    let Some(py) = python() else {
        eprintln!("跳过：PATH 里没有 python");
        return;
    };
    let dir = host_dir();
    let host_py = dir.join("host.py");
    assert!(host_py.exists(), "找不到 {}", host_py.display());

    let mut child = tokio::process::Command::new(&py)
        .arg(&host_py)
        .arg("--plugins-dir")
        .arg(dir.join("examples"))
        .current_dir(&dir)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .spawn()
        .expect("起 Python 宿主");

    let mut stdin = child.stdin.take().expect("stdin");
    let stdout = child.stdout.take().expect("stdout");
    let mut lines = BufReader::new(stdout).lines();

    // 写一帧、读一帧
    async fn write_frame(
        stdin: &mut tokio::process::ChildStdin,
        frame: serde_json::Value,
    ) -> Result<(), String> {
        let mut line = serde_json::to_string(&frame).map_err(|e| e.to_string())?;
        line.push('\n');
        stdin
            .write_all(line.as_bytes())
            .await
            .map_err(|e| e.to_string())?;
        stdin.flush().await.map_err(|e| e.to_string())
    }

    async fn read_until(
        lines: &mut tokio::io::Lines<BufReader<tokio::process::ChildStdout>>,
        want: &str,
        timeout: Duration,
    ) -> Result<serde_json::Value, String> {
        let deadline = tokio::time::Instant::now() + timeout;
        loop {
            let next = tokio::time::timeout_at(deadline, lines.next_line()).await;
            let line = match next {
                Ok(Ok(Some(l))) => l,
                Ok(Ok(None)) => return Err("宿主 stdout 关闭".into()),
                Ok(Err(e)) => return Err(format!("读失败：{e}")),
                Err(_) => return Err(format!("等 {want} 超时")),
            };
            if line.trim().is_empty() {
                continue;
            }
            let v: serde_json::Value =
                serde_json::from_str(&line).map_err(|e| format!("坏帧：{e}：{line}"))?;
            if v.get("type").and_then(|x| x.as_str()) == Some(want) {
                return Ok(v);
            }
        }
    }

    write_frame(&mut stdin, serde_json::json!({"type": "hello", "protocol_version": 5}))
        .await
        .expect("发 Hello");
    let ready = read_until(&mut lines, "ready", Duration::from_secs(15))
        .await
        .expect("握手");
    assert!(
        ready.get("loaded").and_then(|v| v.as_array()).is_some(),
        "Ready 里应当有 loaded"
    );

    // 关键一步：钩子帧带 ident.session_id。宿主必须记下它。
    write_frame(
        &mut stdin,
        serde_json::json!({
            "type": "hook_call",
            "request_id": "h1",
            "hook": "on_llm_request",
            "payload": {
                "messages": [{"role": "user", "content": "验证会话传递"}],
                "ident": {"session_id": "qq:group:424242", "platform": "qq"}
            }
        }),
    )
    .await
    .expect("发 HookCall");
    read_until(&mut lines, "hook_result", Duration::from_secs(15))
        .await
        .expect("钩子结果");

    // 再触发一次真实的平台调用
    write_frame(
        &mut stdin,
        serde_json::json!({
            "type": "tool_call",
            "request_id": "t1",
            "tool": "platform_probe",
            "arguments": {"action": "message.send_text", "text": "会话传递验证"}
        }),
    )
    .await
    .expect("发 ToolCall");

    let call = read_until(&mut lines, "platform_call", Duration::from_secs(15))
        .await
        .expect("PlatformCall 帧");

    let sid = call.get("session_id").and_then(|v| v.as_str()).unwrap_or("");
    assert_eq!(
        sid, "qq:group:424242",
        "宿主应当从钩子 payload 的 ident.session_id 取出会话 —— \
         空串会让执行部选不到任何平台（24 个动作全部 NoPlatform）"
    );
    assert_eq!(
        call.get("action").and_then(|v| v.as_str()),
        Some("message.send_text")
    );

    // 干净退出
    let _ = write_frame(&mut stdin, serde_json::json!({"type": "bye", "request_id": "b1"})).await;
    let _ = tokio::time::timeout(Duration::from_secs(3), child.wait()).await;
}

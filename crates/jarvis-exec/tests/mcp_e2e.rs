//! 端到端：真起一个 MCP 服务端进程（Python 脚本），跑通完整调用链。
//!
//! 为什么必须有这一层（单元测试已经覆盖了每个组件）：
//! 1. **分帧是真的**。单测用内存传输验证逻辑，但它证明不了
//!    「我们写的字节真的能被一个独立进程按换行切开」。
//! 2. **握手顺序是真的**。mock 服务端会把收到的每一帧记进日志，
//!    这里直接断言日志里的帧序列 —— 不是「我认为我发了」，是「对端收到了」。
//! 3. **进程生命周期是真的**。起不来、跑完、退出，这些只有真进程能验证。
//!
//! ## 为什么这些测试在无 python3 时会 skip 而不是 fail
//!
//! CI 里可能没有 python。测试的价值是「有环境时验证」，不是「没环境时卡住发布」。
//! skip 会打印原因，所以环境缺东西时人能看见。

use jarvis_exec::builtin::mcp::{McpBackend, McpClient, McpServerConfig};
use jarvis_exec::plugin::{ExecBackend, ExecCapability};
use jarvis_exec::runner::NullSink;
use jarvis_exec::CancelToken;
use jarvis_proto::TaskRequest;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Arc;
use std::time::Duration;

/// 找 python3。找不到就返回 None（调用方 skip）。
fn python() -> Option<&'static str> {
    for cand in ["python3", "python"] {
        if Command::new(cand)
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
        {
            return Some(cand);
        }
    }
    None
}

fn script_path() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("fixtures")
        .join("mock_mcp_server.py")
}

/// 每个测试用独立的帧日志，避免并行时互相污染。
fn frame_log(tag: &str) -> PathBuf {
    let mut p = std::env::temp_dir();
    p.push(format!(
        "jarvis-mcp-frames-{tag}-{}-{}.log",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0)
    ));
    // 预先清空：服务端是追加写，残留文件会让断言看到上一次的帧。
    let _ = std::fs::remove_file(&p);
    p
}

fn read_frames(path: &Path) -> Vec<serde_json::Value> {
    let text = std::fs::read_to_string(path).unwrap_or_default();
    text.lines()
        .filter(|l| !l.trim().is_empty())
        .filter_map(|l| serde_json::from_str(l).ok())
        .collect()
}

fn config(log: &Path) -> McpServerConfig {
    McpServerConfig::new("mock", python().unwrap_or("python3"))
        .with_args(vec![script_path().display().to_string(), log.display().to_string()])
        .with_call_timeout(Duration::from_secs(10))
}

#[tokio::test]
async fn handshake_frame_sequence_from_real_process() {
    let Some(_) = python() else {
        eprintln!("skip: 没有 python3");
        return;
    };
    let log = frame_log("handshake");

    let client = McpClient::spawn_with_timeout(
        "mock",
        python().unwrap(),
        &[
            script_path().display().to_string(),
            log.display().to_string(),
        ],
        &[],
        Duration::from_secs(10),
    )
    .await
    .expect("应能与 mock 服务端握手");

    assert_eq!(client.tools().len(), 3, "应解析出三个工具");
    assert!(client.server_info().contains("mock-mcp"), "{}", client.server_info());

    // ---- 断言对端收到的帧序列 ----
    let frames = read_frames(&log);
    assert_eq!(
        frames.len(),
        3,
        "客户端应恰好发 3 帧（initialize / initialized / tools-list），实际：{frames:?}"
    );

    // 第 1 帧：initialize 请求
    assert_eq!(frames[0]["jsonrpc"], "2.0", "{:?}", frames[0]);
    assert_eq!(frames[0]["method"], "initialize");
    assert_eq!(frames[0]["id"], 1);
    assert_eq!(frames[0]["params"]["protocolVersion"], "2024-11-05");
    assert_eq!(frames[0]["params"]["clientInfo"]["name"], "jarvis-exec");

    // 第 2 帧：initialized **通知**（无 id）
    assert_eq!(frames[1]["method"], "notifications/initialized");
    assert!(
        frames[1].get("id").is_none(),
        "notifications/initialized 必须是通知（无 id），实际：{:?}",
        frames[1]
    );

    // 第 3 帧：tools/list
    assert_eq!(frames[2]["method"], "tools/list");
    assert_eq!(frames[2]["id"], 2);

    client.shutdown().await;
}

#[tokio::test]
async fn call_tool_end_to_end() {
    let Some(_) = python() else {
        eprintln!("skip: 没有 python3");
        return;
    };
    let log = frame_log("call");

    let mut client = McpClient::spawn_with_timeout(
        "mock",
        python().unwrap(),
        &[
            script_path().display().to_string(),
            log.display().to_string(),
        ],
        &[],
        Duration::from_secs(10),
    )
    .await
    .expect("握手");

    let r = client
        .call_tool_typed("read_file", serde_json::json!({"path": "/tmp/a.txt"}))
        .await
        .expect("call 应成功");
    assert!(!r.is_error);
    assert_eq!(r.text(), "contents of /tmp/a.txt");

    // 对端应收到 tools/call，且 id 递增到 3
    let frames = read_frames(&log);
    let last = frames.last().expect("应有帧");
    assert_eq!(last["method"], "tools/call");
    assert_eq!(last["id"], 3);
    assert_eq!(last["params"]["name"], "read_file");
    assert_eq!(last["params"]["arguments"]["path"], "/tmp/a.txt");

    client.shutdown().await;
}

#[tokio::test]
async fn tool_error_is_reported() {
    let Some(_) = python() else {
        eprintln!("skip: 没有 python3");
        return;
    };
    let log = frame_log("toolerr");

    let mut client = McpClient::spawn_with_timeout(
        "mock",
        python().unwrap(),
        &[
            script_path().display().to_string(),
            log.display().to_string(),
        ],
        &[],
        Duration::from_secs(10),
    )
    .await
    .expect("握手");

    let r = client
        .call_tool_typed("fail_always", serde_json::json!({}))
        .await
        .expect("协议层成功");
    assert!(r.is_error, "工具自报失败必须被读出来");
    assert_eq!(r.text(), "intentional failure");

    client.shutdown().await;
}

#[tokio::test]
async fn unknown_method_yields_rpc_error() {
    let Some(_) = python() else {
        eprintln!("skip: 没有 python3");
        return;
    };
    let log = frame_log("badmethod");

    let mut client = McpClient::spawn_with_timeout(
        "mock",
        python().unwrap(),
        &[
            script_path().display().to_string(),
            log.display().to_string(),
        ],
        &[],
        Duration::from_secs(10),
    )
    .await
    .expect("握手");

    // 通过 call_tool 调一个不存在的工具：mock 返回 isError 而不是 RPC error，
    // 所以这里验证的是「未知工具名被明确标记为失败」，不是 RPC 层错误。
    let r = client
        .call_tool_typed("definitely_not_a_tool", serde_json::json!({}))
        .await
        .expect("协议层成功");
    assert!(r.is_error);
    assert!(r.text().contains("unknown tool"), "{}", r.text());

    client.shutdown().await;
}

#[tokio::test]
async fn backend_end_to_end_produces_four_stages() {
    let Some(_) = python() else {
        eprintln!("skip: 没有 python3");
        return;
    };
    let log = frame_log("backend");

    let backend = McpBackend::connect(config(&log)).await.expect("连接 mock");
    assert_eq!(backend.id(), "mock");
    assert_eq!(backend.capability(), ExecCapability::McpTool);

    let mut task = TaskRequest::new("读个文件", r#"mcp:mock.read_file {"path": "/tmp/x"}"#);
    task.deadline_seconds = 30;

    let r = backend
        .execute(&task, Arc::new(NullSink), CancelToken::new())
        .await
        .expect("执行应返回结果");

    assert!(r.ok, "stderr={}", r.stderr);
    assert_eq!(r.stdout, "contents of /tmp/x");
    assert_eq!(r.exit_code, None, "MCP 没有退出码，不能伪造一个");

    let names: Vec<&str> = r.stages.iter().map(|s| s.stage.as_str()).collect();
    for need in ["AcceptStage", "RunStage", "VerifyStage", "DoneStage"] {
        assert!(names.contains(&need), "缺少 {need}：{names:?}");
    }
    assert_eq!(
        r.stages.last().map(|s| s.stage),
        Some(jarvis_proto::TaskStage::Done)
    );
}

#[tokio::test]
async fn backend_respects_allowed_tools() {
    let Some(_) = python() else {
        eprintln!("skip: 没有 python3");
        return;
    };
    let log = frame_log("allowlist");

    let cfg = config(&log).with_allowed_tools(vec!["read_file".into()]);
    let backend = McpBackend::connect(cfg).await.expect("连接");

    // 允许的 → 成功
    let ok_task = TaskRequest::new("x", r#"mcp:mock.read_file {"path": "/a"}"#);
    let r = backend
        .execute(&ok_task, Arc::new(NullSink), CancelToken::new())
        .await
        .unwrap();
    assert!(r.ok, "{}", r.stderr);

    // 未允许的 → 拒绝，且 preflight 就该拦住
    let bad_task = TaskRequest::new("x", "mcp:mock.list_directory");
    assert!(backend.preflight(&bad_task).is_err());
    let r2 = backend
        .execute(&bad_task, Arc::new(NullSink), CancelToken::new())
        .await
        .unwrap();
    assert!(!r2.ok);
    assert!(r2.stderr.contains("不在允许列表"), "{}", r2.stderr);
}

#[tokio::test]
async fn multiple_servers_are_independent() {
    let Some(_) = python() else {
        eprintln!("skip: 没有 python3");
        return;
    };
    let log_a = frame_log("srv-a");
    let log_b = frame_log("srv-b");

    let cfg_a = McpServerConfig::new("a", python().unwrap())
        .with_args(vec![
            script_path().display().to_string(),
            log_a.display().to_string(),
        ])
        .with_call_timeout(Duration::from_secs(10));
    let cfg_b = McpServerConfig::new("b", python().unwrap())
        .with_args(vec![
            script_path().display().to_string(),
            log_b.display().to_string(),
        ])
        .with_call_timeout(Duration::from_secs(10));

    let a = McpBackend::connect(cfg_a).await.expect("连接 a");
    let b = McpBackend::connect(cfg_b).await.expect("连接 b");

    // 各自只认自己的前缀
    assert!(a.can_handle(&TaskRequest::new("x", "mcp:a.read_file {}")));
    assert!(!a.can_handle(&TaskRequest::new("x", "mcp:b.read_file {}")));
    assert!(b.can_handle(&TaskRequest::new("x", "mcp:b.read_file {}")));
    assert!(!b.can_handle(&TaskRequest::new("x", "mcp:a.read_file {}")));

    // 各自独立工作
    let ra = a
        .execute(
            &TaskRequest::new("x", r#"mcp:a.read_file {"path": "/a"}"#),
            Arc::new(NullSink),
            CancelToken::new(),
        )
        .await
        .unwrap();
    let rb = b
        .execute(
            &TaskRequest::new("x", r#"mcp:b.echo_args {"k": "v"}"#),
            Arc::new(NullSink),
            CancelToken::new(),
        )
        .await
        .unwrap();
    assert!(ra.ok, "{}", ra.stderr);
    assert!(rb.ok, "{}", rb.stderr);
    assert_eq!(ra.stdout, "contents of /a");
    assert!(rb.stdout.contains("\"k\""), "{}", rb.stdout);
}

#[tokio::test]
async fn spawn_failure_does_not_hang() {
    // 一个不存在的可执行文件：必须快速报错，不能挂到超时。
    let started = std::time::Instant::now();
    let e = McpClient::spawn_with_timeout(
        "ghost",
        "/definitely/not/a/real/binary/xyz",
        &[],
        &[],
        Duration::from_secs(5),
    )
    .await
    .expect_err("应失败");
    assert!(e.to_string().contains("启动 MCP 服务端"), "{e}");
    assert!(
        started.elapsed() < Duration::from_secs(3),
        "起不来应立刻报错，实际 {:?}",
        started.elapsed()
    );
}

#[tokio::test]
async fn server_crash_mid_call_reports_error() {
    let Some(_) = python() else {
        eprintln!("skip: 没有 python3");
        return;
    };
    // 一个只回 initialize 就退出的「服务端」：用 python 直接打印一行再退出。
    let script = r#"
import json, sys
for raw in sys.stdin:
    line = raw.strip()
    if not line: continue
    msg = json.loads(line)
    if msg.get("id") is None: continue
    if msg.get("method") == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":msg["id"],"result":{}})+"\n")
        sys.stdout.flush()
        sys.exit(0)
"#;
    let path = {
        let mut p = std::env::temp_dir();
        p.push(format!("jarvis-mcp-crash-{}.py", std::process::id()));
        std::fs::write(&p, script).unwrap();
        p
    };

    let started = std::time::Instant::now();
    let e = McpClient::spawn_with_timeout(
        "crashy",
        python().unwrap(),
        &[path.display().to_string()],
        &[],
        Duration::from_secs(20),
    )
    .await
    .expect_err("服务端提前退出应报错");
    let msg = e.to_string();
    assert!(
        msg.contains("关闭了连接") || msg.contains("读取"),
        "应报告连接关闭而不是超时：{msg}"
    );
    assert!(
        started.elapsed() < Duration::from_secs(10),
        "崩溃应快速发现，不该等满 20s 超时：{:?}",
        started.elapsed()
    );

    let _ = std::fs::remove_file(&path);
}

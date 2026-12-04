//! MCP 客户端：与一个 MCP 服务端进程（或任何实现同样分帧的通道）通信。
//!
//! ## 握手顺序是硬契约
//!
//! ```text
//! 1. → initialize（请求，带 id）
//! 2. ← initialize 响应
//! 3. → notifications/initialized（通知，**无 id**）
//! 4. → tools/list（请求）
//! 5. ← tools/list 响应
//! ```
//!
//! 为什么不能省第 3 步：服务端在收到 `initialized` 之前**不认为握手完成**，
//! 有些实现会拒绝后续所有请求，有些会静默挂起 —— 后者最难查，
//! 表现为「tools/list 发出去后永远没有响应」。
//!
//! 为什么不能把第 3 步做成请求：它一旦带 `id`，服务端会回一条响应，
//! 那条响应会被我们的读取端当成「下一个请求的结果」，从此 id 全部错位。
//!
//! ## 为什么要一个 `Transport` 抽象
//!
//! 真实链路是子进程管道，但测试需要「可断言的假服务端」：要能逐帧检查
//! 我们到底发了什么、顺序对不对、有没有多发一个 id。
//! 用真进程做这件事只能靠抓包或读日志，脆弱且慢。
//! `Transport` 让测试直接看见字节流。

use super::framing;
use super::protocol::{
    CallToolResult, InitializeResult, ListToolsResult, McpTool, Notification, Request, Response,
    RpcError,
};
use crate::kernel::error::{ExecError, Result};
use async_trait::async_trait;
use serde_json::Value;
use std::process::Stdio;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin, ChildStdout};

/// 单次请求的默认等待上限。
///
/// 20 秒的依据：MCP 工具里最慢的常见操作是网络抓取 / 大文件读，
/// 正常都在这个量级内。超时后不能直接放弃 —— 见 [`McpClient::call`] 里的
/// 「超时即废弃」说明。
pub const DEFAULT_CALL_TIMEOUT: Duration = Duration::from_secs(20);

// ---------------------------------------------------------------------------
// 传输层
// ---------------------------------------------------------------------------

/// 一条能收发「一行一条消息」的双向通道。
#[async_trait]
pub trait Transport: Send + Sync {
    /// 发一条已编码的行（**已含结尾换行**）。
    async fn send(&mut self, line: &str) -> Result<()>;

    /// 收一行。`Ok(None)` 表示对端关闭（EOF）。
    async fn recv(&mut self) -> Result<Option<String>>;

    /// 尽力关闭（子进程要 kill + reap）。
    async fn shutdown(&mut self);
}

/// 子进程 stdio 传输。
pub struct StdioTransport {
    child: Child,
    stdin: ChildStdin,
    stdout: BufReader<ChildStdout>,
}

impl std::fmt::Debug for StdioTransport {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("StdioTransport")
            .field("pid", &self.child.id())
            .finish_non_exhaustive()
    }
}

#[async_trait]
impl Transport for StdioTransport {
    async fn send(&mut self, line: &str) -> Result<()> {
        self.stdin.write_all(line.as_bytes()).await.map_err(|e| {
            ExecError::Io(std::io::Error::new(
                e.kind(),
                format!("向 MCP 服务端写消息失败：{e}"),
            ))
        })?;
        // 逐条 flush：服务端多半是「读到一行就处理」，
        // 攒着不 flush 会让握手在双方互等中卡死。
        self.stdin.flush().await?;
        Ok(())
    }

    async fn recv(&mut self) -> Result<Option<String>> {
        let mut buf = String::new();
        let n = self.stdout.read_line(&mut buf).await?;
        if n == 0 {
            return Ok(None);
        }
        Ok(Some(buf))
    }

    async fn shutdown(&mut self) {
        // stdin 先关：多数服务端看到 stdin EOF 会自行退出，这是最干净的收尾。
        // 不能只 drop —— 有些服务端会一直等。
        let _ = self.stdin.shutdown().await;
        // 给 2 秒自行退出，然后强杀。只 kill 不 wait 会留僵尸。
        match tokio::time::timeout(Duration::from_secs(2), self.child.wait()).await {
            Ok(_) => {}
            Err(_) => {
                tracing::debug!("MCP 服务端未按时退出，强制终止");
                let _ = self.child.kill().await;
                let _ = self.child.wait().await;
            }
        }
    }
}

// ---------------------------------------------------------------------------
// 客户端
// ---------------------------------------------------------------------------

/// 已握手的 MCP 客户端。
pub struct McpClient {
    transport: Box<dyn Transport>,
    /// 服务端名（配置里的 `name`）。
    server_name: String,
    /// 下一个请求 id。从 1 开始（0 常被实现当成「未设置」）。
    next_id: AtomicU64,
    /// 服务端声明的工具（握手时填充）。
    tools: Vec<McpTool>,
    /// `initialize` 响应里的服务端自报身份，仅用于日志。
    server_info: String,
    /// 单次请求等待上限。
    call_timeout: Duration,
}

impl std::fmt::Debug for McpClient {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("McpClient")
            .field("server", &self.server_name)
            .field("tools", &self.tools.len())
            .field("server_info", &self.server_info)
            .finish_non_exhaustive()
    }
}

impl McpClient {
    /// 起服务端进程并完成握手。
    ///
    /// 环境变量策略：**继承父进程环境**，再用 `env` 覆盖。
    /// 为什么不像 local 沙箱那样 `env_clear` + 白名单：
    /// MCP 服务端大多是 `npx` / `uvx` / `node`，没有 PATH / HOME / npm 配置
    /// 根本起不来。这里的信任模型也不同 —— 服务端命令来自运维配置，
    /// 不是 LLM 生成的；而 `env` 里显式写的 token 正是「授权给它用」的意思。
    pub async fn spawn(
        server_name: &str,
        command: &str,
        args: &[String],
        env: &[(String, String)],
    ) -> Result<Self> {
        Self::spawn_with_timeout(server_name, command, args, env, DEFAULT_CALL_TIMEOUT).await
    }

    pub async fn spawn_with_timeout(
        server_name: &str,
        command: &str,
        args: &[String],
        env: &[(String, String)],
        call_timeout: Duration,
    ) -> Result<Self> {
        let mut cmd = tokio::process::Command::new(command);
        cmd.args(args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            // stderr 继承：MCP 服务端的诊断信息（尤其是 npx 下载失败）
            // 全在 stderr 上。吞掉它会让「起不来」变成无信息的超时。
            .stderr(Stdio::inherit())
            .kill_on_drop(true);
        for (k, v) in env {
            cmd.env(k, v);
        }

        let mut child = cmd.spawn().map_err(|e| {
            ExecError::Spawn(format!("启动 MCP 服务端 `{command}` 失败：{e}"))
        })?;
        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| ExecError::Spawn("MCP 服务端 stdin 不可用".into()))?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| ExecError::Spawn("MCP 服务端 stdout 不可用".into()))?;

        let transport = StdioTransport {
            child,
            stdin,
            stdout: BufReader::new(stdout),
        };
        Self::handshake(server_name, Box::new(transport), call_timeout).await
    }

    /// 用任意传输构造并握手（测试用）。
    pub async fn handshake(
        server_name: &str,
        transport: Box<dyn Transport>,
        call_timeout: Duration,
    ) -> Result<Self> {
        let mut client = Self {
            transport,
            server_name: server_name.to_string(),
            next_id: AtomicU64::new(1),
            tools: Vec::new(),
            server_info: String::new(),
            call_timeout,
        };
        client.do_handshake().await?;
        Ok(client)
    }

    async fn do_handshake(&mut self) -> Result<()> {
        // 1+2. initialize 请求 → 响应
        let id = self.take_id();
        let req = Request::initialize(id);
        let result = self.request(id, &req, "initialize").await?;
        let init: InitializeResult = serde_json::from_value(result.clone()).unwrap_or_default();
        self.server_info = init
            .server_info
            .as_ref()
            .map(|s| format!("{} {}", s.name, s.version).trim().to_string())
            .unwrap_or_default();
        if !init.protocol_version.is_empty() && init.protocol_version != super::protocol::PROTOCOL_VERSION
        {
            // 不报错：协议版本是「我们请求的」，服务端可以回它支持的版本。
            // 版本不一致时行为差异由具体方法决定，强行拒绝会让本来能用的服务端不可用。
            tracing::warn!(
                server = %self.server_name,
                ours = super::protocol::PROTOCOL_VERSION,
                theirs = %init.protocol_version,
                "MCP 协议版本与服务端声明不一致，继续使用"
            );
        }
        tracing::debug!(
            server = %self.server_name,
            info = %self.server_info,
            "MCP initialize 完成"
        );

        // 3. 通知（无 id）—— 不能省，也不能做成请求。
        let note = Notification::initialized();
        self.send_value(&note, "notifications/initialized").await?;

        // 4+5. tools/list
        let id = self.take_id();
        let req = Request::tools_list(id);
        let result = self.request(id, &req, "tools/list").await?;
        let listed: ListToolsResult = serde_json::from_value(result).map_err(|e| {
            ExecError::Protocol(format!(
                "MCP 服务端 `{}` 的 tools/list 结果格式异常：{e}",
                self.server_name
            ))
        })?;
        tracing::info!(
            server = %self.server_name,
            tools = listed.tools.len(),
            "MCP 握手完成"
        );
        self.tools = listed.tools;
        Ok(())
    }

    fn take_id(&self) -> u64 {
        self.next_id.fetch_add(1, Ordering::SeqCst)
    }

    async fn send_value<T: serde::Serialize>(&mut self, v: &T, what: &str) -> Result<()> {
        let line = framing::encode_line(v)?;
        self.transport.send(&line).await.map_err(|e| {
            ExecError::Protocol(format!("向 MCP 服务端发送 {what} 失败：{e}"))
        })
    }

    /// 发请求并等它的响应。
    ///
    /// ## 为什么跳过不相干的 id
    ///
    /// 服务端可能在任意时刻推送**通知**（无 id），或在我们已放弃的旧请求上
    /// 迟到地回一条响应。遇到就跳过并记 debug 日志，比直接报错健壮：
    /// 报错会让一次偶发的迟到响应永久废掉这个服务端连接。
    ///
    /// ## 超时后的处理：整个客户端作废
    ///
    /// 这里**不重试**。原因是 MCP 是严格顺序的 request/response：
    /// 一旦超时，那条响应的 id 仍然未知，之后到达的任何响应都可能属于它。
    /// 继续用它配对后续请求，会把 A 的结果当成 B 的 —— 数据错位比报错危险得多。
    /// 超时错误原样上抛，让调用方（后端）重建客户端。
    async fn request(
        &mut self,
        id: u64,
        req: &Request,
        what: &str,
    ) -> Result<Value> {
        self.send_value(req, what).await?;

        loop {
            let line = match tokio::time::timeout(self.call_timeout, self.transport.recv()).await {
                Ok(Ok(Some(l))) => l,
                Ok(Ok(None)) => {
                    return Err(ExecError::Protocol(format!(
                        "MCP 服务端 `{}` 在等待 {what} 响应时关闭了连接（进程可能已崩溃）",
                        self.server_name
                    )))
                }
                Ok(Err(e)) => {
                    return Err(ExecError::Protocol(format!(
                        "从 MCP 服务端 `{}` 读取 {what} 响应失败：{e}",
                        self.server_name
                    )))
                }
                Err(_) => {
                    return Err(ExecError::Protocol(format!(
                        "等待 MCP 服务端 `{}` 的 {what} 响应超时（{}ms）；\
                         该连接已不可信，需重建",
                        self.server_name,
                        self.call_timeout.as_millis()
                    )))
                }
            };

            if framing::is_blank(&line) {
                continue;
            }

            // 先当响应解；不是响应（比如服务端发来通知）就跳过。
            let parsed: Value = match framing::decode_line(&line) {
                Ok(v) => v,
                Err(e) => {
                    return Err(ExecError::Protocol(format!(
                        "MCP 服务端 `{}` 发来无法解析的消息：{e}",
                        self.server_name
                    )))
                }
            };

            // 通知：有 method 没有 id。
            if parsed.get("method").is_some() && parsed.get("id").is_none() {
                tracing::debug!(
                    server = %self.server_name,
                    method = %parsed.get("method").and_then(|m| m.as_str()).unwrap_or("?"),
                    "忽略 MCP 服务端通知"
                );
                continue;
            }

            let resp: Response = serde_json::from_value(parsed).map_err(|e| {
                ExecError::Protocol(format!(
                    "MCP 服务端 `{}` 的响应形状异常：{e}",
                    self.server_name
                ))
            })?;

            if resp.id != Some(id) {
                tracing::debug!(
                    server = %self.server_name,
                    expected = id,
                    got = ?resp.id,
                    "跳过不属于当前请求的响应"
                );
                continue;
            }

            return resp.into_result(what).map_err(|e: RpcError| {
                ExecError::Protocol(format!(
                    "MCP 服务端 `{}` 的 {what} 返回错误：{e}",
                    self.server_name
                ))
            });
        }
    }

    /// 服务端声明的工具。
    pub fn tools(&self) -> &[McpTool] {
        &self.tools
    }

    pub fn server_name(&self) -> &str {
        &self.server_name
    }

    pub fn server_info(&self) -> &str {
        &self.server_info
    }

    /// 调一个工具，返回原始 JSON 结果。
    pub async fn call_tool(&mut self, name: &str, args: Value) -> Result<Value> {
        let id = self.take_id();
        let req = Request::tools_call(id, name, args);
        self.request(id, &req, &format!("tools/call({name})")).await
    }

    /// 调一个工具并把结果解成结构化内容。
    ///
    /// 这是执行后端真正想要的形态：`isError` / 文本块都解析好了。
    pub async fn call_tool_typed(&mut self, name: &str, args: Value) -> Result<CallToolResult> {
        let raw = self.call_tool(name, args).await?;
        serde_json::from_value(raw).map_err(|e| {
            ExecError::Protocol(format!(
                "MCP 工具 `{name}` 的返回内容不符合 tools/call 规范：{e}"
            ))
        })
    }

    /// 重新列工具（服务端工具集可能在运行中变化）。
    pub async fn list_tools(&mut self) -> Result<Vec<McpTool>> {
        let id = self.take_id();
        let req = Request::tools_list(id);
        let result = self.request(id, &req, "tools/list").await?;
        let listed: ListToolsResult = serde_json::from_value(result)
            .map_err(|e| ExecError::Protocol(format!("tools/list 结果格式异常：{e}")))?;
        self.tools = listed.tools.clone();
        Ok(listed.tools)
    }

    /// 主动关闭（kill 子进程）。
    pub async fn shutdown(mut self) {
        self.transport.shutdown().await;
    }
}

// ---------------------------------------------------------------------------
// 测试用内存传输
// ---------------------------------------------------------------------------

/// 记录所有出站消息、按脚本回放的假传输。
///
/// 放在 `#[cfg(test)]` 之外（但 `pub(crate)`）是为了让 `mcp/mod.rs` 的测试
/// 也能用它 —— 一个 mock 服务端要同时被客户端测试和后端测试使用。
#[cfg(test)]
pub(crate) mod mock {
    use super::*;
    use std::collections::VecDeque;
    use std::sync::{Arc, Mutex};

    /// 假传输：出站消息记进 `sent`，入站从 `inbox` 取。
    pub struct MockTransport {
        pub sent: Arc<Mutex<Vec<String>>>,
        pub inbox: VecDeque<String>,
        /// 取完 inbox 时返回 EOF 还是挂起。
        pub eof_when_empty: bool,
    }

    impl MockTransport {
        pub fn new(inbox: Vec<String>) -> Self {
            Self {
                sent: Arc::new(Mutex::new(Vec::new())),
                inbox: inbox.into(),
                eof_when_empty: true,
            }
        }

        /// 永远不返回（模拟服务端挂起）。
        pub fn hanging() -> Self {
            Self {
                sent: Arc::new(Mutex::new(Vec::new())),
                inbox: VecDeque::new(),
                eof_when_empty: false,
            }
        }

        pub fn sent_handle(&self) -> Arc<Mutex<Vec<String>>> {
            Arc::clone(&self.sent)
        }
    }

    #[async_trait]
    impl Transport for MockTransport {
        async fn send(&mut self, line: &str) -> Result<()> {
            self.sent.lock().unwrap().push(line.to_string());
            Ok(())
        }

        async fn recv(&mut self) -> Result<Option<String>> {
            if let Some(l) = self.inbox.pop_front() {
                return Ok(Some(l));
            }
            if self.eof_when_empty {
                return Ok(None);
            }
            // 挂起：永不完成。
            std::future::pending::<()>().await;
            unreachable!()
        }

        async fn shutdown(&mut self) {}
    }

    /// 便捷：把 JSON 值封成一行。
    pub fn line(v: serde_json::Value) -> String {
        format!("{v}\n")
    }
}

#[cfg(test)]
mod tests {
    use super::mock::{line, MockTransport};
    use std::sync::Arc;
    use super::*;
    use serde_json::json;

    fn handshake_replies() -> Vec<String> {
        vec![
            line(json!({"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2024-11-05","serverInfo":{"name":"fs","version":"1.0"}}})),
            line(json!({"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"read_file","description":"读文件"}]}})),
        ]
    }

    async fn client_with(replies: Vec<String>) -> (McpClient, Arc<std::sync::Mutex<Vec<String>>>) {
        let t = MockTransport::new(replies);
        let sent = t.sent_handle();
        let c = McpClient::handshake("filesystem", Box::new(t), Duration::from_secs(2))
            .await
            .expect("握手应成功");
        (c, sent)
    }

    #[tokio::test]
    async fn handshake_frame_sequence_is_exact() {
        let (c, sent) = client_with(handshake_replies()).await;
        let frames = sent.lock().unwrap().clone();
        assert_eq!(frames.len(), 3, "应恰好发 3 帧：{frames:?}");

        // 1. initialize（请求，有 id）
        let f0: Value = serde_json::from_str(frames[0].trim()).unwrap();
        assert_eq!(f0["jsonrpc"], "2.0");
        assert_eq!(f0["method"], "initialize");
        assert_eq!(f0["id"], 1);
        assert_eq!(f0["params"]["protocolVersion"], "2024-11-05");
        assert_eq!(f0["params"]["clientInfo"]["name"], "jarvis-exec");

        // 2. initialized（通知，**无 id**）
        let f1: Value = serde_json::from_str(frames[1].trim()).unwrap();
        assert_eq!(f1["method"], "notifications/initialized");
        assert!(f1.get("id").is_none(), "通知不能带 id：{f1}");

        // 3. tools/list（请求）
        let f2: Value = serde_json::from_str(frames[2].trim()).unwrap();
        assert_eq!(f2["method"], "tools/list");
        assert_eq!(f2["id"], 2);

        assert_eq!(c.tools().len(), 1);
        assert_eq!(c.tools()[0].name, "read_file");
        assert!(c.server_info().contains("fs"), "{}", c.server_info());
    }

    #[tokio::test]
    async fn tools_list_parses_multiple() {
        let replies = vec![
            line(json!({"jsonrpc":"2.0","id":1,"result":{}})),
            line(json!({"jsonrpc":"2.0","id":2,"result":{"tools":[
                {"name":"a","description":"A","inputSchema":{"type":"object"}},
                {"name":"b"}
            ]}})),
        ];
        let (c, _) = client_with(replies).await;
        assert_eq!(c.tools().len(), 2);
        assert_eq!(c.tools()[1].name, "b");
        assert_eq!(c.tools()[1].description, "");
    }

    #[tokio::test]
    async fn call_tool_success() {
        let mut replies = handshake_replies();
        replies.push(line(json!({"jsonrpc":"2.0","id":3,"result":{
            "content":[{"type":"text","text":"file contents"}]
        }})));
        let (mut c, sent) = client_with(replies).await;
        let r = c
            .call_tool("read_file", json!({"path": "/tmp/a.txt"}))
            .await
            .unwrap();
        assert_eq!(r["content"][0]["text"], "file contents");

        let frames = sent.lock().unwrap().clone();
        let last: Value = serde_json::from_str(frames.last().unwrap().trim()).unwrap();
        assert_eq!(last["method"], "tools/call");
        assert_eq!(last["id"], 3);
        assert_eq!(last["params"]["name"], "read_file");
        assert_eq!(last["params"]["arguments"]["path"], "/tmp/a.txt");
    }

    #[tokio::test]
    async fn call_tool_typed_extracts_text() {
        let mut replies = handshake_replies();
        replies.push(line(json!({"jsonrpc":"2.0","id":3,"result":{
            "content":[{"type":"text","text":"l1"},{"type":"text","text":"l2"}]
        }})));
        let (mut c, _) = client_with(replies).await;
        let r = c.call_tool_typed("x", json!({})).await.unwrap();
        assert_eq!(r.text(), "l1\nl2");
        assert!(!r.is_error);
    }

    #[tokio::test]
    async fn server_error_is_propagated() {
        let mut replies = handshake_replies();
        replies.push(line(json!({"jsonrpc":"2.0","id":3,"error":{"code":-32602,"message":"bad params"}})));
        let (mut c, _) = client_with(replies).await;
        let e = c.call_tool("x", json!({})).await.unwrap_err();
        let s = e.to_string();
        assert!(s.contains("bad params"), "{s}");
        assert!(s.contains("-32602"), "{s}");
    }

    #[tokio::test]
    async fn handshake_error_is_propagated() {
        let replies = vec![line(
            json!({"jsonrpc":"2.0","id":1,"error":{"code":-32600,"message":"unsupported version"}}),
        )];
        let t = MockTransport::new(replies);
        let e = McpClient::handshake("s", Box::new(t), Duration::from_secs(1))
            .await
            .unwrap_err();
        assert!(e.to_string().contains("unsupported version"), "{e}");
    }

    #[tokio::test]
    async fn process_crash_reports_eof_not_hang() {
        // 只回 initialize 就 EOF（服务端崩溃）
        let replies = vec![line(json!({"jsonrpc":"2.0","id":1,"result":{}}))];
        let t = MockTransport::new(replies);
        let started = std::time::Instant::now();
        let e = McpClient::handshake("crashy", Box::new(t), Duration::from_secs(5))
            .await
            .unwrap_err();
        assert!(
            e.to_string().contains("关闭了连接"),
            "应明确报告连接关闭而不是超时：{e}"
        );
        assert!(
            started.elapsed() < Duration::from_secs(3),
            "EOF 应立刻返回，不该等满超时"
        );
    }

    #[tokio::test]
    async fn hanging_server_times_out() {
        let t = MockTransport::hanging();
        let started = std::time::Instant::now();
        let e = McpClient::handshake("hang", Box::new(t), Duration::from_millis(150))
            .await
            .unwrap_err();
        assert!(e.to_string().contains("超时"), "{e}");
        assert!(started.elapsed() < Duration::from_secs(3));
    }

    #[tokio::test]
    async fn skips_notifications_while_waiting() {
        let replies = vec![
            // 握手前先来一条服务端通知
            line(json!({"jsonrpc":"2.0","method":"notifications/progress","params":{}})),
            line(json!({"jsonrpc":"2.0","id":1,"result":{}})),
            line(json!({"jsonrpc":"2.0","method":"notifications/message"})),
            line(json!({"jsonrpc":"2.0","id":2,"result":{"tools":[]}})),
        ];
        let (c, _) = client_with(replies).await;
        assert!(c.tools().is_empty());
    }

    #[tokio::test]
    async fn skips_wrong_id_response() {
        let replies = vec![
            // 先来一条 id=99 的迟到响应
            line(json!({"jsonrpc":"2.0","id":99,"result":{"ghost":true}})),
            line(json!({"jsonrpc":"2.0","id":1,"result":{}})),
            line(json!({"jsonrpc":"2.0","id":2,"result":{"tools":[]}})),
        ];
        let (c, _) = client_with(replies).await;
        assert!(c.tools().is_empty());
    }

    #[tokio::test]
    async fn skips_blank_lines() {
        let replies = vec![
            "\n".to_string(),
            "   \n".to_string(),
            line(json!({"jsonrpc":"2.0","id":1,"result":{}})),
            line(json!({"jsonrpc":"2.0","id":2,"result":{"tools":[]}})),
        ];
        let (c, _) = client_with(replies).await;
        assert!(c.tools().is_empty());
    }

    #[tokio::test]
    async fn malformed_json_is_reported() {
        let replies = vec!["{not json}\n".to_string()];
        let t = MockTransport::new(replies);
        let e = McpClient::handshake("bad", Box::new(t), Duration::from_secs(1))
            .await
            .unwrap_err();
        assert!(e.to_string().contains("无法解析"), "{e}");
    }

    #[tokio::test]
    async fn ids_increase_monotonically() {
        let mut replies = handshake_replies();
        replies.push(line(json!({"jsonrpc":"2.0","id":3,"result":{"content":[]}})));
        replies.push(line(json!({"jsonrpc":"2.0","id":4,"result":{"content":[]}})));
        let (mut c, sent) = client_with(replies).await;
        c.call_tool("a", json!({})).await.unwrap();
        c.call_tool("b", json!({})).await.unwrap();
        let ids: Vec<u64> = sent
            .lock()
            .unwrap()
            .iter()
            .filter_map(|l| serde_json::from_str::<Value>(l.trim()).ok())
            .filter_map(|v| v.get("id").and_then(|i| i.as_u64()))
            .collect();
        assert_eq!(ids, vec![1, 2, 3, 4], "id 必须连续递增：{ids:?}");
    }

    #[tokio::test]
    async fn list_tools_refresh() {
        let mut replies = handshake_replies();
        replies.push(line(json!({"jsonrpc":"2.0","id":3,"result":{"tools":[{"name":"new1"},{"name":"new2"}]}})));
        let (mut c, _) = client_with(replies).await;
        assert_eq!(c.tools().len(), 1);
        let tools = c.list_tools().await.unwrap();
        assert_eq!(tools.len(), 2);
        assert_eq!(c.tools().len(), 2, "刷新后内部缓存也应更新");
    }
}

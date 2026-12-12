//! 连适配器的传输：`POST /v1/adapter/{id}/action`。
//!
//! # 为什么不复用 mcp 的 JSON-RPC 客户端
//!
//! MCP 是**长连接 + 双向 JSON-RPC**（服务端可以主动发通知，请求 id 在一个
//! 会话里递增）。适配器的 action 端点是**一次性 HTTP 请求**：一问一答，
//! 没有会话状态，没有通知。硬套 JSON-RPC 会为了「协议统一」而引入一套
//! 用不上的状态机。
//!
//! # 为什么不用 reqwest
//!
//! `jarvis-exec` 目前没有 HTTP 客户端依赖。为一个 POST 拉一棵 reqwest 的
//! 依赖树（连同 TLS）会让执行部的编译时间与二进制体积都涨一截，而适配器
//! 端点**永远在回环或内网**（与执行部同机部署，见 PLATFORM-ACTIONS-DESIGN
//! 的部署形态）。所以这里手写一个最小的 HTTP/1.1 客户端：
//!
//! - 只支持 `http://`（不支持 TLS —— 见上）；
//! - 只发一个 POST，读一个响应；
//! - 强制 `Connection: close`，读完 body 就关连接（不需要 keep-alive 状态机）。
//!
//! # 手写 HTTP 的边界（明确写出来，避免有人以为它通用）
//!
//! - **不支持 chunked 响应**：会明确报错。适配器框架是自家代码，固定发
//!   `Content-Length`；真遇到 chunked 时给出可读错误，比静默解析错好。
//! - **不支持重定向**：3xx 报错。
//! - **不校验证书**：没有 TLS。
//! - **不做重试**：重试语义属于业务（发消息重试会造成重复消息），交给上层。

use std::sync::Arc;
use std::time::Duration;

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;

/// 一次动作调用的超时。发消息不该慢，但平台侧可能排队，给 15 秒。
pub const DEFAULT_ACTION_TIMEOUT: Duration = Duration::from_secs(15);

/// 响应体上限。适配器返回的 `result` 是元信息（message_id 之类），
/// 1 MiB 已经很宽松；超过说明对端发错了东西。
pub const MAX_RESPONSE_BYTES: usize = 1024 * 1024;

/// 客户端故障。**每一种都带可读文本**，会进 `PlatformResult.error`。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ClientError {
    /// URL 不合法（非 http / 没有 host / 没有端口）。
    BadUrl { url: String, reason: String },
    /// 连不上（DNS / 拒绝 / 超时）。
    Connect { url: String, reason: String },
    /// 写请求或读响应时出错。
    Io { url: String, reason: String },
    /// 响应不是合法 HTTP/1.1。
    BadResponse { url: String, reason: String },
    /// 对端回了非 2xx。
    Status { status: u16, body: String },
    /// 响应体不是 JSON 对象，或缺 `ok` 字段。
    BadBody { reason: String, body: String },
    /// 超时。
    Timeout { url: String, millis: u64 },
}

impl std::fmt::Display for ClientError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ClientError::BadUrl { url, reason } => {
                write!(f, "适配器地址不合法 {url:?}: {reason}")
            }
            ClientError::Connect { url, reason } => {
                write!(f, "连不上适配器 {url}: {reason}")
            }
            ClientError::Io { url, reason } => write!(f, "与适配器 {url} 通信失败: {reason}"),
            ClientError::BadResponse { url, reason } => {
                write!(f, "适配器 {url} 的响应不是合法 HTTP: {reason}")
            }
            ClientError::Status { status, body } => {
                write!(f, "适配器返回 HTTP {status}: {}", truncate(body, 300))
            }
            ClientError::BadBody { reason, body } => {
                write!(f, "适配器响应的 JSON 不合法: {reason}（原文: {}）", truncate(body, 300))
            }
            ClientError::Timeout { url, millis } => {
                write!(f, "调用适配器 {url} 超时（{millis}ms）")
            }
        }
    }
}

impl std::error::Error for ClientError {}

fn truncate(s: &str, n: usize) -> String {
    if s.chars().count() <= n {
        return s.to_string();
    }
    let head: String = s.chars().take(n).collect();
    format!("{head}…")
}

/// 解析出来的 `http://host:port/path`。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HttpTarget {
    pub host: String,
    pub port: u16,
    /// 已带前导 `/` 的路径 + 查询串。
    pub path: String,
}

/// 解析 http URL。**只认 `http://`**（理由见模块头）。
pub fn parse_http_url(url: &str) -> Result<HttpTarget, ClientError> {
    let bad = |reason: &str| ClientError::BadUrl {
        url: url.to_string(),
        reason: reason.to_string(),
    };

    let rest = url
        .strip_prefix("http://")
        .ok_or_else(|| bad("只支持 http://（适配器与执行部同机，不需要 TLS）"))?;

    // 去掉 fragment（它不会被发到服务端）与 userinfo（不支持）。
    let rest = rest.split('#').next().unwrap_or(rest);
    if let Some(at) = rest.find('@') {
        // 只在 authority 段里找 —— 路径里的 @ 是合法的。
        let slash = rest.find('/').unwrap_or(rest.len());
        if at < slash {
            return Err(bad("不支持 URL 里的 userinfo（user:pass@host）"));
        }
    }

    let (authority, path) = match rest.find('/') {
        Some(i) => (&rest[..i], &rest[i..]),
        None => (rest, "/"),
    };
    if authority.is_empty() {
        return Err(bad("缺少主机名"));
    }

    // IPv6 字面量：[::1]:8080
    let (host, port_str) = if let Some(stripped) = authority.strip_prefix('[') {
        let close = stripped.find(']').ok_or_else(|| bad("IPv6 地址缺少 `]`"))?;
        let host = &stripped[..close];
        let after = &stripped[close + 1..];
        let port = after.strip_prefix(':');
        (host.to_string(), port)
    } else {
        match authority.rsplit_once(':') {
            Some((h, p)) => (h.to_string(), Some(p)),
            None => (authority.to_string(), None),
        }
    };

    if host.is_empty() {
        return Err(bad("缺少主机名"));
    }
    let port = match port_str {
        Some(p) => {
            if p.is_empty() {
                return Err(bad("端口为空（写成 `host:` 了？）"));
            }
            p.parse::<u16>()
                .map_err(|_| bad(&format!("端口 {p:?} 不是 0..65535")))?
        }
        None => 80,
    };
    if port == 0 {
        return Err(bad("端口不能是 0"));
    }

    let path = if path.is_empty() || path.starts_with('?') {
        format!("/{path}")
    } else {
        path.to_string()
    };

    Ok(HttpTarget { host, port, path })
}

/// 一次 HTTP 响应的原料。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RawResponse {
    pub status: u16,
    pub body: String,
}

/// 发一个 POST（`application/json`），返回状态码与正文。
///
/// # 为什么把整段 HTTP 手写在这里
///
/// 见模块头。核心就三件事：拼请求、读状态行与头、按 `Content-Length`
/// 读 body。任何一件做错都会表现成「响应解析不了」，所以每一步都单独报错。
pub async fn post_json(
    url: &str,
    payload: &serde_json::Value,
    timeout: Duration,
) -> Result<RawResponse, ClientError> {
    let target = parse_http_url(url)?;
    let body_bytes = serde_json::to_vec(payload).map_err(|e| ClientError::Io {
        url: url.to_string(),
        reason: format!("请求体序列化失败: {e}"),
    })?;

    let host_header = if target.port == 80 {
        target.host.clone()
    } else {
        format!("{}:{}", target.host, target.port)
    };

    let request = format!(
        "POST {} HTTP/1.1\r\n\
         Host: {}\r\n\
         User-Agent: jarvis-exec/adapter\r\n\
         Content-Type: application/json\r\n\
         Content-Length: {}\r\n\
         Accept: application/json\r\n\
         Connection: close\r\n\
         \r\n",
        target.path,
        host_header,
        body_bytes.len()
    );

    let addr = format!("{}:{}", target.host, target.port);
    let fut = async {
        let mut stream = TcpStream::connect(&addr).await.map_err(|e| ClientError::Connect {
            url: url.to_string(),
            reason: e.to_string(),
        })?;

        // 头与 body 分两次写：body 是字节（含中文的 JSON 也是合法 UTF-8 字节，
        // 但 Content-Length 按字节算，不能和 format! 一起拼成 String）。
        stream
            .write_all(request.as_bytes())
            .await
            .map_err(|e| ClientError::Io {
                url: url.to_string(),
                reason: format!("写请求头失败: {e}"),
            })?;
        stream
            .write_all(&body_bytes)
            .await
            .map_err(|e| ClientError::Io {
                url: url.to_string(),
                reason: format!("写请求体失败: {e}"),
            })?;
        stream.flush().await.map_err(|e| ClientError::Io {
            url: url.to_string(),
            reason: format!("flush 失败: {e}"),
        })?;

        let mut buf: Vec<u8> = Vec::with_capacity(4096);
        let mut chunk = [0u8; 8192];
        loop {
            let n = stream.read(&mut chunk).await.map_err(|e| ClientError::Io {
                url: url.to_string(),
                reason: format!("读响应失败: {e}"),
            })?;
            if n == 0 {
                break;
            }
            buf.extend_from_slice(&chunk[..n]);
            if buf.len() > MAX_RESPONSE_BYTES {
                return Err(ClientError::BadResponse {
                    url: url.to_string(),
                    reason: format!("响应超过 {MAX_RESPONSE_BYTES} 字节上限"),
                });
            }
        }
        parse_response(url, &buf)
    };

    match tokio::time::timeout(timeout, fut).await {
        Ok(r) => r,
        Err(_) => Err(ClientError::Timeout {
            url: url.to_string(),
            millis: timeout.as_millis() as u64,
        }),
    }
}

/// 解析一段完整的 HTTP/1.1 响应字节。
pub fn parse_response(url: &str, raw: &[u8]) -> Result<RawResponse, ClientError> {
    let bad = |reason: String| ClientError::BadResponse {
        url: url.to_string(),
        reason,
    };

    // 头与 body 的分界是 \r\n\r\n（也容忍纯 \n\n，某些手写服务端会这样）。
    let (head_bytes, body_bytes) = if let Some(i) = find_subslice(raw, b"\r\n\r\n") {
        (&raw[..i], &raw[i + 4..])
    } else if let Some(i) = find_subslice(raw, b"\n\n") {
        (&raw[..i], &raw[i + 2..])
    } else {
        return Err(bad("找不到头与 body 的分界（响应被截断？）".into()));
    };

    let head = String::from_utf8_lossy(head_bytes);
    let mut lines = head.split('\n');
    let status_line = lines.next().unwrap_or("").trim_end_matches('\r');
    let mut parts = status_line.splitn(3, ' ');
    let version = parts.next().unwrap_or("");
    if !version.starts_with("HTTP/1.") {
        return Err(bad(format!("状态行不是 HTTP/1.x: {status_line:?}")));
    }
    let status: u16 = parts
        .next()
        .ok_or_else(|| bad(format!("状态行缺少状态码: {status_line:?}")))?
        .parse()
        .map_err(|_| bad(format!("状态码不是数字: {status_line:?}")))?;

    // 收集头（小写键）。
    let mut headers: Vec<(String, String)> = Vec::new();
    for line in lines {
        let line = line.trim_end_matches('\r');
        if line.is_empty() {
            continue;
        }
        let Some((k, v)) = line.split_once(':') else {
            return Err(bad(format!("响应头行不合法: {line:?}")));
        };
        headers.push((k.trim().to_ascii_lowercase(), v.trim().to_string()));
    }

    let content_length = headers
        .iter()
        .find(|(k, _)| k == "content-length")
        .map(|(_, v)| v.parse::<usize>())
        .transpose()
        .map_err(|_| bad("Content-Length 不是数字".into()))?;

    let chunked = headers
        .iter()
        .any(|(k, v)| k == "transfer-encoding" && v.to_ascii_lowercase().contains("chunked"));
    if chunked {
        return Err(bad(
            "响应是 chunked 编码，本客户端不支持（适配器应发 Content-Length）".into(),
        ));
    }

    let body_slice = match content_length {
        Some(len) => {
            if body_bytes.len() < len {
                return Err(bad(format!(
                    "Content-Length 声明 {len} 字节，实际只收到 {}",
                    body_bytes.len()
                )));
            }
            &body_bytes[..len]
        }
        // 没有 Content-Length：靠 Connection: close 定界，读到 EOF 就是全部。
        None => body_bytes,
    };

    if (300..400).contains(&status) {
        return Err(ClientError::Status {
            status,
            body: format!(
                "（适配器端点返回重定向 {status}，本客户端不跟随；请直接配置最终地址）"
            ),
        });
    }

    Ok(RawResponse {
        status,
        body: String::from_utf8_lossy(body_slice).to_string(),
    })
}

fn find_subslice(hay: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || hay.len() < needle.len() {
        return None;
    }
    hay.windows(needle.len()).position(|w| w == needle)
}

/// 适配器 action 端点的一次性客户端。
///
/// 之所以还要包一层：路由表给出的是 `AdapterEndpoint`，而「怎么拼 URL、
/// 怎么解释响应」是传输层的事。`AdapterClient` 把两者接起来，于是
/// backend 那边只有一行 `client.call(&endpoint, ...)`。
#[derive(Debug, Clone)]
pub struct AdapterClient {
    pub timeout: Duration,
    /// 注入用的 HTTP 发送器（测试替身）。`None` = 用真实 TCP。
    ///
    /// # 为什么是可注入的
    ///
    /// 端到端测试要断言「请求打到了正确的 URL、body 里的 action/params
    /// 正确」，而不想真起一个 HTTP 服务端（那要绑端口、要清端口、在 CI
    /// 上还不稳）。注入一个记录用的发送器，这三件事都能断言。
    sender: Option<Arc<dyn ActionSender>>,
}

/// 可注入的发送器。
#[async_trait::async_trait]
pub trait ActionSender: Send + Sync + std::fmt::Debug {
    async fn post(
        &self,
        url: &str,
        payload: &serde_json::Value,
        timeout: Duration,
    ) -> Result<RawResponse, ClientError>;
}

/// 真实发送器：TCP。
#[derive(Debug, Clone, Copy, Default)]
pub struct TcpSender;

#[async_trait::async_trait]
impl ActionSender for TcpSender {
    async fn post(
        &self,
        url: &str,
        payload: &serde_json::Value,
        timeout: Duration,
    ) -> Result<RawResponse, ClientError> {
        post_json(url, payload, timeout).await
    }
}

/// 动作结果（已从适配器响应里解出来）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActionOutcome {
    pub ok: bool,
    pub result: serde_json::Value,
    pub error: String,
}

impl AdapterClient {
    pub fn new() -> Self {
        Self {
            timeout: DEFAULT_ACTION_TIMEOUT,
            sender: None,
        }
    }

    pub fn with_timeout(mut self, t: Duration) -> Self {
        self.timeout = t;
        self
    }

    /// 只改超时，保留已注入的发送器。
    ///
    /// # 为什么需要它
    ///
    /// 用结构体更新语法（`AdapterClient { timeout, ..self.clone() }`）在
    /// 模块外部做不到 —— `sender` 是私有字段。而「只想改超时」是个真实
    /// 需求（动作预算来自任务声明），所以给一个明确的方法，而不是把字段
    /// 开成 `pub` 让谁都能改。
    pub fn with_timeout_keep_sender(mut self, t: Duration) -> Self {
        self.timeout = t;
        self
    }

    /// 注入发送器（测试用）。
    pub fn with_sender(mut self, s: Arc<dyn ActionSender>) -> Self {
        self.sender = Some(s);
        self
    }

    /// 调一个动作。**传输/协议故障会变成 `ok=false`**，不向上抛。
    ///
    /// # 为什么不区分「业务失败」与「传输失败」
    ///
    /// 对插件来说两者是同一件事：这个动作没成。区分它们对调用方没有可执行
    /// 的差别（插件不会因为「是网络断了」而改变降级策略），而对上层多一个
    /// 错误类型只会让 `match` 变成树。**原始原因一字不差地进 `error`**，
    /// 排障时照样能看清。
    pub async fn call(
        &self,
        endpoint: &super::registry::AdapterEndpoint,
        action: &str,
        params: &serde_json::Value,
    ) -> ActionOutcome {
        let url = endpoint.action_url();
        let payload = serde_json::json!({ "action": action, "params": params });

        let raw = match &self.sender {
            Some(s) => s.post(&url, &payload, self.timeout).await,
            None => post_json(&url, &payload, self.timeout).await,
        };

        let raw = match raw {
            Ok(r) => r,
            Err(e) => {
                return ActionOutcome {
                    ok: false,
                    result: serde_json::Value::Null,
                    error: format!("{}（适配器 {}）", e, endpoint.id),
                }
            }
        };

        if !(200..300).contains(&raw.status) {
            return ActionOutcome {
                ok: false,
                result: serde_json::Value::Null,
                error: format!(
                    "适配器 {} 返回 HTTP {}: {}",
                    endpoint.id,
                    raw.status,
                    truncate(&raw.body, 300)
                ),
            };
        }

        parse_outcome(endpoint, &raw.body)
    }
}

impl Default for AdapterClient {
    fn default() -> Self {
        Self::new()
    }
}

/// 把适配器响应体解成 `ActionOutcome`。
///
/// 期望形状：`{"ok": true, "result": ...}` / `{"ok": false, "error": "..."}`。
/// 与 `PLATFORM-ACTIONS-DESIGN.md` 第 3 节一致。
fn parse_outcome(endpoint: &super::registry::AdapterEndpoint, body: &str) -> ActionOutcome {
    let value: serde_json::Value = match serde_json::from_str(body) {
        Ok(v) => v,
        Err(e) => {
            return ActionOutcome {
                ok: false,
                result: serde_json::Value::Null,
                error: format!(
                    "适配器 {} 的响应不是合法 JSON: {e}（原文: {}）",
                    endpoint.id,
                    truncate(body, 300)
                ),
            }
        }
    };

    let Some(obj) = value.as_object() else {
        return ActionOutcome {
            ok: false,
            result: serde_json::Value::Null,
            error: format!(
                "适配器 {} 的响应必须是 JSON 对象，收到 {}",
                endpoint.id,
                match value {
                    serde_json::Value::Null => "null",
                    serde_json::Value::Array(_) => "数组",
                    serde_json::Value::Bool(_) => "布尔",
                    serde_json::Value::Number(_) => "数字",
                    serde_json::Value::String(_) => "字符串",
                    serde_json::Value::Object(_) => "对象",
                }
            ),
        };
    };

    // 缺 `ok` 是协议违规 —— 不能当成成功（那会让插件以为消息发出去了）。
    let Some(ok) = obj.get("ok").and_then(|v| v.as_bool()) else {
        return ActionOutcome {
            ok: false,
            result: serde_json::Value::Null,
            error: format!(
                "适配器 {} 的响应缺少布尔字段 `ok`（原文: {}）",
                endpoint.id,
                truncate(body, 300)
            ),
        };
    };

    if ok {
        ActionOutcome {
            ok: true,
            result: obj.get("result").cloned().unwrap_or(serde_json::Value::Null),
            error: String::new(),
        }
    } else {
        let err = obj
            .get("error")
            .and_then(|v| v.as_str())
            .unwrap_or("适配器没有给出失败原因")
            .to_string();
        ActionOutcome {
            ok: false,
            result: serde_json::Value::Null,
            error: err,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::builtin::adapter::registry::AdapterEndpoint;
    use std::sync::Mutex;

    #[test]
    fn parse_url_with_port_and_path() {
        let t = parse_http_url("http://127.0.0.1:8080/v1/adapter/qq/action").unwrap();
        assert_eq!(t.host, "127.0.0.1");
        assert_eq!(t.port, 8080);
        assert_eq!(t.path, "/v1/adapter/qq/action");
    }

    #[test]
    fn parse_url_defaults_to_80_and_root() {
        let t = parse_http_url("http://example.com").unwrap();
        assert_eq!(t.port, 80);
        assert_eq!(t.path, "/");
    }

    #[test]
    fn parse_url_rejects_https() {
        let e = parse_http_url("https://x:1/y").unwrap_err();
        assert!(matches!(e, ClientError::BadUrl { .. }), "{e}");
        assert!(e.to_string().contains("http://"), "{e}");
    }

    #[test]
    fn parse_url_supports_ipv6_literal() {
        let t = parse_http_url("http://[::1]:9000/a").unwrap();
        assert_eq!(t.host, "::1");
        assert_eq!(t.port, 9000);
        assert_eq!(t.path, "/a");
    }

    #[test]
    fn parse_url_rejects_empty_port() {
        let e = parse_http_url("http://host:/x").unwrap_err();
        assert!(e.to_string().contains("端口"), "{e}");
    }

    #[test]
    fn parse_response_reads_content_length() {
        // `{"ok":1}` 是 8 字节（含花括号），Content-Length 必须写对 —— 写错了
        // 这条测试会切掉最后一个字符，而这正是「手算字节数」最容易犯的错。
        let raw = b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\n{\"ok\":1}";
        let r = parse_response("http://x/", raw).unwrap();
        assert_eq!(r.status, 200);
        assert_eq!(r.body, "{\"ok\":1}");
    }

    #[test]
    fn parse_response_tolerates_lf_only() {
        let raw = b"HTTP/1.1 200 OK\nContent-Length: 2\n\nhi";
        let r = parse_response("http://x/", raw).unwrap();
        assert_eq!(r.body, "hi");
    }

    #[test]
    fn parse_response_reads_to_eof_without_content_length() {
        let raw = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nabcdef";
        let r = parse_response("http://x/", raw).unwrap();
        assert_eq!(r.body, "abcdef");
    }

    #[test]
    fn parse_response_rejects_chunked_explicitly() {
        let raw = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nhi\r\n";
        let e = parse_response("http://x/", raw).unwrap_err();
        assert!(e.to_string().contains("chunked"), "{e}");
    }

    #[test]
    fn parse_response_rejects_truncated_body() {
        let raw = b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\nshort";
        let e = parse_response("http://x/", raw).unwrap_err();
        assert!(e.to_string().contains("99"), "{e}");
    }

    #[test]
    fn parse_response_rejects_non_http() {
        let e = parse_response("http://x/", b"garbage\r\n\r\n").unwrap_err();
        assert!(e.to_string().contains("HTTP/1"), "{e}");
    }

    // ----- 可注入发送器：断言「发到了哪、发了什么」 -----

    /// 记录每一次 POST 的替身。
    #[derive(Debug)]
    struct RecordingSender {
        seen: Mutex<Vec<(String, serde_json::Value)>>,
        reply: String,
        status: u16,
    }

    impl RecordingSender {
        fn ok(body: &str) -> Self {
            Self {
                seen: Mutex::new(Vec::new()),
                reply: body.to_string(),
                status: 200,
            }
        }
    }

    #[async_trait::async_trait]
    impl ActionSender for RecordingSender {
        async fn post(
            &self,
            url: &str,
            payload: &serde_json::Value,
            _timeout: Duration,
        ) -> Result<RawResponse, ClientError> {
            self.seen
                .lock()
                .unwrap()
                .push((url.to_string(), payload.clone()));
            Ok(RawResponse {
                status: self.status,
                body: self.reply.clone(),
            })
        }
    }

    fn endpoint() -> AdapterEndpoint {
        AdapterEndpoint::new("qq-main", "qq", "http://127.0.0.1:8123")
    }

    #[tokio::test]
    async fn call_posts_action_and_params_to_the_right_url() {
        let sender = Arc::new(RecordingSender::ok(r#"{"ok":true,"result":{"message_id":7}}"#));
        let client = AdapterClient::new().with_sender(sender.clone());

        let out = client
            .call(
                &endpoint(),
                "message.send_text",
                &serde_json::json!({"chat_id": "123", "text": "你好"}),
            )
            .await;

        assert!(out.ok, "{}", out.error);
        assert_eq!(out.result["message_id"], 7);

        let seen = sender.seen.lock().unwrap();
        assert_eq!(seen.len(), 1, "只发一次");
        assert_eq!(seen[0].0, "http://127.0.0.1:8123/v1/adapter/qq-main/action");
        assert_eq!(seen[0].1["action"], "message.send_text");
        assert_eq!(seen[0].1["params"]["text"], "你好");
    }

    #[tokio::test]
    async fn call_maps_business_failure_to_ok_false() {
        let sender = Arc::new(RecordingSender::ok(r#"{"ok":false,"error":"群号不存在"}"#));
        let client = AdapterClient::new().with_sender(sender);

        let out = client
            .call(&endpoint(), "message.send_text", &serde_json::json!({}))
            .await;
        assert!(!out.ok);
        assert_eq!(out.error, "群号不存在");
    }

    #[tokio::test]
    async fn call_maps_http_error_to_ok_false() {
        let sender = Arc::new(RecordingSender {
            seen: Mutex::new(Vec::new()),
            reply: "boom".into(),
            status: 500,
        });
        let client = AdapterClient::new().with_sender(sender);

        let out = client
            .call(&endpoint(), "message.send_text", &serde_json::json!({}))
            .await;
        assert!(!out.ok);
        assert!(out.error.contains("500"), "{}", out.error);
        assert!(out.error.contains("qq-main"), "错误要点名适配器: {}", out.error);
    }

    /// 缺 `ok` 字段**不能**当成功 —— 那会让插件以为消息发出去了。
    #[tokio::test]
    async fn call_treats_missing_ok_as_failure() {
        let sender = Arc::new(RecordingSender::ok(r#"{"result":{}}"#));
        let client = AdapterClient::new().with_sender(sender);
        let out = client
            .call(&endpoint(), "message.send_text", &serde_json::json!({}))
            .await;
        assert!(!out.ok);
        assert!(out.error.contains("ok"), "{}", out.error);
    }

    #[tokio::test]
    async fn call_treats_non_json_as_failure() {
        let sender = Arc::new(RecordingSender::ok("<html>nope</html>"));
        let client = AdapterClient::new().with_sender(sender);
        let out = client
            .call(&endpoint(), "message.send_text", &serde_json::json!({}))
            .await;
        assert!(!out.ok);
        assert!(out.error.contains("JSON"), "{}", out.error);
    }

    #[tokio::test]
    async fn call_reports_transport_error_without_panicking() {
        #[derive(Debug)]
        struct Boom;
        #[async_trait::async_trait]
        impl ActionSender for Boom {
            async fn post(
                &self,
                _url: &str,
                _p: &serde_json::Value,
                _t: Duration,
            ) -> Result<RawResponse, ClientError> {
                Err(ClientError::Connect {
                    url: "http://x/".into(),
                    reason: "连接被拒绝".into(),
                })
            }
        }
        let client = AdapterClient::new().with_sender(Arc::new(Boom));
        let out = client
            .call(&endpoint(), "message.send_text", &serde_json::json!({}))
            .await;
        assert!(!out.ok);
        assert!(out.error.contains("连接被拒绝"), "{}", out.error);
    }

    /// 端到端走真实 TCP：起一个只回一帧的假适配器。
    #[tokio::test]
    async fn real_tcp_roundtrip() {
        use tokio::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();

        let server = tokio::spawn(async move {
            let (mut sock, _) = listener.accept().await.unwrap();
            let mut buf = vec![0u8; 8192];
            let n = sock.read(&mut buf).await.unwrap();
            let req = String::from_utf8_lossy(&buf[..n]).to_string();
            let body = r#"{"ok":true,"result":{"echo":true}}"#;
            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
                body.len(),
                body
            );
            sock.write_all(resp.as_bytes()).await.unwrap();
            req
        });

        let ep = AdapterEndpoint::new(
            "qq-main",
            "qq",
            format!("http://127.0.0.1:{}", addr.port()),
        );
        let client = AdapterClient::new().with_timeout(Duration::from_secs(5));
        let out = client
            .call(&ep, "message.send_text", &serde_json::json!({"text": "hi"}))
            .await;

        let req = server.await.unwrap();
        assert!(out.ok, "{}", out.error);
        assert_eq!(out.result["echo"], true);
        assert!(req.contains("POST /v1/adapter/qq-main/action"), "{req}");
        assert!(req.contains("\"action\":\"message.send_text\""), "{req}");
    }

    /// 连不上时是明确的错误，不是挂死。
    #[tokio::test]
    async fn connect_refused_is_quick_error() {
        // 绑一个端口再立刻关，保证那个端口没人监听。
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        drop(listener);

        let ep = AdapterEndpoint::new("x", "qq", format!("http://127.0.0.1:{port}"));
        let client = AdapterClient::new().with_timeout(Duration::from_secs(2));
        let started = std::time::Instant::now();
        let out = client
            .call(&ep, "message.send_text", &serde_json::json!({}))
            .await;
        assert!(!out.ok);
        assert!(
            started.elapsed() < Duration::from_secs(3),
            "不该长时间挂着"
        );
    }
}

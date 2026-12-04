//! MCP 协议类型：JSON-RPC 2.0 的请求、响应、错误，以及 MCP 自己的 `initialize` / `tools`。
//!
//! ## 为什么手写类型而不是直接用 `serde_json::Value`
//!
//! 握手是**有序**的：`initialize` → 响应 → `initialized` 通知 → `tools/list`。
//! 顺序错了服务端会拒绝（或更糟：静默挂起等下一个字段）。
//! 用强类型能保证「发出去的东西一定有 `jsonrpc` 和 `method`」，
//! 而 `Value` 需要每次手写拼装、每次都靠人记字段名。
//!
//! ## JSON-RPC 2.0 的两个硬规则
//!
//! 1. **请求有 `id`，通知没有 `id`**。`notifications/initialized` 是通知，
//!    服务端不会回它。如果错误地带上 `id`，服务端会回一个响应，
//!    而我们的读取端会把那个响应当成下一个请求的结果 → 后续全部错位。
//! 2. **响应与请求靠 `id` 对应**。因此每次请求必须递增 `id`，
//!    并校验响应里的 `id` 与本请求一致（否则说明有别人的响应混进来了）。

use serde::{Deserialize, Serialize};

/// 我们支持的 MCP 协议版本。
///
/// 为什么钉死一个版本而不是协商最新：执行部是**客户端**，
/// 服务端可能更老也可能更新。2024-11-05 是当前广泛实现的一版；
/// 服务端若只支持别的版本，会在 `initialize` 响应里告诉我们，
/// 那时该由运维决定升级谁，而不是我们偷偷降级然后行为不明。
pub const PROTOCOL_VERSION: &str = "2024-11-05";

/// 客户端自报身份（写进 `initialize`）。
pub const CLIENT_NAME: &str = "jarvis-exec";

// ---------------------------------------------------------------------------
// 出站：请求 / 通知
// ---------------------------------------------------------------------------

/// 一个 JSON-RPC 请求。`id` 必须有 —— 通知用 [`Notification`]。
#[derive(Debug, Clone, Serialize)]
pub struct Request {
    pub jsonrpc: &'static str,
    pub id: u64,
    pub method: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub params: Option<serde_json::Value>,
}

impl Request {
    pub fn new(id: u64, method: impl Into<String>, params: Option<serde_json::Value>) -> Self {
        Self {
            // 恒为 "2.0"：写错这个字段服务端会直接当垃圾丢弃，
            // 而且错误信息往往是「空响应」，极难排查。
            jsonrpc: "2.0",
            id,
            method: method.into(),
            params,
        }
    }

    /// `initialize`：握手第一步。**必须**在 `initialized` 之前发。
    pub fn initialize(id: u64) -> Self {
        Self::new(
            id,
            "initialize",
            Some(serde_json::json!({
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {
                    "name": CLIENT_NAME,
                    "version": env!("CARGO_PKG_VERSION"),
                }
            })),
        )
    }

    /// `tools/list`：握手第四步，拿服务端声明的工具。
    pub fn tools_list(id: u64) -> Self {
        Self::new(id, "tools/list", None)
    }

    /// `tools/call`：调一个工具。
    pub fn tools_call(id: u64, name: &str, arguments: serde_json::Value) -> Self {
        Self::new(
            id,
            "tools/call",
            Some(serde_json::json!({ "name": name, "arguments": arguments })),
        )
    }
}

/// 一个 JSON-RPC 通知（**没有 `id`**）。
///
/// 独立成类型而不是 `Request { id: Option<u64> }`：
/// 后者允许构造出「id 为 None 的请求」，而这个错误在运行时表现为
/// 「发出去后永远等不到响应」—— 用类型从源头堵掉。
#[derive(Debug, Clone, Serialize)]
pub struct Notification {
    pub jsonrpc: &'static str,
    pub method: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub params: Option<serde_json::Value>,
}

impl Notification {
    pub fn new(method: impl Into<String>, params: Option<serde_json::Value>) -> Self {
        Self {
            jsonrpc: "2.0",
            method: method.into(),
            params,
        }
    }

    /// `notifications/initialized`：握手第三步。
    ///
    /// **必须是通知而非请求**。MCP 规范里它是「我已经准备好接收你的通知了」
    /// 的单向告知；带 id 会让服务端多回一条响应，打乱后续 id 配对。
    pub fn initialized() -> Self {
        Self::new("notifications/initialized", None)
    }
}

// ---------------------------------------------------------------------------
// 入站：响应
// ---------------------------------------------------------------------------

/// 服务端返回的 JSON-RPC 响应。
///
/// `result` 与 `error` 恰好有一个 —— 用 `Option` 表示后再在
/// [`Response::into_result`] 里强制这个不变量，比 `enum` 更贴近线上的实际形态
/// （有些服务端会同时给出两者，此时以 error 为准）。
#[derive(Debug, Clone, Deserialize)]
pub struct Response {
    /// 有些实现会省略 `jsonrpc` 字段，这里放宽为可选并在校验里提示。
    #[serde(default)]
    pub jsonrpc: Option<String>,
    pub id: Option<u64>,
    #[serde(default)]
    pub result: Option<serde_json::Value>,
    #[serde(default)]
    pub error: Option<RpcError>,
}

impl Response {
    /// 取出结果，或把协议层面的问题变成错误。
    ///
    /// 校验顺序（每一条都对应一次真实踩坑）：
    /// 1. `jsonrpc` 若是给了就必须是 "2.0"；
    /// 2. 有 `error` 就报错（即使同时有 `result` —— 规范里 error 优先）；
    /// 3. 没有 `result` 说明响应形状不对（不是我们期望的那个方法）。
    pub fn into_result(self, method: &str) -> Result<serde_json::Value, RpcError> {
        if let Some(v) = &self.jsonrpc {
            if v != "2.0" {
                return Err(RpcError {
                    code: RpcError::INVALID_RESPONSE,
                    message: format!("响应 jsonrpc 版本异常：{v}"),
                    data: None,
                });
            }
        }
        if let Some(e) = self.error {
            return Err(e);
        }
        match self.result {
            Some(v) => Ok(v),
            None => Err(RpcError {
                code: RpcError::INVALID_RESPONSE,
                message: format!("{method} 的响应既没有 result 也没有 error"),
                data: None,
            }),
        }
    }
}

/// JSON-RPC 错误对象。
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct RpcError {
    pub code: i64,
    pub message: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub data: Option<serde_json::Value>,
}

impl RpcError {
    /// JSON-RPC 预定义：解析错误。
    pub const PARSE_ERROR: i64 = -32700;
    /// JSON-RPC 预定义：请求对象非法。
    pub const INVALID_REQUEST: i64 = -32600;
    /// JSON-RPC 预定义：方法不存在。
    pub const METHOD_NOT_FOUND: i64 = -32601;
    /// JSON-RPC 预定义：参数非法。
    pub const INVALID_PARAMS: i64 = -32602;
    /// JSON-RPC 预定义：服务端内部错误。
    pub const INTERNAL_ERROR: i64 = -32603;

    /// 本 crate 自用：响应形状不符合预期（不是服务端声明的错误，是我们读不懂）。
    pub const INVALID_RESPONSE: i64 = -32099;
}

impl std::fmt::Display for RpcError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "JSON-RPC 错误 {}：{}", self.code, self.message)?;
        if let Some(d) = &self.data {
            write!(f, "（{d}）")?;
        }
        Ok(())
    }
}

impl std::error::Error for RpcError {}

// ---------------------------------------------------------------------------
// MCP 业务类型
// ---------------------------------------------------------------------------

/// 服务端声明的一个工具。
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
pub struct McpTool {
    pub name: String,
    #[serde(default)]
    pub description: String,
    /// JSON Schema（原样保留，不解释 —— 我们不做参数校验，
    /// 校验交给服务端，否则两边的 schema 支持度会打架）。
    #[serde(default, rename = "inputSchema")]
    pub input_schema: serde_json::Value,
}

impl McpTool {
    pub fn new(name: impl Into<String>, description: impl Into<String>) -> Self {
        Self {
            name: name.into(),
            description: description.into(),
            input_schema: serde_json::json!({"type": "object"}),
        }
    }
}

/// `tools/list` 的结果。
#[derive(Debug, Clone, Deserialize)]
pub struct ListToolsResult {
    #[serde(default)]
    pub tools: Vec<McpTool>,
}

/// `tools/call` 结果里的一个内容块。
///
/// MCP 允许 `text` / `image` / `resource` 等多种。我们只提取文本 ——
/// 执行部的出口是「一段可读的 stdout」，二进制内容对决策部没有直接用，
/// 硬塞进去只会让下游收到一堆 base64。
#[derive(Debug, Clone, Deserialize)]
pub struct ContentBlock {
    #[serde(rename = "type")]
    pub kind: String,
    #[serde(default)]
    pub text: String,
}

/// `tools/call` 的结果。
#[derive(Debug, Clone, Deserialize)]
pub struct CallToolResult {
    #[serde(default)]
    pub content: Vec<ContentBlock>,
    /// 工具自己判定「这次调用失败了」。注意这与 JSON-RPC 层错误不同：
    /// 协议成功但业务失败，服务端用这个字段表达。
    #[serde(default, rename = "isError")]
    pub is_error: bool,
}

impl CallToolResult {
    /// 把所有文本块拼成一段输出。
    ///
    /// 用换行拼接而不是首尾相接：多个文本块通常语义上是多行结果，
    /// 直接接着写会把两条独立信息粘成一句。
    pub fn text(&self) -> String {
        self.content
            .iter()
            .filter(|c| c.kind == "text")
            .map(|c| c.text.as_str())
            .collect::<Vec<_>>()
            .join("\n")
    }

    /// 非文本内容的块数（图片、资源等被丢弃的部分）。
    pub fn non_text_count(&self) -> usize {
        self.content.iter().filter(|c| c.kind != "text").count()
    }
}

/// `initialize` 结果里我们关心的那部分。
#[derive(Debug, Clone, Deserialize, Default)]
pub struct InitializeResult {
    #[serde(default, rename = "protocolVersion")]
    pub protocol_version: String,
    #[serde(default, rename = "serverInfo")]
    pub server_info: Option<ServerInfo>,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct ServerInfo {
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub version: String,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn request_serializes_with_jsonrpc() {
        let r = Request::new(1, "tools/list", None);
        let s = serde_json::to_string(&r).unwrap();
        assert!(s.contains("\"jsonrpc\":\"2.0\""), "{s}");
        assert!(s.contains("\"id\":1"));
        assert!(s.contains("tools/list"));
        assert!(!s.contains("params"), "None 的 params 不该出现：{s}");
    }

    #[test]
    fn initialize_shape() {
        let r = Request::initialize(1);
        let v = serde_json::to_value(&r).unwrap();
        assert_eq!(v["method"], "initialize");
        assert_eq!(v["params"]["protocolVersion"], PROTOCOL_VERSION);
        assert_eq!(v["params"]["clientInfo"]["name"], CLIENT_NAME);
        assert!(v["params"]["capabilities"].is_object());
    }

    #[test]
    fn initialized_is_notification_without_id() {
        let n = Notification::initialized();
        let v = serde_json::to_value(&n).unwrap();
        assert_eq!(v["method"], "notifications/initialized");
        assert!(
            v.get("id").is_none(),
            "通知绝不能带 id（否则服务端会多回一条响应）：{v}"
        );
    }

    #[test]
    fn tools_call_shape() {
        let r = Request::tools_call(3, "read_file", serde_json::json!({"path": "/tmp/a"}));
        let v = serde_json::to_value(&r).unwrap();
        assert_eq!(v["params"]["name"], "read_file");
        assert_eq!(v["params"]["arguments"]["path"], "/tmp/a");
    }

    #[test]
    fn response_ok() {
        let r: Response =
            serde_json::from_str(r#"{"jsonrpc":"2.0","id":1,"result":{"tools":[]}}"#).unwrap();
        let v = r.into_result("tools/list").unwrap();
        assert_eq!(v["tools"].as_array().unwrap().len(), 0);
    }

    #[test]
    fn response_error_wins_over_result() {
        let r: Response = serde_json::from_str(
            r#"{"jsonrpc":"2.0","id":1,"result":{},"error":{"code":-32601,"message":"no such method"}}"#,
        )
        .unwrap();
        let e = r.into_result("x").unwrap_err();
        assert_eq!(e.code, RpcError::METHOD_NOT_FOUND);
        assert!(e.to_string().contains("no such method"));
    }

    #[test]
    fn response_missing_both_is_invalid() {
        let r: Response = serde_json::from_str(r#"{"jsonrpc":"2.0","id":1}"#).unwrap();
        let e = r.into_result("tools/list").unwrap_err();
        assert_eq!(e.code, RpcError::INVALID_RESPONSE);
        assert!(e.message.contains("tools/list"));
    }

    #[test]
    fn response_bad_version_rejected() {
        let r: Response =
            serde_json::from_str(r#"{"jsonrpc":"1.0","id":1,"result":{}}"#).unwrap();
        assert_eq!(
            r.into_result("x").unwrap_err().code,
            RpcError::INVALID_RESPONSE
        );
    }

    #[test]
    fn response_tolerates_missing_jsonrpc() {
        // 部分实现省略该字段；能读就报错，比整条链炸掉好。
        let r: Response = serde_json::from_str(r#"{"id":1,"result":{"ok":true}}"#).unwrap();
        assert!(r.into_result("x").is_ok());
    }

    #[test]
    fn list_tools_parses() {
        let body = r#"{"tools":[
            {"name":"read_file","description":"读文件","inputSchema":{"type":"object"}},
            {"name":"write_file","inputSchema":{"type":"object","properties":{}}}
        ]}"#;
        let r: ListToolsResult = serde_json::from_str(body).unwrap();
        assert_eq!(r.tools.len(), 2);
        assert_eq!(r.tools[0].name, "read_file");
        assert_eq!(r.tools[0].description, "读文件");
        assert_eq!(r.tools[1].description, "", "缺省 description 应为空串");
    }

    #[test]
    fn call_tool_result_text_join() {
        let body = r#"{"content":[
            {"type":"text","text":"line1"},
            {"type":"text","text":"line2"},
            {"type":"image","data":"..."}
        ]}"#;
        let r: CallToolResult = serde_json::from_str(body).unwrap();
        assert_eq!(r.text(), "line1\nline2");
        assert_eq!(r.non_text_count(), 1);
        assert!(!r.is_error);
    }

    #[test]
    fn call_tool_is_error_flag() {
        let body = r#"{"content":[{"type":"text","text":"permission denied"}],"isError":true}"#;
        let r: CallToolResult = serde_json::from_str(body).unwrap();
        assert!(r.is_error);
        assert_eq!(r.text(), "permission denied");
    }

    #[test]
    fn initialize_result_parses() {
        let body = r#"{"protocolVersion":"2024-11-05","serverInfo":{"name":"fs","version":"1.0"}}"#;
        let r: InitializeResult = serde_json::from_str(body).unwrap();
        assert_eq!(r.protocol_version, "2024-11-05");
        assert_eq!(r.server_info.unwrap().name, "fs");
    }

    #[test]
    fn initialize_result_tolerates_empty() {
        let r: InitializeResult = serde_json::from_str("{}").unwrap();
        assert_eq!(r.protocol_version, "");
        assert!(r.server_info.is_none());
    }

    #[test]
    fn rpc_error_display_includes_data() {
        let e = RpcError {
            code: -32602,
            message: "bad params".into(),
            data: Some(serde_json::json!({"field": "x"})),
        };
        let s = e.to_string();
        assert!(s.contains("bad params"));
        assert!(s.contains("field"));
    }
}

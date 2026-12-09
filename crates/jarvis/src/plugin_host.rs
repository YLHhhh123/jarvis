//! 插件宿主进程：把 `ChatProvider` 跑在独立进程里。
//!
//! # 这个进程存在的唯一理由
//!
//! 决策部里的 `guard` 能拦 `panic`，但拦不住 `abort()`。要真防住，
//! 插件必须跑在别的进程 —— 它 `abort()` 了，决策部只会看到 EOF，
//! 然后报错、重启，自己活着。
//!
//! # 形态
//!
//! ```text
//! jarvis plugin-host --provider openai
//!   ├─ stdin  ← PluginFrame（Hello / Chat / ...）
//!   └─ stdout → PluginFrame（Ready / ChatOk / ChatErr）
//! ```
//!
//! 日志一律走 **stderr**。stdout 是协议流，混进一行日志就会让
//! 对端的行解析器读到坏帧。
//!
//! # 为什么不做流式
//!
//! 评估数据（`examples/isolation_cost.rs`）显示：逐 token 一帧会让跨进程
//! 开销占到 LLM 延迟的 27%。现有 `ChatProvider` trait 本身也没有流式方法
//! （`chat` / `chat_json_value` 都是「给完整结果」）。等 trait 真的加了流式，
//! 再按批量刷出（每 20 个 token 一帧）接进来 —— 那时协议里加 `ChatChunk` 即可。
//!
//! # 崩溃语义
//!
//! 这个进程里发生任何 panic，进程就死了。那正是我们要的：
//! 决策部看到 EOF，标记 provider 死亡，后续调用快速失败。
//! **这里不需要 `guard`** —— 隔离本身就是这层的目的。

use std::sync::Arc;

use jarvis_brain::error::{BrainError, Result};
use jarvis_brain::llm::Message;
use jarvis_brain::plugin::ChatProvider;
use jarvis_proto::plugin::{
    ByeNotice, ChatError, ChatMessage, PluginFrame, PluginHello, PluginReady, PROTOCOL_VERSION,
};
use jarvis_proto::transport::stdio_generic::StdioFrameTransport;
use jarvis_proto::transport::FrameTransport;

/// 宿主配置。
pub struct HostConfig {
    /// 要加载的 provider 标识（`openai` / `mock`）。
    pub provider: String,
    /// 宿主标识（写进 Ready 帧，便于日志定位）。
    pub host_id: String,
}

/// 跑宿主主循环，直到 stdin EOF 或收到 Bye。
pub async fn run(cfg: HostConfig) -> Result<()> {
    // 传输层：stdin 读、stdout 写。
    //
    // 复用 `StdioFrameTransport` 需要一个子进程句柄 —— 但这里是
    // 「我是子进程」，没有自己的句柄。所以用它的 `from_parts` 变体
    // 不适合，这里直接自己组一个最小实现。
    let transport = StdioHostTransport::new();

    // 等 Hello
    let hello = match transport.recv().await.map_err(|e| {
        BrainError::Orchestration(format!("宿主读取 Hello 失败：{e}"))
    })? {
        Some(PluginFrame::Hello(h)) => h,
        Some(other) => {
            // 第一帧不是 Hello：协议错误，但要礼貌地告诉对端
            let _ = transport
                .send(&PluginFrame::Bye(ByeNotice {
                    reason: format!("期望 Hello，收到 {other:?}"),
                }))
                .await;
            return Err(BrainError::Orchestration(
                "宿主收到的第一帧不是 Hello".into(),
            ));
        }
        None => {
            // 对端直接关了 —— 正常退出，不是错误
            return Ok(());
        }
    };

    // 版本检查
    if hello.protocol_version != PROTOCOL_VERSION {
        let _ = transport
            .send(&PluginFrame::Bye(ByeNotice {
                reason: format!(
                    "协议版本不匹配：我方 {} / 对端 {}",
                    PROTOCOL_VERSION, hello.protocol_version
                ),
            }))
            .await;
        return Err(BrainError::Config(format!(
            "协议版本不匹配：宿主 {} / 决策部 {}",
            PROTOCOL_VERSION, hello.protocol_version
        )));
    }

    // 加载 provider
    let provider = match build_provider(&cfg.provider).await {
        Ok(p) => p,
        Err(e) => {
            let _ = transport
                .send(&PluginFrame::Bye(ByeNotice {
                    reason: format!("加载 provider 失败：{e}"),
                }))
                .await;
            return Err(e);
        }
    };

    // 回 Ready
    transport
        .send(&PluginFrame::Ready(PluginReady {
            protocol_version: PROTOCOL_VERSION,
            host_id: cfg.host_id.clone(),
            loaded: vec![cfg.provider.clone()],
            notes: vec![],
        }))
        .await
        .map_err(|e| BrainError::Orchestration(format!("宿主发送 Ready 失败：{e}")))?;

    // 主循环
    loop {
        let frame = match transport.recv().await {
            Ok(Some(f)) => f,
            Ok(None) => {
                // stdin EOF：决策部走了，正常退出
                break;
            }
            Err(e) => {
                // 通信坏了。这时再往 stdout 写多半也失败，
                // 但试一次无妨 —— 万一只是读端坏了。
                let _ = transport
                    .send(&PluginFrame::Bye(ByeNotice {
                        reason: format!("读取失败：{e}"),
                    }))
                    .await;
                return Err(BrainError::Orchestration(format!("宿主读取失败：{e}")));
            }
        };

        match frame {
            PluginFrame::Chat(req) => {
                let messages: Vec<Message> = req
                    .messages
                    .iter()
                    .map(|m| Message {
                        role: m.role.clone(),
                        content: m.content.clone(),
                    })
                    .collect();

                // 每个请求单独处理。这里**不加 guard**：
                // provider 崩了就让进程崩，决策部会看到 EOF 并快速失败。
                // 那正是隔离要的效果。
                let result = if req.json_mode {
                    provider.chat_json_value(&messages).await.map(|v| v.to_string())
                } else {
                    provider.chat(&messages).await
                };

                let out = match result {
                    Ok(content) => PluginFrame::ChatOk(jarvis_proto::plugin::ChatResponse {
                        request_id: req.request_id,
                        content,
                        usage: Default::default(),
                        model: provider.model(),
                    }),
                    Err(e) => PluginFrame::ChatErr(ChatError {
                        request_id: req.request_id,
                        kind: classify(&e),
                        message: e.to_string(),
                    }),
                };

                transport
                    .send(&out)
                    .await
                    .map_err(|e| BrainError::Orchestration(format!("宿主发送响应失败：{e}")))?;
            }
            PluginFrame::Bye(b) => {
                // 对端要我们退出
                let _ = transport
                    .send(&PluginFrame::Bye(ByeNotice {
                        reason: format!("响应退出请求：{}", b.reason),
                    }))
                    .await;
                break;
            }
            other => {
                // 不认识的帧：跳过而不是崩。
                // 对端可能是个更新的版本，多发了些我们不认识的东西。
                eprintln!("[plugin-host] 忽略不认识的帧：{other:?}");
            }
        }
    }

    Ok(())
}

/// 把错误分类成协议里的 `kind`。
///
/// # 为什么要分类
///
/// 决策部对不同类型的处理不同：`network` 可以重试，`auth` 重试无用，
/// `panic` 要记进熔断计数。只给一句人话，调用方只能靠字符串匹配。
fn classify(e: &BrainError) -> String {
    let s = e.to_string();
    // 按关键词粗略分类。不是完美的分类器，但比「全部 unknown」有用。
    if s.contains("超时") || s.contains("timeout") {
        "timeout".into()
    } else if s.contains("401") || s.contains("403") || s.contains("auth") || s.contains("key") {
        "auth".into()
    } else if s.contains("连") || s.contains("network") || s.contains("dns") || s.contains("connect")
    {
        "network".into()
    } else if s.contains("JSON") || s.contains("解析") {
        "parse".into()
    } else {
        "unknown".into()
    }
}

/// 按名字构造 provider。
async fn build_provider(name: &str) -> Result<Arc<dyn ChatProvider>> {
    match name {
        "mock" => Ok(Arc::new(MockProvider)),
        // 故意自杀的 provider，用来验证「进程隔离真的能拦住 abort」。
        //
        // # 为什么必须存在
        //
        // 没有它，我们只能说「理论上 abort 会被隔离」。
        // 有了它，集成测试能证明：宿主 abort 后决策部仍然活着、
        // 后续调用快速失败、错误信息说清了原因。
        "abort" => Ok(Arc::new(AbortProvider)),
        // 真实的 openai provider 需要配置（端点 / key / 模型），
        // 那些从环境变量读 —— 宿主进程是决策部起的子进程，
        // 环境变量会被继承。
        "openai" => {
            let base_url = std::env::var("JARVIS_LLM_BASE_URL").map_err(|_| {
                BrainError::Config(
                    "宿主启动 openai provider 需要环境变量 JARVIS_LLM_BASE_URL".into(),
                )
            })?;
            let api_key = std::env::var("JARVIS_LLM_API_KEY").unwrap_or_default();
            let model = std::env::var("JARVIS_LLM_MODEL").unwrap_or_else(|_| "gpt-4o-mini".into());

            let client = jarvis_brain::llm::LlmClient::new(base_url, api_key, model)
                .map_err(|e| BrainError::Config(format!("构造 LlmClient 失败：{e}")))?;
            Ok(Arc::new(client))
        }
        other => Err(BrainError::Config(format!(
            "未知的 provider：{other}（支持 mock / openai）"
        ))),
    }
}

/// 一个永远返回固定文本的 provider。
///
/// # 用途
///
/// 集成测试要验「跨进程调用能通」，不需要真模型。
/// 有了它，测试不依赖网络、不花钱、不随机。
struct MockProvider;

#[async_trait::async_trait]
impl ChatProvider for MockProvider {
    async fn chat(&self, messages: &[Message]) -> Result<String> {
        let last = messages
            .iter()
            .rev()
            .find(|m| m.role == "user")
            .map(|m| m.content.as_str())
            .unwrap_or("");
        Ok(format!("mock-host 收到：{last}"))
    }

    async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value> {
        let text = self.chat(messages).await?;
        Ok(serde_json::json!({ "echo": text }))
    }

    fn model(&self) -> String {
        "mock-model".into()
    }

    fn name(&self) -> &str {
        "mock"
    }
}

/// 第一次调用就 `abort()` 的 provider。
///
/// # 这是测试工具，不是产品功能
///
/// `abort()` 是进程级终止，`catch_unwind` 和 `tokio::spawn` 都拦不住。
/// 它存在的唯一目的是**证明**进程隔离有效：宿主死了，决策部活着。
///
/// 如果哪天有人想删它，先想清楚：删了之后，「隔离能拦 abort」这个
/// 结论就只剩文档里的断言，没有任何测试在验证它。
struct AbortProvider;

#[async_trait::async_trait]
impl ChatProvider for AbortProvider {
    async fn chat(&self, _messages: &[Message]) -> Result<String> {
        // 先往 stderr 留一句，方便排查「为什么进程没了」
        eprintln!("[plugin-host] AbortProvider 故意终止进程（测试隔离用）");
        // 直接终止，不给任何清理机会 —— 这正是要模拟的最坏情况
        std::process::abort();
    }

    async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value> {
        self.chat(messages).await?;
        unreachable!("abort 不会返回")
    }

    fn model(&self) -> String {
        "abort-provider".into()
    }

    fn name(&self) -> &str {
        "abort"
    }
}

/// 宿主自己这一侧的 stdio 传输。
///
/// # 为什么不复用 `StdioFrameTransport`
///
/// 那个类型是「父进程视角」：它 spawn 一个子进程，然后持有
/// `ChildStdin` / `ChildStdout`。宿主进程是**子进程视角** ——
/// 它读写的是自己的 stdin/stdout，没有 `Child` 句柄。
///
/// 两个视角的代码只有几行相似（读一行、写一行），强行合并会让
/// 类型变成一团。分开写更清楚。
struct StdioHostTransport {
    /// 写端。多任务不会并发写（宿主是单线程处理请求），
    /// 但留着 Mutex 是为了与另一个实现的接口一致。
    out: tokio::sync::Mutex<tokio::io::Stdout>,
    /// 读端。
    inp: tokio::sync::Mutex<tokio::io::BufReader<tokio::io::Stdin>>,
}

impl StdioHostTransport {
    fn new() -> Self {
        Self {
            out: tokio::sync::Mutex::new(tokio::io::stdout()),
            inp: tokio::sync::Mutex::new(tokio::io::BufReader::new(tokio::io::stdin())),
        }
    }
}

#[async_trait::async_trait]
impl FrameTransport<PluginFrame> for StdioHostTransport {
    async fn send(&self, frame: &PluginFrame) -> jarvis_proto::transport::Result<()> {
        use tokio::io::AsyncWriteExt;
        let mut line = serde_json::to_vec(frame).map_err(|e| {
            jarvis_proto::transport::TransportError::Codec {
                reason: e.to_string(),
                raw: String::new(),
            }
        })?;
        line.push(b'\n');
        let mut w = self.out.lock().await;
        w.write_all(&line)
            .await
            .map_err(jarvis_proto::transport::TransportError::Read)?;
        // 必须 flush：不刷的话决策部会一直等。
        w.flush()
            .await
            .map_err(jarvis_proto::transport::TransportError::Read)?;
        Ok(())
    }

    async fn recv(&self) -> jarvis_proto::transport::Result<Option<PluginFrame>> {
        use tokio::io::AsyncBufReadExt;
        let mut guard = self.inp.lock().await;
        loop {
            let mut line = String::new();
            let n = guard
                .read_line(&mut line)
                .await
                .map_err(jarvis_proto::transport::TransportError::Read)?;
            if n == 0 {
                // stdin EOF：决策部走了
                return Ok(None);
            }
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            match serde_json::from_str::<PluginFrame>(trimmed) {
                Ok(f) => return Ok(Some(f)),
                Err(e) => {
                    // 坏行跳过，不要因为一行解析失败就退出
                    eprintln!("[plugin-host] 解析帧失败，已跳过：{e}");
                    continue;
                }
            }
        }
    }

    async fn close(&self) -> jarvis_proto::transport::Result<()> {
        // 幂等：什么都不做也算成功
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classify_recognizes_timeout() {
        let e = BrainError::Orchestration("请求超时".into());
        assert_eq!(classify(&e), "timeout");
    }

    #[test]
    fn classify_recognizes_auth() {
        let e = BrainError::Orchestration("上游返回 401 unauthorized".into());
        assert_eq!(classify(&e), "auth");
    }

    #[test]
    fn classify_falls_back_to_unknown() {
        let e = BrainError::Orchestration("某种说不清的问题".into());
        assert_eq!(classify(&e), "unknown");
    }

    /// mock provider 要把最后一条 user 消息回显出来。
    #[tokio::test]
    async fn mock_provider_echoes_last_user_message() {
        let p = MockProvider;
        let out = p
            .chat(&[Message::system("sys"), Message::user("你好")])
            .await
            .unwrap();
        assert!(out.contains("你好"), "{out}");
    }

    /// mock provider 的 JSON 模式返回可解析的 JSON。
    #[tokio::test]
    async fn mock_provider_json_mode_is_valid_json() {
        let p = MockProvider;
        let v = p.chat_json_value(&[Message::user("x")]).await.unwrap();
        assert!(v.get("echo").is_some(), "{v}");
    }
}

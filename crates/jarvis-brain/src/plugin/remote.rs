//! 把 `ChatProvider` 搬到独立进程。
//!
//! # 为什么需要它
//!
//! [`super::guard`] 能拦住 `panic`，但拦不住 `abort()` —— 那是进程级
//! 终止。要真防住，插件必须跑在别的进程里：它死了，我们重启它就行。
//!
//! # 核心设计：trait 不变
//!
//! `RemoteChatProvider` 实现现有的 [`ChatProvider`]，所以：
//!
//! ```ignore
//! // 本地
//! let provider: Arc<dyn ChatProvider> = Arc::new(LlmClient::new(...)?);
//! // 远程 —— 上层一行不用改
//! let provider: Arc<dyn ChatProvider> = Arc::new(RemoteChatProvider::spawn(...).await?);
//! ```
//!
//! 隔离是**部署形态**的变化，不是架构的变化。
//!
//! # 请求-响应如何配对
//!
//! 一个宿主进程会同时服务多个请求（决策部并发调用）。所以每个请求带
//! `request_id`，响应回来时按 id 找回对应的等待者。
//!
//! 实现方式：一个后台读循环把收到的帧按 `request_id` 分发到各个
//! `oneshot` 通道。**没有这个分发器，并发调用会把响应搞串** ——
//! 分帧传输是单一流，只能有一个读者。
//!
//! # 崩溃了怎么办
//!
//! 宿主进程退出时，读循环发现 EOF：
//!
//! 1. 所有在途请求立刻收到错误（不能让它们等到超时）
//! 2. 标记 `dead`，后续调用**快速失败**而不是每次等超时
//! 3. 记录原因，供上层决定是否重启
//!
//! 第 2 点特别重要：没有它的话，宿主崩溃后每个请求都要白等 120 秒，
//! 一轮对话 5 次调用 = 10 分钟。用户会以为服务挂了。

use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;

use async_trait::async_trait;
use jarvis_proto::plugin::{
    ChatError, ChatMessage, ChatRequest, PluginFrame, PluginHello, PluginReady, PROTOCOL_VERSION,
};
use jarvis_proto::transport::stdio_generic::StdioFrameTransport;
use jarvis_proto::transport::FrameTransport;
use tokio::sync::{mpsc, Mutex};

use crate::error::{BrainError, Result};
use crate::kernel::stats::LlmUsage;
use crate::llm::Message;
use crate::plugin::ChatProvider;

/// 等待响应的超时。
///
/// # 为什么是 120 秒
///
/// LLM 生成一段长回复可能要几十秒。太短会让正常请求失败，
/// 太长会让「宿主进程卡死」这种情况把决策部一起拖住。
///
/// 注意这**不是** LLM 的超时 —— 那是 `LlmClient` 自己的事。
/// 这是「我等插件宿主回话」的上限。
const RESPONSE_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(120);

/// 一个远程 `ChatProvider`。
pub struct RemoteChatProvider {
    /// 传输层。`Arc` 是因为读循环也要用。
    transport: Arc<dyn FrameTransport<PluginFrame>>,
    /// 在途请求：`request_id` → 帧发送端。
    ///
    /// # 为什么是 `mpsc` 而不是 `oneshot`
    ///
    /// 非流式请求只回一帧（`ChatOk` / `ChatErr`），`oneshot` 够用。
    /// 但流式要回 **多帧**（`ChatChunk`* + `ChatDone`），`oneshot` 收完
    /// 第一帧就把通道关了，后面的增量全丢。
    ///
    /// 换成 `mpsc` 之后两种请求共用一套分发逻辑：非流式发一帧就 drop
    /// 发送端，流式发完收尾帧再 drop。接收侧不需要知道是哪种。
    pending: Arc<Mutex<HashMap<String, mpsc::UnboundedSender<PluginFrame>>>>,
    /// 宿主进程是否已死。
    dead: Arc<AtomicBool>,
    /// 死亡原因（给错误信息用）。
    death_reason: Arc<Mutex<Option<String>>>,
    /// 请求 id 计数器。
    seq: AtomicU64,
    /// 握手时宿主报告的已加载插件。
    loaded: Vec<String>,
    /// 宿主标识。
    host_id: String,
}

impl std::fmt::Debug for RemoteChatProvider {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("RemoteChatProvider")
            .field("host_id", &self.host_id)
            .field("loaded", &self.loaded)
            .field("dead", &self.dead.load(Ordering::Relaxed))
            .finish()
    }
}

impl RemoteChatProvider {
    /// 起一个插件宿主进程并握手。
    ///
    /// `program` / `args` 指向宿主可执行文件（通常是 jarvis 自己的
    /// `plugin-host` 子命令）。
    pub async fn spawn(program: &str, args: &[String], wants: Vec<String>) -> Result<Self> {
        let transport: Arc<dyn FrameTransport<PluginFrame>> =
            Arc::new(StdioFrameTransport::<PluginFrame>::spawn(program, args).map_err(|e| {
                BrainError::Orchestration(format!("启动插件宿主失败：{e}"))
            })?);
        Self::handshake(transport, wants).await
    }

    /// 在一个已有传输上握手，成功后返回 provider。
    ///
    /// # 为什么要单独暴露「已有传输」这个入口
    ///
    /// 测试要注入假传输（不启真进程）；生产可以用 `spawn` 或
    /// 连一个已经在跑的宿主。两个场景共用同一套握手逻辑。
    pub async fn handshake(
        transport: Arc<dyn FrameTransport<PluginFrame>>,
        wants: Vec<String>,
    ) -> Result<Self> {
        // 先发 Hello
        transport
            .send(&PluginFrame::Hello(PluginHello {
                protocol_version: PROTOCOL_VERSION,
                wants,
            }))
            .await
            .map_err(|e| BrainError::Orchestration(format!("插件握手发送失败：{e}")))?;

        // 等 Ready —— 带超时，否则宿主不响应会永远挂着
        let ready = tokio::time::timeout(RESPONSE_TIMEOUT, transport.recv())
            .await
            .map_err(|_| {
                BrainError::Orchestration("插件握手超时（宿主没有在时限内回应 Ready）".into())
            })?
            .map_err(|e| BrainError::Orchestration(format!("插件握手读取失败：{e}")))?
            .ok_or_else(|| BrainError::Orchestration("插件宿主在握手阶段就关闭了连接".into()))?;

        let ready = match ready {
            PluginFrame::Ready(r) => r,
            PluginFrame::Bye(b) => {
                return Err(BrainError::Orchestration(format!(
                    "插件宿主拒绝握手并退出：{}",
                    b.reason
                )));
            }
            other => {
                return Err(BrainError::Orchestration(format!(
                    "插件握手时期望 Ready，收到 {other:?}"
                )));
            }
        };

        // 版本检查：不匹配要在握手时报错，而不是等某个字段解析失败
        if ready.protocol_version != PROTOCOL_VERSION {
            return Err(BrainError::Config(format!(
                "插件协议版本不匹配：我方 {} / 宿主 {}。请让两个二进制版本一致。",
                PROTOCOL_VERSION, ready.protocol_version
            )));
        }

        let provider = Self::from_ready(transport, ready);
        provider.start_reader();
        Ok(provider)
    }

    /// 用已握手的 `Ready` 构造（内部用，测试也用它跳过握手）。
    fn from_ready(transport: Arc<dyn FrameTransport<PluginFrame>>, ready: PluginReady) -> Self {
        Self {
            transport,
            pending: Arc::new(Mutex::new(HashMap::new())),
            dead: Arc::new(AtomicBool::new(false)),
            death_reason: Arc::new(Mutex::new(None)),
            seq: AtomicU64::new(0),
            loaded: ready.loaded,
            host_id: ready.host_id,
        }
    }

    /// 启动后台读循环：把收到的帧按 `request_id` 分发给等待者。
    fn start_reader(&self) {
        let transport = Arc::clone(&self.transport);
        let pending = Arc::clone(&self.pending);
        let dead = Arc::clone(&self.dead);
        let death_reason = Arc::clone(&self.death_reason);

        tokio::spawn(async move {
            loop {
                match transport.recv().await {
                    Ok(Some(frame)) => {
                        if let Some(id) = frame.request_id() {
                            let id = id.to_string();
                            // 流式增量要**保留**登记（后面还有帧），
                            // 收尾帧和错误才移除。判据是帧类型本身，
                            // 不是「发过了没」—— 后者在有多个 chunk 时失效。
                            let is_final = matches!(
                                frame,
                                PluginFrame::ChatOk(_)
                                    | PluginFrame::ChatErr(_)
                                    | PluginFrame::ChatDone(_)
                            );
                            let tx = {
                                let mut map = pending.lock().await;
                                if is_final {
                                    map.remove(&id)
                                } else {
                                    map.get(&id).cloned()
                                }
                            };
                            if let Some(tx) = tx {
                                // 发送失败说明等待者已放弃（超时）。
                                // 那不是错误 —— 丢掉这个响应即可。
                                let _ = tx.send(frame);
                            } else {
                                tracing::warn!(
                                    request_id = %id,
                                    "收到无人认领的插件响应（请求可能已超时）"
                                );
                            }
                        } else if let PluginFrame::Bye(b) = &frame {
                            tracing::info!(reason = %b.reason, "插件宿主主动退出");
                            *death_reason.lock().await = Some(b.reason.clone());
                            break;
                        }
                    }
                    Ok(None) => {
                        // 对端正常关闭 —— 但对在途请求来说这是「失败」
                        tracing::warn!("插件宿主连接关闭，所有在途请求将收到错误");
                        *death_reason.lock().await = Some("连接关闭".into());
                        break;
                    }
                    Err(e) => {
                        tracing::error!(error = %e, "插件宿主通信中断");
                        *death_reason.lock().await = Some(format!("通信中断：{e}"));
                        break;
                    }
                }
            }

            // 走到这里说明读循环结束了 —— 标记死亡并叫醒所有等待者。
            dead.store(true, Ordering::Relaxed);
            let reason = death_reason
                .lock()
                .await
                .clone()
                .unwrap_or_else(|| "未知原因".into());
            let mut map = pending.lock().await;
            for (id, tx) in map.drain() {
                // 合成一个错误帧叫醒等待者。
                let _ = tx.send(PluginFrame::ChatErr(ChatError {
                    request_id: id,
                    kind: "host_dead".into(),
                    message: reason.clone(),
                }));
            }
        });
    }

    /// 宿主是否已死。
    pub fn is_dead(&self) -> bool {
        self.dead.load(Ordering::Relaxed)
    }

    /// 拿一份死亡标记的共享句柄。
    ///
    /// # 为什么要把内部的原子量交出去
    ///
    /// 健康检查要在**任意时刻**读「宿主还活着吗」。如果只给一个
    /// `is_dead()` 的快照值，装配期读一次就定死了 —— 之后宿主崩掉，
    /// `/v1/health` 还报「活着」，那比不报更糟。
    ///
    /// 交出去的是同一个 `Arc`，所以读到的永远是当前状态。
    pub fn death_flag(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.dead)
    }

    /// 宿主加载了哪些插件。
    pub fn loaded_plugins(&self) -> &[String] {
        &self.loaded
    }

    /// 宿主标识。
    pub fn host_id(&self) -> &str {
        &self.host_id
    }

    /// 发一个请求并等响应。
    ///
    /// `stream` 为真时宿主会回 `ChatChunk`* + `ChatDone`，而不是单个
    /// `ChatOk`。两种收尾都由调用方处理 —— 老宿主不认识 `stream` 字段，
    /// 它会照旧回 `ChatOk`，那条路径仍然正确。
    async fn request(
        &self,
        messages: &[Message],
        json_mode: bool,
        stream: bool,
    ) -> Result<PluginFrame> {
        // 快速失败：宿主已死就别再等超时了。
        if self.is_dead() {
            let reason = self
                .death_reason
                .lock()
                .await
                .clone()
                .unwrap_or_else(|| "未知原因".into());
            return Err(BrainError::Orchestration(format!(
                "插件宿主已退出（{reason}），本次调用直接失败"
            )));
        }

        let (id, mut rx) = self.dispatch(messages, json_mode, stream).await?;

        match tokio::time::timeout(RESPONSE_TIMEOUT, rx.recv()).await {
            Ok(Some(frame)) => Ok(frame),
            // 通道关闭且没拿到任何帧 —— 宿主在回话前就没了
            Ok(None) => Err(BrainError::Orchestration(
                "插件响应通道被关闭（宿主可能已退出）".into(),
            )),
            Err(_) => {
                // 超时：撤掉登记，否则读循环以后收到响应会找不到等待者
                self.pending.lock().await.remove(&id);
                Err(BrainError::Orchestration(format!(
                    "插件响应超时（{} 秒）",
                    RESPONSE_TIMEOUT.as_secs()
                )))
            }
        }
    }

    /// 登记并发出请求，返回 `(request_id, 接收端)`。
    ///
    /// # 为什么要把「发送」与「等待」拆开
    ///
    /// 非流式请求只需要第一帧；流式请求要连续收多帧直到 `ChatDone`。
    /// 两者的**发送**部分完全一样（登记 id、构造 Chat 帧、写传输层），
    /// 只有接收策略不同。拆出来之后流式不必复制一遍发送逻辑 ——
    /// 复制出来的那份迟早会与这份不同步（比如以后加超时字段）。
    async fn dispatch(
        &self,
        messages: &[Message],
        json_mode: bool,
        stream: bool,
    ) -> Result<(String, mpsc::UnboundedReceiver<PluginFrame>)> {
        let id = format!("req-{}", self.seq.fetch_add(1, Ordering::Relaxed));
        let (tx, rx) = mpsc::unbounded_channel();

        // 先登记再发送 —— 反过来的话，响应可能在登记前就回来了
        self.pending.lock().await.insert(id.clone(), tx);

        let frame = PluginFrame::Chat(ChatRequest {
            request_id: id.clone(),
            messages: messages
                .iter()
                .map(|m| ChatMessage {
                    role: m.role.clone(),
                    content: m.content.clone(),
                })
                .collect(),
            json_mode,
            stream,
        });

        if let Err(e) = self.transport.send(&frame).await {
            // 发送失败：把登记撤掉，否则会泄漏一个永远不响的通道
            self.pending.lock().await.remove(&id);
            return Err(BrainError::Orchestration(format!("插件请求发送失败：{e}")));
        }

        Ok((id, rx))
    }

    /// 把协议帧转成结果。
    fn unpack(frame: PluginFrame) -> Result<(String, LlmUsage, String)> {
        match frame {
            PluginFrame::ChatOk(r) => {
                let usage = LlmUsage {
                    prompt_tokens: r.usage.prompt_tokens,
                    completion_tokens: r.usage.completion_tokens,
                    reasoning_tokens: r.usage.reasoning_tokens,
                    cache_hit_tokens: r.usage.cache_hit_tokens,
                };
                Ok((r.content, usage, r.model))
            }
            PluginFrame::ChatErr(e) => Err(BrainError::Orchestration(format!(
                "插件返回错误（{}）：{}",
                e.kind, e.message
            ))),
            other => Err(BrainError::Orchestration(format!(
                "期望对话响应，收到 {other:?}"
            ))),
        }
    }
}

#[async_trait]
impl ChatProvider for RemoteChatProvider {
    async fn chat(&self, messages: &[Message]) -> Result<String> {
        let frame = self.request(messages, false, false).await?;
        let (text, _, _) = Self::unpack(frame)?;
        Ok(text)
    }

    async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value> {
        let frame = self.request(messages, true, false).await?;
        let (text, _, _) = Self::unpack(frame)?;
        serde_json::from_str(&text).map_err(|e| {
            BrainError::Orchestration(format!("插件返回的不是合法 JSON：{e}；原文：{text}"))
        })
    }

    async fn chat_with_usage(&self, messages: &[Message]) -> Result<(String, LlmUsage)> {
        let frame = self.request(messages, false, false).await?;
        let (text, usage, _) = Self::unpack(frame)?;
        Ok((text, usage))
    }

    async fn chat_json_value_with_usage(
        &self,
        messages: &[Message],
    ) -> Result<(serde_json::Value, LlmUsage)> {
        let frame = self.request(messages, true, false).await?;
        let (text, usage, _) = Self::unpack(frame)?;
        let v = serde_json::from_str(&text).map_err(|e| {
            BrainError::Orchestration(format!("插件返回的不是合法 JSON：{e}；原文：{text}"))
        })?;
        Ok((v, usage))
    }

    async fn chat_stream(
        &self,
        messages: &[Message],
        on_delta: &mut (dyn for<'a> FnMut(&'a str) + Send),
    ) -> Result<crate::llm::StreamOutcome> {
        // 快速失败同 request()：宿主已死就别等超时。
        if self.is_dead() {
            let reason = self
                .death_reason
                .lock()
                .await
                .clone()
                .unwrap_or_else(|| "未知原因".into());
            return Err(BrainError::Orchestration(format!(
                "插件宿主已退出（{reason}），本次调用直接失败"
            )));
        }

        let (id, mut rx) = self.dispatch(messages, false, true).await?;

        // 增量累积在本地。为什么不用 ChatDone.content 直接当结果：
        // 流可能中途断掉，那时**根本收不到** ChatDone —— 已经吐出去的
        // 那些字必须留住，否则调用方拿到空回复而用户明明看到了一半。
        let mut acc = String::new();
        let mut frames = 0usize;

        loop {
            let next = match tokio::time::timeout(RESPONSE_TIMEOUT, rx.recv()).await {
                Ok(v) => v,
                Err(_) => {
                    self.pending.lock().await.remove(&id);
                    return Err(BrainError::Orchestration(format!(
                        "插件流式响应超时（{} 秒）",
                        RESPONSE_TIMEOUT.as_secs()
                    )));
                }
            };

            match next {
                Some(PluginFrame::ChatChunk(c)) => {
                    if !c.delta.is_empty() {
                        frames += 1;
                        acc.push_str(&c.delta);
                        on_delta(&c.delta);
                    }
                }
                Some(PluginFrame::ChatDone(d)) => {
                    // 以收尾帧的 content 为准：它才是宿主认可的完整正文。
                    // 增量可能因为分批边界少几个字（理论上不该，但以权威值为准）。
                    let final_text = if d.content.is_empty() {
                        acc.clone()
                    } else {
                        d.content
                    };
                    // 增量与权威值不一致时补一次回调 —— 否则调用方
                    // 显示的内容和返回值不一样，是很难查的 bug。
                    if !final_text.starts_with(acc.as_str()) && !final_text.is_empty() {
                        let tail = final_text
                            .get(acc.len()..)
                            .unwrap_or("");
                        if !tail.is_empty() {
                            on_delta(tail);
                        }
                    }
                    return Ok(crate::llm::StreamOutcome {
                        frames: frames.max(d.frames as usize),
                        reply: final_text,
                        usage: LlmUsage {
                            prompt_tokens: d.usage.prompt_tokens,
                            completion_tokens: d.usage.completion_tokens,
                            reasoning_tokens: d.usage.reasoning_tokens,
                            cache_hit_tokens: d.usage.cache_hit_tokens,
                        },
                        saw_finish: d.saw_finish,
                    });
                }
                // 老宿主不认识 stream 字段，会回 ChatOk —— 兼容它。
                Some(PluginFrame::ChatOk(r)) => {
                    if !r.content.is_empty() {
                        on_delta(&r.content);
                    }
                    return Ok(crate::llm::StreamOutcome {
                        frames: 1,
                        reply: r.content,
                        usage: LlmUsage {
                            prompt_tokens: r.usage.prompt_tokens,
                            completion_tokens: r.usage.completion_tokens,
                            reasoning_tokens: r.usage.reasoning_tokens,
                            cache_hit_tokens: r.usage.cache_hit_tokens,
                        },
                        saw_finish: true,
                    });
                }
                Some(PluginFrame::ChatErr(e)) => {
                    // `host_dead` 是读循环在宿主崩溃时**合成**的错误帧 ——
                    // 它不是「模型报错」，而是「通道没了」。两者要区别对待：
                    // 模型报错时已收到的内容没有意义（它没说完就放弃了），
                    // 但宿主崩溃时已经吐出来的那些字是真实输出，丢掉
                    // 会让用户看到一半而调用方拿到空回复。
                    if e.kind == "host_dead" && !acc.is_empty() {
                        self.pending.lock().await.remove(&id);
                        tracing::warn!(
                            request_id = %id,
                            frames,
                            reason = %e.message,
                            "宿主在流式收尾前退出，返回已收到的部分内容"
                        );
                        return Ok(crate::llm::StreamOutcome {
                            frames,
                            reply: acc,
                            usage: LlmUsage::default(),
                            saw_finish: false,
                        });
                    }
                    return Err(BrainError::Orchestration(format!(
                        "插件返回错误（{}）：{}",
                        e.kind, e.message
                    )));
                }
                Some(other) => {
                    return Err(BrainError::Orchestration(format!(
                        "流式响应里收到意外帧 {other:?}"
                    )));
                }
                None => {
                    // 通道关闭但没有收尾帧：宿主死了或流被掐断。
                    // 已经收到的增量仍然有价值 —— 返回它，标记 saw_finish=false。
                    self.pending.lock().await.remove(&id);
                    if acc.is_empty() {
                        return Err(BrainError::Orchestration(
                            "插件流式响应中断，且没有收到任何内容".into(),
                        ));
                    }
                    tracing::warn!(
                        request_id = %id,
                        frames,
                        "插件流在收尾帧之前中断，返回已收到的部分内容"
                    );
                    return Ok(crate::llm::StreamOutcome {
                        frames,
                        reply: acc,
                        usage: LlmUsage::default(),
                        saw_finish: false,
                    });
                }
            }
        }
    }

    fn model(&self) -> String {
        // 远程 provider 的模型名由宿主决定，决策部这一侧不知道具体值。
        // 返回一个能看出「这是远程」的标识，而不是假装知道。
        format!("remote:{}", self.host_id)
    }

    fn name(&self) -> &str {
        "remote-plugin"
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use jarvis_proto::plugin::{ChatResponse, WireUsage};
    use jarvis_proto::transport::Result as TptResult;
    use std::sync::Mutex as StdMutex;

    /// 假传输：记下决策部发出的帧，由测试手工塞响应。
    ///
    /// # 为什么不用真进程
    ///
    /// 真进程测试慢且脆（要编译宿主、要处理启动竞态）。
    /// 这里要验的是**协议逻辑**（配对、超时、死亡处理），
    /// 那些用假传输能精确控制。
    struct FakeTransport {
        /// 决策部发出来的帧。
        sent: StdMutex<Vec<PluginFrame>>,
        /// 等待被读的响应帧。
        to_recv: StdMutex<Vec<PluginFrame>>,
        /// 关掉之后 recv 返回 None。
        eof: StdMutex<bool>,
    }

    impl FakeTransport {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                sent: StdMutex::new(Vec::new()),
                to_recv: StdMutex::new(Vec::new()),
                eof: StdMutex::new(false),
            })
        }

        fn push_response(&self, f: PluginFrame) {
            self.to_recv.lock().unwrap().push(f);
        }

        fn set_eof(&self) {
            *self.eof.lock().unwrap() = true;
        }

        fn sent_count(&self) -> usize {
            self.sent.lock().unwrap().len()
        }
    }

    #[async_trait]
    impl FrameTransport<PluginFrame> for FakeTransport {
        async fn send(&self, frame: &PluginFrame) -> TptResult<()> {
            self.sent.lock().unwrap().push(frame.clone());
            Ok(())
        }

        async fn recv(&self) -> TptResult<Option<PluginFrame>> {
            // 关键：锁必须在 await 之前释放。
            //
            // `StdMutexGuard` 不是 Send，把它带进 await 点会让整个
            // future 变成 !Send，async_trait 就编译不过。
            // 做法：先在同步块里把要返回的值取出来，锁随之释放，
            // 然后再决定要不要 await。
            let next = {
                let mut q = self.to_recv.lock().unwrap();
                if q.is_empty() {
                    None
                } else {
                    Some(q.remove(0))
                }
            };

            match next {
                Some(f) => Ok(Some(f)),
                None => {
                    // 队列空：等一小会儿再看。直接返回 None 会被
                    // 读循环当成 EOF，测试语义就错了。
                    tokio::time::sleep(std::time::Duration::from_millis(5)).await;
                    let mut q = self.to_recv.lock().unwrap();
                    if q.is_empty() {
                        Ok(None)
                    } else {
                        Ok(Some(q.remove(0)))
                    }
                }
            }
        }

        async fn close(&self) -> TptResult<()> {
            Ok(())
        }
    }

    fn ready_frame() -> PluginFrame {
        PluginFrame::Ready(PluginReady {
            protocol_version: PROTOCOL_VERSION,
            host_id: "test-host".into(),
            loaded: vec!["chat-openai".into()],
            notes: vec![],
        })
    }

    /// 握手成功后：`loaded` / `host_id` 都拿到了。
    #[tokio::test]
    async fn handshake_parses_ready() {
        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t, vec!["chat".into()])
            .await
            .expect("握手应当成功");
        assert_eq!(p.host_id(), "test-host");
        assert_eq!(p.loaded_plugins(), &["chat-openai".to_string()]);
        assert!(!p.is_dead());
    }

    /// 版本不匹配要在握手时报错，而不是等字段解析失败。
    #[tokio::test]
    async fn version_mismatch_fails_handshake() {
        let t = FakeTransport::new();
        t.push_response(PluginFrame::Ready(PluginReady {
            protocol_version: PROTOCOL_VERSION + 99,
            host_id: "old".into(),
            loaded: vec![],
            notes: vec![],
        }));
        let r = RemoteChatProvider::handshake(t, vec![]).await;
        let e = r.unwrap_err().to_string();
        assert!(e.contains("版本不匹配"), "{e}");
    }

    /// 宿主在握手阶段就退出 —— 要报「拒绝握手」，不是干等超时。
    #[tokio::test]
    async fn host_bye_during_handshake_is_reported() {
        let t = FakeTransport::new();
        t.push_response(PluginFrame::Bye(jarvis_proto::plugin::ByeNotice {
            reason: "配置错误".into(),
        }));
        let r = RemoteChatProvider::handshake(t, vec![]).await;
        let e = r.unwrap_err().to_string();
        assert!(e.contains("拒绝握手") || e.contains("配置错误"), "{e}");
    }

    /// 正常请求-响应：内容与用量都要对上。
    #[tokio::test]
    async fn chat_roundtrip_returns_content_and_usage() {
        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t.clone(), vec![])
            .await
            .unwrap();

        // 读循环会去 recv，我们塞一个响应给它
        t.push_response(PluginFrame::ChatOk(ChatResponse {
            request_id: "req-0".into(), // 第一个请求的 id 是 req-0
            content: "收到".into(),
            usage: WireUsage {
                prompt_tokens: 10,
                completion_tokens: 2,
                reasoning_tokens: 1,
                cache_hit_tokens: 5,
            },
            model: "m1".into(),
        }));

        let (text, usage) = p
            .chat_with_usage(&[Message::user("hi")])
            .await
            .expect("应当成功");
        assert_eq!(text, "收到");
        assert_eq!(usage.prompt_tokens, 10);
        assert_eq!(usage.completion_tokens, 2);
        assert_eq!(usage.reasoning_tokens, 1);
        assert_eq!(usage.cache_hit_tokens, 5);
    }

    /// 宿主返回错误 → 变成 `Err`，且带上分类。
    #[tokio::test]
    async fn chat_error_is_surfaced_with_kind() {
        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t.clone(), vec![]).await.unwrap();

        t.push_response(PluginFrame::ChatErr(ChatError {
            request_id: "req-0".into(),
            kind: "auth".into(),
            message: "key 无效".into(),
        }));

        let e = p.chat(&[Message::user("x")]).await.unwrap_err().to_string();
        assert!(e.contains("auth"), "要带上错误分类: {e}");
        assert!(e.contains("key 无效"), "{e}");
    }

    /// **宿主死后，后续调用快速失败**（不等超时）。
    ///
    /// # 这条是关键
    ///
    /// 没有快速失败的话，宿主崩溃后每个请求要白等 120 秒。
    /// 一轮对话 5 次调用 = 10 分钟。用户会以为整个服务挂了。
    #[tokio::test]
    async fn dead_host_fails_fast() {
        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t.clone(), vec![]).await.unwrap();

        // 让读循环看到 EOF → 标记死亡
        t.set_eof();
        tokio::time::sleep(std::time::Duration::from_millis(80)).await;
        assert!(p.is_dead(), "宿主应当被标记为死亡");

        // 现在调用应当**立刻**失败，不是等 120 秒
        let start = std::time::Instant::now();
        let r = p.chat(&[Message::user("x")]).await;
        let elapsed = start.elapsed();

        assert!(r.is_err());
        assert!(
            elapsed < std::time::Duration::from_secs(2),
            "应当快速失败，实际等了 {elapsed:?}"
        );
        let e = r.unwrap_err().to_string();
        assert!(e.contains("已退出"), "{e}");
    }

    /// JSON 模式返回非法 JSON → 明确报错，别让上层拿到半成品。
    #[tokio::test]
    async fn invalid_json_is_rejected() {
        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t.clone(), vec![]).await.unwrap();

        t.push_response(PluginFrame::ChatOk(ChatResponse {
            request_id: "req-0".into(),
            content: "这不是 JSON".into(),
            usage: WireUsage::default(),
            model: "m".into(),
        }));

        let e = p
            .chat_json_value(&[Message::user("x")])
            .await
            .unwrap_err()
            .to_string();
        assert!(e.contains("不是合法 JSON"), "{e}");
    }

    /// **流式：多帧增量要按序交给回调，收尾帧给完整正文与用量。**
    ///
    /// # 这条为什么关键
    ///
    /// 改 `oneshot` → `mpsc` 之后，最容易犯的错是「读完第一帧就把登记
    /// 删掉」，那会让第二个 chunk 变成「无人认领」。这条测试用三帧
    /// 增量确保那个错不会溜过去。
    #[tokio::test]
    async fn stream_delivers_all_chunks_in_order() {
        use jarvis_proto::plugin::{ChatChunk, ChatDone, WireUsage};

        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t.clone(), vec![]).await.unwrap();

        // 三帧增量 + 一个收尾
        for delta in ["你好", "，", "世界"] {
            t.push_response(PluginFrame::ChatChunk(ChatChunk {
                request_id: "req-0".into(),
                delta: delta.into(),
            }));
        }
        t.push_response(PluginFrame::ChatDone(ChatDone {
            request_id: "req-0".into(),
            content: "你好，世界".into(),
            usage: WireUsage {
                prompt_tokens: 7,
                completion_tokens: 3,
                reasoning_tokens: 0,
                cache_hit_tokens: 2,
            },
            model: "m".into(),
            saw_finish: true,
            frames: 3,
        }));

        let mut got = String::new();
        let outcome = p
            .chat_stream(&[Message::user("hi")], &mut |d| got.push_str(d))
            .await
            .expect("流式应当成功");

        assert_eq!(got, "你好，世界", "三帧增量要按序拼起来");
        assert_eq!(outcome.reply, "你好，世界");
        assert_eq!(outcome.frames, 3);
        assert!(outcome.saw_finish);
        assert_eq!(outcome.usage.prompt_tokens, 7);
        assert_eq!(outcome.usage.cache_hit_tokens, 2);
    }

    /// 请求帧要带 `stream: true`。
    #[tokio::test]
    async fn stream_request_sets_stream_flag() {
        use jarvis_proto::plugin::{ChatDone, WireUsage};

        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t.clone(), vec![]).await.unwrap();

        t.push_response(PluginFrame::ChatDone(ChatDone {
            request_id: "req-0".into(),
            content: "x".into(),
            usage: WireUsage::default(),
            model: "m".into(),
            saw_finish: true,
            frames: 0,
        }));

        let _ = p.chat_stream(&[Message::user("x")], &mut |_| {}).await;

        let sent = t.sent.lock().unwrap();
        let chat = sent
            .iter()
            .find_map(|f| match f {
                PluginFrame::Chat(c) => Some(c),
                _ => None,
            })
            .expect("应当发过 Chat 帧");
        assert!(chat.stream, "流式请求要置 stream 标志");
        assert!(!chat.json_mode);
    }

    /// **老宿主回 `ChatOk` 时，流式仍要能用。**
    ///
    /// 这是双向兼容的一半：决策部升级、宿主没升级。
    /// 表现是「没有逐字效果，但结果正确」——不是失败。
    #[tokio::test]
    async fn stream_accepts_legacy_chat_ok() {
        use jarvis_proto::plugin::WireUsage;

        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t.clone(), vec![]).await.unwrap();

        t.push_response(PluginFrame::ChatOk(ChatResponse {
            request_id: "req-0".into(),
            content: "老宿主的完整回复".into(),
            usage: WireUsage {
                prompt_tokens: 5,
                completion_tokens: 4,
                ..Default::default()
            },
            model: "old".into(),
        }));

        let mut got = String::new();
        let outcome = p
            .chat_stream(&[Message::user("x")], &mut |d| got.push_str(d))
            .await
            .expect("老宿主的回复应当被接受");

        assert_eq!(outcome.reply, "老宿主的完整回复");
        assert_eq!(got, "老宿主的完整回复", "降级路径也要回调一次");
        assert_eq!(outcome.frames, 1, "降级只算一帧");
        assert!(outcome.saw_finish, "完整响应必然已结束");
        assert_eq!(outcome.usage.prompt_tokens, 5);
    }

    /// 流在收尾帧之前断掉：已收到的内容要留下，标记 `saw_finish = false`。
    ///
    /// 丢掉已收到的内容是最糟的处理 —— 用户明明看到了一半，
    /// 调用方却拿到空回复。
    #[tokio::test]
    async fn stream_interrupted_keeps_partial_content() {
        use jarvis_proto::plugin::ChatChunk;

        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t.clone(), vec![]).await.unwrap();

        t.push_response(PluginFrame::ChatChunk(ChatChunk {
            request_id: "req-0".into(),
            delta: "说了一半".into(),
        }));
        // 没有 ChatDone，直接 EOF
        t.set_eof();

        let mut got = String::new();
        let outcome = p
            .chat_stream(&[Message::user("x")], &mut |d| got.push_str(d))
            .await
            .expect("部分内容应当被返回，而不是报错");

        assert_eq!(outcome.reply, "说了一半");
        assert!(!outcome.saw_finish, "没有 finish_reason 要如实标记");
        assert_eq!(got, "说了一半");
    }

    /// 一帧都没有就断了：这才是真错误。
    #[tokio::test]
    async fn stream_interrupted_without_content_is_error() {
        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t.clone(), vec![]).await.unwrap();

        t.set_eof();

        let e = p
            .chat_stream(&[Message::user("x")], &mut |_| {})
            .await
            .unwrap_err()
            .to_string();
        // 读循环会合成 `host_dead` 错误帧，所以这里看到的是「宿主已退出」；
        // 若通道直接关闭则是「中断」。两种都算正确 —— 关键是**必须报错**，
        // 而不是返回一个空回复让上层以为模型什么都没说。
        assert!(
            e.contains("中断") || e.contains("没有任何内容") || e.contains("host_dead"),
            "空流必须报错: {e}"
        );
    }

    /// 流式过程中收到错误帧 → 立刻失败，不继续等。
    #[tokio::test]
    async fn stream_error_frame_aborts() {
        use jarvis_proto::plugin::ChatChunk;

        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t.clone(), vec![]).await.unwrap();

        t.push_response(PluginFrame::ChatChunk(ChatChunk {
            request_id: "req-0".into(),
            delta: "开头".into(),
        }));
        t.push_response(PluginFrame::ChatErr(ChatError {
            request_id: "req-0".into(),
            kind: "network".into(),
            message: "连接被重置".into(),
        }));

        let e = p
            .chat_stream(&[Message::user("x")], &mut |_| {})
            .await
            .unwrap_err()
            .to_string();
        assert!(e.contains("network"), "{e}");
        assert!(e.contains("连接被重置"), "{e}");
    }

    /// 空增量帧不该被算进 frames，也不该触发回调。
    #[tokio::test]
    async fn stream_ignores_empty_chunks() {
        use jarvis_proto::plugin::{ChatChunk, ChatDone, WireUsage};

        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t.clone(), vec![]).await.unwrap();

        t.push_response(PluginFrame::ChatChunk(ChatChunk {
            request_id: "req-0".into(),
            delta: "".into(),
        }));
        t.push_response(PluginFrame::ChatDone(ChatDone {
            request_id: "req-0".into(),
            content: "".into(),
            usage: WireUsage::default(),
            model: "m".into(),
            saw_finish: true,
            frames: 0,
        }));

        let mut calls = 0;
        let outcome = p
            .chat_stream(&[Message::user("x")], &mut |_| calls += 1)
            .await
            .expect("空回复是合法结果");

        assert_eq!(outcome.reply, "");
        assert_eq!(calls, 0, "空增量不该触发回调");
        assert_eq!(outcome.frames, 0);
    }

    /// 请求要真的发出去，且带正确的 json_mode。
    #[tokio::test]
    async fn request_carries_json_mode() {
        let t = FakeTransport::new();
        t.push_response(ready_frame());
        let p = RemoteChatProvider::handshake(t.clone(), vec![]).await.unwrap();

        t.push_response(PluginFrame::ChatOk(ChatResponse {
            request_id: "req-0".into(),
            content: "{}".into(),
            usage: WireUsage::default(),
            model: "m".into(),
        }));

        let _ = p.chat_json_value(&[Message::user("x")]).await;

        let sent = t.sent.lock().unwrap();
        // 第一帧是 Hello，第二帧是 Chat
        let chat = sent
            .iter()
            .find_map(|f| match f {
                PluginFrame::Chat(c) => Some(c),
                _ => None,
            })
            .expect("应当发过 Chat 帧");
        assert!(chat.json_mode, "JSON 模式要传下去");
        assert_eq!(chat.messages.len(), 1);
        assert_eq!(chat.messages[0].content, "x");
    }
}

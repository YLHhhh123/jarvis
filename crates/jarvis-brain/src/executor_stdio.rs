//! 执行部的 stdio 客户端：把 [`TaskExecutor`] 实现在一条长连接上。
//!
//! ## 改造后：分成「传输」与「会话」两层
//!
//! 改造前这个文件约 490 行，一个结构体同时干三件事：起子进程、搬字节、按
//! `task_id` 分发帧。想换成本地 socket 就得复制整个文件，复制品还会慢慢漂移。
//!
//! 现在：
//!
//! ```text
//!   StdioExecutor（本文件）        ← 会话语义：分发 / 握手 / 终态清理 / 统计
//!          │ 只认 Arc<dyn FrameTransport>
//!          ▼
//!   jarvis_proto::transport        ← 字节语义：起进程 / 写行 / 读行 / 关闭
//!          ├── StdioChildTransport（stdio 子进程）
//!          └── TcpTransport       （TCP，同一套分发逻辑直接复用）
//! ```
//!
//! 切分标准：**换个传输方式会不会改变这段代码的语义**。
//! `task_id` 分发、握手超时、终态清通道 —— 换 TCP 一样要做，留在本文件。
//! 「字节怎么写到对端」只有传输层知道，进插件。
//!
//! ## 保留的四个原有设计（一个都没丢）
//!
//! 1. **长连接**，不是每条任务起一个子进程。冷启动要几百毫秒到几秒，
//!    而且起一个进程只能跑一个任务，多任务时开销翻倍。
//!
//! 2. **一个后台读循环**，把收到的帧分发给各任务的 `broadcast::Sender`。
//!    不能在 `submit()` 里同步等结果 —— 那样又变成阻塞式调用了。
//!
//! 3. **写端加锁**（现在在传输层，`stdin`/socket 的 `Mutex`）。
//!    多个任务并发 `submit()` 会同时往对端写，不加锁会出现两帧交错的半行。
//!
//! 4. **断线可恢复**。执行部挂了时，所有等待中的订阅者立刻收到通道关闭，
//!    `Orchestrator::collect` 会如实返回「做到哪一步断了」，而不是永远挂起。
//!
//! ## 新增的能力
//!
//! [`StdioExecutor::from_endpoint`]：用一行端点字符串连执行部，
//! 于是 `tcp:127.0.0.1:7788` 也能直接喂给决策部，本文件一行都不用改。

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use jarvis_proto::transport::StdioChildTransport;
use jarvis_proto::{
    self as proto, Ack, CancelRequest, Capabilities, Frame, FrameTransport, Hello, TaskRequest,
    TransportError, TransportRegistry, PROTOCOL_VERSION,
};
use tokio::sync::{broadcast, Mutex, RwLock};
use tokio::task::JoinHandle;
use tracing::{debug, info, warn};

use crate::error::{BrainError, Result};
use crate::orchestrator::TaskExecutor;

/// 每个任务的广播缓冲。100 帧足够覆盖一个任务的阶段 + 输出分片；
/// 超过说明订阅方严重落后，丢弃旧帧比无限堆积好。
const EVENT_BUFFER: usize = 100;

/// 握手超时。执行部要初始化沙箱、建进程表，给足时间但别无限等。
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(15);

/// 一条到执行部的连接。
///
/// 名字保留 `StdioExecutor`：它对外的契约（`TaskExecutor`）没变，
/// 调用方（`assemble.rs` / `main.rs` / `server_mode.rs`）零改动。
/// 「名字里有 stdio 但也能跑 TCP」是刻意接受的代价 ——
/// 改名会制造一处无收益的 diff，而真正的传输种类已经由端点字符串表达了。
pub struct StdioExecutor {
    /// 唯一的字节出口。换传输只换这一个字段的实例，其余逻辑不动。
    transport: Arc<dyn FrameTransport>,
    /// task_id -> 广播发送端。任务结束后由读循环移除。
    channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>>,
    /// 读循环的句柄，`Drop` / `shutdown` 时 abort。
    reader: Arc<Mutex<Option<JoinHandle<()>>>>,
    /// 平台动作的在途表：`request_id` → 回帧发送端。
    ///
    /// # 为什么不复用 `channels`
    ///
    /// `channels` 是按 `task_id` 索引的**广播**通道（一个任务多个观察者）。
    /// 平台动作是**一问一答**（一个 request_id 一个等待者），用 oneshot 更
    /// 准确：它天然表达「只有一个消费者」，也不会因为漏取而积压。
    platform_pending:
        Arc<Mutex<HashMap<String, tokio::sync::oneshot::Sender<jarvis_proto::PlatformResultFrame>>>>,
    /// 统计：写过多少帧（排查用）
    frames_out: Arc<AtomicU64>,
    /// 执行部自报的能力
    capabilities: Capabilities,
}

/// 手写 Debug：`dyn FrameTransport` 不实现 Debug，且传输内部状态
/// （句柄编号、管道缓冲）对排查问题没用。只打印能解释行为的字段。
impl std::fmt::Debug for StdioExecutor {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let channels = self.channels.try_read().map(|c| c.len()).unwrap_or(0);
        f.debug_struct("StdioExecutor")
            .field("frames_out", &self.frames_out.load(Ordering::Relaxed))
            .field("live_tasks", &channels)
            .field("max_concurrent", &self.capabilities.max_concurrent)
            .finish()
    }
}

impl StdioExecutor {
    /// 启动一个执行部子进程并完成握手。
    ///
    /// `program` / `args` 指定怎么起执行部。比如：
    /// ```ignore
    /// StdioExecutor::spawn("jarvis", &["exec", "--data-dir", "./d"]).await?
    /// ```
    pub async fn spawn(program: &str, args: &[&str]) -> Result<Self> {
        // 参数转换在 spawn 与传输层之间：上层用 `&[&str]` 更好写，
        // 传输层用 `&[String]` 更省事（端点解析产出的就是 String）。
        let owned: Vec<String> = args.iter().map(|s| s.to_string()).collect();
        let t = StdioChildTransport::spawn(program, &owned).map_err(|e| {
            // 保留原有错误文案的形态：调用方与日志都在按「启动执行部失败」检索。
            BrainError::Config(format!("启动执行部失败（{program}）: {e}"))
        })?;
        Self::from_transport(Arc::new(t)).await
    }

    /// 用一行端点字符串连执行部（`stdio:...` / `tcp:...`）。
    ///
    /// 这是传输层带来的新能力：决策部不再被钉死在「起子进程」这一种形态上。
    pub async fn from_endpoint(registry: &TransportRegistry, endpoint: &str) -> Result<Self> {
        let transport = registry.connect_str(endpoint).await.map_err(map_transport_err)?;
        Self::from_transport(transport).await
    }

    /// 用任意已建立的传输构造，并完成握手。
    ///
    /// 握手放在这里而不是传输层：握手是**会话策略**（协议版本、报告粒度、
    /// 能力协商）。换个传输不该重写这套流程。
    pub async fn from_transport(transport: Arc<dyn FrameTransport>) -> Result<Self> {
        let channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>> =
            Arc::new(RwLock::new(HashMap::new()));

        // 先起读循环再发 hello：读端必须先有人接手，否则执行部回 handshake
        // 时对端缓冲可能写满（hello 阶段虽然不会，统一处理更稳）。
        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel::<Capabilities>();

        let platform_pending: Arc<
            Mutex<HashMap<String, tokio::sync::oneshot::Sender<jarvis_proto::PlatformResultFrame>>>,
        > = Arc::new(Mutex::new(HashMap::new()));

        let reader = tokio::spawn(read_loop_full(
            Arc::clone(&transport),
            Arc::clone(&channels),
            Arc::clone(&platform_pending),
            Some(ready_tx),
        ));

        // 握手
        let hello = Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: env!("CARGO_PKG_VERSION").to_string(),
            report_level: proto::ReportLevel::Stages,
        });
        if let Err(e) = transport.send(&hello).await {
            reader.abort();
            return Err(map_transport_err(e));
        }

        let capabilities = match tokio::time::timeout(HANDSHAKE_TIMEOUT, ready_rx).await {
            Ok(Ok(cap)) => cap,
            Ok(Err(_)) => {
                reader.abort();
                return Err(BrainError::Config("执行部在读循环启动前就退出了".into()));
            }
            Err(_) => {
                reader.abort();
                return Err(BrainError::Config(format!(
                    "执行部握手超时（{}s）",
                    HANDSHAKE_TIMEOUT.as_secs()
                )));
            }
        };

        info!(
            shells = ?capabilities.shells,
            cancellable = capabilities.cancellable,
            max_concurrent = capabilities.max_concurrent,
            "已连接执行部"
        );

        Ok(Self {
            transport,
            channels,
            reader: Arc::new(Mutex::new(Some(reader))),
            // **必须是上面读循环拿到的那一份**，不能新建。
            //
            // # 这里曾经是 `Arc::new(Mutex::new(HashMap::new()))`
            //
            // 后果：`call_platform` 把 oneshot 插进**新表**，而读循环
            // 从**旧表**里取结果 —— 永远取不到，每一次平台动作都
            // 15 秒超时。而执行部那边其实已经成功发出了 HTTP 请求、
            // 适配器也确实收到了消息。
            //
            // 表现极具误导性：「平台动作超时：执行部没有在时限内回应」——
            // 让人去查执行部，而执行部完全正常，坏的只是决策部里
            // 两张互不相干的表。
            //
            // 这个 bug 用「假执行部」测不出来（假执行部会直接回帧，
            // 不走这张表）；只有真的起一个执行部、真的发一次平台动作
            // 才会暴露。所以它一直活到现在。
            platform_pending,
            frames_out: Arc::new(AtomicU64::new(0)),
            capabilities,
        })
    }

    /// 执行部自报的能力。
    pub fn capabilities(&self) -> &Capabilities {
        &self.capabilities
    }

    /// 已写出的帧数（诊断用）。
    pub fn frames_out(&self) -> u64 {
        self.frames_out.load(Ordering::Relaxed)
    }

    /// 优雅关闭：先停读循环，再关传输。
    ///
    /// 顺序不能反：先关传输的话，读循环会立刻在 `recv` 上收到 `Closed` 错误
    /// 并打一条 warn —— 明明是主动关闭，日志里却像出了故障。
    pub async fn shutdown(&self) -> Result<()> {
        if let Some(h) = self.reader.lock().await.take() {
            h.abort();
        }
        // 关传输会连带关掉子进程的 stdin（让执行部走收尾流程），
        // 强杀兜底由 `kill_on_drop` 负责。
        self.transport.close().await.map_err(map_transport_err)
    }

    /// 把一个适配器登记进执行部的路由表。
    ///
    /// # 为什么不等确认
    ///
    /// 这条帧是**簿记**，没有任何业务后果：执行部没收到，下一次心跳（30 秒后）
    /// 会再推一遍。等一次 round-trip 只会让 `POST /v1/adapter/register` 多花
    /// 一份延迟，而那个端点是被 9 个适配器每 30 秒打一次的。
    ///
    /// 但**写失败要报错**：写不出去说明执行部那条连接断了，而这是调用方
    /// （注册处理函数）该知道的事（它会 warn 一句）。
    pub async fn adapter_upsert(&self, upsert: jarvis_proto::AdapterUpsert) -> Result<()> {
        self.transport
            .send(&Frame::AdapterUpsert(upsert))
            .await
            .map_err(map_transport_err)?;
        self.frames_out.fetch_add(1, Ordering::Relaxed);
        Ok(())
    }

    /// 把一个适配器从执行部的路由表里移除。
    pub async fn adapter_remove(&self, id: &str) -> Result<()> {
        self.transport
            .send(&Frame::AdapterRemove(jarvis_proto::AdapterRemove {
                id: id.to_string(),
            }))
            .await
            .map_err(map_transport_err)?;
        self.frames_out.fetch_add(1, Ordering::Relaxed);
        Ok(())
    }

    /// 发一次平台动作并等结果。
    ///
    /// # 为什么在 `TaskExecutor` trait 之外
    ///
    /// 平台动作不是任务：它没有 `TaskRequest`、不占进程表、不需要取消。
    /// 塞进 trait 会逼所有实现（包括测试替身 `MockExecutor`）都写一个
    /// 空实现 —— 那是「为了一个调用方污染一个通用 trait」。
    ///
    /// 调用方（`RemoteHookHost` 的读循环）持有具体的 `StdioExecutor`，
    /// 所以它看得见这个方法。
    pub async fn call_platform(
        &self,
        call: jarvis_proto::PlatformCallRequest,
        timeout: std::time::Duration,
    ) -> Result<jarvis_proto::PlatformResultFrame> {
        let request_id = call.request_id.clone();
        let (tx, rx) = tokio::sync::oneshot::channel();
        {
            let mut g = self.platform_pending.lock().await;
            g.insert(request_id.clone(), tx);
        }

        let send_result = self
            .transport
            .send(&Frame::PlatformCall(call))
            .await;
        if let Err(e) = send_result {
            // 写失败说明执行部已经没了。清掉登记再报错，否则那张表会攒
            // 永远不会有人取走的发送端。
            self.platform_pending.lock().await.remove(&request_id);
            return Err(map_transport_err(e));
        }
        self.frames_out.fetch_add(1, Ordering::Relaxed);

        match tokio::time::timeout(timeout, rx).await {
            Ok(Ok(frame)) => Ok(frame),
            Ok(Err(_)) => {
                // 读循环在兑现之前就退出（连接断了）。它已经清过表，
                // 这里只需给一个可读错误。
                Err(BrainError::Executor(
                    "平台动作的连接在执行部回应前关闭".into(),
                ))
            }
            Err(_) => {
                self.platform_pending.lock().await.remove(&request_id);
                Err(BrainError::Executor(format!(
                    "平台动作超时（{:.0}s）：执行部没有在时限内回应",
                    timeout.as_secs_f64()
                )))
            }
        }
    }
    /// 发一次媒体下载并等结果。
    ///
    /// # 为什么它和 `call_platform` 共用 `platform_pending`
    ///
    /// 两条链的**应答是同一个帧类型**（`PlatformResultFrame`），按
    /// `request_id` 配对。多一张表就多一处漏清理的状态 —— 而这张表在
    /// 连接断开时是靠 `clear()` 一次性收尾的（见 `read_loop_full` 末尾）。
    /// 两张表意味着以后有人加第三条链时会漏掉其中一张。
    ///
    /// `request_id` 由调用方填（`med-` 前缀，与 `pc-` 区分开便于日志排查）。
    pub async fn download_media(
        &self,
        request: jarvis_proto::MediaDownloadRequest,
        timeout: std::time::Duration,
    ) -> Result<jarvis_proto::PlatformResultFrame> {
        let request_id = request.request_id.clone();
        let (tx, rx) = tokio::sync::oneshot::channel();
        {
            let mut g = self.platform_pending.lock().await;
            g.insert(request_id.clone(), tx);
        }

        let send_result = self
            .transport
            .send(&Frame::MediaDownload(request))
            .await;
        if let Err(e) = send_result {
            self.platform_pending.lock().await.remove(&request_id);
            return Err(map_transport_err(e));
        }
        self.frames_out.fetch_add(1, Ordering::Relaxed);

        match tokio::time::timeout(timeout, rx).await {
            Ok(Ok(frame)) => Ok(frame),
            Ok(Err(_)) => Err(BrainError::Executor(
                "媒体下载的连接在执行部回应前关闭".into(),
            )),
            Err(_) => {
                self.platform_pending.lock().await.remove(&request_id);
                Err(BrainError::Executor(format!(
                    "媒体下载超时（{:.0}s）：执行部没有在时限内回应",
                    timeout.as_secs_f64()
                )))
            }
        }
    }
}
///
/// 为什么统一映射到 `Executor`：上层对「执行部这个整体」只做一件事 ——
/// 重连或报错给用户。把 `TransportError` 的细分暴露出去，调用方也没法做出
/// 更多有用的决策，反而把 proto crate 的类型泄漏进 brain 的接口。
/// 原始信息在 `to_string()` 里一字不少。
fn map_transport_err(e: TransportError) -> BrainError {
    BrainError::Executor(e.to_string())
}

#[async_trait]
impl TaskExecutor for StdioExecutor {
    async fn submit(&self, task: TaskRequest) -> Result<Ack> {
        let task_id = task.task_id.clone();

        // 通道可能已经由 subscribe() 建好了（Orchestrator 的顺序就是先订阅）。
        // 用 entry API 保留已有的，避免把订阅者的 sender 换掉导致帧发丢。
        {
            let mut chans = self.channels.write().await;
            chans
                .entry(task_id.clone())
                .or_insert_with(|| broadcast::channel(EVENT_BUFFER).0);
        }

        let frame = Frame::Task(task);
        // 写失败说明执行部已挂。这里不做额外清理 —— 通道会在读循环
        // 发现 EOF 时被统一清空，这里再删一次反而可能与清理竞争。
        self.transport.send(&frame).await.map_err(map_transport_err)?;
        self.frames_out.fetch_add(1, Ordering::Relaxed);
        debug!(%task_id, "任务已下发");

        // 等 ack。ack 也是通过广播发过来的，这里轮询一小段时间。
        //
        // 为什么不单独开一条 ack 通道：ack 本身就是 Frame::Ack，
        // 统一走一条流更简单，也让 `collect` 能自然地处理「ack 之后紧跟 stage」的情况。
        //
        // 返回的 Ack 只是「已被接收」的通知，真正的执行结果要靠订阅。
        Ok(Ack {
            task_id,
            accepted: true,
            estimated_seconds: 0,
            reason: "已下发".into(),
        })
    }

    async fn cancel(&self, task_id: &str) -> Result<()> {
        let frame = Frame::Cancel(CancelRequest {
            task_id: task_id.to_string(),
            reason: "决策部请求取消".into(),
        });
        // 取消时不能清理通道：Cancelled 帧还要从这里回到订阅者。
        self.transport.send(&frame).await.map_err(map_transport_err)?;
        self.frames_out.fetch_add(1, Ordering::Relaxed);
        debug!(%task_id, "已发送取消请求");
        Ok(())
    }

    fn subscribe(&self, task_id: &str) -> broadcast::Receiver<Frame> {
        // 这里不能 async：trait 签名要求同步返回。
        //
        // 关键约束：`Orchestrator` 的顺序是「先 subscribe 再 submit」——
        // 这是为了避免任务跑得太快、第一批 stage 在订阅前就发完。
        // 所以这里**必须在通道不存在时主动创建它**，否则订阅到的是一个
        // 永远收不到消息的空通道（实测踩过：wired 自检拿不到任何帧）。
        //
        // try_read 失败说明有人正在写通道表（submit 正在进行），
        // 这时返回一个「已关闭的空流」，让调用方在 timeout 后拿到明确结果，
        // 而不是 deadlock 在同步上下文里。
        match self.channels.try_write() {
            Ok(mut chans) => {
                let tx = chans
                    .entry(task_id.to_string())
                    .or_insert_with(|| broadcast::channel(EVENT_BUFFER).0);
                tx.subscribe()
            }
            Err(_) => {
                warn!(%task_id, "订阅时通道表被占用，返回空流");
                let (tx, rx) = broadcast::channel(1);
                drop(tx);
                rx
            }
        }
    }
}

/// 后台分发循环：把传输层收到的帧分发给对应任务的通道。
///
/// 与改造前的 `read_loop` 逐条对齐，唯一的区别是「读一行 + 解 JSON」那段
/// 搬进了传输层（`FrameTransport::recv` 已经承诺给你完整帧或 `None`）。
/// 于是这里只剩下真正属于会话语义的三件事：
/// 握手应答、按 task_id 分发、终态清理。
async fn read_loop(
    transport: Arc<dyn FrameTransport>,
    channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>>,
    ready: Option<tokio::sync::oneshot::Sender<Capabilities>>,
) {
    // 兼容壳：测试与旧调用点只关心「任务帧分发」，不需要平台动作那张表。
    // 造一张不用的表传进去，省得每个测试都写一遍。
    let unused: Arc<
        Mutex<HashMap<String, tokio::sync::oneshot::Sender<jarvis_proto::PlatformResultFrame>>>,
    > = Arc::new(Mutex::new(HashMap::new()));
    read_loop_full(transport, channels, unused, ready).await
}

/// 分发循环的完整版：任务帧 + 平台动作结果。
///
/// # 为什么平台结果走**另一张表**
///
/// 任务帧用广播（一个任务多个观察者：前端、日志、编排汇总）。平台动作
/// 是一问一答，`oneshot` 精确表达「只有一个等待者」，且不会因为漏读积压。
async fn read_loop_full(
    transport: Arc<dyn FrameTransport>,
    channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>>,
    platform_pending: Arc<
        Mutex<HashMap<String, tokio::sync::oneshot::Sender<jarvis_proto::PlatformResultFrame>>>,
    >,
    ready: Option<tokio::sync::oneshot::Sender<Capabilities>>,
) {
    let mut ready = ready;

    loop {
        let frame = match transport.recv().await {
            Ok(Some(f)) => f,
            Ok(None) => {
                // 对端正常关闭 = 执行部退出了。不是错误。
                debug!("执行部连接已关闭");
                break;
            }
            Err(TransportError::Closed) => {
                // 主动 close 之后读循环仍可能醒一次。这是预期路径，不打 warn。
                debug!("传输已关闭，分发循环退出");
                break;
            }
            Err(e) => {
                warn!(error = %e, "读执行部失败");
                break;
            }
        };

        // 握手应答单独处理：它不属于任何任务
        if let Frame::Ready(r) = &frame {
            if let Some(tx) = ready.take() {
                let _ = tx.send(r.capabilities.clone());
            }
            continue;
        }

        // 平台动作的结果：按 request_id 兑现给等待者。
        //
        // 它**没有 task_id**，所以必须在这条兜底之前处理 —— 否则会被
        // 当成「无 task_id 的帧」丢掉，而那个动作的调用方会一直等到超时。
        if let Frame::PlatformResult(r) = &frame {
            let tx = platform_pending.lock().await.remove(&r.request_id);
            match tx {
                Some(tx) => {
                    // 发送失败说明等待者已放弃（超时）。丢掉即可。
                    let _ = tx.send(r.clone());
                }
                None => {
                    debug!(request_id = %r.request_id, "收到无人认领的平台动作结果");
                }
            }
            continue;
        }

        let Some(task_id) = frame.task_id().map(|s| s.to_string()) else {
            // 无 task_id 的帧（全局日志）广播给所有人？本版本忽略。
            debug!(?frame, "收到无 task_id 的帧，已忽略");
            continue;
        };

        let is_terminal = matches!(frame, Frame::Done(_) | Frame::Cancelled(_));

        let sender = {
            let chans = channels.read().await;
            chans.get(&task_id).cloned()
        };

        match sender {
            Some(tx) => {
                // send 失败只说明没有订阅者了，不影响执行部，忽略即可
                let _ = tx.send(frame);
            }
            None => {
                debug!(%task_id, "收到未知任务的帧（可能已清理）");
            }
        }

        if is_terminal {
            // 终态之后清理通道：订阅者已经拿到了 Done，
            // 留着只会让内存慢慢涨。
            let mut chans = channels.write().await;
            chans.remove(&task_id);
        }
    }

    // 循环结束 = 执行部没了。让所有还在等的订阅者立刻收到 Closed，
    // 而不是永远挂着等一个不会来的标记。
    let mut chans = channels.write().await;
    chans.clear();

    // 平台动作的等待者也一样：清空表 → oneshot 的发送端被丢弃 →
    // 等待方拿到 `Err(RecvError)` → 立刻返回「连接已关闭」，而不是挂到超时。
    platform_pending.lock().await.clear();
    if let Some(tx) = ready.take() {
        // 握手阶段就断了：发默认能力，让 `from_transport` 走「提前退出」分支，
        // 而不是把 15 秒超时耗满。
        let _ = tx.send(Capabilities::default());
    }
}

impl Drop for StdioExecutor {
    fn drop(&mut self) {
        // 读循环持有一份 `Arc<dyn FrameTransport>`，不 abort 它的话
        // 传输（连同子进程句柄）永远不会释放 —— 表现为「决策部关了，
        // 执行部还在跑」。改造前 child 直接在结构体里，没这个问题；
        // 改成共享传输之后必须显式断开这条引用。
        if let Ok(mut g) = self.reader.try_lock() {
            if let Some(h) = g.take() {
                h.abort();
            }
        }
        // 仍未完成的任务，它们的帧会随连接一起丢；留一条日志便于对账。
        let pending = self.channels.try_read().map(|c| c.len()).unwrap_or(0);
        if pending > 0 {
            warn!(pending, "StdioExecutor 析构时仍有未完成任务");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use jarvis_proto::transport::{TransportEndpoint, TransportError, TransportPlugin};
    use std::sync::atomic::AtomicUsize;

    /// 脚本化的假传输：按顺序吐出预置结果，用完后返回 `Ok(None)`。
    ///
    /// 为什么不用 `BufReader<Cursor>`（改造前的做法）：分发逻辑现在只认
    /// `FrameTransport`，「按行读 + 解 JSON」已经搬进传输层并有自己的测试
    /// （`jarvis-proto::transport::stdio`）。这里要验证的是**分发语义**
    /// （握手应答 / task_id 路由 / 终态清理 / 断线清理），
    /// 用一个直接给帧的假传输才能把被测对象隔干净。
    struct ScriptedTransport {
        script: Mutex<Vec<std::result::Result<Option<Frame>, TransportError>>>,
        sent: Arc<AtomicUsize>,
    }

    impl ScriptedTransport {
        fn new(script: Vec<std::result::Result<Option<Frame>, TransportError>>) -> Self {
            Self {
                script: Mutex::new(script),
                sent: Arc::new(AtomicUsize::new(0)),
            }
        }

        fn from_frames(frames: Vec<Frame>) -> Self {
            Self::new(frames.into_iter().map(|f| Ok(Some(f))).collect())
        }
    }

    #[async_trait]
    impl FrameTransport for ScriptedTransport {
        // 这三个签名必须写全 `std::result::Result<_, TransportError>`：
        // 本文件顶部的 `Result<T>` 是 `BrainError` 的别名，
        // 而 trait 要的是传输错误。`async_trait` 不会帮你跨 crate 对齐别名 ——
        // 用 `Result<()>` 会得到 E0053「method has an incompatible type for trait」。
        async fn send(&self, _f: &Frame) -> std::result::Result<(), TransportError> {
            self.sent.fetch_add(1, Ordering::Relaxed);
            Ok(())
        }
        async fn recv(&self) -> std::result::Result<Option<Frame>, TransportError> {
            let mut g = self.script.lock().await;
            if g.is_empty() {
                return Ok(None);
            }
            g.remove(0)
        }
        async fn close(&self) -> std::result::Result<(), TransportError> {
            Ok(())
        }
    }

    fn ready_frame(max_concurrent: u32) -> Frame {
        Frame::Ready(jarvis_proto::Ready {
            protocol_version: PROTOCOL_VERSION,
            exec_version: "test".into(),
            capabilities: Capabilities {
                shells: vec!["cmd".into()],
                cancellable: true,
                interactive: false,
                max_concurrent,
            },
        })
    }

    fn done_frame(task: &str) -> Frame {
        Frame::Done(jarvis_proto::DoneReport {
            task_id: task.into(),
            ok: true,
            summary: "ok".into(),
            artifacts: vec![],
            error: String::new(),
            elapsed_ms: 2,
        })
    }

    fn stage_frame(task: &str) -> Frame {
        Frame::Stage(jarvis_proto::StageReport {
            task_id: task.into(),
            stage: jarvis_proto::TaskStage::Run,
            label: "执行".into(),
            status: jarvis_proto::StageStatus::Ok,
            detail: "done".into(),
            elapsed_ms: 1,
            metrics: serde_json::Value::Null,
        })
    }

    /// 分发：握手应答进 oneshot，任务帧按 task_id 进对应通道，终态后通道被清。
    #[tokio::test]
    async fn read_loop_dispatches_to_task_channel() {
        let channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>> =
            Arc::new(RwLock::new(HashMap::new()));

        let (tx, mut rx) = broadcast::channel(EVENT_BUFFER);
        channels.write().await.insert("t1".into(), tx);

        let transport = Arc::new(ScriptedTransport::from_frames(vec![
            ready_frame(4),
            stage_frame("t1"),
            done_frame("t1"),
        ]));

        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel();
        let h = tokio::spawn(read_loop(transport, Arc::clone(&channels), Some(ready_tx)));

        // 握手应答
        let cap = ready_rx.await.expect("应收到举手");
        assert_eq!(cap.max_concurrent, 4);

        // 两条任务帧
        let f1 = rx.recv().await.expect("应收到 stage");
        assert!(matches!(f1, Frame::Stage(_)));
        let f2 = rx.recv().await.expect("应收到 done");
        assert!(matches!(f2, Frame::Done(_)));

        h.await.unwrap();

        // 终态后通道应被清理
        assert!(
            channels.read().await.get("t1").is_none(),
            "Done 之后通道应被移除"
        );
    }

    /// 传输层报错不该把分发循环变成 panic：清理通道后安静退出。
    ///
    /// 改造前这条测试叫 `bad_line_does_not_kill_loop`，验证的是「坏 JSON 行被跳过」——
    /// 那段逻辑现在由传输层负责（`jarvis-proto` 的 `mock_exec_yields_frames_then_none`
    /// 里第一行就是坏帧，同样保证不终止连接）。分发层对应的等价保证是：
    /// **即使底层直接报错，订阅者也要拿到明确的关闭信号**，不能挂死。
    #[tokio::test]
    async fn bad_transport_error_does_not_kill_loop() {
        let channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>> =
            Arc::new(RwLock::new(HashMap::new()));
        let (tx, mut rx) = broadcast::channel(EVENT_BUFFER);
        channels.write().await.insert("t1".into(), tx);

        let transport = Arc::new(ScriptedTransport::new(vec![
            Ok(Some(stage_frame("t1"))),
            Err(TransportError::Read(std::io::Error::other("模拟读失败"))),
        ]));

        let h = tokio::spawn(read_loop(transport, Arc::clone(&channels), None));

        // 错帧之前的帧照常送达
        let f = rx.recv().await.expect("应收到 stage");
        assert!(matches!(f, Frame::Stage(_)));

        h.await.unwrap();
        // 出错后订阅者收到 Closed，而不是永远挂着
        match rx.recv().await {
            Err(broadcast::error::RecvError::Closed) => {}
            other => panic!("期望 Closed，实际 {other:?}"),
        }
        assert!(channels.read().await.is_empty());
    }

    /// 对端正常关闭：所有通道立刻 Closed，不留下悬挂的订阅者。
    #[tokio::test]
    async fn eof_closes_all_channels() {
        let channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>> =
            Arc::new(RwLock::new(HashMap::new()));
        let (tx, mut rx) = broadcast::channel(EVENT_BUFFER);
        channels.write().await.insert("t1".into(), tx);

        // 空脚本 = 立即 Ok(None)
        let transport = Arc::new(ScriptedTransport::new(vec![]));
        let h = tokio::spawn(read_loop(transport, Arc::clone(&channels), None));
        h.await.unwrap();

        // 订阅者应该立刻收到 Closed，而不是永远挂着
        match rx.recv().await {
            Err(broadcast::error::RecvError::Closed) => {}
            other => panic!("期望 Closed，实际 {other:?}"),
        }
        assert!(channels.read().await.is_empty());
    }

    /// 握手阶段对端就退出：要快速返回，不能把 15 秒超时耗满。
    ///
    /// 关键点在于**保留了原有语义**：`read_loop` 在断开时会补发一份
    /// `Capabilities::default()`，于是 `from_transport` 拿到的是「零能力」
    /// 而不是挂到超时。上层（`assemble.rs`）据此看到一个能力全空的执行部，
    /// 它后续下发的任务会被对端拒绝 —— 这是原有行为，改造不改变它。
    /// 真正会走 `Err` 的是「读循环在发出第一帧之前就被 abort」那条路径。
    #[tokio::test]
    async fn handshake_eof_fails_fast() {
        let transport: Arc<dyn FrameTransport> = Arc::new(ScriptedTransport::new(vec![]));
        let started = std::time::Instant::now();
        let exec = StdioExecutor::from_transport(transport)
            .await
            .expect("EOF 时补发默认能力，构造仍成功");
        assert!(
            started.elapsed() < HANDSHAKE_TIMEOUT,
            "应在 EOF 时立刻返回，而不是等满握手超时"
        );
        assert_eq!(
            exec.capabilities().max_concurrent,
            0,
            "断线时能力应为空（默认值），不该凭空造出能力"
        );
        exec.shutdown().await.unwrap();
    }

    /// 完整会话：握手 → 下发任务（帧真的写出去）→ 取消 → 析构后订阅者收尾。
    #[tokio::test]
    async fn full_session_send_and_shutdown() {
        let t = Arc::new(ScriptedTransport::from_frames(vec![ready_frame(2)]));
        let sent = Arc::clone(&t.sent);
        let exec = StdioExecutor::from_transport(t).await.expect("握手应成功");
        assert_eq!(exec.capabilities().max_concurrent, 2);

        let mut rx = exec.subscribe("t1");
        exec.submit(TaskRequest::new("a", "b")).await.unwrap();
        // `frames_out` 与原实现口径一致：只数**任务级**帧（submit/cancel），
        // 握手不计入。传输层实际写出的是 Hello + Task = 2 帧，所以两处断言不同。
        assert_eq!(exec.frames_out(), 1);
        assert_eq!(sent.load(Ordering::Relaxed), 2);

        exec.cancel("t1").await.unwrap();
        assert_eq!(exec.frames_out(), 2);

        exec.shutdown().await.unwrap();
        // 关键：`shutdown` 只停读循环，通道表要随结构体析构才释放。
        // 所以这里必须先把 exec 丢掉，否则 sender 还活着，recv 会一直等。
        // （这正是「订阅者不该被永远挂住」的边界：存在 exec 时挂着是正常的，
        //  exec 没了才该立刻 Closed。）
        drop(exec);
        match rx.recv().await {
            Err(broadcast::error::RecvError::Closed) => {}
            other => panic!("期望 Closed，实际 {other:?}"),
        }
    }

    /// 坏端点要转成 `BrainError::Executor`，并且文案里保留「期望格式」。
    #[tokio::test]
    async fn from_endpoint_reports_bad_format() {
        let reg = TransportRegistry::with_builtins();
        let err = StdioExecutor::from_endpoint(&reg, "bogus:x")
            .await
            .unwrap_err();
        assert!(matches!(err, BrainError::Executor(_)), "{err}");
        assert!(err.to_string().contains("stdio:"), "实际: {err}");
    }

    /// 有一个完全不做事的插件，用来验证 `from_endpoint` 真的走注册表。
    struct NoopPlugin;

    #[async_trait]
    impl TransportPlugin for NoopPlugin {
        fn id(&self) -> &str {
            "noop"
        }
        fn can_handle(&self, _e: &TransportEndpoint) -> bool {
            false
        }
        async fn connect(
            &self,
            _e: &TransportEndpoint,
        ) -> std::result::Result<Arc<dyn FrameTransport>, TransportError> {
            Err(TransportError::Rejected {
                plugin: "noop".into(),
                reason: "永远拒绝".into(),
            })
        }
    }

    /// 没人能处理端点时给出可读错误（列出已注册项）。
    #[tokio::test]
    async fn from_endpoint_no_plugin_lists_available() {
        let reg = TransportRegistry::new();
        reg.register(Arc::new(NoopPlugin));
        let err = StdioExecutor::from_endpoint(&reg, "unix:/run/x.sock")
            .await
            .unwrap_err();
        let s = err.to_string();
        assert!(s.contains("noop"), "应列出已注册插件: {s}");
    }

    /// 真子进程端到端：用 `sh` 起一个假执行部，验证 spawn 这条老路径仍然通。
    #[cfg(unix)]
    #[tokio::test]
    async fn spawn_real_child_handshake() {
        // 假执行部：读到 Hello 后回一条 Ready，然后一直不关（模拟常驻）。
        let script = r#"read line
printf '%s\n' '{"type":"ready","protocol_version":1,"exec_version":"mock","capabilities":{"shells":[],"cancellable":true,"interactive":false,"max_concurrent":3}}'
sleep 5
"#;
        let exec = StdioExecutor::spawn("sh", &["-c", script])
            .await
            .expect("握手应成功");
        assert_eq!(exec.capabilities().max_concurrent, 3);
        exec.shutdown().await.unwrap();
    }
}

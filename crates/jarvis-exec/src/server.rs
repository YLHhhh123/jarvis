//! stdio 服务端：读一行 → 解析帧 → 处理 → 写一行。
//!
//! **本模块唯一不能被破坏的性质：`serve` 循环永不被单个任务阻塞。**
//!
//! 如果在这里 `await` 一个 5 分钟的命令，那么：
//! - 收不到 `Frame::Cancel`（控制消息排在读循环后面，永远轮不到）；
//! - 阶段汇报发不出去（写端也在同一条被堵住的路上）；
//! - 第二条任务无法下发。
//!
//! 所以执行动作一律 `tokio::spawn` 出去，回写走一条 mpsc 通道，
//! 由主循环 `select!` 统一 flush。写端只在这一个任务里被触碰，
//! 天然避免了「两条任务同时往 stdout 写半行 JSON」这种撕裂。

use crate::kernel::error::{ExecError, Result};
use crate::kernel::process::{CancelToken, ProcessTable};
use crate::plugin::registry::BackendRegistry;
use crate::runner::{ExecResult, RunOptions, Runner, StageRecord, StageSink};
use jarvis_proto::{
    encode, Ack, Cancelled, Capabilities, DoneReport, Frame, Hello, LogLine, ProtoError,
    ProtoErrorKind, Ready, StageReport, TaskRequest, PROTOCOL_VERSION,
};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use tokio::io::{AsyncBufRead, AsyncBufReadExt, AsyncWrite, AsyncWriteExt};
use tokio::sync::mpsc;

/// 出站通道容量。太小会在突发阶段汇报时阻塞 worker；太大只是占内存。
const OUTBOUND_CAPACITY: usize = 512;

/// 执行部版本号，握手时自报。
pub const EXEC_VERSION: &str = env!("CARGO_PKG_VERSION");

/// 把任意 sink 转成「写进出站通道」。
///
/// 用 `try_send` 而不是 `send`：阶段回调跑在子进程监控的热路径上，
/// 这里如果被背压阻塞，会把 `child.wait()` 的推进也拖住。
/// 满了就丢一条阶段（并计入 dropped），丢进度好过卡住执行。
pub struct ChannelSink {
    tx: mpsc::Sender<Frame>,
    task_id: String,
    dropped: Arc<AtomicU64>,
}

impl std::fmt::Debug for ChannelSink {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ChannelSink")
            .field("task_id", &self.task_id)
            .field("dropped", &self.dropped.load(Ordering::Relaxed))
            .finish_non_exhaustive()
    }
}

impl ChannelSink {
    pub fn new(tx: mpsc::Sender<Frame>, task_id: impl Into<String>) -> Self {
        Self {
            tx,
            task_id: task_id.into(),
            dropped: Arc::new(AtomicU64::new(0)),
        }
    }

    fn push(&self, frame: Frame) {
        if let Err(e) = self.tx.try_send(frame) {
            let n = self.dropped.fetch_add(1, Ordering::Relaxed) + 1;
            tracing::warn!(error = %e, dropped = n, "出站通道繁忙，丢弃一帧");
        }
    }
}

impl StageSink for ChannelSink {
    fn on_stage(&self, rec: StageRecord) {
        self.push(Frame::Stage(StageReport {
            task_id: self.task_id.clone(),
            stage: rec.stage,
            label: rec.stage.label().to_string(),
            status: rec.status,
            detail: rec.detail,
            elapsed_ms: rec.elapsed_ms,
            metrics: serde_json::Value::Null,
        }));
    }

    fn finish(&self, task_id: &str, result: ExecResult) {
        // 把「最终输出」也带出去：决策部需要 stdout 才能给用户看结果。
        // 用 Log 帧承载（OutputChunk 是流式用途，这里是一次性收尾）。
        if !result.stdout.is_empty() {
            self.push(Frame::Output(jarvis_proto::OutputChunk {
                task_id: task_id.to_string(),
                stream: "stdout".into(),
                text: result.stdout.clone(),
            }));
        }
        if !result.stderr.is_empty() {
            self.push(Frame::Output(jarvis_proto::OutputChunk {
                task_id: task_id.to_string(),
                stream: "stderr".into(),
                text: result.stderr.clone(),
            }));
        }

        self.push(Frame::Done(DoneReport {
            task_id: task_id.to_string(),
            ok: result.ok,
            summary: result.summary_line(),
            artifacts: Vec::new(),
            error: if result.ok {
                String::new()
            } else {
                // 失败时把 stderr 尾部带上，方便决策部直接引用而不必再查 Output。
                tail_of(&result.stderr, 800)
            },
            elapsed_ms: result.elapsed_ms,
        }));
    }
}

/// 取字符串尾部至多 n 字节，保证落在 char 边界上（否则会切碎 UTF-8）。
fn tail_of(s: &str, n: usize) -> String {
    if s.len() <= n {
        return s.to_string();
    }
    let mut start = s.len() - n;
    while start < s.len() && !s.is_char_boundary(start) {
        start += 1;
    }
    s[start..].to_string()
}

/// stdio 执行服务端。
///
/// 两种构造方式：
/// - [`ExecServer::from_registry`]：推荐。任务按注册表路由到合适的后端。
/// - [`ExecServer::new`]：兼容层（内部自动包一个只含 local 后端的注册表）。
pub struct ExecServer {
    /// 任务路由表。`on_task` 靠它决定「这条给谁跑」。
    registry: Arc<BackendRegistry>,
    table: Arc<ProcessTable>,
    tx: mpsc::Sender<Frame>,
    rx: mpsc::Receiver<Frame>,
    /// 握手是否完成。未握手就下发 Task 属于协议违规，要回 Error。
    handshaked: bool,
    /// 累计处理的任务数，仅用于日志。
    tasks_handled: u64,
    /// 媒体下载后端（可选）。
    ///
    /// # 为什么它在这里而不是注册表里
    ///
    /// `BackendRegistry::aggregate_capabilities` 会取各后端 `max_concurrent`
    /// 的**最小值**进 `Ready` 帧。下载不是任务，它不占并发槽 —— 把它注册
    /// 进去（`default` 是 1）会让整个执行部自报「只能并发 1」，
    /// 那是一次静默的能力退化。所以它由 server 直接持有。
    ///
    /// `None` 时 `Frame::MediaDownload` 会拿到一条明确的 `ok=false`
    /// （「执行部没有装配 media 后端」），而不是静默丢弃让宿主等到超时。
    media: Option<Arc<crate::builtin::media::MediaBackend>>,
}

impl std::fmt::Debug for ExecServer {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ExecServer")
            .field("registry", &self.registry)
            .field("active_tasks", &self.table.len())
            .field("handshaked", &self.handshaked)
            .field("tasks_handled", &self.tasks_handled)
            .finish_non_exhaustive()
    }
}

impl ExecServer {
    /// 用注册表构造。任务按 `registry.route(&task)` 路由。
    pub fn from_registry(registry: Arc<BackendRegistry>, table: Arc<ProcessTable>) -> Self {
        let (tx, rx) = mpsc::channel(OUTBOUND_CAPACITY);
        Self {
            registry,
            table,
            tx,
            rx,
            handshaked: false,
            tasks_handled: 0,
            media: None,
        }
    }

    /// 兼容层：只给一个 Runner，内部构造「仅 local」的注册表。
    ///
    /// 行为与旧版完全一致（不配 MCP = 只有本地执行）。
    /// 新代码请用 [`ExecServer::from_registry`]：它能挂多个后端。
    ///
    /// 并发数从 `table.max_concurrent()` 读，而不是写死 4 ——
    /// 否则 `--max-concurrent` 改了配置却不生效（历史上踩过这个 bug）。
    #[deprecated(
        note = "请用 ExecServer::from_registry：它支持多后端路由；本构造只挂 local 后端"
    )]
    pub fn new(runner: Runner, table: Arc<ProcessTable>) -> Self {
        let max = table.max_concurrent();
        let registry = Arc::new(BackendRegistry::new());
        registry.register(Arc::new(crate::builtin::local::LocalBackend::new(
            Arc::new(runner),
        )
        .with_max_concurrent(max)));
        Self::from_registry(registry, table)
    }

    /// 同 [`ExecServer::new`]，但不触发 deprecated 告警（crate 内部使用）。
    ///
    /// 只在测试里用到：生产代码应当明确选择 `from_registry`（多后端）
    /// 或 `new`（兼容层）。留着它让测试不必写 `#[allow(deprecated)]`。
    #[cfg(test)]
    pub(crate) fn new_local(runner: Runner, table: Arc<ProcessTable>) -> Self {
        let max = table.max_concurrent();
        let registry = Arc::new(BackendRegistry::new());
        registry.register(Arc::new(
            crate::builtin::local::LocalBackend::new(Arc::new(runner))
                .with_max_concurrent(max),
        ));
        Self::from_registry(registry, table)
    }

    /// 访问注册表（诊断 / 动态加后端时用）。
    pub fn registry(&self) -> &Arc<BackendRegistry> {
        &self.registry
    }

    /// 装一个媒体下载后端（`Frame::MediaDownload` 的执行体）。
    ///
    /// # 为什么是 builder 而不是构造参数
    ///
    /// 现有的三处 `ExecServer::from_registry` 调用点（`jarvis exec`、
    /// `jarvis exec --listen`、以及一堆测试）都不关心下载。做成构造参数
    /// 会逼它们全部多传一个 `None`，而那个 `None` 在可读性上是纯噪音。
    ///
    /// 不装时该帧拿到明确的 `ok=false`（见 `on_media_download`）——
    /// 与「装了但没有文件系统权限」是两件可区分的事。
    pub fn with_media(mut self, media: crate::builtin::media::MediaBackend) -> Self {
        self.media = Some(Arc::new(media));
        self
    }

    /// 有没有装媒体后端（诊断 / 测试用）。
    pub fn has_media(&self) -> bool {
        self.media.is_some()
    }

    /// 方便调用方自己持有出站端（比如同时接一个 tracer）。
    pub fn sender(&self) -> mpsc::Sender<Frame> {
        self.tx.clone()
    }

    /// 收一条出站帧。**集成测试用**（`tests/` 里的外部 crate 拿不到私有字段）。
    ///
    /// 返回 `None` 表示出站通道已关闭（执行部这边没有写端了）。
    /// 生产代码不该用它 —— 正常路径是 `serve()` 自己排空通道。
    pub async fn recv_frame(&mut self) -> Option<Frame> {
        self.rx.recv().await
    }

    /// 跑 stdio 循环。
    pub async fn serve<R, W>(&mut self, stdin: R, mut stdout: W) -> Result<()>
    where
        R: AsyncBufRead + Unpin,
        W: AsyncWrite + Unpin,
    {
        let mut lines = stdin.lines();

        loop {
            tokio::select! {
                // 优先处理出站：阶段汇报是用户能感知到「还活着」的唯一证据，
                // 让它们在通道里积压比让输入多等几十毫秒更糟。
                biased;

                Some(frame) = self.rx.recv() => {
                    self.write_frame(&mut stdout, &frame).await?;
                }

                line = lines.next_line() => {
                    let line = match line {
                        Ok(Some(l)) => l,
                        Ok(None) => {
                            // stdin EOF：决策部关了管道。
                            //
                            // **不能直接 return** —— 这会把正在跑的任务连同
                            // 它们的后续 Stage / Done 帧一起丢掉（实测踩过：
                            // 客户端拿到的帧序列只有 accept + run，永远等不到 done）。
                            //
                            // 正确做法：转入「只发出、不再读入」的收尾模式，
                            // 把通道里的帧排空直到所有任务结束或超时。
                            tracing::info!("stdin 已关闭，进入收尾（等待运行中任务结束）");
                            self.drain_until_quiet(&mut stdout).await?;
                            tracing::info!("收尾完成，执行部退出");
                            return Ok(());
                        }
                        Err(e) => {
                            let err = ExecError::Protocol(format!("读取 stdin 失败：{e}"));
                            let _ = self
                                .write_frame(
                                    &mut stdout,
                                    &Frame::Error(ProtoError {
                                        task_id: String::new(),
                                        code: err.code(),
                                        message: err.to_string(),
                                    }),
                                )
                                .await;
                            return Err(err);
                        }
                    };
                    self.handle_line(&line).await?;
                }
            }
        }
    }

    /// 收尾：只发出、不再读入，直到所有任务结束或超时。
    ///
    /// 判停条件：
    /// * `table` 里没有运行中的任务，且通道已空 → 可以退
    /// * 连续 `QUIET_ROUNDS` 次 `recv` 都没拿到帧且无任务 → 可以退
    /// * 总时长超过 `DRAIN_TIMEOUT` → 强制退（避免客户端已经死掉时挂住）
    ///
    /// 为什么用「静默轮次」而不是「等一个明确的完成信号」：
    /// 执行部不知道决策部一共发了几个任务（可能发完两个就关了 stdin），
    /// 所以只能靠「任务表空 + 通道静默」来猜。多等几轮代价很小，
    /// 少等一轮就可能丢帧。
    async fn drain_until_quiet<W: AsyncWrite + Unpin>(
        &mut self,
        stdout: &mut W,
    ) -> Result<()> {
        const QUIET_ROUNDS: u32 = 3;
        const DRAIN_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(120);

        let deadline = tokio::time::Instant::now() + DRAIN_TIMEOUT;
        let mut quiet = 0u32;

        loop {
            // 先看还有没有活着的任务
            let active = self.table.list().len();
            if active == 0 && quiet >= QUIET_ROUNDS {
                return Ok(());
            }
            if tokio::time::Instant::now() >= deadline {
                tracing::warn!(
                    active,
                    "收尾超时，仍有任务未结束（其结果可能不完整）"
                );
                return Ok(());
            }

            // 短暂等待通道；拿到帧就写出，拿不到就累计静默轮次
            let got = tokio::time::timeout(
                std::time::Duration::from_millis(100),
                self.rx.recv(),
            )
            .await;

            match got {
                Ok(Some(frame)) => {
                    quiet = 0;
                    self.write_frame(stdout, &frame).await?;
                }
                Ok(None) => {
                    // 通道关闭 = 所有 sender 都没了，任务确实结束了
                    return Ok(());
                }
                Err(_) => {
                    // 超时没帧
                    quiet += 1;
                }
            }
        }
    }

    /// 写一帧。所有写操作都从这里过，保证不会出现半行。
    async fn write_frame<W: AsyncWrite + Unpin>(        &self,
        stdout: &mut W,
        frame: &Frame,
    ) -> Result<()> {
        let line = encode(frame).map_err(|e| ExecError::Protocol(e.to_string()))?;
        stdout.write_all(line.as_bytes()).await.map_err(|e| {
            if e.kind() == std::io::ErrorKind::BrokenPipe {
                ExecError::ChannelClosed("决策部已关闭读端".into())
            } else {
                ExecError::Io(e)
            }
        })?;
        // 逐帧 flush：决策部多半是「读到一行就渲染」，
        // 攒着不 flush 会让整个进度条看起来是卡死的。
        stdout.flush().await?;
        Ok(())
    }

    /// 处理一行。**不接触 stdout**：所有回帧进通道，由主循环统一写，
    /// 这样写端只被一个任务持有，不会出现两条任务交错写半行。
    async fn handle_line(&mut self, line: &str) -> Result<()> {
        // 这里无法拿到 stdout，所以把 reply 直接塞进出站通道由主循环写。
        match jarvis_proto::decode(line) {
            Ok(frame) => self.dispatch(frame),
            Err(ProtoErrorKind::Empty) => Ok(()),
            Err(e) => {
                self.reply(Frame::Error(ProtoError {
                    task_id: String::new(),
                    code: 4000,
                    message: format!("帧解析失败：{e}"),
                }));
                Ok(())
            }
        }
    }

    /// 处理一条已解析的帧。**不做任何 await**，因此绝不会阻塞读循环。
    pub fn dispatch(&mut self, frame: Frame) -> Result<()> {
        match frame {
            Frame::Hello(h) => self.on_hello(h),
            Frame::Task(t) => self.on_task(t),
            Frame::Cancel(c) => self.on_cancel(c),
            // 平台动作：宿主是发起方，执行部是执行方。
            //
            // # 为什么 spawn 出去
            //
            // 适配器调用是一次真实网络请求（可能几十毫秒，也可能 15 秒超时）。
            // 在 dispatch 里 await 它会堵住读循环 —— 那正是本模块开头那条
            // 「serve 永不被单个任务阻塞」的铁律，`Task` 也是这么处理的。
            Frame::PlatformCall(c) => self.on_platform_call(c),
            // 媒体下载：宿主能力里唯一需要执行部的一个。
            //
            // 它**不是平台动作**：语义词完全不同（「把这个 URL 落到本地文件」
            // 与「把这个动作发给某个平台的适配器」）。所以是独立的帧与独立的
            // 分发分支，不是 `PlatformCall` 上的一条 if。
            Frame::MediaDownload(d) => self.on_media_download(d),
            // 适配器表的下游副本：决策部收 HTTP 报到，推给这里。
            Frame::AdapterUpsert(u) => self.on_adapter_upsert(u),
            Frame::AdapterRemove(r) => self.on_adapter_remove(r),
            Frame::Answer(_) => {
                // 本版本执行部不发 Ask，因此 Answer 属于无效帧；记录但不打断会话。
                self.reply(Frame::Log(LogLine {
                    task_id: String::new(),
                    level: "warn".into(),
                    text: "收到 Answer，但当前执行部没有待回答的问题".into(),
                }));
                Ok(())
            }
            other => {
                // 决策部发来执行部方向以外的帧 = 上层编程错误，回 Error 让它尽早暴露。
                self.reply(Frame::Error(ProtoError {
                    task_id: other.task_id().unwrap_or_default().to_string(),
                    code: 4001,
                    message: format!("执行部不接受 {:?} 帧", std::mem::discriminant(&other)),
                }));
                Ok(())
            }
        }
    }

    /// 记一条适配器上线 / 心跳。
    ///
    /// # 为什么不需要握手前置
    ///
    /// 推送发生在决策部启动时的装配阶段，那时它可能还没给执行部发 Hello。
    /// 拒掉它会让「适配器表永远是空的」，而症状是「动作选路失败」——
    /// 离真实原因很远。这条帧只是簿记，不执行任何外部动作。
    fn on_adapter_upsert(&mut self, upsert: jarvis_proto::AdapterUpsert) -> Result<()> {
        // adapter 后端没装配时也要回一条明确的 ok:false —— 静默会让决策部
        // 以为推送成功，而动作会全部失败。
        let Some(adapter) = self
            .registry
            .get("adapter")
            .as_deref()
            .and_then(|b| b.as_adapter())
            .map(|a| a.table_handle())
        else {
            self.reply(Frame::AdapterUpsertOk(jarvis_proto::AdapterUpsertOk {
                id: upsert.id,
                known: 0,
            }));
            tracing::warn!("收到适配器推送，但执行部没有装配 adapter 后端");
            return Ok(());
        };

        let endpoint = crate::builtin::adapter::AdapterEndpoint::new(
            upsert.id.clone(),
            upsert.platform.clone(),
            upsert.base_url.clone(),
        )
        .with_actions(upsert.actions.iter().cloned());
        let saved = adapter.register(endpoint);
        tracing::info!(
            adapter = %saved.id,
            platform = %saved.platform,
            actions = saved.actions.len(),
            "适配器已在执行部登记"
        );

        self.reply(Frame::AdapterUpsertOk(jarvis_proto::AdapterUpsertOk {
            id: saved.id,
            known: adapter.len(),
        }));
        Ok(())
    }

    /// 适配器下线。
    fn on_adapter_remove(&mut self, remove: jarvis_proto::AdapterRemove) -> Result<()> {
        if let Some(adapter) = self
            .registry
            .get("adapter")
            .as_deref()
            .and_then(|b| b.as_adapter())
            .map(|a| a.table_handle())
        {
            let removed = adapter.unregister(&remove.id);
            tracing::info!(adapter = %remove.id, removed, "适配器已从执行部移除");
            self.reply(Frame::AdapterUpsertOk(jarvis_proto::AdapterUpsertOk {
                id: remove.id,
                known: adapter.len(),
            }));
        }
        Ok(())
    }

    /// 处理一次平台动作调用。
    ///
    /// # 与 `on_task` 的三处不同
    ///
    /// 1. **不需要握手前置**？—— 需要，同样检查。平台动作会真的发消息出去，
    ///    未握手就执行等于「一个不知道对面是谁的进程在发消息」。
    /// 2. **不需要压进 `ProcessTable`**：动作不是任务，它没有 pid、不需要
    ///    取消（HTTP 请求取消的语义是「不再等」，收益为零），也不会跑几分钟。
    ///    压进去只会让 `max_concurrent` 被这些短请求占满。
    /// 3. **失败不变成 `ProtoError`**：动作失败是业务结果，回
    ///    `PlatformResult{ok:false}`。回 `ProtoError` 会让宿主的等待表
    ///    等到超时，报出与真实原因无关的错。
    fn on_platform_call(&mut self, call: jarvis_proto::PlatformCallRequest) -> Result<()> {
        let request_id = call.request_id.clone();
        if !self.handshaked {
            self.reply(Frame::PlatformResult(jarvis_proto::PlatformResultFrame {
                request_id,
                ok: false,
                result: serde_json::Value::Null,
                error: "未握手：执行部还没完成 Hello/Ready 往返".into(),
            }));
            return Ok(());
        }

        let backend = self.registry.get("adapter");
        let tx = self.tx.clone();

        tokio::spawn(async move {
            let frame = match backend.as_deref().and_then(|b| b.as_adapter()) {
                Some(a) => Frame::PlatformResult(a.call_action(&call).await),
                None => Frame::PlatformResult(jarvis_proto::PlatformResultFrame {
                    request_id: call.request_id.clone(),
                    ok: false,
                    result: serde_json::Value::Null,
                    error: "执行部没有装配 adapter 后端（平台能力未启用）".into(),
                }),
            };
            // 通道繁忙时丢弃会**让宿主等到超时**，所以这里用 `send` 等一会
            // （`try_send` 在容量 512 的通道上几乎不会满；真满了说明出站
            // 已经严重积压，等几十毫秒比丢帧好）。
            if let Err(e) = tx.send(frame).await {
                tracing::warn!(error = %e, "回平台动作结果失败（通道已关闭）");
            }
        });

        Ok(())
    }

    fn reply(&self, frame: Frame) {
        if let Err(e) = self.tx.try_send(frame) {
            tracing::warn!(error = %e, "回帧失败（通道繁忙或已关闭）");
        }
    }

    /// 处理一次媒体下载。
    ///
    /// # 与 `on_platform_call` 的三处相同、一处不同
    ///
    /// 相同：要握手前置、要 `spawn`（下载可能几秒，不能堵读循环）、
    /// 失败不变成 `ProtoError`（应答复用 `PlatformResultFrame`，
    /// 宿主按 `request_id` 配对）。
    ///
    /// 不同：它**不占 `ProcessTable`** 且**不看注册表** —— 下载没有任务
    /// 语义，也不需要「哪个后端支持它」这个问题（只有一个实现）。
    ///
    /// # 为什么没装后端时要回帧
    ///
    /// 不回帧 = 宿主等到超时，报「等了 20 秒」这种与真实原因无关的错。
    /// 而真实原因（「这个部署没开下载」）本来是可以用一句话说清的。
    fn on_media_download(&mut self, req: jarvis_proto::MediaDownloadRequest) -> Result<()> {
        let request_id = req.request_id.clone();
        if !self.handshaked {
            self.reply(Frame::PlatformResult(jarvis_proto::PlatformResultFrame {
                request_id,
                ok: false,
                result: serde_json::Value::Null,
                error: "未握手：执行部还没完成 Hello/Ready 往返".into(),
            }));
            return Ok(());
        }

        let media = self.media.clone();
        let tx = self.tx.clone();

        tokio::spawn(async move {
            let frame = match media {
                Some(m) => m.download(&req).await,
                None => jarvis_proto::PlatformResultFrame {
                    request_id: req.request_id.clone(),
                    ok: false,
                    result: serde_json::Value::Null,
                    error: "[media_unavailable] 执行部没有装配 media 后端\
                            （`ExecServer::with_media` 未调用），media.download 不可用"
                        .into(),
                },
            };
            // 与平台动作同口径：用 `send` 而不是 `try_send` —— 通道满时
            // 丢弃会让宿主等到超时，等几十毫秒比丢帧好。
            if let Err(e) = tx.send(Frame::PlatformResult(frame)).await {
                tracing::warn!(error = %e, "回媒体下载结果失败（通道已关闭）");
            }
        });

        Ok(())
    }

    fn on_hello(&mut self, h: Hello) -> Result<()> {
        if let Err(e) = jarvis_proto::check_version(h.protocol_version) {
            self.reply(Frame::Error(ProtoError {
                task_id: String::new(),
                code: 4002,
                message: e.to_string(),
            }));
            // 版本不匹配是硬错误：继续跑只会产出两边都看不懂的字段。
            return Err(ExecError::Protocol(e.to_string()));
        }
        self.handshaked = true;
        tracing::info!(brain = %h.brain_version, level = ?h.report_level, "握手完成");

        // 能力从注册表汇总，而不是写死。
        //
        // 为什么 `max_concurrent` 用「后端最小值」而不是 `table.max_concurrent()`：
        // 前者是「无论任务落到哪个后端都能承受」的保守值，
        // 后者只是本地进程表的上限 —— 挂着 MCP 后端时后者会撒谎。
        // 两者取小：既要尊重运维设的硬顶，也不能超过后端的真实承受力。
        let agg = crate::describe_registry_capabilities(&self.registry);
        let max_concurrent = agg
            .max_concurrent
            .min(self.table.max_concurrent() as u32);
        self.reply(Frame::Ready(Ready {
            protocol_version: PROTOCOL_VERSION,
            exec_version: EXEC_VERSION.to_string(),
            capabilities: Capabilities {
                shells: agg.shells,
                cancellable: agg.cancellable,
                // 本版本不实现 Ask/Answer 往返，如实上报。
                interactive: agg.interactive,
                max_concurrent,
            },
        }));
        Ok(())
    }

    fn on_task(&mut self, t: TaskRequest) -> Result<()> {
        if !self.handshaked {
            self.reply(Frame::Ack(Ack {
                task_id: t.task_id.clone(),
                accepted: false,
                estimated_seconds: 0,
                reason: "未握手".into(),
            }));
            return Ok(());
        }

        // ---- 路由：谁该跑这条任务 ----
        //
        // 旧版直接按「annotation 就是命令」解析；现在先问注册表。
        // 没有后端能处理时**必须明确报错**，不能静默返回 ——
        // 决策部的状态机会一直等 Done。
        let Some(backend) = self.registry.route(&t) else {
            let reason = format!(
                "没有能处理该任务的后端（已注册 {} 个）。\
                 annotation 应为一行命令、`mcp:<server>.<tool> {{...}}` 或 `http:...`；实际：{}",
                self.registry.len(),
                t.annotation.trim().chars().take(80).collect::<String>()
            );
            tracing::warn!(task_id = %t.task_id, "{}", reason);
            self.reply(Frame::Ack(Ack {
                task_id: t.task_id.clone(),
                accepted: false,
                estimated_seconds: 0,
                reason: reason.clone(),
            }));
            self.reply(Frame::Done(DoneReport {
                task_id: t.task_id.clone(),
                ok: false,
                summary: "任务未被执行".into(),
                artifacts: Vec::new(),
                error: reason,
                elapsed_ms: 0,
            }));
            return Ok(());
        };

        // ---- 接单前自查 ----
        //
        // 旧版在协议层先解析命令，解析失败就 Ack(false) + Done。
        // 现在解析在后端内部，协议层看不到 —— 用 preflight 把这一步补回来，
        // 保证决策部的状态机闭环不变（先 Ack 再 Done，绝不会「Ack 了却永远等不到 Done」）。
        if let Err(e) = backend.preflight(&t) {
            let reason = e.to_string();
            tracing::warn!(task_id = %t.task_id, backend = %backend.id(), "{}", reason);
            self.reply(Frame::Ack(Ack {
                task_id: t.task_id.clone(),
                accepted: false,
                estimated_seconds: 0,
                reason: reason.clone(),
            }));
            self.reply(Frame::Done(DoneReport {
                task_id: t.task_id.clone(),
                ok: false,
                summary: "任务未被执行".into(),
                artifacts: Vec::new(),
                error: reason,
                elapsed_ms: 0,
            }));
            return Ok(());
        }

        let sink = Arc::new(ChannelSink::new(self.tx.clone(), t.task_id.clone()));
        let spawned = self.table.spawn_backend(
            t.task_id.clone(),
            Arc::clone(&backend),
            t.clone(),
            sink,
        );

        match spawned {
            Ok(_token) => {
                self.tasks_handled += 1;
                self.reply(Frame::Ack(Ack {
                    task_id: t.task_id.clone(),
                    accepted: true,
                    estimated_seconds: 0,
                    reason: format!(
                        "开始执行（后端 {} / {}）",
                        backend.id(),
                        backend.capability()
                    ),
                }));
            }
            Err(e) => {
                self.reply(Frame::Ack(Ack {
                    task_id: t.task_id.clone(),
                    accepted: false,
                    estimated_seconds: 0,
                    reason: e.to_string(),
                }));
                self.reply(Frame::Done(DoneReport {
                    task_id: t.task_id.clone(),
                    ok: false,
                    summary: "任务未被接受".into(),
                    artifacts: Vec::new(),
                    error: e.to_string(),
                    elapsed_ms: 0,
                }));
            }
        }
        Ok(())
    }

    fn on_cancel(&mut self, c: jarvis_proto::CancelRequest) -> Result<()> {
        let table = Arc::clone(&self.table);
        let tx = self.tx.clone();
        let task_id = c.task_id.clone();
        let reason = c.reason.clone();

        // cancel_with_snapshot 是 async（内部要发 oneshot），但正等表锁的时间极短。
        // 为了保持 dispatch 不 await，扔到独立任务里执行；
        // 出站顺序仍然是「Cancel 引发的 Cancelled 在后续阶段之后」，符合预期。
        tokio::spawn(async move {
            match table.cancel_with_snapshot(&task_id).await {
                Some(out) => {
                    let _ = tx
                        .send(Frame::Cancelled(Cancelled {
                            task_id: out.task_id.clone(),
                            // 已完成阶段要回传：这些工作是用户已经看到的，不能凭空消失。
                            completed_stages: out.completed_stages,
                        }))
                        .await;
                    let _ = tx
                        .send(Frame::Log(LogLine {
                            task_id: out.task_id,
                            level: "info".into(),
                            text: format!("已取消（pid={}，原因：{reason}）", out.pid),
                        }))
                        .await;
                }
                None => {
                    let _ = tx
                        .send(Frame::Log(LogLine {
                            task_id,
                            level: "warn".into(),
                            text: "取消请求指向不存在的任务".into(),
                        }))
                        .await;
                }
            }
        });
        Ok(())
    }
}

/// 一次性运行（不起 stdio 循环），给测试与嵌入式调用用。
pub async fn run_once(
    runner: &Runner,
    program: &str,
    args: &[String],
) -> Result<ExecResult> {
    runner
        .run_with(
            program,
            args,
            RunOptions {
                cancel: None,
                pid_slot: None,
                on_stage: &|_r| {},
            },
        )
        .await
}

/// 便捷：给定 token 与 runner，跑一条命令并返回结果（供上层自建控制流）。
pub async fn run_cancellable(
    runner: &Runner,
    program: &str,
    args: &[String],
    cancel: CancelToken,
    sink: Arc<dyn StageSink>,
    task_id: &str,
) -> Result<ExecResult> {
    let sink_for_stage = Arc::clone(&sink);
    let task_id_owned = task_id.to_string();
    let res = runner
        .run_with(
            program,
            args,
            RunOptions {
                cancel: Some(cancel),
                pid_slot: None,
                on_stage: &move |r: StageRecord| sink_for_stage.on_stage(r),
            },
        )
        .await?;
    sink.finish(&task_id_owned, res.clone());
    Ok(res)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::sandbox::Sandbox;
    use jarvis_proto::TaskStage;
    use std::time::Duration;

    fn server() -> ExecServer {
        let runner = Runner::new(
            Sandbox::new(std::env::temp_dir()).with_timeout(Duration::from_secs(10)),
        )
        .unwrap();
        ExecServer::new_local(runner, Arc::new(ProcessTable::new(4)))
    }

    #[test]
    fn tail_of_respects_char_boundary() {
        let s = "中文中文中文中文";
        let t = tail_of(s, 7);
        // 不 panic 且是合法子串即可
        assert!(s.ends_with(&t));
        assert!(!t.is_empty());
    }

    // ---- 路由相关（新增） ----

    #[tokio::test]
    async fn no_backend_reports_error_not_silence() {
        // 空注册表：必须 Ack(false) + Done，不能静默。
        let mut s = ExecServer::from_registry(
            Arc::new(BackendRegistry::new()),
            Arc::new(ProcessTable::new(4)),
        );
        s.dispatch(Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: "t".into(),
            report_level: Default::default(),
        }))
        .unwrap();
        let _ = s.rx.try_recv(); // Ready

        let t = TaskRequest::new("x", "echo hi");
        let tid = t.task_id.clone();
        s.dispatch(Frame::Task(t)).unwrap();

        match s.rx.try_recv().expect("应有 Ack") {
            Frame::Ack(a) => {
                assert!(!a.accepted);
                assert_eq!(a.task_id, tid);
                assert!(a.reason.contains("没有能处理该任务的后端"), "{}", a.reason);
            }
            o => panic!("期望 Ack，实际 {o:?}"),
        }
        match s.rx.try_recv().expect("应有 Done") {
            Frame::Done(d) => {
                assert!(!d.ok);
                assert_eq!(d.task_id, tid);
            }
            o => panic!("期望 Done，实际 {o:?}"),
        }
    }

    #[tokio::test]
    async fn preflight_failure_keeps_ack_then_done_order() {
        // 命令解析失败（纯自然语言）：后端接单前自查拦下，
        // 状态机仍是 Ack(false) → Done，绝不出现「Ack(true) 后永远等 Done」。
        let mut s = server();
        s.dispatch(Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: "t".into(),
            report_level: Default::default(),
        }))
        .unwrap();
        let _ = s.rx.try_recv();

        let t = TaskRequest::new("x", "请帮我运行一下 echo hi");
        let tid = t.task_id.clone();
        s.dispatch(Frame::Task(t)).unwrap();

        match s.rx.try_recv().unwrap() {
            Frame::Ack(a) => {
                assert!(!a.accepted, "preflight 失败必须 Ack(false)");
                assert_eq!(a.task_id, tid);
            }
            o => panic!("{o:?}"),
        }
        match s.rx.try_recv().unwrap() {
            Frame::Done(d) => assert!(!d.ok),
            o => panic!("{o:?}"),
        }
    }

    #[tokio::test]
    async fn routes_to_registered_backend_by_prefix() {
        use crate::plugin::{BackendCapabilities, ExecBackend, ExecCapability};
        use async_trait::async_trait;

        // 一个只认 http: 的假后端，验证路由确实按能力分发。
        #[derive(Debug)]
        struct FakeHttp;
        #[async_trait]
        impl ExecBackend for FakeHttp {
            fn id(&self) -> &str {
                "http"
            }
            fn capability(&self) -> ExecCapability {
                ExecCapability::HttpRequest
            }
            fn can_handle(&self, t: &TaskRequest) -> bool {
                t.annotation.trim().starts_with("http:")
            }
            async fn execute(
                &self,
                _t: &TaskRequest,
                _s: Arc<dyn StageSink>,
                _c: CancelToken,
            ) -> Result<ExecResult> {
                Ok(ExecResult::failure("fake"))
            }
            fn capabilities(&self) -> BackendCapabilities {
                BackendCapabilities::default()
            }
        }

        let registry = Arc::new(BackendRegistry::new());
        registry.register(Arc::new(
            crate::builtin::local::LocalBackend::new(Arc::new(
                Runner::new(
                    Sandbox::new(std::env::temp_dir()).with_timeout(Duration::from_secs(10)),
                )
                .unwrap(),
            ))
            .with_max_concurrent(4),
        ));
        registry.register(Arc::new(FakeHttp));

        let mut s = ExecServer::from_registry(registry, Arc::new(ProcessTable::new(4)));
        s.dispatch(Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: "t".into(),
            report_level: Default::default(),
        }))
        .unwrap();
        let _ = s.rx.try_recv();

        let t = TaskRequest::new("x", "http:GET https://example.com");
        s.dispatch(Frame::Task(t)).unwrap();
        match s.rx.try_recv().unwrap() {
            Frame::Ack(a) => {
                assert!(a.accepted, "{}", a.reason);
                assert!(a.reason.contains("http"), "Ack 应标明后端：{}", a.reason);
            }
            o => panic!("{o:?}"),
        }
    }

    #[tokio::test]
    async fn ready_capabilities_use_min_concurrent() {
        // 挂一个只能跑 1 个的后端 → Ready 报的并发必须是 1，不是进程表的 4。
        use crate::plugin::{BackendCapabilities, ExecBackend, ExecCapability};
        use async_trait::async_trait;

        #[derive(Debug)]
        struct Narrow;
        #[async_trait]
        impl ExecBackend for Narrow {
            fn id(&self) -> &str {
                "narrow"
            }
            fn capability(&self) -> ExecCapability {
                ExecCapability::McpTool
            }
            fn can_handle(&self, t: &TaskRequest) -> bool {
                t.annotation.trim().starts_with("mcp:")
            }
            async fn execute(
                &self,
                _t: &TaskRequest,
                _s: Arc<dyn StageSink>,
                _c: CancelToken,
            ) -> Result<ExecResult> {
                Ok(ExecResult::failure("narrow"))
            }
            fn capabilities(&self) -> BackendCapabilities {
                BackendCapabilities {
                    cancellable: true,
                    interactive: false,
                    max_concurrent: 1,
                    supports_streaming: false,
                }
            }
        }

        let registry = Arc::new(BackendRegistry::new());
        registry.register(Arc::new(
            crate::builtin::local::LocalBackend::new(Arc::new(
                Runner::new(Sandbox::new(std::env::temp_dir())).unwrap(),
            ))
            .with_max_concurrent(8),
        ));
        registry.register(Arc::new(Narrow));

        let mut s = ExecServer::from_registry(registry, Arc::new(ProcessTable::new(8)));
        s.dispatch(Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: "t".into(),
            report_level: Default::default(),
        }))
        .unwrap();
        match s.rx.try_recv().unwrap() {
            Frame::Ready(r) => {
                assert_eq!(
                    r.capabilities.max_concurrent, 1,
                    "并发应取后端最小值（受最窄的后端限制）"
                );
                assert!(r.capabilities.cancellable);
            }
            o => panic!("{o:?}"),
        }
    }

    #[tokio::test]
    async fn ready_caps_capped_by_process_table() {
        // 后端说 8，进程表只给 2 → 报 2（运维硬顶优先）。
        let mut s = ExecServer::from_registry(
            {
                let r = Arc::new(BackendRegistry::new());
                r.register(Arc::new(
                    crate::builtin::local::LocalBackend::new(Arc::new(
                        Runner::new(Sandbox::new(std::env::temp_dir())).unwrap(),
                    ))
                    .with_max_concurrent(8),
                ));
                r
            },
            Arc::new(ProcessTable::new(2)),
        );
        s.dispatch(Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: "t".into(),
            report_level: Default::default(),
        }))
        .unwrap();
        match s.rx.try_recv().unwrap() {
            Frame::Ready(r) => assert_eq!(r.capabilities.max_concurrent, 2),
            o => panic!("{o:?}"),
        }
    }


    #[tokio::test]
    async fn hello_gets_ready() {
        let mut s = server();
        s.dispatch(Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: "test".into(),
            report_level: jarvis_proto::ReportLevel::Stages,
        }))
        .unwrap();
        let f = s.rx.try_recv().expect("应有 Ready 回帧");
        match f {
            Frame::Ready(r) => {
                assert_eq!(r.protocol_version, PROTOCOL_VERSION);
                assert!(r.capabilities.cancellable);
                assert!(!r.capabilities.interactive);
                assert_eq!(r.capabilities.max_concurrent, 4);
            }
            other => panic!("期望 Ready，实际 {:?}", other),
        }
    }

    #[tokio::test]
    async fn version_mismatch_errors() {
        let mut s = server();
        let r = s.dispatch(Frame::Hello(Hello {
            protocol_version: 999,
            brain_version: "x".into(),
            report_level: Default::default(),
        }));
        assert!(r.is_err(), "版本不匹配应返回硬错误");
        assert!(matches!(s.rx.try_recv(), Ok(Frame::Error(_))));
    }

    #[tokio::test]
    async fn task_without_hello_is_rejected() {
        let mut s = server();
        s.dispatch(Frame::Task(TaskRequest::new("x", "echo hi"))).unwrap();
        match s.rx.try_recv().unwrap() {
            Frame::Ack(a) => assert!(!a.accepted),
            o => panic!("{:?}", o),
        }
    }

    #[tokio::test]
    async fn task_runs_asynchronously_and_reports_done() {
        let mut s = server();
        s.dispatch(Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: "t".into(),
            report_level: Default::default(),
        }))
        .unwrap();
        let _ = s.rx.try_recv(); // Ready

        let mut t = TaskRequest::new("跑个 echo", "");
        t.constraints.push(if cfg!(windows) {
            "run: cmd /c echo hello".into()
        } else {
            "run: echo hello".into()
        });
        let tid = t.task_id.clone();
        s.dispatch(Frame::Task(t)).unwrap();

        // dispatch 必须立刻返回（不阻塞）——这一点由上面这行 return 已经证明。
        let ack = s.rx.try_recv().expect("应有 Ack");
        match ack {
            Frame::Ack(a) => {
                assert!(a.accepted, "reason={}", a.reason);
                assert_eq!(a.task_id, tid);
            }
            o => panic!("{:?}", o),
        }

        // 收集帧直到 Done
        let mut stages = Vec::new();
        let mut done = None;
        for _ in 0..200 {
            let f = match tokio::time::timeout(Duration::from_secs(5), s.rx.recv()).await {
                Ok(Some(f)) => f,
                _ => break,
            };
            match f {
                Frame::Stage(st) => {
                    assert_eq!(st.task_id, tid);
                    stages.push((st.stage, st.status));
                }
                Frame::Done(d) => {
                    done = Some(d);
                    break;
                }
                _ => {}
            }
        }

        let done = done.expect("必须收到 Done 帧");
        assert!(done.ok, "summary={} error={}", done.summary, done.error);
        for need in [TaskStage::Accept, TaskStage::Run, TaskStage::Verify, TaskStage::Done] {
            assert!(
                stages.iter().any(|(s, _)| *s == need),
                "缺少 {:?}：{:?}",
                need,
                stages
            );
        }
        // 阶段流里允许出现 Running（那是实时进度），但每个阶段的**最后一次**
        // 汇报必须是终态 —— 否则决策部会永远显示「进行中」。
        for st in [
            TaskStage::Accept,
            TaskStage::Run,
            TaskStage::Verify,
            TaskStage::Done,
        ] {
            let last = stages
                .iter()
                .filter(|(s, _)| *s == st)
                .next_back()
                .map(|(_, status)| *status);
            let last = last.unwrap_or_else(|| panic!("{st:?} 没有终态汇报：{stages:?}"));
            assert!(
                last.is_terminal(),
                "{:?} 的最后状态是 {:?}，应为终态",
                st,
                last
            );
        }
    }

    #[tokio::test]
    async fn cancel_returns_completed_stages() {
        let mut s = server();
        s.dispatch(Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: "t".into(),
            report_level: Default::default(),
        }))
        .unwrap();
        let _ = s.rx.try_recv();

        let mut t = TaskRequest::new("慢命令", "");
        t.constraints.push(if cfg!(windows) {
            "run: cmd /c ping -n 10 127.0.0.1 > nul".into()
        } else {
            "run: sleep 10".into()
        });
        let tid = t.task_id.clone();
        s.dispatch(Frame::Task(t)).unwrap();

        // 给执行器一点时间真正起进程
        tokio::time::sleep(Duration::from_millis(300)).await;

        s.dispatch(Frame::Cancel(jarvis_proto::CancelRequest {
            task_id: tid.clone(),
            reason: "用户喊停".into(),
        }))
        .unwrap();

        let mut cancelled = None;
        for _ in 0..300 {
            let f = match tokio::time::timeout(Duration::from_secs(5), s.rx.recv()).await {
                Ok(Some(f)) => f,
                _ => break,
            };
            if let Frame::Cancelled(c) = f {
                cancelled = Some(c);
                break;
            }
        }
        let c = cancelled.expect("必须收到 Cancelled");
        assert_eq!(c.task_id, tid);
        assert!(
            c.completed_stages.contains(&"AcceptStage".to_string()),
            "已完成阶段要保留：{:?}",
            c.completed_stages
        );
    }

    #[tokio::test]
    async fn bad_command_line_replies_ack_false_then_done() {
        let mut s = server();
        s.dispatch(Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: "t".into(),
            report_level: Default::default(),
        }))
        .unwrap();
        let _ = s.rx.try_recv();

        let mut t = TaskRequest::new("空的", "");
        t.constraints.push("run:".into());
        s.dispatch(Frame::Task(t)).unwrap();

        assert!(matches!(s.rx.try_recv(), Ok(Frame::Ack(a)) if !a.accepted));
        assert!(matches!(s.rx.try_recv(), Ok(Frame::Done(d)) if !d.ok));
    }

    #[tokio::test]
    async fn unknown_frame_yields_error() {
        let mut s = server();
        s.dispatch(Frame::Log(LogLine {
            task_id: String::new(),
            level: "info".into(),
            text: "x".into(),
        }))
        .unwrap();
        assert!(matches!(s.rx.try_recv(), Ok(Frame::Error(_))));
    }

    #[tokio::test]
    async fn serve_roundtrip_over_pipes() {
        let mut s = server();
        let brain_line = encode(&Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: "pipe".into(),
            report_level: Default::default(),
        }))
        .unwrap();

        let input = std::io::Cursor::new(brain_line.into_bytes());
        let mut output: Vec<u8> = Vec::new();
        // EOF 会立刻结束 serve，因此这里只验证握手往返。
        s.serve(input, &mut output).await.unwrap();

        let text = String::from_utf8_lossy(&output);
        assert!(text.contains("\"type\":\"ready\""), "输出：{text}");
    }

    // ------------------------------------------------------------------
    // 平台动作帧（`Frame::PlatformCall`）
    // ------------------------------------------------------------------

    /// 造一个带 adapter 后端的服务器。发送器可注入，于是断言不碰网络。
    fn server_with_adapter(
        table: Arc<crate::builtin::adapter::AdapterRouteTable>,
        sender: Arc<dyn crate::builtin::adapter::ActionSender>,
    ) -> ExecServer {
        let registry = Arc::new(BackendRegistry::new());
        let backend = crate::builtin::adapter::AdapterBackend::new(table).with_client(
            crate::builtin::adapter::AdapterClient::new().with_sender(sender),
        );
        registry.register(Arc::new(backend));
        ExecServer::from_registry(registry, Arc::new(ProcessTable::new(4)))
    }

    /// 记录调用的发送器。
    #[derive(Debug)]
    struct SpySender {
        seen: std::sync::Mutex<Vec<(String, serde_json::Value)>>,
    }

    impl SpySender {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                seen: std::sync::Mutex::new(Vec::new()),
            })
        }
    }

    #[async_trait::async_trait]
    impl crate::builtin::adapter::ActionSender for SpySender {
        async fn post(
            &self,
            url: &str,
            payload: &serde_json::Value,
            _t: Duration,
        ) -> std::result::Result<
            crate::builtin::adapter::RawResponse,
            crate::builtin::adapter::ClientError,
        > {
            self.seen
                .lock()
                .unwrap()
                .push((url.to_string(), payload.clone()));
            Ok(crate::builtin::adapter::RawResponse {
                status: 200,
                body: r#"{"ok":true,"result":{"message_id":99}}"#.into(),
            })
        }
    }

    fn qq_table() -> Arc<crate::builtin::adapter::AdapterRouteTable> {
        let t = Arc::new(crate::builtin::adapter::AdapterRouteTable::new());
        t.register(
            crate::builtin::adapter::AdapterEndpoint::new(
                "qq-main",
                "qq",
                "http://127.0.0.1:8123",
            )
            .with_actions(["message.send_text", "session.context"]),
        );
        t
    }

    fn hello() -> Frame {
        Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: "test".into(),
            report_level: jarvis_proto::ReportLevel::Stages,
        })
    }

    /// **端到端：PlatformCall → 适配器 → PlatformResult。**
    ///
    /// 这条守的是整条链：帧分发（不能回 Error）、选路（按 session_id 的
    /// 平台前缀）、调用（URL 与 body 正确）、结果组装（request_id 必须
    /// 原样带回来 —— 宿主靠它配对）。
    #[tokio::test]
    async fn platform_call_reaches_adapter_and_returns_result() {
        let spy = SpySender::new();
        let mut s = server_with_adapter(qq_table(), spy.clone());
        s.dispatch(hello()).unwrap();
        let _ = s.rx.try_recv().expect("应有 Ready");

        s.dispatch(Frame::PlatformCall(jarvis_proto::PlatformCallRequest {
            request_id: "p-1".into(),
            action: "message.send_text".into(),
            session_id: "qq:group:123".into(),
            params: serde_json::json!({"chat_id": "123", "text": "你好"}),
        }))
        .unwrap();

        // 结果由 spawn 出去的任务回填，等一小会。
        let frame = tokio::time::timeout(Duration::from_secs(5), s.rx.recv())
            .await
            .expect("应当在 5s 内收到 PlatformResult")
            .expect("通道不该关闭");

        match frame {
            Frame::PlatformResult(r) => {
                assert!(r.ok, "{}", r.error);
                assert_eq!(r.request_id, "p-1", "request_id 必须原样带回");
                assert_eq!(r.result["message_id"], 99);
            }
            other => panic!("期望 PlatformResult，实际 {other:?}"),
        }

        let seen = spy.seen.lock().unwrap();
        assert_eq!(seen.len(), 1);
        assert_eq!(
            seen[0].0, "http://127.0.0.1:8123/v1/adapter/qq-main/action",
            "必须打到声明支持该动作的适配器"
        );
        assert_eq!(seen[0].1["action"], "message.send_text");
        assert_eq!(seen[0].1["params"]["text"], "你好");
    }

    /// **没装配 adapter 后端时必须明确报错**，不能静默成功。
    #[tokio::test]
    async fn platform_call_without_adapter_backend_reports_error() {
        let mut s = server(); // 只有 local
        s.dispatch(hello()).unwrap();
        let _ = s.rx.try_recv();

        s.dispatch(Frame::PlatformCall(jarvis_proto::PlatformCallRequest {
            request_id: "p-2".into(),
            action: "message.send_text".into(),
            session_id: "qq:group:1".into(),
            params: serde_json::json!({}),
        }))
        .unwrap();

        let frame = tokio::time::timeout(Duration::from_secs(5), s.rx.recv())
            .await
            .expect("应当有回帧")
            .expect("通道不该关闭");
        match frame {
            Frame::PlatformResult(r) => {
                assert!(!r.ok);
                assert!(r.error.contains("adapter"), "{}", r.error);
            }
            other => panic!("期望 PlatformResult，实际 {other:?}"),
        }
    }

    /// 未握手就不许发动作：那是「一个不知道对面是谁的进程在发消息」。
    #[tokio::test]
    async fn platform_call_before_hello_is_rejected() {
        let spy = SpySender::new();
        let mut s = server_with_adapter(qq_table(), spy.clone());

        s.dispatch(Frame::PlatformCall(jarvis_proto::PlatformCallRequest {
            request_id: "p-3".into(),
            action: "message.send_text".into(),
            session_id: "qq:group:1".into(),
            params: serde_json::json!({"text": "hi"}),
        }))
        .unwrap();

        let frame = s.rx.try_recv().expect("应有回帧");
        match frame {
            Frame::PlatformResult(r) => {
                assert!(!r.ok);
                assert!(r.error.contains("未握手"), "{}", r.error);
            }
            other => panic!("期望 PlatformResult，实际 {other:?}"),
        }
        assert!(
            spy.seen.lock().unwrap().is_empty(),
            "未握手时一帧都不该发出去"
        );
    }

    /// 选路失败（会话没有平台前缀）→ ok=false 且原因可读。
    #[tokio::test]
    async fn platform_call_without_platform_prefix_reports_route_error() {
        let mut s = server_with_adapter(qq_table(), SpySender::new());
        s.dispatch(hello()).unwrap();
        let _ = s.rx.try_recv();

        s.dispatch(Frame::PlatformCall(jarvis_proto::PlatformCallRequest {
            request_id: "p-4".into(),
            action: "message.send_text".into(),
            session_id: String::new(),
            params: serde_json::json!({"text": "hi"}),
        }))
        .unwrap();

        let frame = tokio::time::timeout(Duration::from_secs(5), s.rx.recv())
            .await
            .expect("应当有回帧")
            .expect("通道不该关闭");
        match frame {
            Frame::PlatformResult(r) => {
                assert!(!r.ok);
                assert!(r.error.contains("平台前缀"), "{}", r.error);
            }
            other => panic!("期望 PlatformResult，实际 {other:?}"),
        }
    }

    /// 平台动作**不该**占进程表：它没有 pid、不需要取消。
    ///
    /// 判据：发完一条动作后 `table.len()` 仍是 0。
    #[tokio::test]
    async fn platform_call_does_not_enter_process_table() {
        let mut s = server_with_adapter(qq_table(), SpySender::new());
        s.dispatch(hello()).unwrap();
        let _ = s.rx.try_recv();
        let before = s.table.len();

        s.dispatch(Frame::PlatformCall(jarvis_proto::PlatformCallRequest {
            request_id: "p-5".into(),
            action: "message.send_text".into(),
            session_id: "qq:group:1".into(),
            params: serde_json::json!({"text": "hi"}),
        }))
        .unwrap();

        let _ = tokio::time::timeout(Duration::from_secs(5), s.rx.recv()).await;
        assert_eq!(s.table.len(), before, "动作不该被记进任务表");
    }

    // ------------------------------------------------------------------
    // 适配器上线 / 下线（决策部推送的下游副本）
    // ------------------------------------------------------------------

    /// 推送一条适配器之后，`PlatformCall` 就能选到它。
    ///
    /// 这条是「决策部 → 执行部」那条推送链的核心断言：没有它，适配器就
    /// 只在内核里「在线」，而执行部永远选不到 —— 症状是动作报「没有在线
    /// 适配器」，而界面显示一切正常。
    #[tokio::test]
    async fn adapter_upsert_makes_action_routable() {
        let spy = SpySender::new();
        let table = Arc::new(crate::builtin::adapter::AdapterRouteTable::new());
        let mut s = server_with_adapter(Arc::clone(&table), spy.clone());
        s.dispatch(hello()).unwrap();
        let _ = s.rx.try_recv();

        s.dispatch(Frame::AdapterUpsert(jarvis_proto::AdapterUpsert {
            id: "qq-main".into(),
            platform: "qq".into(),
            base_url: "http://127.0.0.1:8123".into(),
            actions: vec!["message.send_text".into()],
        }))
        .unwrap();

        let ack = s.rx.try_recv().expect("应有 AdapterUpsertOk");
        match ack {
            Frame::AdapterUpsertOk(ok) => {
                assert_eq!(ok.id, "qq-main");
                assert_eq!(ok.known, 1, "执行部表里应当有一条");
            }
            other => panic!("期望 AdapterUpsertOk，实际 {other:?}"),
        }

        // 现在动作能选到它
        s.dispatch(Frame::PlatformCall(jarvis_proto::PlatformCallRequest {
            request_id: "p-9".into(),
            action: "message.send_text".into(),
            session_id: "qq:group:1".into(),
            params: serde_json::json!({"chat_id": "1", "text": "hi"}),
        }))
        .unwrap();
        let frame = tokio::time::timeout(Duration::from_secs(5), s.rx.recv())
            .await
            .expect("应有回帧")
            .expect("通道不该关闭");
        match frame {
            Frame::PlatformResult(r) => assert!(r.ok, "{}", r.error),
            other => panic!("期望 PlatformResult，实际 {other:?}"),
        }
    }

    /// 下线之后再选路必须失败（不是「还能用旧地址」）。
    #[tokio::test]
    async fn adapter_remove_stops_routing() {
        let table = Arc::new(crate::builtin::adapter::AdapterRouteTable::new());
        let mut s = server_with_adapter(Arc::clone(&table), SpySender::new());
        s.dispatch(hello()).unwrap();
        let _ = s.rx.try_recv();

        s.dispatch(Frame::AdapterUpsert(jarvis_proto::AdapterUpsert {
            id: "qq-main".into(),
            platform: "qq".into(),
            base_url: "http://127.0.0.1:8123".into(),
            actions: vec!["message.send_text".into()],
        }))
        .unwrap();
        let _ = s.rx.try_recv();

        s.dispatch(Frame::AdapterRemove(jarvis_proto::AdapterRemove {
            id: "qq-main".into(),
        }))
        .unwrap();
        match s.rx.try_recv().expect("应有确认") {
            Frame::AdapterUpsertOk(ok) => assert_eq!(ok.known, 0),
            other => panic!("期望 AdapterUpsertOk，实际 {other:?}"),
        }
        assert!(table.is_empty());
    }

    /// 老适配器（不带 actions）登记之后**依旧不可被选中** —— 向后兼容。
    #[tokio::test]
    async fn adapter_upsert_without_actions_is_not_routable() {
        let table = Arc::new(crate::builtin::adapter::AdapterRouteTable::new());
        let mut s = server_with_adapter(Arc::clone(&table), SpySender::new());
        s.dispatch(hello()).unwrap();
        let _ = s.rx.try_recv();

        s.dispatch(Frame::AdapterUpsert(jarvis_proto::AdapterUpsert {
            id: "legacy".into(),
            platform: "qq".into(),
            base_url: "http://127.0.0.1:9000".into(),
            actions: vec![],
        }))
        .unwrap();
        let _ = s.rx.try_recv();

        s.dispatch(Frame::PlatformCall(jarvis_proto::PlatformCallRequest {
            request_id: "p-10".into(),
            action: "message.send_text".into(),
            session_id: "qq:group:1".into(),
            params: serde_json::json!({"chat_id": "1", "text": "hi"}),
        }))
        .unwrap();
        let frame = tokio::time::timeout(Duration::from_secs(5), s.rx.recv())
            .await
            .expect("应有回帧")
            .expect("通道不该关闭");
        match frame {
            Frame::PlatformResult(r) => {
                assert!(!r.ok, "没有声明动作的适配器不该被选中");
                assert!(r.error.contains("message.send_text"), "{}", r.error);
            }
            other => panic!("期望 PlatformResult，实际 {other:?}"),
        }
    }
}

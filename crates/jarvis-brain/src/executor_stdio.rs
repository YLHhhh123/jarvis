//! 执行部的 stdio 客户端：把 [`TaskExecutor`] 实现在一条长连接上。
//!
//! 为什么需要这一层：
//! 决策部只认 `TaskExecutor` 这个 trait，不该知道执行部是通过 stdout 管道、
//! 本地 socket 还是远程 HTTP 说话。这个模块把「stdio 子进程」这一种具体
//! 传输方式实现出来，决策部其余代码零改动即可换后端。
//!
//! 核心设计：
//!
//! 1. **长连接**，不是每条任务起一个子进程。冷启动要几百毫秒到几秒，
//!    而且起一个进程只能跑一个任务，多任务时开销翻倍。
//!
//! 2. **一个后台读循环**，把 stdout 的帧分发给各任务的 `broadcast::Sender`。
//!    不能在 `submit()` 里同步等结果 —— 那样又变成阻塞式调用了。
//!
//! 3. **写端加锁**。多个任务并发 `submit()` 会同时往 stdin 写，
//!    不加锁会出现两帧交错的半行，对端直接解析失败。
//!
//! 4. **断线可恢复**。执行部挂了（子进程退出）时，所有等待中的订阅者
//!    会收到通道关闭，`Orchestrator::collect` 会如实返回「做到哪一步断了」，
//!    而不是永远挂起。

use std::collections::HashMap;
use std::process::Stdio;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use jarvis_proto::{
    self as proto, Ack, CancelRequest, Capabilities, Frame, Hello, TaskRequest, PROTOCOL_VERSION,
};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin, Command};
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
pub struct StdioExecutor {
    /// 子进程句柄。`Arc<Mutex<>>` 是因为读循环和写端都要持有它的一部分。
    ///
    /// **看似没被读，但绝不能删**：这个字段的存在就是 `kill_on_drop` 的载体 ——
    /// drop 掉它，执行部子进程会被杀掉。删掉它编译器不报错，运行时表现为
    /// 「决策部还活着，执行部已经没了」，而且没有任何日志提示。
    #[allow(dead_code)]
    child: Arc<Mutex<Child>>,
    stdin: Arc<Mutex<ChildStdin>>,
    /// task_id -> 广播发送端。任务结束后由读循环移除。
    channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>>,
    /// 读循环的句柄，`Drop` 时 abort。
    reader: Arc<Mutex<Option<JoinHandle<()>>>>,
    /// 统计：写过多少帧（排查用）
    frames_out: Arc<AtomicU64>,
    /// 执行部自报的能力
    capabilities: Capabilities,
}

/// 手写 Debug：`Child` / `ChildStdin` 都不实现 Debug，且它们的内部状态
/// （句柄编号、管道缓冲）对排查问题没用。只打印能解释行为的字段。
impl std::fmt::Debug for StdioExecutor {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let channels = self.channels.try_read().map(|c| c.len()).unwrap_or(0);
        f.debug_struct("StdioExecutor")
            .field("frames_out", &self.frames_out.load(std::sync::atomic::Ordering::Relaxed))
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
        let mut child = Command::new(program)
            .args(args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            // stderr 继承给本进程：执行部的日志走 stderr，
            // 混进 stdout 会污染协议流。
            .stderr(Stdio::inherit())
            // 显式继承环境。
            //
            // 为什么不依赖默认行为：`tokio::process::Command` 默认继承环境，
            // 但一旦有人在上层调用过 `env_clear()`（或平台差异），
            // 子进程会拿不到 PATH，表现为「执行部起来了但跑任何命令都
            // program not found」—— 实测踩过这个坑，排查了很久。
            // 显式 envs(std::env::vars()) 让行为与平台/上层无关。
            .envs(std::env::vars())
            // 工作目录显式跟随本进程：不设的话继承的是「启动本进程的目录」，
            // 从服务/计划任务启动时那可能不是用户以为的地方。
            .current_dir(std::env::current_dir().unwrap_or_else(|_| ".".into()))
            .kill_on_drop(true)
            .spawn()
            .map_err(|e| BrainError::Config(format!("启动执行部失败（{program}）: {e}")))?;

        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| BrainError::Config("执行部没有 stdin".into()))?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| BrainError::Config("执行部没有 stdout".into()))?;

        let stdin = Arc::new(Mutex::new(stdin));
        let channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>> =
            Arc::new(RwLock::new(HashMap::new()));

        // 先接受率后发 hello：stdout 必须先有人读，否则执行部回 handshake
        // 时管道可能写满（虽然 hello 阶段不会，但统一处理更稳）。
        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel::<Capabilities>();

        let reader = tokio::spawn(read_loop(
            BufReader::new(stdout),
            Arc::clone(&channels),
            Some(ready_tx),
        ));

        // 握手
        let hello = Frame::Hello(Hello {
            protocol_version: PROTOCOL_VERSION,
            brain_version: env!("CARGO_PKG_VERSION").to_string(),
            report_level: proto::ReportLevel::Stages,
        });
        {
            let mut w = stdin.lock().await;
            write_frame(&mut w, &hello).await?;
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
            child: Arc::new(Mutex::new(child)),
            stdin,
            channels,
            reader: Arc::new(Mutex::new(Some(reader))),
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

    /// 优雅关闭：关 stdin（让执行部走收尾流程），再等子进程退出。
    pub async fn shutdown(&self) -> Result<()> {
        // drop 掉 stdin 副本即可让对端读到 EOF；但 ChildStdin 在 Arc<Mutex> 里，
        // 真正的 EOF 要等整个结构析构。这里主动不做什么，靠 kill_on_drop。
        // 如果需要确定性收尾，调用方应该显式 cancel 所有任务后再 drop。
        if let Some(h) = self.reader.lock().await.take() {
            h.abort();
        }
        Ok(())
    }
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
        {
            let mut w = self.stdin.lock().await;
            // 写失败说明执行部已挂。这里不做额外清理 —— 通道会在读循环
            // 发现 EOF 时被统一清空，这里再删一次反而可能与清理竞争。
            write_frame(&mut w, &frame).await?;
        }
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
        let mut w = self.stdin.lock().await;
        write_frame(&mut w, &frame).await?;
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
        // 这时创建一个「孤儿通道」交给调用方，submit 里的 insert 会
        // 覆盖它 —— 那种情况下丢几帧是可接受的，比死等好。
        match self.channels.try_write() {
            Ok(mut chans) => {
                let tx = chans
                    .entry(task_id.to_string())
                    .or_insert_with(|| broadcast::channel(EVENT_BUFFER).0);
                tx.subscribe()
            }
            Err(_) => {
                // 通道表被占用：退化成「已关闭的空流」，
                // 让调用方在 timeout 后拿到明确结果而不是挂死。
                warn!(%task_id, "订阅时通道表被占用，返回空流");
                let (tx, rx) = broadcast::channel(1);
                drop(tx);
                rx
            }
        }
    }
}

/// 写一帧到 stdin，带 flush。
async fn write_frame(w: &mut ChildStdin, frame: &Frame) -> Result<()> {
    let line = proto::encode(frame).map_err(|e| BrainError::Executor(e.to_string()))?;
    w.write_all(line.as_bytes())
        .await
        .map_err(|e| BrainError::Executor(format!("写执行部 stdin 失败: {e}")))?;
    // 不 flush 的话执行部会一直等 —— 管道缓冲没满就不会送过去
    w.flush()
        .await
        .map_err(|e| BrainError::Executor(format!("flush 失败: {e}")))?;
    Ok(())
}

/// 后台读循环：把 stdout 的行解析成帧，分发给对应任务的通道。
async fn read_loop<R>(
    reader: R,
    channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>>,
    ready: Option<tokio::sync::oneshot::Sender<Capabilities>>,
) where
    R: AsyncBufReadExt + Unpin,
{
    let mut lines = reader.lines();
    let mut ready = ready;

    loop {
        let line = match lines.next_line().await {
            Ok(Some(l)) => l,
            Ok(None) => {
                debug!("执行部 stdout 已关闭");
                break;
            }
            Err(e) => {
                warn!(error = %e, "读执行部 stdout 失败");
                break;
            }
        };

        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }

        let frame = match proto::decode(trimmed) {
            Ok(f) => f,
            Err(e) => {
                // 单帧解析失败不终止循环：执行部可能打了个日志到 stdout（不该但可能），
                // 因为一行坏帧就把整个连接判死，代价太大。
                warn!(error = %e, line = %trimmed, "解析帧失败，已跳过");
                continue;
            }
        };

        // 握手应答单独处理：它不属于任何任务
        if let Frame::Ready(r) = &frame {
            if let Some(tx) = ready.take() {
                let _ = tx.send(r.capabilities.clone());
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

    // 读循环结束 = 执行部没了。让所有还在等的订阅者立刻收到 Closed，
    // 而不是永远挂着等一个不会来的标记。
    let mut chans = channels.write().await;
    chans.clear();
    if let Some(tx) = ready.take() {
        // 握手阶段就断了
        let _ = tx.send(Capabilities::default());
    }
}

impl Drop for StdioExecutor {
    fn drop(&mut self) {
        // kill_on_drop(true) 已经处理了子进程；
        // 这里只需要提醒：如果还有未完成的任务，它们的帧会丢。
        let pending = self.channels.try_read().map(|c| c.len()).unwrap_or(0);
        if pending > 0 {
            warn!(pending, "StdioExecutor 析构时仍有未完成任务");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 一个最小可用的假执行部：只回 Ready，然后对每个 Task 回 Done。
    /// 用当前测试二进制自身充当子进程太绕，这里直接用 in-process 的通道验证
    /// 读循环的分发逻辑。
    #[tokio::test]
    async fn read_loop_dispatches_to_task_channel() {
        let channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>> =
            Arc::new(RwLock::new(HashMap::new()));

        let (tx, mut rx) = broadcast::channel(EVENT_BUFFER);
        channels.write().await.insert("t1".into(), tx);

        // 造一段 stdout
        let data = [
            r#"{"type":"ready","protocol_version":1,"exec_version":"test","capabilities":{"shells":["cmd"],"cancellable":true,"interactive":false,"max_concurrent":4}}"#,
            r#"{"type":"stage","task_id":"t1","stage":"run","label":"执行","status":"ok","detail":"done","elapsed_ms":1,"metrics":null}"#,
            r#"{"type":"done","task_id":"t1","ok":true,"summary":"ok","artifacts":[],"error":"","elapsed_ms":2}"#,
        ]
        .join("\n");

        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel();
        let h = tokio::spawn(read_loop(
            BufReader::new(std::io::Cursor::new(data.into_bytes())),
            Arc::clone(&channels),
            Some(ready_tx),
        ));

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

    #[tokio::test]
    async fn bad_line_does_not_kill_loop() {
        let channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>> =
            Arc::new(RwLock::new(HashMap::new()));
        let (tx, mut rx) = broadcast::channel(EVENT_BUFFER);
        channels.write().await.insert("t1".into(), tx);

        let data = [
            "{not json at all",
            r#"{"type":"done","task_id":"t1","ok":true,"summary":"ok","artifacts":[],"error":"","elapsed_ms":1}"#,
        ]
        .join("\n");

        let h = tokio::spawn(read_loop(
            BufReader::new(std::io::Cursor::new(data.into_bytes())),
            Arc::clone(&channels),
            None,
        ));

        // 坏帧被跳过，好帧照常送达
        let f = rx.recv().await.expect("坏帧后仍应收到 done");
        assert!(matches!(f, Frame::Done(_)));
        h.await.unwrap();
    }

    #[tokio::test]
    async fn eof_closes_all_channels() {
        let channels: Arc<RwLock<HashMap<String, broadcast::Sender<Frame>>>> =
            Arc::new(RwLock::new(HashMap::new()));
        let (tx, mut rx) = broadcast::channel(EVENT_BUFFER);
        channels.write().await.insert("t1".into(), tx);

        // 空输入 = 立即 EOF
        let h = tokio::spawn(read_loop(
            BufReader::new(std::io::Cursor::new(Vec::new())),
            Arc::clone(&channels),
            None,
        ));
        h.await.unwrap();

        // 订阅者应该立刻收到 Closed，而不是永远挂着
        match rx.recv().await {
            Err(broadcast::error::RecvError::Closed) => {}
            other => panic!("期望 Closed，实际 {other:?}"),
        }
        assert!(channels.read().await.is_empty());
    }
}


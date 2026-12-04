//! stdio 传输：起一个执行部子进程，用它的 stdin/stdout 收发 JSON Lines 帧。
//!
//! ## 搬运说明（与 `jarvis-brain/src/executor_stdio.rs` 的关系）
//!
//! 原文件约 490 行，混了三件事。这里**只搬第 1 件**：
//!
//! | 原 `StdioExecutor` 做的事 | 搬到哪 |
//! |---|---|
//! | spawn 子进程 + 拿 stdin/stdout | **本文件**（`StdioChildTransport::spawn`） |
//! | 写端加锁 + 写一行 + flush | **本文件**（`send`） |
//! | 按行读 + 跳过空行/坏行 + EOF 检测 | **本文件**（`recv`） |
//! | `kill_on_drop` / `Drop` 杀子进程 | **本文件**（持有 `Child`） |
//! | task_id 分发到 broadcast 通道 | 留在 `jarvis-brain` |
//! | Hello→Ready 握手 + 能力协商 | 留在 `jarvis-brain` |
//! | 终态清理通道、统计 frames_out | 留在 `jarvis-brain` |
//!
//! 换句话说：**换传输不该改变会话语义**，所以握手和分发一行都没动。
//! 判断依据是「换个传输方式会不会影响这段代码的语义」——
//! `task_id` 分发在 TCP 上一样要做，它不是传输的事。
//!
//! ## 逐字一致的几处细节（别顺手"优化"掉）
//!
//! - `stderr(Stdio::inherit())`：执行部的日志走 stderr，混进 stdout 会污染协议流。
//! - `envs(std::env::vars())`：显式继承环境。`tokio::process::Command` 默认就继承，
//!   但一旦上层调用过 `env_clear()`（或平台差异），子进程拿不到 PATH，表现为
//!   「执行部起来了但跑任何命令都 program not found」—— 这个坑实测踩过。
//! - `current_dir(std::env::current_dir())`：不设的话继承的是「启动本进程的目录」，
//!   从服务/计划任务启动时那可能不是用户以为的地方。
//! - `kill_on_drop(true)`：drop 掉 `Child` 就杀子进程。原代码在注释里特别强调
//!   这个字段「看似没被读，但绝不能删」，这里保持同样的语义。
//! - **坏行不终止循环**：执行部可能往 stdout 打了个日志（不该但可能），
//!   因为一行坏帧就把整个连接判死，代价太大。
//! - **写后必须 flush**：不 flush 的话执行部会一直等 —— 管道缓冲没满就不会送过去。

use std::process::Stdio;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;

use async_trait::async_trait;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin, ChildStdout, Command};
use tokio::sync::Mutex;
use tracing::{debug, warn};

use crate::transport::{
    FrameTransport, Result, TransportEndpoint, TransportError, TransportPlugin,
};
use crate::{self as proto, Frame};

/// 一条到执行部子进程的 stdio 传输。
///
/// 字段全在 `Arc`/`Mutex` 里：`FrameTransport` 的 `send`/`recv`/`close` 都是 `&self`，
/// 而读写都要可变访问；同时 `Arc<dyn FrameTransport>` 要求 `Send + Sync`。
pub struct StdioChildTransport {
    /// 子进程句柄。
    ///
    /// **看似没被读，但绝不能删**：这个字段的存在就是 `kill_on_drop` 的载体 ——
    /// drop 掉它，执行部子进程会被杀掉。删掉它编译器不报错，运行时表现为
    /// 「决策部还活着，执行部已经没了」，而且没有任何日志提示。
    /// （这条注释是从原 `executor_stdio.rs` 原样搬过来的，代价太大不该重犯。）
    #[allow(dead_code)]
    child: Arc<Mutex<Child>>,
    /// 写端。多任务并发 `send` 会同时往 stdin 写，不加锁会出现两帧交错的半行，
    /// 对端直接解析失败 —— 这是原实现里最不能省的一把锁。
    stdin: Mutex<Option<ChildStdin>>,
    /// 读端。`Buffer` 必须跨 `recv` 调用保留，否则每次重建会丢掉半行。
    stdout: Mutex<BufReader<ChildStdout>>,
    /// 已关闭标记。`close` 要求幂等，靠它做 short-circuit。
    closed: AtomicBool,
    /// 统计：写过多少帧（诊断用，对应原 `frames_out`）。
    frames_out: AtomicU64,
}

impl std::fmt::Debug for StdioChildTransport {
    /// 手写 Debug：`Child` / `ChildStdin` 都不实现 Debug，且它们的内部状态
    /// （句柄编号、管道缓冲）对排查问题没用。只打印能解释行为的字段。
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("StdioChildTransport")
            .field("frames_out", &self.frames_out.load(Ordering::Relaxed))
            .field("closed", &self.closed.load(Ordering::Relaxed))
            .finish()
    }
}

impl StdioChildTransport {
    /// 起子进程并拿到管道。
    ///
    /// 对应原 `StdioExecutor::spawn` 的前半段（到 `let stdin = ...` 为止）。
    /// **不含握手**：握手是会话策略，留在上层。
    pub fn spawn(program: &str, args: &[String]) -> Result<Self> {
        let mut child = Command::new(program)
            .args(args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            // stderr 继承给本进程：执行部的日志走 stderr，
            // 混进 stdout 会污染协议流。
            .stderr(Stdio::inherit())
            // 显式继承环境（理由见模块头注释）。
            .envs(std::env::vars())
            // 工作目录显式跟随本进程（理由见模块头注释）。
            .current_dir(std::env::current_dir().unwrap_or_else(|_| ".".into()))
            .kill_on_drop(true)
            .spawn()
            .map_err(|e| TransportError::Connect {
                kind: "stdio",
                target: program.to_string(),
                source: e,
            })?;

        let stdin = child.stdin.take().ok_or_else(|| TransportError::Connect {
            kind: "stdio",
            target: program.to_string(),
            source: std::io::Error::other("子进程没有 stdin 管道（spawn 参数不对？）"),
        })?;
        let stdout = child.stdout.take().ok_or_else(|| TransportError::Connect {
            kind: "stdio",
            target: program.to_string(),
            source: std::io::Error::other("子进程没有 stdout 管道（spawn 参数不对？）"),
        })?;

        Ok(Self {
            child: Arc::new(Mutex::new(child)),
            stdin: Mutex::new(Some(stdin)),
            stdout: Mutex::new(BufReader::new(stdout)),
            closed: AtomicBool::new(false),
            frames_out: AtomicU64::new(0),
        })
    }

    /// 已写出的帧数（诊断用）。
    pub fn frames_out(&self) -> u64 {
        self.frames_out.load(Ordering::Relaxed)
    }

    /// 等子进程退出，返回退出码。`None` 表示被信号杀掉。
    ///
    /// 为什么不放在 `close` 里：`close` 会被 `Drop`/shutdown 多条路径调用，
    /// 而「等退出」是**可选的诊断动作**，不该绑进一条必须幂等的路径。
    pub async fn wait(&self) -> Option<i32> {
        let mut child = self.child.lock().await;
        // `kill_on_drop` 与等待能共存：这里只是等，不杀。
        child.wait().await.ok().and_then(|s| s.code())
    }
}

#[async_trait]
impl FrameTransport for StdioChildTransport {
    async fn send(&self, frame: &Frame) -> Result<()> {
        let line =
            proto::encode(frame).map_err(|e| TransportError::Codec {
                reason: e.to_string(),
                raw: String::new(),
            })?;

        let mut guard = self.stdin.lock().await;
        let Some(w) = guard.as_mut() else {
            // 已 close：如实报错而不是静默丢弃 —— 上层需要知道这帧没发出去。
            return Err(TransportError::Closed);
        };
        w.write_all(line.as_bytes())
            .await
            .map_err(|e| TransportError::Write {
                context: "写执行部 stdin".into(),
                source: e,
            })?;
        // 不 flush 的话执行部会一直等 —— 管道缓冲没满就不会送过去。
        w.flush().await.map_err(|e| TransportError::Write {
            context: "flush 执行部 stdin".into(),
            source: e,
        })?;
        drop(guard);
        self.frames_out.fetch_add(1, Ordering::Relaxed);
        Ok(())
    }

    async fn recv(&self) -> Result<Option<Frame>> {
        if self.closed.load(Ordering::Relaxed) {
            return Err(TransportError::Closed);
        }
        // 循环而不是读一行就返回：空行、坏行都要跳过（与原 read_loop 一致）。
        let mut guard = self.stdout.lock().await;
        loop {
            let mut line = String::new();
            let n = guard
                .read_line(&mut line)
                .await
                .map_err(TransportError::Read)?;
            if n == 0 {
                // EOF：子进程关掉了 stdout = 执行部退出。
                // 这是**正常关闭**，不是错误 —— 见 FrameTransport::recv 的契约。
                debug!("执行部 stdout 已关闭");
                return Ok(None);
            }
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            match proto::decode(trimmed) {
                Ok(f) => return Ok(Some(f)),
                Err(e) => {
                    // 单帧解析失败不终止连接：执行部可能打了个日志到 stdout
                    // （不该但可能），因为一行坏帧就把整个连接判死，代价太大。
                    warn!(error = %e, line = %trimmed, "解析帧失败，已跳过");
                    continue;
                }
            }
        }
    }

    async fn close(&self) -> Result<()> {
        // 幂等：第二次直接成功。
        if self.closed.swap(true, Ordering::SeqCst) {
            return Ok(());
        }
        // 先关 stdin：让对端读到 EOF，走它自己的收尾流程。
        // 杀掉子进程交给 kill_on_drop（drop `child` 时生效），
        // 这样「优雅告知」优先，强杀兜底。
        let taken = self.stdin.lock().await.take();
        if let Some(mut w) = taken {
            // 关管道时对端可能已经没了，shutdown 报错不算失败。
            let _ = w.shutdown().await;
            drop(w);
        }
        Ok(())
    }
}

impl Drop for StdioChildTransport {
    fn drop(&mut self) {
        // kill_on_drop(true) 已经处理了子进程；
        // 这里只在没显式 close 时提示一句 —— 否则上层很难意识到「还没收尾就丢了」。
        if !self.closed.load(Ordering::Relaxed) {
            warn!("StdioChildTransport 未显式 close 就被析构，子进程将由 kill_on_drop 终止");
        }
    }
}

/// 端点 `stdio:` 的插件。
#[derive(Debug, Default, Clone, Copy)]
pub struct StdioPlugin;

#[async_trait]
impl TransportPlugin for StdioPlugin {
    fn id(&self) -> &str {
        "stdio"
    }

    fn can_handle(&self, endpoint: &TransportEndpoint) -> bool {
        matches!(endpoint, TransportEndpoint::Stdio { .. })
    }

    async fn connect(&self, endpoint: &TransportEndpoint) -> Result<Arc<dyn FrameTransport>> {
        let TransportEndpoint::Stdio { command, args } = endpoint else {
            return Err(TransportError::Rejected {
                plugin: self.id().to_string(),
                reason: format!("端点类型是 {}，本插件只处理 stdio", endpoint.kind()),
            });
        };
        // spawn 是同步的（`Command::spawn` 本身不 await），但这里在 async fn 里
        // 直接调用 —— 它内部只做 fork/exec，不阻塞事件循环到值得 spawn_blocking 的程度。
        let t = StdioChildTransport::spawn(command, args)?;
        Ok(Arc::new(t))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{DoneReport, TaskRequest};

    /// 一个回固定帧的假执行部。
    ///
    /// 为什么用 shell 脚本而不是「当前测试二进制自充子进程」：
    /// 后者要处理 `--exact` 参数转发、测试框架抢占 stdin 等一堆麻烦，
    /// 而这里要验证的是「管道分帧是否工作」，shell + printf 一行就够。
    fn mock_exec_script() -> String {
        // printf 自带换行，逐行输出三条帧。
        // 第一行故意放一条坏帧，用来验证「坏行跳过、不终止」。
        r#"printf '%s\n' 'not-a-json-line' \
  '{"type":"ready","protocol_version":1,"exec_version":"mock","capabilities":{"shells":[],"cancellable":true,"interactive":false,"max_concurrent":2}}' \
  '{"type":"done","task_id":"t1","ok":true,"summary":"ok","artifacts":[],"error":"","elapsed_ms":7}'
"#
        .to_string()
    }

    #[cfg(unix)]
    fn spawn_mock() -> StdioChildTransport {
        StdioChildTransport::spawn("sh", &["-c".to_string(), mock_exec_script()]).expect("起 mock")
    }

    /// 12. 起一个 mock 执行部 → 能收；对端关闭后 recv 返回 Ok(None) 而不是 Err。
    #[cfg(unix)]
    #[tokio::test]
    async fn mock_exec_yields_frames_then_none() {
        let t = spawn_mock();

        // 坏行被跳过，先拿到 Ready
        let f1 = t.recv().await.expect("读不该报错").expect("应有帧");
        match f1 {
            Frame::Ready(r) => assert_eq!(r.exec_version, "mock"),
            other => panic!("期望 Ready，实际 {other:?}"),
        }

        let f2 = t.recv().await.expect("读不该报错").expect("应有帧");
        match f2 {
            Frame::Done(d) => assert_eq!(d.elapsed_ms, 7),
            other => panic!("期望 Done，实际 {other:?}"),
        }

        // 脚本退出 → EOF；必须是 Ok(None)，不能是 Err
        assert!(
            matches!(t.recv().await, Ok(None)),
            "EOF 必须是 Ok(None)（正常关闭），不是 Err"
        );

        t.close().await.unwrap();
    }

    /// close 幂等：调用两次都成功。
    #[cfg(unix)]
    #[tokio::test]
    async fn close_is_idempotent() {
        let t = spawn_mock();
        t.close().await.unwrap();
        t.close().await.unwrap();
    }

    /// 关掉之后 send 必须如实报 Closed，不能静默丢弃。
    #[cfg(unix)]
    #[tokio::test]
    async fn send_after_close_reports_closed() {
        let t = spawn_mock();
        t.close().await.unwrap();
        let frame = Frame::Task(TaskRequest::new("a", "b"));
        let err = t.send(&frame).await.unwrap_err();
        assert!(matches!(err, TransportError::Closed), "{err}");
    }

    /// 能发：往一个 `cat` 子进程写帧，写成功后 frames_out 递增。
    ///
    /// 用 `cat` 是因为它把 stdin 原样回显到 stdout —— 发出去什么就能读回什么，
    /// 这是验证「写端加锁 + 完整行」的最短路径。
    #[cfg(unix)]
    #[tokio::test]
    async fn send_then_recv_roundtrip_through_cat() {
        let t = StdioChildTransport::spawn("cat", &[]).expect("起 cat");
        let frame = Frame::Done(DoneReport {
            task_id: "t9".into(),
            ok: true,
            summary: "回显".into(),
            artifacts: vec![],
            error: String::new(),
            elapsed_ms: 3,
        });
        t.send(&frame).await.expect("写应成功");
        assert_eq!(t.frames_out(), 1);

        let back = t.recv().await.expect("读不该报错").expect("应有回显");
        assert_eq!(back.task_id(), Some("t9"));
        drop(t);
    }

    /// 13. 子进程不存在时报错清晰：错误里必须带程序名。
    #[test]
    fn spawn_missing_program_errors_clearly() {
        let err = StdioChildTransport::spawn("definitely-not-a-real-binary-xyz", &[])
            .unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains("definitely-not-a-real-binary-xyz"), "实际: {msg}");
        assert!(msg.contains("stdio"), "实际: {msg}");
    }

    /// 插件只认 stdio 端点，且 connect 后返回可用传输。
    #[cfg(unix)]
    #[tokio::test]
    async fn plugin_handles_only_stdio() {
        let p = StdioPlugin;
        assert_eq!(p.id(), "stdio");
        assert!(p.can_handle(&TransportEndpoint::parse("stdio:cat").unwrap()));
        assert!(!p.can_handle(&TransportEndpoint::parse("tcp:127.0.0.1:1").unwrap()));

        let t = p
            .connect(&TransportEndpoint::parse("stdio:cat").unwrap())
            .await
            .unwrap();
        t.close().await.unwrap();
    }

    /// 插件被喂错端点时要明确拒绝，而不是 panic。
    #[tokio::test]
    async fn plugin_rejects_wrong_endpoint() {
        let p = StdioPlugin;
        let ep = TransportEndpoint::parse("tcp:127.0.0.1:1").unwrap();
        // 不用 unwrap_err：`Arc<dyn FrameTransport>` 没有 Debug，
        // 而 `unwrap_err` 要求 `T: Debug`。手动 match 更省事也更直白。
        let err = match p.connect(&ep).await {
            Ok(_) => panic!("stdio 插件不该接 tcp 端点"),
            Err(e) => e,
        };
        assert!(matches!(err, TransportError::Rejected { .. }), "{err}");
    }
}

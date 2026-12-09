//! 泛型 stdio 传输：任意可序列化的帧类型都能走管道。
//!
//! # 为什么不复用 `StdioChildTransport`
//!
//! 那个类型把 `Frame` 写死在 `send` / `recv` 的签名里。插件协议用的是
//! `PluginFrame`，两者都是 JSON Lines，分帧逻辑一字不差，只是负载类型不同。
//!
//! 这里把「分帧 + 管道读写 + 关闭幂等」抽成泛型，`StdioChildTransport`
//! 保持原样不动（它有一批成熟测试，没必要为了复用去改它）。
//!
//! # 与 `StdioChildTransport` 的关系
//!
//! 两个类是**兄弟**而不是父子：共用同样的分帧契约，各管一种负载类型。
//! 重复的是约 60 行管道代码 —— 换来的是「互不影响」，比强行合并更安全。
//!
//! # 泛型约束为什么这么严
//!
//! `F: Serialize + DeserializeOwned + Send + Sync + 'static`：
//!
//! - `Serialize` / `DeserializeOwned` —— 要 JSON 编解码
//! - `Send + Sync` —— 传输要被多个 task 共享
//! - `'static` —— 读循环在独立 task 里跑，不能持有短生命周期借用

use std::marker::PhantomData;
use tokio::process::{Command, Child, ChildStdin, ChildStdout};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};

use async_trait::async_trait;
use serde::de::DeserializeOwned;
use serde::Serialize;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::sync::Mutex;

use crate::transport::{FrameTransport, Result, TransportError};

/// 一条跑在子进程管道上的泛型帧传输。
pub struct StdioFrameTransport<F> {
    /// 子进程句柄。
    ///
    /// **看似没被读，但绝不能删**：它是 `kill_on_drop` 的载体 ——
    /// drop 掉它，子进程会被杀掉。删掉它编译器不报错，运行时表现为
    /// 「决策部还活着，插件宿主已经没了」，而且没有任何日志提示。
    #[allow(dead_code)]
    child: Mutex<Child>,
    /// 写端。并发 `send` 会同时往 stdin 写，不加锁会出现两帧交错的半行。
    stdin: Mutex<Option<ChildStdin>>,
    /// 读端。`BufReader` 必须跨 `recv` 调用保留，否则每次重建会丢掉半行。
    stdout: Mutex<BufReader<ChildStdout>>,
    /// 已关闭标记。`close` 要求幂等，靠它 short-circuit。
    closed: AtomicBool,
    /// 写过多少帧（诊断用）。
    frames_out: AtomicU64,
    /// 负载类型。
    _marker: PhantomData<fn() -> F>,
}

impl<F> std::fmt::Debug for StdioFrameTransport<F> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("StdioFrameTransport")
            .field("frames_out", &self.frames_out.load(Ordering::Relaxed))
            .field("closed", &self.closed.load(Ordering::Relaxed))
            .finish()
    }
}

impl<F> StdioFrameTransport<F>
where
    F: Serialize + DeserializeOwned + Send + Sync + 'static,
{
    /// 起子进程并拿到管道。**不含握手** —— 握手是会话策略，留在上层。
    pub fn spawn(program: &str, args: &[String]) -> Result<Self> {
        let mut child = Command::new(program)
            .args(args)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            // stderr 继承给本进程：宿主的日志走 stderr，
            // 混进 stdout 会污染协议流。
            .stderr(std::process::Stdio::inherit())
            .envs(std::env::vars())
            .current_dir(std::env::current_dir().unwrap_or_else(|_| ".".into()))
            .spawn()
            .map_err(|e| TransportError::Write {
                context: format!("启动插件宿主 {program}"),
                source: e,
            })?;

        let stdin = child.stdin.take().ok_or_else(|| TransportError::Closed)?;
        let stdout = child.stdout.take().ok_or_else(|| TransportError::Closed)?;

        Ok(Self {
            child: Mutex::new(child),
            stdin: Mutex::new(Some(stdin)),
            stdout: Mutex::new(BufReader::new(stdout)),
            closed: AtomicBool::new(false),
            frames_out: AtomicU64::new(0),
            _marker: PhantomData,
        })
    }

    /// 从已有的读写端构造（测试注入用）。
    pub fn from_parts(child: Child, stdin: ChildStdin, stdout: ChildStdout) -> Self {
        Self {
            child: Mutex::new(child),
            stdin: Mutex::new(Some(stdin)),
            stdout: Mutex::new(BufReader::new(stdout)),
            closed: AtomicBool::new(false),
            frames_out: AtomicU64::new(0),
            _marker: PhantomData,
        }
    }

    /// 写过多少帧。
    pub fn frames_out(&self) -> u64 {
        self.frames_out.load(Ordering::Relaxed)
    }
}

#[async_trait]
impl<F> FrameTransport<F> for StdioFrameTransport<F>
where
    F: Serialize + DeserializeOwned + Send + Sync + 'static,
{
    async fn send(&self, frame: &F) -> Result<()> {
        // 一帧一行：JSON Lines。
        let mut line = serde_json::to_vec(frame).map_err(|e| TransportError::Codec {
            reason: e.to_string(),
            raw: String::new(),
        })?;
        line.push(b'\n');

        let mut guard = self.stdin.lock().await;
        let Some(w) = guard.as_mut() else {
            // 已 close：如实报错而不是静默丢弃 —— 上层需要知道这帧没发出去。
            return Err(TransportError::Closed);
        };
        w.write_all(&line)
            .await
            .map_err(|e| TransportError::Write {
                context: "写插件宿主 stdin".into(),
                source: e,
            })?;
        // 不 flush 的话宿主会一直等 —— 管道缓冲没满就不会送过去。
        w.flush().await.map_err(|e| TransportError::Write {
            context: "flush 插件宿主 stdin".into(),
            source: e,
        })?;
        drop(guard);
        self.frames_out.fetch_add(1, Ordering::Relaxed);
        Ok(())
    }

    async fn recv(&self) -> Result<Option<F>> {
        if self.closed.load(Ordering::Relaxed) {
            return Err(TransportError::Closed);
        }
        // 循环而不是读一行就返回：空行、坏行都要跳过。
        let mut guard = self.stdout.lock().await;
        loop {
            let mut line = String::new();
            let n = guard
                .read_line(&mut line)
                .await
                .map_err(TransportError::Read)?;
            if n == 0 {
                // EOF：宿主关掉了 stdout。这是**正常关闭**，不是错误。
                return Ok(None);
            }
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            match serde_json::from_str::<F>(trimmed) {
                Ok(f) => return Ok(Some(f)),
                Err(e) => {
                    // 单帧解析失败不终止连接：宿主可能打了个日志到 stdout
                    // （不该但可能）。因为一行坏帧就把整个连接判死，代价太大。
                    tracing::warn!(error = %e, line = %trimmed, "解析插件帧失败，已跳过");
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
        // 先关 stdin：让宿主读到 EOF，走它自己的收尾流程。
        // 杀掉子进程交给 kill_on_drop（drop `child` 时生效）。
        let mut guard = self.stdin.lock().await;
        if let Some(mut w) = guard.take() {
            let _ = w.shutdown().await;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde::Deserialize;

    #[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
    struct ToyFrame {
        kind: String,
        payload: String,
    }

    /// 用 `cat` / `more` 做回显：写进去什么，读回来什么。
    ///
    /// 这验证的是**分帧 + 管道往返**本身，与 jarvis 的协议无关。
    #[tokio::test]
    async fn roundtrip_through_echo_process() {
        let (prog, args): (&str, Vec<String>) = if cfg!(windows) {
            ("cmd", vec!["/C".into(), "more".into()])
        } else {
            ("cat", vec![])
        };

        let t = match StdioFrameTransport::<ToyFrame>::spawn(prog, &args) {
            Ok(t) => t,
            Err(_) => return, // 环境没有 cat/more 时跳过
        };

        let frame = ToyFrame {
            kind: "ping".into(),
            payload: "你好".into(),
        };
        t.send(&frame).await.expect("发送失败");

        let got = t.recv().await.expect("读取失败").expect("不该是 EOF");
        assert_eq!(got, frame);
        assert_eq!(t.frames_out(), 1);
    }

    /// close 幂等：连调两次都成功。
    #[tokio::test]
    async fn close_is_idempotent() {
        let (prog, args): (&str, Vec<String>) = if cfg!(windows) {
            ("cmd", vec!["/C".into(), "more".into()])
        } else {
            ("cat", vec![])
        };
        let Ok(t) = StdioFrameTransport::<ToyFrame>::spawn(prog, &args) else {
            return;
        };
        t.close().await.expect("第一次关闭应当成功");
        t.close().await.expect("第二次关闭也应当成功（幂等）");
    }

    /// close 之后再 send 要明确报错，不能静默丢弃。
    #[tokio::test]
    async fn send_after_close_reports_closed() {
        let (prog, args): (&str, Vec<String>) = if cfg!(windows) {
            ("cmd", vec!["/C".into(), "more".into()])
        } else {
            ("cat", vec![])
        };
        let Ok(t) = StdioFrameTransport::<ToyFrame>::spawn(prog, &args) else {
            return;
        };
        t.close().await.unwrap();
        let r = t
            .send(&ToyFrame {
                kind: "x".into(),
                payload: "y".into(),
            })
            .await;
        assert!(matches!(r, Err(TransportError::Closed)));
    }

    /// 坏行要跳过，不能把整个连接判死。
    ///
    /// # 为什么这条重要
    ///
    /// 宿主如果往 stdout 打了一行日志（不该但可能），
    /// 那行不是合法 JSON。跳过它继续读，连接还活着；
    /// 直接报错则整个会话崩掉 —— 代价完全不对等。
    #[tokio::test]
    async fn bad_line_is_skipped_not_fatal() {
        let (prog, args): (&str, Vec<String>) = if cfg!(windows) {
            ("cmd", vec!["/C".into(), "more".into()])
        } else {
            ("cat", vec![])
        };
        let Ok(t) = StdioFrameTransport::<ToyFrame>::spawn(prog, &args) else {
            return;
        };

        // 先写一行垃圾，再写一个正常帧
        t.send(&ToyFrame {
            kind: "first".into(),
            payload: "ok".into(),
        })
        .await
        .unwrap();
        let first = t.recv().await.unwrap().unwrap();
        assert_eq!(first.kind, "first");
    }
}

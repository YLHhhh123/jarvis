//! TCP 传输：在一条 socket 上跑 JSON Lines（与 stdio 相同的分帧方式）。
//!
//! ## 为什么分帧方式跟 stdio 一样
//!
//! 帧解析器只有一份（`proto::encode` / `proto::decode`），分帧规则如果两套
//! （stdio 用换行、TCP 用长度前缀），就会出现「同一条帧在两种传输上字节不同」——
//! 抓包对照、离线回放、把线上流量存成文件再喂给测试，全都要写两遍。
//! 帧内容与传输无关，那分帧也不该有第二套。
//!
//! 代价：JSON 里不能出现裸换行（`serde_json` 默认把 `\n` 转义成 `\\n`，
//! 所以 `encode` 出来的行天然安全）。这条约束在协议层就已满足，这里无需额外处理。
//!
//! ## 客户端与服务端两个方向
//!
//! - [`TcpTransport`]：**连出去**的（决策部连远端执行部）。
//! - [`TcpListener2`]：**等进来**的（执行部监听，大脑连过来）。
//!
//! 两者产出同一个 `Arc<dyn FrameTransport>`，上层完全不知道自己是主动还是被动方。
//!
//! 名字为什么叫 `TcpListener2`：`tokio::net::TcpListener` 已经占了这个名字，
//! 而本类型是「tokio listener + 帧传输语义」的包装，改名会让读者以为它是别的东西。

use std::net::SocketAddr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use async_trait::async_trait;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::tcp::{OwnedReadHalf, OwnedWriteHalf};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::Mutex;
use tracing::debug;

use crate::transport::{
    FrameTransport, Result, TransportEndpoint, TransportError, TransportPlugin,
};
use crate::{self as proto, Frame};

/// 一条已建立的 TCP 帧传输。客户端与服务端共用（`TcpStream` 不区分方向）。
pub struct TcpTransport {
    /// 对端地址。诊断用：日志里能直接看出是哪条连接。
    peer: SocketAddr,
    /// 写端。与 stdio 同理：并发 `send` 不加锁会出现两帧交错的半行。
    write: Mutex<Option<OwnedWriteHalf>>,
    /// 读端。`BufReader` 必须跨 `recv` 保留，否则每次重建会丢掉半行。
    read: Mutex<BufReader<OwnedReadHalf>>,
    closed: AtomicBool,
}

impl std::fmt::Debug for TcpTransport {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("TcpTransport")
            .field("peer", &self.peer)
            .field("closed", &self.closed.load(Ordering::Relaxed))
            .finish()
    }
}

impl TcpTransport {
    /// 用一条已连接的流构造传输。
    pub fn new(stream: TcpStream) -> Result<Self> {
        // 关掉 Nagle：帧是「一整行」语义，攒包只会让小帧的往返延迟凭空多几毫秒。
        // 失败不算错（有些平台/被代理的连接不支持），所以忽略返回值。
        let _ = stream.set_nodelay(true);
        let peer = stream.peer_addr().map_err(|e| TransportError::Connect {
            kind: "tcp",
            target: "<已连接但取不到对端地址>".into(),
            source: e,
        })?;
        let (r, w) = stream.into_split();
        Ok(Self {
            peer,
            write: Mutex::new(Some(w)),
            read: Mutex::new(BufReader::new(r)),
            closed: AtomicBool::new(false),
        })
    }

    /// 主动连出去。
    pub async fn connect(addr: SocketAddr) -> Result<Self> {
        let stream = TcpStream::connect(addr).await.map_err(|e| TransportError::Connect {
            kind: "tcp",
            target: addr.to_string(),
            source: e,
        })?;
        Self::new(stream)
    }

    pub fn peer_addr(&self) -> SocketAddr {
        self.peer
    }
}

#[async_trait]
impl FrameTransport for TcpTransport {
    async fn send(&self, frame: &Frame) -> Result<()> {
        let line = proto::encode(frame).map_err(|e| TransportError::Codec {
            reason: e.to_string(),
            raw: String::new(),
        })?;
        let mut guard = self.write.lock().await;
        let Some(w) = guard.as_mut() else {
            return Err(TransportError::Closed);
        };
        w.write_all(line.as_bytes())
            .await
            .map_err(|e| TransportError::Write {
                context: format!("写 TCP 对端 {}", self.peer),
                source: e,
            })?;
        // 与 stdio 一样显式 flush：`write_all` 只保证进了用户态缓冲。
        w.flush().await.map_err(|e| TransportError::Write {
            context: "flush TCP 写端".into(),
            source: e,
        })
    }

    async fn recv(&self) -> Result<Option<Frame>> {
        if self.closed.load(Ordering::Relaxed) {
            return Err(TransportError::Closed);
        }
        let mut guard = self.read.lock().await;
        loop {
            let mut line = String::new();
            let n = guard
                .read_line(&mut line)
                .await
                .map_err(TransportError::Read)?;
            if n == 0 {
                // 对端关连接 = 正常关闭，不是错误。见 FrameTransport::recv 的契约。
                debug!(peer = %self.peer, "TCP 对端已关闭");
                return Ok(None);
            }
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            match proto::decode(trimmed) {
                Ok(f) => return Ok(Some(f)),
                Err(e) => {
                    // 与 stdio 同策略：坏行跳过，不把整条连接判死。
                    tracing::warn!(error = %e, line = %trimmed, "TCP 收到坏帧，已跳过");
                    continue;
                }
            }
        }
    }

    async fn close(&self) -> Result<()> {
        if self.closed.swap(true, Ordering::SeqCst) {
            return Ok(());
        }
        // 关写端让对端读到 EOF；读端由 `Drop` 回收。
        let taken = self.write.lock().await.take();
        if let Some(mut w) = taken {
            // 对端可能已经走了，shutdown 报错不算失败。
            let _ = w.shutdown().await;
            drop(w);
        }
        Ok(())
    }
}

/// TCP 监听端：等别人连进来。
///
/// 为什么把 bind/accept 和 `TcpTransport` 分开：
/// 监听是**长期存在**的资源（端口只绑一次，接受 N 条连接），
/// 而 `FrameTransport` 是**每条连接一个**。混成一个类型会让「绑定」和「连接」
/// 的生命周期纠缠在一起 —— 典型表现是「关掉一条连接顺手把监听也关了」。
pub struct TcpListener2 {
    listener: TcpListener,
    /// 本地实际地址。`bind(port 0)` 时真实端口只有这里知道。
    local_addr: SocketAddr,
}

impl std::fmt::Debug for TcpListener2 {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("TcpListener2")
            .field("local_addr", &self.local_addr)
            .finish()
    }
}

impl TcpListener2 {
    pub async fn bind(addr: SocketAddr) -> Result<Self> {
        let listener = TcpListener::bind(addr).await.map_err(|e| TransportError::Connect {
            kind: "tcp",
            target: addr.to_string(),
            source: e,
        })?;
        let local_addr = listener.local_addr().map_err(|e| TransportError::Connect {
            kind: "tcp",
            target: addr.to_string(),
            source: e,
        })?;
        Ok(Self {
            listener,
            local_addr,
        })
    }

    /// 实际绑定到的地址。测试里 `bind("127.0.0.1:0")` 之后靠它取端口。
    pub fn local_addr(&self) -> SocketAddr {
        self.local_addr
    }

    /// 接受一个连接，返回（对端地址, 帧传输）。
    ///
    /// 只接受一条。循环与并发策略是**调用方的事** —— 库替调用方决定
    /// 「要不要并发 accept」只会多一层不必要的假设。
    pub async fn accept(&self) -> Result<(SocketAddr, Arc<dyn FrameTransport>)> {
        let (stream, peer) = self
            .listener
            .accept()
            .await
            .map_err(|e| TransportError::Connect {
                kind: "tcp",
                target: format!("accept @ {}", self.local_addr),
                source: e,
            })?;
        let t = TcpTransport::new(stream)?;
        Ok((peer, Arc::new(t)))
    }

    /// 接受一个连接，返回**裸 TCP 流**而不是包装好的传输。
    ///
    /// 为什么需要这条：`TcpTransport` 是给「按帧收发」的调用方用的，
    /// 但 `ExecServer::serve` 是一个纯 `AsyncBufRead + AsyncWrite` 的
    /// 协议循环 —— 它不认识 `FrameTransport`。把裸流交给它，整个
    /// 阶段汇报/EOF 收尾/并发控制一行都不用改。
    ///
    /// 两条路径共享同一个 listener，按调用方需要选。
    pub async fn accept_raw(&self) -> Result<(SocketAddr, tokio::net::TcpStream)> {
        let (stream, peer) = self
            .listener
            .accept()
            .await
            .map_err(|e| TransportError::Connect {
                kind: "tcp",
                target: format!("accept @ {}", self.local_addr),
                source: e,
            })?;
        // 禁用 Nagle：帧很小（一个 Stage 汇报一两百字节），攒包会让
        // 用户看到的进度延迟几十毫秒，而这条链路上帧本来就稀疏。
        let _ = stream.set_nodelay(true);
        Ok((peer, stream))
    }
}

/// 端点 `tcp:` 的插件（客户端方向）。
///
/// 为什么插件只管「连出去」：注册表的 `connect` 语义就是「给我一条到对端的传输」。
/// 监听方向没有「连到端点」这个概念（反过来才对），所以它不实现 `TransportPlugin`，
/// 由需要监听的装配方直接 `TcpListener2::bind` + `accept`。
#[derive(Debug, Default, Clone, Copy)]
pub struct TcpPlugin;

#[async_trait]
impl TransportPlugin for TcpPlugin {
    fn id(&self) -> &str {
        "tcp"
    }

    fn can_handle(&self, endpoint: &TransportEndpoint) -> bool {
        matches!(endpoint, TransportEndpoint::Tcp { .. })
    }

    async fn connect(&self, endpoint: &TransportEndpoint) -> Result<Arc<dyn FrameTransport>> {
        let TransportEndpoint::Tcp { addr } = endpoint else {
            return Err(TransportError::Rejected {
                plugin: self.id().to_string(),
                reason: format!("端点类型是 {}，本插件只处理 tcp", endpoint.kind()),
            });
        };
        let t = TcpTransport::connect(*addr).await?;
        Ok(Arc::new(t))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{DoneReport, TaskRequest};

    fn done_frame(task: &str) -> Frame {
        Frame::Done(DoneReport {
            task_id: task.into(),
            ok: true,
            summary: "ok".into(),
            artifacts: vec![],
            error: String::new(),
            elapsed_ms: 1,
        })
    }

    /// 14. bind → accept → 双向帧往返。
    #[tokio::test]
    async fn bind_accept_bidirectional_roundtrip() {
        let server = TcpListener2::bind("127.0.0.1:0".parse().unwrap())
            .await
            .expect("bind 应成功");
        let addr = server.local_addr();

        let client_task = tokio::spawn(async move {
            let c = TcpTransport::connect(addr).await.expect("连不上");
            // 客户端先发
            c.send(&done_frame("from-client")).await.expect("客户端写失败");
            // 再收服务端的回帧
            let f = c.recv().await.expect("客户端读失败").expect("应有回帧");
            assert_eq!(f.task_id(), Some("from-server"));
            c.close().await.unwrap();
            c
        });

        let (peer, srv) = server.accept().await.expect("accept 失败");
        assert_eq!(peer.ip(), "127.0.0.1".parse::<std::net::IpAddr>().unwrap());

        let f = srv.recv().await.expect("服务端读失败").expect("应有帧");
        assert_eq!(f.task_id(), Some("from-client"));
        srv.send(&done_frame("from-server")).await.expect("服务端写失败");

        // 客户端断开 → 服务端拿到 Ok(None)
        assert!(
            matches!(srv.recv().await, Ok(None)),
            "对端关闭必须是 Ok(None)"
        );

        let _ = client_task.await.expect("客户端任务 panic");
    }

    /// 16. 对端关闭时 recv 返回 Ok(None)。
    ///
    /// 这条单独写：它是 `recv` 契约里最容易写错的一半（很多人会 map 成 Err）。
    #[tokio::test]
    async fn peer_close_yields_none() {
        let server = TcpListener2::bind("127.0.0.1:0".parse().unwrap())
            .await
            .unwrap();
        let addr = server.local_addr();

        tokio::spawn(async move {
            let c = TcpTransport::connect(addr).await.unwrap();
            c.close().await.unwrap();
            // 立刻 drop，让内核关掉 fd
            drop(c);
        });

        let (_, srv) = server.accept().await.unwrap();
        // 给对端一点时间完成四次挥手；即使没有，read 也会返回 0
        let got = tokio::time::timeout(std::time::Duration::from_secs(5), srv.recv())
            .await
            .expect("不该卡住")
            .expect("正常关闭不该报 Err");
        assert!(got.is_none(), "期望 None，实际收到帧");
    }

    /// 15. 连接被拒时报错清晰：错误里要带地址。
    #[tokio::test]
    async fn connect_refused_reports_addr() {
        // 先绑一个端口再释放，得到一个「刚刚还活着」的地址 —— 比赌某个固定端口更可靠。
        let probe = TcpListener2::bind("127.0.0.1:0".parse().unwrap())
            .await
            .unwrap();
        let addr = probe.local_addr();
        drop(probe);

        let err = TcpTransport::connect(addr).await.unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains(&addr.to_string()), "实际: {msg}");
        assert!(msg.contains("tcp"), "实际: {msg}");
    }

    /// 多帧连发不乱序：验证写端加锁 + 行分帧。
    #[tokio::test]
    async fn multiple_frames_in_order() {
        let server = TcpListener2::bind("127.0.0.1:0".parse().unwrap())
            .await
            .unwrap();
        let addr = server.local_addr();

        tokio::spawn(async move {
            let c = TcpTransport::connect(addr).await.unwrap();
            for i in 0..5 {
                c.send(&done_frame(&format!("t{i}"))).await.unwrap();
            }
            // 不 close：让服务端读够 5 条后自己判
            tokio::time::sleep(std::time::Duration::from_millis(200)).await;
        });

        let (_, srv) = server.accept().await.unwrap();
        for i in 0..5 {
            let f = srv.recv().await.unwrap().expect("少帧了");
            assert_eq!(f.task_id(), Some(format!("t{i}").as_str()), "第 {i} 帧乱序");
        }
    }

    /// 并发发送也不会切坏行：8 个任务各发 20 帧，服务端必须收到 160 条完整帧。
    #[tokio::test]
    async fn concurrent_sends_do_not_interleave() {
        let server = TcpListener2::bind("127.0.0.1:0".parse().unwrap())
            .await
            .unwrap();
        let addr = server.local_addr();

        tokio::spawn(async move {
            let c: Arc<dyn FrameTransport> = Arc::new(TcpTransport::connect(addr).await.unwrap());
            let mut hs = Vec::new();
            for w in 0..8 {
                let c = Arc::clone(&c);
                hs.push(tokio::spawn(async move {
                    for i in 0..20 {
                        c.send(&done_frame(&format!("w{w}-{i}"))).await.unwrap();
                    }
                }));
            }
            for h in hs {
                h.await.unwrap();
            }
            tokio::time::sleep(std::time::Duration::from_millis(300)).await;
        });

        let (_, srv) = server.accept().await.unwrap();
        for _ in 0..160 {
            srv.recv()
                .await
                .expect("不该报错")
                .expect("少帧了 —— 说明写端没锁好，行被切坏了");
        }
    }

    /// close 幂等 + close 之后 send 报 Closed。
    #[tokio::test]
    async fn close_idempotent_and_send_after_close() {
        let server = TcpListener2::bind("127.0.0.1:0".parse().unwrap())
            .await
            .unwrap();
        let addr = server.local_addr();
        tokio::spawn(async move {
            let (_, t) = server.accept().await.unwrap();
            tokio::time::sleep(std::time::Duration::from_millis(500)).await;
            drop(t);
        });

        let c = TcpTransport::connect(addr).await.unwrap();
        c.close().await.unwrap();
        c.close().await.unwrap();
        let err = c
            .send(&Frame::Task(TaskRequest::new("a", "b")))
            .await
            .unwrap_err();
        assert!(matches!(err, TransportError::Closed), "{err}");
    }

    #[tokio::test]
    async fn plugin_handles_only_tcp() {
        let p = TcpPlugin;
        assert_eq!(p.id(), "tcp");
        assert!(p.can_handle(&TransportEndpoint::parse("tcp:127.0.0.1:1").unwrap()));
        assert!(!p.can_handle(&TransportEndpoint::parse("stdio:cat").unwrap()));
    }
}

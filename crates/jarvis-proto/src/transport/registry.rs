//! 插件注册表：按端点挑一个能处理的插件，连上去。
//!
//! 为什么需要注册表而不是让调用方 `match` 端点：
//! `match` 会把「有哪几种传输」写死在调用点。加一种传输要改调用点、
//! 改测试、改文档；而注册表只需要在 `with_builtins()` 里多 `register` 一行。
//!
//! 关于锁的选择：`register(&self)` 是同步方法（签名由需求固定），
//! 所以用 `std::sync::RwLock` 而不是 `tokio::sync::RwLock` ——
//! 后者要在同步上下文里 `blocking_write`，反而更丑。
//! 代价是临界区里**绝不能 await**，本文件的写法是：锁内只做查找与克隆 Arc，
//! 出锁之后再 connect。这条约束比锁类型本身更重要。

use std::collections::BTreeMap;
use std::sync::{Arc, RwLock};

use crate::transport::{
    FrameTransport, Result, TransportEndpoint, TransportError, TransportPlugin,
};

/// 插件表。内部可变（`register` 只要 `&self`），可以放在 `Arc` 里全进程共享。
#[derive(Default)]
pub struct TransportRegistry {
    /// 用 BTreeMap 而不是 Vec：`register` 要按 id 覆盖，线性查找每次 O(n)；
    /// 且 BTreeMap 让 `list()` 顺序稳定 —— 测试断言与日志 diff 都受益。
    plugins: RwLock<BTreeMap<String, Arc<dyn TransportPlugin>>>,
}

impl std::fmt::Debug for TransportRegistry {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // `dyn TransportPlugin` 不带 Debug，只打印 id 列表。
        f.debug_struct("TransportRegistry")
            .field("plugins", &self.list())
            .finish()
    }
}

impl TransportRegistry {
    /// 空表。
    pub fn new() -> Self {
        Self {
            plugins: RwLock::new(BTreeMap::new()),
        }
    }

    /// 内置插件：stdio + tcp。
    ///
    /// 为什么内置只放这两个：unix 有平台限制（Windows 上没有），
    /// http 需要额外的会话语义（长轮询/websocket 二选一，还没定）。
    /// 把它们塞进「内置」会让「默认能用」这件事带上平台问号。
    pub fn with_builtins() -> Self {
        let r = Self::new();
        r.register(Arc::new(crate::transport::stdio::StdioPlugin));
        r.register(Arc::new(crate::transport::tcp::TcpPlugin));
        r
    }

    /// 注册（或覆盖）一个插件。
    ///
    /// **同 id 覆盖**而不是报错：插件 id 是「传输种类」的标识（`stdio`/`tcp`），
    /// 不是实例标识。装配方想用自己调过参数的 stdio 插件替换内置版本，
    /// 是合理需求；报错只会逼调用方去改内置清单。
    pub fn register(&self, plugin: Arc<dyn TransportPlugin>) {
        let id = plugin.id().to_string();
        // 写锁中毒不该让服务挂掉：这里的数据只是插件表，
        // 中毒说明别处 panic 了，但那与「注册一个插件」无关。
        let mut g = match self.plugins.write() {
            Ok(g) => g,
            Err(p) => p.into_inner(),
        };
        g.insert(id, plugin);
    }

    /// 已注册的插件 id（按字典序，输出稳定）。
    pub fn list(&self) -> Vec<String> {
        match self.plugins.read() {
            Ok(g) => g.keys().cloned().collect(),
            Err(p) => p.into_inner().keys().cloned().collect(),
        }
    }

    /// 按端点找插件并连接。
    pub async fn connect(&self, endpoint: &TransportEndpoint) -> Result<Arc<dyn FrameTransport>> {
        // 关键：锁内只挑插件，出锁再连。connect 里有 spawn/connect/DNS 之类
        // 可能耗时几百毫秒的操作，持锁做这个会把整个注册表堵住。
        let picked = {
            let g = match self.plugins.read() {
                Ok(g) => g,
                Err(p) => p.into_inner(),
            };
            g.values()
                .find(|p| p.can_handle(endpoint))
                .map(Arc::clone)
                .ok_or_else(|| TransportError::NoPlugin {
                    endpoint: endpoint.to_string(),
                    kind: endpoint.kind(),
                    available: g.keys().cloned().collect(),
                })?
        };
        picked.connect(endpoint).await
    }

    /// 从字符串解析端点并连接。
    ///
    /// 解析错误包成 `TransportError::Endpoint`，好处是调用方只 match 一个错误类型；
    /// 内层字符串已带期望格式，不会在这一层丢失信息。
    pub async fn connect_str(&self, s: &str) -> Result<Arc<dyn FrameTransport>> {
        let endpoint = TransportEndpoint::parse(s).map_err(TransportError::Endpoint)?;
        self.connect(&endpoint).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::transport::{FrameTransport, TransportPlugin};
    use crate::Frame;
    use async_trait::async_trait;
    use std::sync::atomic::{AtomicUsize, Ordering};

    /// 一个什么都不做的假传输，用来验证注册表的路由。
    struct NullTransport {
        hits: Arc<AtomicUsize>,
    }

    #[async_trait]
    impl FrameTransport for NullTransport {
        async fn send(&self, _f: &Frame) -> Result<()> {
            self.hits.fetch_add(1, Ordering::Relaxed);
            Ok(())
        }
        async fn recv(&self) -> Result<Option<Frame>> {
            Ok(None)
        }
        async fn close(&self) -> Result<()> {
            Ok(())
        }
    }

    /// 只认某一种 kind 的插件，用来验证「谁能处理我」。
    struct KindPlugin {
        id: &'static str,
        kind: &'static str,
        connects: Arc<AtomicUsize>,
    }

    #[async_trait]
    impl TransportPlugin for KindPlugin {
        fn id(&self) -> &str {
            self.id
        }
        fn can_handle(&self, endpoint: &TransportEndpoint) -> bool {
            endpoint.kind() == self.kind
        }
        async fn connect(&self, _e: &TransportEndpoint) -> Result<Arc<dyn FrameTransport>> {
            self.connects.fetch_add(1, Ordering::Relaxed);
            Ok(Arc::new(NullTransport {
                hits: Arc::new(AtomicUsize::new(0)),
            }))
        }
    }

    fn plugin(id: &'static str, kind: &'static str) -> (Arc<KindPlugin>, Arc<AtomicUsize>) {
        let n = Arc::new(AtomicUsize::new(0));
        (
            Arc::new(KindPlugin {
                id,
                kind,
                connects: Arc::clone(&n),
            }),
            n,
        )
    }

    /// 注册后按端点能找到，并且真的走到对应插件的 connect。
    #[tokio::test]
    async fn register_then_route() {
        let reg = TransportRegistry::new();
        let (stdio, stdio_hits) = plugin("stdio", "stdio");
        let (tcp, tcp_hits) = plugin("tcp", "tcp");
        reg.register(stdio);
        reg.register(tcp);

        assert_eq!(reg.list(), vec!["stdio", "tcp"]);

        let ep = TransportEndpoint::parse("stdio:jarvis exec").unwrap();
        let t = reg.connect(&ep).await.unwrap();
        t.close().await.unwrap();
        assert_eq!(stdio_hits.load(Ordering::Relaxed), 1);
        assert_eq!(tcp_hits.load(Ordering::Relaxed), 0, "不该串到 tcp 插件");

        let ep = TransportEndpoint::parse("tcp:127.0.0.1:1").unwrap();
        reg.connect(&ep).await.unwrap();
        assert_eq!(tcp_hits.load(Ordering::Relaxed), 1);
        assert_eq!(stdio_hits.load(Ordering::Relaxed), 1);
    }

    /// 没人能处理时，错误里必须列出已注册项 —— 否则用户不知道是不是拼错了。
    #[tokio::test]
    async fn no_plugin_lists_available() {
        let reg = TransportRegistry::new();
        let (stdio, _) = plugin("stdio", "stdio");
        reg.register(stdio);

        let ep = TransportEndpoint::parse("unix:/run/x.sock").unwrap();
        // `Arc<dyn FrameTransport>` 无 Debug，不用 unwrap_err（它要求 T: Debug）
        let err = match reg.connect(&ep).await {
            Ok(_) => panic!("unix 端点没有插件，不该连上"),
            Err(e) => e,
        };
        let msg = err.to_string();
        assert!(matches!(err, TransportError::NoPlugin { .. }), "{msg}");
        assert!(msg.contains("unix"), "实际: {msg}");
        assert!(msg.contains("stdio"), "实际: {msg}");
    }

    /// 同 id 覆盖：后注册的生效，list 不重复。
    #[tokio::test]
    async fn same_id_overwrites() {
        let reg = TransportRegistry::new();
        let (a, a_hits) = plugin("stdio", "stdio");
        let (b, b_hits) = plugin("stdio", "stdio");
        reg.register(a);
        reg.register(b);
        assert_eq!(reg.list(), vec!["stdio"]);

        let ep = TransportEndpoint::parse("stdio:x").unwrap();
        reg.connect(&ep).await.unwrap();
        assert_eq!(a_hits.load(Ordering::Relaxed), 0, "旧的应被覆盖");
        assert_eq!(b_hits.load(Ordering::Relaxed), 1);
    }

    /// connect_str：解析失败要包成 Endpoint 错误，且保留期望格式。
    #[tokio::test]
    async fn connect_str_reports_bad_format() {
        let reg = TransportRegistry::with_builtins();
        let err = match reg.connect_str("nope:123").await {
            Ok(_) => panic!("「nope:」不是合法传输前缀"),
            Err(e) => e,
        };
        assert!(matches!(err, TransportError::Endpoint(_)), "{err}");
        assert!(err.to_string().contains("stdio:"), "实际: {err}");
    }

    #[test]
    fn with_builtins_has_stdio_and_tcp() {
        let reg = TransportRegistry::with_builtins();
        let ids = reg.list();
        assert!(ids.contains(&"stdio".to_string()), "{ids:?}");
        assert!(ids.contains(&"tcp".to_string()), "{ids:?}");
    }
}

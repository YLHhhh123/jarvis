//! 传输插件层：把「大脑怎么连执行部」从硬编码变成可插拔。
//!
//! ## 为什么要这一层
//!
//! 改造前，`jarvis-brain` 里只有 `StdioExecutor` 一种实现，它同时承担了三件事：
//!
//! 1. **起子进程并持有管道**（传输）
//! 2. **按 `task_id` 把帧分发给各任务的广播通道**（分发）
//! 3. **握手、能力协商**（会话策略）
//!
//! 三件事耦合在一个结构体里，结果是「想换成本地 socket」就得复制 490 行，
//! 而且复制出来的那份会和原件慢慢漂移。
//!
//! 这一层只切走**第 1 件**：
//!
//! ```text
//!   StdioExecutor (jarvis-brain)   ← 分发 + 握手（会话策略，留在上层）
//!          │  只认 Arc<dyn FrameTransport>
//!          ▼
//!   TransportRegistry ──► TransportPlugin ──► FrameTransport
//!                                               ├── StdioChildTransport
//!                                               ├── TcpTransport
//!                                               └── (未来) Unix / Http
//! ```
//!
//! 判断标准很简单：**「换个传输方式会不会影响这段代码的语义」**。
//! `task_id` 分发、握手超时、终态清理 —— 换 TCP 也一样要做，留在上层。
//! 「字节怎么写到对端」—— 只有传输层知道，进插件。
//!
//! ## 三个 trait 的分工
//!
//! - [`FrameTransport`]：**一条已建立的连接**。只有收发关三个动作。
//!   调用方看到的永远是「帧进、帧出」，不知道底下是管道还是 socket。
//! - [`TransportPlugin`]：**一种传输方式的工厂**。回答「我能处理这种端点吗」
//!   和「给我连上它」。插件是无状态的，可以被多处并发调用。
//! - [`TransportRegistry`]：**插件表**。按端点挑插件，挑不到要说清有哪些可选。
//!
//! ## 关于 `recv` 返回 `Result<Option<Frame>>`
//!
//! 见 [`FrameTransport::recv`] 的注释：`None` 与 `Err` 必须分开，
//! 否则日志里分不清「执行部正常退出」和「通信炸了」。

use std::sync::Arc;

use async_trait::async_trait;

use crate::Frame;

pub mod endpoint;
pub mod registry;
pub mod stdio;
pub mod stdio_generic;
pub mod tcp;

pub use endpoint::{TransportEndpoint, ENDPOINT_FORMS};
pub use registry::TransportRegistry;
pub use stdio::StdioChildTransport;
pub use tcp::{TcpListener2, TcpTransport};

/// 传输层错误。
///
/// 为什么自带一套错误类型而不是复用 `ProtoErrorKind`：
/// 协议错误描述的是「帧内容不对」，传输错误描述的是「连不上/写不出去/读断了」。
/// 两者的处置完全不同（前者该修对端逻辑，后者该重连或改配置），
/// 混成一个枚举会让调用方的 `match` 分不清该打印什么。
#[derive(Debug, thiserror::Error)]
pub enum TransportError {
    /// 端点字符串不合法。消息里一定带期望格式。
    #[error("端点解析失败: {0}")]
    Endpoint(String),

    /// 没有任何插件能处理这种端点。`available` 是已注册的 id 列表 ——
    /// 只说「不支持」等于让用户猜是不是拼错了 id。
    #[error("没有传输能处理端点 {endpoint}（类型 {kind}）。已注册: {available:?}")]
    NoPlugin {
        endpoint: String,
        kind: &'static str,
        available: Vec<String>,
    },

    /// 插件明确拒绝：类型对得上但内容它处理不了（比如 unix 端点跑在非 unix 平台）。
    #[error("传输「{plugin}」拒绝该端点: {reason}")]
    Rejected { plugin: String, reason: String },

    /// 建立连接失败（起进程失败、connect 被拒、bind 失败…）。
    #[error("建立 {kind} 连接失败（{target}）: {source}")]
    Connect {
        kind: &'static str,
        target: String,
        #[source]
        source: std::io::Error,
    },

    /// 写失败。带 `context` 说明是在写什么阶段炸的（日志里最有用的一条信息）。
    #[error("{context} 失败: {source}")]
    Write {
        context: String,
        #[source]
        source: std::io::Error,
    },

    /// 读失败。注意：**正常 EOF 不走这里**，走 `Ok(None)`。
    #[error("读取失败: {0}")]
    Read(#[source] std::io::Error),

    /// 帧的编解码失败。带上原始行便于复现。
    #[error("帧编解码失败: {reason}（原始内容: {raw}）")]
    Codec { reason: String, raw: String },

    /// 传输已关闭。重复关闭是幂等的，这个错误只在「关了还想收」时出现。
    #[error("传输已关闭")]
    Closed,
}

pub type Result<T> = std::result::Result<T, TransportError>;

/// 一条**已建立的**帧传输。
///
/// 实现方只需要保证：`send` 写出去的字节，对端能完整收到一条帧；
/// `recv` 每次返回一条完整帧，或者 `None`（对端关了），或者 `Err`（炸了）。
///
/// 分帧方式由实现决定（stdio/tcp 都用 JSON Lines），但**契约不暴露分帧细节** ——
/// 上层不该关心换行符还是长度前缀。
///
/// # 泛型参数 `F`
///
/// 原本这个 trait 硬绑定 `Frame`（执行部协议）。加泛型是为了让
/// **插件协议**（`plugin::PluginFrame`）也能复用同一套分帧与管道代码 ——
/// 两者都是 JSON Lines，分帧逻辑一字不差，只是负载类型不同。
///
/// 默认参数 `F = Frame` 保证所有现有用法（`Arc<dyn FrameTransport>`）
/// 一个字都不用改。
#[async_trait]
pub trait FrameTransport<F = Frame>: Send + Sync {
    /// 发一帧。
    ///
    /// 实现必须做到「要么整帧送达，要么报错」，不能出现半帧 ——
    /// 一旦半帧落地，对端的行解析器会把后续帧全读歪。
    async fn send(&self, frame: &F) -> Result<()>;

    /// 收一帧。
    ///
    /// **`Ok(None)` 表示对端正常关闭，不是错误。**
    ///
    /// 为什么这条区分值得写进签名而不是靠日志猜：
    /// - `None` 是「执行部退出了，该收尾」—— 上层要清理通道、给等待者发 Closed、
    ///   返回「做到哪一步断了」。
    /// - `Err` 是「通信出问题了」—— 上层要报警、可能要重连。
    ///
    /// 把两者混成一个 `Err`，日志里就只剩「读失败」，运维得翻代码才知道
    /// 是正常退出还是网线被拔。这类区分一旦丢掉就再也补不回来。
    async fn recv(&self) -> Result<Option<F>>;

    /// 关闭传输。**幂等**：重复调用必须成功（第二次什么都不做）。
    ///
    /// 为什么要求幂等：`Drop`、显式 shutdown、读循环发现 EOF 三条路径都会调它，
    /// 谁先到不确定。不幂等就会出现「关闭时偶发报错」这种最难查的 bug。
    async fn close(&self) -> Result<()>;
}

/// 一种传输方式的工厂。
///
/// 无状态：`&self` 上就不该有可变状态，同一插件实例会被并发调用。
#[async_trait]
pub trait TransportPlugin: Send + Sync {
    /// 插件 id，如 `"stdio"` / `"tcp"`。注册表用它判重与列清单。
    fn id(&self) -> &str;

    /// 能不能处理这个端点。
    ///
    /// 必须是**纯判断、零副作用**：注册表会在挑选阶段调用它，
    /// 这里做 I/O 会让「挑插件」变成「可能卡住的操作」。
    fn can_handle(&self, endpoint: &TransportEndpoint) -> bool;

    /// 连上端点，返回可用的传输。
    ///
    /// 只做「连接」：**不握手、不协商**。握手属于会话策略，留在上层
    /// （`StdioExecutor` 已经有一套 Hello→Ready 流程，换传输不该重写它）。
    async fn connect(&self, endpoint: &TransportEndpoint) -> Result<Arc<dyn FrameTransport>>;
}

#[cfg(test)]
mod tests {
    use super::*;

    /// trait 必须是对象安全的：注册表里存的是 `Arc<dyn TransportPlugin>`。
    /// 这条测试是编译期断言 —— 若哪天有人给 trait 加了泛型方法，这里先炸。
    #[test]
    fn traits_are_object_safe() {
        fn _takes_plugin(_: Arc<dyn TransportPlugin>) {}
        fn _takes_transport(_: Arc<dyn FrameTransport>) {}
        fn _takes_endpoint(_: &TransportEndpoint) {}
    }

    /// 错误消息必须带「为什么」：NoPlugin 要列出已注册项。
    #[test]
    fn no_plugin_error_lists_available() {
        let e = TransportError::NoPlugin {
            endpoint: "unix:/x".into(),
            kind: "unix",
            available: vec!["stdio".into(), "tcp".into()],
        };
        let s = e.to_string();
        assert!(s.contains("unix"), "实际: {s}");
        assert!(s.contains("stdio"), "实际: {s}");
        assert!(s.contains("tcp"), "实际: {s}");
    }
}

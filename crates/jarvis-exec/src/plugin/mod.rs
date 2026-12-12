//! 插件框架：把「执行方式」变成可替换的部件。
//!
//! ## 为什么是 trait 而不是枚举
//!
//! 执行方式的差异极大：
//!
//! | 后端 | 有没有 pid | 传输 | 失败形态 |
//! |------|-----------|------|---------|
//! | local | 有 | 管道 | 退出码 / 信号 |
//! | mcp | 无（只有一个请求 id） | JSON-RPC | JSON-RPC error 对象 |
//! | http | 无 | HTTP | 状态码 / 超时 |
//! | docker | 有（容器 id） | socket | 容器退出码 |
//!
//! 用枚举就得让所有分支挤在同一个 `match` 里：加一种后端要动内核，
//! 删一种后端编译器不拦（`_ =>` 兜底），而且每个分支都要处理别的分支才有的字段。
//! 用 trait，加后端 = 加一个文件 + 注册一行，内核一行不改。
//!
//! ## 三个必须存在的成员
//!
//! - [`ExecBackend::can_handle`]：**谁来跑这个任务**。任务只带一段
//!   `annotation` 文本，必须有东西决定它该给谁。这是路由的唯一依据。
//! - [`ExecBackend::execute`]：**怎么跑**。逐阶段回调，所以进度条对
//!   所有后端都一样（HTTP 也会发 Accept → Run → Verify → Done）。
//! - [`ExecBackend::capabilities`]：**能承诺什么**。进握手 `Ready` 帧，
//!   让决策部知道能不能取消、能并发多少。

pub mod context;
pub mod registry;

// 便捷再导出：`plugin::{BackendRegistry, BackendContext}` 比
// `plugin::registry::BackendRegistry` 更好写，也让 doctest / 外部调用统一。
pub use context::BackendContext;
pub use registry::BackendRegistry;

use crate::kernel::process::CancelToken;
use crate::kernel::Result;
use crate::runner::{ExecResult, StageSink};

use async_trait::async_trait;
use std::sync::Arc;

/// 能力分类。用于「这一类任务该给谁」的粗筛，以及配置界面的展示。
///
/// 为什么还要一个枚举（既然已经有 trait）：`capabilities()` 要进协议帧，
/// 而 trait object 不能序列化。粗分类是可以跨进程传递的那部分信息。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ExecCapability {
    /// 本地子进程（现有能力）
    LocalProcess,
    /// MCP 服务端提供的工具
    McpTool,
    /// HTTP 请求
    HttpRequest,
    /// 容器内执行
    Container,
    /// 远程节点
    RemoteNode,
}

impl ExecCapability {
    /// 稳定的短名。用于日志、配置和协议自报 —— **不要改**，改了对端解析就断。
    pub fn as_str(&self) -> &'static str {
        match self {
            ExecCapability::LocalProcess => "local_process",
            ExecCapability::McpTool => "mcp_tool",
            ExecCapability::HttpRequest => "http_request",
            ExecCapability::Container => "container",
            ExecCapability::RemoteNode => "remote_node",
        }
    }
}

impl std::fmt::Display for ExecCapability {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.as_str())
    }
}

/// 一个执行后端。
///
/// 用 `#[async_trait]` 而不是原生 `async fn in trait`：
/// 后者目前不是 dyn-compatible，装不进 `Arc<dyn ExecBackend>`，
/// 而注册表必须存 trait object（后端类型在编译期未知）。
#[async_trait]
pub trait ExecBackend: Send + Sync {
    /// 后端 id，如 `"local"` / `"mcp:filesystem"` / `"http"`。
    ///
    /// 要求全局唯一：注册表用它做重复检测与日志标识。
    fn id(&self) -> &str;

    /// 能力分类。
    fn capability(&self) -> ExecCapability;

    /// 这个后端能不能处理这个任务。
    ///
    /// 为什么要有它：任务只带 `annotation`（一段文本），
    /// 需要有个东西决定「这句该给谁跑」。local 认命令、
    /// mcp 认 `mcp:tool_name` 前缀、http 认 URL。
    ///
    /// 实现要求：**纯判定，不做 I/O、不 await**。它在路由热路径上，
    /// 每个任务会对每个后端调一次。
    fn can_handle(&self, task: &jarvis_proto::TaskRequest) -> bool;

    /// 执行，逐阶段回调。
    ///
    /// 契约（与 [`crate::runner`] 一致，所有后端都必须遵守）：
    /// - 至少发出 `Accept` 与 `Done` 两个阶段；
    /// - `Done` 必须是最后一个，且状态是终态；
    /// - 返回 `Ok` 表示「跑完了」（哪怕业务失败），`Err` 只表示执行部自身故障。
    async fn execute(
        &self,
        task: &jarvis_proto::TaskRequest,
        sink: Arc<dyn StageSink>,
        cancel: CancelToken,
    ) -> Result<ExecResult>;

    /// 自报能力（进 Ready 帧）。
    ///
    /// 默认值刻意保守：不可取消、不可交互、并发 1、不支持流式。
    /// 后端想放宽必须显式写出来 —— 反过来（默认乐观）会让握手帧撒谎。
    fn capabilities(&self) -> BackendCapabilities {
        BackendCapabilities::default()
    }

    /// 被接受之前的自查。
    ///
    /// 为什么需要它：旧版在协议层先解析命令，解析失败就 `Ack(false) + Done`。
    /// 改成路由之后，解析发生在后端内部，协议层看不到失败了 ——
    /// 决策部会收到「已接受」然后等一个永远不会来的 Done。
    /// `preflight` 让后端在**接单之前**把「这条我跑不了」说出来，
    /// 协议层照旧回 `Ack(false) + Done`，状态机闭环不变。
    ///
    /// 默认实现返回 `Ok(())`（「接得住，细节到执行时再说」）。
    /// 实现要求：**纯判定，不做 I/O、不 await**。
    fn preflight(&self, _task: &jarvis_proto::TaskRequest) -> Result<()> {
        Ok(())
    }

    /// 带上下文的执行。默认实现丢掉上下文、转调 [`ExecBackend::execute`]。
    ///
    /// 为什么两个入口：`execute` 是最小契约（测试与嵌入式调用方便）；
    /// `execute_with_ctx` 给需要 pid 槽、超时预算的后端用。
    /// 默认转发保证「只实现 `execute` 的后端」照常工作。
    async fn execute_with_ctx(
        &self,
        task: &jarvis_proto::TaskRequest,
        sink: Arc<dyn StageSink>,
        cancel: CancelToken,
        _ctx: &BackendContext,
    ) -> Result<ExecResult> {
        self.execute(task, sink, cancel).await
    }

    /// 把 `Arc<dyn ExecBackend>` 取成具体的适配器后端。
    ///
    /// # 为什么需要这个「向下转型」
    ///
    /// 平台动作走的是 `Frame::PlatformCall` 分支，它**不是任务**：没有
    /// `TaskRequest`、不该压进 `ProcessTable`、失败不该变成 `ProtoError`。
    /// 所以协议层需要一个「直接调 `call_action`」的入口，而注册表里存的是
    /// `dyn ExecBackend`。
    ///
    /// # 为什么不用 `Any` downcast
    ///
    /// `Any` 要求 `'static` 且把「这个 trait 能不能转成那个类型」变成运行期
    /// 的隐式猜测（转错了只会得到 `None`，看不出是设计问题还是 bug）。
    /// 写成一个显式方法，返回类型由编译器检查，**且默认实现是 `None`** ——
    /// 其他后端不需要为此改一行。
    fn as_adapter(&self) -> Option<&crate::builtin::adapter::AdapterBackend> {
        None
    }
}

/// 后端承诺的能力。
///
/// 与 [`jarvis_proto::Capabilities`] 的区别：这里是**单个后端**的，
/// 协议帧里那份是**全体汇总**的（见 [`registry::BackendRegistry::aggregate_capabilities`]）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BackendCapabilities {
    /// 执行中途能不能被取消。
    pub cancellable: bool,
    /// 能不能反问用户（Ask/Answer 往返）。
    pub interactive: bool,
    /// 该后端能同时跑多少任务。
    pub max_concurrent: usize,
    /// 能不能边跑边吐输出（而不是结束后一次性给）。
    pub supports_streaming: bool,
}

impl Default for BackendCapabilities {
    fn default() -> Self {
        Self {
            cancellable: false,
            interactive: false,
            max_concurrent: 1,
            supports_streaming: false,
        }
    }
}

impl BackendCapabilities {
    /// 本地子进程的典型配置：可取消，不可交互，不流式（输出在结束时一次性给）。
    pub fn local(max_concurrent: usize) -> Self {
        Self {
            cancellable: true,
            interactive: false,
            max_concurrent: max_concurrent.max(1),
            supports_streaming: false,
        }
    }

    /// 两个能力集的合并。
    ///
    /// **`max_concurrent` 取最小值**，理由见
    /// [`registry::BackendRegistry::aggregate_capabilities`]。
    pub fn merge(&self, other: &Self) -> Self {
        Self {
            // 布尔项取「与」：只要有一个后端做不到，整体就不能承诺。
            cancellable: self.cancellable && other.cancellable,
            interactive: self.interactive && other.interactive,
            // 数值项取最小：受最慢/最窄的后端限制。
            max_concurrent: self.max_concurrent.min(other.max_concurrent),
            supports_streaming: self.supports_streaming && other.supports_streaming,
        }
    }
}

/// 注册表对外展示的后端摘要（序列化友好，便于 WebUI / 日志）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BackendInfo {
    pub id: String,
    pub capability: ExecCapability,
    pub capabilities: BackendCapabilities,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn capability_names_are_stable() {
        // 这些字符串进配置与日志，改名等于破坏兼容。
        assert_eq!(ExecCapability::LocalProcess.as_str(), "local_process");
        assert_eq!(ExecCapability::McpTool.as_str(), "mcp_tool");
        assert_eq!(ExecCapability::HttpRequest.as_str(), "http_request");
        assert_eq!(ExecCapability::Container.as_str(), "container");
        assert_eq!(ExecCapability::RemoteNode.as_str(), "remote_node");
        assert_eq!(ExecCapability::McpTool.to_string(), "mcp_tool");
    }

    #[test]
    fn default_capabilities_are_pessimistic() {
        let c = BackendCapabilities::default();
        assert!(!c.cancellable, "默认不能承诺可取消");
        assert!(!c.interactive);
        assert!(!c.supports_streaming);
        assert_eq!(c.max_concurrent, 1);
    }

    #[test]
    fn merge_takes_min_concurrent() {
        let a = BackendCapabilities {
            cancellable: true,
            interactive: true,
            max_concurrent: 8,
            supports_streaming: true,
        };
        let b = BackendCapabilities {
            cancellable: true,
            interactive: false,
            max_concurrent: 2,
            supports_streaming: true,
        };
        let m = a.merge(&b);
        assert_eq!(m.max_concurrent, 2, "并发取最小");
        assert!(m.cancellable, "两边都能取消才可取消");
        assert!(!m.interactive, "有一边不行就不行");
        assert!(m.supports_streaming);
    }

    #[test]
    fn merge_is_commutative() {
        let a = BackendCapabilities::local(4);
        let b = BackendCapabilities::default();
        assert_eq!(a.merge(&b), b.merge(&a));
    }

    #[test]
    fn local_capability_not_zero() {
        // max_concurrent(0) 会让注册表汇总出「一个任务都跑不了」，
        // 而 0 在协议里是「未指定」的常见哨兵值，容易被误读。
        let c = BackendCapabilities::local(0);
        assert_eq!(c.max_concurrent, 1);
    }
}

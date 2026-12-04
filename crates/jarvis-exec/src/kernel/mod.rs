//! 稳定内核：不管执行后端怎么换，这一层不轻易变。
//!
//! 内核只回答三个问题，且都跟「怎么执行」无关：
//!
//! | 子模块 | 回答的问题 |
//! |--------|-----------|
//! | [`error`] | 执行部自身出了什么故障（业务失败不算） |
//! | [`process`] | 现在有哪些任务在跑、怎么取消、pid 是谁 |
//! | [`protocol`] | 线上一帧是什么形状 |
//!
//! 为什么把 `process` 放内核而不是某个后端旁边：
//! 任务表 / 并发上限 / 取消令牌是**所有**后端共享的记账。
//! 如果把它塞进 local 后端，那 MCP 后端就得再造一份，
//! 于是「同时跑多少任务」这件事就有两个真相来源 —— 并发上限会失效。
//!
//! [`protocol`] 目前直接复用 `jarvis_proto`（决策部与执行部共享的帧定义）。
//! 本模块给它的是一层**语义归属**：告诉读代码的人「这些帧形状属于内核契约，
//! 改它要两边一起改」，而不是另抄一份类型。

pub mod error;
pub mod process;

/// 协议帧的形状来源。
///
/// 不重新导出 `jarvis_proto` 的所有项，只在需要时用完整路径 —— 
/// 重新导出会让「这个类型究竟归谁」变模糊。
pub mod protocol {
    /// 线上帧类型。
    pub use jarvis_proto::Frame;
    /// 帧的编解码（一行 JSON）。
    pub use jarvis_proto::{decode, encode};
    /// 协议版本与兼容判定。
    pub use jarvis_proto::{check_version, PROTOCOL_VERSION};
    /// 任务请求（后端路由的输入）。
    pub use jarvis_proto::TaskRequest;
}

pub use error::{ExecError, Result};
pub use process::{CancelOutcome, CancelToken, ProcessTable, RunningTask};

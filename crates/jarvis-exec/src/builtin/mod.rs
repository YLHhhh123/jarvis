//! 内置执行后端。
//!
//! 每个子模块是一个「执行方式」。它们都只依赖 [`crate::plugin`] 的 trait
//! 和 [`crate::kernel`] 的簿记，互不引用 —— 这是「可替换」的实际含义：
//! 删掉 mcp 目录，local 照常工作。
//!
//! # `media` 为什么不在前三条的同一个抽象下
//!
//! `local` / `mcp` / `adapter` 都是 `ExecBackend`：接一个 `TaskRequest`、
//! 跑、逐阶段汇报。`media` 是**一问一答的下载**（`Frame::MediaDownload`
//! 驱动），没有 objective / constraints / deadline，也不该占并发槽
//! （占进去会让 `Ready` 帧自报「只能并发 1」）。
//! 所以它是这条目录下的第四类能力，但不实现 `ExecBackend`。

pub mod adapter;
pub mod local;
pub mod mcp;
pub mod media;

pub use adapter::{AdapterBackend, AdapterClient, AdapterEndpoint, AdapterRouteTable};
pub use local::LocalBackend;
pub use mcp::{McpBackend, McpClient, McpTool};
pub use media::{MediaBackend, MediaError, MediaFetcher, MAX_MEDIA_BYTES};

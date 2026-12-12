//! 内置执行后端。
//!
//! 每个子模块是一个「执行方式」。它们都只依赖 [`crate::plugin`] 的 trait
//! 和 [`crate::kernel`] 的簿记，互不引用 —— 这是「可替换」的实际含义：
//! 删掉 mcp 目录，local 照常工作。

pub mod adapter;
pub mod local;
pub mod mcp;

pub use adapter::{AdapterBackend, AdapterClient, AdapterEndpoint, AdapterRouteTable};
pub use local::LocalBackend;
pub use mcp::{McpBackend, McpClient, McpTool};

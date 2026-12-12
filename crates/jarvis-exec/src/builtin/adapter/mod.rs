//! 适配器动作后端（执行部的第三条分支）。
//!
//! ```text
//! builtin/
//!   local.rs      本地子进程   "跑一条命令"
//!   mcp/          MCP 服务     "调一个服务端工具"
//!   adapter/      平台适配器   "把一个动作发给平台"   ← 本目录
//! ```
//!
//! # 为什么它必须是 `ExecBackend` 而不是第四个协议层
//!
//! 三条分支的共同点是：**接单 → 干活 → 汇报阶段 → 给结果**。差异只在
//! 「怎么干」。用 `ExecBackend` 让它们共用同一套路由、取消、阶段汇报与
//! 并发记账 —— 新分支只需要写「怎么干」那一段。
//!
//! # 本目录的三个文件
//!
//! | 文件 | 职责 |
//! |---|---|
//! | [`registry`] | 谁在线、支持什么动作、怎么按 `session_id` 选路 |
//! | [`client`] | `POST /v1/adapter/{id}/action` 的传输（手写最小 HTTP/1.1） |
//! | [`backend`] | 把前两者接成 `ExecBackend` + 帧入口 `call_action` |
//!
//! # 设计文档
//!
//! `docs/PLATFORM-ACTIONS-DESIGN.md`。核心决策是「执行部直连适配器，
//! 不让内核代理转发」—— 内核的职责是决策，转发是执行部的活。

pub mod backend;
pub mod client;
pub mod registry;

pub use backend::{AdapterBackend, ParsedAction, ADAPTER_PREFIX};
pub use client::{
    parse_http_url, parse_response, ActionOutcome, ActionSender, AdapterClient, ClientError,
    HttpTarget, RawResponse, TcpSender, DEFAULT_ACTION_TIMEOUT, MAX_RESPONSE_BYTES,
};
pub use registry::{
    platform_of_session, AdapterEndpoint, AdapterRouteTable, RouteError, LIVENESS_TTL_MS,
};

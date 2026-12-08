//! 知识库：用户上传的文档 → 分块 → 向量 → 检索。
//!
//! # 与对话记忆的分界
//!
//! 见 [`crate::store::kb`] 的模块文档。一句话：**文档不会过期**，
//! 所以这里不碰时效衰减，检索是纯余弦相似度。
//!
//! # 三个子模块
//!
//! | 模块 | 职责 | 不做什么 |
//! |------|------|----------|
//! | [`chunk`] | 文本 → 块 | 不管向量、不管存储 |
//! | [`extract`] | 上传字节 → 纯文本 | 不管分块 |
//! | [`service`] | 把上面两件与存储、嵌入缝起来 | 不管 HTTP |
//!
//! 分块与提取都是**纯函数**，可以各自独立测。这是刻意的：
//! 它们的正确性不该依赖一个数据库或一个嵌入服务。
//!
//! # 入库流程
//!
//! ```text
//! 字节 ──extract──▶ 纯文本 ──sha256──▶ 判重
//!                        │
//!                        └──chunk──▶ 块文本 ──embed──▶ 向量 ──put_chunks──▶ 库
//! ```
//!
//! 顺序上有一处必须注意：**先嵌入、后落库**。反过来先落库再嵌入，
//! 一旦嵌入失败，库里就留下一批 `embedding = None` 的块 —— 它们能被
//! `chunks_of` 取到但检索永远命中不了，而用户在列表里看到的是「已上传」。
//! 现在的做法是「嵌入失败的块也写进去，但把失败原因报出来」，
//! 让 [`KbService::ingest`] 的返回值诚实反映「嵌入了多少块」。

pub mod chunk;
pub mod extract;
pub mod service;

pub use chunk::{chunk_text, chunk_with_prefix, DEFAULT_CHUNK_OVERLAP, DEFAULT_CHUNK_TARGET};
pub use extract::{extract, guess_format, strip_html, Extracted};
pub use service::{IngestOutcome, IngestRequest, KbService, SearchRequest};

//! jarvis 协议层：决策部与执行部之间的帧定义。
//!
//! 设计要点：
//!
//! 1. **一处定义，两侧共享**。决策部和执行部都依赖本 crate，
//!    帧结构改一次两边同步，不会出现「一边改了字段另一边不认识」。
//!
//! 2. **JSON Lines over stdio**。每帧一行 JSON。理由：
//!    - 天然分帧，坏一行只影响那一行（不像 Content-Length 会读歪整个流）
//!    - 人类可读，用 `cat` / `tail` 就能调试
//!    - 不需要额外的分帧库
//!
//! 3. **消息方向显式**。用 `Frame` 枚举 + `direction()` 方法标明这条帧
//!    该往哪走，避免两侧互相发送不该发的类型。
//!
//! 4. **阶段汇报是一等公民**。`Stage` 帧不是可选的调试信息，
//!    它是「用户看得到进度」的唯一来源。执行部必须发，决策部必须转发。

use serde::{Deserialize, Serialize};
use std::fmt;

pub mod stage;
pub mod transport;

pub use stage::{StageStatus, TaskStage};

// 传输插件层：把「怎么连执行部」从硬编码变成可插拔。
// 顶层重导出高频类型，调用方不必写 `jarvis_proto::transport::` 全路径。
pub use transport::{
    FrameTransport, TransportEndpoint, TransportError, TransportPlugin, TransportRegistry,
};

/// 协议版本。两侧握手时比对，不匹配直接拒绝 —— 比跑到一半才发现字段缺失好。
pub const PROTOCOL_VERSION: u32 = 1;

/// 一条消息。方向标注见 [`Frame::direction`]。
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum Frame {
    /// 握手：决策部 → 执行部
    Hello(Hello),
    /// 握手应答：执行部 → 决策部
    Ready(Ready),

    /// 下发任务：决策部 → 执行部
    Task(TaskRequest),
    /// 收到确认：执行部 → 决策部
    Ack(Ack),

    /// 阶段汇报：执行部 → 决策部（**核心**）
    Stage(StageReport),
    /// 流式输出：执行部 → 决策部
    Output(OutputChunk),
    /// 平级日志：双向
    Log(LogLine),

    /// 请求用户决策：执行部 → 决策部 → 用户
    Ask(AskRequest),
    /// 用户回答：决策部 → 执行部
    Answer(AnswerReply),

    /// 取消：决策部 → 执行部
    Cancel(CancelRequest),
    /// 取消确认：执行部 → 决策部
    Cancelled(Cancelled),

    /// 完成：执行部 → 决策部
    Done(DoneReport),

    /// 协议错误：双向
    Error(ProtoError),
}

/// 消息方向。用于在收发侧做断言 —— 发错方向属于编程错误，应尽早暴露。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Direction {
    /// 决策部 → 执行部
    ToExec,
    /// 执行部 → 决策部
    ToBrain,
    /// 双向
    Both,
}

impl Frame {
    pub fn direction(&self) -> Direction {
        match self {
            Frame::Hello(_)
            | Frame::Task(_)
            | Frame::Answer(_)
            | Frame::Cancel(_) => Direction::ToExec,

            Frame::Ready(_)
            | Frame::Ack(_)
            | Frame::Stage(_)
            | Frame::Output(_)
            | Frame::Ask(_)
            | Frame::Cancelled(_)
            | Frame::Done(_) => Direction::ToBrain,

            Frame::Log(_) | Frame::Error(_) => Direction::Both,
        }
    }

    /// 关联的任务 id（握手帧没有）。
    pub fn task_id(&self) -> Option<&str> {
        match self {
            Frame::Task(t) => Some(&t.task_id),
            Frame::Ack(a) => Some(&a.task_id),
            Frame::Stage(s) => Some(&s.task_id),
            Frame::Output(o) => Some(&o.task_id),
            Frame::Ask(a) => Some(&a.task_id),
            Frame::Answer(a) => Some(&a.task_id),
            Frame::Cancel(c) => Some(&c.task_id),
            Frame::Cancelled(c) => Some(&c.task_id),
            Frame::Done(d) => Some(&d.task_id),
            _ => None,
        }
    }
}

// ---------------------------------------------------------------------------
// 握手
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Hello {
    pub protocol_version: u32,
    pub brain_version: String,
    /// 决策部希望执行部使用的报告粒度
    #[serde(default)]
    pub report_level: ReportLevel,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Ready {
    pub protocol_version: u32,
    pub exec_version: String,
    /// 执行部自报能力，决策部据此决定能下发什么任务
    #[serde(default)]
    pub capabilities: Capabilities,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct Capabilities {
    /// 支持的 shell
    #[serde(default)]
    pub shells: Vec<String>,
    /// 是否支持中途取消
    #[serde(default)]
    pub cancellable: bool,
    /// 是否支持反问用户
    #[serde(default)]
    pub interactive: bool,
    /// 最大并发任务数
    #[serde(default)]
    pub max_concurrent: u32,
}

// ---------------------------------------------------------------------------
// 任务
// ---------------------------------------------------------------------------

/// 报告粒度。与记忆库的 verbosity 保持同一套语义。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReportLevel {
    /// 只给最终结果
    #[default]
    Summary,
    /// 每个阶段一行（默认给用户看的）
    Stages,
    /// 阶段 + 全部指标 + 输出片段（排查用）
    Trace,
}

/// 决策部下发的任务。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TaskRequest {
    pub task_id: String,
    /// **用户原话**。执行部只读不改，这是「逐字转交」的保障。
    pub objective: String,
    /// 决策部的批注：要做什么、判断依据、注意事项
    #[serde(default)]
    pub annotation: String,
    /// 硬约束
    #[serde(default)]
    pub constraints: Vec<String>,
    /// 背景
    #[serde(default)]
    pub context: String,
    /// 截止秒数
    #[serde(default = "default_deadline")]
    pub deadline_seconds: u64,
    /// 报告粒度
    #[serde(default)]
    pub report_level: ReportLevel,
}

fn default_deadline() -> u64 {
    1800
}

impl TaskRequest {
    pub fn new(objective: impl Into<String>, annotation: impl Into<String>) -> Self {
        Self {
            task_id: uuid::Uuid::new_v4().to_string(),
            objective: objective.into(),
            annotation: annotation.into(),
            constraints: Vec::new(),
            context: String::new(),
            deadline_seconds: default_deadline(),
            report_level: ReportLevel::default(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Ack {
    pub task_id: String,
    pub accepted: bool,
    /// 执行部预估耗时，供决策部判断要不要提醒用户
    #[serde(default)]
    pub estimated_seconds: u64,
    #[serde(default)]
    pub reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StageReport {
    pub task_id: String,
    pub stage: TaskStage,
    pub label: String,
    pub status: StageStatus,
    #[serde(default)]
    pub detail: String,
    #[serde(default)]
    pub elapsed_ms: u64,
    #[serde(default)]
    pub metrics: serde_json::Value,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OutputChunk {
    pub task_id: String,
    /// "stdout" | "stderr"
    pub stream: String,
    pub text: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LogLine {
    #[serde(default)]
    pub task_id: String,
    pub level: String,
    pub text: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AskRequest {
    pub task_id: String,
    pub question: String,
    #[serde(default)]
    pub options: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AnswerReply {
    pub task_id: String,
    pub answer: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CancelRequest {
    pub task_id: String,
    #[serde(default)]
    pub reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Cancelled {
    pub task_id: String,
    /// 取消时已经完成的阶段 —— 这些工作不该丢
    #[serde(default)]
    pub completed_stages: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DoneReport {
    pub task_id: String,
    pub ok: bool,
    #[serde(default)]
    pub summary: String,
    #[serde(default)]
    pub artifacts: Vec<String>,
    #[serde(default)]
    pub error: String,
    #[serde(default)]
    pub elapsed_ms: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProtoError {
    #[serde(default)]
    pub task_id: String,
    pub code: i32,
    pub message: String,
}

// ---------------------------------------------------------------------------
// 编解码
// ---------------------------------------------------------------------------

#[derive(Debug, thiserror::Error)]
pub enum ProtoErrorKind {
    #[error("JSON 解析失败: {0}")]
    Json(#[from] serde_json::Error),
    #[error("空帧")]
    Empty,
    #[error("协议版本不匹配: 期望 {expected}, 实际 {actual}")]
    VersionMismatch { expected: u32, actual: u32 },
    #[error("方向错误: 该帧应发往 {expected:?}")]
    WrongDirection { expected: Direction },
}

impl fmt::Display for Direction {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Direction::ToExec => write!(f, "执行部"),
            Direction::ToBrain => write!(f, "决策部"),
            Direction::Both => write!(f, "双向"),
        }
    }
}

/// 把帧编码成一行 JSON（含换行符）。
pub fn encode(frame: &Frame) -> Result<String, ProtoErrorKind> {
    let mut s = serde_json::to_string(frame)?;
    s.push('\n');
    Ok(s)
}

/// 从一行 JSON 解码。
pub fn decode(line: &str) -> Result<Frame, ProtoErrorKind> {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return Err(ProtoErrorKind::Empty);
    }
    Ok(serde_json::from_str(trimmed)?)
}

/// 校验握手版本。
pub fn check_version(remote: u32) -> Result<(), ProtoErrorKind> {
    if remote != PROTOCOL_VERSION {
        return Err(ProtoErrorKind::VersionMismatch {
            expected: PROTOCOL_VERSION,
            actual: remote,
        });
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn roundtrip_task() {
        let mut t = TaskRequest::new("合并 CSV", "按行合并到 merged.csv");
        t.constraints.push("不要动原文件".into());
        let frame = Frame::Task(t);

        let line = encode(&frame).unwrap();
        assert!(line.ends_with('\n'));

        let back = decode(&line).unwrap();
        match back {
            Frame::Task(req) => {
                assert_eq!(req.objective, "合并 CSV");
                assert_eq!(req.constraints.len(), 1);
                assert_eq!(req.deadline_seconds, 1800);
            }
            other => panic!("解出来是 {:?}", other),
        }
    }

    #[test]
    fn roundtrip_stage() {
        let s = Frame::Stage(StageReport {
            task_id: "t1".into(),
            stage: TaskStage::Run,
            label: "执行".into(),
            status: StageStatus::Ok,
            detail: "第 1/3 步完成".into(),
            elapsed_ms: 4300,
            metrics: serde_json::json!({"step": 1}),
        });
        let line = encode(&s).unwrap();
        let back = decode(&line).unwrap();
        assert_eq!(back.task_id(), Some("t1"));
        assert_eq!(back.direction(), Direction::ToBrain);
    }

    #[test]
    fn reject_empty() {
        assert!(matches!(decode("   "), Err(ProtoErrorKind::Empty)));
    }

    #[test]
    fn reject_bad_json() {
        assert!(matches!(decode("{not json"), Err(ProtoErrorKind::Json(_))));
    }

    #[test]
    fn version_mismatch() {
        assert!(check_version(PROTOCOL_VERSION).is_ok());
        assert!(check_version(999).is_err());
    }

    #[test]
    fn direction_is_correct() {
        let task = Frame::Task(TaskRequest::new("a", "b"));
        assert_eq!(task.direction(), Direction::ToExec);

        let done = Frame::Done(DoneReport {
            task_id: "t".into(),
            ok: true,
            summary: "ok".into(),
            artifacts: vec![],
            error: String::new(),
            elapsed_ms: 1,
        });
        assert_eq!(done.direction(), Direction::ToBrain);

        let log = Frame::Log(LogLine {
            task_id: String::new(),
            level: "info".into(),
            text: "x".into(),
        });
        assert_eq!(log.direction(), Direction::Both);
    }

    #[test]
    fn tag_is_snake_case() {
        let f = Frame::Task(TaskRequest::new("a", "b"));
        let line = encode(&f).unwrap();
        assert!(line.contains("\"type\":\"task\""), "实际: {}", line);
    }
}

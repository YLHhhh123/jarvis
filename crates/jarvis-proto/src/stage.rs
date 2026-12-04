//! 阶段定义。执行部必须按这套枚举发阶段，决策部按它渲染进度。
//!
//! 为什么阶段是枚举而不是自由字符串：
//! 自由字符串会让「RunStage」「run」「Running」三种写法并存，
//! 前端统计和条件判断都会失效。枚举 + `as_str()` 保证唯一口径。

use serde::{Deserialize, Serialize};

/// 任务阶段。顺序即执行顺序。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskStage {
    /// 收到任务，校验参数
    Accept,
    /// 规划：拆解步骤
    Plan,
    /// 排队等资源
    Queue,
    /// 执行
    Run,
    /// 校验产物
    Verify,
    /// 收尾
    Done,
}

impl TaskStage {
    pub fn as_str(&self) -> &'static str {
        match self {
            TaskStage::Accept => "AcceptStage",
            TaskStage::Plan => "PlanStage",
            TaskStage::Queue => "QueueStage",
            TaskStage::Run => "RunStage",
            TaskStage::Verify => "VerifyStage",
            TaskStage::Done => "DoneStage",
        }
    }

    /// 中文标签，给用户看。
    pub fn label(&self) -> &'static str {
        match self {
            TaskStage::Accept => "接收",
            TaskStage::Plan => "规划",
            TaskStage::Queue => "排队",
            TaskStage::Run => "执行",
            TaskStage::Verify => "校验",
            TaskStage::Done => "完成",
        }
    }

    /// 执行顺序序号，用于判断「有没有倒退」。
    pub fn order(&self) -> u8 {
        match self {
            TaskStage::Accept => 0,
            TaskStage::Plan => 1,
            TaskStage::Queue => 2,
            TaskStage::Run => 3,
            TaskStage::Verify => 4,
            TaskStage::Done => 5,
        }
    }

    /// 全部阶段（按顺序），用于渲染完整进度条。
    pub fn all() -> &'static [TaskStage] {
        &[
            TaskStage::Accept,
            TaskStage::Plan,
            TaskStage::Queue,
            TaskStage::Run,
            TaskStage::Verify,
            TaskStage::Done,
        ]
    }
}

/// 阶段状态。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum StageStatus {
    /// 进行中
    Running,
    /// 正常结束
    Ok,
    /// 失败
    Failed,
    /// 中止（超时/取消）
    Stopped,
    /// 跳过（前置失败或条件不满足）
    Skipped,
}

impl StageStatus {
    /// 终端状态：到了这个状态就不会再变。
    pub fn is_terminal(&self) -> bool {
        matches!(
            self,
            StageStatus::Ok
                | StageStatus::Failed
                | StageStatus::Stopped
                | StageStatus::Skipped
        )
    }

    /// 渲染用的符号。全局统一，前端直接照搬。
    pub fn symbol(&self) -> &'static str {
        match self {
            StageStatus::Running => "→",
            StageStatus::Ok => "✓",
            StageStatus::Failed => "■",
            StageStatus::Stopped => "■",
            StageStatus::Skipped => "–",
        }
    }

    pub fn label(&self) -> &'static str {
        match self {
            StageStatus::Running => "进行中",
            StageStatus::Ok => "完成",
            StageStatus::Failed => "失败",
            StageStatus::Stopped => "中止",
            StageStatus::Skipped => "跳过",
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stage_order_is_monotonic() {
        let all = TaskStage::all();
        for w in all.windows(2) {
            assert!(w[0].order() < w[1].order(), "{:?} 序不对", w);
        }
    }

    #[test]
    fn stage_names_are_stable() {
        assert_eq!(TaskStage::Accept.as_str(), "AcceptStage");
        assert_eq!(TaskStage::Run.as_str(), "RunStage");
        assert_eq!(TaskStage::Done.as_str(), "DoneStage");
    }

    #[test]
    fn terminal_status() {
        assert!(!StageStatus::Running.is_terminal());
        assert!(StageStatus::Ok.is_terminal());
        assert!(StageStatus::Failed.is_terminal());
        assert!(StageStatus::Skipped.is_terminal());
    }
}

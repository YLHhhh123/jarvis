//! 执行部错误类型。
//!
//! 设计取舍：**业务失败不叫错误**。
//!
//! 命令退出码非 0、超时、被取消 —— 这些都是「任务失败」，
//! 不该让调用方拿不到阶段列表。所以它们走 `ExecResult { ok: false }`。
//!
//! 本模块的 `ExecError` 只表示「执行部自身出故障」：
//! 沙箱配置非法、命令行无法解析、通道关闭、协议帧损坏等。
//! 分清楚这两类，上层才知道「要不要重试」「要不要给用户看命令输出」。

use std::result::Result as StdResult;

/// 执行部统一 Result。
pub type Result<T> = StdResult<T, ExecError>;

#[derive(Debug, thiserror::Error)]
pub enum ExecError {
    /// 沙箱工作目录不存在 / 不是目录。启动前就要拦，不能让子进程猜。
    #[error("沙箱工作目录无效：{path}（{reason}）")]
    InvalidCwd { path: String, reason: String },

    /// 命令被沙箱策略拒绝（白名单、路径穿越、空命令）。
    #[error("命令被沙箱拒绝：{0}")]
    CommandRejected(String),

    /// 命令行字符串无法切成 argv（引号没闭合等）。
    #[error("命令行解析失败：{0}")]
    BadCommandLine(String),

    /// 子进程起不来（可执行文件不存在、权限不足）。
    #[error("启动子进程失败：{0}")]
    Spawn(String),

    /// 文件 / 管道层面的错误。
    #[error("I/O 错误：{0}")]
    Io(#[from] std::io::Error),

    /// 同一个 task_id 重复登记。
    #[error("任务 {0} 已在执行中，拒绝重复登记")]
    DuplicateTask(String),

    /// 异步任务 join 失败（panic 或 runtime 关闭）。
    #[error("后台任务异常结束：{0}")]
    Join(String),

    /// 协议层错误（帧解析、版本不匹配）。
    #[error("协议错误：{0}")]
    Protocol(String),

    /// 输出通道已关闭 —— 决策部不再接收，继续跑没有意义。
    #[error("输出通道已关闭：{0}")]
    ChannelClosed(String),
}

impl ExecError {
    /// 用于协议 `ProtoError.code` 的粗分类，方便决策部做程序化处理。
    pub fn code(&self) -> i32 {
        match self {
            ExecError::InvalidCwd { .. } => 1001,
            ExecError::CommandRejected(_) => 1002,
            ExecError::BadCommandLine(_) => 1003,
            ExecError::Spawn(_) => 1004,
            ExecError::Io(_) => 1005,
            ExecError::DuplicateTask(_) => 1006,
            ExecError::Join(_) => 1007,
            ExecError::Protocol(_) => 1008,
            ExecError::ChannelClosed(_) => 1009,
        }
    }
}

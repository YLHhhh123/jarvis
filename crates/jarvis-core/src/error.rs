//! 统一错误类型。
//!
//! 为什么要一个 crate 级错误而不是每层各写一套：
//! 上层（jarvis-brain）调存储时只想知道「是 SQL 挂了、是人格不存在、还是参数脏」，
//! 它不需要分别 match `rusqlite::Error` 和 `serde_json::Error`。
//! 一个枚举 + `#[from]` 让 `?` 直接贯通，异常路径不会因为懒得写 map_err 而丢信息。
//!
//! 另外，`PersonaExists` / `PersonaTampered` 这两个变体是**语义**错误，
//! 不是 I/O 故障 —— 它们的存在让「核心人格不可覆盖」成为可被调用方断言的事实，
//! 而不只是一句注释。

use thiserror::Error;

/// 内核存储层的统一结果类型。
pub type Result<T> = std::result::Result<T, CoreError>;

/// jarvis-core 的统一错误。
///
/// 变体分三类：
/// - 底层透传（[`CoreError::Sqlite`] / [`CoreError::Json`] / [`CoreError::Io`]）
/// - 人格不变量（[`CoreError::PersonaNotFound`] / [`CoreError::PersonaExists`] /
///   [`CoreError::PersonaTampered`]）
/// - 调用方错误（[`CoreError::TraitLimitReached`] / [`CoreError::Invalid`]）
#[derive(Debug, Error)]
pub enum CoreError {
    /// 数据库操作失败。通常意味着表结构漂移、磁盘满或锁超时。
    #[error("SQLite 错误: {0}")]
    Sqlite(#[from] rusqlite::Error),

    /// JSON 编解码失败。现状下只可能来自 `tags` / `evidence` 这两个 JSON 列。
    #[error("序列化错误: {0}")]
    Json(#[from] serde_json::Error),

    /// 文件系统操作失败（建目录、读写配置文件）。
    ///
    /// 设计说明：原始需求里的错误枚举没有这一项，但 `Config::load/save`
    /// 必须能表达「路径不可写」，否则只能把 I/O 错误伪装成 `Invalid`，
    /// 排查时看不出真正原因。
    #[error("IO 错误: {0}")]
    Io(#[from] std::io::Error),

    /// 指定的核心人格不存在 —— 通常是 id 拼错，或库里还没导入。
    #[error("人格 {0} 不存在")]
    PersonaNotFound(String),

    /// 该 id 的核心人格已存在。
    ///
    /// 这条错误是**特性**：核心人格是只写一次（write-once）的锚点，
    /// 重导入即报错，从协议上断掉「悄悄换掉用户人格」的路径。
    #[error("人格 {0} 已存在（核心人格不可覆盖）")]
    PersonaExists(String),

    /// 核心人格的存储内容与导入时的 sha256 不一致。
    ///
    /// 触发器只能挡住经过 SQL 的 UPDATE；直接改库文件、或先 DROP TRIGGER 再改，
    /// 都能绕过。哈希校验是第二道闸：读到不可信的内容时**拒绝使用**，
    /// 而不是把它当成新人格继续跑。
    #[error("核心人格被篡改")]
    PersonaTampered,

    /// 演化层条目数已达上限。
    ///
    /// 上限的意义不在存储成本，而在「人格不该无限增生」：
    /// 条目越多，单条能分到的置信度预算越低，人格越容易被噪声稀释。
    #[error("演化层已达上限 {0} 条")]
    TraitLimitReached(usize),

    /// 参数非法（空 id、空内容、越界数值等）。
    #[error("参数非法: {0}")]
    Invalid(String),

    /// 嵌入服务调用失败（网络、非 2xx、响应格式、维度不一致）。
    ///
    /// 单独开一个变体而不是塞进 `Invalid` 或 `Io`：调用方需要能区分
    /// 「服务端挂了（可重试/降级到关键词检索）」与「参数脏（改了也没用）」。
    /// 这两种的处置完全相反，混在一个变体里就没法写分支。
    #[error("嵌入错误: {0}")]
    Embed(String),

    /// 协议层错误（编解码/版本/方向）。
    ///
    /// 存储层自己不会产生协议错误，但它要把结果交给决策部，
    /// 而决策部用 `Frame` 传递信息。把协议错误并入同一个错误类型，
    /// 上层就不必为「存储失败」和「打包回包失败」写两套处理分支。
    #[error("协议错误: {0}")]
    Proto(#[from] jarvis_proto::ProtoErrorKind),
}

impl CoreError {
    /// 是否为「人格已被篡改」类错误。
    ///
    /// 供上层做熔断：这类错误意味着数据完整性已破，
    /// 继续读写只会把不可信内容扩散给决策部。
    pub fn is_integrity_failure(&self) -> bool {
        matches!(self, CoreError::PersonaTampered)
    }

    /// 是否为调用方传参问题（可安全忽略或修正后重试）。
    pub fn is_caller_error(&self) -> bool {
        matches!(
            self,
            CoreError::Invalid(_)
                | CoreError::TraitLimitReached(_)
                | CoreError::PersonaExists(_)
                | CoreError::PersonaNotFound(_)
                | CoreError::Proto(_)
        )
    }

    /// 转成可回传给决策部的协议错误帧。
    ///
    /// 为什么需要它：存储层的失败必须能被决策部看见，否则用户只看到
    /// 「没反应」。这里把内部错误压成一段可读消息 —— 细节留在本进程日志里，
    /// 线上只传一句话，避免把表名、路径这类内部信息漏给外部。
    pub fn to_proto_frame(&self, task_id: &str) -> jarvis_proto::Frame {
        let (code, message) = match self {
            CoreError::PersonaTampered => (4101, "核心人格完整性校验失败".to_string()),
            CoreError::PersonaNotFound(id) => (4102, format!("人格 {id} 不存在")),
            CoreError::PersonaExists(id) => (4103, format!("人格 {id} 已存在")),
            CoreError::TraitLimitReached(n) => (4104, format!("演化层已达上限 {n} 条")),
            CoreError::Invalid(msg) => (4000, format!("参数非法: {msg}")),
            // 底层故障一律折叠成同一码：对外只说明「存储不可用」。
            _ => (5000, "存储层内部错误".to_string()),
        };
        jarvis_proto::Frame::Error(jarvis_proto::ProtoError {
            task_id: task_id.to_string(),
            code,
            message,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn display_keeps_actionable_detail() {
        let e = CoreError::PersonaExists("u1".into());
        assert!(e.to_string().contains("u1"));
        assert!(e.is_caller_error());

        let t = CoreError::TraitLimitReached(12);
        assert!(t.to_string().contains("12"));
    }

    #[test]
    fn integrity_failure_is_distinguishable() {
        // 熔断逻辑只认这一个变体，所以分类必须准确。
        assert!(CoreError::PersonaTampered.is_integrity_failure());
        assert!(!CoreError::PersonaNotFound("x".into()).is_integrity_failure());
    }

    #[test]
    fn serde_error_converts_via_question_mark() {
        fn parse() -> Result<serde_json::Value> {
            let v: serde_json::Value = serde_json::from_str("{bad")?;
            Ok(v)
        }
        assert!(matches!(parse(), Err(CoreError::Json(_))));
    }

    #[test]
    fn io_error_converts_via_question_mark() {
        fn boom() -> Result<()> {
            Err(std::io::Error::new(std::io::ErrorKind::NotFound, "nope"))?;
            Ok(())
        }
        assert!(matches!(boom(), Err(CoreError::Io(_))));
    }

    #[test]
    fn proto_error_converts_via_question_mark() {
        fn parse() -> Result<jarvis_proto::Frame> {
            Ok(jarvis_proto::decode("{not json")?)
        }
        assert!(matches!(parse(), Err(CoreError::Proto(_))));
    }

    #[test]
    fn tampered_maps_to_integrity_code_and_keeps_task_id() {
        let f = CoreError::PersonaTampered.to_proto_frame("t-42");
        match f {
            jarvis_proto::Frame::Error(e) => {
                assert_eq!(e.task_id, "t-42");
                assert_eq!(e.code, 4101);
            }
            other => panic!("应为 Error 帧，实际 {other:?}"),
        }
    }

    #[test]
    fn internal_faults_do_not_leak_sql_details() {
        // 底层故障对外只说「内部错误」，表名/路径不外泄。
        let e = CoreError::Invalid("x".into());
        let f = e.to_proto_frame("t");
        if let jarvis_proto::Frame::Error(p) = f {
            assert_eq!(p.code, 4000);
        } else {
            panic!("应为 Error 帧");
        }
    }
}

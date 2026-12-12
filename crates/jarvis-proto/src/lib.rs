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

pub mod audio_b64;
pub mod plugin;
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

    /// 一轮对话请求：调用方（适配器 / CLI）→ 决策部
    ///
    /// # 为什么与 `Task` 分开
    ///
    /// `Task` 的语义是「执行部去跑一个任务」：它有 `annotation`（决策部写的
    /// 批注）、`constraints`（硬约束）、`deadline_seconds`，收帧的一方是
    /// **执行部**。而「用户说了一句话」不是任务 —— 大脑可能直接回答、
    /// 可能调工具、也可能转发成任务，这三种情况在收帧前根本不知道。
    ///
    /// 复用 `Task` 会带来两个具体后果：
    /// 1. 执行部读到 `Task` 就会去沙箱里跑命令，而用户只是打了句「你好」；
    /// 2. `annotation` 是「决策部给执行部的批注」，对话帧里没有这个角色 ——
    ///    只能塞空串或伪造内容，两种都是在污染字段语义。
    ///
    /// 所以新增这一对帧，让「对话」和「派活」在类型上就分开。
    Chat(ChatRequest),
    /// 一轮对话的回复：决策部 → 调用方
    ChatDone(ChatReply),

    // ------------------------------------------------------------------
    // 平台能力位（执行部侧）
    // ------------------------------------------------------------------
    //
    // # 为什么这两帧要进执行部协议
    //
    // 「把一条消息真正发出去」是执行动作，不是决策。执行部已经有
    // `local`（跑命令）与 `mcp`（调服务）两个分支，适配器动作是同一类东西：
    // 「把一个动作发给某个外部进程，拿回结果」。
    //
    // 所以它的帧形状照抄 `Task` 那一对：请求带 `request_id`，应答带同一个
    // `request_id` + `ok`。**不复用 `Task`**：任务有 objective / annotation /
    // constraints / deadline，平台动作一个都不需要；硬塞进 `Task` 会让执行部
    // 读到一条「annotation 是 `message.send_text {...}` 的命令」而去沙箱里
    // 跑命令。
    PlatformCall(PlatformCallRequest),

    /// 平台动作的结果：执行部 → 决策部（→ 宿主）。
    PlatformResult(PlatformResultFrame),

    /// 媒体下载：决策部 → 执行部。
    ///
    /// # 为什么需要单独一帧，而不是复用 `PlatformCall`
    ///
    /// `PlatformCall` 那条链的语义是**「发给适配器」**：执行部拿它的
    /// `action` + `session_id` 去适配器路由表里选路，选中之后 POST 到
    /// `/v1/adapter/{id}/action`。而「把一个 URL 落到本地文件」与适配器
    /// 毫无关系 —— 执行部自己做（它有网络与文件系统）。
    ///
    /// 硬把 `media.download` 塞进 `PlatformCall` 会让执行部必须按 action
    /// 名分支（「这个名字走下载，别的走适配器」），那是一条只有一处使用、
    /// 却要在热路径上永久存在的隐式规则。所以请求侧单独一帧。
    ///
    /// # 应答为什么复用 `PlatformResult`
    ///
    /// 执行部对它的处理与平台动作**完全同构**：一问一答、按 `request_id`
    /// 配对、业务失败不报协议错误（`ok=false` + 人话原因）。
    /// 造一个字段完全相同的 `MediaResultFrame` 只会让 `StdioExecutor` 多维护
    /// 一张在途表 —— 多一张表就多一处会漏清理的状态。
    MediaDownload(MediaDownloadRequest),

    /// 一个适配器上线 / 心跳：决策部 → 执行部。
    ///
    /// # 为什么要从决策部推给执行部
    ///
    /// 适配器是通过 HTTP 向**决策部**报到的（`POST /v1/adapter/register`，
    /// 见 `adapter_registry.rs`）。但动作是由**执行部**发出去的 —— 它需要
    /// 知道「谁在线、支持什么动作、地址是什么」。
    ///
    /// 让适配器直接向执行部报到需要两条注册链路（两个进程两种地址），
    /// 而它们在部署上往往只有一个对外端口。所以选「决策部收，推给执行部」：
    /// 一条 HTTP 入口，一份权威数据，执行部只是它的下游副本。
    ///
    /// # 为什么不用 `Task`
    ///
    /// 它不是任务：没有 objective / constraints / deadline，也不需要阶段汇报。
    /// 塞进 `Task` 会让执行部去沙箱里跑一条命令。
    AdapterUpsert(AdapterUpsert),

    /// 一个适配器下线：决策部 → 执行部。
    AdapterRemove(AdapterRemove),

    /// 适配器上线确认：执行部 → 决策部。
    ///
    /// 只回「收到」与「现在表里有几个」，不回完整表 —— 决策部不需要执行部
    /// 的副本，它自己那份才是权威。
    AdapterUpsertOk(AdapterUpsertOk),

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
    /// 调用方（适配器 / CLI）→ 决策部
    ///
    /// 与 [`Direction::ToExec`] 的区别：这条帧**不进执行部**。
    /// `Chat` 就是这一档 —— 它描述的是「用户说了句话」，不是「去跑个任务」。
    ToCallerBrain,
    /// 决策部 → 调用方（适配器 / CLI）
    BrainToCaller,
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

            // 对话帧：调用方 ↔ 决策部。**不经过执行部**。
            Frame::Chat(_) => Direction::ToCallerBrain,
            Frame::ChatDone(_) => Direction::BrainToCaller,

            // 平台动作：调用方（宿主，经决策部）↔ 执行部。
            //
            // 它**进执行部**（与 `Chat` 相反）：真正把动作发给适配器的是
            // 执行部的 adapter 后端，决策部只负责把宿主的请求转过来、
            // 把结果转回去。
            Frame::PlatformCall(_) => Direction::ToExec,
            Frame::PlatformResult(_) => Direction::ToBrain,

            // 适配器表的下游副本：决策部推，执行部收。
            Frame::AdapterUpsert(_) | Frame::AdapterRemove(_) => Direction::ToExec,
            Frame::AdapterUpsertOk(_) => Direction::ToBrain,

            // 媒体下载：决策部 → 执行部（执行部自己做，不经适配器）。
            // 应答复用 `PlatformResult`，所以这一侧只有请求帧。
            Frame::MediaDownload(_) => Direction::ToExec,

            Frame::Log(_) | Frame::Error(_) => Direction::Both,
        }
    }

    /// 关联的任务 id（握手帧与对话帧没有）。
    ///
    /// 对话帧用的是 `request_id`：它不是任务 id。硬把它当 `task_id` 会让
    /// 「按 task_id 分发帧」的分发器把对话回复塞进某个任务的广播通道。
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

    /// 关联的对话请求 id（只有对话帧有）。
    ///
    /// 与 [`Frame::task_id`] 分开而不是合并成一个 `correlation_id`：
    /// 两者的**分发目标不同** —— task_id 进执行部的广播通道，
    /// request_id 进调用方的等待表。合并成一个字段就等于允许
    /// 「对话回复被当成任务事件」，而那正是这次要避免的语义混淆。
    pub fn request_id(&self) -> Option<&str> {
        match self {
            Frame::Chat(c) => Some(&c.request_id),
            Frame::ChatDone(r) => Some(&r.request_id),
            Frame::PlatformCall(c) => Some(&c.request_id),
            Frame::PlatformResult(r) => Some(&r.request_id),
            // 媒体下载按 `request_id` 配对，与平台动作同构。
            Frame::MediaDownload(d) => Some(&d.request_id),
            _ => None,
        }
    }
}

// ---------------------------------------------------------------------------
// 版本 4：平台能力位
// ---------------------------------------------------------------------------

/// 宿主请求执行一个平台动作。
///
/// # 字段为什么是这样
///
/// - `action`：`platform_api.CATALOG` 里的键（`message.send_text` 等）。
///   协议层**不校验**它是否在目录里 —— 目录在 Python 侧（唯一的真源），
///   Rust 侧抄一份必然漂移。校验发生在执行部：它按适配器自报的
///   `actions` 表匹配，不认识就回 `ok=false`。
/// - `session_id`：`{platform}:{scope}:{id}`（见 `jarvis_adapter.session`）。
///   **这就是路由依据**：执行部从它的第一段取出平台名，再去注册表里挑
///   支持该动作且平台匹配的在线适配器。刻意不传 adapter_id —— 插件不该
///   知道（也不该关心）背后是哪个适配器进程。
/// - `params`：自由形状。每个动作的参数由 CATALOG 声明，协议层不复制那份
///   知识（同上，抄一份就会漂移）。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PlatformCallRequest {
    pub request_id: String,
    /// `platform_api.CATALOG` 里的键，如 `message.send_text`。
    pub action: String,
    /// 要发到哪个会话（用来选适配器）。
    #[serde(default)]
    pub session_id: String,
    /// 动作参数。
    #[serde(default)]
    pub params: serde_json::Value,
}

/// 平台动作的结果。
///
/// `result` 与 `error` 互斥但**不强制**：`ok=true` 时 `result` 有意义，
/// `ok=false` 时 `error` 有意义。留着两者同时为空的可能性，因为有些动作
/// 成功就是「没有返回值」（`qq.send_group_at_all` 只发不收）。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PlatformResultFrame {
    pub request_id: String,
    /// 动作是否成功完成。
    pub ok: bool,
    /// 成功时的结果（形状由动作决定）。
    #[serde(default)]
    pub result: serde_json::Value,
    /// 失败时的原因。**这段文字可能进插件日志**，所以要是人话。
    #[serde(default)]
    pub error: String,
}

// ---------------------------------------------------------------------------
// 版本 5：宿主能力位
// ---------------------------------------------------------------------------
//
// # 为什么宿主能力要一条自己的链
//
// v4 的 `PlatformCall` 语义是「发给适配器」：执行部按 `session_id` 选路，
// POST 到 `/v1/adapter/{id}/action`。而 `host_api.CATALOG` 里的四个动作
// **没有一个**是那个语义：
//
// | 动作 | 谁答 | 走适配器有意义吗 |
// |---|---|---|
// | `host.list_commands` | 内核的工具注册表 | 否 —— 适配器不知道内核注册了什么工具 |
// | `host.list_personas` | 内核的人格库 | 否 |
// | `auth.resolve_tier` | 内核的配置 | 否 |
// | `media.download` | 执行部的网络与文件系统 | 否 —— 适配器是平台 API 的客户端 |
//
// 所以宿主发出的宿主能力请求必须先到**内核**。到内核之后只有两种去向：
// 内核自己答（前三个），或转给执行部（`media.download`）。这条分叉只存在于
// 内核，宿主不需要知道 —— 于是协议的形态是「宿主 → 内核（`HostCall`）→
// 宿主（`HostResult`）」，中间的转手对宿主不可见。
//
// # 为什么不在 `PlatformCall` 上加分支
//
// 那会让「这条链的语义是什么」变成一个需要按 action 名判断的问题。
// 更实际的理由：`PlatformCall` 的失败路径已经写满了「没有在线适配器」
// 这类文案，把宿主能力塞进去会得到「没有在线适配器」这种**与真实原因
// 无关**的错误 —— 而宿主能力的失败原因通常是「宿主没注入客户端」
// 或「内核没有这个概念」，排查方向完全不同。

/// 宿主能力请求：宿主 → 内核（**不经执行部**）。
///
/// # 字段
///
/// - `action`：`host_api.CATALOG` 里的键。协议层**不校验**它在不在目录里
///   —— 目录的真源在 Python 侧，Rust 抄一份必然漂移。不认识的 action
///   由内核回一条带名字的 `ok=false`（列出已知动作），比静默好。
/// - `params`：自由形状。每个动作的参数由目录声明。
///
/// `HostResultFrame` 与 `PlatformResultFrame` 形状**逐字相同**。不合并成
/// 一个类型是有意的：两者的失败原因集合不重叠（一个是适配器/平台，
/// 一个是内核概念），合并之后日志里就分不出「这条错是谁报的」。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct HostCallRequest {
    pub request_id: String,
    /// `host_api.CATALOG` 里的键，如 `host.list_commands`。
    pub action: String,
    /// 动作参数。
    #[serde(default)]
    pub params: serde_json::Value,
}

/// 宿主能力的结果：内核 → 宿主。
///
/// `ok=false` 是**正常回答**（能力不支持、内核没有这个概念、参数缺失），
/// 不是协议错误。宿主把它原样变成 `HostCapabilityMissing` 抛回插件。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct HostResultFrame {
    pub request_id: String,
    pub ok: bool,
    #[serde(default)]
    pub result: serde_json::Value,
    /// 失败时的原因。**这段文字会进插件日志**，所以要是人话。
    #[serde(default)]
    pub error: String,
}

impl HostResultFrame {
    /// 成功。
    pub fn ok(request_id: impl Into<String>, result: serde_json::Value) -> Self {
        Self {
            request_id: request_id.into(),
            ok: true,
            result,
            error: String::new(),
        }
    }

    /// 失败。**必须带原因** —— 空原因的失败等于让上层去猜。
    pub fn failed(request_id: impl Into<String>, error: impl Into<String>) -> Self {
        Self {
            request_id: request_id.into(),
            ok: false,
            result: serde_json::Value::Null,
            error: error.into(),
        }
    }
}

/// 媒体下载请求：决策部 → 执行部。
///
/// # 为什么字段是这两个
///
/// `host_api.CATALOG` 里 `media.download` 声明的参数就是 `("url", "target_path")`。
/// 协议层照抄它们 —— 这是**唯一**一处 Rust 侧复制 Python 目录的地方，理由：
/// 它要经过序列化边界，字段名本身就是契约，抄一份不会漂移（漂移了测试会炸）。
///
/// # `target_path` 是**相对路径**还是绝对路径
///
/// 由执行部的沙箱决定（见 `jarvis-exec` 的 `builtin::media`）：绝对路径必须
/// 落在允许的根目录内，相对路径相对那个根目录解析。协议层不解释路径语义
/// —— 那属于执行部的安全边界，写在协议里会让「哪一侧负责校验」变含糊。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct MediaDownloadRequest {
    pub request_id: String,
    /// `http(s)://` 地址。
    pub url: String,
    /// 要写到哪儿。
    pub target_path: String,
}

// ---------------------------------------------------------------------------
// 适配器上线 / 下线（决策部 → 执行部）
// ---------------------------------------------------------------------------

/// 一个适配器上线 / 心跳。
///
/// 字段是**执行部发动作所需要的最小集合**：id（拼 URL 路径）、platform
/// （选路第一段）、base_url（往哪发）、actions（支持什么）。
///
/// 刻意不含 `display_name` / `voice_input` / `registered_at_ms` 这些展示
/// 字段：它们对执行毫无用处，混进来只会让「执行部为什么依赖展示层」变成
/// 一个需要解释的问题。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct AdapterUpsert {
    pub id: String,
    pub platform: String,
    /// 动作端点的基地址，如 `http://127.0.0.1:8788`。不带尾斜杠。
    #[serde(default)]
    pub base_url: String,
    /// 支持的动作名（`platform_api.CATALOG` 的键）。**空 = 老适配器**，
    /// 永远不会被选中 —— 这正是向后兼容的落点。
    #[serde(default)]
    pub actions: Vec<String>,
}

/// 一个适配器下线。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct AdapterRemove {
    pub id: String,
}

/// 适配器上线的确认。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct AdapterUpsertOk {
    pub id: String,
    /// 执行部表里现在的条数（含过期未清理的）。
    ///
    /// 决策部用它做诊断：如果这个数一直不涨，说明推送路径有问题
    /// （而不是「适配器没上线」，那是另一件可观测的事）。
    #[serde(default)]
    pub known: usize,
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
// 对话（调用方 ↔ 决策部）
// ---------------------------------------------------------------------------

/// 一轮对话请求。与 [`TaskRequest`] 的区别：
/// `Task` 是「执行部去跑一个任务」，`Chat` 是「大脑回答一句话」。
/// 两者混用会让执行部收到不该它处理的帧（详见 [`Frame::Chat`] 的注释）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ChatRequest {
    /// 本轮请求 id。调用方生成，用来把 `ChatDone` 认回来。
    ///
    /// 与 `task_id` 是两套编号：一个会话里可以有无数个 request_id，
    /// 而只有真的派了活才会出现 task_id。
    pub request_id: String,
    /// 会话标识（适配器侧稳定 id，如 `qq:123456`）。同一个 id 共享历史。
    #[serde(default)]
    pub session_id: String,
    /// 用户原话。纯语音输入时可以为空（此时 `audio` 必非空）。
    #[serde(default)]
    pub text: String,
    /// base64 编码的音频（可选）。
    ///
    /// # 为什么线上是 base64 字符串而不是 JSON 数字数组
    ///
    /// `Vec<u8>` 直接序列化会变成 `[82,73,70,70,...]` —— 一段 3 秒的
    /// 44.1kHz 单声道 WAV 就是 26 万个 token，帧会膨胀到几 MB 且完全
    /// 不可读（`tail` 一眼调试就没戏了）。base64 把这个体积压到 4/3，
    /// 且能原样塞进一行 JSON。
    ///
    /// 所以字段在 Rust 侧仍是 `Vec<u8>`（收帧方直接拿去造 `AudioInput`），
    /// 编解码交给 `audio_b64` 模块。
    #[serde(default, with = "audio_b64", skip_serializing_if = "Option::is_none")]
    pub audio: Option<Vec<u8>>,
    /// 发送方用户 id（只用于日志与将来的权限分级）。
    #[serde(default)]
    pub user_id: String,
    /// 平台标识（`qq` / `telegram` / `cli` ...）。
    #[serde(default)]
    pub platform: String,
    /// 群 / 频道 id。私聊时省略或留空。
    ///
    /// # 为什么由适配器显式给，而不是从 `session_id` 里解析
    ///
    /// `session_id` 的形状是 `qq:123456` —— 那一串既可能是私聊对方，
    /// 也可能是一个群号。从里面猜哪一段是群是危险的：猜错的后果是
    /// 「按群白黑名单」类插件把私聊当成群，或把群当成私聊绕过限制。
    ///
    /// 适配器知道消息来自哪里，由它填。不填就是不知道。
    #[serde(default)]
    pub group_id: String,
}

impl ChatRequest {
    /// 构造一个纯文本请求。
    pub fn new(
        session_id: impl Into<String>,
        text: impl Into<String>,
    ) -> Self {
        Self {
            request_id: uuid::Uuid::new_v4().to_string(),
            session_id: session_id.into(),
            text: text.into(),
            audio: None,
            user_id: String::new(),
            platform: String::new(),
            group_id: String::new(),
        }
    }

    /// 有没有音频附件。
    ///
    /// 空 `Vec` 视为「没有」：适配器把 `b""` 传进来与不传是同一个意思，
    /// 不在这里归一化的话大脑会去调一次必然失败的转写。
    pub fn has_audio(&self) -> bool {
        self.audio.as_ref().is_some_and(|a| !a.is_empty())
    }

    /// 音频字节（没有则为空切片）。
    pub fn audio_bytes(&self) -> &[u8] {
        self.audio.as_deref().unwrap_or(&[])
    }
}

/// 一轮对话的回复。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ChatReply {
    pub request_id: String,
    #[serde(default)]
    pub text: String,
    /// 这一轮有没有真的动执行部。
    ///
    /// 与 `DoneReport::ok` 不是一回事：直接回答也是成功的（`ok` 语义），
    /// 但 `executed = false`。适配器靠它决定要不要显示「已执行」标签。
    #[serde(default)]
    pub executed: bool,
    /// 执行了的话，这次用的任务 id。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub task_id: Option<String>,
    /// 这次用了哪个工具 / 阶段摘要的 trace（可选，人读）。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trace: Option<String>,
    /// 失败原因。`Some` 表示这一轮没成功，`text` 可能为空。
    ///
    /// 用字段而不是单独一帧 `Error`：一轮对话的失败是**这一轮**的属性，
    /// 而 `Error` 帧是连接级/协议级的。混用会让调用方分不清
    /// 「这句话没说成」与「这条连接坏了」。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    /// 这一轮被要求**完全静默**：适配器一个字节都不该发出去。
    ///
    /// # 为什么不能靠 `text` 为空来推
    ///
    /// `text` 为空还有别的含义（模型说了个空串、执行部拒收）。
    /// 适配器若把「空 text」一律当成「不发消息」，那些轮次也会消失。
    /// 用一个显式布尔，适配器只需要判这一个字段。
    ///
    /// 缺省 `false`：老决策部不发这个键时，适配器行为逐字不变。
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub silent: bool,
    /// 本轮耗时（毫秒）。
    #[serde(default)]
    pub elapsed_ms: u64,
}

impl ChatReply {
    /// 成功回复。
    pub fn ok(request_id: impl Into<String>, text: impl Into<String>) -> Self {
        Self {
            request_id: request_id.into(),
            text: text.into(),
            executed: false,
            task_id: None,
            trace: None,
            error: None,
            silent: false,
            elapsed_ms: 0,
        }
    }

    /// 失败回复。`text` 留空 —— 失败时不该伪造一句「回答」。
    pub fn failed(request_id: impl Into<String>, error: impl Into<String>) -> Self {
        Self {
            request_id: request_id.into(),
            text: String::new(),
            executed: false,
            task_id: None,
            trace: None,
            error: Some(error.into()),
            silent: false,
            elapsed_ms: 0,
        }
    }

    /// **静默回复**：成功，但什么都没有。
    ///
    /// # 为什么不是一个「空文本的成功回复」
    ///
    /// 两者的区别对适配器至关重要：空文本仍然会触发一次「发送」动作
    /// （群里出现一条空消息、私聊里出现一个空气泡），而静默 reply
    /// 要求适配器**完全跳过发送**。
    ///
    /// `silent: true` 就是这个「跳过」的显式信号。
    pub fn silent(request_id: impl Into<String>) -> Self {
        Self {
            request_id: request_id.into(),
            text: String::new(),
            executed: false,
            task_id: None,
            trace: None,
            error: None,
            silent: true,
            elapsed_ms: 0,
        }
    }

    /// 这一轮是否成功。
    pub fn is_ok(&self) -> bool {
        self.error.is_none()
    }

    /// 适配器要不要真的发一条消息出去。
    ///
    /// `false` 的唯一来源是「钩子要求静默」。
    pub fn should_send(&self) -> bool {
        !self.silent
    }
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
            // 这两档都落在「调用方 ↔ 决策部」这条边上，只是箭头方向不同。
            Direction::ToCallerBrain => write!(f, "决策部（来自调用方）"),
            Direction::BrainToCaller => write!(f, "调用方"),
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

    // -----------------------------------------------------------------------
    // 对话帧
    // -----------------------------------------------------------------------

    #[test]
    fn roundtrip_chat() {
        let req = ChatRequest::new("qq:123", "你好");
        let frame = Frame::Chat(req.clone());
        let line = encode(&frame).unwrap();
        assert!(line.ends_with('\n'));
        assert!(line.contains("\"type\":\"chat\""), "实际: {line}");

        match decode(&line).unwrap() {
            Frame::Chat(back) => {
                assert_eq!(back.request_id, req.request_id);
                assert_eq!(back.session_id, "qq:123");
                assert_eq!(back.text, "你好");
                assert!(!back.has_audio());
            }
            other => panic!("解出来是 {other:?}"),
        }
    }

    #[test]
    fn roundtrip_chat_done() {
        let mut reply = ChatReply::ok("r-1", "好的");
        reply.executed = true;
        reply.task_id = Some("t-1".into());
        reply.trace = Some("run: ok".into());
        reply.elapsed_ms = 4321;

        let line = encode(&Frame::ChatDone(reply.clone())).unwrap();
        assert!(line.contains("\"type\":\"chat_done\""), "实际: {line}");

        match decode(&line).unwrap() {
            Frame::ChatDone(back) => {
                assert_eq!(back.request_id, "r-1");
                assert_eq!(back.text, "好的");
                assert!(back.executed);
                assert_eq!(back.task_id.as_deref(), Some("t-1"));
                assert_eq!(back.trace.as_deref(), Some("run: ok"));
                assert_eq!(back.elapsed_ms, 4321);
                assert!(back.error.is_none());
                assert!(back.is_ok());
            }
            other => panic!("解出来是 {other:?}"),
        }
    }

    #[test]
    fn chat_done_failure_carries_error() {
        let reply = ChatReply::failed("r-2", "LLM 超时");
        assert!(!reply.is_ok());
        let line = encode(&Frame::ChatDone(reply)).unwrap();
        match decode(&line).unwrap() {
            Frame::ChatDone(back) => {
                assert_eq!(back.error.as_deref(), Some("LLM 超时"));
                assert_eq!(back.text, "");
            }
            other => panic!("解出来是 {other:?}"),
        }
    }

    #[test]
    fn chat_audio_uses_base64_not_number_array() {
        // 契约：音频走 base64 字符串。数字数组会让一帧膨胀到几 MB。
        let mut req = ChatRequest::new("s", "");
        req.audio = Some(b"RIFF".to_vec());
        let line = encode(&Frame::Chat(req)).unwrap();

        assert!(line.contains("\"audio\":\"UklGRg==\""), "实际: {line}");
        assert!(
            !line.contains("[82,73,70,70]"),
            "不能退化成数字数组: {line}"
        );
        // 与 Python 的 base64.b64encode(b"RIFF") 逐字一致。
        use base64::Engine as _;
        assert_eq!(
            base64::engine::general_purpose::STANDARD.encode(b"RIFF"),
            "UklGRg=="
        );
    }

    #[test]
    fn chat_audio_absent_is_omitted() {
        // 没有音频时整键不出现 —— 与 `DoneReport::artifacts` 同一条约定：
        // 向后兼容靠「键不存在」，不是「键存在但为 null」。
        let line = encode(&Frame::Chat(ChatRequest::new("s", "hi"))).unwrap();
        assert!(!line.contains("audio"), "空音频不该占位: {line}");
    }

    #[test]
    fn chat_request_id_is_not_task_id() {
        // 两条编号必须分开：混用会让对话回复被塞进任务广播通道。
        let req = ChatRequest::new("s", "hi");
        let rid = req.request_id.clone();
        let chat = Frame::Chat(req);
        assert_eq!(chat.request_id(), Some(rid.as_str()));
        assert_eq!(chat.task_id(), None);

        let done = Frame::ChatDone(ChatReply::ok("x", "y"));
        assert_eq!(done.request_id(), Some("x"));
        assert_eq!(done.task_id(), None);
        // 反过来：任务帧没有 request_id。
        let task = Frame::Task(TaskRequest::new("a", "b"));
        assert_eq!(task.request_id(), None);
        assert!(task.task_id().is_some());
    }

    #[test]
    fn chat_directions_are_separate_from_exec() {
        // 关键断言：对话帧**不往执行部走**。这正是新增帧类型的理由。
        assert_eq!(
            Frame::Chat(ChatRequest::new("s", "t")).direction(),
            Direction::ToCallerBrain
        );
        assert_eq!(
            Frame::ChatDone(ChatReply::ok("r", "x")).direction(),
            Direction::BrainToCaller
        );
        // 与 Task / Done 的区别必须显式成立。
        assert_ne!(
            Frame::Chat(ChatRequest::new("s", "t")).direction(),
            Direction::ToExec
        );
    }

    #[test]
    fn chat_defaults_are_lenient() {
        // 只有必填字段的最小帧必须能解 —— 适配器不该被迫填满所有键。
        let line = r#"{"type":"chat","request_id":"r1"}"#;
        match decode(line).unwrap() {
            Frame::Chat(c) => {
                assert_eq!(c.request_id, "r1");
                assert_eq!(c.session_id, "");
                assert_eq!(c.text, "");
                assert!(c.audio.is_none());
                assert!(!c.has_audio());
            }
            other => panic!("解出来是 {other:?}"),
        }
    }

    #[test]
    fn protocol_version_stays_one() {
        // 新增帧类型是向后兼容的：旧端收到不认识的 type 会报错拒绝那一帧，
        // 但它本来也不会发/收这种帧。所以不需要升版本 —— 升版本会让所有
        // 现存部署（含 Python 适配器）在握手时被拒，代价与收益不成比例。
        assert_eq!(PROTOCOL_VERSION, 1);
    }

    // ===== 静默拦截（v4）=====

    /// **`silent: true` 在线上必须显式出现，且 `should_send()` 为假。**
    ///
    /// 适配器只该判 `should_send()` 一个方法 —— 它把「空文本」与
    /// 「不许发」这两件事分开。用 `text.is_empty()` 判会把「模型说了个
    /// 空串」也吞掉。
    #[test]
    fn silent_reply_serializes_the_flag() {
        let mut reply = ChatReply::silent("r1");
        reply.elapsed_ms = 12;
        let f = Frame::ChatDone(reply.clone());
        let line = encode(&f).unwrap();
        assert!(line.contains(r#""silent":true"#), "{line}");
        assert!(!reply.should_send(), "静默回复不该被发出去");
        assert!(reply.is_ok(), "静默不是失败 —— 错误码里不该有它");
        assert!(reply.text.is_empty());
    }

    /// 正常回复里 `silent` **整个键都不出现**（不是 `false`）。
    ///
    /// # 为什么必须省略
    ///
    /// 老适配器可能对帧的键集合做断言（或把未知键当错误）。一个恒为
    /// `false` 的键会让每一帧都多一个字段，那正是「向后兼容靠键缺席」
    /// 这条约定要避免的。
    #[test]
    fn normal_reply_omits_silent_key() {
        let line = encode(&Frame::ChatDone(ChatReply::ok("r1", "你好"))).unwrap();
        assert!(!line.contains("silent"), "正常回复不该出现 silent 键: {line}");
        assert!(ChatReply::ok("r", "x").should_send());
    }

    /// 老决策部发的回复里没有 `silent` 键 → 解成 `false`（照旧发送）。
    #[test]
    fn missing_silent_field_defaults_to_send() {
        let line = r#"{"type":"chat_done","request_id":"r1","text":"旧回复"}"#;
        match decode(line).unwrap() {
            Frame::ChatDone(c) => {
                assert!(!c.silent);
                assert!(c.should_send(), "老帧必须默认发送");
                assert_eq!(c.text, "旧回复");
            }
            other => panic!("解出来是 {other:?}"),
        }
    }
}

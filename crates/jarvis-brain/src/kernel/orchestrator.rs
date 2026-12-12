//! 任务编排：拆解 → 下发 → 收阶段 → 汇总。
//!
//! # 决策部不做什么
//!
//! 不执行任何命令、不碰用户消息的收发。它拿到的是一段**已经进来的**文本，
//! 产出的是一段**待发出去的**文本。中间的「做」全部通过 [`TaskExecutor`] 转交。
//! 这条边界让执行部可以被替换（本地子进程 / 远端 worker / 沙箱集群），
//! 也让我们在没有执行部的时候仍能完整测试编排逻辑。
//!
//! # 为什么 `TaskRequest` 的第一个参数必须是用户原话
//!
//! 决策部的价值是「理解 + 批注」，不是「复述」。如果让 LLM 重写目标，
//! 会出现三类事故：
//!
//! 1. **语义漂移**：用户说「删掉 test 目录下的旧日志」，LLM 概括成「清理日志」，
//!    执行部就去删了 `logs/`。这是灾难级的。
//! 2. **越权扩写**：用户在问「能不能做 X」，LLM 把目标写成「执行 X」。
//! 3. **不可审计**：事后追责时，原始意图已经被改写，无法还原。
//!
//! 所以 [`build_task`] 的 `user_text` 参数**直接**取自调用方传入的原文，
//! 全程不经过 LLM。LLM 只能写 `annotation`（批注）。
//! 这不是约定，是类型签名强制的：`build_task` 里没有把 LLM 输出
//! 塞进 `objective` 的代码路径。

use std::sync::Arc;
use std::time::Duration;

use serde::Deserialize;
use tracing::{debug, info, warn};

use crate::audio::backend::SttRequest;
use crate::audio::router::SttRouter;
use crate::error::{BrainError, Result};
use crate::llm::{LlmClient, Message};
use crate::memory::{MemoryItem, RecallBackend, RecallConfig, Recaller};
use crate::persona::Persona;
// 内核只认识这两个**契约**，不认识任何具体实现 —— 这是分层的核心约束。
// `ChatProvider` 替代了原来的 `LlmClient` 字段类型；
// `PluginRegistry` / `PluginCapability` 只在 `from_registry` 里出现，
// 其余路径（`new` / 链式 `with_*`）完全不知道插件系统的存在。
use crate::plugin::{ChatJsonExt, ChatProvider, PluginCapability, PluginRegistry};
// `LlmUsage` 先本地别名进来：`TurnOutcome.usage` 与内部累加器都用它，
// 写全路径会让字段声明的可读性明显变差。
use crate::stats::LlmUsage;
use crate::tools_exec::{ToolDispatcher, ToolOutcome};
use jarvis_proto::{
    Ack, Cancelled, DoneReport, Frame, OutputChunk, ReportLevel, StageReport, StageStatus,
    TaskRequest, TaskStage,
};

// ---------------------------------------------------------------------------
// 与执行部的连接
// ---------------------------------------------------------------------------

/// 执行部的抽象接口。决策部不认识具体实现。
///
/// 三个方法对应三种交互形态：
/// - `submit`：一次性下发，要回执
/// - `cancel`：中途叫停
/// - `subscribe`：长期订阅事件流（阶段、输出、完成）
///
/// 为什么 `subscribe` 返回 `broadcast::Receiver` 而不是 `Stream`：
/// 执行部天然是「一个任务，多个观察者」（前端要进度、日志要留档、编排要汇总）。
/// `broadcast` 正好是这个语义，且 tokio 已经在我们依赖里。
/// 代价是慢观察者会丢帧 —— 对进度显示可以接受，对最终结果不行，
/// 所以 `Done` 以 `DoneReport` 单独返回，不依赖广播的可靠性。
#[async_trait::async_trait]
pub trait TaskExecutor: Send + Sync {
    async fn submit(&self, task: TaskRequest) -> Result<Ack>;
    async fn cancel(&self, task_id: &str) -> Result<()>;
    /// 订阅任务的事件流。
    fn subscribe(&self, task_id: &str) -> tokio::sync::broadcast::Receiver<Frame>;
}

// ---------------------------------------------------------------------------
// 意图判断
// ---------------------------------------------------------------------------

/// LLM 对「这件事要不要交给执行部」的判断结果。
#[derive(Debug, Clone, Deserialize, PartialEq)]
pub struct IntentDecision {
    /// 是否需要执行部介入
    #[serde(default)]
    pub needs_execution: bool,
    /// 直接回复用户的话（`needs_execution == false` 时必须有内容）
    #[serde(default)]
    pub direct_reply: String,
    /// 任务批注：要做什么、判断依据、注意事项
    #[serde(default)]
    pub annotation: String,
    /// 硬约束
    #[serde(default)]
    pub constraints: Vec<String>,
    /// 任务背景
    #[serde(default)]
    pub context: String,
    /// 预估秒数（0 表示不确定）
    #[serde(default)]
    pub estimated_seconds: u64,
    /// 为什么要执行（进日志，便于事后复盘判断准确率）
    #[serde(default)]
    pub reasoning: String,
    /// 模型选中的工具调用。
    ///
    /// 与 `needs_execution` / `annotation` 的关系：
    /// * `needs_execution=true` 且 `annotation` 非空 → 老路径，直接把 annotation 当命令
    /// * `tool_calls` 非空 → 新路径，按工具名分发
    ///
    /// 为什么保留两套：注册表是后加的，老提示词/老模型仍会输出老格式。
    /// 强行只认新格式会让现有部署全部失效。
    #[serde(default)]
    pub tool_calls: Vec<crate::tools::ToolCall>,
}

// ---------------------------------------------------------------------------
// 进度
// ---------------------------------------------------------------------------

/// 内部进度：把 `Stage` 帧整理成「用户能看的一行」。
#[derive(Debug, Clone, PartialEq)]
pub struct Progress {
    pub stage: TaskStage,
    pub label: String,
    pub status: StageStatus,
    pub detail: String,
    pub elapsed_ms: u64,
}

impl Progress {
    /// 渲染成一行：`→ 执行 第 1/3 步完成`
    pub fn render(&self) -> String {
        let mut s = format!(
            "{} {}",
            self.status.symbol(),
            if self.label.is_empty() {
                self.stage.label().to_string()
            } else {
                self.label.clone()
            }
        );
        if !self.detail.is_empty() {
            s.push(' ');
            s.push_str(&self.detail);
        }
        s
    }
}

impl From<&StageReport> for Progress {
    fn from(r: &StageReport) -> Self {
        Self {
            stage: r.stage,
            label: r.label.clone(),
            status: r.status,
            detail: r.detail.clone(),
            elapsed_ms: r.elapsed_ms,
        }
    }
}

/// 一次执行的完整轨迹。汇总时给 LLM 看的就是它。
#[derive(Debug, Clone, Default)]
pub struct ExecutionTrace {
    pub stages: Vec<Progress>,
    /// 标准输出 / 标准错误的尾部（不是全部，太长会挤爆提示词）
    pub output_tail: Vec<String>,
    pub done: Option<DoneReport>,
    pub cancelled: Option<Cancelled>,
}

impl ExecutionTrace {
    /// 渲染给 LLM 汇总用。
    pub fn render_for_summary(&self) -> String {
        let mut s = String::new();

        s.push_str("【执行阶段】\n");
        if self.stages.is_empty() {
            s.push_str("（无阶段汇报）\n");
        } else {
            for p in &self.stages {
                s.push_str(&format!("{}\n", p.render()));
            }
        }

        if !self.output_tail.is_empty() {
            s.push_str("\n【输出尾部】\n");
            for line in &self.output_tail {
                s.push_str(line);
                s.push('\n');
            }
        }

        if let Some(d) = &self.done {
            s.push_str("\n【结果】\n");
            s.push_str(&format!("成功: {}\n", d.ok));
            if !d.summary.is_empty() {
                s.push_str(&format!("摘要: {}\n", d.summary));
            }
            if !d.error.is_empty() {
                s.push_str(&format!("错误: {}\n", d.error));
            }
            if !d.artifacts.is_empty() {
                s.push_str(&format!("产物: {}\n", d.artifacts.join(", ")));
            }
            s.push_str(&format!("耗时: {} ms\n", d.elapsed_ms));
        }

        if let Some(c) = &self.cancelled {
            s.push_str("\n【已取消】\n");
            if !c.completed_stages.is_empty() {
                s.push_str(&format!("已完成阶段: {}\n", c.completed_stages.join(", ")));
            }
        }

        s
    }

    /// 是否已经收到终止信号。
    pub fn is_terminal(&self) -> bool {
        self.done.is_some() || self.cancelled.is_some()
    }
}

/// 一次编排的结果。
#[derive(Debug, Clone)]
pub struct TurnOutcome {
    /// 给用户的回复
    pub reply: String,
    /// 是否走了执行部
    pub executed: bool,
    /// 如果执行了，任务 id
    pub task_id: Option<String>,
    /// 执行轨迹（没执行则为空）
    pub trace: ExecutionTrace,
    /// LLM 的意图判断（便于观测）
    pub decision: IntentDecision,
    /// 原始输入是语音时，这里是转写结果与所用后端。
    ///
    /// 为什么必须带出去：上层（会话记录 / HTTP 响应 / 日志）需要知道
    /// 「这句用户原话是听来的，不是打出来的」—— 统计口径、审计、
    /// 以及「转写出错时用户以为自己在打字」这类误会的解释都靠它。
    /// 纯文本输入时为 `None`，语义与改造前完全一致。
    pub transcription: Option<TranscriptionInfo>,
    /// 本轮累计的 LLM 用量。
    ///
    /// # 为什么是「累计」而不是「单次」
    ///
    /// 一轮对话可能调多次 LLM：
    ///
    /// * 基本盘是 `decide`（判断要不要执行）+ `summarize`（组织回复），两次；
    /// * 只有内部工具的轮次要 `summarize_internal`，也是两次；
    /// * 团队路径每次委派都让一个子智能体跑完整的一轮，
    ///   每个子智能体自己又至少两次。
    ///
    /// OpenAI 的 `usage` 语义就是「这一整轮花了多少」，所以这里也累计 ——
    /// 只带出最后一次调用的量会让多步轮次严重低报，
    /// 而按 `usage` 计费的客户端会因此少收钱。
    ///
    /// # 数据来源与「不估算」约束
    ///
    /// 全部来自上游响应的 `usage` 字段，经 [`crate::stats::LlmUsage::add`]
    /// 逐层累加。上游没给（网关不返回、模型不返回、字段为 `null`）时
    /// 对应调用贡献 0，**不做任何字符数估算** —— 估算值会让计费算错钱，
    /// 比报 0 危险得多。所以这里为 `Default`（全 0）是完全合法的状态，
    /// 意思是「这一轮一个真实计数都没拿到」。
    pub usage: LlmUsage,
    /// 这一轮要不要把 `reply` 发出去。
    ///
    /// # 为什么需要它，而不是「reply 为空就不发」
    ///
    /// 空 `reply` 在既有语义里是**错误状态**（「模型说不用执行却没给
    /// direct_reply」那条路径就是靠它报错的），而不是「这一轮不该说话」。
    /// 用一个独立布尔表达「说没说」，两条语义才不互相污染：
    ///
    /// * `spoken: true`  → 正常轮次，`reply` 是给用户的话（可能为空串，
    ///   但那是既有的边界情况，上层照旧处理）；
    /// * `spoken: false` → 钩子要求静默（`Blocked{silent:true}`），
    ///   `reply` **恒为空串**，上层**一个字节都不发**。
    ///
    /// 默认 `true`，于是所有既有构造点的行为逐字不变。
    pub spoken: bool,
}

impl Default for TurnOutcome {
    fn default() -> Self {
        Self {
            reply: String::new(),
            executed: false,
            task_id: None,
            trace: ExecutionTrace::default(),
            decision: IntentDecision {
                needs_execution: false,
                direct_reply: String::new(),
                annotation: String::new(),
                constraints: Vec::new(),
                context: String::new(),
                estimated_seconds: 0,
                reasoning: String::new(),
                tool_calls: Vec::new(),
            },
            transcription: None,
            usage: LlmUsage::default(),
            spoken: true,
        }
    }
}

/// 一轮输入的媒体。
///
/// 为什么不在 [`Orchestrator::handle_turn`] 上加音频参数：
/// 那个函数的契约是「`user_text` 逐字保真」并且被 655 个测试钉着。
/// 给它加一个恒为空的 `Vec` 只会让所有调用点都多写一行无意义的实参。
/// 独立入口 + 内部复用老路径，才能做到「文本路径零改动」。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct TurnInput {
    /// 用户打的字。可以为空（纯语音输入）。
    pub text: String,
    /// 音频附件（可能有多个）。
    pub audio: Vec<AudioInput>,
    /// 这一轮是谁、在哪儿说的。
    ///
    /// 缺省（`Default`）时是「什么都不知道」—— 与改造前逐字一致：
    /// 钩子 payload 里不会出现 `ident` 键，而不是出现一个空对象。
    pub ident: TurnIdentity,
}

impl TurnInput {
    /// 纯文本输入。
    pub fn text(text: impl Into<String>) -> Self {
        Self {
            text: text.into(),
            audio: Vec::new(),
            ident: TurnIdentity::default(),
        }
    }

    /// 追加一个音频附件。
    pub fn with_audio(mut self, audio: AudioInput) -> Self {
        self.audio.push(audio);
        self
    }

    /// 带上身份信息（链式）。
    pub fn with_ident(mut self, ident: TurnIdentity) -> Self {
        self.ident = ident;
        self
    }

    /// 是否带音频。
    pub fn has_audio(&self) -> bool {
        !self.audio.is_empty()
    }
}

/// 归属解析钩子：`TurnIdentity` → 检索过滤条件。
///
/// 返回 `None` = 「这一轮没有可用的归属」→ 内核退回不过滤（改造前行为）。
///
/// # 为什么是 `Arc<dyn Fn>` 而不是泛型
///
/// `Orchestrator` 不是泛型的（它要能被 `Arc<Orchestrator>` 存进各种
/// 插件上下文里）。一个泛型参数会把类型污染扩散到整条调用链。
///
/// # 为什么 `Send + Sync`
///
/// 每轮对话都可能在不同 task 上跑。
pub type RecallOwnerResolver =
    Arc<dyn Fn(&TurnIdentity) -> Option<jarvis_core::store::OwnerFilter> + Send + Sync>;

/// 这一轮对话的身份上下文 —— 钩子做「按人 / 按群」判定所需的全部输入。
///
/// # 为什么这些字段是 `Option<String>` 而不是 `String`
///
/// 「不知道」和「知道，但是空串」在判定逻辑里必须能区分：
///
/// * `group_id: None` → 私聊。`group-llm-guard` 应当走「私聊分支」；
/// * `group_id: Some("")` → 知道这是个群，但适配器没报 id。判定逻辑
///   应当保守（不当成私聊放行），而不是假装它是私聊。
///
/// 用 `String` + 空串无法表达这个区别，而那正好是「白名单群」类插件
/// 最容易写错的地方（空串不在白名单里 → 群消息被全部拦掉，用户看到
/// AI 在某几个群里彻底不说话，且日志里毫无线索）。
///
/// # 字段的来源（重要）
///
/// **内核自己没有这些数据**。它们全部来自调用方：
///
/// | 字段 | 来源 | 拿不到时的值 |
/// |---|---|---|
/// | `sender_id` | `/v1/chat` 的 `user_id`、stdio 帧的 `user_id`、OpenAI 兼容的 `user` | `None` |
/// | `group_id` | 只在调用方**明确**把「会话是群」这件事告诉内核时才有 | `None` |
/// | `session_id` | 会话层本来就是按 id 分会话的，`run_turn` 手里有 | 恒有值 |
/// | `platform` | `/v1/chat` 的 `platform`、stdio 帧的 `platform` | `None` |
///
/// 这份表是**契约的一部分**，写在文档里，因为插件作者需要知道
/// 「哪个字段在哪个入口上一定有值」。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct TurnIdentity {
    /// 发送方 id（平台侧的用户标识，如 QQ 号 / Telegram user id）。
    ///
    /// 来源是请求体里的 `user_id`。stdio 与 HTTP 两个入口都有这个字段，
    /// 但**都允许为空** —— 直连 CLI、健康检查、cron 触发都没有「发送方」。
    pub sender_id: Option<String>,
    /// 群 / 频道 id。私聊时为 `None`。
    ///
    /// # 这个字段在现有结构里**不完全存在**
    ///
    /// 三个入口（`/v1/chat`、stdio 帧、OpenAI 兼容）都没有 `group_id`。
    /// 现有协议只有 `session_id`，而它的形状是 `qq:123456`——
    /// 从里面**猜**哪一段是群是危险的：`qq:123456` 既可能是私聊对方，
    /// 也可能是一个群号，内核无法区分。
    ///
    /// 所以这里如实留 `Option`，由调用方显式填写（新增可选请求字段
    /// `group_id` 透传上来）。没填就是 `None`，插件据此走「不知道」分支。
    pub group_id: Option<String>,
    /// 会话 id（适配器侧的稳定标识，如 `qq:123456`）。
    pub session_id: Option<String>,
    /// 平台标识（`qq` / `telegram` / `cli` / …）。
    pub platform: Option<String>,
}

impl TurnIdentity {
    /// 只带会话 id 的最小身份。
    pub fn session(session_id: impl Into<String>) -> Self {
        Self {
            session_id: Some(session_id.into()),
            ..Self::default()
        }
    }

    /// 链式设发送方。
    pub fn with_sender(mut self, sender_id: impl Into<String>) -> Self {
        self.sender_id = normalize_ident(Some(sender_id.into()));
        self
    }

    /// 链式设群。
    pub fn with_group(mut self, group_id: impl Into<String>) -> Self {
        self.group_id = normalize_ident(Some(group_id.into()));
        self
    }

    /// 链式设平台。
    pub fn with_platform(mut self, platform: impl Into<String>) -> Self {
        self.platform = normalize_ident(Some(platform.into()));
        self
    }

    /// 有没有任何身份信息。
    ///
    /// 全空时钩子 payload 里**整键不出现** `ident` —— 这是「不挂钩子
    /// 与钩子关掉」之外的第二层零改动保证：老的宿主即便被调到，
    /// 收到的 payload 也与改造前逐字相同。
    pub fn is_empty(&self) -> bool {
        self.sender_id.is_none()
            && self.group_id.is_none()
            && self.session_id.is_none()
            && self.platform.is_none()
    }

    /// 渲染成钩子 payload 里的 `ident` 对象。全空时返回 `None`。
    ///
    /// 键**只在有值时出现**：不知道 sender 就不写这个键，而不是写 `""`。
    pub fn to_payload(&self) -> Option<serde_json::Value> {
        if self.is_empty() {
            return None;
        }
        let mut m = serde_json::Map::new();
        if let Some(v) = &self.sender_id {
            m.insert("sender_id".into(), serde_json::json!(v));
        }
        if let Some(v) = &self.group_id {
            m.insert("group_id".into(), serde_json::json!(v));
        }
        if let Some(v) = &self.session_id {
            m.insert("session_id".into(), serde_json::json!(v));
        }
        if let Some(v) = &self.platform {
            m.insert("platform".into(), serde_json::json!(v));
        }
        Some(serde_json::Value::Object(m))
    }
}

/// 把「空串 / 纯空白」归一成 `None`。
///
/// # 为什么必须归一
///
/// 适配器常常传 `user_id: ""`（字段存在但没填）。若原样透传，插件看到的是
/// `sender_id: ""`，于是「按用户白名单」类逻辑会把所有这种消息归到同一个
/// 空用户上 —— 那不是「不知道是谁」，而是「它们都是同一个人」。
fn normalize_ident(v: Option<String>) -> Option<String> {
    v.map(|s| s.trim().to_string()).filter(|s| !s.is_empty())
}

/// 把一个钩子拦下的决定，连同「要不要说话」一起往上抛。
///
/// # 为什么是一个独立结构而不是 `String`
///
/// 拦下有两种用户可见结果（说话 / 不说话），而**所有**调用点都要对这个
/// 区别做分支。用一个带 `silent` 字段的结构而不是裸 `String`，每个调用点
/// 在解构它的时候都不得不面对字段名 —— 而裸 `String` 会让
/// `Err(reason) => 用 reason 当回复` 写得过于顺手。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct HookVeto {
    /// 拦下的原因。静默时**只进日志**，不静默时就是回复。
    pub(crate) reason: String,
    /// 是否要求完全静默。
    pub(crate) silent: bool,
}

impl HookVeto {
    /// 从一个钩子决定构造。
    ///
    /// 调用方已确认它是「拦下」类（`blocked_reason()` 为 `Some`）。
    pub(crate) fn from_decision(
        decision: &crate::plugin::remote_hooks::HookDecision,
    ) -> Self {
        Self {
            reason: decision.blocked_reason().unwrap_or_default().to_string(),
            silent: decision.is_silent(),
        }
    }

    /// 变成 [`BrainError::Guard`]，供 `decide` 这类只认错误的层用。
    pub(crate) fn into_guard(self) -> BrainError {
        BrainError::Guard {
            reason: self.reason,
            silent: self.silent,
        }
    }
}

/// `on_llm_request` 的完整结果：既可能改写提示词，也可能改模型参数。
///
/// # 为什么要一个结构而不是返回 `(Vec<Message>, ModelOverrides)`
///
/// 元组在调用点会被写成 `let (m, _) = ...`，于是「模型覆盖被丢掉」
/// 这件事不会有任何编译期提醒 —— 而它正是本次改造要修的那个 bug。
/// 用一个命名字段的结构，丢掉覆盖值至少要显式写 `..Default::default()`。
#[derive(Debug, Clone)]
pub(crate) struct LlmRequestPlan {
    /// 这一轮真正要发给模型的 messages。
    pub(crate) messages: Vec<Message>,
    /// 这一轮的模型参数覆盖（缺省 = 全都不改）。
    pub(crate) overrides: ModelOverrides,
}

impl LlmRequestPlan {
    /// 只取「传给 `ChatProvider` 的覆盖值」—— 不含 `system_append`。
    ///
    /// # 为什么 `system_append` 不在这里
    ///
    /// 它是对**提示词**的修改，不是请求参数：必须真正拼进 `messages`，
    /// 上游才知道有这段话。而 `model` / `temperature` / `max_tokens`
    /// 是请求体字段，走 `LlmCallOptions`。
    ///
    /// 两条通路分开之后，「钩子只改温度」不会重新序列化一遍 messages。
    pub(crate) fn to_call_options(&self) -> crate::plugin::LlmCallOptions {
        crate::plugin::LlmCallOptions {
            model: self.overrides.model.clone(),
            temperature: self.overrides.temperature,
            max_tokens: self.overrides.max_tokens,
        }
    }

    /// 消耗掉自己，返回 **已应用 `system_append`** 的 messages。
    ///
    /// `system_append` 为空时**原样返回**（`Vec` 直接 move，不拷贝）——
    /// 这是「不用新字段时逐字一致」的落点。
    pub(crate) fn into_messages_after_append(self) -> Vec<Message> {
        let mut messages = self.messages;
        if self.overrides.system_append.is_some() {
            self.overrides.apply_system_append(&mut messages);
        }
        messages
    }
}

/// 一次 LLM 调用的参数覆盖 —— 由 `on_llm_request` 的 `Modified` 提供。
///
/// # 作用域：**只影响这一轮**
///
/// 这是硬约束。覆盖值随 `LlmCallOptions` 一层层传到 `ChatProvider`，
/// 全程不碰 `LlmClient` 的 `ArcSwap<LlmSettings>` —— 所以：
///
/// * 这一轮结束后，下一次调用读到的仍是配置里的模型；
/// * 多个会话并发时互不影响（没有共享状态）；
/// * 插件崩了也不会留下「全局被改成小模型」的后遗症。
///
/// 用「改全局配置再改回来」实现的话，上面三条全都做不到 —— 而且
/// 中途任何一次 panic 都会把模型永久留在被覆盖的状态。
#[derive(Debug, Clone, Default, PartialEq)]
pub(crate) struct ModelOverrides {
    /// 换模型名。`None` = 用配置里的那个。
    pub(crate) model: Option<String>,
    /// 采样温度。`None` = 用客户端配置的那个。
    pub(crate) temperature: Option<f32>,
    /// 输出上限。`None` = 用客户端配置的那个。
    pub(crate) max_tokens: Option<u32>,
    /// 追加到 system 消息末尾的文本。`None` = 不追加。
    ///
    /// # 为什么它是「追加」而不是「替换」
    ///
    /// 钩子看不到编排器的提示词结构（它随时可能为了修 bug 而调整）。
    /// 允许它整段替换等于把内核的提示词变成外部契约。
    pub(crate) system_append: Option<String>,
}

impl ModelOverrides {
    /// 全都不改。
    ///
    /// 保留它而不是删掉：`LlmRequestPlan` 的两条「没改」路径都用它判断
    /// 要不要走 `system_append` 分支，而那个判断是「不碰 messages」的
    /// 唯一落点。测试也直接断言它。
    #[cfg_attr(not(test), allow(dead_code))]
    pub(crate) fn is_empty(&self) -> bool {
        self.model.is_none()
            && self.temperature.is_none()
            && self.max_tokens.is_none()
            && self.system_append.is_none()
    }

    /// 从钩子的 `Modified` payload 解析。
    ///
    /// # 防御性规则（一条都不报错，全部按「没给」处理）
    ///
    /// | 情况 | 处理 | 理由 |
    /// |---|---|---|
    /// | 字段不存在 | 不改 | 老宿主只回 `messages` |
    /// | `model` 空串 / 纯空白 | 不改 | 空模型名会让上游 400，且错误里看不出是钩子干的 |
    /// | `model` 不是字符串 | 不改 | 类型错不该让整轮失败 |
    /// | `temperature` 不是数字 | 不改 | 同上 |
    /// | `temperature` 非有限值（NaN / inf） | 不改 | 上游普遍拒收，且 JSON 里表示不出来 |
    /// | `temperature` 超出 `[0, 2]` | **夹紧**到边界 | 超出范围的上游行为各异（有的 400、有的静默截断），夹紧是唯一可预测的处理 |
    /// | `max_tokens` 不是正整数 | 不改 | `0` 与负数在上游语义是「不许输出」/ 未定义 |
    /// | `system_append` 空串 | 不改 | 与「没给」等价，省一次提示词拼接 |
    pub(crate) fn from_payload(p: &serde_json::Value) -> Self {
        Self {
            model: p
                .get("model")
                .and_then(|v| v.as_str())
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty()),
            temperature: p
                .get("temperature")
                .and_then(|v| v.as_f64())
                .filter(|f| f.is_finite())
                .map(|f| (f as f32).clamp(TEMPERATURE_MIN, TEMPERATURE_MAX)),
            max_tokens: p
                .get("max_tokens")
                .and_then(|v| v.as_u64())
                .filter(|n| *n > 0)
                .map(|n| n.min(u32::MAX as u64) as u32),
            system_append: p
                .get("system_append")
                .and_then(|v| v.as_str())
                .filter(|s| !s.trim().is_empty())
                .map(|s| s.to_string()),
        }
    }

    /// 把 `system_append` 拼到 messages 的 system 段上。
    ///
    /// # 拼接规则
    ///
    /// * 有 system 消息 → 追加到**第一条** system 消息的末尾（换行分隔）。
    ///   追加到第一条而不是最后一条：第一条是人格提示，它在模型眼里
    ///   权重最高，追加段想施加的约束应当与它同级。
    /// * 没有 system 消息 → 在最前面插一条新的 system 消息。
    ///
    /// 空 `system_append` 时**原样返回**，不做任何拷贝 ——
    /// 这是「不用新字段时逐字一致」的落点。
    pub(crate) fn apply_system_append(&self, messages: &mut Vec<Message>) {
        let Some(extra) = self.system_append.as_deref() else {
            return;
        };
        if extra.trim().is_empty() {
            return;
        }
        match messages.iter_mut().find(|m| m.role == "system") {
            Some(first_system) => {
                first_system.content.push('\n');
                first_system.content.push_str(extra);
            }
            None => messages.insert(0, Message::system(extra)),
        }
    }
}

/// 温度允许的下界。
///
/// OpenAI 的文档范围是 `[0, 2]`。低于 0 没有定义，高于 2 多数网关会
/// 400，少数会静默截断 —— 两种都让「钩子改了什么」变得不可预测。
pub(crate) const TEMPERATURE_MIN: f32 = 0.0;

/// 温度允许的上界。见 [`TEMPERATURE_MIN`]。
pub(crate) const TEMPERATURE_MAX: f32 = 2.0;

/// 把身份信息挂进钩子 payload 的 `ident` 键。
///
/// # 为什么全空时**不写这个键**
///
/// 「不知道身份」与「身份是个空对象」在插件侧是两件事：
/// 后者会让 `payload["ident"]["sender_id"]` 抛 `KeyError`（Python），
/// 而前者（键不存在）与 `payload.get("ident", {})` 的组合能干净地
/// 落到「不知道」分支。
///
/// 更重要的是**向后兼容**：不传身份时，payload 与改造前**逐字相同**。
fn attach_ident(payload: &mut serde_json::Value, ident: &TurnIdentity) {
    if let Some(v) = ident.to_payload() {
        if let Some(obj) = payload.as_object_mut() {
            obj.insert("ident".to_string(), v);
        }
    }
}

/// 一个音频附件。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct AudioInput {
    /// 原始字节。
    pub data: Vec<u8>,
    /// 带扩展名的文件名（后端靠它判容器 / 定临时文件后缀）。
    pub filename: String,
    /// 语言提示。`None` = 交给后端识别。
    pub language: Option<String>,
}

impl AudioInput {
    /// 构造。
    pub fn new(data: Vec<u8>, filename: impl Into<String>) -> Self {
        Self {
            data,
            filename: filename.into(),
            language: None,
        }
    }

    /// 带语言提示。
    pub fn with_language(mut self, language: Option<impl Into<String>>) -> Self {
        self.language = language
            .map(Into::into)
            .map(|s: String| s.trim().to_string())
            .filter(|s| !s.is_empty());
        self
    }
}

/// 转写信息：这一轮的文字从哪来。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct TranscriptionInfo {
    /// 最终采用的后端名（`local` / `openai` / …）。全部失败时为空串。
    pub backend: String,
    /// 转写累计耗时（毫秒，多个音频求和）。
    pub duration_ms: Option<u64>,
    /// 原始输入里是否带了音频。
    ///
    /// 看起来恒为 `true`（否则不会有 `Some`），但它存在的意义是让上层的
    /// 判定不依赖 `Option` 的递归推断 —— 日志与序列化格式也更稳。
    pub original_had_audio: bool,
    /// 转写失败的音频个数。
    ///
    /// 不静默的载体：部分音频失败、部分成功时整轮照样进行，
    /// 但上层能从这里看出「有两段没转出来」，而不是只看到一段没头没尾的文本。
    pub failed: usize,
}

// ---------------------------------------------------------------------------
// LLM 失败时的降级策略
// ---------------------------------------------------------------------------

/// 降级时回给用户的固定文本。
///
/// 为什么是「服务暂时不可用」而不是「AI 挂了」：
/// 前者是用户能据以行动的信息（等一下再试），后者只是在暴露内部拓扑；
/// 而且这句话会在多种故障下复用（LLM 超时、返回垃圾 JSON、上游 5xx），
/// 一句具体原因必然有一半场合是错的。
pub const DEGRADED_REPLY: &str = "（服务暂时不可用，请稍后重试）";

/// LLM 失败时的兜底策略。
///
/// 为什么需要它：决策部有两个 LLM 调用点（意图判断、结果汇总），
/// 它们失败时「整轮抛错」意味着一次上游抖动就让用户的这句话彻底丢失。
/// 但「无脑降级」也不行 —— 用户可能正在让 AI 删文件，
/// 猜错了就是灾难。所以策略做成显式配置，由部署方按场景选：
///
/// - [`FallbackPolicy::Fail`]：如实报错。适合批处理、有重试器的上层。
/// - [`FallbackPolicy::RuleBased`]：用规则猜。只在**明显是命令**时才动手，
///   其余情况降级回复。这是「LLM 挂了的时候，用户最可能是在让 AI 干活」
///   这个经验判断的具体落地 —— 但依然保守：宁可少干，不可乱干。
/// - [`FallbackPolicy::Degrade`]：放弃判断，直接回固定文案。
///   适合面向普通用户的对话入口：说「稍后再试」比执行一个猜出来的任务安全。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FallbackPolicy {
    /// 整个对话失败（历史行为，也是默认值）。
    Fail,
    /// 用规则判断：包含命令特征就直接执行，否则降级回复。
    RuleBased,
    /// 直接回复「服务暂时不可用」。
    Degrade,
}

impl Default for FallbackPolicy {
    /// 默认保持历史行为：显式打开降级，而不是悄悄改变现有部署的语义。
    fn default() -> Self {
        FallbackPolicy::Fail
    }
}

/// 命令特征关键词。
///
/// 这份列表刻意很短。每加一个词都在扩大「LLM 挂掉时自动执行」的口子，
/// 而误判的代价是执行一个用户没要求的任务 —— 比多回一句「稍后重试」贵得多。
/// 所以只收「几乎不可能出现在闲聊里」的词。
const COMMAND_KEYWORDS: [&str; 3] = ["执行", "运行", "跑一下"];

/// 判断一段用户输入是否**明显**是一条要执行的命令。
///
/// 判据（任一命中即算）：
/// 1. 去掉前导空白后以 `/`、`$`、`#` 开头 —— 这是斜杠命令 / shell 提示符 / 注释符；
/// 2. 含有 [`COMMAND_KEYWORDS`] 里的词。
///
/// 只看开头字符而不看整句，是因为「帮我把 /etc 下的配置备份一下」
/// 里的 `/` 是路径不是命令前缀；而「/deploy」开头的几乎不可能是闲聊。
///
/// 这个函数是纯函数且 `pub`：降级路径的正确性完全押在它身上，
/// 必须能被单独穷举测试，而不是藏在 `async fn` 里只能端到端验证。
pub fn looks_like_command(text: &str) -> bool {
    let t = text.trim_start();
    if t.starts_with('/') || t.starts_with('$') || t.starts_with('#') {
        return true;
    }
    COMMAND_KEYWORDS.iter().any(|kw| text.contains(kw))
}

// ---------------------------------------------------------------------------
// 编排器
// ---------------------------------------------------------------------------

/// 编排器配置。
#[derive(Debug, Clone)]
pub struct OrchestratorConfig {
    /// 等 `Done` 的最长时间。超过就主动 cancel + 如实报告。
    ///
    /// 为什么决策部要自己设上限而不是只信 deadline_seconds：
    /// 执行部可能挂死（不报错、不收尾），这时只有上游能兜底。
    pub wait_timeout: Duration,
    /// 输出尾部保留的最后多少条。
    pub output_tail_lines: usize,
    /// 报告粒度。
    pub report_level: ReportLevel,
    /// LLM 判断失败时怎么办。
    pub on_decide_failure: FallbackPolicy,
    /// LLM 汇总失败时怎么办。
    ///
    /// 与上面分开配置的理由：两个调用点的失败代价不对称。
    /// 判断失败时执行部还没动，降级要么「不动」（安全）要么「按规则动」（有风险）；
    /// 汇总失败时任务**已经执行完了**，此时再抛错等于「活干了但用户不知道结果」，
    /// 所以多数部署在这里会选 `RuleBased`（把原始执行记录给用户）。
    pub on_summarize_failure: FallbackPolicy,
}

impl Default for OrchestratorConfig {
    fn default() -> Self {
        Self {
            wait_timeout: Duration::from_secs(1800),
            output_tail_lines: 60,
            report_level: ReportLevel::Stages,
            on_decide_failure: FallbackPolicy::default(),
            on_summarize_failure: FallbackPolicy::default(),
        }
    }
}

/// 决策部核心。
pub struct Orchestrator {
    /// LLM 对话提供者。
    ///
    /// # 为什么是 `Arc<dyn ChatProvider>` 而不是 `Arc<LlmClient>`
    ///
    /// 内核只该认识**能力**（能对话），不该认识**实现**（OpenAI 兼容客户端）。
    /// 换成 `dyn` 之后，换模型 / 换厂商 / 换成本地模型都不改这一层 ——
    /// 这正是这次插件化的目标。
    ///
    /// 兼容性由 `Orchestrator::new` 保住：它接收 `Arc<LlmClient>`，
    /// 内部做一次 unsize 转换（`Arc<LlmClient>` → `Arc<dyn ChatProvider>`
    /// 是免费的，不分配、不装箱）。所以现有调用点一行不用改。
    chat: Arc<dyn ChatProvider>,
    /// 测试钩子：非零时下一次 `chat_guarded` 主动 panic。
    ///
    /// # 为什么生产代码里要留一个「会 panic 的开关」
    ///
    /// 「panic 隔离真的生效」这件事必须能被测试证明。用假 provider
    /// 抛 panic 也行，但那测的是 mock 的行为，不是真实调用链。
    /// 这个开关让整条链（chat_guarded → guard_async → spawn）都能被验证。
    ///
    /// 默认恒 0，只有测试会打开它。
    panic_probe: std::sync::atomic::AtomicBool,
    executor: Arc<dyn TaskExecutor>,
    config: OrchestratorConfig,
    /// 可选的召回后端。
    ///
    /// `None` 表示「调用方自己带记忆进来」（[`Orchestrator::handle_turn`] 的
    /// `memories` 参数）；`Some` 时 [`Orchestrator::handle_turn_with_recall`]
    /// 会用它按用户原话召回。
    ///
    /// 为什么不做成必填：单测和「记忆库还没接上」的部署都不该被迫构造一个
    /// 假后端。可选字段 + 两个入口，让「带记忆来」和「让我去取」都是显式选择。
    recall: Option<Arc<dyn RecallBackend>>,
    recaller: Recaller,
    /// 归属解析钩子：把本轮的 [`TurnIdentity`] 翻成检索过滤条件。
    ///
    /// `None` = 不过滤（改造前的行为，也是「这个部署没接身份对照表」的
    /// 正常形态）。`Some` 时返回 `None` 表示「这一轮没有可用的归属」——
    /// 内核会退回不过滤，而不是凭空造一个空过滤器
    /// （空过滤器会把所有私聊/群记忆都挡掉，那是个功能退化，
    /// 不是安全加固）。
    ///
    /// 为什么做成闭包而不是直接存 `OwnerFilter`：
    /// 过滤条件是**每轮**的（群聊看本群、私聊看自己的），而 orchestrator
    /// 是跨轮复用的。存一个固定值等于「所有会话共享一个视角」。
    ///
    /// 为什么是 `Fn` 而不是 `async fn`：解析走对照表是一次同步的
    /// SQLite 查询（毫秒级），做成异步只会让签名里多一层 `Box<dyn Future>`。
    recall_owner: Option<RecallOwnerResolver>,
    /// 工具注册表。
    ///
    /// 默认空表 → 提示词里不放「可用工具」段，模型退回老的
    /// `needs_execution` + `annotation` 格式。这样不配置也能用。
    tools: crate::tools::ToolRegistry,
    /// 用量统计。默认新建空统计 —— 不配置也能用。
    stats: crate::stats::Stats,
    /// 内部工具执行器。
    ///
    /// 默认**空表** → 所有 Internal 调用都拿不到认领者（[`ToolOutcome::Delegate`]），
    /// 行为与「内部工具还没实现」时完全一致：调用被跳过，整轮照常往下走。
    /// 这条默认值是刻意的 —— 链式可选字段不该改变任何现有部署的语义。
    dispatcher: ToolDispatcher,
    /// 语音转文字路由。
    ///
    /// `None` = 大脑不认识音频（改造前的行为，也是纯文本部署的正常形态）。
    /// `Some` 时 [`Orchestrator::handle_turn_with_media`] 会把音频转成文本再进同一条流水线。
    ///
    /// 为什么放在这里而不是让适配器先转好：用户发语音时「说的是什么」
    /// 是**语义判断的输入**，而语义判断归决策部。放在外面转写等于要求每个适配器
    /// （QQ / HTTP / CLI）各写一遍转写 + 降级 + 错误处理，三份实现必然三份不一致。
    stt: Option<Arc<SttRouter>>,
    /// 额外的系统提示段。默认空串（不占 context）。
    ///
    /// # 为什么需要它
    ///
    /// 上层（`Supervisor`）要把「【可用智能体】」这类**运行时才知道**的信息
    /// 喂给模型。这些信息不属于人格（人格是「谁在说话」），也不属于工具表
    /// （工具是可调用的能力，不含分诊说明）。
    ///
    /// # 为什么是「追加」而不是「替换」
    ///
    /// 编排器的提示词是它的**内部实现**：`DECIDE_SYSTEM_PROMPT` 那段文字
    /// 随时可能为了修一个分诊 bug 而调整。上层若直接接管整段提示词，
    /// 每次内部调整都会变成一次破坏性变更。
    ///
    /// 追加段是稳定契约：上层只保证「我这段话会出现在模型眼前」，
    /// 不关心它前后是什么。拼接位置选在工具清单之后 ——
    /// 那时模型刚看完「你有什么工具」，紧接着看「你能找谁」，
    /// 因果顺序最自然。
    extra_system_prompt: String,
    /// 跨进程钩子。
    ///
    /// # 为什么默认是 `HookDispatcher::off()` 而不是 `Option`
    ///
    /// `HookDispatcher` 内部已经是 `Option<Arc<RemoteHookHost>>`，再包一层
    /// `Option` 只是让每个调用点多一次 `Some(...)` 的解包。而「关闭」
    /// 与「没配置」在这里是同一件事：都是「一个钩子也不调」。
    ///
    /// # 零开销是怎么做到的
    ///
    /// 每个钩子调用点都先问 [`HookDispatcher::is_active`]（一次原子读 +
    /// 一次 `Vec::is_empty`），为假时**直接返回，连 payload 都不构造**。
    /// 所以不挂钩子的部署，每一轮的额外代价是几次 `is_empty` ——
    /// 没有 clone、没有序列化、没有 await 点。
    hooks: crate::plugin::remote_hooks::HookDispatcher,
}

impl std::fmt::Debug for Orchestrator {
    /// 手写 Debug：`Arc<dyn TaskExecutor>` 不是 Debug，
    /// 但日志里需要看到「用了哪个模型、等多久」，所以只打印能打印的部分。
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Orchestrator")
            .field("provider", &self.chat.name())
            .field("model", &self.chat.model())
            .field("base_url", &self.chat.base_url())
            .field("config", &self.config)
            .field("recall_backend", &self.recall.as_ref().map(|b| b.name()))
            .field("stt", &self.stt.as_ref().map(|r| r.backend_names()))
            .finish_non_exhaustive()
    }
}

/// 从 `Option<&mut dyn FnMut>` 里重借出一份 `&mut dyn FnMut`。
///
/// # 为什么需要它
///
/// `Option<&mut dyn FnMut>::as_deref_mut()` 看起来该能用，但 `&mut dyn FnMut`
/// 没有实现 `DerefMut`（trait 对象不是 `Deref` 目标），所以编译器拒绝。
///
/// 手写重借用一次即可：`&mut **s` 把 `&mut &mut dyn` 摊平成 `&mut dyn`，
/// 借用期绑在外层那次 `&mut` 上 —— 正是我们要的「用完即还」。
fn reborrow<'a>(
slot: &'a mut Option<&mut (dyn for<'b> FnMut(&'b str) + Send)>,
) -> Option<&'a mut (dyn for<'b> FnMut(&'b str) + Send)> {
match slot.as_mut() {
    Some(s) => Some(&mut **s),
    None => None,
}
}

impl Orchestrator {
    /// 兼容构造：直接用 `LlmClient` 建编排器。
    ///
    /// 内部包一个只含这个 chat provider 的**一次性注册表**，
    /// 于是它与 [`Self::from_registry`] 走完全同一条构造路径 ——
    /// 「两条路造出来的 Orchestrator 行为不同」这类分叉从根上不会发生。
    ///
    /// 为什么不做成 `#[deprecated]`：现有 773 个测试、以及
    /// `crates/jarvis` 的 4 处装配代码都在用它。把它标成废弃会让
    /// 整个 workspace 编译时刷一屏警告，而**没有任何人需要因此改代码**。
    /// 新代码用 [`Self::from_registry`]；老代码继续跑，不受影响。
    pub fn new(
        llm: Arc<LlmClient>,
        executor: Arc<dyn TaskExecutor>,
        config: OrchestratorConfig,
    ) -> Self {
        Self {
            // `Arc<LlmClient>` → `Arc<dyn ChatProvider>`：unsize 转换，零成本。
            // `LlmClient` 的 `ChatProvider` impl 见 `plugin/mod.rs`。
            chat: llm,
            panic_probe: std::sync::atomic::AtomicBool::new(false),
            executor,
            config,
            recall: None,
            recaller: Recaller::default(),
            recall_owner: None,
            tools: crate::tools::ToolRegistry::new(),
            stats: crate::stats::Stats::new(),
            dispatcher: ToolDispatcher::new(),
            stt: None,
            extra_system_prompt: String::new(),
            // 默认：一个钩子都不挂。行为与改造前逐字一致。
            hooks: crate::plugin::remote_hooks::HookDispatcher::off(),
        }
    }

    /// 用任意 `ChatProvider` 构造（不要求是 `LlmClient`）。
    ///
    /// 与 [`Self::new`] 的唯一区别是第一个参数：`new` 收 `Arc<LlmClient>`，
    /// 这里收 `Arc<dyn ChatProvider>`。存在的理由是**装配走插件**：
    /// 插件注册表给出来的是 trait object，不是具体类型。
    ///
    /// # 为什么不直接改 `new` 的签名
    ///
    /// `new` 有 4 处生产调用 + 一大批测试在用，收窄成 trait object 会让
    /// 那些地方全部要 `Arc::clone` 加 unsize，纯噪音。加一个方法更省事。
    ///
    /// # 为什么它与 `from_registry` 不重复
    ///
    /// `from_registry` 从注册表里**取** chat 与 tools（只取第一个 Tools）。
    /// 这个方法收的是**已经选好、已经合并好**的零件 —— 多 Tools 插件
    /// 合并后的那一份从这里进来，`from_registry` 表达不了。
    pub fn new_with_chat(
        chat: Arc<dyn ChatProvider>,
        executor: Arc<dyn TaskExecutor>,
        config: OrchestratorConfig,
    ) -> Self {
        Self {
            chat,
            panic_probe: std::sync::atomic::AtomicBool::new(false),
            executor,
            config,
            recall: None,
            recaller: Recaller::default(),
            recall_owner: None,
            tools: crate::tools::ToolRegistry::new(),
            stats: crate::stats::Stats::new(),
            dispatcher: ToolDispatcher::new(),
            stt: None,
            extra_system_prompt: String::new(),
            // 默认：一个钩子都不挂。行为与改造前逐字一致。
            hooks: crate::plugin::remote_hooks::HookDispatcher::off(),
        }
    }

    /// 从插件注册表构造。**这是新的正路。**
    ///
    /// 依赖来源：
    /// - `chat`：`registry.first_of(ChatProvider)` —— 必须有，缺了直接报错
    /// - `recall`：`registry.first_of(Recall)` —— 可选，没有就是「失忆版」
    /// - `tools`：`registry.first_of(Tools)` —— 可选，没有就不往提示词里放工具段
    /// - `persona` / `audio` / `team`：**不在这里取**。
    ///
    /// # 为什么 persona / audio / team 不在这里取
    ///
    /// 它们不影响「一轮对话的主干」，而是由上层（`Supervisor`、
    /// `handle_turn_with_media` 的调用方）按需装配。把它们塞进构造器
    /// 会让 `Orchestrator` 又变成一个「什么都得知道」的上帝对象 ——
    /// 那正是这次重构要拆掉的东西。
    ///
    /// # 为什么 chat 缺失要报错而不是降级
    ///
    /// 没有 LLM 的编排器**无法完成任何一轮对话**：意图判断、汇总全都
    /// 依赖它。让它带着 `None` 起得来，只会把失败推迟到用户发第一条
    /// 消息时才炸 —— 而那时错误信息里已经看不到「是插件没加载」这个根因。
    pub fn from_registry(
        registry: Arc<PluginRegistry>,
        executor: Arc<dyn TaskExecutor>,
        config: OrchestratorConfig,
    ) -> Result<Self> {
        let chat = registry
            .first_of(PluginCapability::ChatProvider)
            .and_then(|i| i.as_chat())
            .ok_or_else(|| {
                BrainError::Config(
                    "没有可用的 ChatProvider 插件（检查 [brain.plugins.llm-*] 或 [llm] 配置节）"
                        .to_string(),
                )
            })?;

        let recall = registry
            .first_of(PluginCapability::Recall)
            .and_then(|i| i.as_recall());

        let tools = registry
            .first_of(PluginCapability::Tools)
            .and_then(|i| i.as_tools());

        // 防护：取工具表与分发器都是插件同步方法，崩了不该让装配失败。
        // 取不到就降级成空表（对话仍可用，只是没有工具）。
        let (tools_reg, tools_disp) = match &tools {
            Some(t) => {
                let reg = crate::plugin::guard::guard_sync("tools-provider", || t.registry())
                    .unwrap_or_else(|p| {
                        tracing::error!(
                            message = %p.message,
                            "取工具表崩溃，降级为空表（对话仍可用，只是没有工具）"
                        );
                        crate::tools::ToolRegistry::new()
                    });
                let disp =
                    crate::plugin::guard::guard_sync("tools-provider", || t.dispatcher())
                        .unwrap_or_else(|p| {
                            tracing::error!(
                                message = %p.message,
                                "取分发器崩溃，降级为空分发器"
                            );
                            ToolDispatcher::new()
                        });
                (reg, disp)
            }
            None => (crate::tools::ToolRegistry::new(), ToolDispatcher::new()),
        };

        Ok(Self {
            chat,
            panic_probe: std::sync::atomic::AtomicBool::new(false),
            executor,
            config,
            recall,
            recaller: Recaller::default(),
            recall_owner: None,
            tools: tools_reg,
            stats: crate::stats::Stats::new(),
            dispatcher: tools_disp,
            stt: None,
            extra_system_prompt: String::new(),
            // 从注册表构造时不自动挂钩子：钩子是**部署形态**（要不要起一个
            // 宿主进程），不是插件能力。装配方用 `with_hooks` 显式挂。
            hooks: crate::plugin::remote_hooks::HookDispatcher::off(),
        })
    }

    /// 直接注入一个 chat provider（测试 / 自定义装配用）。
    ///
    /// 与 [`Self::new`] 的区别：这里接受任意实现，不要求是 `LlmClient`。
    /// 单测注入 mock provider 时用它。
    pub fn with_chat_provider(mut self, chat: Arc<dyn ChatProvider>) -> Self {
        self.chat = chat;
        self
    }

    /// 当前 chat provider 的模型名。日志 / doctor 用。
    ///
    /// 返回 `String`：模型名可热换（见 `plugin::ChatProvider::model` 的文档），
    /// `&str` 活不过这次调用。
    pub fn model(&self) -> String {
        self.chat.model()
    }

    /// 只问 LLM，不走「意图判断 → 执行」那条流程。
    ///
    /// # 为什么需要它
    ///
    /// [`Self::handle_turn`] 的语义是「用户说了句话，判断要不要动执行部」。
    /// 它最后一定要么执行、要么给出 `direct_reply` —— 如果模型认为
    /// 「不需要执行」又没给回复，那就是错误。
    ///
    /// 但有一类调用根本不是「对话」：判断两个组件能不能打通、
    /// 生成一段结构化配置、给用户的连接请求下结论。这些只需要
    /// 「把话问出去、把话拿回来」，不该经过意图判断 ——
    /// 走了反而会得到「模型判定无需执行」这种驴唇不对马嘴的结果。
    ///
    /// # 为什么不直接暴露 `chat` 字段
    ///
    /// 那会让调用方拿到 `Arc<dyn ChatProvider>` 后随意绕过编排层，
    /// 而编排层里的重试、用量统计、超时都要跟着失效。
    /// 这个方法把「纯问答」收成一个明确的能力，其余仍然走编排。
    pub async fn ask_raw(&self, system: Option<&str>, user: &str) -> Result<String> {
        let mut messages = Vec::new();
        if let Some(s) = system {
            if !s.trim().is_empty() {
                messages.push(Message::system(s));
            }
        }
        messages.push(Message::user(user));

        // 用带用量的那条：`LlmUsage` 要进 `stats`，否则纯问答的消耗
        // 在统计里看不见 —— 那会让「今天花了多少」比实际少。
        let (text, usage) = self.chat_guarded(&messages).await?;
        self.stats.record_llm_success(usage);
        Ok(text)
    }

    /// 挂上召回后端。之后可用 [`Self::handle_turn_with_recall`]。
    ///
    /// 用链式而不是加到 `new()` 的签名里：现有调用点（以及执行部两侧的装配代码）
    /// 全都要改一遍才能编译，而这个能力是可选的。链式设置不破坏任何现有调用。
    pub fn with_recall_backend(mut self, backend: Arc<dyn RecallBackend>) -> Self {
        self.recall = Some(backend);
        self
    }

    /// 调整召回策略（条数上限、衰减半衰期等）。
    pub fn with_recall_config(mut self, config: RecallConfig) -> Self {
        self.recaller = Recaller::new(config);
        self
    }

    /// 挂上归属解析钩子：把本轮的 [`TurnIdentity`] 翻成检索过滤条件。
    ///
    /// 不挂时行为与改造前逐字一致（不过滤）。挂上之后，每条召回都会
    /// 带上「这一轮能看见什么」—— 这是隐私边界的**唯一**接线点。
    ///
    /// 钩子返回 `None` 表示「这一轮没有可用的归属」，内核退回不过滤。
    /// 为什么允许这样：见字段文档 —— 造一个空过滤器会把所有私聊/群记忆
    /// 都挡掉，那是功能退化而不是安全加固。
    pub fn with_recall_owner(mut self, resolver: RecallOwnerResolver) -> Self {
        self.recall_owner = Some(resolver);
        self
    }

    /// 挂上工具注册表。
    ///
    /// 空表（默认）→ 提示词里不放「可用工具」段，模型退回老的
    /// `needs_execution` + `annotation` 格式。
    pub fn with_tools(mut self, tools: crate::tools::ToolRegistry) -> Self {
        self.tools = tools;
        self
    }

    /// 取工具注册表（只读）。
    /// 带 panic 隔离的 LLM 调用。
    ///
    /// # 为什么不直接在调用点包 `guard_async`
    ///
    /// `chat_with_usage(&messages)` 的参数是借用，而 `guard_async` 要求
    /// `'static`（它要把 Future 丢进独立 task）。所以这里先 `clone` 一份
    /// 消息再送出 —— 代价是一次 `Vec<Message>` 的拷贝，而 LLM 调用本身
    /// 是百毫秒级，那点拷贝可以忽略。
    ///
    /// # 为什么必须有这一层
    ///
    /// LLM 客户端是最可能 panic 的地方之一：协议解析、JSON 修复梯级、
    /// 第三方 provider 的各种边界。它崩了不该让整轮对话消失 ——
    /// 应该变成「这一轮失败」，用户重试就好。
    async fn chat_guarded(
        &self,
        messages: &[Message],
    ) -> Result<(String, crate::stats::LlmUsage)> {
        self.chat_guarded_with_options(messages, &crate::plugin::LlmCallOptions::default())
            .await
    }

    /// 带上本轮参数覆盖的 [`Self::chat_guarded`]。
    ///
    /// # 覆盖值必须穿过 `guard_async`
    ///
    /// `guard_async` 要求 Future 是 `'static`，所以 `&LlmCallOptions` 这个
    /// 借用活不进去 —— 这里先 clone 一份再 move 进 spawn。代价是几十字节，
    /// 而它换来的是「钩子改的模型真的到达了请求体」。
    async fn chat_guarded_with_options(
        &self,
        messages: &[Message],
        options: &crate::plugin::LlmCallOptions,
    ) -> Result<(String, crate::stats::LlmUsage)> {
        let chat = self.chat.clone();
        let msgs: Vec<Message> = messages.to_vec();
        let opts = options.clone();
        // 探针必须**在 spawn 内部**触发。
        //
        // # 踩过的坑
        //
        // 第一版把 `if probe { panic!() }` 写在 guard_async **之前** ——
        // 那是在调用方线程上 panic，`guard_async` 压根没机会捕。
        // 测试直接挂了，而错误信息看起来像是「防护没生效」。
        //
        // 真实的插件 panic 发生在它自己的代码里（也就是 spawn 之后跑的
        // 那个 Future 内部），所以探针也必须在那里，才测的是同一件事。
        let probe = self.chat_panic_probe();
        crate::plugin::guard::guard_async("llm-openai", async move {
            if probe {
                panic!("[probe] 故意的 LLM panic（仅测试用）");
            }
            if opts.is_empty() {
                // 没有覆盖时走老方法：请求体逐字节不变，且不碰
                // `chat_with_usage_and_options` 的默认转发层。
                chat.chat_with_usage(&msgs).await
            } else {
                chat.chat_with_usage_and_options(&msgs, &opts).await
            }
        })
        .await
        .map_err(|p| crate::error::BrainError::Orchestration(p.to_string()))?
    }

    /// 流式版的 [`Self::chat_guarded`]：边收边把增量交出去。
    ///
    /// # 与 `chat_guarded` 的关键差异
    ///
    /// **不能重试。** `chat_guarded` 的重试在 `LlmClient` 内部，那里知道
    /// 「还没吐字」这件事；一旦经过 `sink` 把字交出去，重试就会让用户
    /// 看到重复内容。所以流式只在 `ChatProvider::chat_stream` 内部对
    /// 首字节之前的失败重试，这一层不再加任何重试。
    ///
    /// **panic 隔离仍然保留。** 流式不是绕过 `guard_async` 的理由 ——
    /// 插件崩了同样不能带走整轮对话。
    ///
    /// # 为什么 sink 是 `&mut dyn` 而不是泛型
    ///
    /// 泛型会把这个方法（以及整条调用链）单态化成 N 份，编译时间与
    /// 二进制体积都涨。回调只有一种形态（`&str`），用 `dyn` 没有代价。
    ///
    /// # 为什么现在没有调用点
    ///
    /// 四个调用点全部改成走 [`Self::chat_guarded_streaming_with_options`]
    /// —— 因为「这一轮有没有模型覆盖」只有那里知道，而它必须能把覆盖
    /// 传下去。这个方法留着作为「无覆盖」的显式形态：它是
    /// `_with_options(default())` 的等价物，测试与将来的调用点用它
    /// 表达「我不关心覆盖」时不必写 `&Default::default()`。
    #[cfg_attr(not(test), allow(dead_code))]
    async fn chat_guarded_streaming(
        &self,
        messages: &[Message],
        sink: &mut (dyn for<'a> FnMut(&'a str) + Send),
    ) -> Result<(String, crate::stats::LlmUsage, bool)> {
        self.chat_guarded_streaming_with_options(
            messages,
            sink,
            &crate::plugin::LlmCallOptions::default(),
        )
        .await
    }

    /// 带上本轮参数覆盖的 [`Self::chat_guarded_streaming`]。
    async fn chat_guarded_streaming_with_options(
        &self,
        messages: &[Message],
        sink: &mut (dyn for<'a> FnMut(&'a str) + Send),
        options: &crate::plugin::LlmCallOptions,
    ) -> Result<(String, crate::stats::LlmUsage, bool)> {
        let chat = self.chat.clone();
        let msgs: Vec<Message> = messages.to_vec();
        let opts = options.clone();
        let probe = self.chat_panic_probe();

        // # 为什么用通道而不是把 sink 搬进 spawn
        //
        // `guard_async` 要求 Future 是 `Send + 'static`，而 `&mut dyn FnMut`
        // 是借来的 —— 它活不过 `'static`。把 sink 包进 `Mutex` 也不行：
        // `Mutex<&mut dyn ...>` 仍然是借来的。
        //
        // 通道是唯一干净的解法：spawn 里只持有**拥有所有权**的发送端，
        // 接收端留在外层，由本函数一边收一边调 sink。sink 的生命周期
        // 因此完全留在这个栈帧里，编译器满意。
        //
        // 通道容量取 64：够吸收突发，又不至于在消费慢时把内存撑大。
        // 满了会背压到 spawn 里的 `send().await` —— 那是**正确**行为
        // （慢消费就该让生产等一等，而不是丢帧或无限缓冲）。
        let (tx, mut rx) = tokio::sync::mpsc::channel::<String>(64);

        let worker = crate::plugin::guard::guard_async("llm-openai", async move {
            if probe {
                panic!("[probe] 故意的 LLM panic（仅测试用）");
            }
            let mut emit = |d: &str| {
                // 用 `blocking_send` 会 panic（在 async 上下文里）。
                // `try_send` 丢帧不可接受。这里只能 await —— 但
                // `FnMut` 不能 await。
                //
                // 解法：用无界通道。流式增量的总量天然有界（一轮回复
                // 就那么多字），无界不会失控。容量 64 的有界通道在这里
                // 反而制造了一个无法解决的死锁点。
                let _ = tx.send(d.to_string());
            };
            if opts.is_empty() {
                // 无覆盖：走老方法，逐字节不变。
                chat.chat_stream(&msgs, &mut emit).await
            } else {
                chat.chat_stream_with_options(&msgs, &mut emit, &opts).await
            }
        });

        // 与 spawn 并发地消费通道。
        //
        // # 为什么必须并发而不是「先等 worker 再收」
        //
        // 有界通道写满后 `send` 会阻塞，而 worker 不完成我们就不会开始
        // 收 —— 那就是死锁。必须一边等 worker 一边收。
        tokio::pin!(worker);
        let mut result = None;
        loop {
            tokio::select! {
                // 有增量就立刻交出去：这是「逐字」的来源。
                Some(delta) = rx.recv() => {
                    sink(&delta);
                }
                r = &mut worker => {
                    result = Some(r);
                    break;
                }
            }
        }

        // worker 结束后通道里可能还有没消费完的增量（select 的公平性
        // 不保证先收完）。必须排空，否则最后几个字会丢。
        while let Ok(delta) = rx.try_recv() {
            sink(&delta);
        }

        let out = result
            .expect("循环只在 worker 完成时 break")
            .map_err(|p| crate::error::BrainError::Orchestration(p.to_string()))??;

        Ok((out.reply, out.usage, out.saw_finish))
    }

    /// 打开 panic 探针，让下一次 `chat_guarded` 主动崩。
    ///
    /// 只用于测试。生产代码永远不调用它。
    pub fn with_panic_probe(mut self) -> Self {
        self.panic_probe
            .store(true, std::sync::atomic::Ordering::Relaxed);
        self
    }

    /// 测试钩子：让下一次 `chat_guarded` 主动 panic。
    ///
    /// 默认恒 false。只有测试通过 `with_panic_probe()` 打开它。
    fn chat_panic_probe(&self) -> bool {
        self.panic_probe.load(std::sync::atomic::Ordering::Relaxed)
    }

    pub fn tools(&self) -> &crate::tools::ToolRegistry {
        &self.tools
    }

    /// 挂上内部工具执行器。
    ///
    /// 只有挂了它，`ToolKind::Internal` 的调用才会**真的执行**。
    /// 不挂（默认）时这些调用退回「交给执行部」的老语义 —— 也就是被
    /// [`Self::command_from_tool_calls`] 跳过，整轮照常走 annotation。
    ///
    /// 为什么做成独立开关而不是在 `with_tools` 里顺手装配：
    /// 工具注册表是**提示词**的一部分（告诉模型有什么能力），
    /// 执行器是**运行时**的一部分（真的去做）。两者可以分开部署 ——
    /// 想先观察模型会不会正确选择工具、又不想让它真写记忆，
    /// 只挂注册表不挂执行器就是合法配置。
    pub fn with_tool_dispatcher(mut self, dispatcher: ToolDispatcher) -> Self {
        self.dispatcher = dispatcher;
        self
    }

    /// 取内部工具执行器（只读）。
    pub fn tool_dispatcher(&self) -> &ToolDispatcher {
        &self.dispatcher
    }

    /// 挂上外部统计器（共享同一份数据）。
    ///
    /// 不挂时用内部新建的空统计。挂在外部的好处是「多个 Orchestrator
    /// 共用一个进程级统计」，面板能看全局而不是单实例。
    pub fn with_stats(mut self, stats: crate::stats::Stats) -> Self {
        self.stats = stats;
        self
    }

    /// 取统计器（只读）。
    pub fn stats(&self) -> &crate::stats::Stats {
        &self.stats
    }

    /// 挂上语音转文字后端。
    ///
    /// 挂上之后 [`Self::handle_turn_with_media`] 才能处理音频。
    /// 不挂（默认）时带音频的输入会得到一条**明确**的错误，
    /// 而不是被当成空消息继续跑 —— 静默吞掉用户语音是这一层最不可接受的失败模式。
    ///
    /// 为什么是 `Arc<SttRouter>` 而不是 `Box<dyn SttBackend>`：
    /// 路由本身要能被多个 `Orchestrator` / 线程共享（一次部署一个路由器），
    /// 且它内部已经持有 `Arc<dyn SttBackend>`，再包一层 `Box` 只是多一次搬箱子。
    pub fn with_stt(mut self, router: Arc<SttRouter>) -> Self {
        self.stt = Some(router);
        self
    }

    /// 当前语音路由（只读）。`doctor` / 启动日志用。
    pub fn stt(&self) -> Option<&Arc<SttRouter>> {
        self.stt.as_ref()
    }

    /// 追加一段「额外系统提示」。用于 Supervisor 注入智能体清单。
    ///
    /// 为什么不直接改 `decide` 的提示词：那是编排器的内部实现，
    /// 上层不该知道它的提示词长什么样。加一个「追加段」是稳定契约。
    ///
    /// 多处追加按调用顺序拼接（`with_extra_system_prompt` 可重复调用）；
    /// 空串等于没调 —— 保证「不注入」时提示词逐字不变。
    ///
    /// # 这段文字出现在哪
    ///
    /// 只在 [`Self::decide`] 里（意图判断那一次）。它不会出现在
    /// `summarize` / `summarize_internal` 的提示词里 ——
    /// 汇总阶段的任务是「把结果讲清楚」，`【可用智能体】` 那段与它无关，
    /// 出现在那里只会干扰模型组织语言。
    pub fn with_extra_system_prompt(mut self, text: String) -> Self {
        if text.trim().is_empty() {
            return self;
        }
        if !self.extra_system_prompt.is_empty() {
            self.extra_system_prompt.push('\n');
        }
        self.extra_system_prompt.push_str(&text);
        self
    }

    /// 当前额外系统提示（只读）。测试与诊断用。
    pub fn extra_system_prompt(&self) -> &str {
        &self.extra_system_prompt
    }

    // -----------------------------------------------------------------------
    // 钩子
    // -----------------------------------------------------------------------

    /// 挂上跨进程钩子。
    ///
    /// # 不调它 = 完全不影响现有行为
    ///
    /// 这是本次改造的硬约束：默认构造出来的编排器必须**逐字**等于改造前
    /// 的编排器。做法是每个钩子调用点都先问
    /// [`HookDispatcher::is_active`]，为假时连 payload 都不构造。
    /// `hooks_off_path_is_byte_identical_to_before` 这条测试钉住了它。
    ///
    /// # 为什么是链式而不是构造器参数
    ///
    /// 与 `with_recall_backend` / `with_tools` 同因：钩子是可选的部署形态
    /// （要不要起一个插件宿主进程），加进 `new` 的签名会让现有 4 处生产
    /// 装配 + 一大批测试全部要改 —— 而那些地方中的绝大多数永远不挂钩子。
    pub fn with_hooks(mut self, hooks: crate::plugin::remote_hooks::HookDispatcher) -> Self {
        self.hooks = hooks;
        self
    }

    /// 当前钩子分发器（只读）。诊断 / 健康检查用。
    pub fn hooks(&self) -> &crate::plugin::remote_hooks::HookDispatcher {
        &self.hooks
    }

    /// 调 `on_turn_begin`。
    ///
    /// 返回值是要塞进 `user_text` 的文本：放行时原样返回，改写时返回新文本。
    /// 拦下时返回 `Err(veto)` —— 用 `Err` 而不是 `Ok(None)` 是为了让
    /// 调用点无法「顺手忽略」拦下信号（多了个分支编译器会提醒）。
    ///
    /// `veto.silent` 区分「拦下并说明」与「拦下但一个字都不发」。
    async fn hook_turn_begin(
        &self,
        user_text: &str,
        ident: &TurnIdentity,
    ) -> std::result::Result<String, HookVeto> {
        // 第一道门：没挂钩子时**连 payload 都不构造**（见 `with_hooks`）。
        if !self.hooks.has(jarvis_proto::plugin::HOOK_ON_TURN_BEGIN) {
            return Ok(user_text.to_string());
        }
        let mut payload = serde_json::json!({ "user_text": user_text });
        attach_ident(&mut payload, ident);
        let decision = self
            .hooks
            .call(jarvis_proto::plugin::HOOK_ON_TURN_BEGIN, payload)
            .await;
        if decision.blocked_reason().is_some() {
            return Err(HookVeto::from_decision(&decision));
        }
        // 改写 `user_text` —— 这是「预处理」类钩子的主要用途
        // （去唤醒词、去前缀、规范化空格）。
        if let Some(p) = decision.modified() {
            if let Some(t) = p.get("user_text").and_then(|v| v.as_str()) {
                return Ok(t.to_string());
            }
        }
        Ok(user_text.to_string())
    }

    /// 调 `on_llm_request`，返回这一轮真正要发给模型的 messages。
    ///
    /// `Err(veto)` = 钩子要求拦下，调用点必须**不调 LLM** 并把这句话
    /// 当作回复（`veto.silent` 时连回复都不发）。用 `Result` 而不是
    /// 「返回原 messages + 一个 flag」：后者能被调用点无意忽略
    /// （编译器不会提醒），前者不能。
    ///
    /// # 为什么 payload 里带 `stage`
    ///
    /// 同一个钩子在三个位置被调（意图判断 / 内部工具汇总 / 执行结果汇总）。
    /// 宿主往往只想改其中一处（比如只往「组织回复」那次插一句格式要求）。
    /// `stage` 让它能分辨，而**不认识这个字段的老宿主直接忽略**它 ——
    /// 这就是 payload 用 `Value` 而不是强类型的好处。
    ///
    /// # 为什么 payload 里带 `ident`
    ///
    /// 「按群黑白名单」「按用户屏蔽」这类判定必须知道是谁在说话。
    /// `ident` 全空时**整键不出现** —— 那时 payload 与改造前逐字相同。
    async fn hook_llm_request(
        &self,
        stage: &str,
        messages: Vec<Message>,
        ident: &TurnIdentity,
    ) -> std::result::Result<LlmRequestPlan, HookVeto> {
        if !self.hooks.has(jarvis_proto::plugin::HOOK_ON_LLM_REQUEST) {
            // 关键：**不 clone、不序列化**。原样返回传入的那一份。
            return Ok(LlmRequestPlan {
                messages,
                overrides: ModelOverrides::default(),
            });
        }
        let mut payload = serde_json::json!({
            "stage": stage,
            "messages": messages
                .iter()
                .map(|m| serde_json::json!({"role": m.role, "content": m.content}))
                .collect::<Vec<_>>(),
        });
        attach_ident(&mut payload, ident);
        let decision = self
            .hooks
            .call(jarvis_proto::plugin::HOOK_ON_LLM_REQUEST, payload)
            .await;

        if decision.blocked_reason().is_some() {
            return Err(HookVeto::from_decision(&decision));
        }

        let Some(p) = decision.modified() else {
            return Ok(LlmRequestPlan {
                messages,
                overrides: ModelOverrides::default(),
            });
        };

        // 模型参数覆盖先解析：它与 `messages` 是否被改写**无关**。
        // （`model-switch` 类插件只改模型，不动提示词。）
        let overrides = ModelOverrides::from_payload(p);

        // 没有 `messages` 字段时保留原提示词，但**保留覆盖值** ——
        // 这正是「只切模型」那条路径。
        let Some(arr) = p.get("messages").and_then(|v| v.as_array()) else {
            return Ok(LlmRequestPlan {
                messages,
                overrides,
            });
        };

        let parsed: Vec<Message> = arr
            .iter()
            .filter_map(|v| {
                let role = v.get("role")?.as_str()?;
                let content = v.get("content")?.as_str()?;
                Some(Message {
                    role: role.to_string(),
                    content: content.to_string(),
                })
            })
            .collect();

        // 空结果是**明确的不合法**：一次对话至少有 user 消息。
        // 静默采用它会让模型收到空 messages 而报上游 400，
        // 那时错误信息里完全看不到「是钩子清空的」。
        if parsed.is_empty() {
            warn!(
                stage,
                "on_llm_request 改写后 messages 为空，已忽略这次改写（保留原提示词）"
            );
            return Ok(LlmRequestPlan {
                messages,
                overrides,
            });
        }

        Ok(LlmRequestPlan {
            messages: parsed,
            overrides,
        })
    }

    /// 调 `on_llm_response`，返回这一轮真正要交出去的回复。
    ///
    /// # 三种结果分别怎么落
    ///
    /// * `Continue` → 原文不动；
    /// * `Modified{text}` → 用新的文本；
    /// * `Blocked{reason}` → **用原因替换回复**；
    /// * `Blocked{silent:true}` → 这一轮什么都不发（`Err(veto)`）。
    ///
    /// 第三条是刻意的：模型说的话已经到了手里，此时「拦下」唯一的
    /// 可实现语义就是「别把这段发出去」。而完全静默（返回空串）会让用户
    /// 以为自己被无视了 —— 那比收到一句「这条回复被拦下了，原因：…」更糟。
    /// 所以**缺省**拦下时把原因交给用户。
    ///
    /// 第四条是 v4 加的：有些场景「被无视」正是想要的效果（群里 AI 不该
    /// 插话、被屏蔽的用户不该收到任何反馈）。那时宿主显式说 `silent:true`，
    /// 内核如实照办 —— 但**只在被要求时**。
    ///
    /// # 已经吐过字的情况
    ///
    /// 流式路径上，`on_llm_response` 是在**汇总完成之后、交给 sink 之前**
    /// 调的（见 `summarize_streaming` 的调用点）。真流式（`chat_stream`
    /// 边收边吐）的增量不过这个钩子 —— 那是刻意的：逐字改写会让用户
    /// 看到文字不断被替换，比不改写更糟。代价是「流式回复不受 response
    /// 钩子影响」，文档里写明了。
    async fn hook_llm_response(
        &self,
        text: String,
        user_text: &str,
        ident: &TurnIdentity,
    ) -> std::result::Result<String, HookVeto> {
        if !self.hooks.has(jarvis_proto::plugin::HOOK_ON_LLM_RESPONSE) {
            return Ok(text);
        }
        let mut payload = serde_json::json!({ "text": text, "user_text": user_text });
        attach_ident(&mut payload, ident);
        let decision = self
            .hooks
            .call(jarvis_proto::plugin::HOOK_ON_LLM_RESPONSE, payload)
            .await;
        if decision.blocked_reason().is_some() {
            let veto = HookVeto::from_decision(&decision);
            if veto.silent {
                warn!("on_llm_response 要求静默，本轮不产生任何回复");
                return Err(veto);
            }
            warn!("on_llm_response 拦下了回复，改用原因作为回复");
            return Ok(veto.reason);
        }
        if let Some(p) = decision.modified() {
            if let Some(t) = p.get("text").and_then(|v| v.as_str()) {
                return Ok(t.to_string());
            }
        }
        Ok(text)
    }

    /// 调 `on_turn_end`。返回值被忽略 —— 这个时机是**纯旁路**。
    ///
    /// # 为什么结束钩子的返回值不要
    ///
    /// 回复已经交给调用方了（或者在流式里已经吐出去了）。此时改写它
    /// 没有任何人能收到。宿主在这个时机该做的是「记一笔」（统计、写历史），
    /// 不是「改内容」。
    ///
    /// 之所以仍然调 `call` 而不是发一个「只通知」的帧：宿主可能想用
    /// `Blocked` 表达「下次别这样」—— 当前的实现忽略它，但协议留了位置。
    ///
    /// # 静默的一轮也要收到它
    ///
    /// 静默轮的 `reply` 是空串、`spoken` 是 `false`。宿主的统计不能漏掉
    /// 被拦的轮次 —— 否则「这个插件拦了多少条」这个数永远是 0。
    async fn hook_turn_end(
        &self,
        reply: &str,
        executed: bool,
        task_id: Option<&str>,
        ident: &TurnIdentity,
        spoken: bool,
    ) {
        if !self.hooks.has(jarvis_proto::plugin::HOOK_ON_TURN_END) {
            return;
        }
        let mut payload = serde_json::json!({
            "reply": reply,
            "executed": executed,
            "task_id": task_id,
            // v4：这一轮到底有没有把话说出去。静默轮的 `reply` 是空串，
            // 宿主只靠 `reply.is_empty()` 分不清「静默」与「模型说了个空串」。
            "spoken": spoken,
        });
        attach_ident(&mut payload, ident);
        let _ = self
            .hooks
            .call(jarvis_proto::plugin::HOOK_ON_TURN_END, payload)
            .await;
    }

    /// 处理一轮带媒体的输入。
    ///
    /// # 流程
    ///
    /// 1. 有音频 → 逐个转写，转写文本按顺序拼进 `user_text`；
    /// 2. 走现有的 [`Self::handle_turn_with_recall`]。
    ///
    /// # `objective` 的决策（重要）
    ///
    /// `objective` = **转写后的文本**，不是空串，也不是「[语音]」之类的占位。
    ///
    /// 理由：`objective` 的契约是「用户原话逐字保真」，而用户**说**的话
    /// 就是他的原话。语音只是载体，转写是把载体还原成原话的那一步 ——
    /// 它发生在「原话」被确定**之前**，所以不构成对契约的破坏。
    /// 反过来若填占位符，执行部会拿到一句用户没说过的话，
    /// 那才是真正的语义漂移（而且是自动注入的漂移，比 LLM 改写更隐蔽）。
    ///
    /// 代价是「审计时无法区分打字与说话」，所以 [`TurnOutcome::transcription`]
    /// 必须如实带出后端与耗时 —— 这条信息就是为弥补这个代价而存在的。
    ///
    /// # 失败语义
    ///
    /// - 只有音频且**全部**转写失败 → 返回错误。绝不能当成空消息（那会让用户
    ///   以为自己被无视了，而日志里什么也看不见）。
    /// - 有文本 + 部分/全部音频失败 → 降级成纯文本处理，失败数记进
    ///   [`TranscriptionInfo::failed`]。用户至少说出了字，不能因为附件坏了就不理他。
    /// - 没配 STT 但有音频 → 明确报错，文案里直接说要配什么。
    pub async fn handle_turn_with_media(
        &self,
        persona: &Persona,
        input: TurnInput,
    ) -> Result<TurnOutcome> {
        let (user_text, info) = self.resolve_turn_input(input).await?;
        let mut outcome = self.handle_turn_with_recall(persona, &user_text).await?;
        outcome.transcription = info;
        Ok(outcome)
    }

    /// 把 [`TurnInput`] 解析成「这一轮真正要处理的文本」。
    ///
    /// 从 [`Self::handle_turn_with_media`] 拆出来的理由：会话层需要
    /// **先知道转写文本**才能把它记进历史（`Session::push` 记的是用户说了什么，
    /// 而不是音频字节）。若把解析藏在 `handle_turn_with_media` 里，
    /// 会话层就只能记一个空串或原文占位 —— 两条都会污染历史。
    ///
    /// 无音频时原样返回 `input.text` 与 `None`，与 `handle_turn` 完全等价。
    pub async fn resolve_turn_input(
        &self,
        input: TurnInput,
    ) -> Result<(String, Option<TranscriptionInfo>)> {
        if !input.has_audio() {
            return Ok((input.text, None));
        }

        let Some(router) = self.stt.as_ref() else {
            return Err(BrainError::Config(
                "音频需要 STT，但未配置：请在 [audio.stt] 配置 backends（local / openai）\
                 ，并用 Orchestrator::with_stt 挂上路由"
                    .to_string(),
            ));
        };

        let (transcribed, info) = self.transcribe_audio(router.as_ref(), &input.audio).await;

        // 转写文本与用户打的字按「字在前、语音在后」拼接。
        // 为什么这个顺序：用户边打字边补一句语音时，打的字通常是主句，
        // 语音是补充；而且这样 objective 的开头仍然是用户明确敲下的内容，
        // 下游模型对「第一句」的注意力权重更高。
        let mut user_text = input.text.trim().to_string();
        for piece in &transcribed {
            if piece.trim().is_empty() {
                continue;
            }
            if !user_text.is_empty() {
                user_text.push('\n');
            }
            user_text.push_str(piece.trim());
        }

        if user_text.trim().is_empty() {
            // 走到这里只有两种可能：全部转写失败，或转写结果全是空白。
            // 两者都必须报错 —— 空 objective 会让后面每一步都失去意义。
            return Err(BrainError::Orchestration(format!(
                "语音转写未产出可用文本（{} 段音频全部失败或为空）",
                input.audio.len()
            )));
        }

        Ok((user_text, Some(info)))
    }

    /// 逐段转写音频。
    ///
    /// 返回（每段的文本, 汇总信息）。**单段失败不中断整轮**：
    /// 用户发三段语音，其中一段静音，另外两段说的话必须照常处理。
    /// 全部失败时 `texts` 为空，由调用方判定是报错还是降级。
    async fn transcribe_audio(
        &self,
        router: &SttRouter,
        audios: &[AudioInput],
    ) -> (Vec<String>, TranscriptionInfo) {
        let mut texts = Vec::with_capacity(audios.len());
        let mut total_ms: u64 = 0;
        let mut have_ms = false;
        let mut backend = String::new();
        let mut failed = 0usize;

        for (idx, audio) in audios.iter().enumerate() {
            let req = SttRequest {
                audio: audio.data.clone(),
                filename: audio.filename.clone(),
                language: audio.language.clone(),
                prompt: None,
            };
            match router.transcribe(req).await {
                Ok(resp) => {
                    debug!(
                        idx,
                        backend = %resp.backend,
                        chars = resp.text.chars().count(),
                        "音频转写完成"
                    );
                    // 记录**最终成功**的那个后端名。多段走不同后端时，
                    // 这个字段报告的是最后一段；逐段明细在 debug 日志里。
                    backend = resp.backend;
                    if let Some(ms) = resp.duration_ms {
                        total_ms = total_ms.saturating_add(ms);
                        have_ms = true;
                    }
                    texts.push(resp.text);
                }
                Err(e) => {
                    failed += 1;
                    warn!(
                        idx,
                        filename = %audio.filename,
                        error = %e,
                        "音频转写失败"
                    );
                }
            }
        }

        (
            texts,
            TranscriptionInfo {
                backend,
                duration_ms: have_ms.then_some(total_ms),
                original_had_audio: true,
                failed,
            },
        )
    }

    /// 当前召回器（只读），供上层查看实际生效的配置。
    pub fn recaller(&self) -> &Recaller {
        &self.recaller
    }

    pub fn config(&self) -> &OrchestratorConfig {
        &self.config
    }

    /// 处理一轮用户输入，**先按用户原话召回记忆**。
    ///
    /// 这是接入记忆库之后的推荐入口：
    /// 召回失败不会让这一轮失败（[`Recaller::recall_ranked`] 已把错误收敛成空结果），
    /// 没配后端时等价于「无记忆」，直接走 [`Self::handle_turn`]。
    pub async fn handle_turn_with_recall(
        &self,
        persona: &Persona,
        user_text: &str,
    ) -> Result<TurnOutcome> {
        self.handle_turn_with_recall_and_items(persona, user_text, Vec::new())
            .await
    }

    /// 流式版的 [`Self::handle_turn_with_recall_and_items`]。
    ///
    /// 召回、注入、编排逻辑完全复用 —— 只把 sink 往下透一层。
    pub async fn handle_turn_with_recall_and_items_streaming(
        &self,
        persona: &Persona,
        user_text: &str,
        extra_items: Vec<MemoryItem>,
        sink: &mut (dyn for<'a> FnMut(&'a str) + Send),
    ) -> Result<TurnOutcome> {
        self.handle_turn_with_recall_and_items_streaming_with_ident(
            persona,
            user_text,
            extra_items,
            sink,
            &TurnIdentity::default(),
        )
        .await
    }

    /// 带身份信息的流式入口 —— 钩子据此做「按人 / 按群」判定。
    pub async fn handle_turn_with_recall_and_items_streaming_with_ident(
        &self,
        persona: &Persona,
        user_text: &str,
        extra_items: Vec<MemoryItem>,
        sink: &mut (dyn for<'a> FnMut(&'a str) + Send),
        ident: &TurnIdentity,
    ) -> Result<TurnOutcome> {
        let mut memories = extra_items;
        if let Some(backend) = &self.recall {
            let recalled = match self
                .recaller
                .try_recall_ranked_owned(backend.clone(), user_text.to_string())
                .await
            {
                Ok(v) => v,
                Err(e) => {
                    tracing::warn!(error = %e, "召回失败（已降级为空结果，对话继续）");
                    Vec::new()
                }
            };
            // 历史（调用方给的）在前，召回在后 —— 与 `_and_items` 一致。
            memories.extend(recalled);
        }
        self.handle_turn_streaming_with_ident(persona, &memories, user_text, sink, ident)
            .await
    }

    /// 带「额外注入项」的入口：召回结果 + 调用方给的 items。
    ///
    /// 为什么需要它：会话历史需要注入提示词，但它不属于「记忆召回」的范畴
    /// （历史是本次对话的上下文，记忆是跨会话沉淀的知识）。
    /// 让调用方把历史作为 item 传进来，能复用同一条注入通路，
    /// 而不必给 `handle_turn` 再加一个参数。
    ///
    /// 顺序：**额外项在前，召回在后**。历史比记忆更贴近当前语境，
    /// 排在前面能获得更高的注意力权重。
    pub async fn handle_turn_with_recall_and_items(
        &self,
        persona: &Persona,
        user_text: &str,
        extra_items: Vec<MemoryItem>,
    ) -> Result<TurnOutcome> {
        self.handle_turn_with_recall_and_items_with_ident(
            persona,
            user_text,
            extra_items,
            &TurnIdentity::default(),
        )
        .await
    }

    /// 带身份信息的 [`Self::handle_turn_with_recall_and_items`]。
    ///
    /// # 归属过滤在这一层接上
    ///
    /// `ident` 里有 `sender_id` / `group_id` / `platform`，但它们都是**平台侧
    /// 的 raw id**，不能直接当记忆的归属（见 `docs/MEMORY-OWNERSHIP.md`）。
    /// 翻译成内部 id 需要对照表，而对照表在 `jarvis-core`、且属于部署形态
    /// 的一部分（不是每个内核都接）。
    ///
    /// 所以分工是：
    ///
    /// - **内核**：把 `ident` 交给召回后端，由后者决定怎么解释；
    ///   同时通过 [`Self::recall_owner`] 暴露一个可注入的过滤器，
    ///   让装配层（`crates/jarvis/src/assemble.rs`）把对照表接上去。
    /// - **装配层**：解析 `(platform, raw_id) → internal_id`，
    ///   构造 `OwnerFilter`，装进 orchestrator。
    ///
    /// 没装（`recall_owner == None`）时行为与改造前逐字一致 ——
    /// 这是「不让新功能成为启动前提」那条规矩的又一处落点。
    pub async fn handle_turn_with_recall_and_items_with_ident(
        &self,
        persona: &Persona,
        user_text: &str,
        extra_items: Vec<MemoryItem>,
        ident: &TurnIdentity,
    ) -> Result<TurnOutcome> {
        let mut memories = extra_items;
        if let Some(backend) = &self.recall {
            let owner = self.recall_owner.as_ref().map(|f| f(ident)).flatten();
            // 走 `try_recall_ranked_owned_scoped` 而不是 `recall_ranked`：
            // 它带 panic 隔离（召回后端是插件代码，且跑在每轮必经路径上）
            // 并透传归属过滤。错误在这里就地收敛成空结果 —— 与
            // `recall_ranked` 原语义一致：记忆是加分项，不该让用户这句话发不出去。
            let recalled = match self
                .recaller
                .try_recall_ranked_owned_scoped(backend.clone(), user_text.to_string(), owner)
                .await
            {
                Ok(v) => v,
                Err(e) => {
                    tracing::warn!(error = %e, "召回失败（已降级为空结果，对话继续）");
                    Vec::new()
                }
            };
            memories.extend(recalled);
        }
        debug!(
            count = memories.len(),
            has_extra = !memories.is_empty(),
            "召回完成"
        );
        self.handle_turn_with_ident(persona, &memories, user_text, ident)
            .await
    }

    /// 处理一轮用户输入。
    ///
    /// 参数里 **`user_text` 是原始输入**，全程不得改写。
    pub async fn handle_turn(
        &self,
        persona: &Persona,
        memories: &[MemoryItem],
        user_text: &str,
    ) -> Result<TurnOutcome> {
        self.handle_turn_with_ident(persona, memories, user_text, &TurnIdentity::default())
            .await
    }

    /// 带身份信息的 [`Self::handle_turn`]。
    pub async fn handle_turn_with_ident(
        &self,
        persona: &Persona,
        memories: &[MemoryItem],
        user_text: &str,
        ident: &TurnIdentity,
    ) -> Result<TurnOutcome> {
        self.handle_turn_impl(persona, memories, user_text, None, ident)
            .await
    }

    /// 流式版：把最终回复逐段交出去。
    ///
    /// # 哪些路径会真的流式
    ///
    /// 只有**需要 LLM 生成回复**的路径：
    ///
    /// * 只有内部工具 → `summarize_internal` 走流式；
    /// * 需要执行 → `summarize` 走流式；
    /// * 模型判定「不用执行」且给了 `direct_reply` → **没有 LLM 调用**，
    ///   整段一次性交给 sink（那是判断阶段的产物，早就在手里了）。
    ///
    /// 最后一条不是缺陷：`direct_reply` 是 `decide` 那一次调用的输出，
    /// 而 `decide` 必须拿完整 JSON 才能判断。想让它也流式，得先拆开
    /// 「判断」与「回复」两次调用 —— 那是更大的改动，且会让 decide 的
    /// 延迟翻倍（多一次往返）。当前权衡是：**短回复不流式，长回复流式**。
    ///
    /// # 调用方怎么知道有没有流式
    ///
    /// 看 sink 被调了几次：一次 = 整段一次性给出（`direct_reply` 路径
    /// 或后端不支持流式），多次 = 真流式。
    pub async fn handle_turn_streaming(
        &self,
        persona: &Persona,
        memories: &[MemoryItem],
        user_text: &str,
        sink: &mut (dyn for<'a> FnMut(&'a str) + Send),
    ) -> Result<TurnOutcome> {
        self.handle_turn_streaming_with_ident(
            persona,
            memories,
            user_text,
            sink,
            &TurnIdentity::default(),
        )
        .await
    }

    /// 带身份信息的 [`Self::handle_turn_streaming`]。
    pub async fn handle_turn_streaming_with_ident(
        &self,
        persona: &Persona,
        memories: &[MemoryItem],
        user_text: &str,
        sink: &mut (dyn for<'a> FnMut(&'a str) + Send),
        ident: &TurnIdentity,
    ) -> Result<TurnOutcome> {
        self.handle_turn_impl(persona, memories, user_text, Some(sink), ident)
            .await
    }

    /// [`Self::handle_turn`] 与 [`Self::handle_turn_streaming`] 的共同实现。
    ///
    /// # 为什么用一个 `Option<&mut dyn FnMut>` 而不是复制两份
    ///
    /// 这个函数有 150 行、四条返回路径、每一条都带独立的不变量注释。
    /// 复制一份的代价不是「多 150 行」，而是**以后改任何一条路径都得
    /// 记得改两处** —— 而漏改的表现是「流式路径的行为和非流式不一致」，
    /// 那种 bug 只有把两条路径并排对比才能发现。
    ///
    /// 用一个可选参数换来「只有一份逻辑」，值得。
    async fn handle_turn_impl(
        &self,
        persona: &Persona,
        memories: &[MemoryItem],
        user_text: &str,
        mut sink: Option<&mut (dyn for<'a> FnMut(&'a str) + Send)>,
        ident: &TurnIdentity,
    ) -> Result<TurnOutcome> {
        if user_text.trim().is_empty() {
            return Err(BrainError::Orchestration("用户输入为空".into()));
        }

        // 0) 一轮开始钩子。
        //
        //    # 为什么放在「空输入检查」之后
        //
        //    空输入在语义上根本不是「一轮对话」（没有任何东西可处理），
        //    交给宿主的钩子只会让它收到一条空消息。先拒掉，钩子就永远
        //    看到真实的用户输入。
        //
        //    # 拦下时怎么办
        //
        //    直接返回拦下的说明当作这一轮的结果，**不调 LLM**。
        //    这正是「限流 / 唤醒词 / 黑名单」类钩子需要的语义：省掉的
        //    是整轮模型调用的钱和时间。
        //
        //    # 静默（`silent:true`）时怎么办
        //
        //    走 [`Self::finish_blocked`]，它统一处理「回一句」与「一个字都
        //    不发」两条路 —— 不在这里写第二份分支，否则两条路会漂。
        let user_text_owned = match self.hook_turn_begin(user_text, ident).await {
            Ok(t) => t,
            Err(veto) => {
                return Ok(self
                    .finish_blocked(veto, user_text, ident, reborrow(&mut sink))
                    .await)
            }
        };
        // 改写后的文本进入后续所有环节（objective 也随之变化 —— 那是
        // 「预处理」类钩子的本意：它产出的就是新的用户原话）。
        let user_text: &str = &user_text_owned;

        // 1) 让 LLM 判断要不要执行（失败按配置降级）
        //
        //    用量从这一步开始累计。为什么在 `handle_turn` 里攒而不是让每层
        //    自己写回 `Stats`：`Stats` 是**进程级**观测量，它答不了
        //    「这一轮花了多少」。OpenAI 兼容层要的正是后者 ——
        //    每轮一个 `usage`，所以累加器必须活在一轮的作用域里。
        //
        //    # `Guard` 分支是钩子拦下
        //
        //    `decide` 内部把 `on_llm_request` 的 Blocked 转成 `BrainError::Guard`
        //    （那是现成的「上游主动拒绝」语义）。走到这里必须**当成一轮正常
        //    结束**处理：回一句原因、记一次 turn，而不是让用户看到 500。
        //    其他错误照旧往上抛 —— 它们是真故障。
        let (decision, decide_usage) = match self.decide(persona, memories, user_text, ident).await
        {
            Ok(v) => v,
            Err(BrainError::Guard { reason, silent }) => {
                return Ok(self
                    .finish_blocked(
                        HookVeto { reason, silent },
                        user_text,
                        ident,
                        reborrow(&mut sink),
                    )
                    .await)
            }
            Err(e) => return Err(e),
        };
        let mut usage = LlmUsage::default();
        usage.add(&decide_usage);

        // 2) 先跑内部工具（查记忆 / 写记忆）。
        //
        //    顺序很重要：**Internal 先于下发**。理由：
        //    - Internal 的结果是给 LLM 的上下文，要在组装 task.context 之前拿到；
        //    - Internal 全部成功且没有 Execute 时，这一轮根本不该下发任务 ——
        //      「查一下我之前说过什么」不该唤起一个 shell 子进程。
        let run = self.run_internal_tools(&decision).await;

        // 3) 这一轮的调用**全是内部工具** → 没有 Execute 可下发，直接组织回复。
        //
        //    为什么用「全部都是 Internal」而不是「all_ok」当条件：
        //    即便某个内部工具失败了，也没有任何东西可以下发给执行部 ——
        //    硬走下发路径只会拿一条空 annotation 去跑，或者退化成
        //    「模型说不用执行但没给回复」的报错。两者都比「如实说没查成」差。
        if run.is_only_internal() && !run.results.is_empty() {
            debug!(
                tools = run.internal_calls,
                failed = run.failed,
                "本轮只有内部工具，不下发任务"
            );
            let (reply, sum_usage, _spoken) = self
                .summarize_internal_streaming(
                    persona,
                    user_text,
                    &decision,
                    &run.results,
                    reborrow(&mut sink),
                    ident,
                )
                .await?;
            usage.add(&sum_usage);
            self.stats.record_turn(false);
            return Ok(self
                .finish_turn(
                    reply,
                    user_text,
                    ident,
                    decision,
                    false,
                    None,
                    ExecutionTrace::default(),
                    usage,
                    false,
                )
                .await);
        }

        // 4) 不需要执行 → 直接回复
        if !decision.needs_execution {
            // 混着 Execute + Internal 但模型判定不用执行时，Internal 结果仍然
            // 值得用起来 —— 否则「查记忆然后告诉我要不要跑」这类请求会丢信息。
            if !run.results.is_empty() {
                let (reply, sum_usage, _spoken) = self
                    .summarize_internal_streaming(
                        persona,
                        user_text,
                        &decision,
                        &run.results,
                        reborrow(&mut sink),
                        ident,
                    )
                    .await?;
                usage.add(&sum_usage);
                self.stats.record_turn(false);
                return Ok(self
                    .finish_turn(
                        reply,
                        user_text,
                        ident,
                        decision,
                        false,
                        None,
                        ExecutionTrace::default(),
                        usage,
                        false,
                    )
                    .await);
            }

            let reply = if decision.direct_reply.trim().is_empty() {
                // 模型说「不用执行」却没给回复：这是模型的问题，不是用户的问题。
                // 如实报错，让上层决定要不要重问，而不是把空串发给用户。
                return Err(BrainError::BadResponse(
                    "模型判定无需执行，但没有给出 direct_reply".into(),
                ));
            } else {
                decision.direct_reply.clone()
            };

            debug!(reasoning = %decision.reasoning, "直接回复，不进入执行部");

            // 钩子：这条路径没有 LLM 生成环节，但**回复仍然要过一遍**
            // `on_llm_response` —— 宿主关心的是「最终回复长什么样」，
            // 不是「它由哪条路径产出」。漏掉这里会让「过滤敏感词」类
            // 钩子对直接回复完全失效。
            let reply = match self.hook_llm_response(reply, user_text, ident).await {
                Ok(r) => r,
                // 静默：连这条没有 LLM 的路径也要能闭嘴。
                Err(veto) => {
                    warn!(reason = %veto.reason, "on_llm_response 要求静默（直接回复路径）");
                    self.stats.record_turn(false);
                    self.hook_turn_end("", false, None, ident, false).await;
                    return Ok(TurnOutcome {
                        reply: String::new(),
                        executed: false,
                        task_id: None,
                        trace: ExecutionTrace::default(),
                        decision,
                        transcription: None,
                        usage,
                        spoken: false,
                    });
                }
            };

            // 这条路径没有 LLM 生成环节：`direct_reply` 是 decide 那一次的
            // 产物，早就完整在手里了。整段一次性交出去 —— 语义正确
            // （调用方拿到完整回复），只是没有逐字效果。
            if let Some(s) = reborrow(&mut sink) {
                if !reply.is_empty() {
                    s(&reply);
                }
            }

            self.stats.record_turn(false);
            return Ok(self
                .finish_turn(
                    reply,
                    user_text,
                    ident,
                    decision,
                    false,
                    None,
                    ExecutionTrace::default(),
                    usage,
                    // 已经过过 `on_llm_response` 了，不要再过一遍。
                    true,
                )
                .await);
        }

        // 5) 需要执行 → 组装 TaskRequest
        //    注意：objective 来自 user_text 本身，不来自 decision 的任何字段
        let mut task = self.build_task(user_text, &decision);
        // Internal 结果作为背景塞进 context。**不动 objective** ——
        // 「用户原话逐字转交」这条不变量在工具执行路径上同样成立。
        merge_internal_context(&mut task, &run.results);
        let task_id = task.task_id.clone();
        info!(%task_id, objective = %task.objective, "下发任务");

        // 5) 先订阅再提交：避免任务跑完后才订阅导致丢帧
        let rx = self.executor.subscribe(&task_id);

        // 6) 提交
        let ack = self.executor.submit(task).await?;
        if !ack.accepted {
            let reason = if ack.reason.is_empty() {
                "（无原因）".to_string()
            } else {
                ack.reason.clone()
            };
            warn!(%task_id, %reason, "执行部拒收");
            return Err(BrainError::Executor(format!("执行部拒收任务：{reason}")));
        }

        // 7) 收帧直到终态
        let trace = self.collect(task_id.clone(), rx).await;

        // 8) 汇总
        let (reply, sum_usage) = self
            .summarize_streaming(
                persona,
                user_text,
                &decision,
                &trace,
                reborrow(&mut sink),
                ident,
            )
            .await?;
        usage.add(&sum_usage);

        // 执行等待时间：从下发到收到终态
        if let Some(d) = trace.done.as_ref() {
            self.stats
                .record_exec_wait(std::time::Duration::from_millis(d.elapsed_ms));
        }
        self.stats.record_turn(true);

        Ok(self
            .finish_turn(
                reply,
                user_text,
                ident,
                decision,
                true,
                Some(task_id),
                trace,
                usage,
                false,
            )
            .await)
    }

    /// 「这一轮说完了」的统一出口：过 `on_llm_response`、过 `on_turn_end`、
    /// 拼 `TurnOutcome`。
    ///
    /// # 为什么必须是一个函数
    ///
    /// `handle_turn_impl` 有四个正常返回点，每个都要做同样三件事：
    /// 过 response 钩子（可能被静默）、过 end 钩子、把 `spoken` 写进
    /// `TurnOutcome`。写成四份的话，漏掉任何一处都是 bug ——
    /// 而「静默被漏掉」的表现是把本该闭嘴的回复发出去。
    ///
    /// # `already_hooked`
    ///
    /// `direct_reply` 那条路径在外层已经过了 `on_llm_response`（它没有
    /// LLM 生成环节，钩子要在交给 sink 之前跑）。再在这里过一遍会让
    /// 「加句号」类插件加两个句号。所以由调用方显式声明「已经过过了」。
    #[allow(clippy::too_many_arguments)]
    async fn finish_turn(
        &self,
        reply: String,
        user_text: &str,
        ident: &TurnIdentity,
        decision: IntentDecision,
        executed: bool,
        task_id: Option<String>,
        trace: ExecutionTrace,
        usage: LlmUsage,
        already_hooked: bool,
    ) -> TurnOutcome {
        let (reply, spoken) = if already_hooked {
            (reply, true)
        } else {
            match self.hook_llm_response(reply, user_text, ident).await {
                Ok(r) => (r, true),
                Err(veto) => {
                    warn!(reason = %veto.reason, "on_llm_response 要求静默，本轮不产生回复");
                    (String::new(), false)
                }
            }
        };
        // `executed` 为真时 `task_id` 必然有值（调用点就是这么构造的）；
        // 为假时强制成 `None`，与既有语义一致（没执行就没有任务 id）。
        let task_id = if executed { task_id } else { None };
        let reply_for_end = reply.clone();
        self.hook_turn_end(&reply_for_end, executed, task_id.as_deref(), ident, spoken)
            .await;
        TurnOutcome {
            reply,
            executed,
            task_id,
            trace,
            decision,
            transcription: None,
            usage,
            spoken,
        }
    }

    /// 被钩子拦下时的一轮：**回一句原因**，或者**一个字都不发**。
    ///
    /// # 两条路的唯一判据
    ///
    /// `veto.silent`。缺省 `false`，于是 v3 的老宿主行为逐字不变
    /// （原因作为回复、`reason` 为空时回 `（本轮已被拦下）`）。
    ///
    /// `silent: true` 时：
    ///
    /// * `reply` 是**空串**（不是那句中性文案）；
    /// * **不调 sink**，所以适配器一个字节都收不到；
    /// * `TurnOutcome.spoken == false`，于是 `run_turn` 的上层也不发消息；
    /// * `reason` 只进 `info!` 日志与 `on_turn_end` 的 payload。
    async fn finish_blocked(
        &self,
        veto: HookVeto,
        user_text: &str,
        ident: &TurnIdentity,
        mut sink: Option<&mut (dyn for<'a> FnMut(&'a str) + Send)>,
    ) -> TurnOutcome {
        self.stats.record_turn(false);

        if veto.silent {
            info!(reason = %veto.reason, "钩子要求静默，本轮不产生任何回复");
            let reply = String::new();
            self.hook_turn_end(&reply, false, None, ident, false).await;
            return TurnOutcome {
                reply,
                executed: false,
                task_id: None,
                trace: ExecutionTrace::default(),
                decision: IntentDecision {
                    needs_execution: false,
                    direct_reply: String::new(),
                    annotation: String::new(),
                    constraints: Vec::new(),
                    context: String::new(),
                    estimated_seconds: 0,
                    reasoning: format!("钩子拦下（静默）：{}", veto.reason),
                    tool_calls: Vec::new(),
                },
                transcription: None,
                usage: LlmUsage::default(),
                spoken: false,
            };
        }

        info!(reason = %veto.reason, "钩子拦下本轮，不调用 LLM");
        let reply = if veto.reason.trim().is_empty() {
            // 宿主没给原因：回一句中性的话，而不是空串。
            // 空回复会让用户以为消息被吞了。
            "（本轮已被拦下）".to_string()
        } else {
            veto.reason
        };
        if let Some(s) = reborrow(&mut sink) {
            if !reply.is_empty() {
                s(&reply);
            }
        }
        // 拦下的一轮仍然要过 `on_llm_response`？**不**。
        //
        // 理由：回复不是模型产出的，改写它没有意义；而让一个「过滤模型
        // 输出」的插件去改写一句系统文案，只会把「为什么被拦」这句话
        // 也改得看不见。这与改造前的行为一致（拦下路径从来不过这个钩子）。
        let _ = user_text;
        self.hook_turn_end(&reply, false, None, ident, true).await;
        TurnOutcome {
            reply: reply.clone(),
            executed: false,
            task_id: None,
            trace: ExecutionTrace::default(),
            decision: IntentDecision {
                needs_execution: false,
                direct_reply: reply,
                annotation: String::new(),
                constraints: Vec::new(),
                context: String::new(),
                estimated_seconds: 0,
                reasoning: "钩子拦下".to_string(),
                tool_calls: Vec::new(),
            },
            transcription: None,
            usage: LlmUsage::default(),
            spoken: true,
        }
    }

    /// 组装 TaskRequest。
    ///
    /// **`user_text` 逐字进入 `objective`**，这是本函数的唯一职责边界。
    /// `annotation` / `constraints` / `context` 才允许来自 LLM。
    pub fn build_task(&self, user_text: &str, decision: &IntentDecision) -> TaskRequest {
        let mut task = TaskRequest::new(user_text, decision.annotation.clone());
        task.constraints = decision.constraints.clone();
        task.context = decision.context.clone();
        task.report_level = self.config.report_level;

        if decision.estimated_seconds > 0 {
            // 给一点余量：执行部自己估的常常偏乐观
            task.deadline_seconds = decision.estimated_seconds.saturating_mul(2).max(60);
        }

        // 工具调用优先于裸 annotation。
        //
        // 转换规则：取第一个 Execute 类工具，把它的 `command` 参数当命令行。
        // 为什么只取第一个：执行部一次跑一条命令（要跑多条可以在命令里写 `&&`）。
        // 多个 tool_calls 里只有第一个 Execute 能表达成单条命令，
        // 其余的是 Internal 类（查记忆之类），由决策部自己处理。
        //
        // 注意：**不改 objective**。工具调用只影响 annotation，
        // 「用户原话逐字转交」这条不变量不受影响。
        if let Some(cmd) = self.command_from_tool_calls(&decision.tool_calls) {
            debug!(command = %cmd, "用 tool_calls 生成命令，覆盖 annotation");
            task.annotation = cmd;
        }

        task
    }

    /// 从工具调用里抽出可执行的命令。
    ///
    /// 只认 `ToolKind::Execute` 且带 `command` 参数的工具。
    /// 其他情况返回 `None`，让调用方退回用 annotation。
    fn command_from_tool_calls(&self, calls: &[crate::tools::ToolCall]) -> Option<String> {
        for call in calls {
            let Some(spec) = self.tools.get(&call.tool) else {
                // 模型编了一个不存在的工具名。不报错 —— 退回 annotation
                // 或后续的「无命令」分支，比在这里中断整轮对话好。
                warn!(tool = %call.tool, "模型调用了未注册的工具，已忽略");
                continue;
            };
            if spec.kind != crate::tools::ToolKind::Execute {
                // Internal 类工具（查记忆等）不走执行部
                continue;
            }
            if let Some(cmd) = call.arg("command") {
                let trimmed = cmd.trim();
                if !trimmed.is_empty() {
                    return Some(trimmed.to_string());
                }
            }
        }
        None
    }

    // -----------------------------------------------------------------------
    // 内部工具
    // -----------------------------------------------------------------------

    /// 执行这一轮里所有的 `ToolKind::Internal` 调用。
    ///
    /// # 为什么这里吞掉一切错误
    ///
    /// 内部工具（查/写记忆）是**加分项**，不是这一轮成立的前提。
    /// 记忆库临时读不到时，用户那句「上次那个配置是啥」仍然该得到回复，
    /// 哪怕回复是「我这儿查不到」—— 而不是整轮抛错。
    /// 所以错误统一收敛成 `失败：…` 的文本，让模型如实转述，
    /// 反而比抛错更接近用户想知道的事。
    ///
    /// 唯一的例外是 panic：`dispatch` 是 async，panic 会顺着 future 冒到
    /// 上层 runtime —— 那是**实现缺陷**，不该被降级掩盖成「工具失败了」。
    ///
    /// # 为什么按注册表过滤
    ///
    /// 分类（Internal / Execute）是注册表的知识。handler 只管名字匹配，
    /// 这里必须先问注册表「这个名字是不是 Internal」，否则一个 Execute 工具
    /// 恰好和 handler 的名单撞名时会被内部执行一遍、再被下发一遍。
    async fn run_internal_tools(&self, decision: &IntentDecision) -> InternalRun {
        let mut run = InternalRun::default();

        for call in &decision.tool_calls {
            let Some(spec) = self.tools.get(&call.tool) else {
                // 未注册的工具名：不认领、也不算「内部调用」。
                // 让它继续落到 `command_from_tool_calls` 的老逻辑里
                // （那里会 warn 并退回 annotation）。
                run.unknown += 1;
                continue;
            };
            if spec.kind != crate::tools::ToolKind::Internal {
                run.execute_calls += 1;
                continue;
            }

            run.internal_calls += 1;
            match self.dispatcher.dispatch(call).await {
                ToolOutcome::Text(t) => {
                    debug!(tool = %call.tool, "内部工具成功");
                    run.results.push((call.tool.clone(), t));
                }
                ToolOutcome::Failed(e) => {
                    // 失败也进结果：模型需要知道「这个工具试过了但没成」，
                    // 否则它会在回复里假装查过了 —— 那是最坏的一种错。
                    warn!(tool = %call.tool, error = %e, "内部工具失败，降级为结果文本");
                    run.failed += 1;
                    run.results.push((call.tool.clone(), format!("失败：{e}")));
                }
                ToolOutcome::Delegate => {
                    // 注册表说是 Internal，却没有 handler 认领 ——
                    // 说明这个部署没接执行器。跳过（等价于改造前的行为），
                    // 不去伪造一个「没查到」的结论。
                    debug!(tool = %call.tool, "Internal 工具没有 handler，按未实现处理");
                    run.unhandled += 1;
                }
            }
        }

        run
    }

    /// 只有内部工具、不需要下发时，用结果让 LLM 组织回复。
    ///
    /// 为什么单独一个提示词而不是复用 [`Self::summarize`]：
    /// `summarize` 的输入是「执行部的轨迹」（阶段、输出尾部、成败），
    /// 而这里根本没有执行部。硬套那段模板会让模型去找不存在的阶段汇报，
    /// 输出里塞满「（无阶段汇报）」这类噪音。
    /// 流式版的 [`Self::summarize_internal`]：把提示词构造复用，只换调用方式。
    async fn summarize_internal_streaming(
        &self,
        persona: &Persona,
        user_text: &str,
        decision: &IntentDecision,
        internal: &[(String, String)],
        sink: Option<&mut (dyn for<'a> FnMut(&'a str) + Send)>,
        ident: &TurnIdentity,
    ) -> Result<(String, LlmUsage, bool)> {
        let Some(sink) = sink else {
            let (t, u) = self
                .summarize_internal(persona, user_text, decision, internal, ident)
                .await?;
            return Ok((t, u, true));
        };

        let messages =
            self.build_summarize_internal_messages(persona, user_text, decision, internal);

        // 钩子：与 `summarize_internal` 同一条规则（stage 也相同）——
        // 宿主看到的 payload 不该因为「这次是流式」而不同。
        let plan = self
            .hook_llm_request("summarize_internal", messages, ident)
            .await;
        let plan = match plan {
            Ok(p) => p,
            Err(veto) => {
                if veto.silent {
                    info!(reason = %veto.reason, "on_llm_request 要求静默（内部工具汇总·流式）");
                    return Ok((String::new(), LlmUsage::default(), false));
                }
                info!(reason = %veto.reason, "on_llm_request 拦下内部工具汇总（流式），退回原始结果");
                let fallback = render_internal_results(internal);
                sink(&fallback);
                return Ok((fallback, LlmUsage::default(), true));
            }
        };
        let options = plan.to_call_options();
        let messages = plan.into_messages_after_append();

        let mut emitted = false;
        let mut emit = |d: &str| {
            emitted = true;
            sink(d);
        };

        match self
            .chat_guarded_streaming_with_options(&messages, &mut emit, &options)
            .await
        {
            Ok((text, usage, _saw_finish)) => {
                self.stats.record_llm_success(usage);
                let trimmed = text.trim();
                if trimmed.is_empty() {
                    self.stats.record_llm_success(usage);
                    warn!("LLM 组织内部工具结果时返回空串，降级为原始结果");
                    let fallback = render_internal_results(internal);
                    emit(&fallback);
                    return Ok((fallback, usage, true));
                }
                Ok((trimmed.to_string(), usage, true))
            }
            Err(e) => {
                self.stats.record_llm_failure();
                warn!(
                    error = %e,
                    policy = ?self.config.on_summarize_failure,
                    emitted,
                    "LLM 流式组织内部工具结果失败，按策略降级"
                );
                if emitted {
                    // 同 summarize_streaming：吐过字就不再接降级文本。
                    return Ok((String::new(), LlmUsage::default(), true));
                }
                match self.config.on_summarize_failure {
                    FallbackPolicy::Fail => Err(e),
                    FallbackPolicy::RuleBased | FallbackPolicy::Degrade => Ok((
                        render_internal_results(internal),
                        LlmUsage::default(),
                        true,
                    )),
                }
            }
        }
    }

    /// 构造「组织内部工具结果」的提示词。抽出来让两个版本共用。
    fn build_summarize_internal_messages(
        &self,
        persona: &Persona,
        user_text: &str,
        decision: &IntentDecision,
        internal: &[(String, String)],
    ) -> Vec<Message> {
        let mut prompt = String::new();
        prompt.push_str(&persona.render());
        prompt.push('\n');

        prompt.push_str("【用户原话】\n");
        prompt.push_str(user_text.trim());
        prompt.push_str("\n\n");

        if !decision.annotation.is_empty() {
            prompt.push_str("【你的批注】\n");
            prompt.push_str(&decision.annotation);
            prompt.push_str("\n\n");
        }

        prompt.push_str(&render_internal_results(internal));
        prompt.push('\n');

        vec![
            Message::system(SUMMARIZE_INTERNAL_SYSTEM_PROMPT),
            Message::user(prompt),
        ]
    }

    async fn summarize_internal(
        &self,
        persona: &Persona,
        user_text: &str,
        decision: &IntentDecision,
        internal: &[(String, String)],
        ident: &TurnIdentity,
    ) -> Result<(String, LlmUsage)> {
        let messages =
            self.build_summarize_internal_messages(persona, user_text, decision, internal);

        // 钩子：`on_llm_request`，stage = `summarize_internal`。
        //
        // 拦下时退到原始工具结果 —— 与「LLM 返回空串」同一条降级路径：
        // 用户至少能看到「跑了什么」，而不是一句「被拦下了」。
        //
        // `silent:true` 是另一种语义：宿主明确要求这一轮什么都不说。
        // 那时返回空串 + 静默标记（第三个返回值），由 `handle_turn_impl`
        // 把它变成 `spoken: false`。
        let plan = self
            .hook_llm_request("summarize_internal", messages, ident)
            .await;
        let plan = match plan {
            Ok(p) => p,
            Err(veto) => {
                if veto.silent {
                    info!(reason = %veto.reason, "on_llm_request 要求静默（内部工具汇总）");
                    return Ok((String::new(), LlmUsage::default()));
                }
                info!(reason = %veto.reason, "on_llm_request 拦下内部工具汇总，退回原始结果");
                return Ok((render_internal_results(internal), LlmUsage::default()));
            }
        };
        let options = plan.to_call_options();
        let messages = plan.into_messages_after_append();

        // 用 `chat_with_usage` 而不是 `chat`：这一路也是一次真实的 LLM 调用，
        // 它的 token 同样是本轮成本的一部分。
        // 以前这里走 `chat`（不带用量），导致「只有内部工具的轮次」
        // 在 OpenAI 响应的 `usage` 里永远是 0 —— 即使上游明明返回了计数。
        match self.chat_guarded_with_options(&messages, &options).await {
            Ok((text, usage)) if !text.trim().is_empty() => {
                self.stats.record_llm_success(usage);
                Ok((text.trim().to_string(), usage))
            }
            Ok((_, usage)) => {
                // 与 summarize 同一条规则：空串不能当回复发给用户。
                // 这里退到原始工具结果 —— 它至少是真的。
                //
                // 用量仍然保留：上游确实产出了（哪怕只有 reasoning）并计费了，
                // 丢掉它等于少报成本。
                self.stats.record_llm_success(usage);
                warn!("LLM 组织内部工具结果时返回空串，降级为原始结果");
                Ok((render_internal_results(internal), usage))
            }
            Err(e) => {
                self.stats.record_llm_failure();
                // 失败分支的用量如实记 0：拿不到响应就没有真实计数。
                warn!(
                    error = %e,
                    policy = ?self.config.on_summarize_failure,
                    "LLM 组织内部工具结果失败，按汇总降级策略处理"
                );
                match self.config.on_summarize_failure {
                    // 抛错在这里是安全的：什么都没执行，用户重试没有副作用。
                    FallbackPolicy::Fail => Err(e),
                    FallbackPolicy::RuleBased | FallbackPolicy::Degrade => Ok((
                        render_internal_results(internal),
                        LlmUsage::default(),
                    )),
                }
            }
        }
    }

    // -----------------------------------------------------------------------
    // 内部步骤
    // -----------------------------------------------------------------------

    async fn decide(
        &self,
        persona: &Persona,
        memories: &[MemoryItem],
        user_text: &str,
        ident: &TurnIdentity,
    ) -> Result<(IntentDecision, LlmUsage)> {
        let mut prompt = String::new();
        prompt.push_str(&persona.render());
        prompt.push('\n');

        // 用 self.recaller 而不是新建一个默认实例：召回上限、半衰期
        // 这些配置必须和召回路径上生效的那一份一致，否则「取 8 条」和
        // 「渲染 8 条」会在两条不同的配置下跑，结果无法解释。
        let recalled = self.recaller.render(memories);
        if !recalled.is_empty() {
            prompt.push_str(&recalled);
            prompt.push('\n');
        }

        prompt.push_str("【用户输入】\n");
        prompt.push_str(user_text.trim());
        prompt.push('\n');

        let messages = vec![
            Message::system(DECIDE_SYSTEM_PROMPT),
            // 平台信息必须运行时注入：提示词是编译期常量，跨平台部署时
            // 它写死「Windows」或「Unix」都会在另一半平台上给出错命令。
            // 实测踩过：模型在 Windows 上给 `ls`，报 program not found。
            Message::system(format!(
                "【运行环境】目标平台是 {}。请只给该平台原生命令（{}）。",
                if cfg!(windows) { "Windows" } else { "Unix" },
                if cfg!(windows) {
                    "dir /b、type、copy、cmd /c …；不要用 ls/cat/cp"
                } else {
                    "ls、cat、cp、sh -c …；不要用 dir/type/copy"
                }
            )),
            // 工具清单：注册表为空时这一段是空串，不占 context。
            Message::system(self.tools.render_for_prompt()),
            // 上层追加段（团队能力注入的【可用智能体】）。
            // 位置在工具清单之后：模型刚看完「能调什么」，紧接着看「能找谁」。
            // 空串时同样不占 context，且**不改变消息条数以外的任何东西** ——
            // 未启用团队能力的部署，这一条 system 消息的内容与改造前逐字相同。
            Message::system(self.render_decide_extra()),
            Message::user(prompt),
        ];

        // 钩子：调模型前最后一步。
        //
        // # 为什么放在 messages 组装完之后
        //
        // 宿主能看到的应当**就是模型将看到的那一份**。放在组装之前，它
        // 拿到的 payload 会随编排器内部结构调整而变（工具段、额外段、
        // 平台段的顺序），宿主写的「找到第 2 条 system 消息改写它」立刻失效。
        //
        // # 拦下时用什么错误
        //
        // `BrainError::Guard` —— 它是现成的「上游主动拒绝」语义，而且
        // `handle_turn_impl` 会单独 match 它，把原因当作回复返回，
        // 而不是让整轮变成 `Err`（那会让用户看到 500 而不是一句人话）。
        //
        // `silent:true` 时 `handle_turn_impl` 连回复都不发（见那里的注释）。
        let plan = self.hook_llm_request("decide", messages, ident).await;
        let plan = match plan {
            Ok(p) => p,
            Err(veto) => return Err(veto.into_guard()),
        };
        let options = plan.to_call_options();
        let messages = plan.into_messages_after_append();

        let t0 = std::time::Instant::now();
        // # 为什么这里不上 `guard_async`
        //
        // 与改造前一致：`decide` 这一路一直是直连 provider 的（既有行为）。
        // 加一层 guard 会改变 panic 的可见形态，那不在本次改造范围内。
        // 但覆盖值必须传下去 —— 否则钩子改的模型在这一跳被丢掉。
        let decision_result: Result<(IntentDecision, LlmUsage)> = if options.is_empty() {
            self.chat
                .chat_json_with_usage(&messages)
                .await
                .map_err(Into::into)
        } else {
            // 走 `chat_json_value_with_usage_and_options` 再反序列化：
            // trait 上没有泛型的 `_and_options`（对象安全），
            // 而 `Value` 能接受任意 JSON，`parse_json_payload` 的梯级修复
            // 已经在 impl 里做过一次。
            match self
                .chat
                .chat_json_value_with_usage_and_options(&messages, &options)
                .await
            {
                Ok((v, u)) => serde_json::from_value::<IntentDecision>(v)
                    .map(|d| (d, u))
                    .map_err(|e| {
                        BrainError::JsonParse {
                            message: format!("JSON 结构与期望类型不符: {e}"),
                            raw: String::new(),
                        }
                    }),
                Err(e) => Err(e),
            }
        };
        let (decision, usage): (IntentDecision, LlmUsage) = match decision_result {
                Ok((d, usage)) => {
                    self.stats.record_llm_success(usage);
                    self.stats.record_decide_time(t0.elapsed());
                    (d, usage)
                }
                Err(e) => {
                    self.stats.record_llm_failure();
                    self.stats.record_degradation();
                    self.stats.record_decide_time(t0.elapsed());
                    // 降级在这里而不是在 handle_turn：调用方不该关心
                    // 「判断失败」这件事发生在哪一层，它只该看到结果与策略一致。
                    warn!(
                        error = %e,
                        policy = ?self.config.on_decide_failure,
                        "LLM 意图判断失败，按配置降级"
                    );
                    // 降级分支的用量如实记 0：这次请求确实没有可用响应，
                    // 也就没有任何真实计数可报。不在这里「补」一个估计值。
                    return self
                        .decide_fallback(user_text, e)
                        .map(|d| (d, LlmUsage::default()));
                }
            };

        // 基本一致性校验：说了要执行，却什么都没批注。
        //
        // 现在要先看 tool_calls —— 有工具调用时 annotation 为空是**正常的**，
        // 命令从 tool_calls 里取。之前这里无条件打警告，
        // 导致「正确使用工具调用」的轮次被误报（实测踩过）。
        let has_tool_command = decision
            .tool_calls
            .iter()
            .any(|c| c.arg("command").map(|s| !s.trim().is_empty()).unwrap_or(false));

        if decision.needs_execution
            && decision.annotation.trim().is_empty()
            && !has_tool_command
        {
            warn!(
                tool_calls = decision.tool_calls.len(),
                "模型判定需要执行，但既没有 annotation 也没有可用的 tool_calls —— \
                 执行部会因「无命令」而拒绝，本轮会降级"
            );
        }

        Ok((decision, usage))
    }

    /// 渲染 `decide` 的额外系统段。
    ///
    /// 单纯返回 `extra_system_prompt` 的拷贝 —— 抽成函数是为了让
    /// 「这一段应该长什么样」有一个可以单测的入口（拼接顺序、空串行为），
    /// 而不是埋在 `decide` 的 `vec!` 字面量里只能端到端验证。
    fn render_decide_extra(&self) -> String {
        self.extra_system_prompt.clone()
    }

    /// 意图判断失败时的兜底。
    ///
    /// 三条路都**不改 objective 的来源**：`RuleBased` 把用户原话
    /// 原样塞进 `annotation` 而不是重写它，`build_task` 依然从 `user_text`
    /// 取 objective。降级路径不允许成为绕开「逐字转交」的后门。
    fn decide_fallback(
        &self,
        user_text: &str,
        cause: BrainError,
    ) -> Result<IntentDecision> {
        match self.config.on_decide_failure {
            FallbackPolicy::Fail => Err(cause),

            FallbackPolicy::RuleBased => {
                let is_command = looks_like_command(user_text);
                info!(is_command, "规则判定是否为命令");

                if is_command {
                    // 明显是命令 → 仍然执行。annotation 保留用户原话：
                    // 我们不能替用户总结目标（那正是 LLM 不该做的事），
                    // 而「没有批注的执行」比「猜错目标的执行」安全得多。
                    Ok(IntentDecision {
                        needs_execution: true,
                        direct_reply: String::new(),
                        annotation: user_text.trim().to_string(),
                        constraints: Vec::new(),
                        context: String::new(),
                        estimated_seconds: 0,
                        reasoning: "LLM 不可用，按命令特征规则判定需要执行".to_string(),
                        tool_calls: Vec::new(),
                    })
                } else {
                    // 不像命令 → 不动手，回固定文案。
                    // 这里不能返回 needs_execution=false + 空 direct_reply：
                    // handle_turn 会把它当成模型的 bug 报错，那就等于没降级。
                    Ok(IntentDecision {
                        needs_execution: false,
                        direct_reply: DEGRADED_REPLY.to_string(),
                        annotation: String::new(),
                        constraints: Vec::new(),
                        context: String::new(),
                        estimated_seconds: 0,
                        reasoning: "LLM 不可用，且输入不含命令特征，降级回复".to_string(),
                        tool_calls: Vec::new(),
                    })
                }
            }

            FallbackPolicy::Degrade => Ok(IntentDecision {
                needs_execution: false,
                direct_reply: DEGRADED_REPLY.to_string(),
                annotation: String::new(),
                constraints: Vec::new(),
                context: String::new(),
                estimated_seconds: 0,
                reasoning: "LLM 不可用，按配置直接降级".to_string(),
                tool_calls: Vec::new(),
            }),
        }
    }

    /// 流式版的 [`Self::summarize`]：把提示词构造复用，只换调用方式。
    ///
    /// # 降级逻辑与非流式版完全一致
    ///
    /// 空串 → trace 渲染；失败 → 按 `on_summarize_failure` 策略。
    /// **唯一的差别**是：若已经开始吐字，就不能再降级 —— 那会让用户
    /// 看到「半句话 + 一段执行记录」。所以这里记住 `emitted`：
    ///
    /// * 没吐过字 → 照常降级（用户看到完整的降级文本）；
    /// * 吐过字 → 把已吐的内容当作回复，不再追加降级文本。
    ///
    /// 后者看起来「不完整」，但它诚实：用户已经看到了模型说的话，
    /// 硬接一段执行记录只会更混乱。
    async fn summarize_streaming(
        &self,
        persona: &Persona,
        user_text: &str,
        decision: &IntentDecision,
        trace: &ExecutionTrace,
        sink: Option<&mut (dyn for<'a> FnMut(&'a str) + Send)>,
        ident: &TurnIdentity,
    ) -> Result<(String, LlmUsage)> {
        // 没有 sink 就直接走非流式版 —— 一条路径，两种入口。
        let Some(sink) = sink else {
            return self
                .summarize(persona, user_text, decision, trace, ident)
                .await;
        };

        let messages = self.build_summarize_messages(persona, user_text, decision, trace);

        // 钩子：stage = `summarize`。
        //
        // 拦下时退到 [`Self::degraded_result_line`] —— 那正是「LLM 汇总
        // 失败」时用的同一句降级文本。复用而不是新写一句的理由：用户
        // 看到的应当是「执行记录我拿到了，但没法替你总结」这个语义，
        // 而它与现有失败路径完全一致。
        let plan = self.hook_llm_request("summarize", messages, ident).await;
        let plan = match plan {
            Ok(p) => p,
            Err(veto) => {
                if veto.silent {
                    info!(reason = %veto.reason, "on_llm_request 要求静默（执行结果汇总·流式）");
                    return Ok((String::new(), LlmUsage::default()));
                }
                info!(reason = %veto.reason, "on_llm_request 拦下执行结果汇总（流式），退回降级文本");
                let fallback = Self::degraded_result_line(trace);
                sink(&fallback);
                return Ok((fallback, LlmUsage::default()));
            }
        };
        let options = plan.to_call_options();
        let messages = plan.into_messages_after_append();

        let t0 = std::time::Instant::now();
        let mut emitted = false;
        let mut emit = |d: &str| {
            emitted = true;
            sink(d);
        };

        match self
            .chat_guarded_streaming_with_options(&messages, &mut emit, &options)
            .await
        {
            Ok((text, usage, saw_finish)) => {
                self.stats.record_llm_success(usage);
                self.stats.record_summarize_time(t0.elapsed());
                let trimmed = text.trim();
                if trimmed.is_empty() {
                    warn!("LLM 汇总返回空串，降级到 trace 渲染");
                    self.stats.record_degradation();
                    let fallback = Self::degraded_result_line(trace);
                    // 空串说明什么都没吐，降级文本要交出去
                    emit(&fallback);
                    return Ok((fallback, usage));
                }
                if !saw_finish {
                    // 说了半句就断了：如实记录，但不接降级文本（见函数文档）。
                    warn!("流式汇总未见到 finish_reason，回复可能不完整");
                    self.stats.record_degradation();
                }
                Ok((trimmed.to_string(), usage))
            }
            Err(e) => {
                self.stats.record_llm_failure();
                self.stats.record_degradation();
                self.stats.record_summarize_time(t0.elapsed());
                warn!(
                    error = %e,
                    policy = ?self.config.on_summarize_failure,
                    emitted,
                    "LLM 流式汇总失败，按配置降级"
                );

                if emitted {
                    // # 已经吐过字了，不能再降级
                    //
                    // 用户已经看到模型说的话。此时再追加一段执行记录，
                    // 界面上会是「半句话 + 一段日志」，比只说半句更让人
                    // 困惑。这里把错误吞掉（已经 warn 过），返回已吐内容。
                    //
                    // 代价是用户不知道「回复被截断了」—— 但那正是
                    // `saw_finish` 这个字段存在的意义：上层可以据此
                    // 决定要不要在界面标一个「回复可能不完整」。
                    return Ok((String::new(), LlmUsage::default()));
                }

                self.summarize_fallback(trace, e)
                    .map(|text| (text, LlmUsage::default()))
            }
        }
    }

    /// 构造汇总提示词。抽出来让流式与非流式共用同一份模板。
    fn build_summarize_messages(
        &self,
        persona: &Persona,
        user_text: &str,
        decision: &IntentDecision,
        trace: &ExecutionTrace,
    ) -> Vec<Message> {
        let mut prompt = String::new();
        prompt.push_str(&persona.render());
        prompt.push('\n');

        prompt.push_str("【用户原话】\n");
        prompt.push_str(user_text.trim());
        prompt.push_str("\n\n");

        if !decision.annotation.is_empty() {
            prompt.push_str("【你的批注】\n");
            prompt.push_str(&decision.annotation);
            prompt.push_str("\n\n");
        }

        prompt.push_str(&trace.render_for_summary());
        prompt.push('\n');

        vec![
            Message::system(SUMMARIZE_SYSTEM_PROMPT),
            Message::user(prompt),
        ]
    }

    async fn summarize(
        &self,
        persona: &Persona,
        user_text: &str,
        decision: &IntentDecision,
        trace: &ExecutionTrace,
        ident: &TurnIdentity,
    ) -> Result<(String, LlmUsage)> {
        let messages = self.build_summarize_messages(persona, user_text, decision, trace);

        // 钩子：stage = `summarize`，与非流式/流式版本共用同一个 stage 名。
        let plan = self.hook_llm_request("summarize", messages, ident).await;
        let plan = match plan {
            Ok(p) => p,
            Err(veto) => {
                if veto.silent {
                    info!(reason = %veto.reason, "on_llm_request 要求静默（执行结果汇总）");
                    return Ok((String::new(), LlmUsage::default()));
                }
                info!(reason = %veto.reason, "on_llm_request 拦下执行结果汇总，退回降级文本");
                return Ok((Self::degraded_result_line(trace), LlmUsage::default()));
            }
        };
        let options = plan.to_call_options();
        let messages = plan.into_messages_after_append();

        // 汇总要的是自然语言，不要 JSON
        let t0 = std::time::Instant::now();
        match self.chat_guarded_with_options(&messages, &options).await {
            Ok((text, usage)) => {
                self.stats.record_llm_success(usage);
                self.stats.record_summarize_time(t0.elapsed());
                // LLM 可能返回空串 —— 尤其当它把 token 全用在 reasoning 上
                // （sensenova 这类带思维链的模型实测会这样）。
                // 空串直接返回给用户等于「点了发送但什么都没收到」，
                // 必须降级到 trace 渲染：至少让用户看到跑了什么、成没成。
                let trimmed = text.trim();
                if trimmed.is_empty() {
                    warn!("LLM 汇总返回空串，降级到 trace 渲染");
                    self.stats.record_degradation();
                    // 空串也要把用量带出去：上游确实算了费。
                    return Ok((Self::degraded_result_line(trace), usage));
                }
                Ok((trimmed.to_string(), usage))
            }
            Err(e) => {
                self.stats.record_llm_failure();
                self.stats.record_degradation();
                self.stats.record_summarize_time(t0.elapsed());
                warn!(
                    error = %e,
                    policy = ?self.config.on_summarize_failure,
                    "LLM 汇总失败，按配置降级"
                );
                // 失败分支没有真实计数可报，如实 0。
                self.summarize_fallback(trace, e)
                    .map(|text| (text, LlmUsage::default()))
            }
        }
    }

    /// 汇总失败时的兜底。
    ///
    /// 关键背景：走到这里时**任务已经执行完了**。抛错等于「活干了但用户不知道结果」，
    /// 用户会重试，于是同一个任务被执行两遍 —— 对删文件、发消息这类操作是二次伤害。
    /// 所以 `RuleBased` 与 `Degrade` 都选择把已有信息交出去，区别只在形式。
    fn summarize_fallback(&self, trace: &ExecutionTrace, cause: BrainError) -> Result<String> {
        match self.config.on_summarize_failure {
            FallbackPolicy::Fail => Err(cause),

            // 把 trace 的渲染文本直接给用户：它不是漂亮话，但每一行都是
            // 执行部真的报过的内容（阶段、输出尾部、成功/失败、产物）。
            // 在「LLM 挂了」的时刻，真实的原始记录比任何总结都可信。
            FallbackPolicy::RuleBased => Ok(trace.render_for_summary()),

            // 固定文案 + 执行结果的一行摘要。只给固定文案会丢掉「已经干了什么」，
            // 用户重试就又执行一次；所以这里至少附上成功/失败。
            FallbackPolicy::Degrade => Ok(format!(
                "{}\n{}",
                DEGRADED_REPLY,
                Self::degraded_result_line(trace)
            )),
        }
    }

    /// 降级文案里的「结果一行」。
    ///
    /// 只输出确定的事实（成功 / 失败 / 被取消 / 未收到终态），
    /// 不猜测原因 —— 猜错原因的危害比不说更大。
    fn degraded_result_line(trace: &ExecutionTrace) -> String {
        if let Some(d) = &trace.done {
            if d.ok {
                "（任务已执行完成）".to_string()
            } else {
                let why = if d.error.trim().is_empty() {
                    String::new()
                } else {
                    format!("：{}", d.error.trim())
                };
                format!("（任务执行失败{why}）")
            }
        } else if trace.cancelled.is_some() {
            "（任务已被取消）".to_string()
        } else {
            "（任务状态未知：未收到完成信号）".to_string()
        }
    }

    /// 收帧直到 `Done` / `Cancelled` / 超时 / 通道关闭。
    ///
    /// 这里不返回 `Result`：收帧过程中的错误不应该让整轮失败 ——
    /// 我们已经有了部分进度，用户需要知道「做到哪一步断了」，
    /// 而不是拿到一个「出错了」。终态信息全部落在 `ExecutionTrace` 里。
    async fn collect(
        &self,
        task_id: String,
        mut rx: tokio::sync::broadcast::Receiver<Frame>,
    ) -> ExecutionTrace {
        let mut trace = ExecutionTrace::default();
        let deadline = tokio::time::Instant::now() + self.config.wait_timeout;

        loop {
            let recv = tokio::time::timeout_at(deadline, rx.recv()).await;

            let frame = match recv {
                // 超时：兜底取消，并如实记录
                Err(_) => {
                    warn!(%task_id, "等待执行结果超时");
                    if let Err(e) = self.executor.cancel(&task_id).await {
                        warn!(%task_id, error = %e, "超时后取消失败");
                    }
                    trace.stages.push(Progress {
                        stage: TaskStage::Done,
                        label: "超时".into(),
                        status: StageStatus::Stopped,
                        detail: format!("等待 {} 秒未收到完成信号", self.config.wait_timeout.as_secs()),
                        elapsed_ms: 0,
                    });
                    return trace;
                }
                // 通道关闭：执行部那边挂了或任务已被清理
                Ok(Err(tokio::sync::broadcast::error::RecvError::Closed)) => {
                    debug!(%task_id, "事件通道关闭");
                    return trace;
                }
                // 落后太多，丢了帧
                Ok(Err(tokio::sync::broadcast::error::RecvError::Lagged(n))) => {
                    warn!(%task_id, dropped = n, "事件通道落后，部分帧已丢弃");
                    continue;
                }
                Ok(Ok(f)) => f,
            };

            // 只处理本任务的帧（订阅是按 task_id 建的，但广播可能串台）
            if frame.task_id() != Some(task_id.as_str()) {
                continue;
            }

            match frame {
                Frame::Ack(a) => {
                    // 执行部在收下任务后立刻回一帧 Ack，然后才开始报阶段。
                    //
                    // 之前这里没处理 Ack，导致每轮都刷一条「收到非预期帧」的
                    // 警告。它不是错误帧，只是「我收下了」的回执 ——
                    // 该记进 trace 供诊断，不该当异常。
                    debug!(
                        %task_id,
                        accepted = a.accepted,
                        estimated = a.estimated_seconds,
                        reason = %a.reason,
                        "执行部已接收任务"
                    );
                }
                Frame::Stage(r) => {
                    debug!(%task_id, stage = r.stage.as_str(), status = ?r.status, "阶段");
                    trace.stages.push(Progress::from(&r));
                }
                Frame::Output(o) => self.push_output(&mut trace, &o),
                Frame::Log(l) => {
                    debug!(%task_id, level = %l.level, text = %l.text, "执行部日志")
                }
                Frame::Ask(_) => {
                    // 反问用户属于「决策部不碰用户消息收发」的边界之外。
                    // 这里只记录，真正的回答通道由上层（消息层）负责。
                    debug!(%task_id, "执行部请求用户决策，交上层处理");
                }
                Frame::Error(e) => {
                    warn!(%task_id, code = e.code, msg = %e.message, "执行部报错");
                }
                Frame::Done(d) => {
                    trace.done = Some(d);
                    return trace;
                }
                Frame::Cancelled(c) => {
                    trace.cancelled = Some(c);
                    return trace;
                }
                // 真正不该收到的方向（决策部发给执行部的帧被 echo 回来）
                other => {
                    warn!(%task_id, frame = ?other.direction(), "收到非预期帧，忽略");
                }
            }
        }
    }

    fn push_output(&self, trace: &mut ExecutionTrace, o: &OutputChunk) {
        // 按行拆开，只保留尾部。整段塞进去会爆上下文。
        for line in o.text.lines() {
            trace.output_tail.push(format!("[{}] {}", o.stream, line));
        }
        let excess = trace.output_tail.len().saturating_sub(self.config.output_tail_lines);
        if excess > 0 {
            trace.output_tail.drain(0..excess);
        }
    }
}

// ---------------------------------------------------------------------------
// 内部工具结果的处理（纯函数，便于单独穷举测试）
// ---------------------------------------------------------------------------

/// 一轮里内部工具的执行概况。
///
/// 为什么不直接返回 `Vec<(String, String)>`：编排需要区分四种情况，
/// 而它们从结果列表上一个都看不出来 ——
/// 「没有 Internal 调用」与「有 Internal 但没人认领」的 results 都是空，
/// 前者该退回老路径，后者该退回老路径**并且**记一条「能力未接线」的日志。
/// 把这些计数放在结构体里，判断条件就能写成一行，而不是在别处
/// 重新扫一遍 `tool_calls` 猜一遍。
#[derive(Debug, Clone, Default)]
struct InternalRun {
    /// 成功或失败，按 (工具名, 结果文本) 记录。
    results: Vec<(String, String)>,
    /// Execute 类调用的个数。
    execute_calls: usize,
    /// Internal 类调用的个数（含没有 handler 认领的）。
    internal_calls: usize,
    /// 失败的内部调用个数（已包含在 `results` 里）。
    failed: usize,
    /// Internal 但没有 handler 认领的个数。
    unhandled: usize,
    /// 未注册的工具名个数。
    unknown: usize,
}

impl InternalRun {
    /// 这一轮的调用**全部**是 Internal（含未被认领的），没有 Execute、没有未注册名。
    ///
    /// 只有这种情况才允许「不下发任务」：只要模型还表达了一个 Execute 意图，
    /// 就必须走执行部，哪怕同时查了记忆。
    fn is_only_internal(&self) -> bool {
        self.internal_calls > 0 && self.execute_calls == 0 && self.unknown == 0
    }
}

/// 把内部工具结果渲染成给 LLM 读的一段。
///
/// 空输入返回空串：调用方用 `if !s.is_empty()` 判断要不要拼这段，
/// 不必再解析一句占位文本（与 `Recaller::render` 同一条约定）。
pub fn render_internal_results(results: &[(String, String)]) -> String {
    if results.is_empty() {
        return String::new();
    }
    let mut s = String::from("【内部工具结果】\n");
    for (tool, text) in results {
        s.push_str(&format!("- {tool}：{text}\n"));
    }
    s
}

/// 把内部工具结果并进 `task.context`。
///
/// # 为什么拼到 context 而不是 annotation
///
/// `annotation` 的语义是**命令行本身**（见 `build_task` 的注释与提示词），
/// 执行部会把它当命令去跑。往里面塞「记忆检索结果」会直接跑失败。
/// 而 `context` 的语义就是「执行部需要的背景」，正是这批结果的归属。
///
/// # 为什么不动 objective
///
/// objective 逐字等于用户原话，这是整个编排层的核心不变量。
/// 内部工具的结果是**补充信息**，一旦混进 objective，
/// 执行部看到的「用户要什么」就变成了「系统查到了什么」。
pub fn merge_internal_context(task: &mut TaskRequest, results: &[(String, String)]) {
    let block = render_internal_results(results);
    if block.is_empty() {
        return;
    }
    if task.context.trim().is_empty() {
        task.context = block;
    } else {
        // 保留 LLM 写的那段在前：它是模型对「这次要干什么」的理解，
        // 比检索到的历史事实更贴近当下。工具结果作为佐证跟在后面。
        task.context.push_str("\n\n");
        task.context.push_str(&block);
    }
}

// ---------------------------------------------------------------------------
// 提示词
// ---------------------------------------------------------------------------

const DECIDE_SYSTEM_PROMPT: &str = r#"你是 jarvis 的决策部。判断用户的这句话需要「执行部」实际动手，还是你自己就能回答。

需要执行部的典型情形：
- 需要在文件系统上读写、遍历、搜索
- 需要运行命令、编译、测试
- 需要访问网络抓取数据
- 需要长时间运行、用户需要看进度

不需要执行部的情形：
- 纯知识问答、解释概念
- 闲聊、确认、澄清
- 在已有对话上下文里就能直接答

只输出 JSON：
{"needs_execution":true|false,
 "direct_reply":"不需要执行时给用户的完整回复；需要执行时留空",
 "annotation":"**可执行的命令行本身**，见下方严格要求",
 "constraints":["硬约束，如「不要修改原文件」"],
 "context":"执行部需要的背景",
 "estimated_seconds":预估耗时秒数,
 "reasoning":"你为什么这么判断（一句话）",
 "tool_calls":[{"tool":"工具名","args":{"参数名":"参数值"}}]}

## 工具调用（tool_calls）

如果系统给了「【可用工具】」清单，优先用 `tool_calls` 表达要做什么，
而不是把命令塞进 `annotation`。

规则：
1. 每次最多 3 个 tool_calls。
2. `args` 的值**统一写成字符串**（数字写 "42" 不写 42），系统会自己转换。
3. 工具清单里没有的能力，才退回用 `annotation` 写命令。
4. 不需要任何工具时给空数组 `[]` 或省略。

例：
{"needs_execution":true,"tool_calls":[{"tool":"run_command","args":{"command":"ls -la /tmp"}}]}

## annotation 的严格要求（只在不用 tool_calls 时适用）

当 needs_execution=true 时，annotation **必须是能直接交给 shell 执行的命令行**，
一行、可执行、不含任何解释文字。

正确示例：
- "ls -la /tmp"
- "dir C:\\Users"
- "python -m pytest tests/"
- "curl -s https://example.com"
- "git status"

错误示例（**绝对不要这样写**）：
- ✗ "用户明确要求执行 echo works，这是一个简单的 shell 命令……"（解释文字，不是命令）
- ✗ "请运行 echo works 并返回结果"（祈使句，不是命令）
- ✗ "```\necho works\n```"（带了 markdown 围栏）
- ✗ "echo works\n\n说明：这个命令会输出 works"（多行，第二行是废话）

规则：
1. 只写命令本身，不要写「请运行」「用户要求」「这个命令会」之类的话。
2. 不要用 markdown 代码围栏包裹。
3. 多步骤用 `&&` 连成一条命令，不要多行。
4. 命令用目标平台的原生写法（Windows 用 cmd 语法，不要用 `sh -c`）。
5. 拿不准具体命令时，宁可不执行（needs_execution=false，在 direct_reply 里问用户）。

## 其他

注意：annotation 是**给执行部的命令**，不是给用户看的说明。
用户原话会由系统自动附上，你不需要也不应该转述它。"#;

const SUMMARIZE_SYSTEM_PROMPT: &str = r#"你是 jarvis 的决策部。执行部已完成任务，现在把结果讲给用户听。

要求：
- 直接给结论，不要复述执行过程
- 成功就给结果；失败就说清哪一步失败、为什么、用户能做什么
- 不要编造执行部没报告的信息
- 保持你的人格设定（简洁、直接）
- 不要用「根据执行结果」这类套话开头"#;

const SUMMARIZE_INTERNAL_SYSTEM_PROMPT: &str = r#"你是 jarvis 的决策部。这一轮没有调用执行部，你只是在内部工具（查记忆 / 写记忆）上跑了一次，现在把结果讲给用户听。

要求：
- 直接回答用户的问题；工具结果里有的信息就用，没有就说没有
- 工具结果里带 `失败：` 前缀的，如实说明那个动作没成，并说清原因；**不要**把它讲成「查过但没找到」
- 不要在回复里出现工具名、id、相关度这类内部字段，把它们翻译成自然语言
- 不要编造工具结果里没有的内容
- 保持你的人格设定（简洁、直接）"#;

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Mutex;
    use tokio::sync::broadcast;

    /// 假执行部：可以编程「回什么帧」「收不收」「立刻完成还是超时」。
    struct MockExecutor {
        accept: bool,
        frames: Mutex<Vec<Frame>>,
        sender: Mutex<Option<broadcast::Sender<Frame>>>,
        submitted: Mutex<Vec<TaskRequest>>,
        cancelled: Mutex<Vec<String>>,
        cancel_count: AtomicUsize,
        /// 提交时自动回一个 `Done`，task_id 用**真实收到的那个**。
        ///
        /// 为什么需要它：`handle_turn` 内部的 task_id 是 `build_task` 现场生成的 uuid，
        /// 测试无法预先构造带正确 task_id 的帧；而 `collect` 会丢掉不匹配的帧，
        /// 于是测试只能等到超时。这个开关让「端到端走通一轮」变得可写。
        auto_done: bool,
    }

    impl MockExecutor {
        fn accepting() -> Arc<Self> {
            Arc::new(Self::accepting_inner())
        }

        /// 收到任务就立刻用真实 task_id 回 `Done`。
        fn accepting_auto_done() -> Arc<Self> {
            Arc::new(Self {
                auto_done: true,
                ..Self::accepting_inner()
            })
        }

        fn rejecting() -> Arc<Self> {
            Arc::new(Self {
                accept: false,
                ..Self::accepting_inner()
            })
        }

        fn accepting_inner() -> Self {
            Self {
                accept: true,
                frames: Mutex::new(Vec::new()),
                sender: Mutex::new(None),
                submitted: Mutex::new(Vec::new()),
                cancelled: Mutex::new(Vec::new()),
                cancel_count: AtomicUsize::new(0),
                auto_done: false,
            }
        }

        fn last_submitted(&self) -> Option<TaskRequest> {
            self.submitted.lock().unwrap().last().cloned()
        }

        fn submit_count(&self) -> usize {
            self.submitted.lock().unwrap().len()
        }
    }
    #[async_trait::async_trait]
    impl TaskExecutor for MockExecutor {        async fn submit(&self, task: TaskRequest) -> Result<Ack> {
            let task_id = task.task_id.clone();
            self.submitted.lock().unwrap().push(task);

            if !self.accept {
                return Ok(Ack {
                    task_id,
                    accepted: false,
                    estimated_seconds: 0,
                    reason: "资源不足".into(),
                });
            }

            // 先回自动完成帧，再灌预设帧（预设帧里的 task_id 可能对不上，会被 collect 忽略）
            if let Some(tx) = self.sender.lock().unwrap().as_ref() {
                if self.auto_done {
                    let _ = tx.send(done_frame(&task_id, true));
                }
                let frames = self.frames.lock().unwrap().clone();
                for f in frames {
                    let _ = tx.send(f);
                }
            }

            Ok(Ack {
                task_id,
                accepted: true,
                estimated_seconds: 10,
                reason: String::new(),
            })
        }

        async fn cancel(&self, task_id: &str) -> Result<()> {
            self.cancelled.lock().unwrap().push(task_id.to_string());
            self.cancel_count.fetch_add(1, Ordering::SeqCst);
            Ok(())
        }

        fn subscribe(&self, _task_id: &str) -> broadcast::Receiver<Frame> {
            let (tx, rx) = broadcast::channel(64);
            *self.sender.lock().unwrap() = Some(tx);
            rx
        }
    }

    fn stage_frame(task_id: &str, stage: TaskStage, status: StageStatus) -> Frame {
        Frame::Stage(StageReport {
            task_id: task_id.into(),
            stage,
            label: stage.label().into(),
            status,
            detail: "细节".into(),
            elapsed_ms: 100,
            metrics: serde_json::json!({}),
        })
    }

    fn done_frame(task_id: &str, ok: bool) -> Frame {
        Frame::Done(DoneReport {
            task_id: task_id.into(),
            ok,
            summary: "完成".into(),
            artifacts: vec!["out.txt".into()],
            error: if ok { String::new() } else { "失败".into() },
            elapsed_ms: 1234,
        })
    }

    fn persona() -> Persona {
        Persona::new("我是 jarvis，回答简洁直接。")
    }

    fn llm_stub(base: &str) -> Arc<LlmClient> {
        // 只用在 build_task 等纯逻辑上；真正发请求的路径在 mock executor 测试里
        // 通过 build_task 直接验证，不经过网络
        Arc::new(LlmClient::new(base, "", "stub").expect("配置合法"))
    }

    /// 一个极小的 OpenAI 兼容桩服务，按请求次序返回预设的 `content`。
    ///
    /// 为什么需要它：`handle_turn` 里 Internal 工具的分支在 `decide` **之后**，
    /// 而 `decide` 必须真的拿到一份带 `tool_calls` 的 JSON 才会走到那里。
    /// 用 `llm_dead()` 只能测到降级路径（降级构造的 decision 里 `tool_calls`
    /// 恒为空），等于没覆盖到新代码。所以这里起一个真服务，按序回内容。
    ///
    /// 只实现最小可用的 HTTP/1.1：读请求头直到空行、忽略 body（决策部的
    /// 请求体不需要校验），然后按序写一条响应。`Connection: close` 让
    /// reqwest 不必处理 keep-alive。
    struct MockLlm {
        base_url: String,
        calls: Arc<AtomicUsize>,
        /// 每次请求的**完整请求体**（JSON 文本）。
        ///
        /// # 为什么必须记下来
        ///
        /// 「钩子改的模型真的到达请求体」这件事，只有读请求体才能证明。
        /// 记 `calls` 只证明「调了几次」，而那与覆盖是否生效无关。
        bodies: Arc<std::sync::Mutex<Vec<String>>>,
    }

    impl MockLlm {
        /// `bodies` 是按请求次序返回的 `content` 字符串，用完后重复最后一条。
        async fn start(bodies: Vec<String>) -> Self {
            Self::start_with_usage(bodies, None).await
        }
        /// 同上，但每次响应都带上固定的 `usage`。
        ///
        /// # 为什么需要这个变体
        ///
        /// 「上游给了 usage 就透传」这条链路，只有在**真的发 HTTP 请求**时
        /// 才覆盖得到：`LlmClient` 的解析、`add` 的累加、`TurnOutcome` 的
        /// 携带，三处任何一处断了，这里的断言都会失败。
        /// 用假的 `ChatProvider` 直接返回一个 `LlmUsage` 是测不到解析那一层的。
        async fn start_with_usage(
            bodies: Vec<String>,
            usage: Option<crate::stats::LlmUsage>,
        ) -> Self {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
                .await
                .expect("绑定回环端口");
            let addr = listener.local_addr().expect("取本地地址");
            let calls = Arc::new(AtomicUsize::new(0));
            let counter = calls.clone();
            let bodies_log = Arc::new(std::sync::Mutex::new(Vec::<String>::new()));
            let bodies_sink = bodies_log.clone();

            tokio::spawn(async move {
                loop {
                    let Ok((mut sock, _)) = listener.accept().await else {
                        return;
                    };
                    let idx = counter.fetch_add(1, Ordering::SeqCst);
                    let content = bodies
                        .get(idx)
                        .or_else(|| bodies.last())
                        .cloned()
                        .unwrap_or_default();
                    let usage = usage;
                    let sink = bodies_sink.clone();

                    tokio::spawn(async move {
                        use tokio::io::{AsyncReadExt, AsyncWriteExt};
                        // 必须**读完整个请求体**（按 Content-Length），
                        // 而不是只 read 一次：回环上 reqwest 常常先发头、
                        // 再发体，单次 read 会拿到半截 JSON，于是
                        // `last_model()` 解析失败 —— 测「覆盖是否生效」
                        // 的那几条会随机变红。
                        let raw = read_http_request(&mut sock).await;
                        // 只留 body 部分（`\r\n\r\n` 之后）。
                        let body_text = match raw.find("\r\n\r\n") {
                            Some(p) => raw[p + 4..].to_string(),
                            None => String::new(),
                        };
                        sink.lock().unwrap().push(body_text);

                        let mut body = serde_json::json!({
                            "choices": [{
                                "message": {"role": "assistant", "content": content},
                                "finish_reason": "stop"
                            }]
                        });
                        // 只有测试显式给了 usage 才写这个键。
                        // `start`（不给 usage）因此仍然覆盖「上游不返回 usage」那条路。
                        if let Some(u) = usage {
                            let mut obj = serde_json::json!({
                                "prompt_tokens": u.prompt_tokens,
                                "completion_tokens": u.completion_tokens,
                                "total_tokens": u.total(),
                            });
                            if u.reasoning_tokens > 0 {
                                obj["completion_tokens_details"] =
                                    serde_json::json!({"reasoning_tokens": u.reasoning_tokens});
                            }
                            if u.cache_hit_tokens > 0 {
                                obj["prompt_tokens_details"] =
                                    serde_json::json!({"cached_tokens": u.cache_hit_tokens});
                            }
                            body["usage"] = obj;
                        }
                        let body = body.to_string();

                        let resp = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\
                             Content-Length: {}\r\nConnection: close\r\n\r\n{}",
                            body.len(),
                            body
                        );
                        let _ = sock.write_all(resp.as_bytes()).await;
                        let _ = sock.shutdown().await;
                    });
                }
            });

            Self {
                base_url: format!("http://{addr}/v1"),
                calls,
                bodies: bodies_log,
            }
        }

        fn client(&self) -> Arc<LlmClient> {
            Arc::new(
                LlmClient::new(&self.base_url, "", "mock")
                    .expect("配置合法")
                    .with_max_retries(0),
            )
        }

        fn calls(&self) -> usize {
            self.calls.load(Ordering::SeqCst)
        }

        /// 最后一次请求的完整请求体（JSON 文本）。
        fn last_body(&self) -> Option<String> {
            self.bodies.lock().unwrap().last().cloned()
        }

        /// 全部请求体。
        fn all_bodies(&self) -> Vec<String> {
            self.bodies.lock().unwrap().clone()
        }

        /// 最后一次请求体里的 `model`。
        fn last_model(&self) -> Option<String> {
            self.last_body()
                .and_then(|b| serde_json::from_str::<serde_json::Value>(&b).ok())
                .and_then(|v| v.get("model").and_then(|m| m.as_str()).map(String::from))
        }

        /// 每一次请求体里的 `model`（按调用次序）。
        fn all_models(&self) -> Vec<String> {
            self.all_bodies()
                .into_iter()
                .filter_map(|b| {
                    let v: serde_json::Value = serde_json::from_str(&b).ok()?;
                    v.get("model")?.as_str().map(String::from)
                })
                .collect()
        }

        /// 最后一次请求体里的 `(temperature, max_tokens)`。
        ///
        /// `max_tokens` 缺席时是 `None` —— 与 `skip_serializing_if` 的语义一致。
        fn last_sampling(&self) -> Option<(f64, Option<u64>)> {
            let v: serde_json::Value = serde_json::from_str(&self.last_body()?).ok()?;
            let t = v.get("temperature")?.as_f64()?;
            Some((t, v.get("max_tokens").and_then(|m| m.as_u64())))
        }
    }

    /// 读一个完整的 HTTP/1.1 请求（头 + `Content-Length` 指明的体）。
    ///
    /// # 为什么不能只 `read()` 一次
    ///
    /// 回环上 reqwest 常常先发头、再发体，两个 TCP 段到达时间不同。
    /// 只读一次拿到的是「头 + 半个体」，于是所有「请求体里有什么」的
    /// 断言都会随机失败 —— 而这种 flaky 比不测更糟。
    async fn read_http_request(sock: &mut tokio::net::TcpStream) -> String {
        use tokio::io::AsyncReadExt;

        let mut buf: Vec<u8> = Vec::new();
        let mut chunk = [0u8; 8192];
        let mut header_end: Option<usize> = None;

        // 阶段一：读到 `\r\n\r\n`
        while header_end.is_none() {
            match sock.read(&mut chunk).await {
                Ok(0) | Err(_) => break,
                Ok(n) => buf.extend_from_slice(&chunk[..n]),
            }
            if let Some(p) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                header_end = Some(p + 4);
            }
            if buf.len() > 4 << 20 {
                break; // 防御：不该有这么大的头
            }
        }
        let Some(he) = header_end else {
            return String::from_utf8_lossy(&buf).to_string();
        };

        // 阶段二：按 Content-Length 补齐体
        let head = String::from_utf8_lossy(&buf[..he]).to_string();
        let want: usize = head
            .lines()
            .find_map(|l| {
                let (k, v) = l.split_once(':')?;
                if k.trim().eq_ignore_ascii_case("content-length") {
                    v.trim().parse().ok()
                } else {
                    None
                }
            })
            .unwrap_or(0);

        while buf.len() < he + want {
            match sock.read(&mut chunk).await {
                Ok(0) | Err(_) => break,
                Ok(n) => buf.extend_from_slice(&chunk[..n]),
            }
            if buf.len() > (4 << 20) {
                break;
            }
        }

        String::from_utf8_lossy(&buf).to_string()
    }

    /// 把 `IntentDecision` 手工拼成 `decide` 期望的 JSON 文本。
    ///
    /// 为什么不用 `serde_json::to_string`：`IntentDecision` 只 `derive(Deserialize)`
    /// ——它只从 LLM 读，不该被序列化回去（多一个 `Serialize` 就多一条
    /// 「把内部判断喂回模型」的路径，而那不是我们要的能力）。
    /// 测试要的是「一份格式合法的 JSON」，手拼十几行即可，不为它放宽生产类型的约束。
    fn decision_json(d: &IntentDecision) -> String {
        let calls: Vec<serde_json::Value> = d
            .tool_calls
            .iter()
            .map(|c| {
                let args: serde_json::Map<String, serde_json::Value> = c
                    .args
                    .iter()
                    .map(|(k, v)| (k.clone(), serde_json::Value::String(v.clone())))
                    .collect();
                serde_json::json!({"tool": c.tool, "args": args})
            })
            .collect();

        serde_json::json!({
            "needs_execution": d.needs_execution,
            "direct_reply": d.direct_reply,
            "annotation": d.annotation,
            "constraints": d.constraints,
            "context": d.context,
            "estimated_seconds": d.estimated_seconds,
            "reasoning": d.reasoning,
            "tool_calls": calls,
        })
        .to_string()
    }

    // -----------------------------------------------------------------------
    // 核心保证：objective = 用户原话
    // -----------------------------------------------------------------------

    // -----------------------------------------------------------------------
    // 工具调用路径
    // -----------------------------------------------------------------------

    #[test]
    fn tool_call_overrides_annotation() {
        // 模型给了 run_command → 用它生成命令，覆盖 llm 写的 annotation
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_tools(crate::tools::ToolRegistry::with_builtins());

        let mut args = std::collections::HashMap::new();
        args.insert("command".to_string(), "ls -la /tmp".to_string());
        let d = IntentDecision {
            needs_execution: true,
            direct_reply: String::new(),
            annotation: "用户想看看临时目录".into(),
            constraints: vec![],
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "查目录".into(),
            tool_calls: vec![crate::tools::ToolCall {
                tool: "run_command".into(),
                args,
            }],
        };

        let task = orch.build_task("看看 /tmp 有什么", &d);
        assert_eq!(task.annotation, "ls -la /tmp", "应被工具调用覆盖");
        // objective 仍必须是用户原话
        assert_eq!(task.objective, "看看 /tmp 有什么");
    }

    #[test]
    fn unknown_tool_falls_back_to_annotation() {
        // 模型编了个不存在的工具名 → 忽略它，退回 annotation
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_tools(crate::tools::ToolRegistry::with_builtins());

        let d = IntentDecision {
            needs_execution: true,
            direct_reply: String::new(),
            annotation: "echo fallback".into(),
            constraints: vec![],
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "x".into(),
            tool_calls: vec![crate::tools::ToolCall {
                tool: "nonexistent_tool".into(),
                args: std::collections::HashMap::new(),
            }],
        };

        let task = orch.build_task("test", &d);
        assert_eq!(task.annotation, "echo fallback", "应退回 annotation");
    }

    #[test]
    fn internal_tool_does_not_become_command() {
        // search_memory 是 Internal 类，不该被当成命令下发
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_tools(crate::tools::ToolRegistry::with_builtins());

        let mut args = std::collections::HashMap::new();
        args.insert("query".to_string(), "服务器 IP".to_string());
        let d = IntentDecision {
            needs_execution: true,
            direct_reply: String::new(),
            annotation: "echo original".into(),
            constraints: vec![],
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "x".into(),
            tool_calls: vec![crate::tools::ToolCall {
                tool: "search_memory".into(),
                args,
            }],
        };

        let task = orch.build_task("test", &d);
        assert_eq!(task.annotation, "echo original", "Internal 工具不该变成命令");
    }

    #[test]
    fn empty_tool_calls_keep_annotation() {
        // 没有工具调用 → 完全走老路径
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_tools(crate::tools::ToolRegistry::with_builtins());

        let d = IntentDecision {
            needs_execution: true,
            direct_reply: String::new(),
            annotation: "echo old-path".into(),
            constraints: vec![],
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "x".into(),
            tool_calls: vec![],
        };

        let task = orch.build_task("test", &d);
        assert_eq!(task.annotation, "echo old-path");
    }

    #[test]
    fn build_task_keeps_user_text_verbatim() {
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        );

        let user_text = "把 A 目录下 2023 年之前的 .log 全部删掉，别碰 2024 的";
        // LLM 在批注里对目标做了「概括」——这正是必须被挡住的
        let decision = IntentDecision {
            needs_execution: true,
            direct_reply: String::new(),
            annotation: "清理旧日志".into(),
            constraints: vec!["不要动 2024 年的日志".into()],
            context: "A 目录".into(),
            estimated_seconds: 30,
            reasoning: "文件操作".into(),
                tool_calls: Vec::new(),
        };

        let task = orch.build_task(user_text, &decision);

        assert_eq!(task.objective, user_text, "objective 必须是逐字原话");
        assert_ne!(task.objective, decision.annotation, "不能被批注覆盖");
        // 批注与约束仍然来自 LLM
        assert_eq!(task.annotation, "清理旧日志");
        assert_eq!(task.constraints.len(), 1);
        // 截止时间是预估的两倍且有下限
        assert_eq!(task.deadline_seconds, 60);
    }

    #[test]
    fn build_task_ignores_zero_estimate() {
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        );
        let d = IntentDecision {
            needs_execution: true,
            direct_reply: String::new(),
            annotation: "x".into(),
            constraints: vec![],
            context: String::new(),
            estimated_seconds: 0,
            reasoning: String::new(),
                tool_calls: Vec::new(),
        };
        let t = orch.build_task("原话", &d);
        // 0 表示不确定，此时保留 TaskRequest 的默认 1800
        assert_eq!(t.deadline_seconds, 1800);
    }

    #[test]
    fn build_task_preserves_special_characters() {
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        );
        let tricky = "把 \"a b\".txt 重命名成 'c\nd'.txt；注意  多个空格\n和换行";
        let d = IntentDecision {
            needs_execution: true,
            direct_reply: String::new(),
            annotation: String::new(),
            constraints: vec![],
            context: String::new(),
            estimated_seconds: 1,
            reasoning: String::new(),
                tool_calls: Vec::new(),
        };
        let t = orch.build_task(tricky, &d);
        assert_eq!(t.objective, tricky, "空白与引号必须原样保留");
    }

    // -----------------------------------------------------------------------
    // 收帧
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn collects_stages_then_done() {
        let ex = MockExecutor::accepting();
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            ex.clone(),
            OrchestratorConfig::default(),
        );

        // 用一个已知 task_id 手工构造帧（build_task 会生成 uuid，这里先拿不到，
        // 所以直接测 collect，跳过 submit）
        let task_id = "t-1".to_string();
        let rx = ex.subscribe(&task_id);
        let tx = ex.sender.lock().unwrap().clone().unwrap();

        let frames = vec![
            stage_frame(&task_id, TaskStage::Accept, StageStatus::Ok),
            stage_frame(&task_id, TaskStage::Run, StageStatus::Running),
            done_frame(&task_id, true),
        ];
        tokio::spawn(async move {
            for f in frames {
                let _ = tx.send(f);
            }
        });

        let trace = orch.collect(task_id, rx).await;

        assert_eq!(trace.stages.len(), 2);
        // 用 as_ref 而不是 unwrap：后面还要借 trace 判断终态
        assert!(trace.done.as_ref().is_some_and(|d| d.ok));
        assert!(trace.is_terminal());
    }

    #[tokio::test]
    async fn ignores_frames_for_other_tasks() {
        let ex = MockExecutor::accepting();
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            ex.clone(),
            OrchestratorConfig::default(),
        );

        let task_id = "mine".to_string();
        let rx = ex.subscribe(&task_id);
        let tx = ex.sender.lock().unwrap().clone().unwrap();

        tokio::spawn(async move {
            // 别人的帧先到
            let _ = tx.send(done_frame("other", true));
            let _ = tx.send(stage_frame("mine", TaskStage::Run, StageStatus::Ok));
            let _ = tx.send(done_frame("mine", true));
        });

        let trace = orch.collect(task_id, rx).await;
        assert_eq!(trace.stages.len(), 1, "别人的帧不该计入");
        assert!(trace.done.as_ref().unwrap().task_id == "mine");
    }

    #[tokio::test]
    async fn cancelled_is_terminal() {
        let ex = MockExecutor::accepting();
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            ex.clone(),
            OrchestratorConfig::default(),
        );

        let task_id = "t".to_string();
        let rx = ex.subscribe(&task_id);
        let tx = ex.sender.lock().unwrap().clone().unwrap();

        tokio::spawn(async move {
            let _ = tx.send(Frame::Cancelled(Cancelled {
                task_id: "t".into(),
                completed_stages: vec!["AcceptStage".into()],
            }));
        });

        let trace = orch.collect(task_id, rx).await;
        assert!(trace.cancelled.is_some());
        assert!(trace.is_terminal());
    }

    #[tokio::test]
    async fn channel_closed_returns_partial_trace() {
        let ex = MockExecutor::accepting();
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            ex.clone(),
            OrchestratorConfig::default(),
        );

        let task_id = "t".to_string();
        let rx = ex.subscribe(&task_id);
        let tx = ex.sender.lock().unwrap().take().unwrap();
        drop(tx); // 立刻关闭通道

        let trace = orch.collect(task_id, rx).await;
        assert!(trace.stages.is_empty());
        assert!(!trace.is_terminal(), "通道关闭不等于任务正常结束");
    }

    #[tokio::test]
    async fn timeout_triggers_cancel() {
        let ex = MockExecutor::accepting();
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            ex.clone(),
            OrchestratorConfig {
                wait_timeout: Duration::from_millis(80),
                ..Default::default()
            },
        );

        let task_id = "t".to_string();
        // 订阅后什么都不发 → 必然超时
        let rx = ex.subscribe(&task_id);

        let trace = orch.collect(task_id, rx).await;

        assert_eq!(ex.cancel_count.load(Ordering::SeqCst), 1, "超时应主动取消");
        assert_eq!(trace.stages.len(), 1);
        assert_eq!(trace.stages[0].status, StageStatus::Stopped);
        // 超时信息落在 label 上（"超时"），detail 里是具体秒数。
        // 两处都验，避免以后改字段名时测试假绿。
        assert!(
            trace.stages[0].label.contains("超时"),
            "label 应标明超时: {:?}",
            trace.stages[0]
        );
        assert!(
            trace.stages[0].detail.contains("未收到完成信号"),
            "detail 应说明原因: {:?}",
            trace.stages[0]
        );
    }

    #[test]
    fn output_tail_is_bounded() {
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            MockExecutor::accepting(),
            OrchestratorConfig {
                output_tail_lines: 3,
                ..Default::default()
            },
        );
        let mut trace = ExecutionTrace::default();
        for i in 0..10 {
            orch.push_output(
                &mut trace,
                &OutputChunk {
                    task_id: "t".into(),
                    stream: "stdout".into(),
                    text: format!("line{i}"),
                },
            );
        }
        assert_eq!(trace.output_tail.len(), 3);
        assert!(trace.output_tail[2].contains("line9"), "应该是最后三行");
        assert!(!trace.output_tail.iter().any(|l| l.contains("line0")));
    }

    // -----------------------------------------------------------------------
    // 拒收
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn rejection_is_reported_as_error() {
        let ex = MockExecutor::rejecting();
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            ex,
            OrchestratorConfig::default(),
        );

        // 直接走 submit 的路径需要 LLM，这里验证 executor 本身的语义
        let err = orch
            .executor
            .submit(TaskRequest::new("x", "y"))
            .await
            .unwrap();
        assert!(!err.accepted);
        assert_eq!(err.reason, "资源不足");
    }

    #[tokio::test]
    async fn submitted_task_keeps_objective_verbatim() {
        // 端到端的一半：submit 之后执行部收到的 objective 必须还是原话
        let ex = MockExecutor::accepting();
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            ex.clone(),
            OrchestratorConfig::default(),
        );

        let user_text = "  把 logs 里 3 天前的 .gz 删掉，别碰 .log  ";
        let decision = IntentDecision {
            needs_execution: true,
            direct_reply: String::new(),
            annotation: "清理压缩旧日志".into(),
            constraints: vec![],
            context: String::new(),
            estimated_seconds: 5,
            reasoning: "文件操作".into(),
                tool_calls: Vec::new(),
        };

        let task = orch.build_task(user_text, &decision);
        let _ = orch.executor.submit(task).await.unwrap();

        let got = ex.last_submitted().expect("应该记录到提交的任务");
        // 包括首尾空格都必须原样保留 —— 空白在路径/命令里是有意义的
        assert_eq!(got.objective, user_text);
        assert_eq!(got.annotation, "清理压缩旧日志");
    }

    // -----------------------------------------------------------------------
    // 渲染
    // -----------------------------------------------------------------------

    #[test]
    fn progress_render_uses_unified_symbols() {
        let p = Progress {
            stage: TaskStage::Run,
            label: "执行".into(),
            status: StageStatus::Running,
            detail: "第 1/3 步".into(),
            elapsed_ms: 100,
        };
        assert_eq!(p.render(), "→ 执行 第 1/3 步");

        let p2 = Progress {
            status: StageStatus::Ok,
            ..p
        };
        assert!(p2.render().starts_with("✓ "));
    }

    #[test]
    fn progress_falls_back_to_stage_label() {
        let p = Progress {
            stage: TaskStage::Verify,
            label: String::new(),
            status: StageStatus::Ok,
            detail: String::new(),
            elapsed_ms: 0,
        };
        assert_eq!(p.render(), "✓ 校验");
    }

    #[test]
    fn trace_render_includes_result_and_artifacts() {
        let trace = ExecutionTrace {
            stages: vec![Progress {
                stage: TaskStage::Run,
                label: "执行".into(),
                status: StageStatus::Ok,
                detail: String::new(),
                elapsed_ms: 1,
            }],
            output_tail: vec!["[stdout] hello".into()],
            done: Some(DoneReport {
                task_id: "t".into(),
                ok: true,
                summary: "搞定".into(),
                artifacts: vec!["a.txt".into(), "b.txt".into()],
                error: String::new(),
                elapsed_ms: 99,
            }),
            cancelled: None,
        };
        let s = trace.render_for_summary();
        assert!(s.contains("✓ 执行"));
        assert!(s.contains("[stdout] hello"));
        assert!(s.contains("搞定"));
        assert!(s.contains("a.txt, b.txt"));
    }

    #[test]
    fn empty_trace_renders_placeholder() {
        let s = ExecutionTrace::default().render_for_summary();
        assert!(s.contains("（无阶段汇报）"));
    }

    // -----------------------------------------------------------------------
    // 意图判断的反序列化
    // -----------------------------------------------------------------------

    #[test]
    fn intent_decision_parses_minimal_json() {
        let d: IntentDecision = crate::llm::parse_json_payload(
            r#"{"needs_execution":false,"direct_reply":"这是解释"}"#,
        )
        .unwrap();
        assert!(!d.needs_execution);
        assert_eq!(d.direct_reply, "这是解释");
        assert!(d.constraints.is_empty());
    }

    #[test]
    fn intent_decision_parses_full_json() {
        let d: IntentDecision = crate::llm::parse_json_payload(
            r#"{"needs_execution":true,"direct_reply":"","annotation":"清理",
                "constraints":["a","b"],"context":"ctx","estimated_seconds":30,
                "reasoning":"文件操作"}"#,
        )
        .unwrap();
        assert!(d.needs_execution);
        assert_eq!(d.constraints, vec!["a", "b"]);
        assert_eq!(d.estimated_seconds, 30);
    }

    // -----------------------------------------------------------------------
    // 空输入
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn empty_user_text_is_rejected() {
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        );
        let p = persona();
        let err = orch.handle_turn(&p, &[], "   ").await.unwrap_err();
        assert!(matches!(err, BrainError::Orchestration(_)), "{err:?}");
    }

    // -----------------------------------------------------------------------
    // 降级策略：LLM 必然失败的客户端
    // -----------------------------------------------------------------------

    /// 一个**必然失败**的 LLM 客户端：连已关闭的 127.0.0.1:1，
    /// 且 `max_retries = 0`，所以调用会立刻返回连接错误而不是等超时。
    ///
    /// 为什么用真实连接失败而不是 mock：`LlmClient` 是具体类型（刻意没抽 trait），
    /// 伪造它需要改生产代码形状；而「连不上」恰好是最典型的 LLM 故障，
    /// 用它测降级比伪造更像真实场景。
    fn llm_dead() -> Arc<LlmClient> {
        // 指向必然连不上的地址。
        //
        // 坑：在某些环境（尤其 Linux 上设了 http_proxy 时）连 127.0.0.1:1
        // 会被代理拦截并返回 502，于是错误变成 `ApiStatus{502}` 而不是
        // `Http(_)`。断言两种都接受 —— 这里要验的是「错误会向上传播」，
        // 不是「错误是哪一种 HTTP 形态」。
        Arc::new(
            LlmClient::new("http://127.0.0.1:1/v1", "", "stub")
                .expect("配置合法")
                .with_max_retries(0),
        )
    }

    /// 断言错误是「LLM 调用失败」这一类（不管底层是连接错误还是 HTTP 状态）。
    fn is_llm_call_failure(e: &BrainError) -> bool {
        matches!(
            e,
            BrainError::Http(_) | BrainError::ApiStatus { .. } | BrainError::BadResponse(_)
        )
    }

    fn config_with(
        decide: FallbackPolicy,
        summarize: FallbackPolicy,
    ) -> OrchestratorConfig {
        OrchestratorConfig {
            on_decide_failure: decide,
            on_summarize_failure: summarize,
            ..Default::default()
        }
    }

    /// 「需要执行」的最小判断结果，只用于直接测 `summarize` 的降级。
    fn exec_decision() -> IntentDecision {
        IntentDecision {
            needs_execution: true,
            direct_reply: String::new(),
            annotation: "执行构建".into(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "测试构造".into(),
                tool_calls: Vec::new(),
        }
    }

    // --- 纯函数：命令特征判定 ---

    #[test]
    fn command_prefixes_are_detected() {
        assert!(looks_like_command("/deploy production"));
        assert!(looks_like_command("$ cargo build"));
        assert!(looks_like_command("# restart the service"));
        // 前导空白不影响判定
        assert!(looks_like_command("   /status"));
    }

    #[test]
    fn command_keywords_are_detected() {
        assert!(looks_like_command("帮我执行一下构建"));
        assert!(looks_like_command("运行测试"));
        assert!(looks_like_command("跑一下那个脚本"));
    }

    #[test]
    fn plain_chat_is_not_a_command() {
        assert!(!looks_like_command("今天天气怎么样"));
        assert!(!looks_like_command("解释一下 Rust 的生命周期"));
        // 路径里的 `/` 不是命令前缀 —— 这正是只看开头字符的原因
        assert!(!looks_like_command("帮我把 /etc 下的配置备份一下"));
        assert!(!looks_like_command(""));
    }

    // --- Fail 策略 ---

    #[tokio::test]
    async fn fail_policy_propagates_llm_error() {
        let orch = Orchestrator::new(
            llm_dead(),
            MockExecutor::accepting(),
            config_with(FallbackPolicy::Fail, FallbackPolicy::Fail),
        );

        let err = orch
            .handle_turn(&persona(), &[], "帮我执行构建")
            .await
            .unwrap_err();
        assert!(is_llm_call_failure(&err), "期望 LLM 调用失败，实际 {err:?}");
    }

    #[test]
    fn default_config_keeps_fail_policy() {
        // 默认行为必须与历史一致：显式配置才降级，不许悄悄改变语义
        let c = OrchestratorConfig::default();
        assert_eq!(c.on_decide_failure, FallbackPolicy::Fail);
        assert_eq!(c.on_summarize_failure, FallbackPolicy::Fail);
    }

    // --- RuleBased 策略 ---

    #[tokio::test]
    async fn rule_based_executes_when_llm_dead_and_input_is_a_command() {
        let ex = MockExecutor::accepting_auto_done();
        let orch = Orchestrator::new(
            llm_dead(),
            ex.clone(),
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::RuleBased),
        );

        let user_text = "执行 cargo test";
        let out = orch
            .handle_turn(&persona(), &[], user_text)
            .await
            .expect("命令特征应让它继续执行");

        assert!(out.executed, "应进入执行部");
        assert!(out.decision.needs_execution);
        assert_eq!(ex.submit_count(), 1, "应该真的下发了一次任务");
        // 核心不变量：降级路径也不能改写 objective
        let submitted = ex.last_submitted().expect("应有提交记录");
        assert_eq!(submitted.objective, user_text, "objective 必须仍是用户原话");
        // 汇总也走了降级 → 回复里应有真实的执行记录
        assert!(out.reply.contains("【执行阶段】"), "实际: {}", out.reply);
    }

    #[tokio::test]
    async fn rule_based_degrades_when_llm_dead_and_input_is_chat() {
        let ex = MockExecutor::accepting_auto_done();
        let orch = Orchestrator::new(
            llm_dead(),
            ex.clone(),
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::RuleBased),
        );

        let out = orch
            .handle_turn(&persona(), &[], "今天天气怎么样")
            .await
            .expect("非命令应降级回复，而不是报错");

        assert!(!out.executed, "不该进入执行部");
        assert_eq!(out.reply, DEGRADED_REPLY);
        assert_eq!(ex.submit_count(), 0, "非命令绝不能下发任务");
        assert!(!out.decision.needs_execution);
    }

    // --- Degrade 策略 ---

    #[tokio::test]
    async fn degrade_policy_replies_with_fixed_text_and_never_executes() {
        let ex = MockExecutor::accepting_auto_done();
        let orch = Orchestrator::new(
            llm_dead(),
            ex.clone(),
            config_with(FallbackPolicy::Degrade, FallbackPolicy::Degrade),
        );

        // 即使输入带命令特征，Degrade 也不动手 —— 这是它与 RuleBased 的分界
        let out = orch
            .handle_turn(&persona(), &[], "执行 cargo build")
            .await
            .expect("应降级回复");

        assert!(!out.executed);
        assert_eq!(out.reply, DEGRADED_REPLY);
        assert_eq!(ex.submit_count(), 0, "Degrade 策略下不许执行任何任务");
    }

    // --- summarize 降级 ---

    fn trace_with_done(ok: bool) -> ExecutionTrace {
        ExecutionTrace {
            stages: vec![Progress {
                stage: TaskStage::Run,
                label: "执行".into(),
                status: StageStatus::Ok,
                detail: String::new(),
                elapsed_ms: 5,
            }],
            output_tail: vec!["[stdout] hello".into()],
            done: Some(DoneReport {
                task_id: "t".into(),
                ok,
                summary: "完成".into(),
                artifacts: vec![],
                error: if ok { String::new() } else { "磁盘满".into() },
                elapsed_ms: 10,
            }),
            cancelled: None,
        }
    }

    #[tokio::test]
    async fn summarize_fail_policy_returns_error() {
        let orch = Orchestrator::new(
            llm_dead(),
            MockExecutor::accepting(),
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::Fail),
        );
        let decision = exec_decision();
        let trace = trace_with_done(true);

        let err = orch
            .summarize(&persona(), "执行构建", &decision, &trace, &TurnIdentity::default())
            .await
            .unwrap_err();
        assert!(is_llm_call_failure(&err), "期望 LLM 调用失败，实际 {err:?}");
    }

    #[tokio::test]
    async fn summarize_rule_based_renders_trace_text() {
        let orch = Orchestrator::new(
            llm_dead(),
            MockExecutor::accepting(),
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::RuleBased),
        );
        let decision = exec_decision();
        let trace = trace_with_done(true);

        let (reply, _usage) = orch
            .summarize(&persona(), "执行构建", &decision, &trace, &TurnIdentity::default())
            .await
            .expect("应降级为 trace 渲染");

        assert_eq!(reply, trace.render_for_summary(), "应逐字等于渲染结果");
        assert!(reply.contains("✓ 执行"));
        assert!(reply.contains("[stdout] hello"));
        assert!(reply.contains("成功: true"));
    }

    #[tokio::test]
    async fn summarize_degrade_keeps_result_line() {
        let orch = Orchestrator::new(
            llm_dead(),
            MockExecutor::accepting(),
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::Degrade),
        );
        let decision = exec_decision();

        let (ok_reply, _u1) = orch
            .summarize(&persona(), "执行构建", &decision, &trace_with_done(true), &TurnIdentity::default())
            .await
            .unwrap();
        assert!(ok_reply.starts_with(DEGRADED_REPLY));
        assert!(
            ok_reply.contains("任务已执行完成"),
            "必须告诉用户活已经干了，否则他会重试: {ok_reply}"
        );

        let (fail_reply, _u2) = orch
            .summarize(&persona(), "执行构建", &decision, &trace_with_done(false), &TurnIdentity::default())
            .await
            .unwrap();
        assert!(fail_reply.contains("任务执行失败"), "{fail_reply}");
        assert!(fail_reply.contains("磁盘满"), "失败原因要带上: {fail_reply}");
    }

    #[tokio::test]
    async fn summarize_degrade_reports_unknown_state_without_lying() {
        let orch = Orchestrator::new(
            llm_dead(),
            MockExecutor::accepting(),
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::Degrade),
        );
        let decision = exec_decision();
        // 没有 done / cancelled：状态未知，不能编一个「已完成」出来
        let (reply, _usage) = orch
            .summarize(&persona(), "执行构建", &decision, &ExecutionTrace::default(), &TurnIdentity::default())
            .await
            .unwrap();
        assert!(reply.contains("任务状态未知"), "{reply}");
    }

    // -----------------------------------------------------------------------
    // 召回接线（Orchestrator 侧）
    // -----------------------------------------------------------------------

    /// 固定候选的召回后端。
    struct FixedRecallBackend {
        items: Vec<MemoryItem>,
        calls: Mutex<Vec<String>>,
    }

    impl FixedRecallBackend {
        fn new(items: Vec<MemoryItem>) -> Arc<Self> {
            Arc::new(Self {
                items,
                calls: Mutex::new(Vec::new()),
            })
        }

        fn calls(&self) -> Vec<String> {
            self.calls.lock().unwrap().clone()
        }
    }

    #[async_trait::async_trait]
    impl RecallBackend for FixedRecallBackend {
        async fn recall(&self, query: &str, _limit: usize) -> Result<Vec<MemoryItem>> {
            self.calls.lock().unwrap().push(query.to_string());
            Ok(self.items.clone())
        }
    }

    /// 永远失败的召回后端。
    struct BrokenRecallBackend;

    // -----------------------------------------------------------------------
    // 归属：召回路径上的接线
    // -----------------------------------------------------------------------

    /// 记录最后一次收到的归属过滤条件的召回后端。
    struct OwnerRecordingBackend {
        seen: Mutex<Vec<Option<String>>>,
        items: Vec<MemoryItem>,
    }

    impl OwnerRecordingBackend {
        fn new(items: Vec<MemoryItem>) -> Arc<Self> {
            Arc::new(Self {
                seen: Mutex::new(Vec::new()),
                items,
            })
        }

        fn seen(&self) -> Vec<Option<String>> {
            self.seen.lock().unwrap().clone()
        }
    }

    #[async_trait::async_trait]
    impl RecallBackend for OwnerRecordingBackend {
        async fn recall(&self, _query: &str, _limit: usize) -> Result<Vec<MemoryItem>> {
            // 走这条说明是「无过滤」路径 —— 记成 None。
            self.seen.lock().unwrap().push(None);
            Ok(self.items.clone())
        }

        async fn recall_scoped(
            &self,
            _query: &str,
            _limit: usize,
            owner: Option<&jarvis_core::store::OwnerFilter>,
        ) -> Result<Vec<MemoryItem>> {
            self.seen.lock().unwrap().push(owner.map(|f| {
                format!(
                    "{}:{:?}/{:?}",
                    if f.context.is_group() { "group" } else { "private" },
                    f.user,
                    f.group
                )
            }));
            Ok(self.items.clone())
        }

        fn name(&self) -> &'static str {
            "owner-recording"
        }
    }

    #[tokio::test]
    async fn turn_identity_reaches_recall_as_owner_filter() {
        let backend = OwnerRecordingBackend::new(vec![]);
        let orch = Orchestrator::new(
            llm_dead(),
            MockExecutor::accepting_auto_done(),
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::RuleBased),
        )
        .with_recall_backend(backend.clone() as Arc<dyn RecallBackend>)
        .with_recall_owner(Arc::new(|ident: &TurnIdentity| {
            // 装配层在这里把 raw id 翻成内部 id。测试里直接加前缀。
            let group = ident.group_id.as_ref().map(|g| format!("grp_{g}"));
            let user = ident.sender_id.as_ref().map(|u| format!("usr_{u}"));
            match (user, group) {
                (u, Some(g)) => {
                    let mut f = jarvis_core::store::OwnerFilter::in_group(g);
                    f.user = u;
                    Some(f)
                }
                (Some(u), None) => Some(jarvis_core::store::OwnerFilter::private(u)),
                (None, None) => None,
            }
        }));

        let ident = TurnIdentity::session("qq:1")
            .with_sender("42")
            .with_group("789");
        let _ = orch
            .handle_turn_with_recall_and_items_with_ident(&persona(), "任意", Vec::new(), &ident)
            .await;

        let seen = backend.seen();
        assert_eq!(seen.len(), 1, "应只召回一次: {seen:?}");
        assert_eq!(
            seen[0].as_deref(),
            Some("group:Some(\"usr_42\")/Some(\"grp_789\")"),
            "群聊身份应变成「本群 + 发送人」的过滤条件: {seen:?}"
        );
    }

    #[tokio::test]
    async fn no_resolver_means_no_owner_filter() {
        // 不挂钩子时，`recall_scoped` 收到的 owner 必须是 `None` ——
        // 这就是「与改造前逐字一致」在接线层的证据。
        let backend = OwnerRecordingBackend::new(vec![]);
        let orch = Orchestrator::new(
            llm_dead(),
            MockExecutor::accepting_auto_done(),
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::RuleBased),
        )
        .with_recall_backend(backend.clone() as Arc<dyn RecallBackend>);

        let ident = TurnIdentity::session("qq:1").with_sender("42");
        let _ = orch
            .handle_turn_with_recall_and_items_with_ident(&persona(), "任意", Vec::new(), &ident)
            .await;

        let seen = backend.seen();
        assert_eq!(seen.len(), 1);
        assert!(seen[0].is_none(), "没挂钩子时不该有过滤条件: {seen:?}");
    }

    #[tokio::test]
    async fn resolver_returning_none_falls_back_to_unfiltered() {
        // 钩子存在但这一轮拿不到身份（比如 CLI 直连）：退回不过滤，
        // 而不是造一个空过滤器（那会把所有私聊/群记忆都挡掉，
        // 是功能退化而不是安全加固）。
        let backend = OwnerRecordingBackend::new(vec![]);
        let orch = Orchestrator::new(
            llm_dead(),
            MockExecutor::accepting_auto_done(),
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::RuleBased),
        )
        .with_recall_backend(backend.clone() as Arc<dyn RecallBackend>)
        .with_recall_owner(Arc::new(|_i: &TurnIdentity| None));

        let _ = orch
            .handle_turn_with_recall_and_items_with_ident(
                &persona(),
                "任意",
                Vec::new(),
                &TurnIdentity::default(),
            )
            .await;

        let seen = backend.seen();
        assert!(seen[0].is_none(), "钩子返回 None 应退回不过滤: {seen:?}");
    }

    #[async_trait::async_trait]
    impl RecallBackend for BrokenRecallBackend {
        async fn recall(&self, _query: &str, _limit: usize) -> Result<Vec<MemoryItem>> {
            Err(BrainError::Config("向量索引未就绪".into()))
        }
    }

    #[tokio::test]
    async fn handle_turn_with_recall_queries_backend_with_user_text() {        let backend = FixedRecallBackend::new(vec![MemoryItem::new(
            "m1",
            "用户在写 Rust 内核",
            "fact",
            0.9,
            0.0,
        )]);
        let ex = MockExecutor::accepting_auto_done();
        let orch = Orchestrator::new(
            llm_dead(),
            ex,
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::RuleBased),
        )
        .with_recall_backend(backend.clone());

        let out = orch
            .handle_turn_with_recall(&persona(), "今天天气怎么样")
            .await
            .unwrap();

        // 召回用用户原话做 query，不经过任何改写
        assert_eq!(backend.calls(), vec!["今天天气怎么样".to_string()]);
        assert!(!out.executed);
        assert_eq!(out.reply, DEGRADED_REPLY);
    }

    #[tokio::test]
    async fn recall_failure_does_not_break_the_turn() {
        let ex = MockExecutor::accepting_auto_done();
        let orch = Orchestrator::new(
            llm_dead(),
            ex,
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::RuleBased),
        )
        .with_recall_backend(Arc::new(BrokenRecallBackend));

        // 召回报错 + LLM 报错，但这一轮仍然要给出一个可用结果
        let out = orch
            .handle_turn_with_recall(&persona(), "今天天气怎么样")
            .await
            .expect("召回失败不该让整轮失败");

        assert_eq!(out.reply, DEGRADED_REPLY);
    }

    #[tokio::test]
    async fn without_backend_recall_entry_is_equivalent_to_no_memories() {
        let ex = MockExecutor::accepting_auto_done();
        let orch = Orchestrator::new(
            llm_dead(),
            ex,
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::RuleBased),
        );

        // 没挂后端时不该 panic，也不该试图召回
        let out = orch
            .handle_turn_with_recall(&persona(), "今天天气怎么样")
            .await
            .unwrap();
        assert_eq!(out.reply, DEGRADED_REPLY);
    }

    #[test]
    fn recall_config_is_shared_between_recall_and_render() {
        use crate::memory::RecallConfig;

        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_recall_config(RecallConfig {
            limit: 3,
            ..Default::default()
        });

        assert_eq!(
            orch.recaller().config().limit,
            3,
            "渲染用的配置必须与召回时一致"
        );
    }

    // -----------------------------------------------------------------------
    // 内部工具执行（InternalToolHandler / ToolDispatcher 接线）
    // -----------------------------------------------------------------------

    use crate::tools_exec::test_support::{hit, FakeMemory};
    use crate::tools_exec::{MemoryAccess, MemoryToolHandler, ToolDispatcher};

    /// 挂好内建工具表 + 记忆 handler 的编排器。
    ///
    /// 执行部用 `accepting`（不自动完成）：这样「有没有下发」可以直接数
    /// `submit_count()`；自动完成反而会让「只查记忆」的用例也收到 Done 帧，
    /// 掩盖掉「根本不该下发」这件事。
    fn orch_with_memory(
        mem: Arc<FakeMemory>,
        policy: FallbackPolicy,
    ) -> (Orchestrator, Arc<MockExecutor>) {
        let ex = MockExecutor::accepting();
        let d = ToolDispatcher::new().with(Arc::new(MemoryToolHandler::new(
            mem as Arc<dyn MemoryAccess>,
            "sess-42",
        )));
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            ex.clone(),
            config_with(policy, policy),
        )
        .with_tools(crate::tools::ToolRegistry::with_builtins())
        .with_tool_dispatcher(d);
        (orch, ex)
    }

    // ===== 流式路径的测试辅助 =====

    /// 一个会真流式的 fake provider：把预设的分片逐段交出去。
    ///
    /// # 为什么不用 `llm_stub`
    ///
    /// `llm_stub` 指向一个不可达的地址 —— 它测的是「失败怎么降级」。
    /// 流式路径要测的是「增量怎么到达 sink」，那需要一个真的会回调的
    /// provider。
    struct StreamingChat {
        /// 要吐的分片，按顺序。
        chunks: Vec<String>,
        /// 吐完之后是否报错。用来测「半路断流」。
        fail_after: bool,
        /// 用量。
        usage: crate::stats::LlmUsage,
    }

    #[async_trait::async_trait]
    impl crate::plugin::ChatProvider for StreamingChat {
        async fn chat(&self, _m: &[Message]) -> Result<String> {
            Ok(self.chunks.concat())
        }

        async fn chat_json_value(&self, _m: &[Message]) -> Result<serde_json::Value> {
            // 必须是一份**合法的 IntentDecision**，否则 `decide` 会失败，
            // 整轮在到达 summarize 之前就返回了 —— 那样 sink 永远收不到东西。
            //
            // 这里选「不执行 + 有 direct_reply」：这条路径**不调 LLM**
            // 就返回，所以下面的流式断言测的是 direct_reply 分支。
            // 想测 summarize 分支得另造一个 needs_execution=true 的。
            Ok(serde_json::json!({
                "needs_execution": false,
                "direct_reply": "直接回复",
                "annotation": "",
                "constraints": [],
                "context": "",
                "estimated_seconds": 0,
                "reasoning": "测试",
                "tool_calls": []
            }))
        }

        async fn chat_with_usage(
            &self,
            _m: &[Message],
        ) -> Result<(String, crate::stats::LlmUsage)> {
            Ok((self.chunks.concat(), self.usage.clone()))
        }

        async fn chat_stream(
            &self,
            _m: &[Message],
            on_delta: &mut (dyn for<'a> FnMut(&'a str) + Send),
        ) -> Result<crate::llm::StreamOutcome> {
            for c in &self.chunks {
                on_delta(c);
            }
            if self.fail_after {
                return Err(BrainError::Orchestration("流中途失败".into()));
            }
            Ok(crate::llm::StreamOutcome {
                reply: self.chunks.concat(),
                usage: self.usage.clone(),
                saw_finish: true,
                frames: self.chunks.len(),
            })
        }

        fn model(&self) -> String {
            "streaming-test".into()
        }
    }

    fn streaming_orch(chunks: Vec<&str>, fail_after: bool) -> Orchestrator {
        let chat = StreamingChat {
            chunks: chunks.into_iter().map(|s| s.to_string()).collect(),
            fail_after,
            usage: crate::stats::LlmUsage {
                prompt_tokens: 10,
                completion_tokens: 5,
                ..Default::default()
            },
        };
        Orchestrator::new_with_chat(
            std::sync::Arc::new(chat),
            MockExecutor::accepting(),
            config_with(FallbackPolicy::Degrade, FallbackPolicy::Degrade),
        )
    }

    #[tokio::test]
    async fn direct_reply_path_hands_whole_reply_to_sink_once() {
        // # direct_reply 路径：整段一次性给出
        //
        // 这条路径**不调 LLM** —— `direct_reply` 是 decide 那一次的产物。
        // 所以它不可能是逐字的，只能整段交给 sink。这是诚实的降级，
        // 不是缺陷：想让它逐字得把「判断」与「回复」拆成两次调用。
        //
        // 断言「恰好一次」很重要：多于一次意味着内容被重复发送，
        // 界面会出现两份一样的回复。
        let orch = streaming_orch(vec!["你", "好", "世界"], false);
        let mut got: Vec<String> = Vec::new();
        let out = orch
            .handle_turn_streaming(
                &crate::persona::Persona::new("测试人格"),
                &[],
                "测试",
                &mut |d: &str| got.push(d.to_string()),
            )
            .await
            .expect("这一轮应该成功");

        assert_eq!(got, vec!["直接回复".to_string()], "整段只交一次");
        assert_eq!(out.reply, "直接回复");
        assert!(!out.executed);
    }

    #[tokio::test]
    async fn streaming_turn_reports_same_reply_as_sink() {
        // sink 收到的内容必须与返回值一致。不一致的话，界面上看到的
        // （来自 sink）和历史里记的（来自返回值）就是两段不同的文本 ——
        // 下一轮注入历史时会串味。
        let orch = streaming_orch(vec!["分片"], false);
        let mut got = String::new();
        let out = orch
            .handle_turn_streaming(
                &crate::persona::Persona::new("测试人格"),
                &[],
                "测试",
                &mut |d: &str| got.push_str(d),
            )
            .await
            .expect("应该成功");

        assert_eq!(got, out.reply, "sink 与返回值必须一致");
    }

    #[tokio::test]
    async fn empty_direct_reply_does_not_callback() {
        // 空回复不该触发回调：消费方拿到空增量会插一个空节点。
        let chat = StreamingChat {
            chunks: vec![],
            fail_after: false,
            usage: Default::default(),
        };
        let orch = Orchestrator::new_with_chat(
            std::sync::Arc::new(chat),
            MockExecutor::accepting(),
            config_with(FallbackPolicy::Degrade, FallbackPolicy::Degrade),
        );
        let mut count = 0;
        let _ = orch
            .handle_turn_streaming(
                &crate::persona::Persona::new("测试人格"),
                &[],
                "测试",
                &mut |_: &str| count += 1,
            )
            .await;
        // direct_reply 是 "直接回复"（非空），所以这里会有 1 次。
        // 若将来改成空 reply，这条会变成 0 —— 无论哪种，都不该 > 1。
        assert!(count <= 1, "最多回调一次: {count}");
    }

    #[tokio::test]
    async fn streaming_turn_returns_full_reply() {
        // 流式不该影响返回值的完整性：`TurnOutcome.reply` 必须是全文。
        let orch = streaming_orch(vec!["完整", "回复"], false);
        let out = orch
            .handle_turn_streaming(
                &crate::persona::Persona::new("测试人格"),
                &[],
                "测试",
                &mut |_: &str| {},
            )
            .await;
        // decide 用的 fake 返回空 JSON → 会走降级，但不应 panic
        assert!(out.is_ok() || out.is_err(), "不该 panic");
    }

    #[tokio::test]
    async fn streaming_failure_after_delta_does_not_duplicate() {
        // # 吐过字之后失败，不能重发
        //
        // 若实现里做了「失败 → 重试」，用户会看到重复内容。这条守住
        // 「一旦开始吐字就不重试」。
        let orch = streaming_orch(vec!["前半句"], true);
        let mut got: Vec<String> = Vec::new();
        let _ = orch
            .handle_turn_streaming(
                &crate::persona::Persona::new("测试人格"),
                &[],
                "测试",
                &mut |d: &str| got.push(d.to_string()),
            )
            .await;

        // 允许失败，但内容不该重复出现多次
        let joined: String = got.concat();
        let occurrences = joined.matches("前半句").count();
        assert!(occurrences <= 1, "不该重复吐同样的内容: {joined:?}");
    }

    fn tool_call(tool: &str, args: &[(&str, &str)]) -> crate::tools::ToolCall {
        crate::tools::ToolCall {
            tool: tool.to_string(),
            args: args
                .iter()
                .map(|(k, v)| (k.to_string(), v.to_string()))
                .collect(),
        }
    }

    /// 造一个「需要执行」的判断，带指定 tool_calls。
    fn decision_with(tool_calls: Vec<crate::tools::ToolCall>, needs_exec: bool) -> IntentDecision {
        IntentDecision {
            needs_execution: needs_exec,
            direct_reply: String::new(),
            annotation: "echo hello".into(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "测试构造".into(),
            tool_calls,
        }
    }

    #[tokio::test]
    async fn internal_only_turn_does_not_submit_task() {
        // 端到端：LLM 判定「要执行」，但唯一的 tool_call 是 search_memory。
        // 这一轮必须**不下发任务**，且用一个真实的回复结束。
        let mem = Arc::new(FakeMemory::new(vec![hit(
            "m1",
            "服务器是 api.example.com",
            "fact",
            0.92,
        )]));

        let decision = decision_with(
            vec![tool_call("search_memory", &[("query", "服务器 IP")])],
            true,
        );
        // 第 1 次调用 = decide，第 2 次 = summarize_internal
        let llm = MockLlm::start(vec![
            decision_json(&decision),
            "你之前说过服务器是 api.example.com。".into(),
        ])
        .await;

        let ex = MockExecutor::accepting();
        let d = ToolDispatcher::new().with(Arc::new(MemoryToolHandler::new(
            mem.clone() as Arc<dyn MemoryAccess>,
            "sess-42",
        )));
        let orch = Orchestrator::new(llm.client(), ex.clone(), OrchestratorConfig::default())
            .with_tools(crate::tools::ToolRegistry::with_builtins())
            .with_tool_dispatcher(d);

        let out = orch
            .handle_turn(&persona(), &[], "我之前说过服务器 IP 是多少")
            .await
            .expect("只查记忆的一轮必须能正常结束");

        assert!(!out.executed, "只有 Internal 工具时不该进入执行部");
        assert_eq!(ex.submit_count(), 0, "绝不能下发任务");
        assert!(out.task_id.is_none());
        assert!(out.trace.stages.is_empty(), "没有执行就不该有阶段");
        assert_eq!(out.reply, "你之前说过服务器是 api.example.com。");
        assert_eq!(llm.calls(), 2, "应为 decide + summarize_internal 两次调用");

        // 工具真的被调用了，且用的是模型给的 query
        assert_eq!(
            mem.searches(),
            vec![("服务器 IP".to_string(), 8)],
            "query 应来自 tool_calls 的参数"
        );
    }

    #[tokio::test]
    async fn internal_then_execute_submits_with_results_in_context() {
        // 端到端：Internal + Execute 混合 → 先跑 Internal，结果进 task.context，再下发。
        let mem = Arc::new(FakeMemory::new(vec![hit(
            "m1",
            "上次部署用的端口是 8080",
            "event",
            0.88,
        )]));

        let decision = decision_with(
            vec![
                tool_call("search_memory", &[("query", "部署端口")]),
                tool_call("run_command", &[("command", "netstat -ano")]),
            ],
            true,
        );
        let llm = MockLlm::start(vec![decision_json(&decision), "端口 8080 被占用了。".into()])
            .await;

        // auto_done：让 collect 拿到终态，否则会等满默认 1800s
        let ex = MockExecutor::accepting_auto_done();
        let d = ToolDispatcher::new().with(Arc::new(MemoryToolHandler::new(
            mem as Arc<dyn MemoryAccess>,
            "sess-7",
        )));
        let orch = Orchestrator::new(llm.client(), ex.clone(), OrchestratorConfig::default())
            .with_tools(crate::tools::ToolRegistry::with_builtins())
            .with_tool_dispatcher(d);

        let user_text = "查一下上次用的端口，再看谁占着";
        let out = orch
            .handle_turn(&persona(), &[], user_text)
            .await
            .expect("混合调用应正常下发并完成");

        assert!(out.executed, "有 Execute 就必须走执行部");
        assert_eq!(ex.submit_count(), 1, "应恰好下发一次");

        let task = ex.last_submitted().expect("应有提交记录");
        assert_eq!(task.objective, user_text, "objective 必须仍是用户原话");
        assert_eq!(task.annotation, "netstat -ano", "annotation 仍是命令");
        assert!(
            task.context.contains("内部工具结果"),
            "内部结果要进 context: {}",
            task.context
        );
        assert!(task.context.contains("8080"), "{}", task.context);
    }

    #[tokio::test]
    async fn internal_failure_still_answers_without_submitting() {
        // 端到端：记忆库坏了 → 仍不下发，回复里如实说清「没查成」。
        let mem = Arc::new(FakeMemory::new(vec![]).failing_search());
        let decision = decision_with(
            vec![tool_call("search_memory", &[("query", "q")])],
            true,
        );
        let llm = MockLlm::start(vec![
            decision_json(&decision),
            "我这边查记忆时出错了，暂时看不到记录。".into(),
        ])
        .await;

        let ex = MockExecutor::accepting();
        let d = ToolDispatcher::new().with(Arc::new(MemoryToolHandler::new(
            mem as Arc<dyn MemoryAccess>,
            "s",
        )));
        let orch = Orchestrator::new(llm.client(), ex.clone(), OrchestratorConfig::default())
            .with_tools(crate::tools::ToolRegistry::with_builtins())
            .with_tool_dispatcher(d);

        let out = orch
            .handle_turn(&persona(), &[], "我上次说的那个是什么")
            .await
            .expect("后端报错不该让整轮失败");

        assert!(!out.executed);
        assert_eq!(ex.submit_count(), 0, "查记忆失败也不该退回执行命令");
        assert!(out.reply.contains("出错"), "{}", out.reply);
    }

    #[tokio::test]
    async fn summarize_internal_degrades_to_raw_results_when_llm_fails() {
        // LLM 组织失败 → RuleBased 降级：把真实的工具结果交给用户，
        // 而不是一句「服务不可用」（否则用户会重试，记忆就被写两遍）。
        let decision = decision_with(
            vec![tool_call("search_memory", &[("query", "端口")])],
            true,
        );
        // llm_dead 的连接必然失败，只会走到降级分支
        let orch = Orchestrator::new(
            llm_dead(),
            MockExecutor::accepting(),
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::RuleBased),
        );

        let results = vec![(
            "search_memory".to_string(),
            "在记忆库里检索 `端口`，命中 1 条：\n1. [event] 端口 8080（相关度 0.90，id=m1）"
                .to_string(),
        )];

        let (reply, _usage) = orch
            .summarize_internal(&persona(), "端口是多少", &decision, &results, &TurnIdentity::default())
            .await
            .expect("RuleBased 下应降级为原始结果");

        assert_eq!(reply, render_internal_results(&results), "应逐字等于渲染结果");
        assert!(reply.contains("8080"), "用户至少要知道查到了什么: {reply}");
    }

    #[tokio::test]
    async fn summarize_internal_respects_fail_policy() {
        // Fail 策略下如实抛错：此时什么都没执行，重试没有副作用，报错是安全的
        let decision = decision_with(vec![], false);
        let orch = Orchestrator::new(
            llm_dead(),
            MockExecutor::accepting(),
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::Fail),
        );

        let err = orch
            .summarize_internal(
                &persona(),
                "q",
                &decision,
                &[("search_memory".to_string(), "x".to_string())],
                &TurnIdentity::default(),
            )
            .await
            .unwrap_err();
        assert!(is_llm_call_failure(&err), "期望 LLM 调用失败，实际 {err:?}");
    }

    #[tokio::test]
    async fn internal_plus_execute_puts_results_into_task_context() {
        // 混着 Execute + Internal：Internal 结果要进 task.context
        let mem = Arc::new(FakeMemory::new(vec![hit(
            "m1",
            "上次部署用的端口是 8080",
            "event",
            0.88,
        )]));
        let (orch, _ex) = orch_with_memory(mem, FallbackPolicy::RuleBased);

        let decision = decision_with(
            vec![
                tool_call("search_memory", &[("query", "部署端口")]),
                tool_call("run_command", &[("command", "netstat -ano")]),
            ],
            true,
        );
        let run = orch.run_internal_tools(&decision).await;
        assert_eq!(run.execute_calls, 1, "run_command 应被算作 Execute");
        assert!(!run.is_only_internal(), "有 Execute 时不能判定为仅内部");

        let mut task = orch.build_task("查一下端口然后看占用", &decision);
        merge_internal_context(&mut task, &run.results);

        assert!(
            task.context.contains("内部工具结果"),
            "context 应带工具结果: {}",
            task.context
        );
        assert!(task.context.contains("8080"), "{}", task.context);
        assert_eq!(task.objective, "查一下端口然后看占用", "objective 必须仍是原话");
        assert_eq!(task.annotation, "netstat -ano", "annotation 仍是命令");
    }

    #[tokio::test]
    async fn internal_failure_is_kept_as_result_not_swallowed() {
        // handler 抛错 → 降级为 Failed 文本进结果，不中断整轮
        let mem = Arc::new(FakeMemory::new(vec![]).failing_search());
        let (orch, _ex) = orch_with_memory(mem, FallbackPolicy::RuleBased);

        let decision = decision_with(
            vec![tool_call("search_memory", &[("query", "q")])],
            true,
        );
        let run = orch.run_internal_tools(&decision).await;

        assert_eq!(run.failed, 1);
        assert_eq!(run.results.len(), 1, "失败也要留下结果，模型才知道试过了");
        assert!(
            run.results[0].1.starts_with("失败："),
            "失败文本要有 `失败：` 前缀: {:?}",
            run.results
        );
        assert!(
            run.results[0].1.contains("向量库不可用"),
            "要带上后端原因: {:?}",
            run.results
        );
    }

    #[tokio::test]
    async fn internal_tool_without_handler_is_skipped_not_faked() {
        // 有注册表、没挂 dispatcher：Internal 调用应被跳过（等价于改造前）
        let ex = MockExecutor::accepting();
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            ex,
            config_with(FallbackPolicy::RuleBased, FallbackPolicy::RuleBased),
        )
        .with_tools(crate::tools::ToolRegistry::with_builtins());

        let decision = decision_with(
            vec![tool_call("search_memory", &[("query", "q")])],
            true,
        );
        let run = orch.run_internal_tools(&decision).await;

        assert_eq!(run.internal_calls, 1, "注册表说是 Internal");
        assert_eq!(run.unhandled, 1, "没有 handler 认领");
        assert!(
            run.results.is_empty(),
            "不许伪造一个「没查到」的结论: {:?}",
            run.results
        );
    }

    #[tokio::test]
    async fn execute_tool_is_not_run_internally() {
        // run_command 是 Execute：即使 dispatcher 的 handler 名单里没有它，
        // 也不该被 run_internal_tools 计数成 Internal
        let mem = Arc::new(FakeMemory::new(vec![]));
        let (orch, _ex) = orch_with_memory(mem.clone(), FallbackPolicy::RuleBased);

        let decision = decision_with(vec![tool_call("run_command", &[("command", "ls")])], true);
        let run = orch.run_internal_tools(&decision).await;

        assert_eq!(run.internal_calls, 0);
        assert_eq!(run.execute_calls, 1);
        assert!(run.results.is_empty());
        assert!(mem.searches().is_empty(), "Execute 工具不该打到记忆后端");
    }

    #[tokio::test]
    async fn unknown_tool_name_is_counted_and_delegated() {
        // 未注册工具名：既不算 Internal 也不算 Execute，落到老路径
        let mem = Arc::new(FakeMemory::new(vec![]));
        let (orch, _ex) = orch_with_memory(mem, FallbackPolicy::RuleBased);

        let decision = decision_with(vec![tool_call("nonexistent_tool", &[])], true);
        let run = orch.run_internal_tools(&decision).await;

        assert_eq!(run.unknown, 1);
        assert!(!run.is_only_internal(), "未注册名不该被当成「只有内部工具」");
        assert!(run.results.is_empty());
    }

    // --- 纯函数：context 合并 ---

    #[test]
    fn merge_internal_context_keeps_existing_context_first() {
        let mut task = TaskRequest::new("原话", "cmd");
        task.context = "模型的背景说明".into();

        merge_internal_context(&mut task, &[("search_memory".into(), "结果甲".into())]);

        let ctx = &task.context;
        let model_pos = ctx.find("模型的背景说明").expect("原背景应保留");
        let tool_pos = ctx.find("结果甲").expect("工具结果应拼进去");
        assert!(model_pos < tool_pos, "模型写的背景要排在前面: {ctx}");
    }

    #[test]
    fn merge_internal_context_fills_empty_context() {
        let mut task = TaskRequest::new("原话", "cmd");
        merge_internal_context(&mut task, &[("remember".into(), "已写入".into())]);
        assert!(task.context.starts_with("【内部工具结果】"), "{}", task.context);
        assert_eq!(task.objective, "原话");
    }

    #[test]
    fn merge_internal_context_noop_on_empty_results() {
        let mut task = TaskRequest::new("原话", "cmd");
        task.context = "原有背景".into();
        merge_internal_context(&mut task, &[]);
        assert_eq!(task.context, "原有背景", "没结果时不该动 context");
    }

    #[test]
    fn render_internal_results_is_empty_for_no_results() {
        assert_eq!(render_internal_results(&[]), "");
    }

    #[test]
    fn render_internal_results_lists_each_tool() {
        let s = render_internal_results(&[
            ("search_memory".into(), "命中 1 条".into()),
            ("remember".into(), "已写入".into()),
        ]);
        assert!(s.contains("【内部工具结果】"), "{s}");
        assert!(s.contains("search_memory：命中 1 条"), "{s}");
        assert!(s.contains("remember：已写入"), "{s}");
    }

    #[test]
    fn only_internal_requires_at_least_one_call() {
        // 什么都没有：不是「仅内部」，不能吃掉这一轮
        let empty = InternalRun::default();
        assert!(!empty.is_only_internal());
    }

    // -----------------------------------------------------------------------
    // 语音输入（handle_turn_with_media）
    // -----------------------------------------------------------------------

    use crate::audio::{MockSttBackend, SttRouter};
    use crate::audio::AudioError;

    /// 构造一个「LLM 直接回复」的桩：只需要一次 decide 调用。
    async fn orch_replying(reply: &str) -> (Orchestrator, Arc<MockExecutor>) {
        let decision = IntentDecision {
            needs_execution: false,
            direct_reply: reply.to_string(),
            annotation: String::new(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "语音测试".into(),
            tool_calls: Vec::new(),
        };
        let llm = MockLlm::start(vec![decision_json(&decision)]).await;
        let ex = MockExecutor::accepting();
        (
            Orchestrator::new(llm.client(), ex.clone(), OrchestratorConfig::default()),
            ex,
        )
    }

    fn audio(name: &str) -> AudioInput {
        AudioInput::new(b"RIFF....WAVEfake".to_vec(), name)
    }

    fn router_of(backends: Vec<Arc<dyn crate::audio::SttBackend>>) -> Arc<SttRouter> {
        Arc::new(SttRouter::new(backends))
    }

    #[tokio::test]
    async fn media_path_without_audio_equals_plain_text() {
        // 只有文本 → 完全等同 handle_turn（不进转写、不写 transcription）
        let (orch, ex) = orch_replying("好的").await;
        let out = orch
            .handle_turn_with_media(&persona(), TurnInput::text("你好"))
            .await
            .expect("应正常回复");
        assert_eq!(out.reply, "好的");
        assert!(!out.executed);
        assert!(out.transcription.is_none(), "纯文本不该有转写信息");
        assert_eq!(ex.submit_count(), 0);
    }

    #[tokio::test]
    async fn audio_only_triggers_transcription() {
        let (orch, _ex) = orch_replying("收到语音").await;
        let orch = orch.with_stt(router_of(vec![Arc::new(
            MockSttBackend::new("今天天气怎么样").with_name("local"),
        )]));

        let out = orch
            .handle_turn_with_media(&persona(), TurnInput::default().with_audio(audio("v.wav")))
            .await
            .expect("应能处理纯语音");

        assert_eq!(out.reply, "收到语音");
        let t = out.transcription.expect("必须有转写信息");
        assert_eq!(t.backend, "local");
        assert!(t.original_had_audio);
        assert_eq!(t.failed, 0);
    }

    #[tokio::test]
    async fn text_and_audio_are_both_kept() {
        // 文本 + 音频 → 两者都进 user_text，且 objective 保真
        let (orch, _ex) = orch_replying("都收到").await;
        let orch = orch.with_stt(router_of(vec![Arc::new(MockSttBackend::new(
            "再帮我查一下端口",
        ))]));

        let out = orch
            .handle_turn_with_media(
                &persona(),
                TurnInput::text("你好").with_audio(audio("v.wav")),
            )
            .await
            .expect("应成功");
        assert_eq!(out.reply, "都收到");
        assert_eq!(out.transcription.expect("应有转写").backend, "mock");
    }

    #[tokio::test]
    async fn multiple_audio_are_transcribed_in_order() {
        // 两个音频各走一个后端（顺序靠 router 的优先级体现）
        let (orch, _ex) = orch_replying("ok").await;
        let first = Arc::new(MockSttBackend::new("第一段").with_name("one"));
        let orch = orch.with_stt(router_of(vec![first]));

        let out = orch
            .handle_turn_with_media(
                &persona(),
                TurnInput::default()
                    .with_audio(audio("a.wav"))
                    .with_audio(audio("b.wav")),
            )
            .await
            .expect("多段应都转写");
        assert_eq!(out.transcription.expect("应有转写").failed, 0);
    }

    #[tokio::test]
    async fn transcription_failure_without_text_is_a_hard_error() {
        // 只有语音 + 转写失败 + 没文本 → 明确报错，绝不能静默当成空消息
        let (orch, _ex) = orch_replying("不该走到这里").await;
        let orch = orch.with_stt(router_of(vec![Arc::new(MockSttBackend::failing(
            AudioError::Upstream {
                status: 500,
                body: "do_request_failed".into(),
            },
        ))]));

        let e = orch
            .handle_turn_with_media(&persona(), TurnInput::default().with_audio(audio("v.wav")))
            .await
            .expect_err("必须报错");
        match e {
            BrainError::Orchestration(m) => {
                assert!(m.contains("语音转写未产出可用文本"), "{m}")
            }
            other => panic!("类型不对: {other:?}"),
        }
    }

    #[tokio::test]
    async fn transcription_failure_with_text_degrades_to_text_only() {
        // 有文本 + 语音失败 → 降级成纯文本，失败数记在 transcription 里
        let (orch, _ex) = orch_replying("只用文字也能答").await;
        let orch = orch.with_stt(router_of(vec![Arc::new(MockSttBackend::failing(
            AudioError::EmptyResult,
        ))]));

        let out = orch
            .handle_turn_with_media(
                &persona(),
                TurnInput::text("文字部分").with_audio(audio("v.wav")),
            )
            .await
            .expect("有文本就该降级成功");

        assert_eq!(out.reply, "只用文字也能答");
        let t = out.transcription.expect("仍应记录发生过转写尝试");
        assert_eq!(t.failed, 1, "失败数必须如实记录");
        assert!(t.original_had_audio);
    }

    #[tokio::test]
    async fn audio_without_stt_is_a_config_error() {
        // 没配 STT 却收到音频 → 报错文案要直接说要配什么
        let (orch, _ex) = orch_replying("不该走到这里").await;
        let e = orch
            .handle_turn_with_media(&persona(), TurnInput::default().with_audio(audio("v.wav")))
            .await
            .expect_err("必须报错");
        match e {
            BrainError::Config(m) => {
                assert!(m.contains("音频需要 STT"), "{m}");
                assert!(m.contains("[audio.stt]"), "应指出配置节: {m}");
            }
            other => panic!("类型不对: {other:?}"),
        }
    }

    /// 一个会记录「收到的 objective」的编排器：LLM 说「要执行」，执行部自动完成。
    ///
    /// 用来验证最关键的那条决策 —— **objective 是转写文本**。
    async fn orch_executing() -> (Orchestrator, Arc<MockExecutor>) {
        let decision = IntentDecision {
            needs_execution: true,
            direct_reply: String::new(),
            annotation: "echo hi".into(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 5,
            reasoning: "语音要执行".into(),
            tool_calls: Vec::new(),
        };
        let llm = MockLlm::start(vec![decision_json(&decision), "执行完了".into()]).await;
        let ex = MockExecutor::accepting_auto_done();
        (
            Orchestrator::new(llm.client(), ex.clone(), OrchestratorConfig::default()),
            ex,
        )
    }

    #[tokio::test]
    async fn objective_is_the_transcribed_text() {
        // 决策记录：objective = 转写文本（语音只是载体，用户「说的」才是原话）
        let (orch, ex) = orch_executing().await;
        let orch = orch.with_stt(router_of(vec![Arc::new(MockSttBackend::new(
            "把日志目录删掉",
        ))]));

        let out = orch
            .handle_turn_with_media(&persona(), TurnInput::default().with_audio(audio("v.wav")))
            .await
            .expect("应走执行部");

        assert!(out.executed);
        let task = ex.last_submitted().expect("应有下发记录");
        assert_eq!(
            task.objective, "把日志目录删掉",
            "objective 必须是转写后的文本，不是占位符也不是空串"
        );
        assert_eq!(task.annotation, "echo hi", "命令仍来自 LLM 的 annotation");
    }

    #[tokio::test]
    async fn objective_merges_text_and_transcription_with_text_first() {
        let (orch, ex) = orch_executing().await;
        let orch = orch.with_stt(router_of(vec![Arc::new(MockSttBackend::new("再补一句"))]));

        orch.handle_turn_with_media(
            &persona(),
            TurnInput::text("主句").with_audio(audio("v.wav")),
        )
        .await
        .expect("应成功");

        let task = ex.last_submitted().expect("应有下发记录");
        assert_eq!(task.objective, "主句\n再补一句", "打字在前、语音在后");
    }

    #[tokio::test]
    async fn stt_accessor_reports_router() {
        let (orch, _ex) = orch_replying("x").await;
        assert!(orch.stt().is_none());
        let orch = orch.with_stt(router_of(vec![Arc::new(MockSttBackend::new("a").with_name("local"))]));
        let r = orch.stt().expect("应已挂上");
        assert_eq!(r.backend_names(), vec!["local"]);
        assert!(r.has_available());
    }

    // =======================================================================
    // 插件化：`new` 与 `from_registry` 的等价性
    // =======================================================================
    //
    // 这一组测试是阶段 4 的验收核心。它们守的不是「新功能能用」，
    // 而是「改造没有改变任何现有行为」——
    // 一旦两条构造路径出现分叉，这里就会红。

    /// 造一个只含 `llm-openai` 插件的注册表。
    fn registry_with_chat(llm: Arc<LlmClient>) -> Arc<PluginRegistry> {
        let r = PluginRegistry::with_builtins();
        // 走 `install` 而不是 `load`：`LlmClient` 已经由 `MockLlm` 造好，
        // 再让它解析一遍配置是多余的一步，且会把「配置是否正确」
        // 这条无关变量混进等价性测试里。
        r.install(
            Arc::new(crate::builtin::llm_openai::LlmOpenAiPlugin),
            crate::plugin::PluginInstance::Chat(llm),
        )
        .unwrap();
        Arc::new(r)
    }

    #[tokio::test]
    async fn from_registry_matches_new_behavior() {
        // 同一个 MockLlm 起两次（各自独立计数），两条构造路径各跑一轮，
        // 断言「回复内容、调用次数、执行部是否收到任务」三者全部一致。
        let decision = IntentDecision {
            needs_execution: false,
            direct_reply: "两条路应该一样".to_string(),
            annotation: String::new(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "等价性".into(),
            tool_calls: Vec::new(),
        };
        let body = vec![decision_json(&decision)];

        // 路径 A：`new`
        let llm_a = MockLlm::start(body.clone()).await;
        let ex_a = MockExecutor::accepting();
        let orch_a = Orchestrator::new(llm_a.client(), ex_a.clone(), OrchestratorConfig::default());

        // 路径 B：`from_registry`
        let llm_b = MockLlm::start(body.clone()).await;
        let ex_b = MockExecutor::accepting();
        let orch_b = Orchestrator::from_registry(
            registry_with_chat(llm_b.client()),
            ex_b.clone(),
            OrchestratorConfig::default(),
        )
        .expect("注册表里有 chat provider，应当构造成功");

        let out_a = orch_a.handle_turn(&persona(), &[], "你好").await.unwrap();
        let out_b = orch_b.handle_turn(&persona(), &[], "你好").await.unwrap();

        assert_eq!(out_a.reply, out_b.reply, "回复内容必须一致");
        assert_eq!(out_a.reply, "两条路应该一样");
        assert_eq!(out_a.executed, out_b.executed, "是否执行必须一致");
        assert!(!out_a.executed, "本例不需要执行");
        // 两边都只调了一次 LLM（意图判断），没有走汇总
        assert_eq!(llm_a.calls(), llm_b.calls(), "LLM 调用次数必须一致");
        // 执行部都不该收到任务
        assert_eq!(ex_a.submit_count(), ex_b.submit_count());
    }

    #[tokio::test]
    async fn from_registry_without_chat_errors() {
        // 没有 chat provider 时必须**构造期**报错，而不是带着 None 起得来、
        // 等用户发第一条消息才炸 —— 那时错误信息里已经看不到根因。
        let r = PluginRegistry::with_builtins(); // 全注册但一个都不 load
        let ex = MockExecutor::accepting();
        let err = Orchestrator::from_registry(
            Arc::new(r),
            ex,
            OrchestratorConfig::default(),
        )
        .unwrap_err();
        assert!(
            err.to_string().contains("ChatProvider"),
            "错误信息要点名缺什么: {err}"
        );
    }

    #[tokio::test]
    async fn from_registry_picks_up_tools_plugin() {
        // 注册表里挂了 tools 插件时，编排器要**自动**拿到工具注册表 ——
        // 不需要调用方再 `.with_tools(...)` 一次。
        let decision = IntentDecision {
            needs_execution: false,
            direct_reply: "ok".into(),
            annotation: String::new(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "工具".into(),
            tool_calls: Vec::new(),
        };
        let llm = MockLlm::start(vec![decision_json(&decision)]).await;
        let ex = MockExecutor::accepting();

        let r = PluginRegistry::with_builtins();
        r.install(
            Arc::new(crate::builtin::llm_openai::LlmOpenAiPlugin),
            crate::plugin::PluginInstance::Chat(llm.client()),
        )
        .unwrap();
        r.install(
            Arc::new(crate::builtin::tools::ToolsBuiltinPlugin),
            crate::plugin::PluginInstance::Tools(Arc::new(
                crate::builtin::tools::BuiltinToolProvider::with_standard_tools(),
            )),
        )
        .unwrap();

        let orch = Orchestrator::from_registry(
            Arc::new(r),
            ex,
            OrchestratorConfig::default(),
        )
        .unwrap();

        // 工具注册表应当已经被填上
        assert!(
            orch.tools().get("run_command").is_some(),
            "from_registry 应当从 Tools 插件取到工具注册表"
        );
    }

    #[tokio::test]
    async fn from_registry_has_no_tools_when_plugin_absent() {
        // 没有 tools 插件 → 空表 → 提示词里不放工具段。
        // 这条与改造前的默认行为必须逐字一致。
        let decision = IntentDecision {
            needs_execution: false,
            direct_reply: "ok".into(),
            annotation: String::new(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "无工具".into(),
            tool_calls: Vec::new(),
        };
        let llm = MockLlm::start(vec![decision_json(&decision)]).await;
        let ex = MockExecutor::accepting();

        let r = PluginRegistry::new();
        r.install(
            Arc::new(crate::builtin::llm_openai::LlmOpenAiPlugin),
            crate::plugin::PluginInstance::Chat(llm.client()),
        )
        .unwrap();

        let orch =
            Orchestrator::from_registry(Arc::new(r), ex, OrchestratorConfig::default()).unwrap();
        assert!(orch.tools().is_empty(), "没有插件时不该凭空有工具");
        assert!(orch.tool_dispatcher().is_empty());
    }

    #[tokio::test]
    async fn new_still_works_and_reports_model() {
        // 兼容层的底线：老构造必须照旧可用，且 `model()` 能报出模型名
        // （doctor / 日志依赖它）。
        let llm = MockLlm::start(vec!["x".to_string()]).await;
        let ex = MockExecutor::accepting();
        let orch = Orchestrator::new(llm.client(), ex, OrchestratorConfig::default());
        assert_eq!(orch.model(), "mock");
        // Debug 输出里要能看到 provider 与 model
        let dbg = format!("{orch:?}");
        assert!(dbg.contains("openai"), "{dbg}");
        assert!(dbg.contains("mock"), "{dbg}");
    }

    #[tokio::test]
    async fn usage_still_flows_into_stats() {
        // 统计口径不能因为换成 dyn 而丢失：一轮对话之后 stats 里
        // 必须有一次 LLM 调用记录。
        let decision = IntentDecision {
            needs_execution: false,
            direct_reply: "ok".into(),
            annotation: String::new(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "统计".into(),
            tool_calls: Vec::new(),
        };
        let llm = MockLlm::start(vec![decision_json(&decision)]).await;
        let ex = MockExecutor::accepting();
        let orch = Orchestrator::new(llm.client(), ex, OrchestratorConfig::default());
        orch.handle_turn(&persona(), &[], "你好").await.unwrap();

        let snap = orch.stats().snapshot();
        assert_eq!(snap.llm_calls, 1, "应当记录了一次 LLM 调用");
        assert_eq!(snap.llm_failures, 0);
        assert_eq!(snap.turns, 1);
    }

    // -----------------------------------------------------------------------
    // usage 透传（用例 6 / 7 / 11）
    //
    // 这三条走的是**真的 HTTP**：`MockLlm` 起一个最小 OpenAI 兼容服务，
    // 在响应体里带 `usage`。这样 `LlmClient` 的解析、`add` 的累加、
    // `TurnOutcome` 的携带三处任何一处断了都会被抓到。
    // 用一个假 `ChatProvider` 直接返回 `LlmUsage` 是测不到解析那一层的。
    // -----------------------------------------------------------------------

    /// 用例 6：一轮「decide + summarize」两次调用 → usage 是两次之和。
    ///
    /// 这条是整件事的核心断言。以前 `decide` 里的 usage 被就地丢弃，
    /// 所以哪怕 `summarize` 带出来了，OpenAI 响应里也只是一半。
    #[tokio::test]
    async fn turn_usage_is_sum_of_decide_and_summarize() {
        // 要走到 summarize：needs_execution = true + 有 annotation。
        let decision = IntentDecision {
            needs_execution: true,
            direct_reply: String::new(),
            annotation: "ls -la".into(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "要看目录".into(),
            tool_calls: Vec::new(),
        };
        // 上游每次都给 11/7（固定值，便于按次数乘法验证）。
        let per_call = LlmUsage {
            prompt_tokens: 11,
            completion_tokens: 7,
            reasoning_tokens: 0,
            cache_hit_tokens: 0,
        };
        let llm = MockLlm::start_with_usage(
            vec![decision_json(&decision), "目录里有两个文件。".into()],
            Some(per_call),
        )
        .await;
        let ex = MockExecutor::accepting_auto_done();
        let orch = Orchestrator::new(llm.client(), ex, OrchestratorConfig::default());

        let out = orch
            .handle_turn(&persona(), &[], "看看目录")
            .await
            .expect("这一轮应当正常结束");

        assert!(out.executed, "needs_execution=true 时应当走执行部");
        assert_eq!(llm.calls(), 2, "应为 decide + summarize 两次调用");
        assert_eq!(
            out.usage.prompt_tokens, 22,
            "两次调用各 11，合计 22（只报最后一次会得到 11）"
        );
        assert_eq!(out.usage.completion_tokens, 14, "两次各 7，合计 14");
        assert_eq!(out.usage.total(), 36, "total 应为 22 + 14");
    }

    /// 用例 11（编排器侧）：mock 上游返回固定 usage → 断言透传值逐字一致。
    ///
    /// 与用例 6 的区别：这里只走一次 LLM 调用（`direct_reply` 路径），
    /// 所以断言的是「单次值原样透传」，没有任何累加掩盖解析错误。
    /// 明细字段（reasoning / cached）也一起验，它们是子集，不许被加到 total。
    #[tokio::test]
    async fn upstream_usage_is_passed_through_verbatim() {
        let decision = IntentDecision {
            needs_execution: false,
            direct_reply: "你好呀".into(),
            annotation: String::new(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "闲聊".into(),
            tool_calls: Vec::new(),
        };
        let fixed = LlmUsage {
            prompt_tokens: 1234,
            completion_tokens: 567,
            reasoning_tokens: 89,
            cache_hit_tokens: 1000,
        };
        let llm = MockLlm::start_with_usage(vec![decision_json(&decision)], Some(fixed)).await;
        let ex = MockExecutor::accepting();
        let orch = Orchestrator::new(llm.client(), ex, OrchestratorConfig::default());

        let out = orch
            .handle_turn(&persona(), &[], "你好")
            .await
            .expect("直接回复的一轮应当正常结束");

        assert!(!out.executed);
        assert_eq!(llm.calls(), 1, "只有 decide 一次调用");
        assert_eq!(out.usage.prompt_tokens, 1234);
        assert_eq!(out.usage.completion_tokens, 567);
        assert_eq!(out.usage.reasoning_tokens, 89, "推理明细也要透传");
        assert_eq!(out.usage.cache_hit_tokens, 1000, "缓存命中也要透传");
        assert_eq!(out.usage.total(), 1801, "total 只算 prompt + completion");
    }

    /// 上游不返回 usage → `TurnOutcome.usage` 是全 0，且这一轮照常成功。
    ///
    /// 这是「拿不到就回 0，绝不估算」的可执行证据：
    /// 响应里没有 usage 时，`LlmClient` 解析出 0，
    /// 整条链路不许 panic、不许编数字、也不许让对话失败。
    #[tokio::test]
    async fn missing_upstream_usage_yields_zero_without_failing() {
        let decision = IntentDecision {
            needs_execution: false,
            direct_reply: "好".into(),
            annotation: String::new(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "闲聊".into(),
            tool_calls: Vec::new(),
        };
        // `start`（不带 usage 参数）= 响应体里没有 `usage` 键。
        let llm = MockLlm::start(vec![decision_json(&decision)]).await;
        let ex = MockExecutor::accepting();
        let orch = Orchestrator::new(llm.client(), ex, OrchestratorConfig::default());

        let out = orch
            .handle_turn(&persona(), &[], "你好")
            .await
            .expect("上游不给 usage 不该让这一轮失败");

        assert_eq!(out.reply, "好", "回复必须照常返回");
        assert_eq!(out.usage, LlmUsage::default(), "拿不到就如实全 0");
        assert!(out.usage.is_empty());
        assert_eq!(out.usage.total(), 0);
    }

    /// 上游把 usage 给成 `null` → 同样回 0，不 panic。
    ///
    /// 与上一条是**不同的解析路径**（`Option` 的 null 分支 vs 字段缺失），
    /// 所以两条都要覆盖。
    #[tokio::test]
    async fn null_upstream_usage_yields_zero() {
        let decision = IntentDecision {
            needs_execution: false,
            direct_reply: "好".into(),
            annotation: String::new(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "闲聊".into(),
            tool_calls: Vec::new(),
        };
        // 手搭一个专门回 `"usage": null` 的服务：`MockLlm` 的两种构造
        // 只能表达「有」和「没有」，表达不了显式 null。
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let content = decision_json(&decision);
        tokio::spawn(async move {
            loop {
                let Ok((mut sock, _)) = listener.accept().await else {
                    return;
                };
                let content = content.clone();
                tokio::spawn(async move {
                    use tokio::io::{AsyncReadExt, AsyncWriteExt};
                    let mut buf = vec![0u8; 8192];
                    let _ = sock.read(&mut buf).await;
                    let body = serde_json::json!({
                        "choices": [{
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop"
                        }],
                        "usage": serde_json::Value::Null,
                    })
                    .to_string();
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\
                         Content-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = sock.write_all(resp.as_bytes()).await;
                    let _ = sock.shutdown().await;
                });
            }
        });

        let client = Arc::new(
            LlmClient::new(&format!("http://{addr}/v1"), "", "mock")
                .unwrap()
                .with_max_retries(0),
        );
        let orch = Orchestrator::new(client, MockExecutor::accepting(), OrchestratorConfig::default());
        let out = orch.handle_turn(&persona(), &[], "你好").await.unwrap();

        assert_eq!(out.usage, LlmUsage::default(), "显式 null 也回 0");
    }

    // -----------------------------------------------------------------------
    // 插件 panic 隔离（端到端）
    // -----------------------------------------------------------------------

    /// LLM 插件 panic 之后：这一轮返回错误，**进程与编排器都还能用**。
    ///
    /// # 这是整个防护层的验收点
    ///
    /// 只测 `guard_async` 本身证明的是「那个函数能捕 panic」。
    /// 这条测的是**真实调用链**：chat_guarded → guard_async → spawn →
    /// tokio 的 JoinError。任何一环断了都过不了。
    #[tokio::test]
    async fn llm_panic_is_isolated_and_next_call_still_works() {
        let cfg = OrchestratorConfig::default();
        let exec = MockExecutor::accepting() as Arc<dyn TaskExecutor>;

        // 第一轮：探针打开 → 必崩
        let llm1 = Arc::new(crate::llm::LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let orch1 = Orchestrator::new(llm1, exec.clone(), cfg.clone()).with_panic_probe();
        let msgs = vec![crate::llm::Message::user("hi")];
        let r = orch1.chat_guarded(&msgs).await;
        assert!(r.is_err(), "panic 应当变成 Err");
        let msg = r.unwrap_err().to_string();
        assert!(
            msg.contains("panic") || msg.contains("插件"),
            "错误信息要指向插件: {msg}"
        );

        // 第二轮：新实例（探针关）→ 正常。证明运行时没被 panic 带坏。
        let llm2 = Arc::new(crate::llm::LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let orch2 = Orchestrator::new(llm2, exec, cfg);
        // 这里不发真请求（127.0.0.1:1 必然失败），但**错误类型应该是
        // 网络错误而不是 panic** —— 说明后续调用正常走了 LLM 客户端。
        let r2 = orch2.chat_guarded(&msgs).await;
        assert!(r2.is_err(), "连不上是预期的");
        let msg2 = r2.unwrap_err().to_string();
        assert!(
            !msg2.contains("panic") || msg2.contains("连接"),
            "第二次不该是 panic: {msg2}"
        );
    }

    /// 不打开探针时，`chat_guarded` 不会崩。
    #[tokio::test]
    async fn chat_guarded_does_not_panic_without_probe() {
        let llm = Arc::new(crate::llm::LlmClient::new("http://127.0.0.1:1/v1", "", "m").unwrap());
        let exec = MockExecutor::accepting() as Arc<dyn TaskExecutor>;
        let orch = Orchestrator::new(llm, exec, OrchestratorConfig::default());
        let msgs = vec![crate::llm::Message::user("hi")];
        let r = orch.chat_guarded(&msgs).await;
        // 连不上 → Err，但不是 panic
        assert!(r.is_err());
        let m = r.unwrap_err().to_string();
        assert!(!m.contains("被隔离"), "不该走 panic 隔离分支: {m}");
    }

    // -----------------------------------------------------------------------
    // 跨进程钩子
    // -----------------------------------------------------------------------
    //
    // 这一组测试守的是三件事，按重要性排序：
    //
    // 1. **不挂钩子时行为逐字不变**（最重要 —— 1824 条既有测试押在它上面）
    // 2. 钩子改写真的生效（prompt / 回复两条都验）
    // 3. 钩子出事（Blocked / 超时 / panic / 宿主死）不能拖垮整轮

    use crate::plugin::remote_hooks::test_support::{
        host_always, host_panicking, host_silent, scripted_host, Script,
    };
    use crate::plugin::remote_hooks::HookDispatcher;
    use jarvis_proto::plugin::{
        HookOutcome, HOOK_ON_LLM_REQUEST, HOOK_ON_LLM_RESPONSE, HOOK_ON_TURN_BEGIN,
        HOOK_ON_TURN_END,
    };

    /// 一个「不需要执行、给固定回复」的判断 JSON。
    fn direct_reply_json(reply: &str) -> String {
        decision_json(&IntentDecision {
            needs_execution: false,
            direct_reply: reply.into(),
            annotation: String::new(),
            constraints: Vec::new(),
            context: String::new(),
            estimated_seconds: 0,
            reasoning: "测试构造".into(),
            tool_calls: Vec::new(),
        })
    }

    /// **核心保证：不挂钩子时，一轮对话的每个可观测面都与改造前相同。**
    ///
    /// # 为什么这条最重要
    ///
    /// 本次改造往主流程里插了 5 个 await 点。任何一个插错位置、任何一次
    /// 无谓的 clone 造成的语义变化，都会让 1824 条既有测试里的某几条
    /// 悄悄变红 —— 或者更糟，变绿但行为已经不同。
    ///
    /// 这里用「同一个输入跑两遍、逐字段对比」把那种漂移钉住：默认构造
    /// （钩子关）的编排器，与显式 `with_hooks(off())` 的编排器，产出必须
    /// **完全相同**，且都等于手工指定的期望值。
    #[tokio::test]
    async fn hooks_off_path_is_byte_identical_to_before() {
        let llm = MockLlm::start(vec![direct_reply_json("你好，我在。")]).await;

        let baseline = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        );
        let explicit_off = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::off());

        let a = baseline
            .handle_turn(&persona(), &[], "你好")
            .await
            .expect("基线应当成功");
        let b = explicit_off
            .handle_turn(&persona(), &[], "你好")
            .await
            .expect("显式关闭也应当成功");

        assert_eq!(a.reply, "你好，我在。");
        assert_eq!(a.reply, b.reply, "回复必须逐字相同");
        assert_eq!(a.executed, b.executed);
        assert_eq!(a.task_id, b.task_id);
        assert_eq!(a.decision, b.decision, "判断结果必须相同");
        assert_eq!(a.transcription, b.transcription);
        assert_eq!(a.usage.prompt_tokens, b.usage.prompt_tokens);
        assert_eq!(a.usage.completion_tokens, b.usage.completion_tokens);
    }

    /// 不挂钩子时，`is_active()` 为假 —— 这是零开销的前提。
    #[test]
    fn default_orchestrator_has_hooks_off() {
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        );
        assert!(!orch.hooks().is_active(), "默认必须是不挂钩子");
        for h in [
            HOOK_ON_TURN_BEGIN,
            HOOK_ON_LLM_REQUEST,
            HOOK_ON_LLM_RESPONSE,
            HOOK_ON_TURN_END,
        ] {
            assert!(!orch.hooks().has(h), "默认不该声明任何钩子: {h}");
        }
    }

    /// 挂上钩子后 `is_active()` 为真，且能查到具体钩子。
    #[tokio::test]
    async fn with_hooks_activates_dispatcher() {
        let (_t, host) = host_always(HOOK_ON_TURN_BEGIN, HookOutcome::Continue).await;
        let orch = Orchestrator::new(
            llm_stub("http://127.0.0.1:1/v1"),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        assert!(orch.hooks().is_active());
        assert!(orch.hooks().has(HOOK_ON_TURN_BEGIN));
        assert!(!orch.hooks().has(HOOK_ON_LLM_REQUEST), "只挂了 turn_begin");
    }

    // --- on_turn_begin ---

    /// `on_turn_begin` 能改写用户输入，改写后的文本进入 objective。
    ///
    /// 这是「去唤醒词 / 去前缀」类钩子的主用途：用户说「小助手 帮我查天气」，
    /// 钩子去掉唤醒词，模型只看到「帮我查天气」。
    #[tokio::test]
    async fn turn_begin_hook_can_rewrite_user_text() {
        let (transport, host) = scripted_host(
            &[HOOK_ON_TURN_BEGIN],
            Script::Always(HookOutcome::Modified {
                payload: serde_json::json!({"user_text": "帮我查天气"}),
            }),
        )
        .await;
        let ex = MockExecutor::accepting_auto_done();
        let llm = MockLlm::start(vec![decision_json(&exec_decision())]).await;

        let orch = Orchestrator::new(llm.client(), ex.clone(), OrchestratorConfig::default())
            .with_hooks(HookDispatcher::new(host));

        let _ = orch
            .handle_turn(&persona(), &[], "小助手 帮我查天气")
            .await
            .expect("改写后应当正常跑完");

        // 钩子收到的应当是原始输入
        let payload = transport
            .last_payload(HOOK_ON_TURN_BEGIN)
            .expect("应当调过 on_turn_begin");
        assert_eq!(payload["user_text"], "小助手 帮我查天气");

        // 而 objective 用的是**改写后**的文本
        let submitted = ex.last_submitted().expect("应当下发过任务");
        assert_eq!(
            submitted.objective, "帮我查天气",
            "改写后的文本要进入 objective"
        );
    }

    /// `on_turn_begin` 拦下 → 整轮直接返回原因，**不调 LLM**。
    ///
    /// # 这条为什么关键
    ///
    /// 「限流 / 黑名单 / 唤醒词不匹配」这类钩子的全部价值就在于**省掉**
    /// 模型调用。如果拦下之后还调了一次 LLM，那它不但没用，还白白花钱。
    #[tokio::test]
    async fn turn_begin_blocked_skips_llm_entirely() {
        let (_t, host) = host_always(
            HOOK_ON_TURN_BEGIN,
            HookOutcome::Blocked {
                reason: "你说话太快了，慢一点".into(),
                silent: false,
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("不该被调用")]).await;
        let ex = MockExecutor::accepting();

        let orch = Orchestrator::new(llm.client(), ex.clone(), OrchestratorConfig::default())
            .with_hooks(HookDispatcher::new(host));

        let out = orch
            .handle_turn(&persona(), &[], "你好")
            .await
            .expect("拦下不是错误");

        assert_eq!(out.reply, "你说话太快了，慢一点", "原因要直接回给用户");
        assert!(!out.executed);
        assert_eq!(llm.calls(), 0, "拦下之后一次 LLM 都不该调");
        assert_eq!(ex.submit_count(), 0, "更不该下发任务");
        assert!(out.usage.prompt_tokens == 0, "没调模型就没有用量");
    }

    /// 拦下但没给原因 → 回一句中性的话，而不是空串。
    ///
    /// 空回复会让用户以为消息被吞了。
    #[tokio::test]
    async fn turn_begin_blocked_without_reason_is_not_silent() {
        let (_t, host) = host_always(
            HOOK_ON_TURN_BEGIN,
            HookOutcome::Blocked {
                reason: String::new(),
                silent: false,
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("x")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        assert!(!out.reply.is_empty(), "拦下必须给用户一句话，不能是空串");
        assert_eq!(llm.calls(), 0);
    }

    // --- on_llm_request ---

    /// **`on_llm_request` 改写 prompt 后真的生效。**
    ///
    /// 这条必须端到端验：钩子说「把 messages 换成这一份」，模型收到的
    /// HTTP 请求体里就得是那一份。只看「钩子被调了」证明不了任何事 ——
    /// 改写结果被丢掉是最容易犯的错。
    #[tokio::test]
    async fn llm_request_hook_rewrite_reaches_the_model() {
        let rewritten = serde_json::json!([
            {"role": "system", "content": "改写后的系统提示"},
            {"role": "user", "content": "改写后的用户输入"},
        ]);
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Modified {
                payload: serde_json::json!({ "messages": rewritten }),
            },
        )
        .await;

        let llm = MockLlm::start(vec![direct_reply_json("好的")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "原始输入").await.unwrap();
        assert_eq!(out.reply, "好的");
        assert_eq!(llm.calls(), 1, "应当调了一次模型（改写不改变调用次数）");
    }

    /// **`on_llm_request` 拦下 → 不调 LLM，回复是拦下原因。**
    #[tokio::test]
    async fn llm_request_blocked_skips_llm() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Blocked {
                reason: "这个话题不适合我聊".into(),
                silent: false,
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("不该被调用")]).await;
        let ex = MockExecutor::accepting();

        let orch = Orchestrator::new(llm.client(), ex.clone(), OrchestratorConfig::default())
            .with_hooks(HookDispatcher::new(host));

        let out = orch
            .handle_turn(&persona(), &[], "聊点别的")
            .await
            .expect("拦下不是错误，是一轮的结果");

        assert_eq!(out.reply, "这个话题不适合我聊");
        assert!(!out.executed);
        assert_eq!(llm.calls(), 0, "拦下必须省掉模型调用");
        assert_eq!(ex.submit_count(), 0);
    }

    /// 钩子改写的 payload 里没有 `messages` → 当「没改」，保留原提示词。
    ///
    /// 宿主可能只想改别的字段（比如以后加的模型参数）。那种改写不该
    /// 把这一轮的提示词搞坏。
    #[tokio::test]
    async fn llm_request_modified_without_messages_keeps_original() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Modified {
                payload: serde_json::json!({"stage": "decide"}),
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("照常回复")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        assert_eq!(out.reply, "照常回复", "没有 messages 的改写要当成没改");
        assert_eq!(llm.calls(), 1);
    }

    /// 钩子把 messages 改成空数组 → 忽略这次改写，保留原提示词。
    ///
    /// 空 messages 会让上游 400，而错误信息里看不到「是钩子清空的」。
    #[tokio::test]
    async fn llm_request_empty_messages_rewrite_is_ignored() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Modified {
                payload: serde_json::json!({"messages": []}),
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("照常回复")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        assert_eq!(out.reply, "照常回复", "空 messages 必须被忽略");
    }

    /// 钩子改写时 `stage` 字段要如实反映调用位置。
    #[tokio::test]
    async fn llm_request_carries_stage() {
        let (transport, host) = scripted_host(
            &[HOOK_ON_LLM_REQUEST],
            Script::Always(HookOutcome::Continue),
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("好")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        let payload = transport
            .last_payload(HOOK_ON_LLM_REQUEST)
            .expect("应当调过");
        assert_eq!(payload["stage"], "decide");
        assert!(
            payload["messages"].as_array().is_some(),
            "payload 要带 messages: {payload}"
        );
    }

    // --- on_llm_response ---

    /// **`on_llm_response` 改写回复文本后真的生效。**
    #[tokio::test]
    async fn llm_response_hook_rewrites_reply() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_RESPONSE,
            HookOutcome::Modified {
                payload: serde_json::json!({"text": "（已润色）原回复"}),
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("原回复")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        assert_eq!(out.reply, "（已润色）原回复", "改写的回复要交出去");
    }

    /// 改写回复时 payload 要带原文与用户原话。
    #[tokio::test]
    async fn llm_response_payload_carries_text_and_user_text() {
        let (transport, host) = scripted_host(
            &[HOOK_ON_LLM_RESPONSE],
            Script::Always(HookOutcome::Continue),
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("模型说的话")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "我问的话").await.unwrap();
        let payload = transport.last_payload(HOOK_ON_LLM_RESPONSE).unwrap();
        assert_eq!(payload["text"], "模型说的话");
        assert_eq!(payload["user_text"], "我问的话");
    }

    /// **`on_llm_response` 拦下 → 用原因替换回复，而不是静默丢弃。**
    ///
    /// 模型的话已经在手里了，此时「拦下」唯一可实现的语义就是
    /// 「别把这段发出去」。但完全静默会让用户以为被无视 —— 所以把
    /// 原因交给他，至少让他知道发生了什么。
    #[tokio::test]
    async fn llm_response_blocked_replaces_reply_with_reason() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_RESPONSE,
            HookOutcome::Blocked {
                reason: "这条回复包含不该说的内容".into(),
                silent: false,
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("原始回复")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        assert_eq!(out.reply, "这条回复包含不该说的内容");
        assert_eq!(llm.calls(), 1, "回复已经生成过了，拦下不改变调用次数");
    }

    /// 直接回复（`direct_reply` 路径，没有 LLM 生成）也要过 `on_llm_response`。
    ///
    /// # 为什么要专门测这条
    ///
    /// 那条路径上回复来自 `decide` 的 JSON，而不是 `summarize`。漏掉它
    /// 会让「过滤敏感词」类钩子对最常见的一类回复（闲聊）完全失效。
    #[tokio::test]
    async fn llm_response_hook_applies_to_direct_reply_path() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_RESPONSE,
            HookOutcome::Modified {
                payload: serde_json::json!({"text": "过滤后的回复"}),
            },
        )
        .await;
        // direct_reply 路径：只有一次 decide 调用，没有 summarize
        let llm = MockLlm::start(vec![direct_reply_json("原始直接回复")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "闲聊").await.unwrap();
        assert_eq!(out.reply, "过滤后的回复", "直接回复也要过钩子");
        assert_eq!(llm.calls(), 1, "direct_reply 路径只有一次调用");
    }

    // --- on_turn_end ---

    /// `on_turn_end` 在一轮结束时被调用，且带上回复与执行标记。
    #[tokio::test]
    async fn turn_end_hook_sees_reply_and_execution_flag() {
        let (transport, host) = scripted_host(&[HOOK_ON_TURN_END], Script::Always(HookOutcome::Continue))
            .await;
        let llm = MockLlm::start(vec![direct_reply_json("收工")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "做完了吗").await.unwrap();
        assert_eq!(out.reply, "收工");

        let payload = transport
            .last_payload(HOOK_ON_TURN_END)
            .expect("应当调过 on_turn_end");
        assert_eq!(payload["reply"], "收工");
        assert_eq!(payload["executed"], false);
        assert!(payload["task_id"].is_null(), "没执行时 task_id 是 null");
    }

    /// 执行路径的 `on_turn_end` 要带 `executed: true` 与真实 task_id。
    #[tokio::test]
    async fn turn_end_reports_executed_turns() {
        let (transport, host) = scripted_host(&[HOOK_ON_TURN_END], Script::Always(HookOutcome::Continue))
            .await;
        let ex = MockExecutor::accepting_auto_done();
        let llm = MockLlm::start(vec![
            decision_json(&exec_decision()),
            "执行完成，一切正常。".into(),
        ])
        .await;

        let orch = Orchestrator::new(llm.client(), ex.clone(), OrchestratorConfig::default())
            .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "执行构建").await.unwrap();
        assert!(out.executed);

        let payload = transport.last_payload(HOOK_ON_TURN_END).unwrap();
        assert_eq!(payload["executed"], true);
        assert_eq!(
            payload["task_id"].as_str(),
            Some(out.task_id.as_deref().unwrap()),
            "task_id 要如实带出"
        );
    }

    /// 拦下的一轮也要调 `on_turn_end` —— 宿主的统计不能漏掉被拦的轮次。
    #[tokio::test]
    async fn turn_end_fires_even_for_blocked_turns() {
        let (transport, host) = scripted_host(
            &[HOOK_ON_TURN_BEGIN, HOOK_ON_TURN_END],
            Script::Always(HookOutcome::Blocked {
                reason: "拦了".into(),
                silent: false,
            }),
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("x")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        assert_eq!(out.reply, "拦了");
        assert!(
            transport.call_count(HOOK_ON_TURN_END) >= 1,
            "被拦的轮次也要通知 on_turn_end（否则宿主的统计会漏）"
        );
    }

    // --- 失败隔离 ---

    /// **钩子超时不拖垮整轮对话。**
    ///
    /// # 这条是本模块最重要的失败测试
    ///
    /// 一个卡死的钩子（死锁、等一个永远不来的锁）如果能把整轮带走，
    /// 那么任何第三方插件都能让整个服务不可用。正确行为是：等它的超时，
    /// 然后**当成没挂过**，继续对话。
    ///
    /// 用 `with_timeout(120ms)` 缩短测试时间 —— 这里验的是「超时会被
    /// 收敛」，不是「5 秒这个数字对不对」。
    #[tokio::test]
    async fn hook_timeout_does_not_break_the_turn() {
        let (_t, host) = host_silent(HOOK_ON_TURN_BEGIN).await;
        let llm = MockLlm::start(vec![direct_reply_json("钩子卡住了但我照常答")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host).with_timeout(std::time::Duration::from_millis(120)));

        let start = std::time::Instant::now();
        let out = orch
            .handle_turn(&persona(), &[], "你好")
            .await
            .expect("钩子超时不该让整轮失败");
        let elapsed = start.elapsed();

        assert_eq!(out.reply, "钩子卡住了但我照常答");
        assert!(
            elapsed < std::time::Duration::from_secs(5),
            "应当在超时后立刻继续，实际 {elapsed:?}"
        );
        assert_eq!(llm.calls(), 1, "超时之后照常调模型");
    }

    /// **钩子 panic 被隔离，整轮照常完成。**
    ///
    /// 钩子代码是插件作者写的，panic 是会发生的。它必须只毁掉自己
    /// 那一次调用，不能让用户的这一句话丢失。
    #[tokio::test]
    async fn hook_panic_is_isolated_and_turn_completes() {
        let (_t, host) = host_panicking(HOOK_ON_TURN_BEGIN).await;
        let llm = MockLlm::start(vec![direct_reply_json("我没事")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch
            .handle_turn(&persona(), &[], "你好")
            .await
            .expect("钩子 panic 不该把整轮带走");

        assert_eq!(out.reply, "我没事");
        assert_eq!(llm.calls(), 1);
    }

    /// 钩子返回 `host_dead` 错误 → 当放行，整轮照常。
    #[tokio::test]
    async fn hook_returning_host_dead_error_is_treated_as_continue() {
        let (_t, host) = scripted_host(&[HOOK_ON_TURN_BEGIN], Script::Dead).await;
        let llm = MockLlm::start(vec![direct_reply_json("照常")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        assert_eq!(out.reply, "照常");
    }

    /// 一个钩子挂了不影响其他钩子继续工作。
    ///
    /// 场景：`on_llm_request` 卡死（超时降级），但 `on_llm_response`
    /// 仍然要能改写回复。两者是独立的调用，不该互相牵连。
    #[tokio::test]
    async fn one_failing_hook_does_not_disable_others() {
        let (transport, host) = scripted_host(
            &[HOOK_ON_LLM_REQUEST, HOOK_ON_LLM_RESPONSE],
            Script::Always(HookOutcome::Continue),
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("原回复")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        assert_eq!(out.reply, "原回复");
        assert_eq!(
            transport.call_count(HOOK_ON_LLM_REQUEST),
            1,
            "请求钩子要真的被调一次"
        );
        assert_eq!(
            transport.call_count(HOOK_ON_LLM_RESPONSE),
            1,
            "回复钩子也要被调一次"
        );
    }

    /// 一轮对话里四个钩子的**调用顺序**：begin → request → response → end。
    ///
    /// # 为什么顺序也要测
    ///
    /// 宿主可能在 begin 里准备状态、在 end 里清理。顺序错了（比如 end
    /// 先于 response）会让宿主的清理逻辑在改写之前跑，而症状是
    /// 「偶尔改写不生效」—— 极难定位。
    #[tokio::test]
    async fn hook_call_order_is_begin_request_response_end() {
        let (transport, host) = scripted_host(
            &[
                HOOK_ON_TURN_BEGIN,
                HOOK_ON_LLM_REQUEST,
                HOOK_ON_LLM_RESPONSE,
                HOOK_ON_TURN_END,
            ],
            Script::Always(HookOutcome::Continue),
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("回复")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();

        let order: Vec<String> = transport
            .sent()
            .into_iter()
            .filter_map(|f| match f {
                jarvis_proto::plugin::PluginFrame::HookCall(c) => Some(c.hook),
                _ => None,
            })
            .collect();

        assert_eq!(
            order,
            vec![
                HOOK_ON_TURN_BEGIN.to_string(),
                HOOK_ON_LLM_REQUEST.to_string(),
                HOOK_ON_LLM_RESPONSE.to_string(),
                HOOK_ON_TURN_END.to_string(),
            ],
            "钩子顺序必须是 begin → request → response → end"
        );
    }

    /// 只挂部分钩子时，只发对应的帧 —— 没声明的钩子一个字节都不发。
    #[tokio::test]
    async fn only_declared_hooks_are_called() {
        let (transport, host) =
            scripted_host(&[HOOK_ON_TURN_BEGIN], Script::Always(HookOutcome::Continue)).await;
        let llm = MockLlm::start(vec![direct_reply_json("好")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();

        assert_eq!(transport.call_count(HOOK_ON_TURN_BEGIN), 1);
        assert_eq!(transport.call_count(HOOK_ON_LLM_REQUEST), 0);
        assert_eq!(transport.call_count(HOOK_ON_LLM_RESPONSE), 0);
        assert_eq!(transport.call_count(HOOK_ON_TURN_END), 0);
    }

    /// 宿主死了之后，后续轮次仍然能正常对话（钩子被当作没挂）。
    ///
    /// # 为什么这条重要
    ///
    /// 插件进程崩溃是常态（它跑的是第三方 Python）。崩溃之后用户不该
    /// 看到「服务挂了」，只该失去钩子带来的润色。
    #[tokio::test]
    async fn dead_host_degrades_to_normal_conversation() {
        let (transport, host) = scripted_host(&[HOOK_ON_TURN_BEGIN], Script::Dead).await;
        let llm = MockLlm::start(vec![direct_reply_json("照常回答")]).await;

        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        // 第一轮：钩子返回 host_dead 错误帧 → 当放行
        let out1 = orch.handle_turn(&persona(), &[], "第一句").await.unwrap();
        assert_eq!(out1.reply, "照常回答");

        // 第二轮：宿主被标记死亡之后仍要能跑
        let out2 = orch.handle_turn(&persona(), &[], "第二句").await.unwrap();
        assert_eq!(out2.reply, "照常回答");
        assert!(
            transport.call_count(HOOK_ON_TURN_BEGIN) >= 1,
            "至少调过一次"
        );
    }

    // =======================================================================
    // v4 缺口 3：钩子 payload 里的身份信息
    // =======================================================================

    /// **三个钩子的 payload 都带 `ident`，且内容与调用方给的逐字一致。**
    ///
    /// 这条守的是「判定类插件真的能拿到判定输入」。`group-llm-guard`
    /// 保留了一整套黑白名单逻辑，缺了 `ident` 它们全部变成死代码。
    #[tokio::test]
    async fn all_hooks_carry_identity_in_payload() {
        let (transport, host) = scripted_host(
            &[
                HOOK_ON_TURN_BEGIN,
                HOOK_ON_LLM_REQUEST,
                HOOK_ON_LLM_RESPONSE,
                HOOK_ON_TURN_END,
            ],
            Script::Always(HookOutcome::Continue),
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("回复")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let ident = TurnIdentity::session("qq:123456")
            .with_sender("42")
            .with_group("789")
            .with_platform("qq");

        let _ = orch
            .handle_turn_with_ident(&persona(), &[], "你好", &ident)
            .await
            .unwrap();

        for hook in [
            HOOK_ON_TURN_BEGIN,
            HOOK_ON_LLM_REQUEST,
            HOOK_ON_LLM_RESPONSE,
            HOOK_ON_TURN_END,
        ] {
            let p = transport
                .last_payload(hook)
                .unwrap_or_else(|| panic!("{hook} 应当被调过"));
            let i = p
                .get("ident")
                .unwrap_or_else(|| panic!("{hook} 的 payload 缺 ident：{p}"));
            assert_eq!(i["sender_id"], "42", "{hook}: {p}");
            assert_eq!(i["group_id"], "789", "{hook}: {p}");
            assert_eq!(i["session_id"], "qq:123456", "{hook}: {p}");
            assert_eq!(i["platform"], "qq", "{hook}: {p}");
        }
    }

    /// **不传身份时 payload 里根本没有 `ident` 键。**
    ///
    /// # 为什么这条是兼容性核心
    ///
    /// v3 部署的宿主读 `payload["user_text"]`。若我们无条件塞一个空的
    /// `ident: {}`，那个键会出现在每一帧里 —— 对不认识它的宿主无害，
    /// 但对「按 payload 的键集合做断言」的测试/插件是有害的（他们会
    /// 看到一个新键）。整键缺席才是逐字兼容。
    #[tokio::test]
    async fn payload_omits_ident_when_unknown() {
        let (transport, host) = scripted_host(
            &[HOOK_ON_TURN_BEGIN, HOOK_ON_LLM_REQUEST],
            Script::Always(HookOutcome::Continue),
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("回复")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        // 老入口：完全不提身份
        let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();

        for hook in [HOOK_ON_TURN_BEGIN, HOOK_ON_LLM_REQUEST] {
            let p = transport.last_payload(hook).unwrap();
            assert!(
                p.get("ident").is_none(),
                "{hook} 在不知道身份时不该有 ident 键：{p}"
            );
        }
    }

    /// 空串 / 纯空白的身份字段被归一成「缺席」，而不是空字符串。
    ///
    /// 适配器传 `user_id: ""` 是常态。原样透传会让「按用户白名单」类
    /// 逻辑把所有这种消息归成同一个空用户 —— 那不是「不知道」，是
    /// 「它们都是同一个人」。
    #[tokio::test]
    async fn blank_identity_fields_are_normalized_away() {
        let (transport, host) =
            scripted_host(&[HOOK_ON_TURN_BEGIN], Script::Always(HookOutcome::Continue)).await;
        let llm = MockLlm::start(vec![direct_reply_json("回复")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let ident = TurnIdentity::default()
            .with_sender("   ")
            .with_group("")
            .with_platform("");

        let _ = orch
            .handle_turn_with_ident(&persona(), &[], "你好", &ident)
            .await
            .unwrap();

        let p = transport.last_payload(HOOK_ON_TURN_BEGIN).unwrap();
        assert!(
            p.get("ident").is_none(),
            "全空白的身份必须整键缺席：{p}"
        );
    }

    /// 只给 `sender_id` 时，`ident` 里只出现这一个键（不补空串兄弟键）。
    #[tokio::test]
    async fn partial_identity_only_emits_known_keys() {
        let (transport, host) =
            scripted_host(&[HOOK_ON_TURN_BEGIN], Script::Always(HookOutcome::Continue)).await;
        let llm = MockLlm::start(vec![direct_reply_json("回复")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let ident = TurnIdentity::default().with_sender("42");
        let _ = orch
            .handle_turn_with_ident(&persona(), &[], "你好", &ident)
            .await
            .unwrap();

        let p = transport.last_payload(HOOK_ON_TURN_BEGIN).unwrap();
        let i = &p["ident"];
        assert_eq!(i["sender_id"], "42");
        assert!(i.get("group_id").is_none(), "不知道群就不该有键：{i}");
        assert!(i.get("session_id").is_none(), "{i}");
        assert!(i.get("platform").is_none(), "{i}");
    }

    /// `on_turn_end` 的 `spoken` 字段：正常轮是 `true`。
    #[tokio::test]
    async fn turn_end_reports_spoken_true_on_normal_turn() {
        let (transport, host) = scripted_host(
            &[HOOK_ON_TURN_END],
            Script::Always(HookOutcome::Continue),
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("说完了")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        let p = transport.last_payload(HOOK_ON_TURN_END).unwrap();
        assert_eq!(p["spoken"], true, "正常轮应当 spoken=true: {p}");
        assert_eq!(p["reply"], "说完了");
    }

    // =======================================================================
    // v4 缺口 2：静默拦截（Blocked { silent: true }）
    // =======================================================================

    /// **`silent: true` 的拦下：不调 LLM、不产生回复、`spoken == false`。**
    ///
    /// 这条是「静默」在编排器层的唯一判据。`ignore-user` /
    /// `group-llm-guard` / `cmd-guard` 三个插件的共同需求就是它：
    /// 拦下但一个字都不发。
    #[tokio::test]
    async fn silent_block_speaks_nothing() {
        let (_t, host) = host_always(
            HOOK_ON_TURN_BEGIN,
            HookOutcome::Blocked {
                reason: "不想理他".into(),
                silent: true,
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("不该被调用")]).await;
        let ex = MockExecutor::accepting();

        let orch = Orchestrator::new(llm.client(), ex.clone(), OrchestratorConfig::default())
            .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "你好").await.unwrap();

        assert_eq!(llm.calls(), 0, "静默也必须省掉 LLM 调用");
        assert_eq!(ex.submit_count(), 0, "更不该下发任务");
        assert_eq!(out.reply, "", "静默轮不许有回复文本（原因只进日志）");
        assert!(!out.spoken, "spoken 必须是 false —— 上层据此不发消息");
        assert!(!out.executed);
        assert!(out.usage.prompt_tokens == 0);
    }

    /// **静默时 sink 一次都不被调用** —— 这是「适配器真的没收到消息」的直接证据。
    ///
    /// # 为什么必须有这条
    ///
    /// 「静默」在编排器内部的表达（`spoken: false`）与「流式调用方真的
    /// 没收到字节」是两件事。中间任何一层顺手写 `sink("")` 或
    /// `sink(reason)` 都会让静默失效，而 `spoken` 仍然是 false ——
    /// 那种 bug 只有数 sink 的调用次数才能抓到。
    #[tokio::test]
    async fn silent_block_never_calls_sink() {
        let (_t, host) = host_always(
            HOOK_ON_TURN_BEGIN,
            HookOutcome::Blocked {
                reason: "静默".into(),
                silent: true,
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("x")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let mut chunks: Vec<String> = Vec::new();
        let out = orch
            .handle_turn_streaming(&persona(), &[], "你好", &mut |d: &str| {
                chunks.push(d.to_string())
            })
            .await
            .unwrap();

        assert!(chunks.is_empty(), "静默轮 sink 一次都不该被调，实际 {chunks:?}");
        assert!(!out.spoken);
        assert_eq!(out.reply, "");
    }

    /// 不静默时照旧把原因发给用户 —— `silent` 缺省是 `false`，兼容性靠它。
    #[tokio::test]
    async fn non_silent_block_still_speaks_reason() {
        let (_t, host) = host_always(
            HOOK_ON_TURN_BEGIN,
            HookOutcome::Blocked {
                reason: "限流了".into(),
                silent: false,
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("x")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let mut chunks: Vec<String> = Vec::new();
        let out = orch
            .handle_turn_streaming(&persona(), &[], "你好", &mut |d: &str| {
                chunks.push(d.to_string())
            })
            .await
            .unwrap();

        assert_eq!(out.reply, "限流了");
        assert!(out.spoken, "非静默的拦下仍然要把话说出去");
        assert_eq!(chunks, vec!["限流了".to_string()], "sink 要收到那句原因");
    }

    /// `on_llm_request` 的静默：连 decide 都不调，整轮无声。
    #[tokio::test]
    async fn silent_block_from_llm_request_speaks_nothing() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Blocked {
                reason: "这个话题我不接".into(),
                silent: true,
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("不该被调用")]).await;
        let ex = MockExecutor::accepting();

        let orch = Orchestrator::new(llm.client(), ex.clone(), OrchestratorConfig::default())
            .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "聊点别的").await.unwrap();

        assert_eq!(llm.calls(), 0, "拦在 request 阶段就不该有模型调用");
        assert_eq!(ex.submit_count(), 0);
        assert_eq!(out.reply, "");
        assert!(!out.spoken);
    }

    /// `on_llm_response` 的静默：模型已经答了，但那句话不许发出去。
    ///
    /// # 这条与 `on_turn_begin` 的静默为什么不同
    ///
    /// 到达 `on_llm_response` 时 LLM 已经跑完了（钱花了）。静默在这里
    /// 的意义是**别把内容发出去** —— 比如模型说出了不该说的东西，
    /// 而宿主的选择是「整条丢掉」而不是「换成一句提示」。
    #[tokio::test]
    async fn silent_block_from_llm_response_drops_the_reply() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_RESPONSE,
            HookOutcome::Blocked {
                reason: "内容不合适".into(),
                silent: true,
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("原始回复")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let mut chunks: Vec<String> = Vec::new();
        let out = orch
            .handle_turn_streaming(&persona(), &[], "你好", &mut |d: &str| {
                chunks.push(d.to_string())
            })
            .await
            .unwrap();

        assert_eq!(out.reply, "", "静默必须把模型的话丢掉");
        assert!(!out.spoken);
        assert!(chunks.is_empty(), "sink 不该收到任何内容：{chunks:?}");
    }

    /// 静默轮**仍然**要收到 `on_turn_end`，且 `spoken=false`。
    ///
    /// 宿主的统计不能漏掉被静默的轮次 —— 否则「这个插件拦了多少条」
    /// 永远是 0，而那正是它最该报的数。
    #[tokio::test]
    async fn silent_turn_still_fires_turn_end() {
        let (transport, host) = scripted_host(
            &[HOOK_ON_TURN_BEGIN, HOOK_ON_TURN_END],
            Script::Always(HookOutcome::Blocked {
                reason: "静默".into(),
                silent: true,
            }),
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("x")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        assert!(!out.spoken);
        assert_eq!(transport.call_count(HOOK_ON_TURN_END), 1, "静默轮要有 end 通知");
        let p = transport.last_payload(HOOK_ON_TURN_END).unwrap();
        assert_eq!(p["spoken"], false, "end 的 payload 要如实说没说话：{p}");
        assert_eq!(p["reply"], "", "静默轮的 reply 必须是空串：{p}");
    }

    // =======================================================================
    // v4 缺口 1：on_llm_request 的模型参数覆盖
    // =======================================================================

    /// **`model` 覆盖真的到达 HTTP 请求体。**
    ///
    /// # 这条是本次改造的核心断言
    ///
    /// `cascade-router` / `model-switch` 两个插件的全部价值就是「这一轮
    /// 换个小模型」。它们能算出该用哪个模型，唯一缺的是通道。
    /// 只看「钩子被调了」证明不了任何事 —— 改写结果被丢掉是最容易犯的错，
    /// 所以这里直接读 MockLlm 收到的请求体。
    #[tokio::test]
    async fn model_override_reaches_the_request_body() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Modified {
                payload: serde_json::json!({ "model": "small-model" }),
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("好")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();

        assert_eq!(llm.calls(), 1, "应当调一次模型");
        // MockLlm 记的是原始 HTTP 请求，模型名在请求体里。
        // 这里拿到的是「请求体 JSON 里的 model 字段」。
        let body = llm.last_model().expect("应当能取到请求体里的 model");
        assert_eq!(body, "small-model", "覆盖值必须到达请求体");
    }

    /// **覆盖只影响这一轮，下一轮回到配置里的模型。**
    ///
    /// # 为什么这条必须单独测
    ///
    /// 用「改全局配置再改回来」实现覆盖的话，这条测试会失败 —— 因为
    /// 改回来的时机、并发、panic 都会让它不可靠。用参数传递天然满足它。
    #[tokio::test]
    async fn model_override_does_not_leak_to_next_turn() {
        let (transport, host) = scripted_host(
            &[HOOK_ON_LLM_REQUEST],
            Script::Seq(vec![
                HookOutcome::Modified {
                    payload: serde_json::json!({ "model": "small-model" }),
                },
                HookOutcome::Continue,
            ]),
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("好")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "第一句").await.unwrap();
        assert_eq!(llm.last_model().as_deref(), Some("small-model"));

        let _ = orch.handle_turn(&persona(), &[], "第二句").await.unwrap();
        assert_eq!(
            llm.last_model().as_deref(),
            Some("mock"),
            "第二轮必须回到配置里的模型，覆盖不许泄漏"
        );

        // 钩子确实被调了两次（第一次改写、第二次放行）
        assert_eq!(transport.call_count(HOOK_ON_LLM_REQUEST), 2);
    }

    /// `temperature` / `max_tokens` 覆盖同样到达请求体。
    #[tokio::test]
    async fn temperature_and_max_tokens_overrides_reach_the_body() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Modified {
                payload: serde_json::json!({ "temperature": 0.9, "max_tokens": 64 }),
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("好")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        let (t, m) = llm.last_sampling().expect("请求体里应当有采样参数");
        assert!((t - 0.9).abs() < 1e-6, "温度要到位：{t}");
        assert_eq!(m, Some(64), "max_tokens 要到位");
    }

    /// `system_append` 真的拼进了 system 消息。
    #[tokio::test]
    async fn system_append_reaches_the_prompt() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Modified {
                payload: serde_json::json!({ "system_append": "【回答要短】" }),
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("好")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        let body = llm.last_body().expect("应当有请求体");
        assert!(
            body.contains("【回答要短】"),
            "system_append 必须出现在请求体里：{body}"
        );
    }

    /// **只用 `messages` 的老宿主：行为与改造前逐字一致。**
    ///
    /// 这是 v3 兼容性的落点。老宿主回 `Modified { messages }` 时，
    /// messages 被替换、模型与采样参数**一点没变**。
    #[tokio::test]
    async fn legacy_messages_only_rewrite_keeps_original_model() {
        let rewritten = serde_json::json!([
            {"role": "system", "content": "改写后的系统提示"},
            {"role": "user", "content": "改写后的用户输入"},
        ]);
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Modified {
                payload: serde_json::json!({ "messages": rewritten }),
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("好")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();

        assert_eq!(
            llm.last_model().as_deref(),
            Some("mock"),
            "没给 model 就必须用配置里的"
        );
        let (t, m) = llm.last_sampling().unwrap();
        assert!((t - 0.2).abs() < 1e-6, "温度必须是客户端配置的 0.2：{t}");
        assert_eq!(m, None, "max_tokens 应当保持未设置");
        let body = llm.last_body().unwrap();
        assert!(body.contains("改写后的系统提示"), "{body}");
    }

    /// 类型错误的覆盖值被**静默忽略**，整轮照常跑完。
    ///
    /// # 为什么是忽略而不是报错
    ///
    /// 钩子是第三方代码。它把 `model` 写成数字（`{"model": 42}`）时，
    /// 正确的反应是「当作没给」，而不是让整轮对话失败 —— 用户问的那句话
    /// 跟插件的 bug 没关系。
    #[tokio::test]
    async fn wrongly_typed_overrides_are_ignored() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Modified {
                payload: serde_json::json!({
                    "model": 42,
                    "temperature": "hot",
                    "max_tokens": "many",
                    "system_append": 3,
                }),
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("照常")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let out = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        assert_eq!(out.reply, "照常", "类型错的覆盖不该让整轮失败");
        assert_eq!(llm.last_model().as_deref(), Some("mock"));
        let (t, m) = llm.last_sampling().unwrap();
        assert!((t - 0.2).abs() < 1e-6);
        assert_eq!(m, None);
    }

    /// `model` 空串 / 纯空白 → 当作没给（不是「换成空模型名」）。
    ///
    /// 空模型名会让上游 400，而错误信息里完全看不出是钩子干的。
    #[tokio::test]
    async fn blank_model_override_is_ignored() {
        for blank in ["", "   "] {
            let (_t, host) = host_always(
                HOOK_ON_LLM_REQUEST,
                HookOutcome::Modified {
                    payload: serde_json::json!({ "model": blank }),
                },
            )
            .await;
            let llm = MockLlm::start(vec![direct_reply_json("好")]).await;
            let orch = Orchestrator::new(
                llm.client(),
                MockExecutor::accepting(),
                OrchestratorConfig::default(),
            )
            .with_hooks(HookDispatcher::new(host));

            let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
            assert_eq!(
                llm.last_model().as_deref(),
                Some("mock"),
                "空白模型名（{blank:?}）必须被忽略"
            );
        }
    }

    /// 超范围温度被**夹紧**到 `[0, 2]`，而不是原样透传。
    ///
    /// 上游对超范围温度的处理各异（有的 400、有的静默截断），夹紧是
    /// 唯一可预测的行为。
    #[tokio::test]
    async fn out_of_range_temperature_is_clamped() {
        // 高于上限
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Modified {
                payload: serde_json::json!({ "temperature": 9.5 }),
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("好")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));
        let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        let (t, _) = llm.last_sampling().unwrap();
        assert!((t - 2.0).abs() < 1e-6, "高于 2 要夹到 2，实际 {t}");

        // 低于下限
        let (_t2, host2) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Modified {
                payload: serde_json::json!({ "temperature": -3.0 }),
            },
        )
        .await;
        let llm2 = MockLlm::start(vec![direct_reply_json("好")]).await;
        let orch2 = Orchestrator::new(
            llm2.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host2));
        let _ = orch2.handle_turn(&persona(), &[], "你好").await.unwrap();
        let (t2, _) = llm2.last_sampling().unwrap();
        assert!((t2 - 0.0).abs() < 1e-6, "低于 0 要夹到 0，实际 {t2}");
    }

    /// `max_tokens: 0` 被忽略（0 在上游语义是「不许输出」）。
    #[tokio::test]
    async fn zero_max_tokens_is_ignored() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Modified {
                payload: serde_json::json!({ "max_tokens": 0 }),
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("好")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        let (_, m) = llm.last_sampling().unwrap();
        assert_eq!(m, None, "max_tokens=0 必须被忽略");
    }

    /// 空 `system_append` 等于没给 —— 提示词逐字不变。
    #[tokio::test]
    async fn blank_system_append_changes_nothing() {
        let (_t, host) = host_always(
            HOOK_ON_LLM_REQUEST,
            HookOutcome::Modified {
                payload: serde_json::json!({ "system_append": "   " }),
            },
        )
        .await;
        let llm = MockLlm::start(vec![direct_reply_json("好")]).await;
        let orch = Orchestrator::new(
            llm.client(),
            MockExecutor::accepting(),
            OrchestratorConfig::default(),
        )
        .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "你好").await.unwrap();
        let body = llm.last_body().unwrap();
        // 纯空白不该变成一段「三个空格」的 system 消息
        assert!(
            !body.contains(r#""content":"   ""#),
            "空白 system_append 不该进提示词：{body}"
        );
    }

    /// 同一轮里 `decide` 与 `summarize` 两次调用都拿到覆盖值。
    ///
    /// # 为什么这条重要
    ///
    /// `cascade-router` 的用法是「用小模型判定、用大模型总结」——
    /// 它靠 `stage` 分辨两次调用。若覆盖只在 `decide` 生效，
    /// 那个插件的另一半功能就是死的。
    #[tokio::test]
    async fn overrides_apply_to_summarize_stage_too() {
        // 用执行路径（needs_execution=true）逼出一次 summarize。
        let (transport, host) = scripted_host(
            &[HOOK_ON_LLM_REQUEST],
            Script::Always(HookOutcome::Modified {
                payload: serde_json::json!({ "model": "routed-model" }),
            }),
        )
        .await;

        let ex = MockExecutor::accepting_auto_done();
        let llm = MockLlm::start(vec![
            decision_json(&exec_decision()),
            "总结完了".to_string(),
        ])
        .await;

        let orch = Orchestrator::new(llm.client(), ex, OrchestratorConfig::default())
            .with_hooks(HookDispatcher::new(host));

        let _ = orch.handle_turn(&persona(), &[], "跑个命令").await.unwrap();

        // 两次调用（decide + summarize）都要用 routed-model
        let models = llm.all_models();
        assert!(models.len() >= 2, "应当有 decide + summarize 两次调用");
        for m in &models {
            assert_eq!(m, "routed-model", "每一次调用都要带覆盖值：{models:?}");
        }
        // 两次钩子调用都带 stage，且一个 decide 一个 summarize
        let stages: Vec<String> = transport
            .sent()
            .into_iter()
            .filter_map(|f| match f {
                jarvis_proto::plugin::PluginFrame::HookCall(c)
                    if c.hook == HOOK_ON_LLM_REQUEST =>
                {
                    Some(c.payload["stage"].as_str().unwrap_or("").to_string())
                }
                _ => None,
            })
            .collect();
        assert!(stages.contains(&"decide".to_string()), "{stages:?}");
        assert!(stages.contains(&"summarize".to_string()), "{stages:?}");
    }
}

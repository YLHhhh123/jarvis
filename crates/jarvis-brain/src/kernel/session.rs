//! 会话：给编排器补上「记得刚才说过什么」的能力。
//!
//! 为什么需要这一层：
//!
//! `Orchestrator::handle_turn` 是**无状态**的 —— 每次只拿当前这一句去判断。
//! 这对单次问答够用，但连续对话会立刻露馅：
//!
//! ```text
//! 用户: 我的服务器是 api.example.com
//! AI:   记下了。
//! 用户: 它的 SSH 端口是多少？
//! AI:   请问您说的是哪个服务器？      ← 忘了上一句
//! ```
//!
//! 会话层负责三件事：
//!
//! 1. **保留近期对话**（滑动窗口，按轮数与字符数双限制）
//! 2. **超窗时摘要**（有 LLM 就压缩成一段，没有就丢弃最旧的）
//! 3. **把历史注入决策与汇总的提示词**（不改 `handle_turn` 签名，走新入口）
//!
//! 设计取舍：**不做持久化**。会话是进程内状态，重启即丢。
//! 长期记忆归 `jarvis-core` 的记忆库管 —— 那才是「跨会话」的东西。
//! 这里只管「这次对话的上下文」。

use std::collections::VecDeque;
use std::time::{SystemTime, UNIX_EPOCH};

use tracing::{debug, info, warn};

use crate::error::Result;
use crate::llm::{LlmClient, Message};
use crate::orchestrator::{Orchestrator, TurnOutcome};
use crate::persona::evolve::{
    deque_to_dialogs, EvolveConfig, EvolveState, REFLECT_TIMEOUT_SECS,
};
use crate::persona::guard::Guard;
use crate::persona::reflect::Reflector;
use crate::persona::Persona;

/// 一轮对话（用户说 + AI 回）。
#[derive(Debug, Clone)]
pub struct Turn {
    pub user: String,
    pub assistant: String,
    /// unix 毫秒
    pub at_ms: i64,
    /// 这一轮是否走了执行部
    pub executed: bool,
}

impl Turn {
    pub fn new(user: impl Into<String>, assistant: impl Into<String>, executed: bool) -> Self {
        Self {
            user: user.into(),
            assistant: assistant.into(),
            at_ms: now_ms(),
            executed,
        }
    }

    /// 渲染成提示词里的一行。
    ///
    /// 截断 assistant 侧：一条长回复（比如带完整文件内容）会把整个窗口挤爆，
    /// 保留开头几十字足以让模型知道「刚才聊到哪」。
    fn render(&self, max_assistant_chars: usize) -> String {
        let a: String = self
            .assistant
            .chars()
            .take(max_assistant_chars)
            .collect();
        let ellipsis = if self.assistant.chars().count() > max_assistant_chars {
            "…"
        } else {
            ""
        };
        format!("用户：{}\n助手：{}{}", self.user.trim(), a, ellipsis)
    }
}

/// 会话配置。
#[derive(Debug, Clone)]
pub struct SessionConfig {
    /// 最多保留多少轮（不含摘要）
    pub max_turns: usize,
    /// 历史部分最多占多少字符（超出就丢最旧的）
    pub max_history_chars: usize,
    /// 单轮 assistant 内容最多保留多少字符（渲染时）
    pub max_assistant_chars: usize,
    /// 是否在有 LLM 时对超窗历史做摘要
    pub enable_summary: bool,
}

impl Default for SessionConfig {
    fn default() -> Self {
        Self {
            max_turns: 20,
            max_history_chars: 6000,
            max_assistant_chars: 400,
            enable_summary: true,
        }
    }
}

/// 一段被压缩的历史摘要。
#[derive(Debug, Clone)]
pub struct Summary {
    pub text: String,
    /// 这段摘要覆盖到第几轮为止（用于判断是否需要重新摘要）
    pub covered_turns: usize,
}

/// 一次会话。
///
/// 不是 `Arc<Mutex<>>` 包着的共享对象 —— 由调用方持有并串行使用。
/// 为什么：并发改同一份历史会产生「谁先谁后」的歧义，
/// 而对话本身是串行的，没必要为不存在的并发付锁的代价。
pub struct Session {
    turns: VecDeque<Turn>,
    summary: Option<Summary>,
    config: SessionConfig,
    /// 本会话累计字符数（用于判断是否超窗）
    total_chars: usize,
}

/// 手写 Debug 而不是 derive：`turns` 里是完整对话内容，
/// 直接打印会把整段聊天记录（可能上千字）刷进日志。
/// 只暴露「有多少轮、有没有摘要」这类能用于诊断的元信息。
impl std::fmt::Debug for Session {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Session")
            .field("turns", &self.turns.len())
            .field("chars", &self.total_chars)
            .field("has_summary", &self.summary.is_some())
            .field("max_turns", &self.config.max_turns)
            .finish()
    }
}

impl Session {
    pub fn new(config: SessionConfig) -> Self {
        Self {
            turns: VecDeque::new(),
            summary: None,
            config,
            total_chars: 0,
        }
    }

    pub fn with_default_config() -> Self {
        Self::new(SessionConfig::default())
    }

    pub fn turns(&self) -> &VecDeque<Turn> {
        &self.turns
    }

    pub fn len(&self) -> usize {
        self.turns.len()
    }

    pub fn is_empty(&self) -> bool {
        self.turns.is_empty()
    }

    pub fn summary(&self) -> Option<&Summary> {
        self.summary.as_ref()
    }

    /// 追加一轮，并在超窗时丢弃最旧的。
    pub fn push(&mut self, turn: Turn) {
        self.total_chars += turn.user.chars().count() + turn.assistant.chars().count();
        self.turns.push_back(turn);

        // 先按轮数裁
        while self.turns.len() > self.config.max_turns {
            if let Some(old) = self.turns.pop_front() {
                self.total_chars = self
                    .total_chars
                    .saturating_sub(old.user.chars().count() + old.assistant.chars().count());
            }
        }

        // 再按字符数裁：从最旧的开始丢，直到窗口装得下
        while self.total_chars > self.config.max_history_chars && self.turns.len() > 1 {
            if let Some(old) = self.turns.pop_front() {
                self.total_chars = self
                    .total_chars
                    .saturating_sub(old.user.chars().count() + old.assistant.chars().count());
            }
        }
    }

    /// 清空（`/reset` 之类）。
    pub fn clear(&mut self) {
        self.turns.clear();
        self.summary = None;
        self.total_chars = 0;
    }

    /// 把历史渲染成提示词片段。空会话返回空串。
    pub fn render_history(&self) -> String {
        if self.turns.is_empty() && self.summary.is_none() {
            return String::new();
        }
        let mut s = String::new();
        if let Some(sum) = &self.summary {
            s.push_str("【更早的对话摘要】\n");
            s.push_str(&sum.text);
            s.push('\n');
        }
        if !self.turns.is_empty() {
            s.push_str("【最近对话】\n");
            for t in &self.turns {
                s.push_str(&t.render(self.config.max_assistant_chars));
                s.push('\n');
            }
        }
        s
    }

    /// 对有 LLM 的调用方：把最旧的若干轮压成摘要。
    ///
    /// 为什么要做成显式方法而不是 `push` 里自动调：摘要要发一次 LLM 请求，
    /// 而 `push` 是同步的。让调用方在「轮次之间」自己做，
    /// 才能把异步与错误处理放在合适的位置。
    pub async fn maybe_summarize(&mut self, llm: &LlmClient) -> Result<bool> {
        if !self.config.enable_summary {
            return Ok(false);
        }
        // 触发条件：轮数超过上限的一半，且还没有摘要覆盖这些轮
        let threshold = (self.config.max_turns / 2).max(2);
        if self.turns.len() <= threshold {
            return Ok(false);
        }
        let already = self.summary.as_ref().map(|s| s.covered_turns).unwrap_or(0);
        if self.turns.len() <= already + 2 {
            return Ok(false);
        }

        // 取最旧的一半做摘要
        let take = self.turns.len() / 2;
        let chunk: Vec<&Turn> = self.turns.iter().take(take).collect();
        let prev = self.summary.as_ref().map(|s| s.text.clone()).unwrap_or_default();

        let mut prompt = String::new();
        if !prev.is_empty() {
            prompt.push_str("【已有摘要】\n");
            prompt.push_str(&prev);
            prompt.push_str("\n\n");
        }
        prompt.push_str("【需要压缩的对话】\n");
        for t in &chunk {
            prompt.push_str(&t.render(200));
            prompt.push('\n');
        }

        let messages = vec![
            Message::system(
                "把对话压缩成一段摘要，保留：用户的身份与偏好、确定的结论、\
                 未完成的事项。丢弃寒暄与重复内容。不要编造没说过的事。\
                 只输出摘要正文，不超过 300 字。",
            ),
            Message::user(prompt),
        ];

        let text = match llm.chat(&messages).await {
            Ok(t) if !t.trim().is_empty() => t.trim().to_string(),
            Ok(_) => return Ok(false),           // 空摘要：保持原状
            Err(e) => return Err(e),             // 交给调用方决定要不要忽略
        };

        // 压缩成功才丢弃对应轮次
        for _ in 0..take {
            if let Some(old) = self.turns.pop_front() {
                self.total_chars = self
                    .total_chars
                    .saturating_sub(old.user.chars().count() + old.assistant.chars().count());
            }
        }
        let covered = already + take;
        self.summary = Some(Summary {
            text,
            covered_turns: covered,
        });
        Ok(true)
    }
}

/// 带会话 + 人格演化的编排入口。
///
/// 这是**推荐**入口：一轮正常对话跑完后，按 [`EvolveConfig`] 的节奏决定
/// 要不要跑一次反思，并把结果收进 [`EvolveState`]。
///
/// # 为什么参数这么多，而不塞进一个结构体
///
/// 每多一个参数都在提醒调用方「这里有一个显式选择」。尤其是
/// `evolve_cfg: &EvolveConfig` —— 它会自动改人格，签名里看得见它，
/// 比藏在一个 `Runtime` 结构体的第 9 个字段里更难被忽视。
///
/// # 反思为什么是同步 await 而不是 `tokio::spawn`
///
/// 真正的原因不是「异步不好」，是**借用**：`reflect` 要读会话历史，
/// 结果要写进 `&mut EvolveState`，两者都是调用方借出来的引用，
/// 没法 move 进 `'static` 的 spawn 任务。要么把历史和状态整体 clone 一份
/// （历史可能上万字，每 10 轮 clone 一次不划算），要么改用
/// `Arc<Mutex<EvolveState>>`（把「谁先谁后」的歧义引进本来串行的对话）。
///
/// 所以这里选择「就地 await + 硬超时」：
/// * 不阻塞线程（是 async，期间事件循环照转）；
/// * 用 [`REFLECT_TIMEOUT_SECS`] 封顶，最坏情况这一轮多等 60 秒；
/// * 任何错误都只是日志，`TurnOutcome` 已经拿到手，绝不受影响。
///
/// 顺序上还有一条硬约束：**先 push 再反思**。反思要看的是「包含这一轮」的
/// 完整对话；先反思再 push 会让每一次反思都看不见最新的一句话，
/// 而最新那句往往是触发反思的原因。
pub async fn handle_turn_in_session(
    orch: &Orchestrator,
    session: &mut Session,
    evolve: &mut EvolveState,
    evolve_cfg: &EvolveConfig,
    guard: &Guard,
    reflector: Option<&Reflector>,
    persona_core: &str,
    persona: &Persona,
    user_text: &str,
) -> Result<TurnOutcome> {
    handle_turn_in_session_with_media(
        orch,
        session,
        evolve,
        evolve_cfg,
        guard,
        reflector,
        persona_core,
        persona,
        crate::orchestrator::TurnInput::text(user_text),
    )
    .await
}

/// 带身份信息的 [`handle_turn_in_session`]。
///
/// # 为什么需要一条单独的入口
///
/// `handle_turn_in_session` 收 `&str` 而不是 `TurnInput`（那是老 API，
/// 一批调用点与测试都按它写）。身份信息装在 `TurnInput` 里，所以要么
/// 改老签名（波及全部调用点），要么多一条入口。多一条。
#[allow(clippy::too_many_arguments)]
pub async fn handle_turn_in_session_with_ident(
    orch: &Orchestrator,
    session: &mut Session,
    evolve: &mut EvolveState,
    evolve_cfg: &EvolveConfig,
    guard: &Guard,
    reflector: Option<&Reflector>,
    persona_core: &str,
    persona: &Persona,
    user_text: &str,
    ident: &crate::orchestrator::TurnIdentity,
) -> Result<TurnOutcome> {
    handle_turn_in_session_with_media(
        orch,
        session,
        evolve,
        evolve_cfg,
        guard,
        reflector,
        persona_core,
        persona,
        crate::orchestrator::TurnInput::text(user_text).with_ident(ident.clone()),
    )
    .await
}

/// 带媒体的会话轮次：先转写，再把**转写文本**记进历史。
///
/// # 为什么历史里存转写文本而不是「[语音]」占位
///
/// 会话历史会作为记忆项注入下一轮的提示词。存占位符等于让模型看到
/// 一串「[语音][语音]」，既无法回应上下文，也无法被反思器理解。
/// 存转写文本则让语音轮次与打字轮次在历史里完全等价 ——
/// 这正是「语音是一等能力」在数据层面的含义。
///
/// 代价是审计时分不清打字与说话，所以 `TurnOutcome.transcription`
/// 如实带出后端与耗时（见 [`crate::orchestrator::TranscriptionInfo`]）。
/// 流式版的 [`handle_turn_in_session`]：把最终回复逐段交出去。
///
/// # 其余行为与非流式版完全一致
///
/// 会话历史、反思、进化状态的处理都走同一份代码 —— 只有「怎么把回复
/// 交给调用方」不同。这一点很重要：如果流式版自己维护一份历史逻辑，
/// 两条路径迟早会不一致，而那种 bug（「流式下历史少了一轮」）只有把
/// 两条路径并排跑才能发现。
///
/// # 为什么 sink 是 `&mut dyn` 而不是泛型
///
/// 同 [`Orchestrator::chat_guarded_streaming`]：泛型会把整条调用链
/// 单态化，而回调只有一种形态。
pub async fn handle_turn_in_session_streaming(
    orch: &Orchestrator,
    session: &mut Session,
    evolve: &mut EvolveState,
    evolve_cfg: &EvolveConfig,
    guard: &Guard,
    reflector: Option<&Reflector>,
    persona_core: &str,
    persona: &Persona,
    input: crate::orchestrator::TurnInput,
    sink: &mut (dyn for<'a> FnMut(&'a str) + Send),
) -> Result<TurnOutcome> {
    // 0) 解析输入（有音频才真的转写）
    //
    //    # 为什么先取 `ident` 再消耗 `input`
    //
    //    `resolve_turn_input` 按值吃 `input`。身份信息在它之后就没有了，
    //    而钩子的 payload 需要它 —— 所以必须先 clone 一份出来。
    let ident = input.ident.clone();
    let (user_text, transcription) = orch.resolve_turn_input(input).await?;

    // 1) 取历史快照
    let history = session.render_history();

    // 2) 组装 memories：历史在前，真实记忆在后
    let mut items: Vec<crate::memory::MemoryItem> = Vec::new();
    if !history.is_empty() {
        items.push(crate::memory::MemoryItem::new(
            "__session_history__",
            history,
            "session",
            1.0,
            0.0,
        ));
    }

    // 3) 调编排器的流式入口
    let mut outcome = orch
        .handle_turn_with_recall_and_items_streaming_with_ident(
            persona, &user_text, items, sink, &ident,
        )
        .await?;
    outcome.transcription = transcription;

    // 4) 记入会话 —— 与流式无关，必须照做
    session.push(Turn::new(&user_text, &outcome.reply, outcome.executed));

    // 5) 反思：副作用，失败只影响日志
    maybe_evolve(
        evolve,
        evolve_cfg,
        guard,
        reflector,
        persona_core,
        persona,
        session,
    )
    .await;

    Ok(outcome)
}

pub async fn handle_turn_in_session_with_media(
    orch: &Orchestrator,
    session: &mut Session,
    evolve: &mut EvolveState,
    evolve_cfg: &EvolveConfig,
    guard: &Guard,
    reflector: Option<&Reflector>,
    persona_core: &str,
    persona: &Persona,
    input: crate::orchestrator::TurnInput,
) -> Result<TurnOutcome> {
    // 0) 先把输入解析成文本（有音频才会真的调转写）。
    //
    //    这一步必须在取历史之前：转写可能耗时几十秒，而历史快照应当是
    //    「上一轮结束时的状态」，早点取不会更新鲜，晚点取也不会更旧 ——
    //    但把慢操作放在锁外更容易理解（这里没有锁，只是保持习惯）。
    //
    //    `ident` 必须在 `resolve_turn_input` 之前 clone 出来：那个函数
    //    按值吃 `input`，之后身份信息就没了，而钩子需要它。
    let ident = input.ident.clone();
    let (user_text, transcription) = orch.resolve_turn_input(input).await?;

    // 1) 取历史快照（复制，避免在 await 期间持有可变借用）
    let history = session.render_history();

    // 2) 组装 memories：历史在前，真实记忆在后
    let mut items: Vec<crate::memory::MemoryItem> = Vec::new();
    if !history.is_empty() {
        items.push(crate::memory::MemoryItem::new(
            "__session_history__",
            history,
            "session",
            1.0,  // 分数拉满：历史比任何记忆都重要
            0.0,  // 年龄 0：不衰减
        ));
    }

    // 3) 调原方法
    let mut outcome = orch
        .handle_turn_with_recall_and_items_with_ident(persona, &user_text, items, &ident)
        .await?;
    outcome.transcription = transcription;

    // 4) 记入会话（记的是转写后的文本，见本函数文档）
    session.push(Turn::new(&user_text, &outcome.reply, outcome.executed));

    // 5) 反思：副作用。走到这里 outcome 已经定了，下面任何失败都只能影响日志。
    //
    //    注意 `?` 只出现在上面两处 —— 反思这一段从头到尾没有 `?`，
    //    这是「不能影响回复」在类型层面的体现：不是靠 review 保证，是写不出来。
    maybe_evolve(
        evolve,
        evolve_cfg,
        guard,
        reflector,
        persona_core,
        persona,
        session,
    )
    .await;

    Ok(outcome)
}

/// 团队模式的一轮：主代理分诊 + 委派 + 汇总，然后记进历史并反思。
///
/// # 与 [`handle_turn_in_session_with_media`] 的关系
///
/// 两者**结构完全一致**：转写 → 取历史 → 跑一轮 → 记历史 → 反思。
/// 唯一差别是「跑一轮」调的是 `Supervisor` 而不是 `Orchestrator`。
///
/// 为什么不是让 `Supervisor` 内部调 `handle_turn_in_session`：
/// 那样主管就要认识 `Session` / `EvolveState` / `Reflector` 这一整套会话概念，
/// 而它的定位只是「一轮怎么分诊」。会话是**调用方**的职责，
/// 团队只是「跑一轮」的一种实现。
///
/// # 返回值
///
/// 返回 [`crate::team::TeamOutcome`]（带委派明细）而不是 `TurnOutcome`：
/// HTTP 层要往响应里写 `jarvis.delegations`，若在这里就把明细丢掉，
/// 后面没有任何地方能补回来。
pub async fn handle_team_turn_in_session(
    supervisor: &crate::team::Supervisor,
    session: &mut Session,
    evolve: &mut EvolveState,
    evolve_cfg: &EvolveConfig,
    guard: &Guard,
    reflector: Option<&Reflector>,
    persona_core: &str,
    persona: &Persona,
    input: crate::orchestrator::TurnInput,
) -> Result<crate::team::TeamOutcome> {
    // 0) 先解析输入（有音频才真的转写）。
    //    放在取历史之前：与 `handle_turn_in_session_with_media` 同序，
    //    两种模式的时序差异越小，行为分叉越少。
    let ctx = TeamTurnContext {
        session,
        evolve,
        evolve_cfg,
        guard,
        reflector,
        persona_core,
        persona,
    };
    ctx.run(supervisor, input, None).await
}

/// 流式版的 [`handle_team_turn_in_session`]。
///
/// # 会话历史的写入时机没有变
///
/// 仍然在**整轮结束之后**才 `session.push`。不能因为「流式」就提前写 ——
/// 那时的 `reply` 还不完整，写进去会让下一轮看到半句话。
///
/// 代价是：若这一轮中途失败，历史里没有这一轮（与非流式版一致）。
/// 这个行为是对的：失败的轮次不该污染上下文。
#[allow(clippy::too_many_arguments)]
pub async fn handle_team_turn_in_session_streaming(
    supervisor: &crate::team::Supervisor,
    session: &mut Session,
    evolve: &mut EvolveState,
    evolve_cfg: &EvolveConfig,
    guard: &Guard,
    reflector: Option<&Reflector>,
    persona_core: &str,
    persona: &Persona,
    input: crate::orchestrator::TurnInput,
    sink: &mut (dyn for<'a> FnMut(&'a str) + Send),
) -> Result<crate::team::TeamOutcome> {
    let ctx = TeamTurnContext {
        session,
        evolve,
        evolve_cfg,
        guard,
        reflector,
        persona_core,
        persona,
    };
    ctx.run(supervisor, input, Some(sink)).await
}

/// 把团队一轮的六个借入参数打包，避免 `async fn` 参数表爆炸。
///
/// # 为什么用结构体而不是继续加参数
///
/// `handle_team_turn_in_session` 已经有 9 个参数。函数内部还要再调
/// 「转写 → 跑 → 记 → 反思」四个阶段，每个阶段都要用其中几个 ——
/// 若都写成独立 `async fn`，每个都要把 9 个参数抄一遍。
/// 打包之后，内部辅助函数只需要一个 `&mut TeamTurnContext`。
struct TeamTurnContext<'a> {
    session: &'a mut Session,
    evolve: &'a mut EvolveState,
    evolve_cfg: &'a EvolveConfig,
    guard: &'a Guard,
    reflector: Option<&'a Reflector>,
    persona_core: &'a str,
    persona: &'a Persona,
}

impl TeamTurnContext<'_> {
    async fn run(
        self,
        supervisor: &crate::team::Supervisor,
        input: crate::orchestrator::TurnInput,
        mut sink: Option<&mut (dyn for<'a> FnMut(&'a str) + Send)>,
    ) -> Result<crate::team::TeamOutcome> {
        // 1) 转写（由主管内部的编排器完成，见 `Supervisor::handle_turn_with_media`）
        //
        //    `ident` 先取出来（`input` 会被 consume）；团队路径的钩子 payload
        //    与单大脑路径必须是同一份身份 —— 否则「按群屏蔽」在团队模式下失效。
        let ident = input.ident.clone();
        let (user_text, transcription) = if input.has_audio() {
            // 借用 supervisor 内部的解析入口，避免在这里重写 STT 逻辑。
            supervisor.resolve_turn_input(input).await?
        } else {
            (input.text, None)
        };

        // 2) 历史快照 → 作为额外注入项
        let history = self.session.render_history();
        let mut items: Vec<crate::memory::MemoryItem> = Vec::new();
        if !history.is_empty() {
            items.push(crate::memory::MemoryItem::new(
                "__session_history__",
                history,
                "session",
                1.0,
                0.0,
            ));
        }

        // 3) 跑一轮（分诊 + 委派 + 汇总）。有 sink 走流式入口。
        let mut outcome = match sink.as_mut() {
            Some(s) => {
                supervisor
                    .handle_turn_with_items_streaming_and_ident(
                        self.persona,
                        &user_text,
                        items,
                        &mut **s,
                        &ident,
                    )
                    .await?
            }
            None => {
                supervisor
                    .handle_turn_with_items_and_ident(self.persona, &user_text, items, &ident)
                    .await?
            }
        };
        outcome.transcription = transcription;

        // 4) 记入历史（记转写后文本，与单大脑路径同口径）
        self.session.push(Turn::new(
            &user_text,
            &outcome.reply,
            outcome.executed,
        ));

        // 5) 反思（纯副作用，失败只记日志 —— 这一段没有 `?`）
        maybe_evolve(
            self.evolve,
            self.evolve_cfg,
            self.guard,
            self.reflector,
            self.persona_core,
            self.persona,
            self.session,
        )
        .await;

        Ok(outcome)
    }
}

/// 「该不该反思」+「反思一次」的全部逻辑。
///
/// 抽成独立函数而不是内联：它没有返回值、没有错误传播，是一段
/// **纯副作用**。独立成函数的价值是让 `handle_turn_in_session` 的主干
/// 保持「取历史 → 调编排 → 记入会话 → 返回」这四步可读，
/// 而不是被三十行反思代码打断。
async fn maybe_evolve(
    evolve: &mut EvolveState,
    cfg: &EvolveConfig,
    guard: &Guard,
    reflector: Option<&Reflector>,
    persona_core: &str,
    persona: &Persona,
    session: &Session,
) {
    if !cfg.enabled {
        return;
    }

    let turn_count = session.len();
    if !evolve.should_reflect(turn_count, cfg) {
        debug!(turn_count, "未到反思时机");
        return;
    }

    // 开了演化但没给反思器：这是装配错误，不是运行时故障。
    // 不写冷却时间戳 —— 一旦写了，等反射器装上还要再白等一个冷却期。
    let Some(reflector) = reflector else {
        debug!("演化已启用但未提供反思器，本轮跳过");
        return;
    };

    // 已有特质 = 已落库的（Persona）+ 本进程刚学到的（EvolveState）。
    // 漏掉后一半，模型会把同一条结论反复提，库里堆出语义重复的条目。
    let mut existing = persona.pairs();
    existing.extend(evolve.applied_pairs());

    let dialogs = deque_to_dialogs(session.turns());
    debug!(
        turn_count,
        dialogs = dialogs.len(),
        existing = existing.len(),
        "开始反思"
    );

    // 超时 + 错误，两种都只记日志。用 match 而不是 `?` 是有意的：
    // 这里没有可传播的上下文，上层也不该知道反思挂过。
    match tokio::time::timeout(
        std::time::Duration::from_secs(REFLECT_TIMEOUT_SECS),
        reflector.reflect(persona_core, &existing, &dialogs),
    )
    .await
    {
        Err(_) => {
            warn!(
                timeout_secs = REFLECT_TIMEOUT_SECS,
                "反思超时，本轮放弃（不影响回复）"
            );
        }
        Ok(Err(e)) => {
            // 典型原因：上游 5xx、模型吐了非 JSON。
            // 都不该让用户的这一轮失败 —— 回复早就发出去了。
            warn!(error = %e, "反思失败，忽略（不影响回复）");
        }
        Ok(Ok(outcome)) => {
            let summary = evolve.record(
                turn_count,
                &outcome,
                guard,
                persona_core,
                cfg.min_confidence,
            );
            info!(
                turn_count,
                applied = summary.applied,
                rejected = summary.rejected,
                total = evolve.total_reflections(),
                note = %outcome.note,
                "反思完成"
            );
        }
    }
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::error::BrainError;
    use crate::llm::Message;
    use crate::orchestrator::{FallbackPolicy, OrchestratorConfig, TaskExecutor};
    use crate::persona::evolve::MAX_APPLIED_PER_ROUND;
    use crate::persona::reflect::{ChatBackend, ReflectConfig};
    use crate::audio::{MockSttBackend, SttRouter};
    use crate::orchestrator::{AudioInput, TurnInput};
    use jarvis_proto::{Ack, Frame, TaskRequest};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;

    fn turn(n: usize) -> Turn {
        Turn::new(format!("问题 {n}"), format!("回答 {n}"), false)
    }

    #[test]
    fn push_keeps_order() {
        let mut s = Session::with_default_config();
        s.push(turn(1));
        s.push(turn(2));
        assert_eq!(s.len(), 2);
        assert_eq!(s.turns()[0].user, "问题 1");
        assert_eq!(s.turns()[1].user, "问题 2");
    }

    #[test]
    fn max_turns_evicts_oldest() {
        let mut s = Session::new(SessionConfig {
            max_turns: 3,
            max_history_chars: 100_000,
            ..Default::default()
        });
        for i in 0..5 {
            s.push(turn(i));
        }
        assert_eq!(s.len(), 3);
        // 保留的应该是最新的三个
        assert_eq!(s.turns()[0].user, "问题 2");
        assert_eq!(s.turns()[2].user, "问题 4");
    }

    #[test]
    fn max_chars_evicts_oldest() {
        let mut s = Session::new(SessionConfig {
            max_turns: 100,
            max_history_chars: 40,
            max_assistant_chars: 400,
            enable_summary: true,
        });
        // 每轮约 9 字符（"问题 0" + "回答 0"），40 字符能装 4 轮左右
        for i in 0..10 {
            s.push(turn(i));
        }
        assert!(s.total_chars <= 40, "实际 {} 字符", s.total_chars);
        assert!(!s.is_empty(), "不能裁到空");
    }

    #[test]
    fn render_includes_history() {
        let mut s = Session::with_default_config();
        s.push(turn(1));
        let out = s.render_history();
        assert!(out.contains("最近对话"));
        assert!(out.contains("问题 1"));
        assert!(out.contains("回答 1"));
    }

    #[test]
    fn render_empty_is_empty_string() {
        let s = Session::with_default_config();
        assert_eq!(s.render_history(), "");
    }

    #[test]
    fn long_assistant_is_truncated_in_render() {
        let mut s = Session::new(SessionConfig {
            max_assistant_chars: 10,
            ..Default::default()
        });
        s.push(Turn::new("q", "0123456789ABCDEF", false));
        let out = s.render_history();
        assert!(out.contains("0123456789…"), "长回复应被截断: {out}");
        assert!(!out.contains("ABCDEF"), "截断后不该有余下部分");
    }

    #[test]
    fn clear_resets_everything() {
        let mut s = Session::with_default_config();
        s.push(turn(1));
        s.summary = Some(Summary {
            text: "摘要".into(),
            covered_turns: 1,
        });
        s.clear();
        assert!(s.is_empty());
        assert!(s.summary().is_none());
        assert_eq!(s.total_chars, 0);
        assert_eq!(s.render_history(), "");
    }

    #[test]
    fn summary_appears_before_recent_turns() {
        let mut s = Session::with_default_config();
        s.summary = Some(Summary {
            text: "他们聊过服务器部署".into(),
            covered_turns: 5,
        });
        s.push(turn(9));
        let out = s.render_history();
        let sum_pos = out.find("更早的对话摘要").expect("应含摘要段");
        let recent_pos = out.find("最近对话").expect("应含最近段");
        assert!(sum_pos < recent_pos, "摘要应排在最近对话之前");
    }

    // -----------------------------------------------------------------------
    // 人格演化接线（反思是副作用这一条必须在集成层验证）
    // -----------------------------------------------------------------------

    /// 测试用执行部：这三条测试都不下发任务，方法体保持最小。
    struct NeverExecutor {
        submitted: AtomicUsize,
    }

    impl NeverExecutor {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                submitted: AtomicUsize::new(0),
            })
        }
    }

    #[async_trait::async_trait]
    impl TaskExecutor for NeverExecutor {
        async fn submit(&self, _task: TaskRequest) -> Result<Ack> {
            self.submitted.fetch_add(1, Ordering::SeqCst);
            Ok(Ack {
                task_id: "t".into(),
                accepted: true,
                estimated_seconds: 0,
                reason: String::new(),
            })
        }

        async fn cancel(&self, _task_id: &str) -> Result<()> {
            Ok(())
        }

        fn subscribe(&self, _task_id: &str) -> tokio::sync::broadcast::Receiver<Frame> {
            tokio::sync::broadcast::channel(8).1
        }
    }

    /// 编排器必须「确定成功」。用连不上的 LLM + Degrade 策略：
    /// 判断失败 → 直接回固定文案，整轮 Ok。这样断言失败时
    /// 一定是我们接的反思出了问题，而不是编排器本身抖了。
    fn degrading_orch() -> Orchestrator {
        let llm = Arc::new(
            LlmClient::new("http://127.0.0.1:1/v1", "", "stub")
                .expect("配置合法")
                .with_max_retries(0),
        );
        Orchestrator::new(
            llm,
            NeverExecutor::new(),
            OrchestratorConfig {
                on_decide_failure: FallbackPolicy::Degrade,
                on_summarize_failure: FallbackPolicy::Degrade,
                ..Default::default()
            },
        )
    }

    fn test_guard() -> Guard {
        Guard::new(crate::persona::guard::GuardConfig::default())
    }

    // -----------------------------------------------------------------------
    // 语音轮次（handle_turn_in_session_with_media）
    // -----------------------------------------------------------------------

    /// 关键不变量：语音轮次的历史里存的是**转写文本**，不是占位符。
    ///
    /// 为什么这条最重要：历史会被注入下一轮的提示词。存占位符 → 模型下一轮
    /// 看到「[语音][语音]」，既接不上话也没法被反思器理解。存转写文本 →
    /// 语音轮次与打字轮次在历史里完全等价，这才是「一等能力」。
    #[tokio::test]
    async fn media_turn_records_transcribed_text_in_history() {
        let orch = degrading_orch().with_stt(Arc::new(SttRouter::new(vec![Arc::new(
            MockSttBackend::new("语音说出来的原话").with_name("local"),
        )])));
        let mut session = Session::with_default_config();
        let mut evolve = EvolveState::new();
        let cfg = EvolveConfig::default();
        let guard = test_guard();
        let persona = Persona::new("我是 jarvis。");

        let out = handle_turn_in_session_with_media(
            &orch,
            &mut session,
            &mut evolve,
            &cfg,
            &guard,
            None,
            &persona.core,
            &persona,
            TurnInput::default().with_audio(AudioInput::new(
                b"RIFF....WAVEfake".to_vec(),
                "v.wav",
            )),
        )
        .await
        .expect("语音轮次应能完成");

        assert_eq!(session.len(), 1);
        assert_eq!(
            session.turns()[0].user, "语音说出来的原话",
            "历史必须记转写文本，不能是占位符"
        );
        let t = out.transcription.expect("必须带出转写信息");
        assert_eq!(t.backend, "local");
        assert!(t.original_had_audio);
    }

    /// 纯文本仍然走老路（历史与 transcription 都不变）。
    #[tokio::test]
    async fn text_turn_through_media_path_stays_identical() {
        let orch = degrading_orch();
        let mut session = Session::with_default_config();
        let mut evolve = EvolveState::new();
        let cfg = EvolveConfig::default();
        let guard = test_guard();
        let persona = Persona::new("我是 jarvis。");

        let out = handle_turn_in_session_with_media(
            &orch,
            &mut session,
            &mut evolve,
            &cfg,
            &guard,
            None,
            &persona.core,
            &persona,
            TurnInput::text("打字说的话"),
        )
        .await
        .expect("应成功");

        assert!(out.transcription.is_none(), "纯文本不该有转写信息");
        assert_eq!(session.turns()[0].user, "打字说的话");
    }

    /// 只发语音且转写全失败 → 报错，且**不能**往历史里写空串。
    #[tokio::test]
    async fn failed_media_turn_does_not_pollute_history() {
        let orch = degrading_orch().with_stt(Arc::new(SttRouter::new(vec![Arc::new(
            MockSttBackend::failing(crate::audio::AudioError::EmptyResult).with_name("local"),
        )])));
        let mut session = Session::with_default_config();
        let mut evolve = EvolveState::new();
        let cfg = EvolveConfig::default();
        let guard = test_guard();
        let persona = Persona::new("我是 jarvis。");

        let e = handle_turn_in_session_with_media(
            &orch,
            &mut session,
            &mut evolve,
            &cfg,
            &guard,
            None,
            &persona.core,
            &persona,
            TurnInput::default().with_audio(AudioInput::new(b"x".to_vec(), "v.wav")),
        )
        .await
        .expect_err("转写全失败必须报错");

        assert!(matches!(e, BrainError::Orchestration(_)), "{e:?}");
        assert!(session.is_empty(), "失败的轮次不该留在历史里");
    }

    fn ready_session() -> Session {
        // 预置 9 轮：push 这一轮之后正好 10 轮 = 默认 min_turns_between，
        // 同时 20 条 DialogTurn 刚好够反思器内部的门槛。
        let mut s = Session::with_default_config();
        for i in 0..9 {
            s.push(turn(i));
        }
        s
    }

    fn enabled_cfg() -> EvolveConfig {
        EvolveConfig {
            enabled: true,
            ..Default::default()
        }
    }

    /// 成功返回固定反思 JSON 的后端。
    struct GoodBackend {
        calls: AtomicUsize,
    }

    #[async_trait::async_trait]
    impl ChatBackend for GoodBackend {
        async fn complete(&self, _messages: &[Message]) -> Result<String> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Ok(r#"{"candidates":[{"key":"称呼","value":"称呼用户为「你」",
                "evidence":["第 1 轮","第 4 轮","第 7 轮"],
                "counter_evidence":["第 5 轮用了敬语"],
                "counter_handled":"第 5 轮是首次接触，之后都改回「你」了"}]}"#
                .to_string())
        }
    }

    /// 必然失败的后端：模拟上游 5xx / 吐了非 JSON。
    struct FailingBackend {
        calls: AtomicUsize,
    }

    #[async_trait::async_trait]
    impl ChatBackend for FailingBackend {
        async fn complete(&self, _messages: &[Message]) -> Result<String> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Err(BrainError::Config("mock 反思后端故意失败".into()))
        }
    }

    fn reflector_with(backend: Arc<dyn ChatBackend>) -> Reflector {
        Reflector::new(backend, test_guard(), ReflectConfig::default())
    }

    #[tokio::test]
    async fn reflection_failure_does_not_break_the_turn() {
        // 核心要求：反思失败不能影响这一轮的回复
        let orch = degrading_orch();
        let mut session = ready_session();
        let mut evolve = EvolveState::new();
        let cfg = enabled_cfg();
        let guard = test_guard();
        let back = Arc::new(FailingBackend {
            calls: AtomicUsize::new(0),
        });
        let reflector = reflector_with(back.clone());
        let persona = Persona::new("我是 jarvis，回答简洁直接。");

        let out = handle_turn_in_session(
            &orch,
            &mut session,
            &mut evolve,
            &cfg,
            &guard,
            Some(&reflector),
            &persona.core,
            &persona,
            "再问一句",
        )
        .await
        .expect("反思失败不该让整轮失败");

        assert_eq!(back.calls.load(Ordering::SeqCst), 1, "应真的调了一次反思");
        assert!(
            !out.reply.trim().is_empty(),
            "回复必须正常返回，实际 {:?}",
            out.reply
        );
        // 失败的那次不该被记成「一次反思」，否则会白等一个冷却期
        assert_eq!(evolve.total_reflections(), 0);
        assert!(evolve.applied().is_empty());
        assert_eq!(session.len(), 10, "这一轮仍要记入会话");
    }

    #[tokio::test]
    async fn disabled_evolution_never_calls_reflector() {
        let orch = degrading_orch();
        let mut session = ready_session();
        let mut evolve = EvolveState::new();
        let cfg = EvolveConfig::default(); // enabled = false
        let guard = test_guard();
        let back = Arc::new(GoodBackend {
            calls: AtomicUsize::new(0),
        });
        let reflector = reflector_with(back.clone());
        let persona = Persona::new("我是 jarvis，回答简洁直接。");

        handle_turn_in_session(
            &orch,
            &mut session,
            &mut evolve,
            &cfg,
            &guard,
            Some(&reflector),
            &persona.core,
            &persona,
            "再问一句",
        )
        .await
        .expect("正常对话");

        assert_eq!(
            back.calls.load(Ordering::SeqCst),
            0,
            "默认关意味着一次反思调用都不该发生"
        );
        assert_eq!(evolve.total_reflections(), 0);
    }

    #[tokio::test]
    async fn enabled_evolution_records_applied_traits() {
        let orch = degrading_orch();
        let mut session = ready_session();
        let mut evolve = EvolveState::new();
        let cfg = enabled_cfg();
        let guard = test_guard();
        let back = Arc::new(GoodBackend {
            calls: AtomicUsize::new(0),
        });
        let reflector = reflector_with(back.clone());
        let persona = Persona::new("我是 jarvis，回答简洁直接。");

        handle_turn_in_session(
            &orch,
            &mut session,
            &mut evolve,
            &cfg,
            &guard,
            Some(&reflector),
            &persona.core,
            &persona,
            "再问一句",
        )
        .await
        .expect("正常对话");

        assert_eq!(back.calls.load(Ordering::SeqCst), 1);
        assert_eq!(evolve.total_reflections(), 1);
        assert_eq!(evolve.applied().len(), 1, "{:?}", evolve.rejected());
        assert_eq!(evolve.applied()[0].key, "称呼");
        assert_eq!(evolve.applied()[0].at_turn, 10);
        // 3 条证据 → 0.16，且必须 ≥ 演化门槛 0.15
        assert!(evolve.applied()[0].confidence >= 0.15);
        assert!(evolve.applied().len() <= MAX_APPLIED_PER_ROUND);
    }

    #[tokio::test]
    async fn cooldown_prevents_second_reflection() {
        let orch = degrading_orch();
        let mut session = ready_session();
        let mut evolve = EvolveState::new();
        let cfg = enabled_cfg();
        let guard = test_guard();
        let back = Arc::new(GoodBackend {
            calls: AtomicUsize::new(0),
        });
        let reflector = reflector_with(back.clone());
        let persona = Persona::new("我是 jarvis，回答简洁直接。");

        // 第 10 轮：反思一次
        handle_turn_in_session(
            &orch,
            &mut session,
            &mut evolve,
            &cfg,
            &guard,
            Some(&reflector),
            &persona.core,
            &persona,
            "第一句",
        )
        .await
        .unwrap();

        // 紧接着的几轮都在冷却期（20 轮）里
        for _ in 0..3 {
            handle_turn_in_session(
                &orch,
                &mut session,
                &mut evolve,
                &cfg,
                &guard,
                Some(&reflector),
                &persona.core,
                &persona,
                "继续",
            )
            .await
            .unwrap();
        }

        assert_eq!(
            back.calls.load(Ordering::SeqCst),
            1,
            "冷却期内不该再调反思"
        );
        assert_eq!(evolve.total_reflections(), 1);
    }

    #[tokio::test]
    async fn missing_reflector_is_not_an_error() {
        // 开了演化却没装配反思器：跳过，不报错也不用掉冷却
        let orch = degrading_orch();
        let mut session = ready_session();
        let mut evolve = EvolveState::new();
        let cfg = enabled_cfg();
        let guard = test_guard();
        let persona = Persona::new("我是 jarvis，回答简洁直接。");

        let out = handle_turn_in_session(
            &orch,
            &mut session,
            &mut evolve,
            &cfg,
            &guard,
            None,
            &persona.core,
            &persona,
            "再问一句",
        )
        .await
        .expect("没有反思器也要能正常对话");

        assert!(!out.reply.trim().is_empty());
        assert_eq!(evolve.total_reflections(), 0);
        assert_eq!(
            evolve.last_reflect_at_turn(),
            None,
            "装配缺失不该写冷却戳"
        );
    }
}



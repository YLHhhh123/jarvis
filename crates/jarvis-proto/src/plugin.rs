//! 插件进程隔离：协议定义。
//!
//! # 这个模块解决什么
//!
//! 崩溃防护做到「panic 隔离 + 熔断」之后，剩下唯一防不住的是 `abort()` ——
//! 那是进程级终止，`catch_unwind` 和 `tokio::spawn` 都拦不住。
//!
//! 要真防住，插件必须跑在**独立进程**里。进程死了，决策部重启它就行。
//!
//! # 设计要点
//!
//! **trait 不变**。`RemoteChatProvider` 实现现有的 `ChatProvider`，
//! 上层 `Orchestrator` 一行不用改。隔离是部署形态的变化，不是架构的变化。
//!
//! # 协议
//!
//! 复用现有 `Frame` 的传输层（`FrameTransport` + JSON Lines），
//! 但用独立的 `PluginFrame` 枚举 —— 插件协议与执行协议是两件事，
//! 混在一个枚举里会让两边的演化互相牵制。
//!
//! ```text
//! 决策部                          插件宿主进程
//!   │  PluginFrame::Hello  ──────>  │
//!   │  <──────  PluginFrame::Ready  │
//!   │  PluginFrame::Chat    ──────>  │
//!   │  <──────  PluginFrame::ChatOk │
//!   │  ...                           │
//!   │  <──────  PluginFrame::Bye    │  （进程要退出）
//! ```
//!
//! # 流式：为什么是批量刷出
//!
//! 评估数据（`examples/isolation_cost.rs`）显示：逐 token 一帧会让跨进程
//! 开销占到 LLM 延迟的 27%。所以流式**必须批量刷出**（每 20 个 token 一帧），
//! 而不是每来一个 token 就写一次管道。
//!
//! 流式走三个帧：
//!
//! ```text
//! Chat       决策部 → 宿主   （带 stream: true）
//! ChatChunk  宿主 → 决策部   （零到多帧，每帧一批增量）
//! ChatDone   宿主 → 决策部   （收尾：完整正文 + 用量 + 是否见到 finish）
//! ```
//!
//! # 老宿主怎么办
//!
//! 协议版本升到 2。版本 1 的宿主不认识 `ChatChunk` / `ChatDone`，
//! 它会用 `ChatOk` 回一个完整结果 —— 那条路径仍然可用（`RemoteChatProvider`
//! 认两种收尾）。所以「决策部升级、宿主没升」不会坏，只是失去逐字效果。
//!
//! 反过来（宿主升了、决策部没升）也不会坏：老决策部发 `Chat` 不带
//! `stream`，宿主按非流式处理，回 `ChatOk`。
//!
//! 这个双向兼容是**刻意**的 —— 两个二进制独立部署，升级顺序不可控。
//!
//! # 版本 3：钩子与工具
//!
//! 版本 2 的协议只能表达「替我做一次对话」。版本 3 加了两个能力位：
//!
//! ```text
//! 钩子（决策部在主流程的 4 个时机上回调宿主）
//!   HookList  ──────>  │  「你挂哪些钩子？」
//!   <──────  HookListOk │  [{hook, priority}, ...]（空数组 = 都不挂）
//!   HookCall  ──────>  │  {hook, payload}
//!   <──────  HookResult │  Continue / Modified / Blocked
//!
//! 工具（宿主向决策部注册能力，由模型调用）
//!   ToolList  ──────>  │
//!   <──────  ToolListOk │  [{name, description, parameters(JSON Schema)}, ...]
//!   ToolCall  ──────>  │  {tool, arguments}
//!   <──────  ToolResult │  {ok, content} / {ok: false, error}
//! ```
//!
//! **向后兼容的落点**：`HookListOk` 的 `hooks` / `ToolListOk` 的 `tools`
//! 都是 `#[serde(default)]` 的空数组。老宿主不认识这两个帧时，
//! 决策部把「空清单」当成「没有钩子 / 没有工具」，整轮正常跑 ——
//! 钩子表为空时主流程一个额外帧都不发（见 `RemoteHookHost::has_any`）。
//!
//! 这正是「版本不匹配」与「版本匹配但功能缺失」在体验上必须一致的地方：
//! 用户不该因为宿主的版本号而看到完全不同的对话行为。

use serde::{Deserialize, Serialize};

// 平台能力位的两个帧**结构体定义在 lib.rs**（`PlatformCallRequest` /
// `PlatformResultFrame`）：执行部协议 `Frame` 也要用它们，而
// `jarvis_proto::plugin` 是插件协议的子模块 —— 让 `lib.rs` 反向依赖子模块的
// 类型会形成一个只为了一个 struct 的循环引用。所以两个结构体留在一处
// （lib.rs），这里只把它们挂进 `PluginFrame` 枚举。
//
// v5 的宿主能力帧同理（`HostCallRequest` / `HostResultFrame`）。
pub use crate::{HostCallRequest, HostResultFrame, PlatformCallRequest, PlatformResultFrame};

/// 插件宿主的协议帧。
///
/// 与 `jarvis_proto::Frame` 平行的另一套枚举。刻意分开：
/// 执行部的协议是「任务生命周期」，插件的协议是「请求-响应」，
/// 混在一起会让 `Frame` 膨胀成一个什么都装的枚举。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum PluginFrame {
    /// 握手：决策部 → 插件宿主。
    ///
    /// 带上协议版本，让「版本不匹配」在握手时就报错，
    /// 而不是等到某个字段解析失败才发现。
    Hello(PluginHello),

    /// 握手应答：插件宿主 → 决策部。
    ///
    /// 带上它实际加载了哪些插件 —— 决策部据此知道「这个进程能干什么」。
    Ready(PluginReady),

    /// 一次对话请求：决策部 → 插件宿主。
    Chat(ChatRequest),

    /// 对话成功：插件宿主 → 决策部。
    ChatOk(ChatResponse),

    /// 对话失败：插件宿主 → 决策部。
    ///
    /// 与 `ChatOk` 分开而不是「带 ok 字段的统一响应」：
    /// 失败时不该有 content/usage，用两个变体让类型系统替我们检查。
    ChatErr(ChatError),

    /// 流式增量：插件宿主 → 决策部。
    ///
    /// 一次流式回复会产生**零到多**个这种帧。每个帧带一批增量文本，
    /// 而不是一个 token —— 逐 token 一帧会让跨进程开销吃掉延迟收益。
    ///
    /// 收到这个帧只表示「又出来一段」，**不代表成功**：流可能中途断掉，
    /// 那时不会再有 `ChatDone`，决策部按「没有 finish_reason」处理。
    ChatChunk(ChatChunk),

    /// 流式收尾：插件宿主 → 决策部。
    ///
    /// 带完整正文与用量。`ChatChunk` 负责「逐字显示」，这个帧负责
    /// 「最终结果是什么」—— 两者分开的理由：增量可能被调用方丢弃
    /// （比如前端不显示打字机效果），但完整正文永远需要。
    ChatDone(ChatDone),

    /// 宿主即将退出（正常关闭）。
    Bye(ByeNotice),

    // ------------------------------------------------------------------
    // 版本 3：钩子能力位 + 工具能力位
    // ------------------------------------------------------------------
    //
    // # 为什么加这两组帧
    //
    // 版本 2 的协议只能表达「替我做一次对话」。而插件真正有用的地方是
    // **挂在别人的流程上**：改一改提示词、拦一条不该发的回复、注册一个
    // 自己的工具。AstrBot 用 24 个钩子点覆盖这些场景，这里归并成 4 类
    // （见 [`HOOK_ON_LLM_REQUEST`] 等常量），因为其余 20 个都能落到这 4 个
    // 时机上 —— 帧数量少，宿主实现成本就低，跨进程往返也少。
    //
    // # 为什么「列清单」也要一个帧
    //
    // 决策部不能假设宿主挂了哪些钩子。它必须先问（`HookList`），拿到
    // 清单后才知道「这轮要不要发 HookCall」。否则每一轮都要盲发 4 个帧，
    // 而宿主可能一个都不认 —— 那 4 次往返全是白跑的。
    /// 查询钩子清单：决策部 → 宿主。
    HookList(HookListRequest),

    /// 钩子清单：宿主 → 决策部。
    ///
    /// 空 `hooks` 是**完全合法**的回答，含义是「我什么都不挂」。
    /// 决策部据此把钩子表当作空表，后续一轮对话里一个钩子帧都不发。
    HookListOk(HookListResponse),

    /// 调用一个钩子：决策部 → 宿主。
    HookCall(HookCallRequest),

    /// 钩子结果：宿主 → 决策部。
    ///
    /// 三种结果见 [`HookOutcome`]：放行 / 改写 / 拦下。
    HookResult(HookResultFrame),

    /// 查询工具清单：决策部 → 宿主。
    ToolList(ToolListRequest),

    /// 工具清单：宿主 → 决策部。
    ToolListOk(ToolListResponse),

    /// 调用一个工具：决策部 → 宿主。
    ToolCall(ToolCallRequest),

    /// 工具结果：宿主 → 决策部。
    ///
    /// 成功与失败用同一个帧（带 `ok` 字段）而不是两个变体：
    /// 工具的失败是**业务结果**（参数不对、查不到），不是协议错误，
    /// 上层要把它当成「模型拿到的一段文本」继续往下走。
    ToolResult(ToolResultFrame),

    // ------------------------------------------------------------------
    // 版本 4：平台能力位
    // ------------------------------------------------------------------
    //
    // # 为什么是「宿主主动发起」
    //
    // 前三版的所有帧都是**决策部问、宿主答**。平台动作不是这个形状：
    // 插件的业务逻辑在运行中忽然需要「发一条消息」，那一刻决策部并不在
    // 问它任何事。做成「决策部轮询宿主有没有要发的」等于把推送变成拉取，
    // 延迟与 CPU 都白花。
    //
    // 所以这一对帧方向反过来：`PlatformCall` 由宿主发出（请求），
    // `PlatformResult` 由决策部/执行部回来（应答）。它们仍然靠
    // `request_id` 配对，于是宿主的读循环可以用与 `Chat` 完全相同
    // 的分发逻辑处理它们 —— 不需要第二套状态机。
    //
    // # 为什么不是「宿主自己连适配器」
    //
    // 宿主是**每个插件进程一份**的沙箱，它不知道外面有几个适配器、
    // 哪个在线、哪个支持这个动作。这些知识在执行部的适配器注册表里。
    // 让宿主自己去找适配器，等于把注册表复制到每个宿主进程里。
    /// 一次平台动作调用：宿主 → 决策部（→ 执行部 → 适配器）。
    PlatformCall(PlatformCallRequest),

    /// 平台动作的结果：决策部 → 宿主。
    ///
    /// 与 `ToolResult` 同一条口径：`ok=false` 是**业务结果**（动作不支持、
    /// 适配器不在线、平台侧拒绝），不是协议错误。宿主把它原样抛回给
    /// 插件，插件据此决定降级还是报错。
    PlatformResult(PlatformResultFrame),

    // ------------------------------------------------------------------
    // 版本 5：宿主能力位
    // ------------------------------------------------------------------
    //
    // # 与 v4 的根本差别：**这条链不进执行部**
    //
    // 平台动作问的是「外面那个平台」—— 那件事只有适配器知道，所以请求要
    // 经执行部转一手。宿主能力问的是「我们这个系统自己知道什么」：
    // 内核注册了哪些工具、库里有哪些人格、配置里有没有权限分级。
    // 适配器对这些一无所知，转给它只会得到一条「没有在线适配器」——
    // 一个与真实原因毫不相干的错误。
    //
    // 所以 `HostCall` 由宿主发出、**到内核就停**。`media.download` 是唯一
    // 一个需要执行部的能力（它有网络与文件系统），而那一次转手由内核完成，
    // 宿主看不到 —— 它只看到「问内核，内核回答」。
    //
    // # 为什么方向仍然是宿主发起
    //
    // 与 v4 同因：插件的业务逻辑在运行中忽然要「列一下命令表」，那一刻
    // 内核并没有在问它任何事。做成「内核轮询宿主有没有想问的」等于把推送
    // 变成拉取，延迟与 CPU 都白花。
    /// 一次宿主能力调用：宿主 → 内核（**不经执行部**）。
    HostCall(HostCallRequest),

    /// 宿主能力的结果：内核 → 宿主。
    ///
    /// `ok=false` 同样是**业务结果**：内核不认识这个动作、需要配置里先定义
    /// 管理员、下载被沙箱拒了 —— 全都是正常回答，宿主转成
    /// `HostCapabilityMissing` 抛回插件。
    HostResult(HostResultFrame),
}

// ---------------------------------------------------------------------------
// 钩子：4 类时机
// ---------------------------------------------------------------------------
//
// AstrBot 有 24 个钩子点，这里归并成 4 个。归并的依据是**决策部主流程上
// 真正存在的分歧点**，不是「AstrBot 有什么」：
//
// | 这里的钩子 | 覆盖 AstrBot 的哪些点 |
// |---|---|
// | `on_turn_begin` | 收到消息、预处理、是否响应、限流、唤醒词 |
// | `on_llm_request` | 请求前改上下文、注入人格、拼工具说明、改模型参数 |
// | `on_llm_response` | 拿到回复后改写、过滤、补格式、算 token |
// | `on_turn_end` | 发送后统计、写历史、清理会话状态、失败回调 |
//
// 归并的理由：钩子的**能力**取决于它在流程里的位置，不取决于它的名字。
// 24 个名字里有一半落在同一个位置上（比如「请求前」有 5 个不同的钩子
// 分别改人格、改上下文、改工具、改参数、改模型），它们能做的事完全一样
// —— 都是「拿到 messages，交回 messages」。做成 5 个帧只是让宿主多写
// 5 个 match 分支。

/// 钩子名：调模型之前。可以改写 `messages`。
pub const HOOK_ON_LLM_REQUEST: &str = "on_llm_request";

/// 钩子名：拿到模型回复之后。可以改写回复文本。
pub const HOOK_ON_LLM_RESPONSE: &str = "on_llm_response";

/// 钩子名：一轮对话开始（还没调模型）。
pub const HOOK_ON_TURN_BEGIN: &str = "on_turn_begin";

/// 钩子名：一轮对话结束（回复已定稿，等价于 AstrBot 的 `after_message_sent`）。
pub const HOOK_ON_TURN_END: &str = "on_turn_end";

/// 全部合法钩子名。
///
/// # 为什么要一个数组而不是只写常量
///
/// 决策部要能判断「宿主报了一个我不认识的钩子名」并跳过它 —— 那是
/// 「宿主比决策部新」的正常情况，不该报错。有了这个数组，判断就是一次
/// 线性查找（4 个元素，比建 HashSet 便宜）。
pub const KNOWN_HOOKS: [&str; 4] = [
    HOOK_ON_LLM_REQUEST,
    HOOK_ON_LLM_RESPONSE,
    HOOK_ON_TURN_BEGIN,
    HOOK_ON_TURN_END,
];

/// 一个钩子的声明。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct HookSpec {
    /// 钩子名。见 [`KNOWN_HOOKS`]。
    pub hook: String,
    /// 顺序：**小的先跑**。
    ///
    /// # 为什么用整数而不是「注册顺序」
    ///
    /// 注册顺序取决于宿主的加载顺序，而那取决于文件系统枚举顺序 ——
    /// 不可复现。整数是显式的：想插到最前面就写负数，想垫底就写很大。
    #[serde(default)]
    pub priority: i32,
}

/// 查询钩子清单。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct HookListRequest {
    pub request_id: String,
}

/// 钩子清单应答。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct HookListResponse {
    pub request_id: String,
    /// 宿主挂了哪些钩子。空 = 一个都没挂（合法）。
    #[serde(default)]
    pub hooks: Vec<HookSpec>,
}

/// 调用一个钩子。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct HookCallRequest {
    pub request_id: String,
    /// 钩子名。
    pub hook: String,
    /// 交给钩子的数据。形状**按钩子而定**（见 `docs/PLUGIN-HOOKS.md`）：
    ///
    /// * `on_turn_begin`：`{"user_text": "...", "ident": {...}}`
    /// * `on_llm_request`：`{"messages": [...], "stage": "decide", "ident": {...}}`
    /// * `on_llm_response`：`{"text": "...", "user_text": "...", "ident": {...}}`
    /// * `on_turn_end`：`{"reply": "...", "executed": bool, "task_id": ..., "ident": {...}}`
    ///
    /// # `ident`：这一轮是谁、在哪儿说的
    ///
    /// 三个「判定类」钩子（按群黑白名单 / 按用户屏蔽 / 按群启停）都
    /// 需要身份才能判断。它是一层嵌套对象而不是拍平的四个字段，理由：
    /// 以后加 `message_id` / `thread_id` 时不必再污染每个钩子的顶层命名空间，
    /// 老宿主读 `payload["ident"]["sender_id"]` 也不会因为新增兄弟键而受影响。
    ///
    /// 每个键**只在实际知道时出现**，不知道就整键缺席（不是空串）——
    /// 「不知道是谁」与「sender_id 是空字符串」在判定逻辑里必须能区分。
    ///
    /// # 为什么是 `Value` 而不是为每个钩子定义强类型
    ///
    /// 钩子的 payload 是**宿主与决策部共同演化**的部分：决策部想多给一个
    /// 字段（比如 `stage`），不该逼所有宿主升级。用 `Value` 之后，
    /// 多给的字段老宿主直接忽略，缺的字段新宿主用 `#[serde(default)]` 兜住。
    #[serde(default)]
    pub payload: serde_json::Value,
}

/// 钩子的三种结果。
///
/// # 为什么是三个而不是「放行 / 拦下」两个
///
/// 「改写」是钩子最常用的能力（补一句系统提示、去掉一段敏感词、
/// 把回复翻译成另一种语言）。没有它，钩子只能「原样放行」或「整条拦掉」，
/// 而后者对绝大多数需求都太重。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "decision", rename_all = "snake_case")]
pub enum HookOutcome {
    /// 不改，放行。
    Continue,
    /// 改了内容。`payload` 的形状按钩子而定，与请求 payload 同形。
    Modified {
        #[serde(default)]
        payload: serde_json::Value,
    },
    /// 拦下，并说明原因。
    ///
    /// `reason` 会**直接给到用户**（`on_turn_begin` / `on_llm_request` 拦下时
    /// 就是这一轮的回复）。所以它应当是给人看的话，不是堆栈。
    ///
    /// # `silent`：拦下但一个字都不发
    ///
    /// 缺省 `false`，语义与 v3 的原始行为**逐字一致**（用 `reason` 当回复）。
    ///
    /// `true` 表示「这一轮静默结束」：不调 LLM、不产生任何回复、不往适配器
    /// 发消息。`reason` 此时**只进日志**，不当回复。
    ///
    /// 这个能力位解决的是三类插件的共同需求：
    ///
    /// * `ignore-user`：对某个人完全静默（回一句「已忽略」等于告诉他被拉黑了）；
    /// * `group-llm-guard`：某些群里 AI 根本不该参与（群里已经有别人在聊）；
    /// * `cmd-guard`：命令消息不该插话（人类在执行指令，AI 一嘴就是噪音）。
    ///
    /// 它们要的都不是「拦下并解释」，而是「当我不存在」。
    Blocked {
        #[serde(default)]
        reason: String,
        /// 拦下后是否完全静默。缺省 `false`。
        #[serde(default)]
        silent: bool,
    },
}

impl HookOutcome {
    /// 是不是「放行」。
    pub fn is_continue(&self) -> bool {
        matches!(self, HookOutcome::Continue)
    }

    /// 是不是「拦下」。
    pub fn is_blocked(&self) -> bool {
        matches!(self, HookOutcome::Blocked { .. })
    }

    /// 拦下的原因（不是拦下时为空）。
    pub fn blocked_reason(&self) -> Option<&str> {
        match self {
            HookOutcome::Blocked { reason, .. } => Some(reason.as_str()),
            _ => None,
        }
    }

    /// 是不是「拦下并要求静默」。
    ///
    /// # 为什么要一个独立判据
    ///
    /// 「拦下并回一句原因」与「拦下但什么都不发」在**用户可见层面完全相反**：
    /// 前者是 `（本轮已被拦下）`，后者是什么都没有。把它们压在同一个
    /// `is_blocked()` 里，调用点就必然会漏掉那一半语义。
    pub fn is_silent(&self) -> bool {
        matches!(self, HookOutcome::Blocked { silent: true, .. })
    }

    /// 拦下时的静默标记（不是拦下时 `false`，是「不适用」）。
    pub fn silent_flag(&self) -> Option<bool> {
        match self {
            HookOutcome::Blocked { silent, .. } => Some(*silent),
            _ => None,
        }
    }
}

/// 钩子调用结果。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct HookResultFrame {
    pub request_id: String,
    pub outcome: HookOutcome,
}

// ---------------------------------------------------------------------------
// 工具：让 Python 侧能注册工具
// ---------------------------------------------------------------------------

/// 一个工具的声明。
///
/// # 为什么叫 `WireToolSpec` 而不是 `ToolSpec`
///
/// 决策部内部已经有 `jarvis_brain::tools::ToolSpec`（带 `kind`、`params`）。
/// 那是**进程内**的工具模型，与这里的协议模型不是一回事：内部模型已经
/// 决定了「走执行部还是内部处理」，而宿主注册的工具一律是
/// 「回调宿主进程」——那对决策部来说是一种 `ToolKind::External`。
/// 两个类型分开，转换在决策部里做，协议层不认识 `ToolKind`。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct WireToolSpec {
    /// 工具名。模型会用这个名字调用它，所以要挑得像动词。
    pub name: String,
    /// 一句话说明。**这段文字会进提示词**，写清「什么时候该用它」。
    pub description: String,
    /// 参数 JSON Schema。
    ///
    /// 必须是一个 JSON Schema 对象（`{"type":"object","properties":{...}}`），
    /// 不是自定义格式 —— 宿主侧通常已经有现成的 schema 想直接复用。
    #[serde(default = "empty_schema")]
    pub parameters: serde_json::Value,
}

/// 空参数 schema：`{"type":"object","properties":{}}`。
///
/// 不能用 `Value::Null` 当缺省：模型看到 `parameters: null` 会以为
/// 「这个工具的参数形状未知」，而不是「它不要参数」。
fn empty_schema() -> serde_json::Value {
    serde_json::json!({ "type": "object", "properties": {} })
}

/// 查询工具清单。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ToolListRequest {
    pub request_id: String,
}

/// 工具清单应答。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ToolListResponse {
    pub request_id: String,
    #[serde(default)]
    pub tools: Vec<WireToolSpec>,
}

/// 调用一个工具。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ToolCallRequest {
    pub request_id: String,
    pub tool: String,
    /// 参数。按该工具声明的 JSON Schema 组织。
    #[serde(default)]
    pub arguments: serde_json::Value,
}

/// 工具调用结果。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ToolResultFrame {
    pub request_id: String,
    /// 工具是否成功完成。
    ///
    /// 失败不是协议错误 —— 参数不合法、外部服务查不到、权限不足，
    /// 这些都是**工具的正常回答**，模型应当看到并据此再组织语言。
    pub ok: bool,
    /// 成功时的结果文本（或 JSON 的字符串形式）。
    #[serde(default)]
    pub content: String,
    /// 失败时的原因。
    #[serde(default)]
    pub error: String,
}

/// 协议版本。改动帧结构时递增。
///
/// # 为什么要显式版本
///
/// 决策部与插件宿主是两个**独立部署**的二进制。升级其中一个而另一个没跟上，
/// 是必然会发生的场景。没有版本号的话，症状是「某个字段解析失败」，
/// 排查起来要翻两边的代码。
/// # 版本历史
///
/// | 版本 | 加了什么 | 老宿主不认时的表现 |
/// |---|---|---|
/// | 1 | `Hello` / `Ready` / `Chat` / `ChatOk` / `ChatErr` / `Bye` | — |
/// | 2 | `ChatChunk` / `ChatDone`（流式） | 回 `ChatOk`，失去逐字效果 |
/// | 3 | `HookList*` / `HookCall` / `HookResult` / `ToolList*` / `ToolCall` / `ToolResult` | 钩子表为空，正常跑 |
/// | 4 | `PlatformCall` / `PlatformResult`（平台能力位） | 宿主不认识这两帧 → 平台动作全部失败，对话/钩子/工具不受影响 |
/// | 5 | `HostCall` / `HostResult`（宿主能力位） | 宿主不认识这两帧 → 宿主能力全部失败，对话/钩子/工具/平台动作不受影响 |
///
/// 版本 3 的兼容策略与 2 不同：2 是「老宿主回老帧，新决策部认两种收尾」；
/// 3 是「新决策部**先问**老宿主有哪些钩子，老宿主不认识 `HookList` 就会
/// 忽略它或直接断开 —— 两种都必须收敛成『没有钩子』，而不是整轮报错」。
/// 所以 [`crate::plugin::HookListResponse`] 的空 `hooks` 是一个**显式的
/// 降级信号**，不是错误状态。
///
/// 版本 4 沿用 3 的形状：平台能力是**宿主发起**的，老宿主根本不发
/// `PlatformCall`，于是它对老宿主零影响（一帧都不发）。反过来新宿主 + 老
/// 决策部时，决策部不认识 `PlatformCall` 会忽略它 —— 宿主的等待表里那条
/// 请求最终超时，插件拿到一条明确的「没有响应」错误。**不能**把它降级成
/// 「静默成功」：那会让插件以为消息发出去了。
pub const PROTOCOL_VERSION: u32 = 5;

/// 握手请求。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PluginHello {
    /// 决策部的协议版本。
    pub protocol_version: u32,
    /// 决策部期望这个宿主提供什么能力（`chat` / `tools` / ...）。
    ///
    /// 宿主据此决定加载哪些插件。空表示「你有的全加载」。
    #[serde(default)]
    pub wants: Vec<String>,
}

/// 握手应答。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PluginReady {
    /// 宿主的协议版本。
    pub protocol_version: u32,
    /// 宿主进程的标识（pid / 主机名，便于日志定位）。
    pub host_id: String,
    /// 实际加载成功的插件 id 列表。
    pub loaded: Vec<String>,
    /// 加载失败或降级的说明。空表示全部正常。
    #[serde(default)]
    pub notes: Vec<String>,
}

/// 一次对话请求。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ChatRequest {
    /// 请求 id，用于把响应与请求对上。
    ///
    /// # 为什么需要它
    ///
    /// 一个宿主进程会同时服务多个请求（决策部并发调用）。
    /// 没有 id 的话，响应回来时无法知道它属于哪一次调用。
    pub request_id: String,
    /// 要发给模型的消息。
    pub messages: Vec<ChatMessage>,
    /// 是否要求 JSON 输出。
    #[serde(default)]
    pub json_mode: bool,

    /// 是否要求流式返回。
    ///
    /// # 为什么这个字段要带默认值
    ///
    /// 版本 1 的决策部发 `Chat` 时没有这个字段。`#[serde(default)]` 让
    /// 那种帧仍然能解析成 `stream: false` —— 宿主按非流式处理，回 `ChatOk`。
    ///
    /// 少了这个 default，「决策部老、宿主新」这个组合会在**解析阶段**就炸，
    /// 而它本该只是「没有流式效果」。
    #[serde(default)]
    pub stream: bool,
}

/// 消息的一条。
///
/// # 为什么不直接用 `jarvis_brain::llm::Message`
///
/// 那一层是决策部的内部类型，会随内核演化。协议层需要**稳定**的类型 ——
/// 它的兼容性承诺跨越两个二进制。所以这里单独定义，由 `From` 转换。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ChatMessage {
    pub role: String,
    pub content: String,
}

/// 对话成功的响应。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ChatResponse {
    /// 对应的请求 id。
    pub request_id: String,
    /// 模型输出的文本（`json_mode` 时是 JSON 字符串）。
    pub content: String,
    /// token 用量。宿主不知道时全 0 —— 那表示「没数据」，不是「估算值」。
    #[serde(default)]
    pub usage: WireUsage,
    /// 实际使用的模型名。
    #[serde(default)]
    pub model: String,
}

/// 对话失败的响应。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ChatError {
    pub request_id: String,
    /// 错误分类：`network` / `auth` / `parse` / `panic` / `timeout`。
    ///
    /// # 为什么要分类而不是只给字符串
    ///
    /// 决策部对不同类型的处理不同：`network` 可以重试，`auth` 重试无用，
    /// `panic` 要记进熔断计数。只给一句人话，调用方只能靠字符串匹配。
    pub kind: String,
    /// 人能看懂的错误说明。
    pub message: String,
}

/// 流式增量帧。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ChatChunk {
    /// 对应的请求 id。
    pub request_id: String,
    /// 这一批增量文本。
    ///
    /// # 为什么是「一批」而不是「一个 token」
    ///
    /// 逐 token 一帧时，跨进程的序列化 + 写管道开销能占到 LLM 延迟的
    /// 27%（见 `examples/isolation_cost.rs`）。批量刷出把这个比例压到
    /// 个位数，而人眼分辨不出「每 20 字」和「每 1 字」的差别。
    pub delta: String,
}

/// 流式收尾帧。
///
/// # 为什么收尾要单独一帧，而不是让最后一个 `ChatChunk` 兼任
///
/// 三个理由：
///
/// 1. **用量只在最后知道**。上游把 token 计数放在最后一个 SSE 事件里。
/// 2. **正文可能为空**。模型什么都没说时没有 `ChatChunk`，但收尾必须有 ——
///    否则决策部不知道「这轮结束了」。
/// 3. **`saw_finish` 是成功与否的唯一信号**。流被掐断时没有收尾帧，
///    决策部据此判断「回复可能不完整」。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ChatDone {
    /// 对应的请求 id。
    pub request_id: String,
    /// 所有增量拼起来的完整正文。
    pub content: String,
    /// token 用量。宿主不知道时全 0。
    #[serde(default)]
    pub usage: WireUsage,
    /// 实际使用的模型名。
    #[serde(default)]
    pub model: String,
    /// 是否见到了上游的 `finish_reason`。
    ///
    /// `false` 意味着流被掐断（网络断开、上游超时、进程被杀）——
    /// 正文可能不完整，调用方应当提示用户。
    #[serde(default)]
    pub saw_finish: bool,
    /// 产生了多少个增量帧。0 表示「模型什么都没说」或「宿主做了降级」。
    #[serde(default)]
    pub frames: u32,
}

/// 用量。
///
/// # 为什么不直接用 `kernel::stats::LlmUsage`
///
/// 那个类型没有实现 `Serialize`（它是内部统计类型，不该被序列化契约绑住）。
/// 这里定义一个传输专用的镜像，由 `From` 转换。
#[derive(Debug, Clone, Copy, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct WireUsage {
    #[serde(default)]
    pub prompt_tokens: u64,
    #[serde(default)]
    pub completion_tokens: u64,
    #[serde(default)]
    pub reasoning_tokens: u64,
    #[serde(default)]
    pub cache_hit_tokens: u64,
}

/// 宿主退出通知。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ByeNotice {
    /// 退出原因（`shutdown` / `idle` / `crashed`）。
    pub reason: String,
}

impl PluginFrame {
    /// 这个帧是不是「响应」类（由宿主发出）。
    ///
    /// # 判据是「谁发的」而不是「带不带 request_id」
    ///
    /// 钩子与工具的两组帧**都带** `request_id` —— 请求帧与响应帧的 id 相同
    /// （它们是一对）。所以不能用 `request_id().is_some()` 判方向，
    /// 必须显式列出响应变体。
    pub fn is_response(&self) -> bool {
        matches!(
            self,
            PluginFrame::Ready(_)
                | PluginFrame::ChatOk(_)
                | PluginFrame::ChatErr(_)
                | PluginFrame::ChatChunk(_)
                | PluginFrame::ChatDone(_)
                | PluginFrame::HookListOk(_)
                | PluginFrame::HookResult(_)
                | PluginFrame::ToolListOk(_)
                | PluginFrame::ToolResult(_)
                | PluginFrame::PlatformResult(_)
                | PluginFrame::HostResult(_)
        )
    }

    /// 取出请求 id（如果有）。
    ///
    /// # 覆盖范围
    ///
    /// 所有「成对」的帧：对话（`Chat` / `ChatOk` / `ChatErr` / `ChatChunk` /
    /// `ChatDone`）、钩子（`HookList` / `HookListOk` / `HookCall` / `HookResult`）、
    /// 工具（`ToolList` / `ToolListOk` / `ToolCall` / `ToolResult`）。
    ///
    /// `Hello` / `Bye` 没有 id：它们在协议上只有一个实例，不需要配对。
    /// 漏掉任何一个新变体的后果是**读循环收不到分发** —— 那个请求会一直
    /// 等到超时。`request_id_covers_every_paired_variant` 测试守着这条。
    pub fn request_id(&self) -> Option<&str> {
        match self {
            PluginFrame::Chat(r) => Some(&r.request_id),
            PluginFrame::ChatOk(r) => Some(&r.request_id),
            PluginFrame::ChatErr(e) => Some(&e.request_id),
            PluginFrame::ChatChunk(c) => Some(&c.request_id),
            PluginFrame::ChatDone(d) => Some(&d.request_id),
            PluginFrame::HookList(r) => Some(&r.request_id),
            PluginFrame::HookListOk(r) => Some(&r.request_id),
            PluginFrame::HookCall(r) => Some(&r.request_id),
            PluginFrame::HookResult(r) => Some(&r.request_id),
            PluginFrame::ToolList(r) => Some(&r.request_id),
            PluginFrame::ToolListOk(r) => Some(&r.request_id),
            PluginFrame::ToolCall(r) => Some(&r.request_id),
            PluginFrame::ToolResult(r) => Some(&r.request_id),
            PluginFrame::PlatformCall(r) => Some(&r.request_id),
            PluginFrame::PlatformResult(r) => Some(&r.request_id),
            PluginFrame::HostCall(r) => Some(&r.request_id),
            PluginFrame::HostResult(r) => Some(&r.request_id),
            _ => None,
        }
    }

    /// 这个帧是不是「请求类」（由决策部发出）。
    ///
    /// 与 [`Self::is_response`] 互补。做成一正一反两个方法而不是
    /// `!is_response()` 的原因：`Hello` / `Bye` 两个都不是，
    /// 用否定会把它们误分类。
    ///
    /// # 为什么 `PlatformCall` 在这里
    ///
    /// 它是**宿主发起的请求**，方向与前几版的请求相反，但在
    /// 「谁该处理它、谁来回答」这件事上与 `Chat` 完全同构：
    /// 决策部（经执行部）处理，回一个带同一 `request_id` 的应答。
    /// 读循环按这个判据分发，于是平台动作不需要第二套状态机。
    ///
    /// `HostCall` 同理，只是它的处理者只有决策部自己。
    pub fn is_request(&self) -> bool {
        matches!(
            self,
            PluginFrame::Chat(_)
                | PluginFrame::HookList(_)
                | PluginFrame::HookCall(_)
                | PluginFrame::ToolList(_)
                | PluginFrame::ToolCall(_)
                | PluginFrame::PlatformCall(_)
                | PluginFrame::HostCall(_)
        )
    }

    /// 这个帧是不是「收尾帧」—— 收到它之后，这一个 `request_id` 不该再有后续。
    ///
    /// # 为什么这个判据要和 `is_response` 分开
    ///
    /// `ChatChunk` 是响应但不是收尾：后面还有 `ChatDone`。读循环靠这个
    /// 决定「从 pending 表里移除登记」还是「保留登记继续等下一帧」。
    /// 判错的后果在两种方向上都是 bug：
    ///
    /// * 早移除 → 后面的 chunk 变成「无人认领」，逐字效果断在半路；
    /// * 晚移除 → 登记泄漏，宿主崩溃时那张表里全是死通道。
    pub fn is_final(&self) -> bool {
        matches!(
            self,
            PluginFrame::ChatOk(_)
                | PluginFrame::ChatErr(_)
                | PluginFrame::ChatDone(_)
                | PluginFrame::HookListOk(_)
                | PluginFrame::HookResult(_)
                | PluginFrame::ToolListOk(_)
                | PluginFrame::ToolResult(_)
                | PluginFrame::PlatformResult(_)
                | PluginFrame::HostResult(_)
                | PluginFrame::Bye(_)
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn roundtrip(f: &PluginFrame) -> PluginFrame {
        let s = serde_json::to_string(f).expect("序列化失败");
        serde_json::from_str(&s).expect("反序列化失败")
    }

    #[test]
    fn hello_roundtrips() {
        let f = PluginFrame::Hello(PluginHello {
            protocol_version: PROTOCOL_VERSION,
            wants: vec!["chat".into()],
        });
        assert_eq!(roundtrip(&f), f);
    }

    #[test]
    fn chat_request_roundtrips() {
        let f = PluginFrame::Chat(ChatRequest {
            request_id: "r-1".into(),
            messages: vec![ChatMessage {
                role: "user".into(),
                content: "你好".into(),
            }],
            json_mode: false,
            stream: false,
        });
        assert_eq!(roundtrip(&f), f);
    }

    #[test]
    fn chat_ok_roundtrips_with_usage() {
        let f = PluginFrame::ChatOk(ChatResponse {
            request_id: "r-1".into(),
            content: "收到".into(),
            usage: WireUsage {
                prompt_tokens: 10,
                completion_tokens: 2,
                reasoning_tokens: 0,
                cache_hit_tokens: 5,
            },
            model: "test-model".into(),
        });
        assert_eq!(roundtrip(&f), f);
    }

    /// 帧的 JSON 形态必须稳定 —— 它是跨二进制的契约。
    ///
    /// 这条测试的作用：如果有人改了 `rename_all` 或字段名，
    /// 这里会立刻炸，而不是等到线上两个版本对接时才发现。
    #[test]
    fn wire_format_is_stable() {
        let f = PluginFrame::ChatErr(ChatError {
            request_id: "r-9".into(),
            kind: "network".into(),
            message: "连不上".into(),
        });
        let s = serde_json::to_string(&f).unwrap();
        assert!(s.contains(r#""type":"chat_err""#), "变体名要蛇形: {s}");
        assert!(s.contains(r#""request_id":"r-9""#), "字段名要稳定: {s}");
        assert!(s.contains(r#""kind":"network""#), "{s}");
    }

    #[test]
    fn is_response_classifies_correctly() {
        assert!(PluginFrame::Ready(PluginReady {
            protocol_version: 1,
            host_id: "h".into(),
            loaded: vec![],
            notes: vec![],
        })
        .is_response());
        assert!(!PluginFrame::Hello(PluginHello {
            protocol_version: 1,
            wants: vec![],
        })
        .is_response());
    }

    #[test]
    fn request_id_extraction() {
        let req = PluginFrame::Chat(ChatRequest {
            request_id: "abc".into(),
            messages: vec![],
            json_mode: false,
            stream: false,
        });
        assert_eq!(req.request_id(), Some("abc"));
        assert_eq!(PluginFrame::Bye(ByeNotice { reason: "x".into() }).request_id(), None);
    }

    /// 缺省字段要能反序列化 —— 老版本发的帧没有新字段时不该炸。
    #[test]
    fn missing_optional_fields_tolerated() {
        let json = r#"{"type":"chat_ok","request_id":"r","content":"hi"}"#;
        let f: PluginFrame = serde_json::from_str(json).expect("缺省字段应当可解析");
        match f {
            PluginFrame::ChatOk(r) => {
                assert_eq!(r.usage.prompt_tokens, 0, "缺省用量是 0");
                assert_eq!(r.model, "", "缺省模型名是空");
            }
            other => panic!("类型错了: {other:?}"),
        }
    }

    // ===== 版本 3：钩子帧 =====

    #[test]
    fn protocol_version_is_three() {
        // 版本号本身是一条契约：改了它，所有已部署宿主都会在握手阶段被拒。
        // 这条测试让「不小心改回去」变成一次编译后立刻可见的失败。
        //
        // 名字保留 `is_three` 是历史：它守的是「版本必须显式且被测试盯着」，
        // 而不是某个具体数字。数字随协议前进
        // （4 = 平台能力位，5 = 宿主能力位）。
        assert_eq!(PROTOCOL_VERSION, 5, "版本 5 才带宿主能力帧");
    }

    #[test]
    fn hook_list_roundtrips() {
        let f = PluginFrame::HookList(HookListRequest {
            request_id: "h-1".into(),
        });
        assert_eq!(roundtrip(&f), f);
    }

    #[test]
    fn hook_list_ok_roundtrips_with_priorities() {
        let f = PluginFrame::HookListOk(HookListResponse {
            request_id: "h-1".into(),
            hooks: vec![
                HookSpec {
                    hook: HOOK_ON_TURN_BEGIN.into(),
                    priority: -10,
                },
                HookSpec {
                    hook: HOOK_ON_LLM_REQUEST.into(),
                    priority: 0,
                },
                HookSpec {
                    hook: HOOK_ON_TURN_END.into(),
                    priority: 100,
                },
            ],
        });
        assert_eq!(roundtrip(&f), f);
    }

    #[test]
    fn hook_call_roundtrips_with_payload() {
        let f = PluginFrame::HookCall(HookCallRequest {
            request_id: "h-2".into(),
            hook: HOOK_ON_LLM_REQUEST.into(),
            payload: serde_json::json!({
                "stage": "decide",
                "messages": [{"role": "system", "content": "你是助手"}],
            }),
        });
        assert_eq!(roundtrip(&f), f);
    }

    #[test]
    fn hook_result_continue_roundtrips() {
        let f = PluginFrame::HookResult(HookResultFrame {
            request_id: "h-2".into(),
            outcome: HookOutcome::Continue,
        });
        assert_eq!(roundtrip(&f), f);
    }

    #[test]
    fn hook_result_modified_roundtrips() {
        let f = PluginFrame::HookResult(HookResultFrame {
            request_id: "h-2".into(),
            outcome: HookOutcome::Modified {
                payload: serde_json::json!({"messages": [{"role": "system", "content": "改过"}]}),
            },
        });
        assert_eq!(roundtrip(&f), f);
    }

    #[test]
    fn hook_result_blocked_roundtrips() {
        let f = PluginFrame::HookResult(HookResultFrame {
            request_id: "h-3".into(),
            outcome: HookOutcome::Blocked {
                reason: "命中了敏感词".into(),
                silent: false,
            },
        });
        assert_eq!(roundtrip(&f), f);
    }

    /// `silent: true` 要能过线 —— 它是「静默拦截」的唯一载荷。
    #[test]
    fn hook_result_blocked_silent_roundtrips() {
        let f = PluginFrame::HookResult(HookResultFrame {
            request_id: "h-4".into(),
            outcome: HookOutcome::Blocked {
                reason: String::new(),
                silent: true,
            },
        });
        assert_eq!(roundtrip(&f), f);
        match &f {
            PluginFrame::HookResult(r) => assert!(r.outcome.is_silent()),
            other => panic!("类型错了: {other:?}"),
        }
    }

    /// **老宿主不发 `silent` 字段时必须解析成 `false`。**
    ///
    /// 这是 v3 的向后兼容落点：v3 时代发出的 `{"decision":"blocked","reason":"x"}`
    /// 在新决策部眼里必须是「照旧回原因」，不能变成静默。
    #[test]
    fn blocked_without_silent_field_defaults_to_false() {
        let json = r#"{"decision":"blocked","reason":"限流了"}"#;
        let o: HookOutcome = serde_json::from_str(json).expect("缺 silent 字段应当可解析");
        assert_eq!(o.blocked_reason(), Some("限流了"));
        assert!(!o.is_silent(), "缺省必须是「不静默」");
        assert_eq!(o.silent_flag(), Some(false));
    }

    /// 空原因 + 不静默：仍然是「回中性文案」，不是静默。
    #[test]
    fn blocked_empty_reason_is_not_silent() {
        let json = r#"{"decision":"blocked","reason":""}"#;
        let o: HookOutcome = serde_json::from_str(json).unwrap();
        assert!(!o.is_silent());
    }

    /// `Continue` / `Modified` 的 `silent_flag()` 是 `None`（不适用），
    /// 不是 `Some(false)` —— 「没有这个概念」与「这个概念的取值是假」不同。
    #[test]
    fn silent_flag_is_none_for_non_blocked() {
        assert_eq!(HookOutcome::Continue.silent_flag(), None);
        assert_eq!(
            HookOutcome::Modified {
                payload: serde_json::json!({})
            }
            .silent_flag(),
            None
        );
        assert!(!HookOutcome::Continue.is_silent());
    }

    /// 三种结果在线上必须能被人肉读出来 —— `decision` 是判别式，
    /// 靠它 match，不靠「有没有 payload 字段」猜。
    #[test]
    fn hook_outcome_wire_shape_is_stable() {
        let cont = serde_json::to_string(&HookOutcome::Continue).unwrap();
        assert!(cont.contains(r#""decision":"continue""#), "{cont}");

        let modified = serde_json::to_string(&HookOutcome::Modified {
            payload: serde_json::json!({"text": "x"}),
        })
        .unwrap();
        assert!(modified.contains(r#""decision":"modified""#), "{modified}");
        assert!(modified.contains(r#""payload""#), "{modified}");

        let blocked = serde_json::to_string(&HookOutcome::Blocked {
            reason: "no".into(),
            silent: false,
        })
        .unwrap();
        assert!(blocked.contains(r#""decision":"blocked""#), "{blocked}");
        assert!(blocked.contains(r#""reason":"no""#), "{blocked}");
    }

    /// `silent` 在线上必须是一个**显式布尔**，不能靠「reason 为空」暗示。
    ///
    /// # 为什么不能靠空 reason 推
    ///
    /// 「空 reason」在 v3 里的既定语义是「我没想好说什么，你帮我回句中性话」。
    /// 若把它重新解释成「静默」，所有现存宿主里那些 `reason: ""` 的拦截
    /// 都会突然变成用户什么都收不到 —— 那是一次静默的破坏性行为变更。
    #[test]
    fn silent_is_an_explicit_wire_flag() {
        let s = serde_json::to_string(&HookOutcome::Blocked {
            reason: String::new(),
            silent: true,
        })
        .unwrap();
        assert!(s.contains(r#""silent":true"#), "{s}");

        let s = serde_json::to_string(&HookOutcome::Blocked {
            reason: String::new(),
            silent: false,
        })
        .unwrap();
        assert!(s.contains(r#""silent":false"#), "{s}");
    }

    /// 空钩子清单是**合法的降级信号**，必须能正常反序列化。
    ///
    /// 这条测试守的是 v3 兼容策略的落点：老宿主不认识 `HookList` 时，
    /// 决策部最终看到的就是这个形状。如果它解析失败，降级路径就没了。
    #[test]
    fn empty_hook_list_is_valid() {
        let json = r#"{"type":"hook_list_ok","request_id":"h-1","hooks":[]}"#;
        let f: PluginFrame = serde_json::from_str(json).expect("空清单必须可解析");
        match f {
            PluginFrame::HookListOk(r) => assert!(r.hooks.is_empty()),
            other => panic!("类型错了: {other:?}"),
        }
    }

    /// `hooks` 字段整体缺席也要能解析 —— 那是最省的「我没有钩子」写法。
    #[test]
    fn hook_list_ok_without_hooks_field_tolerated() {
        let json = r#"{"type":"hook_list_ok","request_id":"h-1"}"#;
        let f: PluginFrame = serde_json::from_str(json).expect("缺 hooks 字段应当可解析");
        match f {
            PluginFrame::HookListOk(r) => assert!(r.hooks.is_empty(), "缺省是空表"),
            other => panic!("类型错了: {other:?}"),
        }
    }

    /// `HookSpec.priority` 缺省为 0 —— 宿主可以只写钩子名。
    #[test]
    fn hook_spec_priority_defaults_to_zero() {
        let json = r#"{"hook":"on_turn_begin"}"#;
        let spec: HookSpec = serde_json::from_str(json).unwrap();
        assert_eq!(spec.priority, 0);
    }

    // ===== 版本 3：工具帧 =====

    #[test]
    fn tool_list_roundtrips() {
        let f = PluginFrame::ToolList(ToolListRequest {
            request_id: "t-1".into(),
        });
        assert_eq!(roundtrip(&f), f);
    }

    #[test]
    fn tool_list_ok_roundtrips_with_schema() {
        let f = PluginFrame::ToolListOk(ToolListResponse {
            request_id: "t-1".into(),
            tools: vec![WireToolSpec {
                name: "search_notes".into(),
                description: "在笔记库里搜索".into(),
                parameters: serde_json::json!({
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "关键词"},
                        "limit": {"type": "integer", "default": 10},
                    },
                    "required": ["query"],
                }),
            }],
        });
        assert_eq!(roundtrip(&f), f);
    }

    /// 工具不声明参数时要补一个空 object schema，而不是 `null`。
    ///
    /// # 为什么这条重要
    ///
    /// 模型看到 `parameters: null` 会理解成「参数形状未知」，于是乱猜。
    /// `{"type":"object","properties":{}}` 才明确表达「这个工具不要参数」。
    #[test]
    fn tool_spec_defaults_to_empty_object_schema() {
        let json = r#"{"name":"ping","description":"拍一下"}"#;
        let spec: WireToolSpec = serde_json::from_str(json).unwrap();
        assert_eq!(spec.parameters["type"], "object");
        assert!(
            spec.parameters["properties"].as_object().unwrap().is_empty(),
            "缺省 properties 要是空对象: {}",
            spec.parameters
        );
    }

    #[test]
    fn tool_call_roundtrips_with_arguments() {
        let f = PluginFrame::ToolCall(ToolCallRequest {
            request_id: "t-2".into(),
            tool: "search_notes".into(),
            arguments: serde_json::json!({"query": "会议", "limit": 3}),
        });
        assert_eq!(roundtrip(&f), f);
    }

    #[test]
    fn tool_result_ok_roundtrips() {
        let f = PluginFrame::ToolResult(ToolResultFrame {
            request_id: "t-2".into(),
            ok: true,
            content: "找到 3 条".into(),
            error: String::new(),
        });
        assert_eq!(roundtrip(&f), f);
    }

    /// 失败也是**业务结果**，不是协议错误 —— 同一个帧带 `ok: false`。
    #[test]
    fn tool_result_failure_roundtrips() {
        let f = PluginFrame::ToolResult(ToolResultFrame {
            request_id: "t-3".into(),
            ok: false,
            content: String::new(),
            error: "缺少参数 query".into(),
        });
        assert_eq!(roundtrip(&f), f);
    }

    #[test]
    fn empty_tool_list_is_valid() {
        let json = r#"{"type":"tool_list_ok","request_id":"t-1","tools":[]}"#;
        let f: PluginFrame = serde_json::from_str(json).expect("空工具表必须可解析");
        match f {
            PluginFrame::ToolListOk(r) => assert!(r.tools.is_empty()),
            other => panic!("类型错了: {other:?}"),
        }
    }

    // ===== 分类方法的覆盖性 =====

    /// **每一个成对帧都必须能被 `request_id()` 取到 id。**
    ///
    /// # 这条测试守的是什么
    ///
    /// 漏掉一个变体的后果不是编译错误 —— `_ => None` 会兜住它。
    /// 后果是读循环拿到 `None` 就直接丢弃那个帧，于是对应的请求
    /// **一直等到超时**才失败。那种 bug 在线上表现为「偶尔卡两分钟」，
    /// 极难定位。所以用一条测试把所有变体列出来逐个断言。
    #[test]
    fn request_id_covers_every_paired_variant() {
        let cases: Vec<PluginFrame> = vec![
            PluginFrame::Chat(ChatRequest {
                request_id: "id-chat".into(),
                messages: vec![],
                json_mode: false,
                stream: false,
            }),
            PluginFrame::ChatOk(ChatResponse {
                request_id: "id-ok".into(),
                content: String::new(),
                usage: WireUsage::default(),
                model: String::new(),
            }),
            PluginFrame::ChatErr(ChatError {
                request_id: "id-err".into(),
                kind: "x".into(),
                message: "y".into(),
            }),
            PluginFrame::ChatChunk(ChatChunk {
                request_id: "id-chunk".into(),
                delta: "d".into(),
            }),
            PluginFrame::ChatDone(ChatDone {
                request_id: "id-done".into(),
                content: String::new(),
                usage: WireUsage::default(),
                model: String::new(),
                saw_finish: true,
                frames: 0,
            }),
            PluginFrame::HookList(HookListRequest {
                request_id: "id-hooklist".into(),
            }),
            PluginFrame::HookListOk(HookListResponse {
                request_id: "id-hooklistok".into(),
                hooks: vec![],
            }),
            PluginFrame::HookCall(HookCallRequest {
                request_id: "id-hookcall".into(),
                hook: HOOK_ON_TURN_BEGIN.into(),
                payload: serde_json::Value::Null,
            }),
            PluginFrame::HookResult(HookResultFrame {
                request_id: "id-hookresult".into(),
                outcome: HookOutcome::Continue,
            }),
            PluginFrame::ToolList(ToolListRequest {
                request_id: "id-toollist".into(),
            }),
            PluginFrame::ToolListOk(ToolListResponse {
                request_id: "id-toollistok".into(),
                tools: vec![],
            }),
            PluginFrame::ToolCall(ToolCallRequest {
                request_id: "id-toolcall".into(),
                tool: "t".into(),
                arguments: serde_json::Value::Null,
            }),
            PluginFrame::ToolResult(ToolResultFrame {
                request_id: "id-toolresult".into(),
                ok: true,
                content: String::new(),
                error: String::new(),
            }),
            PluginFrame::PlatformCall(PlatformCallRequest {
                request_id: "id-platformcall".into(),
                action: "message.send_text".into(),
                session_id: "qq:group:1".into(),
                params: serde_json::Value::Null,
            }),
            PluginFrame::PlatformResult(PlatformResultFrame {
                request_id: "id-platformresult".into(),
                ok: true,
                result: serde_json::Value::Null,
                error: String::new(),
            }),
            PluginFrame::HostCall(HostCallRequest {
                request_id: "id-hostcall".into(),
                action: "host.list_commands".into(),
                params: serde_json::Value::Null,
            }),
            PluginFrame::HostResult(HostResultFrame {
                request_id: "id-hostresult".into(),
                ok: true,
                result: serde_json::Value::Null,
                error: String::new(),
            }),
        ];

        for f in cases {
            assert!(
                f.request_id().is_some(),
                "帧 {f:?} 取不到 request_id —— 读循环会丢弃它，对应请求会等到超时"
            );
        }

        // 两帧不该有 id：它们在协议上只有一个实例。
        assert_eq!(
            PluginFrame::Bye(ByeNotice { reason: "x".into() }).request_id(),
            None
        );
        assert_eq!(
            PluginFrame::Hello(PluginHello {
                protocol_version: 3,
                wants: vec![],
            })
            .request_id(),
            None
        );
    }

    /// 每个帧要么是请求、要么是响应，不能两个都不是（`Hello`/`Bye` 除外）。
    #[test]
    fn request_and_response_are_complementary() {
        let paired: Vec<PluginFrame> = vec![
            PluginFrame::Chat(ChatRequest {
                request_id: "a".into(),
                messages: vec![],
                json_mode: false,
                stream: false,
            }),
            PluginFrame::HookList(HookListRequest {
                request_id: "b".into(),
            }),
            PluginFrame::HookCall(HookCallRequest {
                request_id: "c".into(),
                hook: HOOK_ON_TURN_BEGIN.into(),
                payload: serde_json::Value::Null,
            }),
            PluginFrame::ToolCall(ToolCallRequest {
                request_id: "d".into(),
                tool: "t".into(),
                arguments: serde_json::Value::Null,
            }),
            PluginFrame::PlatformCall(PlatformCallRequest {
                request_id: "e".into(),
                action: "message.send_text".into(),
                session_id: "qq:group:1".into(),
                params: serde_json::Value::Null,
            }),
            PluginFrame::HostCall(HostCallRequest {
                request_id: "f".into(),
                action: "host.list_commands".into(),
                params: serde_json::Value::Null,
            }),
        ];
        for f in paired {
            assert!(f.is_request(), "{f:?} 应当是请求帧");
            assert!(!f.is_response(), "{f:?} 不该同时是响应帧");
        }

        let responses: Vec<PluginFrame> = vec![
            PluginFrame::HookListOk(HookListResponse {
                request_id: "b".into(),
                hooks: vec![],
            }),
            PluginFrame::HookResult(HookResultFrame {
                request_id: "c".into(),
                outcome: HookOutcome::Continue,
            }),
            PluginFrame::ToolResult(ToolResultFrame {
                request_id: "d".into(),
                ok: true,
                content: String::new(),
                error: String::new(),
            }),
            PluginFrame::PlatformResult(PlatformResultFrame {
                request_id: "e".into(),
                ok: true,
                result: serde_json::Value::Null,
                error: String::new(),
            }),
            PluginFrame::PlatformResult(PlatformResultFrame {
                request_id: "e".into(),
                ok: true,
                result: serde_json::Value::Null,
                error: String::new(),
            }),
            PluginFrame::HostResult(HostResultFrame {
                request_id: "f".into(),
                ok: true,
                result: serde_json::Value::Null,
                error: String::new(),
            }),
        ];
        for f in responses {
            assert!(f.is_response(), "{f:?} 应当是响应帧");
            assert!(!f.is_request(), "{f:?} 不该同时是请求帧");
        }
    }

    /// `is_final` 必须把 `ChatChunk` 排除在外 —— 它是响应但没结束。
    ///
    /// 判错的后果：逐字效果断在半路（早移除），或登记泄漏（晚移除）。
    #[test]
    fn chat_chunk_is_response_but_not_final() {
        let chunk = PluginFrame::ChatChunk(ChatChunk {
            request_id: "a".into(),
            delta: "d".into(),
        });
        assert!(chunk.is_response(), "chunk 是宿主发的");
        assert!(!chunk.is_final(), "但后面还有 ChatDone");
    }

    /// 所有 v3 的响应帧都是收尾帧（它们都没有「后续增量」的概念）。
    #[test]
    fn v3_responses_are_all_final() {
        let frames = vec![
            PluginFrame::HookListOk(HookListResponse {
                request_id: "a".into(),
                hooks: vec![],
            }),
            PluginFrame::HookResult(HookResultFrame {
                request_id: "b".into(),
                outcome: HookOutcome::Continue,
            }),
            PluginFrame::ToolListOk(ToolListResponse {
                request_id: "c".into(),
                tools: vec![],
            }),
            PluginFrame::ToolResult(ToolResultFrame {
                request_id: "d".into(),
                ok: true,
                content: String::new(),
                error: String::new(),
            }),
        ];
        for f in frames {
            assert!(f.is_final(), "{f:?} 应当是收尾帧");
        }
    }

    /// 四个钩子名互不相同，且都在 `KNOWN_HOOKS` 里。
    #[test]
    fn known_hooks_are_distinct_and_complete() {
        let mut seen = std::collections::HashSet::new();
        for h in KNOWN_HOOKS {
            assert!(seen.insert(h), "钩子名重复：{h}");
        }
        assert_eq!(seen.len(), 4, "归并后应当正好 4 个钩子");
        for h in [
            HOOK_ON_LLM_REQUEST,
            HOOK_ON_LLM_RESPONSE,
            HOOK_ON_TURN_BEGIN,
            HOOK_ON_TURN_END,
        ] {
            assert!(KNOWN_HOOKS.contains(&h), "常量 {h} 不在 KNOWN_HOOKS 里");
        }
    }

    // ===== 版本 4：平台能力帧 =====

    /// 平台调用帧的往返。
    #[test]
    fn platform_call_roundtrips() {
        let f = PluginFrame::PlatformCall(PlatformCallRequest {
            request_id: "p-1".into(),
            action: "message.send_text".into(),
            session_id: "qq:group:123".into(),
            params: serde_json::json!({"chat_id": "123", "text": "你好"}),
        });
        assert_eq!(roundtrip(&f), f);
    }

    /// 平台结果帧的两种形态都要往返：成功带 `result`，失败带 `error`。
    #[test]
    fn platform_result_roundtrips_both_shapes() {
        let ok = PluginFrame::PlatformResult(PlatformResultFrame {
            request_id: "p-1".into(),
            ok: true,
            result: serde_json::json!({"message_id": 42}),
            error: String::new(),
        });
        assert_eq!(roundtrip(&ok), ok);

        let bad = PluginFrame::PlatformResult(PlatformResultFrame {
            request_id: "p-2".into(),
            ok: false,
            result: serde_json::Value::Null,
            error: "没有支持 message.send_text 的在线适配器".into(),
        });
        assert_eq!(roundtrip(&bad), bad);
    }

    /// 线上形状必须稳定：`PlatformCall` 的变体名与字段名是跨二进制契约。
    #[test]
    fn platform_wire_shape_is_stable() {
        let f = PluginFrame::PlatformCall(PlatformCallRequest {
            request_id: "p-3".into(),
            action: "session.context".into(),
            session_id: "qq:private:7".into(),
            params: serde_json::json!({}),
        });
        let s = serde_json::to_string(&f).expect("应当可序列化");
        assert!(s.contains(r#""type":"platform_call""#), "变体名要蛇形: {s}");
        assert!(s.contains(r#""action":"session.context""#), "{s}");
        assert!(s.contains(r#""session_id":"qq:private:7""#), "{s}");
    }

    /// **缺字段容忍**：`session_id` / `params` 都有 `#[serde(default)]`。
    ///
    /// 为什么要这条：`action` 之外的两个字段是「调用者可能不关心」的
    /// （比如 `host.list_commands` 既不需要会话也不需要参数）。若它们
    /// 是必填，宿主就得为这种动作编一个假 session_id —— 那正是
    /// 「用假数据填字段」这类最讨厌的代码。
    #[test]
    fn platform_call_tolerates_missing_optional_fields() {
        let json = r#"{"type":"platform_call","request_id":"p","action":"host.list_commands"}"#;
        let f: PluginFrame = serde_json::from_str(json).expect("缺省字段应当可解析");
        match f {
            PluginFrame::PlatformCall(c) => {
                assert_eq!(c.session_id, "", "缺省会话为空");
                assert_eq!(c.params, serde_json::Value::Null, "缺省参数是 null");
            }
            other => panic!("类型错了: {other:?}"),
        }
    }

    /// `PlatformCall` 是请求、`PlatformResult` 是应答，且都是收尾帧。
    #[test]
    fn platform_frames_classify_by_direction() {
        let call = PluginFrame::PlatformCall(PlatformCallRequest {
            request_id: "p".into(),
            action: "message.send_text".into(),
            session_id: "qq:group:1".into(),
            params: serde_json::json!({}),
        });
        assert!(call.is_request(), "宿主发起 → 是请求");
        assert!(!call.is_response(), "请求不是响应");
        assert!(!call.is_final(), "请求还没结束，等应答");

        let result = PluginFrame::PlatformResult(PlatformResultFrame {
            request_id: "p".into(),
            ok: true,
            result: serde_json::Value::Null,
            error: String::new(),
        });
        assert!(result.is_response(), "应答");
        assert!(result.is_final(), "平台结果没有后续增量");
        assert!(!result.is_request());
    }

    // ===== 版本 5：宿主能力帧 =====

    /// `HostCall` 的往返与线上形状。
    #[test]
    fn host_call_roundtrips() {
        let f = PluginFrame::HostCall(HostCallRequest {
            request_id: "hc-1".into(),
            action: "host.list_commands".into(),
            params: serde_json::json!({}),
        });
        assert_eq!(roundtrip(&f), f);

        let s = serde_json::to_string(&f).expect("应当可序列化");
        assert!(s.contains(r#""type":"host_call""#), "变体名要蛇形: {s}");
        assert!(
            s.contains(r#""action":"host.list_commands""#),
            "动作名是跨语言契约: {s}"
        );
    }

    /// `HostResult` 两种形态都要往返：成功带 `result`，失败带 `error`。
    #[test]
    fn host_result_roundtrips_both_shapes() {
        let ok = PluginFrame::HostResult(HostResultFrame::ok(
            "hc-1",
            serde_json::json!({"commands": [{"name": "抽卡"}]}),
        ));
        assert_eq!(roundtrip(&ok), ok);
        match &ok {
            PluginFrame::HostResult(r) => {
                assert!(r.ok);
                assert_eq!(r.result["commands"][0]["name"], "抽卡");
                assert_eq!(r.error, "");
            }
            other => panic!("类型错了: {other:?}"),
        }

        let bad = PluginFrame::HostResult(HostResultFrame::failed(
            "hc-2",
            "Jarvis 没有权限分级系统，需要先在配置里定义管理员",
        ));
        assert_eq!(roundtrip(&bad), bad);
        match &bad {
            PluginFrame::HostResult(r) => {
                assert!(!r.ok);
                assert!(r.result.is_null(), "失败时不该伪造结果");
                assert!(r.error.contains("权限分级"), "原因要原样过去: {}", r.error);
            }
            other => panic!("类型错了: {other:?}"),
        }
    }

    /// **缺字段容忍**：`params` 有 `#[serde(default)]`。
    ///
    /// `host.list_commands` / `host.list_personas` 两个动作一个参数都不要。
    /// 若 `params` 必填，宿主就得为它们编一个 `{}` —— 那是「用假数据填字段」。
    #[test]
    fn host_call_tolerates_missing_params() {
        let json = r#"{"type":"host_call","request_id":"hc","action":"host.list_personas"}"#;
        let f: PluginFrame = serde_json::from_str(json).expect("缺 params 应当可解析");
        match f {
            PluginFrame::HostCall(c) => {
                assert_eq!(c.action, "host.list_personas");
                assert_eq!(
                    c.params,
                    serde_json::Value::Null,
                    "缺省是 null，不是空对象"
                );
            }
            other => panic!("类型错了: {other:?}"),
        }
    }

    /// `HostCall` 是请求、`HostResult` 是收尾应答。
    #[test]
    fn host_frames_classify_by_direction() {
        let call = PluginFrame::HostCall(HostCallRequest {
            request_id: "hc".into(),
            action: "host.list_commands".into(),
            params: serde_json::Value::Null,
        });
        assert!(call.is_request(), "宿主发起 → 是请求");
        assert!(!call.is_response());
        assert!(!call.is_final(), "请求还没结束，等应答");

        let result = PluginFrame::HostResult(HostResultFrame::ok(
            "hc",
            serde_json::Value::Null,
        ));
        assert!(result.is_response(), "应答");
        assert!(result.is_final(), "宿主能力结果没有后续增量");
        assert!(!result.is_request());
    }

    /// **宿主能力帧与平台动作帧是两对不同的帧。**
    ///
    /// 这条守的是「不要在 `PlatformCall` 那条链上加分支」这条设计约束：
    /// 两种语义各有自己的帧类型，所以读循环不需要按 action 名判断该往哪走。
    #[test]
    fn host_call_is_not_platform_call() {
        let host = PluginFrame::HostCall(HostCallRequest {
            request_id: "x".into(),
            action: "host.list_commands".into(),
            params: serde_json::Value::Null,
        });
        let platform = PluginFrame::PlatformCall(PlatformCallRequest {
            request_id: "x".into(),
            action: "message.send_text".into(),
            session_id: "qq:group:1".into(),
            params: serde_json::Value::Null,
        });
        let host_line = serde_json::to_string(&host).unwrap();
        let platform_line = serde_json::to_string(&platform).unwrap();
        assert!(!host_line.contains("platform_call"), "{host_line}");
        assert!(!platform_line.contains("host_call"), "{platform_line}");
        // 两者的应答也不是同一个类型（失败原因的集合不重叠）。
        let host_result = PluginFrame::HostResult(HostResultFrame::failed("x", "内核没有这个概念"));
        let platform_result =
            PluginFrame::PlatformResult(PlatformResultFrame {
                request_id: "x".into(),
                ok: false,
                result: serde_json::Value::Null,
                error: "没有在线适配器".into(),
            });
        assert!(host_result.is_response() && platform_result.is_response());
        assert_ne!(host_result, platform_result, "两种应答必须是不同类型");
    }
}

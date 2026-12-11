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

use serde::{Deserialize, Serialize};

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
}

/// 协议版本。改动帧结构时递增。
///
/// # 为什么要显式版本
///
/// 决策部与插件宿主是两个**独立部署**的二进制。升级其中一个而另一个没跟上，
/// 是必然会发生的场景。没有版本号的话，症状是「某个字段解析失败」，
/// 排查起来要翻两边的代码。
pub const PROTOCOL_VERSION: u32 = 2;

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
    pub fn is_response(&self) -> bool {
        matches!(
            self,
            PluginFrame::Ready(_) | PluginFrame::ChatOk(_) | PluginFrame::ChatErr(_)
        )
    }

    /// 取出请求 id（如果有）。
    pub fn request_id(&self) -> Option<&str> {
        match self {
            PluginFrame::Chat(r) => Some(&r.request_id),
            PluginFrame::ChatOk(r) => Some(&r.request_id),
            PluginFrame::ChatErr(e) => Some(&e.request_id),
            PluginFrame::ChatChunk(c) => Some(&c.request_id),
            PluginFrame::ChatDone(d) => Some(&d.request_id),
            _ => None,
        }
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
}

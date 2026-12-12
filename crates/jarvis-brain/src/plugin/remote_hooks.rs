//! 把「钩子」与「工具」搬到独立进程。
//!
//! # 与 [`super::remote`] 的关系
//!
//! [`super::remote`] 把 `ChatProvider` 搬出去 —— 那是「替我做一次对话」。
//! 这个模块把**钩子与工具**搬出去 —— 那是「挂在别人的流程上」。
//!
//! 两者共用同一套传输层（`FrameTransport` + JSON Lines）与同一套
//! 请求-响应配对逻辑，但**生命周期不同**，所以是两个类型而不是一个：
//!
//! | 类型 | 调谁 | 失败意味着什么 |
//! |---|---|---|
//! | `RemoteChatProvider` | 模型 | 这一轮答不出来 |
//! | `RemoteHookHost` | 插件 | 这一轮少了一条润色 / 少了一个工具 |
//!
//! 第二条是关键：**钩子失败不该拖垮一轮对话**。模型好好说出了话，
//! 只是有个插件想在句子后面加个句号而它崩了 —— 那不该让用户收不到回复。
//! 所以本模块的所有失败都在 [`HookDispatcher`] 那一层收敛成 `Continue`。
//!
//! # 为什么读循环是共享的
//!
//! 一个宿主进程只有一条输出流。对话响应、钩子结果、工具结果都从这条流
//! 出来，所以**只能有一个读者**。这个读者按 `request_id` 把帧分发给
//! 各自的等待者 —— 与 [`super::remote`] 完全同一个模式。
//!
//! # 宿主死了怎么办
//!
//! 与 `RemoteChatProvider` 一致：EOF 时标记 `dead`，所有在途请求立刻
//! 收到合成错误，后续调用**快速失败**而不是每次等超时。
//!
//! 差别在**谁看这个标记**：`RemoteChatProvider` 的调用方是编排主流程
//! （必须失败）；`RemoteHookHost` 的调用方是 `HookDispatcher`（失败即降级）。
//! 所以同一个 `is_dead()` 在两边导致不同的用户可见结果，这是刻意的。

use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;

// `HookResultFrame` / `ToolListResponse` 只在 `cfg(test)` 的假宿主里构造。
// 它们留在顶层 import 是为了让 `mod tests` 的 `use super::*` 直接可见 ——
// 测试模块里再 separate import 一遍会让「哪些是生产依赖」更难看清。
#[allow(unused_imports)]
use jarvis_proto::plugin::{
    HookCallRequest, HookListRequest, HookListResponse, HookOutcome, HookResultFrame, HookSpec,
    PluginFrame, PluginHello, PluginReady, ToolCallRequest, ToolListRequest, ToolListResponse,
    ToolResultFrame, WireToolSpec, PROTOCOL_VERSION,
};
use jarvis_proto::transport::stdio_generic::StdioFrameTransport;
use jarvis_proto::transport::FrameTransport;
use tokio::sync::{mpsc, Mutex};

use crate::error::{BrainError, Result};

/// 等钩子/工具响应的超时。
///
/// # 为什么比 `remote::RESPONSE_TIMEOUT`（120 秒）短得多
///
/// 对话要等模型生成，几十秒是常态。钩子是**本地代码的回调**：改一段
/// 提示词、查一个本地索引，正常都在毫秒级。给它 120 秒意味着一个
/// 死锁的钩子能把整轮对话挂两分钟 —— 而钩子挂掉本来只是「少一条润色」。
///
/// 5 秒的取舍：够慢机器跑一次磁盘 IO，又不至于让用户觉得「发送没反应」。
const HOOK_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(5);

/// 等工具响应的超时。
///
/// 比钩子长：工具会真的去干活（查数据库、发 HTTP）。但也不能无限 ——
/// 走这条路的是模型主动选择的调用，卡住时整轮都在等它。
const TOOL_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(30);

/// 等一个平台动作的超时。
///
/// 比工具短：一次「发条消息」不该超过 15 秒。超时后宿主会拿到
/// `ok=false` 的明确回答（而不是继续挂着），插件的等待上限也是 30 秒 ——
/// 留出 15 秒是给「执行部再回一层」的余量。
const PLATFORM_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(15);

/// 等一次媒体下载的超时。
///
/// 比平台动作长：下载是**真的搬字节**（头像可能几百 KB，冷缓存的首字节
/// 也可能慢）。执行部那一侧还有自己的上限（`media::DEFAULT_TIMEOUT` 30 秒
/// 与 `MAX_MEDIA_BYTES`），这里的 20 秒是**内核愿意等多久** —— 两者分开是
/// 有意的：执行部可能正在重试，而内核不该陪着无限等。
const MEDIA_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(20);

/// 宿主能力里唯一需要执行部的那个动作名。
///
/// 写成常量而不是在 `handle_host_call` 里写字面量：它同时出现在
/// 分流判断与文档里，两处漂移会让「下载静默地走去问实现方」变成
/// 一个只在运行期可见的问题。
const MEDIA_DOWNLOAD: &str = "media.download";

/// 一个远程钩子 / 工具宿主。
pub struct RemoteHookHost {
    /// 传输层。`Arc` 是因为读循环也要用。
    transport: Arc<dyn FrameTransport<PluginFrame>>,
    /// 在途请求：`request_id` → 帧发送端。
    ///
    /// 用 `mpsc` 而不是 `oneshot`，与 [`super::remote`] 同因：钩子与工具
    /// 现在都是单帧响应，但共享同一套分发逻辑能让读循环只写一份。
    pending: Arc<Mutex<HashMap<String, mpsc::UnboundedSender<PluginFrame>>>>,
    /// 宿主进程是否已死。
    dead: Arc<AtomicBool>,
    /// 死亡原因。
    death_reason: Arc<Mutex<Option<String>>>,
    /// 请求 id 计数器。
    seq: AtomicU64,
    /// 宿主声明的钩子（已按 priority 排序，小的在前）。
    hooks: Vec<HookSpec>,
    /// 宿主声明的工具。
    tools: Vec<WireToolSpec>,
    /// 宿主标识。
    host_id: String,
    /// 平台动作的执行部（可选）。
    ///
    /// # 为什么是 `Option`
    ///
    /// 这些测试与部署里绝大多数宿主不接执行部（只挂钩子/工具）。
    /// 强制要求一个执行部会逼它们造一个假的 —— 而一个假的执行部在
    /// 「平台动作」这条路径上必然行为不对。`None` 时宿主发来的
    /// `PlatformCall` 会拿到一条明确的 `ok=false`，而不是静默。
    ///
    /// 用 `Arc<Mutex<..>>` 而不是裸 `Mutex`：读循环是 `tokio::spawn` 出去的
    /// 独立 task，它需要**共享**同一份句柄。裸 `Mutex` 没法跨 task 借用。
    exec: Arc<tokio::sync::Mutex<Option<Arc<crate::executor_stdio::StdioExecutor>>>>,
    /// 宿主能力的实现（可选）。
    ///
    /// # 为什么和 `exec` 一样是 `Option`
    ///
    /// 绝大多数测试与「只挂钩子」的部署不需要它。`None` 时宿主发来的
    /// `HostCall` 会拿到一条明确的 `ok=false`（「内核没有接宿主能力」），
    /// 而不是静默 —— 静默会让插件等到超时，报出与真实原因无关的错。
    ///
    /// # 为什么不用 `Arc<Mutex<..>>`
    ///
    /// 与 `exec` 不同：宿主能力是**装配期定死**的（`ToolRegistry` /
    /// 人格库 / 配置在 `attach_*` 之后不会再换实现）。用一个只写一次的
    /// `OnceLock` 更准确地表达这一点，也让读循环省掉一次每帧的
    /// `lock().await`。
    ///
    /// 外面的 `Arc` 只是为了让它能进 `tokio::spawn`（读循环是独立 task，
    /// 需要一个活到任务结束的句柄）。`OnceLock` 内部写入同步，所以
    /// 多个 `attach_host_abilities` 并发调用仍然是安全的。
    host_abilities: Arc<
        std::sync::OnceLock<Arc<dyn crate::plugin::host_abilities::HostAbilities>>,
    >,
}

impl std::fmt::Debug for RemoteHookHost {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("RemoteHookHost")
            .field("host_id", &self.host_id)
            .field("hooks", &self.hooks.len())
            .field("tools", &self.tools.len())
            .field("dead", &self.dead.load(Ordering::Relaxed))
            .finish()
    }
}

impl RemoteHookHost {
    /// 起一个宿主进程并握手。
    pub async fn spawn(program: &str, args: &[String]) -> Result<Self> {
        let transport: Arc<dyn FrameTransport<PluginFrame>> =
            Arc::new(StdioFrameTransport::<PluginFrame>::spawn(program, args).map_err(|e| {
                BrainError::Orchestration(format!("启动钩子宿主失败：{e}"))
            })?);
        Self::handshake(transport).await
    }

    /// 在已有传输上握手。
    ///
    /// # 握手之后立刻问清单
    ///
    /// 钩子表与工具表都在构造期一次性取回，而不是每次调用前问一遍。
    /// 理由：清单在一轮对话里不会变（宿主是静态加载的），而每轮问一次
    /// 等于凭空多两次跨进程往返。
    ///
    /// 代价是「宿主运行中新注册钩子」不会被看到 —— 那不是当前需求，
    /// 需要时重新握手即可。
    pub async fn handshake(transport: Arc<dyn FrameTransport<PluginFrame>>) -> Result<Self> {
        transport
            .send(&PluginFrame::Hello(PluginHello {
                protocol_version: PROTOCOL_VERSION,
                wants: vec!["hooks".into(), "tools".into()],
            }))
            .await
            .map_err(|e| BrainError::Orchestration(format!("钩子宿主握手发送失败：{e}")))?;

        let ready = tokio::time::timeout(HOOK_TIMEOUT, transport.recv())
            .await
            .map_err(|_| {
                BrainError::Orchestration("钩子宿主握手超时（没有在时限内回应 Ready）".into())
            })?
            .map_err(|e| BrainError::Orchestration(format!("钩子宿主握手读取失败：{e}")))?
            .ok_or_else(|| BrainError::Orchestration("钩子宿主在握手阶段就关闭了连接".into()))?;

        let ready = match ready {
            PluginFrame::Ready(r) => r,
            PluginFrame::Bye(b) => {
                return Err(BrainError::Orchestration(format!(
                    "钩子宿主拒绝握手并退出：{}",
                    b.reason
                )));
            }
            other => {
                return Err(BrainError::Orchestration(format!(
                    "钩子宿主握手时期望 Ready，收到 {other:?}"
                )));
            }
        };

        // 版本检查放在清单查询**之前**：版本不匹配时，清单帧的形状本身
        // 就不可信（老宿主的 `HookListOk` 可能字段完全不同）。握手期报错
        // 才能让装配方在启动日志里看到根因，而不是运行时解析失败。
        if ready.protocol_version != PROTOCOL_VERSION {
            return Err(BrainError::Config(format!(
                "钩子协议版本不匹配：我方 {} / 宿主 {}。请让两个二进制版本一致。",
                PROTOCOL_VERSION, ready.protocol_version
            )));
        }

        let mut host = Self::from_ready(transport, ready);
        host.start_reader();

        // 清单查询失败**不致命**：宿主可能是个只支持对话的老宿主，
        // 它不认识 HookList。空清单 = 没有钩子 = 主流程零额外开销。
        match host.fetch_hook_list().await {
            Ok(list) => host.hooks = list,
            Err(e) => {
                tracing::warn!(
                    error = %e,
                    "钩子清单查询失败，按「没有钩子」处理（对话不受影响）"
                );
            }
        }
        match host.fetch_tool_list().await {
            Ok(list) => host.tools = list,
            Err(e) => {
                tracing::warn!(
                    error = %e,
                    "工具清单查询失败，按「没有工具」处理"
                );
            }
        }

        Ok(host)
    }

    /// 用已握手的 `Ready` 构造（测试跳过握手时用）。
    fn from_ready(transport: Arc<dyn FrameTransport<PluginFrame>>, ready: PluginReady) -> Self {
        Self {
            transport,
            pending: Arc::new(Mutex::new(HashMap::new())),
            dead: Arc::new(AtomicBool::new(false)),
            death_reason: Arc::new(Mutex::new(None)),
            seq: AtomicU64::new(0),
            hooks: Vec::new(),
            tools: Vec::new(),
            host_id: ready.host_id,
            exec: Arc::new(tokio::sync::Mutex::new(None)),
            host_abilities: Arc::new(std::sync::OnceLock::new()),
        }
    }

    /// 接上执行部：宿主发来的 `PlatformCall` 会转给它。
    ///
    /// # 顺序无关
    ///
    /// 可以在握手之后任何时候调。读循环每一帧都会临时取锁 —— 一次
    /// `Mutex::lock` 对每个平台动作只发生一次，可以忽略。
    pub async fn attach_executor(&self, exec: Arc<crate::executor_stdio::StdioExecutor>) {
        *self.exec.lock().await = Some(exec);
    }

    /// 有没有接执行部（诊断用）。
    pub async fn has_executor(&self) -> bool {
        self.exec.lock().await.is_some()
    }

    /// 接上宿主能力的实现：宿主发来的 `HostCall` 会**在本进程内**处理。
    ///
    /// # 为什么这里不做「先到先得」之外的任何检查
    ///
    /// 重复设置是装配逻辑的 bug（两个地方各初始化了一份），但**报错会让
    /// 服务起不来**，而后果只是「用第一份」。所以第二次设置被忽略并记一条
    /// warn —— 与 `register` 里「id 重复替换」那条取舍一致：
    /// 让进程跑起来、把异常状态留下痕迹，而不是把它变成一个启动失败。
    ///
    /// # 为什么必须能在这之前就返回
    ///
    /// 三个数据源（工具表 / 人格库 / 配置）在 `jarvis serve` 的装配阶段
    /// 都已经就绪，调用方拿到 `RemoteHookHost` 之后立刻调它即可。
    /// 读循环里那一帧只会在插件真的调宿主能力时出现，而那时装配早已完成。
    pub fn attach_host_abilities(
        &self,
        abilities: Arc<dyn crate::plugin::host_abilities::HostAbilities>,
    ) {
        if self.host_abilities.set(abilities).is_err() {
            tracing::warn!(
                host = %self.host_id,
                "宿主能力实现被重复设置，保留第一份（第二次的会被忽略）"
            );
        }
    }

    /// 有没有接宿主能力（诊断用）。
    pub fn has_host_abilities(&self) -> bool {
        self.host_abilities.get().is_some()
    }

    /// 直接跑一次宿主能力调用（**测试用**）。
    ///
    /// # 为什么不走帧
    ///
    /// 这一条要验的是「实现方接到了什么」，而走帧会多出一层
    /// 「帧有没有被读循环取走」的时序。测试要么轮询、要么等超时，
    /// 两种都在掩盖被测对象之外的东西。
    ///
    /// 生产代码不该用它 —— 正常路径是宿主发 `HostCall`，读循环调
    /// [`Self::handle_host_call`]。
    #[cfg(test)]
    pub(crate) async fn call_for_test(
        &self,
        action: &str,
        params: serde_json::Value,
    ) -> jarvis_proto::HostResultFrame {
        Self::handle_host_call(
            &self.host_abilities,
            Arc::clone(&self.exec),
            jarvis_proto::HostCallRequest {
                request_id: "test".into(),
                action: action.to_string(),
                params,
            },
        )
        .await
    }

    /// 处理一次宿主能力调用，**永远返回一个可回给宿主的帧**。
    ///
    /// # 三条失败路径都必须回帧
    ///
    /// 宿主的等待表按 `request_id` 收 `HostResult`。这里返回错误而不回帧，
    /// 宿主会等到超时并报「等了 N 秒」—— 一个与真实原因无关的错。
    /// 所以「没接实现」「实现报错」「动作不认识」全部组装成 `ok=false`。
    ///
    /// # `media.download` 为什么在这里被转给执行部
    ///
    /// 四个宿主能力里只有它要网络与文件系统。`HostAbilities` 的实现方
    /// （`jarvis` 的装配层）已经持有执行部句柄了，但让**每一帧**都多走一次
    /// 「问实现方要执行部」是没必要的间接 —— 读循环手上本来就有 `exec`。
    /// 所以这个动作在读到时就分流，实现方永远看不到它。
    async fn handle_host_call(
        abilities: &std::sync::OnceLock<
            Arc<dyn crate::plugin::host_abilities::HostAbilities>,
        >,
        exec: Arc<tokio::sync::Mutex<Option<Arc<crate::executor_stdio::StdioExecutor>>>>,
        call: jarvis_proto::HostCallRequest,
    ) -> jarvis_proto::HostResultFrame {
        let action = call.action.trim();

        // ---- `media.download`：转给执行部 ----
        if action == MEDIA_DOWNLOAD {
            return Self::forward_media_download(exec, call).await;
        }

        // ---- 其余三个：问本进程的实现 ----
        let Some(abilities) = abilities.get() else {
            return jarvis_proto::HostResultFrame::failed(
                call.request_id,
                format!(
                    "决策部没有接宿主能力实现（`attach_host_abilities` 未调用），\
                     动作 {action} 无处可问。这是装配问题，不是插件问题。"
                ),
            );
        };

        let outcome = abilities.call(action, &call.params).await;
        jarvis_proto::HostResultFrame {
            request_id: call.request_id,
            ok: outcome.ok,
            result: outcome.result,
            error: outcome.error,
        }
    }

    /// `media.download`：宿主能力里唯一需要执行部的一个。
    ///
    /// # 为什么失败一律收敛成 `ok=false`
    ///
    /// 与 [`Self::forward_platform_call`] 同因：宿主的等待表按 `request_id`
    /// 收结果。不回帧 = 让插件白等 30 秒。
    async fn forward_media_download(
        exec: Arc<tokio::sync::Mutex<Option<Arc<crate::executor_stdio::StdioExecutor>>>>,
        call: jarvis_proto::HostCallRequest,
    ) -> jarvis_proto::HostResultFrame {
        let url = call
            .params
            .get("url")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            .to_string();
        let target_path = call
            .params
            .get("target_path")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            .to_string();

        if url.is_empty() || target_path.is_empty() {
            return jarvis_proto::HostResultFrame::failed(
                call.request_id,
                "media.download 需要 url 与 target_path 两个非空参数".to_string(),
            );
        }

        let executor = {
            let guard = exec.lock().await;
            guard.as_ref().cloned()
        };
        let Some(executor) = executor else {
            return jarvis_proto::HostResultFrame::failed(
                call.request_id,
                "决策部没有接执行部，media.download 无处可去（宿主需要在 `attach_executor` 之后才可用）"
                    .to_string(),
            );
        };

        let request = jarvis_proto::MediaDownloadRequest {
            request_id: call.request_id.clone(),
            url,
            target_path,
        };
        match executor.download_media(request, MEDIA_TIMEOUT).await {
            Ok(frame) => jarvis_proto::HostResultFrame {
                request_id: frame.request_id,
                ok: frame.ok,
                result: frame.result,
                error: frame.error,
            },
            Err(e) => jarvis_proto::HostResultFrame::failed(
                call.request_id,
                format!("转给执行部失败：{e}"),
            ),
        }
    }

    /// 把一次平台动作转给执行部，永远返回一个可回给宿主的帧。
    ///
    /// # 为什么全部收敛成 `ok=false` 而不是 `Err`
    ///
    /// 宿主的等待表是按 `request_id` 收 `PlatformResult` 的。这里返回错误
    /// 而不回帧，宿主会等到超时，报出一个与真实原因无关的错（「等了 30 秒」）。
    /// 所以每一条失败路径都必须组装一帧带原因的 `ok=false`。
    async fn forward_platform_call(
        exec: Arc<tokio::sync::Mutex<Option<Arc<crate::executor_stdio::StdioExecutor>>>>,
        call: jarvis_proto::PlatformCallRequest,
    ) -> jarvis_proto::PlatformResultFrame {
        let fail = |msg: String| jarvis_proto::PlatformResultFrame {
            request_id: call.request_id.clone(),
            ok: false,
            result: serde_json::Value::Null,
            error: msg,
        };

        let executor = {
            let guard = exec.lock().await;
            guard.as_ref().cloned()
        };
        let Some(executor) = executor else {
            return fail(
                "决策部没有接执行部，平台动作无处可去（宿主需要在 `attach_executor` 之后才可用）"
                    .into(),
            );
        };

        match executor.call_platform(call.clone(), PLATFORM_TIMEOUT).await {
            Ok(frame) => frame,
            Err(e) => fail(format!("转给执行部失败：{e}")),
        }
    }

    /// 启动后台读循环。
    ///
    /// 结构照抄 [`super::remote`]：按 `request_id` 分发，收尾帧移除登记，
    /// 非收尾帧保留（这里的 v3 帧全是收尾，但判据用 `is_final()`
    /// 而不是硬编码变体列表 —— 以后加增量帧时改一处就够）。
    fn start_reader(&self) {
        let transport = Arc::clone(&self.transport);
        let pending = Arc::clone(&self.pending);
        let dead = Arc::clone(&self.dead);
        let death_reason = Arc::clone(&self.death_reason);
        let exec = Arc::clone(&self.exec);
        let send_back = Arc::clone(&self.transport);
        // 宿主能力的实现是只写一次的 `OnceLock`，读循环需要一个能活到
        // 任务结束的句柄 —— 所以槽本身在 `Arc` 里（见字段文档）。
        let abilities = Arc::clone(&self.host_abilities);

        tokio::spawn(async move {
            loop {
                match transport.recv().await {
                    Ok(Some(frame)) => {
                        // ---- 平台动作：宿主 → 我们 → 执行部 → 宿主 ----
                        //
                        // # 为什么在这里同步转发（spawn 一个 task）而不是 await
                        //
                        // 读循环一旦 await 一次跨进程调用（可能 15 秒），
                        // 整条钩子/工具通路就停了。而平台动作是完全独立的
                        // 业务：它慢不该拖住别人的钩子。
                        if let PluginFrame::PlatformCall(call) = &frame {
                            let exec_slot = Arc::clone(&exec);
                            let back = Arc::clone(&send_back);
                            let call = call.clone();
                            tokio::spawn(async move {
                                let result = Self::forward_platform_call(exec_slot, call).await;
                                let _ = back.send(&PluginFrame::PlatformResult(result)).await;
                            });
                            continue;
                        }
                        // ---- 宿主能力：宿主 → **我们**（这一层就是终点）----
                        //
                        // # 为什么不转给执行部
                        //
                        // `host.list_commands` 问的是「内核注册了哪些工具」，
                        // 适配器与执行部都不知道这个答案。转手只会得到一条
                        // 与真实原因无关的错。唯一的例外是 `media.download`
                        // （要网络与文件系统），它由 `handle_host_call` 内部
                        // 自己转 —— 分叉在那一处，读循环只看得到「处理完了」。
                        //
                        // # 为什么也 spawn
                        //
                        // 与平台动作同因：`media.download` 可能真要下载几秒，
                        // 在读循环里 await 会把整条钩子/工具通路堵住。
                        // 另外三个动作是内存查询（微秒级），但**不做区分**是
                        // 有意的：区分意味着以后有人加一个慢动作时会漏掉这一层。
                        if let PluginFrame::HostCall(call) = &frame {
                            let abilities = Arc::clone(&abilities);
                            let exec_slot = Arc::clone(&exec);
                            let back = Arc::clone(&send_back);
                            let call = call.clone();
                            tokio::spawn(async move {
                                let result =
                                    Self::handle_host_call(&abilities, exec_slot, call).await;
                                let _ = back.send(&PluginFrame::HostResult(result)).await;
                            });
                            continue;
                        }
                        if let Some(id) = frame.request_id() {
                            let id = id.to_string();
                            let is_final = frame.is_final();
                            let tx = {
                                let mut map = pending.lock().await;
                                if is_final {
                                    map.remove(&id)
                                } else {
                                    map.get(&id).cloned()
                                }
                            };
                            if let Some(tx) = tx {
                                // 发送失败说明等待者已放弃（超时）—— 丢掉即可。
                                let _ = tx.send(frame);
                            } else {
                                tracing::debug!(
                                    request_id = %id,
                                    "收到无人认领的钩子响应（请求可能已超时）"
                                );
                            }
                        } else if let PluginFrame::Bye(b) = &frame {
                            tracing::info!(reason = %b.reason, "钩子宿主主动退出");
                            *death_reason.lock().await = Some(b.reason.clone());
                            break;
                        }
                    }
                    Ok(None) => {
                        tracing::warn!("钩子宿主连接关闭，所有在途请求将收到错误");
                        *death_reason.lock().await = Some("连接关闭".into());
                        break;
                    }
                    Err(e) => {
                        tracing::error!(error = %e, "钩子宿主通信中断");
                        *death_reason.lock().await = Some(format!("通信中断：{e}"));
                        break;
                    }
                }
            }

            dead.store(true, Ordering::Relaxed);
            let reason = death_reason
                .lock()
                .await
                .clone()
                .unwrap_or_else(|| "未知原因".into());
            let mut map = pending.lock().await;
            for (id, tx) in map.drain() {
                // 合成一个错误帧叫醒等待者。
                //
                // # 为什么用 ChatErr 而不是新造一个变体
                //
                // 这个帧只需要「带 id + 说明是 host_dead」两个信息，
                // `ChatErr` 的形状正好。新造一个 `HookErr` 变体会让协议
                // 多一个只用于合成错误的帧 —— 那种帧永远不会真的从
                // 宿主发出，却要写进文档给宿主实现者看，是纯负担。
                let _ = tx.send(PluginFrame::ChatErr(jarvis_proto::plugin::ChatError {
                    request_id: id,
                    kind: "host_dead".into(),
                    message: reason.clone(),
                }));
            }
        });
    }

    /// 宿主是否已死。
    pub fn is_dead(&self) -> bool {
        self.dead.load(Ordering::Relaxed)
    }

    /// 死亡标记的共享句柄（健康检查用）。
    pub fn death_flag(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.dead)
    }

    /// 宿主标识。
    pub fn host_id(&self) -> &str {
        &self.host_id
    }

    /// 宿主声明的钩子（按 priority 升序）。
    pub fn hooks(&self) -> &[HookSpec] {
        &self.hooks
    }

    /// 宿主声明的工具。
    pub fn tools(&self) -> &[WireToolSpec] {
        &self.tools
    }

    /// 有没有任何一个钩子。
    ///
    /// # 为什么这个方法是热路径的第一道门
    ///
    /// 编排器每一轮都会调它两次（begin / end）。返回 `false` 时整条钩子
    /// 通路**一帧都不发、一次也不 clone**：没有它的话，空表也要走一遍
    /// `find(name)` 与 payload 构造 —— 那是每轮都付的纯开销。
    pub fn has_any(&self) -> bool {
        !self.hooks.is_empty()
    }

    /// 某个钩子有没有被声明。
    ///
    /// 线性查找：4 个元素，比建 HashSet 或排序 + 二分都便宜。
    pub fn has_hook(&self, name: &str) -> bool {
        self.hooks.iter().any(|h| h.hook == name)
    }

    /// 按 `name` 找钩子的声明（顺序已由清单给定）。
    pub fn hook_spec(&self, name: &str) -> Option<&HookSpec> {
        self.hooks.iter().find(|h| h.hook == name)
    }

    /// 拿一份死亡原因的文本（错误信息用）。
    async fn death_text(&self) -> String {
        self.death_reason
            .lock()
            .await
            .clone()
            .unwrap_or_else(|| "未知原因".into())
    }

    /// 快速失败检查。
    async fn fail_if_dead(&self) -> Result<()> {
        if self.is_dead() {
            let reason = self.death_text().await;
            return Err(BrainError::Orchestration(format!(
                "钩子宿主已退出（{reason}），本次调用直接失败"
            )));
        }
        Ok(())
    }

    /// 登记并发出一个请求帧，返回 `(request_id, 接收端)`。
    async fn dispatch(&self, make: impl FnOnce(String) -> PluginFrame) -> Result<(String, mpsc::UnboundedReceiver<PluginFrame>)> {
        let id = format!("hook-{}", self.seq.fetch_add(1, Ordering::Relaxed));
        let (tx, rx) = mpsc::unbounded_channel();

        // 先登记再发送 —— 反过来的话响应可能在登记前就回来。
        self.pending.lock().await.insert(id.clone(), tx);

        let frame = make(id.clone());
        if let Err(e) = self.transport.send(&frame).await {
            self.pending.lock().await.remove(&id);
            return Err(BrainError::Orchestration(format!(
                "钩子请求发送失败：{e}"
            )));
        }

        Ok((id, rx))
    }

    /// 发一个请求并等第一帧响应。
    async fn request(
        &self,
        timeout: std::time::Duration,
        make: impl FnOnce(String) -> PluginFrame,
    ) -> Result<PluginFrame> {
        self.fail_if_dead().await?;
        let (id, mut rx) = self.dispatch(make).await?;

        match tokio::time::timeout(timeout, rx.recv()).await {
            Ok(Some(frame)) => Ok(frame),
            Ok(None) => Err(BrainError::Orchestration(
                "钩子响应通道被关闭（宿主可能已退出）".into(),
            )),
            Err(_) => {
                // 超时：撤掉登记，否则读循环以后收到响应会找不到等待者。
                self.pending.lock().await.remove(&id);
                Err(BrainError::Orchestration(format!(
                    "钩子响应超时（{} ms）",
                    timeout.as_millis()
                )))
            }
        }
    }

    /// 拉钩子清单。失败时返回 `Err`，由调用方决定是降级还是报错。
    async fn fetch_hook_list(&self) -> Result<Vec<HookSpec>> {
        let frame = self
            .request(HOOK_TIMEOUT, |id| {
                PluginFrame::HookList(HookListRequest { request_id: id })
            })
            .await?;

        match frame {
            PluginFrame::HookListOk(r) => Ok(Self::sort_hooks(r)),
            PluginFrame::ChatErr(e) => Err(BrainError::Orchestration(format!(
                "钩子清单查询失败（{}）：{}",
                e.kind, e.message
            ))),
            other => Err(BrainError::Orchestration(format!(
                "期望钩子清单，收到 {other:?}"
            ))),
        }
    }

    /// 排序并过滤钩子清单。
    ///
    /// # 为什么要过滤
    ///
    /// 宿主可能报一个决策部不认识的钩子名（它比决策部新）。那种钩子
    /// **永远不会有调用点**，留在表里只会让 `has_any()` 骗人说「有钩子」，
    /// 于是每轮多走一遍空转的检查。过滤掉更诚实。
    fn sort_hooks(r: HookListResponse) -> Vec<HookSpec> {
        let mut hooks: Vec<HookSpec> = r
            .hooks
            .into_iter()
            .filter(|h| {
                if jarvis_proto::plugin::KNOWN_HOOKS.contains(&h.hook.as_str()) {
                    true
                } else {
                    tracing::warn!(
                        hook = %h.hook,
                        "宿主声明了未知钩子名，已忽略（可能宿主版本更新）"
                    );
                    false
                }
            })
            .collect();
        // 稳定排序：priority 相同时保持宿主给的顺序 —— 那是宿主的意图，
        // 而 `sort_by_key` 是稳定的，正好。
        hooks.sort_by_key(|h| h.priority);
        hooks
    }

    /// 拉工具清单。
    async fn fetch_tool_list(&self) -> Result<Vec<WireToolSpec>> {
        let frame = self
            .request(HOOK_TIMEOUT, |id| {
                PluginFrame::ToolList(ToolListRequest { request_id: id })
            })
            .await?;

        match frame {
            PluginFrame::ToolListOk(r) => Ok(r.tools),
            PluginFrame::ChatErr(e) => Err(BrainError::Orchestration(format!(
                "工具清单查询失败（{}）：{}",
                e.kind, e.message
            ))),
            other => Err(BrainError::Orchestration(format!(
                "期望工具清单，收到 {other:?}"
            ))),
        }
    }

    /// 调一个钩子。
    ///
    /// 返回宿主给出的三种结果之一。**失败时返回 `Err`** —— 要不要把
    /// `Err` 降级成 `Continue` 是 [`HookDispatcher`] 的决定，不是这一层的。
    /// 这一层如实报错，因为「钩子说拦下」与「钩子崩了」是两件不同的事，
    /// 不该在协议层就糊在一起。
    pub async fn call_hook(
        &self,
        hook: &str,
        payload: serde_json::Value,
    ) -> Result<HookOutcome> {
        self.call_hook_with_timeout(hook, payload, HOOK_TIMEOUT).await
    }

    /// 带自定义超时的 [`Self::call_hook`]。
    ///
    /// # 为什么把超时做成参数
    ///
    /// 两个理由，都很实在：
    ///
    /// 1. **部署差异**：宿主的钩子可能在一次冷启动的磁盘 IO 上花掉 3 秒，
    ///    也可能只是个查内存表的纯函数。5 秒是默认值，不是真理。
    /// 2. **可测**：测「超时会不会拖垮整轮」不该真的等 5 秒 —— 那让测试
    ///    慢到没人愿意跑，于是那条路径就再也没人验证了。
    pub async fn call_hook_with_timeout(
        &self,
        hook: &str,
        payload: serde_json::Value,
        timeout: std::time::Duration,
    ) -> Result<HookOutcome> {
        let hook = hook.to_string();
        let frame = self
            .request(timeout, move |id| {
                PluginFrame::HookCall(HookCallRequest {
                    request_id: id,
                    hook,
                    payload,
                })
            })
            .await?;

        match frame {
            PluginFrame::HookResult(r) => Ok(r.outcome),
            PluginFrame::ChatErr(e) => Err(BrainError::Orchestration(format!(
                "钩子返回错误（{}）：{}",
                e.kind, e.message
            ))),
            other => Err(BrainError::Orchestration(format!(
                "期望钩子结果，收到 {other:?}"
            ))),
        }
    }

    /// 调一个工具。
    ///
    /// 成功与失败都是 `Ok(ToolResultFrame)`：工具的失败是**业务结果**，
    /// 模型要看到它并据此组织语言。只有协议层问题（超时、宿主死了、
    /// 收到意外帧）才是 `Err`。
    pub async fn call_tool(
        &self,
        tool: &str,
        arguments: serde_json::Value,
    ) -> Result<ToolResultFrame> {
        let tool = tool.to_string();
        let frame = self
            .request(TOOL_TIMEOUT, move |id| {
                PluginFrame::ToolCall(ToolCallRequest {
                    request_id: id,
                    tool,
                    arguments,
                })
            })
            .await?;

        match frame {
            PluginFrame::ToolResult(r) => Ok(r),
            PluginFrame::ChatErr(e) => Err(BrainError::Orchestration(format!(
                "工具调用失败（{}）：{}",
                e.kind, e.message
            ))),
            other => Err(BrainError::Orchestration(format!(
                "期望工具结果，收到 {other:?}"
            ))),
        }
    }
}

// ---------------------------------------------------------------------------
// 编排器看到的那一层
// ---------------------------------------------------------------------------

/// 钩子的处理结果 —— 编排器只需要这三种情形。
///
/// 与 [`HookOutcome`] 的区别：那个是**协议层**的（宿主说了什么），
/// 这个是**编排层**的（我该怎么办）。多出来的 `Failed` 是协议层
/// 没有的：它表示「钩子出事了，但我选择当成放行」。
///
/// 为什么要区分「宿主说 Continue」和「钩子挂了当 Continue」：
/// 日志与观测需要知道后者发生过。用户可见行为相同，但排查时完全不同。
#[derive(Debug, Clone, PartialEq)]
pub enum HookDecision {
    /// 放行，payload 不变。
    Continue,
    /// 改成新的 payload。
    Modified(serde_json::Value),
    /// 拦下，带原因。原因**会作为回复交给用户**。
    Blocked(String),
    /// 拦下，且要求**完全静默**：这一轮不产生任何回复。
    ///
    /// # 与 [`Self::Blocked`] 的区别就是「用户能不能看见」
    ///
    /// `Blocked` 是「我拦了，并且告诉他为什么」；`Silenced` 是「我拦了，
    /// 当他没说过话」。两者都带一句原因 —— 但这里的原因**只进日志**，
    /// 绝不变成回复。
    ///
    /// 为什么必须是独立变体而不是 `Blocked` 上的一个 bool：
    /// 编排器的每个调用点都要在「回一句」和「什么都不回」之间分支。
    /// 用 bool 的话，每个 `if blocked` 都会悄悄丢掉那一半语义（编译器
    /// 不会提醒），而漏掉的表现是「本该静默的插件把原因广播到了群里」。
    Silenced(String),
    /// 钩子出事了（超时 / 宿主死 / panic），已当放行处理。
    ///
    /// 带一句原因，只进日志 —— **不进给用户的回复**。
    Failed(String),
}

impl HookDecision {
    /// 这个决定是否要求「别调 LLM，直接回这段话」。
    ///
    /// `Silenced` 也返回 `Some`：那句原因仍然要能进日志与 `on_turn_end`。
    /// 要不要**发给用户**由 [`Self::is_silent`] 决定 —— 判据分开，
    /// 调用点就不可能只取其中一半。
    pub fn blocked_reason(&self) -> Option<&str> {
        match self {
            HookDecision::Blocked(r) | HookDecision::Silenced(r) => Some(r.as_str()),
            _ => None,
        }
    }

    /// 这个决定要求「一个字都别发」。
    pub fn is_silent(&self) -> bool {
        matches!(self, HookDecision::Silenced(_))
    }

    /// 改写后的 payload（只有 `Modified` 有）。
    pub fn modified(&self) -> Option<&serde_json::Value> {
        match self {
            HookDecision::Modified(v) => Some(v),
            _ => None,
        }
    }
}

/// 钩子分发器：编排器持有的那一半。
///
/// # 为什么要有这一层，而不是让编排器直接持有 `RemoteHookHost`
///
/// 三个理由：
///
/// 1. **失败收敛**。编排器不该在热路径上写 `match err { ... => Continue }`。
///    收敛只写一次，就不会有一条路径忘了写。
/// 2. **空表零开销**。`Option<Arc<RemoteHookHost>>` 为 `None` 时，
///    每个调用点只付一次 `Option::is_none` —— 没有帧、没有 clone。
/// 3. **可测**。这一层能被单测穷举（三种结果 + 三种失败），
///    而不必每次启一个假传输。
pub struct HookDispatcher {
    /// `None` = 没有钩子宿主（默认形态，零开销）。
    host: Option<Arc<RemoteHookHost>>,
    /// 单次钩子调用的超时。
    ///
    /// # 为什么它是实例字段而不是常量
    ///
    /// 部署方比我们更清楚自己的宿主有多快：一个查内存表的钩子 100ms 就该
    /// 超时，一个要读本地索引的可能需要 3 秒。写死一个数会让前者白等、
    /// 让后者误判失败。默认沿用 [`HOOK_TIMEOUT`]。
    ///
    /// 附带的好处：测试不用真的等 5 秒就能覆盖「超时不拖垮整轮」。
    timeout: std::time::Duration,
}

impl std::fmt::Debug for HookDispatcher {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match &self.host {
            None => f.write_str("HookDispatcher(off)"),
            Some(h) => f
                .debug_struct("HookDispatcher")
                .field("host_id", &h.host_id())
                .field("hooks", &h.hooks().len())
                .field("dead", &h.is_dead())
                .field("timeout_ms", &self.timeout.as_millis())
                .finish(),
        }
    }
}

impl Default for HookDispatcher {
    fn default() -> Self {
        Self::off()
    }
}

impl HookDispatcher {
    /// 不挂钩子。**这也是默认形态**。
    pub fn off() -> Self {
        Self {
            host: None,
            timeout: HOOK_TIMEOUT,
        }
    }

    /// 挂一个宿主。
    pub fn new(host: Arc<RemoteHookHost>) -> Self {
        Self {
            host: Some(host),
            timeout: HOOK_TIMEOUT,
        }
    }

    /// 改单次钩子的超时（见字段文档）。
    pub fn with_timeout(mut self, timeout: std::time::Duration) -> Self {
        self.timeout = timeout;
        self
    }

    /// 当前超时。
    pub fn timeout(&self) -> std::time::Duration {
        self.timeout
    }

    /// 有没有可能调到钩子。
    ///
    /// 编排器用它做第一道门：`false` 时整条钩子通路一个字节都不动。
    pub fn is_active(&self) -> bool {
        match &self.host {
            None => false,
            Some(h) => !h.is_dead() && h.has_any(),
        }
    }

    /// 某个钩子是否可调（宿主活着 + 声明了它）。
    pub fn has(&self, hook: &str) -> bool {
        match &self.host {
            None => false,
            Some(h) => !h.is_dead() && h.has_hook(hook),
        }
    }

    /// 底层宿主（诊断 / 健康检查用）。
    pub fn host(&self) -> Option<&Arc<RemoteHookHost>> {
        self.host.as_ref()
    }

    /// 调一个钩子，**把一切失败收敛成放行**。
    ///
    /// # 这是整个模块最重要的一条不变量
    ///
    /// 钩子是「加分项」：`on_llm_request` 挂了要当没挂，不能让这一轮
    /// 报错。用户问「今天天气怎么样」，模型明明能答，却因为某个插件
    /// 想往提示词里插一句问候而崩掉整轮 —— 那是不可接受的。
    ///
    /// 所以这条路径上的每个失败都变成 [`HookDecision::Failed`]，
    /// 由调用方当 `Continue` 处理。原因进日志，不进用户可见的回复。
    ///
    /// # 为什么还要包一层 `guard_async`
    ///
    /// 超时与「宿主死了」都已经是 `Err`，会被下面收住。但**本地 panic**
    /// 不是：如果传输层实现（测试假件、或者以后有人塞一个进程内宿主）
    /// 在 `send` 里 panic，那个 panic 会顺着 await 点冒到编排器的 future
    /// 上，把整轮对话带走 —— 而它本该只是「这个钩子没跑成」。
    ///
    /// `guard_async` 把这段调用丢进独立 task，panic 在那里被接住，
    /// 变成一个 `Err`，于是和超时走同一条收敛路径。
    pub async fn call(&self, hook: &str, payload: serde_json::Value) -> HookDecision {
        self.call_with_timeout(hook, payload, self.timeout).await
    }

    /// 带自定义超时的 [`Self::call`]。见 [`RemoteHookHost::call_hook_with_timeout`]。
    pub async fn call_with_timeout(
        &self,
        hook: &str,
        payload: serde_json::Value,
        timeout: std::time::Duration,
    ) -> HookDecision {
        let Some(host) = &self.host else {
            return HookDecision::Continue;
        };
        // 宿主死了：不发帧，直接降级。这一步省掉的是「等超时」。
        if host.is_dead() {
            return HookDecision::Failed("钩子宿主已退出".into());
        }
        if !host.has_hook(hook) {
            // 宿主没挂这个钩子 —— 不是失败，是「它不关心这个时机」。
            return HookDecision::Continue;
        }

        let host = Arc::clone(host);
        let hook_name = hook.to_string();
        let outcome = crate::plugin::guard::guard_async("plugin-hook", async move {
            host.call_hook_with_timeout(&hook_name, payload, timeout).await
        })
        .await;

        match outcome {
            Ok(Ok(HookOutcome::Continue)) => HookDecision::Continue,
            Ok(Ok(HookOutcome::Modified { payload })) => HookDecision::Modified(payload),
            Ok(Ok(HookOutcome::Blocked { reason, silent })) => {
                if silent { HookDecision::Silenced(reason) } else { HookDecision::Blocked(reason) }
            }
            Ok(Err(e)) => {
                let msg = e.to_string();
                tracing::warn!(
                    hook,
                    error = %msg,
                    "钩子调用失败，按「不改、放行」处理（本轮对话继续）"
                );
                HookDecision::Failed(msg)
            }
            Err(panic) => {
                let msg = format!("钩子 panic：{panic}");
                tracing::warn!(
                    hook,
                    error = %msg,
                    "钩子 panic 已被隔离，按「不改、放行」处理（本轮对话继续）"
                );
                HookDecision::Failed(msg)
            }
        }
    }
}

// ---------------------------------------------------------------------------
// 测试支撑：剧本化的钩子宿主
// ---------------------------------------------------------------------------
//
// 放在 `cfg(test)` 里而不是 `#[cfg(test)] mod tests` 内部，是因为**编排器的
// 集成测试也要用它**。同一个 crate 的 `#[cfg(test)]` 模块在测试构建下
// 是正常可见的，所以 `kernel::orchestrator::tests` 能直接
// `use crate::plugin::remote_hooks::test_support::*` —— 不必为了跨模块
// 复用而把假件提升成生产 API。
#[cfg(test)]
pub mod test_support {
    use super::*;
    use jarvis_proto::plugin::{ChatError, HookListResponse, HookSpec};
    use jarvis_proto::transport::Result as TptResult;
    use std::sync::Mutex as StdMutex;

    /// 剧本：收到 `HookCall` 之后宿主怎么回应。
    ///
    /// `Debug` 是 crate 级 `#![warn(missing_debug_implementations)]` 的要求。
    #[derive(Clone, Debug)]
    pub enum Script {
        /// 每次 `HookCall` 回同一个结果。
        Always(HookOutcome),
        /// 按次序回这些结果（用完就回 `Continue`）。
        Seq(Vec<HookOutcome>),
        /// 永不回应 —— 用来测超时。
        Silent,
        /// 回一个 `host_dead` 错误帧 —— 用来测「宿主在调用中途死了」。
        Dead,
        /// 收到 `HookCall` 时在 `send` 里 panic —— 用来测 panic 隔离。
        PanicOnHookCall,
    }

    /// 剧本化传输。只在测试构建里存在。
    ///
    /// # 为什么不用 `remote_hooks::tests` 里那个 `FakeTransport`
    ///
    /// 那个是「按请求 id 精确塞响应」的，适合验协议细节。编排器集成测试
    /// 需要的是**行为剧本**（「这个钩子永远改写」「这个钩子永远卡住」），
    /// 用同一个假件会把测试写成一堆 id 手工对齐。
    pub struct ScriptedHost {
        inner: StdMutex<Inner>,
    }

    impl std::fmt::Debug for ScriptedHost {
        fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            let g = self.inner.lock().unwrap();
            f.debug_struct("ScriptedHost")
                .field("sent", &g.sent.len())
                .field("pending_replies", &g.replies.len())
                .field("script", &g.script)
                .finish()
        }
    }

    struct Inner {
        sent: Vec<PluginFrame>,
        /// 握手阶段待交出的帧（Ready + 两个清单）。
        handshake: Vec<PluginFrame>,
        /// 待交出的钩子结果。
        replies: Vec<PluginFrame>,
        script: Script,
        /// 已经回过多少个钩子调用（`Seq` 用）。
        served: usize,
        closed: bool,
    }

    impl ScriptedHost {
        /// 决策部发出的全部帧。
        pub fn sent(&self) -> Vec<PluginFrame> {
            self.inner.lock().unwrap().sent.clone()
        }

        /// 某个钩子收到的最后一个 payload。
        pub fn last_payload(&self, hook: &str) -> Option<serde_json::Value> {
            self.sent().into_iter().rev().find_map(|f| match f {
                PluginFrame::HookCall(c) if c.hook == hook => Some(c.payload),
                _ => None,
            })
        }

        /// 某个钩子被调了几次。
        pub fn call_count(&self, hook: &str) -> usize {
            self.sent()
                .iter()
                .filter(|f| matches!(f, PluginFrame::HookCall(c) if c.hook == hook))
                .count()
        }

        /// 往「宿主 → 决策部」这条流里塞一帧。
        ///
        /// # 为什么需要它
        ///
        /// v5 的宿主能力是**宿主主动发起**的，测试必须能模拟「宿主忽然发了
        /// 一个 HostCall」。`handshake` 队列在握手期就被取空了，之后
        /// `replies` 是唯一入口 —— 而它原本只由 `send` 填。
        pub fn push_to_recv(&self, frame: PluginFrame) {
            self.inner.lock().unwrap().replies.push(frame);
        }

        /// 等一个满足条件的出站帧（最多等 `limit` 轮，每轮 10ms）。
        ///
        /// # 为什么是 **async** 且用 `tokio::time::sleep`
        ///
        /// `#[tokio::test]` 默认是**单线程**运行时。用 `std::thread::sleep`
        /// 等结果会把那唯一的线程睡死，于是读循环那个 `tokio::spawn` 出去的
        /// task 永远不会被轮询 —— 测试必然超时，而超时的原因与被测代码无关。
        /// 这是踩过的坑，写在这里免得下一个人重犯。
        pub async fn wait_for(
            &self,
            limit: usize,
            mut pick: impl FnMut(&PluginFrame) -> bool,
        ) -> Option<PluginFrame> {
            for _ in 0..limit {
                if let Some(f) = self.sent().into_iter().find(|f| pick(f)) {
                    return Some(f);
                }
                tokio::time::sleep(std::time::Duration::from_millis(10)).await;
            }
            None
        }
    }

    #[async_trait::async_trait]
    impl FrameTransport<PluginFrame> for ScriptedHost {
        async fn send(&self, frame: &PluginFrame) -> TptResult<()> {
            // 分三步走，每步各借一次锁 —— 把「读剧本」「改计数」「推回复」
            // 拆开之后没有任何两个借用重叠，也不需要 `&mut` 的局部变量。
            let is_hook_call = matches!(frame, PluginFrame::HookCall(_));
            let request_id = frame.request_id().map(|s| s.to_string());

            // 1) 登记发出的帧；顺便看剧本要不要 panic。
            {
                let mut g = self.inner.lock().unwrap();
                g.sent.push(frame.clone());
                if is_hook_call && matches!(g.script, Script::PanicOnHookCall) {
                    drop(g);
                    panic!("[probe] 剧本：钩子调用时 panic（仅测试用）");
                }
            }
            if !is_hook_call {
                return Ok(());
            }

            // 2) 决定怎么回（只看，不改）。
            let served_before = self.inner.lock().unwrap().served;
            let reply: Option<PluginFrame> = {
                let g = self.inner.lock().unwrap();
                let id = request_id.unwrap_or_default();
                match &g.script {
                    Script::Always(outcome) => Some(PluginFrame::HookResult(HookResultFrame {
                        request_id: id,
                        outcome: outcome.clone(),
                    })),
                    Script::Seq(list) => Some(PluginFrame::HookResult(HookResultFrame {
                        request_id: id,
                        outcome: list.get(served_before).cloned().unwrap_or(HookOutcome::Continue),
                    })),
                    Script::Dead => Some(PluginFrame::ChatErr(ChatError {
                        request_id: id,
                        kind: "host_dead".into(),
                        message: "剧本：宿主死了".into(),
                    })),
                    Script::Silent | Script::PanicOnHookCall => None,
                }
            };

            // 3) 记账并推回复。
            {
                let mut g = self.inner.lock().unwrap();
                if matches!(g.script, Script::Seq(_)) {
                    g.served = served_before + 1;
                }
                if let Some(r) = reply {
                    g.replies.push(r);
                }
            }
            Ok(())
        }
        async fn recv(&self) -> TptResult<Option<PluginFrame>> {
            loop {
                let next = {
                    let mut g = self.inner.lock().unwrap();
                    if g.closed {
                        None
                    } else if !g.handshake.is_empty() {
                        Some(g.handshake.remove(0))
                    } else if !g.replies.is_empty() {
                        Some(g.replies.remove(0))
                    } else {
                        None
                    }
                };
                match next {
                    Some(f) => return Ok(Some(f)),
                    None => {
                        if matches!(self.inner.lock().unwrap().script, Script::Silent) {
                            // 「宿主活着但卡死」：睡足，让上层撞上超时。
                            tokio::time::sleep(std::time::Duration::from_secs(3600)).await;
                        }
                        tokio::time::sleep(std::time::Duration::from_millis(5)).await;
                    }
                }
            }
        }

        async fn close(&self) -> TptResult<()> {
            self.inner.lock().unwrap().closed = true;
            Ok(())
        }
    }

    /// 起一个已握手的剧本宿主。
    ///
    /// `hooks` 是它声明的钩子名。返回 `(传输, 宿主)` —— 传输要留着
    /// 断言「发了什么帧、调了几次」。
    pub async fn scripted_host(
        hooks: &[&str],
        script: Script,
    ) -> (Arc<ScriptedHost>, Arc<RemoteHookHost>) {
        let specs: Vec<HookSpec> = hooks
            .iter()
            .enumerate()
            .map(|(i, h)| HookSpec {
                hook: (*h).to_string(),
                priority: i as i32,
            })
            .collect();

        let transport = Arc::new(ScriptedHost {
            inner: StdMutex::new(Inner {
                sent: Vec::new(),
                handshake: vec![
                    PluginFrame::Ready(PluginReady {
                        protocol_version: PROTOCOL_VERSION,
                        host_id: "scripted-host".into(),
                        loaded: vec!["scripted".into()],
                        notes: vec![],
                    }),
                    PluginFrame::HookListOk(HookListResponse {
                        request_id: "hook-0".into(),
                        hooks: specs,
                    }),
                    PluginFrame::ToolListOk(ToolListResponse {
                        request_id: "hook-1".into(),
                        tools: vec![],
                    }),
                ],
                replies: Vec::new(),
                script,
                served: 0,
                closed: false,
            }),
        });

        let host = RemoteHookHost::handshake(transport.clone())
            .await
            .expect("剧本宿主应当握手成功");
        (transport, Arc::new(host))
    }

    /// 便捷：一个只挂指定钩子、总是返回给定结果的宿主。
    pub async fn host_always(
        hook: &str,
        outcome: HookOutcome,
    ) -> (Arc<ScriptedHost>, Arc<RemoteHookHost>) {
        scripted_host(&[hook], Script::Always(outcome)).await
    }

    /// 便捷：一个**永不回应**的宿主（触发超时）。
    pub async fn host_silent(hook: &str) -> (Arc<ScriptedHost>, Arc<RemoteHookHost>) {
        scripted_host(&[hook], Script::Silent).await
    }

    /// 便捷：一个**收到调用就 panic** 的宿主。
    pub async fn host_panicking(hook: &str) -> (Arc<ScriptedHost>, Arc<RemoteHookHost>) {
        scripted_host(&[hook], Script::PanicOnHookCall).await
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use jarvis_proto::plugin::{
        ChatError, HookListResponse, HOOK_ON_LLM_REQUEST, HOOK_ON_LLM_RESPONSE, HOOK_ON_TURN_BEGIN,
        HOOK_ON_TURN_END,
    };
    use jarvis_proto::transport::Result as TptResult;
    use std::sync::Mutex as StdMutex;

    /// 假传输：按 FIFO 交出预置的响应帧，并记下决策部发出的帧。
    ///
    /// # 为什么队列空时要**阻塞**而不是返回 `None`
    ///
    /// 读循环把 `Ok(None)` 当成 EOF。若队列空就返回 `None`，那么一个
    /// 请求处理完之后读循环会在下一轮 `recv` 上立刻判定「宿主死了」——
    /// 于是第二个钩子调用会走快速失败分支，测出来的东西和真实行为无关。
    ///
    /// 所以这里只在**显式 `set_eof()`** 之后才返回 `None`。这样「宿主死亡」
    /// 就成了一个可由测试精确控制的动作，而不是一个时序巧合。
    struct FakeTransport {
        sent: StdMutex<Vec<PluginFrame>>,
        to_recv: StdMutex<Vec<PluginFrame>>,

        eof: StdMutex<bool>,
    }

    impl FakeTransport {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                sent: StdMutex::new(Vec::new()),
                to_recv: StdMutex::new(Vec::new()),

                eof: StdMutex::new(false),
            })
        }

        /// 这一帧现在能不能交出去。
        ///
        /// # 闸门为什么必须**按 id** 而不是按计数
        ///
        /// 读循环是独立任务，它可能在任何时刻抢在登记之前把响应帧取走。
        /// 不设闸门时，「预置的响应」会在请求还没发出去时就被消费掉，
        /// 然后因为找不到等待者而被丢弃 —— 测试于是随机失败。
        ///
        /// 第一版用的是「已交付数 < 已发出数」的计数闸门。它错了：两个
        /// 响应都预置时，取走第一个之后 1≥2 为假，但紧接着取第二个时
        /// 1≥1 为真，于是被永久卡住。按 id 判就没有这种滞后。
        ///
        /// # 这里的判据
        ///
        /// * 无 id（`Ready` / `Bye`）→ 立刻交出。
        /// * id 形如 `hook-N` 但还没发给宿主 → **等**（那是未来的请求）。
        /// * id 形如 `hook-N` 且已发出 → 交出。
        /// * 其他 id → 立刻交出（测试故意塞的错 id 帧，要让它落到
        ///   「期望 Ready / 期望钩子结果」那条错误分支上）。
        fn may_deliver(&self, f: &PluginFrame) -> bool {
            let Some(id) = f.request_id() else {
                return true;
            };
            if !id.starts_with("hook-") {
                return true;
            }
            self.sent
                .lock()
                .unwrap()
                .iter()
                .any(|s| s.is_request() && s.request_id() == Some(id))
        }

        fn push_response(&self, f: PluginFrame) {
            self.to_recv.lock().unwrap().push(f);
        }

        fn set_eof(&self) {
            *self.eof.lock().unwrap() = true;
        }

        fn sent(&self) -> Vec<PluginFrame> {
            self.sent.lock().unwrap().clone()
        }

        fn sent_count(&self) -> usize {
            self.sent.lock().unwrap().len()
        }

        /// 取某个钩子的 `HookCall`（断言用）。
        fn hook_call(&self, hook: &str) -> Option<HookCallRequest> {
            self.sent().into_iter().find_map(|f| match f {
                PluginFrame::HookCall(c) if c.hook == hook => Some(c),
                _ => None,
            })
        }

        /// 取第一个 `ToolCall`。
        fn tool_call(&self) -> Option<ToolCallRequest> {
            self.sent().into_iter().find_map(|f| match f {
                PluginFrame::ToolCall(c) => Some(c),
                _ => None,
            })
        }
    }

    #[async_trait::async_trait]
    impl FrameTransport<PluginFrame> for FakeTransport {
        async fn send(&self, frame: &PluginFrame) -> TptResult<()> {
            self.sent.lock().unwrap().push(frame.clone());
            Ok(())
        }

        async fn recv(&self) -> TptResult<Option<PluginFrame>> {
            // 锁必须在 await 之前释放：`StdMutexGuard` 不是 Send，
            // 带进 await 点会让 future 变成 !Send，async_trait 编译不过。
            loop {
                let popped = {
                    let mut q = self.to_recv.lock().unwrap();
                    if q.is_empty() || !self.may_deliver(&q[0]) {
                        None
                    } else {
                        Some(q.remove(0))
                    }
                };
                if let Some(f) = popped {
                    return Ok(Some(f));
                }
                if *self.eof.lock().unwrap() {
                    return Ok(None);
                }
                // 没有可交的帧且还活着：等一小会儿再看。
                tokio::time::sleep(std::time::Duration::from_millis(5)).await;
            }
        }

        async fn close(&self) -> TptResult<()> {
            Ok(())
        }
    }

    fn ready_frame() -> PluginFrame {
        PluginFrame::Ready(PluginReady {
            protocol_version: PROTOCOL_VERSION,
            host_id: "hook-host".into(),
            loaded: vec!["hooks-python".into()],
            notes: vec![],
        })
    }

    fn spec(hook: &str, priority: i32) -> HookSpec {
        HookSpec {
            hook: hook.into(),
            priority,
        }
    }

    fn tool_spec(name: &str) -> WireToolSpec {
        WireToolSpec {
            name: name.into(),
            description: "测试工具".into(),
            parameters: serde_json::json!({"type": "object", "properties": {}}),
        }
    }

    /// 一个已握手的宿主，清单由参数指定。
    ///
    /// 请求 id 是确定的：握手后第一个请求是钩子清单（`hook-0`），
    /// 第二个是工具清单（`hook-1`），之后从 `hook-2` 开始。
    async fn host_with(
        hooks: Vec<HookSpec>,
        tools: Vec<WireToolSpec>,
    ) -> (Arc<FakeTransport>, RemoteHookHost) {
        let t = FakeTransport::new();
        t.push_response(ready_frame());
        t.push_response(PluginFrame::HookListOk(HookListResponse {
            request_id: "hook-0".into(),
            hooks,
        }));
        t.push_response(PluginFrame::ToolListOk(ToolListResponse {
            request_id: "hook-1".into(),
            tools,
        }));

        let host = RemoteHookHost::handshake(t.clone())
            .await
            .expect("握手应当成功");
        (t, host)
    }

    // ===== 握手 =====

    /// 握手成功：宿主标识与两份清单都拿到了。
    #[tokio::test]
    async fn handshake_parses_ready_and_lists() {
        let (_t, host) = host_with(
            vec![spec(HOOK_ON_TURN_BEGIN, 0), spec(HOOK_ON_LLM_REQUEST, 5)],
            vec![tool_spec("ping")],
        )
        .await;

        assert_eq!(host.host_id(), "hook-host");
        assert_eq!(host.hooks().len(), 2);
        assert_eq!(host.tools().len(), 1);
        assert!(!host.is_dead());
        assert!(host.has_any());
    }

    /// 第一帧是 Hello，带 v3 版本号与能力愿望。
    #[tokio::test]
    async fn handshake_sends_hello_with_version_three() {
        let (t, _host) = host_with(vec![], vec![]).await;
        let sent = t.sent();
        match &sent[0] {
            PluginFrame::Hello(h) => {
                assert_eq!(h.protocol_version, PROTOCOL_VERSION);
                assert!(
                    h.wants.contains(&"hooks".to_string()),
                    "要声明需要钩子能力: {:?}",
                    h.wants
                );
                assert!(h.wants.contains(&"tools".to_string()), "{:?}", h.wants);
            }
            other => panic!("第一帧应当是 Hello，实际 {other:?}"),
        }
    }

    /// **版本不匹配要在握手期报错。**
    ///
    /// 不能等到清单帧解析失败才发现 —— 那时错误信息里看不到
    /// 「是版本不对」这个根因，运维只会看到一屏 serde 报错。
    #[tokio::test]
    async fn version_mismatch_fails_handshake() {
        let t = FakeTransport::new();
        t.push_response(PluginFrame::Ready(PluginReady {
            protocol_version: PROTOCOL_VERSION + 99,
            host_id: "old".into(),
            loaded: vec![],
            notes: vec![],
        }));
        let e = RemoteHookHost::handshake(t).await.unwrap_err().to_string();
        assert!(e.contains("版本不匹配"), "{e}");
    }

    /// 宿主在握手阶段就退出 → 报「拒绝握手」，不干等超时。
    #[tokio::test]
    async fn host_bye_during_handshake_is_reported() {
        let t = FakeTransport::new();
        t.push_response(PluginFrame::Bye(jarvis_proto::plugin::ByeNotice {
            reason: "配置错误".into(),
        }));
        let e = RemoteHookHost::handshake(t).await.unwrap_err().to_string();
        assert!(e.contains("拒绝握手") || e.contains("配置错误"), "{e}");
    }

    /// 握手时收到意外帧 → 明确报错，而不是当成 Ready 硬解。
    #[tokio::test]
    async fn unexpected_frame_during_handshake_is_reported() {
        let t = FakeTransport::new();
        t.push_response(PluginFrame::ToolListOk(ToolListResponse {
            request_id: "x".into(),
            tools: vec![],
        }));
        let e = RemoteHookHost::handshake(t).await.unwrap_err().to_string();
        assert!(e.contains("期望 Ready"), "{e}");
    }

    /// **清单查询失败不致命。**
    ///
    /// 这是 v3 兼容策略的核心落点：老宿主不认识 `HookList`，
    /// 决策部应当照常构造出一个「没有钩子」的宿主，而不是让装配失败。
    #[tokio::test]
    async fn list_failure_degrades_to_empty_instead_of_failing() {
        let t = FakeTransport::new();
        t.push_response(ready_frame());
        t.push_response(PluginFrame::ChatErr(ChatError {
            request_id: "hook-0".into(),
            kind: "unknown_frame".into(),
            message: "我不认识 HookList".into(),
        }));
        t.push_response(PluginFrame::ChatErr(ChatError {
            request_id: "hook-1".into(),
            kind: "unknown_frame".into(),
            message: "我不认识 ToolList".into(),
        }));

        let host = RemoteHookHost::handshake(t)
            .await
            .expect("握手本身应当成功");
        assert!(host.hooks().is_empty(), "清单失败要降级成空表");
        assert!(host.tools().is_empty());
        assert!(!host.has_any(), "空表意味着主流程零额外开销");
    }

    /// 空清单 + 空工具表 = 宿主什么都不提供，分发器不活跃。
    #[tokio::test]
    async fn empty_lists_yield_inactive_host() {
        let (_t, host) = host_with(vec![], vec![]).await;
        assert!(host.hooks().is_empty());
        assert!(host.tools().is_empty());
        assert!(!host.has_any());

        let d = HookDispatcher::new(Arc::new(host));
        assert!(!d.is_active(), "空钩子表 → 分发器不活跃");
        assert!(!d.has(HOOK_ON_TURN_BEGIN));
    }

    /// 钩子清单按 priority 升序（小的先跑）。
    #[tokio::test]
    async fn hook_list_is_sorted_by_priority() {
        let (_t, host) = host_with(
            vec![
                spec(HOOK_ON_TURN_END, 100),
                spec(HOOK_ON_TURN_BEGIN, -10),
                spec(HOOK_ON_LLM_REQUEST, 0),
            ],
            vec![],
        )
        .await;

        let names: Vec<&str> = host.hooks().iter().map(|h| h.hook.as_str()).collect();
        assert_eq!(
            names,
            vec![HOOK_ON_TURN_BEGIN, HOOK_ON_LLM_REQUEST, HOOK_ON_TURN_END],
            "小的先跑"
        );
    }

    /// 宿主报了决策部不认识的钩子名 → 忽略它（不报错）。
    ///
    /// 那是「宿主比决策部新」的正常情况。留在表里会让 `has_any()`
    /// 骗人说有钩子，于是每轮多走一遍空转检查。
    #[tokio::test]
    async fn unknown_hook_names_are_filtered_out() {
        let (_t, host) = host_with(
            vec![spec("on_something_new", 0), spec(HOOK_ON_TURN_BEGIN, 0)],
            vec![],
        )
        .await;

        assert_eq!(host.hooks().len(), 1, "未知钩子要被过滤掉");
        assert_eq!(host.hooks()[0].hook, HOOK_ON_TURN_BEGIN);
        assert!(!host.has_hook("on_something_new"));
    }

    // ===== 三种钩子结果 =====

    /// `Continue`：宿主说「不改」。
    #[tokio::test]
    async fn hook_continue_is_reported() {
        let (t, host) = host_with(vec![spec(HOOK_ON_LLM_REQUEST, 0)], vec![]).await;
        t.push_response(PluginFrame::HookResult(HookResultFrame {
            request_id: "hook-2".into(),
            outcome: HookOutcome::Continue,
        }));

        let out = host
            .call_hook(HOOK_ON_LLM_REQUEST, serde_json::json!({"stage": "decide"}))
            .await
            .expect("应当成功");
        assert_eq!(out, HookOutcome::Continue);
        assert!(out.is_continue());
    }

    /// `Modified`：宿主改了内容，payload 原样带回来。
    #[tokio::test]
    async fn hook_modified_carries_payload() {
        let (t, host) = host_with(vec![spec(HOOK_ON_LLM_REQUEST, 0)], vec![]).await;
        let new_messages = serde_json::json!([
            {"role": "system", "content": "改写后的提示词"},
            {"role": "user", "content": "hi"},
        ]);
        t.push_response(PluginFrame::HookResult(HookResultFrame {
            request_id: "hook-2".into(),
            outcome: HookOutcome::Modified {
                payload: serde_json::json!({ "messages": new_messages }),
            },
        }));

        let out = host
            .call_hook(HOOK_ON_LLM_REQUEST, serde_json::json!({}))
            .await
            .expect("应当成功");
        match out {
            HookOutcome::Modified { payload } => {
                assert_eq!(payload["messages"], new_messages);
            }
            other => panic!("期望 Modified，实际 {other:?}"),
        }
    }

    /// `Blocked`：宿主拦下，原因要能取出来。
    #[tokio::test]
    async fn hook_blocked_carries_reason() {
        let (t, host) = host_with(vec![spec(HOOK_ON_TURN_BEGIN, 0)], vec![]).await;
        t.push_response(PluginFrame::HookResult(HookResultFrame {
            request_id: "hook-2".into(),
            outcome: HookOutcome::Blocked {
                reason: "这条消息被限流了".into(),
                silent: false,
            },
        }));

        let out = host
            .call_hook(HOOK_ON_TURN_BEGIN, serde_json::json!({"user_text": "hi"}))
            .await
            .expect("应当成功");
        assert!(out.is_blocked());
        assert_eq!(out.blocked_reason(), Some("这条消息被限流了"));
    }

    /// 钩子帧带上调用方给的 payload 与钩子名。
    #[tokio::test]
    async fn hook_call_carries_name_and_payload() {
        let (t, host) = host_with(vec![spec(HOOK_ON_LLM_RESPONSE, 0)], vec![]).await;
        t.push_response(PluginFrame::HookResult(HookResultFrame {
            request_id: "hook-2".into(),
            outcome: HookOutcome::Continue,
        }));

        let _ = host
            .call_hook(HOOK_ON_LLM_RESPONSE, serde_json::json!({"text": "原文"}))
            .await
            .unwrap();

        let call = t
            .hook_call(HOOK_ON_LLM_RESPONSE)
            .expect("应当发过 HookCall");
        assert_eq!(call.hook, HOOK_ON_LLM_RESPONSE);
        assert_eq!(call.payload["text"], "原文");
        assert_eq!(call.request_id, "hook-2");
    }

    /// 钩子返回错误帧 → `Err`（是否降级由分发器决定）。
    #[tokio::test]
    async fn hook_error_frame_is_surfaced() {
        let (t, host) = host_with(vec![spec(HOOK_ON_LLM_REQUEST, 0)], vec![]).await;
        t.push_response(PluginFrame::ChatErr(ChatError {
            request_id: "hook-2".into(),
            kind: "panic".into(),
            message: "钩子里崩了".into(),
        }));

        let e = host
            .call_hook(HOOK_ON_LLM_REQUEST, serde_json::json!({}))
            .await
            .unwrap_err()
            .to_string();
        assert!(e.contains("panic"), "{e}");
        assert!(e.contains("钩子里崩了"), "{e}");
    }

    /// 收到意外帧 → 明确报错，别硬解成结果。
    #[tokio::test]
    async fn unexpected_hook_response_is_rejected() {
        let (t, host) = host_with(vec![spec(HOOK_ON_LLM_REQUEST, 0)], vec![]).await;
        t.push_response(PluginFrame::ToolListOk(ToolListResponse {
            request_id: "hook-2".into(),
            tools: vec![],
        }));

        let e = host
            .call_hook(HOOK_ON_LLM_REQUEST, serde_json::json!({}))
            .await
            .unwrap_err()
            .to_string();
        assert!(e.contains("期望钩子结果"), "{e}");
    }

    // ===== 宿主死亡 / 超时 =====

    /// **宿主死后快速失败**（不等超时）。
    #[tokio::test]
    async fn dead_host_fails_fast() {
        let (t, host) = host_with(vec![spec(HOOK_ON_LLM_REQUEST, 0)], vec![]).await;

        t.set_eof();
        for _ in 0..100 {
            if host.is_dead() {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
        assert!(host.is_dead(), "宿主应当被标记为死亡");

        let start = std::time::Instant::now();
        let r = host
            .call_hook(HOOK_ON_LLM_REQUEST, serde_json::json!({}))
            .await;
        let elapsed = start.elapsed();

        assert!(r.is_err());
        assert!(
            elapsed < std::time::Duration::from_secs(2),
            "应当快速失败，实际等了 {elapsed:?}"
        );
        assert!(r.unwrap_err().to_string().contains("已退出"));
    }

    /// 宿主主动发 Bye → 标记死亡。
    #[tokio::test]
    async fn host_bye_marks_dead() {
        let (t, host) = host_with(vec![spec(HOOK_ON_TURN_BEGIN, 0)], vec![]).await;
        t.push_response(PluginFrame::Bye(jarvis_proto::plugin::ByeNotice {
            reason: "我要走了".into(),
        }));

        for _ in 0..100 {
            if host.is_dead() {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
        assert!(host.is_dead(), "收到 Bye 后应当标记死亡");
    }

    /// 死亡标记的共享句柄读到的是**当前状态**，不是快照。
    #[tokio::test]
    async fn death_flag_is_live() {
        let (t, host) = host_with(vec![], vec![]).await;
        let flag = host.death_flag();
        assert!(!flag.load(Ordering::Relaxed), "一开始是活的");

        t.set_eof();
        for _ in 0..100 {
            if flag.load(Ordering::Relaxed) {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
        assert!(flag.load(Ordering::Relaxed), "句柄要能看到后来的死亡");
    }

    /// 请求没人响应 → 超时报错（而不是永远挂着），且撤掉登记。
    #[tokio::test]
    async fn request_times_out_without_response() {
        let (t, host) = host_with(vec![spec(HOOK_ON_LLM_REQUEST, 0)], vec![]).await;
        // 不塞任何响应帧

        let r = host
            .request(std::time::Duration::from_millis(80), |id| {
                PluginFrame::HookCall(HookCallRequest {
                    request_id: id,
                    hook: HOOK_ON_LLM_REQUEST.into(),
                    payload: serde_json::Value::Null,
                })
            })
            .await;

        let e = r.unwrap_err().to_string();
        assert!(e.contains("超时"), "{e}");
        assert!(
            host.pending.lock().await.is_empty(),
            "超时后必须撤掉登记，否则泄漏一个永远不响的通道"
        );
        drop(t);
    }

    // ===== 工具能力位 =====

    /// 工具调用成功 → `ok: true` + 内容。
    #[tokio::test]
    async fn tool_call_returns_content() {
        let (t, host) = host_with(vec![], vec![tool_spec("ping")]).await;
        t.push_response(PluginFrame::ToolResult(ToolResultFrame {
            request_id: "hook-2".into(),
            ok: true,
            content: "pong".into(),
            error: String::new(),
        }));

        let r = host
            .call_tool("ping", serde_json::json!({}))
            .await
            .expect("工具调用应当成功");
        assert!(r.ok);
        assert_eq!(r.content, "pong");
    }

    /// **工具失败是业务结果，不是协议错误** —— 必须返回 `Ok(frame)`。
    ///
    /// 理由：模型要看到「这个工具试过了但没成」，才能换个说法回用户。
    /// 如果这里报 `Err`，上层只能整轮降级，用户什么也不知道。
    #[tokio::test]
    async fn tool_failure_is_a_business_result_not_an_error() {
        let (t, host) = host_with(vec![], vec![tool_spec("ping")]).await;
        t.push_response(PluginFrame::ToolResult(ToolResultFrame {
            request_id: "hook-2".into(),
            ok: false,
            content: String::new(),
            error: "缺少参数 query".into(),
        }));

        let r = host
            .call_tool("ping", serde_json::json!({}))
            .await
            .expect("业务失败不是 Err");
        assert!(!r.ok);
        assert_eq!(r.error, "缺少参数 query");
    }

    /// 工具调用的参数原样传给宿主。
    #[tokio::test]
    async fn tool_call_passes_arguments() {
        let (t, host) = host_with(vec![], vec![tool_spec("search")]).await;
        t.push_response(PluginFrame::ToolResult(ToolResultFrame {
            request_id: "hook-2".into(),
            ok: true,
            content: "ok".into(),
            error: String::new(),
        }));

        let _ = host
            .call_tool("search", serde_json::json!({"query": "会议", "limit": 3}))
            .await
            .unwrap();

        let call = t.tool_call().expect("应当发过 ToolCall");
        assert_eq!(call.tool, "search");
        assert_eq!(call.arguments["query"], "会议");
        assert_eq!(call.arguments["limit"], 3);
    }

    // ===== 平台动作：转发到执行部 =====

    /// **没有执行部时**给出明确原因，而不是静默。
    ///
    /// # 这条守的是什么
    ///
    /// 「宿主发来 PlatformCall，但内核没接执行部」是一个必然发生的部署
    /// 组合（只挂钩子、不配执行部）。此时必须回一帧带原因的 `ok=false` ——
    /// 不回帧的话宿主要挂到超时，报出「等了 30 秒」这种与真实原因无关的错。
    #[tokio::test]
    async fn platform_call_without_executor_reports_clear_error() {
        use crate::plugin::remote_hooks::test_support::{scripted_host, Script};
        let (_t, host) = scripted_host(&[], Script::Always(HookOutcome::Continue)).await;
        assert!(!host.has_executor().await, "默认不该有执行部");

        let out = RemoteHookHost::forward_platform_call(
            Arc::clone(&host.exec),
            jarvis_proto::PlatformCallRequest {
                request_id: "p-1".into(),
                action: "message.send_text".into(),
                session_id: "qq:group:1".into(),
                params: serde_json::json!({"text": "hi"}),
            },
        )
        .await;

        assert!(!out.ok);
        assert_eq!(out.request_id, "p-1", "request_id 必须原样带回");
        assert!(out.error.contains("执行部"), "{}", out.error);
    }

    // ===== HookDispatcher：失败收敛 =====

    /// 不挂宿主时，任何钩子调用都是 `Continue`，且不产生任何帧。
    #[tokio::test]
    async fn dispatcher_off_always_continues() {
        let d = HookDispatcher::off();
        assert!(!d.is_active());
        assert!(!d.has(HOOK_ON_TURN_BEGIN));
        for hook in [
            HOOK_ON_TURN_BEGIN,
            HOOK_ON_LLM_REQUEST,
            HOOK_ON_LLM_RESPONSE,
            HOOK_ON_TURN_END,
        ] {
            assert_eq!(
                d.call(hook, serde_json::json!({})).await,
                HookDecision::Continue
            );
        }
    }

    /// 宿主没声明这个钩子 → `Continue`（不是失败）。
    #[tokio::test]
    async fn dispatcher_unknown_hook_continues() {
        let (t, host) = host_with(vec![spec(HOOK_ON_TURN_BEGIN, 0)], vec![]).await;
        let d = HookDispatcher::new(Arc::new(host));
        let before = t.sent_count();
        assert_eq!(
            d.call(HOOK_ON_LLM_REQUEST, serde_json::json!({})).await,
            HookDecision::Continue
        );
        assert_eq!(t.sent_count(), before, "没声明的钩子不该发帧");
    }

    /// **钩子调用失败 → `Failed`，而不是 `Err`。**
    ///
    /// 这是「钩子失败不拖垮一轮对话」在分发器层的落点。
    #[tokio::test]
    async fn dispatcher_converts_error_to_failed_decision() {
        let (t, host) = host_with(vec![spec(HOOK_ON_LLM_REQUEST, 0)], vec![]).await;
        t.push_response(PluginFrame::ChatErr(ChatError {
            request_id: "hook-2".into(),
            kind: "panic".into(),
            message: "钩子崩了".into(),
        }));

        let d = HookDispatcher::new(Arc::new(host));
        let out = d.call(HOOK_ON_LLM_REQUEST, serde_json::json!({})).await;
        match out {
            HookDecision::Failed(msg) => assert!(msg.contains("panic"), "{msg}"),
            other => panic!("钩子失败应当收敛成 Failed，实际 {other:?}"),
        }
    }

    /// 宿主已死 → `Failed`，且**不发帧**（省掉等超时）。
    #[tokio::test]
    async fn dispatcher_short_circuits_on_dead_host() {
        let (t, host) = host_with(vec![spec(HOOK_ON_LLM_REQUEST, 0)], vec![]).await;
        t.set_eof();
        for _ in 0..100 {
            if host.is_dead() {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
        assert!(host.is_dead());

        let sent_before = t.sent_count();
        let d = HookDispatcher::new(Arc::new(host));

        let start = std::time::Instant::now();
        let out = d.call(HOOK_ON_LLM_REQUEST, serde_json::json!({})).await;
        let elapsed = start.elapsed();

        assert!(
            matches!(out, HookDecision::Failed(_)),
            "死宿主应当收敛成 Failed，实际 {out:?}"
        );
        assert!(
            elapsed < std::time::Duration::from_millis(500),
            "不该等超时，实际 {elapsed:?}"
        );
        assert_eq!(t.sent_count(), sent_before, "死宿主不该再发帧");
    }

    /// 分发器把三种结果原样映射，不改变语义。
    #[tokio::test]
    async fn dispatcher_maps_three_outcomes() {
        let (t, host) = host_with(
            vec![
                spec(HOOK_ON_LLM_REQUEST, 0),
                spec(HOOK_ON_LLM_RESPONSE, 1),
                spec(HOOK_ON_TURN_BEGIN, 2),
            ],
            vec![],
        )
        .await;
        let d = HookDispatcher::new(Arc::new(host));

        // Continue
        t.push_response(PluginFrame::HookResult(HookResultFrame {
            request_id: "hook-2".into(),
            outcome: HookOutcome::Continue,
        }));
        assert_eq!(
            d.call(HOOK_ON_LLM_REQUEST, serde_json::json!({})).await,
            HookDecision::Continue
        );

        // Modified
        t.push_response(PluginFrame::HookResult(HookResultFrame {
            request_id: "hook-3".into(),
            outcome: HookOutcome::Modified {
                payload: serde_json::json!({"text": "新的"}),
            },
        }));
        let out = d.call(HOOK_ON_LLM_RESPONSE, serde_json::json!({})).await;
        assert_eq!(out.modified().unwrap()["text"], "新的");

        // Blocked
        t.push_response(PluginFrame::HookResult(HookResultFrame {
            request_id: "hook-4".into(),
            outcome: HookOutcome::Blocked {
                reason: "不许说".into(),
                silent: false,
            },
        }));
        let out = d.call(HOOK_ON_TURN_BEGIN, serde_json::json!({})).await;
        assert_eq!(out.blocked_reason(), Some("不许说"));
    }

    /// `HookDecision` 的判据要一致。
    #[test]
    fn hook_decision_accessors() {
        assert_eq!(HookDecision::Continue.blocked_reason(), None);
        assert_eq!(HookDecision::Blocked("x".into()).blocked_reason(), Some("x"));
        assert!(HookDecision::Continue.modified().is_none());
        assert_eq!(
            HookDecision::Modified(serde_json::json!({"a": 1}))
                .modified()
                .unwrap()["a"],
            1
        );
        // Failed 既不是拦下也不是改写 —— 它的语义是「当作没挂过」。
        assert_eq!(HookDecision::Failed("崩了".into()).blocked_reason(), None);
    }

    /// **`Silenced` 有原因但不是「给他看的原因」。**
    ///
    /// 这条守的是两个判据不能混：`blocked_reason()` 要能拿到日志用的文本，
    /// 而 `is_silent()` 决定这段文本是否发给用户。若 `Silenced` 的
    /// `blocked_reason()` 返回 `None`，`on_turn_end` 与日志就丢掉信息；
    /// 若它 `is_silent() == false`，原因会被广播出去。
    #[test]
    fn silenced_decision_has_reason_but_is_silent() {
        let d = HookDecision::Silenced("不想理他".into());
        assert_eq!(d.blocked_reason(), Some("不想理他"));
        assert!(d.is_silent());
        assert!(d.modified().is_none());

        // 反过来：Blocked 不是静默
        let b = HookDecision::Blocked("限流".into());
        assert!(!b.is_silent());
    }

    /// **宿主回 `Blocked{silent:true}` 时，分发器必须产出 `Silenced`。**
    ///
    /// 这是「静默拦截」在协议层到编排层的唯一转换点。判错的表现是
    /// `ignore-user` 类插件把「不想理他」这句话发出去了。
    #[tokio::test]
    async fn blocked_silent_maps_to_silenced_decision() {
        let (t, host) = host_with(vec![spec(HOOK_ON_TURN_BEGIN, 0)], vec![]).await;
        t.push_response(PluginFrame::HookResult(HookResultFrame {
            request_id: "hook-2".into(),
            outcome: HookOutcome::Blocked {
                reason: "静默".into(),
                silent: true,
            },
        }));

        let d = HookDispatcher::new(Arc::new(host));
        let out = d.call(HOOK_ON_TURN_BEGIN, serde_json::json!({})).await;
        assert!(out.is_silent(), "silent:true 必须映射成 Silenced，实际 {out:?}");
        assert_eq!(out.blocked_reason(), Some("静默"));
    }

    /// 宿主回 `Blocked{silent:false}` 时仍走老的 `Blocked` 路径。
    #[tokio::test]
    async fn blocked_not_silent_maps_to_blocked_decision() {
        let (t, host) = host_with(vec![spec(HOOK_ON_TURN_BEGIN, 0)], vec![]).await;
        t.push_response(PluginFrame::HookResult(HookResultFrame {
            request_id: "hook-2".into(),
            outcome: HookOutcome::Blocked {
                reason: "限流了".into(),
                silent: false,
            },
        }));

        let d = HookDispatcher::new(Arc::new(host));
        let out = d.call(HOOK_ON_TURN_BEGIN, serde_json::json!({})).await;
        assert!(!out.is_silent());
        assert_eq!(out, HookDecision::Blocked("限流了".into()));
    }

    /// Debug 要能看出「有没有挂、挂几个、活没活」。
    #[tokio::test]
    async fn debug_reports_hook_state() {
        let off = format!("{:?}", HookDispatcher::off());
        assert!(off.contains("off"), "{off}");

        let (_t, host) = host_with(vec![spec(HOOK_ON_TURN_BEGIN, 0)], vec![]).await;
        let on = format!("{:?}", HookDispatcher::new(Arc::new(host)));
        assert!(on.contains("hook-host"), "{on}");
        assert!(on.contains("hooks: 1"), "{on}");

        let host_dbg = {
            let (_t2, h2) = host_with(vec![spec(HOOK_ON_TURN_BEGIN, 0)], vec![]).await;
            format!("{h2:?}")
        };
        assert!(host_dbg.contains("RemoteHookHost"), "{host_dbg}");
        assert!(host_dbg.contains("hooks: 1"), "{host_dbg}");
    }

    // ===== 宿主能力（v5）=====

    /// 一个最小的 `HostAbilities` 假件：认识两个动作，其余报错。
    ///
    /// # 为什么不用真的 `KernelHostAbilities`
    ///
    /// 那个住在 `jarvis` crate 里（装配层），`jarvis-brain` 依赖不到它。
    /// 而且这一组测试要验的是**读循环的分发**（`HostCall` 有没有本地处理、
    /// 结果有没有按 `request_id` 回去），与「谁答的」无关。
    struct StubAbilities {
        /// 记录收到的 (action, params)，断言「参数原样到了实现方」。
        seen: StdMutex<Vec<(String, serde_json::Value)>>,
    }

    impl StubAbilities {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                seen: StdMutex::new(Vec::new()),
            })
        }
        fn seen(&self) -> Vec<(String, serde_json::Value)> {
            self.seen.lock().unwrap().clone()
        }
    }

    #[async_trait::async_trait]
    impl crate::plugin::host_abilities::HostAbilities for StubAbilities {
        async fn call(
            &self,
            action: &str,
            params: &serde_json::Value,
        ) -> crate::plugin::host_abilities::HostAbilityOutcome {
            self.seen
                .lock()
                .unwrap()
                .push((action.to_string(), params.clone()));
            use crate::plugin::host_abilities::HostAbilityOutcome;
            match action {
                "host.list_commands" => HostAbilityOutcome::ok(serde_json::json!({
                    "commands": [{"name": "run_command"}],
                    "count": 1,
                })),
                "host.list_personas" => HostAbilityOutcome::ok(serde_json::json!({
                    "personas": [],
                    "count": 0,
                })),
                "auth.resolve_tier" => {
                    HostAbilityOutcome::failed("Jarvis 没有权限分级系统")
                }
                other => HostAbilityOutcome::failed(format!("不认识 {other}")),
            }
        }

        fn known_actions(&self) -> &'static [&'static str] {
            &["host.list_commands", "host.list_personas", "auth.resolve_tier"]
        }
    }

    /// 造一个接了宿主能力的剧本宿主。
    async fn host_with_abilities(
        abilities: Arc<dyn crate::plugin::host_abilities::HostAbilities>,
    ) -> (
        Arc<crate::plugin::remote_hooks::test_support::ScriptedHost>,
        Arc<RemoteHookHost>,
    ) {
        use crate::plugin::remote_hooks::test_support::{scripted_host, Script};
        let (t, host) = scripted_host(&[], Script::Always(HookOutcome::Continue)).await;
        host.attach_host_abilities(abilities);
        (t, host)
    }

    /// **`HostCall` 在内核本地处理，结果按 `request_id` 回给宿主。**
    ///
    /// 这是 v5 的主链：宿主发 `HostCall` → 读循环 → 实现方 → `HostResult`。
    #[tokio::test]
    async fn host_call_is_handled_locally_and_answered() {
        let stub = StubAbilities::new();
        let (t, host) = host_with_abilities(stub.clone()).await;

        // 宿主侧：发一帧
        t.push_to_recv(PluginFrame::HostCall(jarvis_proto::HostCallRequest {
            request_id: "hc-1".into(),
            action: "host.list_commands".into(),
            params: serde_json::json!({}),
        }));

        // 决策部侧：应当回一帧 HostResult
        let frame = t
            .wait_for(100, |f| matches!(f, PluginFrame::HostResult(_)))
            .await
            .expect("应当收到 HostResult");

        match frame {
            PluginFrame::HostResult(r) => {
                assert_eq!(r.request_id, "hc-1", "request_id 必须原样带回");
                assert!(r.ok, "{}", r.error);
                assert_eq!(r.result["count"], 1);
                assert_eq!(r.result["commands"][0]["name"], "run_command");
            }
            other => panic!("期望 HostResult，实际 {other:?}"),
        }

        // 实现方真的被调到了，且动作名正确
        assert_eq!(stub.seen().len(), 1);
        assert_eq!(stub.seen()[0].0, "host.list_commands");
        // 宿主活着（一帧失败不该把它搞死）
        assert!(!host.is_dead());
    }

    /// 参数原样传到实现方（`auth.resolve_tier` 要读 `user_id`）。
    #[tokio::test]
    async fn host_call_passes_params_through() {
        let stub = StubAbilities::new();
        let (t, _host) = host_with_abilities(stub.clone()).await;

        t.push_to_recv(PluginFrame::HostCall(jarvis_proto::HostCallRequest {
            request_id: "hc-p".into(),
            action: "auth.resolve_tier".into(),
            params: serde_json::json!({"user_id": "10086"}),
        }));

        let _ = t
            .wait_for(100, |f| matches!(f, PluginFrame::HostResult(_)))
            .await
            .expect("应当收到 HostResult");

        let seen = stub.seen();
        assert_eq!(seen[0].0, "auth.resolve_tier");
        assert_eq!(seen[0].1["user_id"], "10086", "参数要原样到实现方");
    }

    /// **实现方报错 → `ok=false` 且原因原样过去**（不能被吞成超时）。
    #[tokio::test]
    async fn host_call_failure_carries_reason() {
        let (t, _host) = host_with_abilities(StubAbilities::new()).await;

        t.push_to_recv(PluginFrame::HostCall(jarvis_proto::HostCallRequest {
            request_id: "hc-f".into(),
            action: "auth.resolve_tier".into(),
            params: serde_json::json!({"user_id": "u"}),
        }));

        let frame = t
            .wait_for(100, |f| matches!(f, PluginFrame::HostResult(_)))
            .await
            .expect("失败也要回帧 —— 不回帧会让宿主等到超时");

        match frame {
            PluginFrame::HostResult(r) => {
                assert!(!r.ok);
                assert!(
                    r.error.contains("没有权限分级系统"),
                    "原因要原样过去: {}",
                    r.error
                );
                assert!(r.result.is_null(), "失败不该带结果");
            }
            other => panic!("期望 HostResult，实际 {other:?}"),
        }
    }

    /// **没有接实现时给明确原因，而不是静默。**
    ///
    /// 「只挂钩子、没接宿主能力」是一个必然发生的部署组合。
    #[tokio::test]
    async fn host_call_without_abilities_reports_clear_error() {
        use crate::plugin::remote_hooks::test_support::{scripted_host, Script};
        let (t, host) = scripted_host(&[], Script::Always(HookOutcome::Continue)).await;
        assert!(!host.has_host_abilities(), "默认不该有实现");

        t.push_to_recv(PluginFrame::HostCall(jarvis_proto::HostCallRequest {
            request_id: "hc-none".into(),
            action: "host.list_commands".into(),
            params: serde_json::Value::Null,
        }));

        let frame = t
            .wait_for(100, |f| matches!(f, PluginFrame::HostResult(_)))
            .await
            .expect("应当收到 HostResult");

        match frame {
            PluginFrame::HostResult(r) => {
                assert!(!r.ok);
                assert_eq!(r.request_id, "hc-none");
                assert!(
                    r.error.contains("attach_host_abilities"),
                    "要指出是装配问题: {}",
                    r.error
                );
            }
            other => panic!("期望 HostResult，实际 {other:?}"),
        }
    }

    /// `attach_host_abilities` 只认第一次（第二次被忽略，不报错、不 panic）。
    #[tokio::test]
    async fn duplicate_attach_keeps_first() {
        let first = StubAbilities::new();
        let (_t, host) = host_with_abilities(first.clone()).await;
        assert!(host.has_host_abilities());

        // 第二次设置不该 panic，也不该换掉已经生效的那份。
        let second = StubAbilities::new();
        host.attach_host_abilities(second.clone());
        assert!(second.seen().is_empty());

        let out = host
            .call_for_test("host.list_commands", serde_json::json!({}))
            .await;
        assert!(out.ok);
        assert_eq!(first.seen().len(), 1, "第一份仍然是生效的实现");
        assert!(second.seen().is_empty());
    }

    /// **`media.download` 在读循环里被分流给执行部**，实现方看不到它。
    ///
    /// 这条守的是「四个动作里只有一个需要执行部」这个分叉：
    /// 如果分流漏了，`media.download` 会走到 `HostAbilities::call` 并得到
    /// 一条「内核不认识这个动作」—— 而它的真实原因是「执行部没接」。
    #[tokio::test]
    async fn media_download_is_routed_to_executor_not_abilities() {
        let stub = StubAbilities::new();
        let (t, _host) = host_with_abilities(stub.clone()).await;

        t.push_to_recv(PluginFrame::HostCall(jarvis_proto::HostCallRequest {
            request_id: "hc-media".into(),
            action: "media.download".into(),
            params: serde_json::json!({"url": "http://x/a.png", "target_path": "a.png"}),
        }));

        let frame = t
            .wait_for(100, |f| matches!(f, PluginFrame::HostResult(_)))
            .await
            .expect("应当收到 HostResult");

        match frame {
            PluginFrame::HostResult(r) => {
                assert!(!r.ok);
                // 没有执行部 —— 那条错误只可能来自 `forward_media_download`
                assert!(
                    r.error.contains("执行部"),
                    "应当报「没有执行部」，而不是「不认识这个动作」: {}",
                    r.error
                );
            }
            other => panic!("期望 HostResult，实际 {other:?}"),
        }
        assert!(
            stub.seen().is_empty(),
            "media.download 不该到达实现方: {:?}",
            stub.seen()
        );
    }

    /// `media.download` 缺参数 → 明确报错，且**不去问执行部**。
    #[tokio::test]
    async fn media_download_validates_params_before_executor() {
        let (t, _host) = host_with_abilities(StubAbilities::new()).await;

        t.push_to_recv(PluginFrame::HostCall(jarvis_proto::HostCallRequest {
            request_id: "hc-media2".into(),
            action: "media.download".into(),
            params: serde_json::json!({"url": "http://x/a.png"}),
        }));

        let frame = t
            .wait_for(100, |f| matches!(f, PluginFrame::HostResult(_)))
            .await
            .expect("应当收到 HostResult");

        match frame {
            PluginFrame::HostResult(r) => {
                assert!(!r.ok);
                assert!(r.error.contains("target_path"), "{}", r.error);
            }
            other => panic!("期望 HostResult，实际 {other:?}"),
        }
    }
}
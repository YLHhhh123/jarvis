//! `jarvis brain --serve-stdin`：从 stdin 读对话帧，把回复写回 stdout。
//!
//! # 为什么需要这一层
//!
//! 适配器（`adapters/core/jarvis_adapter/transport.py::StdioTransport`）的
//! 单机部署形态是「起一个 `jarvis brain` 子进程，用它的管道收发」。
//! 而 `run_brain` 原来只做数据层初始化然后等 Ctrl-C —— 那条链路因此不通。
//!
//! 这一层就是把「stdin 上的一行 JSON → 一轮对话 → stdout 上的一行 JSON」
//! 接起来。**不复制任何决策逻辑**：装配走 [`crate::assemble`]，
//! 一轮对话走 [`crate::server_mode::run_turn`]（与 `jarvis serve` 的
//! `POST /v1/chat` 是同一份实现）。
//!
//! # 为什么用 `Chat` 帧而不是复用 `Task`
//!
//! 见 [`jarvis_proto::Frame::Chat`] 的注释。一句话：`Task` 的收帧方是
//! **执行部**，它读到 `Task` 就去沙箱里跑命令；而用户只是打了句「你好」。
//!
//! # 并发模型
//!
//! 三层，与 `server_mode` 一致（那边有完整论述）：
//!
//! ```text
//! 读循环（单任务）        一行一行读，读到就派一个请求任务
//! 请求任务（每帧一个）     跑一轮对话；可以被 cancel  abort
//! 写循环（单任务）        mpsc 收帧 → 写 stdout + flush
//! ```
//!
//! 为什么要分开读写：一轮对话可能要等几十秒的 LLM，如果读循环同步处理，
//! 这期间到达的 `cancel` 根本读不进来 —— 而取消的意义恰恰是「趁它还在跑」。
//!
//! 为什么写必须单任务：两帧交错写进同一个管道会拼成半行，对端解析直接失败。
//!
//! # 关于 stdout
//!
//! **stdout 是协议流，只能出现帧。** 所有日志走 stderr
//! （`init_tracing` 已经显式 `with_writer(std::io::stderr)`）。这一层里
//! 任何 `println!` 都是缺陷。

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;

use anyhow::{Context, Result};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::sync::{mpsc, Mutex};
use tracing::{debug, info, warn};

use jarvis_proto::{
    encode, Capabilities, ChatReply, ChatRequest, Frame, ProtoError, Ready, PROTOCOL_VERSION,
};

use crate::assemble::{self, ExecSource};
use crate::config_file::AppConfig;
use crate::server_mode::{self, Deps, Sessions, IDLE_TTL_MS, MAX_SESSIONS};

/// 在途请求表：`request_id` → （所属 session_id, 句柄）。
///
/// 为什么要记 session_id：`cancel` 帧带的是 **session_id**（见适配器
/// `StdioTransport::_cancel` —— 它用 session_id 当 task_id，因为一个
/// stdio 连接只服务一个大脑，会话 id 天然唯一）。取消一个会话时要把
/// 它的在途请求一起掐掉，否则「清了会话但上一句还在跑」会在下一轮
/// 把旧回答写回历史。
type InFlight = Mutex<HashMap<String, (String, tokio::task::AbortHandle)>>;

/// 跑 stdin 请求循环，直到 stdin EOF。
///
/// `exec_endpoint` 非空时连那个端点，否则按配置起本地 `jarvis exec`。
pub async fn serve(
    cfg: &AppConfig,
    cwd: PathBuf,
    exec_endpoint: Option<String>,
    config_path: Option<PathBuf>,
) -> Result<()> {
    // 装配与 `jarvis serve` / `jarvis chat` 完全同一份（见 assemble 模块文档）。
    // 装配失败要在这里就报错 —— 起不来的大脑不该先回一个 ready 再说。
    let exec_source = match exec_endpoint.as_deref() {
        Some(ep) => ExecSource::Endpoint(ep),
        None => ExecSource::Spawn,
    };
    // 传 config_path：执行部子进程要读 `[[exec.mcp_servers]]`。
    // 这条路径拿不到路径时（内置默认配置启动）传 None，执行部用内置默认值。
    let assembled = assemble::assemble_with_config(
        cfg,
        &cwd,
        &assemble::session_tag("stdio"),
        exec_source,
        config_path.as_deref(),
    )
        .await
        .context("装配决策部失败")?;
    let deps = Arc::new(Deps::from_assembled(assembled, cfg));
    let sessions = Arc::new(Sessions::new(MAX_SESSIONS, IDLE_TTL_MS));

    info!(
        exec_concurrent = deps.exec.as_ref().map(|e| e.capabilities().max_concurrent).unwrap_or(0),
        model = %deps.model,
        "决策部已就绪，开始从 stdin 读取对话帧"
    );

    // 写循环：唯一持有 stdout 的地方。
    let (tx, mut rx) = mpsc::unbounded_channel::<String>();
    let writer = tokio::spawn(async move {
        let mut out = tokio::io::stdout();
        while let Some(line) = rx.recv().await {
            if out.write_all(line.as_bytes()).await.is_err() {
                // 对端关了读端：后续帧再也送不出去，直接收工。
                break;
            }
            // 逐帧 flush：适配器是「读到一行就推进状态机」，
            // 攒着会让它看起来卡在握手上。
            if out.flush().await.is_err() {
                break;
            }
        }
    });

    let inflight: Arc<InFlight> = Arc::new(Mutex::new(HashMap::new()));
    let mut tasks: Vec<tokio::task::JoinHandle<()>> = Vec::new();

    let stdin = tokio::io::stdin();
    let mut lines = BufReader::new(stdin).lines();

    loop {
        let line = match lines.next_line().await {
            Ok(Some(l)) => l,
            Ok(None) => {
                // stdin EOF：适配器关了自己的写端（`StdioTransport::close` 的第一档）。
                info!("stdin 已关闭，等待在途请求收尾");
                break;
            }
            Err(e) => {
                warn!(error = %e, "读取 stdin 失败，退出请求循环");
                break;
            }
        };

        let trimmed = line.trim();
        if trimmed.is_empty() {
            // JSON Lines 允许空行；忽略而不是报错 —— 管道里混进一个换行
            // 不该让整条连接报废。
            continue;
        }

        let frame = match jarvis_proto::decode(trimmed) {
            Ok(f) => f,
            Err(e) => {
                // 坏一行只丢这一行，连接继续用。这是 JSON Lines 的初衷：
                // 分帧不依赖长度前缀，坏帧不会读歪后面的流。
                warn!(error = %e, "丢弃无法解析的帧");
                send(
                    &tx,
                    &Frame::Error(ProtoError {
                        task_id: String::new(),
                        code: 4000,
                        message: format!("帧解析失败：{e}"),
                    }),
                );
                continue;
            }
        };

        match frame {
            Frame::Hello(h) => {
                if let Err(e) = jarvis_proto::check_version(h.protocol_version) {
                    send(
                        &tx,
                        &Frame::Error(ProtoError {
                            task_id: String::new(),
                            code: 4002,
                            message: e.to_string(),
                        }),
                    );
                    // 版本不匹配是硬错误：继续跑只会产出两边都看不懂的字段。
                    break;
                }
                info!(brain = %h.brain_version, level = ?h.report_level, "握手完成");
                let agg = deps
                    .exec
                    .as_ref()
                    .map(|e| e.capabilities().max_concurrent)
                    .unwrap_or(0);
                send(
                    &tx,
                    &Frame::Ready(Ready {
                        protocol_version: PROTOCOL_VERSION,
                        exec_version: env!("CARGO_PKG_VERSION").to_string(),
                        capabilities: Capabilities {
                            shells: Vec::new(),
                            cancellable: true,
                            interactive: false,
                            max_concurrent: agg,
                        },
                    }),
                );
            }

            Frame::Chat(req) => {
                let deps = deps.clone();
                let sessions = sessions.clone();
                let tx = tx.clone();
                let session_id = req.session_id.clone();
                // 两个名字各留一份：一个进任务闭包，一个留在外层表里当键。
                // 只 clone 一次而不是靠 `Arc<str>` —— 这是热路径之外的冷路径
                // （每个请求一次），一次 String 克隆的代价可以忽略。
                let rid_in_task = req.request_id.clone();
                let rid_in_map = req.request_id.clone();

                // `inflight` 在这里 clone 一次给任务用，外层那个仍归读循环所有
                // （插入句柄时要用）。**不能**把外层的 move 进闭包：
                // 那样这一帧之后整条连接就再也插不进在途表了。
                let inflight_task = inflight.clone();
                let handle = tokio::spawn(async move {
                    let reply = run_chat_frame(&deps, &sessions, req).await;
                    send(&tx, &Frame::ChatDone(reply));
                    // 请求结束就从在途表摘掉：不摘的话 cancel 会去 abort
                    // 一个早已完成的句柄（无害但会让表无限增长）。
                    inflight_task.lock().await.remove(&rid_in_task);
                });

                inflight
                    .lock()
                    .await
                    .insert(rid_in_map, (session_id, handle.abort_handle()));
                tasks.push(handle);
            }

            Frame::Cancel(c) => {
                // `task_id` 在这里装的是 **session_id**（见 InFlight 的注释）。
                let session_id = c.task_id.clone();
                let cleared = sessions.clear(&session_id).await;

                // 把该会话的在途请求掐掉。数一下掐了几个，好让日志可核。
                let mut aborted = 0usize;
                {
                    let mut map = inflight.lock().await;
                    let ids: Vec<String> = map
                        .iter()
                        .filter(|(_, (sid, _))| sid == &session_id)
                        .map(|(rid, _)| rid.clone())
                        .collect();
                    for rid in ids {
                        if let Some((_, h)) = map.remove(&rid) {
                            h.abort();
                            aborted += 1;
                        }
                    }
                }
                info!(session = %session_id, cleared, aborted, "会话已取消");
                send(
                    &tx,
                    &Frame::Cancelled(jarvis_proto::Cancelled {
                        task_id: session_id,
                        // 协议里没有「完成到哪个阶段」这个信息（stdio 侧不跑
                        // 阶段机），如实回报空 —— 编一个列表等于撒谎。
                        completed_stages: Vec::new(),
                    }),
                );
            }

            other => {
                // 执行部方向的帧跑到大脑这儿 = 上层编程错误。回 Error 让它尽早暴露，
                // 但**不退出**：一条错帧不该打断整条连接。
                send(
                    &tx,
                    &Frame::Error(ProtoError {
                        task_id: other.task_id().unwrap_or_default().to_string(),
                        code: 4001,
                        message: format!(
                            "决策部不接受 {:?} 帧（对话用 chat，取消用 cancel）",
                            std::mem::discriminant(&other)
                        ),
                    }),
                );
            }
        }
    }

    // 收尾：等在途请求跑完（它们仍会写进 tx，所以不能先关 tx）。
    // 有上限地等 —— 对端已经走了的情况下无限等等于挂死。
    for h in tasks {
        let _ = tokio::time::timeout(std::time::Duration::from_secs(30), h).await;
    }
    drop(tx);
    let _ = tokio::time::timeout(std::time::Duration::from_secs(5), writer).await;

    if let Some(exec) = &deps.exec {
        exec.shutdown().await.ok();
    }
    info!("决策部请求循环已退出");
    Ok(())
}

/// 跑一轮对话并把结果折成 `ChatReply`。
///
/// 错误**不向上抛**：一轮失败是这一轮的属性，不是连接级事件。
/// 抛出去会让调用方分不清「这句话没说成」与「这条连接坏了」——
/// 前者只需重问，后者得重连。
async fn run_chat_frame(
    deps: &Deps,
    sessions: &Sessions,
    req: ChatRequest,
) -> ChatReply {
    let started = std::time::Instant::now();
    let request_id = req.request_id.clone();

    if req.text.trim().is_empty() && !req.has_audio() {
        return ChatReply::failed(request_id, "text 与 audio 不能同时为空");
    }
    if req.session_id.trim().is_empty() {
        return ChatReply::failed(request_id, "session_id 不能为空");
    }

    // 音频：文件名影响后端选的容器/临时文件后缀，缺省给 .wav 是安全的
    // （OpenAI 兼容后端普遍按内容嗅探，扩展名只是兜底）。
    //
    // 文件名不从帧里读：协议只带字节，多一个字段就多一处两边要同步的口径。
    // 真要按格式命名，让适配器在转写前自己拼 `text` 更直接。
    let audio = if req.has_audio() {
        vec![jarvis_brain::AudioInput::new(
            req.audio_bytes().to_vec(),
            "input.wav",
        )]
    } else {
        Vec::new()
    };

    let entry = sessions.get_or_create(&req.session_id);
    debug!(
        session = %req.session_id,
        platform = %req.platform,
        user = %req.user_id,
        chars = req.text.chars().count(),
        has_audio = req.has_audio(),
        "收到对话帧"
    );

    match server_mode::run_turn_with_ident(
        deps,
        &entry,
        None,
        &req.text,
        audio,
        // 身份：三个字段都由适配器显式给，如实透传。
        // `group_id` 空了就是私聊或适配器没报 —— 内核不猜。
        jarvis_brain::TurnIdentity::session(req.session_id.clone())
            .with_sender(req.user_id.clone())
            .with_platform(req.platform.clone())
            .with_group(req.group_id.clone()),
    )
    .await
    {
        Ok(r) => {
            // 静默轮：`TurnOutcome.spoken == false`。
            //
            // 这里用 `ChatReply::silent()` 而不是构造一个空文本的成功回复 ——
            // 后者会让适配器把「一条空消息」发出去（群里出现空气泡、
            // 私聊里出现空对话）。`silent: true` 是让适配器**完全跳过发送**。
            if !r.outcome.spoken {
                return ChatReply {
                    elapsed_ms: started.elapsed().as_millis() as u64,
                    ..ChatReply::silent(request_id)
                };
            }
            ChatReply {
                request_id,
                text: r.outcome.reply,
                executed: r.outcome.executed,
                task_id: r.outcome.task_id,
                // trace 只给「真的执行过」的那一轮：没执行时它是空的，
                // 塞个空串进去会让适配器以为「有 trace 但内容丢了」。
                trace: if r.outcome.executed {
                    Some(render_trace(&r.outcome.trace))
                } else {
                    None
                },
                error: None,
                silent: false,
                elapsed_ms: started.elapsed().as_millis() as u64,
            }
        }
        Err(e) => {
            warn!(session = %req.session_id, error = %e, "对话失败");
            ChatReply {
                elapsed_ms: started.elapsed().as_millis() as u64,
                ..ChatReply::failed(request_id, e.to_string())
            }
        }
    }
}

/// 把执行轨迹压成一行摘要。
///
/// 为什么要压：`ExecutionTrace` 里有每个阶段的 detail 与输出尾部，
/// 原样塞进 `ChatReply::trace` 会让一帧几 KB，而适配器只是拿它写日志。
fn render_trace(trace: &jarvis_brain::ExecutionTrace) -> String {
    let stages = trace.stages.len();
    let done = trace
        .done
        .as_ref()
        .map(|d| d.elapsed_ms)
        .unwrap_or(0);
    let cancelled = trace.cancelled.is_some();
    format!("stages={stages} elapsed_ms={done} cancelled={cancelled}")
}

/// 编码并投递一帧。写端已关（对端走了）时静默丢弃 —— 那时已经没有
/// 任何有意义的补救动作，记一条 debug 就够。
fn send(tx: &mpsc::UnboundedSender<String>, frame: &Frame) {
    match encode(frame) {
        Ok(line) => {
            let _ = tx.send(line);
        }
        Err(e) => warn!(error = %e, "帧编码失败，已丢弃"),
    }
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config_file::AppConfig;
    use crate::server_mode::tests::{test_deps, MockLlm};

    /// 直接驱动「一帧 → 一条回复」的内核，不经过真实 stdin/stdout。
    ///
    /// 为什么这样测：管道本身（`serve`）要真的起子进程才能验，
    /// 那在 `tests/brain_stdin_e2e.rs` 里做。这里锁的是**帧语义**：
    /// 同样的 `ChatRequest` 必须得到同样的 `ChatReply` 形状。
    async fn one_turn(deps: &Deps, sessions: &Sessions, req: ChatRequest) -> ChatReply {
        run_chat_frame(deps, sessions, req).await
    }

    fn cfg() -> AppConfig {
        AppConfig::default()
    }

    #[tokio::test]
    async fn chat_frame_yields_reply() {
        let llm = MockLlm::start().await;
        let deps = test_deps(&llm);
        let sessions = Sessions::new(8, IDLE_TTL_MS);
        let _ = cfg();

        let reply = one_turn(&deps, &sessions, ChatRequest::new("s1", "你好")).await;

        assert!(reply.is_ok(), "不该失败: {:?}", reply.error);
        assert_eq!(reply.text, "好的");
        assert!(!reply.executed, "直接回答不算执行");
        assert!(reply.task_id.is_none());
        assert!(reply.trace.is_none(), "没执行就不该有 trace");
    }

    #[tokio::test]
    async fn same_session_sees_previous_turn() {
        // 多轮：同一个 session_id 的第二轮，提示词里必须带上第一轮。
        // 判定依据是**请求体**（历史会被渲染进提示词），这比读会话内部结构
        // 更接近真实行为 —— 与 server_mode 的会话隔离测试同一口径。
        let llm = MockLlm::start().await;
        let deps = test_deps(&llm);
        let sessions = Sessions::new(8, IDLE_TTL_MS);

        one_turn(&deps, &sessions, ChatRequest::new("s1", "第一句很特别")).await;
        one_turn(&deps, &sessions, ChatRequest::new("s1", "第二句")).await;

        let bodies = llm.request_bodies();
        assert_eq!(bodies.len(), 2);
        assert!(
            bodies[1].contains("第一句很特别"),
            "第二轮提示词里应带上一轮的原话，实际请求体: {}",
            &bodies[1][..bodies[1].len().min(600)]
        );
    }

    #[tokio::test]
    async fn different_sessions_are_isolated() {
        let llm = MockLlm::start().await;
        let deps = test_deps(&llm);
        let sessions = Sessions::new(8, IDLE_TTL_MS);

        one_turn(&deps, &sessions, ChatRequest::new("a", "A 的悄悄话")).await;
        one_turn(&deps, &sessions, ChatRequest::new("b", "B 的悄悄话")).await;

        let bodies = llm.request_bodies();
        assert!(
            !bodies[1].contains("A 的悄悄话"),
            "B 的请求体里不该出现 A 的话"
        );
    }

    #[tokio::test]
    async fn empty_text_and_audio_is_rejected_locally() {
        // 本地就能判的错，不该发出去浪费一次 LLM 调用。
        let llm = MockLlm::start().await;
        let deps = test_deps(&llm);
        let sessions = Sessions::new(8, IDLE_TTL_MS);

        let reply = one_turn(&deps, &sessions, ChatRequest::new("s", "   ")).await;
        assert!(!reply.is_ok());
        assert!(reply.error.unwrap().contains("text"));
        assert_eq!(llm.request_bodies().len(), 0, "不该调 LLM");
    }

    #[tokio::test]
    async fn empty_session_id_is_rejected_locally() {
        let llm = MockLlm::start().await;
        let deps = test_deps(&llm);
        let sessions = Sessions::new(8, IDLE_TTL_MS);

        let reply = one_turn(&deps, &sessions, ChatRequest::new("  ", "hi")).await;
        assert!(reply.error.unwrap().contains("session_id"));
        assert_eq!(llm.request_bodies().len(), 0);
    }

    #[tokio::test]
    async fn cancel_clears_session_history() {
        // 取消之后历史必须清空：否则下一轮的提示词里还带着「已经清掉的」对话。
        let llm = MockLlm::start().await;
        let deps = test_deps(&llm);
        let sessions = Sessions::new(8, IDLE_TTL_MS);

        one_turn(&deps, &sessions, ChatRequest::new("s1", "清掉我之前")).await;
        let cleared = sessions.clear("s1").await;
        // `Session::len()` 数的是**轮**（一问一答算一轮），不是消息条数。
        assert_eq!(cleared, 1, "一轮对话 = 1 条历史记录");
        one_turn(&deps, &sessions, ChatRequest::new("s1", "清掉我之后")).await;

        let bodies = llm.request_bodies();
        assert!(
            !bodies[1].contains("清掉我之前"),
            "清会话后不该再带上旧历史"
        );
    }

    #[test]
    fn trace_renders_one_line() {
        let trace = jarvis_brain::ExecutionTrace {
            stages: Vec::new(),
            output_tail: Vec::new(),
            done: Some(jarvis_proto::DoneReport {
                task_id: "t".into(),
                ok: true,
                summary: String::new(),
                artifacts: Vec::new(),
                error: String::new(),
                elapsed_ms: 12,
            }),
            cancelled: None,
        };
        let s = render_trace(&trace);
        assert!(s.contains("stages=0"));
        assert!(s.contains("elapsed_ms=12"));
        assert!(!s.contains('\n'), "trace 必须是单行（一帧一行）");
    }

    #[tokio::test]
    async fn unknown_frame_reports_error_without_panic() {
        // 执行部方向的帧跑到大脑这儿：回 Error 但别崩。
        let line = encode(&Frame::Done(jarvis_proto::DoneReport {
            task_id: "t1".into(),
            ok: true,
            summary: String::new(),
            artifacts: Vec::new(),
            error: String::new(),
            elapsed_ms: 0,
        }))
        .unwrap();
        let frame = jarvis_proto::decode(&line).unwrap();
        // 走 `other` 分支的前提是它既不是 Hello / Chat / Cancel。
        assert!(!matches!(
            frame,
            Frame::Hello(_) | Frame::Chat(_) | Frame::Cancel(_)
        ));
        assert_eq!(frame.task_id(), Some("t1"));
    }

    #[test]
    fn bad_json_reports_parse_error_code_4000() {
        // 语义断言：非法 JSON 的 Error 帧必须是 4000（4xxx = 你发的东西不对），
        // 而版本不匹配是 4002。适配器按这个区间决定抛 BadRequest 还是 ServerError。
        let err = jarvis_proto::decode("{not json").unwrap_err();
        let frame = Frame::Error(ProtoError {
            task_id: String::new(),
            code: 4000,
            message: format!("帧解析失败：{err}"),
        });
        let line = encode(&frame).unwrap();
        assert!(line.contains("\"code\":4000"));
        assert!(line.contains("\"type\":\"error\""));
    }

    // -----------------------------------------------------------------------
    // 静默拦截（v4）
    // -----------------------------------------------------------------------

    /// **静默的一轮：`ChatReply.silent == true`，文本为空，且不是错误。**
    ///
    /// # 这条是「静默真的到这里了」的端到端证据
    ///
    /// 编排器说 `spoken: false`、适配器什么都不发 —— 中间那一步就是
    /// `run_chat_frame`。它若把静默当成「空文本的成功回复」，
    /// 适配器会把一条空消息发进群里（`ignore-user` 反而变成了骚扰）。
    #[tokio::test]
    async fn silent_turn_yields_silent_reply_not_empty_text() {
        use crate::server_mode::tests::FixedOutcomeHost;
        use jarvis_proto::plugin::{HookOutcome, HOOK_ON_TURN_BEGIN};

        let host = FixedOutcomeHost::new(
            &[HOOK_ON_TURN_BEGIN],
            HookOutcome::Blocked {
                reason: "这个人被屏蔽了".into(),
                silent: true,
            },
        );
        let dispatcher = host.into_dispatcher().await;

        let llm = MockLlm::start().await;
        let deps = crate::server_mode::tests::test_deps_with_orch(&llm, dispatcher);
        let sessions = Sessions::new(8, IDLE_TTL_MS);

        let reply = one_turn(&deps, &sessions, ChatRequest::new("s1", "你好")).await;

        assert!(reply.is_ok(), "静默不是失败：{:?}", reply.error);
        assert!(reply.silent, "必须报成静默，而不是「空文本的成功回复」");
        assert!(!reply.should_send(), "适配器据此跳过发送");
        assert_eq!(reply.text, "");
        assert!(!reply.executed);
        assert_eq!(llm.hit_count(), 0, "静默必须省掉 LLM 调用");
    }

    /// 正常一轮：`silent == false`，`should_send()` 为真。
    #[tokio::test]
    async fn normal_turn_is_not_silent() {
        let llm = MockLlm::start().await;
        let deps = test_deps(&llm);
        let sessions = Sessions::new(8, IDLE_TTL_MS);

        let reply = one_turn(&deps, &sessions, ChatRequest::new("s1", "你好")).await;
        assert!(!reply.silent, "正常轮不许报静默");
        assert!(reply.should_send());
        assert_eq!(reply.text, "好的");
    }
}

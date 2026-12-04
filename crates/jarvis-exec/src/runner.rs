//! 命令执行器：一次执行 = 一串可观测的阶段。
//!
//! **本模块的核心契约**：无论成功、失败、超时还是被取消，
//! `Accept → Run → Verify → Done` 这四步都要「有记录、有状态」。
//!
//! 为什么这不是「多此一举的日志」：
//! 决策部要把进度展示给用户。如果超时只抛一个 `Err(Timeout)`，
//! 用户看到的就是「卡了 5 分钟后一片空白」——既不知道跑到哪，
//! 也不知道是启动失败还是跑了一半。阶段是唯一能回答这三个问题的东西。
//!
//! 实现上的三个坑（都在下面代码里被显式处理）：
//! 1. **并发读 stdout/stderr**。单线程先读完 stdout 再读 stderr，
//!    一旦子进程往 stderr 写满 64KB 管道缓冲就会互相等死。
//! 2. **kill 之后必须 wait**。只 kill 不 reap，Unix 上留僵尸、Windows 上留句柄。
//! 3. **截断要留头尾**。命令的关键信息（错误原因）常在尾部，
//!    只留开头等于把最有用的部分扔掉。

use crate::error::{ExecError, Result};
use crate::process::CancelToken;
use crate::sandbox::Sandbox;
use jarvis_proto::{StageStatus, TaskStage};
use std::process::Stdio;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::io::AsyncReadExt;

// ---------------------------------------------------------------------------
// 结果与阶段
// ---------------------------------------------------------------------------

/// 单个阶段的快照。这是能直接转成 `Frame::Stage` 的最小单位。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StageRecord {
    pub stage: TaskStage,
    pub status: StageStatus,
    pub detail: String,
    pub elapsed_ms: u64,
}

impl StageRecord {
    pub fn new(stage: TaskStage, status: StageStatus, detail: impl Into<String>) -> Self {
        Self {
            stage,
            status,
            detail: detail.into(),
            elapsed_ms: 0,
        }
    }

    pub fn with_elapsed(mut self, ms: u64) -> Self {
        self.elapsed_ms = ms;
        self
    }

    /// 渲染成用户能读的一行，例如 `✓ 执行 · 完成（1234ms）`。
    pub fn render(&self) -> String {
        format!(
            "{} {} · {}（{}ms）{}",
            self.status.symbol(),
            self.stage.label(),
            self.status.label(),
            self.elapsed_ms,
            if self.detail.is_empty() {
                String::new()
            } else {
                format!(" — {}", self.detail)
            }
        )
    }
}

/// 一次执行的全部产出。
#[derive(Debug, Clone)]
pub struct ExecResult {
    /// 只有「进程正常退出且退出码为 0」才为 true。超时 / 取消 / 被杀都是 false。
    pub ok: bool,
    pub exit_code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
    /// 阶段序列。**永不为空**：最差情况也有 Accept + Done。
    pub stages: Vec<StageRecord>,
    pub elapsed_ms: u64,
    /// 任一输出流发生过截断。
    pub truncated: bool,
}

impl ExecResult {
    /// 供上层在「执行部自身故障」时构造一个可展示的失败结果。
    pub fn failure(note: impl Into<String>) -> Self {
        let note = note.into();
        Self {
            ok: false,
            exit_code: None,
            stdout: String::new(),
            stderr: note.clone(),
            stages: vec![
                StageRecord::new(TaskStage::Accept, StageStatus::Failed, "执行部未能进入执行阶段"),
                StageRecord::new(TaskStage::Done, StageStatus::Failed, note),
            ],
            elapsed_ms: 0,
            truncated: false,
        }
    }

    /// 在已有结果上追加一条内部错误说明（不改阶段，只补 stderr）。
    pub fn with_error_note(mut self, note: impl Into<String>) -> Self {
        let note = note.into();
        if self.stderr.is_empty() {
            self.stderr = note;
        } else {
            self.stderr.push('\n');
            self.stderr.push_str(&note);
        }
        self
    }

    /// 一次执行的「一行摘要」，写进 `DoneReport.summary`。
    pub fn summary_line(&self) -> String {
        let code = match self.exit_code {
            Some(c) => format!("退出码 {c}"),
            None => "无退出码".to_string(),
        };
        format!(
            "{} · {} · {} 阶段 · {}ms{}",
            if self.ok { "成功" } else { "失败" },
            code,
            self.stages.len(),
            self.elapsed_ms,
            if self.truncated { " · 输出已截断" } else { "" }
        )
    }

    /// 已终态的阶段名（用于 `Cancelled.completed_stages`）。
    pub fn completed_stage_names(&self) -> Vec<String> {
        self.stages
            .iter()
            .filter(|s| s.status.is_terminal())
            .map(|s| s.stage.as_str().to_string())
            .collect()
    }
}

// ---------------------------------------------------------------------------
// 回调
// ---------------------------------------------------------------------------

/// 阶段消费端。`ProcessTable` 与 `ExecServer` 都用它拿到「实时」进度。
///
/// 为什么是 trait 而不是裸闭包：`serve` 需要持有一个**可克隆**的 sink，
/// 让每个后台任务各拿一份；闭包做不到 `Arc<dyn ...>` 语义上的统一。
pub trait StageSink: Send + Sync + 'static {
    /// 阶段变化。实现方必须快速返回 —— 它跑在子进程监控的热路径上。
    fn on_stage(&self, rec: StageRecord);
    /// 任务结束（成功 / 失败 / 超时 / 取消都调用一次，且只调用一次）。
    fn finish(&self, task_id: &str, result: ExecResult);
}

/// 丢弃一切的 sink，用于测试与「只要结果不要进度」的调用方。
#[derive(Debug, Default, Clone, Copy)]
pub struct NullSink;

impl StageSink for NullSink {
    fn on_stage(&self, _rec: StageRecord) {}
    fn finish(&self, _task_id: &str, _result: ExecResult) {}
}

// ---------------------------------------------------------------------------
// 执行选项
// ---------------------------------------------------------------------------

/// 执行参数。`Runner::run` 是它的简化版；需要取消 / 回填 pid 时用 `run_with`。
pub struct RunOptions<'a> {
    pub cancel: Option<CancelToken>,
    /// 子进程一起来就把 pid 写进这个槽，供 `ProcessTable` 与取消路径读。
    pub pid_slot: Option<Arc<AtomicU32>>,
    pub on_stage: &'a (dyn Fn(StageRecord) + Send + Sync),
}

// RunOptions 持有闭包引用，闭包没有 Debug；手写一个只描述「有没有设」的实现。
impl std::fmt::Debug for RunOptions<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("RunOptions")
            .field("cancel", &self.cancel.is_some())
            .field("pid_slot", &self.pid_slot.is_some())
            .finish_non_exhaustive()
    }
}

// ---------------------------------------------------------------------------
// 执行器
// ---------------------------------------------------------------------------

pub struct Runner {
    sandbox: Sandbox,
}

// Runner 只持有 Sandbox（Sandbox 是 Clone），所以可以派生一个换超时的副本。
impl Clone for Runner {
    fn clone(&self) -> Self {
        Self {
            sandbox: self.sandbox.clone(),
        }
    }
}

// 手写 Debug 而不是 derive：Sandbox 里有 HashMap，直接打印会把整份环境变量
// （虽然是过滤过的）刷进日志。只暴露真正有诊断价值的字段。
impl std::fmt::Debug for Runner {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Runner")
            .field("cwd", &self.sandbox.cwd)
            .field("timeout", &self.sandbox.timeout)
            .field("max_output_bytes", &self.sandbox.max_output_bytes)
            .field("allowed_commands", &self.sandbox.allowed_commands)
            .finish_non_exhaustive()
    }
}

impl Runner {
    /// 构造时立刻校验沙箱 —— 坏配置要在装配阶段就炸，而不是在第一条命令上。
    pub fn new(sandbox: Sandbox) -> Result<Self> {
        sandbox.validate()?;
        Ok(Self { sandbox })
    }

    pub fn sandbox(&self) -> &Sandbox {
        &self.sandbox
    }

    /// 派生一个只改了超时的 Runner。
    ///
    /// 为什么需要它：`--timeout` 给的是全局默认值，而每个任务可以带自己的
    /// `deadline_seconds`。决策部下发的超时必须生效，否则「这个任务只准跑 60 秒」
    /// 会被全局的 1800 秒盖掉 —— 实测踩过，任务跑了远超预期的时间。
    ///
    /// 取两者较小值：任务的 deadline 不能延长全局上限
    /// （那会让一个任务绕过运维设的硬顶）。
    pub fn with_task_timeout(&self, secs: u64) -> Self {
        let mut sb = self.sandbox.clone();
        if secs > 0 {
            let task_limit = Duration::from_secs(secs);
            if task_limit < sb.timeout {
                sb.timeout = task_limit;
            }
        }
        Self { sandbox: sb }
    }

    /// 执行命令，逐阶段回调。
    pub async fn run(
        &self,
        program: &str,
        args: &[String],
        on_stage: impl Fn(StageRecord) + Send + Sync,
    ) -> Result<ExecResult> {
        self.run_with(
            program,
            args,
            RunOptions {
                cancel: None,
                pid_slot: None,
                on_stage: &on_stage,
            },
        )
        .await
    }

    /// 完整版：支持取消令牌、pid 回填、阶段回调。
    pub async fn run_with(
        &self,
        program: &str,
        args: &[String],
        opts: RunOptions<'_>,
    ) -> Result<ExecResult> {
        let started = Instant::now();
        let mut stages: Vec<StageRecord> = Vec::with_capacity(4);
        let emit = |stages: &mut Vec<StageRecord>, rec: StageRecord| {
            (opts.on_stage)(rec.clone());
            stages.push(rec);
        };

        // ---------------- AcceptStage ----------------
        let accept_at = Instant::now();
        let check = self.sandbox.check_command(program);
        match check {
            Ok(()) => {
                emit(
                    &mut stages,
                    StageRecord::new(
                        TaskStage::Accept,
                        StageStatus::Ok,
                        format!(
                            "参数校验通过：{} {}（cwd={}）",
                            program,
                            args.join(" "),
                            self.sandbox.cwd.display()
                        ),
                    )
                    .with_elapsed(accept_at.elapsed().as_millis() as u64),
                );
            }
            Err(e) => {
                let detail = e.to_string();
                emit(
                    &mut stages,
                    StageRecord::new(TaskStage::Accept, StageStatus::Failed, detail.clone())
                        .with_elapsed(accept_at.elapsed().as_millis() as u64),
                );
                // 前置换失败，后续阶段统一标 Skipped —— 让「进度条」上每一步都有交代。
                emit(
                    &mut stages,
                    StageRecord::new(TaskStage::Run, StageStatus::Skipped, "前置校验未通过"),
                );
                emit(
                    &mut stages,
                    StageRecord::new(TaskStage::Verify, StageStatus::Skipped, "无可校验的进程"),
                );
                let done = StageRecord::new(TaskStage::Done, StageStatus::Failed, detail.clone())
                    .with_elapsed(started.elapsed().as_millis() as u64);
                emit(&mut stages, done);
                return Ok(ExecResult {
                    ok: false,
                    exit_code: None,
                    stdout: String::new(),
                    stderr: detail,
                    stages,
                    elapsed_ms: started.elapsed().as_millis() as u64,
                    truncated: false,
                });
            }
        }

        // ---------------- RunStage ----------------
        let run_at = Instant::now();
        emit(
            &mut stages,
            StageRecord::new(TaskStage::Run, StageStatus::Running, "正在启动子进程"),
        );

        // 诊断：确认执行时的 cwd 与 PATH 到底是什么。
        //
        // 这两项是「program not found / os error 123」的唯一来源，
        // 但错误信息本身看不出来是哪一项坏了 —— 排障时必须打出来。
        if tracing::enabled!(tracing::Level::DEBUG) {
            let env = self.sandbox.effective_env();
            let path = env
                .get("PATH")
                .or_else(|| env.get("Path"))
                .cloned()
                .unwrap_or_default();
            tracing::debug!(
                program = %program,
                args = ?args,
                cwd = %self.sandbox.cwd.display(),
                cwd_exists = self.sandbox.cwd.is_dir(),
                path_len = path.len(),
                path_head = %path.chars().take(80).collect::<String>(),
                "准备启动子进程"
            );
        }

        let mut cmd = tokio::process::Command::new(program);
        cmd.args(args)
            .current_dir(&self.sandbox.cwd)
            // env_clear + 显式列表：见 Sandbox::effective_env 的说明。
            .env_clear()
            .envs(self.sandbox.effective_env())
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);

        let spawned = cmd.spawn();
        let mut child = match spawned {
            Ok(c) => c,
            Err(e) => {
                let detail = format!("启动失败：{e}");
                emit(
                    &mut stages,
                    StageRecord::new(TaskStage::Run, StageStatus::Failed, detail.clone())
                        .with_elapsed(run_at.elapsed().as_millis() as u64),
                );
                emit(
                    &mut stages,
                    StageRecord::new(TaskStage::Verify, StageStatus::Skipped, "没有可校验的进程"),
                );
                let done =
                    StageRecord::new(TaskStage::Done, StageStatus::Failed, detail.clone())
                        .with_elapsed(started.elapsed().as_millis() as u64);
                emit(&mut stages, done);
                return Ok(ExecResult {
                    ok: false,
                    exit_code: None,
                    stdout: String::new(),
                    stderr: detail,
                    stages,
                    elapsed_ms: started.elapsed().as_millis() as u64,
                    truncated: false,
                });
            }
        };

        let pid = child.id().unwrap_or(0);
        if let Some(slot) = &opts.pid_slot {
            slot.store(pid, Ordering::SeqCst);
        }
        tracing::debug!(pid, program = %program, "子进程已启动");

        // 两个读取器并发跑。取走 ChildStdout/ChildStderr 后 child 仍可 wait。
        let limit = self.sandbox.max_output_bytes;
        let out_handle = child.stdout.take().map(|s| {
            let lim = limit;
            tokio::spawn(async move { read_bounded(s, lim).await })
        });
        let err_handle = child.stderr.take().map(|s| {
            let lim = limit;
            tokio::spawn(async move { read_bounded(s, lim).await })
        });

        // ---------------- 等待：正常 / 超时 / 取消 三路竞争 ----------------
        let deadline = tokio::time::sleep(self.sandbox.timeout);
        tokio::pin!(deadline);
        let cancel_signal = async {
            match &opts.cancel {
                Some(t) => t.cancelled().await,
                // 没有取消令牌时挂一个永不完成的 future：select 分支保持存在但永不命中。
                None => std::future::pending::<()>().await,
            }
        };
        tokio::pin!(cancel_signal);

        enum Outcome {
            Exit(std::io::Result<std::process::ExitStatus>),
            Timeout,
            Cancelled,
        }

        let outcome = tokio::select! {
            r = child.wait() => Outcome::Exit(r),
            _ = &mut deadline => Outcome::Timeout,
            _ = &mut cancel_signal => Outcome::Cancelled,
        };

        let mut exit_code: Option<i32> = None;
        let mut killed_reason: Option<String> = None;

        match outcome {
            Outcome::Exit(Ok(status)) => {
                exit_code = status.code();
                emit(
                    &mut stages,
                    StageRecord::new(
                        TaskStage::Run,
                        StageStatus::Ok,
                        format!(
                            "进程退出：{}",
                            match exit_code {
                                Some(c) => format!("code {c}"),
                                None => "被信号终止".to_string(),
                            }
                        ),
                    )
                    .with_elapsed(run_at.elapsed().as_millis() as u64),
                );
            }
            Outcome::Exit(Err(e)) => {
                let detail = format!("等待进程失败：{e}");
                killed_reason = Some(detail.clone());
                emit(
                    &mut stages,
                    StageRecord::new(TaskStage::Run, StageStatus::Failed, detail)
                        .with_elapsed(run_at.elapsed().as_millis() as u64),
                );
            }
            Outcome::Timeout => {
                let detail = format!(
                    "超时，已终止（上限 {}ms）",
                    self.sandbox.timeout.as_millis()
                );
                killed_reason = Some(detail.clone());
                hard_kill(&mut child, pid).await;
                emit(
                    &mut stages,
                    StageRecord::new(TaskStage::Run, StageStatus::Stopped, detail)
                        .with_elapsed(run_at.elapsed().as_millis() as u64),
                );
            }
            Outcome::Cancelled => {
                let detail = "收到取消请求，已终止".to_string();
                killed_reason = Some(detail.clone());
                hard_kill(&mut child, pid).await;
                emit(
                    &mut stages,
                    StageRecord::new(TaskStage::Run, StageStatus::Stopped, detail)
                        .with_elapsed(run_at.elapsed().as_millis() as u64),
                );
            }
        }

        // 收尾读流。这里再加一层超时：孙进程可能继承了管道句柄，
        // 父进程死了管道却没关，读端会永远等下去。
        let read_grace = Duration::from_secs(5);
        let (stdout_buf, stderr_buf) = match (out_handle, err_handle) {
            (Some(o), Some(e)) => {
                let joined = tokio::time::timeout(read_grace, async {
                    let o = o.await.unwrap_or_else(|e| Err(std::io::Error::other(e)));
                    let e = e.await.unwrap_or_else(|e| Err(std::io::Error::other(e)));
                    (o, e)
                })
                .await;
                match joined {
                    Ok((o, e)) => (o, e),
                    Err(_) => (
                        Err(std::io::Error::new(
                            std::io::ErrorKind::TimedOut,
                            "输出流在宽限期后仍未关闭（可能有子进程持有管道）",
                        )),
                        Err(std::io::Error::new(
                            std::io::ErrorKind::TimedOut,
                            "输出流在宽限期后仍未关闭",
                        )),
                    ),
                }
            }
            (o, e) => {
                let read_one = |h: Option<tokio::task::JoinHandle<std::io::Result<BoundedBuf>>>| async move {
                    match h {
                        Some(h) => match tokio::time::timeout(read_grace, h).await {
                            Ok(Ok(r)) => r,
                            Ok(Err(je)) => Err(std::io::Error::other(je)),
                            Err(_) => Err(std::io::Error::new(
                                std::io::ErrorKind::TimedOut,
                                "输出流在宽限期后仍未关闭",
                            )),
                        },
                        None => Ok(BoundedBuf::empty(limit)),
                    }
                };
                (read_one(o).await, read_one(e).await)
            }
        };

        let mut read_note = String::new();
        let (stdout, out_trunc) = match stdout_buf {
            Ok(b) => b.finalize(),
            Err(e) => {
                read_note.push_str(&format!("读取 stdout 失败：{e}；"));
                (String::new(), false)
            }
        };
        let (stderr, err_trunc) = match stderr_buf {
            Ok(b) => b.finalize(),
            Err(e) => {
                read_note.push_str(&format!("读取 stderr 失败：{e}；"));
                (String::new(), false)
            }
        };
        let truncated = out_trunc || err_trunc;

        // ---------------- VerifyStage ----------------
        let verify_at = Instant::now();
        let ok = killed_reason.is_none() && exit_code == Some(0);
        let verify_detail = if let Some(reason) = &killed_reason {
            format!("未正常结束：{reason}")
        } else {
            match exit_code {
                Some(0) => format!(
                    "退出码 0；stdout {} 字节，stderr {} 字节{}",
                    stdout.len(),
                    stderr.len(),
                    if truncated { "（已截断）" } else { "" }
                ),
                Some(c) => format!("退出码 {c}，判定为失败"),
                None => "进程被信号终止，判定为失败".to_string(),
            }
        };
        emit(
            &mut stages,
            StageRecord::new(
                TaskStage::Verify,
                if ok {
                    StageStatus::Ok
                } else if killed_reason.is_some() {
                    StageStatus::Stopped
                } else {
                    StageStatus::Failed
                },
                verify_detail,
            )
            .with_elapsed(verify_at.elapsed().as_millis() as u64),
        );

        // ---------------- DoneStage（无论前面发生什么都要发） ----------------
        let elapsed_ms = started.elapsed().as_millis() as u64;
        let done_detail = {
            let mut parts = vec![format!(
                "{} · {} 个阶段 · {}ms",
                if ok { "成功" } else { "失败" },
                stages.len() + 1,
                elapsed_ms
            )];
            if truncated {
                parts.push("输出已截断，保留头尾".into());
            }
            if !read_note.is_empty() {
                parts.push(read_note.trim_end_matches('；').to_string());
            }
            if let Some(reason) = &killed_reason {
                parts.push(reason.clone());
            }
            parts.join("；")
        };
        emit(
            &mut stages,
            StageRecord::new(
                TaskStage::Done,
                if ok { StageStatus::Ok } else { StageStatus::Failed },
                done_detail,
            )
            .with_elapsed(elapsed_ms),
        );

        Ok(ExecResult {
            ok,
            exit_code,
            stdout,
            stderr,
            stages,
            elapsed_ms,
            truncated,
        })
    }
}

/// kill + reap。只 kill 不 wait 会留僵尸 / 句柄泄漏。
async fn hard_kill(child: &mut tokio::process::Child, pid: u32) {
    // **必须先杀进程树**。`cmd /c ping ...` 的结构是 cmd → ping，
    // 只杀 cmd 的话 ping 会继续活着并持有继承来的 stdout/stderr 管道句柄，
    // 我们的读取端就永远等不到 EOF —— 表现就是「已经超时了，却还要再等满宽限期」。
    kill_tree(pid).await;

    if let Err(e) = child.kill().await {
        // 进程可能已经自己退出了，这时 kill 返回错误是正常的；
        // 记录但继续 wait，因为 wait 才是回收的关键。
        tracing::debug!(pid, error = %e, "kill 返回错误（进程可能已自行退出）");
    }
    match tokio::time::timeout(Duration::from_secs(5), child.wait()).await {
        Ok(Ok(_)) => {}
        Ok(Err(e)) => tracing::warn!(pid, error = %e, "回收子进程失败"),
        Err(_) => tracing::warn!(pid, "子进程在 kill 后 5s 内未被回收"),
    }
}

/// 按平台尽力终止整棵进程树。
///
/// 终止一个进程及其全部后代。
///
/// 为什么用外部命令而不是 Win32 / libc：
/// 本 crate 是 `#![forbid(unsafe_code)]`，Job Object / setsid / killpg 都要 unsafe；
/// 而 taskkill / ps / kill 在目标平台上始终存在，代价只是一次极短的进程创建。
///
/// **Linux 上的正确做法不是 `pkill -P` 循环**。这里踩过一个真实的坑：
///
/// `pkill -TERM -P <pid>` 只按「当前 ppid」匹配。第一轮杀掉直接子进程后，
/// 孙进程会被 reparent 到 init（ppid 变成 1），第二轮再 `pkill -P <原pid>`
/// 已经匹配不到它了 —— 于是 3 层以上的嵌套永远有残留。
///
/// 正确做法：**先遍历 `/proc` 收集整棵子树的 PID 快照**，然后对这些 PID
/// 逐个发 TERM，等一小会儿，再对仍存活的发 KILL。
///
/// 第二个坑：只发 TERM 不够。忽略 SIGTERM 的进程（`trap "" TERM`）会逃逸，
/// 而且它持有 stdout/stderr 管道，导致读流永远等不到 EOF，
/// 任务会一直挂到宽限期（实测 7 秒）。所以必须有 KILL 兜底。
///
/// Windows 的 `taskkill /F /T` 本身就递归枚举整棵树，没有这个问题。
async fn kill_tree(pid: u32) {
    if pid == 0 {
        return;
    }

    if cfg!(windows) {
        // Windows：taskkill /T 递归处理整棵树，/F 强制终止。
        // 不需要两轮 —— 它一次就把树杀干净。
        run_helper("taskkill", &["/F", "/T", "/PID", &pid.to_string()]).await;
        return;
    }

    // ---- Unix ----
    // 1) 收集整棵子树（含自己）
    let pids = collect_descendants(pid).await;
    if pids.is_empty() {
        // 收集失败（没有 /proc 或 ps 不可用）：退化成直接向 pid 发信号
        run_helper("kill", &["-TERM", &pid.to_string()]).await;
        return;
    }

    // 2) 先 TERM：给进程清理的机会（关文件、刷缓冲）
    let term_args: Vec<String> = pids.iter().map(|p| p.to_string()).collect();
    let mut term_argv: Vec<&str> = vec!["-TERM"];
    term_argv.extend(term_args.iter().map(String::as_str));
    run_helper("kill", &term_argv).await;

    // 3) 等一小会儿，看有没有活下来的
    tokio::time::sleep(Duration::from_millis(300)).await;

    // 4) 仍存活的用 KILL：忽略 TERM 的进程只能这样才能杀掉，
    //    否则它会一直持有管道把任务拖到宽限期。
    //
    // 注意不能写成 `.filter(|p| process_alive(**p).await)` ——
    // filter 的闭包不是 async，await 在里面编译不过（E0728）。
    let mut alive: Vec<String> = Vec::new();
    for p in &pids {
        if process_alive(*p).await {
            alive.push(p.to_string());
        }
    }
    if !alive.is_empty() {
        let mut kill_argv: Vec<&str> = vec!["-KILL"];
        kill_argv.extend(alive.iter().map(String::as_str));
        run_helper("kill", &kill_argv).await;
    }
}

/// 收集 `root` 及其全部后代 PID（含 root 自己）。
///
/// 用 `/proc/<pid>/stat` 读 ppid：不依赖 `ps` 的输出格式（各发行版字段顺序不同），
/// 也不依赖 `pgrep -P` 的递归行为（老版本不支持 `--parent` 的某些写法）。
///
/// 返回值按「深度优先」排序，但调用方不依赖顺序 —— kill 一次发全部 PID。
async fn collect_descendants(root: u32) -> Vec<u32> {
    use std::collections::{HashMap, HashSet};

    // 扫描 /proc，建 ppid -> [pid] 的映射
    let mut children: HashMap<u32, Vec<u32>> = HashMap::new();
    let entries = match std::fs::read_dir("/proc") {
        Ok(e) => e,
        Err(_) => return Vec::new(),
    };

    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(name) = name.to_str() else { continue };
        let Ok(pid) = name.parse::<u32>() else { continue };
        // 只读 stat 的前两段就够：pid (comm) state ppid ...
        let Ok(stat) = std::fs::read_to_string(format!("/proc/{pid}/stat")) else {
            continue;
        };
        // comm 可能含空格和括号，所以从最后一个 ')' 之后开始解析
        let Some(rparen) = stat.rfind(')') else { continue };
        let tail = &stat[rparen + 1..];
        let mut it = tail.split_whitespace();
        let _state = it.next();
        let Some(ppid_str) = it.next() else { continue };
        let Ok(ppid) = ppid_str.parse::<u32>() else {
            continue;
        };
        children.entry(ppid).or_default().push(pid);
    }

    // BFS 展开整棵树
    let mut out = vec![root];
    let mut seen: HashSet<u32> = HashSet::new();
    seen.insert(root);
    let mut queue = vec![root];
    while let Some(cur) = queue.pop() {
        if let Some(kids) = children.get(&cur) {
            for &k in kids {
                if seen.insert(k) {
                    out.push(k);
                    queue.push(k);
                }
            }
        }
    }
    out
}

/// 判断进程是否还活着（僵尸也算死）。
async fn process_alive(pid: u32) -> bool {
    let path = format!("/proc/{pid}/stat");
    let Ok(stat) = std::fs::read_to_string(&path) else {
        return false; // 读不到 = 没了
    };
    // 第三段是状态码：Z 表示僵尸（已退出等待回收），当作已死
    let Some(rparen) = stat.rfind(')') else {
        return false;
    };
    let state = stat[rparen + 1..].split_whitespace().next().unwrap_or("Z");
    state != "Z"
}

/// 跑一个辅助命令，超时 1.5 秒。
///
/// 绝不让它继承我们的管道：否则辅助进程会变成新的句柄持有者，
/// 读流永远等不到 EOF。
async fn run_helper(program: &str, args: &[&str]) {
    let mut cmd = tokio::process::Command::new(program);
    cmd.args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .kill_on_drop(true);
    match cmd.spawn() {
        Ok(mut h) => {
            let _ = tokio::time::timeout(Duration::from_millis(1500), h.wait()).await;
        }
        Err(e) => {
            tracing::debug!(program, error = %e, "终止工具不可用");
        }
    }
}

// ---------------------------------------------------------------------------
// 有界缓冲：保留头 + 尾，中间省略
// ---------------------------------------------------------------------------

/// 为什么保留尾部：绝大多数命令把「错误原因」写在最后几行。
/// 只留开头会让 `truncated` 变成一个纯损失。
#[derive(Debug)]
struct BoundedBuf {
    head: Vec<u8>,
    tail: std::collections::VecDeque<u8>,
    head_cap: usize,
    tail_cap: usize,
    omitted: usize,
}

impl BoundedBuf {
    fn empty(limit: usize) -> Self {
        let head_cap = limit / 2;
        let tail_cap = limit - head_cap;
        Self {
            head: Vec::with_capacity(head_cap.min(4096)),
            tail: std::collections::VecDeque::with_capacity(tail_cap.min(4096)),
            head_cap,
            tail_cap,
            omitted: 0,
        }
    }

    fn push(&mut self, byte: u8) {
        if self.head.len() < self.head_cap {
            self.head.push(byte);
            return;
        }
        if self.tail_cap == 0 {
            self.omitted += 1;
            return;
        }
        if self.tail.len() == self.tail_cap {
            self.tail.pop_front();
            self.omitted += 1;
        }
        self.tail.push_back(byte);
    }

    /// 返回 (可展示文本, 是否发生截断)。
    fn finalize(self) -> (String, bool) {
        let truncated = self.omitted > 0;
        let mut bytes = self.head;
        if truncated {
            let marker = format!("\n...（省略 {} 字节）...\n", self.omitted);
            bytes.extend_from_slice(marker.as_bytes());
        }
        bytes.extend(self.tail.iter().copied());
        (String::from_utf8_lossy(&bytes).into_owned(), truncated)
    }
}

/// 读到 EOF，超出 `limit` 的部分按「头 + 尾」策略保留。
async fn read_bounded<R: tokio::io::AsyncRead + Unpin>(
    mut r: R,
    limit: usize,
) -> std::io::Result<BoundedBuf> {
    let mut buf = BoundedBuf::empty(limit);
    let mut chunk = vec![0u8; 8192];
    loop {
        let n = r.read(&mut chunk).await?;
        if n == 0 {
            break;
        }
        for &b in &chunk[..n] {
            buf.push(b);
        }
    }
    Ok(buf)
}

/// 便捷入口：把一行命令拆成 argv 并执行。
pub async fn run_command_line(
    runner: &Runner,
    line: &str,
    on_stage: impl Fn(StageRecord) + Send + Sync,
) -> Result<ExecResult> {
    let argv = crate::sandbox::split_command_line(line);
    let Some((program, args)) = argv.split_first() else {
        return Err(ExecError::BadCommandLine("命令为空".into()));
    };
    runner.run(program, args, on_stage).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    fn collect() -> (Arc<Mutex<Vec<StageRecord>>>, impl Fn(StageRecord) + Send + Sync) {
        let log = Arc::new(Mutex::new(Vec::new()));
        let l2 = Arc::clone(&log);
        let cb = move |r: StageRecord| {
            l2.lock().unwrap().push(r);
        };
        (log, cb)
    }

    fn runner() -> Runner {
        Runner::new(Sandbox::new(std::env::temp_dir())).unwrap()
    }

    /// 取某个阶段最后一次出现的记录 —— Run 阶段会先发 Running 再发终态，
    /// 「最后一次」才是最终结论。
    fn last_of(stages: &[StageRecord], st: TaskStage) -> Option<&StageRecord> {
        stages.iter().rev().find(|s| s.stage == st)
    }

    #[tokio::test]
    async fn success_has_four_stages() {
        let r = runner();
        let (log, cb) = collect();
        let (prog, args) = if cfg!(windows) {
            (
                "cmd".to_string(),
                vec!["/c".to_string(), "echo".to_string(), "hello".to_string()],
            )
        } else {
            ("echo".to_string(), vec!["hello".to_string()])
        };

        let res = r.run(&prog, &args, cb).await.unwrap();
        assert!(res.ok, "应成功: {:?}", res.stderr);
        assert_eq!(res.exit_code, Some(0));
        assert!(res.stdout.to_lowercase().contains("hello"));

        let unique: std::collections::BTreeSet<_> =
            res.stages.iter().map(|s| s.stage.as_str()).collect();
        for need in ["AcceptStage", "RunStage", "VerifyStage", "DoneStage"] {
            assert!(unique.contains(need), "缺少阶段 {need}：{:?}", unique);
        }
        assert_eq!(last_of(&res.stages, TaskStage::Accept).unwrap().status, StageStatus::Ok);
        assert_eq!(last_of(&res.stages, TaskStage::Run).unwrap().status, StageStatus::Ok);
        assert_eq!(last_of(&res.stages, TaskStage::Verify).unwrap().status, StageStatus::Ok);
        assert_eq!(last_of(&res.stages, TaskStage::Done).unwrap().status, StageStatus::Ok);

        // 回调必须和返回的阶段序列一致（决策部靠回调渲染进度）
        let emitted = log.lock().unwrap().clone();
        assert_eq!(emitted.len(), res.stages.len(), "回调条数与返回值不一致");
    }

    #[tokio::test]
    async fn failure_keeps_stages() {
        let r = runner();
        let (_, cb) = collect();
        let (prog, args) = if cfg!(windows) {
            (
                "cmd".to_string(),
                vec!["/c".to_string(), "exit".to_string(), "1".to_string()],
            )
        } else {
            ("sh".to_string(), vec!["-c".to_string(), "exit 1".to_string()])
        };

        let res = r.run(&prog, &args, cb).await.unwrap();
        assert!(!res.ok);
        assert_eq!(res.exit_code, Some(1));
        assert!(!res.stages.is_empty(), "失败时阶段不能为空");
        assert_eq!(
            last_of(&res.stages, TaskStage::Verify).unwrap().status,
            StageStatus::Failed
        );
        assert_eq!(
            last_of(&res.stages, TaskStage::Done).unwrap().status,
            StageStatus::Failed
        );
    }

    #[tokio::test]
    async fn spawn_error_reports_run_failed_and_done() {
        let r = runner();
        let (_, cb) = collect();
        let res = r
            .run("__JARVIS_no_such_program__", &[], cb)
            .await
            .expect("spawn 失败也应返回结果而不是 Err");
        assert!(!res.ok);
        assert_eq!(
            last_of(&res.stages, TaskStage::Run).unwrap().status,
            StageStatus::Failed
        );
        assert_eq!(
            last_of(&res.stages, TaskStage::Done).unwrap().status,
            StageStatus::Failed
        );
        assert!(res.stderr.contains("启动失败"), "stderr={}", res.stderr);
    }

    #[tokio::test]
    async fn timeout_marks_run_stopped_and_done_present() {
        let sb = Sandbox::new(std::env::temp_dir()).with_timeout(Duration::from_millis(300));
        let r = Runner::new(sb).unwrap();
        let (_, cb) = collect();
        let (prog, args) = if cfg!(windows) {
            (
                "cmd".to_string(),
                vec!["/c".to_string(), "ping -n 6 127.0.0.1 > nul".to_string()],
            )
        } else {
            ("sh".to_string(), vec!["-c".to_string(), "sleep 5".to_string()])
        };

        let res = r.run(&prog, &args, cb).await.unwrap();
        assert!(!res.ok, "超时不应算成功");
        let run = last_of(&res.stages, TaskStage::Run).expect("必须有 RunStage");
        assert_eq!(run.status, StageStatus::Stopped, "超时时 Run 应为 Stopped");
        assert!(run.detail.contains("超时"), "detail={}", run.detail);
        // done 无论如何都要发
        let done = last_of(&res.stages, TaskStage::Done).expect("超时也必须发 DoneStage");
        assert_eq!(done.status, StageStatus::Failed);
        assert!(res.elapsed_ms < 4000, "应在超时后很快返回，实际 {}", res.elapsed_ms);
    }

    #[tokio::test]
    async fn output_truncation_keeps_head_and_tail() {
        let sb = Sandbox::new(std::env::temp_dir()).with_max_output(512);
        let r = Runner::new(sb).unwrap();
        let (_, cb) = collect();
        // 生成 >> 512 字节，且头尾有可辨识标记。
        let (prog, args) = if cfg!(windows) {
            (
                "cmd".to_string(),
                vec![
                    "/c".to_string(),
                    "echo HEAD_MARKER & for /L %i in (1,1,200) do @echo AAAAAAAAAAAAAAAAAAAAAAAAAAAAAA & echo TAIL_MARKER".to_string(),
                ],
            )
        } else {
            (
                "sh".to_string(),
                vec![
                    "-c".to_string(),
                    "echo HEAD_MARKER; for i in $(seq 1 200); do echo AAAAAAAAAAAAAAAAAAAAAAAAAAAAAA; done; echo TAIL_MARKER".to_string(),
                ],
            )
        };

        let res = r.run(&prog, &args, cb).await.unwrap();
        assert!(res.truncated, "应判定为截断");
        assert!(res.stdout.contains("HEAD_MARKER"), "头部丢失");
        assert!(res.stdout.contains("TAIL_MARKER"), "尾部丢失");
        assert!(res.stdout.contains("省略"), "缺少省略提示");
        assert!(
            res.stdout.len() < 900,
            "保留内容应接近上限，实际 {} 字节",
            res.stdout.len()
        );
    }

    #[tokio::test]
    async fn whitelist_blocks_at_accept() {
        let sb = Sandbox::new(std::env::temp_dir()).with_allowed_commands(vec!["echo".into()]);
        let r = Runner::new(sb).unwrap();
        let (_, cb) = collect();
        let (prog, args) = if cfg!(windows) {
            (
                "cmd".to_string(),
                vec!["/c".to_string(), "echo".to_string(), "x".to_string()],
            )
        } else {
            ("sh".to_string(), vec!["-c".to_string(), "echo x".to_string()])
        };

        let res = r.run(&prog, &args, cb).await.unwrap();
        assert!(!res.ok);
        assert_eq!(
            last_of(&res.stages, TaskStage::Accept).unwrap().status,
            StageStatus::Failed,
            "白名单拒绝必须发生在 AcceptStage"
        );
        assert_eq!(
            last_of(&res.stages, TaskStage::Run).unwrap().status,
            StageStatus::Skipped
        );
        assert!(res.stderr.contains("白名单"), "stderr={}", res.stderr);
    }

    // -----------------------------------------------------------------------
    // 进程树终止的深度验证
    // -----------------------------------------------------------------------
    // 这几个测试针对一个真实踩过的 bug：原来的 kill_tree 用
    // `pkill -TERM -P <pid>` 循环两轮，假设「孙进程会在第二轮被杀」。
    // 那是错的 —— 子进程被杀后孙进程 reparent 到 init，第二轮匹配不到。
    // 3 层以上嵌套永远有残留。现有测试最深只有 1 层，抓不到。

    /// 收集某进程的全部后代 PID（测试用，独立于被测实现）。
    async fn descendants_of(root: u32) -> Vec<u32> {
        let mut children: std::collections::HashMap<u32, Vec<u32>> =
            std::collections::HashMap::new();
        if let Ok(entries) = std::fs::read_dir("/proc") {
            for e in entries.flatten() {
                let Some(name) = e.file_name().to_str().map(str::to_string) else {
                    continue;
                };
                let Ok(pid) = name.parse::<u32>() else { continue };
                let Ok(stat) = std::fs::read_to_string(format!("/proc/{pid}/stat")) else {
                    continue;
                };
                let Some(rp) = stat.rfind(')') else { continue };
                let mut it = stat[rp + 1..].split_whitespace();
                let _state = it.next();
                let Some(ppid) = it.next().and_then(|s| s.parse::<u32>().ok()) else {
                    continue;
                };
                children.entry(ppid).or_default().push(pid);
            }
        }
        let mut out = Vec::new();
        let mut stack = vec![root];
        let mut seen = std::collections::HashSet::new();
        seen.insert(root);
        while let Some(cur) = stack.pop() {
            if let Some(kids) = children.get(&cur) {
                for &k in kids {
                    if seen.insert(k) {
                        out.push(k);
                        stack.push(k);
                    }
                }
            }
        }
        out
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn kill_tree_handles_three_level_nesting() {
        // 三层嵌套：sh → sh → sh → sleep
        //
        // 期望：kill_tree 之后，整棵子树一个都不剩。
        // 修复前（两轮 pkill -P）会残留最深的那个。
        let mut child = tokio::process::Command::new("sh")
            .args(["-c", "sh -c 'sh -c \"sleep 30\" & wait' & wait"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("起三层嵌套");

        let pid = child.id().expect("应有 pid");
        // 等子树建起来
        tokio::time::sleep(Duration::from_millis(300)).await;

        let pre = descendants_of(pid).await;
        assert!(
            pre.len() >= 2,
            "应至少有 2 个后代（实际 {} 个）：{:?}",
            pre.len(),
            pre
        );

        kill_tree(pid).await;
        let _ = child.wait().await;
        tokio::time::sleep(Duration::from_millis(300)).await;

        let alive: Vec<u32> = {
            let mut v = Vec::new();
            for p in pre {
                if process_alive(p).await {
                    v.push(p);
                }
            }
            v
        };
        assert!(
            alive.is_empty(),
            "三层嵌套后仍存活 {:?} —— kill_tree 没杀干净",
            alive
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn kill_tree_escalates_to_sigkill() {
        // 忽略 SIGTERM 的进程：只有 KILL 能杀掉。
        // 修复前（只发 TERM）这个进程会存活，并持有管道把任务拖到宽限期。
        let mut child = tokio::process::Command::new("sh")
            .args(["-c", "trap '' TERM; sleep 30"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("起忽略 TERM 的进程");

        let pid = child.id().expect("应有 pid");
        tokio::time::sleep(Duration::from_millis(200)).await;

        kill_tree(pid).await;
        let _ = child.wait().await;
        tokio::time::sleep(Duration::from_millis(300)).await;

        assert!(
            !process_alive(pid).await,
            "忽略 SIGTERM 的进程应被 KILL 掉"
        );
    }

    #[tokio::test]
    async fn with_task_timeout_takes_the_smaller() {
        // 任务 deadline 不能延长全局硬顶，只能收紧。
        let sb = Sandbox::new(std::env::temp_dir())
            .with_timeout(Duration::from_secs(1800));
        let r = Runner::new(sb).unwrap();

        // 更小的值生效
        let tighter = r.with_task_timeout(60);
        assert_eq!(tighter.sandbox().timeout, Duration::from_secs(60));

        // 更大的值不生效（不能绕过运维设的硬顶）
        let looser = r.with_task_timeout(9999);
        assert_eq!(looser.sandbox().timeout, Duration::from_secs(1800));

        // 0 表示「没指定」，保持原值
        let zero = r.with_task_timeout(0);
        assert_eq!(zero.sandbox().timeout, Duration::from_secs(1800));
    }

    #[tokio::test]
    async fn cancel_marks_stopped_and_keeps_stages() {        let r = runner();
        let (log, cb) = collect();
        let token = CancelToken::new();
        let t2 = token.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(150)).await;
            t2.cancel();
        });

        let (prog, args) = if cfg!(windows) {
            (
                "cmd".to_string(),
                vec!["/c".to_string(), "ping -n 10 127.0.0.1 > nul".to_string()],
            )
        } else {
            ("sh".to_string(), vec!["-c".to_string(), "sleep 10".to_string()])
        };

        let res = r
            .run_with(
                &prog,
                &args,
                RunOptions {
                    cancel: Some(token),
                    pid_slot: None,
                    on_stage: &cb,
                },
            )
            .await
            .unwrap();

        assert!(!res.ok);
        let run = last_of(&res.stages, TaskStage::Run).unwrap();
        assert_eq!(run.status, StageStatus::Stopped);
        assert!(run.detail.contains("取消"), "detail={}", run.detail);
        // 已完成阶段必须保留
        assert!(!res.stages.is_empty(), "取消后阶段不能丢");
        assert!(!log.lock().unwrap().is_empty(), "回调也应已收到阶段");
        assert!(last_of(&res.stages, TaskStage::Done).is_some(), "取消也要发 Done");
        assert!(res.elapsed_ms < 5000, "取消应快速返回");
    }

    #[tokio::test]
    async fn pid_slot_is_filled() {
        let r = runner();
        let (_, cb) = collect();
        let slot = Arc::new(AtomicU32::new(0));
        let (prog, args) = if cfg!(windows) {
            ("cmd".to_string(), vec!["/c".to_string(), "echo x".to_string()])
        } else {
            ("echo".to_string(), vec!["x".to_string()])
        };
        let res = r
            .run_with(
                &prog,
                &args,
                RunOptions {
                    cancel: None,
                    pid_slot: Some(Arc::clone(&slot)),
                    on_stage: &cb,
                },
            )
            .await
            .unwrap();
        assert!(res.ok);
        assert_ne!(slot.load(Ordering::SeqCst), 0, "pid 应被回填");
    }

    #[test]
    fn bounded_buf_keeps_head_tail() {
        let mut b = BoundedBuf::empty(64);
        for i in 0..1000u32 {
            b.push((i % 251) as u8);
        }
        let (s, trunc) = b.finalize();
        assert!(trunc);
        assert!(s.contains("省略"), "{s}");
        assert!(s.len() < 200, "{}", s.len());
    }

    #[test]
    fn bounded_buf_no_trunc_under_limit() {
        let mut b = BoundedBuf::empty(64);
        for c in b"hello".iter() {
            b.push(*c);
        }
        let (s, trunc) = b.finalize();
        assert!(!trunc);
        assert_eq!(s, "hello");
    }

    #[test]
    fn failure_constructor_has_stages() {
        let r = ExecResult::failure("boom");
        assert!(!r.ok);
        assert!(!r.stages.is_empty());
        assert!(r.stderr.contains("boom"));
    }
}



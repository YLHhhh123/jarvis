//! 子进程生命周期：登记、监控、终止。
//!
//! 为什么要把「进程表」独立出来，而不是让 runner 自己记住当前在跑什么：
//!
//! - **取消需要一个外部把手**。`RunStage` 正卡在 `wait()` 上时，只有另一条
//!   控制流（stdio 循环收到 `Frame::Cancel`）才能把它拽出来。把手必须可跨任务持有。
//! - **`serve` 不能被单个任务堵住**。任务跑在独立 tokio task 里，进程表就是
//!   「任务还在不在」的唯一事实来源。
//! - **取消不能丢工作**。已经发出的阶段是用户已经看到的进度，
//!   取消时要把它们回传给决策部（`Cancelled.completed_stages`），
//!   所以阶段日志存在共享槽里，而不是留在即将被 drop 的局部变量里。

use crate::kernel::error::{ExecError, Result};
use crate::runner::{ExecResult, RunOptions, Runner, StageRecord, StageSink};
use jarvis_proto::TaskStage;
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use tokio::sync::oneshot;
use tokio::task::JoinHandle;

/// 协作取消的宽限期。过了这么久还没退出，才动 abort 这把刀。
///
/// 5 秒的取舍：足够让 `kill` + `wait` 走完（正常 100ms 内），
/// 又不至于让用户等太久看到「取消中」。
const CANCEL_GRACE: std::time::Duration = std::time::Duration::from_secs(5);

// ---------------------------------------------------------------------------
// 取消令牌
// ---------------------------------------------------------------------------

/// 协作式取消信号。
///
/// 为什么不用 `JoinHandle::abort()`：
/// abort 会把任务就地撕掉，`on_stage` 里最后那次「RunStage → Stopped」根本来不及发，
/// 用户看到的就是「进度条停在执行中，然后没了」。协作式取消让执行器自己
/// 走完 `Stopped` / `Skipped` / `Done` 三步再退出。
#[derive(Clone, Debug, Default)]
pub struct CancelToken {
    inner: Arc<CancelState>,
}

#[derive(Debug, Default)]
struct CancelState {
    flag: AtomicBool,
    /// 唤醒等待者。
    notify: tokio::sync::Notify,
}

impl CancelToken {
    pub fn new() -> Self {
        Self::default()
    }

    /// 置位并唤醒所有等待者。重复调用无副作用。
    pub fn cancel(&self) {
        self.inner.flag.store(true, Ordering::SeqCst);
        // 先写标志再通知：等待方无论「先看到标志」还是「先收到通知」都能立刻返回。
        self.inner.notify.notify_waiters();
    }

    pub fn is_cancelled(&self) -> bool {
        self.inner.flag.load(Ordering::SeqCst)
    }

    /// 等到被取消为止。已经取消时立刻返回。
    pub async fn cancelled(&self) {
        // 关键顺序：**先 enable()（真正注册到 Notify 的等待队列）再查标志**。
        // 反过来的话，若 cancel() 恰好落在「查完标志」与「poll future」之间，
        // notify_waiters 会打空，等待者永远醒不过来。
        let waiter = self.inner.notify.notified();
        tokio::pin!(waiter);
        waiter.as_mut().enable();
        if self.is_cancelled() {
            return;
        }
        waiter.await;
    }
}

// ---------------------------------------------------------------------------
// 进程表
// ---------------------------------------------------------------------------

/// 一个正在执行的任务。
///
/// `pid` 用共享原子槽而不是 `u32`：
/// 登记必须发生在 spawn 之前（否则同 id 的第二个请求会溜进来），
/// 而 pid 只有 spawn 之后才存在。用共享槽让「登记」和「回填 pid」
/// 指向同一块内存，不需要轮询、也不需要额外的加锁路径。
pub struct RunningTask {
    pub task_id: String,
    pub pid: Arc<AtomicU32>,
    /// 阶段日志快照。取消 / 查询时从这里取「已完成阶段」。
    pub stages: Arc<Mutex<Vec<StageRecord>>>,
    handle: JoinHandle<()>,
    cancel_tx: oneshot::Sender<()>,
}

impl RunningTask {
    /// 当前 pid。0 表示「已登记但子进程尚未起来」。
    pub fn pid(&self) -> u32 {
        self.pid.load(Ordering::SeqCst)
    }

    /// 已完成阶段的名称列表（用于 `Cancelled.completed_stages`）。
    pub fn completed_stage_names(&self) -> Vec<String> {
        // 锁中毒：说明某个阶段回调 panic 过。构造数据仍然可读，
        // 直接拿内部值继续，不要让一次缓存污染变成整条链崩掉。
        let guard = match self.stages.lock() {
            Ok(g) => g,
            Err(poisoned) => poisoned.into_inner(),
        };
        guard
            .iter()
            .filter(|s| s.status.is_terminal())
            .map(|s| s.stage.as_str().to_string())
            .collect()
    }
}

impl std::fmt::Debug for RunningTask {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("RunningTask")
            .field("task_id", &self.task_id)
            .field("pid", &self.pid())
            .finish_non_exhaustive()
    }
}

/// 阶段代理：先落日志，再转发给真正的 sink。
///
/// 后端（尤其第三方 MCP）可能在自己的实现里 panic 或提前返回。
/// 阶段一旦被后端 callback 出来，就必须同时进两处：
/// 1. 进程表的 `stages` 槽（取消时要回传 `completed_stages`）；
/// 2. 出站 sink（用户要看到进度）。
/// 先落日志再转发，保证「转发时 panic」也不会让阶段凭空消失。
struct StageProxy {
    log: Arc<Mutex<Vec<StageRecord>>>,
    inner: Arc<dyn StageSink>,
}

impl std::fmt::Debug for StageProxy {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("StageProxy").finish_non_exhaustive()
    }
}

impl StageSink for StageProxy {
    fn on_stage(&self, rec: StageRecord) {
        if let Ok(mut g) = self.log.lock() {
            g.push(rec.clone());
        }
        self.inner.on_stage(rec);
    }

    fn finish(&self, task_id: &str, result: ExecResult) {
        // finish 由 spawn_backend 的最外层统一调用（它需要拿到 task_id），
        // 这里转发是为了让「直接把 sink 交给后端」的调用方也能工作。
        self.inner.finish(task_id, result);
    }
}

/// 取消操作的观察结果。带着「已经走到哪一步」一起返回。
#[derive(Debug, Clone)]
pub struct CancelOutcome {
    pub task_id: String,
    /// 取消时非 0 说明进程已经真的起来了，调用方可以据此告知用户「已终止 PID」。
    pub pid: u32,
    pub completed_stages: Vec<String>,
}

/// 全部在跑任务的登记表。
pub struct ProcessTable {
    tasks: Mutex<HashMap<String, RunningTask>>,
    max_concurrent: usize,
}

// 只报「有几条在跑」，不把每个任务的句柄/通道刷进日志。
impl std::fmt::Debug for ProcessTable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ProcessTable")
            .field("active", &self.len())
            .field("max_concurrent", &self.max_concurrent)
            .finish()
    }
}

impl ProcessTable {
    pub fn new(max_concurrent: usize) -> Self {
        Self {
            tasks: Mutex::new(HashMap::new()),
            max_concurrent: max_concurrent.max(1),
        }
    }

    pub fn max_concurrent(&self) -> usize {
        self.max_concurrent
    }

    /// 加锁并容忍中毒：进程表只是簿记，不是不变量数据库。
    fn lock(&self) -> std::sync::MutexGuard<'_, HashMap<String, RunningTask>> {
        match self.tasks.lock() {
            Ok(g) => g,
            Err(p) => p.into_inner(),
        }
    }

    /// 登记并启动一个任务。
    ///
    /// 返回 `CancelToken`，调用方可以额外持有；正常取消路径是 [`ProcessTable::cancel`]。
    ///
    /// **本函数不做任何 await**，因此可以在协议的 dispatch 里直接调用，
    /// 不会阻塞读循环。
    pub fn spawn(
        self: &Arc<Self>,
        task_id: String,
        runner: Arc<Runner>,
        program: String,
        args: Vec<String>,
        sink: Arc<dyn StageSink>,
    ) -> Result<CancelToken> {
        let mut guard = self.lock();
        if guard.contains_key(&task_id) {
            return Err(ExecError::DuplicateTask(task_id));
        }
        if guard.len() >= self.max_concurrent {
            return Err(ExecError::CommandRejected(format!(
                "并发已达上限 {}，拒绝新任务",
                self.max_concurrent
            )));
        }

        let (cancel_tx, cancel_rx) = oneshot::channel::<()>();
        let token = CancelToken::new();
        let stages = Arc::new(Mutex::new(Vec::<StageRecord>::new()));
        let pid_slot = Arc::new(AtomicU32::new(0));

        // 先占位：占位句柄随后被真句柄替换，pid 槽此时为 0。
        let placeholder = tokio::spawn(async {});
        guard.insert(
            task_id.clone(),
            RunningTask {
                task_id: task_id.clone(),
                pid: Arc::clone(&pid_slot),
                stages: Arc::clone(&stages),
                handle: placeholder,
                cancel_tx,
            },
        );

        let table = Arc::clone(self);
        let token_for_task = token.clone();
        let stages_for_task = Arc::clone(&stages);
        let task_id_for_task = task_id.clone();
        let sink_for_task = Arc::clone(&sink);
        let pid_for_task = Arc::clone(&pid_slot);

        let handle = tokio::spawn(async move {
            // oneshot 是协议侧的显式把手，token 是执行器内部等待的把手。
            // 两个通道汇到同一个 token，任一路径触发都算取消。
            let token_outer = token_for_task.clone();
            tokio::spawn(async move {
                // 发送方 drop 也算「不再需要执行」，按取消处理。
                let _ = cancel_rx.await;
                token_outer.cancel();
            });

            let stage_log = Arc::clone(&stages_for_task);
            let on_stage = move |rec: StageRecord| {
                // 先落日志再回调：回调里 panic 也不会让阶段丢失。
                if let Ok(mut g) = stage_log.lock() {
                    g.push(rec.clone());
                }
                sink_for_task.on_stage(rec);
            };

            let result = runner
                .run_with(
                    &program,
                    &args,
                    RunOptions {
                        cancel: Some(token_for_task),
                        pid_slot: Some(Arc::clone(&pid_for_task)),
                        on_stage: &on_stage,
                    },
                )
                .await;

            let res = match result {
                Ok(r) => r,
                // 执行部自身故障也必须走完「结果回调」，否则决策部永远等不到 Done。
                Err(e) => ExecResult::failure(format!("执行部内部错误：{e}")),
            };

            sink.finish(&task_id_for_task, res);
            table.remove(&task_id_for_task);
        });

        // 用真正的任务句柄替换占位符。
        if let Some(entry) = guard.get_mut(&task_id) {
            entry.handle = handle;
        }
        Ok(token)
    }

    /// 登记并启动一个**后端无关**的任务。
    ///
    /// 与 [`ProcessTable::spawn`] 的区别：
    /// - 后者写死「Runner + program + args」，只服务于本地子进程；
    /// - 本函数接受任意 [`crate::plugin::ExecBackend`]，因此 MCP / HTTP /
    ///   容器 / 远程节点共用同一张进程表、同一个并发上限、同一套取消语义。
    ///
    /// 为什么必须共用一张表：并发上限是**全局**承诺（握手帧里的
    /// `max_concurrent` 就来自这里）。每个后端各记一份会让「同时跑几个」
    /// 出现两个真相来源，上限形同虚设。
    ///
    /// `pid_slot`：非本地后端没有 pid，槽位保持 0。取消帧里会显示
    /// `pid=0`，这是事实（不是错误）—— 调用方据此知道「没有进程可杀」。
    ///
    /// **本函数不做任何 await**，可以在协议的 dispatch 里直接调用。
    pub fn spawn_backend(
        self: &Arc<Self>,
        task_id: String,
        backend: Arc<dyn crate::plugin::ExecBackend>,
        task: jarvis_proto::TaskRequest,
        sink: Arc<dyn StageSink>,
    ) -> Result<CancelToken> {
        let mut guard = self.lock();
        if guard.contains_key(&task_id) {
            return Err(ExecError::DuplicateTask(task_id));
        }
        if guard.len() >= self.max_concurrent {
            return Err(ExecError::CommandRejected(format!(
                "并发已达上限 {}，拒绝新任务",
                self.max_concurrent
            )));
        }

        let (cancel_tx, cancel_rx) = oneshot::channel::<()>();
        let token = CancelToken::new();
        let stages = Arc::new(Mutex::new(Vec::<StageRecord>::new()));
        let pid_slot = Arc::new(AtomicU32::new(0));

        let placeholder = tokio::spawn(async {});
        guard.insert(
            task_id.clone(),
            RunningTask {
                task_id: task_id.clone(),
                pid: Arc::clone(&pid_slot),
                stages: Arc::clone(&stages),
                handle: placeholder,
                cancel_tx,
            },
        );

        let table = Arc::clone(self);
        let token_for_task = token.clone();
        let stages_for_task = Arc::clone(&stages);
        let task_id_for_task = task_id.clone();
        let sink_for_task = Arc::clone(&sink);

        let handle = tokio::spawn(async move {
            let token_outer = token_for_task.clone();
            tokio::spawn(async move {
                let _ = cancel_rx.await;
                token_outer.cancel();
            });

            let stage_log = Arc::clone(&stages_for_task);
            let on_stage_sink = Arc::clone(&sink_for_task);
            // 后端拿不到「写日志」这件事的细节，它只负责回调；
            // 日志落盘在包装层做完，保证任何后端 panic 都不丢已发出的阶段。
            let sink_proxy = Arc::new(StageProxy {
                log: stage_log,
                inner: on_stage_sink,
            });

            let result = backend
                .execute(&task, sink_proxy, token_for_task)
                .await;

            let res = match result {
                Ok(r) => r,
                // 后端自身故障也必须走完「结果回调」，否则决策部永远等不到 Done。
                Err(e) => ExecResult::failure(format!("执行部内部错误：{e}")),
            };

            sink.finish(&task_id_for_task, res);
            table.remove(&task_id_for_task);
        });

        if let Some(entry) = guard.get_mut(&task_id) {
            entry.handle = handle;
        }
        Ok(token)
    }

    /// 请求取消。
    ///
    /// 语义：置取消位 → 从表里摘除 → 立刻返回已完成的阶段。
    /// 之所以「先摘除再返回」，是为了让决策部马上能收到 `Cancelled`，
    /// 而真正的进程收尾在后台继续走（它会照常把 Stopped / Done 阶段发完）。
    ///
    /// **为什么不直接 abort**：abort 会把任务就地撕掉，
    /// `RunStage → Stopped` 和 `DoneStage` 都来不及发，进度条会停在「执行中」。
    /// 所以先走协作取消，只在宽限期后仍未退出时才 abort 兜底。
    pub async fn cancel_with_snapshot(&self, task_id: &str) -> Option<CancelOutcome> {
        let entry = self.lock().remove(task_id)?;
        let outcome = CancelOutcome {
            task_id: task_id.to_string(),
            pid: entry.pid(),
            completed_stages: entry.completed_stage_names(),
        };
        // oneshot 发送失败说明监控任务已经退出，无需处理。
        let _ = entry.cancel_tx.send(());

        // 兜底看门狗：执行器若卡在不可中断的 syscall 上（例如读一个永不关闭的管道），
        // 协作取消等不到，宽限期后强制 abort。阶段日志在共享槽里，abort 也不会丢。
        let mut handle = entry.handle;
        tokio::spawn(async move {
            match tokio::time::timeout(CANCEL_GRACE, &mut handle).await {
                Ok(_) => {}
                Err(_) => {
                    tracing::warn!("协作取消未在宽限期内完成，强制中止任务");
                    handle.abort();
                }
            }
        });

        Some(outcome)
    }

    /// 协议形状的取消接口：只要「有没有这个任务」。
    pub async fn cancel(&self, task_id: &str) -> bool {
        self.cancel_with_snapshot(task_id).await.is_some()
    }

    /// 正在执行的任务 id 列表。
    pub fn list(&self) -> Vec<String> {
        let mut v: Vec<String> = self.lock().keys().cloned().collect();
        v.sort();
        v
    }

    /// 带细节的快照，供日志与调试使用。
    pub fn snapshot(&self, task_id: &str) -> Option<(u32, Vec<StageRecord>)> {
        let guard = self.lock();
        let entry = guard.get(task_id)?;
        let stages = match entry.stages.lock() {
            Ok(g) => g.clone(),
            Err(p) => p.into_inner().clone(),
        };
        Some((entry.pid(), stages))
    }

    pub fn len(&self) -> usize {
        self.lock().len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// 移除登记项（任务结束后由 worker 调用，重复调用无害）。
    pub fn remove(&self, task_id: &str) -> bool {
        self.lock().remove(task_id).is_some()
    }
}

impl Default for ProcessTable {
    fn default() -> Self {
        Self::new(8)
    }
}

/// 判断一组阶段里是否已经走到「执行」。
pub fn reached_run(stages: &[StageRecord]) -> bool {
    stages.iter().any(|s| s.stage == TaskStage::Run)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::sandbox::Sandbox;
    use crate::runner::NullSink;
    use jarvis_proto::StageStatus;
    use std::time::Duration;

    fn test_runner() -> Arc<Runner> {
        Arc::new(
            Runner::new(Sandbox::new(std::env::temp_dir()).with_timeout(Duration::from_secs(10)))
                .unwrap(),
        )
    }

    fn echo_cmd() -> (String, Vec<String>) {
        if cfg!(windows) {
            (
                "cmd".to_string(),
                vec!["/c".to_string(), "echo".to_string(), "hi".to_string()],
            )
        } else {
            ("echo".to_string(), vec!["hi".to_string()])
        }
    }

    fn sleep_cmd() -> (String, Vec<String>) {
        if cfg!(windows) {
            (
                "cmd".to_string(),
                vec!["/c".to_string(), "ping -n 10 127.0.0.1 > nul".to_string()],
            )
        } else {
            ("sh".to_string(), vec!["-c".to_string(), "sleep 10".to_string()])
        }
    }

    #[test]
    fn cancel_token_latches() {
        let t = CancelToken::new();
        assert!(!t.is_cancelled());
        t.cancel();
        assert!(t.is_cancelled());
        t.cancel(); // 重复取消无副作用
        assert!(t.is_cancelled());
    }

    #[tokio::test]
    async fn cancel_token_awaits() {
        let t = CancelToken::new();
        let t2 = t.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(20)).await;
            t2.cancel();
        });
        tokio::time::timeout(Duration::from_secs(2), t.cancelled())
            .await
            .expect("应在 2s 内被唤醒");
    }

    #[tokio::test]
    async fn already_cancelled_returns_immediately() {
        let t = CancelToken::new();
        t.cancel();
        tokio::time::timeout(Duration::from_millis(200), t.cancelled())
            .await
            .expect("已取消时应当立即返回");
    }

    #[tokio::test]
    async fn spawn_runs_and_clears_entry() {
        let table = Arc::new(ProcessTable::new(4));
        let (p, a) = echo_cmd();
        table
            .spawn("t1".into(), test_runner(), p, a, Arc::new(NullSink))
            .expect("应能登记");
        assert_eq!(table.list(), vec!["t1".to_string()]);

        // 等任务自己跑完并摘除登记。
        for _ in 0..100 {
            if table.is_empty() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        assert!(table.is_empty(), "任务结束后应自动摘除");
    }

    #[tokio::test]
    async fn duplicate_and_over_limit_are_rejected() {
        let table = Arc::new(ProcessTable::new(1));
        let (p, a) = sleep_cmd();
        table
            .spawn(
                "a".into(),
                test_runner(),
                p.clone(),
                a.clone(),
                Arc::new(NullSink),
            )
            .expect("第一条应成功");

        let dup = table.spawn("a".into(), test_runner(), p.clone(), a.clone(), Arc::new(NullSink));
        assert!(matches!(dup, Err(ExecError::DuplicateTask(_))), "{dup:?}");

        let full = table.spawn("b".into(), test_runner(), p, a, Arc::new(NullSink));
        assert!(matches!(full, Err(ExecError::CommandRejected(_))), "{full:?}");

        table.cancel("a").await;
    }

    #[tokio::test]
    async fn cancel_reports_pid_and_completed_stages() {
        let table = Arc::new(ProcessTable::new(4));
        let (p, a) = sleep_cmd();
        table
            .spawn("slow".into(), test_runner(), p, a, Arc::new(NullSink))
            .expect("应能登记");

        // 等 Accept 阶段落地、pid 回填。
        let mut pid = 0;
        for _ in 0..100 {
            if let Some((p, stages)) = table.snapshot("slow") {
                pid = p;
                if pid != 0 && !stages.is_empty() {
                    break;
                }
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        assert_ne!(pid, 0, "pid 应已回填");

        let out = table.cancel_with_snapshot("slow").await.expect("应能取消");
        assert_eq!(out.pid, pid);
        assert!(
            out.completed_stages.contains(&"AcceptStage".to_string()),
            "已完成阶段要保留：{:?}",
            out.completed_stages
        );
        assert!(table.is_empty(), "取消后必须立刻摘除登记");
        assert!(!table.cancel("slow").await, "重复取消返回 false");
    }

    #[tokio::test]
    async fn cancel_stops_long_command_quickly() {
        let table = Arc::new(ProcessTable::new(4));
        let (p, a) = sleep_cmd();
        table
            .spawn("s".into(), test_runner(), p, a, Arc::new(NullSink))
            .expect("应能登记");
        tokio::time::sleep(Duration::from_millis(300)).await;

        let started = std::time::Instant::now();
        assert!(table.cancel("s").await);
        // 进程本身由执行器 kill，这里只验证取消端不拖延。
        assert!(started.elapsed() < Duration::from_secs(2));
    }

    #[test]
    fn reached_run_detects_stage() {
        let empty: Vec<StageRecord> = Vec::new();
        assert!(!reached_run(&empty));
        let v = vec![StageRecord::new(TaskStage::Run, StageStatus::Ok, "x")];
        assert!(reached_run(&v));
    }
}

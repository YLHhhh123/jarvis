//! 插件调用的崩溃防护。
//!
//! # 为什么需要它
//!
//! 插件是第三方代码（用户写的、从市场装的）。一个 `panic!`、一次
//! `unwrap()` 失败、一个越界索引，在**同进程**里会让整条请求链断掉 ——
//! 严重的直接让进程退出。
//!
//! 那与「插件是可插拔的」这个前提矛盾：一个插件坏了，不该让整个
//! 决策部停摆。坏插件应该被隔离、被标记、被跳过，其余照常工作。
//!
//! # 为什么不做成 trait 包装（装饰器）
//!
//! 那要给每个 `PluginInstance` 变体包一层新类型，然后所有 `as_chat()` /
//! `as_tools()` 的调用点都要跟着改。改动面太大，而那些调用点本身是对的。
//!
//! 所以做成**调用点上的显式函数**：想防护的地方调 [`guard_async`] /
//! [`guard_sync`]，一眼能看出「这里防了」。
//!
//! # 为什么 `catch_unwind` 不能直接套 async
//!
//! `std::panic::catch_unwind` 要求闭包是 `UnwindSafe`。一个 `async` 函数
//! 调用返回的是 `Future`，它跨 `await` 时会持有 `&mut` 状态 ——
//! 那不是 `UnwindSafe` 的。硬套会编译失败，或者用 `AssertUnwindSafe`
//! 绕过检查，然后在真 panic 时留下半损坏状态。
//!
//! 正确做法是把 `Future` 丢进一个**独立的 task** 去跑：
//! `tokio::spawn` 里 panic 会被捕获成 `JoinError`，外层 `await` 拿到
//! `Result`。这样 panic 不会穿透到调用方。
//!
//! 代价是多一次 task 调度（微秒级），以及 Future 必须是 `Send + 'static`。
//! 后者对插件调用是天然成立的（它们的入参是 `Arc` 与 `Vec`）。

use std::future::Future;
use std::panic::AssertUnwindSafe;
use std::sync::atomic::{AtomicU64, Ordering};

/// 一次被拦下的 panic。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CaughtPanic {
    /// 哪个插件（或调用点）崩的。
    pub label: String,
    /// panic 的消息。拿不到时是 `"<非字符串的 panic payload>"`。
    pub message: String,
}

impl std::fmt::Display for CaughtPanic {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "插件 {:?} 触发了 panic：{}", self.label, self.message)
    }
}

impl std::error::Error for CaughtPanic {}

/// 从 `catch_unwind` 的 payload 里抠出人话。
///
/// # 为什么要处理三种情况
///
/// `panic!` 的参数可以是 `&str`、`String`，或者任意 `Box<dyn Any>`。
/// 只认 `&str` 会让 `panic!("{}", x)` 这类（展开成 `String`）变成
/// 「未知 panic」—— 那正好丢掉了最需要的信息。
pub fn panic_message(payload: Box<dyn std::any::Any + Send>) -> String {
    if let Some(s) = payload.downcast_ref::<&str>() {
        (*s).to_string()
    } else if let Some(s) = payload.downcast_ref::<String>() {
        s.clone()
    } else {
        "<非字符串的 panic payload>".to_string()
    }
}

/// 全局 panic 计数。
///
/// # 为什么要计数
///
/// 单次 panic 可以「记录并继续」；但一个插件连续崩十次说明它根本不可用，
/// 该被摘掉而不是每轮都白试一次。计数是这个判断的输入。
///
/// 用 `AtomicU64` 而不是 `Mutex<HashMap>`：每次 panic 都要累加，
/// 而 panic 本身已经在异常路径上了，不该再抢一把锁。
static PANIC_COUNT: AtomicU64 = AtomicU64::new(0);

/// 累计的 panic 次数（进程级）。
pub fn total_panics() -> u64 {
    PANIC_COUNT.load(Ordering::Relaxed)
}

/// 重置计数（测试用）。
#[doc(hidden)]
pub fn reset_panic_count() {
    PANIC_COUNT.store(0, Ordering::Relaxed);
    if let Some(b) = BREAKERS.get() {
        b.lock().unwrap_or_else(|e| e.into_inner()).clear();
    }
}

// ---------------------------------------------------------------------------
// 熔断器
// ---------------------------------------------------------------------------

/// 一个插件崩多少次后停止尝试。
///
/// # 为什么是 3 而不是 10
///
/// 模块文档原来写的是「连续崩十次」。改小了，因为：
///
/// - 一次对话里 LLM 会被调 3-8 次。崩十次意味着用户要白等两三轮才等到熔断。
/// - 一个插件能崩两次，第三次基本必崩 —— 那是代码缺陷，不是偶发。
///
/// 3 次是「确认不是偶发」与「别让用户等太久」的平衡点。
pub const BREAKER_THRESHOLD: u32 = 3;

/// 单个插件的熔断状态。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Breaker {
    /// 连续崩溃次数。
    failures: u32,
    /// 已熔断（不再尝试）。
    open: bool,
}

type BreakerMap = std::sync::Mutex<std::collections::HashMap<String, Breaker>>;

static BREAKERS: std::sync::OnceLock<BreakerMap> = std::sync::OnceLock::new();

fn breakers() -> &'static BreakerMap {
    BREAKERS.get_or_init(|| std::sync::Mutex::new(std::collections::HashMap::new()))
}

/// 这个插件是否已熔断。
///
/// 熔断后调用方应当**直接跳过**它，而不是再试一次。
pub fn is_broken(label: &str) -> bool {
    breakers()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .get(label)
        .is_some_and(|b| b.open)
}

/// 记一次失败；达到阈值就熔断。返回是否**本次**触发熔断。
fn record_failure(label: &str) -> bool {
    let mut map = breakers().lock().unwrap_or_else(|e| e.into_inner());
    let b = map.entry(label.to_string()).or_insert(Breaker {
        failures: 0,
        open: false,
    });
    b.failures = b.failures.saturating_add(1);
    if b.failures >= BREAKER_THRESHOLD && !b.open {
        b.open = true;
        tracing::error!(
            plugin = %label,
            failures = b.failures,
            "插件连续崩溃 {} 次，已熔断：后续调用直接跳过它",
            b.failures
        );
        return true;
    }
    false
}

/// 记一次成功：清零连续失败计数。
///
/// # 为什么成功要清零
///
/// 阈值判断的是「**连续**崩溃」。偶发一次、然后恢复正常，不该被累计到熔断。
/// 不清零的话，一个每天崩一次的插件跑三天就会被摘掉 —— 那不对。
fn record_success(label: &str) {
    let mut map = breakers().lock().unwrap_or_else(|e| e.into_inner());
    if let Some(b) = map.get_mut(label) {
        b.failures = 0;
    }
}

/// 查看某插件的连续失败次数（诊断 / 测试用）。
pub fn failure_count(label: &str) -> u32 {
    breakers()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .get(label)
        .map(|b| b.failures)
        .unwrap_or(0)
}

/// 当前已熔断的插件列表（诊断用）。
pub fn broken_plugins() -> Vec<String> {
    let map = breakers().lock().unwrap_or_else(|e| e.into_inner());
    let mut v: Vec<String> = map
        .iter()
        .filter(|(_, b)| b.open)
        .map(|(k, _)| k.clone())
        .collect();
    v.sort();
    v
}

/// 手动复位某个插件（运维接口：修好插件后不用重启）。
pub fn reset_breaker(label: &str) {
    breakers()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .remove(label);
}

/// 把一个 `Future` 丢进独立 task 跑，捕获其中的 panic。
///
/// # 用法
///
/// ```ignore
/// let text = guard_async("llm-openai", self.chat.chat_with_usage(&msgs))
///     .await
///     .map_err(|p| BrainError::Orchestration(p.to_string()))?;
/// ```
///
/// # 为什么不 `spawn_blocking`
///
/// 插件调用绝大多数是 `async` 的（HTTP 请求、文件 IO）。`spawn_blocking`
/// 是为同步阻塞代码准备的，用在这里会白白占一个 blocking 线程池名额。
///
/// # 什么时候会拿到 `Err`
///
/// - 插件代码 `panic!` —— 这就是我们要防的
/// - 插件代码 `abort()` —— **防不住**，那是进程级终止，`catch_unwind`
///   也拦不住。这一条要写进文档，否则用户会以为防护是全的。
pub async fn guard_async<F, T>(label: &str, fut: F) -> Result<T, CaughtPanic>
where
    F: Future<Output = T> + Send + 'static,
    T: Send + 'static,
{
    let label_owned = label.to_string();

    // 熔断后直接拒绝，不再 spawn —— 一个必崩的插件，每轮白试一次
    // 只是把「用户等一轮」变成「用户等三轮」。
    if is_broken(label) {
        return Err(CaughtPanic {
            label: label_owned,
            message: format!(
                "该插件已熔断（连续崩 {} 次），本次直接跳过。\
                 修好后调用 reset_breaker 复位，或重启服务。",
                BREAKER_THRESHOLD
            ),
        });
    }

    // 关键：直接 `spawn`，不套 `catch_unwind`。
    //
    // # 为什么这样就能抓到 panic
    //
    // tokio 的 task 在 poll 时自带 `catch_unwind`：一个 task 里 panic 了，
    // 它不会传播到调度器，而是被捕获成 `JoinError { is_panic() }`。
    // 所以「把 Future 扔进独立 task」这件事本身就完成了隔离。
    //
    // # 为什么不用 `FutureExt::catch_unwind`
    //
    // `futures` crate 的那个实现需要手写 `unsafe` 做 pin 投影，
    // 而本 crate 是 `#![forbid(unsafe_code)]`。走 spawn 不需要 unsafe。
    let handle = tokio::spawn(fut);

    match handle.await {
        Ok(v) => {
            // 成功一次就清零连续失败 —— 阈值判的是「连续」。
            record_success(label);
            Ok(v)
        }
        Err(join_err) => {
            let is_panic = join_err.is_panic();
            let msg = if is_panic {
                // `JoinError` 里的 payload 拿不到（tokio 不暴露），
                // 只能给一句「它崩了」。真实消息需要用户看 stderr。
                "插件 panic（具体消息见进程 stderr）".to_string()
            } else if join_err.is_cancelled() {
                "task 被取消".to_string()
            } else {
                join_err.to_string()
            };
            PANIC_COUNT.fetch_add(1, Ordering::Relaxed);
            let just_opened = record_failure(label);
            let p = CaughtPanic {
                label: label_owned,
                message: msg,
            };
            tracing::error!(
                plugin = %p.label,
                message = %p.message,
                is_panic,
                total = PANIC_COUNT.load(Ordering::Relaxed),
                consecutive = failure_count(label),
                just_opened,
                "插件调用失败已被隔离（这一轮按失败处理，进程继续）"
            );
            Err(p)
        }
    }
}

/// 同步版本的防护。
///
/// # 什么时候用它
///
/// `PluginInstance::registry()` / `dispatcher()` 这类**纯同步**取句柄的调用。
/// 它们不该 panic，但「不该」不等于「不会」—— 第三方实现里一个
/// `RwLock` 用错就会。
pub fn guard_sync<F, T>(label: &str, f: F) -> Result<T, CaughtPanic>
where
    F: FnOnce() -> T,
{
    if is_broken(label) {
        return Err(CaughtPanic {
            label: label.to_string(),
            message: format!(
                "该插件已熔断（连续崩 {} 次），本次直接跳过",
                BREAKER_THRESHOLD
            ),
        });
    }

    match std::panic::catch_unwind(AssertUnwindSafe(f)) {
        Ok(v) => {
            record_success(label);
            Ok(v)
        }
        Err(payload) => {
            PANIC_COUNT.fetch_add(1, Ordering::Relaxed);
            let just_opened = record_failure(label);
            let p = CaughtPanic {
                label: label.to_string(),
                message: panic_message(payload),
            };
            tracing::error!(
                plugin = %p.label,
                message = %p.message,
                total = PANIC_COUNT.load(Ordering::Relaxed),
                consecutive = failure_count(label),
                just_opened,
                "插件同步调用 panic 已被隔离"
            );
            Err(p)
        }
    }
}


#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;

    /// 串行锁：碰全局计数器 / 全局熔断表的测试必须互斥。
    ///
    /// # 为什么需要它
    ///
    /// `PANIC_COUNT` 与 `BREAKERS` 都是**进程级**全局状态（那是刻意的设计：
    /// 熔断状态必须跨调用共享，否则每次调用都是新状态，熔断就没意义）。
    ///
    /// 但测试并行跑时，一个测试的 `reset_panic_count()` 会把另一个
    /// 正在累加的计数器清零 —— 症状是「单独跑绿、一起跑偶发红」，
    /// 这类失败最难查，因为它不可复现。
    ///
    /// 解法：给这些测试一把互斥锁。`tokio::sync::Mutex` 而不是
    /// `std::sync::Mutex`，因为测试是 `#[tokio::test]`，持有
    /// std 的 guard 跨 await 会让 future 变 `!Send`。
    static GLOBAL_STATE_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

    #[tokio::test]
    async fn normal_future_passes_through() {
        let r = guard_async("ok-plugin", async { 42 }).await;
        assert_eq!(r.unwrap(), 42);
    }

    #[tokio::test]
    async fn panicking_future_is_caught() {
        let _guard = GLOBAL_STATE_LOCK.lock().await;
        reset_panic_count();
        let before = total_panics();
        let r = guard_async::<_, ()>("bad-plugin", async {
            panic!("插件内部炸了");
        })
        .await;

        let err = r.unwrap_err();
        assert_eq!(err.label, "bad-plugin");
        // 注意：spawn 之后拿不到 payload（tokio 不暴露），
        // 所以 message 是固定文案而不是原始 panic 文本。
        assert!(err.message.contains("panic"), "{}", err.message);
        assert!(total_panics() > before, "计数要增加");
    }

    #[test]
    fn panic_message_from_string_payload() {
        // `panic!("{}", x)` 展开成 String payload —— `panic_message` 要能拿到内容。
        // 注意：这条路只有 sync 的 guard_sync 会用到（async 走 JoinError 拿不到 payload）。
        let x = String::from("动态消息");
        let payload: Box<dyn std::any::Any + Send> = Box::new(x);
        assert_eq!(panic_message(payload), "动态消息");
    }

    #[tokio::test]
    async fn panic_does_not_kill_the_runtime() {
        // 最关键的一条：崩了之后同一运行时还能继续干活。
        let _guard = GLOBAL_STATE_LOCK.lock().await;
        reset_panic_count();
        let _ = guard_async::<_, ()>("boom", async { panic!("x") }).await;

        let after = guard_async("next", async { "still alive" }).await;
        assert_eq!(after.unwrap(), "still alive", "panic 不该影响后续调用");
    }

    #[tokio::test]
    async fn error_returning_future_is_not_a_panic() {
        // 插件正常返回 Err 不算 panic —— 不该污染计数。
        //
        // # 这里为什么用独立 label（一起踩过的坑）
        //
        // 原本用的是 `"p"`，而 `concurrent_panics_are_all_counted` 也用
        // `"p"` 连崩 8 次。`BREAKER_THRESHOLD` 是 3 —— 那条测试一跑完，
        // `"p"` 就已经在全局熔断表里了。于是这条测试拿到的是
        // 「已熔断，本次直接跳过」的 `Err`，`assert!(r.is_ok())` 随机失败。
        //
        // 症状是「单独跑必绿、全量跑约一半红」，红在一条看起来只是
        // 「返回 Err 不算 panic」的断言上 —— 与熔断毫无关系的样子。
        let r = guard_async("ok-returns-err", async { Ok::<&str, String>("v") }).await;
        // 插件返回 Ok 时 guard 透传，不该变成 CaughtPanic
        assert!(r.is_ok(), "正常返回不该被当成 panic");
        assert_eq!(r.unwrap().unwrap(), "v");
    }

    #[test]
    fn guard_sync_catches_panic() {
        // 用独立 label，避免与其他测试的熔断状态互相干扰。
        // 加阻塞锁：这条测试读全局 panic 计数的相对增量，
        // 别的测试重置计数器会让断言失败。
        let _guard = GLOBAL_STATE_LOCK.blocking_lock();
        let label = "sync-bad-isolated";
        reset_breaker(label);
        let before = total_panics();

        let r: Result<i32, CaughtPanic> = guard_sync(label, || panic!("同步炸了"));
        let err = r.unwrap_err();
        assert!(err.message.contains("同步炸了"), "{}", err.message);
        // 断言相对增量 —— 测试并行跑时别的测试也会累加全局计数。
        assert!(total_panics() > before, "计数要增加");

        reset_breaker(label);
    }

    #[test]
    fn guard_sync_passes_normal_value() {
        let r = guard_sync("ok", || 7);
        assert_eq!(r.unwrap(), 7);
    }

    #[test]
    fn panic_message_handles_unknown_payload() {
        // 非字符串 payload：不能 panic，要给个可读的占位。
        let payload: Box<dyn std::any::Any + Send> = Box::new(42u8);
        let msg = panic_message(payload);
        assert!(msg.contains("非字符串"), "{msg}");
    }

    #[test]
    fn display_is_actionable() {
        let p = CaughtPanic {
            label: "llm-openai".into(),
            message: "index out of bounds".into(),
        };
        let s = p.to_string();
        assert!(s.contains("llm-openai"), "{s}");
        assert!(s.contains("index out of bounds"), "{s}");
        assert!(s.contains("panic"), "{s}");
    }

    #[tokio::test]
    async fn concurrent_panics_are_all_counted() {
        let _guard = GLOBAL_STATE_LOCK.lock().await;
        // 并发 panic 不该丢计数。
        reset_panic_count();
        let mut hs = Vec::new();
        // label 用独有的 `"breaker-test-concurrent"`。
        //
        // # 为什么不能用 `"p"`
        //
        // 用了它会把 `"p"` 熔断（连崩 8 次 >> 阈值 3），而别的测试
        // 只要用同一个 label 就会被「直接跳过」—— 症状是那条测试
        // 随机失败，且失败信息与熔断毫无关系。测试的 label 必须唯一，
        // 这条是硬约定。
        for i in 0..8 {
            hs.push(tokio::spawn(async move {
                let _ = guard_async::<_, ()>("breaker-test-concurrent", async move {
                    panic!("boom {i}");
                })
                .await;
            }));
        }
        for h in hs {
            h.await.unwrap();
        }
        assert!(
            total_panics() >= 8,
            "8 次 panic 至少记 8 次（并发测试间可能累加）"
        );
        // 收尾：把这条测试自己熔断掉的 label 清掉，别留给后续测试。
        reset_breaker("breaker-test-concurrent");
    }

    // -----------------------------------------------------------------------
    // 熔断器
    // -----------------------------------------------------------------------

    /// 连续崩到阈值 → 熔断，之后**不再 spawn**（直接拒绝）。
    #[tokio::test]
    async fn consecutive_failures_open_the_breaker() {
        let _guard = GLOBAL_STATE_LOCK.lock().await;
        reset_panic_count();
        let label = "breaker-test-a";

        // 前两次：真的去跑，真的崩
        for i in 1..BREAKER_THRESHOLD {
            let r = guard_async::<_, ()>(label, async { panic!("boom") }).await;
            assert!(r.is_err(), "第 {i} 次应当失败");
            assert!(!is_broken(label), "还没到阈值，不该熔断");
            assert_eq!(failure_count(label), i, "失败次数要累计");
        }

        // 第三次：达到阈值，本次就熔断
        let r = guard_async::<_, ()>(label, async { panic!("boom") }).await;
        assert!(r.is_err());
        assert!(is_broken(label), "达到阈值后必须熔断");

        // 第四次：直接拒绝，消息里说清是熔断
        let r: Result<i32, CaughtPanic> = guard_async(label, async { 42 }).await;
        let err = r.unwrap_err();
        assert!(err.message.contains("熔断"), "{}", err.message);

        reset_breaker(label);
    }

    /// 熔断之后**不再执行插件代码**。
    ///
    /// # 这条是关键
    ///
    /// 只断言「返回 Err」不够 —— 返回 Err 也可能是「又崩了一次」。
    /// 用一个计数器证明那个 Future 压根没被 poll。
    #[tokio::test]
    async fn broken_breaker_does_not_run_the_future() {
        let _guard = GLOBAL_STATE_LOCK.lock().await;
        reset_panic_count();
        let label = "breaker-test-b";

        // 先把它崩到熔断
        for _ in 0..BREAKER_THRESHOLD {
            let _ = guard_async::<_, ()>(label, async { panic!("x") }).await;
        }
        assert!(is_broken(label));

        let ran = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let ran2 = ran.clone();
        let r: Result<i32, CaughtPanic> = guard_async(label, async move {
            ran2.store(true, std::sync::atomic::Ordering::Relaxed);
            1
        })
        .await;

        assert!(r.is_err(), "熔断后必须拒绝");
        assert!(
            !ran.load(std::sync::atomic::Ordering::Relaxed),
            "熔断后 Future 不该被 poll —— 那才是真正的跳过"
        );

        reset_breaker(label);
    }

    /// 成功一次就把连续失败清零 —— 阈值判的是「连续」，不是「累计」。
    #[tokio::test]
    async fn success_resets_consecutive_count() {
        let _guard = GLOBAL_STATE_LOCK.lock().await;
        reset_panic_count();
        let label = "breaker-test-c";

        // 崩两次（未到阈值）
        for _ in 0..(BREAKER_THRESHOLD - 1) {
            let _ = guard_async::<_, ()>(label, async { panic!("x") }).await;
        }
        assert_eq!(failure_count(label), BREAKER_THRESHOLD - 1);

        // 成功一次
        let ok = guard_async(label, async { 7 }).await;
        assert_eq!(ok.unwrap(), 7);
        assert_eq!(failure_count(label), 0, "成功要清零");
        assert!(!is_broken(label));

        reset_breaker(label);
    }

    /// 不同插件互不影响。
    #[tokio::test]
    async fn breakers_are_per_plugin() {
        let _guard = GLOBAL_STATE_LOCK.lock().await;
        reset_panic_count();
        let bad = "breaker-test-bad";
        let good = "breaker-test-good";

        for _ in 0..BREAKER_THRESHOLD {
            let _ = guard_async::<_, ()>(bad, async { panic!("x") }).await;
        }
        assert!(is_broken(bad));
        assert!(!is_broken(good), "别的插件不该被牵连");

        let ok = guard_async(good, async { "fine" }).await;
        assert_eq!(ok.unwrap(), "fine");

        reset_breaker(bad);
    }

    /// sync 版也熔断。
    ///
    /// # 为什么用阻塞锁而不是 await
    ///
    /// 这是 `#[test]` 不是 `#[tokio::test]`，没有异步运行时可用。
    /// 用 `blocking_lock()` 拿同一把锁 —— 语义一致（互斥），
    /// 只是等待方式不同。
    #[test]
    fn guard_sync_also_opens_breaker() {
        let _guard = GLOBAL_STATE_LOCK.blocking_lock();
        reset_panic_count();
        let label = "breaker-test-sync";
        for _ in 0..BREAKER_THRESHOLD {
            let _ = guard_sync::<_, ()>(label, || panic!("x"));
        }
        assert!(is_broken(label));
        let r: Result<i32, CaughtPanic> = guard_sync(label, || 1);
        assert!(r.is_err());
        assert!(r.unwrap_err().message.contains("熔断"));
        reset_breaker(label);
    }

    /// broken_plugins 能列出全部已熔断的。
    ///
    /// # 为什么不用 `reset_panic_count()`
    ///
    /// 那个函数重置的是**全局**计数器。测试并行跑时，
    /// 别的测试正在累加它 —— 重置会让它们的断言（「计数要增加」）失败。
    ///
    /// 这条测试其实**不需要**重置计数：它验的是
    /// 「熔断后 broken_plugins 能列出来」，与 panic 总数无关。
    /// 早先那行是多余的，去掉之后并行跑就稳了。
    ///
    /// # 为什么要用独有的 label
    ///
    /// `bp-x` / `bp-y` 只在这条测试里出现。若与别的测试共用 label，
    /// 对方的 `reset_breaker` 会把我们的熔断状态清掉，
    /// 断言就会随机失败 —— 这类「偶尔红一次」最难查。
    #[test]
    fn broken_plugins_lists_them() {
        // 与同模块其他改全局状态的测试串行 —— 见 `GLOBAL_STATE_LOCK` 的文档。
        //
        // # 这条锁是补上去的（一起踩过的坑）
        //
        // 这个测试原本不拿锁，理由是「它只用 bp-x / bp-y 两个独有 label，
        // 与别人不共享状态」。但 `BREAKERS` 是**一张全局表**，而
        // `record_failure` 里那句 `map.entry(...).or_insert(...)` 与
        // `reset_breaker` 的 `map.remove(...)` 在同一张表上竞争：
        // 别的测试反复 `reset_breaker` 时会与这里的三次 panic 交错，
        // 表现是「单独跑必绿、并行跑约一半概率红」，红在
        // `is_broken(name)` 这个断言上 —— 而它看起来完全不该失败。
        //
        // 拿同一把锁之后这条就确定性地绿了。代价是这条测试会等其他
        // 全局状态测试跑完（毫秒级）。
        let _guard = GLOBAL_STATE_LOCK.blocking_lock();
        for name in ["bp-x", "bp-y"] {
            // 先清一遍：万一上一轮（或别的用例）留下了状态
            reset_breaker(name);
            for _ in 0..BREAKER_THRESHOLD {
                let _ = guard_sync::<_, ()>(name, || panic!("x"));
            }
            // 确认真的熔断了 —— 否则下面的断言失败会分不清是
            // 「broken_plugins 有问题」还是「熔断没触发」
            assert!(is_broken(name), "{name} 应当已熔断");
        }
        let list = broken_plugins();
        assert!(list.contains(&"bp-x".to_string()), "{list:?}");
        assert!(list.contains(&"bp-y".to_string()), "{list:?}");
        reset_breaker("bp-x");
        reset_breaker("bp-y");
    }
}

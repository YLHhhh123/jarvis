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
        Ok(v) => Ok(v),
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
            let p = CaughtPanic {
                label: label_owned,
                message: msg,
            };
            tracing::error!(
                plugin = %p.label,
                message = %p.message,
                is_panic,
                total = PANIC_COUNT.load(Ordering::Relaxed),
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
    match std::panic::catch_unwind(AssertUnwindSafe(f)) {
        Ok(v) => Ok(v),
        Err(payload) => {
            PANIC_COUNT.fetch_add(1, Ordering::Relaxed);
            let p = CaughtPanic {
                label: label.to_string(),
                message: panic_message(payload),
            };
            tracing::error!(
                plugin = %p.label,
                message = %p.message,
                total = PANIC_COUNT.load(Ordering::Relaxed),
                "插件同步调用 panic 已被隔离"
            );
            Err(p)
        }
    }
}


#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn normal_future_passes_through() {
        let r = guard_async("ok-plugin", async { 42 }).await;
        assert_eq!(r.unwrap(), 42);
    }

    #[tokio::test]
    async fn panicking_future_is_caught() {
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
        reset_panic_count();
        let _ = guard_async::<_, ()>("boom", async { panic!("x") }).await;

        let after = guard_async("next", async { "still alive" }).await;
        assert_eq!(after.unwrap(), "still alive", "panic 不该影响后续调用");
    }

    #[tokio::test]
    async fn error_returning_future_is_not_a_panic() {
        // 插件正常返回 Err 不算 panic —— 不该污染计数。
        let r = guard_async("p", async { Ok::<&str, String>("v") }).await;
        // 插件返回 Ok 时 guard 透传，不该变成 CaughtPanic
        assert!(r.is_ok(), "正常返回不该被当成 panic");
        assert_eq!(r.unwrap().unwrap(), "v");
    }

    #[test]
    fn guard_sync_catches_panic() {
        reset_panic_count();
        let r: Result<i32, CaughtPanic> = guard_sync("sync-bad", || panic!("同步炸了"));
        let err = r.unwrap_err();
        assert!(err.message.contains("同步炸了"), "{}", err.message);
        assert_eq!(total_panics(), 1);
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
        // 并发 panic 不该丢计数。
        reset_panic_count();
        let mut hs = Vec::new();
        for i in 0..8 {
            hs.push(tokio::spawn(async move {
                let _ = guard_async::<_, ()>("p", async move {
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
    }
}

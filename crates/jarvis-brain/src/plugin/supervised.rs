//! 带重启的远程 provider：宿主死了就再起一个。
//!
//! # 这个模块解决什么
//!
//! [`RemoteChatProvider`] 管的是**一次**宿主生命：起进程、握手、
//! 请求、发现它死了就报错。它诚实地反映「这一次宿主没了」，
//! 但它不会自己再起一个。
//!
//! 结果是：宿主因为任何原因退出（`abort()`、OOM、被 OOM killer 干掉、
//! 用户手滑 `kill`），整个对话功能就永久失效，直到重启整个服务。
//!
//! 这层 `SupervisedChatProvider` 补上这一段：宿主死了，退避几秒，
//! 再起一个。重启次数有上限 —— 一个反复崩溃的宿主不该被无限重启
//! （那是掩盖问题，不是解决问题）。
//!
//! # 为什么分两层而不是把重启塞进 `RemoteChatProvider`
//!
//! `RemoteChatProvider` 的语义是「我连着一个宿主」。让它同时管重启，
//! 它的状态就变成「可能连着一个，也可能在等重启」—— 每个方法都要
//! 处理「现在没宿主」这个中间态，代码会乱。
//!
//! 分层之后：内层只管「连着的这个还活着吗」，外层只管「该不该再起一个」。
//! 两层的测试也能分开写 —— 内层的测试不需要等退避计时。
//!
//! # 重启策略
//!
//! 指数退避：1s → 2s → 4s → 8s，上限 8s。连续失败 5 次后放弃，
//! 之后每次调用直接报错（不再尝试重启）。
//!
//! 为什么不是「无限重启」：一个启动就崩的宿主（比如配置写错了）
//! 无限重启只会刷日志、占 CPU，而问题不会自己好。5 次足够区分
//! 「偶发崩溃」与「根本起不来」。

use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use serde_json::Value;
use tokio::sync::Mutex;

use crate::llm::types::Message;
use crate::plugin::remote::RemoteChatProvider;
use crate::plugin::{ChatProvider, Result};

/// 重启策略。
#[derive(Debug, Clone)]
pub struct RestartPolicy {
    /// 连续失败多少次后放弃。
    ///
    /// 「连续」指「没有一次成功调用」。一旦有一次请求成功，
    /// 计数归零 —— 那证明宿主能干活，之前的崩溃是偶发。
    pub max_restarts: u32,
    /// 首次退避时长。之后每次翻倍。
    pub initial_backoff: Duration,
    /// 退避上限。
    pub max_backoff: Duration,
}

impl Default for RestartPolicy {
    fn default() -> Self {
        Self {
            max_restarts: 5,
            initial_backoff: Duration::from_secs(1),
            max_backoff: Duration::from_secs(8),
        }
    }
}

impl RestartPolicy {
    /// 第 `n` 次（从 0 起）重启该等多久。
    ///
    /// 1s → 2s → 4s → 8s → 8s ...
    fn backoff_for(&self, n: u32) -> Duration {
        let factor = 1u32.checked_shl(n.min(16)).unwrap_or(u32::MAX);
        self.initial_backoff
            .saturating_mul(factor)
            .min(self.max_backoff)
    }
}

/// 起一个宿主所需的全部信息（重启时要用）。
#[derive(Debug, Clone)]
struct SpawnSpec {
    program: String,
    args: Vec<String>,
    wants: Vec<String>,
}

/// 带自动重启的 provider。
///
/// 对外是 `ChatProvider`，与 [`RemoteChatProvider`] 完全同形 ——
/// 上层拿到的还是那个 trait object，不需要知道下面有几层。
pub struct SupervisedChatProvider {
    /// 当前活着的宿主。`None` = 还没起或已放弃重启。
    current: Mutex<Option<Arc<RemoteChatProvider>>>,
    /// 起宿主需要的参数（重启时复用）。
    spec: SpawnSpec,
    /// 重启策略。
    policy: RestartPolicy,
    /// 连续失败次数（成功一次归零）。
    consecutive_failures: Mutex<u32>,
    /// 累计重启次数（只增不减，用于观测）。
    total_restarts: Arc<std::sync::atomic::AtomicU64>,
    /// 是否已放弃重启。
    ///
    /// 与 `consecutive_failures >= max_restarts` 等价，但单独存一个
    /// 布尔值让「放弃」这件事在类型上可见 —— 放弃之后每次调用都
    /// 立刻报错，不再尝试起进程。
    given_up: Arc<std::sync::atomic::AtomicBool>,
}

impl std::fmt::Debug for SupervisedChatProvider {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SupervisedChatProvider")
            .field("given_up", &self.given_up.load(std::sync::atomic::Ordering::Relaxed))
            .field(
                "total_restarts",
                &self.total_restarts.load(std::sync::atomic::Ordering::Relaxed),
            )
            .finish()
    }
}

impl SupervisedChatProvider {
    /// 起第一个宿主并握手。
    pub async fn spawn(
        program: impl Into<String>,
        args: &[String],
        wants: Vec<String>,
        policy: RestartPolicy,
    ) -> Result<Self> {
        let spec = SpawnSpec {
            program: program.into(),
            args: args.to_vec(),
            wants,
        };

        let first = RemoteChatProvider::spawn(&spec.program, &spec.args, spec.wants.clone()).await?;

        Ok(Self {
            current: Mutex::new(Some(Arc::new(first))),
            spec,
            policy,
            consecutive_failures: Mutex::new(0),
            total_restarts: Arc::new(std::sync::atomic::AtomicU64::new(0)),
            given_up: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        })
    }

    /// 累计重启次数（观测用）。
    pub fn total_restarts(&self) -> u64 {
        self.total_restarts
            .load(std::sync::atomic::Ordering::Relaxed)
    }

    /// 是否已放弃重启。
    pub fn has_given_up(&self) -> bool {
        self.given_up.load(std::sync::atomic::Ordering::Relaxed)
    }

    /// 拿一份重启计数的共享句柄。
    ///
    /// # 为什么要交出去
    ///
    /// `/v1/health` 要报「重启了多少次」。如果只在装配期读一次
    /// `total_restarts()` 存成数字，那之后的重启全都看不到 ——
    /// 报的是一个永远不变的 0，比不报更糟（它看起来像「从没重启过」，
    /// 而实际可能是「一直在重启」）。
    ///
    /// 交出同一个 `Arc<AtomicU64>`，读到的永远是当前值。
    pub fn restarts_flag(&self) -> Arc<std::sync::atomic::AtomicU64> {
        // 内部是裸 AtomicU64 而不是 Arc —— 为了能交出去，这里改成 Arc 包装。
        // 见下面的字段调整说明。
        Arc::clone(&self.total_restarts)
    }

    /// 拿一份「已放弃」标记的共享句柄。
    pub fn given_up_flag(&self) -> Arc<std::sync::atomic::AtomicBool> {
        Arc::clone(&self.given_up)
    }

    /// 拿一个能用的宿主。必要时重启。
    ///
    /// # 这个函数是整层的核心
    ///
    /// 三条路径：
    /// 1. 当前宿主活着 → 直接返回（绝大多数情况）
    /// 2. 当前宿主死了 → 退避后重启，成功则返回新的
    /// 3. 已放弃 / 重启失败 → 报错，说清是哪一步不行
    async fn ensure_alive(&self) -> Result<Arc<RemoteChatProvider>> {
        // 已放弃：不再尝试
        if self.has_given_up() {
            return Err(crate::BrainError::Orchestration(format!(
                "插件宿主连续失败 {} 次，已放弃重启；需要人工介入或重启服务",
                self.policy.max_restarts
            )));
        }

        let mut guard = self.current.lock().await;

        // 路径 1：活着就直接用
        if let Some(p) = guard.as_ref() {
            if !p.is_dead() {
                return Ok(Arc::clone(p));
            }
        }

        // 路径 2：死了，重启
        let attempt = *self.consecutive_failures.lock().await;
        let wait = self.policy.backoff_for(attempt);

        tracing::warn!(
            attempt = attempt + 1,
            max = self.policy.max_restarts,
            wait_ms = wait.as_millis() as u64,
            "插件宿主已死，准备重启"
        );

        // 先释放锁再等 —— 持有锁跨 await 会阻塞其他调用方，
        // 而它们本来也该一起等这一次重启的结果。
        drop(guard);
        tokio::time::sleep(wait).await;
        guard = self.current.lock().await;

        // 等的时候可能别人已经重启好了（并发调用会同时走到这里）
        if let Some(p) = guard.as_ref() {
            if !p.is_dead() {
                return Ok(Arc::clone(p));
            }
        }

        // 真的起一个新的
        match RemoteChatProvider::spawn(&self.spec.program, &self.spec.args, self.spec.wants.clone())
            .await
        {
            Ok(fresh) => {
                let n = self
                    .total_restarts
                    .fetch_add(1, std::sync::atomic::Ordering::Relaxed)
                    + 1;
                tracing::info!(
                    host = fresh.host_id(),
                    total_restarts = n,
                    "插件宿主已重启"
                );
                let arc = Arc::new(fresh);
                *guard = Some(Arc::clone(&arc));
                Ok(arc)
            }
            Err(e) => {
                let mut fails = self.consecutive_failures.lock().await;
                *fails += 1;
                let n = *fails;
                drop(fails);

                // 到了上限就标记放弃 —— 之后每次调用直接报错，
                // 不再每次都等退避 + 尝试起进程。
                if n >= self.policy.max_restarts {
                    self.given_up
                        .store(true, std::sync::atomic::Ordering::Relaxed);
                    tracing::error!(
                        failures = n,
                        "插件宿主连续重启失败达到上限，停止重启"
                    );
                }

                Err(crate::BrainError::Orchestration(format!(
                    "重启插件宿主失败（第 {n}/{} 次）：{e}",
                    self.policy.max_restarts
                )))
            }
        }
    }

    /// 记一次成功 —— 连续失败计数归零。
    ///
    /// # 为什么成功要归零
    ///
    /// 「连续失败 5 次」的判据是「没有任何一次成功」。一个宿主
    /// 每天偶发崩一次、但每次重启后都能正常干活，那它是**健康**的，
    /// 不该在第 5 天被放弃。
    async fn record_success(&self) {
        let mut fails = self.consecutive_failures.lock().await;
        if *fails > 0 {
            tracing::info!(was = *fails, "插件宿主恢复正常，失败计数归零");
            *fails = 0;
        }
    }
}

#[async_trait]
impl ChatProvider for SupervisedChatProvider {
    async fn chat(&self, messages: &[Message]) -> Result<String> {
        let host = self.ensure_alive().await?;
        let r = host.chat(messages).await;
        if r.is_ok() {
            self.record_success().await;
        }
        r
    }

    async fn chat_json_value(&self, messages: &[Message]) -> Result<Value> {
        let host = self.ensure_alive().await?;
        let r = host.chat_json_value(messages).await;
        if r.is_ok() {
            self.record_success().await;
        }
        r
    }

    async fn chat_with_usage(
        &self,
        messages: &[Message],
    ) -> Result<(String, crate::kernel::stats::LlmUsage)> {
        let host = self.ensure_alive().await?;
        let r = host.chat_with_usage(messages).await;
        if r.is_ok() {
            self.record_success().await;
        }
        r
    }

    async fn chat_json_value_with_usage(
        &self,
        messages: &[Message],
    ) -> Result<(Value, crate::kernel::stats::LlmUsage)> {
        let host = self.ensure_alive().await?;
        let r = host.chat_json_value_with_usage(messages).await;
        if r.is_ok() {
            self.record_success().await;
        }
        r
    }

    fn model(&self) -> String {
        // 不阻塞地读 —— `model()` 是同步方法，不能 await 拿锁。
        // 用 `try_lock`：拿不到就返回一个通用名字。
        //
        // 这不是妥协：`model()` 只用于日志与 `/v1/health` 展示，
        // 偶尔返回 "remote-plugin" 不影响任何功能。为了它引入
        // 一个阻塞锁不值得（可能死锁）。
        match self.current.try_lock() {
            Ok(g) => match g.as_ref() {
                Some(p) => p.model(),
                None => "remote-plugin".into(),
            },
            Err(_) => "remote-plugin".into(),
        }
    }

    fn name(&self) -> &str {
        "supervised-remote-plugin"
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 退避序列：1s → 2s → 4s → 8s，之后封顶。
    ///
    /// # 为什么这条重要
    ///
    /// 退避算错（比如忘了封顶）会导致第 20 次重启等 11 天。
    /// 那比不重启还糟 —— 调用会挂在那里直到超时。
    #[test]
    fn backoff_doubles_and_caps() {
        let p = RestartPolicy::default();
        assert_eq!(p.backoff_for(0), Duration::from_secs(1));
        assert_eq!(p.backoff_for(1), Duration::from_secs(2));
        assert_eq!(p.backoff_for(2), Duration::from_secs(4));
        assert_eq!(p.backoff_for(3), Duration::from_secs(8));
        // 封顶：再往后都是 8s
        assert_eq!(p.backoff_for(4), Duration::from_secs(8));
        assert_eq!(p.backoff_for(100), Duration::from_secs(8), "必须封顶");
    }

    /// 极端参数不该 panic 或溢出。
    #[test]
    fn backoff_survives_extreme_attempt_numbers() {
        let p = RestartPolicy {
            max_restarts: 5,
            initial_backoff: Duration::from_millis(1),
            max_backoff: Duration::from_secs(60),
        };
        // u32::MAX 次 —— 用 checked_shl 会溢出，必须被 min(16) 挡住
        let d = p.backoff_for(u32::MAX);
        assert_eq!(d, Duration::from_secs(60), "不该 panic，且要封顶");
    }

    /// 放弃之后不再尝试起进程。
    ///
    /// # 这条是行为契约
    ///
    /// 「放弃」若只是计数到上限但每次调用还去试一次，那等于没放弃 ——
    /// 每次调用仍要等退避（最长 8 秒），用户体验与崩溃没区别。
    #[tokio::test]
    async fn given_up_fails_fast_without_spawning() {
        // 直接构造一个「已放弃」的实例：program 指向不存在的路径，
        // 若它真去 spawn 会失败得很慢，快失败就证明没去 spawn。
        let s = SupervisedChatProvider {
            current: Mutex::new(None),
            spec: SpawnSpec {
                program: "/nonexistent/binary".into(),
                args: vec![],
                wants: vec![],
            },
            policy: RestartPolicy::default(),
            consecutive_failures: Mutex::new(5),
            total_restarts: Arc::new(std::sync::atomic::AtomicU64::new(0)),
            given_up: Arc::new(std::sync::atomic::AtomicBool::new(true)),
        };

        let t0 = std::time::Instant::now();
        let r = s.chat(&[Message {
            role: "user".into(),
            content: "x".into(),
        }]).await;
        let elapsed = t0.elapsed();

        assert!(r.is_err(), "放弃之后必须报错");
        let msg = format!("{}", r.unwrap_err());
        assert!(msg.contains("放弃重启"), "要说清是放弃了: {msg}");
        assert!(
            elapsed < Duration::from_millis(100),
            "必须快失败（没去 spawn、没等退避），实际 {elapsed:?}"
        );
    }

    /// 没放弃但当前宿主是 `None`：应当尝试起进程，失败则计数 +1。
    #[tokio::test]
    async fn spawn_failure_increments_counter() {
        let s = SupervisedChatProvider {
            current: Mutex::new(None),
            spec: SpawnSpec {
                program: "/nonexistent/binary".into(),
                args: vec![],
                wants: vec![],
            },
            policy: RestartPolicy {
                max_restarts: 3,
                // 退避压到极短，测试不用真等
                initial_backoff: Duration::from_millis(1),
                max_backoff: Duration::from_millis(2),
            },
            consecutive_failures: Mutex::new(0),
            total_restarts: Arc::new(std::sync::atomic::AtomicU64::new(0)),
            given_up: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        };

        let r = s.ensure_alive().await;
        assert!(r.is_err(), "起不存在的程序必须失败");

        assert_eq!(
            *s.consecutive_failures.lock().await,
            1,
            "失败一次计数应当是 1"
        );
        assert!(!s.has_given_up(), "才 1 次，不该放弃");
        assert_eq!(s.total_restarts(), 0, "重启成功才计数");
    }

    /// 连续失败到上限 → 放弃。
    #[tokio::test]
    async fn reaching_max_restarts_gives_up() {
        let s = SupervisedChatProvider {
            current: Mutex::new(None),
            spec: SpawnSpec {
                program: "/nonexistent/binary".into(),
                args: vec![],
                wants: vec![],
            },
            policy: RestartPolicy {
                max_restarts: 2,
                initial_backoff: Duration::from_millis(1),
                max_backoff: Duration::from_millis(2),
            },
            consecutive_failures: Mutex::new(0),
            total_restarts: Arc::new(std::sync::atomic::AtomicU64::new(0)),
            given_up: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        };

        let _ = s.ensure_alive().await; // 1 次
        assert!(!s.has_given_up(), "1 < 2，还不该放弃");

        let _ = s.ensure_alive().await; // 2 次 → 到上限
        assert!(s.has_given_up(), "2 >= 2，应当放弃");
    }

    /// 成功一次就把连续失败清零。
    ///
    /// # 为什么这是必须的
    ///
    /// 判据是「**连续**失败」而不是「累计」。一个每天偶发崩一次、
    /// 但重启后都能干活的宿主是健康的 —— 累计计数会让它第 5 天
    /// 被误判为「起不来」而永久放弃。
    #[tokio::test]
    async fn success_resets_failure_count() {
        let s = SupervisedChatProvider {
            current: Mutex::new(None),
            spec: SpawnSpec {
                program: "/nonexistent".into(),
                args: vec![],
                wants: vec![],
            },
            policy: RestartPolicy::default(),
            consecutive_failures: Mutex::new(4), // 已经失败 4 次
            total_restarts: Arc::new(std::sync::atomic::AtomicU64::new(0)),
            given_up: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        };

        assert_eq!(*s.consecutive_failures.lock().await, 4);
        s.record_success().await;
        assert_eq!(
            *s.consecutive_failures.lock().await,
            0,
            "成功一次必须归零"
        );
    }

    /// `model()` 在拿不到锁时不该阻塞或 panic。
    #[tokio::test]
    async fn model_does_not_block_when_locked() {
        let s = SupervisedChatProvider {
            current: Mutex::new(None),
            spec: SpawnSpec {
                program: "x".into(),
                args: vec![],
                wants: vec![],
            },
            policy: RestartPolicy::default(),
            consecutive_failures: Mutex::new(0),
            total_restarts: Arc::new(std::sync::atomic::AtomicU64::new(0)),
            given_up: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        };

        // 先占住锁
        let guard = s.current.lock().await;
        let t0 = std::time::Instant::now();
        let m = s.model();
        let elapsed = t0.elapsed();

        assert_eq!(m, "remote-plugin", "拿不到锁时返回通用名");
        assert!(
            elapsed < Duration::from_millis(50),
            "不该阻塞，实际 {elapsed:?}"
        );
        drop(guard);
    }
}

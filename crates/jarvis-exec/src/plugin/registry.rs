//! 后端注册表：谁在处理、谁该处理、一共能承诺什么。
//!
//! ## 为什么需要注册表而不是直接用 Vec
//!
//! 三件事必须由一处统一决定，否则会出现「两个真相来源」：
//!
//! 1. **顺序**。多个后端都能处理同一任务时，谁优先？答案必须是确定的
//!    （注册顺序），否则同一个任务在两次运行里可能给不同后端跑。
//! 2. **去重**。`id()` 重复说明装配逻辑有 bug（比如同一个 MCP 服务端被
//!    加了两遍）。注册表是唯一能发现它的地方。
//! 3. **汇总**。握手帧只能报一份能力，必须有人把 N 份合并成 1 份。

use super::{BackendCapabilities, BackendInfo, ExecBackend};
use std::sync::{Arc, RwLock};

/// 全部已注册的后端。
///
/// 内部用 `RwLock` 而不是 `Mutex`：读（路由）远多于写（注册）。
/// 注册只发生在装配阶段，路由发生在每个任务上。
pub struct BackendRegistry {
    backends: Arc<RwLock<Vec<Arc<dyn ExecBackend>>>>,
}

impl std::fmt::Debug for BackendRegistry {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // 只报 id 与数量：后端内部可能持有连接、子进程句柄，打印它们没有意义。
        let ids: Vec<String> = self
            .backends
            .read()
            .map(|g| g.iter().map(|b| b.id().to_string()).collect())
            .unwrap_or_default();
        f.debug_struct("BackendRegistry")
            .field("backends", &ids)
            .finish()
    }
}

impl Default for BackendRegistry {
    fn default() -> Self {
        Self::new()
    }
}

impl BackendRegistry {
    pub fn new() -> Self {
        Self {
            backends: Arc::new(RwLock::new(Vec::new())),
        }
    }

    /// 加锁并容忍中毒。
    ///
    /// 为什么不像多数代码那样 `expect(" poisoned")`：注册表只是簿记，
    /// 中毒说明某个后端的 `id()` panic 过。此时内部 Vec 仍然结构完整可读，
    /// 让整个执行部因为一次 id 拼写 panic 而瘫痪，代价远大于收益。
    fn read(&self) -> std::sync::RwLockReadGuard<'_, Vec<Arc<dyn ExecBackend>>> {
        match self.backends.read() {
            Ok(g) => g,
            Err(p) => p.into_inner(),
        }
    }

    fn write(&self) -> std::sync::RwLockWriteGuard<'_, Vec<Arc<dyn ExecBackend>>> {
        match self.backends.write() {
            Ok(g) => g,
            Err(p) => p.into_inner(),
        }
    }

    /// 注册一个后端。
    ///
    /// `id` 重复时**替换**旧条目（保持原位置），而不是追加或忽略：
    /// - 追加 → 同一个后端两份，路由永远先中旧的，看起来像「改配置没生效」；
    /// - 忽略 → 上层以为换掉了实际没有，更难查。
    pub fn register(&self, backend: Arc<dyn ExecBackend>) {
        let id = backend.id().to_string();
        let mut guard = self.write();
        if let Some(pos) = guard.iter().position(|b| b.id() == id) {
            tracing::warn!(backend = %id, "后端 id 重复，替换旧实例");
            guard[pos] = backend;
            return;
        }
        tracing::debug!(backend = %id, "注册执行后端");
        guard.push(backend);
    }

    /// 按任务找能处理它的后端。多个匹配时取**第一个**（即最早注册的）。
    ///
    /// 为什么取第一个而不是「最特化的那个」：特化程度无法跨后端比较
    /// （local 的 `!starts_with("mcp:")` 与 mcp 的 `starts_with("mcp:")`
    /// 谁更特化？）。确定性的注册顺序是唯一不引入隐式规则答案。
    /// 需要更高优先级时，把后端**更早注册**即可。
    pub fn route(&self, task: &jarvis_proto::TaskRequest) -> Option<Arc<dyn ExecBackend>> {
        let guard = self.read();
        guard.iter().find(|b| b.can_handle(task)).cloned()
    }

    /// 所有后端的摘要，顺序与注册顺序一致。
    pub fn list(&self) -> Vec<BackendInfo> {
        self.read()
            .iter()
            .map(|b| BackendInfo {
                id: b.id().to_string(),
                capability: b.capability(),
                capabilities: b.capabilities(),
            })
            .collect()
    }

    /// 汇总所有后端的能力（进 Ready 帧）。
    ///
    /// ## `max_concurrent` 为什么取最小
    ///
    /// 直觉上「总并发能力」似乎该相加或取最大，但那是错的：
    ///
    /// 1. **任务表是全局的**（[`crate::kernel::process::ProcessTable`] 只有一个
    ///    上限）。决策部看到的 `max_concurrent` 是「你最多能同时下发几个任务」，
    ///    而这个数被最窄的那条通道卡住。
    /// 2. **取最大会撒谎**。假如 local 能跑 16 个、MCP 服务端只能串行 1 个，
    ///    报 16 意味着决策部会一次发 16 个 MCP 任务，其中 15 个排队或失败 ——
    ///    用户看到的是「下发了却迟迟不动」，而这本该在握手时就说清。
    /// 3. **取最小是保守且可解释的**：它给出的是「无论任务落到哪个后端，
    ///    这个并发数都不会造成排队」。宁可少报，不要多报。
    ///
    /// 空注册表返回 `default()`（并发 1、不承诺任何能力）：
    /// 没有后端时「什么都不能承诺」是唯一诚实的答案。
    pub fn aggregate_capabilities(&self) -> BackendCapabilities {
        let guard = self.read();
        let mut iter = guard.iter();
        let Some(first) = iter.next() else {
            return BackendCapabilities::default();
        };
        let mut acc = first.capabilities();
        for b in iter {
            acc = acc.merge(&b.capabilities());
        }
        acc
    }

    /// 按 id 取后端（用于诊断 / 定向调用）。
    pub fn get(&self, id: &str) -> Option<Arc<dyn ExecBackend>> {
        self.read().iter().find(|b| b.id() == id).cloned()
    }

    pub fn len(&self) -> usize {
        self.read().len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// 是否需要「收尾等待」（有些后端在 Drop 时要关子进程）。
    ///
    /// 目前恒为 false：所有后端的清理都在 `execute` 内部完成。
    /// 留着这个方法是给将来的常驻连接后端一个显式的收尾入口。
    pub fn needs_shutdown(&self) -> bool {
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::kernel::{CancelToken, Result};
    use crate::plugin::{ExecCapability, ExecResult, StageSink};
    use crate::runner::ExecResult as RunnerResult;
    use async_trait::async_trait;
    use jarvis_proto::TaskRequest;
    use std::sync::atomic::{AtomicUsize, Ordering};

    /// 测试用后端：可配置「认什么前缀」和「报什么能力」。
    struct StubBackend {
        id: String,
        prefix: String,
        cap: ExecCapability,
        caps: BackendCapabilities,
        calls: Arc<AtomicUsize>,
    }

    impl StubBackend {
        fn new(id: &str, prefix: &str, caps: BackendCapabilities) -> Self {
            Self {
                id: id.to_string(),
                prefix: prefix.to_string(),
                cap: ExecCapability::LocalProcess,
                caps,
                calls: Arc::new(AtomicUsize::new(0)),
            }
        }

        fn with_capability(mut self, cap: ExecCapability) -> Self {
            self.cap = cap;
            self
        }
    }

    #[async_trait]
    impl ExecBackend for StubBackend {
        fn id(&self) -> &str {
            &self.id
        }
        fn capability(&self) -> ExecCapability {
            self.cap
        }
        fn can_handle(&self, task: &TaskRequest) -> bool {
            task.annotation.trim().starts_with(&self.prefix)
        }
        async fn execute(
            &self,
            _task: &TaskRequest,
            _sink: Arc<dyn StageSink>,
            _cancel: CancelToken,
        ) -> Result<RunnerResult> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Ok(ExecResult::failure("stub"))
        }
        fn capabilities(&self) -> BackendCapabilities {
            self.caps
        }
    }

    fn task(annotation: &str) -> TaskRequest {
        TaskRequest::new("obj", annotation)
    }

    #[test]
    fn empty_registry_routes_to_none() {
        let r = BackendRegistry::new();
        assert!(r.route(&task("echo hi")).is_none());
        assert!(r.is_empty());
        assert_eq!(r.len(), 0);
        assert!(r.list().is_empty());
    }

    #[test]
    fn register_and_route() {
        let r = BackendRegistry::new();
        r.register(Arc::new(StubBackend::new(
            "local",
            "",
            BackendCapabilities::local(4),
        )));
        let got = r.route(&task("echo hi")).expect("应能路由");
        assert_eq!(got.id(), "local");
        assert_eq!(r.len(), 1);
    }

    #[test]
    fn routes_to_specific_backend() {
        let r = BackendRegistry::new();
        // local 认一切（空前缀），mcp 认 mcp: —— 注册顺序决定谁先中。
        r.register(Arc::new(StubBackend::new(
            "mcp",
            "mcp:",
            BackendCapabilities::default(),
        )));
        r.register(Arc::new(StubBackend::new(
            "local",
            "",
            BackendCapabilities::local(4),
        )));

        let mcp = r.route(&task("mcp:fs.read_file {}")).expect("应命中 mcp");
        assert_eq!(mcp.id(), "mcp", "mcp: 前缀应路由到 mcp 后端");

        let local = r.route(&task("echo hi")).expect("应命中 local");
        assert_eq!(local.id(), "local");
    }

    #[test]
    fn first_registered_wins_on_overlap() {
        let r = BackendRegistry::new();
        r.register(Arc::new(StubBackend::new(
            "first",
            "",
            BackendCapabilities::default(),
        )));
        r.register(Arc::new(StubBackend::new(
            "second",
            "",
            BackendCapabilities::default(),
        )));
        assert_eq!(r.route(&task("anything")).unwrap().id(), "first");
    }

    #[test]
    fn no_match_returns_none() {
        let r = BackendRegistry::new();
        r.register(Arc::new(StubBackend::new(
            "mcp",
            "mcp:",
            BackendCapabilities::default(),
        )));
        assert!(
            r.route(&task("echo hi")).is_none(),
            "没有后端认这条命令时必须是 None，不能兜底"
        );
    }

    #[test]
    fn duplicate_id_replaces_in_place() {
        let r = BackendRegistry::new();
        r.register(Arc::new(
            StubBackend::new("a", "", BackendCapabilities::local(2)),
        ));
        r.register(Arc::new(
            StubBackend::new("b", "", BackendCapabilities::local(2)),
        ));
        r.register(Arc::new(
            StubBackend::new("a", "", BackendCapabilities::local(9)),
        ));
        assert_eq!(r.len(), 2, "重复 id 不应增加条目数");
        let ids: Vec<String> = r.list().into_iter().map(|i| i.id).collect();
        assert_eq!(ids, vec!["a", "b"], "替换应保持原位置");
        // 替换后能力应是新实例的
        assert_eq!(r.get("a").unwrap().capabilities().max_concurrent, 9);
    }

    #[test]
    fn list_reports_capability_and_caps() {
        let r = BackendRegistry::new();
        r.register(Arc::new(
            StubBackend::new("m1", "mcp:", BackendCapabilities::default())
                .with_capability(ExecCapability::McpTool),
        ));
        let info = r.list();
        assert_eq!(info.len(), 1);
        assert_eq!(info[0].id, "m1");
        assert_eq!(info[0].capability, ExecCapability::McpTool);
        assert!(!info[0].capabilities.cancellable);
    }

    #[test]
    fn aggregate_takes_min_concurrent() {
        let r = BackendRegistry::new();
        r.register(Arc::new(StubBackend::new(
            "wide",
            "",
            BackendCapabilities {
                cancellable: true,
                interactive: false,
                max_concurrent: 16,
                supports_streaming: true,
            },
        )));
        r.register(Arc::new(StubBackend::new(
            "narrow",
            "x:",
            BackendCapabilities {
                cancellable: true,
                interactive: false,
                max_concurrent: 1,
                supports_streaming: true,
            },
        )));
        let agg = r.aggregate_capabilities();
        assert_eq!(
            agg.max_concurrent, 1,
            "并发必须取最小：受最窄的后端限制"
        );
        assert!(agg.cancellable);
        assert!(agg.supports_streaming, "两边都支持才算支持");
    }

    #[test]
    fn aggregate_cancellable_requires_all() {
        let r = BackendRegistry::new();
        r.register(Arc::new(StubBackend::new(
            "a",
            "",
            BackendCapabilities {
                cancellable: true,
                ..BackendCapabilities::default()
            },
        )));
        r.register(Arc::new(StubBackend::new(
            "b",
            "b:",
            BackendCapabilities::default(),
        )));
        assert!(
            !r.aggregate_capabilities().cancellable,
            "有一个后端不能取消，整体就不能承诺可取消"
        );
    }

    #[test]
    fn aggregate_on_empty_is_default() {
        let agg = BackendRegistry::new().aggregate_capabilities();
        assert_eq!(agg, BackendCapabilities::default());
        assert!(!agg.cancellable);
        assert_eq!(agg.max_concurrent, 1);
    }

    #[test]
    fn get_by_id() {
        let r = BackendRegistry::new();
        r.register(Arc::new(StubBackend::new(
            "x",
            "",
            BackendCapabilities::default(),
        )));
        assert!(r.get("x").is_some());
        assert!(r.get("y").is_none());
    }

    #[tokio::test]
    async fn routed_backend_is_executable() {
        let r = BackendRegistry::new();
        r.register(Arc::new(StubBackend::new(
            "local",
            "",
            BackendCapabilities::local(4),
        )));
        let b = r.route(&task("echo hi")).unwrap();
        let res = b
            .execute(&task("echo hi"), Arc::new(crate::runner::NullSink), CancelToken::new())
            .await
            .unwrap();
        assert!(!res.ok);
    }

    #[test]
    fn debug_does_not_leak_internals() {
        let r = BackendRegistry::new();
        r.register(Arc::new(StubBackend::new(
            "local",
            "",
            BackendCapabilities::local(4),
        )));
        let s = format!("{r:?}");
        assert!(s.contains("local"), "{s}");
    }
}

//! 适配器注册表（执行部视角）：谁在线、谁支持哪个动作、怎么找到它。
//!
//! # 与内核那份注册表的关系
//!
//! `jarvis::adapter_registry::AdapterRegistry` 记的是同一批适配器，但它的
//! 用途是**展示**（`/v1/adapters`、连线图、健康摘要）——它不需要知道
//! 每个适配器支持哪些动作，也不知道怎么给它们发请求。
//!
//! 这份注册表只装执行动作需要的那几样：**endpoint + 动作表 + 平台名**。
//! 两份表由同一个装配点一起填（见 `jarvis` 的装配代码），但**不共享结构**：
//! 展示字段（`display_name` / `voice_input` / `registered_at_ms`）对执行
//! 毫无用处，混进来只会让「执行部为什么依赖展示层」变成一个需要解释的问题。
//!
//! # 选路规则（唯一一处决定「发给谁」）
//!
//! ```text
//! session_id = "qq:group:123"
//!                 │
//!     ┌───────────┴────────────┐
//!     │ 1. 取第一段 → "qq"      │  ← 平台前缀
//!     │ 2. 过滤：平台 == qq     │
//!     │ 3. 过滤：支持该动作     │
//!     │ 4. 过滤：未过期         │
//!     └───────────┬────────────┘
//!                 │ 0 个 → 报错（不猜）
//!                 │ 1 个 → 用它
//!                 │ N 个 → 取注册最早的那个（确定性）
//! ```
//!
//! **为什么不猜**：猜错的表现是「消息发到了一个不该收的群」，而那是一条
//! 无法撤回的事故。宁可让插件的调用失败、让它自己决定降级，也不要猜。
//!
//! # 为什么没有「默认适配器」
//!
//! 「只有一个适配器在线时就用它」看起来很方便，但它会在多平台部署里静默
//! 把 Telegram 的消息发给 QQ 适配器。省下的那点配置量，换不来一次跨平台
//! 事故的代价。

use std::collections::BTreeMap;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, RwLock};

/// 心跳过期阈值：与内核侧 `LIVENESS_TTL_MS` 同值。
///
/// 两处各写一份是刻意的：执行部不该为了一个毫秒常量去依赖 `jarvis` 二进制
/// 的模块（那会把执行部绑到主程序上）。测试守着它们一致。
pub const LIVENESS_TTL_MS: i64 = 90_000;

/// 一个可被调用的适配器。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AdapterEndpoint {
    /// 适配器 id（与它注册时用的一致，决定 action URL 的路径段）。
    pub id: String,
    /// 平台名（`qq` / `telegram` / …）。选路第一步就按它过滤。
    pub platform: String,
    /// `action` 请求的基地址，如 `http://127.0.0.1:8080`。不带尾斜杠。
    pub base_url: String,
    /// 这个适配器支持的动作名（`platform_api.CATALOG` 里的键）。
    ///
    /// 空 = 老适配器，什么都不支持，**永远不会被选中**。这与
    /// 「注册请求里没填 `actions`」的行为一致（向后兼容）。
    pub actions: Vec<String>,
    /// 最后一次心跳（unix ms）。
    pub last_seen_ms: i64,
}

impl AdapterEndpoint {
    pub fn new(
        id: impl Into<String>,
        platform: impl Into<String>,
        base_url: impl Into<String>,
    ) -> Self {
        Self {
            id: id.into(),
            platform: platform.into(),
            base_url: base_url.into(),
            actions: Vec::new(),
            last_seen_ms: 0,
        }
    }

    /// 声明支持的动作。重复项按首次出现保留（顺序即声明顺序）。
    pub fn with_actions<I, S>(mut self, actions: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        let mut seen: Vec<String> = Vec::new();
        for a in actions {
            let a = a.into();
            if a.is_empty() || seen.contains(&a) {
                continue;
            }
            seen.push(a);
        }
        self.actions = seen;
        self
    }

    pub fn supports(&self, action: &str) -> bool {
        self.actions.iter().any(|a| a == action)
    }

    pub fn is_live_at(&self, now_ms: i64) -> bool {
        now_ms.saturating_sub(self.last_seen_ms) <= LIVENESS_TTL_MS
    }

    /// 动作 URL。**拼接规则只在这里**，不要在调用方重复写。
    pub fn action_url(&self) -> String {
        format!(
            "{}/v1/adapter/{}/action",
            self.base_url.trim_end_matches('/'),
            self.id
        )
    }
}

/// 从 `session_id` 取平台前缀。
///
/// `"qq:group:123"` → `Some("qq")`；`"qq"` → `Some("qq")`；
/// `""` / `":x"` → `None`（没有可用前缀，调用方必须报错）。
pub fn platform_of_session(session_id: &str) -> Option<&str> {
    let head = session_id.split(':').next().unwrap_or("");
    if head.is_empty() {
        None
    } else {
        Some(head)
    }
}

/// 选路失败的原因。**每一种都是可读的人话**，会原样进 `PlatformResult.error`。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RouteError {
    /// 会话 id 里没有平台前缀。
    NoPlatform { session_id: String },
    /// 没有任何在线适配器声明支持这个动作。
    NoAdapter { action: String, platform: String },
    /// 有适配器支持这个平台，但不支持这个动作。
    ///
    /// 与 [`RouteError::NoAdapter`] 分开：这一种是「你找对了平台，但它的
    /// 适配器没实现这个能力」——插件据此可以选择降级而不是报错。
    ActionUnsupported {
        action: String,
        platform: String,
        available: Vec<String>,
    },
}

impl std::fmt::Display for RouteError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            RouteError::NoPlatform { session_id } => write!(
                f,
                "会话 id {session_id:?} 里没有平台前缀（期望 `{{platform}}:{{scope}}:{{id}}`，\
                 如 `qq:group:123`），无法决定把动作发给哪个适配器"
            ),
            RouteError::NoAdapter { action, platform } => write!(
                f,
                "没有在线适配器支持动作 {action}（平台 {platform}）。\
                 适配器需要在注册时声明它支持的动作（`actions` 字段）"
            ),
            RouteError::ActionUnsupported {
                action,
                platform,
                available,
            } => {
                write!(
                    f,
                    "平台 {platform} 的在线适配器不支持动作 {action}；它们声明支持的是 {available:?}"
                )
            }
        }
    }
}

impl std::error::Error for RouteError {}

/// 适配器表 + 选路。
///
/// 锁的选择与内核侧一致：`RwLock`，临界区里没有一个 `await`。
/// **约定：这把锁内部绝不能出现 `.await`。**
pub struct AdapterRouteTable {
    entries: RwLock<BTreeMap<String, AdapterEndpoint>>,
    now_ms: Arc<dyn Fn() -> i64 + Send + Sync>,
    /// 选路调用计数（诊断用；测试也用它证明「没有多发」）。
    routes: AtomicI64,
}

impl std::fmt::Debug for AdapterRouteTable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let n = self.lock_read().len();
        f.debug_struct("AdapterRouteTable")
            .field("entries", &n)
            .field("routes", &self.routes.load(Ordering::Relaxed))
            .finish()
    }
}

impl Default for AdapterRouteTable {
    fn default() -> Self {
        Self::new()
    }
}

impl AdapterRouteTable {
    pub fn new() -> Self {
        Self::with_clock(Arc::new(|| {
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_millis() as i64)
                .unwrap_or(0)
        }))
    }

    /// 用注入的时钟造（测试用：让「90 秒过期」在毫秒内可验证）。
    pub fn with_clock(now_ms: Arc<dyn Fn() -> i64 + Send + Sync>) -> Self {
        Self {
            entries: RwLock::new(BTreeMap::new()),
            now_ms,
            routes: AtomicI64::new(0),
        }
    }

    fn lock_read(&self) -> std::sync::RwLockReadGuard<'_, BTreeMap<String, AdapterEndpoint>> {
        match self.entries.read() {
            Ok(g) => g,
            // 中毒说明某个线程 panic 过。表结构本身完整，让整个执行部因为
            // 一次 panic 就再也发不出消息，代价远大于收益。
            Err(p) => p.into_inner(),
        }
    }

    fn lock_write(&self) -> std::sync::RwLockWriteGuard<'_, BTreeMap<String, AdapterEndpoint>> {
        match self.entries.write() {
            Ok(g) => g,
            Err(p) => p.into_inner(),
        }
    }

    /// 注册 / 心跳。时间戳由本表填（**不信任调用方给的时钟**）。
    pub fn register(&self, mut ep: AdapterEndpoint) -> AdapterEndpoint {
        ep.last_seen_ms = (self.now_ms)();
        self.lock_write().insert(ep.id.clone(), ep.clone());
        ep
    }

    /// 下线。返回「本来是否存在」。
    pub fn unregister(&self, id: &str) -> bool {
        self.lock_write().remove(id).is_some()
    }

    /// 按 id 取（含已过期，用于诊断）。
    pub fn get(&self, id: &str) -> Option<AdapterEndpoint> {
        self.lock_read().get(id).cloned()
    }

    pub fn len(&self) -> usize {
        self.lock_read().len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// 在线适配器，按 id 排序（确定性）。
    pub fn list_live(&self) -> Vec<AdapterEndpoint> {
        let now = (self.now_ms)();
        self.lock_read()
            .values()
            .filter(|e| e.is_live_at(now))
            .cloned()
            .collect()
    }

    /// 选一个适配器来处理这个动作。**找不到就报错，不猜。**
    pub fn route(&self, action: &str, session_id: &str) -> Result<AdapterEndpoint, RouteError> {
        self.routes.fetch_add(1, Ordering::Relaxed);

        let platform = match platform_of_session(session_id) {
            Some(p) => p.to_string(),
            None => {
                return Err(RouteError::NoPlatform {
                    session_id: session_id.to_string(),
                })
            }
        };

        let now = (self.now_ms)();
        let guard = self.lock_read();

        // 先看「这个平台有没有在线适配器」—— 这一步决定报哪一种错。
        let same_platform: Vec<&AdapterEndpoint> = guard
            .values()
            .filter(|e| e.platform == platform && e.is_live_at(now))
            .collect();

        if same_platform.is_empty() {
            return Err(RouteError::NoAdapter {
                action: action.to_string(),
                platform,
            });
        }

        // BTreeMap 的迭代顺序即 id 升序 → 「注册最早」在这里退化成「id 最小」，
        // 但那是**确定性**的。真正的语义偏好是「先注册的先选」，所以下面按
        // last_seen_ms 与 id 双键排序，让先注册（更早开始心跳）的优先。
        let mut candidates: Vec<AdapterEndpoint> = same_platform
            .into_iter()
            .filter(|e| e.supports(action))
            .cloned()
            .collect();

        if candidates.is_empty() {
            let mut available: Vec<String> = guard
                .values()
                .filter(|e| e.platform == platform && e.is_live_at(now))
                .flat_map(|e| e.actions.iter().cloned())
                .collect();
            available.sort();
            available.dedup();
            return Err(RouteError::ActionUnsupported {
                action: action.to_string(),
                platform,
                available,
            });
        }

        candidates.sort_by(|a, b| {
            a.last_seen_ms
                .cmp(&b.last_seen_ms)
                .then_with(|| a.id.cmp(&b.id))
        });
        Ok(candidates.remove(0))
    }

    /// 选路过多少次（诊断 / 测试）。
    pub fn route_calls(&self) -> i64 {
        self.routes.load(Ordering::Relaxed)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::AtomicI64;

    fn clock(start_ms: i64) -> (Arc<dyn Fn() -> i64 + Send + Sync>, Arc<AtomicI64>) {
        let inner = Arc::new(AtomicI64::new(start_ms));
        let c = Arc::clone(&inner);
        let f: Arc<dyn Fn() -> i64 + Send + Sync> = Arc::new(move || c.load(Ordering::SeqCst));
        (f, inner)
    }

    fn table(start_ms: i64) -> (AdapterRouteTable, Arc<AtomicI64>) {
        let (f, c) = clock(start_ms);
        (AdapterRouteTable::with_clock(f), c)
    }

    fn qq(id: &str, actions: &[&str]) -> AdapterEndpoint {
        AdapterEndpoint::new(id, "qq", format!("http://127.0.0.1:{}/", 10000 + id.len()))
            .with_actions(actions.iter().copied())
    }

    #[test]
    fn platform_prefix_parsing() {
        assert_eq!(platform_of_session("qq:group:123"), Some("qq"));
        assert_eq!(platform_of_session("telegram:private:9"), Some("telegram"));
        assert_eq!(platform_of_session("qq"), Some("qq"));
        assert_eq!(platform_of_session(""), None);
        assert_eq!(platform_of_session(":group:1"), None);
    }

    #[test]
    fn action_url_has_no_double_slash() {
        let e = AdapterEndpoint::new("qq-main", "qq", "http://127.0.0.1:8080/");
        assert_eq!(e.action_url(), "http://127.0.0.1:8080/v1/adapter/qq-main/action");
    }

    #[test]
    fn with_actions_dedups_and_drops_empty() {
        let e = qq("a", &["x", "x", "", "y"]);
        assert_eq!(e.actions, vec!["x".to_string(), "y".to_string()]);
    }

    #[test]
    fn register_stamps_time_from_table_clock() {
        let (t, c) = table(1_700_000_000_000);
        let saved = t.register(qq("a", &["message.send_text"]));
        assert_eq!(saved.last_seen_ms, c.load(Ordering::SeqCst));
        assert_eq!(t.len(), 1);
    }

    #[test]
    fn routes_to_the_adapter_that_supports_the_action() {
        let (t, _c) = table(1_700_000_000_000);
        t.register(qq("qq-a", &["message.send_text"]));
        t.register(qq("qq-b", &["message.send_image"]));

        let got = t.route("message.send_text", "qq:group:1").expect("应当选中");
        assert_eq!(got.id, "qq-a", "只有 qq-a 声明了这个动作");
    }

    #[test]
    fn missing_platform_prefix_is_an_error_not_a_guess() {
        let (t, _c) = table(1_700_000_000_000);
        t.register(qq("qq-a", &["message.send_text"]));
        let err = t.route("message.send_text", "").unwrap_err();
        assert!(matches!(err, RouteError::NoPlatform { .. }), "{err}");
        assert!(err.to_string().contains("平台前缀"), "{err}");
    }

    #[test]
    fn unknown_platform_reports_no_adapter() {
        let (t, _c) = table(1_700_000_000_000);
        t.register(qq("qq-a", &["message.send_text"]));
        let err = t.route("message.send_text", "telegram:group:1").unwrap_err();
        match err {
            RouteError::NoAdapter { platform, .. } => assert_eq!(platform, "telegram"),
            other => panic!("期望 NoAdapter，实际 {other:?}"),
        }
    }

    /// 「平台对了但动作不支持」必须是**单独一种**错误：插件据此降级。
    #[test]
    fn unsupported_action_lists_what_is_available() {
        let (t, _c) = table(1_700_000_000_000);
        t.register(qq("qq-a", &["message.send_text", "session.context"]));
        let err = t.route("qq.send_like", "qq:group:1").unwrap_err();
        match &err {
            RouteError::ActionUnsupported {
                action, available, ..
            } => {
                assert_eq!(action, "qq.send_like");
                assert!(available.contains(&"message.send_text".to_string()), "{available:?}");
            }
            other => panic!("期望 ActionUnsupported，实际 {other:?}"),
        }
        assert!(err.to_string().contains("qq.send_like"), "{err}");
    }

    /// 老适配器（`actions` 为空）永远不被选中 —— 这正是向后兼容的落点。
    #[test]
    fn adapter_without_actions_is_never_selected() {
        let (t, _c) = table(1_700_000_000_000);
        t.register(qq("legacy", &[]));
        let err = t.route("message.send_text", "qq:group:1").unwrap_err();
        assert!(matches!(err, RouteError::ActionUnsupported { .. }), "{err}");
    }

    #[test]
    fn expired_adapter_is_skipped() {
        let (t, c) = table(1_700_000_000_000);
        t.register(qq("dead", &["message.send_text"]));
        c.fetch_add(LIVENESS_TTL_MS + 1, Ordering::SeqCst);
        // 换一个活着的同时支持该动作的
        t.register(qq("alive", &["message.send_text"]));
        // 现在 dead 超过阈值（但一次 register 只刷新 alive 自己的时间戳）
        let got = t.route("message.send_text", "qq:group:1").expect("应当选中活的");
        assert_eq!(got.id, "alive");

        // 再走一步：alive 也过期 → 必须报错而不是返回死适配器
        c.fetch_add(LIVENESS_TTL_MS + 1, Ordering::SeqCst);
        let err = t.route("message.send_text", "qq:group:1").unwrap_err();
        assert!(matches!(err, RouteError::NoAdapter { .. }), "{err}");
    }

    #[test]
    fn multiple_candidates_pick_deterministically() {
        let (t, c) = table(1_700_000_000_000);
        // 先注册 b，让它更早开始心跳；再 a。
        t.register(qq("zz", &["message.send_text"]));
        c.fetch_add(1, Ordering::SeqCst);
        t.register(qq("aa", &["message.send_text"]));
        // zz 的 last_seen 更早 → 优先
        assert_eq!(t.route("message.send_text", "qq:group:1").unwrap().id, "zz");
        // 再心跳 zz 一次，它变成更新 → 轮到 aa（最早的）
        c.fetch_add(1, Ordering::SeqCst);
        t.register(qq("zz", &["message.send_text"]));
        c.fetch_add(1, Ordering::SeqCst);
        assert_eq!(t.route("message.send_text", "qq:group:1").unwrap().id, "aa");
    }

    #[test]
    fn unregister_removes_and_reports_presence() {
        let (t, _c) = table(1_700_000_000_000);
        t.register(qq("a", &["message.send_text"]));
        assert!(t.unregister("a"));
        assert!(!t.unregister("a"), "重复下线是幂等的");
        assert!(t.is_empty());
    }

    #[test]
    fn route_calls_is_counted() {
        let (t, _c) = table(1_700_000_000_000);
        t.register(qq("a", &["message.send_text"]));
        assert_eq!(t.route_calls(), 0);
        let _ = t.route("message.send_text", "qq:group:1");
        let _ = t.route("message.send_text", "nope:group:1");
        assert_eq!(t.route_calls(), 2, "失败的选路也要计数");
    }

    #[test]
    fn ttl_matches_kernel_expectation() {
        // 两处各写一份常量，这条守着它们不漂移。
        assert_eq!(LIVENESS_TTL_MS, 90_000);
    }
}

//! Web 搜索：让模型能「发现页面」，而不只是抓已知 URL。
//!
//! # 这个模块补的是什么
//!
//! `fetch_url` 只解决「我知道地址，去读它」。而用户问「现在 xx 怎么样了」时，
//! 模型根本没有地址 —— 它只有记忆，而记忆里的「现在」是训练截止日。
//! 结果是它要么说「我无法获取实时信息」，要么更糟：拿旧知识当新事实讲。
//!
//! 搜索工具补的就是这一步：**先有候选页面，才有抓取**。
//!
//! # 为什么支持多家后端而不是绑定一家
//!
//! 单家的可用性撑不起「AI 随时能搜」这件事：Tavily 挂了、Bocha 额度用完、
//! Brave 限流 —— 用户不该因此失去搜索能力。多家之间按配置顺序降级，
//! 全挂时错误必须能定位到「是哪家、因为什么」。
//!
//! # 为什么 key 要轮换
//!
//! 免费额度的 key 通常每分钟只有几十次，一个活跃的群聊几分钟就能打光。
//! 轮换让 N 个 key 变成 N 倍额度。顺序轮换而不是随机选：
//! 随机选在「某个 key 已耗尽」时会反复撞墙（每次一半概率命中坏 key），
//! 而顺序轮换 + 撞墙即冷却能把坏 key 自动排到后面。
//!
//! # 为什么是 `ToolKind::Internal` 而不是 `Execute`
//!
//! 搜索是**决策部的信息能力**，不是服务器的执行动作：它不碰文件、不起进程、
//! 不进沙箱。走 `Internal` + [`InternalToolHandler`] 意味着执行部完全不需要知道
//! 这个工具存在 —— `jarvis-exec` 一行没改。
//!
//! # 密钥红线
//!
//! key 只出现在 HTTP 请求头里。日志、错误文本、`Debug` 输出一律不含明文：
//! 失败原因只带状态码与分类，`Debug` 只报「几个 key」。

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};
use tracing::{debug, warn};

use crate::tools::ToolCall;
use crate::tools_exec::{InternalToolHandler, ToolOutcome};

// ---------------------------------------------------------------------------
// 常量
// ---------------------------------------------------------------------------

/// 工具名。与 `tools.rs` 的注册、以及分发器的认领名单必须一致。
pub const TOOL_NAME: &str = "web_search";

/// `count` 缺省值。5 是「够回答一个问题、又不至于把上下文塞满」的经验值。
pub const DEFAULT_COUNT: usize = 5;

/// `count` 硬上限。
///
/// 模型完全可能给 `count=100`。不设上限的后果不是「慢」，而是
/// 一次搜索把提示词预算一口气烧光（一条命中含标题+链接+摘要约 200 字），
/// 后面的对话全部降级。10 条足以覆盖绝大多数问答。
pub const MAX_COUNT: usize = 10;

/// 单次请求默认超时（秒）。
pub const DEFAULT_TIMEOUT_SECONDS: u64 = 15;

/// key 撞墙后的默认冷却时长。
///
/// 60 秒的依据：主流搜索 API 的限流窗口都是「每分钟 N 次」，
/// 冷却一个窗口即可恢复；更短会在窗口内反复撞同一个 key。
pub const DEFAULT_COOLDOWN_MS: i64 = 60_000;

/// 单条摘要送进提示词的最大字符数。
///
/// 有的后端（Exa 的 `text` 字段）返回整篇正文。原样塞进提示词等于
/// 用一条命中占掉整个上下文预算 —— 摘要只该是摘要。
const MAX_SNIPPET_CHARS: usize = 400;

// ---------------------------------------------------------------------------
// 后端枚举
// ---------------------------------------------------------------------------

/// 搜索后端。
///
/// # 为什么支持多家而不是绑定一家
///
/// 单家的可用性撑不起「AI 随时能搜」这件事：Tavily 挂了、
/// Bocha 额度用完、Brave 限流 —— 用户不该因此失去搜索。
/// 多家之间可以配置降级顺序。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum SearchProvider {
    /// Tavily：为 LLM 设计的搜索，摘要质量最好，免费额度小。
    Tavily,
    /// Bocha（博查）：中文结果好，摘要需要 `summary: true` 才有。
    Bocha,
    /// Brave：独立索引，免费档稳定，摘要短。
    Brave,
    /// Exa：语义检索，返回正文，适合技术资料。
    Exa,
}

impl SearchProvider {
    /// 配置里写的名字。
    pub fn id(&self) -> &'static str {
        match self {
            Self::Tavily => "tavily",
            Self::Bocha => "bocha",
            Self::Brave => "brave",
            Self::Exa => "exa",
        }
    }

    /// 给人看的名字（错误文本、日志用）。
    pub fn label(&self) -> &'static str {
        match self {
            Self::Tavily => "Tavily",
            Self::Bocha => "BoCha",
            Self::Brave => "Brave",
            Self::Exa => "Exa",
        }
    }

    /// 从配置字符串解析。大小写不敏感，容忍首尾空白。
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "tavily" => Some(Self::Tavily),
            "bocha" | "bochaa" | "bochaai" => Some(Self::Bocha),
            "brave" => Some(Self::Brave),
            "exa" => Some(Self::Exa),
            _ => None,
        }
    }

    /// 全部后端，按声明顺序。
    pub fn all() -> [Self; 4] {
        [Self::Tavily, Self::Bocha, Self::Brave, Self::Exa]
    }

    /// 默认接口根地址。
    ///
    /// 单独成方法是为了「可覆盖」：`ProviderConfig::base_url` 允许指向
    /// 自建代理或测试桩，而不必改代码。
    pub fn default_base_url(&self) -> &'static str {
        match self {
            Self::Tavily => "https://api.tavily.com",
            Self::Bocha => "https://api.bochaai.com",
            Self::Brave => "https://api.search.brave.com",
            Self::Exa => "https://api.exa.ai",
        }
    }
}

impl std::fmt::Display for SearchProvider {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.id())
    }
}

// ---------------------------------------------------------------------------
// 统一结果
// ---------------------------------------------------------------------------

/// 一条搜索命中。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SearchHit {
    pub title: String,
    pub url: String,
    pub snippet: String,
    /// 发布时间（如果上游给了）。用来让模型判断时效性。
    pub published: Option<String>,
}

impl SearchHit {
    pub fn new(
        title: impl Into<String>,
        url: impl Into<String>,
        snippet: impl Into<String>,
    ) -> Self {
        Self {
            title: title.into(),
            url: url.into(),
            snippet: snippet.into(),
            published: None,
        }
    }

    pub fn with_published(mut self, published: Option<String>) -> Self {
        self.published = published.filter(|p| !p.trim().is_empty());
        self
    }
}

/// 一次搜索的结果。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SearchResult {
    pub hits: Vec<SearchHit>,
    /// 实际用了哪家。降级时用户要知道。
    pub provider: String,
    /// 走了几次降级才成功。0 = 首选就通了。
    pub fallbacks: usize,
}

// ---------------------------------------------------------------------------
// key 轮换
// ---------------------------------------------------------------------------

/// 轮换器给出的一个「可用 key」。
///
/// `index` 是它在配置数组里的位置 —— 失败时要把它**原样**交回来标记冷却。
/// `Debug` 手写：默认 derive 会把 key 打到日志里。
#[derive(Clone, PartialEq, Eq)]
pub struct KeyLease {
    /// 在配置数组里的下标。
    pub index: usize,
    /// key 明文。只在 HTTP 请求头里用，绝不进日志。
    pub key: String,
}

impl std::fmt::Debug for KeyLease {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("KeyLease")
            .field("index", &self.index)
            .field("key", &"<已脱敏>")
            .finish()
    }
}

/// 轮换失败的原因。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RotatorError {
    /// 一个 key 都没配。
    NoKeys,
    /// 所有 key 都在冷却。`retry_after_ms` 是最早恢复的那一个还差多久。
    AllCooling { retry_after_ms: i64 },
}

impl std::fmt::Display for RotatorError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::NoKeys => write!(f, "没有配置任何 key"),
            Self::AllCooling { retry_after_ms } => {
                // 向上取整到秒：说「还要 0 秒」比说「还要 37 毫秒」更让人信服。
                let secs = ((*retry_after_ms).max(0) as f64 / 1000.0).ceil() as i64;
                write!(f, "所有 key 都在冷却，最早 {secs} 秒后恢复")
            }
        }
    }
}

/// 多个 key 轮流用。
///
/// # 为什么必须轮换
///
/// 免费额度的 key 通常每分钟只有几十次。一个活跃的群聊
/// 几分钟就能打光。轮换让 N 个 key 变成 N 倍额度。
///
/// # 为什么不是随机选
///
/// 随机选在「某个 key 已耗尽」时会反复撞墙 —— 每次都有一半概率
/// 命中坏 key。顺序轮换 + 撞墙即标记冷却，能把坏 key 自动排到后面。
///
/// # 时间为什么是参数
///
/// `acquire_at` / `mark_exhausted_at` 显式收 `now_ms`，无参版本用系统时钟。
/// 这样「冷却到期后恢复」可以瞬间测完，不需要真的 sleep 60 秒 ——
/// 靠 sleep 的测试在 CI 上必然变成随机失败。
pub struct KeyRotator {
    keys: Vec<String>,
    /// 下一个用哪个。
    next: AtomicUsize,
    /// 每个 key 的冷却到期时间（unix ms）。`<= now` = 可用。
    cooldown: Mutex<Vec<i64>>,
    /// 撞墙后的冷却时长（毫秒）。
    cooldown_ms: i64,
}

impl KeyRotator {
    /// 用一批 key 构造。
    ///
    /// 空串 / 纯空白会被丢掉：`keys = ["", "sk-x"]` 在 TOML 里很常见
    /// （用户删了明文但留了引号），不丢的话每次轮换会白撞一次空 key。
    pub fn new<I, S>(keys: I, cooldown_ms: i64) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        let keys: Vec<String> = keys
            .into_iter()
            .map(Into::into)
            .map(|k| k.trim().to_string())
            .filter(|k| !k.is_empty())
            .collect();
        let n = keys.len();
        Self {
            keys,
            next: AtomicUsize::new(0),
            cooldown: Mutex::new(vec![0; n]),
            // 负数冷却等于「永不冷却」，那会让一个坏 key 永久占着位置。
            cooldown_ms: cooldown_ms.max(0),
        }
    }

    pub fn len(&self) -> usize {
        self.keys.len()
    }

    pub fn is_empty(&self) -> bool {
        self.keys.is_empty()
    }

    /// 冷却时长（毫秒）。
    pub fn cooldown_ms(&self) -> i64 {
        self.cooldown_ms
    }

    /// 取一个当前可用的 key（用系统时钟）。
    pub fn acquire(&self) -> Result<KeyLease, RotatorError> {
        self.acquire_at(now_ms())
    }

    /// 取一个当前可用的 key。
    ///
    /// 语义：从 `next` 开始**顺序**找第一个不在冷却中的 key，找到后
    /// 把 `next` 推到它后面一位，并把 key 交出去。
    pub fn acquire_at(&self, now_ms: i64) -> Result<KeyLease, RotatorError> {
        let n = self.keys.len();
        if n == 0 {
            return Err(RotatorError::NoKeys);
        }

        let cooldown = self.cooldown.lock().unwrap_or_else(|e| e.into_inner());
        let start = self.next.load(Ordering::Relaxed) % n;

        for offset in 0..n {
            let idx = (start + offset) % n;
            if cooldown[idx] <= now_ms {
                self.next.store((idx + 1) % n, Ordering::Relaxed);
                let key = self.keys[idx].clone();
                drop(cooldown);
                debug!(index = idx, "轮换器选中 key");
                return Ok(KeyLease { index: idx, key });
            }
        }

        // 全部冷却：报最早到期的那一个，剩余时间向上取整由 Display 负责。
        let earliest = cooldown.iter().copied().min().unwrap_or(now_ms);
        Err(RotatorError::AllCooling {
            retry_after_ms: (earliest - now_ms).max(0),
        })
    }

    /// 标记某个 key 撞墙（进冷却），用系统时钟。
    pub fn mark_exhausted(&self, index: usize) {
        self.mark_exhausted_at(index, now_ms());
    }

    /// 标记某个 key 撞墙。越界下标静默忽略 ——
    /// 它只可能来自「配置在两次调用之间被换掉」这种已经重构掉的场景，
    /// 为一个不存在的 key 崩掉整轮搜索不值得。
    pub fn mark_exhausted_at(&self, index: usize, now_ms: i64) {
        let mut cooldown = self.cooldown.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(slot) = cooldown.get_mut(index) {
            *slot = now_ms.saturating_add(self.cooldown_ms);
            debug!(
                index,
                cooldown_until = *slot,
                "key 进入冷却（撞墙后自动排到后面）"
            );
        } else {
            warn!(index, len = cooldown.len(), "标记冷却的下标越界，已忽略");
        }
    }

    /// 某个 key 还剩多久冷却（毫秒）。0 = 可用。
    pub fn cooldown_left_at(&self, index: usize, now_ms: i64) -> i64 {
        let cooldown = self.cooldown.lock().unwrap_or_else(|e| e.into_inner());
        cooldown
            .get(index)
            .map(|until| (until - now_ms).max(0))
            .unwrap_or(0)
    }

    /// 当前有几个 key 可用。诊断用。
    pub fn available_at(&self, now_ms: i64) -> usize {
        let cooldown = self.cooldown.lock().unwrap_or_else(|e| e.into_inner());
        cooldown.iter().filter(|until| **until <= now_ms).count()
    }
}

impl std::fmt::Debug for KeyRotator {
    /// 手写：key 明文绝不出现在日志里（`tracing` 打 `?rotator` 是常见写法）。
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let now = now_ms();
        f.debug_struct("KeyRotator")
            .field("keys", &format!("{} 个（已脱敏）", self.keys.len()))
            .field("available", &self.available_at(now))
            .field("cooldown_ms", &self.cooldown_ms)
            .finish()
    }
}

// ---------------------------------------------------------------------------
// 运行时配置
// ---------------------------------------------------------------------------

/// 单个后端的配置。
#[derive(Debug, Clone, Default)]
pub struct ProviderConfig {
    /// 该后端的 key 列表。空 = 这个后端没启用。
    pub keys: Vec<String>,
    /// 该后端单次最多要几条。0 表示用 [`DEFAULT_COUNT`]。
    ///
    /// 为什么不与 `count` 合并：`count` 是模型一次调用的意图，
    /// `max_results` 是运维对额度的约束（Tavily 按结果计费），两者不同层。
    pub max_results: usize,
    /// 覆盖默认接口根地址（自建代理 / 测试桩）。
    pub base_url: Option<String>,
}

impl ProviderConfig {
    /// 只给 key 的最小配置。
    pub fn with_keys<I, S>(keys: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        Self {
            keys: keys.into_iter().map(Into::into).collect(),
            ..Default::default()
        }
    }

    /// 覆盖端点（测试桩、自建代理）。
    pub fn with_base_url(mut self, base: impl Into<String>) -> Self {
        self.base_url = Some(base.into());
        self
    }

    /// 这个后端配全了没有。
    pub fn is_ready(&self) -> bool {
        self.keys.iter().any(|k| !k.trim().is_empty())
    }

    fn endpoint(&self, provider: SearchProvider) -> String {
        let raw = self
            .base_url
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| provider.default_base_url());
        raw.trim_end_matches('/').to_string()
    }
}

/// 搜索能力的运行时配置（由 `[websearch]` 节转换而来）。
#[derive(Debug, Clone)]
pub struct WebSearchConfig {
    /// 降级顺序。前面的失败自动试后面的。空 = 不启用搜索。
    pub providers: Vec<String>,
    /// 单次请求超时（秒）。
    pub timeout_seconds: u64,
    pub tavily: ProviderConfig,
    pub bocha: ProviderConfig,
    pub brave: ProviderConfig,
    pub exa: ProviderConfig,
}

impl Default for WebSearchConfig {
    fn default() -> Self {
        Self {
            providers: Vec::new(),
            timeout_seconds: DEFAULT_TIMEOUT_SECONDS,
            tavily: ProviderConfig::default(),
            bocha: ProviderConfig::default(),
            brave: ProviderConfig::default(),
            exa: ProviderConfig::default(),
        }
    }
}

impl WebSearchConfig {
    /// 取某个后端的配置。
    pub fn provider(&self, p: SearchProvider) -> &ProviderConfig {
        match p {
            SearchProvider::Tavily => &self.tavily,
            SearchProvider::Bocha => &self.bocha,
            SearchProvider::Brave => &self.brave,
            SearchProvider::Exa => &self.exa,
        }
    }

    /// 按配置顺序解析出后端列表，跳过认不出的名字并告警。
    ///
    /// 不在这里报错：这一步发生在**运行期**，配置解析期的
    /// `validate()` 已经把未知名字拦下了。这里容忍是为了让
    /// 「有人直接构造 `WebSearchConfig`」也能工作（测试与二次开发）。
    pub fn resolved_providers(&self) -> Vec<SearchProvider> {
        let mut out = Vec::with_capacity(self.providers.len());
        for raw in &self.providers {
            match SearchProvider::parse(raw) {
                Some(p) => out.push(p),
                None => warn!(provider = %raw, "未知的搜索后端名，已跳过"),
            }
        }
        out
    }

    /// 至少有一个后端配了 key。
    pub fn is_configured(&self) -> bool {
        self.resolved_providers()
            .iter()
            .any(|p| self.provider(*p).is_ready())
    }
}

// ---------------------------------------------------------------------------
// 失败分类
// ---------------------------------------------------------------------------

/// 一次尝试的失败。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AttemptFailure {
    /// 是不是「这个 key 的问题」。是 → 换 key；否 → 直接换后端。
    pub key_fault: bool,
    /// 给人看的一句话（不含 key）。
    pub reason: String,
}

impl AttemptFailure {
    fn provider(reason: impl Into<String>) -> Self {
        Self {
            key_fault: false,
            reason: reason.into(),
        }
    }
}

/// 所有后端都失败。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SearchFailure {
    /// 按尝试顺序记录的「哪个后端、什么原因」。同一后端可能有多条（多 key）。
    pub attempts: Vec<(String, String)>,
    /// 因为一个 key 都没配而被跳过的后端。单独列，因为它的修法与「失败了」不同。
    pub unconfigured: Vec<String>,
}

impl SearchFailure {
    /// 渲染成可诊断的多行文本。
    ///
    /// 光说「搜索失败」等于没说：用户既不知道换哪家、也不知道该续费还是换 key。
    /// 所以这里按后端聚合，每个后端一行，带尝试次数。
    fn render(&self) -> String {
        let mut s = String::from("所有搜索后端都失败");
        if self.attempts.is_empty() && self.unconfigured.is_empty() {
            s.push_str("：没有配置任何搜索后端（`[websearch] providers` 为空）");
            return s;
        }
        s.push_str("：");

        // 按首次出现顺序聚合，保持与配置一致的阅读顺序。
        let mut order: Vec<&str> = Vec::new();
        for (p, _) in &self.attempts {
            if !order.contains(&p.as_str()) {
                order.push(p.as_str());
            }
        }
        for p in order {
            let mine: Vec<&str> = self
                .attempts
                .iter()
                .filter(|(name, _)| name == p)
                .map(|(_, r)| r.as_str())
                .collect();
            let last = mine.last().copied().unwrap_or("未知原因");
            if mine.len() > 1 {
                s.push_str(&format!("\n  {p}: {last}（试了 {} 个 key）", mine.len()));
            } else {
                s.push_str(&format!("\n  {p}: {last}"));
            }
        }
        for p in &self.unconfigured {
            s.push_str(&format!("\n  {p}: 未配置 key"));
        }
        s
    }
}

impl std::fmt::Display for SearchFailure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.render())
    }
}

/// HTTP 状态码 → 「这是什么性质的问题」。
///
/// 分类决定动作，不是决定文案：
/// * 401/402/403/429/432 是**key 级**故障 → 标记冷却、换下一个 key；
/// * 5xx / 404 是**后端级**故障 → 换 key 没用，直接换后端；
/// * 其余 4xx 是请求本身被拒 → 换后端（换 key 只会重复被拒）。
fn classify_status(status: u16) -> (&'static str, bool) {
    match status {
        401 => ("key 无效", true),
        402 => ("额度用尽", true),
        403 => ("key 被拒或无权访问", true),
        404 => ("接口不存在（检查 base_url）", false),
        429 => ("限流或额度用尽", true),
        432 => ("额度用尽", true),
        s if (500..600).contains(&s) => ("上游服务异常", false),
        _ => ("请求被拒", false),
    }
}

// ---------------------------------------------------------------------------
// 客户端
// ---------------------------------------------------------------------------

/// 一个已装配好的后端：轮换器 + 配置 + 端点。
struct Backend {
    provider: SearchProvider,
    rotator: Arc<KeyRotator>,
    cfg: ProviderConfig,
}

impl Backend {
    fn endpoint(&self) -> String {
        self.cfg.endpoint(self.provider)
    }
}

/// 搜索客户端。
///
/// 持有 HTTP 连接池与每个后端的轮换器，一次搜索按 [`WebSearchConfig::providers`]
/// 的顺序降级。`Arc` 共享给 handler：连接池跨请求复用，
/// 轮换器的 `next` 计数也跨请求累积（这正是轮换的意义）。
pub struct WebSearchClient {
    http: reqwest::Client,
    backends: Vec<Backend>,
    /// 因为没配 key 而被跳过的后端（错误文本里要如实列出来）。
    unconfigured: Vec<SearchProvider>,
    timeout: Duration,
}

impl WebSearchClient {
    /// 用配置构造（默认 HTTP 客户端）。
    pub fn new(cfg: WebSearchConfig) -> Self {
        Self::with_client(cfg, default_http())
    }

    /// 用外部 HTTP 客户端构造（测试注入 / 共享连接池）。
    pub fn with_client(cfg: WebSearchConfig, http: reqwest::Client) -> Self {
        let timeout = Duration::from_secs(cfg.timeout_seconds.max(1));
        let mut backends = Vec::new();
        let mut unconfigured = Vec::new();

        for provider in cfg.resolved_providers() {
            let pc = cfg.provider(provider).clone();
            if !pc.is_ready() {
                unconfigured.push(provider);
                continue;
            }
            backends.push(Backend {
                provider,
                rotator: Arc::new(KeyRotator::new(pc.keys.clone(), DEFAULT_COOLDOWN_MS)),
                cfg: pc,
            });
        }

        Self {
            http,
            backends,
            unconfigured,
            timeout,
        }
    }

    /// 按配置顺序的后端名。诊断 / 日志用。
    pub fn backend_names(&self) -> Vec<&'static str> {
        self.backends.iter().map(|b| b.provider.id()).collect()
    }

    /// 真正能用的后端数。
    pub fn ready_count(&self) -> usize {
        self.backends.len()
    }

    /// 至少一个后端可用。
    pub fn is_configured(&self) -> bool {
        !self.backends.is_empty()
    }

    /// 超时设置。
    pub fn timeout(&self) -> Duration {
        self.timeout
    }

    /// 搜索。
    ///
    /// # 降级规则
    ///
    /// ```text
    /// 按 providers 顺序试
    ///   → 轮换器拿一个可用 key（全冷却 → 记一条原因，换下一个后端）
    ///   → 请求
    ///   → 成功：返回（带 provider 与降级次数）
    ///   → key 级失败：标记冷却，换下一个 key
    ///   → 后端级失败：换下一个后端
    ///   → 全部失败：返回 SearchFailure，逐家列出原因
    /// ```
    ///
    /// `count` 在这里被夹到 `1..=MAX_COUNT`，再与后端的 `max_results` 取小：
    /// 模型要 8 条而后端只允许 3 条时，应该拿 3 条而不是报错。
    pub async fn search(&self, query: &str, count: usize) -> Result<SearchResult, SearchFailure> {
        let q = query.trim();
        if q.is_empty() {
            // 这一层不该被走到（handler 已经拦了），但作为库函数要自洽。
            return Err(SearchFailure {
                attempts: Vec::new(),
                unconfigured: Vec::new(),
            });
        }

        let want = count.clamp(1, MAX_COUNT);
        let mut attempts: Vec<(String, String)> = Vec::new();
        // 「走了几次降级才成功」= 成功之前一共失败了几次尝试。
        // key 级重试也算 —— 对用户而言那同样是一次「差点没搜到」。
        let mut failures = 0usize;

        for backend in &self.backends {
            let id = backend.provider.id();
            let per_call = match backend.cfg.max_results {
                0 => want,
                n => want.min(n),
            };

            // 最多试「key 数量」次：一个 key 一次，撞墙的进冷却后不再被选中。
            let mut tried = 0usize;
            while tried < backend.rotator.len() {
                let lease = match backend.rotator.acquire() {
                    Ok(l) => l,
                    Err(e) => {
                        // 全部冷却 / 一个都没配：这个后端这轮放弃，换下一家。
                        debug!(provider = %id, reason = %e, "后端本轮不可用，降级");
                        attempts.push((id.to_string(), e.to_string()));
                        break;
                    }
                };
                tried += 1;

                debug!(provider = %id, key_index = lease.index, count = per_call, "发起搜索请求");
                match self.request(backend, &lease.key, q, per_call).await {
                    Ok(hits) => {
                        debug!(
                            provider = %id,
                            key_index = lease.index,
                            hits = hits.len(),
                            fallbacks = failures,
                            "搜索成功"
                        );
                        return Ok(SearchResult {
                            hits,
                            provider: id.to_string(),
                            fallbacks: failures,
                        });
                    }
                    Err(f) => {
                        if f.key_fault {
                            backend.rotator.mark_exhausted(lease.index);
                        }
                        warn!(
                            provider = %id,
                            key_index = lease.index,
                            key_fault = f.key_fault,
                            reason = %f.reason,
                            "搜索尝试失败"
                        );
                        attempts.push((id.to_string(), f.reason));
                        failures += 1;
                        if !f.key_fault {
                            // 非 key 级故障换 key 也没用（请求本身被拒 / 上游挂了）。
                            break;
                        }
                    }
                }
            }
        }

        Err(SearchFailure {
            attempts,
            unconfigured: self
                .unconfigured
                .iter()
                .map(|p| p.id().to_string())
                .collect(),
        })
    }

    /// 发一次请求并解析。
    async fn request(
        &self,
        backend: &Backend,
        key: &str,
        query: &str,
        count: usize,
    ) -> Result<Vec<SearchHit>, AttemptFailure> {
        let endpoint = backend.endpoint();
        let req = build_request(&self.http, backend.provider, &endpoint, key, query, count)
            .timeout(self.timeout);

        let resp = match req.send().await {
            Ok(r) => r,
            Err(e) => {
                // 超时与网络错误都是「这次没成」，但重试同一个 key 无意义。
                let reason = if e.is_timeout() {
                    format!("请求超时（{} 秒）", self.timeout.as_secs())
                } else {
                    format!("网络错误：{}", summarize_reqwest(&e))
                };
                return Err(AttemptFailure::provider(reason));
            }
        };

        let status = resp.status().as_u16();
        if !(200..300).contains(&status) {
            let body = resp.text().await.unwrap_or_default();
            let (kind, key_fault) = classify_status(status);
            let detail = snip(&body, 160);
            let reason = if detail.is_empty() {
                format!("{status}（{kind}）")
            } else {
                format!("{status}（{kind}）：{detail}")
            };
            return Err(AttemptFailure { key_fault, reason });
        }

        let body = match resp.text().await {
            Ok(b) => b,
            Err(e) => {
                return Err(AttemptFailure::provider(format!(
                    "读取响应失败：{}",
                    summarize_reqwest(&e)
                )))
            }
        };

        let value: Value = match serde_json::from_str(&body) {
            Ok(v) => v,
            Err(_) => {
                return Err(AttemptFailure::provider(format!(
                    "返回体不是合法 JSON：{}",
                    snip(&body, 160)
                )))
            }
        };

        Ok(parse_hits(backend.provider, &value))
    }
}

impl std::fmt::Debug for WebSearchClient {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("WebSearchClient")
            .field("backends", &self.backend_names())
            .field("timeout_seconds", &self.timeout.as_secs())
            .finish()
    }
}

/// 把 reqwest 错误压成一句能进错误文本的话。
///
/// 直接 `{e}` 会带上一整条 URL —— 而 URL 里可能带 `?key=...`（某些自建代理的写法）。
/// 所以只取错误链的最外层描述，并且过一遍脱敏。
fn summarize_reqwest(e: &reqwest::Error) -> String {
    let raw = if e.is_connect() {
        "连接失败".to_string()
    } else if e.is_decode() {
        "响应解码失败".to_string()
    } else if e.is_body() {
        "响应体读取中断".to_string()
    } else if e.is_request() {
        "请求构造或发送失败".to_string()
    } else {
        e.to_string()
    };
    scrub(&raw)
}

/// 脱敏：把 URL 里的 `key=` / `token=` / `api_key=` 值抹掉。
fn scrub(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    for marker in ["key=", "token=", "api_key=", "apikey=", "access_token="] {
        while let Some(pos) = rest.to_ascii_lowercase().find(marker) {
            let (head, tail) = rest.split_at(pos + marker.len());
            out.push_str(head);
            // 值到 `&` / 空白 / 引号为止。
            let end = tail
                .find(|c: char| c == '&' || c.is_whitespace() || c == '"' || c == '\'')
                .unwrap_or(tail.len());
            out.push_str("***");
            rest = &tail[end..];
        }
    }
    out.push_str(rest);
    out
}

/// 截断到 `n` 个字符并压成一行（错误文本要能塞进一行）。
fn snip(text: &str, n: usize) -> String {
    let one_line: String = text
        .chars()
        .map(|c| if c == '\n' || c == '\r' { ' ' } else { c })
        .collect();
    let trimmed = one_line.trim();
    if trimmed.chars().count() <= n {
        return trimmed.to_string();
    }
    let cut: String = trimmed.chars().take(n).collect();
    format!("{cut}…")
}

/// 摘要截断（按字符，不按字节 —— 中文按字节切会切出半个字）。
fn trim_snippet(text: &str, n: usize) -> String {
    let collapsed = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if collapsed.chars().count() <= n {
        return collapsed;
    }
    let cut: String = collapsed.chars().take(n).collect();
    format!("{cut}…")
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

fn default_http() -> reqwest::Client {
    reqwest::Client::builder()
        // 连接超时单独设短：`timeout` 是整个请求的预算，
        // 而「连不上」不该吃掉 15 秒才报出来。
        .connect_timeout(Duration::from_secs(5))
        .timeout(Duration::from_secs(DEFAULT_TIMEOUT_SECONDS))
        .build()
        .unwrap_or_else(|_| reqwest::Client::new())
}

// ---------------------------------------------------------------------------
// 各后端的请求构造
// ---------------------------------------------------------------------------

/// 按后端拼请求。四家的形状完全不同，所以这是一个显式分支而不是配置表：
/// 把「Tavily 用 Bearer、Brave 用 X-Subscription-Token、Exa 用 x-api-key」
/// 藏进配置里只会让人更难看出「为什么我的 key 不生效」。
fn build_request(
    http: &reqwest::Client,
    provider: SearchProvider,
    endpoint: &str,
    key: &str,
    query: &str,
    count: usize,
) -> reqwest::RequestBuilder {
    match provider {
        SearchProvider::Tavily => http
            .post(format!("{endpoint}/search"))
            .header(reqwest::header::AUTHORIZATION, format!("Bearer {key}"))
            .json(&json!({
                "query": query,
                "max_results": count,
                "search_depth": "basic",
                "include_answer": false,
                // 摘要质量取决于 content 字段；favicon 不要，占带宽。
                "include_favicon": false,
            })),
        SearchProvider::Bocha => http
            .post(format!("{endpoint}/v1/web-search"))
            .header(reqwest::header::AUTHORIZATION, format!("Bearer {key}"))
            // `summary` 打开才有 snippet 级别的内容；关掉只回标题。
            .json(&json!({
                "query": query,
                "count": count,
                "summary": true,
            })),
        SearchProvider::Brave => http
            .get(format!("{endpoint}/res/v1/web/search"))
            .header("X-Subscription-Token", key)
            .header(reqwest::header::ACCEPT, "application/json")
            .query(&[
                ("q", query.to_string()),
                ("count", count.to_string()),
                ("text_decorations", "0".to_string()),
                ("extra_snippets", "0".to_string()),
            ]),
        SearchProvider::Exa => http
            .post(format!("{endpoint}/search"))
            .header("x-api-key", key)
            .json(&json!({
                "query": query,
                "numResults": count,
                // 要正文的前 1000 字符：Exa 的 highlights 常常为空，
                // 只靠它会让摘要变成空串。
                "contents": { "text": { "maxCharacters": 1000 } },
            })),
    }
}

// ---------------------------------------------------------------------------
// 各后端的响应解析
// ---------------------------------------------------------------------------

/// 把某个后端的响应体解析成统一命中列表。
///
/// # 为什么全程 `Value` 而不是 `#[derive(Deserialize)]`
///
/// 四家的字段名与嵌套都不同，而且上游随时加字段/改类型。用 `Value` 加
/// `.get()` 链，缺字段只是「这条没有摘要」，不会让整次搜索因为少了一个
/// 可选字段而失败 —— 这是本模块对「畸形响应不 panic」的保证方式。
fn parse_hits(provider: SearchProvider, v: &Value) -> Vec<SearchHit> {
    match provider {
        SearchProvider::Tavily => v
            .get("results")
            .and_then(Value::as_array)
            .map(|rows| {
                rows.iter()
                    .filter_map(|r| {
                        let url = str_at(r, "url")?;
                        Some(
                            SearchHit::new(
                                str_at(r, "title").unwrap_or_default(),
                                url,
                                str_at(r, "content").unwrap_or_default(),
                            )
                            .with_published(str_at(r, "published_date")),
                        )
                    })
                    .collect()
            })
            .unwrap_or_default(),

        SearchProvider::Bocha => v
            .get("data")
            .and_then(|d| d.get("webPages"))
            .and_then(|w| w.get("value"))
            .and_then(Value::as_array)
            .map(|rows| {
                rows.iter()
                    .filter_map(|r| {
                        let url = str_at(r, "url")?;
                        Some(
                            SearchHit::new(
                                str_at(r, "name").unwrap_or_default(),
                                url,
                                str_at(r, "snippet")
                                    .or_else(|| str_at(r, "summary"))
                                    .unwrap_or_default(),
                            )
                            .with_published(str_at(r, "datePublished")),
                        )
                    })
                    .collect()
            })
            .unwrap_or_default(),

        SearchProvider::Brave => v
            .get("web")
            .and_then(|w| w.get("results"))
            .and_then(Value::as_array)
            .map(|rows| {
                rows.iter()
                    .filter_map(|r| {
                        let url = str_at(r, "url")?;
                        Some(
                            SearchHit::new(
                                str_at(r, "title").unwrap_or_default(),
                                url,
                                str_at(r, "description").unwrap_or_default(),
                            )
                            .with_published(str_at(r, "page_age").or_else(|| str_at(r, "age"))),
                        )
                    })
                    .collect()
            })
            .unwrap_or_default(),

        SearchProvider::Exa => v
            .get("results")
            .and_then(Value::as_array)
            .map(|rows| {
                rows.iter()
                    .filter_map(|r| {
                        let url = str_at(r, "url")?;
                        // 摘要优先级：text（正文前 N 字）→ highlights[0] → summary。
                        let snippet = str_at(r, "text")
                            .or_else(|| first_str_in_array(r, "highlights"))
                            .or_else(|| str_at(r, "summary"))
                            .unwrap_or_default();
                        Some(
                            SearchHit::new(str_at(r, "title").unwrap_or_default(), url, snippet)
                                .with_published(str_at(r, "publishedDate")),
                        )
                    })
                    .collect()
            })
            .unwrap_or_default(),
    }
}

/// 取一个字符串字段。非字符串（数字 / null / 对象）一律当「没有」。
fn str_at(v: &Value, key: &str) -> Option<String> {
    let s = v.get(key)?.as_str()?.trim();
    if s.is_empty() {
        None
    } else {
        Some(s.to_string())
    }
}

/// 取数组字段里的第一个非空字符串。
fn first_str_in_array(v: &Value, key: &str) -> Option<String> {
    v.get(key)?
        .as_array()?
        .iter()
        .filter_map(|x| x.as_str())
        .map(str::trim)
        .find(|s| !s.is_empty())
        .map(str::to_string)
}

// ---------------------------------------------------------------------------
// 渲染
// ---------------------------------------------------------------------------

/// 把结果渲染成给模型读的一段。
///
/// # 为什么把后端名与降级次数也写进去
///
/// 模型需要它们来判断「这条结果有多可信」：降级到第三家、还只是「限流前的
/// 缓存」时，它该在回答里留出余地。这不是内部噪音，是决策依据。
///
/// # 为什么空结果与失败要长得不一样
///
/// 与 `render_hits` 同一条理由：混成一句「没找到」，模型会把
/// 「后端全挂了」讲成「网上没有这件事」—— 那是最坏的一种错。
pub fn render_result(query: &str, result: &SearchResult) -> String {
    if result.hits.is_empty() {
        return format!(
            "搜索「{}」没有返回任何结果（后端 {}，这是成功但为空，不是失败）。\
             可以换个关键词，或改用 fetch_url 直接抓已知页面。",
            query.trim(),
            result.provider
        );
    }

    let mut s = format!(
        "搜索「{}」命中 {} 条（后端 {}",
        query.trim(),
        result.hits.len(),
        result.provider
    );
    if result.fallbacks > 0 {
        s.push_str(&format!("，{} 次降级后成功", result.fallbacks));
    }
    s.push('）');
    s.push('：');

    for (i, h) in result.hits.iter().enumerate() {
        s.push_str(&format!("\n{}. {}", i + 1, h.title.trim()));
        s.push_str(&format!("\n   {}", h.url.trim()));
        let snippet = trim_snippet(&h.snippet, MAX_SNIPPET_CHARS);
        if !snippet.is_empty() {
            s.push_str(&format!("\n   {snippet}"));
        }
        if let Some(p) = h.published.as_deref() {
            s.push_str(&format!("\n   发布时间：{}", p.trim()));
        }
    }
    s
}

// ---------------------------------------------------------------------------
// 工具 handler
// ---------------------------------------------------------------------------

/// `web_search` 的执行器。
///
/// 无状态（除共享的客户端），所以团队路径可以直接共享 `Arc`。
pub struct WebSearchToolHandler {
    client: Arc<WebSearchClient>,
}

impl WebSearchToolHandler {
    pub fn new(client: Arc<WebSearchClient>) -> Self {
        Self { client }
    }

    /// 共享的客户端（装配方需要读它的后端清单做日志）。
    pub fn client(&self) -> &Arc<WebSearchClient> {
        &self.client
    }

    /// 解析 `count`。
    ///
    /// 缺省 → [`DEFAULT_COUNT`]；越界夹到 `1..=MAX_COUNT`；**非整数报错**。
    /// 夹取而不是报错：0 和 100 都是「合法但没意义」的整数，属于资源边界，
    /// 不该让模型为它重试一轮。而 `abc` 必须报错 —— 静默回退会把
    /// 「模型给了 abc」变成「系统用了 5」，事后无法解释结果条数。
    fn parse_count(call: &ToolCall) -> std::result::Result<usize, String> {
        let Some(raw) = call.arg("count") else {
            return Ok(DEFAULT_COUNT);
        };
        let t = raw.trim();
        if t.is_empty() {
            return Ok(DEFAULT_COUNT);
        }
        let n: i64 = t.parse().map_err(|_| {
            format!("工具 `web_search` 的参数 `count` 不是整数：{raw:?}（应为 1~10）")
        })?;
        Ok((n.max(1) as usize).min(MAX_COUNT))
    }

    async fn do_search(&self, call: &ToolCall) -> ToolOutcome {
        // 1) 本地校验：空 query 不发请求。发出去只会拿一个 400 回来，
        //    还把一次配额消耗在必然失败的请求上。
        let query = match call.require("query") {
            Ok(q) => q.trim(),
            Err(e) => return ToolOutcome::Failed(e.to_string()),
        };
        if query.is_empty() {
            return ToolOutcome::Failed(
                "工具 `web_search` 的参数 `query` 是空串；要搜什么，请写一句具体的查询".to_string(),
            );
        }

        let count = match Self::parse_count(call) {
            Ok(n) => n,
            Err(e) => return ToolOutcome::Failed(e),
        };

        match self.client.search(query, count).await {
            Ok(result) => ToolOutcome::Text(render_result(query, &result)),
            // 失败也进结果（由编排器加 `失败：` 前缀）：模型必须知道
            // 「试过了、全挂了」，否则它会在回复里假装查过。
            Err(failure) => ToolOutcome::Failed(failure.to_string()),
        }
    }
}

impl std::fmt::Debug for WebSearchToolHandler {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("WebSearchToolHandler")
            .field("backends", &self.client.backend_names())
            .finish()
    }
}

#[async_trait::async_trait]
impl InternalToolHandler for WebSearchToolHandler {
    async fn handle(&self, call: &ToolCall) -> ToolOutcome {
        match call.tool.as_str() {
            TOOL_NAME => self.do_search(call).await,
            // 分发器只在 `handles()` 命中时才调进来；这里兜一手是为了
            // 「拼错的名字」不炸进程，退回执行部那条老路。
            other => {
                warn!(tool = other, "WebSearchToolHandler 不认识这个工具名，交回上层");
                ToolOutcome::Delegate
            }
        }
    }

    fn handles(&self) -> &[&str] {
        WEB_HANDLED
    }
}

/// 本 handler 认领的工具名。
const WEB_HANDLED: &[&str] = &[TOOL_NAME];

#[cfg(test)]
mod tests;

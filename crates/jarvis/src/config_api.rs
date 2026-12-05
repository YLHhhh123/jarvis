//! 配置读写与热重载。
//!
//! # 这个模块解决什么问题
//!
//! 改造前配置只有一个入口：进程启动时读一次 `jarvis.toml`，之后再也不看。
//! 换模型、调温度、改委派预算都必须 `systemctl restart`，而重启会掐断所有
//! 在途请求。Web UI 要做「配置设置页」，就必须有一个**能读、能校验、能写回、
//! 能部分热生效**的后端。
//!
//! # 诚实优先于功能完整
//!
//! 本模块对外暴露的 `reload` 标注（`hot` / `restart`）是**实测结论**，
//! 不是设计愿望。判定标准只有一条：改完之后，**下一次请求是否真的用新值**。
//!
//! 这条标准把大部分字段挡在了 `restart` 里，原因是本仓库的运行时结构：
//!
//! - `LlmClient` 的 `base_url` / `api_key` / `model` 是构造时的不可变字段，
//!   它被 `Arc` 装进 `Orchestrator.chat`（`Arc<dyn ChatProvider>`），
//!   `Orchestrator` 没有任何 setter。改配置换不掉已经在跑的那个客户端。
//! - `OrchestratorConfig`（`[brain.fallback]` 的去处）同理：装配时按值拷进去，
//!   只有 `config()` 只读访问器。
//! - `exec.allowed_commands` / `exec.max_concurrent` 变成了 `jarvis exec`
//!   **子进程的命令行参数**，子进程不重启就换不掉。
//! - `memory.db_path` / `memory.index_path` 对应的 SQLite 连接与向量索引
//!   已经打开，换路径等于要求它们支持热迁移。
//!
//! 唯一真正能热换的是 `team.max_delegations`：它落在
//! [`jarvis_brain::team::DelegationBudget`] 的 `AtomicUsize` 上，
//! `Supervisor::budget()` 暴露出 `&Arc<DelegationBudget>`，`set_max` 是
//! `&self` 方法。所以这一项被标成 `hot`，并且 `apply_live` 里真的去 `store`。
//!
//! 换句话说：**表里写 `hot` 的字段，`apply_live` 一定动过运行时对象；
//! 没动过的一律老实写 `restart`。** 宁可让前端看到一个「需要重启」的灰条，
//! 也不要在 `applied` 里报一个实际没生效的字段 —— 那种谎言的代价是
//! 用户改完配置以为生效了，然后花两小时排查「为什么模型没变」。
//!
//! # 写回会丢注释
//!
//! `toml` crate 的 `Value` 不保留注释与空行。写回等于把用户手写的排版
//! 全部拍平。所以 [`patch`] 的流程里**强制备份**，并把备份路径放进
//! [`ReloadReport::backup_path`] 交给前端展示。这是刻意设计的取舍：
//! 一个能被程序改写的配置文件，本来就不该承担「人类注释载体」的职责。
//!
//! # 与 `config_file` 的分工
//!
//! `config_file` 负责「TOML → `AppConfig`」这条单向解析（含默认值展开、
//! 环境变量覆盖、语义校验）。本模块负责「`AppConfig` → TOML → 文件」的
//! 反向路径，以及运行时的原子替换。两边共用同一个 [`AppConfig`] 定义，
//! 所以字段增删只需要改一处。

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use anyhow::{Context, Result};
use arc_swap::ArcSwap;
use serde_json::{json, Value};

use crate::config_file::AppConfig;

// ---------------------------------------------------------------------------
// 可热重载的状态
// ---------------------------------------------------------------------------

/// 运行时可热换的配置载体。
///
/// # 为什么分 `config` 与 `live` 两块
///
/// 配置**值**本身可以整体换掉（`ArcSwap` 无锁读，读路径零竞争），
/// 但「换了之后要通知谁」这件事不同：`team.max_delegations` 必须写进
/// 一个已经存在的 `DelegationBudget`；而执行部子进程、向量索引、LLM
/// 连接池这些根本没法换 —— 它们只能在重启时重建。
///
/// 混在一起等于强迫所有字段都走重启，那样这个模块就没有存在意义。
/// 所以分成：
///
/// * `config`：任何时刻都可以换的那份快照，`GET /v1/config` 读它；
/// * `live`：可选的运行时钩子，装配完成后由 `serve` 挂上。测试与
///   `jarvis chat` 这类没有长驻服务的场景不挂，`hot` 字段就会如实
///   降级成 `needs_restart`。
///
/// `live` 用 `Mutex<Option<..>>` 而不是 `OnceLock`：测试需要在同一个
/// 进程里反复构造/替换（每个用例一份），`OnceLock` 只能设一次。
pub struct ReloadableState {
    /// 当前配置快照。`ArcSwap` 的读是 `load()` → `Guard<Arc<..>>`，
    /// 没有锁、没有原子 RMW 争用，热路径上开销接近一次指针读。
    config: ArcSwap<AppConfig>,
    /// 运行时钩子。`None` = 没有长驻服务可通知。
    live: Mutex<Option<Arc<LiveTargets>>>,
}

/// 能够被「就地改写」的运行时对象。
///
/// 这里只放**确实有 `&self` 改写方法**的东西。写进来的每一行都意味着
/// 对应的配置项可以标 `hot`；写不进来就说明它只能 `restart`。
#[derive(Default)]
pub struct LiveTargets {
    /// 委派预算。`[team] max_delegations` 的去处。
    ///
    /// 用 `Arc` 是因为 `Supervisor` 内部持有的就是这一份 ——
    /// 见 `Supervisor::budget()` 的文档：handler 记到 A、响应从 B 读
    /// 是「委派发生了但响应里没有」的根因。我们必须改同一份。
    pub delegation_budget: Option<Arc<jarvis_brain::team::DelegationBudget>>,
}

impl std::fmt::Debug for LiveTargets {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LiveTargets")
            .field("delegation_budget", &self.delegation_budget.is_some())
            .finish()
    }
}

impl ReloadableState {
    /// 用一份配置建状态。此后所有读取都走它。
    pub fn new(cfg: AppConfig) -> Self {
        Self {
            config: ArcSwap::from_pointee(cfg),
            live: Mutex::new(None),
        }
    }

    /// 当前配置。每次调用返回一个 `Arc` 快照 —— 调用方拿到的是**一致**的
    /// 一整份配置，不会出现「读到一半被人换了」的撕裂。
    pub fn config(&self) -> Arc<AppConfig> {
        self.config.load_full()
    }

    /// 换掉配置。返回旧值，便于失败时回滚。
    ///
    /// `swap` 而不是 `store`：调用方（`patch`）需要旧值来算「哪些字段变了」，
    /// 而事后再 `load()` 一次拿到的可能已经是别人写进去的第三份。
    pub fn swap(&self, next: AppConfig) -> Arc<AppConfig> {
        self.config.swap(Arc::new(next))
    }

    /// 挂上运行时钩子。`serve` 装配完成后调一次。
    pub fn attach_live(&self, targets: LiveTargets) {
        *self.live.lock().expect("live 钩子锁未中毒") = Some(Arc::new(targets));
    }

    /// 取运行时钩子（克隆一份 `Arc`，不持锁调用）。
    ///
    /// 为什么要克隆出来再放锁：`apply_live` 里要调 `set_max`，那是外部
    /// 代码；持着锁调外部代码是死锁的经典配方。
    fn live(&self) -> Option<Arc<LiveTargets>> {
        self.live.lock().expect("live 钩子锁未中毒").clone()
    }
}

impl std::fmt::Debug for ReloadableState {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ReloadableState")
            .field("model", &self.config().llm.model)
            .finish()
    }
}

// ---------------------------------------------------------------------------
// 热重载结果
// ---------------------------------------------------------------------------

/// 一次写回 / 重载的结果。
///
/// 三个列表互不重叠，且 `applied + needs_restart + failed` 恰好等于
/// 「本次请求改到的字段」—— 前端据此渲染绿/黄/红三色。
#[derive(Debug, Clone, Default, serde::Serialize)]
pub struct ReloadReport {
    /// 成功应用的字段（点路径，如 `"llm.model"`）。
    ///
    /// **只要出现在这里，就一定动过运行时。** 见模块文档。
    pub applied: Vec<String>,
    /// 值已写进文件、但需要重启才生效的字段。
    pub needs_restart: Vec<String>,
    /// 应用失败的字段与原因。写文件成功但热应用失败的会落这里。
    pub failed: Vec<(String, String)>,
    /// 写回前的备份路径。
    pub backup_path: Option<String>,
    /// 配置文件路径（前端要能显示「改的是哪个文件」）。
    pub config_path: Option<String>,
}

impl ReloadReport {
    /// 是否真的一切都生效了（没有需要重启、没有失败）。
    pub fn fully_applied(&self) -> bool {
        self.needs_restart.is_empty() && self.failed.is_empty()
    }
}

/// `patch` / `reload` 的错误。分开是因为 HTTP 状态码不同：
/// 用户输入问题 → 400，文件/IO 问题 → 500。
#[derive(Debug)]
pub enum PatchError {
    /// 请求内容不合法（未知字段、类型不符、语义校验失败）。→ 400
    BadRequest(String),
    /// 落盘或读取失败。→ 500
    Io(String),
}

impl std::fmt::Display for PatchError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            PatchError::BadRequest(m) => write!(f, "{m}"),
            PatchError::Io(m) => write!(f, "{m}"),
        }
    }
}

impl std::error::Error for PatchError {}

impl From<anyhow::Error> for PatchError {
    fn from(e: anyhow::Error) -> Self {
        PatchError::Io(format!("{e:#}"))
    }
}

// ---------------------------------------------------------------------------
// 字段元数据表
// ---------------------------------------------------------------------------

/// 一个字段能否热生效。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReloadKind {
    /// 改完立刻生效，下一个请求就用新值。
    Hot,
    /// 值会写进文件，但要重启进程才生效。
    Restart,
}

impl ReloadKind {
    pub fn as_str(&self) -> &'static str {
        match self {
            ReloadKind::Hot => "hot",
            ReloadKind::Restart => "restart",
        }
    }
}

/// 字段的静态元数据。
struct FieldSpec {
    /// 点路径，同时也是 `PATCH` 请求体里的键。
    path: &'static str,
    /// JSON 类型：`string` / `integer` / `number` / `bool` / `string_array`。
    ty: &'static str,
    /// 给前端显示的中文标签。
    label: &'static str,
    /// 是否敏感。敏感字段的 `current` 永远不出明文。
    secret: bool,
    /// 生效方式。
    kind: ReloadKind,
}

/// 可改字段全集。
///
/// # 为什么是白名单而不是「整个 AppConfig 都让改」
///
/// 黑名单（「禁掉这几个」）会随着结构体加字段而静默放宽 —— 新加的字段
/// 自动可写，没人 review 过它能不能改。白名单则相反：新增字段默认不可改，
/// 想开放必须在这里加一行，加的时候自然会想「它 hot 还是 restart」。
///
/// # 为什么 `brain.*` 一个都不在里面
///
/// `[brain.plugins]` 是覆盖层，它的合并发生在装配期（`merge_configs`），
/// 运行期没有可改的对象；`[brain.fallback]` 进了 `OrchestratorConfig`，
/// 同样装配期定死。允许改它们只会造出「文件变了、行为没变」的错觉。
const FIELDS: &[FieldSpec] = &[
    // ---- 主对话模型 ----
    // 全部 restart：LlmClient 的这三个字段构造后不可变（见模块文档）。
    FieldSpec { path: "llm.base_url", ty: "string", label: "对话端点", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "llm.model", ty: "string", label: "模型名", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "llm.api_key", ty: "string", label: "对话 API Key", secret: true, kind: ReloadKind::Restart },
    FieldSpec { path: "llm.timeout_seconds", ty: "integer", label: "请求超时（秒）", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "llm.max_retries", ty: "integer", label: "重试次数", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "llm.temperature", ty: "number", label: "采样温度", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "llm.max_tokens", ty: "integer", label: "单次输出上限", secret: false, kind: ReloadKind::Restart },
    // ---- 向量模型 ----
    FieldSpec { path: "embedding.base_url", ty: "string", label: "向量端点", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "embedding.model", ty: "string", label: "向量模型名", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "embedding.api_key", ty: "string", label: "向量 API Key", secret: true, kind: ReloadKind::Restart },
    FieldSpec { path: "embedding.batch_size", ty: "integer", label: "向量批大小", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "embedding.timeout_seconds", ty: "integer", label: "向量超时（秒）", secret: false, kind: ReloadKind::Restart },
    // ---- 记忆 ----
    FieldSpec { path: "memory.db_path", ty: "string", label: "记忆库路径", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "memory.index_path", ty: "string", label: "向量索引路径", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "memory.top_k", ty: "integer", label: "召回条数", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "memory.half_life_hours", ty: "number", label: "衰减半衰期（小时）", secret: false, kind: ReloadKind::Restart },
    // ---- 人格 ----
    FieldSpec { path: "persona.db_path", ty: "string", label: "人格库路径", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "persona.default_persona_id", ty: "string", label: "默认人格 id", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "persona.evolve", ty: "bool", label: "人格演化", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "persona.evolve_min_turns", ty: "integer", label: "演化学最少轮数", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "persona.evolve_cooldown_turns", ty: "integer", label: "演化学冷却轮数", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "persona.evolve_min_confidence", ty: "number", label: "演化置信度下限", secret: false, kind: ReloadKind::Restart },
    // ---- 执行部 ----
    // 白名单与并发是 `jarvis exec` 子进程的启动参数，子进程不重启换不掉。
    FieldSpec { path: "exec.timeout_seconds", ty: "integer", label: "任务超时（秒）", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "exec.max_concurrent", ty: "integer", label: "并发上限", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "exec.allowed_commands", ty: "string_array", label: "命令白名单", secret: false, kind: ReloadKind::Restart },
    // ---- 日志 ----
    // tracing subscriber 用 `try_init` 装一次；本仓库没有保留 reload handle，
    // 所以这一项只能重启生效。要让它变 hot 需要在 `main::init_tracing`
    // 里改成 reload layer —— 那是另一件事，不在这轮的诚实范围内。
    FieldSpec { path: "logging.level", ty: "string", label: "日志级别", secret: false, kind: ReloadKind::Restart },
    // ---- 服务 ----
    FieldSpec { path: "server.bind", ty: "string", label: "监听地址", secret: false, kind: ReloadKind::Restart },
    FieldSpec { path: "server.ingress", ty: "string_array", label: "启用的入口", secret: false, kind: ReloadKind::Restart },
    // ---- 团队 ----
    FieldSpec { path: "team.enable", ty: "bool", label: "启用团队", secret: false, kind: ReloadKind::Restart },
    // 唯一真正 hot 的一项：落在 DelegationBudget 的原子量上。
    FieldSpec { path: "team.max_delegations", ty: "integer", label: "单轮委派上限", secret: false, kind: ReloadKind::Hot },
];

/// 按路径查字段元数据。
fn spec_of(path: &str) -> Option<&'static FieldSpec> {
    FIELDS.iter().find(|f| f.path == path)
}

// ---------------------------------------------------------------------------
// 读配置 + 脱敏
// ---------------------------------------------------------------------------

/// 读配置并脱敏。
///
/// # 脱敏口径
///
/// 敏感字段**绝不出明文**，也不出「前几位」—— 很多 key 的前缀是厂商名
/// （`sk-`），露前缀等于确认「这是哪家的 key」，属于信息泄漏。只回两样：
///
/// * `*_set`：布尔，配置里或环境变量里有没有值；
/// * `*_preview`：只在有值且长度足够时给尾 4 位，否则 `null`。
///
/// # 为什么「已设置」要把环境变量算进来
///
/// 部署时最常见的形态是「文件里 `api_key = ""`，key 在 systemd 的
/// `Environment=` 里」。只看文件会报「没配」，而服务其实跑得好好的 ——
/// 前端据此弹「请先配置 key」就成了假警报。
pub fn read_masked(cfg: &AppConfig) -> Value {
    // 先序列化再按路径打码：这样新增字段自动出现在响应里，
    // 不需要在三个地方各维护一份字段列表。
    let mut v = serde_json::to_value(cfg).unwrap_or_else(|_| json!({}));

    // LLM key：文件值 + 环境变量都算。
    let llm_key = effective_secret(&cfg.llm.api_key, crate::config_file::ENV_LLM_KEY);
    mask_secret(&mut v, "llm.api_key", llm_key.as_deref());
    // 其余 key 同理。
    let embed_key = effective_secret(&cfg.embedding.api_key, crate::config_file::ENV_EMBED_KEY);
    mask_secret(&mut v, "embedding.api_key", embed_key.as_deref());
    // 语音两把 key（节是 Option，路径可能不存在 —— mask_secret 自己会跳过）。
    mask_secret(
        &mut v,
        "audio.stt.api_key",
        non_empty(cfg.audio.stt.as_ref().map(|s| s.api_key.as_str()).unwrap_or("")).as_deref(),
    );
    mask_secret(
        &mut v,
        "audio.tts.api_key",
        non_empty(cfg.audio.tts.as_ref().map(|t| t.api_key.as_str()).unwrap_or("")).as_deref(),
    );

    // `[server.api_keys] keys` 是一整个数组。逐个打码没有意义，
    // 只回报条数 —— 前端需要的只是「开了几个客户端凭据」。
    let key_count = cfg
        .server
        .api_keys
        .keys
        .iter()
        .filter(|k| !k.trim().is_empty())
        .count();
    if let Some(slot) = value_at_mut(&mut v, "server.api_keys") {
        *slot = json!({
            "keys_set": key_count > 0,
            "count": key_count,
        });
    }

    v
}

/// 取一个敏感值的「有效值」：字段优先，空则回落到环境变量。
fn effective_secret(field: &str, env_name: &str) -> Option<String> {
    if let Some(v) = non_empty(field) {
        return Some(v);
    }
    std::env::var(env_name)
        .ok()
        .filter(|v| !v.trim().is_empty())
        .map(|v| v.trim().to_string())
}

/// trim 后非空才返回。
fn non_empty(raw: &str) -> Option<String> {
    let t = raw.trim();
    if t.is_empty() {
        None
    } else {
        Some(t.to_string())
    }
}

/// 把一个字符串敏感值替换成 `{<name>_set, <name>_preview}`。
///
/// `path` 的最后一段决定字段名（`llm.api_key` → `api_key_set`）。
fn mask_secret(root: &mut Value, path: &str, raw: Option<&str>) {
    let Some(slot) = value_at_mut(root, path) else {
        // 路径不存在（比如没配 `[audio.stt]`）—— 不是错误，跳过。
        return;
    };
    let leaf = path.rsplit('.').next().unwrap_or("secret");
    let (is_set, preview) = match raw {
        Some(s) => (true, preview_of(s)),
        None => (false, Value::Null),
    };
    let mut obj = serde_json::Map::new();
    obj.insert(format!("{leaf}_set"), Value::Bool(is_set));
    obj.insert(format!("{leaf}_preview"), preview);
    *slot = Value::Object(obj);
}

/// 尾 4 位预览。太短的 key 不预览 —— 4 位就是全部等于没脱敏。
fn preview_of(s: &str) -> Value {
    let chars: Vec<char> = s.chars().collect();
    if chars.len() < 12 {
        // 短 key 露尾 4 位可能等于露全部，宁可什么都不给。
        return Value::Null;
    }
    let tail: String = chars[chars.len() - 4..].iter().collect();
    Value::String(format!("...{tail}"))
}

/// 按点路径取可变引用。中间层不存在就返回 `None`。
fn value_at_mut<'a>(root: &'a mut Value, path: &str) -> Option<&'a mut Value> {
    let mut cur = root;
    for seg in path.split('.') {
        cur = cur.as_object_mut()?.get_mut(seg)?;
    }
    Some(cur)
}

/// 按点路径取（只读）。缺失返回 `Value::Null`。
fn value_at(root: &Value, path: &str) -> Value {
    let mut cur = root;
    for seg in path.split('.') {
        match cur.get(seg) {
            Some(next) => cur = next,
            None => return Value::Null,
        }
    }
    cur.clone()
}

// ---------------------------------------------------------------------------
// schema
// ---------------------------------------------------------------------------

/// 可改字段的元数据，给前端渲染表单用。
///
/// 每一项带 `current`，前端不需要先 `GET /v1/config` 再自己拼路径。
/// 敏感字段的 `current` 走同一套脱敏（只露尾 4 位），所以这个端点
/// 可以放心暴露给已经通过鉴权的页面。
pub fn schema(cfg: &AppConfig) -> Value {
    let raw = serde_json::to_value(cfg).unwrap_or_else(|_| json!({}));
    let fields: Vec<Value> = FIELDS
        .iter()
        .map(|f| {
            let current = if f.secret {
                // 敏感字段：只给预览，绝不给明文。
                let s = value_at(&raw, f.path);
                match s.as_str() {
                    Some(text) => match non_empty(text) {
                        Some(t) => preview_of(&t),
                        None => Value::Null,
                    },
                    None => Value::Null,
                }
            } else {
                value_at(&raw, f.path)
            };
            json!({
                "path": f.path,
                "type": f.ty,
                "label": f.label,
                "secret": f.secret,
                "reload": f.kind.as_str(),
                "current": current,
            })
        })
        .collect();

    json!({
        "fields": fields,
        "config_path": Value::Null,
    })
}

// ---------------------------------------------------------------------------
// patch：校验 → 备份 → 原子写 → 热应用
// ---------------------------------------------------------------------------

/// 局部更新配置：写回文件 + 热应用能应用的部分。
///
/// # 流程（顺序不可换）
///
/// 1. **校验 patch**：未知字段、类型不符 → [`PatchError::BadRequest`]；
/// 2. **合并**：文件按 TOML 文档层合并（保留用户没碰的键）、内存按结构体层合并；
/// 3. **语义校验**：渲染出的文本重新走一遍 `config_file::from_toml_str` +
///    `AppConfig::validate` —— 两者都过才继续；
/// 4. **备份**：`jarvis.toml.bak-<UTC 时间戳>`；
/// 5. **原子写**：写 `*.tmp` → `sync_all` → `rename`；
/// 6. **分类**：按 [`FIELDS`] 的 `kind` 填 `applied` / `needs_restart`；
/// 7. **热应用**：只对 `hot` 字段动运行时对象。
///
/// 校验在写之前：这条顺序保证了「400 时文件一定没变」，
/// 而「文件变了但校验没过」是没法向用户解释的状态。
pub fn patch(state: &ReloadableState, path: &Path, patch: &Value) -> Result<ReloadReport, PatchError> {    let obj = patch
        .as_object()
        .ok_or_else(|| PatchError::BadRequest("请求体必须是 JSON 对象".to_string()))?;
    if obj.is_empty() {
        return Err(PatchError::BadRequest("patch 为空，没有要改的字段".to_string()));
    }

    // 1) 校验每个键：必须是已知路径，类型必须对。
    for (key, val) in obj {
        let spec = spec_of(key).ok_or_else(|| {
            PatchError::BadRequest(format!(
                "未知字段 {key:?}：可改字段见 GET /v1/config/schema"
            ))
        })?;
        if !type_matches(spec.ty, val) {
            return Err(PatchError::BadRequest(format!(
                "字段 {key} 期望 {}，实际 {}",
                spec.ty,
                json_type_name(val)
            )));
        }
    }

    // 2) 读现有文件文本。文件不存在时按空文档处理（首次生成配置）。
    let existed = path.is_file();
    let original_text = if existed {
        std::fs::read_to_string(path)
            .map_err(|e| PatchError::Io(format!("读取配置文件失败 {}: {e}", path.display())))?
    } else {
        String::new()
    };

    // 3) 文件层合并：解析成 toml::Value，逐路径覆盖。
    //    走文档层而不是「结构体整份重渲染」，是为了不把用户的默认值、
    //    未改动的节、相对路径全部展开成一坨 —— 那会让 diff 没法看。
    let mut doc: toml::Value = if original_text.trim().is_empty() {
        toml::Value::Table(toml::map::Map::new())
    } else {
        toml::from_str(&original_text)
            .map_err(|e| PatchError::BadRequest(format!("现有配置文件不是合法 TOML: {e}")))?
    };
    for (key, val) in obj {
        set_toml_path(&mut doc, key, json_to_toml(val)?)?;
    }
    let next_text = toml::to_string(&doc)
        .map_err(|e| PatchError::Io(format!("重新序列化 TOML 失败: {e}")))?;

    // 4) 语义校验：渲染出来的文本必须能被真正解析并通过 validate。
    //    这一步同时覆盖了「类型对了但语义非法」（比如 temperature = 5.0）。
    let parsed = crate::config_file::from_toml_str(&next_text)
        .map_err(|e| PatchError::BadRequest(format!("合并后的配置无法解析: {e:#}")))?;
    parsed
        .validate()
        .map_err(|e| PatchError::BadRequest(format!("配置校验失败: {e:#}")))?;

    // 5) 内存侧的新配置：以**当前生效值**为底，覆盖被改的字段。
    //
    //    为什么不用 `parsed` 直接当新生效值：`parsed` 是「文件内容」的解析结果，
    //    不含环境变量覆盖（`build(text, false)` 刻意跳过 env）。若拿它当生效值，
    //    一个只靠 `JARVIS_LLM_KEY` 拿凭据的部署会在 patch 之后丢掉凭据 ——
    //    那是灾难性的静默降级。
    let current = state.config();
    let mut next = (*current).clone();
    {
        let mut cur_json = serde_json::to_value(&next)
            .map_err(|e| PatchError::Io(format!("序列化当前配置失败: {e}")))?;
        for (key, val) in obj {
            set_json_path(&mut cur_json, key, val.clone())?;
        }
        next = serde_json::from_value(cur_json)
            .map_err(|e| PatchError::BadRequest(format!("合并后的配置无法反序列化: {e}")))?;
    }
    next.validate()
        .map_err(|e| PatchError::BadRequest(format!("配置校验失败: {e:#}")))?;

    // 6) 备份（写之前）。
    let backup_path = if existed {
        let bak = backup_path_for(path);
        std::fs::write(&bak, original_text.as_bytes())
            .map_err(|e| PatchError::Io(format!("写备份失败 {}: {e}", bak.display())))?;
        Some(bak.display().to_string())
    } else {
        None
    };

    // 7) 原子写。
    atomic_write(path, &next_text)?;

    // 8) 分类 + 热应用。
    let mut report = ReloadReport {
        config_path: Some(path.display().to_string()),
        backup_path,
        ..Default::default()
    };
    apply_live(state, &current, &next, obj.keys(), &mut report);

    // 9) 换快照。
    state.swap(next);

    Ok(report)
}

/// 从文件重新加载配置并应用。
///
/// 与 [`patch`] 的区别：不写文件，只读。前端「丢弃我的修改、用盘上的」走这里。
///
/// 读取走 `config_file::load(Some(path))`，它会展开环境变量覆盖并
/// 解析相对路径 —— 与进程启动时完全同一条路径，所以重载后的值
/// 与「重启一次」得到的一致。
pub fn reload_from_file(state: &ReloadableState, path: &Path) -> Result<ReloadReport, PatchError> {
    if !path.is_file() {
        return Err(PatchError::BadRequest(format!(
            "配置文件不存在: {}",
            path.display()
        )));
    }
    let next = crate::config_file::load(Some(path))
        .map_err(|e| PatchError::BadRequest(format!("读取配置失败: {e:#}")))?;
    next.validate()
        .map_err(|e| PatchError::BadRequest(format!("配置校验失败: {e:#}")))?;

    let current = state.config();
    let changed = changed_paths(&current, &next);
    let mut report = ReloadReport {
        config_path: Some(path.display().to_string()),
        ..Default::default()
    };
    apply_live(state, &current, &next, changed.iter(), &mut report);
    state.swap(next);
    Ok(report)
}

/// 列出两份配置之间变化了的**可改字段**路径。
///
/// 只比 [`FIELDS`] 里的字段：`brain.plugins` 这类不可改的东西变了也不该
/// 出现在报告里 —— 报告是给「我刚改了什么」用的，不是 diff 工具。
fn changed_paths(a: &AppConfig, b: &AppConfig) -> Vec<String> {
    let (ja, jb) = match (serde_json::to_value(a), serde_json::to_value(b)) {
        (Ok(x), Ok(y)) => (x, y),
        _ => return Vec::new(),
    };
    FIELDS
        .iter()
        .filter(|f| value_at(&ja, f.path) != value_at(&jb, f.path))
        .map(|f| f.path.to_string())
        .collect()
}

/// 按字段的 `kind` 分类，并对 `hot` 字段真的动运行时。
///
/// # 这里的「诚实」具体长什么样
///
/// * `kind == Hot` 且 `live` 钩子在 → 执行改写，成功进 `applied`；
/// * `kind == Hot` 但 `live` 不在（比如 `jarvis chat` 没挂钩子）→
///   进 `needs_restart`，**不撒谎**说生效了；
/// * `kind == Restart` → 进 `needs_restart`。
fn apply_live<'a>(
    state: &ReloadableState,
    _old: &AppConfig,
    next: &AppConfig,
    changed: impl Iterator<Item = &'a String>,
    report: &mut ReloadReport,
) {
    let live = state.live();
    for path in changed {
        let Some(spec) = spec_of(path) else {
            // 不在白名单里（可能来自 `changed_paths` 之外的调用）→ 忽略。
            continue;
        };
        match spec.kind {
            ReloadKind::Restart => report.needs_restart.push(path.clone()),
            ReloadKind::Hot => {
                match apply_one_hot(live.as_deref(), path, next) {
                    Ok(true) => report.applied.push(path.clone()),
                    // 钩子没挂：值在文件里了，但要重启。诚实地说需要重启。
                    Ok(false) => report.needs_restart.push(path.clone()),
                    Err(e) => report.failed.push((path.clone(), e)),
                }
            }
        }
    }
    // 保持输出稳定：按路径排序，前端渲染不会每次顺序不同。
    report.applied.sort();
    report.needs_restart.sort();
    report.failed.sort_by(|a, b| a.0.cmp(&b.0));
}

/// 执行单个 hot 字段的运行时改写。`Ok(false)` = 没有可改写的目标。
fn apply_one_hot(live: Option<&LiveTargets>, path: &str, next: &AppConfig) -> Result<bool, String> {
    let Some(live) = live else {
        return Ok(false);
    };
    match path {
        "team.max_delegations" => {
            let Some(budget) = live.delegation_budget.as_ref() else {
                // 团队没启用：没有预算对象可改。
                return Ok(false);
            };
            // `set_max` 是原子 store，已经用掉的次数不回退（见其文档）。
            budget.set_max(next.team.max_delegations);
            Ok(true)
        }
        // 白名单里标了 hot 却没有实现 —— 这是代码 bug，报出来而不是静默。
        other => Err(format!("内部错误：字段 {other} 标了 hot 但缺少应用逻辑")),
    }
}

// ---------------------------------------------------------------------------
// TOML / JSON 互转
// ---------------------------------------------------------------------------

/// 在 TOML 文档里按点路径赋值，中间表不存在就建。
fn set_toml_path(doc: &mut toml::Value, path: &str, val: toml::Value) -> Result<(), PatchError> {
    let segs: Vec<&str> = path.split('.').collect();
    let (last, parents) = segs
        .split_last()
        .ok_or_else(|| PatchError::BadRequest(format!("字段路径为空: {path:?}")))?;

    let mut cur = doc;
    for seg in parents {
        // 中间层不是表 → 说明现有文件结构与我们预期不符，明确报错。
        if !cur.is_table() {
            return Err(PatchError::BadRequest(format!(
                "字段 {path} 的父级不是表，现有配置结构异常"
            )));
        }
        let table = cur.as_table_mut().expect("上面刚判过 is_table");
        let entry = table
            .entry((*seg).to_string())
            .or_insert_with(|| toml::Value::Table(toml::map::Map::new()));
        if !entry.is_table() {
            // 例如现有 `llm = "x"`，又想设 `llm.model`。
            return Err(PatchError::BadRequest(format!(
                "字段 {path} 的父级 {:?} 不是表",
                seg
            )));
        }
        cur = entry;
    }

    cur.as_table_mut()
        .ok_or_else(|| PatchError::BadRequest(format!("字段 {path} 的父级不是表")))?
        .insert((*last).to_string(), val);
    Ok(())
}

/// JSON 值 → TOML 值。只支持 schema 里出现的类型。
fn json_to_toml(v: &Value) -> Result<toml::Value, PatchError> {
    Ok(match v {
        Value::String(s) => toml::Value::String(s.clone()),
        Value::Bool(b) => toml::Value::Boolean(*b),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                toml::Value::Integer(i)
            } else if let Some(f) = n.as_f64() {
                toml::Value::Float(f)
            } else {
                return Err(PatchError::BadRequest(format!("无法转换的数字: {n}")));
            }
        }
        Value::Array(items) => {
            let mut out = Vec::with_capacity(items.len());
            for it in items {
                out.push(json_to_toml(it)?);
            }
            toml::Value::Array(out)
        }
        Value::Null => {
            return Err(PatchError::BadRequest(
                "不支持 null：要清空字符串请传空串，要清空数组请传 []".to_string(),
            ))
        }
        Value::Object(_) => {
            return Err(PatchError::BadRequest(
                "patch 只接受叶子字段，不接受整节覆盖".to_string(),
            ))
        }
    })
}

/// 在 JSON 里按点路径赋值，中间对象不存在就建。
fn set_json_path(root: &mut Value, path: &str, val: Value) -> Result<(), PatchError> {
    let segs: Vec<&str> = path.split('.').collect();
    let (last, parents) = segs
        .split_last()
        .ok_or_else(|| PatchError::BadRequest(format!("字段路径为空: {path:?}")))?;

    let mut cur = root;
    for seg in parents {
        if !cur.is_object() {
            return Err(PatchError::BadRequest(format!(
                "字段 {path} 的父级不是对象"
            )));
        }
        let obj = cur.as_object_mut().expect("上面刚判过 is_object");
        cur = obj
            .entry((*seg).to_string())
            .or_insert_with(|| json!({}));
    }
    cur.as_object_mut()
        .ok_or_else(|| PatchError::BadRequest(format!("字段 {path} 的父级不是对象")))?
        .insert((*last).to_string(), val);
    Ok(())
}

/// JSON 值的类型名，用于错误文案。
fn json_type_name(v: &Value) -> &'static str {
    match v {
        Value::Null => "null",
        Value::Bool(_) => "bool",
        Value::Number(n) if n.is_i64() || n.is_u64() => "integer",
        Value::Number(_) => "number",
        Value::String(_) => "string",
        Value::Array(_) => "array",
        Value::Object(_) => "object",
    }
}

/// schema 声明的类型是否接受这个 JSON 值。
fn type_matches(ty: &str, v: &Value) -> bool {
    match ty {
        "string" => v.is_string(),
        // 整数也接受 `3.0` 这种写法？不接受 —— TOML 里 `3.0` 是浮点，
        // 反序列化到 usize 会失败。提前在 400 里说清楚比让 toml 报错好。
        "integer" => v.as_i64().is_some() || v.as_u64().is_some(),
        "number" => v.is_number(),
        "bool" => v.is_boolean(),
        "string_array" => v
            .as_array()
            .map(|a| a.iter().all(|x| x.is_string()))
            .unwrap_or(false),
        _ => false,
    }
}

// ---------------------------------------------------------------------------
// 备份与原子写
// ---------------------------------------------------------------------------

/// `jarvis.toml` → `jarvis.toml.bak-20261205-131500`。
///
/// 时间戳用 UTC 且**不含冒号**：Windows 文件名不允许 `:`，
/// 而这份代码要在两个平台上跑。
fn backup_path_for(path: &Path) -> PathBuf {
    let name = path
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| "jarvis.toml".to_string());
    let stamp = utc_stamp();
    // 同一秒内连改两次会撞名 —— 加一个纳秒后缀避免覆盖前一次的备份。
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.subsec_nanos())
        .unwrap_or(0);
    path.with_file_name(format!("{name}.bak-{stamp}-{nanos:09}"))
}

/// `YYYYMMDD-HHMMSS`（UTC）。
///
/// 为什么不引 chrono：本 crate 只需要一个固定格式的时间戳，
/// 为了 6 个数字拉一个日期库不值得。这里用的是 Howard Hinnant 的
/// civil_from_days 算法（公历，处理了闰年）。
fn utc_stamp() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let (h, mi, s) = (rem / 3600, (rem % 3600) / 60, rem % 60);
    let (y, m, d) = civil_from_days(days);
    format!("{y:04}{m:02}{d:02}-{h:02}{mi:02}{s:02}")
}

/// 从「1970-01-01 起的天数」算公历年月日。算法出处见 [`utc_stamp`]。
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64; // [0, 146096]
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365; // [0, 399]
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100); // [0, 365]
    let mp = (5 * doy + 2) / 153; // [0, 11]
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32; // [1, 31]
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32; // [1, 12]
    (if m <= 2 { y + 1 } else { y }, m, d)
}

/// 原子写：写 tmp → fsync → rename。
///
/// # 为什么要 fsync
///
/// 只 `write` + `rename` 在断电时会得到「文件名对、内容空」的 0 字节配置，
/// 那比不写更糟：服务下次启动读到空文件，静默走全默认配置。
/// `sync_all` 保证数据落盘之后才换名。
///
/// # 为什么 rename 是原子的
///
/// POSIX 与 Windows 上 `rename` 覆盖同目录已有文件都是原子替换
/// （Windows 走 `MoveFileExW` + `REPLACE_EXISTING`）。读者要么看到旧文件，
/// 要么看到新文件，不存在半个文件。
fn atomic_write(path: &Path, text: &str) -> Result<(), PatchError> {
    use std::io::Write;

    let name = path
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| "jarvis.toml".to_string());
    let tmp = path.with_file_name(format!("{name}.tmp"));

    if let Some(dir) = path.parent() {
        if !dir.as_os_str().is_empty() && !dir.exists() {
            std::fs::create_dir_all(dir)
                .map_err(|e| PatchError::Io(format!("创建目录失败 {}: {e}", dir.display())))?;
        }
    }

    {
        let mut f = std::fs::File::create(&tmp)
            .map_err(|e| PatchError::Io(format!("创建临时文件失败 {}: {e}", tmp.display())))?;
        f.write_all(text.as_bytes())
            .map_err(|e| PatchError::Io(format!("写临时文件失败: {e}")))?;
        f.sync_all()
            .map_err(|e| PatchError::Io(format!("fsync 临时文件失败: {e}")))?;
    }

    std::fs::rename(&tmp, path).map_err(|e| {
        // 失败时清掉 tmp，别留垃圾。
        let _ = std::fs::remove_file(&tmp);
        PatchError::Io(format!("替换配置文件失败 {}: {e}", path.display()))
    })?;

    Ok(())
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex as StdMutex;

    /// 环境变量是进程级全局状态，改它的用例必须串行。
    ///
    /// 为什么不用 `--test-threads=1` 就够了：那只是**默认**串行，
    /// 而别的测试模块可能并发跑在同一个进程里。这把锁是给本模块兜底。
    static ENV_LOCK: StdMutex<()> = StdMutex::new(());

    /// 临时文件路径（唯一）。
    fn temp_toml(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "jarvis-cfgapi-{tag}-{}",
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&dir).expect("建临时目录");
        dir.join("jarvis.toml")
    }

    /// 一份「文件里 key 为空」的配置。
    fn cfg_without_key() -> AppConfig {
        crate::config_file::from_toml_str("").expect("默认配置应可解析")
    }

    // ---- 阶段 2 验收 ----

    /// 1. `read_masked` 不含明文 key。
    #[test]
    fn read_masked_never_contains_plaintext_key() {
        let _g = ENV_LOCK.lock().unwrap();
        // 环境变量清干净，避免宿主机上的真实 key 干扰断言。
        std::env::remove_var(crate::config_file::ENV_LLM_KEY);

        let mut cfg = cfg_without_key();
        let secret = "sk-verysecretvalue-1234567890-abcdef";
        cfg.llm.api_key = secret.to_string();
        cfg.embedding.api_key = "sk-embedsecret-0987654321-zyxwvu".to_string();

        let masked = read_masked(&cfg);
        let text = masked.to_string();

        assert!(
            !text.contains(secret),
            "脱敏结果里出现了 LLM 明文 key: {text}"
        );
        assert!(
            !text.contains("sk-embedsecret-0987654321-zyxwvu"),
            "脱敏结果里出现了嵌入明文 key: {text}"
        );
        assert_eq!(masked["llm"]["api_key"]["api_key_set"], json!(true));
        // 只露尾 4 位。
        assert_eq!(masked["llm"]["api_key"]["api_key_preview"], json!("...cdef"));
    }

    /// 2. 配置文件空但环境变量有 → `api_key_set` 为 true。
    #[test]
    fn api_key_set_true_when_only_env_has_key() {
        let _g = ENV_LOCK.lock().unwrap();
        std::env::set_var(crate::config_file::ENV_LLM_KEY, "sk-from-env-only-999");

        let cfg = cfg_without_key();
        assert!(cfg.llm.api_key.trim().is_empty(), "前提：文件里是空的");

        let masked = read_masked(&cfg);
        assert_eq!(
            masked["llm"]["api_key"]["api_key_set"],
            json!(true),
            "环境变量有 key 时必须报「已设置」: {masked}"
        );

        std::env::remove_var(crate::config_file::ENV_LLM_KEY);
    }

    /// 3. schema 含全部可改字段。
    #[test]
    fn schema_lists_every_editable_field() {
        let cfg = cfg_without_key();
        let s = schema(&cfg);
        let fields = s["fields"].as_array().expect("fields 必须是数组");

        assert_eq!(fields.len(), FIELDS.len(), "schema 条数应与白名单一致");
        for spec in FIELDS {
            let hit = fields
                .iter()
                .find(|f| f["path"] == json!(spec.path))
                .unwrap_or_else(|| panic!("schema 缺字段 {}", spec.path));
            assert_eq!(hit["type"], json!(spec.ty), "{} 类型不符", spec.path);
            assert_eq!(hit["label"], json!(spec.label), "{} 标签不符", spec.path);
            assert_eq!(
                hit["reload"],
                json!(spec.kind.as_str()),
                "{} reload 标注不符",
                spec.path
            );
        }
    }

    /// 4. reload 标注符合**实测**表。
    ///
    /// 这张表就是 [`FIELDS`]，测试把它逐条钉死：任何人把某个字段改成 `hot`
    /// 而不实现 `apply_one_hot`，这条测试不会红 —— 但 `apply_one_hot` 的
    /// `other => Err(..)` 会在运行期把 `failed` 填出来。两者配合才挡住
    /// 「标了 hot 其实没生效」。
    #[test]
    fn reload_annotations_match_reality() {
        let cfg = cfg_without_key();
        let s = schema(&cfg);
        let fields = s["fields"].as_array().unwrap();

        let hot: Vec<&str> = fields
            .iter()
            .filter(|f| f["reload"] == json!("hot"))
            .map(|f| f["path"].as_str().unwrap())
            .collect();
        // 目前唯一能真热换的只有委派预算。
        assert_eq!(hot, vec!["team.max_delegations"], "hot 字段集合变了: {hot:?}");

        // 敏感字段必须被标出来，否则前端会把预览当明文显示。
        for p in ["llm.api_key", "embedding.api_key"] {
            let f = fields.iter().find(|f| f["path"] == json!(p)).unwrap();
            assert_eq!(f["secret"], json!(true), "{p} 必须标 secret");
        }
    }

    /// 敏感字段在 schema 里也不出明文。
    #[test]
    fn schema_masks_secret_current_value() {
        let _g = ENV_LOCK.lock().unwrap();
        std::env::remove_var(crate::config_file::ENV_LLM_KEY);
        let mut cfg = cfg_without_key();
        cfg.llm.api_key = "sk-schema-leak-check-abcdefghij".to_string();

        let s = schema(&cfg).to_string();
        assert!(!s.contains("sk-schema-leak-check"), "schema 泄漏了明文: {s}");
    }

    // ---- 阶段 3 验收 ----

    /// 5. patch 单字段 → 文件变化正确。
    #[test]
    fn patch_single_field_writes_file() {
        let path = temp_toml("single");
        std::fs::write(&path, "[llm]\nmodel = \"old-model\"\n").unwrap();
        let state = ReloadableState::new(cfg_without_key());

        let report = patch(&state, &path, &json!({"llm.model": "new-model"})).expect("patch 应成功");

        let text = std::fs::read_to_string(&path).unwrap();
        assert!(text.contains("new-model"), "文件没写进去: {text}");
        assert!(!text.contains("old-model"), "旧值还在: {text}");
        // 内存快照同步换了。
        assert_eq!(state.config().llm.model, "new-model");
        // 模型是 restart 类，必须诚实地出现在 needs_restart。
        assert!(report.needs_restart.iter().any(|p| p == "llm.model"));
        assert!(!report.applied.iter().any(|p| p == "llm.model"));
    }

    /// 6. patch 非法值 → 400 且文件未变。
    #[test]
    fn patch_invalid_value_leaves_file_untouched() {
        let path = temp_toml("invalid");
        let original = "[llm]\nmodel = \"keep-me\"\n";
        std::fs::write(&path, original).unwrap();
        let state = ReloadableState::new(cfg_without_key());

        // temperature 超出 0.0..=2.0，类型对但语义非法。
        let err = patch(&state, &path, &json!({"llm.temperature": 9.0}))
            .expect_err("越界温度必须被拒");
        assert!(
            matches!(err, PatchError::BadRequest(_)),
            "应是 400 类错误: {err:?}"
        );

        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            original,
            "400 时文件必须原样不动"
        );
        assert_eq!(state.config().llm.temperature, 0.7, "快照不该被改");
    }

    /// 7. patch 未知字段 → 400。
    #[test]
    fn patch_unknown_field_is_rejected() {
        let path = temp_toml("unknown");
        std::fs::write(&path, "[llm]\nmodel = \"x\"\n").unwrap();
        let state = ReloadableState::new(cfg_without_key());

        let err = patch(&state, &path, &json!({"llm.nonexistent": "v"}))
            .expect_err("未知字段必须被拒");
        match err {
            PatchError::BadRequest(m) => assert!(m.contains("未知字段"), "文案要说清楚: {m}"),
            other => panic!("应是 BadRequest，实际 {other:?}"),
        }
        // 类型不符也是 400。
        let err2 = patch(&state, &path, &json!({"llm.model": 123})).expect_err("类型不符必须被拒");
        assert!(matches!(err2, PatchError::BadRequest(_)));
    }

    /// 8. 备份文件存在且内容等于改前。
    #[test]
    fn patch_creates_backup_with_original_content() {
        let path = temp_toml("backup");
        let original = "[llm]\nmodel = \"before\"\n# 这行注释会丢，但备份里还在\n";
        std::fs::write(&path, original).unwrap();
        let state = ReloadableState::new(cfg_without_key());

        let report = patch(&state, &path, &json!({"llm.model": "after"})).expect("patch 应成功");

        let bak = report.backup_path.expect("必须回报备份路径");
        let bak_path = PathBuf::from(&bak);
        assert!(bak_path.is_file(), "备份文件不存在: {bak}");
        assert_eq!(
            std::fs::read_to_string(&bak_path).unwrap(),
            original,
            "备份内容必须逐字等于改前"
        );
        // 注释确实丢了 —— 这是 toml crate 的已知行为，必须被文档化。
        let now = std::fs::read_to_string(&path).unwrap();
        assert!(!now.contains("这行注释会丢"), "写回会拍平注释: {now}");
    }

    /// 9. 写回的 TOML 能重新解析，且解析结果包含新值。
    #[test]
    fn written_toml_reparses() {
        let path = temp_toml("reparse");
        std::fs::write(&path, "[llm]\nmodel = \"m0\"\n[memory]\ntop_k = 8\n").unwrap();
        let state = ReloadableState::new(cfg_without_key());

        patch(
            &state,
            &path,
            &json!({"memory.top_k": 20, "exec.allowed_commands": ["ls", "cat"]}),
        )
        .expect("patch 应成功");

        let text = std::fs::read_to_string(&path).unwrap();
        let parsed = crate::config_file::from_toml_str(&text).expect("写回的 TOML 必须可解析");
        assert_eq!(parsed.memory.top_k, 20);
        assert_eq!(parsed.exec.allowed_commands, vec!["ls", "cat"]);
        // 没碰的字段保持原样。
        assert_eq!(parsed.llm.model, "m0");
    }

    /// hot 字段在没有 live 钩子时必须进 `needs_restart`，不能谎报 applied。
    #[test]
    fn hot_field_without_hook_reports_restart() {
        let path = temp_toml("hot-nohook");
        std::fs::write(&path, "[team]\nenable = true\nmax_delegations = 3\n").unwrap();
        let state = ReloadableState::new(cfg_without_key());

        let report = patch(&state, &path, &json!({"team.max_delegations": 7}))
            .expect("patch 应成功");

        assert!(report.applied.is_empty(), "没有钩子不能报 applied: {report:?}");
        assert!(report
            .needs_restart
            .iter()
            .any(|p| p == "team.max_delegations"));
    }

    /// hot 字段挂了钩子时真的改到运行时对象。
    #[test]
    fn hot_field_applies_to_live_budget() {
        let path = temp_toml("hot-live");
        std::fs::write(&path, "[team]\nenable = true\nmax_delegations = 3\n").unwrap();
        let state = ReloadableState::new(cfg_without_key());

        let budget = Arc::new(jarvis_brain::team::DelegationBudget::new(3));
        state.attach_live(LiveTargets {
            delegation_budget: Some(budget.clone()),
        });

        let report = patch(&state, &path, &json!({"team.max_delegations": 9}))
            .expect("patch 应成功");

        assert_eq!(report.applied, vec!["team.max_delegations".to_string()]);
        assert!(report.needs_restart.is_empty(), "不该有 restart: {report:?}");
        assert_eq!(budget.max(), 9, "运行时预算必须真的变了");
        assert!(report.fully_applied());
    }

    /// 首次生成配置（文件不存在）也能工作，且不产生备份。
    #[test]
    fn patch_creates_file_when_absent() {
        let path = temp_toml("create");
        assert!(!path.exists());
        let state = ReloadableState::new(cfg_without_key());

        let report = patch(&state, &path, &json!({"llm.model": "fresh"})).expect("应能创建");
        assert!(path.is_file());
        assert!(report.backup_path.is_none(), "没有旧文件就没有备份");
    }

    /// `reload_from_file` 从盘上读，不写文件。
    #[test]
    fn reload_reads_file_without_writing() {
        let path = temp_toml("reload");
        std::fs::write(&path, "[llm]\nmodel = \"from-disk\"\n").unwrap();
        let state = ReloadableState::new(cfg_without_key());

        let before = std::fs::read_to_string(&path).unwrap();
        let report = reload_from_file(&state, &path).expect("reload 应成功");
        let after = std::fs::read_to_string(&path).unwrap();

        assert_eq!(before, after, "reload 不该写文件");
        assert_eq!(state.config().llm.model, "from-disk");
        assert!(
            report.needs_restart.iter().any(|p| p == "llm.model"),
            "模型变了要报 restart: {report:?}"
        );
    }

    /// 时间戳格式是 `YYYYMMDD-HHMMSS`，且不含冒号（Windows 文件名限制）。
    #[test]
    fn utc_stamp_shape() {
        let s = utc_stamp();
        assert_eq!(s.len(), 15, "长度应为 15: {s}");
        assert_eq!(&s[8..9], "-", "第 9 位应是分隔符: {s}");
        assert!(!s.contains(':'), "不能含冒号: {s}");
        assert!(
            s.chars().filter(|c| c.is_ascii_digit()).count() >= 14,
            "应含 14 位数字: {s}"
        );
    }

    /// 已知日期的换算正确（1970-01-01 与 2024-02-29 闰日）。
    #[test]
    fn civil_date_conversion() {
        assert_eq!(civil_from_days(0), (1970, 1, 1));
        // 2024-02-29 = 19782 天
        assert_eq!(civil_from_days(19782), (2024, 2, 29));
    }
}

//! 存储后端抽象：把「记忆/人格存在哪儿」从「内核怎么用」里拆出来。
//!
//! # 为什么抽这一层
//!
//! 在抽之前，`MemoryStore` 直接握着 `rusqlite::Connection`：想换 Postgres、
//! 换成远程服务、或者只是在测试里换成一个内存表，都必须改内核代码。
//! 而记忆库恰好是最可能被换的一层 —— 单机部署用 SQLite 够用，
//! 多副本部署就要共享存储。把「存储」与「使用」绑死，等于把部署形态也绑死了。
//!
//! # 为什么方法收 `&self` 而不是 `&mut self`
//!
//! 实现内部自己加锁（SQLite 是 `Mutex<Connection>`，内存版是 `RwLock`）。
//! 用 `&mut self` 会逼调用方把 store 包进 `Arc<Mutex<..>>`，
//! 那等于把并发策略从实现里挪到调用方 —— 换后端时调用方也要跟着改，
//! 抽象就白抽了。收 `&self` 让「怎么并发」成为后端自己的事。
//!
//! # 结果一致性
//!
//! 关键词匹配、排序、衰减公式**全部**写在共享的纯函数里
//! （[`rank_memories`] / [`decayed_importance`]），两个后端只负责存取。
//! 这不是为了少写代码，而是为了让「同一组操作在不同后端上给出相同结果」
//! 成为可断言的事实 —— 否则 `InMemoryBackend` 只能证明 trait 编得过，
//! 证明不了它真的等价。

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::{Arc, RwLock};

use crate::error::{CoreError, Result};
use crate::model::memory::clamp_importance;
use crate::model::{CorePersona, EvolvedTrait, Memory, MemoryKind};

// ---------------------------------------------------------------------------
// 能力自报
// ---------------------------------------------------------------------------

/// 后端能力自报。
///
/// 为什么需要：上层想用某个优化（比如「有事务就整批提交」）时，
/// 不能靠 `downcast` 猜实现类型 —— 那又把具体类型绑回调用方了。
/// 让实现自己说「我有什么」，上层据此降级，才是可替换的样子。
///
/// 三个字段都必须是**诚实的**：报 `true` 却做不到，比报 `false` 更糟，
/// 因为调用方会按 `true` 写一条只在某个后端上成立的路径。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BackendCapabilities {
    /// 支持全文检索（不是只能前缀匹配）。
    ///
    /// 这里的口径是「能命中正文中任意位置的词」，不要求倒排索引。
    pub full_text_search: bool,
    /// 支持事务。
    ///
    /// `false` 意味着「一次批量写入中途失败会留下前半截」，
    /// 调用方要么自己补偿，要么接受部分成功。
    pub transactions: bool,
    /// 支持并发写。
    ///
    /// `false` 意味着写入被实现内部串行化（SQLite 单写者就是这样），
    /// 高并发写场景下调用方不该指望吞吐随线程数线性增长。
    pub concurrent_writes: bool,
}

impl Default for BackendCapabilities {
    /// 最保守的默认：什么优化都不假设。
    fn default() -> Self {
        Self {
            full_text_search: false,
            transactions: false,
            concurrent_writes: false,
        }
    }
}

// ---------------------------------------------------------------------------
// 归属过滤（分层累加检索）
// ---------------------------------------------------------------------------

/// 当前场景：群聊还是私聊。决定「哪些归属的记忆可见」。
///
/// 两个变体不是「同一件事的两种参数」，而是**两套可见性规则**：
///
/// - [`OwnerContext::Private`]：①全局 ②自己的私聊记忆 ③自己参与过的群的记忆
/// - [`OwnerContext::Group`]  ：①全局 ②**这一个**群的记忆
///
/// 差别在于群聊里看不到任何人的私聊记忆（包括自己的）——
/// 「在群里说的话」与「私下说的话」是两种不同的承诺，
/// 把它们混在一个上下文里，一次手滑就是把私聊内容念给全群听。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum OwnerContext {
    /// 私聊。
    Private,
    /// 群聊。
    Group,
}

impl OwnerContext {
    /// 是否私聊。
    pub fn is_private(self) -> bool {
        matches!(self, OwnerContext::Private)
    }

    /// 是否群聊。
    pub fn is_group(self) -> bool {
        matches!(self, OwnerContext::Group)
    }
}

/// 检索时的归属过滤条件。
///
/// # 为什么 `groups` 由调用方填，而不是后端去查
///
/// 「这个用户参与过哪些群」不是存储层能回答的问题 —— 它是**消息历史**的
/// 派生事实。让 `rank_memories` 去反查会把它从一个纯函数变成有 I/O 的东西，
/// 两个后端「给出相同结果」这条契约立刻失效。
///
/// 所以：调用方（每轮对话一次，`IdentityBackend::groups_of_user`）把已知的
/// 群列表填进来，`rank_memories` 只做纯匹配。代价写在
/// `docs/MEMORY-OWNERSHIP.md` 里：**这个列表只可能不全，不可能越权** ——
/// 空列表的后果是「少看到几条群记忆」，不是「看到不该看的」。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct OwnerFilter {
    /// 当前用户（内部 id，`identities.internal_id`）。
    pub user: Option<String>,
    /// 当前群（内部 id）。
    pub group: Option<String>,
    /// 当前场景是群聊还是私聊。
    pub context: OwnerContext,
    /// 该用户已知参与过的群（内部 id）。私聊场景下用来放宽群记忆的可见性。
    ///
    /// 群聊场景**不看这个字段**：群里只认 `group`。
    pub groups: Vec<String>,
}

impl Default for OwnerContext {
    fn default() -> Self {
        // 缺省按私聊处理：私聊的可见集合是群聊的**超集之外的保守选择** ——
        // 它能看到全局 + 自己的私聊，看不到任何群的记忆（`groups` 为空）。
        // 反过来缺省成 Group 会让「没填 group」直接退化成只有全局，
        // 那是一个更激进的降级，不该由 Default 替调用方决定。
        OwnerContext::Private
    }
}

impl OwnerFilter {
    /// 私聊过滤。
    pub fn private(user: impl Into<String>) -> Self {
        Self {
            user: Some(user.into()),
            group: None,
            context: OwnerContext::Private,
            groups: Vec::new(),
        }
    }

    /// 群聊过滤。
    pub fn in_group(group: impl Into<String>) -> Self {
        Self {
            user: None,
            group: Some(group.into()),
            context: OwnerContext::Group,
            groups: Vec::new(),
        }
    }

    /// 链式补上「该用户参与过的群」。
    pub fn with_groups<I, S>(mut self, groups: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        self.groups = groups
            .into_iter()
            .map(Into::into)
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect();
        self
    }

    /// 链式设当前用户（群聊场景可用来记录「谁在说话」）。
    pub fn with_user(mut self, user: impl Into<String>) -> Self {
        let u = user.into();
        let u = u.trim();
        self.user = if u.is_empty() {
            None
        } else {
            Some(u.to_string())
        };
        self
    }
}

/// 一条记忆在本次检索里命中的**档位**（tier）。档位同时决定可见性与排序优先级。
///
/// # 为什么是整数而不是浮点权重
///
/// 打分 `match_score` 是**整数**（命中词在正文 ×2 + 标题 ×1）。如果拿浮点
/// 系数去乘它，就会出「1 词命中的私聊记忆（2 × 1.2 = 2.4）压过 3 词命中的
/// 全局记忆（6 × 0.8 = 4.8）」这类结果 —— 不对，但更糟的是它**不可预测**：
/// 两个浮点的相对大小取决于具体得分，调参时你无法用一句话说清规则。
///
/// 整数档位是**独立的排序键**，排在得分之后（见 [`rank_memories`]）。
/// 相关性永远优先；只有在相关性打平时，才看「这条记忆离当前场景有多近」。
/// 整数没有比较边界问题，测试里也能直接断言 `tier == 3`。
///
/// # 档位表（混合维度：两维各算一档，取**较高**者）
///
/// | 场景 | 命中的维度 | 档位 |
/// |---|---|---|
/// | 私聊 | 个人维度（本人） | 3 |
/// | 群聊 | 群维度命中**当前群** | 3 |
/// | 群聊 | 个人维度（本人） | 2 |
/// | 私聊 | 群维度命中**参与过的群** | 2 |
/// | 任意 | 全局（两维都空） | 1 |
/// | 任意 | 两维都没命中 | 不可见 |
///
/// 一条记忆可以同时命中两维（「张三在 A 群说的事」在 A 群被召回：
/// 个人维度给 2、群维度给 3），此时取 3 —— 它确实就是当前这场的话。
///
/// 两条设计取舍：
///
/// 1. **「私聊的本人」与「群聊的本群」同档 3** —— 它们都是「当前这一场」的
///    直接相关记忆。不该让「我在别处说过」压过「当前这一场」。
/// 2. **全局给 1 而不是 0** —— 它是通用背景（人设、偏好），永远该在候选里，
///    只是排最后。给它 0 的话，同分时会被**更老的**记忆靠 `created_at`
///    挤掉（因为 0 档内部还要按时间比），而全局记忆恰恰是最不该被时间淘汰的。
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum OwnerTier {
    /// 全局：通用背景。档位 1。
    Global = 1,
    /// 次要相关：跨场景的个人记忆 / 非当前群的群记忆。档位 2。
    Secondary = 2,
    /// 当前场景的直接相关记忆。档位 3。
    Current = 3,
}

impl OwnerTier {
    /// 档位数值。排序直接用它，不做任何浮点换算。
    pub fn rank(self) -> u8 {
        match self {
            OwnerTier::Global => 1,
            OwnerTier::Secondary => 2,
            OwnerTier::Current => 3,
        }
    }

    /// 中文名，用于日志与诊断。
    pub fn label_zh(self) -> &'static str {
        match self {
            OwnerTier::Global => "全局",
            OwnerTier::Secondary => "跨场景",
            OwnerTier::Current => "当前场景",
        }
    }
}

impl OwnerFilter {
    /// 判定一条记忆在本次检索里的档位。`None` = **不可见**。
    ///
    /// 这是**唯一**的可见性判定入口：两个后端都走它，
    /// 「换个后端就能看到别人的私聊」这种事故在结构上不可能发生。
    ///
    /// # 混合维度的规则：任一维度命中即可见，两维取**较高**档位
    ///
    /// 一条记忆可以同时有个人维度（`user`）和群维度（`groups`）。
    /// 两维各自算一个「候选档位」，取最大值：
    ///
    /// ```text
    /// 个人维度命中（owner.user == filter.user）
    ///   私聊上下文 → 3（Current：这是本人的事，就在这场对话里）
    ///   群聊上下文 → 2（Secondary：可参考，但不该抢当前这场的话头）
    /// 群维度命中（owner.groups 与当前场景有交集）
    ///   群聊上下文且命中当前群 → 3（Current）
    ///   私聊上下文且命中参与过的群 → 2（Secondary）
    ///   其他 → 不贡献
    /// 两维都没命中 → 不可见
    /// ```
    ///
    /// **取 max 而不是 min**：一条「张三在 A 群里说的事」在 A 群被召回时，
    /// 群维度给 3、个人维度给 2 —— 若取 min，它会被降到「跨场景」，
    /// 而它明明就是**当前这个群刚刚说过的话**。
    ///
    /// 反过来，「取 max 会不会让本该低的东西变高」？不会：
    /// max 只在**两个维度各自都命中**时起作用，而「都命中」本身就说明
    /// 这条记忆与当前场景有两条独立的相关性证据。
    ///
    /// # 顺序上先判可见性再定档位
    ///
    /// 可见性只有「是/否」，档位只影响**排序**。把两者混在一个返回值里，
    /// 一个 `Some(最低档)` 的手滑就会把不可见的记忆放进结果集。
    ///
    /// # 「不知道谁在说话」时的行为
    ///
    /// `filter.user == None` 时个人维度**一处都不放行**（`matches!` 里
    /// 两个 `Some` 都要有）。这是纯粹的降低风险：群聊丢掉了 `sender_id`
    /// 时，一条私聊记忆都不会被放出来。
    pub fn tier_of(&self, memory: &Memory) -> Option<OwnerTier> {
        let Some(owner) = &memory.owner else {
            // 没有归属 = 全局。改造前写入的每一条记忆都走这里。
            return Some(OwnerTier::Global);
        };
        // 两维都空的手工构造（绕过 `normalize_owner`）也按全局处理。
        if owner.is_global() {
            return Some(OwnerTier::Global);
        }

        let mut best: Option<OwnerTier> = None;
        let mut bump = |t: OwnerTier| {
            best = Some(match best {
                Some(cur) if cur.rank() >= t.rank() => cur,
                _ => t,
            });
        };

        // ---- 个人维度：只有本人看得见 ----
        //
        // 这条 `matches!` 就是整份隐私保证的落点 —— 没有「否则当作可见」
        // 的分支。`filter.user == None` 或与记忆的 user 不等，一律不贡献。
        let personal = matches!(
            (self.user.as_deref(), owner.user.as_deref()),
            (Some(me), Some(theirs)) if me == theirs
        );
        if personal {
            bump(match self.context {
                // 私聊里，自己的私聊记忆是当前场景的直接相关记忆。
                OwnerContext::Private => OwnerTier::Current,
                // 群聊里，自己的私聊记忆降一档：可参考，但不该抢话头。
                OwnerContext::Group => OwnerTier::Secondary,
            });
        }

        // ---- 群维度：本群成员可见 ----
        match self.context {
            OwnerContext::Group => {
                if let Some(cur) = self.group.as_deref() {
                    if owner.visible_in_group(cur) {
                        bump(OwnerTier::Current);
                    }
                }
                // 群聊场景**不看** `filter.groups`：群里只认当前群。
                // 把「我参与过的别的群」放进群聊可见集合，等于让 A 群的
                // 事在 B 群里被念出来。
            }
            OwnerContext::Private => {
                // 私聊里能看到「自己参与过的群」的记忆 —— 这就是
                // 分层累加的那一层。`groups` 为空时什么都不贡献，
                // 代价是「少看见」，不是「看见不该看的」。
                if owner
                    .groups
                    .iter()
                    .any(|g| self.groups.iter().any(|mine| mine == g))
                {
                    bump(OwnerTier::Secondary);
                }
            }
        }

        best
    }
}

// ---------------------------------------------------------------------------
// 检索请求
// ---------------------------------------------------------------------------

/// 一次检索请求。
///
/// 为什么不是一个 `query: &str`：检索的边界条件（类型过滤、翻页、
/// 要不要看被取代的条目）会随调用场景变化，塞进参数列表就是四五个
/// 布尔与数字，调用点读起来全是 `true, false, 20, 0`。
#[derive(Debug, Clone, PartialEq)]
pub struct SearchQuery {
    /// 关键词。按空白分词，**所有**词都必须命中正文或标题（AND 语义）。
    ///
    /// 空串（或全空白）表示「不过滤关键词」，等价于带类型过滤的全量列举 ——
    /// 面板与分页列表复用同一个入口，不必为它另开一条路径。
    pub text: String,
    /// 只取某一类记忆。`None` 表示不限。
    pub kind: Option<MemoryKind>,
    /// 最多返回多少条。`0` 返回空表（与 `list` 的 `limit == 0` 语义一致：
    /// 用 0 表达「全部」是常见的语义陷阱）。
    pub limit: usize,
    /// 跳过前多少条（排序之后计算）。
    pub offset: usize,
    /// 是否包含已被取代（软删除）的记忆。
    ///
    /// 默认 `false`：被取代的旧结论不该再被当成依据召回。
    pub include_superseded: bool,
    /// 是否包含**静默 / 禁用**状态的记忆。
    ///
    /// 默认 `false`：生命周期把一条记忆压到 `Silent` 就是为了让检索
    /// 别再提起它。`Disabled` 更彻底。运维面板要「看见全部」时显式置
    /// `true` —— 那是运维路径，不是对话路径。
    ///
    /// # 为什么不是「只要 Active」的硬编码
    ///
    /// 因为它必须能被关掉。一个连运维都看不见的条目等于已经删了，
    /// 而 `Silent` 的全部意义是「还在库里，只是别在对话里提」。
    pub include_inactive: bool,
    /// 归属过滤。`None` = 不过滤（当前行为，向后兼容）。
    ///
    /// 这是**唯一**能改变「谁能看到哪些记忆」的字段。`None` 时
    /// `rank_memories` 走与改造前逐字相同的路径（连排序键都不变）。
    pub owner: Option<OwnerFilter>,
}

impl SearchQuery {
    /// 新建一次检索。默认 20 条、不含被取代条目、**不包括非活跃记忆**、
    /// **不过滤归属**。
    pub fn new(text: impl Into<String>) -> Self {
        Self {
            text: text.into(),
            kind: None,
            limit: 20,
            offset: 0,
            include_superseded: false,
            include_inactive: false,
            owner: None,
        }
    }

    /// 限定类型。
    pub fn with_kind(mut self, kind: MemoryKind) -> Self {
        self.kind = Some(kind);
        self
    }

    /// 限定条数。
    pub fn with_limit(mut self, limit: usize) -> Self {
        self.limit = limit;
        self
    }

    /// 翻页偏移。
    pub fn with_offset(mut self, offset: usize) -> Self {
        self.offset = offset;
        self
    }

    /// 是否把被取代的条目也纳入结果。
    pub fn with_superseded(mut self, include: bool) -> Self {
        self.include_superseded = include;
        self
    }

    /// 是否把静默 / 禁用的条目也纳入结果。
    ///
    /// 只在运维路径上打开。对话路径打开它等于让生命周期白做。
    pub fn with_inactive(mut self, include: bool) -> Self {
        self.include_inactive = include;
        self
    }

    /// 按归属过滤。
    pub fn with_owner(mut self, owner: Option<OwnerFilter>) -> Self {
        self.owner = owner;
        self
    }

    /// 归一化后的关键词表：小写、去重、保序。
    ///
    /// 为什么在 Rust 侧做而不是交给 SQL：SQLite 的 `lower()` 只处理 ASCII，
    /// 中文/带音标的文本两边结果会分叉。统一在这里做，两个后端逐字一致。
    pub(crate) fn normalized_terms(&self) -> Vec<String> {
        if self.text.trim().is_empty() {
            return Vec::new();
        }
        let mut out: Vec<String> = Vec::new();
        for t in self.text.to_lowercase().split_whitespace() {
            if !out.iter().any(|x| x == t) {
                out.push(t.to_string());
            }
        }
        out
    }
}

// ---------------------------------------------------------------------------
// 衰减策略（共享实现，两个后端必须给出同一答案）
// ---------------------------------------------------------------------------

/// 时效衰减参数。
///
/// 为什么把公式放在这一层而不是各自的实现里：衰减结果会直接进召回打分，
/// 两个后端算出不同的置信度，就等于「换个后端记忆的轻重变了」——
/// 那是迁移事故的典型形态。
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct DecayPolicy {
    /// 半衰期（毫秒）。默认 30 天。
    ///
    /// 30 天的取舍：短于此，上周的偏好就忘了；长于此，
    /// 两年前的临时结论还在干扰判断。
    pub half_life_ms: i64,
    /// 每次命中额外抵消多少衰减。默认 0.05。
    pub hit_boost: f32,
    /// 命中加成的上限。默认 0.5（最多把衰减速度拖慢一半）。
    pub max_boost: f32,
}

impl Default for DecayPolicy {
    fn default() -> Self {
        Self {
            // 30 天。写成乘法而不是硬编码 2592000000，
            // 让「这是多少天」在代码里一眼可见。
            half_life_ms: 30 * 24 * 60 * 60 * 1000,
            hit_boost: 0.05,
            max_boost: 0.5,
        }
    }
}

/// 算一条记忆衰减后的置信度。
///
/// 公式：`importance × min(1, 0.5^(age/半衰期) × (1 + min(hits×加成, 加成上限)))`。
///
/// 三个细节：
/// - `age` 用 `max(0)` 夹住：时钟回拨时不能算出「越活越新」；
/// - 乘子整体 `min(1.0)`：命中只会**抵消**衰减，不会把重要度抬高 ——
///   否则一条被频繁召回的低价值记忆会自己涨到 1.0；
/// - 结果过一遍 [`clamp_importance`]：脏数据（NaN、越界）在这里归一，
///   不会有 `importance = 1.7` 流回库里。
pub fn decayed_importance(memory: &Memory, now_ms: i64, policy: &DecayPolicy) -> f32 {
    let age = (now_ms - memory.created_at).max(0) as f64;
    let half_life = policy.half_life_ms.max(1) as f64;
    let factor = 0.5f64.powf(age / half_life) as f32;
    let boost = 1.0 + (memory.hit_count as f32 * policy.hit_boost).min(policy.max_boost);
    clamp_importance(memory.importance * (factor * boost).min(1.0))
}

/// 就地衰减一条记忆。返回「是否真的改了」。
///
/// # 语义：单调不增，但**不是幂等**
///
/// 公式是 `importance × 0.5^(age/半衰期) × 命中加成`，`age` 由 `created_at`
/// 算起，结果写回 `importance`。所以同一时刻调两次会连乘两次因子。
///
/// 为什么不做成幂等：状态里只有 `importance` 一个字段，没有「上次衰减到哪」
/// 的基准锚点。要真幂等就得加一列（`baseline_importance`），那会改动现有
/// schema 与 upsert 的 SQL —— 与「逐字搬运现有逻辑」这条约束直接冲突。
/// 两相权衡，保留单字段，并把使用契约写死在这里：
///
/// - 调用方按周期调用一次（如每天一次），`now` 单调递增；
///   此时连乘正好等于连续衰减，结果是正确的；
/// - 同一时刻重复调用会让记忆多衰减一轮。这是**已知限制**，
///   已在 `store/mod.rs` 的模块文档里列出。
///
/// 能做到、也被契约测试钉住的保证：
/// 1. 只会降低，绝不抬升（`target >= 当前值` 时直接返回 `false`）；
/// 2. 不碰 `created_at` / `updated_at`（衰减不是内容修改）；
/// 3. 返回值是**真正被改动的条数**，不是遍历条数；
/// 4. 变更小于 `1e-4` 视为没变 —— 避免无意义的写放大。
pub(crate) fn apply_decay(memory: &mut Memory, now_ms: i64, policy: &DecayPolicy) -> bool {
    let target = decayed_importance(memory, now_ms, policy);
    if target >= memory.importance - 1e-4 {
        return false;
    }
    memory.importance = clamp_importance(target);
    true
}
// ---------------------------------------------------------------------------
// 排序（共享实现）
// ---------------------------------------------------------------------------

/// 对候选集做「过滤 + 打分 + 排序 + 翻页」。两个后端共用这一份。
///
/// 规则（顺序固定，任何改动都会让两个后端的结果分叉，务必同步改测试）：
/// 1. 过滤：`include_superseded` 为假时丢掉被取代的条目；`kind` 不等则丢掉；
///    `owner` 有值时丢掉**该过滤条件看不见**的条目（[`OwnerFilter::tier_of`]
///    返回 `None`）；
/// 2. 打分：命中的词每个在正文计 2 分、在标题计 1 分；
///    **所有**词都必须至少命中一处，否则整条丢弃；
/// 3. 排序：**四级**，见下；
/// 4. 翻页：先 `skip(offset)` 再 `take(limit)`。
///
/// # 四级排序键
///
/// ```text
/// ① match_score 降序   ← 相关性优先（原有逻辑，一字未改）
/// ② tier 降序          ← 新增：归属档位（仅 query.owner 有值时生效）
/// ③ created_at 降序    ← 原有
/// ④ id 升序            ← 原有（稳定 tiebreak）
/// ```
///
/// # 为什么 tier 排在得分之后
///
/// 反过来的话，一条「1 个词命中」的私聊记忆会压过「3 个词命中」的全局记忆 ——
/// 用户问 A，系统拿一条只是碰巧含 A 的私房话去回答，而真正讲 A 的人设记忆
/// 被挤到后面。**相关性是「这条说的是不是这件事」，身份是「这是谁说的」**，
/// 前者错了整段回答就跑偏，后者错了只是排序不够贴心。
///
/// # 为什么 tier 不做 0
///
/// 全局记忆给 1。给 0 的话，同分同档时它会被**更老的**记忆靠 `created_at`
/// 挤掉 —— 而全局记忆（人设、偏好）恰恰是最不该被时间淘汰的。
///
/// 空关键词表 ⇒ 全部分数为 0，于是退化成「按时间倒序的列举」；
/// 带 `owner` 时则退化成「按档位 → 时间倒序的列举」，仍然稳定。
pub(crate) fn rank_memories(items: Vec<Memory>, query: &SearchQuery) -> Vec<Memory> {
    let terms = query.normalized_terms();

    let mut scored: Vec<(usize, u8, Memory)> = Vec::with_capacity(items.len());
    for m in items {
        if !query.include_superseded && m.is_superseded() {
            continue;
        }
        // 生命周期：非活跃（Silent / Disabled）默认不进结果。
        // 老数据 `state == Active`，所以这一条在当前库里**恒不触发** ——
        // 加了它，改造前后的检索结果逐条相同。
        if !query.include_inactive && !m.participates_in_recall() {
            continue;
        }
        if let Some(k) = query.kind {
            if m.kind != k {
                continue;
            }
        }
        // 归属过滤：`None` 时不碰这条，行为与改造前逐字一致。
        // 有过滤条件时，`tier_of` 返回 `None` 就是「看不见」，直接丢。
        let tier = match &query.owner {
            None => 0,
            Some(f) => match f.tier_of(&m) {
                Some(t) => t.rank(),
                None => continue,
            },
        };
        match match_score(&m, &terms) {
            Some(score) => scored.push((score, tier, m)),
            None => continue,
        }
    }

    scored.sort_by(|a, b| {
        // ① 相关性降序
        b.0.cmp(&a.0)
            // ② 归属档位降序（`owner: None` 时两边都是 0，这一级恒等 —— 不改变原行为）
            .then_with(|| b.1.cmp(&a.1))
            // ③ 时间降序
            .then_with(|| b.2.created_at.cmp(&a.2.created_at))
            // ④ id 升序（稳定 tiebreak）
            .then_with(|| a.2.id.cmp(&b.2.id))
    });

    scored
        .into_iter()
        .skip(query.offset)
        .take(query.limit)
        .map(|(_, _, m)| m)
        .collect()
}

/// 单条打分。`None` 表示不合格（有词没命中）。
fn match_score(memory: &Memory, terms: &[String]) -> Option<usize> {
    if terms.is_empty() {
        return Some(0);
    }
    let content = memory.content.to_lowercase();
    let title = memory.title.to_lowercase();
    let mut score = 0usize;
    for t in terms {
        let mut hit = false;
        if content.contains(t.as_str()) {
            score += 2;
            hit = true;
        }
        if title.contains(t.as_str()) {
            score += 1;
            hit = true;
        }
        if !hit {
            return None;
        }
    }
    Some(score)
}

// ---------------------------------------------------------------------------
// 记忆后端 trait
// ---------------------------------------------------------------------------

/// 记忆存储后端。
///
/// 为什么抽这一层：`MemoryStore` 现在直接写 `rusqlite::Connection`，
/// 想换 Postgres 得改内核。而记忆库是最可能被换的一层 ——
/// 单机用 SQLite，多副本部署要共享存储。
///
/// 注意 `&self` 而不是 `&mut self`：实现内部自己加锁。
/// 用 `&mut` 会逼调用方把 store 包进 `Arc<Mutex<>>`，
/// 那等于把并发策略从实现里挪到调用方，换后端时调用方也要改。
///
/// 实现方必须保证：**同一组操作在所有实现上给出相同结果**
/// （顺序、`created_at` 只读、衰减公式、关键词打分都要一致）。
/// 这条由 `store::contract` 里的契约测试守着。
pub trait MemoryBackend: Send + Sync {
    /// 写入或更新一条记忆（同 id 覆盖）。
    ///
    /// 不更新 `created_at`：它是时效衰减的锚点，可写就等于「改几个字返老还童」。
    fn add(&self, memory: &Memory) -> Result<()>;

    /// 按 id 取一条。不存在返回 `Ok(None)`，不是错误。
    fn get(&self, id: &str) -> Result<Option<Memory>>;

    /// 检索。语义见 [`SearchQuery`] 与 [`rank_memories`]。
    fn search(&self, query: &SearchQuery) -> Result<Vec<Memory>>;

    /// 全量列举，按 `created_at` 降序、`id` 升序。
    ///
    /// 与 `search` 分开命名，是为了让「全量加载」在代码里显眼 ——
    /// 它不该出现在请求热路径上。
    fn list_all(&self) -> Result<Vec<Memory>>;

    /// 总条数。
    fn count(&self) -> Result<usize>;

    /// 删除一条。返回是否真的删掉了（`false` = 本来就没有）。
    fn delete(&self, id: &str) -> Result<bool>;

    /// 衰减：按时间与访问次数调整置信度。
    ///
    /// 返回被改动的条数。`now_ms` 由调用方传入而不是内部取时钟 ——
    /// 让测试可以钉住时间，也让两个后端在同一个时间点上算。
    fn decay(&self, now_ms: i64) -> Result<usize>;

    /// 自报能力，供上层决定能不能用某个优化。
    fn capabilities(&self) -> BackendCapabilities;
}

// ---------------------------------------------------------------------------
// 人格后端 trait
// ---------------------------------------------------------------------------

/// 人格存储后端：核心（只读锚点）+ 演化层。
///
/// 与 [`MemoryBackend`] 分开的理由：人格的约束是语义的而不是存储的 ——
/// 「核心不可覆盖」「演化层总量受限」「compose 必须以核心原文开头」
/// 这些规则由 trait 的契约承担，任何实现都必须复刻。
///
/// `import_core` 是 write-once：已存在即 [`CoreError::PersonaExists`]，
/// 没有「覆盖核心」的路径。要换人格请用新的 persona id。
pub trait PersonaBackend: Send + Sync {
    /// 导入核心人格，来源标记固定为 `user:explicit`。
    ///
    /// 已存在则报错，绝不覆盖 —— 这是刻意的不可逆，不是疏漏。
    fn import_core(&self, id: &str, content: &str) -> Result<CorePersona> {
        self.import_core_with_source(id, content, "user:explicit")
    }

    /// 同 [`PersonaBackend::import_core`]，可指定来源标记。
    fn import_core_with_source(
        &self,
        id: &str,
        content: &str,
        source: &str,
    ) -> Result<CorePersona>;

    /// 读取核心人格。
    ///
    /// 返回的对象**可能**已被篡改（`verify()` 为 false）：这里刻意不把它
    /// 变成 `Err`，因为取证/展示路径需要拿到脏数据。要硬保证请用
    /// [`PersonaBackend::load_verified_core`]。
    fn get_core(&self, id: &str) -> Result<Option<CorePersona>>;

    /// 读取并强制校验。篡改即 [`CoreError::PersonaTampered`]。
    ///
    /// 默认实现基于 [`PersonaBackend::get_core`]：所有实现都该走同一条
    /// 判断链，避免某份实现忘了 `verify()` 就返回。
    fn load_verified_core(&self, id: &str) -> Result<CorePersona> {
        let p = self
            .get_core(id)?
            .ok_or_else(|| CoreError::PersonaNotFound(id.to_string()))?;
        if !p.verify() {
            tracing::error!(persona = %id, "核心人格哈希校验失败，拒绝使用");
            return Err(CoreError::PersonaTampered);
        }
        Ok(p)
    }

    /// 校验完整性。`false` 的三种来源：不存在、哈希不符、哈希列损坏。
    fn verify_integrity(&self, id: &str) -> Result<bool> {
        match self.get_core(id)? {
            Some(p) => Ok(p.verify()),
            None => Ok(false),
        }
    }

    /// 是否已导入。
    fn has_core(&self, id: &str) -> Result<bool> {
        Ok(self.get_core(id)?.is_some())
    }

    /// 列出全部核心人格 id。
    fn list_core_ids(&self) -> Result<Vec<String>>;

    /// 新增或更新一条演化特质，并重分配全层置信度。
    fn add_trait(
        &self,
        persona_id: &str,
        key: &str,
        value: &str,
        evidence: Vec<String>,
        confidence: f32,
    ) -> Result<EvolvedTrait>;

    /// 取单条特质。
    fn get_trait(&self, persona_id: &str, key: &str) -> Result<Option<EvolvedTrait>>;

    /// 取全部特质，按置信度降序（影响大的在前）。
    fn get_traits(&self, persona_id: &str) -> Result<Vec<EvolvedTrait>>;

    /// 演化层条数。
    fn trait_count(&self, persona_id: &str) -> Result<usize>;

    /// 删除一条特质，并把腾出来的预算重新分配给其余条目。
    fn remove_trait(&self, persona_id: &str, key: &str) -> Result<bool>;

    /// 清空某人格的演化层。核心不受影响。
    fn clear_traits(&self, persona_id: &str) -> Result<usize>;

    /// 组装最终人格文本：核心原文 + 演化层。
    fn compose(&self, persona_id: &str) -> Result<String>;

    /// 自报能力。
    fn capabilities(&self) -> BackendCapabilities;
}

// ---------------------------------------------------------------------------
// 配置与注册表
// ---------------------------------------------------------------------------

/// 构造一个后端所需要的最小配置。
///
/// 为什么不用 `jarvis-core::config::MemoryConfig` 直接当参数：
/// 那是**行为**配置（条数、半衰期、淘汰天数），这里要的是**构造**配置
/// （用哪个实现、库放哪儿）。混在一起会让每个后端都依赖一堆与它无关的字段。
#[derive(Debug, Clone, PartialEq)]
pub struct StoreConfig {
    /// 后端名（`sqlite` / `memory` / 将来注册的名字）。
    pub backend: String,
    /// 落盘路径。内存后端忽略它。
    pub db_path: PathBuf,
}

impl Default for StoreConfig {
    /// 缺省 `sqlite` + `jarvis-data/memory.db` ——
    /// 与抽取 trait 之前的默认行为逐字一致（向后兼容的基石）。
    fn default() -> Self {
        Self {
            backend: DEFAULT_BACKEND.to_string(),
            db_path: PathBuf::from("jarvis-data/memory.db"),
        }
    }
}

/// 缺省后端名。不写 `backend` 时用它，行为与改造前一致。
pub const DEFAULT_BACKEND: &str = "sqlite";

impl StoreConfig {
    /// 指定后端与路径。
    pub fn new(backend: impl Into<String>, db_path: impl Into<PathBuf>) -> Self {
        Self {
            backend: backend.into(),
            db_path: db_path.into(),
        }
    }

    /// SQLite 后端配置。
    pub fn sqlite(db_path: impl Into<PathBuf>) -> Self {
        Self::new("sqlite", db_path)
    }

    /// 内存后端配置。`db_path` 留空（用不到）。
    pub fn in_memory() -> Self {
        Self::new("memory", PathBuf::new())
    }

    /// 换后端名，保留路径。
    pub fn with_backend(mut self, backend: impl Into<String>) -> Self {
        self.backend = backend.into();
        self
    }
}

/// 记忆后端工厂（对外注册用的形状）。
pub type MemoryFactory = Box<dyn Fn(&StoreConfig) -> Result<Arc<dyn MemoryBackend>> + Send + Sync>;

/// 注册表内部持有的工厂形式：`Arc` 而不是 `Box`，理由见 [`StoreRegistry`]。
type SharedMemoryFactory =
    Arc<dyn Fn(&StoreConfig) -> Result<Arc<dyn MemoryBackend>> + Send + Sync>;

/// 人格工厂的内部持有形式。
type SharedPersonaFactory =
    Arc<dyn Fn(&StoreConfig) -> Result<Arc<dyn PersonaBackend>> + Send + Sync>;

/// 人格后端工厂。
pub type PersonaFactory =
    Box<dyn Fn(&StoreConfig) -> Result<Arc<dyn PersonaBackend>> + Send + Sync>;

/// 后端注册表：名字 → 工厂。
///
/// 为什么是注册表而不是 `match cfg.backend.as_str()`：
/// 后者每加一个后端就要改内核里那个 `match`，而且第三方实现无处落脚。
/// 注册表让「加后端」变成一次 `register_*` 调用，内核不认识具体类型。
///
/// 内部存 `Arc` 而不是 `Box`：构造时要先取锁拿到工厂、**放锁**再调用它
/// （工厂会开数据库，是慢操作，不该占着锁）。`Box` 没法在放锁后继续持有，
/// 只能拷出一个裸指针 —— 那是不必要的 unsafe。用 `Arc` 克隆一次即可。
pub struct StoreRegistry {
    /// 记忆后端工厂。名字不区分大小写（注册时统一小写）。
    factories: RwLock<HashMap<String, SharedMemoryFactory>>,
    /// 人格后端工厂。与记忆分开两张表：同名后端（如 `sqlite`）
    /// 在两边的构造函数并不相同，共用一张表迟早会串。
    persona_factories: RwLock<HashMap<String, SharedPersonaFactory>>,
}

impl Default for StoreRegistry {
    fn default() -> Self {
        Self::new()
    }
}

impl StoreRegistry {
    /// 空注册表。
    pub fn new() -> Self {
        Self {
            factories: RwLock::new(HashMap::new()),
            persona_factories: RwLock::new(HashMap::new()),
        }
    }

    /// 注册（或替换）一个记忆后端工厂。名字去空白后统一小写。
    pub fn register_memory(&self, name: &str, factory: MemoryFactory) {
        let key = name.trim().to_lowercase();
        let mut map = self
            .factories
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        map.insert(key, Arc::from(factory));
    }

    /// 注册（或替换）一个人格后端工厂。
    pub fn register_persona(&self, name: &str, factory: PersonaFactory) {
        let key = name.trim().to_lowercase();
        let mut map = self
            .persona_factories
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        map.insert(key, Arc::from(factory));
    }

    /// 已注册的记忆后端名（升序，供报错与帮助文本使用）。
    pub fn memory_names(&self) -> Vec<String> {
        let map = self
            .factories
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        sorted_names(map.keys())
    }

    /// 已注册的人格后端名（升序）。
    pub fn persona_names(&self) -> Vec<String> {
        let map = self
            .persona_factories
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        sorted_names(map.keys())
    }

    /// 按名字构造记忆后端。
    ///
    /// 未知名字报 [`CoreError::Invalid`]，消息里**列出可选项** ——
    /// 「backend 拼错」是高发故障，报错只说「未知」等于让人去翻文档。
    pub fn build_memory(&self, name: &str, cfg: &StoreConfig) -> Result<Arc<dyn MemoryBackend>> {
        let key = name.trim().to_lowercase();
        let factory = {
            let map = self
                .factories
                .read()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            map.get(&key)
                .cloned()
                .ok_or_else(|| unknown_backend("memory", name, sorted_names(map.keys())))?
        };
        // 锁已释放，再调用工厂（它可能开库、建表，是慢操作）。
        factory(cfg)
    }

    /// 按名字构造人格后端。语义同 [`StoreRegistry::build_memory`]。
    pub fn build_persona(&self, name: &str, cfg: &StoreConfig) -> Result<Arc<dyn PersonaBackend>> {
        let key = name.trim().to_lowercase();
        let factory = {
            let map = self
                .persona_factories
                .read()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            map.get(&key)
                .cloned()
                .ok_or_else(|| unknown_backend("persona", name, sorted_names(map.keys())))?
        };
        factory(cfg)
    }

    /// 内置后端：`sqlite` + `memory`（记忆与人格各一对）。
    ///
    /// `memory` 不需要任何外部资源，测试与「临时会话」直接用它 ——
    /// 测试不该依赖 SQLite 文件，否则并行跑测试时会互相踩库。
    pub fn with_builtins() -> Self {
        let r = Self::new();

        r.register_memory(
            "sqlite",
            Box::new(|cfg: &StoreConfig| {
                let b = crate::store::SqliteMemoryBackend::open(&cfg.db_path)?;
                Ok(Arc::new(b) as Arc<dyn MemoryBackend>)
            }),
        );
        r.register_memory(
            "memory",
            Box::new(|_cfg: &StoreConfig| {
                Ok(Arc::new(crate::store::InMemoryBackend::new()) as Arc<dyn MemoryBackend>)
            }),
        );
        r.register_persona(
            "sqlite",
            Box::new(|cfg: &StoreConfig| {
                let b = crate::store::SqlitePersonaBackend::open(&cfg.db_path)?;
                Ok(Arc::new(b) as Arc<dyn PersonaBackend>)
            }),
        );
        r.register_persona(
            "memory",
            Box::new(|_cfg: &StoreConfig| {
                Ok(Arc::new(crate::store::InMemoryPersonaBackend::new()) as Arc<dyn PersonaBackend>)
            }),
        );
        r
    }
}

/// 名字排序：报错文本要稳定，不能随 HashMap 迭代顺序抖动。
fn sorted_names<'a>(keys: impl Iterator<Item = &'a String>) -> Vec<String> {
    let mut v: Vec<String> = keys.cloned().collect();
    v.sort();
    v
}

/// 拼「未知后端」错误，附带可选项。
fn unknown_backend(kind: &str, name: &str, available: Vec<String>) -> CoreError {
    let list = if available.is_empty() {
        "（没有任何已注册的后端）".to_string()
    } else {
        available.join(", ")
    };
    CoreError::Invalid(format!("未知的 {kind} backend `{name}`，可用: {list}"))
}
#[cfg(test)]
mod tests {
    use super::*;

    fn mem(content: &str, created_at: i64) -> Memory {
        let mut m = Memory::new(content, MemoryKind::Fact);
        m.created_at = created_at;
        m.updated_at = created_at;
        m
    }

    #[test]
    fn decay_halves_at_half_life() {
        let p = DecayPolicy::default();
        let m = Memory::new("x", MemoryKind::Fact).with_importance(0.8);
        let at = m.created_at;
        assert!((decayed_importance(&m, at, &p) - 0.8).abs() < 1e-6, "零点不该衰减");

        let half = decayed_importance(&m, at + p.half_life_ms, &p);
        assert!((half - 0.4).abs() < 1e-5, "半衰期后应减半，实际 {half}");

        let quarter = decayed_importance(&m, at + p.half_life_ms * 2, &p);
        assert!((quarter - 0.2).abs() < 1e-5, "两个半衰期后应剩四分之一");
    }

    #[test]
    fn hits_offset_decay_but_never_inflate() {
        let p = DecayPolicy::default();
        let mut hit = Memory::new("x", MemoryKind::Fact).with_importance(0.8);
        hit.hit_count = 4;
        let at = hit.created_at;
        // 零点时命中不该把重要度抬到 0.8 以上
        assert!((decayed_importance(&hit, at, &p) - 0.8).abs() < 1e-6);
        // 半衰期后：0.8 × 0.5 × (1 + 4×0.05) = 0.48，比未命中的 0.4 高
        let v = decayed_importance(&hit, at + p.half_life_ms, &p);
        assert!((v - 0.48).abs() < 1e-4, "命中应抵消部分衰减，实际 {v}");
    }

    #[test]
    fn rank_is_stable_and_orders_by_score_then_time() {
        let mut a = mem("主板 X570", 1_000);
        // 标题也要含关键词：正文 2 分 + 标题 1 分 = 3，才能压过只有正文命中的 b。
        a.title = "主板笔记".into();
        let b = mem("主板", 5_000);
        let c = mem("无关内容", 9_000);

        let q = SearchQuery::new("主板");
        let out = rank_memories(vec![c.clone(), b.clone(), a.clone()], &q);
        // 两条命中：a 正文+标题 3 分，b 正文 2 分；c 不命中。
        // 注意 b 更「新」（created_at 更大），如果打分不起作用它就该排前 ——
        // 这个用例因此能区分「按分数排」和「只按时间排」。
        assert_eq!(out.len(), 2);
        assert_eq!(out[0].id, a.id, "正文+标题双命中应压过单命中");
        assert_eq!(out[1].id, b.id);
    }

    #[test]
    fn rank_requires_every_term_and_honours_paging() {
        let mut a = mem("rust 内核", 1_000);
        a.title = "笔记".into();
        let b = mem("rust 内核 存储", 2_000);

        // AND 语义：两个词都得命中
        let q = SearchQuery::new("rust 存储");
        let out = rank_memories(vec![a, b.clone()], &q);
        assert_eq!(out.len(), 1);
        assert_eq!(out[0].id, b.id);

        // 空查询退化成全量列举（时间倒序），limit=0 返回空
        let all = rank_memories(
            vec![mem("甲", 10), mem("乙", 20)],
            &SearchQuery::new("  ").with_limit(10),
        );
        assert_eq!(all.len(), 2);
        assert_eq!(all[0].content, "乙");
        assert!(rank_memories(vec![mem("甲", 10)], &SearchQuery::new("").with_limit(0)).is_empty());
    }

    #[test]
    fn unknown_backend_error_lists_options() {
        let r = StoreRegistry::with_builtins();
        // `Arc<dyn MemoryBackend>` 没有 Debug，不能用 expect_err。
        let err = match r.build_memory("postgres", &StoreConfig::default()) {
            Ok(_) => panic!("未注册的后端必须报错"),
            Err(e) => e,
        };
        let msg = err.to_string();
        assert!(msg.contains("postgres"), "报错要点名: {msg}");
        assert!(msg.contains("sqlite") && msg.contains("memory"), "要列出可选项: {msg}");
    }
}

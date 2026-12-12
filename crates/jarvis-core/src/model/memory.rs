//! 记忆数据模型。
//!
//! 从 Python 版移植，但在三处用类型系统把「口头约定」升级成「编译期/运行期约束」：
//!
//! 1. `importance` 只能在 `[0,1]` —— 构造与赋值都夹紧。
//!    否则一个 3.7 的权重会把召回打分彻底压死其它条目，而这种脏数据
//!    一旦入库就很难靠肉眼发现。
//! 2. `MemoryKind` 是枚举而不是字符串 —— 拼错 kind 在 Rust 里是编译错误。
//! 3. `created_at` 的只读语义由**存储层**保证（见 `store/memory.rs`），
//!    模型这里只负责在工厂方法里打上时间戳。

use serde::{Deserialize, Serialize};
use std::fmt;
use std::str::FromStr;

use crate::error::{CoreError, Result};
use crate::model::now_ms;

/// 记忆类型。
///
/// 四类不是随手分的，它们对应**不同的时效策略**：
/// - `Fact`    客观事实，衰减最慢（几乎不衰减）
/// - `Pref`    用户偏好，会随口味变化而漂移
/// - `Event`   一次具体经历，衰减最快
/// - `Task`    待办/在办，完成后即可失效
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MemoryKind {
    /// 客观事实：技术栈、环境路径、项目结构等。
    Fact,
    /// 用户偏好：口味、习惯、称呼方式等。
    Pref,
    /// 事件记录：某次做过什么、结果如何。
    Event,
    /// 任务：待办、在办、已完成的工作项。
    Task,
}

impl MemoryKind {
    /// 全部变体，供遍历/校验用。顺序即 UI 展示顺序。
    pub const ALL: [MemoryKind; 4] = [
        MemoryKind::Fact,
        MemoryKind::Pref,
        MemoryKind::Event,
        MemoryKind::Task,
    ];

    /// 入库用的稳定字符串。**不要**改成随 serde 配置变化的形式，
    /// 否则老库里的 kind 会读不出来。
    pub fn as_str(self) -> &'static str {
        match self {
            MemoryKind::Fact => "fact",
            MemoryKind::Pref => "pref",
            MemoryKind::Event => "event",
            MemoryKind::Task => "task",
        }
    }

    /// 中文展示名。给人看的，不进数据库。
    pub fn label_zh(self) -> &'static str {
        match self {
            MemoryKind::Fact => "事实",
            MemoryKind::Pref => "偏好",
            MemoryKind::Event => "事件",
            MemoryKind::Task => "任务",
        }
    }
}

impl fmt::Display for MemoryKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for MemoryKind {
    type Err = CoreError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            "fact" => Ok(MemoryKind::Fact),
            "pref" => Ok(MemoryKind::Pref),
            "event" => Ok(MemoryKind::Event),
            "task" => Ok(MemoryKind::Task),
            other => Err(CoreError::Invalid(format!("未知的 memory kind: {other}"))),
        }
    }
}

// ---------------------------------------------------------------------------
// 归属
// ---------------------------------------------------------------------------

/// **仅用于迁移读取**：v1 时代的作用域列（`memories.owner_scope`）。
///
/// # 这个类型已经不再是模型的一部分
///
/// 归属改成了**混合维度**（[`MemoryOwner`] 里 `user` 与 `groups` 并存），
/// 可见性由「有哪个维度」推导，不再由一个枚举决定。这个枚举留在库里
/// 只有一个用途：**把 v1 的 `owner_scope` 列翻译成 v2 的维度字段**。
///
/// 生产代码不该再出现 `match scope`。唯一的读取点是
/// `store::memory` 的 `migrate_v2_mixed_ownership`（走 SQL）与
/// `row_to_memory` 的**降级兜底**（库被手改、迁移只跑了一半时）。
///
/// 三个变体对应三种历史写入形态：
///
/// - `Global`  —— 人设、通用事实。任何人在任何场景都看得见。
/// - `Private` —— 某人在私聊里说过的事。
/// - `Group`   —— 某个群里发生过的事。
#[deprecated(
    since = "0.1.0",
    note = "归属已改成混合维度（MemoryOwner { user, groups }）；OwnerScope 只在迁移路径用于读取 v1 的 owner_scope 列"
)]
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OwnerScope {
    /// 全局：所有人可见。
    Global,
    /// 私聊个人：只在该用户的私聊里可见。
    Private,
    /// 群维度：该群所有成员可见。
    Group,
}

// 这个枚举已废弃。它自己的 impl 里出现 `OwnerScope::Global` 属于
// 「定义的一部分」而不是「使用」，所以逐块 allow —— 比在模块级
// `#![allow(deprecated)]` 精确得多：那会连带放过所有真实的使用点。
#[allow(deprecated)]
impl OwnerScope {
    /// 全部变体，顺序即 UI 展示顺序。
    pub const ALL: [OwnerScope; 3] = [OwnerScope::Global, OwnerScope::Private, OwnerScope::Group];

    /// 入库用的稳定字符串。**不要**改成随 serde 配置变化的形式，
    /// 否则库里的 scope 会读不出来。
    pub fn as_str(self) -> &'static str {
        match self {
            OwnerScope::Global => "global",
            OwnerScope::Private => "private",
            OwnerScope::Group => "group",
        }
    }

    /// 中文展示名。给人看的，不进数据库。
    pub fn label_zh(self) -> &'static str {
        match self {
            OwnerScope::Global => "全局",
            OwnerScope::Private => "私聊",
            OwnerScope::Group => "群",
        }
    }

    /// 是否全局。
    pub fn is_global(self) -> bool {
        matches!(self, OwnerScope::Global)
    }

    /// **迁移专用**：v1 的 `owner_scope` + 两个 id 列 → v2 的混合维度。
    ///
    /// 这是整个废弃类型存在的唯一理由。三条映射：
    ///
    /// | v1 | v2 |
    /// |---|---|
    /// | `group` + `owner_group='grp_x'` | `groups=["grp_x"]`, `user=NULL` |
    /// | `private` + `owner_user='usr_x'` | `user="usr_x"`, `groups=[]` |
    /// | `global` | 两者都空（= `None`） |
    ///
    /// # 两个刻意的选择
    ///
    /// 1. **`group` 作用域丢掉 `owner_user`。** v1 里 Group 作用域可以带
    ///    发言人（`group_by`），但那时它的语义是「记录谁说的，检索只按群
    ///    匹配」。搬到 v2 时**不**把它变成个人维度：那会让所有历史群记忆
    ///    突然开始过群聊隐私决议，行为变了。老数据保持「只有群维度」。
    /// 2. **`private` 丢掉 `owner_group`。** 同理：v1 的 private 不该带群，
    ///    就算带了（脏数据）也不该在 v2 里变成「多群共知」——
    ///    那是一次可见性放宽。宁可少一个维度。
    pub fn to_owner(self, user: Option<String>, group: Option<String>) -> Option<MemoryOwner> {
        let owner = match self {
            OwnerScope::Global => return None,
            OwnerScope::Private => MemoryOwner {
                user: clean_ident(user),
                groups: Vec::new(),
            },
            OwnerScope::Group => MemoryOwner {
                user: None,
                groups: clean_ident(group).into_iter().collect(),
            },
        };
        // 归一化会抹掉「两维都空」的老脏数据（比如 private 但 user 是 NULL）。
        // 那种数据在 v1 里本来就匹配不到任何人 —— 迁移成全局是**放宽**，
        // 但它是唯一不丢数据的选择：留在 private 语义下等于让它永久不可见，
        // 而旧代码的实际行为（`user: None` 时 `tier_of` 返回 None）也确实是
        // 不可见。为了让「迁移后行为不变」，这里必须保持不可见 ——
        // 所以**不能**归一化成 None（那会变可见）。
        if owner.is_global() {
            return Some(owner);
        }
        Some(owner.cleaned())
    }
}

#[allow(deprecated)]
impl fmt::Display for OwnerScope {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[allow(deprecated)]
impl FromStr for OwnerScope {
    type Err = CoreError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            "global" => Ok(OwnerScope::Global),
            "private" => Ok(OwnerScope::Private),
            "group" => Ok(OwnerScope::Group),
            other => Err(CoreError::Invalid(format!("未知的 owner scope: {other}"))),
        }
    }
}

/// 一条记忆的归属 —— **混合维度**。
///
/// # 为什么是「两个维度」而不是「一个枚举」
///
/// 旧模型是 `{ user, group, scope }`，一条记忆要么 private、要么 group，
/// **二选一**。现实里这不是互斥的：
///
/// - 「张三在 A 群里说他要换工作」—— 这个人有个人维度（是张三的事），
///   也有群维度（A 群共知）。二选一必然丢掉一侧：记成 private 则该群
///   其他人看不到群里的共识；记成 group 则「这是张三的事」这个归属丢了，
///   于是它在别的群里也可能被当成公共话题提起。
/// - 「张三的生日」记在私聊里，但他在 A、B 两个群都提过 —— 属于
///   `user=张三, groups=["grp_a", "grp_b"]`。
///
/// 所以：`user` 是**一个**（一条记忆最多属于一个人），`groups` 是**复数**
/// （同一件事可以在多个群共知）。可见性由「有哪个维度」推导，
/// **不再有 `scope` 字段** —— 它是冗余的，而且会与维度字段自相矛盾
/// （`scope=Group` 但 `groups` 为空）。
///
/// # 为什么只存「内部 id」
///
/// `user` / `groups` 是 `identities.internal_id`，**不是** QQ 号 / 群号。
/// 原因见 `docs/MEMORY-OWNERSHIP.md`：raw id 会随改名、换平台、账号合并而漂移，
/// 把它写进记忆就等于把「记忆属于谁」这件事绑死在一个会变的值上。
///
/// # 两维都空 = 全局
///
/// 「全局记忆」再挂一个 user id 是自相矛盾的。所以 [`normalize_owner`]
/// 会把「两维都空」直接抹成 `None` —— `None` 与 `Some{空}` 在语义上
/// **完全等价**，只有一种规范形式入库。这条规则让「读回来跟写进去一样」
/// 成为可断言的事实，而不是靠约定。
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct MemoryOwner {
    /// 个人维度（内部用户 id）。`None` = 这条记忆不是「某个人的事」。
    ///
    /// 它决定两件不同的事：
    /// 1. **可见性**：别人的私聊记忆你看不到（档位判定的第一道闸）。
    /// 2. **群聊隐私决议**：有 `user` 且当前是群聊时，这条记忆要过
    ///    `PrivacyDecider` 才可能进上下文（见 `jarvis-brain` 的
    ///    `memory::privacy`）。没有 `user` 的记忆不涉及「谁的个人信息」，
    ///    不需要决议。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub user: Option<String>,
    /// 群维度（内部群 id 列表）。空 = 这条记忆不绑定任何群。
    ///
    /// **复数**的理由：同一件事在多个群共知是常态（群里转发、跨群同步）。
    /// 用 `Option<String>` 会让「A 群和 B 群都知道」变成两条重复记忆，
    /// 而它们的内容、时间、重要度完全一致 —— 重复条目会互相稀释召回分数。
    ///
    /// 保序 + 去重由 [`MemoryOwner::cleaned`] 保证（排序让「读回来跟写进去
    /// 一样」能逐字断言，不必在测试里放宽成集合比较）。
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub groups: Vec<String>,
}

impl MemoryOwner {
    /// 全局记忆的归属（会被 [`normalize_owner`] 抹成 `None`）。
    pub fn global() -> Self {
        Self::default()
    }

    /// 某人的私聊记忆（只有个人维度）。
    pub fn private(user: impl Into<String>) -> Self {
        Self {
            user: Some(user.into()),
            groups: Vec::new(),
        }
    }

    /// 某个群的记忆（只有群维度）。
    pub fn in_group(group: impl Into<String>) -> Self {
        Self {
            user: None,
            groups: vec![group.into()],
        }
    }

    /// 群 + 发言人：**两个维度都有**。
    ///
    /// 语义是「这是张三在 A 群里说的事」：`user` 让群聊隐私决议生效
    /// （张三的个人信息不该被当众复述），`groups` 让它对 A 群可见。
    pub fn group_by(group: impl Into<String>, user: impl Into<String>) -> Self {
        Self {
            user: Some(user.into()),
            groups: vec![group.into()],
        }
    }

    /// 多群共知 + 可选发言人。
    pub fn in_groups<I, S>(groups: I, user: Option<String>) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        Self {
            user,
            groups: groups.into_iter().map(Into::into).collect(),
        }
        .cleaned()
    }

    /// 链式追加一个群维度（去重）。
    pub fn with_group(mut self, group: impl Into<String>) -> Self {
        let g = group.into();
        let g = g.trim();
        if !g.is_empty() && !self.groups.iter().any(|x| x == g) {
            self.groups.push(g.to_string());
        }
        self
    }

    /// 链式设置个人维度。
    pub fn with_user(mut self, user: impl Into<String>) -> Self {
        self.user = clean_ident(Some(user.into()));
        self
    }

    /// 是否全局（两个维度都空）。
    pub fn is_global(&self) -> bool {
        self.user.is_none() && self.groups.is_empty()
    }

    /// 这条记忆是否带**个人维度** —— 决定它要不要过群聊隐私决议。
    ///
    /// 注意 `groups` 非空不影响这个判定：一条「张三在 A 群说的事」仍然
    /// 带个人信息，在 B 群里被召回时同样需要决议。
    pub fn has_personal_dimension(&self) -> bool {
        self.user.is_some()
    }

    /// 这条记忆是否在某个群里共知。
    pub fn visible_in_group(&self, group: &str) -> bool {
        self.groups.iter().any(|g| g == group)
    }

    /// id 两侧空白去掉；全空白视为「没有这个维度」。群列表去空白、去重、排序。
    ///
    /// 不在这里做「必须有至少一个维度」这类判断 —— 那是 `validate` 的事。
    /// 归一化只负责**去掉表示噪声**，不负责**改变语义**：
    /// 一个 map 里同时有「修数据」和「拒数据」两种动作，调用的地方迟早会漏一个。
    pub fn cleaned(mut self) -> Self {
        self.user = clean_ident(self.user);
        let mut groups: Vec<String> = self
            .groups
            .into_iter()
            .filter_map(|g| clean_ident(Some(g)))
            .collect();
        groups.sort();
        groups.dedup();
        self.groups = groups;
        self
    }
}

/// 去空白，全空白 → `None`。
pub(crate) fn clean_ident(v: Option<String>) -> Option<String> {
    v.map(|s| s.trim().to_string()).filter(|s| !s.is_empty())
}

/// 把归属归一成**唯一规范形式**。
///
/// 规则只有一条：**两个维度都空**等价于全局，统一成 `None`。
/// 其余情况只去空白、去重、排序。
///
/// 这条从「`Some(Global)` → `None`」翻过来，是因为 `scope` 没了：
/// 判断「是不是全局」不再看枚举，而看「有没有任何一个维度」。
///
/// 为什么不顺手把「`groups` 里全是空串」也当成全局后再做别的：
/// 那样等于替调用方改语义。`cleaned` 先把空串抹掉，若抹完两维都空，
/// 自然落成 `None` —— 一条规则就够了。
pub fn normalize_owner(owner: Option<MemoryOwner>) -> Option<MemoryOwner> {
    match owner {
        None => None,
        Some(o) => {
            let o = o.cleaned();
            if o.is_global() {
                None
            } else {
                Some(o)
            }
        }
    }
}

/// 一条记忆产生的**场景**，只用于给模型看「它怎么知道的」。
///
/// # 为什么只存展示名，不存 id
///
/// 模型需要的是「你在 A 群提过」，不是「你在群 789 里说过」——
/// 一串数字对模型没有信息量，反而会被它原样复述给用户。
/// 更实际的考虑：id 会进提示词，而提示词会进日志与第三方 API。
/// 把群号写进去，等于让「脱敏」这件事从设计上就不可能做到。
///
/// 要追溯「哪条消息来自哪个群」，用 `Memory::source` 与 `identities` 对照表 ——
/// 那是运维路径，不是提示词路径。
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct MemoryOrigin {
    /// 平台标识（`"qq"` / `"telegram"` / …）。给人看，不参与检索。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub platform: Option<String>,
    /// 群/会话的**展示名**（`"A群"`），不是 id。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub group_name: Option<String>,
}

impl MemoryOrigin {
    /// 空来源（等于「不知道」，调用方可以先造再填）。
    pub fn new() -> Self {
        Self::default()
    }

    /// QQ 平台。
    pub fn qq() -> Self {
        Self {
            platform: Some("qq".into()),
            group_name: None,
        }
    }

    /// 链式设平台。
    pub fn with_platform(mut self, platform: impl Into<String>) -> Self {
        self.platform = clean_ident(Some(platform.into()));
        self
    }

    /// 链式设群展示名。
    pub fn with_group_name(mut self, name: impl Into<String>) -> Self {
        self.group_name = clean_ident(Some(name.into()));
        self
    }

    /// 两个字段都空 ⇒ 这个对象没有信息量。
    pub fn is_empty(&self) -> bool {
        self.platform.is_none() && self.group_name.is_none()
    }

    /// 渲染成提示词里的一行（不含换行）。
    ///
    /// 措辞刻意是「这条来自」而不是「来源」：前者是一句人话，
    /// 模型更可能自然地用它组织回答；后者像字段名，模型会开始编格式。
    ///
    /// 平台名一律过 [`platform_label`]：`qq` → `QQ`。三个分支都要过，
    /// 包括「只有平台没有群名」—— 那条最容易漏（第一版就漏了，
    /// 测出来是提示词里写着 `（这条来自：qq）`）。
    pub fn render_hint(&self) -> Option<String> {
        match (self.platform.as_deref(), self.group_name.as_deref()) {
            (None, None) => None,
            (Some(p), None) => Some(format!("（这条来自：{}）", platform_label(p))),
            (None, Some(g)) => Some(format!("（这条来自：{g}）")),
            // 平台名 + 群名。「QQ 群「A群」」比「QQ/A群」更像中文。
            (Some(p), Some(g)) => Some(format!("（这条来自：{} 群「{g}」）", platform_label(p))),
        }
    }
}

/// 平台 id → 展示名。未收录的平台原样返回。
fn platform_label(p: &str) -> &str {
    match p {
        "qq" => "QQ",
        "telegram" => "Telegram",
        "wechat" | "weixin" => "微信",
        "discord" => "Discord",
        other => other,
    }
}

/// 记忆的**四态生命周期**。
///
/// # 为什么是四态而不是「启用/停用」两态
///
/// 两态下只有两个动作：留着、删掉。现实里三个诉求各不相同：
///
/// - **「最近老是想不起它，但别删」** —— 换个说法它可能又有用。
///   这是 `Silent`：还在库里，检索默认跳过。与 `Disabled` 的区别是
///   **它还在参与「被简化 / 被合并」的候选**（生命周期扫描会看它）。
/// - **「彻底别用了」** —— `Disabled`：不检索、不简化、不合并。
///   它只剩「还能被管理员看见 / 被导出」这一个用途。
/// - **「删了」** —— 物理删除，**不是状态**。
///
/// 只有 `Active` / `Silent` / `Disabled` 三个变体，加上「不在库里」
/// 构成四态。删掉不入库，所以不需要 `Deleted`：
/// 一个能表达「已删除」的枚举，迟早会有一条查询忘了排除它。
///
/// # 转换是**单向**的（cron 驱动）
///
/// `Active → Silent → Disabled → (物理删除)`。反向（`Disabled → Active`）
/// 只在「用户主动用了它」时发生（`touch`），不由 cron 做 ——
/// cron 凭什么把一条 90 天没人要的记忆复活？
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MemoryState {
    /// 活跃。正常参与检索。
    #[default]
    Active,
    /// 原文静默：还在库里，检索默认跳过。
    Silent,
    /// 彻底禁用：不检索、不简化、不合并。
    Disabled,
}

impl MemoryState {
    /// 全部变体（不含「已删除」—— 那个状态不存在）。
    pub const ALL: [MemoryState; 3] = [
        MemoryState::Active,
        MemoryState::Silent,
        MemoryState::Disabled,
    ];

    /// 入库用的稳定字符串。**不要**改成随 serde 配置变化的形式。
    pub fn as_str(self) -> &'static str {
        match self {
            MemoryState::Active => "active",
            MemoryState::Silent => "silent",
            MemoryState::Disabled => "disabled",
        }
    }

    /// 中文展示名。给人看的，不进数据库。
    pub fn label_zh(self) -> &'static str {
        match self {
            MemoryState::Active => "活跃",
            MemoryState::Silent => "静默",
            MemoryState::Disabled => "禁用",
        }
    }

    /// 是否参与检索。
    ///
    /// **`Silent` 返回 `false`**：语义就是「别在对话里提起它」。
    /// 生命周期扫描仍然看得见它（那是运维路径，不是检索路径）。
    pub fn participates_in_recall(self) -> bool {
        matches!(self, MemoryState::Active)
    }

    /// 是否参与「简化 / 合并」（LLM 压缩、去重合并）。
    ///
    /// `Silent` 参与：它只是暂时没人要，压成摘要还可能被重新用上。
    /// `Disabled` 不参与：用户明确表示别动了，压缩它等于白烧 token。
    pub fn participates_in_maintenance(self) -> bool {
        matches!(self, MemoryState::Active | MemoryState::Silent)
    }
}

impl fmt::Display for MemoryState {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for MemoryState {
    type Err = CoreError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            "active" => Ok(MemoryState::Active),
            "silent" => Ok(MemoryState::Silent),
            "disabled" => Ok(MemoryState::Disabled),
            other => Err(CoreError::Invalid(format!("未知的 memory state: {other}"))),
        }
    }
}

/// 一条记忆的**文本分辨率**：`Full → Summary → Kernel`。
///
/// # 三档各自的语义
///
/// | 档位 | 是什么 | 什么时候转过去 | 能不能真删 |
/// |---|---|---|---|
/// | [`Resolution::Full`] | 原文，逐字保留 | 刚写下、还在用 | **永不** |
/// | [`Resolution::Summary`] | LLM 压出来的摘要，保留「谁、什么、关键约束」 | 长时间没被用到、但仍有价值 | 可以（`Disabled` 满 120 天） |
/// | [`Resolution::Kernel`] | 一句话甚至几个关键词，只剩核心事实 | 摘要本身也久未使用 | 可以 |
///
/// # 为什么需要它：库只增不减
///
/// 四态生命周期能把一条记忆降到 `Disabled`，但**物理删除**一直没发生 ——
/// 因为 `resolution_of` 恒返回 `Full`，而「原文永不真删」这条规则
/// 于是把所有记录都拦住了。那是一个刻意的保守占位：在没有真实
/// 分辨率字段之前，宁可一条都不删。
///
/// 有了这个字段之后，「删」才有了合法的对象：**只有被压缩过的记录**
/// 可以被删。原文永远在。
///
/// # 为什么不是 `MemoryKind` 的一个变体
///
/// `kind` 回答「这是什么」（事实 / 偏好 / 事件 / 任务），决定衰减速度；
/// `resolution` 回答「这份文本有多详细」，决定能否删除。一条
/// `Pref` 可以先是原文、后来变摘要 —— kind 不变，resolution 变。
/// 混进同一个枚举会让「偏好」与「摘要」互斥，而那显然不成立。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Resolution {
    /// 原文。刚写下、还在用的记忆。**永不真删。**
    #[default]
    Full,
    /// 简化后的摘要。低频但仍有价值。
    Summary,
    /// 极致压缩（一句话甚至几个关键词）。很少用但绝不能丢的。
    Kernel,
}

impl Resolution {
    /// 全部变体，从详细到精炼。
    pub const ALL: [Resolution; 3] = [Resolution::Full, Resolution::Summary, Resolution::Kernel];

    /// 入库用的稳定字符串。**不要**改成随 serde 配置变化的形式 ——
    /// 老库里的值读不出来就等于「一条原文被当成未知档位」。
    pub fn as_str(self) -> &'static str {
        match self {
            Resolution::Full => "full",
            Resolution::Summary => "summary",
            Resolution::Kernel => "kernel",
        }
    }

    /// 中文展示名。给人看的，不进数据库。
    pub fn label_zh(self) -> &'static str {
        match self {
            Resolution::Full => "原文",
            Resolution::Summary => "摘要",
            Resolution::Kernel => "内核",
        }
    }

    /// 是否是原文。
    ///
    /// **这是「`Full` 永不真删」这条规则在类型上的落点**：
    /// 删除判定只问这一个方法，不问别的。改动它之前请读
    /// `store::life::LifecycleConfig::allows_physical_delete` 的文档。
    pub fn is_original(self) -> bool {
        matches!(self, Resolution::Full)
    }

    /// 下一档（更精炼）。`Kernel` 已经到底，返回 `None`。
    ///
    /// 简化链**只能往这个方向走**：压缩是不可逆的（原文留在
    /// `superseded_by` 链里，但不会自动展开），所以「把 Kernel 变回 Full」
    /// 这条路径刻意不存在 —— 那会需要重新生成原文，而生成出来的
    /// 不是原文。
    pub fn compressed(self) -> Option<Resolution> {
        match self {
            Resolution::Full => Some(Resolution::Summary),
            Resolution::Summary => Some(Resolution::Kernel),
            Resolution::Kernel => None,
        }
    }

    /// 相对「精炼程度」的序数（Full=0, Summary=1, Kernel=2）。
    ///
    /// 给「压缩是否真的发生」这类断言用：`new.compressed_index() >
    /// old.compressed_index()` 比三个 `match` 好写，也不容易写反。
    pub fn compressed_index(self) -> u8 {
        match self {
            Resolution::Full => 0,
            Resolution::Summary => 1,
            Resolution::Kernel => 2,
        }
    }
}

impl fmt::Display for Resolution {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for Resolution {
    type Err = CoreError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            "full" => Ok(Resolution::Full),
            "summary" => Ok(Resolution::Summary),
            "kernel" => Ok(Resolution::Kernel),
            other => Err(CoreError::Invalid(format!(
                "未知的 memory resolution: {other}"
            ))),
        }
    }
}

/// 一条带**个人维度**的记忆在**群聊**里被召回时，该怎么处理。
///
/// # 为什么是三态而不是布尔
///
/// 布尔（`bring_in: bool`）表达不了最常见的那一档：
///
/// > 「这条记忆有用，但**别指名道姓**。」
///
/// 二元开关会把它归到「不带入」，于是 AI 在群里表现得像完全不认识这个人；
/// 或者归到「带入」，于是它在群里复述「张三对花生过敏」——
/// 而群里可能就有张三不想让知道的人。
///
/// 三态把这个取舍留给判定方：
///
/// | 变体 | 发生了什么 | 用户看到的 |
/// |---|---|---|
/// | [`RecallDecision::BringIn`] | 原样进上下文 | 正常提起（含名字） |
/// | [`RecallDecision::Omit`] | **根本不进上下文** | AI 像不知道这件事 |
/// | [`RecallDecision::Anonymize`] | 进上下文，但姓名被换掉 | 「我听说有人…」 |
///
/// # `Omit` 是硬的
///
/// 被 omit 的记忆**不会出现在提示词里**，而不是「出现在提示词里但被要求
/// 别提」。提示词约束不是保证 —— 模型可以违反它，而模型违反一次
/// 就是一次当众泄漏。所以决议发生在**注入之前**。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RecallDecision {
    /// 直接带入。
    #[default]
    BringIn,
    /// 不带入 —— 模型根本看不到这条。
    Omit,
    /// 带入但脱敏：不含姓名，说成「有群友」。
    Anonymize,
}

impl RecallDecision {
    /// 全部变体。
    pub const ALL: [RecallDecision; 3] =
        [RecallDecision::BringIn, RecallDecision::Omit, RecallDecision::Anonymize];

    /// 入库 / 日志用的稳定字符串。
    pub fn as_str(self) -> &'static str {
        match self {
            RecallDecision::BringIn => "bring_in",
            RecallDecision::Omit => "omit",
            RecallDecision::Anonymize => "anonymize",
        }
    }

    /// 中文展示名。
    pub fn label_zh(self) -> &'static str {
        match self {
            RecallDecision::BringIn => "带入",
            RecallDecision::Omit => "不带入",
            RecallDecision::Anonymize => "脱敏带入",
        }
    }

    /// 这条记忆是否能进上下文。
    ///
    /// `Omit` 是唯一的 `false` —— 这条 `match` 就是「被 omit 的记忆
    /// 模型根本看不到」这条硬要求的落点。任何地方要判「能不能放进去」，
    /// 都该调它，不要写 `decision != Omit`（三态枚举上写 `!=` 会在
    /// 将来加第四个变体时静默放行）。
    pub fn enters_context(self) -> bool {
        match self {
            RecallDecision::BringIn | RecallDecision::Anonymize => true,
            RecallDecision::Omit => false,
        }
    }

    /// 是否需要脱敏处理。
    pub fn needs_anonymize(self) -> bool {
        matches!(self, RecallDecision::Anonymize)
    }
}

impl fmt::Display for RecallDecision {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for RecallDecision {
    type Err = CoreError;

    fn from_str(s: &str) -> Result<Self> {
        match s.trim().to_ascii_lowercase().as_str() {
            "bring_in" | "bringin" | "bring" | "in" => Ok(RecallDecision::BringIn),
            "omit" | "out" => Ok(RecallDecision::Omit),
            "anonymize" | "anon" => Ok(RecallDecision::Anonymize),
            other => Err(CoreError::Invalid(format!(
                "未知的 recall decision: {other}（只支持 bring_in / omit / anonymize）"
            ))),
        }
    }
}

/// 一条记忆。
///
/// 字段全部 `pub`，因为它是跨 crate 的数据契约；
/// 但**不变量**（importance 区间、created_at 只读）由构造函数与存储层守。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Memory {
    /// uuid v4 文本形式。
    pub id: String,
    /// 记忆正文。这是唯一会被向量化的字段。
    pub content: String,
    /// 类型。
    pub kind: MemoryKind,
    /// 短标题，供列表展示；空串表示「未命名」。
    pub title: String,
    /// 标签。大小写敏感，去重由调用方负责。
    pub tags: Vec<String>,
    /// 来源标记（`conversation` / `tool:fs` / `user:explicit` …）。
    pub source: String,
    /// 重要度，**约定范围 `0.0..=1.0`**。构造时夹紧。
    pub importance: f32,
    /// 创建时间（unix 毫秒）。**时效衰减的锚点，UPDATE 不得改写**。
    pub created_at: i64,
    /// 最后修改时间（unix 毫秒）。
    pub updated_at: i64,
    /// 最后一次被召回的时间（unix 毫秒）。`0` 表示从未命中。
    ///
    /// 与 [`Memory::last_used_at`] 的区别：这个字段由**召回路径**写
    /// （`touch_many`），表示「模型真的看到了它」；`last_used_at` 由
    /// **生命周期扫描**写，含义是「参与过检索判定」。两者在
    /// 「被召回但被隐私决议 omit」时会分叉 —— 那种情况下模型没看到，
    /// 但它确实被用到了，生命周期不该因此判它「没人要」。
    pub last_hit_at: i64,
    /// 被召回次数。
    pub hit_count: u32,
    /// 最后一次被**生命周期判定**用到的时间（unix 毫秒）。`0` = 从未。
    ///
    /// 生命周期（Active → Silent → Disabled）需要「这条记忆还有人要吗」的
    /// 证据。`last_hit_at` 不够用它：被隐私决议 omit 掉的记忆模型没看到，
    /// 但**它确实被检索命中过**，判它「没人要」是错的。所以单独一列，
    /// 由检索路径在「进了候选集」时打点。
    #[serde(default)]
    pub last_used_at: i64,
    /// 四态生命周期。老数据（含所有 v1/v2 库）读回来是 `Active`。
    ///
    /// **删除不用状态表达** —— 它是物理删除，库里不留 `Deleted` 变体。
    /// 留一个「已删除」状态等于给「已删除但还在」留位置，而那种记录
    /// 迟早会被某条忘了加 `WHERE state != 'deleted'` 的查询读出来。
    #[serde(default)]
    pub state: MemoryState,
    /// 被哪条记忆取代（软删除/演化链）。
    pub superseded_by: Option<String>,
    /// 文本分辨率（原文 / 摘要 / 内核）。老数据（含所有 v1/v2 库）读回来是 `Full`。
    ///
    /// # 它决定「能不能被物理删除」
    ///
    /// `Full` 永不真删；`Summary` / `Kernel` 在 `Disabled` 满 120 天后可删。
    /// 见 [`Resolution`] 与 `store::life::LifecycleConfig::allows_physical_delete`。
    ///
    /// # 为什么 `serde(default)`
    ///
    /// 与 `state` 同一个理由：把「老数据的 JSON 里没有这个键」读成
    /// `Full` —— 那正是老数据的语义（它确实全是原文）。
    #[serde(default)]
    pub resolution: Resolution,
    /// 向量库中的 id。`None` 表示尚未嵌入。
    pub doc_id: Option<String>,
    /// 归属者。`None` = 全局共享（人设、通用知识）。
    ///
    /// # 为什么是可选的，且**排在最后**
    ///
    /// 1. 可选：改造之前写入的每一条记忆都没有归属，而它们的语义就是
    ///    「全局」——用一个 `Option` 让「老数据」与「全局新数据」在类型上
    ///    无法区分，正是我们要的效果（行为逐字一致）。
    /// 2. 排最后：serde 的字段顺序会影响 JSON 字节，
    ///    `skip_serializing_if` 保证 `None` 时整键不出现，
    ///    于是老数据的序列化结果一个字节都没变。
    ///
    /// 规范形式由 [`normalize_owner`] 保证：`Some(Global)` 会被抹成 `None`。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner: Option<MemoryOwner>,
    /// 这条记忆产生的场景，仅用于给模型看「它怎么知道的」。
    /// `None` = 不知道（老数据）。
    ///
    /// 与 `owner` 分开而不是合并：`owner` 是**权限**，`origin` 是**叙述**。
    /// 混在一起的话，「给记忆加一句来源说明」这个纯展示需求
    /// 会变成一次权限层改动 —— 那是最不该被顺手改的地方。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub origin: Option<MemoryOrigin>,
}

impl Memory {
    /// 构造一条新记忆。
    ///
    /// 三件事必须在这里做掉，不能留给调用方：
    /// - 生成 id（调用方永远不该手写 id）
    /// - 打上 created_at / updated_at
    /// - 把 importance 夹进 `[0,1]`
    ///
    /// 参数 `importance` 采用默认 `0.5`：中性值，既不会被衰减迅速抹掉，
    /// 也不会像 1.0 那样长期霸占召回榜前列。
    pub fn new(content: impl Into<String>, kind: MemoryKind) -> Self {
        let now = now_ms();
        let content = content.into();
        Self {
            id: uuid::Uuid::new_v4().to_string(),
            title: String::new(),
            content,
            kind,
            tags: Vec::new(),
            source: String::new(),
            importance: 0.5,
            created_at: now,
            updated_at: now,
            last_hit_at: 0,
            hit_count: 0,
            // 新记忆还没被任何检索用上过。`0` 而不是 `now`：语义是
            // 「从未被使用」，写成 now 会让生命周期以为它「刚刚用过」，
            // 于是一条刚写入就没再被读过的记忆要等 30 天才显老。
            last_used_at: 0,
            // 新记忆一律 Active —— 与改造前的行为逐字一致。
            state: MemoryState::Active,
            superseded_by: None,
            // 新记忆一律是原文，与改造前行为逐字一致。
            resolution: Resolution::Full,
            doc_id: None,
            owner: None,
            origin: None,
        }
    }

    /// 链式设置标题。
    pub fn with_title(mut self, title: impl Into<String>) -> Self {
        self.title = title.into();
        self
    }

    /// 链式设置标签。
    pub fn with_tags<I, S>(mut self, tags: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        self.tags = tags.into_iter().map(Into::into).collect();
        self
    }

    /// 链式设置来源。
    pub fn with_source(mut self, source: impl Into<String>) -> Self {
        self.source = source.into();
        self
    }

    /// 链式设置重要度 —— **同样夹紧**。
    ///
    /// 为什么链式 setter 也要夹：有人会写 `Memory::new(..).with_importance(9.0)`，
    /// 如果只信构造函数，这条 9.0 就绕过约束入库了。
    pub fn with_importance(mut self, importance: f32) -> Self {
        self.importance = clamp_importance(importance);
        self
    }

    /// 就地写入重要度并夹紧。
    pub fn set_importance(&mut self, importance: f32) {
        self.importance = clamp_importance(importance);
        self.updated_at = now_ms();
    }

    /// 链式设置归属。走 [`normalize_owner`]，两维都空会被抹成 `None`。
    pub fn with_owner(mut self, owner: Option<MemoryOwner>) -> Self {
        self.owner = normalize_owner(owner);
        self
    }

    /// 链式设成「某人的私聊记忆」（只有个人维度）。
    pub fn with_private_owner(mut self, user: impl Into<String>) -> Self {
        self.owner = normalize_owner(Some(MemoryOwner::private(user)));
        self
    }

    /// 链式设成「某个群的记忆」（只有群维度）。
    pub fn with_group_owner(mut self, group: impl Into<String>) -> Self {
        self.owner = normalize_owner(Some(MemoryOwner::in_group(group)));
        self
    }

    /// 链式设成**混合维度**：「某人 + 若干群」。
    pub fn with_mixed_owner<I, S>(mut self, user: impl Into<String>, groups: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        self.owner = normalize_owner(Some(MemoryOwner::in_groups(
            groups,
            Some(user.into()),
        )));
        self
    }

    /// 链式设置生命周期状态。
    pub fn with_state(mut self, state: MemoryState) -> Self {
        self.state = state;
        self
    }

    /// 链式设置分辨率。
    ///
    /// 注意：**它不是「压缩」**。它只是把一条记录的档位写进字段，
    /// 用来构造测试数据或迁移老数据。真正做压缩的是
    /// `store::life` 的 `MemorySimplifier` 路径 —— 那条路径会同时
    /// 生成新记录并把原文挂进 `superseded_by` 链。
    pub fn with_resolution(mut self, resolution: Resolution) -> Self {
        self.resolution = resolution;
        self
    }

    /// 最简化的辅助：这条记录是否原文（不可物理删除）。
    pub fn is_original(&self) -> bool {
        self.resolution.is_original()
    }

    /// 链式设置来源场景。空对象（两个字段都空）会被抹成 `None` ——
    /// 「来源是空对象」与「不知道来源」在展示上是同一件事，
    /// 存两种形式只会让读侧多一个分支。
    pub fn with_origin(mut self, origin: Option<MemoryOrigin>) -> Self {
        self.origin = origin.filter(|o| !o.is_empty());
        self
    }

    /// 是否全局可见（`owner == None` 或两维都空）。
    ///
    /// 两种写法都算全局，因为 [`normalize_owner`] 只保证**写进库**的是规范形式；
    /// 手工构造的结构体字面量绕过了构造函数，这里必须容错。
    pub fn is_global_scope(&self) -> bool {
        match &self.owner {
            None => true,
            Some(o) => o.is_global(),
        }
    }

    /// 这条记忆是否带**个人维度** —— 群聊隐私决议的门槛。
    pub fn has_personal_dimension(&self) -> bool {
        self.owner
            .as_ref()
            .map(|o| o.has_personal_dimension())
            .unwrap_or(false)
    }

    /// 是否参与检索（`Active` 才参与）。
    pub fn participates_in_recall(&self) -> bool {
        self.state.participates_in_recall()
    }

    /// 是否已被取代（软删除）。
    pub fn is_superseded(&self) -> bool {
        self.superseded_by.is_some()
    }

    /// 是否从未被召回。
    pub fn never_hit(&self) -> bool {
        self.hit_count == 0 && self.last_hit_at == 0
    }

    /// 距创建已过多少毫秒。负值（时钟回拨）夹到 0，
    /// 否则衰减公式里的指数会算出 >1 的「越活越新」怪值。
    pub fn age_ms(&self, now: i64) -> i64 {
        (now - self.created_at).max(0)
    }

    /// 校验不变量。读取路径上用它做最后一道闸。
    ///
    /// 为什么不放在 `Deserialize` 的自定义实现里：
    /// 反序列化失败会让整条记录「读不出来」，而这里希望的是
    /// 「读出来但标记为脏」，由调用方决定丢弃还是修正。
    pub fn validate(&self) -> Result<()> {
        if self.id.trim().is_empty() {
            return Err(CoreError::Invalid("记忆 id 不能为空".into()));
        }
        if self.content.trim().is_empty() {
            return Err(CoreError::Invalid("记忆 content 不能为空".into()));
        }
        if !(0.0..=1.0).contains(&self.importance) {
            return Err(CoreError::Invalid(format!(
                "importance 越界: {}",
                self.importance
            )));
        }
        if self.created_at <= 0 {
            return Err(CoreError::Invalid("created_at 必须是正的毫秒时间戳".into()));
        }
        // 归属的维度必须**各自自洽**：不许出现空的维度值。
        //
        // 这条校验是**隐私防线**，不是数据洁癖：一条 `user = Some("")` 的
        // 记忆在检索侧匹配不到任何人（`"" != "usr_x"`），只能被当成
        // 「谁都不该看」。但只要有哪条查询路径把「匹配不上」写成「不限制」
        // （一个非常自然的手滑），它立刻变成**全局可见**。
        // 所以宁可在写入时拒绝，也不要让它进库。
        //
        // 注意这里**不再**校验「哪个作用域必须有哪个字段」——混合维度下
        // 「只有群、只有人、两者都有」都是合法的，唯一的非法形态是
        // 维度值本身是空的。两者都空则是**全局**（由 `normalize_owner`
        // 抹成 `None`，但如果手动构造绕过了它，这里也放行：语义上等价）。
        if let Some(o) = &self.owner {
            if let Some(u) = o.user.as_deref() {
                if u.trim().is_empty() {
                    return Err(CoreError::Invalid(
                        "owner.user 是空串（那是「没有这个维度」，不是「有一个空的用户」）".into(),
                    ));
                }
            }
            for g in &o.groups {
                if g.trim().is_empty() {
                    return Err(CoreError::Invalid(
                        "owner.groups 里有空串（写进去会变成一条匹配不上任何群的记忆）".into(),
                    ));
                }
            }
        }
        // 状态必须是三个已知值之一 —— 枚举类型保证了这一点，但脏数据
        // 可能从别的路径（比如将来的导入功能）造出 `MemoryState`，
        // 而 `last_used_at` 的语义要求它不能是负数。
        if self.last_used_at < 0 {
            return Err(CoreError::Invalid(
                "last_used_at 不能为负（那是「1970 年用过」）".into(),
            ));
        }
        Ok(())
    }
}

/// 把重要度夹到 `[0,1]`，并把 NaN 归一到 `0.5`。
///
/// NaN 单独处理的原因：`f32::clamp` 遇到 NaN 会返回 NaN，
/// 而 NaN 入库后所有比较都返回 false，排序结果变成随机 —— 极难排查。
pub fn clamp_importance(v: f32) -> f32 {
    if v.is_nan() {
        return 0.5;
    }
    v.clamp(0.0, 1.0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn new_sets_defaults_and_ids() {
        let m = Memory::new("用户用 X570 主板", MemoryKind::Fact);
        assert_eq!(m.kind, MemoryKind::Fact);
        assert!(!m.id.is_empty());
        // uuid v4 形如 8-4-4-4-12
        assert_eq!(m.id.len(), 36, "id 不是 uuid: {}", m.id);
        assert_eq!(m.importance, 0.5);
        assert_eq!(m.hit_count, 0);
        assert!(m.never_hit());
        assert_eq!(m.created_at, m.updated_at);
        assert!(m.superseded_by.is_none());
        assert!(m.validate().is_ok());
    }

    #[test]
    fn two_news_have_distinct_ids() {
        // uuid 碰撞在测试里几乎不可能，但「忘了生成 id」会让两条都是空串。
        let a = Memory::new("a", MemoryKind::Event);
        let b = Memory::new("b", MemoryKind::Event);
        assert_ne!(a.id, b.id);
    }

    #[test]
    fn importance_is_clamped_in_builder() {
        assert_eq!(
            Memory::new("x", MemoryKind::Fact)
                .with_importance(9.0)
                .importance,
            1.0
        );
        assert_eq!(
            Memory::new("x", MemoryKind::Fact)
                .with_importance(-3.0)
                .importance,
            0.0
        );
        // 区间内的值原样保留
        assert_eq!(
            Memory::new("x", MemoryKind::Fact)
                .with_importance(0.37)
                .importance,
            0.37
        );
    }

    #[test]
    fn nan_importance_becomes_neutral() {
        let m = Memory::new("x", MemoryKind::Fact).with_importance(f32::NAN);
        assert_eq!(m.importance, 0.5);
        assert!(m.validate().is_ok());
    }

    #[test]
    fn set_importance_clamps_and_touches_updated_at() {
        let mut m = Memory::new("x", MemoryKind::Fact);
        let created = m.created_at;
        m.set_importance(5.0);
        assert_eq!(m.importance, 1.0);
        assert_eq!(m.created_at, created, "改重要度不该动 created_at");
        assert!(m.updated_at >= created);
    }

    #[test]
    fn kind_roundtrips_through_str() {
        for k in MemoryKind::ALL {
            assert_eq!(MemoryKind::from_str(k.as_str()).unwrap(), k);
            assert_eq!(k.to_string(), k.as_str());
        }
        assert!(MemoryKind::from_str("nonsense").is_err());
    }

    #[test]
    fn kind_serde_is_snake_case() {
        let j = serde_json::to_string(&MemoryKind::Pref).unwrap();
        assert_eq!(j, "\"pref\"");
        let back: MemoryKind = serde_json::from_str(&j).unwrap();
        assert_eq!(back, MemoryKind::Pref);
    }

    #[test]
    fn validate_rejects_dirty_records() {
        let mut m = Memory::new("x", MemoryKind::Fact);

        let mut empty_id = m.clone();
        empty_id.id = "  ".into();
        assert!(empty_id.validate().is_err());

        let mut empty_content = m.clone();
        empty_content.content = "".into();
        assert!(empty_content.validate().is_err());

        m.importance = 2.0; // 模拟绕过构造函数直接改字段（或老库脏数据）
        assert!(m.validate().is_err());
    }

    #[test]
    fn age_handles_clock_skew() {
        let m = Memory::new("x", MemoryKind::Fact);
        assert_eq!(m.age_ms(m.created_at - 5_000), 0, "时钟回拨不应产生负年龄");
        assert_eq!(m.age_ms(m.created_at + 1_500), 1_500);
    }

    #[test]
    fn serde_roundtrip_all_fields() {
        let m = Memory::new("内容", MemoryKind::Task)
            .with_title("标题")
            .with_tags(["a", "b"])
            .with_source("tool:fs")
            .with_importance(0.8);
        let s = serde_json::to_string(&m).unwrap();
        let back: Memory = serde_json::from_str(&s).unwrap();
        assert_eq!(m, back);
    }
}

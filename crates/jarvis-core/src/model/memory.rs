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

/// 记忆的作用域。决定**检索时怎么匹配**，也决定「谁能看到它」。
///
/// 三个变体对应三种真实场景，不是随手分的：
///
/// - `Global`  —— 人设、通用事实。任何人在任何场景都看得见。
/// - `Private` —— 某人在私聊里说过的事。只在他自己的私聊里可见。
/// - `Group`   —— 某个群里发生过的事。该群所有成员可见，私聊里只对
///   参与过那个群的人可见（见 `OwnerContext`）。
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

    /// 是否全局。查询侧用它绕开「有没有 owner」的空判断。
    pub fn is_global(self) -> bool {
        matches!(self, OwnerScope::Global)
    }
}

impl fmt::Display for OwnerScope {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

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

/// 一条记忆的归属。
///
/// # 为什么只存「内部 id」
///
/// `user` / `group` 是 `identities.internal_id`，**不是** QQ 号 / 群号。
/// 原因见 `docs/MEMORY-OWNERSHIP.md`：raw id 会随改名、换平台、账号合并而漂移，
/// 把它写进记忆就等于把「记忆属于谁」这件事绑死在一个会变的值上。
/// 换了平台改一行对照表即可，几万条记忆一个字都不用动。
///
/// # `Global` 一定没有 id
///
/// 「全局记忆」再挂一个 user id 是自相矛盾的（那到底算不算私聊？）。
/// 所以 [`normalize_owner`] 会把 `Some(Global)` 直接抹成 `None` ——
/// `None` 与 `Some(Global)` 在语义上**完全等价**，只有一种规范形式入库。
/// 这条规则让「读回来跟写进去一样」成为可断言的事实，而不是靠约定。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct MemoryOwner {
    /// 内部用户 id（`identities.internal_id`）。`None` = 不按人隔离。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub user: Option<String>,
    /// 内部群 id。`None` = 不在群维度。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub group: Option<String>,
    /// 作用域。决定检索时怎么匹配。
    pub scope: OwnerScope,
}

impl MemoryOwner {
    /// 全局记忆的归属（会被 [`normalize_owner`] 抹成 `None`）。
    pub fn global() -> Self {
        Self {
            user: None,
            group: None,
            scope: OwnerScope::Global,
        }
    }

    /// 某人的私聊记忆。
    pub fn private(user: impl Into<String>) -> Self {
        Self {
            user: Some(user.into()),
            group: None,
            scope: OwnerScope::Private,
        }
    }

    /// 某个群的记忆。
    pub fn in_group(group: impl Into<String>) -> Self {
        Self {
            user: None,
            group: Some(group.into()),
            scope: OwnerScope::Group,
        }
    }

    /// 群 + 发言人（记录「谁在群里说的」，检索只按群匹配）。
    pub fn group_by(group: impl Into<String>, user: impl Into<String>) -> Self {
        Self {
            user: Some(user.into()),
            group: Some(group.into()),
            scope: OwnerScope::Group,
        }
    }

    /// 是否全局。
    pub fn is_global(&self) -> bool {
        self.scope.is_global()
    }

    /// id 两侧空白去掉；全空白视为「没有这个维度」。
    ///
    /// 不在这里做「Private 必须有 user」这类判断 —— 那是 `validate` 的事。
    /// 归一化只负责**去掉表示噪声**，不负责**改变语义**：
    /// 一个 map 里同时有「修数据」和「拒数据」两种动作，调用的地方迟早会漏一个。
    pub fn cleaned(mut self) -> Self {
        self.user = clean_ident(self.user);
        self.group = clean_ident(self.group);
        self
    }
}

/// 去空白，全空白 → `None`。
pub(crate) fn clean_ident(v: Option<String>) -> Option<String> {
    v.map(|s| s.trim().to_string()).filter(|s| !s.is_empty())
}

/// 把归属归一成**唯一规范形式**。
///
/// 规则只有一条：`None` 与 `Some(Global)` 等价，统一成 `None`。
/// 其余变体只去空白。
///
/// 为什么不顺手把「Private 但没有 user」也抹成 `None`：
/// 那会把一条「本来想藏起来」的记忆降级成**全局可见** ——
/// 一个 bug 变成一次隐私事故。这种情况必须由 [`Memory::validate`] 报错拦住。
pub fn normalize_owner(owner: Option<MemoryOwner>) -> Option<MemoryOwner> {
    match owner {
        None => None,
        Some(o) if o.is_global() => None,
        Some(o) => Some(o.cleaned()),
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
    pub last_hit_at: i64,
    /// 被召回次数。
    pub hit_count: u32,
    /// 被哪条记忆取代（软删除/演化链）。
    pub superseded_by: Option<String>,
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
            superseded_by: None,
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

    /// 链式设置归属。走 [`normalize_owner`]，`Some(Global)` 会被抹成 `None`。
    pub fn with_owner(mut self, owner: Option<MemoryOwner>) -> Self {
        self.owner = normalize_owner(owner);
        self
    }

    /// 链式设成「某人的私聊记忆」。
    pub fn with_private_owner(mut self, user: impl Into<String>) -> Self {
        self.owner = normalize_owner(Some(MemoryOwner::private(user)));
        self
    }

    /// 链式设成「某个群的记忆」。
    pub fn with_group_owner(mut self, group: impl Into<String>) -> Self {
        self.owner = normalize_owner(Some(MemoryOwner::in_group(group)));
        self
    }

    /// 链式设置来源场景。空对象（两个字段都空）会被抹成 `None` ——
    /// 「来源是空对象」与「不知道来源」在展示上是同一件事，
    /// 存两种形式只会让读侧多一个分支。
    pub fn with_origin(mut self, origin: Option<MemoryOrigin>) -> Self {
        self.origin = origin.filter(|o| !o.is_empty());
        self
    }

    /// 是否全局可见（`owner == None` 或 `Some(Global)`）。
    ///
    /// 两种写法都算全局，因为 [`normalize_owner`] 只保证**写进库**的是规范形式；
    /// 手工构造的结构体字面量绕过了构造函数，这里必须容错。
    pub fn is_global_scope(&self) -> bool {
        match &self.owner {
            None => true,
            Some(o) => o.is_global(),
        }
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
        // 归属的作用域必须与它带的 id 自洽。
        //
        // 这条校验是**隐私防线**，不是数据洁癖：一条 `Private` 却没有 user 的
        // 记忆，在检索侧无法匹配到任何人，只能被当成「谁都不该看」。
        // 但只要有哪条查询路径把「匹配不上」写成「不限制」（一个非常自然的
        // 手滑），它立刻变成**全局可见**。所以宁可在写入时拒绝，
        // 也不要让它进库。
        if let Some(o) = &self.owner {
            match o.scope {
                OwnerScope::Global => {
                    // 全局记忆不该挂 id：那会让「到底算不算私聊」变成未定义。
                    if o.user.is_some() || o.group.is_some() {
                        return Err(CoreError::Invalid(
                            "global 作用域的记忆不该带 user/group（那会变成未定义归属）".into(),
                        ));
                    }
                }
                OwnerScope::Private => {
                    if o.user.as_deref().unwrap_or("").is_empty() {
                        return Err(CoreError::Invalid(
                            "private 作用域的记忆必须有 user".into(),
                        ));
                    }
                }
                OwnerScope::Group => {
                    if o.group.as_deref().unwrap_or("").is_empty() {
                        return Err(CoreError::Invalid("group 作用域的记忆必须有 group".into()));
                    }
                }
            }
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

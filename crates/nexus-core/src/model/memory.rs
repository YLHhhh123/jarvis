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

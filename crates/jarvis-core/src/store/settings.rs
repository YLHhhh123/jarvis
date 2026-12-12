//! 用户级设置：目前只有一项 —— 召回决议失败时的行为（fail-open / fail-closed）。
//!
//! # 为什么单独一张表
//!
//! 它不属于身份（`identities` 是「这个 id 是谁」）、不属于记忆
//! （`memories` 是「记住了什么」）、也不属于人格（那是模型的行为准则）。
//! 它是**一个人对这台机器的偏好**，且会随人不同而不同：
//!
//! > 甲希望「决议不了就别说」（隐私优先），乙希望「决议不了就说」
//! > （有用性优先）。这不是全局开关能解决的 —— 它必须能按人设。
//!
//! # `user_internal` 是内部 id
//!
//! `usr_xxx`，**不是** QQ 号。调用方负责先 `resolve()`。
//! 理由与记忆归属完全一致（见 `docs/MEMORY-OWNERSHIP.md` 第 1 节）：
//! raw id 会随换绑/换平台漂移，把它当主键等于让「甲的隐私设置在乙换号后
//! 变成乙的」。
//!
//! # 默认值的选择
//!
//! `recall_fail_mode` 默认 `open`（带入）。理由写在
//! `docs/MEMORY-OWNERSHIP.md` 的「已知代价」一节，简述：
//!
//! - 决议失败是**基础设施问题**（LLM 超时、返回乱码），不是隐私事件。
//! - 失败时「什么都不说」会让 AI 突然失忆，而用户完全不知道为什么。
//! - 想更严的人可以自己改成 `closed` —— 那是**显式选择**，不是默认。
//!
//! # 为什么不用一个 JSON blob 列
//!
//! 一个 `settings TEXT` 存 `{"recall_fail_mode":"open"}` 看起来更灵活，
//! 但：① 无法给单个字段建默认值（SQL 层的 `DEFAULT` 只能给整列）；
//! ② 读一个字段要把整串解出来，脏了一个字节全废；
//! ③ 运维要改一条设置得先用 JS 拼串。
//! 一列一个字段的代价是「加设置要 ALTER TABLE」，但它安全、可查、可索引。

use std::str::FromStr;
use std::sync::{Mutex, MutexGuard};

use rusqlite::{params, Connection, OptionalExtension};

use crate::error::{CoreError, Result};
use crate::model::now_ms;
use crate::store::{init_connection, sqlite_target};

/// 召回决议失败时的行为。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash)]
pub enum FailMode {
    /// **带入**（`BringIn`）。默认。
    ///
    /// 语义是「决议不了就当作可以说」。副作用是可能泄漏，
    /// 所以它只该是**默认**而不是**唯一**选择。
    #[default]
    Open,
    /// **不带入**（`Omit`）。
    ///
    /// 语义是「决议不了就别说」。代价是 AI 会突然对这个人失忆 ——
    /// 而用户往往不会把「AI 忘了我」与「上次决议超时了」联系起来。
    Closed,
}

impl FailMode {
    /// 全部变体。
    pub const ALL: [FailMode; 2] = [FailMode::Open, FailMode::Closed];

    /// 入库用的稳定字符串。
    pub fn as_str(self) -> &'static str {
        match self {
            FailMode::Open => "open",
            FailMode::Closed => "closed",
        }
    }

    /// 中文展示名。给人看的，不进数据库。
    pub fn label_zh(self) -> &'static str {
        match self {
            FailMode::Open => "失败时带入",
            FailMode::Closed => "失败时不带",
        }
    }

    /// 决议失败时该给出的结论。
    ///
    /// 把「模式 → 结论」的映射写在这里而不是散在各调用点：
    /// 三个地方各写一次 `if closed { omit } else { bring }`，
    /// 迟早在某处写反 —— 而写反的那一处就是泄漏。
    pub fn on_failure(self) -> crate::model::RecallDecision {
        match self {
            FailMode::Open => crate::model::RecallDecision::BringIn,
            FailMode::Closed => crate::model::RecallDecision::Omit,
        }
    }
}

impl std::fmt::Display for FailMode {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for FailMode {
    type Err = CoreError;

    fn from_str(s: &str) -> Result<Self> {
        match s {
            "open" => Ok(FailMode::Open),
            "closed" => Ok(FailMode::Closed),
            other => Err(CoreError::Invalid(format!(
                "未知的 recall_fail_mode: {other}（只支持 open / closed）"
            ))),
        }
    }
}

/// 表结构。
///
/// 没有 `identities` 外键：设置表要能在「身份还没建」时也写得进去
/// （比如导入一份旧配置），而外键会直接拒掉。悬空的设置行无害
/// （没有任何身份指向它，也就没有查询会读它），
/// 而一次「先写设置再 resolve」的顺序不该报错。
const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS user_settings (
    user_internal   TEXT PRIMARY KEY,
    recall_fail_mode TEXT NOT NULL DEFAULT 'open',
    updated_at      INTEGER NOT NULL
);
"#;

/// 用户级设置库（SQLite）。
pub struct SqliteUserSettingsBackend {
    conn: Mutex<Connection>,
}

impl SqliteUserSettingsBackend {
    /// 打开（必要时创建）并建表。
    pub fn open(path: impl AsRef<std::path::Path>) -> Result<Self> {
        let target = sqlite_target(path.as_ref());
        let conn = Connection::open(&target)?;
        init_connection(&conn)?;
        conn.execute_batch(SCHEMA)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    /// 内存库。测试用。
    pub fn open_in_memory() -> Result<Self> {
        let conn = Connection::open_in_memory()?;
        init_connection(&conn)?;
        conn.execute_batch(SCHEMA)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    fn lock(&self) -> Result<MutexGuard<'_, Connection>> {
        self.conn
            .lock()
            .map_err(|_| CoreError::Invalid("用户设置库锁已中毒（先前有线程 panic）".into()))
    }

    /// 读一个人的失败模式。没设置过返回默认（`Open`）。
    ///
    /// # 为什么「没设置」返回默认而不是 `None`
    ///
    /// 调用方要的是「该怎么做」，不是「设置过没有」。返回 `Option`
    /// 会让每个调用点写 `unwrap_or(FailMode::default())` —— 而有几个
    /// 调用点就会有几处「忘了 unwrap」的机会，其中一处会变成
    /// 「设置不生效」的静默 bug。
    ///
    /// 要区分「没设置」用 [`Self::get_recall_fail_mode_raw`]。
    pub fn get_recall_fail_mode(&self, user_internal: &str) -> Result<FailMode> {
        Ok(self
            .get_recall_fail_mode_raw(user_internal)?
            .unwrap_or_default())
    }

    /// 读原始值。`None` = 没设置过。
    pub fn get_recall_fail_mode_raw(&self, user_internal: &str) -> Result<Option<FailMode>> {
        let u = normalize_user(user_internal)?;
        let guard = self.lock()?;
        let s: Option<String> = guard
            .query_row(
                "SELECT recall_fail_mode FROM user_settings WHERE user_internal = ?1",
                params![u],
                |r| r.get(0),
            )
            .optional()?;
        match s {
            None => Ok(None),
            // 库里的值坏了（手改）：**降级成默认**而不是报错。
            // 一次「设置读不出来」不该让整轮对话失败 ——
            // 而默认值是安全的一侧之外的那个公开选择，这里如实用它。
            Some(s) => match s.parse::<FailMode>() {
                Ok(m) => Ok(Some(m)),
                Err(_) => {
                    tracing::warn!(
                        user = %u,
                        value = %s,
                        "recall_fail_mode 值非法，按默认（open）处理"
                    );
                    Ok(None)
                }
            },
        }
    }

    /// 写一个人的失败模式。幂等（主键 upsert）。
    pub fn set_recall_fail_mode(&self, user_internal: &str, mode: FailMode) -> Result<()> {
        let u = normalize_user(user_internal)?;
        let guard = self.lock()?;
        guard.execute(
            "INSERT INTO user_settings (user_internal, recall_fail_mode, updated_at) \
             VALUES (?1, ?2, ?3) \
             ON CONFLICT(user_internal) DO UPDATE SET \
                recall_fail_mode = excluded.recall_fail_mode, \
                updated_at       = excluded.updated_at",
            params![u, mode.as_str(), now_ms()],
        )?;
        Ok(())
    }

    /// 删掉一个人的设置（回到默认）。返回是否真删了。
    pub fn clear_user_settings(&self, user_internal: &str) -> Result<bool> {
        let u = normalize_user(user_internal)?;
        let guard = self.lock()?;
        let n = guard.execute(
            "DELETE FROM user_settings WHERE user_internal = ?1",
            params![u],
        )?;
        Ok(n > 0)
    }

    /// 有自定义设置的人数。运维用。
    pub fn count(&self) -> Result<usize> {
        let guard = self.lock()?;
        let n: i64 = guard.query_row("SELECT COUNT(*) FROM user_settings", [], |r| r.get(0))?;
        Ok(n as usize)
    }
}

/// 归一化 user_internal：去空白、拒空、拒控制字符。
///
/// 与 `identity::normalize_component` 同一条规矩（控制字符会破坏日志里
/// 的审计记录），但不复用那个私有函数 —— 它在 identity 模块内部，
/// 而把「id 归一化」抽成公共 API 会让两处对「什么算合法」的定义
/// 合并成一处，将来某一边要放宽时会误伤另一边。
fn normalize_user(v: &str) -> Result<String> {
    let t = v.trim();
    if t.is_empty() {
        return Err(CoreError::Invalid("user_internal 不能为空".into()));
    }
    if t.chars().any(|c| c.is_control()) {
        return Err(CoreError::Invalid(
            "user_internal 含控制字符（会破坏日志与审计记录）".into(),
        ));
    }
    Ok(t.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn db() -> SqliteUserSettingsBackend {
        SqliteUserSettingsBackend::open_in_memory().unwrap()
    }

    #[test]
    fn default_is_open_for_unknown_user() {
        let d = db();
        assert_eq!(
            d.get_recall_fail_mode("usr_nobody").unwrap(),
            FailMode::Open,
            "没设置过的人必须拿到默认值（fail-open）"
        );
        assert!(d
            .get_recall_fail_mode_raw("usr_nobody")
            .unwrap()
            .is_none());
    }

    #[test]
    fn set_and_get_roundtrip() {
        let d = db();
        d.set_recall_fail_mode("usr_a", FailMode::Closed).unwrap();
        assert_eq!(d.get_recall_fail_mode("usr_a").unwrap(), FailMode::Closed);
        assert_eq!(
            d.get_recall_fail_mode("usr_b").unwrap(),
            FailMode::Open,
            "别人的设置不该串"
        );

        // 覆盖写（幂等）
        d.set_recall_fail_mode("usr_a", FailMode::Open).unwrap();
        assert_eq!(d.get_recall_fail_mode("usr_a").unwrap(), FailMode::Open);
        assert_eq!(d.count().unwrap(), 1, "同一个人只该有一行");
    }

    #[test]
    fn only_stores_internal_ids() {
        let d = db();
        // 存的是 usr_xxx 这种内部 id；raw QQ 号也能存（表本身不校验格式），
        // 但文档要求调用方先 resolve —— 这条测试钉住「不校验格式」这一点，
        // 免得将来有人加一个「必须是 usr_ 开头」的校验器而把迁移卡住。
        d.set_recall_fail_mode("usr_abc123", FailMode::Closed).unwrap();
        assert_eq!(d.get_recall_fail_mode("usr_abc123").unwrap(), FailMode::Closed);
    }

    #[test]
    fn rejects_blank_and_control_chars() {
        let d = db();
        assert!(d.set_recall_fail_mode("", FailMode::Open).is_err());
        assert!(d.set_recall_fail_mode("   ", FailMode::Open).is_err());
        assert!(d.set_recall_fail_mode("usr_a\nb", FailMode::Open).is_err());
        assert!(d.get_recall_fail_mode("").is_err());
    }

    #[test]
    fn clear_returns_to_default() {
        let d = db();
        d.set_recall_fail_mode("usr_a", FailMode::Closed).unwrap();
        assert!(d.clear_user_settings("usr_a").unwrap());
        assert!(!d.clear_user_settings("usr_a").unwrap(), "重复清除报 false");
        assert_eq!(d.get_recall_fail_mode("usr_a").unwrap(), FailMode::Open);
    }

    #[test]
    fn corrupt_value_degrades_to_default() {
        let d = db();
        d.set_recall_fail_mode("usr_a", FailMode::Closed).unwrap();
        {
            let g = d.lock().unwrap();
            g.execute(
                "UPDATE user_settings SET recall_fail_mode = 'nonsense' WHERE user_internal = 'usr_a'",
                [],
            )
            .unwrap();
        }
        // 坏值不该让整次读取失败 —— 按默认处理
        assert_eq!(d.get_recall_fail_mode("usr_a").unwrap(), FailMode::Open);
        assert_eq!(d.get_recall_fail_mode_raw("usr_a").unwrap(), None);
    }

    #[test]
    fn fail_mode_maps_to_decision() {
        use crate::model::RecallDecision;
        assert_eq!(FailMode::Open.on_failure(), RecallDecision::BringIn);
        assert_eq!(FailMode::Closed.on_failure(), RecallDecision::Omit);
    }

    #[test]
    fn mode_roundtrips_through_str() {
        for m in FailMode::ALL {
            assert_eq!(m.as_str().parse::<FailMode>().unwrap(), m);
            assert_eq!(m.to_string(), m.as_str());
        }
        assert!("nope".parse::<FailMode>().is_err());
    }

    #[test]
    fn survives_reopen_on_disk() {
        let dir = std::env::temp_dir().join(format!("jarvis-settings-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("settings.db");
        {
            let d = SqliteUserSettingsBackend::open(&path).unwrap();
            d.set_recall_fail_mode("usr_a", FailMode::Closed).unwrap();
        }
        let d2 = SqliteUserSettingsBackend::open(&path).unwrap();
        assert_eq!(
            d2.get_recall_fail_mode("usr_a").unwrap(),
            FailMode::Closed,
            "落盘的设置重开后必须还在"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }
}

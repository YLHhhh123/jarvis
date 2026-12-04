//! 配置结构。
//!
//! 设计取舍：
//!
//! 1. **全部字段有默认值**。内核要能「零配置启动」——
//!    一个必须先写配置文件才能跑的存储层，在容器/测试环境里是负担。
//! 2. **单位写进字段名**（`_ms` / `_secs`）。Python 版最贵的 bug 之一
//!    就是把毫秒塞进秒的字段，排查了两天。
//! 3. **不解析环境变量**。配置来源由上层决定（CLI / 环境 / 文件），
//!    这里只负责结构与校验，保证「同一份配置在任何入口下行为一致」。

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};

use crate::error::{CoreError, Result};

/// 顶层配置。
///
/// `Default` 由 derive 生成：三个子结构各自有手写的 `Default`
/// （因为它们的默认值不是「零值」，而是有业务含义的数值），
/// 到这里只需逐字段调用即可，手写反而容易漏字段。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct Config {
    /// 存储相关。
    pub storage: StorageConfig,
    /// 记忆相关。
    pub memory: MemoryConfig,
    /// 人格相关。
    pub persona: PersonaConfig,
}

/// 存储位置与数据库行为。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct StorageConfig {
    /// 数据目录。记忆库与人格库都放这里。
    ///
    /// 用 `PathBuf` 而不是 `String`：Windows 下的反斜杠与非法 UTF-8 路径
    /// 一旦进了 `String` 就没法安全还原。
    pub data_dir: PathBuf,
    /// 记忆库文件名（相对 `data_dir`）。
    pub memory_db: String,
    /// 人格库文件名（相对 `data_dir`）。
    pub persona_db: String,
    /// SQLite `busy_timeout`，毫秒。
    ///
    /// 为什么需要：WAL 下写写仍然串行，两个进程（内核 + 运维脚本）
    /// 同时写会立即 `SQLITE_BUSY`。给一个等待窗口比直接失败友好。
    pub busy_timeout_ms: u64,
}

impl Default for StorageConfig {
    fn default() -> Self {
        Self {
            data_dir: PathBuf::from("./data"),
            memory_db: "memories.db".to_string(),
            persona_db: "persona.db".to_string(),
            busy_timeout_ms: 5_000,
        }
    }
}

impl StorageConfig {
    /// 记忆库完整路径。
    pub fn memory_path(&self) -> PathBuf {
        self.data_dir.join(&self.memory_db)
    }

    /// 人格库完整路径。
    pub fn persona_path(&self) -> PathBuf {
        self.data_dir.join(&self.persona_db)
    }
}

/// 记忆行为参数。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct MemoryConfig {
    /// 记忆后端名（`sqlite` | `memory`，或注册表里注册的自定义名字）。
    ///
    /// **缺省 `sqlite`**：不写这一项时行为与抽取 trait 之前逐字相同，
    /// 老配置文件不需要改一个字。
    ///
    /// 这一项只决定「用哪个实现」；库文件放哪儿由 `storage.memory_db`
    /// （核心配置）或上层配置（如 jarvis 的 `memory.db_path`）决定，
    /// 两者通过 [`MemoryConfig::store_config`] 汇合。
    pub backend: String,
    /// 单条记忆正文的软上限（字符数）。超长会被拒绝而不是静默截断 ——
    /// 截断后的记忆在向量空间里会指向错误语义，比没有更危险。
    pub max_content_chars: usize,
    /// 默认单次召回条数。
    pub recall_limit: usize,
    /// 时效衰减半衰期（天）。用于召回打分。
    ///
    /// 30 天是个务实的起点：短于此，上周的偏好就忘了；
    /// 长于此，两年前的临时结论还在干扰判断。
    pub decay_half_life_days: f32,
    /// 未命中记忆的淘汰阈值（天）。`0` 表示不淘汰。
    pub forget_after_days: u32,
}

impl Default for MemoryConfig {
    fn default() -> Self {
        Self {
            backend: crate::store::DEFAULT_BACKEND.to_string(),
            max_content_chars: 8_000,
            recall_limit: 8,
            decay_half_life_days: 30.0,
            forget_after_days: 0,
        }
    }
}

impl MemoryConfig {
    /// 把行为配置 + 一个库路径汇成构造配置。
    ///
    /// 为什么需要这一步：`MemoryConfig` 描述「记忆怎么工作」，
    /// 而构造一个后端需要的是「用哪个实现 + 库放哪儿」。后者里的路径
    /// 在核心配置里是 `StorageConfig.memory_db`，在上层配置里是
    /// `memory.db_path` —— 两种来源都得能汇进来，所以路径作为参数传入。
    pub fn store_config(&self, db_path: impl Into<std::path::PathBuf>) -> crate::store::StoreConfig {
        crate::store::StoreConfig::new(self.backend.clone(), db_path)
    }
}

/// 人格行为参数。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct PersonaConfig {
    /// 当前使用的人格 id。
    pub active_id: String,
    /// 是否在每次组装人格前强制校验哈希。
    ///
    /// 默认 `true`。关掉它能省一次 sha256（几十微秒），
    /// 代价是篡改检测失效 —— 这种取舍不该由性能决定。
    pub verify_on_compose: bool,
    /// 启动时若核心人格缺失，是否自动导入 `bootstrap_core`。
    pub bootstrap_if_missing: bool,
    /// 引导用核心人格文本。仅在 `bootstrap_if_missing` 为真时使用。
    pub bootstrap_core: String,
}

impl Default for PersonaConfig {
    fn default() -> Self {
        Self {
            active_id: crate::model::CORE_PERSONA_ID.to_string(),
            verify_on_compose: true,
            bootstrap_if_missing: false,
            bootstrap_core: String::new(),
        }
    }
}

impl Config {
    /// 全部默认值。
    pub fn new() -> Self {
        Self::default()
    }

    /// 从 TOML/JSON 之外的任意 serde 格式加载。
    ///
    /// 为什么不直接依赖 toml：本 crate 的依赖表里没有它，
    /// 而配置文件格式是上层的选择（可能是 JSON、可能是数据库里的行）。
    /// 这里只提供「从字符串解析」，格式由调用方用对应 crate 转成 `Config`。
    pub fn from_json(s: &str) -> Result<Self> {
        let c: Config = serde_json::from_str(s)?;
        c.validate()?;
        Ok(c)
    }

    /// 序列化成 JSON（pretty）。
    pub fn to_json(&self) -> Result<String> {
        Ok(serde_json::to_string_pretty(self)?)
    }

    /// 从文件读取。文件不存在时返回默认配置而不是报错 ——
    /// 「首次启动没有配置文件」是正常路径。
    pub fn load(path: impl AsRef<Path>) -> Result<Self> {
        let path = path.as_ref();
        if !path.exists() {
            tracing::info!(path = %path.display(), "配置文件不存在，使用默认配置");
            return Ok(Self::default());
        }
        let s = std::fs::read_to_string(path)?;
        let c: Config = serde_json::from_str(&s)?;
        c.validate()?;
        Ok(c)
    }

    /// 写入文件。父目录会自动创建。
    pub fn save(&self, path: impl AsRef<Path>) -> Result<()> {
        let path = path.as_ref();
        if let Some(parent) = path.parent() {
            if !parent.as_os_str().is_empty() {
                std::fs::create_dir_all(parent)?;
            }
        }
        let s = serde_json::to_string_pretty(self)?;
        std::fs::write(path, s)?;
        Ok(())
    }

    /// 做一次语义校验。**范围检查放在这里而不是字段类型里**，
    /// 因为 serde 无法表达 `> 0` 这类约束，而 0 值会在运行时变成除零。
    pub fn validate(&self) -> Result<()> {
        if self.storage.memory_db.trim().is_empty() {
            return Err(CoreError::Invalid("storage.memory_db 不能为空".into()));
        }
        if self.storage.persona_db.trim().is_empty() {
            return Err(CoreError::Invalid("storage.persona_db 不能为空".into()));
        }
        if self.storage.busy_timeout_ms == 0 {
            return Err(CoreError::Invalid(
                "storage.busy_timeout_ms 必须 > 0（0 会立即 SQLITE_BUSY）".into(),
            ));
        }
        if self.memory.backend.trim().is_empty() {
            // 空串不是「用默认」，而是明确写坏了（`backend = ""`）。
            // 静默回退成 sqlite 会让「我配了 memory 却没生效」这种故障查很久。
            return Err(CoreError::Invalid(
                "memory.backend 不能为空（留空请整项不写，缺省是 sqlite）".into(),
            ));
        }
        if self.memory.max_content_chars == 0 {
            return Err(CoreError::Invalid(
                "memory.max_content_chars 必须 > 0".into(),
            ));
        }
        if self.memory.recall_limit == 0 {
            return Err(CoreError::Invalid("memory.recall_limit 必须 > 0".into()));
        }
        // 半衰期必须是正的**有限**数：衰减公式是 exp(-age/half_life)。
        // 用 `is_finite() + > 0.0` 而不是 `!(x > 0.0)`：
        // 后者对 NaN 返回 true（拦住 NaN 是对的），但读起来要靠反向推理；
        // 而且显式写出 is_finite 才明确表达「Inf 也不行」——
        // Inf 会让 exp(-age/Inf) = exp(-0) = 1，即「永不衰减」，与配置意图相反。
        let hl = self.memory.decay_half_life_days;
        if !hl.is_finite() || hl <= 0.0 {
            return Err(CoreError::Invalid(format!(
                "memory.decay_half_life_days 必须是正的有限数，实际 {hl}"
            )));
        }
        if self.persona.active_id.trim().is_empty() {
            return Err(CoreError::Invalid("persona.active_id 不能为空".into()));
        }
        if self.persona.bootstrap_if_missing && self.persona.bootstrap_core.trim().is_empty() {
            return Err(CoreError::Invalid(
                "persona.bootstrap_if_missing 为真时必须提供 bootstrap_core".into(),
            ));
        }
        Ok(())
    }

    /// 确保数据目录存在。
    ///
    /// 显式调用而不是在 `open` 里隐式创建：读配置的路径不该有副作用。
    pub fn ensure_dirs(&self) -> Result<()> {
        std::fs::create_dir_all(&self.storage.data_dir)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn defaults_are_valid() {
        let c = Config::default();
        assert!(c.validate().is_ok());
        assert_eq!(c.persona.active_id, "default");
        assert!(c.persona.verify_on_compose, "默认必须开启完整性校验");
        assert_eq!(c.memory.recall_limit, 8);
    }

    #[test]
    fn paths_join_under_data_dir() {
        // 用 PathBuf::join 构造期望值，而不是硬编码 "A:\DSH\..."。
        //
        // 原版写死了 Windows 路径，Linux 上必然失败 —— 这是「测试假设了平台」
        // 而不是「代码有问题」。路径拼接本身用 Path::join，天然跨平台，
        // 测试也应该跟着跨平台。
        let base = if cfg!(windows) {
            PathBuf::from(r"A:\DSH\jarvis\data")
        } else {
            PathBuf::from("/tmp/jarvis/data")
        };
        let c = StorageConfig {
            data_dir: base.clone(),
            ..Default::default()
        };

        assert_eq!(c.memory_path(), base.join("memories.db"));
        assert_eq!(c.persona_path(), base.join("persona.db"));

        // 再验一层：结果必须是相对于 data_dir 的直接子文件，
        // 不能出现「../」逃逸（路径拼错时的典型症状）。
        for p in [c.memory_path(), c.persona_path()] {
            assert_eq!(
                p.parent(),
                Some(base.as_path()),
                "文件应直接位于 data_dir 下: {}",
                p.display()
            );
        }
    }

    #[test]
    fn json_roundtrip_preserves_everything() {
        let mut c = Config::default();
        c.storage.busy_timeout_ms = 1234;
        c.memory.decay_half_life_days = 7.5;
        c.persona.bootstrap_if_missing = true;
        c.persona.bootstrap_core = "你是助手".into();

        let s = c.to_json().unwrap();
        let back = Config::from_json(&s).unwrap();
        assert_eq!(c, back);
    }

    #[test]
    fn missing_fields_fall_back_to_defaults() {
        // 只给一个字段，其余应取默认 —— 这让「配置升级」不必改写老文件。
        let c = Config::from_json(r#"{"memory":{"recall_limit":3}}"#).unwrap();
        assert_eq!(c.memory.recall_limit, 3);
        assert_eq!(c.storage.busy_timeout_ms, 5_000);
        assert_eq!(c.persona.active_id, "default");
    }

    #[test]
    fn memory_backend_defaults_to_sqlite() {
        // 向后兼容的基石：不写 backend 时必须是 sqlite，
        // 而不是「随便挑一个」或空串。
        let c = Config::default();
        assert_eq!(c.memory.backend, "sqlite");
        assert_eq!(c.memory.backend, crate::store::DEFAULT_BACKEND);
    }

    #[test]
    fn backend_survives_json_roundtrip_and_old_files_still_load() {
        let mut c = Config::default();
        c.memory.backend = "memory".into();
        let s = c.to_json().unwrap();
        assert_eq!(Config::from_json(&s).unwrap().memory.backend, "memory");

        // 老配置文件（没有 backend 这一项）必须还能读，且退到 sqlite
        let old = Config::from_json(r#"{"memory":{"recall_limit":5}}"#).unwrap();
        assert_eq!(old.memory.backend, "sqlite", "老配置应自动落到 sqlite");
        assert_eq!(old.memory.recall_limit, 5);
    }

    #[test]
    fn empty_backend_is_rejected() {
        // 空串是写坏了，不是「用默认」——静默回退会让配错的部署查很久。
        let c = Config::from_json(r#"{"memory":{"backend":""}}"#);
        assert!(c.is_err());
    }

    #[test]
    fn store_config_carries_backend_and_path() {
        let mut c = Config::default();
        c.memory.backend = "memory".into();
        let sc = c.memory.store_config("jarvis-data/x.db");
        assert_eq!(sc.backend, "memory");
        assert_eq!(sc.db_path.to_string_lossy(), "jarvis-data/x.db");
    }
    #[test]
    fn rejects_zero_valued_division_risks() {
        let mut c = Config::default();
        c.storage.busy_timeout_ms = 0;
        assert!(c.validate().is_err());

        let mut c = Config::default();
        c.memory.decay_half_life_days = 0.0;
        assert!(c.validate().is_err());

        let mut c = Config::default();
        c.memory.recall_limit = 0;
        assert!(c.validate().is_err());
    }

    #[test]
    fn bootstrap_requires_core_text() {
        let mut c = Config::default();
        c.persona.bootstrap_if_missing = true;
        assert!(
            c.validate().is_err(),
            "开了引导却没给文本，启动时会静默无人格"
        );
        c.persona.bootstrap_core = "人格".into();
        assert!(c.validate().is_ok());
    }

    #[test]
    fn load_returns_default_when_absent() {
        let p =
            std::env::temp_dir().join(format!("jarvis-cfg-absent-{}.json", uuid::Uuid::new_v4()));
        let c = Config::load(&p).unwrap();
        assert_eq!(c, Config::default());
    }

    #[test]
    fn save_and_load_roundtrip() {
        let dir = std::env::temp_dir().join(format!("jarvis-cfg-{}", uuid::Uuid::new_v4()));
        let path = dir.join("nested").join("config.json");

        let mut c = Config::default();
        c.memory.recall_limit = 5;
        c.save(&path).unwrap(); // 父目录应被创建
        assert!(path.exists());

        let back = Config::load(&path).unwrap();
        assert_eq!(back.memory.recall_limit, 5);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn ensure_dirs_creates_data_dir() {
        let dir = std::env::temp_dir().join(format!("jarvis-dirs-{}", uuid::Uuid::new_v4()));
        let c = Config {
            storage: StorageConfig {
                data_dir: dir.clone(),
                ..Default::default()
            },
            ..Default::default()
        };
        c.ensure_dirs().unwrap();
        assert!(dir.is_dir());
        let _ = std::fs::remove_dir_all(&dir);
    }
}

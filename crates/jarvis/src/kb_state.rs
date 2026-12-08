//! 知识库的进程级外壳：把配置变成可用的 [`KbService`]，并持有它。
//!
//! # 为什么需要这一层（而不是直接在 handler 里 `KbService::new`）
//!
//! 三个理由，每一个都对应一次真实的踩坑：
//!
//! 1. **嵌入客户端必须复用**。`Embedder` 内部持有 `reqwest::Client`
//!    （连接池、DNS 缓存、TLS 会话）。每次请求新建一个，等于每次上传都
//!    重新握手 —— 上传 5 块就是 5 次 TCP 建连。
//! 2. **SQLite 连接必须唯一**。`SqliteKbBackend` 内部是
//!    `Mutex<Connection>`，打开两次同一个文件会得到两个连接，
//!    而 SQLite 的写锁是跨连接的 —— 表现为偶发的 `database is locked`。
//! 3. **启动期就要知道能不能用**。用户在 `[knowledge] enabled = true` 之后
//!    唯一想确认的就是「真的开起来了吗」。把探测放在启动期并打一行日志，
//!    比等第一次上传失败再去翻代码好得多。
//!
//! # 「关闭」不是一个空实现
//!
//! `KbState::Disabled` 与「开着一个空库」是两回事：前者不建文件、
//! 不注册工具、HTTP 端点返回 503；后者会建一个 0 字节的 `knowledge.db`
//! 并让 `list_knowledge` 返回「还没有文档」。混成一种会让「没开」
//! 看起来像「开了但空的」—— 用户会去查「为什么文档传不上去」。

use std::path::PathBuf;
use std::sync::Arc;

use jarvis_core::kb::service::KbService;
use jarvis_core::store::kb::{KbBackend, SqliteKbBackend};
use jarvis_core::vector::{EmbedConfig, Embedder};

use crate::config_file::{AppConfig, KnowledgeSection};

/// 知识库的运行时状态。
#[derive(Clone)]
pub enum KbState {
    /// 未启用。HTTP 端点回 503，工具不注册。
    Disabled,
    /// 已启用。
    Ready(Arc<KbService>),
}

impl KbState {
    /// 取服务。未启用时返回 `None`。
    pub fn service(&self) -> Option<&Arc<KbService>> {
        match self {
            KbState::Disabled => None,
            KbState::Ready(s) => Some(s),
        }
    }

    /// 是否可用。
    pub fn is_enabled(&self) -> bool {
        matches!(self, KbState::Ready(_))
    }

    /// 供 `/v1/health` 回报的一句话摘要。
    ///
    /// 关闭时也要有一句话（「未启用」），而不是不出现这个字段 ——
    /// 缺字段与「关闭」在日志里看起来一样。
    pub fn describe(&self) -> String {
        match self {
            KbState::Disabled => "未启用".to_string(),
            KbState::Ready(s) => {
                let stats = match s.stats() {
                    Ok(st) => format!(
                        "{} 份文档 / {} 块（已嵌入 {}）",
                        st.documents, st.chunks, st.embedded_chunks
                    ),
                    Err(e) => format!("统计读取失败：{e}"),
                };
                if s.search_available() {
                    format!("{stats}，语义检索可用")
                } else {
                    format!("{stats}，语义检索不可用（未配嵌入）")
                }
            }
        }
    }
}

impl std::fmt::Debug for KbState {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&format!("KbState({})", self.describe()))
    }
}

/// 启动期构造知识库状态。
///
/// # 失败策略：降级而不是拒绝启动
///
/// 库打不开（路径不可写、磁盘满、文件被别的进程锁住）时返回
/// `KbState::Disabled` 并打一条 `error!`，而不是让整个进程起不来。
///
/// 理由：知识库是**可选能力**。主对话、执行部、记忆都能正常工作，
/// 而一个只影响「能不能查文档」的故障把整个助手拖下线，代价不对等。
/// 但必须留痕 —— 静默降级会让用户以为知识库开着却什么都查不到。
pub fn build(cfg: &AppConfig, data_dir: &std::path::Path) -> KbState {
    if !cfg.knowledge.enabled {
        tracing::info!("知识库未启用（[knowledge] enabled = false 或缺节）");
        return KbState::Disabled;
    }

    // 嵌入凭据缺失**不**阻止知识库启用：上传 / 列表 / 按序读全文都不需要
    // 向量，只有语义检索需要。把「只能看不能查」做成一等状态，
    // 比整块关掉更有用（用户可以照常整理文档，等配好 key 再补嵌）。
    let embedder = make_embedder(cfg);

    match try_build(&cfg.knowledge, data_dir, embedder) {
        Ok(svc) => {
            let stats = svc.stats().unwrap_or_default();
            tracing::info!(
                documents = stats.documents,
                chunks = stats.chunks,
                embedded = stats.embedded_chunks,
                search = svc.search_available(),
                "知识库已启用"
            );
            if stats.chunks > 0 && stats.embedded_chunks == 0 && svc.search_available() {
                // 有分块但一条向量都没有：多半是上次嵌入服务挂着时传的。
                tracing::warn!(
                    "知识库有 {} 个分块但一条向量都没有，语义检索会一直返空。\
                     嵌入服务恢复后可调 POST /v1/kb/documents/{{id}}/reembed 补嵌",
                    stats.chunks
                );
            }
            KbState::Ready(Arc::new(svc))
        }
        Err(e) => {
            tracing::error!(
                error = %e,
                "知识库启用失败，已降级为「未启用」（其余能力不受影响）"
            );
            KbState::Disabled
        }
    }
}

/// 真正构造。抽出成独立函数让测试能直接断言错误路径。
fn try_build(
    section: &KnowledgeSection,
    data_dir: &std::path::Path,
    embedder: Option<Arc<Embedder>>,
) -> Result<KbService, String> {
    let db_path: PathBuf = section.resolved_db_path(data_dir);

    // 父目录必须存在：`SqliteKbBackend::open` 刻意不自动建目录
    // （静默建目录会把「路径写错」变成「在奇怪的地方生成了一个空库」）。
    // 但这里我们是**调用方**，知道用户想要的是「放在 data_dir 下」，
    // 所以由我们建。
    if let Some(parent) = db_path.parent() {
        if !parent.as_os_str().is_empty() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("创建知识库目录 {} 失败：{e}", parent.display()))?;
        }
    }

    let backend: Arc<dyn KbBackend> = Arc::new(
        SqliteKbBackend::open(&db_path)
            .map_err(|e| format!("打开知识库 {} 失败：{e}", db_path.display()))?,
    );

    let (target, overlap) = section.chunking();
    Ok(KbService::new(
        backend,
        embedder,
        target,
        overlap,
        section.top_k_or_default(),
    ))
}

/// 按 `[embedding]` 造嵌入客户端。凭据缺失时返回 `None`（不是错误）。
///
/// 与记忆层用**同一条** `[embedding]` 配置。不另开一节的理由：
/// 同一部署里配两个嵌入端点毫无意义，而分开配会让
/// 「改了 embedding.base_url 但知识库还用旧的」成为可能。
fn make_embedder(cfg: &AppConfig) -> Option<Arc<Embedder>> {
    let key = cfg.embedding.api_key.trim();
    if key.is_empty() {
        tracing::warn!(
            "知识库已启用但未配置嵌入凭据（[embedding] api_key / JARVIS_EMBED_KEY）：\
             文档可以上传与查看，但语义检索不可用"
        );
        return None;
    }
    let ec = EmbedConfig::new(&cfg.embedding.base_url, key)
        .with_model(&cfg.embedding.model)
        .with_batch_size(cfg.embedding.batch_size)
        .with_timeout(std::time::Duration::from_secs(cfg.embedding.timeout_seconds));
    match Embedder::new(ec) {
        Ok(e) => Some(Arc::new(e)),
        Err(e) => {
            tracing::error!(error = %e, "构造嵌入客户端失败，知识库退化为「只能看不能查」");
            None
        }
    }
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    struct TempDir(PathBuf);

    impl TempDir {
        fn new(tag: &str) -> Self {
            let p = std::env::temp_dir().join(format!(
                "jarvis-kbstate-{tag}-{}",
                uuid::Uuid::new_v4()
            ));
            std::fs::create_dir_all(&p).unwrap();
            Self(p)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn disabled_by_default_matches_config_default() {
        // `AppConfig::default()` 的 knowledge.enabled 必须是 false，
        // 否则所有现部署升级后都会自动建库。
        let cfg = AppConfig::default();
        assert!(!cfg.knowledge.enabled);
        let dir = TempDir::new("off");
        let st = build(&cfg, &dir.0);
        assert!(!st.is_enabled());
        assert_eq!(st.describe(), "未启用");
        assert!(st.service().is_none());
        // 关闭时不该建库文件。
        assert!(
            !dir.0.join("knowledge.db").exists(),
            "关闭状态下不该创建 databas 文件"
        );
    }

    #[test]
    fn enabled_creates_db_and_reports_stats() {
        let dir = TempDir::new("on");
        let mut cfg = AppConfig::default();
        cfg.knowledge.enabled = true;
        // 没有嵌入 key → 语义检索不可用，但存储可用。
        cfg.embedding.api_key.clear();

        let st = build(&cfg, &dir.0);
        assert!(st.is_enabled(), "启用后应构造成功");
        assert!(dir.0.join("knowledge.db").exists(), "应建出库文件");

        let svc = st.service().expect("应有服务");
        assert_eq!(svc.stats().unwrap().documents, 0);
        assert!(!svc.search_available(), "没配 key 时检索不可用");
        assert!(st.describe().contains("语义检索不可用"), "{}", st.describe());
    }

    #[test]
    fn empty_db_path_goes_under_data_dir() {
        let dir = TempDir::new("default-path");
        let s = KnowledgeSection {
            enabled: true,
            db_path: String::new(),
            ..Default::default()
        };
        assert_eq!(s.resolved_db_path(&dir.0), dir.0.join("knowledge.db"));
    }

    #[test]
    fn explicit_db_path_is_honoured() {
        let dir = TempDir::new("explicit");
        let s = KnowledgeSection {
            enabled: true,
            db_path: "custom/kb.sqlite".into(),
            ..Default::default()
        };
        assert_eq!(
            s.resolved_db_path(&dir.0),
            dir.0.join("custom/kb.sqlite"),
            "相对路径应相对 data_dir 展开"
        );
    }

    #[test]
    fn absolute_db_path_is_kept() {
        let dir = TempDir::new("abs");
        let other = if cfg!(windows) { r"C:\kb\k.db" } else { "/tmp/k.db" };
        let s = KnowledgeSection {
            enabled: true,
            db_path: other.into(),
            ..Default::default()
        };
        assert_eq!(s.resolved_db_path(&dir.0), PathBuf::from(other));
    }

    #[test]
    fn chunking_zero_means_default() {
        let s = KnowledgeSection {
            chunk_target: 0,
            chunk_overlap: 0,
            ..Default::default()
        };
        let (t, o) = s.chunking();
        assert_eq!(t, jarvis_core::kb::DEFAULT_CHUNK_TARGET);
        assert_eq!(o, jarvis_core::kb::DEFAULT_CHUNK_OVERLAP);
    }

    #[test]
    fn top_k_zero_becomes_one() {
        let s = KnowledgeSection {
            top_k: 0,
            ..Default::default()
        };
        assert_eq!(s.top_k_or_default(), 1);
    }

    #[test]
    fn unwritable_db_path_degrades_instead_of_panicking() {
        // 关键行为：库打不开时返回 Disabled，不 panic、不阻断启动。
        let mut cfg = AppConfig::default();
        cfg.knowledge.enabled = true;
        // 用一个把父路径占成**文件**的位置，create_dir_all 必然失败。
        let dir = TempDir::new("unwritable");
        let blocker = dir.0.join("blocker");
        std::fs::write(&blocker, b"x").unwrap();
        cfg.knowledge.db_path = blocker.join("kb.db").to_string_lossy().into_owned();

        let st = build(&cfg, &dir.0);
        assert!(
            !st.is_enabled(),
            "库打不开时必须降级为未启用，而不是让进程起不来"
        );
    }
}

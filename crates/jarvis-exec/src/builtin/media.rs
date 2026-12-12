//! 媒体下载后端：把 `http(s)` 地址落到**沙箱允许的目录**里的一条文件。
//!
//! # 为什么它在执行部，而不是内核或宿主
//!
//! | 候选 | 为什么不行 |
//! |---|---|
//! | 宿主（Python） | 它跑在插件沙箱里，`target_path` 会绕开执行部的路径策略 —— 等于给每个插件进程一份无约束的文件写权限 |
//! | 内核 | 内核的职责是决策，它刻意不持有网络与文件系统（`PlatformCall` 那条链也是转给执行部） |
//! | 适配器 | 适配器是**平台 API 的客户端**，它对「本地磁盘」一无所知 |
//!
//! 执行部是唯一同时具备「网络」与「受约束的文件系统」的一层，所以它在
//! `builtin/` 下作为第四类能力（`local` / `mcp` / `adapter` 之外）。
//!
//! # 它为什么**不是** `ExecBackend`
//!
//! 三个 `ExecBackend` 的共同点是「接一个 `TaskRequest`，跑，逐阶段汇报」。
//! 媒体下载没有这些：它由 `Frame::MediaDownload` 直接驱动（一问一答），
//! 没有 objective / constraints / deadline，也不需要四阶段。
//!
//! 更实际的理由：`BackendRegistry` 会把各后端的能力**取最小值**汇总进
//! `Ready` 帧。一个 `max_concurrent = 1` 的非任务后端会让整个执行部
//! 自报「只能并发 1」，而它根本不占并发槽 —— 那是一次静默的能力退化。
//! 所以它由 `ExecServer` 直接持有（`with_media`），不进注册表。
//!
//! # 三道安全边界
//!
//! 1. **路径**：`target_path` 必须落在 `root` 之内。`..` 一律拒绝（不做
//!    「计算后判断」——`..` 本身就是可疑输入，参考 `sandbox.rs` 的白名单
//!    口径）；父目录会被 `canonicalize` 复核，于是符号链接跳不出去。
//! 2. **大小**：边下边数，超过 `max_bytes` 立刻中断 —— 不是下完再判，
//!    否则一个 10 GB 的地址能先把磁盘写满。
//! 3. **时间**：整次下载一个总预算，超时即放弃并删掉半成品。
//!
//! # 原子写
//!
//! 先写 `<target>.part-<随机>`，成功后再 `rename`。两个好处：
//! - 失败/超时时磁盘上不会留一个「看起来能用、其实是半个文件」的缓存；
//! - `rename` 不会跟随目标位置上的符号链接（直接写会），于是
//!   「目标是个指向 `/etc/passwd` 的链接」这条绕过路径不存在。

use std::path::{Component, Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use jarvis_proto::{MediaDownloadRequest, PlatformResultFrame};

/// 单次下载的字节上限。
///
/// 16 MiB 的依据：`host_api` 里唯一的使用场景是**缓存头像**（几十到几百 KB）。
/// 给到 16 MiB 已经覆盖高质量图片与短音频，同时让「误传一个视频地址」在
/// 写满磁盘之前就被拦住。
pub const MAX_MEDIA_BYTES: usize = 16 * 1024 * 1024;

/// 单次下载的时间上限（整次，不是每个 chunk）。
///
/// 与 `adapter::DEFAULT_ACTION_TIMEOUT`（15 秒）分开：下载是搬字节，
/// 慢网下一张 2 MB 的图可能真要十几秒。30 秒是「人还愿意等」的上限。
pub const DEFAULT_MEDIA_TIMEOUT: Duration = Duration::from_secs(30);

/// 下载失败的原因。**每一种都带可读文本**，会进 `HostResult.error`。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MediaError {
    /// URL 不合法（非 http/https、没有 host）。
    BadUrl { url: String, reason: String },
    /// `target_path` 不被允许（越界、含 `..`、指向目录）。
    ForbiddenPath { path: String, reason: String },
    /// 超过字节上限。
    TooLarge { limit: usize, got: usize },
    /// 超时。
    Timeout { millis: u64 },
    /// 对端回了非 2xx。
    Status { status: u16 },
    /// 传输层失败（DNS / 拒绝 / 中途断开）。
    Transport { reason: String },
    /// 本地文件系统失败。
    Io { path: String, reason: String },
}

impl std::fmt::Display for MediaError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            MediaError::BadUrl { url, reason } => {
                write!(f, "地址不合法 {url:?}: {reason}")
            }
            MediaError::ForbiddenPath { path, reason } => {
                write!(f, "目标路径不允许 {path:?}: {reason}")
            }
            MediaError::TooLarge { limit, got } => write!(
                f,
                "媒体超过上限（{got} > {limit} 字节）；不落盘，已中断下载"
            ),
            MediaError::Timeout { millis } => write!(f, "下载超时（{millis}ms）"),
            MediaError::Status { status } => write!(f, "下载地址返回 HTTP {status}"),
            MediaError::Transport { reason } => write!(f, "下载失败: {reason}"),
            MediaError::Io { path, reason } => write!(f, "写本地文件失败 {path}: {reason}"),
        }
    }
}

impl std::error::Error for MediaError {}

impl MediaError {
    /// 环境/配置问题的错误码，进 `HostResult` 时保持稳定文本便于检索。
    fn code(&self) -> &'static str {
        match self {
            MediaError::BadUrl { .. } => "bad_url",
            MediaError::ForbiddenPath { .. } => "forbidden_path",
            MediaError::TooLarge { .. } => "too_large",
            MediaError::Timeout { .. } => "timeout",
            MediaError::Status { .. } => "status",
            MediaError::Transport { .. } => "transport",
            MediaError::Io { .. } => "io",
        }
    }
}

/// 取字节的来源。抽成 trait 是为了让「大小上限 / 路径 / 原子写」这三条
/// 能在**不起网络**的情况下被穷举测试（见文件末尾的测试）。
#[async_trait::async_trait]
pub trait MediaFetcher: Send + Sync {
    /// 取回整个响应体。**实现必须边读边数，超过 `max_bytes` 立刻中断**。
    async fn fetch(
        &self,
        url: &str,
        max_bytes: usize,
        timeout: Duration,
    ) -> Result<Vec<u8>, MediaError>;
}

/// 真的走网络（`reqwest` + rustls，支持 `http://` 与 `https://`）。
///
/// # 为什么这里用 reqwest，而适配器客户端是手写 HTTP
///
/// `adapter/client.rs` 的模块头解释过它为什么不拉 reqwest：那一个 POST
/// 永远打在回环或内网，不需要 TLS。下载**不是**那个场景：插件给的
/// `url` 就是任意外部地址（头像 CDN、图床），https 是常态。手写 TLS
/// 是把「证书链校验、SNI、ALPN」三件事各写一遍，那不是这个模块该做的。
///
/// 代价是 `jarvis-exec` 的依赖树变大（TLS 栈）。这是有意的取舍，且它
/// 已经被 `jarvis-brain` 拉进工作区了，不新增一棵树。
pub struct HttpFetcher {
    client: reqwest::Client,
}

impl std::fmt::Debug for HttpFetcher {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // `reqwest::Client` 不实现 Debug；它的内部状态（连接池）对排查无用。
        f.write_str("HttpFetcher")
    }
}

impl HttpFetcher {
    pub fn new() -> Self {
        // 客户端级超时留空：真正的预算是每次调用的总预算（见 `fetch`），
        // 在这里写死会让「小文件快速失败、大文件被误杀」两件事混在一起。
        Self {
            client: reqwest::Client::builder()
                .user_agent(concat!("jarvis-exec/", env!("CARGO_PKG_VERSION")))
                .build()
                .unwrap_or_default(),
        }
    }
}

impl Default for HttpFetcher {
    fn default() -> Self {
        Self::new()
    }
}

#[async_trait::async_trait]
impl MediaFetcher for HttpFetcher {
    async fn fetch(
        &self,
        url: &str,
        max_bytes: usize,
        timeout: Duration,
    ) -> Result<Vec<u8>, MediaError> {
        let parsed = parse_media_url(url)?;
        let fut = async {
            let resp = self
                .client
                .get(parsed)
                .send()
                .await
                .map_err(|e| MediaError::Transport {
                    reason: e.to_string(),
                })?;
            let status = resp.status();
            if !status.is_success() {
                return Err(MediaError::Status {
                    status: status.as_u16(),
                });
            }

            // # 为什么先看 `Content-Length` 再读
            //
            // 能在**下载之前**就拒绝一个显然过大的地址（比如有人把视频链接
            // 传进来）。它不是安全边界（对端可以撒谎或干脆不给），真正的
            // 边界是下面那个逐块累加的计数。
            if let Some(len) = resp.content_length() {
                if len > max_bytes as u64 {
                    return Err(MediaError::TooLarge {
                        limit: max_bytes,
                        got: len as usize,
                    });
                }
            }

            let mut out: Vec<u8> = Vec::new();
            let mut resp = resp;
            while let Some(chunk) = resp.chunk().await.map_err(|e| MediaError::Transport {
                reason: e.to_string(),
            })? {
                if out.len() + chunk.len() > max_bytes {
                    return Err(MediaError::TooLarge {
                        limit: max_bytes,
                        got: out.len() + chunk.len(),
                    });
                }
                out.extend_from_slice(&chunk);
            }
            Ok(out)
        };

        match tokio::time::timeout(timeout, fut).await {
            Ok(r) => r,
            Err(_) => Err(MediaError::Timeout {
                millis: timeout.as_millis() as u64,
            }),
        }
    }
}

/// 只接受 `http://` / `https://` 且有 host 的地址。
///
/// 拒绝 `file://` 是**安全要求**，不是洁癖：`file:///etc/passwd` 配上
/// 「下载到沙箱里的一个文件」等于给插件一条读任意本地文件的原语。
/// 拒绝 `data:` 同理（它让「下载」变成「写一段任意字节」）。
fn parse_media_url(url: &str) -> Result<reqwest::Url, MediaError> {
    let trimmed = url.trim();
    if trimmed.is_empty() {
        return Err(MediaError::BadUrl {
            url: url.to_string(),
            reason: "地址为空".into(),
        });
    }
    let parsed = reqwest::Url::parse(trimmed).map_err(|e| MediaError::BadUrl {
        url: trimmed.to_string(),
        reason: e.to_string(),
    })?;
    match parsed.scheme() {
        "http" | "https" => {}
        other => {
            return Err(MediaError::BadUrl {
                url: trimmed.to_string(),
                reason: format!("只支持 http/https，收到 {other}"),
            })
        }
    }
    if parsed.host_str().unwrap_or("").is_empty() {
        return Err(MediaError::BadUrl {
            url: trimmed.to_string(),
            reason: "没有 host".into(),
        });
    }
    Ok(parsed)
}

/// 媒体下载后端。
pub struct MediaBackend {
    /// 允许写出的根目录。所有 `target_path` 都相对它（或绝对但落在它之内）。
    root: PathBuf,
    max_bytes: usize,
    timeout: Duration,
    fetcher: Arc<dyn MediaFetcher>,
}

impl std::fmt::Debug for MediaBackend {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("MediaBackend")
            .field("root", &self.root)
            .field("max_bytes", &self.max_bytes)
            .field("timeout_ms", &self.timeout.as_millis())
            .finish()
    }
}

impl MediaBackend {
    /// 用根目录构造。`root` 必须已存在（与 `Sandbox::validate` 同口径：
    /// 让沙箱在装配期报错，好过让每次下载失败一次）。
    pub fn new(root: impl Into<PathBuf>) -> Self {
        Self {
            root: root.into(),
            max_bytes: MAX_MEDIA_BYTES,
            timeout: DEFAULT_MEDIA_TIMEOUT,
            fetcher: Arc::new(HttpFetcher::new()),
        }
    }

    pub fn with_max_bytes(mut self, bytes: usize) -> Self {
        self.max_bytes = bytes.max(1);
        self
    }

    pub fn with_timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
        self
    }

    /// 换掉取字节的实现（测试注入用）。
    pub fn with_fetcher(mut self, fetcher: Arc<dyn MediaFetcher>) -> Self {
        self.fetcher = fetcher;
        self
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    pub fn max_bytes(&self) -> usize {
        self.max_bytes
    }

    /// **端到端入口**：校验路径 → 建目录 → 下载 → 原子落盘 → 组装结果。
    ///
    /// # 顺序为什么是「先路径、后网络」
    ///
    /// 一个必然被拒的 `target_path` 不该先花掉一次下载。所以
    /// `prepare_target`（词法 + 符号链接 + 建父目录）跑到 `fetch` 之前。
    ///
    /// # 为什么失败不返回 `Err`
    ///
    /// 与 `AdapterBackend::call_action` 同一条口径：`ok=false` 是业务结果，
    /// 协议没问题。返回 `Err` 会让协议层把它当成执行部故障（回 `ProtoError`），
    /// 而宿主的等待表是按 `request_id` 收 `HostResult` 的 —— 它会等到超时，
    /// 报一个与真实原因无关的错。
    pub async fn download(&self, request: &MediaDownloadRequest) -> PlatformResultFrame {
        let fail = |e: MediaError| PlatformResultFrame {
            request_id: request.request_id.clone(),
            ok: false,
            result: serde_json::Value::Null,
            error: format!("[{}] {}", e.code(), e),
        };

        let target = match self.prepare_target(&request.target_path).await {
            Ok(p) => p,
            Err(e) => return fail(e),
        };

        let bytes = match self
            .fetcher
            .fetch(&request.url, self.max_bytes, self.timeout)
            .await
        {
            Ok(b) => b,
            Err(e) => return fail(e),
        };

        match write_atomically(&target, &bytes).await {
            Ok(()) => PlatformResultFrame {
                request_id: request.request_id.clone(),
                ok: true,
                result: serde_json::json!({
                    "bytes": bytes.len(),
                    "path": target.to_string_lossy(),
                }),
                error: String::new(),
            },
            Err(e) => fail(e),
        }
    }

    /// 把 `target_path` 解析成一个**已确认落在 `root` 内**的路径。
    ///
    /// # 判据（顺序不能换）
    ///
    /// 1. 非空、无 NUL；
    /// 2. **任何 `..` 组件一律拒绝** —— 不做「算完再判断」：`..` 出现在
    ///    `target_path` 里本身就是可疑输入（`sandbox.rs` 的 `check_command`
    ///    对程序路径用的是同一套口径）；
    /// 3. 相对路径相对 `root` 解析；绝对路径必须**逐字以 `root` 开头**
    ///    （归一化之后比较，避免 `root/./x` 这类无害差异被拒）；
    /// 4. 目标不能是目录；
    /// 5. 父目录创建后 `canonicalize`，再复核一次它在不在 `root` 内 ——
    ///    这一步挡住**符号链接**（词法检查看不出 `root/link -> /etc`）。
    pub fn resolve_target(&self, target_path: &str) -> Result<PathBuf, MediaError> {
        let raw = target_path.trim();
        let forbidden = |reason: &str| MediaError::ForbiddenPath {
            path: target_path.to_string(),
            reason: reason.to_string(),
        };

        if raw.is_empty() {
            return Err(forbidden("路径为空"));
        }
        if raw.contains('\0') {
            return Err(forbidden("路径包含 NUL 字节"));
        }

        let given = Path::new(raw);
        for comp in given.components() {
            if matches!(comp, Component::ParentDir) {
                return Err(forbidden("路径含 `..`，拒绝（不做归一化后再判断）"));
            }
        }

        // 相对路径相对 root；绝对路径原样（下面用前缀判据复核）。
        let candidate = if given.is_absolute() {
            given.to_path_buf()
        } else {
            self.root.join(given)
        };
        // 归一化掉 `.`（词法上无害），同时拒绝任何残余的 `..`。
        let mut normalized = PathBuf::new();
        for comp in candidate.components() {
            match comp {
                Component::CurDir => {}
                Component::ParentDir => {
                    return Err(forbidden("路径含 `..`，拒绝"));
                }
                other => normalized.push(other.as_os_str()),
            }
        }

        if normalized == self.root {
            return Err(forbidden("目标是目录本身，需要一个文件路径"));
        }

        // 前缀判据：绝对路径必须落在 root 内。相对路径拼出来的天然满足，
        // 但这一条对两种形态都写，避免以后有人改了上面那行忘了这里。
        let root_norm: PathBuf = self.root.components().map(|c| c.as_os_str()).collect();
        if !normalized.starts_with(&root_norm) {
            return Err(forbidden(&format!(
                "必须落在允许的根目录 {} 之内",
                self.root.display()
            )));
        }

        Ok(normalized)
    }

    /// 建父目录并复核它真的在 `root` 内（挡符号链接）。
    async fn ensure_parent(&self, target: &Path) -> Result<(), MediaError> {
        let io_err = |reason: String| MediaError::Io {
            path: target.display().to_string(),
            reason,
        };
        let Some(parent) = target.parent() else {
            return Err(io_err("没有父目录（路径不合法）".into()));
        };
        tokio::fs::create_dir_all(parent)
            .await
            .map_err(|e| io_err(format!("建目录失败: {e}")))?;

        // 词法检查过不了的符号链接在这里被抓住：`root/link -> /etc` 拼出来的
        // `root/link/x` 前缀看着没问题，`canonicalize` 之后是 `/etc/x`。
        let real_root = tokio::fs::canonicalize(&self.root)
            .await
            .map_err(|e| io_err(format!("根目录不可解析: {e}")))?;
        let real_parent = tokio::fs::canonicalize(parent)
            .await
            .map_err(|e| io_err(format!("父目录不可解析: {e}")))?;
        if !real_parent.starts_with(&real_root) {
            return Err(MediaError::ForbiddenPath {
                path: target.display().to_string(),
                reason: format!(
                    "父目录解析后落在根目录之外（{} 不在 {} 内）",
                    real_parent.display(),
                    real_root.display()
                ),
            });
        }
        Ok(())
    }
}

/// 先写临时文件再 `rename`（理由见模块头的「原子写」）。
async fn write_atomically(target: &Path, bytes: &[u8]) -> Result<(), MediaError> {
    let io_err = |reason: String| MediaError::Io {
        path: target.display().to_string(),
        reason,
    };

    let parent = target
        .parent()
        .ok_or_else(|| io_err("没有父目录".into()))?;
    let file_name = target
        .file_name()
        .ok_or_else(|| io_err("路径没有文件名".into()))?
        .to_string_lossy()
        .to_string();
    // 随机后缀：同一个目标被两个插件并发下载时不互相覆盖半成品。
    let tmp = parent.join(format!(".{file_name}.part-{}", uuid::Uuid::new_v4()));

    if let Err(e) = tokio::fs::write(&tmp, bytes).await {
        let _ = tokio::fs::remove_file(&tmp).await;
        return Err(io_err(format!("写临时文件失败: {e}")));
    }

    // Windows 上 `rename` 到已存在的路径会失败，所以先删旧文件。
    // 这个窗口很小，且这里的目标是「缓存文件」—— 最坏情况是少一份缓存，
    // 不会有半个文件被当成完整的（那正是原子写要防的）。
    if tokio::fs::try_exists(target).await.unwrap_or(false) {
        if let Err(e) = tokio::fs::remove_file(target).await {
            let _ = tokio::fs::remove_file(&tmp).await;
            return Err(io_err(format!("覆盖旧文件失败: {e}")));
        }
    }

    if let Err(e) = tokio::fs::rename(&tmp, target).await {
        let _ = tokio::fs::remove_file(&tmp).await;
        return Err(io_err(format!("改名失败: {e}")));
    }
    Ok(())
}

impl MediaBackend {
    /// 落盘的准备工作：校验路径 + 建父目录 + 复核符号链接。
    ///
    /// 与 [`Self::download`] 分开暴露，让「路径策略」能被单独验证而不必
    /// 真的下载 —— 那是这个模块最容易出错、也最必须测的部分。
    pub async fn prepare_target(&self, target_path: &str) -> Result<PathBuf, MediaError> {
        let target = self.resolve_target(target_path)?;
        self.ensure_parent(&target).await?;
        Ok(target)
    }
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    /// 一个受控的取字节实现：返回给定内容，或给定错误。
    ///
    /// # 为什么不用 `HttpFetcher` 跑真实网络
    ///
    /// 测试不该依赖外网：一旦那个图床挂了，测试就红了，而红的原因与代码无关。
    /// 这一层要验的是**大小上限 / 路径策略 / 原子写**三件事 —— 它们全在
    /// `MediaBackend` 里，与「字节从哪来」无关。
    struct StubFetcher {
        payload: Result<Vec<u8>, MediaError>,
        seen: Mutex<Vec<(String, usize, Duration)>>,
    }

    impl StubFetcher {
        fn ok(bytes: &[u8]) -> Arc<Self> {
            Arc::new(Self {
                payload: Ok(bytes.to_vec()),
                seen: Mutex::new(Vec::new()),
            })
        }
        fn err(e: MediaError) -> Arc<Self> {
            Arc::new(Self {
                payload: Err(e),
                seen: Mutex::new(Vec::new()),
            })
        }
    }

    #[async_trait::async_trait]
    impl MediaFetcher for StubFetcher {
        async fn fetch(
            &self,
            url: &str,
            max_bytes: usize,
            timeout: Duration,
        ) -> Result<Vec<u8>, MediaError> {
            self.seen
                .lock()
                .unwrap()
                .push((url.to_string(), max_bytes, timeout));
            self.payload.clone()
        }
    }

    /// 建一个带唯一子目录的根，返回 (root, 守卫)。
    ///
    /// 守卫负责删掉整个目录 —— 测试不该在临时目录里留垃圾，
    /// 而 `mkdtemp` 那类 API 在 std 里没有。
    fn temp_root(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "jarvis-media-{tag}-{}",
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&dir).expect("建临时根目录");
        dir
    }

    fn request(url: &str, target: &str) -> MediaDownloadRequest {
        MediaDownloadRequest {
            request_id: "med-1".into(),
            url: url.into(),
            target_path: target.into(),
        }
    }

    // ===== 路径策略 =====

    /// 相对路径落在根目录内。
    #[test]
    fn relative_path_resolves_under_root() {
        let root = temp_root("rel");
        let b = MediaBackend::new(&root);
        let p = b.resolve_target("avatars/a.png").expect("应当允许");
        assert_eq!(p, root.join("avatars").join("a.png"));
        let _ = std::fs::remove_dir_all(&root);
    }

    /// **`..` 一律拒绝**（词法判断，不做归一化后再判）。
    #[test]
    fn parent_dir_is_rejected_outright() {
        let root = temp_root("dotdot");
        let b = MediaBackend::new(&root);
        for bad in [
            "../etc/passwd",
            "a/../../b",
            "./../x",
            "sub/../ok", // 即使归一化后仍在根内，也拒绝
        ] {
            let e = b.resolve_target(bad).expect_err(&format!("应当拒绝 {bad}"));
            assert!(
                matches!(e, MediaError::ForbiddenPath { .. }),
                "{bad} → {e:?}"
            );
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    /// 绝对路径必须落在根目录内。
    #[test]
    fn absolute_path_outside_root_is_rejected() {
        let root = temp_root("abs");
        let b = MediaBackend::new(&root);

        let inside = root.join("a.png");
        assert!(b.resolve_target(&inside.to_string_lossy()).is_ok());

        let outside = if cfg!(windows) {
            "C:\\Windows\\Temp\\evil.png".to_string()
        } else {
            "/etc/passwd".to_string()
        };
        let e = b.resolve_target(&outside).expect_err("应拒绝根外绝对路径");
        assert!(matches!(e, MediaError::ForbiddenPath { .. }), "{e:?}");
        let _ = std::fs::remove_dir_all(&root);
    }

    /// 空路径 / 根目录本身 / 含 NUL 都要拒。
    #[test]
    fn degenerate_paths_are_rejected() {
        let root = temp_root("degen");
        let b = MediaBackend::new(&root);
        for bad in ["", "   ", ".", "a\0b"] {
            assert!(
                b.resolve_target(bad).is_err(),
                "{bad:?} 应当被拒"
            );
        }
        // 根目录本身也不行（那是个目录，不是文件）
        let as_root = root.to_string_lossy().to_string();
        assert!(b.resolve_target(&as_root).is_err(), "目标是目录本身");
        let _ = std::fs::remove_dir_all(&root);
    }

    // ===== 大小上限 / 超时 =====

    /// 取字节时把上限与超时**透传**下去。
    ///
    /// 这条守的是「配置真的生效」：`with_max_bytes` 改了却传的是默认值，
    /// 表现是「上限设了 1 KiB，一个 10 MiB 的文件照样写下去」——
    /// 每一层都"正常工作"，只有策略没生效。
    #[tokio::test]
    async fn limits_are_passed_through_to_fetcher() {
        let root = temp_root("limits");
        let stub = StubFetcher::ok(b"png");
        let b = MediaBackend::new(&root)
            .with_max_bytes(1234)
            .with_timeout(Duration::from_millis(777))
            .with_fetcher(stub.clone());

        let out = b.download(&request("http://x/a.png", "a.png")).await;
        assert!(out.ok, "{}", out.error);

        let seen = stub.seen.lock().unwrap();
        assert_eq!(seen.len(), 1);
        assert_eq!(seen[0].0, "http://x/a.png");
        assert_eq!(seen[0].1, 1234, "上限必须透传");
        assert_eq!(seen[0].2, Duration::from_millis(777), "超时必须透传");
        let _ = std::fs::remove_dir_all(&root);
    }

    /// 超限的错误要**带数字**：只说「太大了」无法判断是上限太低还是文件太大。
    #[tokio::test]
    async fn too_large_reports_both_numbers() {
        let root = temp_root("large");
        let b = MediaBackend::new(&root).with_fetcher(StubFetcher::err(MediaError::TooLarge {
            limit: 1024,
            got: 4096,
        }));

        let out = b.download(&request("http://x/big.bin", "big.bin")).await;
        assert!(!out.ok);
        assert!(out.error.contains("too_large"), "{}", out.error);
        assert!(out.error.contains("4096"), "{}", out.error);
        assert!(out.error.contains("1024"), "{}", out.error);
        // 失败不该留下任何文件（连临时文件都不该有）
        let left: Vec<_> = std::fs::read_dir(&root)
            .unwrap()
            .filter_map(|e| e.ok())
            .collect();
        assert!(left.is_empty(), "失败后不该落盘: {left:?}");
        let _ = std::fs::remove_dir_all(&root);
    }

    // ===== 成功路径 =====

    /// 成功：文件真的写出去了，字节数在结果里，且**没有临时文件残留**。
    #[tokio::test]
    async fn successful_download_writes_file_and_reports_bytes() {
        let root = temp_root("ok");
        let payload = b"\x89PNG\r\n\x1a\nfake-image-bytes";
        let b = MediaBackend::new(&root).with_fetcher(StubFetcher::ok(payload));

        let out = b
            .download(&request("https://x/avatar.png", "cache/avatar.png"))
            .await;
        assert!(out.ok, "{}", out.error);
        assert_eq!(out.result["bytes"], payload.len());
        assert_eq!(out.request_id, "med-1", "request_id 必须原样带回");

        let written = std::fs::read(root.join("cache").join("avatar.png")).expect("文件应当存在");
        assert_eq!(written, payload);

        // 临时文件必须已被 rename 掉
        let tmp_left: Vec<_> = std::fs::read_dir(root.join("cache"))
            .unwrap()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_name().to_string_lossy().contains(".part-"))
            .collect();
        assert!(tmp_left.is_empty(), "不该留下临时文件: {tmp_left:?}");
        let _ = std::fs::remove_dir_all(&root);
    }

    /// 覆盖已有文件：内容换掉，不报错（缓存刷新是正常操作）。
    #[tokio::test]
    async fn download_overwrites_existing_file() {
        let root = temp_root("overwrite");
        std::fs::create_dir_all(root.join("c")).unwrap();
        std::fs::write(root.join("c").join("a.png"), b"old").unwrap();

        let b = MediaBackend::new(&root).with_fetcher(StubFetcher::ok(b"new"));
        let out = b.download(&request("http://x/a.png", "c/a.png")).await;
        assert!(out.ok, "{}", out.error);
        assert_eq!(std::fs::read(root.join("c").join("a.png")).unwrap(), b"new");
        let _ = std::fs::remove_dir_all(&root);
    }

    /// **路径被拒时一次网络都不发。**
    ///
    /// 这条守的是顺序：先判路径、后取字节。反过来的话，一个恶意的
    /// `target_path` 仍然会让执行部去打一次外部地址（SSRF 的雏形）。
    #[tokio::test]
    async fn forbidden_path_never_touches_network() {
        let root = temp_root("nonet");
        let stub = StubFetcher::ok(b"x");
        let b = MediaBackend::new(&root).with_fetcher(stub.clone());

        let out = b.download(&request("http://evil/x", "../escape.png")).await;
        assert!(!out.ok);
        assert!(out.error.contains("forbidden_path"), "{}", out.error);
        assert!(
            stub.seen.lock().unwrap().is_empty(),
            "路径被拒时不该发请求"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// 每种 `MediaError` 的码要稳定（它们会进插件日志，运维按码检索）。
    #[test]
    fn error_codes_are_stable() {
        let cases = [
            (MediaError::BadUrl { url: "x".into(), reason: "r".into() }, "bad_url"),
            (
                MediaError::ForbiddenPath { path: "p".into(), reason: "r".into() },
                "forbidden_path",
            ),
            (MediaError::TooLarge { limit: 1, got: 2 }, "too_large"),
            (MediaError::Timeout { millis: 1 }, "timeout"),
            (MediaError::Status { status: 404 }, "status"),
            (MediaError::Transport { reason: "r".into() }, "transport"),
            (MediaError::Io { path: "p".into(), reason: "r".into() }, "io"),
        ];
        for (e, code) in cases {
            assert_eq!(e.code(), code, "{e:?}");
            assert!(!e.to_string().is_empty(), "{e:?} 的 Display 不能为空");
        }
    }

    /// URL 只认 http/https，且必须有 host。
    #[test]
    fn url_scheme_is_restricted() {
        assert!(parse_media_url("http://x/a.png").is_ok());
        assert!(parse_media_url("https://x/a.png").is_ok());
        for bad in [
            "file:///etc/passwd",
            "data:text/plain,hi",
            "ftp://x/a",
            "",
            "not a url",
            "http://",
        ] {
            assert!(parse_media_url(bad).is_err(), "{bad:?} 应当被拒");
        }
    }
}

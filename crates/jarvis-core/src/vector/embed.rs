//! 嵌入客户端：把文本变成向量（OpenAI 兼容 `/v1/embeddings`）。
//!
//! # 三条不可让步的规则
//!
//! 1. **维度实测，不读配置**。同一个模型名在不同服务端可能被映射到不同维度
//!    （量化版、截断版、代理改写），配置里写 768 而服务端返回 4096 的情况真实存在。
//!    维度错了不会立刻报错，只会让余弦相似度算出一堆毫无意义的数 ——
//!    所以 [`Embedder::probe_dim`] 必须真调一次，且之后每条向量都复核长度。
//! 2. **批量失败要能定位到条**。一批 32 条里混进一条超长文本，整个请求 400。
//!    如果直接把这 32 条一起判死，重建索引时会一条一条重试到天荒地老。
//!    所以批量失败后**逐条重试**，把坏数据隔离成单条错误，好数据照常返回。
//! 3. **入库前归一化**。检索时余弦在数学上等于内积，归一化一次能省掉查询侧的
//!    两趟平方和。归一化放在客户端而不是索引里：这样任何拿到 [`Embedder`] 的
//!    调用方都不可能忘记这一步。
//!
//! # 为什么 API key 不出现在 `Debug` 里
//!
//! 配置结构会被上层随手 `tracing::debug!("{:?}", cfg)` 打出来。默认派生的
//! `Debug` 会把 key 原样写进日志文件，这是实际发生过的事故类型，
//! 所以这里手写 `Debug`，把 key 换成 `<已设置>/<空>`。

use std::sync::RwLock;
use std::time::Duration;

use serde::{Deserialize, Serialize};

use crate::error::{CoreError, Result};

/// 默认嵌入模型。
///
/// 选它是因为服务端（newapi 聚合层）已经挂了这条渠道；改名不影响协议，
/// 只影响服务端路由，所以它只是默认值而不是常量约束。
pub const DEFAULT_MODEL: &str = "nvidia/nemotron-3.5-embed-8b";

/// 默认批大小。
///
/// 32 是经验折中：再小则请求数暴涨（一条记忆一个 TCP 往返），
/// 再大则单批失败时逐条重试的代价变高，且部分服务端对 input 数组长度有上限。
pub const DEFAULT_BATCH_SIZE: usize = 32;

/// 探测维度用的固定文本。
///
/// 固定而不是随机：部分聚合层按 input 内容做缓存，固定文本能命中缓存，
/// 让「每次启动都探测一次」的成本降到一次查询。
const PROBE_TEXT: &str = "jarvis dimension probe";

/// 嵌入服务配置。
#[derive(Clone)]
pub struct EmbedConfig {
    /// 服务地址，**要带版本前缀**，如 `http://api.example.com:3000/v1`。
    ///
    /// 允许省略 `/v1`（[`Embedder::endpoint`] 会补），但带上更不容易出错。
    pub base_url: String,
    /// API key。空串表示服务端不校验（内网常见），此时不发 `Authorization` 头。
    pub api_key: String,
    /// 模型名。
    pub model: String,
    /// 单次请求最多带几条文本。必须 ≥ 1。
    pub batch_size: usize,
    /// 整次请求（连接 + 传输 + 等待）的超时。
    pub timeout: Duration,
}

impl Default for EmbedConfig {
    fn default() -> Self {
        Self {
            base_url: "http://127.0.0.1:3000/v1".to_string(),
            api_key: String::new(),
            model: DEFAULT_MODEL.to_string(),
            batch_size: DEFAULT_BATCH_SIZE,
            timeout: Duration::from_secs(30),
        }
    }
}

impl EmbedConfig {
    /// 用地址 + key 造一份其余字段取默认值的配置。
    pub fn new(base_url: impl Into<String>, api_key: impl Into<String>) -> Self {
        Self {
            base_url: base_url.into(),
            api_key: api_key.into(),
            ..Default::default()
        }
    }

    /// 链式改模型名。
    pub fn with_model(mut self, model: impl Into<String>) -> Self {
        self.model = model.into();
        self
    }

    /// 链式改批大小。
    pub fn with_batch_size(mut self, batch_size: usize) -> Self {
        self.batch_size = batch_size;
        self
    }

    /// 链式改超时。
    pub fn with_timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
        self
    }
}

impl std::fmt::Debug for EmbedConfig {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // key 只报「有没有」，绝不报内容：这份 Debug 会进日志。
        f.debug_struct("EmbedConfig")
            .field("base_url", &self.base_url)
            .field(
                "api_key",
                &if self.api_key.is_empty() {
                    "<空>"
                } else {
                    "<已设置>"
                },
            )
            .field("model", &self.model)
            .field("batch_size", &self.batch_size)
            .field("timeout", &self.timeout)
            .finish()
    }
}

/// 请求体。
#[derive(Serialize)]
struct EmbedRequest<'a> {
    model: &'a str,
    input: &'a [String],
    /// 显式要 float：部分服务端默认返回 base64 编码，解析会直接炸。
    encoding_format: &'a str,
}

/// 响应体（只声明用得到的字段，其余忽略）。
#[derive(Deserialize)]
struct EmbedResponse {
    data: Vec<EmbedDatum>,
}

/// 响应里的一条。
#[derive(Deserialize)]
struct EmbedDatum {
    embedding: Vec<f32>,
    /// 部分服务端会给，部分不给；给了就必须按它重排。
    #[serde(default)]
    index: Option<usize>,
}

/// 嵌入客户端。
///
/// 内部持有 `reqwest::Client`（连接池、超时都在它身上），
/// 因此**应当长期复用同一个实例**，不要每次调用都 new 一个。
pub struct Embedder {
    client: reqwest::Client,
    config: EmbedConfig,
    /// 已观测到的维度。
    ///
    /// 用 `RwLock<Option<usize>>` 而不是 `OnceLock`：服务端换模型后维度会变，
    /// `probe_dim` 需要能把它**改正**过来，而不是被第一次的观测永久锁死。
    dim: RwLock<Option<usize>>,
}

impl Embedder {
    /// 构造客户端。
    ///
    /// 这里只做**配置校验**，不发网络请求 —— 构造函数是同步的，
    /// 而探测维度需要 async。要探维度请显式调 [`Embedder::probe_dim`]。
    pub fn new(config: EmbedConfig) -> Result<Self> {
        if config.base_url.trim().is_empty() {
            return Err(CoreError::Invalid("embed base_url 不能为空".into()));
        }
        if config.model.trim().is_empty() {
            return Err(CoreError::Invalid("embed model 不能为空".into()));
        }
        if config.batch_size == 0 {
            return Err(CoreError::Invalid(
                "embed batch_size 必须 ≥ 1（0 会导致分批死循环）".into(),
            ));
        }
        if config.timeout.is_zero() {
            return Err(CoreError::Invalid(
                "embed timeout 不能为 0（0 会被 reqwest 解释成「永不超时」，请求会挂死）".into(),
            ));
        }

        let client = reqwest::Client::builder()
            .timeout(config.timeout)
            .user_agent(concat!("jarvis-core/", env!("CARGO_PKG_VERSION")))
            .build()
            .map_err(|e| CoreError::Embed(format!("构建 HTTP 客户端失败: {e}")))?;

        Ok(Self {
            client,
            config,
            dim: RwLock::new(None),
        })
    }

    /// 当前配置（只读）。
    pub fn config(&self) -> &EmbedConfig {
        &self.config
    }

    /// 批大小。
    pub fn batch_size(&self) -> usize {
        self.config.batch_size
    }

    /// 已知维度；`None` 表示还没探过。
    pub fn expected_dim(&self) -> Option<usize> {
        *self.dim.read().unwrap_or_else(|e| e.into_inner())
    }

    /// 实际请求的 URL。
    ///
    /// 容错三档（都写在这里，是为了让「地址拼接」只有一处实现）：
    /// - 已以 `/embeddings` 结尾 → 原样用；
    /// - 已以 `/v1` 结尾 → 补 `/embeddings`；
    /// - 其它 → 补 `/v1/embeddings`（假设用户把 `/v1` 忘了）。
    pub fn endpoint(&self) -> String {
        let base = self.config.base_url.trim().trim_end_matches('/');
        if base.ends_with("/embeddings") {
            base.to_string()
        } else if base.ends_with("/v1") {
            format!("{base}/embeddings")
        } else {
            format!("{base}/v1/embeddings")
        }
    }

    /// 单条嵌入。
    pub async fn embed_one(&self, text: &str) -> Result<Vec<f32>> {
        let owned = [text.to_string()];
        let mut vs = self.checked_batch(&owned).await?;
        vs.pop()
            .ok_or_else(|| CoreError::Embed("服务端返回了 0 条向量".into()))
    }

    /// 批量嵌入（自动分批）。
    ///
    /// 语义是**严格**的：只要有一条最终失败，整体返回错误 ——
    /// 因为返回的 `Vec` 与入参按下标对齐，悄悄少一条会让调用方把向量错配到别的记忆上。
    /// 需要「部分成功」请用 [`Embedder::embed_partial`]。
    pub async fn embed(&self, texts: &[String]) -> Result<Vec<Vec<f32>>> {
        let total = texts.len();
        let parts = self.embed_partial(texts).await;

        let mut ok = Vec::with_capacity(parts.len());
        let mut failed = Vec::new();
        for (i, r) in parts.into_iter().enumerate() {
            match r {
                Ok(v) => ok.push(v),
                Err(e) => failed.push(format!("#{i}: {e}")),
            }
        }

        if !failed.is_empty() {
            // 只报前若干条，避免一条 10 万字的记忆把日志写爆。
            let shown = failed.iter().take(5).cloned().collect::<Vec<_>>().join("; ");
            return Err(CoreError::Embed(format!(
                "{}/{} 条嵌入失败（已逐条重试）：{}{}",
                failed.len(),
                total,
                shown,
                if failed.len() > 5 { " …" } else { "" }
            )));
        }
        Ok(ok)
    }

    /// 批量嵌入，**坏数据隔离**：返回与入参等长、按下标对齐的逐条结果。
    ///
    /// 策略：先整批发；整批失败再逐条重发，只有真正有问题的那条留成 `Err`。
    /// 这样一次网络抖动最多退化成 n 次单条请求，而不会让整批记忆丢掉向量。
    pub async fn embed_partial(&self, texts: &[String]) -> Vec<Result<Vec<f32>>> {
        let n = texts.len();
        let mut slots: Vec<Option<Result<Vec<f32>>>> = (0..n).map(|_| None).collect();

        for (batch_no, chunk) in texts.chunks(self.config.batch_size).enumerate() {
            let base = batch_no * self.config.batch_size;
            match self.checked_batch(chunk).await {
                Ok(vectors) => {
                    // checked_batch 保证长度 == chunk.len()，按序落位。
                    for (i, v) in vectors.into_iter().enumerate() {
                        slots[base + i] = Some(Ok(v));
                    }
                }
                Err(batch_err) => {
                    tracing::warn!(
                        batch = batch_no,
                        size = chunk.len(),
                        error = %batch_err,
                        "批量嵌入失败，改为逐条重试以隔离坏数据"
                    );
                    for (i, text) in chunk.iter().enumerate() {
                        let single = [text.clone()];
                        let r = match self.checked_batch(&single).await {
                            Ok(mut vs) => match vs.pop() {
                                Some(v) => Ok(v),
                                None => Err(CoreError::Embed("服务端返回了 0 条向量".into())),
                            },
                            Err(e) => Err(e),
                        };
                        slots[base + i] = Some(r);
                    }
                }
            }
        }

        slots
            .into_iter()
            .map(|s| s.unwrap_or_else(|| Err(CoreError::Embed("内部错误：槽位未填充".into()))))
            .collect()
    }

    /// 探测真实维度：**真调一次** embed，取返回长度。
    ///
    /// 会覆盖之前记录的维度（服务端换模型时必须能纠正过来）。
    pub async fn probe_dim(&self) -> Result<usize> {
        let probe = [PROBE_TEXT.to_string()];
        let mut vs = self.request_batch(&probe).await?;
        let v = vs
            .pop()
            .ok_or_else(|| CoreError::Embed("维度探测失败：服务端返回 0 条向量".into()))?;
        if v.is_empty() {
            return Err(CoreError::Embed(
                "维度探测失败：服务端返回了空向量（模型名写错或渠道未就绪）".into(),
            ));
        }
        let dim = v.len();
        *self.dim.write().unwrap_or_else(|e| e.into_inner()) = Some(dim);
        Ok(dim)
    }

    // -----------------------------------------------------------------
    // 内部：发请求 / 校验
    // -----------------------------------------------------------------

    /// 发一批请求、解析、按 `index` 重排、校验条数。
    ///
    /// 这一步**不做**维度校验和归一化：`probe_dim` 需要在「维度还没定」的
    /// 状态下拿到原始结果。
    async fn request_batch(&self, texts: &[String]) -> Result<Vec<Vec<f32>>> {
        if texts.is_empty() {
            return Ok(Vec::new());
        }

        let body = EmbedRequest {
            model: &self.config.model,
            input: texts,
            encoding_format: "float",
        };

        let mut req = self.client.post(self.endpoint()).json(&body);
        if !self.config.api_key.trim().is_empty() {
            req = req.bearer_auth(self.config.api_key.trim());
        }

        let resp = req
            .send()
            .await
            .map_err(|e| CoreError::Embed(format!("请求 {} 失败: {e}", self.endpoint())))?;

        let status = resp.status();
        // 先取文本再判状态：错误响应体里通常有服务端的真实原因（模型不存在 / 余额不足），
        // 丢掉它就只能看到一句 "400 Bad Request"。
        let text = resp
            .text()
            .await
            .map_err(|e| CoreError::Embed(format!("读取响应体失败: {e}")))?;

        if !status.is_success() {
            return Err(CoreError::Embed(format!(
                "嵌入接口返回 {status}: {}",
                snippet(&text, 300)
            )));
        }

        let parsed: EmbedResponse = serde_json::from_str(&text).map_err(|e| {
            CoreError::Embed(format!(
                "嵌入响应不是合法 JSON: {e}; 原文: {}",
                snippet(&text, 200)
            ))
        })?;

        let mut items = parsed.data;
        if items.len() != texts.len() {
            return Err(CoreError::Embed(format!(
                "服务端返回 {} 条向量，期望 {} 条（不能静默对齐，会错配记忆）",
                items.len(),
                texts.len()
            )));
        }

        // 只有**全部**带 index 才敢重排：部分带部分不带时，重排会让顺序更不可信。
        if items.iter().all(|d| d.index.is_some()) {
            items.sort_by_key(|d| d.index.unwrap_or(0));
            for (i, d) in items.iter().enumerate() {
                if d.index != Some(i) {
                    return Err(CoreError::Embed(format!(
                        "服务端返回的 index 不是 0..{} 的排列（第 {i} 项是 {:?}）",
                        texts.len(),
                        d.index
                    )));
                }
            }
        }

        Ok(items.into_iter().map(|d| d.embedding).collect())
    }

    /// 在 `request_batch` 之上加「维度校验 + L2 归一化」。
    async fn checked_batch(&self, texts: &[String]) -> Result<Vec<Vec<f32>>> {
        let mut vectors = self.request_batch(texts).await?;
        for v in vectors.iter_mut() {
            self.check_dim(v)?;
            // 归一化后内积 == 余弦；零向量由 cvec 原样保留（不会变成 NaN）。
            jarvis_cvec::normalize(v);
        }
        Ok(vectors)
    }

    /// 校验并记录维度。
    ///
    /// 第一次见到时记录；之后每次都要一致 —— 不一致说明服务端换了模型，
    /// 此时索引里的旧向量已经不可比，必须让调用方知道（报错，而不是继续算）。
    fn check_dim(&self, v: &[f32]) -> Result<()> {
        if v.is_empty() {
            return Err(CoreError::Embed("服务端返回了空向量".into()));
        }
        let observed = v.len();
        let mut guard = self.dim.write().unwrap_or_else(|e| e.into_inner());
        match *guard {
            Some(expected) if expected != observed => Err(CoreError::Embed(format!(
                "嵌入维度不一致：已记录 {expected}，本次返回 {observed}（服务端换模型了？索引需重建）"
            ))),
            Some(_) => Ok(()),
            None => {
                *guard = Some(observed);
                Ok(())
            }
        }
    }
}

impl std::fmt::Debug for Embedder {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Embedder")
            .field("config", &self.config)
            .field("dim", &self.expected_dim())
            .finish()
    }
}

/// 截断文本用于错误信息，按字符切（避免把 UTF-8 从中间劈开）。
fn snippet(s: &str, max_chars: usize) -> String {
    if s.chars().count() <= max_chars {
        return s.to_string();
    }
    let head: String = s.chars().take(max_chars).collect();
    format!("{head}…")
}

// ---------------------------------------------------------------------------
// 测试用的假 HTTP 服务
// ---------------------------------------------------------------------------

/// 测试基础设施：一个跑在 127.0.0.1 上的迷你 HTTP 服务，模拟 `/v1/embeddings`。
///
/// 为什么不用 mock 框架：这里要验证的是**真实 HTTP 路径**（请求体 JSON、
/// `Authorization` 头、非 2xx 处理、分批次数），不是「函数被调用了」。
/// 用一个 `TcpListener` 手搓，零额外依赖，也不会因为离线环境拉不到 crate 而失败。
#[cfg(test)]
pub(crate) mod test_support {
    use std::io::{Read, Write};
    use std::net::{TcpListener, TcpStream};
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::sync::{Arc, Mutex};
    use std::thread::JoinHandle;
    use std::time::Duration;

    /// 服务端可调行为。
    #[derive(Clone)]
    pub struct MockConfig {
        /// 返回的向量维度。
        pub dim: usize,
        /// input 里含这个子串就返回 400（模拟坏数据）。
        pub fail_contains: Option<String>,
        /// 强制状态码（非 200 时用）。
        pub status: u16,
        /// 覆盖响应体（模拟非 JSON 响应）。
        pub body_override: Option<String>,
    }

    impl Default for MockConfig {
        fn default() -> Self {
            Self {
                dim: 4,
                fail_contains: None,
                status: 200,
                body_override: None,
            }
        }
    }

    /// 记录到的请求。
    #[derive(Default)]
    pub struct MockState {
        pub requests: AtomicUsize,
        pub bodies: Mutex<Vec<serde_json::Value>>,
        pub auth: Mutex<Vec<Option<String>>>,
    }

    /// 迷你嵌入服务。`Drop` 时停线程。
    pub struct MockEmbedServer {
        addr: String,
        state: Arc<MockState>,
        config: Arc<Mutex<MockConfig>>,
        stop: Arc<AtomicBool>,
        handle: Option<JoinHandle<()>>,
    }

    impl MockEmbedServer {
        /// 起一个服务，固定返回 `dim` 维向量。
        pub fn start(dim: usize) -> Self {
            let listener = TcpListener::bind("127.0.0.1:0").expect("绑定本地端口失败");
            listener
                .set_nonblocking(true)
                .expect("设置非阻塞失败");
            let addr = listener.local_addr().expect("取本地地址失败").to_string();

            let state = Arc::new(MockState::default());
            let config = Arc::new(Mutex::new(MockConfig {
                dim,
                ..Default::default()
            }));
            let stop = Arc::new(AtomicBool::new(false));

            let (s2, c2, st2) = (state.clone(), config.clone(), stop.clone());
            let handle = std::thread::spawn(move || {
                while !st2.load(Ordering::Relaxed) {
                    match listener.accept() {
                        Ok((mut stream, _)) => {
                            // Windows 上 accept 出来的 socket 会继承 listener 的
                            // non-blocking 状态；不显式改回阻塞，read 会立刻
                            // WouldBlock，连接被当成「异常断开」关掉。
                            let _ = stream.set_nonblocking(false);
                            // 读超时：客户端异常断开时不要让线程永久阻塞。
                            let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
                            handle_conn(&mut stream, &s2, &c2);
                        }
                        Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                            std::thread::sleep(Duration::from_millis(2));
                        }
                        Err(_) => break,
                    }
                }
            });

            Self {
                addr,
                state,
                config,
                stop,
                handle: Some(handle),
            }
        }

        /// 传给 `EmbedConfig::base_url` 的地址（带 `/v1`）。
        pub fn base_url(&self) -> String {
            format!("http://{}/v1", self.addr)
        }

        /// 运行中改维度（模拟服务端换模型）。
        pub fn set_dim(&self, dim: usize) {
            self.config.lock().unwrap().dim = dim;
        }

        /// 让含指定子串的 input 返回 400。
        pub fn fail_on(&self, needle: &str) {
            self.config.lock().unwrap().fail_contains = Some(needle.to_string());
        }

        /// 强制返回指定状态码。
        pub fn force_status(&self, status: u16) {
            self.config.lock().unwrap().status = status;
        }

        /// 覆盖响应体（模拟非 JSON）。
        pub fn force_body(&self, body: &str) {
            self.config.lock().unwrap().body_override = Some(body.to_string());
        }

        /// 已收到的请求数。
        pub fn requests(&self) -> usize {
            self.state.requests.load(Ordering::SeqCst)
        }

        /// 已收到的请求体。
        pub fn bodies(&self) -> Vec<serde_json::Value> {
            self.state.bodies.lock().unwrap().clone()
        }

        /// 已收到的 `Authorization` 头（每次请求一项）。
        pub fn auth_headers(&self) -> Vec<Option<String>> {
            self.state.auth.lock().unwrap().clone()
        }
    }

    impl Drop for MockEmbedServer {
        fn drop(&mut self) {
            self.stop.store(true, Ordering::Relaxed);
            if let Some(h) = self.handle.take() {
                let _ = h.join();
            }
        }
    }

    /// 处理一个连接：解析请求 → 记录 → 回响应。
    fn handle_conn(stream: &mut TcpStream, state: &MockState, cfg: &Arc<Mutex<MockConfig>>) {
        let mut buf: Vec<u8> = Vec::new();
        let mut tmp = [0u8; 8192];

        let header_end = loop {
            match stream.read(&mut tmp) {
                Ok(0) => return,
                Ok(n) => {
                    buf.extend_from_slice(&tmp[..n]);
                    if let Some(p) = find_subslice(&buf, b"\r\n\r\n") {
                        break p + 4;
                    }
                }
                Err(_) => return,
            }
        };

        let head = String::from_utf8_lossy(&buf[..header_end]).to_string();
        let content_length = parse_header(&head, "content-length")
            .and_then(|v| v.parse::<usize>().ok())
            .unwrap_or(0);

        while buf.len() < header_end + content_length {
            match stream.read(&mut tmp) {
                Ok(0) => break,
                Ok(n) => buf.extend_from_slice(&tmp[..n]),
                Err(_) => break,
            }
        }

        let end = (header_end + content_length).min(buf.len());
        let body_bytes = &buf[header_end.min(end)..end];
        let auth = parse_header(&head, "authorization");

        state.requests.fetch_add(1, Ordering::SeqCst);
        let body: serde_json::Value =
            serde_json::from_slice(body_bytes).unwrap_or(serde_json::Value::Null);
        state.bodies.lock().unwrap().push(body.clone());
        state.auth.lock().unwrap().push(auth);

        let cfg = cfg.lock().unwrap().clone();
        let (status, payload) = respond(&cfg, &body);

        let resp = format!(
            "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n\
             Content-Length: {len}\r\nConnection: close\r\n\r\n{payload}",
            reason = if status == 200 { "OK" } else { "Error" },
            len = payload.as_bytes().len(),
            payload = payload
        );
        let _ = stream.write_all(resp.as_bytes());
        let _ = stream.flush();
    }

    /// 决定响应。
    fn respond(cfg: &MockConfig, body: &serde_json::Value) -> (u16, String) {
        if let Some(b) = &cfg.body_override {
            return (cfg.status, b.clone());
        }

        let inputs: Vec<String> = body
            .get("input")
            .and_then(|v| v.as_array())
            .map(|a| {
                a.iter()
                    .filter_map(|x| x.as_str().map(|s| s.to_string()))
                    .collect()
            })
            .unwrap_or_default();

        if let Some(needle) = &cfg.fail_contains {
            if inputs.iter().any(|t| t.contains(needle.as_str())) {
                return (
                    400,
                    r#"{"error":{"message":"mock rejected input","type":"invalid_request_error"}}"#
                        .to_string(),
                );
            }
        }

        if cfg.status != 200 {
            return (
                cfg.status,
                r#"{"error":{"message":"mock forced status"}}"#.to_string(),
            );
        }

        let data: Vec<serde_json::Value> = inputs
            .iter()
            .enumerate()
            .map(|(i, t)| {
                serde_json::json!({
                    "object": "embedding",
                    "index": i,
                    "embedding": embedding_for(t, cfg.dim),
                })
            })
            .collect();

        (
            200,
            serde_json::json!({
                "object": "list",
                "model": body.get("model").cloned().unwrap_or(serde_json::Value::Null),
                "data": data,
            })
            .to_string(),
        )
    }

    /// 由文本确定性地造一个向量（xorshift32 展开）。
    ///
    /// 关键性质：**同文本必得同向量**，否则「写入再检索同一条」的闭环测试没法断言。
    pub fn embedding_for(text: &str, dim: usize) -> Vec<f32> {
        let mut x = fnv1a(text.as_bytes()) | 1;
        let mut v = Vec::with_capacity(dim);
        for _ in 0..dim {
            x ^= x << 13;
            x ^= x >> 17;
            x ^= x << 5;
            v.push(((x % 2000) as f32 / 1000.0) - 1.0);
        }
        // 全零向量会让余弦恒为 0，测不出排序，兜一下底。
        if v.iter().all(|z| *z == 0.0) {
            if let Some(f) = v.first_mut() {
                *f = 1.0;
            }
        }
        v
    }

    fn fnv1a(bytes: &[u8]) -> u32 {
        let mut h: u32 = 0x811c_9dc5;
        for b in bytes {
            h ^= *b as u32;
            h = h.wrapping_mul(0x0100_0193);
        }
        h
    }

    fn find_subslice(hay: &[u8], needle: &[u8]) -> Option<usize> {
        if needle.is_empty() || hay.len() < needle.len() {
            return None;
        }
        (0..=hay.len() - needle.len()).find(|&i| &hay[i..i + needle.len()] == needle)
    }

    /// 从请求头里取某个字段（大小写不敏感）。
    fn parse_header(head: &str, name: &str) -> Option<String> {
        for line in head.split("\r\n").skip(1) {
            if let Some((k, v)) = line.split_once(':') {
                if k.trim().eq_ignore_ascii_case(name) {
                    return Some(v.trim().to_string());
                }
            }
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::test_support::MockEmbedServer;
    use super::*;
    use std::time::Duration;

    fn cfg_for(server: &MockEmbedServer) -> EmbedConfig {
        EmbedConfig {
            base_url: server.base_url(),
            api_key: "test-key".to_string(),
            model: "mock-embed".to_string(),
            batch_size: 2,
            timeout: Duration::from_secs(5),
        }
    }

    // -----------------------------------------------------------------
    // 构造与地址拼接
    // -----------------------------------------------------------------

    #[test]
    fn new_rejects_bad_config() {
        let mut c = EmbedConfig::default();
        c.base_url = "  ".into();
        assert!(matches!(Embedder::new(c), Err(CoreError::Invalid(_))));

        let mut c = EmbedConfig::default();
        c.model = "".into();
        assert!(matches!(Embedder::new(c), Err(CoreError::Invalid(_))));

        let mut c = EmbedConfig::default();
        c.batch_size = 0;
        assert!(matches!(Embedder::new(c), Err(CoreError::Invalid(_))));

        let mut c = EmbedConfig::default();
        c.timeout = Duration::ZERO;
        assert!(matches!(Embedder::new(c), Err(CoreError::Invalid(_))));
    }

    #[test]
    fn endpoint_appends_version_and_path() {
        let e = Embedder::new(EmbedConfig::new("http://h:1/v1", "")).unwrap();
        assert_eq!(e.endpoint(), "http://h:1/v1/embeddings");

        // 尾斜杠
        let e = Embedder::new(EmbedConfig::new("http://h:1/v1/", "")).unwrap();
        assert_eq!(e.endpoint(), "http://h:1/v1/embeddings");

        // 完全省略 /v1
        let e = Embedder::new(EmbedConfig::new("http://h:1", "")).unwrap();
        assert_eq!(e.endpoint(), "http://h:1/v1/embeddings");

        // 已经写到 /embeddings
        let e = Embedder::new(EmbedConfig::new("http://h:1/v1/embeddings", "")).unwrap();
        assert_eq!(e.endpoint(), "http://h:1/v1/embeddings");
    }

    #[test]
    fn debug_redacts_api_key() {
        let c = EmbedConfig::new("http://h:1/v1", "sk-super-secret");
        let s = format!("{c:?}");
        assert!(!s.contains("sk-super-secret"), "key 泄漏进 Debug: {s}");
        assert!(s.contains("<已设置>"));
    }

    // -----------------------------------------------------------------
    // 单条 / 批量 / 分批
    // -----------------------------------------------------------------

    #[tokio::test]
    async fn embed_one_returns_normalized_vector_of_server_dim() {
        let srv = MockEmbedServer::start(4);
        let e = Embedder::new(cfg_for(&srv)).unwrap();

        let v = e.embed_one("hello").await.unwrap();
        assert_eq!(v.len(), 4, "维度必须来自服务端实测");
        let norm: f32 = v.iter().map(|x| x * x).sum::<f32>().sqrt();
        assert!((norm - 1.0).abs() < 1e-5, "入库前必须归一化，实际范数 {norm}");
        assert_eq!(e.expected_dim(), Some(4));
    }

    #[tokio::test]
    async fn same_text_yields_same_vector() {
        let srv = MockEmbedServer::start(8);
        let e = Embedder::new(cfg_for(&srv)).unwrap();
        let a = e.embed_one("确定").await.unwrap();
        let b = e.embed_one("确定").await.unwrap();
        assert_eq!(a, b, "同文本同向量是闭环测试的前提");
    }

    #[tokio::test]
    async fn embed_batches_by_batch_size() {
        let srv = MockEmbedServer::start(4);
        let e = Embedder::new(cfg_for(&srv)).unwrap(); // batch_size = 2

        let texts: Vec<String> = (0..5).map(|i| format!("t{i}")).collect();
        let vs = e.embed(&texts).await.unwrap();
        assert_eq!(vs.len(), 5);
        assert!(vs.iter().all(|v| v.len() == 4));

        // 5 条 / 每批 2 = 3 次请求
        assert_eq!(srv.requests(), 3, "分批次数不对");
        let lens: Vec<usize> = srv
            .bodies()
            .iter()
            .map(|b| b["input"].as_array().map(|a| a.len()).unwrap_or(0))
            .collect();
        assert_eq!(lens, vec![2, 2, 1], "每批条数不对: {lens:?}");
    }

    #[tokio::test]
    async fn embed_empty_input_makes_no_request() {
        let srv = MockEmbedServer::start(4);
        let e = Embedder::new(cfg_for(&srv)).unwrap();
        assert!(e.embed(&[]).await.unwrap().is_empty());
        assert!(e.embed_partial(&[]).await.is_empty());
        assert_eq!(srv.requests(), 0, "空输入不该发请求");
    }

    #[tokio::test]
    async fn auth_header_is_sent() {
        let srv = MockEmbedServer::start(4);
        let e = Embedder::new(cfg_for(&srv)).unwrap();
        e.embed_one("x").await.unwrap();

        let heads = srv.auth_headers();
        assert_eq!(heads.len(), 1);
        assert_eq!(heads[0].as_deref(), Some("Bearer test-key"));
    }

    #[tokio::test]
    async fn empty_api_key_omits_auth_header() {
        let srv = MockEmbedServer::start(4);
        let mut c = cfg_for(&srv);
        c.api_key = String::new();
        let e = Embedder::new(c).unwrap();
        e.embed_one("x").await.unwrap();
        assert!(
            srv.auth_headers()[0].is_none(),
            "空 key 不该发空的 Authorization 头"
        );
    }

    // -----------------------------------------------------------------
    // 维度探测与不一致
    // -----------------------------------------------------------------

    #[tokio::test]
    async fn probe_dim_reads_actual_length() {
        let srv = MockEmbedServer::start(7);
        let e = Embedder::new(cfg_for(&srv)).unwrap();
        assert_eq!(e.probe_dim().await.unwrap(), 7);
        assert_eq!(e.expected_dim(), Some(7));
        // probe 只发一次请求
        assert_eq!(srv.requests(), 1);
    }

    #[tokio::test]
    async fn probe_dim_corrects_previous_observation() {
        let srv = MockEmbedServer::start(4);
        let e = Embedder::new(cfg_for(&srv)).unwrap();
        assert_eq!(e.probe_dim().await.unwrap(), 4);

        // 服务端换模型 → 维度变化 → 探测必须能纠正，而不是被旧值锁死
        srv.set_dim(9);
        assert_eq!(e.probe_dim().await.unwrap(), 9);
        assert_eq!(e.expected_dim(), Some(9));
    }

    #[tokio::test]
    async fn dim_change_after_probe_is_error() {
        let srv = MockEmbedServer::start(4);
        let e = Embedder::new(cfg_for(&srv)).unwrap();
        e.probe_dim().await.unwrap();

        srv.set_dim(5);
        let err = e.embed_one("x").await.unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains("维度不一致"), "错误信息要能定位病因: {msg}");
        assert!(msg.contains('4') && msg.contains('5'));
    }

    // -----------------------------------------------------------------
    // 坏数据隔离
    // -----------------------------------------------------------------

    #[tokio::test]
    async fn embed_partial_isolates_bad_item() {
        let srv = MockEmbedServer::start(4);
        let e = Embedder::new(cfg_for(&srv)).unwrap();
        srv.fail_on("BAD");

        let texts: Vec<String> = vec![
            "ok-1".to_string(),
            "BAD-2".to_string(),
            "ok-3".to_string(),
            "ok-4".to_string(),
        ];
        let parts = e.embed_partial(&texts).await;

        assert_eq!(parts.len(), texts.len(), "结果必须与入参按下标对齐");
        assert!(parts[0].is_ok());
        assert!(parts[1].is_err(), "含 BAD 的那条必须单独失败");
        assert!(parts[2].is_ok());
        assert!(parts[3].is_ok());

        // 精确的请求账：批次 [ok-1, BAD-2] 整批失败(1) + 逐条重试(2)；
        // 批次 [ok-3, ok-4] 一次成功(1) = 4 次。
        assert_eq!(
            srv.requests(),
            4,
            "应发生「整批 1 次 + 逐条 2 次 + 下一批 1 次」共 4 次请求"
        );
    }

    #[tokio::test]
    async fn strict_embed_reports_how_many_failed() {
        let srv = MockEmbedServer::start(4);
        let e = Embedder::new(cfg_for(&srv)).unwrap();
        srv.fail_on("BAD");

        let texts = vec!["ok".to_string(), "BAD".to_string()];
        let err = e.embed(&texts).await.unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains("1/2"), "错误要报清失败条数: {msg}");
        assert!(msg.contains("#1"), "错误要能定位到条: {msg}");
    }

    #[tokio::test]
    async fn http_error_keeps_server_message() {
        let srv = MockEmbedServer::start(4);
        let e = Embedder::new(cfg_for(&srv)).unwrap();
        srv.force_status(503);

        let err = e.embed_one("x").await.unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains("503"), "应带状态码: {msg}");
        assert!(msg.contains("mock forced status"), "应保留服务端错误体: {msg}");
    }

    #[tokio::test]
    async fn non_json_response_is_error_not_panic() {
        let srv = MockEmbedServer::start(4);
        let e = Embedder::new(cfg_for(&srv)).unwrap();
        srv.force_body("<html>502 Bad Gateway</html>");

        let err = e.embed_one("x").await.unwrap_err();
        assert!(err.to_string().contains("不是合法 JSON"), "{err}");
    }

    #[tokio::test]
    async fn wrong_count_is_error() {
        let srv = MockEmbedServer::start(4);
        let e = Embedder::new(cfg_for(&srv)).unwrap();
        // 请求 1 条，服务端硬塞回 2 条：绝不能按「取前 n 条」静默对齐。
        srv.force_body(
            r#"{"data":[
                 {"index":0,"embedding":[1,0,0,0]},
                 {"index":1,"embedding":[0,1,0,0]}
               ]}"#,
        );

        let err = e.embed_one("a").await.unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains("期望 1 条"), "{msg}");
        assert!(msg.contains("不能静默对齐"), "错误要说明为什么不自动对齐: {msg}");
    }

    #[tokio::test]
    async fn unreachable_server_is_error() {
        // 端口 1 基本不可能有人监听；连不上必须变成错误而不是 panic。
        let mut c = EmbedConfig::new("http://127.0.0.1:1/v1", "");
        c.timeout = Duration::from_millis(500);
        let e = Embedder::new(c).unwrap();
        let err = e.embed_one("x").await.unwrap_err();
        assert!(err.to_string().contains("失败"), "{err}");
    }
}

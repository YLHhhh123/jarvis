//! 语音转文字（STT）的**后端抽象**。
//!
//! # 为什么要把「转写」抽象成 trait
//!
//! `stt.rs` 里的那套逻辑只认一种东西：OpenAI 兼容的 `/v1/audio/transcriptions`。
//! 这在网关正常时够用，但它有两个结构性毛病：
//!
//! 1. **单点**。上游一挂（实测过：`ali-voice-bridge:6210` 没起来，newapi 的
//!    转写接口整个 500），语音能力就彻底消失，而本机明明可能装着 whisper.cpp。
//! 2. **不认识「本机」**。语音这种东西，本地小模型（whisper.cpp / faster-whisper）
//!    对短句的延迟往往比绕一圈 HTTP 还低，而且不消耗额度、不走代理。
//!
//! 所以这里把「转写」定义成一个可替换的能力，由 [`crate::audio::router::SttRouter`]
//! 按顺序尝试。三个实现：
//!
//! | 实现 | 用途 | 失败时的典型原因 |
//! |---|---|---|
//! | [`OpenAiSttBackend`] | 复用现有 HTTP 逻辑（一行没重写，直接调 `stt::transcribe`） | 上游 5xx / 渠道没模型 |
//! | [`LocalSttBackend`] | 跑本地 CLI（whisper.cpp、faster-whisper…） | 可执行文件不在 / 超时 |
//! | [`MockSttBackend`] | 测试与联调 | 无（除非显式构造失败） |
//!
//! # 一条设计红线：后端**不**做降级
//!
//! 每个后端只对自己那一种调用负责 —— 失败就把错误原样交出去。
//! 「换下一个试试」是 [`crate::audio::router::SttRouter`] 的职责。
//! 若让后端自己偷偷回退，日志里就再也说不清「这次到底是哪个后端出的字」，
//! 而语音链路恰恰最需要这个信息（用户听到的是错字还是静音，处理方式完全不同）。

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use async_trait::async_trait;
use tracing::{debug, warn};

use crate::audio::stt;
use crate::audio::types::{
    join_endpoint, truncate_chars, AudioError, SttConfig, MAX_AUDIO_BYTES,
};

// ---------------------------------------------------------------------------
// 请求 / 响应
// ---------------------------------------------------------------------------

/// 一次转写请求。
///
/// 字段刻意和后端无关：HTTP 后端要 `filename` 判断容器，本地后端要它决定
/// 临时文件的扩展名，两边需求正好重合，所以只留一份。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SttRequest {
    /// 原始音频字节。**不解码**，原样交给后端。
    pub audio: Vec<u8>,
    /// 带扩展名的文件名（`voice.wav` / `a.mp3`）。空串时后端按 `audio.wav` 处理。
    pub filename: String,
    /// 语言提示（`zh` / `en`）。`None` = 交给后端自动识别。
    pub language: Option<String>,
    /// 给 whisper 系模型的提示词（专有名词、上下文）。可为空。
    pub prompt: Option<String>,
}

impl SttRequest {
    /// 最常用构造：字节 + 文件名。
    pub fn new(audio: Vec<u8>, filename: impl Into<String>) -> Self {
        Self {
            audio,
            filename: filename.into(),
            language: None,
            prompt: None,
        }
    }

    /// 带语言提示。
    pub fn with_language(mut self, language: Option<impl Into<String>>) -> Self {
        self.language = language
            .map(Into::into)
            .map(|s: String| s.trim().to_string())
            .filter(|s| !s.is_empty());
        self
    }

    /// 带提示词。
    pub fn with_prompt(mut self, prompt: Option<impl Into<String>>) -> Self {
        self.prompt = prompt
            .map(Into::into)
            .map(|s: String| s.trim().to_string())
            .filter(|s| !s.is_empty());
        self
    }
}

/// 一次转写结果。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SttResponse {
    /// 转写文本（已 `trim`，非空 —— 空结果在后端里就是错误）。
    pub text: String,
    /// 识别出的语言。多数后端不回报，此时 `None`。
    pub language: Option<String>,
    /// 本次转写耗时（毫秒，墙钟）。上游计时口径各不相同，这里统一用**本地实测**，
    /// 保证跨后端可比。
    pub duration_ms: Option<u64>,
    /// 哪个后端出的结果。用来在日志和 `TurnOutcome` 里追踪降级链。
    pub backend: String,
}

/// 「上游是否认这个模型」的判定结果。
///
/// 三态而不是 `bool`：网络不通与「模型不在列表里」是两件事，
/// 前者不该在启动时刷一屏红字，后者必须提醒（否则第一次转写才 500）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ModelPresence {
    /// 在列表里。
    Present,
    /// 不在列表里。`available` 是上游实际给了什么，直接进日志帮助改配置。
    Absent { available: Vec<String> },
    /// 查不出来（网络错 / 上游不提供 `/models`）。不构成告警。
    Unknown { reason: String },
}

// ---------------------------------------------------------------------------
// 后端 trait
// ---------------------------------------------------------------------------

/// 语音转文字后端。可以有多个实现，按顺序尝试。
///
/// 实现方要保证：**成功时返回非空 `text`**。空文本必须报
/// [`AudioError::EmptyResult`]，否则上层无法区分「用户没说话」与「渠道把 body 吞了」。
#[async_trait]
pub trait SttBackend: Send + Sync {
    /// 执行一次转写。
    async fn transcribe(&self, req: SttRequest) -> Result<SttResponse, AudioError>;

    /// 后端名（`openai` / `local` / `mock`）。日志与降级追踪用。
    fn name(&self) -> &str;

    /// 这个后端现在是否可用。
    ///
    /// 「可用」是**静态可判定**的近似：配置完整、可执行文件在。
    /// 它不发起网络探测 —— 每次对话都探一次上游会把延迟抬起来。
    /// 默认 `true`（HTTP 后端的网络故障只能在真正请求时暴露）。
    fn is_available(&self) -> bool {
        true
    }

    /// 配置里的模型名（doctor / 日志用）。本地后端可返回 `None`。
    fn model(&self) -> Option<&str> {
        None
    }

    /// 上游是否认这个模型。
    ///
    /// 只在启动 / doctor / 首次使用时调一次，**不在转写热路径上**。
    /// 默认「未知」：没有模型清单概念的后端（本地 CLI）不该被迫实现它。
    async fn check_model(&self) -> ModelPresence {
        ModelPresence::Unknown {
            reason: "该后端不提供模型清单".to_string(),
        }
    }
}

// ---------------------------------------------------------------------------
// A. OpenAI 兼容 HTTP 后端（复用 stt.rs）
// ---------------------------------------------------------------------------

/// OpenAI 兼容的 HTTP 转写后端。
///
/// **不重写** `stt.rs` 的 multipart 构造与返回体解析 —— 那是踩过坑、
/// 有 12 个测试盯着的代码。这里只做三件事：持有配置与连接池、
/// 把 [`SttRequest`] 摊平成 `transcribe()` 的四个参数、补一个 `/models` 探测。
#[derive(Debug, Clone)]
pub struct OpenAiSttBackend {
    /// 连接配置（base_url / api_key / model / 默认语言）。
    cfg: SttConfig,
    /// 转写用客户端：长超时（慢上游 + 长音频）。
    http: reqwest::Client,
    /// 探测用客户端：短超时。`/models` 卡住不该拖住启动。
    probe_http: reqwest::Client,
}

impl OpenAiSttBackend {
    /// 用配置构造。HTTP 客户端的取舍与 [`crate::audio::AudioClient::new`] 一致
    /// （180s 总超时 / 10s 连接超时），两处若不一致，同一份网关上会出现
    /// 「门面能转、大脑转不了」这种没法解释的现象。
    pub fn new(cfg: SttConfig) -> Self {
        Self::with_client(cfg, default_http())
    }

    /// 用外部客户端构造（测试注入 / 共享连接池）。
    pub fn with_client(cfg: SttConfig, http: reqwest::Client) -> Self {
        Self {
            cfg,
            http,
            probe_http: probe_http(),
        }
    }

    /// 只读配置（doctor 用）。
    pub fn config(&self) -> &SttConfig {
        &self.cfg
    }

    /// 列出上游支持的模型。用于启动时校验配置的 `model` 是否存在。
    ///
    /// 兼容三种返回体（实测都见过）：
    /// - `{"data":[{"id":"whisper-1"}, …]}` —— OpenAI 官方与多数网关；
    /// - `{"models":["whisper-1", …]}` —— ollama 风格；
    /// - `["whisper-1", …]` —— 裸数组。
    pub async fn list_models(&self) -> Result<Vec<String>, AudioError> {
        let cfg = &self.cfg;
        if cfg.base_url.trim().is_empty() {
            return Err(AudioError::NotConfigured(
                "STT base_url 为空，无法探测模型".to_string(),
            ));
        }
        let url = models_endpoint(&cfg.base_url);
        let mut req = self.probe_http.get(&url);
        if !cfg.api_key.trim().is_empty() {
            req = req.header(
                reqwest::header::AUTHORIZATION,
                format!("Bearer {}", cfg.api_key.trim()),
            );
        }
        let resp = req.send().await.map_err(|e| AudioError::Http(e.to_string()))?;
        let status = resp.status();
        let raw = resp
            .bytes()
            .await
            .map_err(|e| AudioError::Http(e.to_string()))?;
        if !status.is_success() {
            return Err(AudioError::Upstream {
                status: status.as_u16(),
                body: crate::audio::types::extract_upstream_message(&raw),
            });
        }
        parse_model_list(&raw)
    }

    /// 判定配置的 `model` 是否在上游列表里。
    ///
    /// 探测失败一律折算成 [`ModelPresence::Unknown`] —— 「查不到」不等于
    /// 「模型不存在」，把这个区分开才不会在断网时误报配置错误。
    pub async fn check_model(&self) -> ModelPresence {
        match self.list_models().await {
            Ok(models) => {
                if models.iter().any(|m| m == self.cfg.model.trim()) {
                    ModelPresence::Present
                } else {
                    ModelPresence::Absent { available: models }
                }
            }
            Err(e) => ModelPresence::Unknown {
                reason: e.to_string(),
            },
        }
    }
}

#[async_trait]
impl SttBackend for OpenAiSttBackend {
    async fn transcribe(&self, req: SttRequest) -> Result<SttResponse, AudioError> {
        let started = Instant::now();
        let lang = req.language.as_deref();
        let text = stt::transcribe(
            &self.http,
            &self.cfg,
            req.audio,
            &req.filename,
            lang,
            req.prompt.as_deref(),
        )
        .await?;

        Ok(SttResponse {
            text,
            // HTTP 协议默认不回报识别语言；不猜，交给上层按需处理。
            language: lang.map(str::to_string).or_else(|| self.cfg.default_language.clone()),
            duration_ms: Some(started.elapsed().as_millis() as u64),
            backend: "openai".to_string(),
        })
    }

    fn name(&self) -> &str {
        "openai"
    }

    fn is_available(&self) -> bool {
        self.cfg.is_complete()
    }

    fn model(&self) -> Option<&str> {
        Some(self.cfg.model.as_str())
    }

    async fn check_model(&self) -> ModelPresence {
        OpenAiSttBackend::check_model(self).await
    }
}

/// `base_url` → `/models` 端点。
///
/// 多一步「剥掉已写全的 `/audio/transcriptions`」：用户从文档里整条复制是常态，
/// 直接拼会得到 `.../audio/transcriptions/models`（404）。
fn models_endpoint(base_url: &str) -> String {
    let base = base_url.trim().trim_end_matches('/');
    let base = base
        .strip_suffix("/audio/transcriptions")
        .or_else(|| base.strip_suffix("/audio/transcriptions/"))
        .unwrap_or(base);
    join_endpoint(base, "/models")
}

/// 解析模型清单。
fn parse_model_list(raw: &[u8]) -> Result<Vec<String>, AudioError> {
    let v: serde_json::Value = serde_json::from_slice(raw).map_err(|e| {
        AudioError::BadResponse(format!(
            "模型清单不是 JSON（{e}）: {}",
            truncate_chars(&String::from_utf8_lossy(raw), 300)
        ))
    })?;

    let mut out = Vec::new();
    match &v {
        serde_json::Value::Array(items) => {
            for it in items {
                if let Some(s) = it.as_str() {
                    out.push(s.to_string());
                } else if let Some(s) = it.get("id").and_then(|x| x.as_str()) {
                    out.push(s.to_string());
                }
            }
        }
        serde_json::Value::Object(_) => {
            if let Some(items) = v.get("data").and_then(|x| x.as_array()) {
                for it in items {
                    if let Some(s) = it.get("id").and_then(|x| x.as_str()) {
                        out.push(s.to_string());
                    }
                }
            }
            if out.is_empty() {
                if let Some(items) = v.get("models").and_then(|x| x.as_array()) {
                    for it in items {
                        if let Some(s) = it.as_str().or_else(|| it.get("name").and_then(|x| x.as_str()))
                        {
                            out.push(s.to_string());
                        } else if let Some(s) = it.get("id").and_then(|x| x.as_str()) {
                            out.push(s.to_string());
                        }
                    }
                }
            }
        }
        other => {
            return Err(AudioError::BadResponse(format!(
                "模型清单结构不认识: {other}"
            )))
        }
    }

    if out.is_empty() {
        return Err(AudioError::BadResponse(format!(
            "模型清单为空或缺少 id 字段: {}",
            truncate_chars(&String::from_utf8_lossy(raw), 300)
        )));
    }
    Ok(out)
}

// ---------------------------------------------------------------------------
// B. 本地进程后端
// ---------------------------------------------------------------------------

/// 本地 STT 的启动配置。
///
/// **刻意不绑定 whisper.cpp**：只要求「可执行文件 + 参数模板，文本打到 stdout」。
/// 于是 whisper.cpp（`main` / `whisper-cli`）、`faster-whisper` 的 CLI、
/// 自己写的 python 脚本、甚至 `cat`（测试用）都能当后端。
/// 绑死某个工具的代价是：那工具一改名（whisper.cpp 就把 `main` 改成了
/// `whisper-cli`），所有部署一起挂。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LocalSttConfig {
    /// 可执行文件路径，如 `/usr/local/bin/whisper-cli`。也可只给名字（走 PATH）。
    pub command: String,
    /// 参数模板。`{input}` 替换成临时文件路径，`{model}` 替换成模型路径，
    /// `{language}` 替换成语言（无则 `auto`）。
    pub args: Vec<String>,
    /// 模型路径（可选：有些 CLI 自带默认模型）。
    pub model: Option<String>,
    /// 超时（秒）。超过就杀进程。
    pub timeout_seconds: u64,
}

impl LocalSttConfig {
    /// 只给命令，其余用默认值。
    pub fn new(command: impl Into<String>) -> Self {
        Self {
            command: command.into(),
            args: Vec::new(),
            model: None,
            timeout_seconds: 120,
        }
    }

    /// 设置模型路径。空串按「没有」处理 —— 配置文件里 `model = ""` 很常见。
    pub fn with_model(mut self, model: Option<impl Into<String>>) -> Self {
        self.model = model
            .map(Into::into)
            .map(|s: String| s.trim().to_string())
            .filter(|s| !s.is_empty());
        self
    }

    /// 设置参数模板。
    pub fn with_args<I, S>(mut self, args: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        self.args = args.into_iter().map(Into::into).collect();
        self
    }

    /// 设置超时（0 会被抬到 1，避免立刻判死）。
    pub fn with_timeout(mut self, seconds: u64) -> Self {
        self.timeout_seconds = seconds.max(1);
        self
    }

    /// 实际生效的参数模板。空模板 → whisper.cpp 的常用组合。
    ///
    /// 默认值给 `-nt`（不要时间戳）：whisper.cpp 默认输出带
    /// `[00:00:00.000 --> …]` 前缀，直接拼进对话会把一堆方括号念给用户。
    fn effective_args(&self) -> Vec<String> {
        if self.args.is_empty() {
            vec![
                "-m".to_string(),
                "{model}".to_string(),
                "-f".to_string(),
                "{input}".to_string(),
                "-nt".to_string(),
            ]
        } else {
            self.args.clone()
        }
    }

    /// 展开模板。
    fn expand_args(&self, input: &Path, language: Option<&str>) -> Result<Vec<String>, AudioError> {
        let mut out = Vec::new();
        for raw in self.effective_args() {
            let mut s = raw;
            if s.contains("{model}") {
                let Some(model) = self.model.as_deref() else {
                    return Err(AudioError::Config(
                        "本地 STT 的参数模板里用了 {model}，但没配置 model 路径".to_string(),
                    ));
                };
                s = s.replace("{model}", model);
            }
            s = s.replace("{input}", &input.to_string_lossy());
            s = s.replace("{language}", language.unwrap_or("auto"));
            out.push(s);
        }
        Ok(out)
    }
}

/// 临时音频文件守卫：作用域结束就删。
///
/// 用 `Drop` 而不是「成功路径手动删 + 失败路径再删一次」：后者只要多一处
/// `?` 漏写就会漏文件，而漏掉的恰好是用户语音（隐私数据）。让编译器保证。
struct TempAudio {
    path: PathBuf,
}

impl TempAudio {
    fn new(path: PathBuf) -> Self {
        Self { path }
    }
}

impl Drop for TempAudio {
    fn drop(&mut self) {
        match std::fs::remove_file(&self.path) {
            Ok(()) => debug!(path = %self.path.display(), "已清理临时音频"),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => warn!(
                path = %self.path.display(),
                error = %e,
                "临时音频清理失败（需人工删除）"
            ),
        }
    }
}

/// 本地命令行转写后端。
pub struct LocalSttBackend {
    cfg: LocalSttConfig,
    /// 临时文件目录。默认系统临时目录，测试可换。
    temp_dir: PathBuf,
    /// 最近一次用的临时文件路径。**只用于测试与诊断**：文件在调用返回前已被删除，
    /// 这个路径是用来断言「确实删了」的。
    last_temp: Mutex<Option<PathBuf>>,
}

impl std::fmt::Debug for LocalSttBackend {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LocalSttBackend")
            .field("command", &self.cfg.command)
            .field("model", &self.cfg.model)
            .field("timeout_seconds", &self.cfg.timeout_seconds)
            .field("temp_dir", &self.temp_dir)
            .finish_non_exhaustive()
    }
}

impl LocalSttBackend {
    /// 用配置构造，临时文件落在系统临时目录。
    pub fn new(cfg: LocalSttConfig) -> Self {
        Self {
            cfg,
            temp_dir: std::env::temp_dir(),
            last_temp: Mutex::new(None),
        }
    }

    /// 换临时目录（测试 / 想在容器里固定挂载点时用）。
    pub fn with_temp_dir(mut self, dir: impl Into<PathBuf>) -> Self {
        self.temp_dir = dir.into();
        self
    }

    /// 只读配置。
    pub fn config(&self) -> &LocalSttConfig {
        &self.cfg
    }

    /// 最近一次用的临时文件路径（诊断 / 测试断言用）。
    pub fn last_temp_path(&self) -> Option<PathBuf> {
        self.last_temp
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone()
    }
}

#[async_trait]
impl SttBackend for LocalSttBackend {
    async fn transcribe(&self, req: SttRequest) -> Result<SttResponse, AudioError> {
        let cfg = &self.cfg;
        if cfg.command.trim().is_empty() {
            return Err(AudioError::Config(
                "本地 STT 未配置 command（需要一个能把文本打到 stdout 的可执行文件）".to_string(),
            ));
        }
        // 空音频与超限在**本地**也要拦：前者会让 whisper 报一句看不懂的错，
        // 后者会把磁盘写满。
        if req.audio.is_empty() {
            return Err(AudioError::EmptyInput("audio 字节为空"));
        }
        if req.audio.len() > MAX_AUDIO_BYTES {
            return Err(AudioError::TooLarge {
                size: req.audio.len(),
                limit: MAX_AUDIO_BYTES,
            });
        }

        let started = Instant::now();
        let path = self.temp_dir.join(format!(
            "jarvis-stt-{}.{}",
            uuid::Uuid::new_v4().simple(),
            extension_for(&req.filename)
        ));

        if !self.temp_dir.exists() {
            std::fs::create_dir_all(&self.temp_dir).map_err(|e| {
                AudioError::Config(format!(
                    "创建临时目录失败（{}）：{e}",
                    self.temp_dir.display()
                ))
            })?;
        }
        std::fs::write(&path, &req.audio).map_err(|e| {
            AudioError::Config(format!("写临时音频失败（{}）：{e}", path.display()))
        })?;
        *self.last_temp.lock().unwrap_or_else(|e| e.into_inner()) = Some(path.clone());
        // 从这一行起，所有返回路径（含 panic 展开）都会走 Drop 清理。
        let _guard = TempAudio::new(path.clone());

        let args = cfg.expand_args(&path, req.language.as_deref())?;
        debug!(
            command = %cfg.command,
            args = ?args,
            bytes = req.audio.len(),
            "启动本地 STT 进程"
        );

        let mut cmd = tokio::process::Command::new(cfg.command.trim());
        cmd.args(&args)
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            // 关键：超时后 future 被 drop，孙进程随之被杀。
            // 不设它，whisper 在大音频上会留下孤儿进程继续吃 CPU。
            .kill_on_drop(true);

        let child = cmd.spawn().map_err(|e| {
            AudioError::Config(format!(
                "本地 STT 可执行文件无法启动（{}）：{e}",
                cfg.command
            ))
        })?;

        let timeout_secs = cfg.timeout_seconds.max(1);
        let output = match tokio::time::timeout(
            Duration::from_secs(timeout_secs),
            child.wait_with_output(),
        )
        .await
        {
            Ok(Ok(o)) => o,
            Ok(Err(e)) => {
                return Err(AudioError::LocalFailed {
                    command: cfg.command.clone(),
                    detail: format!("等待进程失败：{e}"),
                })
            }
            Err(_) => {
                return Err(AudioError::Timeout {
                    backend: "local".to_string(),
                    seconds: timeout_secs,
                })
            }
        };

        if !output.status.success() {
            let code = output
                .status
                .code()
                .map(|c| c.to_string())
                .unwrap_or_else(|| "被信号终止".to_string());
            return Err(AudioError::LocalFailed {
                command: cfg.command.clone(),
                detail: format!(
                    "退出码 {code}，stderr: {}",
                    truncate_chars(String::from_utf8_lossy(&output.stderr).trim(), 400)
                ),
            });
        }

        let text = parse_local_output(&String::from_utf8_lossy(&output.stdout))?;
        let text = text.trim().to_string();
        if text.is_empty() {
            return Err(AudioError::EmptyResult);
        }

        Ok(SttResponse {
            text,
            language: req.language.clone(),
            duration_ms: Some(started.elapsed().as_millis() as u64),
            backend: "local".to_string(),
        })
    }

    fn name(&self) -> &str {
        "local"
    }

    fn is_available(&self) -> bool {
        command_available(&self.cfg.command)
    }

    fn model(&self) -> Option<&str> {
        self.cfg.model.as_deref()
    }
}

/// 从文件名取扩展名；没有就 `wav`。
///
/// 扩展名不是装饰：whisper.cpp 按扩展名选解码器，给 `.tmp` 会直接报
/// 「failed to read audio」。所以哪怕原文件名没扩展名，也要给个能用的。
fn extension_for(filename: &str) -> String {
    let ext = filename
        .rsplit_once('.')
        .map(|(_, e)| e.trim().to_ascii_lowercase())
        .filter(|e| !e.is_empty() && e.chars().all(|c| c.is_ascii_alphanumeric()))
        .unwrap_or_else(|| "wav".to_string());
    ext
}

/// 解析本地命令的 stdout。
///
/// 两种形态：
/// - 纯文本（whisper.cpp 默认、`-otxt`、自己写的脚本）；
/// - JSON（`-oj`）：`{"text": …}` / `{"transcription":[{"text": …}, …]}`
///   （whisper.cpp 的 segments 风格）。
///
/// 判据是「首字符是 `{` 且能解析成 JSON」——只有真 JSON 才按 JSON 处理，
/// 否则一段以 `{` 开头的正常台词会被误判。
fn parse_local_output(raw: &str) -> Result<String, AudioError> {
    let t = raw.trim();
    if t.is_empty() {
        return Err(AudioError::EmptyResult);
    }
    if t.starts_with('{') {
        if let Ok(v) = serde_json::from_str::<serde_json::Value>(t) {
            if let Some(s) = v.get("text").and_then(|x| x.as_str()) {
                return Ok(s.to_string());
            }
            for key in ["transcription", "segments"] {
                if let Some(arr) = v.get(key).and_then(|x| x.as_array()) {
                    let joined: String = arr
                        .iter()
                        .filter_map(|seg| seg.get("text").and_then(|x| x.as_str()))
                        .collect::<Vec<_>>()
                        .join("");
                    if !joined.trim().is_empty() {
                        return Ok(joined);
                    }
                }
            }
            if let Some(s) = v.get("result").and_then(|x| x.as_str()) {
                return Ok(s.to_string());
            }
            return Err(AudioError::BadResponse(format!(
                "本地 STT 输出是 JSON 但没有文本字段: {}",
                truncate_chars(t, 300)
            )));
        }
    }
    Ok(t.to_string())
}

/// 命令是否存在。
///
/// 带路径分隔符 → 直接判文件存在；否则按 `PATH` 逐目录找
/// （Windows 还要试 `.exe/.cmd/.bat/.com`，否则 `cmd` 会找不到 `cmd.exe`）。
pub fn command_available(command: &str) -> bool {
    let cmd = command.trim();
    if cmd.is_empty() {
        return false;
    }
    if cmd.contains('/') || cmd.contains('\\') {
        return Path::new(cmd).is_file();
    }
    let Some(path) = std::env::var_os("PATH") else {
        return false;
    };
    for dir in std::env::split_paths(&path) {
        if dir.join(cmd).is_file() {
            return true;
        }
        if cfg!(windows) {
            for ext in ["exe", "cmd", "bat", "com"] {
                if dir.join(format!("{cmd}.{ext}")).is_file() {
                    return true;
                }
            }
        }
    }
    false
}

// ---------------------------------------------------------------------------
// C. 测试后端
// ---------------------------------------------------------------------------

/// 预设结果的后端。测试与联调用。
///
/// 为什么它也要是「后端」而不是测试里的临时 impl：
/// 降级链（第一个失败 → 第二个接手）必须能被端到端验证，
/// 而真起一个坏掉的 whisper 进程既慢又不稳。
pub struct MockSttBackend {
    name: String,
    text: String,
    available: bool,
    fail: Option<AudioError>,
    calls: AtomicUsize,
}

impl std::fmt::Debug for MockSttBackend {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("MockSttBackend")
            .field("name", &self.name)
            .field("available", &self.available)
            .field("calls", &self.calls())
            .finish_non_exhaustive()
    }
}

impl MockSttBackend {
    /// 成功返回固定文本。
    pub fn new(text: impl Into<String>) -> Self {
        Self {
            name: "mock".to_string(),
            text: text.into(),
            available: true,
            fail: None,
            calls: AtomicUsize::new(0),
        }
    }

    /// 每次都失败（模拟上游挂了）。
    pub fn failing(err: AudioError) -> Self {
        Self {
            fail: Some(err),
            ..Self::new("")
        }
    }

    /// `is_available() == false`（模拟「本地模型没加载」）。
    pub fn unavailable() -> Self {
        Self {
            available: false,
            ..Self::new("")
        }
    }

    /// 换名字，便于在降级链里区分身份。
    pub fn with_name(mut self, name: impl Into<String>) -> Self {
        self.name = name.into();
        self
    }

    /// 被调用了几次。
    pub fn calls(&self) -> usize {
        self.calls.load(Ordering::SeqCst)
    }
}

#[async_trait]
impl SttBackend for MockSttBackend {
    async fn transcribe(&self, _req: SttRequest) -> Result<SttResponse, AudioError> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        if !self.available {
            return Err(AudioError::NotConfigured(format!(
                "后端 {} 不可用",
                self.name
            )));
        }
        if let Some(e) = &self.fail {
            return Err(e.clone());
        }
        Ok(SttResponse {
            text: self.text.clone(),
            language: Some("zh".to_string()),
            duration_ms: Some(1),
            backend: self.name.clone(),
        })
    }

    fn name(&self) -> &str {
        &self.name
    }

    fn is_available(&self) -> bool {
        self.available
    }
}

// ---------------------------------------------------------------------------
// 小工具
// ---------------------------------------------------------------------------

/// 转写用的 HTTP 客户端（长超时）。
fn default_http() -> reqwest::Client {
    reqwest::Client::builder()
        .timeout(Duration::from_secs(180))
        .connect_timeout(Duration::from_secs(10))
        .build()
        .unwrap_or_else(|_| reqwest::Client::new())
}

/// 探测用的 HTTP 客户端（短超时）。
fn probe_http() -> reqwest::Client {
    reqwest::Client::builder()
        .timeout(Duration::from_secs(8))
        .connect_timeout(Duration::from_secs(3))
        .build()
        .unwrap_or_else(|_| reqwest::Client::new())
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn request_builders_normalize_blank_fields() {
        let r = SttRequest::new(b"x".to_vec(), "a.wav")
            .with_language(Some("  "))
            .with_prompt(Some(" "));
        assert_eq!(r.language, None, "空白语言按没给处理");
        assert_eq!(r.prompt, None);
    }

    #[test]
    fn extension_defaults_and_sanitizes() {
        assert_eq!(extension_for("voice.wav"), "wav");
        assert_eq!(extension_for("A.MP3"), "mp3");
        assert_eq!(extension_for("noext"), "wav");
        assert_eq!(extension_for("weird.na me"), "wav", "非法扩展名退回 wav");
        assert_eq!(extension_for("x.") , "wav");
    }

    #[test]
    fn local_args_expand_placeholders() {
        let cfg = LocalSttConfig::new("/bin/whisper-cli")
            .with_model(Some("/models/ggml.bin"))
            .with_args(["-m", "{model}", "-f", "{input}", "-l", "{language}"]);
        let args = cfg
            .expand_args(Path::new("/tmp/a.wav"), Some("zh"))
            .expect("应能展开");
        assert_eq!(args[1], "/models/ggml.bin");
        assert_eq!(args[3], "/tmp/a.wav");
        assert_eq!(args[5], "zh");
    }

    #[test]
    fn local_args_missing_model_is_reported() {
        // 模板要 {model} 但没配 model → 明确报配置错，不是跑一个空 `-m ""`
        let cfg = LocalSttConfig::new("/bin/x").with_args(["-m", "{model}", "-f", "{input}"]);
        let e = cfg
            .expand_args(Path::new("/tmp/a.wav"), None)
            .expect_err("缺 model 必须报错");
        assert!(matches!(e, AudioError::Config(_)), "{e:?}");
        assert!(e.to_string().contains("{model}"), "{e}");
    }

    #[test]
    fn local_default_args_are_whisper_cpp_shape() {
        let cfg = LocalSttConfig::new("/bin/x").with_model(Some("/m.bin"));
        let args = cfg.expand_args(Path::new("/tmp/a.wav"), None).unwrap();
        assert_eq!(args, vec!["-m", "/m.bin", "-f", "/tmp/a.wav", "-nt"]);
    }

    #[test]
    fn local_timeout_is_never_zero() {
        assert_eq!(LocalSttConfig::new("x").with_timeout(0).timeout_seconds, 1);
    }

    #[test]
    fn parse_plain_and_json_outputs() {
        assert_eq!(parse_local_output("  你好世界\n").unwrap(), "你好世界");
        assert_eq!(
            parse_local_output(r#"{"text":"你好"}"#).unwrap(),
            "你好"
        );
        assert_eq!(
            parse_local_output(r#"{"transcription":[{"text":" 你"},{"text":"好"}]}"#).unwrap(),
            " 你好"
        );
        assert_eq!(
            parse_local_output(r#"{"result":"完成"}"#).unwrap(),
            "完成"
        );
    }

    #[test]
    fn parse_empty_output_is_an_error() {
        assert!(matches!(
            parse_local_output("   \n").unwrap_err(),
            AudioError::EmptyResult
        ));
    }

    #[test]
    fn parse_json_without_text_is_bad_response() {
        let e = parse_local_output(r#"{"foo":1}"#).unwrap_err();
        assert!(matches!(e, AudioError::BadResponse(_)), "{e:?}");
    }

    #[test]
    fn brace_prefixed_plain_text_is_not_treated_as_json() {
        // 以 { 开头但解析不了 → 当普通文本，而不是报「结构不对」
        assert_eq!(parse_local_output("{这不是 JSON").unwrap(), "{这不是 JSON");
    }

    #[test]
    fn models_endpoint_strips_full_transcription_path() {
        assert_eq!(
            models_endpoint("http://h:3000/v1"),
            "http://h:3000/v1/models"
        );
        assert_eq!(
            models_endpoint("http://h:3000/v1/"),
            "http://h:3000/v1/models"
        );
        // 用户把完整路径填进 base_url
        assert_eq!(
            models_endpoint("http://h:3000/v1/audio/transcriptions"),
            "http://h:3000/v1/models"
        );
    }

    #[test]
    fn model_list_parses_three_shapes() {
        let a = parse_model_list(br#"{"data":[{"id":"whisper-1"},{"id":"paraformer-v2"}]}"#)
            .expect("openai 形态");
        assert_eq!(a, vec!["whisper-1", "paraformer-v2"]);

        let b = parse_model_list(br#"{"models":["w1"]}"#).expect("ollama 形态");
        assert_eq!(b, vec!["w1"]);

        let c = parse_model_list(br#"["w1","w2"]"#).expect("裸数组");
        assert_eq!(c, vec!["w1", "w2"]);

        assert!(parse_model_list(br#"{"foo":1}"#).is_err());
        assert!(parse_model_list(b"not json").is_err());
    }
}

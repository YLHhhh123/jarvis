//! 从 TOML 文件加载运行配置。
//!
//! 设计取舍（每条都写了为什么）：
//!
//! 1. **默认值打底，文件只写差异**。
//!    先把 `AppConfig::default()` 展开成一份完整的 TOML 值，再把文件内容逐层覆盖上去。
//!    这样「字段漏写」走的是默认值而不是解析错误，配置文件升级也不必回填老字段。
//! 2. **凭据不进文件**。
//!    `JARVIS_LLM_KEY` / `JARVIS_EMBED_KEY` 两个专用环境变量优先级最高 ——
//!    配置文件通常跟着仓库走，把 key 写进去等于给未来某次误提交埋雷。
//! 3. **相对路径相对配置文件**。
//!    `jarvis --config /etc/jarvis/jarvis.toml` 时，用户期望 `jarvis-data/memory.db`
//!    落在 `/etc/jarvis` 旁边，而不是他敲命令时所在的目录。基准目录在 [`load`] 里
//!    一次性定死，避免后面每个使用点各算一遍。
//! 4. **没有配置文件是正常路径**。
//!    首次启动直接跑默认配置，只打一条日志说明来源。
//! 5. **凭据缺失在启动时暴露**。
//!    见 [`AppConfig::require_llm_credentials`]：等到第一次对话才炸，排查成本高一个数量级。
//!
//! 环境变量覆盖分两层：
//!
//! ```text
//! JARVIS__LLM__API_KEY   通用覆盖：JARVIS__<节>__<字段>，值按字段原类型转换
//! JARVIS_LLM_KEY         专用覆盖：凭据专用，优先级最高
//! ```
//!
//! 通用覆盖存在的原因是配置文件里有一堆运维会临时改的开关
//! （超时、并发、日志级别），让它能进容器环境变量比拼一份新文件省事。

use std::path::{Path, PathBuf};

use anyhow::{bail, Context, Result};
use serde::{Deserialize, Serialize};
use tracing::{info, warn};

/// 缺省配置文件名（在当前目录查找）。
pub const DEFAULT_CONFIG_FILE: &str = "jarvis.toml";

/// LLM 凭据环境变量。优先级高于文件里的 `llm.api_key`。
pub const ENV_LLM_KEY: &str = "JARVIS_LLM_KEY";

/// 嵌入模型凭据环境变量。
pub const ENV_EMBED_KEY: &str = "JARVIS_EMBED_KEY";

/// STT 凭据环境变量（与 `JARVIS_EMBED_KEY` 同一套约定：专用变量优先级最高）。
pub const ENV_AUDIO_STT_KEY: &str = "JARVIS_AUDIO_STT_KEY";

/// TTS 凭据环境变量。
pub const ENV_AUDIO_TTS_KEY: &str = "JARVIS_AUDIO_TTS_KEY";

/// 通用覆盖前缀：`JARVIS__<节>__<字段>`（节与字段名大写）。
pub const ENV_PREFIX: &str = "JARVIS__";

/// 语音层的专用覆盖前缀：`JARVIS_AUDIO__<方向>__<字段>`。
///
/// 为什么要多一套前缀：`[audio.stt]` / `[audio.tts]` 是**嵌套**的，
/// 通用写法会变成 `JARVIS__AUDIO__STT__API_KEY`（四个下划线连着看很别扭），
/// 运维配置语音时更习惯 `JARVIS_AUDIO__STT__API_KEY`。两套都支持，
/// 专用前缀后应用，因此同名项冲突时专用前缀赢。
pub const ENV_AUDIO_PREFIX: &str = "JARVIS_AUDIO__";

// ---------------------------------------------------------------------------
// 结构
// ---------------------------------------------------------------------------

/// 顶层配置。字段与 `jarvis.toml` 的节一一对应。
///
/// `#[serde(default)]` 挂在容器上：任何一个节整体缺省时走 `Default`，
/// 而不是「missing field」错误。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct AppConfig {
    /// 主对话模型。
    pub llm: LlmSection,
    /// 向量模型。
    pub embedding: EmbeddingSection,
    /// 记忆层。
    pub memory: MemorySection,
    /// 人格层。
    pub persona: PersonaSection,
    /// 执行部。
    pub exec: ExecSection,
    /// 日志。
    pub logging: LoggingSection,
    /// 语音能力（STT / TTS）。
    pub audio: AudioSection,
    /// Web 搜索（`[websearch]`）。
    ///
    /// **缺省关闭**：没有 `[websearch]` 节时 `providers` 为空，
    /// 装配方不注册 `web_search` 工具 —— 模型看不见它，行为与改造前逐字相同。
    pub websearch: WebSearchSection,
    /// HTTP 服务与 OpenAI 兼容层。
    pub server: ServerSection,
    /// 多智能体团队。
    ///
    /// **缺省关闭**：没有 `[team]` 节时 `enable = false`，装配方走纯
    /// `Orchestrator`，行为与改造前逐字相同。这条默认值是整次改造的
    /// 向后兼容基石 —— 现有 773 个测试全靠它保持绿。
    pub team: TeamSection,
    /// 跨进程钩子宿主（`[hooks]`）。
    ///
    /// **缺省关闭**：没有 `[hooks]` 节时 `enabled = false`，装配方走进程内
    /// 内置插件，行为与改造前逐字相同。
    ///
    /// # 为什么必须显式打开
    ///
    /// 打开意味着**多起一个子进程**（Python 解释器 + 64 个插件模块）。
    /// 那带来启动延迟、内存占用与一个新的失败点。而这些代价只在「你真的
    /// 要用 Python 插件」时才值得付 —— 只跑内置 Rust 插件的部署不该背它。
    ///
    /// 反过来，默认关掉也让这次改造对既有部署**零影响**：不写这一节，
    /// 装配出来的东西与之前逐字相同。
    pub hooks: HooksSection,
    /// 大脑插件覆盖层（`[brain.plugins.*]`）。
    ///
    /// **这是覆盖层，不是替代品**：`[llm]` / `[audio.*]` / `[team]` 这些
    /// 老配置节继续有效，`[brain.plugins]` 只用来「改写其中某几个键」
    /// 或「换一个实现」。
    ///
    /// 合并逻辑与理由见 [`crate::brain_plugins::merge_configs`]。
    /// 空节 = 完全走老配置节转换，现有部署行为零变化。
    pub brain: crate::brain_plugins::BrainSection,
    /// 定时任务（`[cron]`）。
    ///
    /// **缺省关闭**：没有 `[cron]` 节时 `enabled = false`，进程不起调度器，
    /// 提示词里也不会出现那三个工具。理由与 `[team]` 相同 —— 新增的后台
    /// 行为必须显式开关，否则「升级之后它自己开始动」是没人想要的结果。
    pub cron: CronSection,
    /// 知识库（`[knowledge]`）。
    ///
    /// **缺省关闭**：没有 `[knowledge]` 节时 `enabled = false`，不建库文件、
    /// 不注册 `search_knowledge` / `list_knowledge` 两个工具。理由与 `[team]` /
    /// `[cron]` 相同 —— 注册一个永远失败的工具会让模型学会「调了也没用」。
    pub knowledge: KnowledgeSection,
}

/// 主对话模型配置。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct LlmSection {
    /// OpenAI 兼容端点。带不带 `/v1` 都可以，客户端会自己拼 `/chat/completions`。
    pub base_url: String,
    /// 凭据。留空则由 `JARVIS_LLM_KEY` 补上。
    ///
    /// 默认空串而不是 `Option<String>`：调用方只关心「有没有值」，
    /// 少一层 `Option` 就少一处 `unwrap`。
    pub api_key: String,
    /// 模型名。
    pub model: String,
    /// 单次请求超时（秒）。长提示词首字节可能十几秒，120s 是够用的起点。
    pub timeout_seconds: u64,
    /// 可重试错误（网络抖动 / 429 / 5xx）的重试次数。
    pub max_retries: u32,
    /// 采样温度。
    pub temperature: f32,
    /// 单次输出上限。
    pub max_tokens: u32,
    /// 是否把对话 provider 跑在**独立进程**里。
    ///
    /// # 默认关闭的理由
    ///
    /// 进程隔离能拦住 `abort()`（`catch_unwind` 和 `tokio::spawn` 都拦不住
    /// 进程级终止），代价是每次调用多一次跨进程往返。
    ///
    /// 实测数据（`examples/isolation_cost.rs`）：非流式 0.4 ms/轮，
    /// 占 LLM 延迟的 0.05% —— 完全可以接受。但它仍然是**额外**的一层，
    /// 默认该保持最简形态。需要时显式打开。
    ///
    /// # 什么时候该打开
    ///
    /// - provider 是第三方 / 不可信代码
    /// - 需要「插件崩了服务不倒」的强保证
    /// - 多版本 provider 并行（自迭代场景）
    pub isolate: bool,
}

impl Default for LlmSection {
    fn default() -> Self {
        Self {
            // 默认指向本机 newapi/one-api 常见端口；真实部署一般会在文件里覆盖。
            base_url: "http://127.0.0.1:3000/v1".to_string(),
            api_key: String::new(),
            model: "sensenova-6.8-flash-lite".to_string(),
            timeout_seconds: 120,
            max_retries: 2,
            temperature: 0.7,
            max_tokens: 4096,
            // 默认不隔离：保持最简形态，需要时显式打开。
            isolate: false,
        }
    }
}

/// 向量模型配置。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct EmbeddingSection {
    /// OpenAI 兼容端点。
    pub base_url: String,
    /// 凭据。留空则由 `JARVIS_EMBED_KEY` 补上。
    pub api_key: String,
    /// 模型名。
    pub model: String,
    /// 单批条数。太大容易被上游按请求体大小拒掉，32 是稳妥值。
    pub batch_size: usize,
    /// 单批超时（秒）。
    pub timeout_seconds: u64,
}

impl Default for EmbeddingSection {
    fn default() -> Self {
        Self {
            base_url: "http://127.0.0.1:3000/v1".to_string(),
            api_key: String::new(),
            model: "nvidia/nemotron-3.5-embed-8b".to_string(),
            batch_size: 32,
            timeout_seconds: 60,
        }
    }
}

/// 记忆层配置。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct MemorySection {
    /// 记忆库路径。相对路径相对配置文件所在目录。
    pub db_path: PathBuf,
    /// 向量索引路径。同样相对配置文件所在目录。
    pub index_path: PathBuf,
    /// 默认召回条数。
    pub top_k: usize,
    /// 时效衰减半衰期（小时）。越小衰减越快。
    ///
    /// 用小时而不是天：调参时想要的粒度是「半天还是三天」，
    /// 而不是「0.5 天还是 3 天」——后者容易在 TOML 里写成 0.5 再被手滑改成 0。
    pub half_life_hours: f64,
    /// 压缩链（`Full → Summary → Kernel` + Kernel 合并）。
    ///
    /// # 为什么默认**关闭**
    ///
    /// 压缩要调 LLM —— 那意味着**成本**与**延迟**，而这两件事不该由
    /// 升级动作替用户决定。设为默认 `false` 时：
    ///
    /// - 不起后台定时器（零足迹）；
    /// - `resolution` 列仍然存在且全部是 `Full`；
    /// - 行为与改造前逐字一致（`Full` 永不真删，所以一条都不会被删）。
    ///
    /// 打开它要显式写 `[memory.compress] enabled = true`。
    pub compress: CompressSection,
}

impl Default for MemorySection {
    fn default() -> Self {
        Self {
            db_path: PathBuf::from("jarvis-data/memory.db"),
            index_path: PathBuf::from("jarvis-data/vectors.bin"),
            top_k: 8,
            // 168 小时 = 7 天：一周前的偏好还该被想起来，一月前的临时结论不该再干扰。
            half_life_hours: 168.0,
            // 默认关闭：压缩要花 LLM 的钱，那件事该由用户决定。
            compress: CompressSection::default(),
        }
    }
}

/// 记忆压缩配置（`[memory.compress]`）。
///
/// # 为什么单开一节而不是平铺进 `[memory]`
///
/// `[memory]` 的四个字段（`db_path` / `index_path` / `top_k` /
/// `half_life_hours`）都是**读路径**参数 —— 它们决定「召回到什么」。
/// 而压缩是**写路径**的后台维护，它要调 LLM、要花时间、要改数据。
///
/// 混在一起会让「我只想改召回条数」的运维在保存配置时不小心
/// 打开压缩（因为那一节里有个 `enabled`）。分节之后，
/// 「压缩是另一件事」在配置文件里一眼可见。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct CompressSection {
    /// 是否启用压缩链。**默认 `false`。**
    ///
    /// `false` 时：不起后台定时器、不调任何 LLM、库里的
    /// `resolution` 全部保持 `Full`（于是没有一条记忆会被物理删除）。
    pub enabled: bool,
    /// 单轮最多处理多少条。默认 20。
    ///
    /// 每一条是一次 LLM 往返，所以这个数字直接决定「一轮花多久」。
    /// 20 条 × 几百毫秒 ≈ 几秒 —— 在空闲窗口里可以接受；
    /// 调大到几百会让一轮跑几分钟，期间配置热重载会等不到。
    pub batch_size: usize,
    /// 压缩结果最多占原文的比例。默认 0.8。
    ///
    /// 调高（比如 0.95）= 放宽「必须明显更短」的要求，会让更多
    /// 保守的摘要通过；调低 = 要求更狠的压缩，但可能大量失败。
    pub max_ratio: f32,
    /// 是否检查「关键信息没丢」（否定词 / 数字 / 专有名词）。默认 `true`。
    ///
    /// **关掉它等于放弃「否定词不丢」这条保证。** 只有在
    /// 「压缩器有语义改写能力、字面比对误报太多」时才该关。
    pub check_key_tokens: bool,
    /// 同 owner 攒多少条 `Kernel` 才合并。默认 3。
    pub merge_threshold: usize,
    /// 一条 `Full` 多久没用才压成 `Summary`（天）。默认 60。
    pub summary_after_idle_days: u32,
    /// 一条 `Summary` 多久没用才压成 `Kernel`（天）。默认 120。
    pub kernel_after_idle_days: u32,
    /// 两轮压缩之间至少隔多久（小时）。默认 1（= 3600 秒）。
    ///
    /// 用小时而不是毫秒：运维调这个参数时想的是「一小时一次还是
    /// 一天一次」，而不是「3600000」。
    pub min_interval_hours: f64,
}

impl Default for CompressSection {
    fn default() -> Self {
        Self {
            enabled: false,
            batch_size: 20,
            max_ratio: 0.8,
            check_key_tokens: true,
            merge_threshold: 3,
            summary_after_idle_days: 60,
            kernel_after_idle_days: 120,
            min_interval_hours: 1.0,
        }
    }
}

impl CompressSection {
    /// 转成 core 的 `CompressionConfig`。
    ///
    /// # 为什么这个转换要在这里（而不是让 core 读 TOML）
    ///
    /// core 不认识 TOML —— 那是「部署形态」的选择（见 `jarvis-core`
    /// 的 `config.rs` 注释）。所以单位换算（小时 → 毫秒）
    /// 与默认值兜底都在这一层做。
    pub fn to_config(&self) -> jarvis_core::store::life::CompressionConfig {
        jarvis_core::store::life::CompressionConfig {
            batch_size: self.batch_size.max(1),
            // 夹进 (0,1]：0 会让所有压缩都失败（任何结果都比 0 长），
            // 而 >1 等于关掉「必须更短」这条检查。
            max_ratio: if self.max_ratio > 0.0 && self.max_ratio <= 1.0 {
                self.max_ratio
            } else {
                0.8
            },
            check_key_tokens: self.check_key_tokens,
            merge_threshold: self.merge_threshold.max(2),
            summary_after_idle_days: self.summary_after_idle_days,
            kernel_after_idle_days: self.kernel_after_idle_days,
            min_interval_ms: {
                let ms = (self.min_interval_hours.max(0.0) * 3_600_000.0) as i64;
                // 下限 1 分钟：0 或负数会让「同一时刻跑两次」不再被挡住，
                // 那是幂等保护的核心，不该被一个手滑的配置关掉。
                ms.max(60_000)
            },
        }
    }
}

/// 人格层配置。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct PersonaSection {
    /// 人格库路径。相对路径相对配置文件所在目录。
    pub db_path: PathBuf,
    /// 默认人格 id。空串表示不启用。
    pub default_persona_id: String,
    /// 人格演化（反思）开关。
    ///
    /// **默认 `false`**。这是整条链上唯一会自动改人格的东西，
    /// 默认关的理由：一个部署如果从没读过这份配置，它得到的行为必须与
    /// 接入演化之前**一模一样**。默认开等于让所有既有部署在升级后
    /// 静默改变行为，而「人格变了」这类故障没人能追溯到是哪一轮。
    ///
    /// 打开需要显式写 `[persona] evolve = true`，写它的人必然知道自己在开什么。
    pub evolve: bool,
    /// 至少积累多少轮才反思。默认 10 轮（= 20 条消息，与反思器的样本量门槛对齐）。
    pub evolve_min_turns: usize,
    /// 两次反思之间的冷却轮数。默认 20。
    pub evolve_cooldown_turns: usize,
    /// 候选落地的置信度下限。默认 0.15（高于守卫的结构性下限 0.05）。
    pub evolve_min_confidence: f32,
}

impl Default for PersonaSection {
    fn default() -> Self {
        let d = jarvis_brain::EvolveConfig::default();
        Self {
            db_path: PathBuf::from("jarvis-data/persona.db"),
            default_persona_id: String::new(),
            // 不写死字面量 false，而是跟随库里的默认值 ——
            // 两处各写一份时，改一处忘另一处就会出现「配置说关、库里说开」。
            evolve: d.enabled,
            evolve_min_turns: d.min_turns_between,
            evolve_cooldown_turns: d.cooldown_turns,
            evolve_min_confidence: d.min_confidence,
        }
    }
}

/// 把配置里的演化参数转成决策部用的 [`jarvis_brain::EvolveConfig`]。
///
/// 为什么不直接让 `PersonaSection` 复用 `EvolveConfig`：
/// 配置层要做的是「TOML 能读、能写、能序列化」，而 `EvolveConfig` 是
/// 运行时策略、不该带 `Serialize`。两边字段名也不该强绑 ——
/// 改运行时字段名不应该变成破坏配置文件兼容性的变更。
impl PersonaSection {
    pub fn to_evolve_config(&self) -> jarvis_brain::EvolveConfig {
        jarvis_brain::EvolveConfig {
            min_turns_between: self.evolve_min_turns,
            cooldown_turns: self.evolve_cooldown_turns,
            enabled: self.evolve,
            min_confidence: self.evolve_min_confidence,
        }
    }
}

/// 执行部配置。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct ExecSection {
    /// 单任务超时（秒）。
    pub timeout_seconds: u64,
    /// 并发任务上限。
    pub max_concurrent: usize,
    /// 命令白名单。空表示不限制。
    pub allowed_commands: Vec<String>,
    /// 执行部要连接的端点。空 = 起本地子进程。
    ///
    /// # 这是「让 AI 操作另一台机器」的开关
    ///
    /// 填了它，决策部不再 spawn 一个本地 `jarvis exec`，而是连过去 ——
    /// 于是那条链路上所有命令都在**那台机器**上跑。
    ///
    /// 格式与 `jarvis brain --exec-endpoint` 一致（`TransportEndpoint`）：
    ///
    /// ```toml
    /// [exec]
    /// # 连本机另一个进程（调试用，不占 stdio）
    /// endpoint = "tcp:127.0.0.1:7788"
    ///
    /// # 连主力机（那台机器上要跑 `jarvis exec --listen tcp:0.0.0.0:7788`）
    /// endpoint = "tcp:192.168.1.50:7788"
    ///
    /// # 连 Unix socket（同一台 Linux 机器上更安全，不占端口）
    /// endpoint = "unix:/run/jarvis-exec.sock"
    /// ```
    ///
    /// # 为什么默认空而不是默认连本机 TCP
    ///
    /// spawn 子进程是**开箱可用**的（不需要先起另一个进程）；
    /// 默认连 TCP 会让「刚装完就跑不起来」—— 用户得先手动起执行部。
    /// 空值的语义是「我帮你起一个」，这对新用户是对的。
    ///
    /// # 安全提醒
    ///
    /// 填了远端端点等于把那台机器的 shell 交给决策部。协议**没有内建鉴权**
    /// （`jarvis-exec` 的 TCP 监听接受任何连上来的决策部）。
    /// 所以：
    /// - 只在可信网络里用（同一台机器的 loopback、或加密隧道里）
    /// - 需要跨公网时，套 WireGuard / SSH 隧道，不要直接暴露端口
    pub endpoint: Option<String>,
    /// 执行部监听端点。空 = 不监听（只做 stdio 子进程）。
    ///
    /// # 什么时候要填
    ///
    /// 只有当这台机器要**被别的决策部连**时才填 —— 也就是
    /// 「这台是主力机，我要让远端的 AI 操作它」这个场景。
    ///
    /// ```toml
    /// [exec]
    /// # 在本机的所有网卡上监听，让局域网里的决策部连过来
    /// listen = "tcp:0.0.0.0:7788"
    ///
    /// # 只在本机监听（更安全，配合 SSH 端口转发用这个）
    /// listen = "tcp:127.0.0.1:7788"
    /// ```
    ///
    /// # 为什么绑 0.0.0.0 要说清风险
    ///
    /// `0.0.0.0` 意味着同网段任何人都能连上来执行命令。默认示例里
    /// 我写的是 `127.0.0.1` —— 配合 `ssh -L 7788:127.0.0.1:7788 主力机`
    /// 就能安全地用，不需要把端口暴露出去。
    pub listen: Option<String>,
    /// MCP 服务端的配置。空 = 只用本地子进程。
    ///
    /// # 为什么它是数组而不是 map
    ///
    /// MCP 服务端需要**有序**启动与关闭（后起的可能依赖先起的），
    /// 而且同一个命令可以用不同参数起多个实例（两个不同目录的
    /// filesystem server）。用 `name` 做键的 map 表达不了这两点。
    ///
    /// # 为什么放在 `[exec]` 而不是 `[brain]`
    ///
    /// MCP 是**执行后端**：决策部把「调这个工具」下发成任务，执行部
    /// 去连服务端、拿结果。跟 `allowed_commands` 同属「执行面怎么开」，
    /// 不该混进大脑的插件配置。
    pub mcp_servers: Vec<McpServerEntry>,
}

/// 一个 MCP 服务端的配置（`[[exec.mcp_servers]]`）。
///
/// 形状与 `jarvis-exec` 的 `McpServerConfig` 对应，但不直接复用那个类型：
/// 配置层不该依赖执行部 crate 的具体类型 —— 那会让「改执行部」变成
/// 「改配置格式」。中间这一层很薄（一个转换函数），换来的是格式稳定。
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct McpServerEntry {
    /// 唯一名字。同时是 `mcp:<name>.<tool>` 里的 `<name>`。
    pub name: String,
    /// 可执行文件或命令。
    pub command: String,
    /// 参数。
    pub args: Vec<String>,
    /// 环境变量（`[[exec.mcp_servers]]` 下用内联表写）。
    pub env: std::collections::BTreeMap<String, String>,
    /// 只允许调这些工具（空 = 全部）。
    ///
    /// # 为什么默认全开但建议收紧
    ///
    /// 一个 MCP 服务端可能暴露几十个工具，其中有些是写操作。
    /// 默认全开是为了「接上就能用」，但生产部署应该显式列出允许的。
    /// `doctor` 会对空列表给 warn。
    pub allowed_tools: Vec<String>,
    /// 单次工具调用的等待上限（秒）。
    pub call_timeout_seconds: u64,
    /// 是否启用。缺省 true —— 写了这一节就是想用它。
    pub enabled: bool,
}

impl Default for McpServerEntry {
    fn default() -> Self {
        Self {
            name: String::new(),
            command: String::new(),
            args: Vec::new(),
            env: std::collections::BTreeMap::new(),
            allowed_tools: Vec::new(),
            call_timeout_seconds: 20,
            enabled: true,
        }
    }
}

impl McpServerEntry {
    /// 校验：能不能拿去起进程。
    ///
    /// 只查「有没有」不查「对不对」—— 命令是否存在、参数是否合法，
    /// 那是 `exec --listen` 起来时才能知道的，配置阶段判断不了。
    pub fn validate(&self) -> Result<(), String> {
        if self.name.trim().is_empty() {
            return Err("MCP 服务端的 name 不能为空（它是 mcp:<name>.<tool> 的前缀）".into());
        }
        if !self
            .name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
        {
            return Err(format!(
                "MCP 服务端 name {:?} 含非法字符：只允许 ASCII 字母/数字与 - _（它要拼进 mcp: 前缀）",
                self.name
            ));
        }
        if self.command.trim().is_empty() {
            return Err(format!("MCP 服务端 {:?} 的 command 不能为空", self.name));
        }
        if self.call_timeout_seconds == 0 {
            return Err(format!(
                "MCP 服务端 {:?} 的 call_timeout_seconds 不能为 0（会立即超时）",
                self.name
            ));
        }
        Ok(())
    }

    /// 转成执行部的配置类型。
    pub fn to_exec_config(&self) -> jarvis_exec::builtin::mcp::McpServerConfig {
        let mut cfg =
            jarvis_exec::builtin::mcp::McpServerConfig::new(self.name.clone(), self.command.clone())
                .with_args(self.args.clone())
                .with_allowed_tools(self.allowed_tools.clone());
        if !self.env.is_empty() {
            cfg = cfg.with_env(self.env.iter().map(|(k, v)| (k.clone(), v.clone())).collect());
        }
        cfg.call_timeout = std::time::Duration::from_secs(self.call_timeout_seconds);
        cfg
    }
}

impl Default for ExecSection {
    fn default() -> Self {
        Self {
            timeout_seconds: 1800,
            max_concurrent: 4,
            allowed_commands: Vec::new(),
            endpoint: None,
            listen: None,
            mcp_servers: Vec::new(),
        }
    }
}

/// 日志配置。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct LoggingSection {
    /// 级别。接受 `trace/debug/info/warn/error/off`，
    /// 也接受 `EnvFilter` 写法（`jarvis=debug,warn`）。
    pub level: String,
}

impl Default for LoggingSection {
    fn default() -> Self {
        Self {
            level: "info".to_string(),
        }
    }
}

/// HTTP 服务与 OpenAI 兼容层配置（`[server]`）。
///
/// 这块配置只在 `jarvis serve` 下有意义，`jarvis chat` 读了也不用 ——
/// 但放在同一个 `AppConfig` 里而不是单独的 serve 配置文件，是因为
/// **一份配置描述一个进程**：拆成两份后，「同一个目录下两个文件都要对」
/// 会变成部署时最容易搞错的一环。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct ServerSection {
    /// OpenAI 兼容层的鉴权。
    pub api_keys: ApiKeysSection,
    /// 启用的消息入口（`jarvis serve` 用）。
    ///
    /// # 为什么入口是配置而不是命令行开关
    ///
    /// 入口形态因部署而异：开发用 REPL，生产用 HTTP，内网可能用 Unix socket，
    /// 异步场景用消息队列。这些只是「怎么把一句话交给大脑」，是**部署差异**。
    /// 做成命令行开关意味着每加一种入口都要改 `main.rs` 的 match；
    /// 做成配置列表则新增入口只需注册一个实现。
    ///
    /// # 默认值与向后兼容
    ///
    /// 缺省 `["http"]` —— 与改造前 `jarvis serve` 的行为逐字一致。
    /// 不写这一项时行为不变，这是整次改造的兼容基石。
    pub ingress: Vec<String>,
    /// 监听地址。空串 = 用命令行 `--bind`（`serve` 子命令的默认值）。
    ///
    /// 为什么允许两处都能配：命令行是「这一次怎么跑」，配置是
    /// 「这个部署常态怎么跑」。命令行优先，因为它更临时、更明确。
    pub bind: String,
}

impl Default for ServerSection {
    fn default() -> Self {
        Self {
            api_keys: ApiKeysSection::default(),
            // 缺省只开 http：与改造前一致。
            ingress: vec!["http".to_string()],
            bind: String::new(),
        }
    }
}

impl ServerSection {
    /// 归一化后的入口名列表（小写、去空白、去重保序）。
    ///
    /// 空列表回落到 `["http"]` 而不是「什么都不起」：一个不监听任何入口的
    /// `serve` 进程会立刻退出，而用户看到的只是「服务没起来」。
    /// 宁可回到缺省行为，也不要一个静默的死进程。
    pub fn ingress_names(&self) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        for raw in &self.ingress {
            let name = raw.trim().to_ascii_lowercase().replace('-', "_");
            if name.is_empty() || out.contains(&name) {
                continue;
            }
            out.push(name);
        }
        if out.is_empty() {
            out.push("http".to_string());
        }
        out
    }

    /// 实际使用的监听地址：配置优先，否则用调用方给的默认值。
    pub fn bind_or<'a>(&'a self, fallback: &'a str) -> &'a str {
        let configured = self.bind.trim();
        if configured.is_empty() {
            fallback
        } else {
            configured
        }
    }
}

/// API key 表（`[server.api_keys]`）。
///
/// **空表 = 不鉴权**。这是刻意支持的形态：内网单机部署、反代后面加白名单
/// 都能工作，强行要求填 key 只会让第一次跑起来变麻烦。
/// 代价是启动时必须打一条 WARNING（见 `server_mode::serve`），
/// 否则「以为有鉴权、其实裸奔」是迟早的事故。
#[derive(Debug, Clone, Default, Deserialize, Serialize)]
#[serde(default)]
pub struct ApiKeysSection {
    /// 允许的 key。一条都不写 = 不校验。
    ///
    /// 用数组而不是单值：一个进程经常要同时服务几个客户端（语音助手 App、
    /// 网页调试页、别家适配器），每个一 key 才能在日志与限流里区分开。
    pub keys: Vec<String>,
}

impl ApiKeysSection {
    /// 去掉空白项之后是否还有有效 key。
    pub fn is_enabled(&self) -> bool {
        self.keys.iter().any(|k| !k.trim().is_empty())
    }
}

// ---------------------------------------------------------------------------
// 知识库（`[knowledge]`）
// ---------------------------------------------------------------------------

/// 知识库配置（`[knowledge]`）。
///
/// ```toml
/// [knowledge]
/// enabled = true
/// db_path = ""            # 空 = <data_dir>/knowledge.db
/// chunk_target = 600
/// chunk_overlap = 80
/// top_k = 5
/// ```
///
/// # 整节缺省 = 关闭
///
/// 与 `[team]` / `[cron]` 同一条约定：新增能力必须显式开关。
/// 关闭时**不建库、不注册工具** —— 模型连 `search_knowledge` 这个名字
/// 都看不见。注册一个永远失败的工具比不注册更糟：它会把模型训练成
/// 「这个工具调了也没用」，然后在某天真的配了知识库之后仍然不去调它。
///
/// # 为什么 `db_path` 是字符串而不是 `PathBuf`
///
/// 同 `[cron] path`：空串有明确语义（「用 data_dir 下的默认位置」）。
/// `PathBuf` 的空值与「没填」无法区分，语义会含糊。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct KnowledgeSection {
    /// 总开关。`false` = 知识库完全不存在。
    pub enabled: bool,
    /// 数据库路径。空 = `<data_dir>/knowledge.db`。
    ///
    /// 相对路径按配置文件所在目录解析（与 `[memory] db_path` 同一口径）。
    pub db_path: String,
    /// 分块目标长度（字符数）。
    ///
    /// 0 会被抬到默认值 600 —— 见 [`jarvis_core::kb::chunk`] 的模块文档。
    pub chunk_target: usize,
    /// 相邻块的重叠长度（字符数）。0 会被抬到默认值 80。
    ///
    /// 重叠挡住「答案正好跨在块边界」这一类切分损失。
    /// 太大（> 200）会让相邻块高度重复，检索时同一段内容挤占 top_k。
    pub chunk_overlap: usize,
    /// 检索默认返回条数。0 会被抬到 1。
    pub top_k: usize,
}

impl Default for KnowledgeSection {
    fn default() -> Self {
        Self {
            // 缺省关闭 —— 见类型文档
            enabled: false,
            // 空 = data_dir/knowledge.db
            db_path: String::new(),
            chunk_target: jarvis_core::kb::DEFAULT_CHUNK_TARGET,
            chunk_overlap: jarvis_core::kb::DEFAULT_CHUNK_OVERLAP,
            top_k: 5,
        }
    }
}

impl KnowledgeSection {
    /// 解析出实际要用的库文件路径。
    ///
    /// `data_dir` 由调用方给（CLI 的 `--data-dir` 或平台默认目录）——
    /// 这一层不知道它是怎么算出来的，也不该知道。
    pub fn resolved_db_path(&self, data_dir: &Path) -> PathBuf {
        let raw = self.db_path.trim();
        if raw.is_empty() {
            return data_dir.join("knowledge.db");
        }
        absolutize(data_dir, Path::new(raw))
    }

    /// 归一化后的分块参数（0 值已替换成默认）。
    pub fn chunking(&self) -> (usize, usize) {
        let t = if self.chunk_target == 0 {
            jarvis_core::kb::DEFAULT_CHUNK_TARGET
        } else {
            self.chunk_target
        };
        let o = if self.chunk_overlap == 0 {
            jarvis_core::kb::DEFAULT_CHUNK_OVERLAP
        } else {
            self.chunk_overlap
        };
        (t, o)
    }

    /// 归一化后的 top_k（至少 1）。
    pub fn top_k_or_default(&self) -> usize {
        self.top_k.max(1)
    }
}

// ---------------------------------------------------------------------------
// 定时任务（`[cron]`）
// ---------------------------------------------------------------------------

/// 定时任务配置（`[cron]`）。
///
/// # 整节缺省 = 关闭
///
/// 与 `[team]` 同一条约定：新增的**后台行为**必须显式开关。一个升级后
/// 自己开始按日历动东西的进程，比一个什么都不做的进程危险得多 ——
/// 而用户在那之前根本不知道有这回事。
///
/// # 为什么 `path` 是字符串而不是 `PathBuf`
///
/// 空串有明确语义（「用 `data_dir/cron.json`」）。`PathBuf` 的空值是
/// `""`，判断起来与「没填」没有区别 —— 语义会变得含糊。字符串配一个
/// 显式的「空 = 默认位置」规则，读代码的人不必猜。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct CronSection {
    /// 总开关。
    pub enabled: bool,
    /// 任务文件路径。空 = `<data_dir>/cron.json`。
    ///
    /// # 为什么要允许改
    ///
    /// 有人会把 `data_dir` 放在容器临时层（重启即丢），而任务定义是
    /// **配置**而不是缓存，该放在持久卷上。
    pub path: String,
    /// tick 间隔（秒）。一般不用改。
    ///
    /// 最小粒度是分钟级，1 秒足够准。改成 10 秒只是少几次唤醒，
    /// 不会让「9:00 的任务」变成「9:00:10 才跑」—— 到期判定比的是
    /// 绝对时刻，不是 tick 计数。
    pub tick_seconds: u64,
    /// 单次执行超时（秒）。
    ///
    /// 超时后按失败计（计入连续失败次数）。180 秒 = LLM 超时 120 秒
    /// 加一次执行部调用的余量。
    pub job_timeout_seconds: u64,
}

impl Default for CronSection {
    fn default() -> Self {
        Self {
            // 缺省关闭 —— 见类型文档
            enabled: false,
            path: String::new(),
            tick_seconds: crate::cron::DEFAULT_TICK_SECONDS,
            job_timeout_seconds: crate::cron::DEFAULT_JOB_TIMEOUT_SECONDS,
        }
    }
}

impl CronSection {
    /// 实际使用的任务文件路径。
    ///
    /// `data_dir` 由调用方给（它来自 `--data-dir` 或平台默认位置，
    /// 配置层不知道那是哪儿）。
    pub fn store_path(&self, data_dir: &std::path::Path) -> std::path::PathBuf {
        let configured = self.path.trim();
        if configured.is_empty() {
            data_dir.join("cron.json")
        } else {
            std::path::PathBuf::from(configured)
        }
    }

    /// 生效的 tick 间隔（0 收敛成 1：`interval(0)` 会 panic）。
    pub fn tick_seconds_or_default(&self) -> u64 {
        if self.tick_seconds == 0 {
            crate::cron::DEFAULT_TICK_SECONDS
        } else {
            self.tick_seconds
        }
    }

    /// 生效的单次执行超时。
    pub fn job_timeout_seconds_or_default(&self) -> u64 {
        if self.job_timeout_seconds == 0 {
            crate::cron::DEFAULT_JOB_TIMEOUT_SECONDS
        } else {
            self.job_timeout_seconds
        }
    }
}

// ---------------------------------------------------------------------------
// 多智能体团队（`[team]`）
// ---------------------------------------------------------------------------

/// 多智能体团队配置（`[team]`）。
///
/// # 整节缺省 = 关闭
///
/// `enable` 默认 `false`，而 `AppConfig` 的 `#[serde(default)]` 意味着
/// 没有 `[team]` 节时走 `TeamSection::default()` —— 于是「不配就是关」。
/// 这不是随手定的默认值，而是整次改造的向后兼容基石：
/// 现有部署升级后行为必须逐字不变。
///
/// # 为什么描述与 prompt 不进配置
///
/// 内置三个智能体（coder / researcher / ops）的 `description` 与
/// `system_prompt` 写死在 `jarvis_brain::team::builtin_agent_specs()` 里。
/// 跨进程钩子宿主配置（`[hooks]`）。
///
/// # 它是什么
///
/// Jarvis 的插件有两类形态：
///
/// - **进程内**（`PluginRegistry::with_builtins()`）：编译进二进制的 Rust
///   插件，零启动开销，但改一个插件要重新编译
/// - **跨进程**（本节）：一个 Python 子进程，通过 JSON Lines over stdio
///   与内核说话。改插件只是改一个 `.py` 文件
///
/// 第二类让「写插件」的门槛降到「会写 Python 函数」。代价是多一个进程。
///
/// # 两类插件的关系
///
/// **并存，不是替代**。进程内的继续跑（它们处理的是内核自己的机制，比如
/// 记忆注入），跨进程的额外挂上（它们处理的是业务逻辑）。所以打开本节
/// 不会关掉任何既有能力。
///
/// # 起不来会怎样
///
/// **内核继续跑，只是没有钩子。** 这是刻意的：插件是增强，不是前提。
/// 一个插件宿主挂了不该让整个服务拒绝启动 —— 那样一次配置手滑就等于
/// 全站不可用。失败会被记进 `plugin_health`，`/v1/health` 与 `doctor`
/// 都能看到。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct HooksSection {
    /// 总开关。
    ///
    /// `false` 时装配方完全不构造钩子宿主，与没有这一节逐字相同。
    pub enabled: bool,
    /// 宿主程序。缺省 `python` —— 走 PATH。
    ///
    /// 想锁定具体解释器时写绝对路径（`/usr/bin/python3` /
    /// `C:\\Python312\\python.exe`）。这与 `[llm] isolate` 那边同一条口径：
    /// 装配方不猜解释器位置，交给部署方决定。
    pub command: String,
    /// 传给宿主的参数。
    ///
    /// 缺省是 `["host.py"]`（相对插件目录）。想加 `-u`（无缓冲输出）之类
    /// 的开关时往这里加 —— 无缓冲对跨进程日志很重要，但它会让宿主
    /// 启动稍慢，所以不默认开。
    pub args: Vec<String>,
    /// 宿主目录（`host.py` 所在）。缺省 `adapters/plugin-host-py`。
    ///
    /// 相对路径按**进程当前目录**解析，与 `[exec]` 那边一致。
    pub dir: String,
    /// 插件目录（相对 `dir`）。缺省 `plugins`。
    ///
    /// 宿主只加载这个目录下的插件。设成空串等于「不加载任何插件」——
    /// 那是合法的，用来验证「宿主起来了但没有插件」这种状态。
    pub plugins_dir: String,
    /// 单次钩子调用的超时（秒）。
    ///
    /// 超时按**放行**处理，不是拦下 —— 拦下会让用户看到莫名的拒绝，
    /// 而超时的原因可能在宿主侧。默认 5 秒：钩子是「过路检查」，
    /// 拖住它就是拖住整轮对话。
    pub hook_timeout_seconds: u64,
    /// 单次平台动作的超时（秒）。默认 30 —— 发消息可能真的慢。
    pub action_timeout_seconds: u64,
}

impl Default for HooksSection {
    fn default() -> Self {
        Self {
            enabled: false,
            command: "python".to_string(),
            args: vec!["host.py".to_string()],
            dir: "adapters/plugin-host-py".to_string(),
            plugins_dir: "plugins".to_string(),
            hook_timeout_seconds: 5,
            action_timeout_seconds: 30,
        }
    }
}

/// 多智能体团队配置（`[team]`）。
///
/// 理由：主代理的分诊质量完全押在这两段文字上，而配置文件里一次手滑
/// （把 description 改成「一个智能体」）会让分诊静默失效，
/// 且没有任何编译期或运行期信号。
///
/// 所以配置只能改三个**运行参数**：`enabled` / `max_turns` / `timeout_seconds`。
///
/// # 自定义智能体
///
/// 第一版不做。原因见 [`TeamSection::agents`] 的文档。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct TeamSection {
    /// 总开关。关掉就退化成普通单大脑。
    pub enable: bool,
    /// 单轮最多委派几次（防一个请求里无限委派）。
    ///
    /// 0 是合法值：等于「开着团队但那一路永远走不通」，
    /// 用来观察「模型会不会尝试委派」而不真的让它跑。
    pub max_delegations: usize,
    /// 内置智能体的逐项覆盖。键是 id（`coder` / `researcher` / `ops`）。
    ///
    /// # 为什么是 `BTreeMap` 而不是 `Vec<AgentOverride>`
    ///
    /// 键是稳定的 id，用映射表达「覆盖哪个」比用数组「查找 id 匹配的那一项」
    /// 更直接，也不会出现同一个 id 写两遍（TOML 会报重复键，正好）。
    /// 用 `BTreeMap` 而不是 `HashMap`：`Serialize` 回到文件时顺序稳定，
    /// 导出/对比配置不会因为哈希顺序变化产生无意义 diff。
    ///
    /// # 第一版不支持自定义智能体（明确不做，不是 TODO）
    ///
    /// 表里出现未知 id 时会被**忽略并 warn**，不会创建新智能体。
    /// 原因：一个自定义智能体的 `system_prompt` 与 `description` 必须由人写，
    /// 而这两段文字的质量直接决定分诊是否可用。允许在配置里现写，
    /// 等于把一个「提示词工程」问题变成「运维配置」问题 —— 出了问题
    /// 没有人知道该看哪。第二版要做的话，正确的形态是
    /// 「智能体定义走文件（可进版本控制、可 review）+ 配置只引用文件名」，
    /// 那不是加一个字段能解决的，所以第一版明确不做。
    pub agents: std::collections::BTreeMap<String, AgentOverride>,
}

impl Default for TeamSection {
    fn default() -> Self {
        Self {
            // 缺省关闭 —— 见类型文档
            enable: false,
            max_delegations: 3,
            agents: std::collections::BTreeMap::new(),
        }
    }
}

/// 单个内置智能体的覆盖项（`[team.agents.<id>]`）。
///
/// 三个字段就是配置能碰的全部；描述与 prompt 不可覆盖（见 [`TeamSection`]）。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct AgentOverride {
    /// 是否启用这个智能体。`false` = 从注册表里摘掉。
    pub enabled: bool,
    /// 最多干几轮。`None` = 用内置默认（1）。
    ///
    /// 为什么用 `Option`：`0` 在这里是「非法值」而不是「意图」
    /// （0 轮等于不干活），所以不能用 0 表示「没配」。
    pub max_turns: Option<usize>,
    /// 单次任务超时秒数。`None` = 用内置默认（300）。
    pub timeout_seconds: Option<u64>,
}

impl Default for AgentOverride {
    fn default() -> Self {
        Self {
            enabled: true,
            max_turns: None,
            timeout_seconds: None,
        }
    }
}

impl TeamSection {
    /// 是否真的要启用团队能力。
    ///
    /// 判据是「开了」且「委派上限 > 0」：`max_delegations = 0` 时
    /// 团队永远无法委派，挂上它只会让提示词多一段噪音并浪费一次
    /// 工具选择的注意力。所以这种情况按「没开」处理。
    pub fn active(&self) -> bool {
        self.enable && self.max_delegations > 0
    }

    /// 按配置造出最终的智能体注册表。
    ///
    /// 流程：内置定义 → 逐个应用覆盖 → 摘掉 `enabled = false` 的
    /// → 表里出现的未知 id 打 warn 忽略。
    ///
    /// 返回 `None` 表示「不启用团队」（[`Self::active`] 为假）——
    /// 调用方据此跳过整套装配，而不是拿一个空注册表继续跑
    /// （空注册表会让 `Supervisor` 退化成普通编排器，但会多一次分支判断）。
    pub fn build_registry(&self) -> Option<jarvis_brain::AgentRegistry> {
        if !self.active() {
            return None;
        }
        let registry = jarvis_brain::AgentRegistry::new();
        for mut spec in jarvis_brain::builtin_agent_specs() {
            match self.agents.get(&spec.id) {
                Some(o) => {
                    if !o.enabled {
                        tracing::info!(agent = %spec.id, "智能体已被配置禁用");
                        continue;
                    }
                    spec = jarvis_brain::team::apply_agent_override(
                        spec,
                        o.max_turns,
                        o.timeout_seconds,
                    );
                }
                None => {}
            }
            registry.register(spec);
        }

        // 未知 id：忽略 + warn。这是「第一版不支持自定义」在运行时的表现 ——
        // 用户写了 `[team.agents.mybot]` 会看到这条，而不是得到一个哑掉的智能体。
        let known: Vec<String> = jarvis_brain::builtin_agent_specs()
            .into_iter()
            .map(|a| a.id)
            .collect();
        for id in self.agents.keys() {
            if !known.contains(id) {
                tracing::warn!(
                    agent = %id,
                    known = ?known,
                    "[team.agents] 里出现了未知智能体 id，已忽略（第一版不支持自定义智能体）"
                );
            }
        }

        Some(registry)
    }

    /// 给 `doctor` 用的一行摘要。
    pub fn summary(&self) -> String {
        if !self.enable {
            return "未启用（缺省）".to_string();
        }
        if self.max_delegations == 0 {
            return "已配置但 max_delegations = 0（等同未启用）".to_string();
        }
        let ids: Vec<String> = jarvis_brain::builtin_agent_specs()
            .into_iter()
            .filter(|a| {
                self.agents
                    .get(&a.id)
                    .map(|o| o.enabled)
                    .unwrap_or(true)
            })
            .map(|a| a.id)
            .collect();
        format!(
            "已启用，max_delegations={}，智能体：{}",
            self.max_delegations,
            if ids.is_empty() {
                "（全部被禁用）".to_string()
            } else {
                ids.join(" / ")
            }
        )
    }
}

/// 语音能力配置。
///
/// **两节都可选**，而且默认**都不存在**（`None`）。这是整块配置里最重要的取舍：
///
/// - `[audio]` 整节缺省 = 语音能力关闭，其余一切功能照常。语音是可选能力，
///   让「没配语音」变成启动错误会平白增加一类部署障碍。
/// - 两个方向各自独立：只听（STT）或只说（TTS）都是真实需求，
///   硬要求成对配置会逼用户去填一个他永远不用的上游。
///
/// 为什么这里不直接复用 `jarvis_brain::SttConfig`：配置层要 `Serialize`
/// （能写回文件 / 导出），运行期类型不该带序列化能力；字段名也不该强绑。
/// 转换集中在 [`AudioSection::to_stt_config`] / [`AudioSection::to_tts_config`]。
#[derive(Debug, Clone, Default, Deserialize, Serialize)]
#[serde(default)]
pub struct AudioSection {
    /// 语音转文字。`None` = 不启用。
    ///
    /// `skip_serializing_if` 不是美化：`toml` 序列化器遇到 `None` 会直接报错，
    /// 而 [`defaults_value`] 要把 `AppConfig::default()` 序列化成合并底座。
    /// 没有这个标注，「默认配置」这一步就会炸。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub stt: Option<SttSection>,
    /// 文字转语音。`None` = 不启用。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tts: Option<TtsSection>,
}

/// STT 配置节（`[audio.stt]`）。
///
/// # 两种写法必须同时成立
///
/// **老写法**（扁平字段，等于「只有一个 openai 后端」）：
///
/// ```toml
/// [audio.stt]
/// base_url = "http://127.0.0.1:3000/v1"
/// model = "whisper-1"
/// ```
///
/// **新写法**（多后端 + 每后端独立配置）：
///
/// ```toml
/// [audio.stt]
/// backends = ["local", "openai"]
///
/// [audio.stt.openai]
/// base_url = "http://127.0.0.1:3000/v1"
/// model = "paraformer-v2"
///
/// [audio.stt.local]
/// command = "/usr/local/bin/whisper-cli"
/// model = "/models/ggml-large-v3.bin"
/// ```
///
/// 为什么不做成「新写法取代老写法」：现有部署（含 655 个测试）全是扁平形态，
/// 让它失效等于部署一升级就失聪。合并规则见 [`SttSection::resolve_backends`]。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct SttSection {
    /// OpenAI 兼容端点。可只到 `/v1`，也可直接给完整
    /// `/v1/audio/transcriptions`（客户端会容错）。
    ///
    /// 新写法里它是 `[audio.stt.openai]` 未出现时的**回退值**：
    /// 扁平字段仍然决定 openai 后端连哪儿。
    pub base_url: String,
    /// 凭据。留空则由 `JARVIS_AUDIO_STT_KEY` / `JARVIS_AUDIO__STT__API_KEY` 补上。
    pub api_key: String,
    /// 模型名，例如 `whisper-1` / `paraformer-v2`。
    pub model: String,
    /// 默认语言（`zh` / `en`…）。空表示交给上游自动识别。
    ///
    /// `skip_serializing_if` 是必须的：`toml` 序列化器遇到 `None` 会直接报错，
    /// 而 [`defaults_value`] / 环境变量覆盖都要把这一节序列化成 TOML 值。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub language: Option<String>,
    /// 后端顺序（按优先级）。空 = 按已配置的节自动推导（见
    /// [`SttSection::resolve_backends`]）。
    ///
    /// 可选值：`openai` / `local`（`mock` 只在测试里用，写进配置会被忽略并告警）。
    pub backends: Vec<String>,
    /// openai 后端的独立配置。`None` = 沿用扁平字段。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub openai: Option<OpenAiSttSection>,
    /// local 后端的配置。`None` = 没有本地后端。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub local: Option<LocalSttSection>,
}

/// `[audio.stt.openai]`：OpenAI 兼容 HTTP 后端。
///
/// 字段是「可缺省」的：缺的项从 `[audio.stt]` 的扁平字段继承。
/// 这样只改模型名时不必把 base_url 抄一遍（抄错端点的概率比漏抄低得多）。
#[derive(Debug, Clone, Default, Deserialize, Serialize)]
#[serde(default)]
pub struct OpenAiSttSection {
    /// 端点。空 = 继承 `[audio.stt].base_url`。
    pub base_url: String,
    /// 凭据。空 = 继承 `[audio.stt].api_key`。
    pub api_key: String,
    /// 模型名。空 = 继承 `[audio.stt].model`。
    pub model: String,
    /// 语言。`None` = 继承 `[audio.stt].language`。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub language: Option<String>,
}

/// `[audio.stt.local]`：本地命令行后端。
///
/// **不绑定 whisper.cpp**：`command` + `args` 模板可驱动任何「把文本打到
/// stdout」的 CLI（whisper.cpp / faster-whisper / 自写脚本）。
///
/// 手写 `Default` 而不是 derive：`timeout_seconds` 需要一个有业务含义的
/// 默认值（120s 够跑 10 分钟音频），derive 会给 0，而 0 在运行期意味着
/// 「立刻超时」—— 一个能编译、能启动、但必然失败的默认值。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct LocalSttSection {
    /// 可执行文件路径或名字（走 PATH）。空 = 该后端未配置。
    pub command: String,
    /// 模型路径。空 = 用 CLI 自己的默认模型。
    pub model: String,
    /// 参数模板。`{input}` / `{model}` / `{language}` 会被替换。
    ///
    /// 空 = 用 whisper.cpp 的常用组合（`-m {model} -f {input} -nt`）。
    pub args: Vec<String>,
    /// 超时（秒）。0 会被抬到 1。
    pub timeout_seconds: u64,
}

impl Default for LocalSttSection {
    fn default() -> Self {
        Self {
            command: String::new(),
            model: String::new(),
            args: Vec::new(),
            timeout_seconds: 120,
        }
    }
}

impl Default for SttSection {
    fn default() -> Self {
        Self {
            base_url: "http://127.0.0.1:3000/v1".to_string(),
            api_key: String::new(),
            model: "whisper-1".to_string(),
            language: None,
            backends: Vec::new(),
            openai: None,
            local: None,
        }
    }
}

/// TTS 配置节（`[audio.tts]`）。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct TtsSection {
    /// OpenAI 兼容端点。
    pub base_url: String,
    /// 凭据。留空则由 `JARVIS_AUDIO_TTS_KEY` / `JARVIS_AUDIO__TTS__API_KEY` 补上。
    pub api_key: String,
    /// 模型名，例如 `sambert-zhide-v1` / `tts-1`。
    pub model: String,
    /// 默认音色。空表示走上游默认。
    pub voice: String,
}

impl Default for TtsSection {
    fn default() -> Self {
        Self {
            base_url: "http://127.0.0.1:3000/v1".to_string(),
            api_key: String::new(),
            // 默认给一个实测见过的阿里云语音桥模型名，用户只要填 key 就能用
            model: "sambert-zhide-v1".to_string(),
            voice: "zhide".to_string(),
        }
    }
}

// ---------------------------------------------------------------------------
// Web 搜索（`[websearch]`）
// ---------------------------------------------------------------------------

/// 单个搜索后端的配置（`[websearch.tavily]` / `[websearch.bocha]` …）。
///
/// # 为什么每个后端是一整节而不是 `providers = [{name, keys}]`
///
/// TOML 的数组表（`[[websearch.providers]]`）写起来更"正确"，但它有一个
/// 致命的可读性问题：用户在文件里**看不到**「Tavily 需要什么字段」。
/// 而 `[websearch.tavily]` 这种形状自带文档性 —— 缺什么都一目了然，
/// 也允许把 `base_url` 这种可选覆盖项直接写在对应后端下面。
///
/// 代价是新增后端要改结构体。这个代价可以接受：后端是**少量且稳定**的
/// 四家，而每家的 key 头、请求形状都不同，本来就得写代码。
#[derive(Debug, Clone, Default, Deserialize, Serialize)]
#[serde(default)]
pub struct WebSearchProviderSection {
    /// 该后端的 key 列表。
    ///
    /// # 为什么是数组
    ///
    /// 单个 key 有配额（免费档通常每分钟几十次）。轮换让 N 个 key
    /// 变成 N 倍额度 —— 这是「AI 随时能搜」的实际前提，不是可选项。
    ///
    /// **空数组 = 这个后端没启用**：它不会出现在降级链里，
    /// 也不会因为「配了个空 key」而在运行时撞一次 401。
    pub keys: Vec<String>,
    /// 该后端单次最多要几条。0 = 用默认（5）。
    ///
    /// 与工具参数 `count` 的关系是「取小」：模型要 10 条、
    /// 这里写 3 条 → 只要 3 条。这是运维侧的额度约束
    /// （Tavily 按结果计费），不该由模型决定。
    pub max_results: usize,
    /// 覆盖接口根地址。空 = 用内置默认。
    ///
    /// 用途有两个：自建代理（统一出口、审计），以及测试桩。
    /// 不提供它的话，「想让搜索走内网代理」就得改代码。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub base_url: Option<String>,
}

impl WebSearchProviderSection {
    /// 有没有配**非空**的 key。空白串算没配。
    pub fn is_ready(&self) -> bool {
        self.keys.iter().any(|k| !k.trim().is_empty())
    }

    fn to_runtime(&self) -> jarvis_brain::ProviderConfig {
        jarvis_brain::ProviderConfig {
            keys: self
                .keys
                .iter()
                .map(|k| k.trim().to_string())
                .filter(|k| !k.is_empty())
                .collect(),
            max_results: self.max_results,
            base_url: self
                .base_url
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string),
        }
    }
}

/// Web 搜索配置节（`[websearch]`）。
///
/// ```toml
/// [websearch]
/// # 降级顺序：前面的失败自动试后面的
/// providers = ["tavily", "bocha"]
/// timeout_seconds = 15
///
/// [websearch.tavily]
/// keys = ["tvly-xxx", "tvly-yyy"]
/// max_results = 5
///
/// [websearch.bocha]
/// keys = ["sk-xxx"]
/// ```
///
/// # 为什么 `providers` 为空时整个能力关闭
///
/// 与 `[audio.stt]` 不同：语音缺配置时「收到音频会报一条明确错误」是合理行为
/// （用户确实传了音频，得告诉他在哪配）。而搜索缺配置时**模型根本不该看见
/// 这个工具** —— 一个必然失败的工具会把模型训练成「调了也没用」。
/// 所以装配方按 [`Self::build_client`] 返回的 `None` 决定要不要注册工具。
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(default)]
pub struct WebSearchSection {
    /// 降级顺序。空 = 不启用搜索。
    ///
    /// 可选值：`tavily` / `bocha` / `brave` / `exa`。
    /// 顺序有意义：排在前面的先试，失败才试后面的。
    pub providers: Vec<String>,
    /// 单次请求超时（秒）。0 会被抬到 1。
    ///
    /// 15 秒的依据：搜索 API 的 p99 通常在 3~5 秒，15 秒是「上游确实卡住了」
    /// 与「只是慢一点」的分界。再长会让用户等得更久、且模型可能已经在编答案。
    pub timeout_seconds: u64,
    pub tavily: WebSearchProviderSection,
    pub bocha: WebSearchProviderSection,
    pub brave: WebSearchProviderSection,
    pub exa: WebSearchProviderSection,
}

impl Default for WebSearchSection {
    fn default() -> Self {
        Self {
            // 默认关闭：没有 `[websearch]` 节 = 搜索能力不存在，
            // 与改造前的行为逐字相同（这一点是整次改造的向后兼容基石）。
            providers: Vec::new(),
            timeout_seconds: jarvis_brain::tools_web::DEFAULT_TIMEOUT_SECONDS,
            tavily: WebSearchProviderSection::default(),
            bocha: WebSearchProviderSection::default(),
            brave: WebSearchProviderSection::default(),
            exa: WebSearchProviderSection::default(),
        }
    }
}

impl WebSearchSection {
    /// 转成运行期配置。
    pub fn to_runtime(&self) -> jarvis_brain::WebSearchConfig {
        jarvis_brain::WebSearchConfig {
            providers: self.providers.clone(),
            // 0 秒在运行期意味着「立刻超时」—— 一个能编译、能启动、
            // 但必然失败的默认值。抬到 1 秒至少语义自洽。
            timeout_seconds: self.timeout_seconds.max(1),
            tavily: self.tavily.to_runtime(),
            bocha: self.bocha.to_runtime(),
            brave: self.brave.to_runtime(),
            exa: self.exa.to_runtime(),
        }
    }

    /// 至少一个声明过的后端配了 key。
    ///
    /// 注意判据是「**声明过**且配了 key」：只在 `[websearch.exa]` 填了 key
    /// 却没写进 `providers`，等于没启用 —— 静默把它加进去会让
    /// 「降级顺序」这个显式约定失效。
    pub fn is_usable(&self) -> bool {
        self.providers.iter().any(|raw| match raw.trim().to_ascii_lowercase().as_str() {
            "tavily" => self.tavily.is_ready(),
            "bocha" | "bochaai" => self.bocha.is_ready(),
            "brave" => self.brave.is_ready(),
            "exa" => self.exa.is_ready(),
            _ => false,
        })
    }

    /// 造客户端。返回 `None` = 搜索能力未启用（调用方**不该**注册工具）。
    ///
    /// # 为什么要在这里判一次
    ///
    /// 「未启用」与「配了但全挂」必须分开处理：
    /// - 未启用 → 工具不出现在提示词里（模型不该知道有这东西）；
    /// - 配了但全挂 → 工具存在，调用时返回可诊断的失败（模型如实转述）。
    ///
    /// 混成一种会让「忘了填 key」变成「AI 说网上查不到」。
    pub fn build_client(&self) -> Option<jarvis_brain::WebSearchClient> {
        if !self.is_usable() {
            return None;
        }
        Some(jarvis_brain::WebSearchClient::new(self.to_runtime()))
    }

    /// 声明了但配不全的后端名（启动日志要如实列出来）。
    pub fn declared_but_unconfigured(&self) -> Vec<String> {
        self.providers
            .iter()
            .filter(|raw| match raw.trim().to_ascii_lowercase().as_str() {
                "tavily" => !self.tavily.is_ready(),
                "bocha" | "bochaai" => !self.bocha.is_ready(),
                "brave" => !self.brave.is_ready(),
                "exa" => !self.exa.is_ready(),
                _ => false,
            })
            .cloned()
            .collect()
    }
}

impl SttSection {
    /// 是否配了**至少一个**能用的后端。
    ///
    /// 判据从「扁平字段齐全」扩展成「任一后端齐全」：
    /// 只配 `[audio.stt.local]` 而不填 base_url 也是合法部署。
    pub fn is_complete(&self) -> bool {
        self.resolve_backends()
            .iter()
            .any(|name| self.backend_is_complete(name))
    }

    /// 某个后端是否配置完整。
    fn backend_is_complete(&self, name: &str) -> bool {
        match name {
            "openai" => {
                let (base, model) = self.openai_values();
                !base.trim().is_empty() && !model.trim().is_empty()
            }
            "local" => self
                .local
                .as_ref()
                .is_some_and(|l| !l.command.trim().is_empty()),
            _ => false,
        }
    }

    /// openai 后端的实际 (base_url, model)：独立节优先，缺的继承扁平字段。
    ///
    /// `pub` 是因为 `openai_compat` 要用它对外报告**真实**的模型 id：
    /// 多后端配置下模型名可能写在 `[audio.stt.openai]` 里，
    /// 报一个继承底座上的旧名字会让客户端拿到调不通的模型。
    pub fn openai_values(&self) -> (String, String) {
        match self.openai.as_ref() {
            Some(o) => (
                if o.base_url.trim().is_empty() {
                    self.base_url.clone()
                } else {
                    o.base_url.clone()
                },
                if o.model.trim().is_empty() {
                    self.model.clone()
                } else {
                    o.model.clone()
                },
            ),
            None => (self.base_url.clone(), self.model.clone()),
        }
    }

    /// openai 后端的实际 api_key：独立节优先，缺的继承扁平字段。
    fn openai_key(&self) -> String {
        match self.openai.as_ref() {
            Some(o) if !o.api_key.trim().is_empty() => o.api_key.clone(),
            _ => self.api_key.clone(),
        }
    }

    /// openai 后端的实际语言。
    fn openai_language(&self) -> Option<String> {
        self.openai
            .as_ref()
            .and_then(|o| o.language.clone())
            .or_else(|| self.language.clone())
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
    }

    /// 实际生效的后端顺序。
    ///
    /// 四条规则，从显式到隐式：
    ///
    /// 1. `backends` 非空 → **照它来**，但只保留真正配全的项
    ///    （写了 `local` 却没给 `command` 等于没写，留在链上只是白白多一次跳过）。
    /// 2. `backends` 为空、配了 `[audio.stt.local]` → local 参与；
    ///    同时写了 `[audio.stt.openai]` → openai 也参与，**local 在前**
    ///    （装了就说明想用本机，openai 作兜底）。
    /// 3. `backends` 为空、两个嵌套节都没写 → 老写法：扁平字段 = 单个 openai 后端。
    ///    **不把这种情况当「关闭」**：现有部署与 655 个测试都是这个形态，
    ///    让它失效等于一升级就失聪。
    /// 4. 其余（配了嵌套节但都不完整）→ 空列表 = STT 关闭。
    ///
    /// 认不出的名字（`mock` / 拼错的）会被丢掉 —— 让一个不存在的后端占位，
    /// 会让降级链上的日志出现「mock 失败」这种无从解释的行。
    pub fn resolve_backends(&self) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();

        if !self.backends.is_empty() {
            for raw in &self.backends {
                let name = raw.trim().to_ascii_lowercase();
                if name != "openai" && name != "local" {
                    continue;
                }
                if self.backend_is_complete(&name) && !out.contains(&name) {
                    out.push(name);
                }
            }
            return out;
        }

        let has_local_section = self.local.is_some();
        let has_openai_section = self.openai.is_some();

        if !has_local_section && !has_openai_section {
            // 老写法：扁平字段决定唯一后端
            if !self.base_url.trim().is_empty() && !self.model.trim().is_empty() {
                out.push("openai".to_string());
            }
            return out;
        }

        // 新写法：按显式声明的节推导，local 优先
        if self.backend_is_complete("local") {
            out.push("local".to_string());
        }
        if has_openai_section && self.backend_is_complete("openai") {
            out.push("openai".to_string());
        }
        out
    }

    /// 转成决策部的单后端配置（老入口 `AudioClient` 用）。
    ///
    /// 永远返回 openai 那一路 —— `AudioClient::transcribe` 本质上就是
    /// 「一个 OpenAI 兼容 HTTP 客户端」，让它突然跑本地命令会破坏它的类型契约。
    /// 多后端请走 [`SttSection::build_router`]。
    pub fn to_config(&self) -> jarvis_brain::SttConfig {
        let (base, model) = self.openai_values();
        jarvis_brain::SttConfig::new(base, self.openai_key(), model)
            .with_language(self.openai_language())
    }

    /// 构造多后端路由。没配全任何后端时返回 `None`。
    ///
    /// 这是新能力（大脑自己转写）的装配入口：
    /// 编排器拿 `Arc<SttRouter>` 就能在 `handle_turn_with_media` 里自己转写，
    /// 不需要适配器先转一遍。
    pub fn build_router(&self) -> Option<std::sync::Arc<jarvis_brain::SttRouter>> {
        use std::sync::Arc;

        let mut backends: Vec<Arc<dyn jarvis_brain::SttBackend>> = Vec::new();
        for name in self.resolve_backends() {
            match name.as_str() {
                "openai" => {
                    backends.push(Arc::new(jarvis_brain::OpenAiSttBackend::new(
                        self.to_config(),
                    )));
                }
                "local" => {
                    let Some(local) = self.local.as_ref() else {
                        continue;
                    };
                    let cfg = jarvis_brain::LocalSttConfig::new(local.command.trim())
                        .with_model(Some(local.model.trim()))
                        .with_args(local.args.clone())
                        .with_timeout(local.timeout_seconds);
                    backends.push(Arc::new(jarvis_brain::LocalSttBackend::new(cfg)));
                }
                other => {
                    warn!(backend = %other, "未知的 STT 后端名，已忽略");
                }
            }
        }

        if backends.is_empty() {
            return None;
        }
        Some(Arc::new(jarvis_brain::SttRouter::new(backends)))
    }

    /// 后端清单的人读摘要（doctor 用）。
    ///
    /// 例：`local(/usr/bin/whisper-cli) → openai(paraformer-v2 @ http://…)`
    pub fn backend_summary(&self) -> String {
        let names = self.resolve_backends();
        if names.is_empty() {
            return "未配置".to_string();
        }
        let parts: Vec<String> = names
            .iter()
            .map(|n| match n.as_str() {
                "openai" => {
                    let (base, model) = self.openai_values();
                    format!("openai({model} @ {base})")
                }
                "local" => {
                    let cmd = self
                        .local
                        .as_ref()
                        .map(|l| l.command.trim().to_string())
                        .unwrap_or_default();
                    format!("local({cmd})")
                }
                other => other.to_string(),
            })
            .collect();
        parts.join(" → ")
    }
}

impl TtsSection {
    /// 必填项是否非空。
    pub fn is_complete(&self) -> bool {
        !self.base_url.trim().is_empty() && !self.model.trim().is_empty()
    }

    /// 转成决策部的运行期配置。
    pub fn to_config(&self) -> jarvis_brain::TtsConfig {
        jarvis_brain::TtsConfig::new(
            self.base_url.clone(),
            self.api_key.clone(),
            self.model.clone(),
            self.voice.clone(),
        )
    }
}

impl AudioSection {
    /// 是否配了可用的 STT。
    pub fn has_stt(&self) -> bool {
        self.stt.as_ref().is_some_and(SttSection::is_complete)
    }

    /// 是否配了可用的 TTS。
    pub fn has_tts(&self) -> bool {
        self.tts.as_ref().is_some_and(TtsSection::is_complete)
    }

    /// 构造决策部的 [`jarvis_brain::AudioClient`]。
    ///
    /// 配不全的方向会变成 `None` 而不是「构造出个必炸的客户端」：
    /// 上层拿 `has_stt()` 判断要不要挂路由，两者必须来自同一份判定。
    pub fn to_audio_client(&self) -> jarvis_brain::AudioClient {
        let stt = self
            .stt
            .as_ref()
            .filter(|s| s.is_complete())
            .map(SttSection::to_config);
        let tts = self
            .tts
            .as_ref()
            .filter(|t| t.is_complete())
            .map(TtsSection::to_config);
        jarvis_brain::AudioClient::new(stt, tts)
    }
}

impl Default for AppConfig {
    /// 容器的 `#[serde(default)]` 要求 `AppConfig: Default`，
    /// 而且 [`load`] 的「文件不存在」分支也直接用它。
    /// 手写而不是 derive：各节的 `Default` 是有业务含义的数值，逐字段调用即可。
    fn default() -> Self {
        Self {
            llm: LlmSection::default(),
            embedding: EmbeddingSection::default(),
            memory: MemorySection::default(),
            persona: PersonaSection::default(),
            exec: ExecSection::default(),
            logging: LoggingSection::default(),
            // 语音默认整体关闭：`[audio]` 不存在就什么都不配
            audio: AudioSection::default(),
            // 搜索默认整体关闭：`[websearch]` 不存在就不注册 web_search 工具
            websearch: WebSearchSection::default(),
            // 服务层默认不鉴权（内网形态），启动时会打 WARNING
            server: ServerSection::default(),
            // 团队默认整体关闭：没有 `[team]` 节就什么都不配（向后兼容基石）
            team: TeamSection::default(),
            // 钩子宿主默认关闭：不写 `[hooks]` 就不起 Python 子进程
            hooks: HooksSection::default(),
            // 插件覆盖层默认空：空 = 完全走老配置节转换，现有部署行为零变化
            brain: crate::brain_plugins::BrainSection::default(),
            // 定时任务默认关闭：没有 `[cron]` 节就不起调度器（向后兼容）
            cron: CronSection::default(),
            // 知识库默认关闭：没有 `[knowledge]` 节就不建库、不注册工具
            knowledge: KnowledgeSection::default(),
        }
    }
}

/// 单条自检结果。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CheckLevel {
    /// 通过。
    Ok,
    /// 能用，但缺东西（例如凭据未配）—— 不阻止启动。
    Warn,
}

/// 一条自检结果。`jarvis doctor` 按级别渲染成 `[OK]` / `[WARN]` / `[ERROR]`。
#[derive(Debug, Clone)]
pub struct ConfigCheck {
    /// 级别。
    pub level: CheckLevel,
    /// 给人看的一句话。
    pub message: String,
}

impl ConfigCheck {
    /// `crate` 可见：装配层（`assemble`）要按**实测事实**生成自己的检查项，
    /// 与配置层的 `checks()` 合并进同一张表。
    pub(crate) fn ok(message: impl Into<String>) -> Self {
        Self {
            level: CheckLevel::Ok,
            message: message.into(),
        }
    }

    pub(crate) fn warn(message: impl Into<String>) -> Self {
        Self {
            level: CheckLevel::Warn,
            message: message.into(),
        }
    }

    /// 渲染成 `[OK] xxx` 这一行。
    pub fn render(&self) -> String {
        let tag = match self.level {
            CheckLevel::Ok => "OK",
            CheckLevel::Warn => "WARN",
        };
        format!("  [{tag}] {}", self.message)
    }
}

// ---------------------------------------------------------------------------
// 配置生效性
// ---------------------------------------------------------------------------

/// 索引文件的离线探测结果。
///
/// 为什么单独一个类型而不是直接返回 `usize`：doctor 必须能区分
/// 「索引文件不存在」和「索引存在但里面没有向量」——前者要提示用户还没建索引，
/// 后者要提示重建。两者都表现为「索引里 0 条」，只报条数会把它们说成一件事。
///
/// `len` / `dim` 是 `Option`：只有真的把索引打开过才知道（那需要联网探维度）。
/// doctor 离线运行，拿不到就老实写 `None`，不猜。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum IndexProbe {
    /// 文件不存在。
    Missing,
    /// 文件存在。
    Present {
        /// 文件字节数。
        size_bytes: u64,
        /// 索引里的向量条数（仅在装配期真打开过索引时有值）。
        len: Option<usize>,
        /// 向量维度（同上）。
        dim: Option<usize>,
    },
}

impl IndexProbe {
    /// 文件是否存在。
    pub fn exists(&self) -> bool {
        matches!(self, Self::Present { .. })
    }

    /// 索引里有可用向量吗。
    ///
    /// 只有「打开过且条数 > 0」才算可用：空的向量索引会让语义检索
    /// **永远返回零条**，比关键词召回更差（后者至少还能按字面命中）。
    /// doctor 离线运行拿不到条数（`len == None`），此时返回 `false`
    /// 才是诚实的 —— 不能因为「文件存在」就断言它可用。
    #[allow(dead_code)]
    pub fn has_vectors(&self) -> bool {
        matches!(self, Self::Present { len: Some(n), .. } if *n > 0)
    }
}

/// 「配置生效性」事实的来源。
///
/// 这个区分不是洁癖：doctor 不能起执行部子进程、也不该联网探嵌入维度，
/// 所以它只能给出「**按当前装配逻辑，启动时会怎么用**」。
/// 而 `jarvis chat` / `jarvis serve` 给的是「**真的用了什么**」。
/// 把两者混为一谈，doctor 就会再次变成「替缺陷背书」的那张纸。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FactsSource {
    /// 真的装配过（chat / serve 的实测值）。
    Assembled,
    /// 按装配逻辑推演（doctor 离线值）。
    Planned,
}

/// 装配期实测到的「配置生效性」事实。
///
/// # 为什么需要这个类型
///
/// [`AppConfig::checks`] 读的是**配置文件里的值**。它能证明「用户写了什么」，
/// 但证明不了「程序用了什么」—— 而这两件事在这个仓库里已经分叉过不止一次：
///
/// * `[exec] allowed_commands` 装配时没传 `--allow`，白名单只在单独跑
///   `jarvis exec` 时生效；
/// * `[exec] max_concurrent` 被 `ProcessTable::new(4)` 写死；
/// * `[memory] top_k` / `half_life_hours` 只进了 doctor 的展示，
///   从未传给 `Recaller`（它一直用 `Recaller::default()`）。
///
/// 三次都是同一个形状：**配置被读进来了，但没有被用**。而 doctor 当时
/// 打印的是配置值，等于替这个缺陷背书 —— 用户看到「top_k=8」就以为生效了。
///
/// 所以这里只装「实测值 / 推演值」，由 doctor 与配置值并排显示；
/// 两者不一致就标 WARN。字段多为 `Option`：`None` 表示**这个值没能测出来**，
/// 必须如实说「未实测」，不能拿配置值冒充实测值 —— 那正是要修的那个 bug。
#[derive(Debug, Clone, Default)]
pub struct AppliedFacts {
    /// 事实来源。
    pub source: Option<FactsSource>,
    /// 召回器实际报告的条数上限。
    pub recall_limit: Option<usize>,
    /// 召回器实际报告的半衰期（小时）。
    pub recall_half_life_hours: Option<f64>,
    /// 实际使用的召回后端名（`keyword` / `vector`）。
    pub recall_backend: Option<String>,
    /// 语义检索是否启用（`Assembled` 下是「已启用」，`Planned` 下是「将启用」）。
    pub vector_enabled: bool,
    /// 向量索引的离线探测结果。
    pub index_probe: Option<IndexProbe>,
    /// 语义检索没启用的原因（启用时为空）。
    ///
    /// 这条一定要能落到 doctor 的一行里：用户配了 `[embedding]` 与
    /// `index_path`，唯一的疑问就是「为什么没走语义检索」，
    /// 答案必须比「未启用」具体。
    pub vector_blocked_by: String,
    /// 执行部实际报告的并发上限。
    pub exec_max_concurrent: Option<u32>,
    /// 实际下发到执行部的白名单规则条数（`None` = 没测）。
    pub exec_allow_rules: Option<usize>,
    /// 下发的完整参数（供 doctor 原文展示，避免「说生效了其实没传」）。
    pub exec_args: Vec<String>,
    /// LLM 判断失败时**实际生效**的降级策略。
    ///
    /// `None` = 没测（doctor 推演层在极端情况下也可能给不出）。
    /// 这个值要么从真的装进 `Orchestrator` 的 `config()` 回读，
    /// 要么按同一份转换函数推演 —— 绝不能再从 `cfg` 抄一遍，
    /// 那正好是「配置值冒充生效值」的老毛病。
    pub fallback_on_decide: Option<crate::brain_plugins::FallbackMode>,
    /// LLM 汇总失败时**实际生效**的降级策略。
    pub fallback_on_summarize: Option<crate::brain_plugins::FallbackMode>,
}

impl AppliedFacts {
    fn planned(&self) -> bool {
        matches!(self.source, Some(FactsSource::Planned))
    }

    fn vector_word(&self) -> &'static str {
        if self.planned() {
            "启动时将启用"
        } else {
            "已启用"
        }
    }

    /// 描述「这个值是从哪来的」。
    ///
    /// 计划模式下**不能**写「召回器报告 N」—— doctor 并没有构造召回器，
    /// 那句话会是假的。而这整套自检的存在意义就是不替缺陷背书，
    /// 所以措辞必须区分「真的问过对象」与「按装配逻辑推演」。
    fn origin_word(&self) -> &'static str {
        if self.planned() {
            "按装配逻辑推演"
        } else {
            "实测"
        }
    }

    fn exec_origin_word(&self) -> &'static str {
        if self.planned() {
            "按 exec 构造路径复核"
        } else {
            "执行部报告"
        }
    }

    /// 把实测事实渲染成一组 `ConfigCheck`。
    ///
    /// 每一项的判断口径都只有一句：**实测值 == 配置值吗**。
    /// 不相等就是「配置写了但没生效」，这与配错是两回事，必须能分开看。
    pub fn checks(&self, cfg: &AppConfig) -> Vec<ConfigCheck> {
        let mut out = Vec::new();

        // ---- [exec] max_concurrent ----
        match self.exec_max_concurrent {
            Some(got) => {
                let want = cfg.exec.max_concurrent as u32;
                let origin = if cfg.exec.max_concurrent == ExecSection::default().max_concurrent {
                    "[默认]"
                } else {
                    "[自定义]"
                };
                let msg = format!(
                    "[exec] max_concurrent: {got}（{} {got}）{origin}",
                    self.exec_origin_word()
                );
                out.push(if got == want {
                    ConfigCheck::ok(msg)
                } else {
                    ConfigCheck::warn(format!(
                        "[exec] max_concurrent: 配置 {want}，但执行部报告 {got}（配置未生效！）"
                    ))
                });
            }
            None => out.push(ConfigCheck::warn(
                "[exec] max_concurrent: 未实测（执行部未构造）",
            )),
        }

        // ---- [exec] allowed_commands ----
        let want_rules = cfg.exec.allowed_commands.len();
        match self.exec_allow_rules {
            Some(0) => out.push(ConfigCheck::warn(
                "[exec] allowed_commands: 未限制（空列表 = 任何命令都可执行）",
            )),
            Some(got) if got == want_rules => out.push(ConfigCheck::ok(format!(
                "[exec] allowed_commands: {got} 条规则已下发到执行部"
            ))),
            Some(got) => out.push(ConfigCheck::warn(format!(
                "[exec] allowed_commands: 配置 {want_rules} 条，实际下发 {got} 条（配置未生效！）"
            ))),
            None => out.push(ConfigCheck::warn(
                "[exec] allowed_commands: 未实测（未下发白名单）",
            )),
        }

        // ---- [memory] top_k / half_life_hours ----
        match self.recall_limit {
            Some(got) => {
                let want = cfg.memory.top_k;
                let origin = if want == MemorySection::default().top_k {
                    "[默认]"
                } else {
                    "[自定义]"
                };
                let msg = format!(
                    "[memory] top_k: {got}（{} {got}）{origin}",
                    self.origin_word()
                );
                out.push(if got == want {
                    ConfigCheck::ok(msg)
                } else {
                    ConfigCheck::warn(format!(
                        "[memory] top_k: 配置 {want}，但召回器报告 {got}（配置未生效！）"
                    ))
                });
            }
            None => out.push(ConfigCheck::warn("[memory] top_k: 未实测（召回器未构造）")),
        }
        match self.recall_half_life_hours {
            Some(got) => {
                let want = cfg.memory.half_life_hours;
                let origin = if (want - MemorySection::default().half_life_hours).abs() < f64::EPSILON
                {
                    "[默认]"
                } else {
                    "[自定义]"
                };
                let msg = format!(
                    "[memory] half_life_hours: {got}（{} {got}）{origin}",
                    self.origin_word()
                );
                out.push(if (got - want).abs() < 1e-9 {
                    ConfigCheck::ok(msg)
                } else {
                    ConfigCheck::warn(format!(
                        "[memory] half_life_hours: 配置 {want}，但召回器报告 {got}（配置未生效！）"
                    ))
                });
            }
            None => out.push(ConfigCheck::warn(
                "[memory] half_life_hours: 未实测（召回器未构造）",
            )),
        }

        // ---- 召回后端 ----
        if let Some(name) = &self.recall_backend {
            out.push(ConfigCheck::ok(format!(
                "[memory] 召回后端: {name}（{}）",
                if name == "vector" {
                    "语义检索"
                } else {
                    "关键词匹配"
                }
            )));
        }

        // ---- [memory] index_path ----
        let path = cfg.memory.index_path.display().to_string();
        let detail = match self.index_probe.as_ref() {
            Some(IndexProbe::Present { size_bytes, len, dim }) => {
                let mut s = format!("文件 {} 字节", size_bytes);
                if let (Some(n), Some(d)) = (len, dim) {
                    s.push_str(&format!("，{n} 条向量 / {d} 维"));
                }
                s
            }
            Some(IndexProbe::Missing) => "文件不存在".to_string(),
            None => "未探测".to_string(),
        };
        if self.vector_enabled {
            out.push(ConfigCheck::ok(format!(
                "[memory] index_path: {path}（{detail}）→ 语义检索{}",
                self.vector_word()
            )));
        } else {
            out.push(ConfigCheck::warn(format!(
                "[memory] index_path: 配了 {path}（{detail}）但未启用向量后端（当前用关键词召回）：{}",
                self.vector_blocked_by_or_unknown()
            )));
        }

        // ---- [embedding] ----
        let emb = format!("{} @ {}", cfg.embedding.model, cfg.embedding.base_url);
        if self.vector_enabled {
            out.push(ConfigCheck::ok(format!(
                "[embedding]: {emb} → 语义检索{}（召回走向量）",
                self.vector_word()
            )));
        } else if cfg.has_embedding_key() {
            out.push(ConfigCheck::warn(format!(
                "[embedding]: 配了 {emb} 但未启用语义检索：{}",
                self.vector_blocked_by_or_unknown()
            )));
        } else {
            out.push(ConfigCheck::warn(format!(
                "[embedding]: 配了 {emb}，但凭据为空且未启用语义检索"
            )));
        }

        // ---- [brain.fallback] on_decide / on_summarize ----
        //
        // 这两行守的是「降级策略可配置」这条需求的**可见性**：
        // 用户改了 `[brain.fallback]` 之后，唯一能确认「真的生效了」的地方
        // 就是这里。所以口径与上面几项一致：报生效值，并标 [默认]/[自定义]。
        // `[默认]` 的判据是「用户有没有显式写」，不是「值等不等于缺省值」——
        // 显式写 `rule_based` 与缺省值相同，但意图是「我确认过」。
        for (which, got, explicit, want) in [
            (
                "on_decide",
                self.fallback_on_decide,
                cfg.brain.fallback.on_decide_explicit,
                cfg.brain.fallback.on_decide,
            ),
            (
                "on_summarize",
                self.fallback_on_summarize,
                cfg.brain.fallback.on_summarize_explicit,
                cfg.brain.fallback.on_summarize,
            ),
        ] {
            match got {
                Some(mode) => {
                    let origin = if explicit { "[自定义]" } else { "[默认]" };
                    if mode == want {
                        out.push(ConfigCheck::ok(format!(
                            "[brain.fallback] {which}: {}{origin}",
                            mode.label()
                        )));
                    } else {
                        out.push(ConfigCheck::warn(format!(
                            "[brain.fallback] {which}: 配置 {want:?}，但生效的是 {mode:?}（配置未生效！）"
                        )));
                    }
                }
                None => out.push(ConfigCheck::warn(format!(
                    "[brain.fallback] {which}: 未实测（编排器未构造）"
                ))),
            }
        }

        out
    }

    fn vector_blocked_by_or_unknown(&self) -> &str {
        if self.vector_blocked_by.trim().is_empty() {
            "原因未知"
        } else {
            &self.vector_blocked_by
        }
    }
}

impl AudioSection {
    /// 启动 / doctor 时的**联网**探测：配置的 STT 模型在上游到底存不存在。
    ///
    /// # 为什么要单独一个 async 方法
    ///
    /// [`AppConfig::checks`] 刻意不联网（一次断网会变成一屏看不懂的红字），
    /// 但「模型名写错」恰恰只有联网才知道 —— 本地配置看起来完美，
    /// 第一次转写才拿到 `model_not_found`。两者拆开：
    /// `checks()` 管静态配置，本方法管上游事实，由 `doctor` 显式调用。
    ///
    /// # 三态语义
    ///
    /// - 上游认这个模型 → `OK`
    /// - 上游给了列表但没有它 → `WARN` 并列出可用模型（这才是要改的那种）
    /// - 查不出来（断网 / 不支持 `/models`）→ `WARN` 但文案说「探测失败」，
    ///   **不**暗示配置有错
    ///
    /// 本地后端不参与：它没有「模型清单」这个概念，可执行文件在不在
    /// 已经由 [`AppConfig::checks`] 报过了。
    pub async fn probe_stt_models(&self) -> Vec<ConfigCheck> {
        use jarvis_brain::ModelPresence;

        let Some(stt) = self.stt.as_ref() else {
            return Vec::new();
        };
        if !stt.resolve_backends().iter().any(|b| b == "openai") {
            return Vec::new();
        }

        let backend = jarvis_brain::OpenAiSttBackend::new(stt.to_config());
        let model = stt.openai_values().1;
        match backend.check_model().await {
            ModelPresence::Present => vec![ConfigCheck::ok(format!(
                "STT 模型探测: {model} 在上游模型列表中"
            ))],
            ModelPresence::Absent { available } => vec![ConfigCheck::warn(format!(
                "STT 模型探测: 上游没有 {model}；可用: {}",
                available.join(", ")
            ))],
            ModelPresence::Unknown { reason } => vec![ConfigCheck::warn(format!(
                "STT 模型探测: 无法查询上游模型列表（{reason}）；这不代表配置有错"
            ))],
        }
    }
}

// ---------------------------------------------------------------------------
// 加载
// ---------------------------------------------------------------------------

/// 决定这次实际读哪个文件。
///
/// 返回值语义：
/// - `Some(p)`：`--config` 给了路径（即使文件不存在也照原样返回，
///   让 [`load`] 报一条说得清的错误，而不是静默回落到默认配置）；
/// - `Some("./jarvis.toml")`：没给 `--config`，但当前目录有默认文件；
/// - `None`：两处都没有。
/// 按平台习惯探测配置文件的默认位置。返回第一个存在的。
///
/// 顺序（Linux 优先，因为那是主要部署目标）：
///
/// | 平台 | 系统级 | 用户级 |
/// |---|---|---|
/// | Linux | `/etc/jarvis/jarvis.toml` | `~/.config/jarvis/jarvis.toml` |
/// | Windows | `%PROGRAMDATA%\jarvis\jarvis.toml` | `%APPDATA%\jarvis\jarvis.toml` |
/// | macOS | 同 Linux（XDG） | 同 Linux |
///
/// 为什么需要这个：服务化部署时 cwd 通常不是用户以为的地方 ——
/// systemd 的 `WorkingDirectory` 常是 `/`，NSSM 默认是 `C:\Windows\System32`。
/// 只认「当前目录下的 jarvis.toml」会让服务启动时静默用默认配置，
/// 表现为「改了配置但没生效」，极难排查。
///
/// 另外遵循 `XDG_CONFIG_HOME`：Linux 用户显式设了它就应该优先用。
fn platform_config_candidates() -> Vec<PathBuf> {
    let mut out: Vec<PathBuf> = Vec::new();

    // 1. XDG_CONFIG_HOME（Linux/macOS 用户级，最优先）
    if let Ok(xdg) = std::env::var("XDG_CONFIG_HOME") {
        let p = PathBuf::from(xdg).join("jarvis").join(DEFAULT_CONFIG_FILE);
        out.push(p);
    }

    #[cfg(windows)]
    {
        // 系统级
        if let Ok(pd) = std::env::var("PROGRAMDATA") {
            out.push(PathBuf::from(pd).join("jarvis").join(DEFAULT_CONFIG_FILE));
        }
        // 用户级
        if let Ok(ad) = std::env::var("APPDATA") {
            out.push(PathBuf::from(ad).join("jarvis").join(DEFAULT_CONFIG_FILE));
        }
    }

    #[cfg(not(windows))]
    {
        // 系统级
        out.push(PathBuf::from("/etc/jarvis").join(DEFAULT_CONFIG_FILE));
        // 用户级（XDG 默认值）
        if let Ok(home) = std::env::var("HOME") {
            out.push(
                PathBuf::from(home)
                    .join(".config")
                    .join("jarvis")
                    .join(DEFAULT_CONFIG_FILE),
            );
        }
    }

    out
}

/// 按平台习惯给出默认数据目录。
///
/// | 平台 | 位置 |
/// |---|---|
/// | Linux | `$XDG_DATA_HOME/jarvis`，缺省 `~/.local/share/jarvis` |
/// | Windows | `%LOCALAPPDATA%\jarvis` |
/// | 兜底 | 当前目录下的 `jarvis-data` |
///
/// 为什么不能固定 `./jarvis-data`：systemd 服务的 `WorkingDirectory`
/// 常是 `/`，`./jarvis-data` 会尝试写到根目录 —— 通常权限不够，
/// 或者写进去了但用户永远找不到。
///
/// 服务化部署时通常会用 `--data-dir /var/lib/jarvis` 显式指定，
/// 这个函数只负责「用户没指定时别把文件扔到莫名其妙的地方」。
pub fn default_data_dir() -> PathBuf {
    // 1. XDG_DATA_HOME（Linux 用户级标准）
    if let Ok(xdg) = std::env::var("XDG_DATA_HOME") {
        let trimmed = xdg.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed).join("jarvis");
        }
    }

    #[cfg(windows)]
    {
        if let Ok(ad) = std::env::var("LOCALAPPDATA") {
            return PathBuf::from(ad).join("jarvis");
        }
    }

    #[cfg(not(windows))]
    {
        if let Ok(home) = std::env::var("HOME") {
            let trimmed = home.trim();
            if !trimmed.is_empty() {
                return PathBuf::from(trimmed).join(".local").join("share").join("jarvis");
            }
        }
    }

    // 兜底：当前目录（容器里 /root 不存在 HOME 时的最后一条路）
    PathBuf::from("./jarvis-data")
}

pub fn resolve_config_path(explicit: Option<&Path>) -> Option<PathBuf> {
    // 1. 显式 --config 最优先，即使文件不存在也照原样返回 ——
    //    让 load 报一条说得清的错误，而不是静默回落到默认配置。
    if let Some(p) = explicit {
        return Some(p.to_path_buf());
    }

    // 2. 环境变量 JARVIS_CONFIG
    if let Ok(env_path) = std::env::var("JARVIS_CONFIG") {
        let trimmed = env_path.trim();
        if !trimmed.is_empty() {
            return Some(PathBuf::from(trimmed));
        }
    }

    // 3. 平台标准位置（第一个存在的）
    for cand in platform_config_candidates() {
        if cand.is_file() {
            return Some(cand);
        }
    }

    // 4. 当前目录（开发时的常见位置，也是最后兜底）
    let fallback = PathBuf::from(DEFAULT_CONFIG_FILE);
    if fallback.is_file() {
        return Some(fallback);
    }

    None
}

/// 从文件加载配置，支持环境变量覆盖。
///
/// 文件不存在时：
/// - `--config` 指定了路径 → 报错（用户显式指了文件，静默换默认配置只会让人困惑）；
/// - 没指定且当前目录也没有 → 用全默认配置 + 一条日志。
pub fn load(path: Option<&Path>) -> Result<AppConfig> {
    match resolve_config_path(path) {
        Some(p) => {
            let text = std::fs::read_to_string(&p).with_context(|| {
                format!(
                    "读取配置文件失败: {}（--config 指定的文件必须存在）",
                    p.display()
                )
            })?;

            // 基准目录 = 配置文件所在目录。空父路径（裸文件名）按当前目录算。
            let base = p
                .parent()
                .filter(|d| !d.as_os_str().is_empty())
                .map(Path::to_path_buf)
                .unwrap_or_else(|| PathBuf::from("."));

            let mut cfg = build(&text, true)
                .with_context(|| format!("解析配置文件失败: {}", p.display()))?;
            cfg.resolve_paths(&base);
            info!(path = %p.display(), "已加载配置文件");
            Ok(cfg)
        }
        None => {
            let cwd = std::env::current_dir().context("取当前工作目录失败")?;
            let mut cfg = build("", true).context("构造默认配置失败")?;
            cfg.resolve_paths(&cwd);
            // 把「查过哪些位置」打出来：服务化部署时最常问的就是
            // 「我的配置到底被读了吗」，没有这条日志只能靠 strace。
            let candidates: Vec<String> = platform_config_candidates()
                .iter()
                .map(|p| p.display().to_string())
                .collect();
            info!(
                searched = ?candidates,
                "未找到配置文件，使用内置默认配置（可用 --config 或 JARVIS_CONFIG 指定）"
            );
            Ok(cfg)
        }
    }
}

/// 只解析一段 TOML 文本，不读文件、不读环境变量。
///
/// 单独暴露出来是为了让测试与「配置编辑器」这类场景拿到确定的语义：
/// 环境变量是进程级全局状态，混进解析函数会让结果不可复现。
/// 当前唯一的调用方是测试 —— 但这是刻意保留的公开入口，
/// 上层做「读一段配置再决定怎么写回文件」时需要它。
#[allow(dead_code)]
pub fn from_toml_str(text: &str) -> Result<AppConfig> {
    build(text, false)
}

/// 默认配置展开 → 文件覆盖 → 环境变量覆盖 → 反序列化 → 校验。
fn build(text: &str, use_env: bool) -> Result<AppConfig> {
    let defaults = defaults_value()?;
    let mut merged = defaults.clone();

    // `[brain.fallback]` 的两个键有没有被**用户**写过。
    //
    // 为什么不能靠「值等于缺省值」推断：用户显式写 `on_decide = "rule_based"`
    // 时值与缺省相同，但意图是「我确认过这一档」。doctor 要报 `[自定义]`，
    // 否则用户会以为自己写的配置没被读进来。
    //
    // 判定放在这里而不是反序列化里：serde 只看「合成后的值」，
    // 分不清它来自默认值还是文件。只有这一层同时看得见两份输入。
    let mut fallback_explicit = (false, false);

    if !text.trim().is_empty() {
        let file: toml::Value = toml::from_str(text).context("配置文件不是合法的 TOML")?;
        if !file.is_table() {
            bail!("配置文件顶层必须是表，例如 [llm] / [embedding] / [memory]");
        }
        fallback_explicit = fallback_keys_in_file(&file);
        // 拼错的键在 serde 里会被静默丢弃 —— 那是排查起来最费劲的一类问题，
        // 所以这里主动比对默认结构并告警。
        warn_unknown_keys(&file, &defaults, "");
        merge_into(&mut merged, &file);
    }

    // 环境变量覆盖也算「用户显式设过」：容器里给
    // `JARVIS__BRAIN__FALLBACK__ON_DECIDE=fail` 与写进文件是同一个意图。
    // 但 `apply_value_env_overrides` 只遍历**已存在**的键，而
    // `brain.fallback.on_decide` 在默认结构里必然存在，所以这里只需探一次
    // 环境变量是否非空 —— 它已经进 `merged` 了。
    if use_env {
        if read_env_non_empty(&fallback_env_var("ON_DECIDE")).is_some() {
            fallback_explicit.0 = true;
        }
        if read_env_non_empty(&fallback_env_var("ON_SUMMARIZE")).is_some() {
            fallback_explicit.1 = true;
        }
    }

    if use_env {
        apply_value_env_overrides(&mut merged)?;
        // 语音是嵌套节（`[audio.stt]` / `[audio.tts]`），通用覆盖处理不了表套表，
        // 这里单独走一遍专用前缀。
        apply_audio_env_overrides(&mut merged)?;
        // `[brain.fallback]` 同样是表套表（brain → fallback → 字段），
        // 通用覆盖只走两层，够不到。单独处理一遍，让容器部署也能改降级策略。
        apply_brain_fallback_env_overrides(&mut merged)?;
    }

    // 走一趟文本而不是 `Value::try_into`：这一步的行为在两版 toml 之间最稳，
    // 代价是一次可以忽略的序列化。
    let rendered = toml::to_string(&merged).context("合并后的配置重新序列化失败")?;
    let mut cfg: AppConfig = toml::from_str(&rendered).context("配置项类型不匹配")?;

    // 把「来源」补回去（这两个字段是 `serde(skip)` 的，解析时必然为 false）。
    cfg.brain.fallback.on_decide_explicit = fallback_explicit.0;
    cfg.brain.fallback.on_summarize_explicit = fallback_explicit.1;

    if use_env {
        apply_credential_env(&mut cfg);
    }

    cfg.validate()?;
    Ok(cfg)
}

/// `[brain.fallback]` 两个键对应的环境变量名。
fn fallback_env_var(field_upper: &str) -> String {
    format!("{ENV_PREFIX}BRAIN__FALLBACK__{field_upper}")
}

/// 看用户给的 TOML 里有没有真的写 `[brain.fallback] on_decide / on_summarize`。
///
/// 返回值是 `(on_decide 写了?, on_summarize 写了?)`。
/// 只认这两条具体路径：整节存在但只写了一项时，另一项仍算默认。
fn fallback_keys_in_file(file: &toml::Value) -> (bool, bool) {
    let table = file
        .get("brain")
        .and_then(|b| b.get("fallback"))
        .and_then(|f| f.as_table());
    match table {
        Some(t) => (
            t.contains_key("on_decide"),
            t.contains_key("on_summarize"),
        ),
        None => (false, false),
    }
}

/// 把 `AppConfig::default()` 变成一张 TOML 表，作为合并底座。
fn defaults_value() -> Result<toml::Value> {
    let text = toml::to_string(&AppConfig::default()).context("默认配置序列化失败")?;
    let v: toml::Value = toml::from_str(&text).context("默认配置不是合法 TOML")?;
    Ok(v)
}

/// 递归合并：`src` 覆盖 `dst`，表按层合并，其余类型直接替换。
fn merge_into(dst: &mut toml::Value, src: &toml::Value) {
    match (dst, src) {
        (toml::Value::Table(d), toml::Value::Table(s)) => {
            for (k, v) in s {
                match d.get_mut(k) {
                    Some(slot) => merge_into(slot, v),
                    None => {
                        d.insert(k.clone(), v.clone());
                    }
                }
            }
        }
        (d, s) => *d = s.clone(),
    }
}

/// 报告文件里出现、但默认结构里没有的键。
///
/// `[audio.stt]` / `[audio.tts]` 以及它们下面的 `openai` / `local` 子表都是
/// **可选嵌套表**：默认配置里它们不存在（`None` + `skip_serializing_if`），
/// 所以「base 里没有这个键」不能直接当拼写错。
///
/// 这里给出一张「已知路径 → 允许的直接子键」清单，按**完整路径**匹配。
/// 早期版本只在顶层比 `audio` 的子键，结果把 `[audio.stt]` 里的
/// `base_url` 全报成未知项 —— 一条无中生有的 WARN 比不告警更误导人。
fn warn_unknown_keys(file: &toml::Value, defaults: &toml::Value, prefix: &str) {
    /// 已知的可选嵌套表：完整路径 → 允许的直接子键。
    const OPTIONAL_CHILDREN: &[(&str, &[&str])] = &[
        ("audio", &["stt", "tts"]),
        (
            "audio.stt",
            &[
                "base_url",
                "api_key",
                "model",
                "language",
                "backends",
                "openai",
                "local",
            ],
        ),
        ("audio.tts", &["base_url", "api_key", "model", "voice"]),
        (
            "audio.stt.openai",
            &["base_url", "api_key", "model", "language"],
        ),
        (
            "audio.stt.local",
            &["command", "model", "args", "timeout_seconds"],
        ),
    ];

    let (Some(f), Some(d)) = (file.as_table(), defaults.as_table()) else {
        return;
    };
    for (k, v) in f {
        let path = if prefix.is_empty() {
            k.clone()
        } else {
            format!("{prefix}.{k}")
        };
        match d.get(k) {
            Some(slot) if slot.is_table() && v.is_table() => warn_unknown_keys(v, slot, &path),
            Some(_) => {}
            None => {
                // 命中可选表白名单 → 不告警，改为按清单检查它的直接子键
                if let Some((_, allowed)) = OPTIONAL_CHILDREN.iter().find(|(p, _)| *p == path) {
                    if let Some(sub) = v.as_table() {
                        for (sub_key, sub_val) in sub {
                            let sub_path = format!("{path}.{sub_key}");
                            // 更深一层的已知表：递归进它自己的清单检查，
                            // 否则 `[audio.stt.local] comand = "..."` 这种
                            // 少一个 m 的拼写错会一路静默到运行期。
                            if let Some((_, deeper)) =
                                OPTIONAL_CHILDREN.iter().find(|(p, _)| *p == sub_path)
                            {
                                if let Some(deeper_tbl) = sub_val.as_table() {
                                    for key in deeper_tbl.keys() {
                                        if !deeper.contains(&key.as_str()) {
                                            warn!(
                                                key = %format!("{sub_path}.{key}"),
                                                "未知配置项，已忽略（检查拼写）"
                                            );
                                        }
                                    }
                                }
                                continue;
                            }
                            if !allowed.contains(&sub_key.as_str()) {
                                warn!(key = %sub_path, "未知配置项，已忽略（检查拼写）");
                            }
                        }
                    }
                    continue;
                }
                warn!(key = %path, "未知配置项，已忽略（检查拼写）")
            }
        }
    }
}

/// 通用环境变量覆盖：`JARVIS__<节>__<字段>`。
///
/// 按字段**原有类型**转换，这样 `JARVIS__LLM__TEMPERATURE=0.1` 得到的是浮点数，
/// 而不是字符串 `"0.1"` 让 serde 报类型错。
fn apply_value_env_overrides(root: &mut toml::Value) -> Result<()> {
    let Some(table) = root.as_table_mut() else {
        return Ok(());
    };
    let sections: Vec<String> = table.keys().cloned().collect();

    for section in sections {
        let Some(sub) = table.get_mut(&section).and_then(|v| v.as_table_mut()) else {
            continue;
        };
        let keys: Vec<String> = sub.keys().cloned().collect();
        for key in keys {
            let var = format!(
                "{}{}__{}",
                ENV_PREFIX,
                section.to_uppercase(),
                key.to_uppercase()
            );
            let Ok(raw) = std::env::var(&var) else {
                continue;
            };
            let raw = raw.trim().to_string();
            let Some(slot) = sub.get_mut(&key) else {
                continue;
            };
            let new = coerce_env_value(slot, &raw)
                .with_context(|| format!("环境变量 {var} 覆盖 {section}.{key} 失败"))?;
            *slot = new;
        }
    }
    Ok(())
}

/// `[brain.fallback]` 的环境变量覆盖。
///
/// 通用覆盖（[`apply_value_env_overrides`]）只走「节 → 字段」两层，
/// 而这一节是三层（`brain` → `fallback` → 字段），够不到。
///
/// 变量名沿用同一套约定：`JARVIS__BRAIN__FALLBACK__ON_DECIDE=fail`。
///
/// # 为什么这里要做完整校验而不只是塞值
///
/// 用户写 `ON_DECIDE=rulebased`（少下划线）时如果原样塞进去，
/// 最终会在 serde 反序列化那一步报一个只说「unknown variant」的错，
/// 看不出是哪个配置项。这里就地报错并列出三个合法值。
fn apply_brain_fallback_env_overrides(root: &mut toml::Value) -> Result<()> {
    let Some(table) = root.as_table_mut() else {
        return Ok(());
    };
    // 默认结构里 `[brain.fallback]` 一定存在（`BrainSection::default()` 会展开），
    // 但为了不依赖这个隐含约定，缺的时候补出来。
    let brain = table
        .entry("brain".to_string())
        .or_insert_with(|| toml::Value::Table(toml::map::Map::new()));
    let Some(brain_tbl) = brain.as_table_mut() else {
        bail!("配置项 brain 必须是表（[brain]）");
    };
    let fallback = brain_tbl
        .entry("fallback".to_string())
        .or_insert_with(|| toml::Value::Table(toml::map::Map::new()));
    let Some(fb_tbl) = fallback.as_table_mut() else {
        bail!("配置项 brain.fallback 必须是表（[brain.fallback]）");
    };

    for (field, upper) in [("on_decide", "ON_DECIDE"), ("on_summarize", "ON_SUMMARIZE")] {
        let var = fallback_env_var(upper);
        let Some(raw) = read_env_non_empty(&var) else {
            continue;
        };
        let value = raw.trim().to_ascii_lowercase();
        // 只接受三个字面量。写 `RuleBased` / `RULE_BASED` 也认（统一转小写），
        // 但 `rulebased` 这种不在清单里的一律报错。
        if !crate::brain_plugins::FALLBACK_MODE_VALUES.contains(&value.as_str()) {
            bail!(
                "{var} 的取值 {raw:?} 不合法；合法值：{}",
                crate::brain_plugins::FALLBACK_MODE_VALUES.join(" / ")
            );
        }
        fb_tbl.insert(field.to_string(), toml::Value::String(value));
    }
    Ok(())
}

/// 把环境变量字符串转成目标字段的类型。
fn coerce_env_value(current: &toml::Value, raw: &str) -> Result<toml::Value> {
    Ok(match current {
        toml::Value::String(_) => toml::Value::String(raw.to_string()),
        toml::Value::Integer(_) => {
            let n: i64 = raw
                .parse()
                .with_context(|| format!("期望整数，实际 {raw:?}"))?;
            toml::Value::Integer(n)
        }
        toml::Value::Float(_) => {
            let f: f64 = raw
                .parse()
                .with_context(|| format!("期望小数，实际 {raw:?}"))?;
            toml::Value::Float(f)
        }
        toml::Value::Boolean(_) => {
            let b = match raw.to_ascii_lowercase().as_str() {
                "1" | "true" | "yes" | "on" => true,
                "0" | "false" | "no" | "off" => false,
                other => bail!("期望布尔值（true/false），实际 {other:?}"),
            };
            toml::Value::Boolean(b)
        }
        toml::Value::Array(items) => {
            // 只支持字符串数组（目前唯一的数组字段是命令白名单）：逗号分隔。
            if !items.is_empty() && !matches!(items[0], toml::Value::String(_)) {
                bail!("这个数组字段的元素不是字符串，暂不支持环境变量覆盖");
            }
            let vals = raw
                .split(',')
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(|s| toml::Value::String(s.to_string()))
                .collect();
            toml::Value::Array(vals)
        }
        other => bail!("字段类型 {:?} 暂不支持环境变量覆盖", other.type_str()),
    })
}

/// 语音节的环境变量覆盖。
///
/// 支持两种前缀，**专用前缀后应用**（同名项冲突时它赢）：
///
/// ```text
/// JARVIS__AUDIO__STT__API_KEY     通用前缀的嵌套写法
/// JARVIS_AUDIO__STT__API_KEY      语音专用前缀（更短，推荐）
/// ```
///
/// 两个语义要点：
///
/// 1. **节不存在时按默认值补出来**。这样容器里只给 `JARVIS_AUDIO__STT__API_KEY`
///    就能启用语音，不必再挂个配置文件 —— 这正是环境变量覆盖存在的理由。
/// 2. **值按目标字段的类型转换**（`language` 是 `Option<String>`，按字符串塞）。
fn apply_audio_env_overrides(root: &mut toml::Value) -> Result<()> {
    let Some(table) = root.as_table_mut() else {
        return Ok(());
    };

    // audio 节本身在默认结构里一定存在（AudioSection::default 序列化成 {}）
    let audio = table
        .entry("audio".to_string())
        .or_insert_with(|| toml::Value::Table(toml::map::Map::new()));
    let Some(audio_tbl) = audio.as_table_mut() else {
        return Ok(());
    };

    // 字段表必须**显式列出**，不能靠遍历默认 TOML 的键：
    // `language: Option<String>` 为 `None` 时会被 `skip_serializing_if` 跳过，
    // 默认 TOML 里根本没有这个键 —— 靠遍历就永远覆盖不到它。
    // 每个元素：字段名、是否可选（可选字段在默认值里可能缺席）。
    //
    // `backends` 是字符串数组，`coerce_env_value` 已支持逗号分隔，
    // 所以 `JARVIS_AUDIO__STT__BACKENDS=local,openai` 能直接写。
    let stt_fields: &[&str] = &["base_url", "api_key", "model", "language", "backends"];
    let tts_fields: &[&str] = &["base_url", "api_key", "model", "voice"];

    for (direction, fields) in [("stt", stt_fields), ("tts", tts_fields)] {
        let dir_upper = direction.to_uppercase();

        // 先收集本方向所有命中的覆盖值
        let mut hits: Vec<(String, String)> = Vec::new();
        for field in fields {
            let field_upper = field.to_uppercase();
            let dedicated = format!("{ENV_AUDIO_PREFIX}{dir_upper}__{field_upper}");
            let generic = format!("{ENV_PREFIX}AUDIO__{dir_upper}__{field_upper}");
            if let Some(raw) = read_env_non_empty(&dedicated).or_else(|| read_env_non_empty(&generic))
            {
                hits.push((field.to_string(), raw));
            }
        }

        // 嵌套后端的覆盖：`JARVIS_AUDIO__STT__LOCAL__COMMAND` 等。
        // 单独收集，因为它们要落到 `[audio.stt.local]` 这层子表里。
        let nested = collect_nested_stt_env(direction);

        if hits.is_empty() && nested.is_empty() {
            continue;
        }

        // 有命中才补默认节：避免「只给了个 key 但没 base_url」时凭空造出坏配置
        // （那种情况在 validate() 里会被拦下，但这里能更早地表现成「没配」）。
        //
        // 注意判定基准变了：只配本地后端是合法形态，此时 base_url 允许为空。
        let has_required = hits.iter().any(|(k, v)| {
            matches!(k.as_str(), "base_url" | "model" | "backends") && !v.trim().is_empty()
        }) || !nested.is_empty();
        let entry = audio_tbl.entry(direction.to_string()).or_insert_with(|| {
            if has_required {
                match direction {
                    "stt" => section_to_toml(&SttSection::default()),
                    _ => section_to_toml(&TtsSection::default()),
                }
            } else {
                toml::Value::Table(toml::map::Map::new())
            }
        });
        if !entry.is_table() {
            bail!("配置项 audio.{direction} 必须是表（[audio.{direction}]）");
        }
        let Some(sub) = entry.as_table_mut() else {
            continue;
        };

        for (field, raw) in hits {
            // 已有键按它自己的类型转换；可选字段缺席时直接按字符串插入
            let new = match sub.get(&field) {
                Some(slot) => coerce_env_value(slot, &raw).with_context(|| {
                    format!("环境变量覆盖 audio.{direction}.{field} 失败（值 {raw:?}）")
                })?,
                None => toml::Value::String(raw),
            };
            sub.insert(field, new);
        }

        // 嵌套子表：缺节时按默认值补出来，再把命中的字段塞进去
        for (backend, fields_hit) in nested {
            let default_sub = match backend.as_str() {
                "local" => section_to_toml(&LocalSttSection::default()),
                _ => section_to_toml(&OpenAiSttSection::default()),
            };
            let slot = sub
                .entry(backend.clone())
                .or_insert_with(|| default_sub.clone());
            if !slot.is_table() {
                bail!("配置项 audio.{direction}.{backend} 必须是表");
            }
            if let Some(t) = slot.as_table_mut() {
                for (field, raw) in fields_hit {
                    let new = match t.get(&field) {
                        Some(cur) => coerce_env_value(cur, &raw).with_context(|| {
                            format!(
                                "环境变量覆盖 audio.{direction}.{backend}.{field} 失败（值 {raw:?}）"
                            )
                        })?,
                        None => toml::Value::String(raw),
                    };
                    t.insert(field, new);
                }
            }
        }
    }
    Ok(())
}

/// 收集 `JARVIS_AUDIO__STT__LOCAL__*` / `..._OPENAI__*` 这类嵌套覆盖。
///
/// 返回 `[(子节名, [(字段, 值)])]`。只处理 STT（TTS 目前没有多后端）。
fn collect_nested_stt_env(direction: &str) -> Vec<(String, Vec<(String, String)>)> {
    if direction != "stt" {
        return Vec::new();
    }
    // 子节 → 允许的字段
    const NESTED: &[(&str, &[&str])] = &[
        ("openai", &["base_url", "api_key", "model", "language"]),
        (
            "local",
            &["command", "model", "timeout_seconds", "args"],
        ),
    ];

    let mut out = Vec::new();
    for (backend, fields) in NESTED {
        let backend_upper = backend.to_uppercase();
        let mut hits = Vec::new();
        for field in *fields {
            let field_upper = field.to_uppercase();
            let dedicated = format!("{ENV_AUDIO_PREFIX}STT__{backend_upper}__{field_upper}");
            let generic = format!("{ENV_PREFIX}AUDIO__STT__{backend_upper}__{field_upper}");
            if let Some(raw) = read_env_non_empty(&dedicated).or_else(|| read_env_non_empty(&generic))
            {
                hits.push((field.to_string(), raw));
            }
        }
        if !hits.is_empty() {
            out.push((backend.to_string(), hits));
        }
    }
    out
}

/// 把一个配置节序列化成 TOML 表，供环境变量覆盖时当默认值用。
fn section_to_toml<T: Serialize>(section: &T) -> toml::Value {
    toml::to_string(section)
        .ok()
        .and_then(|t| toml::from_str::<toml::Value>(&t).ok())
        .unwrap_or_else(|| toml::Value::Table(toml::map::Map::new()))
}

/// 专用凭据环境变量：优先级高于文件与通用覆盖。
fn apply_credential_env(cfg: &mut AppConfig) {
    if let Some(k) = read_env_non_empty(ENV_LLM_KEY) {
        cfg.llm.api_key = k;
    }
    if let Some(k) = read_env_non_empty(ENV_EMBED_KEY) {
        cfg.embedding.api_key = k;
    }
    // 语音两个方向各一把 key：用同一把去念又去听是不现实的（上游本来就是两家）
    if let Some(k) = read_env_non_empty(ENV_AUDIO_STT_KEY) {
        if let Some(s) = cfg.audio.stt.as_mut() {
            s.api_key = k;
        }
    }
    if let Some(k) = read_env_non_empty(ENV_AUDIO_TTS_KEY) {
        if let Some(t) = cfg.audio.tts.as_mut() {
            t.api_key = k;
        }
    }
}

/// 读环境变量，空串按「没设置」处理 —— 容器里 `-e KEY=` 太常见了。
fn read_env_non_empty(name: &str) -> Option<String> {
    match std::env::var(name) {
        Ok(v) if !v.trim().is_empty() => Some(v.trim().to_string()),
        _ => None,
    }
}

// ---------------------------------------------------------------------------
// 行为
// ---------------------------------------------------------------------------

impl AppConfig {
    /// 把三个路径字段的相对形式按 `base` 展开。
    ///
    /// 幂等：已经是绝对路径的原样保留，重复调用不会越拼越长。
    pub fn resolve_paths(&mut self, base: &Path) {
        self.memory.db_path = absolutize(base, &self.memory.db_path);
        self.memory.index_path = absolutize(base, &self.memory.index_path);
        self.persona.db_path = absolutize(base, &self.persona.db_path);
        // 知识库的 `db_path` 是字符串，空串有「用 data_dir 默认位置」的语义 ——
        // 这里**不能**把它展开成 base 目录（那会让「空 = 默认」失效）。
        // 只有非空时才按配置目录展开。
        let kb = self.knowledge.db_path.trim();
        if !kb.is_empty() {
            self.knowledge.db_path =
                absolutize(base, Path::new(kb)).to_string_lossy().into_owned();
        }
    }

    /// LLM 凭据是否就位。
    pub fn has_llm_key(&self) -> bool {
        !self.llm.api_key.trim().is_empty()
    }

    /// 嵌入凭据是否就位。
    pub fn has_embedding_key(&self) -> bool {
        !self.embedding.api_key.trim().is_empty()
    }

    /// 语义校验。范围检查放这里而不是靠字段类型：
    /// serde 表达不了 `> 0`，而 0 值会在运行时变成除零或「永不衰减」。
    pub fn validate(&self) -> Result<()> {
        if self.llm.base_url.trim().is_empty() {
            bail!("llm.base_url 为空：需要 OpenAI 兼容端点，例如 http://127.0.0.1:3000/v1");
        }
        if self.llm.model.trim().is_empty() {
            bail!("llm.model 为空：需要给出模型名");
        }
        if self.llm.timeout_seconds == 0 {
            bail!("llm.timeout_seconds 必须 > 0");
        }
        if self.llm.max_tokens == 0 {
            bail!("llm.max_tokens 必须 > 0");
        }
        let t = self.llm.temperature;
        if !t.is_finite() || !(0.0..=2.0).contains(&t) {
            bail!("llm.temperature 必须落在 0.0..=2.0，实际 {t}");
        }

        if self.embedding.base_url.trim().is_empty() {
            bail!("embedding.base_url 为空：需要 OpenAI 兼容端点");
        }
        if self.embedding.model.trim().is_empty() {
            bail!("embedding.model 为空：需要给出向量模型名");
        }
        if self.embedding.batch_size == 0 {
            bail!("embedding.batch_size 必须 > 0");
        }
        if self.embedding.timeout_seconds == 0 {
            bail!("embedding.timeout_seconds 必须 > 0");
        }

        if self.memory.db_path.as_os_str().is_empty() {
            bail!("memory.db_path 为空：需要给出记忆库路径");
        }
        if self.memory.index_path.as_os_str().is_empty() {
            bail!("memory.index_path 为空：需要给出向量索引路径");
        }
        if self.memory.top_k == 0 {
            bail!("memory.top_k 必须 > 0");
        }
        let hl = self.memory.half_life_hours;
        // 半衰期同时要求「有限」和「正」：Inf 会让衰减系数恒为 1（等于永不衰减），
        // 与配置意图相反，属于必须拦下的静默失效。
        if !hl.is_finite() || hl <= 0.0 {
            bail!("memory.half_life_hours 必须是正的有限数，实际 {hl}");
        }

        if self.persona.db_path.as_os_str().is_empty() {
            bail!("persona.db_path 为空：需要给出人格库路径");
        }

        if self.exec.timeout_seconds == 0 {
            bail!("exec.timeout_seconds 必须 > 0");
        }
        if self.exec.max_concurrent == 0 {
            bail!("exec.max_concurrent 必须 > 0");
        }

        // 知识库：只有启用时才校验数值。关闭时留一排 0 是合法的
        // （用户从 example 里删掉几行不该让进程起不来）。
        if self.knowledge.enabled {
            if self.knowledge.top_k == 0 {
                bail!("knowledge.top_k 必须 > 0");
            }
            // 分块参数的关系必须是「重叠 < 目标」，否则切分会原地打转
            // （每次前进 0 个字符）。这里用归一化后的值判断 ——
            // 0 会被抬成默认值，所以 `chunk_target = 0, chunk_overlap = 900`
            // 这种写法（600 与 900）必须被拦下。
            let (t, o) = self.knowledge.chunking();
            if o >= t {
                bail!(
                    "knowledge.chunk_overlap（{o}）必须小于 chunk_target（{t}）：\
                     否则相邻块会互相包含，检索结果全是重复"
                );
            }
        }

        // 语音：两节都可选，但「写了就必须写对」。
        // 只校验出现的方向，缺省方向不算错误 —— 语音整体关闭是合法部署形态。
        //
        // STT 有两种形态（扁平 / 多后端），校验必须都能覆盖：
        // 只配 `[audio.stt.local]` 时 base_url 允许为空（本地后端不需要它），
        // 但既然写了 `[audio.stt.openai]` 就必须写全端点与模型 ——
        // 半截的 openai 节在运行期只会得到 400，不如启动时就说清楚。
        if let Some(s) = self.audio.stt.as_ref() {
            let uses_openai = s.resolve_backends().iter().any(|b| b == "openai");
            // 老写法（没写 backends，也没写任何嵌套节）：扁平字段就是唯一配置，
            // 因此必须齐全 —— 这正是改造前的校验，一字不放松。
            let legacy_shape = s.backends.is_empty() && s.local.is_none() && s.openai.is_none();
            if uses_openai || legacy_shape {
                let (base, model) = s.openai_values();
                if base.trim().is_empty() {
                    bail!(
                        "audio.stt.base_url 为空：需要 OpenAI 兼容端点，\
                         例如 http://127.0.0.1:3000/v1（只配本地后端时请删掉 openai 项）"
                    );
                }
                if model.trim().is_empty() {
                    bail!("audio.stt.model 为空：需要给出转写模型名，例如 whisper-1");
                }
            }
            if let Some(local) = s.local.as_ref() {
                if !local.command.trim().is_empty() && local.timeout_seconds == 0 {
                    bail!("audio.stt.local.timeout_seconds 必须 > 0");
                }
            }
            // 写了 backends 却一个都配不全：这是最常见的配置失误
            // （`backends = ["local"]` 但忘了填 command），必须在启动时拦下。
            if !s.backends.is_empty() && s.resolve_backends().is_empty() {
                bail!(
                    "audio.stt.backends 声明了 {:?}，但没有任何后端配置完整：\
                     本地后端需要 command，openai 后端需要 base_url 与 model",
                    s.backends
                );
            }
        }
        if let Some(t) = self.audio.tts.as_ref() {
            if t.base_url.trim().is_empty() {
                bail!("audio.tts.base_url 为空：需要 OpenAI 兼容端点");
            }
            if t.model.trim().is_empty() {
                bail!("audio.tts.model 为空：需要给出合成模型名，例如 sambert-zhide-v1");
            }
        }

        // 搜索：`[websearch]` 整个是可选的，但「写了就必须写对」。
        //
        // 这里**不**因为「providers 里有后端但没填 key」报错：那种配置是合法的
        // —— 用户可能先写好降级顺序，key 之后由环境变量/运维填。
        // 但**拼错的后端名**必须拦下：`providers = ["tavly"]` 会让降级链
        // 悄悄少一家，而用户以为配好了。
        for raw in &self.websearch.providers {
            if jarvis_brain::SearchProvider::parse(raw).is_none() {
                bail!(
                    "websearch.providers 里有认不出的后端名 {:?}：\
                     可选 tavily / bocha / brave / exa",
                    raw
                );
            }
        }
        if !self.websearch.providers.is_empty() && !self.websearch.is_usable() {
            // 声明了降级链却一个 key 都没有：这不是错误（环境变量可能后补），
            // 但必须让启动日志说出来 —— 由 `checks()` 报 WARN，见下。
            tracing::warn!(
                providers = ?self.websearch.providers,
                "websearch 声明了后端但没有任何 key，搜索能力不会启用"
            );
        }

        let lv = self.logging.level.trim().to_ascii_lowercase();
        if lv.is_empty() {
            bail!("logging.level 为空：可选 trace/debug/info/warn/error/off");
        }
        let known = ["trace", "debug", "info", "warn", "error", "off"];
        if !known.contains(&lv.as_str()) && !lv.contains('=') && !lv.contains(',') {
            bail!(
                "logging.level = {:?} 认不出来：可选 trace/debug/info/warn/error/off，\
                 也接受 EnvFilter 写法如 \"jarvis=debug,warn\"",
                self.logging.level
            );
        }
        Ok(())
    }

    /// 启动时的凭据闸门。`chat` / 任何真正要调模型的入口都先过这里。
    ///
    /// 错误信息里带三种配法：用户此刻在终端里，最想知道的是「我该敲什么」。
    pub fn require_llm_credentials(&self) -> Result<()> {
        if self.has_llm_key() {
            return Ok(());
        }
        bail!(
            "LLM 凭据缺失：jarvis.toml 的 [llm] api_key 为空，环境变量 {ENV_LLM_KEY} 也没有设置。\n\
             任选一种配置方式：\n\
             1) 配置文件：在 [llm] 下写 api_key = \"sk-...\"\n\
             2) PowerShell：$env:{ENV_LLM_KEY} = \"sk-...\"\n\
             3) bash：export {ENV_LLM_KEY}=sk-...\n\
             当前 llm.base_url = {}, llm.model = {}",
            self.llm.base_url,
            self.llm.model
        )
    }

    /// 嵌入凭据的同一道闸门。
    ///
    /// # 为什么现在**没有**调用方
    ///
    /// 以前 `assemble` 无条件调它：没配嵌入 key 就拒绝启动。这等于把
    /// 「语义检索」这个可选能力升级成启动硬前提 —— 而缺 key 时退回关键词召回
    /// 完全可以正常工作。所以装配路径改成「缺凭据 → 降级 + WARN」，
    /// 由 [`AppliedFacts`] 把「为什么没走语义检索」如实报给 doctor。
    ///
    /// 方法本身保留：它是「我要**确保**语义检索可用」这句诉求的现成入口，
    /// 将来若出现一个真正依赖向量的子命令（比如 `jarvis index rebuild`），
    /// 应该调它而不是把判断再写一遍。
    #[allow(dead_code)]
    pub fn require_embedding_credentials(&self) -> Result<()> {
        if self.has_embedding_key() {
            return Ok(());
        }
        bail!(
            "嵌入凭据缺失：jarvis.toml 的 [embedding] api_key 为空，环境变量 {ENV_EMBED_KEY} 也没有设置。\n\
             任选一种配置方式：\n\
             1) 配置文件：在 [embedding] 下写 api_key = \"sk-...\"\n\
             2) PowerShell：$env:{ENV_EMBED_KEY} = \"sk-...\"\n\
             当前 embedding.base_url = {}, embedding.model = {}",
            self.embedding.base_url,
            self.embedding.model
        )
    }

    /// 给 `jarvis doctor` 用的一组检查项。
    ///
    /// 只读、不做网络探测：doctor 的第一职责是「告诉我配置是不是我以为的那样」，
    /// 把连通性检查混进来会让一次断网变成一堆看不懂的红字。
    pub fn checks(&self) -> Vec<ConfigCheck> {
        let mut out = Vec::new();

        out.push(ConfigCheck::ok(format!(
            "LLM: {} @ {}",
            self.llm.model, self.llm.base_url
        )));
        if self.has_llm_key() {
            out.push(ConfigCheck::ok("LLM api_key: 已配置"));
        } else {
            out.push(ConfigCheck::warn(format!(
                "LLM api_key 未配置（{ENV_LLM_KEY} 也未设置）"
            )));
        }

        out.push(ConfigCheck::ok(format!(
            "嵌入: {} @ {}",
            self.embedding.model, self.embedding.base_url
        )));
        if self.has_embedding_key() {
            out.push(ConfigCheck::ok("嵌入 api_key: 已配置"));
        } else {
            out.push(ConfigCheck::warn(format!(
                "嵌入 api_key 未配置（{ENV_EMBED_KEY} 也未设置）"
            )));
        }

        // 注意：这一行报的是**配置文件里的值**，不是生效值。
        //
        // 为什么保留它：用户需要确认「配置文件被读进来了、解析成了什么」
        // —— 拼错键名、环境变量覆盖、默认值继承都只能在这里看出来。
        //
        // 但它**不能**独立回答「配了有没有用」：`top_k` / `half_life_hours`
        // 曾经就是这样被骗过去的（doctor 显示 8，召回器实际也跑 8，
        // 看起来完全正常，但只要用户改了配置，显示的仍是 8）。
        // 所以这里显式标注口径，并指向真正的那一节。
        out.push(ConfigCheck::ok(format!(
            "记忆库: {}（配置值 top_k={}，半衰期 {} 小时；实际生效见「配置生效性」）",
            self.memory.db_path.display(),
            self.memory.top_k,
            self.memory.half_life_hours
        )));
        out.push(ConfigCheck::ok(format!(
            "向量索引: {}",
            self.memory.index_path.display()
        )));

        let persona_hint = if self.persona.default_persona_id.trim().is_empty() {
            "默认人格: 未设置（不启用）".to_string()
        } else {
            format!("默认人格: {}", self.persona.default_persona_id)
        };
        out.push(ConfigCheck::ok(format!(
            "人格库: {}（{persona_hint}）",
            self.persona.db_path.display()
        )));

        let allow_hint = if self.exec.allowed_commands.is_empty() {
            "不限制".to_string()
        } else {
            self.exec.allowed_commands.join(", ")
        };
        out.push(ConfigCheck::ok(format!(
            "执行: 超时 {}s，并发 {}，命令白名单: {allow_hint}",
            self.exec.timeout_seconds, self.exec.max_concurrent
        )));

        out.push(ConfigCheck::ok(format!("日志: {}", self.logging.level)));

        // 语音：三个状态各给一行 —— 关闭 / 只配一半 / 就绪。
        // 「只配一半」是最常见的现场（key 忘了填、command 忘了写），要能一眼看出来。
        //
        // STT 多一个维度（后端链）：挂 != 可用。所以这里既报链，也逐后端报，
        // 让 `doctor` 能直接回答「本地那个后端到底能不能跑」。
        match self.audio.stt.as_ref() {
            None => out.push(ConfigCheck::ok("语音识别(STT): 未配置（关闭）")),
            Some(s) if s.resolve_backends().is_empty() => out.push(ConfigCheck::warn(format!(
                "语音识别(STT): 没有可用后端（backends={:?}, base_url={:?}, model={:?}, local.command={:?}）",
                s.backends,
                s.base_url,
                s.model,
                s.local.as_ref().map(|l| l.command.as_str()).unwrap_or("")
            ))),
            Some(s) => {
                out.push(ConfigCheck::ok(format!(
                    "语音识别(STT): 后端链 {}",
                    s.backend_summary()
                )));
                // openai 后端的 key：内网网关常不校验，所以只是 Warn
                let chain = s.resolve_backends();
                if chain.iter().any(|b| b == "openai") && s.openai_key().trim().is_empty() {
                    out.push(ConfigCheck::warn(format!(
                        "STT api_key 未配置（{ENV_AUDIO_STT_KEY} 也未设置）"
                    )));
                }
                // 本地后端：命令存在性是可以静态判定的，直接报出来
                if chain.iter().any(|b| b == "local") {
                    if let Some(local) = s.local.as_ref() {
                        let cmd = local.command.trim();
                        if jarvis_brain::audio::command_available(cmd) {
                            out.push(ConfigCheck::ok(format!(
                                "STT 本地后端: {cmd} 可执行（超时 {}s）",
                                local.timeout_seconds
                            )));
                        } else {
                            // 这是 Warn 而不是 Err：部署可能在容器启动后才挂载二进制，
                            // 或者本地后端本来就只是备用链路。
                            out.push(ConfigCheck::warn(format!(
                                "STT 本地后端: 找不到可执行文件 {cmd:?}（该后端会被跳过，降级到下一个）"
                            )));
                        }
                    }
                }
            }
        }
        match self.audio.tts.as_ref() {
            None => out.push(ConfigCheck::ok("语音合成(TTS): 未配置（关闭）")),
            Some(t) if !t.is_complete() => out.push(ConfigCheck::warn(format!(
                "语音合成(TTS): 配置不完整（base_url={:?}, model={:?}）",
                t.base_url, t.model
            ))),
            Some(t) => {
                out.push(ConfigCheck::ok(format!(
                    "语音合成(TTS): {} @ {}（音色 {}）",
                    t.model, t.base_url, t.voice
                )));
                if t.api_key.trim().is_empty() {
                    out.push(ConfigCheck::warn(format!(
                        "TTS api_key 未配置（{ENV_AUDIO_TTS_KEY} 也未设置）"
                    )));
                }
            }
        }

        // 搜索：三态与语音同构（关闭 / 声明但不完整 / 就绪）。
        // 「声明了后端但没 key」是最常见的现场（先抄了配置模板没填 key）。
        if self.websearch.providers.is_empty() {
            out.push(ConfigCheck::ok("Web 搜索: 未配置（关闭，web_search 工具不注册）"));
        } else if !self.websearch.is_usable() {
            out.push(ConfigCheck::warn(format!(
                "Web 搜索: 声明了 {:?} 但没有任何 key，搜索不会启用",
                self.websearch.providers
            )));
        } else {
            out.push(ConfigCheck::ok(format!(
                "Web 搜索: 降级链 {}（超时 {}s）",
                self.websearch.providers.join(" → "),
                self.websearch.timeout_seconds
            )));
            // 逐后端报可用性：用户需要知道「排第二的那家其实没配」
            for raw in &self.websearch.providers {
                let (n_keys, ready) = match raw.trim().to_ascii_lowercase().as_str() {
                    "tavily" => (
                        self.websearch
                            .tavily
                            .keys
                            .iter()
                            .filter(|k| !k.trim().is_empty())
                            .count(),
                        self.websearch.tavily.is_ready(),
                    ),
                    "bocha" | "bochaai" => (
                        self.websearch
                            .bocha
                            .keys
                            .iter()
                            .filter(|k| !k.trim().is_empty())
                            .count(),
                        self.websearch.bocha.is_ready(),
                    ),
                    "brave" => (
                        self.websearch
                            .brave
                            .keys
                            .iter()
                            .filter(|k| !k.trim().is_empty())
                            .count(),
                        self.websearch.brave.is_ready(),
                    ),
                    "exa" => (
                        self.websearch
                            .exa
                            .keys
                            .iter()
                            .filter(|k| !k.trim().is_empty())
                            .count(),
                        self.websearch.exa.is_ready(),
                    ),
                    other => {
                        out.push(ConfigCheck::warn(format!(
                            "Web 搜索: 后端名 {other:?} 认不出来（会被跳过）"
                        )));
                        continue;
                    }
                };
                if ready {
                    out.push(ConfigCheck::ok(format!("  {raw}: {n_keys} 个 key（轮换）")));
                } else {
                    out.push(ConfigCheck::warn(format!(
                        "  {raw}: 未配置 key（该后端会被跳过，降级到下一家）"
                    )));
                }
            }
        }

        // 鉴权：没配 key 不是错误，但必须显眼（doctor 的输出就是给人扫的）。
        if self.server.api_keys.is_enabled() {
            out.push(ConfigCheck::ok(format!(
                "OpenAI 兼容鉴权: 已开启（{} 个 key）",
                self.server
                    .api_keys
                    .keys
                    .iter()
                    .filter(|k| !k.trim().is_empty())
                    .count()
            )));
        } else {
            out.push(ConfigCheck::warn(
                "OpenAI 兼容鉴权: 未配置（[server.api_keys] keys 为空，任何来源都可调用）",
            ));
        }

        out
    }
}

/// 相对路径按 `base` 展开；绝对路径原样返回。
fn absolutize(base: &Path, p: &Path) -> PathBuf {
    if p.is_absolute() {
        p.to_path_buf()
    } else {
        base.join(p)
    }
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    /// 环境变量是进程级全局状态，跑测试的线程是共享的 ——
    /// 任何会读环境变量的用例（`load` / `build`）都必须先拿这把锁，
    /// 否则别的用例临时设的 `JARVIS__LLM__MAX_TOKENS=abc` 会串进来。
    static ENV_LOCK: Mutex<()> = Mutex::new(());

    /// 取环境变量锁。`unwrap_or_else` 而不是 `unwrap`：
    /// 某个用例 panic 会把锁毒化，那不该连累后面所有用例。
    fn lock_env() -> std::sync::MutexGuard<'static, ()> {
        ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// 一个会自动回收的环境变量。
    ///
    /// 用 RAII 而不是「用例末尾手动 remove_var」：后者一旦断言失败就漏掉，
    /// 残留值会污染同进程的其它用例（这正是第一版出现过的假失败）。
    struct EnvVar {
        name: &'static str,
    }

    impl EnvVar {
        fn set(name: &'static str, value: &str) -> Self {
            std::env::set_var(name, value);
            Self { name }
        }
    }

    impl Drop for EnvVar {
        fn drop(&mut self) {
            std::env::remove_var(self.name);
        }
    }

    fn temp_dir(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "jarvis-cfg-{tag}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        std::fs::create_dir_all(&dir).expect("建临时目录");
        dir
    }

    #[test]
    fn defaults_are_sane() {
        let c = AppConfig::default();
        assert!(c.validate().is_ok());
        assert_eq!(c.llm.model, "sensenova-6.8-flash-lite");
        assert_eq!(c.llm.timeout_seconds, 120);
        assert_eq!(c.llm.max_retries, 2);
        assert_eq!(c.llm.max_tokens, 4096);
        assert_eq!(c.embedding.batch_size, 32);
        assert_eq!(c.embedding.model, "nvidia/nemotron-3.5-embed-8b");
        assert_eq!(c.memory.top_k, 8);
        assert_eq!(c.memory.half_life_hours, 168.0);
        assert_eq!(c.exec.max_concurrent, 4);
        assert_eq!(c.logging.level, "info");
        assert!(c.exec.allowed_commands.is_empty());
        // 凭据默认空 —— 缺省配置下必须能被 require 检查出来
        assert!(!c.has_llm_key());
        assert!(!c.has_embedding_key());
        // 鉴权默认关：这是刻意的内网形态，启动时靠 WARNING 提醒
        assert!(!c.server.api_keys.is_enabled());
        assert!(c.server.api_keys.keys.is_empty());
    }

    // -----------------------------------------------------------------------
    // OpenAI 兼容层配置（[server]）
    // -----------------------------------------------------------------------

    #[test]
    fn server_api_keys_parse_from_toml() {
        let text = r#"
[server.api_keys]
keys = ["sk-a", "  sk-b  ", ""]
"#;
        let c = from_toml_str(text).expect("应能解析");
        assert!(c.server.api_keys.is_enabled());
        assert_eq!(c.server.api_keys.keys.len(), 3, "解析层不该替用户裁字段");
        // 但「有没有有效 key」要看 trim 后的结果
        assert_eq!(
            c.server
                .api_keys
                .keys
                .iter()
                .filter(|k| !k.trim().is_empty())
                .count(),
            2
        );
    }

    #[test]
    fn empty_key_list_means_no_auth() {
        // 空数组与「整节不写」等价：都表示不鉴权
        let c = from_toml_str("[server.api_keys]\nkeys = []\n").expect("应能解析");
        assert!(!c.server.api_keys.is_enabled());

        // 全空白项也算没配 —— 否则一个手滑的空串会变成「只接受空串的鉴权」
        let c = from_toml_str("[server.api_keys]\nkeys = [\"\", \"   \"]\n").expect("应能解析");
        assert!(!c.server.api_keys.is_enabled());
    }

    // -----------------------------------------------------------------------
    // [server] ingress：入口插件化
    // -----------------------------------------------------------------------

    #[test]
    fn server_ingress_defaults_to_http_only() {
        // 向后兼容的硬指标：不写 ingress 时只起 http，
        // 与改造前 `jarvis serve` 的行为逐字一致。
        let c = AppConfig::default();
        assert_eq!(c.server.ingress, vec!["http".to_string()]);
        assert_eq!(c.server.ingress_names(), vec!["http".to_string()]);
        // bind 缺省是空串 = 「用命令行的 --bind」。
        assert_eq!(c.server.bind, "");
        assert_eq!(c.server.bind_or("127.0.0.1:8787"), "127.0.0.1:8787");
    }

    #[test]
    fn server_ingress_parses_from_toml() {
        let c = from_toml_str("[server]\ningress = [\"http\", \"repl\"]\nbind = \"0.0.0.0:9000\"\n")
            .expect("应能解析");
        assert_eq!(c.server.ingress_names(), vec!["http", "repl"]);
        assert_eq!(c.server.bind_or("127.0.0.1:8787"), "0.0.0.0:9000");
    }

    #[test]
    fn server_ingress_is_normalized_and_deduped() {
        // 大小写 / 中划线 / 空白 / 重复都要归一：手写配置的常见形态。
        let c = from_toml_str(
            "[server]\ningress = [\"HTTP\", \" repl \", \"http\", \"\", \"UNIX-SOCKET\"]\n",
        )
        .expect("应能解析");
        assert_eq!(
            c.server.ingress_names(),
            vec!["http", "repl", "unix_socket"],
            "归一后仍保留未知名字（报错留给启动期，配置层不替用户裁）"
        );
    }

    #[test]
    fn server_ingress_empty_falls_back_to_http() {
        // 空列表回落到 http 而不是「什么都不起」：
        // 一个不监听任何入口的 serve 进程会立刻退出，用户只看到「服务没起来」。
        let c = from_toml_str("[server]\ningress = []\n").expect("应能解析");
        assert_eq!(c.server.ingress_names(), vec!["http".to_string()]);
    }

    #[test]
    fn server_bind_blank_means_use_flag() {
        let c = from_toml_str("[server]\nbind = \"   \"\n").expect("应能解析");
        assert_eq!(c.server.bind_or("127.0.0.1:8787"), "127.0.0.1:8787");
    }

    #[test]
    fn doctor_reports_auth_state() {
        let c = AppConfig::default();
        assert!(c
            .checks()
            .iter()
            .any(|k| k.level == CheckLevel::Warn && k.message.contains("OpenAI 兼容鉴权: 未配置")));

        let mut c = AppConfig::default();
        c.server.api_keys.keys = vec!["sk-x".to_string()];
        assert!(c
            .checks()
            .iter()
            .any(|k| k.level == CheckLevel::Ok && k.message.contains("已开启（1 个 key）")));
    }

    #[test]
    fn empty_file_yields_defaults() {
        let c = from_toml_str("").expect("空文件应等于默认配置");
        assert_eq!(c.llm.model, AppConfig::default().llm.model);
        assert_eq!(c.memory.top_k, 8);
    }

    #[test]
    fn partial_file_only_overrides_given_fields() {
        let text = r#"
[llm]
model = "my-model"

[memory]
top_k = 3
"#;
        let c = from_toml_str(text).expect("部分覆盖应可解析");
        assert_eq!(c.llm.model, "my-model");
        // 没写的走默认
        assert_eq!(c.llm.timeout_seconds, 120);
        assert_eq!(c.llm.base_url, "http://127.0.0.1:3000/v1");
        assert_eq!(c.memory.top_k, 3);
        assert_eq!(c.memory.half_life_hours, 168.0);
        assert_eq!(c.exec.timeout_seconds, 1800);
    }

    #[test]
    fn full_file_parses_every_section() {
        let text = r#"
[llm]
base_url = "http://api.example.com:3000/v1"
api_key = "sk-from-file"
model = "sensenova-6.8-flash-lite"
timeout_seconds = 90
max_retries = 3
temperature = 0.3
max_tokens = 2048

[embedding]
base_url = "http://api.example.com:3000/v1"
api_key = "sk-embed"
model = "nvidia/nemotron-3.5-embed-8b"
batch_size = 16
timeout_seconds = 45

[memory]
db_path = "data/mem.db"
index_path = "data/vec.bin"
top_k = 5
half_life_hours = 24.0

[persona]
db_path = "data/persona.db"
default_persona_id = "core"

[exec]
timeout_seconds = 600
max_concurrent = 2
allowed_commands = ["git", "cargo"]

[logging]
level = "debug"
"#;
        let c = from_toml_str(text).expect("完整配置应可解析");
        assert_eq!(c.llm.base_url, "http://api.example.com:3000/v1");
        assert_eq!(c.llm.api_key, "sk-from-file");
        assert_eq!(c.llm.timeout_seconds, 90);
        assert_eq!(c.llm.max_retries, 3);
        assert!((c.llm.temperature - 0.3).abs() < 1e-6);
        assert_eq!(c.llm.max_tokens, 2048);
        assert_eq!(c.embedding.api_key, "sk-embed");
        assert_eq!(c.embedding.batch_size, 16);
        assert_eq!(c.memory.db_path, PathBuf::from("data/mem.db"));
        assert_eq!(c.memory.index_path, PathBuf::from("data/vec.bin"));
        assert_eq!(c.memory.top_k, 5);
        assert_eq!(c.persona.default_persona_id, "core");
        assert_eq!(c.exec.allowed_commands, vec!["git", "cargo"]);
        assert_eq!(c.logging.level, "debug");
    }

    #[test]
    fn relative_paths_resolve_against_config_dir() {
        let _lock = lock_env();
        let dir = temp_dir("relpath");
        let cfg_path = dir.join("jarvis.toml");
        std::fs::write(
            &cfg_path,
            r#"
[memory]
db_path = "data/memory.db"
index_path = "data/vectors.bin"

[persona]
db_path = "data/persona.db"
"#,
        )
        .expect("写临时配置");

        let c = load(Some(&cfg_path)).expect("加载应成功");
        assert_eq!(c.memory.db_path, dir.join("data").join("memory.db"));
        assert_eq!(c.memory.index_path, dir.join("data").join("vectors.bin"));
        assert_eq!(c.persona.db_path, dir.join("data").join("persona.db"));
        // 绝对路径不该被再次拼接
        assert!(c.memory.db_path.is_absolute());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn absolute_paths_stay_untouched() {
        let _lock = lock_env();
        let dir = temp_dir("abs");
        let abs = dir.join("elsewhere.db");
        let cfg_path = dir.join("jarvis.toml");
        std::fs::write(
            &cfg_path,
            format!("[memory]\ndb_path = {}\n", toml::Value::String(abs.display().to_string())),
        )
        .expect("写临时配置");

        let c = load(Some(&cfg_path)).expect("加载应成功");
        assert_eq!(c.memory.db_path, abs);

        // resolve_paths 幂等
        let mut again = c.clone();
        again.resolve_paths(Path::new("D:/somewhere/else"));
        assert_eq!(again.memory.db_path, abs);

        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------
    // 知识库配置节（`[knowledge]`）
    // -----------------------------------------------------------------

    #[test]
    fn knowledge_is_disabled_by_default() {
        // 向后兼容基石：没有 `[knowledge]` 节时什么都不开。
        let c = AppConfig::default();
        assert!(!c.knowledge.enabled, "缺省必须关闭");
        assert_eq!(c.knowledge.chunk_target, 600);
        assert_eq!(c.knowledge.chunk_overlap, 80);
        assert_eq!(c.knowledge.top_k, 5);
        assert!(c.knowledge.db_path.is_empty(), "空串 = data_dir 下的默认位置");
    }

    #[test]
    fn knowledge_section_parses_from_toml() {
        let c = from_toml_str(
            "[knowledge]\nenabled = true\nchunk_target = 400\nchunk_overlap = 50\ntop_k = 8\n",
        )
        .expect("应可解析");
        assert!(c.knowledge.enabled);
        assert_eq!(c.knowledge.chunk_target, 400);
        assert_eq!(c.knowledge.chunk_overlap, 50);
        assert_eq!(c.knowledge.top_k, 8);
    }

    #[test]
    fn knowledge_zero_values_fall_back_to_defaults() {
        // 用户删掉几行或写 0 —— `chunking()` 会归一化，不该切出零长块。
        //
        // 注意 `top_k = 0` 是**校验拦截**的（见下一条测试），
        // 这里只验分块参数：它们是「0 = 用默认」的口径。
        let mut c = AppConfig::default();
        c.knowledge.enabled = true;
        c.knowledge.chunk_target = 0;
        c.knowledge.chunk_overlap = 0;
        assert_eq!(c.knowledge.chunking(), (600, 80));
        assert_eq!(c.knowledge.top_k_or_default(), 5, "默认 top_k 是 5");
        c.validate().expect("归一化后应通过校验");
    }

    #[test]
    fn knowledge_top_k_zero_is_rejected_when_enabled() {
        // top_k 与分块参数不同：0 条检索没有合理语义，
        // 沉默地变成 1 会让用户以为「配错了也没关系」。
        let e = from_toml_str("[knowledge]\nenabled = true\ntop_k = 0\n")
            .expect_err("启用时 top_k = 0 必须被拒");
        assert!(e.to_string().contains("top_k"), "{e}");
    }

    #[test]
    fn knowledge_overlap_must_be_less_than_target() {
        // 重叠 >= 目标会让切分原地打转（每次前进 0 个字符）。
        // `from_toml_str` 内部走 `validate()`，所以这里应当解析失败。
        let e = from_toml_str("[knowledge]\nenabled = true\nchunk_target = 100\nchunk_overlap = 100\n")
            .expect_err("重叠必须小于目标");
        let msg = e.to_string();
        assert!(msg.contains("chunk_overlap"), "{msg}");
        assert!(msg.contains("chunk_target"), "{msg}");
    }

    #[test]
    fn knowledge_disabled_skips_validation() {
        // 关闭时留一排 0 / 越界值都是合法的 ——
        // 用户从 example 里删掉 `enabled` 那行不该让进程起不来。
        let c = from_toml_str("[knowledge]\nenabled = false\nchunk_overlap = 99999\ntop_k = 0\n")
            .expect("未启用时不校验");
        assert!(!c.knowledge.enabled);
    }

    #[test]
    fn knowledge_empty_db_path_stays_empty_through_resolve() {
        // 关键：`resolve_paths` 不能把空串展开成 base 目录 ——
        // 那会让「空 = data_dir 默认」这条语义失效。
        let mut c = AppConfig::default();
        assert!(c.knowledge.db_path.is_empty());
        c.resolve_paths(Path::new("D:/cfgdir"));
        assert!(
            c.knowledge.db_path.is_empty(),
            "空 db_path 必须保持空（否则「默认位置」语义失效）: {:?}",
            c.knowledge.db_path
        );
    }

    #[test]
    fn knowledge_relative_db_path_is_joined_to_base() {
        let mut c = from_toml_str("[knowledge]\nenabled = true\ndb_path = \"kb/k.db\"\n")
            .expect("应可解析");
        c.resolve_paths(Path::new("D:/cfgdir"));
        // 不用 `is_absolute()`：Windows 盘符路径在 Linux 上不算绝对。
        // 断言「以 base 开头」才是这条转换真正要保证的事。
        assert!(
            c.knowledge.db_path.starts_with("D:/cfgdir"),
            "相对路径应被拼到 base 上: {:?}",
            c.knowledge.db_path
        );
        assert!(c.knowledge.db_path.ends_with("k.db"));
    }

    #[test]
    fn explicit_missing_file_is_an_error() {        let _lock = lock_env();
        let dir = temp_dir("missing");
        let p = dir.join("nope.toml");
        let err = load(Some(&p)).expect_err("--config 指到不存在的文件必须报错");
        assert!(err.to_string().contains("读取配置文件失败"), "{err}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn default_config_path_is_not_an_error() {
        let _lock = lock_env();
        // 当前目录有 jarvis.toml 也没关系：两种情况都只要求「能加载出合法配置」。
        let c = load(None).expect("无文件时应回落到默认配置");
        assert!(!c.llm.model.is_empty());
        assert!(c.validate().is_ok());
    }

    #[test]
    fn dedicated_env_overrides_file_key() {
        let _lock = lock_env();
        let _llm = EnvVar::set(ENV_LLM_KEY, "sk-from-env");
        let _embed = EnvVar::set(ENV_EMBED_KEY, "  sk-embed-env  ");

        let c = build("[llm]\napi_key = \"sk-from-file\"\n", true).expect("加载应成功");
        assert_eq!(c.llm.api_key, "sk-from-env", "专用环境变量优先级最高");
        assert_eq!(c.embedding.api_key, "sk-embed-env", "两端空白应被裁掉");
        assert!(c.has_llm_key());
    }

    #[test]
    fn file_key_survives_without_env() {
        let _lock = lock_env();
        // 显式确保两个凭据变量都不在，避免宿主环境干扰
        std::env::remove_var(ENV_LLM_KEY);
        std::env::remove_var(ENV_EMBED_KEY);

        let c = build("[llm]\napi_key = \"sk-from-file\"\n", true).expect("加载应成功");
        assert_eq!(c.llm.api_key, "sk-from-file");
        assert!(c.has_llm_key());
        assert!(!c.has_embedding_key(), "文件没写、环境也没有 → 空");
    }

    #[test]
    fn generic_env_overrides_by_type() {
        let _lock = lock_env();
        let _a = EnvVar::set("JARVIS__LLM__MODEL", "env-model");
        let _b = EnvVar::set("JARVIS__LLM__TEMPERATURE", "0.15");
        let _c = EnvVar::set("JARVIS__LLM__MAX_TOKENS", "777");
        let _d = EnvVar::set("JARVIS__MEMORY__TOP_K", "3");
        let _e = EnvVar::set("JARVIS__LOGGING__LEVEL", "debug");
        let _f = EnvVar::set("JARVIS__EXEC__ALLOWED_COMMANDS", "git, cargo ,");

        let c = build("", true).expect("环境变量覆盖应可解析");
        assert_eq!(c.llm.model, "env-model");
        assert!((c.llm.temperature - 0.15).abs() < 1e-6);
        assert_eq!(c.llm.max_tokens, 777);
        assert_eq!(c.memory.top_k, 3);
        assert_eq!(c.logging.level, "debug");
        assert_eq!(c.exec.allowed_commands, vec!["git", "cargo"]);
    }

    #[test]
    fn bad_env_value_is_reported_with_name() {
        let _lock = lock_env();
        let _v = EnvVar::set("JARVIS__LLM__MAX_TOKENS", "abc");
        let err = build("", true).expect_err("非整数必须报错");
        let msg = format!("{err:#}");
        assert!(msg.contains("JARVIS__LLM__MAX_TOKENS"), "{msg}");
    }

    #[test]
    fn from_toml_str_ignores_env() {
        // 纯解析入口不读环境变量：同一份文本必须永远得到同一个结果
        let _lock = lock_env();
        let _v = EnvVar::set(ENV_LLM_KEY, "sk-should-be-ignored");
        let c = from_toml_str("").expect("解析应成功");
        assert_eq!(c.llm.api_key, "");
    }

    #[test]
    fn invalid_toml_is_an_error() {
        let err = from_toml_str("[llm\nmodel = ").expect_err("语法错误必须报错");
        assert!(format!("{err:#}").contains("TOML"), "{err:#}");
    }

    #[test]
    fn unknown_key_only_warns() {
        // 拼错的键走告警而不是报错：老配置里残留一个废弃字段不该拦住启动
        let c = from_toml_str("[llm]\nmodle = \"typo\"\n").expect("未知键不应阻断解析");
        assert_eq!(c.llm.model, "sensenova-6.8-flash-lite");
    }

    #[test]
    fn rejects_zero_and_out_of_range() {
        assert!(from_toml_str("[llm]\ntimeout_seconds = 0\n").is_err());
        assert!(from_toml_str("[llm]\nmax_tokens = 0\n").is_err());
        assert!(from_toml_str("[llm]\ntemperature = 5.0\n").is_err());
        assert!(from_toml_str("[embedding]\nbatch_size = 0\n").is_err());
        assert!(from_toml_str("[memory]\ntop_k = 0\n").is_err());
        assert!(from_toml_str("[memory]\nhalf_life_hours = 0.0\n").is_err());
        assert!(from_toml_str("[exec]\nmax_concurrent = 0\n").is_err());
        assert!(from_toml_str("[logging]\nlevel = \"chatty\"\n").is_err());
    }

    #[test]
    fn rejects_empty_required_strings() {
        assert!(from_toml_str("[llm]\nbase_url = \"\"\n").is_err());
        assert!(from_toml_str("[llm]\nmodel = \"\"\n").is_err());
        assert!(from_toml_str("[embedding]\nmodel = \"\"\n").is_err());
        assert!(from_toml_str("[persona]\ndb_path = \"\"\n").is_err());
    }

    #[test]
    fn env_filter_style_log_level_is_accepted() {
        let c = from_toml_str("[logging]\nlevel = \"jarvis=debug,warn\"\n").expect("EnvFilter 写法应被接受");
        assert_eq!(c.logging.level, "jarvis=debug,warn");
    }

    #[test]
    fn credential_gate_explains_how_to_fix() {
        let c = AppConfig::default();
        let err = c.require_llm_credentials().expect_err("空凭据必须被拦");
        let msg = format!("{err:#}");
        assert!(msg.contains("JARVIS_LLM_KEY"), "错误里要给出环境变量名: {msg}");
        assert!(msg.contains("api_key"), "错误里要给出字段名: {msg}");

        let err = c.require_embedding_credentials().expect_err("空凭据必须被拦");
        assert!(format!("{err:#}").contains("JARVIS_EMBED_KEY"));

        let mut ok = AppConfig::default();
        ok.llm.api_key = "sk-x".into();
        ok.embedding.api_key = "sk-y".into();
        assert!(ok.require_llm_credentials().is_ok());
        assert!(ok.require_embedding_credentials().is_ok());
    }

    #[test]
    fn checks_report_missing_keys_as_warn() {
        let c = AppConfig::default();
        let checks = c.checks();
        assert!(checks.iter().any(|k| k.level == CheckLevel::Warn
            && k.message.contains("LLM api_key 未配置")));
        assert!(checks.iter().any(|k| k.level == CheckLevel::Warn
            && k.message.contains("嵌入 api_key 未配置")));
        // LLM / 嵌入 两行必须是 OK，doctor 期望的输出形态
        assert!(checks
            .iter()
            .any(|k| k.level == CheckLevel::Ok && k.message.starts_with("LLM: ")));
        assert!(checks
            .iter()
            .any(|k| k.level == CheckLevel::Ok && k.message.starts_with("嵌入: ")));
        // 渲染格式固定
        assert!(checks[0].render().starts_with("  [OK] "));
    }

    #[test]
    fn resolve_config_path_prefers_explicit() {
        let dir = temp_dir("pick");
        let p = dir.join("custom.toml");
        assert_eq!(
            resolve_config_path(Some(&p)),
            Some(p.clone()),
            "--config 给出的路径原样返回（存在与否都交给 load 判定）"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // 跨平台路径解析
    // -----------------------------------------------------------------------

    #[test]
    fn data_dir_follows_platform_convention() {
        // 未设 XDG/LOCALAPPDATA 时不该返回固定的 ./jarvis-data，
        // 但也不该返回空。这里只验「有值且是绝对路径或明确的兜底」。
        let d = default_data_dir();
        assert!(!d.as_os_str().is_empty(), "默认数据目录不该为空");

        #[cfg(windows)]
        {
            // Windows 上应该优先用 %LOCALAPPDATA%
            if std::env::var("LOCALAPPDATA").is_ok() {
                assert!(
                    d.to_string_lossy().to_lowercase().contains("jarvis"),
                    "路径应含 jarvis: {}",
                    d.display()
                );
            }
        }

        #[cfg(not(windows))]
        {
            // Unix 上应该遵循 XDG 或 ~/.local/share
            if std::env::var("HOME").is_ok() {
                let s = d.to_string_lossy();
                assert!(
                    s.contains(".local/share") || s.contains("jarvis"),
                    "Linux 默认应走 XDG 或 ~/.local/share: {s}"
                );
            }
        }
    }

    #[test]
    fn xdg_config_home_is_honored() {
        // Linux 上 XDG_CONFIG_HOME 必须优先于 /etc/jarvis。
        // 这是发行版打包时的标准约定，不遵循会让用户困惑。
        let _g = lock_env();
        let dir = std::env::temp_dir().join(format!("nx-xdg-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(dir.join("jarvis")).unwrap();
        let cfg_path = dir.join("jarvis").join(DEFAULT_CONFIG_FILE);
        std::fs::write(&cfg_path, "").unwrap();

        let _env = EnvVar::set("XDG_CONFIG_HOME", dir.to_str().unwrap());
        // 清掉可能存在的 JARVIS_CONFIG，否则它会抢先
        let _env2 = EnvVar::set("JARVIS_CONFIG", "");

        let resolved = resolve_config_path(None);
        assert_eq!(
            resolved.as_deref(),
            Some(cfg_path.as_path()),
            "XDG_CONFIG_HOME 应优先: 实际 {resolved:?}"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn JARVIS_config_env_overrides_platform_paths() {
        // JARVIS_CONFIG 优先级高于平台标准位置。
        let _g = lock_env();
        let dir = std::env::temp_dir().join(format!("nx-env-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let cfg_path = dir.join("custom.toml");
        std::fs::write(&cfg_path, "[llm]\nmodel = \"env-test\"\n").unwrap();

        let _env = EnvVar::set("JARVIS_CONFIG", cfg_path.to_str().unwrap());

        let resolved = resolve_config_path(None);
        assert_eq!(
            resolved.as_deref(),
            Some(cfg_path.as_path()),
            "JARVIS_CONFIG 应优先: 实际 {resolved:?}"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn explicit_config_beats_everything() {
        // --config 必须最高优先级，即使 JARVIS_CONFIG 也设了。
        let _g = lock_env();
        let _env = EnvVar::set("JARVIS_CONFIG", "/some/other/path.toml");
        let explicit = PathBuf::from("/explicit/path.toml");
        assert_eq!(
            resolve_config_path(Some(&explicit)),
            Some(explicit),
            "--config 应压过环境变量"
        );
    }

    // -----------------------------------------------------------------------
    // 语音配置节
    // -----------------------------------------------------------------------

    #[test]
    fn audio_is_off_by_default() {
        // 语音是可选能力：默认必须整体关闭，且不能影响别的功能
        let c = AppConfig::default();
        assert!(c.audio.stt.is_none());
        assert!(c.audio.tts.is_none());
        assert!(!c.audio.has_stt());
        assert!(!c.audio.has_tts());
        assert!(c.validate().is_ok());

        let client = c.audio.to_audio_client();
        assert!(!client.has_stt());
        assert!(!client.has_tts());
    }

    #[test]
    fn audio_sections_parse_from_toml() {
        let text = r#"
[audio.stt]
base_url = "http://api.example.com:3000/v1"
api_key = "sk-stt"
model = "whisper-1"
language = "zh"

[audio.tts]
base_url = "http://api.example.com:3000/v1"
api_key = "sk-tts"
model = "sambert-zhide-v1"
voice = "zhide"
"#;
        let c = from_toml_str(text).expect("语音配置应可解析");
        let s = c.audio.stt.as_ref().expect("stt 应存在");
        assert_eq!(s.base_url, "http://api.example.com:3000/v1");
        assert_eq!(s.api_key, "sk-stt");
        assert_eq!(s.model, "whisper-1");
        assert_eq!(s.language.as_deref(), Some("zh"));
        assert!(s.is_complete());

        let t = c.audio.tts.as_ref().expect("tts 应存在");
        assert_eq!(t.model, "sambert-zhide-v1");
        assert_eq!(t.voice, "zhide");
        assert!(t.is_complete());

        assert!(c.audio.has_stt());
        assert!(c.audio.has_tts());
    }

    #[test]
    fn only_stt_configured_leaves_tts_off() {
        // 「只听不说」是常见形态，不该被配置校验拦住
        let text = r#"
[audio.stt]
base_url = "http://h:3000/v1"
model = "whisper-1"
"#;
        let c = from_toml_str(text).expect("只配 STT 应合法");
        assert!(c.audio.has_stt());
        assert!(!c.audio.has_tts());
        assert!(c.validate().is_ok());

        let client = c.audio.to_audio_client();
        assert!(client.has_stt());
        assert!(!client.has_tts());
    }

    #[test]
    fn only_tts_configured_leaves_stt_off() {
        let text = r#"
[audio.tts]
base_url = "http://h:3000/v1"
model = "sambert-zhide-v1"
"#;
        let c = from_toml_str(text).expect("只配 TTS 应合法");
        assert!(!c.audio.has_stt());
        assert!(c.audio.has_tts());
        assert!(c.validate().is_ok());
    }

    #[test]
    fn audio_rejects_empty_base_url_or_model() {
        // 写了这一节就必须写对：空 base_url 会让每次调用都变成 Http 错误
        assert!(from_toml_str("[audio.stt]\nbase_url = \"\"\nmodel = \"w\"\n").is_err());
        assert!(from_toml_str("[audio.stt]\nbase_url = \"http://h/v1\"\nmodel = \"\"\n").is_err());
        assert!(from_toml_str("[audio.tts]\nbase_url = \"\"\nmodel = \"m\"\n").is_err());
        assert!(from_toml_str("[audio.tts]\nbase_url = \"http://h/v1\"\nmodel = \"\"\n").is_err());
    }

    #[test]
    fn audio_unknown_subkey_warns_but_parses() {
        // [audio] 下的拼错子键不该误报成「未知配置项 audio.stt」，
        // 也不该阻断解析 —— 只对真正的拼写错误告警
        let c = from_toml_str("[audio]\nsttt = 1\n").expect("未知子节不应阻断");
        assert!(c.audio.stt.is_none());

        let c = from_toml_str("[audio.stt]\nbase_url = \"http://h/v1\"\nmodel = \"w\"\n")
            .expect("正常配置不该被误报");
        assert!(c.audio.has_stt());
    }

    #[test]
    fn audio_env_overrides_with_dedicated_prefix() {
        let _lock = lock_env();
        let _a = EnvVar::set("JARVIS_AUDIO__STT__BASE_URL", "http://env-stt:3000/v1");
        let _b = EnvVar::set("JARVIS_AUDIO__STT__MODEL", "env-whisper");
        let _c = EnvVar::set("JARVIS_AUDIO__STT__LANGUAGE", "ja");
        let _d = EnvVar::set("JARVIS_AUDIO__TTS__MODEL", "env-tts-model");

        let c = build("", true).expect("环境变量应能建出语音节");
        let s = c.audio.stt.as_ref().expect("STT 节应由环境变量补出来");
        assert_eq!(s.base_url, "http://env-stt:3000/v1");
        assert_eq!(s.model, "env-whisper");
        assert_eq!(s.language.as_deref(), Some("ja"));
        // 没覆盖的字段走默认值（voice / api_key）
        assert_eq!(s.api_key, "");
        let t = c.audio.tts.as_ref().expect("TTS 节应由环境变量补出来");
        assert_eq!(t.model, "env-tts-model");
        assert_eq!(t.voice, "zhide", "未覆盖的字段保留默认值");
    }

    #[test]
    fn audio_env_overrides_with_generic_prefix() {
        // 通用前缀 JARVIS__AUDIO__STT__* 也要能用（部署脚本的老写法）
        let _lock = lock_env();
        let _a = EnvVar::set("JARVIS__AUDIO__STT__MODEL", "generic-whisper");
        let _b = EnvVar::set("JARVIS__AUDIO__TTS__VOICE", "generic-voice");

        let c = build("", true).expect("通用前缀也应生效");
        assert_eq!(
            c.audio.stt.as_ref().map(|s| s.model.as_str()),
            Some("generic-whisper")
        );
        assert_eq!(
            c.audio.tts.as_ref().map(|t| t.voice.as_str()),
            Some("generic-voice")
        );
    }

    #[test]
    fn audio_dedicated_prefix_beats_generic() {
        let _lock = lock_env();
        let _g = EnvVar::set("JARVIS__AUDIO__STT__MODEL", "generic");
        let _d = EnvVar::set("JARVIS_AUDIO__STT__MODEL", "dedicated");

        let c = build("", true).expect("应可解析");
        assert_eq!(
            c.audio.stt.as_ref().map(|s| s.model.as_str()),
            Some("dedicated"),
            "专用前缀应压过通用前缀"
        );
    }

    #[test]
    fn audio_dedicated_key_env_overrides_file() {
        let _lock = lock_env();
        let _a = EnvVar::set(ENV_AUDIO_STT_KEY, "  sk-env-stt  ");
        let _b = EnvVar::set(ENV_AUDIO_TTS_KEY, "sk-env-tts");

        let c = build(
            "[audio.stt]\nbase_url = \"http://h/v1\"\nmodel = \"w\"\napi_key = \"sk-file\"\n\
             [audio.tts]\nbase_url = \"http://h/v1\"\nmodel = \"m\"\napi_key = \"sk-file\"\n",
            true,
        )
        .expect("应可解析");
        assert_eq!(
            c.audio.stt.as_ref().map(|s| s.api_key.as_str()),
            Some("sk-env-stt"),
            "专用凭据变量优先级最高，且应裁掉两端空白"
        );
        assert_eq!(c.audio.tts.as_ref().map(|t| t.api_key.as_str()), Some("sk-env-tts"));
    }

    #[test]
    fn audio_key_env_without_section_has_no_effect() {
        // 只给了 key 但没有任何 base_url/model → 不该凭空造出一个坏配置
        let _lock = lock_env();
        let _a = EnvVar::set(ENV_AUDIO_STT_KEY, "sk-orphan");

        let c = build("", true).expect("应可解析");
        assert!(c.audio.stt.is_none(), "孤立的 key 不该建出 STT 节");
        assert!(!c.audio.has_stt());
    }

    #[test]
    fn audio_survives_serialization_roundtrip() {
        // to_audio_client 依赖 Default 能序列化成 TOML（None 字段必须被跳过），
        // 这里直接验一遍默认值序列化不炸
        let text = toml::to_string(&AppConfig::default()).expect("默认配置应可序列化");
        assert!(text.contains("[logging]"), "其他节应照常输出");
        // 语音没配时不该写出 [audio.stt]
        assert!(!text.contains("[audio.stt]"), "未配置的方向不该出现: {text}");
    }

    #[test]
    fn audio_client_reflects_config() {
        let text = r#"
[audio.stt]
base_url = "http://api.example.com:3000/v1"
api_key = "sk-x"
model = "whisper-1"
language = "zh"

[audio.tts]
base_url = "http://api.example.com:3000/v1"
api_key = "sk-x"
model = "sambert-zhide-v1"
voice = "zhide"
"#;
        let c = from_toml_str(text).unwrap();
        let client = c.audio.to_audio_client();
        assert!(client.has_stt());
        assert!(client.has_tts());
        let s = client.stt_config().expect("应带出 STT 配置");
        assert_eq!(s.model, "whisper-1");
        assert_eq!(s.default_language.as_deref(), Some("zh"));
        let t = client.tts_config().expect("应带出 TTS 配置");
        assert_eq!(t.default_voice, "zhide");
    }

    #[test]
    fn audio_checks_report_three_states() {
        // 关闭
        let off = AppConfig::default();
        let checks = off.checks();
        assert!(checks
            .iter()
            .any(|k| k.message.contains("语音识别(STT): 未配置")));
        assert!(checks
            .iter()
            .any(|k| k.message.contains("语音合成(TTS): 未配置")));

        // 配了一半（缺 key）→ WARN，但不阻断
        let half = from_toml_str(
            "[audio.stt]\nbase_url = \"http://h/v1\"\nmodel = \"whisper-1\"\n",
        )
        .unwrap();
        let checks = half.checks();
        assert!(checks
            .iter()
            .any(|k| k.level == CheckLevel::Warn && k.message.contains("STT api_key 未配置")));
        assert!(checks
            .iter()
            .any(|k| k.level == CheckLevel::Ok && k.message.contains("语音识别(STT): 后端链")));

        // 完整
        let full = from_toml_str(
            "[audio.stt]\nbase_url = \"http://h/v1\"\nmodel = \"whisper-1\"\napi_key = \"k\"\n",
        )
        .unwrap();
        let checks = full.checks();
        assert!(!checks.iter().any(|k| k.message.contains("STT api_key 未配置")));
    }

    // -----------------------------------------------------------------------
    // 多后端 STT 配置
    // -----------------------------------------------------------------------

    #[test]
    fn stt_backends_list_parses_in_order() {
        let c = from_toml_str(
            r#"
[audio.stt]
backends = ["local", "openai"]

[audio.stt.openai]
base_url = "http://api.example.com:3000/v1"
model = "paraformer-v2"

[audio.stt.local]
command = "/usr/local/bin/whisper-cli"
model = "/models/ggml-large-v3.bin"
timeout_seconds = 120
args = ["-m", "{model}", "-f", "{input}", "-nt", "-otxt"]
"#,
        )
        .expect("双后端配置应合法");

        let s = c.audio.stt.as_ref().expect("stt 节应存在");
        assert_eq!(s.backends, vec!["local", "openai"]);
        assert_eq!(s.resolve_backends(), vec!["local", "openai"], "顺序即优先级");
        assert!(c.audio.has_stt());

        let local = s.local.as_ref().expect("local 子节应存在");
        assert_eq!(local.command, "/usr/local/bin/whisper-cli");
        assert_eq!(local.timeout_seconds, 120);
        assert_eq!(local.args.len(), 6);

        // openai 子节的模型是独立配置的，不能被扁平字段盖掉
        let (base, model) = s.openai_values();
        assert_eq!(model, "paraformer-v2");
        assert_eq!(base, "http://api.example.com:3000/v1");
    }

    #[test]
    fn stt_single_local_backend_needs_no_base_url() {
        // 只配本地后端：base_url 允许为空（它根本不用 HTTP）
        let c = from_toml_str(
            r#"
[audio.stt]
backends = ["local"]

[audio.stt.local]
command = "/usr/local/bin/whisper-cli"
"#,
        )
        .expect("只配本地后端应合法");
        let s = c.audio.stt.as_ref().unwrap();
        assert_eq!(s.resolve_backends(), vec!["local"]);
        assert!(c.audio.has_stt());
    }

    #[test]
    fn stt_local_only_without_backends_list_is_derived() {
        // 没写 backends 但配了 local 节 → 推导成 local（openai 没配就不在链上）
        let c = from_toml_str(
            "[audio.stt.local]\ncommand = \"/bin/whisper-cli\"\n",
        )
        .expect("应合法");
        let s = c.audio.stt.as_ref().unwrap();
        assert_eq!(s.resolve_backends(), vec!["local"]);
    }

    #[test]
    fn stt_both_sections_without_list_prefers_local() {
        let c = from_toml_str(
            r#"
[audio.stt]
base_url = "http://h/v1"
model = "whisper-1"

[audio.stt.local]
command = "/bin/whisper-cli"

[audio.stt.openai]
model = "paraformer-v2"
"#,
        )
        .expect("应合法");
        let s = c.audio.stt.as_ref().unwrap();
        assert_eq!(
            s.resolve_backends(),
            vec!["local", "openai"],
            "两个都配时本地优先，openai 兜底"
        );
        // openai 端点继承扁平字段
        let (base, _) = s.openai_values();
        assert_eq!(base, "http://h/v1");
    }

    #[test]
    fn stt_legacy_flat_config_is_a_single_openai_backend() {
        // 老写法必须继续工作 —— 655 个测试与现有部署都是这个形态
        let c = from_toml_str("[audio.stt]\nbase_url = \"http://h/v1\"\nmodel = \"whisper-1\"\n")
            .unwrap();
        let s = c.audio.stt.as_ref().unwrap();
        assert_eq!(s.resolve_backends(), vec!["openai"]);
    }

    #[test]
    fn stt_unknown_backend_names_are_dropped() {
        let c = from_toml_str(
            r#"
[audio.stt]
backends = ["mock", "locl", "openai"]
base_url = "http://h/v1"
model = "whisper-1"
"#,
        )
        .unwrap();
        assert_eq!(
            c.audio.stt.as_ref().unwrap().resolve_backends(),
            vec!["openai"],
            "拼错的后端名与 mock 都该被丢掉"
        );
    }

    #[test]
    fn stt_declared_backend_without_config_is_rejected() {
        // 写了 backends = ["local"] 却忘了 command：启动就该拦下
        let e = from_toml_str("[audio.stt]\nbackends = [\"local\"]\n").unwrap_err();
        let msg = format!("{e:#}");
        assert!(msg.contains("没有任何后端配置完整"), "{msg}");
    }

    #[test]
    fn stt_local_zero_timeout_is_rejected() {
        let e = from_toml_str(
            "[audio.stt.local]\ncommand = \"/bin/x\"\ntimeout_seconds = 0\n",
        )
        .unwrap_err();
        assert!(format!("{e:#}").contains("timeout_seconds"), "{e:#}");
    }

    #[test]
    fn stt_openai_section_without_endpoint_is_rejected() {
        let e = from_toml_str(
            "[audio.stt]\nbase_url = \"\"\nbackends = [\"openai\"]\n[audio.stt.openai]\nmodel = \"w\"\n",
        )
        .unwrap_err();
        assert!(format!("{e:#}").contains("base_url"), "{e:#}");
    }

    #[test]
    fn stt_build_router_reflects_backend_chain() {
        let c = from_toml_str(
            r#"
[audio.stt]
backends = ["local", "openai"]

[audio.stt.openai]
base_url = "http://h/v1"
model = "paraformer-v2"

[audio.stt.local]
command = "/bin/whisper-cli"
"#,
        )
        .unwrap();
        let router = c.audio.stt.as_ref().unwrap().build_router().expect("应能构造");
        assert_eq!(router.backend_names(), vec!["local", "openai"]);
        // 未配置任何后端时不该硬造一个空路由
        assert!(AppConfig::default().audio.stt.is_none());
    }

    #[test]
    fn stt_nested_env_overrides_work() {
        let _lock = lock_env();
        let _a = EnvVar::set("JARVIS_AUDIO__STT__BACKENDS", "local,openai");
        let _b = EnvVar::set("JARVIS_AUDIO__STT__LOCAL__COMMAND", "/opt/whisper-cli");
        let _c = EnvVar::set("JARVIS_AUDIO__STT__OPENAI__MODEL", "env-model");

        let c = build("", true).expect("应可解析");
        let s = c.audio.stt.as_ref().expect("STT 节应由环境变量建出来");
        assert_eq!(s.backends, vec!["local", "openai"]);
        assert_eq!(
            s.local.as_ref().map(|l| l.command.as_str()),
            Some("/opt/whisper-cli")
        );
        assert_eq!(
            s.openai.as_ref().map(|o| o.model.as_str()),
            Some("env-model")
        );
    }

    #[test]
    fn stt_unknown_subkey_warns_but_parses() {
        // 拼错的 command 不该阻断启动（只是那行被忽略），但要能被发现
        let c = from_toml_str(
            "[audio.stt.local]\ncomand = \"/bin/x\"\ncommand = \"/bin/y\"\n",
        )
        .expect("未知子键不该阻断");
        assert_eq!(
            c.audio.stt
                .as_ref()
                .and_then(|s| s.local.as_ref())
                .map(|l| l.command.as_str()),
            Some("/bin/y")
        );
    }

    // -----------------------------------------------------------------------
    // 模型探测（联网，起一个桩 HTTP）
    // -----------------------------------------------------------------------

    /// 只回一条固定 JSON 的最小 HTTP 桩。
    async fn stub_json(status: u16, body: &'static str) -> String {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("绑定端口");
        let addr = listener.local_addr().expect("取地址");
        tokio::spawn(async move {
            loop {
                let Ok((mut sock, _)) = listener.accept().await else {
                    return;
                };
                tokio::spawn(async move {
                    let mut buf = vec![0u8; 8192];
                    let _ = sock.read(&mut buf).await;
                    let resp = format!(
                        "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n\
                         Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = sock.write_all(resp.as_bytes()).await;
                    let _ = sock.shutdown().await;
                });
            }
        });
        format!("http://{addr}/v1")
    }

    #[tokio::test]
    async fn probe_reports_present_model() {
        let base = stub_json(200, r#"{"data":[{"id":"paraformer-v2"}]}"#).await;
        let c = from_toml_str(&format!(
            "[audio.stt]\nbase_url = \"{base}\"\nmodel = \"paraformer-v2\"\n"
        ))
        .expect("应合法");
        let checks = c.audio.probe_stt_models().await;
        assert_eq!(checks.len(), 1);
        assert_eq!(checks[0].level, CheckLevel::Ok, "{}", checks[0].message);
        assert!(checks[0].message.contains("在上游模型列表中"));
    }

    #[tokio::test]
    async fn probe_warns_when_model_absent_and_lists_available() {
        let base = stub_json(200, r#"{"data":[{"id":"whisper-1"}]}"#).await;
        let c = from_toml_str(&format!(
            "[audio.stt]\nbase_url = \"{base}\"\nmodel = \"no-such-model\"\n"
        ))
        .expect("应合法");
        let checks = c.audio.probe_stt_models().await;
        assert_eq!(checks.len(), 1);
        assert_eq!(checks[0].level, CheckLevel::Warn);
        assert!(checks[0].message.contains("上游没有 no-such-model"));
        assert!(checks[0].message.contains("whisper-1"), "应列出可用模型");
    }

    #[tokio::test]
    async fn probe_is_skipped_for_local_only_or_disabled() {
        // 只配本地后端 → 没有 openai 可探，不产生检查项
        let local = from_toml_str(
            "[audio.stt]\nbackends = [\"local\"]\n[audio.stt.local]\ncommand = \"/bin/x\"\n",
        )
        .expect("应合法");
        assert!(local.audio.probe_stt_models().await.is_empty());

        // 整块关闭 → 同样什么都不探
        assert!(AppConfig::default().audio.probe_stt_models().await.is_empty());
    }

    // -----------------------------------------------------------------------
    // 配置生效性自检
    //
    // 这一组用例守的是本次修复的核心不变量：**doctor 报的必须是生效值**。
    // 因此每个用例都成对断言：
    //   (a) 配置值与生效值一致时标 OK；
    //   (b) 两者不一致时必须标 WARN 并同时报出两个数
    //       —— 只说「不一致」而不给数，用户仍然不知道该改哪头。
    // -----------------------------------------------------------------------

    /// 造一份「所有值都已生效」的实测事实，供各用例按需改一项。
    fn facts_all_applied(cfg: &AppConfig) -> AppliedFacts {
        AppliedFacts {
            source: Some(FactsSource::Assembled),
            recall_limit: Some(cfg.memory.top_k),
            recall_half_life_hours: Some(cfg.memory.half_life_hours),
            recall_backend: Some("keyword".to_string()),
            vector_enabled: false,
            index_probe: Some(IndexProbe::Missing),
            vector_blocked_by: "索引文件不存在，需要先建索引".to_string(),
            exec_max_concurrent: Some(cfg.exec.max_concurrent as u32),
            exec_allow_rules: Some(cfg.exec.allowed_commands.len()),
            exec_args: Vec::new(),
            fallback_on_decide: Some(cfg.brain.fallback.on_decide),
            fallback_on_summarize: Some(cfg.brain.fallback.on_summarize),
        }
    }

    fn find<'a>(checks: &'a [ConfigCheck], needle: &str) -> &'a ConfigCheck {
        checks
            .iter()
            .find(|c| c.message.contains(needle))
            .unwrap_or_else(|| {
                let all: Vec<&str> = checks.iter().map(|c| c.message.as_str()).collect();
                panic!("没找到含 {needle:?} 的检查项；实际有: {all:?}")
            })
    }

    #[test]
    fn applied_top_k_custom_is_ok_and_reported() {
        // 需求 1：`[memory] top_k = 3` → 显示 3 且标已生效。
        let cfg = from_toml_str("[memory]\ntop_k = 3\n").expect("应合法");
        let checks = facts_all_applied(&cfg).checks(&cfg);
        let line = find(&checks, "[memory] top_k");
        assert_eq!(line.level, CheckLevel::Ok, "{}", line.message);
        assert!(line.message.contains("3"), "{}", line.message);
        assert!(line.message.contains("[自定义]"), "{}", line.message);
    }

    #[test]
    fn applied_top_k_default_is_marked_as_default() {
        // 需求 2：未配置 → 显示默认值，并标 [默认]（而不是让用户以为自己设过）。
        let cfg = AppConfig::default();
        let checks = facts_all_applied(&cfg).checks(&cfg);
        let line = find(&checks, "[memory] top_k");
        assert_eq!(line.level, CheckLevel::Ok, "{}", line.message);
        assert!(line.message.contains("8"), "{}", line.message);
        assert!(line.message.contains("[默认]"), "{}", line.message);
    }

    #[test]
    fn applied_top_k_mismatch_is_warn_with_both_numbers() {
        // 核心回归：配置 8 但召回器实际 5 → 必须 WARN，且两个数都在。
        // 这正是「配置写了但不生效」在 doctor 上的样子。
        let cfg = AppConfig::default(); // top_k = 8
        let mut facts = facts_all_applied(&cfg);
        facts.recall_limit = Some(5);
        let checks = facts.checks(&cfg);
        let line = find(&checks, "[memory] top_k");
        assert_eq!(line.level, CheckLevel::Warn, "{}", line.message);
        assert!(line.message.contains("配置 8"), "{}", line.message);
        assert!(line.message.contains("5"), "{}", line.message);
        assert!(line.message.contains("未生效"), "{}", line.message);
    }

    #[test]
    fn applied_half_life_custom_and_mismatch() {
        let cfg = from_toml_str("[memory]\nhalf_life_hours = 24.0\n").expect("应合法");
        let ok = facts_all_applied(&cfg).checks(&cfg);
        let line = find(&ok, "[memory] half_life_hours");
        assert_eq!(line.level, CheckLevel::Ok, "{}", line.message);
        assert!(line.message.contains("24"), "{}", line.message);

        // 配置改了但召回器还在用默认 168 → WARN + 两个数
        let mut facts = facts_all_applied(&cfg);
        facts.recall_half_life_hours = Some(168.0);
        let bad = facts.checks(&cfg);
        let line = find(&bad, "[memory] half_life_hours");
        assert_eq!(line.level, CheckLevel::Warn, "{}", line.message);
        assert!(line.message.contains("168"), "{}", line.message);
    }

    #[test]
    fn applied_recall_none_says_unmeasured_not_config_value() {
        // 没测出来时必须写「未实测」。绝不能把配置值冒充成实测值 ——
        // 那正是这次要修的缺陷。
        let cfg = AppConfig::default();
        let facts = AppliedFacts {
            source: Some(FactsSource::Assembled),
            recall_limit: None,
            recall_half_life_hours: None,
            ..Default::default()
        };
        let checks = facts.checks(&cfg);
        assert_eq!(find(&checks, "[memory] top_k").level, CheckLevel::Warn);
        assert!(find(&checks, "[memory] top_k").message.contains("未实测"));
        assert_eq!(
            find(&checks, "[memory] half_life_hours").level,
            CheckLevel::Warn
        );
    }

    #[test]
    fn applied_exec_max_concurrent_uses_reported_value() {
        // 需求 3：`[exec] max_concurrent = 2` → 执行部报告 2。
        let cfg = from_toml_str("[exec]\nmax_concurrent = 2\n").expect("应合法");
        let checks = facts_all_applied(&cfg).checks(&cfg);
        let line = find(&checks, "[exec] max_concurrent");
        assert_eq!(line.level, CheckLevel::Ok, "{}", line.message);
        assert!(line.message.contains("2"), "{}", line.message);

        // 配置 2 但执行部报 4（= 老 bug：ProcessTable::new 写死）→ WARN
        let mut facts = facts_all_applied(&cfg);
        facts.exec_max_concurrent = Some(4);
        let bad = facts.checks(&cfg);
        let line = find(&bad, "[exec] max_concurrent");
        assert_eq!(line.level, CheckLevel::Warn, "{}", line.message);
        assert!(line.message.contains("配置 2"), "{}", line.message);
        assert!(line.message.contains("4"), "{}", line.message);
    }

    #[test]
    fn applied_exec_allowlist_nonempty_reports_rule_count() {
        // 需求 4：非空 → 「N 条规则已下发」。
        let cfg =
            from_toml_str("[exec]\nallowed_commands = [\"ls\", \"git\", \"cat\"]\n").expect("应合法");
        let checks = facts_all_applied(&cfg).checks(&cfg);
        let line = find(&checks, "[exec] allowed_commands");
        assert_eq!(line.level, CheckLevel::Ok, "{}", line.message);
        assert!(line.message.contains("3 条规则已下发"), "{}", line.message);
    }

    #[test]
    fn applied_exec_allowlist_empty_warns_unrestricted() {
        // 需求 5：空 → WARN「未限制」。空列表意味着任意命令可执行，
        // 这是**危险**的默认，必须以 WARN 呈现而不是 OK。
        let cfg = AppConfig::default();
        assert!(cfg.exec.allowed_commands.is_empty());
        let checks = facts_all_applied(&cfg).checks(&cfg);
        let line = find(&checks, "[exec] allowed_commands");
        assert_eq!(line.level, CheckLevel::Warn, "{}", line.message);
        assert!(line.message.contains("未限制"), "{}", line.message);
    }

    #[test]
    fn applied_exec_allowlist_count_mismatch_is_warn() {
        // 配置 3 条、实际只下发 1 条 —— 「配了没全传」也要抓。
        let cfg =
            from_toml_str("[exec]\nallowed_commands = [\"a\", \"b\", \"c\"]\n").expect("应合法");
        let mut facts = facts_all_applied(&cfg);
        facts.exec_allow_rules = Some(1);
        let checks = facts.checks(&cfg);
        let line = find(&checks, "[exec] allowed_commands");
        assert_eq!(line.level, CheckLevel::Warn, "{}", line.message);
        assert!(line.message.contains("配置 3 条"), "{}", line.message);
        assert!(line.message.contains("实际下发 1 条"), "{}", line.message);
    }

    #[test]
    fn applied_index_path_configured_but_vector_disabled_warns() {
        // 需求 6：index_path 配了但向量未启用 → WARN，且原因可读。
        let cfg = AppConfig::default();
        let mut facts = facts_all_applied(&cfg);
        facts.vector_enabled = false;
        facts.vector_blocked_by = "索引文件不存在，需要先建索引".to_string();
        let checks = facts.checks(&cfg);
        let line = find(&checks, "[memory] index_path");
        assert_eq!(line.level, CheckLevel::Warn, "{}", line.message);
        assert!(line.message.contains("未启用向量后端"), "{}", line.message);
        assert!(line.message.contains("索引文件不存在"), "{}", line.message);
    }

    #[test]
    fn applied_index_path_with_vectors_and_enabled_is_ok() {
        let cfg = AppConfig::default();
        let mut facts = facts_all_applied(&cfg);
        facts.vector_enabled = true;
        facts.recall_backend = Some("vector".to_string());
        facts.index_probe = Some(IndexProbe::Present {
            size_bytes: 1024,
            len: Some(12),
            dim: Some(256),
        });
        let checks = facts.checks(&cfg);
        let line = find(&checks, "[memory] index_path");
        assert_eq!(line.level, CheckLevel::Ok, "{}", line.message);
        assert!(line.message.contains("12 条向量"), "{}", line.message);
        assert!(line.message.contains("256 维"), "{}", line.message);
    }

    #[test]
    fn applied_embedding_reports_enabled_and_disabled() {
        // `[embedding]` 整节以前只校验凭据、不构造 —— 两种状态都要说清楚。
        let cfg = from_toml_str("[embedding]\napi_key = \"sk-x\"\n").expect("应合法");

        let mut on = facts_all_applied(&cfg);
        on.vector_enabled = true;
        on.recall_backend = Some("vector".to_string());
        let checks = on.checks(&cfg);
        let line = find(&checks, "[embedding]");
        assert_eq!(line.level, CheckLevel::Ok, "{}", line.message);
        assert!(line.message.contains("语义检索已启用"), "{}", line.message);

        let off = facts_all_applied(&cfg);
        let checks = off.checks(&cfg);
        let line = find(&checks, "[embedding]");
        assert_eq!(line.level, CheckLevel::Warn, "{}", line.message);
        assert!(line.message.contains("未启用语义检索"), "{}", line.message);
        assert!(line.message.contains("索引文件不存在"), "{}", line.message);
    }

    #[test]
    fn applied_backend_name_is_rendered() {
        // 「用的是什么后端」必须可见：关键词召回与语义检索的效果差距很大，
        // 用户不该靠猜。
        let cfg = AppConfig::default();
        let mut facts = facts_all_applied(&cfg);
        facts.recall_backend = Some("vector".to_string());
        let checks = facts.checks(&cfg);
        let line = find(&checks, "[memory] 召回后端");
        assert!(line.message.contains("vector"), "{}", line.message);
        assert!(line.message.contains("语义检索"), "{}", line.message);
    }

    #[test]
    fn planned_facts_do_not_claim_measured_values() {
        // 计划模式（doctor 离线推演）措辞必须是「按装配逻辑推演」，
        // 不能写「召回器报告」—— doctor 根本没构造召回器。
        let cfg = AppConfig::default();
        let mut facts = facts_all_applied(&cfg);
        facts.source = Some(FactsSource::Planned);
        let checks = facts.checks(&cfg);
        let line = find(&checks, "[memory] top_k");
        assert!(line.message.contains("按装配逻辑推演"), "{}", line.message);
        assert!(
            !line.message.contains("召回器报告"),
            "计划模式不得声称实测: {}",
            line.message
        );
    }

    #[test]
    fn every_applied_check_has_a_line() {
        // 需求 7（结构面）：9 类配置项每一项都必须出现在自检里。
        // 少一项 = 用户看不到那一项的生效状态，等于又留了一个盲区。
        let cfg =
            from_toml_str("[exec]\nallowed_commands = [\"ls\"]\nmax_concurrent = 2\n").expect("应合法");
        let checks = facts_all_applied(&cfg).checks(&cfg);
        for needle in [
            "[exec] max_concurrent",
            "[exec] allowed_commands",
            "[memory] top_k",
            "[memory] half_life_hours",
            "[memory] 召回后端",
            "[memory] index_path",
            "[embedding]",
            "[brain.fallback] on_decide",
            "[brain.fallback] on_summarize",
        ] {
            find(&checks, needle);
        }
        assert_eq!(checks.len(), 9, "自检项数应与清单一致");
    }

    #[test]
    fn index_probe_reports_presence_and_vectors_separately() {
        // 「文件在」与「里面有条数」是两件事，不能混为一谈：
        // 空索引会让语义检索永远返回零条，比关键词召回更差。
        let missing = IndexProbe::Missing;
        assert!(!missing.exists());
        assert!(!missing.has_vectors());

        let present_unknown = IndexProbe::Present {
            size_bytes: 10,
            len: None,
            dim: None,
        };
        assert!(present_unknown.exists());
        assert!(!present_unknown.has_vectors(), "条数未知时不能断言可用");

        let present_empty = IndexProbe::Present {
            size_bytes: 10,
            len: Some(0),
            dim: Some(256),
        };
        assert!(present_empty.exists());
        assert!(!present_empty.has_vectors(), "0 条不算可用");

        let present_ok = IndexProbe::Present {
            size_bytes: 10,
            len: Some(3),
            dim: Some(256),
        };
        assert!(present_ok.has_vectors());
    }

    // -----------------------------------------------------------------------
    // [team] 多智能体团队配置
    // -----------------------------------------------------------------------

    /// 向后兼容的核心断言：不写 `[team]` 就是关闭。
    ///
    /// 这条测试是整个改造的「安全绳」：它绿 = 现有部署升级后行为不变。
    #[test]
    fn team_absent_means_disabled() {
        let cfg: AppConfig = toml::from_str("").expect("空配置应可解析");
        assert!(!cfg.team.enable, "不配 [team] 必须默认关闭");
        assert!(!cfg.team.active(), "未启用时 active() 必须为假");
        assert!(
            cfg.team.build_registry().is_none(),
            "未启用时不产生注册表 —— 装配方据此跳过整套团队装配"
        );
        assert_eq!(cfg.team.summary(), "未启用（缺省）");
    }

    #[test]
    fn team_section_parses() {
        let cfg: AppConfig = toml::from_str(
            r#"
[team]
enable = true
max_delegations = 5

[team.agents.coder]
enabled = true
max_turns = 2
timeout_seconds = 60

[team.agents.researcher]
enabled = false
"#,
        )
        .expect("应可解析");

        assert!(cfg.team.enable);
        assert_eq!(cfg.team.max_delegations, 5);
        assert!(cfg.team.active());
        assert_eq!(cfg.team.agents.len(), 2);
        assert_eq!(cfg.team.agents["coder"].max_turns, Some(2));
        assert_eq!(cfg.team.agents["coder"].timeout_seconds, Some(60));
        assert!(!cfg.team.agents["researcher"].enabled);
    }

    #[test]
    fn team_zero_delegations_is_not_active() {
        // max_delegations = 0 时团队永远无法委派，挂上它只是噪音。
        let cfg: AppConfig = toml::from_str(
            r#"
[team]
enable = true
max_delegations = 0
"#,
        )
        .unwrap();
        assert!(cfg.team.enable);
        assert!(!cfg.team.active(), "上限 0 = 等同未启用");
        assert!(cfg.team.build_registry().is_none());
        assert!(cfg.team.summary().contains("max_delegations = 0"));
    }

    #[test]
    fn team_build_registry_applies_overrides() {
        let cfg: AppConfig = toml::from_str(
            r#"
[team]
enable = true
max_delegations = 3

[team.agents.coder]
max_turns = 4
timeout_seconds = 45
"#,
        )
        .unwrap();

        let reg = cfg.team.build_registry().expect("应产出注册表");
        assert_eq!(reg.len(), 3, "三个内置智能体都在");
        let coder = reg.get("coder").unwrap();
        assert_eq!(coder.max_turns, 4);
        assert_eq!(coder.timeout.as_secs(), 45);
        // 描述与 prompt 不可被配置改
        assert!(coder.description.contains("写代码"));
    }

    #[test]
    fn team_disabled_agent_is_removed() {
        let cfg: AppConfig = toml::from_str(
            r#"
[team]
enable = true

[team.agents.ops]
enabled = false
"#,
        )
        .unwrap();

        let reg = cfg.team.build_registry().unwrap();
        assert_eq!(reg.len(), 2);
        assert!(reg.get("ops").is_none(), "被禁用的智能体不该在表里");
        assert!(reg.get("coder").is_some());
    }

    #[test]
    fn team_unknown_agent_id_is_ignored_not_created() {
        // 第一版不支持自定义智能体：未知 id 只 warn，不创建。
        let cfg: AppConfig = toml::from_str(
            r#"
[team]
enable = true

[team.agents.mybot]
max_turns = 9
"#,
        )
        .unwrap();

        let reg = cfg.team.build_registry().unwrap();
        assert_eq!(reg.len(), 3, "未知 id 不该新增智能体");
        assert!(reg.get("mybot").is_none(), "第一版明确不支持自定义");
    }

    #[test]
    fn team_summary_lists_active_agents() {
        let cfg: AppConfig = toml::from_str(
            r#"
[team]
enable = true
max_delegations = 2
"#,
        )
        .unwrap();
        let s = cfg.team.summary();
        assert!(s.contains("max_delegations=2"), "{s}");
        assert!(s.contains("coder"), "{s}");
        assert!(s.contains("researcher"), "{s}");
        assert!(s.contains("ops"), "{s}");
    }

    /// 配置回写（`Serialize`）后能原样读回来 —— `agents` 用 `BTreeMap`
    /// 而不是 `HashMap` 就是为了这个：顺序稳定，diff 有意义。
    #[test]
    fn team_section_roundtrips() {
        let cfg: AppConfig = toml::from_str(
            r#"
[team]
enable = true
max_delegations = 4

[team.agents.ops]
enabled = false
"#,
        )
        .unwrap();
        let text = toml::to_string(&cfg).expect("应可序列化");
        let back: AppConfig = toml::from_str(&text).expect("应可回读");
        assert_eq!(back.team.enable, cfg.team.enable);
        assert_eq!(back.team.max_delegations, cfg.team.max_delegations);
        assert_eq!(
            back.team.agents.keys().collect::<Vec<_>>(),
            cfg.team.agents.keys().collect::<Vec<_>>()
        );
    }

    // -----------------------------------------------------------------------
    // MCP 服务端配置（`[[exec.mcp_servers]]`）
    // -----------------------------------------------------------------------

    #[test]
    fn mcp_servers_default_is_empty() {
        // 不写这一节 = 只用本地子进程，行为与改造前一致。
        assert!(ExecSection::default().mcp_servers.is_empty());
    }

    #[test]
    fn mcp_server_entry_parses_from_toml() {
        let toml = r#"
[exec]
timeout_seconds = 60

[[exec.mcp_servers]]
name = "filesystem"
command = "npx"
args = ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
allowed_tools = ["read_file", "list_directory"]
call_timeout_seconds = 30

[[exec.mcp_servers]]
name = "github"
command = "npx"
args = ["-y", "@modelcontextprotocol/server-github"]
env = { GITHUB_TOKEN = "x" }
enabled = false
"#;
        let cfg = from_toml_str(toml).unwrap();
        assert_eq!(cfg.exec.mcp_servers.len(), 2);

        let fs = &cfg.exec.mcp_servers[0];
        assert_eq!(fs.name, "filesystem");
        assert_eq!(fs.command, "npx");
        assert_eq!(fs.args.len(), 3);
        assert_eq!(fs.allowed_tools, vec!["read_file", "list_directory"]);
        assert_eq!(fs.call_timeout_seconds, 30);
        assert!(fs.enabled, "缺省应启用");

        let gh = &cfg.exec.mcp_servers[1];
        assert_eq!(gh.name, "github");
        assert_eq!(gh.env.get("GITHUB_TOKEN").map(|s| s.as_str()), Some("x"));
        assert!(!gh.enabled, "显式 disabled 应生效");
        // 没写 call_timeout_seconds 时用缺省。
        assert_eq!(gh.call_timeout_seconds, 20);
    }

    #[test]
    fn mcp_server_entry_roundtrips() {
        let toml = r#"
[[exec.mcp_servers]]
name = "fs"
command = "npx"
"#;
        let cfg = from_toml_str(toml).unwrap();
        let text = toml::to_string(&cfg).expect("应可序列化");
        let back = from_toml_str(&text).unwrap();
        assert_eq!(back.exec.mcp_servers.len(), 1);
        assert_eq!(back.exec.mcp_servers[0].name, "fs");
    }

    #[test]
    fn mcp_entry_rejects_empty_name() {
        let mut e = McpServerEntry::default();
        e.command = "npx".into();
        let err = e.validate().unwrap_err();
        assert!(err.contains("name"));
        assert!(err.contains("mcp:"), "报错要说清 name 用在哪: {err}");
    }

    #[test]
    fn mcp_entry_rejects_bad_name_chars() {
        // name 要拼进 `mcp:<name>.<tool>`，空格与冒号会让解析歧义。
        let mut e = McpServerEntry::default();
        e.name = "my server".into();
        e.command = "npx".into();
        let err = e.validate().unwrap_err();
        assert!(err.contains("非法字符"), "{err}");
        assert!(err.contains("mcp:"), "{err}");
    }

    #[test]
    fn mcp_entry_accepts_dash_and_underscore_in_name() {
        let mut e = McpServerEntry::default();
        e.name = "my-server_1".into();
        e.command = "npx".into();
        assert!(e.validate().is_ok());
    }

    #[test]
    fn mcp_entry_rejects_empty_command() {
        let mut e = McpServerEntry::default();
        e.name = "fs".into();
        assert!(e.validate().unwrap_err().contains("command"));
    }

    #[test]
    fn mcp_entry_rejects_zero_timeout() {
        let mut e = McpServerEntry::default();
        e.name = "fs".into();
        e.command = "npx".into();
        e.call_timeout_seconds = 0;
        let err = e.validate().unwrap_err();
        assert!(err.contains("0"), "要说清为什么不行: {err}");
        assert!(err.contains("超时"), "{err}");
    }

    #[test]
    fn mcp_entry_converts_to_exec_config() {
        let mut e = McpServerEntry::default();
        e.name = "fs".into();
        e.command = "npx".into();
        e.args = vec!["-y".into(), "server".into()];
        e.allowed_tools = vec!["read".into()];
        e.call_timeout_seconds = 45;
        e.env.insert("K".into(), "V".into());

        let c = e.to_exec_config();
        assert_eq!(c.name, "fs");
        assert_eq!(c.command, "npx");
        assert_eq!(c.args, vec!["-y", "server"]);
        assert_eq!(c.allowed_tools, vec!["read"]);
        assert_eq!(c.call_timeout, std::time::Duration::from_secs(45));
        assert_eq!(c.env, vec![("K".to_string(), "V".to_string())]);
    }

    // -----------------------------------------------------------------------
    // 执行部来源（`[exec] endpoint` / `[exec] listen`）
    // -----------------------------------------------------------------------

    #[test]
    fn exec_endpoint_defaults_to_none() {
        // 空 = 起本地子进程。这是「开箱可用」的前提。
        let e = ExecSection::default();
        assert!(e.endpoint.is_none());
        assert!(e.listen.is_none());
    }

    #[test]
    fn exec_endpoint_parses_from_toml() {
        let cfg = from_toml_str(r#"
[exec]
endpoint = "tcp:192.168.1.50:7788"
listen = "tcp:127.0.0.1:7788"
"#).unwrap();
        assert_eq!(cfg.exec.endpoint.as_deref(), Some("tcp:192.168.1.50:7788"));
        assert_eq!(cfg.exec.listen.as_deref(), Some("tcp:127.0.0.1:7788"));
    }

    #[test]
    fn exec_endpoint_survives_roundtrip() {
        let cfg = from_toml_str(r#"
[exec]
endpoint = "unix:/run/jarvis-exec.sock"
"#).unwrap();
        let text = toml::to_string(&cfg).expect("应可序列化");
        let back = from_toml_str(&text).unwrap();
        assert_eq!(back.exec.endpoint.as_deref(), Some("unix:/run/jarvis-exec.sock"));
    }

    // -----------------------------------------------------------------------
    // Web 搜索（`[websearch]`）
    // -----------------------------------------------------------------------

    #[test]
    fn websearch_defaults_to_disabled() {
        // 没有 `[websearch]` 节 = 搜索能力不存在（与改造前逐字相同）
        let c = from_toml_str("").unwrap();
        assert!(c.websearch.providers.is_empty(), "默认不该启用搜索");
        assert!(!c.websearch.is_usable());
        assert!(
            c.websearch.build_client().is_none(),
            "未启用时不该造出客户端（否则工具会被注册）"
        );
        assert_eq!(
            c.websearch.timeout_seconds,
            jarvis_brain::tools_web::DEFAULT_TIMEOUT_SECONDS
        );
    }

    #[test]
    fn websearch_parses_full_section() {
        let c = from_toml_str(r#"
[websearch]
providers = ["tavily", "bocha"]
timeout_seconds = 20

[websearch.tavily]
keys = ["tvly-aaa", "tvly-bbb"]
max_results = 3

[websearch.bocha]
keys = ["sk-ccc"]

[websearch.exa]
keys = ["exa-ddd"]
base_url = "http://127.0.0.1:9999"
"#)
        .unwrap();

        assert_eq!(c.websearch.providers, vec!["tavily", "bocha"]);
        assert_eq!(c.websearch.timeout_seconds, 20);
        assert_eq!(c.websearch.tavily.keys.len(), 2);
        assert_eq!(c.websearch.tavily.max_results, 3);
        assert_eq!(c.websearch.bocha.keys, vec!["sk-ccc"]);
        assert_eq!(
            c.websearch.exa.base_url.as_deref(),
            Some("http://127.0.0.1:9999")
        );
        assert!(c.websearch.is_usable());
    }

    #[test]
    fn websearch_to_runtime_preserves_order_and_keys() {
        let c = from_toml_str(r#"
[websearch]
providers = ["exa", "brave"]

[websearch.exa]
keys = ["  exa-1  ", ""]

[websearch.brave]
keys = ["brave-1"]
"#)
        .unwrap();

        let rt = c.websearch.to_runtime();
        assert_eq!(
            rt.providers,
            vec!["exa".to_string(), "brave".to_string()],
            "降级顺序必须原样保留"
        );
        // 空白要 trim、空串要丢掉（否则每次轮换白撞一个空 key）
        assert_eq!(rt.exa.keys, vec!["exa-1"]);
    }

    #[test]
    fn websearch_unknown_provider_name_is_rejected() {
        // 拼错名字会让降级链悄悄少一家，用户却以为配好了 —— 必须拦下
        let err = from_toml_str("[websearch]\nproviders = [\"tavly\"]\n")
            .expect_err("未知后端名应报错");
        let msg = format!("{err:#}");
        assert!(msg.contains("tavly"), "{msg}");
        assert!(msg.contains("tavily"), "应列出可选值: {msg}");
    }

    #[test]
    fn websearch_declared_without_keys_is_not_an_error() {
        // 合法：先写降级顺序，key 之后由运维补。不该拦住启动。
        let c = from_toml_str(r#"
[websearch]
providers = ["tavily"]
"#)
        .unwrap();
        assert!(!c.websearch.is_usable(), "没 key = 不可用");
        assert_eq!(
            c.websearch.declared_but_unconfigured(),
            vec!["tavily".to_string()],
            "要能如实报出「声明了但没配」"
        );
    }

    #[test]
    fn websearch_key_outside_providers_does_not_enable_search() {
        // 只在 `[websearch.exa]` 填了 key 却没写进 providers：不该悄悄启用，
        // 否则「降级顺序」这个显式约定就失效了
        let c = from_toml_str(r#"
[websearch.exa]
keys = ["exa-1"]
"#)
        .unwrap();
        assert!(!c.websearch.is_usable());
        assert!(c.websearch.build_client().is_none());
    }

    #[test]
    fn websearch_blank_keys_do_not_count_as_configured() {
        let c = from_toml_str(r#"
[websearch]
providers = ["tavily"]

[websearch.tavily]
keys = ["", "   "]
"#)
        .unwrap();
        assert!(!c.websearch.is_usable(), "空白 key 算没配");
    }

    #[test]
    fn websearch_zero_timeout_is_lifted_to_one() {
        // 0 秒在运行期意味着「立刻超时」—— 能启动但必然失败，抬到 1 秒
        let c = from_toml_str(r#"
[websearch]
providers = ["tavily"]
timeout_seconds = 0

[websearch.tavily]
keys = ["k"]
"#)
        .unwrap();
        assert_eq!(c.websearch.to_runtime().timeout_seconds, 1);
    }

    #[test]
    fn websearch_doctor_reports_three_states() {
        // 关闭
        let off = from_toml_str("").unwrap();
        let lines: Vec<String> = off.checks().iter().map(|c| c.render()).collect();
        assert!(
            lines.iter().any(|l| l.contains("Web 搜索") && l.contains("关闭")),
            "未配置应报「关闭」: {lines:?}"
        );

        // 声明了但没 key
        let half = from_toml_str("[websearch]\nproviders = [\"tavily\"]\n").unwrap();
        let lines: Vec<String> = half.checks().iter().map(|c| c.render()).collect();
        assert!(
            lines.iter().any(|l| l.contains("WARN") && l.contains("没有任何 key")),
            "半配应报 WARN: {lines:?}"
        );

        // 就绪
        let ok = from_toml_str(r#"
[websearch]
providers = ["tavily"]

[websearch.tavily]
keys = ["k1", "k2"]
"#)
        .unwrap();
        let lines: Vec<String> = ok.checks().iter().map(|c| c.render()).collect();
        assert!(
            lines
                .iter()
                .any(|l| l.contains("tavily") && l.contains("2 个 key")),
            "就绪应报 key 数（轮换）: {lines:?}"
        );
    }
}
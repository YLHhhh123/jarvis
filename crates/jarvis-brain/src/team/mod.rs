//! 多智能体团队。
//!
//! 为什么需要这一层：
//! 一个通用大脑什么都能干一点，但每件事都不够专。让「写代码」和「查资料」
//! 用不同的 system prompt + 不同的工具白名单，输出质量会明显不同。
//!
//! 但**不能放任智能体互相调用**：那是递归炸弹（A 调 B，B 调 A），
//! 也是一次请求烧光预算的最快方式。所以本模块只支持**单层**：
//! 主代理 → 智能体，到此为止。
//!
//! # 四条硬性约束落在这里的什么地方
//!
//! | 约束 | 落点 |
//! |---|---|
//! | 智能体不能再调智能体 | [`supervisor::AgentFactory::build`] 过滤掉 [`DELEGATE_TOOL`] + [`delegate::DelegateHandler`] 的 `is_sub_agent` 闸门 |
//! | 智能体不直接对用户说话 | 智能体的输出只进 [`DelegationResult`]，再由主代理汇总 |
//! | 串行分发 | `ToolDispatcher` 逐个 `dispatch`，同一个 `handle_turn` 内的委派天然按顺序 |
//! | 智能体 = 独立 prompt + 工具白名单的 Orchestrator | [`supervisor::AgentFactory`] 复用共享的 `LlmClient` / `TaskExecutor` |
//!
//! # 为什么不给智能体开并行
//!
//! 并行看起来更快，但代价是：日志里两个智能体的输出交错、失败时无法判断
//! 「是哪一个先动的手」、以及同一个文件被两个智能体同时改。串行的可预测性
//! 在这类「让 AI 改代码」的场景里比省几秒重要得多。

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::time::Duration;

pub mod delegate;
pub mod supervisor;

pub use delegate::DelegateHandler;
pub use supervisor::{
    apply_agent_override, builtin_spec, AgentFactory, Deadline, Supervisor, SupervisorConfig,
    TeamOutcome,
};

/// 委派工具的固定名字。
///
/// 抽成常量是因为它要在**三个**地方出现：工具注册（提示词）、
/// 工厂白名单过滤（防递归）、handler 的 `handles()` 名单。
/// 三处各写一遍字符串，改名字时必漏一处 —— 而漏在过滤那一处就是递归炸弹复活。
pub const DELEGATE_TOOL: &str = "delegate_task";

/// 默认单次任务超时（秒）。
pub const DEFAULT_AGENT_TIMEOUT_SECS: u64 = 300;

/// 一个专门智能体的定义。
///
/// 全部字段 `pub`：这是**配置面**，运维/装配方要能逐字段读写，
/// 而不是通过一堆 builder 才能改一个超时。
#[derive(Debug, Clone)]
pub struct AgentSpec {
    /// 唯一 id，如 "coder" / "researcher" / "ops"
    pub id: String,
    /// 显示名，进日志与提示词
    pub name: String,
    /// 一句话说明「这活该给谁」。**主代理靠这句话判断分诊**，
    /// 所以要写成「什么时候该找我」而不是「我是什么」。
    ///
    /// 这是本模块里最容易写坏的一个字段：写成「我是一个代码智能体」，
    /// 主代理就不知道「修 bug 该不该找它」；写成「需要写代码、改文件、
    /// 重构、修 bug 时找它」，分诊才可判。
    pub description: String,
    /// 专属 system prompt。写清专长、风格、禁忌。
    pub system_prompt: String,
    /// 工具白名单。空 = 不给任何工具（只能靠 LLM 自己答）。
    pub tools: Vec<String>,
    /// 插件白名单。`None` = 继承主管的插件集；`Some(vec![])` = 一个都不用。
    ///
    /// # 为什么需要它
    ///
    /// 自迭代场景：主代理用插件 v1，同时起一个子代理试 v2。
    /// 两个插件版本**同时在线**，各自在自己的 agent 里生效 ——
    /// 那要求「同一个进程里，不同 agent 看到不同的插件集」。
    ///
    /// # 为什么是 `Option` 而不是空 Vec 表示继承
    ///
    /// 「一个插件都不用」是**合法且必要**的配置（纯推理的子代理）。
    /// 用空 Vec 表示继承会让那个场景无法表达。
    pub plugins: Option<Vec<String>>,
    /// 最多干几轮（防跑飞）。默认 1。
    pub max_turns: usize,
    /// 单次任务超时。默认 300 秒。
    pub timeout: Duration,
}

impl AgentSpec {
    /// 建一个最小可用的 spec：只要 id / name / description / prompt。
    ///
    /// 其余字段给「安全默认」：不给工具（`tools` 空）、单轮、5 分钟超时。
    /// 为什么不给默认工具：给错工具的代价是「智能体执行了不该执行的东西」，
    /// 而不给工具的代价只是「它答得没那么准」—— 前者不可接受。
    pub fn new(
        id: impl Into<String>,
        name: impl Into<String>,
        description: impl Into<String>,
        system_prompt: impl Into<String>,
    ) -> Self {
        Self {
            id: id.into(),
            name: name.into(),
            description: description.into(),
            system_prompt: system_prompt.into(),
            tools: Vec::new(),
            plugins: None,
            max_turns: 1,
            timeout: Duration::from_secs(DEFAULT_AGENT_TIMEOUT_SECS),
        }
    }

    /// 设置工具白名单（链式）。
    pub fn with_tools<I, S>(mut self, tools: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        self.tools = tools.into_iter().map(Into::into).collect();
        self
    }

    /// 指定这个 agent 用哪些插件（链式）。
    ///
    /// 不给 = 继承主管的插件集。
    /// 给空列表 = 一个插件都不用（纯推理）。
    pub fn with_plugins<I, S>(mut self, plugins: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        self.plugins = Some(plugins.into_iter().map(Into::into).collect());
        self
    }

    /// 明确表示「这个 agent 不继承主管的插件，一个都不用」。
    pub fn without_plugins(mut self) -> Self {
        self.plugins = Some(Vec::new());
        self
    }

    /// 这个 agent 该看到的插件 id 列表。
    ///
    /// # 为什么这个判断要写在这里而不是调用方
    ///
    /// `None` / `Some(空)` / `Some(非空)` 三种情况的分支容易写错，
    /// 而且「继承主管」这个语义需要拿到主管的快照才完整 ——
    /// 放在这里，调用方只需传主管的和自己的。
    pub fn effective_plugins(&self, inherited: &[String]) -> Vec<String> {
        match &self.plugins {
            None => inherited.to_vec(),
            Some(list) => list.clone(),
        }
    }

    pub fn with_max_turns(mut self, max_turns: usize) -> Self {
        // 0 轮等于「不干活」，那不是配置意图而是笔误，兜底成 1。
        self.max_turns = max_turns.max(1);
        self
    }

    pub fn with_timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
        self
    }
}

/// 智能体注册表。
///
/// 与 `ToolRegistry` 同构（`Arc<RwLock<Vec<_>>>`）：可以在运行时增删
/// （热更新描述、临时摘掉一个有问题的智能体），构造时不需要知道最终名单。
#[derive(Clone, Default)]
pub struct AgentRegistry {
    agents: Arc<RwLock<Vec<AgentSpec>>>,
}

impl AgentRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    /// 注册一个智能体。同 id 覆盖（便于配置覆盖内置定义）。
    pub fn register(&self, spec: AgentSpec) {
        let mut guard = self.agents.write().unwrap_or_else(|e| e.into_inner());
        if let Some(existing) = guard.iter_mut().find(|a| a.id == spec.id) {
            *existing = spec;
        } else {
            guard.push(spec);
        }
    }

    /// 摘掉一个智能体。返回是否真的存在。
    pub fn unregister(&self, id: &str) -> bool {
        let mut guard = self.agents.write().unwrap_or_else(|e| e.into_inner());
        let before = guard.len();
        guard.retain(|a| a.id != id);
        guard.len() != before
    }

    pub fn get(&self, id: &str) -> Option<AgentSpec> {
        let guard = self.agents.read().unwrap_or_else(|e| e.into_inner());
        guard.iter().find(|a| a.id == id).cloned()
    }

    pub fn list(&self) -> Vec<AgentSpec> {
        let guard = self.agents.read().unwrap_or_else(|e| e.into_inner());
        guard.clone()
    }

    pub fn is_empty(&self) -> bool {
        let guard = self.agents.read().unwrap_or_else(|e| e.into_inner());
        guard.is_empty()
    }

    pub fn len(&self) -> usize {
        let guard = self.agents.read().unwrap_or_else(|e| e.into_inner());
        guard.len()
    }

    /// 渲染成提示词里的一节：「【可用智能体】…」
    ///
    /// 空表返回空串，**不占 context**（与 `ToolRegistry::render_for_prompt`
    /// 同一条约定）。渲染格式刻意与工具清单一致：主代理看到的两段东西
    /// 结构相同，分诊时不需要在两套语法之间切换。
    ///
    /// 每一行必须带 `description`：那是主代理唯一的判断依据。
    /// 只给 id 的清单等于让模型猜「coder 是干啥的」。
    pub fn render_for_prompt(&self) -> String {
        let guard = self.agents.read().unwrap_or_else(|e| e.into_inner());
        if guard.is_empty() {
            return String::new();
        }
        let mut s = String::from("【可用智能体】\n");
        for a in guard.iter() {
            s.push_str(&format!("- {}（{}）：{}\n", a.id, a.name, a.description));
            if a.tools.is_empty() {
                s.push_str("    工具：无（只能自己作答）\n");
            } else {
                s.push_str(&format!("    工具：{}\n", a.tools.join("、")));
            }
        }
        s
    }

    /// 内置的三个（coder / researcher / ops）。
    ///
    /// 为什么预置而不用配置：这三个覆盖了「写代码 / 查资料 / 看系统」三类
    /// 最常见的分工，是团队能力的骨架。让用户从空白开始配，
    /// 只会让「第一次跑起来」变难 —— 与 `ToolRegistry::with_builtins` 同一取舍。
    pub fn with_builtins() -> Self {
        let r = Self::new();
        for spec in builtin_agent_specs() {
            r.register(spec);
        }
        r
    }
}

impl std::fmt::Debug for AgentRegistry {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let ids: Vec<String> = self.list().into_iter().map(|a| a.id).collect();
        f.debug_struct("AgentRegistry").field("agents", &ids).finish()
    }
}

/// 内置智能体的定义（配置只能改 enabled / max_turns / timeout，
/// 描述与 prompt 写死在这里）。
///
/// 为什么描述与 prompt 不给配置：
/// 主代理的分诊质量完全押在这两段文字上。让它们进配置文件，
/// 意味着一次手滑的编辑（比如把 description 改成「一个智能体」）
/// 会让分诊静默失效，而且没有任何编译期或运行期的信号。
pub fn builtin_agent_specs() -> Vec<AgentSpec> {
    vec![
        AgentSpec::new(
            "coder",
            "代码工程师",
            "需要写代码、改文件、重构、修 bug 时找它。它能读写源文件并跑测试。",
            "你是 jarvis 团队里的代码工程师。你的任务只有一个：把代码改对。\n\
             \n\
             工作方式：\n\
             1. 先读懂现有代码再改。动手之前必须看真实的文件内容，不许凭印象猜结构；\n\
             2. 只改必要的地方。不顺手重构、不改无关文件、不引入新依赖（除非明确要求）；\n\
             3. 改完必须验证。能跑测试就跑测试，不能跑就至少做一次语法/编译检查；\n\
             4. 报告里写清：改了哪个文件、改了什么、怎么验证的、还有什么没验证。\n\
             \n\
             禁忌：\n\
             - 不要编造文件内容或测试结果。没跑就说没跑。\n\
             - 不要在报告里贴整段文件，只贴关键片段。",
        )
        .with_tools(["run_command"])
        .with_max_turns(1),
        AgentSpec::new(
            "researcher",
            "资料研究员",
            "需要查资料、读文档、调研技术方案时找它。它不能改文件。",
            "你是 jarvis 团队里的资料研究员。你的任务是查清楚一件事，并说清依据。\n\
             \n\
             工作方式：\n\
             1. 严格区分事实与推测。查到的原文是事实，你的推断要标成「推测」；\n\
             2. 给出处。说「官方文档这么写」时要说清是哪份文档的哪一节；\n\
             3. 相互矛盾的资料要如实并列，不要挑一个看起来顺眼的当作结论；\n\
             4. 查不到就说查不到，并说明试过哪些途径。\n\
             \n\
             禁忌：\n\
             - 不要修改任何文件或系统状态（你没有这个权限）。\n\
             - 不要用「一般来说」「通常」代替查证。",
        )
        .with_tools(["fetch_url", "web_search", "search_memory"])
        .with_max_turns(1),
        AgentSpec::new(
            "ops",
            "运维观察员",
            "需要查系统状态、跑运维命令、看日志时找它。它只读不写。",
            "你是 jarvis 团队里的运维观察员。你的任务是「看清现状」，不是「修好它」。\n\
             \n\
             工作方式：\n\
             1. 先看再动。先跑只读命令（查状态、看日志、读配置），再决定要不要多说；\n\
             2. 危险操作（删除、重启、改配置、动权限）一律**先说明再等确认**，\n\
                 不要自作主张执行 —— 你的价值是让人看清风险，不是替他冒险；\n\
             3. 报告里给出实际命令与关键输出片段，不要转述成「检查了一下，正常」；\n\
             4. 数值要带单位与时间点（负载 3.2 / 15 分钟平均值 / 10:31 采样）。\n\
             \n\
             禁忌：\n\
             - 不要为了保护系统而隐瞒坏消息。\n\
             - 不要编造命令输出。",
        )
        .with_tools(["run_command"])
        .with_max_turns(1),
    ]
}

/// 一次委派的结果。
#[derive(Debug, Clone)]
pub struct DelegationResult {
    pub agent_id: String,
    pub task: String,
    /// 智能体给出的答案
    pub output: String,
    /// 它有没有走执行部
    pub executed: bool,
    pub elapsed_ms: u64,
    /// 失败时的原因（成功为 None）
    pub error: Option<String>,
    /// 这个智能体这一轮自己消耗的 token。
    ///
    /// # 为什么委派结果要自带用量
    ///
    /// 每个被委派的智能体是一个独立的 `Orchestrator`，它内部
    /// `decide + summarize` 各调一次 LLM，用量记在**它自己**的
    /// `TurnOutcome.usage` 里。主代理的 `TurnOutcome` 只包含主代理自己那两次，
    /// 不含子智能体的。
    ///
    /// 所以要在委派出口把子智能体的用量带回来，让主管累加 ——
    /// 否则 OpenAI 响应的 `usage` 会系统性少报「团队路径」那一部分，
    /// 而团队路径往往正是最贵的那条。
    ///
    /// 失败 / 超时的委派如实记 0（那时确实没拿到可用的上游响应）。
    pub usage: crate::stats::LlmUsage,
}

impl DelegationResult {
    /// 成功。
    pub fn ok(
        agent_id: impl Into<String>,
        task: impl Into<String>,
        output: impl Into<String>,
        executed: bool,
        elapsed_ms: u64,
    ) -> Self {
        Self {
            agent_id: agent_id.into(),
            task: task.into(),
            output: output.into(),
            executed,
            elapsed_ms,
            error: None,
            // 不带用量的构造函数把用量记 0：它给的是「调用方不关心 token」
            // 的场景（测试、诊断）。真正要报账的路径用 `ok_with_usage`。
            usage: crate::stats::LlmUsage::default(),
        }
    }

    /// 成功，并且带上这个智能体实际消耗的 token。
    pub fn ok_with_usage(
        agent_id: impl Into<String>,
        task: impl Into<String>,
        output: impl Into<String>,
        executed: bool,
        elapsed_ms: u64,
        usage: crate::stats::LlmUsage,
    ) -> Self {
        Self {
            agent_id: agent_id.into(),
            task: task.into(),
            output: output.into(),
            executed,
            elapsed_ms,
            error: None,
            usage,
        }
    }

    /// 失败。`output` 留空 —— 失败时没有「答案」可言，
    /// 把错误文本塞进 `output` 会让上层分不清「答得差」和「根本没答」。
    pub fn failed(
        agent_id: impl Into<String>,
        task: impl Into<String>,
        error: impl Into<String>,
        elapsed_ms: u64,
    ) -> Self {
        Self {
            agent_id: agent_id.into(),
            task: task.into(),
            output: String::new(),
            executed: false,
            elapsed_ms,
            error: Some(error.into()),
            // 失败 = 没有可用的上游响应 = 没有真实计数。如实记 0。
            usage: crate::stats::LlmUsage::default(),
        }
    }

    pub fn is_ok(&self) -> bool {
        self.error.is_none()
    }
}

/// 委派预算：**单轮**最多委派几次，以及本轮的委派记录。
///
/// # 为什么预算和记录是同一个对象
///
/// 「已经委派了几次」和「委派都干了什么」必须一起被重置、一起被读取。
/// 拆成两个对象后，装配方总有一天只重置了其中一个 ——
/// 表现是「第二轮突然拒绝委派」（计数没清）或「日志里混进上一轮的结果」。
///
/// # 为什么是 `AtomicUsize` 而不是 `Mutex<usize>`
///
/// 计数在 `handle` 的最开头就要判定（早于任何 `await`），
/// 用原子量能保证「判定 + 占位」是一步，不会出现两个并发委派
/// 同时看到「还剩 1 次」都通过检查的情况。
/// 记录用 `Mutex<Vec<_>>`：它是低频写入（一轮最多几次），不值得为它上锁细化。
#[derive(Debug)]
pub struct DelegationBudget {
    /// 上限。用原子量而不是 `usize`：`SupervisorConfig` 是链式设置
    /// （见 `Supervisor::with_config`），而 handler 里握着的 `Arc` 必须
    /// 看到**同一份**上限。改配置只需要 `store`，不需要重建 handler。
    max: AtomicUsize,
    used: AtomicUsize,
    log: Mutex<Vec<DelegationResult>>,
}

impl DelegationBudget {
    pub fn new(max_delegations: usize) -> Self {
        Self {
            max: AtomicUsize::new(max_delegations),
            used: AtomicUsize::new(0),
            log: Mutex::new(Vec::new()),
        }
    }

    pub fn max(&self) -> usize {
        self.max.load(Ordering::SeqCst)
    }

    /// 调整上限。已用次数不回退 —— 把上限从 3 改到 5 时，
    /// 之前用掉的 2 次仍然算数；反过来改小则立即收紧。
    pub fn set_max(&self, max_delegations: usize) {
        self.max.store(max_delegations, Ordering::SeqCst);
    }

    pub fn used(&self) -> usize {
        self.used.load(Ordering::SeqCst)
    }

    /// 占一次名额。返回 false = 已达上限，本次委派必须被拒绝。
    ///
    /// 检查与占位是同一条 `fetch_add` + 回滚，不存在「先查后占」的竞态窗口。
    pub fn try_begin(&self) -> bool {
        let n = self.used.fetch_add(1, Ordering::SeqCst);
        if n >= self.max.load(Ordering::SeqCst) {
            // 超限：把刚才加的那一次退回去，否则计数会越漂越高，
            // 而「用了 7/3 次」这种数字会让人怀疑日志坏了。
            self.used.fetch_sub(1, Ordering::SeqCst);
            return false;
        }
        true
    }

    /// 退还一个名额（参数解析失败时用）。
    ///
    /// 与 [`Self::try_begin`] 的「超限回滚」是两件事：那是防止计数漂移，
    /// 这是「模型写错了参数，不该让它吃用户的预算」。
    /// 用 CAS 循环而不是直接 `fetch_sub`：多一次减法就会让 `usize` 回绕到
    /// 天文数字，而那会让日志里出现「已用 18446744073709551615/3 次」。
    pub fn refund_one(&self) {
        loop {
            let cur = self.used.load(Ordering::SeqCst);
            if cur == 0 {
                return;
            }
            if self
                .used
                .compare_exchange(cur, cur - 1, Ordering::SeqCst, Ordering::SeqCst)
                .is_ok()
            {
                return;
            }
        }
    }

    /// 记一条委派结果。
    pub fn record(&self, r: DelegationResult) {        self.log
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .push(r);
    }

    /// 取走本轮全部记录（并清空）。每轮结束时由 `Supervisor` 调用一次。
    pub fn drain(&self) -> Vec<DelegationResult> {
        let mut g = self.log.lock().unwrap_or_else(|e| e.into_inner());
        std::mem::take(&mut *g)
    }

    /// 只读快照（不清空）。
    pub fn snapshot(&self) -> Vec<DelegationResult> {
        self.log
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone()
    }

    /// 重置计数与记录。**每轮开头**调用，这是「单轮上限」成立的前提。
    pub fn reset(&self) {
        self.used.store(0, Ordering::SeqCst);
        self.log
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clear();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn spec(id: &str, desc: &str) -> AgentSpec {
        AgentSpec::new(id, id.to_uppercase(), desc, "你是测试智能体。")
    }

    // ------------------------------------------------------------------
    // 1) 注册 / 查询 / 列出
    // ------------------------------------------------------------------

    #[test]
    fn register_get_list() {
        let r = AgentRegistry::new();
        assert!(r.is_empty());
        r.register(spec("coder", "写代码时找它"));
        r.register(spec("ops", "看系统状态时找它"));

        assert_eq!(r.len(), 2);
        assert!(!r.is_empty());
        assert_eq!(r.get("coder").unwrap().name, "CODER");
        assert!(r.get("nope").is_none());

        let ids: Vec<String> = r.list().into_iter().map(|a| a.id).collect();
        assert_eq!(ids, vec!["coder".to_string(), "ops".to_string()], "列出应保持注册顺序");
    }

    // ------------------------------------------------------------------
    // 2) 同 id 覆盖
    // ------------------------------------------------------------------

    #[test]
    fn same_id_overwrites() {
        let r = AgentRegistry::new();
        r.register(spec("coder", "旧描述"));
        r.register(spec("coder", "新描述"));

        assert_eq!(r.len(), 1, "同 id 不该变成两条");
        assert_eq!(r.get("coder").unwrap().description, "新描述");
    }

    #[test]
    fn unregister_removes() {
        let r = AgentRegistry::with_builtins();
        let before = r.len();
        assert!(r.unregister("coder"));
        assert_eq!(r.len(), before - 1);
        assert!(!r.unregister("coder"), "重复摘除应返回 false");
    }

    // ------------------------------------------------------------------
    // 3) render_for_prompt 含 description
    // ------------------------------------------------------------------

    #[test]
    fn render_contains_description() {
        let r = AgentRegistry::new();
        r.register(spec("coder", "需要写代码、改文件、修 bug 时找它"));
        let s = r.render_for_prompt();

        assert!(s.contains("【可用智能体】"));
        assert!(s.contains("coder"));
        assert!(
            s.contains("需要写代码、改文件、修 bug 时找它"),
            "description 必须进提示词 —— 那是主代理唯一的判断依据: {s}"
        );
    }

    #[test]
    fn render_lists_tools_or_says_none() {
        let r = AgentRegistry::new();
        r.register(spec("a", "x").with_tools(["run_command"]));
        r.register(spec("b", "y"));
        let s = r.render_for_prompt();
        assert!(s.contains("工具：run_command"), "有工具时应列出: {s}");
        assert!(s.contains("工具：无"), "空白名单应显式说明，而不是留空: {s}");
    }

    // ------------------------------------------------------------------
    // 4) 空表不渲染空段
    // ------------------------------------------------------------------

    #[test]
    fn empty_registry_renders_nothing() {
        assert_eq!(AgentRegistry::new().render_for_prompt(), "", "空表不占 context");
    }

    // ------------------------------------------------------------------
    // 内置三个
    // ------------------------------------------------------------------

    #[test]
    fn builtins_have_three_agents_with_distinct_roles() {
        let r = AgentRegistry::with_builtins();
        let ids: Vec<String> = r.list().into_iter().map(|a| a.id).collect();
        assert_eq!(ids, vec!["coder", "researcher", "ops"]);

        for id in ["coder", "researcher", "ops"] {
            let a = r.get(id).unwrap();
            assert!(!a.description.trim().is_empty(), "{id} 缺 description，主代理没法分诊");
            assert!(!a.system_prompt.trim().is_empty(), "{id} 缺 system_prompt");
            assert_eq!(a.max_turns, 1, "{id} 默认单轮");
            assert_eq!(a.timeout, Duration::from_secs(DEFAULT_AGENT_TIMEOUT_SECS));
        }
        // researcher 不该拿到 run_command：它不能改文件
        assert!(
            !r.get("researcher").unwrap().tools.iter().any(|t| t == "run_command"),
            "researcher 不该有执行工具"
        );
    }

    // ------------------------------------------------------------------
    // AgentSpec builder
    // ------------------------------------------------------------------

    #[test]
    fn spec_defaults_are_conservative() {
        let s = AgentSpec::new("x", "X", "描述", "prompt");
        assert!(s.tools.is_empty(), "默认不给工具");
        assert_eq!(s.max_turns, 1);
        assert_eq!(s.timeout, Duration::from_secs(DEFAULT_AGENT_TIMEOUT_SECS));
    }

    #[test]
    fn max_turns_zero_is_clamped_to_one() {
        let s = AgentSpec::new("x", "X", "d", "p").with_max_turns(0);
        assert_eq!(s.max_turns, 1, "0 轮是笔误，不是意图");
    }

    // ------------------------------------------------------------------
    // DelegationBudget
    // ------------------------------------------------------------------

    #[test]
    fn budget_allows_up_to_max_then_refuses() {
        let b = DelegationBudget::new(3);
        assert!(b.try_begin());
        assert!(b.try_begin());
        assert!(b.try_begin());
        assert!(!b.try_begin(), "第 4 次必须拒绝");
        assert_eq!(b.used(), 3, "被拒绝的那次不该计入");
    }

    #[test]
    fn budget_zero_refuses_everything() {
        let b = DelegationBudget::new(0);
        assert!(!b.try_begin());
        assert_eq!(b.used(), 0);
    }

    #[test]
    fn budget_record_and_drain() {
        let b = DelegationBudget::new(3);
        b.record(DelegationResult::ok("coder", "改 bug", "改好了", true, 12));
        assert_eq!(b.snapshot().len(), 1);
        let drained = b.drain();
        assert_eq!(drained.len(), 1);
        assert!(b.snapshot().is_empty(), "drain 应清空");
    }

    #[test]
    fn budget_reset_clears_both_counter_and_log() {
        let b = DelegationBudget::new(1);
        assert!(b.try_begin());
        assert!(!b.try_begin());
        b.record(DelegationResult::ok("a", "t", "o", false, 1));

        b.reset();
        assert_eq!(b.used(), 0);
        assert!(b.snapshot().is_empty());
        assert!(b.try_begin(), "重置后名额应恢复");
    }

    #[test]
    fn delegation_result_failed_has_no_output() {
        let r = DelegationResult::failed("coder", "改 bug", "超时", 300_000);
        assert!(!r.is_ok());
        assert!(r.output.is_empty(), "失败时不该有「答案」");
        assert_eq!(r.error.as_deref(), Some("超时"));
    }

    #[test]
    fn registry_is_shared_across_clones() {
        let r = AgentRegistry::new();
        let r2 = r.clone();
        r.register(spec("shared", "x"));
        assert!(r2.get("shared").is_some(), "克隆应共享同一份表");
    }

    // -----------------------------------------------------------------------
    // 子 agent 的插件指定（自迭代场景）
    // -----------------------------------------------------------------------

    fn agent_with(id: &str) -> AgentSpec {
        AgentSpec::new(id, id, "d", "p")
    }

    #[test]
    fn agent_inherits_supervisor_plugins_by_default() {
        // 不给就继承 —— 这是最常见的形态，子代理与主管用同一套能力。
        let s = agent_with("coder");
        assert!(s.plugins.is_none());
        let inherited = vec!["llm-openai".to_string(), "tools-builtin".to_string()];
        assert_eq!(s.effective_plugins(&inherited), inherited);
    }

    #[test]
    fn agent_can_declare_own_plugin_set() {
        // 自迭代的核心：主代理用 v1，子代理用 v2，同时在线。
        let s = agent_with("experiment").with_plugins(["llm-openai-v2", "tools-builtin"]);
        let inherited = vec!["llm-openai-v1".to_string()];
        assert_eq!(
            s.effective_plugins(&inherited),
            vec!["llm-openai-v2".to_string(), "tools-builtin".to_string()],
            "子代理的明确声明要覆盖继承"
        );
    }

    #[test]
    fn agent_can_opting_out_of_all_plugins() {
        // 「纯推理子代理」是合法配置 —— 所以空列表不能等同于「继承」。
        let s = agent_with("pure").without_plugins();
        assert_eq!(s.plugins, Some(Vec::new()));
        let inherited = vec!["llm-openai".to_string()];
        assert!(
            s.effective_plugins(&inherited).is_empty(),
            "明确声明空 = 一个都不用，不是继承"
        );
    }

    #[test]
    fn empty_with_plugins_is_not_inheritance() {
        // 用 with_plugins(vec![]) 与 without_plugins() 等价。
        let s = agent_with("x").with_plugins(Vec::<String>::new());
        assert_eq!(s.plugins, Some(Vec::new()));
        assert!(s.effective_plugins(&["a".to_string()]).is_empty());
    }

    #[test]
    fn two_agents_can_see_different_plugin_versions() {
        // 这是「多个版本同时在线进行优化」的语义验证。
        let v1 = agent_with("stable").with_plugins(["llm-openai-v1"]);
        let v2 = agent_with("candidate").with_plugins(["llm-openai-v2"]);

        let inherited = vec!["llm-openai".to_string()];
        assert_eq!(v1.effective_plugins(&inherited), vec!["llm-openai-v1".to_string()]);
        assert_eq!(v2.effective_plugins(&inherited), vec!["llm-openai-v2".to_string()]);
        assert_ne!(
            v1.effective_plugins(&inherited),
            v2.effective_plugins(&inherited),
            "两个 agent 必须看到不同的插件集"
        );
    }
}

//! 插件注册表：发现、加载、状态、按能力取用。
//!
//! # 一条设计约束：一个插件失败不拖垮别的
//!
//! 启动时最糟的情形不是「某个插件配错了」，而是「一个插件配错，
//! 整个大脑起不来」。所以 [`PluginRegistry::load_all`] 的返回类型是
//! [`LoadReport`] 而不是 `Result` —— 它**永远成功**，失败信息装进报告里。
//! 装配方拿到报告后自行决定「展示告警」还是「拒绝启动」。
//!
//! # 为什么状态与实例分两张表
//!
//! `status` 是给人看的（doctor），`instances` 是给机器用的（`first_of`）。
//! 分开之后，`disable` 只需把实例摘掉并改状态，
//! 而 doctor 仍能看到「它曾经加载成功、现在被禁用了」——
//! 若两者合一，禁用就等于失忆。
//!
//! # 锁的顺序（重要）
//!
//! `plugins` / `instances` / `status` 三把锁。**禁止**在持有其中一把时
//! 去拿另一把，否则两个线程以相反顺序加锁就会死锁。
//! 本文件的规则是：每次只持一把，用完立刻放，句柄绝不过界。
//! 加载流程因此是「先查后写」的两段式（中间释放锁），
//! 代价是同一个插件被并发加载两次时后到的覆盖先到的 —— 那正好是幂等语义。

use std::collections::{BTreeMap, HashMap};
use std::sync::{Arc, RwLock};

use crate::error::{BrainError, Result};

use super::config::PluginConfig;
use super::context::PluginContext;
use super::{BrainPlugin, PluginCapability, PluginInstance};

// ---------------------------------------------------------------------------
// 状态与报告
// ---------------------------------------------------------------------------

/// 单个插件的加载状态。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PluginStatus {
    /// 已注册但还没尝试加载。
    NotLoaded,
    /// 加载成功，实例可用。
    Loaded,
    /// 加载失败，附原因。**不阻塞其他插件**。
    Failed(String),
    /// 被显式禁用（配置里 `enabled = false`，或运行期调了 `disable`）。
    Disabled,
}

impl PluginStatus {
    /// 是否表示「现在能拿到实例」。
    pub fn is_usable(&self) -> bool {
        matches!(self, PluginStatus::Loaded)
    }

    /// 单字符标记，doctor 表格用。
    pub fn marker(&self) -> &'static str {
        match self {
            PluginStatus::Loaded => "OK",
            PluginStatus::Failed(_) => "FAIL",
            PluginStatus::Disabled => "OFF",
            PluginStatus::NotLoaded => "WARN",
        }
    }
}

/// 一次批量加载的结果汇总。
///
/// 三个列表的划分口径：
/// - `loaded`：真的拿到了可用的实例
/// - `failed`：尝试过但失败了（含缺必填配置、构造报错、能力不符）
/// - `skipped`：**没尝试**（配置 `enabled = false`，或压根没给配置）
///
/// 为什么 `skipped` 要单独列：它和 `failed` 的处置完全不同 ——
/// 前者是用户的意图，后者是事故。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct LoadReport {
    /// 加载成功的插件 id。
    pub loaded: Vec<String>,
    /// 失败：(id, 原因)。
    pub failed: Vec<(String, String)>,
    /// 被跳过的插件 id（配置禁用 / 未给配置）。
    pub skipped: Vec<String>,
}

impl LoadReport {
    /// 是否全绿（没有失败）。
    ///
    /// 注意跳过不算失败：一个只配了 LLM 的部署，别的插件全是 `skipped`，
    /// 那是正常形态。
    pub fn is_ok(&self) -> bool {
        self.failed.is_empty()
    }

    /// 参与加载的插件总数（load + fail + skip）。
    pub fn total(&self) -> usize {
        self.loaded.len() + self.failed.len() + self.skipped.len()
    }

    /// 一行摘要，启动日志用。
    pub fn summary(&self) -> String {
        format!(
            "插件 {} 个：成功 {} / 失败 {} / 跳过 {}",
            self.total(),
            self.loaded.len(),
            self.failed.len(),
            self.skipped.len()
        )
    }

    /// 把失败项拼成多行文本，启动日志 / doctor 用。
    pub fn failure_lines(&self) -> Vec<String> {
        self.failed
            .iter()
            .map(|(id, reason)| format!("{id}: {reason}"))
            .collect()
    }
}

/// 一个插件的信息快照（doctor 用）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PluginInfo {
    /// 插件 id。
    pub id: String,
    /// 版本。
    pub version: String,
    /// 说明。
    pub description: String,
    /// 能力分类。
    pub capability: PluginCapability,
    /// 当前状态。
    pub status: PluginStatus,
    /// 声明了几项配置。
    pub config_fields: usize,
}

impl PluginInfo {
    /// 一行状态描述，含失败原因。
    pub fn status_line(&self) -> String {
        match &self.status {
            PluginStatus::Loaded => "已加载".to_string(),
            PluginStatus::Failed(reason) => format!("加载失败: {reason}"),
            PluginStatus::Disabled => "已禁用".to_string(),
            PluginStatus::NotLoaded => "未加载".to_string(),
        }
    }
}

// ---------------------------------------------------------------------------
// 注册表
// ---------------------------------------------------------------------------

/// 插件注册表。`Clone` 便宜（内部全是 `Arc`），可以随意传。
#[derive(Clone)]
pub struct PluginRegistry {
    /// 已注册的插件工厂，按 id 索引。用 `BTreeMap` 保证 `list()` 顺序稳定。
    plugins: Arc<RwLock<BTreeMap<String, Arc<dyn BrainPlugin>>>>,
    /// 已加载的实例。
    instances: Arc<RwLock<HashMap<String, PluginInstance>>>,
    /// 每个插件的状态。
    status: Arc<RwLock<HashMap<String, PluginStatus>>>,
}

impl std::fmt::Debug for PluginRegistry {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // 不打印实例（trait object 不 Debug），只打印「注册了什么、什么状态」
        let plugins = self.plugins.read().map(|p| p.len()).unwrap_or(0);
        let loaded = self.instances.read().map(|i| i.len()).unwrap_or(0);
        f.debug_struct("PluginRegistry")
            .field("registered", &plugins)
            .field("loaded", &loaded)
            .finish()
    }
}

impl Default for PluginRegistry {
    fn default() -> Self {
        Self::new()
    }
}

impl PluginRegistry {
    /// 空注册表。
    pub fn new() -> Self {
        Self {
            plugins: Arc::new(RwLock::new(BTreeMap::new())),
            instances: Arc::new(RwLock::new(HashMap::new())),
            status: Arc::new(RwLock::new(HashMap::new())),
        }
    }

    // -----------------------------------------------------------------------
    // 注册
    // -----------------------------------------------------------------------

    /// 注册一个插件。
    ///
    /// 同 id 重复注册 = **覆盖**（后注册的赢），并把状态重置为
    /// [`PluginStatus::NotLoaded`] —— 因为旧实例是用旧工厂造的，
    /// 留着它会让「我明明换了实现」变成一件查不出来的怪事。
    pub fn register(&self, plugin: Arc<dyn BrainPlugin>) {
        let id = plugin.id().to_string();

        // 覆盖时先摘掉旧实例：见上面的理由
        if let Ok(mut instances) = self.instances.write() {
            instances.remove(&id);
        }
        if let Ok(mut status) = self.status.write() {
            status.insert(id.clone(), PluginStatus::NotLoaded);
        }
        if let Ok(mut plugins) = self.plugins.write() {
            plugins.insert(id, plugin);
        }
    }

    /// 是否注册过这个 id。
    pub fn contains(&self, id: &str) -> bool {
        self.plugins
            .read()
            .map(|p| p.contains_key(id))
            .unwrap_or(false)
    }

    /// 装入一个**已在外部构造好**的实例。
    ///
    /// # 为什么注册表需要这条路径
    ///
    /// 有些能力依赖的是**运行时对象**而不是配置：记忆召回要一个
    /// `MemoryStore` / `MemoryIndex`，工具执行要一个连上执行部的
    /// `ToolDispatcher`。这些东西无法从 TOML 写出来 ——
    /// 只有装配方知道怎么建、建成什么。
    ///
    /// 若只提供「配置 → 实例」一条路，这类插件就只能永远 `Failed`，
    /// 而真实部署里它们恰恰是最常用的两个。所以补这条：
    /// 装配方把建好的实例交进来，注册表只负责登记元数据 + 状态。
    ///
    /// # 与 [`Self::load`] 的关系
    ///
    /// `load` 走的是插件自己的工厂；`install` 走的是调用方给的现成对象。
    /// 两者最终落在同一张 `instances` 表里，所以 `get` / `first_of`
    /// 对两条路径完全无差别 —— 取用方不需要知道它是怎么来的。
    ///
    /// 同 id 重复 `install` = 覆盖（与 `register` 语义一致）。
    pub fn install(&self, plugin: Arc<dyn BrainPlugin>, instance: PluginInstance) -> Result<()> {
        let id = plugin.id().to_string();

        // 校验类别一致：装配方搞错了也得当场报，与 `load` 同一套规矩
        let declared = plugin.capability();
        let actual = instance.capability();
        if declared != actual {
            let reason = format!("能力不符：声明 {declared}，实例是 {actual}");
            self.set_status(&id, PluginStatus::Failed(reason.clone()));
            return Err(BrainError::Config(format!("插件 `{id}` {reason}")));
        }

        if let Ok(mut instances) = self.instances.write() {
            instances.insert(id.clone(), instance);
        }
        if let Ok(mut plugins) = self.plugins.write() {
            plugins.insert(id.clone(), plugin);
        }
        self.set_status(&id, PluginStatus::Loaded);
        Ok(())
    }

    /// 已注册的插件数量。
    pub fn len(&self) -> usize {
        self.plugins.read().map(|p| p.len()).unwrap_or(0)
    }

    /// 是否一个都没注册。
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    // -----------------------------------------------------------------------
    // 加载
    // -----------------------------------------------------------------------

    /// 按 id 加载一个插件。
    ///
    /// 失败路径（都记进 `status`，返回 `Err`）：
    /// 1. 未注册
    /// 2. 配置 `enabled = false` → 记 `Disabled`，返回 `Err`（调用方应视为跳过）
    /// 3. 缺必填项 → 记 `Failed`
    /// 4. 插件 `build` 报错 → 记 `Failed`
    /// 5. 交回的实例类别与声明不符 → 记 `Failed`（插件自己的 bug，必须抓）
    pub fn load(&self, id: &str, cfg: &PluginConfig) -> Result<()> {
        self.load_with_context(id, cfg, &PluginContext::new())
    }

    /// 带上下文加载。逻辑与 [`Self::load`] 相同，只是把上下文透传下去。
    pub fn load_with_context(
        &self,
        id: &str,
        cfg: &PluginConfig,
        ctx: &PluginContext,
    ) -> Result<()> {
        // 步骤 1：取工厂。锁在此处释放（`Arc` 已复制出来）。
        let plugin = {
            let plugins = self
                .plugins
                .read()
                .map_err(|_| BrainError::Config("插件表锁中毒".into()))?;
            plugins.get(id).cloned()
        };
        let plugin = plugin.ok_or_else(|| BrainError::Config(format!("插件 `{id}` 未注册")))?;

        // 步骤 2：禁用检查。放在最前面 —— 禁用是意图，不是失败，
        // 不该先跑一遍配置校验再告诉用户「其实你禁用了它」。
        if !cfg.enabled() {
            self.set_status(id, PluginStatus::Disabled);
            return Err(BrainError::Config(format!("插件 `{id}` 在配置里禁用")));
        }

        // 步骤 3：必填校验。在调用插件代码**之前**做，
        // 这样插件壳里忘了检查也不会漏网。
        let schema = plugin.config_schema();
        let scoped = cfg.clone().with_scope(id);
        let missing = scoped.missing_required(&schema);
        if !missing.is_empty() {
            let reason = format!("缺少必填配置项: {}", missing.join(", "));
            self.set_status(id, PluginStatus::Failed(reason.clone()));
            return Err(BrainError::Config(format!("插件 `{id}` {reason}")));
        }

        // 步骤 4：构造。
        let instance = match plugin.build_with_context(&scoped, ctx) {
            Ok(i) => i,
            Err(e) => {
                self.set_status(id, PluginStatus::Failed(e.to_string()));
                return Err(e);
            }
        };

        // 步骤 5：类别校验。声明 `Audio` 却交出 `Chat` 实例是插件 bug，
        // 必须在加载阶段抓出来，否则调用方 `first_of` 会拿到错的东西。
        let declared = plugin.capability();
        let actual = instance.capability();
        if declared != actual {
            let reason = format!("能力不符：声明 {declared}，实例是 {actual}");
            self.set_status(id, PluginStatus::Failed(reason.clone()));
            return Err(BrainError::Config(format!("插件 `{id}` {reason}")));
        }

        // 步骤 6：落库。
        if let Ok(mut instances) = self.instances.write() {
            instances.insert(id.to_string(), instance);
        }
        self.set_status(id, PluginStatus::Loaded);
        Ok(())
    }

    /// 加载所有已注册的插件。
    ///
    /// **永远成功**：失败信息进 [`LoadReport`]。理由见模块文档。
    ///
    /// 配置里没出现的插件按 `skipped` 处理（不是 `failed`）：
    /// 「没配」与「配错」是两件事，前者通常意味着用户不想要这个能力。
    pub fn load_all(&self, configs: &HashMap<String, PluginConfig>) -> LoadReport {
        self.load_all_with_context(configs, &PluginContext::new())
    }

    /// 带上下文加载全部。
    pub fn load_all_with_context(
        &self,
        configs: &HashMap<String, PluginConfig>,
        ctx: &PluginContext,
    ) -> LoadReport {
        let mut report = LoadReport::default();

        // 先拷出 id 列表再遍历：加载过程会写 `plugins` 之外的锁，
        // 但万一将来有人在 build 里注册新插件，持锁遍历就会死锁。
        let ids: Vec<String> = match self.plugins.read() {
            Ok(p) => p.keys().cloned().collect(),
            Err(_) => {
                report.failed.push((
                    "<registry>".to_string(),
                    "插件表锁中毒".to_string(),
                ));
                return report;
            }
        };

        for id in ids {
            let Some(cfg) = configs.get(&id) else {
                // 没给配置 → 跳过。状态保持 NotLoaded，doctor 会显示「未加载」。
                report.skipped.push(id);
                continue;
            };
            if !cfg.enabled() {
                self.set_status(&id, PluginStatus::Disabled);
                report.skipped.push(id);
                continue;
            }
            match self.load_with_context(&id, cfg, ctx) {
                Ok(()) => report.loaded.push(id),
                Err(e) => report.failed.push((id, e.to_string())),
            }
        }

        report
    }

    // -----------------------------------------------------------------------
    // 取用
    // -----------------------------------------------------------------------

    /// 取某个已加载的实例（克隆：内部是 `Arc`）。
    pub fn get(&self, id: &str) -> Option<PluginInstance> {
        self.instances.read().ok()?.get(id).cloned()
    }

    /// 按能力取第一个已加载的实例。
    ///
    /// 「第一个」的定义：id 字典序最小的那个（`BTreeMap` 保证）。
    /// 为什么不用注册顺序：注册顺序取决于 `register_all` 的调用次序，
    /// 那是个实现细节；字典序至少是**可预测且可复现**的，
    /// 排查「为什么用了这个而不是那个」时能算得出来。
    ///
    /// 需要显式选择哪个时，用 [`Self::get`] 按 id 取，别依赖这里的顺序。
    pub fn first_of(&self, cap: PluginCapability) -> Option<PluginInstance> {
        let instances = self.instances.read().ok()?;
        let mut candidates: Vec<(&String, &PluginInstance)> = instances
            .iter()
            .filter(|(_, inst)| inst.capability() == cap)
            .collect();
        candidates.sort_by_key(|(id, _)| id.as_str());
        candidates.first().map(|(_, inst)| (*inst).clone())
    }

    /// 按能力列出所有已加载的 id（字典序）。doctor / 多后端装配用。
    pub fn ids_of(&self, cap: PluginCapability) -> Vec<String> {
        let Ok(instances) = self.instances.read() else {
            return Vec::new();
        };
        let mut ids: Vec<String> = instances
            .iter()
            .filter(|(_, inst)| inst.capability() == cap)
            .map(|(id, _)| id.clone())
            .collect();
        ids.sort();
        ids
    }

    /// 是否至少有一个该能力的实例可用。
    pub fn has(&self, cap: PluginCapability) -> bool {
        self.first_of(cap).is_some()
    }

    // -----------------------------------------------------------------------
    // 状态
    // -----------------------------------------------------------------------

    /// 关掉一个插件：摘掉实例 + 状态置 `Disabled`。
    ///
    /// 之后 `get` 返回 `None`，但 `list()` 仍能看到它（状态是 Disabled）——
    /// 「曾经有、现在关了」这个信息必须保留，否则 doctor 会显示成「没注册」。
    pub fn disable(&self, id: &str) {
        if let Ok(mut instances) = self.instances.write() {
            instances.remove(id);
        }
        // 只对注册过的 id 改状态：对不存在的 id 凭空造一条 Disabled
        // 会让 `list()` 出现幽灵条目。
        if self.contains(id) {
            self.set_status(id, PluginStatus::Disabled);
        }
    }

    /// 查一个插件的状态。
    pub fn status_of(&self, id: &str) -> Option<PluginStatus> {
        self.status.read().ok()?.get(id).cloned()
    }

    /// 列出所有已注册插件及其状态（doctor 用）。
    ///
    /// 顺序：id 字典序（`BTreeMap`）。doctor 输出因此可以跨次对比。
    pub fn list(&self) -> Vec<PluginInfo> {
        let Ok(plugins) = self.plugins.read() else {
            return Vec::new();
        };
        let status = self.status.read().ok();

        plugins
            .iter()
            .map(|(id, p)| {
                let st = status
                    .as_ref()
                    .and_then(|s| s.get(id).cloned())
                    .unwrap_or(PluginStatus::NotLoaded);
                PluginInfo {
                    id: id.clone(),
                    version: p.version().to_string(),
                    description: p.description().to_string(),
                    capability: p.capability(),
                    status: st,
                    config_fields: p.config_schema().len(),
                }
            })
            .collect()
    }

    /// 渲染 doctor 表格。返回多行文本，由调用方决定打印还是塞进响应。
    ///
    /// 格式固定宽度，便于人工扫视与 diff：
    /// ```text
    /// [OK]   llm-openai     0.1.0  ChatProvider    已加载
    /// [WARN] audio-local    0.1.0  Audio           未加载
    /// ```
    pub fn render_doctor(&self) -> String {
        let infos = self.list();
        if infos.is_empty() {
            return "（没有注册任何插件）".to_string();
        }

        let id_width = infos.iter().map(|i| i.id.len()).max().unwrap_or(0).max(4);
        let cap_width = PluginCapability::all()
            .iter()
            .map(|c| c.label().len())
            .max()
            .unwrap_or(0);

        let mut out = String::new();
        for info in &infos {
            out.push_str(&format!(
                "[{:<4}] {:<id_w$}  {:<7}  {:<cap_w$}  {}\n",
                info.status.marker(),
                info.id,
                info.version,
                info.capability.label(),
                info.status_line(),
                id_w = id_width,
                cap_w = cap_width,
            ));
        }
        // 末尾换行去掉，调用方 add 自己的排版
        out.pop();
        out
    }

    /// 内部：写状态。锁中毒时静默丢弃 —— 状态只是诊断信息，
    /// 为它 panic 会让「锁中毒」升级成「进程崩溃」。
    fn set_status(&self, id: &str, st: PluginStatus) {
        if let Ok(mut status) = self.status.write() {
            status.insert(id.to_string(), st);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::llm::Message;
    use crate::plugin::{ChatProvider, ConfigField};
    use async_trait::async_trait;
    use std::sync::atomic::{AtomicUsize, Ordering};

    // -----------------------------------------------------------------------
    // 测试用插件
    // -----------------------------------------------------------------------

    /// 只会回显的 chat 插件。`built` 记录被构造过几次（验证覆盖语义）。
    struct EchoPlugin {
        id: String,
        built: Arc<AtomicUsize>,
        fail: bool,
        schema: Vec<ConfigField>,
        cap: PluginCapability,
    }

    impl EchoPlugin {
        fn new(id: &str) -> Self {
            Self {
                id: id.to_string(),
                built: Arc::new(AtomicUsize::new(0)),
                fail: false,
                schema: Vec::new(),
                cap: PluginCapability::ChatProvider,
            }
        }

        fn with_required(mut self, key: &str) -> Self {
            self.schema.push(ConfigField::required(key, "测试必填"));
            self
        }

        fn failing(mut self) -> Self {
            self.fail = true;
            self
        }
    }

    struct Echo {
        model: String,
    }

    #[async_trait]
    impl ChatProvider for Echo {
        async fn chat(&self, messages: &[Message]) -> Result<String> {
            Ok(messages.last().map(|m| m.content.clone()).unwrap_or_default())
        }

        async fn chat_json_value(&self, messages: &[Message]) -> Result<serde_json::Value> {
            Ok(serde_json::json!({ "echo": self.chat(messages).await? }))
        }

        fn model(&self) -> String {
            self.model.clone()
        }
    }

    impl BrainPlugin for EchoPlugin {
        fn id(&self) -> &str {
            &self.id
        }
        fn version(&self) -> &str {
            "0.1.0"
        }
        fn description(&self) -> &str {
            "测试用回显插件"
        }
        fn capability(&self) -> PluginCapability {
            self.cap
        }
        fn config_schema(&self) -> Vec<ConfigField> {
            self.schema.clone()
        }
        fn build(&self, cfg: &PluginConfig) -> Result<PluginInstance> {
            self.built.fetch_add(1, Ordering::SeqCst);
            if self.fail {
                return Err(BrainError::Config("故意失败".into()));
            }
            Ok(PluginInstance::Chat(Arc::new(Echo {
                model: cfg.str_or("model", "echo-1"),
            })))
        }
    }

    /// 声明 Chat 但交出 Recall 实例的坏插件（验证能力校验）。
    struct MismatchPlugin;

    impl BrainPlugin for MismatchPlugin {
        fn id(&self) -> &str {
            "mismatch"
        }
        fn version(&self) -> &str {
            "0.1.0"
        }
        fn description(&self) -> &str {
            "声明与实例不符"
        }
        fn capability(&self) -> PluginCapability {
            PluginCapability::ChatProvider
        }
        fn build(&self, _cfg: &PluginConfig) -> Result<PluginInstance> {
            Ok(PluginInstance::Recall(Arc::new(
                crate::memory::NoopRecallBackend,
            )))
        }
    }

    fn ok_registry(ids: &[&str]) -> PluginRegistry {
        let r = PluginRegistry::new();
        for id in ids {
            r.register(Arc::new(EchoPlugin::new(id)));
        }
        r
    }

    fn configs(pairs: &[(&str, PluginConfig)]) -> HashMap<String, PluginConfig> {
        pairs
            .iter()
            .map(|(id, c)| (id.to_string(), c.clone()))
            .collect()
    }

    // -----------------------------------------------------------------------
    // 注册 / 查找
    // -----------------------------------------------------------------------

    #[test]
    fn register_and_get_by_id() {
        let r = ok_registry(&["llm-openai"]);
        assert!(r.contains("llm-openai"));
        assert_eq!(r.len(), 1);
        // 未加载前拿不到实例
        assert!(r.get("llm-openai").is_none());
        assert_eq!(r.status_of("llm-openai"), Some(PluginStatus::NotLoaded));
    }

    #[test]
    fn same_id_registration_overwrites() {
        let r = PluginRegistry::new();
        let first = Arc::new(EchoPlugin::new("dup"));
        let first_built = Arc::clone(&first.built);
        r.register(first);
        r.load("dup", &PluginConfig::new()).unwrap();
        assert_eq!(first_built.load(Ordering::SeqCst), 1);

        // 换一个同 id 的插件重新注册
        let second = Arc::new(EchoPlugin::new("dup"));
        let second_built = Arc::clone(&second.built);
        r.register(second);

        // 旧实例必须被摘掉：新工厂还没加载，就不该还能 get 到东西
        assert!(r.get("dup").is_none());
        assert_eq!(r.status_of("dup"), Some(PluginStatus::NotLoaded));
        assert_eq!(r.len(), 1, "同 id 不该变成两条");

        // 再加载，走的是新工厂
        r.load("dup", &PluginConfig::new()).unwrap();
        assert_eq!(second_built.load(Ordering::SeqCst), 1);
        assert_eq!(first_built.load(Ordering::SeqCst), 1, "旧工厂不该再被调用");
    }

    #[test]
    fn first_of_finds_by_capability() {
        let r = ok_registry(&["a-chat", "b-chat"]);
        r.load_all(&configs(&[
            ("a-chat", PluginConfig::new()),
            ("b-chat", PluginConfig::new()),
        ]));
        let inst = r.first_of(PluginCapability::ChatProvider).unwrap();
        // 两个都加载了，取字典序第一个
        let chat = inst.as_chat().unwrap();
        assert_eq!(chat.model(), "echo-1");
        assert_eq!(r.ids_of(PluginCapability::ChatProvider), vec!["a-chat", "b-chat"]);
        // 没有该能力时返回 None
        assert!(r.first_of(PluginCapability::Audio).is_none());
        assert!(!r.has(PluginCapability::Audio));
    }

    #[test]
    fn first_of_is_deterministic_regardless_of_registration_order() {
        // 逆序注册，仍然取字典序第一个 —— 这是文档承诺的语义
        let r = PluginRegistry::new();
        r.register(Arc::new(EchoPlugin::new("z-last")));
        r.register(Arc::new(EchoPlugin::new("a-first")));
        r.load_all(&configs(&[
            ("z-last", PluginConfig::new()),
            ("a-first", PluginConfig::new()),
        ]));
        assert_eq!(r.ids_of(PluginCapability::ChatProvider)[0], "a-first");
    }

    // -----------------------------------------------------------------------
    // 加载与失败隔离
    // -----------------------------------------------------------------------

    #[test]
    fn load_fails_on_missing_required_without_blocking_others() {
        let r = PluginRegistry::new();
        r.register(Arc::new(
            EchoPlugin::new("needs-key").with_required("api_key"),
        ));
        r.register(Arc::new(EchoPlugin::new("no-config-needed")));

        let report = r.load_all(&configs(&[
            // 缺 api_key
            ("needs-key", PluginConfig::new()),
            ("no-config-needed", PluginConfig::new()),
        ]));

        assert_eq!(report.failed.len(), 1);
        assert_eq!(report.failed[0].0, "needs-key");
        assert!(
            report.failed[0].1.contains("api_key"),
            "原因里要点名缺哪个键: {}",
            report.failed[0].1
        );
        // 关键：另一个照常加载
        assert_eq!(report.loaded, vec!["no-config-needed"]);
        assert!(r.get("needs-key").is_none());
        assert!(r.get("no-config-needed").is_some());
        assert!(!report.is_ok());
    }

    #[test]
    fn load_fails_when_build_errors() {
        let r = PluginRegistry::new();
        r.register(Arc::new(EchoPlugin::new("boom").failing()));
        let report = r.load_all(&configs(&[("boom", PluginConfig::new())]));
        assert_eq!(report.failed.len(), 1);
        assert!(report.failed[0].1.contains("故意失败"));
        assert!(matches!(
            r.status_of("boom"),
            Some(PluginStatus::Failed(_))
        ));
    }

    #[test]
    fn load_rejects_capability_mismatch() {
        // 插件声明 Chat、交出 Recall —— 必须在加载阶段抓出来
        let r = PluginRegistry::new();
        r.register(Arc::new(MismatchPlugin));
        let report = r.load_all(&configs(&[("mismatch", PluginConfig::new())]));
        assert_eq!(report.failed.len(), 1);
        assert!(report.failed[0].1.contains("能力不符"), "{}", report.failed[0].1);
        assert!(r.get("mismatch").is_none());
    }

    #[test]
    fn load_all_summarizes_three_buckets() {
        let r = PluginRegistry::new();
        r.register(Arc::new(EchoPlugin::new("good")));
        r.register(Arc::new(EchoPlugin::new("bad").failing()));
        r.register(Arc::new(EchoPlugin::new("off")));
        r.register(Arc::new(EchoPlugin::new("unconfigured")));

        let report = r.load_all(&configs(&[
            ("good", PluginConfig::new()),
            ("bad", PluginConfig::new()),
            ("off", PluginConfig::new().with_enabled(false)),
            // "unconfigured" 故意不给配置
        ]));

        assert_eq!(report.loaded, vec!["good"]);
        assert_eq!(report.failed.len(), 1);
        assert_eq!(report.failed[0].0, "bad");
        assert_eq!(report.skipped, vec!["off", "unconfigured"]);
        assert_eq!(report.total(), 4);
        assert!(report.summary().contains("成功 1"), "{}", report.summary());
        // 禁用的标记为 Disabled，未给配置的保持 NotLoaded
        assert_eq!(r.status_of("off"), Some(PluginStatus::Disabled));
        assert_eq!(r.status_of("unconfigured"), Some(PluginStatus::NotLoaded));
    }

    #[test]
    fn load_unregistered_plugin_errors() {
        let r = PluginRegistry::new();
        let err = r.load("ghost", &PluginConfig::new()).unwrap_err();
        assert!(err.to_string().contains("未注册"));
    }

    #[test]
    fn load_all_is_ok_when_everything_skipped() {
        // 只配了一个插件、其它全跳过的部署是正常形态
        let r = PluginRegistry::new();
        r.register(Arc::new(EchoPlugin::new("a")));
        r.register(Arc::new(EchoPlugin::new("b")));
        let report = r.load_all(&configs(&[("a", PluginConfig::new())]));
        assert!(report.is_ok());
        assert_eq!(report.skipped, vec!["b"]);
    }

    // -----------------------------------------------------------------------
    // 禁用
    // -----------------------------------------------------------------------

    #[test]
    fn disable_removes_instance_but_keeps_visibility() {
        let r = ok_registry(&["p"]);
        r.load("p", &PluginConfig::new()).unwrap();
        assert!(r.get("p").is_some());

        r.disable("p");
        assert!(r.get("p").is_none(), "禁用后不该再拿得到实例");
        assert!(r.first_of(PluginCapability::ChatProvider).is_none());
        // 但 list 仍要能看到它 —— 「曾经有、现在关了」必须保留
        let infos = r.list();
        assert_eq!(infos.len(), 1);
        assert_eq!(infos[0].status, PluginStatus::Disabled);
    }

    #[test]
    fn disable_unknown_id_creates_no_phantom_entry() {
        let r = ok_registry(&["real"]);
        r.disable("ghost");
        assert_eq!(r.list().len(), 1, "不该凭空多出一条");
    }

    // -----------------------------------------------------------------------
    // 列表与 doctor
    // -----------------------------------------------------------------------

    #[test]
    fn list_reports_status_and_metadata() {
        let r = PluginRegistry::new();
        r.register(Arc::new(
            EchoPlugin::new("declared").with_required("api_key"),
        ));
        r.load_all(&configs(&[("declared", PluginConfig::new())]));

        let infos = r.list();
        assert_eq!(infos.len(), 1);
        let info = &infos[0];
        assert_eq!(info.id, "declared");
        assert_eq!(info.version, "0.1.0");
        assert_eq!(info.capability, PluginCapability::ChatProvider);
        assert_eq!(info.config_fields, 1);
        assert!(matches!(info.status, PluginStatus::Failed(_)));
        assert!(info.status_line().contains("加载失败"));
    }

    #[test]
    fn doctor_renders_markers() {
        let r = PluginRegistry::new();
        r.register(Arc::new(EchoPlugin::new("ok-one")));
        r.register(Arc::new(EchoPlugin::new("off-one")));
        r.load_all(&configs(&[
            ("ok-one", PluginConfig::new()),
            ("off-one", PluginConfig::new().with_enabled(false)),
        ]));

        let out = r.render_doctor();
        assert!(out.contains("[OK  ]"), "{out}");
        assert!(out.contains("[OFF ]"), "{out}");
        assert!(out.contains("ChatProvider"), "{out}");
        assert!(out.contains("ok-one"), "{out}");
    }

    #[test]
    fn doctor_handles_empty_registry() {
        assert!(PluginRegistry::new().render_doctor().contains("没有注册"));
    }

    #[test]
    fn status_markers_are_stable() {
        assert_eq!(PluginStatus::Loaded.marker(), "OK");
        assert_eq!(PluginStatus::Failed("x".into()).marker(), "FAIL");
        assert_eq!(PluginStatus::Disabled.marker(), "OFF");
        assert_eq!(PluginStatus::NotLoaded.marker(), "WARN");
        assert!(PluginStatus::Loaded.is_usable());
        assert!(!PluginStatus::NotLoaded.is_usable());
    }

    #[test]
    fn registry_clone_shares_state() {
        // Clone 只是加引用计数：两个句柄必须看到同一份数据，
        // 否则「装配方拿一个、doctor 拿另一个」会读到不一致的状态
        let r = ok_registry(&["shared"]);
        let r2 = r.clone();
        r.load("shared", &PluginConfig::new()).unwrap();
        assert!(r2.get("shared").is_some());
        assert_eq!(r2.len(), 1);
    }
}

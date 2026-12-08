//! 插件启用状态的热切换。
//!
//! # 语义：任务边界同步
//!
//! 一个插件从「启用」改成「禁用」，**不影响正在跑的任务** ——
//! 那个任务在开始时已经拿走了自己的快照。改动**立即**对下一个
//! 开始的任务生效（不需要等正在跑的结束）。
//!
//! 详见 `docs/internal/PLUGIN-HOT-SWITCH.md`。
//!
//! # 为什么需要它
//!
//! 插件状态如果只在进程启动时读一次：
//!
//! - 长驻进程永远看不到配置变更 → 用户改了没反应
//! - 想生效只能重启 → 等于没做热更新
//!
//! 如果每次请求都重新读：
//!
//! - 一轮对话跑到一半（决策 → 执行 → 汇总），中途插件变了
//! - 前半段用了 A 的能力，后半段 A 没了
//! - 行为不一致，且难复现（取决于用户点禁用的瞬间）
//!
//! 所以：**一轮任务是事务，插件集在事务内不变。**
//!
//! # 为什么用 epoch 而不是比较内容
//!
//! 内容比较要遍历整张表；epoch 一次原子读就够。而且「改过又改回来」
//! 用内容是看不出变化的，epoch 能。

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;

use arc_swap::ArcSwap;

/// 一份插件启用状态的快照。
///
/// # 为什么是独立类型而不是直接用 `HashMap`
///
/// 「这是某个任务开始时锁定的那份」这个含义必须写在类型上。
/// 用裸 `HashMap` 会让「这是最新配置还是任务快照」在代码里看不出来，
/// 而那正是最容易搞错的地方。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PluginSet {
    /// 插件 id → 是否启用。
    enabled: HashMap<String, bool>,
    /// 取这份快照时的配置版本。仅用于诊断与测试断言。
    epoch: u64,
}

impl PluginSet {
    /// 空集合：所有插件都当作「未显式启用」。
    pub fn empty() -> Self {
        Self {
            enabled: HashMap::new(),
            epoch: 0,
        }
    }

    /// 从映射构造。
    pub fn from_map(enabled: HashMap<String, bool>, epoch: u64) -> Self {
        Self { enabled, epoch }
    }

    /// 某个插件是否启用。
    ///
    /// # 为什么缺省是「不启用」而不是「启用」
    ///
    /// 白名单语义：只有显式启用的才生效。原因是插件会带来能力
    /// （能跑命令、能读文件），默认可用的风险大于便利。
    ///
    /// 内置插件的「默认启用」由配置生成时显式写入，不靠这里的缺省。
    pub fn is_enabled(&self, id: &str) -> bool {
        self.enabled.get(id).copied().unwrap_or(false)
    }

    /// 有多少个插件处于启用状态。
    pub fn enabled_count(&self) -> usize {
        self.enabled.values().filter(|v| **v).count()
    }

    /// 总条目数（含禁用的）。
    pub fn len(&self) -> usize {
        self.enabled.len()
    }

    pub fn is_empty(&self) -> bool {
        self.enabled.is_empty()
    }

    /// 这份快照的版本。
    pub fn epoch(&self) -> u64 {
        self.epoch
    }

    /// 全部插件 id（含禁用的）。
    ///
    /// # 为什么需要它
    ///
    /// 任务登记「我用了哪些插件」时，要按「快照里有哪些」去过滤 ——
    /// 直接拿 `is_enabled` 逐个别名查询做不到「枚举」。
    pub fn all_ids(&self) -> Vec<String> {
        let mut ids: Vec<String> = self.enabled.keys().cloned().collect();
        ids.sort();
        ids
    }

    /// 按这份快照过滤插件 id 列表，只留启用的。
    pub fn filter_enabled<I, S>(&self, ids: I) -> Vec<String>
    where
        I: IntoIterator<Item = S>,
        S: AsRef<str>,
    {
        ids.into_iter()
            .filter(|id| self.is_enabled(id.as_ref()))
            .map(|s| s.as_ref().to_string())
            .collect()
    }
}

/// 插件启用状态的权威来源。
///
/// 改它不影响正在跑的任务；下一个开始的任务会看到新值。
pub struct PluginSwitches {
    /// 当前启用状态。
    ///
    /// 用 `ArcSwap` 而不是 `RwLock`：读极频繁（每个任务边界一次 +
    /// 诊断查询），写极少（用户点一下）。`ArcSwap` 的读是无锁的原子指针。
    state: ArcSwap<HashMap<String, bool>>,
    /// 配置版本。每次改都 +1。
    epoch: AtomicU64,
}

impl Default for PluginSwitches {
    fn default() -> Self {
        Self::new()
    }
}

impl PluginSwitches {
    pub fn new() -> Self {
        Self {
            state: ArcSwap::from_pointee(HashMap::new()),
            epoch: AtomicU64::new(0),
        }
    }

    /// 用初始状态构造。
    pub fn with_map(map: HashMap<String, bool>) -> Self {
        Self {
            state: ArcSwap::from_pointee(map),
            epoch: AtomicU64::new(1),
        }
    }

    /// 取一份快照给本轮任务用。
    ///
    /// 返回的快照在整个任务期间不变。
    ///
    /// # 为什么 epoch 与 state 要一起读
    ///
    /// 分两次读会出现「拿到旧 state + 新 epoch」的撕裂。这里的做法是
    /// 先读 epoch 再读 state —— 如果中间有人改，我们会拿到「旧 epoch +
    /// 新 state」，那是**偏保守**的方向（认为配置改过），
    /// 反过来（新 epoch + 旧 state）会让调用方误以为状态是新的。
    pub fn snapshot(&self) -> PluginSet {
        // 先读 epoch：若期间有写入，后面的 state 可能更新，但 epoch
        // 偏小 —— 调用方只会以为「没变」，而它的 state 实际是新的，
        // 行为上等价于「变更发生在这次快照之后」，可接受。
        let epoch = self.epoch.load(Ordering::Acquire);
        let state = self.state.load_full();
        PluginSet::from_map((*state).clone(), epoch)
    }

    /// 设置一个插件的启用状态。
    ///
    /// 正在跑的任务不受影响（它们持有自己的快照）。
    pub fn set(&self, id: impl Into<String>, enabled: bool) {
        // 先落成 String：rcu 的闭包可能被调用多次（重试），
        // 直接在里面 `id.clone()` 会因为 `impl Into<String>` 没有被 Clone 而失败。
        let id = id.into();
        // 用 rcu 而不是 load+store：并发的两次 set 不会互相覆盖。
        self.state.rcu(|old| {
            let mut next = (**old).clone();
            next.insert(id.clone(), enabled);
            Arc::new(next)
        });
        self.epoch.fetch_add(1, Ordering::Release);
    }

    /// 批量设置。整批只 +1 版本 —— 一次「保存设置」是一个逻辑变更。
    pub fn set_many(&self, changes: impl IntoIterator<Item = (String, bool)>) {
        let changes: Vec<(String, bool)> = changes.into_iter().collect();
        if changes.is_empty() {
            return;
        }
        self.state.rcu(|old| {
            let mut next = (**old).clone();
            for (k, v) in &changes {
                next.insert(k.clone(), *v);
            }
            Arc::new(next)
        });
        self.epoch.fetch_add(1, Ordering::Release);
    }

    /// 整体替换（从配置文件读出来的那份）。
    ///
    /// # 为什么它与 `set_many` 不同
    ///
    /// `set_many` 是增量（只改给出的几个），`replace` 是全量（没提到的
    /// 就等于删掉）。从配置文件重载用后者 —— 文件里删掉一个插件，
    /// 内存里也该消失。
    pub fn replace(&self, map: HashMap<String, bool>) {
        self.state.store(Arc::new(map));
        self.epoch.fetch_add(1, Ordering::Release);
    }

    /// 当前版本号。
    pub fn epoch(&self) -> u64 {
        self.epoch.load(Ordering::Acquire)
    }

    /// 当前状态（最新，不是某个任务的快照）。
    ///
    /// 只用于诊断展示，**不要**拿它驱动一个任务的装配 ——
    /// 那会引入「跑到一半插件变了」的问题。任务用 [`Self::snapshot`]。
    pub fn current(&self) -> PluginSet {
        self.snapshot()
    }
}

/// 一个正在跑的任务持有的快照。
///
/// # 为什么要有这个类型
///
/// 它的存在是为了让「任务结束时同步」这件事在类型上显式：
/// 任务拿到 `TurnGuard`，结束时调 `finish()`。忘记调 `finish()`
/// 不会导致正确性问题（快照本来就只在任务内有效），但会丢掉诊断信息。
pub struct TurnGuard {
    /// 本轮锁定用的快照。
    snapshot: PluginSet,
    /// 任务开始时的 epoch。
    started_epoch: u64,
    /// 用于结束时读最新状态。
    switches: Arc<PluginSwitches>,
    /// 任务标识（诊断用）。
    label: String,
}

impl TurnGuard {
    /// 本轮生效的插件快照。**整个任务期间不变。**
    pub fn plugins(&self) -> &PluginSet {
        &self.snapshot
    }

    /// 某个插件本轮是否启用。
    pub fn is_enabled(&self, id: &str) -> bool {
        self.snapshot.is_enabled(id)
    }

    /// 任务结束时调用。返回「本轮之后应该用的状态」。
    ///
    /// # 为什么返回最新状态而不是就地把 `self` 改掉
    ///
    /// 本轮的快照已经用完了，改它没有意义（没有任何代码还会读它）。
    /// 返回最新的那份，让调用方决定是「下一个任务用」还是「打印出来」。
    ///
    /// # 为什么要报告「期间变过没有」
    ///
    /// 用户可能在任务进行中改了设置。告诉调用方「变过」能：
    /// - 让日志里能对上「这轮用了旧配置，因为跑的时候你改了」
    /// - 让界面提示「设置已保存，下一轮生效」
    pub fn finish(self) -> TurnOutcome {
        let latest = self.switches.snapshot();
        TurnOutcome {
            label: self.label,
            started_epoch: self.started_epoch,
            ended_epoch: latest.epoch(),
            changed_during_turn: latest.epoch() != self.started_epoch,
            latest,
        }
    }
}

/// 一轮任务结束后的同步结果。
#[derive(Debug, Clone)]
pub struct TurnOutcome {
    /// 任务标识。
    pub label: String,
    /// 开始时的配置版本。
    pub started_epoch: u64,
    /// 结束时的配置版本。
    pub ended_epoch: u64,
    /// 任务进行期间配置是否变过。
    ///
    /// # 为什么这个信息值得单独一个字段
    ///
    /// 用户看到「我这轮怎么用了被禁用的插件」时，这个字段能直接回答：
    /// 因为你是在它跑起来之后才禁用的。没有它，那种疑惑只能靠猜。
    pub changed_during_turn: bool,
    /// 最新的插件状态（下一个任务用它）。
    pub latest: PluginSet,
}

impl PluginSwitches {
    /// 为一个新任务取快照，拿到一个 guard。
    ///
    /// 任务结束时要调 [`TurnGuard::finish`]。
    pub fn begin_turn(self: &Arc<Self>, label: impl Into<String>) -> TurnGuard {
        let snapshot = self.snapshot();
        TurnGuard {
            started_epoch: snapshot.epoch(),
            snapshot,
            switches: Arc::clone(self),
            label: label.into(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn map(pairs: &[(&str, bool)]) -> HashMap<String, bool> {
        pairs.iter().map(|(k, v)| ((*k).into(), *v)).collect()
    }

    #[test]
    fn empty_set_disables_everything() {
        // 缺省不启用：插件带来能力，默认可用的风险大于便利。
        let s = PluginSet::empty();
        assert!(!s.is_enabled("anything"));
        assert_eq!(s.enabled_count(), 0);
        assert!(s.is_empty());
    }

    #[test]
    fn set_and_read() {
        let sw = PluginSwitches::new();
        sw.set("tools-builtin", true);
        sw.set("recall-vector", false);
        let s = sw.snapshot();
        assert!(s.is_enabled("tools-builtin"));
        assert!(!s.is_enabled("recall-vector"));
        assert!(!s.is_enabled("never-mentioned"));
    }

    #[test]
    fn set_bumps_epoch() {
        let sw = PluginSwitches::new();
        let e0 = sw.epoch();
        sw.set("a", true);
        assert_eq!(sw.epoch(), e0 + 1);
        sw.set("b", true);
        assert_eq!(sw.epoch(), e0 + 2);
    }

    #[test]
    fn set_many_bumps_epoch_once() {
        // 一次「保存设置」是一个逻辑变更，不该让版本号跳好几次。
        let sw = PluginSwitches::new();
        let e0 = sw.epoch();
        sw.set_many(vec![
            ("a".to_string(), true),
            ("b".to_string(), true),
            ("c".to_string(), false),
        ]);
        assert_eq!(sw.epoch(), e0 + 1);
    }

    #[test]
    fn set_many_empty_does_not_bump() {
        let sw = PluginSwitches::new();
        let e0 = sw.epoch();
        sw.set_many(Vec::new());
        assert_eq!(sw.epoch(), e0, "空变更不该动版本号");
    }

    #[test]
    fn replace_drops_unmentioned() {
        let sw = PluginSwitches::with_map(map(&[("a", true), ("b", true)]));
        sw.replace(map(&[("a", true)]));
        let s = sw.snapshot();
        assert!(s.is_enabled("a"));
        assert!(!s.is_enabled("b"), "文件里删掉的插件内存里也该消失");
    }

    // -----------------------------------------------------------------------
    // 核心语义：任务边界同步
    // -----------------------------------------------------------------------

    #[test]
    fn disabling_during_turn_does_not_affect_running_turn() {
        // 这是整个设计的核心断言。
        let sw = Arc::new(PluginSwitches::with_map(map(&[("plugin-a", true)])));

        // agent1 开始：此刻 A 启用
        let turn1 = sw.begin_turn("agent1");
        assert!(turn1.is_enabled("plugin-a"));

        // 用户在使用中禁用 A
        sw.set("plugin-a", false);

        // agent1 仍认为 A 启用 —— 它已经锁定了
        assert!(
            turn1.is_enabled("plugin-a"),
            "跑到一半的插件状态不该被改"
        );

        // 但下一个任务看到的是禁用
        let turn2 = sw.begin_turn("agent2");
        assert!(!turn2.is_enabled("plugin-a"), "新任务该看到新状态");
    }

    #[test]
    fn finish_reports_change_during_turn() {
        let sw = Arc::new(PluginSwitches::with_map(map(&[("a", true)])));
        let turn = sw.begin_turn("t1");
        sw.set("a", false);
        let out = turn.finish();
        assert!(
            out.changed_during_turn,
            "期间改过配置必须被报告出来"
        );
        assert_eq!(out.latest.epoch(), sw.epoch());
    }

    #[test]
    fn finish_reports_no_change_when_untouched() {
        let sw = Arc::new(PluginSwitches::with_map(map(&[("a", true)])));
        let turn = sw.begin_turn("t1");
        let out = turn.finish();
        assert!(!out.changed_during_turn);
    }

    #[test]
    fn finish_returns_latest_state() {
        let sw = Arc::new(PluginSwitches::with_map(map(&[("a", true), ("b", true)])));
        let turn = sw.begin_turn("t1");
        sw.set("a", false);
        let out = turn.finish();
        assert!(!out.latest.is_enabled("a"), "同步后该看到禁用");
        assert!(out.latest.is_enabled("b"));
    }

    #[test]
    fn two_concurrent_turns_are_isolated() {
        let sw = Arc::new(PluginSwitches::with_map(map(&[("a", true)])));
        let t1 = sw.begin_turn("agent1");
        let t2 = sw.begin_turn("agent2");

        // 两个都看到启用
        assert!(t1.is_enabled("a"));
        assert!(t2.is_enabled("a"));

        // 中途禁用
        sw.set("a", false);

        // 两个都还看到启用（各自的快照）
        assert!(t1.is_enabled("a"));
        assert!(t2.is_enabled("a"));

        // 第三个看到禁用
        assert!(!sw.begin_turn("agent3").is_enabled("a"));
    }

    #[test]
    fn reenabling_between_turns_is_visible() {
        let sw = Arc::new(PluginSwitches::with_map(map(&[("a", true)])));

        sw.set("a", false);
        assert!(!sw.begin_turn("t1").is_enabled("a"));

        sw.set("a", true);
        assert!(sw.begin_turn("t2").is_enabled("a"));
    }

    #[test]
    fn epoch_change_detected_even_when_value_restored() {
        // 改过去再改回来：内容一样，但版本变了 —— 说明「用户确实动过」。
        let sw = Arc::new(PluginSwitches::with_map(map(&[("a", true)])));
        let turn = sw.begin_turn("t1");
        sw.set("a", false);
        sw.set("a", true);
        let out = turn.finish();
        assert!(
            out.changed_during_turn,
            "值改回来了也算变过 —— epoch 能看出，内容比较看不出"
        );
    }

    // -----------------------------------------------------------------------
    // 过滤
    // -----------------------------------------------------------------------

    #[test]
    fn filter_enabled_keeps_only_enabled() {
        let s = PluginSet::from_map(map(&[("a", true), ("b", false), ("c", true)]), 1);
        let kept = s.filter_enabled(["a", "b", "c", "d"]);
        assert_eq!(kept, vec!["a".to_string(), "c".to_string()]);
    }

    #[test]
    fn filter_enabled_empty_input() {
        let s = PluginSet::from_map(map(&[("a", true)]), 1);
        assert!(s.filter_enabled(Vec::<String>::new()).is_empty());
    }

    #[test]
    fn enabled_count_counts_only_true() {
        let s = PluginSet::from_map(map(&[("a", true), ("b", false), ("c", true)]), 1);
        assert_eq!(s.enabled_count(), 2);
        assert_eq!(s.len(), 3);
    }

    // -----------------------------------------------------------------------
    // 并发
    // -----------------------------------------------------------------------

    #[test]
    fn concurrent_sets_do_not_lose_writes() {
        // `set` 用 rcu 而不是 load+store —— 并发的两次写不会互相覆盖。
        use std::sync::Arc as StdArc;
        use std::thread;

        let sw = StdArc::new(PluginSwitches::new());
        let mut handles = Vec::new();
        for i in 0..8 {
            let sw = StdArc::clone(&sw);
            handles.push(thread::spawn(move || {
                sw.set(format!("plugin-{i}"), true);
            }));
        }
        for h in handles {
            h.join().unwrap();
        }

        let s = sw.snapshot();
        assert_eq!(s.enabled_count(), 8, "并发写入不该丢");
    }

    #[test]
    fn snapshot_is_stable_across_reads() {
        // 同一份快照读两次结果一样（它是值，不是引用）。
        let sw = Arc::new(PluginSwitches::with_map(map(&[("a", true)])));
        let turn = sw.begin_turn("t");
        let first = turn.is_enabled("a");
        sw.set("a", false);
        let second = turn.is_enabled("a");
        assert_eq!(first, second);
    }
}

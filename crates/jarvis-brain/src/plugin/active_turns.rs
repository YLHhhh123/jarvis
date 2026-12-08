//! 运行中任务对插件的引用登记。
//!
//! # 这是「卸载保护」的基础设施
//!
//! 启用状态可以随时改（见 [`super::switches`]）—— 那只是个布尔值。
//! 但**卸载**一个插件会把它从注册表里摘掉，正在跑的任务手里的
//! `Arc<dyn ...>` 就指向了一个「注册表里不存在」的东西。
//!
//! 那本身不会崩（`Arc` 让对象活着），但会制造一个更糟的状态：
//!
//! - 任务还在用插件 X 的能力
//! - 注册表里已经没有 X 了
//! - `doctor` 显示 X 不存在
//! - 用户以为它停用了，实际还在跑
//!
//! 所以卸载/替换必须先问一句：**有谁在用？**
//!
//! # 什么时候允许卸载
//!
//! - 没有任务引用它 → 直接允许
//! - 有任务引用 → **拒绝**，并告诉用户哪些任务在用
//! - 用户坚持 → 先强制停止那些任务（[`crate::plugin::switches`] 的
//!   `abort` 那条路），再卸载
//!
//! 这与「禁用」的语义正好互补：
//!
//! | 操作 | 影响运行中的任务 | 需要停止任务吗 |
//! |------|------------------|----------------|
//! | 禁用 | 不影响（快照已锁） | 不需要 |
//! | 卸载 | 会让它的能力「凭空消失」 | **需要** |

use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex};

/// 一条「某任务正在用某插件」的登记。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PluginUse {
    /// 任务标识。
    pub turn: String,
    /// 插件 id。
    pub plugin: String,
}

/// 运行中的引用登记表。
///
/// # 为什么用 `Mutex<HashMap>` 而不是无锁结构
///
/// 写的频率是「每次任务开始/结束各一次」，读的频率是「每次卸载尝试一次」。
/// 两者都是低频，而这里需要**多字段一致性**（任务 → 它用了哪些插件），
/// 无锁结构要自己保证，不值得。
///
/// 与 `PluginSwitches` 的 `ArcSwap` 对比：那个是**每轮都读**的热路径，
/// 这个是边界操作。选择跟着访问频率走。
#[derive(Default)]
pub struct ActiveTurns {
    /// 任务 id → 它引用的插件 id 集合。
    inner: Mutex<HashMap<String, HashSet<String>>>,
}

impl ActiveTurns {
    pub fn new() -> Self {
        Self::default()
    }

    /// 登记一个任务开始，记下它用了哪些插件。
    ///
    /// # 为什么要记「用了哪些」而不是只记「有这个任务」
    ///
    /// 卸载插件 A 时，只有「用了 A 的任务」才该拦住。
    /// 只记「有哪些任务在跑」会拦住所有卸载 —— 那太粗，
    /// 用户会以为「只要有人在用就不能卸载任何东西」。
    pub fn begin(&self, turn: impl Into<String>, plugins: impl IntoIterator<Item = String>) {
        let turn = turn.into();
        let set: HashSet<String> = plugins.into_iter().collect();
        if let Ok(mut m) = self.inner.lock() {
            m.insert(turn, set);
        }
    }

    /// 任务结束，注销。
    pub fn end(&self, turn: &str) {
        if let Ok(mut m) = self.inner.lock() {
            m.remove(turn);
        }
    }

    /// 有哪些任务正在用这个插件。
    ///
    /// 返回排序后的任务 id，让拒绝信息可复现（不依赖 `HashSet` 的遍历顺序）。
    pub fn users_of(&self, plugin: &str) -> Vec<String> {
        let Ok(m) = self.inner.lock() else {
            return Vec::new();
        };
        let mut out: Vec<String> = m
            .iter()
            .filter(|(_, plugins)| plugins.contains(plugin))
            .map(|(turn, _)| turn.clone())
            .collect();
        out.sort();
        out
    }

    /// 这个插件能不能安全卸载。
    ///
    /// `Ok(())` = 没有任务在用，可以卸。
    /// `Err(users)` = 这些任务在用，先停掉它们。
    pub fn check_uninstall(&self, plugin: &str) -> Result<(), Vec<String>> {
        let users = self.users_of(plugin);
        if users.is_empty() {
            Ok(())
        } else {
            Err(users)
        }
    }

    /// 正在跑的任务数。
    pub fn len(&self) -> usize {
        self.inner.lock().map(|m| m.len()).unwrap_or(0)
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// 全部登记（诊断用）。
    pub fn snapshot(&self) -> Vec<PluginUse> {
        let Ok(m) = self.inner.lock() else {
            return Vec::new();
        };
        let mut out: Vec<PluginUse> = m
            .iter()
            .flat_map(|(turn, plugins)| {
                plugins.iter().map(|p| PluginUse {
                    turn: turn.clone(),
                    plugin: p.clone(),
                })
            })
            .collect();
        out.sort_by(|a, b| a.turn.cmp(&b.turn).then(a.plugin.cmp(&b.plugin)));
        out
    }
}

/// 共享句柄。
pub type SharedActiveTurns = Arc<ActiveTurns>;

/// 卸载被拒的原因。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UninstallBlocked {
    /// 要卸载的插件。
    pub plugin: String,
    /// 正在用它的任务。
    pub users: Vec<String>,
}

impl std::fmt::Display for UninstallBlocked {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "插件 {:?} 正被 {} 个运行中的任务使用（{}），不能卸载。\
             需要先强制停止这些任务，或等它们跑完。",
            self.plugin,
            self.users.len(),
            self.users.join("、")
        )
    }
}

impl std::error::Error for UninstallBlocked {}

#[cfg(test)]
mod tests {
    use super::*;

    fn own(names: &[&str]) -> Vec<String> {
        names.iter().map(|s| (*s).to_string()).collect()
    }

    #[test]
    fn empty_has_no_users() {
        let a = ActiveTurns::new();
        assert!(a.is_empty());
        assert!(a.users_of("any").is_empty());
    }

    #[test]
    fn begin_registers_plugins() {
        let a = ActiveTurns::new();
        a.begin("turn-1", own(&["tools-builtin", "llm-openai"]));
        assert_eq!(a.len(), 1);
        assert_eq!(a.users_of("tools-builtin"), vec!["turn-1"]);
        assert_eq!(a.users_of("llm-openai"), vec!["turn-1"]);
        assert!(a.users_of("recall-vector").is_empty());
    }

    #[test]
    fn end_unregisters() {
        let a = ActiveTurns::new();
        a.begin("turn-1", own(&["x"]));
        a.end("turn-1");
        assert!(a.is_empty());
        assert!(a.users_of("x").is_empty());
    }

    #[test]
    fn end_unknown_is_noop() {
        let a = ActiveTurns::new();
        a.end("never-existed"); // 不该 panic
        assert!(a.is_empty());
    }

    #[test]
    fn multiple_turns_using_same_plugin() {
        let a = ActiveTurns::new();
        a.begin("t1", own(&["shared"]));
        a.begin("t2", own(&["shared"]));
        assert_eq!(a.users_of("shared"), vec!["t1", "t2"]);
    }

    #[test]
    fn users_are_sorted_for_reproducible_messages() {
        // 拒绝信息要可复现 —— HashMap 的遍历顺序不稳定。
        let a = ActiveTurns::new();
        for t in ["zebra", "alpha", "middle"] {
            a.begin(t, own(&["p"]));
        }
        assert_eq!(a.users_of("p"), vec!["alpha", "middle", "zebra"]);
    }

    // -----------------------------------------------------------------------
    // 卸载检查
    // -----------------------------------------------------------------------

    #[test]
    fn uninstall_allowed_when_no_user() {
        let a = ActiveTurns::new();
        assert!(a.check_uninstall("nothing").is_ok());
    }

    #[test]
    fn uninstall_blocked_when_in_use() {
        let a = ActiveTurns::new();
        a.begin("turn-1", own(&["target"]));
        let err = a.check_uninstall("target").unwrap_err();
        assert_eq!(err, vec!["turn-1"]);
    }

    #[test]
    fn uninstall_blocked_lists_all_users() {
        let a = ActiveTurns::new();
        a.begin("a", own(&["target"]));
        a.begin("b", own(&["target", "other"]));
        let err = a.check_uninstall("target").unwrap_err();
        assert_eq!(err, vec!["a", "b"]);
    }

    #[test]
    fn uninstall_allowed_for_unrelated_plugin_while_other_running() {
        // 只记「有哪些任务在跑」的实现会在这里误拦 ——
        // 记「用了哪些插件」才能精确。
        let a = ActiveTurns::new();
        a.begin("turn-1", own(&["plugin-a"]));
        assert!(
            a.check_uninstall("plugin-b").is_ok(),
            "没人用 plugin-b，不该被 plugin-a 的任务拦住"
        );
    }

    #[test]
    fn uninstall_becomes_allowed_after_turn_ends() {
        let a = ActiveTurns::new();
        a.begin("turn-1", own(&["p"]));
        assert!(a.check_uninstall("p").is_err());
        a.end("turn-1");
        assert!(a.check_uninstall("p").is_ok(), "任务结束后该允许卸载");
    }

    // -----------------------------------------------------------------------
    // 拒绝信息
    // -----------------------------------------------------------------------

    #[test]
    fn blocked_message_names_plugin_and_users() {
        let e = UninstallBlocked {
            plugin: "tools-builtin".into(),
            users: vec!["turn-1".into(), "turn-2".into()],
        };
        let msg = e.to_string();
        assert!(msg.contains("tools-builtin"), "{msg}");
        assert!(msg.contains("turn-1"), "{msg}");
        assert!(msg.contains("turn-2"), "{msg}");
        assert!(msg.contains("2 个"), "要说清几个: {msg}");
        // 必须给出「怎么办」
        assert!(
            msg.contains("强制停止") || msg.contains("跑完"),
            "拒绝信息要给出路: {msg}"
        );
    }

    // -----------------------------------------------------------------------
    // 诊断快照
    // -----------------------------------------------------------------------

    #[test]
    fn snapshot_flattens_and_sorts() {
        let a = ActiveTurns::new();
        a.begin("t2", own(&["b", "a"]));
        a.begin("t1", own(&["c"]));
        let s = a.snapshot();
        assert_eq!(s.len(), 3);
        // t1 在前（按 turn 排序），t2 的两个按 plugin 排序
        assert_eq!(s[0], PluginUse { turn: "t1".into(), plugin: "c".into() });
        assert_eq!(s[1], PluginUse { turn: "t2".into(), plugin: "a".into() });
        assert_eq!(s[2], PluginUse { turn: "t2".into(), plugin: "b".into() });
    }

    #[test]
    fn begin_twice_replaces_plugin_set() {
        // 同一个 turn id 重复 begin：后一次覆盖前一次。
        // 这不该发生（id 唯一），但真发生了要有个确定行为，而不是合并。
        let a = ActiveTurns::new();
        a.begin("t", own(&["old"]));
        a.begin("t", own(&["new"]));
        assert!(a.users_of("old").is_empty(), "旧集合该被替换掉");
        assert_eq!(a.users_of("new"), vec!["t"]);
    }

    #[test]
    fn concurrent_begin_end_do_not_corrupt() {
        use std::thread;
        let a = Arc::new(ActiveTurns::new());
        let mut hs = Vec::new();
        for i in 0..8 {
            let a = Arc::clone(&a);
            hs.push(thread::spawn(move || {
                let id = format!("t{i}");
                a.begin(&id, own(&["shared"]));
                a.end(&id);
            }));
        }
        for h in hs {
            h.join().unwrap();
        }
        assert!(a.is_empty(), "并发 begin/end 之后该清空");
    }
}

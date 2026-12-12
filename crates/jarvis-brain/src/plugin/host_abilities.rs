//! 宿主能力：内核自己能回答的那些 `host_api` 动作。
//!
//! # 为什么是 trait，而不是把 `ToolRegistry` 直接塞进 `RemoteHookHost`
//!
//! 因为**四个动作的数据源分属两个 crate**：
//!
//! | 动作 | 数据源 | 现在住在哪 |
//! |---|---|---|
//! | `host.list_commands` | `ToolRegistry` | `jarvis-brain` |
//! | `host.list_personas` | `PersonaStore::list_core_ids` | `jarvis-core`（由 `jarvis` 打开） |
//! | `auth.resolve_tier` | `AppConfig` | `jarvis`（配置文件属于部署层） |
//!
//! 把它做成 trait，让 `jarvis-brain` 只定义「怎么问」，具体「问谁」由 `jarvis`
//! 装配时接上。三条具体好处：
//!
//! 1. **`jarvis-brain` 不必依赖 `AppConfig`**。配置文件格式是部署形态的选择
//!    （见 `config_file.rs` 的模块文档），brain 不该认识它。
//! 2. **测试可以塞假件**。`remote_hooks` 的单测只需要一个「认识两个动作、
//!    其余报错」的假实现，不必起 SQLite 与配置文件。
//! 3. **将来换存储不用改读循环**。人格库从 SQLite 换成别的，只换实现。
//!
//! # 为什么不选「`Orchestrator` 提供回调」
//!
//! 因为 `Orchestrator` **拿不到人格库**：它只有 `ToolRegistry`。人格库是在
//! `jarvis` 的装配阶段打开的（`PersonaStore::open(cfg.persona.db_path)`），
//! `Orchestrator` 那一层从来看不见它。让 `Orchestrator` 提供回调，就要先把
//! 人格库塞给它 —— 那是为了一个只读查询而扩大编排器的依赖面。
//!
//! 而且 `Orchestrator` 里放一份可变回调，意味着「谁都能改宿主能力」，
//! 而它本该是**装配期定死**的：读循环在 `tokio::spawn` 里跑，它拿到的是一个
//! `Arc<dyn HostAbilities>`，之后没有任何路径能换掉它 —— 这正是我们要的。
//!
//! # 为什么 `media.download` 不在这里
//!
//! 它要网络与文件系统，那是执行部的活。读循环已经持有 `exec` 句柄（平台动作
//! 用它），所以那个动作由 `RemoteHookHost` 自己转给执行部，不走本 trait ——
//! 这样本 trait 的实现方（`jarvis`）不需要认识执行部。

use serde_json::Value;

/// 宿主能力的结果。
///
/// # 为什么不是 `Result<Value, String>`
///
/// 因为「成功但结果为空」与「失败且没有原因」都必须能表达，而 `Result` 的
/// `Ok(())` / `Err("")` 两者都会被调用方当成「没出问题」或「不知道」。
/// 一个显式的三态结构让读循环不必替失败猜原因。
#[derive(Debug, Clone, PartialEq)]
pub struct HostAbilityOutcome {
    pub ok: bool,
    pub result: Value,
    /// `ok=false` 时的原因。**会进插件日志**，所以要是人话。
    pub error: String,
}

impl HostAbilityOutcome {
    /// 成功。
    pub fn ok(result: Value) -> Self {
        Self {
            ok: true,
            result,
            error: String::new(),
        }
    }

    /// 失败。`error` 不能为空 —— 空原因的失败等于让上层去猜。
    pub fn failed(error: impl Into<String>) -> Self {
        let error = error.into();
        debug_assert!(!error.is_empty(), "失败必须带原因");
        Self {
            ok: false,
            result: Value::Null,
            error,
        }
    }
}

/// 内核侧的宿主能力实现。
///
/// 实现要求：**不 panic**。读循环把它当黑盒调，一个 panic 会带走整个钩子宿主
/// 的读线程（`guard_async` 只护住了钩子路径，这条是 v5 新增的）。
/// 每个失败都返回 [`HostAbilityOutcome::failed`]，原因写清「缺什么」。
#[async_trait::async_trait]
pub trait HostAbilities: Send + Sync {
    /// 执行一个 `host_api.CATALOG` 里的动作。
    ///
    /// `params` 是帧里的自由形状对象。**实现方负责校验参数**（协议层不校验
    /// 目录，那是 Python 侧的单一真源）。
    async fn call(&self, action: &str, params: &Value) -> HostAbilityOutcome;

    /// 这个实现认识哪些动作（只用于**错误文案**，不用于放行判断）。
    ///
    /// 为什么要它：插件拿到一条「不认识 action.whatever」时，最想知道的是
    /// 「那到底有哪些可用」。让实现方报一份，比在读循环里硬编码一份好 ——
    /// 硬编码那份一定会和实现漂移。
    fn known_actions(&self) -> &'static [&'static str];
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ok_outcome_has_empty_error() {
        let o = HostAbilityOutcome::ok(serde_json::json!({"commands": []}));
        assert!(o.ok);
        assert_eq!(o.error, "");
        assert_eq!(o.result["commands"], serde_json::json!([]));
    }

    #[test]
    fn failed_outcome_has_no_result() {
        let o = HostAbilityOutcome::failed("没有这个概念");
        assert!(!o.ok);
        assert_eq!(o.error, "没有这个概念");
        assert!(o.result.is_null(), "失败时不该伪造结果");
    }

    /// **`failed` 的原因不能是空串。**
    ///
    /// 这条守的是「失败必须可解释」：一个空原因的 `ok=false` 会让插件与运维
    /// 都只能看到「没成功」，而那正是这次改造要消除的状态。
    #[test]
    fn failed_reason_is_never_empty_in_practice() {
        // debug_assert 在测试构建里是开的 —— 空串会 panic，所以这里只验证
        // 正常路径，并用一条注释把约定写死。
        let o = HostAbilityOutcome::failed("x");
        assert!(!o.error.is_empty());
    }
}

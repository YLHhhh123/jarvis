//! 工具注册表：让模型知道「自己能做什么」，而不只是「要不要执行」。
//!
//! 为什么需要这一层：
//!
//! 现在的 `IntentDecision` 只有 `needs_execution: bool` + 一段 `annotation`。
//! 模型能把「跑个命令」表达成一个字符串，但表达不了：
//!
//! * 有多个可选能力时选哪个（执行命令 / 查记忆 / 抓网页）
//! * 每个能力各要什么参数
//! * 某个能力当前是否可用（比如嵌入服务挂了，语义检索就该摘掉）
//!
//! 注册表把「能力清单」显式喂给模型，再把它的选择解析回来。
//!
//! 设计取舍：**不做成 MCP**。
//! MCP 适合跨进程的工具（要序列化、要握手、要重连），
//! 而这里的工具全部在进程内，多一层协议只会让延迟翻倍、错误更难定位。
//! 需要跨进程时，MCP 工具可以作为一个 `ToolKind::External` 挂进来。

use std::collections::HashMap;
use std::sync::Arc;

use serde::{Deserialize, Serialize};

use crate::error::{BrainError, Result};

/// 工具分类。决定调用走哪条路。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ToolKind {
    /// 下发给执行部（跑命令、读写文件）
    Execute,
    /// 在决策部内部处理（查记忆、查人格）
    Internal,
    /// 外部 MCP 服务
    External,
}

/// 一个工具的参数声明。
///
/// 只在提示词里用，不做运行时校验 —— 校验由工具自己负责。
/// 为什么不在这里做：不同工具的参数语义差异太大（有的要路径、有的要正则），
/// 强行统一只会做出一个谁都别扭的校验器。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ParamSpec {
    pub name: String,
    /// `string` / `integer` / `boolean` / `array<string>`
    pub kind: String,
    pub description: String,
    #[serde(default)]
    pub required: bool,
}

impl ParamSpec {
    pub fn required(name: impl Into<String>, kind: impl Into<String>, desc: impl Into<String>) -> Self {
        Self {
            name: name.into(),
            kind: kind.into(),
            description: desc.into(),
            required: true,
        }
    }

    pub fn optional(name: impl Into<String>, kind: impl Into<String>, desc: impl Into<String>) -> Self {
        Self {
            name: name.into(),
            kind: kind.into(),
            description: desc.into(),
            required: false,
        }
    }

    /// 渲染成提示词里的一行。
    fn render(&self) -> String {
        format!(
            "    - `{}` ({}): {}{}",
            self.name,
            self.kind,
            self.description,
            if self.required { "（必填）" } else { "（可选）" }
        )
    }
}

/// 一个可调用的工具。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolSpec {
    pub name: String,
    pub description: String,
    pub kind: ToolKind,
    #[serde(default)]
    pub params: Vec<ParamSpec>,
}

impl ToolSpec {
    /// 渲染成提示词里的一节。
    pub fn render(&self) -> String {
        let mut s = format!("- {}：{}", self.name, self.description);
        if !self.params.is_empty() {
            s.push('\n');
            for p in &self.params {
                s.push_str(&p.render());
                s.push('\n');
            }
            s.pop(); // 去掉多余的换行
        }
        s
    }
}

/// 模型对工具的选择。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ToolCall {
    pub tool: String,
    /// 参数表。值统一用字符串，由工具自己解析 ——
    /// 让模型输出强类型 JSON 会显著降低成功率（尤其是数字与布尔）。
    #[serde(default)]
    pub args: HashMap<String, String>,
}

impl ToolCall {
    /// 取一个参数。
    pub fn arg(&self, key: &str) -> Option<&str> {
        self.args.get(key).map(String::as_str)
    }

    /// 取必填参数，缺失时报错并说清是哪个工具缺哪个参数。
    pub fn require(&self, key: &str) -> Result<&str> {
        self.arg(key).ok_or_else(|| {
            BrainError::Orchestration(format!("工具 `{}` 缺少必填参数 `{key}`", self.tool))
        })
    }

    /// 取整数参数。解析失败时报错，不静默用默认值 ——
    /// 静默回退会让「模型给了错的数字」变成「系统用了另一个数字」，更难排查。
    pub fn require_int(&self, key: &str) -> Result<i64> {
        let raw = self.require(key)?;
        raw.trim().parse::<i64>().map_err(|_| {
            BrainError::Orchestration(format!(
                "工具 `{}` 的参数 `{key}` 不是整数：{raw:?}",
                self.tool
            ))
        })
    }

    /// 取布尔参数。接受 true/false/1/0/yes/no（模型常混用）。
    pub fn require_bool(&self, key: &str) -> Result<bool> {
        let raw = self.require(key)?.trim().to_ascii_lowercase();
        match raw.as_str() {
            "true" | "1" | "yes" | "y" => Ok(true),
            "false" | "0" | "no" | "n" => Ok(false),
            other => Err(BrainError::Orchestration(format!(
                "工具 `{}` 的参数 `{key}` 不是布尔值：{other:?}",
                self.tool
            ))),
        }
    }
}

/// 工具注册表。
///
/// 可在运行时增删（比如某个外部服务挂了，就把它摘掉），
/// 所以内部用 `Arc<RwLock<>>` 而不是构造时固定的 `Vec`。
#[derive(Clone, Default)]
pub struct ToolRegistry {
    tools: Arc<std::sync::RwLock<Vec<ToolSpec>>>,
}

impl ToolRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    /// 注册一个工具。同名会覆盖（便于热更新描述）。
    pub fn register(&self, spec: ToolSpec) {
        let mut guard = self.tools.write().unwrap_or_else(|e| e.into_inner());
        if let Some(existing) = guard.iter_mut().find(|t| t.name == spec.name) {
            *existing = spec;
        } else {
            guard.push(spec);
        }
    }

    /// 摘掉一个工具。返回是否真的存在。
    pub fn unregister(&self, name: &str) -> bool {
        let mut guard = self.tools.write().unwrap_or_else(|e| e.into_inner());
        let before = guard.len();
        guard.retain(|t| t.name != name);
        guard.len() != before
    }

    pub fn get(&self, name: &str) -> Option<ToolSpec> {
        let guard = self.tools.read().unwrap_or_else(|e| e.into_inner());
        guard.iter().find(|t| t.name == name).cloned()
    }

    pub fn list(&self) -> Vec<ToolSpec> {
        let guard = self.tools.read().unwrap_or_else(|e| e.into_inner());
        guard.clone()
    }

    pub fn is_empty(&self) -> bool {
        let guard = self.tools.read().unwrap_or_else(|e| e.into_inner());
        guard.is_empty()
    }

    pub fn len(&self) -> usize {
        let guard = self.tools.read().unwrap_or_else(|e| e.into_inner());
        guard.len()
    }

    /// 把另一个注册表的工具并进来。
    ///
    /// # 为什么同名保留 `self` 的
    ///
    /// 插件加载顺序决定优先级：先加载的赢。这样「内置工具」可以被后装
    /// 的插件覆盖，符合「用户装的优先」的直觉。
    ///
    /// 报错会让「装了个同名工具」变成启动失败 —— 两个插件都提供
    /// `search` 是完全可能的事（一个查知识库、一个查记忆），
    /// 那不该让服务起不来。
    ///
    /// # 为什么不是 `Extend`
    ///
    /// `Extend` 的语义是「追加」，而同名覆盖的规则必须写进文档 ——
    /// 用普通方法能让调用方在 IDE 里看到那段说明。
    pub fn merge(&self, other: &ToolRegistry) {
        // 先把对方的快照拿出来：如果 `other` 与本表是同一个对象
        // （`ToolRegistry` 是 `Clone` 共享 `Arc`），遍历时再写会死锁。
        let incoming = other.list();
        let mut guard = self.tools.write().unwrap_or_else(|e| e.into_inner());
        for spec in incoming {
            if let Some(existing) = guard.iter_mut().find(|t| t.name == spec.name) {
                // 同名：`self` 已占位，跳过（先加载的赢）。
                tracing::debug!(
                    tool = %spec.name,
                    "合并工具注册表：同名工具已存在，保留先注册的那个"
                );
                continue;
            }
            guard.push(spec);
        }
    }

    /// 合并时排除指定的名字。
    ///
    /// # 为什么需要它
    ///
    /// 「禁用某个插件」的语义是**它的工具不该出现**。但插件可能已经把
    /// 工具注册进了一个共享注册表 —— 直接 `merge` 会连不该出现的也带进来。
    /// 这个变体让「按名单过滤」变成 merge 的一部分，而不是调用方
    /// 先 merge 再逐个 unregister（那中间会有一个短暂窗口能调到它）。
    pub fn merge_excluding(&self, other: &ToolRegistry, exclude: &[String]) {
        let incoming = other.list();
        let mut guard = self.tools.write().unwrap_or_else(|e| e.into_inner());
        for spec in incoming {
            if exclude.iter().any(|x| x == &spec.name) {
                continue;
            }
            if guard.iter().any(|t| t.name == spec.name) {
                continue;
            }
            guard.push(spec);
        }
    }

    /// 渲染成提示词里的一节。空注册表返回空串（不占 context）。
    pub fn render_for_prompt(&self) -> String {
        let guard = self.tools.read().unwrap_or_else(|e| e.into_inner());
        if guard.is_empty() {
            return String::new();
        }
        let mut s = String::from("【可用工具】\n");
        for t in guard.iter() {
            s.push_str(&t.render());
            s.push('\n');
        }
        s
    }

    /// 内置的一组工具：覆盖「执行 / 查记忆 / 抓网页」三类最常见需求。
    ///
    /// 为什么这些预置而不用配置：它们是骨架能力，每次部署都需要。
    /// 让用户从空白开始配只会让「第一次跑起来」变难。
    ///
    /// 注意：`delegate_task` **不在这里**。它只在启用团队能力时由
    /// `Supervisor::wire` 追加 —— 不配 `[team]` 的部署连这个工具名
    /// 都不该出现在提示词里（否则模型会尝试调用一个不存在的工具）。
    pub fn with_builtins() -> Self {
        let r = Self::new();

        r.register(ToolSpec {
            name: "run_command".into(),
            description: "在服务器上执行一条命令并返回输出。适合查状态、跑脚本、读写文件。".into(),
            kind: ToolKind::Execute,
            params: vec![
                ParamSpec::required("command", "string", "要执行的命令，一行，如 `ls -la /tmp`"),
                ParamSpec::optional("cwd", "string", "工作目录，缺省用服务配置的目录"),
                ParamSpec::optional("timeout_seconds", "integer", "超时秒数，缺省用全局配置"),
            ],
        });

        r.register(ToolSpec {
            name: "search_memory".into(),
            description: "在自己的记忆库里检索。适合「我之前说过什么」「上次那个配置」这类问题。"
                .into(),
            kind: ToolKind::Internal,
            params: vec![
                ParamSpec::required("query", "string", "检索语句，自然语言"),
                ParamSpec::optional("top_k", "integer", "返回条数，缺省 8"),
                ParamSpec::optional("kind", "string", "只看某一类：fact/pref/event/task"),
            ],
        });

        r.register(ToolSpec {
            name: "remember".into(),
            description: "把一条信息记进长期记忆。适合用户明确要求记住的事、或稳定的事实。"
                .into(),
            kind: ToolKind::Internal,
            params: vec![
                ParamSpec::required("content", "string", "要记的内容，一句话"),
                ParamSpec::optional("kind", "string", "类型：fact/pref/event/task，缺省 fact"),
                ParamSpec::optional("importance", "string", "重要度 0~1，缺省 0.5"),
            ],
        });

        r.register(ToolSpec {
            name: "fetch_url".into(),
            description: "抓取一个网页的正文。适合读文档、看公告。".into(),
            kind: ToolKind::Execute,
            params: vec![
                ParamSpec::required("url", "string", "http/https 地址"),
                ParamSpec::optional("timeout_seconds", "integer", "超时秒数，缺省 30"),
            ],
        });

        r
    }

    /// 委派工具的定义。
    ///
    /// 单独一个函数（而不是塞进 [`Self::with_builtins`]）的理由：
    /// 这个工具的存在与否**改变系统拓扑**。它出现 = 「这是一个团队」，
    /// 不出现 = 「这是一个单体大脑」。把拓扑开关藏进「内置工具」里，
    /// 会让「为什么我的部署会委派」变成一个要翻三个文件才能回答的问题。
    ///
    /// 名字必须与 [`crate::team::DELEGATE_TOOL`] 一致 —— 那里是防递归
    /// 白名单过滤的判据，这里是提示词里的声明，两处不一致等于防线漏一半。
    pub fn delegate_task_spec() -> ToolSpec {
        ToolSpec {
            name: crate::team::DELEGATE_TOOL.into(),
            description: "把任务交给专门的智能体。只有当某个智能体的专长明显匹配时才用。"
                .into(),
            kind: ToolKind::Internal,
            params: vec![
                ParamSpec::required("agent", "string", "智能体 id，见【可用智能体】"),
                ParamSpec::required("task", "string", "要它做的事，写清目标与验收标准"),
                ParamSpec::optional("context", "string", "它需要的背景"),
            ],
        }
    }

    /// `web_search` 的工具定义。
    ///
    /// # 为什么也不在 [`Self::with_builtins`] 里
    ///
    /// 理由与 `delegate_task` 同构但更硬：搜索**没有 key 就必然失败**。
    /// 把一个必然失败的工具写进提示词，等于训练模型「调了这个也没用」——
    /// 它下一次就不会再试了，哪怕用户后来配好了 key（同一个会话里）。
    /// 所以由装配方在「至少一个后端配了 key」时才注册。
    ///
    /// # 描述为什么这么写
    ///
    /// 这一段是**给模型的指令**，不是给人看的文档。它决定模型什么时候调用：
    /// 「不要凭记忆回答时效性问题」这句是关键 —— 没有它，模型会倾向于
    /// 拿训练数据里的旧知识直接答，而用户根本无从分辨。
    pub fn web_search_spec() -> ToolSpec {
        ToolSpec {
            name: crate::tools_web::TOOL_NAME.into(),
            description: "搜索互联网。返回标题、链接、摘要。\
                          需要最新信息时用它，不要凭记忆回答时效性问题。"
                .into(),
            kind: ToolKind::Internal,
            params: vec![
                ParamSpec::required("query", "string", "搜索词，写具体一点，像你在搜索引擎里输入的那样"),
                ParamSpec::optional(
                    "count",
                    "integer",
                    "要几条结果，缺省 5，最大 10。想快速确认一件事用 3，需要对比多个来源用 8~10",
                ),
            ],
        }
    }
}

impl std::fmt::Debug for ToolRegistry {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let names: Vec<String> = self.list().into_iter().map(|t| t.name).collect();
        f.debug_struct("ToolRegistry").field("tools", &names).finish()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn register_and_get() {
        let r = ToolRegistry::new();
        r.register(ToolSpec {
            name: "t1".into(),
            description: "测试工具".into(),
            kind: ToolKind::Execute,
            params: vec![],
        });
        assert_eq!(r.len(), 1);
        assert!(r.get("t1").is_some());
        assert!(r.get("nope").is_none());
    }

    #[test]
    fn same_name_overwrites() {
        let r = ToolRegistry::new();
        r.register(ToolSpec {
            name: "t".into(),
            description: "旧描述".into(),
            kind: ToolKind::Execute,
            params: vec![],
        });
        r.register(ToolSpec {
            name: "t".into(),
            description: "新描述".into(),
            kind: ToolKind::Internal,
            params: vec![],
        });
        assert_eq!(r.len(), 1, "同名不该变成两条");
        assert_eq!(r.get("t").unwrap().description, "新描述");
        assert_eq!(r.get("t").unwrap().kind, ToolKind::Internal);
    }

    #[test]
    fn unregister_removes() {
        let r = ToolRegistry::with_builtins();
        let before = r.len();
        assert!(r.unregister("run_command"));
        assert_eq!(r.len(), before - 1);
        assert!(!r.unregister("run_command"), "重复摘除应返回 false");
    }

    #[test]
    fn render_contains_name_and_params() {
        let r = ToolRegistry::with_builtins();
        let s = r.render_for_prompt();
        assert!(s.contains("【可用工具】"));
        assert!(s.contains("run_command"));
        assert!(s.contains("command"), "应列出参数名");
        assert!(s.contains("（必填）"), "应标出必填");
        assert!(s.contains("（可选）"), "应标出可选");
    }

    #[test]
    fn empty_registry_renders_nothing() {
        let r = ToolRegistry::new();
        assert_eq!(r.render_for_prompt(), "", "空表不占 context");
    }

    #[test]
    fn builtins_cover_three_kinds() {
        let r = ToolRegistry::with_builtins();
        let kinds: std::collections::HashSet<ToolKind> =
            r.list().into_iter().map(|t| t.kind).collect();
        assert!(kinds.contains(&ToolKind::Execute), "应有执行类");
        assert!(kinds.contains(&ToolKind::Internal), "应有内部类");
    }

    #[test]
    fn tool_call_require_reports_missing_param() {
        let call = ToolCall {
            tool: "run_command".into(),
            args: HashMap::new(),
        };
        let err = call.require("command").unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains("run_command"), "错误应带上工具名: {msg}");
        assert!(msg.contains("command"), "错误应带上参数名: {msg}");
    }

    #[test]
    fn tool_call_parses_int() {
        let mut args = HashMap::new();
        args.insert("n".into(), "42".into());
        let call = ToolCall {
            tool: "t".into(),
            args,
        };
        assert_eq!(call.require_int("n").unwrap(), 42);
    }

    #[test]
    fn tool_call_rejects_bad_int() {
        let mut args = HashMap::new();
        args.insert("n".into(), "abc".into());
        let call = ToolCall {
            tool: "t".into(),
            args,
        };
        assert!(call.require_int("n").is_err(), "非整数应报错，不静默回退");
    }

    // -----------------------------------------------------------------------
    // merge / merge_excluding
    // -----------------------------------------------------------------------

    fn spec(name: &str, desc: &str) -> ToolSpec {
        ToolSpec {
            name: name.into(),
            description: desc.into(),
            kind: ToolKind::Internal,
            params: Vec::new(),
        }
    }

    #[test]
    fn merge_adds_tools_from_other() {
        let a = ToolRegistry::new();
        a.register(spec("one", "第一个"));

        let b = ToolRegistry::new();
        b.register(spec("two", "第二个"));
        b.register(spec("three", "第三个"));

        a.merge(&b);
        let names: Vec<String> = a.list().into_iter().map(|t| t.name).collect();
        assert_eq!(names.len(), 3);
        assert!(names.contains(&"one".to_string()));
        assert!(names.contains(&"two".to_string()));
        assert!(names.contains(&"three".to_string()));
    }

    #[test]
    fn merge_keeps_self_on_name_conflict() {
        // 先加载的赢：同名时 self 的描述不能被覆盖。
        let a = ToolRegistry::new();
        a.register(spec("search", "a 的搜索"));

        let b = ToolRegistry::new();
        b.register(spec("search", "b 的搜索"));

        a.merge(&b);
        let got = a.get("search").unwrap();
        assert_eq!(got.description, "a 的搜索", "同名应保留先注册的");
        assert_eq!(a.len(), 1, "不该出现两条同名");
    }

    #[test]
    fn merge_empty_is_noop() {
        let a = ToolRegistry::new();
        a.register(spec("one", "x"));
        let b = ToolRegistry::new();
        a.merge(&b);
        assert_eq!(a.len(), 1);
    }

    #[test]
    fn merge_from_empty_self() {
        let a = ToolRegistry::new();
        let b = ToolRegistry::new();
        b.register(spec("one", "x"));
        a.merge(&b);
        assert_eq!(a.len(), 1);
    }

    #[test]
    fn merge_does_not_drop_existing_tools() {
        // 合并是加法，绝不能删掉 self 已有的。
        let a = ToolRegistry::new();
        a.register(spec("keep1", "x"));
        a.register(spec("keep2", "y"));

        let b = ToolRegistry::new();
        b.register(spec("new", "z"));

        a.merge(&b);
        assert!(a.get("keep1").is_some());
        assert!(a.get("keep2").is_some());
        assert!(a.get("new").is_some());
    }

    #[test]
    fn merge_excluding_skips_named_tools() {
        // 「禁用插件」的语义：它的工具不该出现。
        let a = ToolRegistry::new();
        let b = ToolRegistry::new();
        b.register(spec("keep", "x"));
        b.register(spec("drop", "y"));

        a.merge_excluding(&b, &["drop".to_string()]);
        assert!(a.get("keep").is_some());
        assert!(a.get("drop").is_none(), "被排除的工具不该进来");
    }

    #[test]
    fn merge_excluding_keeps_self_on_conflict() {
        let a = ToolRegistry::new();
        a.register(spec("search", "a 的"));

        let b = ToolRegistry::new();
        b.register(spec("search", "b 的"));

        a.merge_excluding(&b, &[]);
        assert_eq!(a.get("search").unwrap().description, "a 的");
    }

    #[test]
    fn merge_excluding_empty_list_behaves_like_merge() {
        let a = ToolRegistry::new();
        let b = ToolRegistry::new();
        b.register(spec("one", "x"));
        b.register(spec("two", "y"));

        a.merge_excluding(&b, &[]);
        assert_eq!(a.len(), 2);
    }

    #[test]
    fn merge_self_reference_does_not_deadlock() {
        // `ToolRegistry` 是 Clone 共享同一个 Arc。
        // 自己 merge 自己如果不先取快照就会死锁（读锁里再取写锁）。
        let a = ToolRegistry::new();
        a.register(spec("one", "x"));

        let alias = a.clone();
        a.merge(&alias); // 不该挂
        assert_eq!(a.len(), 1, "自己合并自己不该翻倍");
    }

    #[test]
    fn tool_call_parses_bool_variants() {
        for (raw, expect) in [
            ("true", true),
            ("TRUE", true),
            ("1", true),
            ("yes", true),
            ("false", false),
            ("0", false),
            ("no", false),
        ] {
            let mut args = HashMap::new();
            args.insert("b".into(), raw.to_string());
            let call = ToolCall {
                tool: "t".into(),
                args,
            };
            assert_eq!(call.require_bool("b").unwrap(), expect, "输入 {raw}");
        }
    }

    #[test]
    fn tool_call_rejects_bad_bool() {
        let mut args = HashMap::new();
        args.insert("b".into(), "maybe".into());
        let call = ToolCall {
            tool: "t".into(),
            args,
        };
        assert!(call.require_bool("b").is_err());
    }

    #[test]
    fn registry_is_thread_safe() {
        // 克隆出来的两个句柄共享同一份数据
        let r = ToolRegistry::new();
        let r2 = r.clone();
        r.register(ToolSpec {
            name: "shared".into(),
            description: "x".into(),
            kind: ToolKind::Execute,
            params: vec![],
        });
        assert!(r2.get("shared").is_some(), "克隆应共享同一份表");
    }
}



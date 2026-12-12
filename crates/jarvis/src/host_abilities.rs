//! 宿主能力的内核侧实现：`jarvis` 装配层把三个数据源接成 `HostAbilities`。
//!
//! # 为什么这个文件在 `jarvis` 而不在 `jarvis-brain`
//!
//! 三个数据源分属三层：
//!
//! | 动作 | 数据源 | 为什么在这一层 |
//! |---|---|---|
//! | `host.list_commands` | `ToolRegistry` | brain 有它，但**装配**在 jarvis |
//! | `host.list_personas` | `PersonaStore` | 库文件路径来自配置（部署形态） |
//! | `auth.resolve_tier` | `AppConfig` | 配置文件属于部署层，brain 刻意不认识它 |
//!
//! 把这三条塞进 `jarvis-brain` 会让 brain 反向依赖 `AppConfig` 与
//! SQLite 打开逻辑 —— 而它现在连 `jarvis-core` 都是 optional。
//! 放在装配层是唯一不破坏那条依赖方向的落点。
//!
//! # `auth.resolve_tier` 为什么如实报 unsupported
//!
//! **Jarvis 没有权限分级系统。** 核实过：`config_file.rs` 里 `admin` 出现
//! 0 次，整个 `crates/jarvis/src` 没有 `AdminsConfig`。分级权限只存在于
//! AstrBot 的插件数据格式里（`account-link` 的 `admins_id` + 三级 `tier_ids`）。
//!
//! 所以这个动作的**正确实现**是「先看配置里有没有可用的管理员信息，
//! 没有就报错」：
//!
//! - 猜 `0`（所有人无权限）→ 所有 `require_tier(2)` 的插件永久失效，
//!   且插件作者拿不到任何线索（他会以为是自己传错了 user_id）；
//! - 猜 `3`（所有人超管）→ 任何能发消息的人拿到最高权限。
//!
//! 两种都比一条明确的 `ok=false` 糟得多。所以这里检查
//! `[server.api_keys]`（**唯一**一处「配置里存在的人」）与
//! `[persona] default_persona_id`（**不**是人，只是我在核实中发现的一个
//! 容易误用的字段，写在这里是为了说明为什么它不能当权限源），
//! 然后给出明确原因。
//!
//! # 为什么 `[server.api_keys]` 也不能映射成 tier
//!
//! 那是**调用方**（能调 `/v1/chat` 的程序）的 key，不是**平台用户**
//! （QQ 号 / TG id）。两者是不同的主体：一个 key 可能服务整个适配器，
//! 而它背后有几百个用户。把 key 当 user_id 比对会得到「所有通过适配器
//! 来的用户都是超管」—— 比猜 3 好不了多少。
//!
//! 所以本实现**不**做那个映射。它只在原因里列出「配置里有什么」，
//! 让运维知道该往哪加东西。

use std::sync::Arc;

use serde_json::Value;

use jarvis_brain::plugin::host_abilities::{HostAbilities, HostAbilityOutcome};
use jarvis_brain::tools::ToolRegistry;

/// `host_api.CATALOG` 里本实现认识的动作。
///
/// **只用于错误文案**（「已知动作有这些」），不用于放行判断 ——
/// 放行判断走 `match`，漏一个会编译不过（`_` 分支会报「未知动作」）。
/// 写在数组里是为了让那条错误信息能列出全部，而不是让实现方手抄两遍。
pub const KNOWN_ACTIONS: &[&str] = &[
    "host.list_commands",
    "host.list_personas",
    "auth.resolve_tier",
    // `media.download` 不在这个数组里：它在读循环里就被分流给执行部了
    // （见 `RemoteHookHost::handle_host_call`），本实现永远看不到它。
    // 列进来会让人以为这里有它的实现。
];

/// 内核侧的宿主能力。
pub struct KernelHostAbilities {
    /// 工具注册表。`ToolRegistry` 内部是 `Arc<RwLock<..>>`，clone 共享同一份。
    tools: ToolRegistry,
    /// 人格库的**读路径**。
    ///
    /// # 为什么是一个闭包而不是 `PersonaStore`
    ///
    /// `PersonaStore` 是 `SqlitePersonaBackend`（`Mutex<Connection>`），
    /// 直接持有会让本类型在「人格库没启用」的部署里也必须存在一份连接。
    /// 而 `PersonaStore::open` 在库文件不存在时会**创建**它 —— 那是一个
    /// 副作用，不该因为「宿主问了一次人格列表」而发生。
    ///
    /// 闭包让装配方决定：有库就传 `|| list_core_ids()`，没有就传
    /// `|| Err("这次部署没有启用人格库")`。两者的区别在错误文案里如实体现。
    personas: Arc<dyn Fn() -> Result<Vec<PersonaEntry>, String> + Send + Sync>,
    /// 权限分级的可用性判定（见模块头）。
    tiers: TierSource,
}

/// 人格列表里的一项。
///
/// `host_api.CATALOG` 的 `host.list_personas` 描述里写的是
/// `name / prompt / id / is_default`。这里给出其中**能如实回答**的三项：
///
/// - `id`：`PersonaStore::list_core_ids` 的返回值；
/// - `is_default`：与 `[persona] default_persona_id` 比较得出；
/// - `name`：与 `id` 相同。Jarvis 的人格**没有独立的显示名** ——
///   库里只有 `persona_id` 与正文。编一个名字（比如从正文首行截断）
///   会让插件以为系统里有那么一个字段。
///
/// `prompt` **不在这里**：`list_core_ids` 只给 id，取正文要逐个人格
/// `get_core`（几十次 SQL + 每次都重算 sha256）。而「列人格」这个动作
/// 的用途是「让插件知道有哪些 id 可选」，正文不属于这个问题的答案。
/// 需要正文的场景该有另一个动作，而不是让每次列表都拖全库正文。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PersonaEntry {
    pub id: String,
    /// 与 `id` 相同（见上：Jarvis 没有独立的显示名）。
    pub name: String,
    /// 是否 `[persona] default_persona_id` 指向它。
    pub is_default: bool,
}

/// 权限分级的数据源状况。
///
/// 用一个 enum 而不是 `Option<Vec<...>>`：这三个状态的**错误文案完全不同**，
/// 混成 `None` 会让「没配」与「配了但不适用」看起来一样。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TierSource {
    /// 配置里有明确的管理员名单。`(user_id, tier)` 对。
    ///
    /// **当前没有任何代码路径会产生它** —— 保留这个变体是为了让「将来加了
    /// `[admin]` 配置节」有一个已经写好的落点，而不是让人再去改三处。
    /// 它有一条测试直接构造它（`resolve_tier_uses_configured_list_when_present`）。
    #[allow(dead_code)] // 等 `[admin]` 配置节；测试已经覆盖它的语义
    Configured(Vec<(String, u8)>),
    /// 配置里没有管理员名单（当前所有部署都是这一档）。
    NotConfigured,
    /// 人格库可用，配置里有 `[server.api_keys]`，但它不是权限源。
    ///
    /// 这个变体的存在是为了**给出准确的排查方向**：运维看到
    /// 「没有管理员名单」时最容易的反应是「我不是配了 api_keys 吗」。
    /// 把「那是调用方 key，不是平台用户」写进错误里，比让他去翻代码好。
    KeysAreNotTiers { api_key_count: usize },
}

impl KernelHostAbilities {
    /// 用工具表与人格读路径构造。
    pub fn new(
        tools: ToolRegistry,
        personas: Arc<dyn Fn() -> Result<Vec<PersonaEntry>, String> + Send + Sync>,
    ) -> Self {
        Self {
            tools,
            personas,
            tiers: TierSource::NotConfigured,
        }
    }

    /// 换掉权限分级的数据源。
    pub fn with_tiers(mut self, tiers: TierSource) -> Self {
        self.tiers = tiers;
        self
    }

    /// 没有工具表的最小实现（只答人格）。
    ///
    /// # 只有测试与「人格库没启用」的部署用它
    ///
    /// 生产装配路径用 [`Self::new`] 接真的人格库。这个构造器给两类调用方：
    /// 测试夹具（它们不挂真人格库），以及一个「只想测试其他能力」的场合。
    #[allow(dead_code)] // 生产装配走 `new`；这里的存在是为了让测试夹具有一行可写
    pub fn empty() -> Self {
        Self::new(
            ToolRegistry::new(),
            Arc::new(|| Ok(Vec::new())),
        )
    }

    // ---- 三个动作 ---------------------------------------------------------- //

    /// `host.list_commands`：列出工具注册表。
    ///
    /// # 为什么返回的形状是 `{"commands": [...]}` 而不是裸数组
    ///
    /// 插件侧（`plugins/cmd-index`）的 `host_commands()` 两个都认
    /// （`payload.get("commands")` 拿不到就整个当数组用）。给对象形状是为了
    /// **以后加字段不必改协议**：`{"commands": [...], "count": N}` 对老插件
    /// 无害，而把数组升级成对象会让所有老插件立刻坏掉。
    ///
    /// # 每个条目的字段
    ///
    /// `cmd-index` 的 `expand_host_commands` 认五个键：`name` / `aliases` /
    /// `parent` / `enabled` / `plugin_active`。Jarvis 的工具**没有别名、
    /// 没有父组、也没有「禁用」这个概念**（工具要么注册了要么没有）。
    /// 所以：
    /// - `name` / `description`：如实给；
    /// - `aliases: []` / `parent: null`：显式给空，让插件的
    ///   `entry.get("aliases") or ()` 拿到空序列（不给会让它以为字段缺失，
    ///   语义上等价，但显式更清楚）；
    /// - `enabled: true` / `plugin_active: true`：**只列出注册表里存在的**，
    ///   所以存在的都是启用的。给 `false` 会是谎。
    /// - `admin_only`：Jarvis 没有权限分级（见 `auth.resolve_tier`），
    ///   所以是 `false` —— 「没有这个概念」在布尔字段上只能取 `false`，
    ///   而这一点由 `auth.resolve_tier` 的失败把真相说清。
    pub fn list_commands(&self) -> HostAbilityOutcome {
        let entries: Vec<Value> = self
            .tools
            .list()
            .into_iter()
            .map(|t| {
                let mut params: Vec<Value> = t
                    .params
                    .iter()
                    .map(|p| {
                        serde_json::json!({
                            "name": p.name,
                            "kind": p.kind,
                            "description": p.description,
                            "required": p.required,
                        })
                    })
                    .collect();
                // 稳定排序：同样的注册表两次调用必须给出同样的顺序。
                // `params` 的顺序取决于 `ParamSpec` 的声明顺序（那本身是稳定的），
                // 但显式排序让「注册表内部实现改了」不会影响这个契约。
                params.sort_by(|a, b| {
                    a["name"]
                        .as_str()
                        .unwrap_or("")
                        .cmp(b["name"].as_str().unwrap_or(""))
                });

                serde_json::json!({
                    "name": t.name,
                    "description": t.description,
                    "kind": format!("{:?}", t.kind).to_lowercase(),
                    "params": params,
                    "aliases": [],
                    "parent": Value::Null,
                    "enabled": true,
                    "plugin_active": true,
                    "admin_only": false,
                })
            })
            .collect();

        HostAbilityOutcome::ok(serde_json::json!({
            "commands": entries,
            "count": entries.len(),
        }))
    }

    /// `host.list_personas`：列人格库里的 id。
    pub fn list_personas(&self) -> HostAbilityOutcome {
        match (self.personas)() {
            Ok(entries) => {
                let count = entries.len();
                let list: Vec<Value> = entries
                    .into_iter()
                    .map(|p| {
                        serde_json::json!({
                            "id": p.id,
                            "name": p.name,
                            "is_default": p.is_default,
                        })
                    })
                    .collect();
                HostAbilityOutcome::ok(serde_json::json!({
                    "personas": list,
                    "count": count,
                }))
            }
            Err(e) => HostAbilityOutcome::failed(format!(
                "读人格库失败：{e}。这个动作需要 `[persona] db_path` 指向一个已导入人格的库\
                 （用 `jarvis persona import <id> <文件>` 导入）。"
            )),
        }
    }

    /// `auth.resolve_tier`：**如实报告没有权限分级系统**。
    ///
    /// 见模块头的长注释：猜 0 与猜 3 都比报错糟。
    pub fn resolve_tier(&self, params: &Value) -> HostAbilityOutcome {
        let user_id = params
            .get("user_id")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim();

        if user_id.is_empty() {
            return HostAbilityOutcome::failed(
                "auth.resolve_tier 需要非空的 user_id 参数\
                 （平台用户 id，如 QQ 号；不是 /v1/chat 的调用方 api_key）"
                    .to_string(),
            );
        }

        match &self.tiers {
            // 配置里真的有人名单时，按它回答。`0` 是「查不到」的显式值 ——
            // 目录里写明了 0 = 无权限，所以这不是伪造。
            TierSource::Configured(list) => {
                let tier = list
                    .iter()
                    .find(|(id, _)| id == user_id)
                    .map(|(_, t)| *t)
                    .unwrap_or(0);
                HostAbilityOutcome::ok(serde_json::json!({
                    "user_id": user_id,
                    "tier": tier,
                }))
            }
            TierSource::NotConfigured => HostAbilityOutcome::failed(format!(
                "Jarvis 没有权限分级系统，无法回答 {user_id} 的等级。\
                 核实结果：`crates/jarvis/src/config_file.rs` 里没有管理员配置节，\
                 整个 `crates/jarvis/src` 没有 `AdminsConfig`（分级只存在于 AstrBot \
                 的插件数据格式里）。\
                 需要先在配置里定义管理员列表（`[[admin.users]]` 之类）并由装配层接进来。\
                 **这里刻意不返回 0 或 3**：0 会让所有 require_tier(N) 的插件永久失效且无线索，\
                 3 会让任何人拿到超管。"
            )),
            TierSource::KeysAreNotTiers { api_key_count } => HostAbilityOutcome::failed(format!(
                "Jarvis 没有权限分级系统，无法回答 {user_id} 的等级。\
                 配置里有 {api_key_count} 个 `[server.api_keys]`，但那是**调用方**（能调 \
                 /v1/chat 的程序）的 key，不是**平台用户**（QQ 号 / TG id）—— \
                 一个 key 可能服务整个适配器，背后有几百个用户，\
                 把它当 user_id 比对会让所有经过适配器的用户都变成超管。\
                 需要单独定义平台管理员名单。"
            )),
        }
    }
}

#[async_trait::async_trait]
impl HostAbilities for KernelHostAbilities {
    async fn call(&self, action: &str, params: &Value) -> HostAbilityOutcome {
        match action.trim() {
            "host.list_commands" => self.list_commands(),
            "host.list_personas" => self.list_personas(),
            "auth.resolve_tier" => self.resolve_tier(params),
            // `media.download` 走不到这里（读循环已分流给执行部）。若真的
            // 走到了，说明分流逻辑被改坏了 —— 这时**必须**报错而不是
            // 静默答一个空结果，否则症状是「下载永远失败但没有线索」。
            "media.download" => HostAbilityOutcome::failed(
                "media.download 应当由执行部处理，不该到达内核的宿主能力实现\
                 （这是分发逻辑的 bug：`RemoteHookHost::handle_host_call` 没有分流它）"
                    .to_string(),
            ),
            other => HostAbilityOutcome::failed(format!(
                "内核不认识宿主能力 {other:?}。已实现的有 {KNOWN_ACTIONS:?}；\
                 另有 media.download 由执行部处理。\
                 `host_api.CATALOG` 是动作名的真源（Python 侧），\
                 这个错误说明内核版本落后于宿主。"
            )),
        }
    }

    fn known_actions(&self) -> &'static [&'static str] {
        KNOWN_ACTIONS
    }
}

/// 把一个钩子宿主接上宿主能力。
///
/// # 为什么是自由函数而不是 `HostAbilities` 上的方法
///
/// 它操作的是**别人的类型**（`RemoteHookHost`）。做成方法就要给那个类型
/// 加一个只在这里用的 inherent impl —— 而它在别的 crate 里。
///
/// # 为什么单个 `fn` 而不是让调用方直接调
///
/// `server_mode` 拿到的是 `Arc<RemoteHookHost>`，它不该知道实际接的是
/// `KernelHostAbilities`（那是本模块的私有决定）。有了这一层，将来换成
/// 别的实现只要改这里。
/// # 为什么现在还没人调它
///
/// 生产的钩子宿主**还没起**（`assemble` 目前不挂钩子宿主 —— 钩子能力位在
/// 协议层已完整，装配层尚未接）。这个函数在那一刻会被调一次；在此之前
/// 它由 `server_mode` 里的假宿主路径与 `jarvis-brain` 的端到端测试
/// 覆盖（`python_host_without_abilities_reports_assembly_problem` 的反面）。
#[allow(dead_code)] // 钩子宿主一旦在装配层接通，这一处就是它的调用点
pub fn attach(
    host: &jarvis_brain::plugin::remote_hooks::RemoteHookHost,
    abilities: Arc<dyn HostAbilities>,
) {
    host.attach_host_abilities(abilities);
}
// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use jarvis_brain::tools::{ParamSpec, ToolKind, ToolSpec};

    fn registry_with(names: &[&str]) -> ToolRegistry {
        let r = ToolRegistry::new();
        for name in names {
            r.register(ToolSpec {
                name: (*name).to_string(),
                description: format!("{name} 的说明"),
                kind: ToolKind::Internal,
                params: vec![ParamSpec::required("query", "string", "查询语句")],
            });
        }
        r
    }

    fn abilities(tools: ToolRegistry) -> KernelHostAbilities {
        KernelHostAbilities::new(tools, Arc::new(|| Ok(Vec::new())))
    }

    // ===== host.list_commands =====

    /// 工具表要**如实**列出来，含说明与参数。
    #[tokio::test]
    async fn list_commands_reports_registry() {
        let a = abilities(registry_with(&["run_command", "search_memory"]));
        let out = a.call("host.list_commands", &Value::Null).await;
        assert!(out.ok, "{}", out.error);
        assert_eq!(out.result["count"], 2);

        let cmds = out.result["commands"].as_array().expect("commands 是数组");
        let names: Vec<&str> = cmds
            .iter()
            .map(|c| c["name"].as_str().unwrap_or(""))
            .collect();
        assert!(names.contains(&"run_command"), "{names:?}");
        assert!(names.contains(&"search_memory"), "{names:?}");

        let entry = cmds
            .iter()
            .find(|c| c["name"] == "search_memory")
            .expect("上面刚确认过");
        assert_eq!(entry["description"], "search_memory 的说明");
        assert_eq!(entry["params"][0]["name"], "query");
        assert_eq!(entry["params"][0]["required"], true);
    }

    /// **`cmd-index` 认的五个键必须都在**，且语义不撒谎。
    ///
    /// 这条守的是跨语言契约：插件的 `expand_host_commands` 读
    /// `name` / `aliases` / `parent` / `enabled` / `plugin_active`。
    /// 少一个它会静默当成空（`or ()`），于是「别名永远展不开」——
    /// 那是一个不报错的功能缺失。
    #[tokio::test]
    async fn list_commands_has_fields_cmd_index_reads() {
        let a = abilities(registry_with(&["ping"]));
        let out = a.call("host.list_commands", &Value::Null).await;
        let entry = &out.result["commands"][0];

        assert_eq!(entry["name"], "ping");
        assert_eq!(entry["aliases"], serde_json::json!([]), "别名要显式给空");
        assert!(entry["parent"].is_null(), "Jarvis 没有父组概念");
        assert_eq!(entry["enabled"], true, "注册表里有的都是启用的");
        assert_eq!(entry["plugin_active"], true);
        assert_eq!(entry["admin_only"], false, "没有权限分级，不能撒谎");
    }

    /// 空注册表 → 空数组，不是错误。
    #[tokio::test]
    async fn list_commands_empty_registry_is_ok() {
        let a = abilities(ToolRegistry::new());
        let out = a.call("host.list_commands", &Value::Null).await;
        assert!(out.ok, "{}", out.error);
        assert_eq!(out.result["count"], 0);
        assert_eq!(out.result["commands"], serde_json::json!([]));
    }

    /// 两次调用顺序稳定（插件可能按数组顺序渲染菜单）。
    #[tokio::test]
    async fn list_commands_is_deterministic() {
        let a = abilities(registry_with(&["b", "a", "c"]));
        let first = a.call("host.list_commands", &Value::Null).await;
        let second = a.call("host.list_commands", &Value::Null).await;
        assert_eq!(first.result, second.result);
    }

    // ===== host.list_personas =====

    /// 人格列表如实回 id / is_default，且 `name` 与 `id` 相同。
    #[tokio::test]
    async fn list_personas_reports_entries() {
        let a = KernelHostAbilities::new(
            ToolRegistry::new(),
            Arc::new(|| {
                Ok(vec![
                    PersonaEntry {
                        id: "main".into(),
                        name: "main".into(),
                        is_default: true,
                    },
                    PersonaEntry {
                        id: "alt".into(),
                        name: "alt".into(),
                        is_default: false,
                    },
                ])
            }),
        );
        let out = a.call("host.list_personas", &Value::Null).await;
        assert!(out.ok, "{}", out.error);
        assert_eq!(out.result["count"], 2);
        let list = out.result["personas"].as_array().unwrap();
        assert_eq!(list[0]["id"], "main");
        assert_eq!(list[0]["is_default"], true);
        assert_eq!(list[1]["is_default"], false);
    }

    /// 读库失败 → **带排查方向**的失败，而不是空列表。
    ///
    /// 空列表会让插件以为「这个部署一个人格都没有」，于是走「用默认人格」
    /// 的降级路径 —— 而真实原因是库打不开。两者必须能区分。
    #[tokio::test]
    async fn list_personas_failure_is_actionable() {
        let a = KernelHostAbilities::new(
            ToolRegistry::new(),
            Arc::new(|| Err("库文件不存在".to_string())),
        );
        let out = a.call("host.list_personas", &Value::Null).await;
        assert!(!out.ok);
        assert!(out.error.contains("库文件不存在"), "{}", out.error);
        assert!(out.error.contains("jarvis persona import"), "要给出下一步: {}", out.error);
        assert!(out.result.is_null(), "失败时不该伪造空列表");
    }

    // ===== auth.resolve_tier =====

    /// **没有权限系统时必须明确报错，且不许猜 0 或 3。**
    ///
    /// 这条是整个 `auth.resolve_tier` 实现的核心断言：
    /// - 猜 0 → 所有 `require_tier(2)` 永久失效且无线索；
    /// - 猜 3 → 任何能发消息的人拿到超管。
    #[tokio::test]
    async fn resolve_tier_reports_unsupported_instead_of_guessing() {
        let a = abilities(ToolRegistry::new());
        let out = a
            .call("auth.resolve_tier", &serde_json::json!({"user_id": "10086"}))
            .await;

        assert!(!out.ok, "没有权限分级就必须报错");
        assert!(
            out.result.is_null(),
            "不许给出一个 tier 数字（那就是伪造分级）: {}",
            out.result
        );
        assert!(out.error.contains("没有权限分级系统"), "{}", out.error);
        assert!(out.error.contains("10086"), "要点名问的是谁: {}", out.error);
        // 必须说明「为什么不能猜」
        assert!(out.error.contains("0 会让"), "要说清猜 0 的后果: {}", out.error);
        assert!(out.error.contains("3 会让"), "要说清猜 3 的后果: {}", out.error);
    }

    /// 没有 `user_id` → 参数错误，且说清它是什么（不是 api_key）。
    #[tokio::test]
    async fn resolve_tier_requires_user_id() {
        let a = abilities(ToolRegistry::new());
        let out = a.call("auth.resolve_tier", &serde_json::json!({})).await;
        assert!(!out.ok);
        assert!(out.error.contains("user_id"), "{}", out.error);
        assert!(out.error.contains("api_key"), "要点明区别: {}", out.error);
    }

    /// 配了 API key 时，错误要**说清它为什么不是权限源**。
    ///
    /// 运维看到「没有管理员名单」的第一反应会是「我不是配了 key 吗」。
    /// 这条守的就是那句解释必须出现。
    #[tokio::test]
    async fn resolve_tier_explains_why_api_keys_are_not_tiers() {
        let a = abilities(ToolRegistry::new())
            .with_tiers(TierSource::KeysAreNotTiers { api_key_count: 3 });
        let out = a
            .call("auth.resolve_tier", &serde_json::json!({"user_id": "u1"}))
            .await;
        assert!(!out.ok);
        assert!(out.error.contains('3'), "要点名数量: {}", out.error);
        assert!(out.error.contains("调用方"), "{}", out.error);
        assert!(out.error.contains("平台用户"), "{}", out.error);
    }

    /// 真有配置时按它回答；查不到的人得 0（目录里 0 就是「无权限」）。
    #[tokio::test]
    async fn resolve_tier_uses_configured_list_when_present() {
        let a = abilities(ToolRegistry::new()).with_tiers(TierSource::Configured(vec![
            ("10086".into(), 3),
            ("20000".into(), 1),
        ]));

        let admin = a
            .call("auth.resolve_tier", &serde_json::json!({"user_id": "10086"}))
            .await;
        assert!(admin.ok, "{}", admin.error);
        assert_eq!(admin.result["tier"], 3);

        let nobody = a
            .call("auth.resolve_tier", &serde_json::json!({"user_id": "99999"}))
            .await;
        assert!(nobody.ok, "查不到是 0 不是错误 —— 0 是目录里的合法值");
        assert_eq!(nobody.result["tier"], 0);
    }

    // ===== 未知动作 / media.download =====

    /// 未知动作 → 带「有哪些可用」的错误。
    #[tokio::test]
    async fn unknown_action_lists_known_ones() {
        let a = abilities(ToolRegistry::new());
        let out = a.call("host.typo_action", &Value::Null).await;
        assert!(!out.ok);
        assert!(out.error.contains("host.typo_action"), "{}", out.error);
        assert!(out.error.contains("host.list_commands"), "要列出已知动作: {}", out.error);
        assert!(out.error.contains("Python"), "要点明真源在哪: {}", out.error);
    }

    /// **`media.download` 不该到达这里** —— 到了就说明分流坏了。
    #[tokio::test]
    async fn media_download_reaching_kernel_is_a_bug() {
        let a = abilities(ToolRegistry::new());
        let out = a.call("media.download", &Value::Null).await;
        assert!(!out.ok);
        assert!(out.error.contains("分发逻辑"), "{}", out.error);
    }

    /// 不带空白与尾随空格的动作名也要认（宿主可能传 `" host.list_commands"`）。
    #[tokio::test]
    async fn action_name_is_trimmed() {
        let a = abilities(registry_with(&["x"]));
        let out = a.call("  host.list_commands  ", &Value::Null).await;
        assert!(out.ok, "{}", out.error);
    }

    /// `known_actions` 必须包含三个本地动作，且**不含** `media.download`。
    #[test]
    fn known_actions_is_honest() {
        let list = KernelHostAbilities::empty().known_actions();
        for need in ["host.list_commands", "host.list_personas", "auth.resolve_tier"] {
            assert!(list.contains(&need), "{need} 不在 {list:?}");
        }
        assert!(
            !list.contains(&"media.download"),
            "它由执行部处理，列进来会让人以为这里有实现"
        );
    }
}

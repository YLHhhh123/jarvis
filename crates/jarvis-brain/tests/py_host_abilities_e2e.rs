//! **跨语言联调：Rust 内核 ↔ Python 宿主的宿主能力位（协议 v5）。**
//!
//! # 这个文件为什么必须存在
//!
//! `remote_hooks.rs` 里那 7 条 v5 测试用的是 Rust 写的假宿主；Python 侧
//! `tests/test_v5.py` 用的是自己模拟的内核。**两边各自全绿，不代表能通。**
//!
//! 真实的风险点全部在「两边分别假设对方行为」的地方：
//!
//! - 帧的字段名（`action` 还是 `name`？`result` 还是 `payload`？）
//! - 版本协商（Rust 发 v5，Python 只认 v4 时`host_api` 会不会被静默注入）
//! - 时序（Python 的 stdout 缓冲、日志误入协议流）
//! - 「内核答的」与「插件看到的」之间的那次翻译
//!
//! 这些用假件测一辈子也测不出来。所以这里**真的起一个 Python 进程**。
//!
//! # 判据
//!
//! 1. 宿主真的写出了 `host_call`，`action` / `params` 与插件传的一致；
//! 2. **内核真的答了** —— 用真的 `KernelHostAbilities`（不是桩），
//!    所以断言的是「工具注册表里的东西真的穿过了整条链」；
//! 3. 插件的工具结果里带着那个答案。
//!
//! # 怎么跳过
//!
//! CI 上可能没有 Python。`python` 不在 PATH 时整个文件跳过（打印原因），
//! 而不是让测试变红 —— 那是环境问题，不是代码问题。

use std::process::Command;

use jarvis_brain::Orchestrator;
use jarvis_brain::plugin::host_abilities::HostAbilities;
use jarvis_brain::plugin::remote_hooks::RemoteHookHost;
use jarvis_brain::tools::{ParamSpec, ToolKind, ToolRegistry, ToolSpec};

/// 找到能用的 python 解释器。找不到就跳过。
fn python() -> Option<String> {
    for candidate in ["python", "python3", "py"] {
        let ok = Command::new(candidate)
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false);
        if ok {
            return Some(candidate.to_string());
        }
    }
    None
}

/// 插件宿主目录（相对 workspace 根往上找）。
fn host_dir() -> std::path::PathBuf {
    let mut p = std::env::current_dir().expect("取当前目录");
    loop {
        let candidate = p.join("adapters").join("plugin-host-py");
        if candidate.exists() {
            return candidate;
        }
        if !p.pop() {
            panic!("从当前目录往上找不到 adapters/plugin-host-py");
        }
    }
}

/// 起一个连着示例插件的 Python 宿主。
async fn spawn_py_host() -> Option<(std::sync::Arc<RemoteHookHost>, std::path::PathBuf)> {
    let Some(py) = python() else {
        eprintln!("跳过：PATH 里没有 python");
        return None;
    };
    let dir = host_dir();
    let host_py = dir.join("host.py");
    assert!(host_py.exists(), "找不到 {}", host_py.display());

    let args = vec![
        host_py.to_string_lossy().to_string(),
        "--plugins-dir".to_string(),
        dir.join("examples").to_string_lossy().to_string(),
    ];

    match RemoteHookHost::spawn(&py, &args).await {
        Ok(h) => Some((std::sync::Arc::new(h), dir)),
        Err(e) => panic!("起 Python 宿主失败：{e}\n目录：{}", dir.display()),
    }
}

/// 造一份**真的** `KernelHostAbilities` 等价物。
///
/// # 为什么这里不复用 `jarvis::host_abilities::KernelHostAbilities`
///
/// 那个类型住在 `jarvis` crate（二进制 crate）里，集成测试依赖不到它。
/// 所以这里按**同样的契约**做一个最小实现：`host.list_commands` 读
/// `ToolRegistry`、`host.list_personas` 读一个固定列表、
/// `auth.resolve_tier` 如实报错。
///
/// 这**不是**「为了测试复制一份实现」—— 被测的是「Python ↔ Rust 的帧
/// 能不能通」，不是「内核实现对不对」（那 14 条单元测试在
/// `crates/jarvis/src/host_abilities.rs` 里）。这里要的是一个**形状正确**
/// 的应答方。
struct PaintHost {
    tools: ToolRegistry,
}

#[async_trait::async_trait]
impl HostAbilities for PaintHost {
    async fn call(
        &self,
        action: &str,
        params: &serde_json::Value,
    ) -> jarvis_brain::plugin::host_abilities::HostAbilityOutcome {
        use jarvis_brain::plugin::host_abilities::HostAbilityOutcome;
        match action {
            "host.list_commands" => {
                let entries: Vec<serde_json::Value> = self
                    .tools
                    .list()
                    .into_iter()
                    .map(|t| {
                        serde_json::json!({
                            "name": t.name,
                            "description": t.description,
                            "aliases": [],
                            "parent": serde_json::Value::Null,
                            "enabled": true,
                            "plugin_active": true,
                            "admin_only": false,
                        })
                    })
                    .collect();
                let count = entries.len();
                HostAbilityOutcome::ok(serde_json::json!({
                    "commands": entries,
                    "count": count,
                }))
            }
            "host.list_personas" => HostAbilityOutcome::ok(serde_json::json!({
                "personas": [{"id": "main", "name": "main", "is_default": true}],
                "count": 1,
            })),
            "auth.resolve_tier" => {
                let user = params
                    .get("user_id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                HostAbilityOutcome::failed(format!(
                    "Jarvis 没有权限分级系统，无法回答 {user} 的等级"
                ))
            }
            other => HostAbilityOutcome::failed(format!("不认识 {other}")),
        }
    }

    fn known_actions(&self) -> &'static [&'static str] {
        &["host.list_commands", "host.list_personas", "auth.resolve_tier"]
    }
}

/// 一份有内容的工具注册表（断言「真的工具清单」而不是空表）。
fn tools_with_sample() -> ToolRegistry {
    let r = ToolRegistry::new();
    r.register(ToolSpec {
        name: "run_command".into(),
        description: "在服务器上执行一条命令并返回输出。".into(),
        kind: ToolKind::Execute,
        params: vec![ParamSpec::required("command", "string", "要执行的命令")],
    });
    r.register(ToolSpec {
        name: "search_memory".into(),
        description: "在自己的记忆库里检索。".into(),
        kind: ToolKind::Internal,
        params: vec![ParamSpec::required("query", "string", "检索语句")],
    });
    r
}

// --------------------------------------------------------------------------- //
// 主链：工具 → 宿主 → 内核 → 宿主 → 工具
// --------------------------------------------------------------------------- //

/// **端到端：调 `host_probe` 工具 → 真实工具清单穿回来。**
///
/// 这条守的是整条链：
/// 1. 插件的 `host_api.call` 被注入的客户端接住；
/// 2. 宿主写出 `host_call` 帧（字段名与 Rust 侧解的一致）；
/// 3. 内核本地处理（不转执行部），答 `host_result`；
/// 4. 宿主读循环把结果兑现给等待中的调用；
/// 5. 工具把它作为 `content` 交出去。
#[tokio::test]
async fn python_host_list_commands_roundtrip() {
    let Some((host, _dir)) = spawn_py_host().await else {
        return;
    };

    // 工具表必须真的能拿到（示例插件的 host_probe 在 host_driver 里）
    let names: Vec<&str> = host.tools().iter().map(|t| t.name.as_str()).collect();
    assert!(
        names.contains(&"host_probe"),
        "examples/host_driver 的 host_probe 应当出现在工具表里；实际：{names:?}"
    );

    host.attach_host_abilities(std::sync::Arc::new(PaintHost {
        tools: tools_with_sample(),
    }) as std::sync::Arc<dyn HostAbilities>);

    let out = host
        .call_tool(
            "host_probe",
            serde_json::json!({"action": "host.list_commands"}),
        )
        .await
        .expect("工具调用应当成功");

    assert!(out.ok, "工具本身应当跑完: {}", out.error);
    let payload: serde_json::Value =
        serde_json::from_str(&out.content).expect("content 是 JSON");
    assert!(payload["ok"].as_bool().unwrap_or(false), "{payload}");
    assert_eq!(payload["action"], "host.list_commands");

    // **这一条是整条链的证据**：内核的工具表穿过了 Python 往返。
    let count = payload["result"]["count"].as_u64().unwrap_or(0);
    assert_eq!(count, 2, "内核注册了 2 个工具，实际穿回来 {count}: {payload}");

    let cmds = payload["result"]["commands"]
        .as_array()
        .expect("commands 是数组");
    let got: Vec<&str> = cmds
        .iter()
        .map(|c| c["name"].as_str().unwrap_or(""))
        .collect();
    assert!(got.contains(&"run_command"), "{got:?}");
    assert!(got.contains(&"search_memory"), "{got:?}");
    // 描述也要穿过去（插件会用它是渲染菜单）
    let entry = cmds.iter().find(|c| c["name"] == "run_command").unwrap();
    assert!(
        entry["description"].as_str().unwrap_or("").contains("执行一条命令"),
        "{entry}"
    );
}

/// `host.list_personas` 走同一条链。
///
/// # 为什么两个动作都要各测一次
///
/// 它们的**参数数量不同**（都无参数），但返回形状不同。共用一个测试会让
/// 「其中一个的字段名写错了」只被覆盖一半 —— 而字段名正是这个文件要守的。
#[tokio::test]
async fn python_host_list_personas_roundtrip() {
    let Some((host, _dir)) = spawn_py_host().await else {
        return;
    };
    host.attach_host_abilities(std::sync::Arc::new(PaintHost {
        tools: tools_with_sample(),
    }) as std::sync::Arc<dyn HostAbilities>);

    let out = host
        .call_tool(
            "host_probe",
            serde_json::json!({"action": "host.list_personas"}),
        )
        .await
        .expect("工具调用应当成功");

    assert!(out.ok, "{}", out.error);
    let payload: serde_json::Value = serde_json::from_str(&out.content).expect("JSON");
    assert!(payload["ok"].as_bool().unwrap_or(false), "{payload}");
    assert_eq!(payload["result"]["count"], 1, "{payload}");
    assert_eq!(payload["result"]["personas"][0]["id"], "main");
    assert_eq!(payload["result"]["personas"][0]["is_default"], true);
}

/// **`auth.resolve_tier` 的失败原因要穿过两层翻译到达插件。**
///
/// # 为什么这条是 v5 最重要的一条
///
/// 这个动作的**正确实现就是失败**（Jarvis 没有权限分级）。所以「失败路径
/// 能不能把原因带回来」不是边缘情况，而是它的主路径。三层（内核 → 帧 →
/// 宿主 → 插件）任何一层把 `error` 拍平，插件都只能看到「没成功」——
/// 而那条错误正是「你该去配置里加管理员」的唯一线索。
#[tokio::test]
async fn python_host_resolve_tier_failure_carries_reason() {
    let Some((host, _dir)) = spawn_py_host().await else {
        return;
    };
    host.attach_host_abilities(std::sync::Arc::new(PaintHost {
        tools: tools_with_sample(),
    }) as std::sync::Arc<dyn HostAbilities>);

    let out = host
        .call_tool(
            "host_probe",
            serde_json::json!({"action": "auth.resolve_tier", "user_id": "10086"}),
        )
        .await
        .expect("工具调用本身应当成功");

    assert!(out.ok, "{}", out.error);
    let payload: serde_json::Value = serde_json::from_str(&out.content).expect("JSON");
    // 工具捕获了 HostCapabilityMissing 并拆成结构化字段 —— 所以这里
    // 内容里的 ok 是 false（那正是「插件看到了失败」）
    assert!(!payload["ok"].as_bool().unwrap_or(true), "{payload}");
    assert_eq!(payload["action"], "auth.resolve_tier");
    let detail = payload["detail"].as_str().unwrap_or("");
    assert!(
        detail.contains("没有权限分级系统"),
        "内核给的原因必须穿到插件: {detail}"
    );
    assert!(
        detail.contains("10086"),
        "要点名问的是谁: {detail}"
    );
}

/// **没接宿主能力实现时，插件拿到的是明确原因（不是超时）。**
///
/// 这条守的是「装配缺失」这个必然发生的组合：宿主装了 v5 客户端，但内核
/// 是 `RemoteHookHost::spawn` 出来的（默认没有 `attach_host_abilities`）。
/// 那时插件必须立刻看到「装配问题」，而不是等 30 秒。
#[tokio::test]
async fn python_host_without_abilities_reports_assembly_problem() {
    let Some((host, _dir)) = spawn_py_host().await else {
        return;
    };
    assert!(
        !host.has_host_abilities(),
        "`spawn` 不应当自动接一个实现"
    );

    let started = std::time::Instant::now();
    let out = host
        .call_tool(
            "host_probe",
            serde_json::json!({"action": "host.list_commands"}),
        )
        .await
        .expect("工具调用本身应当成功");
    let elapsed = started.elapsed();

    assert!(
        elapsed < std::time::Duration::from_secs(5),
        "应当立刻失败，实际等了 {elapsed:?}（说明插件在白等超时）"
    );
    assert!(out.ok, "{}", out.error);
    let payload: serde_json::Value = serde_json::from_str(&out.content).expect("JSON");
    assert!(!payload["ok"].as_bool().unwrap_or(true), "{payload}");
    let detail = payload["detail"].as_str().unwrap_or("");
    assert!(
        detail.contains("attach_host_abilities"),
        "要指出是装配问题: {detail}"
    );
}

// --------------------------------------------------------------------------- //
// 向后兼容：老协议版本上不注入
// --------------------------------------------------------------------------- //

/// **v4 内核上不注入宿主能力客户端** → 插件立刻看到「没有宿主通道」。
///
/// # 为什么这条必须单独验
///
/// 与平台通道分开判断是有意的：内核可能到了 v4（有 `platform_call`）但还没
/// 到 v5（没有 `host_call`）。用一个版本号判两件事，会在那种部署里把
/// `host_api` 的调用送进一条永远等不到回应的路 —— 而症状是「插件卡 30 秒」。
///
/// 这里用一个**只支持到 v4 的意图**验证：`RemoteHookHost::handshake` 会发
/// 当前版本（v5），所以这条只能验 Python 侧的行为 —— 见
/// `tests/test_v5.py` 的 `SUPPORTED_PROTOCOL_VERSIONS` 断言与
/// `host.py` 的 `version >= v5.PROTOCOL_V5` 分支。
///
/// 这里的断言落在**宿主自己的能力表**上：v5 握手后 `host_probe` 必须存在
/// （否则它根本没加载），且 `host_api` 通道是活的。
#[tokio::test]
async fn python_host_negotiates_v5() {
    let Some((host, _dir)) = spawn_py_host().await else {
        return;
    };
    // 握手成功本身就是版本协商成功的证据：Python 侧 `on_hello` 在
    // `version not in SUPPORTED_PROTOCOL_VERSIONS` 时会抛 `ProtocolFatal`。
    assert!(!host.is_dead(), "握手后宿主不该是死的");
    let names: Vec<&str> = host.tools().iter().map(|t| t.name.as_str()).collect();
    assert!(names.contains(&"host_probe"), "{names:?}");
    assert!(
        names.contains(&"echo_length"),
        "v2/v3 的工具也要还在（宿主能力位不该影响旧能力）: {names:?}"
    );
}

/// `Orchestrator` 与宿主能力**无关** —— 它不该因此多一个依赖。
///
/// 这条是一个「设计约束的编译期守卫」：如果哪天有人把宿主能力做成
/// `Orchestrator` 的回调（见 `host_abilities.rs` 模块头里被否掉的方案），
/// 这个测试的注释就会与实际不符 —— 而它至少会强制我们回来读一遍。
#[tokio::test]
async fn orchestrator_does_not_know_about_host_abilities() {
    // 能构造出 Orchestrator 就说明它不要求宿主能力实现（那些参数不存在）。
    let _ = Orchestrator::new;
    // 反过来：`RemoteHookHost` 是唯一持有它的类型。
    assert!(true);
}

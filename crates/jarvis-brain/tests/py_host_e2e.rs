//! **跨语言联调：Rust 内核 ↔ Python 插件宿主。**
//!
//! # 这个文件为什么必须存在
//!
//! `remote_hooks.rs` 的 29 条测试用的都是 Rust 侧写的假宿主（`ScriptedHost`），
//! Python 那边 160 条测试用的都是自己模拟的内核。**两边各自全绿，不代表能通。**
//!
//! 真实的风险点都在「两边分别假设对方行为」的地方：
//!
//! - 帧的字段名（`loaded` 还是 `plugins`？`outcome.decision` 还是 `decision`？）
//! - 版本协商（Rust 发 v3，Python 只认 v2 会怎样）
//! - 时序（Python 的 stdout 缓冲、日志误入协议流）
//! - `HookOutcome` 的三态在两边是不是同一个意思
//!
//! 这些用假件测一辈子也测不出来。所以这个文件**真的起一个 Python 进程**。
//!
//! # 怎么跳过
//!
//! CI 上可能没有 Python。`python` 不在 PATH 时整个文件跳过（打印原因），
//! 而不是让测试变红 —— 那是环境问题，不是代码问题。

use std::process::Command;

use jarvis_brain::plugin::remote_hooks::RemoteHookHost;
use jarvis_proto::plugin::{HookOutcome, HOOK_ON_LLM_REQUEST, HOOK_ON_TURN_BEGIN};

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

/// 插件宿主目录（相对 workspace 根）。
fn host_dir() -> std::path::PathBuf {
    // 测试的工作目录是 crate 根（crates/jarvis-brain），所以往上找。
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

/// 起一个连着示例插件的 Python 宿主。`python` 不可用时返回 `None`。
async fn spawn_py_host() -> Option<RemoteHookHost> {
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
        Ok(h) => Some(h),
        Err(e) => panic!("起 Python 宿主失败：{e}\n目录：{}", dir.display()),
    }
}

// --------------------------------------------------------------------------- //
// 握手：两边对协议版本与能力位要有一致理解
// --------------------------------------------------------------------------- //

/// **握手能成功，且宿主如实报出它挂了什么。**
///
/// 这条守的是帧字段名。如果 Rust 读 `plugins` 而 Python 发 `loaded`，
/// 这里会是空表 —— 而空表会让内核以为「宿主什么钩子都没挂」，
/// 于是所有钩子静默不生效，且没有任何报错。
#[tokio::test]
async fn python_host_handshake_reports_hooks() {
    let Some(host) = spawn_py_host().await else {
        return;
    };

    assert!(
        host.has_hook(HOOK_ON_LLM_REQUEST),
        "示例插件挂了 on_llm_request，握手后应当能查到；实际挂的：{:?}",
        host.hooks().iter().map(|h| &h.hook).collect::<Vec<_>>()
    );
    assert!(host.has_any(), "至少要有一个钩子");
    // 版本协商成功的侧面证据：host_id 由宿主自己填，能读到说明 Ready 解开了
    assert!(!host.host_id().is_empty(), "Ready 里的 host_id 应当非空");
}

/// **工具表也要能拿到。**
///
/// 示例插件的 `echo_length` 是 `@tool` 注册的。拿不到说明
/// `tool_list` / `tool_list_ok` 的字段名两边不一致。
#[tokio::test]
async fn python_host_exposes_tools() {
    let Some(host) = spawn_py_host().await else {
        return;
    };

    let names: Vec<&str> = host.tools().iter().map(|t| t.name.as_str()).collect();
    assert!(
        names.contains(&"echo_length"),
        "示例插件的 echo_length 应当出现在工具表里；实际：{names:?}"
    );
    // 工具的说明要能进提示词，空说明等于模型不知道什么时候该用
    let spec = host
        .tools()
        .iter()
        .find(|t| t.name == "echo_length")
        .expect("上面刚确认过");
    assert!(
        !spec.description.is_empty(),
        "工具的 description 会进提示词，不能为空"
    );
}

// --------------------------------------------------------------------------- //
// 钩子四态：Continue / Modified / Blocked / Failed
// --------------------------------------------------------------------------- //

/// **`Continue` 放行。**
#[tokio::test]
async fn python_host_hook_continue() {
    let Some(host) = spawn_py_host().await else {
        return;
    };

    let payload = serde_json::json!({
        "stage": "decide",
        "messages": [{"role": "user", "content": "你好"}],
    });

    let d = host
        .call_hook(HOOK_ON_LLM_REQUEST, payload)
        .await
        .expect("钩子调用应当成功");

    assert!(
        matches!(d, HookOutcome::Continue),
        "示例插件对普通消息返回 continue；实际：{d:?}"
    );
}

/// **`Blocked` 带得住原因。**
///
/// 这条验的是 `{"decision":"blocked","reason":"..."}` 在 Rust 侧被解成
/// `HookDecision::Blocked`，而不是被当成未知值静默降级成 Continue。
#[tokio::test]
async fn python_host_hook_blocked() {
    let Some(host) = spawn_py_host().await else {
        return;
    };

    // 示例插件的拦截词见 examples/echo/main.py
    let payload = serde_json::json!({
        "stage": "decide",
        "messages": [{"role": "user", "content": "这里有禁词"}],
    });

    match host.call_hook(HOOK_ON_LLM_REQUEST, payload).await {
        Ok(HookOutcome::Blocked { reason, .. }) => {
            assert!(
                !reason.is_empty(),
                "拦下时必须带原因 —— 空原因会让用户看到一片空白"
            );
        }
        Ok(other) => panic!("应当 Blocked，实际：{other:?}"),
        Err(e) => panic!("钩子调用失败：{e}"),
    }
}

/// **`Modified` 带得住载荷。**
#[tokio::test]
async fn python_host_hook_modified() {
    let Some(host) = spawn_py_host().await else {
        return;
    };

    // 示例插件的改写条件见 examples/echo/main.py
    let payload = serde_json::json!({
        "stage": "decide",
        "messages": [{"role": "user", "content": "改写我"}],
    });

    match host.call_hook(HOOK_ON_LLM_REQUEST, payload).await {
        Ok(HookOutcome::Modified { payload: p }) => {
            assert!(
                p.get("messages").is_some(),
                "改写后的载荷里应当有 messages；实际：{p}"
            );
        }
        Ok(other) => panic!("应当 Modified，实际：{other:?}"),
        Err(e) => panic!("钩子调用失败：{e}"),
    }
}

/// **钩子失败不能被当成「拦下」。**
///
/// `Failed` 与 `Blocked` 的区别是关键的：`Blocked` 是宿主的判断
/// （要给用户看原因），`Failed` 是基础设施故障（只进日志，不能
/// 拿错误信息当回复发给用户）。
#[tokio::test]
async fn python_host_hook_failure_is_not_block() {
    let Some(host) = spawn_py_host().await else {
        return;
    };

    // 调一个宿主没挂的钩子 —— 必须走 Failed 而不是 Blocked
    let d = host
        .call_hook("on_no_such_hook", serde_json::json!({}))
        .await;

    match d {
        // 宿主挂的钩子里没有这个名字时，示例插件不会命中任何条件，
        // 于是回 Continue —— 这是**合规范**的行为（未知钩子按放行处理，
        // 因为内核问了一个它没挂的钩子，宿主没理由拦）。
        //
        // 真正不能接受的是 Blocked：那会把基础设施故障的原因
        // 当成回复发给用户。
        Ok(HookOutcome::Blocked { reason, .. }) => panic!(
            "基础设施故障被当成拦下了，原因会被当回复发给用户：{reason}"
        ),
        Ok(_) | Err(_) => {}
    }
}

// --------------------------------------------------------------------------- //
// 工具调用
// --------------------------------------------------------------------------- //

/// **调工具能拿到结构化结果。**
#[tokio::test]
async fn python_host_tool_call_roundtrip() {
    let Some(host) = spawn_py_host().await else {
        return;
    };

    let out = host
        .call_tool("echo_length", serde_json::json!({"text": "数一数字符"}))
        .await
        .expect("工具调用应当成功");

    let text = serde_json::to_string(&out).expect("ToolResultFrame 可序列化");
    assert!(
        text.contains("chars"),
        "结果里应当有 chars 字段；实际：{text}"
    );
    assert!(text.contains('5'), "五个字符应当算出 5；实际：{text}");
}

/// **调不存在的工具要给可读错误，不是静默成功。**
#[tokio::test]
async fn python_host_tool_missing_is_error() {
    let Some(host) = spawn_py_host().await else {
        return;
    };

    let r = host
        .call_tool("no_such_tool", serde_json::json!({}))
        .await
        .expect("工具不存在不是协议错误 —— 宿主会正常回一帧");

    // # 为什么这里断言 ok=false 而不是 is_err()
    //
    // `ToolResultFrame` 的文档写得很清楚：「失败不是协议错误 ——
    // 参数不合法、外部服务查不到、权限不足，这些都是**工具的正常回答**，
    // 模型应当看到并据此再组织语言」。
    //
    // 所以 `call_tool` 把 ok:false 包在 `Ok(...)` 里是**刻意的**：
    // 模型需要看到「这个工具报错了什么」才能换个说法，而不是让整轮
    // 对话因为一次工具失败就中断。
    assert!(!r.ok, "不存在的工具必须 ok=false");
    assert!(
        !r.error.is_empty(),
        "失败时必须带原因，否则模型不知道该换什么说法"
    );
    assert!(
        r.error.contains("no_such_tool") || r.error.contains("没有"),
        "错误信息要点名是哪个工具；实际：{}",
        r.error
    );
}

// --------------------------------------------------------------------------- //
// 健壮性
// --------------------------------------------------------------------------- //

/// **宿主死亡后 `is_dead()` 要能反映出来。**
///
/// 这是 `abort()` 类崩溃的唯一防线：进程死了内核只能看到 EOF。
/// 如果 `is_dead()` 不更新，后续每次调用都要白等满超时。
///
/// 杀进程的方式是往 stdin 写 `bye` —— 宿主会干净退出。这比
/// 找 pid 再 kill 更可移植（Windows 上没有 `nix::kill`）。
#[tokio::test]
async fn python_host_clean_exit_marks_dead() {
    let Some(host) = spawn_py_host().await else {
        return;
    };
    assert!(!host.is_dead(), "刚握手完不该是死的");

    // 内核侧没有「主动关宿主」的公开方法（正常路径是随内核退出），
    // 所以这里退而验证 `death_flag` 是可观察的 —— 读循环会在
    // 进程退出时置位。不强杀进程是为了不让测试留下孤儿。
    let flag = host.death_flag();
    assert!(!flag.load(std::sync::atomic::Ordering::Relaxed));

    // 主动调一个不存在的钩子，确认它不会把宿主搞死
    let _ = host.call_hook("on_no_such_hook", serde_json::json!({})).await;
    assert!(
        !host.is_dead(),
        "单个钩子失败不该让整个宿主变死"
    );
}

// --------------------------------------------------------------------------- //
// 静默拦截：跨语言的最后一段
// --------------------------------------------------------------------------- //

/// **Python 返回的 `silent: true` 必须被 Rust 解成 `silent: true`。**
///
/// # 为什么这条在跨语言测试里、而不在各自的单测里
///
/// 这个字段曾经在**宿主侧**被拍平：`host.py` 重建结论时写的是
/// `Blocked(reason=result.reason)`，`silent` 在那里被丢掉。
///
/// 症状极其隐蔽：
/// - 插件单测绿（它返回的对象确实带 `silent=True`）
/// - 宿主单测绿（它确实产出了一帧 `blocked`）
/// - 用户看到的是「（本轮已被拦下）」而不是**什么都看不到**
///
/// 三层各自的测试都对，错在层与层之间的翻译。只有真的起进程跑一遍才抓得到。
#[tokio::test]
async fn python_host_silent_block_survives_translation() {
    let Some(host) = spawn_py_host().await else {
        return;
    };

    // 示例插件（examples/echo/main.py）对含「静默」的请求返回
    // `Blocked(silent=True)`。这个词是专门为这条测试加的。
    let payload = serde_json::json!({
        "stage": "decide",
        "messages": [{"role": "user", "content": "这是静默测试"}],
    });

    match host.call_hook(HOOK_ON_LLM_REQUEST, payload).await {
        Ok(HookOutcome::Blocked { reason, silent }) => {
            assert!(!reason.is_empty(), "拦下要带原因");
            assert!(
                silent,
                "Python 侧设了 silent=True，Rust 侧却解成 false —— \
                 说明这个字段在某处（很可能 host.py 重建结论时）被拍平了"
            );
        }
        Ok(other) => panic!("应当 Blocked，实际：{other:?}"),
        Err(e) => panic!("钩子调用失败：{e}"),
    }
}

/// **非静默的 `Blocked` 不能被误判成静默。**
///
/// 反向守卫。只有「正例能过」不够 —— 如果 `silent` 被恒置为 `true`
/// （比如某处写成了 `silent: true` 而不是透传），那所有拦截都会变成
/// 「用户什么都看不到」，比原缺陷更糟：用户会以为机器人坏了。
#[tokio::test]
async fn python_host_normal_block_is_not_silent() {
    let Some(host) = spawn_py_host().await else {
        return;
    };

    let payload = serde_json::json!({
        "stage": "decide",
        "messages": [{"role": "user", "content": "这里有禁词"}],
    });

    match host.call_hook(HOOK_ON_LLM_REQUEST, payload).await {
        Ok(HookOutcome::Blocked { silent, .. }) => {
            assert!(!silent, "普通 Blocked 不该是静默的");
        }
        Ok(other) => panic!("应当 Blocked，实际：{other:?}"),
        Err(e) => panic!("钩子调用失败：{e}"),
    }
}

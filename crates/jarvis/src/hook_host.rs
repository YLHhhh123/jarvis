//! 装配跨进程钩子宿主（`[hooks]`）。
//!
//! # 这一层补的是什么
//!
//! 在此之前，Jarvis 的插件机制有**两条互不相交的路径**：
//!
//! ```text
//! 路径 A（进程内，一直在用）
//!   assemble.rs → PluginRegistry::with_builtins() → 8 个编译进二进制的 Rust 插件
//!
//! 路径 B（跨进程，协议 v3/v4/v5 全实现、2253 条测试全绿，但**从没被装配过**）
//!   Python host.py ←→ RemoteHookHost ←→ HookDispatcher ←→ Orchestrator
//! ```
//!
//! 路径 B 的每一段都验过：帧编解码、读循环、平台动作转发、宿主能力、
//! 64 个已移植插件。**唯独「把它接到装配层」这一步没做** ——
//! 所以那些能力在真实部署里一次都用不上。
//!
//! 这个模块就是那一步。
//!
//! # 起不来时的行为
//!
//! **记下来，继续跑。** 理由在 [`spawn_hook_host`] 的文档里。
//!
//! # 为什么参数拼装要这么小心
//!
//! `RemoteHookHost::spawn` 起的是一个**外部进程**。它的工作目录、参数、
//! 解释器位置全部由配置决定，而配置是人写的。所以这里的每一步都要给出
//! 能照着做的错误信息 —— 一个「启动失败」加一个 `Errno` 等于没说话。

use std::path::{Path, PathBuf};
use std::sync::Arc;

use jarvis_brain::plugin::remote_hooks::RemoteHookHost;

use crate::config_file::AppConfig;

/// 按配置起一个钩子宿主，并把执行部与宿主能力接上。
///
/// # 为什么失败不往上抛
///
/// 调用方（`assemble`）会用 `match` 接住 `Err` 并继续装 —— 插件是**增强**，
/// 不是前提。一个插件宿主挂了不该让整个服务拒绝启动：那样一次配置手滑
/// 就等于全站不可用，而实际损失的只是「业务插件不工作」，对话本身还好好的。
///
/// 对比 `[llm] isolate`：那边起不来会 `?` 掉，因为没有模型就没有对话 ——
/// 那是前提。区别不在「重不重要」，在「没有它还能不能说话」。
///
/// # 三步
///
/// 1. **解析路径** —— `dir` / `plugins_dir` 相对进程当前目录
/// 2. **起进程并握手** —— `RemoteHookHost::spawn` 会问钩子表与工具表
/// 3. **接执行部与宿主能力** —— 顺序无关，两者都可以在握手之后任何时候接
pub async fn spawn_hook_host(
    cfg: &AppConfig,
    exec: Arc<jarvis_brain::executor_stdio::StdioExecutor>,
) -> anyhow::Result<Arc<RemoteHookHost>> {
    let section = &cfg.hooks;

    // 1) 解析宿主目录。
    //
    // 相对路径按**进程当前目录**解析 —— 与 `[exec]` 那边同一条口径。
    // 不按「可执行文件所在目录」：那样 `cargo run` 与装好的二进制行为不同，
    // 而部署方很难看出区别。
    let dir = PathBuf::from(&section.dir);
    let host_py = dir.join("host.py");
    if !host_py.is_file() {
        anyhow::bail!(
            "钩子宿主入口不存在：{}\n\
             配置项 `[hooks] dir = {:?}` 解析到 {}\n\
             \n\
             检查：\n\
             1. 路径对不对（相对路径按进程当前目录解析，当前目录是 {:?}）\n\
             2. 目录里有没有 host.py\n\
             3. 想关掉这一层就把 `[hooks] enabled` 设成 false",
            host_py.display(),
            section.dir,
            dir.display(),
            std::env::current_dir().unwrap_or_default(),
        );
    }

    // 2) 拼参数：`args` 是配置给的（缺省 `["host.py"]`），
    //    插件目录从 `plugins_dir` 拼出来追加。
    //
    //    # 为什么要把 `host.py` 改写成 `dir/host.py`
    //
    //    `RemoteHookHost::spawn` 起子进程时**不设 cwd** —— 子进程继承
    //    父进程的工作目录。而配置里的 `dir` 是「宿主所在的目录」，
    //    与「Jarvis 进程的工作目录」通常是两个东西。
    //
    //    所以裸写 `host.py` 会让 `python` 在 `A:\DSH\nexus` 下找文件，
    //    而它实际在 `A:\DSH\nexus\adapters\plugin-host-py\host.py`。
    //    表现是「宿主在握手阶段就关闭了连接」—— Python 报
    //    `can't open file 'host.py'` 然后立刻退出，内核只看到管道断了。
    //
    //    改写成 `dir/host.py` 之后与 cwd 无关，`cargo run` 与装好的
    //    二进制行为一致。
    let mut args: Vec<String> = section
        .args
        .iter()
        .map(|a| {
            // 只改写「看起来是宿主的入口脚本」那一个参数：以 `.py` 结尾
            // 且不含路径分隔符。带分隔符的说明调用方自己写了路径，
            // 那是他的选择，不该被覆盖。
            if a.ends_with(".py") && !a.contains('/') && !a.contains('\\') {
                dir.join(a).to_string_lossy().into_owned()
            } else {
                a.clone()
            }
        })
        .collect();
    if !section.plugins_dir.is_empty() {
        let plugins_path = dir.join(&section.plugins_dir);
        if !plugins_path.is_dir() {
            // 目录不存在不阻断：宿主会自己报「加载了 0 个插件」。
            // 但要说清是哪条配置导致的，否则用户看到「0 个插件」会以为是 bug。
            tracing::warn!(
                plugins_dir = %plugins_path.display(),
                "`[hooks] plugins_dir` 指向的目录不存在，宿主将加载 0 个插件"
            );
        }
        args.push("--plugins-dir".to_string());
        args.push(plugins_path.to_string_lossy().into_owned());
    }

    tracing::info!(
        command = %section.command,
        args = ?args,
        dir = %dir.display(),
        "启动跨进程钩子宿主"
    );

    // 3) 起进程。
    //
    // `spawn` 内部会做握手（Hello/Ready + 问钩子表与工具表），所以它返回
    // 时宿主的清单已经取回。失败原因可能是：
    // - 解释器不存在（`command` 写错 / 不在 PATH）
    // - 协议版本不匹配（宿主太老或太新）
    // - 宿主启动时自己崩了
    //
    // 三种都会带着宿主的 stderr 上来，不需要在这里再包一层。
    let host = RemoteHookHost::spawn(&section.command, &args)
        .await
        .map_err(|e| {
            anyhow::anyhow!(
                "钩子宿主握手失败：{e}\n\
                 \n\
                 命令：{} {}\n\
                 工作目录：{:?}\n\
                 \n\
                 常见原因：\n\
                 1. `[hooks] command` 指向的解释器不存在或不在 PATH\n\
                 2. 宿主依赖没装（`pip install` 之类）\n\
                 3. 协议版本不匹配（内核与宿主的 frames 版本对不上）",
                section.command,
                args.join(" "),
                dir.display(),
            )
        })?;

    let host = Arc::new(host);

    // 4) 接执行部：宿主发来的 `PlatformCall` 会转给它。
    //
    // 顺序无关（`attach_executor` 的文档写了），但**必须在第一帧
    // PlatformCall 之前**接上 —— 否则那一次调用会拿到一条明确的
    // `ok=false`（「还没接执行部」），而不是静默等超时。
    host.attach_executor(exec).await;

    Ok(host)
}

/// 把宿主能力接到钩子宿主上（`host.list_commands` 等 4 个）。
///
/// # 为什么单独一个函数
///
/// 它需要 `Arc<dyn HostAbilities>`，而那个东西由装配层构造 —— 与
/// `spawn_hook_host` 的数据来源不同（前者要工具表与人格库，后者只要配置）。
/// 分开之后两个函数各自能独立测试。
///
/// # 不接会怎样
///
/// 宿主问 `host.list_commands` 会拿到 `ok=false` + 「内核没接宿主能力」。
/// 那是**明确的**，不是超时 —— 插件能据此走降级路径。
pub fn attach_host_abilities(
    host: &Arc<RemoteHookHost>,
    abilities: Arc<dyn jarvis_brain::plugin::host_abilities::HostAbilities>,
) {
    host.attach_host_abilities(abilities);
}

/// 从配置算出「宿主应该在哪个目录跑」。
///
/// 单独抽出来是为了让测试能验路径解析而不真的起进程。
pub fn resolve_host_dir(section: &crate::config_file::HooksSection) -> PathBuf {
    PathBuf::from(&section.dir)
}

/// 宿主目录里有没有 `host.py`。
///
/// 与 [`resolve_host_dir`] 配套：`spawn_hook_host` 用同一判据决定要不要
/// 提前失败，测试用这个函数验同一条规则。
pub fn host_entry_exists(dir: &Path) -> bool {
    dir.join("host.py").is_file()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config_file::HooksSection;

    #[test]
    fn default_section_is_disabled() {
        let s = HooksSection::default();
        assert!(!s.enabled, "缺省必须关闭：不写 [hooks] 就不该起子进程");
    }

    #[test]
    fn default_command_is_python_from_path() {
        let s = HooksSection::default();
        assert_eq!(s.command, "python", "缺省走 PATH，不猜解释器绝对路径");
    }

    #[test]
    fn default_args_point_at_host_py() {
        let s = HooksSection::default();
        assert_eq!(s.args, vec!["host.py".to_string()]);
    }

    #[test]
    fn resolve_host_dir_is_relative_to_cwd() {
        let s = HooksSection {
            dir: "adapters/plugin-host-py".to_string(),
            ..Default::default()
        };
        let dir = resolve_host_dir(&s);
        assert_eq!(dir, PathBuf::from("adapters/plugin-host-py"));
        assert!(
            dir.is_relative(),
            "配置里的相对路径应当保持相对 —— 解析成绝对路径会让 \
             `cargo run` 与装好的二进制行为不同"
        );
    }

    #[test]
    fn host_entry_exists_checks_host_py() {
        let tmp = std::env::temp_dir().join(format!("jarvis-hookdir-{}", std::process::id()));
        std::fs::create_dir_all(&tmp).unwrap();
        assert!(!host_entry_exists(&tmp), "空目录里没有 host.py");

        std::fs::write(tmp.join("host.py"), b"# stub\n").unwrap();
        assert!(host_entry_exists(&tmp), "写了 host.py 之后应当为真");

        // 目录名对但类型不对（`host.py` 是个目录）也算不存在
        std::fs::remove_file(tmp.join("host.py")).unwrap();
        std::fs::create_dir_all(tmp.join("host.py")).unwrap();
        assert!(!host_entry_exists(&tmp), "host.py 是目录时不算入口");

        std::fs::remove_dir_all(&tmp).ok();
    }

    #[test]
    fn default_timeouts_are_sane() {
        let s = HooksSection::default();
        assert_eq!(
            s.hook_timeout_seconds, 5,
            "钩子是过路检查，拖住它就是拖住整轮对话"
        );
        assert_eq!(s.action_timeout_seconds, 30, "发消息可能真的慢");
    }
}

/// **整机验证**：装配出来的钩子宿主能让插件真的把消息发到适配器。
///
/// # 为什么这条测试必须存在
///
/// 全仓库的零件测试都是绿的，而装配层曾经**完全没构造 `RemoteHookHost`** ——
/// 64 个插件、24 个平台动作、4 个宿主能力在生产里一次都用不上。
///
/// 那个缺口能存在，正是因为**没有任何测试走「装配 → 插件 → 适配器」**。
/// 这条补上它。
///
/// # 为什么写在 `src` 里而不是 `tests/`
///
/// `jarvis` 是 bin-only crate（`Cargo.toml` 里只有 `[[bin]]`，没有 `[lib]`）。
/// 集成测试在 `tests/` 下是独立 crate，只能看到 `pub` 的**库**接口 ——
/// 而 bin crate 没有库接口。所以只能放进 `src` 的 `#[cfg(test)]` 模块。
///
/// # 走的是真链路
///
/// ```text
/// AppConfig([hooks]) → spawn_hook_host（就是装配调的那个函数）
///   → 真 Python 子进程 → 插件 platform_probe
///   → PlatformCall 帧 → 执行部（真子进程）→ HTTP → 假适配器
/// ```
///
/// 假适配器用裸 `TcpListener`：被测的是「消息有没有发出来」，不是 HTTP 实现。
#[cfg(test)]
mod e2e {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Mutex;
    use std::time::{Duration, Instant};

    /// 找能用的 python。
    fn python() -> Option<String> {
        for candidate in ["python", "python3", "py"] {
            let ok = std::process::Command::new(candidate)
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

    /// workspace 根（从当前目录往上找）。
    fn workspace_root() -> Option<PathBuf> {
        let mut p = std::env::current_dir().ok()?;
        loop {
            if p.join("crates").is_dir() && p.join("adapters").is_dir() {
                return Some(p);
            }
            if !p.pop() {
                return None;
            }
        }
    }

    /// 记录收到的请求的假适配器。
    struct FakeAdapter {
        port: u16,
        received: Arc<Mutex<Vec<String>>>,
        stop: Arc<AtomicBool>,
    }

    impl FakeAdapter {
        fn start() -> Self {
            let listener = TcpListener::bind("127.0.0.1:0").expect("绑定假适配器");
            let port = listener.local_addr().expect("取端口").port();
            listener.set_nonblocking(true).expect("非阻塞");

            let received = Arc::new(Mutex::new(Vec::new()));
            let stop = Arc::new(AtomicBool::new(false));
            let rec = Arc::clone(&received);
            let st = Arc::clone(&stop);

            std::thread::spawn(move || {
                while !st.load(Ordering::Relaxed) {
                    match listener.accept() {
                        Ok((mut stream, _)) => {
                            stream.set_read_timeout(Some(Duration::from_secs(2))).ok();
                            let mut buf = vec![0u8; 65536];
                            let n = stream.read(&mut buf).unwrap_or(0);
                            if n > 0 {
                                rec.lock()
                                    .unwrap()
                                    .push(String::from_utf8_lossy(&buf[..n]).into_owned());
                            }
                            let body = r#"{"ok":true}"#;
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\
                                 Content-Length: {}\r\nConnection: close\r\n\r\n{}",
                                body.len(),
                                body
                            );
                            let _ = stream.write_all(resp.as_bytes());
                            let _ = stream.flush();
                            // **必须显式 shutdown**：`post_json` 的读循环只在
                            // `read() == 0`（对端关闭）时退出。仅靠 drop 不够 ——
                            // drop 发生在 `accept` 分支末尾，但那时读端可能
                            // 已经因为「连接还开着」而阻塞。显式 shutdown 让
                            // 内核立刻看到 EOF，读循环下一轮就退出。
                            let _ = stream.shutdown(std::net::Shutdown::Both);
                        }
                        Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                            std::thread::sleep(Duration::from_millis(20));
                        }
                        Err(_) => break,
                    }
                }
            });

            Self {
                port,
                received,
                stop,
            }
        }

        fn url(&self) -> String {
            format!("http://127.0.0.1:{}", self.port)
        }

        fn wait_for(&self, needle: &str, timeout: Duration) -> Option<String> {
            let deadline = Instant::now() + timeout;
            while Instant::now() < deadline {
                {
                    let got = self.received.lock().unwrap();
                    if let Some(hit) = got.iter().find(|r| r.contains(needle)) {
                        return Some(hit.clone());
                    }
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            None
        }
    }

    impl Drop for FakeAdapter {
        fn drop(&mut self) {
            self.stop.store(true, Ordering::Relaxed);
        }
    }

    /// **装配出来的钩子宿主能让插件真的把消息发出去。**
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn plugin_message_reaches_adapter_through_assembled_host() {
        let Some(py) = python() else {
            eprintln!("跳过：PATH 里没有 python");
            return;
        };
        let Some(root) = workspace_root() else {
            eprintln!("跳过：找不到 workspace 根");
            return;
        };
        let host_dir = root.join("adapters").join("plugin-host-py");
        if !host_dir.join("host.py").is_file() {
            eprintln!("跳过：找不到 host.py");
            return;
        }

        // 1) 假适配器
        let adapter = FakeAdapter::start();
        eprintln!("假适配器：{}", adapter.url());

        // 2) 执行部：`jarvis exec` 子命令（bin-only crate 没有独立的 exec 二进制）。
        //
        //    # 为什么不能 `current_exe()`
        //
        //    测试进程的可执行文件是**测试二进制**（`jarvis-<hash>.exe`），
        //    不是 `jarvis.exe` —— 它不认识 `exec` 这个子命令。
        //    起它当执行部的结果是「flush stdin 失败：管道正在被关闭」。
        //
        //    所以要按 target 目录去找真正的 `jarvis.exe`。
        let jarvis_exe = {
            let mut found = None;
            // 从当前测试二进制所在目录往上找 `jarvis.exe`
            if let Ok(me) = std::env::current_exe() {
                let mut dir = me.parent().map(|p| p.to_path_buf());
                while let Some(d) = dir {
                    let candidate = d.join(if cfg!(windows) {
                        "jarvis.exe"
                    } else {
                        "jarvis"
                    });
                    if candidate.is_file() {
                        found = Some(candidate);
                        break;
                    }
                    dir = d.parent().map(|p| p.to_path_buf());
                }
            }
            match found {
                Some(p) => p,
                None => {
                    eprintln!("跳过：找不到 jarvis 可执行文件");
                    return;
                }
            }
        };
        eprintln!("执行部二进制：{}", jarvis_exe.display());
        let exec = jarvis_brain::executor_stdio::StdioExecutor::spawn(
            &jarvis_exe.to_string_lossy(),
            &["exec"],
        )
        .await;
        let Ok(exec) = exec else {
            eprintln!("跳过：起不了执行部（{}）", jarvis_exe.display());
            return;
        };
        let exec = Arc::new(exec);

        // 3) 注册假适配器 —— 路由表里必须有它，否则 call_platform 选不到平台
        exec.adapter_upsert(jarvis_proto::AdapterUpsert {
            id: "qq-e2e".to_string(),
            platform: "qq".to_string(),
            base_url: adapter.url(),
            actions: vec![
                "message.send_text".to_string(),
                "session.context".to_string(),
            ],
        })
        .await
        .expect("注册假适配器");


        // 4) 造配置并**走装配用的那个函数**
        let cfg = AppConfig {
            hooks: crate::config_file::HooksSection {
                enabled: true,
                command: py,
                args: vec!["host.py".to_string()],
                dir: host_dir.to_string_lossy().into_owned(),
                plugins_dir: "examples".to_string(),
                hook_timeout_seconds: 10,
                action_timeout_seconds: 30,
            },
            ..Default::default()
        };

        let host = match spawn_hook_host(&cfg, Arc::clone(&exec)).await {
            Ok(h) => h,
            Err(e) => panic!("装配钩子宿主失败（这正是要验的那一步）：{e:#}"),
        };

        assert!(
            !host.tools().is_empty(),
            "宿主应当至少报一个工具（examples 里有 platform_probe）"
        );
        eprintln!(
            "宿主就绪 hooks={:?} tools={:?}",
            host.hooks().iter().map(|h| &h.hook).collect::<Vec<_>>(),
            host.tools().iter().map(|t| &t.name).collect::<Vec<_>>()
        );

        // 5) 让插件真的发一条
        let text = "装配层端到端：这条应当出现在假适配器里";
        let outcome = host
            .call_tool(
                "platform_probe",
                serde_json::json!({
                    "chat_id": "88888",
                    "text": text,
                    "session_id": "qq:group:88888",
                }),
            )
            .await;
        eprintln!("工具结果：{outcome:?}");

        // 6) **最关键的一条**：适配器真的收到了
        match adapter.wait_for(text, Duration::from_secs(15)) {
            Some(req) => {
                eprintln!("适配器收到：{}", &req[..req.len().min(400)]);
                assert!(
                    req.contains("message.send_text") || req.contains(text),
                    "收到请求但内容不对：{req}"
                );
            }
            None => {
                let all = adapter.received.lock().unwrap().clone();
                panic!(
                    "假适配器一条都没收到 —— 链路断了。\n\
                     工具结果：{outcome:?}\n\
                     收到请求数：{}\n\
                     内容：{all:?}",
                    all.len()
                );
            }
        }
    }
}

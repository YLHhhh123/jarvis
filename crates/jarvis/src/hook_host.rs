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

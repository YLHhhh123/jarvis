//! REPL 入口：把现有 `run_chat` 包成 [`MessageIngress`] 实现。
//!
//! # 与 `jarvis chat` 的关系
//!
//! `jarvis chat` 是**独立子命令**（自己装配、自己起 REPL）。这里多一条
//! `ingress = ["repl"]` 的用途：与 http 同时跑，本地调试时不必再开一个进程
//! 抢同一份数据库句柄。
//!
//! 代码从 `main.rs::run_chat` 搬进来，差别只有两处：
//!
//! 1. **装配与启动横幅分离**。`run_chat` 原来把「装配 + 打横幅 + 读循环」
//!    写在同一个函数里；这里横幅留在 `run_chat`（它有 `persona_state`
//!    这种只有装配阶段才知道的信息），读循环搬进 [`ReplIngress`]。
//! 2. **会话由 `BrainHandle` 持有**。原来 REPL 自己 `Session::with_default_config()`，
//!    现在走 `brain.chat()`，于是「REPL 里说的话」与「HTTP 里说的话」
//!    落在同一张会话表上（多入口部署下这是正确语义）。
//!
//! # 为什么 REPL 的退出条件是 EOF 而不是信号
//!
//! `Ctrl-D` = stdin EOF，是命令行工具的通用契约。信号留给 http 入口
//! （它要 drain 在途请求）。两个入口同时跑时，Ctrl-D 只关 REPL ——
//! 这正是用户想按的那个键。

use std::sync::Arc;

use anyhow::{Context, Result};
use async_trait::async_trait;
use tracing::info;

use super::{BrainHandle, IngressEnv, MessageIngress};

/// REPL 会话 id。
///
/// 固定值而不是每个 REPL 一份：REPL 是「一个人对着一个进程说话」，
/// 每条命令换一个 session 会让「刚才说到哪了」失效。
/// 前缀 `repl:` 与适配器的 `qq:` / `tg:` 不重叠，便于日志里区分来源。
pub const REPL_SESSION_ID: &str = "repl:local";

/// REPL 入口。
pub struct ReplIngress {
    /// 提示符。做成字段而不是常量：测试要用一个不会与输出混淆的标记，
    /// 而「提示符写死在实现里」会让那种测试只能靠猜。
    prompt: String,
}

impl Default for ReplIngress {
    fn default() -> Self {
        Self {
            prompt: "> ".to_string(),
        }
    }
}

impl ReplIngress {
    /// 造一个带自定义提示符的实现。
    ///
    /// 只在测试里用：生产提示符固定 `"> "`（用户不该看到两种提示符）。
    #[cfg(test)]
    pub fn new(prompt: impl Into<String>) -> Self {
        Self {
            prompt: prompt.into(),
        }
    }

    /// 读循环的纯逻辑部分：给定「一行输入」，返回是否继续。
    ///
    /// 抽出来是为了可测：真正的循环要读 stdin（测试里没法喂），
    /// 而「哪种输入算退出」是这条入口唯一的分支逻辑。
    ///
    /// 返回 `None` = 继续（无事可做，比如空行）；`Some(true)` = 继续；
    /// `Some(false)` = 退出。
    pub fn classify(input: &str) -> Option<bool> {
        let trimmed = input.trim();
        if trimmed.is_empty() {
            return None;
        }
        if matches!(trimmed, "exit" | "quit" | ":q") {
            return Some(false);
        }
        Some(true)
    }
}

/// 工厂：与 [`crate::ingress::build_ingresses`] 的注册表签名一致。
///
/// 不用 `cfg`：REPL 没有可配项（会话 id 固定、提示符固定）。
/// 保留参数是为了所有工厂同一个签名 —— 将来加
/// `[server] repl_prompt` 时不用改注册表。
pub fn factory(_cfg: &crate::config_file::AppConfig, _env: &IngressEnv) -> Result<Arc<dyn MessageIngress>> {
    Ok(Arc::new(ReplIngress::default()))
}

#[async_trait]
impl MessageIngress for ReplIngress {
    fn id(&self) -> &str {
        "repl"
    }

    async fn serve(&self, brain: Arc<BrainHandle>) -> Result<()> {
        // stdin 不是终端时**拒绝启动**，而不是「读到 EOF 立刻退出」。
        //
        // 为什么必须在 serve 里挡：多入口部署下，repl 退出会让
        // `serve_first` 认为「有入口结束了」，从而把 http 一起收尾。
        // 症状是「起了 http+repl，服务 200ms 后自己没了」——
        // 而那正是 systemd / docker 这类没有 tty 的部署形态最常撞的坑。
        //
        // 单入口 repl（`ingress = ["repl"]`）时这条也一样：管道里跑 REPL
        // 没有意义，报错比「静默退出」诚实。
        if !std::io::IsTerminal::is_terminal(&std::io::stdin()) {
            anyhow::bail!(
                "REPL 入口需要交互式终端（stdin 不是 tty）。\
                 无 tty 的部署请只用 http 入口：ingress = [\"http\"]"
            );
        }

        println!("jarvis 交互模式（REPL 入口）");
        println!("  会话: {REPL_SESSION_ID}（与 HTTP 入口共享同一张会话表）");
        println!("  模型: {}", brain.deps().model);
        println!("  人格: {}", brain.deps().persona_id);
        println!("  输入 exit / quit / :q 或 Ctrl-D 退出");
        println!();

        let stdin = std::io::stdin();
        let mut line = String::new();
        loop {
            {
                use std::io::Write;
                print!("{}", self.prompt);
                std::io::stdout().flush().context("刷新 stdout 失败")?;
            }

            line.clear();
            let n = stdin.read_line(&mut line).context("读取 stdin 失败")?;
            if n == 0 {
                // stdin EOF（Ctrl-D / 管道读完）：正常退出。
                println!();
                break;
            }

            match Self::classify(&line) {
                None => continue,
                Some(false) => break,
                Some(true) => {}
            }

            let input = line.trim();
            match brain.chat(REPL_SESSION_ID, input).await {
                Ok(outcome) => {
                    println!("{}", outcome.reply);
                    if outcome.executed {
                        // 执行的额外信息单独一行，不混进回复正文。
                        if let Some(tid) = &outcome.task_id {
                            let elapsed = outcome
                                .trace
                                .done
                                .as_ref()
                                .map(|d| d.elapsed_ms)
                                .unwrap_or(0);
                            println!(
                                "  [已执行 task={} · {} 阶段 · {}ms]",
                                &tid[..8.min(tid.len())],
                                outcome.trace.stages.len(),
                                elapsed
                            );
                        }
                    }
                }
                Err(e) => {
                    // 出错不退出 REPL：用户可能只是问了个触发 bug 的问题，
                    // 下一句还可以继续。
                    eprintln!("[错误] {e}");
                }
            }
            println!();
        }

        println!("再见。");
        info!(session = REPL_SESSION_ID, "REPL 已退出");
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn id_is_repl() {
        assert_eq!(ReplIngress::default().id(), "repl");
    }

    #[test]
    fn exit_words_end_the_loop() {
        for word in ["exit", "quit", ":q", "  exit  ", "\tquit\n"] {
            assert_eq!(
                ReplIngress::classify(word),
                Some(false),
                "输入 {word:?} 应该退出"
            );
        }
    }

    #[test]
    fn exit_words_are_case_sensitive() {
        // `QUIT` 大写不退出：它是用户说的话，不是命令。
        // 这一条把行为钉死，免得上层「顺手大小写归一」改掉了语义。
        assert_eq!(ReplIngress::classify("QUIT"), Some(true));
    }

    #[test]
    fn empty_lines_are_ignored() {
        assert_eq!(ReplIngress::classify(""), None);
        assert_eq!(ReplIngress::classify("   \n"), None);
    }

    #[test]
    fn normal_text_continues() {
        assert_eq!(ReplIngress::classify("你好"), Some(true));
        assert_eq!(ReplIngress::classify(" /help "), Some(true));
    }

    #[test]
    fn factory_produces_matching_id() {
        let env = IngressEnv {
            bind: String::new(),
            cwd: std::path::PathBuf::from("."),
            data_dir: std::path::PathBuf::from("."),
            config_path: None,
        };
        let ing = factory(&crate::config_file::AppConfig::default(), &env).expect("工厂应成功");
        assert_eq!(ing.id(), "repl");
    }

    /// 无 tty 时 `serve` 必须**报错**而不是「读到 EOF 就正常返回」。
    ///
    /// 后者在多入口部署下会把 http 一起带走（`serve_first` 认为有入口结束了），
    /// 症状是「起了 http+repl，服务立刻自己没了」—— systemd / docker
    /// 这类没有 tty 的部署最常撞这个坑。
    ///
    /// `cargo test` 的 stdin 不是 tty，所以这条测试天然覆盖该路径。
    #[tokio::test]
    async fn serve_rejects_non_tty_stdin() {
        use super::super::BrainHandle;
        use crate::server_mode::Sessions;

        let env = IngressEnv {
            bind: String::new(),
            cwd: std::path::PathBuf::from("."),
            data_dir: std::env::temp_dir(),
            config_path: None,
        };
        let ing = factory(&crate::config_file::AppConfig::default(), &env).expect("工厂应成功");

        // 造一个空壳 handle：`serve` 在 tty 检查就返回了，不会碰它。
        let deps = crate::server_mode::tests::test_deps(
            &crate::server_mode::tests::MockLlm::start().await,
        );
        let brain = std::sync::Arc::new(BrainHandle::new(
            deps,
            std::sync::Arc::new(Sessions::new(4, crate::server_mode::IDLE_TTL_MS)),
        ));

        let err = ing.serve(brain).await.expect_err("非 tty 必须报错");
        assert!(
            err.to_string().contains("交互式终端"),
            "错误文案要指向真正的原因: {err}"
        );
    }
}

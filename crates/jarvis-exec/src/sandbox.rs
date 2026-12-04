//! 沙箱：执行部能做什么、在哪做、做多久的唯一边界。
//!
//! 为什么要单独一个模块而不是把校验散在 runner 里：
//! 1. **可测**。沙箱策略能在不起子进程的情况下单测（白名单、敏感变量过滤）。
//! 2. **可换**。上层想收紧（比如只允许 `git` / `cargo`）只需要换一个 `Sandbox`，
//!    runner 一行不用改。
//! 3. **默认宽松但要留口子**。`allowed_commands = None` 表示不限制，
//!    因为执行部是给「自己人」用的；但接口必须存在，否则将来要收敛时无处下手。

use crate::error::{ExecError, Result};
use std::collections::HashMap;
use std::path::{Component, Path, PathBuf};
use std::time::Duration;

/// 执行环境的全部约束。
#[derive(Debug, Clone)]
pub struct Sandbox {
    /// 子进程工作目录。必须是已存在的目录 —— 让子进程去撞 ENOENT 毫无意义。
    pub cwd: PathBuf,
    /// 追加 / 覆盖的环境变量（在继承父进程环境之后应用）。
    pub env: HashMap<String, String>,
    /// 单条命令的墙钟上限。
    pub timeout: Duration,
    /// stdout / stderr 各自保留的字节上限（超出后保留头尾、中间省略）。
    pub max_output_bytes: usize,
    /// 允许的命令白名单。`None` = 不限制。
    ///
    /// 匹配规则（`check_command` 里落实）：
    /// - 白名单项是「裸程序名」时，按 basename 比较（大小写不敏感于 Windows）。
    /// - 命令本身带路径分隔符时，要求白名单里存在**完全相同的字符串**，
    ///   否则 `./evil/cmd` 就能冒充 `cmd`。
    pub allowed_commands: Option<Vec<String>>,
}

impl Default for Sandbox {
    fn default() -> Self {
        Self {
            // 默认用当前进程目录：调用方不指定时，「在这里执行」是最不容易出意外的语义。
            cwd: std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")),
            env: HashMap::new(),
            timeout: Duration::from_secs(300),
            max_output_bytes: 256 * 1024,
            allowed_commands: None,
        }
    }
}

impl Sandbox {
    pub fn new(cwd: impl Into<PathBuf>) -> Self {
        Self {
            cwd: cwd.into(),
            ..Self::default()
        }
    }

    pub fn with_timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
        self
    }

    pub fn with_max_output(mut self, bytes: usize) -> Self {
        // 下限 64 字节：再小的话连省略提示都放不下，会得到一堆无意义的标记。
        self.max_output_bytes = bytes.max(64);
        self
    }

    pub fn with_allowed_commands(mut self, cmds: Vec<String>) -> Self {
        self.allowed_commands = Some(cmds);
        self
    }

    pub fn with_env(mut self, key: impl Into<String>, value: impl Into<String>) -> Self {
        self.env.insert(key.into(), value.into());
        self
    }

    /// 启动前自检。**必须在 `Runner::new` 里调用**：
    /// 与其让十条命令各失败一次，不如在装配阶段就报错。
    pub fn validate(&self) -> Result<()> {
        if !self.cwd.exists() {
            return Err(ExecError::InvalidCwd {
                path: self.cwd.display().to_string(),
                reason: "路径不存在".into(),
            });
        }
        if !self.cwd.is_dir() {
            return Err(ExecError::InvalidCwd {
                path: self.cwd.display().to_string(),
                reason: "不是目录".into(),
            });
        }
        // 为了给出可读的绝对路径，同时验证「能拿到绝对路径」（符号链接断链会在这里暴露）。
        self.cwd.canonicalize().map_err(|e| ExecError::InvalidCwd {
            path: self.cwd.display().to_string(),
            reason: format!("无法解析为绝对路径：{e}"),
        })?;
        if self.timeout.is_zero() {
            return Err(ExecError::CommandRejected("超时必须大于 0".into()));
        }
        if let Some(cmds) = &self.allowed_commands {
            if cmds.is_empty() {
                // 空白名单 = 什么都不许跑。这是合法配置（只读会话），但要说清语义。
                tracing::warn!("白名单为空：所有命令都会被拒绝");
            }
        }
        Ok(())
    }

    /// 校验一条命令是否允许执行。
    ///
    /// 这一层**只做策略判断**，不碰文件系统也不查 PATH：
    /// 「文件存不存在」是 spawn 阶段的事，混进来会让错误信息变得含糊。
    pub fn check_command(&self, program: &str) -> Result<()> {
        let program = program.trim();
        if program.is_empty() {
            return Err(ExecError::CommandRejected("程序名为空".into()));
        }
        // 含 NUL 的字符串进不了 argv（OS 会截断），必须在进内核前拦掉。
        if program.contains('\0') {
            return Err(ExecError::CommandRejected("程序名包含 NUL 字节".into()));
        }

        let has_sep = program.contains('/') || program.contains('\\');
        if has_sep {
            // 路径穿越：`../../bin/sh` 这类写法允许用户跳出 cwd 的语义约束。
            //
            // 关键：**两种分隔符都要查**，不能用 `Path::components()` 了事。
            // Unix 上反斜杠不是分隔符，`Path::new("..\\bin\\sh").components()`
            // 会把整个字符串当成一个普通组件，`..` 根本识别不出来 ——
            // 于是 `..\bin\sh` 在 Linux 上能绕过检查（实测发现的漏洞）。
            // 既然执行部接受 Windows 风格命令，就必须同时按两种分隔符切分。
            let normalized = program.replace('\\', "/");
            for seg in normalized.split('/') {
                if seg == ".." {
                    return Err(ExecError::CommandRejected(format!(
                        "程序路径含 `..`，拒绝执行：{program}"
                    )));
                }
            }
            // 再用 Path 走一遍：能覆盖 Windows 上的盘符、UNC 等形态。
            for comp in Path::new(program).components() {
                if matches!(comp, Component::ParentDir) {
                    return Err(ExecError::CommandRejected(format!(
                        "程序路径含 `..`，拒绝执行：{program}"
                    )));
                }
            }
        }

        let Some(allow) = &self.allowed_commands else {
            return Ok(());
        };

        let target_base = basename_for_match(program);
        for entry in allow {
            let entry = entry.trim();
            if entry.is_empty() {
                continue;
            }
            let entry_has_sep = entry.contains('/') || entry.contains('\\');
            if has_sep || entry_has_sep {
                // 只要有一边带路径，就要求字符串完全一致（忽略 Windows 大小写）。
                if cmp_name(entry, program) {
                    return Ok(());
                }
            } else if cmp_name(entry, target_base) {
                return Ok(());
            }
        }

        Err(ExecError::CommandRejected(format!(
            "`{program}` 不在白名单内（允许：{}）",
            allow.join(", ")
        )))
    }

    /// 合并环境变量：父进程环境（过滤敏感项） + 本沙箱覆盖项。
    ///
    /// 为什么用 `env_clear()` + 显式列表，而不是在继承基础上删：
    /// 继承是隐式的，一旦父进程环境里出现新变量（比如某个 CI 注入的 token），
    /// 子进程会自动拿到。显式列出才能保证「看到的就是全部」。
    pub fn effective_env(&self) -> HashMap<String, String> {
        let mut merged = HashMap::new();
        for (k, v) in std::env::vars() {
            if is_sensitive_key(&k) {
                tracing::debug!(key = %k, "过滤敏感环境变量，不下发给子进程");
                continue;
            }
            merged.insert(k, v);
        }
        for (k, v) in &self.env {
            // 覆盖项也过一遍敏感过滤：允许上层显式传 token 给某个工具，
            // 但绝不能因为「是显式传的」就跳过审计。
            if is_sensitive_key(k) {
                tracing::debug!(key = %k, "覆盖项命中敏感规则，仍不下发");
                continue;
            }
            merged.insert(k.clone(), v.clone());
        }
        merged
    }
}

/// 取路径的最后一段，用于白名单 basename 比较。
pub(crate) fn basename_for_match(p: &str) -> &str {
    match p.rfind(['/', '\\']) {
        Some(i) => &p[i + 1..],
        None => p,
    }
}

/// 名字比较：Windows 大小写不敏感，且允许省略 `.exe`。
fn cmp_name(a: &str, b: &str) -> bool {
    let norm = |s: &str| -> String {
        let s = if cfg!(windows) {
            s.to_ascii_lowercase()
        } else {
            s.to_string()
        };
        if cfg!(windows) {
            s.strip_suffix(".exe").unwrap_or(&s).to_string()
        } else {
            s
        }
    };
    norm(a) == norm(b)
}

/// 敏感变量判定。
///
/// 用「包含标记」而不是枚举具体名字：各家 SDK 的命名五花八门
/// （`AWS_SECRET_ACCESS_KEY`、`GITHUB_TOKEN`、`OPENAI_API_KEY`、`DB_PASSWORD`），
/// 枚举一定会漏。宁可多过滤几个无害变量，也不要漏发一个 token。
fn is_sensitive_key(key: &str) -> bool {
    let k = key.to_ascii_uppercase();
    const MARKERS: &[&str] = &[
        "SECRET",
        "TOKEN",
        "PASSWORD",
        "PASSWD",
        "APIKEY",
        "API_KEY",
        "PRIVATE_KEY",
        "CREDENTIAL",
        "SESSION_KEY",
        "COOKIE",
        "AUTH",
        "ACCESS_KEY",
    ];
    MARKERS.iter().any(|m| k.contains(m))
}

// ---------------------------------------------------------------------------
// 命令行分词
// ---------------------------------------------------------------------------

/// 把一行命令切成 argv。
///
/// 规则（够用且可预期，不追求完整 POSIX 语义）：
/// - 空白分隔；
/// - `"..."` / `'...'` 内保留空白；
/// - `\` **只在**后面紧跟引号、空白或另一个 `\` 时才当转义符 ——
///   否则 `C:\Tools\bin` 会被吃成 `C:Toolsbin`，这是 Windows 上最经典的坑。
pub fn split_command_line(line: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut in_single = false;
    let mut in_double = false;
    let mut has_token = false;
    let mut chars = line.chars().peekable();

    while let Some(c) = chars.next() {
        match c {
            '\'' if !in_double => {
                in_single = !in_single;
                has_token = true;
            }
            '"' if !in_single => {
                in_double = !in_double;
                has_token = true;
            }
            '\\' if !in_single => {
                match chars.peek() {
                    Some(&n) if n == '"' || n == '\'' || n == '\\' || n.is_whitespace() => {
                        cur.push(n);
                        chars.next();
                        has_token = true;
                    }
                    _ => {
                        cur.push('\\');
                        has_token = true;
                    }
                }
            }
            c if c.is_whitespace() && !in_single && !in_double => {
                if has_token {
                    out.push(std::mem::take(&mut cur));
                    has_token = false;
                }
            }
            c => {
                cur.push(c);
                has_token = true;
            }
        }
    }
    if has_token {
        out.push(cur);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tmp_dir() -> PathBuf {
        std::env::temp_dir()
    }

    #[test]
    fn validate_rejects_missing_dir() {
        let sb = Sandbox::new(tmp_dir().join("__JARVIS_definitely_missing_dir__"));
        let err = sb.validate().unwrap_err();
        assert!(matches!(err, ExecError::InvalidCwd { .. }));
    }

    #[test]
    fn validate_rejects_file_as_cwd() {
        // 用 Cargo.toml 当「文件」样本：它一定存在且一定是文件。
        let file = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("Cargo.toml");
        let sb = Sandbox::new(file);
        assert!(matches!(sb.validate(), Err(ExecError::InvalidCwd { .. })));
    }

    #[test]
    fn whitelist_none_allows_anything() {
        let sb = Sandbox::new(tmp_dir());
        assert!(sb.check_command("definitely-not-a-real-program").is_ok());
    }

    #[test]
    fn whitelist_rejects_unknown() {
        let sb = Sandbox::new(tmp_dir()).with_allowed_commands(vec!["echo".into()]);
        assert!(sb.check_command("echo").is_ok());
        assert!(sb.check_command("rm").is_err());
    }

    #[test]
    fn whitelist_rejects_path_disguise() {
        // 关键用例：带路径的命令不能靠 basename 混过白名单。
        let sb = Sandbox::new(tmp_dir()).with_allowed_commands(vec!["cmd".into()]);
        assert!(sb.check_command("./evil/cmd").is_err());
    }

    #[test]
    fn reject_parent_dir_in_program() {
        let sb = Sandbox::new(tmp_dir());
        assert!(sb.check_command("../bin/sh").is_err());
        assert!(sb.check_command("..\\bin\\sh").is_err());
    }

    #[test]
    fn reject_empty_program() {
        let sb = Sandbox::new(tmp_dir());
        assert!(sb.check_command("   ").is_err());
        assert!(sb.check_command("a\0b").is_err());
    }

    #[test]
    fn sensitive_env_is_filtered() {
        let sb = Sandbox::new(tmp_dir())
            .with_env("MY_AWS_SECRET", "leak")
            .with_env("JARVIS_PLAIN", "ok");
        let env = sb.effective_env();
        assert!(!env.contains_key("MY_AWS_SECRET"), "敏感变量必须被过滤");
        assert_eq!(env.get("JARVIS_PLAIN").map(String::as_str), Some("ok"));
    }

    #[test]
    fn sensitive_markers() {
        for k in [
            "AWS_SECRET_ACCESS_KEY",
            "GITHUB_TOKEN",
            "DB_PASSWORD",
            "OPENAI_API_KEY",
            "AWS_ACCESS_KEY_ID",
            "SSH_AUTH_SOCK",
        ] {
            assert!(is_sensitive_key(k), "{k} 应判定为敏感");
        }
        for k in ["PATH", "SystemRoot", "HOME", "TERM", "LANG"] {
            assert!(!is_sensitive_key(k), "{k} 不应判定为敏感");
        }
    }

    #[test]
    fn split_keeps_windows_backslash() {
        let v = split_command_line(r#"C:\Tools\bin\run.exe --x"#);
        assert_eq!(v, vec![r"C:\Tools\bin\run.exe".to_string(), "--x".into()]);
    }

    #[test]
    fn split_handles_quotes() {
        let v = split_command_line(r#"sh -c "echo hello world" plain"#);
        assert_eq!(
            v,
            vec!["sh".to_string(), "-c".into(), "echo hello world".into(), "plain".into()]
        );
    }

    #[test]
    fn split_handles_escaped_quote() {
        let v = split_command_line(r#"prog "a\"b""#);
        assert_eq!(v, vec!["prog".to_string(), "a\"b".into()]);
    }

    #[test]
    fn split_empty_is_empty() {
        assert!(split_command_line("   ").is_empty());
    }
}


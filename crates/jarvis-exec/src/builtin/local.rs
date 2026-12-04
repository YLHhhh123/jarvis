//! 本地子进程后端：把现有的 [`Runner`] 包成 [`ExecBackend`]。
//!
//! **关键设计：runner / sandbox 的内容一行不改。**
//! 它们是经过 55 个测试验证的执行引擎，重写等于把已验证的行为换成未验证的。
//! 本模块只做三件外面的事：
//!
//! 1. **认领**：`can_handle` 认所有不带 `mcp:` / `http:` 前缀的任务。
//! 2. **解析**：把 `annotation` / `constraints` 里的一行命令切成 argv
//!    （原 server.rs 的 `parse_target` 移到这里 —— 命令分词只对本地子进程有意义，
//!    留在协议循环里等于让协议层懂 shell 语法）。
//! 3. **转调**：`Runner::run_with`，阶段回调直通 sink。
//!
//! ## 为什么要 `preflight`
//!
//! 旧版在 `on_task` 里先解析命令，解析失败就 `Ack(false) + Done` ——
//! 决策部的状态机靠这两帧走完闭环。改成路由之后，解析发生在后端内部，
//! 协议层就看不到失败了。所以给 trait 加一个可选的 `preflight`：
//! 后端在**被接受之前**自查一次，失败则协议层照旧回 `Ack(false) + Done`。
//!
//! 这不是重复解析：`preflight` 只判断「能不能接」，解析结果不跨调用传递
//! （`TaskRequest` 是不可变引用，没有地方塞缓存）。多切一次字符串的成本，
//! 远低于为「两阶段解析」引入一个可变上下文的复杂度。

use crate::kernel::error::{ExecError, Result};
use crate::kernel::process::CancelToken;
use crate::plugin::context::BackendContext;
use crate::plugin::{BackendCapabilities, ExecBackend, ExecCapability};
use crate::runner::{ExecResult, RunOptions, Runner, StageRecord, StageSink};
use async_trait::async_trait;
use std::sync::Arc;

/// 本地子进程后端。
pub struct LocalBackend {
    runner: Arc<Runner>,
    max_concurrent: usize,
}

impl std::fmt::Debug for LocalBackend {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LocalBackend")
            .field("runner", &self.runner)
            .field("max_concurrent", &self.max_concurrent)
            .finish()
    }
}

impl LocalBackend {
    pub fn new(runner: Arc<Runner>) -> Self {
        Self {
            runner,
            max_concurrent: 4,
        }
    }

    /// 声明本后端能承载的并发数。
    ///
    /// 这个数会进 `aggregate_capabilities`（取最小），所以它应该是
    /// **保守的真实值**：设大了会让握手帧承诺一个跑不动的并发。
    pub fn with_max_concurrent(mut self, n: usize) -> Self {
        self.max_concurrent = n.max(1);
        self
    }

    pub fn runner(&self) -> &Arc<Runner> {
        &self.runner
    }

    /// 解析任务要执行的命令。失败即「这条任务本地跑不了」。
    pub fn parse(&self, task: &jarvis_proto::TaskRequest) -> Result<(String, Vec<String>)> {
        parse_target(task)
    }
}

#[async_trait]
impl ExecBackend for LocalBackend {
    fn id(&self) -> &str {
        "local"
    }

    fn capability(&self) -> ExecCapability {
        ExecCapability::LocalProcess
    }

    /// 认所有不带 `mcp:` / `http:` 前缀的 annotation。
    ///
    /// 两个例外：
    /// - `constraints` 里有 `run: ...` 时一定是本地命令（那是决策部显式指定的）；
    /// - annotation 为空时也让本地接（此时解析会失败，但失败信息是准确的
    ///   「没给命令」，比「没有后端能处理」更有指向性）。
    fn can_handle(&self, task: &jarvis_proto::TaskRequest) -> bool {
        // 显式 run: 约束 → 本地命令，优先于前缀判断。
        if task
            .constraints
            .iter()
            .any(|c| c.trim().starts_with("run:"))
        {
            return true;
        }
        let a = task.annotation.trim();
        !a.starts_with("mcp:") && !a.starts_with("http:")
    }

    fn capabilities(&self) -> BackendCapabilities {
        BackendCapabilities::local(self.max_concurrent)
    }

    /// 自查：命令能解析成 argv 吗？
    ///
    /// 只判断可解析，不判断「文件存在」—— 后者是 spawn 阶段的事，
    /// 提前查会让错误信息含糊（见 `Sandbox::check_command` 的注释）。
    fn preflight(&self, task: &jarvis_proto::TaskRequest) -> Result<()> {
        parse_target(task).map(|_| ())
    }

    async fn execute(
        &self,
        task: &jarvis_proto::TaskRequest,
        sink: Arc<dyn StageSink>,
        cancel: CancelToken,
    ) -> Result<ExecResult> {
        let ctx = BackendContext::new(self.id(), &task.task_id);
        self.execute_with_ctx(task, sink, cancel, &ctx).await
    }

    async fn execute_with_ctx(
        &self,
        task: &jarvis_proto::TaskRequest,
        sink: Arc<dyn StageSink>,
        cancel: CancelToken,
        ctx: &BackendContext,
    ) -> Result<ExecResult> {
        let (program, args) = match parse_target(task) {
            Ok(v) => v,
            Err(e) => {
                // 解析失败也要走完整阶段序列：决策部靠阶段判断「跑到哪」。
                let detail = e.to_string();
                let stages = vec![
                    StageRecord::new(
                        jarvis_proto::TaskStage::Accept,
                        jarvis_proto::StageStatus::Failed,
                        detail.clone(),
                    ),
                    StageRecord::new(
                        jarvis_proto::TaskStage::Run,
                        jarvis_proto::StageStatus::Skipped,
                        "前置校验未通过",
                    ),
                    StageRecord::new(
                        jarvis_proto::TaskStage::Verify,
                        jarvis_proto::StageStatus::Skipped,
                        "无可校验的进程",
                    ),
                    StageRecord::new(
                        jarvis_proto::TaskStage::Done,
                        jarvis_proto::StageStatus::Failed,
                        detail.clone(),
                    ),
                ];
                for rec in &stages {
                    sink.on_stage(rec.clone());
                }
                return Ok(ExecResult {
                    ok: false,
                    exit_code: None,
                    stdout: String::new(),
                    stderr: detail,
                    stages,
                    elapsed_ms: 0,
                    truncated: false,
                });
            }
        };

        // 任务的 deadline 必须生效，且不能延长全局硬顶 ——
        // 这个取舍在 `Runner::with_task_timeout` 里，这里照旧传即可。
        let task_runner = self.runner.with_task_timeout(task.deadline_seconds);

        let sink_for_stage = Arc::clone(&sink);
        let on_stage = move |rec: StageRecord| sink_for_stage.on_stage(rec);

        task_runner
            .run_with(
                &program,
                &args,
                RunOptions {
                    cancel: Some(cancel),
                    pid_slot: ctx.pid_slot.clone(),
                    on_stage: &on_stage,
                },
            )
            .await
    }
}

// ---------------------------------------------------------------------------
// 命令解析（原 server.rs 的内容，整体迁入 —— 只对本地子进程有意义）
// ---------------------------------------------------------------------------

/// Windows 的内建命令。这些不是独立可执行文件，`Command::new("echo")` 找不到它们。
///
/// 为什么必须处理：LLM 生成的批注通常是「echo hello」「dir」「type file.txt」
/// 这种**在 shell 里手敲的写法**，而不是「cmd /c echo hello」。
/// 不做包装的话，执行部会一律报「程序未找到」——实测踩过，
/// 而且报错信息看起来像环境问题，很容易误判成 PATH 配置错。
const WINDOWS_BUILTINS: &[&str] = &[
    "echo", "dir", "type", "copy", "move", "del", "erase", "ren", "rename", "mkdir", "md",
    "rmdir", "rd", "cls", "set", "cd", "chdir", "pushd", "popd", "call", "start", "tasklist",
    "taskkill", "ver", "vol", "date", "time", "title", "color", "prompt", "path", "if", "for",
    "goto", "exit", "pause", "shift", "assoc", "ftype", "break", "rem", "mklink", "where",
];

/// POSIX shell 的内建命令（`sh`/`bash` 里直接可用，但没有同名可执行文件）。
const UNIX_BUILTINS: &[&str] = &[
    "cd", "echo", "export", "alias", "source", "eval", "exec", "exit", "read", "set", "shift",
    "test", "times", "trap", "umask", "unset", "wait", "true", "false", "printf", "pwd",
];

/// 把「在 shell 里手敲的一行」统一包装成可直接 spawn 的 argv。
///
/// 三条规则，按优先级：
///
/// 1. **已经是 shell 调用**（`cmd` / `sh` / `powershell` / `bash` …）→ 原样返回。
///    用户写 `cmd /c ...` 是有意为之，再包一层会变成 `cmd /c cmd /c ...`。
/// 2. **首词是内建命令** → 包成 `cmd /c <整行>`（Windows）或 `sh -c <整行>`。
///    这是最常见的场景：LLM 写 `echo hello`。
/// 3. **其他** → 按 argv 直接 spawn。
fn wrap_for_shell(program: &str, args: &[String], raw_line: &str) -> (String, Vec<String>) {
    let base = crate::sandbox::basename_for_match(program);

    // 规则 1：已经是 shell
    let shells: &[&str] = if cfg!(windows) {
        &["cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe"]
    } else {
        &["sh", "bash", "zsh", "dash", "fish"]
    };
    if shells.iter().any(|s| base == *s) {
        return (program.to_string(), args.to_vec());
    }

    // 规则 2：内建命令 → 走 shell
    let builtins: &[&str] = if cfg!(windows) {
        WINDOWS_BUILTINS
    } else {
        UNIX_BUILTINS
    };
    if builtins.iter().any(|b| base == *b) {
        if cfg!(windows) {
            return ("cmd".to_string(), vec!["/c".to_string(), raw_line.to_string()]);
        }
        return ("sh".to_string(), vec!["-c".to_string(), raw_line.to_string()]);
    }

    // 规则 3：直接执行
    (program.to_string(), args.to_vec())
}

/// 从任务里取出「要执行的命令」。
///
/// 约定：`constraints` 里以 `run:` 开头的一条即命令行；
/// 若没有，则用 `annotation` 的第一行。这样决策部可以自由组织
/// objective / annotation 的自然语言，而不必把它们污染成命令。
pub fn parse_target(t: &jarvis_proto::TaskRequest) -> Result<(String, Vec<String>)> {
    // 先取原始文本：constraints 里的 `run:` 优先，其次 annotation。
    //
    // 注意顺序：这里**先拿全文**再剥围栏再取行，而不是反过来。
    // 反过来的话，多行围栏 ` ```bash\necho x\n``` ` 的第一行是 ```bash，
    // 剥围栏就失去了输入（实测踩过）。
    let raw = t
        .constraints
        .iter()
        .find_map(|c| c.trim().strip_prefix("run:").map(str::to_string))
        .or_else(|| {
            if t.annotation.trim().is_empty() {
                None
            } else {
                Some(t.annotation.clone())
            }
        })
        .ok_or_else(|| ExecError::BadCommandLine("任务未给出可执行命令（run: ...）".into()))?;

    // 去掉 markdown 代码围栏（在取行之前）。
    //
    // 为什么：模型即使被要求「只输出命令」，仍有一半概率包 ``` 围栏。
    // 让执行部兜这一层，比反复调提示词可靠 —— 提示词是概率性的，
    // 解析器是确定性的。
    let unfenced = strip_code_fence(&raw);

    // 取第一条非空行：多行输入里，第一行是命令，后面是说明。
    let cleaned = unfenced
        .lines()
        .map(str::trim)
        .find(|l| !l.is_empty())
        .ok_or_else(|| ExecError::BadCommandLine("命令为空".into()))?
        .to_string();

    // 拒绝「看起来像自然语言解释」的批注。
    //
    // 实测踩过：模型把「用户明确要求执行命令 `echo works`，这是一个简单的
    // shell 命令……」整段塞进 annotation，执行部会把首词当成程序名去 spawn，
    // 于是报「program not found」。那个报错看起来像环境问题，
    // 实际是上游给了非命令内容。
    if looks_like_prose(&cleaned) {
        return Err(ExecError::BadCommandLine(format!(
            "批注不像可执行命令（含大量说明文字）：{}…。\
             执行部只接受一行命令，例如 `echo hi` 或 `ls -la`。",
            cleaned.chars().take(60).collect::<String>()
        )));
    }

    let argv = crate::sandbox::split_command_line(&cleaned);
    let Some((program, args)) = argv.split_first() else {
        return Err(ExecError::BadCommandLine(format!(
            "命令为空：{cleaned:?}"
        )));
    };

    // 统一过一遍 shell 包装：内建命令（echo/dir/cd…）不是可执行文件，
    // 必须交给 shell 跑，否则一律「程序未找到」。
    Ok(wrap_for_shell(program, args, cleaned.trim()))
}

/// 去掉 ``` 代码围栏（含语言标注）。
fn strip_code_fence(raw: &str) -> String {
    let t = raw.trim();
    if !t.starts_with("```") {
        return t.to_string();
    }
    // 去掉首行围栏
    let after_first = match t.find('\n') {
        Some(i) => &t[i + 1..],
        None => return t.trim_matches('`').trim().to_string(),
    };
    // 去掉尾部围栏
    let body = match after_first.rfind("```") {
        Some(i) => &after_first[..i],
        None => after_first,
    };
    body.trim().to_string()
}

/// 判断一段文本是不是「自然语言解释」而不是命令。
///
/// 启发式，宁可放过不可误杀：
/// * 中文占比超过 40% 且不含路径分隔符 → 判定为解释
/// * 以常见祈使句式开头（请/你/用户/帮我/麻烦）→ 判定为解释
/// * 长度超过 200 字符且含句号 → 判定为解释
///
/// 为什么不追求精确：这里的目标是「拦住明显的错误批注」，
/// 真正的合法性由 spawn 阶段决定。过严会把正常命令拒掉。
fn looks_like_prose(text: &str) -> bool {
    let t = text.trim();
    if t.is_empty() {
        return false;
    }

    const PROSE_PREFIXES: &[&str] = &[
        "请", "你", "用户", "帮我", "麻烦", "需要", "这个", "该", "上述", "根据",
    ];
    if PROSE_PREFIXES.iter().any(|p| t.starts_with(p)) {
        return true;
    }

    let total = t.chars().count();
    let cjk = t
        .chars()
        .filter(|c| ('\u{4e00}'..='\u{9fff}').contains(c))
        .count();
    let has_path_sep = t.contains('/') || t.contains('\\');
    if total > 0 && cjk * 100 / total > 40 && !has_path_sep {
        return true;
    }

    total > 200 && t.contains('。')
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::runner::NullSink;
    use jarvis_proto::{StageStatus, TaskRequest, TaskStage};
    use std::sync::Mutex;
    use std::time::Duration;

    fn backend() -> LocalBackend {
        LocalBackend::new(Arc::new(
            Runner::new(
                crate::sandbox::Sandbox::new(std::env::temp_dir())
                    .with_timeout(Duration::from_secs(20)),
            )
            .unwrap(),
        ))
    }

    fn task(annotation: &str) -> TaskRequest {
        TaskRequest::new("obj", annotation)
    }

    #[test]
    fn id_and_capability() {
        let b = backend();
        assert_eq!(b.id(), "local");
        assert_eq!(b.capability(), ExecCapability::LocalProcess);
    }

    #[test]
    fn capabilities_reflect_max_concurrent() {
        let b = backend().with_max_concurrent(7);
        let c = b.capabilities();
        assert_eq!(c.max_concurrent, 7);
        assert!(c.cancellable, "本地子进程可取消");
        assert!(!c.interactive);
    }

    #[test]
    fn accepts_plain_command() {
        let b = backend();
        assert!(b.can_handle(&task("echo hi")));
        assert!(b.can_handle(&task("git status")));
        assert!(b.can_handle(&task("ls -la /tmp")));
    }

    #[test]
    fn rejects_mcp_prefix() {
        let b = backend();
        assert!(!b.can_handle(&task("mcp:filesystem.read_file {}")));
        assert!(!b.can_handle(&task("  mcp:github.create_issue {}")));
    }

    #[test]
    fn rejects_http_prefix() {
        let b = backend();
        assert!(!b.can_handle(&task("http:GET https://example.com")));
    }

    #[test]
    fn run_constraint_forces_local() {
        let b = backend();
        // annotation 看似 MCP，但 constraints 里有 run: → 本地命令
        let mut t = TaskRequest::new("x", "mcp:whatever");
        t.constraints.push("run: echo hi".into());
        assert!(b.can_handle(&t));
    }

    #[test]
    fn empty_annotation_still_claimed() {
        // 空批注让本地接：报「没给命令」比「没有后端能处理」更有指向性。
        let b = backend();
        let mut t = TaskRequest::new("x", "");
        t.annotation.clear();
        assert!(b.can_handle(&t));
        assert!(b.preflight(&t).is_err());
    }

    #[test]
    fn preflight_passes_on_good_command() {
        let b = backend();
        assert!(b.preflight(&task("echo hi")).is_ok());
    }

    #[test]
    fn preflight_fails_on_prose() {
        let b = backend();
        assert!(b.preflight(&task("请帮我运行一下 echo hi")).is_err());
    }

    #[test]
    fn parse_prefers_run_constraint() {
        let mut t = TaskRequest::new("随便说点什么", "别的话");
        t.constraints.push("run: echo hi".into());
        let (p, a) = parse_target(&t).unwrap();
        if cfg!(windows) {
            assert_eq!(p, "cmd");
            assert_eq!(a[0], "/c");
        } else {
            assert_eq!(p, "sh");
            assert_eq!(a[0], "-c");
        }
        assert!(a[1].contains("echo"));
    }

    #[test]
    fn parse_falls_back_to_annotation() {
        let t = TaskRequest::new("随便", "echo from-annotation");
        let (p, a) = parse_target(&t).unwrap();
        assert!(p == "cmd" || p == "sh", "实际 {p}");
        assert!(a.iter().any(|s| s.contains("from-annotation")));
    }

    #[test]
    fn parse_wraps_builtins_only() {
        let t = TaskRequest::new("x", "dir /b");
        let (p, a) = parse_target(&t).unwrap();
        if cfg!(windows) {
            assert_eq!(p, "cmd", "dir 应被包成 cmd");
            assert_eq!(a[0], "/c");
        }

        let t2 = TaskRequest::new("x", "cmd /c echo hi");
        let (p2, a2) = parse_target(&t2).unwrap();
        if cfg!(windows) {
            assert_eq!(p2, "cmd");
            assert_eq!(a2[0], "/c");
            assert_eq!(a2[1], "echo");
            assert_eq!(a2[2], "hi");
            assert!(!a2.iter().skip(1).any(|s| s == "cmd"), "不应重复包装：{a2:?}");
        }
    }

    #[test]
    fn parse_strips_code_fence() {
        let t = TaskRequest::new("x", "```bash\necho fenced\n```");
        let (p, a) = parse_target(&t).unwrap();
        assert!(p == "cmd" || p == "sh", "围栏应被剥掉，实际 {p}");
        assert!(!a.iter().any(|s| s.contains("```")), "不应残留围栏");
    }

    #[test]
    fn parse_rejects_prose() {
        let prose = "用户明确要求执行命令 echo works，这是一个简单的 shell 命令，\
                     预期输出为字符串 works。请直接运行该命令并返回输出。";
        let t = TaskRequest::new("执行 echo works", prose);
        assert!(parse_target(&t).is_err());
        assert!(parse_target(&TaskRequest::new("x", "请运行 echo hi")).is_err());
    }

    #[test]
    fn parse_accepts_plain_commands() {
        for cmd in ["echo hi", "dir /b", "git status", "python -m pytest"] {
            let t = TaskRequest::new("x", cmd);
            assert!(parse_target(&t).is_ok(), "「{cmd}」被误判：{:?}", parse_target(&t));
        }
    }

    #[test]
    fn parse_empty_errors() {
        let mut t = TaskRequest::new("x", "");
        t.annotation.clear();
        assert!(parse_target(&t).is_err());
    }

    #[test]
    fn parse_only_first_line() {
        let t = TaskRequest::new("x", "echo first\n第二行是说明");
        let (_, a) = parse_target(&t).unwrap();
        assert!(a.iter().any(|s| s.contains("first")));
        assert!(!a.iter().any(|s| s.contains("说明")));
    }

    async fn run_task(b: &LocalBackend, t: &TaskRequest) -> ExecResult {
        b.execute(t, Arc::new(NullSink), CancelToken::new())
            .await
            .unwrap()
    }

    #[tokio::test]
    async fn execute_success() {
        let b = backend();
        let t = task(if cfg!(windows) { "cmd /c echo hi" } else { "echo hi" });
        let r = run_task(&b, &t).await;
        assert!(r.ok, "stderr={}", r.stderr);
        assert!(r.stdout.to_lowercase().contains("hi"));
        let names: Vec<&str> = r.stages.iter().map(|s| s.stage.as_str()).collect();
        for need in ["AcceptStage", "RunStage", "VerifyStage", "DoneStage"] {
            assert!(names.contains(&need), "缺少 {need}：{names:?}");
        }
        assert_eq!(
            r.stages.last().map(|s| s.stage),
            Some(TaskStage::Done),
            "Done 必须最后"
        );
    }

    #[tokio::test]
    async fn execute_failure_has_full_stages() {
        let b = backend();
        let t = task(if cfg!(windows) {
            "cmd /c exit 3"
        } else {
            "sh -c \"exit 3\""
        });
        let r = run_task(&b, &t).await;
        assert!(!r.ok);
        // runner 会在 Run 阶段发两条（Running → Ok/Failed），所以是 5 条而不是 4 条。
        // 真正要保证的是「四个阶段都出现过、Done 在最后」。
        let names: Vec<&str> = r.stages.iter().map(|s| s.stage.as_str()).collect();
        for need in ["AcceptStage", "RunStage", "VerifyStage", "DoneStage"] {
            assert!(names.contains(&need), "缺少 {need}：{names:?}");
        }
        assert_eq!(
            r.stages.last().map(|s| s.stage),
            Some(TaskStage::Done),
            "Done 必须最后：{names:?}"
        );
    }

    #[tokio::test]
    async fn execute_bad_command_returns_failure_result() {
        // 解析失败走「Ok(失败结果)」而不是 Err：业务失败不是执行部故障。
        let b = backend();
        let mut t = TaskRequest::new("x", "");
        t.annotation.clear();
        let r = run_task(&b, &t).await;
        assert!(!r.ok);
        assert_eq!(r.stages.len(), 4);
        assert_eq!(r.stages[0].status, StageStatus::Failed);
        assert!(r.stderr.contains("未给出可执行命令"), "{}", r.stderr);
    }

    #[tokio::test]
    async fn execute_emits_stages_to_sink() {
        #[derive(Default)]
        struct Recorder {
            stages: Mutex<Vec<TaskStage>>,
        }
        impl StageSink for Recorder {
            fn on_stage(&self, rec: StageRecord) {
                self.stages.lock().unwrap().push(rec.stage);
            }
            fn finish(&self, _: &str, _: ExecResult) {}
        }
        let rec = Arc::new(Recorder::default());
        let b = backend();
        let t = task(if cfg!(windows) { "cmd /c echo x" } else { "echo x" });
        b.execute(&t, rec.clone(), CancelToken::new())
            .await
            .unwrap();
        let got = rec.stages.lock().unwrap().clone();
        assert!(got.contains(&TaskStage::Accept));
        assert!(got.contains(&TaskStage::Done));
    }

    #[tokio::test]
    async fn execute_respects_cancel() {
        let b = LocalBackend::new(Arc::new(
            Runner::new(
                crate::sandbox::Sandbox::new(std::env::temp_dir())
                    .with_timeout(Duration::from_secs(60)),
            )
            .unwrap(),
        ));
        let t = task(if cfg!(windows) {
            "cmd /c ping -n 10 127.0.0.1 > nul"
        } else {
            "sh -c \"sleep 20\""
        });
        let cancel = CancelToken::new();
        let c2 = cancel.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(200)).await;
            c2.cancel();
        });
        let started = std::time::Instant::now();
        let r = b
            .execute(&t, Arc::new(NullSink), cancel)
            .await
            .unwrap();
        assert!(!r.ok, "取消的任务不能算成功");
        assert!(
            started.elapsed() < Duration::from_secs(10),
            "取消应快速生效，实际 {:?}",
            started.elapsed()
        );
    }

    #[tokio::test]
    async fn execute_reports_pid_into_context_slot() {
        // pid 槽由 ProcessTable 提供；这里验证本地后端确实往里写。
        let b = backend();
        let t = task(if cfg!(windows) { "cmd /c echo x" } else { "echo x" });
        let slot = Arc::new(std::sync::atomic::AtomicU32::new(0));
        let ctx = BackendContext::new("local", &t.task_id).with_pid_slot(Arc::clone(&slot));
        b.execute_with_ctx(&t, Arc::new(NullSink), CancelToken::new(), &ctx)
            .await
            .unwrap();
        assert_ne!(
            slot.load(std::sync::atomic::Ordering::SeqCst),
            0,
            "本地后端应把 pid 写进上下文槽位"
        );
    }

    #[tokio::test]
    async fn execute_task_deadline_shortens_timeout() {
        // 任务说 1 秒，全局给 60 秒 → 必须按 1 秒超时（取较小值）。
        let b = LocalBackend::new(Arc::new(
            Runner::new(
                crate::sandbox::Sandbox::new(std::env::temp_dir())
                    .with_timeout(Duration::from_secs(60)),
            )
            .unwrap(),
        ));
        let mut t = task(if cfg!(windows) {
            "cmd /c ping -n 10 127.0.0.1 > nul"
        } else {
            "sh -c \"sleep 20\""
        });
        t.deadline_seconds = 1;
        let started = std::time::Instant::now();
        let r = run_task(&b, &t).await;
        assert!(!r.ok);
        assert!(
            started.elapsed() < Duration::from_secs(15),
            "任务 deadline 应生效，实际 {:?}",
            started.elapsed()
        );
    }
}

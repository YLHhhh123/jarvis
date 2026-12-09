//! 端到端：真的起一个 `jarvis brain --serve-stdin` 子进程，走管道收发帧。
//!
//! # 为什么必须真起进程
//!
//! `brain_stdin` 的单元测试只验「帧 → 回复」的语义，它看不到下面这些：
//!
//! * stdin 的行切分与 EOF 行为（适配器关写端 = 进程要干净退出）；
//! * stdout 里**只能有帧** —— 任何 `println!` 混进去都会让对端解析失败，
//!   而这个缺陷在单元测试里根本不可见；
//! * 握手顺序（hello 之前不能有任何帧）；
//! * 多轮会话在真实进程里的历史累积。
//!
//! 所以这里 `Command::new(env!("CARGO_BIN_EXE_jarvis"))`，用真管道跑。
//! LLM 是一个本地假 OpenAI 服务（回固定 decision JSON），
//! 执行部是子进程自己起的 `jarvis exec`（真实路径，不是桩）。
//!
//! # 这个测试依赖什么
//!
//! 只有 Rust 工具链与回环网络。不需要 API key、不需要外网、
//! 不需要已安装的 jarvis。数据目录与配置都在 `tempfile` 里现造。

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

use jarvis_proto::{ChatReply, ChatRequest, Frame};
// ---------------------------------------------------------------------------
// 假 OpenAI 服务
// ---------------------------------------------------------------------------

/// 一个只会说「好的」的 OpenAI 兼容端点。
///
/// 为什么用 `std::net` 而不是 tokio：测试进程是同步的（要阻塞读子进程 stdout），
/// 引一个 runtime 只为起个桩服务不值得。手写线程 + 阻塞 socket 足够。
struct MockLlm {
    addr: String,
    hits: Arc<AtomicUsize>,
    bodies: Arc<std::sync::Mutex<Vec<String>>>,
    _shutdown: Arc<()>,
}

impl MockLlm {
    fn start() -> Self {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("绑定回环端口");
        let addr = format!("http://{}", listener.local_addr().expect("取本地地址"));
        let hits = Arc::new(AtomicUsize::new(0));
        let bodies = Arc::new(std::sync::Mutex::new(Vec::new()));

        let h = hits.clone();
        let b = bodies.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut sock) = stream else { return };
                let h = h.clone();
                let b = b.clone();
                std::thread::spawn(move || {
                    let req = read_http_request(&mut sock);
                    b.lock().unwrap().push(req);
                    h.fetch_add(1, Ordering::SeqCst);

                    // decision JSON：不执行，直接答一句。
                    // 字段名必须与 jarvis-brain 的 IntentDecision 对齐，
                    // 否则大脑会走进「解析失败 → 降级」的分支，
                    // 测试就变成了在测降级策略而不是对话链路。
                    let content = serde_json::json!({
                        "needs_execution": false,
                        "direct_reply": "好的",
                        "annotation": "",
                        "constraints": [],
                        "context": "",
                        "estimated_seconds": 0,
                        "reasoning": "测试",
                        "tool_calls": []
                    })
                    .to_string();
                    let body = serde_json::json!({
                        "choices": [{
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop"
                        }]
                    })
                    .to_string();
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\
                         Content-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = sock.write_all(resp.as_bytes());
                });
            }
        });

        Self {
            addr,
            hits,
            bodies,
            _shutdown: Arc::new(()),
        }
    }

    fn base_url(&self) -> String {
        format!("{}/v1", self.addr)
    }

    fn hits(&self) -> usize {
        self.hits.load(Ordering::SeqCst)
    }

    fn request_bodies(&self) -> Vec<String> {
        self.bodies.lock().unwrap().clone()
    }
}

fn read_http_request(sock: &mut std::net::TcpStream) -> String {
    use std::io::Read;
    let mut buf = Vec::new();
    let mut chunk = [0u8; 8192];
    let mut header_end = None;

    loop {
        let n = match sock.read(&mut chunk) {
            Ok(0) | Err(_) => break,
            Ok(n) => n,
        };
        buf.extend_from_slice(&chunk[..n]);
        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            header_end = Some(pos + 4);
            break;
        }
        if buf.len() > 4 << 20 {
            break;
        }
    }

    let Some(header_end) = header_end else {
        return String::from_utf8_lossy(&buf).to_string();
    };

    let head = String::from_utf8_lossy(&buf[..header_end]).to_string();
    let want = head
        .lines()
        .find_map(|l| {
            let (k, v) = l.split_once(':')?;
            if k.trim().eq_ignore_ascii_case("content-length") {
                v.trim().parse::<usize>().ok()
            } else {
                None
            }
        })
        .unwrap_or(0);

    let mut have = buf.len() - header_end;
    while have < want {
        let n = match sock.read(&mut chunk) {
            Ok(0) | Err(_) => break,
            Ok(n) => n,
        };
        buf.extend_from_slice(&chunk[..n]);
        have += n;
    }
    String::from_utf8_lossy(&buf).to_string()
}

// ---------------------------------------------------------------------------
// 夹具
// ---------------------------------------------------------------------------

/// 自己实现的临时目录。
///
/// # 为什么不用 `tempfile`
///
/// 加一个 dev-dependency 意味着离线环境（本项目常在无外网的 WSL 容器里跑）
/// 需要先 `cargo fetch`，而这次改动不该带来任何新的下载依赖 ——
/// 一个「建目录 + Drop 时删」的 30 行结构体比一个新 crate 划算。
///
/// 名字里带进程 id + 纳秒时间戳：并行跑测试时不会撞名
/// （`cargo test` 默认多线程，两个用例同时建 `tmp/nexus-e2e` 会互相踩）。
struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(tag: &str) -> Self {
        use std::sync::atomic::{AtomicU64, Ordering};
        use std::time::{SystemTime, UNIX_EPOCH};

        // # 为什么需要这个计数器（而不只靠时间戳）
        //
        // 原来只用 `SystemTime::now().as_nanos()` 做唯一化。Windows 上那是
        // **不可靠**的：时钟分辨率约 100ns 级，多个并行测试在同一时间片里
        // 调用会拿到**完全相同的纳秒值**，于是撞到同一个目录。
        //
        // 后果不是「目录名重复」这么简单：两个测试共享 `data/`，后写的
        // `jarvis.toml` 覆盖前者，于是第一个测试的子进程连到了第二个测试
        // 的 mock LLM 端口 —— `hits()` 计数就乱了。
        //
        // 症状是「单独跑全绿、并行跑偶发失败」，最难查的那一类。
        // 计数器保证进程内唯一，时间戳继续负责跨进程唯一。
        static SEQ: AtomicU64 = AtomicU64::new(0);
        let seq = SEQ.fetch_add(1, Ordering::Relaxed);

        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let path = std::env::temp_dir().join(format!(
            "nexus-e2e-{tag}-{}-{nanos}-{seq}",
            std::process::id()
        ));
        std::fs::create_dir_all(&path).expect("建临时目录");
        Self { path }
    }

    fn path(&self) -> &Path {
        &self.path
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        // 删除失败不算错（Windows 上文件可能还被句柄占着）：
        // 临时目录留着不会让测试失败，而 panic 在 Drop 里会让整个进程 abort。
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

/// 一个可用的临时工作区：配置 + 数据目录 + cwd。
struct Fixture {
    dir: TempDir,
}

impl Fixture {
    fn new(llm: &MockLlm) -> Self {
        let dir = TempDir::new("brain-stdin");
        let root = dir.path();
        std::fs::create_dir_all(root.join("data")).unwrap();
        std::fs::create_dir_all(root.join("work")).unwrap();

        // 配置只写必要项：人格留空 = Disabled（不需要预置人格库），
        // 白名单留空 = 不限制（测试里不执行任何命令）。
        let cfg = format!(
            r#"
[llm]
base_url = "{base}"
api_key = "sk-test-not-a-real-key"
model = "mock-model"
timeout_seconds = 20
max_retries = 0

[embedding]
base_url = "{base}"
api_key = "sk-test-not-a-real-key"
model = "mock-embed"

[memory]
db_path = "data/memory.db"
index_path = "data/vectors.bin"

[persona]
db_path = "data/persona.db"
default_persona_id = ""
evolve = false
"#,
            base = llm.base_url()
        );
        std::fs::write(root.join("jarvis.toml"), cfg).unwrap();

        Self { dir }
    }

    fn config(&self) -> PathBuf {
        self.dir.path().join("jarvis.toml")
    }

    fn data_dir(&self) -> PathBuf {
        self.dir.path().join("data")
    }

    fn work_dir(&self) -> PathBuf {
        self.dir.path().join("work")
    }
}

/// 一个跑着的 `jarvis brain --serve-stdin`。
struct Brain {
    child: Child,
    stdout: BufReader<std::process::ChildStdout>,
}

impl Brain {
    fn start(fx: &Fixture) -> Self {
        let mut child = Command::new(env!("CARGO_BIN_EXE_jarvis"))
            .arg("--config")
            .arg(fx.config())
            .arg("--data-dir")
            .arg(fx.data_dir())
            .arg("brain")
            .arg("--serve-stdin")
            .arg("--cwd")
            .arg(fx.work_dir())
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            // 子进程的日志走 stderr；测试时不接管道（接了就没人读，
            // 写满 64KB 后子进程会阻塞在写日志上 —— 这是踩过的坑）。
            .stderr(Stdio::null())
            .spawn()
            .expect("起 jarvis brain 子进程");

        let stdout = BufReader::new(child.stdout.take().expect("取 stdout"));
        Self { child, stdout }
    }

    fn send(&mut self, frame: &Frame) {
        let line = jarvis_proto::encode(frame).expect("编码帧");
        let stdin = self.child.stdin.as_mut().expect("stdin 可用");
        stdin.write_all(line.as_bytes()).expect("写帧");
        stdin.flush().expect("flush");
    }

    /// 读一帧。超时用 `child` 的存活判据兜底 —— 这里直接阻塞读，
    /// 因为「读不到」就意味着缺陷，让测试超时（CI 层面）暴露比自欺更好。
    fn recv(&mut self) -> Frame {
        let mut line = String::new();
        let n = self.stdout.read_line(&mut line).expect("读 stdout");
        assert!(n > 0, "stdout 提前 EOF（子进程退出或没写帧）");
        jarvis_proto::decode(&line).unwrap_or_else(|e| panic!("解帧失败 {e}: {line:?}"))
    }

    fn hello(&mut self) {
        self.send(&Frame::Hello(jarvis_proto::Hello {
            protocol_version: jarvis_proto::PROTOCOL_VERSION,
            brain_version: "e2e".into(),
            report_level: jarvis_proto::ReportLevel::Stages,
        }));
        match self.recv() {
            Frame::Ready(r) => {
                assert_eq!(r.protocol_version, jarvis_proto::PROTOCOL_VERSION);
                assert!(!r.exec_version.is_empty(), "ready 要带版本");
                assert!(r.capabilities.cancellable, "stdio 侧必须支持取消");
            }
            other => panic!("握手应回 ready，实际 {other:?}"),
        }
    }

    fn chat(&mut self, session: &str, text: &str) -> ChatReply {
        let req = ChatRequest::new(session, text);
        let rid = req.request_id.clone();
        self.send(&Frame::Chat(req));
        match self.recv() {
            Frame::ChatDone(reply) => {
                assert_eq!(reply.request_id, rid, "回复必须对得上请求 id");
                reply
            }
            other => panic!("chat 应回 chat_done，实际 {other:?}"),
        }
    }

    /// 关 stdin（= EOF），等进程自己退。
    fn close_stdin_and_wait(mut self) -> Option<std::process::ExitStatus> {
        drop(self.child.stdin.take());
        // 5 秒足够：EOF 之后没有在途请求时应当立刻退。
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        loop {
            match self.child.try_wait().expect("try_wait") {
                Some(st) => return Some(st),
                None if std::time::Instant::now() >= deadline => {
                    let _ = self.child.kill();
                    return None;
                }
                None => std::thread::sleep(std::time::Duration::from_millis(50)),
            }
        }
    }
}

impl Drop for Brain {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn body_contains(hay: &str, needle: &str) -> bool {
    // 请求体是原始 HTTP 文本，中文按 UTF-8 原样出现。
    hay.contains(needle)
}

// ---------------------------------------------------------------------------
// 用例
// ---------------------------------------------------------------------------

/// 最小闭环：握手 → 一问 → 一答。这是「链路通了」的定义。
#[test]
fn handshake_then_one_chat_round() {
    let llm = MockLlm::start();
    let fx = Fixture::new(&llm);
    let mut brain = Brain::start(&fx);

    brain.hello();
    let reply = brain.chat("e2e:1", "你好");

    assert!(reply.is_ok(), "不该失败: {:?}", reply.error);
    assert_eq!(reply.text, "好的");
    assert!(!reply.executed, "直接回答不算执行");
    assert!(reply.task_id.is_none());
    assert!(reply.trace.is_none(), "没执行就不该有 trace");
    assert_eq!(llm.hits(), 1, "应恰好调一次 LLM");

    let st = brain.close_stdin_and_wait();
    assert!(st.is_some(), "EOF 后必须自己退出，不能挂住");
}

/// 多轮：同一 session 的第二轮，提示词里必须带上第一轮。
///
/// 判据是**请求体**而不是内部结构 —— 与 `server_mode` 的会话测试同一口径：
/// 历史是否生效，只有「模型看到的东西」能证明。
#[test]
fn second_turn_in_same_session_sees_history() {
    let llm = MockLlm::start();
    let fx = Fixture::new(&llm);
    let mut brain = Brain::start(&fx);

    brain.hello();
    brain.chat("e2e:1", "第一句有独特标记ABC");
    brain.chat("e2e:1", "第二句");

    let bodies = llm.request_bodies();
    assert_eq!(bodies.len(), 2, "两轮 = 两次 LLM 调用");
    assert!(
        body_contains(&bodies[1], "第一句有独特标记ABC"),
        "第二轮提示词应带上一轮原话，实际: {}",
        &bodies[1][..bodies[1].len().min(800)]
    );
}

/// 不同 session 互不污染。
#[test]
fn sessions_are_isolated() {
    let llm = MockLlm::start();
    let fx = Fixture::new(&llm);
    let mut brain = Brain::start(&fx);

    brain.hello();
    brain.chat("A", "A的私密内容XYZ");
    brain.chat("B", "B的话");

    let bodies = llm.request_bodies();
    assert!(
        !body_contains(&bodies[1], "A的私密内容XYZ"),
        "B 的提示词里不该出现 A 的内容"
    );
}

/// 坏 JSON 行：回 `error` 帧（code 4000），且连接继续可用。
///
/// 这条同时验证「stdout 只有帧」：如果大脑往 stdout 打了个日志，
/// 这里读到的第一行就不是 error 帧。
#[test]
fn bad_json_yields_error_frame_and_keeps_connection() {
    let llm = MockLlm::start();
    let fx = Fixture::new(&llm);
    let mut brain = Brain::start(&fx);

    brain.hello();

    let stdin = brain.child.stdin.as_mut().unwrap();
    stdin.write_all(b"{not json at all}\n").unwrap();
    stdin.flush().unwrap();

    match brain.recv() {
        Frame::Error(e) => {
            assert_eq!(e.code, 4000, "4xxx = 你发的东西不对");
            assert!(e.message.contains("解析"), "错误文案要能定位: {}", e.message);
        }
        other => panic!("应回 error，实际 {other:?}"),
    }

    // 连接仍然可用：坏一行只丢那一行。
    let reply = brain.chat("e2e:1", "还能说话");
    assert!(reply.is_ok(), "坏帧之后连接必须还能用: {:?}", reply.error);
}

/// 空行被忽略，不产生任何帧。
#[test]
fn blank_lines_are_ignored() {
    let llm = MockLlm::start();
    let fx = Fixture::new(&llm);
    let mut brain = Brain::start(&fx);

    brain.hello();

    let stdin = brain.child.stdin.as_mut().unwrap();
    stdin.write_all(b"\n\n   \n").unwrap();
    stdin.flush().unwrap();

    // 紧接着发一个正常请求：如果空行产生了帧，这里读到的就不是 chat_done。
    let reply = brain.chat("e2e:1", "空行之后");
    assert!(reply.is_ok());
}

/// `cancel` 帧清会话，且回 `cancelled`。
#[test]
fn cancel_clears_session_and_acks() {
    let llm = MockLlm::start();
    let fx = Fixture::new(&llm);
    let mut brain = Brain::start(&fx);

    brain.hello();
    brain.chat("e2e:1", "要被清掉的记忆MEMO");

    brain.send(&Frame::Cancel(jarvis_proto::CancelRequest {
        task_id: "e2e:1".into(),
        reason: "e2e".into(),
    }));
    match brain.recv() {
        Frame::Cancelled(c) => {
            assert_eq!(c.task_id, "e2e:1");
            // stdio 侧不跑阶段机，如实回报空 —— 编一个列表等于撒谎。
            assert!(c.completed_stages.is_empty());
        }
        other => panic!("cancel 应回 cancelled，实际 {other:?}"),
    }

    // 清完之后下一轮不该再带上旧内容。
    // 索引是 1 而不是 2：本用例一共只有两次 LLM 调用
    // （清之前一句、清之后一句）。
    brain.chat("e2e:1", "清完之后");
    let bodies = llm.request_bodies();
    assert_eq!(bodies.len(), 2, "两次对话 = 两次 LLM 调用");
    assert!(
        !body_contains(&bodies[1], "要被清掉的记忆MEMO"),
        "清会话后不该再带上旧历史"
    );
}

/// 版本不匹配：回 4002 并退出（这是硬错误，继续跑只会产出两边都看不懂的字段）。
#[test]
fn version_mismatch_is_fatal() {
    let llm = MockLlm::start();
    let fx = Fixture::new(&llm);
    let mut brain = Brain::start(&fx);

    brain.send(&Frame::Hello(jarvis_proto::Hello {
        protocol_version: 999,
        brain_version: "future".into(),
        report_level: jarvis_proto::ReportLevel::Stages,
    }));
    match brain.recv() {
        Frame::Error(e) => assert_eq!(e.code, 4002),
        other => panic!("应回 4002 error，实际 {other:?}"),
    }

    // 进程应自行退出。
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
    let mut exited = false;
    while std::time::Instant::now() < deadline {
        if brain.child.try_wait().unwrap().is_some() {
            exited = true;
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
    assert!(exited, "版本不匹配后必须退出");
}

/// 执行部方向的帧（如 `done`）发到大脑：回 4001，不退出。
#[test]
fn exec_direction_frame_is_rejected_without_dying() {
    let llm = MockLlm::start();
    let fx = Fixture::new(&llm);
    let mut brain = Brain::start(&fx);

    brain.hello();
    brain.send(&Frame::Done(jarvis_proto::DoneReport {
        task_id: "t1".into(),
        ok: true,
        summary: String::new(),
        artifacts: Vec::new(),
        error: String::new(),
        elapsed_ms: 0,
    }));
    match brain.recv() {
        Frame::Error(e) => {
            assert_eq!(e.code, 4001);
            assert_eq!(e.task_id, "t1", "错误帧要能指回肇事帧");
        }
        other => panic!("应回 4001 error，实际 {other:?}"),
    }

    let reply = brain.chat("e2e:1", "我还活着");
    assert!(reply.is_ok());
}

/// 不配 `--serve-stdin` 时行为不变：进程不读 stdin、不写 stdout，
/// 一直等到信号。
///
/// 判据：给它喂一帧 `hello`，然后关掉 stdin —— 它**既不能回帧、
/// 也不能因为 EOF 退出**。前者证明没在服务 stdin，后者证明「EOF 即退出」
/// 这个新行为没有漏到老路径上。
#[test]
fn without_serve_stdin_behaves_as_before() {
    let llm = MockLlm::start();
    let fx = Fixture::new(&llm);

    let mut child = Command::new(env!("CARGO_BIN_EXE_jarvis"))
        .arg("--config")
        .arg(fx.config())
        .arg("--data-dir")
        .arg(fx.data_dir())
        .arg("brain") // 注意：没有 --serve-stdin
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .expect("起 jarvis brain 子进程");

    // 喂一帧再关 stdin。老路径根本不读 stdin，所以这帧不会被消费。
    {
        let stdin = child.stdin.as_mut().unwrap();
        let line = jarvis_proto::encode(&Frame::Hello(jarvis_proto::Hello {
            protocol_version: jarvis_proto::PROTOCOL_VERSION,
            brain_version: "e2e".into(),
            report_level: jarvis_proto::ReportLevel::Stages,
        }))
        .unwrap();
        let _ = stdin.write_all(line.as_bytes());
        let _ = stdin.flush();
    }
    drop(child.stdin.take());

    // 等 3 秒：它必须还活着（EOF 不该杀掉老路径）。
    std::thread::sleep(std::time::Duration::from_secs(3));
    assert!(
        child.try_wait().unwrap().is_none(),
        "不配 --serve-stdin 时，stdin EOF 不该导致退出"
    );

    // 先杀掉再读 stdout。**顺序很重要**：子进程活着时它握着写端，
    // `read_to_end` 会一直等更多字节，把测试挂死（踩过）。
    // 杀掉 + wait 之后写端关闭，read_to_end 立刻返回已缓冲的内容。
    let _ = child.kill();
    let _ = child.wait();

    use std::io::Read;
    let mut out = Vec::new();
    child
        .stdout
        .as_mut()
        .unwrap()
        .read_to_end(&mut out)
        .expect("读 stdout");
    assert!(
        out.is_empty(),
        "不配 --serve-stdin 时 stdout 必须为空，实际: {:?}",
        String::from_utf8_lossy(&out[..out.len().min(200)])
    );

    // 老路径不调 LLM。
    assert_eq!(llm.hits(), 0);
}

/// 配置里的 `[brain] serve_stdin = true` 等价于 `--serve-stdin`。
#[test]
fn config_can_enable_serve_stdin() {
    let llm = MockLlm::start();
    let fx = Fixture::new(&llm);

    // 往配置里追加一节。读出来再写回去，避免手拼整份配置。
    let text = std::fs::read_to_string(fx.config()).unwrap();
    std::fs::write(fx.config(), format!("{text}\n[brain]\nserve_stdin = true\n")).unwrap();

    let mut child = Command::new(env!("CARGO_BIN_EXE_jarvis"))
        .arg("--config")
        .arg(fx.config())
        .arg("--data-dir")
        .arg(fx.data_dir())
        .arg("brain") // 没有命令行开关
        .arg("--cwd")
        .arg(fx.work_dir())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .expect("起子进程");

    let mut brain = Brain {
        stdout: BufReader::new(child.stdout.take().unwrap()),
        child,
    };
    brain.hello();
    let reply = brain.chat("cfg:1", "配置开关生效");
    assert!(reply.is_ok(), "{:?}", reply.error);
}

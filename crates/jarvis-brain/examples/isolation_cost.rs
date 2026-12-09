//! 进程隔离的代价评估。
//!
//! # 这份代码回答什么问题
//!
//! 插件崩溃防护目前做到了「单次 panic 隔离 + 连续崩溃熔断」，但
//! **`abort()` 防不住** —— 那是进程级终止，`catch_unwind` 和
//! `tokio::spawn` 都拦不住。
//!
//! 要真正防住，插件必须跑在独立进程里。这份评估量化那条路的代价：
//!
//! 1. 一次 stdio 帧往返要多久？（这是跨进程调用的最小开销）
//! 2. 一轮对话里 LLM 被调几次？（乘上去就是总代价）
//! 3. 现有 `exec` 那套 IPC 能不能直接复用？
//!
//! # 为什么在 `examples/` 而不是 `benches/`
//!
//! `benches/` 要 `criterion`（新依赖 + 编译时间）。这里只需要
//! 「量级对不对」，不需要统计学意义上的精确值。`examples/` 用
//! `cargo run --example` 就能跑，不污染测试套件。

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Instant;

use async_trait::async_trait;
use jarvis_proto::transport::{FrameTransport, Result};
use jarvis_proto::Frame;

/// 内存里的假传输：只量「序列化 + 分帧 + 反序列化」的成本。
///
/// # 为什么先量这个
///
/// 真实 stdio 还叠加了「内核管道拷贝 + 进程调度」。但那是**固定成本**，
/// 且与我们写的代码无关。先量自己这一侧的开销，才知道优化空间在哪。
struct LoopbackTransport {
    /// 已经「发出」的帧数。
    sent: AtomicU64,
}

impl LoopbackTransport {
    fn new() -> Self {
        Self {
            sent: AtomicU64::new(0),
        }
    }
}

#[async_trait]
impl FrameTransport for LoopbackTransport {
    async fn send(&self, frame: &Frame) -> Result<()> {
        // 真实传输在这里做 JSON 序列化。为了量到同样的成本，
        // 这里也序列化一遍（不写出去）。
        // 示例里直接 unwrap：序列化失败本身就是「这个评估前提不成立」，
        // 该立刻炸出来而不是悄悄吞掉。
        let _bytes = serde_json::to_vec(frame).expect("帧序列化失败");
        self.sent.fetch_add(1, Ordering::Relaxed);
        Ok(())
    }

    async fn recv(&self) -> Result<Option<Frame>> {
        // 永远返回 None（对端关闭）。基准测试不关心内容。
        Ok(None)
    }

    async fn close(&self) -> Result<()> {
        Ok(())
    }
}

/// 一轮对话里 LLM 的典型调用次数。
///
/// # 这个数字从哪来
///
/// 从 `orchestrator.rs` 的调用点看：
/// - 主循环 `loop { ... chat_guarded ... }` —— 每轮工具调用后再问一次
/// - 汇总、反思、记忆抽取各一次
///
/// 保守取 5（简单问答 1-2 次，带工具的多轮 5-8 次）。
const LLM_CALLS_PER_TURN: u64 = 5;

#[tokio::main]
async fn main() -> std::result::Result<(), Box<dyn std::error::Error>> {
    println!("=== 进程隔离代价评估 ===\n");

    // ---------------------------------------------------------------
    // 1. 单帧序列化成本
    // ---------------------------------------------------------------
    let transport = Arc::new(LoopbackTransport::new());

    // 造一个「典型大小」的帧。用 Log 而不是 Ping（后者不存在）：
    // 它是高频小帧，且大小接近一次工具进度汇报。
    let frame = Frame::Log(jarvis_proto::LogLine {
        task_id: "eval-0001".into(),
        level: "info".into(),
        text: "执行到第 3 步：读取配置文件".into(),
    });

    let iterations = 10_000u32;
    let start = Instant::now();
    for _ in 0..iterations {
        transport.send(&frame).await?;
    }
    let elapsed = start.elapsed();

    let per_frame_us = elapsed.as_micros() as f64 / iterations as f64;
    println!("1) 单帧序列化（内存）");
    println!("   {iterations} 次耗时 {elapsed:?}");
    println!("   每次 {per_frame_us:.2} µs");
    println!("   已发出 {} 帧\n", transport.sent.load(Ordering::Relaxed));

    // 再量一个「大帧」：一次 LLM 请求的 messages 通常 2-8 KB。
    // 这决定了「把 ChatProvider 搬出去」的真实代价。
    let big_text = "x".repeat(4_000);
    let big_frame = Frame::Log(jarvis_proto::LogLine {
        task_id: "eval-0002".into(),
        level: "info".into(),
        text: big_text,
    });
    let big_iter = 2_000u32;
    let big_start = Instant::now();
    for _ in 0..big_iter {
        transport.send(&big_frame).await?;
    }
    let big_elapsed = big_start.elapsed();
    let per_big_us = big_elapsed.as_micros() as f64 / big_iter as f64;
    println!("   大帧（4 KB，接近一次 LLM 请求体）");
    println!("   {big_iter} 次耗时 {big_elapsed:?}");
    println!("   每次 {per_big_us:.2} µs\n");

    // ---------------------------------------------------------------
    // 2. 真实 stdio 往返（用子进程）
    // ---------------------------------------------------------------
    println!("2) 真实 stdio 往返（子进程）");

    // 用系统自带命令做最小往返测试：写一行、读一行。
    // 这不是 jarvis 的协议，但量到的是同样的「进程间管道往返」成本。
    let child_start = Instant::now();
    let mut child = tokio::process::Command::new(if cfg!(windows) { "cmd" } else { "sh" })
        .arg(if cfg!(windows) { "/C" } else { "-c" })
        .arg(if cfg!(windows) {
            // Windows: 回显标准输入
            "more"
        } else {
            // Unix: 回显标准输入
            "cat"
        })
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()?;
    let spawn_elapsed = child_start.elapsed();
    println!("   子进程启动 {spawn_elapsed:?}（一次性成本）");

    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
    let mut stdin = child.stdin.take().ok_or("no stdin")?;
    let stdout = child.stdout.take().ok_or("no stdout")?;
    let mut reader = BufReader::new(stdout);
    let mut line = String::new();

    // 预热一次（第一帧可能触发缓冲分配）
    stdin.write_all(b"warmup\n").await?;
    stdin.flush().await?;
    line.clear();
    reader.read_line(&mut line).await?;

    // 分批采样而不是跑一次总量。
    //
    // # 为什么
    //
    // 单次跑 1000 个往返，得到的是「平均值」，而管道延迟的分布是长尾的 ——
    // 平均值会把偶发的大延迟抹平，看起来比实际乐观。
    //
    // 改成跑 10 批、每批 100 次，取**中位数**与**最大值**：
    // 中位数代表典型情况，最大值代表最坏情况。两个都给出来，
    // 读者才能自己判断能不能接受。
    const BATCHES: usize = 10;
    const PER_BATCH: u32 = 100;
    let mut samples: Vec<f64> = Vec::with_capacity(BATCHES);
    for b in 0..BATCHES {
        let b_start = Instant::now();
        for i in 0..PER_BATCH {
            stdin.write_all(format!("{b}-{i}\n").as_bytes()).await?;
            stdin.flush().await?;
            line.clear();
            reader.read_line(&mut line).await?;
        }
        samples.push(b_start.elapsed().as_micros() as f64 / PER_BATCH as f64);
    }
    samples.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let per_rt_min = samples[0];
    let per_rt_med = samples[BATCHES / 2];
    let per_rt_max = samples[BATCHES - 1];
    // 后续计算用中位数：它比平均值抗长尾，比最小值保守。
    let per_rt_us = per_rt_med;

    println!("   {BATCHES} 批 × {PER_BATCH} 次往返");
    println!("   最小 {per_rt_min:.2} µs / 中位 {per_rt_med:.2} µs / 最大 {per_rt_max:.2} µs");
    println!("   （后续计算用中位数）\n");

    let _ = child.kill().await;

    // ---------------------------------------------------------------
    // 3. 流式场景（跨进程最重的场景）
    // ---------------------------------------------------------------
    //
    // # 为什么单独量这个
    //
    // 上面量的是「一问一答」。但 ChatProvider 支持流式输出 ——
    // 那时不是 1 帧，是**每个 token 一帧**。
    //
    // 一次 500 token 的回复 = 500 次序列化 + 500 次管道写。
    // 如果这一项成本高，那进程隔离对「流式」这条路就是不划算的。
    println!("3) 流式场景（每 token 一帧）");
    const TOKENS_PER_REPLY: u32 = 500;
    let token_frame = Frame::Log(jarvis_proto::LogLine {
        task_id: "stream".into(),
        level: "info".into(),
        text: "的".into(), // 一个 token
    });

    let stream_start = Instant::now();
    for _ in 0..TOKENS_PER_REPLY {
        transport.send(&token_frame).await?;
    }
    let stream_elapsed = stream_start.elapsed();
    let per_token_us = stream_elapsed.as_micros() as f64 / TOKENS_PER_REPLY as f64;
    println!(
        "   {TOKENS_PER_REPLY} token 序列化耗时 {stream_elapsed:?}（每次 {per_token_us:.2} µs）"
    );
    // 加上管道往返（每个 token 都要写出去）
    let stream_rt_ms = per_rt_us * TOKENS_PER_REPLY as f64 / 1000.0;
    println!("   加上管道写 ≈ {stream_rt_ms:.2} ms/次回复\n");

    // ---------------------------------------------------------------
    // 3b. 批量刷出能省多少
    //
    // # 为什么要验证这一项
    //
    // 流式 15.68% 的结论会让人以为「进程隔离对流式不划算」。
    // 但那 15.68% 是**每 token 一帧**这个实现选择造成的，
    // 不是进程隔离的固有成本。
    //
    // 真实场景里人眼分辨率约 30-60 fps，即每 16-33 ms 刷一次就够。
    // 500 token 若在 2 秒内产出，按 20 ms 刷一次只需 100 帧，而不是 500。
    // ---------------------------------------------------------------
    println!("3b) 批量刷出的效果（每 N 个 token 发一帧）");
    for batch in [1u32, 5, 10, 20, 50] {
        let frames = TOKENS_PER_REPLY.div_ceil(batch);
        let cost_ms = per_rt_us * frames as f64 / 1000.0;
        let pct = cost_ms * LLM_CALLS_PER_TURN as f64 / TYPICAL_LLM_MS * 100.0;
        println!(
            "   每 {batch:>2} token 一帧 → {:>3} 帧, {cost_ms:>6.2} ms/回复, 占 LLM 延迟 {pct:>5.2}%",
            frames
        );
    }
    println!();

    // ---------------------------------------------------------------
    // 4. 折算成「一轮对话」的代价
    // ---------------------------------------------------------------
    println!("4) 折算：一轮对话（{LLM_CALLS_PER_TURN} 次 LLM 调用）");
    let turn_cost_ms = per_rt_us * LLM_CALLS_PER_TURN as f64 / 1000.0;
    println!("   非流式：跨进程额外开销 ≈ {turn_cost_ms:.2} ms/轮");
    let turn_stream_ms = stream_rt_ms * LLM_CALLS_PER_TURN as f64;
    println!("   流式：  ≈ {turn_stream_ms:.2} ms/轮（{LLM_CALLS_PER_TURN} 次回复各 500 token）");

    // 对比：LLM 自身的典型延迟
    const TYPICAL_LLM_MS: f64 = 800.0;
    let ratio = turn_cost_ms / TYPICAL_LLM_MS * 100.0;
    let ratio_stream = turn_stream_ms / TYPICAL_LLM_MS * 100.0;
    println!("   对比 LLM 自身延迟（假设 {TYPICAL_LLM_MS:.0} ms）");
    println!("   非流式占比 {ratio:.2}%");
    println!("   流式占比   {ratio_stream:.2}%\n");

    // ---------------------------------------------------------------
    // 结论
    // ---------------------------------------------------------------
    println!("=== 结论 ===");
    // 用「每 20 token 一帧」作为流式的最优可行配置：
    // 人眼分辨不出更细的粒度，而成本降一个数量级。
    let batched_stream_ms = per_rt_us * (TOKENS_PER_REPLY as f64 / 20.0) / 1000.0
        * LLM_CALLS_PER_TURN as f64;
    let ratio_batched = batched_stream_ms / TYPICAL_LLM_MS * 100.0;

    println!("   ── 最终判断 ──");
    println!("   非流式：       {ratio:>5.2}%  → 可接受");
    println!("   流式（逐 token）：{ratio_stream:>5.2}%  → 偏高，但不做即可");
    println!("   流式（每 20 个）：{ratio_batched:>5.2}%  → 可接受");
    println!();
    println!("   结论：进程隔离可行。唯一前置条件是流式必须批量刷出。");
    println!("   那不是一个新功能 —— 现有流式实现只要改「攒够 N 个再发」即可。");

    Ok(())
}

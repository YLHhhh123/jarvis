//! `web_search` 端到端演示 / 实测：真实 HTTP、真实轮换、真实降级。
//!
//! # 为什么需要这个 example 而不是只靠单测
//!
//! 单测断言的是「函数返回什么」。这里断言的是**线上真发生了什么**：
//!
//! 1. 两个 key 时，第一次调用打的是哪个 key、第二次打的是哪个
//!    （顺序轮换的证据在请求头上，不在返回值里）；
//! 2. 一个 key 撞 401 之后，**下一次调用**是否真的避开它
//!    （冷却的粘性只能跨调用观察）；
//! 3. 首选后端全挂时，降级到次选的那一次请求是否真的发出去了；
//! 4. 全失败时给用户看的错误长什么样（这一条是纯文本质量，
//!    只能打印出来看）。
//!
//! 跑法：`cargo run -p jarvis-brain --example web_search_demo`
//! 全程只连回环地址上的桩服务，不碰外网。

use std::sync::{Arc, Mutex};
use std::time::Duration;

use jarvis_brain::tools::{ToolCall, ToolRegistry};
use jarvis_brain::tools_web::{
    ProviderConfig, WebSearchClient, WebSearchConfig, WebSearchToolHandler,
};
use jarvis_brain::InternalToolHandler;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

// ---------------------------------------------------------------------------
// 桩服务
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
enum Behavior {
    /// 回这份 JSON。
    Json(String),
    /// 回这个状态码 + 这段 body。
    Status(u16, String),
}

struct Captured {
    head: String,
    #[allow(dead_code)]
    body: Vec<u8>,
}

impl Captured {
    fn header(&self, name: &str) -> String {
        let lower = name.to_ascii_lowercase();
        self.head
            .lines()
            .skip(1)
            .find_map(|l| {
                let (k, v) = l.split_once(':')?;
                if k.trim().to_ascii_lowercase() == lower {
                    Some(v.trim().to_string())
                } else {
                    None
                }
            })
            .unwrap_or_default()
    }
}

struct Stub {
    base: String,
    seen: Arc<Mutex<Vec<Captured>>>,
}

impl Stub {
    /// 按队列回响应；队列用完后重复最后一条。
    async fn start(behaviors: Vec<Behavior>) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let seen = Arc::new(Mutex::new(Vec::new()));
        let store = seen.clone();
        let queue = Arc::new(Mutex::new(behaviors));
        let n = Arc::new(Mutex::new(0usize));

        tokio::spawn(async move {
            loop {
                let Ok((mut sock, _)) = listener.accept().await else {
                    return;
                };
                let store = store.clone();
                let queue = queue.clone();
                let n = n.clone();
                tokio::spawn(async move {
                    let mut buf = Vec::new();
                    let mut chunk = [0u8; 4096];
                    let head_end = loop {
                        let Ok(k) = sock.read(&mut chunk).await else {
                            return;
                        };
                        if k == 0 {
                            return;
                        }
                        buf.extend_from_slice(&chunk[..k]);
                        if let Some(p) = find(&buf, b"\r\n\r\n") {
                            break p;
                        }
                        if buf.len() > 1 << 20 {
                            return;
                        }
                    };
                    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
                    let mut body = buf[head_end + 4..].to_vec();
                    let want: usize = head
                        .lines()
                        .find_map(|l| {
                            let (k, v) = l.split_once(':')?;
                            if k.trim().eq_ignore_ascii_case("content-length") {
                                v.trim().parse().ok()
                            } else {
                                None
                            }
                        })
                        .unwrap_or(0);
                    while body.len() < want {
                        let Ok(k) = sock.read(&mut chunk).await else {
                            break;
                        };
                        if k == 0 {
                            break;
                        }
                        body.extend_from_slice(&chunk[..k]);
                    }
                    store.lock().unwrap().push(Captured { head, body });

                    let idx = {
                        let mut g = n.lock().unwrap();
                        let i = *g;
                        *g += 1;
                        i
                    };
                    let b = {
                        let q = queue.lock().unwrap();
                        q[idx.min(q.len() - 1)].clone()
                    };
                    let (status, payload) = match b {
                        Behavior::Json(j) => (200u16, j),
                        Behavior::Status(s, j) => (s, j),
                    };
                    let head_txt = format!(
                        "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n\
                         Content-Length: {}\r\nConnection: close\r\n\r\n",
                        payload.len()
                    );
                    let _ = sock.write_all(head_txt.as_bytes()).await;
                    let _ = sock.write_all(payload.as_bytes()).await;
                    let _ = sock.flush().await;
                    let _ = sock.shutdown().await;
                });
            }
        });

        Self {
            base: format!("http://{addr}"),
            seen,
        }
    }

    fn keys(&self) -> Vec<String> {
        self.seen
            .lock()
            .unwrap()
            .iter()
            .map(|c| {
                let a = c.header("authorization");
                if a.is_empty() {
                    c.header("x-subscription-token")
                } else {
                    a
                }
            })
            .collect()
    }

    fn count(&self) -> usize {
        self.seen.lock().unwrap().len()
    }
}

fn find(hay: &[u8], needle: &[u8]) -> Option<usize> {
    hay.windows(needle.len()).position(|w| w == needle)
}

fn tavily_ok(n: usize) -> String {
    let rows: Vec<String> = (1..=n)
        .map(|i| {
            format!(
                r#"{{"title":"结果 {i}","url":"https://example.com/{i}","content":"第 {i} 条摘要","published_date":"2026-03-04"}}"#
            )
        })
        .collect();
    format!(r#"{{"results":[{}]}}"#, rows.join(","))
}

fn brave_ok() -> String {
    r#"{"web":{"results":[{"title":"Brave 兜底","url":"https://brave.example/1","description":"Brave 摘要"}]}}"#
        .to_string()
}

fn hdr(title: &str) {
    println!("\n{}", "=".repeat(72));
    println!("{title}");
    println!("{}", "=".repeat(72));
}

#[tokio::main]
async fn main() {
    // -----------------------------------------------------------------
    hdr("① key 顺序轮换：两个 key，连续三次调用应打 k0 → k1 → k0");
    // -----------------------------------------------------------------
    {
        let stub = Stub::start(vec![Behavior::Json(tavily_ok(2))]).await;
        let mut cfg = WebSearchConfig {
            providers: vec!["tavily".into()],
            timeout_seconds: 5,
            ..Default::default()
        };
        cfg.tavily = ProviderConfig::with_keys(["tvly-KEY-0", "tvly-KEY-1"])
            .with_base_url(&stub.base);
        let client = WebSearchClient::new(cfg);

        for i in 1..=3 {
            let r = client.search("轮换测试", 2).await.expect("应成功");
            println!(
                "  第 {i} 次调用 → 后端 {} / 命中 {} 条 / 降级 {} 次",
                r.provider,
                r.hits.len(),
                r.fallbacks
            );
        }
        println!("  实际发出的 key 序列: {:?}", stub.keys());
        assert_eq!(
            stub.keys(),
            vec![
                "Bearer tvly-KEY-0".to_string(),
                "Bearer tvly-KEY-1".to_string(),
                "Bearer tvly-KEY-0".to_string()
            ],
            "应严格顺序轮换"
        );
        println!("  ✅ 顺序轮换验证通过");
    }

    // -----------------------------------------------------------------
    hdr("② 撞墙冷却的粘性：k0 拿 401 之后，下一次调用应直接跳过 k0");
    // -----------------------------------------------------------------
    {
        let stub = Stub::start(vec![
            Behavior::Status(401, r#"{"error":"invalid key"}"#.into()),
            Behavior::Json(tavily_ok(1)),
            Behavior::Json(tavily_ok(1)),
        ])
        .await;
        let mut cfg = WebSearchConfig {
            providers: vec!["tavily".into()],
            timeout_seconds: 5,
            ..Default::default()
        };
        cfg.tavily = ProviderConfig::with_keys(["tvly-BAD", "tvly-GOOD"])
            .with_base_url(&stub.base);
        let client = WebSearchClient::new(cfg);

        let r1 = client.search("第一次", 1).await.expect("第二个 key 应成功");
        println!(
            "  第 1 次调用 → 后端 {} / 降级 {} 次（k0 401 后换 k1）",
            r1.provider, r1.fallbacks
        );
        let r2 = client.search("第二次", 1).await.expect("应成功");
        println!("  第 2 次调用 → 后端 {} / 降级 {} 次", r2.provider, r2.fallbacks);

        let keys = stub.keys();
        println!("  实际发出的 key 序列: {keys:?}");
        assert_eq!(keys[0], "Bearer tvly-BAD", "第一次该先试第一个 key");
        assert_eq!(keys[1], "Bearer tvly-GOOD", "401 后应换第二个 key");
        assert_eq!(
            keys[2], "Bearer tvly-GOOD",
            "第二次调用应跳过冷却中的 BAD，直接用 GOOD"
        );
        assert_eq!(r2.fallbacks, 0, "撞墙的 key 被跳过 = 这次没有降级");
        println!("  ✅ 冷却粘性验证通过（坏 key 被自动排到后面）");
    }

    // -----------------------------------------------------------------
    hdr("③ 跨后端降级：tavily 全 429 → 自动落到 brave");
    // -----------------------------------------------------------------
    {
        let stub = Stub::start(vec![
            Behavior::Status(429, r#"{"error":"rate limited"}"#.into()),
            Behavior::Json(brave_ok()),
        ])
        .await;
        let mut cfg = WebSearchConfig {
            providers: vec!["tavily".into(), "brave".into()],
            timeout_seconds: 5,
            ..Default::default()
        };
        cfg.tavily = ProviderConfig::with_keys(["tvly-X"]).with_base_url(&stub.base);
        cfg.brave = ProviderConfig::with_keys(["BSA-Y"]).with_base_url(&stub.base);
        let client = WebSearchClient::new(cfg);

        let r = client.search("降级测试", 1).await.expect("次选应成功");
        println!(
            "  结果 → 后端 {} / 命中 {} 条（{}）/ 降级 {} 次",
            r.provider,
            r.hits.len(),
            r.hits[0].title,
            r.fallbacks
        );
        println!("  实际请求数: {}（tavily 一次 + brave 一次）", stub.count());
        println!("  发出的凭据: {:?}", stub.keys());
        assert_eq!(r.provider, "brave");
        assert_eq!(r.fallbacks, 1);
        assert_eq!(stub.count(), 2);
        println!("  ✅ 降级验证通过");
    }

    // -----------------------------------------------------------------
    hdr("④ 全失败时的错误长什么样（可诊断性）");
    // -----------------------------------------------------------------
    {
        let stub = Stub::start(vec![
            Behavior::Status(401, r#"{"error":"invalid api key"}"#.into()),
            Behavior::Status(401, r#"{"error":"invalid api key"}"#.into()),
            Behavior::Status(429, r#"{"error":"quota exceeded"}"#.into()),
        ])
        .await;
        let mut cfg = WebSearchConfig {
            providers: vec!["tavily".into(), "brave".into(), "exa".into()],
            timeout_seconds: 5,
            ..Default::default()
        };
        cfg.tavily =
            ProviderConfig::with_keys(["tvly-DEAD-1", "tvly-DEAD-2"]).with_base_url(&stub.base);
        cfg.brave = ProviderConfig::with_keys(["BSA-DEAD"]).with_base_url(&stub.base);
        // exa 故意不配 key

        let client = WebSearchClient::new(cfg);
        let err = client.search("全挂测试", 3).await.expect_err("应全失败");
        println!("  用户/模型看到的错误文本：");
        for line in err.to_string().lines() {
            println!("    {line}");
        }
        let text = err.to_string();
        assert!(text.contains("tavily") && text.contains("brave"));
        assert!(text.contains("401") && text.contains("429"));
        assert!(text.contains("未配置 key"), "未配的后端要单独说");
        assert!(!text.contains("tvly-DEAD"), "错误里不能出现 key 明文");
        println!("  ✅ 可诊断性验证通过（且不含 key 明文）");
    }

    // -----------------------------------------------------------------
    hdr("⑤ 工具定义与 handler 接线");
    // -----------------------------------------------------------------
    {
        let spec = ToolRegistry::web_search_spec();
        println!("  工具名: {}", spec.name);
        println!("  kind: {:?}", spec.kind);
        println!("  描述: {}", spec.description);
        for p in &spec.params {
            println!(
                "  参数 {} ({}) 必填={} — {}",
                p.name, p.kind, p.required, p.description
            );
        }

        let reg = ToolRegistry::with_builtins();
        reg.register(spec);
        println!("\n  注册后能在表里找到: {}", reg.get("web_search").is_some());

        let stub = Stub::start(vec![Behavior::Json(tavily_ok(2))]).await;
        let mut cfg = WebSearchConfig {
            providers: vec!["tavily".into()],
            timeout_seconds: 5,
            ..Default::default()
        };
        cfg.tavily = ProviderConfig::with_keys(["k"]).with_base_url(&stub.base);
        let h = WebSearchToolHandler::new(Arc::new(WebSearchClient::new(cfg)));

        let mut args = std::collections::HashMap::new();
        args.insert("query".to_string(), "实测查询".to_string());
        args.insert("count".to_string(), "2".to_string());
        let out = h
            .handle(&ToolCall {
                tool: "web_search".into(),
                args,
            })
            .await;
        match out {
            jarvis_brain::tools_exec::ToolOutcome::Text(t) => {
                println!("\n  handler 渲染出的文本（模型看到的就是这个）：");
                for line in t.lines() {
                    println!("    {line}");
                }
            }
            other => panic!("应返回 Text，实际 {other:?}"),
        }

        // 空 query 不发请求
        let before = stub.count();
        let mut empty = std::collections::HashMap::new();
        empty.insert("query".to_string(), "   ".to_string());
        let bad = h
            .handle(&ToolCall {
                tool: "web_search".into(),
                args: empty,
            })
            .await;
        let msg = match bad {
            jarvis_brain::tools_exec::ToolOutcome::Failed(e) => e,
            other => panic!("空 query 应 Failed，实际 {other:?}"),
        };
        println!("\n  空 query 的拒绝文案: {msg}");
        assert_eq!(stub.count(), before, "本地校验失败不该发请求");
        println!("  ✅ 接线与本地校验验证通过");

        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    hdr("全部实测通过");
}

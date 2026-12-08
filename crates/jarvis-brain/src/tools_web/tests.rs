//! `web_search` 的测试。
//!
//! # 为什么起真 HTTP 服务而不是 mock 掉 reqwest
//!
//! 这一层最大的风险全在**线上字节**上：Brave 用 query string、Tavily 用 JSON body、
//! Exa 的摘要在嵌套对象里、Bocha 的 `data.webPages.value` 少一层就是空结果。
//! 这些东西只有让真实的 HTTP 栈跑一遍才会暴露。
//!
//! 桩服务做四件事：按队列回响应、记录收到的请求、可选延迟、可选「只收不回」
//! （用于测超时）。全部在回环地址上，不碰外网。
//!
//! # 为什么时间要显式传入
//!
//! 冷却相关的测试用 `acquire_at` / `mark_exhausted_at` 传假时间戳。
//! 靠 `sleep(60s)` 验证「冷却到期后恢复」在 CI 上必然变成随机失败。

use std::sync::{Arc, Mutex};

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

use super::*;
use crate::tools::{ToolCall, ToolKind, ToolRegistry};

// ---------------------------------------------------------------------------
// 桩服务
// ---------------------------------------------------------------------------

/// 一条被桩服务收到的请求。
#[derive(Debug, Clone, Default)]
pub struct Captured {
    /// 请求行 + 全部 header。
    pub head: String,
    pub body: Vec<u8>,
}

impl Captured {
    /// header 里某个键的值（大小写不敏感）。
    pub fn header(&self, name: &str) -> Option<String> {
        let lower = name.to_ascii_lowercase();
        self.head
            .lines()
            .skip(1)
            .find_map(|line| {
                let (k, v) = line.split_once(':')?;
                if k.trim().to_ascii_lowercase() == lower {
                    Some(v.trim().to_string())
                } else {
                    None
                }
            })
    }

    /// 请求行里的方法与路径。
    pub fn request_line(&self) -> String {
        self.head.lines().next().unwrap_or("").to_string()
    }

    pub fn path(&self) -> String {
        self.request_line()
            .split_whitespace()
            .nth(1)
            .unwrap_or("")
            .to_string()
    }

    pub fn body_lossy(&self) -> String {
        String::from_utf8_lossy(&self.body).to_string()
    }

    /// body 当 JSON 看。
    pub fn body_json(&self) -> serde_json::Value {
        serde_json::from_str(&self.body_lossy()).unwrap_or(serde_json::Value::Null)
    }
}

/// 桩服务的一条预设响应。
#[derive(Debug, Clone)]
pub struct Reply {
    pub status: u16,
    pub content_type: String,
    pub body: Vec<u8>,
    /// 回包前的延迟（毫秒）。
    pub delay_ms: u64,
    /// `true` = 收下请求但永不回包（测超时用）。
    pub hang: bool,
}

impl Reply {
    pub fn json(body: impl Into<String>) -> Self {
        Self {
            status: 200,
            content_type: "application/json".to_string(),
            body: body.into().into_bytes(),
            delay_ms: 0,
            hang: false,
        }
    }

    pub fn status_json(status: u16, body: impl Into<String>) -> Self {
        Self {
            status,
            content_type: "application/json".to_string(),
            body: body.into().into_bytes(),
            delay_ms: 0,
            hang: false,
        }
    }

    pub fn with_delay(mut self, ms: u64) -> Self {
        self.delay_ms = ms;
        self
    }

    pub fn hang() -> Self {
        Self {
            status: 200,
            content_type: "application/json".to_string(),
            body: Vec::new(),
            delay_ms: 0,
            hang: true,
        }
    }
}

/// 按队列回响应的桩服务。
pub struct MockServer {
    /// `http://127.0.0.1:<port>`
    pub base: String,
    captured: Arc<Mutex<Vec<Captured>>>,
}

impl MockServer {
    /// 起服务。第 N 个请求用第 N 条响应；队列用完后**重复最后一条**
    /// （这样「只关心最后一次」的测试不必精算次数）。
    pub async fn start(replies: Vec<Reply>) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("绑定回环端口");
        let addr = listener.local_addr().expect("取本地地址");
        let captured = Arc::new(Mutex::new(Vec::new()));
        let store = captured.clone();
        let queue = Arc::new(Mutex::new(replies));
        let served = Arc::new(Mutex::new(0usize));

        tokio::spawn(async move {
            loop {
                let Ok((mut sock, _)) = listener.accept().await else {
                    return;
                };
                let store = store.clone();
                let queue = queue.clone();
                let served = served.clone();

                tokio::spawn(async move {
                    // 读 header 到空行
                    let mut buf: Vec<u8> = Vec::with_capacity(8192);
                    let mut chunk = [0u8; 4096];
                    let head_end = loop {
                        let Ok(n) = sock.read(&mut chunk).await else {
                            return;
                        };
                        if n == 0 {
                            return;
                        }
                        buf.extend_from_slice(&chunk[..n]);
                        if let Some(pos) = find_subslice(&buf, b"\r\n\r\n") {
                            break pos;
                        }
                        if buf.len() > 1 << 20 {
                            return;
                        }
                    };

                    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
                    let mut body: Vec<u8> = buf[head_end + 4..].to_vec();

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
                        let Ok(n) = sock.read(&mut chunk).await else {
                            break;
                        };
                        if n == 0 {
                            break;
                        }
                        body.extend_from_slice(&chunk[..n]);
                    }

                    store
                        .lock()
                        .unwrap_or_else(|e| e.into_inner())
                        .push(Captured { head, body });

                    // 取本次响应：下标 = 已服务次数（封顶到最后一条）
                    let idx = {
                        let mut s = served.lock().unwrap_or_else(|e| e.into_inner());
                        let i = *s;
                        *s += 1;
                        i
                    };
                    let reply = {
                        let q = queue.lock().unwrap_or_else(|e| e.into_inner());
                        if q.is_empty() {
                            return;
                        }
                        q[idx.min(q.len() - 1)].clone()
                    };

                    if reply.delay_ms > 0 {
                        tokio::time::sleep(std::time::Duration::from_millis(reply.delay_ms)).await;
                    }
                    if reply.hang {
                        // 只收不回：让客户端自己超时。挂住直到对端断开。
                        let mut sink = [0u8; 256];
                        loop {
                            match sock.read(&mut sink).await {
                                Ok(0) | Err(_) => return,
                                Ok(_) => continue,
                            }
                        }
                    }

                    let ct = if reply.content_type.is_empty() {
                        String::new()
                    } else {
                        format!("Content-Type: {}\r\n", reply.content_type)
                    };
                    let head_txt = format!(
                        "HTTP/1.1 {} {}\r\n{}\
                         Content-Length: {}\r\nConnection: close\r\n\r\n",
                        reply.status,
                        status_text(reply.status),
                        ct,
                        reply.body.len()
                    );
                    let _ = sock.write_all(head_txt.as_bytes()).await;
                    let _ = sock.write_all(&reply.body).await;
                    let _ = sock.flush().await;
                    let _ = sock.shutdown().await;
                });
            }
        });

        Self {
            base: format!("http://{addr}"),
            captured,
        }
    }

    pub fn request(&self, idx: usize) -> Captured {
        self.captured
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .get(idx)
            .cloned()
            .unwrap_or_else(|| panic!("第 {idx} 个请求没收到"))
    }

    pub fn count(&self) -> usize {
        self.captured.lock().unwrap_or_else(|e| e.into_inner()).len()
    }
}

fn status_text(code: u16) -> &'static str {
    match code {
        200 => "OK",
        400 => "Bad Request",
        401 => "Unauthorized",
        403 => "Forbidden",
        404 => "Not Found",
        429 => "Too Many Requests",
        500 => "Internal Server Error",
        503 => "Service Unavailable",
        _ => "Status",
    }
}

fn find_subslice(hay: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || hay.len() < needle.len() {
        return None;
    }
    hay.windows(needle.len()).position(|w| w == needle)
}

// ---------------------------------------------------------------------------
// 测试辅助
// ---------------------------------------------------------------------------

/// Tavily 形状的成功响应。
fn tavily_ok(n: usize) -> String {
    let rows: Vec<serde_json::Value> = (1..=n)
        .map(|i| {
            json!({
                "title": format!("Tavily 结果 {i}"),
                "url": format!("https://example.com/t{i}"),
                "content": format!("第 {i} 条的摘要内容"),
                "published_date": "2026-01-02"
            })
        })
        .collect();
    json!({ "results": rows }).to_string()
}

/// 只配一家的最小配置。
fn cfg_one(provider: SearchProvider, base: &str, keys: &[&str]) -> WebSearchConfig {
    let mut cfg = WebSearchConfig {
        providers: vec![provider.id().to_string()],
        timeout_seconds: 5,
        ..Default::default()
    };
    let pc = ProviderConfig::with_keys(keys.iter().map(|s| s.to_string()))
        .with_base_url(base);
    match provider {
        SearchProvider::Tavily => cfg.tavily = pc,
        SearchProvider::Bocha => cfg.bocha = pc,
        SearchProvider::Brave => cfg.brave = pc,
        SearchProvider::Exa => cfg.exa = pc,
    }
    cfg
}

/// 两家的降级配置（第一个 tavily，第二个 brave）。
fn cfg_two(base: &str, t_keys: &[&str], b_keys: &[&str]) -> WebSearchConfig {
    let mut cfg = WebSearchConfig {
        providers: vec!["tavily".to_string(), "brave".to_string()],
        timeout_seconds: 5,
        ..Default::default()
    };
    cfg.tavily =
        ProviderConfig::with_keys(t_keys.iter().map(|s| s.to_string())).with_base_url(base);
    cfg.brave =
        ProviderConfig::with_keys(b_keys.iter().map(|s| s.to_string())).with_base_url(base);
    cfg
}

fn call_with(args: &[(&str, &str)]) -> ToolCall {
    let mut map = std::collections::HashMap::new();
    for (k, v) in args {
        map.insert((*k).to_string(), (*v).to_string());
    }
    ToolCall {
        tool: TOOL_NAME.to_string(),
        args: map,
    }
}

fn text_of(outcome: ToolOutcome) -> String {
    match outcome {
        ToolOutcome::Text(t) => t,
        other => panic!("应为 Text，实际 {other:?}"),
    }
}

fn failed_of(outcome: ToolOutcome) -> String {
    match outcome {
        ToolOutcome::Failed(e) => e,
        other => panic!("应为 Failed，实际 {other:?}"),
    }
}

// ---------------------------------------------------------------------------
// 1~8：KeyRotator
// ---------------------------------------------------------------------------

#[test]
fn rotator_round_robin_order() {
    let r = KeyRotator::new(["k0", "k1", "k2"], 60_000);
    let got: Vec<String> = (0..6)
        .map(|_| r.acquire_at(1_000).unwrap().key)
        .collect();
    assert_eq!(got, vec!["k0", "k1", "k2", "k0", "k1", "k2"], "应严格顺序轮换");
}

#[test]
fn rotator_reports_index_of_chosen_key() {
    let r = KeyRotator::new(["a", "b"], 60_000);
    assert_eq!(r.acquire_at(0).unwrap().index, 0);
    assert_eq!(r.acquire_at(0).unwrap().index, 1);
    assert_eq!(r.acquire_at(0).unwrap().index, 0);
}

#[test]
fn rotator_skips_cooled_key() {
    let r = KeyRotator::new(["k0", "k1", "k2"], 60_000);
    // 让 k1 冷却到 t=60_000
    r.mark_exhausted_at(1, 1_000);
    // 顺序：k0 → k2 → k0（k1 被跳过）
    assert_eq!(r.acquire_at(2_000).unwrap().key, "k0");
    assert_eq!(r.acquire_at(2_000).unwrap().key, "k2");
    assert_eq!(r.acquire_at(2_000).unwrap().key, "k0");
    assert_eq!(r.available_at(2_000), 2, "可用数应少一个");
}

#[test]
fn rotator_all_cooling_reports_earliest_recovery() {
    let r = KeyRotator::new(["k0", "k1"], 60_000);
    r.mark_exhausted_at(0, 10_000); // 到 70_000
    r.mark_exhausted_at(1, 10_000);
    let err = r.acquire_at(20_000).unwrap_err();
    match err {
        RotatorError::AllCooling { retry_after_ms } => {
            assert_eq!(retry_after_ms, 50_000, "应报最早恢复的那一个的剩余时间");
        }
        other => panic!("应为 AllCooling，实际 {other:?}"),
    }
    // 文案要能直接给人看
    let msg = RotatorError::AllCooling {
        retry_after_ms: 50_000,
    }
    .to_string();
    assert!(msg.contains("冷却"), "{msg}");
    assert!(msg.contains("50"), "应带上秒数: {msg}");
}

#[test]
fn rotator_recovers_after_cooldown_expires() {
    let r = KeyRotator::new(["k0"], 60_000);
    r.mark_exhausted_at(0, 1_000); // 冷却到 61_000
    assert!(r.acquire_at(1_000).is_err(), "刚撞墙就该不可用");
    assert!(r.acquire_at(60_999).is_err(), "差 1ms 仍不可用");
    assert_eq!(
        r.acquire_at(61_000).unwrap().key,
        "k0",
        "到期即恢复（边界是 <=）"
    );
}

#[test]
fn rotator_drops_blank_keys() {
    // 配置文件里 `keys = ["", "  ", "sk-x"]` 很常见（删了明文留了引号）
    let r = KeyRotator::new(["", "  ", "sk-x"], 60_000);
    assert_eq!(r.len(), 1, "空串不该占一个轮换位");
    assert_eq!(r.acquire_at(0).unwrap().key, "sk-x");
}

#[test]
fn rotator_empty_reports_no_keys() {
    let r = KeyRotator::new(Vec::<String>::new(), 60_000);
    assert!(r.is_empty());
    assert_eq!(r.acquire_at(0).unwrap_err(), RotatorError::NoKeys);
    assert!(RotatorError::NoKeys.to_string().contains("key"));
}

#[test]
fn rotator_cooldown_left_is_clamped_at_zero() {
    let r = KeyRotator::new(["k0"], 1_000);
    r.mark_exhausted_at(0, 0); // 冷却到 1000
    assert_eq!(r.cooldown_left_at(0, 0), 1_000);
    assert_eq!(r.cooldown_left_at(0, 500), 500);
    assert_eq!(r.cooldown_left_at(0, 9_999), 0, "过期后不该是负数");
}

#[test]
fn rotator_debug_never_leaks_keys() {
    let r = KeyRotator::new(["tvly-SECRET-ONE", "tvly-SECRET-TWO"], 60_000);
    let dbg = format!("{r:?}");
    assert!(!dbg.contains("SECRET"), "Debug 输出泄漏了 key: {dbg}");
    assert!(dbg.contains("2 个"), "应报数量: {dbg}");
}

#[test]
fn rotator_mark_out_of_range_is_ignored() {
    let r = KeyRotator::new(["k0"], 60_000);
    r.mark_exhausted_at(9, 0); // 不该 panic
    assert_eq!(r.acquire_at(0).unwrap().key, "k0");
}

// ---------------------------------------------------------------------------
// 9~14：后端枚举与配置解析
// ---------------------------------------------------------------------------

#[test]
fn provider_parse_accepts_known_names() {
    for (raw, want) in [
        ("tavily", SearchProvider::Tavily),
        ("Brave", SearchProvider::Brave),
        (" exa ", SearchProvider::Exa),
        ("bocha", SearchProvider::Bocha),
        ("bochaai", SearchProvider::Bocha),
    ] {
        assert_eq!(SearchProvider::parse(raw), Some(want), "输入 {raw:?}");
    }
    assert_eq!(SearchProvider::parse("google"), None);
    assert_eq!(SearchProvider::parse(""), None);
}

#[test]
fn provider_id_label_and_base_url_are_stable() {
    for p in SearchProvider::all() {
        assert_eq!(SearchProvider::parse(p.id()), Some(p), "id 应可回环");
        assert!(!p.label().is_empty());
        assert!(p.default_base_url().starts_with("https://"));
        assert!(!p.default_base_url().ends_with('/'), "端点不该带尾斜杠");
    }
    // 四家的默认端点互不相同（抄错会导致 key 发到别人家）
    let bases: std::collections::HashSet<&str> = SearchProvider::all()
        .iter()
        .map(|p| p.default_base_url())
        .collect();
    assert_eq!(bases.len(), 4);
}

#[test]
fn resolved_providers_skips_unknown_names() {
    let cfg = WebSearchConfig {
        providers: vec!["tavily".into(), "yandex".into(), "exa".into()],
        ..Default::default()
    };
    assert_eq!(
        cfg.resolved_providers(),
        vec![SearchProvider::Tavily, SearchProvider::Exa],
        "认不出的名字应跳过而不是整体失败"
    );
}

#[test]
fn provider_config_is_ready_ignores_blank_keys() {
    assert!(!ProviderConfig::default().is_ready());
    assert!(!ProviderConfig::with_keys(["", "  "]).is_ready());
    assert!(ProviderConfig::with_keys(["", "sk-1"]).is_ready());
}

#[test]
fn is_configured_requires_at_least_one_ready_provider() {
    let empty = WebSearchConfig::default();
    assert!(!empty.is_configured(), "空配置 = 未启用");

    let mut only_keys_missing = WebSearchConfig {
        providers: vec!["tavily".into()],
        ..Default::default()
    };
    assert!(!only_keys_missing.is_configured(), "列了后端但没 key 仍算未启用");

    only_keys_missing.tavily = ProviderConfig::with_keys(["k"]);
    assert!(only_keys_missing.is_configured());
}

#[test]
fn endpoint_override_trims_trailing_slash() {
    let pc = ProviderConfig::with_keys(["k"]).with_base_url("http://127.0.0.1:9/");
    assert_eq!(pc.endpoint(SearchProvider::Tavily), "http://127.0.0.1:9");
    let dflt = ProviderConfig::default();
    assert_eq!(
        dflt.endpoint(SearchProvider::Exa),
        SearchProvider::Exa.default_base_url()
    );
}

// ---------------------------------------------------------------------------
// 15~22：响应解析（纯函数，无 HTTP）
// ---------------------------------------------------------------------------

#[test]
fn parse_tavily_shape() {
    let v: Value = serde_json::from_str(&tavily_ok(2)).unwrap();
    let hits = parse_hits(SearchProvider::Tavily, &v);
    assert_eq!(hits.len(), 2);
    assert_eq!(hits[0].title, "Tavily 结果 1");
    assert_eq!(hits[0].url, "https://example.com/t1");
    assert_eq!(hits[0].snippet, "第 1 条的摘要内容");
    assert_eq!(hits[0].published.as_deref(), Some("2026-01-02"));
}

#[test]
fn parse_bocha_shape() {
    let v = json!({
        "data": { "webPages": { "value": [
            {
                "name": "博查结果",
                "url": "https://example.cn/a",
                "snippet": "博查摘要",
                "datePublished": "2026-02-03"
            }
        ]}}
    });
    let hits = parse_hits(SearchProvider::Bocha, &v);
    assert_eq!(hits.len(), 1);
    assert_eq!(hits[0].title, "博查结果");
    assert_eq!(hits[0].snippet, "博查摘要");
    assert_eq!(hits[0].published.as_deref(), Some("2026-02-03"));
}

#[test]
fn parse_brave_shape() {
    let v = json!({
        "web": { "results": [
            { "title": "Brave 结果", "url": "https://example.org/b", "description": "Brave 摘要" }
        ]}
    });
    let hits = parse_hits(SearchProvider::Brave, &v);
    assert_eq!(hits.len(), 1);
    assert_eq!(hits[0].title, "Brave 结果");
    assert_eq!(hits[0].snippet, "Brave 摘要");
    assert_eq!(hits[0].published, None);
}

#[test]
fn parse_exa_prefers_text_then_highlights() {
    let with_text = json!({
        "results": [
            { "title": "Exa A", "url": "https://exa.ai/a", "text": "正文片段" }
        ]
    });
    assert_eq!(
        parse_hits(SearchProvider::Exa, &with_text)[0].snippet,
        "正文片段"
    );

    // 没有 text 时退到 highlights[0]
    let with_highlights = json!({
        "results": [
            { "title": "Exa B", "url": "https://exa.ai/b", "highlights": ["", "高亮片段"] }
        ]
    });
    assert_eq!(
        parse_hits(SearchProvider::Exa, &with_highlights)[0].snippet,
        "高亮片段",
        "应跳过空的高亮"
    );
}

#[test]
fn parse_empty_results_is_ok_not_error() {
    for (p, body) in [
        (SearchProvider::Tavily, json!({"results": []})),
        (SearchProvider::Bocha, json!({"data": {"webPages": {"value": []}}})),
        (SearchProvider::Brave, json!({"web": {"results": []}})),
        (SearchProvider::Exa, json!({"results": []})),
    ] {
        let hits = parse_hits(p, &body);
        assert!(hits.is_empty(), "{p:?} 空结果应解析成空列表而不是 panic");
    }
}

#[test]
fn parse_malformed_response_never_panics() {
    // 少整层 / 类型全错 / 空对象 / 数组当对象
    let bad = [
        json!({}),
        json!({"results": "不是数组"}),
        json!({"results": [null, 1, "x"]}),
        json!({"data": null}),
        json!({"web": {"results": [{"no_url": true}]}}),
        json!([]),
        json!(null),
        json!("字符串"),
    ];
    for p in SearchProvider::all() {
        for b in &bad {
            // 只要不 panic 就算通过；结果是空列表是合法行为
            let hits = parse_hits(p, b);
            assert!(hits.len() <= 10, "{p:?} 解析出异常条数");
        }
    }
}

#[test]
fn parse_skips_rows_without_url() {
    let v = json!({"results": [
        { "title": "没有链接", "content": "x" },
        { "title": "有链接", "url": "https://ok.example/1", "content": "y" }
    ]});
    let hits = parse_hits(SearchProvider::Tavily, &v);
    assert_eq!(hits.len(), 1, "没有 url 的行无法被 fetch_url 跟进，应丢弃");
    assert_eq!(hits[0].url, "https://ok.example/1");
}

#[test]
fn parse_non_string_fields_are_treated_as_absent() {
    let v = json!({"results": [
        { "title": 123, "url": "https://x.example/1", "content": {"weird": true} }
    ]});
    let hits = parse_hits(SearchProvider::Tavily, &v);
    assert_eq!(hits.len(), 1);
    assert_eq!(hits[0].title, "", "非字符串标题当空");
    assert_eq!(hits[0].snippet, "", "非字符串摘要当空");
}

// ---------------------------------------------------------------------------
// 23~30：真实 HTTP（桩服务）
// ---------------------------------------------------------------------------

#[tokio::test]
async fn search_happy_path_returns_hits() {
    let srv = MockServer::start(vec![Reply::json(tavily_ok(2))]).await;
    let client = WebSearchClient::new(cfg_one(SearchProvider::Tavily, &srv.base, &["tvly-1"]));

    let r = client.search("rust 异步", 2).await.expect("应成功");
    assert_eq!(r.provider, "tavily");
    assert_eq!(r.fallbacks, 0, "首选就通，降级次数应为 0");
    assert_eq!(r.hits.len(), 2);
    assert_eq!(r.hits[1].url, "https://example.com/t2");
}

#[tokio::test]
async fn search_sends_query_and_count() {
    let srv = MockServer::start(vec![Reply::json(tavily_ok(3))]).await;
    let client = WebSearchClient::new(cfg_one(SearchProvider::Tavily, &srv.base, &["tvly-1"]));

    client.search("关键词", 3).await.unwrap();
    let req = srv.request(0);
    assert!(
        req.path().contains("/search"),
        "Tavily 应打 /search: {}",
        req.request_line()
    );
    let body = req.body_json();
    assert_eq!(body["query"], "关键词");
    assert_eq!(body["max_results"], 3, "count 必须原样传给上游");
}

#[tokio::test]
async fn search_clamps_count_to_max() {
    let srv = MockServer::start(vec![Reply::json(tavily_ok(10))]).await;
    let client = WebSearchClient::new(cfg_one(SearchProvider::Tavily, &srv.base, &["tvly-1"]));

    client.search("q", 100).await.unwrap();
    assert_eq!(
        srv.request(0).body_json()["max_results"],
        MAX_COUNT,
        "超过上限应钳到 {MAX_COUNT}"
    );
}

#[tokio::test]
async fn search_respects_provider_max_results() {
    let srv = MockServer::start(vec![Reply::json(tavily_ok(2))]).await;
    let mut cfg = cfg_one(SearchProvider::Tavily, &srv.base, &["tvly-1"]);
    cfg.tavily.max_results = 2; // 运维侧额度约束

    let client = WebSearchClient::new(cfg);
    client.search("q", 8).await.unwrap();
    assert_eq!(
        srv.request(0).body_json()["max_results"],
        2,
        "模型要 8 条但后端只允许 2 条，应取 2 而不是报错"
    );
}

#[tokio::test]
async fn search_falls_back_to_second_provider() {
    // 第一次 tavily 500（后端级故障）→ 第二次 brave 成功
    let srv = MockServer::start(vec![
        Reply::status_json(500, r#"{"error":"upstream down"}"#),
        Reply::json(
            json!({"web": {"results": [
                {"title": "Brave 兜底", "url": "https://b.example/1", "description": "兜底摘要"}
            ]}})
            .to_string(),
        ),
    ])
    .await;

    let client = WebSearchClient::new(cfg_two(&srv.base, &["t"], &["b"]));
    let r = client.search("q", 1).await.expect("次选应成功");

    assert_eq!(r.provider, "brave", "应落到第二家");
    assert_eq!(r.fallbacks, 1, "失败一次后成功 = 1 次降级");
    assert_eq!(r.hits[0].title, "Brave 兜底");
    assert_eq!(srv.count(), 2, "两家各打一次");
}

#[tokio::test]
async fn search_rotates_key_when_first_key_fails() {
    // key1 401 → key2 成功（同一家）
    let srv = MockServer::start(vec![
        Reply::status_json(401, r#"{"error":"invalid api key"}"#),
        Reply::json(tavily_ok(1)),
    ])
    .await;

    let client = WebSearchClient::new(cfg_one(SearchProvider::Tavily, &srv.base, &["bad", "good"]));
    let r = client.search("q", 1).await.expect("第二个 key 应成功");

    assert_eq!(r.provider, "tavily");
    assert_eq!(r.fallbacks, 1, "一次 key 级失败 = 一次降级");
    assert_eq!(srv.count(), 2, "应换 key 重试");
    // 两个请求带的是不同的 key（证明真的轮换了）
    let k1 = srv.request(0).header("authorization").unwrap();
    let k2 = srv.request(1).header("authorization").unwrap();
    assert_ne!(k1, k2, "应换用另一个 key: {k1} vs {k2}");
    assert!(k2.contains("good"), "第二个请求应带第二个 key");
}

#[tokio::test]
async fn search_all_fail_lists_every_provider_reason() {
    // tavily: 401（key 级，两个 key 都 401）→ brave: 429
    let srv = MockServer::start(vec![
        Reply::status_json(401, r#"{"error":"bad key"}"#),
        Reply::status_json(401, r#"{"error":"bad key"}"#),
        Reply::status_json(429, r#"{"error":"rate limited"}"#),
    ])
    .await;

    let client = WebSearchClient::new(cfg_two(&srv.base, &["k1", "k2"], &["b1"]));
    let err = client.search("q", 3).await.expect_err("应全失败");
    let msg = err.to_string();

    assert!(msg.contains("所有搜索后端都失败"), "{msg}");
    assert!(msg.contains("tavily"), "应列出 tavily: {msg}");
    assert!(msg.contains("brave"), "应列出 brave: {msg}");
    assert!(msg.contains("401"), "应带状态码: {msg}");
    assert!(msg.contains("429"), "应带状态码: {msg}");
    assert!(msg.contains("试了 2 个 key"), "同家多 key 应标次数: {msg}");
    // 不能只说「搜索失败」
    assert!(msg.lines().count() >= 3, "应逐家一行: {msg}");
}

#[tokio::test]
async fn search_skips_cooled_key_in_next_call() {
    // 第 1 次调用：key0 401 → key1 成功；第 2 次调用应直接从 key1 开始
    let srv = MockServer::start(vec![
        Reply::status_json(401, r#"{"error":"bad"}"#),
        Reply::json(tavily_ok(1)),
        Reply::json(tavily_ok(1)),
    ])
    .await;

    let client = WebSearchClient::new(cfg_one(SearchProvider::Tavily, &srv.base, &["bad", "good"]));
    client.search("q", 1).await.unwrap();
    client.search("q", 1).await.unwrap();

    // 第 3 个请求（第 2 次调用的第一次尝试）不该再用 bad
    let third = srv.request(2).header("authorization").unwrap();
    assert!(third.contains("good"), "撞墙的 key 应被排到后面: {third}");
}

#[tokio::test]
async fn search_timeout_is_reported_as_timeout() {
    let srv = MockServer::start(vec![Reply::hang()]).await;
    let mut cfg = cfg_one(SearchProvider::Tavily, &srv.base, &["k"]);
    cfg.timeout_seconds = 1;

    let client = WebSearchClient::new(cfg);
    let err = client.search("q", 1).await.expect_err("应超时");
    let msg = err.to_string();
    assert!(msg.contains("超时"), "错误应说明是超时: {msg}");
}

#[tokio::test]
async fn search_lists_unconfigured_providers() {
    // 声明了两家，只配了 tavily 的 key；tavily 也失败
    let srv = MockServer::start(vec![Reply::status_json(500, "{}")]).await;
    let mut cfg = WebSearchConfig {
        providers: vec!["tavily".into(), "exa".into()],
        timeout_seconds: 5,
        ..Default::default()
    };
    cfg.tavily = ProviderConfig::with_keys(["k"]).with_base_url(&srv.base);

    let client = WebSearchClient::new(cfg);
    assert_eq!(client.ready_count(), 1, "只有一家真的能用");
    let err = client.search("q", 1).await.expect_err("应失败");
    assert!(
        err.to_string().contains("exa: 未配置 key"),
        "应说明哪家缺 key: {}",
        err
    );
}

#[tokio::test]
async fn search_with_no_backends_fails_with_clear_text() {
    let client = WebSearchClient::new(WebSearchConfig::default());
    assert!(!client.is_configured());
    let err = client.search("q", 1).await.expect_err("应失败");
    assert!(
        err.to_string().contains("providers"),
        "空配置应提示改哪里: {}",
        err
    );
}

#[tokio::test]
async fn search_brave_uses_header_and_query_string() {
    let srv = MockServer::start(vec![Reply::json(
        json!({"web": {"results": [{"title":"t","url":"https://x/1","description":"d"}]}}).to_string(),
    )])
    .await;
    let client = WebSearchClient::new(cfg_one(SearchProvider::Brave, &srv.base, &["brave-key"]));

    client.search("中文 查询", 4).await.unwrap();
    let req = srv.request(0);
    assert!(req.request_line().starts_with("GET "), "Brave 是 GET: {}", req.request_line());
    assert_eq!(
        req.header("x-subscription-token").as_deref(),
        Some("brave-key"),
        "Brave 用 X-Subscription-Token 而不是 Authorization"
    );
    let path = req.path();
    assert!(path.contains("count=4"), "count 应在 query string: {path}");
    assert!(path.contains("/res/v1/web/search"), "{path}");
}

// ---------------------------------------------------------------------------
// 31~38：工具定义与 handler
// ---------------------------------------------------------------------------

#[test]
fn web_search_spec_is_discoverable() {
    // 工具定义本身可被取出，且能注册进注册表后被 get 回来
    let spec = ToolRegistry::web_search_spec();
    assert_eq!(spec.name, TOOL_NAME);
    assert_eq!(spec.kind, ToolKind::Internal, "搜索是决策部能力，不该走执行部");
    assert!(spec.params.iter().any(|p| p.name == "query" && p.required));
    assert!(
        spec.params.iter().any(|p| p.name == "count" && !p.required),
        "count 应是可选参数"
    );

    let r = ToolRegistry::new();
    r.register(spec);
    assert!(r.get(TOOL_NAME).is_some(), "注册后应能被找到");
    assert!(r.render_for_prompt().contains("web_search"));
}

#[test]
fn web_search_description_carries_model_instructions() {
    let spec = ToolRegistry::web_search_spec();
    // 这几句是给**模型**的指令，决定它什么时候调用；删了工具就退化成摆设。
    assert!(
        spec.description.contains("不要凭记忆回答"),
        "缺少「不要凭记忆回答」这条关键指令: {}",
        spec.description
    );
    assert!(spec.description.contains("搜索"), "{}", spec.description);
    // 参数说明也要能指导模型
    let count = spec.params.iter().find(|p| p.name == "count").unwrap();
    assert!(count.description.contains('5'), "应说明默认值: {}", count.description);
    assert!(count.description.contains("10"), "应说明上限: {}", count.description);
}

#[tokio::test]
async fn handler_rejects_empty_query_without_any_request() {
    let srv = MockServer::start(vec![Reply::json(tavily_ok(1))]).await;
    let client = Arc::new(WebSearchClient::new(cfg_one(
        SearchProvider::Tavily,
        &srv.base,
        &["k"],
    )));
    let h = WebSearchToolHandler::new(client);

    for q in ["", "   ", "\n\t"] {
        let msg = failed_of(h.handle(&call_with(&[("query", q)])).await);
        assert!(msg.contains("query"), "应指出是哪个参数: {msg}");
        assert!(msg.contains("空串"), "{msg}");
    }
    assert_eq!(srv.count(), 0, "本地校验失败不该发出任何请求（省配额）");
}

#[tokio::test]
async fn handler_rejects_missing_query_param() {
    let srv = MockServer::start(vec![Reply::json(tavily_ok(1))]).await;
    let client = Arc::new(WebSearchClient::new(cfg_one(
        SearchProvider::Tavily,
        &srv.base,
        &["k"],
    )));
    let h = WebSearchToolHandler::new(client);
    let msg = failed_of(h.handle(&call_with(&[])).await);
    assert!(msg.contains(TOOL_NAME) && msg.contains("query"), "{msg}");
    assert_eq!(srv.count(), 0);
}

#[tokio::test]
async fn handler_rejects_non_integer_count() {
    let srv = MockServer::start(vec![Reply::json(tavily_ok(1))]).await;
    let client = Arc::new(WebSearchClient::new(cfg_one(
        SearchProvider::Tavily,
        &srv.base,
        &["k"],
    )));
    let h = WebSearchToolHandler::new(client);
    let msg = failed_of(
        h.handle(&call_with(&[("query", "q"), ("count", "很多")]))
            .await,
    );
    assert!(msg.contains("count"), "{msg}");
    assert!(msg.contains("不是整数"), "{msg}");
    assert_eq!(srv.count(), 0, "参数错不该发请求");
}

#[tokio::test]
async fn handler_renders_hits_for_model() {
    let srv = MockServer::start(vec![Reply::json(tavily_ok(2))]).await;
    let client = Arc::new(WebSearchClient::new(cfg_one(
        SearchProvider::Tavily,
        &srv.base,
        &["k"],
    )));
    let h = WebSearchToolHandler::new(client);

    let text = text_of(
        h.handle(&call_with(&[("query", "rust"), ("count", "2")]))
            .await,
    );
    assert!(text.contains("命中 2 条"), "{text}");
    assert!(text.contains("tavily"), "应标出用了哪家: {text}");
    assert!(text.contains("https://example.com/t1"), "应含链接（模型要能跟进）: {text}");
    assert!(text.contains("摘要"), "应含摘要: {text}");
}

#[tokio::test]
async fn handler_reports_all_failures_as_failed_outcome() {
    let srv = MockServer::start(vec![
        Reply::status_json(401, "{}"),
        Reply::status_json(429, "{}"),
    ])
    .await;
    let client = Arc::new(WebSearchClient::new(cfg_two(&srv.base, &["a"], &["b"])));
    let h = WebSearchToolHandler::new(client);

    let msg = failed_of(h.handle(&call_with(&[("query", "q")])).await);
    assert!(msg.contains("tavily") && msg.contains("brave"), "{msg}");
}

#[tokio::test]
async fn handler_delegates_unknown_tool_name() {
    let srv = MockServer::start(vec![Reply::json(tavily_ok(1))]).await;
    let client = Arc::new(WebSearchClient::new(cfg_one(
        SearchProvider::Tavily,
        &srv.base,
        &["k"],
    )));
    let h = WebSearchToolHandler::new(client);
    let out = h
        .handle(&ToolCall {
            tool: "fetch_url".to_string(),
            args: Default::default(),
        })
        .await;
    assert_eq!(out, ToolOutcome::Delegate, "不认识的名字应退回执行部");
}

#[test]
fn handler_declares_exactly_one_name() {
    let srv_client = Arc::new(WebSearchClient::new(WebSearchConfig::default()));
    let h = WebSearchToolHandler::new(srv_client);
    assert_eq!(h.handles(), &[TOOL_NAME]);
    // Debug 不该带 key
    let dbg = format!("{h:?}");
    assert!(dbg.contains("WebSearchToolHandler"));
}

// ---------------------------------------------------------------------------
// 39~41：失败分类与脱敏
// ---------------------------------------------------------------------------

#[test]
fn classify_status_separates_key_faults_from_backend_faults() {
    // key 级：换 key 有意义
    for s in [401u16, 402, 403, 429, 432] {
        let (_, key_fault) = classify_status(s);
        assert!(key_fault, "{s} 应归为 key 级故障（换 key 有用）");
    }
    // 后端级：换 key 没用
    for s in [400u16, 404, 422, 500, 502, 503] {
        let (_, key_fault) = classify_status(s);
        assert!(!key_fault, "{s} 不该触发换 key");
    }
    assert_eq!(classify_status(401).0, "key 无效");
    assert_eq!(classify_status(429).0, "限流或额度用尽");
}

#[test]
fn scrub_removes_key_values_from_urls() {
    let s = "error at https://x/search?key=SECRET123&q=hi token=ABC";
    let out = scrub(s);
    assert!(!out.contains("SECRET123"), "{out}");
    assert!(!out.contains("ABC"), "{out}");
    assert!(out.contains("***"), "{out}");
    // 不相关的文字要保留，否则日志失去诊断价值
    assert!(out.contains("https://x/search"));
    assert!(out.contains("q=hi"));
}

#[test]
fn trim_snippet_caps_by_chars_not_bytes() {
    let long = "中".repeat(500);
    let out = trim_snippet(&long, MAX_SNIPPET_CHARS);
    assert_eq!(
        out.chars().count(),
        MAX_SNIPPET_CHARS + 1,
        "应按字符截断并带省略号（按字节切会切出半个字）"
    );
    assert!(out.ends_with('…'));
    // 换行与多余空白压成单空格（一条命中占一行）
    assert_eq!(trim_snippet("a\n\n  b\tc", 100), "a b c");
}

//! 语音层的端到端测试：起一个真的 HTTP 服务，让 `AudioClient` 真发请求。
//!
//! 为什么不用「把 reqwest 换掉的 mock」：
//!
//! 1. 本层最大的风险在**线上字节**——multipart 的 `\r\n` 少一个、
//!    `Content-Length` 和实际 body 不一致、TTS 把二进制当 JSON 解析。
//!    这些东西只有让真实的 HTTP 栈跑一遍才会暴露。
//! 2. `crates/jarvis-brain/src/orchestrator.rs` 里已经验证过这种做法可行
//!    （手写最小 HTTP/1.1 桩），这里沿用同一套路数，不引 wiremock。
//!
//! 桩服务只做三件事：读完整个请求（含 body，凭 `Content-Length`）、
//! 把请求字节交给断言、写一条预设响应。`Connection: close` 让 reqwest
//! 不必处理 keep-alive 状态机。

use std::sync::{Arc, Mutex};

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

/// 一条被桩服务收到的请求。
#[derive(Debug, Clone, Default)]
pub struct Captured {
    /// 请求行 + 全部 header。
    pub head: String,
    /// 请求体（已按 `Content-Length` 完整读取）。
    pub body: Vec<u8>,
}

impl Captured {
    /// header 里某个键的值（大小写不敏感）。
    pub fn header(&self, name: &str) -> Option<String> {
        let lower = name.to_ascii_lowercase();
        self.head
            .lines()
            .skip(1) // 跳过请求行
            .find_map(|line| {
                let (k, v) = line.split_once(':')?;
                if k.trim().to_ascii_lowercase() == lower {
                    Some(v.trim().to_string())
                } else {
                    None
                }
            })
    }

    /// 请求行里的路径。
    pub fn path(&self) -> String {
        self.head
            .lines()
            .next()
            .and_then(|l| l.split_whitespace().nth(1))
            .unwrap_or("")
            .to_string()
    }

    /// body 按字符串看（multipart 断言用）。
    pub fn body_lossy(&self) -> String {
        String::from_utf8_lossy(&self.body).to_string()
    }
}

/// 桩服务的响应模板。
#[derive(Debug, Clone)]
pub struct Reply {
    /// HTTP 状态码。
    pub status: u16,
    /// `Content-Type`。空串表示不发这个 header。
    pub content_type: String,
    /// body。
    pub body: Vec<u8>,
}

impl Reply {
    /// 200 + JSON。
    pub fn json(body: impl Into<String>) -> Self {
        Self {
            status: 200,
            content_type: "application/json".to_string(),
            body: body.into().into_bytes(),
        }
    }

    /// 200 + 纯文本。
    pub fn text(body: impl Into<String>) -> Self {
        Self {
            status: 200,
            content_type: "text/plain; charset=utf-8".to_string(),
            body: body.into().into_bytes(),
        }
    }

    /// 200 + 二进制音频。
    pub fn audio(content_type: &str, body: Vec<u8>) -> Self {
        Self {
            status: 200,
            content_type: content_type.to_string(),
            body,
        }
    }

    /// 非 2xx，body 当 JSON 错误体。
    pub fn status_json(status: u16, body: impl Into<String>) -> Self {
        Self {
            status,
            content_type: "application/json".to_string(),
            body: body.into().into_bytes(),
        }
    }
}

/// 一个单次响应桩服务。
pub struct MockServer {
    /// `http://127.0.0.1:<port>`。
    pub base: String,
    captured: Arc<Mutex<Vec<Captured>>>,
}

impl MockServer {
    /// 起服务，返回句柄；服务在后台常驻直到进程结束（每个测试一个端口，互不干扰）。
    pub async fn start(reply: Reply) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("绑定回环端口");
        let addr = listener.local_addr().expect("取本地地址");
        let captured = Arc::new(Mutex::new(Vec::new()));
        let store = captured.clone();

        tokio::spawn(async move {
            loop {
                let Ok((mut sock, _)) = listener.accept().await else {
                    return;
                };
                let reply = reply.clone();
                let store = store.clone();

                tokio::spawn(async move {
                    // 先把 header 读到空行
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
                            return; // 防御：header 不该这么大
                        }
                    };

                    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
                    let mut body: Vec<u8> = buf[head_end + 4..].to_vec();

                    // 按 Content-Length 把 body 读全（multipart 一次读不完）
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

                    let ct_line = if reply.content_type.is_empty() {
                        String::new()
                    } else {
                        format!("Content-Type: {}\r\n", reply.content_type)
                    };
                    let head_txt = format!(
                        "HTTP/1.1 {} {}\r\n{}\
                         Content-Length: {}\r\nConnection: close\r\n\r\n",
                        reply.status,
                        status_text(reply.status),
                        ct_line,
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

    /// 收到的第 `idx` 个请求（0 起）。
    pub fn request(&self, idx: usize) -> Captured {
        self.captured
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .get(idx)
            .cloned()
            .unwrap_or_else(|| panic!("第 {idx} 个请求没收到"))
    }

    /// 收到几个请求。
    pub fn count(&self) -> usize {
        self.captured.lock().unwrap_or_else(|e| e.into_inner()).len()
    }
}

fn status_text(code: u16) -> &'static str {
    match code {
        200 => "OK",
        400 => "Bad Request",
        401 => "Unauthorized",
        413 => "Payload Too Large",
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

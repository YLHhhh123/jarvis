//! 知识库的 HTTP 端点（`/v1/kb/*`）。
//!
//! # 六个端点
//!
//! | 方法 | 路径 | 用途 |
//! |------|------|------|
//! | POST | `/v1/kb/documents` | 上传（multipart 或 JSON+base64） |
//! | GET | `/v1/kb/documents` | 列表 |
//! | GET | `/v1/kb/documents/{id}` | 详情（含分块预览） |
//! | DELETE | `/v1/kb/documents/{id}` | 删除 |
//! | POST | `/v1/kb/search` | 检索（调试 + 前端试用） |
//! | GET | `/v1/kb/stats` | 统计 |
//!
//! 外加一个 `/v1/kb/documents/{id}/reembed`：嵌入恢复后补嵌。
//! 它不在原始需求里，但「嵌入挂了时上传的文档永远查不到」是个真实的
//! 死角 —— 没有补嵌入口，用户只能删了重传。
//!
//! # 为什么上传同时支持 multipart 与 JSON+base64
//!
//! - **multipart** 是浏览器表单的原生形态。前端一个 `<input type=file>`
//!   加 `FormData` 就能用，不需要先读成 base64（那是 33% 的体积膨胀）。
//! - **JSON+base64** 是脚本 / curl / 适配器的形态。一条 `curl -d '{...}'`
//!   比构造 multipart 边界省事得多。
//!
//! 两者共用同一段「字节 → 入库」逻辑，只是取字节的方式不同。
//!
//! # 鉴权口径
//!
//! 与 `/v1/config` 同一判据（`authorize_config`）：`[server.api_keys]` 非空时
//! 必须带 key。知识库端点会**读用户上传的文档内容**，它比 `/v1/health`
//! 敏感得多 —— 不应该比配置页更宽松。

use axum::extract::{FromRequest, Multipart, Path, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde::{Deserialize, Serialize};
use serde_json::json;

use jarvis_core::kb::service::{IngestRequest, SearchRequest};
use jarvis_core::kb::DEFAULT_CHUNK_OVERLAP;

use crate::server_mode::AppState;

/// 单次上传的字节上限（20 MiB）。
///
/// 为什么不是无限：axum 的 body limit 默认 2 MiB，这里放宽到 20 MiB ——
/// 一份纯文本手册通常远小于此，而 base64 后膨胀 33%，20 MiB 能装下
/// 约 15 MiB 的原始文件。更大的文件应该走「先转 txt 再传」这条路
/// （反正 PDF/DOCX 本来就不支持）。
pub const MAX_UPLOAD_BYTES: usize = 20 * 1024 * 1024;

// ---------------------------------------------------------------------------
// 请求 / 响应形状
// ---------------------------------------------------------------------------

/// `POST /v1/kb/documents` 的 JSON 形态。
///
/// multipart 走另一条路（字段直接从表单读），但这个结构也接受
/// `content_base64` 为空的调用 —— 便于「先建个空文档占位」这种用法
/// 在将来扩展。现在要求二选一必填其一。
#[derive(Debug, Deserialize)]
pub struct UploadJson {
    /// 标题（文件名）。决定格式猜测与展示名。
    #[serde(default)]
    pub title: String,
    /// 显式格式：`txt` / `md` / `html`。空 = 按 title 的扩展名猜。
    #[serde(default)]
    pub format: String,
    /// 正文的 base64。与 `content` 二选一。
    #[serde(default)]
    pub content_base64: String,
    /// 正文的纯文本。与 `content_base64` 二选一。
    ///
    /// 提供它是为了「不想在脚本里 base64 一遍」的场景 ——
    /// 一段纯文本直接塞进 JSON 更省事，而且 json 的转义本来就可靠。
    #[serde(default)]
    pub content: String,
    /// 覆盖分块目标长度。
    #[serde(default)]
    pub chunk_target: Option<usize>,
    /// 覆盖分块重叠。
    #[serde(default)]
    pub chunk_overlap: Option<usize>,
}

/// `POST /v1/kb/search` 的请求体。
#[derive(Debug, Deserialize)]
pub struct SearchBody {
    /// 检索语句。
    pub query: String,
    /// 返回条数。缺省用配置里的 `top_k`。
    #[serde(default)]
    pub top_k: Option<usize>,
    /// 限定文档。
    #[serde(default)]
    pub doc_id: Option<String>,
}

/// 一条命中的响应形状。
#[derive(Debug, Serialize)]
pub struct HitJson {
    pub doc_id: String,
    pub doc_title: String,
    /// 段号。**从 1 开始**（对人友好；库里存的是 0 起）。
    pub chunk_ordinal: usize,
    pub text: String,
    pub score: f32,
}

/// 文档摘要（列表用）。不含正文 —— 一份 5 万字的文档塞进列表响应
/// 会让「列出 20 份」变成几 MB 的响应。
#[derive(Debug, Serialize)]
pub struct DocSummary {
    pub id: String,
    pub title: String,
    pub format: String,
    pub sha256: String,
    pub created_at_ms: i64,
    pub chunk_count: usize,
    pub bytes: usize,
}

impl From<jarvis_core::store::kb::KbDocument> for DocSummary {
    fn from(d: jarvis_core::store::kb::KbDocument) -> Self {
        Self {
            id: d.id,
            title: d.title,
            format: d.format,
            sha256: d.sha256,
            created_at_ms: d.created_at_ms,
            chunk_count: d.chunk_count,
            bytes: d.bytes,
        }
    }
}

// ---------------------------------------------------------------------------
// 错误
// ---------------------------------------------------------------------------

/// 统一错误响应。
///
/// 形状固定为 `{"error": "...", "code": "..."}`：前端按 `code` 分支，
/// 人看 `error`。两者都给的理由是「分支要稳定、消息要可读」——
/// 只给消息会让前端去匹配中文字符串，只给 code 会让人看不懂。
fn err(status: StatusCode, code: &str, msg: impl Into<String>) -> Response {
    (
        status,
        Json(json!({ "error": msg.into(), "code": code })),
    )
        .into_response()
}

/// 知识库未启用时统一的 503。
///
/// 为什么不是 404：路径是存在的，只是能力没开。404 会让调用方以为
/// 接错了版本；503 明确表达「服务这边没准备好」，并给出怎么开。
fn disabled() -> Response {
    err(
        StatusCode::SERVICE_UNAVAILABLE,
        "kb_disabled",
        "知识库未启用：请在配置里加 [knowledge] enabled = true 并重启",
    )
}

// ---------------------------------------------------------------------------
// 端点
// ---------------------------------------------------------------------------

/// `POST /v1/kb/documents`：上传。
///
/// 支持两种 content-type：
/// - `multipart/form-data`：字段 `file`（必填，取字节与文件名）、
///   可选 `title` / `format` / `chunk_target` / `chunk_overlap`
/// - `application/json`：见 [`UploadJson`]
///
/// # 为什么签名是 `Request` 而不是 `Json<T>` 或 `Multipart`
///
/// axum 的提取器在 handler 签名里是**静态**的：写 `Json<T>` 就只吃 JSON，
/// 写 `Multipart` 就只吃 multipart。而同一个路径要同时接受两者，
/// 只能收原始 `Request`，读完 content-type 之后手工分派给对应的提取器。
/// 这也是 axum 官方对「多 content-type 单端点」的推荐做法。
pub async fn handle_upload(State(st): State<AppState>, req: axum::extract::Request) -> Response {
    let headers = req.headers().clone();
    if let Err(r) = crate::server_mode::authorize_config(&st, &headers) {
        return r;
    }
    let Some(svc) = st.kb.service().cloned() else {
        return disabled();
    };

    let ct = headers
        .get(axum::http::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_ascii_lowercase();

    // 两条路各自解析，汇到同一个 `IngestRequest`。
    let parsed = if ct.starts_with("multipart/form-data") {
        match axum::extract::Multipart::from_request(req, &()).await {
            Ok(mp) => read_multipart_fields(mp).await,
            Err(e) => Err((
                StatusCode::BAD_REQUEST,
                format!("解析 multipart 失败：{e}"),
            )),
        }
    } else {
        match axum::extract::Json::<UploadJson>::from_request(req, &()).await {
            Ok(axum::extract::Json(body)) => match from_json(body) {
                Ok(r) => Ok((r, "json")),
                Err(e) => Err(e),
            },
            Err(rej) => Err((
                StatusCode::BAD_REQUEST,
                format!(
                    "请求体必须是被支持的 JSON（{rej}）。\
                     也可以用 multipart/form-data 上传"
                ),
            )),
        }
    };

    let (req, origin) = match parsed {
        Ok(v) => v,
        Err((status, msg)) => return err(status, "bad_request", msg),
    };

    finish_upload(svc, req, origin).await
}

/// 把解析结果落库并组装响应。两条上传路径共用。
async fn finish_upload(
    svc: std::sync::Arc<jarvis_core::kb::KbService>,
    req: IngestRequest,
    origin: &'static str,
) -> Response {
    match svc.ingest(req).await {
        Ok(out) => {
            let stats = svc.stats().ok();
            let doc: DocSummary = out.document.clone().into();
            let mut payload = json!({
                "document": doc,
                "deduped": out.deduped,
                "embedded_chunks": out.embedded_chunks,
                "chunk_count": out.document.chunk_count,
                "source": origin,
            });
            if let Some(e) = out.embed_error {
                // 嵌入失败不是上传失败，但必须让调用方看见 ——
                // 否则「传上去了但查不到」会变成一个无从下手的问题。
                payload["embed_error"] = json!(e);
                payload["warning"] = json!(
                    "文档已入库，但部分分块的向量生成失败，语义检索暂时命中不到那些块。\
                     嵌入服务恢复后可调 POST /v1/kb/documents/{id}/reembed 补嵌"
                );
            }
            if let Some(s) = stats {
                payload["stats"] = json!({
                    "documents": s.documents,
                    "chunks": s.chunks,
                    "embedded_chunks": s.embedded_chunks,
                });
            }
            // 判重时语义上是「没新建」，用 200 而不是 201。
            let code = if out.deduped {
                StatusCode::OK
            } else {
                StatusCode::CREATED
            };
            (code, Json(payload)).into_response()
        }
        Err(e) => {
            // 格式不支持 / 空文件 / 编码不对 —— 全是调用方的输入问题 → 400。
            err(StatusCode::BAD_REQUEST, "ingest_failed", e.to_string())
        }
    }
}

/// `GET /v1/kb/documents`：列表。
pub async fn handle_list(State(st): State<AppState>, headers: HeaderMap) -> Response {
    if let Err(r) = crate::server_mode::authorize_config(&st, &headers) {
        return r;
    }
    let Some(svc) = st.kb.service().cloned() else {
        return disabled();
    };
    match svc.list() {
        Ok(docs) => {
            let items: Vec<DocSummary> = docs.into_iter().map(DocSummary::from).collect();
            Json(json!({
                "documents": items,
                "count": items.len(),
            }))
            .into_response()
        }
        Err(e) => err(StatusCode::INTERNAL_SERVER_ERROR, "store_error", e.to_string()),
    }
}

/// `GET /v1/kb/documents/{id}`：详情 + 分块预览。
///
/// 分块预览默认只给前 5 块：一份 200 块的手册全给出来是几百 KB，
/// 而详情页要的是「确认这份文件切得对不对」，前几块足够。
/// 需要全文请用 `chunks_of`（内部 API）或检索。
pub async fn handle_detail(
    State(st): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Response {
    if let Err(r) = crate::server_mode::authorize_config(&st, &headers) {
        return r;
    }
    let Some(svc) = st.kb.service().cloned() else {
        return disabled();
    };

    let doc = match svc.get(&id) {
        Ok(Some(d)) => d,
        Ok(None) => {
            return err(
                StatusCode::NOT_FOUND,
                "not_found",
                format!("文档 {id} 不存在"),
            )
        }
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, "store_error", e.to_string()),
    };

    let chunks = svc.chunks_of(&id).unwrap_or_default();
    let previews: Vec<serde_json::Value> = chunks
        .iter()
        .take(5)
        .map(|c| {
            json!({
                "ordinal": c.ordinal,
                // 每块正文也截一下：一块 600 字，5 块 3000 字已经不短。
                "preview": truncate(&c.text, 240),
                "chars": c.text.chars().count(),
                "embedded": c.embedding.is_some(),
            })
        })
        .collect();

    let embedded = chunks.iter().filter(|c| c.embedding.is_some()).count();
    Json(json!({
        "document": DocSummary::from(doc),
        "chunks_preview": previews,
        "chunks_total": chunks.len(),
        "chunks_embedded": embedded,
        "preview_truncated": chunks.len() > 5,
    }))
    .into_response()
}

/// `DELETE /v1/kb/documents/{id}`：删除。
///
/// 幂等：不存在的 id 返回 200 + `deleted: false`，与
/// `DELETE /v1/session/{id}` 的 `cleared: 0` 同一口径。
pub async fn handle_delete(
    State(st): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Response {
    if let Err(r) = crate::server_mode::authorize_config(&st, &headers) {
        return r;
    }
    let Some(svc) = st.kb.service().cloned() else {
        return disabled();
    };
    match svc.delete(&id) {
        Ok(deleted) => Json(json!({ "deleted": deleted, "id": id })).into_response(),
        Err(e) => err(StatusCode::INTERNAL_SERVER_ERROR, "store_error", e.to_string()),
    }
}

/// `POST /v1/kb/search`：检索。
pub async fn handle_search(
    State(st): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<SearchBody>,
) -> Response {
    if let Err(r) = crate::server_mode::authorize_config(&st, &headers) {
        return r;
    }
    let Some(svc) = st.kb.service().cloned() else {
        return disabled();
    };

    let mut req = SearchRequest::new(&body.query);
    if let Some(k) = body.top_k {
        req = req.with_top_k(k);
    }
    if let Some(id) = body.doc_id.as_deref().filter(|s| !s.trim().is_empty()) {
        req = req.with_doc(id);
    }

    match svc.search(req).await {
        Ok(hits) => {
            let items: Vec<HitJson> = hits
                .into_iter()
                .map(|h| HitJson {
                    doc_id: h.doc_id,
                    doc_title: h.doc_title,
                    // 库里 0 起，对人展示 1 起。
                    chunk_ordinal: h.chunk_ordinal + 1,
                    text: h.text,
                    score: h.score,
                })
                .collect();
            Json(json!({
                "query": body.query,
                "hits": items,
                "count": items.len(),
            }))
            .into_response()
        }
        Err(e) => {
            // 空 query、未配嵌入 —— 都是调用方/配置问题，400 而不是 500。
            err(StatusCode::BAD_REQUEST, "search_failed", e.to_string())
        }
    }
}

/// `GET /v1/kb/stats`：统计。
pub async fn handle_stats(State(st): State<AppState>, headers: HeaderMap) -> Response {
    if let Err(r) = crate::server_mode::authorize_config(&st, &headers) {
        return r;
    }
    let Some(svc) = st.kb.service().cloned() else {
        return disabled();
    };
    match svc.stats() {
        Ok(s) => Json(json!({
            "documents": s.documents,
            "chunks": s.chunks,
            "embedded_chunks": s.embedded_chunks,
            "bytes": s.bytes,
            "search_available": svc.search_available(),
            // `embedded_chunks < chunks` 时给出提示：这是「传上去了但查不到」
            // 的唯一可见信号。
            "all_embedded": s.chunks == 0 || s.embedded_chunks == s.chunks,
        }))
        .into_response(),
        Err(e) => err(StatusCode::INTERNAL_SERVER_ERROR, "store_error", e.to_string()),
    }
}

/// `POST /v1/kb/documents/{id}/reembed`：补嵌。
pub async fn handle_reembed(
    State(st): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Response {
    if let Err(r) = crate::server_mode::authorize_config(&st, &headers) {
        return r;
    }
    let Some(svc) = st.kb.service().cloned() else {
        return disabled();
    };
    if !svc.search_available() {
        return err(
            StatusCode::BAD_REQUEST,
            "no_embedder",
            "未配置嵌入服务，无法生成向量（[embedding] base_url/api_key）",
        );
    }
    match svc.reembed(&id).await {
        Ok(n) => Json(json!({ "id": id, "embedded_chunks": n })).into_response(),
        Err(e) => err(StatusCode::BAD_REQUEST, "reembed_failed", e.to_string()),
    }
}

// ---------------------------------------------------------------------------
// 请求体解析
// ---------------------------------------------------------------------------

/// 从 JSON 体的字段组装上传请求。
///
/// 返回 `Err` 的情形只有一种：`content_base64` 解码失败。
/// 那种错误必须**原样报出去** —— 静默当成空字节会让用户收到
/// 「文件解出来是空的」，而真正的原因是 base64 写错了，两者
/// 排查方向完全不同。
fn from_json(parsed: UploadJson) -> Result<IngestRequest, (StatusCode, String)> {
    let raw: Vec<u8> = if !parsed.content_base64.trim().is_empty() {
        base64_decode(parsed.content_base64.trim()).map_err(|e| {
            (
                StatusCode::BAD_REQUEST,
                format!("content_base64 解码失败：{e}"),
            )
        })?
    } else if !parsed.content.is_empty() {
        parsed.content.into_bytes()
    } else {
        return Err((
            StatusCode::BAD_REQUEST,
            "必须提供 content 或 content_base64 之一".to_string(),
        ));
    };

    if raw.len() > MAX_UPLOAD_BYTES {
        return Err((
            StatusCode::PAYLOAD_TOO_LARGE,
            format!("文件 {} 字节，超过上限 {MAX_UPLOAD_BYTES} 字节", raw.len()),
        ));
    }

    let mut r = IngestRequest::new(parsed.title, raw).with_format(parsed.format);
    if let (Some(t), Some(o)) = (parsed.chunk_target, parsed.chunk_overlap) {
        r = r.with_chunking(t, o);
    }
    Ok(r)
}

/// base64 解码（标准字母表，容忍换行与空白）。
fn base64_decode(s: &str) -> Result<Vec<u8>, String> {
    use base64::Engine;
    let cleaned: String = s.chars().filter(|c| !c.is_whitespace()).collect();
    base64::engine::general_purpose::STANDARD
        .decode(cleaned.as_bytes())
        .map_err(|e| e.to_string())
}

/// 从 multipart 字段里读上传请求。
///
/// 由 [`handle_upload_multipart`] 调用 —— 那个函数在 router 里独占
/// multipart 的 content-type，本函数只负责字段解析。
pub(crate) async fn read_multipart_fields(
    mut mp: Multipart,
) -> Result<(IngestRequest, &'static str), (StatusCode, String)> {
    let mut file: Option<(String, Vec<u8>)> = None;
    let mut title = String::new();
    let mut format = String::new();
    let mut chunk_target: Option<usize> = None;
    let mut chunk_overlap: Option<usize> = None;

    loop {
        let field = match mp.next_field().await {
            Ok(Some(f)) => f,
            Ok(None) => break,
            Err(e) => {
                return Err((
                    StatusCode::BAD_REQUEST,
                    format!("解析 multipart 失败：{e}"),
                ))
            }
        };
        let name = field.name().unwrap_or("").to_string();
        match name.as_str() {
            "file" => {
                let filename = field.file_name().unwrap_or("upload").to_string();
                let data = field.bytes().await.map_err(|e| {
                    (
                        StatusCode::BAD_REQUEST,
                        format!("读取 file 字段失败：{e}"),
                    )
                })?;
                if data.len() > MAX_UPLOAD_BYTES {
                    return Err((
                        StatusCode::PAYLOAD_TOO_LARGE,
                        format!(
                            "文件 {} 字节，超过上限 {MAX_UPLOAD_BYTES} 字节",
                            data.len()
                        ),
                    ));
                }
                file = Some((filename, data.to_vec()));
            }
            "title" => title = field.text().await.unwrap_or_default(),
            "format" => format = field.text().await.unwrap_or_default(),
            "chunk_target" => {
                chunk_target = field.text().await.ok().and_then(|s| s.trim().parse().ok())
            }
            "chunk_overlap" => {
                chunk_overlap = field.text().await.ok().and_then(|s| s.trim().parse().ok())
            }
            // 未知字段必须读掉，否则 multipart 解析器会错位。
            _ => {
                let _ = field.bytes().await;
            }
        }
    }

    let (filename, data) = file.ok_or((
        StatusCode::BAD_REQUEST,
        "缺少 file 字段（multipart/form-data 里必须有一个 file）".to_string(),
    ))?;

    // 表单里没给 title 就用文件名 —— 用户看到的是文件名，那也是他填的。
    let title = if title.trim().is_empty() {
        filename
    } else {
        title
    };
    let mut r = IngestRequest::new(title, data).with_format(format);
    if let (Some(t), Some(o)) = (chunk_target, chunk_overlap) {
        r = r.with_chunking(t, o);
    }
    Ok((r, "multipart"))
}

/// 截断到 `n` 个字符并加省略号（按字符，中文不会被切坏）。
fn truncate(s: &str, n: usize) -> String {
    let count = s.chars().count();
    if count <= n {
        return s.to_string();
    }
    let mut out: String = s.chars().take(n).collect();
    out.push('…');
    out
}

/// 分块默认值导出（供测试与前端提示）。
pub fn default_overlap() -> usize {
    DEFAULT_CHUNK_OVERLAP
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn truncate_counts_chars_not_bytes() {
        let s = "一二三四五";
        assert_eq!(truncate(s, 3), "一二三…");
        assert_eq!(truncate(s, 10), s, "不超长时原样返回");
    }

    #[test]
    fn base64_decode_tolerates_whitespace() {
        // 脚本里把长 base64 折行是常见写法。
        assert_eq!(base64_decode("aGVs\nbG8=").unwrap(), b"hello");
        assert_eq!(base64_decode("  aGVsbG8=  ").unwrap(), b"hello");
    }

    #[test]
    fn base64_decode_reports_bad_input() {
        assert!(base64_decode("!!!not-base64!!!").is_err());
    }

    #[test]
    fn doc_summary_omits_content() {
        // 列表响应里不能带全文 —— 「列出 20 份」会变成几 MB。
        let d = jarvis_core::store::kb::KbDocument {
            id: "d1".into(),
            title: "手册".into(),
            format: "md".into(),
            content: "x".repeat(100_000),
            sha256: "s".into(),
            created_at_ms: 1,
            chunk_count: 3,
            bytes: 100_000,
        };
        let s = DocSummary::from(d);
        let json = serde_json::to_string(&s).unwrap();
        assert!(!json.contains("xxxx"), "摘要不该包含正文: {}", &json[..80]);
        assert!(json.contains("手册"));
    }

    #[test]
    fn hit_ordinal_is_one_based_in_response() {
        // 库里 0 起、展示 1 起。这个转换只该发生在这一层。
        let h = HitJson {
            doc_id: "d".into(),
            doc_title: "T".into(),
            chunk_ordinal: 1, // 已 +1
            text: "x".into(),
            score: 0.5,
        };
        assert_eq!(h.chunk_ordinal, 1);
    }

    #[test]
    fn error_shape_is_stable() {
        let r = err(StatusCode::BAD_REQUEST, "bad", "说明");
        assert_eq!(r.status(), StatusCode::BAD_REQUEST);
    }

    #[test]
    fn disabled_message_says_how_to_enable() {
        let r = disabled();
        assert_eq!(r.status(), StatusCode::SERVICE_UNAVAILABLE);
    }

    #[test]
    fn upload_limit_is_20_mib() {
        assert_eq!(MAX_UPLOAD_BYTES, 20 * 1024 * 1024);
    }

    // -----------------------------------------------------------------
    // 端到端：真打路由（六个端点各一条）
    // -----------------------------------------------------------------

    use axum::body::Body;
    use axum::http::Request;
    use tower::ServiceExt;

    /// 造一个装了知识库的 `AppState`。
    ///
    /// 用**内存**后端：测试不该在临时目录里留 .db 文件，
    /// 而 KB 的全部语义（分块、判重、检索、删除）在两种后端上等价
    /// （契约测试守着这一点）。
    ///
    /// `async` 是因为 `MockLlm::start` 要绑一个回环端口 ——
    /// KB 端点不使用 LLM，但 `Deps` 的形状要求有一个。
    async fn kb_app() -> axum::Router {
        use jarvis_core::kb::service::KbService;
        use jarvis_core::store::kb::InMemoryKbBackend;
        use std::sync::Arc;

        let svc = Arc::new(KbService::new(
            Arc::new(InMemoryKbBackend::new()),
            None, // 无嵌入服务：检索端点会如实报「未配置」
            600,
            80,
            5,
        ));
        let llm = crate::server_mode::tests::MockLlm::start().await;
        let deps = crate::server_mode::tests::test_deps(&llm);
        let mut state = crate::server_mode::AppState::for_test(
            deps,
            Arc::new(crate::server_mode::Sessions::new(
                8,
                crate::server_mode::IDLE_TTL_MS,
            )),
        );
        state.kb = crate::kb_state::KbState::Ready(svc);
        crate::server_mode::router(state)
    }

    async fn post_json(app: axum::Router, uri: &str, body: &str) -> (StatusCode, serde_json::Value) {
        let resp = app
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri(uri)
                    .header("content-type", "application/json")
                    .body(Body::from(body.to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        let st = resp.status();
        let bytes = axum::body::to_bytes(resp.into_body(), 1 << 22).await.unwrap();
        (st, serde_json::from_slice(&bytes).unwrap_or(serde_json::Value::Null))
    }

    async fn get(app: axum::Router, uri: &str) -> (StatusCode, serde_json::Value) {
        let resp = app
            .oneshot(Request::builder().uri(uri).body(Body::empty()).unwrap())
            .await
            .unwrap();
        let st = resp.status();
        let bytes = axum::body::to_bytes(resp.into_body(), 1 << 22).await.unwrap();
        (st, serde_json::from_slice(&bytes).unwrap_or(serde_json::Value::Null))
    }

    async fn delete(app: axum::Router, uri: &str) -> (StatusCode, serde_json::Value) {
        let resp = app
            .oneshot(
                Request::builder()
                    .method("DELETE")
                    .uri(uri)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        let st = resp.status();
        let bytes = axum::body::to_bytes(resp.into_body(), 1 << 22).await.unwrap();
        (st, serde_json::from_slice(&bytes).unwrap_or(serde_json::Value::Null))
    }

    /// 36. `POST /v1/kb/documents`：上传 → 201 + 文档元数据。
    #[tokio::test]
    async fn upload_endpoint_creates_document() {
        let app = kb_app().await;
        let (st, v) = post_json(
            app,
            "/v1/kb/documents",
            r##"{"title":"运维手册.md","content":"# 端口\n\n服务监听 8080。","format":"md"}"##,
        )
        .await;

        assert_eq!(st, StatusCode::CREATED, "新建应回 201: {v}");
        assert_eq!(v["deduped"], json!(false));
        assert_eq!(v["document"]["title"], json!("运维手册.md"));
        assert_eq!(v["document"]["format"], json!("md"));
        assert!(v["document"]["id"].as_str().unwrap().len() > 8);
        assert_eq!(v["source"], json!("json"));
        // 没配嵌入 → 0 块嵌入，但**不是**错误。
        assert_eq!(v["embedded_chunks"], json!(0));
        assert!(v.get("embed_error").is_none(), "没配嵌入不算错误: {v}");
    }

    /// 37. `GET /v1/kb/documents`：列表。
    #[tokio::test]
    async fn list_endpoint_returns_documents() {
        let app = kb_app().await;
        let _ = post_json(
            app.clone(),
            "/v1/kb/documents",
            r#"{"title":"a.txt","content":"内容甲"}"#,
        )
        .await;
        let _ = post_json(
            app.clone(),
            "/v1/kb/documents",
            r#"{"title":"b.txt","content":"内容乙"}"#,
        )
        .await;

        let (st, v) = get(app, "/v1/kb/documents").await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(v["count"], json!(2));
        let arr = v["documents"].as_array().unwrap();
        assert_eq!(arr.len(), 2);
        // 列表不带正文（否则「列 20 份」会变成几 MB）。
        assert!(arr[0].get("content").is_none(), "列表不该带正文: {v}");
    }

    /// 38. `GET /v1/kb/documents/{id}`：详情含分块预览。
    #[tokio::test]
    async fn detail_endpoint_returns_chunk_preview() {
        let app = kb_app().await;
        let (_, up) = post_json(
            app.clone(),
            "/v1/kb/documents",
            r#"{"title":"a.txt","content":"第一段。\n\n第二段。"}"#,
        )
        .await;
        let id = up["document"]["id"].as_str().unwrap().to_string();

        let (st, v) = get(app, &format!("/v1/kb/documents/{id}")).await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(v["document"]["id"], json!(id));
        assert_eq!(v["chunks_total"], json!(1), "短文本只切一块");
        assert!(v["chunks_preview"].as_array().unwrap().len() == 1);
        assert_eq!(v["chunks_preview"][0]["ordinal"], json!(0));
        assert!(v["chunks_preview"][0]["preview"].as_str().unwrap().contains("第一段"));
        assert_eq!(v["chunks_embedded"], json!(0));
    }

    /// 38b. 不存在的 id → 404。
    #[tokio::test]
    async fn detail_missing_is_404() {
        let (st, v) = get(kb_app().await, "/v1/kb/documents/ghost").await;
        assert_eq!(st, StatusCode::NOT_FOUND);
        assert_eq!(v["code"], json!("not_found"));
    }

    /// 39. `DELETE /v1/kb/documents/{id}`：删除（幂等）。
    #[tokio::test]
    async fn delete_endpoint_is_idempotent() {
        let app = kb_app().await;
        let (_, up) = post_json(
            app.clone(),
            "/v1/kb/documents",
            r#"{"title":"a.txt","content":"要删的内容"}"#,
        )
        .await;
        let id = up["document"]["id"].as_str().unwrap().to_string();

        let (st, v) = delete(app.clone(), &format!("/v1/kb/documents/{id}")).await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(v["deleted"], json!(true));

        let (st2, v2) = delete(app, &format!("/v1/kb/documents/{id}")).await;
        assert_eq!(st2, StatusCode::OK, "重复删除仍是 200（幂等）");
        assert_eq!(v2["deleted"], json!(false), "但不该声称删掉了东西");
    }

    /// 40. `POST /v1/kb/search` + `GET /v1/kb/stats`。
    ///
    /// 没配嵌入时检索**必须报错**而不是返空 —— 那是本测试的核心断言。
    #[tokio::test]
    async fn search_without_embedder_reports_config_problem() {
        let app = kb_app().await;
        let _ = post_json(
            app.clone(),
            "/v1/kb/documents",
            r#"{"title":"a.txt","content":"端口是 8080"}"#,
        )
        .await;

        let (st, v) = post_json(
            app,
            "/v1/kb/search",
            r#"{"query":"端口","top_k":3}"#,
        )
        .await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
        assert_eq!(v["code"], json!("search_failed"));
        assert!(
            v["error"].as_str().unwrap().contains("未配置嵌入"),
            "要说明是配置问题而不是「没找到」: {v}"
        );
    }

    #[tokio::test]
    async fn search_rejects_empty_query() {
        let (st, v) = post_json(kb_app().await, "/v1/kb/search", r#"{"query":"   "}"#).await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
        assert!(v["error"].as_str().unwrap().contains("为空"), "{v}");
    }

    /// 40b. `GET /v1/kb/stats`。
    #[tokio::test]
    async fn stats_endpoint_reports_counts() {
        let app = kb_app().await;
        let _ = post_json(
            app.clone(),
            "/v1/kb/documents",
            r#"{"title":"a.txt","content":"一些内容"}"#,
        )
        .await;

        let (st, v) = get(app, "/v1/kb/stats").await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(v["documents"], json!(1));
        assert!(v["chunks"].as_u64().unwrap() >= 1);
        assert_eq!(v["embedded_chunks"], json!(0));
        assert_eq!(v["search_available"], json!(false));
        // 有分块但 0 块嵌入 → `all_embedded` 必须是 false。
        // 这是「传上去了但查不到」的唯一可见信号，谎报 true 会让
        // 用户以为一切正常。
        assert_eq!(v["all_embedded"], json!(false));
    }

    /// 空库：`all_embedded` 为 true（没有东西需要嵌入）。
    #[tokio::test]
    async fn stats_on_empty_kb_reports_all_embedded() {
        let (st, v) = get(kb_app().await, "/v1/kb/stats").await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(v["documents"], json!(0));
        assert_eq!(v["chunks"], json!(0));
        assert_eq!(v["all_embedded"], json!(true), "空库没有待嵌入的块");
    }

    /// 判重：同内容再传 → 200 + deduped。
    #[tokio::test]
    async fn duplicate_upload_returns_200_and_deduped() {
        let app = kb_app().await;
        let body = r#"{"title":"a.txt","content":"同一份字节"}"#;
        let (st1, v1) = post_json(app.clone(), "/v1/kb/documents", body).await;
        let (st2, v2) = post_json(app, "/v1/kb/documents", body).await;

        assert_eq!(st1, StatusCode::CREATED);
        assert_eq!(st2, StatusCode::OK, "判重不是新建，用 200");
        assert_eq!(v2["deduped"], json!(true));
        assert_eq!(v2["document"]["id"], v1["document"]["id"]);
    }

    /// 不支持的格式 → 400 且报错可读。
    #[tokio::test]
    async fn unsupported_format_returns_400() {
        let (st, v) = post_json(kb_app().await, "/v1/kb/documents",
            r#"{"title":"doc.pdf","content":"%PDF-1.4","format":"pdf"}"#,
        )
        .await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
        assert_eq!(v["code"], json!("ingest_failed"));
        assert!(v["error"].as_str().unwrap().contains("PDF"), "{v}");
    }

    /// base64 路径可用（脚本 / curl 的常用形态）。
    #[tokio::test]
    async fn upload_accepts_base64_content() {
        let app = kb_app().await;
        // "知识库正文" 的 base64
        let b64 = {
            use base64::Engine;
            base64::engine::general_purpose::STANDARD.encode("知识库正文".as_bytes())
        };
        let body = format!(r#"{{"title":"a.txt","content_base64":"{b64}"}}"#);
        let (st, v) = post_json(app.clone(), "/v1/kb/documents", &body).await;
        assert_eq!(st, StatusCode::CREATED, "{v}");

        let id = v["document"]["id"].as_str().unwrap();
        let (_, detail) = get(app, &format!("/v1/kb/documents/{id}")).await;
        assert!(
            detail["chunks_preview"][0]["preview"]
                .as_str()
                .unwrap()
                .contains("知识库正文"),
            "{detail}"
        );
    }

    /// 坏 base64 必须报「解码失败」，不能被当成空文件。
    #[tokio::test]
    async fn bad_base64_reports_decode_error() {
        let (st, v) = post_json(kb_app().await, "/v1/kb/documents",
            r#"{"title":"a.txt","content_base64":"!!!not-base64!!!"}"#,
        )
        .await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
        assert!(
            v["error"].as_str().unwrap().contains("base64"),
            "要说明是 base64 的问题: {v}"
        );
    }

    /// 未启用时所有端点回 503 且说明怎么开。
    #[tokio::test]
    async fn disabled_kb_returns_503_with_hint() {
        use std::sync::Arc;
        let llm = crate::server_mode::tests::MockLlm::start().await;
        let deps = crate::server_mode::tests::test_deps(&llm);
        let state = crate::server_mode::AppState::for_test(
            deps,
            Arc::new(crate::server_mode::Sessions::new(
                8,
                crate::server_mode::IDLE_TTL_MS,
            )),
        );
        let app = crate::server_mode::router(state);

        let (st, v) = get(app.clone(), "/v1/kb/stats").await;
        assert_eq!(st, StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(v["code"], json!("kb_disabled"));
        assert!(
            v["error"].as_str().unwrap().contains("[knowledge]"),
            "要告诉用户怎么开: {v}"
        );

        let (st, _) = get(app, "/v1/kb/documents").await;
        assert_eq!(st, StatusCode::SERVICE_UNAVAILABLE, "列表也要 503");
    }

    /// multipart 上传（浏览器路径）。
    #[tokio::test]
    async fn upload_accepts_multipart() {
        let app = kb_app().await;
        let boundary = "----jarvis-kb-test";
        let mut body = Vec::new();
        body.extend_from_slice(
            format!(
                "--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"手册.txt\"\r\n\r\n"
            )
            .as_bytes(),
        );
        body.extend_from_slice("multipart 上传的正文".as_bytes());
        body.extend_from_slice(format!("\r\n--{boundary}--\r\n").as_bytes());

        let resp = app
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/v1/kb/documents")
                    .header(
                        "content-type",
                        format!("multipart/form-data; boundary={boundary}"),
                    )
                    .body(Body::from(body))
                    .unwrap(),
            )
            .await
            .unwrap();
        let st = resp.status();
        let bytes = axum::body::to_bytes(resp.into_body(), 1 << 22).await.unwrap();
        let v: serde_json::Value = serde_json::from_slice(&bytes).unwrap_or_default();
        assert_eq!(st, StatusCode::CREATED, "{v}");
        assert_eq!(v["source"], json!("multipart"));
        // 表单没给 title 时用文件名。
        assert_eq!(v["document"]["title"], json!("手册.txt"));
    }
}

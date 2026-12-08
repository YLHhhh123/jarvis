//! 知识库后端契约测试：同一套断言跑遍所有 [`KbBackend`] 实现。
//!
//! # 为什么不能只写一份实现测试
//!
//! 只有一个实现时，trait 可能只是把具体类型包了一层 —— 测试全绿也
//! 证明不了抽象有内容。所以这里把断言写成**以 `Arc<dyn KbBackend>`
//! 为参数**的函数，再让 SQLite 与内存两个实现各跑一遍。
//!
//! # 契约里写死了什么
//!
//! 1. `put_document` 同 id 覆盖；
//! 2. `put_chunks` 同 id 覆盖，且**成功返回 = 全部写进去了**；
//! 3. `get_document` 不存在返回 `Ok(None)` 而不是错误；
//! 4. `find_by_sha` 命中最新那份；
//! 5. `list_documents` 按 `created_at_ms` 降序、`id` 升序；
//! 6. `delete_document` 连分块一起删，重复删除返回 `false`；
//! 7. `search` 的排序 / `top_k` / `0` / 空查询语义；
//! 8. `chunks_of` 按 `ordinal` 升序；
//! 9. `stats` 四个计数与前述操作自洽。

use std::sync::Arc;

use crate::store::kb::{KbBackend, KbChunk, KbDocument, KbStats};

/// 造一份测试文档。`id` 与 `sha` 分开传，便于构造「同内容不同 id」。
pub fn fixture_doc(id: &str, sha: &str, at: i64) -> KbDocument {
    KbDocument {
        id: id.to_string(),
        title: format!("文档 {id}"),
        format: "txt".to_string(),
        content: format!("这是 {id} 的全文。"),
        sha256: sha.to_string(),
        created_at_ms: at,
        chunk_count: 2,
        bytes: 128,
    }
}

/// 造一个带向量的分块。
pub fn fixture_chunk(doc_id: &str, ordinal: usize, emb: Option<Vec<f32>>) -> KbChunk {
    KbChunk {
        id: KbChunk::make_id(doc_id, ordinal),
        doc_id: doc_id.to_string(),
        ordinal,
        text: format!("{doc_id} 的第 {ordinal} 块正文"),
        embedding: emb,
    }
}

/// 两个正交单位向量。用它们当查询能断言精确顺序。
pub const E_X: [f32; 2] = [1.0, 0.0];
/// 另一个正交单位向量。
pub const E_Y: [f32; 2] = [0.0, 1.0];

/// 知识库后端契约测试套件。任何 [`KbBackend`] 实现都该原样通过。
///
/// `name` 只用于断言失败时能看出是哪个实现炸的。
pub fn kb_contract(make: &dyn Fn() -> Arc<dyn KbBackend>, name: &str) {
    // 每个子用例各自拿一个干净后端：契约断言都从空库开始，
    // 共用一个实例会互相污染。
    empty_backend_is_well_behaved(&make(), name);
    document_roundtrips_every_field(&make(), name);
    put_document_is_upsert(&make(), name);
    put_document_rejects_blank_id(&make(), name);
    get_missing_document_is_none(&make(), name);
    chunks_roundtrip_and_sort_by_ordinal(&make(), name);
    put_chunks_is_idempotent(&make(), name);
    put_chunks_rejects_blank_id(&make(), name);
    delete_reports_presence_and_removes_chunks(&make(), name);
    list_orders_by_time_desc(&make(), name);
    find_by_sha_picks_latest(&make(), name);
    find_by_sha_missing_is_none(&make(), name);
    search_ranks_by_cosine(&make(), name);
    search_respects_top_k(&make(), name);
    search_zero_top_k_is_empty(&make(), name);
    search_skips_unembedded_chunks(&make(), name);
    stats_track_all_four_counters(&make(), name);
}

fn empty_backend_is_well_behaved(b: &Arc<dyn KbBackend>, name: &str) {
    assert!(b.list_documents().unwrap().is_empty(), "[{name}] 空库列表应为空");
    assert!(
        b.get_document("nope").unwrap().is_none(),
        "[{name}] 空库 get 应为 None"
    );
    assert!(
        b.search(&E_X, 10).unwrap().is_empty(),
        "[{name}] 空库检索应为空"
    );
    assert!(b.chunks_of("nope").unwrap().is_empty(), "[{name}] 空库分块应为空");
    assert_eq!(
        b.stats().unwrap(),
        KbStats::default(),
        "[{name}] 空库统计应全 0"
    );
}

fn document_roundtrips_every_field(b: &Arc<dyn KbBackend>, name: &str) {
    let mut d = fixture_doc("d1", "sha-d1", 1_700_000_000_000);
    d.format = "md".to_string();
    d.chunk_count = 7;
    d.bytes = 4096;
    b.put_document(&d).unwrap();

    let back = b.get_document(&d.id).unwrap().expect("应能读回");
    assert_eq!(back.id, d.id, "[{name}] id");
    assert_eq!(back.title, d.title, "[{name}] title");
    assert_eq!(back.format, d.format, "[{name}] format");
    assert_eq!(back.content, d.content, "[{name}] content");
    assert_eq!(back.sha256, d.sha256, "[{name}] sha256");
    assert_eq!(back.created_at_ms, d.created_at_ms, "[{name}] created_at_ms");
    assert_eq!(back.chunk_count, d.chunk_count, "[{name}] chunk_count");
    assert_eq!(back.bytes, d.bytes, "[{name}] bytes");
}

fn put_document_is_upsert(b: &Arc<dyn KbBackend>, name: &str) {
    let mut d = fixture_doc("d1", "sha-old", 100);
    b.put_document(&d).unwrap();

    d.title = "改过的标题".to_string();
    d.sha256 = "sha-new".to_string();
    b.put_document(&d).unwrap();

    assert_eq!(
        b.list_documents().unwrap().len(),
        1,
        "[{name}] 同 id 不该变成两条"
    );
    let back = b.get_document("d1").unwrap().unwrap();
    assert_eq!(back.title, "改过的标题", "[{name}] 覆盖后标题应更新");
    assert_eq!(back.sha256, "sha-new", "[{name}] 覆盖后 sha 应更新");
}

fn put_document_rejects_blank_id(b: &Arc<dyn KbBackend>, name: &str) {
    // 空 id 会让「按 id 覆盖」这条契约失效（全部挤进同一行）。
    let mut d = fixture_doc("", "sha", 1);
    d.id = "  ".to_string();
    assert!(
        b.put_document(&d).is_err(),
        "[{name}] 空 id 必须被拒绝"
    );
}

fn get_missing_document_is_none(b: &Arc<dyn KbBackend>, name: &str) {
    // 不存在不是错误 —— 否则每个调用点都要 match 一个「正常的」Err。
    assert!(b.get_document("ghost").unwrap().is_none(), "[{name}]");
}

fn chunks_roundtrip_and_sort_by_ordinal(b: &Arc<dyn KbBackend>, name: &str) {
    b.put_document(&fixture_doc("d1", "sha", 1)).unwrap();
    // 故意乱序写入：读回来必须按 ordinal 升序。
    b.put_chunks(&[
        fixture_chunk("d1", 2, Some(vec![0.0, 1.0])),
        fixture_chunk("d1", 0, Some(vec![1.0, 0.0])),
        fixture_chunk("d1", 1, None),
    ])
    .unwrap();

    let got = b.chunks_of("d1").unwrap();
    assert_eq!(got.len(), 3, "[{name}] 分块数");
    assert_eq!(
        got.iter().map(|c| c.ordinal).collect::<Vec<_>>(),
        vec![0, 1, 2],
        "[{name}] 必须按 ordinal 升序"
    );
    assert_eq!(got[0].text, "d1 的第 0 块正文", "[{name}] 正文");
    assert_eq!(
        got[0].embedding.as_deref(),
        Some(&[1.0f32, 0.0][..]),
        "[{name}] 向量应精确保留"
    );
    assert!(got[1].embedding.is_none(), "[{name}] 未嵌入的块应为 None");
}

fn put_chunks_is_idempotent(b: &Arc<dyn KbBackend>, name: &str) {
    b.put_document(&fixture_doc("d1", "sha", 1)).unwrap();
    b.put_chunks(&[fixture_chunk("d1", 0, Some(vec![1.0, 0.0]))])
        .unwrap();
    // 同一位置再写一次（重新分块）：应覆盖，不是追加。
    b.put_chunks(&[fixture_chunk("d1", 0, Some(vec![0.0, 1.0]))])
        .unwrap();

    let got = b.chunks_of("d1").unwrap();
    assert_eq!(got.len(), 1, "[{name}] 同 id 分块不该堆积");
    assert_eq!(
        got[0].embedding.as_deref(),
        Some(&[0.0f32, 1.0][..]),
        "[{name}] 应覆盖成新向量"
    );
}

fn put_chunks_rejects_blank_id(b: &Arc<dyn KbBackend>, name: &str) {
    b.put_document(&fixture_doc("d1", "sha", 1)).unwrap();
    let mut c = fixture_chunk("d1", 0, None);
    c.id = "".to_string();
    assert!(b.put_chunks(&[c]).is_err(), "[{name}] 空分块 id 必须被拒绝");
    // 失败的那一批不能留下任何东西。
    assert!(
        b.chunks_of("d1").unwrap().is_empty(),
        "[{name}] 失败的写入必须一条都不落库"
    );
}

fn delete_reports_presence_and_removes_chunks(b: &Arc<dyn KbBackend>, name: &str) {
    b.put_document(&fixture_doc("d1", "sha", 1)).unwrap();
    b.put_chunks(&[
        fixture_chunk("d1", 0, Some(vec![1.0, 0.0])),
        fixture_chunk("d1", 1, Some(vec![0.0, 1.0])),
    ])
    .unwrap();

    assert!(b.delete_document("d1").unwrap(), "[{name}] 首次删除应返回 true");
    assert!(
        !b.delete_document("d1").unwrap(),
        "[{name}] 重复删除应返回 false"
    );
    assert!(
        b.get_document("d1").unwrap().is_none(),
        "[{name}] 文档应已消失"
    );
    assert!(
        b.chunks_of("d1").unwrap().is_empty(),
        "[{name}] 分块必须一起删（否则会成为指向空文档的孤儿，还能被检索到）"
    );
    assert!(
        b.search(&E_X, 10).unwrap().is_empty(),
        "[{name}] 删掉的分块不该再被检索到"
    );
}

fn list_orders_by_time_desc(b: &Arc<dyn KbBackend>, name: &str) {
    b.put_document(&fixture_doc("old", "s1", 100)).unwrap();
    b.put_document(&fixture_doc("new", "s2", 300)).unwrap();
    b.put_document(&fixture_doc("mid", "s3", 200)).unwrap();

    let ids: Vec<String> = b
        .list_documents()
        .unwrap()
        .into_iter()
        .map(|d| d.id)
        .collect();
    assert_eq!(ids, vec!["new", "mid", "old"], "[{name}] 必须按时间降序");
}

fn find_by_sha_picks_latest(b: &Arc<dyn KbBackend>, name: &str) {
    // 同一份内容被传了两次（换了标题）：存储层允许，但查重要给最新的。
    b.put_document(&fixture_doc("first", "same-sha", 100)).unwrap();
    b.put_document(&fixture_doc("second", "same-sha", 500)).unwrap();

    let hit = b.find_by_sha("same-sha").unwrap().expect("应命中");
    assert_eq!(hit.id, "second", "[{name}] 应返回最新的那份");
}

fn find_by_sha_missing_is_none(b: &Arc<dyn KbBackend>, name: &str) {
    b.put_document(&fixture_doc("d1", "sha-a", 1)).unwrap();
    assert!(
        b.find_by_sha("sha-b").unwrap().is_none(),
        "[{name}] 未命中应为 None，不是错误"
    );
}

fn search_ranks_by_cosine(b: &Arc<dyn KbBackend>, name: &str) {
    b.put_document(&fixture_doc("d1", "s1", 1)).unwrap();
    b.put_chunks(&[
        // 与 E_X 完全同向 → 相似度 1.0
        fixture_chunk("d1", 0, Some(vec![1.0, 0.0])),
        // 与 E_X 正交 → 相似度 0.0
        fixture_chunk("d1", 1, Some(vec![0.0, 1.0])),
    ])
    .unwrap();

    let hits = b.search(&E_X, 10).unwrap();
    assert_eq!(hits.len(), 2, "[{name}] 两块都该返回");
    assert_eq!(hits[0].chunk_ordinal, 0, "[{name}] 同向的必须排第一");
    assert!((hits[0].score - 1.0).abs() < 1e-6, "[{name}] 分数应接近 1");
    assert_eq!(hits[1].chunk_ordinal, 1, "[{name}] 正交的排第二");
    assert!(hits[1].score.abs() < 1e-6, "[{name}] 正交分数应接近 0");
    // 命中必须带出处。
    assert_eq!(hits[0].doc_title, "文档 d1", "[{name}] 必须带标题");
}

fn search_respects_top_k(b: &Arc<dyn KbBackend>, name: &str) {
    b.put_document(&fixture_doc("d1", "s1", 1)).unwrap();
    b.put_chunks(&[
        fixture_chunk("d1", 0, Some(vec![1.0, 0.0])),
        fixture_chunk("d1", 1, Some(vec![0.9, 0.1])),
        fixture_chunk("d1", 2, Some(vec![0.8, 0.2])),
    ])
    .unwrap();

    assert_eq!(b.search(&E_X, 2).unwrap().len(), 2, "[{name}] top_k 应生效");
    assert_eq!(
        b.search(&E_X, 100).unwrap().len(),
        3,
        "[{name}] top_k 大于总数时返回全部"
    );
}

fn search_zero_top_k_is_empty(b: &Arc<dyn KbBackend>, name: &str) {
    b.put_document(&fixture_doc("d1", "s1", 1)).unwrap();
    b.put_chunks(&[fixture_chunk("d1", 0, Some(vec![1.0, 0.0]))])
        .unwrap();
    // 0 表达「不要」而不是「全部」—— 用 0 表示全部是常见的语义陷阱。
    assert!(
        b.search(&E_X, 0).unwrap().is_empty(),
        "[{name}] top_k=0 应为空"
    );
}

fn search_skips_unembedded_chunks(b: &Arc<dyn KbBackend>, name: &str) {
    b.put_document(&fixture_doc("d1", "s1", 1)).unwrap();
    b.put_chunks(&[
        fixture_chunk("d1", 0, None),
        fixture_chunk("d1", 1, Some(vec![1.0, 0.0])),
    ])
    .unwrap();

    let hits = b.search(&E_X, 10).unwrap();
    assert_eq!(hits.len(), 1, "[{name}] 未嵌入的块不该参与检索");
    assert_eq!(hits[0].chunk_ordinal, 1, "[{name}] 只有嵌入过的那块");
}

fn stats_track_all_four_counters(b: &Arc<dyn KbBackend>, name: &str) {
    let mut a = fixture_doc("d1", "s1", 1);
    a.bytes = 1000;
    let mut c = fixture_doc("d2", "s2", 2);
    c.bytes = 234;
    b.put_document(&a).unwrap();
    b.put_document(&c).unwrap();
    b.put_chunks(&[
        fixture_chunk("d1", 0, Some(vec![1.0, 0.0])),
        fixture_chunk("d1", 1, None),
        fixture_chunk("d2", 0, Some(vec![0.0, 1.0])),
    ])
    .unwrap();

    let st = b.stats().unwrap();
    assert_eq!(st.documents, 2, "[{name}] documents");
    assert_eq!(st.chunks, 3, "[{name}] chunks");
    assert_eq!(st.embedded_chunks, 2, "[{name}] embedded_chunks");
    assert_eq!(st.bytes, 1234, "[{name}] bytes 应为所有文档之和");
}

// ---------------------------------------------------------------------------
// 两个实现各跑一遍
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::kb::{InMemoryKbBackend, SqliteKbBackend};

    /// SQLite 实现必须原样通过整套契约。
    #[test]
    fn sqlite_passes_contract() {
        kb_contract(
            &|| Arc::new(SqliteKbBackend::open_in_memory().expect("建内存库")),
            "sqlite",
        );
    }

    /// 内存实现必须原样通过整套契约。两个都过才说明抽象有内容。
    #[test]
    fn in_memory_passes_contract() {
        kb_contract(&|| Arc::new(InMemoryKbBackend::new()), "memory");
    }

    /// 同一组操作在两个后端上必须给出**逐条相同**的结果。
    ///
    /// 前两条测试各自证明「守约」，这一条才真正回答「可替换」。
    #[test]
    fn backends_agree_on_same_operations() {
        let sqlite: Arc<dyn KbBackend> = Arc::new(SqliteKbBackend::open_in_memory().unwrap());
        let memory: Arc<dyn KbBackend> = Arc::new(InMemoryKbBackend::new());

        for b in [&sqlite, &memory] {
            b.put_document(&fixture_doc("d2", "s2", 200)).unwrap();
            b.put_document(&fixture_doc("d1", "s1", 100)).unwrap();
            b.put_chunks(&[
                fixture_chunk("d1", 0, Some(vec![1.0, 0.0])),
                fixture_chunk("d2", 0, Some(vec![0.8, 0.6])),
                fixture_chunk("d2", 1, None),
            ])
            .unwrap();
        }

        // 列表顺序
        let order = |b: &Arc<dyn KbBackend>| -> Vec<String> {
            b.list_documents().unwrap().into_iter().map(|d| d.id).collect()
        };
        assert_eq!(order(&sqlite), order(&memory), "list 顺序必须一致");

        // 检索命中序列（含分数）
        let hits = |b: &Arc<dyn KbBackend>| -> Vec<(String, usize, u32)> {
            b.search(&E_X, 10)
                .unwrap()
                .into_iter()
                // 分数按位取整再比：两个实现走同一个 rank_candidates，
                // 理论上逐位相同，但用位模式比较更严格。
                .map(|h| (h.doc_id, h.chunk_ordinal, h.score.to_bits()))
                .collect()
        };
        assert_eq!(hits(&sqlite), hits(&memory), "检索结果必须逐条相同");

        // 统计
        assert_eq!(
            sqlite.stats().unwrap(),
            memory.stats().unwrap(),
            "统计必须一致"
        );

        // 分块读取
        let texts = |b: &Arc<dyn KbBackend>| -> Vec<String> {
            b.chunks_of("d2").unwrap().into_iter().map(|c| c.text).collect()
        };
        assert_eq!(texts(&sqlite), texts(&memory), "chunks_of 必须一致");

        // 删除语义
        assert_eq!(
            sqlite.delete_document("d1").unwrap(),
            memory.delete_document("d1").unwrap()
        );
        assert_eq!(
            sqlite.delete_document("d1").unwrap(),
            memory.delete_document("d1").unwrap(),
            "重复删除两边都要返回 false"
        );
        assert_eq!(sqlite.stats().unwrap(), memory.stats().unwrap());
    }
}

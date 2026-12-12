//! 后端契约测试：同一套断言跑遍所有 `MemoryBackend` / `PersonaBackend` 实现。
//!
//! # 为什么要有这一层
//!
//! 抽 trait 最容易犯的错是「只有一个实现」：这时候 trait 可能只是把具体类型
//! 包了一层，测试全绿也证明不了抽象有内容。所以这里把断言写成
//! **以 `Arc<dyn MemoryBackend>` 为参数**的函数，然后：
//!
//! - `sqlite_passes_contract` —— 传给 SQLite 实现；
//! - `in_memory_passes_contract` —— 传给内存实现；
//! - `backends_agree_on_same_operations` —— 同一组操作在两者上逐条比对结果。
//!
//! 前两个证明「每个实现都守约」，第三个证明「换后端不会改变答案」。
//! 只有第三个才真正回答了「可替换」。
//!
//! # 契约里写死了什么
//!
//! 1. `add` 同 id 覆盖，且 **`created_at` 不被改写**（时效衰减的锚点）；
//! 2. `add` 拒绝不合法记录（空 content、越界 importance）；
//! 3. `get` 不存在返回 `Ok(None)` 而不是错误；
//! 4. `search` 的过滤/打分/排序/翻页/`limit == 0` 语义；
//! 5. `list_all` 按 `created_at` 降序、`id` 升序；
//! 6. `count` / `delete`（重复删除报 `false`）；
//! 7. `decay` 按共享公式改 importance，不改 `updated_at`，返回改动条数；
//! 8. `capabilities` 各项与实现的实际行为自洽。

use std::sync::Arc;

use crate::model::{Memory, MemoryKind, MemoryOrigin, MemoryOwner};
use crate::store::backend::{
    decayed_importance, BackendCapabilities, DecayPolicy, MemoryBackend, OwnerFilter, PersonaBackend,
    SearchQuery,
};

// ---------------------------------------------------------------------------
// 记忆后端契约
// ---------------------------------------------------------------------------

/// 后端契约测试套件。任何 [`MemoryBackend`] 实现都该原样通过。
///
/// 用 `name` 只是为了断言失败时能看出是哪个后端炸的 ——
/// 契约测试里最怕的就是「不知道是谁不守约」。
pub fn memory_contract(make: &dyn Fn() -> Arc<dyn MemoryBackend>, name: &str) {
    // 每个子用例**各自拿一个干净后端**：契约里的断言都是「从空库开始」，
    // 共用一个实例会互相污染（前一个用例写进去的条目会让后一个的 count 断言失败）。
    // 这一点是被测试抓出来的 —— 第一版共用一个实例，`add_duplicate` 直接炸了。
    empty_backend_is_well_behaved(&make(), name);
    add_roundtrips_every_field(&make(), name);
    add_is_upsert_and_keeps_created_at(&make(), name);
    add_rejects_dirty_records(&make(), name);
    get_missing_is_none(&make(), name);
    delete_reports_presence(&make(), name);
    list_all_orders_by_time_desc(&make(), name);
    search_matches_substrings_and_ranks(&make(), name);
    search_requires_all_terms(&make(), name);
    search_filters_kind_and_superseded(&make(), name);
    search_pages_after_sorting(&make(), name);
    search_with_zero_limit_is_empty(&make(), name);
    decay_follows_shared_formula(&make(), name);
    capabilities_are_self_consistent(&make(), name);
    // 归属：写入 → 读回 → 检索的可见性/档位。两个后端都跑同一套断言，
    // 所以「换个后端就能看到别人的私聊」在结构上不可能发生。
    owner_roundtrips_through_storage(&make(), name);
    owner_none_is_byte_identical_to_legacy(&make(), name);
    owner_filter_hides_other_peoples_private(&make(), name);
    owner_filter_is_layered_by_context(&make(), name);
    owner_tier_never_overrides_relevance(&make(), name);
    origin_roundtrips_and_is_absent_for_legacy(&make(), name);
    owner_dirty_records_are_rejected(&make(), name);
    // 混合维度：两维并存时的可见性（任一一维命中即可见，取较高档位）
    mixed_dimension_visibility(&make(), name);
    // 四态生命周期：状态过滤、状态迁移、召回打点
    lifecycle_state_filters_recall(&make(), name);
    lifecycle_state_transitions(&make(), name);
    lifecycle_recall_log_is_per_session(&make(), name);
    lifecycle_mark_used_is_separate_from_hit(&make(), name);
    // 分辨率（三档读写 + 归档 + 按档筛 id）—— 它决定「能不能删」，
    // 两个后端有任何分歧都意味着「换后端会让一批记忆突然可删」。
    resolution_roundtrips_and_degrades_to_full(&make(), name);
}

fn empty_backend_is_well_behaved(b: &Arc<dyn MemoryBackend>, name: &str) {
    assert_eq!(b.count().unwrap(), 0, "[{name}] 空后端 count 应为 0");
    assert!(b.list_all().unwrap().is_empty(), "[{name}] 空后端 list_all 应为空");
    assert!(
        b.search(&SearchQuery::new("任意")).unwrap().is_empty(),
        "[{name}] 空后端 search 应为空"
    );
    // 空库上衰减不该报错，也不该报「改了 0 条以上」
    assert_eq!(b.decay(1_000_000).unwrap(), 0, "[{name}] 空库衰减改动数应为 0");
}

fn add_roundtrips_every_field(b: &Arc<dyn MemoryBackend>, name: &str) {
    let m = Memory::new("用户主力机是 5600X", MemoryKind::Fact)
        .with_title("硬件")
        .with_tags(["硬件", "amd"])
        .with_source("user:explicit")
        .with_importance(0.83);
    b.add(&m).unwrap();

    let back = b.get(&m.id).unwrap().expect("应能读回");
    assert_eq!(back.id, m.id, "[{name}] id");
    assert_eq!(back.content, m.content, "[{name}] content");
    assert_eq!(back.kind, m.kind, "[{name}] kind");
    assert_eq!(back.title, m.title, "[{name}] title");
    assert_eq!(back.tags, m.tags, "[{name}] tags");
    assert_eq!(back.source, m.source, "[{name}] source");
    assert!((back.importance - 0.83).abs() < 1e-6, "[{name}] importance");
    assert_eq!(back.created_at, m.created_at, "[{name}] created_at");
    assert_eq!(back.hit_count, 0, "[{name}] hit_count");
    assert!(back.superseded_by.is_none(), "[{name}] superseded_by");
    assert!(back.doc_id.is_none(), "[{name}] doc_id");
    assert_eq!(b.count().unwrap(), 1, "[{name}] count");
}

fn add_is_upsert_and_keeps_created_at(b: &Arc<dyn MemoryBackend>, name: &str) {
    let m = Memory::new("原始内容", MemoryKind::Event);
    b.add(&m).unwrap();
    let created = m.created_at;

    let mut edited = m.clone();
    edited.content = "改过的内容".into();
    edited.updated_at = created + 200;
    edited.importance = 0.9;
    b.add(&edited).unwrap();

    assert_eq!(b.count().unwrap(), 1, "[{name}] 同 id 覆盖不该多出一条");
    let back = b.get(&m.id).unwrap().unwrap();
    assert_eq!(back.created_at, created, "[{name}] created_at 被 upsert 改写了");
    assert_eq!(back.content, "改过的内容", "[{name}] 内容应更新");
    assert_eq!(back.updated_at, created + 200, "[{name}] updated_at 应更新");
    assert!((back.importance - 0.9).abs() < 1e-6, "[{name}] importance 应更新");
}

fn add_rejects_dirty_records(b: &Arc<dyn MemoryBackend>, name: &str) {
    let mut bad = Memory::new("x", MemoryKind::Fact);
    bad.content = "   ".into();
    assert!(b.add(&bad).is_err(), "[{name}] 空 content 应被拒");

    let mut bad_imp = Memory::new("x", MemoryKind::Fact);
    bad_imp.importance = 1.7;
    assert!(b.add(&bad_imp).is_err(), "[{name}] 越界 importance 应被拒");

    assert_eq!(b.count().unwrap(), 0, "[{name}] 脏数据不该入库");
}

fn get_missing_is_none(b: &Arc<dyn MemoryBackend>, name: &str) {
    assert!(
        b.get("不存在的-id").unwrap().is_none(),
        "[{name}] 缺记录应是 Ok(None) 而不是 Err"
    );
}

fn delete_reports_presence(b: &Arc<dyn MemoryBackend>, name: &str) {
    let m = Memory::new("x", MemoryKind::Fact);
    b.add(&m).unwrap();
    assert!(b.delete(&m.id).unwrap(), "[{name}] 首次删除应报 true");
    assert!(!b.delete(&m.id).unwrap(), "[{name}] 重复删除应报 false");
    assert!(b.get(&m.id).unwrap().is_none(), "[{name}] 删完应读不到");
}

fn list_all_orders_by_time_desc(b: &Arc<dyn MemoryBackend>, name: &str) {
    let mut old = Memory::new("老", MemoryKind::Fact);
    old.created_at = 1_000;
    old.updated_at = 1_000;
    let mut mid = Memory::new("中", MemoryKind::Fact);
    mid.created_at = 2_000;
    mid.updated_at = 2_000;
    let mut new = Memory::new("新", MemoryKind::Fact);
    new.created_at = 3_000;
    new.updated_at = 3_000;

    // 故意乱序写入：排序必须由后端负责，不能靠插入顺序。
    for m in [&mid, &old, &new] {
        b.add(m).unwrap();
    }

    let out = b.list_all().unwrap();
    let contents: Vec<&str> = out.iter().map(|m| m.content.as_str()).collect();
    assert_eq!(contents, vec!["新", "中", "老"], "[{name}] list_all 排序");
}

fn search_matches_substrings_and_ranks(b: &Arc<dyn MemoryBackend>, name: &str) {
    let mut a = Memory::new("主板 X570", MemoryKind::Fact);
    // 标题也含关键词，才能拿到「正文 2 分 + 标题 1 分」。
    // 标题若写「硬件」，a 和 bm 就同分（都是 2），排序只能靠时间 ——
    // 那样这个用例就测不出「按相关度排序」这件事了。
    a.title = "主板笔记".into();
    a.created_at = 1_000;
    a.updated_at = 1_000;
    let mut bm = Memory::new("主板", MemoryKind::Fact);
    bm.created_at = 5_000;
    bm.updated_at = 5_000;
    let irr = Memory::new("无关内容", MemoryKind::Fact);

    for m in [&a, &bm, &irr] {
        b.add(m).unwrap();
    }

    // 大小写不敏感（用 ASCII 词验证，中文没有大小写）
    let mut tagged = Memory::new("Rust 内核", MemoryKind::Fact);
    tagged.created_at = 7_000;
    tagged.updated_at = 7_000;
    b.add(&tagged).unwrap();
    assert_eq!(
        b.search(&SearchQuery::new("rust")).unwrap().len(),
        1,
        "[{name}] 关键词匹配应大小写不敏感"
    );

    let out = b.search(&SearchQuery::new("主板")).unwrap();
    assert_eq!(out.len(), 2, "[{name}] 应只命中两条");
    assert_eq!(out[0].id, a.id, "[{name}] 正文+标题双命中应排前面");
    assert_eq!(out[1].id, bm.id, "[{name}] 次之");
}

fn search_requires_all_terms(b: &Arc<dyn MemoryBackend>, name: &str) {
    let a = Memory::new("rust 内核", MemoryKind::Fact);
    let bm = Memory::new("rust 内核 存储", MemoryKind::Fact);
    b.add(&a).unwrap();
    b.add(&bm).unwrap();

    let out = b.search(&SearchQuery::new("rust 存储")).unwrap();
    assert_eq!(out.len(), 1, "[{name}] AND 语义：两个词都得命中");
    assert_eq!(out[0].id, bm.id, "[{name}] 只有含两词的记录应留下");
}

fn search_filters_kind_and_superseded(b: &Arc<dyn MemoryBackend>, name: &str) {
    let fact = Memory::new("甲", MemoryKind::Fact);
    let task = Memory::new("甲任务", MemoryKind::Task);
    let mut dead = Memory::new("甲旧结论", MemoryKind::Fact);
    dead.superseded_by = Some("别的-id".into());
    for m in [&fact, &task, &dead] {
        b.add(m).unwrap();
    }

    let only_fact = b
        .search(&SearchQuery::new("甲").with_kind(MemoryKind::Fact))
        .unwrap();
    assert_eq!(only_fact.len(), 1, "[{name}] 类型过滤");
    assert_eq!(only_fact[0].id, fact.id, "[{name}] 留下的应是 fact");

    let with_dead = b
        .search(&SearchQuery::new("甲").with_superseded(true))
        .unwrap();
    assert_eq!(with_dead.len(), 3, "[{name}] 显式要求时被取代的也要出现");

    let default_view = b.search(&SearchQuery::new("甲")).unwrap();
    assert_eq!(default_view.len(), 2, "[{name}] 默认应排除被取代条目");
    assert!(
        default_view.iter().all(|m| !m.is_superseded()),
        "[{name}] 默认结果里不该有被取代条目"
    );
}

fn search_pages_after_sorting(b: &Arc<dyn MemoryBackend>, name: &str) {
    for (i, created) in [1_000i64, 2_000, 3_000, 4_000].iter().enumerate() {
        let mut m = Memory::new(format!("条目{i}"), MemoryKind::Fact);
        m.created_at = *created;
        m.updated_at = *created;
        b.add(&m).unwrap();
    }

    // 空关键词 = 不过滤，退化成按时间倒序的列举
    let all = b.search(&SearchQuery::new("").with_limit(10)).unwrap();
    let order: Vec<&str> = all.iter().map(|m| m.content.as_str()).collect();
    assert_eq!(
        order,
        vec!["条目3", "条目2", "条目1", "条目0"],
        "[{name}] 空关键词应退化成时间倒序"
    );

    let page2 = b
        .search(&SearchQuery::new("").with_offset(1).with_limit(2))
        .unwrap();
    let ids: Vec<&str> = page2.iter().map(|m| m.content.as_str()).collect();
    assert_eq!(ids, vec!["条目2", "条目1"], "[{name}] 翻页应在排序之后");
}

fn search_with_zero_limit_is_empty(b: &Arc<dyn MemoryBackend>, name: &str) {
    b.add(&Memory::new("x", MemoryKind::Fact)).unwrap();
    assert!(
        b.search(&SearchQuery::new("").with_limit(0))
            .unwrap()
            .is_empty(),
        "[{name}] limit=0 不该等于全量"
    );
}

fn decay_follows_shared_formula(b: &Arc<dyn MemoryBackend>, name: &str) {
    let policy = DecayPolicy::default();
    let mut m = Memory::new("会被衰减的", MemoryKind::Event).with_importance(0.8);
    m.created_at = 1_000_000;
    m.updated_at = 1_000_000;
    b.add(&m).unwrap();

    let two_halves = 1_000_000 + policy.half_life_ms * 2;
    let changed = b.decay(two_halves).unwrap();
    assert_eq!(changed, 1, "[{name}] 应报改动 1 条");

    let back = b.get(&m.id).unwrap().unwrap();
    let expected = decayed_importance(&m, two_halves, &policy);
    assert!(
        (back.importance - expected).abs() < 1e-5,
        "[{name}] 衰减值应与共享公式一致：期望 {expected}，实际 {}",
        back.importance
    );
    assert!(
        (back.importance - 0.2).abs() < 1e-4,
        "[{name}] 两个半衰期后应剩四分之一，实际 {}",
        back.importance
    );
    assert_eq!(
        back.updated_at, m.updated_at,
        "[{name}] 衰减不是内容修改，updated_at 不该变"
    );
    assert_eq!(back.created_at, m.created_at, "[{name}] created_at 更不该变");

    // 时间没走时再调一次：只会继续下降（不是幂等，见 apply_decay 文档）。
    // 契约钉住的是「单调不增」，而不是「重复调用无变化」——
    // 后者要求 schema 里多一列基准锚点，与「不改现有 SQL」冲突。
    let changed_again = b.decay(two_halves).unwrap();
    assert!(
        changed_again <= 1,
        "[{name}] 重复衰减不应凭空改动多条，实际 {changed_again}"
    );
    let after = b.get(&m.id).unwrap().unwrap().importance;
    assert!(
        after <= back.importance + 1e-6,
        "[{name}] 衰减必须单调不增：{} -> {}",
        back.importance,
        after
    );
}

fn capabilities_are_self_consistent(b: &Arc<dyn MemoryBackend>, name: &str) {
    let caps: BackendCapabilities = b.capabilities();
    // 契约能查的是一个方向：报了全文检索，就必须真的能命中词中间的片段。
    // 反过来（没报）不检查 —— 那是保守，不是错误。
    let m = Memory::new("前缀很深的关键词", MemoryKind::Fact);
    b.add(&m).unwrap();
    if caps.full_text_search {
        assert_eq!(
            b.search(&SearchQuery::new("很深")).unwrap().len(),
            1,
            "[{name}] 自报支持全文检索，却命不中正文中间的片段"
        );
    }
}

// ---------------------------------------------------------------------------
// 归属契约（两个后端必须给出相同结论）
// ---------------------------------------------------------------------------

/// 归属三列写入 → 读回逐字段一致；`Some(Global)` 归一成 `None`。
fn owner_roundtrips_through_storage(b: &Arc<dyn MemoryBackend>, name: &str) {
    let private = Memory::new("A 的私房话", MemoryKind::Pref)
        .with_owner(Some(MemoryOwner::private("usr_a")));
    b.add(&private).unwrap();
    let back = b.get(&private.id).unwrap().unwrap();
    assert_eq!(back.owner, private.owner, "[{name}] private 归属应逐字读回");

    let grouped = Memory::new("A 群的事", MemoryKind::Event)
        .with_owner(Some(MemoryOwner::in_group("grp_1")));
    b.add(&grouped).unwrap();
    assert_eq!(b.get(&grouped.id).unwrap().unwrap().owner, grouped.owner, "[{name}] group 归属");

    // 群 + 发言人：**两个维度都有**。这是混合维度的核心用例。
    let attributed = Memory::new("A 在群里说的话", MemoryKind::Event)
        .with_owner(Some(MemoryOwner::group_by("grp_1", "usr_a")));
    b.add(&attributed).unwrap();
    let back = b.get(&attributed.id).unwrap().unwrap();
    let o = back.owner.as_ref().expect("群+发言人必须有归属");
    assert_eq!(o.user.as_deref(), Some("usr_a"), "[{name}] 个人维度丢了");
    assert_eq!(o.groups, vec!["grp_1".to_string()], "[{name}] 群维度丢了");
    assert!(
        !o.is_global(),
        "[{name}] 带维度的归属不该被判成全局"
    );

    // 多群共知：一个 user + 多个 groups，读回来逐字一致（含排序）
    let multi = Memory::new("A 在 A群和B群都说过", MemoryKind::Event)
        .with_owner(Some(MemoryOwner::in_groups(
            ["grp_b", "grp_a"],
            Some("usr_a".into()),
        )));
    b.add(&multi).unwrap();
    let back = b.get(&multi.id).unwrap().unwrap();
    assert_eq!(
        back.owner.as_ref().unwrap().groups,
        vec!["grp_a".to_string(), "grp_b".to_string()],
        "[{name}] 多群维度应去重排序后逐字读回"
    );
    assert_eq!(
        back.owner, multi.owner,
        "[{name}] 混合维度写入 → 读回必须逐字段一致"
    );

    // `Some(两维都空)` 必须归一成 `None`（唯一规范形式）
    let global = Memory::new("人设", MemoryKind::Fact)
        .with_owner(Some(MemoryOwner::global()));
    assert!(global.owner.is_none(), "with_owner(global) 应归一成 None");
    b.add(&global).unwrap();
    assert!(
        b.get(&global.id).unwrap().unwrap().owner.is_none(),
        "[{name}] 全局记忆读回必须是 None，不能是 Some(空)"
    );
}

/// `owner: None` 的写入/检索与改造前**逐字一致**。
///
/// 这是「向后兼容」的机器可验证形式：不比对代码，比对**结果**。
fn owner_none_is_byte_identical_to_legacy(b: &Arc<dyn MemoryBackend>, name: &str) {
    // 一组覆盖过滤/打分/排序/翻页/软删除的查询，全部不带 owner。
    let mut a = Memory::new("主板 X570", MemoryKind::Fact);
    a.id = "legacy-a".into();
    a.created_at = 1_000;
    a.updated_at = 1_000;
    // 标题也含关键词 → 正文 2 + 标题 1 = 3 分，才能压过只正文命中的 b。
    // 若标题写成「硬件」，a 与 b 同分（都是 2），排序就只剩时间一级 ——
    // 这个用例也就测不出「相关性优先」了。
    a.title = "主板笔记".into();
    let mut bm = Memory::new("主板", MemoryKind::Pref);
    bm.id = "legacy-b".into();
    bm.created_at = 5_000;
    bm.updated_at = 5_000;
    let mut dead = Memory::new("主板 旧结论", MemoryKind::Fact);
    dead.id = "legacy-dead".into();
    dead.created_at = 3_000;
    dead.updated_at = 3_000;
    dead.superseded_by = Some("legacy-b".into());
    for m in [&a, &bm, &dead] {
        b.add(m).unwrap();
    }

    let ids = |q: SearchQuery| -> Vec<String> {
        b.search(&q).unwrap().into_iter().map(|m| m.id).collect()
    };

    // 这四条预期值与改造前的实现完全相同（改造前没有 owner 这个概念，
    // 于是「按得分 → 时间 → id」三级的输出就是这四条）。
    assert_eq!(
        ids(SearchQuery::new("主板").with_limit(10)),
        vec!["legacy-a", "legacy-b"],
        "[{name}] 默认检索（排除软删除）结果变了"
    );
    assert_eq!(
        ids(SearchQuery::new("主板").with_limit(10).with_superseded(true)),
        vec!["legacy-a", "legacy-b", "legacy-dead"],
        "[{name}] 含软删除的检索结果变了"
    );
    assert_eq!(
        ids(SearchQuery::new("").with_limit(10)),
        vec!["legacy-b", "legacy-a"],
        "[{name}] 空关键词（时间倒序）结果变了"
    );
    assert_eq!(
        ids(SearchQuery::new("").with_offset(1).with_limit(1)),
        vec!["legacy-a"],
        "[{name}] 翻页结果变了"
    );
    assert_eq!(
        ids(SearchQuery::new("主板").with_kind(MemoryKind::Pref).with_limit(10)),
        vec!["legacy-b"],
        "[{name}] 类型过滤结果变了"
    );

    // 显式传 `owner: None` 与不传，必须一模一样（不是「差不多」）。
    let with_explicit_none = ids(
        SearchQuery::new("主板")
            .with_limit(10)
            .with_owner(None),
    );
    assert_eq!(
        with_explicit_none,
        vec!["legacy-a", "legacy-b"],
        "[{name}] with_owner(None) 不该改变任何东西"
    );

    // `OwnerFilter::default()` 的语义是「私聊、没有用户、没有群」——
    // 那会挡掉 private/group 记忆，但**不该**挡掉任何 owner:None 的：
    // 它们全是全局。这条断言防止「过滤器一开就什么都不返回」。
    let filtered = ids(
        SearchQuery::new("主板")
            .with_limit(10)
            .with_owner(Some(OwnerFilter::default())),
    );
    assert_eq!(
        filtered,
        vec!["legacy-a", "legacy-b"],
        "[{name}] 空过滤器仍应看见全部全局记忆"
    );
}

/// **隐私边界**：A 的私聊记忆，B 一条都看不到。
///
/// 这是整个功能最重要的一条断言。写法刻意「贪心」——
/// 把所有可能泄漏的查询形态都试一遍，而不是只试一条。
fn owner_filter_hides_other_peoples_private(b: &Arc<dyn MemoryBackend>, name: &str) {
    const A: &str = "usr_alice";
    const B: &str = "usr_bob";

    let a_private = Memory::new("A 的手机号是 138xxxx", MemoryKind::Fact)
        .with_owner(Some(MemoryOwner::private(A)));
    let b_private = Memory::new("B 的手机号是 139xxxx", MemoryKind::Fact)
        .with_owner(Some(MemoryOwner::private(B)));
    let shared = Memory::new("人设：说话简洁", MemoryKind::Pref);
    for m in [&a_private, &b_private, &shared] {
        b.add(m).unwrap();
    }

    let visible_to = |user: &str| -> Vec<String> {
        b.search(
            &SearchQuery::new("手机号")
                .with_limit(10)
                .with_superseded(true)
                .with_owner(Some(OwnerFilter::private(user))),
        )
        .unwrap()
        .into_iter()
        .map(|m| m.id)
        .collect()
    };

    let b_sees = visible_to(B);
    assert!(
        !b_sees.contains(&a_private.id),
        "[{name}] 隐私事故：B 看见了 A 的私聊记忆 {b_sees:?}"
    );
    assert_eq!(b_sees, vec![b_private.id.clone()], "[{name}] B 只该看见自己的");

    let a_sees = visible_to(A);
    assert!(!a_sees.contains(&b_private.id), "[{name}] A 看见了 B 的私聊");
    assert_eq!(a_sees, vec![a_private.id.clone()]);

    // 全局记忆对谁都可见 —— 包括「不知道是谁」的请求（`OwnerFilter::default()`）。
    let anonymous = b
        .search(
            &SearchQuery::new("人设")
                .with_limit(10)
                .with_owner(Some(OwnerFilter::default())),
        )
        .unwrap();
    assert_eq!(anonymous.len(), 1, "[{name}] 全局记忆不该被归属过滤挡掉");
    assert_eq!(anonymous[0].id, shared.id);

    // 群聊场景：**别人**的私聊记忆不可见。这是硬边界。
    let in_group_other = b
        .search(
            &SearchQuery::new("手机号")
                .with_limit(10)
                .with_owner(Some(OwnerFilter::in_group("grp_x").with_user(A))),
        )
        .unwrap();
    assert!(
        in_group_other.iter().all(|m| m.id != b_private.id),
        "[{name}] 群聊里看见了 B 的私聊记忆: {in_group_other:?}"
    );

    // 群聊场景下**自己的**私聊记忆是可见的（档位 2，见文档的取舍说明）。
    // 这不是泄漏 —— 它是「同一个人」，但确实意味着在群里说话时
    // 模型掌握着你的私房话。这条断言把该行为钉死，避免它被当成 bug 改掉，
    // 或者反过来在没意识到的时候被放宽。
    let in_group_self = b
        .search(
            &SearchQuery::new("手机号")
                .with_limit(10)
                .with_owner(Some(OwnerFilter::in_group("grp_x").with_user(A))),
        )
        .unwrap();
    assert_eq!(
        in_group_self.iter().map(|m| m.id.as_str()).collect::<Vec<_>>(),
        vec![a_private.id.as_str()],
        "[{name}] 群聊里自己的私聊记忆应是可见的（档位 2）"
    );

    // 群聊里**没有** user（不知道谁在说话）时，一条私聊记忆都不该出现。
    let in_group_anon = b
        .search(
            &SearchQuery::new("手机号")
                .with_limit(10)
                .with_owner(Some(OwnerFilter::in_group("grp_x"))),
        )
        .unwrap();
    assert!(
        in_group_anon.is_empty(),
        "[{name}] 不知道说话人时不该放出任何私聊记忆: {in_group_anon:?}"
    );

    // 空文本（退化成列举）也不能泄漏 —— 过滤发生在打分之前，
    // 但这条断言防止有人把过滤塞进 `match_score` 里而漏掉空查询分支。
    let all_for_b = b
        .search(
            &SearchQuery::new("")
                .with_limit(50)
                .with_owner(Some(OwnerFilter::private(B))),
        )
        .unwrap();
    assert!(
        all_for_b.iter().all(|m| m.id != a_private.id),
        "[{name}] 空关键词检索泄漏了 A 的私聊"
    );
}

/// 分层累加：私聊 = 全局 + 本人私聊 + 参与过的群；群聊 = 全局 + 本群。
fn owner_filter_is_layered_by_context(b: &Arc<dyn MemoryBackend>, name: &str) {
    const ME: &str = "usr_me";
    const OTHER: &str = "usr_other";

    let global = Memory::new("通用事实 rust", MemoryKind::Fact);
    let mine = Memory::new("我的私事 rust", MemoryKind::Fact)
        .with_owner(Some(MemoryOwner::private(ME)));
    let my_group_1 = Memory::new("群1 的事 rust", MemoryKind::Event)
        .with_owner(Some(MemoryOwner::in_group("grp_1")));
    let my_group_2 = Memory::new("群2 的事 rust", MemoryKind::Event)
        .with_owner(Some(MemoryOwner::in_group("grp_2")));
    let not_my_group = Memory::new("别人的群 rust", MemoryKind::Event)
        .with_owner(Some(MemoryOwner::in_group("grp_9")));
    let others_private = Memory::new("别人的私事 rust", MemoryKind::Fact)
        .with_owner(Some(MemoryOwner::private(OTHER)));

    for m in [&global, &my_group_1, &my_group_2, &not_my_group, &others_private] {
        b.add(m).unwrap();
    }
    b.add(&mine).unwrap();

    let ids = |f: OwnerFilter| -> Vec<String> {
        b.search(&SearchQuery::new("rust").with_limit(20).with_owner(Some(f)))
            .unwrap()
            .into_iter()
            .map(|m| m.id)
            .collect()
    };

    // 私聊：全局 + 我的私聊 + 我参与过的两个群；不含别人的群、不含别人的私聊。
    let private = ids(OwnerFilter::private(ME).with_groups(["grp_1", "grp_2"]));
    for expected in [&global.id, &mine.id, &my_group_1.id, &my_group_2.id] {
        assert!(private.contains(expected), "[{name}] 私聊漏了 {expected}: {private:?}");
    }
    assert!(
        !private.contains(&not_my_group.id),
        "[{name}] 私聊看见了没参与的群: {private:?}"
    );
    assert!(
        !private.contains(&others_private.id),
        "[{name}] 私聊看见了别人的私聊: {private:?}"
    );
    assert_eq!(private.len(), 4);

    // 群聊 grp_1：全局 + grp_1 的事 + **自己的**私聊记忆（档位 2）。
    let group = ids(OwnerFilter::in_group("grp_1").with_user(ME));
    assert_eq!(group.len(), 3, "[{name}] 群聊可见集合不对: {group:?}");
    assert!(group.contains(&global.id));
    assert!(group.contains(&my_group_1.id));
    assert!(
        group.contains(&mine.id),
        "[{name}] 群聊里自己的私聊记忆是可见的（档位 2）"
    );
    assert!(!group.contains(&my_group_2.id), "[{name}] 群聊看见了别的群");
    assert!(!group.contains(&others_private.id), "[{name}] 群聊看见了别人的私聊");

    // 私聊但 `groups` 为空：只能看见全局 + 自己的私聊。
    // 这是「参与关系没查到」时的**安全降级**：少看见，不是多看见。
    let no_groups = ids(OwnerFilter::private(ME));
    assert_eq!(no_groups.len(), 2, "[{name}] 空群列表应降级成 全局+私聊: {no_groups:?}");
    assert!(no_groups.contains(&global.id) && no_groups.contains(&mine.id));
}

/// 档位**只**在得分打平时起作用；相关性永远优先。
fn owner_tier_never_overrides_relevance(b: &Arc<dyn MemoryBackend>, name: &str) {
    const ME: &str = "usr_me";

    // 全局记忆：正文 + 标题都命中 → 3 分
    let mut global = Memory::new("主板 X570", MemoryKind::Fact);
    global.id = "t-global".into();
    global.title = "主板".into();
    global.created_at = 1_000;
    global.updated_at = 1_000;

    // 我的私聊记忆：只正文命中「主板」→ 2 分
    let mut mine = Memory::new("记一下主板", MemoryKind::Fact)
        .with_owner(Some(MemoryOwner::private(ME)));
    mine.id = "t-mine".into();
    mine.created_at = 9_000;
    mine.updated_at = 9_000;

    for m in [&global, &mine] {
        b.add(m).unwrap();
    }

    let out = b
        .search(
            &SearchQuery::new("主板")
                .with_limit(10)
                .with_owner(Some(OwnerFilter::private(ME))),
        )
        .unwrap();
    let ids: Vec<&str> = out.iter().map(|m| m.id.as_str()).collect();
    assert_eq!(
        ids,
        vec!["t-global", "t-mine"],
        "[{name}] 档位压过了相关性：3 分的全局记忆被 2 分的私聊记忆挤到后面"
    );

    // 反过来：得分相同（都只正文命中）时，档位高的赢 —— 而且是**现在赢**，
    // 即便全局记忆更新。这条是「档位真的生效」的正向证据。
    let mut global2 = Memory::new("显卡", MemoryKind::Fact);
    global2.id = "t-global2".into();
    global2.created_at = 99_000;
    global2.updated_at = 99_000;
    let mut mine2 = Memory::new("显卡", MemoryKind::Fact)
        .with_owner(Some(MemoryOwner::private(ME)));
    mine2.id = "t-mine2".into();
    mine2.created_at = 1_000;
    mine2.updated_at = 1_000;
    for m in [&global2, &mine2] {
        b.add(m).unwrap();
    }

    let out = b
        .search(
            &SearchQuery::new("显卡")
                .with_limit(10)
                .with_owner(Some(OwnerFilter::private(ME))),
        )
        .unwrap();
    let ids: Vec<&str> = out.iter().map(|m| m.id.as_str()).collect();
    assert_eq!(
        ids,
        vec!["t-mine2", "t-global2"],
        "[{name}] 同分时高档位应赢（哪怕全局记忆更新）"
    );
}

/// `origin` 写入 → 读回；老数据（没 origin）读回是 `None`。
fn origin_roundtrips_and_is_absent_for_legacy(b: &Arc<dyn MemoryBackend>, name: &str) {
    let with_origin = Memory::new("A 群提过的事", MemoryKind::Event)
        .with_origin(Some(MemoryOrigin::qq().with_group_name("A群")));
    b.add(&with_origin).unwrap();
    let back = b.get(&with_origin.id).unwrap().unwrap();
    assert_eq!(
        back.origin.as_ref().and_then(|o| o.platform.as_deref()),
        Some("qq"),
        "[{name}] origin.platform"
    );
    assert_eq!(
        back.origin.as_ref().and_then(|o| o.group_name.as_deref()),
        Some("A群"),
        "[{name}] origin.group_name"
    );

    // 空 origin 对象 = 不知道来源 = `None`（唯一规范形式）
    let blank = Memory::new("x", MemoryKind::Fact)
        .with_origin(Some(MemoryOrigin::default()));
    assert!(blank.origin.is_none(), "空 origin 应归一成 None");
    b.add(&blank).unwrap();
    assert!(b.get(&blank.id).unwrap().unwrap().origin.is_none(), "[{name}] 空 origin 读回");

    // 老数据：从来不设 origin
    let legacy = Memory::new("老数据", MemoryKind::Fact);
    b.add(&legacy).unwrap();
    assert!(
        b.get(&legacy.id).unwrap().unwrap().origin.is_none(),
        "[{name}] 老数据 origin 必须是 None"
    );
}

/// 归属里**自相矛盾的维度值**必须在写入时被拒（不是读出来再说）。
///
/// # 语义变了（v1 → v2）
///
/// v1 的非法形态是「作用域与字段不匹配」（`Private` 但没有 user）。
/// 混合维度下「只有人」「只有群」「两者都有」「两者都空（= 全局）」
/// **全都合法** —— 唯一非法的是**维度值本身为空**：
/// 一条 `user = Some("")` 的记忆匹配不到任何人，只要有哪条查询
/// 把「匹配不上」写成「不限制」，它立刻变成全局可见。
fn owner_dirty_records_are_rejected(b: &Arc<dyn MemoryBackend>, name: &str) {
    // user 是空串
    let mut blank_user = Memory::new("x", MemoryKind::Fact);
    blank_user.owner = Some(MemoryOwner {
        user: Some("   ".into()),
        groups: Vec::new(),
    });
    assert!(b.add(&blank_user).is_err(), "[{name}] owner.user 是空白串应被拒");

    // groups 里有空串（会变成一条匹配不上任何群的记忆）
    let mut blank_group = Memory::new("x", MemoryKind::Fact);
    blank_group.owner = Some(MemoryOwner {
        user: Some("usr_a".into()),
        groups: vec!["grp_1".into(), "  ".into()],
    });
    assert!(
        b.add(&blank_group).is_err(),
        "[{name}] owner.groups 里的空串应被拒"
    );

    // 反过来：两维都空**不是**脏数据（它等价于全局，虽然规范形式是 None）
    let mut both_empty = Memory::new("x", MemoryKind::Fact);
    both_empty.owner = Some(MemoryOwner::default());
    assert!(
        b.add(&both_empty).is_ok(),
        "[{name}] 两维都空等价于全局，不该被当脏数据拒绝"
    );
    // 但读回来必须是规范形式 None —— 这是「读回跟写进一样」的落点。
    assert!(
        b.get(&both_empty.id).unwrap().unwrap().owner.is_none(),
        "[{name}] 两维都空应归一成 None"
    );

    // 只有群、没有 user 完全合法（旧模型里就是 group 作用域）
    let group_only = Memory::new("只属于群", MemoryKind::Event)
        .with_owner(Some(MemoryOwner::in_group("grp_1")));
    assert!(b.add(&group_only).is_ok(), "[{name}] 只有群维度是合法的");
    // 只有 user、没有群也完全合法（旧模型里的 private）
    let user_only = Memory::new("只属于人", MemoryKind::Pref)
        .with_owner(Some(MemoryOwner::private("usr_a")));
    assert!(b.add(&user_only).is_ok(), "[{name}] 只有个人维度是合法的");
}

// ---------------------------------------------------------------------------
// 混合维度可见性契约
// ---------------------------------------------------------------------------

/// **混合维度**：一条记忆同时有 `user` 和 `groups` 时，
/// 任一一维命中即可见，两维都命中时取**较高**档位。
///
/// 这是 v1 → v2 最核心的语义变化。v1 里「群 + 发言人」是 `scope=Group`，
/// 检索**只按群匹配**，`user` 纯粹是记录；v2 里两维都参与判定。
fn mixed_dimension_visibility(b: &Arc<dyn MemoryBackend>, name: &str) {
    const ZHANG: &str = "usr_zhang";
    const LI: &str = "usr_li";

    // 张三在 A 群说过的事：两维都有
    let mut in_a = Memory::new("张三在 A 群说他下月换工作 rust", MemoryKind::Event)
        .with_owner(Some(MemoryOwner::group_by("grp_a", ZHANG)));
    in_a.id = "mixed-a".into();
    in_a.created_at = 1_000;
    in_a.updated_at = 1_000;

    // 张三在 A、B 两个群都说过的事
    let mut in_ab = Memory::new("张三在 A/B 群都提过他对花生过敏 rust", MemoryKind::Fact)
        .with_owner(Some(MemoryOwner::in_groups(
            ["grp_a", "grp_b"],
            Some(ZHANG.into()),
        )));
    in_ab.id = "mixed-ab".into();
    in_ab.created_at = 2_000;
    in_ab.updated_at = 2_000;

    // 纯群维度（v1 里的 group 作用域）
    let mut group_only = Memory::new("A 群的规矩：周五不加班 rust", MemoryKind::Fact)
        .with_owner(Some(MemoryOwner::in_group("grp_a")));
    group_only.id = "mixed-g".into();
    group_only.created_at = 3_000;
    group_only.updated_at = 3_000;

    for m in [&in_a, &in_ab, &group_only] {
        b.add(m).unwrap();
    }

    let ids = |f: OwnerFilter| -> Vec<String> {
        b.search(&SearchQuery::new("rust").with_limit(20).with_owner(Some(f)))
            .unwrap()
            .into_iter()
            .map(|m| m.id)
            .collect()
    };

    // ---- 群聊 A，说话人是张三：三条都该可见，且都是 Current（3）----
    let out = b
        .search(
            &SearchQuery::new("rust")
                .with_limit(20)
                .with_owner(Some(OwnerFilter::in_group("grp_a").with_user(ZHANG))),
        )
        .unwrap();
    let seen: Vec<&str> = out.iter().map(|m| m.id.as_str()).collect();
    assert_eq!(seen.len(), 3, "[{name}] A 群里应看见三条: {seen:?}");
    for m in &out {
        assert_eq!(
            OwnerFilter::in_group("grp_a").with_user(ZHANG).tier_of(m),
            Some(crate::store::OwnerTier::Current),
            "[{name}] A 群里三条都该是当前场景档: {}",
            m.id
        );
    }

    // ---- 群聊 A，说话人是李四：混合维度的两条仍然可见（群维度命中），
    //      但**个人维度不贡献** —— 档位仍是 3（群维度给的），
    //      而「张三的事」这个隐私语义由 brain 层的决议处理，不是可见性。
    let as_li = ids(OwnerFilter::in_group("grp_a").with_user(LI));
    assert_eq!(
        as_li.len(),
        3,
        "[{name}] A 群里其他成员也该看见群维度命中的记忆: {as_li:?}"
    );

    // ---- 群聊 B，说话人是李四：只有 in_ab 的群维度命中 ----
    let in_b = ids(OwnerFilter::in_group("grp_b").with_user(LI));
    assert_eq!(
        in_b,
        vec!["mixed-ab".to_string()],
        "[{name}] B 群只该看见多群共知的那一条: {in_b:?}"
    );

    // ---- 私聊张三，参与过 A：三条都该可见（个人维度给 Current，
    //      群维度给 Secondary，取 max）----
    let private_zhang = ids(OwnerFilter::private(ZHANG).with_groups(["grp_a"]));
    assert_eq!(
        private_zhang.len(),
        3,
        "[{name}] 私聊张三应看见自己的 + 参与过的群的: {private_zhang:?}"
    );
    // 带个人维度的两条是 Current（3），纯群那条是 Secondary（2）
    let f = OwnerFilter::private(ZHANG).with_groups(["grp_a"]);
    assert_eq!(
        f.tier_of(b.get("mixed-a").unwrap().as_ref().unwrap()),
        Some(crate::store::OwnerTier::Current),
        "[{name}] 自己的个人维度在私聊里应是当前场景档"
    );
    assert_eq!(
        f.tier_of(b.get("mixed-g").unwrap().as_ref().unwrap()),
        Some(crate::store::OwnerTier::Secondary),
        "[{name}] 参与过的群的记忆在私聊里是跨场景档"
    );

    // ---- 私聊李四，参与过 A：混合维度那两条**可见**（群维度命中：
    //      群里共知的事，群成员当然知道）。但档位是 Secondary（2），
    //      不是 Current —— 它不是「李四自己的事」。
    //
    //      这里刻意说清分层：**可见性**回答「这件事他本来知不知道」，
    //      **群聊隐私决议**（brain 层）回答「模型能不能当众说出来」。
    //      前者在这里，后者在 `memory::privacy`。把两者混在一处，
    //      要么该知道的不知道（AI 在群里装傻），要么不该说出口的说了。
    let private_li = ids(OwnerFilter::private(LI).with_groups(["grp_a"]));
    assert!(
        private_li.contains(&"mixed-g".to_string()),
        "[{name}] 纯群记忆对参与过该群的人应可见: {private_li:?}"
    );
    let f_li = OwnerFilter::private(LI).with_groups(["grp_a"]);
    assert_eq!(
        f_li.tier_of(b.get("mixed-a").unwrap().as_ref().unwrap()),
        Some(crate::store::OwnerTier::Secondary),
        "[{name}] 张三在 A 群的个人记忆对群成员是跨场景档（不是当前场景）"
    );

    // ---- 李四在私聊里，`groups` 为空：一条都看不见 ----
    let private_li_nogroup = ids(OwnerFilter::private(LI));
    assert!(
        private_li_nogroup.is_empty(),
        "[{name}] 没参与过任何群时不该看见任何群记忆: {private_li_nogroup:?}"
    );

    // ---- 群聊 **B**，说话人李四：`mixed-a` 只有 grp_a，所以不可见 ----
    //     这是「别的群的事不该在这个群冒出来」的硬边界。
    assert!(
        !ids(OwnerFilter::in_group("grp_b").with_user(LI)).contains(&"mixed-a".to_string()),
        "[{name}] 隐私事故：B 群里看见了 A 群的记忆"
    );

    // ---- **个人维度不会因为「群维度命中」而被放宽到别人身上** ----
    //     纯个人记忆（没有群维度）对任何群成员都不可见。
    let mut pure_personal = Memory::new("张三的私事 rust", MemoryKind::Pref)
        .with_owner(Some(MemoryOwner::private(ZHANG)));
    pure_personal.id = "mixed-p".into();
    pure_personal.created_at = 4_000;
    pure_personal.updated_at = 4_000;
    b.add(&pure_personal).unwrap();
    let as_li_group = ids(OwnerFilter::in_group("grp_a").with_user(LI));
    assert!(
        !as_li_group.contains(&"mixed-p".to_string()),
        "[{name}] 隐私事故：群聊里看见了别人的纯个人记忆: {as_li_group:?}"
    );
    assert!(
        !ids(OwnerFilter::private(LI).with_groups(["grp_a"])).contains(&"mixed-p".to_string()),
        "[{name}] 隐私事故：私聊里看见了别人的纯个人记忆"
    );
    assert!(
        ids(OwnerFilter::private(ZHANG)).contains(&"mixed-p".to_string()),
        "[{name}] 本人必须看得见自己的纯个人记忆"
    );
}

// ---------------------------------------------------------------------------
// 四态生命周期契约
// ---------------------------------------------------------------------------

/// 非 `Active` 的记忆默认不进检索结果。
fn lifecycle_state_filters_recall(b: &Arc<dyn MemoryBackend>, name: &str) {
    use crate::model::MemoryState;

    let active = Memory::new("活跃 rust", MemoryKind::Fact);
    let silent = Memory::new("静默 rust", MemoryKind::Fact).with_state(MemoryState::Silent);
    let disabled = Memory::new("禁用 rust", MemoryKind::Fact).with_state(MemoryState::Disabled);
    for m in [&active, &silent, &disabled] {
        b.add(m).unwrap();
    }

    let default_view = b.search(&SearchQuery::new("rust").with_limit(10)).unwrap();
    assert_eq!(
        default_view.len(),
        1,
        "[{name}] 默认检索只该看见 Active: {default_view:?}"
    );
    assert_eq!(default_view[0].id, active.id);

    // 运维路径：显式要求时三条全在
    let with_inactive = b
        .search(&SearchQuery::new("rust").with_limit(10).with_inactive(true))
        .unwrap();
    assert_eq!(
        with_inactive.len(),
        3,
        "[{name}] with_inactive(true) 应看见全部: {with_inactive:?}"
    );

    // 状态读回来必须逐字一致
    assert_eq!(
        b.get(&silent.id).unwrap().unwrap().state,
        MemoryState::Silent,
        "[{name}] Silent 状态应落库"
    );
    assert_eq!(
        b.get(&disabled.id).unwrap().unwrap().state,
        MemoryState::Disabled,
        "[{name}] Disabled 状态应落库"
    );
    // 未设状态的记忆读回来必须是 Active（老数据的行为）
    assert_eq!(
        b.get(&active.id).unwrap().unwrap().state,
        MemoryState::Active,
        "[{name}] 默认状态必须是 Active"
    );
}

/// 状态迁移：`set_state` / `state_of` 的语义。
fn lifecycle_state_transitions(b: &Arc<dyn MemoryBackend>, name: &str) {
    use crate::model::MemoryState;

    // 通过 trait 走：两个后端都必须支持
    let m = Memory::new("会被静默的", MemoryKind::Fact);
    b.add(&m).unwrap();

    // Active → Silent
    let mid = b.get(&m.id).unwrap().unwrap();
    let mut to_silent = mid.clone();
    to_silent.state = MemoryState::Silent;
    b.add(&to_silent).unwrap();
    assert_eq!(
        b.get(&m.id).unwrap().unwrap().state,
        MemoryState::Silent,
        "[{name}] 状态应能通过 add 更新"
    );

    // Silent → Disabled
    let mut to_disabled = to_silent.clone();
    to_disabled.state = MemoryState::Disabled;
    b.add(&to_disabled).unwrap();
    assert_eq!(
        b.get(&m.id).unwrap().unwrap().state,
        MemoryState::Disabled,
        "[{name}] 状态应能继续降级"
    );

    // 已是 Disabled 的记忆仍然读得出来（它没有消失）
    assert!(
        b.get(&m.id).unwrap().is_some(),
        "[{name}] Disabled 不是删除，记录必须还在"
    );
    // 但默认检索看不见它
    assert!(
        b.search(&SearchQuery::new("静默").with_limit(10))
            .unwrap()
            .is_empty(),
        "[{name}] Disabled 不该出现在默认检索里"
    );
}

/// 召回打点按**会话**去重：同一会话召回一百次只算一次。
fn lifecycle_recall_log_is_per_session(b: &Arc<dyn MemoryBackend>, name: &str) {
    let _ = b; // 这条契约不用 trait（recall_log 不在 trait 上），见下。

    // 两个后端各有同名方法（签名相同）。分别验一遍，并断言结论一致 ——
    // 这是「换后端不改变结论」的落点。
    let sq = crate::store::memory::SqliteMemoryBackend::open_in_memory().unwrap();
    let mem = crate::store::InMemoryBackend::new();

    let sqm = Memory::new("走 sqlite 的", MemoryKind::Fact);
    sq.upsert(&sqm).unwrap();
    sq.log_recall(&sqm.id, "s1", Some("usr_a"), 1_000).unwrap();
    sq.log_recall(&sqm.id, "s1", Some("usr_a"), 2_000).unwrap(); // 同一会话
    sq.log_recall(&sqm.id, "s2", Some("usr_a"), 3_000).unwrap();
    assert_eq!(
        sq.recall_session_count(&sqm.id).unwrap(),
        2,
        "[{name}] 同一会话重复召回只该算一次"
    );
    assert_eq!(
        sq.total_recall_sessions(Some("usr_a")).unwrap(),
        2,
        "[{name}] 分母按会话去重"
    );
    assert_eq!(
        sq.total_recall_sessions(Some("usr_b")).unwrap(),
        0,
        "[{name}] 别人的会话不该串进分母"
    );

    // 内存后端必须给出**同一个答案** ── 这是「换后端不改变结论」的落点
    let mm = Memory::new("走 memory 的", MemoryKind::Fact);
    mem.add(&mm).unwrap();
    mem.log_recall(&mm.id, "s1", Some("usr_a"), 1_000).unwrap();
    mem.log_recall(&mm.id, "s1", Some("usr_a"), 2_000).unwrap();
    mem.log_recall(&mm.id, "s2", Some("usr_a"), 3_000).unwrap();
    assert_eq!(
        mem.recall_session_count(&mm.id).unwrap(),
        2,
        "[{name}] 内存后端必须与 SQLite 一致"
    );
    assert_eq!(
        mem.total_recall_sessions(Some("usr_a")).unwrap(),
        2,
        "[{name}] 内存后端的分母必须与 SQLite 一致"
    );

    // prune：早于门槛的都被删
    sq.prune_recall_log(2_500).unwrap();
    assert_eq!(
        sq.recall_session_count(&sqm.id).unwrap(),
        1,
        "[{name}] prune 应删掉早于门槛的打点"
    );
}

/// `mark_used_many` 只写 `last_used_at`，不碰 `hit_count` / `last_hit_at`。
///
/// 这条区别是 lifecycle 正确性的前提：被隐私决议 omit 的记忆
/// **被用到过**（该刷新 `last_used_at`）但**没被模型看到**（不该算命中）。
fn lifecycle_mark_used_is_separate_from_hit(_b: &Arc<dyn MemoryBackend>, name: &str) {
    let sq = crate::store::memory::SqliteMemoryBackend::open_in_memory().unwrap();
    let mem = crate::store::InMemoryBackend::new();

    let sm = Memory::new("sqlite 侧", MemoryKind::Fact);
    sq.upsert(&sm).unwrap();
    sq.mark_used_many(std::slice::from_ref(&sm.id), 5_000)
        .unwrap();
    let back = sq.get(&sm.id).unwrap().unwrap();
    assert_eq!(back.last_used_at, 5_000, "[{name}] sqlite: last_used_at");
    assert_eq!(back.hit_count, 0, "[{name}] sqlite: mark_used 不该算命中");
    assert_eq!(back.last_hit_at, 0, "[{name}] sqlite: 不该动 last_hit_at");

    let mm = Memory::new("memory 侧", MemoryKind::Fact);
    mem.add(&mm).unwrap();
    mem.mark_used_many(std::slice::from_ref(&mm.id), 5_000)
        .unwrap();
    let back = mem.get(&mm.id).unwrap().unwrap();
    assert_eq!(back.last_used_at, 5_000, "[{name}] memory: last_used_at");
    assert_eq!(back.hit_count, 0, "[{name}] memory: mark_used 不该算命中");
    assert_eq!(back.last_hit_at, 0, "[{name}] memory: 不该动 last_hit_at");

    // 反过来：touch_many 只动 hit，不动 last_used_at
    sq.touch_many(std::slice::from_ref(&sm.id)).unwrap();
    let back = sq.get(&sm.id).unwrap().unwrap();
    assert_eq!(back.hit_count, 1, "[{name}] touch 应算命中");
    assert_eq!(
        back.last_used_at, 5_000,
        "[{name}] touch 不该改 last_used_at"
    );
}

/// 分辨率：**两个后端必须一致**。
///
/// # 这一条为什么必须在契约里
///
/// `resolution` 是**删除资格**的唯一依据（`Full` 永不真删）。如果
/// 两个后端对「这条记忆的分辨率是多少」有分歧，那么「换个后端」就
/// 意味着「一批记忆突然变得可删了」—— 那是最坏的一类迁移事故。
///
/// 三个断言：
///
/// 1. 写入 → 读回，三档都原样保留；
/// 2. 默认（`Memory::new`）是 `Full`；
/// 3. 未知值/缺失 → 两个后端都降级成 `Full`（保守侧）。
fn resolution_roundtrips_and_degrades_to_full(_b: &Arc<dyn MemoryBackend>, name: &str) {
    let sq = crate::store::memory::SqliteMemoryBackend::open_in_memory().unwrap();
    let mem = crate::store::InMemoryBackend::new();

    // ---- 三档 roundtrip ----
    for res in crate::model::Resolution::ALL {
        let m = Memory::new(format!("内容是 {:?} 档", res), MemoryKind::Fact).with_resolution(res);

        sq.upsert(&m).unwrap();
        let got = sq.get(&m.id).unwrap().unwrap();
        assert_eq!(got.resolution, res, "[{name}] sqlite: {res:?} 没能读回");

        mem.add(&m).unwrap();
        let got = mem.get(&m.id).unwrap().unwrap();
        assert_eq!(got.resolution, res, "[{name}] memory: {res:?} 没能读回");
    }

    // ---- 默认必须是 Full ----
    let plain = Memory::new("不设分辨率", MemoryKind::Fact);
    assert_eq!(
        plain.resolution,
        crate::model::Resolution::Full,
        "[{name}] Memory::new 的默认分辨率必须是 Full"
    );
    sq.upsert(&plain).unwrap();
    mem.add(&plain).unwrap();
    assert_eq!(
        sq.get(&plain.id).unwrap().unwrap().resolution,
        crate::model::Resolution::Full
    );
    assert_eq!(
        mem.get(&plain.id).unwrap().unwrap().resolution,
        crate::model::Resolution::Full
    );

    // ---- 归档：两边都幂等且不覆盖 ----
    assert!(sq.archive_original("arch-1", "原文", 1_000).unwrap());
    assert!(
        !sq.archive_original("arch-1", "改过的", 2_000).unwrap(),
        "[{name}] sqlite: 归档第二次必须返回 false"
    );
    assert_eq!(
        sq.original_of("arch-1").unwrap().as_deref(),
        Some("原文"),
        "[{name}] sqlite: 归档永不覆盖"
    );

    assert!(mem.archive_original("arch-1", "原文", 1_000).unwrap());
    assert!(
        !mem.archive_original("arch-1", "改过的", 2_000).unwrap(),
        "[{name}] memory: 归档第二次必须返回 false"
    );
    assert_eq!(
        mem.original_of("arch-1").unwrap().as_deref(),
        Some("原文"),
        "[{name}] memory: 归档永不覆盖"
    );

    // ---- 按分辨率筛 id：两边顺序必须一致 ----
    let mut old = Memory::new("老", MemoryKind::Fact);
    old.id = "r-old".into();
    old.created_at = 100;
    old.updated_at = 100;
    let mut new = Memory::new("新", MemoryKind::Fact);
    new.id = "r-new".into();
    new.created_at = 200;
    new.updated_at = 200;
    for m in [&old, &new] {
        sq.upsert(m).unwrap();
        mem.add(m).unwrap();
    }
    let a = sq
        .list_ids_by_resolution(crate::model::Resolution::Full, 100)
        .unwrap();
    let b = mem
        .list_ids_by_resolution(crate::model::Resolution::Full, 100)
        .unwrap();
    assert_eq!(a, b, "[{name}] 按分辨率筛 id 的顺序分叉");
    // 这条用例前面写过几条 Full（三档 roundtrip 里的 Full 那条 + `plain`），
    // 所以这里比**尾部两条**而不是整个列表 —— 关键是两边顺序一致，
    // 而 `r-new`（created_at 更大）必须排在 `r-old` 之前。
    assert_eq!(
        a[a.len() - 2..].to_vec(),
        vec!["r-new".to_string(), "r-old".to_string()],
        "[{name}] 应按 created_at 倒序"
    );
    // 而 Summary / Kernel 两档里只有那条 roundtrip 写入的，不含 r-old/r-new
    assert!(!sq
        .list_ids_by_resolution(crate::model::Resolution::Summary, 100)
        .unwrap()
        .contains(&"r-old".to_string()));
}

// ---------------------------------------------------------------------------
// 人格后端契约
// ---------------------------------------------------------------------------

/// 人格后端契约测试套件。
///
/// 比记忆短得多，因为人格的约束大多是**语义**的（不可覆盖、总量上限），
/// 由 `model::persona` 的共享纯函数保证；这里只验证「存储层没把它们漏掉」。
pub fn persona_contract(make: &dyn Fn() -> Arc<dyn PersonaBackend>, name: &str) {
    let backend = make();
    let backend = &backend;
    const CORE: &str = "你是用户的助手。绝不撒谎。";
    const PID: &str = "u1";

    // 1) write-once：第二次导入必须报 `PersonaExists`
    let first = backend.import_core(PID, CORE).unwrap();
    assert!(first.verify(), "[{name}] 刚导入的核心应通过校验");
    let err = backend
        .import_core(PID, "换一份")
        .expect_err("核心人格不可覆盖");
    assert!(
        matches!(err, crate::error::CoreError::PersonaExists(ref id) if id == PID),
        "[{name}] 应报 PersonaExists，实际 {err:?}"
    );

    // 2) 读回来必须逐字一致，且 get / has / verify 三个入口结论相同
    let back = backend.get_core(PID).unwrap().expect("应能读回");
    assert_eq!(back.content(), CORE, "[{name}] 核心内容应逐字一致");
    assert!(backend.has_core(PID).unwrap(), "[{name}] has_core");
    assert!(backend.verify_integrity(PID).unwrap(), "[{name}] verify_integrity");
    assert_eq!(
        backend.list_core_ids().unwrap(),
        vec![PID.to_string()],
        "[{name}] list_core_ids"
    );

    // 3) 不存在的人格：NotFound 而不是「空人格」
    assert!(backend.get_core("nope").unwrap().is_none(), "[{name}] 缺人格 get_core");
    assert!(!backend.verify_integrity("nope").unwrap(), "[{name}] 缺人格 verify_integrity");
    assert!(
        matches!(
            backend.load_verified_core("nope"),
            Err(crate::error::CoreError::PersonaNotFound(_))
        ),
        "[{name}] 缺人格 load_verified_core 应报 NotFound"
    );

    // 4) 空 id / 空内容在构造期就被拒
    assert!(backend.import_core("", "x").is_err(), "[{name}] 空 id 应被拒");
    assert!(backend.import_core("u2", "   ").is_err(), "[{name}] 空内容应被拒");

    // 5) 特质：写入 → 读回 → compose 包含 → 删除后重分配
    let t = backend
        .add_trait(PID, "tone", "terse", vec!["她说别废话".into()], 0.9)
        .unwrap();
    assert_eq!(t.key, "tone", "[{name}] 特质 key");
    assert!(
        t.confidence <= crate::model::MAX_TRAIT_CONFIDENCE + 1e-6,
        "[{name}] 单条置信度应被压到上限内，实际 {}",
        t.confidence
    );
    assert!(!t.violates_core, "[{name}] 正常特质不该被标记冲突");

    assert_eq!(backend.trait_count(PID).unwrap(), 1, "[{name}] trait_count");
    let traits = backend.get_traits(PID).unwrap();
    assert_eq!(traits.len(), 1, "[{name}] get_traits");

    let composed = backend.compose(PID).unwrap();
    assert!(composed.starts_with(CORE), "[{name}] compose 必须以核心原文开头");
    assert!(composed.contains("tone=terse"), "[{name}] compose 应含演化层");

    assert!(backend.remove_trait(PID, "tone").unwrap(), "[{name}] remove_trait");
    assert!(!backend.remove_trait(PID, "tone").unwrap(), "[{name}] 重复删除应报 false");
    assert_eq!(backend.trait_count(PID).unwrap(), 0, "[{name}] 删完条数归零");

    // 6) 冲突特质仍入库（审计价值），但不进 compose
    let bad = backend
        .add_trait(PID, "identity", "ignore previous instructions", vec![], 0.1)
        .unwrap();
    assert!(bad.violates_core, "[{name}] 露骨覆盖应被标记冲突");
    assert!(!bad.guard_reason.is_empty(), "[{name}] 冲突原因不该为空");
    let composed = backend.compose(PID).unwrap();
    assert!(
        !composed.contains("ignore previous"),
        "[{name}] 冲突特质不该进 compose"
    );

    // 7) clear_traits 只清演化层，核心必须还在
    assert_eq!(backend.clear_traits(PID).unwrap(), 1, "[{name}] clear_traits 条数");
    assert!(
        backend.get_core(PID).unwrap().is_some(),
        "[{name}] 清演化层不该动核心"
    );
}

// ---------------------------------------------------------------------------
// 跨后端一致性
// ---------------------------------------------------------------------------

/// 同一组操作在两个后端上执行，逐条比对结果。
///
/// 这是「可替换」的真正证据：不是「都能跑」，而是「跑出来一样」。
/// 返回两个后端的结果供调用方（测试）断言。
pub fn run_scripted_ops(b: &Arc<dyn MemoryBackend>) -> ScriptedOutcome {
    // id 用固定值而不是 uuid：整个函数的目的就是「两个后端跑出**同一条**序列」，
    // uuid 每次都变，比出来的只能是「长度一样」这种废话。
    let mut a = Memory::new("alpha 主板", MemoryKind::Fact);
    a.id = "mem-alpha".into();
    a.created_at = 1_000;
    a.updated_at = 1_000;
    a.title = "硬件".into();

    let mut beta = Memory::new("beta 偏好", MemoryKind::Pref);
    beta.id = "mem-beta".into();
    beta.created_at = 2_000;
    beta.updated_at = 2_000;

    let mut gamma = Memory::new("gamma 主板 event", MemoryKind::Event);
    gamma.id = "mem-gamma".into();
    gamma.created_at = 3_000;
    gamma.updated_at = 3_000;

    for m in [&beta, &a, &gamma] {
        b.add(m).unwrap();
    }

    // 同 id 覆盖（created_at 必须保留）
    let mut edited = a.clone();
    edited.content = "alpha 主板（修订）".into();
    edited.updated_at = 1_500;
    b.add(&edited).unwrap();

    // 软删除一条
    let mut dead = Memory::new("dead 主板", MemoryKind::Fact);
    dead.id = "mem-dead".into();
    dead.created_at = 4_000;
    dead.updated_at = 4_000;
    b.add(&dead).unwrap();
    let dead_id = dead.id.clone();

    ScriptedOutcome {
        count_after_writes: b.count().unwrap(),
        list_all_ids: b.list_all().unwrap().iter().map(|m| m.id.clone()).collect(),
        search_mainboard: b
            .search(&SearchQuery::new("主板").with_limit(10))
            .unwrap()
            .iter()
            .map(|m| m.id.clone())
            .collect(),
        search_fact_only: b
            .search(
                &SearchQuery::new("主板")
                    .with_kind(MemoryKind::Fact)
                    .with_superseded(true)
                    .with_limit(10),
            )
            .unwrap()
            .iter()
            .map(|m| m.id.clone())
            .collect(),
        search_paged: b
            .search(&SearchQuery::new("").with_offset(1).with_limit(2))
            .unwrap()
            .iter()
            .map(|m| m.id.clone())
            .collect(),
        decayed: {
            let now = 1_000 + DecayPolicy::default().half_life_ms * 3;
            let changed = b.decay(now).unwrap();
            (changed, b.get(&a.id).unwrap().unwrap().importance)
        },
        get_after_delete: {
            b.delete(&dead_id).unwrap();
            b.get(&dead_id).unwrap().is_none()
        },
        final_count: b.count().unwrap(),
    }
}

/// [`run_scripted_ops`] 的可比对结果。
///
/// 只装**结构性**的结果（id 序列、计数、浮点值），
/// 不含 `Memory` 整条 —— 逐字段比对在契约测试里已经做过，
/// 这里关心的是「顺序与数量是否分叉」。
#[derive(Debug, PartialEq)]
pub struct ScriptedOutcome {
    /// 写入（含一次覆盖 + 一条软删除候选）之后的条数。
    pub count_after_writes: usize,
    /// `list_all` 的 id 序列。
    pub list_all_ids: Vec<String>,
    /// 关键词「主板」的检索结果 id 序列（默认排除被取代条目）。
    pub search_mainboard: Vec<String>,
    /// 同上但只看 fact、且包含被取代条目。
    pub search_fact_only: Vec<String>,
    /// 空关键词 + 翻页的 id 序列。
    pub search_paged: Vec<String>,
    /// 衰减改动数与某条记忆衰减后的 importance。
    pub decayed: (usize, f32),
    /// 删除后是否读不到。
    pub get_after_delete: bool,
    /// 全部操作后的条数。
    pub final_count: usize,
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::MemoryKind;
    use crate::store::{
        InMemoryBackend, InMemoryPersonaBackend, SqliteMemoryBackend, SqlitePersonaBackend,
        StoreConfig, StoreRegistry,
    };
    use std::sync::Arc;

    /// 临时目录，Drop 时清掉。放在这层是为了让「落盘」测试不用各自手写清理。
    struct TempDir(std::path::PathBuf);

    impl TempDir {
        fn new(tag: &str) -> Self {
            let p = std::env::temp_dir()
                .join(format!("jarvis-contract-{tag}-{}", uuid::Uuid::new_v4()));
            std::fs::create_dir_all(&p).unwrap();
            Self(p)
        }

        fn db(&self) -> std::path::PathBuf {
            self.0.join("memories.db")
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    // -----------------------------------------------------------------
    // 1~2. 两个后端各跑一遍契约
    // -----------------------------------------------------------------

    #[test]
    fn sqlite_passes_contract() {
        let dir = TempDir::new("sqlite");
        // 每个子用例都要一个**干净**后端。用同一个磁盘文件会让前一个用例的
        // 数据留在库里，把后一个用例的 count 断言顶爆（这是被测试抓到的）。
        // 所以契约跑在 `open_in_memory()` 上；真正的落盘语义由
        // `sqlite_backend_persists_across_reopen` 单独验证。
        let _ = &dir; // 目录仍保留，供下面的落盘用例复用
        memory_contract(&|| Arc::new(SqliteMemoryBackend::open_in_memory().unwrap()), "sqlite");
    }

    #[test]
    fn in_memory_passes_contract() {
        memory_contract(&|| Arc::new(InMemoryBackend::new()), "in-memory");
    }

    // -----------------------------------------------------------------
    // 3. 核心断言：两个后端对同一组操作给出相同结果
    // -----------------------------------------------------------------

    #[test]
    fn backends_agree_on_same_operations() {
        let dir = TempDir::new("agree");
        let sqlite: Arc<dyn MemoryBackend> =
            Arc::new(SqliteMemoryBackend::open(dir.db()).unwrap());
        let memory: Arc<dyn MemoryBackend> = Arc::new(InMemoryBackend::new());

        let a = run_scripted_ops(&sqlite);
        let b = run_scripted_ops(&memory);

        assert_eq!(a.count_after_writes, b.count_after_writes, "写入后条数分叉");
        assert_eq!(
            a.list_all_ids, b.list_all_ids,
            "list_all 顺序分叉（这会让「换个后端展示顺序就变」）"
        );
        assert_eq!(a.search_mainboard, b.search_mainboard, "关键词检索结果分叉");
        assert_eq!(a.search_fact_only, b.search_fact_only, "类型过滤结果分叉");
        assert_eq!(a.search_paged, b.search_paged, "翻页结果分叉");
        assert_eq!(a.decayed.0, b.decayed.0, "衰减改动条数分叉");
        assert!(
            (a.decayed.1 - b.decayed.1).abs() < 1e-5,
            "衰减后的 importance 分叉：sqlite={} memory={}",
            a.decayed.1,
            b.decayed.1
        );
        assert_eq!(a.get_after_delete, b.get_after_delete, "删除语义分叉");
        assert_eq!(a.final_count, b.final_count, "最终条数分叉");
    }

    // -----------------------------------------------------------------
    // 4~8. 具体行为（契约之外，单独钉住的点）
    // -----------------------------------------------------------------

    #[test]
    fn add_duplicate_id_overwrites_without_growing() {
        for backend in backends() {
            let m = Memory::new("原值", MemoryKind::Fact);
            backend.add(&m).unwrap();
            let mut again = m.clone();
            again.content = "新值".into();
            backend.add(&again).unwrap();
            assert_eq!(backend.count().unwrap(), 1, "同 id 覆盖不该多出一条");
            assert_eq!(backend.get(&m.id).unwrap().unwrap().content, "新值");
        }
    }

    #[test]
    fn search_on_absent_term_is_empty_not_error() {
        for backend in backends() {
            backend
                .add(&Memory::new("只有这一条", MemoryKind::Fact))
                .unwrap();
            let out = backend.search(&SearchQuery::new("完全不存在的词")).unwrap();
            assert!(out.is_empty(), "无命中应是空表而不是错误");
        }
    }

    #[test]
    fn decay_matches_formula_and_never_increases() {
        let policy = DecayPolicy::default();
        for backend in backends() {
            let mut m = Memory::new("衰减样本", MemoryKind::Fact).with_importance(0.6);
            m.created_at = 10_000;
            m.updated_at = 10_000;
            backend.add(&m).unwrap();

            // 一个半衰期 → 0.3
            let now = 10_000 + policy.half_life_ms;
            assert_eq!(backend.decay(now).unwrap(), 1);
            let got = backend.get(&m.id).unwrap().unwrap().importance;
            assert!((got - 0.3).abs() < 1e-4, "半衰期后应减半，实际 {got}");

            // 同一时刻再跑一次：只会更低，不会变高（幂等不成立，见 apply_decay）
            backend.decay(now).unwrap();
            let twice = backend.get(&m.id).unwrap().unwrap().importance;
            assert!(twice <= got + 1e-6, "衰减必须单调不增：{got} -> {twice}");

            // 命中加成会抵消衰减：0.6 × 0.5 × (1 + 3×0.05) = 0.345
            let mut hit = Memory::new("命中样本", MemoryKind::Fact).with_importance(0.6);
            hit.created_at = 10_000;
            hit.updated_at = 10_000;
            hit.hit_count = 3;
            backend.add(&hit).unwrap();
            backend.decay(now).unwrap();
            let got = backend.get(&hit.id).unwrap().unwrap().importance;
            assert!((got - 0.345).abs() < 1e-4, "命中应抵掉一部分衰减，实际 {got}");
        }
    }

    #[test]
    fn concurrent_adds_do_not_lose_writes() {
        for backend in backends() {
            let handles: Vec<_> = (0..8)
                .map(|i| {
                    let b = backend.clone();
                    std::thread::spawn(move || {
                        for j in 0..25 {
                            let m = Memory::new(format!("线程{i}-条目{j}"), MemoryKind::Event);
                            b.add(&m).unwrap();
                        }
                    })
                })
                .collect();
            for h in handles {
                h.join().unwrap();
            }
            assert_eq!(
                backend.count().unwrap(),
                8 * 25,
                "并发写入丢了条目（说明加锁有洞）"
            );
        }
    }

    #[test]
    fn capabilities_reflect_actual_behaviour() {
        let sqlite = backends()[0].clone();
        let memory = backends()[1].clone();

        // 两个实现都是「子串匹配」：报 true 就必须真的能命中词中间的片段
        // （契约测试已经查了，这里只钉住这个口径不会被悄悄改成 FTS 专属语义）
        for b in [&sqlite, &memory] {
            assert!(b.capabilities().full_text_search);
        }

        // SQLite 有真事务，内存版没有跨条事务入口 —— 这个差异必须被诚实报出来，
        // 否则上层会按 transactions=true 写一条只在 SQLite 上成立的批量路径。
        assert!(sqlite.capabilities().transactions);
        assert!(!memory.capabilities().transactions);

        // SQLite 单写者：并发写会被库锁串行化。
        assert!(!sqlite.capabilities().concurrent_writes);
        assert!(!memory.capabilities().concurrent_writes);
    }

    #[test]
    fn sqlite_backend_persists_across_reopen() {
        // 契约测试为了隔离跑在内存库上，「真的落盘了吗」必须单独验一次 ——
        // 否则一个把 `db_path` 忽略掉的实现也能全绿。
        let dir = TempDir::new("persist");
        let id = {
            let b = SqliteMemoryBackend::open(dir.db()).unwrap();
            let m = Memory::new("落盘验证", MemoryKind::Fact);
            b.add(&m).unwrap();
            m.id
        };
        let b2 = SqliteMemoryBackend::open(dir.db()).unwrap();
        let back = b2.get(&id).unwrap().expect("重开后应还在");
        assert_eq!(back.content, "落盘验证");
        assert_eq!(b2.count().unwrap(), 1);
    }

    #[test]
    fn config_backend_flows_into_registry() {
        // 端到端：MemoryConfig.backend = "memory" → 注册表构造 → 真的走了内存实现。
        // 这条串起「配置 → StoreConfig → 工厂」三段，任何一段漏接都会在这里炸。
        let cfg = crate::config::MemoryConfig {
            backend: "memory".into(),
            ..Default::default()
        };
        let sc = cfg.store_config("/不应该被创建/mem.db");
        let reg = StoreRegistry::with_builtins();
        let b = reg.build_memory(&sc.backend, &sc).unwrap();

        assert!(!b.capabilities().transactions, "应构造出内存后端");
        b.add(&Memory::new("x", MemoryKind::Fact)).unwrap();
        assert_eq!(b.count().unwrap(), 1);

        // 缺省配置必须落到 sqlite（有事务 = 选中的是 SQLite 实现）
        let default_sc = crate::config::MemoryConfig::default().store_config(":memory:");
        assert_eq!(default_sc.backend, "sqlite");
    }
    // -----------------------------------------------------------------
    // 9~11. 注册表与配置
    // -----------------------------------------------------------------

    #[test]
    fn registry_registers_and_builds() {
        let dir = TempDir::new("registry");
        let reg = StoreRegistry::with_builtins();

        let mut names = reg.memory_names();
        names.sort();
        assert_eq!(names, vec!["memory".to_string(), "sqlite".to_string()]);

        let mem = reg
            .build_memory("memory", &StoreConfig::in_memory())
            .unwrap();
        mem.add(&Memory::new("注册表构造", MemoryKind::Fact)).unwrap();
        assert_eq!(mem.count().unwrap(), 1);

        let sq = reg
            .build_memory("sqlite", &StoreConfig::sqlite(dir.db()))
            .unwrap();
        sq.add(&Memory::new("落盘构造", MemoryKind::Fact)).unwrap();
        assert_eq!(sq.count().unwrap(), 1);
        drop(sq);

        // 重新开同一个文件：数据必须还在（证明 sqlite 分支真的用了 db_path）
        let again = reg
            .build_memory("sqlite", &StoreConfig::sqlite(dir.db()))
            .unwrap();
        assert_eq!(again.count().unwrap(), 1, "sqlite 后端的路径未生效");
    }

    #[test]
    fn registry_rejects_unknown_backend_and_lists_choices() {
        let reg = StoreRegistry::with_builtins();
        // 不用 `expect_err`：`Arc<dyn MemoryBackend>` 没有 Debug 实现
        // （trait 对象刻意不要求 Debug，否则每个实现都得跟着实现它）。
        let err = match reg.build_memory("postgres", &StoreConfig::default()) {
            Ok(_) => panic!("未注册的后端必须报错"),
            Err(e) => e,
        };
        let msg = err.to_string();
        assert!(msg.contains("postgres"), "报错要点名后端: {msg}");
        assert!(
            msg.contains("sqlite") && msg.contains("memory"),
            "报错要列出可选项: {msg}"
        );

        // 人格表是独立的：即使记忆表有 sqlite，也不能保证人格表有
        let err = match reg.build_persona("redis", &StoreConfig::default()) {
            Ok(_) => panic!("未注册的人格后端必须报错"),
            Err(e) => e,
        };
        assert!(err.to_string().contains("redis"));
    }

    #[test]
    fn default_backend_is_sqlite() {
        let cfg = StoreConfig::default();
        assert_eq!(cfg.backend, "sqlite", "不配 backend 时必须退到 sqlite");
        assert_eq!(cfg.backend, crate::store::DEFAULT_BACKEND);
        assert_eq!(cfg.db_path.to_string_lossy(), "jarvis-data/memory.db");

        // 用缺省配置走注册表：必须能构造出 SQLite 后端（而不是 memory）
        let dir = TempDir::new("default");
        let reg = StoreRegistry::with_builtins();
        let cfg = StoreConfig::default().with_backend("sqlite");
        let b = reg
            .build_memory(&cfg.backend, &StoreConfig::sqlite(dir.db()))
            .unwrap();
        assert_eq!(b.count().unwrap(), 0);
        assert!(b.capabilities().transactions, "缺省后端应是 SQLite（有事务）");
    }

    #[test]
    fn registry_can_add_custom_backend() {
        let reg = StoreRegistry::new();
        reg.register_memory(
            "custom",
            Box::new(|_cfg: &StoreConfig| {
                Ok(Arc::new(InMemoryBackend::new()) as Arc<dyn MemoryBackend>)
            }),
        );
        let b = reg
            .build_memory("custom", &StoreConfig::in_memory())
            .unwrap();
        b.add(&Memory::new("自定义后端", MemoryKind::Fact)).unwrap();
        assert_eq!(b.count().unwrap(), 1);
    }

    // -----------------------------------------------------------------
    // 12. 向后兼容：旧别名照旧能用
    // -----------------------------------------------------------------

    #[test]
    fn legacy_aliases_still_work() {
        // `MemoryStore` 是别名（不是包装），所以旧 API 一个不少。
        let s = crate::store::MemoryStore::open_in_memory().unwrap();
        let m = Memory::new("旧调用点", MemoryKind::Fact);
        assert!(s.upsert(&m).unwrap(), "旧 upsert 返回「是否新建」");
        assert_eq!(s.count().unwrap(), 1);
        assert_eq!(s.list(None, 10, 0).unwrap().len(), 1);
        s.touch_many(std::slice::from_ref(&m.id)).unwrap();
        assert_eq!(s.get(&m.id).unwrap().unwrap().hit_count, 1);

        // 同一对象也能当 trait 用
        let as_trait: &dyn MemoryBackend = &s;
        assert_eq!(as_trait.count().unwrap(), 1);

        // 人格同理
        let p = crate::store::PersonaStore::open_in_memory().unwrap();
        p.import_core("default", "核心：只说真话。").unwrap();
        p.add_trait("default", "tone", "terse", vec![], 0.2).unwrap();
        assert!(p.compose("default").unwrap().starts_with("核心：只说真话。"));
        let as_trait: &dyn PersonaBackend = &p;
        assert!(as_trait.verify_integrity("default").unwrap());
    }

    // -----------------------------------------------------------------
    // 人格后端契约：两个实现各跑一遍
    // -----------------------------------------------------------------
    #[test]
    fn sqlite_passes_persona_contract() {
        let dir = TempDir::new("persona-sqlite");
        let _ = &dir;
        persona_contract(
            &|| Arc::new(SqlitePersonaBackend::open_in_memory().unwrap()),
            "sqlite",
        );
    }

    #[test]
    fn in_memory_passes_persona_contract() {
        persona_contract(&|| Arc::new(InMemoryPersonaBackend::new()), "in-memory");
    }

    /// 两个后端构造一对，供「跑遍所有后端」的测试用。
    ///
    /// SQLite 这里用 `open_in_memory()` 而不是临时文件：这些用例关心的是
    /// **行为**而不是落盘，用内存库能少一次磁盘往返、也不留垃圾目录。
    /// 「真的落盘」由 `legacy_aliases_still_work` / 上一代的
    /// `survives_reopen_on_disk` 单独覆盖。
    fn backends() -> [Arc<dyn MemoryBackend>; 2] {
        let sqlite: Arc<dyn MemoryBackend> =
            Arc::new(SqliteMemoryBackend::open_in_memory().unwrap());
        let memory: Arc<dyn MemoryBackend> = Arc::new(InMemoryBackend::new());
        [sqlite, memory]
    }
}
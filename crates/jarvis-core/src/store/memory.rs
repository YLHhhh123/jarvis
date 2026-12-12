//! 记忆存储（SQLite）。
//!
//! # `created_at` 为什么必须只读
//!
//! 时效衰减用 `now - created_at` 算年龄。如果 `upsert` 顺手把 `created_at`
//! 一起更新，那么每次编辑内容都会让这条记忆「返老还童」，
//! 一条 2020 年的错误结论改几个字就能永远排在召回结果前面。
//! 这是 Python 版踩过的坑，这里用**双保险**处理：
//!
//! 1. SQL 语句的 `ON CONFLICT DO UPDATE SET` 里根本不列 `created_at`；
//! 2. 绑定参数时也不传它 —— 即便有人改 SQL 时手滑加上，参数也对不上。
//!
//! # 为什么 upsert 而不是分 insert/update
//!
//! 调用方（记忆写入路径）不关心「这条是新增还是修改」，它只关心
//! 「库里最终是这份内容」。分两个方法会让调用方被迫先查一次，
//! 引入 TOCTOU 窗口。

use std::sync::{Mutex, MutexGuard};

use rusqlite::{params, Connection, OptionalExtension, Row};

use crate::error::{CoreError, Result};
use crate::model::{Memory, MemoryKind};
use crate::store::{init_connection, sqlite_target};
use crate::store::backend::{BackendCapabilities, MemoryBackend, SearchQuery};

/// 记忆表结构（**最新版本**）。
///
/// `tags` 存 JSON 数组文本而不是关联表：标签只用于过滤与展示，
/// 不做跨条聚合查询，拆表只会让读写多两次 join。
///
/// # 与迁移的关系（改这个常量前必读）
///
/// 这里的 `CREATE TABLE IF NOT EXISTS` **只对新库生效**。老库已经有表了，
/// 这一句会被跳过，新增的列不会出现。所以：
///
/// - 新列必须**同时**加到这里的 `CREATE TABLE` 与 [`MIGRATIONS`] 里的某一步；
/// - `user_version` 是唯一的进度记录，别指望「跑一遍 DDL 看报不报错」。
///
/// # 为什么归属的索引**不在这里**
///
/// `CREATE INDEX ... ON memories(owner_user)` 在老库上会直接失败
/// （列还不存在），而 `execute_batch(SCHEMA)` 是**先于**迁移跑的
/// —— 这是实测炸出来的坑：老库连打开都失败。
/// 所以归属相关的索引放在 [`migrate_v1_add_ownership`] 里，
/// 那个位置保证「列刚被加上」。
///
/// 代价：**光跑 `SCHEMA` 得不到完整结构**（新库也要过一遍迁移才有索引）。
/// 用一句话记住：`SCHEMA` 建表，`migrate` 补列与索引，两者都必须跑。
///
/// 三列（`owner_user` / `owner_group` / `owner_scope`）与两列
/// （`origin_platform` / `origin_group_name`）刻意拆成**扁平列**而不是
/// `owner` 一列 JSON：
///
/// - JSON 列无法建索引，也无法在不全表扫描的情况下按 owner 过滤；
/// - 「张三的记忆被李四召回」这类事故发生时，你要能用一条 SQL 直接查出
///   「owner_user = X 的全部记忆」，而不是先写个 JSON 解析器。
const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT '',
    importance REAL NOT NULL DEFAULT 0.5,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_hit_at INTEGER NOT NULL DEFAULT 0,
    hit_count INTEGER NOT NULL DEFAULT 0,
    superseded_by TEXT,
    doc_id TEXT,
    owner_user TEXT,
    owner_group TEXT,
    owner_scope TEXT NOT NULL DEFAULT 'global',
    owner_groups TEXT NOT NULL DEFAULT '[]',
    origin_platform TEXT,
    origin_group_name TEXT,
    state TEXT NOT NULL DEFAULT 'active',
    last_used_at INTEGER NOT NULL DEFAULT 0,
    resolution TEXT NOT NULL DEFAULT 'full'
);
CREATE INDEX IF NOT EXISTS idx_mem_kind ON memories(kind);
CREATE INDEX IF NOT EXISTS idx_mem_created ON memories(created_at);

-- 召回打点：一条记忆在**哪个会话**里被召回过。
--
-- 为什么要有这张表（而不是只用 memories.last_hit_at）：
-- 生命周期判断「这条记忆还有人要吗」用的是**相对频率**：
--     频率 = (召回它的不同会话数) / (与该 owner 相关的总会话数)
-- 分母不能是「总轮数」—— `Session.max_turns` 会裁掉旧轮次，
-- 于是分母一直在缩水，一条记忆会看起来「越来越重要」。
-- 只有按 session_id 去重才稳定。
--
-- 主键 (memory_id, session_id)：同一会话里召回一百次也只算一次。
-- `owner_user` 冗余存一份：算分母要按 owner 分组，join memories 太贵。
CREATE TABLE IF NOT EXISTS recall_log (
    memory_id  TEXT NOT NULL,
    session_id TEXT NOT NULL,
    owner_user TEXT,
    at_ms      INTEGER NOT NULL,
    PRIMARY KEY (memory_id, session_id)
);
CREATE INDEX IF NOT EXISTS idx_recall_log_owner ON recall_log(owner_user, at_ms);
CREATE INDEX IF NOT EXISTS idx_recall_log_memory ON recall_log(memory_id);

-- 压缩短化链的原文本体。
--
-- # 为什么需要它（而不是「原文留在 memories 里 state=Disabled」）
--
-- 简化（`Full → Summary → Kernel`）与合并（多条 Kernel → 一条）都会
-- 产出一条**新**记录，旧记录被 `superseded_by` 指向并转成 Disabled。
-- 那样「原文还在」是成立的，但它有两个代价：
--
-- 1. 原文记录仍然占着 `memories` 表的一个主键、若干索引项、
--    以及一次全表扫描的成本（`search` 是 O(n)）；
-- 2. 「一条原文 + 它的一串摘要」在表里长得像一堆独立记忆，
--    运维看面板时分不清哪条是活的、哪条只是历史。
--
-- 所以这里把**原文正文**单独收进一张表：`memories` 里那条原文记录
-- 被物理删除（`resolution != Full` 的前提是它已经压过），而正文
-- 逐字保存在这张表里。`memory_id` 是**当初那条记忆的 id**，
-- 主键保证同一个 id 的原文只存一份（重复写入用 UPSERT 覆盖，
-- 内容相同则无变化）。
--
-- # 与「Full 永不真删」的关系
--
-- 这条规则说的是「**原文**永不真删」。原文搬进 `memory_originals`
-- 之后，它的字节一个都没少 —— 只是从「可检索的记忆表」挪到了
-- 「只供回溯的档案表」。检索路径永远不读这张表（它没有 content
-- 相关的索引），所以它对召回零影响。
--
-- 反过来：`resolution = Full` 的记录**永远**不会被搬进这里。
-- 那条路径只在压缩成功之后才走。
CREATE TABLE IF NOT EXISTS memory_originals (
    memory_id  TEXT PRIMARY KEY,
    content    TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    archived_at INTEGER NOT NULL
);
"#;

/// 当前 schema 版本。每次加迁移步骤就 +1。
///
/// 为什么不用「有没有这一列」当版本：那种自省式迁移在多步演进时会退化 ——
/// 第 3 步依赖第 2 步建的索引时，「列在不在」无法表达「第 2 步跑过了没有」。
/// 一个显式的整数版本让每一步都有名字。
pub const SCHEMA_VERSION: i64 = 3;

/// 一条迁移动作。参数是已打开的连接。
///
/// 每个步骤都必须是**幂等**的：重复执行不报错、不改变数据。
/// 理由很实际 —— `user_version` 的写入与 DDL 不在同一个隐式事务里
/// （SQLite 的 `PRAGMA user_version = N` 不能在 `execute_batch` 的多语句
/// 事务中可靠回滚），进程在两者之间被杀掉是完全可能的。
/// 下一次启动会重跑这一步，而它必须什么都不做。
type Migration = fn(&Connection) -> Result<()>;

/// 版本 → 迁移动作。索引 = 目标版本。
///
/// 加一步的做法：写一个新函数，push 到末尾。**不要修改已有步骤** ——
/// 老库已经跑过它了，改它等于让「同一版本号」在两种库里代表两种结构。
const MIGRATIONS: &[Migration] = &[
    migrate_v1_add_ownership,
    migrate_v2_mixed_ownership,
    migrate_v3_add_resolution,
];

/// 判断某一列是否存在。
///
/// `PRAGMA table_info(x)` 返回 `(cid, name, type, notnull, dflt_value, pk)`，
/// 取第 2 列即列名。这是幂等迁移的基础设施：`ALTER TABLE ADD COLUMN`
/// 没有 `IF NOT EXISTS` 语法，重复执行会直接报 "duplicate column name"。
fn has_column(conn: &Connection, table: &str, column: &str) -> Result<bool> {
    // 表名不能参数化（SQLite 不支持），但这里只可能是编译期常量，
    // 不存在注入面。仍然拼成一句而不是 `format!` 到 SQL 里 ——
    // 让「这个字符串来自代码」在阅读时一眼可见。
    let mut stmt = conn.prepare(&format!("PRAGMA table_info({table})"))?;
    let mut rows = stmt.query([])?;
    while let Some(r) = rows.next()? {
        let name: String = r.get(1)?;
        if name == column {
            return Ok(true);
        }
    }
    Ok(false)
}

/// v0 → v1：加归属与来源列。
///
/// 老数据全部落成 `owner_scope = 'global'`、两个 id 为 `NULL`、
/// `origin_*` 为 `NULL`。语义是「这些是加归属之前写的，当全局记忆处理」——
/// **行为与改造前完全一致**：改造前所有记忆对所有人可见，改造后它们仍然
/// 对所有人可见。
///
/// 用 `ADD COLUMN ... DEFAULT` 而不是「建新表 + 拷数据 + 改名」：
/// 后者在大库上要翻倍占用磁盘，而且中途失败会留下一个半成品表。
/// 前者的代价只是 SQLite 无法回填 `NOT NULL` 无默认值的列 ——
/// 我们给的恰好有默认值。
fn migrate_v1_add_ownership(conn: &Connection) -> Result<()> {
    let additions: [(&str, &str); 5] = [
        ("owner_user", "TEXT"),
        ("owner_group", "TEXT"),
        // 有 DEFAULT，所以老行自动得到 'global'，不需要 UPDATE 回填。
        ("owner_scope", "TEXT NOT NULL DEFAULT 'global'"),
        ("origin_platform", "TEXT"),
        ("origin_group_name", "TEXT"),
    ];
    for (col, decl) in additions {
        if has_column(conn, "memories", col)? {
            continue; // 幂等：已经加过了
        }
        conn.execute(&format!("ALTER TABLE memories ADD COLUMN {col} {decl}"), [])?;
    }
    // 索引也走 `IF NOT EXISTS`，重复执行安全。
    conn.execute_batch(
        "CREATE INDEX IF NOT EXISTS idx_mem_owner_user ON memories(owner_user);
         CREATE INDEX IF NOT EXISTS idx_mem_owner_group ON memories(owner_group);",
    )?;
    Ok(())
}

/// v1 → v2：归属改混合维度 + 四态生命周期。
///
/// # 三件事
///
/// 1. 加 `owner_groups TEXT NOT NULL DEFAULT '[]'`（JSON 数组）；
/// 2. 把老的 `owner_scope` / `owner_group` **翻译**进 `owner_groups`；
/// 3. 加 `state` / `last_used_at`（生命周期）。
///
/// # 映射表
///
/// | v1 | v2 |
/// |---|---|
/// | `owner_scope='group'` + `owner_group='grp_x'` | `owner_groups='["grp_x"]'`、`owner_user` 不动 |
/// | `owner_scope='private'` + `owner_user='usr_x'` | `owner_groups='[]'`、`owner_user` 不动 |
/// | `owner_scope='global'` | 两者都空 |
///
/// # `owner_group` 老列**保留不删**
///
/// SQLite 删列要重写整张表（`ALTER TABLE DROP COLUMN` 直到 3.35 才有，
/// 而 bundled 版本有，但重写表在大库上要翻倍占磁盘且中途失败会留半成品）。
/// 更实际的理由：**留着能回滚**。回滚到 v1 二进制时 `owner_scope` 与
/// `owner_group` 都还在，老代码读到的仍是它当初写的那份数据。
///
/// # 幂等
///
/// 加列走 `has_column`（`ALTER TABLE ADD COLUMN` 没有 `IF NOT EXISTS`）。
/// **回填**幂等靠「只在 `owner_groups` 还是默认值时才写」：
/// 一旦写过，值就不是 `'[]'` 了（除非原本就该是空），而真正的空
/// 由 `owner_scope != 'group'` 保证 —— 那个条件重复执行结果不变。
fn migrate_v2_mixed_ownership(conn: &Connection) -> Result<()> {
    // v2 的读路径（`COLUMNS`）要求 `title` / `tags` / `source` /
    // `importance` / `last_hit_at` / `hit_count` / `superseded_by` /
    // `doc_id` 都在。这些列属于**最早的表**，而 `SCHEMA` 的
    // `CREATE TABLE IF NOT EXISTS` 在老库上会被整句跳过 —— 于是
    // 一个真正古老的库（连 `title` 都没有）走完 v0→v1→v2 之后仍然缺列，
    // 打开不报错，**第一次查询才炸**。
    //
    // 实测是这条路径被抓出来的：造一个只有 5 列的最小老表，
    // 迁移全绿，然后 `get()` 报 "no such column: title"。
    //
    // 所以 v2 顺手把**基础列**补齐到最小可用形状。它们的默认值与
    // `SCHEMA` 里的定义逐字对齐 —— 两处不一致会让「新库」与「老库升上来」
    // 在同一份数据上给出不同结果。
    let base: [(&str, &str); 8] = [
        ("title", "TEXT NOT NULL DEFAULT ''"),
        ("tags", "TEXT NOT NULL DEFAULT '[]'"),
        ("source", "TEXT NOT NULL DEFAULT ''"),
        ("importance", "REAL NOT NULL DEFAULT 0.5"),
        ("last_hit_at", "INTEGER NOT NULL DEFAULT 0"),
        ("hit_count", "INTEGER NOT NULL DEFAULT 0"),
        ("superseded_by", "TEXT"),
        ("doc_id", "TEXT"),
    ];
    for (col, decl) in base {
        if has_column(conn, "memories", col)? {
            continue; // 幂等
        }
        conn.execute(&format!("ALTER TABLE memories ADD COLUMN {col} {decl}"), [])?;
    }

    let additions: [(&str, &str); 4] = [
        // 有 DEFAULT，老行自动得到 '[]'，不需要单独回填。
        ("owner_groups", "TEXT NOT NULL DEFAULT '[]'"),
        // 老数据全部落成 active —— 那就是改造前的行为（没有状态概念）。
        ("state", "TEXT NOT NULL DEFAULT 'active'"),
        ("last_used_at", "INTEGER NOT NULL DEFAULT 0"),
        // 只在 v1 之后补的列：v0 库经过 v1 已经有它了，这里再检查一次
        // 是为了「从 v1 直接升上来」与「从 v0 连着升上来」两条路都通。
        // （v1 已加过 ⇒ has_column 为真 ⇒ 跳过。）
        ("owner_group", "TEXT"),
    ];
    for (col, decl) in additions {
        if has_column(conn, "memories", col)? {
            continue; // 幂等
        }
        conn.execute(&format!("ALTER TABLE memories ADD COLUMN {col} {decl}"), [])?;
    }

    // 回填：只有 v1 里 `scope='group'` 且确实有群 id 的行需要动。
    //
    // 用 SQL 直接算 JSON 数组，不把几万行读进 Rust 再写回：
    // 后者要一次全表 SELECT + 每条一次 UPDATE，且中途失败会留下
    // 「一半翻译过、一半没翻译」的库。这一句是原子的（单条 UPDATE）。
    //
    // `json_array(owner_group)` 生成 `["grp_x"]`；owner_group 为 NULL 时
    // 生成 `[null]`，所以条件里必须排掉 NULL。
    conn.execute(
        "UPDATE memories
            SET owner_groups = json_array(owner_group)
          WHERE owner_scope = 'group'
            AND owner_group IS NOT NULL
            AND trim(owner_group) <> ''
            AND owner_groups = '[]'",
        [],
    )?;

    // **必须同时清掉 group 作用域上的 `owner_user`。**
    //
    // 这一步是实测抓出来的：只改 `owner_groups` 的话，`row_to_memory`
    // 会用 `owner_groups`（非空）+ 原始 `owner_user` 列拼出归属 ——
    // 于是 v1 的「A 群的事，发言人是张三」迁上来就变成
    // `{user: 张三, groups: [A]}`，也就是**凭空多出一个人维度**。
    //
    // 后果不是数据不整齐，而是行为变了：所有历史群记忆会突然开始过
    // 群聊隐私决议（见 `jarvis_brain::memory::privacy`）。那意味着
    // 「上周群里说的事」今天被判定成「不该说」—— AI 在自己的群里
    // 突然装傻。v1 语义是「group 只按群匹配，user 仅作追溯」，迁移
    // 必须保持它。
    conn.execute(
        "UPDATE memories
            SET owner_user = NULL
          WHERE owner_scope = 'group'",
        [],
    )?;

    // 索引：按群维度检索要能走索引。`owner_groups` 是 JSON 数组，
    // SQLite 无法给它建普通索引 —— 这里不建，检索走 Rust 侧的
    // `tier_of`（与改造前一致的 O(n) 路径）。留下这条注释是为了
    // 让「为什么没有 idx_mem_owner_groups」在下次改 schema 时不成为一个疑问。
    conn.execute_batch(
        "CREATE INDEX IF NOT EXISTS idx_mem_state ON memories(state);
         CREATE INDEX IF NOT EXISTS idx_mem_scope_legacy ON memories(owner_scope);",
    )?;
    Ok(())
}

/// v2 → v3：加 `resolution` 列 + 归档表。
///
/// # 三件事
///
/// 1. `memories.resolution TEXT NOT NULL DEFAULT 'full'` ——
///    **老数据全部落到 `'full'`**，于是「原文永不真删」这条规则
///    对所有历史记录继续成立，行为逐字不变；
/// 2. `CREATE TABLE memory_originals` —— 简化链用来存原文正文；
/// 3. 索引 `idx_mem_resolution` —— 压缩扫描要按分辨率过滤
///    （「哪些还是 Full、哪些已经压过」），没有它会全表扫。
///
/// # 幂等
///
/// `ALTER TABLE ADD COLUMN` 没有 `IF NOT EXISTS`，所以走 `has_column`。
/// 建表与建索引都是 `IF NOT EXISTS`，重复执行安全。
///
/// 这三件事都**不需要回填 UPDATE**：`DEFAULT 'full'` 让 SQLite 在读取时
/// 对老行返回 `'full'`（SQLite 的 `ADD COLUMN` 带默认值时不重写页面，
/// 而是按 schema 里的默认值回答）。所以哪怕这一步跑到一半被杀，
/// 下一次重跑也只是「列已存在，跳过」。
///
/// # 为什么默认值必须是 `'full'` 而不是 `NULL`
///
/// 一条 `NULL` 的分辨率在 `row_to_memory` 里要额外兜底，而兜底的方向
/// 必须选「保守的那一侧」（= `Full` = 不可删）。既然唯一正确的兜底值
/// 就是 `'full'`，让它成为列默认值更省事，也更难被绕过 ——
/// 一个直接 `INSERT ... (id, content, kind)` 的外部脚本也会得到 `'full'`。
fn migrate_v3_add_resolution(conn: &Connection) -> Result<()> {
    if !has_column(conn, "memories", "resolution")? {
        conn.execute(
            "ALTER TABLE memories ADD COLUMN resolution TEXT NOT NULL DEFAULT 'full'",
            [],
        )?;
    }
    // `INSERT OR IGNORE` 式的建表：`IF NOT EXISTS` 已经在 SCHEMA 里写过一遍
    // （新库），这里对老库补一次。两处 DDL **必须逐字一致** —— 不一致会让
    // 「新库」与「老库升上来」在这张表的列序上分叉。
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS memory_originals (
             memory_id  TEXT PRIMARY KEY,
             content    TEXT NOT NULL,
             created_at INTEGER NOT NULL,
             archived_at INTEGER NOT NULL
         );
         CREATE INDEX IF NOT EXISTS idx_mem_resolution ON memories(resolution);",
    )?;
    Ok(())
}

/// 由**混合维度**推导 v1 的 `owner_scope` 列值 —— 只为回滚兼容。
///
/// 这条函数的存在本身就说明 v1 的 `owner_scope` 已经是冗余信息：
/// 它完全由两个维度决定。保留并继续写它，是为了「把二进制回滚到 v1
/// 时代」时老代码读到的仍是自洽的数据 —— 否则一条 `owner_groups=['g']`
/// 的记忆在 v1 眼里会变成 `owner_scope='global'`（读不出来 ⇒ 全局），
/// 那是一次**可见性放宽**。
///
/// 映射（与 v2 迁移的逆方向一致）：
///
/// | 维度 | v1 scope |
/// |---|---|
/// | 两维都空 | `global` |
/// | 只有 `user` | `private` |
/// | 有 `groups`（含「同时有 user」） | `group` |
fn legacy_scope_of(owner: Option<&crate::model::MemoryOwner>) -> &'static str {
    match owner {
        None => "global",
        Some(o) if !o.groups.is_empty() => "group",
        Some(o) if o.user.is_some() => "private",
        Some(_) => "global",
    }
}

/// 读当前 `user_version`。
fn read_version(conn: &Connection) -> Result<i64> {
    let v: i64 = conn.query_row("PRAGMA user_version", [], |r| r.get(0))?;
    Ok(v)
}

/// 按 `user_version` 逐级迁移到 [`SCHEMA_VERSION`]。
///
/// 返回值是**执行前**的版本，供启动日志说明「这个库是从哪一代升上来的」。
///
/// # 为什么不做降级
///
/// 库的版本比代码新（用户回滚了二进制）时，直接报错而不是「尽力而为」。
/// 新版本可能已经写了老代码读不懂的数据（比如将来某列改成 JSON），
/// 硬读出来会得到一堆静默错误的记录 —— 那比「启动失败」糟得多：
/// 启动失败会被人看见，而错误的记忆不会。
pub(crate) fn migrate(conn: &Connection) -> Result<i64> {
    let from = read_version(conn)?;
    if from > SCHEMA_VERSION {
        return Err(CoreError::Invalid(format!(
            "记忆库的 schema 版本是 {from}，而本程序只支持到 {SCHEMA_VERSION}；\
             这是用旧版本打开新库，继续读会得到静默错误的数据"
        )));
    }
    if from == SCHEMA_VERSION {
        return Ok(from);
    }

    for (i, step) in MIGRATIONS.iter().enumerate() {
        let target = (i as i64) + 1;
        if target <= from {
            continue; // 已经跑过
        }
        step(conn)?;
        // 版本号在**步骤成功之后**才写。反过来会让「步骤失败了但版本已前进」
        // 的库永远补不上那一步。
        conn.pragma_update(None, "user_version", target)?;
        tracing::info!(from = from, to = target, "记忆库 schema 已迁移");
    }
    Ok(from)
}

/// SQLite 记忆后端。
///
/// 内部 `Mutex<Connection>`：见 `store/mod.rs` 的说明。
/// 所有公开方法都拿短锁，不做跨方法事务 —— 调用方要批量原子性时
/// 请自己用 [`SqliteMemoryBackend::with_tx`]。
///
/// 这里的每个方法都**逐字**沿用抽取 trait 之前的实现：SQL、事务边界、
/// 错误处理一律不动。多出来的是 [`MemoryBackend`] 的那一组（`add` /
/// `search` / `decay` / `capabilities`），它们要么是旧方法的薄包装，
/// 要么走与内存后端共享的纯函数（[`crate::store::rank_memories`]）。
pub struct SqliteMemoryBackend {
    conn: Mutex<Connection>,
}

impl SqliteMemoryBackend {
    /// 打开（必要时创建）数据库文件并建表。
    ///
    /// 父目录不会自动创建：静默建目录会把「路径写错」变成
    /// 「在奇怪的地方生成了一个空库」，排查成本更高。
    ///
    /// # 顺序：先建表（新库），再迁移（老库）
    ///
    /// `SCHEMA` 里的 `CREATE TABLE IF NOT EXISTS` 对新库一次性建出最新结构；
    /// 老库那句会被跳过，于是必须靠 [`migrate`] 补列。
    /// 两个动作都是幂等的，重复打开同一个库是安全的。
    pub fn open(path: impl AsRef<std::path::Path>) -> Result<Self> {
        let target = sqlite_target(path.as_ref());
        let conn = Connection::open(&target)?;
        init_connection(&conn)?;
        conn.execute_batch(SCHEMA)?;
        migrate(&conn)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    /// 内存库。供测试与「临时会话」使用。
    pub fn open_in_memory() -> Result<Self> {
        let conn = Connection::open_in_memory()?;
        init_connection(&conn)?;
        conn.execute_batch(SCHEMA)?;
        migrate(&conn)?;
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    /// 当前库的 schema 版本。运维/诊断用。
    pub fn schema_version(&self) -> Result<i64> {
        let guard = self.lock()?;
        read_version(&guard)
    }

    /// 拿锁。锁中毒说明之前有个线程在持锁时 panic，
    /// 此时数据库状态未知 —— 直接转成错误而不是 `unwrap` 再 panic 一次。
    fn lock(&self) -> Result<MutexGuard<'_, Connection>> {
        self.conn
            .lock()
            .map_err(|_| CoreError::Invalid("记忆库锁已中毒（先前有线程 panic）".into()))
    }

    /// 在一个事务里跑一段逻辑。批量写入用它保证全成或全不成。
    pub fn with_tx<T>(&self, f: impl FnOnce(&rusqlite::Transaction<'_>) -> Result<T>) -> Result<T> {
        let mut guard = self.lock()?;
        let tx = guard.transaction()?;
        let out = f(&tx)?;
        tx.commit()?;
        Ok(out)
    }

    /// 写入或更新一条记忆。
    ///
    /// **不更新 `created_at`** —— 见模块文档。
    /// 返回值是「这次是否新建」（`true` = 之前不存在），
    /// 供上层判断要不要触发向量嵌入。
    pub fn upsert(&self, m: &Memory) -> Result<bool> {
        m.validate()?;
        let tags = serde_json::to_string(&m.tags)?;
        // 群维度按 JSON 数组入库。用 `serde_json` 而不是手工拼 `["a","b"]`：
        // 内部 id 是 `grp_` + hex，理论上不含引号，但「理论上」不该是
        // 一个序列化格式的前提。
        let groups = serde_json::to_string(
            &crate::model::normalize_owner(m.owner.clone())
                .map(|o| o.groups)
                .unwrap_or_default(),
        )?;
        let owner = crate::model::normalize_owner(m.owner.clone());
        let guard = self.lock()?;

        // 先探是否存在：SQLite 的 changes() 在 upsert 里无法区分
        // 「插入」与「更新」，而调用方需要这个信息来决定是否重新嵌入。
        let existed: bool = guard
            .query_row(
                "SELECT 1 FROM memories WHERE id = ?1",
                params![m.id],
                |_| Ok(true),
            )
            .optional()?
            .unwrap_or(false);

        guard.execute(
            // 注意 SET 列表里没有 created_at。这是第一道保险。
            r#"
            INSERT INTO memories
                (id, content, kind, title, tags, source, importance,
                 created_at, updated_at, last_hit_at, hit_count, superseded_by, doc_id,
                 owner_user, owner_group, owner_scope, owner_groups, origin_platform, origin_group_name,
                 state, last_used_at, resolution)
            VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20, ?21, ?22)
            ON CONFLICT(id) DO UPDATE SET
                content       = excluded.content,
                kind          = excluded.kind,
                title         = excluded.title,
                tags          = excluded.tags,
                source        = excluded.source,
                importance    = excluded.importance,
                updated_at    = excluded.updated_at,
                last_hit_at   = excluded.last_hit_at,
                hit_count     = excluded.hit_count,
                superseded_by = excluded.superseded_by,
                doc_id        = excluded.doc_id,
                owner_user    = excluded.owner_user,
                owner_group   = excluded.owner_group,
                owner_scope   = excluded.owner_scope,
                owner_groups  = excluded.owner_groups,
                origin_platform   = excluded.origin_platform,
                origin_group_name = excluded.origin_group_name,
                state         = excluded.state,
                last_used_at  = excluded.last_used_at,
                resolution    = excluded.resolution
            "#,
            params![
                m.id,
                m.content,
                m.kind.as_str(),
                m.title,
                tags,
                m.source,
                m.importance,
                m.created_at,
                m.updated_at,
                m.last_hit_at,
                m.hit_count,
                m.superseded_by,
                m.doc_id,
                // 归属：`owner: None` → NULL / '[]' / 'global'。
                // 与改造前的插入完全等价（那时这几列都不存在）。
                owner.as_ref().and_then(|o| o.user.as_deref()),
                // v1 老列：**写维度里的第一个群**（保持「回滚到 v1 还能用」
                // 这条性质）。真正的事实来源是 `owner_groups`。
                owner.as_ref().and_then(|o| o.groups.first()).map(|s| s.as_str()),
                // v1 老列：由维度推导，不再由调用方指定。
                legacy_scope_of(owner.as_ref()),
                groups,
                m.origin.as_ref().and_then(|o| o.platform.as_deref()),
                m.origin.as_ref().and_then(|o| o.group_name.as_deref()),
                m.state.as_str(),
                m.last_used_at,
                m.resolution.as_str(),
            ],
        )?;

        Ok(!existed)
    }

    /// 按 id 取一条。
    pub fn get(&self, id: &str) -> Result<Option<Memory>> {
        let guard = self.lock()?;
        let out = guard
            .query_row(
                &format!("SELECT {COLUMNS} FROM memories WHERE id = ?1"),
                params![id],
                row_to_memory,
            )
            .optional()?;
        out.transpose()
    }

    /// 列出记忆，按 `created_at` 倒序（新的在前）。
    ///
    /// `limit == 0` 时返回空表而不是「全部」：
    /// 分页参数用 0 表达「全部」是常见的语义陷阱，
    /// 一个查询拼错就会把整库拉进内存。
    pub fn list(
        &self,
        kind: Option<MemoryKind>,
        limit: usize,
        offset: usize,
    ) -> Result<Vec<Memory>> {
        if limit == 0 {
            return Ok(Vec::new());
        }
        let guard = self.lock()?;
        let mut out = Vec::new();

        match kind {
            Some(k) => {
                let mut stmt = guard.prepare(&format!(
                    "SELECT {COLUMNS} FROM memories WHERE kind = ?1 \
                     ORDER BY created_at DESC, id ASC LIMIT ?2 OFFSET ?3"
                ))?;
                let rows = stmt.query_map(
                    params![k.as_str(), limit as i64, offset as i64],
                    row_to_memory,
                )?;
                for r in rows {
                    out.push(r??);
                }
            }
            None => {
                let mut stmt = guard.prepare(&format!(
                    "SELECT {COLUMNS} FROM memories \
                     ORDER BY created_at DESC, id ASC LIMIT ?1 OFFSET ?2"
                ))?;
                let rows = stmt.query_map(params![limit as i64, offset as i64], row_to_memory)?;
                for r in rows {
                    out.push(r??);
                }
            }
        }
        Ok(out)
    }

    /// 取全部记忆（供向量重建等离线任务使用）。
    ///
    /// 与 `list` 分开命名，是为了让「全量加载」在代码里显眼 ——
    /// 它不该出现在请求热路径上。
    pub fn list_all(&self) -> Result<Vec<Memory>> {
        let guard = self.lock()?;
        let mut stmt = guard.prepare(&format!(
            "SELECT {COLUMNS} FROM memories ORDER BY created_at DESC, id ASC"
        ))?;
        let rows = stmt.query_map([], row_to_memory)?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r??);
        }
        Ok(out)
    }

    /// 总数。
    pub fn count(&self) -> Result<usize> {
        let guard = self.lock()?;
        let n: i64 = guard.query_row("SELECT COUNT(*) FROM memories", [], |r| r.get(0))?;
        Ok(n as usize)
    }

    /// 按类型计数。给面板展示用。
    pub fn count_by_kind(&self) -> Result<Vec<(MemoryKind, usize)>> {
        let guard = self.lock()?;
        let mut stmt =
            guard.prepare("SELECT kind, COUNT(*) FROM memories GROUP BY kind ORDER BY kind")?;
        let rows = stmt.query_map([], |r| {
            let k: String = r.get(0)?;
            let n: i64 = r.get(1)?;
            Ok((k, n))
        })?;
        let mut out = Vec::new();
        for r in rows {
            let (k, n) = r?;
            // 未知 kind 说明库被手改过，不应静默丢弃 —— 但它也不该让整次统计失败。
            match k.parse::<MemoryKind>() {
                Ok(kind) => out.push((kind, n as usize)),
                Err(_) => tracing::warn!(kind = %k, "跳过未知 kind 的计数行"),
            }
        }
        Ok(out)
    }

    /// 批量记一次命中（`hit_count += 1`，`last_hit_at = now`）。
    ///
    /// 为什么批量：一次召回通常命中 5~20 条，逐条 UPDATE 会产生
    /// 同样多次的写事务，在 WAL 下每次都要 fsync 元数据。
    /// 这里用一条 SQL 完成，且**不改 `updated_at`** ——
    /// 命中不是内容修改，改 updated_at 会让「最近编辑」排序失真。
    ///
    /// 空切片直接返回成功（幂等），避免拼出 `IN ()` 这种非法 SQL。
    pub fn touch_many(&self, ids: &[String]) -> Result<()> {
        if ids.is_empty() {
            return Ok(());
        }
        let now = crate::model::now_ms();
        let guard = self.lock()?;

        // 用 json_each 展开数组，避免手工拼 IN 占位符（长度不定、易注入）。
        // rusqlite 的 bundled SQLite 自带 JSON1 扩展。
        let payload = serde_json::to_string(ids)?;
        guard.execute(
            r#"
            UPDATE memories
               SET hit_count   = hit_count + 1,
                   last_hit_at = ?1
             WHERE id IN (SELECT value FROM json_each(?2))
            "#,
            params![now, payload],
        )?;
        Ok(())
    }

    /// 删除一条。返回是否真的删掉了（`false` = 本来就没有）。
    pub fn delete(&self, id: &str) -> Result<bool> {
        let guard = self.lock()?;
        let n = guard.execute("DELETE FROM memories WHERE id = ?1", params![id])?;
        Ok(n > 0)
    }

    /// 清空整表，返回删除条数。
    ///
    /// 用 `DELETE` 而不是 `DROP TABLE`：保留表结构与索引，
    /// 调用方不需要重新 open。
    pub fn wipe(&self) -> Result<usize> {
        let guard = self.lock()?;
        let n = guard.execute("DELETE FROM memories", [])?;
        Ok(n)
    }

    /// 把某条标记为「已被取代」。
    ///
    /// 软删除而不是物理删除：旧结论仍在库里，
    /// 回溯「为什么当时这么答」才有据可查。
    pub fn mark_superseded(&self, old_id: &str, new_id: &str) -> Result<bool> {
        let now = crate::model::now_ms();
        let guard = self.lock()?;
        let n = guard.execute(
            "UPDATE memories SET superseded_by = ?1, updated_at = ?2 WHERE id = ?3",
            params![new_id, now, old_id],
        )?;
        Ok(n > 0)
    }

    /// 回填向量库 id。
    pub fn set_doc_id(&self, id: &str, doc_id: Option<&str>) -> Result<bool> {
        let guard = self.lock()?;
        let n = guard.execute(
            "UPDATE memories SET doc_id = ?1 WHERE id = ?2",
            params![doc_id, id],
        )?;
        Ok(n > 0)
    }

    /// 读取原始 `created_at`。
    ///
    /// 单独提供一个只读锚点查询，方便测试与运维核对
    /// 「这条记忆到底什么时候进来的」，不必反序列化整条记录。
    pub fn created_at_of(&self, id: &str) -> Result<Option<i64>> {
        let guard = self.lock()?;
        let v = guard
            .query_row(
                "SELECT created_at FROM memories WHERE id = ?1",
                params![id],
                |r| r.get(0),
            )
            .optional()?;
        Ok(v)
    }

    // -----------------------------------------------------------------------
    // 生命周期：状态迁移
    // -----------------------------------------------------------------------

    /// 设置一条记忆的状态。返回是否真的改了（`false` = 不存在或本来就是它）。
    ///
    /// # 为什么 `Disabled` 是终态（不接受 `Disabled → Active`）
    ///
    /// 「用户明确表示别用了」之后再被自动复活，是最坏的一类行为：
    /// 用户以为自己关掉了它。所以这里允许 `Disabled → Silent`
    /// （人工介入的降级，让维护流程能碰它）但**不**允许它自己回到 `Active`；
    /// 复活走 [`Self::touch_state`]（用户真的用了它）。
    ///
    /// 说得更直白：这个方法只服务 cron。人工改库另说。
    pub fn set_state(&self, id: &str, state: crate::model::MemoryState) -> Result<bool> {
        let now = crate::model::now_ms();
        let guard = self.lock()?;
        let n = guard.execute(
            "UPDATE memories SET state = ?1, updated_at = ?2 \
              WHERE id = ?3 AND state <> ?1",
            params![state.as_str(), now, id],
        )?;
        Ok(n > 0)
    }

    /// 一条记忆当前的状态。不存在返回 `Ok(None)`。
    pub fn state_of(&self, id: &str) -> Result<Option<crate::model::MemoryState>> {
        let guard = self.lock()?;
        let s: Option<String> = guard
            .query_row("SELECT state FROM memories WHERE id = ?1", params![id], |r| {
                r.get(0)
            })
            .optional()?;
        match s {
            None => Ok(None),
            Some(s) => Ok(Some(s.parse().unwrap_or(crate::model::MemoryState::Disabled))),
        }
    }

    /// 给一批记忆打「被检索用到过」的标记（`last_used_at = now`）。
    ///
    /// 与 [`Self::touch_many`] 分开：那个是「模型看到了」（写 `hit_count`
    /// 与 `last_hit_at`），这个是「进了候选集」（只写 `last_used_at`）。
    /// 被隐私决议 omit 掉的记忆走这条 —— 模型没看到，但它确实被用到了。
    pub fn mark_used_many(&self, ids: &[String], now_ms: i64) -> Result<usize> {
        if ids.is_empty() {
            return Ok(0);
        }
        let payload = serde_json::to_string(ids)?;
        let guard = self.lock()?;
        let n = guard.execute(
            "UPDATE memories SET last_used_at = ?1 \
              WHERE id IN (SELECT value FROM json_each(?2))",
            params![now_ms, payload],
        )?;
        Ok(n)
    }

    // -----------------------------------------------------------------------
    // 生命周期：召回打点（recall_log）
    // -----------------------------------------------------------------------

    /// 记一次「在某个会话里召回到了这条记忆」。
    ///
    /// 幂等：`(memory_id, session_id)` 是主键，同一会话里召回一百次
    /// 只有一行。这正是**按会话而不是按轮数**统计频率的必要条件 ——
    /// 按轮数统计会随 `Session.max_turns` 裁掉旧轮次而让分母缩水，
    /// 于是老记忆看起来「越来越常被用」。
    pub fn log_recall(
        &self,
        memory_id: &str,
        session_id: &str,
        owner_user: Option<&str>,
        now_ms: i64,
    ) -> Result<()> {
        let guard = self.lock()?;
        guard.execute(
            "INSERT INTO recall_log (memory_id, session_id, owner_user, at_ms) \
             VALUES (?1, ?2, ?3, ?4) \
             ON CONFLICT(memory_id, session_id) DO UPDATE SET at_ms = excluded.at_ms",
            params![memory_id, session_id, owner_user, now_ms],
        )?;
        Ok(())
    }

    /// 批量版 [`Self::log_recall`]。一次写入一个会话里的全部命中。
    pub fn log_recall_many(
        &self,
        memory_ids: &[String],
        session_id: &str,
        owner_user: Option<&str>,
        now_ms: i64,
    ) -> Result<usize> {
        if memory_ids.is_empty() {
            return Ok(0);
        }
        let mut guard = self.lock()?;
        let tx = guard.transaction()?;
        let mut n = 0usize;
        for id in memory_ids {
            tx.execute(
                "INSERT INTO recall_log (memory_id, session_id, owner_user, at_ms) \
                 VALUES (?1, ?2, ?3, ?4) \
                 ON CONFLICT(memory_id, session_id) DO UPDATE SET at_ms = excluded.at_ms",
                params![id, session_id, owner_user, now_ms],
            )?;
            n += 1;
        }
        tx.commit()?;
        Ok(n)
    }

    /// 一条记忆在多少个**不同会话**里被召回过。
    pub fn recall_session_count(&self, memory_id: &str) -> Result<usize> {
        let guard = self.lock()?;
        let n: i64 = guard.query_row(
            "SELECT COUNT(DISTINCT session_id) FROM recall_log WHERE memory_id = ?1",
            params![memory_id],
            |r| r.get(0),
        )?;
        Ok(n as usize)
    }

    /// 某个 owner（或全体，`None` 时）相关的**总会话数**。
    ///
    /// 这是相对频率的**分母**。语义是「这个人的记忆一共在多少个会话里
    /// 被检索过」—— 用 `recall_log` 里的 distinct session 数，而不是
    /// 对话轮数。
    ///
    /// `owner_user = None` 时统计全部会话（全局记忆的 owner 就是 None）。
    pub fn total_recall_sessions(&self, owner_user: Option<&str>) -> Result<usize> {
        let guard = self.lock()?;
        let n: i64 = match owner_user {
            Some(u) => guard.query_row(
                "SELECT COUNT(DISTINCT session_id) FROM recall_log WHERE owner_user = ?1",
                params![u],
                |r| r.get(0),
            )?,
            None => guard.query_row(
                "SELECT COUNT(DISTINCT session_id) FROM recall_log WHERE owner_user IS NULL",
                [],
                |r| r.get(0),
            )?,
        };
        Ok(n as usize)
    }

    /// 清理很久以前的打点（保留窗口之外的行）。
    ///
    /// 为什么要清理：`recall_log` 的增长速度是「每次召回 × 命中的条数」，
    /// 而生命周期只需要最近 N 天的数据。不清的话它会比记忆表大一个量级。
    ///
    /// 返回删除条数。
    pub fn prune_recall_log(&self, before_ms: i64) -> Result<usize> {
        let guard = self.lock()?;
        let n = guard.execute("DELETE FROM recall_log WHERE at_ms < ?1", params![before_ms])?;
        Ok(n)
    }

    // -----------------------------------------------------------------------
    // 简化链：原文归档
    // -----------------------------------------------------------------------

    /// 把一条记忆的**原文正文**归档进 `memory_originals`。
    ///
    /// # 何时调用
    ///
    /// 只在一次**成功的**压缩之后。压缩失败/没压缩时不要调它 ——
    /// 一张没有对应压缩记录的档案行是纯垃圾，而且会让「这条记忆压过没有」
    /// 这件事变得不可判定。
    ///
    /// # 幂等
    ///
    /// `memory_id` 是主键，`ON CONFLICT DO NOTHING` 让重复归档什么都不做。
    /// 这一点是必需的：同一条原文可能被压两次（第一次压成 Summary，
    /// 后来再压成 Kernel），而**原文只有一份** —— 第二次归档时
    /// 表里已经存着它了，覆盖成一样的内容毫无意义，覆盖成别的内容
    /// 反而会毁掉最初的原文。
    ///
    /// # 为什么独立成一个方法而不是塞进 `delete_and_archive`
    ///
    /// 「先归档、再删」是两步，中间可能被打断。分开之后，被打断的结果是
    /// **原文还在库里、档案里也有一份** —— 那是最安全的中间态。
    /// 合成一个事务反而会在「档案写成功、删失败」时回滚掉档案，
    /// 而那时原文还在，什么损失都没有，只是白做一次。
    pub fn archive_original(&self, id: &str, content: &str, created_at: i64) -> Result<bool> {
        let now = crate::model::now_ms();
        let guard = self.lock()?;
        let n = guard.execute(
            "INSERT INTO memory_originals (memory_id, content, created_at, archived_at) \
             VALUES (?1, ?2, ?3, ?4) \
             ON CONFLICT(memory_id) DO NOTHING",
            params![id, content, created_at, now],
        )?;
        Ok(n > 0)
    }

    /// 读一条已归档的原文。没有归档过返回 `Ok(None)`。
    pub fn original_of(&self, id: &str) -> Result<Option<String>> {
        let guard = self.lock()?;
        let out = guard
            .query_row(
                "SELECT content FROM memory_originals WHERE memory_id = ?1",
                params![id],
                |r| r.get::<_, String>(0),
            )
            .optional()?;
        Ok(out)
    }

    /// 已归档原文的条数。运维/诊断用。
    pub fn archived_count(&self) -> Result<usize> {
        let guard = self.lock()?;
        let n: i64 = guard.query_row("SELECT COUNT(*) FROM memory_originals", [], |r| r.get(0))?;
        Ok(n as usize)
    }

    /// 按分辨率列出一批记忆（压缩扫描用）。
    ///
    /// # 为什么需要它
    ///
    /// 压缩任务要问的是「哪些记录在 `Full` 且状态允许维护」。
    /// 走 `list_all` + Rust 侧过滤会把整库正文读进内存（一条几 KB，
    /// 万级库就是几十 MB），而这个查询只需要 id 与三列。
    ///
    /// `limit == 0` 返回空表 —— 与 [`Self::list`] 同一口径（0 不表示「全部」）。
    pub fn list_ids_by_resolution(
        &self,
        resolution: crate::model::Resolution,
        limit: usize,
    ) -> Result<Vec<String>> {
        if limit == 0 {
            return Ok(Vec::new());
        }
        let guard = self.lock()?;
        let mut stmt = guard.prepare(
            "SELECT id FROM memories WHERE resolution = ?1 \
             ORDER BY created_at DESC, id ASC LIMIT ?2",
        )?;
        let rows = stmt.query_map(params![resolution.as_str(), limit as i64], |r| {
            r.get::<_, String>(0)
        })?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    /// 只改一条记忆的分辨率。返回是否真的改了（`false` = 不存在或本来就是它）。
    ///
    /// # 为什么不复用 `upsert`
    ///
    /// `upsert` 会重写整条记录（含 `updated_at`），而「压缩」不是内容修改 ——
    /// 它不该刷新「最近编辑」这个语义。与 `mark_used_many` 不动
    /// `updated_at` 是同一条道理。
    ///
    /// 但**内容确实变了**（压成了摘要），所以 `updated_at` 在压缩路径上
    /// 由 [`crate::store::life::CompressionOutcome`] 单独决定是否刷新。
    /// 这个方法只负责那一列。
    pub fn set_resolution(
        &self,
        id: &str,
        resolution: crate::model::Resolution,
    ) -> Result<bool> {
        let guard = self.lock()?;
        let n = guard.execute(
            "UPDATE memories SET resolution = ?1 WHERE id = ?2 AND resolution <> ?1",
            params![resolution.as_str(), id],
        )?;
        Ok(n > 0)
    }
}

/// 向后兼容别名。新代码用 `SqliteMemoryBackend` 或 `Arc<dyn MemoryBackend>`。
///
/// 保留它的理由很实际：`jarvis-brain` / `jarvis` 里几十处
/// `MemoryStore::open(..)` / `Arc<MemoryStore>` 不必改一行，
/// 而类型层面它**就是** `SqliteMemoryBackend` —— 不是包装、不是适配器，
/// 所以行为逐字不变。等上层真需要可替换后端时，改的是构造那一处，
/// 不是整个调用树。
pub type MemoryStore = SqliteMemoryBackend;
/// [`MemoryBackend`] 的 SQLite 实现。
///
/// 这里的四个方法刻意走**与内存后端完全相同的纯函数**：
/// - `search` → [`crate::store::rank_memories`]（过滤/打分/排序/翻页都在那里）
/// - `decay`  → [`crate::store::apply_decay`]
///
/// 为什么不在 SQL 里做过滤（`WHERE content LIKE ...`）：LIKE 的大小写折叠
/// 只对 ASCII 生效，中文与带音标文本在两边会给出不同结果，
/// 「换个后端答案就变」正是这层抽象要消灭的东西。
/// 代价是全表进内存排序 —— 单机记忆库的量级（万级）下可以接受，
/// 真正的大库该由 `capabilities().full_text_search = true` 的后端自己优化。
impl MemoryBackend for SqliteMemoryBackend {
    fn add(&self, memory: &Memory) -> Result<()> {
        self.upsert(memory)?;
        Ok(())
    }

    fn get(&self, id: &str) -> Result<Option<Memory>> {
        SqliteMemoryBackend::get(self, id)
    }

    fn search(&self, query: &SearchQuery) -> Result<Vec<Memory>> {
        if query.limit == 0 {
            return Ok(Vec::new());
        }
        let all = self.list_all()?;
        Ok(crate::store::rank_memories(all, query))
    }

    fn list_all(&self) -> Result<Vec<Memory>> {
        SqliteMemoryBackend::list_all(self)
    }

    fn count(&self) -> Result<usize> {
        SqliteMemoryBackend::count(self)
    }

    fn delete(&self, id: &str) -> Result<bool> {
        SqliteMemoryBackend::delete(self, id)
    }

    fn decay(&self, now_ms: i64) -> Result<usize> {
        let policy = crate::store::DecayPolicy::default();
        // 读-算-写必须在同一个事务里：否则并发 decay 会各自读到旧值再写回，
        // 后写的覆盖先写的（同一个公式下结果一样，但一旦策略变了就是丢更新）。
        self.with_tx(|tx| {
            let mut changed = 0usize;
            let mut stmt = tx.prepare(&format!("SELECT {COLUMNS} FROM memories"))?;
            let rows = stmt.query_map([], row_to_memory)?;
            let mut pending: Vec<(String, f32)> = Vec::new();
            for r in rows {
                let mut m = match r? {
                    Ok(m) => m,
                    // 单条脏数据不该让整库衰减失败：跳过并记账。
                    Err(e) => {
                        tracing::warn!(error = %e, "衰减：跳过一条脏记录");
                        continue;
                    }
                };
                if crate::store::apply_decay(&mut m, now_ms, &policy) {
                    pending.push((m.id, m.importance));
                }
            }
            drop(stmt);
            for (id, importance) in pending {
                // 同样不碰 created_at / updated_at：衰减不是内容修改。
                tx.execute(
                    "UPDATE memories SET importance = ?1 WHERE id = ?2",
                    params![importance, id],
                )?;
                changed += 1;
            }
            Ok(changed)
        })
    }

    fn capabilities(&self) -> BackendCapabilities {
        BackendCapabilities {
            // 口径是「能命中正文任意位置的词」，子串匹配满足它；
            // 但**没有**倒排索引加速 —— 上层若想按 FTS 的代价模型做规划，
            // 应该自己去测，别把这条当性能承诺。
            full_text_search: true,
            // `with_tx` 提供了真事务。
            transactions: true,
            // SQLite 单写者：并发写会被库锁串行化。
            concurrent_writes: false,
        }
    }
}
/// SELECT 列表。集中一处，避免 get/list 两支查询的列序漂移
/// （列序漂移会让 `row_to_memory` 静默取错字段，且类型相同不会报错）。
///
/// 新增的 5 列**追加在末尾**，与 [`row_to_memory`] 的索引严格对应。
const COLUMNS: &str = "id, content, kind, title, tags, source, importance, \
                       created_at, updated_at, last_hit_at, hit_count, superseded_by, doc_id, \
                       owner_user, owner_group, owner_scope, origin_platform, origin_group_name, \
                       owner_groups, state, last_used_at, resolution";

/// 行 → 模型。
///
/// 返回 `Result<Result<Memory>>`：外层是 SQL 取列失败，内层是业务校验失败
/// （未知 kind、脏 tags、importance 越界）。分开是因为前者说明 schema 坏了
/// 该整体失败，后者只是这一条脏了。
fn row_to_memory(r: &Row<'_>) -> rusqlite::Result<Result<Memory>> {
    let kind_s: String = r.get(2)?;
    let tags_s: String = r.get(4)?;
    let id: String = r.get(0)?;

    let kind = match kind_s.parse::<MemoryKind>() {
        Ok(k) => k,
        Err(e) => return Ok(Err(e)),
    };
    let tags: Vec<String> = match serde_json::from_str(&tags_s) {
        Ok(t) => t,
        Err(e) => {
            return Ok(Err(CoreError::Invalid(format!(
                "记忆 {id} 的 tags 不是合法 JSON 数组: {e}"
            ))))
        }
    };

    // 归属 → `Option<MemoryOwner>`（混合维度）。
    //
    // 事实来源是 `owner_groups`（索引 18）与 `owner_user`（13）。
    // `owner_scope`（15）与 `owner_group`（14）是 v1 遗留列，**只在
    // `owner_groups` 是空数组时**用作兜底：
    //
    //   - 正常情况：v2 写入总会写 `owner_groups`（哪怕 `'[]'`），
    //     所以走后一条分支时说明这是一条从没被 v2 写过的行
    //     （迁移没跑完、或库被外部 SQL 手改过）。
    //   - 兜底时用 `OwnerScope::to_owner` 做与迁移完全相同的翻译，
    //     而不是另写一份 —— 两处各写一份，迟早在「group 作用域要不要
    //     保留 user」这种细节上分叉。那个细节分叉就是隐私事故。
    let groups_json: String = r.get(18)?;
    let mut groups: Vec<String> = serde_json::from_str(&groups_json).map_err(|e| {
        rusqlite::Error::FromSqlConversionFailure(
            18,
            rusqlite::types::Type::Text,
            Box::new(std::io::Error::other(format!(
                "记忆 {id} 的 owner_groups 不是合法 JSON 数组: {e}"
            ))),
        )
    })?;
    let user: Option<String> = r.get(13)?;

    let owner = if groups.is_empty() && user.is_none() {
        // 维度都空 —— 但 v1 遗留列可能还说着话（迁移没跑完的库）。
        // 这是 `OwnerScope` 唯一的**读取**点，所以整块 allow(deprecated)：
        // 别的代码不该再碰这个类型。
        #[allow(deprecated)]
        {
            let scope_s: String = r.get(15)?;
            let legacy_group: Option<String> = r.get(14)?;
            let legacy_user: Option<String> = user.clone();
            match scope_s.parse::<crate::model::memory::OwnerScope>() {
                // 走迁移同一份翻译逻辑（`to_owner`），不另写一份。
                Ok(scope) => {
                    let translated = scope.to_owner(legacy_user, legacy_group);
                    match translated {
                        // `to_owner` 对 Global 返回 None；对「private 但没 user」
                        // 返回 `Some(空 owner)` —— 那种数据在 v1 里本来就不可见，
                        // 必须保持不可见，所以**不能**在这里归一成 None。
                        Some(o) if o.is_global() => Some(o),
                        other => other,
                    }
                }
                // 未知 scope：库坏了。与 v1 的 `row_to_memory` 同语义。
                Err(e) => return Ok(Err(e)),
            }
        }
    } else {
        groups.sort();
        groups.dedup();
        let o = crate::model::MemoryOwner { user, groups };
        crate::model::normalize_owner(Some(o))
    };

    // 来源两列 → `Option<MemoryOrigin>`。两列都空 = 不知道来源。
    let origin = {
        let platform: Option<String> = r.get(16)?;
        let group_name: Option<String> = r.get(17)?;
        let o = crate::model::MemoryOrigin {
            platform,
            group_name,
        };
        if o.is_empty() {
            None
        } else {
            Some(o)
        }
    };

    // 生命周期两列 → `MemoryState` + `last_used_at`。
    //
    // 未知 state 值**不**让整条记录读不出来：那是「库被手改过」的迹象，
    // 而一条读不出来的记忆等于被删了。降级成 `Disabled` 更诚实 ——
    // 它绝不会被检索（最保守），而且面板上能看见它、能修它。
    let state_s: String = r.get(19)?;
    let state = match state_s.parse::<crate::model::MemoryState>() {
        Ok(s) => s,
        Err(_) => {
            tracing::warn!(id = %id, state = %state_s, "未知的记忆状态，降级成 disabled");
            crate::model::MemoryState::Disabled
        }
    };

    // 分辨率（索引 21）→ `Resolution`。
    //
    // 两处兜底都指向**保守的那一侧**（`Full` = 永不真删）：
    //
    // - **未知值**：库被手改过（`'summaryy'` 之类）。降到 `Full` 意味着
    //   这条记忆不会被物理删除 —— 宁可留一条垃圾，也不要删掉一条原文。
    // - **NULL**：理论上不可能（列是 `NOT NULL DEFAULT 'full'`），
    //   但一个外部脚本用 `INSERT OR REPLACE` 绕过来时仍可能造出 NULL。
    //   同样落到 `Full`。
    let resolution_s: Option<String> = r.get(21)?;
    let resolution = match resolution_s.as_deref() {
        Some(s) => match s.parse::<crate::model::Resolution>() {
            Ok(res) => res,
            Err(_) => {
                tracing::warn!(
                    id = %id,
                    resolution = %s,
                    "未知的记忆分辨率，降级成 full（保守：不会因此被物理删除）"
                );
                crate::model::Resolution::Full
            }
        },
        None => {
            tracing::warn!(id = %id, "记忆的 resolution 是 NULL，按 full 处理");
            crate::model::Resolution::Full
        }
    };

    let m = Memory {
        id,
        content: r.get(1)?,
        kind,
        title: r.get(3)?,
        tags,
        source: r.get(5)?,
        importance: r.get::<_, f64>(6)? as f32,
        created_at: r.get(7)?,
        updated_at: r.get(8)?,
        last_hit_at: r.get(9)?,
        hit_count: r.get::<_, i64>(10)? as u32,
        last_used_at: r.get(20)?,
        state,
        superseded_by: r.get(11)?,
        doc_id: r.get(12)?,
        owner,
        origin,
        resolution,
    };

    // 读路径也校验：老库/手改数据里的 importance=3.7 必须被发现，
    // 而不是悄悄流进召回打分。
    match m.validate() {
        Ok(()) => Ok(Ok(m)),
        Err(e) => Ok(Err(e)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn store() -> MemoryStore {
        MemoryStore::open_in_memory().unwrap()
    }

    #[test]
    fn roundtrip_all_fields() {
        let s = store();
        let m = Memory::new("用户主力机是 5600X", MemoryKind::Fact)
            .with_title("硬件")
            .with_tags(["硬件", "amd"])
            .with_source("user:explicit")
            .with_importance(0.83);

        assert!(s.upsert(&m).unwrap(), "首次写入应报「新建」");

        let back = s.get(&m.id).unwrap().expect("应能读回");
        assert_eq!(back.id, m.id);
        assert_eq!(back.content, m.content);
        assert_eq!(back.kind, m.kind);
        assert_eq!(back.title, m.title);
        assert_eq!(back.tags, m.tags);
        assert_eq!(back.source, m.source);
        assert!((back.importance - 0.83).abs() < 1e-6);
        assert_eq!(back.created_at, m.created_at);
        assert_eq!(back.hit_count, 0);
        assert!(back.superseded_by.is_none());
        assert!(back.doc_id.is_none());
    }

    #[test]
    fn upsert_does_not_change_created_at() {
        let s = store();
        let m = Memory::new("原始内容", MemoryKind::Event);
        s.upsert(&m).unwrap();
        let created = s.created_at_of(&m.id).unwrap().unwrap();

        // 模拟「两百毫秒后改内容」
        let mut edited = m.clone();
        edited.content = "改过的内容".into();
        edited.updated_at = created + 200;
        edited.importance = 0.9;
        assert!(!s.upsert(&edited).unwrap(), "第二次写入应报「更新」");

        let back = s.get(&m.id).unwrap().unwrap();
        assert_eq!(back.created_at, created, "created_at 被 upsert 改写了");
        assert_eq!(back.content, "改过的内容");
        assert_eq!(back.updated_at, created + 200);
        assert!((back.importance - 0.9).abs() < 1e-6);
    }

    #[test]
    fn upsert_rejects_invalid_memory() {
        let s = store();
        let mut m = Memory::new("x", MemoryKind::Fact);
        m.content = "   ".into();
        assert!(matches!(s.upsert(&m), Err(CoreError::Invalid(_))));
        assert_eq!(s.count().unwrap(), 0, "脏数据不该入库");
    }

    #[test]
    fn touch_many_updates_hit_count_and_last_hit() {
        let s = store();
        let a = Memory::new("a", MemoryKind::Fact);
        let b = Memory::new("b", MemoryKind::Fact);
        let c = Memory::new("c", MemoryKind::Fact);
        for m in [&a, &b, &c] {
            s.upsert(m).unwrap();
        }

        s.touch_many(&[a.id.clone(), b.id.clone()]).unwrap();

        let ra = s.get(&a.id).unwrap().unwrap();
        let rb = s.get(&b.id).unwrap().unwrap();
        let rc = s.get(&c.id).unwrap().unwrap();

        assert_eq!(ra.hit_count, 1);
        assert!(ra.last_hit_at > 0);
        assert_eq!(rb.hit_count, 1);
        assert_eq!(rc.hit_count, 0, "未命中的条目不该被加计数");
        assert_eq!(rc.last_hit_at, 0);

        // 再来一次，计数应累加而非重置
        s.touch_many(std::slice::from_ref(&a.id)).unwrap();
        assert_eq!(s.get(&a.id).unwrap().unwrap().hit_count, 2);
    }

    #[test]
    fn touch_many_does_not_touch_updated_at() {
        let s = store();
        let m = Memory::new("x", MemoryKind::Fact);
        s.upsert(&m).unwrap();
        s.touch_many(std::slice::from_ref(&m.id)).unwrap();
        let back = s.get(&m.id).unwrap().unwrap();
        assert_eq!(
            back.updated_at, m.updated_at,
            "命中不该算作内容修改，updated_at 不应变动"
        );
    }

    #[test]
    fn touch_many_on_empty_slice_is_noop() {
        let s = store();
        // 空切片不能拼出 `IN ()`（非法 SQL）
        assert!(s.touch_many(&[]).is_ok());
    }

    #[test]
    fn touch_many_ignores_unknown_ids() {
        let s = store();
        let m = Memory::new("x", MemoryKind::Fact);
        s.upsert(&m).unwrap();
        assert!(s.touch_many(&["不存在的-id".into(), m.id.clone()]).is_ok());
        assert_eq!(s.get(&m.id).unwrap().unwrap().hit_count, 1);
    }

    #[test]
    fn list_filters_and_orders() {
        let s = store();
        let mut old = Memory::new("老事实", MemoryKind::Fact);
        old.created_at = 1_000;
        old.updated_at = 1_000;
        let mut new = Memory::new("新事实", MemoryKind::Fact);
        new.created_at = 2_000;
        new.updated_at = 2_000;
        let ev = Memory::new("事件", MemoryKind::Event);

        s.upsert(&old).unwrap();
        s.upsert(&new).unwrap();
        s.upsert(&ev).unwrap();

        let facts = s.list(Some(MemoryKind::Fact), 10, 0).unwrap();
        assert_eq!(facts.len(), 2);
        assert_eq!(facts[0].content, "新事实", "应按 created_at 倒序");
        assert_eq!(facts[1].content, "老事实");

        let events = s.list(Some(MemoryKind::Event), 10, 0).unwrap();
        assert_eq!(events.len(), 1);

        let all = s.list(None, 10, 0).unwrap();
        assert_eq!(all.len(), 3);

        // 分页
        let page2 = s.list(Some(MemoryKind::Fact), 1, 1).unwrap();
        assert_eq!(page2.len(), 1);
        assert_eq!(page2[0].content, "老事实");
    }

    #[test]
    fn list_with_zero_limit_returns_empty() {
        let s = store();
        s.upsert(&Memory::new("x", MemoryKind::Fact)).unwrap();
        assert!(
            s.list(None, 0, 0).unwrap().is_empty(),
            "limit=0 不该等于全量"
        );
    }

    #[test]
    fn count_by_kind_groups() {
        let s = store();
        s.upsert(&Memory::new("a", MemoryKind::Fact)).unwrap();
        s.upsert(&Memory::new("b", MemoryKind::Fact)).unwrap();
        s.upsert(&Memory::new("c", MemoryKind::Task)).unwrap();

        let grouped = s.count_by_kind().unwrap();
        assert_eq!(grouped.len(), 2);
        assert!(grouped.contains(&(MemoryKind::Fact, 2)));
        assert!(grouped.contains(&(MemoryKind::Task, 1)));
    }

    #[test]
    fn delete_reports_presence() {
        let s = store();
        let m = Memory::new("x", MemoryKind::Fact);
        s.upsert(&m).unwrap();
        assert!(s.delete(&m.id).unwrap());
        assert!(!s.delete(&m.id).unwrap(), "重复删除应报 false");
        assert!(s.get(&m.id).unwrap().is_none());
    }

    #[test]
    fn wipe_clears_all_and_keeps_schema() {
        let s = store();
        for i in 0..3 {
            s.upsert(&Memory::new(format!("m{i}"), MemoryKind::Fact))
                .unwrap();
        }
        assert_eq!(s.wipe().unwrap(), 3);
        assert_eq!(s.count().unwrap(), 0);
        // 表还在，能继续写
        assert!(s.upsert(&Memory::new("again", MemoryKind::Fact)).unwrap());
    }

    #[test]
    fn supersede_and_doc_id_roundtrip() {
        let s = store();
        let old = Memory::new("旧结论", MemoryKind::Fact);
        let new = Memory::new("新结论", MemoryKind::Fact);
        s.upsert(&old).unwrap();
        s.upsert(&new).unwrap();

        assert!(s.mark_superseded(&old.id, &new.id).unwrap());
        let back = s.get(&old.id).unwrap().unwrap();
        assert_eq!(back.superseded_by.as_deref(), Some(new.id.as_str()));
        assert!(back.is_superseded());

        assert!(s.set_doc_id(&new.id, Some("vec-1")).unwrap());
        assert_eq!(
            s.get(&new.id).unwrap().unwrap().doc_id.as_deref(),
            Some("vec-1")
        );
        assert!(s.set_doc_id(&new.id, None).unwrap());
        assert!(s.get(&new.id).unwrap().unwrap().doc_id.is_none());
    }

    #[test]
    fn survives_reopen_on_disk() {
        // 关键回归：数据真的落盘了，不是内存假象。
        let dir = std::env::temp_dir().join(format!("jarvis-core-mem-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("memories.db");

        let id = {
            let s = MemoryStore::open(&path).unwrap();
            let m = Memory::new("落盘验证", MemoryKind::Fact);
            s.upsert(&m).unwrap();
            m.id
        };

        let s2 = MemoryStore::open(&path).unwrap();
        let back = s2.get(&id).unwrap().expect("重开后应还在");
        assert_eq!(back.content, "落盘验证");

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn with_tx_rolls_back_on_error() {
        let s = store();
        let err = s.with_tx(|tx| {
            tx.execute(
                "INSERT INTO memories (id, content, kind, created_at, updated_at) \
                 VALUES ('t1','内容','fact',1,1)",
                [],
            )?;
            Err::<(), _>(CoreError::Invalid("故意失败".into()))
        });
        assert!(err.is_err());
        assert_eq!(s.count().unwrap(), 0, "事务失败后不该留下半条数据");
    }

    // -----------------------------------------------------------------------
    // 迁移：旧 schema 的库 + 有数据
    // -----------------------------------------------------------------------

    /// 造一个「改造之前」的库：建旧表、写数据、`user_version = 0`。
    ///
    /// 这是迁移测试的地基。故意**不复用** `SCHEMA` 常量 ——
    /// 复用的话「老库结构」会跟着新代码一起演进，
    /// 测试就永远绿，而真实老用户的库打不开。
    fn make_legacy_db(path: &std::path::Path) -> (String, String) {
        let conn = Connection::open(path).unwrap();
        conn.execute_batch(
            r#"
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                kind TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '[]',
                source TEXT NOT NULL DEFAULT '',
                importance REAL NOT NULL DEFAULT 0.5,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                last_hit_at INTEGER NOT NULL DEFAULT 0,
                hit_count INTEGER NOT NULL DEFAULT 0,
                superseded_by TEXT,
                doc_id TEXT
            );
            CREATE INDEX idx_mem_kind ON memories(kind);
            CREATE INDEX idx_mem_created ON memories(created_at);
            "#,
        )
        .unwrap();
        // 关键：**不**设 user_version（默认 0）。
        conn.execute(
            "INSERT INTO memories (id, content, kind, title, tags, source, importance, \
             created_at, updated_at, last_hit_at, hit_count) \
             VALUES ('old-1', '老结论：用 SQLite', 'fact', '存储', '[\"db\"]', 'user:explicit', \
             0.8, 1000, 1000, 0, 3)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO memories (id, content, kind, created_at, updated_at) \
             VALUES ('old-2', '老事件：部署了服务', 'event', 2000, 2000)",
            [],
        )
        .unwrap();
        // 确认老库确实没有新列
        assert!(!has_column(&conn, "memories", "owner_user").unwrap());
        assert!(!has_column(&conn, "memories", "owner_scope").unwrap());
        drop(conn);
        ("old-1".into(), "old-2".into())
    }

    #[test]
    fn migrates_legacy_db_without_error_and_keeps_data() {
        let dir = std::env::temp_dir().join(format!("jarvis-mig-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("old.db");
        let (id1, id2) = make_legacy_db(&path);

        // 用新代码打开：不该报错
        let s = MemoryStore::open(&path).expect("旧库必须能被新代码打开");
        assert_eq!(s.count().unwrap(), 2, "老数据必须还在");
        assert_eq!(s.schema_version().unwrap(), SCHEMA_VERSION, "版本号应升到最新");

        // 老数据逐字段完好（不能被迁移弄丢任何一列）
        let m1 = s.get(&id1).unwrap().expect("old-1 应还在");
        assert_eq!(m1.content, "老结论：用 SQLite");
        assert_eq!(m1.title, "存储");
        assert_eq!(m1.tags, vec!["db".to_string()]);
        assert_eq!(m1.source, "user:explicit");
        assert!((m1.importance - 0.8).abs() < 1e-6);
        assert_eq!(m1.created_at, 1000);
        assert_eq!(m1.hit_count, 3);

        // 语义：改造前写的记忆 = 全局
        assert!(m1.owner.is_none(), "老数据必须被当成全局（owner = None）");
        assert!(m1.is_global_scope());
        assert!(m1.origin.is_none(), "老数据没有来源信息");
        assert!(s.get(&id2).unwrap().unwrap().owner.is_none());

        // 检索行为与改造前一致：老数据对任何人可见
        let by_bob = s
            .search(
                &SearchQuery::new("老结论")
                    .with_limit(10)
                    .with_owner(Some(crate::store::OwnerFilter::private("usr_bob"))),
            )
            .unwrap();
        assert_eq!(by_bob.len(), 1, "老数据应被任何人看到");
        assert_eq!(by_bob[0].id, id1);

        // 新写入的记忆能带 owner —— 与老数据共存
        let new_private = Memory::new("新写的私事", MemoryKind::Pref)
            .with_owner(Some(crate::model::MemoryOwner::private("usr_bob")));
        s.upsert(&new_private).unwrap();
        let back = s.get(&new_private.id).unwrap().unwrap();
        assert_eq!(back.owner.as_ref().unwrap().user.as_deref(), Some("usr_bob"));
        assert_eq!(s.count().unwrap(), 3);

        // 而这条新记忆**不会**被 Alice 看到
        let by_alice = s
            .search(
                &SearchQuery::new("私事")
                    .with_limit(10)
                    .with_owner(Some(crate::store::OwnerFilter::private("usr_alice"))),
            )
            .unwrap();
        assert!(by_alice.is_empty(), "迁移后的新数据也必须有隐私边界");

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn migration_is_idempotent_across_reopens() {
        let dir = std::env::temp_dir().join(format!("jarvis-mig2-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("old.db");
        let (id1, _) = make_legacy_db(&path);

        // 连开五次：每次都会跑一遍「必要时迁移」，必须不报错、不改数据。
        for i in 0..5 {
            let s = MemoryStore::open(&path)
                .unwrap_or_else(|e| panic!("第 {i} 次打开失败: {e}"));
            assert_eq!(s.count().unwrap(), 2, "第 {i} 次重开后条数变了");
            assert_eq!(s.schema_version().unwrap(), SCHEMA_VERSION);
            assert!(s.get(&id1).unwrap().is_some());
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn migration_step_is_rerunnable_in_isolation() {
        // 模拟「DDL 跑完了但版本号没写」：进程在两者之间被杀掉。
        // 下一次启动会重跑 `migrate_v1_add_ownership`，它必须什么都不做。
        let conn = Connection::open_in_memory().unwrap();
        init_connection(&conn).unwrap();
        conn.execute_batch(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT NOT NULL, \
             kind TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);",
        )
        .unwrap();

        migrate_v1_add_ownership(&conn).unwrap();
        // 再跑三遍：不该报 "duplicate column name"
        for _ in 0..3 {
            migrate_v1_add_ownership(&conn).expect("重复执行迁移步骤必须幂等");
        }
        assert!(has_column(&conn, "memories", "owner_scope").unwrap());
        assert!(has_column(&conn, "memories", "origin_group_name").unwrap());
    }

    #[test]
    fn migrate_refuses_to_open_a_newer_database() {
        // 用户回滚了二进制：库比代码新。必须报错，不能硬读。
        let dir = std::env::temp_dir().join(format!("jarvis-mig3-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("future.db");
        {
            let conn = Connection::open(&path).unwrap();
            conn.execute_batch(SCHEMA).unwrap();
            conn.pragma_update(None, "user_version", SCHEMA_VERSION + 5)
                .unwrap();
        }

        // 不用 `expect_err`：`SqliteMemoryBackend` 没有 Debug 实现
        // （它握着 `Mutex<Connection>`，而 trait 对象刻意不要求 Debug）。
        let err = match MemoryStore::open(&path) {
            Ok(_) => panic!("版本过新必须报错"),
            Err(e) => e,
        };
        let msg = err.to_string();
        assert!(msg.contains("版本"), "报错要点名版本: {msg}");

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn fresh_database_lands_on_latest_version() {
        // 新库直接建出最新结构，版本号也必须是最新 ——
        // 否则下次启动会跑一遍本该跳过的迁移。
        let s = store();
        assert_eq!(s.schema_version().unwrap(), SCHEMA_VERSION);
        assert!(s.get("nope").unwrap().is_none()); // 能查 = 列都在
    }

    #[test]
    fn owner_and_origin_survive_reopen() {
        let dir = std::env::temp_dir().join(format!("jarvis-mig4-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("memories.db");

        let (private_id, grouped_id) = {
            let s = MemoryStore::open(&path).unwrap();
            let p = Memory::new("A 的私事", MemoryKind::Pref)
                .with_owner(Some(crate::model::MemoryOwner::private("usr_a")))
                .with_origin(Some(crate::model::MemoryOrigin::qq().with_group_name("A群")));
            let g = Memory::new("群事", MemoryKind::Event)
                .with_owner(Some(crate::model::MemoryOwner::in_group("grp_1")));
            s.upsert(&p).unwrap();
            s.upsert(&g).unwrap();
            (p.id, g.id)
        };

        let s2 = MemoryStore::open(&path).unwrap();
        let p = s2.get(&private_id).unwrap().unwrap();
        assert_eq!(
            p.owner,
            Some(crate::model::MemoryOwner::private("usr_a")),
            "落盘的 owner 必须逐字读回"
        );
        assert_eq!(
            p.origin.as_ref().and_then(|o| o.group_name.as_deref()),
            Some("A群")
        );
        assert_eq!(
            s2.get(&grouped_id).unwrap().unwrap().owner,
            Some(crate::model::MemoryOwner::in_group("grp_1"))
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // v1 → v2 迁移：混合维度 + 四态
    // -----------------------------------------------------------------------

    /// 造一个 **v1 结构**的库：有归属三列、`user_version = 1`、有数据。
    ///
    /// 故意不跑 v2 那一步（直接设版本号为 1），这样打开时只会跑
    /// `migrate_v2_mixed_ownership` —— 单独验那一步。
    fn make_v1_db(path: &std::path::Path) -> (String, String, String) {
        let conn = Connection::open(path).unwrap();
        conn.execute_batch(
            r#"
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                kind TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '[]',
                source TEXT NOT NULL DEFAULT '',
                importance REAL NOT NULL DEFAULT 0.5,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                last_hit_at INTEGER NOT NULL DEFAULT 0,
                hit_count INTEGER NOT NULL DEFAULT 0,
                superseded_by TEXT,
                doc_id TEXT,
                owner_user TEXT,
                owner_group TEXT,
                owner_scope TEXT NOT NULL DEFAULT 'global',
                origin_platform TEXT,
                origin_group_name TEXT
            );
            "#,
        )
        .unwrap();
        // 一条老 private、一条老 group、一条老 global
        conn.execute(
            "INSERT INTO memories (id, content, kind, created_at, updated_at, \
             owner_user, owner_group, owner_scope) \
             VALUES ('v1-priv', '张三的私事', 'pref', 1000, 1000, 'usr_zhang', NULL, 'private')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO memories (id, content, kind, created_at, updated_at, \
             owner_user, owner_group, owner_scope) \
             VALUES ('v1-grp', 'A 群的事', 'event', 2000, 2000, NULL, 'grp_a', 'group')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO memories (id, content, kind, created_at, updated_at, owner_scope) \
             VALUES ('v1-glob', '通用事实', 'fact', 3000, 3000, 'global')",
            [],
        )
        .unwrap();
        // 一条「群 + 发言人」的老记忆（v1 的 group_by）
        conn.execute(
            "INSERT INTO memories (id, content, kind, created_at, updated_at, \
             owner_user, owner_group, owner_scope) \
             VALUES ('v1-grp-usr', '张三在 A 群说的话', 'event', 4000, 4000, 'usr_zhang', 'grp_a', 'group')",
            [],
        )
        .unwrap();
        conn.pragma_update(None, "user_version", 1i64).unwrap();
        assert!(
            !has_column(&conn, "memories", "owner_groups").unwrap(),
            "v1 库不该有 owner_groups 列"
        );
        drop(conn);
        ("v1-priv".into(), "v1-grp".into(), "v1-glob".into())
    }

    #[test]
    fn migrates_v1_to_v2_translating_scopes() {
        let dir = std::env::temp_dir().join(format!("jarvis-v2mig-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("v1.db");
        let (priv_id, grp_id, glob_id) = make_v1_db(&path);

        let s = MemoryStore::open(&path).expect("v1 库必须能被 v2 代码打开");
        assert_eq!(
            s.schema_version().unwrap(),
            SCHEMA_VERSION,
            "版本号应升到最新（v1 库一路跑到 v3）"
        );
        assert_eq!(s.count().unwrap(), 4, "老数据必须全在");

        // ---- private + usr_x → user=usr_x, groups=[] ----
        let p = s.get(&priv_id).unwrap().expect("v1-priv 应还在");
        let po = p.owner.as_ref().expect("private 必须迁出 user 维度");
        assert_eq!(po.user.as_deref(), Some("usr_zhang"), "个人维度应保留");
        assert!(po.groups.is_empty(), "private 不该凭空得到群维度");

        // ---- group + grp_x → groups=["grp_x"], user=NULL ----
        let g = s.get(&grp_id).unwrap().expect("v1-grp 应还在");
        let go = g.owner.as_ref().expect("group 必须迁出群维度");
        assert_eq!(
            go.groups,
            vec!["grp_a".to_string()],
            "群维度应从 owner_group 翻译出来"
        );
        assert!(
            go.user.is_none(),
            "纯 group 作用域不该凭空得到个人维度（那会让历史群记忆开始过隐私决议）"
        );

        // ---- group + 发言人 → 仍然只有群维度（v1 语义：user 只作追溯）----
        let gu = s.get("v1-grp-usr").unwrap().expect("v1-grp-usr 应还在");
        let guo = gu.owner.as_ref().unwrap();
        assert_eq!(guo.groups, vec!["grp_a".to_string()]);
        assert!(
            guo.user.is_none(),
            "迁移时 group 作用域应丢掉发言人（保持 v1 的可见性语义）"
        );

        // ---- global → owner = None ----
        assert!(
            s.get(&glob_id).unwrap().unwrap().owner.is_none(),
            "global 应仍然是 None（全局）"
        );

        // ---- 老数据全部 Active ----
        for id in [&priv_id, &grp_id, &glob_id] {
            assert_eq!(
                s.get(id).unwrap().unwrap().state,
                crate::model::MemoryState::Active,
                "老数据的 state 必须是 active"
            );
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn v1_migration_preserves_visibility_behavior() {
        // 「迁移后行为不变」的机器可验证形式：拿同一批查询在
        // 「v1 库迁上来的数据」与「用新 API 直接写成等价形态的数据」上
        // 对比 —— 结果必须逐条相同。
        let dir = std::env::temp_dir().join(format!("jarvis-v2eq-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let legacy_path = dir.join("legacy.db");
        make_v1_db(&legacy_path);
        let legacy = MemoryStore::open(&legacy_path).unwrap();

        let fresh = MemoryStore::open_in_memory().unwrap();
        // created_at 必须与 v1 库里的逐条对齐：空关键词检索退化成
        // 「按时间倒序」，时间不同就比不出「行为相同」。
        for (id, content, kind, owner, created_at) in [
            (
                "v1-priv",
                "张三的私事",
                MemoryKind::Pref,
                Some(crate::model::MemoryOwner::private("usr_zhang")),
                1_000i64,
            ),
            (
                "v1-grp",
                "A 群的事",
                MemoryKind::Event,
                Some(crate::model::MemoryOwner::in_group("grp_a")),
                2_000,
            ),
            ("v1-glob", "通用事实", MemoryKind::Fact, None, 3_000),
            (
                "v1-grp-usr",
                "张三在 A 群说的话",
                MemoryKind::Event,
                Some(crate::model::MemoryOwner::in_group("grp_a")),
                4_000,
            ),
        ] {
            let mut m = Memory::new(content, kind).with_owner(owner);
            m.id = id.into();
            m.created_at = created_at;
            m.updated_at = created_at;
            fresh.upsert(&m).unwrap();
        }

        // 五种查询形态（含归属过滤的各个分支）
        let cases: Vec<(&str, SearchQuery)> = vec![
            ("空关键词列举", SearchQuery::new("").with_limit(50)),
            ("关键词命中", SearchQuery::new("群").with_limit(50)),
            (
                "私聊张三（参与 grp_a）",
                SearchQuery::new("")
                    .with_limit(50)
                    .with_owner(Some(crate::store::OwnerFilter::private("usr_zhang").with_groups(["grp_a"]))),
            ),
            (
                "私聊李四（参与 grp_a）",
                SearchQuery::new("")
                    .with_limit(50)
                    .with_owner(Some(crate::store::OwnerFilter::private("usr_li").with_groups(["grp_a"]))),
            ),
            (
                "群聊 grp_a 张三说话",
                SearchQuery::new("")
                    .with_limit(50)
                    .with_owner(Some(crate::store::OwnerFilter::in_group("grp_a").with_user("usr_zhang"))),
            ),
            (
                "群聊 grp_b 李四说话",
                SearchQuery::new("")
                    .with_limit(50)
                    .with_owner(Some(crate::store::OwnerFilter::in_group("grp_b").with_user("usr_li"))),
            ),
            ("含非活跃", SearchQuery::new("").with_limit(50).with_inactive(true)),
        ];

        for (label, q) in cases {
            let a: Vec<String> = legacy.search(&q).unwrap().into_iter().map(|m| m.id).collect();
            let b: Vec<String> = fresh.search(&q).unwrap().into_iter().map(|m| m.id).collect();
            assert_eq!(
                a, b,
                "[{label}] v1 迁上来的数据与新写入的等价数据，检索结果必须逐条相同"
            );
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn v2_migration_is_idempotent() {
        let dir = std::env::temp_dir().join(format!("jarvis-v2idem-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("v1.db");
        let (priv_id, grp_id, _) = make_v1_db(&path);

        for i in 0..5 {
            let s = MemoryStore::open(&path)
                .unwrap_or_else(|e| panic!("第 {i} 次打开失败: {e}"));
            assert_eq!(s.count().unwrap(), 4, "第 {i} 次重开后条数变了");
            assert_eq!(s.schema_version().unwrap(), SCHEMA_VERSION);
            // 关键：翻译结果不能被重复执行改坏
            let g = s.get(&grp_id).unwrap().unwrap();
            assert_eq!(
                g.owner.as_ref().unwrap().groups,
                vec!["grp_a".to_string()],
                "第 {i} 次重开后群维度被改坏了"
            );
            assert!(s.get(&priv_id).unwrap().unwrap().owner.is_some());
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn v2_migration_step_is_rerunnable_in_isolation() {
        // 模拟「DDL 跑完但版本号没写」：进程在两者之间被杀。
        let conn = Connection::open_in_memory().unwrap();
        init_connection(&conn).unwrap();
        conn.execute_batch(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT NOT NULL, \
             kind TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, \
             owner_user TEXT, owner_group TEXT, owner_scope TEXT NOT NULL DEFAULT 'global');",
        )
        .unwrap();
        conn.execute(
            "INSERT INTO memories (id, content, kind, created_at, updated_at, \
             owner_user, owner_group, owner_scope) VALUES ('x','c','fact',1,1,NULL,'grp_a','group')",
            [],
        )
        .unwrap();

        migrate_v2_mixed_ownership(&conn).unwrap();
        for _ in 0..3 {
            migrate_v2_mixed_ownership(&conn).expect("重复执行 v2 迁移必须幂等");
        }
        assert!(has_column(&conn, "memories", "owner_groups").unwrap());
        assert!(has_column(&conn, "memories", "state").unwrap());
        assert!(has_column(&conn, "memories", "last_used_at").unwrap());
        // 翻译结果仍然是正确的（不是被重复 UPDATE 弄成 [null] 之类）
        let groups: String = conn
            .query_row("SELECT owner_groups FROM memories WHERE id='x'", [], |r| r.get(0))
            .unwrap();
        assert_eq!(groups, r#"["grp_a"]"#);
    }

    #[test]
    fn v0_db_runs_both_migration_steps() {
        // v0（完全没有归属列）→ 直接到 v2，两步都要跑
        let dir = std::env::temp_dir().join(format!("jarvis-v0v2-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("v0.db");
        {
            let conn = Connection::open(&path).unwrap();
            conn.execute_batch(
                "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT NOT NULL, \
                 kind TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);",
            )
            .unwrap();
            conn.execute(
                "INSERT INTO memories (id, content, kind, created_at, updated_at) \
                 VALUES ('v0-1','很老的记忆','fact',100,100)",
                [],
            )
            .unwrap();
        }

        let s = MemoryStore::open(&path).expect("v0 库必须能一路升到最新版");
        assert_eq!(s.schema_version().unwrap(), SCHEMA_VERSION);
        let m = s.get("v0-1").unwrap().expect("老数据应还在");
        assert!(m.owner.is_none(), "v0 数据应落成全局");
        assert_eq!(m.state, crate::model::MemoryState::Active);
        assert_eq!(m.last_used_at, 0);
        // v0 库跑完 v3 之后，分辨率也必须是 Full（那条列的默认值）。
        assert_eq!(
            m.resolution,
            crate::model::Resolution::Full,
            "老数据的分辨率必须是 full（否则「原文永不真删」对历史记录失效）"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn mixed_owner_survives_reopen() {
        let dir = std::env::temp_dir().join(format!("jarvis-mixed-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("m.db");

        let id = {
            let s = MemoryStore::open(&path).unwrap();
            let m = Memory::new("张三在 A/B 群都说过", MemoryKind::Event).with_owner(Some(
                crate::model::MemoryOwner::in_groups(["grp_b", "grp_a"], Some("usr_zhang".into())),
            ));
            s.upsert(&m).unwrap();
            m.id
        };

        let s2 = MemoryStore::open(&path).unwrap();
        let back = s2.get(&id).unwrap().unwrap();
        let o = back.owner.as_ref().expect("混合维度必须落盘");
        assert_eq!(o.user.as_deref(), Some("usr_zhang"));
        assert_eq!(
            o.groups,
            vec!["grp_a".to_string(), "grp_b".to_string()],
            "多群维度应去重排序后逐字读回"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn state_and_last_used_survive_reopen() {
        let dir = std::env::temp_dir().join(format!("jarvis-state-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("s.db");

        let id = {
            let s = MemoryStore::open(&path).unwrap();
            let mut m = Memory::new("会被静默的", MemoryKind::Fact);
            m.state = crate::model::MemoryState::Silent;
            m.last_used_at = 12_345;
            s.upsert(&m).unwrap();
            m.id
        };

        let s2 = MemoryStore::open(&path).unwrap();
        let back = s2.get(&id).unwrap().unwrap();
        assert_eq!(back.state, crate::model::MemoryState::Silent);
        assert_eq!(back.last_used_at, 12_345);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn set_state_and_state_of_roundtrip() {
        use crate::model::MemoryState;
        let s = store();
        let m = Memory::new("x", MemoryKind::Fact);
        s.upsert(&m).unwrap();
        assert_eq!(s.state_of(&m.id).unwrap(), Some(MemoryState::Active));

        assert!(s.set_state(&m.id, MemoryState::Silent).unwrap());
        assert!(
            !s.set_state(&m.id, MemoryState::Silent).unwrap(),
            "设成同一个状态应报 false（没改）"
        );
        assert_eq!(s.state_of(&m.id).unwrap(), Some(MemoryState::Silent));
        assert_eq!(
            s.state_of("不存在").unwrap(),
            None,
            "缺记录应是 Ok(None)"
        );
    }

    #[test]
    fn unknown_state_degrades_to_disabled() {
        use crate::model::MemoryState;
        let s = store();
        let m = Memory::new("x", MemoryKind::Fact);
        s.upsert(&m).unwrap();
        // 手改库造一个坏 state
        s.with_tx(|tx| {
            tx.execute("UPDATE memories SET state = 'nonsense' WHERE id = ?1", [&m.id])?;
            Ok(())
        })
        .unwrap();

        // 坏值应降级成 Disabled（最保守）而不是让整条读不出来
        let back = s.get(&m.id).expect("坏 state 不该让记录消失");
        assert_eq!(back.unwrap().state, MemoryState::Disabled);
    }

    #[test]
    fn last_used_at_is_never_written_by_upsert_from_scratch() {
        // 新建记忆的 last_used_at 必须是 0（从未用过）。
        // 写成 now 会让生命周期以为它「刚刚用过」，一条刚写入就没人读的
        // 记忆要白等 30 天才显老。
        let s = store();
        let m = Memory::new("x", MemoryKind::Fact);
        s.upsert(&m).unwrap();
        assert_eq!(s.get(&m.id).unwrap().unwrap().last_used_at, 0);
    }

    // -----------------------------------------------------------------------
    // v2 → v3：分辨率列
    // -----------------------------------------------------------------------

    /// 造一个纯 v2 库（有归属与状态列，**没有** resolution）。
    ///
    /// 与 `make_v1_db` 分开写而不是「v1 库里加两列」：v2 的形状必须
    /// 独立可复现，否则「v2 → v3 迁移」测的其实是「v1 → v3」。
    fn make_v2_db(path: &std::path::Path) -> (String, String) {
        let conn = Connection::open(path).unwrap();
        init_connection(&conn).unwrap();
        conn.execute_batch(
            "CREATE TABLE memories (
                 id TEXT PRIMARY KEY, content TEXT NOT NULL, kind TEXT NOT NULL,
                 title TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '[]',
                 source TEXT NOT NULL DEFAULT '', importance REAL NOT NULL DEFAULT 0.5,
                 created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                 last_hit_at INTEGER NOT NULL DEFAULT 0, hit_count INTEGER NOT NULL DEFAULT 0,
                 superseded_by TEXT, doc_id TEXT,
                 owner_user TEXT, owner_group TEXT, owner_scope TEXT NOT NULL DEFAULT 'global',
                 owner_groups TEXT NOT NULL DEFAULT '[]',
                 origin_platform TEXT, origin_group_name TEXT,
                 state TEXT NOT NULL DEFAULT 'active', last_used_at INTEGER NOT NULL DEFAULT 0
             );
             CREATE TABLE recall_log (
                 memory_id TEXT NOT NULL, session_id TEXT NOT NULL,
                 owner_user TEXT, at_ms INTEGER NOT NULL,
                 PRIMARY KEY (memory_id, session_id)
             );",
        )
        .unwrap();
        // 三条不同形态的 v2 数据：一个人维度、一个群维度、一个全局。
        conn.execute(
            "INSERT INTO memories (id, content, kind, created_at, updated_at, \
             owner_user, owner_groups, owner_scope, state) \
             VALUES ('v2-priv', '张三的私事', 'pref', 1000, 1000, 'usr_zhang', '[]', 'private', 'active')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO memories (id, content, kind, created_at, updated_at, \
             owner_groups, owner_scope, state) \
             VALUES ('v2-grp', 'A 群的事', 'event', 2000, 2000, '[\"grp_a\"]', 'group', 'silent')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO memories (id, content, kind, created_at, updated_at, \
             owner_groups, owner_scope, state) \
             VALUES ('v2-glob', '通用事实', 'fact', 3000, 3000, '[]', 'global', 'disabled')",
            [],
        )
        .unwrap();
        conn.pragma_update(None, "user_version", 2i64).unwrap();
        assert!(
            !has_column(&conn, "memories", "resolution").unwrap(),
            "v2 库不该有 resolution 列"
        );
        drop(conn);
        ("v2-priv".into(), "v2-grp".into())
    }

    /// **规格测试 1（迁移）**：v2 库升级后老数据全 `Full`、行为不变。
    #[test]
    fn migrates_v2_to_v3_landing_every_legacy_row_on_full() {
        let dir = std::env::temp_dir().join(format!("jarvis-v3mig-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("v2.db");
        let (_priv_id, _grp_id) = make_v2_db(&path);

        let s = MemoryStore::open(&path).expect("v2 库必须能被 v3 代码打开");
        assert_eq!(s.schema_version().unwrap(), 3, "版本号应升到 v3");
        assert_eq!(s.count().unwrap(), 3, "老数据必须全在");

        // 全部三条：resolution 必须是 Full
        for id in ["v2-priv", "v2-grp", "v2-glob"] {
            let m = s.get(id).unwrap().unwrap_or_else(|| panic!("{id} 应还在"));
            assert_eq!(
                m.resolution,
                crate::model::Resolution::Full,
                "{id} 的分辨率必须是 full"
            );
            // 其他字段一个字都不能变
            match id {
                "v2-priv" => {
                    assert_eq!(m.owner.as_ref().unwrap().user.as_deref(), Some("usr_zhang"));
                    assert_eq!(m.state, crate::model::MemoryState::Active);
                }
                "v2-grp" => {
                    assert_eq!(
                        m.owner.as_ref().unwrap().groups,
                        vec!["grp_a".to_string()]
                    );
                    assert_eq!(
                        m.state,
                        crate::model::MemoryState::Silent,
                        "state 不能被迁移改坏"
                    );
                }
                "v2-glob" => {
                    assert!(m.owner.is_none());
                    assert_eq!(m.state, crate::model::MemoryState::Disabled);
                }
                _ => unreachable!(),
            }
        }

        // 归档表存在且是空的（没有压缩发生过）
        assert_eq!(s.archived_count().unwrap(), 0);

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// **规格测试 7（向后兼容）**：v2 迁上来的数据与「直接用新 API 写的
    /// 等价数据」（不设 resolution）在**检索结果**上逐条相同。
    ///
    /// 这是「不设 `resolution` 时行为与现在逐字一致」的机器可验证形式 ——
    /// 与 `v1_migration_preserves_visibility_behavior` 同一个套路，
    /// 但那一条比的是归属，这一条比的是分辨率加入之后的行为。
    #[test]
    fn v3_migration_preserves_recall_behavior() {
        let dir = std::env::temp_dir().join(format!("jarvis-v3eq-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let legacy_path = dir.join("v2.db");
        make_v2_db(&legacy_path);
        let legacy = MemoryStore::open(&legacy_path).unwrap();

        let fresh = MemoryStore::open_in_memory().unwrap();
        // created_at 必须与 v2 库里的逐条对齐（空关键词检索退化成按时间倒序）
        for (id, content, kind, owner, created_at, state) in [
            (
                "v2-priv",
                "张三的私事",
                MemoryKind::Pref,
                Some(crate::model::MemoryOwner::private("usr_zhang")),
                1_000i64,
                crate::model::MemoryState::Active,
            ),
            (
                "v2-grp",
                "A 群的事",
                MemoryKind::Event,
                Some(crate::model::MemoryOwner::in_group("grp_a")),
                2_000,
                crate::model::MemoryState::Silent,
            ),
            (
                "v2-glob",
                "通用事实",
                MemoryKind::Fact,
                None,
                3_000,
                crate::model::MemoryState::Disabled,
            ),
        ] {
            // 注意：**不调 `with_resolution`** —— 这正是「不设 resolution」的路径。
            let mut m = Memory::new(content, kind).with_owner(owner).with_state(state);
            m.id = id.into();
            m.created_at = created_at;
            m.updated_at = created_at;
            fresh.upsert(&m).unwrap();
        }

        // 七种查询形态（含 owner 过滤各分支、含非活跃）
        let cases: Vec<(&str, SearchQuery)> = vec![
            ("空关键词列举", SearchQuery::new("").with_limit(50)),
            ("关键词命中", SearchQuery::new("的事").with_limit(50)),
            (
                "私聊张三",
                SearchQuery::new("")
                    .with_limit(50)
                    .with_owner(Some(crate::store::OwnerFilter::private("usr_zhang"))),
            ),
            (
                "群聊 grp_a",
                SearchQuery::new("")
                    .with_limit(50)
                    .with_owner(Some(crate::store::OwnerFilter::in_group("grp_a"))),
            ),
            (
                "含非活跃",
                SearchQuery::new("").with_limit(50).with_inactive(true),
            ),
            (
                "含非活跃 + 含被取代",
                SearchQuery::new("")
                    .with_limit(50)
                    .with_inactive(true)
                    .with_superseded(true),
            ),
            ("类型过滤", SearchQuery::new("").with_limit(50).with_kind(MemoryKind::Fact)),
        ];

        for (label, q) in cases {
            let a: Vec<String> = legacy.search(&q).unwrap().into_iter().map(|m| m.id).collect();
            let b: Vec<String> = fresh.search(&q).unwrap().into_iter().map(|m| m.id).collect();
            assert_eq!(
                a, b,
                "[{label}] v2 迁上来的数据与不设 resolution 的新数据，检索结果必须逐条相同"
            );
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// v3 迁移**幂等**：重复打开五次（DDL 跑过五遍）不改坏任何东西。
    #[test]
    fn v3_migration_is_idempotent() {
        let dir = std::env::temp_dir().join(format!("jarvis-v3idem-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("v2.db");
        make_v2_db(&path);

        for i in 0..5 {
            let s = MemoryStore::open(&path).unwrap_or_else(|e| panic!("第 {i} 次打开失败: {e}"));
            assert_eq!(s.count().unwrap(), 3, "第 {i} 次重开后条数变了");
            assert_eq!(s.schema_version().unwrap(), 3);
            for id in ["v2-priv", "v2-grp", "v2-glob"] {
                assert_eq!(
                    s.get(id).unwrap().unwrap().resolution,
                    crate::model::Resolution::Full,
                    "第 {i} 次重开后 {id} 的分辨率被改坏了"
                );
            }
            // 归档表不能被重复建出第二份（`IF NOT EXISTS` 的落点）
            assert_eq!(s.archived_count().unwrap(), 0);
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// v3 迁移步骤**单独重跑**（模拟「DDL 跑完但版本号没写」）。
    #[test]
    fn v3_migration_step_is_rerunnable_in_isolation() {
        let conn = Connection::open_in_memory().unwrap();
        init_connection(&conn).unwrap();
        conn.execute_batch(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT NOT NULL, \
             kind TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);",
        )
        .unwrap();
        conn.execute(
            "INSERT INTO memories (id, content, kind, created_at, updated_at) \
             VALUES ('x','c','fact',1,1)",
            [],
        )
        .unwrap();

        // 第一次：加列 + 建表 + 建索引
        migrate_v3_add_resolution(&conn).unwrap();
        assert!(has_column(&conn, "memories", "resolution").unwrap());
        // 再跑三次：必须全部幂等
        for _ in 0..3 {
            migrate_v3_add_resolution(&conn).expect("重复执行 v3 迁移必须幂等");
        }
        // 老行仍读成 'full'
        let r: String = conn
            .query_row("SELECT resolution FROM memories WHERE id='x'", [], |r| r.get(0))
            .unwrap();
        assert_eq!(r, "full", "老行必须被读成 full");
        // 归档表在
        let n: i64 = conn
            .query_row("SELECT COUNT(*) FROM memory_originals", [], |r| r.get(0))
            .unwrap();
        assert_eq!(n, 0);
    }

    /// `resolution` 列**能写能读**，且 `upsert` 不改 `created_at`。
    #[test]
    fn resolution_roundtrips_through_upsert() {
        let s = store();
        for res in crate::model::Resolution::ALL {
            let m = Memory::new("同一条内容", MemoryKind::Fact).with_resolution(res);
            let created = m.created_at;
            s.upsert(&m).unwrap();
            let back = s.get(&m.id).unwrap().unwrap();
            assert_eq!(back.resolution, res, "分辨率没能原样读回");
            assert_eq!(back.created_at, created, "写分辨率不该动 created_at");
        }
    }

    /// `set_resolution` 只改那一列，**不碰 `updated_at`**。
    #[test]
    fn set_resolution_does_not_touch_updated_at() {
        let s = store();
        let m = Memory::new("x", MemoryKind::Fact);
        s.upsert(&m).unwrap();
        assert!(s
            .set_resolution(&m.id, crate::model::Resolution::Summary)
            .unwrap());
        let back = s.get(&m.id).unwrap().unwrap();
        assert_eq!(back.resolution, crate::model::Resolution::Summary);
        assert_eq!(
            back.updated_at, m.updated_at,
            "改分辨率不是内容编辑，不该刷新 updated_at"
        );
        // 改成同一个值 → false（幂等）
        assert!(!s
            .set_resolution(&m.id, crate::model::Resolution::Summary)
            .unwrap());
        // 不存在的 id → false
        assert!(!s
            .set_resolution("不存在", crate::model::Resolution::Kernel)
            .unwrap());
    }

    /// **未知分辨率降级成 `Full`**（保守的那一侧 = 不会被删）。
    #[test]
    fn unknown_resolution_degrades_to_full() {
        let s = store();
        let m = Memory::new("x", MemoryKind::Fact);
        s.upsert(&m).unwrap();
        // 手改库，模拟外部脚本写了个拼错的值
        {
            let guard = s.lock().unwrap();
            guard
                .execute(
                    "UPDATE memories SET resolution = 'summry' WHERE id = ?1",
                    params![m.id],
                )
                .unwrap();
        }
        let back = s.get(&m.id).unwrap().unwrap();
        assert_eq!(
            back.resolution,
            crate::model::Resolution::Full,
            "未知分辨率必须降级成 full（保守侧：不可删）"
        );
    }

    /// 归档：写入幂等、不覆盖、可读回。
    #[test]
    fn archive_original_is_idempotent_and_never_overwrites() {
        let s = store();
        assert_eq!(s.archived_count().unwrap(), 0);

        assert!(s.archive_original("m1", "原文正文", 1_000).unwrap());
        assert_eq!(s.original_of("m1").unwrap().as_deref(), Some("原文正文"));
        assert_eq!(s.archived_count().unwrap(), 1);

        // 重复归档同一 id：不覆盖、返回 false
        assert!(
            !s.archive_original("m1", "另一份内容", 2_000).unwrap(),
            "第二次归档应返回 false"
        );
        assert_eq!(
            s.original_of("m1").unwrap().as_deref(),
            Some("原文正文"),
            "归档**永不覆盖**（原文只有一份）"
        );
        assert_eq!(s.archived_count().unwrap(), 1, "不该多出一条");

        // 不存在的 id → None
        assert!(s.original_of("nope").unwrap().is_none());
    }

    /// `list_ids_by_resolution` 按分辨率过滤、按时间倒序。
    #[test]
    fn list_ids_by_resolution_filters_and_orders() {
        let s = store();
        let mut a = Memory::new("a", MemoryKind::Fact);
        a.created_at = 1_000;
        a.resolution = crate::model::Resolution::Full;
        let mut b = Memory::new("b", MemoryKind::Fact);
        b.created_at = 2_000;
        b.resolution = crate::model::Resolution::Summary;
        let mut c = Memory::new("c", MemoryKind::Fact);
        c.created_at = 3_000;
        c.resolution = crate::model::Resolution::Full;
        for m in [&a, &b, &c] {
            s.upsert(m).unwrap();
        }

        let full = s
            .list_ids_by_resolution(crate::model::Resolution::Full, 10)
            .unwrap();
        assert_eq!(full, vec![c.id.clone(), a.id.clone()], "Full 应按时间倒序");
        let summary = s
            .list_ids_by_resolution(crate::model::Resolution::Summary, 10)
            .unwrap();
        assert_eq!(summary, vec![b.id.clone()]);
        assert!(s
            .list_ids_by_resolution(crate::model::Resolution::Kernel, 10)
            .unwrap()
            .is_empty());
        // limit=0 → 空表（不表示「全部」）
        assert!(s
            .list_ids_by_resolution(crate::model::Resolution::Full, 0)
            .unwrap()
            .is_empty());
    }
}

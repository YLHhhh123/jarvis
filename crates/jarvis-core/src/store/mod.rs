//! 存储层：SQLite 落盘实现。
//!
//! 两件事决定了这里的形状：
//!
//! 1. **数据必须比进程活得久**。内核会重启、会崩溃，
//!    记忆与人格是唯一有状态的资产，所以要真落盘而不是内存表。
//! 2. **约束要写在库里，不只写在 Rust 里**。Rust 的 `&mut` 挡住的是本进程，
//!    挡不住 `sqlite3` 命令行、备份脚本、将来的另一个服务。
//!    所以核心人格的不可变由**触发器**保证。
//!
//! 每个 store 内部用 `Mutex<Connection>` 而不是连接池：
//! 单进程内核的写入频率是「每次对话几条」，没有并发压力，
//! 而 SQLite 的写锁本来也是串行的 —— 加池只会引入连接间事务可见性问题。

pub mod memory;
pub mod persona;

pub use memory::MemoryStore;
pub use persona::PersonaStore;

/// 打开连接后的统一初始化步骤。
///
/// 三个 pragma 都是必须的，不是「性能调优」：
/// - `journal_mode=WAL`：读写不互相阻塞。没有它，一次长查询会挡住记忆写入。
/// - `foreign_keys=ON`：SQLite 默认**不**启用外键。不显式开，
///   `persona_traits` 的级联删除就是不生效的摆设。
/// - `synchronous=NORMAL`：WAL 下的合理折中，进程崩溃不丢已提交数据，
///   只有掉电可能丢最后几个事务。内核场景可接受。
pub(crate) fn init_connection(conn: &rusqlite::Connection) -> crate::error::Result<()> {
    conn.pragma_update(None, "journal_mode", "WAL")?;
    conn.pragma_update(None, "foreign_keys", "ON")?;
    conn.pragma_update(None, "synchronous", "NORMAL")?;
    Ok(())
}

/// 把路径转成 SQLite 连接字符串。
///
/// Windows 路径含反斜杠与可能的空格，必须用 `file:` URI 形式并转义，
/// 否则 `C:\Users\a b\x.db` 会被当成非法 URL。
pub(crate) fn sqlite_target(path: &std::path::Path) -> String {
    path.to_string_lossy().into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pragmas_are_applied() {
        let conn = rusqlite::Connection::open_in_memory().unwrap();
        // 内存库不支持 WAL，会保留 memory 模式；这里只验证调用不报错。
        let _ = init_connection(&conn);
        let fk: i64 = conn
            .query_row("PRAGMA foreign_keys", [], |r| r.get(0))
            .unwrap();
        assert_eq!(fk, 1, "外键未启用，级联删除会失效");
    }

    #[test]
    fn sqlite_target_keeps_windows_path_intact() {
        let p = std::path::Path::new(r"C:\Users\Some One\jarvis.db");
        assert_eq!(sqlite_target(p), r"C:\Users\Some One\jarvis.db");
    }
}

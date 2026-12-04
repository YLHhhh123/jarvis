//! 索引落盘 / 加载：单文件二进制快照。
//!
//! # 为什么不用 serde_json
//!
//! 10 万条 × 1024 维 = 1 亿个 float。JSON 文本每条 float 平均 10 字节
//! （还要加分隔符），就是 1GB+ 的解析；f32 二进制是 400MB，且不需要解析器。
//! 索引快照是**机器自用**的中间产物，没有跨语言互操作需求。
//!
//! # 为什么第一件事是查 magic + 版本
//!
//! 落盘文件最容易出的事故不是「写坏了」，而是**读错了文件**：
//! 把 SQLite 库、配置 JSON、或者旧版本的索引当成当前格式去解。
//! 不校验魔数的话，这些字节会被当成 dimension / count，
//! 然后要么分配几个 T 的内存，要么读出一堆垃圾向量 —— 而且不报错。
//! 所以：魔数不对 → 明确报「不是索引快照」；版本不对 → 明确报版本号。
//!
//! # 为什么是「临时文件 + rename」
//!
//! 直接覆盖写时，进程在写到一半被杀，磁盘上就是一个**半截文件**：
//! 下次启动读它 → 校验失败 → 索引丢失。而 rename 在同分区是原子的
//! （Windows 上 `std::fs::rename` 也是），要么看到旧文件、要么看到新文件。
//! 另外先 `sync_all` 再 rename，避免掉电时目录项比数据先落盘。

use std::fs::File;
use std::io::{BufReader, BufWriter, Read, Write};
use std::path::{Path, PathBuf};

use crate::error::{CoreError, Result};
use crate::vector::index::VectorIndex;

/// 魔数：`NXVX`（jarvis ector indeX 的缩写，取 4 字节便于肉眼识别）。
const MAGIC: [u8; 4] = *b"NXVX";

/// 格式版本。
///
/// 改动布局（字段顺序、float 宽度、id 编码）必须**加一**，否则老文件会被
/// 按新格式解出垃圾。这里不做向后兼容读取：格式变了就重建索引，
/// 而重建只需要一次全量 embed，比写一坨兼容代码便宜得多。
pub const FORMAT_VERSION: u32 = 1;

/// 安全上限：单文件最大 8 GiB。
///
/// 读文件时**绝不**按文件头里的 count 直接 `with_capacity`：
/// 一个被篡改成 `count = u64::MAX` 的文件会让进程立刻 OOM，
/// 而这是个「看起来像磁盘错误」的假象。先按文件实际大小设上限，再分配。
const MAX_FILE_BYTES: u64 = 8 * 1024 * 1024 * 1024;

/// 保存快照。
///
/// 父目录必须已存在（与 `MemoryStore::open` 一致：不静默造目录，
/// 否则路径写错会变成「在奇怪的地方生成了空索引」）。
pub fn save(index: &VectorIndex, path: &Path) -> Result<()> {
    let tmp = temp_path(path);

    // 作用域包住 writer：确保在 rename 之前句柄已经关闭（Windows 上重命名
    // 一个仍被打开的文件会失败）。
    {
        let file = File::create(&tmp)?;
        let mut w = BufWriter::new(file);

        w.write_all(&MAGIC)?;
        w.write_all(&FORMAT_VERSION.to_le_bytes())?;
        // dim / count 用 u32：维度不会超过 4G，条数 4G 也远超内存容量，
        // 用 8 字节只是白占空间。
        w.write_all(&(index.dim() as u32).to_le_bytes())?;
        w.write_all(&(index.len() as u32).to_le_bytes())?;

        // 扁平矩阵原样写：连续内存一次 write_all，不用逐条循环。
        for x in index.raw_vectors() {
            w.write_all(&x.to_le_bytes())?;
        }

        // id 表：每条是 (u32 字节长度, utf8 字节)。
        for id in index.ids() {
            let bytes = id.as_bytes();
            let len = u32::try_from(bytes.len()).map_err(|_| {
                CoreError::Invalid(format!("id 过长（{} 字节），超出快照格式上限", bytes.len()))
            })?;
            w.write_all(&len.to_le_bytes())?;
            w.write_all(bytes)?;
        }

        w.flush()?;
        // 落盘到存储介质后再 rename：否则掉电可能留下内容为空的「新文件」。
        w.get_ref().sync_all()?;
    }

    // rename 失败（比如跨分区）时把临时文件清掉，不留垃圾。
    if let Err(e) = std::fs::rename(&tmp, path) {
        let _ = std::fs::remove_file(&tmp);
        return Err(CoreError::Io(e));
    }
    Ok(())
}

/// 加载快照。
pub fn load(path: &Path) -> Result<VectorIndex> {
    let meta = std::fs::metadata(path)?;
    if meta.len() > MAX_FILE_BYTES {
        return Err(CoreError::Invalid(format!(
            "索引快照过大（{} 字节），拒绝加载",
            meta.len()
        )));
    }

    let file = File::open(path)?;
    let mut r = BufReader::new(file);

    // --- 头部 ---
    let mut magic = [0u8; 4];
    read_exact(&mut r, &mut magic, "魔数")?;
    if magic != MAGIC {
        return Err(CoreError::Invalid(format!(
            "不是索引快照（魔数 {:?}，期望 {:?}）：{}",
            String::from_utf8_lossy(&magic),
            String::from_utf8_lossy(&MAGIC),
            path.display()
        )));
    }

    let version = read_u32(&mut r, "版本号")?;
    if version != FORMAT_VERSION {
        return Err(CoreError::Invalid(format!(
            "索引快照版本 {version} 与当前格式版本 {FORMAT_VERSION} 不匹配，请重建索引"
        )));
    }

    let dim = read_u32(&mut r, "维度")? as usize;
    let count = read_u32(&mut r, "条数")? as usize;

    if dim == 0 {
        return Err(CoreError::Invalid("快照维度为 0".into()));
    }
    // 用「文件剩余字节 / 4」反推条数上限，挡住被篡改成天文数字的 count。
    let float_bytes = count
        .checked_mul(dim)
        .and_then(|n| n.checked_mul(4))
        .ok_or_else(|| {
            CoreError::Invalid(format!("快照头部自相矛盾：count={count}, dim={dim} 溢出"))
        })?;
    if float_bytes as u64 > meta.len() {
        return Err(CoreError::Invalid(format!(
            "快照头部声明 {count}×{dim} 个 float（{float_bytes} 字节），超过文件实际大小 {} 字节",
            meta.len()
        )));
    }

    // --- 向量 ---
    let mut vectors = Vec::with_capacity(count * dim);
    let mut buf = [0u8; 4];
    for i in 0..(count * dim) {
        read_exact(&mut r, &mut buf, "向量数据")?;
        let v = f32::from_le_bytes(buf);
        if !v.is_finite() {
            return Err(CoreError::Invalid(format!(
                "快照第 {i} 个 float 不是有限数: {v}（文件已损坏）"
            )));
        }
        vectors.push(v);
    }

    // --- id 表 ---
    let mut ids = Vec::with_capacity(count);
    for i in 0..count {
        let len = read_u32(&mut r, "id 长度")? as usize;
        // 单条 id 超过 4KB 说明文件已经错位了（uuid 只有 36 字节）。
        if len == 0 || len > 4096 {
            return Err(CoreError::Invalid(format!(
                "快照第 {i} 条 id 长度非法: {len}"
            )));
        }
        let mut b = vec![0u8; len];
        read_exact(&mut r, &mut b, "id 内容")?;
        let id = String::from_utf8(b)
            .map_err(|e| CoreError::Invalid(format!("快照第 {i} 条 id 不是合法 UTF-8: {e}")))?;
        ids.push(id);
    }

    // 尾部还有字节 = 文件被追加过或 count 写错；不静默忽略。
    let mut extra = [0u8; 1];
    match r.read(&mut extra) {
        Ok(0) => {}
        Ok(_) => {
            return Err(CoreError::Invalid(
                "快照尾部有多余字节（count 与实际数据不符或文件被追加）".into(),
            ))
        }
        Err(e) => return Err(CoreError::Io(e)),
    }

    VectorIndex::from_parts(dim, ids, vectors)
}

/// 快照是否存在。
pub fn exists(path: &Path) -> bool {
    path.is_file()
}

/// 删除快照。返回是否真的删掉了。
pub fn remove(path: &Path) -> Result<bool> {
    match std::fs::remove_file(path) {
        Ok(()) => Ok(true),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(CoreError::Io(e)),
    }
}

/// 临时文件路径：同目录 + 同扩展名 + 进程号/随机后缀。
///
/// 必须**同目录**：跨分区 rename 会退化成「复制 + 删除」，失去原子性。
fn temp_path(path: &Path) -> PathBuf {
    let mut name = path
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|| "index".to_string());
    // 用 uuid 而不是进程号：同一进程内并发保存（理论上）也不会撞名。
    name.push_str(&format!(".tmp-{}", uuid::Uuid::new_v4()));
    path.with_file_name(name)
}

/// 读满整个缓冲区，否则报「文件被截断」。
///
/// `Read::read_exact` 已经保证这点，但它的错误信息只有 "failed to fill whole
/// buffer"，离开上下文根本看不出是哪个字段断了 —— 这里补上字段名。
fn read_exact<R: Read>(r: &mut R, buf: &mut [u8], what: &str) -> Result<()> {
    r.read_exact(buf).map_err(|e| {
        if e.kind() == std::io::ErrorKind::UnexpectedEof {
            CoreError::Invalid(format!("索引快照被截断（读取 {what} 时文件提前结束）"))
        } else {
            CoreError::Io(e)
        }
    })
}

fn read_u32<R: Read>(r: &mut R, what: &str) -> Result<u32> {
    let mut b = [0u8; 4];
    read_exact(r, &mut b, what)?;
    Ok(u32::from_le_bytes(b))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 独立临时目录，Drop 时清理。
    struct TempDir(PathBuf);

    impl TempDir {
        fn new(tag: &str) -> Self {
            let p = std::env::temp_dir().join(format!(
                "jarvis-vec-{tag}-{}",
                uuid::Uuid::new_v4()
            ));
            std::fs::create_dir_all(&p).unwrap();
            Self(p)
        }

        fn join(&self, name: &str) -> PathBuf {
            self.0.join(name)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn sample() -> VectorIndex {
        let mut idx = VectorIndex::new(3);
        idx.upsert("id-a", &[0.6, 0.8, 0.0]).unwrap();
        idx.upsert("id-b", &[0.0, 0.0, 1.0]).unwrap();
        idx.upsert("id-c", &[-0.6, 0.8, 0.0]).unwrap();
        idx
    }

    #[test]
    fn save_then_load_roundtrips_exactly() {
        let dir = TempDir::new("roundtrip");
        let path = dir.join("index.bin");
        let idx = sample();

        save(&idx, &path).unwrap();
        assert!(exists(&path));

        let back = load(&path).unwrap();
        assert_eq!(back.dim(), idx.dim());
        assert_eq!(back.len(), idx.len());
        assert_eq!(back.ids(), idx.ids());
        // float 用 to_bits 判等：落盘必须逐位无损
        assert_eq!(back.raw_vectors().len(), idx.raw_vectors().len());
        for (a, b) in back.raw_vectors().iter().zip(idx.raw_vectors().iter()) {
            assert_eq!(a.to_bits(), b.to_bits(), "float 落盘有损: {a} vs {b}");
        }
        // 检索行为也要一致
        assert_eq!(
            back.search(&[0.6, 0.8, 0.0], 3)
                .iter()
                .map(|(i, _)| i.clone())
                .collect::<Vec<_>>(),
            idx.search(&[0.6, 0.8, 0.0], 3)
                .iter()
                .map(|(i, _)| i.clone())
                .collect::<Vec<_>>()
        );
    }

    #[test]
    fn roundtrip_empty_index() {
        let dir = TempDir::new("empty");
        let path = dir.join("index.bin");
        let idx = VectorIndex::new(8);

        save(&idx, &path).unwrap();
        let back = load(&path).unwrap();
        assert_eq!(back.dim(), 8, "空索引也要保留维度");
        assert!(back.is_empty());
    }

    #[test]
    fn roundtrip_unicode_ids() {
        let dir = TempDir::new("utf8");
        let path = dir.join("index.bin");
        let mut idx = VectorIndex::new(2);
        idx.upsert("记忆-中文-🦀", &[1.0, 0.0]).unwrap();

        save(&idx, &path).unwrap();
        let back = load(&path).unwrap();
        assert_eq!(back.ids(), &["记忆-中文-🦀".to_string()]);
    }

    #[test]
    fn overwrite_is_atomic_and_replaces_old_content() {
        let dir = TempDir::new("overwrite");
        let path = dir.join("index.bin");

        let mut first = VectorIndex::new(2);
        first.upsert("old", &[1.0, 0.0]).unwrap();
        save(&first, &path).unwrap();

        let mut second = VectorIndex::new(2);
        second.upsert("new", &[0.0, 1.0]).unwrap();
        save(&second, &path).unwrap();

        let back = load(&path).unwrap();
        assert_eq!(back.ids(), &["new".to_string()], "应完全替换而不是追加");
        // 临时文件必须已被 rename 掉，不留垃圾
        let leftovers: Vec<_> = std::fs::read_dir(&dir.0)
            .unwrap()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_name().to_string_lossy().contains(".tmp-"))
            .collect();
        assert!(leftovers.is_empty(), "残留临时文件: {leftovers:?}");
    }

    #[test]
    fn bad_magic_is_explicit_error() {
        let dir = TempDir::new("magic");
        let path = dir.join("index.bin");
        std::fs::write(&path, b"NOPE\x01\x00\x00\x00").unwrap();

        let err = load(&path).unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains("不是索引快照"), "应明确指出类型不对: {msg}");
    }

    #[test]
    fn version_mismatch_is_explicit_error() {
        let dir = TempDir::new("version");
        let path = dir.join("index.bin");

        let mut bytes = Vec::new();
        bytes.extend_from_slice(&MAGIC);
        bytes.extend_from_slice(&(FORMAT_VERSION + 1).to_le_bytes());
        bytes.extend_from_slice(&2u32.to_le_bytes());
        bytes.extend_from_slice(&0u32.to_le_bytes());
        std::fs::write(&path, &bytes).unwrap();

        let err = load(&path).unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains("版本"), "{msg}");
        assert!(msg.contains(&(FORMAT_VERSION + 1).to_string()));
    }

    #[test]
    fn truncated_file_is_error() {
        let dir = TempDir::new("trunc");
        let path = dir.join("index.bin");
        let idx = sample();
        save(&idx, &path).unwrap();

        // 砍掉一半
        let full = std::fs::read(&path).unwrap();
        std::fs::write(&path, &full[..full.len() / 2]).unwrap();

        let err = load(&path).unwrap_err();
        assert!(
            err.to_string().contains("截断") || err.to_string().contains("超过文件实际大小"),
            "{err}"
        );
    }

    #[test]
    fn absurd_count_does_not_allocate() {
        // 头部声明 count = 40 亿：必须在分配前就被文件大小挡住，而不是 OOM。
        let dir = TempDir::new("absurd");
        let path = dir.join("index.bin");

        let mut bytes = Vec::new();
        bytes.extend_from_slice(&MAGIC);
        bytes.extend_from_slice(&FORMAT_VERSION.to_le_bytes());
        bytes.extend_from_slice(&4u32.to_le_bytes()); // dim
        bytes.extend_from_slice(&u32::MAX.to_le_bytes()); // count
        std::fs::write(&path, &bytes).unwrap();

        let err = load(&path).unwrap_err();
        assert!(err.to_string().contains("超过文件实际大小"), "{err}");
    }

    #[test]
    fn zero_dim_is_rejected() {
        let dir = TempDir::new("zerodim");
        let path = dir.join("index.bin");

        let mut bytes = Vec::new();
        bytes.extend_from_slice(&MAGIC);
        bytes.extend_from_slice(&FORMAT_VERSION.to_le_bytes());
        bytes.extend_from_slice(&0u32.to_le_bytes());
        bytes.extend_from_slice(&0u32.to_le_bytes());
        std::fs::write(&path, &bytes).unwrap();

        assert!(load(&path).unwrap_err().to_string().contains("维度为 0"));
    }

    #[test]
    fn trailing_bytes_are_detected() {
        let dir = TempDir::new("trailing");
        let path = dir.join("index.bin");
        save(&sample(), &path).unwrap();

        let mut bytes = std::fs::read(&path).unwrap();
        bytes.extend_from_slice(b"junk");
        std::fs::write(&path, &bytes).unwrap();

        let err = load(&path).unwrap_err();
        assert!(err.to_string().contains("多余字节"), "{err}");
    }

    #[test]
    fn nan_in_payload_is_detected() {
        let dir = TempDir::new("nan");
        let path = dir.join("index.bin");

        let mut bytes = Vec::new();
        bytes.extend_from_slice(&MAGIC);
        bytes.extend_from_slice(&FORMAT_VERSION.to_le_bytes());
        bytes.extend_from_slice(&1u32.to_le_bytes());
        bytes.extend_from_slice(&1u32.to_le_bytes());
        bytes.extend_from_slice(&f32::NAN.to_le_bytes());
        bytes.extend_from_slice(&1u32.to_le_bytes());
        bytes.extend_from_slice(b"a");
        std::fs::write(&path, &bytes).unwrap();

        let err = load(&path).unwrap_err();
        assert!(err.to_string().contains("不是有限数"), "{err}");
    }

    #[test]
    fn missing_file_is_io_error() {
        let dir = TempDir::new("missing");
        let err = load(&dir.join("nope.bin")).unwrap_err();
        assert!(matches!(err, CoreError::Io(_)), "{err}");
        assert!(!exists(&dir.join("nope.bin")));
    }

    #[test]
    fn remove_reports_presence() {
        let dir = TempDir::new("rm");
        let path = dir.join("index.bin");
        save(&sample(), &path).unwrap();

        assert!(remove(&path).unwrap());
        assert!(!remove(&path).unwrap(), "重复删除应报 false");
        assert!(!exists(&path));
    }

    #[test]
    fn dump_from_real_index_survives_many_rows() {
        // 规模测试：2000 条 × 64 维，验证 header 的 count 与实际数据一致。
        let dir = TempDir::new("scale");
        let path = dir.join("index.bin");

        let mut idx = VectorIndex::new(64);
        for i in 0..2000 {
            let v: Vec<f32> = (0..64).map(|d| ((i * 7 + d) % 13) as f32 * 0.1).collect();
            idx.upsert(format!("m{i}"), &v).unwrap();
        }
        save(&idx, &path).unwrap();

        let back = load(&path).unwrap();
        assert_eq!(back.len(), 2000);
        assert_eq!(back.dim(), 64);
        assert_eq!(back.get("m1234"), idx.get("m1234"));
    }
}

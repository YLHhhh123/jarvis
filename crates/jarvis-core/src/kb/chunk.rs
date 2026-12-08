//! 文档分块：把一篇长文切成检索单元。
//!
//! # 为什么按段落切而不是固定字数
//!
//! 固定字数会把一句话从中间切断（「端口是」/「8080」），那个块单独看
//! 毫无意义，模型拿到也答不对。语义边界在段落和句号上，不在第 600 个字符上。
//!
//! # 为什么不整篇塞进去
//!
//! 一篇 50 页的手册塞不进上下文，而且检索时也定位不到「第 3 章」——
//! 整篇作为一个块，命中它就是「整篇都相关」，等于没有排序。
//!
//! # 策略（四步，顺序不能换）
//!
//! 1. 先按空行切成段；
//! 2. 段落太短（远小于目标）就合并相邻段，直到够长；
//! 3. 段落太长就按句号/换行再切；
//! 4. 每块带上重叠，避免边界处的信息丢失。
//!
//! 第 2 步在第 3 步之前：先合并短段能减少块数，而先切长段会造出更多
//! 需要合并的碎片，块数反而更多。
//!
//! # 上下文前缀
//!
//! [`chunk_with_prefix`] 会在每块前面加 `[文档：标题｜第 N 段]`。
//! 这不是装饰：向量模型看不到「这块属于哪篇文档」，而「第 3 章说什么」
//! 这类问题里，文档标题本身是**相关性信号**。加前缀让检索能吃到它。

/// 默认目标块长（字符数，按 `chars()` 计而不是字节）。
///
/// 600 字的取舍：中文一段通常 200~500 字，600 能装下完整一节；
/// 再大则一个块里混进多个主题，检索精度下降。
pub const DEFAULT_CHUNK_TARGET: usize = 600;

/// 默认重叠长度。
///
/// 80 字 ≈ 一句话。重叠太少（< 30）挡不住「答案正好跨在边界」；
/// 太多（> 200）会让相邻块高度重复，检索时同一段内容挤占 top_k。
pub const DEFAULT_CHUNK_OVERLAP: usize = 80;

/// 段落合并的下限：短于目标值的这个比例就拉上下一段。
///
/// 0.4 的含义：600 的目标下，短于 240 字的段会与相邻段合并。
/// 一条「## 第三章」这样的标题段被单独切成一块是没用的，
/// 它必须和后面的正文在一起。
const MERGE_FLOOR_RATIO: f64 = 0.4;

/// 把文档切成块。
///
/// `target` 是目标块长（字符），`overlap` 是相邻块的重叠字符数。
/// 两者都会被修正到合法范围：`target` 至少 1，`overlap` 必须小于 `target`
/// （否则切出来的块会互相包含，检索结果全是重复）。
///
/// 返回的块**保证**：
/// - 每一块非空且不含首尾空白；
/// - 顺序与原文一致；
/// - 相邻块共享不超过 `overlap` 的前缀文本（见 [`chunk_text`] 的实现说明）。
///
/// 空输入返回空表。
pub fn chunk_text(text: &str, target: usize, overlap: usize) -> Vec<String> {
    let target = target.max(1);
    // 重叠必须严格小于目标：等于目标时每次前进 0 个字符，会死循环。
    let overlap = overlap.min(target.saturating_sub(1));

    let trimmed = text.trim();
    if trimmed.is_empty() {
        return Vec::new();
    }

    // 第 1 步：按空行切段。
    let paras = split_paragraphs(trimmed);

    // 第 2 步：合并过短的段。
    let merged = merge_short(paras, target);

    // 第 3 步：切过长的段。
    let mut pieces: Vec<String> = Vec::new();
    for p in merged {
        if char_len(&p) <= target {
            pieces.push(p);
        } else {
            pieces.extend(split_long(&p, target));
        }
    }

    // 第 4 步：加重叠。
    apply_overlap(pieces, overlap, target)
}

/// 带上下文前缀的分块。索引位从 1 开始（「第 1 段」比「第 0 段」自然）。
///
/// `title` 为空时不加前缀 —— 造一个 `[文档：｜第 1 段]` 没有任何信息量，
/// 只会浪费向量模型的注意力。
pub fn chunk_with_prefix(text: &str, title: &str, target: usize, overlap: usize) -> Vec<String> {
    let title = title.trim();
    chunk_text(text, target, overlap)
        .into_iter()
        .enumerate()
        .map(|(i, body)| {
            if title.is_empty() {
                body
            } else {
                format!("[文档：{title}｜第 {} 段]\n{body}", i + 1)
            }
        })
        .collect()
}

// ---------------------------------------------------------------------------
// 内部步骤
// ---------------------------------------------------------------------------

/// 按「空行」切段。连续多个空行算一个分隔符。
///
/// 用 `lines()` 逐行累积而不是 `split("\n\n")`：前者对 `\r\n`、
/// 行尾空格、三连换行都天然正确；后者要写一堆 `replace` 才算得对。
fn split_paragraphs(text: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let mut cur: Vec<&str> = Vec::new();

    for line in text.lines() {
        if line.trim().is_empty() {
            if !cur.is_empty() {
                let p = cur.join("\n");
                let p = p.trim().to_string();
                if !p.is_empty() {
                    out.push(p);
                }
                cur.clear();
            }
        } else {
            cur.push(line);
        }
    }
    if !cur.is_empty() {
        let p = cur.join("\n");
        let p = p.trim().to_string();
        if !p.is_empty() {
            out.push(p);
        }
    }
    out
}

/// 合并过短的相邻段，直到达到下限。
///
/// 下限是 `target * MERGE_FLOOR_RATIO`，同时不超过 `target` 本身
/// （目标很小时比例下限会大于目标，那种情况下「够长」就等于目标）。
fn merge_short(paras: Vec<String>, target: usize) -> Vec<String> {
    let floor = ((target as f64) * MERGE_FLOOR_RATIO) as usize;
    let floor = floor.clamp(1, target).min(target);

    let mut out: Vec<String> = Vec::new();
    let mut buf = String::new();

    for p in paras {
        if buf.is_empty() {
            buf = p;
        } else if char_len(&buf) < floor {
            // 缓冲区还太短：接上这一段。
            buf.push_str("\n\n");
            buf.push_str(&p);
        } else {
            out.push(std::mem::take(&mut buf));
            buf = p;
        }
        // 合并后仍可能超长：留给第 3 步去切，这里不管。
    }
    if !buf.is_empty() {
        out.push(buf);
    }

    // 合并出来的段可能仍然过短（比如全是短段但总数也不多）。
    // 这种情况只剩一段时无可再合并，直接放行 —— 硬造一个块不如
    // 让一个短块存在：它至少是语义完整的。
    out
}

/// 把一个超长段切成不超过 `target` 的块。
///
/// 优先在句末标点处切（中英文都认），其次在换行处，
/// 都没有才硬切。硬切是兜底：一段 5000 字没有标点的文本（比如
/// 抓来的乱码、base64）必须能切完，且**不能无限循环**。
fn split_long(text: &str, target: usize) -> Vec<String> {
    let chars: Vec<char> = text.chars().collect();
    let mut out: Vec<String> = Vec::new();
    let mut start = 0usize;

    while start < chars.len() {
        let remain = chars.len() - start;
        if remain <= target {
            let piece: String = chars[start..].iter().collect();
            let piece = piece.trim().to_string();
            if !piece.is_empty() {
                out.push(piece);
            }
            break;
        }

        let hard_end = start + target;
        // 在窗口内**从后往前**找最好的切点：越靠后越好，
        // 但句末标点优先于换行，换行优先于逗号。
        let cut = find_cut(&chars, start, hard_end).unwrap_or(hard_end);

        // 防御：切点必须真的前进。find_cut 保证 > start，
        // 但这里再夹一次 —— 一个返回 start 的切点会让循环永不结束。
        let cut = cut.max(start + 1).min(hard_end);

        let piece: String = chars[start..cut].iter().collect();
        let piece = piece.trim().to_string();
        if !piece.is_empty() {
            out.push(piece);
        }
        start = cut;
    }
    out
}

/// 在 `[start, end)` 里找一个「好看」的切点（返回切点后的下标，即包含标点）。
///
/// 顺序：句末标点 → 换行 → 逗号/顿号 → 空格。找不到返回 `None`（调用方硬切）。
fn find_cut(chars: &[char], start: usize, end: usize) -> Option<usize> {
    if end <= start + 1 {
        return None;
    }

    // 三条通道，优先级从高到低。每条都从后往前扫（越靠后切，块越饱满）。
    let tiers: [&[char]; 3] = [
        // 句末：中英文句号、问号、叹号、分号
        &['。', '！', '？', '；', '.', '!', '?', ';'],
        // 换行
        &['\n'],
        // 次级分隔：逗号、顿号、冒号、空格
        &['，', '、', '：', ',', ':', ' '],
    ];

    for tier in tiers {
        let mut i = end;
        while i > start + 1 {
            i -= 1;
            if tier.contains(&chars[i]) {
                // 切点取 i+1：把标点留在前一块里（句号跟着上一句）。
                return Some((i + 1).min(end));
            }
        }
    }
    None
}

/// 给相邻块加重叠：把前一块的末尾若干字符拼到后一块开头。
///
/// # 为什么不是「从原文重新取窗口」
///
/// 那种做法会让每个块变成「固定窗口 + 步进」，而步进是 `target - overlap`。
/// 它的问题是：块边界落在哪完全由字数决定，前面的语义切分就白做了。
/// 这里的做法是**保留语义切分的结果**，只在提交时补上一段上文。
///
/// 代价：后一块开头会重复前一块的尾巴。这是刻意的 —— 检索时重复的
/// 一点点文本换来「跨边界的答案仍可读」。
///
/// 另有一条约束：加重叠后的块长不超过 `target + overlap`。
/// 不设这条的话，一个刚好 `target` 长的块加完重叠会显著超长，
/// 「块大小落在合理范围」那条测试就守不住了。
fn apply_overlap(pieces: Vec<String>, overlap: usize, target: usize) -> Vec<String> {
    if pieces.len() <= 1 || overlap == 0 {
        return pieces.into_iter().map(|p| p.trim().to_string()).collect();
    }

    let mut out: Vec<String> = Vec::with_capacity(pieces.len());
    for (i, p) in pieces.iter().enumerate() {
        let body = p.trim();
        if i == 0 {
            out.push(body.to_string());
            continue;
        }

        let prev = &pieces[i - 1];
        let tail = tail_chars(prev, overlap);
        if tail.is_empty() {
            out.push(body.to_string());
            continue;
        }

        // 拼接后若超过 `target + overlap`，先砍自己的正文而不是丢掉重叠：
        // 重叠是「上文」，砍它等于回到无重叠的老问题。
        let budget = target.saturating_add(overlap);
        let mut merged = String::with_capacity(tail.len() + body.len() + 1);
        merged.push_str(&tail);
        merged.push('\n');
        merged.push_str(body);

        if char_len(&merged) > budget {
            let cut = truncate_chars(&merged, budget);
            merged = cut;
        }
        out.push(merged.trim().to_string());
    }
    out
}

/// 取字符串末尾 `n` 个字符（按字符而非字节，中文才不会被切坏）。
///
/// # 已知限制：可能从单词中间开始
///
/// 实证里出现过这样的块：
///
/// ```text
/// 第 3 块尾: …告警规则里，CPU 持续五分钟超过 90% 会发钉钉。磁盘…
/// 第 4 块头: CPU 持续五分钟超过 90% 会发钉钉。磁盘使用率超过 85% 会发钉钉加短信。
///            ↑ 这里是「CPU」，重叠点落在「C」和「PU」之间就成了「PU 持续…」
/// ```
///
/// 这是刻意的取舍：重叠的目的是**保住跨边界的信息**，而即便从词中间
/// 开始，那半截词也在紧随其后的正文里立刻补全（「PU 持续…」读一遍就
/// 知道是 CPU）。修它要引入分词或「退到最近的词边界」的启发式，
/// 而启发式在中文里判不准边界（中文没有空格），反而会造出更短的
/// 无效重叠。所以这里保持简单，把限制写在能看到的地方。
fn tail_chars(s: &str, n: usize) -> String {
    if n == 0 {
        return String::new();
    }
    let count = s.chars().count();
    if count <= n {
        return s.trim().to_string();
    }
    // 从「末尾往回数 n 个字符」的位置开始取。
    let skip = count - n;
    s.chars().skip(skip).collect::<String>().trim().to_string()
}

/// 截断到 `n` 个字符（用于把超预算的块压回去）。
fn truncate_chars(s: &str, n: usize) -> String {
    if s.chars().count() <= n {
        return s.to_string();
    }
    s.chars().take(n).collect()
}

/// 字符数（不是字节数）。中文按 1 个字符算，与「600 字」的直觉一致。
fn char_len(s: &str) -> usize {
    s.chars().count()
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    const T: usize = DEFAULT_CHUNK_TARGET;
    const O: usize = DEFAULT_CHUNK_OVERLAP;

    #[test]
    fn short_text_is_one_chunk() {
        let s = "端口是 8080。数据库在 3306。";
        let chunks = chunk_text(s, T, O);
        assert_eq!(chunks.len(), 1, "短文本不该被切");
        assert_eq!(chunks[0], s);
    }

    #[test]
    fn empty_text_yields_nothing() {
        assert!(chunk_text("", T, O).is_empty());
        assert!(chunk_text("   \n\n\t  ", T, O).is_empty(), "全空白也算空");
    }

    #[test]
    fn single_char_text_survives() {
        // 单字是边界条件：不能因为「不到下限」被丢掉。
        let chunks = chunk_text("字", T, O);
        assert_eq!(chunks, vec!["字".to_string()]);
    }

    #[test]
    fn splits_on_blank_lines() {
        // 每段都够长（> 240），所以不会被合并 —— 应该一段一块。
        let long = |tag: &str| format!("{tag}{}", "内容".repeat(150));
        let text = format!("{}\n\n{}\n\n{}", long("甲"), long("乙"), long("丙"));
        let chunks = chunk_text(&text, T, O);
        assert_eq!(chunks.len(), 3, "三个够长的段应各自成块");
        // 第 0 块的开头是原文开头。后面的块因为**重叠**会带上前一块的尾巴，
        // 所以只能断言「包含」而不是「以它开头」—— 重叠是刻意的。
        assert!(chunks[0].starts_with('甲'), "第 0 块顺序必须与原文一致");
        assert!(chunks[1].contains('乙'), "第 1 块该含乙段");
        assert!(chunks[2].contains('丙'), "第 2 块该含丙段");
        // 顺序：甲在乙前，乙在丙前。
        let pos = |ch: char| text.find(ch).unwrap();
        assert!(pos('甲') < pos('乙') && pos('乙') < pos('丙'));
    }

    #[test]
    fn merges_short_paragraphs() {
        // 每段 8 字，远短于 240 的下限 —— 必须被合并。
        let p = "这是一小段文字。";
        let text = vec![p; 20].join("\n\n");
        let chunks = chunk_text(&text, T, O);
        assert_eq!(
            chunks.len(),
            1,
            "20 个 8 字段落合并后只有 198 字，仍在一块的容量内：实际 {} 块",
            chunks.len()
        );
    }

    #[test]
    fn merged_blocks_reach_the_floor() {
        // 更多短段 → 会跨过下限，于是产生多块且每块都不该是碎片。
        let p = "这是一小段文字。";
        let text = vec![p; 120].join("\n\n");
        let chunks = chunk_text(&text, T, O);
        assert!(chunks.len() > 1, "120 段必须切出多块，实际 {}", chunks.len());
        // 除最后一块外，每块都应达到合并下限（240）。
        for c in &chunks[..chunks.len() - 1] {
            assert!(
                char_len(c) >= 240,
                "非末块不该是小碎片：{} 字",
                char_len(c)
            );
        }
        // 末块是余数，只要求它非空且完整。
        assert!(!chunks.last().unwrap().is_empty());
    }

    #[test]
    fn splits_long_paragraph_on_sentence_end() {
        // 一个没有空行的超长段：必须按句号切。
        let sentence = "这是一个完整的句子，用来说明切分位置。";
        let text = sentence.repeat(60); // 约 1200 字
        let chunks = chunk_text(&text, T, O);
        assert!(chunks.len() > 1, "超长段必须被切开");
        // 每块（除最后）都应以句号结尾 —— 证明是在句末切的，不是硬切。
        for c in &chunks[..chunks.len() - 1] {
            let last = c.chars().last().unwrap();
            assert_eq!(last, '。', "切点应落在句号后：块尾是 {last:?}");
        }
    }

    #[test]
    fn overlap_shares_boundary_text() {
        // 造两段互不相同的长文本，确保它们被切成多个块。
        let a = "甲".repeat(700);
        let b = "乙".repeat(700);
        let text = format!("{a}\n\n{b}");
        let chunks = chunk_text(&text, T, O);
        assert!(chunks.len() >= 2, "前提：至少两块");

        // 第 2 块的开头应该来自第 1 块的末尾（重叠生效）。
        let c0_tail: String = chunks[0]
            .chars()
            .rev()
            .take(30)
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .collect();
        assert!(
            chunks[1].starts_with(&c0_tail),
            "第 2 块应以第 1 块的末尾开头（重叠失效）。\n块0尾: {:?}\n块1头: {:?}",
            c0_tail,
            chunks[1].chars().take(40).collect::<String>()
        );
    }

    #[test]
    fn no_infinite_loop_on_unpunctuated_text() {
        // 5000 个字符、没有任何标点或空行：必须有界地切完。
        let text = "x".repeat(5000);
        let chunks = chunk_text(&text, T, O);
        assert!(!chunks.is_empty());
        let total: usize = chunks.iter().map(|c| char_len(c)).sum();
        // 有重叠，所以总长会略多于原文；但必须远小于「无限增长」的量级。
        assert!(
            total < 5000 * 3,
            "总长 {total} 说明切分没有收敛（疑似死循环或重复拼接）"
        );
        assert!(chunks.len() <= 20, "5000/600 最多十几块，实际 {}", chunks.len());
    }

    #[test]
    fn mixed_chinese_and_english() {
        // 中英混排 + 英文句号切分。
        let en = "The server listens on port 8080. It stores data in SQLite. ";
        let zh = "服务监听 8080 端口。数据存在 SQLite 里。";
        let text = format!("{}{}", en.repeat(20), zh.repeat(20));
        let chunks = chunk_text(&text, T, O);
        assert!(chunks.len() > 1, "混排文本也该被切");
        // 不能切出乱码（字符边界必须完整）。
        for c in &chunks {
            assert!(!c.is_empty());
            assert!(std::str::from_utf8(c.as_bytes()).is_ok());
        }
    }

    #[test]
    fn chunk_sizes_stay_in_reasonable_range() {
        // 真实形状：一堆长短不一的段落。
        let mut text = String::new();
        for i in 0..30 {
            if i % 5 == 0 {
                text.push_str(&format!("## 第 {i} 节\n\n"));
            }
            let body = "这一段说明某个配置项的含义与默认值，长度中等。".repeat(1 + i % 4);
            text.push_str(&body);
            text.push_str("\n\n");
        }
        let chunks = chunk_text(&text, T, O);
        assert!(chunks.len() > 1, "前提：文本够长");
        for c in &chunks {
            let n = char_len(c);
            assert!(n > 5, "出现了 {n} 字的碎块：{c:?}");
            assert!(
                n <= T + O + 8,
                "出现了 {n} 字的超大块（上限 {}）",
                T + O + 8
            );
        }
    }

    #[test]
    fn target_and_overlap_are_sanitized() {
        // target=0 会被夹到 1；overlap >= target 会被夹到 target-1。
        // 关键是不能死循环。
        let chunks = chunk_text("abcdef", 0, 100);
        assert!(!chunks.is_empty());

        let chunks = chunk_text("abcdef", 1, 1);
        assert!(!chunks.is_empty());
    }

    #[test]
    fn overlap_may_start_mid_word_but_content_is_complete() {
        // 实证里见过的形状：重叠从「CPU」中间开始，块头是「PU 持续…」。
        //
        // 这里钉住**真正要紧的性质**：无论重叠从哪个字符开始，
        // 该块自己的正文必须完整（不能因为加重叠而丢掉自己的开头）。
        let text = "告警规则在这里。".repeat(30) + "\n\n" + &"CPU 持续五分钟超过 90% 会发钉钉。".repeat(12);
        let chunks = chunk_text(&text, 300, 40);
        assert!(chunks.len() >= 2, "前提：至少两块");

        // 最后一块必须包含它自己的完整开头（「CPU」那一段的起点）。
        let last = chunks.last().unwrap();
        assert!(
            last.contains("CPU 持续五分钟"),
            "最后一块的正文被重叠挤掉了: {:?}",
            &last[..last.len().min(80)]
        );
    }

    #[test]
    fn prefix_carries_document_title() {
        let text = "第一段内容。".repeat(100);
        let chunks = chunk_with_prefix(&text, "运维手册", 300, 50);
        assert!(!chunks.is_empty());
        assert!(
            chunks[0].starts_with("[文档：运维手册｜第 1 段]"),
            "前缀格式不符: {:?}",
            &chunks[0][..chunks[0].len().min(40)]
        );
    }

    #[test]
    fn empty_title_adds_no_prefix() {
        let chunks = chunk_with_prefix("一段短文本。", "", T, O);
        assert_eq!(chunks, vec!["一段短文本。".to_string()], "空标题不该加前缀");
    }

    #[test]
    fn defaults_are_the_documented_values() {
        // 硬性要求：target = 600、overlap = 80。
        assert_eq!(DEFAULT_CHUNK_TARGET, 600);
        assert_eq!(DEFAULT_CHUNK_OVERLAP, 80);
    }
}

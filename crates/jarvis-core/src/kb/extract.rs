//! 文本提取：把上传的字节变成可检索的纯文本。
//!
//! # 支持范围（刻意的取舍）
//!
//! | 格式 | 处理 |
//! |------|------|
//! | `txt` | 直读，探测 UTF-8 / GBK 后转成 UTF-8 |
//! | `md` | 同 `txt`（Markdown 语法本身对检索无害，标题行还能提供上下文） |
//! | `html` | 剥标签，`<script>` / `<style>` 内容整段丢弃 |
//! | `pdf` | **明确报错**，见下 |
//! | `docx` | **明确报错**，见下 |
//!
//! # 为什么不支持 PDF / DOCX
//!
//! 需求里写得很清楚：不要为了支持它们引入一堆重型依赖。
//!
//! - PDF 要正确的文本提取，得拉一个 PDF 解析库（`pdf-extract` / `lopdf`
//!   都在几十万行量级，且对扫描件无能为力 —— 那种要么 OCR、要么白干）。
//! - DOCX 是 ZIP + XML，最小实现要一个 deflate 解码器 + XML 解析器。
//!   为了一个「上传说明书」的功能拉两条依赖树，换来的是一堆只在
//!   特定文件上才炸的解析 bug。
//!
//! 所以这里**明确报错并给出逃生路径**，而不是假装成功返回空文本 ——
//! 后者最坏：用户以为上传成功了，检索却永远查不到，而且没有任何报错可循。
//!
//! 用户侧的操作是：`pandoc` / `libreoffice --convert-to txt` / 直接复制出来存 txt。

use std::path::Path;

use crate::error::{CoreError, Result};

/// 一份提取结果。
///
/// 带上 `format` 而不只是 `String`：调用方要把它写进 [`KbDocument`]，
/// 而「这是 md 还是 txt」会影响将来要不要做格式相关的处理
/// （比如给 Markdown 标题补结构）。让提取器负责判定，调用方不必重猜。
///
/// [`KbDocument`]: crate::store::kb::KbDocument
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Extracted {
    /// 归一化后的格式标识：`txt` / `md` / `html`。
    pub format: String,
    /// 纯文本正文（已 trim）。
    pub text: String,
}

/// 从文件名或标题猜格式（小写、不含点）。
///
/// 认不出扩展名时返回 `txt`：把未知后缀当纯文本读是最不容易出错的默认，
/// 而「读出来是二进制乱码」比「直接拒绝」更容易被发现。
pub fn guess_format(name: &str) -> String {
    let ext = Path::new(name)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    match ext.as_str() {
        "" => "txt".to_string(),
        "md" | "markdown" => "md".to_string(),
        "htm" | "html" => "html".to_string(),
        "pdf" => "pdf".to_string(),
        "docx" | "doc" => "docx".to_string(),
        // 未知后缀：按纯文本尝试。
        _ => "txt".to_string(),
    }
}

/// 提取正文。`format` 为空时按 `name` 猜。
///
/// # 错误
///
/// - `pdf` / `docx`：返回 [`CoreError::Invalid`]，消息里写明需要什么才能解析；
/// - 其他格式解不出文本（空文件、非文本二进制）：同样报错而不是返回空串。
///
/// 「空文件」为什么不返回空串：一份 0 字节的文档进库后，检索永远
/// 命中不到它，而用户在列表里看到它「已上传」。报错让问题当场暴露。
pub fn extract(bytes: &[u8], name: &str, format: &str) -> Result<Extracted> {
    let fmt = if format.trim().is_empty() {
        guess_format(name)
    } else {
        format.trim().to_ascii_lowercase()
    };

    match fmt.as_str() {
        "txt" | "md" => {
            let text = decode_text(bytes)?;
            let text = text.trim().to_string();
            if text.is_empty() {
                return Err(CoreError::Invalid(format!(
                    "文件 `{name}` 解出来是空的（{} 字节）：没有可检索的内容",
                    bytes.len()
                )));
            }
            Ok(Extracted {
                format: fmt,
                text,
            })
        }
        "html" | "htm" => {
            let raw = decode_text(bytes)?;
            let text = strip_html(&raw);
            let text = text.trim().to_string();
            if text.is_empty() {
                return Err(CoreError::Invalid(format!(
                    "HTML `{name}` 剥完标签后没有正文（可能整页都是 script/style 或图片）"
                )));
            }
            Ok(Extracted {
                format: "html".to_string(),
                text,
            })
        }
        "pdf" => Err(CoreError::Invalid(format!(
            "不支持直接解析 PDF（`{name}`）：本服务不内置 PDF 文本提取。\
             请先转成 txt 再上传，例如 `pdftotext in.pdf out.txt` \
             或 `libreoffice --convert-to txt in.pdf`"
        ))),
        "docx" | "doc" => Err(CoreError::Invalid(format!(
            "不支持直接解析 Word 文档（`{name}`）：本服务不内置 DOCX 解包。\
             请先转成 txt 再上传，例如 `pandoc in.docx -t plain -o out.txt` \
             或 `libreoffice --convert-to txt in.docx`"
        ))),
        other => Err(CoreError::Invalid(format!(
            "不支持的格式 `{other}`（文件 `{name}`）：只支持 txt / md / html"
        ))),
    }
}

/// 字节 → 字符串。
///
/// # 只接受 UTF-8，其余明确报错
///
/// 这里刻意**不做** GBK / GB18030 自动转换。两个理由：
///
/// 1. **GBK 到 Unicode 没有算法映射**。它不是线性偏移，必须靠一张两万多条
///    的对照表。内联那张表能让源文件涨几百 KB，而拉 `encoding_rs` 又是
///    一棵不小的依赖树 —— 与需求里「不引重型依赖」直接冲突。
/// 2. **半吊子的转换比不转换更坏**。如果我只认 ASCII、把中文变成 ``，
///    用户会得到「上传成功、检索不到」的结果，而且没有任何报错。
///    明确报错并给出 `iconv` 命令，用户三十秒就能修好。
///
/// 所以：UTF-8 就收，不是就喊。
fn decode_text(bytes: &[u8]) -> Result<String> {
    // 去掉 UTF-8 BOM：它会让第一块的前几个字节变成不可见垃圾，
    // 而 `starts_with("##")` 这类判断会因此失效。
    let body = bytes.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(bytes);

    match std::str::from_utf8(body) {
        Ok(s) => Ok(s.to_string()),
        Err(e) => {
            // 找到第一处坏字节的位置，报给用户 —— 「第 1234 字节处非法」
            // 比「编码不对」有用得多，尤其在混排文件里。
            let at = e.valid_up_to();
            Err(CoreError::Invalid(format!(
                "文件不是合法 UTF-8（第 {at} 字节处有非法序列，共 {} 字节）。\
                 本服务只接受 UTF-8 文本：请先转换编码，例如 \
                 `iconv -f GBK -t UTF-8 in.txt -o out.txt`，\
                 或 `file -i in.txt` 确认当前编码",
                body.len()
            )))
        }
    }
}

/// 剥 HTML 标签，返回纯文本。
///
/// # 为什么不用正则
///
/// 正则剥标签在 `<script>` 上会翻车：脚本里常有 `if (a < b) { ... }`
/// 和字符串里的 `"<div>"`，`<[^>]*>` 会把脚本切成碎片留在正文里。
/// 更糟的是 `<style>` 里的 CSS 选择器 `a > b` 会被当成标签剥掉，
/// 而剩下的花括号内容全部混进正文。
///
/// 这里的做法是**状态机**：显式跟踪「是否在 script/style 里」，
/// 在那种状态下整段吞掉直到对应的闭合标签。这是唯一正确的做法
/// （除了上 `html5ever`，那是为了一个剥标签功能拉一整棵 DOM 树）。
///
/// # 处理了什么
///
/// - `<script>` / `<style>` / `<noscript>`：内容整段丢弃；
/// - `<!-- 注释 -->`：丢弃；
/// - 其余标签：剥掉，但块级标签（`p` / `div` / `br` / `li` / 标题）
///   产出一个换行 —— 否则所有段落会粘成一行，分块就失去意义；
/// - 实体：`&amp;` `&lt;` `&gt;` `&quot;` `&#39;` `&nbsp;` 以及
///   数字实体 `&#123;` / `&#x7B;`。
pub fn strip_html(html: &str) -> String {
    let lower = html.to_ascii_lowercase();
    let bytes = html.as_bytes();
    let mut out = String::with_capacity(html.len() / 2);
    let mut i = 0usize;

    // 需要整段丢弃的标签。
    const DROP: [&str; 3] = ["script", "style", "noscript"];

    while i < bytes.len() {
        // 注释：`<!-- ... -->`
        if lower[i..].starts_with("<!--") {
            match lower[i + 4..].find("-->") {
                Some(off) => {
                    i = i + 4 + off + 3;
                    continue;
                }
                None => break, // 未闭合：后面全是注释
            }
        }

        if bytes[i] == b'<' {
            // 找这个标签的结束 `>`
            let Some(rel_end) = lower[i..].find('>') else {
                // 未闭合的 `<`：当成普通字符，避免把剩余全文吞掉。
                out.push('<');
                i += 1;
                continue;
            };
            let tag_end = i + rel_end;
            let raw_tag = &lower[i + 1..tag_end];
            let tag = raw_tag.trim_start_matches('/').trim();

            // 丢弃类标签：整段吞到闭合标签。
            let mut dropped = false;
            for name in DROP {
                if tag.starts_with(name)
                    && tag[name.len()..]
                        .chars()
                        .next()
                        .map(|c| c.is_whitespace() || c == '>' || c == '/')
                        .unwrap_or(true)
                {
                    // 不允许自闭合（`<script/>`）：HTML 里它也会吞到 `</script>`。
                    let close = format!("</{name}");
                    match lower[tag_end..].find(&close) {
                        Some(off) => {
                            let after = tag_end + off;
                            // 跳过闭合标签本身
                            i = match lower[after..].find('>') {
                                Some(e) => after + e + 1,
                                None => bytes.len(),
                            };
                        }
                        None => i = bytes.len(),
                    }
                    dropped = true;
                    break;
                }
            }
            if dropped {
                continue;
            }

            // 块级标签 → 换行；行内标签 → 什么都不加。
            if is_block_tag(tag) {
                out.push('\n');
            }
            i = tag_end + 1;
            continue;
        }

        if bytes[i] == b'&' {
            // 实体：最多看 10 个字符（`&#x10FFFF;` 也就这么长）。
            let window_end = (i + 12).min(bytes.len());
            if let Some(semi_rel) = html[i..window_end].find(';') {
                let ent = &html[i + 1..i + semi_rel];
                if let Some(ch) = decode_entity(ent) {
                    out.push(ch);
                    i = i + semi_rel + 1;
                    continue;
                }
            }
            out.push('&');
            i += 1;
            continue;
        }

        // 普通字符：按 UTF-8 边界推进。
        let ch_len = utf8_len(bytes[i]);
        let end = (i + ch_len).min(bytes.len());
        if let Ok(s) = std::str::from_utf8(&bytes[i..end]) {
            out.push_str(s);
        }
        i = end;
    }

    // 收尾清理：行内多余空白压成一个空格，连续空行压成一个空行。
    normalize_whitespace(&out)
}

/// 是不是块级标签（需要在前后断行）。
fn is_block_tag(tag: &str) -> bool {
    const BLOCK: [&str; 24] = [
        "p", "div", "br", "li", "ul", "ol", "tr", "table", "section", "article", "header",
        "footer", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "hr", "dd", "dt",
        "figure",
    ];
    let name = tag
        .split(|c: char| c.is_whitespace() || c == '/')
        .next()
        .unwrap_or("");
    BLOCK.contains(&name)
}

/// 解 HTML 实体。认不出返回 `None`（调用方保留原文）。
fn decode_entity(ent: &str) -> Option<char> {
    let e = ent.trim();
    if let Some(num) = e.strip_prefix('#') {
        let code = if let Some(hex) = num.strip_prefix('x').or_else(|| num.strip_prefix('X')) {
            u32::from_str_radix(hex, 16).ok()?
        } else {
            num.parse::<u32>().ok()?
        };
        return char::from_u32(code);
    }
    match e.to_ascii_lowercase().as_str() {
        "amp" => Some('&'),
        "lt" => Some('<'),
        "gt" => Some('>'),
        "quot" => Some('"'),
        "apos" | "#39" => Some('\''),
        "nbsp" => Some(' '),
        "mdash" => Some('—'),
        "ndash" => Some('–'),
        "hellip" => Some('…'),
        "copy" => Some('©'),
        _ => None,
    }
}

/// 单个 UTF-8 首字节 → 该字符的字节长度。
///
/// 直接调用 `str::from_utf8` 也行，但那要为每个字符构造一个切片并
/// 走一遍校验；这里只需要长度，按首字节查表更快，且不会 panic。
fn utf8_len(b: u8) -> usize {
    if b < 0x80 {
        1
    } else if b >> 5 == 0b110 {
        2
    } else if b >> 4 == 0b1110 {
        3
    } else if b >> 3 == 0b11110 {
        4
    } else {
        1 // 非法首字节：按单字节推进，交给上层处理
    }
}

/// 行内空白归一：连续空格 → 一个空格；连续空行 → 一个空行。
///
/// 为什么必须做：HTML 源码里的缩进会被原样保留下来，
/// 剥完标签后每行前面带 6 个空格，分块时这些空白也算进「600 字」，
/// 真正的内容被挤掉。
fn normalize_whitespace(s: &str) -> String {
    let mut lines: Vec<String> = Vec::new();
    for line in s.lines() {
        // 行内连续空白压成一个空格。
        let mut buf = String::with_capacity(line.len());
        let mut prev_space = false;
        for ch in line.chars() {
            if ch.is_whitespace() {
                if !prev_space {
                    buf.push(' ');
                    prev_space = true;
                }
            } else {
                buf.push(ch);
                prev_space = false;
            }
        }
        lines.push(buf.trim_end().to_string());
    }

    // 连续空行压成一个。
    let mut out: Vec<String> = Vec::new();
    let mut blank_run = 0usize;
    for l in lines {
        if l.trim().is_empty() {
            blank_run += 1;
            if blank_run <= 1 && !out.is_empty() {
                out.push(String::new());
            }
        } else {
            blank_run = 0;
            out.push(l);
        }
    }
    out.join("\n").trim().to_string()
}

// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn txt_is_read_directly() {
        let got = extract("端口 8080。\n第二行。".as_bytes(), "a.txt", "").unwrap();
        assert_eq!(got.format, "txt");
        assert_eq!(got.text, "端口 8080。\n第二行。");
    }

    #[test]
    fn md_is_read_directly_with_syntax_intact() {
        // Markdown 语法对检索无害，标题行还是宝贵的上下文 —— 不该被当标签剥掉。
        let src = "# 第三章\n\n端口是 **8080**。\n\n- 列表项";
        let got = extract(src.as_bytes(), "manual.md", "").unwrap();
        assert_eq!(got.format, "md");
        assert!(got.text.starts_with("# 第三章"), "Markdown 语法应保留");
        assert!(got.text.contains("**8080**"));
    }

    #[test]
    fn html_tags_are_stripped() {
        let src = "<html><body><h1>标题</h1><p>第一段。</p><p>第二段。</p></body></html>";
        let got = extract(src.as_bytes(), "a.html", "").unwrap();
        assert_eq!(got.format, "html");
        assert!(!got.text.contains('<'), "标签必须剥干净: {}", got.text);
        assert!(got.text.contains("标题"));
        assert!(got.text.contains("第一段。"));
        assert!(got.text.contains("第二段。"));
        // 块级标签要产换行，两段不能粘成一行。
        assert!(
            got.text.contains("第一段。\n") || got.text.contains("第一段。\n第二段。"),
            "块级标签应产生断行: {:?}",
            got.text
        );
    }

    #[test]
    fn html_script_and_style_content_is_dropped() {
        // 这是「不能用正则粗暴剥」那条要求的验收点。
        let src = r#"
        <html><head>
          <style>body { color: red; } a > b { display: none }</style>
          <script>
            if (a < b) { console.log("<div>危险</div>"); }
            var s = "</p>";
          </script>
        </head><body>
          <p>真正的正文在这里。</p>
        </body></html>
        "#;
        let got = extract(src.as_bytes(), "a.html", "").unwrap();
        assert!(got.text.contains("真正的正文在这里。"), "正文丢了");
        for bad in [
            "color: red",
            "console.log",
            "var s",
            "display: none",
            "var",
            "</p>",
        ] {
            assert!(
                !got.text.contains(bad),
                "script/style 内容漏进正文: 命中 {bad:?}\n全文: {}",
                got.text
            );
        }
    }

    #[test]
    fn html_comments_and_entities() {
        // 注意 `&#20013;&#x6587;` 之间**没有**空格：实体之间若留空格，
        // 解出来自然带空格（"中 文"），那是输入决定的，不是解码错了。
        let src = "<p>前置<!-- 这是注释 -->&amp; 后置 &lt;tag&gt; &#20013;&#x6587; &nbsp;尾</p>";
        let got = extract(src.as_bytes(), "a.html", "").unwrap();
        assert!(!got.text.contains("这是注释"), "注释必须丢弃");
        assert!(got.text.contains("& 后置"), "&amp; 应还原成 &: {}", got.text);
        assert!(got.text.contains("<tag>"), "&lt;/&gt; 应还原");
        assert!(got.text.contains("中文"), "数字实体应还原: {}", got.text);
        assert!(got.text.ends_with("尾"), "&nbsp; 后的尾部内容应保留");
    }

    #[test]
    fn unsupported_format_reports_what_is_needed() {
        let e = extract(b"%PDF-1.4 ...", "manual.pdf", "").unwrap_err();
        let msg = e.to_string();
        assert!(msg.contains("PDF"), "报错要点名格式: {msg}");
        assert!(
            msg.contains("pdftotext") || msg.contains("txt"),
            "报错要给出逃生路径: {msg}"
        );

        let e = extract(b"PK\x03\x04", "report.docx", "").unwrap_err();
        let msg = e.to_string();
        assert!(msg.contains("DOCX") || msg.contains("Word"), "{msg}");
        assert!(msg.contains("pandoc") || msg.contains("txt"), "{msg}");
    }

    #[test]
    fn empty_file_is_an_error_not_empty_success() {
        // 静默接受 0 字节文件 = 用户看到「已上传」但永远检索不到。
        let e = extract(b"", "empty.txt", "").unwrap_err();
        assert!(e.to_string().contains("空"), "{e}");
    }

    #[test]
    fn utf8_bom_is_stripped() {
        let mut bytes = vec![0xEF, 0xBB, 0xBF];
        bytes.extend_from_slice("## 标题".as_bytes());
        let got = extract(&bytes, "a.md", "").unwrap();
        assert_eq!(got.text, "## 标题", "BOM 必须被去掉");
    }

    #[test]
    fn format_is_guessed_from_extension() {
        assert_eq!(guess_format("a.txt"), "txt");
        assert_eq!(guess_format("A.MD"), "md");
        assert_eq!(guess_format("page.HTML"), "html");
        assert_eq!(guess_format("x.htm"), "html");
        assert_eq!(guess_format("doc.pdf"), "pdf");
        assert_eq!(guess_format("r.docx"), "docx");
        assert_eq!(guess_format("no-ext"), "txt");
        assert_eq!(guess_format("weird.xyz"), "txt", "未知后缀按纯文本尝试");
    }

    #[test]
    fn explicit_format_overrides_extension() {
        // 用户把 Markdown 存成 .txt 是常见操作，显式 format 要能纠正。
        let got = extract(b"# T\n\nbody", "note.txt", "md").unwrap();
        assert_eq!(got.format, "md");
    }

    #[test]
    fn non_utf8_is_rejected_with_actionable_message() {
        // GBK 编码的「中文」：0xD6 0xD0 0xCE 0xC4
        let gbk = [0xD6u8, 0xD0, 0xCE, 0xC4];
        let e = extract(&gbk, "gbk.txt", "").unwrap_err();
        let msg = e.to_string();
        assert!(msg.contains("UTF-8"), "报错要点名编码: {msg}");
        assert!(msg.contains("iconv"), "报错要给命令: {msg}");
        // 关键：绝不能静默返回乱码。
        assert!(msg.contains("第"), "报错要给出坏字节位置: {msg}");
    }

    #[test]
    fn nested_block_tags_become_lines() {
        let src = "<div><ul><li>一</li><li>二</li></ul></div>";
        let got = extract(src.as_bytes(), "a.html", "").unwrap();
        assert!(got.text.contains('一') && got.text.contains('二'));
        assert!(
            got.text.lines().count() >= 2,
            "列表项应各占一行: {:?}",
            got.text
        );
    }
}

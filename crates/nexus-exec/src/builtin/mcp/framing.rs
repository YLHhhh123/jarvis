//! 消息分帧：MCP over stdio 用**换行分隔的 JSON**。
//!
//! ## 为什么不是 Content-Length
//!
//! LSP（Language Server Protocol）用 `Content-Length: N\r\n\r\n<body>` 分帧。
//! MCP 的 stdio 传输**不用**那个：它规定每条消息是一行 JSON，以 `\n` 结束。
//!
//! 混淆这两者会导致最恶心的一类故障：**看起来连上了，但一条消息都读不到**。
//! 因为我们的读取端在等 `\r\n\r\n`，而服务端发的是 `{...}\n`。
//!
//! ## 三个必须处理的现实情况
//!
//! 1. **消息里可能有换行**。JSON 字符串内可以有 `\n`（转义为 `\\n`），
//!    但**实际的 0x0A 字节**不会出现在字符串内部 —— 所以按 `\n` 切分是安全的。
//!    前提是发送端不 pretty-print（MCP 规范要求紧凑单行）。
//! 2. **空行**。有些实现在消息之间插空行。跳过，不当错误。
//! 3. **超长行**。恶意或故障服务端可能吐一行几个 GB。必须有上限，
//!    否则内存被吃光 —— 这与「服务端不可全信」是同一件事。

use crate::kernel::error::{ExecError, Result};

/// 单行上限。16 MiB 的依据：MCP 的常见工具（读文件、抓网页）返回值
/// 远小于此；再大说明对端行为异常，此时报错比继续读更安全。
pub const MAX_LINE_BYTES: usize = 16 * 1024 * 1024;

/// 把一条消息编码成「一行 + 换行」。
///
/// 用 `serde_json::to_string`（紧凑）而不是 `to_string_pretty`：
/// pretty 输出含真实换行，接收端按 `\n` 切分会把一个消息切成多段。
pub fn encode_line<T: serde::Serialize>(value: &T) -> Result<String> {
    let body = serde_json::to_string(value)
        .map_err(|e| ExecError::Protocol(format!("序列化 JSON-RPC 消息失败：{e}")))?;
    // 防线：如果序列化结果里出现真实换行（理论上不可能），
    // 说明 serde 配置被改过（比如 future 加了 pretty）。当场炸掉，别让对端收到半条消息。
    if body.contains('\n') || body.contains('\r') {
        return Err(ExecError::Protocol(
            "序列化结果含真实换行，会破坏换行分帧".into(),
        ));
    }
    Ok(format!("{body}\n"))
}

/// 判断一行是否可跳过（空白行）。
pub fn is_blank(line: &str) -> bool {
    line.trim().is_empty()
}

/// 校验并解析一行。
///
/// 分两步是为了给出**准确**的错误：超长与非法 JSON 是两种完全不同的故障，
/// 混成一句「解析失败」会让排障多绕一圈。
pub fn decode_line(line: &str) -> Result<serde_json::Value> {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return Err(ExecError::Protocol("空行不是有效消息".into()));
    }
    if trimmed.len() > MAX_LINE_BYTES {
        return Err(ExecError::Protocol(format!(
            "单条消息 {} 字节，超过上限 {MAX_LINE_BYTES}",
            trimmed.len()
        )));
    }
    serde_json::from_str(trimmed).map_err(|e| {
        ExecError::Protocol(format!(
            "JSON 解析失败：{e}（前 120 字符：{}）",
            trimmed.chars().take(120).collect::<String>()
        ))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn encode_appends_single_newline() {
        let s = encode_line(&json!({"a": 1})).unwrap();
        assert!(s.ends_with('\n'));
        assert_eq!(s.matches('\n').count(), 1, "只能有一个换行：{s:?}");
    }

    #[test]
    fn encode_is_compact() {
        let s = encode_line(&json!({"a": [1, 2]})).unwrap();
        assert!(!s.contains("\n "), "不应是 pretty 输出：{s:?}");
        assert!(s.contains(r#""a":[1,2]"#));
    }

    #[test]
    fn encode_rejects_embedded_newline() {
        // 字符串里的 \n 会被转义成 \\n（两个字符），不触发拒绝。
        let ok = encode_line(&json!({"s": "a\nb"}));
        assert!(ok.is_ok(), "转义后的换行是合法的：{ok:?}");
        assert!(!ok.unwrap().contains("\na"));
    }

    #[test]
    fn blank_lines_detected() {
        assert!(is_blank(""));
        assert!(is_blank("   "));
        assert!(is_blank("\t"));
        assert!(!is_blank("{}"));
    }

    #[test]
    fn decode_ok() {
        let v = decode_line(r#"{"jsonrpc":"2.0","id":1}"#).unwrap();
        assert_eq!(v["id"], 1);
    }

    #[test]
    fn decode_tolerates_surrounding_whitespace() {
        let v = decode_line("  {\"id\":2}  \n").unwrap();
        assert_eq!(v["id"], 2);
    }

    #[test]
    fn decode_empty_is_error() {
        let e = decode_line("   ").unwrap_err();
        assert!(e.to_string().contains("空行"));
    }

    #[test]
    fn decode_bad_json_reports_prefix() {
        let e = decode_line("{not json").unwrap_err();
        let s = e.to_string();
        assert!(s.contains("JSON 解析失败"), "{s}");
        assert!(s.contains("{not json"), "应带上原文片段：{s}");
    }

    #[test]
    fn decode_rejects_oversized() {
        let big = format!("\"{}\"", "x".repeat(MAX_LINE_BYTES + 10));
        let e = decode_line(&big).unwrap_err();
        assert!(e.to_string().contains("超过上限"), "{e}");
    }

    #[test]
    fn roundtrip() {
        let msg = json!({"jsonrpc": "2.0", "id": 7, "result": {"text": "中文内容\n多行"}});
        let line = encode_line(&msg).unwrap();
        let back = decode_line(&line).unwrap();
        assert_eq!(back, msg);
    }

    #[test]
    fn line_split_matches_newline_framing() {
        // 模拟读取端：按 \n 切分两条连发的消息。
        let a = encode_line(&json!({"id": 1})).unwrap();
        let b = encode_line(&json!({"id": 2})).unwrap();
        let stream = format!("{a}{b}");
        let lines: Vec<&str> = stream.split('\n').filter(|l| !is_blank(l)).collect();
        assert_eq!(lines.len(), 2, "{stream:?}");
        assert_eq!(decode_line(lines[0]).unwrap()["id"], 1);
        assert_eq!(decode_line(lines[1]).unwrap()["id"], 2);
    }
}

//! `Option<Vec<u8>>` 的 base64 序列化。
//!
//! # 为什么需要它
//!
//! serde 对 `Vec<u8>` 的默认表示是**数字数组**（`[82,73,70,70,...]`）。
//! 一段 3 秒 44.1kHz 单声道 WAV 是 26 万字节 —— 变成 JSON 就是 26 万个
//! 数字，约 90 万字符。后果：
//!
//! 1. 一帧几 MB，`cat` / `tail` 调试彻底没戏；
//! 2. 对端如果设了行长度上限（aiohttp 默认 4MiB），整条连接报废；
//! 3. 解析成本与帧长度平方相关地在某些实现里。
//!
//! base64 把体积压到 4/3 且保持单行可读。适配器侧（Python）的
//! `StdioTransport` 也用 `base64.b64encode`，两边口径必须一致 ——
//! 所以这段编解码只有一处实现，就是这里。
//!
//! # 为什么不做「空 Vec → null」
//!
//! 空字节与「没有音频」是两个状态：前者是适配器传了个坏附件，
//! 后者是纯文本。序列化时保留空串（`""`），反序列化时原样读回空 `Vec`，
//! 由上层的 [`crate::ChatRequest::has_audio`] 做归一化 —— 那里才是
//! 「该不该去调转写」的判断点。

use base64::engine::general_purpose::STANDARD;
use base64::Engine as _;
use serde::{Deserialize, Deserializer, Serializer};

/// 序列化：`Option<Vec<u8>>` → base64 字符串（或 `null`）。
pub fn serialize<S: Serializer>(
    value: &Option<Vec<u8>>,
    serializer: S,
) -> Result<S::Ok, S::Error> {
    match value {
        None => serializer.serialize_none(),
        Some(bytes) => serializer.serialize_str(&STANDARD.encode(bytes)),
    }
}

/// 反序列化：base64 字符串（或 `null`）→ `Option<Vec<u8>>`。
///
/// 坏 base64 报 **serde 错误**而不是静默变成 `None`：
/// 「对端发来一段音频但解不开」必须让这一帧失败，否则大脑会拿
/// 空音频去调转写，得到一条与真实原因（编码错了）毫无关系的错误。
pub fn deserialize<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<Vec<u8>>, D::Error> {
    let raw = Option::<String>::deserialize(deserializer)?;
    match raw {
        None => Ok(None),
        Some(s) => STANDARD
            .decode(s.as_bytes())
            .map(Some)
            .map_err(|e| serde::de::Error::custom(format!("audio 字段 base64 解码失败: {e}"))),
    }
}

#[cfg(test)]
mod tests {
    use serde::{Deserialize, Serialize};

    /// 只为了测编解码而存在的小包裹体。
    #[derive(Debug, PartialEq, Serialize, Deserialize)]
    struct Wrap {
        #[serde(with = "super")]
        audio: Option<Vec<u8>>,
    }

    #[test]
    fn none_stays_null() {
        let w = Wrap { audio: None };
        let j = serde_json::to_string(&w).unwrap();
        assert_eq!(j, r#"{"audio":null}"#);
        assert_eq!(serde_json::from_str::<Wrap>(&j).unwrap(), w);
    }

    #[test]
    fn bytes_become_base64_string() {
        // "RIFF" 的 base64 是 "UklGRg=="（与 Python 的 base64.b64encode 一致）。
        let w = Wrap {
            audio: Some(b"RIFF".to_vec()),
        };
        let j = serde_json::to_string(&w).unwrap();
        assert_eq!(j, r#"{"audio":"UklGRg=="}"#);
        assert_eq!(serde_json::from_str::<Wrap>(&j).unwrap(), w);
    }

    #[test]
    fn empty_vec_roundtrips_as_empty_string() {
        // 空 Vec 与 None 必须可区分：前者是「传了坏附件」，后者是「没传」。
        let w = Wrap {
            audio: Some(Vec::new()),
        };
        let j = serde_json::to_string(&w).unwrap();
        assert_eq!(j, r#"{"audio":""}"#);
        assert_eq!(
            serde_json::from_str::<Wrap>(&j).unwrap(),
            Wrap {
                audio: Some(Vec::new())
            }
        );
    }

    #[test]
    fn bad_base64_is_an_error_not_none() {
        let err = serde_json::from_str::<Wrap>(r#"{"audio":"!!!not-base64!!!"}"#).unwrap_err();
        assert!(
            err.to_string().contains("base64"),
            "错误里要提到 base64：{err}"
        );
    }

    #[test]
    fn binary_payload_survives() {
        // 全 0..=255 一段，确保没有「按字符串截断」的问题。
        let data: Vec<u8> = (0u8..=255).collect();
        let w = Wrap {
            audio: Some(data.clone()),
        };
        let j = serde_json::to_string(&w).unwrap();
        assert_eq!(serde_json::from_str::<Wrap>(&j).unwrap().audio, Some(data));
    }
}

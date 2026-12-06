//! 链接请求：把「让 A 能用 B」的意图交给决策部判断并落地。
//!
//! # 这是什么
//!
//! 前端连线图上，用户可以用加号把两个块连起来。那个动作产生一个**意图**：
//! 「让 `from` 能调用 `to`」。本模块负责把这个意图变成决策部能理解的任务，
//! 拿回判断结果，并在需要时真正落地（写配置 / 注册后端）。
//!
//! # 为什么要过决策部而不是直接改配置
//!
//! 「把文件搜索接进来」不是一个字段赋值。它至少要回答三个问题：
//!
//! 1. 这两个东西**能不能**接（协议对不对、沙箱允不允许）
//! 2. 接进来**要改哪里**（`[exec.mcp_servers]`？`[brain.plugins]`？）
//! 3. 改完**影响是什么**（会不会让执行面变大、要不要重启）
//!
//! 这三个问题只有 LLM 能答。硬编码「MCP 类型就往 mcp_servers 里塞一条」
//! 会在第二种情况崩掉（比如用户想接的是一个纯 HTTP 工具）。
//!
//! # 为什么先本地判一遍
//!
//! 有一类情况不需要问 LLM：自己连自己、重复连接、目标块不存在。
//! 这些用规则一秒能判，走一趟 LLM 是浪费钱和时间，而且**会失败得莫名其妙**
//! （LLM 可能答「这两个可以打通」）。
//!
//! 所以顺序是：**本地规则 → 需要才问 LLM**。

use std::sync::Arc;

use serde::{Deserialize, Serialize};

use crate::server_mode::Deps;

/// 用户新建的工具块（与前端 `linkTypes.ts` 的 `ToolBlock` 逐字对应）。
///
/// # 为什么后端也要有这个结构
///
/// 前端画布上的块是**前端的**状态，后端不知道它存在。当用户把一个块连线到
/// 决策部时，请求里必须带上这个块的完整描述 —— 否则决策部只看到一个
/// `blk-3` 这样的 id，没法判断「这是个什么东西、能不能接」。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolBlock {
    /// 前端给的 id，如 `blk-3`。
    pub id: String,
    pub title: String,
    #[serde(default)]
    pub subtitle: String,
    /// `mcp` / `script` / `http` / `unknown`。
    pub kind: String,
    /// 命令或地址。空串表示「只知道要这么个东西，怎么接交给决策部」。
    #[serde(default)]
    pub target: String,
}

impl ToolBlock {
    /// 校验前端传来的块描述。
    ///
    /// 只做「能不能拿去问 LLM」的最低限度检查 —— 不校验 target 的语法，
    /// 因为 `kind = unknown` 时它本来就是空的，而语法对不对是决策部要判断的。
    pub fn validate(&self) -> Result<(), String> {
        if self.id.trim().is_empty() {
            return Err("块 id 不能为空".into());
        }
        if self.title.trim().is_empty() {
            return Err("块名不能为空 —— 决策部靠它理解这是什么能力".into());
        }
        const KNOWN: [&str; 4] = ["mcp", "script", "http", "unknown"];
        if !KNOWN.contains(&self.kind.as_str()) {
            return Err(format!(
                "块类型 {:?} 不认识；只接受 {}",
                self.kind,
                KNOWN.join(" / ")
            ));
        }
        Ok(())
    }

    /// 渲染成提示词里的一段，让 LLM 知道这是什么。
    pub fn describe(&self) -> String {
        let kind_label = match self.kind.as_str() {
            "mcp" => "MCP 服务",
            "script" => "本地脚本",
            "http" => "HTTP 接口",
            _ => "类型未知",
        };
        let mut s = format!("「{}」（{}", self.title, kind_label);
        if !self.subtitle.trim().is_empty() {
            s.push_str(&format!("，{}", self.subtitle.trim()));
        }
        s.push('）');
        if !self.target.trim().is_empty() {
            s.push_str(&format!("，目标：`{}`", self.target.trim()));
        } else {
            s.push_str("，未指定目标（请按类型推荐一个接法）");
        }
        s
    }
}

/// 请求体：`POST /v1/link`。
#[derive(Debug, Clone, Deserialize)]
pub struct LinkRequestBody {
    /// 源块 id（层节点用 `adapter` / `brain` / `exec`）。
    pub from: String,
    /// 目标块 id。
    pub to: String,
    /// 用户补充的说明。会原样进提示词。
    #[serde(default)]
    pub note: String,
    /// 参与本次连接的全部工具块（前端把画布上的块一起带上来）。
    ///
    /// # 为什么整批发而不是只发两端
    ///
    /// 决策部判断「能不能接」时可能需要看别的块（比如「这个 MCP 服务已经被
    /// 另一个块用过了，端口会冲突」）。只发两端等于让它猜。
    #[serde(default)]
    pub blocks: Vec<ToolBlock>,
}

/// 响应体。
#[derive(Debug, Clone, Serialize)]
pub struct LinkResponseBody {
    pub ok: bool,
    /// `ok` / `failed`。与前端 `LinkStatus` 对应（不含 `draft` / `pending`）。
    pub status: &'static str,
    /// 成功时的说明，失败时的原因。前端原样显示。
    pub detail: String,
    /// 这次判断走了哪条路：`rule`（本地就拒了）/ `llm`（问了决策部）。
    ///
    /// # 为什么要暴露它
    ///
    /// 用户看到「拒绝」时会想知道「是系统规则不让，还是模型判断不行」。
    /// 这两者的处理方式完全不同：前者改配置能解决，后者要换个接法。
    pub decided_by: &'static str,
    /// 如果这次判断产生了配置变更，这是变更摘要（字段 → 新值）。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub config_changes: Option<Vec<ConfigChange>>,
    /// 五道闸门的逐项结论。前端要显示「卡在哪一道」——
    /// 只说「不通过」而不说是哪道闸门拦的，用户不知道该改什么。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub gates: Option<Vec<crate::link_gates::GateResult>>,
    /// 过了全部闸门、等用户点确认的变更。
    ///
    /// # 为什么叫 pending 而不是 applied
    ///
    /// 这些**还没写进配置文件**。闸门能挡住明显错的方案，
    /// 挡不住「看起来对但用户不想要」—— 那只有用户自己知道。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pending_changes: Option<Vec<crate::link_gates::PendingChange>>,
}

#[derive(Debug, Clone, Serialize)]
pub struct ConfigChange {
    pub path: String,
    pub value: String,
}

/// 本地规则能直接判定的拒绝原因。
///
/// 抽成枚举而不是直接返回字符串：测试要能断言「拒绝原因是 Repeat」，
/// 而不是断言「字符串里含『已经连过』」—— 后者改一个字就挂。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RuleReject {
    /// 自己连自己。
    SelfLink,
    /// 同方向的连接已存在。
    Repeat,
    /// 引用了不存在的块。
    UnknownBlock(String),
    /// 源与目标是同一个底层目标（比如两个块都指向同一个 MCP 命令）。
    SameTarget,
}

impl RuleReject {
    pub fn detail(&self) -> String {
        match self {
            RuleReject::SelfLink => "不能把一个东西连到它自己 —— 它本来就能自己用".into(),
            RuleReject::Repeat => "这两个已经连过了。要改行为请删掉旧连接再连一次".into(),
            RuleReject::UnknownBlock(id) => {
                format!("找不到块 `{id}`：它可能已经被删掉了，请刷新页面重试")
            }
            RuleReject::SameTarget => {
                "这两个块指向同一个目标，连起来不会产生新的能力".into()
            }
        }
    }
}

/// 本地规则判定。返回 `Some(拒绝原因)` 表示不用问 LLM。
///
/// # 为什么这里需要 `existing` 而不是只判断两端
///
/// 「重复连接」是一个**历史**判断，必须知道已经连过什么。
/// 前端也可以判，但前端的判定不可信 —— 用户可能开了两个标签页。
/// 所以服务端再判一次。
pub fn rule_check(
    body: &LinkRequestBody,
    existing: &[(String, String)],
) -> Option<RuleReject> {
    if body.from == body.to {
        return Some(RuleReject::SelfLink);
    }

    // 两端都必须在场：层节点是固定的三个 id，工具块必须在 blocks 里。
    let find = |id: &str| -> Option<&ToolBlock> { body.blocks.iter().find(|b| b.id == id) };
    let is_core = |id: &str| -> bool { matches!(id, "adapter" | "brain" | "exec") };

    if !is_core(&body.from) && find(&body.from).is_none() {
        return Some(RuleReject::UnknownBlock(body.from.clone()));
    }
    if !is_core(&body.to) && find(&body.to).is_none() {
        return Some(RuleReject::UnknownBlock(body.to.clone()));
    }

    // 同方向已存在。
    if existing
        .iter()
        .any(|(f, t)| f == &body.from && t == &body.to)
    {
        return Some(RuleReject::Repeat);
    }

    // 两端都写了非空 target 且完全相同 → 指向同一个东西。
    if let (Some(a), Some(b)) = (find(&body.from), find(&body.to)) {
        let (ta, tb) = (a.target.trim(), b.target.trim());
        if !ta.is_empty() && ta == tb {
            return Some(RuleReject::SameTarget);
        }
    }

    None
}

/// 构造给决策部的提示词。
///
/// # 为什么要求它回 JSON
///
/// 三个字段（能否 / 原因 / 要改什么）必须结构化才能驱动后续动作。
/// 让模型回自由文本，再拿正则去抠，是最容易在措辞变化时崩的做法。
pub fn build_prompt(body: &LinkRequestBody) -> String {
    let find = |id: &str| -> String {
        match id {
            "adapter" => "「适配器」层（消息平台接入）".into(),
            "brain" => "「决策部」层（LLM / 记忆 / 人格 / 团队）".into(),
            "exec" => "「执行部」层（沙箱 / 子进程 / MCP）".into(),
            other => body
                .blocks
                .iter()
                .find(|b| b.id == other)
                .map(|b| b.describe())
                .unwrap_or_else(|| format!("块 `{other}`（前端没带上描述）")),
        }
    };

    let mut p = String::from(
        "用户在 Jarvis 的连线图上发起了一次连接请求。请判断能不能打通，以及怎么接。\n\n",
    );
    p.push_str(&format!("- 发起方（from）：{}\n", find(&body.from)));
    p.push_str(&format!("- 目标方（to）：{}\n", find(&body.to)));
    p.push_str("\n含义：希望「发起方」能够使用「目标方」提供的能力。\n");

    if !body.note.trim().is_empty() {
        p.push_str(&format!(
            "\n用户的补充说明（会原样作为需求）：\n{}\n",
            body.note.trim()
        ));
    }

    if body.blocks.len() > 1 {
        p.push_str("\n画布上全部工具块（用于判断冲突）：\n");
        for b in &body.blocks {
            p.push_str(&format!("- {}\n", b.describe()));
        }
    }

    p.push_str(
        r#"
请只回一个 JSON 对象，不要任何解释文字，格式：
{"ok": true|false, "reason": "一句话说明", "changes": [{"path": "配置点路径", "value": "新值"}]}

判断标准：
- 协议能对上、沙箱允许、目标存在 → ok = true
- 缺目标、协议不兼容、需要用户先做别的事 → ok = false，reason 要说清缺什么
- changes 只在确定要改配置时填；不确定就留空数组
"#,
    );
    p
}

/// 决策部对一次连接请求的判断。
#[derive(Debug, Clone, Deserialize)]
pub struct Verdict {
    pub ok: bool,
    #[serde(default)]
    pub reason: String,
    #[serde(default)]
    pub changes: Vec<RawChange>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct RawChange {
    pub path: String,
    #[serde(default)]
    pub value: String,
}

/// 系统提示词：告诉模型它在做什么。
///
/// # 为什么单独写而不是复用对话的人格提示词
///
/// 人格提示词是「你是一个助手，跟用户聊天」。这里是「你是一个接入顾问，
/// 判断两个组件能不能打通」—— 两种角色的输出约束不同（后者必须回 JSON）。
/// 混用会让人格设定干扰结构化输出。
const SYSTEM_PROMPT: &str = "你是 Jarvis 的接入顾问。\n\
你的任务是判断两个组件能不能打通、怎么接。\n\
只输出 JSON，不要任何解释文字。";

/// 处理一次连接请求。
///
/// 五道闸门串联（见 [`crate::link_gates`] 的模块文档）：
///
/// 1. **块校验** — 前端传来的块描述本身能不能用
/// 2. **本地规则** — 自连 / 重复 / 块不存在 / 同一目标
/// 3. **模型判断** — 技术上能不能打通、要改什么
/// 4. **字段校验** — 建议的每个 path 在白名单里吗、类型对吗
/// 5. **风险评估** — 是否涉及危险字段
/// 6. **独立复核** — 另一次 LLM 调用挑错
///
/// 前两道不过时不问模型（省钱且模型可能答错）；前五道有任何一道不过时
/// 不跑复核（复核一个已知错的方案没意义）。
///
/// # 为什么拿 `Deps` 而不是 `BrainHandle`
///
/// 这里要的是「问 LLM 一句话」，不是「处理一轮对话」。
/// `BrainHandle::chat` 走的是完整的意图判断流程 —— 实测会得到
/// 「模型判定无需执行，但没有给出 direct_reply」这种错误。
/// `Deps.orch.ask_raw` 才是纯问答。
pub async fn handle_link(
    deps: Arc<Deps>,
    body: LinkRequestBody,
    existing: Vec<(String, String)>,
) -> LinkResponseBody {
    use crate::link_gates as g;

    // ---- 闸门 1：块描述 ----
    for b in &body.blocks {
        if let Err(e) = b.validate() {
            return fail_with_gates(
                e,
                "rule",
                vec![g::GateResult {
                    gate: "块校验",
                    pass: false,
                    detail: "块描述本身不合法，未进入后续判断".into(),
                    by: "rule",
                }],
            );
        }
    }

    // ---- 闸门 2：本地规则 ----
    let reject = rule_check(&body, &existing);
    let gate_rules = g::gate_rules(reject.as_ref());
    if let Some(r) = reject {
        return fail_with_gates(r.detail(), "rule", vec![gate_rules]);
    }

    // ---- 闸门 3：模型判断 ----
    let prompt = build_prompt(&body);
    let reply = match deps.orch.ask_raw(Some(SYSTEM_PROMPT), &prompt).await {
        Ok(r) => r,
        Err(e) => {
            return fail_with_gates(
                format!("决策部没有响应：{e}"),
                "llm",
                vec![gate_rules, g::gate_model(false, &format!("调用失败：{e}"))],
            );
        }
    };

    let verdict = match parse_verdict(&reply) {
        Ok(v) => v,
        Err(e) => {
            return fail_with_gates(
                format!("决策部回了无法解析的内容（{e}）。它说的原文是：\n{}", reply.trim()),
                "llm",
                vec![gate_rules, g::gate_model(false, &format!("回复无法解析：{e}"))],
            );
        }
    };

    // 把模型给的 changes 转成 (path, value) 供闸门检查。
    let raw_changes: Vec<(String, serde_json::Value)> = verdict
        .changes
        .iter()
        .map(|c| (c.path.clone(), serde_json::json!(c.value)))
        .collect();

    // ---- 闸门 4-6：字段 / 风险 / 复核 ----
    let from_label = label_of(&body, &body.from);
    let to_label = label_of(&body, &body.to);
    let report = g::run_downstream_gates(
        deps.clone(),
        &from_label,
        &to_label,
        verdict.ok,
        &verdict.reason,
        &reply,
        &raw_changes,
    )
    .await;

    // 闸门 1（规则）已经过了，补在最前面。
    let mut gates = vec![gate_rules];
    gates.extend(report.gates.iter().cloned());

    let ok = report.all_passed;

    // detail 的组织：通过时说模型的话；不通过时说「卡在哪道闸门 + 原因」。
    let detail = if ok {
        if verdict.reason.trim().is_empty() {
            "可以打通".into()
        } else {
            verdict.reason.clone()
        }
    } else if let Some(f) = report.first_failure() {
        format!("卡在「{}」：{}", f.gate, f.detail)
    } else if !verdict.ok {
        // 模型说不行，但闸门都过了 —— 这种情况是「模型否决」，
        // 闸门只是没提出反对意见。
        if verdict.reason.trim().is_empty() {
            "决策部认为不行，但没给原因".into()
        } else {
            verdict.reason.clone()
        }
    } else {
        "未通过".into()
    };

    LinkResponseBody {
        ok,
        status: if ok { "ok" } else { "failed" },
        detail,
        decided_by: if gates.iter().any(|x| x.by == "llm") { "llm" } else { "rule" },
        config_changes: if raw_changes.is_empty() {
            None
        } else {
            Some(
                raw_changes
                    .iter()
                    .map(|(p, v)| ConfigChange {
                        path: p.clone(),
                        value: match v {
                            serde_json::Value::String(s) => s.clone(),
                            other => other.to_string(),
                        },
                    })
                    .collect(),
            )
        },
        gates: Some(gates),
        pending_changes: if report.pending.is_empty() {
            None
        } else {
            Some(report.pending)
        },
    }
}

/// 早退时的统一响应（带一道失败的闸门）。
fn fail_with_gates(
    detail: String,
    by: &'static str,
    gates: Vec<crate::link_gates::GateResult>,
) -> LinkResponseBody {
    LinkResponseBody {
        ok: false,
        status: "failed",
        detail,
        decided_by: by,
        config_changes: None,
        gates: Some(gates),
        pending_changes: None,
    }
}

/// 块 id 的显示名，给复核提示词用。
fn label_of(body: &LinkRequestBody, id: &str) -> String {
    match id {
        "adapter" => "适配器层".into(),
        "brain" => "决策部层".into(),
        "exec" => "执行部层".into(),
        other => body
            .blocks
            .iter()
            .find(|b| b.id == other)
            .map(|b| b.title.clone())
            .unwrap_or_else(|| other.to_string()),
    }
}

/// 从模型回复里抠出 JSON。
///
/// # 为什么要容忍外层杂质
///
/// 模型经常在 JSON 外面包一层 ```json 围栏，或者前面写一句「好的，我的判断是：」。
/// 直接 `serde_json::from_str` 会失败，而那种失败对用户毫无意义 ——
/// 他看到的是「解析失败」而不是决策部的真实判断。
///
/// 所以这里按顺序试：整段 → 去掉代码围栏 → 找第一个平衡的 `{...}`。
pub fn parse_verdict(raw: &str) -> Result<Verdict, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("回复是空的".into());
    }

    // 1) 整段就是 JSON。
    if let Ok(v) = serde_json::from_str::<Verdict>(trimmed) {
        return Ok(v);
    }

    // 2) 去掉 ``` 围栏。
    if let Some(stripped) = strip_code_fence(trimmed) {
        if let Ok(v) = serde_json::from_str::<Verdict>(&stripped) {
            return Ok(v);
        }
    }

    // 3) 找第一个平衡的 JSON 对象。
    if let Some(obj) = find_balanced_object(trimmed) {
        if let Ok(v) = serde_json::from_str::<Verdict>(&obj) {
            return Ok(v);
        }
    }

    Err("回复里找不到形如 {\"ok\": ...} 的 JSON".into())
}

/// 供 `link_gates` 复用（去围栏）。
pub(crate) fn strip_code_fence_pub(s: &str) -> Option<String> {
    strip_code_fence(s)
}

/// 供 `link_gates` 复用（找平衡括号）。
pub(crate) fn find_balanced_object_pub(s: &str) -> Option<String> {
    find_balanced_object(s)
}

/// 去掉 markdown 代码围栏。
fn strip_code_fence(s: &str) -> Option<String> {
    let start = s.find("```")?;
    let rest = &s[start + 3..];
    // 跳掉语言标记那一行。
    let body_start = rest.find('\n').map(|i| i + 1).unwrap_or(0);
    let body = &rest[body_start..];
    let end = body.find("```")?;
    Some(body[..end].trim().to_string())
}

/// 找第一个括号平衡的 `{...}`。
///
/// 手写而不是用正则：JSON 里可以有嵌套对象与字符串里的花括号，
/// 正则数不清嵌套深度。这里顺便跳过字符串字面量里的括号与转义。
fn find_balanced_object(s: &str) -> Option<String> {
    let bytes = s.as_bytes();
    let start = s.find('{')?;
    let mut depth = 0usize;
    let mut in_str = false;
    let mut escaped = false;

    for i in start..bytes.len() {
        let c = bytes[i];
        if in_str {
            if escaped {
                escaped = false;
            } else if c == b'\\' {
                escaped = true;
            } else if c == b'"' {
                in_str = false;
            }
            continue;
        }
        match c {
            b'"' => in_str = true,
            b'{' => depth += 1,
            b'}' => {
                depth -= 1;
                if depth == 0 {
                    return Some(s[start..=i].to_string());
                }
            }
            _ => {}
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    fn blk(id: &str, title: &str, kind: &str, target: &str) -> ToolBlock {
        ToolBlock {
            id: id.into(),
            title: title.into(),
            subtitle: String::new(),
            kind: kind.into(),
            target: target.into(),
        }
    }

    fn body(from: &str, to: &str, blocks: Vec<ToolBlock>) -> LinkRequestBody {
        LinkRequestBody {
            from: from.into(),
            to: to.into(),
            note: String::new(),
            blocks,
        }
    }

    #[test]
    fn block_rejects_empty_id() {
        let b = blk("", "x", "mcp", "");
        assert!(b.validate().unwrap_err().contains("id"));
    }

    #[test]
    fn block_rejects_empty_title() {
        let b = blk("b1", "  ", "mcp", "");
        assert!(b.validate().unwrap_err().contains("块名"));
    }

    #[test]
    fn block_rejects_unknown_kind_and_lists_choices() {
        let b = blk("b1", "x", "grpc", "");
        let e = b.validate().unwrap_err();
        assert!(e.contains("grpc"));
        for k in ["mcp", "script", "http", "unknown"] {
            assert!(e.contains(k), "报错应列出 {k}: {e}");
        }
    }

    #[test]
    fn block_describe_includes_what_llm_needs() {
        let b = blk("b1", "文件搜索", "mcp", "npx server-fs /tmp");
        let d = b.describe();
        assert!(d.contains("文件搜索"));
        assert!(d.contains("MCP 服务"));
        assert!(d.contains("npx server-fs /tmp"));
    }

    #[test]
    fn block_describe_says_when_target_missing() {
        let b = blk("b1", "神秘工具", "unknown", "");
        assert!(b.describe().contains("未指定目标"));
    }

    #[test]
    fn rule_self_link() {
        let b = body("adapter", "adapter", vec![]);
        assert_eq!(rule_check(&b, &[]), Some(RuleReject::SelfLink));
    }

    #[test]
    fn rule_repeat_same_direction() {
        let b = body("brain", "exec", vec![]);
        let existing = vec![("brain".to_string(), "exec".to_string())];
        assert_eq!(rule_check(&b, &existing), Some(RuleReject::Repeat));
    }

    #[test]
    fn rule_reverse_direction_is_not_repeat() {
        // 反向是另一个方向的调用，不算重复。
        let b = body("exec", "brain", vec![]);
        let existing = vec![("brain".to_string(), "exec".to_string())];
        assert_eq!(rule_check(&b, &existing), None);
    }

    #[test]
    fn rule_unknown_block() {
        let b = body("blk-9", "brain", vec![]);
        assert!(matches!(
            rule_check(&b, &[]),
            Some(RuleReject::UnknownBlock(_))
        ));
    }

    #[test]
    fn rule_unknown_to_block() {
        let b = body("brain", "blk-9", vec![]);
        assert!(matches!(
            rule_check(&b, &[]),
            Some(RuleReject::UnknownBlock(_))
        ));
    }

    #[test]
    fn rule_same_target() {
        let blocks = vec![
            blk("a", "A", "mcp", "npx fs /tmp"),
            blk("b", "B", "mcp", "npx fs /tmp"),
        ];
        let b = body("a", "b", blocks);
        assert_eq!(rule_check(&b, &[]), Some(RuleReject::SameTarget));
    }

    #[test]
    fn rule_empty_targets_do_not_count_as_same() {
        // 两个都没写目标 ≠ 指向同一个东西。
        let blocks = vec![blk("a", "A", "unknown", ""), blk("b", "B", "unknown", "")];
        let b = body("a", "b", blocks);
        assert_eq!(rule_check(&b, &[]), None);
    }

    #[test]
    fn rule_allows_valid_link_between_core_and_block() {
        let blocks = vec![blk("b1", "文件搜索", "mcp", "npx fs /tmp")];
        let b = body("brain", "b1", blocks);
        assert_eq!(rule_check(&b, &[]), None);
    }

    #[test]
    fn reject_messages_are_actionable() {
        // 每条拒绝都要说清「怎么办」，不能只说「不行」。
        assert!(RuleReject::Repeat.detail().contains("删掉旧连接"));
        assert!(RuleReject::UnknownBlock("x".into())
            .detail()
            .contains("刷新"));
        assert!(RuleReject::SameTarget.detail().contains("不会产生新的能力"));
    }

    #[test]
    fn prompt_names_both_ends_and_note() {
        let blocks = vec![blk("b1", "文件搜索", "mcp", "npx fs /tmp")];
        let mut b = body("brain", "b1", blocks);
        b.note = "只在需要读文件时调用".into();
        let p = build_prompt(&b);
        assert!(p.contains("决策部"));
        assert!(p.contains("文件搜索"));
        assert!(p.contains("只在需要读文件时调用"));
        assert!(p.contains("JSON"));
    }

    #[test]
    fn prompt_lists_all_blocks_for_conflict_check() {
        let blocks = vec![
            blk("b1", "文件搜索", "mcp", "npx fs /tmp"),
            blk("b2", "网页抓取", "http", "https://api.example.com"),
        ];
        let p = build_prompt(&body("brain", "b1", blocks));
        assert!(p.contains("文件搜索"));
        assert!(p.contains("网页抓取"));
        assert!(p.contains("冲突"));
    }

    #[test]
    fn parse_plain_json() {
        let v = parse_verdict(r#"{"ok":true,"reason":"可以","changes":[]}"#).unwrap();
        assert!(v.ok);
        assert_eq!(v.reason, "可以");
    }

    #[test]
    fn parse_json_in_code_fence() {
        let raw = "好的，我的判断是：\n```json\n{\"ok\":false,\"reason\":\"缺目标\"}\n```\n";
        let v = parse_verdict(raw).unwrap();
        assert!(!v.ok);
        assert_eq!(v.reason, "缺目标");
    }

    #[test]
    fn parse_json_with_prose_around() {
        let raw = r#"我认为可以。{"ok":true,"reason":"协议能对上","changes":[]} 就这样。"#;
        let v = parse_verdict(raw).unwrap();
        assert!(v.ok);
    }

    #[test]
    fn parse_json_with_nested_changes() {
        let raw = r#"{"ok":true,"reason":"要加一条 MCP 服务","changes":[{"path":"exec.mcp_servers","value":"[]"}]}"#;
        let v = parse_verdict(raw).unwrap();
        assert_eq!(v.changes.len(), 1);
        assert_eq!(v.changes[0].path, "exec.mcp_servers");
    }

    #[test]
    fn parse_json_with_braces_inside_strings() {
        // 字符串里带花括号不能破坏括号计数。
        let raw = r#"{"ok":true,"reason":"值里有个 } 花括号","changes":[]}"#;
        let v = parse_verdict(raw).unwrap();
        assert!(v.reason.contains('}'));
    }

    #[test]
    fn parse_json_with_escaped_quote_in_string() {
        let raw = r#"{"ok":true,"reason":"他说 \"可以\"","changes":[]}"#;
        let v = parse_verdict(raw).unwrap();
        assert_eq!(v.reason, "他说 \"可以\"");
    }

    #[test]
    fn parse_empty_is_error() {
        assert!(parse_verdict("   ").is_err());
    }

    #[test]
    fn parse_prose_without_json_is_error() {
        let e = parse_verdict("我觉得可以打通").unwrap_err();
        assert!(e.contains("JSON"), "报错要说清期望什么: {e}");
    }

    #[test]
    fn parse_json_missing_ok_field_is_error() {
        // ok 是必需的 —— 没有它无法判断结论。
        assert!(parse_verdict(r#"{"reason":"x"}"#).is_err());
    }

    #[test]
    fn parse_missing_reason_defaults_to_empty() {
        let v = parse_verdict(r#"{"ok":true}"#).unwrap();
        assert!(v.ok);
        assert!(v.reason.is_empty());
    }

    #[test]
    fn strip_fence_handles_language_tag() {
        assert_eq!(
            strip_code_fence("```json\n{\"a\":1}\n```").unwrap(),
            "{\"a\":1}"
        );
    }

    #[test]
    fn strip_fence_handles_no_language_tag() {
        assert_eq!(strip_code_fence("```\n{\"a\":1}\n```").unwrap(), "{\"a\":1}");
    }
}

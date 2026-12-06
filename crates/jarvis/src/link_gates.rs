//! 落地前的多重闸门。
//!
//! # 为什么一道 LLM 判断不够
//!
//! 原来「能不能打通」由一次 LLM 调用决定，然后就打算直接写配置。
//! 这有几个真实风险：
//!
//! 1. **模型会编字段**。它可能回 `exec.mcp_servers[0].command` 这种路径，
//!    而配置白名单里根本没有带下标的路径。写下去要么被拒，要么造出一个
//!    谁也读不懂的键。
//! 2. **模型会编值**。它可能回一个 `command` 是 `"<你的命令>"` 这样的占位符，
//!    或者 `args` 是字符串而不是数组。
//! 3. **改配置有副作用**。`llm.api_key` 改成空串会让服务立刻不可用；
//!    `server.bind` 改错会让下次启动连不上。
//! 4. **模型只看到「能不能接」**，没看到「改了会不会炸」。
//!
//! 所以这里把「落地」拆成五道**独立**的闸门，每道都可以否决：
//!
//! | 闸门 | 问什么 | 谁判 |
//! |------|--------|------|
//! | 1 规则 | 两端存不存在 / 是否重复 / 是否自连 | 纯代码 |
//! | 2 模型 | 技术上能不能打通、要改什么 | LLM |
//! | 3 字段 | 建议的每个 path 都在白名单里吗、值类型对吗 | 纯代码 |
//! | 4 风险 | 改了会不会降低安全性 / 让服务起不来 | 纯代码（危险清单） |
//! | 5 复核 | 把前三道的结论交给**另一个** LLM 调用，让它挑错 | LLM |
//!
//! # 为什么第 5 道要用另一次 LLM 调用而不是同一次
//!
//! 同一次调用里让模型「先生成再自查」是无效的：它会坚持自己刚说的话。
//! 第二次调用必须给它**不同的角色**（审查者而不是建议者）和**不同的输入**
//! （前一次的完整输出，而不是原始需求），它才可能真的挑出问题。
//!
//! 这也让失败模式更好定位：第 2 道过了第 5 道没过，说明「方案本身合理
//! 但表述有问题」；两道都过说明可以落地。
//!
//! # 为什么默认不自动落地
//!
//! 五道闸门都过了也只写进**待确认队列**，要用户点一下才真写。
//! 理由：闸门能挡住「明显错的」，挡不住「看起来对但用户不想要」的
//! —— 那只有用户自己知道。

use std::sync::Arc;

use serde::{Deserialize, Serialize};

use crate::server_mode::Deps;

/// 一道闸门的判定结果。
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct GateResult {
    /// 这道闸门的名字（显示给用户）。
    pub gate: &'static str,
    /// 是否通过。
    pub pass: bool,
    /// 人话说明。通过也要写（说明它是怎么过的）。
    pub detail: String,
    /// 谁判的：`rule` / `llm`。
    pub by: &'static str,
}

impl GateResult {
    fn rule_pass(gate: &'static str, detail: impl Into<String>) -> Self {
        Self { gate, pass: true, detail: detail.into(), by: "rule" }
    }
    fn rule_fail(gate: &'static str, detail: impl Into<String>) -> Self {
        Self { gate, pass: false, detail: detail.into(), by: "rule" }
    }
    fn llm_pass(gate: &'static str, detail: impl Into<String>) -> Self {
        Self { gate, pass: true, detail: detail.into(), by: "llm" }
    }
    fn llm_fail(gate: &'static str, detail: impl Into<String>) -> Self {
        Self { gate, pass: false, detail: detail.into(), by: "llm" }
    }
}

/// 一条待落地的配置变更（已过闸门校验）。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PendingChange {
    /// 配置点路径。保证在白名单里。
    pub path: String,
    /// 值。已按字段类型归一。
    pub value: serde_json::Value,
    /// 这个字段是 hot 还是 restart —— 用户要知道改完要不要重启。
    pub reload: &'static str,
}

/// 五道闸门的完整结论。
#[derive(Debug, Clone, Serialize)]
pub struct GateReport {
    pub gates: Vec<GateResult>,
    /// 全部通过才为 true。
    pub all_passed: bool,
    /// 过了闸门、等用户确认的变更。
    pub pending: Vec<PendingChange>,
}

impl GateReport {
    /// 第一个没过的闸门（用于给用户一句「卡在哪」）。
    pub fn first_failure(&self) -> Option<&GateResult> {
        self.gates.iter().find(|g| !g.pass)
    }
    /// 是否全部通过。
    fn conclude(gates: Vec<GateResult>, pending: Vec<PendingChange>) -> Self {
        let all_passed = gates.iter().all(|g| g.pass);
        Self { gates, all_passed, pending: if all_passed { pending } else { Vec::new() } }
    }
}

// ---------------------------------------------------------------------------
// 闸门 3：字段校验
// ---------------------------------------------------------------------------

/// 危险字段清单：这些改了可能让服务不可用，必须额外确认。
///
/// # 为什么用「清单」而不是「全部禁止」
///
/// 禁止等于把功能废掉 —— 用户确实可能需要改 `server.bind`（换端口）。
/// 清单的作用是**分类**：改这些要显式确认，改别的不用。
///
/// 每条都写清「为什么危险」，因为提示语不能只是「这个字段很危险」，
/// 用户要知道危险在哪才能判断该不该改。
pub const RISKY_FIELDS: &[(&str, &str)] = &[
    ("llm.api_key", "改错会让所有对话立刻失败（鉴权不过）"),
    ("llm.base_url", "改错会让决策部连不上模型"),
    ("llm.model", "改成不存在的模型名会让对话全失败"),
    ("embedding.api_key", "改错会让语义检索退回关键词匹配"),
    ("embedding.model", "改错会让向量维度与已有索引不匹配"),
    ("memory.db_path", "改错会指向空库，历史记忆看起来全丢了"),
    ("memory.index_path", "改错会让语义检索失效"),
    ("persona.db_path", "改错会找不到人格，服务拒绝启动"),
    ("persona.default_persona_id", "改成人格里没有的 id 会让服务拒绝启动"),
    ("server.bind", "改错会让下次启动连不上"),
    ("exec.allowed_commands", "清空会让执行部变成不限制命令"),
    ("exec.endpoint", "改成远端等于把那台机器的 shell 交给决策部"),
    ("exec.listen", "绑 0.0.0.0 会让同网段任何人能连上来执行命令"),
];

/// 闸门 3 的结论：哪些路径合法、哪些非法、哪些危险。
pub struct FieldCheck {
    pub legal: Vec<String>,
    pub illegal: Vec<(String, String)>,
    pub risky: Vec<(String, &'static str)>,
}

/// 校验建议的变更路径与值。
///
/// 判据全部来自 `config_api::FIELDS`（唯一真相），不在这里另抄一份。
pub fn check_fields(changes: &[(String, serde_json::Value)]) -> FieldCheck {
    let mut legal = Vec::new();
    let mut illegal = Vec::new();
    let mut risky = Vec::new();

    for (path, value) in changes {
        match crate::config_api::lookup_field(path) {
            None => {
                // 模型最爱编的两种：带下标的路径、不存在的节。
                let hint = if path.contains('[') {
                    "（配置白名单里没有带下标的路径，数组要整份替换）"
                } else {
                    "（不在可改字段白名单里，见 GET /v1/config/schema）"
                };
                illegal.push((path.clone(), format!("未知字段 {path:?}{hint}")));
            }
            Some(spec) => {
                if !crate::config_api::value_matches(spec.ty, value) {
                    illegal.push((
                        path.clone(),
                        format!("{} 需要 {} 类型的值，给的是 {}", spec.label, spec.ty, type_name(value)),
                    ));
                    continue;
                }
                if let Some((_, why)) = RISKY_FIELDS.iter().find(|(p, _)| p == path) {
                    risky.push((path.clone(), *why));
                }
                legal.push(path.clone());
            }
        }
    }

    FieldCheck { legal, illegal, risky }
}

fn type_name(v: &serde_json::Value) -> &'static str {
    match v {
        serde_json::Value::Null => "null",
        serde_json::Value::Bool(_) => "bool",
        serde_json::Value::Number(_) => "number",
        serde_json::Value::String(_) => "string",
        serde_json::Value::Array(_) => "array",
        serde_json::Value::Object(_) => "object",
    }
}

/// 把模型的 `changes` 归一成 `PendingChange`。
pub fn normalize(changes: &[(String, serde_json::Value)]) -> Vec<PendingChange> {
    changes
        .iter()
        .filter_map(|(path, value)| {
            let spec = crate::config_api::lookup_field(path)?;
            Some(PendingChange {
                path: path.clone(),
                value: value.clone(),
                reload: match spec.kind {
                    crate::config_api::ReloadKind::Hot => "hot",
                    crate::config_api::ReloadKind::Restart => "restart",
                },
            })
        })
        .collect()
}

// ---------------------------------------------------------------------------
// 闸门 5：复核
// ---------------------------------------------------------------------------

/// 复核者的系统提示词。
///
/// # 为什么与建议者的提示词完全不同
///
/// 建议者的角色是「帮我设计方案」，复核者的角色是「**找出这个方案的错**」。
/// 用同一个提示词，模型会延续前一次的结论 —— 那等于没复核。
///
/// 这里明确要求它「倾向于挑错」，因为复核的价值在于拦住坏方案，
/// 而不是确认好方案。放过一个坏方案的代价远大于多问一次。
const REVIEWER_PROMPT: &str = "你是 Jarvis 的配置审查员。\
你的任务不是重新设计，而是**找出给定方案的错误**。\n\
默认假设方案有问题，只有确实找不到问题才放行。\n\
只输出 JSON，不要任何解释文字。";

/// 复核请求。
#[derive(Debug, Clone, Deserialize)]
pub struct ReviewVerdict {
    pub ok: bool,
    #[serde(default)]
    pub problems: Vec<String>,
}

/// 构造复核提示词。
pub fn build_review_prompt(
    from: &str,
    to: &str,
    proposal: &str,
    changes: &[(String, serde_json::Value)],
) -> String {
    let mut p = String::new();
    p.push_str("下面是另一个模型对一次接入请求给出的方案。请挑出其中的问题。\n\n");
    p.push_str(&format!("连接方向：{from} → {to}\n"));
    p.push_str(&format!("\n它的结论：\n{}\n", proposal.trim()));

    if changes.is_empty() {
        p.push_str("\n它没有给出任何配置变更。\n");
    } else {
        p.push_str("\n它建议的配置变更：\n");
        for (path, value) in changes {
            p.push_str(&format!("- {path} = {value}\n"));
        }
    }

    p.push_str(
        r#"
请检查：
1. 结论与变更是否矛盾（说「可以打通」却没给任何变更，或说「不行」却给了变更）
2. 变更的值是不是占位符或明显编造的（如 "<你的命令>"、"xxx"、"TODO"）
3. 变更是否会让服务起不来或让能力变弱（清空白名单、改坏端点、把 key 改成空）
4. 遗漏了什么必要的前置条件

只回 JSON：
{"ok": true|false, "problems": ["问题1", "问题2"]}
ok 为 false 时 problems 必须非空且每条都说清「哪里错、应该怎样」。
"#,
    );
    p
}

/// 解析复核结果。
pub fn parse_review(raw: &str) -> Result<ReviewVerdict, String> {
    // 复用主解析器的容错逻辑（去围栏、找平衡括号）。
    let obj = extract_json(raw)?;
    serde_json::from_str::<ReviewVerdict>(&obj).map_err(|e| format!("复核结果字段不对：{e}"))
}

/// 从任意文本里抠出第一个 JSON 对象。
fn extract_json(raw: &str) -> Result<String, String> {
    let t = raw.trim();
    if t.is_empty() {
        return Err("回复是空的".into());
    }
    if serde_json::from_str::<serde_json::Value>(t).is_ok() {
        return Ok(t.to_string());
    }
    if let Some(f) = super::link_api::strip_code_fence_pub(t) {
        if serde_json::from_str::<serde_json::Value>(&f).is_ok() {
            return Ok(f);
        }
    }
    if let Some(o) = super::link_api::find_balanced_object_pub(t) {
        return Ok(o);
    }
    Err("回复里找不到 JSON 对象".into())
}

// ---------------------------------------------------------------------------
// 五道闸门
// ---------------------------------------------------------------------------

/// 闸门 1：本地规则。由调用方传进来（它已经算过了）。
pub fn gate_rules(reject: Option<&crate::link_api::RuleReject>) -> GateResult {
    match reject {
        Some(r) => GateResult::rule_fail("规则", r.detail()),
        None => GateResult::rule_pass("规则", "两端存在、非自连、非重复连接"),
    }
}

/// 闸门 2：模型判断。
pub fn gate_model(ok: bool, reason: &str) -> GateResult {
    let detail = if reason.trim().is_empty() {
        if ok { "决策部认为可以打通".into() } else { "决策部认为不行，但没给原因".to_string() }
    } else {
        reason.to_string()
    };
    if ok { GateResult::llm_pass("技术方案", detail) } else { GateResult::llm_fail("技术方案", detail) }
}

/// 闸门 3：字段校验。
pub fn gate_fields(check: &FieldCheck) -> GateResult {
    if !check.illegal.is_empty() {
        let first = &check.illegal[0];
        let more = if check.illegal.len() > 1 {
            format!("（另有 {} 处同类问题）", check.illegal.len() - 1)
        } else {
            String::new()
        };
        return GateResult::rule_fail("字段校验", format!("{}{}", first.1, more));
    }
    if check.legal.is_empty() {
        return GateResult::rule_pass("字段校验", "本次不建议改配置（纯能力连接）");
    }
    GateResult::rule_pass("字段校验", format!("{} 个字段都在白名单内、类型正确", check.legal.len()))
}

/// 闸门 4：风险。危险字段不阻断，但要求确认。
pub fn gate_risk(check: &FieldCheck) -> GateResult {
    if check.risky.is_empty() {
        return GateResult::rule_pass("风险评估", "不涉及危险字段");
    }
    let list = check
        .risky
        .iter()
        .map(|(p, why)| format!("{p}（{why}）"))
        .collect::<Vec<_>>()
        .join("；");
    // 注意：这道「通过」但要求人工确认 —— 具体确认由前端展示。
    GateResult::rule_pass("风险评估", format!("涉及 {} 个危险字段，需你确认：{list}", check.risky.len()))
}

/// 闸门 5：复核。异步，要调 LLM。
pub async fn gate_review(
    deps: Arc<Deps>,
    from: &str,
    to: &str,
    proposal: &str,
    changes: &[(String, serde_json::Value)],
) -> GateResult {
    let prompt = build_review_prompt(from, to, proposal, changes);
    let reply = match deps.orch.ask_raw(Some(REVIEWER_PROMPT), &prompt).await {
        Ok(r) => r,
        Err(e) => {
            // 复核调用失败**不放行**。宁可让用户多点一次，
            // 也不要因为「审查员掉线」就把没审过的方案落地。
            return GateResult::llm_fail(
                "独立复核",
                format!("复核调用失败（{e}），按未通过处理"),
            );
        }
    };
    match parse_review(&reply) {
        Ok(v) => {
            if v.ok {
                GateResult::llm_pass("独立复核", "复核者没有发现问题")
            } else if v.problems.is_empty() {
                GateResult::llm_fail("独立复核", "复核者认为有问题，但没列出具体问题")
            } else {
                GateResult::llm_fail("独立复核", v.problems.join("；"))
            }
        }
        Err(e) => GateResult::llm_fail(
            "独立复核",
            format!("复核者回了无法解析的内容（{e}），按未通过处理"),
        ),
    }
}

/// 跑完除第 1、2 道之外的全部闸门。
///
/// # 为什么第 1、2 道要由调用方传进来
///
/// 第 1 道（规则）在第 2 道（LLM）之前就该判完 —— 不通过时不该花钱问模型。
/// 第 2 道的结果本身也是模型输出。把它们作为**输入**传进来，
/// 这个函数就只负责「已有一个方案，检查它能不能落地」这一件事。
pub async fn run_downstream_gates(
    deps: Arc<Deps>,
    from: &str,
    to: &str,
    model_ok: bool,
    model_reason: &str,
    proposal: &str,
    changes: &[(String, serde_json::Value)],
) -> GateReport {
    let check = check_fields(changes);

    let mut gates = vec![
        gate_model(model_ok, model_reason),
        gate_fields(&check),
        gate_risk(&check),
    ];

    // 前四道有任何一道没过，就不再问复核 —— 省一次调用，
    // 而且「复核一个已经知道错的方案」没有意义。
    if gates.iter().any(|g| !g.pass) {
        return GateReport::conclude(gates, Vec::new());
    }

    gates.push(gate_review(deps, from, to, proposal, changes).await);

    // 只有合法字段能进 pending（illegal 已经在闸门 3 拦掉了）。
    let legal_changes: Vec<(String, serde_json::Value)> = changes
        .iter()
        .filter(|(p, _)| check.legal.iter().any(|l| l == p))
        .cloned()
        .collect();
    let pending = normalize(&legal_changes);

    GateReport::conclude(gates, pending)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn v(s: &str) -> serde_json::Value {
        serde_json::json!(s)
    }

    #[test]
    fn gate_result_helpers_set_by() {
        assert_eq!(GateResult::rule_pass("a", "x").by, "rule");
        assert_eq!(GateResult::llm_fail("a", "x").by, "llm");
        assert!(!GateResult::rule_fail("a", "x").pass);
        assert!(GateResult::llm_pass("a", "x").pass);
    }

    #[test]
    fn first_failure_returns_earliest() {
        let r = GateReport {
            gates: vec![
                GateResult::rule_pass("1", "ok"),
                GateResult::llm_fail("2", "bad"),
                GateResult::rule_fail("3", "worse"),
            ],
            all_passed: false,
            pending: vec![],
        };
        assert_eq!(r.first_failure().unwrap().gate, "2");
    }

    #[test]
    fn first_failure_none_when_all_pass() {
        let r = GateReport {
            gates: vec![GateResult::rule_pass("1", "ok")],
            all_passed: true,
            pending: vec![],
        };
        assert!(r.first_failure().is_none());
    }

    #[test]
    fn conclude_clears_pending_on_failure() {
        // 有一道没过时，pending 必须清空 —— 否则前端可能拿着
        // 「有变更」去渲染，用户以为可以落地。
        let r = GateReport::conclude(
            vec![GateResult::rule_fail("x", "no")],
            vec![PendingChange {
                path: "llm.model".into(),
                value: v("m"),
                reload: "hot",
            }],
        );
        assert!(!r.all_passed);
        assert!(r.pending.is_empty(), "失败时不该留下待落地变更");
    }

    #[test]
    fn field_check_rejects_unknown_path() {
        let c = check_fields(&[("exec.mcp_servers[0].command".into(), v("npx"))]);
        assert_eq!(c.illegal.len(), 1);
        assert!(c.illegal[0].1.contains("下标"), "{}", c.illegal[0].1);
        assert!(c.legal.is_empty());
    }

    #[test]
    fn field_check_rejects_unknown_section() {
        let c = check_fields(&[("nope.field".into(), v("x"))]);
        assert_eq!(c.illegal.len(), 1);
        assert!(c.illegal[0].1.contains("白名单"), "{}", c.illegal[0].1);
    }

    #[test]
    fn field_check_rejects_wrong_type_with_type_names() {
        // llm.model 是 string，给整数要拒，且说清两边类型。
        let c = check_fields(&[("llm.model".into(), serde_json::json!(123))]);
        assert_eq!(c.illegal.len(), 1);
        let msg = &c.illegal[0].1;
        assert!(msg.contains("string"), "{msg}");
        assert!(msg.contains("number"), "{msg}");
    }

    #[test]
    fn field_check_accepts_valid_field() {
        let c = check_fields(&[("llm.model".into(), v("sensenova"))]);
        assert!(c.illegal.is_empty());
        assert_eq!(c.legal, vec!["llm.model"]);
    }

    #[test]
    fn field_check_marks_risky_fields_with_reason() {
        let c = check_fields(&[("llm.api_key".into(), v("sk-new"))]);
        assert!(c.illegal.is_empty());
        assert_eq!(c.risky.len(), 1);
        assert_eq!(c.risky[0].0, "llm.api_key");
        assert!(c.risky[0].1.contains("对话"), "危险说明要说清后果");
    }

    #[test]
    fn field_check_mixed_good_and_bad() {
        let c = check_fields(&[
            ("llm.model".into(), v("m")),
            ("bogus.path".into(), v("x")),
            ("exec.max_concurrent".into(), serde_json::json!(8)),
        ]);
        assert_eq!(c.legal.len(), 2);
        assert_eq!(c.illegal.len(), 1);
    }

    #[test]
    fn gate_fields_fails_on_illegal() {
        let c = check_fields(&[("bogus".into(), v("x"))]);
        let g = gate_fields(&c);
        assert!(!g.pass);
        assert_eq!(g.by, "rule");
    }

    #[test]
    fn gate_fields_says_when_no_changes_needed() {
        let c = check_fields(&[]);
        let g = gate_fields(&c);
        assert!(g.pass);
        assert!(g.detail.contains("不需要改配置") || g.detail.contains("不建议改配置"), "{}", g.detail);
    }

    #[test]
    fn gate_risk_passes_with_warning() {
        // 危险字段不阻断，只提示 —— 用户确实可能需要改 server.bind。
        let c = check_fields(&[("server.bind".into(), v("0.0.0.0:9999"))]);
        let g = gate_risk(&c);
        assert!(g.pass, "危险字段不该直接拦下");
        assert!(g.detail.contains("server.bind"));
        assert!(g.detail.contains("需你确认"));
    }

    #[test]
    fn gate_risk_passes_clean_when_no_risky() {
        let c = check_fields(&[("team.max_delegations".into(), serde_json::json!(5))]);
        let g = gate_risk(&c);
        assert!(g.pass);
        assert!(g.detail.contains("不涉及危险字段"));
    }

    #[test]
    fn gate_model_reports_missing_reason() {
        let g = gate_model(true, "");
        assert!(g.pass);
        assert!(g.detail.contains("可以打通"));

        let g2 = gate_model(false, "   ");
        assert!(!g2.pass);
        assert!(g2.detail.contains("没给原因"), "{}", g2.detail);
    }

    #[test]
    fn gate_rules_reflects_reject() {
        let g = gate_rules(Some(&crate::link_api::RuleReject::SelfLink));
        assert!(!g.pass);
        assert!(g.detail.contains("自己"));

        let g2 = gate_rules(None);
        assert!(g2.pass);
    }

    #[test]
    fn normalize_skips_unknown_and_marks_reload() {
        let p = normalize(&[
            ("llm.model".into(), v("m")),
            ("bogus".into(), v("x")),
            ("exec.max_concurrent".into(), serde_json::json!(2)),
        ]);
        assert_eq!(p.len(), 2, "未知路径要被丢掉");
        assert_eq!(p[0].reload, "hot", "llm.model 是 hot");
        assert_eq!(p[1].reload, "restart", "exec.max_concurrent 是 restart");
    }

    #[test]
    fn review_prompt_includes_proposal_and_changes() {
        let p = build_review_prompt(
            "brain",
            "文件搜索",
            "可以打通，要加一条 MCP 服务端",
            &[("exec.mcp_servers".into(), serde_json::json!([]))],
        );
        assert!(p.contains("brain"));
        assert!(p.contains("文件搜索"));
        assert!(p.contains("可以打通"));
        assert!(p.contains("exec.mcp_servers"));
        // 必须要求它挑错，而不是确认。
        assert!(p.contains("挑") || p.contains("问题"));
    }

    #[test]
    fn review_prompt_says_when_no_changes() {
        let p = build_review_prompt("a", "b", "就这样", &[]);
        assert!(p.contains("没有给出任何配置变更"));
    }

    #[test]
    fn parse_review_plain() {
        let v = parse_review(r#"{"ok":false,"problems":["值是占位符"]}"#).unwrap();
        assert!(!v.ok);
        assert_eq!(v.problems.len(), 1);
    }

    #[test]
    fn parse_review_in_fence() {
        let v = parse_review("```json\n{\"ok\":true}\n```").unwrap();
        assert!(v.ok);
        assert!(v.problems.is_empty());
    }

    #[test]
    fn parse_review_with_prose() {
        let v = parse_review(r#"我看了下。{"ok":true,"problems":[]} 没问题。"#).unwrap();
        assert!(v.ok);
    }

    #[test]
    fn parse_review_empty_is_error() {
        assert!(parse_review("  ").is_err());
    }

    #[test]
    fn parse_review_without_json_is_error() {
        assert!(parse_review("看起来没问题").is_err());
    }

    #[test]
    fn parse_review_missing_ok_is_error() {
        assert!(parse_review(r#"{"problems":[]}"#).is_err());
    }

    #[test]
    fn risky_list_has_reasons_for_every_entry() {
        // 每条危险字段都必须写清后果 —— 「危险」两个字对用户没用。
        for (path, why) in RISKY_FIELDS {
            assert!(!why.trim().is_empty(), "{path} 缺危险说明");
            assert!(
                why.chars().count() >= 6,
                "{path} 的说明太短，说不清后果：{why}"
            );
            // 必须真的在白名单里，否则这条清单是死的。
            assert!(
                crate::config_api::lookup_field(path).is_some(),
                "{path} 在危险清单里但不在白名单里"
            );
        }
    }
}

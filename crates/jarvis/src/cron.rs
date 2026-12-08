//! 定时任务：让 Jarvis 从「完全被动」变成「到点会动」。
//!
//! # 为什么需要这一层
//!
//! 改造前 `cron` 在代码里 0 处引用 —— 只有用户发消息，它才动一下。于是
//! 「每天早上帮我总结昨天的群聊」这种需求只能靠外面再挂一个 crond 去
//! `curl /v1/chat`。那样做的问题不是麻烦，而是**做不对**：
//!
//! * 谁去记「上次跑到哪」「下次什么时候」？crontab 不记，只能另存一份状态；
//! * 上一轮还在跑（LLM 最长 120 秒），下一轮又开始了 —— 两层堆叠；
//! * 任务失败了没人知道，crontab 只发一封本地邮件，而用户根本不看 `MAIL`。
//!
//! 所以调度必须进进程内：它需要知道「上一轮跑完没有」，也只有它知道
//! 一轮失败意味着什么。
//!
//! # 分层
//!
//! ```text
//!   [cron] 配置 ──► Scheduler ──► JobRunner ──► BrainHandle::chat
//!                      │                         （同一套决策部）
//!                     ├─ jobs: RwLock<HashMap>      任务表
//!                     ├─ running: Mutex<HashSet>    防重叠
//!                     └─ CronStore: JSON 文件       持久化
//! ```
//!
//! 调度器是**宿主层**的东西（它要 `BrainHandle`），所以放在 `jarvis` crate
//! 而不是 `jarvis-exec` —— 执行部只该知道「跑一条命令」，不该知道日历。
//!
//! # 时间必须可注入
//!
//! 「每天 9 点」要验证就得把表拨到明天。真等一天才能测的规则，最后一定
//! 没人测。所以时间走 [`crate::adapter_registry::Clock`]（与适配器过期
//! 判据共用同一个抽象），测试用 `ManualClock` 手动拨表，毫秒级跑完。

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock, RwLock};
use std::time::Duration;

use chrono::{DateTime, Datelike, Local, LocalResult, NaiveDate, Offset, TimeZone, Timelike, Utc};
use serde::{Deserialize, Serialize};
use tracing::{info, warn};

use crate::adapter_registry::Clock;

// ---------------------------------------------------------------------------
// 常量
// ---------------------------------------------------------------------------

/// 连续失败多少次自动禁用。
///
/// # 为什么要有这个
///
/// 一个写错的任务（比如指向已删除的会话）会每分钟失败一次，
/// 一天 1440 条错误日志。用户不会去看，但磁盘会满。
///
/// 5 次足够判断「这个任务真的坏了」，又不至于偶发网络抖动就禁用。
pub const AUTO_DISABLE_AFTER: u32 = 5;

/// 任务数上限。
///
/// # 为什么要设上限
///
/// 任务全部由模型或用户创建，没有天然的数量约束。一个「每隔 1 分钟」
/// 的任务本身无害，但 500 个就是每小时 3 万轮 LLM 调用 —— 那不是调度
/// 问题，是账单事故。64 个足以覆盖个人使用的全部真实场景。
pub const MAX_JOBS: usize = 64;

/// 默认 tick 间隔（秒）。
///
/// 最小粒度是分钟级，1 秒扫描一次足够准，开销可忽略（一次 HashMap 遍历
/// 加几次时间比较）。做成配置项是因为有人会把它改成 5 秒来省唤醒次数。
pub const DEFAULT_TICK_SECONDS: u64 = 1;

/// 单次执行的默认超时（秒）。
///
/// 比 LLM 请求超时（120s）宽 60 秒：一轮对话可能包含一次执行部调用
/// （最长 `[exec] timeout_seconds`）加一次汇总。180 秒足够，且不会让
/// 一个卡死的任务占着 `running` 十几分钟。
pub const DEFAULT_JOB_TIMEOUT_SECONDS: u64 = 180;

/// 存进 `last_result` 的最大字符数。
///
/// 200 字足够判断「它到底做成了没有」，又不会让 `cron.json` 变成一个
/// 越滚越大的对话记录文件。
const RESULT_PREVIEW_CHARS: usize = 200;

/// 持久化文件格式版本。
///
/// 存下来是为了将来改结构时能识别旧文件，而不是让新代码把旧文件
/// 当「损坏」静默清空。
const STORE_VERSION: u32 = 1;

// ---------------------------------------------------------------------------
// 星期
// ---------------------------------------------------------------------------

/// 星期几。
///
/// 自己定义一个而不是直接用 `chrono::Weekday`：这是**配置里写的词**，
/// 需要稳定的 serde 表示（`"mon"` 而不是 `"Mon"`），也要能接受多种写法。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Weekday {
    Mon,
    Tue,
    Wed,
    Thu,
    Fri,
    Sat,
    Sun,
}

impl Weekday {
    /// 从 `mon` / `monday` / `Mon` 这类写法解析。
    ///
    /// 只认前缀（前三个字母）+ 全名两种：`m` 这种一字母缩写歧义太大
    /// （Monday / 还有别的？），而写全名的人不会有歧义。
    fn parse(raw: &str) -> Option<Self> {
        let s = raw.trim().to_ascii_lowercase();
        Some(match s.as_str() {
            "mon" | "monday" => Weekday::Mon,
            "tue" | "tues" | "tuesday" => Weekday::Tue,
            "wed" | "wednesday" => Weekday::Wed,
            "thu" | "thur" | "thurs" | "thursday" => Weekday::Thu,
            "fri" | "friday" => Weekday::Fri,
            "sat" | "saturday" => Weekday::Sat,
            "sun" | "sunday" => Weekday::Sun,
            _ => return None,
        })
    }

    /// 规范写法。
    pub fn as_str(self) -> &'static str {
        match self {
            Weekday::Mon => "mon",
            Weekday::Tue => "tue",
            Weekday::Wed => "wed",
            Weekday::Thu => "thu",
            Weekday::Fri => "fri",
            Weekday::Sat => "sat",
            Weekday::Sun => "sun",
        }
    }

    /// 排序序号（周一到周日 = 0..6）。
    ///
    /// # 为什么不用 `as_str` 排序
    ///
    /// 字典序排出来是 `fri, mon, sat, sun, thu, tue, wed` —— 那既不是
    /// 星期的自然顺序，也和用户写下的 `mon,wed,fri` 对不上。回显一旦
    /// 变形，用户会怀疑「我写的它是不是没读懂」。
    fn order(self) -> u8 {
        match self {
            Weekday::Mon => 0,
            Weekday::Tue => 1,
            Weekday::Wed => 2,
            Weekday::Thu => 3,
            Weekday::Fri => 4,
            Weekday::Sat => 5,
            Weekday::Sun => 6,
        }
    }

    /// 转成 chrono 的星期，用于「今天是不是周三」这类判断。
    fn to_chrono(self) -> chrono::Weekday {
        match self {
            Weekday::Mon => chrono::Weekday::Mon,
            Weekday::Tue => chrono::Weekday::Tue,
            Weekday::Wed => chrono::Weekday::Wed,
            Weekday::Thu => chrono::Weekday::Thu,
            Weekday::Fri => chrono::Weekday::Fri,
            Weekday::Sat => chrono::Weekday::Sat,
            Weekday::Sun => chrono::Weekday::Sun,
        }
    }
}

// ---------------------------------------------------------------------------
// 表达式
// ---------------------------------------------------------------------------

/// 定时表达式。
///
/// # 为什么不用标准 cron 语法
///
/// `0 9 * * 1-5` 这种五段式对普通用户是不可读的 —— 他要查文档才知道
/// 「每周一到五早上九点」怎么写。
///
/// 而且标准 cron 有一个真实陷阱：**它不管上次跑没跑完**。
/// 一个需要 5 分钟的任务设成每分钟跑，会不断堆叠。
///
/// # 支持的四种写法
///
/// - `every:30m` / `every:2h` / `every:1d` —— 固定间隔（也接受 `45s`）
/// - `daily:09:00` —— 每天某个时刻（本地时区）
/// - `weekly:mon,wed,fri@09:00` —— 每周某几天
/// - `monthly:1@09:00` —— 每月某天
///
/// 前三种覆盖了绝大多数真实需求，而且**看字面就知道意思**。
///
/// # 为什么加了 `monthly` 却仍不加标准 cron
///
/// 「每月 1 号整理上个月的开销」是真实需求，而它**没法**用固定间隔近似：
/// `every:30d` 会逐月漂移（30 天后是 2 号、再 30 天后是 4 号），
/// 跑上一年就和日历脱节了。这一个缺口值得补。
///
/// 但补它只需要「每月几号」一个参数，不需要「第几个星期五」「1-15 号的
/// 奇数分钟」这类表达能力。标准 cron 的额外能力在个人助手的场景里
/// 没有对应的真实需求，却要付出「用户得查文档」和「周末/月末语义模糊」
/// 两份代价。所以：**表达力按需求长，不按语法完备性长**。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Schedule {
    /// 固定间隔。`secs` 至少 1 秒（`every:0m` 是配置事故，不是意图）。
    ///
    /// 用秒数而不是 `Duration`：`Duration` 没有 serde 表示，而任务表要
    /// 落成 JSON 给人看和手改。秒是最小的、不会丢精度的那一种单位。
    Every { secs: u64 },
    /// 每天某个时刻。
    Daily { hour: u8, minute: u8 },
    /// 每周某几天的某个时刻。
    Weekly {
        days: Vec<Weekday>,
        hour: u8,
        minute: u8,
    },
    /// 每月某天的某个时刻。`day` 超过当月天数时**收敛到当月最后一天**
    /// （`monthly:31@09:00` 在 2 月就是 28/29 号），而不是跳过这个月 ——
    /// 「每月底结账」的人要的是「每月都跑一次」。
    Monthly { day: u8, hour: u8, minute: u8 },
}

impl Schedule {
    /// 解析表达式。
    ///
    /// 错误信息必须**列出支持的写法**：用户写错了唯一想知道的就是
    /// 「那该怎么写」。只说 `invalid schedule` 等于把问题丢回去。
    pub fn parse(raw: &str) -> Result<Self, String> {
        let text = raw.trim();
        if text.is_empty() {
            return Err(unsupported("表达式为空"));
        }
        let (head, tail) = text
            .split_once(':')
            .ok_or_else(|| unsupported(&format!("缺少前缀（{text:?}）")))?;
        let head = head.trim().to_ascii_lowercase();
        let tail = tail.trim();

        match head.as_str() {
            "every" => {
                let (n, unit) = split_number_unit(tail)?;
                let secs = match unit.as_str() {
                    "s" | "sec" | "secs" | "second" | "seconds" => n,
                    "m" | "min" | "mins" | "minute" | "minutes" => n
                        .checked_mul(60)
                        .ok_or_else(|| "间隔太大，超出可表示范围".to_string())?,
                    "h" | "hour" | "hours" => n
                        .checked_mul(3600)
                        .ok_or_else(|| "间隔太大，超出可表示范围".to_string())?,
                    "d" | "day" | "days" => n
                        .checked_mul(86_400)
                        .ok_or_else(|| "间隔太大，超出可表示范围".to_string())?,
                    other => {
                        return Err(unsupported(&format!(
                            "间隔单位 {other:?} 不认识（可用 s/m/h/d）"
                        )))
                    }
                };
                if secs == 0 {
                    return Err(unsupported("间隔为 0（会变成死循环）"));
                }
                Ok(Schedule::Every { secs })
            }
            "daily" => {
                let (hour, minute) = parse_hhmm(tail)?;
                Ok(Schedule::Daily { hour, minute })
            }
            "weekly" => {
                let (days_part, time_part) = tail.split_once('@').ok_or_else(|| {
                    unsupported("weekly 缺少 `@时刻`（例：weekly:mon,fri@09:00）")
                })?;
                let mut days: Vec<Weekday> = Vec::new();
                for piece in days_part.split(',') {
                    let piece = piece.trim();
                    if piece.is_empty() {
                        continue;
                    }
                    let d = Weekday::parse(piece).ok_or_else(|| {
                        unsupported(&format!(
                            "星期 {piece:?} 不认识（可用 mon/tue/wed/thu/fri/sat/sun）"
                        ))
                    })?;
                    if !days.contains(&d) {
                        days.push(d);
                    }
                }
                if days.is_empty() {
                    return Err(unsupported("weekly 至少要写一天"));
                }
                let (hour, minute) = parse_hhmm(time_part)?;
                Ok(Schedule::Weekly { days, hour, minute })
            }
            "monthly" => {
                let (day_part, time_part) = tail
                    .split_once('@')
                    .ok_or_else(|| unsupported("monthly 缺少 `@时刻`（例：monthly:1@09:00）"))?;
                let day: u32 = day_part
                    .trim()
                    .parse()
                    .map_err(|_| unsupported(&format!("每月几号不是数字：{day_part:?}")))?;
                if !(1..=31).contains(&day) {
                    return Err(unsupported(&format!("每月几号必须在 1~31 之间（给了 {day}）")));
                }
                let (hour, minute) = parse_hhmm(time_part)?;
                Ok(Schedule::Monthly {
                    day: day as u8,
                    hour,
                    minute,
                })
            }
            other => Err(unsupported(&format!("前缀 {other:?} 不认识"))),
        }
    }

    /// 规范写法（回显给用户看的那个字符串）。
    pub fn to_expr(&self) -> String {
        match self {
            Schedule::Every { secs } => {
                // 能整除就用大单位：1800 秒写成 `every:30m` 比 `every:1800s` 好读。
                if secs % 86_400 == 0 {
                    format!("every:{}d", secs / 86_400)
                } else if secs % 3600 == 0 {
                    format!("every:{}h", secs / 3600)
                } else if secs % 60 == 0 {
                    format!("every:{}m", secs / 60)
                } else {
                    format!("every:{secs}s")
                }
            }
            Schedule::Daily { hour, minute } => format!("daily:{hour:02}:{minute:02}"),
            Schedule::Weekly { days, hour, minute } => {
                let mut sorted = days.clone();
                sorted.sort_by_key(|d| d.order());
                let names: Vec<&str> = sorted.iter().map(|d| d.as_str()).collect();
                format!("weekly:{}@{hour:02}:{minute:02}", names.join(","))
            }
            Schedule::Monthly { day, hour, minute } => {
                format!("monthly:{day}@{hour:02}:{minute:02}")
            }
        }
    }

    /// 人话（界面上展示用）。
    pub fn describe(&self) -> String {
        match self {
            Schedule::Every { secs } => {
                if secs % 86_400 == 0 {
                    format!("每 {} 天", secs / 86_400)
                } else if secs % 3600 == 0 {
                    format!("每 {} 小时", secs / 3600)
                } else if secs % 60 == 0 {
                    format!("每 {} 分钟", secs / 60)
                } else {
                    format!("每 {secs} 秒")
                }
            }
            Schedule::Daily { hour, minute } => format!("每天 {hour:02}:{minute:02}"),
            Schedule::Weekly { days, hour, minute } => {
                let mut names: Vec<&str> = {
                    let mut sorted = days.clone();
                    sorted.sort_by_key(|d| d.order());
                    sorted.iter().map(|d| d.as_str()).collect()
                };
                names.dedup();
                format!("每周 {} 的 {hour:02}:{minute:02}", names.join("/"))
            }
            Schedule::Monthly { day, hour, minute } => {
                format!("每月 {day} 号 {hour:02}:{minute:02}")
            }
        }
    }

    /// 下一次应当执行的时刻（unix ms），**严格晚于** `from_ms`。
    ///
    /// # 为什么是「严格晚于」而不是「不早于」
    ///
    /// 调用方关心的是「什么时候再跑一次」。返回等于 `from_ms` 的值会让
    /// 调度器在同一毫秒内判定「到点了」→ 立刻又跑一次 → 死循环。
    /// 严格大于把这条边界一次写死，调用方不必各自再判一次。
    ///
    /// 计算全部走**本地时区**：`daily:09:00` 是用户手表上的九点，
    /// 不是 UTC 的九点。用 UTC 会让 +08:00 的用户在下午五点收到早报。
    pub fn next_after(&self, from_ms: i64) -> i64 {
        match self {
            Schedule::Every { secs } => from_ms.saturating_add((*secs as i64).saturating_mul(1000)),
            Schedule::Daily { hour, minute } => next_daily(from_ms, *hour, *minute),
            Schedule::Weekly { days, hour, minute } => {
                next_weekly(from_ms, days, *hour, *minute)
            }
            Schedule::Monthly { day, hour, minute } => next_monthly(from_ms, *day, *hour, *minute),
        }
    }
}

/// 拼一条「支持哪些写法」的错误信息。
///
/// 单列一个函数而不是每处手写：这条文案是**契约的一部分**（模型会把它
/// 转述给用户），四处各写一份迟早会漂移成四种说法。
fn unsupported(reason: &str) -> String {
    format!(
        "定时表达式无效：{reason}。支持四种写法：\
         `every:30m`（固定间隔，s/m/h/d）、`daily:09:00`（每天）、\
         `weekly:mon,wed,fri@09:00`（每周某几天）、`monthly:1@09:00`（每月某天）"
    )
}

/// 把 `30m` 拆成 `(30, "m")`。
fn split_number_unit(raw: &str) -> Result<(u64, String), String> {
    let text = raw.trim();
    if text.is_empty() {
        return Err(unsupported("every 缺少间隔（例：every:30m）"));
    }
    let digits_end = text
        .find(|c: char| !c.is_ascii_digit())
        .unwrap_or(text.len());
    let (num, unit) = text.split_at(digits_end);
    if num.is_empty() {
        return Err(unsupported(&format!("间隔 {text:?} 不是「数字+单位」")));
    }
    let n: u64 = num
        .parse()
        .map_err(|_| unsupported(&format!("间隔数字 {num:?} 太大")))?;
    Ok((n, unit.trim().to_ascii_lowercase()))
}

/// 解析 `09:00` 这种时刻。
fn parse_hhmm(raw: &str) -> Result<(u8, u8), String> {
    let text = raw.trim();
    let (h, m) = text
        .split_once(':')
        .ok_or_else(|| unsupported(&format!("时刻 {text:?} 不是 HH:MM")))?;
    let hour: u32 = h
        .trim()
        .parse()
        .map_err(|_| unsupported(&format!("小时 {h:?} 不是数字")))?;
    let minute: u32 = m
        .trim()
        .parse()
        .map_err(|_| unsupported(&format!("分钟 {m:?} 不是数字")))?;
    if hour > 23 {
        return Err(unsupported(&format!("小时必须在 0~23（给了 {hour}）")));
    }
    if minute > 59 {
        return Err(unsupported(&format!("分钟必须在 0~59（给了 {minute}）")));
    }
    Ok((hour as u8, minute as u8))
}

// ---------------------------------------------------------------------------
// 本地时间算术
// ---------------------------------------------------------------------------

/// unix ms → 本地时间。越界的极端值退回 epoch，不 panic。
fn local_dt(ms: i64) -> DateTime<Local> {
    Utc.timestamp_millis_opt(ms)
        .single()
        .unwrap_or_else(|| Utc.timestamp_opt(0, 0).single().expect("epoch 合法"))
        .with_timezone(&Local)
}

/// 本地日期 + 时刻 → unix ms。
///
/// # 三种 LocalResult 都要处理
///
/// * `Single`：正常情况；
/// * `Ambiguous`：秋季回拨那一小时，同一个本地时刻出现两次。取**较早**
///   那个 —— 早一次总比晚一次好（用户设置了 09:00，不该等到 10:00）；
/// * `None`：春季前进那一小时，这个本地时刻**根本不存在**（02:30 被跳过）。
///   这时用 `now_ms` 的当前偏移推一个最近的真实时刻。结果是「晚一小时执行」
///   或「早一小时执行」，都比「跳过这一天的任务」温和。
fn local_at_ms(date: NaiveDate, hour: u8, minute: u8, now_ms: i64) -> i64 {
    let Some(naive) = date.and_hms_opt(hour as u32, minute as u32, 0) else {
        return now_ms;
    };
    match Local.from_local_datetime(&naive) {
        LocalResult::Single(dt) => dt.timestamp_millis(),
        LocalResult::Ambiguous(earlier, _later) => earlier.timestamp_millis(),
        LocalResult::None => {
            let offset = local_dt(now_ms).offset().fix().local_minus_utc() as i64;
            naive.and_utc().timestamp_millis() - offset * 1000
        }
    }
}

/// 下一个「每天 H:M」。
fn next_daily(from_ms: i64, hour: u8, minute: u8) -> i64 {
    let now = local_dt(from_ms);
    let mut date = now.date_naive();
    // 最多试三天：今天与明天必然有一个成立，第三天只是防御性上界
    // （极端时区跳变下仍然返回一个未来时刻，而不是死循环）。
    for _ in 0..3 {
        let cand = local_at_ms(date, hour, minute, from_ms);
        if cand > from_ms {
            return cand;
        }
        match date.succ_opt() {
            Some(next) => date = next,
            None => break,
        }
    }
    from_ms.saturating_add(86_400_000)
}

/// 下一个「每周某几天的 H:M」。
fn next_weekly(from_ms: i64, days: &[Weekday], hour: u8, minute: u8) -> i64 {
    if days.is_empty() {
        // 解析层已经拒绝空列表；这里兜底成「一周后」，绝不返回过去时刻。
        return from_ms.saturating_add(7 * 86_400_000);
    }
    let wanted: HashSet<chrono::Weekday> = days.iter().map(|d| d.to_chrono()).collect();
    let now = local_dt(from_ms);
    let mut date = now.date_naive();
    // 0..=7 覆盖「今天到下一个同名星期」的全部窗口。
    for _ in 0..=7 {
        if wanted.contains(&date.weekday()) {
            let cand = local_at_ms(date, hour, minute, from_ms);
            if cand > from_ms {
                return cand;
            }
        }
        match date.succ_opt() {
            Some(next) => date = next,
            None => break,
        }
    }
    from_ms.saturating_add(7 * 86_400_000)
}

/// 下一个「每月 D 号的 H:M」。
fn next_monthly(from_ms: i64, day: u8, hour: u8, minute: u8) -> i64 {
    let now = local_dt(from_ms);
    let (mut year, mut month) = (now.year(), now.month());
    // 13 个月足够覆盖「今天的日子已过 → 下个月」，闰年 2 月也不会漏。
    for _ in 0..14 {
        let clamped = (day as u32).min(days_in_month(year, month)) as u8;
        if let Some(date) = NaiveDate::from_ymd_opt(year, month, clamped as u32) {
            let cand = local_at_ms(date, hour, minute, from_ms);
            if cand > from_ms {
                return cand;
            }
        }
        let (y, m) = add_months(year, month, 1);
        year = y;
        month = m;
    }
    from_ms.saturating_add(31 * 86_400_000)
}

/// 月份推进（`month` 是 1~12）。
fn add_months(year: i32, month: u32, delta: u32) -> (i32, u32) {
    let total = year as i64 * 12 + (month as i64 - 1) + delta as i64;
    (
        total.div_euclid(12) as i32,
        (total.rem_euclid(12) + 1) as u32,
    )
}

/// 当月天数。
fn days_in_month(year: i32, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            let leap = (year % 4 == 0 && year % 100 != 0) || year % 400 == 0;
            if leap {
                29
            } else {
                28
            }
        }
        _ => 30,
    }
}

// ---------------------------------------------------------------------------
// 任务模型
// ---------------------------------------------------------------------------

/// 一个定时任务。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CronJob {
    pub id: String,
    /// 显示名。
    pub name: String,
    pub schedule: Schedule,
    /// 规范化的表达式（`schedule` 的字符串形态，便于手改与回显）。
    ///
    /// 冗余存一份的理由：配置文件是**给人看的**。只存结构化的
    /// `{"kind":"weekly","days":[...]}` 会让「我想改个时间」变成手写 JSON 树。
    #[serde(default)]
    pub expression: String,
    /// 到点要做的事 —— 一段自然语言指令。
    ///
    /// # 为什么是文本而不是「调某个函数」
    ///
    /// 用户想的往往是「每天早上帮我总结昨天的群聊」，那不是一个
    /// 函数调用，是一段需要决策部理解的任务。存成文本，到点交给
    /// 决策部去执行，能力上限才和聊天一样。
    pub prompt: String,
    /// 用哪个会话跑。
    ///
    /// # 为什么不能全用同一个
    ///
    /// 每个任务有自己的上下文。全塞一个会话里，做 A 任务时会
    /// 召回 B 任务的记忆，互相污染。
    /// 空 = 用 `cron:<job_id>` 独立会话。
    #[serde(default)]
    pub session_id: Option<String>,
    pub enabled: bool,
    /// 上次实际开始执行的时间。
    #[serde(default)]
    pub last_run_ms: Option<i64>,
    /// 上次结果：`ok` / `failed` / `skipped`（上次没跑完，跳过）。
    #[serde(default)]
    pub last_status: Option<String>,
    /// 上次的回复摘要（截断到 200 字）。
    #[serde(default)]
    pub last_result: Option<String>,
    /// 下次预计执行时间。
    pub next_run_ms: i64,
    /// 连续失败次数。达到阈值自动禁用。
    #[serde(default)]
    pub consecutive_failures: u32,
    /// 被自动禁用时的原因。
    ///
    /// # 为什么单存一个字段而不是塞进 `last_result`
    ///
    /// 「为什么这个任务不跑了」与「上次跑出了什么」是两件事。混在一起，
    /// 用户重新启用后第一次成功就会把禁用原因覆盖掉 —— 而那时他正想
    /// 回头看「当初到底为什么停的」。
    #[serde(default)]
    pub disabled_reason: Option<String>,
}

impl CronJob {
    /// 造一个新任务（`next_run_ms` 由调用方按自己的时钟算好传进来）。
    pub fn new(
        id: impl Into<String>,
        name: impl Into<String>,
        schedule: Schedule,
        prompt: impl Into<String>,
        session_id: Option<String>,
        now_ms: i64,
    ) -> Self {
        let next_run_ms = schedule.next_after(now_ms);
        Self {
            id: id.into(),
            name: name.into(),
            expression: schedule.to_expr(),
            schedule,
            prompt: prompt.into(),
            session_id,
            enabled: true,
            last_run_ms: None,
            last_status: None,
            last_result: None,
            next_run_ms,
            consecutive_failures: 0,
            disabled_reason: None,
        }
    }

    /// 实际使用的会话 id。空 = 每个任务一个独立会话。
    pub fn effective_session(&self) -> String {
        match self.session_id.as_deref() {
            Some(s) if !s.trim().is_empty() => s.to_string(),
            _ => format!("cron:{}", self.id),
        }
    }

    /// 此刻是否该跑。
    ///
    /// # 为什么还要判 `last_run_ms`
    ///
    /// 只有 `now >= next_run_ms` 时，**系统时钟回拨**会让同一个任务
    /// 反复执行：拨回去之后 `now` 又越过了 `next_run_ms`，而那一轮
    /// 其实已经跑过了。加上「必须晚于上次执行时间」这一条，
    /// 回拨期间不会有任何任务被重复触发。
    pub fn is_due_at(&self, now_ms: i64) -> bool {
        self.enabled
            && now_ms >= self.next_run_ms
            && self.last_run_ms.map_or(true, |last| now_ms > last)
    }

    /// 按当前时刻算出下一次执行时间。
    ///
    /// `every` 从「上次执行」推算而不是「上次计划」：这样间隔语义是
    /// 「跑完之后隔 N」，符合直觉，也不会因为一轮跑了 5 分钟就让它
    /// 立刻又到期。
    ///
    /// 但**落后太多时只补一次**：算出来的时刻如果已经过去（停机一天再
    /// 启动、或一轮跑得比间隔还长），就从 `now` 重新起算，而不是从上次
    /// 执行点补齐所有漏掉的周期 —— `every:1m` 停机一天会补 1440 次，
    /// 那不是补课，那是雪崩。
    pub fn recompute_next(&mut self, now_ms: i64) {
        let base = self.last_run_ms.filter(|&last| last <= now_ms);
        let candidate = match base {
            Some(last) => self.schedule.next_after(last),
            None => self.schedule.next_after(now_ms),
        };
        self.next_run_ms = if candidate > now_ms {
            candidate
        } else {
            // 已经过去了：从 now 重起算，只补一次。
            self.schedule.next_after(now_ms)
        };
        self.expression = self.schedule.to_expr();
    }
}

/// 把一段文本截到 200 字符（按字符而不是字节，中文不会被切坏）。
fn preview(text: &str) -> String {
    let trimmed = text.trim();
    let mut out: String = trimmed.chars().take(RESULT_PREVIEW_CHARS).collect();
    if trimmed.chars().count() > RESULT_PREVIEW_CHARS {
        out.push('…');
    }
    out
}

// ---------------------------------------------------------------------------
// 持久化
// ---------------------------------------------------------------------------

/// `cron.json` 的磁盘形状。
///
/// 用 `{version, jobs}` 包一层而不是直接存数组：将来要加字段（比如
/// 「上次健康检查」）时能识别旧文件，而不是只能靠「解析失败就当损坏」。
#[derive(Debug, Clone, Serialize, Deserialize)]
struct StoreFile {
    version: u32,
    jobs: Vec<CronJob>,
}

/// 任务文件。
///
/// # 为什么是 JSON 而不是 SQLite
///
/// 任务数量少（几个到几十个），而且要人能直接看和手改。用 SQLite 会让
/// 「我改一下时间」变成要写 SQL，或者要一个 WebUI —— 那两样都比一个
/// 文本文件重得多。
#[derive(Debug, Clone)]
pub struct CronStore {
    path: PathBuf,
}

impl CronStore {
    /// 指定文件路径。
    pub fn new(path: impl Into<PathBuf>) -> Self {
        Self { path: path.into() }
    }

    /// 数据目录下的默认位置。
    pub fn default_in(data_dir: &Path) -> Self {
        Self::new(data_dir.join("cron.json"))
    }

    /// 文件路径。
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// 读回全部任务。
    ///
    /// # 三种情况必须分开
    ///
    /// * 文件**不存在** → 空列表（首次启动的正常形态，不该报错）；
    /// * 文件存在但读不出来 → 错误（权限、磁盘）；
    /// * 文件能读但解析不了 → 错误，**带路径与原因**。
    ///
    /// 后两种都返回错误而不是「当空表继续」：静默清空一个几十条任务的
    /// 文件，用户下次只会看到「我的任务都不见了」。
    pub fn load(&self) -> Result<Vec<CronJob>, String> {
        let text = match std::fs::read_to_string(&self.path) {
            Ok(t) => t,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
            Err(e) => {
                return Err(format!(
                    "读任务文件失败 {}：{e}",
                    self.path.display()
                ))
            }
        };
        if text.trim().is_empty() {
            // 空文件（手工 `touch` 过、或写了一半被截断到 0 字节）。
            // 当成空表是安全的：没有内容就没有任务可丢。
            return Ok(Vec::new());
        }
        let parsed: StoreFile = serde_json::from_str(&text).map_err(|e| {
            format!(
                "任务文件格式错误 {}：{e}（可删掉该文件重新创建任务，或按 \
                 {{\"version\":1,\"jobs\":[]}} 修正）",
                self.path.display()
            )
        })?;
        if parsed.version > STORE_VERSION {
            return Err(format!(
                "任务文件版本 {} 高于本程序支持的 {STORE_VERSION} {}（请升级程序）",
                parsed.version,
                self.path.display()
            ));
        }
        Ok(parsed.jobs)
    }

    /// 原子写入。
    ///
    /// # 为什么必须原子
    ///
    /// tick 循环会频繁更新 `last_run_ms` / `next_run_ms`。直接
    /// `File::create` + `write_all` 在写到一半时崩溃（或断电），留下的
    /// 是一个**半截 JSON** —— 下次启动读它就是「文件损坏」，几十条任务
    /// 一次全丢。
    ///
    /// 所以：先序列化成字符串（序列化失败在这一步就返回，磁盘一个字节
    /// 都没动），再写 `.tmp`，最后 `rename` 替换。`rename` 在同一个
    /// 文件系统内是原子的 —— 读到的要么是旧的完整文件，要么是新的。
    pub fn save(&self, jobs: &[CronJob]) -> Result<(), String> {
        // 先整体序列化：失败时原文件完好无损。
        let body = serde_json::to_string_pretty(&StoreFile {
            version: STORE_VERSION,
            jobs: jobs.to_vec(),
        })
        .map_err(|e| format!("序列化任务失败：{e}"))?;

        if let Some(parent) = self.path.parent() {
            if !parent.as_os_str().is_empty() {
                std::fs::create_dir_all(parent)
                    .map_err(|e| format!("创建任务目录失败 {}：{e}", parent.display()))?;
            }
        }

        let tmp = self.tmp_path();
        std::fs::write(&tmp, body.as_bytes())
            .map_err(|e| format!("写临时文件失败 {}：{e}", tmp.display()))?;
        // Windows 上 rename 不能覆盖已存在的目标，先删再换。这里删的是
        // **目标**而不是临时文件，所以最坏情况是「新文件没换上去、旧文件
        // 也没了」—— 顺序上先写 tmp 已经保证了内容在盘上，重试即可。
        #[cfg(windows)]
        {
            if self.path.exists() {
                let _ = std::fs::remove_file(&self.path);
            }
        }
        std::fs::rename(&tmp, &self.path).map_err(|e| {
            format!(
                "替换任务文件失败 {} → {}：{e}",
                tmp.display(),
                self.path.display()
            )
        })?;
        Ok(())
    }

    /// 临时文件路径（与目标同目录：跨文件系统 rename 不是原子的）。
    fn tmp_path(&self) -> PathBuf {
        let mut name = self
            .path
            .file_name()
            .map(|n| n.to_string_lossy().to_string())
            .unwrap_or_else(|| "cron.json".to_string());
        name.push_str(".tmp");
        match self.path.parent() {
            Some(p) => p.join(name),
            None => PathBuf::from(name),
        }
    }
}

// ---------------------------------------------------------------------------
// 执行器抽象
// ---------------------------------------------------------------------------

/// 真正干活的那一端。
///
/// # 为什么要抽出这个 trait 而不是直接调 `BrainHandle`
///
/// 调度逻辑（到期判定、防重叠、失败计数、禁用）与「一轮对话怎么跑」是
/// 两件事。直接依赖 `BrainHandle` 会逼每条调度测试都去装一个 mock LLM
/// 服务 —— 那测的是「大脑能不能聊天」，不是「到点会不会跑」。
///
/// 抽出之后，测试用一个可控的假执行器就能验证全部状态机，而生产实现
/// 只是薄薄一层转发。
#[async_trait::async_trait]
pub trait JobRunner: Send + Sync {
    /// 在 `session_id` 上执行一段指令，返回给用户看的正文。
    async fn run(&self, session_id: &str, prompt: &str) -> anyhow::Result<String>;
}

/// 生产实现：把指令交给决策部，与聊天走同一条路。
///
/// # 为什么不是「调某个函数」
///
/// 走 `chat` 意味着定时任务的能力上限**等于聊天**：模型能想到用工具，
/// 任务就能用工具；人格、记忆召回、团队委派全部自动生效。另写一条
/// 「只跑命令」的窄路径，等于把定时任务降级成 crontab。
pub struct BrainJobRunner {
    brain: Arc<crate::ingress::BrainHandle>,
}

impl BrainJobRunner {
    pub fn new(brain: Arc<crate::ingress::BrainHandle>) -> Self {
        Self { brain }
    }
}

#[async_trait::async_trait]
impl JobRunner for BrainJobRunner {
    async fn run(&self, session_id: &str, prompt: &str) -> anyhow::Result<String> {
        let outcome = self.brain.chat(session_id, prompt).await?;
        Ok(outcome.reply)
    }
}

// ---------------------------------------------------------------------------
// 挂钩子（assemble → 运行时）
// ---------------------------------------------------------------------------

/// 调度器的「插座」。
///
/// # 为什么需要这一层间接
///
/// 装配（`assemble`）发生在 `jarvis serve` 的最前面，而调度器要等
/// `data_dir` 与 `BrainHandle` 就位才能建。工具（`schedule_task` 等）却在
/// 装配时就要注册进提示词与分发器 —— 而 `ToolDispatcher` 一旦构造就不能
/// 再挂 handler。
///
/// 于是装配时先塞一个空插座进去，运行时再把调度器插上。工具调用发生在
/// 请求期，那时插座必然已经有值；没有值（比如 `[cron] enabled = false`
/// 的部署，或测试里的裸装配）就如实回一句「未启用」，而不是假装成功。
#[derive(Debug, Clone, Default)]
pub struct CronSlot {
    inner: Arc<OnceLock<Arc<Scheduler>>>,
}

impl CronSlot {
    /// 空插座。
    pub fn new() -> Self {
        Self::default()
    }

    /// 插上调度器。返回 `false` = 已经插过了（后到的那次被忽略）。
    ///
    /// 不覆盖是为了让「谁先起来谁说了算」这条规则确定：两个入口同时
    /// 初始化时，第二个不该把第一个已经起好的 tick 循环架空。
    pub fn set(&self, scheduler: Arc<Scheduler>) -> bool {
        self.inner.set(scheduler).is_ok()
    }

    /// 取调度器。`None` = 还没插上 / 本进程没启用定时任务。
    pub fn get(&self) -> Option<Arc<Scheduler>> {
        self.inner.get().cloned()
    }

    /// 是否已接线。
    pub fn is_wired(&self) -> bool {
        self.inner.get().is_some()
    }
}

// ---------------------------------------------------------------------------
// 调度器
// ---------------------------------------------------------------------------

/// 一次 tick 的结果。
///
/// `started` 带 `JoinHandle`：测试要能确定地等到任务跑完（而不是
/// `sleep(1s)` 后祈祷它跑完了）。生产代码的循环直接忽略句柄。
pub struct TickOutcome {
    /// 本轮启动的任务（id + 句柄）。
    pub started: Vec<(String, tokio::task::JoinHandle<()>)>,
    /// 本轮因为「上一轮还没跑完」被跳过的任务。
    pub skipped: Vec<String>,
}

/// 单次执行的结果（手动 `/run` 直接把它回给调用方）。
#[derive(Debug, Clone, Serialize)]
pub struct RunOutcome {
    pub job_id: String,
    /// `ok` / `failed` / `skipped`。
    pub status: String,
    /// 回复摘要或错误原因。
    pub result: String,
    pub elapsed_ms: u64,
}

/// 定时任务调度器。
///
/// # 核心设计：不重叠执行
///
/// 同一个任务在上一次还没跑完时**跳过**这一轮，记录 `last_status = "skipped"`。
///
/// 为什么不用「排队等上一轮」：任务可能卡在 LLM 超时上（最长 120 秒），
/// 排队会让后续每一轮都延迟，越积越多。跳过是可恢复的，堆积不是。
///
/// # 为什么用单个 tick 循环而不是每个任务一个 timer
///
/// 10 个任务 10 个 timer，每个都要自己算下次时间、自己处理时钟漂移。
/// 一个 1 秒的 tick 统一扫描，逻辑只有一处，也方便「改配置立即生效」。
pub struct Scheduler {
    jobs: Arc<RwLock<HashMap<String, CronJob>>>,
    /// 正在跑的任务（防重叠）。
    ///
    /// 用 `std::sync::Mutex` 而不是 tokio 的：临界区里只有一次
    /// `HashSet` 插入/删除，**没有 `.await`**。用异步锁会让纳秒级的判重
    /// 去排队等调度，而且会在 `execute_blocking` 里引入跨 await 的 guard
    /// （那是死锁的经典来源）。
    running: Arc<Mutex<HashSet<String>>>,
    store: CronStore,
    clock: Arc<dyn Clock>,
    /// 执行器。`OnceLock`：接线只发生一次，之后是纯读。
    runner: OnceLock<Arc<dyn JobRunner>>,
    tick_seconds: u64,
    job_timeout: Duration,
    /// 防止 tick 循环叠跑（上一轮扫描还没返回就再来一轮）。
    tick_in_flight: Arc<AtomicBool>,
}

impl std::fmt::Debug for Scheduler {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let n = self.lock_jobs().len();
        f.debug_struct("Scheduler")
            .field("jobs", &n)
            .field("running", &self.lock_running().len())
            .field("wired", &self.runner.get().is_some())
            .field("path", &self.store.path())
            .finish()
    }
}

impl Scheduler {
    /// 从磁盘加载并构造。
    ///
    /// `tick_seconds` / `job_timeout_seconds` 来自 `[cron]`；0 会被收敛成
    /// 1 秒（0 间隔的 interval 是 panic，不是「尽快」）。
    ///
    /// 文件损坏时返回**错误**（而不是空表）：调用方据此决定是「报错退出」
    /// 还是「记 warning 后继续」。选哪种由部署方决定，不该由这里替它决定。
    pub fn load(
        store: CronStore,
        clock: Arc<dyn Clock>,
        tick_seconds: u64,
        job_timeout_seconds: u64,
    ) -> Result<Self, String> {
        let loaded = store.load()?;
        let mut map: HashMap<String, CronJob> = HashMap::with_capacity(loaded.len());
        for job in loaded {
            map.insert(job.id.clone(), job);
        }
        Ok(Self {
            jobs: Arc::new(RwLock::new(map)),
            running: Arc::new(Mutex::new(HashSet::new())),
            store,
            clock,
            runner: OnceLock::new(),
            tick_seconds: tick_seconds.max(1),
            job_timeout: Duration::from_secs(job_timeout_seconds.max(1)),
            tick_in_flight: Arc::new(AtomicBool::new(false)),
        })
    }

    /// 空表启动（测试与「文件损坏后继续」的降级路径）。
    pub fn empty(
        store: CronStore,
        clock: Arc<dyn Clock>,
        tick_seconds: u64,
        job_timeout_seconds: u64,
    ) -> Self {
        Self {
            jobs: Arc::new(RwLock::new(HashMap::new())),
            running: Arc::new(Mutex::new(HashSet::new())),
            store,
            clock,
            runner: OnceLock::new(),
            tick_seconds: tick_seconds.max(1),
            job_timeout: Duration::from_secs(job_timeout_seconds.max(1)),
            tick_in_flight: Arc::new(AtomicBool::new(false)),
        }
    }

    /// 接上执行器。返回 `false` = 已经接过。
    pub fn bind_runner(&self, runner: Arc<dyn JobRunner>) -> bool {
        self.runner.set(runner).is_ok()
    }

    /// 是否已接上执行器。
    pub fn is_wired(&self) -> bool {
        self.runner.get().is_some()
    }

    /// 任务文件路径。
    pub fn store_path(&self) -> &Path {
        self.store.path()
    }

    /// tick 间隔。
    pub fn tick_seconds(&self) -> u64 {
        self.tick_seconds
    }

    /// 单次执行超时。
    pub fn job_timeout(&self) -> Duration {
        self.job_timeout
    }

    fn lock_jobs(&self) -> std::sync::RwLockReadGuard<'_, HashMap<String, CronJob>> {
        self.jobs.read().expect("任务表读锁未中毒")
    }

    fn lock_jobs_mut(&self) -> std::sync::RwLockWriteGuard<'_, HashMap<String, CronJob>> {
        self.jobs.write().expect("任务表写锁未中毒")
    }

    fn lock_running(&self) -> std::sync::MutexGuard<'_, HashSet<String>> {
        self.running.lock().expect("运行表锁未中毒")
    }

    /// 把当前任务表刷盘。
    ///
    /// 失败只 warn 不抛：调度是**在内存里已经生效**的，一次落盘失败
    /// （磁盘满、权限）不该让 tick 循环 panic。但必须留痕 —— 否则
    /// 「改完任务重启就丢」会变成一个没有线索的谜题。
    fn persist(&self) {
        let snapshot: Vec<CronJob> = {
            let map = self.lock_jobs();
            let mut v: Vec<CronJob> = map.values().cloned().collect();
            v.sort_by(|a, b| a.id.cmp(&b.id));
            v
        };
        if let Err(e) = self.store.save(&snapshot) {
            warn!(error = %e, "定时任务落盘失败（内存中的任务仍然有效）");
        }
    }

    /// 全部任务，按 `next_run_ms` 再按 id 排序。
    ///
    /// 排序而不是直接吐 HashMap：迭代顺序每个进程不同，前端做 diff 会
    /// 把「顺序变了」误判成「任务换了」。与 `AdapterRegistry::list_live`
    /// 同一个理由。
    pub fn list(&self) -> Vec<CronJob> {
        let mut v: Vec<CronJob> = self.lock_jobs().values().cloned().collect();
        v.sort_by(|a, b| {
            a.next_run_ms
                .cmp(&b.next_run_ms)
                .then_with(|| a.id.cmp(&b.id))
        });
        v
    }

    /// 任务数。
    pub fn len(&self) -> usize {
        self.lock_jobs().len()
    }

    /// 是否没有任务。
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// 按 id 取。
    pub fn get(&self, id: &str) -> Option<CronJob> {
        self.lock_jobs().get(id).cloned()
    }

    /// 按 id 或显示名取（`cancel_scheduled_task` 允许两种写法）。
    ///
    /// 名字不唯一时（两个任务重名）返回第一个按 id 排序的：宁可删错
    /// 一个明确的，也不要因为「有歧义」而什么都不做 —— 用户已经说了
    /// 名字，拒绝执行只会让他重复一遍。
    pub fn find(&self, id_or_name: &str) -> Option<CronJob> {
        let key = id_or_name.trim();
        if key.is_empty() {
            return None;
        }
        if let Some(job) = self.get(key) {
            return Some(job);
        }
        let mut hits: Vec<CronJob> = self
            .lock_jobs()
            .values()
            .filter(|j| j.name.eq_ignore_ascii_case(key) || j.name == key)
            .cloned()
            .collect();
        hits.sort_by(|a, b| a.id.cmp(&b.id));
        hits.into_iter().next()
    }

    /// 新建任务。
    pub fn add(
        &self,
        name: &str,
        expression: &str,
        prompt: &str,
        session_id: Option<String>,
    ) -> Result<CronJob, String> {
        self.add_with_enabled(name, expression, prompt, session_id, true)
    }

    /// 新建任务（可指定初始启用状态）。
    pub fn add_with_enabled(
        &self,
        name: &str,
        expression: &str,
        prompt: &str,
        session_id: Option<String>,
        enabled: bool,
    ) -> Result<CronJob, String> {
        let name = name.trim();
        if name.is_empty() {
            return Err("任务名不能为空".to_string());
        }
        if name.chars().count() > 64 {
            return Err(format!("任务名过长（{} 字符，上限 64）", name.chars().count()));
        }
        let prompt = prompt.trim();
        if prompt.is_empty() {
            return Err("任务内容（prompt）不能为空 —— 到点要做什么必须说清".to_string());
        }
        if prompt.chars().count() > 8000 {
            return Err(format!(
                "任务内容过长（{} 字符，上限 8000）",
                prompt.chars().count()
            ));
        }
        let schedule = Schedule::parse(expression)?;

        // 上限检查与插入必须在同一把写锁内：分开做的话，两个并发创建
        // 都能通过检查，然后把表撑到 65 个。
        let mut map = self.lock_jobs_mut();
        if map.len() >= MAX_JOBS {
            return Err(format!(
                "任务数已达上限 {MAX_JOBS}（防滥用：每个任务都会真的调模型）。请先取消一些"
            ));
        }
        let id = self.fresh_id(&map);
        let job = CronJob::new(
            id,
            name,
            schedule,
            prompt,
            session_id.filter(|s| !s.trim().is_empty()),
            self.clock.now_ms(),
        );
        let mut job = job;
        job.enabled = enabled;
        map.insert(job.id.clone(), job.clone());
        drop(map);
        self.persist();
        info!(id = %job.id, name = %job.name, expr = %job.expression, "已创建定时任务");
        Ok(job)
    }

    /// 生成一个表内唯一的 id。
    ///
    /// 用 uuid 前 8 位而不是自增序号：序号在「删掉中间一个再新建」时
    /// 会被复用，而那正是「我以为删了旧任务、其实新任务顶着同一个 id」。
    fn fresh_id(&self, map: &HashMap<String, CronJob>) -> String {
        for _ in 0..8 {
            let id = format!("cron-{}", &uuid::Uuid::new_v4().simple().to_string()[..8]);
            if !map.contains_key(&id) {
                return id;
            }
        }
        // 8 次都撞（几乎不可能）：退到时间戳，仍然保证唯一性诉求里
        // 「不会与已存在的重复」这一半，且不 panic。
        let fallback = format!("cron-{}", self.clock.now_ms());
        if !map.contains_key(&fallback) {
            return fallback;
        }
        format!("cron-{}-{}", self.clock.now_ms(), map.len())
    }

    /// 改任务。`None` / 空串表示「这一项不动」。
    ///
    /// # 为什么改时间要重算 `next_run_ms`
    ///
    /// 不重算的话，一个从 `daily:09:00` 改成 `daily:10:00` 的任务会继续
    /// 按旧的九点跑一轮，然后才用新规则 —— 用户看到的是「改了没生效」。
    pub fn update(
        &self,
        id: &str,
        name: Option<&str>,
        expression: Option<&str>,
        prompt: Option<&str>,
        session_id: Option<&str>,
        enabled: Option<bool>,
    ) -> Result<CronJob, String> {
        let now = self.clock.now_ms();
        let mut map = self.lock_jobs_mut();
        let job = map
            .get_mut(id)
            .ok_or_else(|| format!("没有这个任务：{id}"))?;

        if let Some(n) = name {
            let n = n.trim();
            if n.is_empty() {
                return Err("任务名不能为空".to_string());
            }
            if n.chars().count() > 64 {
                return Err(format!("任务名过长（{} 字符，上限 64）", n.chars().count()));
            }
            job.name = n.to_string();
        }
        if let Some(p) = prompt {
            let p = p.trim();
            if p.is_empty() {
                return Err("任务内容（prompt）不能为空".to_string());
            }
            job.prompt = p.to_string();
        }
        if let Some(s) = session_id {
            // 空串 = 清空（回到 `cron:<id>` 独立会话）。
            job.session_id = if s.trim().is_empty() {
                None
            } else {
                Some(s.trim().to_string())
            };
        }

        let mut rescheduled = false;
        if let Some(expr) = expression {
            let schedule = Schedule::parse(expr)?;
            job.schedule = schedule;
            job.expression = job.schedule.to_expr();
            rescheduled = true;
        }

        if let Some(on) = enabled {
            job.enabled = on;
            if on {
                // 重新启用：清掉失败计数与禁用原因，并**从现在**重新算
                // 下次时间。保留旧的 `next_run_ms` 会让一个停了两周的
                // 任务在启用瞬间被判「早就该跑」。
                job.consecutive_failures = 0;
                job.disabled_reason = None;
                job.next_run_ms = job.schedule.next_after(now);
            }
        }
        if rescheduled {
            // 改了时间就按新规则重排；否则 keep 原来的节奏（用户只改
            // 措辞时不该让「已经等了 20 分钟」的那一轮白等）。
            job.next_run_ms = job.schedule.next_after(now);
        }

        let out = job.clone();
        drop(map);
        self.persist();
        info!(id = %out.id, "已更新定时任务");
        Ok(out)
    }

    /// 删除任务。返回被删掉的那个（`None` = 本来就不存在）。
    ///
    /// 不存在的 id 不算错误：DELETE 是幂等操作，重复删不该报错。
    pub fn delete(&self, id: &str) -> Option<CronJob> {
        let removed = self.lock_jobs_mut().remove(id);
        if removed.is_some() {
            self.lock_running().remove(id);
            self.persist();
            info!(id = %id, "已删除定时任务");
        }
        removed
    }

    /// 某个任务是否正在跑。
    pub fn is_running(&self, id: &str) -> bool {
        self.lock_running().contains(id)
    }

    /// 扫描一次：到点的任务启动执行，正在跑的记「跳过」。
    ///
    /// # 为什么返回句柄而不是自己 await 完
    ///
    /// 一个任务最长可以跑 `job_timeout`（180 秒）。tick 如果等它跑完，
    /// 其余任务就会被同一个循环堵在后面 —— 10 个任务晚启动十几分钟，
    /// 而它们本来只是「同一分钟该做的事」。所以扫描与执行解耦：
    /// tick 只负责**判定并启动**，执行在独立 task 里跑。
    ///
    /// 重叠由 `running` 集合兜住，所以 tick 被并发调用是安全的。
    pub fn tick(self: &Arc<Self>, now_ms: i64) -> TickOutcome {
        let mut started: Vec<(String, tokio::task::JoinHandle<()>)> = Vec::new();
        let mut skipped: Vec<String> = Vec::new();

        // 先快照「到点的 id」，避免持锁扫描时调用 `record_skipped`（它要写锁）。
        let due: Vec<String> = {
            let map = self.lock_jobs();
            let mut ids: Vec<String> = map
                .values()
                .filter(|j| j.is_due_at(now_ms))
                .map(|j| j.id.clone())
                .collect();
            ids.sort();
            ids
        };

        for id in due {
            if self.is_running(&id) {
                self.record_skipped(&id, now_ms);
                skipped.push(id);
                continue;
            }
            let me = Arc::clone(self);
            let job_id = id.clone();
            let handle = tokio::spawn(async move {
                me.execute_blocking(&job_id, now_ms).await;
            });
            started.push((id, handle));
        }

        TickOutcome { started, skipped }
    }

    /// 记一次「跳过」。
    fn record_skipped(&self, id: &str, now_ms: i64) {
        let mut map = self.lock_jobs_mut();
        let Some(job) = map.get_mut(id) else {
            return;
        };
        job.last_status = Some("skipped".to_string());
        job.last_result =
            Some("上一次还没跑完，本轮跳过（不排队是刻意的：排队会越积越多）".to_string());
        // 必须推进下次时间，否则它会一直「到点」→ 每一秒都记一次跳过。
        job.recompute_next(now_ms);
        drop(map);
        self.persist();
        warn!(id = %id, "定时任务上一轮还没跑完，本轮跳过");
    }

    /// 立刻手动跑一次（调试用，忽略 `enabled`）。
    pub async fn run_now(self: &Arc<Self>, id_or_name: &str) -> Result<RunOutcome, String> {
        let job = self
            .find(id_or_name)
            .ok_or_else(|| format!("没有这个任务：{id_or_name}"))?;
        if self.is_running(&job.id) {
            return Err(format!("任务 {} 正在运行，等它跑完再试", job.id));
        }
        Ok(self.execute_blocking(&job.id, self.clock.now_ms()).await)
    }

    /// 执行一个任务并把结果写回表里。**唯一的执行入口**。
    ///
    /// tick（spawn 后调用）与 `/run`（直接 await）走的是同一份实现 ——
    /// 各写一份的话，「手动跑成功、定时跑失败」这类分叉只会在线上出现。
    async fn execute_blocking(self: &Arc<Self>, id: &str, now_ms: i64) -> RunOutcome {
        // 抢占：已经在跑就如实回报（手动触发时这是正常情况）。
        {
            let mut running = self.lock_running();
            if !running.insert(id.to_string()) {
                return RunOutcome {
                    job_id: id.to_string(),
                    status: "skipped".to_string(),
                    result: "上一次还没跑完，本轮跳过".to_string(),
                    elapsed_ms: 0,
                };
            }
        }
        // 无论怎么退出（正常 / 超时 / 执行器 panic 展开）都要把 id 摘掉，
        // 否则那个任务永久卡在「正在跑」，再也不会被执行。
        let _guard = RunningGuard {
            running: Arc::clone(&self.running),
            id: id.to_string(),
        };

        let Some(job) = self.get(id) else {
            return RunOutcome {
                job_id: id.to_string(),
                status: "failed".to_string(),
                result: "任务已被删除".to_string(),
                elapsed_ms: 0,
            };
        };
        let session_id = job.effective_session();
        let prompt = job.prompt.clone();

        // 先记「开始了」：进程在任务跑的过程中被 kill 时，这是唯一的线索。
        {
            let mut map = self.lock_jobs_mut();
            if let Some(j) = map.get_mut(id) {
                j.last_run_ms = Some(now_ms);
            }
        }
        self.persist();

        let started = std::time::Instant::now();
        let Some(runner) = self.runner.get().cloned() else {
            let msg = "调度器未接线（没有执行器）：定时任务无法执行".to_string();
            self.finish(id, now_ms, "failed", &msg, true);
            return RunOutcome {
                job_id: id.to_string(),
                status: "failed".to_string(),
                result: msg,
                elapsed_ms: started.elapsed().as_millis() as u64,
            };
        };

        let attempt = tokio::time::timeout(
            self.job_timeout,
            runner.run(&session_id, &prompt),
        )
        .await;

        let (status, text, is_failure) = match attempt {
            Ok(Ok(reply)) => ("ok", reply, false),
            Ok(Err(e)) => ("failed", format!("执行失败：{e}"), true),
            Err(_) => (
                "failed",
                format!("执行超时（{} 秒）", self.job_timeout.as_secs()),
                true,
            ),
        };
        let elapsed = started.elapsed().as_millis() as u64;
        let preview_text = preview(&text);

        self.finish(id, now_ms, status, &preview_text, is_failure);
        RunOutcome {
            job_id: id.to_string(),
            status: status.to_string(),
            result: preview_text,
            elapsed_ms: elapsed,
        }
    }

    /// 收尾：写状态、累计失败、必要时自动禁用、重算下次时间。
    fn finish(&self, id: &str, now_ms: i64, status: &str, text: &str, is_failure: bool) {
        let mut disabled_now = false;
        let mut reason = String::new();
        {
            let mut map = self.lock_jobs_mut();
            let Some(job) = map.get_mut(id) else {
                return;
            };
            job.last_status = Some(status.to_string());
            job.last_result = Some(text.to_string());
            if is_failure {
                job.consecutive_failures = job.consecutive_failures.saturating_add(1);
                if job.consecutive_failures >= AUTO_DISABLE_AFTER && job.enabled {
                    job.enabled = false;
                    disabled_now = true;
                    reason = format!(
                        "连续 {} 次失败，已自动禁用。最后一次错误：{}",
                        job.consecutive_failures, text
                    );
                    job.disabled_reason = Some(reason.clone());
                }
            } else {
                job.consecutive_failures = 0;
            }
            job.recompute_next(now_ms);
        }
        self.persist();
        if disabled_now {
            warn!(id = %id, reason = %reason, "定时任务连续失败，已自动禁用");
        }
    }

    /// 启动 tick 循环，返回任务句柄。
    ///
    /// 调用方收尾时 `abort()` 它即可（与 `run_all` 里会话清理任务的
    /// 处理方式一致）。
    pub fn spawn(self: Arc<Self>, brain: Arc<crate::ingress::BrainHandle>) -> tokio::task::JoinHandle<()> {
        if !self.bind_runner(Arc::new(BrainJobRunner::new(brain))) {
            warn!("调度器已经有执行器，本次接线被忽略");
        }
        self.spawn_loop()
    }

    /// 只起循环（执行器由调用方用 [`Self::bind_runner`] 预先接好）。
    ///
    /// 拆出来是给测试用的：测试不必装一个真大脑就能验证「循环会不会
    /// 按时扫描」。
    pub fn spawn_loop(self: Arc<Self>) -> tokio::task::JoinHandle<()> {
        let secs = self.tick_seconds;
        info!(
            every_seconds = secs,
            jobs = self.len(),
            path = %self.store.path().display(),
            "定时任务调度器已启动"
        );
        tokio::spawn(async move {
            let mut tick = tokio::time::interval(Duration::from_secs(secs));
            // Delay 而不是 Burst：机器休眠后醒来，不该把漏掉的每一秒
            // 都补一次扫描（那会在一瞬间触发一串重复判定）。
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
            loop {
                tick.tick().await;
                // 上一轮扫描还没返回就跳过这一拍：扫描本身很快，慢的是
                // 任务执行 —— 而执行已经 spawn 出去了，不会拖住这里。
                if self.tick_in_flight.swap(true, Ordering::SeqCst) {
                    continue;
                }
                let now = self.clock.now_ms();
                let _ = self.tick(now);
                self.tick_in_flight.store(false, Ordering::SeqCst);
            }
        })
    }
}

/// 保证 `running` 里的 id 一定被摘掉。
struct RunningGuard {
    running: Arc<Mutex<HashSet<String>>>,
    id: String,
}

impl Drop for RunningGuard {
    fn drop(&mut self) {
        if let Ok(mut set) = self.running.lock() {
            set.remove(&self.id);
        }
    }
}

// ---------------------------------------------------------------------------
// 工具
// ---------------------------------------------------------------------------

/// 三个工具的名字。
pub const TOOL_SCHEDULE: &str = "schedule_task";
pub const TOOL_LIST: &str = "list_scheduled_tasks";
pub const TOOL_CANCEL: &str = "cancel_scheduled_task";

/// 工具定义（提示词里给模型看的那三节）。
///
/// # 为什么描述里要写「用户说……时用它」
///
/// 模型的触发条件是**语义**，不是类型。只写「创建一个定时任务」，它会在
/// 「帮我记一下明天开会」时也去建一个；写上「用户说『每天早上…』、
/// 『每隔一小时…』时用它」，把触发条件钉在用户的原话形态上。
pub fn tool_specs() -> Vec<jarvis_brain::ToolSpec> {
    use jarvis_brain::{ParamSpec, ToolKind, ToolSpec};
    vec![
        ToolSpec {
            name: TOOL_SCHEDULE.to_string(),
            description: "创建一个定时任务。用户说「每天早上…」「每隔一小时…」「每周一…」时用它。\
                          到点后会把 prompt 交给决策部执行，能力与聊天一致。"
                .to_string(),
            kind: ToolKind::Internal,
            params: vec![
                ParamSpec::required("name", "string", "任务显示名，如「每日群聊总结」"),
                ParamSpec::required(
                    "schedule",
                    "string",
                    "时间表达式：every:30m / daily:09:00 / weekly:mon,wed,fri@09:00 / monthly:1@09:00",
                ),
                ParamSpec::required(
                    "prompt",
                    "string",
                    "到点要做的事，写清目标（例：总结昨天群里聊了什么）",
                ),
                ParamSpec::optional("session_id", "string", "用哪个会话跑，缺省为该任务独立会话"),
            ],
        },
        ToolSpec {
            name: TOOL_LIST.to_string(),
            description: "列出所有定时任务及其下次执行时间。用户问「我设了哪些定时任务」时用它。"
                .to_string(),
            kind: ToolKind::Internal,
            params: vec![],
        },
        ToolSpec {
            name: TOOL_CANCEL.to_string(),
            description: "取消一个定时任务。用户说「别每天早上提醒了」时用它。".to_string(),
            kind: ToolKind::Internal,
            params: vec![ParamSpec::required(
                "id",
                "string",
                "任务 id 或显示名（两者都认）",
            )],
        },
    ]
}

/// 把三个工具注册进注册表。
///
/// 单独一个函数而不是让 `assemble` 内联三次 `register`：测试要验证
/// 「注册表里有这三个」，走同一个函数才测得到真实现。
pub fn register_tools(registry: &jarvis_brain::ToolRegistry) {
    for spec in tool_specs() {
        registry.register(spec);
    }
}

/// 三个工具的内部执行器。
///
/// 它只做一件事：把 `ToolCall` 翻译成调度器调用，再把结果写成给模型看的
/// 文本。**不做校验**（校验在 `Scheduler` 里）：校验规则只能有一份，
/// HTTP 接口与工具调用必须过同一道闸。
pub struct CronToolHandler {
    slot: CronSlot,
}

impl CronToolHandler {
    pub fn new(slot: CronSlot) -> Self {
        Self { slot }
    }
}

#[async_trait::async_trait]
impl jarvis_brain::InternalToolHandler for CronToolHandler {
    async fn handle(&self, call: &jarvis_brain::ToolCall) -> jarvis_brain::ToolOutcome {
        use jarvis_brain::ToolOutcome;

        if !matches!(call.tool.as_str(), TOOL_SCHEDULE | TOOL_LIST | TOOL_CANCEL) {
            // 不是我们的工具：交回上层（Execute 类或别的 handler）。
            return ToolOutcome::Delegate;
        }
        let Some(sched) = self.slot.get() else {
            return ToolOutcome::Failed(
                "定时任务未启用（[cron] enabled = false，或本进程没起调度器）".to_string(),
            );
        };

        match call.tool.as_str() {
            TOOL_SCHEDULE => {
                let name = match call.require("name") {
                    Ok(v) => v,
                    Err(e) => return ToolOutcome::Failed(e.to_string()),
                };
                let expr = match call.require("schedule") {
                    Ok(v) => v,
                    Err(e) => return ToolOutcome::Failed(e.to_string()),
                };
                let prompt = match call.require("prompt") {
                    Ok(v) => v,
                    Err(e) => return ToolOutcome::Failed(e.to_string()),
                };
                let session = call.arg("session_id").map(|s| s.to_string());
                match sched.add(name, expr, prompt, session) {
                    Ok(job) => ToolOutcome::Text(format!(
                        "已创建定时任务 {}（{}，{}）。下次执行：{}。用 list_scheduled_tasks 可查看全部",
                        job.id,
                        job.name,
                        job.schedule.describe(),
                        fmt_ms(job.next_run_ms)
                    )),
                    Err(e) => ToolOutcome::Failed(e),
                }
            }
            TOOL_LIST => {
                let jobs = sched.list();
                if jobs.is_empty() {
                    return ToolOutcome::Text("当前没有任何定时任务".to_string());
                }
                let mut out = format!("共 {} 个定时任务：\n", jobs.len());
                for j in jobs {
                    out.push_str(&format!(
                        "- {} [{}] {}｜{}｜下次 {}｜上次 {}\n",
                        j.id,
                        if j.enabled { "启用" } else { "已禁用" },
                        j.name,
                        j.schedule.describe(),
                        fmt_ms(j.next_run_ms),
                        j.last_status.as_deref().unwrap_or("从未执行")
                    ));
                    if let Some(reason) = &j.disabled_reason {
                        out.push_str(&format!("    禁用原因：{reason}\n"));
                    }
                }
                ToolOutcome::Text(out.trim_end().to_string())
            }
            TOOL_CANCEL => {
                let key = match call.require("id") {
                    Ok(v) => v,
                    Err(e) => return ToolOutcome::Failed(e.to_string()),
                };
                match sched.find(key) {
                    Some(job) => match sched.delete(&job.id) {
                        Some(gone) => ToolOutcome::Text(format!(
                            "已取消定时任务 {}（{}）",
                            gone.id, gone.name
                        )),
                        None => ToolOutcome::Text(format!("任务 {} 已经不在了", job.id)),
                    },
                    None => ToolOutcome::Failed(format!("没有找到定时任务：{key}")),
                }
            }
            _ => ToolOutcome::Delegate,
        }
    }

    fn handles(&self) -> &[&str] {
        &[TOOL_SCHEDULE, TOOL_LIST, TOOL_CANCEL]
    }
}

/// unix ms → `MM-DD HH:MM`（本地时区）。
///
/// 只给模型与终端看，不做 RFC3339：定时任务的人眼分辨率是分钟，
/// 多出来的秒与偏移量只会让一行日志变长。
pub fn fmt_ms(ms: i64) -> String {
    let dt = local_dt(ms);
    format!("{} {}", dt.format("%m-%d %H:%M"), dt.offset())
}

// ---------------------------------------------------------------------------
// HTTP 接口
// ---------------------------------------------------------------------------

use axum::extract::rejection::JsonRejection;
use axum::extract::{Path as AxumPath, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;

use crate::server_mode::{authorize_config, error_response, AppState};

/// 新建请求体。
#[derive(Debug, Deserialize)]
pub(crate) struct CreateBody {
    pub name: String,
    pub schedule: String,
    pub prompt: String,
    #[serde(default)]
    pub session_id: Option<String>,
    #[serde(default)]
    pub enabled: Option<bool>,
}

/// 修改请求体（全部可选，缺省 = 不动）。
///
/// `session_id` 传空串 = 清空（回到任务独立会话）。不用
/// `Option<Option<String>>` 是因为 serde 对它的 null 语义有歧义：
/// 空串是一个明确的、人和模型都写得出来的「清空」。
#[derive(Debug, Default, Deserialize)]
pub(crate) struct PatchBody {
    #[serde(default)]
    pub name: Option<String>,
    #[serde(default)]
    pub schedule: Option<String>,
    #[serde(default)]
    pub prompt: Option<String>,
    #[serde(default)]
    pub session_id: Option<String>,
    #[serde(default)]
    pub enabled: Option<bool>,
}

/// 取本进程的调度器；没启用时回 503。
fn require_scheduler(st: &AppState) -> Result<Arc<Scheduler>, Response> {
    st.deps.cron_slot.get().ok_or_else(|| {
        error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "定时任务未启用（[cron] enabled = false，或调度器未启动）",
            "cron_disabled",
        )
        .into_response()
    })
}
/// 一条任务的外部形状。
fn job_json(job: &CronJob) -> serde_json::Value {
    serde_json::json!({
        "id": job.id,
        "name": job.name,
        "schedule": job.expression,
        "description": job.schedule.describe(),
        "prompt": job.prompt,
        "session_id": job.session_id,
        "enabled": job.enabled,
        "last_run_ms": job.last_run_ms,
        "last_run_at": job.last_run_ms.map(fmt_ms),
        "last_status": job.last_status,
        "last_result": job.last_result,
        "next_run_ms": job.next_run_ms,
        "next_run_at": fmt_ms(job.next_run_ms),
        "consecutive_failures": job.consecutive_failures,
        "disabled_reason": job.disabled_reason,
    })
}

fn bad_request(msg: impl Into<String>) -> Response {
    error_response(StatusCode::BAD_REQUEST, msg, "bad_request").into_response()
}

/// `GET /v1/cron` —— 列表。
pub(crate) async fn handle_list(State(st): State<AppState>, headers: axum::http::HeaderMap) -> Response {
    if let Err(resp) = authorize_config(&st, &headers) {
        return resp;
    }
    let sched = match require_scheduler(&st) {
        Ok(s) => s,
        Err(resp) => return resp,
    };
    let jobs: Vec<serde_json::Value> = sched.list().iter().map(job_json).collect();
    Json(serde_json::json!({
        "ok": true,
        "count": jobs.len(),
        "stored_at": sched.store_path().display().to_string(),
        "jobs": jobs,
    }))
    .into_response()
}

/// `POST /v1/cron` —— 新建。
pub(crate) async fn handle_create(
    State(st): State<AppState>,
    headers: axum::http::HeaderMap,
    payload: Result<Json<CreateBody>, JsonRejection>,
) -> Response {
    if let Err(resp) = authorize_config(&st, &headers) {
        return resp;
    }
    let sched = match require_scheduler(&st) {
        Ok(s) => s,
        Err(resp) => return resp,
    };
    let Json(body) = match payload {
        Ok(v) => v,
        Err(rej) => return bad_request(format!("请求体不是合法 JSON: {rej}")),
    };
    match sched.add_with_enabled(
        &body.name,
        &body.schedule,
        &body.prompt,
        body.session_id,
        body.enabled.unwrap_or(true),
    ) {
        Ok(job) => (
            StatusCode::CREATED,
            Json(serde_json::json!({ "ok": true, "job": job_json(&job) })),
        )
            .into_response(),
        Err(e) => bad_request(e),
    }
}

/// `PATCH /v1/cron/{id}` —— 改时间 / 内容 / 启用状态。
pub(crate) async fn handle_patch(
    State(st): State<AppState>,
    headers: axum::http::HeaderMap,
    AxumPath(id): AxumPath<String>,
    payload: Result<Json<PatchBody>, JsonRejection>,
) -> Response {
    if let Err(resp) = authorize_config(&st, &headers) {
        return resp;
    }
    let sched = match require_scheduler(&st) {
        Ok(s) => s,
        Err(resp) => return resp,
    };
    let Json(body) = match payload {
        Ok(v) => v,
        Err(rej) => return bad_request(format!("请求体不是合法 JSON: {rej}")),
    };
    match sched.update(
        &id,
        body.name.as_deref(),
        body.schedule.as_deref(),
        body.prompt.as_deref(),
        body.session_id.as_deref(),
        body.enabled,
    ) {
        Ok(job) => Json(serde_json::json!({ "ok": true, "job": job_json(&job) })).into_response(),
        Err(e) => {
            // 找不到任务与「参数不合法」要分开：前者 404，后者 400。
            if e.starts_with("没有这个任务") {
                error_response(StatusCode::NOT_FOUND, e, "not_found").into_response()
            } else {
                bad_request(e)
            }
        }
    }
}

/// `DELETE /v1/cron/{id}` —— 删。
pub(crate) async fn handle_delete(
    State(st): State<AppState>,
    headers: axum::http::HeaderMap,
    AxumPath(id): AxumPath<String>,
) -> Response {
    if let Err(resp) = authorize_config(&st, &headers) {
        return resp;
    }
    let sched = match require_scheduler(&st) {
        Ok(s) => s,
        Err(resp) => return resp,
    };
    match sched.delete(&id) {
        Some(job) => Json(serde_json::json!({
            "ok": true,
            "deleted": job_json(&job),
        }))
        .into_response(),
        None => error_response(
            StatusCode::NOT_FOUND,
            format!("没有这个任务：{id}"),
            "not_found",
        )
        .into_response(),
    }
}

/// `POST /v1/cron/{id}/run` —— 立刻手动跑一次（调试用）。
///
/// 刻意**不豁免** `enabled`，也不改 `next_run_ms`：这是「现在试一下」，
/// 不是「提前完成这一轮」。否则用户手动点两下就把今天的定时额度用光了。
pub(crate) async fn handle_run(
    State(st): State<AppState>,
    headers: axum::http::HeaderMap,
    AxumPath(id): AxumPath<String>,
) -> Response {
    if let Err(resp) = authorize_config(&st, &headers) {
        return resp;
    }
    let sched = match require_scheduler(&st) {
        Ok(s) => s,
        Err(resp) => return resp,
    };
    match sched.run_now(&id).await {
        Ok(out) => Json(serde_json::json!({
            "ok": out.status == "ok",
            "job_id": out.job_id,
            "status": out.status,
            "result": out.result,
            "elapsed_ms": out.elapsed_ms,
        }))
        .into_response(),
        Err(e) => {
            if e.starts_with("没有这个任务") {
                error_response(StatusCode::NOT_FOUND, e, "not_found").into_response()
            } else {
                error_response(StatusCode::CONFLICT, e, "conflict").into_response()
            }
        }
    }
}


// ---------------------------------------------------------------------------
// 测试
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use crate::adapter_registry::ManualClock;
    use chrono::Timelike;
    use jarvis_brain::InternalToolHandler;
    use std::sync::atomic::AtomicUsize;

    /// 固定时区的测试基准：2026-06-15 10:00:00（本地）。
    ///
    /// # 为什么不用 `Local::now()`
    ///
    /// 「每天 9 点，今天已过就是明天」这类断言，一旦跑在 08:59 就会翻车。
    /// 时间必须由测试给定，否则它在 CI 上是一颗定时炸弹。
    ///
    /// 这里用 `local_at_ms` 从**本地日历**造基准，而不是写死 unix 数值 ——
    /// 后者在别的时区跑出来会是「昨天 02:00」。
    fn base_ms() -> i64 {
        let d = NaiveDate::from_ymd_opt(2026, 6, 15).expect("合法日期");
        local_at_ms(d, 10, 0, 0)
    }

    /// 手工时钟（复用适配器注册表那个，理由相同：到期规则必须真被测到）。
    fn clock_at(ms: i64) -> Arc<ManualClock> {
        Arc::new(ManualClock::new(Some(ms)))
    }

    /// 可控执行器：记调用次数、可指定成功/失败/慢/挂起。
    struct FakeRunner {
        calls: AtomicUsize,
        /// 每次调用返回什么。`Err` 模拟执行失败。
        outcome: Mutex<Result<String, String>>,
        /// 每次调用要「跑」多久（模拟 LLM 慢）。
        delay: std::time::Duration,
        /// 收到调用后先等这个信号再返回 —— 用来构造「上一轮还没跑完」
        /// 这个**确定性**场景，而不是靠 sleep 猜。
        gate: Mutex<Option<tokio::sync::oneshot::Receiver<()>>>,
        sessions: Mutex<Vec<String>>,
    }

    impl FakeRunner {
        fn ok(reply: &str) -> Arc<Self> {
            Arc::new(Self {
                calls: AtomicUsize::new(0),
                outcome: Mutex::new(Ok(reply.to_string())),
                delay: std::time::Duration::ZERO,
                gate: Mutex::new(None),
                sessions: Mutex::new(Vec::new()),
            })
        }

        fn failing(msg: &str) -> Arc<Self> {
            Arc::new(Self {
                calls: AtomicUsize::new(0),
                outcome: Mutex::new(Err(msg.to_string())),
                delay: std::time::Duration::ZERO,
                gate: Mutex::new(None),
                sessions: Mutex::new(Vec::new()),
            })
        }

        fn calls(&self) -> usize {
            self.calls.load(Ordering::SeqCst)
        }

        fn sessions(&self) -> Vec<String> {
            self.sessions.lock().unwrap().clone()
        }
    }

    #[async_trait::async_trait]
    impl JobRunner for FakeRunner {
        async fn run(&self, session_id: &str, _prompt: &str) -> anyhow::Result<String> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            self.sessions.lock().unwrap().push(session_id.to_string());
            if !self.delay.is_zero() {
                tokio::time::sleep(self.delay).await;
            }
            // 取出 gate 并等它（只等一次：第二个并发调用拿不到 gate，直接穿过）。
            let rx = self.gate.lock().unwrap().take();
            if let Some(rx) = rx {
                let _ = rx.await;
            }
            match self.outcome.lock().unwrap().clone() {
                Ok(s) => Ok(s),
                Err(e) => anyhow::bail!(e),
            }
        }
    }

    /// 临时目录（每个测试一份，避免并行时互相踩）。
    struct TempDir(PathBuf);

    impl TempDir {
        fn new(tag: &str) -> Self {
            let p = std::env::temp_dir().join(format!("nx-cron-{tag}-{}", uuid::Uuid::new_v4()));
            std::fs::create_dir_all(&p).expect("建临时目录");
            Self(p)
        }
        fn path(&self) -> &Path {
            &self.0
        }
        fn store(&self) -> CronStore {
            CronStore::new(self.0.join("cron.json"))
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    /// 造一个已接好假执行器的调度器。
    fn sched_with(
        dir: &TempDir,
        clock: Arc<ManualClock>,
        runner: Arc<FakeRunner>,
    ) -> Arc<Scheduler> {
        let s = Arc::new(Scheduler::empty(dir.store(), clock, 1, 30));
        assert!(s.bind_runner(runner), "首次接线应成功");
        s
    }

    /// 等一个后台 task 真的进入某个状态（避免 sleep 猜）。
    async fn wait_until(mut cond: impl FnMut() -> bool) -> bool {
        for _ in 0..200 {
            if cond() {
                return true;
            }
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
        cond()
    }

    // =======================================================================
    // 一、表达式解析（1~8）
    // =======================================================================

    /// 1. `every:30m` 解析成 1800 秒。
    #[test]
    fn parse_every_minutes() {
        assert_eq!(
            Schedule::parse("every:30m").unwrap(),
            Schedule::Every { secs: 1800 }
        );
    }

    /// 2. `every:2h` 解析成 7200 秒。
    #[test]
    fn parse_every_hours() {
        assert_eq!(
            Schedule::parse("every:2h").unwrap(),
            Schedule::Every { secs: 7200 }
        );
    }

    /// 3. `every:1d` 解析成 86400 秒。
    #[test]
    fn parse_every_days() {
        assert_eq!(
            Schedule::parse("every:1d").unwrap(),
            Schedule::Every { secs: 86_400 }
        );
    }

    /// 4. `daily:09:00`。
    #[test]
    fn parse_daily() {
        assert_eq!(
            Schedule::parse("daily:09:00").unwrap(),
            Schedule::Daily { hour: 9, minute: 0 }
        );
    }

    /// 5. `weekly:mon,wed,fri@09:00`。
    #[test]
    fn parse_weekly() {
        assert_eq!(
            Schedule::parse("weekly:mon,wed,fri@09:00").unwrap(),
            Schedule::Weekly {
                days: vec![Weekday::Mon, Weekday::Wed, Weekday::Fri],
                hour: 9,
                minute: 0,
            }
        );
    }

    /// 6. 非法表达式：错误信息必须**列出支持什么**，否则用户不知道该怎么改。
    #[test]
    fn parse_unknown_reports_supported_forms() {
        for bad in [
            "",
            "0 9 * * 1-5",
            "hourly",
            "every",
            "daily",
            "weekly:xyz@09:00",
        ] {
            let err = Schedule::parse(bad).err().expect("应被拒");
            assert!(err.contains("every:"), "错误里应列出 every 写法: {err}");
            assert!(err.contains("daily:"), "错误里应列出 daily 写法: {err}");
            assert!(err.contains("weekly:"), "错误里应列出 weekly 写法: {err}");
            assert!(err.contains("monthly:"), "错误里应列出 monthly 写法: {err}");
        }
    }

    /// 7. 非法小时被拒（`daily:25:00`）。
    #[test]
    fn parse_rejects_bad_hour() {
        let err = Schedule::parse("daily:25:00").err().expect("应被拒");
        assert!(err.contains("小时"), "应说清是小时越界: {err}");
        assert!(Schedule::parse("daily:09:60").is_err(), "分钟 60 也该被拒");
    }

    /// 8. 零间隔被拒（`every:0m` 是死循环，不是意图）。
    #[test]
    fn parse_rejects_zero_interval() {
        let err = Schedule::parse("every:0m").err().expect("应被拒");
        assert!(err.contains("0"), "应说清是间隔为 0: {err}");
        assert!(Schedule::parse("every:0s").is_err());
    }

    /// 8b. 表达式回显是「规范写法」，且能重新解析（往返稳定）。
    #[test]
    fn expression_roundtrip() {
        for raw in [
            "every:30m",
            "every:2h",
            "every:1d",
            "every:45s",
            "daily:09:00",
            "weekly:mon,wed,fri@09:00",
            "monthly:1@09:00",
        ] {
            let s = Schedule::parse(raw).unwrap();
            assert_eq!(s.to_expr(), raw, "规范写法应与输入一致");
            let again = Schedule::parse(&s.to_expr()).unwrap();
            assert_eq!(again, s, "重新解析应得到同一个表达式");
        }
    }

    /// 8c. `monthly` 的边界：0 号与 32 号被拒。
    #[test]
    fn parse_monthly_bounds() {
        assert!(Schedule::parse("monthly:1@00:00").is_ok());
        assert!(Schedule::parse("monthly:31@23:59").is_ok());
        assert!(Schedule::parse("monthly:0@09:00").is_err());
        assert!(Schedule::parse("monthly:32@09:00").is_err());
    }

    // =======================================================================
    // 二、下次时间计算（9~13）
    // =======================================================================

    /// 9. `every` 从给定时刻往后推 N 秒。
    #[test]
    fn next_every_adds_interval() {
        let s = Schedule::Every { secs: 1800 };
        assert_eq!(s.next_after(0), 1_800_000);
        assert_eq!(s.next_after(1_000), 1_801_000);
    }

    /// 10. `daily` 今天还没到 → 今天。
    #[test]
    fn next_daily_today_when_not_yet() {
        // 基准是 10:00 本地；用 23:00 测「今天还没到」。
        let s = Schedule::Daily { hour: 23, minute: 0 };
        let next = s.next_after(base_ms());
        let dt = local_dt(next);
        assert_eq!(
            dt.date_naive(),
            NaiveDate::from_ymd_opt(2026, 6, 15).unwrap(),
            "应落在今天"
        );
        assert_eq!((dt.hour(), dt.minute()), (23, 0));
        assert!(next > base_ms());
    }

    /// 11. `daily` 今天已过 → 明天。
    #[test]
    fn next_daily_tomorrow_when_passed() {
        let s = Schedule::Daily { hour: 9, minute: 0 };
        let next = s.next_after(base_ms());
        let dt = local_dt(next);
        assert_eq!(
            dt.date_naive(),
            NaiveDate::from_ymd_opt(2026, 6, 16).unwrap(),
            "应落到明天"
        );
        assert_eq!((dt.hour(), dt.minute()), (9, 0));
    }

    /// 11b. 恰好等于基准时刻时，必须给「明天」而不是同一毫秒
    /// （否则调度器会在同一毫秒内反复判定到期）。
    #[test]
    fn next_daily_is_strictly_after() {
        let d = NaiveDate::from_ymd_opt(2026, 6, 15).unwrap();
        let exactly_nine = local_at_ms(d, 9, 0, 0);
        let s = Schedule::Daily { hour: 9, minute: 0 };
        let next = s.next_after(exactly_nine);
        assert!(next > exactly_nine, "必须严格晚于基准");
        assert_eq!(
            local_dt(next).date_naive(),
            NaiveDate::from_ymd_opt(2026, 6, 16).unwrap()
        );
    }

    /// 12. `weekly` 找到下一个匹配的星期。
    #[test]
    fn next_weekly_finds_next_matching_day() {
        // 2026-06-15 是周一。要求周三 09:00 → 应是 06-17。
        assert_eq!(
            NaiveDate::from_ymd_opt(2026, 6, 15).unwrap().weekday(),
            chrono::Weekday::Mon
        );
        let s = Schedule::Weekly {
            days: vec![Weekday::Wed],
            hour: 9,
            minute: 0,
        };
        let next = s.next_after(base_ms());
        let dt = local_dt(next);
        assert_eq!(
            dt.date_naive(),
            NaiveDate::from_ymd_opt(2026, 6, 17).unwrap()
        );
        assert_eq!(dt.weekday(), chrono::Weekday::Wed);
    }

    /// 13. `weekly` 同一天但时间已过 → 下周。
    #[test]
    fn next_weekly_next_week_when_time_passed() {
        let s = Schedule::Weekly {
            days: vec![Weekday::Mon],
            hour: 9,
            minute: 0,
        };
        let next = s.next_after(base_ms());
        let dt = local_dt(next);
        assert_eq!(
            dt.date_naive(),
            NaiveDate::from_ymd_opt(2026, 6, 22).unwrap()
        );
        assert_eq!(dt.weekday(), chrono::Weekday::Mon);
    }

    /// 13b. `monthly:31` 在 2 月收敛到当月最后一天（不跳过这个月）。
    #[test]
    fn next_monthly_clamps_to_month_end() {
        let jan31 = local_at_ms(
            NaiveDate::from_ymd_opt(2026, 1, 31).unwrap(),
            12,
            0,
            0,
        );
        let s = Schedule::Monthly {
            day: 31,
            hour: 9,
            minute: 0,
        };
        let next = s.next_after(jan31);
        assert_eq!(
            local_dt(next).date_naive(),
            NaiveDate::from_ymd_opt(2026, 2, 28).unwrap(),
            "2026 非闰年，应收敛到 2/28"
        );
    }

    /// 13c. `monthly` 当天时间已过 → 下个月。
    #[test]
    fn next_monthly_rolls_to_next_month() {
        let d = NaiveDate::from_ymd_opt(2026, 6, 15).unwrap();
        let after = local_at_ms(d, 12, 0, 0);
        let s = Schedule::Monthly {
            day: 15,
            hour: 9,
            minute: 0,
        };
        let next = s.next_after(after);
        assert_eq!(
            local_dt(next).date_naive(),
            NaiveDate::from_ymd_opt(2026, 7, 15).unwrap()
        );
    }

    // =======================================================================
    // 三、调度（14~22）
    // =======================================================================

    /// 14. 到点任务被执行。
    #[tokio::test]
    async fn due_job_runs() {
        let dir = TempDir::new("due");
        let clock = clock_at(base_ms());
        let runner = FakeRunner::ok("干完了");
        let sched = sched_with(&dir, clock.clone(), runner.clone());

        let job = sched.add("早报", "daily:09:00", "总结昨天的群聊", None).unwrap();
        assert!(
            !sched
                .tick(clock.now_ms())
                .started
                .iter()
                .any(|(id, _)| *id == job.id),
            "没到点不该跑"
        );

        let at = job.next_run_ms;
        clock.advance(at - clock.now_ms());
        let out = sched.tick(at);
        assert_eq!(out.started.len(), 1, "到点应启动一个");
        let (id, handle) = out.started.into_iter().next().unwrap();
        assert_eq!(id, job.id);
        handle.await.unwrap();

        assert_eq!(runner.calls(), 1);
        assert_eq!(
            sched.get(&job.id).unwrap().last_status.as_deref(),
            Some("ok")
        );
        assert_eq!(
            sched.get(&job.id).unwrap().last_result.as_deref(),
            Some("干完了")
        );
    }

    /// 15. 没到点不执行。
    #[tokio::test]
    async fn not_due_does_not_run() {
        let dir = TempDir::new("notdue");
        let clock = clock_at(base_ms());
        let runner = FakeRunner::ok("不该跑");
        let sched = sched_with(&dir, clock.clone(), runner.clone());
        sched.add("早报", "daily:09:00", "x", None).unwrap();

        let out = sched.tick(clock.now_ms());
        assert!(out.started.is_empty());
        assert!(out.skipped.is_empty());
        assert_eq!(runner.calls(), 0);
    }

    /// 16 + 17. 任务在跑时下一轮被跳过，且 `last_status = "skipped"`。
    ///
    /// 用 oneshot 闸门把第一轮**钉住**，而不是 `sleep` 后祈祷它还没跑完。
    #[tokio::test]
    async fn overlapping_run_is_skipped() {
        let dir = TempDir::new("overlap");
        let clock = clock_at(base_ms());
        let runner = FakeRunner::ok("第一轮");
        let (tx, rx) = tokio::sync::oneshot::channel();
        *runner.gate.lock().unwrap() = Some(rx);
        let sched = sched_with(&dir, clock.clone(), runner.clone());

        // every:1m，从 base 出发 → 下次 = base + 60s。
        let job = sched.add("每分钟", "every:1m", "ping", None).unwrap();
        let t1 = job.next_run_ms;
        clock.advance(t1 - clock.now_ms());

        let first = sched.tick(t1);
        assert_eq!(first.started.len(), 1);
        let (_, handle) = first.started.into_iter().next().unwrap();

        // 等它真的进入「正在跑」（后台 task 需要一拍才能拿到锁）。
        let watched = sched.clone();
        let id = job.id.clone();
        assert!(
            wait_until(move || watched.is_running(&id)).await,
            "第一轮应处于运行中"
        );

        // 拨到下一轮：因为还在跑，这一轮必须被跳过。
        let t2 = t1 + 60_000;
        let second = sched.tick(t2);
        assert!(second.started.is_empty(), "不该并行启动第二个");
        assert_eq!(second.skipped, vec![job.id.clone()]);

        let after_skip = sched.get(&job.id).unwrap();
        assert_eq!(
            after_skip.last_status.as_deref(),
            Some("skipped"),
            "跳过必须留痕"
        );
        assert_eq!(runner.calls(), 1, "执行器只被调了一次");

        // 放行第一轮，等它收尾。
        let _ = tx.send(());
        handle.await.unwrap();
        assert!(!sched.is_running(&job.id), "跑完必须从 running 摘掉");
    }

    /// 18. 成功后 `last_status = "ok"`，失败计数归零。
    #[tokio::test]
    async fn success_records_ok_and_resets_failures() {
        let dir = TempDir::new("ok");
        let clock = clock_at(base_ms());
        let runner = FakeRunner::ok("成功");
        let sched = sched_with(&dir, clock.clone(), runner);
        let job = sched.add("t", "every:1m", "p", None).unwrap();
        {
            let mut map = sched.lock_jobs_mut();
            map.get_mut(&job.id).unwrap().consecutive_failures = 2;
        }

        let at = job.next_run_ms;
        let out = sched.tick(at);
        out.started.into_iter().next().unwrap().1.await.unwrap();

        let got = sched.get(&job.id).unwrap();
        assert_eq!(got.last_status.as_deref(), Some("ok"));
        assert_eq!(got.consecutive_failures, 0, "成功应清零失败计数");
        assert!(got.last_run_ms.is_some(), "应记下开始时间");
        assert!(got.next_run_ms > at, "应推进下次时间");
    }

    /// 19. 失败后 `last_status = "failed"` 且计数 +1。
    #[tokio::test]
    async fn failure_records_failed_and_counts() {
        let dir = TempDir::new("fail");
        let clock = clock_at(base_ms());
        let runner = FakeRunner::failing("模型超时");
        let sched = sched_with(&dir, clock.clone(), runner);
        let job = sched.add("t", "every:1m", "p", None).unwrap();

        let at = job.next_run_ms;
        let out = sched.tick(at);
        out.started.into_iter().next().unwrap().1.await.unwrap();

        let got = sched.get(&job.id).unwrap();
        assert_eq!(got.last_status.as_deref(), Some("failed"));
        assert_eq!(got.consecutive_failures, 1);
        assert!(
            got.last_result.as_deref().unwrap().contains("模型超时"),
            "错误原因应被记下: {:?}",
            got.last_result
        );
    }

    /// 20 + 21. 连续失败 5 次自动禁用，且**原因被记录**。
    #[tokio::test]
    async fn five_failures_disable_and_record_reason() {
        let dir = TempDir::new("autodisable");
        let clock = clock_at(base_ms());
        let runner = FakeRunner::failing("会话已删除");
        let sched = sched_with(&dir, clock.clone(), runner);
        let job = sched.add("坏任务", "every:1m", "p", None).unwrap();

        let mut at = job.next_run_ms;
        for i in 1..=AUTO_DISABLE_AFTER {
            let out = sched.tick(at);
            assert_eq!(out.started.len(), 1, "第 {i} 次应启动");
            out.started.into_iter().next().unwrap().1.await.unwrap();
            let got = sched.get(&job.id).unwrap();
            assert_eq!(got.consecutive_failures, i, "第 {i} 次失败后计数应为 {i}");
            at = got.next_run_ms;
        }

        let got = sched.get(&job.id).unwrap();
        assert!(!got.enabled, "5 次失败后必须自动禁用");
        let reason = got.disabled_reason.expect("必须记录禁用原因");
        assert!(reason.contains("连续 5 次失败"), "原因要说清次数: {reason}");
        assert!(reason.contains("会话已删除"), "原因要带最后一次错误: {reason}");
    }

    /// 22. 禁用的任务不再执行（也不会继续累计失败）。
    #[tokio::test]
    async fn disabled_job_never_runs() {
        let dir = TempDir::new("disabled");
        let clock = clock_at(base_ms());
        let runner = FakeRunner::ok("不该跑");
        let sched = sched_with(&dir, clock.clone(), runner.clone());
        let job = sched.add("t", "every:1m", "p", None).unwrap();
        sched
            .update(&job.id, None, None, None, None, Some(false))
            .unwrap();

        let after = sched.get(&job.id).unwrap();
        let out = sched.tick(after.next_run_ms + 600_000);
        assert!(out.started.is_empty(), "禁用的任务不该启动");
        assert!(out.skipped.is_empty(), "禁用的任务也不该记跳过");
        assert_eq!(runner.calls(), 0);
    }

    /// 22b. 重新启用会清掉失败计数与禁用原因，并按**现在**重算下次时间。
    #[test]
    fn reenable_clears_failures_and_recomputes() {
        let dir = TempDir::new("reenable");
        let clock = clock_at(base_ms());
        let sched = sched_with(&dir, clock.clone(), FakeRunner::ok("x"));
        let job = sched.add("t", "every:1m", "p", None).unwrap();
        {
            let mut map = sched.lock_jobs_mut();
            let j = map.get_mut(&job.id).unwrap();
            j.enabled = false;
            j.consecutive_failures = 5;
            j.disabled_reason = Some("连续 5 次失败".into());
            j.next_run_ms = 1; // 一个「早就该跑」的旧值
        }

        let got = sched
            .update(&job.id, None, None, None, None, Some(true))
            .unwrap();
        assert!(got.enabled);
        assert_eq!(got.consecutive_failures, 0);
        assert!(got.disabled_reason.is_none());
        assert!(
            got.next_run_ms > clock.now_ms(),
            "重新启用必须从现在重算，不能沿用旧的下次时间"
        );
    }

    // =======================================================================
    // 四、持久化（23~26）
    // =======================================================================

    /// 23. 写入后能读回（含全部字段）。
    #[test]
    fn store_roundtrip() {
        let dir = TempDir::new("roundtrip");
        let clock = clock_at(base_ms());
        let sched = sched_with(&dir, clock, FakeRunner::ok("x"));
        let created = sched
            .add(
                "每日简报",
                "weekly:mon,wed@08:30",
                "读三篇文章",
                Some("main".into()),
            )
            .unwrap();

        // 换一个 Store 从盘上读（模拟进程重启）。
        let reloaded = dir.store().load().expect("应能读回");
        assert_eq!(reloaded.len(), 1);
        let got = &reloaded[0];
        assert_eq!(got.id, created.id);
        assert_eq!(got.name, "每日简报");
        assert_eq!(got.prompt, "读三篇文章");
        assert_eq!(got.session_id.as_deref(), Some("main"));
        assert_eq!(got.expression, "weekly:mon,wed@08:30");
        assert_eq!(got.schedule, created.schedule);
        assert_eq!(got.next_run_ms, created.next_run_ms);
        assert!(got.enabled);
    }

    /// 24. 文件不存在时返回空列表（不是错误）。
    #[test]
    fn store_missing_file_is_empty() {
        let dir = TempDir::new("missing");
        let store = CronStore::new(dir.path().join("nope.json"));
        assert_eq!(store.load().expect("缺文件不该报错"), Vec::new());
    }

    /// 24b. 空文件（被截断到 0 字节）也当空表 —— 没有内容就没有可丢的。
    #[test]
    fn store_empty_file_is_empty() {
        let dir = TempDir::new("emptyfile");
        let p = dir.path().join("cron.json");
        std::fs::write(&p, b"").unwrap();
        assert_eq!(CronStore::new(&p).load().unwrap(), Vec::new());
    }

    /// 25. 文件损坏时给出**明确错误**（带路径与原因），不当空表静默清空。
    #[test]
    fn store_corrupt_file_reports_error() {
        let dir = TempDir::new("corrupt");
        let p = dir.path().join("cron.json");
        std::fs::write(&p, b"{ this is not json ").unwrap();
        let err = CronStore::new(&p).load().err().expect("损坏必须报错");
        assert!(err.contains("格式错误"), "要说清是格式问题: {err}");
        assert!(err.contains("cron.json"), "要带上路径: {err}");
        // 文件内容在读取失败后必须**原样保留**（用户还能去看、去改）。
        let raw = std::fs::read_to_string(&p).unwrap();
        assert!(raw.contains("this is not json"));
    }

    /// 25b. 版本比本程序新时拒绝（而不是按旧结构误读）。
    #[test]
    fn store_rejects_future_version() {
        let dir = TempDir::new("future");
        let p = dir.path().join("cron.json");
        std::fs::write(&p, br#"{"version":99,"jobs":[]}"#).unwrap();
        let err = CronStore::new(&p).load().err().expect("高版本应被拒");
        assert!(err.contains("版本"), "要说清是版本问题: {err}");
    }

    /// 26. 原子写：不要留下半个文件。
    ///
    /// 验证的是**机制**：
    /// 1. 先写 `.tmp` 再 rename，目标文件在替换前一直是完整旧内容；
    /// 2. 成功之后不留 `.tmp`（残留会让下次 rename 命中旧数据）。
    #[test]
    fn store_write_is_atomic() {
        let dir = TempDir::new("atomic");
        let store = dir.store();
        let sched = sched_with(&dir, clock_at(base_ms()), FakeRunner::ok("x"));

        sched.add("旧任务", "every:1h", "old", None).unwrap();
        let before = std::fs::read_to_string(store.path()).unwrap();

        sched.add("新任务", "every:2h", "new", None).unwrap();
        let after = std::fs::read_to_string(store.path()).unwrap();
        assert_ne!(before, after, "应真的写了新内容");
        let parsed: serde_json::Value =
            serde_json::from_str(&after).expect("目标文件必须始终可解析");
        assert_eq!(parsed["jobs"].as_array().unwrap().len(), 2);
        assert!(
            !store.tmp_path().exists(),
            "成功写入后不该留下 .tmp：{}",
            store.tmp_path().display()
        );
    }

    /// 26b. 目录不存在时自动创建（`--data-dir` 指向新目录的首次写入）。
    #[test]
    fn store_creates_parent_dir() {
        let dir = TempDir::new("mkdir");
        let nested = dir.path().join("a").join("b").join("cron.json");
        let store = CronStore::new(&nested);
        store.save(&[]).expect("应自动创建父目录");
        assert!(nested.exists());
    }

    // =======================================================================
    // 五、工具与接口（27~30）
    // =======================================================================

    /// 27. `schedule_task` 在注册表里（三个都在）。
    #[test]
    fn tools_are_registered() {
        let reg = jarvis_brain::ToolRegistry::with_builtins();
        register_tools(&reg);
        for name in [TOOL_SCHEDULE, TOOL_LIST, TOOL_CANCEL] {
            let spec = reg.get(name).unwrap_or_else(|| panic!("{name} 应在注册表里"));
            assert_eq!(
                spec.kind,
                jarvis_brain::ToolKind::Internal,
                "{name} 应是内部工具"
            );
        }
        assert!(reg.get("run_command").is_some(), "内置工具应仍在");
    }

    /// 28. 三个工具的描述含关键词（模型靠它决定何时调用）。
    #[test]
    fn tool_descriptions_carry_keywords() {
        let specs = tool_specs();
        let by_name = |n: &str| specs.iter().find(|s| s.name == n).unwrap();
        let sched = by_name(TOOL_SCHEDULE);
        assert!(
            sched.description.contains("每天"),
            "要提「每天早上」这类触发语"
        );
        assert!(sched.description.contains("每隔"), "要提「每隔一小时」");
        let names: Vec<&str> = sched.params.iter().map(|p| p.name.as_str()).collect();
        assert_eq!(names, vec!["name", "schedule", "prompt", "session_id"]);
        let schedule_param = sched.params.iter().find(|p| p.name == "schedule").unwrap();
        assert!(schedule_param.required, "schedule 必填");
        assert!(
            schedule_param.description.contains("daily:"),
            "参数说明要举例子"
        );

        assert!(by_name(TOOL_LIST).description.contains("下次执行"));
        assert!(by_name(TOOL_CANCEL).description.contains("取消"));
    }

    /// 29. 五个端点在路由表里，且方法对得上。
    ///
    /// 走真路由 `oneshot`：只查字符串等于没测方法绑定（`get` 写成 `post`
    /// 也能过）。
    #[tokio::test]
    async fn five_endpoints_are_mounted() {
        use axum::body::Body;
        use axum::http::Request;
        use tower::ServiceExt;

        let llm = crate::server_mode::tests::MockLlm::start().await;
        let deps = crate::server_mode::tests::test_deps(&llm);
        let app = crate::server_mode::router(crate::server_mode::AppState::for_test(
            deps,
            Arc::new(crate::server_mode::Sessions::new(
                4,
                crate::server_mode::IDLE_TTL_MS,
            )),
        ));

        let cases = [
            ("GET", "/v1/cron"),
            ("POST", "/v1/cron"),
            ("PATCH", "/v1/cron/x"),
            ("DELETE", "/v1/cron/x"),
            ("POST", "/v1/cron/x/run"),
        ];
        for (method, uri) in cases {
            let req = Request::builder()
                .method(method)
                .uri(uri)
                .header("content-type", "application/json")
                .body(Body::empty())
                .unwrap();
            let resp = app.clone().oneshot(req).await.unwrap();
            assert_ne!(
                resp.status(),
                axum::http::StatusCode::METHOD_NOT_ALLOWED,
                "{method} {uri} 应已挂载（405 = 路由没挂或方法写错）"
            );
            assert_ne!(
                resp.status(),
                axum::http::StatusCode::NOT_FOUND,
                "{method} {uri} 应已挂载（404 = 路径不对）"
            );
        }
    }

    /// 29b. 未启用定时任务时接口回 503 并说清原因（不是空列表）。
    #[tokio::test]
    async fn disabled_cron_reports_503() {
        use axum::body::Body;
        use axum::http::Request;
        use tower::ServiceExt;

        let llm = crate::server_mode::tests::MockLlm::start().await;
        let deps = crate::server_mode::tests::test_deps(&llm);
        // 测试 deps 的插座是空的 —— 就是「[cron] enabled = false」的形态。
        let app = crate::server_mode::router(crate::server_mode::AppState::for_test(
            deps,
            Arc::new(crate::server_mode::Sessions::new(
                4,
                crate::server_mode::IDLE_TTL_MS,
            )),
        ));
        let resp = app
            .oneshot(Request::builder().uri("/v1/cron").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(resp.status(), axum::http::StatusCode::SERVICE_UNAVAILABLE);
    }

    /// 29c. 启用时：POST 建、GET 列、PATCH 改、DELETE 删，全链路。
    #[tokio::test]
    async fn endpoints_full_cycle() {
        use axum::body::Body;
        use axum::http::Request;
        use tower::ServiceExt;

        let dir = TempDir::new("http");
        let clock = clock_at(base_ms());
        let sched = sched_with(&dir, clock, FakeRunner::ok("跑过了"));

        let llm = crate::server_mode::tests::MockLlm::start().await;
        let mut deps = crate::server_mode::tests::test_deps(&llm);
        let deps_mut = Arc::get_mut(&mut deps).expect("独占");
        deps_mut.cron_slot.set(sched.clone());
        let app = crate::server_mode::router(crate::server_mode::AppState::for_test(
            deps,
            Arc::new(crate::server_mode::Sessions::new(
                4,
                crate::server_mode::IDLE_TTL_MS,
            )),
        ));

        // POST
        let body = serde_json::json!({
            "name": "早报", "schedule": "daily:09:00", "prompt": "总结群聊"
        })
        .to_string();
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/v1/cron")
                    .header("content-type", "application/json")
                    .body(Body::from(body))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), axum::http::StatusCode::CREATED);
        let job = sched.list().into_iter().next().expect("应有任务");

        // GET
        let resp = app
            .clone()
            .oneshot(Request::builder().uri("/v1/cron").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(resp.status(), axum::http::StatusCode::OK);

        // PATCH
        let patch = serde_json::json!({"schedule": "daily:10:30"}).to_string();
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("PATCH")
                    .uri(format!("/v1/cron/{}", job.id))
                    .header("content-type", "application/json")
                    .body(Body::from(patch))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), axum::http::StatusCode::OK);
        assert_eq!(sched.get(&job.id).unwrap().expression, "daily:10:30");

        // DELETE
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("DELETE")
                    .uri(format!("/v1/cron/{}", job.id))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), axum::http::StatusCode::OK);
        assert!(sched.is_empty());
    }

    /// 30. 手动 run 一次：真的执行、状态写回，且**不**改下次时间。
    #[tokio::test]
    async fn manual_run_executes_once() {
        let dir = TempDir::new("manual");
        let clock = clock_at(base_ms());
        let runner = FakeRunner::ok("手动跑的结果");
        let sched = sched_with(&dir, clock.clone(), runner.clone());
        let job = sched.add("t", "daily:09:00", "做点事", None).unwrap();
        let next_before = job.next_run_ms;

        let out = sched.run_now(&job.id).await.expect("手动跑应成功");
        assert_eq!(out.status, "ok");
        assert_eq!(out.result, "手动跑的结果");
        assert_eq!(runner.calls(), 1);

        let got = sched.get(&job.id).unwrap();
        assert_eq!(got.last_status.as_deref(), Some("ok"));
        assert_eq!(
            got.next_run_ms, next_before,
            "手动跑不该提前消耗这一轮（下次时间不变）"
        );
    }

    /// 30b. 手动 run 不存在的任务 → 明确错误。
    #[tokio::test]
    async fn manual_run_unknown_job_errors() {
        let dir = TempDir::new("manual404");
        let sched = sched_with(&dir, clock_at(base_ms()), FakeRunner::ok("x"));
        let err = sched.run_now("cron-nope").await.err().expect("应报错");
        assert!(err.contains("没有这个任务"), "{err}");
    }

    /// 30c. 工具调用：create → list → cancel 三步都真的落到调度器。
    #[tokio::test]
    async fn tool_handler_creates_lists_cancels() {
        let dir = TempDir::new("tools");
        let clock = clock_at(base_ms());
        let sched = sched_with(&dir, clock, FakeRunner::ok("x"));
        let slot = CronSlot::new();
        assert!(slot.set(sched.clone()));
        let handler = CronToolHandler::new(slot);

        // create
        let mut args = HashMap::new();
        args.insert("name".to_string(), "工具建的任务".to_string());
        args.insert("schedule".to_string(), "every:2h".to_string());
        args.insert("prompt".to_string(), "看看磁盘".to_string());
        let out = handler
            .handle(&jarvis_brain::ToolCall {
                tool: TOOL_SCHEDULE.to_string(),
                args,
            })
            .await;
        let text = match out {
            jarvis_brain::ToolOutcome::Text(t) => t,
            other => panic!("应成功: {other:?}"),
        };
        assert!(text.contains("已创建"), "{text}");
        assert_eq!(sched.len(), 1);

        // list
        let out = handler
            .handle(&jarvis_brain::ToolCall {
                tool: TOOL_LIST.to_string(),
                args: HashMap::new(),
            })
            .await;
        let text = match out {
            jarvis_brain::ToolOutcome::Text(t) => t,
            other => panic!("应成功: {other:?}"),
        };
        assert!(text.contains("工具建的任务"), "{text}");
        assert!(text.contains("每 2 小时"), "应展示人话时间: {text}");

        // cancel（按名字）
        let mut args = HashMap::new();
        args.insert("id".to_string(), "工具建的任务".to_string());
        let out = handler
            .handle(&jarvis_brain::ToolCall {
                tool: TOOL_CANCEL.to_string(),
                args,
            })
            .await;
        assert!(matches!(out, jarvis_brain::ToolOutcome::Text(_)));
        assert!(sched.is_empty());
    }

    /// 30d. 未接线时工具如实回「未启用」，不假装成功。
    #[tokio::test]
    async fn tool_handler_without_scheduler_reports_disabled() {
        let handler = CronToolHandler::new(CronSlot::new());
        let mut args = HashMap::new();
        args.insert("name".to_string(), "x".to_string());
        args.insert("schedule".to_string(), "every:1h".to_string());
        args.insert("prompt".to_string(), "y".to_string());
        let out = handler
            .handle(&jarvis_brain::ToolCall {
                tool: TOOL_SCHEDULE.to_string(),
                args,
            })
            .await;
        match out {
            jarvis_brain::ToolOutcome::Failed(e) => assert!(e.contains("未启用"), "{e}"),
            other => panic!("应报未启用: {other:?}"),
        }
    }

    /// 30e. 非本 handler 的工具名交回上层（不能把 `run_command` 吞掉）。
    #[tokio::test]
    async fn tool_handler_ignores_other_tools() {
        let handler = CronToolHandler::new(CronSlot::new());
        let out = handler
            .handle(&jarvis_brain::ToolCall {
                tool: "run_command".to_string(),
                args: HashMap::new(),
            })
            .await;
        assert!(matches!(out, jarvis_brain::ToolOutcome::Delegate));
        assert_eq!(
            handler.handles(),
            &[TOOL_SCHEDULE, TOOL_LIST, TOOL_CANCEL]
        );
    }

    // =======================================================================
    // 六、边界（31~35）
    // =======================================================================

    /// 31. 空 prompt 被拒（也拒只有空白）。
    #[test]
    fn empty_prompt_rejected() {
        let dir = TempDir::new("emptyprompt");
        let sched = sched_with(&dir, clock_at(base_ms()), FakeRunner::ok("x"));
        for bad in ["", "   ", "\n\t "] {
            let err = sched.add("t", "every:1h", bad, None).err().expect("应被拒");
            assert!(err.contains("prompt"), "应说清是哪个字段: {err}");
        }
        assert!(sched.is_empty(), "被拒的任务不该留在表里");
        assert!(
            sched.add("  ", "every:1h", "p", None).is_err(),
            "空名字同理"
        );
    }

    /// 32. 任务数上限（防滥用）。
    #[test]
    fn job_count_is_capped() {
        let dir = TempDir::new("cap");
        let sched = sched_with(&dir, clock_at(base_ms()), FakeRunner::ok("x"));
        for i in 0..MAX_JOBS {
            sched
                .add(&format!("t{i}"), "every:1h", "p", None)
                .unwrap_or_else(|e| panic!("第 {i} 个应成功: {e}"));
        }
        assert_eq!(sched.len(), MAX_JOBS);
        let err = sched
            .add("overflow", "every:1h", "p", None)
            .err()
            .expect("应被拒");
        assert!(err.contains("上限"), "应说清是数量上限: {err}");
        assert_eq!(sched.len(), MAX_JOBS, "超限的请求不该改变表");
    }

    /// 33. 时钟回拨（系统时间倒退）不导致重复执行。
    ///
    /// 场景：任务在 T 跑过一次，时钟倒退到 T-10 分钟。
    #[tokio::test]
    async fn clock_rollback_does_not_rerun() {
        let dir = TempDir::new("rollback");
        let clock = clock_at(base_ms());
        let runner = FakeRunner::ok("跑过了");
        let sched = sched_with(&dir, clock.clone(), runner.clone());
        let job = sched.add("t", "every:1h", "p", None).unwrap();
        let at = job.next_run_ms;

        let out = sched.tick(at);
        out.started.into_iter().next().unwrap().1.await.unwrap();
        assert_eq!(runner.calls(), 1);
        let after = sched.get(&job.id).unwrap();
        assert_eq!(after.last_run_ms, Some(at));

        // 时钟回拨到执行前 10 分钟：既不「到点」，也不该因为 last_run 而重跑。
        let back = at - 600_000;
        let out = sched.tick(back);
        assert!(out.started.is_empty(), "回拨期间不该执行");
        assert_eq!(runner.calls(), 1);

        // 更狠的一档：正好回到上一轮的计划时间。只判 `now >= next_run_ms`
        // 的实现会在某些形态下重复触发；加上 `now > last_run_ms` 之后不满足。
        let out = sched.tick(at);
        assert!(out.started.is_empty(), "同一毫秒不该重复执行");
        assert_eq!(runner.calls(), 1, "总调用次数必须仍是 1");
    }

    /// 33b. `is_due_at` 的三条判据各自生效。
    #[test]
    fn due_requires_enabled_time_and_progress() {
        let mut job = CronJob::new("i", "n", Schedule::Every { secs: 60 }, "p", None, 0);
        job.next_run_ms = 1_000;
        assert!(!job.is_due_at(999), "未到点");
        assert!(job.is_due_at(1_000), "到点");
        job.last_run_ms = Some(1_000);
        assert!(!job.is_due_at(1_000), "同一时刻不该重复");
        assert!(job.is_due_at(1_001), "晚一毫秒应可以");
        job.enabled = false;
        assert!(!job.is_due_at(9_999), "禁用即不 due");
    }

    /// 34. 时区处理：用**本地时区**，不是 UTC。
    ///
    /// 判据：`daily:09:00` 算出来的时刻，本地读出来必须是 09:00；而它的
    /// UTC 小时应当等于「本地 9 点减偏移」。两者相等就说明实现其实按 UTC
    /// 算了（只在 UTC±0 成立）—— 那种实现在 +08:00 会让任务下午五点跑。
    #[test]
    fn schedule_uses_local_timezone_not_utc() {
        let next = Schedule::Daily { hour: 9, minute: 0 }.next_after(base_ms());
        let local = local_dt(next);
        assert_eq!(
            (local.hour(), local.minute()),
            (9, 0),
            "本地时间必须是 09:00（这是用户手表上的时间）"
        );
        let utc = Utc.timestamp_millis_opt(next).single().unwrap();
        let offset_hours = local.offset().fix().local_minus_utc() / 3600;
        assert_eq!(
            utc.hour() as i32,
            (9 - offset_hours).rem_euclid(24),
            "UTC 小时应等于本地 9 点减时区偏移（否则说明按 UTC 算了）"
        );
    }

    /// 34b. `every` 是绝对间隔，与时区无关。
    #[test]
    fn every_is_absolute_interval() {
        let s = Schedule::Every { secs: 3600 };
        assert_eq!(s.next_after(0), 3_600_000);
        assert_eq!(s.next_after(12_345) - 12_345, 3_600_000);
    }

    /// 35. 任务 id 唯一（批量创建不撞号）。
    #[test]
    fn job_ids_are_unique() {
        let dir = TempDir::new("ids");
        let sched = sched_with(&dir, clock_at(base_ms()), FakeRunner::ok("x"));
        let mut seen = HashSet::new();
        for i in 0..32 {
            let job = sched.add(&format!("t{i}"), "every:1h", "p", None).unwrap();
            assert!(seen.insert(job.id.clone()), "id 撞号: {}", job.id);
        }
        assert_eq!(seen.len(), 32);
    }

    /// 35b. 同一个 id 删掉后重新创建，**不复用**旧 id。
    #[test]
    fn deleted_id_is_not_reused() {
        let dir = TempDir::new("reuse");
        let sched = sched_with(&dir, clock_at(base_ms()), FakeRunner::ok("x"));
        let first = sched.add("a", "every:1h", "p", None).unwrap();
        sched.delete(&first.id).unwrap();
        let second = sched.add("b", "every:1h", "p", None).unwrap();
        assert_ne!(first.id, second.id, "删掉的 id 不该被复用");
    }

    /// 35c. 默认会话是 `cron:<id>`，显式指定则用指定的。
    #[test]
    fn session_defaults_to_per_job() {
        let dir = TempDir::new("session");
        let sched = sched_with(&dir, clock_at(base_ms()), FakeRunner::ok("x"));
        let a = sched.add("a", "every:1h", "p", None).unwrap();
        assert_eq!(a.effective_session(), format!("cron:{}", a.id));
        let b = sched
            .add("b", "every:1h", "p", Some("qq:123".into()))
            .unwrap();
        assert_eq!(b.effective_session(), "qq:123");
    }

    /// 35d. 执行器真的收到任务自己的会话 id（不是共用一个）。
    #[tokio::test]
    async fn runner_receives_per_job_session() {
        let dir = TempDir::new("runsession");
        let clock = clock_at(base_ms());
        let runner = FakeRunner::ok("x");
        let sched = sched_with(&dir, clock, runner.clone());
        let job = sched.add("a", "every:1h", "p", None).unwrap();
        let at = job.next_run_ms;
        let out = sched.tick(at);
        out.started.into_iter().next().unwrap().1.await.unwrap();
        assert_eq!(runner.sessions(), vec![format!("cron:{}", job.id)]);
    }

    /// 额外：`last_result` 截断到 200 字（否则 cron.json 会越滚越大）。
    #[test]
    fn result_preview_is_truncated() {
        let long = "字".repeat(500);
        let got = preview(&long);
        assert_eq!(
            got.chars().count(),
            RESULT_PREVIEW_CHARS + 1,
            "200 字 + 省略号"
        );
        assert!(got.ends_with('…'));
        assert_eq!(preview(" 短 "), "短", "短文本原样，不加省略号");
    }

    /// 额外：配置的默认值与收敛规则。
    #[test]
    fn cron_section_defaults() {
        let c = crate::config_file::CronSection::default();
        assert!(!c.enabled, "默认必须关闭（升级不该悄悄开始动）");
        assert_eq!(c.tick_seconds, DEFAULT_TICK_SECONDS);
        assert_eq!(c.job_timeout_seconds, DEFAULT_JOB_TIMEOUT_SECONDS);
        let mut z = c.clone();
        z.tick_seconds = 0;
        z.job_timeout_seconds = 0;
        assert_eq!(z.tick_seconds_or_default(), DEFAULT_TICK_SECONDS);
        assert_eq!(
            z.job_timeout_seconds_or_default(),
            DEFAULT_JOB_TIMEOUT_SECONDS
        );
    }

    /// 额外：`path` 为空时落到 `data_dir/cron.json`。
    #[test]
    fn store_path_defaults_to_data_dir() {
        let c = crate::config_file::CronSection::default();
        assert_eq!(
            c.store_path(Path::new("/var/lib/jarvis")),
            PathBuf::from("/var/lib/jarvis/cron.json")
        );
        let mut custom = c.clone();
        custom.path = "/mnt/vol/cron.json".to_string();
        assert_eq!(
            custom.store_path(Path::new("/var/lib/jarvis")),
            PathBuf::from("/mnt/vol/cron.json")
        );
    }

    /// 额外：`every` 从**上次执行**推算，且落后太多时只补一次。
    ///
    /// 两种形态必须分开：
    /// * 还没到一个周期 → 下次 = 上次执行 + 周期（间隔语义是「跑完之后隔 N」）；
    /// * 已经过了一个周期（停机 / 一轮跑得比周期还长）→ 从 now 重起算，
    ///   **只补一次**，不是把漏掉的每一次都补齐。
    #[test]
    fn recompute_next_catches_up_once() {
        // 形态一：上次执行 1s，现在 5s，周期 60s → 下次 = 61s。
        let mut job = CronJob::new("i", "n", Schedule::Every { secs: 60 }, "p", None, 0);
        job.last_run_ms = Some(1_000);
        job.recompute_next(5_000);
        assert_eq!(
            job.next_run_ms, 61_000,
            "还没到一个周期时，应从上次执行推算（跑完之后隔 N）"
        );

        // 形态二：上次执行 1s，现在 200s（周期只剩 61s 那一刻早就过去了）
        // → 从 now 往后一个周期 = 260s，而不是补 3 次到 61/121/181。
        let mut late = CronJob::new("i", "n", Schedule::Every { secs: 60 }, "p", None, 0);
        late.last_run_ms = Some(1_000);
        late.recompute_next(200_000);
        assert_eq!(
            late.next_run_ms, 260_000,
            "落后太多时只补一次：从 now 往后推一个周期"
        );

        // 形态三：从未跑过 → 从 now 起算。
        let mut fresh = CronJob::new("i", "n", Schedule::Every { secs: 60 }, "p", None, 0);
        fresh.recompute_next(7_000);
        assert_eq!(fresh.next_run_ms, 67_000);
    }

    /// 额外：`find` 同时认 id 与名字（大小写不敏感）。
    #[test]
    fn find_accepts_id_or_name() {
        let dir = TempDir::new("find");
        let sched = sched_with(&dir, clock_at(base_ms()), FakeRunner::ok("x"));
        let job = sched.add("Daily Report", "every:1h", "p", None).unwrap();
        assert_eq!(sched.find(&job.id).unwrap().id, job.id);
        assert_eq!(sched.find("Daily Report").unwrap().id, job.id);
        assert_eq!(
            sched.find("daily report").unwrap().id,
            job.id,
            "名字不区分大小写"
        );
        assert!(sched.find("nope").is_none());
        assert!(sched.find("  ").is_none());
    }

    /// 额外：`update` 改时间要**立即生效**（重算下次时间）。
    #[test]
    fn update_reschedules_immediately() {
        let dir = TempDir::new("resched");
        let clock = clock_at(base_ms());
        let sched = sched_with(&dir, clock.clone(), FakeRunner::ok("x"));
        let job = sched.add("t", "daily:09:00", "p", None).unwrap();
        let before = job.next_run_ms;

        clock.advance(60_000);
        let got = sched
            .update(&job.id, None, Some("daily:23:00"), None, None, None)
            .unwrap();
        assert_ne!(got.next_run_ms, before, "改了时间必须重排");
        assert_eq!(local_dt(got.next_run_ms).hour(), 23);
        assert_eq!(got.expression, "daily:23:00");
    }

    /// 额外：`update` 只改措辞时不动下次时间（用户不该白等）。
    #[test]
    fn update_prompt_keeps_schedule() {
        let dir = TempDir::new("promptkeep");
        let sched = sched_with(&dir, clock_at(base_ms()), FakeRunner::ok("x"));
        let job = sched.add("t", "daily:09:00", "旧说法", None).unwrap();
        let before = job.next_run_ms;
        let got = sched
            .update(&job.id, None, None, Some("新说法"), None, None)
            .unwrap();
        assert_eq!(got.next_run_ms, before);
        assert_eq!(got.prompt, "新说法");
    }

    /// 额外：`delete` 幂等（不存在的 id 返回 None，不 panic）。
    #[test]
    fn delete_is_idempotent() {
        let dir = TempDir::new("del");
        let sched = sched_with(&dir, clock_at(base_ms()), FakeRunner::ok("x"));
        let job = sched.add("t", "every:1h", "p", None).unwrap();
        assert!(sched.delete(&job.id).is_some());
        assert!(sched.delete(&job.id).is_none(), "重复删应返回 None");
    }

    /// 额外：tick 循环真的会扫描（用真 tokio 时间）。
    ///
    /// 其余调度测试都直接调 `tick(now)`（确定性）；这一条守的是
    /// 「循环本身会不会按时醒来」—— 少了它，`spawn_loop` 写成
    /// `loop { sleep }` 也能过全部别的测试。
    #[tokio::test]
    async fn spawn_loop_actually_ticks() {
        let dir = TempDir::new("loop");
        let clock = clock_at(base_ms());
        let runner = FakeRunner::ok("循环跑的");
        let sched = sched_with(&dir, clock.clone(), runner.clone());
        let job = sched.add("t", "every:1m", "p", None).unwrap();
        {
            let mut map = sched.lock_jobs_mut();
            map.get_mut(&job.id).unwrap().next_run_ms = base_ms() - 1_000;
        }
        let handle = sched.clone().spawn_loop();

        let mut ran = false;
        for _ in 0..100 {
            if runner.calls() > 0 {
                ran = true;
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        }
        handle.abort();
        assert!(ran, "tick 循环应在 5 秒内判定到期并执行");
    }

    /// 额外：超时按失败计（不是一个永不返回的 await）。
    #[tokio::test]
    async fn job_timeout_counts_as_failure() {
        let dir = TempDir::new("timeout");
        let clock = clock_at(base_ms());
        let slow: Arc<FakeRunner> = Arc::new(FakeRunner {
            calls: AtomicUsize::new(0),
            outcome: Mutex::new(Ok("迟到".into())),
            delay: std::time::Duration::from_secs(3),
            gate: Mutex::new(None),
            sessions: Mutex::new(Vec::new()),
        });
        // 超时 1 秒，而执行器要 3 秒。
        let sched = Arc::new(Scheduler::empty(dir.store(), clock.clone(), 1, 1));
        assert!(sched.bind_runner(slow));
        let job = sched.add("t2", "every:1h", "p", None).unwrap();

        let out = sched.run_now(&job.id).await.expect("手动跑");
        assert_eq!(out.status, "failed", "超时应算失败");
        assert!(out.result.contains("超时"), "应说清是超时: {}", out.result);
        let got = sched.get(&job.id).unwrap();
        assert_eq!(got.consecutive_failures, 1);
    }

    /// 额外：未接线时执行会如实失败（不是一个静默的空转）。
    #[tokio::test]
    async fn unwired_scheduler_fails_loudly() {
        let dir = TempDir::new("unwired");
        let sched = Arc::new(Scheduler::empty(
            dir.store(),
            clock_at(base_ms()),
            1,
            5,
        ));
        assert!(!sched.is_wired());
        let job = sched.add("t", "every:1h", "p", None).unwrap();
        let out = sched.run_now(&job.id).await.expect("应返回结果而不是 panic");
        assert_eq!(out.status, "failed");
        assert!(out.result.contains("未接线"), "{}", out.result);
        assert_eq!(sched.get(&job.id).unwrap().consecutive_failures, 1);
    }
}

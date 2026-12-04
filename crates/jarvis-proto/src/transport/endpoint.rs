//! 端点字符串解析：一行配置决定「用什么传输去连执行部」。
//!
//! 为什么要有这一层：
//! 上层（决策部装配、配置文件、命令行 `--exec-endpoint`）拿到的永远是一行字符串。
//! 如果每个调用点自己 `if s.starts_with("tcp:")` 地判断，格式口径就会分裂成三份，
//! 新增一种传输要改三处。这里把「字符串 → 结构化端点」收敛成唯一入口，
//! 并且**报错必须说清期望格式** —— 用户打错一个字符时，需要看到的是
//! 「tcp 需要 IP:端口」，而不是「parse error at byte 4」。
//!
//! 支持的写法（`ENDPOINT_FORMS` 是唯一事实来源，所有报错都引用它）：
//!
//! | 写法 | 结果 |
//! |---|---|
//! | `stdio:jarvis exec --cwd /x` | `Stdio { command: "jarvis", args: ["exec","--cwd","/x"] }` |
//! | `stdio:jarvis\|exec\|--cwd\|/x` | 同上（`\|` 分隔，路径带空格时用这个） |
//! | `stdio:jarvis exec --cwd "/path with space"` | 引号内的空格不切分 |
//! | `tcp:127.0.0.1:7788` | `Tcp { addr }` |
//! | `unix:/run/jarvis-exec.sock` | `Unix { path }` |
//! | `http://127.0.0.1:8787` | `Http { base_url }`（`https://` 同样接受） |

use std::fmt;
use std::net::SocketAddr;
use std::path::PathBuf;

/// 所有支持的端点写法。报错时原样贴给用户 —— 这是「错误信息要指出期望格式」的落点。
pub const ENDPOINT_FORMS: &str = "stdio:命令[ 参数...] | stdio:命令|参数1|参数2 | \
     tcp:IP:端口（如 tcp:127.0.0.1:7788） | unix:/路径/到.sock | http(s)://主机:端口";

/// 端点描述。**格式决定用哪个传输**，`TransportEndpoint::kind` 就是给
/// 注册表做「谁能处理我」的快速判断用的。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TransportEndpoint {
    /// `stdio:jarvis exec --cwd /x` 或 `stdio:jarvis|exec|--cwd|/x`
    ///
    /// 为什么同时支持 `|` 和空格两种分隔：
    /// - `|` 是**无歧义**的：命令里可能带空格路径（`--cwd "/path with space"`），
    ///   空格分隔必须依赖引号规则才能切对，而引号规则一旦写歪就是静默切错。
    /// - 空格是**人类直觉**的：简单场景（`stdio:jarvis exec`）下多打几个 `|`
    ///   纯属折磨。所以两者都收，`|` 优先（出现 `|` 就完全放弃空格语义）。
    ///
    /// 已知限制：`|` 模式下无法表示「参数里真的含 `|`」。
    /// 真需要这种参数请改用空格模式并加引号，或用 exec 侧配置绕开。
    Stdio {
        command: String,
        args: Vec<String>,
    },
    /// `tcp:127.0.0.1:7788`
    ///
    /// 只接受**字面量 SocketAddr**，不接受域名。理由：解析函数是同步纯函数，
    /// 一旦允许域名就得在这里做 DNS 查询，把「解析配置」变成「有网络副作用的操作」——
    /// 配置文件校验、单测、离线启动全都会被拖下水。要域名请自己先解析成 IP。
    Tcp { addr: SocketAddr },
    /// `unix:/run/jarvis-exec.sock`
    ///
    /// 解析本身与平台无关（PathBuf 到处都有），只有**连接**需要 unix 平台。
    /// 这样跨平台代码可以正常构造/比较端点，只是连不上时由注册表如实报错。
    Unix { path: PathBuf },
    /// `http://127.0.0.1:8787`
    ///
    /// 保存的是**去掉尾部斜杠**的 base_url：后续拼 `/v1/frames` 时
    /// 不会出现 `//v1/frames`（服务端 404 的经典来源）。
    Http { base_url: String },
}

impl TransportEndpoint {
    /// 解析端点字符串。
    ///
    /// 报错一律带 [`ENDPOINT_FORMS`]：只说「解析失败」等于让用户猜。
    pub fn parse(s: &str) -> Result<Self, String> {
        let s = s.trim();
        if s.is_empty() {
            return Err(format!("端点为空。期望格式：{ENDPOINT_FORMS}"));
        }

        // HTTP 必须在 `prefix:` 拆分之前判：`http://x` 里那个冒号是 scheme 的一部分，
        // 按 `split_once(':')` 会得到 prefix="http"、rest="//x"，纯属自找麻烦。
        for scheme in ["http://", "https://"] {
            if let Some(rest) = s.strip_prefix(scheme) {
                let host = rest.trim_end_matches('/');
                if host.is_empty() {
                    return Err(format!(
                        "「{s}」缺少主机。期望格式：{ENDPOINT_FORMS}"
                    ));
                }
                return Ok(TransportEndpoint::Http {
                    base_url: format!("{scheme}{host}"),
                });
            }
        }

        let Some((prefix, rest)) = s.split_once(':') else {
            return Err(format!(
                "「{s}」没有传输前缀。期望格式：{ENDPOINT_FORMS}"
            ));
        };

        match prefix {
            "stdio" => parse_stdio(s, rest),
            "tcp" => parse_tcp(s, rest),
            "unix" => parse_unix(s, rest),
            other => Err(format!(
                "未知的传输「{other}」（完整输入：{s}）。期望格式：{ENDPOINT_FORMS}"
            )),
        }
    }

    /// 这属于哪种传输。给 `TransportPlugin::can_handle` 用。
    pub fn kind(&self) -> &'static str {
        match self {
            TransportEndpoint::Stdio { .. } => "stdio",
            TransportEndpoint::Tcp { .. } => "tcp",
            TransportEndpoint::Unix { .. } => "unix",
            TransportEndpoint::Http { .. } => "http",
        }
    }
}

fn parse_stdio(whole: &str, rest: &str) -> Result<TransportEndpoint, String> {
    let rest = rest.trim();
    if rest.is_empty() {
        return Err(format!(
            "「{whole}」只有 stdio 前缀，没有命令。期望格式：{ENDPOINT_FORMS}"
        ));
    }

    // `|` 优先：出现它就说明调用方明确选了无歧义模式，此时空格属于参数内容。
    let parts: Vec<String> = if rest.contains('|') {
        rest.split('|').map(|p| p.trim().to_string()).collect()
    } else {
        split_args(rest)
    };

    let mut it = parts.into_iter();
    let command = it.next().unwrap_or_default();
    if command.is_empty() {
        return Err(format!(
            "「{whole}」缺少命令名（第一个分段为空）。期望格式：{ENDPOINT_FORMS}"
        ));
    }
    Ok(TransportEndpoint::Stdio {
        command,
        args: it.collect(),
    })
}

/// 按空格切参数，支持双引号包裹与反斜杠转义。
///
/// 为什么需要引号：`stdio:jarvis exec --cwd "/path with space"`
/// 是人类最自然的写法，直接按空格切会把一个路径切成两个参数，
/// 执行部拿到 `--cwd` 后面跟一个不存在的目录，报错点离真相十万八千里。
///
/// 未闭合的引号按「一直延续到字符串结尾」处理，不报错：
/// 这种情况多半是用户漏了个引号，给出一个可用的切分结果比直接拒绝更有帮助
/// （命令本身还会在执行部那边再校验一次）。
fn split_args(s: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut in_quotes = false;
    // 区分「空参数 ""」和「没有参数」：前者要 push 一个空串，后者什么都不 push。
    let mut has_token = false;
    let mut chars = s.chars();

    while let Some(c) = chars.next() {
        match c {
            '"' => {
                in_quotes = !in_quotes;
                has_token = true;
            }
            '\\' => match chars.next() {
                Some(n) => {
                    cur.push(n);
                    has_token = true;
                }
                None => {
                    cur.push('\\');
                    has_token = true;
                }
            },
            c if c.is_whitespace() && !in_quotes => {
                if has_token {
                    out.push(std::mem::take(&mut cur));
                    has_token = false;
                }
            }
            c => {
                cur.push(c);
                has_token = true;
            }
        }
    }
    if has_token {
        out.push(cur);
    }
    out
}

fn parse_tcp(whole: &str, rest: &str) -> Result<TransportEndpoint, String> {
    let rest = rest.trim();
    if rest.is_empty() {
        return Err(format!(
            "「{whole}」缺少地址。期望格式：{ENDPOINT_FORMS}"
        ));
    }
    let addr: SocketAddr = rest.parse().map_err(|e| {
        format!(
            "「{rest}」不是合法的 IP:端口（{e}）。期望格式：tcp:IP:端口，例如 \
             tcp:127.0.0.1:7788；不支持域名（解析期不做 DNS 查询）"
        )
    })?;
    Ok(TransportEndpoint::Tcp { addr })
}

fn parse_unix(whole: &str, rest: &str) -> Result<TransportEndpoint, String> {
    let rest = rest.trim();
    if rest.is_empty() {
        return Err(format!(
            "「{whole}」缺少 socket 路径。期望格式：{ENDPOINT_FORMS}"
        ));
    }
    Ok(TransportEndpoint::Unix {
        path: PathBuf::from(rest),
    })
}

/// 反向渲染，给日志用（`tracing` 里直接 `%endpoint`）。
///
/// stdio 一律渲染成 `|` 形式：它是无歧义的那种，日志再被复制粘贴回配置也不会变义。
impl fmt::Display for TransportEndpoint {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            TransportEndpoint::Stdio { command, args } => {
                write!(f, "stdio:{command}")?;
                for a in args {
                    write!(f, "|{a}")?;
                }
                Ok(())
            }
            TransportEndpoint::Tcp { addr } => write!(f, "tcp:{addr}"),
            TransportEndpoint::Unix { path } => write!(f, "unix:{}", path.display()),
            TransportEndpoint::Http { base_url } => f.write_str(base_url),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 空格分隔：最自然的写法。
    #[test]
    fn stdio_space_separated() {
        let ep = TransportEndpoint::parse("stdio:jarvis exec --cwd /x").unwrap();
        // 先断言类型，再借用内部字段 —— 直接 move 出 args 会让后面的
        // `ep.kind()` 借不到（部分移动）。
        assert_eq!(ep.kind(), "stdio");
        match &ep {
            TransportEndpoint::Stdio { command, args } => {
                assert_eq!(command, "jarvis");
                assert_eq!(args, &vec!["exec", "--cwd", "/x"]);
            }
            other => panic!("类型不对: {other:?}"),
        }
    }

    /// `|` 分隔：路径带空格时的无歧义写法。
    #[test]
    fn stdio_pipe_separated() {
        let ep = TransportEndpoint::parse("stdio:jarvis|exec|--cwd|/x").unwrap();
        assert_eq!(
            ep,
            TransportEndpoint::Stdio {
                command: "jarvis".into(),
                args: vec!["exec".into(), "--cwd".into(), "/x".into()],
            }
        );
    }

    /// `|` 模式下空格属于参数内容 —— 这正是 `|` 存在的理由。
    #[test]
    fn stdio_pipe_keeps_spaces_in_arg() {
        let ep = TransportEndpoint::parse("stdio:jarvis|exec|--cwd|/path with space").unwrap();
        match ep {
            TransportEndpoint::Stdio { args, .. } => {
                assert_eq!(args[2], "/path with space");
                assert_eq!(args.len(), 3);
            }
            other => panic!("类型不对: {other:?}"),
        }
    }

    /// 空格模式下的引号：不切分引号内的空格。
    #[test]
    fn stdio_quoted_path_with_space() {
        let ep = TransportEndpoint::parse(r#"stdio:jarvis exec --cwd "/path with space""#).unwrap();
        match ep {
            TransportEndpoint::Stdio { command, args } => {
                assert_eq!(command, "jarvis");
                assert_eq!(args, vec!["exec", "--cwd", "/path with space"]);
            }
            other => panic!("类型不对: {other:?}"),
        }
    }

    #[test]
    fn tcp_parses() {
        let ep = TransportEndpoint::parse("tcp:127.0.0.1:7788").unwrap();
        assert_eq!(
            ep,
            TransportEndpoint::Tcp {
                addr: "127.0.0.1:7788".parse().unwrap()
            }
        );
        assert_eq!(ep.kind(), "tcp");
        assert_eq!(ep.to_string(), "tcp:127.0.0.1:7788");
    }

    /// IPv6 字面量必须带方括号，这条顺手锁住。
    #[test]
    fn tcp_parses_ipv6() {
        let ep = TransportEndpoint::parse("tcp:[::1]:7788").unwrap();
        assert_eq!(ep.kind(), "tcp");
    }

    #[cfg(unix)]
    #[test]
    fn unix_parses() {
        let ep = TransportEndpoint::parse("unix:/run/x.sock").unwrap();
        assert_eq!(
            ep,
            TransportEndpoint::Unix {
                path: PathBuf::from("/run/x.sock")
            }
        );
        assert_eq!(ep.kind(), "unix");
        assert_eq!(ep.to_string(), "unix:/run/x.sock");
    }

    #[test]
    fn http_parses() {
        let ep = TransportEndpoint::parse("http://127.0.0.1:8787").unwrap();
        assert_eq!(
            ep,
            TransportEndpoint::Http {
                base_url: "http://127.0.0.1:8787".into()
            }
        );
        assert_eq!(ep.kind(), "http");

        // 尾部斜杠要削掉，否则拼路径会出现 `//`
        let ep = TransportEndpoint::parse("https://h:1/").unwrap();
        assert_eq!(
            ep,
            TransportEndpoint::Http {
                base_url: "https://h:1".into()
            }
        );
    }

    /// 核心要求：报错必须指出期望格式，不能只说「解析失败」。
    ///
    /// 分两组断言：
    /// - 「前缀不对」这类错必须罗列全部格式（用户连该用哪种都不知道）；
    /// - 「前缀对但内容错」只需说清自己那一种（用户已经选对了方向，
    ///   给他四种格式纯属噪音），但必须出现「期望格式」四个字。
    #[test]
    fn bad_format_reports_expected_format() {
        for bad in ["smtp:1.2.3.4", "jarvis exec", "stdio"] {
            let err = TransportEndpoint::parse(bad).unwrap_err();
            assert!(
                err.contains("stdio:") && err.contains("tcp:") && err.contains("unix:"),
                "「{bad}」的错误没列出全部期望格式: {err}"
            );
        }

        for bad in ["tcp:not-an-addr", "stdio:", "unix:", "tcp:"] {
            let err = TransportEndpoint::parse(bad).unwrap_err();
            assert!(
                err.contains("期望格式"),
                "「{bad}」的错误没指出期望格式: {err}"
            );
        }
    }

    /// tcp 的错误要单独说清「IP:端口」，这比罗列全部格式更贴近用户当下要改的东西。
    #[test]
    fn tcp_bad_addr_says_ip_port_and_no_dns() {
        let err = TransportEndpoint::parse("tcp:localhost:7788").unwrap_err();
        assert!(err.contains("IP:端口"), "实际: {err}");
        assert!(err.contains("不支持域名"), "实际: {err}");
    }

    #[test]
    fn empty_string_errors() {
        let err = TransportEndpoint::parse("   ").unwrap_err();
        assert!(err.contains("端点为空"), "实际: {err}");
        assert!(err.contains("stdio:"), "实际: {err}");
    }

    /// 只有前缀、没有内容 —— 四种前缀都要给出「缺什么」。
    #[test]
    fn prefix_only_errors() {
        for (bad, want) in [
            ("stdio:", "没有命令"),
            ("tcp:", "缺少地址"),
            ("unix:", "缺少 socket 路径"),
            ("http://", "缺少主机"),
        ] {
            let err = TransportEndpoint::parse(bad).unwrap_err();
            assert!(err.contains(want), "「{bad}」的错误缺「{want}」: {err}");
        }
    }

    #[test]
    fn stdio_empty_command_errors() {
        let err = TransportEndpoint::parse("stdio:|--flag").unwrap_err();
        assert!(err.contains("缺少命令名"), "实际: {err}");
    }

    /// Display 要能被 parse 吃回去（日志里的端点可直接粘进配置）。
    #[test]
    fn display_roundtrips() {
        for s in [
            "stdio:jarvis|exec|--cwd|/x",
            "tcp:127.0.0.1:7788",
            "http://127.0.0.1:8787",
        ] {
            let ep = TransportEndpoint::parse(s).unwrap();
            let rendered = ep.to_string();
            assert_eq!(
                TransportEndpoint::parse(&rendered).unwrap(),
                ep,
                "渲染后解析不一致: {rendered}"
            );
        }
    }
}

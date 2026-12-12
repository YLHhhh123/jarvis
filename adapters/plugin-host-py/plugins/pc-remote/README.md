# pc-remote

> ⚠️ **高危能力**：让模型在一台真实机器上执行命令、读写文件、结束进程、截图。
> 它能做的事与「一个坐在那台电脑前的人」没有区别。

**状态：`partial`** —— 白名单、闸门、审计、请求构造全部实现并测试；
**真正执行需要一台跑着 Agent 的机器**（这台机器上的 HTTP 客户端可注入，
测试全部打桩）。

---

## 危害控制：四层

### 第 0 层：默认关闭，两道开关

```toml
enable_pc_remote = false     # 总闸
explicit_consent = false     # 明示同意
```

**两个都必须 `true`** 才放行。为什么是两层而不是一层：

一层开关的问题是「为了试一下打开，之后忘了关」。第二层要求你在读完
「它能在真机上执行命令」这句话之后**再做一次决定**，而且配置文件的
错误信息里会明确告诉你差哪一层（`stage` 字段是 `disabled` 还是 `no_consent`）。

配置文件里两个值都是 `false`，测试 `test_manifest_defaults_off` 钉住这一点。

### 第 1 层：命令白名单（**不是黑名单**）

原插件是黑名单（正则排掉 `format` / `shutdown` 之类）。黑名单的问题是：
新命令、别名、`& call` 串联、`-EncodedCommand` 都能绕。

所以这里反过来——**只有显式列出的程序能跑**：

| 判定 | 做法 |
|---|---|
| 拆分 | 按 `;` / `&&` / `\|\|` / `\|` / 换行拆成子命令 |
| 逐段 | **每一段**的首 token 都要在白名单里 |
| 归一 | 去路径前缀（`C:\Windows\System32\WHOAMI.exe` → `whoami`）、去 `.exe`、小写 |
| 全过 | 才放行 |

**为什么每段都查**：`echo hi; telnet x` 的第一段合法、第二段有害。
只看「整体首 token」等于没查。测试 `test_segment_not_in_whitelist` 专钉这条。

### 第 2 层：危险语法直接拒

即使程序在白名单里，命令里出现下面这些语法也**整条拒绝**（26 条模式）：

| 类别 | 例子 | 为什么 |
|---|---|---|
| 子表达式 | `$()`、反引号 | 能构造出新命令 |
| 隐藏载荷 | `-EncodedCommand`、`-Enc` | 看不到真实命令 |
| 远程执行 | `DownloadString`、`curl`、`wget`、`iwr`、`irm` | 拉远程脚本/外发数据 |
| 起新进程 | `Start-Process`、`saps`、`Start-Job` | 绕过白名单 |
| 持久化 | `schtasks`、`reg add`、`New-Service`、`sc create` | 装后门 |
| 放宽限制 | `Set-ExecutionPolicy`、`Add-Type`、`reflection` | 解掉后续约束 |
| 破坏性 | `Remove-Item`、`del`、`rmdir`、`Format-Volume`、`Clear-Disk` | 删数据 |
| 关机 | `shutdown`、`Restart-Computer`、`Stop-Computer` | 断服 |
| 写文件 | `>`、`>>` 重定向 | 落盘任意内容 |

### 第 3 层：路径白名单 + 进程保护

**路径**（`pc_file` / `pc_open`）：

- 只允许 `allowed_roots` 下面的路径；
- `allowed_roots` **留空 = 默认拒绝**（不是默认全通）；
- `..` 穿越段**永远**拒绝，即使 `allow_any_path=true`；
- 前缀比较带 `/` 边界 —— `docs-evil` 不会因为前缀像 `docs` 就通过；
- NUL 字节直接拒。

**进程**（`pc_kill`）：

- `PROTECTED_PROCESSES` 里有 20 个关键进程（`lsass` / `csrss` / `smss` /
  `services` / `svchost` / `winlogon` / `wininit` …），结束它们等于让机器蓝屏；
- 进程名**先取 basename** 再比对 —— `C:\Windows\System32\lsass.exe` 也拦；
- `pid ≤ 4` 直接拒（系统进程）。

### 第 4 层：审计

每次调用都记一条 `AuditEntry`：时间、工具、成败、拒绝原因、参数摘要。

- **Token / password / secret / key 一律脱敏成 `***`**；
- `content` 只记长度不记内容（整文件内容可能几十 KB）；
- 长字符串截断到 160 字符；
- 内存保留最近 200 条（**一定**有，即使没配落盘）；
- 可配 `audit_log_path` 追加写 JSONL。

---

## 原插件做什么

`astrbot_plugin_pc_remote`（829 行）+ 配套 `tools/pc_agent/pc_agent.py`。
八个 LLM 工具：`pc_exec` / `pc_status` / `pc_screenshot` / `pc_processes` /
`pc_kill` / `pc_open` / `pc_file` / `pc_input`。用户用 `/本机 绑定 <地址> <token>`
把 Agent 绑到自己名下；AI 只操作请求者自己绑定的那台。

原插件已有：token 恒时比较、Agent 端来源 IP 白名单、绑定前 ping 验证、
Agent 端命令黑名单、双端审计日志。

**本插件保留了「按用户路由」的意图，但没实现它** —— 见「没做的」一节。

## AstrBot 的什么机制迫使它那样实现

1. **按用户路由**：`bindings.json` 存 `uid -> {url, token}`。这是防止
   「AI 帮 A 操作 B 的电脑」的唯一手段。
2. **`FunctionTool` 拿不到插件配置**，工具实例持一个 `plugin` 引用回读。
3. **工具描述写得极细**（什么时候该调、什么不该调），因为模型要自己判断。

## Jarvis 里换成什么

| 原来的东西 | 现在 |
|---|---|
| Agent 端黑名单 | **主插件侧白名单**（黑名单靠 Agent，白名单靠两边） |
| `httpx.AsyncClient` | `PcAgentClient`，标准库 urllib + **可注入** |
| `_clip_text` / `_mask_token` | `clip_text()` / `mask_token()` |
| 双端审计日志 | `AuditLog` 对象，脱敏 + 保留上限 + 可选落盘 |
| `Agent 返回 ok=false` | 统一转成 `{"ok": False, "error": ...}`，不抛异常 |

## 工具

| 工具 | 需要开闸 | 说明 |
|---|---|---|
| `pc_check_command` | ❌ | **只判定不执行**，所以不需要开总闸 |
| `pc_exec` | ✅ | 执行命令（白名单 + 危险语法） |
| `pc_status` | ✅ | CPU/内存/磁盘/开机时长 |
| `pc_file` | ✅ | 读写列（路径白名单） |
| `pc_kill` | ✅ | 结束进程（关键进程保护） |
| `pc_processes` | ✅ | 列进程 |
| `pc_capabilities` | ❌ | 查闸门状态与白名单 |
| `pc_audit` | ❌ | 查审计 |

只读的三个（`pc_check_command` / `pc_capabilities` / `pc_audit`）**不需要开总闸** ——
它们不碰目标机，而且「开了吗 / 允许跑什么 / 上次被拒了什么」正是开闸前该看的东西。

## 测试

```
python -m unittest discover -s plugins/pc-remote -p "test_*.py"
```

104 条，**没有一条发真实 HTTP**（`FakeAgent` 全部打桩）。

覆盖：命令白名单 12、危险语法 22、路径白名单 12、进程保护 9、闸门 4、
审计 9、辅助 9、工具 30、清单 3。

四条关键断言：

- `test_manifest_defaults_off` —— 配置文件里两个开关**必须**都是 `false`；
- `test_default_off_gate` —— 默认配置下任何高危工具都拒；
- `test_every_segment_checked` / `test_segment_not_in_whitelist` —— 每段都查；
- `test_kill_protected` / `test_file_path_blocked` —— 危险目标在**发 HTTP 之前**
  就被拒（断言 `client.calls == []`）。

## 没做的（如实说）

| 原能力 | 现状 |
|---|---|
| 按用户路由（`bindings.json`） | ❌ 没做。现在只有**一套**全局 `agent_url` + `token` |
| `pc_screenshot` | ❌ 没做（需要把图片发回会话，走 `message.send_image`） |
| `pc_open` | ❌ 没做（起程序属于高危，先不做） |
| `pc_input`（键鼠模拟） | ❌ 没做（比执行命令更危险，先不做） |

**为什么少做**：这四项里，后三项每一个都是**新的攻击面**，而前三层闸对它们的
约束比对命令执行弱得多 —— 键鼠模拟能点任何按钮，`pc_open` 能起任何程序。
先交付「命令执行 + 文件 + 进程」这三个能真正管住的，比一次全上但管不住要好。

截图没做的原因是技术性的：需要 `message.send_image`，而它的参数语义
（path vs url）在宿主里还没定。

## 缺什么（一句话）

笼子是完整的（四层 + 审计），但**没有按用户路由**（一套全局凭据）、
**截图/起程序/键鼠没做**（每一个都是新攻击面），**执行需要真 Agent**。

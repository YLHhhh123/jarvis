# Jarvis 插件宿主（Python）

Jarvis 的插件是编译期 trait，不能动态加载。这个宿主走**跨进程插件协议**
（JSON Lines over stdio），让 Python 写的业务插件挂到 Rust 内核上：
内核通过管道发 `PluginFrame`，宿主进程回帧。

目标是让 AstrBot 那批业务逻辑用 Python 写，不用重写成 Rust。

- 零第三方依赖（只用标准库）
- 日志全走 stderr，stdout 只放协议帧
- 单个插件加载失败被隔离，不拖垮宿主

---

## 怎么跑

```bash
cd A:\DSH\nexus\adapters\plugin-host-py

# 确认 Python
python --version          # 3.14.6（3.11+ 即可，需要 tomllib）

# 用配置跑
python host.py --config host.example.json

# 或直接指定插件目录
python host.py --plugins-dir examples

# 看协议自述
python host.py --print-protocol

# 看整条链路（人肉内核：灌一串帧，打印宿主回的帧）
python examples/demo.py
```

参数：

| 参数 | 说明 |
|---|---|
| `--config PATH` | JSON 配置，字段见下 |
| `--plugins-dir PATH` | 插件目录，覆盖配置 |
| `--host-id STR` | 写进 `Ready` 帧的宿主标识，缺省 `py-host:<pid>@<host>` |
| `--chunk-size N` | 流式每帧多少 token，默认 20 |
| `--max-frames N` | 处理 N 帧后退出，调试用 |
| `--print-protocol` | 打印协议版本与支持的帧，然后退出 |

配置文件（`host.example.json`）：

```json
{
  "plugins_dir": "plugins",
  "chunk_size": 20,
  "drain_timeout": 5.0,
  "host_id": "",
  "capabilities": []
}
```

- `plugins_dir` 相对路径按**配置文件所在目录**解析
- `capabilities` 为空表示全给；非空则裁剪 `Ready` 帧里汇报的能力位
- `drain_timeout` 是收到 `Bye` 后等在跑请求收尾的秒数

退出码：`0` 正常 / `2` 参数错 / `3` 协议层不可恢复 / `70` 未捕获异常。

---

## 怎么写一个插件

一个插件一个目录，必须有清单 + 入口模块：

```
plugins/
  group-guard/
    plugin.toml
    main.py
```

### 清单 `plugin.toml`

```toml
id = "group-guard"
main = "main.py"
version = "0.1.0"
description = "群管理守门"
capabilities = ["chat", "hooks", "tools"]
```

也接受 `plugin.json`（同目录时 `plugin.toml` 优先），以及把字段放在
`[plugin]` 段里的写法，两种等价。

| 字段 | 必填 | 缺省 | 说明 |
|---|---|---|---|
| `id` | ✅ | — | 必须与 `@plugin(id=...)` 一致 |
| `main` | | `main.py` | 入口文件 |
| `version` | | `0.0.0` | 进 `Ready` 帧与日志 |
| `description` | | `""` | 同上 |
| `enabled` | | `true` | `false` 表示按禁用跳过 |
| `capabilities` | | 全给 | `chat` / `hooks` / `tools` 的子集 |

### 最小可跑插件

```python
# plugins/hello/main.py
from plugin_api import ChatReply, Continue, chat_provider, hook, tool, plugin

@plugin(id="hello", version="0.1.0", description="打个招呼")
class Hello:
    @chat_provider
    async def complete(self, request):
        # request 的字段与 ChatRequest 一致
        messages = request.get("messages") or []
        last = messages[-1]["content"] if messages else ""
        return ChatReply(content=f"你好：{last}", model="hello-0.1.0")

    @hook("on_llm_request")
    async def gate(self, ctx):
        return Continue()          # 或 Modified(payload=...) / Blocked(reason=...)

    @tool("mute_user", "禁言某个用户", {"type": "object", "properties": {}})
    async def mute(self, args):
        return {"ok": True}
```

`@chat_provider` 接收的 `request` 是 dict：

```json
{
  "request_id": "r-1",
  "messages": [{"role": "user", "content": "你好"}],
  "json_mode": false,
  "stream": false
}
```

返回值接受三种：

- `ChatReply(content=..., usage=..., model=..., saw_finish=True)` —— 推荐
- 裸 `str`
- 增量序列（`async def` 里 yield 的异步生成器，或 list/tuple of str）——
  宿主会按 `chunk_size` 批量转发

方法写 `def` 或 `async def` 都行，宿主两种都认。

### 可用装饰器

| 装饰器 | 作用 | 帧 |
|---|---|---|
| `@plugin(id, version, description, capabilities)` | 声明插件类 | — |
| `@chat_provider` / `@chat_provider(priority=)` | 接收对话请求 | `Chat` |
| `@hook(name, priority=100)` | 标记钩子方法 | `HookCall` → `HookResult` |
| `@tool(name, description, schema)` | 标记工具方法 | `ToolCall` → `ToolResult` |

装饰器**只注册，不执行业务**。实例化在 loader 里做，因为只有它知道
"加载失败要跳过"。

### 不走装饰器的写法

```python
from plugin_api import register_chat_provider

async def complete(request):
    return "模块级注册"

register_chat_provider(complete, plugin_id="module-level")
```

这种写法不需要 `@plugin` 类，清单里的 `id` 只作为标识。

### 插件的隔离边界

- 每个插件有**独立的模块名**（`jarvis_plugin_<id>_<hash>`），两个插件有同名
  兄弟模块 `shared.py` 也不冲突
- 插件目录会被临时加进 `sys.path`，所以 `import helper` 能用
- 导入期抛任何异常 → 该插件被跳过，写进 `Ready.notes`，**其他插件照常加载**

---

## 帧协议速查表

权威定义：`crates/jarvis-proto/src/plugin.rs`。当前 `PROTOCOL_VERSION = 3`。
线上形态是 `{"type": "<蛇形变体名>", ...字段}`，一行一帧。

宿主实现了全部 **16 个帧**：v2 的 8 个（`frames.py`）+ v3 的 8 个（`frames_v3.py`）。

### hello（内核 → 宿主）

| 字段 | 类型 | 必填 | 缺省 |
|---|---|---|---|
| `type` | `"hello"` | ✅ | — |
| `protocol_version` | u32 | ✅ | — |
| `wants` | string[] | | `[]` |

`wants` 为空表示"你有的全加载"。

### ready（宿主 → 内核）

| 字段 | 类型 | 必填 | 缺省 |
|---|---|---|---|
| `type` | `"ready"` | ✅ | — |
| `protocol_version` | u32 | ✅ | — |
| `host_id` | string | ✅ | — |
| `loaded` | string[] | | `[]` |
| `notes` | string[] | | `[]` |

`loaded` 是加载成功的插件 id；`notes` 里写失败原因与能力告警。

### chat（内核 → 宿主）

| 字段 | 类型 | 必填 | 缺省 |
|---|---|---|---|
| `type` | `"chat"` | ✅ | — |
| `request_id` | string | ✅ | — |
| `messages` | ChatMessage[] | ✅ | — |
| `json_mode` | bool | | `false` |
| `stream` | bool | | `false` |

`ChatMessage` = `{"role": string, "content": string}`，两个字段都必填。

`stream` 带默认值，所以版本 1 的内核（不发这个字段）不会在解析阶段炸，
只会失去流式效果。

### chat_ok（宿主 → 内核，非流式成功）

| 字段 | 类型 | 必填 | 缺省 |
|---|---|---|---|
| `type` | `"chat_ok"` | ✅ | — |
| `request_id` | string | ✅ | — |
| `content` | string | ✅ | — |
| `usage` | WireUsage | | 全 0 |
| `model` | string | | `""` |

### chat_err（宿主 → 内核，失败）

| 字段 | 类型 | 必填 |
|---|---|---|
| `type` | `"chat_err"` | ✅ |
| `request_id` | string | ✅ |
| `kind` | string | ✅ |
| `message` | string | ✅ |

`kind` 取值：`network` / `auth` / `parse` / `panic` / `timeout`。
本宿主目前会发：`network`（没有可用 provider）、`panic`（插件抛异常）、
`timeout`（请求被取消）。

### chat_chunk（宿主 → 内核，流式增量）

| 字段 | 类型 | 必填 |
|---|---|---|
| `type` | `"chat_chunk"` | ✅ |
| `request_id` | string | ✅ |
| `delta` | string | ✅ |

零到多帧。收到只表示"又出来一段"，**不代表成功**。

### chat_done（宿主 → 内核，流式收尾）

| 字段 | 类型 | 必填 | 缺省 |
|---|---|---|---|
| `type` | `"chat_done"` | ✅ | — |
| `request_id` | string | ✅ | — |
| `content` | string | ✅ | — |
| `usage` | WireUsage | | 全 0 |
| `model` | string | | `""` |
| `saw_finish` | bool | | `false` |
| `frames` | u32 | | `0` |

`frames` 是本次产生了多少个 `chat_chunk`。0 表示模型什么都没说。

### bye（双向）

| 字段 | 类型 | 必填 |
|---|---|---|
| `type` | `"bye"` | ✅ |
| `reason` | string | ✅ |

宿主收到 `Bye` 后干净退出；stdin 走到 EOF 时宿主也会补发一条
`{"type":"bye","reason":"shutdown"}` 再退出。

### WireUsage

```json
{"prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "cache_hit_tokens": 0}
```

四个字段都可缺省。**全 0 表示"没数据"，不是估算值** —— 宿主不知道就别编。

### hook_list / hook_list_ok（v3）

| 帧 | 方向 | 字段 |
|---|---|---|
| `hook_list` | 内核 → 宿主 | `request_id`: string ✅ |
| `hook_list_ok` | 宿主 → 内核 | `request_id`: string ✅；`hooks`: HookSpec[] |

`HookSpec`：

| 字段 | 类型 | 必填 | 缺省 |
|---|---|---|---|
| `hook` | string | ✅ | — |
| `priority` | i32 | | `0` |

`priority` **小的先跑**。用整数而不是注册顺序：注册顺序取决于文件系统枚举
顺序，不可复现。

### hook_call / hook_result（v3）

| 帧 | 方向 | 字段 |
|---|---|---|
| `hook_call` | 内核 → 宿主 | `request_id` ✅；`hook` ✅；`payload`（自由形状，缺省 `{}`） |
| `hook_result` | 宿主 → 内核 | `request_id` ✅；`outcome` ✅ |

`payload` 的形状**按钩子而定**，宿主不校验内容：

| 钩子 | payload |
|---|---|
| `on_turn_begin` | `{"user_text": "..."}` |
| `on_llm_request` | `{"messages": [{"role","content"}], "stage": "decide"}` |
| `on_llm_response` | `{"text": "...", "user_text": "..."}` |
| `on_turn_end` | `{"reply": "...", "executed": bool, "task_id": ...}` |

`outcome` 是标签联合（`tag = "decision"`）：

```json
{"decision": "continue"}
{"decision": "modified", "payload": {...}}
{"decision": "blocked", "reason": "..."}
```

### tool_list / tool_list_ok（v3）

| 帧 | 方向 | 字段 |
|---|---|---|
| `tool_list` | 内核 → 宿主 | `request_id` ✅ |
| `tool_list_ok` | 宿主 → 内核 | `request_id` ✅；`tools`: WireToolSpec[] |

`WireToolSpec`：

| 字段 | 类型 | 必填 | 缺省 |
|---|---|---|---|
| `name` | string | ✅ | — |
| `description` | string | ✅ | — |
| `parameters` | JSON Schema | | `{"type":"object","properties":{}}` |

`description` **会进提示词**，写清"什么时候该用它"。
`parameters` 缺省是空对象 schema，**不是 null** —— null 会让模型以为
"参数形状未知"，而不是"不要参数"。

### tool_call / tool_result（v3）

| 帧 | 方向 | 字段 |
|---|---|---|
| `tool_call` | 内核 → 宿主 | `request_id` ✅；`tool` ✅；`arguments`（自由形状，缺省 `{}`） |
| `tool_result` | 宿主 → 内核 | `request_id` ✅；`ok` ✅；`content`；`error` |

`ok=false` 是**工具的正常回答**，不是协议错误。

---

## 为什么日志走 stderr

**stdout 是协议流。** 一行日志混进去，内核那边 `parse` 就会拿到坏帧，
症状是"插件不生效"或"请求没回"，而不是"日志格式不对"—— 排查起来要翻两边代码。

所以本宿主：

- `host.py` 的 `log()` 只写 `sys.stderr`
- 插件作者如果用 `print()`，那是插件的错；宿主自己的帧不受影响，
  但**强烈建议插件也用 `sys.stderr` 或 `logging`
- 测试里有一条 `test_no_log_lines_in_stdout` 专门守这条线：
  stdout 每一行都必须能 `json.loads` 成带 `type` 的对象

另外每个帧写完都要 `flush()`。管道有缓冲，不 flush 会让内核一直等到
进程结束才看到第一帧 —— 握手就超时了。`FrameWriter` 里锁 + flush 是硬要求。

---

## 为什么批量刷出流式帧

逐 token 一帧时，JSON 序列化 + 写管道的开销能吃掉 **LLM 延迟的 27%**
（见 `examples/isolation_cost.rs` 的评估数据）。所以每 `chunk_size`
（默认 20）个 token 才写一帧 `ChatChunk`，把这个比例压到个位数。

人眼分辨不出"每 20 字"和"每 1 字"的差别，但跨进程往返次数差 20 倍。

切分规则（`host.py` 的 `tokenize()`）：中文按字、英文按词、空白原样保留。
关键性质是 `"".join(tokenize(text)) == text` —— 任何丢空格的切法都会让
流式正文与非流式正文不一致，那是很难查的 bug。

---

## 钩子与工具（内核 v3）

`@hook` 和 `@tool` 现在**已经接通协议**。内核侧 `plugin.rs` 的 `PROTOCOL_VERSION`
已升到 3，新增 8 个帧，宿主这边由 `frames_v3.py` 实现。

这些帧**没有写进 `frames.py`**，而是单独一个模块 —— 理由：v2 的 8 个帧是稳定
契约，v3 的 8 个是新增能力。分开之后，"宿主支持到哪一版"一眼可辨，而
`frames.py` 一行没为 v3 改动。

### 钩子生命周期

```
内核                              宿主
 │  HookList{request_id}  ──────>  │
 │  <────── HookListOk{hooks[]}    │   问一次：你挂了哪些钩子
 │  HookCall{request_id,hook,      │
 │            payload}    ──────>  │
 │  <────── HookResult{outcome}    │   每次过钩子调一次
```

- `HookListOk.hooks` 为空是**显式的降级信号**，不是错误 —— v2 老宿主不认识
  `HookList`，内核据此认为"没有钩子"并照常跑
- `HookCall` 是**同步**处理的：钩子是"过路检查"，慢钩子会堵住后续所有帧。
  单个钩子超时 `HOOK_TIMEOUT_SECONDS`（10s）后**按放行处理** —— 拦下会让
  用户看到莫名的拒绝，而超时的原因可能在宿主侧
- 钩子抛异常也**按放行处理**，理由同上：不让用户背宿主的锅

### 钩子结论

```python
from plugin_api import Continue, Modified, Blocked
```

| 返回 | 线上形态 | 语义 |
|---|---|---|
| `Continue()` | `{"decision":"continue"}` | 不改，放行 |
| `Modified(payload=...)` | `{"decision":"modified","payload":...}` | 改了内容 |
| `Blocked(reason="...")` | `{"decision":"blocked","reason":"..."}` | 拦下 |

`Blocked.reason` 会**直接给到用户**，所以要是人话，不是堆栈。

多个插件挂同一个钩子时，按 `priority` 从小到大跑（负数插队）。`Blocked`
立刻短路；`Modified` 记住改动继续跑（后面的钩子看到改过的 payload），
跑完没人拦就返回**最后一次改动**。

### 工具

```
内核                              宿主
 │  ToolList{request_id}  ──────>  │
 │  <────── ToolListOk{tools[]}    │
 │  ToolCall{request_id,tool,      │
 │           arguments}   ──────>  │
 │  <────── ToolResult{ok,...}     │
```

`ToolResult.ok=false` 是**正常回答**，不是协议错误：参数不合法、外部服务
查不到、权限不足 —— 这些都要让模型看到，它据此再组织语言。工具超时
`TOOL_TIMEOUT_SECONDS`（60s）也走 `ok=false`。

工具返回值会被转成 `content` 字符串：

| 返回值 | `content` |
|---|---|
| `str` | 原样 |
| `dict` / `list` | JSON（模型读 JSON 比读 repr 准） |
| `None` | `""` |
| 其它 | `str(...)` 兜底 |

### 内核 v3 的兼容矩阵

| 组合 | 表现 |
|---|---|
| v3 内核 + 本宿主 | 全部能力 |
| v2 内核 + 本宿主 | 8 个老帧照常；钩子/工具表空（合法降级） |
| v3 内核 + v2 老宿主 | `HookList` 无人应答 → 内核认为没有钩子，正常跑 |

握手接受 `protocol_version` 为 **2 或 3**。2 仍然收，因为 v2 内核只会发老帧。

---

## 扩展一个新帧要改哪里

`frames.py` 留了两个可插拔点，加 v3 时一行没改：

1. **帧类型注册表** —— `frames.FRAME_TYPES` + `register_frame_type(cls)`。
   定义一个 `@dataclass` 帧类、声明 `TYPE` 与 `FIELDS` 表即可。
2. **字段类型注册表** —— `frames.register_kind(kind, validator=, decoder=, encoder=)`。
   v3 的 `hook_specs` / `tool_specs` / `hook_outcome` / `json_value` 就是这样接进来的，
   `frames.py` 本身不认识钩子和工具。

分发点在 `PluginHost.handle()`，加两个 `isinstance` 分支就行。

---

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s tests -v
```

162 条，全部用标准库 `unittest`。核心用例走**真实子进程 + 管道**：
写 stdin、读 stdout、逐帧断言。只测函数会漏掉"日志漏进 stdout"
"忘了 flush"这类 bug，而那恰好是这套协议最容易踩的坑。

| 文件 | 覆盖 |
|---|---|
| `tests/test_frames.py` | v2 的 8 种帧往返、缺省字段、坏帧报错、扩展点 |
| `tests/test_plugin_api.py` | 装饰器注册、绑定、能力过滤、`invoke` |
| `tests/test_loader.py` | 清单解析、坏插件隔离、同名模块共存 |
| `tests/test_host.py` | 握手、非流式、流式、生命周期、stdout 纯净性 |
| `tests/test_v3.py` | v3 的 8 种帧、钩子三种结论、工具成功/失败/超时、v2 兼容 |

单独跑一个文件：

```bash
python -m unittest tests.test_host -v
```

---

## 文件说明

| 文件 | 职责 |
|---|---|
| `frames.py` | v2 的 8 个帧 + 编解码框架 + 严格校验 + 两个扩展点 |
| `frames_v3.py` | v3 的 8 个钩子/工具帧（用 `frames.py` 的扩展点接入） |
| `plugin_api.py` | 装饰器、注册表、`ChatReply`、钩子结论再导出 |
| `loader.py` | 清单解析、目录扫描、动态 import、失败隔离 |
| `host.py` | 主进程：读循环、分发、流式、钩子、工具、退出 |
| `examples/echo/` | 最小可跑示例（chat + hook + tool） |
| `examples/demo.py` | 人肉内核：灌一串帧，看宿主回什么 |
| `host.example.json` | 配置示例 |
| `tests/` | 162 条 unittest |

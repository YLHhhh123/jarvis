# 跨进程插件钩子（协议 v3）

Jarvis 内核内置的钩子能力位：**决策部在主流程的 4 个时机回调插件宿主进程**。

插件跑在独立进程里（Python / Node / 任何能读写 JSON Lines 的东西）。决策部通过
`PluginFrame` 与它通信。协议版本 **3**。

---

## 为什么是 4 个钩子，不是 24 个

AstrBot 有 24 个钩子点。归并的依据不是「名字像不像」，而是**决策部主流程上真正
存在的分歧点** —— 一个钩子能做的事，取决于它站在流程的哪个位置上：

| 这里的钩子 | 覆盖 AstrBot 的哪些点 | 能做什么 |
|---|---|---|
| `on_turn_begin` | 收到消息、预处理、是否响应、限流、唤醒词 | 改写用户输入 / 拦下整轮 |
| `on_llm_request` | 请求前改上下文、注入人格、拼工具说明、改模型参数 | 改写 messages / 拦下这次调用 |
| `on_llm_response` | 拿到回复后改写、过滤、补格式、算 token | 改写回复 / 用原因替换回复 |
| `on_turn_end` | 发送后统计、写历史、清理会话状态、失败回调 | 只通知（旁路） |

那 20 个没被单独建模的钩子，做的事全都落在这 4 个时机里的某一个上。做成 24 个帧
只是让宿主多写 24 个 `match` 分支，而每个分支能拿到的数据一模一样。

---

## 传输

与 `Chat` 帧共用同一条管道：**stdin 读、stdout 写、一行一个 JSON**。
日志一律走 **stderr** —— stdout 混进一行日志就会让对端的行解析器读到坏帧。

```
决策部                              插件宿主进程
  │  Hello {protocol_version:3}  ──>  │
  │  <──────────────  Ready           │
  │  HookList                    ──>  │   「你挂哪些钩子？」
  │  <──────────────  HookListOk      │   [{hook, priority}, ...]
  │  ToolList                    ──>  │   「你注册哪些工具？」
  │  <──────────────  ToolListOk      │   [{name, description, parameters}, ...]
  │                                   │
  │  HookCall {hook, payload}    ──>  │   一轮对话里按需调用
  │  <──────────────  HookResult      │   Continue / Modified / Blocked
  │                                   │
  │  ToolCall {tool, arguments}  ──>  │   模型主动选择调用工具时
  │  <──────────────  ToolResult      │   {ok: true, content} / {ok: false, error}
```

**每个请求帧都带 `request_id`，响应帧必须原样带回。** 一个宿主进程会同时服务多个
请求，没有 id 就无法配对，那个请求会一直等到超时。

---

## 帧的 JSON 形状

所有帧都是 `{"type": "<变体名>", ...}`，变体名蛇形。

### `HookList` / `HookListOk` —— 钩子清单

```json
{"type": "hook_list", "request_id": "hook-0"}
```

```json
{
  "type": "hook_list_ok",
  "request_id": "hook-0",
  "hooks": [
    {"hook": "on_turn_begin",   "priority": -10},
    {"hook": "on_llm_request",  "priority": 0},
    {"hook": "on_turn_end",     "priority": 100}
  ]
}
```

| 字段 | 类型 | 含义 |
|---|---|---|
| `request_id` | string | 配对用，原样带回 |
| `hooks[].hook` | string | 钩子名，必须是下面 4 个之一 |
| `hooks[].priority` | i32 | **小的先跑**。缺省 `0` |

`priority` 用整数而不是「注册顺序」：注册顺序取决于文件系统枚举，不可复现。
整数是显式的 —— 想插到最前面就写负数，想垫底就写很大。

**空数组是完全合法的回答**，含义是「我什么都不挂」。决策部据此把钩子表当成空表，
后续一轮对话里一个钩子帧都不发。这是 v3 的向后兼容落点 —— 见下文。

宿主报了决策部不认识的钩子名会被**忽略**（不是错误）。那是「宿主比决策部新」的
正常情况。

### `HookCall` / `HookResult` —— 调钩子

```json
{
  "type": "hook_call",
  "request_id": "hook-2",
  "hook": "on_llm_request",
  "payload": {"stage": "decide", "messages": [{"role": "system", "content": "…"}]}
}
```

```json
{"type": "hook_result", "request_id": "hook-2", "outcome": {"decision": "continue"}}
```

```json
{
  "type": "hook_result",
  "request_id": "hook-2",
  "outcome": {"decision": "modified", "payload": {"messages": [ … ]}}
}
```

```json
{
  "type": "hook_result",
  "request_id": "hook-2",
  "outcome": {"decision": "blocked", "reason": "这条消息被限流了"}
}
```

`outcome` 是**带判别式**的联合类型，靠 `decision` 字段 match，不要靠「有没有
payload 字段」猜：

| `decision` | 附带的字段 | 语义 |
|---|---|---|
| `continue` | — | 不改，放行 |
| `modified` | `payload` | 改了内容，形状按钩子而定（见下） |
| `blocked` | `reason` | 拦下。`reason` **会直接给用户看**，所以写人话，不要堆栈 |

### `ToolList` / `ToolListOk` —— 工具清单

```json
{"type": "tool_list", "request_id": "hook-1"}
```

```json
{
  "type": "tool_list_ok",
  "request_id": "hook-1",
  "tools": [
    {
      "name": "search_notes",
      "description": "在笔记库里搜索。用户问『我之前记过什么』时用它。",
      "parameters": {
        "type": "object",
        "properties": {
          "query": {"type": "string", "description": "关键词"},
          "limit": {"type": "integer", "default": 10}
        },
        "required": ["query"]
      }
    }
  ]
}
```

| 字段 | 类型 | 含义 |
|---|---|---|
| `name` | string | 工具名。模型用它调用，**挑得像动词**（`search_notes` 而不是 `notes`） |
| `description` | string | **这段文字会进提示词**。写清「什么时候该用它」，不只是「它是什么」 |
| `parameters` | JSON Schema | 必须是 `{"type":"object","properties":{…}}` 形状。省略时补一个空 object schema |

`parameters` 是**标准 JSON Schema**，不是自定义格式 —— 宿主侧通常已经有现成的
schema 想直接复用。别写成 `null`：模型会理解成「参数形状未知」然后乱猜。

### `ToolCall` / `ToolResult` —— 调工具

```json
{
  "type": "tool_call",
  "request_id": "hook-5",
  "tool": "search_notes",
  "arguments": {"query": "会议", "limit": 3}
}
```

```json
{"type": "tool_result", "request_id": "hook-5", "ok": true, "content": "找到 3 条…"}
```

```json
{"type": "tool_result", "request_id": "hook-5", "ok": false, "error": "缺少参数 query"}
```

**失败也是正常回答**：同一个帧带 `ok: false` + `error`。不要用协议错误（断连 / 不回帧）
来表达「参数不合法」—— 模型需要看到「这个工具试过了但没成」，才能换个说法回用户。

---

## 4 个钩子的语义与时机

### `on_turn_begin`

**何时**：一轮对话刚开始，用户输入非空之后、任何模型调用之前。

**payload 给你的**：

```json
{"user_text": "小助手 帮我查天气"}
```

**`modified` 时回什么**：

```json
{"payload": {"user_text": "帮我查天气"}}
```

改写后的文本会成为这一轮的**用户原话**：它进 `objective`、进提示词、进历史。
这正是「去唤醒词 / 去前缀 / 规范化空格」类预处理钩子的用法。

**`blocked` 时**：整轮直接结束，`reason` 作为回复返回给用户，**一次模型都不调**。
「限流 / 黑名单 / 唤醒词不匹配」需要的正是这个 —— 省掉的是整轮模型调用的钱和时间。

`reason` 为空时决策部会回一句中性文案（`（本轮已被拦下）`），不会静默。

### `on_llm_request`

**何时**：每次调模型之前。一轮里会被调 **1–3 次**（意图判断 / 内部工具汇总 /
执行结果汇总），所以 payload 带 `stage` 让你分辨：

```json
{
  "stage": "decide",
  "messages": [
    {"role": "system", "content": "…"},
    {"role": "user",   "content": "…"}
  ]
}
```

| `stage` | 何时 |
|---|---|
| `decide` | 意图判断（要不要交给执行部） |
| `summarize` | 执行结果汇总 |
| `summarize_internal` | 内部工具结果汇总 |

**`modified` 时回什么**：

```json
{"payload": {"messages": [{"role": "system", "content": "改写后的"}, …]}}
```

回整个 `messages` 数组（不是增量 patch）。决策部会**整份替换**。

两个防御性规则：

- `payload` 里没有 `messages` → 当成「没改」，保留原提示词。你可以只改别的字段。
- `messages` 是空数组 → **忽略这次改写**，保留原提示词。空 messages 会让上游 400，
  而错误信息里看不到「是钩子清空的」。

`blocked` 时那个位置的模型调用被跳过，走该位置原有的降级路径（`decide` 时直接回
`reason`；两个 `summarize` 时退回执行记录 / 原始工具结果）。

### `on_llm_response`

**何时**：回复定稿之后、交给调用方之前。**所有路径都会过** —— 包括
「模型说不用执行、直接给 `direct_reply`」那条没有 LLM 生成环节的路径。

```json
{"text": "模型的回复原文", "user_text": "用户的原话"}
```

**`modified` 时回什么**：

```json
{"payload": {"text": "改写后的回复"}}
```

**`blocked` 时**：用 `reason` **替换**回复。模型的话已经在手里了，此时「拦下」唯一
可实现的语义就是「别把这段发出去」；完全静默（空回复）会让用户以为被无视。所以
把原因交给他，至少让他知道发生了什么。

> **流式回复的边界**：真流式（模型边生成边吐字）的增量**不过**这个钩子 ——
> 逐字改写会让用户看到文字不断被替换，比不改写更糟。代价是「流式回复不受
> `on_llm_response` 影响」。

### `on_turn_end`

**何时**：一轮结束，回复已定稿。等价于 AstrBot 的 `after_message_sent`。

```json
{"reply": "最终回复", "executed": true, "task_id": "task-abc-123"}
```

`task_id` 在 `executed=false` 时是 `null`。

**返回值被忽略** —— 这个时机是**纯旁路**。回复已经交出去了（流式里已经吐出去了），
此时改写它没有任何人能收到。该做的是「记一笔」：统计、写历史、清理会话状态。

`blocked` 的一轮**也会**收到 `on_turn_end`，宿主的统计不能漏掉被拦的轮次。

---

## 一轮对话里的调用顺序

```
on_turn_begin
  ↓
on_llm_request (stage=decide)
  ↓   ← 若这里 blocked / begin blocked，后面的都不发生
[执行部 / 内部工具]（可选）
  ↓
on_llm_request (stage=summarize 或 summarize_internal)
  ↓
on_llm_response        ← 改写最终回复的唯一时机
  ↓
on_turn_end
```

只发**宿主声明过**的钩子的帧。没声明的时机一个字节都不发。

---

## 失败语义（这是最重要的部分）

**钩子失败不会拖垮一轮对话。**

| 情况 | 决策部的处理 |
|---|---|
| 钩子超时（默认 5 秒） | 记 warn，当作 `continue` |
| 钩子进程死 / 连接断 | 记 warn，当作 `continue`；后续调用**快速失败**（不再等超时） |
| 钩子 panic | 记 warn，当作 `continue`（panic 在独立 task 里被接住） |
| 钩子返回错误帧 | 记 warn，当作 `continue` |
| 钩子没声明这个时机 | 直接跳过，不发帧 |
| `HookList` 查询失败 | 按「没有钩子」处理，整轮正常跑 |

理由：钩子是**加分项**。用户问「今天天气怎么样」，模型明明能答，却因为某个插件
想往提示词里插一句问候而崩掉整轮 —— 那不可接受。

**工具调用**的失败语义不同：协议层失败（超时 / 断连）是错误，但 `ok: false` 是
**业务结果**，会原样交给模型。

---

## 向后兼容

协议版本 **3**。升降级顺序不可控，两个方向都不能坏：

**宿主没升（老宿主只认 v2）**

- 握手时版本号不匹配 → 决策部**在握手期报错**，不会等到某帧解析失败才发现。
- 若老宿主出于宽容回了 `Ready` 但版本号写成 3，它对 `HookList` 会忽略或断开 →
  决策部把它收敛成「空钩子表」，整轮正常跑。
- 空钩子表 = 主流程**零额外开销**：每个调用点先问 `is_active()`，为假时连 payload
  都不构造，没有 clone、没有序列化、没有 await 点。

**决策部没升（老决策部发 v2 帧）**

- 老决策部不发 `HookList` / `HookCall`，宿主根本不会被调到。
- 老决策部发 `Chat` 不带 `stream`，按非流式处理（见 v2 的兼容说明）。

版本历史：

| 版本 | 加了什么 | 老宿主不认时的表现 |
|---|---|---|
| 1 | `Hello` / `Ready` / `Chat` / `ChatOk` / `ChatErr` / `Bye` | — |
| 2 | `ChatChunk` / `ChatDone`（流式） | 回 `ChatOk`，失去逐字效果 |
| 3 | 钩子 4 帧 + 工具 4 帧 | 钩子表为空，正常跑 |

---

## 最小 Python 宿主骨架

只写框架：握手、清单、分发。业务由 `on_hook` / `on_tool` 填空。

```python
#!/usr/bin/env python3
"""最小 Jarvis 钩子宿主。

协议：stdin 读一行一个 JSON 帧，stdout 写一行一个 JSON 帧。
日志必须走 stderr —— stdout 是协议流。
"""
import json
import sys

PROTOCOL_VERSION = 3

# 你挂了哪些钩子。priority 小的先跑。
HOOKS = [
    {"hook": "on_turn_begin",  "priority": 0},
    {"hook": "on_llm_request", "priority": 0},
    {"hook": "on_llm_response","priority": 0},
    {"hook": "on_turn_end",    "priority": 0},
]

# 你注册的工具。parameters 是标准 JSON Schema。
TOOLS = [
    {
        "name": "ping",
        "description": "拍一下，回 pong。用来验证工具通路是否打通。",
        "parameters": {"type": "object", "properties": {}},
    },
]


def log(msg):
    print(f"[host] {msg}", file=sys.stderr, flush=True)


def send(frame):
    sys.stdout.write(json.dumps(frame, ensure_ascii=False) + "\n")
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# 业务：这两个函数是你要填的地方
# ---------------------------------------------------------------------------

def on_hook(hook, payload):
    """返回 HookOutcome 的 dict。

    - {"decision": "continue"}
    - {"decision": "modified", "payload": {...}}   # 形状按钩子而定
    - {"decision": "blocked",  "reason": "..."}
    """
    if hook == "on_turn_begin":
        text = payload.get("user_text", "")
        # 例：去掉唤醒词
        for wake in ("小助手", "hey jarvis"):
            if text.startswith(wake):
                return {"decision": "modified",
                        "payload": {"user_text": text[len(wake):].strip()}}
        return {"decision": "continue"}

    if hook == "on_llm_request":
        # payload["stage"] 是 decide / summarize / summarize_internal
        # 注意 model 只看 decide 那次 —— 按需过滤
        return {"decision": "continue"}

    if hook == "on_llm_response":
        # 例：改写回复
        # return {"decision": "modified", "payload": {"text": payload["text"] + "。"}}
        return {"decision": "continue"}

    return {"decision": "continue"}


def on_tool(name, arguments):
    """返回 (ok: bool, content: str, error: str)。"""
    if name == "ping":
        return True, "pong", ""
    return False, "", f"未知工具：{name}"


# ---------------------------------------------------------------------------
# 协议循环
# ---------------------------------------------------------------------------

def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            frame = json.loads(line)
        except json.JSONDecodeError as e:
            log(f"坏行已跳过：{e}")
            continue

        kind = frame.get("type")
        rid = frame.get("request_id")

        if kind == "hello":
            if frame.get("protocol_version") != PROTOCOL_VERSION:
                send({"type": "bye",
                      "reason": f"协议版本不匹配：我方 {PROTOCOL_VERSION}"})
                return 1
            send({
                "type": "ready",
                "protocol_version": PROTOCOL_VERSION,
                "host_id": "python-host",
                "loaded": ["my-plugin"],
                "notes": [],
            })

        elif kind == "hook_list":
            send({"type": "hook_list_ok", "request_id": rid, "hooks": HOOKS})

        elif kind == "tool_list":
            send({"type": "tool_list_ok", "request_id": rid, "tools": TOOLS})

        elif kind == "hook_call":
            try:
                outcome = on_hook(frame["hook"], frame.get("payload") or {})
            except Exception as e:                     # 钩子崩了不能拖垮对话
                log(f"钩子 {frame.get('hook')} 抛异常，按放行处理：{e}")
                outcome = {"decision": "continue"}
            send({"type": "hook_result", "request_id": rid, "outcome": outcome})

        elif kind == "tool_call":
            try:
                ok, content, error = on_tool(frame["tool"],
                                            frame.get("arguments") or {})
            except Exception as e:
                ok, content, error = False, "", str(e)
            send({"type": "tool_result", "request_id": rid,
                  "ok": ok, "content": content, "error": error})

        elif kind == "chat":
            # 这个宿主不提供对话能力。回一个明确的错误，
            # 别静默不响应 —— 那会让决策部等到超时。
            send({"type": "chat_err", "request_id": rid,
                  "kind": "unsupported", "message": "本宿主不提供对话能力"})

        elif kind == "bye":
            send({"type": "bye", "reason": "响应退出请求"})
            return 0

        else:
            # 不认识的帧：跳过，不要崩。对端可能是个更新的版本。
            log(f"忽略不认识的帧：{kind}")


if __name__ == "__main__":
    sys.exit(main() or 0)
```

### 骨架里三个容易踩的坑

1. **`sys.stdout` 必须逐帧 flush**。缓冲住的响应等于「决策部一直等到超时」。
2. **日志一律 stderr**。往 stdout 打一行调试信息，对端就读到一个坏帧。
3. **`except` 要包住业务函数**。你的钩子抛异常时回 `continue` 比让决策部
   等满 5 秒超时好得多 —— 虽然决策部两条路都能兜住，但快的那条体验更好。

---

## 决策部这一侧怎么挂

```rust
use jarvis_brain::plugin::remote_hooks::{HookDispatcher, RemoteHookHost};

// 起宿主进程并握手（成功之后钩子表与工具表都已经拿到）
let host = RemoteHookHost::spawn("python", &["host.py".into()]).await?;
let dispatcher = HookDispatcher::new(std::sync::Arc::new(host))
    .with_timeout(std::time::Duration::from_millis(500));  // 可选

let orchestrator = Orchestrator::new(llm, executor, config)
    .with_hooks(dispatcher);
```

**不调 `with_hooks`** 等于钩子全关。默认构造出来的编排器行为与加钩子能力之前
**逐字一致** —— 这是本次改造的硬约束，有一条测试专门钉它。

超时默认 5 秒（钩子是本地代码的回调，不是模型生成）。工具调用默认 30 秒
（会真的去干活）。

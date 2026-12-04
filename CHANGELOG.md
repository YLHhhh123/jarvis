# 更新日志

## [未发布]

### 架构：三处插件化重构

本轮把三个层次都改成了「稳定内核 + 可替换插件」，现有实现零改动。

#### 决策部（jarvis-brain）

```
kernel/   5,781 行   稳定内核（orchestrator / session / error / stats）
plugin/   2,140 行   抽象层：6 种能力 trait + 注册表
builtin/  2,092 行   8 个插件壳
```

- 六种能力：`ChatProvider` / `Audio` / `Recall` / `Tools` / `Persona` / `Team`
- 两条加载路径：`load(id, cfg)` 从配置构造、`install_*(...)` 由装配方注入运行时对象
- `Arc<LlmClient>` → `Arc<dyn ChatProvider>` 用 unsize 强制转换，零成本
- 现有 24 个实现文件 MD5 全部未变

#### 执行部（jarvis-exec）

```
kernel/     757 行   error / process
plugin/     875 行   ExecBackend + BackendRegistry
builtin/  3,077 行   local + mcp
```

- 五种执行能力：`LocalProcess` / `McpTool` / `HttpRequest` / `Container` / `RemoteNode`
- **新增 MCP 支持**：JSON-RPC 2.0 over stdio，完整握手与工具调用
- 任务路由靠 `can_handle`：普通命令给 local，`mcp:server.tool {...}` 给 MCP
- `preflight` 让后端接单前自查，保持「Ack → Done」状态机闭环

#### 消息适配器（adapters/core）

已有插件框架（5 个平台），本轮补齐：

- **成员身份**：`MemberRole`（6 种）+ `MemberDirectory` + 会话上下文注入
- **语音**：`MediaProcessor` 转写 + 语音回复，4 层降级不丢消息
- **安全**：循环保护（时序锚点 + 冷却）、允许列表、群级规则

### 新增能力

#### 多智能体团队

主代理接收用户消息，判断该自己答还是下发给专门智能体（coder / researcher / ops），汇总后回复。

**防递归两道保险**：
1. 智能体的 `ToolRegistry` 里根本不注册 `delegate_task`
2. handler 里检查 `is_sub_agent`，在任何参数解析之前拒绝

#### 语音转文字（大脑一等能力）

```
SttRouter（降级链）
├── LocalSttBackend     本地 CLI（whisper.cpp 之类）
├── OpenAiSttBackend    HTTP（OpenAI 兼容）
└── MockSttBackend      测试
```

配置 `backends = ["local", "openai"]` 即本地优先、失败回落 HTTP。

#### OpenAI 兼容接口

```
GET  /v1/models
POST /v1/chat/completions          含 SSE 流式
POST /v1/audio/transcriptions      multipart
POST /v1/audio/speech              返回音频二进制
```

支持把音频直接塞进 `chat/completions`（base64 或 `input_audio` 分片），一轮完成转写 + 对话。

#### 向量语义检索

- 新增 `jarvis index` 子命令（`status` / `rebuild`）
- 修复 `rebuild` 不落盘的缺陷（此前报「成功」但索引文件不存在）
- `doctor` 区分「已生效」与「配置了但没生效」

### 修复

| 缺陷 | 影响 |
|---|---|
| `[exec] allowed_commands` 在 serve/chat 模式完全失效 | 用户以为限制了执行面，实际全开 |
| `[exec] max_concurrent` 硬编码 4 | 配置改了没效果 |
| `index rebuild` 不写盘 | 报成功但索引不存在 |
| `[memory] top_k` / `half_life_hours` 不生效 | 只被 doctor 展示，从未传给召回器 |
| 路径穿越 `..\bin\sh` 在 Linux 绕过 | 安全漏洞 |
| `pkill -P` 循环两轮漏杀孙进程 | 3 层嵌套残留 |
| Windows 路径 TOML 转义 | 4 个测试在 Windows 必然失败 |
| 测试被 `HTTP_PROXY` 污染 | 随机失败，耗时 15s → 1.17s |

### 测试

```
Rust        1,075
适配器        1,077
──────────────────
合计        2,152
```

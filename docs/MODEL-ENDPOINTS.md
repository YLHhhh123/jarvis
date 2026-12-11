# 模型端点：只认协议，不认厂商

> 这份文档解释一件事：为什么配置里**没有**任何厂商的地址和模型名。

## 一、设计决定

Jarvis 只认一个协议：**OpenAI 兼容的 `/chat/completions`**。

不预置任何厂商的：

- 接口地址（`base_url`）
- 模型名（`model`）
- 凭据字段

配置里那些 `""` 是**故意留空的**，不是没写完。

## 二、为什么

### 预置厂商列表会烂掉

任何一个预置列表都会面临三个问题：

1. **地址会变**。厂商改域名、换路径、加区域前缀，预置的那份就是错的。
2. **模型会下架**。今天写进去的模型名，三个月后可能 404。
3. **永远不够全**。列 46 家就会有人问第 47 家；列 100 家还是一样。

而每加一家，就多一份「这个地址对不对」的维护负担 —— 那份负担最终落在
使用者身上：他得先猜「我填的这个是不是被特殊处理过」。

### 协议是稳定的，厂商不是

`/chat/completions` 这个形状已经被几十种实现支持：自建的 llama.cpp、
vLLM、Ollama、LM Studio，各类网关（one-api / new-api / LiteLLM），
以及几乎所有云服务。

所以正确的抽象层次是**协议**，不是**厂商**。

### 留空让「填错」变得可见

`base_url` 留空时，启动会立刻报错并指出字段：

```
llm.base_url 为空：需要 OpenAI 兼容端点，例如 http://127.0.0.1:3000/v1
```

这比预置一个「看起来能用但其实不通」的默认值好。默认值会让问题延后到
第一次对话时才暴露，而那时错误信息是「连接失败」，指不回配置。

## 三、怎么填

### 最小配置

```toml
[llm]
base_url = "http://127.0.0.1:8080/v1"
model = "你的模型名"
```

`api_key` 可以不写（走环境变量 `JARVIS_LLM_KEY`）。

### 常见的几种

| 场景 | base_url 形态 |
| --- | --- |
| 本地 llama.cpp / LM Studio | `http://127.0.0.1:8080/v1` |
| 本地 Ollama | `http://127.0.0.1:11434/v1` |
| 自建网关（one-api 等） | `https://你的网关/v1` |
| 云端服务 | `https://厂商端点/v1` |

### 关于 `/v1`

带不带都能用。客户端的处理是：

- 已经以 `/chat/completions` 结尾 → 原样使用
- 否则 → 拼上 `/chat/completions`

所以下面三种写法等价：

```toml
base_url = "http://host/v1"
base_url = "http://host/v1/"
base_url = "http://host/v1/chat/completions"
```

### 嵌入模型

`[embedding]` 段同理。它的 `base_url` 留空时会**复用 `[llm]` 的端点** ——
多数网关的对话与向量在同一个地址下。

`[embedding].model` 留空则语义检索不可用，记忆检索降级为关键词匹配。
这是**降级**，不是故障：系统照常工作，只是召回质量低一些。

## 四、一个例外要说清楚

`[audio.stt]` / `[audio.tts]` 段有 `backends` 概念，可以同时配
「本地后端」和「OpenAI 兼容后端」并按优先级降级。

那不是厂商预置，是**能力选择**：本地模型（如 whisper.cpp）和远端
API 的取舍。地址同样留空由你填。

## 五、如果你真的想要「一键切换厂商」

不要加预置列表。正确做法是在**你自己的**配置管理里维护几份
`jarvis.toml`，用 `--config` 切换：

```bash
jarvis serve --config ~/.config/jarvis/local.toml
jarvis serve --config ~/.config/jarvis/cloud.toml
```

仓库里不带任何一家厂商的名字，这是刻意的。

## 六、相关文件

- `jarvis.toml.example` —— 模板，`""` 处必填
- `crates/jarvis/src/config_file.rs` —— `validate()` 里的校验与错误信息
- `crates/jarvis-brain/src/llm/client.rs` —— `endpoint()` 的拼接容错

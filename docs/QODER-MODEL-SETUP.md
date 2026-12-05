# 如何给子代理指定 qoder 渠道的模型

> 文档日期：2026-12-05
> 适用：DSH desktop profile
> 目的：让子代理用 `mmodel`（MiniMax）+ Max 思考强度写前端

---

## 一、问题现象

派子代理时指定 provider，报错：

```
list_subagent_models(provider="qoder1")
→ Error: LLM provider "qoder1" is not allowed for this Session

list_subagent_models(provider="qoder-global")
→ Error: LLM provider "qoder-global" is not allowed for this Session
```

试遍所有 provider 只有 `homeapi` 能用：

```
qoder1         → not allowed
qoder2         → not allowed（这个 id 不存在）
qoder-global   → not allowed
qoder          → not allowed
desktop        → not allowed
homeapi        → ✅ 唯一可用
```

---

## 二、根因：子代理模型白名单

**位置**：`A:\DSH\.dsh\profiles\desktop\cordis.patch.yml`

**行号**：约 168-176

**原文**：

```yaml
- id: subagent-model-selection-settings
  name: "@deepseek-ai/dsh-tool-subagent/model-selection-settings"
  config:
    enabled: true
    allowedModels:
      - provider: homeapi
        model: sensenova-6.8-flash
      - provider: homeapi
        model: sensenova-6.8-flash-lite
```

这个 `allowedModels` 就是白名单。**不在表里的 provider 一律拒绝**，
报错文案统一是 `LLM provider "xxx" is not allowed for this Session`。

注意 `qoder2` 这个 id **压根不存在** —— 实际渠道只有 `qoder`（CN）
和 `qoder-global`（Global），它们的 provider 分别是 `qoder1` 和 `qoder-global`。

---

## 三、qoder 渠道有哪些模型

### 3.1 从插件里读（正确做法）

模型清单**不在配置里**，是运行时从远程网关拉取的。
两个状态文件：

```
A:\DSH\.dsh\.qoder-connect-state.json          → qoder CN（provider: qoder1）
A:\DSH\.dsh\.qoder-global-connect-state.json   → qoder Global（provider: qoder-global）
```

读取方式（PowerShell）：

```powershell
$d = Get-Content "A:\DSH\.dsh\.qoder-connect-state.json" -Raw | ConvertFrom-Json
"provider: $($d.provider)"
"modelCount: $($d.modelCount)"
$d.models | ForEach-Object { "  $($_.id)  rate=$($_.rate)" }
```

### 3.2 qoder CN（provider: `qoder1`）实测 15 个模型

| id | 倍率 | 说明 |
|---|---|---|
| `auto` | 0.3 | 自动选 |
| `fast` | — | 快速档 |
| `qmodel_latest` | 0.4 | Qwen 最新 |
| `qmodel_38max` | 0.2 | Qwen3.8-Max |
| `qfmodel` | 0.04 | Qwen Flash（最便宜） |
| **`mmodel`** | **0.1** | **MiniMax** |
| **`mmodel_latest`** | — | **MiniMax 最新** |
| `jmodel` | 0.3 | — |
| `dmodel` | 0.5 | DeepSeek |
| `dfmodel` | 0.1 | DeepSeek-Flash |
| `gmodel_latest` | 0.8 | Gemini 最新 |
| `gmodel` | 0.8 | Gemini |
| `gfmodel` | 0.1 | Gemini Flash |
| `kmodel_latest` | 1 | Kimi-K3（最贵） |
| `kmodel` | 0.8 | Kimi |

### 3.3 qoder Global（provider: `qoder-global`）19 个模型

| id | 倍率 | id | 倍率 |
|---|---|---|---|
| `auto` | 0.3 | `mmodel` | **0.1** |
| `ultimate` | 2 | `mmodel_latest` | 0.16 |
| `fast` | 0.6 | `jmodel` | 0.18 |
| `efficient` | 0 | `kmodel_latest` | 1 |
| `smodel` | 8 | `kmodel` | 0.8 |
| `cmodel` | 4 | `gmodel_latest` | 0.8 |
| `qmodel_latest` | 0.4 | `gmodel` | 0.8 |
| `qmodel_38max` | 0.5 | `gfmodel` | 0.1 |
| `qfmodel` | 0.1 | `dmodel` | 0.5 |
| | | `dfmodel` | 0.1 |

比 CN 多出 `ultimate`（2×）、`smodel`（8×，最贵）、`cmodel`（4×）、
`efficient`（0，免费档）。两个渠道的 `mmodel` 倍率都是 0.1，用哪个都行。

### 3.4 命名规律

```
<首字母>model[ _latest | _38max ]
  m = MiniMax
  q = Qwen
  d = DeepSeek
  g = Gemini
  k = Kimi
  j = 未知
  f 后缀 = Flash 快速版
```

所以 **`mmodel` 就是 MiniMax**，你说找的「minimax M4」在这个渠道里
对应的应该是 `mmodel` 或 `mmodel_latest`（**具体版本号插件不暴露**，
只给 key，真实版本要看上游返回）。

---

## 四、思考强度支持情况（重要）

插件源码 `lib/providers/qoder/index.js` 里有一张实测表（2026-10-06 抓的）：

| 模型 | key | is_reasoning | 支持的档位 |
|---|---|---|---|
| DeepSeek-Flash | `dfmodel` | **false** | high / max / low |
| Kimi-K3 | `kmodel_latest` | **false** | high / low / max |
| Qwen3.8-Max | `qmodel_38max` | true | xhigh / low / medium |
| Qwen3.7-Plus | `qmodel` | true | （空） |

**关键点**：`is_reasoning` **不等于**「支不支持思考档位」。
真正的档位声明在 `thinking_config.enabled.efforts` 里，逐模型不同。

例如 DeepSeek-Flash 标 `false`，但它**支持 high/max/low 三档** ——
因为 `is_reasoning` 的含义是「是否专用思考模型」，Flash 系列不是。

### mmodel 的档位

源码注释里只提到「**mmodel 的无思考**」，**没有出现在档位表里**。

这意味着两种可能：
1. MiniMax 不支持思考档位（选 Max 无效）
2. 档位声明是动态的，需要远程目录返回

**建议**：先试 `mmodel` + max。如果 DSH 拒绝这个组合，换 `dfmodel`
（明确支持 high/max/low，倍率同为 0.1，价格一样）。

---

## 五、怎么改

### 方案 A：放宽白名单，允许全部 qoder 模型（推荐）

编辑 `A:\DSH\.dsh\profiles\desktop\cordis.patch.yml`，
把 `allowedModels` 改成：

```yaml
- id: subagent-model-selection-settings
  name: "@deepseek-ai/dsh-tool-subagent/model-selection-settings"
  config:
    enabled: true
    allowedModels:
      - provider: homeapi
        model: sensenova-6.8-flash
      - provider: homeapi
        model: sensenova-6.8-flash-lite
      # --- 新增：qoder CN ---
      - provider: qoder1
        model: mmodel
      - provider: qoder1
        model: mmodel_latest
      - provider: qoder1
        model: dfmodel
      # --- 新增：qoder Global（可选） ---
      - provider: qoder-global
        model: mmodel
```

**已核实**：`qoder-global` 确实有 `mmodel`（rate=0.1）与 `mmodel_latest`（rate=0.16），
见 3.3 的完整表。两个渠道倍率相同，用哪个都行。

### 方案 B：只加 mmodel 一个

```yaml
      - provider: qoder1
        model: mmodel
```

### 改完之后

1. **重启 DSH**（`cordis.patch.yml` 是启动时读的，热加载不一定生效）
2. 验证：

```
list_subagent_models(provider="qoder1")
```

应该返回 `mmodel` 而不是报错。

---

## 六、改完怎么派代理

```
subagent(
  provider: "qoder1",
  model: "mmodel",
  reasoning_effort: "max",   // 若不支持会报错，改 "high" 或删掉
  description: "前端继续开发",
  prompt: "..."
)
```

---

## 七、附：为什么之前找不到

我一开始查的是 `C:\Users\27178\.dsh`，那里确实有 qoder 目录和状态文件，
但**不是这个会话用的**。

正确的是环境变量指的那个：

```
DSH_HOME = A:\DSH\.dsh
DSH_PROFILE = desktop
DSH_PROFILE_DIR = A:\DSH\.dsh\profiles\desktop
```

**教训**：先看 `$env:DSH_HOME`，不要凭 `$env:USERPROFILE\.dsh` 猜。

---

## 八、相关文件清单

```
A:\DSH\.dsh\
├── .qoder-connect-state.json           qoder CN 状态（15 模型）
├── .qoder-global-connect-state.json    qoder Global 状态（19 模型）
├── connect-channels.json               渠道清单（qoder / qoder-global）
└── profiles\desktop\
    ├── cordis.yml                      profile 根（空列表）
    ├── cordis.patch.yml                ← 白名单在这里
    └── cordis.patch.yml.bak-*          历史备份（改前可参考）
```

插件源码位置（模型定义与档位逻辑）：

```
A:\DSH\.dsh\profiles\desktop\node_modules\dsh-workbuddy-trae-qoder-connect\
└── lib\providers\qoder\index.js        2951 行，模型目录 + 档位解析
```

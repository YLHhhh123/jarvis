# 移植判定规则与逐项决定

> 这份文档是移植工作的**唯一口径**。任何与它冲突的决定都以它为准。
> 代理遇到本文档未覆盖的重叠**必须先报告**，不许自行决定。

## 一、三条判定规则

### 规则 1：编排器优先于被编排者

一个插件如果**驱动另外几个插件**（通过 `exported_hooks()` 或阶段表），
那就只做它，被驱动的那些做成它的阶段实现。

**理由**：被编排者的生命周期、调用顺序、错误处理都由编排器定义。
单独重写它们，等于把编排逻辑复制两遍 —— 两份迟早分叉，而且分叉后
「为什么这个注入没生效」要跨两个插件排查。

### 规则 2：能力优先于实现

两个插件干同一件事时，只保留**能力更完整**的那个。

但「完整」必须是**核实过的**，不能凭名字相似就判。核实方法：
读两者的 `metadata.yaml` 描述 + `main.py` 的模块文档 + 关键实现。
**名字像不等于功能像**（本文档第四节有两个反例）。

### 规则 3：Jarvis 已有就不搬

Jarvis 内核已经实现的能力，AstrBot 对应插件**不移植**。

对应关系：
- `openai_compat.rs`（3809 行）→ `astrbot_plugin_openai_server`
- `cron.rs`（3200 行）→ 各类定时/提醒
- `kb`（`jarvis-core/src/kb/` 1800+ 行）→ 各类知识库存储
- `persona/evolve.rs`（672 行）→ 人格演化
- `link_gates.rs` + `link_api.rs` → 配置变更闸门

---

## 二、判定结果总表

| 判定 | 插件数 | 业务代码 | 说明 |
| --- | --- | --- | --- |
| **PORT**（直接移植） | 62 | ~44,000 | 按原逻辑重写为 Python 插件 |
| **MERGE**（并成阶段） | 7 | 3,572 | 实现为 `context_pipeline` 的阶段 |
| **DATA**（降级为数据） | 1 | 1,479 | 不做插件，做成导入脚本 |
| **SKIP-DUP**（Jarvis 已有） | 1 | 1,889 | 重复造轮子 |
| **SKIP-OPS**（运维荒谬） | 3 | 883 | 环境不存在了 |
| **总计** | **74** | **~51,800** | 其中实际要写 ~44,000 |

---

## 三、逐簇决定

### 簇一：上下文注入 —— MERGE（7 个并成 1 个编排器）

`astrbot_plugin_context_pipeline` 的模块文档自己写明：

> 接管 `on_llm_request`，按显式阶段表依次驱动各注入插件，
> **取代"7 个插件各抢一个钩子、靠 priority 排队"的做法**

它的 `stages.py` 里 `source_plugin=` 明确点名了被委托方：

| 阶段 key | 委托给 | 行数 | 判定 |
| --- | --- | --- | --- |
| `group_context` | `astrbot_plugin_group_context` | 386 | **MERGE** |
| `cross_group_memory` | `astrbot_plugin_cross_group_memory` | 310 | **MERGE** |
| `self_learning` | `astrbot_plugin_self_learning` | 67,502 | **不在 B 批**（巨型，留 C） |
| `worldbook` | `astrbot_plugin_worldbook` | 1,826 | **MERGE** |
| `llm_perception` | `astrbot_plugin_LLMPerception` | 465 | **MERGE** |
| `active_reply_prompt` | `astrbot_plugin_customized_active_reply_prompt` | 66 | **MERGE** |
| `prompt_compress` | `astrbot_plugin_prompt_compress` | 519 | **MERGE** |

`context_pipeline` 自身 1,636 行，**PORT**。

**实现要求**：阶段接口必须与 `context_pipeline` 的 `StageSpec` 对齐
（`key` / `source_plugin` / 启停开关）。被 MERGE 的插件**不单独注册成插件**，
只提供一个阶段类。

**不并入的**：
- `chat_memory_kb`（1105 行）—— 它写知识库，不是注入上下文，**PORT**
- `dsh_memory_sync`（476 行）—— 外部定时同步，**PORT**

### 簇二：LLM 请求拦截 —— 全部 PORT（无淘汰）

这一簇**没有重叠**，我最初判错了，核实后修正：

| 插件 | 行数 | 判定 | 核心理由 |
| --- | --- | --- | --- |
| `cmd_index` | 581 | **PORT** | 用全量命令索引判定「是不是命令」 |
| `cmd_llm_guard` | 122 | **PORT** | 兜底内核 `_has_send_oper` 判定缺陷 |
| `wakepro` | 1,990 | **PORT** | 唤醒流水线（防抖/提及/沉默检测） |
| `group_llm_guard` | 436 | **PORT** | 按群黑白名单控制 AI 是否参与 |

**为什么 `cmd_llm_guard` 不能淘汰**：

`cmd_index` 的描述里写「可覆盖 wakepro 与 cmd_llm_guard 的盲区」，
但读实现后确认两者解决的是**不同问题**：

- `cmd_index`：命令**别名与父组前缀**的识别补全
- `cmd_llm_guard`：AstrBot 内核 `_has_send_oper` 标志不置位导致
  「命令回复 + 一段莫名其妙的 AI 回复」双发

**移植注意**：`cmd_llm_guard` 解决的 bug 在 Jarvis 里**不存在**（Jarvis
没有那套 pipeline）。移植时保留它的**意图**（命令消息不触发 LLM），
但实现方式要按 Jarvis 的结构重写，不要照搬 `_has_send_oper` 那套。

### 簇三：限流/防刷 —— PORT（不同维度）

| 插件 | 行数 | 判定 | 维度 |
| --- | --- | --- | --- |
| `bot_guard` | 1,016 | **PORT** | 频率限流 + 验证码 + 永久禁用 |
| `tool_reply_dedup` | 136 | **PORT** | 工具调用中间说明去重 |

`quota_hub`（9,276 行）是配额中枢，**不在 B 批**（超过 2000 行线）。

### 簇四：记忆/知识库 —— PORT（职责不同）

| 插件 | 行数 | 判定 | 职责 |
| --- | --- | --- | --- |
| `chat_memory_kb` | 1,105 | **PORT** | 每日总结聊天 → 写 KB |
| `kb_inbox` | 1,270 | **PORT** | 人工投稿 → 审批 → 入库 |
| `kb_topic_ask` | 500 | **PORT** | 话题记忆召回 + 工具 |
| `touhou_kb` | 1,479 | **DATA** | 东方 Project 知识库 |

**`touhou_kb` 为什么降级为 DATA**：它的本质是**一堆文档 + 一个检索封装**。
Jarvis 的知识库（`jarvis-core/src/kb/`：分块、提取、向量、服务）已经能装。
把它做成插件等于给「一份文档集合」写代码。
做法：写一个导入脚本，把它的数据灌进 Jarvis KB。

### 簇五：账号/关系 —— 全部 PORT（有独有能力）

| 插件 | 行数 | 判定 | 独有能力 |
| --- | --- | --- | --- |
| `account_bind` | 531 | **PORT** | 大小号**会话合并** + 好感度共享 |
| `account_link` | 204 | **PORT** | 跨平台**管理员权限同步** |
| `relationship` | 1,995 | **PORT** | 好友申请/群邀请审批 |
| `wifepicker` | ~300 | **PORT** | 今日老婆玩法 |

**为什么 `account_link` 不能淘汰**（我最初判错了）：

`account_bind` 只做「会话合并 + 好感度按主号累计」。
`account_link` 做的是「用验证码把 TG 号与 QQ 号认成同一人，
**并把 QQ 侧的管理员身份写进 `admins_id` 与 `tier_ids`**」。

后者有前者没有的能力（权限同步），且方向相反（bind 是同类账号合并，
link 是跨平台身份打通）。**两者都保留**。

### 簇六：群管理 —— PORT

| 插件 | 行数 | 判定 |
| --- | --- | --- |
| `cross_group` | 222 | **PORT** |
| `at_all` | 197 | **PORT** |
| `ignore_user` | 540 | **PORT** |

`qqadmin`（4,289 行）**不在 B 批**。

### 簇七：Jarvis 已有 —— SKIP-DUP

| 插件 | 行数 | 判定 | Jarvis 对应 |
| --- | --- | --- | --- |
| `openai_server` | 1,889 | **SKIP-DUP** | `crates/jarvis/src/openai_compat.rs`（3809 行，含 SSE 流式、多模型、多 provider） |

**理由**：Jarvis 的实现更完整（有 `stream_chat_completion_live`、
`build_tail_frames`、双向协议兼容）。重写没有意义。

### 簇八：运维类 —— SKIP-OPS

| 插件 | 行数 | 判定 | 理由 |
| --- | --- | --- | --- |
| `restart` | 395 | **SKIP-OPS** | 重启 Jarvis 用 systemd / `jarvis` CLI |
| `napcat_restart` | 121 | **SKIP-OPS** | 没有 NapCat 了（那是 QQ 逆向方案） |
| `stop_hutao` | 367 | **SKIP-OPS** | 「停用自己并上报到 114514 群」是硬编码环境 |

`monitor`（163 行，群消息转发监控）**PORT**。

---

## 四、两个反例（为什么规则 2 要求核实）

这两处我在第一轮凭名字判过，核实后都推翻了。记录下来防止再犯：

### 反例 1：`cmd_index` vs `cmd_llm_guard`

- **凭名字判**：都跟「命令不触发 LLM」有关 → 后者被覆盖
- **核实后**：`cmd_index` 补别名，`cmd_llm_guard` 兜内核标志位缺陷。
  **不同问题，都要做**

### 反例 2：`account_bind` vs `account_link`

- **凭名字判**：都叫 account_* → 后者是前者的子集
- **核实后**：`account_bind` 合并会话，`account_link` 同步管理员权限。
  **能力不同，都要做**

**教训**：`metadata.yaml` 的 `desc` 字段比插件名可信，`main.py` 的
模块文档比 `desc` 更可信。判定前至少读一层模块文档。

---

## 五、给代理的硬规则

1. **只做分配给你的插件**，不碰别人的
2. **判定以本文档为准**，本文档说 MERGE 的**不要**单独注册成插件
3. **遇到新重叠必须先报**：写清「哪两个」「怎么重叠」「我打算怎么做」
4. **优先保证原插件的意图**，不要因为「Jarvis 有更好的做法」就改需求
5. **SKIP 的不要偷偷做**：本文档标 SKIP 的，一行都不写

---

## 六、B 批最终清单

见 `B-batch.json`（62 个 PORT + 7 个 MERGE + 其余标记）。
按业务代码量分三组派发：

- **组 1**：1500–2000 行（8 个）
- **组 2**：500–1500 行（22 个）
- **组 3**：< 500 行（32 个）

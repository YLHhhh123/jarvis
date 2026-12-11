# cascade-router —— 级联路由（小模型预判定）

> 由 `astrbot_plugin_cascade_router` v1.0.0（85 行）移植。
> 状态：**partial**。

## 原插件解决什么问题

简单寒暄（「在吗」「早」「谢谢」）不值得调用贵的大模型。所以先用一个**小参数
模型**判定这条消息是 `SMALL` 还是 `BIG`：`SMALL` 直接由小模型回答，`BIG` 才调
大模型。判定参数（闸门模型、big 模型、判定提示词、token 上限、温度、兜底策略……）
全部在 WebUI 可视化修改，保存后**秒级生效、无需重启**。

## AstrBot 的什么缺陷迫使它那样实现

**这个插件本身不做判定。** 85 行里没有一行判定逻辑，它只做两件事：

1. 用 `_conf_schema.json` 渲染 WebUI 配置面板；
2. 提供 `/级联状态` 命令查当前生效配置与统计。

真正执行级联判定的是**被改过的** `astrbot/core/provider/sources/openai_source.py`
—— 一个**内核补丁**，不是插件。于是产生四个被迫的设计：

1. **只能靠 JSON 文件做进程间通信。** 插件与内核补丁不是同一个对象，AstrBot
   也没有「插件把配置推给内核适配器」的通道。插件把配置写到
   `data/config/astrbot_plugin_cascade_router_config.json`，内核补丁**每次请求
   都去读它**（带 2 秒缓存），才实现「保存后秒级生效」。
2. **`_data_dir()` 要三路兜底。** `ASTRBOT_ROOT` 环境变量 → `cwd` → 硬编码
   `<AstrBot 数据目录>`。插件拿不到部署路径，而配置文件必须落在内核看得见的
   位置，所以只能猜三次。
3. **统计也是文件。** `cascade_router_stats.json` 由内核补丁写、插件读。
   两个进程共享状态全靠磁盘。
4. **插件必须保持启用，否则配置面板打不开。** `_conf_schema.json` 的 `enable`
   字段 hint 里专门写了：「⚠️ 本插件必须保持启用状态，WebUI 里别把这个插件整个
   禁用，否则配置面板打不开、内核也读不到开关。」

## 在 Jarvis 里为什么可以换个做法

Jarvis 里没有「插件 + 内核补丁两处代码靠 JSON 文件通信」这回事，也没有需要
渲染的配置面板（配置在 `plugin.toml` 的 `[config]` 段，插件自己读）。于是判定
**搬回插件自己**：一个纯函数 `classify()`，在 `on_llm_request` 的 `stage=decide`
上跑。

判定方式也从「调用一个小模型」换成「**本地启发式**」：

| | 原插件 | 本插件 |
|---|---|---|
| 判定者 | 8B 模型（`@cf/meta/llama-3.1-8b-instruct-fp8`） | 本地纯函数（长度 + 寒暄词表 + 复杂标记） |
| 成本 | 一次小模型调用（网络延迟 + 费用） | 零成本、零延迟 |
| 稳定性 | 小模型可能返回空（`gate_max_tokens=64` 的 hint 记录了这个坑） | 确定性，无随机 |
| 配置通道 | JSON 文件 + 2 秒缓存 | `plugin.toml` `[config]`，进程内直接读 |
| 统计 | 内核补丁写文件、插件读 | 进程内计数器 + 工具查询 |

**为什么不用调小模型**：`on_llm_request` 是**同步**处理的（`host.py` 的
`HOOK_TIMEOUT_SECONDS = 10`，超时按放行处理）。在里面再发一次网络请求会把整条
管道堵住最多 10 秒 —— 比省下的 token 贵得多。本地启发式是这里唯一合理的做法。

### 判定顺序（先 BIG 后 SMALL）

误判成 `SMALL` 的代价是「复杂问题被敷衍」，比浪费一次大模型调用严重得多，
所以逆向排除：

1. `force_big_on_tools` 且 stage 是 `summarize*` → **BIG**（工具轮不压缩）
2. 含复杂标记（`为什么` / `怎么` / `帮我` / `代码` / `报错` / `？` / `?` ……）→ **BIG**
3. 归一化长度 ≥ `big_min_chars`（默认 120）→ **BIG**
4. 归一化长度 ≤ `small_max_chars`（默认 12）**且**命中寒暄词 → **SMALL**
5. 其余 → **BIG**（拿不准就安全）

「归一化」= 去掉标点与空白。「你好！！！」判成 SMALL 而不是被 `！` 判成复杂，
靠的就是这一步。

## ⚠️ 缺什么（这是 partial 的原因）

**无法切换模型。** 原插件的核心动作是「`SMALL` 就调用小模型」。Jarvis 的
`on_llm_request` 钩子只能改 `messages`：

```rust
// orchestrator.rs hook_llm_request
let Some(arr) = p.get("messages").and_then(|v| v.as_array()) else {
    return Ok(messages);        // ← 改写里没有 messages 就当没改，其它字段全忽略
};
```

**没有 `model` / `provider` 字段可写。** 所以本插件能做的只有「`SMALL` 时往
messages 里插一条风格约束（`small_reply_style`），让**同一个**模型答得短一点」：

- ✅ 省的是**输出 token**（短回答），对寒暄类请求有效
- ✅ 省掉模型「自己判断该说多少」的犹豫
- ❌ **省不掉输入 token，也没换更便宜的模型** —— 这是原需求的核心，做不到

需要宿主补的能力：

```
on_llm_request 的 Modified payload 支持 "model" / "provider" 字段，
orchestrator 在构造请求时优先取它（未给则用配置的默认模型）。
```

在那之前，本插件的实际价值是「**SMALL 分支的输出压缩**」，不是「级联省钱」。
`cascade_status` 的 `can_switch_model: false` 与 `missing[]` 里如实写明了这点。

### 其它降级

| 原参数 | 现状 |
|---|---|
| `gate_model` / `gate_max_tokens` / `gate_temperature` / `gate_system_prompt` | **无用武之地** —— 不调小模型了，判定是本地纯函数 |
| `big_model` / `big_model_marker` | **无用武之地** —— 无法指定模型，也无从按模型名筛选 |
| `force_big_on_multimodal` | 删掉 —— `on_llm_request` 的 payload 里没有媒体信息，判不了 |
| `user_text_max_chars` | 换成 `big_min_chars` 与 `small_max_chars`（本地判定不需要截断） |
| `default_on_error` | 保留语义，但本地判定不会「失败」，只在「拿不准」时说安全侧 |
| `/级联状态` 命令 | 换成 `cascade_status` 工具（宿主没有指令分发器） |

## 钩子

| 钩子 | priority | 作用 |
|---|---|---|
| `on_llm_request` | 60 | 只处理 `stage=decide`。`SMALL` 且有 `small_reply_style` 时返回 `Modified` |

`priority=60`：要早于默认 100 的注入类钩子，但晚于纯判定类（`cmd-guard` 是 5、
`reply-dedup` 是 10）。路由判定依赖「文本是什么」，所以该在改写文本的钩子之后跑。

**只处理 `decide`**：`summarize` / `summarize_internal` 是工具跑完后的组织回复，
给它们塞「简短口语化」会把执行结果压缩得没法看。

风格注入的位置：**system 段之后、第一条 user 之前**。这样模型把它当「本轮要求」
而不是人格设定（人格段在更前面，改它会被内核视为改了人设）。已存在同一条
style 时**不重复插** —— 多轮累计会把上下文撑爆。

## 工具

| 工具 | 用途 |
|---|---|
| `cascade_classify` | 判定一段文本会走 SMALL 还是 BIG，带依据与字数。调参用 |
| `cascade_status` | 开关、阈值、累计分布、最近 5 次判定，以及 `can_switch_model: false` + `missing[]` |

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `enable` | bool | `true` | 总开关 |
| `small_max_chars` | int | `12` | SMALL 的长度上限（归一化后） |
| `big_min_chars` | int | `120` | 超过这长度一律 BIG |
| `default_on_error` | str | `BIG` | 拿不准时的兜底方向 |
| `force_big_on_tools` | bool | `true` | `summarize*` 阶段强制 BIG |
| `small_reply_style` | str | 「回答简短口语化，不超过 20 字。」 | SMALL 分支注入的风格指令 |
| `log_decision` | bool | `true` | 每次判定走 stderr 记一行 |

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.cascade-router.test_main -v
```

41 条，覆盖：归一化（中英标点 / 内容字符保留）、classify 的五级判定顺序、
工具轮强制 BIG、`decide` 不算工具轮、阈值边界、`last_user_text`、
风格注入位置与去重与不可变性、钩子只处理 `decide`、统计累加与 `_last` 上限、
跨轮不重复插、工具返回形状、`can_switch_model: false` 的诚实性、
优先级区间 `(10, 100)`、无网络依赖。

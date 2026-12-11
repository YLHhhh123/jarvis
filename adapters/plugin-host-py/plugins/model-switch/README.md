# model-switch —— 模型自动切换

> 由 `astrbot_plugin_deepseek_automatic_switch` v1.0.0（113 行）移植。
> 状态：**partial**。

## 原插件解决什么问题

DeepSeek 这类提供商高峰期（白天上班时段）限流明显、低峰更稳。所以按**时段**自动
在两组 Provider 之间切换，无需人工干预：

- 低峰期 → 主力模型（如 DeepSeek V4 Pro）
- 高峰期 → 备用渠道（如 DeepSeek V4 Flash）

以**会话**（`unified_msg_origin`）为单位切换，会话之间互不影响。可配多组规则：
当前会话用的是某一组的低峰模型时，只在该组的两端之间切；第一组同时是默认规则。

## AstrBot 的什么缺陷迫使它那样实现

1. **「会话用哪个 provider」是 AstrBot 的进程级全局状态。** 插件只能通过
   `context.provider_manager.set_provider(target, ProviderType.CHAT_COMPLETION,
   umo=umo)` 去改。**没有一个「针对这一次请求指定模型」的通道** —— 想换模型就
   必须改会话状态。
2. **所以必须「先读当前、再算目标、再写回」三步。**
   `_get_current_provider_id` → `context.get_current_chat_provider_id(umo)`，
   读到当前 provider 才能判断「它属于哪一组规则」。读不到时返回 `""`（异常被
   整体吞掉），于是 `_get_target_provider_id` 退到 `rules[0]` —— 被迫的模糊兜底。
3. **切换影响的是「之后的所有请求」，不是「这一次」。** `set_provider` 改的是
   会话绑定，直到下次切换。副作用：并发处理同一会话的两条消息时，后一条会把
   前一条正在用的 provider 换掉。
4. **高峰时段硬编码在代码里**（`PEAK_WINDOWS` 两个 `time` 常量），README 明说
   「暂不可配置」—— 因为要改时段就得改代码，没有可用配置项的位置。

## 在 Jarvis 里为什么可以换个做法

Jarvis **没有「会话绑定 provider」这个概念**。`on_llm_request` 的 payload 里只有
`messages` 与 `stage`，钩子返回值只能改 `messages`：

```rust
// orchestrator.rs hook_llm_request
let Some(arr) = p.get("messages").and_then(|v| v.as_array()) else {
    return Ok(messages);        // ← 其它字段全忽略
};
```

也没有 `provider_manager` 一类可写对象，没有 `unified_msg_origin`。

于是把「切换模型」**拆成两半**：

- **能做的**：算出「现在该用哪个模型」。时段判定 + 规则匹配是纯逻辑，输入是
  时区、规则表、当前模型，完全本地可算，而且**可测**（`decide(now=...)` 接受
  注入的时钟，不用改系统时间）。
- **做不到的**：把结论应用到请求上。没有字段可写。

所以本插件的形态是「**决策器 + 状态暴露**」。顺带把两处硬编码变成配置：
`peak_windows` 是可配置的 `HH:MM-HH:MM` 列表，`tz_offset_hours` 可调
（默认 +8 北京时间，与原插件一致）。

## ⚠️ 缺什么（这是 partial 的原因）

**应用切换做不到。** 需要宿主补：

```
on_llm_request 的 Modified payload 支持 "model" / "provider" 字段；
orchestrator 构造请求时优先取它（未给则用配置的默认模型）。
```

在那之前：

- ✅ 时段判定、规则匹配、多组规则、旧版单组迁移、状态查询、试算、决策日志
- ❌ **一次切换都不会真的发生** —— 而这是原插件的全部价值

另一处结构性缺口：

| | 原插件 | 本插件 |
|---|---|---|
| 切换粒度 | 会话级（`umo`），写回全局状态 | 无 —— 无从写起 |
| 读当前模型 | `get_current_chat_provider_id(umo)` | 读不到。用 `current_model` 配置项模拟；留空 = 「不知道」 |
| 状态命令 | `/deepseek_switch_status` + 别名 `/ds_switch_status` | `model_switch_status` 工具（宿主无指令分发器） |
| 时段 | 硬编码两个窗口 | `peak_windows` 可配置 |

## 判定逻辑

### 时段

`is_peak(windows, now=, tz_offset_hours=)`：把 `now` 换算到配置的时区，取
`time` 比较，**左闭右开**（`start <= x < end`，与原插件一致）。所以 09:00 算高峰、
12:00 不算。

坏窗口（`"900-1200"`、`"09:00"`、`"abc-def"`）解析失败就跳过，并记进
`bad_windows` 让状态工具报出来；全部解析失败时退回原插件的默认两窗口，
保证「装上就等效」。

### 规则

`parse_rules` 接受三种形态 —— 从 AstrBot 配置迁移过来不用改写：

| 形态 | 例子 | 来源 |
|---|---|---|
| dict | `{"deepseek_provider_id": "pro", "peak_provider_id": "flash"}` | 原插件 `template_list` |
| `低=高` | `"pro=flash"` | `plugin.toml` 里的写法 |
| 二元组 | `("pro", "flash")` | 程序内构造 |

两端都非空才算一条有效规则（与原插件一致）。`switch_rules` 为空时回退到旧版
单组配置 `deepseek_provider_id` / `peak_provider_id`；两者都在时**显式规则优先**。

### 选组

`pick_target(rules, peak=, current_model=)`，与原插件 `_get_target_provider_id`
同语义：

1. 当前模型命中某组的**任一端** → 用那一组
2. 都不命中 → 用第一组（原插件的兜底）
3. 没规则 → 目标为空

然后 `peak` 取该组的第二端，否则第一端。

## 钩子

| 钩子 | priority | 作用 |
|---|---|---|
| `on_llm_request` | 30 | 只处理 `stage=decide`，算一遍决策并记账；`announce_model=true` 时把结论插进提示词 |

`priority=30`：模型路由与 `cascade-router`（60）都在决定「这一轮怎么答」，但路由
是更强的前置条件（决定用哪个脑子），该先跑。

`announce_model` **默认关**：往提示词里塞「当前模型」会污染上下文，对用户没价值。
开它是给「想知道现在是备用期」的部署用的。

## 工具

| 工具 | 用途 |
|---|---|
| `model_switch_status` | 状态全貌：时段、规则、决策、统计、`can_apply_switch: false`、`missing[]`。可传 `at` 按指定时间算 |
| `model_switch_preview` | 按指定时间 + 指定当前模型试算，验证规则是否符合预期。不改任何状态 |

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `enabled` | bool | `true` | 总开关 |
| `tz_offset_hours` | int | `8` | 时区偏移（小时），原插件硬编码 +8 |
| `peak_windows` | list | `["09:00-12:00","14:00-18:00"]` | 高峰时段，与原插件硬编码值一致 |
| `switch_rules` | list | `[]` | `低峰=高峰`，一行一组 |
| `deepseek_provider_id` / `peak_provider_id` | str | `""` | 旧版单组配置（`switch_rules` 为空时生效） |
| `current_model` | str | `""` | 模拟「当前模型」，宿主导不到真实值 |
| `log_decision` | bool | `true` | 每次决策走 stderr 记一行 |
| `announce_model` | bool | `false` | 是否把结论插进提示词（会污染上下文） |

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.model-switch.test_main -v
```

43 条，覆盖：窗口解析（含 6 种坏格式）、`is_peak` 边界（左闭右开、空窗口）、
规则解析三形态与非法项丢弃、`pick_target` 的分组语义（当前模型可命中高端、
未命中退回第一组、无规则）、`decide` 的完整决策（高峰/低峰/已在目标/无规则/
旧版配置/显式优先/默认窗口等效/坏窗口跳过/时区可调）、钩子只处理 `decide`、
`announce_model` 开关行为、统计与 `_last` 上限、`at` 参数的 ISO 解析与拒绝、
`can_apply_switch: false` 的诚实性、无网络依赖。

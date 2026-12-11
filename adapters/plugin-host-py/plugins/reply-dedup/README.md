# reply-dedup —— 工具调用回复去重

> 由 `astrbot_plugin_tool_reply_dedup` v1.0.0（136 行）移植。
> 状态：**complete**。

## 原插件解决什么问题

LLM 调工具时常见这种输出：

```
[1] 好的，我来帮你查一下家里的天气。     ← 工具调用前的中间说明
[2] 今天家里晴，25℃，湿度 60%。         ← 工具执行后的最终答复
```

用户收到两条消息。原插件在发送前把 [1] 剔除，只留 [2]，同时保留消息链里的
图片 / At / 表情等非文本组件。策略两档：`keep_last` / `merge`。

## AstrBot 的什么缺陷迫使它那样实现

1. **Agent 循环把「一轮对话」拆成两条消息。** `tool_loop_agent_runner.step()`
   只要 `llm_resp.completion_text` 非空就先产出一条 `llm_result`，**即使这一步
   同时带了 tool_calls**；工具执行完再产出一条。两条各自走 respond stage。
2. **`buffer_intermediate_messages=true` 也救不了。** 它只是把两条合并进同一条
   消息链，链里留下 **2 个 `Plain` 组件**；而 `segmented_reply`
   （`enable=true` + `only_llm_result=true`）让 respond stage
   `for comp in result.chain: await event.send(...)` —— **逐组件分别发送**，
   间隔 1.5–3.5s。用户照样看到两条。
3. **所以只能挂在 `OnDecoratingResultEvent` 上改消息链**，并且必须用
   `OnLLMToolRespondEvent` 打标记，否则人格化的多段回复会被误伤。

## 在 Jarvis 里为什么可以换个做法

Jarvis 的一轮对话**只有一条回复**：`on_llm_response` 拿到的是定稿后的整段文本
（`summarize` 或 `direct_reply` 的产物），没有「两次 step 各发一条」。缺陷消失。

但**现象还在**：模型自己会在同一段文本里用空行分段，前一段是过渡语。所以本插件
把「消息链去重」降级为「**文本分块去重**」——判定的对象从 `result.chain` 里的
`Plain` 组件换成空行分隔的文本块，改写的点从 `OnDecoratingResultEvent` 换成
`on_llm_response` 的 `text`。

「本轮调过工具」的依据也换了：

| | AstrBot | Jarvis |
|---|---|---|
| 标记时机 | `OnLLMToolRespondEvent`（工具执行完成） | `on_llm_request` 且 `stage` 是 `summarize` / `summarize_internal` |
| 为什么等价 | 工具刚跑完 | 这两个 stage **只会在工具或执行部跑过之后出现**（见 `orchestrator.rs` 的调用点），`decide` 是每轮第一步，不作数 |
| 清零时机 | 事件对象随消息销毁 | `on_turn_begin` 显式清零（拦下/报错/超时都不经过 `on_llm_response`，不显式清会残留到下一轮） |

## 钩子

| 钩子 | priority | 作用 |
|---|---|---|
| `on_turn_begin` | 10 | 清掉「本轮调过工具」标记 |
| `on_llm_request` | 10 | `stage` 命中 `summarize*` 就置位标记，永远返回 `Continue` |
| `on_llm_response` | 90 | 定稿回复的改写点，返回 `Modified(payload={**ctx.payload, "text": 新文本})` |

`priority=90` 的理由：要让「过滤敏感词」这类 `priority` 更小的钩子先跑完再分段
去重，避免它们看到的是一段被删过的文本；同时比默认 100 靠前，免得排在纯统计
类钩子后面白跑一遍。

## 工具

| 工具 | 用途 |
|---|---|
| `reply_dedup_status` | 看开关、策略、累计处理次数、本轮标记、最近一次改写摘要 |
| `reply_dedup_preview` | 拿一段多段文本按当前策略试跑，返回会保留成什么样。不真改回复 |

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `enabled` | bool | `true` | 总开关 |
| `mode` | str | `keep_last` | `keep_last` 只留最后一段 / `merge` 全部合并 / `off` 不处理 |
| `min_text_blocks` | int | `2` | 块数达到该值才介入，最小按 2 处理 |
| `only_when_tool_called` | bool | `true` | 仅在本轮确实调过工具时处理 |
| `strip_leading_preamble` | bool | `true` | `merge` 模式下顺手剔除开场的过渡句 |
| `log_enabled` | bool | `false` | 走 stderr 打处理日志 |

## 判定「这段是过渡语」的两条判据

保守优先 —— **宁可留下过渡语，也不要把真答复删掉**：

1. 开头是过渡词：`让我` / `我来` / `我看看` / `稍等` / `马上` / `这就` / `正在` /
   `好的，我` ……
2. 以 `：` `:` `…` `...` `，` `,` 收尾，且含动作动词（查 / 看 / 找 / 搜 / 跑 /
   执行 / 处理 / 确认 / 分析 / 读 / 算 / 试）。

外加一道硬闸：**超过 60 字的块永不当过渡语**。真实答复常常很长，长度是最便宜
的判别信号。

只有 `merge` 模式用得上这两条判据；`keep_last` 不判断内容，直接留最后一段。

## 与原插件的差异（如实记录）

| 项 | 原插件 | 本插件 |
|---|---|---|
| 判定对象 | `result.chain` 的 `Plain` 组件 | 空行分隔的文本块 |
| 非文本组件（图片/At/表情） | 保留并参与重排 | 不涉及 —— Jarvis 的 `text` 是纯文本，媒体由适配器处理 |
| 前置条件 | 必须开 `buffer_intermediate_messages` | **不需要**，Jarvis 没有「工具前就发出去」的路径 |
| `segmented_reply` | 必须配合关掉或绕过 | 不存在该机制 |
| 配置项 | `min_text_segments`（2–20） | `min_text_blocks`（≥2） |
| WebUI 配置面板 | `_conf_schema.json` | `plugin.toml` 的 `[config]` |

一条**下游差异**需要知道：Jarvis 的 `on_llm_response` 只对**非真流式**的路径生效
（`orchestrator.rs` 里写明「真流式边收边吐的增量不过这个钩子」）。接真流式上游时
本插件**不生效**，这与内核行为一致，不是本插件的缺陷。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.reply-dedup.test_main -v
```

38 条，覆盖分块（CRLF / 多空行 / 单换行不切）、过渡语判定（前缀 / 冒号+动词 /
长块不误判）、三种策略、`min_blocks` 下限、三个钩子的协同（含「`decide` 不算调过
工具」「`on_turn_begin` 必须清标记」）、工具返回形状、装饰器注册、无网络依赖。

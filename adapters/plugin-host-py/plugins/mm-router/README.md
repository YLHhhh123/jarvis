# mm-router

见到图片就把这一轮换成多模态模型，回复定稿后再给图片写一段上下文描述。

**状态：`partial`** —— 路由决策与钩子下发都真能用（`on_llm_request` 返回
`Modified{model}`，内核真的会换模型）；缺的是「列 provider 能力」与
「插件主动调模型写图片描述」两步。

## 原插件做什么

`多模态临时路由`（387 行）：

1. `prepare_provider_selection`（`event_message_type(ALL, priority=100)`）——
   AstrBot 选好 provider **之后**、构造请求**之前**，把
   `event.set_extra("selected_provider", target)`。
2. `on_llm_request` —— 补 `req.image_urls`（从消息段抠），
   并在这轮之后 `confirm_turns` 轮里往 `req.system_prompt` 加一句提醒。
3. `on_llm_response` —— 让多模态模型给图片写描述，塞回 `req.contexts`。

## AstrBot 的什么机制迫使它那样实现

1. **`event.set_extra("selected_provider", id)` 是唯一的换 provider 手段。**
   AstrBot 没有「临时改这一轮模型」的 API。
2. **`ProviderRequest` 是可变对象**，图片 URL 不会自动带上，得自己抠。
3. **「这个 provider 支不支持视觉」没有统一字段。** 原实现试了十来个属性名
   （`supports_multimodal` / `supports_vision` / `modalities` / `capabilities` /
   `metadata` …），还翻 `provider_config` / `config` 字典。啰嗦是不得不兼容。
4. **描述要写回 `req.contexts`**，还要打标记防重复。

## Jarvis 里换成什么

| 原来的东西 | 现在 |
|---|---|
| `event.set_extra("selected_provider")` | 钩子返回 `Modified(payload={"model": target})` |
| `_message_has_image` / `_merge_image_urls` | `message_has_image()` / `collect_image_urls()` |
| `_provider_supports_vision` 十来个属性 | `provider_supports_vision(descriptor)`，吃 dict |
| `_confirm_remaining` dict | `ConfirmWindow` 对象 |
| `_describe_images` + `_call_compat` | `build_describe_prompt()`（返回结构，不调模型） |
| `_append_system_prompt` | `merge_description()` / 钩子 `system_append` |
| `_should_describe_image` | `should_describe()`，四个条件写成显式参数 |

**关键改进：换模型改用协议层的 `Modified{model}`。**

`PLUGIN-HOOKS.md` 的 v4 明确写了：

> **作用域：只影响这一轮。** 覆盖值作为参数一路传到请求体，**不碰全局配置**
> （`LlmSettings`）。

原插件改 `event.extra` 也是「只影响这一轮」，但那是 AstrBot 的私有机制；
`Modified{model}` 是协议保证的，而且内核会负责生命周期（并发安全、崩溃不留残留）。
本插件的 README 里把这条写清楚，因为它是「同一意图、更好落点」的典型。

**两个钩子分成 priority 20 / 21**：

- `route_model`（20）：只在**有图的那一轮**换模型。比 `model-switch`（30）更靠前
  —— 图片是比用户偏好更强的前置条件。
- `append_confirm_hint`（21）：紧跟其后，**跨轮**加提醒（路由只发生一次，
  提醒要持续 N 轮）。两个钩子分开是因为生命周期不同，不是一个函数里两个 if。

## 能力表

`requires_actions = []` —— **不调任何平台动作**。它只改本轮的请求参数。

缺的两件事都跟「插件主动发起动作」有关：

| 缺什么 | 影响 |
|---|---|
| `host.list_providers` | 拿不到 provider 及其能力，能力描述要由配置/调用方给 |
| `llm.generate` | 不能自己调多模态模型写图片描述，只能返回 prompt |

第二条决定了 `mm_describe_prompt` 的定位：它返回**拼好的请求结构**，
由内核执行后再用 `mm_merge_description` 包成 system 消息。这条链路是真的。

## 工具

| 工具 | 说明 |
|---|---|
| `mm_decide` | 判断要不要路由（四道闸） |
| `mm_extract_images` | 从消息段抠图片地址 |
| `mm_describe_prompt` | 拼描述请求（不调模型） |
| `mm_merge_description` | 包成 system 消息 |
| `mm_provider_support` | 判断 provider 是否支持视觉 |
| `mm_confirm_state` | 查/改确认窗口 |
| `mm_capabilities` | 缺口 |

## 测试

```
python -m unittest discover -s plugins/mm-router -p "test_*.py"
```

73 条，全部在默认（不支持任何动作）客户端下跑通。

覆盖：图片识别 14、能力判定 13、路由决策 6、确认窗口 7、描述 9、工具 22、清单 2。

三条关键断言：

- `test_route_hook_returns_model` —— 钩子必须返回 `Modified{model}` 而不是
  `Continue`（否则等于没路由）；
- `test_hooks_registered` —— 两个钩子的 priority 必须是 20 / 21；
- `test_confirm_hook_expires` —— 窗口用完必须回到 `Continue`（不能一直加提醒）。

## 缺什么（一句话）

「见到图就换模型」是真的（协议层保证只影响这一轮）；**拿不到 provider 能力表**，
**没法自己调模型写图片描述** —— 这两步交给内核。

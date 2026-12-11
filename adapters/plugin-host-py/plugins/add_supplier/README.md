# add_supplier —— 新增 LLM 供应商

> 由 `astrbot_plugin_add_supplier` v1.0.0（470 行）移植。

## 状态：`complete`

速查表、别名、自定义供应商记忆、id 去重、Key 脱敏、`/models` 连通性测试、
配置片段生成全部可用。

与原文唯一的功能性差异是「不自己写配置、不自己建 provider 实例」——
原因是 Jarvis 没有那套运行时注册表。`jarvis.toml` 片段能直接落地，
所以不是能力缺失，是**形态换了**：从「执行」变成「产出配置」。

## 原插件做什么

一条 `/addprovider <供应商> <API Key> [模型] [BaseURL] [类型]` 把新供应商
直接加进 AstrBot 并**立即生效**：

1. 按名字查内置速查表（17 家）或别名（`ds` → deepseek、`kimi` → moonshot…）；
2. 查不到就用「自定义供应商」：第一次带 BaseURL 时记进 `sp.global_put`，
   以后同名免填地址；
3. 生成唯一 provider id（重名追加 `_2`），调
   `context.provider_manager.create_provider(cfg)` 真的建实例；
4. `inst.test(timeout=25)` 打通就留着，**失败就 `delete_provider` 回滚**；
5. 成功回一段带脱敏 Key 的摘要。

另有 `/getkey <供应商>`：私聊发 Key，预检撤回权限，延迟自动撤回。

## AstrBot 的什么机制迫使它那样实现

| 现象 | AstrBot 的原因 |
| --- | --- |
| 能「先建、再测、失败回滚」 | `provider_manager` 有 `create_provider` / `delete_provider` / `inst_map`，配置改动即时生效。这个事务性是 AstrBot 给的 |
| 能读出现有 id 列表避重名 | `context.get_config()["provider"]` 可读写 |
| 权限用 `tier_api.get_level()` 拿 0–3 | 三级超管来自 `builtin_commands_extension` 插件。没装时退到 `event.is_admin()` |
| `/getkey` 先 `_precheck_recall()` 发一条再撤掉 | 确认机器人有撤回权限 ——「没权限就不发 Key，从源头避免泄露」。靠 OneBot 的 `delete_msg` |
| 自定义映射存 `sp` | `sp` 是 AstrBot 的跨重启键值存储 |

## 在 Jarvis 里换成什么

- **「写配置」这一步没了。** Jarvis 的配置是 `jarvis.toml`（**一个 `[llm]` 段，
  单一 provider**），Python 宿主没有配置文件写权限，也没有 provider_manager
  那种运行时注册表。所以本插件**生成一段可直接粘进 `jarvis.toml` 的片段返回**，
  而不是自己写文件。片段里的注释写明「这是**替换** `[llm]` 段，不是追加」。
- **连通性测试保留，而且是真的。** `urllib.request` 打 `<base_url>/models`
  （OpenAI 兼容端点），带 `Authorization: Bearer <key>`。结论分五类：

  | `reason` | 含义 |
  | --- | --- |
  | `ok` | 2xx + JSON，顺带给模型数与前 10 个名字 |
  | `auth` | 401/403 → Key 不对或没权限 |
  | `not_found` | 404 → BaseURL 不对，或站点没开 `/models`（有些站只有 `/chat/completions`） |
  | `network` / `timeout` | 连不上 / 超时 |
  | `bad_body` | 2xx 但返回网页 |

  **它只验 Key 与地址。** 模型名是否存在、配额够不够、能不能真的对话，
  都不在这一步的结论里。`test` 参数可以关掉。
- **速查表原样保留**（17 家 + 13 个别名，含 `base_url` 与默认模型），
  另加 `compatible` 字段标记是否 OpenAI 兼容形状 ——
  它决定 `/models` 探针有没有意义。非兼容的（anthropic / gemini）
  跳过探针并如实说明「连通性未验证」。
- **`/getkey` 整个不搬。** 它的全部价值在「私聊 + 延时撤回」，Jarvis
  没有消息撤回接口。`mask_key()` 脱敏函数保留（前 6 后 4），用在摘要里。
- **`sp` → 本地 JSON 文件。** `<插件目录>/data/custom_providers.json`，
  尊重 `$JARVIS_DATA_DIR`，原子写，坏文件留 `.bad`。
  **Key 绝不进这个文件**（有测试守着）。
- **3 个工具**：`add_supplier`（解析 + 测 + 出片段）、`list_suppliers`
  （速查表与自定义清单）、`probe_supplier`（只测连通性，不改任何东西）。

## 缺什么

没有能力缺口。形态差异见上。

不搬的：`/getkey`（无撤回接口）、tier 权限系统（宿主无此概念）、
`allow_mid_admin` / `recall_delay` / `recall_retries` 三个配置项
（全是权限与撤回相关）。

## 配置

```toml
[config]
test_timeout = 25        # 连通性测试超时（秒），原插件 inst.test(timeout=25)
custom_map_path = ""     # 留空 = <插件目录>/data/custom_providers.json
```

## 工具返回示例

```json
{
  "ok": true,
  "provider": "DeepSeek",
  "provider_id": "deepseek",
  "base_url": "https://api.deepseek.com/v1",
  "model": "deepseek-chat",
  "key_masked": "sk-abc****wxyz",
  "test": {"ok": true, "model_count": 2, "models_sample": ["deepseek-chat", "deepseek-reasoner"]},
  "jarvis_toml": "# 由 jarvis 插件 add_supplier 生成。\n# Jarvis 只有一段 [llm]…\n[llm]\nbase_url = \"…\"\n…",
  "note": "配置片段是**替换** jarvis.toml 的 [llm] 段，不是追加…"
}
```

## 测试

74 条。`python -m unittest plugins.add_supplier.test_main`

**不发真实外网请求**：

1. 本地 `http.server` 假装 OpenAI 兼容站点（200/401/404/500/非 JSON 五种模式）；
2. `opener` 注入测网络类错误。

覆盖：脱敏的 3 个分支、id 去重的 4 种情况、速查表/别名/自定义的三级解析
（含「速查表优先于自定义」）、TOML 引号与反斜杠转义、**生成的片段能被
`tomllib` 解析**、探针的 5 类结论、`HTTPError` 必须 close、
自定义映射的原子写与坏文件留档、工具闭环、
以及「Key 不落盘」「代码里无 `create_provider`」两条静态断言。

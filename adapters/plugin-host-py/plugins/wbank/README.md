# wbank —— 词库自动回复

> 由 `astrbot_plugin_wbank` v1.0.0（406 行）移植。

## 状态：`partial`

词库存储、匹配、按群启停、上限、随机取回复**全部完整**；
`need_prefix`（要不要先唤醒）与 `recall_time`（发完撤回）两个纯平台特性没有对应能力。

## 原插件做什么

管理员往 JSON 词库里喂「关键词 → 若干条回复」，群里有人说这个词就随机回一条。
能配别名、能按群启停、每个关键词有词条上限。另外合并了老 `reply` 插件的语法
（`关键字|回复内容`）。

数据形状（`wbank_data.py` 的 `KeywordReplyDB`）：

```json
{
  "关键词": {
    "entries": ["回复1", "回复2"],
    "enabled_groups": ["123456"],
    "alias": ["别名1"]
  }
}
```

`enabled_groups` 为空 = 全局启用。

## AstrBot 的什么机制迫使它那样实现

| 现象 | AstrBot 的原因 |
| --- | --- |
| 匹配是**完全相等**（`get_reply(keyword=event.message_str.strip())`） | `event.message_str` 给的是整条消息被拼成的字符串，插件拿它当字典 key 查。所以「消息里出现这个词就回」这种最自然的用法在原插件里**做不到**，只能把整句话登记成关键词 |
| 按群启停靠 `event.get_group_id()` | 群号来自消息事件，私聊没有群号，`enabled_groups` 非空时私聊永远不命中 |
| 三个配置项走 `register_web_api("/astrbot_plugin_wbank/config")` | AstrBot 的 WebUI 用表单改配置，插件注册 GET/POST 去读写 `self.config` |
| `recall_time > 0` 时 `asyncio.sleep(n)` 再 `delete_msg(message_id)` | 发完撤回要靠 aiocqhttp 的 `send_msg` 返回 message_id |

## 在 Jarvis 里换成什么

- **匹配策略升级到三档**（原插件只有一档，另外两档它想要但做不到）：
  - `exact` —— 整句等于关键词或别名（与原插件一致）
  - `contains` —— 句子里出现关键词（**默认**）
  - `regex` —— 关键词当正则用
- **用 `on_llm_request` 钩子拦下，返回 `Blocked(reason=回复内容)`。**
  `Blocked.reason` 会直接给到用户，正好是「预设回复」的语义；拦下后 LLM
  不再被调用，也就不会出现「预设回复 + 一段莫名其妙的 AI 回复」双发。
  钩子 `priority=50`（比默认 100 靠前）：词库命中是要「替掉 AI」的，
  应该排在其它注入类钩子之前。
- **群维度读 payload 的 `group_id`**（没有就当全局）。AstrBot 的
  `get_group_id()` 在这里换成读 payload 字段，语义不变。
- **8 个工具**：`wbank_list` / `wbank_match` / `wbank_stats` /
  `wbank_add` / `wbank_remove` / `wbank_config` / `wbank_import` / `wbank_export`。
  原插件的 14 个指令合并成这 8 个 —— 模型不需要「添加词条」和「添加自定义回复」
  两个语义重复的入口。
- **词库落点**：`[config].bank_path` → 插件目录/data/`default_word_bank.json`
  → 或 `$JARVIS_DATA_DIR/wbank/`。原插件用 `StarTools.get_data_dir()`，那是
  AstrBot 的 data 树，Jarvis 没有。
- **坏词库存成 `.bad` 而不是丢掉。** 一个坏 JSON 不该让插件加载失败
  （那会让群里彻底收不到回复），也不该静默覆盖用户数据。

## 缺什么

| 配置项 | 缺什么 |
| --- | --- |
| `need_prefix`（是否要唤醒才回） | Jarvis 的钩子在「内核已决定要调 LLM」之后才跑，前缀判定属于内核的唤醒逻辑。这个开关在插件层没有意义 |
| `recall_time`（发完几秒撤回） | 宿主只回一段文本，没有 message_id，也没有删除消息的接口 |
| 配置页 WebUI | 宿主不给插件开 HTTP 路由。改成 `wbank_config` 工具 |

## 配置

```toml
[config]
words_limit = 10          # 每个关键词最多几条词条
bank_path = ""            # 留空 = <插件目录>/data/default_word_bank.json
match_mode = "contains"   # exact / contains / regex
```

## 测试

54 条。`python -m unittest plugins.wbank.test_main`

覆盖：原子写与 `.tmp` 清理、坏 JSON 留档、老字段名 `enable_groups` 容错、
三档匹配、别名解析、按群启停的三种情况、词条上限与去重、导入合并/替换、
钩子的 7 种情况（命中/未命中/只看最后一条 user/空 payload/命中但无词条/
群内命中/群外不命中）、8 个工具的闭环、坏正则写入时拒绝。

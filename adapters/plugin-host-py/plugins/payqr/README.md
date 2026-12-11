# payqr —— 收款码

> 由 `astrbot_plugin_payqr` v1.0.0（76 行）移植。

## 状态：`partial`

「找图 + 给出路径 + 配文」全部可用；**「把图发出去」没有对应能力**。

## 原插件做什么

管理员在插件配置里上传一张收款码。插件注册一个 LLM 工具 `send_payment_qr`，
描述是「当聊天中谈到没钱了、穷了、需要别人打钱、转账、赞助、请客、发红包
等话题时调用」。模型按话题自己决定调，插件把图发到当前会话，
附一句「给我打钱！👇」。没有聊天指令。

## AstrBot 的什么机制迫使它那样实现

| 现象 | AstrBot 的原因 |
| --- | --- |
| `resolve_qr_path()` 要试 5 个候选路径 | `_conf_schema.json` 声明 `"type": "file"`，WebUI 上传后落进 data 目录，配置里存的是文件名而不是绝对路径 |
| 工具里拼 `MessageChain().file_image()` | 发图能力在平台适配器（aiocqhttp / qq_official）里，插件只负责拼消息链 |
| 路径缓存在 `star_cls._qr_path`，工具再去 `ctx.get_all_stars()` 遍历捞回来 | `FunctionTool` 与 `Star` 不是同一个对象，AstrBot 没有「把插件配置传给工具」的通道 |

## 在 Jarvis 里换成什么

- **配置读同目录 `plugin.toml` 的 `[config]`。** 宿主的 `loader` 用
  `record.cls()` 无参实例化，不注入配置。
- **路径解析保留原顺序**，只是候选根目录换成 Jarvis 语义：
  原始路径 → 插件目录 → 插件目录/data → `$JARVIS_DATA_DIR` → 额外根 → cwd。
  判存在用 `os.path.isfile` 而不是 `os.path.exists` —— 原实现会把目录也判成命中。
- **两个工具**：`send_payment_qr`（要钱话题时取图的路径与配文）、
  `payqr_status`（查是否配了、解析到哪、配文是什么）。
- **工具结果是 `{"image_path": ..., "caption": ..., "delivery": "unsupported",
  "note": ...}`。** `note` 明确写「本宿主发不出去，不要声称已发送」——
  模型看不到这句就会哄用户说图已经发了。

## 缺什么

| 缺口 | 原因 |
| --- | --- |
| 投递图片 | 宿主的 `ToolResult` 只是一段文本，进模型上下文；把媒体推到聊天窗口的能力在内核与适配器侧，Python 宿主拿不到句柄 |

## 配置

```toml
[config]
image_path = ""              # 收款码路径；相对路径按插件目录解析
caption = "给我打钱！👇"     # 原插件硬编码的配文
```

`image_path` 也接受数组（原字段 `payment_qr` 就是数组，取第一张）。

## 测试

18 条。`python -m unittest plugins.payqr.test_main`

覆盖：路径解析的 6 种候选顺序、目录不算命中、字符串/数组两种配置形态、
「没配」与「配了但文件不存在」两种失败要分开报、工具返回形状、
以及「插件不引入任何网络库」的静态断言。

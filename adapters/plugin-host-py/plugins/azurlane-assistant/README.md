# azurlane-assistant

碧蓝航线：查玩家档案、建造记录、服务器 ID。
**状态：`complete`**（唯一降级是输出形态，见「缺什么」）。

---

## 原插件做什么

`astrbot_plugin_azurlane_assistant`（203 行）三个命令：

- `/az <UID> <服务器>` —— 玩家档案（等级、收集率、资源、委托/科研进度、待办副本）
- `/azb <UID> <服务器> [数量]` —— 建造记录（最多 500 条）
- `/azs <服务器名/ID>` —— 服务器 ID 反查

数据来自 B站游戏侧的 `le3-api.game.bilibili.com`，纯 HTTP GET + Cookie。

## AstrBot 的什么机制迫使它那样实现

这个插件是本批里**与 AstrBot 耦合最浅**的一个 —— 没有知识库、没有 LLM、没有调度器。
逼出来的写法全是**平台发送层**的限制：

| 机制 | 逼出来的写法 | 为什么 |
|---|---|---|
| `Comp.Node` / `Nodes` 合并转发 | 建造记录 > 20 行时按 100 行一个 node 切片 | OneBot 的转发节点是分段表达 |
| qq_official 发送端**静默丢弃** Node（连异常都不抛） | `_is_qq_official(event)` 分支降级成单条纯文本 | 用户会遇到「什么都没收到」 |
| 官方通道被动回复**有配额** | `_truncate_bytes(body, 1200, ...)` 主动截断，绝不拆多条 | 拆条 = 超配额 = 整条被拒 |
| `event.get_platform_name()` | 每条回复都要判平台 | 表达能力因平台而异 |

两个**与平台无关**的细节值得保留：

1. `_resolve_server(name)` **强制 `str()`**。原注释写「规避 AttributeError」——
   配置来源如果是数字，`name.isdigit()` 直接 AttributeError。
2. 建造查询的**分页循环**：`page_size=50`、`target_count // page_size + 2` 轮、
   每轮 `min(page_size, 剩余)`。`+2` 覆盖「最后一页不满」与「接口多给」。

## 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 差异 |
|---|---|---|
| `/az` `/azb` `/azs` 三个命令 | 三个 `@tool` | 内核 v3 只有 `ToolCall` |
| `Comp.Node` 合并转发 | **删掉**。只出文本，`max_lines` + `max_text_bytes` 双上限收口 | 宿主没有转发节点 |
| qq_official 平台分叉 | **删掉**。统一按最保守平台处理（单条 + 字节预算） | 不需要判平台名 |
| `event.plain_result(text)` | 返回 `{"text": ...}` | 宿主不发消息 |
| `httpx.AsyncClient` | `urllib.request`（`_shared/http_json`） | 零第三方依赖 |
| `self.azurlane_config.get("cookie")` | `plugin.toml` 的 `[config] cookie` | 配置读取方式不同 |

**39 个服务器的映射原样搬过来**（实际 40 条，原表就有 39 个官网服 + 11 个 iOS 服混排）。
那是游戏侧固定数据，不是平台相关逻辑。

### 两个刻意保留的实现细节

**1. `resolve_server` 在入口 `str()`。** 原注释点为「规避 AttributeError」。
测试 `test_numeric_as_int_does_not_crash` 直接传 `int` 守着这条。

**2. 字节截断不是字符截断。** `truncate_bytes()` 按 UTF-8 字节切，
中文一个字 3 字节 —— `text[:1200]` 对中文是 3600 字节，平台照样拒。
并且切的时候 `decode(errors="ignore")`，不产出半个汉字（`\ufffd`）。

### 错误分两类

`AzurlaneError.kind`：

| kind | 场景 | 用户看到 |
|---|---|---|
| `network` | 连不上 / HTTP 非 200 | 「网络错误：…」 |
| `api` | `code != 0`（角色不存在、Cookie 失效） | 「接口提示：未找到该角色」 |

这两类混成一句「查询失败」的话，用户会去查网络 —— 而实际是角色不存在。

分页循环里：**首轮出错就抛；后续轮出错就停**（保留已拿到的）。拉了一半的数据
比一个错误更有用 —— 用户要的是「最近几次建造」。

## 配置

| 键 | 缺省 | 说明 |
|---|---|---|
| `cookie` | `""` | B站 Cookie（建造记录可能需要） |
| `game_id` | `"182"` | 碧蓝航线固定值 |
| `api_host` | `https://le3-api.game.bilibili.com` | 接口主机。测试指向假服务用 |
| `max_build_records` | `500` | 建造条数硬上限（接口上限） |
| `build_page_size` | `50` | 分页大小 |
| `max_lines` | `200` | 单条结果行数上限 |
| `max_text_bytes` | `1200` | 单条文本 UTF-8 字节预算 |
| `request_timeout` | `20.0` | 单次请求超时 |

## 工具

| 工具 | 什么时候用 |
|---|---|
| `azurlane_server` | 「秋季旅行是几服」「120 服叫什么」 |
| `azurlane_user` | 「帮我查下这个号」 |
| `azurlane_builds` | 「最近出了什么船」 |

## 缺什么（如实）

**输出形态降级。** 原插件在非官方平台用合并转发分节点展示（可翻页、可折叠），
这里统一成单条文本 + 行数/字节双上限，超了截断并明确告知（`truncated: true`
+ 文案里带「已截断」）。

不是缺陷：`ToolResult` 只有 `content` 字符串，没有表示「多条合并转发」的语义。
硬要模拟只会得到一个更差的体验。

**没有 `/az help`。** 原插件的帮助文本靠命令触发，这里工具描述本身就是给模型看的
说明书 —— 用户问「怎么用」时模型会照着描述答。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins -p "test_*.py" -v
```

41 条。假接口（`testing.FakeGameApi`）带真实外形 `{"code":0,"data":{...}}`。
覆盖：服务器解析（全名/片段/数字/整数入参不炸/未知数字透传/未知名字/None/空）、
字节截断（不切多字节、suffix 计入预算）、行数上限、档案渲染（完整/无待办副本/
缺字段不炸/无舰队）、建造渲染、客户端（成功/业务错误 kind/网络错误 kind/Cookie 下发/
跨页拉 120 条/接口提前耗尽/首轮失败/硬上限 500）、插件三工具（正常/未知服务器/
api 错误/缺参/空结果/count 收敛/字节上限/行数上限/网络不可达）。

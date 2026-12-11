# qzone-share-resolver

解析 QQ 空间分享动态卡片，提取正文与媒体清单。
**状态：`partial`** —— 解析那段完整可用，入口（引用消息）与出口（合并转发）都缺。

---

## 原插件做什么

`astrbot_plugin_qzone_share_resolver`（309 行）。空间分享到群里的卡片点开要跳 QQ、
还常要求登录。插件：

1. 用户**引用**那张卡片 → 取被引用消息的原始 JSON
2. 抠出**发布者 uin + 动态 cellid**
3. 用这两个值问 qzone 客户端要详情
4. 正文 + 图片/视频以**合并转发**发回群

## 卡片里到底有什么（本插件最有价值的部分）

分享卡片是 `type == "json"` 的消息段，`data.data` 是**HTML 转义的 JSON 字符串**。
里面藏着两种形态的定位信息：

**形态 A：base64 编码的 schema**
```
mqqapi://qzoneschema/?schema=<base64>
  └─ 解码 → mqzone://arouse/detail?...&uin=<uin>&cellid=<hex>
```

**形态 B：普通链接**
```
https://qzone.qq.com/l?...&u=<uin>&i=<cellid>
```

原实现两种都试（先 A 后 B，缺哪个补哪个），外加一层兜底：把整条原始消息
`json.dumps` 后全文匹配 —— 不同 NapCat 版本把卡片塞在不同层级。

**移植时发现原实现漏了一个形态**：有的卡片把 `mqzone://arouse/detail?uin=..&cellid=..`
**明文**带出来，不编 base64。原实现在这里只能靠 `u=` / `i=` 那条路捡漏，
而 `mqzone://` 用的是 `uin=` / `cellid=` 参数名 —— 所以它是真的漏了。
这里补了形态 A'（`test_whole_message_fulltext_fallback` 守着）。

## AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 | 在 Jarvis 里 |
|---|---|---|
| `event.get_messages()` 找 `Reply` 段 | 要求用户**引用**消息 | **没有引用段** |
| `bot.call_action("get_msg", message_id=)` | 拿被引用消息的完整 JSON | **没有这个能力** |
| `context.get_registered_star("astrbot_plugin_qzone_ultra")` | 跨插件取 `controller`（含登录态） | **没有插件间调用** |
| `from data.plugins.<other_plugin>... import extract_post_media` | 直接 import 另一个插件的模块 | 宿主不给插件互相 import |
| `Node` / `Nodes` + 四级降级 | 媒体表达失败就退成链接，最后只发文本 | **没有转发节点** |
| `@filter.platform_adapter_type(AIOCQHTTP)` | 只有 aiocqhttp 注册命令 | 平台维度不存在 |

## 在 Jarvis 里换成什么做法

| 原实现 | Jarvis | 状态 |
|---|---|---|
| 从被引用消息抠卡片 | **接受卡片 JSON 文本** | 可用 |
| `bot.call_action("get_msg")` | 无 | **缺** |
| `qzone_ultra.controller.detail_feed()` | `QzoneDetailSource` 抽象 + HTTP 实现（`qzone_api_base`） | 可用（需外部服务） |
| 复用 qzone_ultra 的 `extract_post_media` | **内置递归扫 URL**（原 `_builtin_extract_media` 完整搬过来） | 可用 |
| Node 合并转发 | 返回结构化 `blocks` 清单 + 纯文本摘要 | **降级** |
| 四级降级发送 | 不需要 —— 不发送就没有发送失败 | — |

### 三个纯函数是核心交付

1. **`parse_share_card(raw)`** → `{uin, cellid, via, biz}` 或 `None`
   - 支持 base64 schema / 明文 `mqzone://` / `qzone.qq.com/l` / 整段 JSON 全文兜底
   - `via` 说明命中的是哪条路径（排查「为什么没认出来」时有用）
2. **`extract_media(raw, include_video, max_items)`** → `[{kind, source}]`
   - 递归扫、按 key 名与扩展名判定、去重、**保序**
3. **`build_forward_plan(...)`** → `{blocks, media, empty, note}`
   - 替代 Node 组装。它只是计划，`note` 里明写「不是转发动作」

### 详情来源可插拔

```python
class QzoneDetailSource:
    available = bool(qzone_api_base)
    def fetch(uin, cellid, appid=311) -> DetailEntry
```

没配 `qzone_api_base` → 抛 `DetailUnavailable`，文案说明「原实现复用
astrbot_plugin_qzone_ultra 的登录态，Jarvis 里没有插件间调用，也没有登录态」。

**不会**回一个空动态 —— 那会让人以为「这条动态没内容」而不是「取不到」。

## 已知问题（如实）

**扩展名命中优先于 key 名。** 动态 JSON 里的 `icon: "xxx.png"` 会被当成图片收进来。
这是原实现的实际口径（`elif k in image_keys or image_suffix.search(url)`），
我没有改 —— 改了会偏离原行为，而我没有真实卡片样本验证哪种更准。
`test_extension_match_wins_over_key_name` 如实记录了这个行为。

要修的话：加一个噪点 key 黑名单（`icon` / `avatar` / `emoji` / `bg`），
但需要有真实动态样本才能确认不误伤。

## 配置

| 键 | 缺省 | 说明 |
|---|---|---|
| `max_media` | `9` | 单条动态最多几项媒体 |
| `include_video` | `true` | 是否包含视频 |
| `qzone_api_base` | `""` | qzone 客户端地址（留空 = 只能解析卡片，取不到详情） |
| `request_timeout` | `20.0` | HTTP 超时 |

## 工具

| 工具 | 什么时候用 |
|---|---|
| `qzone_parse_card` | 只要 uin + cellid |
| `qzone_resolve_share` | 要正文 + 媒体清单 |
| `qzone_capability` | 「能不能转发空间动态」—— 如实说缺口 |
| `qzone_extract_media` | 已有动态 JSON，只要媒体 |

## 缺什么（如实）

要让这个插件变 `complete`，宿主侧要补：

1. **引用消息的表达**。段协议里要能带 `reply` 段与被引用消息 id，
   否则用户只能手动贴卡片 JSON。
2. **`get_msg` 等价能力**。拿到被引用消息的原始段数组。
3. **登录态管理**。要么给插件一个「凭据存储」能力位，要么承认
   qzone 客户端是外部服务（当前选择后者）。
4. **合并转发**。`ToolResult` 只有 `content` 字符串，无法表达「转发聊天记录」。

前三条是入口，第四条是出口。中间段的解析已经完整 —— 这就是为什么它仍值得交付。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins -p "test_*.py" -v
```

42 条。假 qzone 客户端在本地回环。覆盖：卡片解析（base64 schema / 明文 mqzone /
qzone 链接 / HTML 转义 / 裸 JSON 文本 / 整条消息全文兜底 / schema+link 混合补齐 /
非空间卡片返回 None / 坏 base64 回退链接）、媒体提取（扩展名/key 名/协议相对 URL/
转义斜杠/去重保序/include_video/max_items/嵌套/非 URL 忽略）、转发计划（blocks 顺序/
空计划/上限/过滤/空 source 丢弃/note 声明不发送）、摘要文本、插件工具
（解析/缺登录态说明/端到端/404/max_media/排除视频/extract/能力报告/客户端不可达）。

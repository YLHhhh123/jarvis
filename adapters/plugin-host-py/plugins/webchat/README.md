# webchat

浏览器里收发消息：仿 QQ 的网页界面。左边会话列表、右边聊天区、底部输入框。

**状态：`partial`** —— 发消息**已实现**，**仍缺**：拉会话列表 / 拉历史。

**原缺什么**：`message.send_text` 没人实现，「在网页上发一条」发不出去。
**现在**：已通 —— 网页 `/api/send` 走到框架层通用动作。

**仍缺**（目录里没有这两个动作）：`qq.list_conversations`（左侧会话列表只能由
调用方给）、`qq.get_message_history`（历史只能读宿主 `GET /v1/session/{id}`）。

另有**机制降级**（非缺口）：WebSocket 换成 2 秒轮询（标准库没有 WS）。

---

原状态说明（保留）：页面渲染、会话合成、消息段渲染、历史转换、消息通道、
HTTP 路由全部实现并测试；**拉会话列表与历史需要平台能力**，**实时推送改成轮询**。

## 原插件做什么

`astrbot_plugin_webchat`（796 行）：

- 起一个 aiohttp 服务（默认 6500）；
- `/` 返回一段内嵌的 HTML（`WEB_PAGE` 常量，没有构建步骤、没有静态文件）；
- `/ws` WebSocket 推消息；
- 会话/历史/发送**全部实时打 NapCat** 的六个端点
  （`/health` `/conversations` `/groups` `/friends` `/history` `/send`）；
- 图片走 `/api/img_proxy?url=...`（不然浏览器加载 QQ 图片会被防盗链挡）。

## AstrBot 的什么机制迫使它那样实现

1. **NapCat 是唯一数据源。** `self_qq` 从 `/health` 取，用来区分「我」和「别人」。
2. **aiohttp 提供 web 服务**，`AppRunner` + `TCPSite` + `WebSocketResponse`。
3. **前端是一整段字符串常量** —— 零依赖的极致做法，但代价是没有模板引擎，
   拼 HTML 的地方全靠手写，**这正是 XSS 的温床**。

## Jarvis 里换成什么

| 原来的东西 | 现在 |
|---|---|
| `WEB_PAGE` 字符串常量（含全部 JS） | `render_page()` —— 仍是纯字符串模板，但**前端全用 `textContent`** |
| `_napcat_conversations` | `build_conversations()` —— 吃三份响应，剔自己、补全群 |
| `_napcat_msg_to_front` | `to_front_message()` |
| `_text_of` | `text_of_segments()` |
| `_origin_parts` | `parse_origin()` |
| aiohttp `AppRunner` | 标准库 `ThreadingHTTPServer`（`start_server()` 后台线程） |
| WebSocket `/ws` | **2 秒轮询** `/api/events?since=N` |
| `/api/img_proxy` | 同路径，但**只接受 http(s)**（原实现能当 SSRF 用） |
| NapCat 的 `/send` | `message.send_text`（宿主平台动作） |

### 为什么改成轮询

标准库没有 WebSocket 服务端。选项有三个：

1. 引第三方（`websockets` / `aiohttp`）—— 违反零依赖；
2. 自己手写 WS 握手 + 帧解析 —— 那是几百行协议代码，与本插件的目标无关；
3. **改成轮询** —— 功能等价，机制不同，代价是 2 秒延迟。

选了第 3 条。这不是「简化」，是**明确的降级**：README 里写清、`webchat_capabilities`
的 `note` 里写清、`test_page_uses_polling_not_websocket` 钉住。

### 修了原实现的三个安全问题

1. **存储型 XSS**：原实现前端多处直接 `innerHTML` 拼用户文本（`seg.share` 的
   `title`/`url` 就是直接拼的）。现在：
   - 服务端 `render_segment()` 每个可变文本都过 `escape_html()`；
   - 前端 JS **全部用 `textContent`**，代码里连 `.innerHTML` 都不出现；
   - `test_frontend_uses_textcontent` 与 `test_page_has_no_server_state` 钉住。
2. **SSRF**：原 `/api/img_proxy?url=...` 会照单抓任何 URL。现在
   `is_safe_proxy_target()` 只放行 `http`/`https` 且有 netloc 的地址，
   `file://` / `gopher://` / `javascript:` 一律 400。
3. **`javascript:` 链接**：`share` 段的 url 如果不是 http(s)，既不进 `href`
   也不进正文 —— 留着文字也算诱导。

另外默认 `port = 0`（不起服务）：**凭空在宿主机上开一个端口应该是显式决定**，
不该是装完插件就自动发生。

## 需要的平台动作

| 动作 | 语义 | 现状 |
|---|---|---|
| `message.send_text` | 发消息 | ✅ 在 CATALOG 里 |
| `qq.list_conversations` | 会话列表（conversations + groups + friends） | ❌ 缺 → 只能看到「收到过消息的会话」 |
| `qq.get_message_history` | 历史消息 | ❌ 缺 → 只有 WebChat 侧缓存 |

## 工具

| 工具 | 说明 |
|---|---|
| `webchat_url` | 网页地址与启动状态 |
| `webchat_start` / `webchat_stop` | 起/停 HTTP 服务（端口未配则不起） |
| `webchat_conversations` | 已知会话列表 |
| `webchat_ingest` | 把一条平台消息灌进 WebChat（供其他插件推消息） |
| `webchat_history` | 某会话的缓存历史 |
| `webchat_capabilities` | 缺口 |

## HTTP 路由

| 路径 | 方法 | 说明 |
|---|---|---|
| `/` | GET | 页面 |
| `/api/conversations` | GET | 会话列表 |
| `/api/history?origin=` | GET | 历史 |
| `/api/events?since=` | GET | 增量事件（轮询） |
| `/api/img_proxy?url=` | GET | 图片代理（仅 http(s)） |
| `/api/send` | POST | 发消息（`{"origin","text"}`） |

发送失败的错误码是分层的：参数不合法 400 / 缺平台能力 503 / 平台报错 502。
**三个都不是 200** —— 前端据此显示具体原因，不会以为发出去了。

## 测试

```
python -m unittest discover -s plugins/webchat -p "test_*.py"
```

117 条。**不真起 HTTP 服务**（直接调 `handle_*`），**不发任何出网请求**。

覆盖：转义 4、代理 9、origin 8、会话合成 8、段渲染 13、文本拼接 5、
历史转换 13、通道 13、页面 7、查询解析 4、发送校验 4、工具 29、清单 3。

关键断言：

- `test_frontend_uses_textcontent` —— 前端代码里不能出现 `.innerHTML`；
- `test_page_has_no_server_state` —— 页面里不能有会话数据（`GroupMessage:`）；
- `test_img_proxy_rejects_bad` —— `file://` 必须 400；
- `test_send_missing_capability_503` —— 缺能力必须 503 而不是 200；
- `test_port_defaults_zero` —— 默认不开端口。

## 缺什么（一句话）

页面、路由、渲染、通道都是真的，**发消息也是真的**；缺的是
「拉会话列表」「拉历史」两个平台动作，以及 WebSocket（改成了轮询）。

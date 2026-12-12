# music —— 点歌

> 由 `astrbot_plugin_music` v1.0.0（1,865 行：`main.py` 239 + `music_lib/` 1,400+）移植。

## 状态：`partial` —— 文本模式**已实现**，**仍缺**：卡片 / 语音 / 文件三种形态

**原缺什么**：连文本都发不出去（`message.send_text` 没人实现）。
**现在**：文本模式已通 —— `music_send` 在 `mode=text` 时真的调 `message.send_text`。

**仍缺**（三个动作不在 `platform_api.CATALOG`，插件无权往里加）：
- `music.send_card` —— OneBot `music` 段（`type=163` / `type=custom`）；
- `music.send_record` —— `Record.fromURL(...)` 对应的音频段；
- `music.send_file` —— 文件段（`message.send_file` 语义不同，不能顶替）。

另有两条与平台无关：歌词图片渲染要 Pillow（宿主零依赖）、多轮选歌等待要
`session_waiter`（工具是一问一答）。

## 原插件做什么

一句「网易点歌 晴天」或「点歌 晴天 2」：按触发词选平台 → 搜歌 → 列候选 →
用户回序号 → 把歌发出去（四种模式之一）→ 附带歌词与热门评论。

| 平台 | 走哪条路 | 触发词 |
| --- | --- | --- |
| 网易云音乐 | 自家 Web API（`music.163.com/api/search/get/web`） | `网易云` / `网易点歌` / `网易云音乐` |
| QQ 音乐 | 聚合端点（`music.txqq.pro`，`type=qq`） | `qq点歌` / `qq音乐` / `qq` |
| 酷狗 | 聚合（`type=kugou`） | `酷狗点歌` / `酷狗` |
| 酷我 | 聚合（`type=kuwo`） | `酷我点歌` / `酷我` |
| 百度 | 聚合（`type=baidu`） | `百度点歌` / `百度` |
| 一听 | 聚合（`type=1ting`） | `一听点歌` / `一听` |
| 咪咕 | 聚合（`type=migu`） | `咪咕点歌` / `咪咕` |
| 荔枝FM | 聚合（`type=lizhi`） | `荔枝点歌` / `荔枝` |
| 蜻蜓FM | 聚合（`type=qingting`） | `蜻蜓点歌` / `蜻蜓` |
| 喜马拉雅 | 聚合（`type=ximalaya`） | `喜马点歌` / `喜马拉雅` |
| 5sing 原创 | 聚合（`type=5singyc`） | `5sing原创` |
| 5sing 翻唱 | 聚合（`type=5singfc`） | `5sing翻唱` |
| 全民K歌 | 聚合（`type=kg`） | `全民k歌` / `全民` |
| **默认**（`点歌`） | `default_platform`（缺省网易云） | `点歌` |

## AstrBot 的什么机制迫使它那样实现

| 现象 | AstrBot 的原因 |
| --- | --- |
| 选歌要「等下一条消息」 | `@session_waiter(timeout=cfg.timeout)` 把同一会话的下一条消息当本次输入。AstrBot 没有多轮命令抽象，只能暂停 handler |
| 卡片 / 语音 / 文件三种模式全是 OneBot 消息段 | `{"type":"music","data":{"type":"163","id":...}}` / `Record.fromURL(...)` / `File(name=...,file=...)` —— 只有 aiocqhttp 适配器认。`record_supported` / `file_supported` 就是那张平台白名单 |
| 歌词是 Pillow 现画的图 | `LyricsRenderer.draw_lyrics` 逐像素画渐变背景再贴文字，输出 JPEG 字节当 `Image` 段发 |
| 平台判断靠 `event.get_platform_name()` | 每条回复都要判平台，因为消息段表达能力因平台而异 |
| 硬编码 `platform == "aiocqhttp"` 才能发卡片 | 音乐分享卡片没有跨平台等价物，只有 OneBot 有 `music` 段 |

## 在 Jarvis 里换成什么

### 搜索：真实现，零第三方依赖

`urllib.request` 直接打两个公开端点，**两层拆开**（解析层是纯函数，可离线测）：

```python
parse_netease(payload, limit=5)   -> list[Song]   # {"result": {"songs": [...]}}
parse_txqq(payload, source="qq")  -> list[Song]   # {"data": [{"songid", "title", ...}]}
```

请求层两个函数，各自显式带请求头：

| 函数 | 端点 | form |
| --- | --- | --- |
| `search_netease` | `POST <netease_api>` | `s` / `limit` / `type=1` / `offset=0` |
| `search_aggregator` | `POST <txqq_api>` | `input` / `filter=name` / `type=<source>` / `page=1` |

`search_aggregator` 额外带 `X-Requested-With: XMLHttpRequest` + `Origin` / `Referer`
—— 聚合端点会校验，缺了会被当成爬虫。

**占位行被滤掉**：两个端点都会在结果里塞 id 为 `0` 的行，`song_id_ok()` 统一拒掉。
拿 `id=0` 去拉歌词只会 404，所以这一步是必要的而不是洁癖。

### 多轮选歌 → 显式 index

工具是「一问一答」，没有 `session_waiter` 那种挂起状态。所以：

1. `music_search` 一次返回候选清单 + 序号；
2. 用户说「第 2 个」时，模型再调 `music_send(index=2)`。

原 `session_waiter` 里那套「剥触发词 / 剥斜杠 / 取首 token」的解析**保留了**，
放在 `strip_trigger_words` + `parse_user_input` 里：用户直接回一句「2」
或「/点歌 1 卡片」，`music_parse` 工具能把它解成 `index=1, modes=["card"]`。

### 歌词：LRC → 文本

`parse_lrc` 剥掉 `[mm:ss.xx]` 时间轴、按时间升序、**同一时间戳的多条合并成一条**
（合唱 / 双语用 `/` 连接）。原插件把它们画成两行，这里做文本输出，合并后
一句话读完更自然。

图片渲染没有对应能力：宿主零第三方依赖，没有 Pillow。这是**渲染缺口**，
不是平台动作缺口 —— 所以 `music_capabilities` 里它 `action: null`。

### 四种发送模式：判定逻辑保留，能力如实报缺

```python
pick_send_mode(["card", "record", "file", "text"], platform="telegram")  # -> "text"
pick_send_mode(["card", "text"], platform="aiocqhttp")                   # -> "card"
```

| 模式 | 判定条件（与原实现一致） | 执行 |
| --- | --- | --- |
| `text` | 恒可用 | **真的发**：调 `message.send_text` |
| `card` | 平台 ∈ `{aiocqhttp, onebot, napcat}` | 抛 `PlatformCapabilityMissing("music.send_card")` |
| `record` | 平台 ∈ `[config].record_supported` | 抛 `PlatformCapabilityMissing("music.send_record")` |
| `file` | 平台 ∈ `[config].file_supported` | 抛 `PlatformCapabilityMissing("music.send_file")` |

三个音乐动作**刻意没有登记进 `platform_api.CATALOG`**：那是宿主的公共动作目录，
插件不该往里塞自己的动作名。所以它们永远报缺，异常信息里写明
「该动作未在 CATALOG 登记」。测试 `test_missing_actions_declared_in_catalog_or_named`
钉住了这条：断言三个动作确实不在目录里。

## 缺什么（精确列表）

| 缺的 | 类别 | 动作名 | 说明 |
| --- | --- | --- | --- |
| 音乐分享卡片 | 平台动作 | `music.send_card` | OneBot `music` 段（`type=163` 或 `type=custom`）；`platform_api.CATALOG` 无此动作 |
| 语音发送 | 平台动作 | `music.send_record` | `Record.fromURL(...)` 对应的音频段；目录无此动作 |
| 文件发送 | 平台动作 | `music.send_file` | `File(name=..., file=...)` + 本地下载后上传；目录无此动作 |
| 歌词图片渲染 | 渲染能力 | — | 原插件用 Pillow 逐像素画渐变 + 贴字；宿主零第三方依赖，无图像库 |
| 多轮选歌等待 | 交互模型 | — | `session_waiter` 挂起等下一句；工具是一问一答，序号由调用方显式传回 |
| `timeout`（等待超时） | 交互模型 | — | 依赖上一条：没有等待就没有超时 |
| `timeout_recall`（选歌消息撤回） | 平台动作 | — | 原实现靠 `delete_msg(message_id=...)`；宿主没有删消息接口 |
| `enable_comments`（热门评论） | 平台动作 | — | 网易云 `weapi/v1/resource/hotcomments` 要 `enc_params`/`encSecKey` 加密参数（原插件从配置注入），且没有发送通道 |
| `proxy` | 传输层 | — | `urllib.request` 支持 http/https 代理但这里没有接线；socks5 标准库不支持 |

`enable_lyrics`（拉不拉歌词）**保留且生效**：设为 false 时 `lyrics_for` 直接返回空串。

## 工具

| 工具 | 用途 |
| --- | --- |
| `music_search` | 按歌名搜歌，返回候选清单 + 序号 |
| `music_lyrics` | 搜歌并返回歌词文本（LRC 已剥时间轴） |
| `music_song` | 查单曲信息（平台、时长、曲目 id），可选 `enrich` 补齐音频/封面 |
| `music_send` | 发歌。`chat_id` 省略时只做「会走哪个模式 + 缺什么」的判定 |
| `music_platforms` | 列出 13 个平台与触发词 |
| `music_parse` | 试跑输入解析（排查「点歌没反应」），不发请求 |
| `music_capabilities` | 完整度自述：complete 部分 / missing 部分（含动作名与原因） |

## 配置

```toml
[config]
default_platform = "netease"     # 默认平台
song_limit = 5                   # 一次搜几首
select_mode = "list"             # list=列候选 / single=只取第一首
send_modes = ["card", "record", "file", "text"]   # 可写「卡片(1)」
record_supported = ["aiocqhttp", "qq_official"]
file_supported = ["aiocqhttp", "qq_official"]
enable_lyrics = true
timeout = 20
netease_api = "https://music.163.com/api/search/get/web"
txqq_api = "https://music.txqq.pro/"
lyrics_api = "https://api.qijieya.cn/meting/"
max_text_chars = 1200
```

## 测试

114 条。`python -m unittest plugins.music.test_main`

**不发任何外部请求**：三个端点都用本地 `http.server` 假服务，真跑 `urllib`
（URL 拼装、form 编码、请求头、超时参数、JSON 解码全过一遍真链路）；
错误分支用 `mock.patch` 掉 `urllib.request.urlopen`。

| 分组 | 覆盖 |
| --- | --- |
| `ResolveTriggerTests` / `PlatformTableTests` | 13 个平台触发词、整词匹配（「网易云平台」不触发）、大小写、未知默认平台回退 |
| `ParseSongCommandTests` | 基本 / 带序号 / 歌名带数字 / 前导斜杠 / 空歌名 / 非命令 / 尾随空格 |
| `StripTriggerTests` | 剥斜杠、剥触发词、**最长触发词先剥**（「网易点歌」不能留「网易」） |
| `ParseUserInputTests` | 纯序号 / 数字模式 / 命名模式 / 越界 / 未知模式 / 垃圾输入 |
| `FormatDurationTests` / `ClampTextTests` / `FormatSongTests` | 毫秒→`m:ss`、小时进位、垃圾值、截断、曲目文本 |
| `ParseNeteaseTests` / `ParseTxqqTests` | 正常解析、`id=0` 占位行被滤、limit、各种坏形状 |
| `ParseLrcTests` | 排序、同时间戳合并、元信息丢弃、百分秒/毫秒、纯文本回退、截断 |
| `ParseMetingTests` | `{"lyric"}` / 裸字符串 / `[{url,pic,lrc}]` / 空形状 |
| `SendModeTests` | `卡片(1)` 注解剥离、去重、text 恒可用、card 需 OneBot、白名单、优先级挑选、全不可用 |
| `LocalServerSearchTests` | 真 urllib：两个端点的 form 与请求头、limit 转发、single 模式、未知平台、HTTP 500、歌词端点 |
| `ToolTests` | 7 个工具的闭环：搜索 / 无结果 / 传输错误 / 歌词 / 越界 / 空歌词 / 单曲 enrich / 发送（text 真发、card 报缺、无 chat_id 只判定）/ 平台表 / 解析 / 能力自述 |
| `UrlopenMockTests` | HTTPError（含必须 close）、URLError、超时、非 JSON、超时参数透传、响应体上限、空地址 |
| `RegistrationTests` | 7 个工具都注册；零第三方导入；三个音乐动作确实不在 CATALOG |

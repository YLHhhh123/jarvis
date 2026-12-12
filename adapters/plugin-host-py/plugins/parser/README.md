# `parser` — 万能链接解析器

> 由 `astrbot_plugin_parser` v1.5.x 移植。
> 原插件 **14,308 行 / 58 个 py 文件**（本报告表格里写 14,972，含 `tests/` 四个文件）。
> 移植版 **7,884 行 / 25 个文件**（其中测试 1,616 行）。

## 一、原插件解决什么问题

群里贴一条 B站 / 抖音 / 小红书 / 微博 / 快手 / 油管 / 知乎 / A站 / 网易云 / TikTok
链接，机器人自动把它变成「标题 + 作者 + 图 / 视频」。

它的四段流程：

1. **识别** —— 77 条 `@handle(keyword, regex)` 组成的「关键词 → 正则」表，
   按关键词长度降序排，命中即停；
2. **解析** —— 每个平台一个 Parser 子类，调对应 API / 抓页面，产出 `ParseResult`；
3. **渲染** —— `core/render.py`（46KB）用 PIL 把结果画成卡片图；
4. **发送** —— `core/sender.py`（16KB）按内容类型决定发文本 / 图 / 视频 / 合并转发。

## 二、AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
| --- | --- |
| 插件是 `Star` 子类，靠 `@filter.event_message_type(ALL)` 收消息 | 解析入口挂在「每条消息」上，用 `if kw not in text` 做廉价预筛 |
| `BaseParser.__init_subclass__` 自动登记子类 | 77 条正则变成类属性，启动时汇成一张全局表 |
| 结果里存的是 `Task[Path]`（下载已起跑） | 结果对象**不可序列化**，只能在本进程里直接拿去渲染 |
| `event.call_action("send_group_forward_msg")` | 合并转发是平台专属动作，必须走平台 API |
| 多 bot 同群会重复解析 | 专门写了 `EmojiLikeArbiter`（靠抢表情回应的时序判谁赢） |

## 三、Jarvis 里换成什么

| 原实现 | 这里 | 说明 |
| --- | --- | --- |
| `on_message` + 关键词预筛 | `parse_text(text)` / `parse_url(url)` | **纯函数**：给文本，返回结构 |
| `BaseParser._registry` 类级全局 | `pcore.registry.Registry` 实例 | 测试要干净现场 |
| 各 parser 的 `self.session`（aiohttp） | `pcore.net.Http`（urllib + CookieJar） | 零依赖、跨平台共享 Cookie |
| `Debouncer` / `LimitedSizeDict` | `pcore.cache.Debouncer` / `TTLCache` | 可注入时钟 |
| `Downloader`（aiohttp + ffmpeg） | **不下载** | 媒体只给 URL |
| `Renderer`（PIL 排版） | **不做** | 只出结构化数据 + 文本摘要 |
| `MessageSender`（合并转发/卡片） | `message.send_text` / `message.send_image` / `message.send_file` | 缺动作时抛 `PlatformCapabilityMissing` |
| `EmojiLikeArbiter` | **不搬** | 见第五节 |

## 四、三层移植策略的实际执行结果

### 第一层：必须完整 —— **做到了**

核心是「给定 URL → 识别平台 → 调解析器 → 返回结构」。**11 个平台全部可用**：

| 平台 | 取数方式 | 关键词条数 | 状态 |
| --- | --- | --- | --- |
| `bilibili` | `x/web-interface/view`、`polymer/web-dynamic/v1/{detail,opus}`、`live/room/v1/Room/get_info`、`x/v3/fav/resource/list` | 13 | 完整（视频/动态/图文/直播/收藏夹/短链/`bm` 音频请求） |
| `weibo` | `m.weibo.cn/statuses/show`、`h5.video.weibo.com/api/component`、`card.weibo.com/article/m/aj/detail` | 6 | 完整（正文/视频/头条文章/短链/`tv/show`） |
| `douyin` | `iesdouyin.com/share/*` 页面内嵌 `_ROUTER_DATA` + ttwid 匿名 Cookie | 9 | 完整（视频/图文/三种分享页/裸 ID） |
| `tiktok` | `oEmbed` 官方接口，回退页面内嵌 JSON | 2 | 元数据完整，播放直链缺签名 |
| `xhs` | `/explore/*` 与 `/discovery/item/*` 页面内嵌 `__INITIAL_STATE__` | 4 | 完整（两条路径互为回退，与原实现同口径） |
| `kuaishou` | 页面内嵌 `__APOLLO_STATE__`（含 `__ref` 引用表展开） | 3 | 完整（短链跟 3 跳） |
| `youtube` | `oEmbed` | 3 | 元数据完整，**无时长/无直链** |
| `zhihu` | `<script id="js-initialData">` + `api/v4/pins` | 4 | 完整（专栏/回答/问题/想法 + 反爬与登录页判定） |
| `acfun` | `?quickViewId=videoInfo_new&ajaxpipe=1` 的 `window.videoInfo` | 1 | 完整（m3u8 地址，不拼 ts） |
| `ncm` | `/api/song/detail/` + `/api/song/enhance/player/url`（320k→192k→128k 逐档降） | 5 | 完整（单曲/直链/私人直链/短链） |
| `generic` | `<meta og:>` / `<title>` | 1（哨兵） | **新增**，原插件没有 |

注册表算法逐条保留：**长关键词优先**、**先 `in` 预筛再 `search`**、**空关键词合法**、
**同长度按平台名稳定排序**（同一份文本跑多少遍结果一致）。

### 第二层：尽量保留 —— **做到了**

| 项 | 原插件 | 这里 |
| --- | --- | --- |
| 缓存 | `LimitedSizeDict`（有界无 TTL） | `TTLCache`（TTL + LRU + 命中率统计） |
| 防抖 | `Debouncer`（link + resource_id） | `Debouncer`（同语义，**link 在解析侧、resource 在发送侧**，见下） |
| 去重 | 会话级 | 同左，另加 `url_key()` 归一化（去 `utm_*`、参数排序） |
| 错误分类 | `ParseException` / `RedirectException` / `DownloadException` / `DurationLimitException` | `HttpError` → `TransportError` / `StatusError` / `DecodeError`；平台侧统一 `ValueError` 带原因 |
| 配置驱动开关 | `_conf_schema.json` 的 19 个平台 `enable` + `use_proxy` + `cookies` | `[config]` 平铺 `platform_<name>` + `cookies_<name>`，两种写法都认 |
| 白/黑名单 | 有（先白后黑） | 同左，`session_allowed()` |
| 正文/媒体上限 | `max_text` / `pages` 限制 | `max_text_chars` / `max_media`，**截断时记 note 不静默丢** |

**关于防抖位置的一个决定**：原插件在一条 `on_message` 流程里先判 link 防抖（解析前）
再判 resource 防抖（发送前）。移植后解析与发送是**两次独立调用**（解析还可能命中缓存），
把 resource 防抖放在解析侧会让「只想看看内容」被判成重复发送。所以拆开：
**link 防抖省网络请求（解析侧），resource 防抖省一次消息（发送侧）**。

### 第三层：明确放弃 —— **逐项列清**

| 放弃的东西 | 行数 | 为什么 |
| --- | --- | --- |
| `core/render.py` 卡片渲染 | 1,200+ | 要 PIL + 字体 + emoji CDN（`apilmoji`）。**零依赖做不到**，改成 `summarize()` 文本摘要 |
| `core/download.py` 下载器 | 500+ | aiohttp 流式下载 + ffmpeg 合流 + yt-dlp。媒体只给 URL，下载交给平台侧 |
| `core/sender.py` 合并转发 | 480 | 需要 `send_group_forward_msg`；`platform_api.CATALOG` 里没有，**不伪造** |
| `EmojiLikeArbiter` 仲裁 | 130 | 依赖 aiocqhttp 的 `message_obj.raw_message`（`message_id`/`time`/`self_id`）。Jarvis 没有「多 bot 抢同一条消息」这回事 |
| `BilibiliLogin` 扫码登录 | 300+ | 要 `bilibili-api` 的登录流程 + 二维码渲染 + 轮询。**不搬**（配置里直接填 Cookie） |
| `bilibili` 视频流直链 | — | 要 wbi 签名（`w_rid`/`wts`）+ Referer 防盗链。**只给视频页 URL + cid** |
| `bilibili` AI 总结 | — | 要有效 Cookie 的 `get_ai_conclusion` |
| `twitter` / `instagram` / `pixiv` / `nga` / `iwara` / `qzone` / `xiaoheihe` / `allcpp` / `shipinhao` | 4,000+ | 见下 |
| `tiktok` / `youtube` 视频下载 | — | nsig 签名要 JS 解释器 |
| `douyin` / `xhs` / `kuaishou` 图片渲染与图集拼接 | — | 同 render |

**没搬的 9 个平台，逐个理由**：

- `twitter`（`xdown.app` 第三方解析）—— 依赖外部解析服务，那服务本身随时挂；
- `instagram` —— 要登录态 + 图集 GraphQL，无 Cookie 只能拿登录墙；
- `pixiv` —— 要 OAuth refresh token 换 access token；
- `nga` —— 要 `ngaPassportUid`/`ngaPassportCid` + 特定 UA 白名单；
- `iwara` —— 要 JWT，且 R18 内容有分级开关；
- `qzone`（48KB，原插件最大的单文件）—— 要 SnowLuma 的一次性 token（`qzone_api.py` 22KB 专做这个）；
- `xiaoheihe` —— 要 `deviceprofile/v4` 的设备指纹上报；
- `allcpp` —— 要 `icp.red` 短链两跳 + 签名参数；
- `shipinhao` —— 要腾讯元宝 Cookie（`yuanbao.tencent.com`）。

这 9 个平台**不注册关键词**，所以贴它们的链接时会落到 `generic` 兜底拿到标题摘要 ——
不是静默失败，而是「能拿到多少给多少」。

## 五、平台动作缺口（如实标注）

`platform_api.CATALOG` 里只有 `message.send_text` 与 `message.send_image`。
所以：

| 想做的事 | 动作名 | 现状 |
| --- | --- | --- |
| 发文本摘要 | `message.send_text` | ✅ 在目录里 |
| 发单张图 | `message.send_image` | ✅ 在目录里（收 URL / 本地路径 / **原始字节**） |
| 发文件 | `message.send_file` | ✅ 在目录里（收 URL / 本地路径 / 原始字节），`parser_send` 真的会发 |
| 发视频 | `message.send_video` | ❌ **不在目录里**，`media_plan()` 标 `missing` |
| 发音频 | `message.send_audio` | ❌ 同上 |
| 合并转发 | `message.send_forward` | ❌ 同上 |

`parser_send` 的行为：能发的发，发不了的进 `missing[]` 并带动作名、类型、URL ——
**不返回假成功**。视频/音频缺动作的原因是它们要转码/流式传输，而
`message.send_image` 那种「给个 URL 或字节就行」的语义覆盖不到。

## 六、工具面

| 工具 | 作用 |
| --- | --- |
| `parse_link` | 主入口。给一段文本，自动找链接并解析 |
| `parse_platform` | 强制用指定平台解析（短链多平台都认时用） |
| `parser_platforms` | 列出 11 个平台、关键词数、启用状态、是否要 Cookie |
| `parser_stats` | 缓存命中率、防抖记录、各平台最近错误、缺哪些动作 |
| `parser_send` | 解析 + 发送（含资源级防抖） |
| `parser_cache_clear` | 清缓存 + 清防抖记录 |

**没有钩子**：原插件挂 `@filter.event_message_type(ALL)` 自动解析，而 Jarvis 的钩子
不是消息级事件（见 `PLUGIN-HOOKS.md` 的四个钩子）。理由与 `points_shop` 把
「行为积分」改成显式调用一致。

## 七、测试

```bash
cd adapters/plugin-host-py
python -m unittest plugins.parser.test_main -v
```

**136 条**，一个用例都不连外网：

| 组 | 覆盖 |
| --- | --- |
| `RegistryMatchTests` (13) | 平台清单、关键词计数、长关键词优先、裸 BV、聊天噪声不误命中、顺序确定、平台开关、`match_platform` 隔离、`match_all`、分组取值、配置两种写法、白黑名单 |
| `ExtractJsonTests` (10) | 嵌套括号、字符串里的 `{}`、转义引号、缺锚点、锚点后无 JSON、数组根、`JSON.parse` 包装、多候选名、`script`/`meta`/`title`、`dig` |
| `TextUtilTests` (13) | `url_key` 归一化、去 share 参数、URL 去重、协议补全、host/query/path、`clean_html` 段落、`truncate` 边界、类型转换、时间/时长格式、文件名稳定 |
| `WeiboIdTests` (6) | 4 组已知 mid↔id、300 组随机回环、空输入、单位数、base62 上限、**时间解析与主机时区无关** |
| `ModelTests` (13) | 未知 kind 拒绝、`to_dict` 省略空值、类型推导、指纹稳定性与敏感性、转发影响指纹、dict 往返、垃圾输入、摘要形状、媒体计划缺口与张数上限 |
| `CacheTests` (13) | TTL 过期、LRU 淘汰、容量校验、`get_or_set` 只调一次、异常不缓存、purge/stats、防抖窗口/分会话/关闭/link 与 resource 分离/forget |
| `BilibiliParseTests` (8) | 视频成功、分 P 取模、`code≠0`、HTTP 500、动态图集、直播间、统计单位、`bm` 音频意图 |
| `WeiboParseTests` (7) | status 成功、`ok=0`、403 风控、非 JSON、转发变 repost、文章 `<p>/<img>` 顺序、`tv/show` mid 换算、视频组件 |
| `AcfunTests` (8) | `videoInfo` 解析、转义、码率选最优、**列表变短不炸**、`ksPlayJson` 字符串、缺字段、日期 UTC |
| `KuaishouTests` (7) | `__ref` 展开、深度保护、挑带 URL 的 photo、找不到抛错、manifest 取流、完整组装 |
| `ZhihuLogicTests` (9) | 挑战页/登录页判定、`js-initialData`、首个回答、内容顺序、头像模板、文章端到端、被拦抛 `ZhihuBlocked` |
| `NcmTests` (6) | 歌手拼接、空、封面尺寸只拼一次、无播放地址记 note、有播放地址、码率逐档降 |
| `GenericTests` (7) | 内网/回环拦截、`og:` 组装、无 HTML、端到端、非 HTML 拒绝、跳过私有地址 |
| `PluginSurfaceTests` (18) | 6 个工具注册、无链接/空文本/被黑名单/插件关、解析失败结构化、平台清单、stats 形状、缓存命中、链接防抖、**解析两次不被误判**、**resource 防抖在发送侧**、清缓存、未知平台、缺动作如实报、假客户端发送、**文件真的发出**、`chat_id` 必填 |
| `ConfigTests` (2) | `plugin.toml` 可解析、清单 id 与代码一致 |

## 八、坑（移植过程中真踩到的）

1. **`plugin_test_support` 只在 `exec_module` 期间把插件目录放进 `sys.path`**，退出
   就删。函数体内的 `from pcore.redirect import ...` 会在**调用时**才解析，那时
   路径已经没了 —— `ModuleNotFoundError`。**兄弟模块必须在模块级 import 完**。
2. **`sys.modules` 是进程级共享**。内部包不能叫 `core` / `models` / `registry`
   这种大路货 —— 两个插件各有一个 `core/` 就必然串味（先加载的赢）。所以用
   `pcore` / `platforms` 这种带前缀的名字。
3. **「一条正则匹配一对标签」在 HTML 上是错的**。`<(p|img)>(.*?)</\1>` 遇 `<img>`
   这种无闭合元素，`.*?` 只能吃到文档末尾，**后续所有段落被吞掉**。原实现靠
   BeautifulSoup 不踩，零依赖必须自己写线性扫描（`pcore.fetch.scan_blocks`）。
4. **空白关键词会抢所有链接**。本打算用 `@handle("", ...)` 做通用兜底，结果它把
   B站链接也吃走了（`"" in text` 恒真 + 正则匹配任何 URL）。改成**哨兵关键词**
   + `Registry` 的 `fallback` 标记（不参与常规匹配，只能 `match_platform` 显式触发）。
5. **`bm<BV>` 被 `BV` 抢走**。两个关键词都是 2 字符，同长度按平台内注册序 ——
   `BV` 先注册就赢。原实现的裸 BV/av/bm 是**整串锚定**（`^...$`）的，照抄后正常。
6. **微博 `mid ↔ id` 不是简单 base62**。`mid2id` 是「反转 → 7 位切块 → 每块反转
   base62（非末块补零到 4 位）→ 块列表反转」；反解时**首段长度不确定**（1~4 都
   可能），所以要对 4 种切法各算一次并用 `mid2id` 回环校验。已用 300 组随机值验证。
7. **`time.mktime` 受主机时区影响**。原 `_parse_created_at` 用
   `mktime(strptime(...))`，在东八区以外会偏 8 小时。这里用
   `email.utils.parsedate_to_datetime` 得到带时区的 datetime 再取时间戳。
8. **`truncate` 的负索引**。原写法 `text[: limit - len(suffix)] + suffix` 在
   `limit < len(suffix)` 时取到负索引，结果「后半段 + 后缀」比原文还长。
9. **A站的 `ksPlayJson` 两次转义**。原实现无条件做 `\\\\"` → `\\"` → `"`，遇到
   本来就合法的 JSON 会把字符串边界弄坏。改成「原样 → 去一层 → 去两层」三次尝试。
10. **A站硬编码 `representation[3]`**。码率列表少于 4 项直接 `IndexError`。改成按
    `height` 降序挑最优。
11. **知乎正文丢字**。原实现只把「图片前的文字」挂到图块上，末尾缓冲区为空时
    正文整体消失。这里 `text` 收全部段落，图块另带自己的前导文字。
12. **JSON.parse 的内层正则**。`JSON\.parse\((['"])(.*?)\1\)` 遇到
    `JSON.parse("{\"k\":1}")` 只会吃到 `{\` —— 必须允许转义，改成
    `((?:\\.|(?!\1).)*)`。

## 九、状态

**complete** —— 第一层（11 个平台的识别与解析）、第二层（缓存/去重/格式化/配置）
全部实现且有测试。

**partial 的部分**（缺口已在第三层列清）：媒体**下载**、卡片**渲染**、合并**转发**、
9 个需要登录态/签名的平台。这些不是「没写」，是「零依赖 + 平台动作缺失」双约束下
做不了；本插件对每一条都**如实记 note 或返回 missing 动作**，没有静默降级。

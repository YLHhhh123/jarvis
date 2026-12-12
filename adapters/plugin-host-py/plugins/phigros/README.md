# `phigros` — Phigros 音游数据查询

> 由 `astrbot_plugin_phigros` v2.x 移植。
> 原插件 **14,723 行 / 54 个 py 文件**（本任务表格写 13,336，含 `.py` 之外的文件差异）。
> 移植版 **6,077 行 / 8 个文件**（其中测试 1,245 行、静态数据 2,289 行）。

## 一、原插件解决什么问题

群里问「@某人 RKS 多少」「Best30 发一下」「搜一下 Spasmodic」，机器人去
**Phigros Query 开放平台**拉数据，渲染成图发回来。六件事：

1. **账号绑定** —— 存 TapTap 的 `sessionToken`（扫码或手填）；
2. **存档查询** —— `/save` 拿昵称 / RKS / 课题模式段位 / 全部成绩；
3. **Best30 / BestN** —— 从 `rks.b30Charts` + `game_record` 拼 30 条；
4. **RKS 历史** —— `/rks/history` 拉时间序列，画折线；
5. **排行榜 / 名次区间 / 搜歌 / 新曲速递** —— 四个只读接口；
6. **单曲成绩图** —— `/image/song`，曲名有歧义时返回候选列表。

## 二、AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
| --- | --- |
| 插件是 `Star` 子类，命令靠 `@filter.command` | 16 个命令各一个 handler，参数从消息文本里切 |
| 有 `AstrBotConfig` 与 WebUI 面板 | 11 个配置项走 `_conf_schema.json` |
| `event.get_platform_name()` + `get_sender_id()` | 绑定键是 `"<platform>:<user_id>"` |
| 依赖 Pillow / playwright / svglib | 220KB 渲染器（`renderer` 21K + `design_system` 67K + `phi_style_renderer` 87K + `svg_converter` 47K） |
| 有后台任务与定时器 | `illustration_updater`（24KB）每 7 天同步曲绘 |
| 无统一错误类型 | `query_commands.py` 每个命令都是 `try/except Exception: 回一句中文` |

## 三、Jarvis 里换成什么

| 原实现 | 这里 | 说明 |
| --- | --- | --- |
| aiohttp + 令牌桶 + `@retry` + `HybridCache` + `Encryptor` | `apiclient.PhigrosClient`（urllib + 单调时钟限流 + 窄化重试 + `ApiStats`） | 零依赖；`Encryptor` != 加密，见第五节 |
| `_extract_b30_data`（140 行，兼容三种存档形状） | `playerview.extract_save`（**一个入口，三种形状，报 `shape`**） | 纯函数，可离线测 |
| 220KB 图片渲染 | `formatting.py`（文本，字段与原图逐项对齐） | 第三层 |
| `user_data_manager`（base64「加密」+ 每次写都备份） | `bindings.BindingStore`（**原子写 + 单 `.bak`**，默认不落盘） | 第五节 |
| `tap tap_login`（19KB 扫码登录） | **不搬** | 要浏览器流程 + 二维码渲染 + 轮询 |
| `illustration_updater`（24KB） | **不搬** | 曲绘是给渲染器用的，文本输出不需要 |
| 16 个命令 | 13 个工具 | 命令 → 工具，参数从 dict 读 |
| `utils.resolve_illustration_path` | **不搬** | 同上（没有曲绘） |

## 四、三层移植策略的实际执行结果

### 第一层：必须完整 —— **做到了**

**查询逻辑全部可用**，七条链路：

| 链路 | 数据来源 | 输出 |
| --- | --- | --- |
| 存档 | `POST /save` → `extract_save` | 昵称 / RKS / 段位 / 记录数 / b30 平均 |
| Best30 | 同上 → `PlayerView.b30` | 30 行成绩（曲名/难度/定数/score/acc/评级/FC/rks） |
| RKS 历史 | `POST /rks/history` | 当前/最高/总数 + 火花线 + 逐条涨跌 |
| 排行榜 | `GET /leaderboard/rks/top` | 名次 + 昵称 + RKS |
| 名次区间 | `GET /leaderboard/rks/by-rank` | 同左，带区间 |
| 搜歌 | **本地 299 首表**（不花 API 配额） | 曲名/曲师/定数/ID |
| 新曲速递 | `GET /song-updates` | 版本/日期/内容（markdown 清洗） |
| 单曲详情 | 本地表 + 可选账号成绩 | 曲师/画师/四难度定数与谱师 |
| 服务端成绩图 | `POST /image/bn`、`POST /image/song` | SVG/PNG 原始内容（见第六节） |

**数据模型**（`playerview.py`）覆盖原 `_extract_b30_data` 的全部兼容逻辑：

- 三种存档形状（`save` / 扁平 / `summaryParsed`），**报 `shape`** 让「字段取不到」
  能立刻定位到「服务端换了形状」；
- 昵称按 `nickname/name/userName/alias/displayName/selfIntro` 六键依次试（原
  `get_nickname`），并去 HTML 标签（原 `clean_nickname`）；
- 玩家 id 按 `playerId/objectId/id/userId/uid` 五键（原 `get_player_id`）；
- b30 里查不到完整成绩时**保留条目**（rks 有值、score/acc 归零）并记 note ——
  原实现同（否则 b30 不足 30 条）；
- **定数从本地表补**（原插件 b30 不带定数，靠渲染器查表）；
- 课题模式段位阈值 **逐字照抄**：`450→彩色 420→金色 390→红色 360→蓝色 330→绿色 其余白色`。

### 第二层：尽量保留 —— **做到了**

| 项 | 原插件 | 这里 |
| --- | --- | --- |
| 重试 | `@retry(max_attempts=3, delay=1.0, backoff=2.0, jitter=0.1)` | 同参数；但**只对 429/5xx/网络错重试**（4xx 不重试，见第八节坑 1） |
| 限流 | 令牌桶（`datetime.now()` 滑动窗口） | 滑动窗口（`time.monotonic()`）—— 不受系统时间跳变影响 |
| 缓存 | `HybridCache`（LRU 1000 + 磁盘 3600s） | **不做**（跨进程工具调用不需要；`/save` 本身快） |
| 参数校验 | `ValidationError`（`session_token` 非空、`limit` 1-100、`n` 1-50、`theme` 黑白） | 全部保留，且**在发请求之前**校验（不白花配额） |
| 错误分类 | 6 个异常类 | 7 个（`NetworkError`/`ApiStatusError`/`RateLimitError`/`ValidationError`/`DecodeError`/`PhigrosApiError` + 工具层 `internal_error`） |
| 监控 | `monitoring.py`（8KB，给 WebUI 画图） | `ApiStats`（调用数/失败数/重试数/平均耗时/按端点） |
| 配置 | 11 项 `_conf_schema.json` | 13 项 `[config]`（保留原 11 项同名，另加 `max_requests`/`window_seconds`） |
| 绑定备份 | 每次写都复制一份带时间戳的备份，保留 7 天 | **原子写 + 单 `.bak`**（写前把旧文件挪成 `.bak`） |

### 第三层：明确放弃 —— **逐项列清**

| 放弃的东西 | 行数 | 为什么 |
| --- | --- | --- |
| `renderer.py` | 21,107 B | 要 Pillow。**零依赖做不到** |
| `design_system.py` | 66,820 B | 同上（它是渲染器的设计系统，含字体/布局/量表） |
| `phi_style_renderer.py` | 87,101 B | 同上 |
| `svg_converter.py` | 46,822 B | 要 `svglib` + `reportlab` 把 SVG 转 PNG |
| `html_playwright_renderer.py` / `html_pil_renderer.py` | 25,558 B | 要 playwright / 浏览器 |
| `image_generator*.py`（3 个） | 33,852 B | 同上 |
| `advanced_renderer.py` | 6,611 B | 同上 |
| `taptap_login.py` + `taptap_login_api.py` | 36,267 B | 要 TapTap 扫码登录流程（二维码渲染 + 轮询 + 设备指纹） |
| `illustration_updater.py` | 24,223 B | 从 GitHub 同步曲绘；文本输出不需要曲绘 |
| `save_manager.py` | 6,652 B | 原插件的「存档快照」功能（本地存历史存档做对比）。Jarvis 侧没有触发点，且与 RKS 历史重复 |
| `core/monitoring.py` | 8,300 B | 给 WebUI 画图表的；这里换成 `ApiStats` |
| `core/security.py`（`Encryptor`） | 3,245 B | base64 混淆不是加密 —— 见下 |
| `core/thread_pool.py` | 3,588 B | 原插件用它把 PIL 渲染挪到线程池；没有渲染就不需要 |
| `video_sender.py` | 3,536 B | 随机播放本地 Phigros 视频；零依赖没有视频编解码 |
| `frontend/`（HTML/CSS/JS） | 100,000+ B | WebUI；Jarvis 有自己的 Web |
| `resources/`（20 个数据文件） | 400,000+ B | 只搬了 `difficulty.csv` + `info.csv` 两张（内联进 `songdata.py`），其余（`chapters.json` 68KB / `nicklist.yaml` 35KB / 曲绘索引）没搬 |

**关于 `core/security.py` 的 `Encryptor`**：它的实现是 `base64.b64encode(token)`
加一个 `enc:` 前缀。这不是加密 —— 任何拿到文件的人 `b64decode` 一次就还原。
留着它只会给人「已经加密了」的错觉，所以**不搬**，改成：

- 默认 `persist_bindings = false`（纯内存，重启即失效）；
- 要落盘时文件权限 `0600`（POSIX），README 写明明文；
- 模块文档里写明「为什么不加密」的取舍。

## 五、绑定存储的三个改动

原 `core/user_data_manager.py` 的三个问题：

| 问题 | 原实现 | 这里 |
| --- | --- | --- |
| token 的「加密」 | `base64` + `enc:` 前缀 | **不混淆**，默认不落盘，落盘则 0600 且文档写明 |
| 每次写都备份 | 每次 `json.dump` 后复制一份带时间戳的文件，保留 7 天 | 原子写（`mkstemp` + `fsync` + `os.replace`）+ 单 `.bak` |
| 坏 JSON 静默清空 | `except: self._data = {}` —— **所有用户一次全丢** | 留档 `.bad` 并**抛 `StoreError`**，让运维看得见 |

## 六、平台动作缺口（如实标注）

| 想做的事 | 动作名 | 现状 |
| --- | --- | --- |
| 发文本（存档/B30/榜单/搜歌等全部文本输出） | `message.send_text` | ✅ 在目录里 |
| 发服务端渲染的成绩图 | `message.send_image` | ✅ 在目录里且**契约匹配**：它收 URL / 本地路径 / **原始字节**，`/image/bn` 的 SVG 原文按字节发出去 |
| 落盘后发文件 | `message.send_file` | ✅ 在目录里（收 URL / 本地路径 / 原始字节） |

调用路径是：`phi_bn_image` / `phi_song_image` 给了 `chat_id` 就用
`message.send_image` 发原始字节；缺动作时返回 `platform_capability_missing`
（带 `format` 与 `size`），并在 `_try_send_image` 里区分「宿主没实现」与
「call 时抛能力缺失」两种情况。

**没有伪造路径**：不会把 SVG 写到一个假路径再传进去 —— 那会在平台侧变成
「文件不存在」，比直接报缺口更难查。

## 七、工具面（13 个）

| 工具 | 作用 |
| --- | --- |
| `phi_bind` / `phi_unbind` | 绑定 / 解绑 sessionToken |
| `phi_save` | 存档摘要（昵称/RKS/段位/记录数/b30 平均） |
| `phi_b30` | Best30（可 `limit` 到 1-30） |
| `phi_rks_history` | RKS 历史（火花线 + 逐条涨跌） |
| `phi_song` | 单曲详情（本地表）+ 可选自己的成绩 |
| `phi_search` | 搜歌（**本地 299 首表**，不花 API 配额） |
| `phi_leaderboard` | 排行榜 Top |
| `phi_rank` | 名次区间 |
| `phi_updates` | 新曲速递 |
| `phi_bn_image` | 服务端 BestN 成绩图 |
| `phi_song_image` | 服务端单曲成绩图（歧义时返回候选） |
| `phi_metrics` | 调用统计 / 限流余量 / 绑定数 / 曲目库规模 / 缺哪些动作 |

**没有钩子**：原插件全是显式命令（`/phi_*`），没有「每条消息都跑一遍」的逻辑，
工具面正好对应。

## 八、测试

```bash
cd adapters/plugin-host-py
python -m unittest plugins.phigros.test_main -v
```

**129 条**，不连外网（API 用假 opener 拦 `urlopen`；需要真 HTTP 语义时起 127.0.0.1）：

| 组 | 覆盖 |
| --- | --- |
| `SongDataTests` (12) | 表完整 299 首、payload 形状、JSON 可序列化、未知曲不炸、跳过缺失难度、三种 id 形态、精确名优先、按曲师搜、空/无命中、limit、最难的排序 |
| `ClientSuccessTests` (10) | POST 携带 token/version/calculate_rks、global 版本、RKS 历史 body、SVG 原文、GET 参数拼装、`count` vs `end`、候选列表 vs SVG |
| `ClientValidationTests` (9) | 空 token、坏版本、limit 0/101/-1、负 offset、n 0/51、坏 theme、坏 format、空关键词、start/end 关系、空曲名 —— **全部断言没发请求** |
| `ClientErrorTests` (10) | 404 不重试、500 重试后成功、500 耗尽、429 用 Retry-After、网络错重试、网络错耗尽、坏 JSON、数组/对象形状、空 body、stats 记账 |
| `RateLimiterTests` (4) | 窗口内放行后拦住、窗口滑动、0=无限、客户端层触发限流后**不打网络** |
| `PlayerViewTests` (15) | 三种 shape、b30 降序、b30 均值、定数本地补、满分判 φ、缺记录的条目保留 + note、空/非对象 payload、昵称去 HTML、段位 11 个阈值点、最高定数、dict JSON 安全、双人对比、评级 5 档、`game_record` 索引形状 |
| `FormattingTests` (22) | 三项格式化、头部字段、无段位时省略、B30 行、limit、空、单曲（含/不含成绩）、搜歌结果与无命中、排行榜与空、区间、RKS 历史含火花线、空、新曲速递 markdown 清洗、候选、火花线四种输入、metrics 文本、CJK 宽度截断 |
| `BindingStoreTests` (8) | 纯内存、空 token 拒绝、坏版本拒绝、解绑、落盘往返、`.bak` 产生、坏文件抛错并留档、clear、键格式 |
| `PluginToolTests` (30) | 13 个工具注册、绑定后查存档、无绑定/未绑定、直传 token、过期 token（401 → `status_error`）、空存档、B30 与 limit 边界（**不花配额**）、RKS 历史与网络错、单曲三种路径、搜歌三条、排行榜、区间默认与显式、新曲速递与形状错误与边界、解绑、**发图两种缺口分报**、render 关闭、metrics、配置强转与回退、清单一致 |
| `LiveHttpTests` (3) | 真 http.server 下的成功、429 Retry-After、500 重试计数 |

## 九、坑（移植过程中真踩到的）

1. **`@retry` 对所有非 200 重试是错的**。原实现把 401/404 也重试三次 —— 结果是
   「token 失效」要等三次退避才报出来，还把真正的 `detail` 埋在最后一次的网络
   等待后面。改成只重试 `429 / 5xx / 网络错`。
2. **`datetime.now()` 做限流窗口会被系统时间跳变破坏**。时间往回跳时窗口里的
   记录全都「变新」，限流失效。改用 `time.monotonic()`。
3. **`int(args.get(k) or default)` 吞掉合法的 `0`**。写 `phi_updates` 时发现
   `count: 0` 被当成「没给」→ 静默变 3 → 范围校验永远不触发。改成 `int_arg()`：
   只有 `None`/空串/非数字算缺省，`0` 照常进校验。
4. **参数校验放在取数之后白花配额**。`phi_b30` 与 `phi_updates` 原来先查 API 再
   校验 `limit`/`count`。改成先校验 —— 测试里用 `client.stats.calls == 0` 钉住。
5. **`message.send_image` 的契约曾经不匹配**。早期它只收 URL / 本地路径，而
   `/image/bn` 给的是 SVG 原文 —— 那时候只能报 `image_payload_unroutable`。
   宿主后来把它扩成「收原始字节」，这条链路才真正打通；插件按字节发，
   仍然保留「缺动作就报 `platform_capability_missing`」的分支。
6. **`challenge_rank_color(0)` 与 `challenge_rank_color(300)` 的差别**。原阈值表
   最后一档是 `(0, "白色")`，所以 300 点是「白色」而不是「没有颜色」。空串只留给
   `0` / `None`（= 没打过课题模式）。
7. **原插件 `_extract_b30_data` 对 `graph_record` 键的处理**：`song_key.split(".")[0]`
   取的是**曲名部分**（`Song.Composer`），不是完整 id。b30 的 `songId` 也是这套，
   所以 `build_record_index` 必须照抄这个截断，否则两边对不上。
8. **`sessionToken` 的「加密」不是加密**。见第五节。

## 十、状态

**complete** —— 第一层（存档 / Best30 / RKS 历史 / 排行榜 / 名次区间 / 搜歌 /
单曲详情 / 新曲速递）与第二层（重试 / 限流 / 校验 / 错误分类 / 统计 / 配置 /
绑定存储）全部实现且有 129 条测试。

**partial** —— 图片**渲染**（本地 Pillow 那套 220KB）、**扫码登录**、**曲绘同步**。
「服务端成绩图发送」现在是 **complete**（`message.send_image` 已支持原始字节）。

第三层表里逐项列了放弃的行数与理由，没有静默省略。

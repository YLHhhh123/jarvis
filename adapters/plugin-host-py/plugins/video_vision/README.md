# video_vision —— AI 看视频

> 由 `astrbot_plugin_video_vision` v1.1.0（574 行：`main.py` 411 / `douyin_dl.py` 163）移植。
> 状态：**partial**。

## 原插件做什么

用户丢一个抖音链接过来，AI 只会说「我看不了视频」。原插件把链路补上：

1. **下载**：短链重定向 → 提取视频 ID → 注册匿名 `ttwid` → 抓 `iesdouyin` share 页 →
   解析 `window._ROUTER_DATA` → 取直链（并探测更高质量）→ 下载 mp4；
2. **理解**：`direct` 模式用 ffmpeg 抽音频 + 关键帧，直接喂全模态模型
   （原文实测「能真正理解内容（如弹唱吉他、人生哲思）」，而回退服务只喂关键帧、
   无转写时「只能说出时长分辨率」）；
3. **追问**：`sessions.json` 记住每个会话最近一次的总结，`question` 在它上面追问。

它还带一个**私聊自动解析**：私聊里发抖音链接 → 自动下载总结 → 把
「插件已替你看过视频」的提示注入文字 AI 的上下文，这样 AI 不会再说「我看不到」。

## 原插件靠哪些 AstrBot 机制

| 机制 | 逼出来的写法 |
|---|---|
| `aiohttp`（宿主依赖） | `ClientSession` + `FormData` + `iter_chunked` |
| `subprocess.run(["ffmpeg"/"ffprobe", ...])` | 抽音频与关键帧 |
| `event.set_extra("video_vision_auto_summary")` + `on_llm_request` | 私聊自动解析：先把摘要挂 extra，再在下一个请求里 `req.contexts.insert(0, {"role":"system",...})` |
| `event.is_private_chat() is not True: return` | 只在私聊触发；`except` 里也 `return`（拿不到就保守跳过） |
| `event.message_str` 里的链接/纯数字 | `_find_douyin_link()` 的四个正则分支 |
| 指纹 `origin|link` + 5 分钟 TTL | 同一链接不重复下载 |
| `DATA_DIR / "sessions.json"` | 会话追问持久化，上限 100 |

## Jarvis 里换成什么

| 原实现 | 这里 | 差异 |
|---|---|---|
| `aiohttp` | `urllib.request`（下载 / 视觉 API / multipart） | 零第三方依赖 |
| `resp.content.iter_chunked(65536)` + 累计字节 | `read(max_bytes + 1)` 一次读，超限即弃 | 行为等价，**失败更早**（不会先下 199 MB 再报超 200 MB） |
| `asyncio.Lock` 串行 | 不需要（工具调用天然逐条） | —— |
| `subprocess.run(["ffmpeg"...])` | **原命令照抄**（`subprocess.run` 是标准库） | ffmpeg 是外部二进制，缺了要**明确报** |
| `event.set_extra` + `on_llm_request` 读 extra | 插件内 `_pending` 字典 + `on_llm_request` 消费即清 | 会话键来自 `ident` |
| `sessions.json`（`DATA_DIR`） | `state_dir/sessions.json`（`_shared/plugin_config.state_dir`） | 落盘，100 条上限 |
| `@filter.llm_tool video_vision` | `@tool video_vision` | 参数语义相同 |
| 私聊自动监听 | **不做** | 见下 |

### 抖音下载链路：一字未改的地方

- `extract_video_id()` 的五条正则（`iesdouyin/share/...`、`www|m.douyin.com/video`、
  `aweme_id=`、`aweme/`、裸 18–20 位数字）；
- `_find_item_list()` 的递归找法（`loaderData` 下的 page key 各家不同，只能递归）；
- `video_url_from_item()` 的 `playwm → play` 替换与 `video_id=` 兜底；
- ttwid 注册的请求体（`region/aid/needFid/service/union/fid`）与 iOS UA；
- `probe_play_url()` 的四个清晰度（`1080p/720p/540p/360p`）+ `Range: bytes=0-1`
  探 `Content-Range` 取最大体积；
- `share` 页两个候选（`iesdouyin` → `www.douyin.com`）；
- `ffmpeg` 抽帧/抽音频的完整命令行（`-ss duration*(i+0.5)/n`、`scale=<px>:-1`、
  `-ar 16000 -ac 1 -c:a pcm_s16le`）。

**改变了的**：cookie 管理。原文靠 `aiohttp` 的 cookie jar 自动带 `ttwid`；这里用
`self.cookies` 手动存，每次请求拼 `Cookie:` 头。ttwid 注册失败**不抛** ——
原文注释写明「游客态有时不需要 ttwid」，所以降级继续。

### 视觉调用：OpenAI 兼容

```
POST {api_base}/chat/completions
Authorization: Bearer {newapi_api_key}
{
  "model": "{vlm_model}",
  "messages": [{"role": "user", "content": [
      {"type": "text",        "text": "<视觉提示词>"},
      {"type": "input_audio", "input_audio": {"data": "<base64 wav>", "format": "wav"}},
      {"type": "image_url",   "image_url":   {"url": "data:image/jpeg;base64,<...>"}},
      ...
  ]}]
}
```

顺序与原文一致：**text → audio → images**。音频轨只在模型支持时有用，失败就
只走画面（原文注释也承认这点）。

### workflow 回退：手搓 multipart

原文用 `aiohttp.FormData`；标准库没有构造器，所以 `build_multipart()` 手拼。
字段顺序按插入序，与原文的 `form.add_field` 一致。

## 平台与运行环境缺口（partial 的三条）

### 1. 私聊自动解析做不到

原插件靠 `@filter.event_message_type(ALL)` 拿到 `event.message_str` 与
`is_private_chat()`。Jarvis 的 `on_turn_begin` 只有 `user_text` + `ident`：

- `ident` **没有「是否私聊」**——协议文档明确写 `group_id` 缺席 ≠ 私聊；
- 拿不到消息链里的文件段（用户直接发的视频文件）。

所以「私聊发链接自动解析」这条入口不存在。`video_vision` 工具仍然可以主动调用，
`on_llm_request` 的摘要注入通道也在（`_pending` → 改 `messages`），只是**没有东西
去填 `_pending`**。`video_vision_status` 的 `capability_gap.private_auto_parse`
会如实返回 `false` 并写明原因。

### 2. ffmpeg / ffprobe 是外部二进制

宿主是「零第三方依赖的 **Python**」，但 ffmpeg 不是 Python 包。没装时：

- `direct` 模式报 `VideoError(kind="ffmpeg_missing")`，消息里带
  `shutil.which` 的实际结果；
- 如果配了 `workflow_base_url`，回退过去（原逻辑不变）；
- 两个都没有时，错误里会**同时**说清「ffmpeg 缺」与「workflow 没配」。

`video_vision_status` 的 `ffmpeg` 字段直接给出探测结果。

### 3. 视觉模型要有

**宿主不提供模型**（`chat_provider` 的语义是「我当模型」，不是「我调模型」）。
所以必须由部署方在配置里给 `api_base` + `newapi_api_key` + `vlm_model`。
没配时工具返回 `{"ok": false, "error_kind": "vision_not_configured", ...}`，
消息里写明「本插件不内置模型」，**绝不假装看过视频返回空总结**。

## 两条失败路径如何合并报错

`direct` 失败后会回退 workflow。两条都失败时，把**更可诊断**的那条放前面：

- 若 workflow 只是「没配」（`workflow_not_configured`），报 `direct` 的真实原因
  （比如 `ffmpeg_missing` / `vision_not_configured`）——否则用户会跑去配 workflow，
  而真正的问题在 ffmpeg；
- 否则报 workflow 的错误，并把 direct 的原因附在括号里。

这条容易写反。第一版就是反的，测试直接抓到（见「踩坑 3」）。

## 工具清单（4 个）

| 工具 | 参数 | 说明 |
|---|---|---|
| `video_vision` | `source`*, `question`, `session_key` | 看视频 / 追问 |
| `video_vision_download` | `source`*, `max_mb` | 只下载，**不删文件**（明确写在返回里） |
| `video_vision_summarize_file` | `path`*, `save_to_session`, `session_key` | 总结本机已存在的视频 |
| `video_vision_status` | — | 端点是否配好 / ffmpeg / 上限 / 缺口 |

`source` 接受：抖音链接、分享文本、纯视频 ID、本机视频文件绝对路径。

失败统一 `error_kind`：`bad_link` / `bad_source` / `empty_source` /
`http_error` / `transport_error` / `blocked` / `parse_error` / `no_stream` /
`too_large` / `empty_download` / `ffmpeg_missing` / `vision_not_configured` /
`workflow_not_configured` / `workflow_error` / `vision_error` /
`bad_vision_response` / `empty_vision_response` / `file_not_found` /
`no_previous_summary` / `extract_failed`。

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 默认 | 说明 |
|---|---|---|
| `workflow_base_url` | `""` | 回退服务；空 = 不回退 |
| `api_base` | `""` | 视觉端点（含 `/v1`） |
| `newapi_api_key` | `""` | |
| `vlm_model` | `""` | |
| `max_frames` | `6` | 夹 1–6（原文：再多模型会返回空） |
| `frame_max_px` | `640` | |
| `max_video_mb` | `200` | |
| `max_audio_sec` | `120` | 0 = 不喂音频 |
| `timeout` | `360` | |
| `output_limit` | `4000` | 0 = 不截 |
| `direct_mode` | `true` | |
| `summary_detail` | `brief` | `brief` / `detailed`，透传 workflow |
| `user_agent` | `""` | 空 = 内置 iOS UA |
| `log_enabled` | `false` | |

原文的 `asr_api_base` / `asr_api_key` / `asr_model` **已删** —— 原实现里这三项只
写到表单里传给 workflow 服务，本插件不做转写，留着会让运维以为配了就有效。

## 缺什么（partial 的具体内容）

1. **私聊自动解析** —— 无 `is_private_chat`，无消息链（需宿主扩 payload 或加平台动作）；
2. **ffmpeg 依赖** —— 不是 Python 包；缺了明确报错，不静默降级成「空总结」；
3. **视觉模型 / workflow 服务** —— 部署方必须提供其一，插件不内置模型。

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.video_vision.test_main -v
```

85 条，**不发任何外部请求、不依赖 ffmpeg 真的存在**：

- 纯函数：五条 ID 正则、`find_douyin_link` 两分支、`_ROUTER_DATA` 深浅递归、
  `playwm→play`、token 兜底、multipart 结构（含字段顺序与结尾 boundary）、
  视觉请求体（text→audio→images 顺序）、响应解析的四种失败；
- 下载器：注入假 opener 走完**短链 → ttwid → share 页 → 直链探测 → 下载**全链路，
  并覆盖超限（不留半截文件）、空视频、share 页 403 全候选失败、第二候选兜底、
  短链重定向、ttwid 失败可容忍、探测失败退回 share 直链、cookie 透传；
- ffmpeg 层：注入假 `runner`，验 `ffprobe`/`ffmpeg` 的**完整命令行**（含 `-ss`
  的三次取值 `5.0/15.0/25.0`、`scale=640:-1`、`-ar 16000 -ac 1`），
  以及小文件跳过、单帧失败跳过、时长读不到退回 `i*5`；
- 插件：`summarize()` 的 direct 成功 / 视觉没配 / ffmpeg 缺失 / direct 失败回退 /
  两条都失败 / workflow 没配 / workflow 非 0 码 / workflow 非 JSON；
  `look()` 的每条分支；会话持久化（**新实例从磁盘读回**）、4000 字截断、100 条上限、
  坏 json 容错；`on_llm_request` 注入与「只注入一次」；
- 工具 4 个 + 配置夹紧 + 清单。

## 踩过的坑

1. **`piece.split("=", 1)` 返回 2 元组，不能解包成 3 个。** 第一版写
   `name, _, value = piece.split("=", 1)`，遇到没有 `=` 的片段（`Path`、`Domain`
   这类）直接 `ValueError`。改成 `partition("=")`。
2. **假 opener 不该抛 `AssertionError`。** 第一版对未配路由的 URL 抛
   `AssertionError`，于是「share 页 403 → 试第二个候选」这条测试根本走不到
   （异常在第一个候选就炸了）。改成返回 `404` —— 与真实 urllib 一致。
3. **两个错误合并时报错了对象。** 第一版无条件报 workflow 的错误，于是
   「ffmpeg 没装 + workflow 没配」返回 `workflow_not_configured`，把用户引向
   错误的方向。改成：workflow 只是「没配」时，报 direct 的真实原因。
4. **构造后才设 `state_dir_override`，会话读不到。** `__init__` 里已经
   `_load_sessions()` 过了，测试再改目录不会重读。`make_plugin()` 里补一次
   `_sessions = instance._load_sessions()`。
5. **`mock.patch.object(plugin_main, "workflow_base_url", "")`** 打的是模块属性，
   而 `workflow_base` 是**实例属性** —— 报 `AttributeError`。直接改实例。

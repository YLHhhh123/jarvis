# 微信 iLink 适配器插件（实验性，仅私聊）

Jarvis 适配器框架的**内置插件**：把微信 iLink（ClawBot）消息接进来，把回复发回去。

```
微信（手机端）
 ↕
腾讯 iLink Bot API         HTTPS + JSON，长轮询
 ↕
本插件                     长轮询 getupdates / POST sendmessage
 ↕  IncomingMessage / OutgoingMessage
Jarvis 框架                 Router / Session / Brain / 分段
```

> **本插件只支持私聊。** iLink 协议层面不支持群聊，这不是「还没实现」。
> 详见下面「已知限制 1」。

---

## ⚠️ 风险（先读这一节）

### 1. 你绑定的是一个**真实的微信号**，异常后果落在号上

iLink 的绑定对象是「微信 ClawBot」——**腾讯账号体系里的一个真实微信号**，
不是你自己的服务器资源。一旦被判定异常（高频、非官方客户端特征、内容违规），
后果落在**这个号**上：轻则解绑，重则限制登录。源码里没有任何「客户端检测对抗」
代码，反过来也说明服务端有充分能力识别（`base_info.channel_version`、
`bot_agent`、调用时序都是特征）。

**不要用主力号。** 用一个专门的号，并接受它随时可能被解绑。

### 2. token 没有续期机制，过期只能重新扫码

协议里**没有 refresh 接口**。服务端用 `ret`/`errcode = -14` 表示 token 失效，
之后无论怎么重试都不会成功，只能人工重新扫码。

本插件的处理：收到 -14 时打一条 ERROR（明确写「需要重新扫码」）并暂停 10 分钟
再试。**没有人看着的部署等于掉线后永远掉线**，所以要么接告警，要么接受
「每天看一眼日志」。

### 3. 版本号会滚动，服务端有门禁

官方文档明确写：`channel_version` 会被解析、比较、记录到后台。
无法识别 / 空串 / 高于最大支持版本 → 后台记成 `0.0.0`；低于最小支持版本 →
保留三段数字但按不支持处理。这一代插件是 `3.x.x`。

本插件在 `base_info.channel_version` 里填 `3.0.1`（合法三段式）。
这是**与 AstrBot 的一处有意差异**（AstrBot 填 `"astrbot"`，是非法三段式，
会被记成 `0.0.0`）。将来腾讯收窄版本窗口时需要跟着改——这是唯一会
「突然全挂」的点。

### 4. 无 rate limit 文档

服务端的发送频控阈值未知。本插件不做主动限速（框架的 `max_concurrency`
已经是第一层），但**别把它当群发工具**。

---

## 文件

| 文件 | 职责 |
|---|---|
| `plugin.toml` | 插件清单：name / version / entry / config_schema |
| `__init__.py` | 包说明。**不导出 adapter**，保证 `convert`/`crypto` 能被单独 import |
| `adapter.py` | `ILinkAdapter`：登录编排、长轮询、`send()`、状态持久化 |
| `api.py` | `ILinkAPI`：HTTP 客户端（鉴权头 / getupdates / sendmessage / CDN） |
| `login.py` | 扫码登录：取二维码、轮询状态、`base_url` 覆盖、状态文件读写 |
| `crypto.py` | AES-128-ECB + PKCS#7（媒体加解密、密钥编码） |
| `convert.py` | iLink 消息 → `IncomingMessage`（本插件唯一独有的语义） |
| `requirements.txt` | 额外依赖（**没有**：框架已有的 aiohttp + cryptography 就够了） |

## 依赖

```bash
pip install -r jarvis_adapter/builtin/ilink/requirements.txt
```

没有新增包。用 `cryptography`（框架已依赖）而不是 AstrBot 用的
`pycryptodome`——理由写在 `crypto.py` 与 `requirements.txt` 的注释里，
核心是「不增加安装面」+「ECB/PKCS#7 两个库结果完全一致，有固定向量钉住」。

可选：`pip install qrcode` —— 装了才能在终端直接画 ASCII 二维码。

---

## 配置

```toml
[adapters.ilink]
enabled = true

# 登录方式：qrcode（首次扫码）/ token（已登录过，直接填 bot_token）
login_mode = "qrcode"

# token 模式才需要。qrcode 模式留空，登录成功后自动写进 state_file
bot_token = ""

# ★ 登录成功时服务端会下发 baseurl，它会覆盖这里的值（见「登录流程」第 5 步）
base_url = "https://ilinkai.weixin.qq.com"
cdn_base_url = ""          # 留空用官方默认 novac2c.cdn.weixin.qq.com/c2c

# 二维码呈现：terminal = 终端画图 / file = 写 json（含渲染链接）
qrcode_output = "terminal"
qrcode_file = "ilink-qrcode.json"

# 状态持久化：token + base_url + bot_id + 游标 + context_token 全在这一个文件
state_file = "ilink-state.json"
state_dir = ""             # 留空用进程 CWD

poll_timeout = 35          # 长轮询单次等待（秒）
request_timeout = 20       # 普通 HTTP 超时（秒）
max_text_chars = 2000      # 单条文本上限（协议侧 4000，服务端硬限制未知）
command_prefix = "/"
```

`state_file` 里有 bot token，**等于账号的钥匙**。写入时权限收到 `0600`，
但如果你把它放在共享目录里，自己再加一层保护。

---

## 登录流程（用户视角：怎么扫码）

### 第一次：扫码

1. 配好 `[adapters.ilink]`（`enabled = true`，`login_mode = "qrcode"`，
   `bot_token` 留空），启动 Jarvis。
2. 日志里会出现二维码。两种形态，取决于 `qrcode_output`：
   - `terminal`（默认）：终端里直接画 ASCII 二维码。**用手机微信扫屏幕。**
     没装 `qrcode` 库时会改成打印 `qrcode_img_content`（一个 URL）和一个
     `api.qrserver.com` 渲染链接，把链接粘到浏览器也能扫。
   - `file`：写一份 `qrcode_file`（默认 `ilink-qrcode.json`），里面是
     `qrcode_img_content` + `qr_image_url`。适合「服务器没终端」的场景。
3. 手机微信扫码。扫码后手机可能要求输入一个**数字 PIN**：
   - 本插件会在终端提示输入（`input()`）；
   - **没有可交互终端时**（systemd 服务）会失败并抛
     `服务端要求 PIN 验证码，但当前进程没有可交互终端`。
     这种情况请先在有终端的环境完成首次登录，或直接配置 `bot_token`。
4. 手机确认后，日志出现 `iLink 登录成功：bot=... user=... base_url=...`。
5. **`base_url` 被服务端下发的值覆盖。** 状态文件里存的是**服务端**给的那个，
   不是配置里的默认值——账号可能被调度到不同集群，用错地址的现象是
   「能登录、但 `getupdates` 一直空返回」。
6. 游标（`get_updates_buf`）与 `context_token` 开始写入状态文件。
7. 之后重启**不需要再扫**：状态文件里有 token，`start()` 直接复用。

二维码 5 分钟过期，本插件会自动重取（最多 3 次），超过就放弃并报错。

### 之后：直接用 token

```toml
[adapters.ilink]
login_mode = "token"
bot_token = "<上次扫码拿到的 token>"
base_url = "https://<登录时下发的 baseurl>"   # 留空则用状态文件里的值
```

状态文件还在时，连 `bot_token` 都不用填——`login_mode = "qrcode"`
发现已有 token 会直接复用，不会打扰你扫码。

### token 失效了怎么办

日志里出现 `iLink token 失效（-14）` 时：

```bash
# 方案 A：删掉状态文件，改回扫码
rm ilink-state.json
# 然后把 login_mode 改回 "qrcode"，重启

# 方案 B：清掉 bot_token（如果你在配置里填了）
# 把 [adapters.ilink] 的 bot_token 置空，login_mode = "qrcode"，重启
```

重启后按「第一次：扫码」走一遍。

---

## 分层：插件做了什么、没做什么

**做了**：

- 扫码登录（含 PIN、过期重取、`scaned_but_redirect` 换 host、`base_url` 覆盖）
- 长轮询 `getupdates`，游标持久化（原子写），服务端下发的
  `longpolling_timeout_ms` 动态适配
- `item_list` → 纯文本（文本 / 图片 / 语音转写 / 文件 / 视频 / 工具调用）
- 三个布尔标记：`is_group`（恒 False）/ `mentions_me`（恒 False）/
  `is_command`（前缀判断，私聊不剥前缀）
- `context_token` 按对方 id 缓存 + 落盘，回复时原样带回
- `OutgoingMessage` → `sendmessage`，超长文本按 2000 字符兜底再切
- `notifystart` / `notifystop` 心跳（失败只 warn）
- 去重（同一 `message_id` 重推只处理一次）
- media 上传/下载能力（`api.upload_and_build_item` / `download_and_decrypt`）

**没做**（框架的事）：

- 要不要回（Router）
- session_id（框架统一 `ilink:private:<user_id>`）
- 调 Jarvis、长回复分段、发送重试

---

## 已知限制

### 1. 不支持群聊（协议硬限制，不是没实现）

三条独立证据：

- 官方 Node 客户端 `chatTypes: ["direct"]`、`groupPolicy: "disabled"`；
- `group_id` 在 1 万多个文件的仓库里**只出现在类型定义中一处，零处读取**；
- 官方协议文档自己写：「`group_id` 等字段只表示类型定义包含该字段，
  不保证插件支持对应功能」。

所以 `is_group` 恒 `False`。即使报文真带了 `group_id`，`convert.py` 也
**故意忽略**它——按一个语义未知的字段拼会话 id，猜错就是记忆串台。
`send()` 收到 `is_group=True` 会**明确报错**，而不是「当私聊发出去」。

### 2. 只有文本能发（框架契约所限）

`OutgoingMessage` 只有 `text` 字段。所以 `send()` 只发文本。

**媒体上传能力是完整实现并测试过的**（`api.upload_and_build_item`：
`getuploadurl` → AES 加密 POST 到 CDN → 读 `x-encrypted-param` → 组装
`image_item`/`video_item`/`file_item`），只是框架的消息契约还没有表达
「发一张图」的方式。等契约支持，接上即可。

### 3. 收媒体只做「下载解密」，不做「转成模型能看的东西」

入站图片/语音/文件/视频都会**下载并解密**（`api.download_and_decrypt`），
但 `IncomingMessage` 只有 `text`，所以正文里是 `[图片]` / `[语音]` 这样的
占位符；解密后的字节留在 `raw` 里由插件自用。

语音额外一层：iLink 的语音是 **SILK** 格式，要转成 wav 才能被多数模型读。
AstrBot 靠 `MediaResolver` + silk 解码器，本插件没有引入这条依赖链，
所以语音只取微信自己的**转写文本**（`voice_item.text`）——有转写就用，
没有就 `[语音]`。这一层比「下载一个解码器再转」稳。

### 4. 没有昵称

协议只给 `xxx@im.wechat` 这种 id，没有昵称字段，也没有通讯录 API
（研究文档 §5.5：无好友/通讯录 API）。所以 `user_name` 恒空，
框架的 `display_name` 回落到 `user_id`。

### 5. `binded_redirect` = 已经绑过了

同一个 Bot 绑定第二个客户端时，服务端回 `binded_redirect` 而不是签发新凭证。
这时只能用小程序的解绑功能，或继续用已有 token。本插件把它翻成
`ILinkAuthError` 并说明原因。

### 6. 二维码 PIN 需要可交互终端

`need_verifycode` 时要用 `input()` 读数字。systemd 服务里没有 TTY，
会抛 `ILinkAuthError` 并提示「先在有终端的环境完成首次登录」。
这是有意的：静默重试一个需要人输入的状态，只会变成一个永远转圈的死循环。

### 7. `iLink-App-Id` / `iLink-App-ClientVersion` 默认不发

官方 Node 客户端会带（`bot` + 版本号编码），AstrBot **不带**且生产可用。
本插件跟 AstrBot：默认不发，配置里显式填了才加。理由：服务端对
`channel_version` 有版本门禁，随手填一个版本号容易把自己送进「不支持」桶。
唯一例外是二维码状态轮询，那里固定带 `iLink-App-ClientVersion: 1`
（AstrBot 实测有效的做法）。

---

## 从 AstrBot 参考实现确认的关键细节

AstrBot 服务器上跑的 `weixin_oc` 实现（2,356 行）是本插件的参照物。
逐条核对后的结论：

| 项 | AstrBot 的实际做法 | 本插件 |
|---|---|---|
| 允许平台 | `chatTypes: ["direct"]`、`groupPolicy: "disabled"` | 同（`send` 拒绝 `is_group`） |
| base URL | `DEFAULT_WEIXIN_OC_BASE_URL = "https://ilinkai.weixin.qq.com"` | 同 |
| CDN | `https://novac2c.cdn.weixin.qq.com/c2c` | 同 |
| 取二维码 | `request_json("GET", "ilink/bot/get_bot_qrcode", params={"bot_type": "3"})` | POST 优先（能带 `local_token_list`），404/405 回退 GET |
| 轮询状态 | `GET ilink/bot/get_qrcode_status?qrcode=` + 额外头 `iLink-App-ClientVersion: 1` | 同（头名与值都一样） |
| **base_url 覆盖** | `self.base_url = login_session.base_url.rstrip("/")`，随后 `_save_account_state()` | 同（`LoginState.effective_base_url` + 写盘） |
| 鉴权头 | `Content-Type` / `AuthorizationType: ilink_bot_token` / `X-WECHAT-UIN` / `Authorization: Bearer` | 同 |
| `X-WECHAT-UIN` | `base64(str(random.getrandbits(32)))`，每请求重新生成 | 同 |
| `base_info` | `{"channel_version": "astrbot", "bot_agent": ...}` | `{"channel_version": "3.0.1", "bot_agent": "Jarvis/0.1.0"}` ← **有意差异** |
| 收消息 | `POST ilink/bot/getupdates {base_info, get_updates_buf}` | 同 |
| 发消息 | `{base_info, msg:{from_user_id:"",to_user_id,client_id:uuid4().hex,message_type:2,message_state:2,context_token,item_list}}` | 同（`client_id` 用 `Jarvis:<ms>-<8hex>`） |
| `item_list` 元素数 | **恰好 1 个**（"Each item is sent as its own request"） | 同 |
| `context_token` | 按 `from_user_id` 缓存 + 落盘，缺少时只 warn 不阻断 | 同 |
| AES | `AES.new(key, AES.MODE_ECB)` + 自写 `pkcs7_pad/unpad` | 同算法，用 `cryptography` |
| 密文大小 | `size + (16 - size % 16 or 16)` | `crypto.padded_size`，逐字同 |
| 密钥编码（发） | `base64.b64encode(aes_key_hex.encode())` = `base64(32 hex chars)` | `crypto.encode_key_for_wire`，唯一出口 |
| 密钥编码（收） | 两种都认：`base64(16 raw)` 与 `base64(32 hex)` | `crypto.decode_media_aes_key`，同 |
| 入站图片 aeskey | `base64.b64encode(bytes.fromhex(image_item.aeskey))` | `crypto.normalize_image_aeskey`，同 |
| 上传成功判定 | HTTP 200 **且** `x-encrypted-param` 非空 | 同 |
| `-14` | `SESSION_TIMEOUT_ERRCODE`，暂停 1 小时 | 暂停 10 分钟（理由见下） |
| 重试 | 2 秒；连续 3 次失败后 30 秒 | 同（`RETRY_DELAY_SECONDS` / `BACKOFF_DELAY_SECONDS`） |
| 游标 | 只有非空才更新；存 `<account>.sync.json` | 同（存在同一个 `state_file` 里） |

### 我们简化了什么（以及为什么）

1. **没有 `typing`（输入状态）**：AstrBot 有 `getconfig` + `sendtyping` +
   每 5 秒的 keepalive 任务 + 24h ticket 缓存。这是「体验优化」，对协议
   正确性零影响，但会多一整套后台任务与生命周期管理。第一版不做。

2. **没有引用回复的本地缓存**：AstrBot 用 `deque(100)` + 60 秒匹配窗口
   把 `ref_msg` 还原成可回显的引用。我们只把被引用消息的 id 读进
   `reply_to_id`（协议本身不支持主动构造引用：`ref_msg` 只能被动接收）。

3. **没有多账号**：AstrBot 支持 `accounts.<id>` 多份凭证。本插件一个进程
   一个号——多号就是多开一个 Jarvis 实例（或等插件框架支持按配置分实例）。

4. **没有实名绑定（他人 Bot）**：那条路径要调
   `weixin110.qq.com/security/acct/botrealnameverifycgi`，还要微信支付实名，
   属于「给别人绑 Bot」的场景。个人用只需要本人绑定。

5. **`-14` 的暂停从 1 小时缩到 10 分钟**：1 小时是 AstrBot 的选择，
   代价是「运维刚重扫完码也要等一小时」。10 分钟够避免刷日志，
   又让重扫之后能较快恢复。没有 refresh 接口，这段时间里怎么试都不会成功。

6. **状态合并写而不是整份覆盖**：AstrBot 存 `accounts/<id>.json` +
   `<id>.sync.json` + `<id>.context-tokens.json` 三份，各自带 revision 与
   提交逻辑（它的配置层有并发保护）。我们只有一个进程、一个文件：
   `read → merge → atomic write`。更简单，代价是每次写多一次小文件读。

### 与 AstrBot 的算法差异（只有一处）

`pkcs7_unpad` 在 AstrBot 里是**宽进**的：填充非法时原样返回数据。我们改成
**抛 `PaddingError`**。理由：填充坏说明密钥错或密文被截断，继续把脏字节
当明文交下去，现象是「图片是花的」，比「解密失败」难查十倍。AstrBot 宽进
大概是为了兼容某些边界报文，我们没有历史包袱。

---

## 测试

```bash
cd adapters/core
.venv/bin/python -m pytest tests/test_ilink_plugin.py -v
```

**全程不连真微信**（会触发风控）。所有 HTTP 都走本地 `aiohttp` mock server，
所有报文都是自己造的固定向量。

**80 条**，按层分布（``crypto`` 16 / ``login`` 11 / ``api`` 14 / ``convert`` 15 /
``adapter`` 20 / 工具函数 4）。实测：``80 passed``；整套 669 条也全绿。

需求里点名的 20 条对应关系：

| # | 层 | 断言 |
|---|---|---|
| 1 | crypto | AES-128-ECB + PKCS#7 解密正确（固定向量，手算可得） |
| 2 | crypto | 填充非法 → `PaddingError` |
| 3 | crypto | 密钥长度错/类型错 → `KeyError_` |
| 4 | login | `get_qrcode` 解析（含缺字段报错） |
| 5 | login | poll `wait` → 继续等 |
| 6 | login | poll `confirmed` → 拿到 token / bot_id / user_id |
| 7 | login | poll `expired` 超过上限 → `ILinkAuthError` |
| 8 | login | **`base_url` 覆盖生效**（下发的 baseurl ≠ 默认值） |
| 9 | api | `getupdates` 解析（msgs / 游标 / 长轮询提示） |
| 10 | api | `sendmessage` 请求体带 `context_token` |
| 11 | api | 401 → `ILinkAuthError`；`-14` → `ILinkTokenStale` |
| 12 | api | 网络错误 → `ILinkNetworkError`（可重试） |
| 13 | convert | 文本消息 |
| 14 | convert | 图片消息 → `[图片]` |
| 15 | convert | 未知类型 → `[N]` 占位符 |
| 16 | convert | 缺字段不崩（返回 `None` 而不是抛） |
| 17 | adapter | `start` 后轮询起来（任务在跑） |
| 18 | adapter | 收到消息 → `emit`（且 `is_group=False`） |
| 19 | adapter | `send` 请求体带回 `context_token` |
| 20 | adapter | `stop` 幂等（连调两次不抛） |

额外补的（都是**真实会踩**的点）：

| 层 | 断言 |
|---|---|
| crypto | `padded_size` 整除时补满一整块（写错就差一个块，服务端拒） |
| crypto | 填充长度合法但内容不一致 → 也要抛（真正的完整性检查） |
| crypto | `encode_key_for_wire` 是 `base64(32 hex)` 而不是 `base64(16 raw)` |
| login | `scaned_but_redirect` 换 host 后仍能走到 confirmed |
| login | 状态文件不存在/坏 JSON/不是对象 → 都当「未登录」，不抛 |
| login | 状态文件权限是 `0600`（token 等于账号钥匙） |
| api | `X-WECHAT-UIN` 每请求重新生成（不是设备指纹，别缓存） |
| api | 完整媒体链路：`getuploadurl` → 加密 POST → `x-encrypted-param` → 字节能解密回原文件 |
| api | CDN 下载 + 解密（入站媒体路径） |
| api | `ret` 缺字段按 0 处理（官方文档：并非每个接口都有） |
| convert | 语音优先用微信转写文本；没有才 `[语音]` |
| convert | `ref_msg` → `reply_to_id` |
| convert | `group_id` 非空也**不**当群聊 |
| adapter | **真实 `start()` 路径的扫码登录**：两个 mock server 证明 base_url 覆盖后请求真的换了 host |
| adapter | 扫码登录**不清空**已有游标（否则掉线期间的消息全丢） |
| adapter | 空轮不烧 CPU（50ms 防自旋，服务端秒回空 msgs 时不会打出几千请求） |
| adapter | 同一 `message_id` 重推只处理一次 |
| adapter | 发送时 `-14` → `AdapterError` 且提示「需要重新扫码」 |

---

## 协议参考

- `A:\DSH\Jarvis\ILINK-RESEARCH.md` —— 独立可用性研究（端点 / 鉴权 / 风险）
- `A:\DSH\Jarvis\_research\ilink\protocol_zh_CN.md` —— 腾讯官方协议文档
- AstrBot 参考实现：`astrbot/core/platform/sources/weixin_oc/`（2,356 行）

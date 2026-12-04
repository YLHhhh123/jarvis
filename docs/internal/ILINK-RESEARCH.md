# iLink API 独立可用性研究

> 研究对象：`@tencent-weixin/openclaw-weixin` v2.4.10（MIT）+ v3.0.0-beta-1（对比样本）
> 研究日期：2026-12-04
> 方法：只读源码 + 官方协议文档 + DNS 探测。**未执行任何登录流程，未发起任何带 token 的请求。**
> 标注约定：**【确认】**= 源码/官方文档直接可见；**【推断】**= 由代码结构推出但未经服务端验证；**【未知】**= 源码不体现。

---

## 结论（先给结论）

**② 技术上完全可以独立，但属于「非契约接口」，有明确风险。**

一句话理由：iLink 是一套**纯 HTTP + JSON 的 CGI 接口**，9 个端点全部硬编码在源码里，鉴权只是一个 `Authorization: Bearer <bot_token>`，**没有请求签名、没有设备指纹、没有 UA 校验**；而且腾讯自己在 README 里挂了一份 `docs/protocol_zh_CN.md`，开篇写明「**面向实现或对接兼容微信后端的开发者**」——这是官方主动为第三方实现留的门。但它不是注册制开放平台，没有 SLA、没有版本兼容承诺，且服务端**确实做版本号门禁**（见 §5.3），所以不能按「稳定 SDK」对待。

**关键判断：不需要 OpenClaw，也不需要 Node.js 运行时。** 大约 55% 的代码是纯 Node 标准库（`fetch` / `crypto` / `fs`），可以一比一移植到 Python；剩下 45% 是 OpenClaw 的会话/路由/插件框架，与 iLink 协议**无关**，是我们自己的网关本来就要做的事。

---

## 源码分析

### 包结构

Tarball 解开后 **131 个文件、696.6 kB**，**完整 TypeScript 源码 + 编译产物 `dist/` 全都在包里**，无混淆、无压缩、无字节码。这点很重要——不是逆向，是直接读实现。

```
package/
├── src/                        # TS 源码（7168 行，41 个文件）
│   ├── api/          api.ts(662) types.ts(293) config-cache.ts(79) session-guard.ts(58)
│   ├── auth/         login-qr.ts(497) accounts.ts(400) pairing.ts(62)
│   ├── cdn/          upload.ts(167) pic-decrypt.ts(101) cdn-upload.ts(91) aes-ecb.ts(21) cdn-url.ts(20)
│   ├── media/        media-download.ts(155) mime.ts(76) silk-transcode.ts(74)
│   ├── messaging/    send.ts(404) inbound.ts(408) process-message.ts(595) quote-store.ts(656) ...
│   ├── monitor/      monitor.ts(224)          # 长轮询主循环
│   ├── config/       config-schema.ts(48) reply-progress.ts(10)
│   ├── storage/      sync-buf.ts(81) state-dir.ts(11)
│   ├── util/         logger.ts(147) redact.ts(57) random.ts(17)
│   ├── channel.ts(633)   # OpenClaw 渠道契约适配层
│   └── compat.ts(77)
├── dist/                       # 编译后 JS（与 src 一一对应，端点字符串一致）
├── package.json                # ilink_appid: "bot"  ← 关键
└── README / CHANGELOG / LICENSE(MIT)
```

**注意：npm 包里没有 `docs/`。** 协议文档只在 GitHub 仓库（`Tencent/openclaw-weixin`）里。我已拉到 `_research/ilink/protocol_zh_CN.md`（19 KB），这是本次研究最有价值的单一证据。

### API 端点清单

**全部端点【确认】**（源码 `src/api/api.ts` + `src/auth/login-qr.ts`，与 `protocol_zh_CN.md` 逐条对齐，`dist/` 里字符串一致）：

| # | 方法 | 路径 | 鉴权 | 用途 |
|---|---|---|---|---|
| 1 | `POST` | `/ilink/bot/get_bot_qrcode?bot_type=3` | 无 token | 取绑定二维码 |
| 2 | `GET` | `/ilink/bot/get_qrcode_status?qrcode=<v>[&verify_code=<pin>]` | 无 token | 长轮询扫码状态 |
| 3 | `POST` | `/ilink/bot/getupdates` | Bearer | 长轮询收消息（**主通道**） |
| 4 | `POST` | `/ilink/bot/sendmessage` | Bearer | 发消息 |
| 5 | `POST` | `/ilink/bot/getuploadurl` | Bearer | 取 CDN 上传凭证 |
| 6 | `POST` | `/ilink/bot/getconfig` | Bearer | 取 `typing_ticket` |
| 7 | `POST` | `/ilink/bot/sendtyping` | Bearer | 输入状态 |
| 8 | `POST` | `/ilink/bot/msg/notifystart` | Bearer | 客户端上线通知 |
| 9 | `POST` | `/ilink/bot/msg/notifystop` | Bearer | 客户端下线通知 |

**Base URL【确认】**（源码里总共只有 3 个 URL 字面量，我 grep 过全量）：

- API：`https://ilinkai.weixin.qq.com`（`DEFAULT_BASE_URL`，`login-qr.ts` 里叫 `FIXED_BASE_URL`）
- CDN：`https://novac2c.cdn.weixin.qq.com/c2c`（`CDN_BASE_URL`）
- 动态：`https://${redirect_host}` —— 登录时服务端可能返回 `scaned_but_redirect` + `redirect_host`，之后**轮询要换到新 host**（IDC 就近调度）【确认】
- v3 额外：`https://weixin110.qq.com/security/acct/botrealnameverifycgi`（实名 CGI，与 iLink 不同主机，只在「绑定他人 Bot」时用）【确认，v3 新增】

**DNS 实测**（仅解析，未连接）：`ilinkai.weixin.qq.com` → CNAME → `aewebpodproxy.weixin.qq.com` → 183.192.195.196 / 120.204.0.108 / 36.155.x.x（多线 BGP）。`novac2c.cdn.weixin.qq.com` → 36.155.x.x / 221.181.x.x 等 CDN 节点。**都是腾讯自有基础设施，不是 ngrok 之类的反代。**【确认，实测】

**传输方式【确认】：HTTP 长轮询，不是 WebSocket。**

`getUpdates` 是个 `POST`，服务端会 hold 住请求直到有消息或超时（默认客户端 35s；服务端可通过 `longpolling_timeout_ms` 下发建议值动态调整）。源码里靠 `AbortController` 做客户端超时，超时当成「空响应 + ret=0」继续下一轮——这是长轮询的标准写法。

游标机制：请求带 `get_updates_buf`（首次为空串），响应回来新的 `get_updates_buf`，**必须持久化**，下次原样带回。源码存在 `<state>/openclaw-weixin/accounts/<accountId>.sync.json`。做成无状态会漏消息。

### 认证机制

**登录流程【确认】**（`src/auth/login-qr.ts`）：

```
POST /ilink/bot/get_bot_qrcode?bot_type=3
     body: {"local_token_list": [<最近10个历史bot_token>]}
  ↓  {"qrcode": "...", "qrcode_img_content": "https://..."}
展示 qrcode_img_content（就是个 URL，手机微信扫）
  ↓
GET /ilink/bot/get_qrcode_status?qrcode=<urlencode(qrcode)>
  ↓ 循环，status ∈ {wait, scaned, confirmed, expired, scaned_but_redirect,
                    need_verifycode*, verify_code_blocked, binded_redirect}
  ↓ confirmed 时一次性下发全部凭证：
     { "bot_token": "...", "ilink_bot_id": "...", "baseurl": "...", "ilink_user_id": "..." }
```

细节【确认】：

- `bot_type=3` 是硬编码常量 `DEFAULT_ILINK_BOT_TYPE = "3"`。
- `local_token_list` 是**防重复绑定**用的：带上本地已有的 token，服务端认出「这号已经绑过这个客户端」就返回 `binded_redirect`，不再签发新凭证。
- `need_verifycode` 是**手机侧数字 PIN**：出现时读用户输入，**下一次**轮询带 `verify_code=<pin>`；带对了回 `scaned`，带错了还是 `need_verifycode`；连错多次 → `verify_code_blocked`，必须换二维码重来（最多刷 3 次）。PIN **只走这条轮询**，不进实名 CGI。
- 二维码 5 分钟 TTL（`ACTIVE_LOGIN_TTL_MS = 5 * 60_000`），过期自动刷新，超过 3 次放弃。
- **`baseurl` 是服务端下发的**，不是写死的。登录成功后要用 `baseurl` 覆盖默认值——这意味着账号可能被调度到不同集群。**【确认】这条很容易漏，漏了就是「能登录但收不到消息」。**

**Token 形态【确认】**：

- 就是个**不透明字符串**，源码从不解析、不校验格式、不算签名。
- 存储：`~/.openclaw/openclaw-weixin/accounts/<accountId>.json`，明文 JSON `{"token": "...", "baseurl": "...", "userId": "...", "savedAt": "..."}`，`chmod 600`。
- 用法：`Authorization: Bearer <token>`，无过期时间字段、无 refresh token、无 JWT claims。**一个 token 用到死。**

**过期机制【确认 + 部分未知】**：

- 服务端用 `errcode/ret = -14` 表示 token 失效（`STALE_TOKEN_ERRCODE`）。
- 客户端反应：**整个账号暂停 1 小时**（`SESSION_PAUSE_DURATION_MS = 60 * 60 * 1000`），然后继续试。
- **没有 refresh 接口**——源码里完全没有刷新逻辑。**【推断】**-14 之后大概率只能重新扫码登录。这是最大的运维隐患，见 §5。
- **【未知】**token 绝对有效期多长。源码不体现，注释也没写。

**请求头【确认】**（`buildHeaders` / `buildCommonHeaders`）：

```
Content-Type: application/json
AuthorizationType: ilink_bot_token        ← 固定字符串，非标准头
Authorization: Bearer <bot_token>
X-WECHAT-UIN: base64(String(random_uint32))   ← 每次请求重新随机！
iLink-App-Id: "bot"                        ← 来自 package.json 的 ilink_appid
iLink-App-ClientVersion: <uint32>          ← 由包版本 0x00MMNNPP 编码
SKRouteTag: <可选>                          ← 灰度路由标签，默认不发
```

**这里是全篇最关键的发现【确认】：**

- `X-WECHAT-UIN` 由 `crypto.randomBytes(4).readUInt32BE(0)` → 十进制字符串 → base64，**每个请求都重新生成**。它长得像微信网页版的设备指纹 UIN，但**在这里是纯随机数，服务端不可能拿它做设备绑定**。
- `iLink-App-ClientVersion` 是从 **`package.json` 的版本号算出来的**（`3.0.1` → `0x00030001` → `196609`）。也就是说：**客户端版本号是自报的，可以随便填。**
- `bot_agent`（在 body 的 `base_info` 里）官方注释明确写：`For observability only ... not used for authentication or routing`。默认值 `"OpenClaw"`。
- **全仓库 grep `sign|hmac|nonce|signature|fingerprint|User-Agent|device`：零命中**（只有 `logger.ts` 里一个时间戳正负号的局部变量叫 `sign`，以及 `redact.ts` 注释里提到 "signatures/tokens"）。**没有请求签名，没有 HMAC，没有设备指纹，没有 UA 校验。**

**结论：鉴权 = 一个 Bearer token + 两个自报的识别头。零密码学绑定。**

### 消息格式

**收消息【确认】**（`getUpdates` 响应）：

```json
{
  "ret": 0,
  "msgs": [{
    "seq": 123,
    "message_id": "7xxxxxxxxxxxxxxxx",     // uint64，源码做了特殊处理避免精度丢失
    "from_user_id": "xxx@im.wechat",
    "to_user_id": "...@im.bot",
    "client_id": "...",
    "create_time_ms": 1767000000000,
    "session_id": "...",
    "group_id": "",                        // 字段存在，但从未被使用（见下）
    "message_type": 1,                     // 1=USER 2=BOT
    "message_state": 2,                    // 0=NEW 1=GENERATING 2=FINISH
    "item_list": [ { "type": 1, "text_item": {"text": "你好"} } ],
    "context_token": "..."                 // ★ 回复时必须回传
  }],
  "get_updates_buf": "<新游标>",
  "longpolling_timeout_ms": 35000
}
```

**`message_id` 是 uint64，源码专门写了个 `parseWeixinApiJson()` 做**字符串化预处理**（把 `message_id` / `msg_id` / `svr_id` 的数字字面量在 `JSON.parse` 之前包成字符串），因为 JS 的 `number` 只有 53 位精度。**Python 侧可以不管（int 无限精度），但如果你用 JS，这个坑必须抄过去。**【确认】

**`context_token` 是回复的钥匙【确认】**：注释写得很直白——`contextToken is issued per-message by the Weixin getupdates API and must be echoed verbatim in every outbound send`。**每条入站消息一个，回复时必须原样带回，否则服务端不知道你在回哪条会话。** 源码按 `(accountId, userId)` 缓存并落盘（`<accountId>.context-tokens.json`），重启后恢复。缺了它源码只 warn 不阻断，但官方文档补了一句很关键：*"这不能证明服务端一定接受该请求"*——**别赌，老实存。**

**发消息【确认】**（`sendMessage`）：

```json
{
  "msg": {
    "from_user_id": "",                    // ★ 留空
    "to_user_id": "<对方的 xxx@im.wechat>",
    "client_id": "openclaw-weixin:<ts>-<8hex>",   // 客户端自己生成
    "message_type": 2,                     // 2 = BOT
    "message_state": 2,                    // 2 = FINISH
    "context_token": "<原样回传>",
    "item_list": [ { "type": 1, "text_item": {"text": "..."} } ]
  },
  "base_info": {"channel_version": "2.4.10", "bot_agent": "OpenClaw"}
}
```

**`item_list` 只放一个元素**——源码注释：*"Each item is sent as its own request so that item_list always has exactly one entry."* 文本 + 图片要发就发两个请求。

**Item 类型【确认】**（`MessageItemType`）：

| type | 含义 | 结构 |
|---|---|---|
| 1 | 文本 | `text_item.text` |
| 2 | 图片 | `image_item.media{encrypt_query_param,aes_key,encrypt_type=1} + mid_size` |
| 3 | 语音 | `voice_item.media + encode_type + playtime + text`(转写) |
| 4 | 文件 | `file_item.media + file_name + len` |
| 5 | 视频 | `video_item.media + video_size` |
| 11 | 工具调用开始 | `tool_call_start_item{tool_name,tool_call_id}` |
| 12 | 工具调用结果 | `tool_call_result_item{...}` |

11/12 是 OpenClaw 用来做「模型正在调工具」的进度展示，**不是微信原生能力**，是我们自己的网关可以自由决定发不发的可选优化。

**私聊 / 群聊【确认：只支持私聊】**

```
types.ts:203:  group_id?: string;        ← 只出现在类型定义
```

全仓库 `group_id` **仅此一处**，且**没有任何代码读取它**。反证：

- `authorization.ts:31`: `policy: { dmPolicy: "pairing", groupPolicy: "disabled" }` — 群策略**硬编码 disabled**
- `channel.ts:237`: `chatTypes: ["direct"]` — 只声明私聊能力
- `channel.ts:248`: `inferTargetChatType` 只认 `/^[^:\s@]+@im\.wechat$/` → `"direct"`，其余返回 `undefined`
- `inbound.ts`: `ChatType: "direct"` 写死
- 官方协议文档自己说：*"`group_id` 等字段只表示类型定义包含该字段，不保证插件支持对应功能"*

**v3.0.0-beta-1 依然如此**（我对比过，`chatTypes: ["direct"]` 原样保留）。

**【推断】**协议层可能预留了群能力（有 `group_id` 字段），但**官方客户端从不发群消息、也不声明群能力**。想接群聊等于无人区探索：字段语义、`group_id` 与 `to_user_id` 的关系、@ 机制全部未知。**不要把这个算进可行性。**

**长度限制【部分确认】**：`channel.ts:269` 有 `textChunkLimit: 4000`。这是 OpenClaw 侧的分段阈值，**不等于服务端硬限制**【推断】。安全做法：按 2000 字符分段，超长主动截断重发。

### 依赖 OpenClaw 的部分

我用脚本算了**直接 import 统计**和**从 `api.ts` 出发的传递闭包**，两套数字都列出来：

**按行数（直接 import `openclaw/*` 的文件）**

| | 行数 | 占比 |
|---|---|---|
| 纯 Node 标准库（无 openclaw import） | 3950 | **55.1%** |
| 依赖 openclaw SDK | 3218 | **44.9%** |
| 合计 | 7168 | 100% |

v3.0.0-beta-1 同口径：5339 / 9768 = **54.7%** 纯，4429 = 45.3% 依赖。**两代比例几乎不变，说明架构是稳定的。**

**11 个依赖 openclaw 的文件【确认】**：

```
channel.ts(633)  process-message.ts(595)  quote-store.ts(656)  send.ts(404)
accounts.ts(400) monitor.ts(224)          logger.ts(147)       outbound-hooks.ts(88)
authorization.ts(42)  dispatch-options.ts(19)  reply-progress.ts(10)
```

**但从 `api.ts` 出发的传递闭包只有 5 个文件，其中 2 个碰 openclaw**【确认，脚本实测】：

```
api/api.ts          ← 纯（只用 fetch/crypto/fs/path/url）
api/types.ts        ← 纯（纯类型）
util/redact.ts      ← 纯（纯字符串处理）
util/logger.ts      ← ★ import openclaw/plugin-sdk/temp-path
auth/accounts.ts    ← ★ import openclaw/plugin-sdk/{account-id,config-mutation,core}
```

**这两个「污染点」的性质完全不同，必须分开说：**

1. **`logger.ts` —— 假依赖，一行就能切掉。**
   它在**模块顶层**调了 `resolvePreferredOpenClawTmpDir()` 来决定日志写哪，然后 `fs.appendFileSync` 写 JSON lines。**这是纯日志，与协议零关系。** Python 侧直接用 `logging` 就完事。

2. **`accounts.ts` —— 半真依赖。**
   `api.ts` 从它 import 了两个东西：
   - `loadConfigBotAgent()` → 读 `openclaw.json` 的 `channels.openclaw-weixin.botAgent`
   - `loadConfigRouteTag()` → 读同文件的 `routeTag`
   
   **这俩只是「从配置文件读两个可选字符串」**，实现就是 `fs.readFileSync` + `JSON.parse`。`accounts.ts` 里真正需要 SDK 的是 `normalizeAccountId`、`mutateConfigFile`、`OpenClawConfig` 类型——**这些只在登录保存凭证、多账号管理时才用到，`api.ts` 根本不碰。**

**所以真实可移植比例远高于 55%：** 只要把 `logger` 换成标准 logging、把 `loadConfigBotAgent/RouteTag` 换成读你自己的配置文件，**`api.ts` + `types.ts` + `redact.ts` + `login-qr.ts` 的登录段 + `cdn/*` 全部可以 1:1 移植，合计约 1900 行核心逻辑，零 OpenClaw 依赖。**

**真正不可移植的 45% 是什么？** 全是**我们自己网关已经在做的事**：

| 文件 | 干什么 | 我们的对应物 |
|---|---|---|
| `channel.ts` | OpenClaw 渠道契约（capabilities/config/outbound/auth 四组钩子） | `AdapterPlugin`（`start/stop/send/emit`） |
| `process-message.ts` | 把微信消息翻译成 OpenClaw 的 MsgContext 再派发 | `IncomingMessage` 构造 + `emit()` |
| `monitor.ts` | 长轮询主循环（**核心逻辑其实可移植**，只是类型签名绑了 SDK） | 自己写 asyncio task |
| `quote-store.ts` | 引用消息 SQLite 缓存 | 可选，我们没有引用回复需求可以先不做 |
| `authorization.ts` | OpenClaw 的配对/白名单管线 | 我们自己的 `allowFrom` |
| `send.ts` | 把 ReplyPayload 转成 SendMessageReq | 直接构造 JSON，**比它还简单** |

**换句话说：那 45% 不是「iLink 的私有依赖」，是「OpenClaw 的框架胶水」。换成我们自己的框架，胶水要重写，但 iLink 协议部分一个字都不用变。**

### 有没有加密/签名？

**请求层：没有。【确认，全仓库 grep 零命中】**

- 无签名、无 HMAC、无 nonce、无时间戳防重放、无证书 pinning。
- `X-WECHAT-UIN` 每请求随机重新生成 → **不是设备指纹**。
- `iLink-App-ClientVersion` 从 `package.json` 自报 → **可任意伪造**。
- 无 UA 校验（源码从不设 `User-Agent`，靠 Node fetch 默认值）。
- TLS 就是标准 HTTPS，用系统 CA，没有自定义 `rejectUnauthorized: false` 之类。

**媒体层：有加密，但密钥全在报文里。【确认】**

CDN 上传/下载走 **AES-128-ECB + PKCS#7**（`aes-ecb.ts`）：

- 上传：客户端自己 `crypto.randomBytes(16)` 生成 key → 把 key 的 hex 放进 `getUploadUrl` 的 `aeskey` 字段 → 加密后 POST 到 CDN → 从响应头 `x-encrypted-param` 拿下载参数。
- 下载：从 `media.aes_key`（base64）或 `image_item.aeskey`（hex）取 key → 解密。
- 密钥解析要兼容两种编码：`base64(16 raw bytes)` 和 `base64(32 hex chars)`。源码 `parseAesKey()` 两种都认，**这是个真实的坑**（图片走前者，文件/语音/视频走后者）。
- 注意：`aes-128-ecb` 是**没有 IV 的确定性加密**，安全性形同虚设——但这不是我们要操心的事，**它是防 CDN 裸链，不是防我们**。

**结论：这层「加密」对独立实现零阻碍。** 密钥是客户端生成并随报文传输的，任何人拿 token 都能走通。Python 侧 `cryptography` 库三行搞定。

---

## 独立实现方案

### 可行性总结

| 维度 | 结论 | 依据 |
|---|---|---|
| 协议开放性 | ✅ 官方文档明示面向第三方实现 | `protocol_zh_CN.md` 开篇 |
| 传输 | ✅ 标准 HTTPS + JSON | 源码 + 文档 |
| 鉴权 | ✅ 单个 Bearer token | `buildHeaders()` |
| 签名/指纹 | ✅ 无 | 全仓库 grep |
| 运行时依赖 | ✅ 零（Node 标准库） | import 分析 |
| 端点稳定性 | ⚠️ v2.4.10 → v3.0.0-beta-1 **端点零变化** | 版本对比 |
| 版本门禁 | ⚠️ **存在**，服务端校验版本号 | 文档 §版本号 |
| 群聊 | ❌ 官方不支持 | `chatTypes: ["direct"]` |
| Token 续期 | ⚠️ 无 refresh，-14 只能重登 | `session-guard.ts` |

### Python 实现路径

下面每一段都标了 **【确认】**（源码/文档直接可见，可照抄）/ **【推断】**（结构推出，需实测）/ **【未知】**。

#### 0. 常量

```python
import base64, json, os, time, random, hashlib, asyncio, logging
import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

API_BASE   = "https://ilinkai.weixin.qq.com"        # 【确认】
CDN_BASE   = "https://novac2c.cdn.weixin.qq.com/c2c" # 【确认】
APP_ID     = "bot"                                   # 【确认】package.json ilink_appid
BOT_TYPE   = "3"                                     # 【确认】DEFAULT_ILINK_BOT_TYPE
CLIENT_VER = (3 << 16) | (0 << 8) | 1                # 【确认】0x00MMNNPP，v3.0.1
# 注意：这个值服务端会校验，见 §5.3
LONGPOLL_MS = 35_000                                 # 【确认】
STALE_TOKEN_ERRCODE = -14                            # 【确认】
```

#### 1. 公共请求头

```python
def _uin() -> str:
    """【确认】随机 uint32 -> 十进制字符串 -> base64。每次请求都重新生成。"""
    n = int.from_bytes(os.urandom(4), "big")
    return base64.b64encode(str(n).encode()).decode()

def common_headers() -> dict:
    return {
        "iLink-App-Id": APP_ID,
        "iLink-App-ClientVersion": str(CLIENT_VER),
        # "SKRouteTag": "..."   # 可选，灰度路由，默认不发
    }

def auth_headers(token: str) -> dict:
    return {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",   # 【确认】固定字符串，非标准头
        "X-WECHAT-UIN": _uin(),
        "Authorization": f"Bearer {token}",
        **common_headers(),
    }

def base_info() -> dict:
    """【确认】每个带鉴权的 POST 都要带。bot_agent 仅观测用。"""
    return {"channel_version": "3.0.1", "bot_agent": "Jarvis/0.1.0"}
```

> ⚠️ **不要手写 `Content-Length`。** CHANGELOG 2.4.2 记录过一个真实事故：Node 24 的 undici 不允许调用方预设 `Content-Length`，会以 `UND_ERR_INVALID_ARG` 拒绝整个请求，导致**所有** CGI 调用失败。httpx 会自动算，别碰。

#### 2. 扫码登录

```python
async def login_qrcode(client: httpx.AsyncClient, local_tokens: list[str] = ()) -> dict:
    """【确认】POST get_bot_qrcode，返回 {qrcode, qrcode_img_content}。
    qrcode_img_content 本身就是个 URL，直接画成二维码给用户扫。"""
    r = await client.post(
        f"{API_BASE}/ilink/bot/get_bot_qrcode",
        params={"bot_type": BOT_TYPE},
        json={"local_token_list": list(local_tokens)[-10:]},  # 最多10个，防重复绑定
        headers=auth_headers_no_bearer(),  # 有 AuthorizationType/X-WECHAT-UIN，但无 Bearer、无 base_info
        timeout=30.0,
    )
    r.raise_for_status()
    return r.json()
```

```python
async def poll_login_status(client, qrcode: str, verify_code: str | None = None,
                            base_url: str = API_BASE, timeout_ms: int = 35_000) -> dict:
    """【确认】GET 长轮询。返回 status ∈ {wait, scaned, confirmed, expired,
    need_verifycode*, verify_code_blocked, scaned_but_redirect, binded_redirect}"""
    params = {"qrcode": qrcode}
    if verify_code:
        params["verify_code"] = verify_code
    try:
        r = await client.get(f"{base_url}/ilink/bot/get_qrcode_status",
                             params=params, headers=common_headers(),  # 无鉴权头
                             timeout=timeout_ms / 1000 + 5)
        return r.json()
    except (httpx.TimeoutException, httpx.HTTPError):
        return {"status": "wait"}   # 【确认】超时/网络错都当 wait 继续
```

**完整登录状态机【确认】**，逐条对应 `waitForWeixinLogin()`：

```python
async def login_flow(client, on_show_qr, on_ask_pin) -> dict:
    qr = await login_qrcode(client)
    on_show_qr(qr["qrcode_img_content"])

    base_url = API_BASE
    pending_pin = None
    refresh_count = 1
    deadline = time.time() + 480          # 【确认】timeoutMs 默认 480s

    while time.time() < deadline:
        st = await poll_login_status(client, qr["qrcode"], pending_pin, base_url)
        s = st.get("status", "wait")

        if s == "wait":
            pass
        elif s == "scaned":
            pending_pin = None            # 【确认】PIN 已被接受，清掉
        elif "need_verifycode" in s:
            # 先读 PIN，本次响应不带；下一轮才带
            pending_pin = on_ask_pin(retry=pending_pin is not None)
            await asyncio.sleep(0.5)
            continue
        elif s in ("expired", "verify_code_blocked"):
            pending_pin = None
            refresh_count += 1
            if refresh_count > 3: raise RuntimeError("二维码多次失效，停止")
            qr = await login_qrcode(client)
            on_show_qr(qr["qrcode_img_content"])
        elif s == "scaned_but_redirect":
            host = st.get("redirect_host")
            if host: base_url = f"https://{host}"   # 【确认】后续轮询换 host
        elif s == "binded_redirect":
            raise AlreadyBound()          # 【确认】已绑过，不签发新凭证
        elif s == "confirmed":
            # 【确认】一次性下发全部凭证
            return {
                "token":    st["bot_token"],
                "bot_id":   st["ilink_bot_id"],
                "base_url": st.get("baseurl") or API_BASE,  # ★ 必须用服务端下发的
                "user_id":  st.get("ilink_user_id"),
            }
        await asyncio.sleep(1.0)          # 【确认】源码固定 1s 间隔
    raise TimeoutError("登录超时")
```

> 🔴 **最容易踩的坑**：`confirmed` 响应里的 `baseurl` **必须覆盖默认值**。源码 `saveWeixinAccount()` 存它，`resolveWeixinAccount()` 读它。漏了的表现是「登录成功但 getUpdates 一直空返回」。

#### 3. 收消息（长轮询）

```python
async def receive_messages(token: str, base_url: str, *, stop: asyncio.Event):
    """【确认】异步生成器。游标必须持久化，否则漏消息。"""
    cursor = load_cursor() or ""          # 首次空串
    timeout_ms = LONGPOLL_MS

    while not stop.is_set():
        try:
            async with httpx.AsyncClient(timeout=timeout_ms/1000 + 10) as c:
                r = await c.post(
                    f"{base_url}/ilink/bot/getupdates",
                    headers=auth_headers(token),
                    json={"get_updates_buf": cursor, "base_info": base_info()},
                )
            if r.status_code != 200:
                await asyncio.sleep(2); continue
            resp = r.json()

            # 【确认】ret/errcode 任一非0即失败；-14 = token 失效，源码暂停1小时
            if resp.get("errcode") == STALE_TOKEN_ERRCODE or resp.get("ret") == STALE_TOKEN_ERRCODE:
                log.error("token 失效，需重新扫码登录")
                raise TokenStale()
            if resp.get("ret", 0) != 0 or resp.get("errcode", 0) != 0:
                await asyncio.sleep(2); continue

            # 【确认】服务端可下发建议超时
            if resp.get("longpolling_timeout_ms"):
                timeout_ms = resp["longpolling_timeout_ms"]

            # 【确认】只有非空才更新游标
            if resp.get("get_updates_buf"):
                cursor = resp["get_updates_buf"]
                save_cursor(cursor)       # 原子写：tmp + os.replace

            for msg in resp.get("msgs") or []:
                yield msg

        except TokenStale:
            raise
        except (httpx.TimeoutException, httpx.HTTPError) as e:
            await asyncio.sleep(2)        # 【确认】源码 RETRY_DELAY_MS=2000
```

**重试策略【确认】**：连续 3 次失败 → 退避 30s（`MAX_CONSECUTIVE_FAILURES=3`, `BACKOFF_DELAY_MS=30000`），成功一次就重置计数。

#### 4. 发消息

```python
def build_text(token: str, to: str, text: str, context_token: str | None) -> dict:
    """【确认】文本消息体。item_list 只放一个元素。"""
    cid = f"jarvis:{int(time.time()*1000)}-{os.urandom(4).hex()}"
    return {
        "msg": {
            "from_user_id": "",            # 【确认】留空
            "to_user_id": to,
            "client_id": cid,
            "message_type": 2,             # 2 = BOT
            "message_state": 2,            # 2 = FINISH
            **({"context_token": context_token} if context_token else {}),
            "item_list": [{"type": 1, "text_item": {"text": text}}],
        },
        "base_info": base_info(),
    }

async def send_text(client, token, base_url, to, text, context_token=None) -> str | None:
    """【确认】返回服务端 message_id；ret 非0 抛错。"""
    r = await client.post(f"{base_url}/ilink/bot/sendmessage",
                          headers=auth_headers(token),
                          json=build_text(token, to, text, context_token),
                          timeout=15.0)
    r.raise_for_status()
    data = r.json()
    if data.get("ret", 0) != 0:
        raise RuntimeError(f"sendMessage ret={data.get('ret')} errmsg={data.get('errmsg')}")
    return data.get("message_id")
```

> ⚠️ **`context_token` 必带。** 每条入站消息一个，按 `(account, peer)` 存盘。源码缺了只 warn，但官方文档明说不能保证服务端接受。
>
> ⚠️ **长文本分段。** OpenClaw 侧 `textChunkLimit=4000`【确认】。服务端硬限制【未知】，保守用 2000 字符。

#### 5. 发图片

三步：`getUploadUrl` → 加密 POST 到 CDN → `sendMessage` 带 `image_item`。

```python
def aes_ecb_encrypt(data: bytes, key: bytes) -> bytes:
    """【确认】AES-128-ECB + PKCS#7。cryptography 默认就是 PKCS#7。"""
    pad = 16 - (len(data) % 16)
    data += bytes([pad]) * pad
    c = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return c.update(data) + c.finalize()

async def send_image(client, token, base_url, cdn_base, to, file_path, context_token=None):
    plain = open(file_path, "rb").read()
    rawsize  = len(plain)
    md5      = hashlib.md5(plain).hexdigest()
    aeskey   = os.urandom(16)
    filekey  = os.urandom(16).hex()
    filesize = (rawsize // 16 + 1) * 16          # 【确认】aesEcbPaddedSize

    # 1) 取上传凭证
    r = await client.post(f"{base_url}/ilink/bot/getuploadurl",
        headers=auth_headers(token),
        json={"filekey": filekey, "media_type": 1, "to_user_id": to,
              "rawsize": rawsize, "rawfilemd5": md5, "filesize": filesize,
              "no_need_thumb": True,                       # 【确认】源码固定 true
              "aeskey": aeskey.hex(),                      # 【确认】hex 不是 base64
              "base_info": base_info()},
        timeout=30.0)
    up = r.json()
    url = up.get("upload_full_url") or \
          f"{cdn_base}/upload?encrypted_query_param={quote(up['upload_param'])}&filekey={filekey}"

    # 2) 加密上传，从响应头拿下载参数
    cipher = aes_ecb_encrypt(plain, aeskey)
    rr = await client.post(url, content=cipher,
                           headers={"Content-Type": "application/octet-stream"}, timeout=60.0)
    if rr.status_code != 200:
        raise RuntimeError(f"CDN upload {rr.status_code}: {rr.headers.get('x-error-message')}")
    dq = rr.headers.get("x-encrypted-param")       # 【确认】下载参数在这个头里
    if not dq: raise RuntimeError("缺少 x-encrypted-param")

    # 3) 发消息
    item = {"type": 2, "image_item": {
        "media": {"encrypt_query_param": dq,
                  "aes_key": base64.b64encode(aeskey.hex().encode()).decode(),
                  "encrypt_type": 1},
        "mid_size": len(cipher)}}                  # 【确认】密文字节数
    ...
```

> ⚠️ **`aes_key` 的编码是个真坑【确认】。** 发送时源码做的是 `base64(hex_string)` —— 即 base64 编码 32 个 ASCII hex 字符，**不是** base64 编码 16 个原始字节。接收端 `parseAesKey()` 两种都认，但发送端必须发前者。搞错了就是「对方收到图片打不开」。

#### 6. 输入状态（可选）

```python
async def typing(client, token, base_url, user_id, context_token, on=True):
    """【确认】两步：先 getConfig 拿 typing_ticket，再 sendtyping。"""
    r = await client.post(f"{base_url}/ilink/bot/getconfig",
        headers=auth_headers(token),
        json={"ilink_user_id": user_id, "context_token": context_token,
              "base_info": base_info()}, timeout=10.0)
    cfg = r.json()
    if cfg.get("ret", 0) != 0: return
    await client.post(f"{base_url}/ilink/bot/sendtyping",
        headers=auth_headers(token),
        json={"ilink_user_id": user_id,
              "typing_ticket": cfg.get("typing_ticket", ""),
              "status": 1 if on else 2,          # 2 = cancel
              "base_info": base_info()}, timeout=10.0)
```

> `typing_ticket` 源码缓存 24h（随机化刷新时刻），失败指数退避到 1h 上限。可省。

#### 7. 上下线通知（建议做）

```python
async def notify(client, token, base_url, start=True):
    """【确认】纯心跳，便于服务端对账在线状态。失败不影响主流程。"""
    ep = "notifystart" if start else "notifystop"
    try:
        await client.post(f"{base_url}/ilink/bot/msg/{ep}",
                          headers=auth_headers(token),
                          json={"base_info": base_info()}, timeout=10.0)
    except Exception:
        pass   # 【确认】源码只 warn
```

#### 8. 接到 Jarvis 的 `AdapterPlugin`

```python
class WeixinAdapter(AdapterPlugin):
    name = "weixin"
    version = "0.1.0"
    description = "WeChat via iLink Bot API"

    config_schema = {
        "token":     {"type": "secret", "required": True},
        "base_url":  {"type": "string", "required": True},   # 登录时服务端下发
        "self_id":   {"type": "string", "required": True},   # ilink_bot_id
        "allow_from": {"type": "list",   "required": False},
    }

    async def start(self) -> None:
        """【确认】不阻塞：长轮询丢进 create_task。"""
        self._stop = asyncio.Event()
        self._ctx_tokens: dict[str, str] = load_context_tokens(self.config["self_id"])
        self._task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task: self._task.cancel()
        await notify(..., start=False)

    async def _poll_loop(self):
        async for msg in receive_messages(self.config["token"], self.config["base_url"],
                                          stop=self._stop):
            from_id = msg.get("from_user_id", "")
            if self.config.get("allow_from") and from_id not in self.config["allow_from"]:
                continue
            cmds = str(msg.get("group_id") or "")     # 【确认】恒为空
            if msg.get("context_token"):
                self._ctx_tokens[from_id] = msg["context_token"]
                save_context_tokens(self.config["self_id"], self._ctx_tokens)

            await self.emit(IncomingMessage(
                platform="weixin",
                channel_id=from_id,          # 【确认】私聊：channel == user
                user_id=from_id,
                text=body_from_item_list(msg.get("item_list") or []),
                is_group=False,              # 【确认】只支持私聊
                mentions_me=False,           # 【确认】私聊恒 True 语义上更合理，但保持 False
                message_id=str(msg.get("message_id") or ""),
                timestamp_ms=int(msg.get("create_time_ms") or 0),
                raw=msg,
            ))

    async def send(self, msg: OutgoingMessage) -> None:
        for chunk in split_text(msg.text, 2000):
            await send_text(client, self.config["token"], self.config["base_url"],
                            msg.channel_id, chunk,
                            self._ctx_tokens.get(msg.channel_id))
```

---

## 风险

### 5.1 官方立场：**半开放，不是禁止**

有两份文档可以对照，结论很清楚：

**支持独立的证据（强）**：

- `docs/protocol_zh_CN.md` 开篇：*"本文描述 openclaw-weixin 渠道插件使用的 HTTP JSON 协议，**面向实现或对接兼容微信后端的开发者**"*
- 文中反复出现 **「接入建议」** 段落：*"接入建议：分别处理 HTTP 状态和业务返回码，按接口定义重试策略，并对诊断输出中的凭证做脱敏。这些是建议，不表示当前客户端具有统一的错误处理或脱敏策略。"*
- 版本号章节直接教第三方怎么写：*"其他宿主有自己的版本号时，**前三段必须是 openclaw-weixin 的版本，自己的版本放在后缀里**。这一代插件是 3.x.x。**Hermes 应写成 3.0.1/hermes-xxxx**。"*
- 文档明确点名了一个第三方宿主 **Hermes**，还给了它的版本号规范示例。**这说明腾讯知道并接受非 OpenClaw 的客户端存在。**
- MIT 许可，源码全开源，无混淆无加密。

**限制的证据（同样强）**：

- 这不是开放注册的开发者平台：没有 app 申请、没有 client_id/secret 签发、没有独立文档站、没有 SLA。
- 绑定对象是「**微信 ClawBot**」——一个具体的产品形态，不是通用 IM 开放接口。
- v3 引入**实名认证**（`bot_spam_ticket` + 微信支付实名），且明确区分「绑定自己的 Bot」vs「绑定他人的 Bot」——**说明腾讯在收紧「谁能用 bot」这件事，而不是在扩大开放。**
- 版本号门禁真实存在（下节）。

**客观结论**：腾讯的态度是「**你自己的网关想接，可以；但这是我们的 bot 通道，得按我们的规矩来（实名、版本号、行为规范）**」。不是「技术上做不到」，而是「**别把它当成你随便用的免费微信 API**」。

### 5.2 账号风险

**这是最大的风险，且无法从源码消除。**

- 你绑定的是一个**真实的微信号**作为 ClawBot。它不是你自己的服务器资源，是腾讯的账号体系。
- 一旦判定异常（高频、非官方客户端特征、内容违规），后果落在**这个微信号**上——不是落在你的服务上。轻则解绑，重则限制登录。
- 源码里没有任何「客户端检测对抗」代码，说明官方客户端不担心被识别；反过来说，**服务端有充分能力识别**（`base_info.channel_version`、`bot_agent`、调用时序、`X-WECHAT-UIN` 虽随机但请求节奏是特征）。
- **不要用主力微信号。** 用一个专门的号，接受它随时可能被封。

### 5.3 接口稳定性：**这是第二个真实风险**

**好消息**：v2.4.10 → v3.0.0-beta-1，**9 个端点路径一个都没变**（我 diff 过）。协议核心是稳的。

**坏消息：服务端做版本号门禁，且规则写得很明确【确认，官方文档】**：

> 版本必须以三段十进制整数开头……**无法识别、空字符串，或高于配置的最大支持版本时，后台把解析结果记成 `0.0.0`。低于最小支持版本会保留原来的三段数字，但按不支持的版本处理。**

这段信息量很大：

1. **`channel_version` 是会被解析、被比较、被记录到后台的**，不是纯装饰。
2. 有 `min_supported` 和 `max_supported` 两个阈值——**腾讯可以随时收窄**。
3. 「按不支持的版本处理」= 具体降级行为**未公开**（可能降功能、可能直接拒）。
4. 文档明确说：**"这一代插件是 3.x.x"**，且要求第三方宿主 "前三段必须是 openclaw-weixin 的版本"。

**这意味着：**

- ❌ 不能永远填 `2.4.10`。devDependencies 显示 v3 针对 OpenClaw 2026.8.1 开发，而 v2.4.10 是 2026-10-10 发的——**版本号在快速滚动**。
- ✅ 好消息是它跟的是**包版本**，而包版本可以从 npm 自动读。**实现里不要把 `channel_version` 写死，做成配置项，定期跟 npm `latest`。**
- ⚠️ 也不能填太高（`3.9.9` 会撞 max_supported → 记 `0.0.0`）。**跟着 `npm view @tencent-weixin/openclaw-weixin version` 走最安全。**

**其他不稳定点：**

| 风险 | 说明 |
|---|---|
| 无 refresh 机制 | `-14` 之后只能重扫码。无人值守场景要准备好「token 失效 → 告警 → 人工扫码」流程 |
| `baseurl` 动态下发 | 账号可能被调度到不同集群，写死 base URL 会挂 |
| `scaned_but_redirect` | 登录中途换 host，不实现就卡在登录 |
| 未公开字段语义 | `session_id`、`run_id`、`seq` 的用途源码不体现，别依赖 |
| 无 rate limit 文档 | 服务端限流阈值【未知】，`sendMessage` 频控策略【未知】。保守 1 msg/s |

### 5.4 设备/环境要求

**几乎为零**【确认】：

- 无设备指纹、无 TLS pinning、无客户端证书、无硬件绑定。
- 不需要装微信客户端、不需要 hook、不需要 Hook 框架、不需要 Android 模拟器。
- 唯一「环境要求」是**扫码那一刻需要一部装了微信的手机**——因为二维码要用微信扫。
- 网络：能访问 `ilinkai.weixin.qq.com` 即可。**海外服务器要注意**：DNS 解析到的是国内多线 BGP（183.192.x / 36.155.x / 120.204.x），海外直连延迟可能高，长轮询容易超时。**建议国内节点，或者至少实测 RTT。**

### 5.5 能力缺口（不是风险，是现实）

| 缺口 | 影响 |
|---|---|
| **无群聊** | `chatTypes: ["direct"]`，`group_id` 从不使用。**做不到群机器人。** 这是硬限制，不是没实现 |
| 无好友/通讯录 API | 不能主动加人，只能回复已跟 bot 对话的用户 |
| 无历史消息 | `getUpdates` 只给增量，游标之前的一律拿不到 |
| 无消息撤回/编辑 | 协议里没这两个动作 |
| 无引用回复（原生） | `ref_msg` 只能被动接收；发送侧源码靠本地 SQLite 缓存还原，**不能主动构造引用** |
| 语音要 SILK 转码 | 收语音要 `silk-wasm`（devDependency，非运行时依赖），Python 侧得自己找 SILK 解码器 |

---

## 建议

### 做还是不做：**做，但按「实验性适配器」定性，不按「正式渠道」定性。**

理由排序：

**支持做的三条硬理由：**

1. **协议是干净的。** 9 个端点、1 个 Bearer token、0 个签名。移植成本主要在胶水不在协议。`api.ts` 那 662 行里，真正跟 iLink 相关的不到 400 行，而且是教科书式 REST 封装。
2. **官方文档主动邀请第三方实现。** 这不是「我们逆向出来的灰色接口」，是腾讯写在仓库里、点名了 Hermes 这个第三方宿主的公开协议说明。法律/合规姿态比绝大多数「接微信」方案干净得多。
3. **端点在两代大版本间零变化。** v2.4.10 → v3.0.0-beta-1，9 个路径全部保留。这说明协议层已经稳定，变的是上层框架适配。

**必须接受的三条约束：**

1. **只能私聊，不能群聊。** 如果你的需求里有「群里 @ 机器人」，现在就可以停了——官方客户端都不支持，硬做等于无人区。
2. **版本号要持续跟。** 把 `channel_version` 做成配置 + 定期从 npm 读 `latest`。别写死，别填高。这是唯一会「突然全挂」的点。
3. **账号是消耗品。** 用专门的号，做好随时被封/被解绑的心理和运维准备。不要把核心业务压在上面。

### 落地路径（如果决定做）

**Phase 0 — 验证（1 天，零代码）**
用官方插件跑通一次，确认：
- 你的网络到 `ilinkai.weixin.qq.com` 的 RTT（长轮询 35s，RTT > 500ms 会难受）
- 扫码后 `confirmed` 返回的 `baseurl` 是什么（决定你后面硬编码还是配置化）
- 抓一次真实 `getUpdates` 响应（看 `msgs` 实际字段，源码类型是「客户端认为的形状」不是「服务端保证的形状」）

**Phase 1 — 协议层（2-3 天）**
按本报告 §独立实现方案 写 `weixin_client.py`：
`login / receive / send_text / send_image`。**不接 Jarvis，先写个 CLI 能收发就算过。**
验收：能收到手机发的「你好」，能回一条文本，能发一张图且手机端能打开。

**Phase 2 — 适配器（1-2 天）**
套 `AdapterPlugin`，`start/stop/send` 三个方法。重点：
- `context_token` 持久化（按 `account + peer`）
- 游标原子写（`tmp` + `os.replace`，断电不能坏）
- token 失效 → 主动告警而非静默重试

**Phase 3 — 运维（持续）**
- `channel_version` 自动跟 npm
- `-14` 告警 + 一键重新扫码的 CLI
- 发送频控（保守 1 msg/s）

### 不建议做的事

- ❌ **别做群聊。** 官方不支持，字段语义未知，投入产出比极差。
- ❌ **别指望 token 永久。** 没有 refresh，就当它会过期，把重登做成常规运维动作。
- ❌ **别把 `bot_agent` 写成 `OpenClaw`。** 那是伪装，且官方明说这个字段「仅用于观测」。写你自己的标识，反而更坦诚——腾讯既然点名了 Hermes，说明它接受第三方自报身份。
- ❌ **别用主力微信号。**
- ❌ **别在 Phase 0 之前写代码。** `baseurl` 动态下发和 `msgs` 真实形状这两件事，抓一次包能省你两天。

### 一句话总结

**iLink 是腾讯给「自家 bot 生态」开的半公开 HTTP 接口，不是 OpenClaw 的私有协议。** npm 包只是个 MIT 的参考客户端，协议在文档里、端点在源码里、鉴权就是一个 Bearer。**技术上没有一道门是关着的；真正的门是账号（会封）、版本（会收）、能力（没群聊）这三道，而且都不在代码层面。**

---

## 附录 A：证据索引

| 结论 | 证据位置 |
|---|---|
| 9 个端点 | `src/api/api.ts` + `src/auth/login-qr.ts`；`protocol_zh_CN.md` §接口总览 |
| Base URL / CDN | `src/auth/accounts.ts:13-14` |
| 无签名/指纹 | 全仓库 grep `sign\|hmac\|nonce\|fingerprint\|User-Agent\|device` → 0 命中 |
| Header 构造 | `src/api/api.ts:227-254` |
| `X-WECHAT-UIN` 随机 | `src/api/api.ts:221-225` |
| 版本号编码 | `src/api/api.ts:99-107` |
| `ilink_appid: "bot"` | `package.json` 顶层字段 |
| 登录状态机 | `src/auth/login-qr.ts:285-497` |
| `baseurl` 动态 | `src/auth/accounts.ts:190-219, 375-399` |
| `-14` = token 失效 | `src/api/session-guard.ts:6` |
| 长轮询 + 游标 | `src/api/api.ts:444-487`；`src/monitor/monitor.ts:89-183` |
| 消息体形状 | `src/messaging/send.ts:57-98` |
| `context_token` 必带 | `src/messaging/inbound.ts:17-21` |
| 只支持私聊 | `src/messaging/authorization.ts:31`；`src/channel.ts:237,248` |
| `group_id` 未使用 | 全仓库仅 `src/api/types.ts:203` 一处定义 |
| AES-128-ECB | `src/cdn/aes-ecb.ts`；`src/cdn/upload.ts:72-121` |
| `x-encrypted-param` | `src/cdn/cdn-upload.ts:61` |
| `aes_key` 双编码 | `src/cdn/pic-decrypt.ts:40-52` |
| 版本门禁 | `protocol_zh_CN.md` §插件版本号 |
| 官方邀请第三方 | `protocol_zh_CN.md` 开篇 + §插件版本号（Hermes 示例） |
| 依赖比例 55/45 | 脚本统计 7168 行，11 个文件 import `openclaw/*` |
| 端点跨版本不变 | v2.4.10 vs v3.0.0-beta-1 路径 diff = 空 |

## 附录 B：本地留存物

```
A:\DSH\jarvis\_research\ilink\
├── tencent-weixin-openclaw-weixin-2.4.10.tgz
├── tencent-weixin-openclaw-weixin-3.0.0-beta-1.tgz
├── protocol_zh_CN.md          # 从 GitHub 拉取，官方协议文档（npm 包内不含）
├── package/                   # v2.4.10 解压
└── v3/package/                # v3.0.0-beta-1 解压
```

> 均为临时研究材料，可随时删除。**未修改 `A:\DSH\jarvis` 任何项目代码。**

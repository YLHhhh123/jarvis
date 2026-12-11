# 飞书 / Lark 适配器插件（事件订阅 + 主动发消息）

Jarvis 适配器框架的**内置插件**：把飞书（国内版）/ Lark（国际版）的消息接进来，
把回复发回去。两者是同一套 Open API，只有域名不同。

```
飞书开放平台
 ↕  HTTPS POST（可选 AES-256-CBC 加密的 JSON 事件）
本插件                    回调服务，监听 :8892/lark/event
 ↕  IncomingMessage / OutgoingMessage
Jarvis 框架                Router / Session / Brain / 分段
 ↕  HTTPS POST /open-apis/im/v1/messages?receive_id_type=chat_id
飞书开放平台
```

## 文件

| 文件 | 职责 |
|---|---|
| `plugin.toml` | 插件清单：name / version / entry / config_schema |
| `__init__.py` | 包说明。**不导出 adapter**，保证 `crypto`/`convert` 能被单独 import |
| `adapter.py` | `LarkAdapter`：起回调服务、URL 验证、收事件、`send()` |
| `api.py` | 飞书 Open API：`tenant_access_token` 缓存、`im/v1/messages` |
| `crypto.py` | 回调签名（`X-Lark-Signature`）与 AES-256-CBC 解密 |
| `convert.py` | 飞书事件 → `IncomingMessage`（本插件独有的语义） |

## 依赖

```bash
pip install -r requirements.txt   # aiohttp + cryptography
```

只有 `cryptography` 是硬依赖（AES）。不要自己实现 AES——填充校验、IV 处理和
侧信道都不是"顺手写一下"的量级。

## 配置

```toml
[adapters.lark]
enabled = true

# 开发者后台 → 凭证与基础信息
app_id = "cli_xxxxxxxxxxxxxxxx"
app_secret = "PLACEHOLDER"

# 开发者后台 → 事件与回调 → 加密策略
encrypt_key = "PLACEHOLDER"          # 留空 = 不加密（不推荐上生产）
verification_token = "PLACEHOLDER"   # 与 Encrypt Key 是两样东西

# 回调服务（必须和飞书后台填的「请求地址」一致）
bind = "0.0.0.0"
port = 8892
path = "/lark/event"

# 本机器人的 open_id（ou_xxx）。配了它，群聊里的 @ 才算点名。
bot_open_id = ""
base_url = "https://open.feishu.cn"   # 国际版 Lark 用 https://open.larksuite.com
command_prefix = "/"
```

## 飞书后台配置步骤

### 1. 建自建应用

1. 登录[飞书开放平台](https://open.feishu.cn/app) → **创建企业自建应用**。
2. 进应用详情 → **凭证与基础信息**，复制 **App ID** / **App Secret**，
   填到 `app_id` / `app_secret`。
3. **添加应用能力** → 勾选 **机器人**。没有这一步，应用发不出消息。
4. **权限管理** → 开通：
   - `im:message`（发消息）
   - `im:message:send_as_bot`（以机器人身份发送）
   - `im:message.group_at_msg:readonly` 或 `im:message.p2p_msg:readonly`
     （接收消息，按需选群/单聊）
5. **版本管理与发布** → 创建版本并**申请发布**（企业内自建应用通常需管理员审批）。
   **没发布的应用拿不到事件**——这是"配置都对但收不到消息"的第一大原因。

### 2. 配置事件订阅

**事件与回调 → 事件配置**：

| 字段 | 填什么 |
|---|---|
| **请求地址** | `https://你的域名/lark/event`（必须**公网可达**、支持 HTTPS） |
| **Encrypt Key** | 点「重置」生成，复制到 `encrypt_key` |
| **Verification Token** | 复制到 `verification_token` |

**订阅事件**里加上 `im.message.receive_v1`（接收消息 v2.0）。只配地址不加事件，
飞书一条消息都不会推。

点「保存」时飞书会**立刻**发一次 URL 验证挑战：

```json
{"type": "url_verification", "challenge": "ajls384kdjx98XX", "token": "..."}
```

本插件在 `adapter.py::_handle_event` 里处理它，原样返回 `{"challenge": "..."}`。
**漏了这一步，后台配置根本存不下去**，而飞书只显示「请求地址校验失败」，
不给原因。

注意顺序：**验签 → 解信封 → 判挑战**。开了 Encrypt Key 时，连 URL 验证挑战
都是加密 + 签名的（`{"encrypt": "..."}`），`challenge` 在内层。先判挑战只会
看到一个没有 `challenge` 字段的外层 JSON，然后「校验失败」且毫无线索。

**这一步失败的最常见原因**（按出现频率排序）：

1. **URL 不通**：端口没开、防火墙、反代没转发、HTTPS 证书不被信任。
   → 先 `curl https://你的域名/healthz` 确认能到本插件。
2. **Encrypt Key 填错**：本插件返回 403，日志里明确写
   `X-Lark-Signature 校验失败`。注意签名用的是**原始请求体**。
3. **反代改写了 body 或吞了 header**：签名对不上。检查反代是否
   `proxy_set_header` 掉了 `X-Lark-Signature` / `X-Lark-Request-Timestamp` /
   `X-Lark-Request-Nonce`，以及是否对 body 做了 gzip 重编码。
4. **Verification Token 填错**：返回 403 `invalid token`。它和 Encrypt Key
   是两个不同的值，很容易复制串行。

### 3. 反向代理（如果用 Nginx）

```nginx
location /lark/event {
    proxy_pass http://127.0.0.1:8892;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    # 签名相关的头必须原样转发
    proxy_set_header X-Lark-Signature $http_x_lark_signature;
    proxy_set_header X-Lark-Request-Timestamp $http_x_lark_request_timestamp;
    proxy_set_header X-Lark-Request-Nonce $http_x_lark_request_nonce;
    # 不要缓冲：飞书 3 秒超时，缓冲会额外增加延迟
    proxy_buffering off;
    proxy_read_timeout 4s;
}
```

`proxy_read_timeout` 设 4s 而不是默认 60s：飞书只等 3 秒，让它早点失败、
早点重试比挂在那里更好排查。

## 协议要点（三条最容易写错的）

### 1. `content` 是 JSON **字符串**，不是对象

```json
"content": "{\"text\":\"你好\"}"
```

必须二次 `json.loads`。写成 `content["text"]` 会拿到 `TypeError`，而异常被
handler 兜住后只剩一行 WARNING，很容易被误判成"飞书没推事件"。

### 2. AES 的 IV 在密文**前面**，Key 是 Encrypt Key 的 SHA256

```
Key    = SHA256(EncryptKey)            # 32 字节
传输值 = Base64(IV(16B) + AES-256-CBC-PKCS7(明文, Key, IV))
```

这两点**和企业微信完全相反**（企微 IV = 密钥前 16 字节、PKCS#7 块大小 32）。
照着企微代码改飞书，第一条就挂。填充块大小是标准的 16。

### 3. `sender_type == "app"` 必须丢

机器人（包括我们自己）发的消息也会推事件。不丢的话：bot 回复 → 事件 →
bot 又回复，一个自我放大的死循环。`convert.py` 在**最前面**就挡掉它。

## 分层：插件做了什么、没做什么

**做了**：

- 起 HTTP 服务，接飞书的 URL 验证挑战与事件推送
- 验签（`sha256(timestamp + nonce + key + body)`）+ 解密（AES-256-CBC，
  IV 前置）+ 填充校验 + Verification Token 应用级校验
- POST 后**立刻应答**，消息丢后台 task 去 `emit`（飞书只等 3 秒）
- 按 `header.event_id` 去重（飞书超时会重推同一条，最多三次）
- `tenant_access_token` 缓存：7200s 有效期、提前 300s 刷新、
  `asyncio.Lock` 防并发重刷、失效码强制刷新重试一次、限流指数退避
- `OutgoingMessage` → `im/v1/messages`（群聊与私聊都走 chat_id）

**没做**（框架的事）：

- 要不要回（Router）
- session_id（框架统一 `lark:group:<chat_id>` / `lark:private:<chat_id>`）
- 调 Jarvis、长回复分段、发送重试

## 已知限制

### 1. 群聊回复不带 @

飞书群里，机器人回复默认**不会** @ 提问的人（`im/v1/messages` 的文本消息
没有"顺带 @ 一下"的参数，要用富文本或单独发 mention）。所以群里回复是
"裸"的，提问者要靠通知中心看到。想 @ 得改发 `post` 富文本，第一版不做。

### 2. 媒体消息只有占位符

图片/语音/视频/文件/表情统一转成 `[图片]`/`[语音]`/…，**不下载、不解析**。
`image_key` / `file_key` 保留在 `IncomingMessage.raw` 里，需要时可以取。
要真正处理媒体得再调 `im/v1/images` 下载 + 转写，是另一个量级。

### 3. 拿不到发言人姓名

事件里 `sender.sender_id` 只有 `open_id` / `union_id` / `user_id`，**没有姓名**。
要名字得每条消息调一次 `contact/v3/users/{open_id}`（额外往返 + 通讯录权限）。
所以 `user_name` 留空，框架的 `display_name` 回落到 `open_id`。

### 4. 回复引用是"尽力而为"

`OutgoingMessage.reply_to_id` 会作为 `reply_message_id` 传给飞书。飞书要求被引用
的消息**仍在会话里**（撤回/删除后引用会失败）。失败时抛异常，框架重试一次仍失败
就放弃这一段——不会降级成普通消息。

### 5. `event_id` 去重表是进程内的

去重表（2048 条）在**进程内**。多副本部署时，同一条事件可能被两个副本各处理
一次。要么只跑单副本，要么在反代层做会话粘滞。

### 6. 没做飞书的「长连接」事件订阅

飞书另有一条 WebSocket 长连接模式（不需要公网 IP）。它和本插件的回调模式是
两条互斥的路径，第一版只做回调。家用宽带/NAT 后面部署时这是已知短板。

### 7. 类身份不能跨加载路径比较

框架通过合成包 `_JARVIS_plugin_lark` 动态加载 `adapter.py`。测试文件里又静态
`import` 同一个文件，会得到**两个不同的类对象**。按 `x.name == "lark"` 判断，
不要 `issubclass(x, LarkAdapter)`。

## 测试

```bash
cd adapters/core
python -m pytest tests/test_lark_plugin.py -q
```

全程**不占固定端口**（`port=0` 让内核分配；mock 飞书也监听 `127.0.0.1:0`）。

### 测试向量

`crypto` 的测试用**自己加密再自己解**的往返 + 手工算的签名（`sha256` 是标准
算法，可独立复算），另外显式断言「IV 在密文前面」「填充块是 16」「Key 是
Encrypt Key 的 SHA256」这三个和企微相反的细节——它们才是真正会写错的地方。

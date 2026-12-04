# 企业微信适配器插件（应用消息 + 群机器人）

Jarvis 适配器框架的**内置插件**：把企业微信消息接进来，把回复发回去。

```
企业微信服务器
 ↕  HTTPS POST（AES-256-CBC 加密的 XML）
本插件                    回调服务，监听 :8890/wecom/callback
 ↕  IncomingMessage / OutgoingMessage
Jarvis 框架                Router / Session / Brain / 分段
 ↕  HTTPS POST /cgi-bin/message/send?access_token=...
企业微信服务器
```

## 文件

| 文件 | 职责 |
|---|---|
| `plugin.toml` | 插件清单：name / version / entry / config_schema |
| `__init__.py` | 包说明。**不导出 adapter**，保证 `crypto`/`convert` 能被单独 import |
| `adapter.py` | `WeComAdapter`：起回调服务、验 URL、收消息、`send()` |
| `api.py` | 企业微信服务端 API：token 缓存、发消息、群机器人 webhook |
| `crypto.py` | 回调报文验签与 AES-256-CBC 加解密 |
| `convert.py` | 回调 XML → `IncomingMessage`（本插件独有的语义） |

## 依赖

```bash
pip install -r requirements.txt   # aiohttp + cryptography
```

只有 `cryptography` 是新增的（AES）。不要自己实现 AES——填充校验、长度校验
和侧信道都不是"顺手写一下"的量级。

## 配置

```toml
[adapters.wecom]
enabled = true

# 应用消息（收 + 发）
corp_id = "ww1234567890abcdef"
corp_secret = "应用 Secret，在「应用管理 → 你的应用」里"
agent_id = 1000002

# 回调服务（必须和企业微信后台填的完全一致）
callback_token = "自己定的 32 位以内字符串"
encoding_aes_key = "企业微信生成的 43 位字符串"
bind = "0.0.0.0"
port = 8890
path = "/wecom/callback"

# 群机器人（可选，只发不收）
webhook_key = ""

command_prefix = "/"
```

## 企业微信后台配置步骤

### 1. 建自建应用

1. 登录 [企业微信管理后台](https://work.weixin.qq.com/) → **应用管理 → 应用 → 自建 → 创建应用**。
2. 填名称、logo，**可见范围**选需要跟 bot 对话的人/部门。
3. 创建完进入应用详情页，记下 **AgentId**（一串数字，如 `1000002`）。
4. 同一页点 **查看 Secret** → 企业微信会把它发到企业微信客户端，
   复制下来填到 `corp_secret`。
5. **我的企业 → 企业信息** 页面最下方是 **企业ID（corp_id）**，形如 `ww1234567890abcdef`，
   填到 `corp_id`。

### 2. 配置「接收消息服务器」

仍在应用详情页 → **接收消息 → 设置API接收**：

| 字段 | 填什么 |
|---|---|
| **URL** | `https://你的域名/wecom/callback`（必须**公网可达**、支持 HTTPS） |
| **Token** | 自己随机生成，复制到 `callback_token` |
| **EncodingAESKey** | 点「随机获取」，43 位，复制到 `encoding_aes_key` |

点「保存」时企业微信会立刻发一个 **GET** 到上面的 URL：
带 `msg_signature` / `timestamp` / `nonce` / `echostr`，要求我们在 **1 秒内**
返回解密后的 `echostr` 明文。本插件已经实现（`adapter.py::_verify_url`）。

**这一步失败的最常见原因**（按出现频率排序）：

1. **URL 不通**：端口没开、防火墙、反代没转发、HTTPS 证书不被信任。
   → 先用 `curl https://你的域名/healthz` 确认能到本插件。
2. **Token 或 EncodingAESKey 填错**：本插件返回 403，日志里有
   `回调 URL 验证失败（签名）` 或 `（解密）`。
3. **`corp_id` 填错**：会被 receiveid 校验挡掉，日志里明确写
   `receiveid 不匹配：收到 'wx...'，期望 'ww...'`。
4. **反代吞了 query 参数**：Nginx 默认会转发，但某些 WAF 会丢
   `msg_signature`。检查反代日志里的原始请求行。

### 3. 反向代理（如果用 Nginx）

```nginx
location /wecom/callback {
    proxy_pass http://127.0.0.1:8890;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    # 不要缓冲：企业微信 5 秒超时，缓冲会额外增加延迟
    proxy_buffering off;
    proxy_read_timeout 6s;
}
```

`proxy_read_timeout` 设 6s 而不是默认 60s：企业微信只等 5 秒，
让它早点失败、早点重试比挂在那里更好排查。

### 4. 群机器人（可选，只能发不能收）

群聊右上角 → **群机器人 → 添加机器人** → 复制 Webhook 地址，
其中 `key=` 后面那串填到 `webhook_key`。

## 分层：插件做了什么、没做什么

**做了**：

- 起 HTTP 服务，接企业微信的 GET（验 URL）与 POST（收消息）
- 验签（sha1）+ 解密（AES-256-CBC）+ 填充/长度/receiveid 三重校验
- POST 后**立刻应答**，消息丢后台 task 去 `emit`（企业微信只等 5 秒）
- 按 `MsgId` 去重（企业微信超时会重推同一条，最多三次）
- access_token 缓存：7200s 有效期、提前 300s 刷新、`asyncio.Lock` 防并发重刷、
  40014/42001 强制刷新重试一次、45009 指数退避
- `OutgoingMessage` → `message/send`（单聊）或 webhook（群）

**没做**（框架的事）：

- 要不要回（Router）
- session_id（框架统一 `wecom:private:<userid>`）
- 调 Jarvis、长回复分段、发送重试

## 已知限制

### 1. 群聊只支持「发」，不支持「收」

企业微信的群聊消息有两条路，都不在这个插件的成本范围内：

- **群机器人 webhook**：能发，**收不到任何群消息**（企业微信不推）。
- **应用群会话 / 会话存档**：前者要求应用有 `chat` 权限、要额外建群并维护
  chatid 生命周期；后者是付费能力、需要独立拉取队列。

所以第一版**只做应用消息的单聊**。如果企业微信真的把群消息推到回调里
（比如应用被配在群会话上），`convert.py` 会正常转换，但 `is_group` 仍是
`False`，会话 id 会退化成 `wecom:private:<userid>` —— 多人会串进同一个记忆。

`OutgoingMessage.is_group=True` 时会走 webhook（要求配了 `webhook_key`），
但那是「发到 key 对应的群」，`channel_id` 在群场景下被忽略。没配 key 时
**明确报错**，不静默丢弃。

### 2. 媒体消息只有占位符

图片/语音/视频/位置/链接统一转成 `[图片]`/`[语音]`/…，**不下载、不解析**。
要真正处理媒体需要「获取临时素材」接口 + 本地存储 + 转写，是另一个量级。
`MediaId` 保留在 `IncomingMessage.raw` 里，需要时可以取。

### 3. 回复不支持引用

`OutgoingMessage.reply_to_id` 被**忽略**：企业微信的应用消息 API 没有
「引用回复」的概念（只有被动回复能带上下文，而我们走的是主动发送）。
填了不会报错，只是不起作用。

### 4. 拿不到发言人姓名

企业微信回调只带 `userid`，不带姓名。要人名得每条消息调一次
`user/get`（额外往返，高峰期会放大延迟）。所以 `user_name` 留空，
框架的 `display_name` 回落到 `userid`。

### 5. 被动回复未实现

企业微信支持在回调响应里直接返回加密的回复 XML，但有 5 秒硬限制。
模型推理几乎必然超时，所以设计成「回调只收，回复走主动发送」——
这也是企业微信官方推荐的做法。

### 6. `MsgId` 去重表是进程内的

去重表（2048 条）在**进程内**。多副本部署时，同一条消息可能被两个副本
各处理一次。要么只跑单副本，要么在反代层做会话粘滞。

### 7. 类身份不能跨加载路径比较

框架通过合成包 `_JARVIS_plugin_wecom` 动态加载 `adapter.py`。测试文件里
又静态 `import` 同一个文件，会得到**两个不同的类对象**。按
`x.name == "wecom"` 判断，不要 `issubclass(x, WeComAdapter)`。

## 测试

```bash
cd adapters/core
.venv/bin/python -m pytest tests/test_wecom_plugin.py -v
```

100 个用例，全程**不占固定端口**（`port=0` 让内核分配；mock 企业微信
也监听 `127.0.0.1:0`）。

### 测试向量来源

`crypto` 的测试用**企业微信官方文档**的测试数据
（[《加解密方案说明》举例说明](https://developer.work.weixin.qq.com/document/path/90968)），
不是自己加密再自己解：

```
corp_id          = wx5823bf96d3bd56c7
token            = QDG6eK
EncodingAESKey   = jWmYm7qr5nMoAUwZRjGtBxmz3KA1tkAj3ykkR6q2B2C
timestamp        = 1409659813
nonce            = 1372623149
msg_signature    = 477715d11cdb4164915debcba66cb864d751f3e6
解密后明文        = <xml><ToUserName>...<Content><![CDATA[hello]]></Content>...</xml>
```

这组数据同时验证了四件事：AESKey 的推导、IV 取密钥前 16 字节、
明文布局（16 随机 + 4 长度 + msg + receiveid）、签名排序规则。

往返测试（`encrypt` → `decrypt`）只作为**补充**，用来保证我们自己造的
测试数据自洽——它证明不了"和真实算法一致"，那一点只能靠官方向量。

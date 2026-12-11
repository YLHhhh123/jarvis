"""钉钉适配器插件。

目录结构::

    builtin/dingtalk/
    ├── plugin.toml   插件清单（name / version / entry / config_schema）
    ├── adapter.py    DingTalkAdapter：起回调服务、解密、发消息
    ├── api.py        access_token 缓存 + 机器人发消息
    ├── crypto.py     AES-256-CBC + PKCS#7 + SHA1 签名（钉钉专属规则）
    └── convert.py    回调 JSON → IncomingMessage

**为什么这里不 import 任何子模块**

与其它适配器一致：``__init__.py`` 只放文档。``manager.discover()`` 按
``plugin.toml`` 的 ``entry`` 单独 import ``adapter``；这里再 import 一次
会形成两条加载路径，在 reload 后的模块级状态上产生不一致。

**钉钉与企微的三点不同（照抄企微会全错）**

1. **签名算法是 SHA1**，不是 SHA256。
   ``sha1(sort(token, timestamp, nonce, encrypt))`` 后取 hex。

2. **``EncodingAESKey`` 是 43 位**，补 ``=`` 后 base64 解码得 32 字节，
   前 16 字节当 IV。企微是另一套编码。

3. **明文尾部带 ``owner_key``**（就是机器人的 appKey），用来识别
   「这条回调是不是发给本应用的」。共用一个回调 URL 时，缺这道校验
   会把别的应用的消息当成自己的。

**回调必须 1 秒内返回**

钉钉的超时比 Slack 的 3 秒还短。所以收到后立刻回 200，处理放到后台任务 ——
等模型跑完再返回一定超时，钉钉会重投，客户端看到重复回复。
"""

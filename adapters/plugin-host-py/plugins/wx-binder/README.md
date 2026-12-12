# wx-binder

用户想要你的微信 → 生成微信机器人扫码二维码 → 扫码成功后自动建 bot 并备注身份。

**状态：`partial`** —— 平台动作**已全部实现**，**仍缺**：配置热加载通道。

`weixin.request_login_qr` / `weixin.poll_login` / `weixin.create_bot` 三个动作
已实现（iLink 平台组），加上框架层的 `message.send_image`，扫码三段全部打通。

**仍缺**：扫完后写完配置需要**热加载平台**（原实现是
`asyncio.create_task(load_platform(cfg))`）。宿主没有「重载某个平台」的能力位，
所以新 bot 要等下次重启才生效。**另**：`session.context` 受 P0-1 影响。

## 原插件做什么

`astrbot_plugin_wx_binder`（229 行）。有人在私聊说「想要你的微信」，机器人就：

1. 向 `weixin_oc` 平台申请扫码登录二维码，把图发给用户
2. 每 `qr.interval` 秒轮询扫码状态，最多等 3 分钟
3. 扫码 `created` 后，拿结果里的 token / account_id / base_url **复制一份现有
   weixin_oc 配置**，改 id、清空 `sync_buf` 与 `context_tokens`，
   写进 `cmd_config.json` 并热加载 —— 等于凭空长出一个新微信 bot
4. 把这个 bot 与发起人的 QQ 身份互相写进 `wx_bindings.json`（备注），
   同时写进 `account_bind` 的 `bindings.json`（让两平台发言归一）

## AstrBot 的什么机制迫使它那样实现

1. **模型不肯调工具，所以加了消息级正则兜底。** 原代码注释写得很直白：
   「实测模型（ministral）角色扮演时不会主动调 llm_tool，纯靠工具声明不可靠」。
   于是有了 `_WX_INTENT` 正则 + 私聊判定 + 60 秒防抖 + `event.stop_event()`
   （否则 AI 会在二维码后面再演一句「喏，扫这个」）。
2. **扫码接口是平台内部函数，不是公开 API。** 它 `import` 了
   `weixin_oc.login_registration` 的 `request_weixin_oc_login_qr` /
   `poll_weixin_oc_login_once` —— AstrBot 内核给 weixin_oc 平台自己用的模块。
   插件直接伸手进去，是因为没有别的地方能拿到。
3. **「复制一份平台配置」是唯一可行的建 bot 方式。** 微信侧要的字段
   （`weixin_oc_token` / `weixin_oc_account_id` / `weixin_oc_base_url`）
   只有现成配置里有形状可抄。
4. **新 bot 必须清 `sync_buf` / `context_tokens`** —— 那是上个账号的消息游标，
   带过去会串号（把别人的消息当自己的续上）。
5. **写 config 之后还要 `asyncio.create_task(load_platform(cfg))` 热加载**，
   否则要重启才生效。

## Jarvis 里换成什么

- **意图识别完整保留**：`WX_INTENT_PATTERN` 原样搬（连「想要|想要」的重复与
  `vx|wx|VX|WX` 的大小写混写一起）。`is_wx_intent()` 再做私聊 + 100 字上限。
  正则的覆盖缺口也保留：`发个微信号` 不命中（中间只允许 `[你妳的]?` 一个可选字），
  这是原行为；想放宽是产品决定，不是移植决定 —— 有测试钉住现状。
- **防抖抽成 `IntentDebounce`**（60 秒，时钟可注入）。
- **扫码流程做成显式状态机 `QrFlow`**：`pending → created / expired / denied / timeout`。
  原实现是 `while time.time() < deadline` 里套 `try/except continue`，
  异常直接吞掉继续轮询。这里把「轮询异常」（`note_error()`，不改变状态）
  与「终态」分开。
- **建档逻辑完整保留**：`bot_id_for()`（`微信_<owner 后 4 位>`，无 owner 用时间戳
  取模）、`build_bot_config()`（改 id/type/enable/token/account_id/base_url +
  **清空游标**）、`merge_platform()`（同 id 覆盖去重）。
- **备注写入完整保留**：`merge_account_binding()` 双向幂等（原实现那两行
  `setdefault` / `append` 的语义一字不改），额外挡住空 id 与自绑 ——
  原实现会把 `""` 写成一个用户。
- **落盘走 `JsonStore`**（`utf-8-sig` 读，容忍 Windows 手工编辑留的 BOM；
  写用临时文件 + `os.replace`）。

## 需要的平台动作（宿主当前都没有）

| 动作 | 语义 | 缺了会怎样 |
|---|---|---|
| `session.context` | 发起人 id | 不知道给谁建档 |
| `message.send_image` | 发图片（URL） | 二维码发不出去 |
| `weixin.request_login_qr` | 申请扫码二维码，返回 `{qrcode, qrcode_img_content, interval}` | **流程起点，缺了直接抛** |
| `weixin.poll_login` | 轮询扫码状态 | 拿不到终态 |
| `weixin.create_bot` | 按配置创建微信平台 bot 并热加载，返回 bot_id | 建不了 bot |

流程拆成三步工具，就是为了让**缺口出现在哪一步可观测**：
`wx_binder_start` → `wx_binder_poll`（宿主自己轮询，把状态喂进来）→
`wx_binder_finish`。前两步各缺各的动作，第三步缺 `weixin.create_bot`。

## 工具

| 工具 | 需要平台 | 说明 |
|---|---|---|
| `wx_binder_check_intent` | 无 | 纯判定：是不是意图、会不会被防抖拦 |
| `wx_binder_build_bot_config` | 无 | 按模板生成配置预览，不创建 |
| `wx_binder_notes` | 无 | 读 `wx_bindings.json` |
| `wx_binder_capabilities` | 无 | 必需动作与缺哪些 |
| `wx_binder_start` | `session.context` + `weixin.request_login_qr` + `message.send_image` | 发二维码 |
| `wx_binder_poll` | 无（喂状态给状态机） | 推进 `QrFlow` |
| `wx_binder_finish` | `weixin.create_bot` | 建 bot + 写两份备注 |

## 落盘

- `<data>/wx_bindings.json` —— 谁加了哪个 bot（含 `note` 与 `ts`）
- `<data>/account_bindings.json` —— `{bindings: {QQ: [WX], WX: [QQ]}, pending: {}}`

原实现写的是 AstrBot 的 `plugin_data/astrbot_plugin_account_bind/bindings.json`；
Jarvis 没有那个数据树，所以两份都落在本插件数据目录，由 `account-link` 之类的
插件在需要时读取。**这是路径变了，不是语义变了。**

## 测试

`python -m unittest discover -s plugins/wx-binder -p "test_*.py"` → 72 条。
覆盖：意图 8（含原正则缺口回归）、防抖 7、bot id 4、配置生成 6（含游标清空与
模板不被改）、平台合并 5、身份备注 7、JSON 存储 5、状态机 10、工具层 19、清单 1。
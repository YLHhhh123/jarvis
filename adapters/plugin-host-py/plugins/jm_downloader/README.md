# jm_downloader —— JM 本子查询与下载

> 由 `astrbot_plugin_jm_downloader` v1.2.0（436 行）移植。

## 状态：`partial`

搜索、详情、逐张下载、打包全部可用；**投递（把文件发给用户）与加密（AES zip）
两处没有对应能力**。

## 原插件做什么

```
/jm <ID>             下载本子 → 加密 zip + 封面 + 简介 + 解压密码
/jm搜 <关键词> [页码]  在站内搜索
/jm详情 <ID>          看详情（作者、标签、浏览/喜欢/评论数、简介）
```

下载完把「封面 / 简介 / 压缩包 / 密码」四段内容用合并转发发出去，然后删本地。

## AstrBot 的什么机制迫使它那样实现

| 现象 | AstrBot 的原因 |
| --- | --- |
| 全部抓取逻辑靠 `jmcomic` 库 | 镜像域名探测、加密参数、HTML 解析都在库里。插件只调 `client.get_album_detail()` / `search_site()` / `jmcomic.download_album()` |
| 100 行注释在讲「aiocqhttp 用 `Nodes([Node(...)])` 合并转发，qq_official 拆 3 条消息」 | `_parse_to_qqofficial()` 不认 `Nodes`，会**静默丢弃**（`logger.debug` 之后什么都不做，不抛异常、不返回标记）。所以 `await event.send()` 不报错 ≠ 用户收到了 |
| `chain_deliverable()` 那个出站预检 | 上面那条的直接补丁：不预检的话「发成功」和「被吞掉」在代码里是同一副样子 |
| 加密用 `pyzipper` 的 AES-256 + 16 位强密码 | 标准库 `zipfile` **不能写加密包** |
| 发送后 `shutil.rmtree(task_dir)` | 容器磁盘小 |

## 在 Jarvis 里换成什么

- **`jmcomic` → 自己用 `urllib.request` 打同一组 HTTP 表面：**
  - 详情：`GET <api_base>/api/v1/album/<id>`（JSON，`series` 是分册列表）
  - 分册：`GET <api_base>/api/v1/photo/<pid>`（JSON，`series` 是文件名列表）
  - 图片：`GET <img_base>/media/photos/<pid>/<name>`
  - 搜索：`GET <web_base>/search/photos?search_query=<kw>&page=N`（HTML，正则抠 `/album/<id>/` 与标题）

  **这是对 HTTP 表面的重写，不是逐字节复刻库的内部逻辑**：
  镜像域名探测、站点改版后的兜底、加密参数都退化了。
- **搜索页解析两轮**：先试带 `video-title` 的结构，抠不到再退到裸
  `/album/<id>` 链接。第二轮噪声更多，但站点小改版时不至于一条都出不来。
- **`pyzipper` AES → 标准库 `zipfile`（不加密）。** 零依赖约束下没有 AES 选项，
  而写一个「有密码但密码没用」的包是骗人。所以：**不生成密码**，
  打一个明文 zip，并把「未加密」作为 `zip_warning` 一路带到结果里。
- **出站形状整个删掉。** 宿主只能返回文本，没有合并转发、没有媒体段、
  也没有「一条消息几个媒体」的限制 —— 那 100 行平台适配在 Jarvis 里没有对应物。
- **4 个工具**：`jm_detail` / `jm_search` / `jm_download` / `jm_status`。
  下载用 `asyncio.to_thread` 跑（`urllib` 是阻塞的，堵住事件循环的后果是
  所有帧都不回，内核会以为宿主死了）。
- **单张失败不中断整本**：一个分册 500 只记进 `errors`，用户宁可少一章。
- **`clean_after_send` 保留但不自动删**：原插件是「发送后」删，这里没有发送动作，
  删了用户就拿不到文件。改成「下次下载同一本时先清空旧目录」，并在结果里
  `clean_note` 说明。

## 缺什么

| 缺口 | 原因 |
| --- | --- |
| 投递（把 zip / 封面发给用户） | 工具结果只进模型上下文。结果里带 `"delivery": "unsupported"` 与一句人话说明 |
| AES 加密 zip | 标准库 `zipfile` 不能写加密包，零依赖约束下没有替代 |
| 镜像域名自动探测 | 依赖 jmcomic 的算法；改成三个显式配置的地址 |
| socks5 代理 | 标准库 `urllib` 的 `ProxyHandler` 只支持 http/https |

## 配置

```toml
[config]
enabled = true            # 总开关（原插件同名）
max_search = 10           # 搜索最多显示条数
clean_after_send = true   # 见「缺什么」一节的说明
proxy = ""                # 只有 http/https 生效
work_dir = ""             # 留空 = <插件目录>/data/downloads
api_base = "https://www.cdnutc.club"
web_base = "https://www.cdnutc.club"
img_base = "https://cdn-msp.cdnutc.club"
timeout = 20
```

## 测试

61 条。`python -m unittest plugins.jm_downloader.test_main`

**不发任何真实外网请求**：

1. 本地 `http.server` 假装 JM 站点（详情 JSON / 分册 JSON / 图片字节 / 搜索 HTML），
   真跑 urllib → 解析 → 落盘 → 打包的完整链路；
2. `opener` 注入 + 假异常测错误分支。

覆盖：详情的 9 种字段形态（含 `title`/`author_name`/`photo_id` 等改名后的字段）、
搜索页两轮解析与去重、分册解析、zip 明文断言（`flag_bits & 0x1 == 0`）、
逐张下载与 `max_images`、单分册失败不中断、全失败、重下时清旧目录、
禁用态拦住所有工具、代理 handler 构建、32 MiB 读上限、以及「代码里不该出现
`Nodes(` / `MessageChain` / `call_action`」的静态断言。

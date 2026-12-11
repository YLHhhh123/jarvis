# txapi_status —— Uptime Kuma 状态页查询

> 由 `astrbot_plugin_txapi_status` v1.0.0（126 行）移植。

## 状态：`complete`

两个接口、分组聚合、24h 可用率、延迟格式化、分组过滤全都在。
唯一与原文的差异是删掉了私有兜底表（那是部署数据，不是功能）。

## 原插件做什么

把 Uptime Kuma 的状态页读成人话。一条 `/天絮状态` 指令拉两个公开接口：

```
GET <api_base>/api/status-page/<slug>            监控项清单（分组 + 名称）
GET <api_base>/api/status-page/heartbeat/<slug>  心跳、延迟、24h 可用率
```

按 `publicGroupList` 的分组聚合，每项一行：

```
🟢 公益站-Cloudflare Tunnel | 正常 | 24h可用 99.9% | 延迟 120ms
```

支持传一个分组名做模糊过滤。

## AstrBot 的什么机制迫使它那样实现

| 现象 | AstrBot 的原因 |
| --- | --- |
| 只有聊天指令，不是 llm_tool | `@filter.command("天絮状态", alias={...})` + `yield event.plain_result(...)`，模型无法自己调 |
| 先去 `/api/status-page/<slug>` 建 `id → (分组名, 名字)` 映射 | `heartbeat` 接口的 `heartbeatList` 只用 id 做键，不带名字 |
| 拉不到清单就用 8 条硬编码兜底（`2: 公益站-Cloudflare Tunnel` 之类） | 「拉不到也别崩」的本能兜底。但那 8 条是**这一个部署**的监控项，换站点就是错的 |
| `aiohttp` 直接 import | 它是 AstrBot 的依赖，插件的 `requirements.txt` 里没写 |
| `ClientError` / `except Exception` 两级捕获 | 把「请求失败」和「解析失败」分成两条人话 |

## 在 Jarvis 里换成什么

- **`aiohttp` → `urllib.request`。** 宿主零第三方依赖。
- **两个工具**：`txapi_status`（带可选 `group` 过滤）、`txapi_groups`
  （列出有哪些分组，让模型知道 `group` 能填什么）。
- **硬编码兜底表删掉，换成显式降级。** 清单接口挂了但心跳正常时：
  仍然出报告，用「监控项 #2」当名字，并带上 `degraded: true` 与
  `warning: "拿不到监控项清单，无法把 id 映射成名字"`。
  这比编一个可能错的名字诚实。
- **`id` 一律用字符串键。** 原实现用 int 建表、查的时候 `str(mid)`，
  中间多一次转换容易漏；`heartbeatList` 的 JSON 键本来就是字符串。
- **格式与原插件逐字一致**（`▎分组`、图标、`|` 分隔、`24h可用`）。
  用户看惯了那个形状，改样式没有收益。
- **响应体 1 MiB 上限**、超时传给 `urlopen(timeout=)`、
  `HTTPError` 必须 `close()`（它继承自 `tempfile._TemporaryFileWrapper`，
  不关会漏 socket 并在 GC 时打 ResourceWarning）。

## 缺什么

没有能力缺口。与原文的唯一差异是兜底表。

> 为什么删：`2: 公益站-Cloudflare Tunnel`、`13: 公益站-HK节点1-Cloudflare`
> 这些是原作者那个实例的监控项 id。通用移植里照搬，会让别人的实例显示一堆
> 不存在的监控项 —— 比「诚实地说拿不到名字」更糟。

## 配置

```toml
[config]
api_base = "https://uptime001.087654.xyz"   # 状态页根地址，末尾斜杠会被去掉
slug = "txapi4-2"                            # 状态页 slug
timeout = 20                                 # 单次请求超时（秒）
```

## 测试

43 条。`python -m unittest plugins.txapi_status.test_main`

**不发任何外部请求**，两条路子都用上：

1. 本地 `http.server` 起假 Kuma（真跑 urllib → 解析 → 渲染整条链）；
2. `mock.patch` 掉 `urllib.request.urlopen` 测错误分支（404/500/连不上/
   超时/非 JSON/非 UTF-8/超大响应）。

覆盖：`fmt_ping` 五个分支、状态码映射、清单解析的坏形状、
行拼接、分组过滤与过滤未命中、清单挂但心跳正常的降级、
心跳挂则整体失败、空状态页、User-Agent、超时透传、响应体上限。

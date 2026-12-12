# `disaster_warning` — 多数据源灾害预警

> 由 `astrbot_plugin_disaster_warning` v4.x 移植。
> 原插件 **29,403 行 / 209 个 py 文件**。
> 移植版 **5,264 行 / 8 个文件**（其中测试 1,548 行）。

## 一、原插件解决什么问题

订阅 18 条数据通道，把地震 / 海啸 / 气象预警按统一格式推到群里。六件事：

1. **接** —— 4 个提供方家族（`fan_studio` / `p2p` / `wolfx` / `global_quake`）的
   **WebSocket 长连接**；
2. **解** —— 15 个解析器把各家载荷转成统一领域事件；
3. **去重** —— 指纹 + 报次 + 时间窗口，避免一条地震推 4 遍（4 个源都在报）；
4. **融合** —— 同一地震的多源合并（主源优先、次源补空）；
5. **格式化** —— 6 个展示器按 `text_presenter_key` 分派；
6. **推送 + 统计 + WebUI** —— 直接调平台 API，配 100KB+ 的管理面板。

## 二、AstrBot 的什么机制迫使它那样实现

| 机制 | 逼出来的写法 |
| --- | --- |
| 插件是 `Star` 子类，有 `initialize()` 可起后台任务 | `core/network/websocket/` 6 个模块管长连接（重连、pong 超时、多路复用路由 `source_message_router` 21KB） |
| `AstrBotConfig` + WebUI | 32KB 的 `_conf_schema.json`，19 个源各一组、五层嵌套 |
| `event.call_action` 直发群 | `push_execution_service`（19KB）+ `message_build_service`（23KB） |
| 有 `plugin_logger` 与 `is_event_linked=True` | 日志全链路带事件关联 |
| 依赖 protobuf / 浏览器 | `websocket_message_pb2`、`browser_manager`（33KB，为地图渲染） |
| 无统一错误类型 | 每个 service 各自 `try/except` 后返回 `None` |

## 三、Jarvis 里换成什么

| 原实现 | 这里 | 说明 |
| --- | --- | --- |
| WebSocket 长连接（6 模块） | **HTTP 轮询**（`polling.Poller`） | 8/18 源有公开 HTTP 端点 |
| `SourceEntry` 40 字段 | `sources.SourceEntry`（只留解析用字段） | WS 路由字段整块删掉 |
| `BaseParser` + 15 子类 | `parsers.py` 15 个**纯函数** | 无 `self`，可离线测 |
| `EventEnvelope` + `EventIdentity` | `events.AlarmEvent` 一个类 | 三种灾种共用，`event_type` 分支 |
| `EventDeduplicationService` | `events.Deduplicator` | **判定链逐条对齐**（含 USGS 状态升级） |
| `cenc_fusion_service`（11KB） | `events.merge_same_quake` | 简化版：主源优先、次源补空 |
| 6 个展示器 | `formatting.py` 分支函数 | 三块常量（烈度 emoji / 深度 / 坐标）**逐条照抄** |
| 后台定时推送 | `poll_once()` + `@tool` | 需内核 cron 定期调用 |
| `plugin_logger` 的 1 小时日志节流 | **不搬** | 那是日志去噪，不是业务逻辑 |

## 四、三层移植策略的实际执行结果

### 第一层：必须完整 —— **做到了**

**数据源适配器（15 个解析器，每个一个纯函数）**：

| 解析器 | 源 | 判定条件（原实现的 `_parse_data` 门槛） | 保留的特殊逻辑 |
| --- | --- | --- | --- |
| `parse_china_eew` | `cea_fanstudio` / `cea_pr_fanstudio` | 必须有 `epiIntensity` | 报次归一化为正整数 |
| `parse_china_eew_wolfx` | `cea_wolfx` | `type` 匹配 + 单条或 `No*` 列表 | 列表取首个有效项 |
| `parse_taiwan_eew` | `cwa_fanstudio` / `cwa_wolfx` | 有 `epiIntensity`/`maxIntensity`/`eventId` 之一 | `maxIntensity` 优先、`locationDesc` 拼影响区域、**稳定回退 id** |
| `parse_taiwan_report` | `cwa_fanstudio_report` | 有 `magnitude` 或 `eventId`，且**没有** `epiIntensity` | 同上回退 id |
| `parse_japan_eew` | `jma_fanstudio` / `jma_wolfx` | `epiIntensity` 或 `infoTypeName` | **取消报丢弃**、震度用 `parse_jma_cwa_scale` |
| `parse_japan_eew_p2p` | `jma_p2p` | `code == 556` | P2P 震度 10 倍整数换算、报次留空（语义不同） |
| `parse_japan_report` | `jma_p2p_info` | `code == 551` | P2P 震度换算 |
| `parse_japan_report_wolfx` | `jma_wolfx_info` | `No*` 列表 | 取首个 |
| `parse_china_report` | `cenc_fanstudio` | 必须有 `infoTypeName` + `eventId` | **震级/深度在解析阶段 round 到 1 位** |
| `parse_china_report_wolfx` | `cenc_wolfx` | `type == cenc_eqlist` 或 `No*` | **7 级 event_id 回退链** |
| `parse_global_quake` | `global_quake` | JSON + `type` 匹配 | 罗马数字烈度换算；**protobuf 分支不搬** |
| `parse_usgs_report` | `usgs_fanstudio` | 5 个必填字段全在 | `status`（automatic/reviewed）进 `info_type` |
| `parse_china_tsunami` | `china_tsunami_fanstudio` | 能归纳出 title | **4 种时间键兼容序**、level→title 归纳、回退 id |
| `parse_japan_tsunami` | `jma_tsunami_p2p` | `code == 552` | 取消标记、地区列表 |
| `parse_weather` | `china_weather_fanstudio` | title/headline/description 不全空 | **心跳过滤**、**id 尾部解发布时间** |

**统一预警模型**（`events.AlarmEvent`）：`{source_id, event_type, event_id,
occurred_at, published_at, report_num, is_final, is_cancelled, title, place_name,
headline, province, latitude, longitude, magnitude, depth, intensity, scale, level,
info_type, aliases, notes}` —— `to_dict()` **纯 JSON 可序列化**。

**去重**（`events.Deduplicator`）：判定链**逐条对齐**原 `should_push_event`：

1. 非地震 → 直接放行
2. 指纹命中 + 同源 + 窗口内：
   - 新报次 → 放行
   - 最终报升级（非最终→最终）→ 放行
   - **USGS `automatic` → `reviewed`** → 放行
   - 否则拦下
3. 指纹命中但不同源 → 放行（留给融合）
4. 指纹未命中 → 记录并放行

**指纹**（`events.fingerprint`）：有稳定 id → `"<前缀>_<id>"`；没有 → 经纬度网格
+ 震级网格 + 分钟时间戳 `"31.230,121.470,4.5,202601010400"`；经纬度缺失 →
`"unknown_location"`。网格公式 `round(v * (111/tol)) / (111/tol)` **逐字照抄**。

**格式化**（`formatting.py`）：三块常量逻辑照抄 ——

- **烈度 emoji**：中国 MII 六档 vs 日台 shindo 七档（两套刻度），预警用圆圈、
  测定用方块，**共 4 套 7 元素映射**；
- **深度**：0 → 「极浅」，整数不带小数点；
- **坐标**：带半球标识。

### 第二层：尽量保留 —— **做到了**

| 项 | 原插件 | 这里 |
| --- | --- | --- |
| 心跳过滤 | `_is_heartbeat_message`（坐标 0,0 / 关键字段过半空 + 30 秒节流） | 同，做成 `HeartbeatFilter` 类（节流状态要跨调用） |
| 载荷解包 | `_extract_data`（`Data` / `data` / 裸对象） | `unwrap()`，三种顺序照抄 |
| 时间解析 | `TimeConverter.parse_datetime`（9 种格式 + 秒/毫秒判断） | `parse_time`，9 种格式照抄 |
| 时区补全 | `ensure_aware_datetime` + `infer_source_timezone` | `ensure_utc(value, default_tz)` —— naive 时间按源时区解释 |
| 震度换算 | `ScaleConverter`（4 个方法） | 逐条照抄：`parse_jma_cwa_scale` / `format_jma_cwa_scale` / `convert_roman_intensity` / P2P 映射表 |
| 数值安全转换 | `safe_float_convert` | `safe_float` / `safe_int` |
| 融合分组 | `fusion_group` / `fusion_role` 字段 | 保留，`merge_same_quake` 用它选主源 |
| 优先级 | `priority` | 保留，融合排序用 |
| 机构名 | `institution_*` 三字段 | 保留，格式化头部用 |

### 第三层：明确放弃 —— **逐项列清**

| 放弃的东西 | 行数/大小 | 为什么 |
| --- | --- | --- |
| `core/network/websocket/`（6 模块） | 约 8,000 行 | Jarvis 插件不能常驻长连接。改 HTTP 轮询，**10 个 WS-only 源取不到数**（如实列进 `ws_only`） |
| `global_quake` 的 protobuf 分支 | 5.4KB 生成代码 + protobuf 运行时 | 零依赖约束；JSON 分支保留 |
| `core/message/runtime/browser_manager.py` | 33KB | 为地图/图片渲染起浏览器。零依赖做不到 |
| `core/storage/database_manager.py` | 46KB | SQLite 持久化（历史归档、统计落库）。插件默认无状态 |
| `core/storage/` 其余（备份/会话配置/统计） | 约 60KB | 同上 |
| `core/services/telemetry/` | 20KB | 遥测上报。Jarvis 侧没有接收端 |
| `core/message/presenters/` 的图片/地图分支 | 约 20KB | 只保留文本格式化 |
| `admin/` + `web_server.py` | 100KB+ | WebUI。Jarvis 有自己的 Web |
| `core/services/config/config_validation_service.py` | 34KB | 原 `_conf_schema.json` 的校验器；这里 `load_config` 逐项强转就够了 |
| `plugin/commands/`（两个 24/28KB 的命令服务） | 52KB | 原插件有 20+ 个 `/disaster_*` 管理命令；这里收成 6 个工具 |
| 日志节流（`_should_log_warning`） | 30 行 | Jarvis 侧没有 `plugin_logger`；这是日志去噪不是业务 |
| `core/message/message_logger.py` | 15KB | 消息日志落盘 |
| `simulation_service`（12KB） | 12KB | 「模拟地震」测试命令；测试由单元测试覆盖，不需要运行时模拟器 |

**删掉的 40 字段里的 22 个**（`connection_handler` / `payload_signatures` /
`payload_exclusions` / `payload_predicates` / `provider_message_types` /
`dispatch_family` / `metadata` / `connection_group` / `connection_data_source` …）：
它们全是为「一条多路复用 WS 流里按载荷特征判别消息类型」服务的。HTTP 轮询下
每个源自己的端点就说清了它是什么，这套判别整块失去意义。

## 五、调度：`poll_once()` 与内核 cron

原插件在 `initialize()` 里起 WS 与后台定时任务。Jarvis 插件**不能常驻**，所以：

```python
plugin = DisasterWarningPlugin(config)
plugin.poll_once()      # 同步，返回 {"ok": true, "events": [...], "text": "..."}
```

`disaster_poll` 工具也走同一条路径。**README 与 `plugin.toml` 都写清了：需要内核
`cron.rs` 定期调用 `disaster_poll`**（建议 60–120 秒一次，因为去重窗口默认 1 分钟）。

返回值里的关键字段：

| 字段 | 含义 |
| --- | --- |
| `sources_polled` / `sources_failed` | 这次真正轮询了几个源 / 几个失败 |
| `raw_events` | 解析出的原始事件数 |
| `after_dedup` | 去重后 |
| `after_fusion` | 融合后（最终要发的） |
| `truncated` | 被 `max_events` 截掉几条 |
| `ws_only` | **这次取不到数的源清单**（如实报，不静默跳过） |
| `failures[]` | 每个失败源的 `error` / `error_kind` |
| `text` | 可直接发送的文本 |

## 六、HTTP 轮询能覆盖哪些源

**8 个有公开 HTTP 端点**（默认全开）：

| 源 | 端点 |
| --- | --- |
| `cea_wolfx` | `ws-api.wolfx.jp/cenc_eew.json` |
| `cwa_wolfx` | `ws-api.wolfx.jp/cwa_eew.json` |
| `jma_wolfx` | `ws-api.wolfx.jp/jma_eew.json` |
| `cenc_wolfx` | `ws-api.wolfx.jp/cenc_eqlist.json` |
| `jma_wolfx_info` | `ws-api.wolfx.jp/jma_eqlist.json` |
| `jma_p2p` | `api.p2pquake.net/v2/history?codes=556` |
| `jma_p2p_info` | `api.p2pquake.net/v2/history?codes=551` |
| `jma_tsunami_p2p` | `api.p2pquake.net/v2/history?codes=552` |

**10 个只能走 WebSocket**（`plugin.toml` 里默认 `false`）：`cea_fanstudio`、
`cea_pr_fanstudio`、`cwa_fanstudio`、`cwa_fanstudio_report`、`jma_fanstudio`、
`cenc_fanstudio`、`usgs_fanstudio`、`china_tsunami_fanstudio`、
`china_weather_fanstudio`、`global_quake`。

**这 10 个的解析器是完整的**（`disaster_parse` 工具可以离线验证），只是取数通道
缺。要接上需要宿主提供一个 WS 客户端或代理端点 —— 那是宿主的活，不是插件的。

> 注意：`usgs_fanstudio` 与 `china_weather_fanstudio` 的**解析逻辑**完整保留，
> 且 USGS 的「automatic → reviewed」状态升级规则在去重里生效 —— 一旦有了取数
> 通道，这部分立刻能用。

## 七、工具面（6 个）

| 工具 | 作用 |
| --- | --- |
| `disaster_poll` | 轮询 + 去重 + 融合 + 格式化（**供 cron 调用**） |
| `disaster_sources` | 列出 18 个源：类型、优先级、能否 HTTP、是否启用 |
| `disaster_parse` | **离线**把一段原始载荷按指定源解析成事件（调试数据源用） |
| `disaster_format` | 把事件结构重新格式化（调试展示器用） |
| `disaster_dedup_reset` | 清空去重状态 |
| `disaster_stats` | 轮询统计 / 去重统计 / 融合分组 / 缺哪些动作 |

**没有钩子**：原插件是后台定时推送，不是「每轮对话跑一次」。

## 八、平台动作缺口

| 想做的事 | 动作名 | 现状 |
| --- | --- | --- |
| 推文本预警 | `message.send_text` | ✅ 在目录里，`_push()` 真的会发 |
| 推送带地图/图片的卡片 | `message.send_image` | ✅ 在目录里（收 URL / 本地路径 / 原始字节）—— 但**图片本身没生成**（渲染器属于第三层放弃项），所以当前路径不发图 |
| 导出 PDF / 文件报告 | `message.send_file` | ✅ 在目录里 —— 同样受「不生成文件」限制 |

`plugin._push()` 在缺 `message.send_text` 时返回
`PlatformCapabilityMissing.to_dict()`，**不假装成功**。

## 九、测试

```bash
cd adapters/plugin-host-py
python -m unittest plugins.disaster_warning.test_main -v
```

**151 条**，不连外网（轮询层注入假 HTTP；需要真 HTTP 语义时起 127.0.0.1）：

| 组 | 覆盖 |
| --- | --- |
| `SourceCatalogTests` (8) | 18 个源、5 个机构全在、四种类型的计数、**每个源的 parser_name 都已注册**、HTTP/WS 划分、查表、指纹前缀回退、`is_earthquake` 语义、融合分组排序 |
| `ConversionTests` (7) | 时间 5 种形态 + 布尔拒绝、**naive 时间按源时区补全**（北京/东京）、时区兜底、数值转换、震度解析 8 种、震度格式化 6 种、罗马数字 |
| `ChinaEewTests` (5) | EEW 解析、缺 `epiIntensity` 拒绝、`Data`/`data` 包装、空载荷、Wolfx 形态与类型拒绝 |
| `ChinaReportTests` (5) | 震级/深度 round、双字段门槛、Wolfx 列表取 No1、**7 级 event_id 回退链**、错误 type 拒绝 |
| `TaiwanTests` (6) | EEW 震度、`epiIntensity` 回退、**稳定回退 id（两次一致）**、非 EEW 拒绝、测定报告拒绝 EEW、**测定接受 maxIntensity** |
| `JapanTests` (9) | EEW 解析、取消报丢弃、门槛、P2P EEW、错误 code、**P2P 震度 8 档映射**、P2P 测定、Wolfx 列表 |
| `GlobalTests` (5) | USGS round、5 个必填逐个缺失、Global Quake JSON、**bytes 拒绝**、removal 丢弃 |
| `TsunamiTests` (6) | 中国海啸、title 三种归纳、无 title 丢弃、回退 id、日本海啸、取消 |
| `WeatherTests` (4) | 气象解析、**id 尾部解发布时间**、坏 id 回退、全空丢弃 |
| `HeartbeatTests` (6) | 零坐标、正常坐标、关键字段过半空、**节流抑制重复**、节流过期、reset |
| `FingerprintTests` (4) | 稳定 id 前缀、无 id 网格形、`unknown_location`、**网格边界行为（同格合并 / 跨格分开）** |
| `DeduplicatorTests` (12) | 首次放行、同报拦下、新报放行、最终报升级、**USGS automatic→reviewed**、反向拦下、**不同源放行**、窗口过期、非地震直通、缺字段拒绝、purge、stats |
| `FusionTests` (4) | 单条不变、两源合并主源赢、次源补空、不同指纹不合并 |
| `FormattingTests` (19) | **烈度 emoji 4 套映射**（中国/日台/P2P/预警vs测定）、深度三种、坐标三向、预警含报次、测定无报次、shindo 源、magnitude 源、取消报、海啸、气象、批量空/带头、摘要、源清单、CJK 截断 |
| `PollerTests` (11) | 成功、HTTP 错、**重试后成功**、传输错、坏 JSON、空 body、**p2p 数组展开**、**单条解析错隔离**、启用过滤、WS-only 列出、stats |
| `LiveHttpTests` (2) | 真 http.server 成功、**非 2xx 返回状态码而不抛** |
| `PluginToolTests` (30) | 6 工具注册、源清单、端到端 poll、**二次 poll 去重**、ws_only 上报、多源融合、插件关闭、warning_only、截断、失败上报、parse 工具（正常/JSON 串/坏 JSON/未知源/空/不匹配）、format 工具（正常/坏参数×2）、去重重置、stats、push 三种缺口 + 成功、配置强转、源列表解析、清单一致 |
| `ManifestConfigTests` (2) | **清单里的 `source_*` 键与目录完全一致**、HTTP 源默认开 / WS 源默认关 |

## 十、坑（移植过程中真踩到的）

1. **`EventEnvelope` 的三层模型不适合压成一层**。原 `identity` + `event` + `payload`
   三层分开是为了「谁 / 发生了什么 / 原始数据」各司其职，但 30 多个模块直接摸
   `envelope.event.metadata`，于是三层反而成了负担。压成 `AlarmEvent` 一个类后，
   `to_dict()` 一处生成对外结构。
2. **心跳过滤必须有节流**。原实现为什么要 30 秒窗口？因为同一条空包会连续来
   十几次，每次都判一次就要打十条 debug 日志。把节流去掉后测试跑得通，
   但生产上日志会爆 —— 所以做成 `HeartbeatFilter` 类，状态挂在实例上。
3. **台湾测定报告**也带** `maxIntensity`**。原 `taiwan_earthquake_parser` 的
   判定不能写成「有 maxIntensity 就是 EEW」—— 测定报告里的 `maxIntensity` 是
   **实测**最大震度，EEW 里的 `epiIntensity` 才是**预估**。区分靠 `epiIntensity`
   的有无。
4. **P2P 的震度是 10 倍整数**。`maxScale: 45` 表示 5弱，不是 45。`convert_p2p_scale`
   的映射表（`-1/0/10/20/30/40/45/46/50/55/60/70`）必须逐字照抄，凭直觉写
   `value/10` 会得到 4.5 但 46 会错（应该是 4.6 而不是 4.6→5弱）。
5. **网格指纹的边界**。`round(v * 111/tol) / (111/tol)` 是**网格哈希**：跨网格
   边界的两点即使相距 1 km 也会分到两个指纹。这是「无稳定 id 时用位置聚类」的
   固有代价，原实现也有。测试里显式记录了这个行为（`test_grid_boundary_splits`），
   免得以后有人当 bug「修」掉 —— 修掉它会让不同地震被误合并。
6. **`reset()` 要连统计一起清**。只清 `recent` 而留计数器，`disaster_dedup_reset`
   的 `after.passed` 会显示非 0，看起来像「没清干净」。
7. **注入 poller 时配置的源开关会被忽略**。原先写成「只有自己新建 poller 才设
   `enabled`」，于是测试里注入的 poller 仍然跑全部 8 个源 —— 配置形同虚设。
   改成**始终**按配置覆盖 `poller.enabled`。
8. **`urllib` 的非 2xx 必须返回状态码而不是抛**。`urlopen` 对 4xx/5xx 抛
   `HTTPError`，如果不接住就变成「所有失败长得一样」—— 429（该退避）与 404
   （该放弃）分不开。
9. **`gzip` 响应体**。`urllib` 不会自动解压，而 Wolfx 与 p2p 都可能回 gzip。
   请求头里显式发 `Accept-Encoding: identity`（`polling.urllib_call`），
   避免拿回二进制。
10. **`No1`/`No2` 列表的 `raw_count`**。Wolfx 的列表形状不是数组而是
    `{"No1": {...}, "No2": {...}}`，所以 `len(payload)` 会算上 `type` 键。
    要数 `No*` 前缀的键。

## 十一、状态

**complete** —— 第一层（15 个解析器 / 统一模型 / 去重 / 融合 / 格式化）、
第二层（心跳 / 解包 / 时间 / 震度 / 数值 / 融合分组 / 优先级 / 机构名）全部实现，
151 条测试覆盖。

**partial** —— **10 个 WS-only 源取不到数**（解析器完整，缺取数通道）、
图片/地图渲染、WebUI、SQLite 归档、遥测。

`poll_once()` 对每个 WS-only 源都在返回值的 `ws_only` 里点名 ——
「这次为什么没收到日本 EEW」能一眼答出来，不是静默少几条。

# 前端续开发任务说明

> 用途：把这个文件整段贴给新会话，让子代理继续做前端
> 项目：`A:\DSH\nexus`
> 前端位置：`A:\DSH\nexus\web\`
> 最后更新：2026-12-05（第三轮：适配器注册表 → 连线图显示真实在线状态）

---

## 〇之前、第三轮已做完的事（2026-12-05）

### 后端（`crates/jarvis`）

| 改动 | 位置 | 说明 |
|---|---|---|
| **`adapter_registry.rs`（新文件）** | `crates/jarvis/src/` | `AdapterRegistration` / `AdapterSummary` / `AdapterRegistry` / `Clock` trait。阈值 90 秒、建议心跳 30 秒、清理 15 秒，全部是 `pub const`。**时钟可注入**（`ManualClock`），所以「90 秒后过期」这条测试不需要真等。 |
| **3 个端点** | `server_mode.rs` | `POST /v1/adapter/register`（幂等 upsert，就是心跳）/ `GET /v1/adapters`（完整字段）/ `DELETE /v1/adapter/{id}`（幂等，不存在回 `removed:false`）。 |
| **`health.adapters`** | `server_mode.rs` | 恒为数组（空数组 = 注册表在但没人接）。只带精简字段，避免每 10 秒一轮的探活响应体膨胀。 |
| **后台 reaper** | `ingress/mod.rs` | 独立 `tokio::spawn` + `interval(15s)`，与会话清理分开（两个 TTL 差一个数量级）。`list_live` 自己也过滤过期，所以 reaper 只负责「内存不攒死条目」。 |
| `BrainHandle` 加注册表 | `ingress/mod.rs` | 与 `sessions` 同级：两个入口看**同一张表**，否则「HTTP 侧注册的、REPL 报健康时看不见」。 |

新增测试 15 条（`adapter_registry::tests::*` 8 条 + `server_mode::tests::adapter_*` /
`health_adapters_*` / `adapters_expire_*` / `registry_is_shared_*` 7 条）。
**全量 `cargo test --workspace`：1266 既有 + 15 新增 = 1281 passed / 0 failed。**

### Python（`adapters/core`）

| 改动 | 位置 | 说明 |
|---|---|---|
| **`registrar.py`（新文件）** | `jarvis_adapter/` | `AdapterRegistrar`：报到 + 心跳 + 下线。**注册失败只 warn 不抛**（Nexus 可能没起）。间隔优先用服务端回的值。`sleep` / `retry_sleep` / `clock` 都可注入。 |
| 传输层 | `transport.py` | `HttpTransport` 分派三条 `/v1/adapter*` 路径；`StdioTransport` 明确拒绝（stdio 没有注册表，不静默成功）。 |
| `BrainClient` | `brain.py` | `register_adapter` / `unregister_adapter` / `list_adapters`。**不重试**（下一轮心跳就是重试）。 |
| 接线 | `main.py` | `_run()` 在 `manager.start_all()` **之后**起 registrar —— 只有真的起来了的插件才该报「在线」。收尾时**先 unregister 再 stop_all**。`_total_active_sessions` 从各管线求和。 |
| `PipelineBinder.pipelines()` | `pipeline.py` | 返回快照 list（视图在遍历期间被改会抛 `RuntimeError`）。 |

新增测试 21 条（`tests/test_registrar.py`）。
**全量 `pytest tests/`：1239 既有 + 21 新增 = 1260 passed。**

---

## 〇、第二轮已做完的事（2026-12-05）

### 后端（`crates/jarvis`）

| 改动 | 位置 | 说明 |
|---|---|---|
| **`GET /v1/session/{id}`** | `server_mode.rs` | 缺口 1 已修。路由改成 `get(handle_session_info).delete(handle_clear)`。不存在的会话回 **`200 + exists:false`**（不是 404，口径与 DELETE 的 `cleared:0` 一致）。查询**不创建**会话（`Sessions::peek` 与 `get_or_create` 分开）。会顺带查一次 `anon:{id}` —— OpenAI 兼容层的会话带 key 命名空间前缀，命中时把真实 id 回报出来。 |
| **`health.exec_shells`** | `ingress/mod.rs` + `server_mode.rs` | 缺口 2 已修。从**真的连着的执行部**读 `capabilities().shells`，不从配置抄（`ExecSource::Endpoint` 形态下本进程根本不生成 exec 参数）。空列表时键不出现。 |
| **SSE 收尾帧带 `jarvis`** | `openai_compat.rs` | 缺口 4 已修。`stream_meta()` 由**非流式与流式共用**，两条路键集合一致。收尾帧带 `executed` / `elapsed_ms` / `session_id`，以及只在真的发生时才出现的 `task_id` / `stages` / `delegations` / `transcription`。`stages` 是执行部逐帧上报的真实 `TaskStage` + `StageStatus` + `elapsed_ms`。 |
| `HealthInfo` 加 `exec_shells` | `ingress/mod.rs` | 唯一口径在 `BrainHandle::health()`，HTTP 与其它入口报同一份。 |

新增测试 8 条（`server_mode::tests::session_info_*` / `session_path_serves_both_get_and_delete`
+ `openai_compat::tests::stream_final_frame_carries_jarvis_ext` /
`stream_meta_reports_task_and_stages_when_executed` /
`non_stream_response_carries_stage_fields`）。
**全量 `cargo test --workspace`：1266 passed / 0 failed。**（1241 既有 + 25 配置 API 新增）

### 前端（`web/src`）

| 改动 | 位置 | 说明 |
|---|---|---|
| **指数退避重连** | `hooks/useHealth.ts` | P0-2。1s → 2s → 4s → 8s → 16s → 30s 封顶；成功立刻回 10s 固定轮询。暴露 `failures` / `nextRetryMs` 给界面。 |
| **离线重连文案** | `components/OfflineGate.tsx`、`App.tsx` | P0-3。「第 N 次失败，X 秒后重试」+ 倒计时，底部横幅同样显示。 |
| **会话检查器接真实 GET** | `console/SessionInspector.tsx` | P1-4。显示后端真实历史（每轮 user/assistant/时间/是否下发任务 + 可能的摘要段）；`exists:false` 时如实说「后端没有这个会话」并回落到本地记录；405/404 才走「后端版本旧」分支。 |
| **shells 显示真实值** | `flow/layerData.ts`、`console/HealthPanel.tsx` | P1-5。删掉写死的 `cmd · powershell`；缺键显示「未上报」。 |
| **消息耗时 / 阶段 / 已下发** | `chat/MessageList.tsx`、`state/JarvisContext.tsx` | P1-6。`elapsedMs` / `executed` / `stages` 全部来自收尾帧，旧版后端不发时留 undefined（不显示、不编）。 |
| **阶段时间线区分事实与观测** | `flow/StageTimeline.tsx` | 缺口 4 的前端落点。有 `stages` → 标「执行部上报」，每格显示终态 + 耗时 + detail；无 `stages` → 标「前端观测」。未知阶段名如实列出。 |
| **连线图空状态「未知」** | `flow/FlowCanvas.tsx`、`flow/layerData.ts` | P2-7。后端没起时节点显示「未知 · 后端未连接」，状态点改空心圈（不再灰掉）。 |
| **窄屏整体等比缩小** | `flow/FlowCanvas.tsx`、`flow/FlowPage.tsx`、`flow/NodeDetail.tsx` | P2-8。画布比三节点横排所需宽度窄时套一层 `scale()`，节点与连线保持同一套逻辑坐标；缩放系数进拖拽坐标换算。390px 宽实测 40%，三个节点都在可视区内。 |
| 修掉 3 个顺手发现的缺陷 | `ConsolePage.tsx`（`QuickTest` 写死 `streaming={false}`）、`LogPanel.tsx`（窄屏表格溢出）、`JarvisContext.tsx`（时间线混两套时钟产生负数耗时 / `RunStage` 取第一帧永远显示「进行中」） | 第三个是本轮自己引入的：传输层里程碑与后端阶段来自两个时钟，混在一条时间线上会出现 `-67ms`；同名阶段多帧时要取**最后**一帧才是终态。 |

### 验证

```bash
# 后端（WSL，不要在服务器上跑）
wsl -d Ubuntu -- bash -lc 'cd /mnt/a/DSH/nexus && cargo test --workspace'
# 1266 passed / 0 failed

# 前端
cd A:\DSH\nexus\web && npm run build     # 零 TS 错误，214 KB / gzip 67 KB

# 端到端（WSL，mock LLM 上游，不碰生产）
wsl -d Ubuntu -- bash /mnt/a/DSH/nexus/scripts/e2e-web-api.sh   # 12 项全过
wsl -d Ubuntu -- bash /mnt/a/DSH/nexus/scripts/live-up.sh      # 常驻 8787 + 18999，给前端连
```

`e2e-web-api.sh` 覆盖：health 带 `exec_shells`、不存在会话回 200、查询不创建会话、
真实历史、会话隔离、流式收尾帧带 `jarvis`、命名空间会话可查、非流式同形、
DELETE 仍可用、真下发任务时 `stages`/`task_id`/`executed` 都在、流式同样带 `stages`。

浏览器实测（Playwright，1440×900 + 390×800）：三个 Tab 可切、shells 显示 `sh · bash`、
发消息后时间线标「执行部上报」且每格是终态、会话检查器拿到 `anon:web-s-…` 的真实历史、
杀掉后端出现「第 3 次失败，4 秒后重试」、重起后**无需点重试自动恢复**、窄屏 40% 三节点都在。

---

## 一、当前状态

### 已完成（32 文件，约 3,200 行）

```
web/
├── index.html               vite.config.ts        （proxy /v1 → 127.0.0.1:8787）
├── package.json             tsconfig.json
├── tailwind.config.js       postcss.config.js
├── .gitignore               README.md
└── src/
    ├── main.tsx             13 行
    ├── App.tsx             161 行   顶栏 + 三部分切换 + 离线降级
    ├── api/
    │   ├── client.ts       472 行   fetch 封装 + SSE 解析 + 离线判定 + 日志
    │   └── types.ts        146 行
    ├── state/
    │   └── JarvisContext.tsx 368 行  会话/消息/阶段观测
    ├── hooks/
    │   ├── useHealth.ts     81 行   10s 轮询 /v1/health
    │   └── useApiLog.ts     14 行
    ├── lib/format.ts        55 行
    ├── styles/index.css     Tailwind + 字体 + 5 个 keyframes
    └── components/
        ├── OfflineGate.tsx   64 行
        ├── chat/             34 + 198 + 179 + 79 行
        ├── flow/            359 + 34 + 226 + 103 + 80 行
        └── console/          44 + 172 + 85 + 66 + 200 行
```

`npm run build` 通过，零 TS 错误，206 KB（gzip 64.6 KB）。

### 三个部分

**1. 对话**（`components/chat/`）
- 流式打字（SSE）
- 会话列表：新建 / 切换 / 删除
- 语音输入（MediaRecorder）+ 语音输出（喇叭按钮）
- Enter 发送、Shift+Enter 换行

**2. 连线图**（`components/flow/`）—— 核心视觉
- 三个节点：适配器 → 决策部 → 执行部
- SVG 贝塞尔连线 + 光点流动画（`stroke-dasharray` + `dashoffset`）
- 节点可拖拽（pointer 事件 + `setPointerCapture`）
- 点击节点展开详情（插件列表 + 状态）
- 阶段时间线：`Accept → Plan → Queue → Run → Verify → Done`

**3. 控制台**（`components/console/`）
- 健康面板：8 个字段逐个标「生效值 / 配置值」
- 请求日志：时间 / 方法 / 路径 / 状态 / 耗时
- 会话检查器
- 快速测试按钮

### 视觉方向（**必须保持**）

```
背景      #0a0a0c   近黑，不纯黑
面板      #121216
边框      rgba(255,255,255,0.06)   极淡
主文字    #e4e4e7
次文字    #71717a
强调色    #f59e0b   琥珀金（不用蓝）
成功      #34d399
警告      #fbbf24
错误      #f87171
```

**设计语言**：
1. 细线优于阴影（1px 边框，不用 `shadow-lg`）
2. 等宽字体做数据（`font-mono`）
3. 动效克制：只有连线光点和节点呼吸
4. 对话区像终端，不像微信

**不要做成 Material Design / Ant Design 那种后台。**

---

## 二、后端 API（只有这 11 个，已核实）

```
GET    /v1/health                  健康 + 生效值（含 exec_shells / adapters）
GET    /v1/models                  模型列表
POST   /v1/chat                    自定义对话
POST   /v1/chat/completions        OpenAI 兼容（SSE，收尾帧带 jarvis 扩展）
GET    /v1/session/{session_id}    查会话历史（第二轮新增）
DELETE /v1/session/{session_id}    清会话
POST   /v1/audio/transcriptions    语音转文字
POST   /v1/audio/speech            文字转语音
POST   /v1/adapter/register        适配器报到 / 心跳（第三轮新增）
GET    /v1/adapters                在线适配器列表（第三轮新增）
DELETE /v1/adapter/{adapter_id}    适配器下线（第三轮新增）
```

### `/v1/health` 真实字段（`server_mode.rs` 的 `HealthResponse`）

```json
{
  "ok": true,
  "version": "0.1.0",
  "model": "sensenova-6.8-flash-lite",
  "persona": "main",
  "recall_limit": 8,              // 可选，None 时不出现
  "recall_backend": "keyword",    // 可选
  "exec_max_concurrent": 4,       // 可选
  "exec_shells": ["sh", "bash"],  // 可选，执行部握手自报；没连上时不出现
  "team": "...",                  // 可选，None = 团队未启用
  "adapters": [                   // 第三轮新增。空数组 = 注册表在但没人接
    {
      "id": "qq-main",
      "platform": "qq",
      "display_name": "QQ 主号",
      "voice_input": true,
      "voice_output": true
    }
  ]
}
```

**注意**：`recall_limit` / `recall_backend` / `exec_max_concurrent` / `exec_shells` / `team`
都是 `#[serde(skip_serializing_if = "Option::is_none")]`，**可能整键不出现**。
前端必须处理「键不存在」，不能假设有值。

`adapters` 是**例外**：它恒为数组。空数组表达「注册表在，但此刻一个适配器都不在线」
（这与「键不存在 = 后端版本太旧、不支持注册表」是两件事，前端要分开处理）。
里面的字段是**精简版** —— 只有身份与语音能力，**没有** `last_seen_ms` /
`registered_at_ms` / `active_sessions`，因为 health 是每 10 秒一轮的探活，
塞全字段会让响应体随适配器数量线性膨胀。要完整字段走 `GET /v1/adapters`。

### `GET /v1/session/{id}` 的响应

```json
{
  "ok": true,
  "session_id": "anon:web-s-xxx",   // 后端真正用的 id（可能带命名空间前缀）
  "exists": true,                   // false = 后端没有这个会话（仍是 200）
  "turn_count": 2,
  "turns": [{ "user": "...", "assistant": "...", "at_ms": 1796472185543, "executed": true }],
  "summary": { "text": "...", "covered_turns": 5 },   // 可选，没做过摘要时不出现
  "last_active_ms": 1796472185543
}
```

### SSE 收尾帧的 `jarvis` 扩展

```
data: {"choices":[{"delta":{},"finish_reason":"stop","index":0}],
       "jarvis":{"executed":true,"elapsed_ms":9,"session_id":"anon:x",
                 "task_id":"...","stages":[{"stage":"RunStage","label":"执行",
                 "status":"ok","detail":"进程退出：code 0","elapsed_ms":2}]}}
data: [DONE]
```

`task_id` / `stages` / `delegations` / `transcription` **只在真的发生时出现**。
纯对话轮次（执行部没参与）一个都没有 —— 空数组会让前端误判成「有阶段但没内容」。


---

## 三、已知缺口（这是要继续做的）

### 缺口 1：`GET /v1/session/{id}` 后端没实现 —— **已修**

见「〇、第二轮」。路由改成 `get(..).delete(..)`，不存在的会话回 `200 + exists:false`，
查询不创建会话，会顺带查 `anon:{id}` 命名空间。

### 缺口 2：`health` 不回报执行部 `shells` —— **已修**

见「〇、第二轮」。`exec_shells` 从执行部握手自报读，前端不再写死。

### 缺口 3：`health` 不回报适配器状态 —— **已修（第三轮，注册表方案）**

见「三之一、适配器注册表」一节的完整说明。结论：按**思路 A** 落地，
适配器启动时向 Nexus 报到并维持心跳，`/v1/health` 与 `/v1/adapters`
都能读到真实清单。

### 缺口 4：阶段时间线是前端猜测 —— **已修（收尾帧方案）**

第二轮的做法**没有**在 SSE 里插 `event: stage` 自定义事件（那会污染 OpenAI 兼容接口），
而是把执行部真实上报的阶段序列挂在**收尾帧**的 `jarvis.stages` 上：

* 伪流式本来就先拿到完整回复再切帧发送，所以收尾帧带完整阶段序列不引入任何延迟；
* 标准 OpenAI 客户端会忽略顶层未知键，兼容性零影响；
* 前端时间线因此分成两种来源并在界面上标出来：**「执行部上报」**（有 `stages`）
  与 **「前端观测」**（纯对话轮次，执行部没参与，后端无阶段可报）。

**仍可继续做的**：一轮进行中的实时阶段推送。真要实时，得从执行部一路把
`Stage` 帧透到 SSE（`Orchestrator::collect` 现在只在结束时把 `trace` 交出来），
或者走 `/v1/chat` 自定义端点发 `event: stage`。这是独立的一件事。

### 缺口 5：`usage` 全 0 —— **仍未做**

`/v1/chat/completions` 的 `usage` 三个字段都是 0：决策部只留 `reply`，
拿不到上游的 token 计数。要真做，得让 `LlmClient` 把上游的 `usage` 带出来
一路传到 `TurnOutcome`。编一个数字比留 0 更容易误导按 token 计费的客户端，
所以现在保持 0。

---

## 三之一、适配器注册表：连线图节点怎么显示真实状态

> 后端已交付（第三轮）。这一节是前端要照着做的部分。

### 为什么需要心跳，而不是「注册一次永久有效」

适配器是**独立 Python 进程**，会崩、会被 `kill -9`、会被 OOM killer 挑中。
这些情况下它来不及调 `DELETE`，「注册后永久有效」的注册表就会永远显示
「在线」—— 而**显示一个已经死掉的适配器比显示「未知」更有害**：用户会
以为「发了没人回」是模型的问题，实际是进程根本不存在。

所以后端定的是「心跳 + 过期」：适配器每 30 秒报到一次，**90 秒**
没有心跳就从所有列表里消失。三个数字的关系：

| 参数 | 值 | 在哪定 |
|---|---|---|
| 心跳间隔 | 30 秒 | `adapter_registry::DEFAULT_HEARTBEAT_SECS` |
| 过期阈值 | 90 秒（= 3 个心跳周期，容忍连丢两次） | `adapter_registry::LIVENESS_TTL_MS` |
| 后台清理间隔 | 15 秒 | `adapter_registry::REAP_INTERVAL_SECS` |

两个参数都会在注册响应和 `GET /v1/adapters` 的响应里回给调用方
（`heartbeat_interval_secs` / `liveness_ttl_ms`），前端**不该写死**这两个数字。

### 前端要用的两个端点

**`GET /v1/adapters`** —— 连线图节点的主数据源（每 15~30 秒一轮就够）：

```json
{
  "ok": true,
  "count": 2,
  "liveness_ttl_ms": 90000,
  "heartbeat_interval_secs": 30,
  "adapters": [
    {
      "id": "qq-main",
      "platform": "qq",
      "display_name": "QQ 主号",
      "version": "2.0.0",
      "voice_input": true,
      "voice_output": true,
      "active_sessions": 3,
      "last_seen_ms": 1796472185543,
      "registered_at_ms": 1796470000000
    }
  ]
}
```

**`GET /v1/health` 的 `adapters`** —— 只要身份卡的场景用它（已经在 health 里，
不必多发一个请求）：

```json
"adapters": [{"id": "qq-main", "platform": "qq", "display_name": "QQ 主号",
              "voice_input": true, "voice_output": true}]
```

### 连线图节点怎么画

三层状态，**不要合并成一个布尔值**：

| 后端事实 | 节点显示 | 为什么这么分 |
|---|---|---|
| `adapters` 是空数组 `[]` | **「未接（0）」**，灰点 | 注册表在，但一个适配器都没报到。这是「配置写了 enabled 但进程没起」的典型形态。 |
| `adapters` 里有 N 条 | **「已接（N）」**，绿点；每个适配器一行 | 真实在线数，不是配置里写了几条。 |
| `adapters` 键**不存在** | **「未知 · 后端不支持注册表」**，空心圈 | 这是「后端版本旧」而不是「没接适配器」。两者对用户的意义完全不同：前者要升级，后者要启动进程。 |

**关键**：`[]` 与「键不存在」必须分开处理。混成一种，用户就分不清
「我忘了启适配器」和「我该升级后端」—— 那是两条完全不同的修复动作。

### 每个适配器那一行显示什么

- **主标签** `display_name`，副标签 `platform · v{version}`
- **语音能力**用两个小图标：`voice_input` → 收语音，`voice_output` → 发语音。
  两个字段是独立的 —— QQ 能发能收，某些平台只能收。
- **活跃会话** `active_sessions`：大于 0 时显示「N 个会话处理中」。
  它是**当前并发**，不是历史累计（历史累计只增不减，比不显示更误导）。
- **心跳年龄** `now_ms - last_seen_ms`：超过 `liveness_ttl_ms * 2/3`（即 60 秒）
  可以把点改成黄色并提示「心跳即将超时」。后端那边 90 秒就会把它从列表里删掉，
  所以这个黄点只是提前量，不是另一个状态。

**不要**用 `registered_at_ms` 画「在线时长」以外的任何东西 ——
它是**首次**注册时间，心跳不刷新它（`last_seen_ms` 才是心跳时间）。
两者混用会出现「在线时长一直不增长」或「每次心跳都重置」这种明显错误。

### 什么时候刷新

- **连线图可见时**：15~30 秒轮询 `GET /v1/adapters`。适配器的状态变化本来
  就以「90 秒过期」为粒度，比这更勤没有信息增益。
- **切到连线图 Tab 时**：立刻拉一次（用户刚看，要最新）。
- **`/v1/health` 已经带着 `adapters`**：如果 health 轮询（10 秒）已经在跑，
  直接用它的 `adapters` 画节点，**不必**再单独拉 `/v1/adapters`。
  只在用户点开某个适配器要看 `last_seen_ms` / `active_sessions` 时补一次全量。

### 明确不要做的

- **不要**把「配置里 `[adapters.X] enabled = true`」当作在线证据。
  那条配置只说明「启动时尝试过」，进程可能立刻崩了。
- **不要**在前端推算过期（比如自己拿 `last_seen_ms` 加 90 秒判死）。
  后端的 `list_live` 已经在过滤，前端再算一遍会出现两个不一致的真相。
- **不要**把 `[]` 显示成「加载中」。`[]` 是一个**确定的结论**（没人接），
  与「还没拉到数据」是两件事。

---

## 四、如果要继续做，优先顺序

### P0：稳定性 —— **第二轮已全部做完**

1. ~~**`health` 键缺失的健壮性**~~ —— `HealthPanel` / `layerData` 对每个可选键
   都走「有值 / 未上报」两支；e2e 里 persona=none、team 缺键、exec_shells 缺键三种
   情况都测到了。
2. ~~**后端重启后自动重连**~~ —— 指数退避，实测「第 3 次失败，4 秒后重试」。
3. ~~**离线态的体验**~~ —— 倒计时 + 失败次数，实测重起后端**无需点重试自动恢复**。

### P1：功能补全 —— **第二轮已全部做完**

4. ~~**`GET /v1/session/{id}`**~~ —— 后端 + 前端都接了。
5. ~~**执行部 shells 显示真实值**~~ —— 后端 + 前端都接了。
6. ~~**消息的 token 消耗显示**~~ —— 做了 `elapsed_ms` / `executed` / `stages`。
   注意**没有**做 token 计数（见缺口 5，后端给不出真实值）。

### P2：视觉打磨 —— **7/8 已做完**

7. ~~**连线图的空状态**~~ —— 后端没起时显示「未知」，状态点改空心圈。
8. ~~**移动端适配**~~ —— 整体等比缩小，390px 实测 40% 三节点都在。
9. **深色/浅色切换**：现在只有深色。要不要加浅色？**我倾向不加**，
   深色是这个产品的调性。

### P3：可以不做

10. 配置编辑器（后端没有写配置的 API）
11. 插件市场（后端没有插件管理 API）
12. 多语言（中文够用）

### 下一轮可以挑的（按价值排）

1. **实时阶段推送**（缺口 4 的剩余部分）：一轮进行中就能看到阶段推进，
   而不是等收尾帧。价值高，但要动 `Orchestrator::collect` 与 SSE 分帧。
2. **适配器注册**（缺口 3）：`POST /v1/adapter/register` + 前端把「未接（0/5）」
   换成真实在线的平台。
3. **上游 token 计数**（缺口 5）：`usage` 真实化。
4. **拖拽位置持久化**：节点位置现在每次刷新回到默认布局，可以存 localStorage。

### 配置设置页：后端已交付（2026-12-05）

**状态：四个端点已实现并跑通**，交付文件 `crates/jarvis/src/config_api.rs`。
下面写的是**实测**的请求/响应形状（curl 实录），不是设计设想。

#### 四个端点

```
GET   /v1/config            读当前配置（敏感值脱敏）
GET   /v1/config/schema     可改字段元数据（30 个字段）
PATCH /v1/config            局部更新 → 校验 → 备份 → 原子写 → 热应用
POST  /v1/config/reload     从文件重载（不写文件）
```

**鉴权**：`[server.api_keys] keys` 非空时，四个端点全部要求
`Authorization: Bearer <key>` 或 `X-API-Key: <key>`，缺失/错误 → `401`。
空表 → 放行（与 OpenAI 兼容层同一判据，共用 `openai_compat::authorize_keys`）。

#### GET /v1/config 实测响应（节选）

```json
{
  "llm": {
    "base_url": "http://127.0.0.1:3000/v1",
    "model": "demo-model",
    "temperature": 0.699999988079071,
    "api_key": { "api_key_set": true, "api_key_preview": "...3456" }
  },
  "server": {
    "api_keys": { "keys_set": true, "count": 1 },
    "bind": "127.0.0.1:18900",
    "ingress": ["http"]
  },
  "config_path": "/tmp/cfgdemo/jarvis.toml"
}
```

**敏感值形状**：`api_key` 是**对象**，不是字符串 ——
`{ "<name>_set": bool, "<name>_preview": "...尾4位" }`。
key 短于 12 字符时 `_preview` 恒为 `null`（露尾 4 位等于露全部）。
`server.api_keys.keys` 整表替换成 `{keys_set, count}`，不逐条打码。

> **已设置**的口径包含环境变量：文件里 `api_key = ""` 但 `JARVIS_LLM_KEY`
> 有值时，`api_key_set` 仍是 `true`。前端不要据此提示「未配置」。

#### GET /v1/config/schema 实测响应

```json
{ "current": "demo-model", "label": "模型名", "path": "llm.model",
  "reload": "restart", "secret": false, "type": "string" }
{ "current": "...3456", "label": "对话 API Key", "path": "llm.api_key",
  "reload": "restart", "secret": true, "type": "string" }
{ "current": 3, "label": "单轮委派上限", "path": "team.max_delegations",
  "reload": "hot", "secret": false, "type": "integer" }
```

字段是 `path / type / label / secret / reload / current` —— **没有 `description`**
（最初设计里有，实现时去掉了：中文标签已经够用，多一个自由文本字段
没人维护就会变成谎话）。`type` 取值：`string` / `integer` / `number` / `bool` / `string_array`。

#### PATCH /v1/config 实测

```bash
curl -X PATCH http://127.0.0.1:18899/v1/config \
  -H "content-type: application/json" -d '{"team.max_delegations":9}'
```

```json
{
  "applied": ["team.max_delegations"],
  "needs_restart": [],
  "failed": [],
  "backup_path": "/tmp/cfgdemo/jarvis.toml.bak-20261205-132801-573804359",
  "config_path": "/tmp/cfgdemo/jarvis.toml"
}
```

三个列表互不重叠，合起来 = 本次请求改到的字段。状态码：

| 情况 | 状态码 |
|---|---|
| 成功 | 200（**不区分**是否全部热生效，看 `needs_restart`） |
| 未知字段 / 类型不符 / 语义越界（如 `temperature: 9.0`） | 400 |
| 请求体不是合法 JSON | 400 |
| 本进程没有配置文件（从内置默认启动） | 400 |
| 读写文件失败 | 500 |

**400 时文件一定没变**（校验在写之前）。`patch` 为空对象也是 400。

#### hot / restart 的真实清单

只有 **1 个**字段是 `hot`：

| 字段 | reload |
|---|---|
| `team.max_delegations` | **hot**（写进 `DelegationBudget` 的 `AtomicUsize`） |

其余 29 个全是 `restart`，包括 `llm.model` / `llm.base_url` / `llm.api_key` /
`logging.level` / `brain.fallback.*` / `exec.*` / `memory.*` / `server.bind`。

> **这里与最初的设计表不同，是刻意的。** 初版把 `llm.*`、`logging.level`、
> `brain.fallback.*` 标成 `hot`，实现时逐条核查运行时结构后发现全都做不到：
> `LlmClient` 的 `base_url`/`api_key`/`model` 是构造后的不可变字段、
> 被 `Arc` 装进 `Orchestrator.chat`，没有任何 setter；`OrchestratorConfig`
> （`[brain.fallback]` 的去处）装配期按值拷进去，只有只读 `config()`；
> tracing subscriber 用 `try_init` 装一次、没保留 reload handle。
> 标 `hot` 而实际没生效，用户会花两小时排查「为什么模型没变」。
> 所以表里写 `hot` 的字段，`apply_live` 一定动过运行时对象。

#### 写回会丢注释

`toml` crate 的 `Value` 不保留注释与空行，写回会把人工排版拍平。
因此每次写回**强制备份**到 `jarvis.toml.bak-<YYYYMMDD-HHMMSS>-<纳秒>`（UTC，
不含冒号 —— Windows 文件名不允许），路径放进响应 `backup_path`。

**UI 必须显示这条**：`backup_path` 要能点开/复制，并明确告知「注释会丢」。

#### 前端设计要求

1. **设置页作为第四个 Tab**（对话 / 连线图 / 控制台 / **设置**）
2. **按 `reload` 分组**：
   - `hot` 的字段一组，「改完立即生效」
   - `restart` 的字段另一组，「改完需重启服务」，视觉区分（琥珀金边框）
   - 现实是 `hot` 只有一项，所以设置页主体是 restart 组 —— 不要为了对称
     把 restart 的字段藏起来，那会让用户以为改完就生效了
3. **敏感字段**：`api_key_set: true` 时显示「已设置（...3456）」，
   用 `api_key_preview` 而不是自己拼 `••••`
4. **保存前确认**：PATCH 会写文件，要有明确提示
5. **显示 `backup_path`**：让用户知道改坏了能回退
6. **`config_path` 为 `null` 时禁用整个表单**：那种部署写不回去，PATCH 会 400

#### 视觉约定（不变）

```
背景 #0a0a0c   面板 #121216   边框 rgba(255,255,255,0.06)
主文字 #e4e4e7  次文字 #71717a  强调色 #f59e0b
```

设置页不引入 UI 组件库，Tailwind 手写。表单用细边框 + 等宽字体做值。


---

---

## 五、开发环境

```bash
# 1. 起后端（必须先起，前端要连）
cd A:\DSH\nexus
.\target-msvc\x86_64-pc-windows-msvc\debug\jarvis.exe serve --bind 127.0.0.1:8787

# 如果是首次，人格库可能是空的：
.\target-msvc\x86_64-pc-windows-msvc\debug\jarvis.exe persona import main deploy\personas\assistant.txt

# 2. 起前端
cd A:\DSH\nexus\web
npm install      # 首次
npm run dev      # http://localhost:5173

# 3. 构建验证
npm run build    # 必须零 TS 错误
```

**Vite 已配 proxy**：`/v1/*` → `http://127.0.0.1:8787`

---

## 六、代码约定

1. **不引入 UI 组件库**（MUI / AntD / shadcn 都不要）—— Tailwind 手写
2. **不引入画布库**（React Flow / xyflow 都不要）—— 3 个节点自己写 SVG
3. **不写自定义 CSS 文件** —— 除 `styles/index.css` 里的 Tailwind 指令和 keyframes
4. **数据用 `font-mono`**：session_id、耗时、路径、JSON
5. **中文界面**，不要 emoji 堆砌
6. **真实调用后端**，不写 mock
7. **后端没起时要体面**：不白屏、不报错堆栈

---

## 七、怎么验证

```bash
# 后端全量测试（**必须在 WSL 里跑**，不要碰真实服务器（只用 WSL））
wsl -d Ubuntu -- bash -lc 'cd /mnt/a/DSH/nexus && cargo test --workspace'
# 期望：1266 passed / 0 failed

# 端到端 API 验证（WSL，mock LLM 上游）
wsl -d Ubuntu -- bash /mnt/a/DSH/nexus/scripts/e2e-web-api.sh
# 期望：12 项全过，末尾「全部通过」

# 前端
cd A:\DSH\nexus\web
npm run build        # 零 TS 错误
npm run dev          # http://localhost:5173

# 想让前端连真后端：先在 WSL 里起一套（8787 + 18999 mock 上游）
wsl -d Ubuntu -- bash /mnt/a/DSH/nexus/scripts/live-up.sh
```

浏览器打开 `http://localhost:5173`，逐个检查：

- [ ] 三个 Tab 都能切换
- [ ] 连线图显示 `/v1/health` 的真实 model / persona / recall_backend
- [ ] 执行部节点 `shells` 显示**握手自报的真实值**（WSL 里是 `sh · bash`，Windows 上是 `cmd · powershell`）
- [ ] 拖拽节点，连线跟随
- [ ] 点节点展开详情
- [ ] 发消息能收到流式回复
- [ ] 发一句会下发任务的话（如「执行一下」），时间线标 **「执行部上报」**，
      每格是终态 + 耗时 + detail；纯对话轮次标「前端观测」
- [ ] 消息尾部显示耗时、「已下发任务」、阶段小标签
- [ ] 控制台 → 会话检查器 → 查询：拿到后端真实历史，id 带 `anon:` 前缀
- [ ] 控制台能看到请求日志
- [ ] 杀掉后端 → 显示「后端未连接」+ 倒计时「第 N 次失败，X 秒后重试」
- [ ] 重起后端 → **不用点重试**，退避到点自动接上
- [ ] 窗口缩到 390px 宽 → 右上角显示缩放百分比，三个节点都还在可视区内

---

## 八、参考过的东西

**AstrBot 前端**（功能分区参考，视觉不参考）
```
Vue 3 + Vuetify，Material 蓝灰（#0366d6 / #334155 / #0f172a）
页面：ChatPage / ConfigPage / ConsolePage / ConversationWorkspacePage / AdapterEditorPage
```
**只参考功能分区，不要参考视觉。**

**Mixline 连线画面**（核心视觉参考）
节点 + 连线 + 数据流动画的工作流可视化。
在 Jarvis 里就是「一条消息流过三层」。

---

## 九、给接手者的一句话

**这个 UI 的卖点是连线图，不是对话页。**

对话页哪家都有。连线图能让人一眼看懂「这条消息经过了什么」——
那是这个项目架构的可视化，是别人没有的东西。

打磨优先级：连线图 > 控制台 > 对话页。

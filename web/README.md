# Jarvis 前端

Jarvis 内核的观测 + 对话界面。三个部分：**对话** / **连线图** / **控制台**。

后端只有 7 个只读或对话端点，没有 WebSocket、没有管理 API，所以这里**只做观测和对话**，
不做配置编辑器、插件市场之类需要写后端的东西。

## 跑起来

```bash
# 1. 先起后端（另开一个终端，cd 到 A:\DSH\nexus）
.\target-msvc\x86_64-pc-windows-msvc\debug\jarvis.exe serve --bind 127.0.0.1:8787

# 2. 起前端
cd A:\DSH\nexus\web
npm install
npm run dev        # http://localhost:5173
```

生产构建：

```bash
npm run build      # tsc --noEmit && vite build
npm run preview    # http://localhost:4173
```

后端地址写死在 `vite.config.ts` 的 `BACKEND`。前端所有请求都走相对路径 `/v1/...`，
由 Vite proxy 转发到后端，浏览器侧不涉及跨域。改后端端口只需要改那一处。

## 三个部分

### 对话

- 消息列表（你 / Jarvis），流式打字效果走 `POST /v1/chat/completions` 的 SSE
- 输入框：Enter 发送，Shift+Enter 换行
- 语音输入：点「语音」录音 → `POST /v1/audio/transcriptions` → 转成文字填进输入框
- 语音输出：点消息下方的喇叭 → `POST /v1/audio/speech` → 播放
- 左侧会话列表：新建 / 切换 / 删除。删除会真的调 `DELETE /v1/session/{id}` 清后端历史
- 右上角显示当前模型、人格、召回后端（全部来自 `/v1/health`）

会话与消息存在浏览器 `localStorage`（键 `jarvis-web.sessions.v1`），后端的历史是后端自己那份。
所以「删会话」必须两边都清，否则再问「你记得我说过什么」又会全想起来。

### 连线图

可拖拽的节点图，显示一条消息怎么流过三层：

```
[适配器] ──HTTP──> [决策部] ──stdio/tcp──> [执行部]
  QQ/TG/...         LLM/记忆/人格           本地进程/MCP
```

- 节点可拖拽，连线用 SVG 三次贝塞尔跟随
- 发消息时连线上有光点从上游流到下游，执行中的节点有呼吸光晕
- 节点上显示的是 `/v1/health` 的**真实生效值**：模型、人格、召回后端、召回条数、`exec_max_concurrent`
- 点击节点展开详情：大脑 8 个插件 / 执行部 2 个后端 / 适配器 5 个平台，以及每一行的状态依据
- 图下方是阶段时间线 `Accept → Plan → Queue → Run → Verify → Done`（`jarvis-proto` 的 `TaskStage`）

### 控制台

- **健康面板**：`/v1/health` 的全部字段，每个字段标「生效值 / 配置值」并说明配置值在哪
- **请求日志**：前端每一次 API 调用（时间 / 方法 / 路径 / 状态码 / 耗时 / 备注）
- **会话检查器**：输入 session_id 查会话；带「清空」按钮（走真实可用的 DELETE）
- **快速测试**：三个预设 prompt 一键发送，走与对话页完全相同的路径

## 后端没起时

显示「后端未连接（http://127.0.0.1:8787）」+ 重试按钮 + 起后端的命令，不白屏、不报堆栈。
页面上不会有任何假数据：连线图不显示模型名，对话框禁用。后端起来后点重试（或等 10 秒轮询）自动接上。

## 已知限制

1. **`GET /v1/session/{id}` 后端没实现。** 路由表（`crates/jarvis/src/server_mode.rs`）里这条路径
   只挂了 `DELETE`，`GET` 实测返回 **405 Method Not Allowed**。会话检查器会真的发 GET，
   拿到 405 后如实说明「后端没有会话查询接口」，并改为展示前端本地保存的该会话记录。
   「清空」按钮走的是真实可用的 DELETE。

2. **阶段时间线是前端观测，不是后端上报。** 后端没有阶段推送通道，所以时间线上的时间
   对应的是前端能观测到的里程碑：`plan` = 响应头到达、`queue` = 首帧到达、`run` = 持续接收增量、
   `verify` = 收到 `finish_reason=stop`、`done` = 收到 `[DONE]`。阶段名本身是 `jarvis-proto`
   的真实阶段名，语义对应关系是前端映射的。

3. **配置值前端拿不到。** `/v1/health` 只回生效值，不回配置值，所以「配置值 vs 生效值」
   这一栏里配置值一列只能写「未由接口提供」+ 它在 `jarvis.toml` 的哪一节。改配置要改
   `jarvis.toml` 后重启后端 —— 界面只读。

4. **适配器层的状态查不到。** 适配器是独立的 Python 进程，`/v1/health` 不回报它的任何信息，
   所以适配器节点显示「未接（0 / 5 启用）」、5 个平台插件全部标「未上报」，不猜。

5. **语音能力当前未配置。** `jarvis.toml` 里没有 `[audio.stt]` / `[audio.tts]`，
   所以语音按钮会拿到后端的 400 并把后端原文显示出来（它已经说清了要配什么）。
   配好之后不用改前端。

6. **流式是伪流式。** 后端先拿到完整回复再按字符切块逐帧发（每帧约 12ms），
   所以打字效果的节奏是固定的，不是真的边生成边发。

7. **执行部 `shells` 的值是前端写死的。** `describe_registry_capabilities` 里有真实值，
   但 `/v1/health` 不回报它，界面按 Windows 的实况显示 `cmd · powershell`。

## 目录

```
web/
├── index.html
├── package.json
├── vite.config.ts          proxy + 后端地址
├── tsconfig.json
├── tailwind.config.js      配色与字体
├── postcss.config.js
├── README.md
└── src/
    ├── main.tsx
    ├── App.tsx             顶栏 + 三部分切换 + 离线降级
    ├── api/
    │   ├── client.ts       统一 fetch 封装（带耗时记录、SSE 解析、离线判定）
    │   └── types.ts        Health / Chat / Model 类型
    ├── state/
    │   └── JarvisContext.tsx  会话、消息、当前阶段的观测
    ├── components/
    │   ├── OfflineGate.tsx
    │   ├── chat/           SessionList · MessageList · Composer · ChatPage
    │   ├── flow/           FlowCanvas · NodeDetail · StageTimeline · layerData · FlowPage
    │   └── console/        HealthPanel · LogPanel · SessionInspector · QuickTest · ConsolePage
    ├── hooks/
    │   ├── useHealth.ts    轮询 /v1/health
    │   └── useApiLog.ts    订阅请求日志
    ├── lib/
    │   └── format.ts       时间 / 耗时 / 字节格式化
    └── styles/
        └── index.css       Tailwind 指令 + 字体 + 动画 keyframes
```

## 技术栈

React 18 + Vite 6 + TypeScript 5.6 + Tailwind CSS 3 + lucide-react。
没有画布库（三个节点 + 两条连线，自己写 SVG），没有 UI 组件库（全部 Tailwind 手写）。

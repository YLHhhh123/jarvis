/**
 * 后端契约类型。字段名与 jarvis 的线路契约逐字一致 ——
 * 改名等于让前端读不到后端已经给出的值。
 */

/** `GET /v1/health` 的响应。 */
export interface Health {
  ok: boolean
  version: string
  /** 当前生效的模型 id。 */
  model: string
  /** 人格 id。未启用人格时后端回 `"none"`。 */
  persona: string
  /** 召回条数上限的**生效值**（不是配置值）。缺键 = 没测出来。 */
  recall_limit?: number
  /** 实际使用的召回后端：`vector` / `keyword`。缺键 = 没测出来。 */
  recall_backend?: string
  /** 执行部报告的并发上限。缺键 = 没测出来。 */
  exec_max_concurrent?: number
  /** 执行部自报的可用 shell（握手 `Ready.capabilities.shells`）。缺键 = 执行部没连上。 */
  exec_shells?: string[]
  /** 团队装配摘要。缺键 = 团队未启用。 */
  team?: string
}

/** `GET /v1/models` 的一项。 */
export interface ModelItem {
  id: string
  object: string
  created: number
  owned_by: string
}

/** `GET /v1/models` 的响应。 */
export interface ModelList {
  object: string
  data: ModelItem[]
}

/** `POST /v1/chat` 的响应（自家私有契约）。 */
export interface ChatReply {
  reply: string
  executed: boolean
  task_id: string | null
  elapsed_ms: number
  /** 团队委派记录。没有委派时**整键不出现**。 */
  delegations?: Array<{
    agent: string
    elapsed_ms: number
    executed: boolean
    ok?: boolean
  }>
}

/** `DELETE /v1/session/{id}` 的响应。 */
export interface ClearResult {
  ok: boolean
  cleared: number
}

/** `GET /v1/session/{id}` 里的一轮历史。 */
export interface SessionTurn {
  user: string
  assistant: string
  /** unix 毫秒。 */
  at_ms: number
  /** 这一轮是否真的下发了任务到执行部。 */
  executed: boolean
}

/** 被压缩掉的更早历史。 */
export interface SessionSummary {
  text: string
  covered_turns: number
}

/**
 * `GET /v1/session/{id}` 的响应。
 *
 * 不存在的会话回 `200 + exists: false`（不是 404）—— 口径与 `DELETE` 一致：
 * 清理与查询都是幂等的，「不存在」不该制造错误分支。
 */
export interface SessionInfo {
  ok: boolean
  /** 后端**真正使用**的会话 id（可能带 `anon:` / key 命名空间前缀）。 */
  session_id: string
  exists: boolean
  turn_count: number
  turns: SessionTurn[]
  summary?: SessionSummary
  /** 最近一次活跃的 unix 毫秒。不存在时是 0。 */
  last_active_ms: number
}

/** `/v1/chat/completions` 非流式响应里 jarvis 的私有扩展。 */
export interface JarvisExt {
  executed: boolean
  elapsed_ms: number
  session_id: string
  task_id?: string
  delegations?: Array<{ agent: string; elapsed_ms: number; executed: boolean }>
  transcription?: {
    backend: string
    duration_ms: number
    original_had_audio: boolean
    failed: number
  }
  /** 执行部真实上报的阶段序列。没走执行部时**整键不出现**。 */
  stages?: StageReport[]
}

/** 执行部上报的一个阶段（`jarvis-proto` 的 `StageReport` 的线路形状）。 */
export interface StageReport {
  /** `AcceptStage` / `PlanStage` / `QueueStage` / `RunStage` / `VerifyStage` / `DoneStage`。 */
  stage: string
  /** 执行部给的标签。空串时前端回落到 `stage` 自己映射的中文名。 */
  label: string
  /** `running` / `ok` / `failed` / `stopped` / `skipped`。 */
  status: 'running' | 'ok' | 'failed' | 'stopped' | 'skipped'
  detail: string
  elapsed_ms: number
}

/** `/v1/chat/completions` 非流式响应。 */
export interface ChatCompletion {
  id: string
  object: string
  created: number
  model: string
  choices: Array<{
    index: number
    message: { role: string; content: string }
    finish_reason: string
  }>
  usage: { prompt_tokens: number; completion_tokens: number; total_tokens: number }
  jarvis?: JarvisExt
}

/** `/v1/chat/completions` 的 SSE 帧。 */
export interface ChatCompletionChunk {
  id: string
  object: string
  created: number
  model: string
  choices: Array<{
    index: number
    delta: { content?: string }
    finish_reason: string | null
  }>
}

/** 统一错误体（`/v1/chat` 与 OpenAI 兼容层都是这个形状的变体）。 */
export interface ApiErrorBody {
  error?: string | { message?: string; type?: string; code?: string }
  code?: string
  message?: string
}

/** 前端一条会话（本地状态，不是后端概念）。 */
export interface UiSession {
  id: string
  title: string
  createdAt: number
  updatedAt: number
}

/** 一条消息。 */
export interface UiMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  createdAt: number
  /** 流式进行中 —— 用来显示光标与禁掉重发。 */
  streaming?: boolean
  /** 本轮是否真的下发了任务到执行部（来自 `jarvis.executed`）。 */
  executed?: boolean
  /** 本轮耗时（毫秒），后端回报。 */
  elapsedMs?: number
  /** 执行部上报的真实阶段序列。没走执行部时为空。 */
  stages?: StageReport[]
  /** 后端真正使用的会话 id（含可能的命名空间前缀）。 */
  backendSessionId?: string
  /** 团队委派记录。 */
  delegations?: Array<{ agent: string; elapsed_ms: number; executed: boolean }>
  /** 出错时的文案。 */
  error?: string
}

/** 前端请求日志的一条。 */
export interface ApiLogEntry {
  id: number
  at: number
  method: string
  path: string
  status: number
  elapsedMs: number
  /** 失败时的原因（网络错误 / HTTP 错误体）。 */
  note?: string
  /** 流式请求的帧数。 */
  frames?: number
}

// ---------------------------------------------------------------------------
// 配置管理（`/v1/config*`）
// ---------------------------------------------------------------------------

/**
 * `GET /v1/config` 的响应。
 *
 * 形状是**整个 AppConfig 的 JSON 视图**，但敏感字段被换成了哨兵对象：
 * `api_key` 不再是字符串，而是 `{api_key_set, api_key_preview}`。
 * 前端必须按这个形状读，直接当 string 用会拿到 `[object Object]`。
 */
export interface MaskedSecret {
  api_key_set: boolean
  /** 只露尾部 4 位，如 `...lJco`。未设置时后端可能整键不给。 */
  api_key_preview?: string
}

export interface ConfigView {
  /** 配置文件路径。为 null 表示从内置默认启动（此时 PATCH 会 400）。 */
  config_path: string | null
  llm?: {
    base_url?: string
    model?: string
    api_key?: MaskedSecret
    temperature?: number
    max_tokens?: number
    timeout_seconds?: number
    max_retries?: number
  }
  embedding?: {
    base_url?: string
    model?: string
    api_key?: MaskedSecret
    batch_size?: number
    timeout_seconds?: number
  }
  memory?: {
    backend?: string
    db_path?: string
    index_path?: string
    top_k?: number
    half_life_hours?: number
  }
  persona?: { db_path?: string; default_persona_id?: string }
  exec?: {
    timeout_seconds?: number
    max_concurrent?: number
    allowed_commands?: string[]
  }
  logging?: { level?: string }
  audio?: Record<string, unknown>
  server?: { bind?: string; ingress?: string[]; api_keys?: unknown }
  team?: { enable?: boolean; max_delegations?: number }
  brain?: {
    fallback?: { on_decide?: string; on_summarize?: string }
    serve_stdin?: boolean
    plugins?: Record<string, unknown>
  }
  /** 后端可能有未列出的节，原样保留。 */
  [key: string]: unknown
}

/** 字段能否热生效。`restart` 的必须让用户知道「改完要重启」。 */
export type ReloadKind = 'hot' | 'restart'

/** `GET /v1/config/schema` 里的一项。 */
export interface ConfigField {
  /** 点路径，如 `llm.model` / `team.max_delegations`。 */
  path: string
  /** `string` / `integer` / `number` / `boolean` / `list`。 */
  type: string
  label: string
  description?: string
  reload: ReloadKind
  /** 是否敏感（敏感字段的 current 会被后端抹掉）。 */
  secret?: boolean
  /** 当前值。敏感字段或未开放字段可能整键不给。 */
  current?: unknown
  /** 取值范围（数值型）。 */
  min?: number
  max?: number
  /** 枚举取值（字符串型）。 */
  options?: string[]
}

export interface ConfigSchema {
  fields: ConfigField[]
}

/** `PATCH /v1/config` 的响应。 */
export interface PatchResult {
  ok: boolean
  /** 真正热生效的字段。 */
  applied: string[]
  /** 写进了文件但要重启才生效的字段 —— 前端必须显示出来。 */
  needs_restart: string[]
  /** 应用失败的字段与原因。 */
  failed?: Array<[string, string]>
  /** 写回前的备份路径（写回会丢 TOML 注释，所以强制备份）。 */
  backup_path?: string
  /** 写回丢失注释的提示。 */
  note?: string
}

// ---------------------------------------------------------------------------
// 适配器注册（`/v1/adapter*`）
// ---------------------------------------------------------------------------

/** `GET /v1/adapters` 里的一项。 */
export interface AdapterInfo {
  id: string
  platform: string
  display_name: string
  version: string
  voice_input: boolean
  voice_output: boolean
  active_sessions: number
  last_seen_ms: number
  registered_at_ms: number
}

export interface AdapterList {
  ok: boolean
  adapters: AdapterInfo[]
  count: number
  /** 服务端下发的节奏参数，前端别写死。 */
  heartbeat_interval_secs: number
  liveness_ttl_ms: number
}

// ---------------------------------------------------------------------------
// 链接请求（`POST /v1/link`）
// ---------------------------------------------------------------------------

/**
 * 决策部建议的一处配置变更。
 *
 * **前端不自动应用它**：`path` 是模型给的，可能根本不存在于
 * `/v1/config/schema` 里。只显示，由用户自己去设置页改。
 */
export interface LinkConfigChange {
  /** 点路径，如 `exec.mcp_servers`。 */
  path: string
  /** 建议的新值。模型给的是字符串，后端原样透传。 */
  value: string
}

/** `POST /v1/link` 的请求体里，一个工具块的形状。 */
export interface LinkBlockPayload {
  id: string
  title: string
  subtitle: string
  /** `mcp` / `script` / `http` / `unknown`。后端会校验。 */
  kind: string
  target: string
}

/**
 * `POST /v1/link` 的响应。
 *
 * **注意：连不上时后端回的是 `200 + ok:false`**，不是 4xx。
 * 「能不能接」是业务判断结果，不是协议错误 —— 所以别按异常分支处理它。
 */
export interface LinkResponse {
  ok: boolean
  status: 'ok' | 'failed'
  /** 成功时的说明，失败时的原因。前端原样显示，不自己解释。 */
  detail: string
  /** `rule` = 本地规则就拒了（秒回）；`llm` = 问了决策部（3-13 秒）。 */
  decided_by: 'rule' | 'llm'
  /** 只在模型建议改配置时出现。 */
  config_changes?: LinkConfigChange[]
  /**
   * 五道闸门的逐项结论。
   *
   * # 为什么前端要拿到它
   *
   * 只说「不通过」而不说是哪道闸门拦的，用户不知道该改什么。
   * 「规则」拦的改配置能解决，「技术方案」拦的要换接法 ——
   * 这两种的处理方式完全不同。
   *
   * 顺序固定：规则 → 技术方案 → 字段校验 → 风险评估 → 复核。
   * 前四道任一没过就不会有第五道（省一次模型调用）。
   */
  gates?: LinkGate[]
  /**
   * 过了全部闸门、**等用户点确认**的变更。
   *
   * # 为什么叫 pending 而不是 applied
   *
   * 这些还没写进配置文件。闸门能挡住明显错的方案，挡不住
   * 「看起来对但用户不想要」—— 那只有用户自己知道。
   */
  pending_changes?: LinkPendingChange[]
}

/** 一道闸门的结论。 */
export interface LinkGate {
  /** 闸门名，直接显示给用户。 */
  gate: string
  pass: boolean
  /** 人话说明。通过也写（说明它是怎么过的）。 */
  detail: string
  /** 谁判的：`rule` 是本地规则（秒回），`llm` 是决策部（要等）。 */
  by: 'rule' | 'llm'
}

/** 一条待落地的配置变更（已过闸门校验）。 */
export interface LinkPendingChange {
  /** 配置点路径。保证在白名单里。 */
  path: string
  /** 值。后端已按字段类型归一，形状不固定。 */
  value: unknown
  /** `hot` = 存盘即生效；`restart` = 要重启。用户要知道这个。 */
  reload: 'hot' | 'restart'
}

/** `GET /v1/health` 里精简的适配器项（没有时间戳与会话数）。 */
export interface AdapterSummary {
  id: string
  platform: string
  display_name: string
  voice_input: boolean
  voice_output: boolean
}

// ---------------------------------------------------------------------------
// 知识库（`/v1/kb/*`）
// ---------------------------------------------------------------------------

/**
 * 文档摘要（列表与详情共用）。
 *
 * **不含正文**：一份 5 万字的文档塞进列表响应，会让「列出 20 份」变成几 MB。
 */
export interface KbDocSummary {
  id: string
  title: string
  /** `txt` / `md` / `html`。上传时显式给了 `format` 就用它，否则按标题扩展名猜。 */
  format: string
  /** 原始字节的 sha256（不是提取后文本的）—— 判重就按它。 */
  sha256: string
  /** unix 毫秒。 */
  created_at_ms: number
  chunk_count: number
  /** 原始上传字节数。 */
  bytes: number
}

/** `GET /v1/kb/documents` 的响应。 */
export interface KbDocumentList {
  documents: KbDocSummary[]
  count: number
}

/** 详情里的一块预览。 */
export interface KbChunkPreview {
  /**
   * 库里的原始序号，**从 0 开始**。
   *
   * 检索结果的 `chunk_ordinal` 才是 1 起（后端在响应层 +1）。两个端点口径不同，
   * 前端展示必须统一 —— 否则「检索命中第 3 段」在详情里会变成「第 2 块」。
   */
  ordinal: number
  /** 正文截到 240 个字符（按字符，中文不会被切坏），超长带省略号。 */
  preview: string
  /** 这一块正文的字符数（截断前的）。 */
  chars: number
  /** 有没有向量。`false` 的块语义检索命中不到。 */
  embedded: boolean
}

/** `GET /v1/kb/documents/{id}` 的响应。 */
export interface KbDocumentDetail {
  document: KbDocSummary
  /** 默认只给前 5 块。 */
  chunks_preview: KbChunkPreview[]
  chunks_total: number
  chunks_embedded: number
  /** `chunks_total > 5` 时为 true。 */
  preview_truncated: boolean
}

/**
 * `POST /v1/kb/documents` 的 JSON 请求体（后端 `UploadJson`）。
 *
 * `content` 与 `content_base64` 二选一；前端走 `content` —— base64 会让请求体
 * 膨胀 33%，而 20 MiB 的上限经不起这么造。两者都不给时后端回 400。
 */
export interface KbUploadRequest {
  /** 标题。空串时后端归一成 `untitled`。 */
  title?: string
  /** 显式格式：`txt` / `md` / `html`。空 = 按 `title` 的扩展名猜。 */
  format?: string
  /** 正文的 base64。与 `content` 二选一。 */
  content_base64?: string
  /** 正文的纯文本。与 `content_base64` 二选一。 */
  content?: string
  /** 覆盖分块目标长度。**必须与 `chunk_overlap` 同时给**，只给一个不生效。 */
  chunk_target?: number
  /** 覆盖分块重叠。**必须与 `chunk_target` 同时给**。 */
  chunk_overlap?: number
}

/** 上传响应里附带的统计 —— 只有三项，不等于 `/v1/kb/stats`。 */
export interface KbUploadStats {
  documents: number
  chunks: number
  embedded_chunks: number
}

/**
 * `POST /v1/kb/documents` 的响应。
 *
 * 新建回 201、判重回 200，两者都是成功。**嵌入失败不算上传失败**：
 * 文档已入库，只是那些块没有向量，所以 `embed_error` / `warning` 是可选键。
 */
export interface KbUploadResult {
  document: KbDocSummary
  /** 命中 sha256 判重：库里已有这份内容，本次**没有**重新分块 / 嵌入。 */
  deduped: boolean
  /** 本次成功嵌入的块数。判重时为 0。 */
  embedded_chunks: number
  chunk_count: number
  /** `json` / `multipart` —— 走的是哪条上传路径。 */
  source: string
  /** 后端顺手回的最新统计。取不到时**整键不出现**。 */
  stats?: KbUploadStats
  /** 嵌入失败的原因。 */
  embed_error?: string
  /** 后端写好的补救提示（`embed_error` 存在时才有）。原样显示，别自己解释。 */
  warning?: string
}

/** `POST /v1/kb/search` 的请求体。 */
export interface KbSearchRequest {
  query: string
  /** 返回条数。缺省用配置里的 `top_k`。 */
  top_k?: number
  /** 只在这份文档里检索。 */
  doc_id?: string
}

/** 一条命中。 */
export interface KbSearchHit {
  doc_id: string
  doc_title: string
  /** 段号，**从 1 开始**（库里存的是 0 起，响应层 +1）。 */
  chunk_ordinal: number
  text: string
  /** 相似度（f32，余弦）。 */
  score: number
}

/** `POST /v1/kb/search` 的响应。 */
export interface KbSearchResult {
  query: string
  hits: KbSearchHit[]
  count: number
}

/** `GET /v1/kb/stats` 的响应。 */
export interface KbStats {
  documents: number
  chunks: number
  embedded_chunks: number
  bytes: number
  /** 有没有配嵌入服务。false 时检索端点会**报 400** 而不是返空。 */
  search_available: boolean
  /** `chunks == 0 || embedded_chunks == chunks`。false = 有块没向量。 */
  all_embedded: boolean
}

/**
 * `DELETE /v1/kb/documents/{id}` 的响应。
 *
 * 幂等：不存在的 id 也回 200，只是 `deleted: false` —— 别把后者当成错误。
 */
export interface KbDeleteResult {
  deleted: boolean
  id: string
}

/** `POST /v1/kb/documents/{id}/reembed` 的响应。 */
export interface KbReembedResult {
  id: string
  /** 这份文档现在有多少块带向量。 */
  embedded_chunks: number
}
// ---------------------------------------------------------------------------
// 定时任务（`/v1/cron*`）
// ---------------------------------------------------------------------------

/**
 * 一次执行的结果状态。
 *
 * `skipped` 不是失败：上一轮还没跑完时后端**跳过**这一轮（刻意不排队），
 * 记成 `skipped`。界面上不能把它画成红色 —— 那会让用户以为任务坏了。
 */
export type CronRunStatus = 'ok' | 'failed' | 'skipped'

/**
 * 一条定时任务（后端 `job_json`）。
 *
 * # 字段名以 `job_json` 为准，不是 `CronJob` 结构体
 *
 * 结构体里叫 `expression` 的那个字段，在线路上叫 `schedule`；结构体里的
 * `schedule`（结构化枚举）在 `job_json` 里变成了 `description`（人话）。
 * 照结构体写会读到 `undefined`。
 */
export interface CronJob {
  id: string
  name: string
  /** **规范化后**的表达式（`Schedule::to_expr()`），不是用户当初输入的原文。 */
  schedule: string
  /** 人话描述（`Schedule::describe()`），如「每天 09:00」。 */
  description: string
  /** 到点交给决策部执行的那段自然语言指令。 */
  prompt: string
  /** `null` = 用任务独立会话 `cron:<id>`（每个任务自己的上下文，互不污染）。 */
  session_id: string | null
  enabled: boolean
  /** 上次实际开始执行的 unix 毫秒。没跑过是 `null`。 */
  last_run_ms: number | null
  /** **已格式化**的上次执行时间。没跑过是 `null`。前端不要再格式化一遍。 */
  last_run_at: string | null
  last_status: CronRunStatus | null
  /** 上次结果摘要（后端截断到 200 字）。 */
  last_result: string | null
  next_run_ms: number
  /** **已格式化**的下次执行时间。 */
  next_run_at: string
  /** 连续失败次数。成功一次清零；累计到阈值后端会自动禁用。 */
  consecutive_failures: number
  /**
   * 被自动禁用时的原因。`null` = 没被自动禁用过。
   *
   * 它回答的是「这个任务为什么不跑了」，与「上次跑出了什么」是两件事 ——
   * 后者重新跑一次就被覆盖，前者不该被覆盖掉。
   */
  disabled_reason: string | null
}

/** `GET /v1/cron` 的响应。 */
export interface CronList {
  ok: boolean
  count: number
  /** 任务文件路径（`cron.json`）。 */
  stored_at: string
  /** 按 `next_run_ms` 再按 id 排序 —— 顺序是后端定的，前端别重排。 */
  jobs: CronJob[]
}

/** `POST /v1/cron` 的请求体。 */
export interface CronCreateBody {
  name: string
  schedule: string
  prompt: string
  /** 不给 = 任务独立会话。 */
  session_id?: string
  /** 不给 = 启用。 */
  enabled?: boolean
}

/**
 * `PATCH /v1/cron/{id}` 的请求体。**全部可选，缺省 = 不动**。
 *
 * 前端只发改动过的字段：把没改的也发过去等于把旧值写回去，
 * 万一中间有人改了别的，两边就互相覆盖了。
 */
export interface CronPatchBody {
  name?: string
  schedule?: string
  prompt?: string
  /** 空串 = 清空（回到任务独立会话 `cron:<id>`）。 */
  session_id?: string
  /** 传 `true` 会同时清掉失败计数与禁用原因，并从现在重排下次时间。 */
  enabled?: boolean
}

/** `POST /v1/cron`（201）与 `PATCH /v1/cron/{id}` 的响应。 */
export interface CronJobResult {
  ok: boolean
  job: CronJob
}

/** `DELETE /v1/cron/{id}` 的响应。 */
export interface CronDeleteResult {
  ok: boolean
  deleted: CronJob
}

/**
 * `POST /v1/cron/{id}/run` 的响应。
 *
 * 注意 `ok` 是 `status == "ok"` 的意思：**HTTP 200 不代表任务跑成了**，
 * 执行失败 / 被跳过也是 200 + `ok: false`。只有 404（任务没了）、
 * 409（正在跑）、503（调度器没启用）才是 HTTP 错误。
 */
export interface CronRunResult {
  ok: boolean
  job_id: string
  status: CronRunStatus
  result: string
  elapsed_ms: number
}

// ---------------------------------------------------------------------------
// 插件管理（`/v1/plugins*`）
// ---------------------------------------------------------------------------

/**
 * `GET /v1/plugins` 里的一项。
 *
 * 只有 `id` + `enabled` 两个字段 —— 插件的名字、描述都在装配期定死，
 * 开关表里只存「这个 id 现在开没开」。
 */
export interface PluginItem {
  id: string
  enabled: boolean
}

/**
 * `GET /v1/plugins` 的响应。
 *
 * `note` 是后端写好的人话（「改动对正在跑的任务不生效，下一个任务开始时生效」），
 * **原样显示** —— 前端自己翻译一份迟早和后端漂移成两种说法。
 */
export interface PluginList {
  ok: boolean
  /**
   * 开关表的版本号，每次改动前进。
   *
   * 正在跑的任务锁的是**旧 epoch** 的快照，所以这个数字能让
   * 「为什么这轮还在用已禁用的插件」有据可查；列表过期与否也看它。
   */
  epoch: number
  enabled_count: number
  plugins: PluginItem[]
  note: string
}

/**
 * `PATCH /v1/plugins` 的请求体。
 *
 * # 为什么只有 `changes` 一个键
 *
 * 后端是**增量语义**：只改给出的那几个，没提到的保持原状。
 * 发全量等于把「我读到的旧值」写回去，中间有竞态窗口。
 * 所以前端**只发变化的那一个**，绝不把整张表发过去。
 */
export interface PluginPatchBody {
  changes: Record<string, boolean>
}

/**
 * `PATCH /v1/plugins` 的响应。
 *
 * `changed` 是后端实际改动的条数（= 请求里 `changes` 的键数）。
 * `epoch` 是改动**之后**的新值，前端拿它判断手里的列表是否过期。
 */
export interface PluginPatchResult {
  ok: boolean
  changed: number
  epoch: number
  /** 后端写好的提示，原样显示。 */
  note: string
}

/**
 * `GET /v1/plugins/active` 里的一项：某任务正在用某插件。
 *
 * 字段名与 `jarvis_brain::plugin::active_turns::PluginUse` 逐字一致
 * （`turn` / `plugin`）。
 */
export interface PluginUse {
  /** 任务标识（后端生成，形如 `turn-<uuid>`）。 */
  turn: string
  /** 插件 id。 */
  plugin: string
}

/**
 * `GET /v1/plugins/active` 的响应。
 *
 * # 为什么它单独一个端点
 *
 * 用户在「卸载被拒」之后需要知道**该停哪个任务**。把这份信息塞进
 * `GET /v1/plugins` 会让那个响应对「只想看开关状态」的人过于啰嗦。
 *
 * `count` 是**正在跑的任务数**，而 `uses` 是「任务 × 插件」的笛卡尔展开，
 * 所以 `uses.length` 通常 ≥ `count` —— 别拿两者相等当不变量。
 */
export interface ActivePlugins {
  ok: boolean
  count: number
  uses: PluginUse[]
}

/**
 * `DELETE /v1/plugins/{id}` 成功时的响应。
 *
 * `removed: false` 不是错误：那个 id 本来就不在开关表里（幂等）。
 * 后端当前的「卸载」语义是**从开关表摘掉**，不是从注册表摘。
 */
export interface PluginUninstallResult {
  ok: boolean
  plugin: string
  removed: boolean
  /** 后端写好的提示，原样显示。 */
  note: string
}

/**
 * `DELETE /v1/plugins/{id}` 在**有任务正在用**时回的 409 响应体。
 *
 * # 这是本模块最重要的一条约束
 *
 * 有任务在用就拒绝卸载，否则会出现「任务还在用、注册表里却没有」的怪状态
 * （`doctor` 说不存在，实际还在跑）。此时用户必须知道**该停哪个任务** ——
 * 那个信息就是这里的 `users`（后端已排序，可复现）。
 *
 * 字段名逐字对齐 `server_mode.rs::handle_plugins_uninstall`：
 * `error` / `code` / `plugin` / `users` / `hint`。
 */
export interface PluginInUseBody {
  /** 后端写好的人话，原样显示。 */
  error: string
  /** 固定是 `plugin_in_use`。 */
  code: string
  /** 被拒绝卸载的插件 id。 */
  plugin: string
  /** 正在用它的任务 id 列表（后端已排序）。 */
  users: string[]
  /** 后端给的操作路径，原样显示。 */
  hint: string
}

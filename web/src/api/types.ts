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

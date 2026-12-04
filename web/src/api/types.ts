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

/** `/v1/chat/completions` 非流式响应里 jarvis 的私有扩展。 */
export interface JarvisExt {
  executed: boolean
  elapsed_ms: number
  session_id: string
  delegations?: Array<{ agent: string; elapsed_ms: number; executed: boolean }>
  transcription?: {
    backend: string
    duration_ms: number
    original_had_audio: boolean
    failed: number
  }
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

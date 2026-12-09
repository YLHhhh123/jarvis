/**
 * 统一 fetch 封装。
 *
 * 两件事：
 * 1. 所有请求走相对路径 `/v1/...`，由 Vite proxy 转发到后端 —— 浏览器侧零跨域。
 * 2. 每次调用都往请求日志里记一条（时间 / 方法 / 路径 / 状态码 / 耗时），
 *    后端没有日志 API，所以控制台的「实时日志」只能由前端自己产生。
 */

import type {
  ApiErrorBody,
  ApiLogEntry,
  ChatCompletion,
  ChatCompletionChunk,
  ChatReply,
  ClearResult,
  Health,
  JarvisExt,
  ModelList,
  SessionInfo,
  StageReport,
  AdapterList,
  ConfigSchema,
  ConfigView,
  PatchResult,
  LinkBlockPayload,
  LinkResponse,
} from './types'

export const BACKEND_URL = 'http://127.0.0.1:8787'

/** 后端没起时的判定文案。 */
export const OFFLINE_TEXT = `后端未连接（${BACKEND_URL}）`

// ---------------------------------------------------------------------------
// 日志订阅
// ---------------------------------------------------------------------------

type LogListener = (entries: ApiLogEntry[]) => void

const MAX_LOG = 300
let logSeq = 1
let logs: ApiLogEntry[] = []
const listeners = new Set<LogListener>()

function pushLog(entry: Omit<ApiLogEntry, 'id' | 'at'>): void {
  const row: ApiLogEntry = { ...entry, id: logSeq++, at: Date.now() }
  logs = [row, ...logs].slice(0, MAX_LOG)
  listeners.forEach((fn) => fn(logs))
}

/** 订阅请求日志（返回退订函数）。 */
export function subscribeApiLog(fn: LogListener): () => void {
  listeners.add(fn)
  fn(logs)
  return () => {
    listeners.delete(fn)
  }
}

/** 取当前日志快照。 */
export function getApiLog(): ApiLogEntry[] {
  return logs
}

export function clearApiLog(): void {
  logs = []
  listeners.forEach((fn) => fn(logs))
}

// ---------------------------------------------------------------------------
// 错误
// ---------------------------------------------------------------------------

/** 网络层连不上（后端没起 / 端口错）。 */
export class OfflineError extends Error {
  override readonly name = 'OfflineError'
  constructor(cause?: unknown) {
    super(OFFLINE_TEXT)
    this.cause = cause
  }
}

/** 后端回了非 2xx。 */
export class HttpError extends Error {
  override readonly name = 'HttpError'
  constructor(
    readonly status: number,
    readonly path: string,
    message: string,
  ) {
    super(message)
  }
}

/**
 * 从各种形状的错误体里抽出给人看的一句话。
 *
 * 导出是为了能被测试：这是「后端报错时用户看到什么」的唯一决定点，
 * 而它的输入形状有五种（string error / object error.message /
 * message / 纯文本 body / 什么都没有），每种都对应过真实日志里的一种。
 */
export function errorText(status: number, body: unknown): string {
  if (body && typeof body === 'object') {
    const b = body as ApiErrorBody
    if (typeof b.error === 'string') return b.error
    if (b.error && typeof b.error === 'object' && b.error.message) return b.error.message
    if (typeof b.message === 'string') return b.message
  }
  if (typeof body === 'string' && body.trim()) return body.trim().slice(0, 300)
  return `HTTP ${status}`
}

/**
 * 判断这次失败是不是「后端根本没起来」。
 *
 * 两种表现都要认：
 * 1. `fetch` 直接抛 TypeError —— 浏览器直连后端时连不上端口；
 * 2. Vite dev proxy 转发失败时**不会**让 fetch 抛错，而是回一个 500，
 *    body 是 proxy 自己的报错（`http proxy error` / `ECONNREFUSED`）。
 *    不认这一种，开发环境下后端没起会显示成「健康检查失败：500」，
 *    而那句话对用户毫无用处 —— 他要的是「后端未连接 + 怎么起」。
 */
export function isProxyRefused(status: number, body: unknown): boolean {
  if (status !== 500 && status !== 502 && status !== 503 && status !== 504) return false
  const text = typeof body === 'string' ? body : JSON.stringify(body ?? '')
  return /ECONNREFUSED|ECONNRESET|proxy error|socket hang up|connect ETIMEDOUT|fetch failed/i.test(text)
}

// ---------------------------------------------------------------------------
// 基础请求
// ---------------------------------------------------------------------------

interface RequestOptions {
  method?: string
  path: string
  /** JSON 请求体。与 `form` / `rawBody` 三选一。 */
  json?: unknown
  /** multipart 请求体（语音转写）。 */
  form?: FormData
  /** 原始请求体（已序列化好的字符串）。 */
  rawBody?: string
  contentType?: string
  signal?: AbortSignal
  /** 这次调用不记日志（轮询健康检查用它，避免把日志刷爆）。 */
  quiet?: boolean
}

/** 发一次非流式请求，返回解析后的 JSON。 */
async function request<T>(opts: RequestOptions): Promise<T> {
  const method = opts.method ?? 'GET'
  const started = performance.now()

  let res: Response
  try {
    res = await fetch(opts.path, {
      method,
      signal: opts.signal,
      headers: opts.form
        ? undefined
        : { 'Content-Type': opts.contentType ?? 'application/json' },
      body: opts.form ?? opts.rawBody ?? (opts.json === undefined ? undefined : JSON.stringify(opts.json)),
    })
  } catch (cause) {
    // 主动取消不算后端挂了。
    if (cause instanceof DOMException && cause.name === 'AbortError') {
      if (!opts.quiet) {
        pushLog({ method, path: opts.path, status: 0, elapsedMs: performance.now() - started, note: '已取消' })
      }
      throw cause
    }
    if (!opts.quiet) {
      pushLog({ method, path: opts.path, status: 0, elapsedMs: performance.now() - started, note: '连接失败' })
    }
    throw new OfflineError(cause)
  }

  const elapsedMs = performance.now() - started
  const text = await res.text()
  let parsed: unknown = undefined
  if (text) {
    try {
      parsed = JSON.parse(text)
    } catch {
      parsed = text
    }
  }

  if (!opts.quiet) {
    pushLog({
      method,
      path: opts.path,
      status: res.status,
      elapsedMs,
      note: res.ok ? undefined : errorText(res.status, parsed).slice(0, 120),
    })
  }

  if (!res.ok) {
    // proxy 转发失败 = 后端没起。抛 OfflineError，界面才会显示
    // 「后端未连接（http://127.0.0.1:8787）」而不是一句无用的 500。
    if (isProxyRefused(res.status, parsed)) throw new OfflineError(parsed)
    throw new HttpError(res.status, opts.path, errorText(res.status, parsed))
  }
  return parsed as T
}

// ---------------------------------------------------------------------------
// 端点
// ---------------------------------------------------------------------------

export function getHealth(signal?: AbortSignal): Promise<Health> {
  return request<Health>({ path: '/v1/health', signal, quiet: true })
}

export function getModels(signal?: AbortSignal): Promise<ModelList> {
  return request<ModelList>({ path: '/v1/models', signal })
}

/** 自家私有契约：`{session_id, text}` → `{reply}`。 */
export function postChat(sessionId: string, text: string, signal?: AbortSignal): Promise<ChatReply> {
  return request<ChatReply>({
    method: 'POST',
    path: '/v1/chat',
    json: { session_id: sessionId, text, platform: 'web' },
    signal,
  })
}

/** 非流式 OpenAI 兼容对话。 */
export function postChatCompletion(
  sessionId: string,
  text: string,
  signal?: AbortSignal,
): Promise<ChatCompletion> {
  return request<ChatCompletion>({
    method: 'POST',
    path: '/v1/chat/completions',
    json: {
      messages: [{ role: 'user', content: text }],
      stream: false,
      user: sessionId,
      metadata: { session_id: sessionId },
    },
    signal,
  })
}

export function deleteSession(sessionId: string): Promise<ClearResult> {
  return request<ClearResult>({
    method: 'DELETE',
    path: `/v1/session/${encodeURIComponent(sessionId)}`,
  })
}

/** 语音转文字。`file` 是录音 Blob。 */
export function postTranscription(file: Blob, filename: string, signal?: AbortSignal): Promise<{ text: string }> {
  const form = new FormData()
  form.append('file', file, filename)
  form.append('language', 'zh')
  form.append('response_format', 'json')
  return request<{ text: string }>({
    method: 'POST',
    path: '/v1/audio/transcriptions',
    form,
    signal,
  })
}

/** 文字转语音。返回音频 Blob。 */
export async function postSpeech(text: string, signal?: AbortSignal): Promise<Blob> {
  const method = 'POST'
  const path = '/v1/audio/speech'
  const started = performance.now()
  let res: Response
  try {
    res = await fetch(path, {
      method,
      signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ input: text }),
    })
  } catch (cause) {
    pushLog({ method, path, status: 0, elapsedMs: performance.now() - started, note: '连接失败' })
    throw new OfflineError(cause)
  }
  const elapsedMs = performance.now() - started
  if (!res.ok) {
    const text2 = await res.text().catch(() => '')
    let parsed: unknown = text2
    try {
      parsed = JSON.parse(text2)
    } catch {
      /* 原样当字符串 */
    }
    pushLog({ method, path, status: res.status, elapsedMs, note: errorText(res.status, parsed).slice(0, 120) })
    if (isProxyRefused(res.status, parsed)) throw new OfflineError(parsed)
    throw new HttpError(res.status, path, errorText(res.status, parsed))
  }
  const blob = await res.blob()
  pushLog({ method, path, status: res.status, elapsedMs, note: `${blob.size} 字节` })
  return blob
}

/** 前端可观测的里程碑，映射到 `jarvis-proto` 的阶段名。 */
export type StageEvent = 'accept' | 'plan' | 'queue' | 'run' | 'verify' | 'done'

/** 一次非流式请求的阶段回调。 */
export interface StageHooks {
  onStage?: (stage: StageEvent) => void
}

/** 流式一轮的结果：完整回复 + 帧数 + 收尾帧里的真实事实。 */
export interface StreamResult {
  reply: string
  frames: number
  /** 收尾帧的 `jarvis` 扩展。旧版后端不发这个键，此时为 `null`。 */
  jarvis: JarvisExt | null
}

/**
 * 流式对话（SSE）。
 *
 * 后端的流是**伪流式**：它先拿到完整回复，再按字符切块逐帧发（每帧约 12ms）。
 * 所以前端只要老老实实一帧一帧追加，就能得到打字效果。
 *
 * 阶段回调映射的是**前端能观测到的里程碑**，不是后端推送的阶段事件
 * （后端没有实时阶段推送通道）：
 * `plan` = 响应头到达 · `queue` = 首帧到达 · `run` = 持续接收增量 ·
 * `verify` = 收到 `finish_reason=stop` · `done` = 收到 `[DONE]`。
 *
 * **这些里程碑只是「在传输层看到了什么」**。执行部真实上报的阶段序列在
 * 收尾帧的 `jarvis.stages` 里 —— 拿到它之后，时间线以它为准（见
 * `JarvisContext` 的 `applyBackendStages`）。
 *
 * @returns 完整回复文本、帧数与收尾帧的 `jarvis` 扩展。通过 `onDelta` 增量回调。
 */
export async function streamChatCompletion(
  sessionId: string,
  text: string,
  onDelta: (delta: string) => void,
  signal?: AbortSignal,
  hooks?: StageHooks,
): Promise<StreamResult> {
  const method = 'POST'
  const path = '/v1/chat/completions'
  const started = performance.now()
  const stage = (s: StageEvent) => hooks?.onStage?.(s)

  stage('accept')

  let res: Response
  try {
    res = await fetch(path, {
      method,
      signal,
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
      body: JSON.stringify({
        messages: [{ role: 'user', content: text }],
        stream: true,
        user: sessionId,
        metadata: { session_id: sessionId },
      }),
    })
  } catch (cause) {
    if (cause instanceof DOMException && cause.name === 'AbortError') throw cause
    pushLog({ method, path, status: 0, elapsedMs: performance.now() - started, note: '连接失败' })
    throw new OfflineError(cause)
  }

  if (!res.ok || !res.body) {
    const raw = await res.text().catch(() => '')
    let parsed: unknown = raw
    try {
      parsed = JSON.parse(raw)
    } catch {
      /* 原样 */
    }
    const msg = errorText(res.status, parsed)
    pushLog({ method, path, status: res.status, elapsedMs: performance.now() - started, note: msg.slice(0, 120) })
    if (isProxyRefused(res.status, parsed)) throw new OfflineError(parsed)
    throw new HttpError(res.status, path, msg)
  }

  // 响应头到了：后端已经接下这一轮，正在等大脑出结果。
  stage('plan')

  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let reply = ''
  let frames = 0
  let sawStop = false
  let sawDone = false
  let jarvis: JarvisExt | null = null

  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })

      // SSE 帧以空行分隔；保留最后一段不完整的，等下一次 read。
      let sep = buffer.indexOf('\n\n')
      while (sep !== -1) {
        const rawFrame = buffer.slice(0, sep)
        buffer = buffer.slice(sep + 2)
        sep = buffer.indexOf('\n\n')

        for (const line of rawFrame.split('\n')) {
          if (!line.startsWith('data:')) continue
          const payload = line.slice(5).trim()
          if (!payload) continue
          if (payload === '[DONE]') {
            sawDone = true
            stage('done')
            continue
          }
          try {
            const chunk = JSON.parse(payload) as ChatCompletionChunk & { jarvis?: JarvisExt }
            const delta = chunk.choices?.[0]?.delta?.content
            if (delta) {
              frames += 1
              // 首帧 = 后端开始往回吐内容；之后进入持续接收。
              stage(frames === 1 ? 'queue' : 'run')
              reply += delta
              onDelta(delta)
            }
            if (chunk.choices?.[0]?.finish_reason === 'stop') {
              sawStop = true
              // 收尾帧才带 `jarvis`：真实耗时 / 是否下发任务 / 执行部阶段序列。
              // 增量帧里没有，也不该有 —— 那些值在一轮结束时才确定。
              if (chunk.jarvis) jarvis = chunk.jarvis
              stage('verify')
            }
          } catch {
            // 半帧不是错误：下一段到了再解析。
          }
        }
      }
    }
  } finally {
    reader.releaseLock()
  }

  // 流意外断了但没见到收尾帧：如实补一个 verify，让时间线不卡在 run。
  if (!sawStop) stage('verify')

  // # 为什么这里要判 sawDone
  //
  // `[DONE]` 帧出现时已经报过 `done` 了（见上面的分支）。无条件再报一次
  // 会让同一次调用发出两个 `done` 事件。
  //
  // 现在的消费方（`markStage`）有「同名阶段只记第一次」的守卫，所以重复
  // 暂时看不出问题。但那是消费方在替生产方兜底 —— 事件流本身应该诚实：
  // 一个阶段在一个回合里只发生一次。重复事件会让将来任何「按事件计数」
  // 或「按事件触发动作」的消费方出错，而那种错很难追到源头。
  if (!sawDone) stage('done')

  pushLog({
    method,
    path,
    status: res.status,
    elapsedMs: performance.now() - started,
    frames,
    note: frames ? `${frames} 帧` : undefined,
  })

  return { reply, frames, jarvis }
}

/** 探测后端是否在线（用于顶部连接指示，不进日志）。 */
export async function probeBackend(signal?: AbortSignal): Promise<Health> {
  return getHealth(signal)
}

/**
 * `GET /v1/session/{id}` —— 查一份会话历史。
 *
 * 后端现在真的实现了它（`server_mode::handle_session_info`）。不存在的会话
 * 回 `200 + exists: false` 而不是 404，所以这里按普通成功请求处理；
 * 只有真正的 4xx/5xx 才抛错。
 */
export function getSessionInfo(sessionId: string, signal?: AbortSignal): Promise<SessionInfo> {
  return request<SessionInfo>({ path: `/v1/session/${encodeURIComponent(sessionId)}`, signal })
}

/**
 * 旧版后端的会话查询（保留给「后端还没升级」的场景）。
 *
 * 老后端在这条路径上只挂了 DELETE，GET 会回 405。原样把状态码交回给调用方，
 * 由界面决定怎么讲 —— 不把它当异常抛掉，否则「后端版本旧」会显示成
 * 「请求失败」这种没有信息量的话。
 */
export async function getSessionRaw(
  sessionId: string,
  signal?: AbortSignal,
): Promise<{ status: number; ok: boolean; body: unknown }> {
  const method = 'GET'
  const path = `/v1/session/${encodeURIComponent(sessionId)}`
  const started = performance.now()
  let res: Response
  try {
    res = await fetch(path, { method, signal, headers: { Accept: 'application/json' } })
  } catch (cause) {
    pushLog({ method, path, status: 0, elapsedMs: performance.now() - started, note: '连接失败' })
    throw new OfflineError(cause)
  }
  const text = await res.text()
  let parsed: unknown = text
  try {
    parsed = JSON.parse(text)
  } catch {
    /* 原样当字符串 */
  }
  pushLog({
    method,
    path,
    status: res.status,
    elapsedMs: performance.now() - started,
    note: res.ok ? undefined : errorText(res.status, parsed).slice(0, 120),
  })
  if (!res.ok && isProxyRefused(res.status, parsed)) throw new OfflineError(parsed)
  return { status: res.status, ok: res.ok, body: parsed }
}

/** 把后端回报的阶段序列原样校验一遍，滤掉不认识的形状。 */
export function normalizeStages(raw: unknown): StageReport[] {
  if (!Array.isArray(raw)) return []
  const known = new Set(['running', 'ok', 'failed', 'stopped', 'skipped'])
  const out: StageReport[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const r = item as Record<string, unknown>
    if (typeof r.stage !== 'string') continue
    out.push({
      stage: r.stage,
      label: typeof r.label === 'string' ? r.label : '',
      status: (known.has(String(r.status)) ? r.status : 'ok') as StageReport['status'],
      detail: typeof r.detail === 'string' ? r.detail : '',
      elapsed_ms: typeof r.elapsed_ms === 'number' ? r.elapsed_ms : 0,
    })
  }
  return out
}

// ---------------------------------------------------------------------------
// 配置管理
// ---------------------------------------------------------------------------

/**
 * 读当前配置。
 *
 * 敏感值（api_key / token）**永远不会**以明文回来 —— 后端换成了
 * `{api_key_set, api_key_preview}`。前端不能假设它是字符串。
 */
export function getConfig(signal?: AbortSignal): Promise<ConfigView> {
  return request<ConfigView>({ path: '/v1/config', signal })
}

/**
 * 读可改字段的元数据。
 *
 * `reload` 字段决定前端怎么显示：`hot` 的改完立即生效，
 * `restart` 的必须明确告诉用户「改完要重启服务」——
 * 不说清的话，用户改了没反应会以为功能坏了。
 */
export function getConfigSchema(signal?: AbortSignal): Promise<ConfigSchema> {
  return request<ConfigSchema>({ path: '/v1/config/schema', signal })
}

/**
 * 局部更新配置。
 *
 * `patch` 的键是点路径（`llm.model`），值是新值。
 * 后端会：校验 → 备份 → 原子写回 → 热重载能热的部分。
 *
 * **写回会丢 TOML 注释**（toml crate 的行为），所以后端强制备份，
 * 响应里的 `backup_path` 要显示给用户。
 */
export function patchConfig(patch: Record<string, unknown>): Promise<PatchResult> {
  return request<PatchResult>({ method: 'PATCH', path: '/v1/config', json: patch })
}

/** 从文件重新加载（有人手改了 jarvis.toml 时用）。 */
export function reloadConfig(): Promise<PatchResult> {
  return request<PatchResult>({ method: 'POST', path: '/v1/config/reload', json: {} })
}

// ---------------------------------------------------------------------------
// 链接请求（`/v1/link`）
// ---------------------------------------------------------------------------

/**
 * 把一个「让 A 能用 B」的意图交给决策部判断。
 *
 * ## 为什么请求里要带上**全部**工具块，而不只是两端
 *
 * 决策部判断「能不能接」时可能需要看别的块（端口冲突、同一个服务被两个块
 * 指向）。只发两端等于让它猜，而猜错的代价是它给出一个看起来能用、
 * 实际装不上的接法。
 *
 * ## 为什么必须能取消
 *
 * 走 LLM 的那条路实测 3-13 秒。用户在这期间改主意是很正常的事 ——
 * 没有 `signal` 就只能干等，而干等 13 秒在界面上和「卡死」没有区别。
 *
 * ## 为什么 `ok: false` 不抛异常
 *
 * 后端把「连不上」表达成 `200 + ok:false`：它是一个**判断结果**，
 * 不是协议错误。只有网络层不通（`OfflineError`）与非 2xx（`HttpError`）
 * 才走异常分支。
 */
export function postLink(
  body: {
    from: string
    to: string
    note: string
    blocks: LinkBlockPayload[]
  },
  signal?: AbortSignal,
): Promise<LinkResponse> {
  return request<LinkResponse>({ method: 'POST', path: '/v1/link', json: body, signal })
}

// ---------------------------------------------------------------------------
// 适配器注册
// ---------------------------------------------------------------------------

/**
 * 列出在线适配器。
 *
 * 后端用心跳判定在线（默认 30s 心跳 / 90s 过期），
 * 所以这里的列表**可能不含刚崩掉的适配器** —— 显示「未接」是诚实的。
 */
export function getAdapters(signal?: AbortSignal): Promise<AdapterList> {
  return request<AdapterList>({ path: '/v1/adapters', signal })
}
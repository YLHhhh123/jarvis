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
  CronCreateBody,
  CronDeleteResult,
  CronJobResult,
  CronList,
  CronPatchBody,
  CronRunResult,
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
  KbDeleteResult,
  KbDocumentDetail,
  KbDocumentList,
  KbReembedResult,
  KbSearchRequest,
  KbSearchResult,
  KbStats,
  KbUploadRequest,
  KbUploadResult,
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

// ---------------------------------------------------------------------------
// 知识库（`/v1/kb/*`）
// ---------------------------------------------------------------------------
//
// 七个端点全部走 `authorize_config`（与 `/v1/config` 同一判据）：`[server.api_keys]`
// 非空时必须带 key。这里**不带鉴权头** —— 与现有的 `getConfig` / `postLink` 一致，
// 它们同样走 `authorize_config` 却也不带（后端只在配了 key 时才要求）。
//
// 知识库未启用时所有端点回 **503 + `code: "kb_disabled"`**。那不是「加载失败」——
// 路径是存在的，只是能力没开。调用方要按 `HttpError.status === 503` 分支，
// 显示「怎么开」而不是一句无用的错误。

/**
 * 知识库未启用（503）时抛的错。
 *
 * # 为什么单开一个类而不让调用方自己判 `status === 503`
 *
 * 503 本身是个很宽的状态码：网关过载、上游超时、反代自己回的 503 都可能。
 * 而「知识库没开」是一个**稳定的、可操作的**状态 —— 它意味着用户在
 * `jarvis.toml` 里加一行就能修好。把它和「服务暂时不行」混在一起，
 * 用户看到的就是「加载失败，请重试」这种他重试一百遍也没用的话。
 *
 * 注意 `isProxyRefused` 也会认 503：反代连不上后端时 body 里是
 * `proxy_error` / `ECONNREFUSED`，那种情况**先**在 `request` 里被拦成
 * `OfflineError`，走不到这里 —— 顺序是对的。
 */
export class KbDisabledError extends Error {
  override readonly name = 'KbDisabledError'
  constructor(
    readonly path: string,
    message: string,
  ) {
    super(message)
  }
}

/**
 * 知识库专用的请求：与 `request` 唯一的区别是**把 503 翻译成 `KbDisabledError`**。
 *
 * 为什么要复制一份而不是改 `request`：改公共函数会影响全部既有端点
 * （`/v1/health` 的 503 是真的「服务不可用」，翻译成「知识库未启用」是错的）。
 */
async function kbRequest<T>(opts: RequestOptions): Promise<T> {
  try {
    return await request<T>(opts)
  } catch (e) {
    if (e instanceof HttpError && e.status === 503) {
      throw new KbDisabledError(opts.path, e.message)
    }
    throw e
  }
}

/** `GET /v1/kb/documents` —— 文档列表（不含正文）。 */
export function getKbDocuments(signal?: AbortSignal): Promise<KbDocumentList> {
  return kbRequest<KbDocumentList>({ path: '/v1/kb/documents', signal })
}

/** `GET /v1/kb/documents/{id}` —— 详情 + 前 5 块预览。文档不存在时后端回 404。 */
export function getKbDocument(id: string, signal?: AbortSignal): Promise<KbDocumentDetail> {
  return kbRequest<KbDocumentDetail>({
    path: `/v1/kb/documents/${encodeURIComponent(id)}`,
    signal,
  })
}

/**
 * `POST /v1/kb/documents` —— 上传（JSON 路径）。
 *
 * 前端只走 `content` 纯文本：base64 会让请求体膨胀 33%，而上传上限只有 20 MiB。
 * 新建回 201、判重回 200 —— 两者都是成功，`request` 不区分。
 */
export function postKbDocument(body: KbUploadRequest, signal?: AbortSignal): Promise<KbUploadResult> {
  return kbRequest<KbUploadResult>({
    method: 'POST',
    path: '/v1/kb/documents',
    json: body,
    signal,
  })
}

/** `DELETE /v1/kb/documents/{id}` —— 删除。幂等：不存在也回 200 + `deleted: false`。 */
export function deleteKbDocument(id: string, signal?: AbortSignal): Promise<KbDeleteResult> {
  return kbRequest<KbDeleteResult>({
    method: 'DELETE',
    path: `/v1/kb/documents/${encodeURIComponent(id)}`,
    signal,
  })
}

/**
 * `POST /v1/kb/documents/{id}/reembed` —— 补嵌（嵌入服务恢复后用）。
 *
 * 没配嵌入服务时后端回 **400 + `no_embedder`**，不是 503 —— 那说明知识库
 * 本身是开的，只是没法生成向量。
 */
export function postKbReembed(id: string, signal?: AbortSignal): Promise<KbReembedResult> {
  return kbRequest<KbReembedResult>({
    method: 'POST',
    path: `/v1/kb/documents/${encodeURIComponent(id)}/reembed`,
    signal,
  })
}

/**
 * `POST /v1/kb/search` —— 语义检索。
 *
 * **没配嵌入服务时后端回 400 而不是返空**：静默返空会让「服务没配」
 * 表现得像「库里没有」。空 query 也是 400。
 */
export function postKbSearch(body: KbSearchRequest, signal?: AbortSignal): Promise<KbSearchResult> {
  return kbRequest<KbSearchResult>({
    method: 'POST',
    path: '/v1/kb/search',
    json: body,
    signal,
  })
}

/** `GET /v1/kb/stats` —— 统计。 */
export function getKbStats(signal?: AbortSignal): Promise<KbStats> {
  return kbRequest<KbStats>({ path: '/v1/kb/stats', signal })
}

// ---------------------------------------------------------------------------
// 定时任务（`/v1/cron*`）
// ---------------------------------------------------------------------------

/**
 * 调度器没启用时后端回 503 + `{error, code: "cron_disabled"}`。
 *
 * 导出它是为了让页面能**把「没开」和「加载失败」分开**：前者是一个
 * 正常的页面状态（去 jarvis.toml 里打开 `[cron] enabled = true` 即可），
 * 后者才该显示成错误。混在一起，用户会以为功能坏了。
 */
export function isCronDisabled(e: unknown): boolean {
  return e instanceof HttpError && e.status === 503
}

/** 列表。`jobs` 已按下次执行时间排好序，前端别重排。 */
export function getCronJobs(signal?: AbortSignal): Promise<CronList> {
  return request<CronList>({ path: '/v1/cron', signal })
}

/**
 * 新建。成功是 **201**，响应是 `{ok, job}`。
 *
 * 表达式写错时后端回 400，错误信息里**已经列出了支持的四种写法** ——
 * 前端原样显示，不要自己翻译（自己翻译会和后端漂移）。
 */
export function createCronJob(body: CronCreateBody, signal?: AbortSignal): Promise<CronJobResult> {
  return request<CronJobResult>({ method: 'POST', path: '/v1/cron', json: body, signal })
}

/**
 * 局部修改。**缺省 = 不动**，所以只发改动过的字段。
 *
 * `enabled: true` 会顺带清掉失败计数与禁用原因，并从现在重新算下次时间
 * —— 后端不保留旧的 `next_run_ms`，否则停了两周的任务会在启用瞬间被
 * 判成「早就该跑」。
 */
export function patchCronJob(
  id: string,
  body: CronPatchBody,
  signal?: AbortSignal,
): Promise<CronJobResult> {
  return request<CronJobResult>({
    method: 'PATCH',
    path: `/v1/cron/${encodeURIComponent(id)}`,
    json: body,
    signal,
  })
}

/** 删除。响应里的 `deleted` 是被删掉的那条，界面可以据此显示「删了谁」。 */
export function deleteCronJob(id: string, signal?: AbortSignal): Promise<CronDeleteResult> {
  return request<CronDeleteResult>({
    method: 'DELETE',
    path: `/v1/cron/${encodeURIComponent(id)}`,
    signal,
  })
}

/**
 * 立刻手动跑一次。
 *
 * # 三个必须知道的口径
 *
 * 1. **不豁免也不改 `enabled`**：停用的任务也能手动跑，这是「现在试一下」。
 * 2. **不改 `next_run_ms`**：手动跑不算「提前完成这一轮」，否则点两下就
 *    把今天的定时额度用光了。
 * 3. **200 不等于跑成了**：`ok` 只是 `status == "ok"`。执行失败 / 被跳过
 *    也是 200，要看 `status`。真正的 HTTP 错误只有 404（任务没了）、
 *    409（这个任务正在跑，等它跑完）、503（调度器没启用）。
 *
 * 一轮最长可以跑到 `[cron] job_timeout_seconds`（默认 180 秒），所以调用方
 * 必须传 `signal`，否则用户在这期间改主意只能干等。
 */
export function runCronJob(id: string, signal?: AbortSignal): Promise<CronRunResult> {
  return request<CronRunResult>({
    method: 'POST',
    path: `/v1/cron/${encodeURIComponent(id)}/run`,
    signal,
  })
}

// ---------------------------------------------------------------------------
// 插件管理（`/v1/plugins*`）
// ---------------------------------------------------------------------------
//
// 与 `/v1/config` 同一判据（`authorize_config`）：`[server.api_keys]` 非空时
// PATCH / DELETE 必须带 key。这里**不带鉴权头** —— 与既有的 `getConfig` /
// `postLink` / `patchConfig` 一致（后端只在配了 key 时才要求）。
//
// 三个 GET 不鉴权，PATCH 与 DELETE 鉴权；鉴权失败是 401，走普通 `HttpError`。

import type {
  ActivePlugins,
  PluginInUseBody,
  PluginList,
  PluginPatchResult,
  PluginUninstallResult,
} from './types'

/** `GET /v1/plugins` —— 插件启停状态 + `epoch` + `enabled_count` + 后端 `note`。 */
export function getPlugins(signal?: AbortSignal): Promise<PluginList> {
  return request<PluginList>({ path: '/v1/plugins', signal })
}

/**
 * `PATCH /v1/plugins` —— 改插件启停（**增量语义**）。
 *
 * # 为什么参数是 `changes` 而不是整张表
 *
 * 后端只改给出的那几个，没提到的保持原状。发全量等于把「我读到的旧值」
 * 写回去 —— 中间有竞态窗口，而且「只想关一个」会被迫先读全部状态。
 * 所以调用方**只发变化的那一个**。
 *
 * # 为什么空 `changes` 在这里就拦掉
 *
 * 后端对空 `changes` 回 400「changes 为空，没有要改的插件」。那是后端的行为，
 * 但前端不该发出这种注定失败的请求 —— 拦在这里，请求日志里就不会出现一条
 * 毫无意义的 400。
 */
export async function patchPlugins(
  changes: Record<string, boolean>,
  signal?: AbortSignal,
): Promise<PluginPatchResult> {
  if (Object.keys(changes).length === 0) {
    throw new Error('changes 为空：PATCH /v1/plugins 是增量语义，没有要改的插件就别发请求')
  }
  return request<PluginPatchResult>({
    method: 'PATCH',
    path: '/v1/plugins',
    json: { changes },
    signal,
  })
}

/**
 * `GET /v1/plugins/active` —— 哪些任务正在用哪些插件。
 *
 * 用户在「卸载被拒」之后需要知道**该停哪个任务**，那个信息只在这里。
 * 它与 `GET /v1/plugins` 分开，就是为了让「只想看开关状态」的人不必每次
 * 都拉这份明细 —— 需要时才查（页面提供手动刷新）。
 */
export function getActivePlugins(signal?: AbortSignal): Promise<ActivePlugins> {
  return request<ActivePlugins>({ path: '/v1/plugins/active', signal })
}

/**
 * 卸载被拒（409）：有运行中的任务正在用这个插件。
 *
 * # 为什么单开一个错误类而不让调用方自己判 `status === 409`
 *
 * 409 的**响应体**才是重点：后端在 `users` 里列出了是哪些任务、`hint` 里写了
 * 「先停掉它们」。而 `request` 抛的 `HttpError` 只留了一句 `errorText` ——
 * 那句话里没有结构化的 `users`，界面拿不到「该停哪个任务」。
 * 所以卸载这条路径自己发请求，把 409 的 body 整个留下。
 */
export class PluginInUseError extends Error {
  override readonly name = 'PluginInUseError'
  constructor(
    readonly path: string,
    readonly body: PluginInUseBody,
  ) {
    super(body.error)
  }

  /** 被拒绝卸载的插件 id。 */
  get plugin(): string {
    return this.body.plugin
  }

  /** 正在用它的任务（后端已排序，可复现）。 */
  get users(): string[] {
    return this.body.users ?? []
  }

  /** 后端给的操作路径，原样显示，别自己翻译。 */
  get hint(): string {
    return this.body.hint ?? ''
  }
}

/** 这次失败是不是「有任务在用，卸载被拒」。 */
export function isPluginInUse(e: unknown): e is PluginInUseError {
  return e instanceof PluginInUseError
}

/**
 * `DELETE /v1/plugins/{id}` —— 卸载一个插件。
 *
 * # 为什么它不走 `request`
 *
 * `request` 对非 2xx 一律抛 `HttpError(status, path, errorText(...))`，
 * 响应体里的 `users` / `hint` 就丢了。而 409 恰好是本模块**最重要**的分支：
 * 有任务在用时后端拒绝卸载（否则会出现「任务还在用、注册表里却没有」的怪
 * 状态），此时用户必须知道该停哪个任务。所以这里自己发一次请求，
 * 409 翻译成带完整 body 的 `PluginInUseError`，其余错误照旧。
 *
 * 成功响应是 `{ok, plugin, removed, note}`。`removed: false` 不是错误 ——
 * 那个 id 本来就不在开关表里（幂等）。
 */
export async function uninstallPlugin(
  id: string,
  signal?: AbortSignal,
): Promise<PluginUninstallResult> {
  const method = 'DELETE'
  const path = `/v1/plugins/${encodeURIComponent(id)}`
  const started = performance.now()

  let res: Response
  try {
    res = await fetch(path, {
      method,
      signal,
      headers: { 'Content-Type': 'application/json' },
    })
  } catch (cause) {
    // 主动取消不算后端挂了。
    if (cause instanceof DOMException && cause.name === 'AbortError') {
      pushLog({ method, path, status: 0, elapsedMs: performance.now() - started, note: '已取消' })
      throw cause
    }
    pushLog({ method, path, status: 0, elapsedMs: performance.now() - started, note: '连接失败' })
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

  pushLog({
    method,
    path,
    status: res.status,
    elapsedMs,
    note: res.ok ? undefined : errorText(res.status, parsed).slice(0, 120),
  })

  if (res.status === 409) {
    // 有任务在用 → 拒绝。body 整个留下：users / hint 是用户下一步的唯一依据。
    const b = (parsed && typeof parsed === 'object' ? parsed : {}) as Partial<PluginInUseBody>
    throw new PluginInUseError(path, {
      error: typeof b.error === 'string' ? b.error : '有运行中的任务在用这个插件，不能卸载',
      code: typeof b.code === 'string' ? b.code : 'plugin_in_use',
      plugin: typeof b.plugin === 'string' ? b.plugin : id,
      users: Array.isArray(b.users) ? b.users.filter((u): u is string => typeof u === 'string') : [],
      hint: typeof b.hint === 'string' ? b.hint : '',
    })
  }

  if (!res.ok) {
    if (isProxyRefused(res.status, parsed)) throw new OfflineError(parsed)
    throw new HttpError(res.status, path, errorText(res.status, parsed))
  }
  return parsed as PluginUninstallResult
}

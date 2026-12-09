import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { HttpError, OfflineError, streamChatCompletion } from './client'
import type { StageEvent } from './client'

/**
 * 造一个可控的 Response：body 是一串可以分段吐出的字节。
 *
 * # 为什么不用真 fetch
 *
 * 这里要测的不是网络，而是**分帧逻辑**。真发 HTTP 反而测不准 ——
 * 网络怎么切包我们控制不了，而分帧 bug 恰恰只在「切在特定位置」时
 * 才暴露（比如 `data:` 被切在两个 read 之间）。
 */
function sseResponse(chunks: string[], opts: { status?: number; ok?: boolean } = {}) {
  const enc = new TextEncoder()
  let i = 0
  const body = {
    getReader() {
      return {
        read: async () => {
          if (i >= chunks.length) return { done: true, value: undefined }
          return { done: false, value: enc.encode(chunks[i++]) }
        },
        releaseLock: () => {},
      }
    },
  } as unknown as ReadableStream<Uint8Array>
  return {
    ok: opts.ok ?? true,
    status: opts.status ?? 200,
    body,
    text: async () => chunks.join(''),
  } as unknown as Response
}

/** 一条正常的增量帧。 */
function deltaFrame(content: string): string {
  return `data: ${JSON.stringify({ choices: [{ delta: { content } }] })}\n\n`
}

/** 收尾帧。 */
function stopFrame(jarvis?: unknown): string {
  const body: Record<string, unknown> = { choices: [{ delta: {}, finish_reason: 'stop' }] }
  if (jarvis) body.jarvis = jarvis
  return `data: ${JSON.stringify(body)}\n\n`
}

const DONE = 'data: [DONE]\n\n'

let origFetch: typeof globalThis.fetch
let stages: StageEvent[]

beforeEach(() => {
  origFetch = globalThis.fetch
  stages = []
})

afterEach(() => {
  globalThis.fetch = origFetch
  vi.restoreAllMocks()
})

function mockFetch(res: Response | (() => Promise<never>)) {
  globalThis.fetch = (async () => {
    if (typeof res === 'function') return res()
    return res
  }) as unknown as typeof fetch
}

/** 跑一次流式调用，收集增量。 */
async function run(chunks: string[], opts: { status?: number; ok?: boolean } = {}) {
  mockFetch(sseResponse(chunks, opts))
  const deltas: string[] = []
  const result = await streamChatCompletion('s1', 'hi', (d) => deltas.push(d), undefined, {
    onStage: (s) => stages.push(s),
  })
  return { result, deltas }
}

describe('streamChatCompletion — 正常路径', () => {
  it('拼出完整回复', async () => {
    const { result, deltas } = await run([
      deltaFrame('你'),
      deltaFrame('好'),
      stopFrame(),
      DONE,
    ])
    expect(result.reply).toBe('你好')
    expect(deltas).toEqual(['你', '好'])
    expect(result.frames).toBe(2)
  })

  it('多帧拼在一个 read 里也能拆开', async () => {
    // 真实网络一次 read 常常带回好几帧。
    const { result } = await run([deltaFrame('a') + deltaFrame('b') + deltaFrame('c') + DONE])
    expect(result.reply).toBe('abc')
    expect(result.frames).toBe(3)
  })

  it('空 delta 不计帧', async () => {
    // OpenAI 的收尾帧 delta 是空对象 `{}`，不能算一帧内容。
    const { result } = await run([
      deltaFrame('x'),
      `data: ${JSON.stringify({ choices: [{ delta: {} }] })}\n\n`,
      DONE,
    ])
    expect(result.frames).toBe(1)
  })

  it('只有 [DONE] 没有内容时回复为空串', async () => {
    const { result } = await run([DONE])
    expect(result.reply).toBe('')
    expect(result.frames).toBe(0)
  })

  it('流为空时的返回', async () => {
    const { result } = await run([])
    expect(result.reply).toBe('')
    expect(result.frames).toBe(0)
    expect(result.jarvis).toBeNull()
  })
})

describe('streamChatCompletion — 跨 read 边界', () => {
  it('一帧被切成两半仍能拼回', async () => {
    // # 这是本文件最重要的一条
    //
    // 实现里保留了 buffer 的「不完整尾巴」，等下一次 read 再拼。
    // 若哪天有人「优化」成每 read 直接 split，这条会挂。
    const full = deltaFrame('完整内容')
    const cut = Math.floor(full.length / 2)
    const { result } = await run([full.slice(0, cut), full.slice(cut), DONE])
    expect(result.reply).toBe('完整内容')
  })

  it('切在 data: 前缀中间', async () => {
    const full = deltaFrame('x')
    // 切在 "da|ta:" 之间
    const { result } = await run([full.slice(0, 2), full.slice(2), DONE])
    expect(result.reply).toBe('x')
  })

  it('切在 JSON 中间', async () => {
    const full = deltaFrame('内容')
    const cut = full.indexOf('content') + 4
    const { result } = await run([full.slice(0, cut), full.slice(cut), DONE])
    expect(result.reply).toBe('内容')
  })

  it('逐字节喂也能拼对', async () => {
    // 最极端的情况：每个字节一个 read。分帧逻辑不该依赖切包位置。
    const full = deltaFrame('ab') + DONE
    const chunks = Array.from(full)
    const { result } = await run(chunks)
    expect(result.reply).toBe('ab')
  })

  it('帧分隔符被切开（\\n 与 \\n 分属两次 read）', async () => {
    const full = deltaFrame('y') // 以 \n\n 结尾
    const cut = full.length - 1 // 只留最后一个 \n 到下个 read
    const { result } = await run([full.slice(0, cut), full.slice(cut), DONE])
    expect(result.reply).toBe('y')
  })
})

describe('streamChatCompletion — 收尾帧的 jarvis 扩展', () => {
  it('从 finish_reason=stop 的帧里取 jarvis', async () => {
    const ext = { elapsed_ms: 1234, stages: [{ stage: 'decide', status: 'ok' }] }
    const { result } = await run([deltaFrame('a'), stopFrame(ext), DONE])
    expect(result.jarvis).toEqual(ext)
  })

  it('增量帧里的 jarvis 不算数（只认收尾帧）', async () => {
    // 增量帧哪怕带了 jarvis，也是不完整的中间值。
    const bogus = { elapsed_ms: 1 }
    const { result } = await run([
      `data: ${JSON.stringify({ choices: [{ delta: { content: 'a' } }], jarvis: bogus })}\n\n`,
      stopFrame({ elapsed_ms: 999 }),
      DONE,
    ])
    expect(result.jarvis).toEqual({ elapsed_ms: 999 })
  })

  it('没有收尾帧时 jarvis 为 null', async () => {
    const { result } = await run([deltaFrame('a'), DONE])
    expect(result.jarvis).toBeNull()
  })
})

describe('streamChatCompletion — 阶段回调', () => {
  it('里程碑按顺序到达', async () => {
    await run([deltaFrame('a'), deltaFrame('b'), stopFrame(), DONE])
    expect(stages).toEqual(['accept', 'plan', 'queue', 'run', 'verify', 'done'])
  })

  it('首帧报 queue，之后报 run', async () => {
    // 这两个阶段的区别是「刚开始」与「正在收」——
    // 界面上一个是「已排队」一个是「执行中」。
    await run([deltaFrame('a'), deltaFrame('b'), deltaFrame('c'), DONE])
    expect(stages.filter((s) => s === 'queue')).toHaveLength(1)
    expect(stages.filter((s) => s === 'run')).toHaveLength(2)
  })

  it('流意外断了也补 verify 与 done（时间线不卡在 run）', async () => {
    // 没见到 finish_reason=stop 就结束 —— 这是「连接被掐断」的典型症状。
    await run([deltaFrame('a')])
    expect(stages).toContain('verify')
    expect(stages[stages.length - 1]).toBe('done')
  })

  it('没有 hooks 时不炸', async () => {
    mockFetch(sseResponse([deltaFrame('a'), DONE]))
    await expect(streamChatCompletion('s', 'hi', () => {})).resolves.toBeDefined()
  })
})

describe('streamChatCompletion — 错误路径', () => {
  it('非 2xx 抛 HttpError，带后端给的文案', async () => {
    mockFetch(
      sseResponse([JSON.stringify({ error: '模型不存在' })], { ok: false, status: 400 }),
    )
    await expect(streamChatCompletion('s', 'hi', () => {})).rejects.toThrow(HttpError)
    await expect(streamChatCompletion('s', 'hi', () => {})).rejects.toThrow('模型不存在')
  })

  it('proxy 报错时抛 OfflineError 而不是 HttpError', async () => {
    // 后端没起与后端报 500 是两件事，界面上要显示不同的东西。
    mockFetch(
      sseResponse(['connect ECONNREFUSED 127.0.0.1:8787'], { ok: false, status: 502 }),
    )
    await expect(streamChatCompletion('s', 'hi', () => {})).rejects.toThrow(OfflineError)
  })

  it('fetch 本身抛错时转成 OfflineError', async () => {
    mockFetch(() => Promise.reject(new TypeError('fetch failed')))
    await expect(streamChatCompletion('s', 'hi', () => {})).rejects.toThrow(OfflineError)
  })

  it('AbortError 原样透传（不当成掉线）', async () => {
    // 用户主动取消不是故障 —— 转成 OfflineError 会弹「后端未连接」，
    // 那是误报。
    mockFetch(() => Promise.reject(new DOMException('aborted', 'AbortError')))
    await expect(streamChatCompletion('s', 'hi', () => {})).rejects.toSatisfy(
      (e: unknown) => e instanceof DOMException && e.name === 'AbortError',
    )
  })

  it('没有 body 的响应算错误', async () => {
    globalThis.fetch = (async () =>
      ({ ok: true, status: 200, body: null, text: async () => '' }) as unknown as Response) as never
    await expect(streamChatCompletion('s', 'hi', () => {})).rejects.toThrow(HttpError)
  })

  it('坏帧被跳过，好的照收', async () => {
    // 半帧、非法 JSON 都不该让整轮失败 —— 已经收到的内容仍然有效。
    const { result } = await run([
      deltaFrame('好'),
      'data: {坏掉的JSON\n\n',
      deltaFrame('的'),
      DONE,
    ])
    expect(result.reply).toBe('好的')
  })

  it('非 data: 行被忽略（SSE 还有 event: / id: / 注释）', async () => {
    const { result } = await run([
      ': 这是注释\n\n',
      'event: message\n\n',
      'id: 42\n\n',
      deltaFrame('x'),
      DONE,
    ])
    expect(result.reply).toBe('x')
  })
})

describe('streamChatCompletion — 请求体', () => {
  it('带上 stream:true 与 session 标识', async () => {
    let captured: RequestInit | undefined
    globalThis.fetch = (async (_url: string, init: RequestInit) => {
      captured = init
      return sseResponse([DONE])
    }) as never

    await streamChatCompletion('sess-9', '你好', () => {})
    const body = JSON.parse(String(captured!.body))
    expect(body.stream).toBe(true)
    expect(body.messages).toEqual([{ role: 'user', content: '你好' }])
    // session 在三个地方各有用处：user 给计费口径，metadata 给后端路由。
    expect(body.user).toBe('sess-9')
    expect(body.metadata).toEqual({ session_id: 'sess-9' })
  })

  it('Accept 头声明要事件流', async () => {
    let captured: RequestInit | undefined
    globalThis.fetch = (async (_url: string, init: RequestInit) => {
      captured = init
      return sseResponse([DONE])
    }) as never

    await streamChatCompletion('s', 'hi', () => {})
    expect((captured!.headers as Record<string, string>).Accept).toBe('text/event-stream')
  })
})

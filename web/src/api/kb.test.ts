import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import {
  deleteKbDocument,
  getKbDocument,
  getKbDocuments,
  getKbStats,
  HttpError,
  KbDisabledError,
  OfflineError,
  postKbDocument,
  postKbReembed,
  postKbSearch,
} from './client'

/**
 * 知识库 API 层的单测。
 *
 * # 为什么这层值得单独测
 *
 * KB 端点有一个**别的端点没有**的特性：知识库没启用时它们全部回 503。
 * 而 `request` 把 503 当成普通的 `HttpError` 抛 —— 界面如果按 `HttpError`
 * 处理，用户看到的就是「加载失败」，而他真正要做的是在 `jarvis.toml` 里
 * 加一行再重启。所以这层多了一个 `kbRequest` 把 503 翻译成 `KbDisabledError`，
 * 而**翻译的边界**就是这组测试要守的：
 *
 * 1. 503 + 后端自己的文案 → `KbDisabledError`（这是「没开」）；
 * 2. 503 + 反代报错文案 → `OfflineError`（这是「后端没起」，别认错）；
 * 3. 400 / 401 / 404 / 500 → 原样 `HttpError`（这些都不是「没开」）。
 *
 * 把 1 和 2 搞混的后果很具体：知识库没开会被显示成「后端未连接」，
 * 用户去查端口；后端没起会被显示成「知识库未启用」，用户去改配置。
 * 两个方向都把人引向错误的排查路径。
 */

interface Call {
  url: string
  method: string
  body: string | undefined
}

let calls: Call[]
let origFetch: typeof globalThis.fetch

/** 造一个只有 `request` 用得到的字段的 Response。 */
function resp(status: number, body: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => (typeof body === 'string' ? body : JSON.stringify(body)),
  } as unknown as Response
}

/** 装一个按「METHOD 路径」分派的假 fetch。 */
function install(routes: Record<string, (init?: RequestInit) => Response>) {
  globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
    const u = String(url)
    const method = (init?.method ?? 'GET').toUpperCase()
    calls.push({
      url: u,
      method,
      body: typeof init?.body === 'string' ? init.body : undefined,
    })
    const hit = routes[`${method} ${u}`]
    if (!hit) return resp(404, { error: `测试没挂这条路由：${method} ${u}`, code: 'not_found' })
    return hit(init)
  }) as unknown as typeof fetch
}

const DOC = {
  id: 'doc-1',
  title: '运维手册.md',
  format: 'md',
  sha256: 'a'.repeat(64),
  created_at_ms: 1_700_000_000_000,
  chunk_count: 2,
  bytes: 2048,
}

beforeEach(() => {
  calls = []
  origFetch = globalThis.fetch
})

afterEach(() => {
  globalThis.fetch = origFetch
})

// ---------------------------------------------------------------------------
// 端点形状
// ---------------------------------------------------------------------------

describe('KB 端点的路径与方法', () => {
  it('列表：GET /v1/kb/documents，原样返回 documents / count', async () => {
    install({
      'GET /v1/kb/documents': () => resp(200, { documents: [DOC], count: 1 }),
    })
    const r = await getKbDocuments()
    expect(r.documents).toHaveLength(1)
    expect(r.documents[0].title).toBe('运维手册.md')
    expect(r.count).toBe(1)
    expect(calls[0]).toMatchObject({ url: '/v1/kb/documents', method: 'GET' })
    // 列表请求不该带 body
    expect(calls[0].body).toBeUndefined()
  })

  it('详情：GET /v1/kb/documents/{id}', async () => {
    install({
      'GET /v1/kb/documents/doc-1': () =>
        resp(200, {
          document: DOC,
          chunks_preview: [{ ordinal: 0, preview: 'x', chars: 1, embedded: false }],
          chunks_total: 1,
          chunks_embedded: 0,
          preview_truncated: false,
        }),
    })
    const r = await getKbDocument('doc-1')
    expect(r.chunks_preview[0].embedded).toBe(false)
    expect(r.chunks_total).toBe(1)
  })

  it('详情与删除的 id 走 encodeURIComponent（id 里可能有斜杠 / 空格）', async () => {
    install({
      'GET /v1/kb/documents/a%2Fb%20c': () =>
        resp(200, {
          document: DOC,
          chunks_preview: [],
          chunks_total: 0,
          chunks_embedded: 0,
          preview_truncated: false,
        }),
    })
    await getKbDocument('a/b c')
    expect(calls[0].url).toBe('/v1/kb/documents/a%2Fb%20c')
  })

  it('上传：POST /v1/kb/documents，正文走 content 而不是 content_base64', async () => {
    install({
      'POST /v1/kb/documents': () =>
        resp(201, {
          document: DOC,
          deduped: false,
          embedded_chunks: 2,
          chunk_count: 2,
          source: 'json',
        }),
    })
    const r = await postKbDocument({ title: '运维手册.md', content: '服务监听 8080' })
    expect(r.source).toBe('json')
    const body = JSON.parse(calls[0].body!)
    expect(body).toEqual({ title: '运维手册.md', content: '服务监听 8080' })
    // base64 会让请求体膨胀 33%，前端刻意不走那条路
    expect(body.content_base64).toBeUndefined()
  })

  it('上传：判重回 200 也照常解析（不是只有 201 才算成功）', async () => {
    install({
      'POST /v1/kb/documents': () =>
        resp(200, {
          document: DOC,
          deduped: true,
          embedded_chunks: 0,
          chunk_count: 2,
          source: 'json',
        }),
    })
    const r = await postKbDocument({ content: '同一份内容' })
    expect(r.deduped).toBe(true)
  })

  it('上传：可选的 stats / embed_error / warning 缺键时不炸', async () => {
    install({
      'POST /v1/kb/documents': () =>
        resp(201, {
          document: DOC,
          deduped: false,
          embedded_chunks: 0,
          chunk_count: 2,
          source: 'json',
        }),
    })
    const r = await postKbDocument({ content: 'x' })
    expect(r.stats).toBeUndefined()
    expect(r.embed_error).toBeUndefined()
    expect(r.warning).toBeUndefined()
  })

  it('删除：DELETE /v1/kb/documents/{id}', async () => {
    install({
      'DELETE /v1/kb/documents/doc-1': () => resp(200, { deleted: true, id: 'doc-1' }),
    })
    const r = await deleteKbDocument('doc-1')
    expect(r.deleted).toBe(true)
    expect(calls[0].method).toBe('DELETE')
  })

  it('删除是幂等的：不存在也回 200 + deleted:false，不是错误', async () => {
    install({
      'DELETE /v1/kb/documents/ghost': () => resp(200, { deleted: false, id: 'ghost' }),
    })
    const r = await deleteKbDocument('ghost')
    expect(r.deleted).toBe(false)
  })

  it('补嵌：POST /v1/kb/documents/{id}/reembed', async () => {
    install({
      'POST /v1/kb/documents/doc-1/reembed': () => resp(200, { id: 'doc-1', embedded_chunks: 2 }),
    })
    const r = await postKbReembed('doc-1')
    expect(r.embedded_chunks).toBe(2)
    expect(calls[0].url).toBe('/v1/kb/documents/doc-1/reembed')
    expect(calls[0].method).toBe('POST')
  })

  it('检索：POST /v1/kb/search，带 query / top_k / doc_id', async () => {
    install({
      'POST /v1/kb/search': () =>
        resp(200, {
          query: '端口',
          hits: [
            {
              doc_id: 'doc-1',
              doc_title: '运维手册.md',
              chunk_ordinal: 1,
              text: '服务监听 8080',
              score: 0.81,
            },
          ],
          count: 1,
        }),
    })
    const r = await postKbSearch({ query: '端口', top_k: 3, doc_id: 'doc-1' })
    expect(r.hits[0].chunk_ordinal).toBe(1)
    expect(JSON.parse(calls[0].body!)).toEqual({ query: '端口', top_k: 3, doc_id: 'doc-1' })
  })

  it('检索：只给 query 时不塞 top_k / doc_id（缺省走后端配置）', async () => {
    install({ 'POST /v1/kb/search': () => resp(200, { query: 'q', hits: [], count: 0 }) })
    await postKbSearch({ query: 'q' })
    expect(JSON.parse(calls[0].body!)).toEqual({ query: 'q' })
  })

  it('统计：GET /v1/kb/stats', async () => {
    install({
      'GET /v1/kb/stats': () =>
        resp(200, {
          documents: 1,
          chunks: 2,
          embedded_chunks: 1,
          bytes: 2048,
          search_available: true,
          all_embedded: false,
        }),
    })
    const r = await getKbStats()
    expect(r.search_available).toBe(true)
    expect(r.all_embedded).toBe(false)
  })
})

// ---------------------------------------------------------------------------
// 503 的翻译边界
// ---------------------------------------------------------------------------

describe('503 → KbDisabledError', () => {
  const disabledBody = {
    error: '知识库未启用：请在配置里加 [knowledge] enabled = true 并重启',
    code: 'kb_disabled',
  }

  it('统计端点的 503 变成 KbDisabledError，并带着后端原话', async () => {
    install({ 'GET /v1/kb/stats': () => resp(503, disabledBody) })
    const err = await getKbStats().catch((e: unknown) => e)
    expect(err).toBeInstanceOf(KbDisabledError)
    expect((err as KbDisabledError).message).toContain('[knowledge]')
    expect((err as KbDisabledError).path).toBe('/v1/kb/stats')
  })

  it('列表 / 详情 / 上传 / 删除 / 补嵌 / 检索 全部一样翻', async () => {
    install({
      'GET /v1/kb/documents': () => resp(503, disabledBody),
      'GET /v1/kb/documents/doc-1': () => resp(503, disabledBody),
      'POST /v1/kb/documents': () => resp(503, disabledBody),
      'DELETE /v1/kb/documents/doc-1': () => resp(503, disabledBody),
      'POST /v1/kb/documents/doc-1/reembed': () => resp(503, disabledBody),
      'POST /v1/kb/search': () => resp(503, disabledBody),
    })
    const results = await Promise.allSettled([
      getKbDocuments(),
      getKbDocument('doc-1'),
      postKbDocument({ content: 'x' }),
      deleteKbDocument('doc-1'),
      postKbReembed('doc-1'),
      postKbSearch({ query: 'q' }),
    ])
    for (const r of results) {
      expect(r.status).toBe('rejected')
      expect((r as PromiseRejectedResult).reason).toBeInstanceOf(KbDisabledError)
    }
  })

  it('503 + 反代报错文案是 OfflineError，不是 KbDisabledError', async () => {
    // # 为什么这条最重要
    //
    // `isProxyRefused` 也认 503。反代连不上后端时 body 里是 proxy_error /
    // ECONNREFUSED —— 那是「后端没起」，不是「知识库没开」。
    // 认错的话，用户会去改 jarvis.toml，而真正的问题是服务没启动。
    install({
      'GET /v1/kb/stats': () => resp(503, { error: 'proxy_error: connect ECONNREFUSED 127.0.0.1:8787' }),
    })
    const err = await getKbStats().catch((e: unknown) => e)
    expect(err).toBeInstanceOf(OfflineError)
    expect(err).not.toBeInstanceOf(KbDisabledError)
  })

  it('400 / 401 / 404 / 500 原样是 HttpError（都不该被当成「没开」）', async () => {
    const cases: Array<[number, unknown]> = [
      [400, { error: '未配置嵌入服务，无法生成向量', code: 'no_embedder' }],
      [401, { error: 'unauthorized' }],
      [404, { error: '文档 ghost 不存在', code: 'not_found' }],
      [500, { error: 'store_error: 磁盘满', code: 'store_error' }],
    ]
    for (const [status, body] of cases) {
      install({ 'GET /v1/kb/stats': () => resp(status, body) })
      const err = await getKbStats().catch((e: unknown) => e)
      expect(err).toBeInstanceOf(HttpError)
      expect(err).not.toBeInstanceOf(KbDisabledError)
      expect((err as HttpError).status).toBe(status)
    }
  })

  it('网络层抛错是 OfflineError', async () => {
    globalThis.fetch = (async () => {
      throw new TypeError('fetch failed')
    }) as unknown as typeof fetch
    const err = await getKbDocuments().catch((e: unknown) => e)
    expect(err).toBeInstanceOf(OfflineError)
    expect(err).not.toBeInstanceOf(KbDisabledError)
  })

  it('取消（AbortError）原样抛出，不被翻译成任何 KB 错误', async () => {
    globalThis.fetch = (async () => {
      throw new DOMException('aborted', 'AbortError')
    }) as unknown as typeof fetch
    const err = await getKbDocuments().catch((e: unknown) => e)
    expect(err).not.toBeInstanceOf(KbDisabledError)
    expect(err).not.toBeInstanceOf(OfflineError)
    expect((err as DOMException).name).toBe('AbortError')
  })

  it('KbDisabledError 是 Error 的子类，catch 得到', async () => {
    install({ 'GET /v1/kb/stats': () => resp(503, disabledBody) })
    await expect(getKbStats()).rejects.toBeInstanceOf(Error)
    await expect(getKbStats()).rejects.toBeInstanceOf(KbDisabledError)
  })
})

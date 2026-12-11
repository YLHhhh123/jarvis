import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  getActivePlugins,
  getPlugins,
  HttpError,
  isPluginInUse,
  OfflineError,
  patchPlugins,
  PluginInUseError,
  uninstallPlugin,
} from './client'

/**
 * 插件 API 层的线路契约。
 *
 * # 为什么这层值得单独测
 *
 * 四个函数里有两个是 `request<T>` 的一行封装，另两个不是 —— 而「不是」的那两个
 * 恰好是本模块最容易出错的地方：
 *
 * 1. **PATCH 发全量** —— 后端是增量语义，只改给出的那几个。把整张表发过去
 *    等于把「我读到的旧值」写回去，中间有竞态窗口。这类错在类型上完全看不出来，
 *    只有请求体断言能守住。
 * 2. **空 `changes` 也要发** —— 后端对空 changes 回 400。前端不该发这种
 *    注定失败的请求，所以 `patchPlugins` 自己拦。
 * 3. **409 的响应体被 `HttpError` 吃掉** —— `request` 只留一句 `errorText`，
 *    而 409 的 body 里的 `users` / `hint` 才是用户下一步（「该停哪个任务」）
 *    的唯一依据。`uninstallPlugin` 因此不走 `request`，这条测试守的就是
 *    「409 的 body 必须原样留住」。
 *
 * 第 3 条是本模块最重要的约束：后端拒绝卸载是因为「任务还在用、注册表里却
 * 没有」是个极难排查的怪状态。
 */

interface Call {
  url: string
  method: string
  body: string | undefined
  signal: AbortSignal | null | undefined
}

let calls: Call[]
let originalFetch: typeof globalThis.fetch

/** 装一个按「METHOD 路径」分派的假 fetch；没挂的路由回 404（测试自己会撞上）。 */
function install(routes: Record<string, (init?: RequestInit) => Response>) {
  globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
    const u = String(url)
    const method = (init?.method ?? 'GET').toUpperCase()
    calls.push({
      url: u,
      method,
      body: typeof init?.body === 'string' ? init.body : undefined,
      signal: init?.signal,
    })
    const hit = routes[`${method} ${u}`]
    if (!hit) {
      return new Response(JSON.stringify({ error: `测试没挂这条路由：${method} ${u}` }), {
        status: 404,
        headers: { 'content-type': 'application/json' },
      })
    }
    return hit(init)
  }) as unknown as typeof fetch
}

function json(status: number, body: unknown): Response {
  return new Response(typeof body === 'string' ? body : JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

/** 最近一次请求的 JSON 体。 */
function lastBody(): Record<string, unknown> {
  return JSON.parse(String(calls[calls.length - 1]!.body)) as Record<string, unknown>
}

const LIST = {
  ok: true,
  epoch: 7,
  enabled_count: 2,
  plugins: [
    { id: 'tools-builtin', enabled: true },
    { id: 'recall-vector', enabled: true },
    { id: 'web-search', enabled: false },
  ],
  note: '改动对正在跑的任务不生效，下一个任务开始时生效',
}

/** 后端 409 的真实形状（逐字抄 `server_mode.rs::handle_plugins_uninstall`）。 */
const IN_USE = {
  error:
    '插件 "recall-vector" 正被 2 个运行中的任务使用（turn-a、turn-b），不能卸载。需要先强制停止这些任务，或等它们跑完。',
  code: 'plugin_in_use',
  plugin: 'recall-vector',
  users: ['turn-a', 'turn-b'],
  hint: '先停止这些任务（POST /v1/session/{id}/abort 或等它们跑完），再卸载',
}

beforeEach(() => {
  calls = []
  originalFetch = globalThis.fetch
})

afterEach(() => {
  globalThis.fetch = originalFetch
  vi.restoreAllMocks()
})

// ---------------------------------------------------------------------------
// GET /v1/plugins
// ---------------------------------------------------------------------------

describe('getPlugins', () => {
  it('打 GET /v1/plugins 且不带请求体', async () => {
    install({ 'GET /v1/plugins': () => json(200, LIST) })
    const r = await getPlugins()

    expect(calls).toHaveLength(1)
    expect(calls[0]!.url).toBe('/v1/plugins')
    expect(calls[0]!.method).toBe('GET')
    expect(calls[0]!.body).toBeUndefined()
    expect(r.plugins).toHaveLength(3)
    expect(r.epoch).toBe(7)
    expect(r.enabled_count).toBe(2)
  })

  it('note 原样带回（前端不翻译，这里也不能改写）', async () => {
    install({ 'GET /v1/plugins': () => json(200, LIST) })
    const r = await getPlugins()
    expect(r.note).toBe('改动对正在跑的任务不生效，下一个任务开始时生效')
  })

  it('把 signal 透传给 fetch', async () => {
    install({ 'GET /v1/plugins': () => json(200, LIST) })
    const ctrl = new AbortController()
    await getPlugins(ctrl.signal)
    expect(calls[0]!.signal).toBe(ctrl.signal)
  })

  it('后端没起时是 OfflineError', async () => {
    globalThis.fetch = (async () => {
      throw new TypeError('fetch failed')
    }) as unknown as typeof fetch
    await expect(getPlugins()).rejects.toBeInstanceOf(OfflineError)
  })
})

// ---------------------------------------------------------------------------
// PATCH /v1/plugins
// ---------------------------------------------------------------------------

describe('patchPlugins', () => {
  it('打 PATCH /v1/plugins，请求体是 {changes}', async () => {
    install({
      'PATCH /v1/plugins': () =>
        json(200, { ok: true, changed: 1, epoch: 8, note: '已保存。正在跑的任务不受影响，下一个任务开始生效。' }),
    })
    const r = await patchPlugins({ 'web-search': true })

    expect(calls[0]!.url).toBe('/v1/plugins')
    expect(calls[0]!.method).toBe('PATCH')
    expect(lastBody()).toEqual({ changes: { 'web-search': true } })
    expect(r.changed).toBe(1)
    expect(r.epoch).toBe(8)
    // 改动后的 epoch 一定比读到的旧值大 —— 页面据此判断列表是否过期
    expect(r.epoch).toBeGreaterThan(LIST.epoch)
  })

  it('只发变化的那一个，绝不发全量', async () => {
    // # 这条守的是 PATCH 的增量语义
    //
    // 后端只改给出的那几个。把整张表发过去等于把「我读到的旧值」写回去 ——
    // 中间有竞态窗口，而且「只想关一个」会被迫先读全部状态。
    install({
      'PATCH /v1/plugins': () => json(200, { ok: true, changed: 1, epoch: 8, note: 'n' }),
    })
    await patchPlugins({ 'tools-builtin': false })

    const changes = lastBody().changes as Record<string, unknown>
    expect(Object.keys(changes)).toEqual(['tools-builtin'])
    expect(changes['tools-builtin']).toBe(false)
    // 另外两个插件压根不该出现在请求里
    expect(changes).not.toHaveProperty('recall-vector')
    expect(changes).not.toHaveProperty('web-search')
  })

  it('允许多个键（值必须都是布尔）', async () => {
    install({
      'PATCH /v1/plugins': () => json(200, { ok: true, changed: 2, epoch: 9, note: 'n' }),
    })
    await patchPlugins({ a: true, b: false })
    expect(lastBody()).toEqual({ changes: { a: true, b: false } })
  })

  it('空 changes 在前端就拦掉，不发请求', async () => {
    // 后端对空 changes 回 400「changes 为空，没有要改的插件」。
    // 前端不该发这种注定失败的请求 —— 拦在这里，请求日志里就不会多一条无用的 400。
    install({ 'PATCH /v1/plugins': () => json(400, { error: 'changes 为空，没有要改的插件' }) })

    await expect(patchPlugins({})).rejects.toThrow(/changes 为空/)
    expect(calls).toHaveLength(0)
  })

  it('值非布尔时后端回 400，原话带回', async () => {
    const msg = '插件 "tools-builtin" 的值必须是 true 或 false'
    install({ 'PATCH /v1/plugins': () => json(400, { error: msg, code: 'bad_request' }) })

    await expect(patchPlugins({ 'tools-builtin': 'yes' } as unknown as Record<string, boolean>)).rejects.toSatisfy(
      (e: unknown) => e instanceof HttpError && e.status === 400 && e.message === msg,
    )
  })

  it('没带 key 时是 401', async () => {
    install({ 'PATCH /v1/plugins': () => json(401, { error: 'unauthorized' }) })
    await expect(patchPlugins({ a: false })).rejects.toSatisfy(
      (e: unknown) => e instanceof HttpError && e.status === 401,
    )
  })
})

// ---------------------------------------------------------------------------
// GET /v1/plugins/active
// ---------------------------------------------------------------------------

describe('getActivePlugins', () => {
  it('打 GET /v1/plugins/active，原样返回 count / uses', async () => {
    install({
      'GET /v1/plugins/active': () =>
        json(200, {
          ok: true,
          count: 1,
          uses: [
            { turn: 'turn-a', plugin: 'tools-builtin' },
            { turn: 'turn-a', plugin: 'recall-vector' },
          ],
        }),
    })
    const r = await getActivePlugins()

    expect(calls[0]!.url).toBe('/v1/plugins/active')
    expect(calls[0]!.method).toBe('GET')
    expect(calls[0]!.body).toBeUndefined()
    // count 是任务数，uses 是「任务 × 插件」的展开 —— 两者不相等是正常的
    expect(r.count).toBe(1)
    expect(r.uses).toHaveLength(2)
    expect(r.uses[0]).toEqual({ turn: 'turn-a', plugin: 'tools-builtin' })
  })

  it('没有任务在跑时是空数组而不是缺键', async () => {
    install({ 'GET /v1/plugins/active': () => json(200, { ok: true, count: 0, uses: [] }) })
    const r = await getActivePlugins()
    expect(r.uses).toEqual([])
    expect(r.count).toBe(0)
  })
})

// ---------------------------------------------------------------------------
// DELETE /v1/plugins/{id}
// ---------------------------------------------------------------------------

describe('uninstallPlugin', () => {
  it('成功：DELETE /v1/plugins/{id}，不带请求体', async () => {
    install({
      'DELETE /v1/plugins/recall-vector': () =>
        json(200, {
          ok: true,
          plugin: 'recall-vector',
          removed: true,
          note: '已从开关表移除。正在跑的任务不受影响（它们持有自己的快照）。',
        }),
    })
    const r = await uninstallPlugin('recall-vector')

    expect(calls[0]!.url).toBe('/v1/plugins/recall-vector')
    expect(calls[0]!.method).toBe('DELETE')
    expect(calls[0]!.body).toBeUndefined()
    expect(r.removed).toBe(true)
    expect(r.note).toBe('已从开关表移除。正在跑的任务不受影响（它们持有自己的快照）。')
  })

  it('id 里的特殊字符被编码', async () => {
    install({
      'DELETE /v1/plugins/a%2Fb%20c': () =>
        json(200, { ok: true, plugin: 'a/b c', removed: true, note: 'n' }),
    })
    await uninstallPlugin('a/b c')
    expect(calls[0]!.url).toBe('/v1/plugins/a%2Fb%20c')
  })

  it('removed:false 不是错误（幂等：那个 id 本来就不在开关表里）', async () => {
    install({
      'DELETE /v1/plugins/ghost': () =>
        json(200, { ok: true, plugin: 'ghost', removed: false, note: 'n' }),
    })
    const r = await uninstallPlugin('ghost')
    expect(r.removed).toBe(false)
  })

  it('409：抛出 PluginInUseError，users / hint / plugin 一个不丢', async () => {
    // # 这条是本模块最重要的断言
    //
    // `request` 抛的 HttpError 只留一句 errorText —— body 里的 `users` / `hint`
    // 就没了，而那正是用户下一步（「该停哪个任务」）的唯一依据。
    install({ 'DELETE /v1/plugins/recall-vector': () => json(409, IN_USE) })

    const err = await uninstallPlugin('recall-vector').catch((e: unknown) => e)
    expect(err).toBeInstanceOf(PluginInUseError)
    const e = err as PluginInUseError
    expect(e.path).toBe('/v1/plugins/recall-vector')
    expect(e.message).toBe(IN_USE.error)
    expect(e.plugin).toBe('recall-vector')
    expect(e.users).toEqual(['turn-a', 'turn-b'])
    expect(e.hint).toBe(IN_USE.hint)
    expect(e.body.code).toBe('plugin_in_use')
  })

  it('409 的 users 顺序原样保留（后端已排序，前端别重排）', async () => {
    install({
      'DELETE /v1/plugins/x': () => json(409, { ...IN_USE, plugin: 'x', users: ['a', 'b', 'c'] }),
    })
    const e = (await uninstallPlugin('x').catch((err: unknown) => err)) as PluginInUseError
    expect(e.users).toEqual(['a', 'b', 'c'])
  })

  it('409 但 body 不完整时也不炸（有兜底，users 是空数组）', async () => {
    // 网关/反代可能插一脚，body 形状不保证。界面不能因为少一个键而白屏。
    install({ 'DELETE /v1/plugins/x': () => json(409, { error: 'conflict' }) })
    const e = (await uninstallPlugin('x').catch((err: unknown) => err)) as PluginInUseError
    expect(e).toBeInstanceOf(PluginInUseError)
    expect(e.plugin).toBe('x')
    expect(e.users).toEqual([])
    expect(e.hint).toBe('')
  })

  it('409 的 users 里混进非字符串时被滤掉', async () => {
    install({
      'DELETE /v1/plugins/x': () =>
        json(409, { ...IN_USE, plugin: 'x', users: ['turn-a', 42, null, 'turn-b'] }),
    })
    const e = (await uninstallPlugin('x').catch((err: unknown) => err)) as PluginInUseError
    expect(e.users).toEqual(['turn-a', 'turn-b'])
  })

  it('401 / 404 / 500 原样是 HttpError，不被翻译成「在用」', async () => {
    // 409 才有 PluginInUseError。把别的错说成「有任务在用」，用户会去停任务，
    // 而真正的问题是没带 key / 插件不存在。
    const cases: Array<[number, unknown]> = [
      [401, { error: 'unauthorized' }],
      [404, { error: '没有这个插件：ghost', code: 'not_found' }],
      [500, { error: 'switches_error: 内部错误' }],
    ]
    for (const [status, body] of cases) {
      install({ 'DELETE /v1/plugins/x': () => json(status, body) })
      const err = await uninstallPlugin('x').catch((e: unknown) => e)
      expect(err).toBeInstanceOf(HttpError)
      expect(err).not.toBeInstanceOf(PluginInUseError)
      expect((err as HttpError).status).toBe(status)
    }
  })

  it('反代连不上后端时是 OfflineError，不是 PluginInUseError', async () => {
    install({
      'DELETE /v1/plugins/x': () =>
        json(502, { error: 'proxy_error: connect ECONNREFUSED 127.0.0.1:8787' }),
    })
    const err = await uninstallPlugin('x').catch((e: unknown) => e)
    expect(err).toBeInstanceOf(OfflineError)
    expect(err).not.toBeInstanceOf(PluginInUseError)
  })

  it('网络层抛错是 OfflineError', async () => {
    globalThis.fetch = (async () => {
      throw new TypeError('fetch failed')
    }) as unknown as typeof fetch
    await expect(uninstallPlugin('x')).rejects.toBeInstanceOf(OfflineError)
  })

  it('取消（AbortError）原样抛出', async () => {
    globalThis.fetch = (async () => {
      throw new DOMException('aborted', 'AbortError')
    }) as unknown as typeof fetch
    const err = await uninstallPlugin('x').catch((e: unknown) => e)
    expect(err).not.toBeInstanceOf(PluginInUseError)
    expect(err).not.toBeInstanceOf(OfflineError)
    expect((err as DOMException).name).toBe('AbortError')
  })

  it('把 signal 透传给 fetch', async () => {
    install({
      'DELETE /v1/plugins/x': () => json(200, { ok: true, plugin: 'x', removed: true, note: 'n' }),
    })
    const ctrl = new AbortController()
    await uninstallPlugin('x', ctrl.signal)
    expect(calls[0]!.signal).toBe(ctrl.signal)
  })
})

// ---------------------------------------------------------------------------
// isPluginInUse
// ---------------------------------------------------------------------------

describe('isPluginInUse', () => {
  it('PluginInUseError 是「在用」', () => {
    expect(isPluginInUse(new PluginInUseError('/v1/plugins/x', IN_USE))).toBe(true)
  })

  it('409 的 HttpError 不是 —— 那是别的 409（比如网关自己回的）', () => {
    expect(isPluginInUse(new HttpError(409, '/v1/plugins/x', 'conflict'))).toBe(false)
  })

  it('后端没起 / 普通 Error / 非对象都不炸', () => {
    expect(isPluginInUse(new OfflineError())).toBe(false)
    expect(isPluginInUse(new Error('x'))).toBe(false)
    expect(isPluginInUse(null)).toBe(false)
    expect(isPluginInUse(undefined)).toBe(false)
    expect(isPluginInUse('plugin_in_use')).toBe(false)
  })
})

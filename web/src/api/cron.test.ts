import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  createCronJob,
  deleteCronJob,
  getCronJobs,
  HttpError,
  isCronDisabled,
  OfflineError,
  patchCronJob,
  runCronJob,
} from './client'
import type { CronJob } from './types'

/**
 * cron API 层的线路契约。
 *
 * # 为什么这层值得单独测
 *
 * 五个函数都是 `request<T>` 的一行封装，出错的方式只有三种，而三种都不会
 * 在类型上体现：
 *
 * 1. **方法 / 路径 / 方法名写错** —— `PATCH` 拼成 `PUT`、id 没做
 *    `encodeURIComponent`，后端会回 404/405，而页面只会显示一句「请求失败」。
 * 2. **请求体多发字段** —— PATCH 的语义是「缺省 = 不动」。把没改的字段也
 *    发过去等于把旧值写回去，两边并发改时会互相覆盖。
 * 3. **503 被当成加载失败** —— 调度器没启用时所有端点都回 503，那是正常的
 *    页面状态。`isCronDisabled` 就是「把它认出来」的唯一决定点。
 */

const JOB: CronJob = {
  id: 'cron-1',
  name: '早报',
  schedule: 'daily:09:00',
  description: '每天 09:00',
  prompt: '汇总昨天的群聊',
  session_id: null,
  enabled: true,
  last_run_ms: null,
  last_run_at: null,
  last_status: null,
  last_result: null,
  next_run_ms: 1_700_000_000_000,
  next_run_at: '12-12 09:00 +08:00',
  consecutive_failures: 0,
  disabled_reason: null,
}

let originalFetch: typeof globalThis.fetch
let calls: Array<{ url: string; init: RequestInit | undefined }>

/** 记下每次 fetch 的 url + init，并回一个固定响应。 */
function mockFetch(status: number, body: unknown) {
  globalThis.fetch = vi.fn(async (url: unknown, init?: RequestInit) => {
    calls.push({ url: String(url), init })
    return new Response(typeof body === 'string' ? body : JSON.stringify(body), {
      status,
      headers: { 'content-type': 'application/json' },
    })
  }) as unknown as typeof fetch
}

beforeEach(() => {
  originalFetch = globalThis.fetch
  calls = []
})

afterEach(() => {
  globalThis.fetch = originalFetch
  vi.restoreAllMocks()
})

/** 最近一次请求的 JSON 体。 */
function lastBody(): Record<string, unknown> {
  const raw = calls[calls.length - 1]!.init?.body
  return JSON.parse(String(raw)) as Record<string, unknown>
}

describe('getCronJobs', () => {
  it('打 GET /v1/cron 且不带请求体', async () => {
    mockFetch(200, { ok: true, count: 1, stored_at: 'cron.json', jobs: [JOB] })
    const r = await getCronJobs()

    expect(calls).toHaveLength(1)
    expect(calls[0]!.url).toBe('/v1/cron')
    expect(calls[0]!.init?.method).toBe('GET')
    expect(calls[0]!.init?.body).toBeUndefined()
    expect(r.jobs).toHaveLength(1)
    expect(r.count).toBe(1)
    expect(r.stored_at).toBe('cron.json')
  })

  it('调度器没启用时抛 503 的 HttpError', async () => {
    mockFetch(503, { error: '定时任务未启用', code: 'cron_disabled' })
    await expect(getCronJobs()).rejects.toThrow(HttpError)
  })
})

describe('createCronJob', () => {
  it('打 POST /v1/cron 并原样带上请求体', async () => {
    mockFetch(201, { ok: true, job: JOB })
    const r = await createCronJob({
      name: '早报',
      schedule: 'daily:09:00',
      prompt: '汇总昨天的群聊',
      enabled: false,
    })

    expect(calls[0]!.url).toBe('/v1/cron')
    expect(calls[0]!.init?.method).toBe('POST')
    expect(lastBody()).toEqual({
      name: '早报',
      schedule: 'daily:09:00',
      prompt: '汇总昨天的群聊',
      enabled: false,
    })
    // 201 也是成功 —— 不能因为「不是 200」而走进错误分支。
    expect(r.ok).toBe(true)
    expect(r.job.id).toBe('cron-1')
  })

  it('表达式写错时把后端原文带回来（不自己翻译）', async () => {
    const msg = '定时表达式无效：前缀 "x" 不认识。支持四种写法：`every:30m`…'
    mockFetch(400, { error: msg, code: 'bad_request' })

    await expect(
      createCronJob({ name: 'a', schedule: 'x:1', prompt: 'p' }),
    ).rejects.toSatisfy((e: unknown) => e instanceof HttpError && e.status === 400 && e.message === msg)
  })
})

describe('patchCronJob', () => {
  it('打 PATCH /v1/cron/{id}', async () => {
    mockFetch(200, { ok: true, job: JOB })
    await patchCronJob('cron-1', { enabled: false })

    expect(calls[0]!.url).toBe('/v1/cron/cron-1')
    expect(calls[0]!.init?.method).toBe('PATCH')
    expect(lastBody()).toEqual({ enabled: false })
  })

  it('只发传进来的字段（缺省 = 不动）', async () => {
    // # 这条守的是 PATCH 的语义
    //
    // 多发一个 `prompt: undefined` 会被 JSON.stringify 直接丢掉（安全），
    // 但多发一个旧值就等于把别人的改动覆盖回去。函数不该自作主张补字段。
    mockFetch(200, { ok: true, job: JOB })
    await patchCronJob('cron-1', { name: '新名字' })

    expect(Object.keys(lastBody())).toEqual(['name'])
  })

  it('id 里的特殊字符被编码', async () => {
    mockFetch(200, { ok: true, job: JOB })
    await patchCronJob('a/b c', { enabled: true })
    expect(calls[0]!.url).toBe('/v1/cron/a%2Fb%20c')
  })

  it('任务不存在时是 404 而不是 400', async () => {
    mockFetch(404, { error: '没有这个任务：cron-9', code: 'not_found' })
    await expect(patchCronJob('cron-9', {})).rejects.toSatisfy(
      (e: unknown) => e instanceof HttpError && e.status === 404,
    )
  })
})

describe('deleteCronJob', () => {
  it('打 DELETE /v1/cron/{id} 且不带请求体', async () => {
    mockFetch(200, { ok: true, deleted: JOB })
    const r = await deleteCronJob('cron-1')

    expect(calls[0]!.url).toBe('/v1/cron/cron-1')
    expect(calls[0]!.init?.method).toBe('DELETE')
    expect(calls[0]!.init?.body).toBeUndefined()
    expect(r.deleted.id).toBe('cron-1')
  })

  it('id 里的特殊字符被编码', async () => {
    mockFetch(200, { ok: true, deleted: JOB })
    await deleteCronJob('a/b')
    expect(calls[0]!.url).toBe('/v1/cron/a%2Fb')
  })
})

describe('runCronJob', () => {
  it('打 POST /v1/cron/{id}/run 且不带请求体', async () => {
    mockFetch(200, {
      ok: true,
      job_id: 'cron-1',
      status: 'ok',
      result: '做完了',
      elapsed_ms: 1234,
    })
    const r = await runCronJob('cron-1')

    expect(calls[0]!.url).toBe('/v1/cron/cron-1/run')
    expect(calls[0]!.init?.method).toBe('POST')
    expect(calls[0]!.init?.body).toBeUndefined()
    expect(r.status).toBe('ok')
    expect(r.elapsed_ms).toBe(1234)
  })

  it('执行失败也是 200，不抛异常', async () => {
    // # 关键：200 不等于跑成了
    //
    // 后端的 `ok` 只是 `status == "ok"`。执行失败 / 被跳过照样回 200，
    // 走异常分支会把「任务跑失败」显示成「接口出错」—— 两者要修的东西不同。
    mockFetch(200, {
      ok: false,
      job_id: 'cron-1',
      status: 'failed',
      result: '执行失败：boom',
      elapsed_ms: 12,
    })
    const r = await runCronJob('cron-1')
    expect(r.ok).toBe(false)
    expect(r.status).toBe('failed')
  })

  it('被跳过也是 200', async () => {
    mockFetch(200, {
      ok: false,
      job_id: 'cron-1',
      status: 'skipped',
      result: '上一次还没跑完，本轮跳过',
      elapsed_ms: 0,
    })
    const r = await runCronJob('cron-1')
    expect(r.status).toBe('skipped')
  })

  it('正在跑时是 409', async () => {
    mockFetch(409, { error: '任务 cron-1 正在运行，等它跑完再试', code: 'conflict' })
    await expect(runCronJob('cron-1')).rejects.toSatisfy(
      (e: unknown) => e instanceof HttpError && e.status === 409,
    )
  })

  it('把 signal 透传给 fetch', async () => {
    // 一轮最长能到 job_timeout（默认 180 秒），没有 signal 用户只能干等。
    mockFetch(200, { ok: true, job_id: 'cron-1', status: 'ok', result: '', elapsed_ms: 0 })
    const ctrl = new AbortController()
    await runCronJob('cron-1', ctrl.signal)
    expect(calls[0]!.init?.signal).toBe(ctrl.signal)
  })
})

describe('isCronDisabled', () => {
  it('503 的 HttpError 是「调度器没启用」', () => {
    expect(isCronDisabled(new HttpError(503, '/v1/cron', '定时任务未启用'))).toBe(true)
  })

  it('别的状态码不是', () => {
    // 400/404/409 是真的错。说成「没启用」会把排查引向歧途。
    expect(isCronDisabled(new HttpError(400, '/v1/cron', '表达式无效'))).toBe(false)
    expect(isCronDisabled(new HttpError(404, '/v1/cron/x', '没有这个任务'))).toBe(false)
    expect(isCronDisabled(new HttpError(409, '/v1/cron/x/run', '正在运行'))).toBe(false)
  })

  it('后端没起（OfflineError）不是「调度器没启用」', () => {
    // 这两种要显示的东西完全不同：一个要起后端，一个要改 jarvis.toml。
    expect(isCronDisabled(new OfflineError())).toBe(false)
  })

  it('普通 Error / 非对象都不炸', () => {
    expect(isCronDisabled(new Error('x'))).toBe(false)
    expect(isCronDisabled(null)).toBe(false)
    expect(isCronDisabled(undefined)).toBe(false)
    expect(isCronDisabled('503')).toBe(false)
  })
})

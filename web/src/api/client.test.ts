import { describe, expect, it } from 'vitest'

import { errorText, isProxyRefused, normalizeStages } from './client'

/**
 * `errorText` 决定「后端报错时用户看到什么」。
 *
 * 这层看起来薄，但它是**唯一**把五种后端错误形状收敛成一句话的地方：
 * 漏一种，用户就会看到 "HTTP 500" 这种毫无信息量的东西。
 */
describe('errorText', () => {
  it('优先取 error 是字符串的形状', () => {
    expect(errorText(500, { error: '数据库连不上' })).toBe('数据库连不上')
  })

  it('其次取 error.message（OpenAI 兼容层的形状）', () => {
    // 这是 OpenAI SDK 的标准错误形状：{ error: { message, type, code } }
    expect(
      errorText(400, { error: { message: 'model not found', type: 'invalid_request' } }),
    ).toBe('model not found')
  })

  it('再取 message', () => {
    expect(errorText(422, { message: '参数校验失败' })).toBe('参数校验失败')
  })

  it('纯文本 body 直接用（截到 300 字）', () => {
    expect(errorText(500, 'internal server error')).toBe('internal server error')

    const long = 'x'.repeat(500)
    const out = errorText(500, long)
    expect(out.length).toBe(300)
    expect(out).toBe('x'.repeat(300))
  })

  it('纯文本先去首尾空白', () => {
    expect(errorText(500, '  boom  ')).toBe('boom')
  })

  it('body 是空字符串时退回 HTTP 状态码', () => {
    // 空白字符串 `body.trim()` 为空 —— 不能返回空串，那界面上是一片空白。
    expect(errorText(503, '')).toBe('HTTP 503')
    expect(errorText(503, '   ')).toBe('HTTP 503')
  })

  it('body 完全缺失时退回状态码', () => {
    expect(errorText(404, null)).toBe('HTTP 404')
    expect(errorText(404, undefined)).toBe('HTTP 404')
  })

  it('对象里没有任何可用字段时退回状态码', () => {
    expect(errorText(500, { code: 'x' })).toBe('HTTP 500')
  })

  it('error 是对象但没 message 时继续往下找', () => {
    // 形状不完整的响应很常见（网关自己插的）。别在第一层就放弃。
    expect(errorText(500, { error: { type: 'x' }, message: '兜底' })).toBe('兜底')
  })

  it('数字 body 不炸', () => {
    expect(() => errorText(500, 42)).not.toThrow()
    expect(errorText(500, 42)).toBe('HTTP 500')
  })
})

/**
 * `isProxyRefused` 决定「后端没起来」这件事能不能被认出来。
 *
 * 两种表现都要认：
 * 1. 浏览器直连时 `fetch` 抛 TypeError —— 这个由 catch 分支处理；
 * 2. Vite dev proxy 转发失败时**不抛错**，回一个 500/502，
 *    body 里是 proxy 自己的文案。
 *
 * 不认第 2 种，开发环境下后端没起会显示成「健康检查失败：500」——
 * 那句话对用户毫无用处，他要的是「后端未连接 + 怎么起」。
 */
describe('isProxyRefused', () => {
  it('认 ECONNREFUSED', () => {
    expect(isProxyRefused(500, 'Error: connect ECONNREFUSED 127.0.0.1:8787')).toBe(true)
  })

  it('认 ECONNRESET', () => {
    expect(isProxyRefused(502, { error: 'read ECONNRESET' })).toBe(true)
  })

  it('认 proxy error 文案', () => {
    expect(isProxyRefused(502, 'http proxy error: /v1/health')).toBe(true)
  })

  it('认 socket hang up', () => {
    expect(isProxyRefused(503, 'socket hang up')).toBe(true)
  })

  it('认 connect ETIMEDOUT', () => {
    expect(isProxyRefused(504, 'connect ETIMEDOUT 10.0.0.1:8787')).toBe(true)
  })

  it('认 fetch failed', () => {
    expect(isProxyRefused(500, 'TypeError: fetch failed')).toBe(true)
  })

  it('大小写不敏感', () => {
    expect(isProxyRefused(500, 'econnrefused')).toBe(true)
    expect(isProxyRefused(500, 'PROXY ERROR')).toBe(true)
  })

  it('body 是对象时要能 stringify 后匹配', () => {
    // 后端回 JSON 时 body 是对象，不能只当字符串处理。
    expect(isProxyRefused(502, { error: 'connect ECONNREFUSED' })).toBe(true)
  })

  it('状态码不在白名单时直接 false', () => {
    // 关键：400 带 ECONNREFUSED 字样也不能认成「后端没起」——
    // 那是真的参数错误，把它说成「后端未连接」会把排查引向歧途。
    expect(isProxyRefused(400, 'ECONNREFUSED')).toBe(false)
    expect(isProxyRefused(200, 'ECONNREFUSED')).toBe(false)
    expect(isProxyRefused(418, 'ECONNREFUSED')).toBe(false)
  })

  it('500 但文案无关时不算 proxy 失败', () => {
    expect(isProxyRefused(500, { error: '内部逻辑错误' })).toBe(false)
    expect(isProxyRefused(500, '')).toBe(false)
  })

  it('null / undefined body 不炸', () => {
    expect(() => isProxyRefused(500, null)).not.toThrow()
    expect(() => isProxyRefused(500, undefined)).not.toThrow()
    expect(isProxyRefused(500, null)).toBe(false)
  })
})

/**
 * `normalizeStages` 是后端阶段序列进前端的第一道闸。
 *
 * 后端可能升级、可能回退、可能是另一个版本在跑 —— 前端拿到的东西
 * 不能假设形状正确。这个函数决定「不认识的东西怎么办」：
 * 整条丢掉（而不是猜一个值），因为编造出来的阶段比缺失更糟。
 */
describe('normalizeStages', () => {
  it('完整的一条原样通过', () => {
    const out = normalizeStages([
      { stage: 'decide', label: '判断意图', status: 'ok', detail: '无需执行', elapsed_ms: 120 },
    ])
    expect(out).toEqual([
      { stage: 'decide', label: '判断意图', status: 'ok', detail: '无需执行', elapsed_ms: 120 },
    ])
  })

  it('非数组返回空数组', () => {
    expect(normalizeStages(null)).toEqual([])
    expect(normalizeStages({})).toEqual([])
    expect(normalizeStages('x')).toEqual([])
    expect(normalizeStages(undefined)).toEqual([])
  })

  it('缺 stage 的条目整条丢掉', () => {
    // stage 是唯一标识，没有它这条记录无法渲染也无法对齐。
    expect(normalizeStages([{ label: '缺 stage' }])).toEqual([])
    expect(normalizeStages([{ stage: 123 }])).toEqual([])
  })

  it('缺省字段补零值而不是丢整条', () => {
    const out = normalizeStages([{ stage: 'exec' }])
    expect(out).toEqual([{ stage: 'exec', label: '', status: 'ok', detail: '', elapsed_ms: 0 }])
  })

  it('认识的 status 保留', () => {
    const known = ['running', 'ok', 'failed', 'stopped', 'skipped']
    for (const status of known) {
      const out = normalizeStages([{ stage: 's', status }])
      expect(out[0].status).toBe(status)
    }
  })

  it('不认识的 status 归为 ok', () => {
    // 为什么不丢掉整条：阶段名与耗时仍然有价值，只有状态未知。
    // 而归为 ok 而不是 failed —— 未知不该被渲染成「出错了」。
    const out = normalizeStages([{ stage: 's', status: 'exploded' }])
    expect(out[0].status).toBe('ok')
  })

  it('数组里的 null / 数字 / 字符串被跳过', () => {
    const out = normalizeStages([null, 42, 'x', { stage: 'good' }])
    expect(out).toHaveLength(1)
    expect(out[0].stage).toBe('good')
  })

  it('保持原有顺序', () => {
    // 顺序就是执行顺序，打乱等于把时间线画错。
    const out = normalizeStages([
      { stage: 'a' },
      { stage: 'b' },
      { stage: 'c' },
    ])
    expect(out.map((s) => s.stage)).toEqual(['a', 'b', 'c'])
  })

  it('elapsed_ms 非数字时归零', () => {
    const out = normalizeStages([{ stage: 's', elapsed_ms: '120' }])
    expect(out[0].elapsed_ms).toBe(0)
  })

  it('不修改传入的数组', () => {
    // 原地改会让调用方的数据跟着变，而调用方通常直接持着 React state。
    const input = [{ stage: 'a', status: 'bogus' }]
    normalizeStages(input)
    expect(input[0].status).toBe('bogus')
  })
})

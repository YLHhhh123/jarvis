// @vitest-environment jsdom
import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest'

import * as client from '../api/client'
import { HttpError, OfflineError } from '../api/client'
import type { Health } from '../api/types'
import { POLL_MS, useHealth } from './useHealth'

function health(model = 'm1'): Health {
  return { ok: true, version: '0.1.0', model, persona: 'main' } as Health
}

/**
 * `useHealth` 的轮询状态机。
 *
 * # 为什么值得测
 *
 * 这是前端唯一「自己会动」的逻辑：10 秒轮询、失败指数退避、
 * 成功清零、卸载停表。测错了用户看到的是**界面停止更新**或者
 * **狂发请求**——两种都不会报错，只会让人觉得「这软件有点怪」。
 *
 * 用假定时器（`vi.useFakeTimers`）精确控制时间，不真的等 10 秒。
 */
describe('useHealth', () => {
  let spy: MockInstance<typeof client.getHealth>

  beforeEach(() => {
    vi.useFakeTimers()
    spy = vi.spyOn(client, 'getHealth')
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  /** 让所有待处理的 microtask 与定时器回调跑完。 */
  async function settle() {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0)
    })
  }

  /** 推进指定的虚拟时间并结算。 */
  async function advance(ms: number) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms)
    })
  }

  describe('首次加载', () => {
    it('一开始 loading 为 true', () => {
      spy.mockResolvedValue(health())
      const { result } = renderHook(() => useHealth())
      // 还没 await，第一次请求正在进行。
      expect(result.current.loading).toBe(true)
    })

    it('成功后填上 health 并清掉 offline', async () => {
      spy.mockResolvedValue(health('gpt-x'))
      const { result } = renderHook(() => useHealth())
      await settle()

      expect(result.current.health?.model).toBe('gpt-x')
      expect(result.current.offline).toBeNull()
      expect(result.current.loading).toBe(false)
      expect(result.current.failures).toBe(0)
    })

    it('成功后记下 lastOkAt', async () => {
      spy.mockResolvedValue(health())
      const { result } = renderHook(() => useHealth())
      await settle()
      expect(result.current.lastOkAt).toBeTypeOf('number')
      expect(result.current.lastOkAt).toBeGreaterThan(0)
    })
  })

  describe('固定轮询', () => {
    it('在线时每 10 秒拉一次', async () => {
      spy.mockResolvedValue(health())
      renderHook(() => useHealth())
      await settle()
      expect(spy).toHaveBeenCalledTimes(1)

      await advance(POLL_MS)
      expect(spy).toHaveBeenCalledTimes(2)

      await advance(POLL_MS)
      expect(spy).toHaveBeenCalledTimes(3)
    })

    it('不到 10 秒不拉', async () => {
      spy.mockResolvedValue(health())
      renderHook(() => useHealth())
      await settle()

      await advance(POLL_MS - 1)
      expect(spy).toHaveBeenCalledTimes(1)
    })

    it('轮询到新值会更新界面', async () => {
      // 这条守的是「重启后生效值变了要能看见」——
      // 只有第一次拉对是没用的。
      spy.mockResolvedValueOnce(health('old'))
      spy.mockResolvedValue(health('new'))
      const { result } = renderHook(() => useHealth())
      await settle()
      expect(result.current.health?.model).toBe('old')

      await advance(POLL_MS)
      expect(result.current.health?.model).toBe('new')
    })
  })

  describe('失败退避', () => {
    it('第一次失败后等 1 秒重试', async () => {
      spy.mockRejectedValue(new OfflineError(new Error('x')))
      renderHook(() => useHealth())
      await settle()
      expect(spy).toHaveBeenCalledTimes(1)

      // 1 秒之前不该重试
      await advance(999)
      expect(spy).toHaveBeenCalledTimes(1)

      await advance(1)
      expect(spy).toHaveBeenCalledTimes(2)
    })

    it('连续失败时退避加倍', async () => {
      spy.mockRejectedValue(new OfflineError(new Error('x')))
      renderHook(() => useHealth())
      await settle() // 第 1 次，等 1s

      await advance(1_000) // 第 2 次，等 2s
      expect(spy).toHaveBeenCalledTimes(2)
      await advance(1_999)
      expect(spy).toHaveBeenCalledTimes(2)
      await advance(1)
      expect(spy).toHaveBeenCalledTimes(3)
    })

    it('failures 随连续失败递增', async () => {
      spy.mockRejectedValue(new OfflineError(new Error('x')))
      const { result } = renderHook(() => useHealth())
      await settle()
      expect(result.current.failures).toBe(1)

      await advance(1_000)
      expect(result.current.failures).toBe(2)

      await advance(2_000)
      expect(result.current.failures).toBe(3)
    })

    it('成功一次就把失败计数清零', async () => {
      // # 关键语义
      //
      // 「一天崩一次但重启就能好」的宿主是健康的。若不清零，
      // 累计失败会一路涨到封顶，重试间隔变成 30 秒 —— 明明刚成功过。
      spy.mockRejectedValueOnce(new OfflineError(new Error('x')))
      spy.mockRejectedValueOnce(new OfflineError(new Error('x')))
      spy.mockResolvedValue(health())
      const { result } = renderHook(() => useHealth())
      await settle() // 失败 1，等 1s
      await advance(1_000) // 失败 2，等 2s
      expect(result.current.failures).toBe(2)

      await advance(2_000) // 成功
      expect(result.current.failures).toBe(0)

      // 再失败时从 1s 重新起步，而不是接着 4s
      //
      // 断言用**调用次数**而不是 failures：下一次请求会走默认的成功桩，
      // 所以 failures 会回到 0。「从 1s 起步」这件事的证据是
      // 「999ms 时还没重试、1000ms 时重试了」。
      spy.mockRejectedValueOnce(new OfflineError(new Error('x')))
      const callsBefore = spy.mock.calls.length
      await advance(POLL_MS) // 正常轮询触发，失败 1 次，进入 1s 退避
      expect(spy.mock.calls.length).toBe(callsBefore + 1)

      await advance(999) // 1s 未到，不该重试
      expect(spy.mock.calls.length).toBe(callsBefore + 1)

      await advance(1) // 到点重试
      expect(spy.mock.calls.length).toBe(callsBefore + 2)
    })

    it('保留上一份 health（节点值变灰而不是消失）', async () => {
      // 连不上时把上次看到的值清空，界面会闪一下空白 ——
      // 保留着更接近「上次看到的是这些」。
      spy.mockResolvedValueOnce(health('good'))
      spy.mockRejectedValue(new OfflineError(new Error('x')))
      const { result } = renderHook(() => useHealth())
      await settle()
      expect(result.current.health?.model).toBe('good')

      await advance(POLL_MS)
      expect(result.current.health?.model).toBe('good') // 还在
      expect(result.current.offline).not.toBeNull()    // 同时标记离线
    })
  })

  describe('错误文案', () => {
    it('OfflineError 给「后端未连接」+ 地址（而不是底层的技术细节）', async () => {
      // # 为什么不是底层 message
      //
      // `OfflineError` 的 message 是固定的 `后端未连接（http://...）`，
      // 底层原因（`端口不通` / `ECONNREFUSED`）放在 `.cause` 里**不给用户看**。
      //
      // 这是刻意的：用户要知道的是「后端没起来，地址是哪个」，
      // 而不是 `fetch failed` 这种他能做什么呢。
      spy.mockRejectedValue(new OfflineError(new Error('ECONNREFUSED')))
      const { result } = renderHook(() => useHealth())
      await settle()
      expect(result.current.offline).toContain('后端未连接')
      expect(result.current.offline).toContain('127.0.0.1')
      // 底层技术细节不该漏到界面上
      expect(result.current.offline).not.toContain('ECONNREFUSED')
    })

    it('HttpError 带上状态码', async () => {
      // 「健康检查失败：500 xxx」比「健康检查失败」有用得多。
      spy.mockRejectedValue(new HttpError(500, '/v1/health', '内部错误'))
      const { result } = renderHook(() => useHealth())
      await settle()
      expect(result.current.offline).toContain('500')
      expect(result.current.offline).toContain('内部错误')
    })

    it('未知错误给一句通用文案', async () => {
      spy.mockRejectedValue(new Error('莫名其妙'))
      const { result } = renderHook(() => useHealth())
      await settle()
      expect(result.current.offline).toBeTruthy()
    })
  })

  describe('nextRetryMs 倒计时', () => {
    it('失败后给出剩余毫秒', async () => {
      spy.mockRejectedValue(new OfflineError(new Error('x')))
      const { result } = renderHook(() => useHealth())
      await settle()
      expect(result.current.nextRetryMs).not.toBeNull()
      expect(result.current.nextRetryMs).toBeGreaterThan(0)
    })

    it('倒计时递减', async () => {
      spy.mockRejectedValue(new OfflineError(new Error('x')))
      const { result } = renderHook(() => useHealth())
      await settle()
      const first = result.current.nextRetryMs!

      await advance(500) // 倒计时每 500ms 刷一次
      expect(result.current.nextRetryMs!).toBeLessThan(first)
    })

    it('成功后清成 null（不在重试）', async () => {
      spy.mockResolvedValue(health())
      const { result } = renderHook(() => useHealth())
      await settle()
      expect(result.current.nextRetryMs).toBeNull()
    })

    it('倒计时不会变成负数', async () => {
      // 界面要显示「还有 0 秒」而不是「还有 -3 秒」。
      spy.mockRejectedValue(new OfflineError(new Error('x')))
      const { result } = renderHook(() => useHealth())
      await settle()
      for (let i = 0; i < 10; i++) {
        await advance(200)
        if (result.current.nextRetryMs !== null) {
          expect(result.current.nextRetryMs).toBeGreaterThanOrEqual(0)
        }
      }
    })
  })

  describe('refresh', () => {
    it('手动刷新立刻重拉一次', async () => {
      spy.mockResolvedValue(health())
      const { result } = renderHook(() => useHealth())
      await settle()
      expect(spy).toHaveBeenCalledTimes(1)

      await act(async () => {
        result.current.refresh()
      })
      await settle()
      expect(spy).toHaveBeenCalledTimes(2)
    })

    it('手动刷新能清掉离线状态', async () => {
      spy.mockRejectedValueOnce(new OfflineError(new Error('x')))
      spy.mockResolvedValue(health())
      const { result } = renderHook(() => useHealth())
      await settle()
      expect(result.current.offline).not.toBeNull()

      await act(async () => {
        result.current.refresh()
      })
      await settle()
      expect(result.current.offline).toBeNull()
    })
  })

  describe('卸载清理', () => {
    it('卸载后不再请求', async () => {
      spy.mockResolvedValue(health())
      const { unmount } = renderHook(() => useHealth())
      await settle()
      const before = spy.mock.calls.length

      unmount()
      await advance(POLL_MS * 3)
      expect(spy.mock.calls.length).toBe(before)
    })

    it('卸载后迟到的响应不炸（不 setState 到已卸载组件）', async () => {
      // # 这条守的是 React 的经典警告
      //
      // 实现里有 `alive` ref 与 `AbortController`。少了任何一个，
      // 慢响应回来时会往已卸载的组件写 state，开发环境刷警告、
      // 生产环境泄漏。
      let resolveSlow: ((h: Health) => void) | undefined
      spy.mockReturnValue(
        new Promise<Health>((res) => {
          resolveSlow = res
        }),
      )
      const { unmount } = renderHook(() => useHealth())
      unmount()

      await act(async () => {
        resolveSlow?.(health())
        await vi.advanceTimersByTimeAsync(0)
      })
      // 没有抛异常、没有警告即为通过（警告会被 vitest 当失败输出）。
      expect(true).toBe(true)
    })
  })

  describe('并发安全', () => {
    it('同一时刻不叠加请求', async () => {
      // 若实现没处理好，慢响应 + 定时器会让请求越堆越多 ——
      // 后端挂了的时候尤其明显。
      let n = 0
      spy.mockImplementation(async () => {
        n += 1
        await new Promise((r) => setTimeout(r, 1_000))
        return health()
      })
      renderHook(() => useHealth())
      await settle()
      // 首个请求还没回来，此时推进时间不该产生新的并发请求
      await advance(100)
      expect(n).toBe(1)
    })
  })
})

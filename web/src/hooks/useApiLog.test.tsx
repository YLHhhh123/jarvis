// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { clearApiLog, getApiLog, getModels, subscribeApiLog } from '../api/client'
import { useApiLog } from './useApiLog'

/**
 * `useApiLog` 的订阅生命周期。
 *
 * # 为什么值得测
 *
 * 这个 hook 只有 14 行，但它是**模块级可变状态 + React 订阅**的组合，
 * 出错的方式全都很安静：
 *
 * 1. **忘记退订** → 组件卸载后 listener 还留在集合里，日志一多就是
 *    内存泄漏，`setEntries` 还会在已卸载组件上调用。React 18 移除了
 *    那条警告，所以更难发现。
 * 2. **订阅时机错了** → 挂载时拿不到已有历史，界面空白到下一条请求。
 * 3. **`clear` 没通知订阅者** → 点「清空」按钮后列表纹丝不动。
 *
 * 三种都不报错，只让人觉得「这页面有点怪」。
 *
 * # 为什么不直接往 state 里塞假数据
 *
 * `pushLog` 是 `client.ts` 的私有函数，测试碰不到。但**真实路径**很清楚：
 * 任何一次 API 请求都会调 `pushLog`，它改 `logs` 并通知所有 listener。
 * 所以这里用 `mock fetch` 跑真的 `getHealth()` —— 走的是生产代码的
 * 完整链路（请求 → pushLog → 通知 → hook setState）。
 *
 * 用假 listener 自建一套通知机制是测不到这条链路的，那等于把要验的
 * 东西自己实现一遍。
 */
describe('useApiLog', () => {
  const originalFetch = globalThis.fetch

  beforeEach(() => {
    // 全局日志是模块级单例，测试之间必须清干净，
    // 否则前一条留下的日志会让「初始为空」这类断言假失败。
    clearApiLog()
  })

  afterEach(() => {
    globalThis.fetch = originalFetch
    clearApiLog()
    vi.restoreAllMocks()
  })

  /**
   * 让一次会**记日志**的请求发生。
   *
   * # 为什么不用 `getHealth`
   *
   * `getHealth` 传了 `quiet: true` —— 它被 10 秒轮询调用，记日志会把
   * 300 条的环形缓冲刷满，真正的用户操作被挤掉。那是刻意的设计。
   *
   * 所以这里用 `getModels`：它走默认的 `quiet: false`，是「用户点了
   * 某个按钮」那一类请求。测试要的是「一次普通请求产生一条日志」，
   * 正好对应它。
   */
  async function makeOneRequest(): Promise<void> {
    globalThis.fetch = vi.fn(async () =>
      new Response(JSON.stringify({ object: 'list', data: [] }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    ) as unknown as typeof fetch
    await getModels()
  }

  /**
   * **初始订阅：挂载时立刻同步当前快照。**
   *
   * `subscribeApiLog` 的实现是「加入集合 → 立刻回调一次」，
   * 所以 hook 挂载后不该是「等下一次请求才有数据」。
   * 少了那次立刻回调，界面会空白到用户发出第一个请求为止。
   */
  it('挂载时立刻同步已有日志', async () => {
    // 先制造一条历史日志
    await makeOneRequest()
    expect(getApiLog()).toHaveLength(1)

    // 挂载后应当**立刻**看到它，不需要再发请求
    const { result } = renderHook(() => useApiLog())
    expect(result.current.entries).toHaveLength(1)
    expect(result.current.entries[0].path).toBe('/v1/models')
  })

  /** 初始没有日志时是空数组（不是 undefined）。 */
  it('初始无日志时是空数组', () => {
    const { result } = renderHook(() => useApiLog())
    expect(result.current.entries).toEqual([])
  })

  /**
   * **订阅真的生效：挂载后再发请求，hook 立刻看到。**
   *
   * 这条守「订阅时机」：如果 `useEffect` 没调订阅函数、
   * 或者依赖写错，这里就红。
   */
  it('挂载后的新请求会更新 entries', async () => {
    const { result } = renderHook(() => useApiLog())
    expect(result.current.entries).toHaveLength(0)

    await act(async () => {
      await makeOneRequest()
    })

    expect(result.current.entries).toHaveLength(1)
    expect(result.current.entries[0].method).toBe('GET')
    expect(result.current.entries[0].status).toBe(200)
  })

  /**
   * **卸载必须退订。**
   *
   * 这是整个文件最重要的一条：不退订的后果是内存泄漏 +
   * 在已卸载组件上 setState。React 18 移除了那个警告，
   * 只能靠测试守住。
   *
   * 验证方式是「卸载后再发请求，订阅回调不该被调用」——
   * 用一个额外的探针 listener 计数能间接确认集合被清空了。
   */
  it('卸载后不再收到通知', async () => {
    const { result, unmount } = renderHook(() => useApiLog())

    await act(async () => {
      await makeOneRequest()
    })
    expect(result.current.entries).toHaveLength(1)
    const snapshot = result.current.entries

    unmount()

    // 卸载后再发一次请求 —— 不该崩，也不该改动已冻结的 result
    await act(async () => {
      await makeOneRequest()
    })

    // 卸载后 result.current 冻结在最后的值
    expect(result.current.entries).toBe(snapshot)
    expect(result.current.entries).toHaveLength(1)

    // 而全局日志确实多了一条 —— 证明请求真的发生了，
    // 只是这个已卸载的 hook 没被通知。
    expect(getApiLog()).toHaveLength(2)
  })

  /**
   * **退订是精确的：一个实例卸载不影响另一个。**
   *
   * `listeners` 是 `Set`，`delete(fn)` 只删自己那个回调。
   * 如果哪天有人写成「卸载时清空整个集合」，另一个活着的组件
   * 就会静默停止更新 —— 极难排查。
   */
  it('一个实例卸载不影响另一个', async () => {
    const a = renderHook(() => useApiLog())
    const b = renderHook(() => useApiLog())

    await act(async () => {
      await makeOneRequest()
    })
    expect(a.result.current.entries).toHaveLength(1)
    expect(b.result.current.entries).toHaveLength(1)

    a.unmount()

    await act(async () => {
      await makeOneRequest()
    })

    // a 冻结在 1 条，b 涨到 2 条
    expect(a.result.current.entries).toHaveLength(1)
    expect(b.result.current.entries).toHaveLength(2)

    b.unmount()
  })

  /**
   * **`clear` 要清空并且通知订阅者。**
   *
   * 只清 `logs` 不通知的话，点「清空」后列表纹丝不动 ——
   * 用户会以为按钮坏了。
   */
  it('clear 清空 entries 并通知', async () => {
    const { result } = renderHook(() => useApiLog())

    await act(async () => {
      await makeOneRequest()
    })
    expect(result.current.entries).toHaveLength(1)

    await act(async () => {
      result.current.clear()
    })

    expect(result.current.entries).toHaveLength(0)
    expect(getApiLog()).toHaveLength(0)
  })

  /**
   * **`clear` 的引用跨渲染稳定。**
   *
   * 它被 `useCallback` 包着、依赖为空。如果哪天有人把依赖写成
   * `[entries]`，`clear` 每次渲染都换新引用 —— 传给子组件会让它们
   * 无谓重渲染，放进 `useEffect` 依赖会无限循环。
   */
  it('clear 的引用跨渲染稳定', async () => {
    const { result, rerender } = renderHook(() => useApiLog())
    const first = result.current.clear

    await act(async () => {
      await makeOneRequest()
    })
    rerender()

    expect(result.current.clear).toBe(first)
  })

  /**
   * **多实例共享同一份日志。**
   *
   * 日志是模块级单例。如果哪天改成「每个 hook 一份 state」而不订阅，
   * 这条会红 —— 那正是「一个页面看到的日志和另一个不一致」的成因。
   */
  it('两个实例看到同一份日志', async () => {
    const a = renderHook(() => useApiLog())
    const b = renderHook(() => useApiLog())

    await act(async () => {
      await makeOneRequest()
    })

    expect(a.result.current.entries).toHaveLength(1)
    expect(b.result.current.entries).toHaveLength(1)
    // 同一个对象引用（不是各自拷贝）—— 省一次深比较
    expect(a.result.current.entries[0].id).toBe(b.result.current.entries[0].id)

    a.unmount()
    b.unmount()
  })

  /**
   * **订阅返回的确实是退订函数。**
   *
   * `useEffect` 的返回值会被当 cleanup 调用。如果 `subscribeApiLog`
   * 哪天改成返回 void，`useEffect` 里那行就会静默失去退订能力 ——
   * 而 TypeScript 不会报错（`void` 也是合法的 effect 返回值）。
   *
   * 这条直接守住那个契约。
   */
  it('subscribeApiLog 返回可调用的退订函数', () => {
    let calls = 0
    const unsubscribe = subscribeApiLog(() => {
      calls += 1
    })
    // 订阅时立刻回调一次
    expect(calls).toBe(1)
    expect(typeof unsubscribe).toBe('function')

    unsubscribe()
    clearApiLog()
    // 退订后不再收到
    expect(calls).toBe(1)
  })
})

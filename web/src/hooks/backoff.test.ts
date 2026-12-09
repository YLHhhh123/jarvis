import { describe, expect, it } from 'vitest'

import { BACKOFF_MAX_MS, BACKOFF_MIN_MS, POLL_MS, backoffFor } from './useHealth'

/**
 * `backoffFor` 决定后端挂掉之后多久重试一次。
 *
 * # 这个公式错了会怎样
 *
 * - 涨得太快 → 后端刚起来，界面还要等半分钟才接上
 * - 不涨 → 后端挂着的时候每 1 秒打一次请求，白烧资源
 * - 溢出 → 等到 `Infinity` 毫秒，等于永不重试
 *
 * 三条都要守住，所以这个函数的测试比它看起来重要。
 */
describe('backoffFor', () => {
  it('第一次失败等 1 秒', () => {
    // 后端刚重启时最需要快 —— 1 秒后就能接上。
    expect(backoffFor(1)).toBe(BACKOFF_MIN_MS)
    expect(backoffFor(1)).toBe(1_000)
  })

  it('按 2 的幂增长', () => {
    expect(backoffFor(2)).toBe(2_000)
    expect(backoffFor(3)).toBe(4_000)
    expect(backoffFor(4)).toBe(8_000)
    expect(backoffFor(5)).toBe(16_000)
  })

  it('16 秒之后撞到 30 秒封顶', () => {
    // 2^5 = 32s > 30s，所以第 6 次就被 clamp 住了。
    expect(backoffFor(6)).toBe(BACKOFF_MAX_MS)
    expect(backoffFor(6)).toBe(30_000)
  })

  it('封顶之后不再增长', () => {
    // 后端挂了 10 分钟时不该还在加倍等待。
    const at6 = backoffFor(6)
    for (const n of [7, 8, 10, 20, 50, 100]) {
      expect(backoffFor(n)).toBe(at6)
    }
  })

  it('永远不超过上限', () => {
    // # 守的是溢出
    //
    // `2 ** n` 在 n 很大时是 Infinity，`Math.min(30000, Infinity)` 正好
    // 得到 30000 —— 但若哪天有人改掉封顶，Infinity 会变成一个永不触发的
    // 定时器。这条确保任何输入都有界。
    for (let n = 1; n <= 200; n++) {
      const v = backoffFor(n)
      expect(Number.isFinite(v)).toBe(true)
      expect(v).toBeLessThanOrEqual(BACKOFF_MAX_MS)
      expect(v).toBeGreaterThanOrEqual(BACKOFF_MIN_MS)
    }
  })

  it('0 或负数当作「还没失败」处理，给最小值', () => {
    // 调用点在失败之后，正常不会传 0。但不该因此算出 500ms 或 NaN。
    expect(backoffFor(0)).toBe(BACKOFF_MIN_MS)
    expect(backoffFor(-1)).toBe(BACKOFF_MIN_MS)
    expect(backoffFor(-100)).toBe(BACKOFF_MIN_MS)
  })

  it('小数输入不产生小数毫秒', () => {
    // 定时器吃小数会被截断，但那属于未定义行为区。给整数更安全。
    expect(Number.isInteger(backoffFor(1.5))).toBe(true)
    expect(Number.isInteger(backoffFor(2.9))).toBe(true)
  })

  it('单调不减', () => {
    // 失败次数越多，等待不能变短 —— 否则就成了「越挂越急」。
    for (let n = 1; n < 30; n++) {
      expect(backoffFor(n + 1)).toBeGreaterThanOrEqual(backoffFor(n))
    }
  })

  it('序列和注释里写的一致', () => {
    // 注释写着「1s → 2s → 4s → 8s → 16s → 30s」。注释与代码不该分家。
    const seq = [1, 2, 3, 4, 5, 6].map(backoffFor)
    expect(seq).toEqual([1_000, 2_000, 4_000, 8_000, 16_000, 30_000])
  })
})

describe('轮询常量', () => {
  it('在线轮询是 10 秒', () => {
    // 改这个值等于改变「重启后多久能看见新值」的体验，应当是显式决定。
    expect(POLL_MS).toBe(10_000)
  })

  it('退避起点远小于轮询间隔（否则退避没意义）', () => {
    expect(BACKOFF_MIN_MS).toBeLessThan(POLL_MS)
  })

  it('退避上限大于轮询间隔（否则重试比平时还勤）', () => {
    // 若上限 < 10s，后端挂着时反而比在线时请求更频繁 —— 完全说反了。
    expect(BACKOFF_MAX_MS).toBeGreaterThan(POLL_MS)
  })
})

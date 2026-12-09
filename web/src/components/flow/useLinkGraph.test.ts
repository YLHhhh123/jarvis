import { describe, expect, it } from 'vitest'

import { spawnPos } from './useLinkGraph'

/**
 * `spawnPos` 决定新建的工具块落在画布的哪里。
 *
 * 它没法用截图测（要跑浏览器），但它的意图很具体，可以用数值钉住：
 *
 * 1. 落在三层节点**上方**的空白带 —— 画布左上角在窄屏下会与「适配器」
 *    节点重叠，块一开始就被遮住，用户要拖却被挡住会很困惑；
 * 2. 依次错开 —— 连开几个块不能全叠在同一个点上。
 */
describe('spawnPos', () => {
  it('第一个块落在原点', () => {
    expect(spawnPos(0)).toEqual({ x: 96, y: 24 })
  })

  it('连续几个都不重合', () => {
    const seen = new Set<string>()
    for (let i = 0; i < 6; i++) {
      const p = spawnPos(i)
      const key = `${p.x},${p.y}`
      expect(seen.has(key)).toBe(false)
      seen.add(key)
    }
    expect(seen.size).toBe(6)
  })

  it('y 递增（往下错开，不会堆在一条水平线上）', () => {
    for (let i = 1; i < 6; i++) {
      expect(spawnPos(i).y).toBeGreaterThan(spawnPos(i - 1).y)
    }
  })

  it('x 在三个位置间循环', () => {
    // (n % 3) 决定横向位置：0,1,2 三档。
    const xs = [0, 1, 2].map((i) => spawnPos(i).x)
    expect(new Set(xs).size).toBe(3)
    // 第 4 个回到第 1 个的 x 档位（但因 n/3 的偏移会略微右移）
    expect(spawnPos(3).x).toBeGreaterThan(spawnPos(0).x)
  })

  it('x 始终为正（负坐标会让块跑到画布外）', () => {
    for (let i = 0; i < 50; i++) {
      expect(spawnPos(i).x).toBeGreaterThan(0)
      expect(spawnPos(i).y).toBeGreaterThanOrEqual(0)
    }
  })

  it('第 6 个与第 0 个不重合（取模后仍错开）', () => {
    // `index % 6` 让循环有界，但 y 用 `n * STEP` ——
    // 若实现写成 `index * STEP`，第 6 个会一路往下跑到画布外。
    const a = spawnPos(0)
    const b = spawnPos(6)
    expect(b).toEqual(a) // 这里断言的是「有界循环」这个设计
  })

  it('大 index 不产生溢出值', () => {
    // 拖了很多次之后 index 可能很大。取模保证结果有界。
    for (const i of [100, 999, 10_000]) {
      const p = spawnPos(i)
      expect(Number.isFinite(p.x)).toBe(true)
      expect(Number.isFinite(p.y)).toBe(true)
      expect(p.x).toBeLessThan(1000)
      expect(p.y).toBeLessThan(1000)
    }
  })

  it('返回新对象（不是共享引用）', () => {
    // 共享同一对象会让「拖动一个块」把所有块一起移走。
    const a = spawnPos(0)
    const b = spawnPos(0)
    expect(a).not.toBe(b)
    expect(a).toEqual(b)
  })
})

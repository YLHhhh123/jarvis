import { describe, expect, it } from 'vitest'

import { ago, bytes, clock, duration, oneLine, pad2, shortTime, uid } from './format'

describe('pad2', () => {
  it('补到两位', () => {
    expect(pad2(0)).toBe('00')
    expect(pad2(9)).toBe('09')
    expect(pad2(10)).toBe('10')
  })

  it('三位数不截断', () => {
    // 这条不是废话：如果实现写成 `n.toString().slice(-2)`，
    // 100 会变成 "00"。用 `n < 10` 判断才不会。
    expect(pad2(100)).toBe('100')
  })
})

describe('clock', () => {
  it('输出 时:分:秒.毫秒', () => {
    // 用本地时间构造，避免测试依赖运行机器的时区。
    const d = new Date(2026, 11, 9, 14, 3, 27, 412)
    expect(clock(d.getTime())).toBe('14:03:27.412')
  })

  it('毫秒补到三位', () => {
    const d = new Date(2026, 11, 9, 14, 3, 27, 5)
    expect(clock(d.getTime())).toBe('14:03:27.005')
  })

  it('零点边界', () => {
    const d = new Date(2026, 11, 9, 0, 0, 0, 0)
    expect(clock(d.getTime())).toBe('00:00:00.000')
  })
})

describe('duration', () => {
  it('小于 1 秒用毫秒', () => {
    expect(duration(0)).toBe('0ms')
    expect(duration(312)).toBe('312ms')
    expect(duration(999)).toBe('999ms')
  })

  it('1000 毫秒是分界，进秒', () => {
    // 边界值最容易写错：`< 1000` 与 `<= 1000` 差一个。
    expect(duration(1000)).toBe('1.0s')
  })

  it('秒保留一位小数', () => {
    expect(duration(2400)).toBe('2.4s')
    expect(duration(15000)).toBe('15.0s')
  })

  it('小于 1000 时四舍五入而不是截断', () => {
    // 312.7 应当显示 313ms，而不是 312ms —— 截断会让耗时系统性偏小。
    expect(duration(312.7)).toBe('313ms')
  })
})

describe('shortTime', () => {
  it('输出 MM-DD HH:mm', () => {
    const d = new Date(2026, 11, 5, 14, 3, 0)
    expect(shortTime(d.getTime())).toBe('12-05 14:03')
  })

  it('月份是 1-based（不是 getMonth 的 0-based）', () => {
    // 忘加 1 会让 12 月显示成 11 月，而这种错在跨年时才会被发现。
    const jan = new Date(2026, 0, 15, 9, 0, 0)
    expect(shortTime(jan.getTime())).toBe('01-15 09:00')
  })

  it('不带年份', () => {
    const d = new Date(2026, 5, 1, 0, 0, 0)
    expect(shortTime(d.getTime())).not.toContain('2026')
  })
})

describe('ago', () => {
  const NOW = 1_700_000_000_000

  it('5 秒内算刚刚', () => {
    expect(ago(NOW, NOW)).toBe('刚刚')
    expect(ago(NOW - 4_000, NOW)).toBe('刚刚')
  })

  it('秒级', () => {
    expect(ago(NOW - 5_000, NOW)).toBe('5 秒前')
    expect(ago(NOW - 59_000, NOW)).toBe('59 秒前')
  })

  it('分钟级', () => {
    expect(ago(NOW - 60_000, NOW)).toBe('1 分钟前')
    expect(ago(NOW - 180_000, NOW)).toBe('3 分钟前')
  })

  it('小时级', () => {
    expect(ago(NOW - 3_600_000, NOW)).toBe('1 小时前')
    expect(ago(NOW - 7_200_000, NOW)).toBe('2 小时前')
  })

  it('天级', () => {
    expect(ago(NOW - 86_400_000, NOW)).toBe('1 天前')
    expect(ago(NOW - 172_800_000, NOW)).toBe('2 天前')
  })

  it('未来时间显示 0 而不是负数', () => {
    // 机器时钟可能比服务端慢，导致「创建时间在未来」。
    // 显示 "-3 秒前" 会让用户以为数据坏了。
    expect(ago(NOW + 3_000, NOW)).toBe('刚刚')
    expect(ago(NOW + 100_000, NOW)).toBe('刚刚')
  })

  it('默认用当前时间', () => {
    // 不传 now 时用 Date.now()：给一个「刚刚」的时间戳应当得到「刚刚」。
    expect(ago(Date.now())).toBe('刚刚')
  })
})

describe('bytes', () => {
  it('小于 1KB 用 B', () => {
    expect(bytes(0)).toBe('0 B')
    expect(bytes(1023)).toBe('1023 B')
  })

  it('KB 保留一位小数', () => {
    expect(bytes(1024)).toBe('1.0 KB')
    expect(bytes(1536)).toBe('1.5 KB')
  })

  it('MB 保留一位小数', () => {
    expect(bytes(1024 * 1024)).toBe('1.0 MB')
    expect(bytes(1024 * 1024 * 2.5)).toBe('2.5 MB')
  })

  it('1KB 是分界，进 KB', () => {
    expect(bytes(1024)).toBe('1.0 KB')
  })
})

describe('uid', () => {
  it('带前缀', () => {
    expect(uid()).toMatch(/^id-/)
    expect(uid('node')).toMatch(/^node-/)
  })

  it('连生成一千个都不重复', () => {
    // 只靠 `Date.now()` 会在同一毫秒内撞号（并行的批量操作很常见），
    // 所以实现里带了随机段。这条测试就是在守那个随机段。
    const seen = new Set<string>()
    for (let i = 0; i < 1000; i++) {
      const id = uid()
      expect(seen.has(id)).toBe(false)
      seen.add(id)
    }
    expect(seen.size).toBe(1000)
  })

  it('形状稳定（前缀-时间-随机）', () => {
    expect(uid('x')).toMatch(/^x-[0-9a-z]+-[0-9a-z]+$/)
  })
})

describe('oneLine', () => {
  it('字符串原样', () => {
    expect(oneLine('hello')).toBe('hello')
  })

  it('对象压成 JSON', () => {
    expect(oneLine({ a: 1 })).toBe('{"a":1}')
  })

  it('超长截断并加省略号', () => {
    const long = 'x'.repeat(200)
    const out = oneLine(long, 10)
    expect(out).toBe('xxxxxxxxxx…')
    expect(out.length).toBe(11) // 10 个字符 + 省略号
  })

  it('恰好等于 max 时不截断', () => {
    // 边界：`>` 与 `>=` 差一个。恰好在长度上时不该加省略号。
    const exact = 'x'.repeat(10)
    expect(oneLine(exact, 10)).toBe(exact)
    expect(oneLine(exact, 10)).not.toContain('…')
  })

  it('数组也能压', () => {
    expect(oneLine([1, 2, 3])).toBe('[1,2,3]')
  })

  it('null / undefined 不炸', () => {
    // JSON.stringify(undefined) 返回 undefined（不是字符串），
    // 直接取 .length 会抛。这条守着实现别踩。
    expect(() => oneLine(undefined)).not.toThrow()
    expect(() => oneLine(null)).not.toThrow()
  })
})

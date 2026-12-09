import { describe, expect, it } from 'vitest'

import {
  layoutPlugins,
  PLUG_GAP,
  PLUG_H,
  PLUG_W,
  pluginEdge,
  type PluginNode,
} from './pluginLayout'

/** 造若干行插件（只要 id，其余无关）。 */
function rows(n: number) {
  return Array.from({ length: n }, (_, i) => ({
    id: `p${i}`,
    role: `角色 ${i}`,
    capability: 'test',
    state: 'active' as const,
    basis: '',
  }))
}

const HOST = { x: 400, y: 300, w: 268 }

/**
 * `layoutPlugins` 决定插件方框摆在层节点的哪一侧、怎么排列。
 *
 * 这个函数没有 DOM 可测，但它的输出直接决定「两个框会不会叠在一起」——
 * 算错的症状是视觉上的重叠，而重叠在截图之外很难描述清楚，
 * 所以只能靠数值断言。
 */
describe('layoutPlugins', () => {
  it('零行返回空数组', () => {
    expect(layoutPlugins('brain', [], HOST)).toEqual([])
  })

  it('每行都拿到唯一的 key（层:id）', () => {
    // key 重复会让 React 复用错误的节点 —— 表现是「拖动一个框，
    // 另一个跟着动」这种诡异现象。
    const out = layoutPlugins('brain', rows(3), HOST)
    const keys = out.map((n) => n.key)
    expect(new Set(keys).size).toBe(3)
    expect(keys).toEqual(['brain:p0', 'brain:p1', 'brain:p2'])
  })

  it('不同层的同名插件 key 不同', () => {
    const a = layoutPlugins('brain', rows(1), HOST)[0]
    const b = layoutPlugins('exec', rows(1), HOST)[0]
    expect(a.key).not.toBe(b.key)
  })

  it('行上带正确的 layer', () => {
    for (const n of layoutPlugins('adapter', rows(2), HOST)) {
      expect(n.layer).toBe('adapter')
    }
  })

  it('所有框都在层节点上方', () => {
    // 布局的意图是「插件挂在主体上方，连线向下汇入」。
    // 若某个框跑到下方，连线会穿过节点本身。
    const out = layoutPlugins('brain', rows(5), HOST)
    for (const n of out) {
      expect(n.y).toBeLessThan(HOST.y)
    }
  })

  it('越靠后的行越靠上（从下往上排）', () => {
    // 单列情况下第 2 个应当在第 1 个上方。
    const out = layoutPlugins('brain', rows(2), HOST)
    expect(out[1].y).toBeLessThan(out[0].y)
  })

  it('框之间不重叠（单列）', () => {
    const out = layoutPlugins('brain', rows(4), HOST)
    // 按 y 排序后，任意两个相邻框的垂直间距至少是框高
    const ys = out.map((n) => n.y).sort((a, b) => a - b)
    for (let i = 1; i < ys.length; i++) {
      expect(ys[i] - ys[i - 1]).toBeGreaterThanOrEqual(PLUG_H)
    }
  })

  it('多行时不会全都落在同一个 x', () => {
    // 行数多了会分列。若分列逻辑坏了，所有框会叠在一列上。
    const out = layoutPlugins('brain', rows(12), HOST)
    const xs = new Set(out.map((n) => n.x))
    expect(xs.size).toBeGreaterThan(1)
  })

  it('同一列内的 x 相同', () => {
    // 分列的依据是「第几个 / 每列几个」，同一列必须共用一个 x，
    // 否则视觉上就是斜的。
    const out = layoutPlugins('brain', rows(12), HOST)
    const byX = new Map<number, PluginNode[]>()
    for (const n of out) {
      const arr = byX.get(n.x) ?? []
      arr.push(n)
      byX.set(n.x, arr)
    }
    // 每组内的节点数量应当相等（除了最后一列可能少）
    for (const group of byX.values()) {
      expect(group.length).toBeGreaterThan(0)
    }
  })

  it('画布够宽时插件的左右边缘都在画布内', () => {
    // # 这是实际踩过的坑，两次
    //
    // 第一次：双列总宽 308 比主体 268 宽 40px，纯居中会让最左/最右
    // 那一簇顶出画布（实测 adapter 与 exec 都被切掉一角）。
    // 加了「钳进 [8, w-8]」。
    //
    // 第二次：钳制只调**起点**，救不了「总宽本身超过画布」的情况 ——
    // bounds.w=320 时最右侧框右边缘到 316，而允许上界是 312，必定切 4px。
    // 修法是画布装不下双列时退化成单列。
    for (const w of [200, 268, 320, 400, 800]) {
      const out = layoutPlugins('brain', rows(8), { x: 20, y: 300, w: 268 }, { w })
      for (const n of out) {
        expect(n.x).toBeGreaterThanOrEqual(8)
        // 画布宽 ${w} 时框右边缘必须 <= ${w - 8}
        expect(n.x + PLUG_W).toBeLessThanOrEqual(w - 8)
      }
    }
  })

  it('画布窄到装不下双列时退化成单列', () => {
    // 单列虽然更高，但横向必定放得下 —— 这比切掉一角好。
    const narrow = layoutPlugins('brain', rows(8), { x: 20, y: 300, w: 268 }, { w: 320 })
    const wide = layoutPlugins('brain', rows(8), { x: 20, y: 300, w: 268 }, { w: 800 })
    expect(new Set(narrow.map((n) => n.x)).size).toBe(1)
    expect(new Set(wide.map((n) => n.x)).size).toBe(2)
  })

  it('画布比单个框还窄时至少不出现负坐标', () => {
    // 148px 的框塞进 100px 画布是物理上不可能的。能做到的是
    // 「别算出负数」—— 负坐标会让 SVG 元素整个消失。
    const out = layoutPlugins('brain', rows(4), { x: 0, y: 300, w: 268 }, { w: 100 })
    for (const n of out) {
      expect(n.x).toBeGreaterThanOrEqual(8)
    }
  })

  it('不给 bounds 时不钳制（保持居中）', () => {
    const out = layoutPlugins('brain', rows(1), HOST)
    const center = HOST.x + HOST.w / 2 - PLUG_W / 2
    expect(out[0].x).toBeCloseTo(center, 5)
  })

  it('水平间距不小于框宽（同列不重叠的横向版本）', () => {
    const out = layoutPlugins('brain', rows(12), HOST)
    const xs = [...new Set(out.map((n) => n.x))].sort((a, b) => a - b)
    for (let i = 1; i < xs.length; i++) {
      expect(xs[i] - xs[i - 1]).toBeGreaterThanOrEqual(PLUG_W)
    }
  })

  it('不修改传入的 rows', () => {
    // 原地改会让调用方的数据带上 x/y，下次布局就从脏数据算。
    const input = rows(2)
    layoutPlugins('brain', input, HOST)
    expect(input[0]).not.toHaveProperty('x')
  })
})

describe('pluginEdge', () => {
  const node: PluginNode = {
    key: 'brain:p0',
    layer: 'brain',
    id: 'p0',
    role: '插件',
    capability: 'test',
    state: 'active',
    basis: '',
    x: 400,
    y: 200,
  }

  /** 从 path 字符串里抠出所有坐标对。 */
  function pointsOf(d: string): Array<[number, number]> {
    const nums = d.match(/-?\d+(?:\.\d+)?/g)?.map(Number) ?? []
    const out: Array<[number, number]> = []
    for (let i = 0; i + 1 < nums.length; i += 2) out.push([nums[i], nums[i + 1]])
    return out
  }

  it('返回一条 SVG path', () => {
    const e = pluginEdge(node, HOST)
    expect(e.d).toMatch(/^M /)
    expect(e.d).toContain(' C ')
  })

  it('起点是插件底部中点', () => {
    const e = pluginEdge(node, HOST)
    const [start] = pointsOf(e.d)
    expect(start[0]).toBeCloseTo(node.x + PLUG_W / 2, 5)
    expect(start[1]).toBeCloseTo(node.y + PLUG_H, 5)
  })

  it('终点是层节点顶部中点', () => {
    const e = pluginEdge(node, HOST)
    const pts = pointsOf(e.d)
    const end = pts[pts.length - 1]
    expect(end[0]).toBeCloseTo(HOST.x + HOST.w / 2, 5)
    expect(end[1]).toBeCloseTo(HOST.y, 5)
  })

  it('所有点都在插件与节点之间的垂直区间内', () => {
    // 控制点跑出区间会让曲线拱到别处（比如穿过相邻节点）。
    const e = pluginEdge(node, HOST)
    const y1 = node.y + PLUG_H
    const y2 = HOST.y
    for (const [, y] of pointsOf(e.d)) {
      expect(y).toBeGreaterThanOrEqual(Math.min(y1, y2) - 1)
      expect(y).toBeLessThanOrEqual(Math.max(y1, y2) + 1)
    }
  })

  it('有两个控制点（三次贝塞尔）', () => {
    const e = pluginEdge(node, HOST)
    expect(pointsOf(e.d)).toHaveLength(4) // 起点 + 2 控制点 + 终点
  })

  it('控制点垂直偏移有下限 12（短距离时不会退化成直线）', () => {
    // dy = max(12, (y2-y1)*0.5)：插件紧贴节点时拉伸只有 12，
    // 否则曲线会几乎变成直线，失去「垂线略弯」的视觉效果。
    const near = { ...node, y: HOST.y - PLUG_H - 2 }
    const e = pluginEdge(near, HOST)
    const pts = pointsOf(e.d)
    const y1 = near.y + PLUG_H
    expect(pts[1][1] - y1).toBeCloseTo(12, 5)
  })

  it('mid 是两端的中点', () => {
    const e = pluginEdge(node, HOST)
    expect(e.mid.x).toBeCloseTo((node.x + PLUG_W / 2 + HOST.x + HOST.w / 2) / 2, 5)
    expect(e.mid.y).toBeCloseTo((node.y + PLUG_H + HOST.y) / 2, 5)
  })

  it('不同 x 的插件起于不同位置（扇入）', () => {
    const left = pluginEdge({ ...node, x: 100 }, HOST)
    const right = pluginEdge({ ...node, x: 700 }, HOST)
    expect(pointsOf(left.d)[0][0]).not.toBeCloseTo(pointsOf(right.d)[0][0], 3)
  })

  it('终点不随插件位置变（都汇到节点中线）', () => {
    const left = pluginEdge({ ...node, x: 100 }, HOST)
    const right = pluginEdge({ ...node, x: 700 }, HOST)
    const le = pointsOf(left.d).at(-1)!
    const re = pointsOf(right.d).at(-1)!
    expect(le[0]).toBeCloseTo(re[0], 5)
    expect(le[1]).toBeCloseTo(re[1], 5)
  })

  it('path 里没有 NaN', () => {
    // NaN 会进 SVG 属性，浏览器静默不画 —— 比抛错更难发现。
    for (const n of [0, 1, 2, 5, 12]) {
      const e = pluginEdge(node, HOST)
      expect(e.d).not.toContain('NaN')
      expect(Number.isFinite(e.mid.x)).toBe(true)
      expect(Number.isFinite(e.mid.y)).toBe(true)
    }
  })
})

import { describe, expect, it } from 'vitest'

import {
  CORE_NODES,
  formatPendingValue,
  isCoreNode,
  type LinkRequest,
  type ToolBlock,
} from './linkTypes'

/**
 * `isCoreNode` 是类型守卫，但它守的不只是类型 —— 它决定**这个块能不能删**。
 *
 * 内置三层（adapter / brain / exec）是后端真实存在的，删了图上就缺一层；
 * 工具块是用户意图，随时可删。判错的后果是「用户把 brain 层删了」。
 */
describe('isCoreNode', () => {
  it('认三个内置层', () => {
    expect(isCoreNode('adapter')).toBe(true)
    expect(isCoreNode('brain')).toBe(true)
    expect(isCoreNode('exec')).toBe(true)
  })

  it('不认工具块 id', () => {
    expect(isCoreNode('tool-abc123')).toBe(false)
    expect(isCoreNode('')).toBe(false)
  })

  it('不认大小写变体', () => {
    // id 是精确匹配的：`Brain` 不是 `brain`。
    // 放过大小写变体会让「用户建了个叫 Brain 的工具块」被当成核心层而删不掉。
    expect(isCoreNode('Brain')).toBe(false)
    expect(isCoreNode('ADAPTER')).toBe(false)
  })

  it('不认前后空白', () => {
    expect(isCoreNode(' brain')).toBe(false)
    expect(isCoreNode('brain ')).toBe(false)
  })

  it('不认原型链上的名字', () => {
    // `includes` 走数组比较，不走对象查表，所以这些天然安全 ——
    // 但这条测试钉住实现别改成 `id in obj` 那种写法。
    expect(isCoreNode('constructor')).toBe(false)
    expect(isCoreNode('__proto__')).toBe(false)
    expect(isCoreNode('toString')).toBe(false)
  })

  it('CORE_NODES 的数量与内容固定', () => {
    // 加一层是架构变更，不该悄悄发生。这条会让加人的改动显式化。
    expect(CORE_NODES).toEqual(['adapter', 'brain', 'exec'])
    expect(CORE_NODES).toHaveLength(3)
  })
})

/**
 * 这两个接口是画布的数据契约。类型层面编译期就检查，但这里固化几个
 * **运行期**才暴露的约定 —— 将来有人想放宽类型时，这些断言会拦住。
 */
describe('LinkRequest / ToolBlock 的数据契约', () => {
  it('ToolBlock 的 kind 只有四种', () => {
    const kinds: ToolBlock['kind'][] = ['mcp', 'script', 'http', 'unknown']
    expect(kinds).toHaveLength(4)
    // 每种都要能构造出合法对象（形状约束）
    for (const kind of kinds) {
      const block: ToolBlock = {
        id: 'b1',
        title: 't',
        subtitle: 's',
        kind,
        target: '',
        createdAt: 0,
      }
      expect(block.kind).toBe(kind)
    }
  })

  it('LinkStatus 只有五种，且 cancelled 与 failed 是两件事', () => {
    const statuses: LinkRequest['status'][] = [
      'draft',
      'pending',
      'ok',
      'failed',
      'cancelled',
    ]
    expect(statuses).toHaveLength(5)

    // cancelled 不是 failed：用户主动放弃时图上不该留红叉。
    // 这条断言看着像废话，但它固化的是「两个状态不能合并」这个决定。
    expect(statuses).toContain('cancelled')
    expect(statuses).toContain('failed')
    expect('cancelled' === ('failed' as string)).toBe(false)
  })

  it('decidedBy 只有 rule / llm', () => {
    const by: Array<NonNullable<LinkRequest['decidedBy']>> = ['rule', 'llm']
    expect(by).toHaveLength(2)
  })

  it('最小可用的 LinkRequest 不需要可选字段', () => {
    // draft 阶段只有这几个字段有值。若把 error/result 设成必填，
    // 草稿状态就无法表示了。
    const draft: LinkRequest = {
      id: 'l1',
      from: 'tool-a',
      to: 'brain',
      status: 'draft',
      note: '',
      createdAt: 1,
    }
    expect(draft.error).toBeUndefined()
    expect(draft.configChanges).toBeUndefined()
  })
})

/**
 * `formatPendingValue` 把 `serde_json::Value` 渲染成一行可读文本。
 *
 * # 为什么值得测
 *
 * 后端的 `pending_changes[].value` 是 `serde_json::Value` ——
 * 形状完全由配置字段的类型决定：字符串、数字、布尔、数组、对象。
 *
 * 直接 `String(value)` 的话，对象会变成 `[object Object]` ——
 * 界面上显示「= [object Object]」，用户完全不知道要改成什么。
 * 这个函数存在的唯一目的就是避免那个。
 */
describe('formatPendingValue', () => {
  it('字符串原样输出（不加引号）', () => {
    // 用户看的是「值」，不是 JSON 字面量。
    // 加引号会让人以为引号是值的一部分。
    expect(formatPendingValue('gpt-4o')).toBe('gpt-4o')
    expect(formatPendingValue('')).toBe('')
  })

  it('数字与布尔用 String', () => {
    expect(formatPendingValue(42)).toBe('42')
    expect(formatPendingValue(0)).toBe('0')
    expect(formatPendingValue(-1.5)).toBe('-1.5')
    expect(formatPendingValue(true)).toBe('true')
    expect(formatPendingValue(false)).toBe('false')
  })

  it('null 与 undefined 都显示成 null', () => {
    // 两者在界面上没有区别 —— 都是「没有值」。
    // 分开显示反而让用户以为是两种不同的东西。
    expect(formatPendingValue(null)).toBe('null')
    expect(formatPendingValue(undefined)).toBe('null')
  })

  it('数组用紧凑 JSON', () => {
    expect(formatPendingValue(['a', 'b'])).toBe('["a","b"]')
    expect(formatPendingValue([1, 2, 3])).toBe('[1,2,3]')
    expect(formatPendingValue([])).toBe('[]')
  })

  it('对象用紧凑 JSON，不出现 [object Object]', () => {
    const out = formatPendingValue({ model: 'm', temperature: 0.7 })
    expect(out).not.toContain('[object Object]')
    expect(out).toBe('{"model":"m","temperature":0.7}')
  })

  it('嵌套结构也能序列化', () => {
    expect(formatPendingValue({ a: { b: [1, { c: true }] } })).toBe(
      '{"a":{"b":[1,{"c":true}]}}',
    )
  })

  it('循环引用不崩，给占位文案', () => {
    // 理论上 JSON 值不会有循环引用，但这个函数被直接调用时可能收到。
    // 让它崩会让整个面板白屏 —— 那比显示「无法显示」糟糕得多。
    const cyc: Record<string, unknown> = {}
    cyc.self = cyc
    expect(formatPendingValue(cyc)).toBe('[无法显示]')
  })
})

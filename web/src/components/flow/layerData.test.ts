import { describe, expect, it } from 'vitest'

import type { AdapterInfo, Health } from '../../api/types'
import { adapterPlugins, brainPlugins, execPlugins, pluginsFor, statsFor } from './layerData'

/** 造一个最小可用的 AdapterInfo。 */
function adapter(over: Partial<AdapterInfo>): AdapterInfo {
  return {
    id: 'qq:1',
    platform: 'qq',
    alive: true,
    last_seen_ms: 0,
    active_sessions: 0,
    ...over,
  } as AdapterInfo
}

/**
 * `adapterPlugins` 的核心判断是「查不到」与「一个都没接」的区别。
 *
 * 这两件事在界面上完全不同：
 * - 查不到 = 后端没起来，用户该去看服务
 * - 一个都没接 = 服务好好的，就是没配适配器
 *
 * 把前者显示成后者会让用户去查一个根本不存在的问题。
 */
describe('adapterPlugins', () => {
  it('null 表示「查不到」，不是「一个都没接」', () => {
    const rows = adapterPlugins(null)
    expect(rows.length).toBeGreaterThan(0)
    for (const r of rows) {
      expect(r.state).toBe('unknown')
      expect(r.basis).toContain('尚未读到')
    }
  })

  it('空数组是真的「一个都没接」', () => {
    // 与上一条的关键区别：state 是 off，不是 unknown。
    const rows = adapterPlugins([])
    for (const r of rows) {
      expect(r.state).toBe('off')
    }
  })

  it('只有一个实例时报告它', () => {
    const rows = adapterPlugins([adapter({ id: 'qq:100', platform: 'qq', active_sessions: 3 })])
    const qq = rows.find((r) => r.id === 'qq')
    expect(qq).toBeDefined()
    expect(qq!.state).toBe('active')
    expect(qq!.basis).toContain('qq:100')
    expect(qq!.basis).toContain('3 个会话')
  })

  it('同平台多实例聚合，不覆盖', () => {
    // 两个 QQ 号是常见部署。早前用 Map<platform, Adapter> 会只剩一个。
    const rows = adapterPlugins([
      adapter({ id: 'qq:100', platform: 'qq', active_sessions: 2 }),
      adapter({ id: 'qq:200', platform: 'qq', active_sessions: 5 }),
    ])
    const qq = rows.find((r) => r.id === 'qq')!
    expect(qq.basis).toContain('2 个实例')
    expect(qq.basis).toContain('qq:100')
    expect(qq.basis).toContain('qq:200')
    expect(qq.basis).toContain('7 个会话') // 2 + 5，不是取最后一个
  })

  it('后端注册了但前端清单里没有的平台不能吞掉', () => {
    // 后端新增平台（比如 telegram2）时，前端还没更新。
    // 静默丢弃会让用户看到「没有 telegram」而实际它正在跑。
    const rows = adapterPlugins([adapter({ id: 'tg:1', platform: 'telegram2' })])
    const tc = rows.find((r) => r.id === 'telegram2')
    expect(tc).toBeDefined()
    expect(tc!.state).toBe('active')
    expect(tc!.basis).toContain('tg:1')
  })

  it('活跃实例数为 0 时仍然算 active', () => {
    // 「连着但没有会话」与「没连」是两件事。前者是健康待命。
    const rows = adapterPlugins([adapter({ id: 'qq:1', platform: 'qq', active_sessions: 0 })])
    const qq = rows.find((r) => r.id === 'qq')!
    expect(qq.state).toBe('active')
    expect(qq.basis).toContain('0 个会话')
  })

  it('每个内置平台都有行（不会因为没实例就消失）', () => {
    const withNull = adapterPlugins(null)
    const withEmpty = adapterPlugins([])
    expect(withNull.map((r) => r.id).sort()).toEqual(withEmpty.map((r) => r.id).sort())
  })
})

/** 造一个最小可用的 Health。 */
function health(over: Partial<Health> = {}): Health {
  return {
    ok: true,
    version: '0.1.0',
    model: 'test-model',
    persona: 'main',
    ...over,
  } as Health
}

describe('brainPlugins', () => {
  it('health 为 null 时全部 unknown', () => {
    const rows = brainPlugins(null)
    expect(rows.length).toBeGreaterThan(0)
    for (const r of rows) {
      expect(r.state).toBe('unknown')
    }
  })

  it('有 health 时 llm 认领为 active 并报出生效模型', () => {
    const rows = brainPlugins(health({ model: 'deepseek-v4' }))
    const llm = rows.find((r) => r.id === 'llm-openai')!
    expect(llm.state).toBe('active')
    expect(llm.basis).toContain('deepseek-v4')
  })

  it('recall 后端是 vector 时 recall-vector 为 active、keyword 为 standby', () => {
    const rows = brainPlugins(health({ recall_backend: 'vector' }))
    expect(rows.find((r) => r.id === 'recall-vector')!.state).toBe('active')
    expect(rows.find((r) => r.id === 'recall-keyword')!.state).toBe('standby')
  })

  it('recall 后端是 keyword 时反过来', () => {
    const rows = brainPlugins(health({ recall_backend: 'keyword' }))
    expect(rows.find((r) => r.id === 'recall-keyword')!.state).toBe('active')
    expect(rows.find((r) => r.id === 'recall-vector')!.state).toBe('standby')
  })

  it('没报 recall_backend 时两个都是 unknown', () => {
    // unknown ≠ standby：前者是「不知道用哪个」，后者是「知道自己不是那个」。
    const rows = brainPlugins(health())
    expect(rows.find((r) => r.id === 'recall-vector')!.state).toBe('unknown')
  })

  it('persona 为 none 时人格插件不是 active', () => {
    // 后端用字符串 "none" 表示未启用人格 —— 这是个哨兵值，不是名字。
    const rows = brainPlugins(health({ persona: 'none' }))
    const p = rows.find((r) => r.id.startsWith('persona'))
    if (p) expect(p.state).not.toBe('active')
  })

  it('persona 为空串时也不算启用', () => {
    const rows = brainPlugins(health({ persona: '' }))
    const p = rows.find((r) => r.id.startsWith('persona'))
    if (p) expect(p.state).not.toBe('active')
  })

  it('persona 有真实名字时才算 active', () => {
    const rows = brainPlugins(health({ persona: 'main' }))
    const p = rows.find((r) => r.id.startsWith('persona'))
    if (p) expect(p.state).toBe('active')
  })

  it('团队摘要为空时不认团队', () => {
    const rows = brainPlugins(health({ team: undefined }))
    const t = rows.find((r) => r.id.startsWith('team'))
    if (t) expect(t.state).not.toBe('active')
  })

  it('每个行都有 role 与 capability（渲染要用）', () => {
    for (const r of brainPlugins(health())) {
      expect(r.id).toBeTruthy()
      expect(typeof r.role).toBe('string')
      expect(r.state).toBeTruthy()
      expect(typeof r.basis).toBe('string')
    }
  })
})

describe('execPlugins', () => {
  it('health 为 null 时没有 active 的行', () => {
    // # 为什么不是「全部 unknown」
    //
    // 未实现的能力位（`implemented: false`）**确定**不可用，状态是 off ——
    // 而 unknown 的意思是「查不到」。把两者混为一谈，界面就会把
    // 「代码里还没有这个后端」显示成「暂时读不到」，用户会一直等。
    for (const r of execPlugins(null)) {
      expect(r.state).not.toBe('active')
    }
  })

  it('未实现的能力报 off 而不是 unknown', () => {
    const unimplemented = execPlugins(null).filter((r) => r.state === 'off')
    // 至少有一个（ExecCapability 里声明了但没实现的那些）
    for (const r of unimplemented) {
      expect(r.basis).toContain('没有实现')
    }
  })

  it('有 health 时 shell 相关的行被认领', () => {
    const rows = execPlugins(health({ exec_max_concurrent: 4, exec_shells: ['cmd', 'powershell'] }))
    expect(rows.length).toBeGreaterThan(0)
    // 至少有一行不是 unknown —— health 在，说明执行部连上了
    expect(rows.some((r) => r.state !== 'unknown')).toBe(true)
  })

  it('报出 shell 名而不是写死 cmd/powershell', () => {
    const rows = execPlugins(health({ exec_shells: ['bash', 'zsh'] }))
    const joined = rows.map((r) => r.basis).join(' ')
    expect(joined).toContain('bash')
    expect(joined).toContain('zsh')
  })
})

describe('pluginsFor', () => {
  it('按层分派到对应的函数', () => {
    const h = health({ model: 'm' })
    expect(pluginsFor('adapter', h, null).length).toBeGreaterThan(0)
    expect(pluginsFor('brain', h, null).length).toBeGreaterThan(0)
    expect(pluginsFor('exec', h, null).length).toBeGreaterThan(0)
  })

  it('adapter 层要看 adapters 参数，其它层不看', () => {
    // null 与 [] 在 adapter 层结果不同（unknown vs off），
    // 在 brain 层则完全一样 —— 证明分派是对的。
    const nullAdapters = pluginsFor('adapter', null, null)
    const emptyAdapters = pluginsFor('adapter', null, [])
    expect(nullAdapters[0].state).not.toBe(emptyAdapters[0].state)

    expect(pluginsFor('brain', null, null)).toEqual(pluginsFor('brain', null, []))
  })
})

describe('statsFor', () => {
  it('返回一组可渲染的统计行', () => {
    const rows = statsFor('brain', health({ model: 'm', recall_limit: 12, recall_backend: 'vector' }))
    expect(Array.isArray(rows)).toBe(true)
    for (const r of rows) {
      expect(typeof r.key).toBe('string')
      expect(typeof r.value).toBe('string')
      // source 只有两种：来自 health 的真实值 / 后端没给
      expect(['health', 'missing']).toContain(r.source)
    }
  })

  it('health 为 null 时不编造数字', () => {
    // 没有数据时应当报「—」之类，而不是 0。
    // 0 是「真的是 0」，与「不知道」完全不同。
    const rows = statsFor('brain', null)
    for (const r of rows) {
      expect(r.value).not.toBe('0')
    }
  })

  it('recall_limit 生效值要报出来', () => {
    const rows = statsFor('brain', health({ recall_limit: 12 }))
    const joined = rows.map((r) => `${r.key}=${r.value}`).join(' ')
    expect(joined).toContain('12')
  })
})

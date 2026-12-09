import { describe, expect, it } from 'vitest'

import type { Health } from '../../api/types'
import { rowsOf } from './HealthPanel'

/** 最小可用的 health。 */
function health(over: Partial<Health> = {}): Health {
  return {
    ok: true,
    version: '0.1.0',
    model: 'test-model',
    persona: 'main',
    ...over,
  } as Health
}

/** 按 key 找一行。 */
function row(h: Health, key: string) {
  return rowsOf(h).find((r) => r.key === key)
}

/**
 * `rowsOf` 决定健康面板上显示什么。
 *
 * 核心原则只有一条：**「未上报」与「真的是 0」必须区分**。
 * 前者是「不知道」，后者是一个事实。把两者混同，运维会去查一个
 * 根本不存在的问题（或者反过来，对一个真问题视而不见）。
 */
describe('rowsOf', () => {
  describe('基础四行', () => {
    it('总是包含 ok / version / model / persona', () => {
      const keys = rowsOf(health()).map((r) => r.key)
      expect(keys).toContain('ok')
      expect(keys).toContain('version')
      expect(keys).toContain('model')
      expect(keys).toContain('persona')
    })

    it('ok 转成字符串而不是布尔', () => {
      // 渲染层只接受 string；直接放 boolean 会渲染成空。
      expect(row(health({ ok: true }), 'ok')!.value).toBe('true')
      expect(row(health({ ok: false }), 'ok')!.value).toBe('false')
    })

    it('persona 为空串时写「（空）」而不是留白', () => {
      // 留白会让人以为这一行渲染坏了。
      expect(row(health({ persona: '' }), 'persona')!.value).toBe('（空）')
    })

    it('每行都有 origin 与 configNote', () => {
      for (const r of rowsOf(health())) {
        expect(['生效值', '配置值']).toContain(r.origin)
        expect(typeof r.configNote).toBe('string')
        expect(r.configNote.length).toBeGreaterThan(0)
      }
    })
  })

  describe('缺值处理', () => {
    it('recall_limit 缺省时写「未上报」而不是 0', () => {
      // 这是最关键的一条：0 条召回上限意味着「一条都不召回」，
      // 与「不知道怎么配」是完全不同的问题。
      const r = row(health({ recall_limit: undefined }), 'recall_limit')!
      expect(r.value).toBe('未上报')
      expect(r.value).not.toBe('0')
    })

    it('recall_limit 真的是 0 时报 0', () => {
      // 反向确认：真的 0 不能被写成「未上报」。
      expect(row(health({ recall_limit: 0 }), 'recall_limit')!.value).toBe('0')
    })

    it('recall_backend 缺省时写「未上报」', () => {
      expect(row(health({ recall_backend: undefined }), 'recall_backend')!.value).toBe('未上报')
    })

    it('recall_backend 是 vector 时说明语义检索已生效', () => {
      const r = row(health({ recall_backend: 'vector' }), 'recall_backend')!
      expect(r.value).toBe('vector')
      expect(r.configNote).toContain('语义检索已生效')
    })

    it('recall_backend 不是 vector 时说明在走降级', () => {
      const r = row(health({ recall_backend: 'keyword' }), 'recall_backend')!
      expect(r.configNote).toContain('降级')
    })

    it('exec_max_concurrent 缺省时写「未上报」', () => {
      expect(row(health({ exec_max_concurrent: undefined }), 'exec_max_concurrent')!.value).toBe(
        '未上报',
      )
    })

    it('exec_max_concurrent 是 0 时报 0', () => {
      expect(row(health({ exec_max_concurrent: 0 }), 'exec_max_concurrent')!.value).toBe('0')
    })

    it('exec_shells 缺省时说明是握手没完成', () => {
      const r = row(health({ exec_shells: undefined }), 'exec_shells')!
      expect(r.value).toBe('未上报')
      expect(r.configNote).toContain('没连上')
    })

    it('exec_shells 是空数组也当未上报', () => {
      // 空数组说明执行部连上了但一个 shell 都没有 —— 那是异常状态，
      // 显示成空白会让它看起来正常。
      expect(row(health({ exec_shells: [] }), 'exec_shells')!.value).toBe('未上报')
    })

    it('exec_shells 有值时用分隔符连起来', () => {
      const r = row(health({ exec_shells: ['cmd', 'powershell'] }), 'exec_shells')!
      expect(r.value).toBe('cmd · powershell')
    })

    it('team 缺省时写「未启用」而不是「未上报」', () => {
      // 团队是可选能力，「没开」是正常状态，不是「读不到」。
      // 用「未上报」会让用户以为后端有问题。
      const r = row(health({ team: undefined }), 'team')!
      expect(r.value).toBe('未启用')
    })

    it('team 有值时原样显示摘要', () => {
      const summary = '已启用，max_delegations=3，智能体：coder / researcher / ops'
      expect(row(health({ team: summary }), 'team')!.value).toBe(summary)
    })
  })

  describe('行的顺序与数量', () => {
    it('键不重复', () => {
      // 重复的 key 会让 React 渲染出错行（复用到别的行上）。
      const keys = rowsOf(health()).map((r) => r.key)
      expect(new Set(keys).size).toBe(keys.length)
    })

    it('最少 9 行（四基础 + 五个可选）', () => {
      const rows = rowsOf(health())
      expect(rows.length).toBeGreaterThanOrEqual(9)
    })

    it('有没有可选字段，行数一致', () => {
      // 每行都有「缺省写法」，所以行数恒定 —— 界面不会因为后端少给
      // 一个字段就塌掉一行。
      const bare = rowsOf(health())
      const full = rowsOf(
        health({
          recall_limit: 12,
          recall_backend: 'vector',
          exec_max_concurrent: 4,
          exec_shells: ['cmd'],
          team: '已启用',
        }),
      )
      expect(full.length).toBe(bare.length)
    })

    it('前四行顺序固定', () => {
      const keys = rowsOf(health()).map((r) => r.key).slice(0, 4)
      expect(keys).toEqual(['ok', 'version', 'model', 'persona'])
    })
  })
})

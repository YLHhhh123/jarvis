// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { LinkRequest } from './linkTypes'
import { LinkDetail } from './LinkDetail'

/**
 * `LinkDetail` 的渲染。
 *
 * # 为什么这些断言值得写
 *
 * 这个面板是用户点开一条连线后**唯一的**信息来源。它渲染错的方式
 * 全都很安静 —— 不会抛异常，只是「该显示的东西没显示」：
 *
 * 1. **闸门不显示** → 用户看到「没打通」，但不知道为什么、该改什么。
 * 2. **`pending_changes` 不显示** → 过了全部闸门的变更用户永远看不到，
 *    功能等于不存在。
 * 3. **`reload` 标记不显示** → 用户改完配置以为生效了，其实要重启。
 *
 * 这些都不会报错，只会让功能「看起来做完了但没用」。
 *
 * # 为什么要手动 `cleanup`
 *
 * `@testing-library/react` 的自动清理挂在 vitest 的 `afterEach` 上，
 * 而那个挂载需要 `globals: true`。本项目没开（`describe` / `it` 都是
 * 显式 import 的），所以自动清理不生效 —— 不加这一行的话，每次
 * `render` 都堆在同一个 `document.body` 上，后一个用例会看到前一个
 * 的残留节点，断言「不存在」全部假失败。
 */
afterEach(cleanup)

/** 造一个最小可用的 `LinkRequest`。 */
function link(over: Partial<LinkRequest> = {}): LinkRequest {
  return {
    id: 'lnk-1',
    from: 'brain',
    to: 'blk-1',
    status: 'ok',
    note: '',
    createdAt: 1700000000000,
    ...over,
  }
}

const nameOf = (id: string) => (id === 'brain' ? '决策部' : id === 'blk-1' ? '我的工具' : id)

function renderDetail(over: Partial<LinkRequest> = {}, cb: Partial<Parameters<typeof LinkDetail>[0]> = {}) {
  const props = {
    link: link(over),
    nameOf,
    onOpen: vi.fn(),
    onRemove: vi.fn(),
    onClose: vi.fn(),
    ...cb,
  }
  return { ...render(<LinkDetail {...props} />), props }
}

describe('LinkDetail', () => {
  it('显示两端名字与方向说明', () => {
    renderDetail()
    // 两端的可读名都要出现（方向那块 + 说明那句）
    expect(screen.getAllByText('决策部').length).toBeGreaterThan(0)
    expect(screen.getAllByText('我的工具').length).toBeGreaterThan(0)
    // 方向语义必须写清楚 —— 「A 能调用 B」不是「A 和 B 连着」
    expect(screen.getByText(/能调用/)).toBeTruthy()
  })

  it('成功时显示决策部说明', () => {
    renderDetail({ status: 'ok', result: '两端都是 MCP，协议一致' })
    expect(screen.getByText('决策部说明')).toBeTruthy()
    expect(screen.getByText('两端都是 MCP，协议一致')).toBeTruthy()
  })

  it('失败时把标题换成「原因」', () => {
    renderDetail({ status: 'failed', error: '目标是 shell 脚本，没有可调用的接口' })
    // 失败时标题不该是「决策部说明」—— 那不是说明，是拒绝理由
    expect(screen.getByText('原因')).toBeTruthy()
    expect(screen.getByText('目标是 shell 脚本，没有可调用的接口')).toBeTruthy()
  })

  it('显示判定方是规则还是模型', () => {
    const { unmount } = renderDetail({ decidedBy: 'rule' })
    expect(screen.getByText('本地规则')).toBeTruthy()
    unmount()

    renderDetail({ decidedBy: 'llm' })
    expect(screen.getByText('决策部（模型）')).toBeTruthy()
  })

  // ---------------------------------------------------------------- //
  // 闸门
  // ---------------------------------------------------------------- //

  it('没有闸门时不渲染闸门区', () => {
    renderDetail({ status: 'failed', error: 'x' })
    // 网络错误时压根没走到闸门，不该出现一个空面板
    expect(screen.queryByText('闸门')).toBeNull()
  })

  it('渲染每道闸门与通过计数', () => {
    renderDetail({
      status: 'failed',
      gates: [
        { gate: '规则', pass: true, detail: '两端存在、非自连', by: 'rule' },
        { gate: '技术方案', pass: false, detail: '协议不兼容', by: 'llm' },
      ],
    })

    expect(screen.getByText('闸门')).toBeTruthy()
    // 计数要让用户一眼看出「过了几道」
    expect(screen.getByText('（1/2 通过）')).toBeTruthy()
    // 「规则」既是闸门名也是判定方徽标，所以会出现两次 ——
    // 那正是设计：用户看名字知道是哪道，看徽标知道是谁判的。
    expect(screen.getAllByText('规则').length).toBe(2)
    expect(screen.getByText('技术方案')).toBeTruthy()
    // 每道的结论
    expect(screen.getByText('通过')).toBeTruthy()
    expect(screen.getByText('未过')).toBeTruthy()
    // 每道的说明
    expect(screen.getByText('两端存在、非自连')).toBeTruthy()
    expect(screen.getByText('协议不兼容')).toBeTruthy()
  })

  it('标注闸门是谁判的', () => {
    renderDetail({
      status: 'ok',
      gates: [
        { gate: '规则', pass: true, detail: 'a', by: 'rule' },
        { gate: '技术方案', pass: true, detail: 'b', by: 'llm' },
      ],
    })
    // 「规则」既是闸门名又是徽标（两次），「模型」只是徽标（一次）
    expect(screen.getAllByText('规则').length).toBe(2)
    expect(screen.getByText('模型')).toBeTruthy()
  })

  it('点出卡在第一道没过的闸门，并按判定方给不同建议', () => {
    renderDetail({
      status: 'failed',
      gates: [
        { gate: '规则', pass: true, detail: 'a', by: 'rule' },
        { gate: '技术方案', pass: false, detail: 'b', by: 'llm' },
        { gate: '字段校验', pass: false, detail: 'c', by: 'rule' },
      ],
    })
    // 第一道没过的才是用户该处理的
    expect(screen.getByText(/卡在「技术方案」/)).toBeTruthy()
    // 模型判的要换接法，不是改配置
    expect(screen.getByText(/换个接法/)).toBeTruthy()
  })

  it('规则拦的给出「改配置」建议', () => {
    renderDetail({
      status: 'failed',
      gates: [{ gate: '规则', pass: false, detail: '自己连自己', by: 'rule' }],
    })
    expect(screen.getByText(/改配置能解决/)).toBeTruthy()
  })

  it('全部通过时不出现「卡在」那句', () => {
    renderDetail({
      status: 'ok',
      gates: [
        { gate: '规则', pass: true, detail: 'a', by: 'rule' },
        { gate: '技术方案', pass: true, detail: 'b', by: 'llm' },
      ],
    })
    expect(screen.queryByText(/卡在/)).toBeNull()
    expect(screen.getByText('（2/2 通过）')).toBeTruthy()
  })

  // ---------------------------------------------------------------- //
  // 待确认的变更
  // ---------------------------------------------------------------- //

  it('没有待确认变更时不渲染该区', () => {
    renderDetail({ status: 'ok', result: 'x' })
    expect(screen.queryByText('待确认的变更')).toBeNull()
  })

  it('渲染待确认变更与值', () => {
    renderDetail({
      status: 'ok',
      pendingChanges: [{ path: 'llm.model', value: 'gpt-4o', reload: 'hot' }],
    })
    expect(screen.getByText('待确认的变更')).toBeTruthy()
    // 明确说明还没写入 —— 否则用户以为已经生效了
    expect(screen.getByText('（还没写入配置文件）')).toBeTruthy()
    expect(screen.getByText('llm.model')).toBeTruthy()
    expect(screen.getByText(/gpt-4o/)).toBeTruthy()
  })

  it('区分热加载与需重启', () => {
    renderDetail({
      status: 'ok',
      pendingChanges: [
        { path: 'llm.model', value: 'a', reload: 'hot' },
        { path: 'exec.max_concurrent', value: 8, reload: 'restart' },
      ],
    })
    // 这个标记不能省：用户改完以为生效了、其实要重启，是最典型的困惑
    expect(screen.getByText('热加载')).toBeTruthy()
    expect(screen.getByText('需重启')).toBeTruthy()
  })

  it('对象值不渲染成 [object Object]', () => {
    renderDetail({
      status: 'ok',
      pendingChanges: [
        { path: 'llm.headers', value: { 'X-Token': 'abc' }, reload: 'hot' },
      ],
    })
    expect(screen.queryByText(/\[object Object\]/)).toBeNull()
    expect(screen.getByText(/X-Token/)).toBeTruthy()
  })

  it('数字与布尔值正常显示', () => {
    renderDetail({
      status: 'ok',
      pendingChanges: [
        { path: 'exec.max_concurrent', value: 8, reload: 'restart' },
        { path: 'llm.stream', value: true, reload: 'hot' },
      ],
    })
    expect(screen.getByText(/= 8/)).toBeTruthy()
    expect(screen.getByText(/= true/)).toBeTruthy()
  })

  // ---------------------------------------------------------------- //
  // 交互
  // ---------------------------------------------------------------- //

  it('三个按钮都能触发回调', () => {
    const { props } = renderDetail()

    fireEvent.click(screen.getByLabelText('关闭'))
    expect(props.onClose).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByText('删除这条连接'))
    expect(props.onRemove).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByText('详细结果'))
    expect(props.onOpen).toHaveBeenCalledTimes(1)
  })

  it('状态标签随状态变化', () => {
    const cases: Array<[LinkRequest['status'], string]> = [
      ['draft', '草稿'],
      ['pending', '判断中'],
      ['ok', '已打通'],
      ['failed', '没打通'],
      ['cancelled', '已取消'],
    ]
    for (const [status, label] of cases) {
      const { unmount } = renderDetail({ status })
      expect(screen.getByText(label)).toBeTruthy()
      unmount()
    }
  })

  it('显示耗时（有起止时间时）', () => {
    renderDetail({ startedAt: 1000, settledAt: 4500 })
    // 3.5 秒 —— 用户想知道「这次判断花了多久」
    expect(screen.getByText('3.50s')).toBeTruthy()
  })

  it('没有起止时间时不显示耗时', () => {
    renderDetail({ status: 'draft' })
    expect(screen.queryByText(/^\d+\.\d+s$/)).toBeNull()
  })
})

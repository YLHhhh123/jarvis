// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest'

import * as client from '../../api/client'
import { HttpError, OfflineError, PluginInUseError } from '../../api/client'
import type { ActivePlugins, PluginList, PluginUninstallResult } from '../../api/types'
import { groupUsesByTurn, PluginsPage, pluginsErrorText } from './PluginsPage'

/**
 * `PluginsPage` 的渲染与交互。
 *
 * # 为什么这页的测试比别的页更该写
 *
 * 这页最关键的失败方式**不会报错**：409 到了，页面只弹一句「卸载失败」，
 * 用户就永远不知道该停哪个任务 —— 而那正是后端拒绝卸载的唯一原因
 * （否则会出现「任务还在用、注册表里却没有」的怪状态）。
 * 所以这组测试的重心是 **409 路径**：
 *
 * 1. **409 的 `users` 必须列出来** —— 用户要的是「哪个任务在用」。
 * 2. **409 的 `hint` 必须原样显示** —— 后端已经写好了「先停掉它们」的路。
 * 3. **409 不能显示成普通错误** —— 两者要用户做的事完全不同。
 * 4. **开关只发变化的那一个** —— 发全量等于把旧值写回去（增量语义）。
 * 5. **后端 `note` 原样显示** —— 自己翻译迟早和后端漂移。
 *
 * # 为什么要手动 `cleanup`
 *
 * `@testing-library/react` 的自动清理挂在 vitest 的 `afterEach` 上，
 * 而那个挂载需要 `globals: true`。本项目没开（`describe` / `it` 都是
 * 显式 import 的），所以自动清理不生效 —— 不加这一行的话，每次 `render`
 * 都堆在同一个 `document.body` 上，后一个用例会看到前一个的残留节点，
 * 断言「不存在」全部假失败。
 */
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

// ---------------------------------------------------------------------------
// 夹具
// ---------------------------------------------------------------------------

const LIST_NOTE = '改动对正在跑的任务不生效，下一个任务开始时生效'
const PATCH_NOTE = '已保存。正在跑的任务不受影响，下一个任务开始生效。'
const UNINSTALL_NOTE = '已从开关表移除。正在跑的任务不受影响（它们持有自己的快照）。'

function listOf(
  over: Partial<PluginList> = {},
  plugins: PluginList['plugins'] = [
    { id: 'tools-builtin', enabled: true },
    { id: 'recall-vector', enabled: true },
    { id: 'web-search', enabled: false },
  ],
): PluginList {
  return {
    ok: true,
    epoch: 7,
    enabled_count: plugins.filter((p) => p.enabled).length,
    plugins,
    note: LIST_NOTE,
    ...over,
  }
}

function activeOf(uses: ActivePlugins['uses'] = [], count?: number): ActivePlugins {
  const turns = new Set(uses.map((u) => u.turn))
  return { ok: true, count: count ?? turns.size, uses }
}

const UNINSTALL_OK: PluginUninstallResult = {
  ok: true,
  plugin: 'recall-vector',
  removed: true,
  note: UNINSTALL_NOTE,
}

/** 后端 409 的真实形状（逐字抄 `server_mode.rs::handle_plugins_uninstall`）。 */
const IN_USE_ERROR =
  '插件 "recall-vector" 正被 2 个运行中的任务使用（turn-a、turn-b），不能卸载。需要先强制停止这些任务，或等它们跑完。'
const IN_USE_HINT = '先停止这些任务（POST /v1/session/{id}/abort 或等它们跑完），再卸载'

function inUseError(plugin = 'recall-vector', users = ['turn-a', 'turn-b']): PluginInUseError {
  return new PluginInUseError(`/v1/plugins/${plugin}`, {
    error: IN_USE_ERROR,
    code: 'plugin_in_use',
    plugin,
    users,
    hint: IN_USE_HINT,
  })
}

let listSpy: MockInstance<typeof client.getPlugins>
let patchSpy: MockInstance<typeof client.patchPlugins>
let activeSpy: MockInstance<typeof client.getActivePlugins>
let uninstallSpy: MockInstance<typeof client.uninstallPlugin>

beforeEach(() => {
  listSpy = vi.spyOn(client, 'getPlugins').mockResolvedValue(listOf())
  patchSpy = vi.spyOn(client, 'patchPlugins').mockResolvedValue({
    ok: true,
    changed: 1,
    epoch: 8,
    note: PATCH_NOTE,
  })
  activeSpy = vi.spyOn(client, 'getActivePlugins').mockResolvedValue(activeOf())
  uninstallSpy = vi.spyOn(client, 'uninstallPlugin').mockResolvedValue(UNINSTALL_OK)
})

/** 挂载页面并等首轮列表落地。 */
async function renderPage() {
  const r = render(<PluginsPage />)
  await waitFor(() => expect(listSpy).toHaveBeenCalled())
  await waitFor(() => expect(screen.queryByText('读取插件…')).toBeNull())
  return r
}

/** 「插件」那块面板（按二级标题定位 —— 端点文案是一整串，按它找会断）。 */
function listPanel(): HTMLElement {
  const sec = screen.getByRole('heading', { level: 2, name: '插件' }).closest('section')
  if (!sec) throw new Error('没找到插件面板')
  return sec as HTMLElement
}

/** 某条插件所在的行（`<li>`）。限定在插件面板里 —— 占用表里也有同名 id 的标签。 */
function rowOf(id: string): HTMLElement {
  const el = within(listPanel()).getByText(id).closest('li')
  if (!el) throw new Error(`没找到插件行：${id}`)
  return el as HTMLElement
}

/** 「哪些任务正在用哪些插件」那块面板。 */
function activePanel(): HTMLElement {
  const sec = screen.getByText('GET /v1/plugins/active').closest('section')
  if (!sec) throw new Error('没找到占用面板')
  return sec as HTMLElement
}

// ---------------------------------------------------------------------------
// 纯函数
// ---------------------------------------------------------------------------

describe('groupUsesByTurn', () => {
  it('把「任务 × 插件」的展开按任务归并', () => {
    const g = groupUsesByTurn([
      { turn: 'turn-a', plugin: 'tools-builtin' },
      { turn: 'turn-a', plugin: 'recall-vector' },
      { turn: 'turn-b', plugin: 'recall-vector' },
    ])
    expect(g).toEqual([
      { turn: 'turn-a', plugins: ['tools-builtin', 'recall-vector'] },
      { turn: 'turn-b', plugins: ['recall-vector'] },
    ])
  })

  it('不重排 —— 顺序是后端定的（可复现）', () => {
    // 后端已按 turn 再按 plugin 排序；前端重排会让「谁在用」在不同刷新之间跳来跳去。
    const g = groupUsesByTurn([
      { turn: 'turn-b', plugin: 'z' },
      { turn: 'turn-a', plugin: 'y' },
    ])
    expect(g.map((x) => x.turn)).toEqual(['turn-b', 'turn-a'])
  })

  it('同一任务里重复的插件只留一条', () => {
    const g = groupUsesByTurn([
      { turn: 'turn-a', plugin: 'x' },
      { turn: 'turn-a', plugin: 'x' },
    ])
    expect(g).toEqual([{ turn: 'turn-a', plugins: ['x'] }])
  })

  it('空输入是空数组', () => {
    expect(groupUsesByTurn([])).toEqual([])
  })
})

describe('pluginsErrorText', () => {
  it('HttpError 带状态码', () => {
    expect(pluginsErrorText(new HttpError(400, '/v1/plugins', 'changes 为空'))).toBe(
      'HTTP 400 changes 为空',
    )
  })

  it('OfflineError 用它自己的文案', () => {
    expect(pluginsErrorText(new OfflineError())).toContain('后端未连接')
  })

  it('未知形状不炸', () => {
    expect(pluginsErrorText('boom')).toBe('boom')
    expect(pluginsErrorText(undefined)).toBe('undefined')
  })
})

// ---------------------------------------------------------------------------
// 列表渲染
// ---------------------------------------------------------------------------

describe('PluginsPage — 列表渲染', () => {
  it('列出每个插件 id 与开关状态', async () => {
    await renderPage()
    expect(screen.getByText('tools-builtin')).toBeTruthy()
    expect(screen.getByText('recall-vector')).toBeTruthy()
    expect(screen.getByText('web-search')).toBeTruthy()

    // 开关跟着 enabled 走
    expect((screen.getByLabelText('启用 tools-builtin') as HTMLInputElement).checked).toBe(true)
    expect((screen.getByLabelText('启用 web-search') as HTMLInputElement).checked).toBe(false)
  })

  it('id 用等宽字体', async () => {
    await renderPage()
    expect(screen.getByText('tools-builtin').className).toContain('font-mono')
  })

  it('显示 enabled_count 与 epoch', async () => {
    await renderPage()
    expect(screen.getByText('3 个插件 · 2 个启用中')).toBeTruthy()
    expect(screen.getByText('epoch 7')).toBeTruthy()
  })

  it('后端 note 原样显示', async () => {
    // 自己翻译一份迟早和后端漂移成两种说法。
    await renderPage()
    expect(screen.getByText(LIST_NOTE)).toBeTruthy()
  })

  it('状态标签跟着 enabled 走', async () => {
    await renderPage()
    expect(within(rowOf('tools-builtin')).getByText('启用中')).toBeTruthy()
    expect(within(rowOf('web-search')).getByText('已停用')).toBeTruthy()
  })

  it('空表给一句说明而不是空白', async () => {
    listSpy.mockResolvedValue(listOf({}, []))
    await renderPage()
    expect(screen.getByText(/开关表是空的/)).toBeTruthy()
  })

  it('后端没起时显示离线文案', async () => {
    listSpy.mockRejectedValue(new OfflineError())
    render(<PluginsPage />)
    await waitFor(() => expect(screen.getByText(/后端未连接/)).toBeTruthy())
  })

  it('读失败时保留上一份列表（不清成空白）', async () => {
    listSpy.mockResolvedValueOnce(listOf())
    render(<PluginsPage />)
    await waitFor(() => expect(screen.getByText('tools-builtin')).toBeTruthy())

    listSpy.mockRejectedValue(new HttpError(500, '/v1/plugins', '内部错误'))
    fireEvent.click(screen.getByLabelText('刷新插件列表'))

    await waitFor(() => expect(screen.getByText('HTTP 500 内部错误')).toBeTruthy())
    // 旧数据还在 —— 闪成空白比「旧数据 + 一条错误」更难用
    expect(screen.getByText('tools-builtin')).toBeTruthy()
  })
})

// ---------------------------------------------------------------------------
// 开关（PATCH 增量）
// ---------------------------------------------------------------------------

describe('PluginsPage — 开关', () => {
  it('关掉一个插件只发变化的那一个', async () => {
    // # 这条守的是 PATCH 的增量语义
    //
    // 发全量等于把「我读到的旧值」写回去 —— 中间有竞态窗口。
    await renderPage()
    fireEvent.click(screen.getByLabelText('启用 tools-builtin'))

    await waitFor(() => expect(patchSpy).toHaveBeenCalledTimes(1))
    const changes = patchSpy.mock.calls[0]![0]
    expect(Object.keys(changes)).toEqual(['tools-builtin'])
    expect(changes['tools-builtin']).toBe(false)
    // 另外两个压根不该出现在请求里
    expect(changes).not.toHaveProperty('recall-vector')
    expect(changes).not.toHaveProperty('web-search')
  })

  it('打开一个已停用的插件发 true', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('启用 web-search'))

    await waitFor(() => expect(patchSpy).toHaveBeenCalledTimes(1))
    expect(patchSpy.mock.calls[0]![0]).toEqual({ 'web-search': true })
  })

  it('改完刷新列表（epoch / enabled_count 跟着后端真值走）', async () => {
    listSpy.mockResolvedValueOnce(listOf())
    await renderPage()

    listSpy.mockResolvedValue(listOf({ epoch: 8, enabled_count: 1 }))
    fireEvent.click(screen.getByLabelText('启用 tools-builtin'))

    await waitFor(() => expect(listSpy.mock.calls.length).toBeGreaterThan(1))
    await waitFor(() => expect(screen.getByText('epoch 8')).toBeTruthy())
    expect(screen.getByText('3 个插件 · 1 个启用中')).toBeTruthy()
  })

  it('PATCH 成功后原样显示后端那句 note', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('启用 tools-builtin'))
    await waitFor(() => expect(screen.getByText(PATCH_NOTE)).toBeTruthy())
  })

  it('PATCH 失败时显示原因，且不发第二条请求', async () => {
    patchSpy.mockRejectedValue(
      new HttpError(401, '/v1/plugins', 'unauthorized'),
    )
    await renderPage()
    fireEvent.click(screen.getByLabelText('启用 tools-builtin'))

    await waitFor(() => expect(screen.getByText('HTTP 401 unauthorized')).toBeTruthy())
    expect(patchSpy).toHaveBeenCalledTimes(1)
  })

  it('绝不发空 changes（后端对空 changes 回 400）', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('启用 tools-builtin'))
    await waitFor(() => expect(patchSpy).toHaveBeenCalledTimes(1))
    for (const call of patchSpy.mock.calls) {
      expect(Object.keys(call[0]).length).toBeGreaterThan(0)
    }
  })
})

// ---------------------------------------------------------------------------
// 卸载：正常路径
// ---------------------------------------------------------------------------

describe('PluginsPage — 卸载', () => {
  it('卸载要二次确认', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('卸载 recall-vector'))

    // 第一次只出确认，不卸
    expect(uninstallSpy).not.toHaveBeenCalled()
    expect(screen.getByLabelText('确认卸载 recall-vector')).toBeTruthy()

    fireEvent.click(screen.getByLabelText('确认卸载 recall-vector'))
    await waitFor(() => expect(uninstallSpy).toHaveBeenCalledWith('recall-vector'))
  })

  it('点「算了」取消卸载', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('卸载 recall-vector'))
    fireEvent.click(screen.getByLabelText('取消卸载 recall-vector'))

    expect(uninstallSpy).not.toHaveBeenCalled()
    expect(screen.queryByLabelText('确认卸载 recall-vector')).toBeNull()
  })

  it('卸掉后刷新列表与占用表，并原样显示后端 note', async () => {
    await renderPage()
    const activeCallsBefore = activeSpy.mock.calls.length

    listSpy.mockResolvedValue(
      listOf({}, [
        { id: 'tools-builtin', enabled: true },
        { id: 'web-search', enabled: false },
      ]),
    )
    fireEvent.click(screen.getByLabelText('卸载 recall-vector'))
    fireEvent.click(screen.getByLabelText('确认卸载 recall-vector'))

    await waitFor(() => expect(screen.queryByText('recall-vector')).toBeNull())
    expect(screen.getByText(UNINSTALL_NOTE)).toBeTruthy()
    // 占用表也要跟着真值走
    await waitFor(() => expect(activeSpy.mock.calls.length).toBeGreaterThan(activeCallsBefore))
  })

  it('removed:false 不是错误，如实说明', async () => {
    uninstallSpy.mockResolvedValue({ ...UNINSTALL_OK, removed: false })
    await renderPage()
    fireEvent.click(screen.getByLabelText('卸载 recall-vector'))
    fireEvent.click(screen.getByLabelText('确认卸载 recall-vector'))

    await waitFor(() => expect(uninstallSpy).toHaveBeenCalled())
    // 不该出现错误条。错误条的形状是 `HTTP <状态码> <文案>`，锚定行首 ——
    // 页脚那句说明里也含「HTTP 409」，不锚定会误抓它。
    expect(screen.queryByText(/^HTTP 4\d\d /)).toBeNull()
    expect(screen.queryByText(/^HTTP 5\d\d /)).toBeNull()
  })

  it('普通失败（如 404）显示成错误，不显示成「有任务在用」', async () => {
    // 把 404 说成「有任务在用」，用户会去停任务，而真正的问题是插件不存在。
    uninstallSpy.mockRejectedValue(new HttpError(404, '/v1/plugins/x', '没有这个插件：x'))
    await renderPage()
    fireEvent.click(screen.getByLabelText('卸载 recall-vector'))
    fireEvent.click(screen.getByLabelText('确认卸载 recall-vector'))

    await waitFor(() => expect(screen.getByText('HTTP 404 没有这个插件：x')).toBeTruthy())
    expect(screen.queryByText(/卸载被拒/)).toBeNull()
    expect(screen.queryByText(IN_USE_HINT)).toBeNull()
  })
})

// ---------------------------------------------------------------------------
// 卸载被拒（409）—— 本模块最重要的路径
// ---------------------------------------------------------------------------

describe('PluginsPage — 卸载被拒（409）', () => {
  /** 走到「点了确认卸载、拿到 409」这一步。 */
  async function renderBlocked() {
    uninstallSpy.mockRejectedValue(inUseError())
    await renderPage()
    fireEvent.click(screen.getByLabelText('卸载 recall-vector'))
    fireEvent.click(screen.getByLabelText('确认卸载 recall-vector'))
    await waitFor(() => expect(screen.getByText(/卸载被拒/)).toBeTruthy())
  }

  it('明确说「卸载被拒」而不是一句「卸载失败」', async () => {
    await renderBlocked()
    expect(screen.getByText('卸载被拒（HTTP 409）：有运行中的任务在用 recall-vector')).toBeTruthy()
    expect(screen.queryByText(/^卸载失败$/)).toBeNull()
  })

  it('列出是哪些任务在用 —— 这是用户「该停哪个任务」的唯一依据', async () => {
    await renderBlocked()
    const row = rowOf('recall-vector')
    expect(within(row).getByText('turn-a')).toBeTruthy()
    expect(within(row).getByText('turn-b')).toBeTruthy()
    expect(within(row).getByText(/正在用它的任务（2 个）/)).toBeTruthy()
  })

  it('原样显示后端的 error 与 hint（不自己翻译）', async () => {
    await renderBlocked()
    const row = rowOf('recall-vector')
    expect(within(row).getByText(IN_USE_ERROR)).toBeTruthy()
    expect(within(row).getByText(IN_USE_HINT)).toBeTruthy()
  })

  it('给出「任务停了，重试卸载」的操作路径', async () => {
    await renderBlocked()
    const retry = screen.getByLabelText('重试卸载 recall-vector')
    expect(retry).toBeTruthy()

    // 真点一次：任务停了之后要能直接再卸
    uninstallSpy.mockResolvedValue(UNINSTALL_OK)
    fireEvent.click(retry)
    await waitFor(() => expect(uninstallSpy).toHaveBeenCalledTimes(2))
  })

  it('给出「刷新占用情况」的操作路径', async () => {
    await renderBlocked()
    const before = activeSpy.mock.calls.length
    fireEvent.click(screen.getByLabelText('重新查看 recall-vector 的占用'))
    await waitFor(() => expect(activeSpy.mock.calls.length).toBeGreaterThan(before))
  })

  it('409 不走普通错误条', async () => {
    await renderBlocked()
    // 普通错误条的形状是 `HTTP <状态码> <文案>`；409 已经有专属面板了，
    // 再弹一条错误条等于让用户以为「既在用、又出错了」。
    expect(screen.queryByText(/^HTTP 409/)).toBeNull()
    expect(screen.queryByText(/^HTTP 4\d\d /)).toBeNull()
  })

  it('409 之后自动重拉占用表（用户能直接看到谁在用）', async () => {
    uninstallSpy.mockRejectedValue(inUseError())
    await renderPage()
    const before = activeSpy.mock.calls.length
    fireEvent.click(screen.getByLabelText('卸载 recall-vector'))
    fireEvent.click(screen.getByLabelText('确认卸载 recall-vector'))

    await waitFor(() => expect(screen.getByText(/卸载被拒/)).toBeTruthy())
    await waitFor(() => expect(activeSpy.mock.calls.length).toBeGreaterThan(before))
  })

  it('确认框收起来，插件行还在（卸载被拒 ≠ 插件没了）', async () => {
    await renderBlocked()
    expect(screen.queryByLabelText('确认卸载 recall-vector')).toBeNull()
    expect(screen.getByText('recall-vector')).toBeTruthy()
  })

  it('点「知道了」收起提示', async () => {
    await renderBlocked()
    fireEvent.click(screen.getByLabelText('收起 recall-vector 的卸载提示'))
    await waitFor(() => expect(screen.queryByText(/卸载被拒/)).toBeNull())
    expect(screen.getByText('recall-vector')).toBeTruthy()
  })

  it('两个插件都被拒时各自保留自己的现场', async () => {
    uninstallSpy.mockImplementation(async (id: string) => {
      throw inUseError(id, id === 'recall-vector' ? ['turn-a'] : ['turn-c'])
    })
    await renderPage()

    fireEvent.click(screen.getByLabelText('卸载 recall-vector'))
    fireEvent.click(screen.getByLabelText('确认卸载 recall-vector'))
    await waitFor(() => expect(screen.getByText(/有运行中的任务在用 recall-vector/)).toBeTruthy())

    fireEvent.click(screen.getByLabelText('卸载 tools-builtin'))
    fireEvent.click(screen.getByLabelText('确认卸载 tools-builtin'))
    await waitFor(() => expect(screen.getByText(/有运行中的任务在用 tools-builtin/)).toBeTruthy())

    expect(within(rowOf('recall-vector')).getByText('turn-a')).toBeTruthy()
    expect(within(rowOf('tools-builtin')).getByText('turn-c')).toBeTruthy()
  })

  it('后端没列 users 时给一句「刷新看看」而不是空白', async () => {
    uninstallSpy.mockRejectedValue(inUseError('recall-vector', []))
    await renderPage()
    fireEvent.click(screen.getByLabelText('卸载 recall-vector'))
    fireEvent.click(screen.getByLabelText('确认卸载 recall-vector'))

    await waitFor(() => expect(screen.getByText(/卸载被拒/)).toBeTruthy())
    expect(screen.getByText(/后端这次没列出任务 id/)).toBeTruthy()
  })
})

// ---------------------------------------------------------------------------
// 占用表（GET /v1/plugins/active）
// ---------------------------------------------------------------------------

describe('PluginsPage — 占用表', () => {
  it('按任务归并渲染 turn → plugins', async () => {
    activeSpy.mockResolvedValue(
      activeOf([
        { turn: 'turn-a', plugin: 'tools-builtin' },
        { turn: 'turn-a', plugin: 'recall-vector' },
        { turn: 'turn-b', plugin: 'recall-vector' },
      ]),
    )
    await renderPage()

    const p = within(activePanel())
    await waitFor(() => expect(p.getByText('turn-a')).toBeTruthy())
    expect(p.getByText('turn-b')).toBeTruthy()
    expect(p.getByText(/2 个任务在跑，共 3 条占用记录/)).toBeTruthy()
  })

  it('没有任务在跑时明说「任何插件都可以直接卸载」', async () => {
    await renderPage()
    const p = within(activePanel())
    await waitFor(() =>
      expect(p.getByText(/现在没有任务在跑 —— 任何插件都可以直接卸载/)).toBeTruthy(),
    )
  })

  it('手动刷新按钮会重拉占用表', async () => {
    await renderPage()
    const before = activeSpy.mock.calls.length
    fireEvent.click(screen.getByLabelText('刷新占用情况'))
    await waitFor(() => expect(activeSpy.mock.calls.length).toBe(before + 1))
  })

  it('占用表失败时显示错误，不清成「没有任务在跑」', async () => {
    activeSpy.mockRejectedValue(new HttpError(500, '/v1/plugins/active', '内部错误'))
    await renderPage()
    const p = within(activePanel())
    await waitFor(() => expect(p.getByText('HTTP 500 内部错误')).toBeTruthy())
    expect(p.queryByText(/现在没有任务在跑/)).toBeNull()
  })

  it('被 409 拒过的插件在占用表里标红', async () => {
    uninstallSpy.mockRejectedValue(inUseError())
    activeSpy.mockResolvedValue(activeOf([{ turn: 'turn-a', plugin: 'recall-vector' }]))
    await renderPage()

    fireEvent.click(screen.getByLabelText('卸载 recall-vector'))
    fireEvent.click(screen.getByLabelText('确认卸载 recall-vector'))
    await waitFor(() => expect(screen.getByText(/卸载被拒/)).toBeTruthy())

    const chip = within(activePanel()).getAllByText('recall-vector').pop() as HTMLElement
    expect(chip.className).toContain('text-err')
  })

  it('插件行上标出「N 个任务在用」', async () => {
    activeSpy.mockResolvedValue(
      activeOf([
        { turn: 'turn-a', plugin: 'recall-vector' },
        { turn: 'turn-b', plugin: 'recall-vector' },
      ]),
    )
    await renderPage()
    await waitFor(() => expect(within(rowOf('recall-vector')).getByText('2 个任务在用')).toBeTruthy())
    // 没人在用的插件不该有这个标
    expect(within(rowOf('web-search')).queryByText(/个任务在用/)).toBeNull()
  })

  it('快照比列表旧（epoch 前进过）时提醒重新刷新', async () => {
    // 先在 epoch 7 上取一份占用快照，再把列表刷到 epoch 8 ——
    // 这份快照就不能再当「现在谁在用」用。
    await renderPage()
    fireEvent.click(screen.getByLabelText('刷新占用情况'))
    await waitFor(() => expect(activeSpy).toHaveBeenCalledTimes(2))

    listSpy.mockResolvedValue(listOf({ epoch: 8 }))
    fireEvent.click(screen.getByLabelText('启用 tools-builtin'))
    await waitFor(() => expect(screen.getByText('epoch 8')).toBeTruthy())

    const p = within(activePanel())
    await waitFor(() => expect(p.getByText(/这份占用快照是 epoch 7 时取的/)).toBeTruthy())
  })

  it('刷新一次占用后提醒消失', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('刷新占用情况'))
    await waitFor(() => expect(activeSpy).toHaveBeenCalledTimes(2))

    listSpy.mockResolvedValue(listOf({ epoch: 8 }))
    fireEvent.click(screen.getByLabelText('启用 tools-builtin'))
    await waitFor(() => expect(screen.getByText('epoch 8')).toBeTruthy())
    await waitFor(() => expect(screen.getByText(/这份占用快照是 epoch 7 时取的/)).toBeTruthy())

    fireEvent.click(screen.getByLabelText('刷新占用情况'))
    await waitFor(() => expect(screen.queryByText(/这份占用快照是 epoch 7 时取的/)).toBeNull())
  })
})

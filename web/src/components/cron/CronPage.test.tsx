// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest'

import * as client from '../../api/client'
import { HttpError, OfflineError } from '../../api/client'
import type { CronJob, CronList, CronRunResult } from '../../api/types'
import { CronPage, SCHEDULE_HINTS, statusStyle } from './CronPage'

/**
 * `CronPage` 的渲染与交互。
 *
 * # 为什么这些断言值得写
 *
 * 这个页面渲染错的方式**全都很安静**：不抛异常，只是「该显示的东西没显示」。
 * 而漏掉的每一样都恰好是用户最需要的那一条：
 *
 * 1. **`disabled_reason` 不显示** → 「这个任务为什么不跑了」没有答案。
 * 2. **`consecutive_failures` 不显示** → 任务已经失败 4 次（差一次就被禁用）
 *    而用户毫不知情。
 * 3. **503 显示成「加载失败」** → 用户以为功能坏了，去查一个不存在的问题。
 * 4. **手动执行的结果不显示** → 用户点了「立刻跑一次」，界面毫无反应。
 *
 * # 为什么要手动 `cleanup`
 *
 * `@testing-library/react` 的自动清理挂在 vitest 的 `afterEach` 上，
 * 而那个挂载需要 `globals: true`。本项目没开（`describe` / `it` 都是
 * 显式 import 的），所以自动清理不生效 —— 不加这一行的话，每次 `render`
 * 都堆在同一个 `document.body` 上，后一个用例会看到前一个的残留节点，
 * 断言「不存在」全部假失败。
 */
afterEach(cleanup)

/** 造一条任务。 */
function job(over: Partial<CronJob> = {}): CronJob {
  return {
    id: 'cron-1',
    name: '早报',
    schedule: 'daily:09:00',
    description: '每天 09:00',
    prompt: '汇总昨天的群聊',
    session_id: null,
    enabled: true,
    last_run_ms: null,
    last_run_at: null,
    last_status: null,
    last_result: null,
    next_run_ms: 1_700_000_000_000,
    next_run_at: '12-12 09:00 +08:00',
    consecutive_failures: 0,
    disabled_reason: null,
    ...over,
  }
}

function list(jobs: CronJob[]): CronList {
  return { ok: true, count: jobs.length, stored_at: 'A:/DSH/nexus/jarvis-data/cron.json', jobs }
}

let listSpy: MockInstance<typeof client.getCronJobs>
let createSpy: MockInstance<typeof client.createCronJob>
let patchSpy: MockInstance<typeof client.patchCronJob>
let deleteSpy: MockInstance<typeof client.deleteCronJob>
let runSpy: MockInstance<typeof client.runCronJob>

beforeEach(() => {
  listSpy = vi.spyOn(client, 'getCronJobs')
  createSpy = vi.spyOn(client, 'createCronJob')
  patchSpy = vi.spyOn(client, 'patchCronJob')
  deleteSpy = vi.spyOn(client, 'deleteCronJob')
  runSpy = vi.spyOn(client, 'runCronJob')

  listSpy.mockResolvedValue(list([job()]))
  createSpy.mockResolvedValue({ ok: true, job: job() })
  patchSpy.mockResolvedValue({ ok: true, job: job() })
  deleteSpy.mockResolvedValue({ ok: true, deleted: job() })
  runSpy.mockResolvedValue({
    ok: true,
    job_id: 'cron-1',
    status: 'ok',
    result: '已汇总 3 个群',
    elapsed_ms: 1234,
  })
})

afterEach(() => {
  vi.restoreAllMocks()
})

/** 挂载页面并等首轮列表落地。 */
async function renderPage() {
  const r = render(<CronPage />)
  await waitFor(() => expect(listSpy).toHaveBeenCalled())
  await waitFor(() => expect(screen.queryByText('读取任务…')).toBeNull())
  return r
}

/** 表单里按 aria-label 取输入框。 */
function field(label: string): HTMLElement {
  return screen.getByLabelText(label)
}

describe('CronPage — 列表渲染', () => {
  it('显示名字、人话描述、规范化表达式与下次执行时间', async () => {
    await renderPage()

    expect(screen.getByText('早报')).toBeTruthy()
    // `description` 是人话，`schedule` 是表达式 —— 两个都要在
    expect(screen.getByText('每天 09:00')).toBeTruthy()
    expect(screen.getByText('daily:09:00')).toBeTruthy()
    expect(screen.getByText('12-12 09:00 +08:00')).toBeTruthy()
  })

  it('显示任务数与启用数', async () => {
    listSpy.mockResolvedValue(
      list([job({ id: 'a', name: 'A' }), job({ id: 'b', name: 'B', enabled: false })]),
    )
    await renderPage()
    expect(screen.getByText('2 个任务 · 1 个启用中')).toBeTruthy()
  })

  it('显示 prompt 与会话口径', async () => {
    await renderPage()
    expect(screen.getByText('汇总昨天的群聊')).toBeTruthy()
    // session_id 为 null = 任务独立会话，界面要说清楚是哪个
    expect(screen.getByText(/cron:cron-1/)).toBeTruthy()
  })

  it('指定了 session_id 时显示它', async () => {
    listSpy.mockResolvedValue(list([job({ session_id: 'web-s-1' })]))
    await renderPage()
    expect(screen.getByText(/web-s-1/)).toBeTruthy()
  })

  it('启用/停用状态标签跟着 enabled 走', async () => {
    listSpy.mockResolvedValue(list([job({ enabled: false })]))
    await renderPage()
    expect(screen.getByText('已停用')).toBeTruthy()
  })

  it('从没跑过时如实写「从没跑过」而不是留白', async () => {
    await renderPage()
    expect(screen.getByText('从没跑过')).toBeTruthy()
    expect(screen.getByText('还没有执行记录')).toBeTruthy()
  })

  it('上次结果按 last_status 着色并显示 last_result', async () => {
    listSpy.mockResolvedValue(
      list([job({ last_status: 'failed', last_result: '执行失败：boom', last_run_at: '12-11 09:00 +08:00' })]),
    )
    await renderPage()
    expect(screen.getByText('失败')).toBeTruthy()
    expect(screen.getByText('执行失败：boom')).toBeTruthy()
    expect(screen.getByText('12-11 09:00 +08:00')).toBeTruthy()
  })

  it('skipped 显示成「跳过」而不是失败', async () => {
    listSpy.mockResolvedValue(
      list([job({ last_status: 'skipped', last_result: '上一次还没跑完，本轮跳过' })]),
    )
    await renderPage()
    expect(screen.getByText('跳过')).toBeTruthy()
    expect(screen.queryByText('失败')).toBeNull()
  })

  it('空列表给「还没有定时任务」而不是空白', async () => {
    listSpy.mockResolvedValue(list([]))
    await renderPage()
    expect(screen.getByText('还没有定时任务')).toBeTruthy()
  })
})

describe('CronPage — disabled_reason 与失败警示', () => {
  it('disabled_reason 非空时显眼显示，并说明它是自动禁用', async () => {
    listSpy.mockResolvedValue(
      list([
        job({
          enabled: false,
          consecutive_failures: 5,
          disabled_reason: '连续 5 次失败，已自动禁用。最后一次错误：执行超时（180 秒）',
        }),
      ]),
    )
    await renderPage()

    expect(screen.getByText('已被自动禁用')).toBeTruthy()
    expect(
      screen.getByText('连续 5 次失败，已自动禁用。最后一次错误：执行超时（180 秒）'),
    ).toBeTruthy()
    // 告诉用户怎么救回来
    expect(screen.getByText(/清掉失败计数与这条原因/)).toBeTruthy()
  })

  it('没有 disabled_reason 时不渲染那块', async () => {
    await renderPage()
    expect(screen.queryByText('已被自动禁用')).toBeNull()
  })

  it('consecutive_failures > 0 时给出警示', async () => {
    listSpy.mockResolvedValue(list([job({ consecutive_failures: 3 })]))
    await renderPage()
    expect(screen.getByText(/连续失败 3 次/)).toBeTruthy()
    expect(screen.getByText(/达到阈值后会被自动禁用/)).toBeTruthy()
  })

  it('consecutive_failures 为 0 时不警示', async () => {
    await renderPage()
    // 页脚那句说明里也含「连续失败」，所以断言要带次数 —— 警示条永远是
    // 「连续失败 N 次」这种形状。
    expect(screen.queryByText(/连续失败 \d+ 次/)).toBeNull()
  })

  it('已停用的失败任务不再说「达到阈值后会被自动禁用」', async () => {
    // 已经停了，再提示「会被禁用」是废话。
    listSpy.mockResolvedValue(list([job({ enabled: false, consecutive_failures: 2 })]))
    await renderPage()
    expect(screen.getByText('连续失败 2 次')).toBeTruthy()
    expect(screen.queryByText(/达到阈值后会被自动禁用/)).toBeNull()
  })
})

describe('CronPage — 调度器未启用（503）', () => {
  it('503 给出明确空状态，不显示成加载失败', async () => {
    listSpy.mockRejectedValue(new HttpError(503, '/v1/cron', '定时任务未启用（[cron] enabled = false，或调度器未启动）'))
    await renderPage()

    expect(screen.getByText('定时任务未启用（HTTP 503）')).toBeTruthy()
    // 关键：明确说「这不是加载失败」
    expect(screen.getByText(/这不是加载失败/)).toBeTruthy()
    // 给出怎么打开
    expect(screen.getByText(/enabled = true/)).toBeTruthy()
    // 后端原话也留着
    expect(screen.getByText(/\[cron\] enabled = false/)).toBeTruthy()
    // 不能有任务行
    expect(screen.queryByText('早报')).toBeNull()
  })

  it('503 时「新建任务」按钮不可点', async () => {
    listSpy.mockRejectedValue(new HttpError(503, '/v1/cron', '未启用'))
    await renderPage()
    expect((screen.getByText('新建任务').closest('button') as HTMLButtonElement).disabled).toBe(true)
  })

  it('503 时不显示错误条', async () => {
    listSpy.mockRejectedValue(new HttpError(503, '/v1/cron', '未启用'))
    const { container } = await renderPage()
    expect(container.querySelectorAll('.text-err').length).toBe(0)
  })

  it('400 才显示成错误', async () => {
    listSpy.mockRejectedValue(new HttpError(400, '/v1/cron', '参数不合法'))
    await renderPage()
    expect(screen.getByText('400 参数不合法')).toBeTruthy()
    expect(screen.queryByText(/这不是加载失败/)).toBeNull()
  })

  it('后端没起时显示离线文案', async () => {
    listSpy.mockRejectedValue(new OfflineError())
    await renderPage()
    expect(screen.getByText(/后端未连接/)).toBeTruthy()
  })

  it('读失败时保留上一份列表（不清成空白）', async () => {
    listSpy.mockResolvedValueOnce(list([job()]))
    const r = render(<CronPage />)
    await waitFor(() => expect(screen.getByText('早报')).toBeTruthy())

    listSpy.mockRejectedValue(new HttpError(500, '/v1/cron', '内部错误'))
    fireEvent.click(screen.getByLabelText('刷新任务列表'))
    await waitFor(() => expect(screen.getByText('500 内部错误')).toBeTruthy())

    // 任务还在
    expect(screen.getByText('早报')).toBeTruthy()
    r.unmount()
  })
})

describe('CronPage — 新建表单', () => {
  it('点「新建任务」打开表单，四种写法都列出来', async () => {
    await renderPage()
    fireEvent.click(screen.getByText('新建任务'))

    expect(screen.getByText('新建任务', { selector: 'h2' })).toBeTruthy()
    expect(screen.getByText('支持的四种写法')).toBeTruthy()
    for (const h of SCHEDULE_HINTS) {
      expect(screen.getByText(h.expr)).toBeTruthy()
    }
  })

  it('明确说不支持标准五段式 cron', async () => {
    await renderPage()
    fireEvent.click(screen.getByText('新建任务'))
    expect(screen.getByText('0 9 * * 1-5')).toBeTruthy()
  })

  it('必填项为空时创建按钮不可点', async () => {
    await renderPage()
    fireEvent.click(screen.getByText('新建任务'))

    const submit = screen.getByText('创建').closest('button') as HTMLButtonElement
    expect(submit.disabled).toBe(true)

    fireEvent.change(field('任务名'), { target: { value: '晚报' } })
    expect(submit.disabled).toBe(true)

    fireEvent.change(field('时间表达式'), { target: { value: 'daily:21:00' } })
    expect(submit.disabled).toBe(true)

    fireEvent.change(field('任务内容'), { target: { value: '汇总今天的群聊' } })
    expect(submit.disabled).toBe(false)
  })

  it('提交时把四个字段发给 createCronJob', async () => {
    await renderPage()
    fireEvent.click(screen.getByText('新建任务'))
    fireEvent.change(field('任务名'), { target: { value: '晚报' } })
    fireEvent.change(field('时间表达式'), { target: { value: 'daily:21:00' } })
    fireEvent.change(field('任务内容'), { target: { value: '汇总今天的群聊' } })
    fireEvent.click(screen.getByText('创建'))

    await waitFor(() => expect(createSpy).toHaveBeenCalledTimes(1))
    expect(createSpy.mock.calls[0]![0]).toEqual({
      name: '晚报',
      schedule: 'daily:21:00',
      prompt: '汇总今天的群聊',
      enabled: true,
    })
  })

  it('取消勾选启用时把 enabled: false 发出去', async () => {
    await renderPage()
    fireEvent.click(screen.getByText('新建任务'))
    fireEvent.change(field('任务名'), { target: { value: '晚报' } })
    fireEvent.change(field('时间表达式'), { target: { value: 'daily:21:00' } })
    fireEvent.change(field('任务内容'), { target: { value: 'x' } })
    fireEvent.click(field('启用这个任务'))
    fireEvent.click(screen.getByText('创建'))

    await waitFor(() => expect(createSpy).toHaveBeenCalledTimes(1))
    expect(createSpy.mock.calls[0]![0]!.enabled).toBe(false)
  })

  it('后端报错原样显示（后端已列出支持的写法）', async () => {
    const msg =
      '定时表达式无效：前缀 "cron" 不认识。支持四种写法：`every:30m`（固定间隔，s/m/h/d）、`daily:09:00`（每天）…'
    createSpy.mockRejectedValue(new HttpError(400, '/v1/cron', msg))

    await renderPage()
    fireEvent.click(screen.getByText('新建任务'))
    fireEvent.change(field('任务名'), { target: { value: 'a' } })
    fireEvent.change(field('时间表达式'), { target: { value: '0 9 * * 1-5' } })
    fireEvent.change(field('任务内容'), { target: { value: 'p' } })
    fireEvent.click(screen.getByText('创建'))

    await waitFor(() => expect(screen.getByText(`400 ${msg}`)).toBeTruthy())
    // 表单不能因为失败而消失 —— 用户要改
    expect(field('时间表达式')).toBeTruthy()
  })

  it('成功后关掉表单并重新拉列表', async () => {
    await renderPage()
    const before = listSpy.mock.calls.length
    fireEvent.click(screen.getByText('新建任务'))
    fireEvent.change(field('任务名'), { target: { value: '晚报' } })
    fireEvent.change(field('时间表达式'), { target: { value: 'daily:21:00' } })
    fireEvent.change(field('任务内容'), { target: { value: 'x' } })
    fireEvent.click(screen.getByText('创建'))

    await waitFor(() => expect(screen.queryByLabelText('任务名')).toBeNull())
    expect(listSpy.mock.calls.length).toBeGreaterThan(before)
  })

  it('取消关掉表单且不发请求', async () => {
    await renderPage()
    fireEvent.click(screen.getByText('新建任务'))
    // 表单里有两个「取消」（标题栏与底部按钮），两个都得能关掉。
    fireEvent.click(screen.getByLabelText('取消编辑'))
    expect(screen.queryByLabelText('任务名')).toBeNull()
    expect(createSpy).not.toHaveBeenCalled()
  })

  it('底部「取消」也能关掉表单', async () => {
    await renderPage()
    fireEvent.click(screen.getByText('新建任务'))
    fireEvent.click(screen.getByLabelText('放弃并关闭表单'))
    expect(screen.queryByLabelText('任务名')).toBeNull()
    expect(createSpy).not.toHaveBeenCalled()
  })
})

describe('CronPage — 编辑表单', () => {
  it('预填现有值', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('编辑 早报'))

    expect((field('任务名') as HTMLInputElement).value).toBe('早报')
    expect((field('时间表达式') as HTMLInputElement).value).toBe('daily:09:00')
    expect((field('任务内容') as HTMLTextAreaElement).value).toBe('汇总昨天的群聊')
  })

  it('只发改动过的字段', async () => {
    // # PATCH 的语义是「缺省 = 不动」
    //
    // 把没改的字段也发过去等于把旧值写回去 —— 万一中间有人改了别的，
    // 两边会互相覆盖。
    await renderPage()
    fireEvent.click(screen.getByLabelText('编辑 早报'))
    fireEvent.change(field('任务名'), { target: { value: '早报 v2' } })
    fireEvent.click(screen.getByText('保存'))

    await waitFor(() => expect(patchSpy).toHaveBeenCalledTimes(1))
    expect(patchSpy.mock.calls[0]![0]).toBe('cron-1')
    expect(patchSpy.mock.calls[0]![1]).toEqual({ name: '早报 v2' })
  })

  it('什么都没改就关掉，不发请求', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('编辑 早报'))
    fireEvent.click(screen.getByText('保存'))

    await waitFor(() => expect(screen.queryByLabelText('任务名')).toBeNull())
    expect(patchSpy).not.toHaveBeenCalled()
  })

  it('改了时间就带上 schedule', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('编辑 早报'))
    fireEvent.change(field('时间表达式'), { target: { value: 'every:2h' } })
    fireEvent.click(screen.getByText('保存'))

    await waitFor(() => expect(patchSpy).toHaveBeenCalledTimes(1))
    expect(patchSpy.mock.calls[0]![1]).toEqual({ schedule: 'every:2h' })
  })

  it('编辑时改启用状态带上 enabled', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('编辑 早报'))
    fireEvent.click(field('启用这个任务'))
    fireEvent.click(screen.getByText('保存'))

    await waitFor(() => expect(patchSpy).toHaveBeenCalledTimes(1))
    expect(patchSpy.mock.calls[0]![1]).toEqual({ enabled: false })
  })
})

describe('CronPage — 启用 / 停用', () => {
  it('点「停用」发 PATCH enabled:false', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('停用 早报'))

    await waitFor(() => expect(patchSpy).toHaveBeenCalledTimes(1))
    expect(patchSpy.mock.calls[0]![0]).toBe('cron-1')
    expect(patchSpy.mock.calls[0]![1]).toEqual({ enabled: false })
  })

  it('停用的任务点「启用」发 PATCH enabled:true', async () => {
    listSpy.mockResolvedValue(list([job({ enabled: false })]))
    await renderPage()
    fireEvent.click(screen.getByLabelText('启用 早报'))

    await waitFor(() => expect(patchSpy).toHaveBeenCalledTimes(1))
    expect(patchSpy.mock.calls[0]![1]).toEqual({ enabled: true })
  })

  it('失败时把错误显示出来', async () => {
    patchSpy.mockRejectedValue(new HttpError(400, '/v1/cron/cron-1', '任务名不能为空'))
    await renderPage()
    fireEvent.click(screen.getByLabelText('停用 早报'))

    await waitFor(() => expect(screen.getByText('400 任务名不能为空')).toBeTruthy())
  })
})

describe('CronPage — 删除', () => {
  it('删除要二次确认', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('删除 早报'))

    // 第一次只出确认，不删
    expect(deleteSpy).not.toHaveBeenCalled()
    expect(screen.getByLabelText('确认删除 早报')).toBeTruthy()

    fireEvent.click(screen.getByLabelText('确认删除 早报'))
    await waitFor(() => expect(deleteSpy).toHaveBeenCalledWith('cron-1'))
  })

  it('点「算了」取消删除', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('删除 早报'))
    fireEvent.click(screen.getByLabelText('取消删除 早报'))

    expect(deleteSpy).not.toHaveBeenCalled()
    expect(screen.queryByLabelText('确认删除 早报')).toBeNull()
  })

  it('删除失败时显示错误', async () => {
    deleteSpy.mockRejectedValue(new HttpError(404, '/v1/cron/cron-1', '没有这个任务：cron-1'))
    await renderPage()
    fireEvent.click(screen.getByLabelText('删除 早报'))
    fireEvent.click(screen.getByLabelText('确认删除 早报'))

    await waitFor(() => expect(screen.getByText('404 没有这个任务：cron-1')).toBeTruthy())
  })
})

describe('CronPage — 立刻跑一次', () => {
  it('点击发 runCronJob 并显示 status / result / elapsed_ms', async () => {
    await renderPage()
    fireEvent.click(screen.getByLabelText('立刻跑一次 早报'))

    await waitFor(() => expect(runSpy).toHaveBeenCalledTimes(1))
    expect(runSpy.mock.calls[0]![0]).toBe('cron-1')

    await waitFor(() => expect(screen.getByText('已汇总 3 个群')).toBeTruthy())
    expect(screen.getByText('手动执行')).toBeTruthy()
    expect(screen.getByText('成功')).toBeTruthy()
    // 1234ms → 1.2s
    expect(screen.getByText('1.2s')).toBeTruthy()
    expect(screen.getByText('job_id: cron-1')).toBeTruthy()
  })

  it('执行中显示进行中并禁掉按钮', async () => {
    let resolveRun: ((r: CronRunResult) => void) | undefined
    runSpy.mockReturnValue(
      new Promise((res) => {
        resolveRun = res
      }),
    )

    await renderPage()
    fireEvent.click(screen.getByLabelText('立刻跑一次 早报'))

    await waitFor(() => expect(screen.getByText(/正在手动执行/)).toBeTruthy())
    expect(
      (screen.getByLabelText('立刻跑一次 早报').closest('button') as HTMLButtonElement).disabled,
    ).toBe(true)

    resolveRun!({ ok: true, job_id: 'cron-1', status: 'ok', result: 'done', elapsed_ms: 10 })
    await waitFor(() => expect(screen.getByText('done')).toBeTruthy())
  })

  it('执行失败（200 + status:failed）显示成「失败」而不是报错', async () => {
    runSpy.mockResolvedValue({
      ok: false,
      job_id: 'cron-1',
      status: 'failed',
      result: '执行失败：boom',
      elapsed_ms: 12,
    })
    await renderPage()
    fireEvent.click(screen.getByLabelText('立刻跑一次 早报'))

    await waitFor(() => expect(screen.getByText('执行失败：boom')).toBeTruthy())
    expect(screen.getByText('失败')).toBeTruthy()
    expect(screen.getByText('12ms')).toBeTruthy()
  })

  it('被跳过显示「跳过」', async () => {
    runSpy.mockResolvedValue({
      ok: false,
      job_id: 'cron-1',
      status: 'skipped',
      result: '上一次还没跑完，本轮跳过',
      elapsed_ms: 0,
    })
    await renderPage()
    fireEvent.click(screen.getByLabelText('立刻跑一次 早报'))

    await waitFor(() => expect(screen.getByText('上一次还没跑完，本轮跳过')).toBeTruthy())
    expect(screen.getByText('跳过')).toBeTruthy()
  })

  it('409（正在跑）显示成错误条而不是结果', async () => {
    runSpy.mockRejectedValue(new HttpError(409, '/v1/cron/cron-1/run', '任务 cron-1 正在运行，等它跑完再试'))
    await renderPage()
    fireEvent.click(screen.getByLabelText('立刻跑一次 早报'))

    await waitFor(() =>
      expect(screen.getByText(/手动执行没跑起来：409 任务 cron-1 正在运行/)).toBeTruthy(),
    )
  })

  it('跑完会重新拉列表（last_* 真值变了）', async () => {
    await renderPage()
    const before = listSpy.mock.calls.length
    fireEvent.click(screen.getByLabelText('立刻跑一次 早报'))
    await waitFor(() => expect(screen.getByText('已汇总 3 个群')).toBeTruthy())
    expect(listSpy.mock.calls.length).toBeGreaterThan(before)
  })

  it('停用的任务也能手动跑（不豁免 enabled）', async () => {
    listSpy.mockResolvedValue(list([job({ enabled: false })]))
    await renderPage()
    fireEvent.click(screen.getByLabelText('立刻跑一次 早报'))
    await waitFor(() => expect(runSpy).toHaveBeenCalledTimes(1))
  })
})

describe('CronPage — 多任务', () => {
  it('每条任务各渲染一行，手动执行结果不串台', async () => {
    listSpy.mockResolvedValue(
      list([
        job({ id: 'a', name: 'A', prompt: 'pa' }),
        job({ id: 'b', name: 'B', prompt: 'pb', schedule: 'every:30m', description: '每 30 分钟' }),
      ]),
    )
    runSpy.mockImplementation(async (id: string) => ({
      ok: true,
      job_id: id,
      status: 'ok',
      result: `跑完了 ${id}`,
      elapsed_ms: 5,
    }))

    await renderPage()
    fireEvent.click(screen.getByLabelText('立刻跑一次 B'))

    await waitFor(() => expect(screen.getByText('跑完了 b')).toBeTruthy())
    expect(screen.queryByText('跑完了 a')).toBeNull()
  })

  it('两条任务各自有独立的操作按钮', async () => {
    listSpy.mockResolvedValue(
      list([job({ id: 'a', name: 'A' }), job({ id: 'b', name: 'B' })]),
    )
    await renderPage()
    expect(screen.getByLabelText('编辑 A')).toBeTruthy()
    expect(screen.getByLabelText('编辑 B')).toBeTruthy()
    expect(screen.getAllByLabelText(/立刻跑一次/)).toHaveLength(2)
  })
})

describe('CronPage — 刷新', () => {
  it('点刷新重新拉一次', async () => {
    await renderPage()
    const before = listSpy.mock.calls.length
    fireEvent.click(screen.getByLabelText('刷新任务列表'))
    await waitFor(() => expect(listSpy.mock.calls.length).toBe(before + 1))
  })
})

describe('SCHEDULE_HINTS', () => {
  it('恰好四种写法，且覆盖 every / daily / weekly / monthly', () => {
    expect(SCHEDULE_HINTS).toHaveLength(4)
    const heads = SCHEDULE_HINTS.map((h) => h.expr.split(':')[0])
    expect(heads).toEqual(['every', 'daily', 'weekly', 'monthly'])
  })

  it('每条都有表达式、标签与说明', () => {
    for (const h of SCHEDULE_HINTS) {
      expect(h.expr.length).toBeGreaterThan(0)
      expect(h.label.length).toBeGreaterThan(0)
      expect(h.note.length).toBeGreaterThan(0)
    }
  })
})

describe('statusStyle', () => {
  it('三种已知状态各有一个标签', () => {
    expect(statusStyle('ok')!.label).toBe('成功')
    expect(statusStyle('failed')!.label).toBe('失败')
    expect(statusStyle('skipped')!.label).toBe('跳过')
  })

  it('不认识的串退回「未知」而不是崩', () => {
    // 后端将来可能加状态；编造一个颜色比「未知」更糟。
    expect(statusStyle('exploded')!.label).toBe('未知')
  })

  it('null / undefined 返回 null（表示「没有执行记录」）', () => {
    expect(statusStyle(null)).toBeNull()
    expect(statusStyle(undefined)).toBeNull()
  })

  it('skipped 不是红色', () => {
    // 跳过不是失败，画成红色会让用户以为任务坏了。
    expect(statusStyle('skipped')!.text).not.toContain('err')
    expect(statusStyle('failed')!.text).toContain('err')
  })
})

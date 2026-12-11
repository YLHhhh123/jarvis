// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest'

import * as client from '../../api/client'
import { HttpError, KbDisabledError, OfflineError } from '../../api/client'
import type {
  KbDocumentDetail,
  KbDocumentList,
  KbDocSummary,
  KbSearchResult,
  KbStats,
  KbUploadResult,
} from '../../api/types'
import {
  displayOrdinal,
  embeddedText,
  formatScore,
  KbDisabledState,
  kbErrorText,
  KbPage,
  uploadSummary,
} from './KbPage'

/**
 * `KbPage` 的渲染与交互。
 *
 * # 为什么这页的测试比别的页更该写
 *
 * 这页有四类**「不报错但功能等于没做」**的失败方式：
 *
 * 1. **503 显示成「加载失败」** —— 用户会去点重试，而真正要做的是改配置 + 重启。
 *    这是全页最该守住的一条。
 * 2. **未嵌入的块没有标注** —— 用户看到「文档在库里、检索却查不到」，
 *    却不知道哪些块没有向量，也就不知道该点「补嵌」。
 * 3. **命中段号显示错** —— 详情是 0 起、检索是 1 起，界面上必须统一。
 * 4. **上传的三种结局说成同一句话** —— 判重、部分嵌入失败、正常入库，
 *    用户的下一步动作完全不同。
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

const DOC_A: KbDocSummary = {
  id: 'doc-a',
  title: '运维手册.md',
  format: 'md',
  sha256: 'a'.repeat(64),
  created_at_ms: 1_700_000_000_000,
  chunk_count: 2,
  bytes: 2048,
}

const DOC_B: KbDocSummary = {
  id: 'doc-b',
  title: '事故记录.txt',
  format: 'txt',
  sha256: 'b'.repeat(64),
  created_at_ms: 1_700_100_000_000,
  chunk_count: 5,
  bytes: 12_288,
}

const STATS: KbStats = {
  documents: 2,
  chunks: 7,
  embedded_chunks: 5,
  bytes: 14_336,
  search_available: true,
  all_embedded: false,
}

function list(docs: KbDocSummary[] = [DOC_A, DOC_B]): KbDocumentList {
  return { documents: docs, count: docs.length }
}

function detailOf(over: Partial<KbDocumentDetail> = {}): KbDocumentDetail {
  return {
    document: DOC_A,
    chunks_preview: [
      { ordinal: 0, preview: '第一段：服务监听 8080。', chars: 12, embedded: true },
      { ordinal: 1, preview: '第二段：日志在 /var/log。', chars: 14, embedded: false },
    ],
    chunks_total: 2,
    chunks_embedded: 1,
    preview_truncated: false,
    ...over,
  }
}

function uploadResult(over: Partial<KbUploadResult> = {}): KbUploadResult {
  return {
    document: DOC_A,
    deduped: false,
    embedded_chunks: 2,
    chunk_count: 2,
    source: 'json',
    ...over,
  }
}

/** 按 endpoint 文案拿到那一块面板（Panel 的 header 里写着它）。 */
function panelOf(endpoint: string): HTMLElement {
  const sec = screen.getByText(endpoint).closest('section')
  if (!sec) throw new Error(`没找到面板：${endpoint}`)
  return sec as HTMLElement
}

// ---------------------------------------------------------------------------
// 纯函数
// ---------------------------------------------------------------------------

describe('displayOrdinal', () => {
  it('库里的 0 起序号 → 界面上的 1 起', () => {
    expect(displayOrdinal(0)).toBe(1)
    expect(displayOrdinal(6)).toBe(7)
  })
})

describe('formatScore', () => {
  it('固定 4 位小数（f32 的精度噪音不该给用户看）', () => {
    expect(formatScore(0.7)).toBe('0.7000')
    expect(formatScore(0.81234)).toBe('0.8123')
  })

  it('NaN / Infinity 显示成破折号而不是 "NaN"', () => {
    expect(formatScore(Number.NaN)).toBe('—')
    expect(formatScore(Number.POSITIVE_INFINITY)).toBe('—')
  })
})

describe('embeddedText', () => {
  it('有分块时给「已嵌入/总数」', () => {
    expect(embeddedText(7, 5)).toBe('5/7 块已嵌入')
  })

  it('没有分块时不说「0/0 块已嵌入」—— 那不是没嵌，是没内容', () => {
    expect(embeddedText(0, 0)).toBe('无分块')
  })
})

describe('kbErrorText', () => {
  it('HttpError 带状态码', () => {
    expect(kbErrorText(new HttpError(400, '/v1/kb/search', '未配置嵌入服务'))).toBe(
      'HTTP 400 未配置嵌入服务',
    )
  })

  it('OfflineError 用它自己的文案', () => {
    expect(kbErrorText(new OfflineError())).toContain('后端未连接')
  })

  it('未知形状不炸', () => {
    expect(kbErrorText('boom')).toBe('boom')
    expect(kbErrorText(undefined)).toBe('undefined')
  })
})

describe('uploadSummary', () => {
  it('正常入库：说清切了几块、嵌了几块', () => {
    const s = uploadSummary(uploadResult())
    expect(s.tone).toBe('ok')
    expect(s.text).toContain('2 块')
    expect(s.detail).toBeUndefined()
  })

  it('判重：明说「没有重新分块」并解释判重按字节算', () => {
    const s = uploadSummary(uploadResult({ deduped: true, embedded_chunks: 0 }))
    expect(s.tone).toBe('warn')
    expect(s.text).toContain('库里已有')
    expect(s.detail).toContain('sha256')
  })

  it('嵌入部分失败：优先显示后端写好的 warning', () => {
    const s = uploadSummary(
      uploadResult({
        embedded_chunks: 1,
        embed_error: '1 块嵌入失败：connection refused',
        warning: '文档已入库，但部分分块的向量生成失败',
      }),
    )
    expect(s.tone).toBe('warn')
    expect(s.text).toContain('只有 1 块')
    expect(s.detail).toBe('文档已入库，但部分分块的向量生成失败')
  })

  it('嵌入失败但后端没给 warning 时，退回 embed_error', () => {
    const s = uploadSummary(uploadResult({ embedded_chunks: 0, embed_error: '超时' }))
    expect(s.detail).toBe('超时')
  })
})

// ---------------------------------------------------------------------------
// 未启用空状态（503）
// ---------------------------------------------------------------------------

describe('KbDisabledState', () => {
  it('标题是「知识库未启用」，不是「加载失败」', () => {
    render(<KbDisabledState message="知识库未启用：请在配置里加 [knowledge] enabled = true 并重启" onRetry={() => {}} />)
    expect(screen.getByText('知识库未启用')).toBeTruthy()
    // 这条是全页最该守的：说成「加载失败」用户会去点重试，而重试一万次也没用。
    expect(screen.queryByText(/加载失败/)).toBeNull()
    expect(screen.queryByText(/请求失败/)).toBeNull()
  })

  it('原样显示后端给的那句话（与配置片段是两处，别混淆）', () => {
    // 后端原话里也含 `[knowledge] enabled = true`，与下面的 <pre> 片段撞车，
    // 所以这里用 getAllByText —— 两处都出现才是对的。
    render(<KbDisabledState message="知识库未启用：请在配置里加 [knowledge] enabled = true 并重启" onRetry={() => {}} />)
    expect(screen.getAllByText(/\[knowledge\] enabled = true/).length).toBeGreaterThan(0)
    expect(screen.getByText('知识库未启用：请在配置里加 [knowledge] enabled = true 并重启')).toBeTruthy()
  })

  it('给出可以直接抄的配置片段', () => {
    const { container } = render(<KbDisabledState message="x" onRetry={() => {}} />)
    expect(container.querySelector('pre')?.textContent).toContain('enabled = true')
  })

  it('重试按钮能触发回调', () => {
    const onRetry = vi.fn()
    render(<KbDisabledState message="x" onRetry={onRetry} />)
    fireEvent.click(screen.getByText('改完了，重新检查'))
    expect(onRetry).toHaveBeenCalledTimes(1)
  })
})

// ---------------------------------------------------------------------------
// 页面：首次加载
// ---------------------------------------------------------------------------

describe('KbPage 首次加载', () => {
  let spyList: MockInstance<typeof client.getKbDocuments>
  let spyStats: MockInstance<typeof client.getKbStats>

  beforeEach(() => {
    spyList = vi.spyOn(client, 'getKbDocuments')
    spyStats = vi.spyOn(client, 'getKbStats')
  })

  it('503 时整页换成「未启用」空状态，且不渲染任何面板', async () => {
    const msg = '知识库未启用：请在配置里加 [knowledge] enabled = true 并重启'
    spyList.mockRejectedValue(new KbDisabledError('/v1/kb/documents', msg))
    spyStats.mockRejectedValue(new KbDisabledError('/v1/kb/stats', msg))

    render(<KbPage />)
    await waitFor(() => expect(screen.getByText('知识库未启用')).toBeTruthy())

    expect(screen.queryByText(/加载失败/)).toBeNull()
    // 面板一个都不该出现 —— 知识库没开时它们全都没有数据可显示
    expect(screen.queryByText('GET /v1/kb/documents')).toBeNull()
    expect(screen.queryByText('POST /v1/kb/search')).toBeNull()
    expect(screen.queryByText('上传')).toBeNull()
  })

  it('后端没起（OfflineError）显示成错误而不是「未启用」', async () => {
    // 两个方向都要对：把「后端没起」说成「知识库未启用」，用户会去改配置，
    // 而真正的问题是服务没启动。
    spyList.mockRejectedValue(new OfflineError())
    spyStats.mockRejectedValue(new OfflineError())

    render(<KbPage />)
    await waitFor(() => expect(screen.getByText(/后端未连接/)).toBeTruthy())
    expect(screen.queryByText('知识库未启用')).toBeNull()
  })

  it('渲染统计：文档数 / 块数 / 已嵌入块数', async () => {
    spyList.mockResolvedValue(list())
    spyStats.mockResolvedValue(STATS)

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('GET /v1/kb/stats'))
    const p = within(panel)

    expect(p.getByText('文档')).toBeTruthy()
    expect(p.getByText('分块')).toBeTruthy()
    expect(p.getByText('已嵌入块')).toBeTruthy()
    expect(p.getByText('2')).toBeTruthy() // documents
    expect(p.getByText('7')).toBeTruthy() // chunks
    expect(p.getByText('5')).toBeTruthy() // embedded_chunks
  })

  it('有块没向量时给出提示（这是「传上去了但查不到」的唯一可见信号）', async () => {
    spyList.mockResolvedValue(list())
    spyStats.mockResolvedValue(STATS)

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('GET /v1/kb/stats'))
    expect(within(panel).getByText(/有分块没向量/)).toBeTruthy()
  })

  it('没配嵌入服务时明说检索不可用', async () => {
    spyList.mockResolvedValue(list())
    spyStats.mockResolvedValue({ ...STATS, search_available: false })

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('GET /v1/kb/stats'))
    expect(within(panel).getByText(/未配置嵌入服务/)).toBeTruthy()
  })

  it('全部嵌入时不显示警告', async () => {
    spyList.mockResolvedValue(list())
    spyStats.mockResolvedValue({ ...STATS, embedded_chunks: 7, all_embedded: true })

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('GET /v1/kb/stats'))
    expect(within(panel).queryByText(/有分块没向量/)).toBeNull()
  })

  it('渲染文档列表：标题 / 格式 / 块数 / 字节 / 创建时间', async () => {
    spyList.mockResolvedValue(list())
    spyStats.mockResolvedValue(STATS)

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('GET /v1/kb/documents'))
    const p = within(panel)

    expect(p.getByText('运维手册.md')).toBeTruthy()
    expect(p.getByText('事故记录.txt')).toBeTruthy()
    expect(p.getByText('md')).toBeTruthy()
    expect(p.getByText('txt')).toBeTruthy()
    expect(p.getByText('2')).toBeTruthy() // DOC_A.chunk_count
    expect(p.getByText('5')).toBeTruthy() // DOC_B.chunk_count
    expect(p.getByText('2.0 KB')).toBeTruthy()
    expect(p.getByText('12.0 KB')).toBeTruthy()
    // 时间列：MM-DD HH:mm 形式（具体值随时区，不钉死）
    expect(p.getAllByText(/\d{2}-\d{2} \d{2}:\d{2}/).length).toBe(2)
  })

  it('空库时给一句「怎么开始」而不是空白', async () => {
    spyList.mockResolvedValue(list([]))
    spyStats.mockResolvedValue({ ...STATS, documents: 0, chunks: 0, embedded_chunks: 0, bytes: 0, all_embedded: true })

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('GET /v1/kb/documents'))
    expect(within(panel).getByText(/库里还没有文档/)).toBeTruthy()
  })
})

// ---------------------------------------------------------------------------
// 页面：详情与补嵌
// ---------------------------------------------------------------------------

describe('KbPage 详情', () => {
  let spyList: MockInstance<typeof client.getKbDocuments>
  let spyStats: MockInstance<typeof client.getKbStats>
  let spyDetail: MockInstance<typeof client.getKbDocument>
  let spyReembed: MockInstance<typeof client.postKbReembed>

  beforeEach(() => {
    spyList = vi.spyOn(client, 'getKbDocuments').mockResolvedValue(list())
    spyStats = vi.spyOn(client, 'getKbStats').mockResolvedValue(STATS)
    spyDetail = vi.spyOn(client, 'getKbDocument')
    spyReembed = vi.spyOn(client, 'postKbReembed')
  })

  it('点标题拉详情，显示每块预览并标注未嵌入的那一块', async () => {
    spyDetail.mockResolvedValue(detailOf())

    render(<KbPage />)
    const docs = await waitFor(() => panelOf('GET /v1/kb/documents'))
    fireEvent.click(within(docs).getByText('运维手册.md'))

    const panel = await waitFor(() => panelOf('GET /v1/kb/documents/{id}'))
    const p = within(panel)

    expect(spyDetail).toHaveBeenCalledWith('doc-a')
    expect(p.getByText('第一段：服务监听 8080。')).toBeTruthy()
    expect(p.getByText('第二段：日志在 /var/log。')).toBeTruthy()
    // 未嵌入的块必须有标记 —— 否则用户不知道该点「补嵌」
    expect(p.getByText('未嵌入')).toBeTruthy()
    expect(p.getByText('已嵌入')).toBeTruthy()
    expect(p.getByText('1/2 块已嵌入')).toBeTruthy()
  })

  it('详情里的 0 起序号显示成「第 1 段」', async () => {
    spyDetail.mockResolvedValue(detailOf())

    render(<KbPage />)
    const docs = await waitFor(() => panelOf('GET /v1/kb/documents'))
    fireEvent.click(within(docs).getByText('运维手册.md'))

    const panel = await waitFor(() => panelOf('GET /v1/kb/documents/{id}'))
    expect(within(panel).getByText('第 1 段')).toBeTruthy()
    expect(within(panel).getByText('第 2 段')).toBeTruthy()
  })

  it('预览被截断时说明只给了前几块', async () => {
    spyDetail.mockResolvedValue(
      detailOf({ chunks_total: 40, chunks_embedded: 40, preview_truncated: true }),
    )

    render(<KbPage />)
    const docs = await waitFor(() => panelOf('GET /v1/kb/documents'))
    fireEvent.click(within(docs).getByText('运维手册.md'))

    const panel = await waitFor(() => panelOf('GET /v1/kb/documents/{id}'))
    expect(within(panel).getByText(/只预览前 2 块/)).toBeTruthy()
  })

  it('详情 404 时显示错误而不是白屏', async () => {
    spyDetail.mockRejectedValue(new HttpError(404, '/v1/kb/documents/doc-a', '文档 doc-a 不存在'))

    render(<KbPage />)
    const docs = await waitFor(() => panelOf('GET /v1/kb/documents'))
    fireEvent.click(within(docs).getByText('运维手册.md'))

    await waitFor(() => expect(screen.getByText(/HTTP 404/)).toBeTruthy())
  })

  it('「补嵌」按钮调 reembed 并回显结果', async () => {
    spyDetail.mockResolvedValue(detailOf())
    spyReembed.mockResolvedValue({ id: 'doc-a', embedded_chunks: 2 })

    render(<KbPage />)
    const docs = await waitFor(() => panelOf('GET /v1/kb/documents'))
    fireEvent.click(within(docs).getByText('运维手册.md'))

    const panel = await waitFor(() => panelOf('GET /v1/kb/documents/{id}'))
    fireEvent.click(within(panel).getByText('补嵌'))

    await waitFor(() => expect(spyReembed).toHaveBeenCalledWith('doc-a'))
    await waitFor(() => expect(screen.getByText(/补嵌完成：这份文档现在有 2 块带向量/)).toBeTruthy())
  })

  it('补嵌失败（如未配嵌入服务 400）要显示原因', async () => {
    spyDetail.mockResolvedValue(detailOf())
    spyReembed.mockRejectedValue(
      new HttpError(400, '/v1/kb/documents/doc-a/reembed', '未配置嵌入服务，无法生成向量'),
    )

    render(<KbPage />)
    const docs = await waitFor(() => panelOf('GET /v1/kb/documents'))
    fireEvent.click(within(docs).getByText('运维手册.md'))

    const panel = await waitFor(() => panelOf('GET /v1/kb/documents/{id}'))
    fireEvent.click(within(panel).getByText('补嵌'))

    await waitFor(() => expect(screen.getByText(/补嵌失败：HTTP 400 未配置嵌入服务/)).toBeTruthy())
  })

  it('关闭详情后详情面板消失', async () => {
    spyDetail.mockResolvedValue(detailOf())

    render(<KbPage />)
    const docs = await waitFor(() => panelOf('GET /v1/kb/documents'))
    fireEvent.click(within(docs).getByText('运维手册.md'))
    await waitFor(() => panelOf('GET /v1/kb/documents/{id}'))

    fireEvent.click(screen.getByLabelText('关闭详情'))
    await waitFor(() => expect(screen.queryByText('GET /v1/kb/documents/{id}')).toBeNull())
  })
})

// ---------------------------------------------------------------------------
// 页面：删除
// ---------------------------------------------------------------------------

describe('KbPage 删除', () => {
  it('删除按钮调 DELETE 并刷新列表', async () => {
    const spyList = vi.spyOn(client, 'getKbDocuments').mockResolvedValue(list())
    vi.spyOn(client, 'getKbStats').mockResolvedValue(STATS)
    const spyDelete = vi.spyOn(client, 'deleteKbDocument').mockResolvedValue({ deleted: true, id: 'doc-a' })

    render(<KbPage />)
    const docs = await waitFor(() => panelOf('GET /v1/kb/documents'))
    fireEvent.click(within(docs).getByLabelText('删除 运维手册.md'))

    await waitFor(() => expect(spyDelete).toHaveBeenCalledWith('doc-a'))
    // 删完必须重拉 —— 否则界面上还留着已删的那一行
    await waitFor(() => expect(spyList.mock.calls.length).toBeGreaterThan(1))
    await waitFor(() => expect(screen.getByText('已删除')).toBeTruthy())
  })

  it('幂等删除（deleted:false）如实说明，不当成错误', async () => {
    vi.spyOn(client, 'getKbDocuments').mockResolvedValue(list())
    vi.spyOn(client, 'getKbStats').mockResolvedValue(STATS)
    vi.spyOn(client, 'deleteKbDocument').mockResolvedValue({ deleted: false, id: 'doc-a' })

    render(<KbPage />)
    const docs = await waitFor(() => panelOf('GET /v1/kb/documents'))
    fireEvent.click(within(docs).getByLabelText('删除 运维手册.md'))

    await waitFor(() => expect(screen.getByText(/已经不在库里了/)).toBeTruthy())
    expect(screen.queryByText(/删除失败/)).toBeNull()
  })

  it('删除失败显示原因', async () => {
    vi.spyOn(client, 'getKbDocuments').mockResolvedValue(list())
    vi.spyOn(client, 'getKbStats').mockResolvedValue(STATS)
    vi.spyOn(client, 'deleteKbDocument').mockRejectedValue(
      new HttpError(500, '/v1/kb/documents/doc-a', 'store_error: 磁盘满'),
    )

    render(<KbPage />)
    const docs = await waitFor(() => panelOf('GET /v1/kb/documents'))
    fireEvent.click(within(docs).getByLabelText('删除 运维手册.md'))

    await waitFor(() => expect(screen.getByText(/删除失败：HTTP 500/)).toBeTruthy())
  })

  it('删掉当前选中的文档时详情面板一起关掉', async () => {
    vi.spyOn(client, 'getKbDocuments').mockResolvedValue(list())
    vi.spyOn(client, 'getKbStats').mockResolvedValue(STATS)
    vi.spyOn(client, 'getKbDocument').mockResolvedValue(detailOf())
    vi.spyOn(client, 'deleteKbDocument').mockResolvedValue({ deleted: true, id: 'doc-a' })

    render(<KbPage />)
    const docs = await waitFor(() => panelOf('GET /v1/kb/documents'))
    fireEvent.click(within(docs).getByText('运维手册.md'))
    await waitFor(() => panelOf('GET /v1/kb/documents/{id}'))

    fireEvent.click(within(panelOf('GET /v1/kb/documents')).getByLabelText('删除 运维手册.md'))
    await waitFor(() => expect(screen.queryByText('GET /v1/kb/documents/{id}')).toBeNull())
  })
})

// ---------------------------------------------------------------------------
// 页面：上传
// ---------------------------------------------------------------------------

describe('KbPage 上传', () => {
  let spyList: MockInstance<typeof client.getKbDocuments>
  let spyUpload: MockInstance<typeof client.postKbDocument>

  beforeEach(() => {
    spyList = vi.spyOn(client, 'getKbDocuments').mockResolvedValue(list())
    vi.spyOn(client, 'getKbStats').mockResolvedValue(STATS)
    spyUpload = vi.spyOn(client, 'postKbDocument')
  })

  it('正文走 content 字段，标题带上，不做 base64', async () => {
    spyUpload.mockResolvedValue(uploadResult())

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/documents'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText(/标题/), { target: { value: '运维手册.md' } })
    fireEvent.change(p.getByLabelText(/正文/), { target: { value: '服务监听 8080' } })
    fireEvent.click(p.getByRole('button', { name: '上传' }))

    await waitFor(() =>
      expect(spyUpload).toHaveBeenCalledWith({ title: '运维手册.md', content: '服务监听 8080' }),
    )
  })

  it('没填标题时给一个带扩展名的默认名（否则后端猜不出格式）', async () => {
    spyUpload.mockResolvedValue(uploadResult())

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/documents'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText(/正文/), { target: { value: 'x' } })
    fireEvent.click(p.getByRole('button', { name: '上传' }))

    await waitFor(() => expect(spyUpload).toHaveBeenCalledWith({ title: 'untitled.txt', content: 'x' }))
  })

  it('空正文不发请求（按钮也禁掉）', async () => {
    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/documents'))
    const btn = within(panel).getByRole('button', { name: '上传' }) as HTMLButtonElement
    expect(btn.disabled).toBe(true)

    fireEvent.change(within(panel).getByLabelText(/正文/), { target: { value: '   ' } })
    expect((within(panel).getByRole('button', { name: '上传' }) as HTMLButtonElement).disabled).toBe(true)
    expect(spyUpload).not.toHaveBeenCalled()
  })

  it('上传成功后清空输入、刷新列表并显示结果', async () => {
    spyUpload.mockResolvedValue(uploadResult())

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/documents'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText(/标题/), { target: { value: 'a.md' } })
    fireEvent.change(p.getByLabelText(/正文/), { target: { value: '内容' } })
    fireEvent.click(p.getByRole('button', { name: '上传' }))

    await waitFor(() => expect(p.getByText(/已入库：切成 2 块/)).toBeTruthy())
    expect((p.getByLabelText(/正文/) as HTMLTextAreaElement).value).toBe('')
    expect(spyList.mock.calls.length).toBeGreaterThan(1)
  })

  it('判重时显示「库里已有」而不是「已入库」', async () => {
    spyUpload.mockResolvedValue(uploadResult({ deduped: true, embedded_chunks: 0 }))

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/documents'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText(/正文/), { target: { value: 'x' } })
    fireEvent.click(p.getByRole('button', { name: '上传' }))

    await waitFor(() => expect(p.getByText(/库里已有这份内容/)).toBeTruthy())
    expect(p.queryByText(/已入库：切成/)).toBeNull()
  })

  it('嵌入失败时显示后端给的 warning', async () => {
    spyUpload.mockResolvedValue(
      uploadResult({
        embedded_chunks: 0,
        embed_error: '2 块嵌入失败：connection refused',
        warning: '文档已入库，但部分分块的向量生成失败，语义检索暂时命中不到那些块。',
      }),
    )

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/documents'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText(/正文/), { target: { value: 'x' } })
    fireEvent.click(p.getByRole('button', { name: '上传' }))

    await waitFor(() => expect(p.getByText(/只有 0 块生成了向量/)).toBeTruthy())
    expect(p.getByText(/语义检索暂时命中不到那些块/)).toBeTruthy()
  })

  it('上传被拒（如不支持的格式）时显示后端原话', async () => {
    spyUpload.mockRejectedValue(
      new HttpError(400, '/v1/kb/documents', '不支持的格式 `pdf`：只支持 txt / md / html'),
    )

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/documents'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText(/正文/), { target: { value: '%PDF-1.4' } })
    fireEvent.click(p.getByRole('button', { name: '上传' }))

    await waitFor(() => expect(p.getByText(/只支持 txt \/ md \/ html/)).toBeTruthy())
  })

  it('明确说明不支持 PDF / Word', async () => {
    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/documents'))
    expect(within(panel).getByText(/PDF \/ Word 要先转成 txt/)).toBeTruthy()
  })
})

// ---------------------------------------------------------------------------
// 页面：检索
// ---------------------------------------------------------------------------

describe('KbPage 检索', () => {
  let spySearch: MockInstance<typeof client.postKbSearch>

  beforeEach(() => {
    vi.spyOn(client, 'getKbDocuments').mockResolvedValue(list())
    vi.spyOn(client, 'getKbStats').mockResolvedValue(STATS)
    spySearch = vi.spyOn(client, 'postKbSearch')
  })

  function searchResult(over: Partial<KbSearchResult> = {}): KbSearchResult {
    return {
      query: '端口',
      hits: [
        {
          doc_id: 'doc-a',
          doc_title: '运维手册.md',
          chunk_ordinal: 2,
          text: '服务监听 8080。',
          score: 0.8123,
        },
      ],
      count: 1,
      ...over,
    }
  }

  it('输入 query 后显示命中的文档标题 / 段号 / 文本 / score', async () => {
    spySearch.mockResolvedValue(searchResult())

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/search'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText('检索语句'), { target: { value: '端口' } })
    fireEvent.click(p.getByRole('button', { name: '检索' }))

    await waitFor(() => expect(p.getByText('服务监听 8080。')).toBeTruthy())
    // 文档标题在面板里出现两次：命中项里一次，`<option>`（限定文档下拉）里一次。
    // 断言要落在**命中项**上 —— 限定到 <li> 才不会误抓 option。
    const hit = p.getByText('服务监听 8080。').closest('li')
    expect(hit).toBeTruthy()
    const h = within(hit as HTMLElement)
    expect(h.getByText('运维手册.md')).toBeTruthy()
    // 后端已经 +1 过，这里原样显示 —— 再 +1 就错成「第 3 段」了
    expect(h.getByText('第 2 段')).toBeTruthy()
    expect(h.getByText('0.8123')).toBeTruthy()
  })

  it('回车也能触发检索', async () => {
    spySearch.mockResolvedValue(searchResult())

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/search'))
    const input = within(panel).getByLabelText('检索语句')

    fireEvent.change(input, { target: { value: '端口' } })
    fireEvent.keyDown(input, { key: 'Enter' })

    await waitFor(() => expect(spySearch).toHaveBeenCalled())
  })

  it('默认全库检索，不带 doc_id；top_k 用填的值', async () => {
    spySearch.mockResolvedValue(searchResult({ hits: [], count: 0 }))

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/search'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText('检索语句'), { target: { value: '端口' } })
    fireEvent.click(p.getByRole('button', { name: '检索' }))

    await waitFor(() => expect(spySearch).toHaveBeenCalledWith({ query: '端口', top_k: 5 }))
  })

  it('选了文档就限定 doc_id', async () => {
    spySearch.mockResolvedValue(searchResult({ hits: [], count: 0 }))

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/search'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText('限定文档'), { target: { value: 'doc-b' } })
    fireEvent.change(p.getByLabelText('检索语句'), { target: { value: '事故' } })
    fireEvent.click(p.getByRole('button', { name: '检索' }))

    await waitFor(() =>
      expect(spySearch).toHaveBeenCalledWith({ query: '事故', top_k: 5, doc_id: 'doc-b' }),
    )
  })

  it('top_k 填了乱七八糟的值就不发这个键（让后端用配置值）', async () => {
    spySearch.mockResolvedValue(searchResult({ hits: [], count: 0 }))

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/search'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText('top_k'), { target: { value: 'abc' } })
    fireEvent.change(p.getByLabelText('检索语句'), { target: { value: 'q' } })
    fireEvent.click(p.getByRole('button', { name: '检索' }))

    await waitFor(() => expect(spySearch).toHaveBeenCalledWith({ query: 'q' }))
  })

  it('空 query 不发请求', async () => {
    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/search'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText('检索语句'), { target: { value: '   ' } })
    fireEvent.click(p.getByRole('button', { name: '检索' }))
    expect(spySearch).not.toHaveBeenCalled()
  })

  it('没命中时说明可能是没文档或没嵌入，而不是只显示「0 条」', async () => {
    spySearch.mockResolvedValue(searchResult({ hits: [], count: 0 }))

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/search'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText('检索语句'), { target: { value: '不存在的东西' } })
    fireEvent.click(p.getByRole('button', { name: '检索' }))

    await waitFor(() => expect(p.getByText(/没有命中/)).toBeTruthy())
    expect(p.getByText(/没嵌入成功/)).toBeTruthy()
  })

  it('未配嵌入服务（400）时显示后端原话，不显示成「没有命中」', async () => {
    // 这两种状态的处置完全不同：「没有命中」是正常结果，
    // 「未配置嵌入」要去改配置。混在一起用户会一直换关键词。
    spySearch.mockRejectedValue(
      new HttpError(400, '/v1/kb/search', '知识库检索不可用：未配置嵌入服务'),
    )

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/search'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText('检索语句'), { target: { value: '端口' } })
    fireEvent.click(p.getByRole('button', { name: '检索' }))

    await waitFor(() => expect(p.getByText(/未配置嵌入服务/)).toBeTruthy())
    expect(p.queryByText(/没有命中/)).toBeNull()
  })

  it('命中列表按多条渲染，不互相覆盖', async () => {
    spySearch.mockResolvedValue(
      searchResult({
        count: 2,
        hits: [
          { doc_id: 'doc-a', doc_title: '运维手册.md', chunk_ordinal: 2, text: '甲', score: 0.9 },
          { doc_id: 'doc-b', doc_title: '事故记录.txt', chunk_ordinal: 5, text: '乙', score: 0.5 },
        ],
      }),
    )

    render(<KbPage />)
    const panel = await waitFor(() => panelOf('POST /v1/kb/search'))
    const p = within(panel)

    fireEvent.change(p.getByLabelText('检索语句'), { target: { value: 'x' } })
    fireEvent.click(p.getByRole('button', { name: '检索' }))

    await waitFor(() => expect(p.getByText('甲')).toBeTruthy())
    expect(p.getByText('乙')).toBeTruthy()
    expect(p.getByText('第 2 段')).toBeTruthy()
    expect(p.getByText('第 5 段')).toBeTruthy()
  })
})

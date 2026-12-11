/**
 * 知识库页：文档列表 / 上传 / 检索 / 统计 / 详情 / 补嵌。
 *
 * ## 为什么上传只给 textarea，不给文件选择器
 *
 * 后端的两条上传路径是 multipart 与 JSON+base64，前端只能走后者里的 `content`
 * 纯文本字段 —— 项目里**没有** File → base64 的既有封装，而大文件 base64 会让
 * 请求体膨胀 33%（上限 20 MiB），撑爆是必然的。所以这里只收纯文本。
 *
 * ## 为什么「未启用」要单独画一个空状态
 *
 * 知识库没开时全部端点回 **503**。把它显示成「加载失败」是最糟的做法：
 * 用户会反复点刷新，而真正要做的事是在 `jarvis.toml` 里加一行再重启。
 * 这页把 503 单独分支成 `KbDisabledError`，给的就是那句「怎么开」。
 *
 * ## 关于两个「序号」口径
 *
 * 详情里 `chunks_preview[].ordinal` 是**库里原值（0 起）**，
 * 检索结果 `hits[].chunk_ordinal` 是**响应层 +1 过的（1 起）**。
 * 界面上统一显示成「第 N 段」（1 起）—— 两处都对不上才叫 bug。
 */

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import {
  AlertTriangle,
  Database,
  FileText,
  Loader2,
  RefreshCw,
  Search,
  Trash2,
  Upload,
  X,
} from 'lucide-react'

import {
  deleteKbDocument,
  getKbDocument,
  getKbDocuments,
  getKbStats,
  HttpError,
  KbDisabledError,
  OfflineError,
  postKbDocument,
  postKbReembed,
  postKbSearch,
} from '../../api/client'
import type {
  KbDocumentDetail,
  KbDocSummary,
  KbSearchHit,
  KbStats,
  KbUploadResult,
} from '../../api/types'
import { ago, bytes as fmtBytes, shortTime } from '../../lib/format'

// ---------------------------------------------------------------------------
// 小工具（全部导出以便单测）
// ---------------------------------------------------------------------------

/** 错误 → 给人看的一句话。`KbDisabledError` 不走这里（它有专属空状态）。 */
export function kbErrorText(e: unknown): string {
  if (e instanceof OfflineError) return e.message
  if (e instanceof HttpError) return `HTTP ${e.status} ${e.message}`
  if (e instanceof Error) return e.message
  return String(e)
}

/**
 * 详情里的 0 起序号 → 界面上的「第 N 段」。
 *
 * 检索结果本来就是 1 起，**不要**再过一遍这个函数。
 */
export function displayOrdinal(ordinal: number): number {
  return ordinal + 1
}

/** 相似度显示成固定 4 位小数 —— f32 的精度噪音（0.7 → 0.6999999）不该给用户看。 */
export function formatScore(score: number): string {
  if (!Number.isFinite(score)) return '—'
  return score.toFixed(4)
}

/** 嵌入覆盖率文案。`chunks === 0` 时不说「0%」—— 那不是没嵌，是没内容。 */
export function embeddedText(chunks: number, embedded: number): string {
  if (chunks === 0) return '无分块'
  return `${embedded}/${chunks} 块已嵌入`
}

/**
 * 上传成功后的提示。
 *
 * 三种结局要说不一样的话：判重（没新建）、嵌入部分失败（查不到）、正常。
 * 把它们都显示成「上传成功」等于把用户丢进「传上去了但查不到」的死角。
 */
export function uploadSummary(r: KbUploadResult): {
  tone: 'ok' | 'warn'
  text: string
  detail?: string
} {
  if (r.deduped) {
    return {
      tone: 'warn',
      text: `库里已有这份内容（${r.document.title}），没有重新分块`,
      detail: '判重按原始字节的 sha256 算，改标题不会让它变成新文档。',
    }
  }
  if (r.embed_error) {
    return {
      tone: 'warn',
      text: `已入库，切成 ${r.chunk_count} 块，但只有 ${r.embedded_chunks} 块生成了向量`,
      detail: r.warning ?? r.embed_error,
    }
  }
  return {
    tone: 'ok',
    text: `已入库：切成 ${r.chunk_count} 块，${r.embedded_chunks} 块已嵌入`,
  }
}

// ---------------------------------------------------------------------------
// 面板
// ---------------------------------------------------------------------------

function Panel({
  title,
  endpoint,
  right,
  children,
}: {
  title: string
  endpoint: string
  right?: ReactNode
  children: ReactNode
}) {
  return (
    <section className="rounded-lg border border-line bg-panel">
      <header className="flex items-center justify-between gap-2 border-b border-line px-4 py-3">
        <div className="flex min-w-0 items-center gap-2">
          <h2 className="shrink-0 text-[12px] font-medium text-ink">{title}</h2>
          <span className="truncate font-mono text-[10px] text-dim">{endpoint}</span>
        </div>
        {right}
      </header>
      <div className="p-4">{children}</div>
    </section>
  )
}

// ---------------------------------------------------------------------------
// 统计
// ---------------------------------------------------------------------------

function StatsPanel({
  stats,
  loading,
  onRefresh,
}: {
  stats: KbStats | null
  loading: boolean
  onRefresh: () => void
}) {
  return (
    <Panel
      title="统计"
      endpoint="GET /v1/kb/stats"
      right={
        <button
          type="button"
          onClick={onRefresh}
          aria-label="刷新统计"
          className="rounded p-1 text-dim transition-colors hover:bg-white/[0.04] hover:text-ink"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
        </button>
      }
    >
      {stats ? (
        <>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            <Stat label="文档" value={String(stats.documents)} />
            <Stat label="分块" value={String(stats.chunks)} />
            <Stat label="已嵌入块" value={String(stats.embedded_chunks)} />
            <Stat label="字节" value={fmtBytes(stats.bytes)} />
          </div>

          <div className="mt-2 space-y-1">
            {stats.search_available ? (
              <div className="text-[11px] text-ok">语义检索可用（已配置嵌入服务）</div>
            ) : (
              <div className="text-[11px] text-warn">
                未配置嵌入服务：文档能入库、能看分块，但检索不可用
                <span className="font-mono text-dim">（[embedding] base_url / api_key）</span>
              </div>
            )}
            {stats.all_embedded ? null : (
              <div className="text-[11px] text-warn">
                有分块没向量 —— 这些块语义检索命中不到。嵌入服务恢复后用文档行的「补嵌」补上。
              </div>
            )}
          </div>
        </>
      ) : (
        <div className="text-[12px] text-dim">{loading ? '读取中…' : '暂无统计'}</div>
      )}
    </Panel>
  )
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded border border-line bg-bg px-2.5 py-2">
      <div className="text-[10px] text-dim">{label}</div>
      <div className="mt-0.5 font-mono text-[12px] text-ink">{value}</div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 文档列表
// ---------------------------------------------------------------------------

function DocList({
  docs,
  loading,
  selectedId,
  onSelect,
  onDelete,
  deletingId,
}: {
  docs: KbDocSummary[]
  loading: boolean
  selectedId: string | null
  onSelect: (id: string) => void
  onDelete: (id: string) => void
  deletingId: string | null
}) {
  return (
    <Panel title="文档" endpoint="GET /v1/kb/documents">
      {loading && docs.length === 0 ? (
        <div className="text-[12px] text-dim">读取中…</div>
      ) : docs.length === 0 ? (
        <div className="text-[12px] text-dim">库里还没有文档。在下面「上传」里贴一段纯文本试试。</div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left">
            <thead>
              <tr className="border-b border-line text-[10px] text-dim">
                <th className="px-2 py-2 font-normal">标题</th>
                <th className="px-2 py-2 font-normal">格式</th>
                <th className="px-2 py-2 font-normal">块数</th>
                <th className="px-2 py-2 font-normal">字节</th>
                <th className="px-2 py-2 font-normal">创建时间</th>
                <th className="px-2 py-2 font-normal" />
              </tr>
            </thead>
            <tbody>
              {docs.map((d) => {
                const selected = d.id === selectedId
                return (
                  <tr
                    key={d.id}
                    className={`border-b border-line last:border-b-0 ${
                      selected ? 'bg-accent/[0.06]' : ''
                    }`}
                  >
                    <td className="max-w-[260px] px-2 py-2">
                      <button
                        type="button"
                        onClick={() => onSelect(d.id)}
                        className="block max-w-full truncate text-left text-[12px] text-ink transition-colors hover:text-accent"
                        title={`${d.title}\nid: ${d.id}`}
                      >
                        {d.title}
                      </button>
                    </td>
                    <td className="whitespace-nowrap px-2 py-2">
                      <span className="rounded border border-line2 px-1.5 py-0.5 font-mono text-[10px] text-dim">
                        {d.format}
                      </span>
                    </td>
                    <td className="whitespace-nowrap px-2 py-2 font-mono text-[11px] text-ink/90">
                      {d.chunk_count}
                    </td>
                    <td className="whitespace-nowrap px-2 py-2 font-mono text-[11px] text-dim">
                      {fmtBytes(d.bytes)}
                    </td>
                    <td
                      className="whitespace-nowrap px-2 py-2 font-mono text-[11px] text-dim"
                      title={shortTime(d.created_at_ms)}
                    >
                      {shortTime(d.created_at_ms)}
                      <span className="ml-1 text-dim/60">{ago(d.created_at_ms)}</span>
                    </td>
                    <td className="whitespace-nowrap px-2 py-2 text-right">
                      <button
                        type="button"
                        onClick={() => onDelete(d.id)}
                        disabled={deletingId === d.id}
                        aria-label={`删除 ${d.title}`}
                        className="inline-flex items-center gap-1 rounded border border-line px-2 py-1 text-[11px] text-dim transition-colors hover:border-err/50 hover:text-err disabled:cursor-not-allowed disabled:opacity-40"
                      >
                        {deletingId === d.id ? (
                          <Loader2 className="h-3 w-3 animate-spin" />
                        ) : (
                          <Trash2 className="h-3 w-3" />
                        )}
                        删除
                      </button>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  )
}

// ---------------------------------------------------------------------------
// 详情
// ---------------------------------------------------------------------------

function DocDetail({
  detail,
  loading,
  error,
  reembedding,
  onReembed,
  onClose,
}: {
  detail: KbDocumentDetail | null
  loading: boolean
  error: string | null
  reembedding: boolean
  onReembed: () => void
  onClose: () => void
}) {
  if (!detail && !loading && !error) return null

  const doc = detail?.document
  const missing = detail ? detail.chunks_total - detail.chunks_embedded : 0

  return (
    <Panel
      title="文档详情"
      endpoint="GET /v1/kb/documents/{id}"
      right={
        <div className="flex items-center gap-2">
          {doc ? (
            <button
              type="button"
              onClick={onReembed}
              disabled={reembedding}
              className="inline-flex items-center gap-1 rounded border border-line2 px-2 py-1 text-[11px] text-ink transition-colors hover:border-accent/50 disabled:cursor-not-allowed disabled:opacity-40"
              title="调 POST /v1/kb/documents/{id}/reembed 重新生成向量"
            >
              {reembedding ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
              补嵌
            </button>
          ) : null}
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭详情"
            className="rounded p-1 text-dim transition-colors hover:bg-white/[0.04] hover:text-ink"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      }
    >
      {loading && !detail ? (
        <div className="text-[12px] text-dim">读取中…</div>
      ) : error ? (
        <div className="rounded border border-err/30 bg-err/[0.04] px-3 py-2 text-[12px] text-err">{error}</div>
      ) : detail ? (
        <div>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px]">
            <span className="text-[12px] text-ink">{doc!.title}</span>
            <span className="rounded border border-line2 px-1.5 py-0.5 font-mono text-[10px] text-dim">
              {doc!.format}
            </span>
            <span className="font-mono text-dim">{fmtBytes(doc!.bytes)}</span>
            <span className="font-mono text-dim">{shortTime(doc!.created_at_ms)}</span>
          </div>
          <div className="mt-1 break-all font-mono text-[10px] text-dim/70">id: {doc!.id}</div>
          <div className="mt-1 break-all font-mono text-[10px] text-dim/70">sha256: {doc!.sha256}</div>

          <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px]">
            <span className={missing > 0 ? 'text-warn' : 'text-ok'}>
              {embeddedText(detail.chunks_total, detail.chunks_embedded)}
            </span>
            {detail.preview_truncated ? (
              <span className="text-dim">（只预览前 {detail.chunks_preview.length} 块）</span>
            ) : null}
          </div>

          {detail.chunks_preview.length === 0 ? (
            <div className="mt-2 text-[11px] text-dim">这份文档没有分块。</div>
          ) : (
            <ul className="mt-2 space-y-2">
              {detail.chunks_preview.map((c) => (
                <li
                  key={c.ordinal}
                  className={`rounded border px-3 py-2 ${
                    c.embedded ? 'border-line bg-bg' : 'border-warn/30 bg-warn/[0.04]'
                  }`}
                >
                  <div className="flex items-center gap-2 font-mono text-[10px] text-dim">
                    <span>第 {displayOrdinal(c.ordinal)} 段</span>
                    <span>{c.chars} 字</span>
                    {c.embedded ? (
                      <span className="text-ok">已嵌入</span>
                    ) : (
                      <span className="text-warn" title="没有向量，语义检索命中不到这一块">
                        未嵌入
                      </span>
                    )}
                  </div>
                  <div className="mt-1 whitespace-pre-wrap break-words text-[11px] leading-relaxed text-ink/90">
                    {c.preview}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </div>
      ) : null}
    </Panel>
  )
}

// ---------------------------------------------------------------------------
// 上传
// ---------------------------------------------------------------------------

function UploadPanel({
  onUploaded,
}: {
  onUploaded: () => void
}) {
  const [title, setTitle] = useState('')
  const [content, setContent] = useState('')
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<ReturnType<typeof uploadSummary> | null>(null)
  const [error, setError] = useState<string | null>(null)

  const submit = async () => {
    const text = content
    // 后端对空白正文会报「解出来是空的」，前端先拦一道省一次往返。
    if (!text.trim()) {
      setError('正文不能为空')
      return
    }
    setBusy(true)
    setError(null)
    setResult(null)
    try {
      const r = await postKbDocument({
        title: title.trim() || 'untitled.txt',
        content: text,
      })
      setResult(uploadSummary(r))
      setTitle('')
      setContent('')
      onUploaded()
    } catch (e) {
      setError(kbErrorText(e))
    } finally {
      setBusy(false)
    }
  }

  const tooBig = content.length > 20 * 1024 * 1024

  return (
    <Panel title="上传" endpoint="POST /v1/kb/documents">
      <div className="space-y-2">
        <div>
          <label htmlFor="kb-upload-title" className="block text-[10px] text-dim">
            标题（带扩展名决定格式：.txt / .md / .html）
          </label>
          <input
            id="kb-upload-title"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder="运维手册.md"
            spellCheck={false}
            className="mt-1 w-full rounded border border-line bg-bg px-3 py-1.5 font-mono text-[12px] text-ink outline-none transition-colors placeholder:text-dim focus:border-line2"
          />
        </div>

        <div>
          <label htmlFor="kb-upload-content" className="block text-[10px] text-dim">
            正文（纯文本，直接进 <span className="font-mono">content</span> 字段）
          </label>
          <textarea
            id="kb-upload-content"
            value={content}
            onChange={(e) => setContent(e.target.value)}
            rows={6}
            placeholder="把文档内容贴在这里……"
            spellCheck={false}
            className="mt-1 w-full resize-y rounded border border-line bg-bg px-3 py-2 text-[12px] leading-relaxed text-ink outline-none transition-colors placeholder:text-dim focus:border-line2"
          />
          <div className="mt-1 flex items-center justify-between text-[10px] text-dim">
            <span>只支持 txt / md / html；PDF / Word 要先转成 txt。</span>
            <span className={tooBig ? 'text-err' : 'font-mono'}>{content.length} 字</span>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void submit()}
            disabled={busy || !content.trim() || tooBig}
            className="inline-flex items-center gap-1.5 rounded border border-accent/50 bg-accent/[0.08] px-3 py-1.5 text-[12px] text-accent transition-colors hover:bg-accent/[0.14] disabled:cursor-not-allowed disabled:border-line disabled:bg-transparent disabled:text-dim disabled:opacity-50"
          >
            {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Upload className="h-3.5 w-3.5" />}
            {busy ? '上传中…' : '上传'}
          </button>
          {error ? <span className="text-[11px] text-err">{error}</span> : null}
        </div>

        {result ? (
          <div
            className={`rounded border px-3 py-2 text-[11px] ${
              result.tone === 'ok'
                ? 'border-ok/30 bg-ok/[0.05] text-ok'
                : 'border-warn/30 bg-warn/[0.04] text-warn'
            }`}
          >
            <div>{result.text}</div>
            {result.detail ? <div className="mt-1 text-dim">{result.detail}</div> : null}
          </div>
        ) : null}
      </div>
    </Panel>
  )
}

// ---------------------------------------------------------------------------
// 检索
// ---------------------------------------------------------------------------

function SearchPanel({ docs }: { docs: KbDocSummary[] }) {
  const [query, setQuery] = useState('')
  const [docId, setDocId] = useState('')
  const [topK, setTopK] = useState('5')
  const [hits, setHits] = useState<KbSearchHit[] | null>(null)
  const [searched, setSearched] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const run = async () => {
    const q = query.trim()
    if (!q) {
      setError('检索语句不能为空')
      return
    }
    const k = Number.parseInt(topK, 10)
    setBusy(true)
    setError(null)
    try {
      const r = await postKbSearch({
        query: q,
        ...(Number.isFinite(k) && k > 0 ? { top_k: k } : {}),
        ...(docId ? { doc_id: docId } : {}),
      })
      setHits(r.hits ?? [])
      setSearched(q)
    } catch (e) {
      setHits(null)
      setSearched(null)
      setError(kbErrorText(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Panel title="检索" endpoint="POST /v1/kb/search">
      <div className="space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') void run()
            }}
            placeholder="要查什么，例如「服务监听哪个端口」"
            aria-label="检索语句"
            className="min-w-0 flex-1 rounded border border-line bg-bg px-3 py-1.5 text-[12px] text-ink outline-none transition-colors placeholder:text-dim focus:border-line2"
          />
          <button
            type="button"
            onClick={() => void run()}
            disabled={busy || !query.trim()}
            className="inline-flex items-center gap-1.5 rounded border border-line2 px-3 py-1.5 text-[12px] text-ink transition-colors hover:border-accent/50 disabled:cursor-not-allowed disabled:opacity-40"
          >
            {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Search className="h-3.5 w-3.5" />}
            检索
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <select
            value={docId}
            onChange={(e) => setDocId(e.target.value)}
            aria-label="限定文档"
            className="min-w-0 rounded border border-line bg-bg px-2 py-1 text-[11px] text-ink outline-none transition-colors focus:border-line2"
          >
            <option value="">全部文档</option>
            {docs.map((d) => (
              <option key={d.id} value={d.id}>
                {d.title}
              </option>
            ))}
          </select>
          <label className="flex items-center gap-1 text-[11px] text-dim">
            top_k
            <input
              value={topK}
              onChange={(e) => setTopK(e.target.value)}
              inputMode="numeric"
              aria-label="top_k"
              className="w-14 rounded border border-line bg-bg px-2 py-1 font-mono text-[11px] text-ink outline-none transition-colors focus:border-line2"
            />
          </label>
        </div>

        {error ? (
          <div className="rounded border border-err/30 bg-err/[0.04] px-3 py-2 text-[11px] text-err">{error}</div>
        ) : null}

        {hits ? (
          hits.length === 0 ? (
            <div className="text-[11px] text-dim">
              「{searched}」没有命中。
              <span className="ml-1">库里没文档、或者分块都没嵌入成功，都会是这个结果。</span>
            </div>
          ) : (
            <ul className="space-y-2">
              {hits.map((h, i) => (
                <li key={`${h.doc_id}-${h.chunk_ordinal}-${i}`} className="rounded border border-line bg-bg px-3 py-2">
                  <div className="flex flex-wrap items-center gap-2 font-mono text-[10px] text-dim">
                    <span className="inline-flex items-center gap-1 text-ink/90">
                      <FileText className="h-3 w-3 text-dim" />
                      {h.doc_title}
                    </span>
                    {/* 后端已经把 ordinal 转成 1 起，这里不能再 +1 */}
                    <span>第 {h.chunk_ordinal} 段</span>
                    <span className="ml-auto text-accent" title="相似度（余弦）">
                      {formatScore(h.score)}
                    </span>
                  </div>
                  <div className="mt-1 whitespace-pre-wrap break-words text-[11px] leading-relaxed text-ink/90">
                    {h.text}
                  </div>
                </li>
              ))}
            </ul>
          )
        ) : null}
      </div>
    </Panel>
  )
}

// ---------------------------------------------------------------------------
// 未启用空状态
// ---------------------------------------------------------------------------

/**
 * 知识库未启用（503）的空状态。
 *
 * 关键：它**不是**错误提示。「加载失败」会让用户去点重试，而重试一万次也没用 ——
 * 要做的事是改配置 + 重启。所以这里给的是配置片段本身。
 */
export function KbDisabledState({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div className="mx-auto max-w-[640px] p-6">
      <div className="rounded-lg border border-warn/30 bg-warn/[0.04] px-5 py-5">
        <div className="flex items-center gap-2">
          <AlertTriangle className="h-4 w-4 text-warn" />
          <h2 className="text-[13px] font-medium text-ink">知识库未启用</h2>
        </div>
        <p className="mt-2 text-[12px] leading-relaxed text-dim">
          后端在这条路径上回的是 <span className="font-mono text-ink/90">HTTP 503</span> ——
          路径是存在的，只是这个能力没开。所以这不是一次请求出错，重试也不会有用。
        </p>
        <div className="mt-3 text-[11px] text-dim">后端原话：</div>
        <div className="mt-1 rounded border border-line bg-bg px-3 py-2 font-mono text-[11px] text-ink/90">
          {message}
        </div>
        <div className="mt-3 text-[11px] text-dim">在 jarvis.toml 里加上这一段，然后重启 Jarvis：</div>
        <pre className="mt-1 overflow-x-auto rounded border border-line bg-bg px-3 py-2 font-mono text-[11px] text-ink/90">
{`[knowledge]
enabled = true`}
        </pre>
        <button
          type="button"
          onClick={onRetry}
          className="mt-3 inline-flex items-center gap-1.5 rounded border border-line2 px-3 py-1.5 text-[12px] text-ink transition-colors hover:border-accent/50"
        >
          <RefreshCw className="h-3.5 w-3.5" />
          改完了，重新检查
        </button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 页面
// ---------------------------------------------------------------------------

type LoadState =
  | { kind: 'loading' }
  | { kind: 'ready' }
  | { kind: 'disabled'; message: string }
  | { kind: 'error'; message: string }

export function KbPage() {
  const [state, setState] = useState<LoadState>({ kind: 'loading' })
  const [docs, setDocs] = useState<KbDocSummary[]>([])
  const [stats, setStats] = useState<KbStats | null>(null)
  const [loadingList, setLoadingList] = useState(true)
  const [loadingStats, setLoadingStats] = useState(true)

  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [detail, setDetail] = useState<KbDocumentDetail | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [detailError, setDetailError] = useState<string | null>(null)
  const [reembedding, setReembedding] = useState(false)
  const [deletingId, setDeletingId] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  const loadAll = useCallback(async () => {
    setLoadingList(true)
    setLoadingStats(true)
    try {
      const [list, st] = await Promise.all([getKbDocuments(), getKbStats()])
      if (!alive.current) return
      setDocs(list.documents ?? [])
      setStats(st)
      setState({ kind: 'ready' })
    } catch (e) {
      if (!alive.current) return
      if (e instanceof KbDisabledError) {
        // 503 → 「未启用」空状态，而不是错误。
        setState({ kind: 'disabled', message: e.message })
      } else {
        setState({ kind: 'error', message: kbErrorText(e) })
      }
    } finally {
      if (alive.current) {
        setLoadingList(false)
        setLoadingStats(false)
      }
    }
  }, [])

  useEffect(() => {
    void loadAll()
  }, [loadAll])

  const openDetail = useCallback(async (id: string) => {
    setSelectedId(id)
    setDetail(null)
    setDetailError(null)
    setDetailLoading(true)
    try {
      const d = await getKbDocument(id)
      if (!alive.current) return
      setDetail(d)
    } catch (e) {
      if (!alive.current) return
      setDetailError(kbErrorText(e))
    } finally {
      if (alive.current) setDetailLoading(false)
    }
  }, [])

  const closeDetail = useCallback(() => {
    setSelectedId(null)
    setDetail(null)
    setDetailError(null)
  }, [])

  const onDelete = useCallback(
    async (id: string) => {
      setDeletingId(id)
      setNotice(null)
      try {
        const r = await deleteKbDocument(id)
        if (!alive.current) return
        setNotice(r.deleted ? '已删除' : '这份文档已经不在库里了（删除是幂等的）')
        if (selectedId === id) closeDetail()
        await loadAll()
      } catch (e) {
        if (!alive.current) return
        setNotice(`删除失败：${kbErrorText(e)}`)
      } finally {
        if (alive.current) setDeletingId(null)
      }
    },
    [closeDetail, loadAll, selectedId],
  )

  const onReembed = useCallback(async () => {
    if (!selectedId) return
    setReembedding(true)
    setNotice(null)
    try {
      const r = await postKbReembed(selectedId)
      if (!alive.current) return
      setNotice(`补嵌完成：这份文档现在有 ${r.embedded_chunks} 块带向量`)
      await openDetail(selectedId)
      await loadAll()
    } catch (e) {
      if (!alive.current) return
      setNotice(`补嵌失败：${kbErrorText(e)}`)
    } finally {
      if (alive.current) setReembedding(false)
    }
  }, [loadAll, openDetail, selectedId])

  const docTitle = useMemo(
    () => (selectedId ? (docs.find((d) => d.id === selectedId)?.title ?? selectedId) : null),
    [docs, selectedId],
  )

  if (state.kind === 'disabled') {
    return (
      <div className="h-full w-full overflow-y-auto">
        <KbDisabledState message={state.message} onRetry={() => void loadAll()} />
      </div>
    )
  }

  return (
    <div className="h-full w-full overflow-y-auto">
      <div className="mx-auto max-w-[1400px] space-y-4 p-5">
        <header className="flex items-center gap-2">
          <Database className="h-4 w-4 text-accent" />
          <h1 className="text-[13px] font-medium text-ink">知识库</h1>
          <span className="font-mono text-[10px] text-dim">/v1/kb/*</span>
        </header>

        {state.kind === 'error' ? (
          <div className="rounded border border-err/30 bg-err/[0.04] px-3 py-2 text-[12px] text-err">
            {state.message}
            <button
              type="button"
              onClick={() => void loadAll()}
              className="ml-2 text-accent transition-opacity hover:opacity-80"
            >
              重试
            </button>
          </div>
        ) : null}

        {notice ? (
          <div className="rounded border border-line2 bg-panel px-3 py-2 text-[11px] text-dim">{notice}</div>
        ) : null}

        <StatsPanel stats={stats} loading={loadingStats} onRefresh={() => void loadAll()} />

        <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
          <div className="space-y-4 xl:col-span-7">
            <DocList
              docs={docs}
              loading={loadingList}
              selectedId={selectedId}
              onSelect={(id) => void openDetail(id)}
              onDelete={(id) => void onDelete(id)}
              deletingId={deletingId}
            />
            {selectedId ? (
              <DocDetail
                detail={detail}
                loading={detailLoading}
                error={detailError}
                reembedding={reembedding}
                onReembed={() => void onReembed()}
                onClose={closeDetail}
              />
            ) : null}
          </div>

          <div className="space-y-4 xl:col-span-5">
            <UploadPanel onUploaded={() => void loadAll()} />
            <SearchPanel docs={docs} />
          </div>
        </div>

        <footer className="text-[11px] text-dim">
          上传只收纯文本（txt / md / html）。PDF 与 Word 要先转成 txt 再贴进来。
          {docTitle ? <span className="ml-1">当前选中：{docTitle}</span> : null}
        </footer>
      </div>
    </div>
  )
}

export default KbPage

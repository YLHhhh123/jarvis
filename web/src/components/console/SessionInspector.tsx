/**
 * 会话检查器：输入 session_id → 查会话。
 *
 * 实测事实（已对运行中的后端核对）：后端在 `/v1/session/{session_id}` 这条路径上
 * **只挂了 DELETE**（`server_mode.rs` 的路由表），`GET` 会回 405 Method Not Allowed。
 * 所以这里的行为是：
 *   - 真发 `GET`（不跳过、不假装），200 就显示返回的历史；
 *   - 405 / 404 就如实说明「后端没有提供查询接口」，并改为展示前端本地
 *     保存的该会话记录，同时给出「清空该会话」按钮（走 DELETE，真实可用）。
 */

import { useState } from 'react'
import { Search, Trash2, Loader2 } from 'lucide-react'
import { deleteSession, getSessionRaw, HttpError, OfflineError } from '../../api/client'
import type { UiMessage } from '../../api/types'
import { clock, duration } from '../../lib/format'

interface FetchState {
  kind: 'idle' | 'loading' | 'ok' | 'unsupported' | 'error'
  status?: number
  message?: string
  body?: unknown
}

export function SessionInspector({
  activeSessionId,
  localMessages,
  onCleared,
}: {
  activeSessionId: string
  localMessages: UiMessage[]
  onCleared: (id: string) => void
}) {
  const [query, setQuery] = useState(activeSessionId)
  const [state, setState] = useState<FetchState>({ kind: 'idle' })
  const [clearing, setClearing] = useState(false)
  const [clearNote, setClearNote] = useState<string | null>(null)

  const run = async () => {
    const id = query.trim()
    if (!id) return
    setState({ kind: 'loading' })
    setClearNote(null)
    try {
      const { status, ok, body } = await getSessionRaw(id)
      if (ok) {
        setState({ kind: 'ok', status, body })
        return
      }
      if (status === 405 || status === 404) {
        setState({
          kind: 'unsupported',
          status,
          message:
            status === 405 ? '后端在这条路径上只挂了 DELETE，没有查询接口' : '后端没有这个路径',
          body,
        })
        return
      }
      setState({ kind: 'error', status, message: `HTTP ${status}`, body })
    } catch (e) {
      setState({
        kind: 'error',
        message: e instanceof OfflineError ? e.message : e instanceof Error ? e.message : '请求失败',
      })
    }
  }

  const clear = async () => {
    const id = query.trim()
    if (!id) return
    setClearing(true)
    setClearNote(null)
    try {
      const r = await deleteSession(id)
      setClearNote(`已清空后端历史（清掉 ${r.cleared} 轮）`)
      onCleared(id)
    } catch (e) {
      setClearNote(e instanceof HttpError ? `${e.status} ${e.message}` : e instanceof Error ? e.message : '清理失败')
    } finally {
      setClearing(false)
    }
  }

  const isActive = query.trim() === activeSessionId

  return (
    <section className="rounded-lg border border-line bg-panel">
      <header className="flex items-center justify-between border-b border-line px-4 py-3">
        <div className="flex items-center gap-2">
          <h2 className="text-[12px] font-medium text-ink">会话检查器</h2>
          <span className="font-mono text-[10px] text-dim">GET /v1/session/&#123;id&#125;</span>
        </div>
        <button
          type="button"
          onClick={() => setQuery(activeSessionId)}
          className="font-mono text-[10px] text-dim transition-colors hover:text-ink"
          title="填入当前会话 id"
        >
          当前：{activeSessionId}
        </button>
      </header>

      <div className="p-4">
        <div className="flex items-center gap-2">
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') void run()
            }}
            placeholder="session_id，例如 web-s-xxxx"
            className="min-w-0 flex-1 rounded border border-line bg-bg px-3 py-1.5 font-mono text-[12px] text-ink outline-none transition-colors placeholder:text-dim focus:border-line2"
          />
          <button
            type="button"
            onClick={() => void run()}
            disabled={!query.trim() || state.kind === 'loading'}
            className="inline-flex items-center gap-1.5 rounded border border-line2 px-3 py-1.5 text-[12px] text-ink transition-colors hover:border-accent/50 disabled:cursor-not-allowed disabled:opacity-40"
          >
            {state.kind === 'loading' ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Search className="h-3.5 w-3.5" />
            )}
            查询
          </button>
          <button
            type="button"
            onClick={() => void clear()}
            disabled={!query.trim() || clearing}
            title="调 DELETE /v1/session/{id} 清空后端历史"
            className="inline-flex items-center gap-1.5 rounded border border-line px-3 py-1.5 text-[12px] text-dim transition-colors hover:border-err/50 hover:text-err disabled:cursor-not-allowed disabled:opacity-40"
          >
            {clearing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Trash2 className="h-3.5 w-3.5" />}
            清空
          </button>
        </div>

        {clearNote ? <div className="mt-2 text-[11px] text-dim">{clearNote}</div> : null}

        {state.kind === 'ok' ? (
          <div className="mt-3">
            <div className="text-[11px] text-ok">HTTP {state.status} · 后端返回</div>
            <pre className="mt-1.5 max-h-56 overflow-auto rounded border border-line bg-bg p-3 font-mono text-[11px] text-ink">
              {JSON.stringify(state.body, null, 2)}
            </pre>
          </div>
        ) : null}

        {state.kind === 'unsupported' ? (
          <div className="mt-3 rounded border border-warn/30 bg-warn/[0.04] px-3 py-2.5">
            <div className="text-[12px] text-warn">
              HTTP {state.status} · {state.message}
            </div>
            <p className="mt-1 text-[11px] leading-relaxed text-dim">
              后端没有会话查询接口（路由表里只有 <span className="font-mono">DELETE /v1/session/&#123;id&#125;</span>），
              所以这里展示的是前端本地保存的记录。上面「清空」按钮走的是真实可用的 DELETE。
            </p>
          </div>
        ) : null}

        {state.kind === 'error' ? (
          <div className="mt-3 rounded border border-err/30 bg-err/[0.04] px-3 py-2.5 text-[12px] text-err">
            {state.message}
          </div>
        ) : null}

        {state.kind === 'unsupported' && isActive ? (
          <div className="mt-3">
            <div className="text-[11px] text-dim">本地记录（{localMessages.length} 条）</div>
            {localMessages.length === 0 ? (
              <div className="mt-2 text-[11px] text-dim">该会话本地没有消息</div>
            ) : (
              <ul className="mt-2 max-h-64 space-y-2 overflow-y-auto">
                {localMessages.map((m) => (
                  <li key={m.id} className="rounded border border-line px-3 py-2">
                    <div className="flex items-center gap-2 font-mono text-[10px] text-dim">
                      <span className="uppercase">{m.role === 'user' ? '你' : 'Jarvis'}</span>
                      <span>{clock(m.createdAt)}</span>
                      {m.elapsedMs !== undefined ? <span>{duration(m.elapsedMs)}</span> : null}
                    </div>
                    <div className="mt-1 whitespace-pre-wrap break-words text-[12px] text-ink">{m.content}</div>
                  </li>
                ))}
              </ul>
            )}
          </div>
        ) : null}

        {state.kind === 'idle' ? (
          <p className="mt-3 text-[11px] leading-relaxed text-dim">
            会话 id 就是消息发到后端时的 <span className="font-mono">metadata.session_id</span>。
            查询会真的打 <span className="font-mono">GET</span>，后端不支持时如实说明，不编造历史。
          </p>
        ) : null}
      </div>
    </section>
  )
}

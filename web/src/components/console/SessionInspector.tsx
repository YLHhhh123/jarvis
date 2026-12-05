/**
 * 会话检查器：输入 session_id → 查后端会话历史。
 *
 * 后端现在真的实现了 `GET /v1/session/{id}`（`server_mode::handle_session_info`）：
 *
 *   - `200 + exists: true` → 显示后端真实历史（每轮的 user / assistant / 时间 / 是否下发过任务）
 *     以及可能存在的摘要段；
 *   - `200 + exists: false` → 该会话后端没有记录（从没聊过，或已被清空 / 淘汰）。
 *     这时**不编造历史**，改为展示前端本地保存的记录，并说清两者不是一回事；
 *   - `405 / 404` → 后端版本旧（这条路径上只挂了 DELETE）。如实说明，
 *     并回落到本地记录。
 *
 * 「清空」按钮走的是 `DELETE /v1/session/{id}`，任何版本的后端都真实可用。
 */

import { useState } from 'react'
import { Search, Trash2, Loader2 } from 'lucide-react'
import { deleteSession, getSessionInfo, getSessionRaw, HttpError, OfflineError } from '../../api/client'
import type { SessionInfo, UiMessage } from '../../api/types'
import { ago, clock, duration } from '../../lib/format'

type FetchState =
  | { kind: 'idle' }
  | { kind: 'loading' }
  | { kind: 'ok'; info: SessionInfo }
  | { kind: 'missing'; info: SessionInfo }
  | { kind: 'unsupported'; status: number; message: string }
  | { kind: 'error'; message: string }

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
      const info = await getSessionInfo(id)
      setState(info.exists ? { kind: 'ok', info } : { kind: 'missing', info })
    } catch (e) {
      // 老后端：这条路径只挂了 DELETE，GET 回 405。原样按「不支持」处理，
      // 不把它显示成「请求失败」——那句话对用户毫无用处。
      if (e instanceof HttpError && (e.status === 405 || e.status === 404)) {
        try {
          await getSessionRaw(id)
        } catch {
          /* 已经知道是 405/404，探测只是为了让日志里有这条真实调用 */
        }
        setState({
          kind: 'unsupported',
          status: e.status,
          message:
            e.status === 405
              ? '后端在这条路径上只挂了 DELETE，没有查询接口（后端版本旧）'
              : '后端没有这个路径',
        })
        return
      }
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

        {state.kind === 'ok' ? <BackendHistory info={state.info} /> : null}

        {state.kind === 'missing' ? (
          <div className="mt-3 rounded border border-line2 px-3 py-2.5">
            <div className="text-[12px] text-ink">后端没有这个会话的记录</div>
            <p className="mt-1 text-[11px] leading-relaxed text-dim">
              <span className="font-mono">{state.info.session_id}</span> 在后端的会话表里不存在 ——
              要么从没聊过，要么已被清空 / 空闲淘汰 / 容量挤出。下面展示的是**前端本地**保存的记录，
              与后端历史不是同一份数据。
            </p>
          </div>
        ) : null}

        {state.kind === 'unsupported' ? (
          <div className="mt-3 rounded border border-warn/30 bg-warn/[0.04] px-3 py-2.5">
            <div className="text-[12px] text-warn">
              HTTP {state.status} · {state.message}
            </div>
            <p className="mt-1 text-[11px] leading-relaxed text-dim">
              后端没有会话查询接口，所以这里展示的是前端本地保存的记录。
              上面「清空」按钮走的是真实可用的 <span className="font-mono">DELETE /v1/session/&#123;id&#125;</span>。
            </p>
          </div>
        ) : null}

        {state.kind === 'error' ? (
          <div className="mt-3 rounded border border-err/30 bg-err/[0.04] px-3 py-2.5 text-[12px] text-err">
            {state.message}
          </div>
        ) : null}

        {state.kind === 'missing' || state.kind === 'unsupported' ? (
          isActive ? (
            <LocalHistory messages={localMessages} />
          ) : (
            <div className="mt-3 text-[11px] text-dim">
              该 id 不是当前会话，本地记录里也没有对应消息（本地按当前会话 id 存）。
            </div>
          )
        ) : null}

        {state.kind === 'idle' ? (
          <p className="mt-3 text-[11px] leading-relaxed text-dim">
            会话 id 就是消息发到后端时的 <span className="font-mono">metadata.session_id</span>。
            查询会真的打 <span className="font-mono">GET</span>，返回后端真实历史；
            <span className="font-mono">/v1/chat/completions</span> 走的会话会带 key 命名空间前缀，
            命中时这里会把完整 id 显示出来。
          </p>
        ) : null}
      </div>
    </section>
  )
}

function BackendHistory({ info }: { info: SessionInfo }) {
  return (
    <div className="mt-3">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px]">
        <span className="text-ok">HTTP 200 · 后端返回</span>
        <span className="font-mono text-dim">
          {info.turn_count} 轮
          {info.last_active_ms > 0 ? ` · 最后活跃 ${ago(info.last_active_ms)}` : ''}
        </span>
      </div>
      <div className="mt-1 font-mono text-[10px] text-dim" title="后端真正使用的会话 id（可能带 key 命名空间前缀）">
        id: {info.session_id}
      </div>

      {info.summary ? (
        <div className="mt-2 rounded border border-line bg-bg px-3 py-2">
          <div className="text-[10px] text-dim">
            更早的对话摘要（覆盖 {info.summary.covered_turns} 轮）
          </div>
          <div className="mt-1 whitespace-pre-wrap break-words text-[11px] leading-relaxed text-ink/90">
            {info.summary.text}
          </div>
        </div>
      ) : null}

      {info.turns.length === 0 ? (
        <div className="mt-2 text-[11px] text-dim">会话存在但没有历史（刚建或刚清空）</div>
      ) : (
        <ul className="mt-2 max-h-72 space-y-2 overflow-y-auto">
          {info.turns.map((t, i) => (
            <li key={`${t.at_ms}-${i}`} className="rounded border border-line px-3 py-2">
              <div className="flex items-center gap-2 font-mono text-[10px] text-dim">
                <span>第 {i + 1} 轮</span>
                <span>{clock(t.at_ms)}</span>
                {t.executed ? <span className="text-accent">已下发任务</span> : null}
              </div>
              <div className="mt-1 whitespace-pre-wrap break-words text-[12px] text-ink">
                <span className="mr-1.5 font-mono text-[10px] text-dim">你</span>
                {t.user}
              </div>
              <div className="mt-1 whitespace-pre-wrap break-words text-[12px] text-ink/90">
                <span className="mr-1.5 font-mono text-[10px] text-dim">Jarvis</span>
                {t.assistant}
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

function LocalHistory({ messages }: { messages: UiMessage[] }) {
  return (
    <div className="mt-3">
      <div className="text-[11px] text-dim">本地记录（{messages.length} 条）</div>
      {messages.length === 0 ? (
        <div className="mt-2 text-[11px] text-dim">该会话本地没有消息</div>
      ) : (
        <ul className="mt-2 max-h-64 space-y-2 overflow-y-auto">
          {messages.map((m) => (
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
  )
}

/**
 * 全局状态：会话、消息、当前阶段的观测。
 *
 * 为什么对话与连线图共用一份状态：这两个部分讲的是**同一件事** ——
 * 发一条消息，连线图上就有一条消息流过三层。拆成两份状态必然出现
 * 「图在动、对话没动」这种错位。
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import {
  deleteSession as apiDeleteSession,
  HttpError,
  OfflineError,
  postChatCompletion,
  streamChatCompletion,
  type StageEvent,
} from '../api/client'
import type { Health, UiMessage, UiSession } from '../api/types'
import { uid } from '../lib/format'
import { useHealth, type HealthState } from '../hooks/useHealth'

// ---------------------------------------------------------------------------
// 连线图上的活动状态
// ---------------------------------------------------------------------------

export type NodeId = 'adapter' | 'brain' | 'exec'

/** 每个阶段点亮哪些节点、走哪条连线。方向是从上游到下游。 */
export const STAGE_ACTIVITY: Record<StageEvent, { nodes: NodeId[]; edges: Array<[NodeId, NodeId]> }> = {
  // accept：请求已经发出去并到达后端 —— 适配器→决策部这条线上就该有光点，
  // 否则「发消息后图上两秒没反应」会让人以为动画坏了。
  accept: { nodes: ['adapter', 'brain'], edges: [['adapter', 'brain']] },
  plan: { nodes: ['adapter', 'brain'], edges: [['adapter', 'brain']] },
  queue: { nodes: ['brain'], edges: [['adapter', 'brain']] },
  run: { nodes: ['brain', 'exec'], edges: [['brain', 'exec']] },
  verify: { nodes: ['exec', 'brain'], edges: [['exec', 'brain']] },
  done: { nodes: [], edges: [] },
}

export const STAGES: Array<{ id: StageEvent; label: string; proto: string }> = [
  { id: 'accept', label: '接收', proto: 'AcceptStage' },
  { id: 'plan', label: '规划', proto: 'PlanStage' },
  { id: 'queue', label: '排队', proto: 'QueueStage' },
  { id: 'run', label: '执行', proto: 'RunStage' },
  { id: 'verify', label: '校验', proto: 'VerifyStage' },
  { id: 'done', label: '完成', proto: 'DoneStage' },
]

/** 一次「一轮对话」的观测记录。 */
export interface Turn {
  id: string
  startedAt: number
  /** 每个阶段第一次到达的时间戳。 */
  stageAt: Partial<Record<StageEvent, number>>
  stage: StageEvent | null
  finishedAt: number | null
  text: string
  frames: number
  error: string | null
}

// ---------------------------------------------------------------------------
// 会话存储
// ---------------------------------------------------------------------------

const STORE_KEY = 'jarvis-web.sessions.v1'

interface Persisted {
  sessions: UiSession[]
  activeId: string
  messages: Record<string, UiMessage[]>
}

function loadPersisted(): Persisted | null {
  try {
    const raw = localStorage.getItem(STORE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as Persisted
    if (!Array.isArray(parsed.sessions) || parsed.sessions.length === 0) return null
    return parsed
  } catch {
    return null
  }
}

function newSession(): UiSession {
  const now = Date.now()
  return { id: `web-${uid('s')}`, title: '新会话', createdAt: now, updatedAt: now }
}

// ---------------------------------------------------------------------------
// Context
// ---------------------------------------------------------------------------

export interface JarvisValue {
  health: HealthState
  /** 后端是否在线（health 拉到了）。 */
  online: boolean

  sessions: UiSession[]
  activeId: string
  activeSession: UiSession
  messages: UiMessage[]
  streaming: boolean
  /** 最近一次的观测记录，连线图下方的时间线用它。 */
  turn: Turn | null
  /** 历史观测记录。 */
  turns: Turn[]

  selectSession: (id: string) => void
  createSession: () => void
  removeSession: (id: string) => Promise<void>
  send: (text: string) => Promise<void>
  stop: () => void
  /** 控制台「快速测试」用：切到对话并发送。 */
  sendQuick: (text: string) => Promise<void>
  /** 当前会话 id（控制台检查器用）。 */
  activeSessionId: string
}

const Ctx = createContext<JarvisValue | null>(null)

export function JarvisProvider({ children }: { children: ReactNode }) {
  const health = useHealth()
  const online = health.offline === null && health.health !== null

  const persisted = useMemo(loadPersisted, [])
  const [sessions, setSessions] = useState<UiSession[]>(() => persisted?.sessions ?? [newSession()])
  const [activeId, setActiveId] = useState<string>(() => persisted?.activeId ?? (persisted?.sessions[0]?.id ?? ''))
  const [messagesBySession, setMessagesBySession] = useState<Record<string, UiMessage[]>>(
    () => persisted?.messages ?? {},
  )
  const [streaming, setStreaming] = useState(false)
  const [turn, setTurn] = useState<Turn | null>(null)
  const [turns, setTurns] = useState<Turn[]>([])

  const abortRef = useRef<AbortController | null>(null)

  // 首次挂载时保证 activeId 合法。
  useEffect(() => {
    if (!sessions.some((s) => s.id === activeId)) {
      setActiveId(sessions[0]?.id ?? '')
    }
  }, [sessions, activeId])

  // 持久化。
  useEffect(() => {
    try {
      localStorage.setItem(
        STORE_KEY,
        JSON.stringify({ sessions, activeId, messages: messagesBySession } satisfies Persisted),
      )
    } catch {
      // 存不下（配额满）就算了：会话历史是便利功能，不是硬需求。
    }
  }, [sessions, activeId, messagesBySession])

  const activeSession = useMemo(
    () => sessions.find((s) => s.id === activeId) ?? sessions[0] ?? newSession(),
    [sessions, activeId],
  )
  const messages = messagesBySession[activeSession.id] ?? []

  const appendMessage = useCallback((sessionId: string, msg: UiMessage) => {
    setMessagesBySession((prev) => ({ ...prev, [sessionId]: [...(prev[sessionId] ?? []), msg] }))
  }, [])

  const patchMessage = useCallback((sessionId: string, msgId: string, patch: Partial<UiMessage>) => {
    setMessagesBySession((prev) => {
      const list = prev[sessionId]
      if (!list) return prev
      return {
        ...prev,
        [sessionId]: list.map((m) => (m.id === msgId ? { ...m, ...patch } : m)),
      }
    })
  }, [])

  const selectSession = useCallback((id: string) => setActiveId(id), [])

  const createSession = useCallback(() => {
    const s = newSession()
    setSessions((prev) => [s, ...prev])
    setActiveId(s.id)
  }, [])

  const removeSession = useCallback(
    async (id: string) => {
      // 后端清历史；本地清消息。后端清失败也不拦：本地已经删了，
      // 再弹一个「清理失败」只会让人困惑，日志里有记录。
      try {
        await apiDeleteSession(id)
      } catch {
        // 忽略：见上。
      }
      setMessagesBySession((prev) => {
        const next = { ...prev }
        delete next[id]
        return next
      })
      setSessions((prev) => {
        const next = prev.filter((s) => s.id !== id)
        if (next.length === 0) {
          const fresh = newSession()
          setActiveId(fresh.id)
          return [fresh]
        }
        if (id === activeId) setActiveId(next[0].id)
        return next
      })
    },
    [activeId],
  )

  const send = useCallback(
    async (text: string) => {
      const trimmed = text.trim()
      if (!trimmed || streaming) return
      const sessionId = activeSession.id
      const startedAt = Date.now()

      const userMsg: UiMessage = { id: uid('m'), role: 'user', content: trimmed, createdAt: startedAt }
      const botId = uid('m')
      const botMsg: UiMessage = {
        id: botId,
        role: 'assistant',
        content: '',
        createdAt: startedAt,
        streaming: true,
      }
      appendMessage(sessionId, userMsg)
      appendMessage(sessionId, botMsg)

      // 首条消息当作会话标题。
      setSessions((prev) =>
        prev.map((s) =>
          s.id === sessionId
            ? { ...s, title: s.title === '新会话' ? trimmed.slice(0, 24) : s.title, updatedAt: Date.now() }
            : s,
        ),
      )

      const turnId = uid('t')
      const base: Turn = {
        id: turnId,
        startedAt,
        stageAt: {},
        stage: null,
        finishedAt: null,
        text: trimmed,
        frames: 0,
        error: null,
      }
      setTurn(base)
      setTurns((prev) => [base, ...prev].slice(0, 20))
      setStreaming(true)

      const markStage = (s: StageEvent) => {
        setTurn((prev) => {
          if (!prev || prev.id !== turnId) return prev
          if (prev.stageAt[s]) return { ...prev, stage: s }
          return { ...prev, stage: s, stageAt: { ...prev.stageAt, [s]: Date.now() } }
        })
        setTurns((prev) => prev.map((t) => (t.id === turnId && !t.stageAt[s] ? { ...t, stage: s, stageAt: { ...t.stageAt, [s]: Date.now() } } : t)))
      }

      const ctrl = new AbortController()
      abortRef.current = ctrl

      try {
        const { reply, frames } = await streamChatCompletion(
          sessionId,
          trimmed,
          (delta) => {
            setMessagesBySession((prev) => {
              const list = prev[sessionId]
              if (!list) return prev
              return {
                ...prev,
                [sessionId]: list.map((m) => (m.id === botId ? { ...m, content: m.content + delta } : m)),
              }
            })
          },
          ctrl.signal,
          { onStage: markStage },
        )
        patchMessage(sessionId, botId, { streaming: false, content: reply })
        setTurn((prev) => (prev && prev.id === turnId ? { ...prev, frames, finishedAt: Date.now() } : prev))
        setTurns((prev) => prev.map((t) => (t.id === turnId ? { ...t, frames, finishedAt: Date.now() } : t)))
      } catch (e) {
        if (e instanceof DOMException && e.name === 'AbortError') {
          patchMessage(sessionId, botId, { streaming: false })
          setTurn((prev) => (prev && prev.id === turnId ? { ...prev, finishedAt: Date.now(), error: '已中止' } : prev))
          setTurns((prev) => prev.map((t) => (t.id === turnId ? { ...t, finishedAt: Date.now(), error: '已中止' } : t)))
        } else {
          const msg =
            e instanceof OfflineError
              ? e.message
              : e instanceof HttpError
                ? `${e.status} ${e.message}`
                : '请求失败'
          patchMessage(sessionId, botId, { streaming: false, error: msg })
          setTurn((prev) => (prev && prev.id === turnId ? { ...prev, finishedAt: Date.now(), error: msg } : prev))
          setTurns((prev) => prev.map((t) => (t.id === turnId ? { ...t, finishedAt: Date.now(), error: msg } : t)))
        }
      } finally {
        setStreaming(false)
        abortRef.current = null
      }
    },
    [activeSession.id, appendMessage, patchMessage, streaming],
  )

  const stop = useCallback(() => {
    abortRef.current?.abort()
  }, [])

  const sendQuick = useCallback(
    async (text: string) => {
      await send(text)
    },
    [send],
  )

  const value: JarvisValue = {
    health,
    online,
    sessions,
    activeId: activeSession.id,
    activeSession,
    messages,
    streaming,
    turn,
    turns,
    selectSession,
    createSession,
    removeSession,
    send,
    stop,
    sendQuick,
    activeSessionId: activeSession.id,
  }

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>
}

export function useJarvis(): JarvisValue {
  const v = useContext(Ctx)
  if (!v) throw new Error('useJarvis 必须在 JarvisProvider 内使用')
  return v
}

/** 只取 health 的便捷 hook。 */
export function useJarvisHealth(): HealthState & { online: boolean } {
  const { health, online } = useJarvis()
  return { ...health, online }
}

export type { Health }

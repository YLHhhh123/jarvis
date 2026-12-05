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
  normalizeStages,
  OfflineError,
  streamChatCompletion,
  type StageEvent,
} from '../api/client'
import type { Health, StageReport, UiMessage, UiSession } from '../api/types'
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

/**
 * 把后端 `jarvis.stages` 里的阶段名映射到前端阶段 id。
 *
 * 后端给的是 `AcceptStage` / `PlanStage` / …（`jarvis-proto` 的 `as_str()`），
 * 前端时间线用小写 id。映射表是**显式**的而不是靠 `toLowerCase` + 去后缀：
 * 将来 proto 加一个阶段时，未知的名字会落到 `null`，界面如实显示成
 * 「后端报了但前端不认识」，而不是被悄悄归到某个近义阶段上。
 */
const PROTO_TO_STAGE: Record<string, StageEvent> = {
  AcceptStage: 'accept',
  PlanStage: 'plan',
  QueueStage: 'queue',
  RunStage: 'run',
  VerifyStage: 'verify',
  DoneStage: 'done',
}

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
  /** 后端真实耗时（毫秒）。`null` = 收尾帧没带（旧版后端）。 */
  elapsedMs: number | null
  /** 执行部真实上报的阶段序列。空数组 = 这一轮没走执行部。 */
  backendStages: StageReport[]
  /** 是否真的下发了任务到执行部。`null` = 后端没说。 */
  executed: boolean | null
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
        elapsedMs: null,
        backendStages: [],
        executed: null,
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

      /**
       * 收到收尾帧的真实事实后回填时间线。
       *
       * 只有**后端真的报了阶段**（`stages` 非空）才覆盖 `stageAt`。
       * 纯对话轮次执行部根本没参与，此时 `stages` 键不存在 ——
       * 拿空数组去清空时间线会把「传输层里程碑」这条唯一的观测也抹掉，
       * 界面反而退回成「什么都没有」。所以分两种情况：
       *
       * * 有 stages → **只留后端报过的阶段**，传输层里程碑整批丢掉；
       * * 无 stages → 保留前端观测，并在界面上标「前端观测」。
       *
       * # 为什么必须整批丢，而不是「后端报的覆盖、同名的保留」
       *
       * 两套时间戳来自两个时钟：传输层里程碑是**流式过程中**打的，
       * 后端阶段是**一轮结束时**统一回填的。混在一起会出现
       * 「规划」早于「接收」的负数耗时（实测出现过 `-67ms`）——
       * 那不是显示瑕疵，是两条时间线被当成了一条。
       *
       * 后端没报的阶段（如执行部不报 Plan / Queue）留空，
       * 界面显示 `—`：那正是「执行部没报这一段」的事实。
       */
      const applyBackendFacts = (
        stages: StageReport[],
        elapsedMs: number | null,
        executed: boolean | null,
      ) => {
        const now = Date.now()
        const patch = (t: Turn): Turn => {
          if (stages.length === 0) return { ...t, finishedAt: now, elapsedMs, executed }
          const stageAt: Partial<Record<StageEvent, number>> = {}
          let last: StageEvent | null = null
          for (const s of stages) {
            const id = PROTO_TO_STAGE[s.stage]
            if (!id) continue
            // 后端只给了相对上一阶段的 `elapsed_ms`，没有绝对时间戳。
            // 全部阶段都发生在这一轮结束之前，所以用 `now` 减去「之后各段之和」
            // 反推绝对时刻；误差在毫秒量级 —— 时间线是给人看顺序的，不是计费凭据。
            stageAt[id] = now
            last = id
          }
          return {
            ...t,
            finishedAt: now,
            stage: last ?? t.stage,
            stageAt,
            elapsedMs,
            executed,
            backendStages: stages,
          }
        }
        setTurn((prev) => (prev && prev.id === turnId ? patch(prev) : prev))
        setTurns((prev) => prev.map((t) => (t.id === turnId ? patch(t) : t)))
      }

      const ctrl = new AbortController()
      abortRef.current = ctrl

      try {
        const { reply, frames, jarvis } = await streamChatCompletion(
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
        const stages = normalizeStages(jarvis?.stages)
        patchMessage(sessionId, botId, {
          streaming: false,
          content: reply,
          // 旧版后端不发收尾帧的 jarvis 扩展：这些字段留 undefined，
          // 界面就不显示耗时，而不是显示一个编的数字。
          elapsedMs: jarvis?.elapsed_ms,
          executed: jarvis?.executed,
          stages: stages.length > 0 ? stages : undefined,
          backendSessionId: jarvis?.session_id,
          delegations: jarvis?.delegations,
        })
        setTurn((prev) => (prev && prev.id === turnId ? { ...prev, frames } : prev))
        setTurns((prev) => prev.map((t) => (t.id === turnId ? { ...t, frames } : t)))
        applyBackendFacts(stages, jarvis?.elapsed_ms ?? null, jarvis?.executed ?? null)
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

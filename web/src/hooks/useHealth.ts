import { useCallback, useEffect, useRef, useState } from 'react'
import { getHealth, HttpError, OfflineError } from '../api/client'
import type { Health } from '../api/types'

/** 在线时的固定轮询间隔：10 秒看一眼「生效值」有没有被重启改掉。 */
const POLL_MS = 10_000

/** 失败后的退避起点与上限（毫秒）。 */
const BACKOFF_MIN_MS = 1_000
const BACKOFF_MAX_MS = 30_000

export interface HealthState {
  health: Health | null
  /** 后端连不上时的文案；`null` 表示一切正常。 */
  offline: string | null
  loading: boolean
  /** 最近一次成功读到 health 的时间戳。 */
  lastOkAt: number | null
  /** 连续失败次数。`0` = 在线。 */
  failures: number
  /** 下一次自动重试还有多少毫秒（`null` = 不在重试 / 正在请求）。 */
  nextRetryMs: number | null
  refresh: () => void
}

/**
 * 轮询 `/v1/health`，失败时**指数退避**并把重连进度暴露给界面。
 *
 * 轮询而不是只拉一次：决策部的「生效值」可能在重启后变（比如召回后端从
 * vector 掉回 keyword），而前端没有任何推送通道 —— 只能自己定期看一眼。
 *
 * 退避的理由：后端没起时固定 10s 轮询意味着「起好之后最多要等 10 秒界面才接上」，
 * 而后端已经挂了 10 分钟时仍然每 10 秒打一次请求毫无意义。1s → 2s → 4s … 30s
 * 封顶，两头都照顾到；一旦成功立刻回到固定 10s。
 *
 * 失败不抛异常：连不上后端是一个**正常的页面状态**（要能体面地显示
 * 「后端未连接」+ 重试按钮），不是要冒泡到 React 边界炸掉整棵树。
 */
export function useHealth(): HealthState {
  const [health, setHealth] = useState<Health | null>(null)
  const [offline, setOffline] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [lastOkAt, setLastOkAt] = useState<number | null>(null)
  const [failures, setFailures] = useState(0)
  const [nextRetryMs, setNextRetryMs] = useState<number | null>(null)
  const [nonce, setNonce] = useState(0)
  const alive = useRef(true)

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  useEffect(() => {
    const ctrl = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    let countdown: ReturnType<typeof setInterval> | undefined
    // 失败次数用 ref 累加：状态要渲染，但定时器闭包里读到的必须是最新值，
    // 用 state 会让 `tick` 一直拿到 0（闭包捕获的是首次渲染的那份）。
    let fails = 0

    const clearTimers = () => {
      if (timer) clearTimeout(timer)
      if (countdown) clearInterval(countdown)
      timer = undefined
      countdown = undefined
    }

    const schedule = (ms: number) => {
      clearTimers()
      const dueAt = Date.now() + ms
      setNextRetryMs(ms)
      // 倒计时只是给界面看的「还有几秒」，不需要精确到帧。
      countdown = setInterval(() => {
        if (!alive.current) return
        const left = Math.max(0, dueAt - Date.now())
        setNextRetryMs(left)
      }, 500)
      timer = setTimeout(() => {
        if (countdown) clearInterval(countdown)
        countdown = undefined
        setNextRetryMs(null)
        void tick()
      }, ms)
    }

    const tick = async () => {
      setLoading(true)
      try {
        const h = await getHealth(ctrl.signal)
        if (!alive.current) return
        setHealth(h)
        setOffline(null)
        setLastOkAt(Date.now())
        // 成功即清零退避：下一次失败重新从 1s 起步。
        fails = 0
        setFailures(0)
        setNextRetryMs(null)
        clearTimers()
        timer = setTimeout(tick, POLL_MS)
      } catch (e) {
        if (!alive.current || ctrl.signal.aborted) return
        fails += 1
        setFailures(fails)
        if (e instanceof OfflineError) {
          // 保留上一份 health：节点上的值变灰而不是消失，视觉上更接近
          // 「连不上了，但上次看到的是这些」。
          setOffline(e.message)
        } else if (e instanceof HttpError) {
          setOffline(`健康检查失败：${e.status} ${e.message}`)
        } else {
          setOffline('健康检查失败')
        }
        // 1s → 2s → 4s → 8s → 16s → 30s（封顶）。
        const backoff = Math.min(BACKOFF_MAX_MS, BACKOFF_MIN_MS * 2 ** (fails - 1))
        schedule(backoff)
      } finally {
        if (alive.current) setLoading(false)
      }
    }

    void tick()
    return () => {
      ctrl.abort()
      clearTimers()
    }
  }, [nonce])

  const refresh = useCallback(() => setNonce((n) => n + 1), [])

  return { health, offline, loading, lastOkAt, failures, nextRetryMs, refresh }
}

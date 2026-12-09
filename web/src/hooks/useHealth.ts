import { useCallback, useEffect, useRef, useState } from 'react'
import { getHealth, HttpError, OfflineError } from '../api/client'
import type { Health } from '../api/types'

/** 失败后的退避起点与上限（毫秒）。 */
export const BACKOFF_MIN_MS = 1_000
export const BACKOFF_MAX_MS = 30_000

/** 在线时的固定轮询间隔。导出给测试用。 */
export const POLL_MS = 10_000

/**
 * 第 `failures` 次连续失败之后该等多久（毫秒）。
 *
 * 1s → 2s → 4s → 8s → 16s → 30s(封顶) → 30s → …
 *
 * # 为什么把公式抽成函数
 *
 * 原本它内联在 `catch` 里，用 `2 ** (fails - 1)` 直接算。内联的坏处是
 * **没法单独验证**：要测它就得把整个轮询状态机跑起来，而状态机又依赖
 * 定时器与网络桩。抽出来之后这个公式可以纯函数测试。
 *
 * # 为什么 `failures` 从 1 开始而不是 0
 *
 * 调用点在失败之后，`failures` 已经是「连续失败了几次」。
 * `failures = 1` 表示第一次失败，应当等 1s（= MIN * 2^0）。
 *
 * # 为什么要 clamp 指数
 *
 * `2 ** n` 在 n 很大时会溢出成 Infinity。虽然 30s 封顶让实际值不会
 * 走到那里，但万一有人改了封顶值，`Math.min` 会把 Infinity 兜住 ——
 * 只是别让 `Math.pow` 先算出 NaN 或溢出警告。`n` 限制在 20 以内足够
 * （2^20 秒 ≈ 12 天）。
 */
export function backoffFor(failures: number): number {
  if (failures < 1) return BACKOFF_MIN_MS
  // 先取整：`failures` 理论上总是整数，但定时器吃小数毫秒是未定义行为区，
  // 取整比让 `2 ** 0.5` 算出 1414.21… 更安全。
  const n = Math.min(Math.floor(failures) - 1, 20)
  return Math.round(Math.min(BACKOFF_MAX_MS, BACKOFF_MIN_MS * 2 ** n))
}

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
        schedule(backoffFor(fails))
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

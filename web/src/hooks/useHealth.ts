import { useCallback, useEffect, useRef, useState } from 'react'
import { getHealth, HttpError, OfflineError } from '../api/client'
import type { Health } from '../api/types'

const POLL_MS = 10_000

export interface HealthState {
  health: Health | null
  /** 后端连不上时的文案；`null` 表示一切正常。 */
  offline: string | null
  loading: boolean
  /** 最近一次成功读到 health 的时间戳。 */
  lastOkAt: number | null
  refresh: () => void
}

/**
 * 轮询 `/v1/health`。
 *
 * 轮询而不是只拉一次：决策部的「生效值」可能在重启后变（比如召回后端从
 * vector 掉回 keyword），而前端没有任何推送通道 —— 只能自己定期看一眼。
 *
 * 失败不抛异常：连不上后端是一个**正常的页面状态**（要能体面地显示
 * 「后端未连接」+ 重试按钮），不是要冒泡到 React 边界炸掉整棵树。
 */
export function useHealth(): HealthState {
  const [health, setHealth] = useState<Health | null>(null)
  const [offline, setOffline] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [lastOkAt, setLastOkAt] = useState<number | null>(null)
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

    const tick = async () => {
      try {
        const h = await getHealth(ctrl.signal)
        if (!alive.current) return
        setHealth(h)
        setOffline(null)
        setLastOkAt(Date.now())
      } catch (e) {
        if (!alive.current || ctrl.signal.aborted) return
        if (e instanceof OfflineError) {
          // 保留上一份 health：节点上的值变灰而不是消失，视觉上更接近
          // 「连不上了，但上次看到的是这些」。
          setOffline(e.message)
        } else if (e instanceof HttpError) {
          setOffline(`健康检查失败：${e.status} ${e.message}`)
        } else {
          setOffline('健康检查失败')
        }
      } finally {
        if (alive.current) setLoading(false)
        if (alive.current && !ctrl.signal.aborted) {
          timer = setTimeout(tick, POLL_MS)
        }
      }
    }

    void tick()
    return () => {
      ctrl.abort()
      if (timer) clearTimeout(timer)
    }
  }, [nonce])

  const refresh = useCallback(() => setNonce((n) => n + 1), [])

  return { health, offline, loading, lastOkAt, refresh }
}

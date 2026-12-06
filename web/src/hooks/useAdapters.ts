/**
 * 轮询 `/v1/adapters`。
 *
 * ## 为什么单独一个 hook 而不是塞进 health
 *
 * `/v1/health` 每 10 秒轮询一次，够用；但适配器的心跳是 30 秒，
 * 过期阈值 90 秒 —— 用 10 秒去读它，读到的是「30 秒前的快照」，
 * 而用户想确认的是「我刚起的适配器连上了吗」。
 *
 * 所以这里用 5 秒：比心跳快一倍，能在心跳刚到时立刻反映出来。
 *
 * ## 为什么失败时不抛错
 *
 * 后端没起时整个前端都进降级页了，这里再抛一个错只会让日志多一条噪音。
 * 状态用 `adapters: null` 表示「读不到」，空数组表示「真的一台都没接」——
 * 这两种必须分开，混为一谈会让「功能坏了」和「没启动」看起来一样。
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { getAdapters } from '../api/client'
import type { AdapterInfo } from '../api/types'

const POLL_MS = 5_000

export interface AdaptersState {
  /** `null` = 还没读到 / 读失败（查不到）；`[]` = 读到了，真的没有在线的。 */
  adapters: AdapterInfo[] | null
  /** 服务端下发的心跳间隔（秒）。前端不写死。 */
  heartbeatSecs: number | null
  /** 过期阈值（毫秒）。 */
  ttlMs: number | null
  loading: boolean
  refresh: () => void
}

export function useAdapters(): AdaptersState {
  const [adapters, setAdapters] = useState<AdapterInfo[] | null>(null)
  const [heartbeatSecs, setHeartbeatSecs] = useState<number | null>(null)
  const [ttlMs, setTtlMs] = useState<number | null>(null)
  const [loading, setLoading] = useState(true)
  const [tick, setTick] = useState(0)
  const aliveRef = useRef(true)

  useEffect(() => {
    aliveRef.current = true
    return () => {
      aliveRef.current = false
    }
  }, [])

  useEffect(() => {
    const ac = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined

    const run = async () => {
      try {
        const r = await getAdapters(ac.signal)
        if (!aliveRef.current) return
        setAdapters(r.adapters ?? [])
        setHeartbeatSecs(r.heartbeat_interval_secs ?? null)
        setTtlMs(r.liveness_ttl_ms ?? null)
      } catch {
        // 后端没起 / 端点 404：保持 null，不抛。
        // 但不要把它改成 [] —— 那是「真的一台都没接」，语义完全不同。
        if (!aliveRef.current) return
        setAdapters(null)
      } finally {
        if (aliveRef.current) setLoading(false)
      }
      if (aliveRef.current && !ac.signal.aborted) {
        timer = setTimeout(run, POLL_MS)
      }
    }

    void run()
    return () => {
      ac.abort()
      if (timer) clearTimeout(timer)
    }
  }, [tick])

  const refresh = useCallback(() => setTick((t) => t + 1), [])

  return { adapters, heartbeatSecs, ttlMs, loading, refresh }
}

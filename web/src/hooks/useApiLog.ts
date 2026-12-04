import { useCallback, useEffect, useState } from 'react'
import { clearApiLog, subscribeApiLog } from '../api/client'
import type { ApiLogEntry } from '../api/types'

/** 订阅前端自己的请求日志。 */
export function useApiLog(): { entries: ApiLogEntry[]; clear: () => void } {
  const [entries, setEntries] = useState<ApiLogEntry[]>([])

  useEffect(() => subscribeApiLog(setEntries), [])

  const clear = useCallback(() => clearApiLog(), [])

  return { entries, clear }
}

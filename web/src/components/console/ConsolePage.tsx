/**
 * 控制台：健康面板 + 请求日志 + 会话检查器 + 快速测试。
 */

import { useApiLog } from '../../hooks/useApiLog'
import { useJarvis } from '../../state/JarvisContext'
import { HealthPanel } from './HealthPanel'
import { LogPanel } from './LogPanel'
import { QuickTest } from './QuickTest'
import { SessionInspector } from './SessionInspector'

export function ConsolePage() {
  const { health, online, messages, activeSessionId, streaming, send, removeSession } = useJarvis()
  const { entries, clear } = useApiLog()

  return (
    <div className="h-full w-full overflow-y-auto">
      <div className="mx-auto grid max-w-[1400px] grid-cols-1 gap-4 p-5 xl:grid-cols-12">
        <div className="space-y-4 xl:col-span-7">
          <HealthPanel
            health={health.health}
            loading={health.loading}
            lastOkAt={health.lastOkAt}
            onRefresh={health.refresh}
          />
          <SessionInspector
            activeSessionId={activeSessionId}
            localMessages={messages}
            onCleared={(id) => {
              if (id === activeSessionId) void removeSession(id)
            }}
          />
          {/* `streaming` 必须传真实值：写死 false 会让按钮在一轮进行中仍可点，
              而 `send` 内部会静默丢弃第二次发送 —— 用户以为发出去了。 */}
          <QuickTest disabled={!online} streaming={streaming} onSend={(t) => void send(t)} />
        </div>

        <div className="xl:col-span-5">
          <div className="h-[560px] xl:sticky xl:top-5">
            <LogPanel entries={entries} onClear={clear} />
          </div>
        </div>
      </div>
    </div>
  )
}

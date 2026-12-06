/**
 * 应用外壳：顶部栏（部分切换 + 连接状态 + 当前模型/人格）+ 主体。
 */

import { useEffect, useState } from 'react'
import { MessageSquare, GitBranch, Terminal, SlidersHorizontal } from 'lucide-react'
import { JarvisProvider, useJarvis } from './state/JarvisContext'
import { ChatPage } from './components/chat/ChatPage'
import { FlowPage } from './components/flow/FlowPage'
import { ConsolePage } from './components/console/ConsolePage'
import { SettingsPage } from './components/settings/SettingsPage'
import { OfflineGate } from './components/OfflineGate'
import { BACKEND_URL } from './api/client'
import { ago } from './lib/format'

type Tab = 'chat' | 'flow' | 'console' | 'settings'

const TABS: Array<{ id: Tab; label: string; icon: typeof MessageSquare }> = [
  { id: 'chat', label: '对话', icon: MessageSquare },
  { id: 'flow', label: '连线图', icon: GitBranch },
  { id: 'console', label: '控制台', icon: Terminal },
  { id: 'settings', label: '设置', icon: SlidersHorizontal },
]

function Shell() {
  const { health, online, streaming } = useJarvis()
  const [tab, setTab] = useState<Tab>('flow')
  const [dismissedOffline, setDismissedOffline] = useState(false)

  const h = health.health
  const showGate = !online && !dismissedOffline && !health.loading

  // hash 跳转：连线图里的「去设置页应用 →」用它切 Tab。
  // 为什么用 hash 而不是传回调：那个链接在 Modal 深处，
  // 一层层传 onNavigate 会污染每个中间组件的 props。
  useEffect(() => {
    const applyHash = () => {
      const h2 = window.location.hash.replace(/^#/, '')
      if (h2 === 'settings' || h2 === 'chat' || h2 === 'flow' || h2 === 'console') {
        setTab(h2)
      }
    }
    applyHash()
    window.addEventListener('hashchange', applyHash)
    return () => window.removeEventListener('hashchange', applyHash)
  }, [])

  return (
    <div className="flex h-full w-full flex-col bg-bg text-ink">
      <header className="flex shrink-0 items-center justify-between gap-4 border-b border-line px-5 py-3">
        <div className="flex items-center gap-6">
          <div className="flex items-center gap-2">
            <span className="h-2 w-2 rounded-full bg-accent" />
            <span className="text-[13px] font-medium tracking-wide">Jarvis</span>
          </div>

          <nav className="flex items-center gap-1" aria-label="部分切换">
            {TABS.map((t) => {
              const Icon = t.icon
              const active = tab === t.id
              return (
                <button
                  key={t.id}
                  type="button"
                  onClick={() => setTab(t.id)}
                  aria-current={active ? 'page' : undefined}
                  className={`inline-flex items-center gap-1.5 rounded px-2.5 py-1.5 text-[12px] transition-colors ${
                    active ? 'bg-white/[0.06] text-ink' : 'text-dim hover:bg-white/[0.03] hover:text-ink'
                  }`}
                >
                  <Icon className="h-3.5 w-3.5" />
                  {t.label}
                </button>
              )
            })}
          </nav>
        </div>

        {/* 右上角：当前模型 + 人格 + 连接状态。全部来自 /v1/health。 */}
        <div className="flex items-center gap-4 text-[11px]">
          {h ? (
            <>
              <div className="hidden items-center gap-1.5 sm:flex">
                <span className="text-dim">模型</span>
                <span className="font-mono text-ink">{h.model}</span>
              </div>
              <div className="hidden items-center gap-1.5 md:flex">
                <span className="text-dim">人格</span>
                <span className="font-mono text-ink">{h.persona || 'none'}</span>
              </div>
              <div className="hidden items-center gap-1.5 lg:flex">
                <span className="text-dim">召回</span>
                <span className="font-mono text-ink">{h.recall_backend ?? '未上报'}</span>
              </div>
            </>
          ) : null}

          <div className="flex items-center gap-1.5">
            <span
              className={`h-1.5 w-1.5 rounded-full ${
                online ? 'bg-ok' : health.loading ? 'bg-warn' : 'bg-err'
              }`}
            />
            <span className="text-dim">
              {online ? '已连接' : health.loading ? '连接中' : '未连接'}
            </span>
            {online && health.lastOkAt ? (
              <span className="hidden font-mono text-[10px] text-dim/80 xl:inline">
                {ago(health.lastOkAt)}
              </span>
            ) : null}
          </div>

          {streaming ? <span className="font-mono text-[10px] text-accent">一轮进行中</span> : null}
        </div>
      </header>

      <main className="min-h-0 flex-1">
        {showGate ? (
          <OfflineGate
            message={health.offline ?? `后端未连接（${BACKEND_URL}）`}
            loading={health.loading}
            failures={health.failures}
            nextRetryMs={health.nextRetryMs}
            onRetry={() => {
              setDismissedOffline(false)
              health.refresh()
            }}
          />
        ) : tab === 'chat' ? (
          <ChatPage />
        ) : tab === 'flow' ? (
          <FlowPage />
        ) : tab === 'console' ? (
          <ConsolePage />
        ) : (
          <SettingsPage />
        )}
      </main>

      {/* 后端离线但用户已经看过降级页、点了重试还没成功时，给一条不挡路的横幅。 */}
      {!online && dismissedOffline ? (
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 border-t border-line bg-panel px-5 py-2 text-[11px]">
          <span className="text-dim">
            {health.offline ?? `后端未连接（${BACKEND_URL}）`}
            {health.nextRetryMs !== null
              ? ` · 第 ${Math.max(1, health.failures)} 次失败，${Math.max(0, Math.ceil(health.nextRetryMs / 1000))} 秒后自动重连`
              : null}
          </span>
          <div className="flex items-center gap-3">
            <button
              type="button"
              onClick={() => health.refresh()}
              className="text-accent transition-opacity hover:opacity-80"
            >
              立即重试
            </button>
            <button
              type="button"
              onClick={() => setDismissedOffline(false)}
              className="text-dim transition-colors hover:text-ink"
            >
              查看起后端的方法
            </button>
          </div>
        </div>
      ) : null}
    </div>
  )
}

/** 供离线页「先看界面」用的开关：离线页上没放这个按钮，
 *  因为离线时三个部分都没有真数据可看 —— 宁可一次说清，也不要让人
 *  点进去看到一堆空面板然后以为功能坏了。 */
function ShellWithDismiss() {
  return <Shell />
}

export default function App() {
  return (
    <JarvisProvider>
      <ShellWithDismiss />
    </JarvisProvider>
  )
}

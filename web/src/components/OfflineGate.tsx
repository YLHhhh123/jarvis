/**
 * 后端没起时的降级页面。
 *
 * 要求：不要白屏、不要报错堆栈。显示「后端未连接（http://127.0.0.1:8787）」
 * + 重试按钮。同时把怎么起后端直接写在页面上 —— 用户看到这句话的下一分钟
 * 就该能自己解决。
 */

import { RefreshCw, Terminal } from 'lucide-react'

export function OfflineGate({
  message,
  loading,
  failures,
  nextRetryMs,
  onRetry,
}: {
  message: string
  loading: boolean
  /** 连续失败次数（0 = 第一次就失败）。 */
  failures: number
  /** 距下次自动重试还有多少毫秒；`null` = 正在请求中。 */
  nextRetryMs: number | null
  onRetry: () => void
}) {
  return (
    <div className="flex h-full w-full items-center justify-center px-6">
      <div className="w-full max-w-lg">
        <div className="flex items-center gap-2.5">
          <span className="h-2 w-2 rounded-full bg-err" />
          <h1 className="text-[15px] font-medium text-ink">{message}</h1>
        </div>

        <p className="mt-3 text-[12px] leading-relaxed text-dim">
          界面本身是好的，只是连不上后端。三个部分都依赖它：连线图上的模型名、人格、召回后端都来自
          <span className="mx-1 font-mono text-ink/80">/v1/health</span>，对话走
          <span className="mx-1 font-mono text-ink/80">/v1/chat/completions</span>。
        </p>

        <div className="mt-4 rounded-lg border border-line bg-panel">
          <div className="flex items-center gap-2 border-b border-line px-4 py-2.5 text-[11px] text-dim">
            <Terminal className="h-3.5 w-3.5" />
            起后端
          </div>
          <pre className="overflow-x-auto px-4 py-3 font-mono text-[12px] leading-relaxed text-ink">
{`cd A:\\DSH\\nexus
.\\target-msvc\\x86_64-pc-windows-msvc\\debug\\jarvis.exe serve --bind 127.0.0.1:8787`}
          </pre>
        </div>

        <div className="mt-4 flex flex-wrap items-center gap-3">
          <button
            type="button"
            onClick={onRetry}
            disabled={loading}
            className="inline-flex items-center gap-1.5 rounded border border-accent/50 bg-accent/10 px-3 py-1.5 text-[12px] text-accent transition-colors hover:bg-accent/20 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            {loading ? '重试中' : '立即重试'}
          </button>
          <span className="font-mono text-[11px] text-dim">
            {loading
              ? '正在连接…'
              : nextRetryMs !== null
                ? `自动重连：第 ${Math.max(1, failures)} 次失败，${Math.max(0, Math.ceil(nextRetryMs / 1000))} 秒后重试`
                : '起好之后页面会自己接上'}
          </span>
        </div>

        <p className="mt-5 text-[11px] leading-relaxed text-dim">
          后端没起时页面上不会有任何假数据 —— 连线图不会显示模型名，对话框会禁用。
          重试间隔按 1 → 2 → 4 → 8 → 16 → 30 秒退避，接上之后立刻回到 10 秒一次。
        </p>
      </div>
    </div>
  )
}

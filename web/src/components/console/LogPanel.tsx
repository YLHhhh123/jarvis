/**
 * 实时日志：前端自己的请求日志。
 *
 * 后端没有日志 API —— 这页记录的是前端发出的**每一次** API 调用：
 * 时间 / 方法 / 路径 / 状态码 / 耗时。健康检查轮询不进日志（否则 10 秒一条，
 * 真请求会被淹没）。
 */

import { Trash2 } from 'lucide-react'
import type { ApiLogEntry } from '../../api/types'
import { clock, duration } from '../../lib/format'

function statusClass(status: number): string {
  if (status === 0) return 'text-err'
  if (status < 300) return 'text-ok'
  if (status < 400) return 'text-warn'
  return 'text-err'
}

export function LogPanel({ entries, onClear }: { entries: ApiLogEntry[]; onClear: () => void }) {
  return (
    <section className="flex min-h-0 flex-col rounded-lg border border-line bg-panel">
      <header className="flex items-center justify-between border-b border-line px-4 py-3">
        <div className="flex items-center gap-2">
          <h2 className="text-[12px] font-medium text-ink">请求日志</h2>
          <span className="font-mono text-[10px] text-dim">{entries.length} 条</span>
        </div>
        <div className="flex items-center gap-3">
          <span className="hidden text-[10px] text-dim sm:inline">前端观测 · 后端无日志接口</span>
          <button
            type="button"
            onClick={onClear}
            aria-label="清空日志"
            className="rounded p-1 text-dim transition-colors hover:bg-white/[0.04] hover:text-ink"
          >
            <Trash2 className="h-3.5 w-3.5" />
          </button>
        </div>
      </header>

      {entries.length === 0 ? (
        <div className="px-4 py-8 text-center text-[12px] text-dim">还没有请求记录</div>
      ) : (
        <div className="min-h-0 flex-1 overflow-auto">
          <table className="w-full min-w-[520px] text-left">
            <thead className="sticky top-0 bg-panel">
              <tr className="border-b border-line text-[10px] text-dim">
                <th className="px-4 py-2 font-normal">时间</th>
                <th className="px-4 py-2 font-normal">方法</th>
                <th className="px-4 py-2 font-normal">路径</th>
                <th className="px-4 py-2 font-normal">状态</th>
                <th className="px-4 py-2 font-normal">耗时</th>
                <th className="px-4 py-2 font-normal">备注</th>
              </tr>
            </thead>
            <tbody>
              {entries.map((e) => (
                <tr key={e.id} className="border-b border-line last:border-b-0">
                  <td className="whitespace-nowrap px-4 py-1.5 font-mono text-[11px] text-dim">
                    {clock(e.at)}
                  </td>
                  <td className="whitespace-nowrap px-4 py-1.5 font-mono text-[11px] text-ink/80">
                    {e.method}
                  </td>
                  <td className="max-w-[16rem] truncate px-4 py-1.5 font-mono text-[11px] text-ink" title={e.path}>
                    {e.path}
                  </td>
                  <td className={`whitespace-nowrap px-4 py-1.5 font-mono text-[11px] ${statusClass(e.status)}`}>
                    {e.status === 0 ? 'ERR' : e.status}
                  </td>
                  <td className="whitespace-nowrap px-4 py-1.5 font-mono text-[11px] text-dim">
                    {duration(e.elapsedMs)}
                  </td>
                  <td className="max-w-[14rem] truncate px-4 py-1.5 text-[11px] text-dim" title={e.note}>
                    {e.note ?? ''}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}

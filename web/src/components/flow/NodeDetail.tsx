/**
 * 节点详情面板：这一层装了什么、每个插件的加载状态、以及状态是从哪来的。
 *
 * 面板不「假装知道」：每一行都标了依据。适配器层的状态后端查不到，
 * 就明写「后端不回报」，而不是编一个「已启用」。
 */

import { X } from 'lucide-react'
import type { AdapterInfo, Health } from '../../api/types'
import { LAYERS, pluginsFor, statsFor, type NodeId, type PluginRow } from './layerData'

const STATE_TEXT: Record<PluginRow['state'], { label: string; cls: string; dot: string }> = {
  active: { label: '生效', cls: 'text-ok', dot: 'bg-ok' },
  standby: { label: '待机', cls: 'text-warn', dot: 'bg-warn' },
  off: { label: '关闭', cls: 'text-dim', dot: 'bg-dim/50' },
  unknown: { label: '未上报', cls: 'text-dim', dot: 'bg-dim/40' },
}

export function NodeDetail({
  node,
  health,
  adapters,
  onClose,
}: {
  node: NodeId
  health: Health | null
  /** 在线适配器。
ull = 还没读到。 */
  adapters: AdapterInfo[] | null
  onClose: () => void
}) {
  const layer = LAYERS[node]
  const plugins = pluginsFor(node, health, adapters)
  const stats = statsFor(node, health, adapters)

  return (
    <aside className="flex h-full w-full flex-col border-t border-line bg-panel lg:w-[380px] lg:border-l lg:border-t-0">
      <header className="flex items-start justify-between gap-3 border-b border-line px-5 py-4">
        <div>
          <h2 className="text-[13px] font-medium text-ink">{layer.title}</h2>
          <p className="mt-0.5 text-[11px] text-dim">{layer.subtitle}</p>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="关闭详情"
          className="rounded p-1 text-dim transition-colors hover:bg-white/[0.04] hover:text-ink"
        >
          <X className="h-4 w-4" />
        </button>
      </header>

      <div className="flex-1 overflow-y-auto">
        <section className="border-b border-line px-5 py-4">
          <h3 className="text-[11px] text-dim">节点状态</h3>
          <dl className="mt-2.5 space-y-2">
            {stats.map((s) => (
              <div key={s.key} className="flex items-baseline justify-between gap-3 text-[12px]">
                <dt className="shrink-0 text-dim">{s.key}</dt>
                <dd className="truncate text-right font-mono text-ink" title={s.value}>
                  {s.value}
                  {s.source === 'missing' ? (
                    <span className="ml-1.5 text-[10px] text-dim">后端未回报</span>
                  ) : null}
                </dd>
              </div>
            ))}
          </dl>
        </section>

        <section className="px-5 py-4">
          <div className="flex items-baseline justify-between">
            <h3 className="text-[11px] text-dim">
              {node === 'adapter' ? '平台插件（5）' : node === 'brain' ? '大脑插件（8）' : '执行后端（2）'}
            </h3>
            <span className="font-mono text-[10px] text-dim">加载状态</span>
          </div>

          <ul className="mt-3 space-y-2.5">
            {plugins.map((p) => {
              const st = STATE_TEXT[p.state]
              return (
                <li key={p.id} className="rounded border border-line px-3 py-2.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-[12px] text-ink">{p.id}</span>
                    <span className={`inline-flex items-center gap-1.5 text-[11px] ${st.cls}`}>
                      <span className={`h-1.5 w-1.5 rounded-full ${st.dot}`} />
                      {st.label}
                    </span>
                  </div>
                  <div className="mt-1 text-[11px] text-dim">{p.role}</div>
                  <div className="mt-1.5 border-t border-line pt-1.5 text-[10px] text-dim/90">
                    依据：{p.basis}
                  </div>
                </li>
              )
            })}
          </ul>
        </section>
      </div>

      <footer className="border-t border-line px-5 py-3 text-[10px] leading-relaxed text-dim">
        本面板只读。要改配置去「设置」，热生效的字段立即生效，其余标了「需重启」。
      </footer>
    </aside>
  )
}

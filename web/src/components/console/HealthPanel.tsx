/**
 * 健康面板：`/v1/health` 的全部字段，标注「生效值 vs 后端未回报」。
 *
 * 关于「配置值 vs 生效值」：后端的 `recall_limit` / `recall_backend` /
 * `exec_max_concurrent` 在契约上就写明了是**生效值**（装配期实测），
 * 所以这三个字段标「生效值」。其余字段（model / persona / version）是
 * 配置直读，标「配置值」。前端拿不到配置值本身 —— 后端没有返回它的接口，
 * 面板上如实写「未提供」，而不是留空让人猜。
 */

import { RefreshCw } from 'lucide-react'
import type { Health } from '../../api/types'
import { ago } from '../../lib/format'

export interface Row {
  key: string
  value: string
  origin: '生效值' | '配置值'
  /** 配置值前端拿不到时，如实说明。 */
  configNote: string
}

/**
 * 把一份 health 摊平成面板上的键值行。
 *
 * 导出是为了能被测试：这里决定「哪些字段显示、缺了怎么写」。
 * 最容易写坏的一点是**缺值不能显示成 0 或空**——
 * 「未上报」与「真的是 0」在运维眼里是两件事。
 */
export function rowsOf(h: Health): Row[] {
  const rows: Row[] = [
    {
      key: 'ok',
      value: String(h.ok),
      origin: '生效值',
      configNote: '健康检查结论，无对应配置项',
    },
    {
      key: 'version',
      value: h.version,
      origin: '配置值',
      configNote: '编译期 CARGO_PKG_VERSION',
    },
    {
      key: 'model',
      value: h.model,
      origin: '配置值',
      configNote: 'jarvis.toml → [llm].model',
    },
    {
      key: 'persona',
      value: h.persona || '（空）',
      origin: '配置值',
      configNote: 'jarvis.toml → [persona].default_persona_id',
    },
  ]

  if (h.recall_limit !== undefined) {
    rows.push({
      key: 'recall_limit',
      value: String(h.recall_limit),
      origin: '生效值',
      configNote: '配置值 [memory].top_k 未由接口提供',
    })
  } else {
    rows.push({ key: 'recall_limit', value: '未上报', origin: '生效值', configNote: '后端没测出来' })
  }

  if (h.recall_backend !== undefined) {
    rows.push({
      key: 'recall_backend',
      value: h.recall_backend,
      origin: '生效值',
      configNote:
        h.recall_backend === 'vector'
          ? '语义检索已生效'
          : '向量检索未启用，正在走关键词降级路径',
    })
  } else {
    rows.push({ key: 'recall_backend', value: '未上报', origin: '生效值', configNote: '后端没测出来' })
  }

  if (h.exec_max_concurrent !== undefined) {
    rows.push({
      key: 'exec_max_concurrent',
      value: String(h.exec_max_concurrent),
      origin: '生效值',
      configNote: '配置值 [exec].max_concurrent 未由接口提供',
    })
  } else {
    rows.push({
      key: 'exec_max_concurrent',
      value: '未上报',
      origin: '生效值',
      configNote: '后端没测出来',
    })
  }

  if (h.exec_shells !== undefined && h.exec_shells.length > 0) {
    rows.push({
      key: 'exec_shells',
      value: h.exec_shells.join(' · '),
      origin: '生效值',
      configNote: '执行部握手 Ready.capabilities.shells 自报',
    })
  } else {
    rows.push({
      key: 'exec_shells',
      value: '未上报',
      origin: '生效值',
      configNote: '执行部没连上（握手未完成）',
    })
  }

  if (h.team !== undefined) {
    rows.push({ key: 'team', value: h.team, origin: '生效值', configNote: 'jarvis.toml → [team]' })
  } else {
    rows.push({ key: 'team', value: '未启用', origin: '生效值', configNote: 'health 无 team 键' })
  }

  return rows
}

export function HealthPanel({
  health,
  loading,
  lastOkAt,
  onRefresh,
}: {
  health: Health | null
  loading: boolean
  lastOkAt: number | null
  onRefresh: () => void
}) {
  return (
    <section className="rounded-lg border border-line bg-panel">
      <header className="flex items-center justify-between border-b border-line px-4 py-3">
        <div className="flex items-center gap-2">
          <h2 className="text-[12px] font-medium text-ink">健康</h2>
          <span className="font-mono text-[10px] text-dim">GET /v1/health</span>
        </div>
        <div className="flex items-center gap-3">
          {lastOkAt ? <span className="font-mono text-[10px] text-dim">{ago(lastOkAt)}</span> : null}
          <button
            type="button"
            onClick={onRefresh}
            aria-label="刷新健康信息"
            className="rounded p-1 text-dim transition-colors hover:bg-white/[0.04] hover:text-ink"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          </button>
        </div>
      </header>

      {health ? (
        <div className="overflow-x-auto">
          <table className="w-full text-left">
            <thead>
              <tr className="border-b border-line text-[10px] text-dim">
                <th className="px-4 py-2 font-normal">字段</th>
                <th className="px-4 py-2 font-normal">值</th>
                <th className="px-4 py-2 font-normal">口径</th>
                <th className="px-4 py-2 font-normal">说明</th>
              </tr>
            </thead>
            <tbody>
              {rowsOf(health).map((r) => (
                <tr key={r.key} className="border-b border-line last:border-b-0">
                  <td className="whitespace-nowrap px-4 py-2 font-mono text-[11px] text-dim">{r.key}</td>
                  <td className="px-4 py-2 font-mono text-[12px] text-ink">{r.value}</td>
                  <td className="whitespace-nowrap px-4 py-2">
                    <span
                      className={`rounded border px-1.5 py-0.5 text-[10px] ${
                        r.origin === '生效值'
                          ? 'border-accent/40 text-accent'
                          : 'border-line2 text-dim'
                      }`}
                    >
                      {r.origin}
                    </span>
                  </td>
                  <td className="px-4 py-2 text-[11px] text-dim">{r.configNote}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="px-4 py-8 text-center text-[12px] text-dim">
          {loading ? '读取中…' : '后端未连接，健康信息为空'}
        </div>
      )}
    </section>
  )
}

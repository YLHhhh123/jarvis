/**
 * 阶段时间线：`Accept → Plan → Queue → Run → Verify → Done`。
 *
 * 阶段名来自 `jarvis-proto/src/stage.rs` 的 `TaskStage`（`as_str()` 分别是
 * `AcceptStage` / `PlanStage` / …）。后端没有阶段推送通道，所以这里的时间
 * 是**前端观测到的里程碑时间**，不是执行部上报的阶段事件 —— 界面上标了
 * 「前端观测」，不冒充后端事实。
 */

import { STAGES, type Turn } from '../../state/JarvisContext'
import { clock, duration } from '../../lib/format'

export function StageTimeline({ turn }: { turn: Turn | null }) {
  if (!turn) {
    return (
      <div className="border-t border-line px-5 py-4">
        <div className="text-[11px] text-dim">
          阶段时间线 · 还没有对话。发一条消息后这里会显示
          <span className="ml-1 font-mono text-ink/70">
            Accept → Plan → Queue → Run → Verify → Done
          </span>
        </div>
      </div>
    )
  }

  const currentIndex = turn.stage ? STAGES.findIndex((s) => s.id === turn.stage) : -1
  const total = turn.finishedAt ? turn.finishedAt - turn.startedAt : null

  return (
    <div className="border-t border-line px-5 py-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 text-[11px] text-dim">
          <span>阶段时间线</span>
          <span className="font-mono text-[10px] text-dim/80">jarvis-proto · TaskStage</span>
        </div>
        <div className="flex items-center gap-3 font-mono text-[11px] text-dim">
          {turn.frames > 0 ? <span>{turn.frames} 帧</span> : null}
          {total !== null ? <span className="text-ink">{duration(total)}</span> : <span>进行中</span>}
          {turn.error ? <span className="text-err">{turn.error}</span> : null}
        </div>
      </div>

      <ol className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
        {STAGES.map((s, i) => {
          const at = turn.stageAt[s.id]
          const reached = at !== undefined
          const isCurrent = i === currentIndex && turn.finishedAt === null
          const prev = i > 0 ? turn.stageAt[STAGES[i - 1].id] : turn.startedAt
          const delta = reached && prev !== undefined ? at - prev : null
          return (
            <li
              key={s.id}
              className={`rounded border px-3 py-2 ${
                isCurrent ? 'border-accent/50 bg-accent/[0.04]' : reached ? 'border-line2' : 'border-line'
              }`}
            >
              <div className="flex items-center gap-2">
                <span
                  className={`inline-block h-1.5 w-1.5 rounded-full ${
                    isCurrent ? 'stage-dot bg-accent' : reached ? 'bg-ok' : 'bg-dim/30'
                  }`}
                />
                <span className={`text-[12px] ${reached ? 'text-ink' : 'text-dim'}`}>{s.label}</span>
              </div>
              <div className="mt-1 truncate font-mono text-[10px] text-dim">{s.proto}</div>
              <div className="mt-0.5 font-mono text-[10px] text-dim/80">
                {reached ? (delta === null ? clock(at) : `+${duration(delta)}`) : '—'}
              </div>
            </li>
          )
        })}
      </ol>

      <div className="mt-2 truncate text-[10px] text-dim">
        本轮输入：<span className="font-mono text-ink/70">{turn.text}</span>
      </div>
    </div>
  )
}

/**
 * 阶段时间线：`Accept → Plan → Queue → Run → Verify → Done`。
 *
 * 阶段名来自 `jarvis-proto/src/stage.rs` 的 `TaskStage`（`as_str()` 分别是
 * `AcceptStage` / `PlanStage` / …）。
 *
 * 两种数据来源，界面上必须能分开看：
 *
 * * **后端事实**（`turn.backendStages` 非空）：执行部逐帧上报的
 *   `TaskStage` + `StageStatus` + `elapsed_ms`，由 SSE 收尾帧的
 *   `jarvis.stages` 带回来。每一格显示后端给的标签 / 状态 / 耗时。
 * * **前端观测**（`backendStages` 为空）：纯对话轮次执行部根本没参与，
 *   没有任何阶段可报。此时时间线是「传输层里程碑」（响应头到达 = plan、
 *   首帧 = queue…），它**不是**执行部的阶段，界面标「前端观测」。
 *
 * 这条区分不是洁癖：把猜测画成事实会让「阶段时间线」失去诊断价值 ——
 * 用户看到「执行 0ms」会以为任务秒完成，而真相是那一轮根本没下发任务。
 */

import { STAGES, type Turn } from '../../state/JarvisContext'
import { clock, duration } from '../../lib/format'
import type { StageReport } from '../../api/types'

/** 后端阶段状态 → 展示样式。 */
const STATUS_TEXT: Record<StageReport['status'], { label: string; dot: string; text: string }> = {
  running: { label: '进行中', dot: 'bg-accent', text: 'text-ink' },
  ok: { label: '完成', dot: 'bg-ok', text: 'text-ink' },
  failed: { label: '失败', dot: 'bg-err', text: 'text-err' },
  stopped: { label: '中止', dot: 'bg-warn', text: 'text-warn' },
  skipped: { label: '跳过', dot: 'bg-dim/40', text: 'text-dim' },
}

/** `AcceptStage` → `accept`。未知名字返回 `null`（如实显示「前端不认识」）。 */
function stageIdOf(proto: string): string | null {
  const hit = STAGES.find((s) => s.proto === proto)
  return hit ? hit.id : null
}

/**
 * 一个阶段在执行部那边的**最终**状态。
 *
 * 同一个阶段可能报多帧（`RunStage` 先 `running` 再 `ok`）。
 * `find` 会拿到第一帧 —— 也就是「进行中」那个中间态，
 * 于是时间线上会永远停在「执行 · 进行中」，而这一轮明明已经成功结束了。
 *
 * 规则：**同名的最后一条**才是终态；全部都是 `running`（一轮没跑完就断了）
 * 时才显示「进行中」。状态优先级不参与判断 —— 后报的覆盖先报的，
 * 这正是协议帧的语义。
 */
function finalReportOf(reports: StageReport[], proto: string): StageReport | null {
  let hit: StageReport | null = null
  for (const r of reports) {
    if (r.stage === proto) hit = r
  }
  return hit
}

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

  const hasBackend = turn.backendStages.length > 0
  const currentIndex = turn.stage ? STAGES.findIndex((s) => s.id === turn.stage) : -1
  const total = turn.finishedAt ? turn.finishedAt - turn.startedAt : null

  return (
    <div className="border-t border-line px-5 py-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 text-[11px] text-dim">
          <span>阶段时间线</span>
          <span className="font-mono text-[10px] text-dim/80">jarvis-proto · TaskStage</span>
          {/* 数据来源必须写在标题旁边，而不是藏在说明里。 */}
          <span
            className={`rounded border px-1.5 py-0.5 text-[10px] ${
              hasBackend ? 'border-accent/40 text-accent' : 'border-line2 text-dim'
            }`}
            title={
              hasBackend
                ? '执行部逐帧上报的真实阶段（SSE 收尾帧 jarvis.stages）'
                : '这一轮没有走执行部，后端没有阶段可报；下面是前端从 HTTP/SSE 里程碑推断的顺序'
            }
          >
            {hasBackend ? '执行部上报' : '前端观测'}
          </span>
        </div>
        <div className="flex items-center gap-3 font-mono text-[11px] text-dim">
          {turn.frames > 0 ? <span>{turn.frames} 帧</span> : null}
          {turn.executed !== null ? (
            <span className={turn.executed ? 'text-accent' : 'text-dim'}>
              {turn.executed ? '已下发任务' : '未下发任务'}
            </span>
          ) : null}
          {turn.elapsedMs !== null ? <span>后端耗时 {duration(turn.elapsedMs)}</span> : null}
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

          // 后端事实优先：这一格在执行部那边真的报了状态，就显示它的终态。
          const report = finalReportOf(turn.backendStages, s.proto)
          const st = report ? STATUS_TEXT[report.status] : null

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
                    st ? st.dot : isCurrent ? 'stage-dot bg-accent' : reached ? 'bg-ok' : 'bg-dim/30'
                  }`}
                />
                <span className={`text-[12px] ${st ? st.text : reached ? 'text-ink' : 'text-dim'}`}>
                  {s.label}
                </span>
              </div>
              <div className="mt-1 truncate font-mono text-[10px] text-dim">{s.proto}</div>
              <div className="mt-0.5 font-mono text-[10px] text-dim/80">
                {report ? (
                  <span className={st?.text}>
                    {st?.label} · {duration(report.elapsed_ms)}
                  </span>
                ) : reached ? (
                  delta === null ? clock(at) : `+${duration(delta)}`
                ) : (
                  '—'
                )}
              </div>
              {report?.detail ? (
                <div className="mt-0.5 truncate text-[10px] text-dim" title={report.detail}>
                  {report.detail}
                </div>
              ) : null}
            </li>
          )
        })}
      </ol>

      {/* 后端报了但前端不认识的名字：如实列出来，而不是悄悄丢掉。 */}
      {turn.backendStages.some((r) => stageIdOf(r.stage) === null) ? (
        <div className="mt-2 text-[10px] text-warn">
          后端报了前端不认识的阶段：
          <span className="ml-1 font-mono">
            {turn.backendStages
              .filter((r) => stageIdOf(r.stage) === null)
              .map((r) => r.stage)
              .join(' / ')}
          </span>
        </div>
      ) : null}

      <div className="mt-2 truncate text-[10px] text-dim">
        本轮输入：<span className="font-mono text-ink/70">{turn.text}</span>
      </div>
    </div>
  )
}

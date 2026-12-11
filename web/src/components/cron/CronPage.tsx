/**
 * 定时任务（cron）管理页。
 *
 * ## 这个页面要回答的四个问题
 *
 * 1. **我有哪些任务、什么时候跑** —— 列表给出名字、人话描述（`description`）、
 *    规范化表达式（`schedule`）与下次执行时间（`next_run_at`）。
 * 2. **上次跑成了什么** —— `last_status` + `last_result`（后端截断到 200 字）。
 * 3. **这个任务为什么不跑了** —— `disabled_reason`。它**必须显眼**：连续失败
 *    达阈值后后端会自动禁用，而「为什么停」与「上次跑出了什么」是两件事，
 *    后者重新跑一次就被覆盖，前者不该被覆盖掉。
 * 4. **我现在能不能让它跑一次** —— 「立刻跑一次」走 `POST /run`，结果显示
 *    status / result / elapsed_ms。
 *
 * ## 为什么 503 不能显示成「加载失败」
 *
 * 调度器没启用时**所有**端点都回 503。那不是一个故障，是一个正常的页面状态：
 * 去 `jarvis.toml` 里打开 `[cron] enabled = true` 重启即可。把它渲染成
 * 「加载失败」，用户会以为功能坏了，然后去查一个根本不存在的问题。
 *
 * ## 为什么表单错误原样显示
 *
 * 表达式写错时后端的错误信息里**已经列出了支持的四种写法**，那是契约的一部分
 * （模型也会转述它）。前端自己翻译一份，迟早和后端漂移成两种说法。
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { Loader2, Pencil, Play, Plus, RefreshCw, Trash2, TriangleAlert } from 'lucide-react'

import {
  createCronJob,
  deleteCronJob,
  getCronJobs,
  HttpError,
  isCronDisabled,
  OfflineError,
  patchCronJob,
  runCronJob,
} from '../../api/client'
import type {
  CronCreateBody,
  CronJob,
  CronPatchBody,
  CronRunResult,
  CronRunStatus,
} from '../../api/types'
import { duration } from '../../lib/format'

// ---------------------------------------------------------------------------
// 静态文案
// ---------------------------------------------------------------------------

/**
 * 四种表达式写法。
 *
 * 导出是为了能被测试：这四条提示是用户写错表达式时**唯一**的参考，
 * 少一条就少一种他能自己救回来的写法。
 */
export const SCHEDULE_HINTS: Array<{ expr: string; label: string; note: string }> = [
  {
    expr: 'every:30m',
    label: '固定间隔',
    note: '单位 s / m / h / d。例：every:90s、every:2h、every:1d（0 会变成死循环）',
  },
  {
    expr: 'daily:09:30',
    label: '每天',
    note: '本地时区的 09:30，不是 UTC',
  },
  {
    expr: 'weekly:mon,wed,fri@09:00',
    label: '每周某几天',
    note: '星期认 mon/tue/wed/thu/fri/sat/sun（三字母前缀或全名）',
  },
  {
    expr: 'monthly:15@09:00',
    label: '每月某天',
    note: '1~31；超过当月天数会收敛到当月最后一天',
  },
]

/** 状态 → 标签 + 颜色类。`skipped` 刻意不用红色 —— 那不是失败。 */
const STATUS: Record<CronRunStatus, { label: string; text: string; border: string; bg: string }> =
  {
    ok: { label: '成功', text: 'text-ok', border: 'border-ok/30', bg: 'bg-ok/[0.05]' },
    failed: { label: '失败', text: 'text-err', border: 'border-err/30', bg: 'bg-err/[0.05]' },
    skipped: { label: '跳过', text: 'text-warn', border: 'border-warn/30', bg: 'bg-warn/[0.05]' },
  }

/** 后端可能回一个前端不认识的状态串（如老版本/将来新增），不能渲染成空白。 */
const UNKNOWN_STATUS = {
  label: '未知',
  text: 'text-dim',
  border: 'border-line2',
  bg: 'bg-bg',
}

/** 取状态样式；不认识的串退回「未知」而不是崩掉。 */
export function statusStyle(status: string | null | undefined) {
  if (!status) return null
  return STATUS[status as CronRunStatus] ?? UNKNOWN_STATUS
}

/** 统一把异常压成一句给用户看的话。 */
function errText(e: unknown): string {
  if (e instanceof HttpError) return `${e.status} ${e.message}`
  if (e instanceof Error) return e.message
  return String(e)
}

// ---------------------------------------------------------------------------
// 表单
// ---------------------------------------------------------------------------

interface FormState {
  mode: 'create' | 'edit'
  /** 编辑时才有。 */
  id: string | null
  name: string
  schedule: string
  prompt: string
  enabled: boolean
}

const EMPTY_FORM: FormState = {
  mode: 'create',
  id: null,
  name: '',
  schedule: '',
  prompt: '',
  enabled: true,
}

/** 一条任务的「手动执行」面板状态。 */
type RunState =
  | { kind: 'running' }
  | { kind: 'done'; result: CronRunResult }
  | { kind: 'error'; text: string }

// ---------------------------------------------------------------------------
// 页面
// ---------------------------------------------------------------------------

export function CronPage() {
  const [jobs, setJobs] = useState<CronJob[]>([])
  const [storedAt, setStoredAt] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  /** 调度器没启用（503）。它是一个页面状态，不是错误。 */
  const [disabled, setDisabled] = useState(false)
  const [disabledMessage, setDisabledMessage] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const [form, setForm] = useState<FormState | null>(null)
  const [formError, setFormError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)

  /** 正在做写操作（启用/停用/删除）的那条任务 id。 */
  const [busyId, setBusyId] = useState<string | null>(null)
  /** 等二次确认删除的那条任务 id。 */
  const [confirmId, setConfirmId] = useState<string | null>(null)
  /** 手动执行的面板状态，按任务 id 存。 */
  const [runs, setRuns] = useState<Record<string, RunState>>({})

  const alive = useRef(true)
  const runControllers = useRef(new Set<AbortController>())

  useEffect(() => {
    alive.current = true
    const controllers = runControllers.current
    return () => {
      alive.current = false
      // 手动执行一轮最长能到 job_timeout（默认 180 秒）。卸载时掐掉，
      // 否则慢响应回来会往已卸载的组件写 state。
      controllers.forEach((c) => c.abort())
      controllers.clear()
    }
  }, [])

  const load = useCallback(async () => {
    setRefreshing(true)
    try {
      const r = await getCronJobs()
      if (!alive.current) return
      setJobs(r.jobs ?? [])
      setStoredAt(r.stored_at ?? null)
      setDisabled(false)
      setDisabledMessage(null)
      setError(null)
    } catch (e) {
      if (!alive.current) return
      if (isCronDisabled(e)) {
        // 调度器没启用：清空列表并给出「怎么打开」，**不**显示成加载失败。
        setJobs([])
        setDisabled(true)
        setDisabledMessage(e instanceof HttpError ? e.message : '定时任务未启用')
        setError(null)
        return
      }
      if (e instanceof OfflineError) {
        setError(e.message)
      } else {
        // 读失败时保留上一份列表：界面闪成空白比「带着旧数据 + 一条错误」更难用。
        setError(errText(e))
      }
    } finally {
      if (alive.current) {
        setLoading(false)
        setRefreshing(false)
      }
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  // ------------------------------------------------------------------ //
  // 写操作
  // ------------------------------------------------------------------ //

  const submit = useCallback(async () => {
    if (!form) return
    setSaving(true)
    setFormError(null)
    try {
      if (form.mode === 'create' || !form.id) {
        const body: CronCreateBody = {
          name: form.name,
          schedule: form.schedule,
          prompt: form.prompt,
          enabled: form.enabled,
        }
        const r = await createCronJob(body)
        if (!alive.current) return
        setForm(null)
        setNotice(`已新建「${r.job.name}」，下次执行 ${r.job.next_run_at}`)
      } else {
        // 只发改动过的字段：后端的 PATCH 是「缺省 = 不动」，把没改的也发过去
        // 等于把旧值写回去 —— 万一中间有人改了别的，两边会互相覆盖。
        const orig = jobs.find((j) => j.id === form.id)
        const patch: CronPatchBody = {}
        if (!orig || orig.name !== form.name) patch.name = form.name
        if (!orig || orig.schedule !== form.schedule) patch.schedule = form.schedule
        if (!orig || orig.prompt !== form.prompt) patch.prompt = form.prompt
        if (!orig || orig.enabled !== form.enabled) patch.enabled = form.enabled
        if (Object.keys(patch).length === 0) {
          setForm(null)
          return
        }
        const r = await patchCronJob(form.id, patch)
        if (!alive.current) return
        setForm(null)
        setNotice(`已保存「${r.job.name}」，下次执行 ${r.job.next_run_at}`)
      }
      await load()
    } catch (e) {
      if (!alive.current) return
      // 原样显示：后端已经列出了支持的写法，自己翻译只会和它漂移。
      setFormError(errText(e))
    } finally {
      if (alive.current) setSaving(false)
    }
  }, [form, jobs, load])

  const toggle = useCallback(
    async (job: CronJob) => {
      setBusyId(job.id)
      setError(null)
      try {
        const r = await patchCronJob(job.id, { enabled: !job.enabled })
        if (!alive.current) return
        setNotice(r.job.enabled ? `已启用「${r.job.name}」` : `已停用「${r.job.name}」`)
        await load()
      } catch (e) {
        if (!alive.current) return
        setError(errText(e))
      } finally {
        if (alive.current) setBusyId(null)
      }
    },
    [load],
  )

  const remove = useCallback(
    async (job: CronJob) => {
      setBusyId(job.id)
      setError(null)
      try {
        const r = await deleteCronJob(job.id)
        if (!alive.current) return
        setConfirmId(null)
        setRuns((prev) => {
          const next = { ...prev }
          delete next[job.id]
          return next
        })
        setNotice(`已删除「${r.deleted?.name ?? job.name}」`)
        await load()
      } catch (e) {
        if (!alive.current) return
        setError(errText(e))
      } finally {
        if (alive.current) setBusyId(null)
      }
    },
    [load],
  )

  const run = useCallback(
    async (job: CronJob) => {
      const ctrl = new AbortController()
      runControllers.current.add(ctrl)
      setRuns((prev) => ({ ...prev, [job.id]: { kind: 'running' } }))
      try {
        const result = await runCronJob(job.id, ctrl.signal)
        if (!alive.current) return
        setRuns((prev) => ({ ...prev, [job.id]: { kind: 'done', result } }))
        // 手动跑会改 last_* / consecutive_failures / next_run_*，列表要跟着真值走。
        await load()
      } catch (e) {
        if (!alive.current || ctrl.signal.aborted) return
        setRuns((prev) => ({ ...prev, [job.id]: { kind: 'error', text: errText(e) } }))
      } finally {
        runControllers.current.delete(ctrl)
      }
    },
    [load],
  )

  const openCreate = useCallback(() => {
    setFormError(null)
    setForm({ ...EMPTY_FORM })
  }, [])

  const openEdit = useCallback((job: CronJob) => {
    setFormError(null)
    setForm({
      mode: 'edit',
      id: job.id,
      name: job.name,
      schedule: job.schedule,
      prompt: job.prompt,
      enabled: job.enabled,
    })
  }, [])

  // ------------------------------------------------------------------ //
  // 渲染
  // ------------------------------------------------------------------ //

  const enabledCount = jobs.filter((j) => j.enabled).length

  return (
    <div className="h-full w-full overflow-y-auto">
      <div className="mx-auto max-w-[1100px] space-y-4 p-5">
        <header className="flex flex-wrap items-center gap-3">
          <h1 className="text-[13px] font-medium text-ink">定时任务</h1>
          <span className="font-mono text-[10px] text-dim">GET /v1/cron</span>
          {!disabled ? (
            <span className="font-mono text-[11px] text-dim">
              {jobs.length} 个任务 · {enabledCount} 个启用中
            </span>
          ) : null}
          {storedAt && !disabled ? (
            <span className="hidden font-mono text-[10px] text-dim/80 lg:inline" title="任务文件">
              {storedAt}
            </span>
          ) : null}
          <div className="flex-1" />
          <button
            type="button"
            onClick={() => void load()}
            disabled={refreshing}
            aria-label="刷新任务列表"
            className="inline-flex items-center gap-1.5 rounded border border-line px-2.5 py-1 text-[11px] text-dim transition-colors hover:border-line2 hover:text-ink disabled:cursor-not-allowed disabled:opacity-40"
          >
            <RefreshCw className={`h-3 w-3 ${refreshing ? 'animate-spin' : ''}`} />
            刷新
          </button>
          <button
            type="button"
            onClick={openCreate}
            disabled={disabled}
            className="inline-flex items-center gap-1.5 rounded border border-accent/50 bg-accent/[0.08] px-2.5 py-1 text-[11px] text-accent transition-colors hover:bg-accent/[0.14] disabled:cursor-not-allowed disabled:opacity-40"
          >
            <Plus className="h-3 w-3" />
            新建任务
          </button>
        </header>

        {notice ? (
          <div className="flex items-center justify-between gap-3 rounded border border-ok/30 bg-ok/[0.05] px-3 py-2 text-[11px] text-ok">
            <span>{notice}</span>
            <button
              type="button"
              onClick={() => setNotice(null)}
              aria-label="关掉提示"
              className="shrink-0 text-dim transition-colors hover:text-ink"
            >
              关闭
            </button>
          </div>
        ) : null}

        {error ? (
          <div className="rounded border border-err/30 bg-err/[0.05] px-3 py-2 text-[11px] text-err">
            {error}
          </div>
        ) : null}

        {form ? (
          <JobForm
            form={form}
            saving={saving}
            error={formError}
            onChange={setForm}
            onCancel={() => {
              setForm(null)
              setFormError(null)
            }}
            onSubmit={() => void submit()}
          />
        ) : null}

        {disabled ? (
          <SchedulerDisabled message={disabledMessage} onRetry={() => void load()} />
        ) : loading ? (
          <div className="rounded border border-line bg-panel px-4 py-8 text-center text-[12px] text-dim">
            读取任务…
          </div>
        ) : jobs.length === 0 ? (
          <div className="rounded border border-line bg-panel px-4 py-8 text-center">
            <div className="text-[12px] text-ink">还没有定时任务</div>
            <p className="mt-1 text-[11px] leading-relaxed text-dim">
              点右上角「新建任务」加一个。调度器已经在跑，只是任务表是空的。
            </p>
          </div>
        ) : (
          <ul className="space-y-2">
            {jobs.map((job) => (
              <JobRow
                key={job.id}
                job={job}
                busy={busyId === job.id}
                confirming={confirmId === job.id}
                run={runs[job.id]}
                onToggle={() => void toggle(job)}
                onEdit={() => openEdit(job)}
                onAskDelete={() => setConfirmId(job.id)}
                onCancelDelete={() => setConfirmId(null)}
                onDelete={() => void remove(job)}
                onRun={() => void run(job)}
              />
            ))}
          </ul>
        )}

        <p className="text-[11px] leading-relaxed text-dim">
          「立刻跑一次」不豁免也不改启用状态，也不会改下次执行时间 —— 那是「现在试一下」，
          不是「提前完成这一轮」。连续失败达阈值时后端会自动禁用任务并把原因写进
          <span className="mx-1 font-mono text-ink/80">disabled_reason</span>。
        </p>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 调度器未启用
// ---------------------------------------------------------------------------

function SchedulerDisabled({
  message,
  onRetry,
}: {
  message: string | null
  onRetry: () => void
}) {
  return (
    <section className="rounded border border-warn/30 bg-warn/[0.04] px-4 py-6">
      <div className="flex items-center gap-2">
        <TriangleAlert className="h-4 w-4 shrink-0 text-warn" />
        <h2 className="text-[13px] text-warn">定时任务未启用（HTTP 503）</h2>
      </div>
      <p className="mt-2 text-[11px] leading-relaxed text-dim">
        这不是加载失败：后端在这个进程里没有启动调度器，所以
        <span className="mx-1 font-mono text-ink/80">/v1/cron</span>
        的全部端点都回 503。要用定时任务，在 <span className="font-mono text-ink/80">jarvis.toml</span>{' '}
        里打开开关后重启 Jarvis：
      </p>
      <pre className="mt-2 overflow-x-auto rounded border border-line bg-bg px-3 py-2 font-mono text-[11px] leading-relaxed text-ink">
{`[cron]
enabled = true`}
      </pre>
      {message ? (
        <p className="mt-2 text-[11px] text-dim">
          后端原话：<span className="font-mono text-ink/80">{message}</span>
        </p>
      ) : null}
      <button
        type="button"
        onClick={onRetry}
        className="mt-3 inline-flex items-center gap-1.5 rounded border border-line2 px-2.5 py-1 text-[11px] text-ink transition-colors hover:border-accent/50"
      >
        <RefreshCw className="h-3 w-3" />
        再试一次
      </button>
    </section>
  )
}

// ---------------------------------------------------------------------------
// 表单
// ---------------------------------------------------------------------------

function JobForm({
  form,
  saving,
  error,
  onChange,
  onCancel,
  onSubmit,
}: {
  form: FormState
  saving: boolean
  error: string | null
  onChange: (next: FormState) => void
  onCancel: () => void
  onSubmit: () => void
}) {
  const canSubmit =
    !saving && form.name.trim() !== '' && form.schedule.trim() !== '' && form.prompt.trim() !== ''

  return (
    <section className="rounded border border-line2 bg-panel">
      <header className="flex items-center justify-between border-b border-line px-3.5 py-2.5">
        <div className="flex items-center gap-2">
          <h2 className="text-[12px] font-medium text-ink">
            {form.mode === 'create' ? '新建任务' : '编辑任务'}
          </h2>
          <span className="font-mono text-[10px] text-dim">
            {form.mode === 'create' ? 'POST /v1/cron' : `PATCH /v1/cron/${form.id ?? ''}`}
          </span>
        </div>
        <button
          type="button"
          onClick={onCancel}
          aria-label="取消编辑"
          className="rounded border border-line px-2 py-0.5 text-[11px] text-dim transition-colors hover:text-ink"
        >
          取消
        </button>
      </header>

      <div className="space-y-3 px-3.5 py-3">
        <label className="block">
          <span className="text-[11px] text-dim">名字</span>
          <input
            value={form.name}
            onChange={(e) => onChange({ ...form, name: e.target.value })}
            placeholder="例如：每天早上汇总群聊"
            aria-label="任务名"
            spellCheck={false}
            className="mt-1 w-full rounded border border-line bg-bg px-2.5 py-1.5 text-[12px] text-ink outline-none transition-colors placeholder:text-dim focus:border-line2"
          />
        </label>

        <label className="block">
          <span className="text-[11px] text-dim">时间表达式（schedule）</span>
          <input
            value={form.schedule}
            onChange={(e) => onChange({ ...form, schedule: e.target.value })}
            placeholder="every:30m / daily:09:30 / weekly:mon,wed,fri@09:00 / monthly:15@09:00"
            aria-label="时间表达式"
            spellCheck={false}
            className="mt-1 w-full rounded border border-line bg-bg px-2.5 py-1.5 font-mono text-[12px] text-ink outline-none transition-colors placeholder:text-dim focus:border-line2"
          />
        </label>

        {/* 四种写法：写错表达式时用户唯一能自己救回来的参考 */}
        <div className="rounded border border-line bg-bg px-2.5 py-2">
          <div className="text-[10px] text-dim">支持的四种写法</div>
          <ul className="mt-1 space-y-1">
            {SCHEDULE_HINTS.map((h) => (
              <li key={h.expr} className="text-[11px]">
                <div className="flex flex-wrap items-baseline gap-x-2">
                  <span className="font-mono text-ink">{h.expr}</span>
                  <span className="text-dim">{h.label}</span>
                </div>
                <div className="text-[10px] leading-relaxed text-dim/80">{h.note}</div>
              </li>
            ))}
          </ul>
          <div className="mt-1.5 text-[10px] text-dim/80">
            不支持标准五段式 cron（<span className="font-mono">0 9 * * 1-5</span>）。
          </div>
        </div>

        <label className="block">
          <span className="text-[11px] text-dim">到点要做什么（prompt）</span>
          <textarea
            value={form.prompt}
            onChange={(e) => onChange({ ...form, prompt: e.target.value })}
            placeholder="一段自然语言指令，到点交给决策部去执行"
            aria-label="任务内容"
            rows={4}
            className="mt-1 w-full rounded border border-line bg-bg px-2.5 py-1.5 text-[12px] leading-relaxed text-ink outline-none transition-colors placeholder:text-dim focus:border-line2"
          />
        </label>

        <label className="inline-flex items-center gap-2">
          <input
            type="checkbox"
            checked={form.enabled}
            onChange={(e) => onChange({ ...form, enabled: e.target.checked })}
            aria-label="启用这个任务"
          />
          <span className="text-[11px] text-ink">创建/保存后立即启用</span>
        </label>

        {error ? (
          <div className="whitespace-pre-wrap rounded border border-err/30 bg-err/[0.05] px-2.5 py-2 text-[11px] text-err">
            {error}
          </div>
        ) : null}

        <div className="flex items-center justify-end gap-2">
          <button
            type="button"
            onClick={onCancel}
            aria-label="放弃并关闭表单"
            className="rounded border border-line px-2.5 py-1 text-[11px] text-dim transition-colors hover:text-ink"
          >
            取消
          </button>
          <button
            type="button"
            onClick={onSubmit}
            disabled={!canSubmit}
            className="inline-flex items-center gap-1.5 rounded border border-accent/50 bg-accent/[0.08] px-2.5 py-1 text-[11px] text-accent transition-colors hover:bg-accent/[0.14] disabled:cursor-not-allowed disabled:opacity-40"
          >
            {saving ? <Loader2 className="h-3 w-3 animate-spin" /> : null}
            {form.mode === 'create' ? '创建' : '保存'}
          </button>
        </div>
      </div>
    </section>
  )
}

// ---------------------------------------------------------------------------
// 一条任务
// ---------------------------------------------------------------------------

function JobRow({
  job,
  busy,
  confirming,
  run,
  onToggle,
  onEdit,
  onAskDelete,
  onCancelDelete,
  onDelete,
  onRun,
}: {
  job: CronJob
  busy: boolean
  confirming: boolean
  run: RunState | undefined
  onToggle: () => void
  onEdit: () => void
  onAskDelete: () => void
  onCancelDelete: () => void
  onDelete: () => void
  onRun: () => void
}) {
  const last = statusStyle(job.last_status)
  const running = run?.kind === 'running'
  const runStatus = run?.kind === 'done' ? statusStyle(run.result.status) : null

  return (
    <li className="rounded border border-line bg-panel px-3.5 py-3">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-[12px] text-ink">{job.name}</span>
            <span
              className={`rounded border px-1.5 py-0.5 text-[10px] ${
                job.enabled ? 'border-ok/30 text-ok' : 'border-line2 text-dim'
              }`}
            >
              {job.enabled ? '启用中' : '已停用'}
            </span>
            <span className="font-mono text-[11px] text-accent">{job.schedule}</span>
          </div>
          <div className="mt-1 text-[11px] text-dim">{job.description}</div>
          <div className="mt-0.5 font-mono text-[10px] text-dim/70">id: {job.id}</div>
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          <button
            type="button"
            onClick={onToggle}
            disabled={busy}
            aria-label={`${job.enabled ? '停用' : '启用'} ${job.name}`}
            className="rounded border border-line px-2 py-1 text-[11px] text-dim transition-colors hover:border-line2 hover:text-ink disabled:cursor-not-allowed disabled:opacity-40"
          >
            {job.enabled ? '停用' : '启用'}
          </button>
          <button
            type="button"
            onClick={onRun}
            disabled={running}
            aria-label={`立刻跑一次 ${job.name}`}
            title="不豁免也不改启用状态，也不改下次执行时间"
            className="inline-flex items-center gap-1 rounded border border-accent/50 bg-accent/[0.08] px-2 py-1 text-[11px] text-accent transition-colors hover:bg-accent/[0.14] disabled:cursor-not-allowed disabled:opacity-40"
          >
            {running ? <Loader2 className="h-3 w-3 animate-spin" /> : <Play className="h-3 w-3" />}
            立刻跑一次
          </button>
          <button
            type="button"
            onClick={onEdit}
            aria-label={`编辑 ${job.name}`}
            className="inline-flex items-center gap-1 rounded border border-line px-2 py-1 text-[11px] text-dim transition-colors hover:border-line2 hover:text-ink"
          >
            <Pencil className="h-3 w-3" />
            编辑
          </button>
          {confirming ? (
            <>
              <button
                type="button"
                onClick={onDelete}
                disabled={busy}
                aria-label={`确认删除 ${job.name}`}
                className="inline-flex items-center gap-1 rounded border border-err/50 bg-err/[0.08] px-2 py-1 text-[11px] text-err transition-colors hover:bg-err/[0.14] disabled:cursor-not-allowed disabled:opacity-40"
              >
                <Trash2 className="h-3 w-3" />
                确认删除
              </button>
              <button
                type="button"
                onClick={onCancelDelete}
                aria-label={`取消删除 ${job.name}`}
                className="rounded border border-line px-2 py-1 text-[11px] text-dim transition-colors hover:text-ink"
              >
                算了
              </button>
            </>
          ) : (
            <button
              type="button"
              onClick={onAskDelete}
              aria-label={`删除 ${job.name}`}
              className="inline-flex items-center gap-1 rounded border border-line px-2 py-1 text-[11px] text-dim transition-colors hover:border-err/50 hover:text-err"
            >
              <Trash2 className="h-3 w-3" />
              删除
            </button>
          )}
        </div>
      </div>

      {/* 「这个任务为什么不跑了」的答案 —— 必须显眼 */}
      {job.disabled_reason ? (
        <div className="mt-2.5 flex items-start gap-2 rounded border border-err/50 bg-err/[0.08] px-2.5 py-2">
          <TriangleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0 text-err" />
          <div className="min-w-0">
            <div className="text-[11px] text-err">已被自动禁用</div>
            <div className="mt-0.5 whitespace-pre-wrap break-words text-[11px] leading-relaxed text-ink/90">
              {job.disabled_reason}
            </div>
            <div className="mt-1 text-[10px] text-dim">
              修好之后点「启用」会同时清掉失败计数与这条原因，并从现在重排下次时间。
            </div>
          </div>
        </div>
      ) : null}

      {job.consecutive_failures > 0 ? (
        <div className="mt-2 flex items-center gap-2 rounded border border-warn/30 bg-warn/[0.04] px-2.5 py-1.5 text-[11px] text-warn">
          <TriangleAlert className="h-3.5 w-3.5 shrink-0" />
          <span>
            连续失败 {job.consecutive_failures} 次
            {job.enabled ? '（达到阈值后会被自动禁用）' : ''}
          </span>
        </div>
      ) : null}

      <div className="mt-2.5 grid grid-cols-1 gap-2 sm:grid-cols-2">
        <div className="rounded border border-line bg-bg px-2.5 py-2">
          <div className="text-[10px] text-dim">下次执行</div>
          <div className="mt-0.5 font-mono text-[11px] text-ink">{job.next_run_at}</div>
        </div>
        <div className="rounded border border-line bg-bg px-2.5 py-2">
          <div className="text-[10px] text-dim">上次执行</div>
          <div className="mt-0.5 font-mono text-[11px] text-ink">{job.last_run_at ?? '从没跑过'}</div>
        </div>
      </div>

      {last ? (
        <div className={`mt-2 rounded border px-2.5 py-2 ${last.border} ${last.bg}`}>
          <div className="flex items-center gap-2">
            <span className="text-[10px] text-dim">上次结果</span>
            <span className={`rounded border px-1.5 py-0.5 text-[10px] ${last.border} ${last.text}`}>
              {last.label}
            </span>
          </div>
          <div className="mt-1 whitespace-pre-wrap break-words text-[11px] leading-relaxed text-ink/90">
            {job.last_result ?? '（没有结果文本）'}
          </div>
        </div>
      ) : (
        <div className="mt-2 text-[11px] text-dim">还没有执行记录</div>
      )}

      <div className="mt-2 rounded border border-line bg-bg px-2.5 py-2">
        <div className="text-[10px] text-dim">到点要做什么</div>
        <div className="mt-0.5 max-h-24 overflow-y-auto whitespace-pre-wrap break-words text-[11px] leading-relaxed text-ink/90">
          {job.prompt}
        </div>
        <div className="mt-1 font-mono text-[10px] text-dim/80">
          会话：{job.session_id ?? `cron:${job.id}（任务独立会话）`}
        </div>
      </div>

      {run?.kind === 'running' ? (
        <div className="mt-2 flex items-center gap-2 rounded border border-accent/30 bg-accent/[0.04] px-2.5 py-2 text-[11px] text-accent">
          <Loader2 className="h-3.5 w-3.5 animate-spin" />
          正在手动执行…（一轮最长可到 job_timeout）
        </div>
      ) : null}

      {run?.kind === 'done' && runStatus ? (
        <div className={`mt-2 rounded border px-2.5 py-2 ${runStatus.border} ${runStatus.bg}`}>
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-[10px] text-dim">手动执行</span>
            <span
              className={`rounded border px-1.5 py-0.5 text-[10px] ${runStatus.border} ${runStatus.text}`}
            >
              {runStatus.label}
            </span>
            <span className="font-mono text-[10px] text-dim">
              {duration(run.result.elapsed_ms)}
            </span>
            <span className="font-mono text-[10px] text-dim/70">job_id: {run.result.job_id}</span>
          </div>
          <div className="mt-1 whitespace-pre-wrap break-words text-[11px] leading-relaxed text-ink/90">
            {run.result.result}
          </div>
        </div>
      ) : null}

      {run?.kind === 'error' ? (
        <div className="mt-2 whitespace-pre-wrap rounded border border-err/30 bg-err/[0.05] px-2.5 py-2 text-[11px] text-err">
          手动执行没跑起来：{run.text}
        </div>
      ) : null}
    </li>
  )
}

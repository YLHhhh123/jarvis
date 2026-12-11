/**
 * 插件管理页：启停开关 / 卸载 / 「哪些任务正在用哪些插件」。
 *
 * ## 这个页面要回答的四个问题
 *
 * 1. **我有哪些插件、现在开没开** —— 列表给出 `id`（等宽）与开关。
 * 2. **我改了之后什么时候生效** —— 后端 `note` 原样显示（「改动对正在跑的任务
 *    不生效，下一个任务开始时生效」）。前端自己翻译一份迟早和后端漂移。
 * 3. **哪些任务正在用哪些插件** —— `GET /v1/plugins/active`，需要时才查，
 *    页面给手动刷新。
 * 4. **卸载被拒了怎么办** —— 这是本模块最重要的一条约束：有任务在用时后端回
 *    **409**，拒绝卸载（否则会出现「任务还在用、注册表里却没有」的怪状态，
 *    `doctor` 说不存在、实际还在跑）。此时用户必须知道**该停哪个任务**，
 *    所以 409 的响应体（`users` / `hint`）必须整块留在界面上，
 *    而不是只弹一句「卸载失败」。
 *
 * ## 为什么开关只发变化的那一个
 *
 * `PATCH /v1/plugins` 是**增量语义**：只改给出的那几个，没提到的保持原状。
 * 发全量等于把「我读到的旧值」写回去 —— 中间有竞态窗口，而且「只想关一个」
 * 会被迫先把全部状态读出来。空 `changes` 后端回 400，所以前端压根不发。
 *
 * ## 为什么 `epoch` 要显示
 *
 * 正在跑的任务锁的是**旧 epoch** 的快照。列表过期与否、占用快照是不是
 * 比列表旧，都靠这个数字判断 —— 「为什么这轮还在用已禁用的插件」有据可查。
 */

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { Loader2, Puzzle, RefreshCw, Trash2, TriangleAlert, X } from 'lucide-react'

import {
  getActivePlugins,
  getPlugins,
  HttpError,
  isPluginInUse,
  OfflineError,
  patchPlugins,
  uninstallPlugin,
} from '../../api/client'
import type { PluginItem, PluginUse } from '../../api/types'

// ---------------------------------------------------------------------------
// 小工具（导出以便单测）
// ---------------------------------------------------------------------------

/** 错误 → 给人看的一句话。 */
export function pluginsErrorText(e: unknown): string {
  if (e instanceof OfflineError) return e.message
  if (e instanceof HttpError) return `HTTP ${e.status} ${e.message}`
  if (e instanceof Error) return e.message
  return String(e)
}

/**
 * 把「任务 × 插件」的展开按任务归并。
 *
 * `uses` 是笛卡尔展开（一个任务用了 3 个插件就是 3 行），直接渲染成三行
 * 「turn-a → X」会让用户以为是三个任务。归并之后才回答得了「该停哪个任务」。
 *
 * 后端已经按 `turn` 再按 `plugin` 排好序，所以这里只做相邻归并，**不重排** ——
 * 顺序是后端定的可复现顺序。
 */
export function groupUsesByTurn(uses: PluginUse[]): Array<{ turn: string; plugins: string[] }> {
  const out: Array<{ turn: string; plugins: string[] }> = []
  for (const u of uses) {
    const last = out[out.length - 1]
    if (last && last.turn === u.turn) {
      if (!last.plugins.includes(u.plugin)) last.plugins.push(u.plugin)
      continue
    }
    out.push({ turn: u.turn, plugins: [u.plugin] })
  }
  return out
}

/** 一次「卸载被拒（409）」留下的现场。 */
export interface BlockedState {
  plugin: string
  /** 后端写好的人话，原样显示。 */
  error: string
  /** 正在用它的任务（后端已排序）。 */
  users: string[]
  /** 后端给的操作路径，原样显示。 */
  hint: string
}

// ---------------------------------------------------------------------------
// 面板
// ---------------------------------------------------------------------------

function Panel({
  title,
  endpoint,
  right,
  children,
}: {
  title: string
  endpoint: string
  right?: ReactNode
  children: ReactNode
}) {
  return (
    <section className="rounded-lg border border-line bg-panel">
      <header className="flex items-center justify-between gap-2 border-b border-line px-4 py-3">
        <div className="flex min-w-0 items-center gap-2">
          <h2 className="shrink-0 text-[12px] font-medium text-ink">{title}</h2>
          <span className="truncate font-mono text-[10px] text-dim">{endpoint}</span>
        </div>
        {right}
      </header>
      <div className="p-4">{children}</div>
    </section>
  )
}

// ---------------------------------------------------------------------------
// 页面
// ---------------------------------------------------------------------------

export function PluginsPage() {
  const [plugins, setPlugins] = useState<PluginItem[]>([])
  const [epoch, setEpoch] = useState<number | null>(null)
  const [enabledCount, setEnabledCount] = useState<number | null>(null)
  /** `GET /v1/plugins` 的 `note`，原样显示。 */
  const [note, setNote] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [error, setError] = useState<string | null>(null)
  /** 写操作成功后后端给的那句 `note`（PATCH / DELETE 的），原样显示。 */
  const [notice, setNotice] = useState<string | null>(null)

  /** 正在做写操作（开关 / 卸载）的那条插件 id。 */
  const [busyId, setBusyId] = useState<string | null>(null)
  /** 等二次确认卸载的那条插件 id。 */
  const [confirmId, setConfirmId] = useState<string | null>(null)
  /** 卸载被拒（409）的现场，按插件 id 存 —— 同一页可能有多个插件都被拒。 */
  const [blocked, setBlocked] = useState<Record<string, BlockedState>>({})

  const [uses, setUses] = useState<PluginUse[] | null>(null)
  const [activeCount, setActiveCount] = useState<number | null>(null)
  /** 取这份占用快照时列表的 epoch —— 用来判断快照是不是已经比列表旧。 */
  const [activeEpoch, setActiveEpoch] = useState<number | null>(null)
  const [activeLoading, setActiveLoading] = useState(false)
  const [activeError, setActiveError] = useState<string | null>(null)

  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  const load = useCallback(async () => {
    setRefreshing(true)
    try {
      const r = await getPlugins()
      if (!alive.current) return
      setPlugins(r.plugins ?? [])
      setEpoch(typeof r.epoch === 'number' ? r.epoch : null)
      setEnabledCount(typeof r.enabled_count === 'number' ? r.enabled_count : null)
      setNote(r.note ?? null)
      setError(null)
    } catch (e) {
      if (!alive.current) return
      // 读失败时保留上一份列表：界面闪成空白比「带着旧数据 + 一条错误」更难用。
      setError(pluginsErrorText(e))
    } finally {
      if (alive.current) {
        setLoading(false)
        setRefreshing(false)
      }
    }
  }, [])

  const loadActive = useCallback(async () => {
    setActiveLoading(true)
    try {
      const r = await getActivePlugins()
      if (!alive.current) return
      setUses(r.uses ?? [])
      setActiveCount(typeof r.count === 'number' ? r.count : null)
      setActiveEpoch(epoch)
      setActiveError(null)
    } catch (e) {
      if (!alive.current) return
      setActiveError(pluginsErrorText(e))
    } finally {
      if (alive.current) setActiveLoading(false)
    }
  }, [epoch])

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    void loadActive()
    // 只在挂载时拉一次；之后由「刷新占用情况」按钮手动触发。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // ------------------------------------------------------------------ //
  // 写操作
  // ------------------------------------------------------------------ //

  /**
   * 开关一个插件。
   *
   * **只发变化的那一个** —— 后端是增量语义，发全量等于把旧值写回去。
   */
  const toggle = useCallback(
    async (p: PluginItem) => {
      setBusyId(p.id)
      setError(null)
      try {
        const r = await patchPlugins({ [p.id]: !p.enabled })
        if (!alive.current) return
        // 后端写好的那句「已保存。正在跑的任务不受影响……」原样显示。
        setNotice(r.note ?? null)
        // 列表要跟着真值走：epoch / enabled_count / 开关状态都在后端那边。
        await load()
      } catch (e) {
        if (!alive.current) return
        setError(pluginsErrorText(e))
      } finally {
        if (alive.current) setBusyId(null)
      }
    },
    [load],
  )

  const remove = useCallback(
    async (p: PluginItem) => {
      setBusyId(p.id)
      setError(null)
      try {
        const r = await uninstallPlugin(p.id)
        if (!alive.current) return
        setConfirmId(null)
        setBlocked((prev) => {
          const next = { ...prev }
          delete next[p.id]
          return next
        })
        setNotice(r.note ?? null)
        // 卸掉了：列表与占用表都要跟着真值走。
        await load()
        await loadActive()
      } catch (e) {
        if (!alive.current) return
        if (isPluginInUse(e)) {
          // 409：有运行中的任务在用。整块留下 users / hint —— 那是用户
          // 「该停哪个任务」的唯一依据，不能只弹一句「卸载失败」。
          setConfirmId(null)
          setBlocked((prev) => ({
            ...prev,
            [p.id]: {
              plugin: e.plugin || p.id,
              error: e.message,
              users: e.users,
              hint: e.hint,
            },
          }))
          // 顺手把占用表拉一遍：用户在下面就能直接看到是谁在用。
          void loadActive()
        } else {
          setError(pluginsErrorText(e))
        }
      } finally {
        if (alive.current) setBusyId(null)
      }
    },
    [load, loadActive],
  )

  const dismissBlocked = useCallback((id: string) => {
    setBlocked((prev) => {
      const next = { ...prev }
      delete next[id]
      return next
    })
  }, [])

  // ------------------------------------------------------------------ //
  // 渲染
  // ------------------------------------------------------------------ //

  const grouped = useMemo(() => groupUsesByTurn(uses ?? []), [uses])
  /** 占用快照比当前列表旧 —— 快照是在更早的 epoch 上取的。 */
  const snapshotStale = epoch !== null && activeEpoch !== null && activeEpoch < epoch

  return (
    <div className="h-full w-full overflow-y-auto">
      <div className="mx-auto max-w-[1100px] space-y-4 p-5">
        <header className="flex flex-wrap items-center gap-3">
          <Puzzle className="h-4 w-4 text-accent" />
          <h1 className="text-[13px] font-medium text-ink">插件管理</h1>
          <span className="font-mono text-[10px] text-dim">/v1/plugins*</span>
          {enabledCount !== null ? (
            <span className="font-mono text-[11px] text-dim">
              {plugins.length} 个插件 · {enabledCount} 个启用中
            </span>
          ) : null}
          {epoch !== null ? (
            <span
              className="font-mono text-[11px] text-dim"
              title="开关表版本号：每次改动前进。正在跑的任务锁的是旧 epoch 的快照。"
            >
              epoch {epoch}
            </span>
          ) : null}
          <div className="flex-1" />
          <button
            type="button"
            onClick={() => void load()}
            disabled={refreshing}
            aria-label="刷新插件列表"
            className="inline-flex items-center gap-1.5 rounded border border-line px-2.5 py-1 text-[11px] text-dim transition-colors hover:border-line2 hover:text-ink disabled:cursor-not-allowed disabled:opacity-40"
          >
            <RefreshCw className={`h-3 w-3 ${refreshing ? 'animate-spin' : ''}`} />
            刷新
          </button>
        </header>

        {/* 后端给的人话，原样显示 —— 前端不翻译。 */}
        {note ? (
          <div className="rounded border border-line2 bg-panel px-3 py-2 text-[11px] text-dim">
            <span className="text-dim/70">后端提示：</span>
            {note}
          </div>
        ) : null}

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

        <Panel
          title="插件"
          endpoint="GET /v1/plugins · PATCH /v1/plugins · DELETE /v1/plugins/{id}"
        >
          {loading && plugins.length === 0 ? (
            <div className="text-[12px] text-dim">读取插件…</div>
          ) : plugins.length === 0 ? (
            <div className="text-[12px] text-dim">
              开关表是空的：一个插件都没装配，或者都被卸载了。
            </div>
          ) : (
            <ul className="space-y-2">
              {plugins.map((p) => (
                <PluginRow
                  key={p.id}
                  plugin={p}
                  busy={busyId === p.id}
                  confirming={confirmId === p.id}
                  blocked={blocked[p.id]}
                  inUseBy={grouped.filter((g) => g.plugins.includes(p.id)).map((g) => g.turn)}
                  onToggle={() => void toggle(p)}
                  onAskUninstall={() => setConfirmId(p.id)}
                  onCancelUninstall={() => setConfirmId(null)}
                  onUninstall={() => void remove(p)}
                  onDismissBlocked={() => dismissBlocked(p.id)}
                  onRefreshActive={() => void loadActive()}
                />
              ))}
            </ul>
          )}
        </Panel>

        <Panel
          title="哪些任务正在用哪些插件"
          endpoint="GET /v1/plugins/active"
          right={
            <button
              type="button"
              onClick={() => void loadActive()}
              disabled={activeLoading}
              aria-label="刷新占用情况"
              className="inline-flex items-center gap-1.5 rounded border border-line px-2 py-1 text-[11px] text-dim transition-colors hover:border-line2 hover:text-ink disabled:cursor-not-allowed disabled:opacity-40"
            >
              <RefreshCw className={`h-3 w-3 ${activeLoading ? 'animate-spin' : ''}`} />
              刷新占用情况
            </button>
          }
        >
          {activeError ? (
            <div className="rounded border border-err/30 bg-err/[0.05] px-3 py-2 text-[11px] text-err">
              {activeError}
            </div>
          ) : null}

          {uses === null ? (
            <div className="text-[12px] text-dim">
              {activeLoading ? '读取占用情况…' : '还没查过占用情况，点右上角刷新。'}
            </div>
          ) : grouped.length === 0 ? (
            <div className="text-[12px] text-dim">
              现在没有任务在跑 —— 任何插件都可以直接卸载。
            </div>
          ) : (
            <>
              <div className="mb-2 text-[11px] text-dim">
                {activeCount ?? grouped.length} 个任务在跑，共 {uses.length} 条占用记录。
              </div>
              <ul className="space-y-2">
                {grouped.map((g) => (
                  <li key={g.turn} className="rounded border border-line bg-bg px-3 py-2">
                    <div className="font-mono text-[11px] text-ink">{g.turn}</div>
                    <div className="mt-1 flex flex-wrap items-center gap-1.5">
                      {g.plugins.map((id) => (
                        <span
                          key={id}
                          className={`rounded border px-1.5 py-0.5 font-mono text-[10px] ${
                            blocked[id]
                              ? 'border-err/50 bg-err/[0.08] text-err'
                              : 'border-line2 text-dim'
                          }`}
                        >
                          {id}
                        </span>
                      ))}
                    </div>
                  </li>
                ))}
              </ul>
            </>
          )}

          {snapshotStale ? (
            <div className="mt-2 flex items-center gap-2 rounded border border-warn/30 bg-warn/[0.04] px-2.5 py-1.5 text-[11px] text-warn">
              <TriangleAlert className="h-3.5 w-3.5 shrink-0" />
              <span>
                这份占用快照是 epoch {activeEpoch} 时取的，比当前列表（epoch {epoch}）旧 ——
                开关改过之后重新刷新一次。
              </span>
            </div>
          ) : null}
        </Panel>

        <p className="text-[11px] leading-relaxed text-dim">
          开关是增量下发的：只发改动的那一个，其余插件保持原状。改动对正在跑的任务不生效 ——
          它们锁的是本轮开始时的快照。卸载则相反：只要有任务在用，后端就拒绝（HTTP 409），
          并列出是哪些任务。
        </p>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 一条插件
// ---------------------------------------------------------------------------

function PluginRow({
  plugin,
  busy,
  confirming,
  blocked,
  inUseBy,
  onToggle,
  onAskUninstall,
  onCancelUninstall,
  onUninstall,
  onDismissBlocked,
  onRefreshActive,
}: {
  plugin: PluginItem
  busy: boolean
  confirming: boolean
  blocked: BlockedState | undefined
  inUseBy: string[]
  onToggle: () => void
  onAskUninstall: () => void
  onCancelUninstall: () => void
  onUninstall: () => void
  onDismissBlocked: () => void
  onRefreshActive: () => void
}) {
  return (
    <li className="rounded border border-line bg-bg px-3 py-2.5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="font-mono text-[12px] text-ink">{plugin.id}</span>
          <span
            className={`rounded border px-1.5 py-0.5 text-[10px] ${
              plugin.enabled ? 'border-ok/30 text-ok' : 'border-line2 text-dim'
            }`}
          >
            {plugin.enabled ? '启用中' : '已停用'}
          </span>
          {inUseBy.length > 0 ? (
            <span
              className="rounded border border-warn/30 px-1.5 py-0.5 text-[10px] text-warn"
              title={`正在用它的任务：${inUseBy.join('、')}`}
            >
              {inUseBy.length} 个任务在用
            </span>
          ) : null}
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-dim">
            <input
              type="checkbox"
              role="switch"
              checked={plugin.enabled}
              onChange={onToggle}
              disabled={busy}
              aria-label={`启用 ${plugin.id}`}
              className="h-3.5 w-3.5 accent-amber-500 disabled:cursor-not-allowed disabled:opacity-40"
            />
            {plugin.enabled ? '开' : '关'}
          </label>

          {confirming ? (
            <>
              <button
                type="button"
                onClick={onUninstall}
                disabled={busy}
                aria-label={`确认卸载 ${plugin.id}`}
                className="inline-flex items-center gap-1 rounded border border-err/50 bg-err/[0.08] px-2 py-1 text-[11px] text-err transition-colors hover:bg-err/[0.14] disabled:cursor-not-allowed disabled:opacity-40"
              >
                {busy ? <Loader2 className="h-3 w-3 animate-spin" /> : <Trash2 className="h-3 w-3" />}
                确认卸载
              </button>
              <button
                type="button"
                onClick={onCancelUninstall}
                aria-label={`取消卸载 ${plugin.id}`}
                className="rounded border border-line px-2 py-1 text-[11px] text-dim transition-colors hover:text-ink"
              >
                算了
              </button>
            </>
          ) : (
            <button
              type="button"
              onClick={onAskUninstall}
              aria-label={`卸载 ${plugin.id}`}
              className="inline-flex items-center gap-1 rounded border border-line px-2 py-1 text-[11px] text-dim transition-colors hover:border-err/50 hover:text-err"
            >
              <Trash2 className="h-3 w-3" />
              卸载
            </button>
          )}
        </div>
      </div>

      {/* 卸载被拒（409）：必须说清「哪个任务在用」并给出「先停掉它」的路 */}
      {blocked ? (
        <div className="mt-2.5 rounded border border-err/50 bg-err/[0.08] px-3 py-2.5">
          <div className="flex items-start gap-2">
            <TriangleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0 text-err" />
            <div className="min-w-0 flex-1">
              <div className="text-[11px] font-medium text-err">
                卸载被拒（HTTP 409）：有运行中的任务在用 {blocked.plugin}
              </div>

              {/* 后端原话，原样显示 */}
              <div className="mt-1 whitespace-pre-wrap break-words text-[11px] leading-relaxed text-ink/90">
                {blocked.error}
              </div>

              <div className="mt-2 text-[11px] text-dim">
                正在用它的任务（{blocked.users.length} 个）—— 先停掉它们，再回来重试：
              </div>
              {blocked.users.length > 0 ? (
                <ul className="mt-1 space-y-1">
                  {blocked.users.map((turn) => (
                    <li
                      key={turn}
                      className="rounded border border-err/30 bg-bg px-2 py-1 font-mono text-[11px] text-ink"
                    >
                      {turn}
                    </li>
                  ))}
                </ul>
              ) : (
                <div className="mt-1 text-[11px] text-dim">
                  （后端这次没列出任务 id —— 刷新一次占用情况看看）
                </div>
              )}

              {blocked.hint ? (
                <div className="mt-2">
                  <div className="text-[10px] text-dim">后端给的操作路径：</div>
                  <div className="mt-0.5 rounded border border-line bg-bg px-2 py-1.5 font-mono text-[11px] text-ink/90">
                    {blocked.hint}
                  </div>
                </div>
              ) : null}

              <div className="mt-2.5 flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onClick={onUninstall}
                  disabled={busy}
                  aria-label={`重试卸载 ${plugin.id}`}
                  className="inline-flex items-center gap-1 rounded border border-err/50 bg-err/[0.08] px-2 py-1 text-[11px] text-err transition-colors hover:bg-err/[0.14] disabled:cursor-not-allowed disabled:opacity-40"
                >
                  {busy ? <Loader2 className="h-3 w-3 animate-spin" /> : <Trash2 className="h-3 w-3" />}
                  任务停了，重试卸载
                </button>
                <button
                  type="button"
                  onClick={onRefreshActive}
                  aria-label={`重新查看 ${plugin.id} 的占用`}
                  className="inline-flex items-center gap-1 rounded border border-line2 px-2 py-1 text-[11px] text-ink transition-colors hover:border-accent/50"
                >
                  <RefreshCw className="h-3 w-3" />
                  刷新占用情况
                </button>
                <button
                  type="button"
                  onClick={onDismissBlocked}
                  aria-label={`收起 ${plugin.id} 的卸载提示`}
                  className="inline-flex items-center gap-1 rounded border border-line px-2 py-1 text-[11px] text-dim transition-colors hover:text-ink"
                >
                  <X className="h-3 w-3" />
                  知道了
                </button>
              </div>
            </div>
          </div>
        </div>
      ) : null}
    </li>
  )
}

export default PluginsPage

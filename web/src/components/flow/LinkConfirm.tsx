/**
 * 链接请求的确认面板。
 *
 * ## 为什么落地前要确认
 *
 * 连线是一个**不可逆的意图提交**：它会向决策部发「请把 A 和 B 打通」的请求，
 * 而请求可能真的去改配置、起进程。所以从加号拉线到目标块时，
 * 不能松手就发 —— 要让用户看一眼「我到底要连什么」并能补一句说明。
 *
 * ## 为什么这个面板也显示失败原因
 *
 * 失败时虚线上会画红叉，但红叉只能表达「失败了」。
 * 用户真正要问的是「为什么」—— 所以这里把决策部给的原文贴出来。
 * 前端不自己解释、不自己编原因。
 *
 * ## 为什么等待要显示秒数
 *
 * 走 LLM 那条路实测 3-13 秒。一个只会脉冲的圈在 5 秒之后就无法区分
 * 「在等」和「卡死」了。秒数是唯一能让用户相信「它还在动」的东西。
 * 超过 20 秒再补一句「可以取消」—— 那时候用户最需要的是退路。
 */

import { useEffect, useRef, useState } from 'react'
import { X, ArrowRight } from 'lucide-react'
import type { BlockId, LinkRequest } from './linkTypes'
import { formatPendingValue } from './linkTypes'

/** 超过这个秒数开始念「已等 N 秒」。2 秒以内的等待不需要解释。 */
const SLOW_AFTER_S = 2
/** 超过这个秒数给「可以取消」的提示。 */
const STUCK_AFTER_S = 20

export interface LinkConfirmProps {
  /** `null` = 不显示。 */
  request: LinkRequest | null
  /** 用来显示两端的可读名字。 */
  nameOf: (id: BlockId) => string
  onCancel: () => void
  onSubmit: (note: string) => void
  /** 失败/成功后的关闭。 */
  onDismiss: () => void
  /**
   * 放弃等待（abort 在飞的请求）。
   *
   * 与 `onDismiss` 分开：`onDismiss` 只是关面板，请求还在跑；
   * 这个是真的不要结果了。
   */
  onCancelWait: () => void
}

/** 每秒刷一次的「已经等了多久」。只在 pending 时启动。 */
function useElapsedSeconds(startedAt: number | undefined, active: boolean): number {
  const [secs, setSecs] = useState(0)
  useEffect(() => {
    if (!active || !startedAt) {
      setSecs(0)
      return
    }
    const tick = () => setSecs(Math.max(0, Math.floor((Date.now() - startedAt) / 1000)))
    tick()
    const id = setInterval(tick, 1000)
    return () => clearInterval(id)
  }, [startedAt, active])
  return secs
}

export function LinkConfirm({
  request,
  nameOf,
  onCancel,
  onSubmit,
  onDismiss,
  onCancelWait,
}: LinkConfirmProps) {
  const [note, setNote] = useState('')
  const noteRef = useRef<HTMLTextAreaElement | null>(null)

  const isPending = request?.status === 'pending'
  const waitSecs = useElapsedSeconds(request?.startedAt, isPending)

  useEffect(() => {
    if (!request) return
    setNote(request.note ?? '')
    if (request.status === 'draft') {
      const t = setTimeout(() => noteRef.current?.focus(), 0)
      return () => clearTimeout(t)
    }
  }, [request])

  useEffect(() => {
    if (!request) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        if (request.status === 'draft') onCancel()
        else onDismiss()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [request, onCancel, onDismiss])

  if (!request) return null

  const isDraft = request.status === 'draft'
  const fromName = nameOf(request.from)
  const toName = nameOf(request.to)
  const elapsedMs =
    request.startedAt && request.settledAt ? request.settledAt - request.startedAt : null

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 px-4"
      onClick={(e) => {
        if (e.target === e.currentTarget) {
          if (isDraft) onCancel()
          else onDismiss()
        }
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="链接请求"
        className="w-full max-w-[480px] rounded-lg border border-line2 bg-panel shadow-2xl"
      >
        <header className="flex items-center justify-between border-b border-line px-4 py-3">
          <div className="text-[13px] text-ink">
            {isDraft
              ? '要打通这两个吗'
              : isPending
                ? '已交给决策部'
                : request.status === 'cancelled'
                  ? '已取消'
                  : '结果'}
          </div>
          <button
            type="button"
            onClick={isDraft ? onCancel : onDismiss}
            aria-label="关闭"
            className="rounded p-1 text-dim transition-colors hover:bg-white/[0.04] hover:text-ink"
          >
            <X className="h-4 w-4" />
          </button>
        </header>

        <div className="px-4 py-4">
          {/* 两端 */}
          <div className="flex items-center gap-2 rounded border border-line bg-bg px-3 py-2.5">
            <span className="truncate font-mono text-[12px] text-ink">{fromName}</span>
            <ArrowRight className="h-3.5 w-3.5 shrink-0 text-dim" />
            <span className="truncate font-mono text-[12px] text-ink">{toName}</span>
          </div>
          <div className="mt-1.5 text-[11px] text-dim">
            {isDraft ? (
              <>决策部会收到「让「{fromName}」能用「{toName}」」这个请求，并判断能不能打通。</>
            ) : isPending ? (
              <>决策部正在判断能不能打通，虚线表示请求还没结果。</>
            ) : null}
          </div>

          {/* 草稿：可写说明 */}
          {isDraft ? (
            <div className="mt-3">
              <label className="block text-[11px] text-dim" htmlFor="link-note">
                补充说明（可选）
              </label>
              <textarea
                id="link-note"
                ref={noteRef}
                value={note}
                onChange={(e) => setNote(e.target.value)}
                rows={3}
                placeholder="比如：只在需要查文件时才调用它，不要每次都问"
                spellCheck={false}
                className="mt-1 w-full resize-none rounded border border-line bg-bg px-2.5 py-1.5 text-[12px] text-ink outline-none transition-colors focus:border-accent/60"
              />
            </div>
          ) : null}

          {/* 结果 */}
          {request.status === 'ok' ? (
            <div className="mt-3 rounded border border-ok/30 bg-ok/[0.05] px-3 py-2">
              <div className="flex items-baseline justify-between gap-2">
                <div className="text-[11px] text-ok">已打通</div>
                {elapsedMs !== null ? (
                  <div className="font-mono text-[10px] text-dim">{(elapsedMs / 1000).toFixed(1)}s</div>
                ) : null}
              </div>
              {request.result ? (
                <div className="mt-1 whitespace-pre-wrap text-[11px] text-ink/90">{request.result}</div>
              ) : null}
            </div>
          ) : null}

          {request.status === 'failed' ? (
            <div className="mt-3 rounded border border-err/30 bg-err/[0.05] px-3 py-2">
              <div className="flex items-baseline justify-between gap-2">
                <div className="text-[11px] text-err">
                  没打通
                  {request.decidedBy === 'rule' ? (
                    <span className="ml-2 font-mono text-[10px] text-dim">本地规则</span>
                  ) : request.decidedBy === 'llm' ? (
                    <span className="ml-2 font-mono text-[10px] text-dim">决策部判断</span>
                  ) : null}
                </div>
                {elapsedMs !== null ? (
                  <div className="font-mono text-[10px] text-dim">{(elapsedMs / 1000).toFixed(1)}s</div>
                ) : null}
              </div>
              <div className="mt-1 whitespace-pre-wrap text-[11px] text-ink/90">
                {request.error || '决策部没有给出原因'}
              </div>
            </div>
          ) : null}

          {request.status === 'cancelled' ? (
            <div className="mt-3 rounded border border-line2 bg-bg px-3 py-2">
              <div className="text-[11px] text-dim">你取消了这次判断，没有拿到结论。</div>
              <div className="mt-1 text-[11px] text-dim/80">
                这条连接还留在图上（灰色虚线），可以点它重新判断，也可以删掉。
              </div>
            </div>
          ) : null}

          {/*
            五道闸门：**成功和失败都要显示**。
            失败时它回答了「卡在哪」，成功时它证明「为什么可以」——
            两种都是用户做决定需要的信息。
          */}
          {request.gates?.length ? (
            <div className="mt-3 rounded border border-line bg-bg px-3 py-2">
              <div className="flex items-baseline justify-between gap-2">
                <div className="text-[11px] text-ink/90">
                  闸门
                  <span className="ml-1.5 text-[10px] text-dim">
                    {request.gates.filter((g) => g.pass).length}/{request.gates.length} 通过
                  </span>
                </div>
              </div>
              <ol className="mt-1.5 space-y-1">
                {request.gates.map((g, i) => (
                  <li key={`${g.gate}-${i}`} className="flex items-baseline gap-1.5 text-[11px]">
                    <span className="w-3 shrink-0 text-right font-mono text-[10px] text-dim">
                      {i + 1}
                    </span>
                    <span
                      className={`shrink-0 ${g.pass ? 'text-ink/90' : 'text-err'}`}
                      title={g.detail}
                    >
                      {g.gate}
                    </span>
                    <span
                      className={`shrink-0 rounded px-1 text-[9px] ${
                        g.by === 'llm' ? 'bg-accent/15 text-accent' : 'bg-white/[0.06] text-dim'
                      }`}
                      title={
                        g.by === 'llm' ? '决策部（模型）判的，耗时 3-13 秒' : '本地规则判的，秒回'
                      }
                    >
                      {g.by === 'llm' ? '模型' : '规则'}
                    </span>
                    <span className={`ml-auto shrink-0 text-[10px] ${g.pass ? 'text-ok' : 'text-err'}`}>
                      {g.pass ? '✓' : '✗'}
                    </span>
                  </li>
                ))}
              </ol>
              {/* 每道闸门的具体说明折叠在下面 —— 想看细节的人能看到，
                  不想看的人不被长文本淹没。 */}
              <details className="mt-1.5">
                <summary className="cursor-pointer text-[10px] text-dim hover:text-ink/80">
                  展开每道闸门的说明
                </summary>
                <div className="mt-1 space-y-1">
                  {request.gates.map((g, i) => (
                    <div key={`d-${g.gate}-${i}`} className="text-[10px] leading-relaxed">
                      <span className={g.pass ? 'text-dim' : 'text-err'}>{g.gate}：</span>
                      <span className="text-dim/80">{g.detail}</span>
                    </div>
                  ))}
                </div>
              </details>
              {(() => {
                const first = request.gates.find((g) => !g.pass)
                if (!first) return null
                return (
                  <div className="mt-1.5 text-[10px] text-dim/80">
                    卡在「{first.gate}」。
                    {first.by === 'rule'
                      ? '本地规则拦的，改配置能解决。'
                      : '模型判断的，可能要换个接法。'}
                  </div>
                )
              })()}
            </div>
          ) : null}

          {/*
            待确认的变更：过了**全部**闸门，可以直接应用。
            与下面「建议的配置变更」的区别：那些是模型随口提的，
            可能不在白名单里；这些已经过了字段校验与风险评估。
          */}
          {request.status === 'ok' && request.pendingChanges?.length ? (
            <div className="mt-3 rounded border border-ok/30 bg-ok/[0.05] px-3 py-2">
              <div className="flex items-baseline justify-between gap-2">
                <div className="text-[11px] text-ok">待确认的变更</div>
                <div className="text-[10px] text-dim">已过全部闸门</div>
              </div>
              <div className="mt-1.5 space-y-1.5">
                {request.pendingChanges.map((c, i) => (
                  <div key={`${c.path}-${i}`} className="text-[11px]">
                    <div className="flex items-baseline gap-1.5">
                      <span className="break-all font-mono text-dim">{c.path}</span>
                      <span
                        className={`ml-auto shrink-0 rounded px-1 text-[9px] ${
                          c.reload === 'hot' ? 'bg-ok/15 text-ok' : 'bg-accent/15 text-accent'
                        }`}
                        title={c.reload === 'hot' ? '存盘即生效' : '需要重启 Jarvis'}
                      >
                        {c.reload === 'hot' ? '热加载' : '需重启'}
                      </span>
                    </div>
                    <div className="break-all font-mono text-ink/90">
                      = {formatPendingValue(c.value)}
                    </div>
                  </div>
                ))}
              </div>
              <div className="mt-2 flex items-center justify-between gap-2">
                <span className="text-[10px] text-dim">还没写入配置文件，需要你确认。</span>
                <a
                  href="#settings"
                  onClick={(e) => {
                    e.preventDefault()
                    window.location.hash = '#settings'
                    onDismiss()
                  }}
                  className="shrink-0 rounded border border-ok/50 px-2 py-0.5 text-[11px] text-ok transition-colors hover:bg-ok/[0.1]"
                >
                  去设置页确认 →
                </a>
              </div>
            </div>
          ) : null}

          {/*
            建议的配置变更：只在成功且有变更时出现。
            **不自动应用** —— path 是模型给的，可能不在 schema 里。
          */}
          {request.status === 'ok' && request.configChanges?.length ? (
            <div className="mt-3 rounded border border-accent/30 bg-accent/[0.04] px-3 py-2">
              <div className="text-[11px] text-accent">建议的配置变更</div>
              <div className="mt-1.5 space-y-1">
                {request.configChanges.map((c, i) => (
                  <div key={`${c.path}-${i}`} className="flex items-baseline gap-2 text-[11px]">
                    <span className="shrink-0 break-all font-mono text-dim">{c.path}</span>
                    <span className="text-dim">=</span>
                    <span className="min-w-0 break-all font-mono text-ink/90">{c.value}</span>
                  </div>
                ))}
              </div>
              <div className="mt-2 flex items-center justify-between gap-2">
                <span className="text-[10px] text-dim">
                  没有自动改配置 —— 路径可能不存在，请你确认。
                </span>
                <a
                  href="#settings"
                  onClick={(e) => {
                    // 不刷新页面：把跳转交给外壳的 hash 监听。
                    e.preventDefault()
                    window.location.hash = '#settings'
                    onDismiss()
                  }}
                  className="shrink-0 rounded border border-accent/50 px-2 py-0.5 text-[11px] text-accent transition-colors hover:bg-accent/[0.1]"
                >
                  去设置页应用 →
                </a>
              </div>
            </div>
          ) : null}

          {isPending ? (
            <div className="mt-3 rounded border border-line bg-bg px-3 py-2">
              <div className="flex items-center gap-2 text-[11px] text-dim">
                <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-accent" />
                <span>
                  {waitSecs >= SLOW_AFTER_S ? '决策部正在判断…' : '等待中…'}
                  {waitSecs >= SLOW_AFTER_S ? (
                    <span className="ml-1 font-mono text-[10px] text-dim/80">（已等 {waitSecs} 秒）</span>
                  ) : null}
                </span>
              </div>
              <div className="mt-1 text-[10px] text-dim/70">
                走模型判断通常要 3-13 秒，本地规则命中会立刻返回。
              </div>
              {waitSecs >= STUCK_AFTER_S ? (
                <div className="mt-1 text-[10px] text-warn">
                  还在等。可以取消 —— 取消不会把这条连接判成失败。
                </div>
              ) : null}
            </div>
          ) : null}
        </div>

        <footer className="flex items-center justify-end gap-2 border-t border-line px-4 py-3">
          {isDraft ? (
            <>
              <button
                type="button"
                onClick={onCancel}
                className="rounded border border-line px-3 py-1 text-[12px] text-dim transition-colors hover:border-line2 hover:text-ink"
              >
                取消
              </button>
              <button
                type="button"
                onClick={() => onSubmit(note)}
                className="rounded border border-accent/50 bg-accent/[0.08] px-3 py-1 text-[12px] text-accent transition-colors hover:bg-accent/[0.14]"
              >
                交给决策部
              </button>
            </>
          ) : isPending ? (
            <>
              <span className="mr-auto font-mono text-[10px] text-dim">
                {waitSecs > 0 ? `${waitSecs}s` : ''}
              </span>
              <button
                type="button"
                onClick={onCancelWait}
                className="rounded border border-line px-3 py-1 text-[12px] text-dim transition-colors hover:border-err/50 hover:text-err"
              >
                取消等待
              </button>
            </>
          ) : (
            <button
              type="button"
              onClick={onDismiss}
              className="rounded border border-line px-3 py-1 text-[12px] text-dim transition-colors hover:border-line2 hover:text-ink"
            >
              知道了
            </button>
          )}
        </footer>
      </div>
    </div>
  )
}

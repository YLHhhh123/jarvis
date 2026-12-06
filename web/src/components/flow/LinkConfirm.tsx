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
 */

import { useEffect, useRef, useState } from 'react'
import { X, ArrowRight } from 'lucide-react'
import type { BlockId, LinkRequest } from './linkTypes'

export interface LinkConfirmProps {
  /** `null` = 不显示。 */
  request: LinkRequest | null
  /** 用来显示两端的可读名字。 */
  nameOf: (id: BlockId) => string
  onCancel: () => void
  onSubmit: (note: string) => void
  /** 失败/成功后的关闭。 */
  onDismiss: () => void
}

export function LinkConfirm({ request, nameOf, onCancel, onSubmit, onDismiss }: LinkConfirmProps) {
  const [note, setNote] = useState('')
  const noteRef = useRef<HTMLTextAreaElement | null>(null)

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
            {isDraft ? '要打通这两个吗' : request.status === 'pending' ? '已交给决策部' : '结果'}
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
            ) : request.status === 'pending' ? (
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
              <div className="text-[11px] text-ok">已打通</div>
              {request.result ? (
                <div className="mt-1 whitespace-pre-wrap text-[11px] text-ink/90">{request.result}</div>
              ) : null}
            </div>
          ) : null}

          {request.status === 'failed' ? (
            <div className="mt-3 rounded border border-err/30 bg-err/[0.05] px-3 py-2">
              <div className="text-[11px] text-err">没打通</div>
              <div className="mt-1 whitespace-pre-wrap text-[11px] text-ink/90">
                {request.error || '决策部没有给出原因'}
              </div>
            </div>
          ) : null}

          {request.status === 'pending' ? (
            <div className="mt-3 flex items-center gap-2 text-[11px] text-dim">
              <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-accent" />
              等待中…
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

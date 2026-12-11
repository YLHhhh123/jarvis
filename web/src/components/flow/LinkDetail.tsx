/**
 * 一条连接的详情面板。
 *
 * ## 为什么点连线要能看到详情
 *
 * 连接画出来之后，用户能记住的信息只有「这两个之间有条线」。
 * 而一条连接真正的价值在它**为什么成立**：决策部说可以的原因、
 * 建议改的配置、以及耗时。这些在图上画不出来，只能在这里看。
 *
 * ## 为什么删除放在这里
 *
 * 删连接的入口只应该有一个 —— 用户先看见「我要删的是哪条」，
 * 再按下删除。给虚线加 hover 删除按钮会让误删变成一次手滑的事。
 */

import { Trash2, X, ArrowRight } from 'lucide-react'
import type { BlockId, LinkRequest } from './linkTypes'
import { formatPendingValue } from './linkTypes'

/** 状态 → 中文标签 + 颜色类。 */
const STATUS: Record<
  LinkRequest['status'],
  { label: string; text: string; border: string; bg: string }
> = {
  draft: { label: '草稿', text: 'text-dim', border: 'border-line2', bg: 'bg-bg' },
  pending: { label: '判断中', text: 'text-accent', border: 'border-accent/40', bg: 'bg-accent/[0.04]' },
  ok: { label: '已打通', text: 'text-ok', border: 'border-ok/30', bg: 'bg-ok/[0.05]' },
  failed: { label: '没打通', text: 'text-err', border: 'border-err/30', bg: 'bg-err/[0.05]' },
  cancelled: { label: '已取消', text: 'text-dim', border: 'border-line2', bg: 'bg-bg' },
}

export interface LinkDetailProps {
  link: LinkRequest
  nameOf: (id: BlockId) => string
  /** 打开确认面板（可重新判断 / 查看结果）。 */
  onOpen: () => void
  onRemove: () => void
  onClose: () => void
}

export function LinkDetail({ link, nameOf, onOpen, onRemove, onClose }: LinkDetailProps) {
  const st = STATUS[link.status]
  const elapsedMs =
    link.startedAt && link.settledAt ? link.settledAt - link.startedAt : null
  const detail = link.result ?? link.error

  return (
    <aside className="flex w-full shrink-0 flex-col border-t border-line bg-panel lg:w-[320px] lg:border-l lg:border-t-0">
      <header className="flex items-center justify-between border-b border-line px-3.5 py-2.5">
        <div className="flex items-center gap-2">
          <span className="text-[12px] text-ink">连接</span>
          <span className={`rounded border px-1.5 py-0.5 text-[10px] ${st.border} ${st.text}`}>
            {st.label}
          </span>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="关闭"
          className="rounded p-1 text-dim transition-colors hover:bg-white/[0.04] hover:text-ink"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </header>

      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto px-3.5 py-3">
        {/* 两端 */}
        <div>
          <div className="text-[10px] text-dim">方向</div>
          <div className="mt-1 flex items-center gap-1.5 rounded border border-line bg-bg px-2.5 py-2">
            <span className="truncate font-mono text-[11px] text-ink">{nameOf(link.from)}</span>
            <ArrowRight className="h-3 w-3 shrink-0 text-dim" />
            <span className="truncate font-mono text-[11px] text-ink">{nameOf(link.to)}</span>
          </div>
          <div className="mt-1 text-[10px] text-dim/80">
            「{nameOf(link.from)}」能调用「{nameOf(link.to)}」
          </div>
        </div>

        {/* 元信息 */}
        <div className="space-y-1 rounded border border-line bg-bg px-2.5 py-2">
          <Row k="连接 id" v={link.id} mono />
          {link.decidedBy ? (
            <Row k="判定方" v={link.decidedBy === 'rule' ? '本地规则' : '决策部（模型）'} />
          ) : null}
          {elapsedMs !== null ? (
            <Row k="耗时" v={`${(elapsedMs / 1000).toFixed(2)}s`} mono />
          ) : null}
        </div>

        {/* 用户说明 */}
        {link.note ? (
          <div>
            <div className="text-[10px] text-dim">补充说明</div>
            <div className="mt-1 whitespace-pre-wrap rounded border border-line bg-bg px-2.5 py-2 text-[11px] text-ink/90">
              {link.note}
            </div>
          </div>
        ) : null}

        {/* 决策部原文 */}
        {detail ? (
          <div>
            <div className="text-[10px] text-dim">{link.status === 'ok' ? '决策部说明' : '原因'}</div>
            <div
              className={`mt-1 whitespace-pre-wrap rounded border px-2.5 py-2 text-[11px] text-ink/90 ${st.border} ${st.bg}`}
            >
              {detail}
            </div>
          </div>
        ) : null}

        {/* 五道闸门 */}
        {link.gates?.length ? (
          <div>
            <div className="text-[10px] text-dim">
              闸门
              <span className="ml-1 text-dim/60">
                （{link.gates.filter((g) => g.pass).length}/{link.gates.length} 通过）
              </span>
            </div>
            <ol className="mt-1 space-y-1">
              {link.gates.map((g, i) => (
                <li
                  key={`${g.gate}-${i}`}
                  className={`rounded border px-2.5 py-1.5 ${
                    g.pass ? 'border-line bg-bg' : 'border-err/40 bg-err/[0.05]'
                  }`}
                >
                  <div className="flex items-center gap-1.5">
                    {/* 序号让人一眼看出卡在第几道 */}
                    <span className="shrink-0 font-mono text-[10px] text-dim">{i + 1}</span>
                    <span
                      className={`shrink-0 text-[11px] ${g.pass ? 'text-ink/90' : 'text-err'}`}
                    >
                      {g.gate}
                    </span>
                    <span
                      className={`shrink-0 rounded px-1 text-[9px] ${
                        g.by === 'llm'
                          ? 'bg-accent/15 text-accent'
                          : 'bg-white/[0.06] text-dim'
                      }`}
                      title={
                        g.by === 'llm'
                          ? '决策部（模型）判的，耗时 3-13 秒'
                          : '本地规则判的，秒回'
                      }
                    >
                      {g.by === 'llm' ? '模型' : '规则'}
                    </span>
                    <span className={`ml-auto shrink-0 text-[10px] ${g.pass ? 'text-ok' : 'text-err'}`}>
                      {g.pass ? '通过' : '未过'}
                    </span>
                  </div>
                  <div className="mt-0.5 pl-4 text-[10px] leading-relaxed text-dim">{g.detail}</div>
                </li>
              ))}
            </ol>
            {/* 第一道没过的闸门才是用户该处理的 —— 说清楚 */}
            {(() => {
              const first = link.gates.find((g) => !g.pass)
              if (!first) return null
              return (
                <div className="mt-1 text-[10px] text-dim/80">
                  卡在「{first.gate}」。
                  {first.by === 'rule'
                    ? '这条是本地规则拦的，改配置能解决。'
                    : '这条是模型判断的，可能要换个接法。'}
                </div>
              )
            })()}
          </div>
        ) : null}

        {/* 待确认的变更（过了全部闸门） */}
        {link.pendingChanges?.length ? (
          <div>
            <div className="flex items-baseline gap-1.5">
              <span className="text-[10px] text-ok">待确认的变更</span>
              <span className="text-[10px] text-dim/60">（还没写入配置文件）</span>
            </div>
            <div className="mt-1 space-y-1 rounded border border-ok/30 bg-ok/[0.05] px-2.5 py-2">
              {link.pendingChanges.map((c, i) => (
                <div key={`${c.path}-${i}`} className="text-[11px]">
                  <div className="flex items-baseline gap-1.5">
                    <span className="break-all font-mono text-dim">{c.path}</span>
                    {/* reload 决定用户改完要不要重启 —— 这个信息不能省 */}
                    <span
                      className={`ml-auto shrink-0 rounded px-1 text-[9px] ${
                        c.reload === 'hot'
                          ? 'bg-ok/15 text-ok'
                          : 'bg-accent/15 text-accent'
                      }`}
                      title={
                        c.reload === 'hot'
                          ? '存盘即生效，不用重启'
                          : '需要重启 Jarvis 才生效'
                      }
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
            <a
              href="#settings"
              onClick={(e) => {
                e.preventDefault()
                window.location.hash = '#settings'
              }}
              className="mt-1.5 inline-block text-[11px] text-ok transition-opacity hover:opacity-80"
            >
              去设置页确认并应用 →
            </a>
          </div>
        ) : null}

        {/* 建议的配置变更 */}
        {link.configChanges?.length ? (
          <div>
            <div className="text-[10px] text-accent">建议的配置变更</div>
            <div className="mt-1 space-y-1 rounded border border-accent/30 bg-accent/[0.04] px-2.5 py-2">
              {link.configChanges.map((c, i) => (
                <div key={`${c.path}-${i}`} className="text-[11px]">
                  <div className="break-all font-mono text-dim">{c.path}</div>
                  <div className="break-all font-mono text-ink/90">= {c.value}</div>
                </div>
              ))}
            </div>
            <a
              href="#settings"
              onClick={(e) => {
                e.preventDefault()
                window.location.hash = '#settings'
              }}
              className="mt-1.5 inline-block text-[11px] text-accent transition-opacity hover:opacity-80"
            >
              去设置页应用 →
            </a>
          </div>
        ) : null}
      </div>

      <footer className="flex items-center justify-between gap-2 border-t border-line px-3.5 py-2.5">
        <button
          type="button"
          onClick={onRemove}
          className="inline-flex items-center gap-1 rounded border border-line px-2.5 py-1 text-[11px] text-dim transition-colors hover:border-err/50 hover:text-err"
        >
          <Trash2 className="h-3 w-3" />
          删除这条连接
        </button>
        <button
          type="button"
          onClick={onOpen}
          className="rounded border border-accent/50 bg-accent/[0.08] px-2.5 py-1 text-[11px] text-accent transition-colors hover:bg-accent/[0.14]"
        >
          详细结果
        </button>
      </footer>
    </aside>
  )
}

function Row({ k, v, mono }: { k: string; v: string; mono?: boolean }) {
  return (
    <div className="flex items-baseline justify-between gap-3 text-[11px]">
      <span className="shrink-0 text-dim">{k}</span>
      <span className={`truncate text-right ${mono ? 'font-mono' : ''} text-ink/90`} title={v}>
        {v}
      </span>
    </div>
  )
}

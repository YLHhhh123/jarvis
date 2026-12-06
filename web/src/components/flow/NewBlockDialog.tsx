/**
 * 新建工具块的对话框。
 *
 * ## 为什么是弹窗而不是在画布上直接打字
 *
 * 画布上直接输入要处理：拖拽冲突、输入法、焦点丢失、Esc 取消……
 * 而新建一个块本来就需要填 2-3 个字段（名字、类型、地址），
 * 弹窗把这件事收在一个地方，比在画布上做「就地编辑」稳。
 *
 * ## 为什么 `kind` 要选而不是让用户自由输入
 *
 * 决策部要判断「这两个能不能打通」。判断依据不能只有名字 ——
 * 「一个 MCP 服务」和「一个 curl 命令」的接入方式完全不同。
 * 给出有限选项，请求正文才写得出来，后端也才知道该配什么。
 */

import { useEffect, useRef, useState } from 'react'
import { X } from 'lucide-react'
import type { ToolBlock } from './linkTypes'

const KINDS: Array<{ id: ToolBlock['kind']; label: string; hint: string; placeholder: string }> = [
  {
    id: 'mcp',
    label: 'MCP 服务',
    hint: 'Model Context Protocol 服务端，提供工具给决策部调用',
    placeholder: 'npx -y @modelcontextprotocol/server-filesystem /tmp',
  },
  {
    id: 'script',
    label: '脚本',
    hint: '本地可执行文件，执行部可以直接跑',
    placeholder: '/usr/local/bin/my-tool --flag',
  },
  {
    id: 'http',
    label: 'HTTP 接口',
    hint: '外部 REST 接口，决策部或执行部通过 HTTP 调用',
    placeholder: 'https://api.example.com/v1',
  },
  {
    id: 'unknown',
    label: '还不确定',
    hint: '只知道需要这么个东西，具体怎么接交给决策部判断',
    placeholder: '',
  },
]

export interface NewBlockDialogProps {
  open: boolean
  onClose: () => void
  onCreate: (draft: Omit<ToolBlock, 'id' | 'createdAt'>) => void
  /**
   * 已有的块 —— 给了就是**编辑**模式。
   *
   * 为什么复用同一个组件而不是另写一个编辑弹窗：字段完全一样，
   * 区别只有「预填 / 标题 / 按钮文案」三处。复制一份就等于
   * 「加了新字段，忘了改另一边」。
   */
  initial?: ToolBlock
}

export function NewBlockDialog({ open, onClose, onCreate, initial }: NewBlockDialogProps) {
  const editing = initial !== undefined
  const [title, setTitle] = useState('')
  const [subtitle, setSubtitle] = useState('')
  const [kind, setKind] = useState<ToolBlock['kind']>('mcp')
  const [target, setTarget] = useState('')
  const [touched, setTouched] = useState(false)
  const titleRef = useRef<HTMLInputElement | null>(null)

  // 打开时聚焦标题框；编辑模式预填现有值，新建模式清空。
  useEffect(() => {
    if (!open) return
    setTitle(initial?.title ?? '')
    setSubtitle(initial?.subtitle ?? '')
    setKind(initial?.kind ?? 'mcp')
    setTarget(initial?.target ?? '')
    setTouched(false)
    // 下一个 tick 再聚焦：对话框刚挂载时元素还没布局完。
    const t = setTimeout(() => titleRef.current?.focus(), 0)
    return () => clearTimeout(t)
    // initial 的引用变化不该重置正在输入的草稿 —— 只在「打开」这一刻取一次值。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open])

  // Esc 关闭。
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  if (!open) return null

  const kindMeta = KINDS.find((k) => k.id === kind)!
  const titleError = touched && !title.trim() ? '给它起个名字，决策部才知道你在说什么' : null
  const canSubmit = title.trim().length > 0

  const submit = () => {
    setTouched(true)
    if (!canSubmit) return
    onCreate({
      title: title.trim(),
      subtitle: subtitle.trim() || kindMeta.label,
      kind,
      target: target.trim(),
    })
    onClose()
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 px-4"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={editing ? '编辑工具块' : '新建工具块'}
        className="w-full max-w-[460px] rounded-lg border border-line2 bg-panel shadow-2xl"
      >
        <header className="flex items-center justify-between border-b border-line px-4 py-3">
          <div className="text-[13px] text-ink">{editing ? '编辑工具块' : '新建工具块'}</div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="rounded p-1 text-dim transition-colors hover:bg-white/[0.04] hover:text-ink"
          >
            <X className="h-4 w-4" />
          </button>
        </header>

        <div className="space-y-3.5 px-4 py-4">
          <div>
            <label className="block text-[11px] text-dim" htmlFor="blk-title">
              名字
            </label>
            <input
              id="blk-title"
              ref={titleRef}
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault()
                  submit()
                }
              }}
              placeholder="比如：文件搜索、网页抓取、数据库查询"
              spellCheck={false}
              className="mt-1 w-full rounded border border-line bg-bg px-2.5 py-1.5 text-[12px] text-ink outline-none transition-colors focus:border-accent/60"
            />
            {titleError ? <div className="mt-1 text-[11px] text-err">{titleError}</div> : null}
          </div>

          <div>
            <div className="text-[11px] text-dim">类型</div>
            <div className="mt-1 grid grid-cols-2 gap-1.5">
              {KINDS.map((k) => (
                <button
                  key={k.id}
                  type="button"
                  onClick={() => setKind(k.id)}
                  className={`rounded border px-2.5 py-1.5 text-left transition-colors ${
                    kind === k.id
                      ? 'border-accent/60 bg-accent/[0.06] text-ink'
                      : 'border-line text-dim hover:border-line2 hover:text-ink'
                  }`}
                >
                  <div className="text-[12px]">{k.label}</div>
                </button>
              ))}
            </div>
            <div className="mt-1.5 text-[11px] text-dim">{kindMeta.hint}</div>
          </div>

          {kind !== 'unknown' ? (
            <div>
              <label className="block text-[11px] text-dim" htmlFor="blk-target">
                {kind === 'http' ? '地址' : '命令'}
              </label>
              <input
                id="blk-target"
                value={target}
                onChange={(e) => setTarget(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    submit()
                  }
                }}
                placeholder={kindMeta.placeholder}
                spellCheck={false}
                className="mt-1 w-full rounded border border-line bg-bg px-2.5 py-1.5 font-mono text-[11px] text-ink outline-none transition-colors focus:border-accent/60"
              />
              <div className="mt-1 text-[11px] text-dim">
                可以留空 —— 决策部会按类型自己找合适的接法
              </div>
            </div>
          ) : null}

          <div>
            <label className="block text-[11px] text-dim" htmlFor="blk-sub">
              说明（可选）
            </label>
            <input
              id="blk-sub"
              value={subtitle}
              onChange={(e) => setSubtitle(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault()
                  submit()
                }
              }}
              placeholder="一句话说清它能干什么"
              spellCheck={false}
              className="mt-1 w-full rounded border border-line bg-bg px-2.5 py-1.5 text-[12px] text-ink outline-none transition-colors focus:border-accent/60"
            />
          </div>
        </div>

        <footer className="flex items-center justify-between border-t border-line px-4 py-3">
          <span className="text-[11px] text-dim">
            {editing ? '改完不影响已有的连接' : '创建后可以拖到任意位置'}
          </span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded border border-line px-3 py-1 text-[12px] text-dim transition-colors hover:border-line2 hover:text-ink"
            >
              取消
            </button>
            <button
              type="button"
              onClick={submit}
              disabled={!canSubmit}
              className="rounded border border-accent/50 bg-accent/[0.08] px-3 py-1 text-[12px] text-accent transition-colors hover:bg-accent/[0.14] disabled:border-line disabled:bg-transparent disabled:text-dim disabled:opacity-50"
            >
              {editing ? '保存' : '创建'}
            </button>
          </div>
        </footer>
      </div>
    </div>
  )
}

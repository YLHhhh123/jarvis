/**
 * 左侧会话列表：新建 / 切换 / 删除。
 *
 * 删除会真的调 `DELETE /v1/session/{id}` 清后端历史 —— 前端删本地消息
 * 而后端留着，等于换一句「你记得我说过什么」又全想起来。
 */

import { Plus, Trash2 } from 'lucide-react'
import type { UiSession } from '../../api/types'
import { shortTime } from '../../lib/format'

export interface SessionListProps {
  sessions: UiSession[]
  activeId: string
  onSelect: (id: string) => void
  onCreate: () => void
  onRemove: (id: string) => void
}

export function SessionList({ sessions, activeId, onSelect, onCreate, onRemove }: SessionListProps) {
  return (
    <aside className="flex h-full w-full flex-col border-r border-line bg-panel md:w-[248px]">
      <div className="flex items-center justify-between border-b border-line px-4 py-3">
        <span className="text-[11px] text-dim">会话</span>
        <button
          type="button"
          onClick={onCreate}
          aria-label="新建会话"
          className="inline-flex items-center gap-1 rounded border border-line px-2 py-1 text-[11px] text-dim transition-colors hover:border-line2 hover:text-ink"
        >
          <Plus className="h-3 w-3" />
          新建
        </button>
      </div>

      <ul className="flex-1 overflow-y-auto p-2">
        {sessions.map((s) => {
          const active = s.id === activeId
          return (
            <li key={s.id}>
              <div
                className={`group flex items-start justify-between gap-2 rounded px-2.5 py-2 transition-colors ${
                  active ? 'bg-white/[0.045]' : 'hover:bg-white/[0.025]'
                }`}
              >
                <button
                  type="button"
                  onClick={() => onSelect(s.id)}
                  className="min-w-0 flex-1 text-left outline-none"
                >
                  <div className={`truncate text-[12px] ${active ? 'text-ink' : 'text-ink/80'}`}>{s.title}</div>
                  <div className="mt-0.5 flex items-center gap-1.5 font-mono text-[10px] text-dim">
                    <span className="truncate" title={s.id}>
                      {s.id}
                    </span>
                  </div>
                  <div className="mt-0.5 font-mono text-[10px] text-dim/80">{shortTime(s.updatedAt)}</div>
                </button>
                <button
                  type="button"
                  onClick={() => onRemove(s.id)}
                  aria-label={`删除会话 ${s.title}`}
                  title="删除并清空后端历史"
                  className="mt-0.5 rounded p-1 text-dim opacity-0 transition-colors hover:bg-err/10 hover:text-err focus:opacity-100 group-hover:opacity-100"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            </li>
          )
        })}
      </ul>

      <div className="border-t border-line px-4 py-2.5 text-[10px] leading-relaxed text-dim">
        删除会调 <span className="font-mono">DELETE /v1/session/&#123;id&#125;</span> 清后端历史
      </div>
    </aside>
  )
}

/**
 * 快速测试：几个预设 prompt，一键发到当前会话。
 *
 * 发送走的是与对话页完全相同的那条路径（同一个 `send`），
 * 所以流式、阶段时间线、请求日志都跟手打一致。
 */

import { useState } from 'react'
import { Send } from 'lucide-react'

const PRESETS: Array<{ label: string; prompt: string }> = [
  { label: '你好', prompt: '你好' },
  { label: '列出当前目录', prompt: '列出当前目录' },
  { label: '你记得我说过什么', prompt: '你记得我说过什么？' },
]

export function QuickTest({
  disabled,
  streaming,
  onSend,
}: {
  disabled: boolean
  streaming: boolean
  onSend: (text: string) => void
}) {
  const [last, setLast] = useState<string | null>(null)

  return (
    <section className="rounded-lg border border-line bg-panel">
      <header className="flex items-center justify-between border-b border-line px-4 py-3">
        <div className="flex items-center gap-2">
          <h2 className="text-[12px] font-medium text-ink">快速测试</h2>
          <span className="font-mono text-[10px] text-dim">POST /v1/chat/completions · SSE</span>
        </div>
        {streaming ? <span className="text-[10px] text-accent">发送中</span> : null}
      </header>

      <div className="p-4">
        <div className="flex flex-wrap gap-2">
          {PRESETS.map((p) => (
            <button
              key={p.label}
              type="button"
              disabled={disabled || streaming}
              onClick={() => {
                setLast(p.prompt)
                onSend(p.prompt)
              }}
              className="inline-flex items-center gap-1.5 rounded border border-line px-3 py-1.5 text-[12px] text-ink/90 transition-colors hover:border-accent/50 hover:text-accent disabled:cursor-not-allowed disabled:opacity-40"
            >
              <Send className="h-3 w-3" />
              {p.label}
            </button>
          ))}
        </div>
        <div className="mt-3 text-[11px] text-dim">
          {disabled
            ? '后端未连接，按钮已禁用'
            : last
              ? `上次发送：${last}（结果在「对话」页）`
              : '点了之后消息会进当前会话，去「对话」看回复，去「连线图」看数据流'}
        </div>
      </div>
    </section>
  )
}

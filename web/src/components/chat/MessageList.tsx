/**
 * 消息列表。
 *
 * 视觉方向：终端感而不是微信气泡 —— 左对齐 / 右对齐 + 细微背景差，
 * 不用圆角大色块、不用头像。唯一的「花活」是流式时的光标。
 */

import { useEffect, useRef, useState } from 'react'
import { AlertCircle, Volume2, Loader2 } from 'lucide-react'
import type { UiMessage } from '../../api/types'
import { clock, duration } from '../../lib/format'
import { postSpeech } from '../../api/client'

function SpeakButton({ text }: { text: string }) {
  const [state, setState] = useState<'idle' | 'loading' | 'playing' | 'error'>('idle')
  const [note, setNote] = useState<string | null>(null)
  const audioRef = useRef<HTMLAudioElement | null>(null)
  const urlRef = useRef<string | null>(null)

  useEffect(() => {
    return () => {
      audioRef.current?.pause()
      if (urlRef.current) URL.revokeObjectURL(urlRef.current)
    }
  }, [])

  const stop = () => {
    audioRef.current?.pause()
    audioRef.current = null
    if (urlRef.current) {
      URL.revokeObjectURL(urlRef.current)
      urlRef.current = null
    }
    setState('idle')
  }

  const play = async () => {
    if (state === 'playing' || state === 'loading') {
      stop()
      return
    }
    setState('loading')
    setNote(null)
    try {
      const blob = await postSpeech(text)
      const url = URL.createObjectURL(blob)
      urlRef.current = url
      const audio = new Audio(url)
      audioRef.current = audio
      audio.onended = () => {
        stop()
      }
      audio.onerror = () => {
        setNote('音频无法播放')
        setState('error')
      }
      await audio.play()
      setState('playing')
    } catch (e) {
      // 后端没配 TTS 是常态，400 的文案本身已经说清了要配什么。
      const msg = e instanceof Error ? e.message : '合成失败'
      setNote(msg)
      setState('error')
    }
  }

  return (
    <span className="inline-flex items-center gap-1.5">
      <button
        type="button"
        onClick={play}
        aria-label={state === 'playing' ? '停止播放' : '朗读这条回复'}
        title={note ?? (state === 'playing' ? '停止' : '朗读')}
        className={`rounded p-1 transition-colors ${
          state === 'error'
            ? 'text-err hover:bg-err/10'
            : state === 'playing'
              ? 'text-accent hover:bg-accent/10'
              : 'text-dim hover:bg-white/[0.04] hover:text-ink'
        }`}
      >
        {state === 'loading' ? (
          <Loader2 className="h-3.5 w-3.5 animate-spin" />
        ) : (
          <Volume2 className="h-3.5 w-3.5" />
        )}
      </button>
      {note ? <span className="text-[10px] text-dim">{note}</span> : null}
    </span>
  )
}

function MessageRow({ msg }: { msg: UiMessage }) {
  const isUser = msg.role === 'user'
  return (
    <div className={`flex flex-col ${isUser ? 'items-end' : 'items-start'}`}>
      <div className="mb-1 flex flex-wrap items-center gap-2 text-[10px] text-dim">
        <span className="font-mono uppercase tracking-wider">{isUser ? '你' : 'Jarvis'}</span>
        <span className="font-mono">{clock(msg.createdAt)}</span>
        {msg.elapsedMs !== undefined ? (
          <span className="font-mono" title="后端处理这一轮的耗时">
            {duration(msg.elapsedMs)}
          </span>
        ) : null}
        {msg.executed !== undefined ? (
          <span className={`font-mono ${msg.executed ? 'text-accent' : 'text-dim'}`}>
            {msg.executed ? '已下发任务' : '未下发任务'}
          </span>
        ) : null}
      </div>

      <div
        className={`max-w-[min(46rem,86%)] whitespace-pre-wrap break-words rounded border px-3.5 py-2.5 text-[13px] leading-relaxed ${
          isUser
            ? 'border-line2 bg-white/[0.035] text-ink'
            : 'border-line bg-panel text-ink'
        }`}
      >
        {msg.content}
        {msg.streaming ? <span className="caret ml-0.5 inline-block h-[1em] w-[2px] align-text-bottom bg-accent" /> : null}
        {!msg.content && msg.streaming ? (
          <span className="text-dim">思考中</span>
        ) : null}
      </div>

      {msg.error ? (
        <div className="mt-1.5 flex items-center gap-1.5 text-[11px] text-err">
          <AlertCircle className="h-3.5 w-3.5 shrink-0" />
          <span>{msg.error}</span>
        </div>
      ) : null}

      {msg.stages && msg.stages.length > 0 ? (
        <div className="mt-1.5 flex flex-wrap gap-1.5">
          {msg.stages.map((s, i) => (
            <span
              key={`${s.stage}-${i}`}
              className={`rounded border border-line px-2 py-0.5 font-mono text-[10px] ${
                s.status === 'failed' || s.status === 'stopped'
                  ? 'text-err'
                  : s.status === 'skipped'
                    ? 'text-dim/70'
                    : 'text-dim'
              }`}
              title={`${s.stage} · ${s.status}${s.detail ? ` · ${s.detail}` : ''}`}
            >
              {s.label || s.stage.replace(/Stage$/, '')} · {duration(s.elapsed_ms)}
            </span>
          ))}
        </div>
      ) : null}

      {msg.delegations && msg.delegations.length > 0 ? (
        <div className="mt-1.5 flex flex-wrap gap-1.5">
          {msg.delegations.map((d, i) => (
            <span
              key={`${d.agent}-${i}`}
              className="rounded border border-line px-2 py-0.5 font-mono text-[10px] text-dim"
              title={`${d.agent} · ${duration(d.elapsed_ms)}${d.executed ? ' · 已执行' : ''}`}
            >
              {d.agent} · {duration(d.elapsed_ms)}
            </span>
          ))}
        </div>
      ) : null}

      {!isUser && !msg.streaming && msg.content ? (
        <div className="mt-1 flex items-center gap-2">
          <SpeakButton text={msg.content} />
        </div>
      ) : null}
    </div>
  )
}

export function MessageList({ messages }: { messages: UiMessage[] }) {
  const endRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' })
  }, [messages])

  if (messages.length === 0) {
    return (
      <div className="flex h-full items-center justify-center px-6">
        <div className="max-w-md text-center">
          <div className="text-[13px] text-ink">还没有对话</div>
          <p className="mt-2 text-[12px] leading-relaxed text-dim">
            下面输入框发一句话，或者点控制台里的「快速测试」。发出去之后切到「连线图」，
            能看到这条消息怎么流过适配器 → 决策部 → 执行部。
          </p>
        </div>
      </div>
    )
  }

  return (
    <div className="h-full overflow-y-auto px-5 py-5">
      <div className="mx-auto flex max-w-3xl flex-col gap-5">
        {messages.map((m) => (
          <MessageRow key={m.id} msg={m} />
        ))}
        <div ref={endRef} />
      </div>
    </div>
  )
}

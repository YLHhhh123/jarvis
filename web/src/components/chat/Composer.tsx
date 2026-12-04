/**
 * 输入框：Enter 发送 / Shift+Enter 换行 + 语音输入。
 *
 * 语音输入用 MediaRecorder —— 浏览器给什么容器就录什么（Chrome 是 webm/opus），
 * 直接整段 POST 给 `/v1/audio/transcriptions`。前端不做 VAD：判断「说完了」
 * 需要一套音频分析，不如让人点一下停止。
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { Mic, Square, ArrowUp, Loader2 } from 'lucide-react'
import { postTranscription } from '../../api/client'

/** 选一个浏览器真支持的容器格式，文件名后缀跟着它走 —— 上游按后缀判格式。 */
function pickMime(): { mime: string; ext: string } {
  const candidates: Array<{ mime: string; ext: string }> = [
    { mime: 'audio/webm;codecs=opus', ext: 'webm' },
    { mime: 'audio/webm', ext: 'webm' },
    { mime: 'audio/ogg;codecs=opus', ext: 'ogg' },
    { mime: 'audio/mp4', ext: 'm4a' },
  ]
  if (typeof MediaRecorder === 'undefined') return { mime: '', ext: 'webm' }
  for (const c of candidates) {
    if (MediaRecorder.isTypeSupported(c.mime)) return c
  }
  return { mime: '', ext: 'webm' }
}

export interface ComposerProps {
  disabled: boolean
  streaming: boolean
  onSend: (text: string) => void
  onStop: () => void
}

export function Composer({ disabled, streaming, onSend, onStop }: ComposerProps) {
  const [text, setText] = useState('')
  const [recording, setRecording] = useState(false)
  const [transcribing, setTranscribing] = useState(false)
  const [micNote, setMicNote] = useState<string | null>(null)
  const taRef = useRef<HTMLTextAreaElement | null>(null)
  const recorderRef = useRef<MediaRecorder | null>(null)
  const chunksRef = useRef<BlobPart[]>([])

  // 自适应高度：内容多了往上长，上限 200px。
  useEffect(() => {
    const ta = taRef.current
    if (!ta) return
    ta.style.height = 'auto'
    ta.style.height = `${Math.min(ta.scrollHeight, 200)}px`
  }, [text])

  useEffect(() => {
    return () => {
      recorderRef.current?.stream.getTracks().forEach((t) => t.stop())
    }
  }, [])

  const submit = useCallback(() => {
    const t = text.trim()
    if (!t || disabled || streaming) return
    onSend(t)
    setText('')
  }, [text, disabled, streaming, onSend])

  const startRecording = useCallback(async () => {
    setMicNote(null)
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') {
      setMicNote('浏览器不支持录音')
      return
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
      const { mime, ext } = pickMime()
      const rec = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined)
      chunksRef.current = []
      rec.ondataavailable = (e) => {
        if (e.data.size > 0) chunksRef.current.push(e.data)
      }
      rec.onstop = async () => {
        stream.getTracks().forEach((t) => t.stop())
        const blob = new Blob(chunksRef.current, { type: mime || 'audio/webm' })
        chunksRef.current = []
        setRecording(false)
        if (blob.size === 0) {
          setMicNote('没录到声音')
          return
        }
        setTranscribing(true)
        try {
          const { text: heard } = await postTranscription(blob, `recording.${ext}`)
          if (heard) {
            // 追加而不是替换：已经在打的字不该被一句话覆盖掉。
            setText((prev) => (prev ? `${prev}${prev.endsWith(' ') ? '' : ' '}${heard}` : heard))
            setMicNote(null)
          } else {
            setMicNote('没识别出内容')
          }
        } catch (e) {
          setMicNote(e instanceof Error ? e.message : '转写失败')
        } finally {
          setTranscribing(false)
        }
      }
      recorderRef.current = rec
      rec.start()
      setRecording(true)
    } catch (e) {
      setMicNote(e instanceof Error ? e.message : '拿不到麦克风')
    }
  }, [])

  const stopRecording = useCallback(() => {
    const rec = recorderRef.current
    if (rec && rec.state !== 'inactive') rec.stop()
    else setRecording(false)
  }, [])

  const toggleMic = useCallback(() => {
    if (recording) stopRecording()
    else void startRecording()
  }, [recording, startRecording, stopRecording])

  return (
    <div className="border-t border-line bg-panel px-5 py-4">
      <div className="mx-auto max-w-3xl">
        <div className="rounded-lg border border-line bg-bg px-3 py-2 transition-colors focus-within:border-line2">
          <textarea
            ref={taRef}
            rows={1}
            value={text}
            disabled={disabled}
            placeholder={disabled ? '后端未连接，无法发送' : '说点什么…  Enter 发送，Shift+Enter 换行'}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                submit()
              }
            }}
            className="w-full resize-none bg-transparent text-[13px] leading-relaxed text-ink outline-none placeholder:text-dim disabled:cursor-not-allowed"
          />

          <div className="mt-2 flex items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={toggleMic}
                disabled={disabled || transcribing}
                aria-label={recording ? '停止录音' : '语音输入'}
                title={recording ? '停止录音并转写' : '语音输入（录完点一下停止）'}
                className={`inline-flex items-center gap-1.5 rounded border px-2 py-1 text-[11px] transition-colors disabled:cursor-not-allowed disabled:opacity-40 ${
                  recording
                    ? 'border-accent/60 text-accent'
                    : 'border-line text-dim hover:border-line2 hover:text-ink'
                }`}
              >
                {transcribing ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : recording ? (
                  <Square className="h-3 w-3 fill-current" />
                ) : (
                  <Mic className="h-3.5 w-3.5" />
                )}
                <span>{transcribing ? '转写中' : recording ? '停止' : '语音'}</span>
              </button>
              {micNote ? <span className="text-[11px] text-dim">{micNote}</span> : null}
            </div>

            <div className="flex items-center gap-2">
              <span className="hidden text-[10px] text-dim sm:inline">Enter 发送 · Shift+Enter 换行</span>
              {streaming ? (
                <button
                  type="button"
                  onClick={onStop}
                  className="inline-flex items-center gap-1.5 rounded border border-line2 px-3 py-1 text-[12px] text-ink transition-colors hover:border-accent/50"
                >
                  <Square className="h-3 w-3 fill-current" />
                  停止
                </button>
              ) : (
                <button
                  type="button"
                  onClick={submit}
                  disabled={disabled || !text.trim()}
                  aria-label="发送"
                  className="inline-flex items-center gap-1.5 rounded border border-accent/50 bg-accent/10 px-3 py-1 text-[12px] text-accent transition-colors hover:bg-accent/20 disabled:cursor-not-allowed disabled:border-line disabled:bg-transparent disabled:text-dim"
                >
                  <ArrowUp className="h-3.5 w-3.5" />
                  发送
                </button>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}

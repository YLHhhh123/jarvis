/**
 * 对话部分：会话列表 + 消息列表 + 输入框。
 */

import { useJarvis } from '../../state/JarvisContext'
import { Composer } from './Composer'
import { MessageList } from './MessageList'
import { SessionList } from './SessionList'

export function ChatPage() {
  const { sessions, activeId, messages, streaming, online, selectSession, createSession, removeSession, send, stop } =
    useJarvis()

  return (
    <div className="flex h-full w-full flex-col md:flex-row">
      <div className="h-40 shrink-0 md:h-full md:w-[248px]">
        <SessionList
          sessions={sessions}
          activeId={activeId}
          onSelect={selectSession}
          onCreate={createSession}
          onRemove={(id) => void removeSession(id)}
        />
      </div>

      <div className="flex min-w-0 flex-1 flex-col">
        <div className="min-h-0 flex-1">
          <MessageList messages={messages} />
        </div>
        <Composer disabled={!online} streaming={streaming} onSend={(t) => void send(t)} onStop={stop} />
      </div>
    </div>
  )
}

/**
 * 链接块与链接请求的状态。
 *
 * ## 为什么放在 hook 里而不是 Context
 *
 * 连线图是**唯一**用这些状态的地方。放进全局 Context 会让
 * 对话页、控制台都跟着重渲染，而它们根本不关心画布上多了个块。
 * hook 的作用域刚好是 `FlowPage`。
 *
 * ## 为什么请求要能「本地失败」
 *
 * 前端可以自己判断几种明显连不上的情况（自己连自己、重复连接、
 * 目标已经有同向请求）。这些不需要劳烦决策部 —— 前端直接拒绝，
 * 虚线上照样画红叉，原因写清楚。
 * 只有前端判断不了的才发给决策部。
 */

import { useCallback, useMemo, useRef, useState } from 'react'
import type { BlockId, LinkRequest, ToolBlock } from './linkTypes'

/** 画布上新块的落位基准 —— 依次错开，避免叠在一起。 */
const SPAWN_STEP = 24
const SPAWN_ORIGIN = { x: 96, y: 24 }

export interface LinkGraph {
  blocks: ToolBlock[]
  links: LinkRequest[]
  /** 新建一个块，返回它的 id。 */
  addBlock: (draft: Omit<ToolBlock, 'id' | 'createdAt'>) => BlockId
  removeBlock: (id: BlockId) => void
  updateBlock: (id: BlockId, patch: Partial<Omit<ToolBlock, 'id' | 'createdAt'>>) => void
  /** 发起一次连接（草稿态，等用户确认）。`null` = 前端就能判断出连不上。 */
  beginLink: (from: BlockId, to: BlockId) => LinkRequest | null
  /** 草稿 → 待发。真正发请求由调用方做。 */
  confirmLink: (id: string, note: string) => void
  cancelLink: (id: string) => void
  /** 请求有结果了。 */
  settleLink: (id: string, ok: boolean, detail: string) => void
  removeLink: (id: string) => void
  /** 查出某个 id 对应的可读名字。 */
  nameOf: (id: BlockId) => string
}

/** 自增 id。不用 randomUUID：旧内核与部分 WebView 没有。 */
let seq = 1
function nextId(prefix: string): string {
  seq += 1
  return `${prefix}-${seq}`
}

export function useLinkGraph(coreNames: Record<string, string>): LinkGraph {
  const [blocks, setBlocks] = useState<ToolBlock[]>([])
  const [links, setLinks] = useState<LinkRequest[]>([])
  // 块的新增顺序决定落位偏移。
  const spawnCount = useRef(0)

  const addBlock = useCallback((draft: Omit<ToolBlock, 'id' | 'createdAt'>): BlockId => {
    const id = nextId('blk')
    setBlocks((prev) => [...prev, { ...draft, id, createdAt: Date.now() }])
    spawnCount.current += 1
    return id
  }, [])

  const removeBlock = useCallback((id: BlockId) => {
    setBlocks((prev) => prev.filter((b) => b.id !== id))
    // 块没了，挂在它身上的请求也没意义了 —— 一起清掉，
    // 否则画布上会留着指向空气的虚线。
    setLinks((prev) => prev.filter((l) => l.from !== id && l.to !== id))
  }, [])

  const updateBlock = useCallback(
    (id: BlockId, patch: Partial<Omit<ToolBlock, 'id' | 'createdAt'>>) => {
      setBlocks((prev) => prev.map((b) => (b.id === id ? { ...b, ...patch } : b)))
    },
    [],
  )

  const beginLink = useCallback(
    (from: BlockId, to: BlockId): LinkRequest | null => {
      // 自己连自己没有意义。
      if (from === to) return null
      // 同方向已经有请求了 —— 不重复发。
      // 反向（to → from）不算重复：那是另一个方向的调用。
      const dup = links.find((l) => l.from === from && l.to === to)
      if (dup) return null

      const req: LinkRequest = {
        id: nextId('lnk'),
        from,
        to,
        status: 'draft',
        note: '',
        createdAt: Date.now(),
      }
      setLinks((prev) => [...prev, req])
      return req
    },
    [links],
  )

  const confirmLink = useCallback((id: string, note: string) => {
    setLinks((prev) =>
      prev.map((l) => (l.id === id ? { ...l, status: 'pending', note } : l)),
    )
  }, [])

  const cancelLink = useCallback((id: string) => {
    setLinks((prev) => prev.filter((l) => l.id !== id))
  }, [])

  const settleLink = useCallback((id: string, ok: boolean, detail: string) => {
    setLinks((prev) =>
      prev.map((l) =>
        l.id === id
          ? { ...l, status: ok ? 'ok' : 'failed', error: ok ? undefined : detail, result: ok ? detail : undefined }
          : l,
      ),
    )
  }, [])

  const removeLink = useCallback((id: string) => {
    setLinks((prev) => prev.filter((l) => l.id !== id))
  }, [])

  const nameOf = useCallback(
    (id: BlockId): string => {
      if (coreNames[id]) return coreNames[id]
      return blocks.find((b) => b.id === id)?.title ?? id
    },
    [blocks, coreNames],
  )

  return useMemo(
    () => ({
      blocks,
      links,
      addBlock,
      removeBlock,
      updateBlock,
      beginLink,
      confirmLink,
      cancelLink,
      settleLink,
      removeLink,
      nameOf,
    }),
    [blocks, links, addBlock, removeBlock, updateBlock, beginLink, confirmLink, cancelLink, settleLink, removeLink, nameOf],
  )
}

/**
 * 新块应该落在哪。
 *
 * ## 为什么不在画布左上角
 *
 * 画布左上角在窄屏下会与「适配器」节点重叠（实测过：块直接压在节点上面，
 * 两个东西的边框糊在一起）。用户要拖块，但一开始就被遮住会很困惑。
 *
 * 所以落在**三层节点的上方空白带**：三层节点在垂直方向居中，
 * 上面那一条是空的。依次向右下错开，避免多个块叠在一起。
 */
export function spawnPos(index: number): { x: number; y: number } {
  const n = index % 6
  return {
    x: SPAWN_ORIGIN.x + (n % 3) * SPAWN_STEP + Math.floor(n / 3) * 40,
    y: SPAWN_ORIGIN.y + n * SPAWN_STEP,
  }
}

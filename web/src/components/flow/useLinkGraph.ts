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
  /** 草稿 → 待发。`startedAt` 在这里落，用来算「已等 N 秒」。 */
  confirmLink: (id: string, note: string) => void
  cancelLink: (id: string) => void
  /** 请求有结果了。`ok: false` 时 `detail` 就是决策部给的原因原文。 */
  settleLink: (id: string, outcome: LinkOutcome) => void
  /**
   * 用户主动放弃等待。
   *
   * 与 `cancelLink` 的区别：草稿没发出过，直接丢掉即可；
   * 而已经发出去的请求要**留一条痕迹** —— 否则用户会以为它消失了。
   * 这里把它标成 `cancelled`，图上不画红叉（那不是失败）。
   */
  abandonLink: (id: string) => void
  removeLink: (id: string) => void
  /** 查出某个 id 对应的可读名字。 */
  nameOf: (id: BlockId) => string
}

/** 一次判断的结果。由 `api.client.postLink` 的响应 + 本地错误整理而来。 */
export interface LinkOutcome {
  ok: boolean
  detail: string
  /** 后端说这次是规则拒的，还是模型判的。网络错误时没有这个值。 */
  decidedBy?: 'rule' | 'llm'
  configChanges?: Array<{ path: string; value: string }>
  /** 五道闸门的逐项结论。网络错误时没有（压根没走到闸门）。 */
  gates?: Array<{
    gate: string
    pass: boolean
    detail: string
    by: 'rule' | 'llm'
  }>
  /** 过了全部闸门、等用户确认的变更。 */
  pendingChanges?: Array<{
    path: string
    value: unknown
    reload: 'hot' | 'restart'
  }>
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
      // 自己连自己：画布上就是不可能的图，不给它一个请求对象。
      if (from === to) return null

      // 同方向已经有**活着**的请求（草稿 / 判断中 / 已成功）→ 直接复用那一条，
      // 用户点一次就能看到它现在是什么状态，而不是「点了没反应」。
      //
      // 已失败 / 已取消的不复用：那两种情况下用户八成是改了块再重试，
      // 重发是正常的，不该被前端拦下来。
      const dup = links.find(
        (l) => l.from === from && l.to === to && (l.status === 'draft' || l.status === 'pending' || l.status === 'ok'),
      )
      if (dup) return dup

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
      prev.map((l) =>
        l.id === id ? { ...l, status: 'pending', note, startedAt: Date.now(), settledAt: undefined } : l,
      ),
    )
  }, [])

  const cancelLink = useCallback((id: string) => {
    setLinks((prev) => prev.filter((l) => l.id !== id))
  }, [])

  const settleLink = useCallback((id: string, outcome: LinkOutcome) => {
    setLinks((prev) =>
      prev.map((l) => {
        if (l.id !== id) return l
        // 已经不在 pending 的（比如用户中途放弃后又收到响应）不覆盖：
        // 用户的选择优先于迟到的响应。
        if (l.status !== 'pending') return l
        return {
          ...l,
          status: outcome.ok ? 'ok' : 'failed',
          error: outcome.ok ? undefined : outcome.detail,
          result: outcome.ok ? outcome.detail : undefined,
          decidedBy: outcome.decidedBy,
          configChanges: outcome.configChanges?.length ? outcome.configChanges : undefined,
          // 闸门空数组也存成 undefined：图上不该出现一个「0 道闸门」
          // 的空面板。有结论才显示。
          gates: outcome.gates?.length ? outcome.gates : undefined,
          pendingChanges: outcome.pendingChanges?.length
            ? outcome.pendingChanges
            : undefined,
          settledAt: Date.now(),
        }
      }),
    )
  }, [])

  const abandonLink = useCallback((id: string) => {
    setLinks((prev) =>
      prev.map((l) =>
        l.id === id && l.status === 'pending'
          ? { ...l, status: 'cancelled', settledAt: Date.now() }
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
      abandonLink,
      removeLink,
      nameOf,
    }),
    [blocks, links, addBlock, removeBlock, updateBlock, beginLink, confirmLink, cancelLink, settleLink, abandonLink, removeLink, nameOf],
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

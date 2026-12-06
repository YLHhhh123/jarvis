/**
 * 连线图部分：画布 + 阶段时间线 + 节点详情。
 *
 * 这一版加了「工具块」与「链接请求」：
 * 用户可以在画布上新建块，用加号把它们连起来，
 * 连接会打包成「请把 A 和 B 打通」的请求交给决策部。
 * 虚线表示请求还没成事实，失败时线上画红叉。
 */

import { useCallback, useEffect, useMemo, useState } from 'react'
import { Plus } from 'lucide-react'
import { useJarvis } from '../../state/JarvisContext'
import { useAdapters } from '../../hooks/useAdapters'
import { FlowCanvas } from './FlowCanvas'
import { NodeDetail } from './NodeDetail'
import { StageTimeline } from './StageTimeline'
import { NewBlockDialog } from './NewBlockDialog'
import { LinkConfirm } from './LinkConfirm'
import { LAYERS, type NodeId } from './layerData'
import { spawnPos, useLinkGraph } from './useLinkGraph'
import type { BlockId, LinkRequest, Pos, ToolBlock } from './linkTypes'

/** 三层节点的显示名，供请求面板用。 */
const CORE_NAMES: Record<string, string> = {
  adapter: LAYERS.adapter.title,
  brain: LAYERS.brain.title,
  exec: LAYERS.exec.title,
}

export function FlowPage() {
  const { health, turn, streaming } = useJarvis()
  // 适配器是独立进程，不在 /v1/health 里 —— 单独轮询注册表。
  const { adapters } = useAdapters()
  const [selected, setSelected] = useState<NodeId | null>(null)

  const graph = useLinkGraph(CORE_NAMES)
  const [dialogOpen, setDialogOpen] = useState(false)
  const [blockPos, setBlockPos] = useState<Record<string, Pos>>({})
  const [linking, setLinking] = useState<{ from: BlockId; cursor: Pos } | null>(null)
  /** 正在确认/查看结果的那条请求。 */
  const [activeLink, setActiveLink] = useState<LinkRequest | null>(null)

  // ---- 新建块 -------------------------------------------------------------
  const onCreate = useCallback(
    (draft: Omit<ToolBlock, 'id' | 'createdAt'>) => {
      const id = graph.addBlock(draft)
      setBlockPos((prev) => ({ ...prev, [id]: spawnPos(Object.keys(prev).length) }))
    },
    [graph],
  )

  const onBlockPos = useCallback((id: BlockId, pos: Pos) => {
    setBlockPos((prev) => ({ ...prev, [id]: pos }))
  }, [])

  const onBlockRemove = useCallback(
    (id: BlockId) => {
      graph.removeBlock(id)
      setBlockPos((prev) => {
        const next = { ...prev }
        delete next[id]
        return next
      })
    },
    [graph],
  )

  // ---- 拉线 ---------------------------------------------------------------
  const onLinkStart = useCallback((from: BlockId) => {
    setLinking({ from, cursor: { x: 0, y: 0 } })
  }, [])

  const onLinkCancel = useCallback(() => setLinking(null), [])

  const onLinkDrop = useCallback(
    (to: BlockId) => {
      if (!linking) return
      const from = linking.from
      setLinking(null)
      const req = graph.beginLink(from, to)
      if (req) setActiveLink(req)
    },
    [linking, graph],
  )

  // ---- 请求生命周期（发送部分待接） ---------------------------------------
  const onSubmitLink = useCallback(
    (note: string) => {
      if (!activeLink) return
      graph.confirmLink(activeLink.id, note)
      // TODO(接后端): 这里把请求发给决策部，成功后调 graph.settleLink。
      // 现在先停在 pending，让虚线保持「等待中」，用户能看到链路状态。
      setActiveLink(null)
    },
    [activeLink, graph],
  )

  const onDismiss = useCallback(() => {
    if (!activeLink) return
    // 草稿直接丢；已出结果的留在图上（成功/失败都要看得见）。
    if (activeLink.status === 'draft') graph.cancelLink(activeLink.id)
    setActiveLink(null)
  }, [activeLink, graph])

  // 调试钩子：让浏览器里能手动触发 settle，验证失败红叉与成功态。
  // 后端接上之后这段删掉。
  useEffect(() => {
    const w = window as unknown as { __linkGraph?: typeof graph }
    w.__linkGraph = graph
    return () => { delete w.__linkGraph }
  }, [graph])

  /** 画布上当前显示的请求（activeLink 可能已过期，取最新状态）。 */
  const liveActive = useMemo(() => {
    if (!activeLink) return null
    return graph.links.find((l) => l.id === activeLink.id) ?? null
  }, [activeLink, graph.links])

  return (
    <div className="flex h-full w-full flex-col lg:flex-row">
      {/* 画布区：窄屏时必须留出最小高度，否则节点缩放后仍会被挤没。 */}
      <div className="flex min-h-[320px] min-w-0 flex-1 flex-col">
        <div className="relative min-h-0 flex-1">
          {/* 新建块按钮：放在画布左上角，不占节点空间。 */}
          <div className="absolute left-4 top-3 z-20">
            <button
              type="button"
              onClick={() => setDialogOpen(true)}
              className="inline-flex items-center gap-1.5 rounded border border-line px-2.5 py-1 text-[11px] text-dim transition-colors hover:border-accent/60 hover:text-accent"
            >
              <Plus className="h-3 w-3" />
              新建工具块
            </button>
          </div>

          <FlowCanvas
            health={health.health}
            adapters={adapters}
            stage={turn?.finishedAt === null ? (turn?.stage ?? null) : null}
            busy={streaming}
            selected={selected}
            onSelect={setSelected}
            blocks={graph.blocks}
            links={graph.links}
            blockPos={blockPos}
            onBlockPos={onBlockPos}
            onLinkStart={onLinkStart}
            onLinkDrop={onLinkDrop}
            onLinkCancel={onLinkCancel}
            linking={linking}
            onBlockRemove={onBlockRemove}
          />
        </div>
        <StageTimeline turn={turn} />
      </div>

      {selected ? (
        <NodeDetail
          node={selected}
          health={health.health}
          adapters={adapters}
          onClose={() => setSelected(null)}
        />
      ) : null}

      <NewBlockDialog open={dialogOpen} onClose={() => setDialogOpen(false)} onCreate={onCreate} />

      <LinkConfirm
        request={liveActive}
        nameOf={graph.nameOf}
        onCancel={onDismiss}
        onSubmit={onSubmitLink}
        onDismiss={onDismiss}
      />
    </div>
  )
}

/**
 * 连线图部分：画布 + 阶段时间线 + 节点详情。
 *
 * 这一版加了「工具块」与「链接请求」：
 * 用户可以在画布上新建块，用加号把它们连起来，
 * 连接会打包成「请把 A 和 B 打通」的请求交给决策部。
 * 虚线表示请求还没成事实，失败时线上画红叉。
 *
 * ## 请求是怎么发出去的
 *
 * `onSubmitLink` 把画布上的全部工具块 + 两端 + 用户说明打成 `POST /v1/link`。
 * 走 LLM 的那条路实测 3-13 秒，所以：
 *
 * - 一个 `AbortController` 管在飞的请求，用户可以中途放弃（`onCancelWait`）；
 * - 放弃后**不调** `settleLink` —— 用户的选择优先于迟到的响应，
 *   把它标成 `cancelled` 而不是 `failed`（那不是失败，是没结论）。
 *
 * ## 为什么错误原文直接显示
 *
 * 「连不上」有四种来源：本地规则拒（`decided_by: rule`）、模型判不行
 * （`decided_by: llm`）、网络不通（`OfflineError`）、后端 500（`HttpError`）。
 * 前端**不解释、不归类、不编原因** —— 把后端/异常给的原话贴出来，
 * 用户看到的才是真相。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Plus } from 'lucide-react'
import { useJarvis } from '../../state/JarvisContext'
import { useAdapters } from '../../hooks/useAdapters'
import { postLink } from '../../api/client'
import { FlowCanvas } from './FlowCanvas'
import { NodeDetail } from './NodeDetail'
import { StageTimeline } from './StageTimeline'
import { NewBlockDialog } from './NewBlockDialog'
import { LinkConfirm } from './LinkConfirm'
import { LinkDetail } from './LinkDetail'
import { LAYERS, type NodeId } from './layerData'
import { spawnPos, useLinkGraph, type LinkOutcome } from './useLinkGraph'
import type { BlockId, LinkRequest, Pos, ToolBlock } from './linkTypes'

/** 三层节点的显示名，供请求面板用。 */
const CORE_NAMES: Record<string, string> = {
  adapter: LAYERS.adapter.title,
  brain: LAYERS.brain.title,
  exec: LAYERS.exec.title,
}

/** 判断一个异常是不是「用户主动取消」。 */
function isAbort(e: unknown): boolean {
  return e instanceof DOMException
    ? e.name === 'AbortError'
    : e instanceof Error && e.name === 'AbortError'
}

export function FlowPage() {
  const { health, turn, streaming } = useJarvis()
  // 适配器是独立进程，不在 /v1/health 里 —— 单独轮询注册表。
  const { adapters } = useAdapters()
  const [selected, setSelected] = useState<NodeId | null>(null)

  const graph = useLinkGraph(CORE_NAMES)
  const [dialogOpen, setDialogOpen] = useState(false)
  /** 正在编辑的块。`null` = 对话框是「新建」模式。 */
  const [editing, setEditing] = useState<ToolBlock | null>(null)
  const [blockPos, setBlockPos] = useState<Record<string, Pos>>({})
  const [linking, setLinking] = useState<{ from: BlockId; cursor: Pos } | null>(null)
  /** 正在确认/查看结果的那条请求。 */
  const [activeLink, setActiveLink] = useState<LinkRequest | null>(null)
  /** 在图上被点选的连接（显示详情 + 可删）。 */
  const [linkSelected, setLinkSelected] = useState<string | null>(null)
  /** 在飞的请求。取消时 abort 它。 */
  const inflight = useRef<AbortController | null>(null)

  // ---- 新建/编辑块 ---------------------------------------------------------
  const onCreate = useCallback(
    (draft: Omit<ToolBlock, 'id' | 'createdAt'>) => {
      // 编辑模式走 update：同一个对话框，两种落点。
      if (editing) {
        graph.updateBlock(editing.id, draft)
        setEditing(null)
        return
      }
      const id = graph.addBlock(draft)
      setBlockPos((prev) => ({ ...prev, [id]: spawnPos(Object.keys(prev).length) }))
    },
    [graph, editing],
  )

  const onBlockEdit = useCallback((id: BlockId) => {
    const b = graph.blocks.find((x) => x.id === id)
    if (!b) return
    setEditing(b)
    setDialogOpen(true)
  }, [graph.blocks])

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
      // 前端已经能判定连不上的（自连 / 重复）：不弹窗，直接在图上留个失败。
      if (!req) return
      setActiveLink(req)
    },
    [linking, graph],
  )

  // ---- 请求生命周期 -------------------------------------------------------
  /** 把结果落回图上。迟到的响应不会覆盖用户已做出的选择（见 settleLink）。 */
  const settle = useCallback(
    (id: string, outcome: LinkOutcome) => {
      graph.settleLink(id, outcome)
    },
    [graph],
  )

  const onSubmitLink = useCallback(
    (note: string) => {
      if (!activeLink) return
      const id = activeLink.id
      graph.confirmLink(id, note)

      // 请求正文带上**全部**工具块：决策部要判冲突，不能只看两端。
      const blocks = graph.blocks.map((b) => ({
        id: b.id,
        title: b.title,
        subtitle: b.subtitle,
        kind: b.kind,
        target: b.target,
      }))

      const ctrl = new AbortController()
      inflight.current = ctrl

      void postLink(
        { from: activeLink.from, to: activeLink.to, note, blocks },
        ctrl.signal,
      )
        .then((res) => {
          settle(id, {
            ok: res.ok,
            detail: res.detail,
            decidedBy: res.decided_by,
            configChanges: res.config_changes,
            // 闸门与待确认变更原样透传 —— 前端不加工，
            // 因为「哪道闸门拦的」是后端的事实，不是前端的判断。
            gates: res.gates,
            pendingChanges: res.pending_changes,
          })
        })
        .catch((e: unknown) => {
          // 用户主动取消：不判失败，落成 cancelled。
          if (isAbort(e)) {
            graph.abandonLink(id)
            return
          }
          // 网络 / HTTP 错误的原文直接显示 —— 前端不加工。
          settle(id, {
            ok: false,
            detail: e instanceof Error ? e.message : String(e),
          })
        })
        .finally(() => {
          if (inflight.current === ctrl) inflight.current = null
        })
    },
    [activeLink, graph, settle],
  )

  /** 等待中用户点了「不等待」。abort 之后请求会 reject AbortError。 */
  const onCancelWait = useCallback(() => {
    const id = activeLink?.id
    inflight.current?.abort()
    inflight.current = null
    if (id) graph.abandonLink(id)
  }, [activeLink, graph])

  // 组件卸载时别让请求挂着。
  useEffect(() => () => inflight.current?.abort(), [])

  const onDismiss = useCallback(() => {
    if (!activeLink) return
    // 草稿直接丢；已出结果的留在图上（成功/失败都要看得见）。
    if (activeLink.status === 'draft') graph.cancelLink(activeLink.id)
    setActiveLink(null)
  }, [activeLink, graph])

  /** 画布上当前显示的请求（activeLink 可能已过期，取最新状态）。 */
  const liveActive = useMemo(() => {
    if (!activeLink) return null
    return graph.links.find((l) => l.id === activeLink.id) ?? null
  }, [activeLink, graph.links])

  /** 被点选的那条连接。 */
  const selectedLink = useMemo(
    () => (linkSelected ? graph.links.find((l) => l.id === linkSelected) ?? null : null),
    [linkSelected, graph.links],
  )

  // 连接被删掉之后要清掉选中，否则详情面板会挂在 null 上。
  useEffect(() => {
    if (linkSelected && !graph.links.some((l) => l.id === linkSelected)) {
      setLinkSelected(null)
    }
  }, [linkSelected, graph.links])

  const onRemoveSelectedLink = useCallback(() => {
    if (!linkSelected) return
    graph.removeLink(linkSelected)
    setLinkSelected(null)
  }, [linkSelected, graph])

  return (
    <div className="flex h-full w-full flex-col lg:flex-row">
      {/* 画布区：窄屏时必须留出最小高度，否则节点缩放后仍会被挤没。 */}
      <div className="flex min-h-[320px] min-w-0 flex-1 flex-col">
        <div className="relative min-h-0 flex-1">
          {/* 新建块按钮：放在画布左上角，不占节点空间。 */}
          <div className="absolute left-4 top-3 z-20">
            <button
              type="button"
              onClick={() => {
                setEditing(null)
                setDialogOpen(true)
              }}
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
            onBlockEdit={onBlockEdit}
            selectedLink={linkSelected}
            onLinkSelect={(id) => {
              setLinkSelected(id)
              // 点连线时把节点详情收起：两块面板同时开会让画布被挤没。
              setSelected(null)
            }}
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

      {selectedLink ? (
        <LinkDetail
          link={selectedLink}
          nameOf={graph.nameOf}
          onOpen={() => setActiveLink(selectedLink)}
          onRemove={onRemoveSelectedLink}
          onClose={() => setLinkSelected(null)}
        />
      ) : null}

      <NewBlockDialog
        open={dialogOpen}
        onClose={() => {
          setDialogOpen(false)
          setEditing(null)
        }}
        onCreate={onCreate}
        initial={editing ?? undefined}
      />

      <LinkConfirm
        request={liveActive}
        nameOf={graph.nameOf}
        onCancel={onDismiss}
        onSubmit={onSubmitLink}
        onDismiss={onDismiss}
        onCancelWait={onCancelWait}
      />
    </div>
  )
}

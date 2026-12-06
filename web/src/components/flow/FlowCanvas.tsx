/**
 * 连线图画布。
 *
 * 结构：SVG 铺底画连线，DOM 节点浮在上面。
 * 为什么这样切：连线要跟着节点走（SVG 天然适合），节点要放文字、要能拖
 * （DOM 天然适合，用 foreignObject 塞 HTML 会让文字排版与拖拽都变难）。
 *
 * 拖拽实现：pointer 事件 + setPointerCapture。指针在哪个节点上按下，那个
 * 节点就独占后续的 move/up —— 鼠标滑出节点边界也不会丢事件。
 *
 * 窄屏适配：三个 268px 宽的节点横排需要约 960px。画布比这窄时不是让节点
 * 互相压住（那会让人以为节点丢了），而是**整体等比缩小**：节点与连线保持
 * 同一套逻辑坐标，外层套一个 `scale()`。缩放系数进拖拽坐标换算，所以缩放后
 * 拖拽仍然跟手。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Pencil } from 'lucide-react'
import type { AdapterInfo, Health } from '../../api/types'
import { LAYERS, pluginsFor, statsFor, type NodeId } from './layerData'
import { PLUG_H, PLUG_W, layoutPlugins, pluginEdge, type PluginNode } from './pluginLayout'
import { isCoreNode, type BlockId, type LinkingState, type LinkRequest, type ToolBlock } from './linkTypes'
import type { StageEvent } from '../../api/client'
import { STAGE_ACTIVITY } from '../../state/JarvisContext'

const NODE_W = 268
const NODE_H = 216
const PAD = 40
/** 中间节点相对两侧上抬多少 —— 让连线有弧度。三个节点一条水平线上
 *  排开时 bezier 会退化成直线，看不出「流过」的方向感。 */
const MID_LIFT = 44

/** 三个节点横排 + 两侧留白 + 节点间隙所需的最小逻辑宽度。 */
const MIN_W = NODE_W * 3 + PAD * 4
/** 节点高 + 中间上抬量 + 上下留白。 */
const MIN_H = NODE_H + MID_LIFT + PAD * 2

interface Pos {
  x: number
  y: number
}

export interface FlowCanvasProps {
  health: Health | null
  /** 在线适配器（来自 /v1/adapters）。`null` = 还没读到，别当空数组用。 */
  adapters: AdapterInfo[] | null
  /** 当前阶段。`null` = 空闲。 */
  stage: StageEvent | null
  /** 一轮是否结束（用于把光点收掉）。 */
  busy: boolean
  selected: NodeId | null
  onSelect: (id: NodeId | null) => void
  /** 用户新建的工具块。 */
  blocks: ToolBlock[]
  /** 链接请求（草稿 / 待发 / 成功 / 失败）。 */
  links: LinkRequest[]
  /** 各工具块的位置。画布只管画，位置由外面存。 */
  blockPos: Record<string, Pos>
  onBlockPos: (id: string, pos: Pos) => void
  /** 按下某个块的加号，开始拉线。 */
  onLinkStart: (from: string) => void
  /** 线落到某个块上。 */
  onLinkDrop: (to: string) => void
  /** 取消拉线（Esc / 落在空白处）。 */
  onLinkCancel: () => void
  /** 正在拉的线。`null` = 没在拉。 */
  linking: LinkingState | null
  /** 删除一个工具块。层节点不能删，所以只对工具块传。 */
  onBlockRemove?: (id: string) => void
  /** 打开某个工具块的编辑弹窗。 */
  onBlockEdit?: (id: string) => void
  /** 当前被点选的连接 id。`null` = 没选。 */
  selectedLink?: string | null
  /**
   * 点中一条连接。
   *
   * 为什么不用 `onClick` 挂在 path 上：SVG path 只有描边能命中，
   * 1.5px 的虚线几乎点不中。这里另铺一条透明粗线做命中区。
   */
  onLinkSelect?: (id: string | null) => void
}

const ORDER: NodeId[] = ['adapter', 'brain', 'exec']

/** 工具块比层节点小一档：它是「意图」，不是后端真实存在的层。 */
const BLOCK_W = 208
const BLOCK_H = 104

/** 画布尺寸变化时，节点按比例落位而不是挤在左上角。 */
function defaultLayout(w: number, h: number): Record<NodeId, Pos> {
  const usableW = Math.max(w - NODE_W - PAD * 2, 300)
  const gap = usableW / 2
  const y = Math.max(PAD, (h - NODE_H) / 2)
  return {
    adapter: { x: PAD, y },
    brain: { x: PAD + gap, y: Math.max(8, y - MID_LIFT) },
    exec: { x: PAD + gap * 2, y },
  }
}

/** 某个块的实际宽高：层节点大，工具块小。 */
function sizeOf(id: BlockId): { w: number; h: number } {
  return isCoreNode(id) ? { w: NODE_W, h: NODE_H } : { w: BLOCK_W, h: BLOCK_H }
}

/**
 * 画一条连线。
 *
 * ## 为什么不能简单「从 a 右缘到 b 左缘」
 *
 * 用户可以把任意两个块连起来，方向不保证从左到右。如果源节点在目标
 * 右边，「从右缘出发、到左缘」会让曲线**横穿两个节点**，看起来像
 * 连错了对象。
 *
 * 所以这里按实际左右关系决定从哪条边出、哪条边进：
 * 源在左 → 源右缘出、目标左缘进；源在右 → 源左缘出、目标右缘进。
 * 箭头方向仍然由 `from` / `to` 决定（圆点画在终点侧）。
 */
function curve(a: Pos, asz: { w: number; h: number }, b: Pos, bsz: { w: number; h: number }) {
  const aCenter = a.x + asz.w / 2
  const bCenter = b.x + bsz.w / 2
  const aIsLeft = aCenter <= bCenter
  const x1 = aIsLeft ? a.x + asz.w : a.x
  const y1 = a.y + asz.h / 2
  const x2 = aIsLeft ? b.x : b.x + bsz.w
  const y2 = b.y + bsz.h / 2
  // 水平三次贝塞尔：控制点沿连线方向外推，曲线从出线边水平出去、
  // 从进线边水平进来，节点上下错开时也不会「先往下拐再回来」。
  const span = Math.abs(x2 - x1)
  const dx = Math.max(48, span * 0.5) * (aIsLeft ? 1 : -1)
  return {
    d: `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`,
    start: { x: x1, y: y1 },
    mid: { x: (x1 + x2) / 2, y: (y1 + y2) / 2 },
    end: { x: x2, y: y2 },
  }
}

/**
 * 加号按钮：从这里拉线。
 *
 * 为什么用 pointerdown 而不是 click：click 是「按下 + 抬起都在同一处」，
 * 而拉线要求按下之后指针要能离开按钮走很远。pointerdown 才是起点。
 */
function LinkHandle({
  active,
  onDown,
}: {
  active: boolean
  onDown: (e: React.PointerEvent<HTMLButtonElement>) => void
}) {
  return (
    <button
      type="button"
      onPointerDown={onDown}
      aria-label="从这里拉线连接到另一个块"
      title="从这里拉线连接到另一个块"
      className={`absolute -bottom-3 -right-3 z-10 flex h-6 w-6 items-center justify-center rounded-full border bg-panel text-[14px] leading-none transition-colors ${
        active
          ? 'border-accent bg-accent/[0.16] text-accent'
          : 'border-line2 text-dim hover:border-accent/70 hover:text-accent'
      }`}
    >
      +
    </button>
  )
}

export function FlowCanvas({
  health,
  adapters,
  stage,
  busy,
  selected,
  onSelect,
  blocks,
  links,
  blockPos,
  onBlockPos,
  onLinkStart,
  onLinkDrop,
  onLinkCancel,
  linking,
  onBlockRemove,
  onBlockEdit,
  selectedLink,
  onLinkSelect,
}: FlowCanvasProps) {
  const wrapRef = useRef<HTMLDivElement | null>(null)
  // 视口尺寸（真实像素）。
  const [view, setView] = useState({ w: 1200, h: 460 })
  // 缩放系数：画布比三节点横排所需的最小尺寸窄时整体缩小。
  const scale = Math.min(1, view.w / MIN_W, view.h / MIN_H)
  // 逻辑尺寸 = 视口 / 缩放。节点坐标、连线、拖拽夹取都按它算。
  const size = { w: view.w / scale, h: view.h / scale }
  const [pos, setPos] = useState<Record<NodeId, Pos>>(() => defaultLayout(1200, 460))
  const [dragging, setDragging] = useState<NodeId | null>(null)
  /** 拉线时指针悬停在哪个块上。 */
  const [hover, setHover] = useState<BlockId | null>(null)
  const dragOffset = useRef<{ dx: number; dy: number }>({ dx: 0, dy: 0 })
  const layoutDone = useRef(false)

  // 画布尺寸：ResizeObserver 拿到真实宽高后再落位。
  useEffect(() => {
    const el = wrapRef.current
    if (!el) return
    const ro = new ResizeObserver((entries) => {
      for (const e of entries) {
        const w = Math.max(320, Math.floor(e.contentRect.width))
        const h = Math.max(260, Math.floor(e.contentRect.height))
        setView({ w, h })
        const s = Math.min(1, w / MIN_W, h / MIN_H)
        const lw = w / s
        const lh = h / s
        if (!layoutDone.current) {
          layoutDone.current = true
          setPos(defaultLayout(lw, lh))
        } else {
          // 画布变窄（开详情面板 / 缩窗口）时把节点夹回可视区，
          // 否则执行部会整个躲在面板底下。
          setPos((prev) => {
            const next = { ...prev }
            for (const id of ORDER) {
              next[id] = {
                x: Math.min(prev[id].x, Math.max(8, lw - NODE_W - 8)),
                y: Math.min(prev[id].y, Math.max(8, lh - NODE_H - 8)),
              }
            }
            return next
          })
        }
      }
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  /** 统一取某个块的位置：层节点在 pos 里，工具块在 blockPos 里。 */
  const posOf = useCallback(
    (id: BlockId): Pos | null => {
      if (isCoreNode(id)) return pos[id]
      return blockPos[id] ?? null
    },
    [pos, blockPos],
  )

  /** 画布上的全部块 id（层节点 + 工具块），拖拽连线时用来判断命中。 */
  const allBlockIds = useMemo(
    () => [...ORDER, ...blocks.map((b) => b.id)],
    [blocks],
  )

  /** 指针位置命中了哪个块（拖拽连线时用）。 */
  const hitTest = useCallback(
    (cx: number, cy: number): BlockId | null => {
      for (const id of allBlockIds) {
        const p = posOf(id)
        if (!p) continue
        const { w, h } = sizeOf(id)
        if (cx >= p.x && cx <= p.x + w && cy >= p.y && cy <= p.y + h) return id
      }
      return null
    },
    [allBlockIds, posOf],
  )

  const activity = stage ? STAGE_ACTIVITY[stage] : { nodes: [] as NodeId[], edges: [] as Array<[NodeId, NodeId]> }

  const activeEdges = useMemo(() => {
    const s = new Set<string>()
    activity.edges.forEach(([a, b]) => s.add(`${a}-${b}`))
    return s
  }, [activity])

  const activeNodes = useMemo(() => new Set<NodeId>(activity.nodes), [activity])

  /**
   * 插件节点：每个插件拆成一个独立小块，连线到它所属的主体。
   *
   * 依赖 `pos`（主体位置）与外层传进来的插件行。位置变化时重算，
   * 但只在主体被拖动或画布尺寸变化时才真的变 —— 其余时候是同一份引用。
   */
  const pluginNodes = useMemo(() => {
    const out: PluginNode[] = []
    for (const id of ORDER) {
      const rows = pluginsFor(id, health, adapters)
      const host = { x: pos[id].x, y: pos[id].y, w: NODE_W }
      out.push(
        ...layoutPlugins(
          id,
          rows.map((r) => ({
            id: r.id,
            role: r.role,
            state: r.state,
            basis: r.basis,
            capability: r.capability ?? '',
          })),
          host,
          size,
        ),
      )
    }
    return out
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pos, health, adapters, size.w])

  /** 插件 → 主体 的连线。 */
  const pluginEdges = useMemo(
    () =>
      pluginNodes.map((p) => ({
        key: p.key,
        state: p.state,
        ...pluginEdge(p, { x: pos[p.layer].x, y: pos[p.layer].y, w: NODE_W }),
      })),
    [pluginNodes, pos],
  )

  /** 三层的固定连线：适配器→决策部、决策部→执行部。 */
  const edges = useMemo(() => {
    const mk = (from: NodeId, to: NodeId) => {
      const c = curve(pos[from], sizeOf(from), pos[to], sizeOf(to))
      return { id: `${from}-${to}` as const, ...c, from, to }
    }
    return [mk('adapter', 'brain'), mk('brain', 'exec')]
  }, [pos])

  /**
   * 用户发起的链接请求连线。
   *
   * 与固定连线的区别：它画成**虚线**。虚线表达的是「这是请求，
   * 还没成为事实」—— 实线是后端真实存在的数据通路。
   * 失败时在虚线中点画一个红叉，一眼能看出「这条没成」。
   */
  const linkEdges = useMemo(() => {
    return links
      .map((l) => {
        const a = posOf(l.from)
        const b = posOf(l.to)
        if (!a || !b) return null
        const c = curve(a, sizeOf(l.from), b, sizeOf(l.to))
        return { ...l, ...c }
      })
      .filter((x): x is NonNullable<typeof x> => x !== null)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [links, pos, blockPos])

  /** 正在拉的那条线：从块到指针。 */
  const draftPath = useMemo(() => {
    if (!linking) return null
    const a = posOf(linking.from)
    if (!a) return null
    const sz = sizeOf(linking.from)
    // 与 curve 同一套逻辑：按指针在块的哪一侧，决定从哪条边出线。
    // 否则往左拉时会从右缘出线，线会横穿自己。
    const aIsLeft = a.x + sz.w / 2 <= linking.cursor.x
    const x1 = aIsLeft ? a.x + sz.w : a.x
    const y1 = a.y + sz.h / 2
    const x2 = linking.cursor.x
    const y2 = linking.cursor.y
    const dx = Math.max(48, Math.abs(x2 - x1) * 0.5) * (aIsLeft ? 1 : -1)
    return `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [linking, pos, blockPos])

  const onPointerDown = useCallback(
    (id: NodeId, e: React.PointerEvent<HTMLDivElement>) => {
      // 只认主键；右键/中键留给浏览器。
      if (e.button !== 0) return
      const el = wrapRef.current
      if (!el) return
      const rect = el.getBoundingClientRect()
      // 屏幕坐标 → 逻辑坐标：先减画布原点，再除以缩放系数。
      dragOffset.current = {
        dx: (e.clientX - rect.left) / scale - pos[id].x,
        dy: (e.clientY - rect.top) / scale - pos[id].y,
      }
      e.currentTarget.setPointerCapture(e.pointerId)
      setDragging(id)
    },
    [pos, scale],
  )

  const onPointerMove = useCallback(
    (id: NodeId, e: React.PointerEvent<HTMLDivElement>) => {
      if (dragging !== id) return
      const el = wrapRef.current
      if (!el) return
      const rect = el.getBoundingClientRect()
      const x = (e.clientX - rect.left) / scale - dragOffset.current.dx
      const y = (e.clientY - rect.top) / scale - dragOffset.current.dy
      // 夹在画布内：节点被拖出去之后连线会指向画布外，看起来像丢了。
      setPos((prev) => ({
        ...prev,
        [id]: {
          x: Math.min(Math.max(8, x), Math.max(8, size.w - NODE_W - 8)),
          y: Math.min(Math.max(8, y), Math.max(8, size.h - NODE_H - 8)),
        },
      }))
    },
    [dragging, size, scale],
  )
  const onPointerUp = useCallback((e: React.PointerEvent<HTMLDivElement>) => {
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId)
    }
    setDragging(null)
  }, [])

  const reset = useCallback(() => {
    setPos(defaultLayout(size.w, size.h))
  }, [size])

  /**
   * 拉线时的指针移动：更新线的终点，并算出当前悬停在哪个块上。
   *
   * 用 hitTest 而不是靠 CSS hover：hover 在指针被别的元素遮住时
   * 会失效，而拉线过程中指针随时可能压在 SVG 线上。
   */
  const onWrapMove = useCallback(
    (e: React.PointerEvent<HTMLDivElement>) => {
      if (!linking) return
      const el = wrapRef.current
      if (!el) return
      const rect = el.getBoundingClientRect()
      const x = (e.clientX - rect.left) / scale
      const y = (e.clientY - rect.top) / scale
      linking.cursor = { x, y }
      setHover(hitTest(x, y))
    },
    [linking, scale, hitTest],
  )

  const onWrapUp = useCallback(() => {
    if (!linking) return
    const to = hover
    setHover(null)
    if (to && to !== linking.from) onLinkDrop(to)
    else onLinkCancel()
  }, [linking, hover, onLinkDrop, onLinkCancel])

  // 拉线时 Esc 取消。
  useEffect(() => {
    if (!linking) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setHover(null)
        onLinkCancel()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [linking, onLinkCancel])

  /** 后端没起时节点显示「未知」，而不是灰掉 —— 灰掉像「装了但没在工作」。 */
  const unknown = health === null

  return (
    <div className="relative h-full w-full overflow-hidden">
      {/* 工具条：只放「重置布局」这一件真有用的操作。 */}
      <div className="absolute right-4 top-3 z-20 flex items-center gap-2 text-[11px] text-dim">
        <button
          type="button"
          onClick={reset}
          className="rounded border border-line px-2 py-1 transition-colors hover:border-line2 hover:text-ink"
        >
          重置布局
        </button>
        <span className="hidden sm:inline">拖节点 · 双击块编辑 · 点虚线看详情</span>
        {scale < 1 ? (
          <span className="font-mono text-[10px] text-dim/80" title="画布比三节点横排所需的宽度窄，已整体等比缩小">
            {Math.round(scale * 100)}%
          </span>
        ) : null}
      </div>

      <div
        ref={wrapRef}
        className={`relative h-full w-full select-none ${linking ? 'cursor-crosshair' : ''}`}
        onClick={(e) => {
          // 点空白：收起节点详情与连接详情。
          if (e.target === e.currentTarget) {
            onSelect(null)
            onLinkSelect?.(null)
          }
        }}
        onPointerMove={onWrapMove}
        onPointerUp={onWrapUp}
      >
        {/* 缩放层：逻辑尺寸固定为 view/scale，内容按 scale 缩小。
            细点阵底不缩放 —— 它是画布的参照系，缩放会让点阵变成摩尔纹。 */}
        <svg className="pointer-events-none absolute inset-0 h-full w-full" aria-hidden="true">
          <defs>
            <pattern id="flow-dots" width="28" height="28" patternUnits="userSpaceOnUse">
              <circle cx="1.5" cy="1.5" r="1" fill="rgba(255,255,255,0.045)" />
            </pattern>
          </defs>
          <rect width="100%" height="100%" fill="url(#flow-dots)" />
        </svg>

        <div
          style={{
            width: size.w,
            height: size.h,
            transform: `scale(${scale})`,
            transformOrigin: '0 0',
          }}
          className="absolute left-0 top-0"
        >
          {/* 连线层 */}
          <svg
            className="pointer-events-none absolute inset-0 h-full w-full"
            viewBox={`0 0 ${size.w} ${size.h}`}
            preserveAspectRatio="none"
          >
            {/* 插件 → 主体：细竖线，在主体连线之下（层级低、视觉更淡）。
                没生效的插件线更淡 —— 8 条线同时亮会盖住主体之间的数据流。 */}
            {pluginEdges.map((e) => (
              <path
                key={e.key}
                d={e.d}
                fill="none"
                stroke={
                  e.state === 'active'
                    ? 'rgba(52,211,153,0.22)'
                    : e.state === 'standby'
                      ? 'rgba(251,191,36,0.18)'
                      : 'rgba(255,255,255,0.06)'
                }
                strokeWidth={1}
              />
            ))}

            {edges.map((e) => {
              const active = activeEdges.has(e.id)
              return (
                <g key={e.id}>
                  {/* 底线：永远存在，极淡。 */}
                  <path d={e.d} fill="none" stroke="rgba(255,255,255,0.10)" strokeWidth={1} />

                  {/* 激活线：只在有数据流过时出现。 */}
                  {active ? (
                    <>
                      <path d={e.d} fill="none" stroke="rgba(245,158,11,0.28)" strokeWidth={1.5} />
                      {/* 光点：一段亮斑沿路径连续走。用 dash 动画而不是 animateMotion，
                          因为它不需要为每个光点维护一个 motion path。 */}
                      <path
                        d={e.d}
                        fill="none"
                        stroke="#f59e0b"
                        strokeWidth={2.5}
                        strokeLinecap="round"
                        className="flow-run"
                      />
                    </>
                  ) : null}

                  {/* 传输协议标签。 */}
                  <text
                    x={e.mid.x}
                    y={e.mid.y - 10}
                    textAnchor="middle"
                    className="fill-dim font-mono"
                    fontSize={10}
                  >
                    {e.from === 'adapter' ? 'HTTP' : 'stdio / tcp'}
                  </text>
                  {/* 方向箭头：只标在终点侧，读图时不必猜流向。 */}
                  <circle
                    cx={e.to === 'brain' ? pos.brain.x - 3 : pos.exec.x - 3}
                    cy={pos[e.to].y + NODE_H / 2}
                    r={2.5}
                    fill={active ? '#f59e0b' : 'rgba(255,255,255,0.18)'}
                  />
                </g>
              )
            })}

            {/* 链接请求：虚线。草稿/待发是琥珀色，成功转实色，失败画红叉。 */}
            {linkEdges.map((l) => {
              const stroke =
                l.status === 'failed'
                  ? 'rgba(248,113,113,0.55)'
                  : l.status === 'ok'
                    ? 'rgba(52,211,153,0.55)'
                    : l.status === 'cancelled'
                      ? 'rgba(255,255,255,0.22)'
                      : 'rgba(245,158,11,0.5)'
              const isSel = selectedLink === l.id
              return (
                <g key={l.id}>
                  {/*
                    命中区：一条透明的粗线。
                    为什么需要它：SVG 只对描边做命中，1.5px 的虚线手指都点不中。
                    19px 宽、几乎完全透明的描边既不改变外观，也让点选稳定。
                  */}
                  <path
                    d={l.d}
                    fill="none"
                    stroke="rgba(0,0,0,0)"
                    strokeWidth={19}
                    strokeLinecap="round"
                    className="cursor-pointer"
                    style={{ pointerEvents: 'stroke' }}
                    onClick={(e) => {
                      e.stopPropagation()
                      onLinkSelect?.(isSel ? null : l.id)
                    }}
                  >
                    <title>{`${l.from} → ${l.to}（点击查看详情）`}</title>
                  </path>

                  <path
                    d={l.d}
                    fill="none"
                    stroke={stroke}
                    strokeWidth={isSel ? 2.5 : 1.5}
                    strokeDasharray={l.status === 'ok' ? undefined : '5 5'}
                    className="pointer-events-none"
                  />
                  {/* 选中态：两端各画一个小圆点，一眼看出「选的是这条」。 */}
                  {isSel ? (
                    <>
                      <circle cx={l.start.x} cy={l.start.y} r={3.5} fill="#f59e0b" className="pointer-events-none" />
                      <circle cx={l.end.x - 3} cy={l.end.y} r={3.5} fill="#f59e0b" className="pointer-events-none" />
                    </>
                  ) : (
                    /* 终点圆点：虚线的箭头替代品。 */
                    <circle cx={l.end.x - 3} cy={l.end.y} r={2.5} fill={stroke} className="pointer-events-none" />
                  )}

                  {/* 红叉：只画在失败的中点。为什么在中点 ——
                      两端都被节点占着，叉放两端会被节点边框吃掉。 */}
                  {l.status === 'failed' ? (
                    <g transform={`translate(${l.mid.x}, ${l.mid.y})`} className="pointer-events-none">
                      <circle r={9} fill="#0a0a0c" stroke="rgba(248,113,113,0.6)" strokeWidth={1} />
                      <path
                        d="M -3.5 -3.5 L 3.5 3.5 M 3.5 -3.5 L -3.5 3.5"
                        stroke="#f87171"
                        strokeWidth={1.6}
                        strokeLinecap="round"
                      />
                    </g>
                  ) : null}

                  {/* 待发时在中点转一个小圈，表示「在等决策部」。 */}
                  {l.status === 'pending' ? (
                    <circle
                      cx={l.mid.x}
                      cy={l.mid.y}
                      r={4}
                      fill="none"
                      stroke="#f59e0b"
                      strokeWidth={1.5}
                      className="pointer-events-none animate-pulse"
                    />
                  ) : null}
                </g>
              )
            })}

            {/* 正在拉的线。 */}
            {draftPath ? (
              <path
                d={draftPath}
                fill="none"
                stroke="#f59e0b"
                strokeWidth={1.5}
                strokeDasharray="4 4"
                opacity={0.8}
              />
            ) : null}
          </svg>

          {/* 节点层 */}
          {/* 插件节点：每个插件一个独立小块，在主体上方。
              四种状态用不同的点色与边框，让「生效 / 待机 / 关闭 / 查不到」
              在扫一眼时就能分开 —— 统一灰会让「没装」和「装了没启用」
              看起来一样。 */}
          {pluginNodes.map((p) => {
            const dot =
              p.state === 'active'
                ? 'bg-ok'
                : p.state === 'standby'
                  ? 'bg-warn'
                  : p.state === 'off'
                    ? 'bg-dim/55'
                    : 'bg-dim/25'
            // off = 确定不可用（代码里没有），边框虚线；
            // unknown = 查不到，边框实线但很淡。这两种含义不同。
            const box =
              p.state === 'off'
                ? 'border-dashed border-line'
                : p.state === 'unknown'
                  ? 'border-line'
                  : 'border-line2'
            const nameColor = p.state === 'off' ? 'text-dim' : 'text-ink'
            return (
              <div
                key={p.key}
                style={{ transform: `translate(${p.x}px, ${p.y}px)`, width: PLUG_W, height: PLUG_H }}
                className={`absolute left-0 top-0 rounded border bg-panel/80 px-2 py-1.5 transition-colors hover:border-accent/50 ${box}`}
                title={`${p.role}\n\n状态依据：${p.basis}`}
              >
                <div className="flex items-center gap-1.5">
                  <span className={`h-1 w-1 shrink-0 rounded-full ${dot}`} />
                  <span className={`truncate font-mono text-[10px] ${nameColor}`} title={p.id}>
                    {p.id}
                  </span>
                </div>
                <div className="mt-0.5 truncate text-[9px] text-dim" title={p.capability || p.role}>
                  {p.capability || p.role}
                </div>
              </div>
            )
          })}

          {ORDER.map((id) => {
            const layer = LAYERS[id]
            const p = pos[id]
            const stats = statsFor(id, health, adapters)
            const isActive = activeNodes.has(id)
            const isSelected = selected === id
            const isDragging = dragging === id
            return (
              <div
                key={id}
                role="button"
                tabIndex={0}
                aria-label={`${layer.title}节点`}
                onPointerDown={(e) => onPointerDown(id, e)}
                onPointerMove={(e) => onPointerMove(id, e)}
                onPointerUp={onPointerUp}
                onPointerCancel={onPointerUp}
                onClick={(e) => {
                  e.stopPropagation()
                  onSelect(isSelected ? null : id)
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    onSelect(isSelected ? null : id)
                  }
                }}
                style={{ transform: `translate(${p.x}px, ${p.y}px)`, width: NODE_W, height: NODE_H }}
                className={`absolute left-0 top-0 cursor-grab rounded-lg border bg-panel outline-none transition-colors ${
                  isDragging ? 'cursor-grabbing' : ''
                } ${
                  isActive
                    ? 'border-accent/60'
                    : isSelected
                      ? 'border-line2'
                      : 'border-line hover:border-line2'
                }`}
              >
                {/* 呼吸光晕：执行中的节点才画。用 absolute 伪层而不是 box-shadow，
                    这样不参与布局、也不触发重排。 */}
                {isActive ? (
                  <div
                    aria-hidden="true"
                    className="node-glow pointer-events-none absolute -inset-px rounded-lg"
                    style={{ boxShadow: '0 0 0 1px rgba(245,158,11,0.5), 0 0 28px 2px rgba(245,158,11,0.28)' }}
                  />
                ) : null}

                <div className="relative flex h-full flex-col p-4">
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      <div className="text-[13px] font-medium tracking-wide text-ink">{layer.title}</div>
                      <div className="mt-0.5 text-[11px] text-dim">{layer.subtitle}</div>
                    </div>
                    {/* 状态点：未知用空心圈，与「已连接」和「本轮经过」都区分开。 */}
                    <span
                      className={`mt-0.5 inline-flex h-2 w-2 shrink-0 rounded-full ${
                        isActive ? 'bg-accent' : unknown ? 'border border-dim/60 bg-transparent' : 'bg-ok/70'
                      }`}
                      title={
                        isActive ? '本轮消息正在经过' : unknown ? '状态未知：后端未连接' : '已连接'
                      }
                    />
                  </div>

                  <div className="mt-3 h-px w-full bg-line" />

                  <dl className="mt-3 flex-1 space-y-1.5 overflow-hidden">
                    {stats.map((s) => (
                      <div key={s.key} className="flex items-baseline justify-between gap-3 text-[11px]">
                        <dt className="shrink-0 text-dim">{s.key}</dt>
                        <dd
                          className={`truncate text-right font-mono ${
                            s.source === 'health' ? 'text-ink' : 'text-dim'
                          }`}
                          title={`${s.key}：${s.value}`}
                        >
                          {s.value}
                        </dd>
                      </div>
                    ))}
                  </dl>

                  <div className="mt-2 flex items-center justify-between text-[10px] text-dim">
                    <span className="font-mono">{layer.transport}</span>
                    <span>{isSelected ? '收起详情' : '详情'}</span>
                  </div>
                </div>

                {/* 加号：从这个节点拉一条线出去。
                    放在节点右下角外侧，不占节点内部空间 ——
                    节点里已经塞满了状态行。 */}
                <LinkHandle
                  active={linking?.from === id}
                  onDown={(e) => {
                    e.stopPropagation()
                    onLinkStart(id)
                  }}
                />
              </div>
            )
          })}

          {/* 用户新建的工具块 */}
          {blocks.map((b) => {
            const bp = blockPos[b.id]
            if (!bp) return null
            const isHover = hover === b.id
            const isSource = linking?.from === b.id
            return (
              <div
                key={b.id}
                onDoubleClick={(e) => {
                  e.stopPropagation()
                  onBlockEdit?.(b.id)
                }}
                title={onBlockEdit ? '双击编辑' : undefined}
                style={{ transform: `translate(${bp.x}px, ${bp.y}px)`, width: BLOCK_W, height: BLOCK_H }}
                className={`absolute left-0 top-0 rounded-lg border border-dashed bg-panel/90 transition-colors ${
                  isHover
                    ? 'border-accent'
                    : isSource
                      ? 'border-accent/60'
                      : 'border-line2 hover:border-line2'
                }`}
              >
                <div className="flex h-full flex-col p-3">
                  <div className="flex items-start justify-between gap-1.5">
                    <div className="min-w-0">
                      <div className="truncate text-[12px] text-ink" title={b.title}>
                        {b.title}
                      </div>
                      <div className="mt-0.5 truncate text-[10px] text-dim" title={b.subtitle}>
                        {b.subtitle}
                      </div>
                    </div>
                    {/* 「意图」标记：让用户记得这是他画的，不是后端真有的。 */}
                    <span className="shrink-0 rounded border border-line2 px-1 py-0.5 font-mono text-[9px] text-dim">
                      待接
                    </span>
                  </div>

                  <div className="mt-2 flex-1 overflow-hidden">
                    {b.target ? (
                      <div
                        className="truncate rounded border border-line bg-bg px-1.5 py-1 font-mono text-[10px] text-dim"
                        title={b.target}
                      >
                        {b.target}
                      </div>
                    ) : (
                      <div className="text-[10px] text-dim/70">没写命令或地址</div>
                    )}
                  </div>

                  <div className="mt-2 flex items-center justify-between">
                    <span className="font-mono text-[9px] uppercase text-dim">{b.kind}</span>
                    <div className="flex items-center gap-1">
                      {onBlockEdit ? (
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation()
                            onBlockEdit(b.id)
                          }}
                          aria-label={`编辑 ${b.title}`}
                          title="编辑"
                          className="rounded p-0.5 text-dim transition-colors hover:text-accent"
                        >
                          <Pencil className="h-3 w-3" />
                        </button>
                      ) : null}
                      {onBlockRemove ? (
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation()
                            onBlockRemove(b.id)
                          }}
                          aria-label={`删除 ${b.title}`}
                          className="rounded px-1 text-[10px] text-dim transition-colors hover:text-err"
                        >
                          删除
                        </button>
                      ) : null}
                    </div>
                  </div>
                </div>

                <LinkHandle
                  active={isSource}
                  onDown={(e) => {
                    e.stopPropagation()
                    onLinkStart(b.id)
                  }}
                />
              </div>
            )
          })}
        </div>
      </div>

      {/* 空闲提示：连线图静止时告诉人「发一条消息看它怎么流」。 */}
      {!busy ? (
        <div className="pointer-events-none absolute bottom-3 left-4 z-10 text-[11px] text-dim">
          {unknown ? '状态未知 · 后端未连接，连线图没有数据可画' : '空闲 · 发一条消息可看到数据流过三层'}
        </div>
      ) : null}
    </div>
  )
}

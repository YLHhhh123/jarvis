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
import type { AdapterInfo, Health } from '../../api/types'
import { LAYERS, statsFor, type NodeId } from './layerData'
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
  /** 在线适配器（来自 /v1/adapters）。
ull = 还没读到，别当空数组用。 */
  adapters: AdapterInfo[] | null
  /** 当前阶段。`null` = 空闲。 */
  stage: StageEvent | null
  /** 一轮是否结束（用于把光点收掉）。 */
  busy: boolean
  selected: NodeId | null
  onSelect: (id: NodeId | null) => void
}

const ORDER: NodeId[] = ['adapter', 'brain', 'exec']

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

export function FlowCanvas({ health, adapters, stage, busy, selected, onSelect }: FlowCanvasProps) {
  const wrapRef = useRef<HTMLDivElement | null>(null)
  // 视口尺寸（真实像素）。
  const [view, setView] = useState({ w: 1200, h: 460 })
  // 缩放系数：画布比三节点横排所需的最小尺寸窄时整体缩小。
  const scale = Math.min(1, view.w / MIN_W, view.h / MIN_H)
  // 逻辑尺寸 = 视口 / 缩放。节点坐标、连线、拖拽夹取都按它算。
  const size = { w: view.w / scale, h: view.h / scale }
  const [pos, setPos] = useState<Record<NodeId, Pos>>(() => defaultLayout(1200, 460))
  const [dragging, setDragging] = useState<NodeId | null>(null)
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

  const activity = stage ? STAGE_ACTIVITY[stage] : { nodes: [] as NodeId[], edges: [] as Array<[NodeId, NodeId]> }

  const activeEdges = useMemo(() => {
    const s = new Set<string>()
    activity.edges.forEach(([a, b]) => s.add(`${a}-${b}`))
    return s
  }, [activity])

  const activeNodes = useMemo(() => new Set<NodeId>(activity.nodes), [activity])

  /** 两条连线：适配器→决策部、决策部→执行部。 */
  const edges = useMemo(() => {
    const mk = (from: NodeId, to: NodeId) => {
      const a = pos[from]
      const b = pos[to]
      const x1 = a.x + NODE_W
      const y1 = a.y + NODE_H / 2
      const x2 = b.x
      const y2 = b.y + NODE_H / 2
      // 水平三次贝塞尔：控制点水平外推，曲线永远从左边缘进、右边缘出，
      // 节点上下错开时也不会出现「先往下拐再回来」的难看折返。
      const dx = Math.max(48, Math.abs(x2 - x1) * 0.5)
      return {
        id: `${from}-${to}` as const,
        d: `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`,
        mid: { x: (x1 + x2) / 2, y: (y1 + y2) / 2 },
        from,
        to,
      }
    }
    return [mk('adapter', 'brain'), mk('brain', 'exec')]
  }, [pos])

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
        <span className="hidden sm:inline">拖动节点 · 点击展开详情</span>
        {scale < 1 ? (
          <span className="font-mono text-[10px] text-dim/80" title="画布比三节点横排所需的宽度窄，已整体等比缩小">
            {Math.round(scale * 100)}%
          </span>
        ) : null}
      </div>

      <div
        ref={wrapRef}
        className="relative h-full w-full select-none"
        onClick={(e) => {
          if (e.target === e.currentTarget) onSelect(null)
        }}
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
          </svg>

          {/* 节点层 */}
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

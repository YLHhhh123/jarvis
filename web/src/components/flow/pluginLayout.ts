/**
 * 插件节点的排布。
 *
 * ## 为什么插件要拆成独立节点
 *
 * 原来插件只是主体节点里的一行行文字（「详情」面板里）。那样看不出
 * **拓扑**：`recall-vector` 和 `recall-keyword` 是同一个能力的两个实现
 * （互斥），而 `llm-openai` 与 `tools-builtin` 是上下游关系 —— 这两种
 * 关系在列表里长得一模一样。
 *
 * 拆成节点后，「谁连到谁」变成空间关系，一眼能看出：
 * 每个插件有一条线连到它所属的主体，线本身说明「它在为这一层供能」。
 *
 * ## 为什么插件排在主体上方而不是环绕
 *
 * 三个主体是**水平**排的。环绕式放射（花瓣状）在水平排布下会让相邻
 * 主体的插件挤在一起 —— 比如 adapter 的右侧插件和 brain 的左侧插件
 * 落在同一块空白里，读者分不清谁是谁的。
 *
 * 向上排则每层独占一条垂直带，带与带之间不重叠，连线也不需要交叉。
 * 向下留白给「阶段时间线」与空闲提示。
 */

import type { NodeId } from './layerData'

/** 插件节点尺寸。比主体小一档：它是主体的组成部分，不是并列的层。 */
export const PLUG_W = 148
export const PLUG_H = 46

/** 同一列里相邻插件的垂直间距（含节点自身高度后的增量）。 */
const ROW_GAP = 54

/** 插件列与主体顶部的间距。留出来给连线。 */
export const PLUG_GAP = 34

/** 一个插件节点在画布上的落位与归属。 */
export interface PluginNode {
  /** 全局唯一：`<layer>:<pluginId>`。 */
  key: string
  /** 所属层。 */
  layer: NodeId
  /** 插件自己的 id（`llm-openai` / `qq` / `LocalProcess`）。 */
  id: string
  role: string
  /** 状态。与 `PluginRow['state']` 同义。 */
  state: 'active' | 'standby' | 'off' | 'unknown'
  /** 状态依据（一句话）。悬停显示。 */
  basis: string
  /** 能力名（`ChatProvider` / `Tools`）。没有时为空。 */
  capability: string
  x: number
  y: number
}

/**
 * 每层排几列。
 *
 * 判据是「插件簇要不要比主体宽」：
 * - 5 个及以下排单列：单列宽 148 < 主体 268，居中后完全落在主体上方，
 *   视觉上就是「从主体长出来的一摞」。
 * - 6 个以上排两列：8 个排单列会往上堆到 8*54=432px，把画布顶穿。
 *
 * 两列宽 308 比主体宽 40px，居中后左右各溢出 20px。这个溢出是**故意的**：
 * 硬压成单列会让簇高得离谱，而 20px 的溢出在视觉上只是「微微探出」，
 * 比一摞八层好得多。
 */
function columnsFor(count: number): number {
  return count <= 5 ? 1 : 2
}

/** 两列之间的间隙。 */
const COL_GAP = 12

/**
 * 按主体位置计算插件节点的落位。
 *
 * 排列规则：
 * - 单列时，所有插件在主体上方居中对齐
 * - 双列时，左列放前半、右列放后半（都在主体上方）
 * - 列内从下往上排：离主体最近的排在下面，这样连线最短
 *
 * `bounds` 是画布可用的逻辑宽度。双列总宽（148*2+12=308）比主体（268）
 * 宽 40px，纯居中会让最左/最右那一簇顶出画布边缘（实测 adapter 与 exec
 * 都被切掉一角）。所以最后统一钳进 `[8, bounds.w - 8]`。
 */
export function layoutPlugins(
  layer: NodeId,
  rows: Array<Omit<PluginNode, 'key' | 'layer' | 'x' | 'y'>>,
  host: { x: number; y: number; w: number },
  bounds?: { w: number },
): PluginNode[] {
  const n = rows.length
  if (n === 0) return []

  let cols = columnsFor(n)

  // # 画布太窄时退化成单列
  //
  // 双列总宽是 `PLUG_W * 2 + COL_GAP` = 308。若画布可用宽度装不下，
  // 后面的「钳进 [8, w-8]」只能调起点，无法解决总宽超限 ——
  // 实测 bounds.w=320 时最右侧框右边缘到 316，而允许的上界是 312，
  // 也就是**一定会被切掉 4px**（更窄的画布切得更多）。
  //
  // 与其切掉，不如少用一列：单列虽然高一些，但横向必定放得下
  // （只要 bounds.w >= PLUG_W + 16）。
  if (bounds) {
    const widthOf = (c: number) => c * PLUG_W + (c - 1) * COL_GAP
    while (cols > 1 && widthOf(cols) > bounds.w - 16) {
      cols -= 1
    }
  }

  const perCol = Math.ceil(n / cols)

  const totalW = cols * PLUG_W + (cols - 1) * COL_GAP
  let startX = host.x + (host.w - totalW) / 2

  // 钳进画布。只调起点，不改变列间距 —— 否则两列会互相重叠。
  if (bounds) {
    const maxStart = Math.max(8, bounds.w - totalW - 8)
    startX = Math.min(Math.max(startX, 8), maxStart)
  }

  return rows.map((r, i) => {
    const col = Math.floor(i / perCol)
    const rowInCol = i % perCol
    // 从下往上：rowInCol 越大越靠上。
    const y = host.y - PLUG_GAP - (rowInCol + 1) * ROW_GAP + (ROW_GAP - PLUG_H)
    return {
      ...r,
      key: `${layer}:${r.id}`,
      layer,
      x: startX + col * (PLUG_W + COL_GAP),
      y,
    }
  })
}

/** 连线：插件底部中点 → 主体顶部。 */
export function pluginEdge(p: PluginNode, host: { x: number; y: number; w: number }) {
  const x1 = p.x + PLUG_W / 2
  const y1 = p.y + PLUG_H
  const x2 = host.x + host.w / 2
  const y2 = host.y
  // 垂直线略微弯曲：插件与主体中线不对齐时，直线会显得生硬。
  const dy = Math.max(12, (y2 - y1) * 0.5)
  return {
    d: `M ${x1} ${y1} C ${x1} ${y1 + dy}, ${x2} ${y2 - dy}, ${x2} ${y2}`,
    mid: { x: (x1 + x2) / 2, y: (y1 + y2) / 2 },
  }
}

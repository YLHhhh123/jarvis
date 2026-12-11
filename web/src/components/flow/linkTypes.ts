/**
 * 连线图上的「链接块」与「链接请求」。
 *
 * ## 三种东西，别混
 *
 * 1. **层节点**（`adapter` / `brain` / `exec`）—— 后端真实存在的三层，
 *    位置由布局决定，**不能删**。
 * 2. **工具块**（`ToolBlock`）—— 用户在画布上新建的「额外工具」，
 *    代表一个想接进来的能力（一个 MCP 服务、一个脚本、一个外部 API）。
 *    它是**意图**，不是后端已存在的东西。
 * 3. **链接请求**（`LinkRequest`）—— 用户把两个块用加号连起来时产生的
 *    「请把 A 和 B 打通」的请求。它有生命周期：草稿 → 已发送 → 成功 / 失败。
 *
 * ## 为什么链接请求要单独建模
 *
 * 用户连线是一个**动作**，不是一个状态。动作会失败（决策部说「这两个没法打通」），
 * 失败要在图上留下痕迹（虚线 + 红叉），而不是悄悄消失。
 * 把请求和连线分开，才能画出「虚线 = 请求中」「红叉 = 被拒」这些中间态。
 */

/** 画布上所有可连线的东西。层节点与工具块共用一个 id 空间。 */
export type BlockId = string

/** 内置三层节点的 id。 */
export const CORE_NODES = ['adapter', 'brain', 'exec'] as const
export type CoreNodeId = (typeof CORE_NODES)[number]

export function isCoreNode(id: BlockId): id is CoreNodeId {
  return (CORE_NODES as readonly string[]).includes(id)
}

/** 用户新建的工具块。 */
export interface ToolBlock {
  id: BlockId
  /** 显示名。用户可改。 */
  title: string
  /** 一句话说明它是什么能力。 */
  subtitle: string
  /**
   * 这个块想接什么类型的东西。
   *
   * 为什么需要它：决策部要判断「这两个能不能打通」，而判断依据不能只有名字。
   * 有了类型，前端能把「能力缺口」说清楚，请求正文也才有内容可写。
   */
  kind: 'mcp' | 'script' | 'http' | 'unknown'
  /** 命令或地址。`kind` 为 `unknown` 时可空。 */
  target: string
  createdAt: number
}

/** 链接请求的状态。 */
export type LinkStatus =
  /** 用户刚拉出线，还没松手到目标上。 */
  | 'draft'
  /** 已交给决策部，等它判断。 */
  | 'pending'
  /** 决策部说可以打通。 */
  | 'ok'
  /** 决策部拒绝，或执行失败。 */
  | 'failed'
  /** 用户在等待期间主动放弃。**不是失败** —— 没有结论，图上不留红叉。 */
  | 'cancelled'

/**
 * 一次「把 A 和 B 打通」的请求。
 *
 * `from` / `to` 是块 id。方向有意义：请求正文写的是
 * 「让 `from` 能调用 `to`」，反过来是另一件事。
 */
export interface LinkRequest {
  id: string
  from: BlockId
  to: BlockId
  status: LinkStatus
  /** 用户可选的补充说明。会进请求正文。 */
  note: string
  createdAt: number
  /** 失败时的原因（决策部给的）。前端只显示，不自己编。 */
  error?: string
  /** 成功时决策部回的说明。 */
  result?: string
  /**
   * 这次判断走的是哪条路：`rule`（本地规则，秒回）/ `llm`（问模型，3-13 秒）。
   *
   * 为什么要留着：用户看到「被拒」时，第一个问题就是「是规则不让还是
   * 模型判断不行」—— 前者改配置能解决，后者要换接法。
   */
  decidedBy?: 'rule' | 'llm'
  /**
   * 决策部建议的配置变更。**只显示，不自动应用**。
   *
   * 模型给的 `path` 可能根本不在 `/v1/config/schema` 里，
   * 直接写回会让配置坏掉。
   */
  configChanges?: Array<{ path: string; value: string }>
  /**
   * 五道闸门的逐项结论。
   *
   * # 为什么要留在图上
   *
   * 连接画出来之后，用户能记住的只有「这两个之间有条线」。
   * 而一条连接为什么成立 / 为什么被拒，恰恰是**闸门**给出的 ——
   * 只说「不通过」而不说是哪道拦的，用户不知道该改什么。
   *
   * 网络错误时没有这个值（压根没走到闸门）。
   */
  gates?: Array<{
    gate: string
    pass: boolean
    detail: string
    by: 'rule' | 'llm'
  }>
  /**
   * 过了全部闸门、**等用户确认**的变更。
   *
   * 与 `configChanges` 的区别：后者是模型「建议」的（可能根本不在
   * 白名单里，只是参考）；这里的每一条都通过了字段校验与风险评估，
   * 可以直接应用。`reload` 说明改完要不要重启。
   */
  pendingChanges?: Array<{
    path: string
    value: unknown
    reload: 'hot' | 'restart'
  }>
  /** 真正发出去的时刻（unix 毫秒）。用来算「已等 N 秒」。 */
  startedAt?: number
  /** 拿到结果的时刻（unix 毫秒）。用来在结果里显示耗时。 */
  settledAt?: number
}

/** 画布坐标。 */
export interface Pos {
  x: number
  y: number
}

/** 拖拽连线时的临时状态：线已经拉出来，还没落到目标上。 */
export interface LinkingState {
  from: BlockId
  /** 指针当前位置（逻辑坐标）。 */
  cursor: Pos
}

/**
 * 把待确认变更的值渲染成一行可读文本。
 *
 * # 为什么要专门处理
 *
 * 后端的 `value` 是 `serde_json::Value` —— 形状不固定：字符串、数字、
 * 布尔、数组、对象都可能。直接 `String(value)` 会得到 `[object Object]`，
 * 那等于什么都没显示。
 *
 * 规则：
 * - 字符串原样（不加引号 —— 用户看的是值，不是 JSON）
 * - 其它标量用 `String`（`true` / `42` / `null` 都对）
 * - 数组与对象用紧凑 JSON，长的话 CSS 那边会 `break-all` 折行
 *
 * 放在这里而不是某个组件里：`LinkDetail` 与 `LinkConfirm` 都要用，
 * 两处各写一份迟早会不一致。
 */
export function formatPendingValue(value: unknown): string {
  if (typeof value === 'string') return value
  if (value === null || value === undefined) return 'null'
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  try {
    return JSON.stringify(value)
  } catch {
    // 循环引用之类 —— 不该发生在 JSON 值上，但别让整个面板崩掉
    return '[无法显示]'
  }
}

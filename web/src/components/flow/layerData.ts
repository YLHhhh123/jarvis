/**
 * 连线图的数据：三层各是什么、装了哪些插件、状态从哪来。
 *
 * 关键约定：**每一项都要标出数据来源**。
 * 后端只有 7 个端点、没有任何管理 API，所以这里的值只有两种来源：
 *   - `health` —— `/v1/health` 真实回报的生效值；
 *   - `static` —— 代码里读出来的事实（插件 id / 平台名），后端查不到。
 * 「配置值」在 serve 模式下前端拿不到，界面上一律标成「未上报」而不是编一个。
 */

import type { AdapterInfo, Health } from '../../api/types'

export type NodeId = 'adapter' | 'brain' | 'exec'
export type EdgeId = 'adapter-brain' | 'brain-exec'

export interface PluginRow {
  /** 插件 / 平台 id。 */
  id: string
  /** 一句话说明它干什么。 */
  role: string
  /** 加载状态。`health` 决定的是「哪个生效」，不是「哪个装了」。 */
  state: 'active' | 'standby' | 'off' | 'unknown'
  /** 状态依据的来源，写给人看。 */
  basis: string
  /** 它实现的能力接口（`ChatProvider` / `Tools` / `LocalProcess`）。
   *  拆成独立节点后，这个字段画在节点上 —— 光看 id 不知道它是什么类型的插件。 */
  capability?: string
}

export interface LayerMeta {
  id: NodeId
  title: string
  subtitle: string
  /** 这层的传输方式（连线标签）。 */
  transport: string
}

/** 三层的静态身份。 */
export const LAYERS: Record<NodeId, LayerMeta> = {
  adapter: {
    id: 'adapter',
    title: '适配器',
    subtitle: '消息平台接入',
    transport: 'HTTP',
  },
  brain: {
    id: 'brain',
    title: '决策部',
    subtitle: 'LLM · 记忆 · 人格',
    transport: 'stdio',
  },
  exec: {
    id: 'exec',
    title: '执行部',
    subtitle: '本地进程 · MCP',
    transport: 'stdio / tcp',
  },
}

/** 决策部的 8 个内置插件（`jarvis-brain/src/builtin/mod.rs` 的 `builtin_plugins()`）。 */
const BRAIN_PLUGINS: Array<{ id: string; role: string; capability: string }> = [
  { id: 'llm-openai', role: 'OpenAI 兼容协议对话', capability: 'ChatProvider' },
  { id: 'recall-vector', role: '向量语义召回', capability: 'Recall' },
  { id: 'recall-keyword', role: '关键词召回（降级路径）', capability: 'Recall' },
  { id: 'audio-openai', role: '语音识别 / 合成（HTTP 上游）', capability: 'Audio' },
  { id: 'audio-local', role: '语音识别（本地 CLI）', capability: 'Audio' },
  { id: 'tools-builtin', role: '工具注册表 + 内部分发器', capability: 'Tools' },
  { id: 'persona-default', role: '人格检测 / 反思', capability: 'Persona' },
  { id: 'team-default', role: '多智能体委派', capability: 'Team' },
]

/** 适配器内置的 5 个平台（`adapters/core/jarvis_adapter/builtin/`）。 */
/** 适配器平台。`proto` 是它在插件节点第二行显示的东西 ——
 *  笼统写 `AdapterPlugin` 会让五个节点长得一模一样，看不出差别。 */
const ADAPTER_PLATFORMS: Array<{ id: string; role: string; proto: string }> = [
  { id: 'qq', role: 'OneBot v11 反向 WebSocket（NapCat 主动连过来）', proto: 'OneBot v11' },
  { id: 'telegram', role: 'Bot API 长轮询 / webhook', proto: 'Bot API' },
  { id: 'discord', role: 'Gateway', proto: 'Gateway' },
  { id: 'wecom', role: '企业微信', proto: 'WeCom' },
  { id: 'ilink', role: 'iLink', proto: 'iLink' },
]

/** 执行部的 5 个能力（`jarvis-exec/src/plugin/mod.rs` 的 `ExecCapability`）。
 *
 *  只有 local 与 mcp 有实现；其余三个是**声明了但没实现**的能力位。
 *  列出来而不是省略，是为了让「这条路还没通」可视化 ——
 *  用户看到灰色的 http / container / remote 节点，就知道现在只能走前两条。 */
const EXEC_BACKENDS: Array<{ id: string; role: string; capability: string; implemented: boolean }> = [
  { id: 'LocalProcess', role: '本地子进程（cmd / powershell / sh / bash）', capability: 'LocalProcess', implemented: true },
  { id: 'McpTool', role: 'MCP 服务端工具（mcp:<server>.<tool>）', capability: 'McpTool', implemented: true },
  { id: 'HttpRequest', role: '直接发 HTTP 请求（未实现）', capability: 'HttpRequest', implemented: false },
  { id: 'Container', role: '容器内执行（未实现）', capability: 'Container', implemented: false },
  { id: 'RemoteNode', role: '远程节点执行（未实现）', capability: 'RemoteNode', implemented: false },
]

/**
 * 适配器层的插件行。
 *
 * 适配器是独立进程，但后端有 `/v1/adapters`（心跳注册表）：
 * 注册了的平台显示真实状态，没注册的就是「未接」——
 * 那个「未接」现在是**事实**（它真的没连上），不是「查不到」。
 */
export function adapterPlugins(adapters: AdapterInfo[] | null): PluginRow[] {
  // 后端没起 / 还没拉到：诚实地说「查不到」，别把空数组当成「一个都没接」。
  if (adapters === null) {
    return ADAPTER_PLATFORMS.map((p) => ({
      id: p.id,
      role: p.role,
      capability: p.proto,
      state: 'unknown' as const,
      basis: '尚未读到 /v1/adapters',
    }))
  }

  // 同一个平台可能起了多个实例（两个 QQ 号），按平台聚合但保留 id 列表。
  const byPlatform = new Map<string, AdapterInfo[]>()
  for (const a of adapters) {
    const arr = byPlatform.get(a.platform) ?? []
    arr.push(a)
    byPlatform.set(a.platform, arr)
  }

  const rows: PluginRow[] = ADAPTER_PLATFORMS.map((p) => {
    const live = byPlatform.get(p.id)
    if (!live || live.length === 0) {
      return {
        id: p.id,
        role: p.role,
        capability: p.proto,
        state: 'off' as const,
        basis: '未在注册表里（没起，或心跳已过期）',
      }
    }
    const ids = live.map((a) => a.id).join('、')
    const sessions = live.reduce((sum, a) => sum + a.active_sessions, 0)
    return {
      id: p.id,
      role: p.role,
      capability: p.proto,
      state: 'active' as const,
      basis: `${live.length} 个实例（${ids}）· ${sessions} 个会话在跑`,
    }
  })

  // 后端注册了但我们不认识的平台（将来新增的）—— 不能吞掉。
  for (const [platform, live] of byPlatform) {
    if (ADAPTER_PLATFORMS.some((p) => p.id === platform)) continue
    rows.push({
      id: platform,
      role: '未在前端清单里的平台',
      state: 'active' as const,
      basis: `${live.length} 个实例 · ${live.map((a) => a.id).join('、')}`,
    })
  }

  return rows
}

/** 决策部的插件行：拿 health 的生效值去认领。 */
export function brainPlugins(health: Health | null): PluginRow[] {
  const backend = health?.recall_backend
  const personaOn = health ? health.persona !== 'none' && health.persona !== '' : false
  const teamOn = Boolean(health?.team)

  return BRAIN_PLUGINS.map((p) => {
    if (p.id === 'llm-openai') {
      return {
        id: p.id,
        role: p.role,
        capability: p.capability,
        state: health ? 'active' : 'unknown',
        basis: health ? `生效模型 ${health.model}` : '等 health',
      }
    }
    if (p.id === 'recall-vector') {
      return {
        id: p.id,
        role: p.role,
        capability: p.capability,
        state: !backend ? 'unknown' : backend === 'vector' ? 'active' : 'standby',
        basis: !backend
          ? 'health 未回报 recall_backend'
          : backend === 'vector'
            ? `health 回报 recall_backend=vector`
            : `health 回报 recall_backend=${backend}，语义检索未启用`,
      }
    }
    if (p.id === 'recall-keyword') {
      return {
        id: p.id,
        role: p.role,
        capability: p.capability,
        state: !backend ? 'unknown' : backend === 'keyword' ? 'active' : 'standby',
        basis: !backend
          ? 'health 未回报 recall_backend'
          : backend === 'keyword'
            ? 'health 回报 recall_backend=keyword，正在走降级路径'
            : `被 ${backend} 顶替`,
      }
    }
    if (p.id === 'audio-openai' || p.id === 'audio-local') {
      // 语音能力在 /v1/models 里查得到：没配语音时列表里只有对话模型。
      return {
        id: p.id,
        role: p.role,
        capability: p.capability,
        state: 'unknown' as const,
        basis: '语音后端是否装配看 /v1/models 是否列出语音模型（见控制台）',
      }
    }
    if (p.id === 'persona-default') {
      return {
        id: p.id,
        role: p.role,
        capability: p.capability,
        state: !health ? 'unknown' : personaOn ? 'active' : 'off',
        basis: !health ? '等 health' : personaOn ? `生效人格 ${health.persona}` : 'health 回报 persona=none，未启用',
      }
    }
    if (p.id === 'team-default') {
      return {
        id: p.id,
        role: p.role,
        capability: p.capability,
        state: !health ? 'unknown' : teamOn ? 'active' : 'off',
        basis: !health ? '等 health' : teamOn ? (health.team as string) : 'health 无 team 键，团队未启用',
      }
    }
    // 兜底：没被上面任何分支认领的插件。
    //
    // # 没有 health 时不能报 active
    //
    // 这里的兜底原本无条件写 `active`，理由是「内核默认装配」——
    // 但那是**编译进二进制**的事实，不是**此刻在跑**的事实。
    // health 为 null 说明后端都没连上，报 active 会让画布显示一个
    // 全绿的内核，而实际什么都没在跑。
    return {
      id: p.id,
      role: p.role,
      state: !health ? ('unknown' as const) : ('active' as const),
      basis: !health ? '等 health' : '内核默认装配',
    }
  })
}

/** 执行部的后端行。并发上限来自 health；后端注册情况后端不回报。 */
export function execPlugins(health: Health | null): PluginRow[] {
  const shells = health?.exec_shells
  return EXEC_BACKENDS.map((b) => {
    // 未实现的能力位：状态是 off，依据写清「代码里还没有这个后端」。
    // 不写 unknown —— unknown 的意思是「查不到」，而这里是**确定没有**。
    if (!b.implemented) {
      return {
        id: b.id,
        role: b.role,
        state: 'off' as const,
        basis: 'ExecCapability 里声明了但没有实现，当前不可用',
        capability: b.capability,
      }
    }
    if (b.id === 'LocalProcess') {
      // # 没有 health 就不能报 active
      //
      // `health === null` 的意思是「后端没连上 / 还没拉到」，此时我们对
      // 执行部**一无所知**。原来的实现无条件报 `active`，只把依据写成
      // 「未上报」—— 那是自相矛盾的：既然什么都不知道，凭什么说它在跑？
      //
      // 后果很具体：后端没起时，画布上执行部显示成绿色的 active，
      // 用户会去查「为什么执行不了命令」，而真相是整个后端都没起来。
      if (!health) {
        return {
          id: b.id,
          role: b.role,
          state: 'unknown' as const,
          basis: '尚未读到 /v1/health，执行部状态未知',
          capability: b.capability,
        }
      }
      return {
        id: b.id,
        role: b.role,
        state: 'active' as const,
        basis:
          `health 回报 exec_max_concurrent=${health.exec_max_concurrent ?? '未上报'}，` +
          `shells=${shells && shells.length > 0 ? shells.join(' / ') : '未上报'}（执行部握手自报）`,
        capability: b.capability,
      }
    }
    // MCP：后端不回报「注册了几个服务端」，所以只能如实说查不到。
    return {
      id: b.id,
      role: b.role,
      state: 'unknown' as const,
      basis: 'MCP 服务端按 [[exec.mcp_servers]] 配置注册，注册结果不回报给健康检查',
      capability: b.capability,
    }
  })
}

export function pluginsFor(
  id: NodeId,
  health: Health | null,
  adapters: AdapterInfo[] | null = null,
): PluginRow[] {
  if (id === 'adapter') return adapterPlugins(adapters)
  if (id === 'brain') return brainPlugins(health)
  return execPlugins(health)
}

/** 节点上要显示的「真实状态」键值。值全部来自 `/v1/health`。 */
export interface StatRow {
  key: string
  value: string
  /** 值从哪来 —— `health`（真实回报）/ `missing`（后端没给）。 */
  source: 'health' | 'missing'
}

/** 后端没起时，节点上该显示什么。 */
const OFFLINE_ROWS: StatRow[] = [{ key: '状态', value: '未知 · 后端未连接', source: 'missing' }]

export function statsFor(
  id: NodeId,
  health: Health | null,
  adapters: AdapterInfo[] | null = null,
): StatRow[] {
  if (!health) return OFFLINE_ROWS
  if (id === 'adapter') {
    // 「未接」以前是「后端查不到」，现在注册表能查了 ——
    // null = 还没拉到（查不到），空数组 = 真的一台都没接（事实）。
    // 这两种必须分开显示，混为一谈会让「功能坏了」和「没启动」看起来一样。
    if (adapters === null) {
      return [
        { key: '平台', value: '读取中…', source: 'missing' },
        { key: '传输', value: 'HTTP → /v1/chat', source: 'health' },
        { key: '会话隔离', value: '按 session_id 分会话', source: 'health' },
      ]
    }
    const platforms = new Set(adapters.map((a) => a.platform))
    const sessions = adapters.reduce((sum, a) => sum + a.active_sessions, 0)
    return [
      {
        key: '平台',
        value:
          adapters.length === 0
            ? '未接（0 / 5 启用）'
            : `${platforms.size} / 5 个平台 · ${adapters.length} 个实例`,
        source: adapters.length === 0 ? 'missing' : 'health',
      },
      { key: '在跑会话', value: String(sessions), source: 'health' },
      { key: '传输', value: 'HTTP → /v1/chat', source: 'health' },
      { key: '会话隔离', value: '按 session_id 分会话', source: 'health' },
    ]
  }
  if (id === 'brain') {
    return [
      { key: '模型', value: health.model, source: 'health' },
      { key: '人格', value: health.persona || 'none', source: 'health' },
      {
        key: '召回后端',
        value: health.recall_backend ?? '未上报',
        source: health.recall_backend ? 'health' : 'missing',
      },
      {
        key: '召回条数',
        value: health.recall_limit === undefined ? '未上报' : String(health.recall_limit),
        source: health.recall_limit === undefined ? 'missing' : 'health',
      },
    ]
  }
  return [
    {
      key: 'max_concurrent',
      value: health.exec_max_concurrent === undefined ? '未上报' : String(health.exec_max_concurrent),
      source: health.exec_max_concurrent === undefined ? 'missing' : 'health',
    },
    {
      // 真实值来自握手 `Ready.capabilities.shells`；缺键 = 执行部没连上。
      // 绝不回落到写死的 `cmd · powershell` —— 那是把「Windows 上的默认值」
      // 当成事实报给所有部署。
      key: 'shells',
      value: health.exec_shells && health.exec_shells.length > 0 ? health.exec_shells.join(' · ') : '未上报',
      source: health.exec_shells && health.exec_shells.length > 0 ? 'health' : 'missing',
    },
    { key: '阶段', value: '6 段 · Accept→Done', source: 'health' },
  ]
}

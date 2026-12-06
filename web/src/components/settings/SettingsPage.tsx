/**
 * 设置页：改配置。
 *
 * ## 为什么把 hot 和 restart 分成两组
 *
 * 后端热重载只能换 6 个字段（llm 的 5 个 + team.max_delegations），
 * 其余 24 个都要重启才生效。**把这两类混在一起显示，用户会以为改了没用** ——
 * 他改了 `server.bind` 看到「已保存」，但端口根本没变。
 *
 * 所以 restart 组用琥珀金边框 + 「需重启」标记，一眼能分开。
 *
 * ## 为什么敏感字段不显示 ••••
 *
 * `api_key` 回来的是 `{api_key_set: true, api_key_preview: "…lJco"}`，
 * 不是真值。显示 `••••••` 会让人以为那是掩码后的真值，
 * 而实际上他看到的是「已设置 + 尾部 4 位」。说清楚比假装安全好。
 */

import { useCallback, useEffect, useMemo, useState } from 'react'
import { getConfig, getConfigSchema, patchConfig, reloadConfig } from '../../api/client'
import type { ConfigField, ConfigView, PatchResult } from '../../api/types'

// ---------------------------------------------------------------------------
// 字段分组
// ---------------------------------------------------------------------------

/** 点路径 → 所属分组。未知路径归到「其他」，不会丢。 */
const GROUPS: Array<{ key: string; label: string; hint: string }> = [
  { key: 'llm', label: '主模型', hint: '对话用的大模型' },
  { key: 'embedding', label: '嵌入模型', hint: '向量召回用的模型' },
  { key: 'memory', label: '记忆', hint: '记忆库与召回策略' },
  { key: 'exec', label: '执行部', hint: '沙箱、超时、并发' },
  { key: 'brain', label: '大脑行为', hint: '失败降级、团队' },
  { key: 'team', label: '多智能体', hint: '委派预算' },
  { key: 'server', label: 'HTTP 服务', hint: '监听地址与入口' },
  { key: 'persona', label: '人格', hint: '人格库与默认人格' },
  { key: 'logging', label: '日志', hint: '日志级别' },
  { key: 'audio', label: '语音', hint: 'STT / TTS' },
]

function groupOf(path: string): string {
  const head = path.split('.')[0]
  return GROUPS.some((g) => g.key === head) ? head : 'other'
}

/** 渲染一个字段的当前值。 */
function renderValue(field: ConfigField, view: Partial<ConfigView>): string {
  // 敏感字段：view 里是哨兵对象，不是字符串。
  if (field.secret) {
    const segs = field.path.split('.')
    let node: unknown = view
    for (const s of segs) {
      if (node && typeof node === 'object') node = (node as Record<string, unknown>)[s]
      else {
        node = undefined
        break
      }
    }
    const m = node as { api_key_set?: boolean; api_key_preview?: string } | undefined
    if (!m || typeof m !== 'object') return '未由接口提供'
    if (!m.api_key_set) return '未设置'
    return `已设置${m.api_key_preview ? `（尾部 ${m.api_key_preview}）` : ''}`
  }

  if (field.current === undefined || field.current === null) return '未由接口提供'
  if (typeof field.current === 'boolean') return field.current ? '开' : '关'
  if (Array.isArray(field.current)) {
    return field.current.length ? field.current.join(', ') : '（空）'
  }
  if (typeof field.current === 'object') return JSON.stringify(field.current)
  if (typeof field.current === 'number') {
    // 后端有些值是 f32 序列化来的（0.7 → 0.699999988079071）。
    // 直接显示会把精度噪音当成真实配置，改完看着还以为是坏的。
    return String(Number(field.current.toFixed(6)))
  }
  return String(field.current)
}

// ---------------------------------------------------------------------------
// 组件
// ---------------------------------------------------------------------------

interface FieldRowProps {
  field: ConfigField
  display: string
  draft: string | undefined
  onChange: (path: string, value: string) => void
}

function FieldRow({ field, display, draft, onChange }: FieldRowProps) {
  const isRestart = field.reload === 'restart'
  const dirty = draft !== undefined && draft !== display

  return (
    <div
      className={`grid grid-cols-[1fr_minmax(0,260px)] items-center gap-4 border-b border-white/[0.06] px-3 py-2.5 last:border-b-0 ${
        dirty ? 'bg-amber/[0.04]' : ''
      }`}
    >
      <div className="min-w-0">
        <div className="flex items-center gap-2">
          <span className="text-[13px] text-ink">{field.label}</span>
          {isRestart && (
            <span
              className="rounded border border-amber/40 px-1.5 py-0.5 font-mono text-[10px] text-amber"
              title="改完写进配置文件，但要重启服务才生效"
            >
              需重启
            </span>
          )}
          {field.reload === 'hot' && (
            <span className="rounded border border-ok/30 px-1.5 py-0.5 font-mono text-[10px] text-ok">
              即时生效
            </span>
          )}
        </div>
        <div className="mt-0.5 truncate font-mono text-[11px] text-dim">
          {field.path}
          {field.description ? ` — ${field.description}` : ''}
        </div>
      </div>

      <div className="flex min-w-0 items-center gap-2">
        {field.type === 'boolean' ? (
          <button
            type="button"
            onClick={() => onChange(field.path, draft === 'true' ? 'false' : 'true')}
            className="rounded border border-white/10 px-2.5 py-1 font-mono text-[11px] text-ink transition-colors hover:border-amber/50"
          >
            {(draft ?? display) === 'true' ? '开' : '关'}
          </button>
        ) : field.options && field.options.length > 0 ? (
          <select
            value={draft ?? display}
            onChange={(e) => onChange(field.path, e.target.value)}
            className="w-full rounded border border-white/10 bg-panel px-2 py-1 font-mono text-[11px] text-ink outline-none transition-colors focus:border-amber/60"
          >
            {field.options.map((o: string) => (
              <option key={o} value={o} className="bg-panel">
                {o}
              </option>
            ))}
          </select>
        ) : field.secret ? (
          /* 敏感字段**不可编辑**：后端回的是哨兵对象而不是真值，
             在这里打字等于提交一个假的 key。改 key 要去 jarvis.toml。 */
          <div
            className="truncate rounded border border-white/[0.06] bg-panel/60 px-2 py-1 font-mono text-[11px] text-dim"
            title="后端不回明文。要改凭据请编辑 jarvis.toml"
          >
            {display}
          </div>
        ) : (
          <input
            value={draft ?? display}
            onChange={(e) => onChange(field.path, e.target.value)}
            spellCheck={false}
            className="w-full rounded border border-white/10 bg-panel px-2 py-1 font-mono text-[11px] text-ink outline-none transition-colors focus:border-amber/60"
          />
        )}
      </div>
    </div>
  )
}

export function SettingsPage() {
  const [view, setView] = useState<ConfigView | null>(null)
  const [fields, setFields] = useState<ConfigField[]>([])
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [result, setResult] = useState<PatchResult | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      // 两份数据一起拿：schema 说「能改什么」，view 说「现在是什么」。
      // 只拿 schema 会显示不了敏感字段的哨兵对象。
      const [cfg, schema] = await Promise.all([getConfig(), getConfigSchema()])
      setView(cfg)
      setFields(schema.fields ?? [])
      setDrafts({})
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const dirtyCount = useMemo(
    () =>
      Object.keys(drafts).filter((p) => {
        const f = fields.find((x) => x.path === p)
        return f && drafts[p] !== renderValue(f, view ?? {})
      }).length,
    [drafts, fields, view],
  )

  const onChange = useCallback((path: string, value: string) => {
    setDrafts((d) => ({ ...d, [path]: value }))
  }, [])

  const submit = useCallback(async () => {
    // 只发改过的字段。后端 PATCH 是「局部更新」，把没改的也发过去
    // 等于把旧值写回去 —— 万一中间有人改了别的，就会互相覆盖。
    const patch: Record<string, unknown> = {}
    for (const [path, raw] of Object.entries(drafts)) {
      const f = fields.find((x) => x.path === path)
      if (!f) continue
      if (f.type === 'integer') {
        const n = Number.parseInt(raw, 10)
        if (Number.isNaN(n)) continue
        patch[path] = n
      } else if (f.type === 'number') {
        const n = Number.parseFloat(raw)
        if (Number.isNaN(n)) continue
        patch[path] = n
      } else if (f.type === 'boolean') {
        patch[path] = raw === 'true'
      } else if (f.type === 'list') {
        patch[path] = raw
          .split(',')
          .map((s) => s.trim())
          .filter(Boolean)
      } else {
        patch[path] = raw
      }
    }
    if (Object.keys(patch).length === 0) return

    setSaving(true)
    setError(null)
    try {
      const r = await patchConfig(patch)
      setResult(r)
      await load()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setSaving(false)
    }
  }, [drafts, fields, load])

  const onReload = useCallback(async () => {
    setSaving(true)
    setError(null)
    try {
      const r = await reloadConfig()
      setResult(r)
      await load()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setSaving(false)
    }
  }, [load])

  const grouped = useMemo(() => {
    const map = new Map<string, ConfigField[]>()
    for (const f of fields) {
      const g = groupOf(f.path)
      const arr = map.get(g) ?? []
      arr.push(f)
      map.set(g, arr)
    }
    return map
  }, [fields])

  const hotCount = fields.filter((f) => f.reload === 'hot').length
  const restartCount = fields.length - hotCount

  return (
    <div className="flex h-full min-h-0 flex-col">
      {/* 顶栏 */}
      <div className="flex items-center gap-3 border-b border-white/[0.06] px-4 py-2.5">
        <div className="text-[13px] text-ink">配置</div>
        <div className="font-mono text-[11px] text-dim">
          {fields.length} 个可改字段 · {hotCount} 个即时生效 · {restartCount} 个需重启
        </div>
        <div className="flex-1" />
        {dirtyCount > 0 && (
          <span className="font-mono text-[11px] text-amber">{dirtyCount} 项待保存</span>
        )}
        <button
          type="button"
          onClick={onReload}
          disabled={saving}
          className="rounded border border-white/10 px-2.5 py-1 text-[12px] text-dim transition-colors hover:border-white/20 hover:text-ink disabled:opacity-40"
          title="从 jarvis.toml 重新读取（有人手改了文件时用）"
        >
          重读文件
        </button>
        <button
          type="button"
          onClick={submit}
          disabled={saving || dirtyCount === 0}
          className="rounded border border-amber/50 bg-amber/[0.08] px-3 py-1 text-[12px] text-amber transition-colors hover:bg-amber/[0.14] disabled:border-white/10 disabled:bg-transparent disabled:text-dim disabled:opacity-50"
        >
          {saving ? '保存中…' : '保存'}
        </button>
      </div>

      {/* 结果条 */}
      {result && (
        <div className="border-b border-white/[0.06] px-4 py-2">
          {result.applied?.length > 0 && (
            <div className="font-mono text-[11px] text-ok">
              已生效：{result.applied.join('、')}
            </div>
          )}
          {result.needs_restart?.length > 0 && (
            <div className="mt-0.5 font-mono text-[11px] text-amber">
              已写入文件，重启才生效：{result.needs_restart.join('、')}
            </div>
          )}
          {(result.failed?.length ?? 0) > 0 && (
            <div className="mt-0.5 font-mono text-[11px] text-err">
              失败：{result.failed!.map(([p, why]: [string, string]) => `${p}（${why}）`).join('、')}
            </div>
          )}
          {result.backup_path && (
            <div className="mt-0.5 font-mono text-[11px] text-dim">
              备份：{result.backup_path}
            </div>
          )}
          {result.note && <div className="mt-0.5 text-[11px] text-dim">{result.note}</div>}
        </div>
      )}

      {error && (
        <div className="border-b border-white/[0.06] px-4 py-2 font-mono text-[11px] text-err">
          {error}
        </div>
      )}

      {/* 主体 */}
      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-3">
        {loading ? (
          <div className="font-mono text-[11px] text-dim">读取配置…</div>
        ) : fields.length === 0 ? (
          <div className="font-mono text-[11px] text-dim">后端没有返回可改字段</div>
        ) : (
          <>
            {view?.config_path === null && (
              <div className="mb-3 rounded border border-amber/30 bg-amber/[0.04] px-3 py-2 text-[11px] text-amber">
                当前从内置默认配置启动（没有 jarvis.toml），保存会被后端拒绝。
              </div>
            )}

            {GROUPS.map((g) => {
              const rows = grouped.get(g.key)
              if (!rows || rows.length === 0) return null
              return (
                <section key={g.key} className="mb-4">
                  <div className="mb-1.5 flex items-baseline gap-2">
                    <span className="text-[12px] text-ink">{g.label}</span>
                    <span className="text-[11px] text-dim">{g.hint}</span>
                  </div>
                  <div className="rounded border border-white/[0.06] bg-panel">
                    {rows.map((f) => (
                      <FieldRow
                        key={f.path}
                        field={f}
                        display={renderValue(f, view ?? {})}
                        draft={drafts[f.path]}
                        onChange={onChange}
                      />
                    ))}
                  </div>
                </section>
              )
            })}

            {grouped.has('other') && (
              <section className="mb-4">
                <div className="mb-1.5 text-[12px] text-ink">其他</div>
                <div className="rounded border border-white/[0.06] bg-panel">
                  {grouped.get('other')!.map((f) => (
                    <FieldRow
                      key={f.path}
                      field={f}
                      display={renderValue(f, view ?? {})}
                      draft={drafts[f.path]}
                      onChange={onChange}
                    />
                  ))}
                </div>
              </section>
            )}
          </>
        )}
      </div>

      {/* 脚注 */}
      <div className="border-t border-white/[0.06] px-4 py-2 text-[11px] text-dim">
        保存会写回配置文件。写回会丢失 TOML 注释，后端已自动备份。
      </div>
    </div>
  )
}


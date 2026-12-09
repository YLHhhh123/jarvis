/** 格式化小工具。全部是纯函数，方便在组件里直接用。 */

export function pad2(n: number): string {
  return n < 10 ? `0${n}` : String(n)
}

/** `14:03:27.412` —— 日志用，带毫秒。 */
export function clock(ms: number): string {
  const d = new Date(ms)
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}.${String(
    d.getMilliseconds(),
  ).padStart(3, '0')}`
}

/** `2.4s` / `312ms` —— 耗时。 */
export function duration(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)}ms`
  return `${(ms / 1000).toFixed(1)}s`
}

/** `12-05 14:03` —— 会话列表用，不带年。 */
export function shortTime(ms: number): string {
  const d = new Date(ms)
  return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`
}

/** 相对时间：刚刚 / 3 分钟前 / 2 小时前。 */
export function ago(ms: number, now = Date.now()): string {
  const s = Math.max(0, Math.round((now - ms) / 1000))
  if (s < 5) return '刚刚'
  if (s < 60) return `${s} 秒前`
  const m = Math.round(s / 60)
  if (m < 60) return `${m} 分钟前`
  const h = Math.round(m / 60)
  if (h < 24) return `${h} 小时前`
  return `${Math.round(h / 24)} 天前`
}

/** 字节数。 */
export function bytes(n: number): string {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}

/** 生成一个够用的本地 id。 */
export function uid(prefix = 'id'): string {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
}

/**
 * 把任意值压成一行短文本（给 tooltip / 单行展示用）。
 *
 * # 为什么要处理 stringify 返回 undefined 的情况
 *
 * `JSON.stringify(undefined)` 返回的是 `undefined`（**不是**字符串），
 * 对函数、Symbol 也一样。直接取 `.length` 会抛 `TypeError` ——
 * 而这个函数的用途恰恰是「展示任意值」，其中最容易出现的就是
 * 可选字段没值（`undefined`）或后端少给了一个字段。
 *
 * 展示函数抛异常是最糟的失败方式：它会把整个渲染树带崩，
 * 而用户看到的是一片白屏，不是「这一项没值」。
 */
export function oneLine(v: unknown, max = 120): string {
  const s = typeof v === 'string' ? v : (JSON.stringify(v) ?? String(v))
  return s.length > max ? `${s.slice(0, max)}…` : s
}

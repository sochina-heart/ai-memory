import type { ActivityEvent, MemoryItem } from './types.ts'

export function today(): string {
  const now = new Date()
  const local = new Date(now.getTime() - now.getTimezoneOffset() * 60_000)
  return local.toISOString().slice(0, 10)
}

export function isDay(value: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false
  const [year, month, day] = value.split('-').map(Number)
  const parsed = new Date(Date.UTC(year, month - 1, day))
  return (
    parsed.getUTCFullYear() === year &&
    parsed.getUTCMonth() === month - 1 &&
    parsed.getUTCDate() === day
  )
}

/** 日期输入框按本地日历选，后端按 UTC 存储：转成包含当天的左闭右开区间。 */
export function dayStartUtc(day: string): string {
  return new Date(`${day}T00:00:00`).toISOString()
}

export function dayEndUtc(day: string): string {
  const date = new Date(`${day}T00:00:00`)
  date.setDate(date.getDate() + 1)
  return date.toISOString()
}

export function formatTime(value: string): string {
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return value
  return new Intl.DateTimeFormat('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hourCycle: 'h23',
  }).format(parsed)
}

function pad2(value: number): string {
  return String(value).padStart(2, '0')
}

function parseDate(value: string): Date | null {
  const raw = value.trim()
  if (!raw || /^\d{4}-\d{2}-\d{2}$/.test(raw)) return null
  // 兼容后端两种写法：`2026-12-22 00:07:43` 和 ISO 的 `2026-12-22T00:07:43+08:00`。
  const parsed = new Date(raw.includes('T') ? raw : raw.replace(' ', 'T'))
  return Number.isNaN(parsed.getTime()) ? null : parsed
}

/** 全站统一时间：`YYYY-MM-DD HH:mm`，有秒的输入也只展示到分钟。 */
export function formatDateTime(value: string | null | undefined): string {
  if (!value) return '—'
  const raw = value.trim()
  if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) return raw
  const parsed = parseDate(raw)
  if (!parsed) return raw.replace('T', ' ')
  return `${parsed.getFullYear()}-${pad2(parsed.getMonth() + 1)}-${pad2(parsed.getDate())} ${pad2(
    parsed.getHours(),
  )}:${pad2(parsed.getMinutes())}`
}

export function formatStamp(value: string | null | undefined): string {
  if (!value) return '—'
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value
  return formatDateTime(value)
}

export function formatElapsed(value: number | undefined): string {
  if (value === undefined || Number.isNaN(value)) return '—'
  if (value >= 1000) return `${(value / 1000).toFixed(2)} 秒`
  return `${value.toFixed(value < 10 ? 1 : 0)} 毫秒`
}

/** 耗时列只显示数字，单位统一写在表头。 */
export function formatMilliseconds(value: number | undefined): string {
  if (value === undefined || Number.isNaN(value)) return '—'
  return value.toFixed(value < 10 ? 1 : 0)
}

export function hourCounts(events: ActivityEvent[]): number[] {
  const counts = Array.from({ length: 24 }, () => 0)
  for (const event of events) {
    const parsed = new Date(event.at)
    if (Number.isNaN(parsed.getTime())) continue
    counts[parsed.getHours()] += 1
  }
  return counts
}

export function dayHours(hours: number[] | undefined): number[] {
  const source = hours ?? []
  return Array.from({ length: 24 }, (_, index) => {
    const value = source[index]
    return typeof value === 'number' && Number.isFinite(value) ? value : 0
  })
}

export function scopeText(value: { project?: string | null; scope?: string | null }): string {
  if (value.project) return value.project
  if (value.scope) return value.scope
  return '—'
}

export function scopeLabel(event: ActivityEvent): string {
  return scopeText(event)
}

export function redactionTitle(kinds: Record<string, number> | undefined): string | undefined {
  const entries = Object.entries(kinds ?? {})
  if (entries.length === 0) return undefined
  return entries.map(([kind, count]) => `${kind} ${count}`).join('、')
}

export function codePointLength(value: string): number {
  return Array.from(value).length
}

/** 按字符数缩略正文，超出部分用 ... 代替。 */
export function truncateText(value: string, max: number): string {
  const chars = Array.from(value)
  return chars.length > max ? `${chars.slice(0, max).join('')}...` : value
}

export function plainFileName(value: string): string | null {
  const name = value.trim()
  if (!name || name.length > 180) return null
  if (name === '.' || name === '..') return null
  if (name.includes('/') || name.includes('\\') || name.includes('..')) return null
  return name
}

export type MemoryTag = {
  key: string
  label: string
  tone: 'good' | 'bad' | 'cold' | 'private'
}

export function isMemoryActive(item: MemoryItem): boolean {
  return !(item.active === false || Boolean(item.invalid_at) || Boolean(item.superseded_by))
}

export function isMemoryCold(item: MemoryItem): boolean {
  return (item.storage_tier ?? '').toLowerCase() === 'cold'
}

export function isMemoryPrivate(item: MemoryItem): boolean {
  return (item.sensitivity ?? '').toLowerCase() === 'private'
}

export function memoryTags(item: MemoryItem): MemoryTag[] {
  const tags: MemoryTag[] = []
  const inactive = !isMemoryActive(item)
  tags.push(
    inactive
      ? { key: 'inactive', label: '失效', tone: 'bad' }
      : { key: 'active', label: '有效', tone: 'good' },
  )
  if (isMemoryCold(item)) {
    tags.push({ key: 'cold', label: '冷藏', tone: 'cold' })
  }
  if (isMemoryPrivate(item)) {
    tags.push({ key: 'private', label: '私密', tone: 'private' })
  }
  return tags
}

export function kindLabel(kind: string | null | undefined): string | null {
  if (!kind) return null
  if (kind === 'episode') return 'episode（经历）'
  if (kind === 'fact') return 'fact（抽出的事实）'
  return kind
}

const WRITE_ACTIONS: Record<string, string> = {
  same: '内容未变',
  cleared: '已清空',
  deleted: '已删除',
  created: '已写入',
  replaced: '已替换这一块',
  current: '本来就是当前版本',
}

export function summarizeWrite(payload: Record<string, unknown>): string {
  const parts: string[] = []
  const action = payload.action
  if (typeof action === 'string' && action) {
    parts.push(WRITE_ACTIONS[action] ?? action)
  }
  const text = (label: string, key: string) => {
    const value = payload[key]
    if (typeof value === 'string' && value) parts.push(`${label} ${value}`)
    if (typeof value === 'number' && Number.isFinite(value)) parts.push(`${label} ${value}`)
  }
  text('id', 'id')
  text('块', 'slot')
  text('类别', 'category')
  text('范围', 'scope')
  if (typeof payload.project === 'string' && payload.project) parts.push(`项目 ${payload.project}`)
  text('新增', 'added')
  text('去重', 'deduped')
  text('更新', 'updated')
  text('跳过', 'skipped')
  text('失败数', 'failed')
  text('导入', 'imported')
  text('条数', 'count')
  text('字节', 'bytes')
  text('文件', 'name')
  text('目标', 'target')
  text('图节点', 'graph_nodes')
  text('图关系', 'graph_relationships')
  text('引用', 'cite_count')
  text('否定', 'reject_count')
  text('反馈', 'verdict')
  if (payload.redacted === true) {
    const kinds = Array.isArray(payload.redactions)
      ? payload.redactions.filter((item): item is string => typeof item === 'string' && item.length > 0)
      : []
    parts.push(kinds.length > 0 ? `已脱敏 ${kinds.length} 处（${kinds.join('、')}）` : '已脱敏')
  }
  if (typeof payload.elapsed_ms === 'number') parts.push(formatElapsed(payload.elapsed_ms))
  return parts.filter((item) => item.length > 0).join(' · ') || '已完成'
}

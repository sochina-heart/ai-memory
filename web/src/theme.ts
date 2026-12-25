export type ThemeMeta = {
  id: string
  name: string
  colors: [string, string, string]
}

export const DEFAULT_THEME_ID = 'aurora'
const THEME_KEY = 'ai-memory.theme'
const SAFE_ID = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$/

/** 内置七套默认主题；themes/index.json 可覆盖名称与预览色并追加自定义主题。 */
export const DEFAULT_THEMES: ThemeMeta[] = [
  { id: 'aurora', name: '深空极光', colors: ['#0c1024', '#5b52e8', '#0ea5c6'] },
  { id: 'apple', name: '苹果清透', colors: ['#f5f5f7', '#0071e3', '#5ac8fa'] },
  { id: 'ocean', name: '海洋蓝调', colors: ['#071b2c', '#0369a1', '#0d9488'] },
  { id: 'emerald', name: '翡翠轻商务', colors: ['#f3f8f5', '#0d7d56', '#2a9d8f'] },
  { id: 'eyecare', name: '护眼豆沙绿', colors: ['#dcead6', '#3c7550', '#edf4e9'] },
  { id: 'github', name: 'GitHub 浅色', colors: ['#f6f8fa', '#0969da', '#1f2328'] },
  { id: 'neon', name: '暗夜霓虹', colors: ['#090c17', '#22d3ee', '#a78bfa'] },
]

export function readThemeId(): string {
  try {
    const value = localStorage.getItem(THEME_KEY)
    return value && SAFE_ID.test(value) ? value : DEFAULT_THEME_ID
  } catch {
    return DEFAULT_THEME_ID
  }
}

export function writeThemeId(value: string) {
  try {
    localStorage.setItem(THEME_KEY, value)
  } catch {
    // 隐私模式下只保留当前会话的状态。
  }
}

function normalizeColors(value: unknown): [string, string, string] {
  const list = Array.isArray(value)
    ? value.filter((item): item is string => typeof item === 'string').map((item) => item.trim()).filter(Boolean)
    : []
  return [list[0] || '#8a8f9c', list[1] || '#b6bcc8', list[2] || '#e2e6ee']
}

function normalizeCatalog(raw: unknown): ThemeMeta[] {
  const list =
    Array.isArray(raw)
      ? raw
      : raw && typeof raw === 'object' && Array.isArray((raw as { themes?: unknown }).themes)
        ? (raw as { themes: unknown[] }).themes
        : []
  const out: ThemeMeta[] = []
  const seen = new Set<string>()
  for (const item of list) {
    if (!item || typeof item !== 'object') continue
    const row = item as Record<string, unknown>
    const id = typeof row.id === 'string' ? row.id.trim() : ''
    if (!SAFE_ID.test(id) || seen.has(id)) continue
    const name = typeof row.name === 'string' && row.name.trim() ? row.name.trim().slice(0, 32) : id
    seen.add(id)
    out.push({ id, name, colors: normalizeColors(row.colors) })
  }
  return out
}

/** 读取 themes/index.json，与内置列表合并；没有清单时仍保留七套默认主题。 */
export async function loadThemeCatalog(): Promise<ThemeMeta[]> {
  const merged = new Map(DEFAULT_THEMES.map((item) => [item.id, item]))
  try {
    const res = await fetch('/themes/index.json', { cache: 'no-store' })
    if (res.ok) {
      for (const item of normalizeCatalog(await res.json())) merged.set(item.id, item)
    }
  } catch {
    // 清单不可用时沿用内置默认主题。
  }
  return [...merged.values()]
}

const loads = new Map<string, Promise<boolean>>()

/** 按需加载 /themes/<id>.css；同一主题只请求一次，失败时移除 link 便于重试。 */
export function ensureThemeCss(id: string): Promise<boolean> {
  const cached = loads.get(id)
  if (cached) return cached
  if (!SAFE_ID.test(id)) return Promise.resolve(false)
  const promise = new Promise<boolean>((resolve) => {
    const link = document.createElement('link')
    link.rel = 'stylesheet'
    link.href = `/themes/${encodeURIComponent(id)}.css`
    link.dataset.themeCss = id
    link.onload = () => resolve(true)
    link.onerror = () => {
      link.remove()
      loads.delete(id)
      resolve(false)
    }
    document.head.appendChild(link)
  })
  loads.set(id, promise)
  return promise
}

/** 首屏渲染前立即套用已保存主题并预加载对应 CSS，减少闪烁。 */
export function initTheme(): string {
  const id = readThemeId()
  document.documentElement.dataset.theme = id
  void ensureThemeCss(id)
  return id
}

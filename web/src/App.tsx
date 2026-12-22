import { useEffect, useRef, useState, type ReactNode } from 'react'
import { BrandMark } from './components/BrandMark.tsx'
import { LoginControl } from './components/LoginControl.tsx'
import { ActivityPage } from './pages/ActivityPage.tsx'
import { ServicesPage } from './pages/ServicesPage.tsx'
import { SystemSettingsPage } from './pages/SystemSettingsPage.tsx'
import { MaintenanceHubPage } from './pages/MaintenanceHubPage.tsx'
import { DiagnosticsPage } from './pages/DiagnosticsPage.tsx'
import { MemoryPage } from './pages/MemoryPage.tsx'
import { OverviewPage } from './pages/OverviewPage.tsx'
import { ReviewQueuePage } from './pages/ReviewQueuePage.tsx'
import { ParserPage } from './pages/ParserPage.tsx'
import { ExplorePage } from './pages/ExplorePage.tsx'
import { ROUTES, toHash, useRoute, RouteProvider, type RouteId } from './route.tsx'
import { SessionProvider, useSession } from './session.tsx'
import { DictionaryProvider } from './dictionaries.tsx'

type RouteEntry = (typeof ROUTES)[number]
type NavLayout = 'left' | 'top' | 'both'
type ThemeKey = 'aurora' | 'apple' | 'ocean' | 'emerald' | 'eyecare' | 'github' | 'neon'

const THEMES: { key: ThemeKey; label: string; colors: [string, string, string] }[] = [
  { key: 'aurora', label: '深空极光', colors: ['#0a0d1c', '#6a5cff', '#22d3ee'] },
  { key: 'apple', label: '苹果清透', colors: ['#f5f5f7', '#0071e3', '#1d1d1f'] },
  { key: 'ocean', label: '海洋蓝调', colors: ['#071a2b', '#0284c7', '#22d3ee'] },
  { key: 'emerald', label: '翡翠轻商务', colors: ['#f3faf6', '#0f9d6a', '#10b981'] },
  { key: 'eyecare', label: '护眼豆沙绿', colors: ['#dcebd6', '#3f7d4e', '#eef6ea'] },
  { key: 'github', label: 'GitHub 浅色', colors: ['#f6f8fa', '#0969da', '#1f2328'] },
  { key: 'neon', label: '暗夜霓虹', colors: ['#0b0e1a', '#22d3ee', '#a78bfa'] },
]

const NAV_LAYOUT_KEY = 'ai-memory.nav-layout'
const NAV_GROUPS_KEY = 'ai-memory.nav-groups'
const NAV_HIDDEN_KEY = 'ai-memory.nav-hidden'
const NAV_THEME_KEY = 'ai-memory.theme'

const NAV_GROUPS = Array.from(new Set(ROUTES.map((item) => item.group))).map((name) => ({
  name,
  entries: ROUTES.filter((item) => item.group === name) as RouteEntry[],
}))

/** 每个页面的标题和一句用途；智能诊断页由页面自己的标签栏开场，不再加页头。 */
const PAGE_META: Partial<Record<RouteId, string>> = {
  overview: '请求、服务依赖与备份状态的实时看板。',
  activity: '按天回看每一次工具调用，快速定位慢请求和失败。',
  memories: '浏览、筛选和维护记忆条目，核心槽与健康状态都在这里。',
  'review-queue': '处理待审条目、技能草稿和归档记录。',
  search: '调试检索链、查看图谱关系和记忆演化时间线。',
  maintenance: '备份、恢复、迁移与清理，所有高风险操作集中在这里。',
  'config-services': '模型、向量库、图库、缓存与队列的服务配置。',
  'config-parser': '扫描目录、解析文档并查看每次入库记录。',
  'config-system': '加密、字典、定时任务和应用级开关。',
}

const WIDE_ROUTES = new Set<RouteId>(['memories', 'search', 'config-parser'])

function useNarrow(): boolean {
  const [narrow, setNarrow] = useState(() => window.matchMedia('(max-width: 768px)').matches)
  useEffect(() => {
    const media = window.matchMedia('(max-width: 768px)')
    const onChange = () => setNarrow(media.matches)
    media.addEventListener('change', onChange)
    return () => media.removeEventListener('change', onChange)
  }, [])
  return narrow
}

function routeGroup(id: RouteId): string {
  return ROUTES.find((route) => route.id === id)?.group ?? NAV_GROUPS[0].name
}

function keywordsOf(item: RouteEntry): string {
  return 'keywords' in item ? item.keywords : ''
}

function filterRoutes(query: string): RouteEntry[] {
  const needle = query.trim().toLowerCase()
  if (!needle) return [...ROUTES]
  return ROUTES.filter(
    (item) =>
      item.label.toLowerCase().includes(needle) ||
      item.group.toLowerCase().includes(needle) ||
      keywordsOf(item).toLowerCase().includes(needle),
  )
}

function readLayout(): NavLayout {
  try {
    const value = localStorage.getItem(NAV_LAYOUT_KEY)
    return value === 'left' || value === 'top' || value === 'both' ? value : 'both'
  } catch {
    return 'both'
  }
}

function writeLayout(value: NavLayout) {
  try {
    localStorage.setItem(NAV_LAYOUT_KEY, value)
  } catch {
    // 隐私模式下只保留当前会话的状态。
  }
}

function readNavHidden(): boolean {
  try {
    return localStorage.getItem(NAV_HIDDEN_KEY) === '1'
  } catch {
    return false
  }
}

function writeNavHidden(value: boolean) {
  try {
    localStorage.setItem(NAV_HIDDEN_KEY, value ? '1' : '0')
  } catch {
    // 隐私模式下只保留当前会话的状态。
  }
}

function readTheme(): ThemeKey {
  try {
    const value = localStorage.getItem(NAV_THEME_KEY)
    return THEMES.some((item) => item.key === value) ? (value as ThemeKey) : 'aurora'
  } catch {
    return 'aurora'
  }
}

function writeTheme(value: ThemeKey) {
  try {
    localStorage.setItem(NAV_THEME_KEY, value)
  } catch {
    // 隐私模式下只保留当前会话的状态。
  }
}

function readOpenGroups(): Record<string, boolean> {
  try {
    const raw = localStorage.getItem(NAV_GROUPS_KEY)
    if (!raw) return {}
    const parsed: unknown = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
    const open: Record<string, boolean> = {}
    for (const [key, value] of Object.entries(parsed)) {
      if (typeof value === 'boolean') open[key] = value
    }
    return open
  } catch {
    return {}
  }
}

function writeOpenGroups(open: Record<string, boolean>) {
  try {
    localStorage.setItem(NAV_GROUPS_KEY, JSON.stringify(open))
  } catch {
    // 隐私模式写不进时，这一次会话里的展开状态仍然有效。
  }
}

function PageHero({
  group,
  title,
  tagline,
  wide,
}: {
  group: string
  title: string
  tagline: string
  wide?: boolean
}) {
  return (
    <section className={wide ? 'page-hero wide' : 'page-hero'}>
      <div className="page-hero-copy">
        <p className="page-hero-crumb">
          <span className="page-hero-dot" aria-hidden="true" />
          {group}
        </p>
        <h1>{title}</h1>
        <p className="page-hero-sub">{tagline}</p>
      </div>
      <span className="page-hero-mark" aria-hidden="true">
        <span />
      </span>
    </section>
  )
}

function Brand() {
  return (
    <p className="brand chrome-brand">
      <BrandMark />
      ai-memory
    </p>
  )
}

function ChevronLeft() {
  return (
    <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
      <path d="M9.5 4.5 6 8l3.5 3.5" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

function ChevronRight() {
  return (
    <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
      <path d="M6.5 4.5 10 8l-3.5 3.5" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

function LayoutSwitch({
  value,
  onChange,
}: {
  value: NavLayout
  onChange: (next: NavLayout) => void
}) {
  const options: { value: NavLayout; label: string; icon: ReactNode }[] = [
    {
      value: 'left',
      label: '左侧导航',
      icon: (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <rect x="2" y="3" width="12" height="10" rx="2" stroke="currentColor" strokeWidth="1.2" />
          <path d="M6.2 3v10" stroke="currentColor" strokeWidth="1.2" />
        </svg>
      ),
    },
    {
      value: 'top',
      label: '顶部导航',
      icon: (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <rect x="2" y="3" width="12" height="10" rx="2" stroke="currentColor" strokeWidth="1.2" />
          <path d="M2 6.4h12" stroke="currentColor" strokeWidth="1.2" />
        </svg>
      ),
    },
    {
      value: 'both',
      label: '左侧与顶部导航',
      icon: (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <rect x="2" y="3" width="12" height="10" rx="2" stroke="currentColor" strokeWidth="1.2" />
          <path d="M2 6.4h12M6.2 6.4V13" stroke="currentColor" strokeWidth="1.2" />
        </svg>
      ),
    },
  ]
  return (
    <div className="layout-switch" role="group" aria-label="导航布局">
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          title={option.label}
          aria-label={option.label}
          aria-pressed={value === option.value}
          onClick={() => onChange(option.value)}
        >
          {option.icon}
        </button>
      ))}
    </div>
  )
}

function SearchBox({
  value,
  onChange,
  compact,
}: {
  value: string
  onChange: (next: string) => void
  compact?: boolean
}) {
  return (
    <div className={compact ? 'nav-search nav-search-compact' : 'nav-search'}>
      <svg
        className="nav-search-icon"
        width="14"
        height="14"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
      >
        <circle cx="11" cy="11" r="8" />
        <path d="m21 21-4.35-4.35" />
      </svg>
      <input
        type="search"
        placeholder="搜索页面"
        aria-label="搜索页面"
        value={value}
        onChange={(event) => onChange(event.target.value)}
      />
      {value ? (
        <button type="button" className="nav-search-clear" aria-label="清除搜索" onClick={() => onChange('')}>
          ×
        </button>
      ) : null}
    </div>
  )
}

function NavLink({
  item,
  route,
  params,
  onNavigate,
}: {
  item: RouteEntry
  route: RouteId
  params: URLSearchParams
  onNavigate: () => void
}) {
  return (
    <a
      className="nav-sub"
      href={route === item.id ? toHash(item.id, params) : toHash(item.id, new URLSearchParams())}
      aria-current={route === item.id ? 'page' : undefined}
      onClick={onNavigate}
    >
      {item.label}
    </a>
  )
}

function GroupTabs({
  activeGroup,
  openGroup,
  menuEnabled,
  route,
  params,
  onHover,
  onPick,
  onNavigate,
}: {
  activeGroup: string
  openGroup: string | null
  menuEnabled: boolean
  route: RouteId
  params: URLSearchParams
  onHover: (group: string | null) => void
  onPick: (group: string) => void
  onNavigate: () => void
}) {
  return (
    <div className="group-tabs" role="tablist" aria-label="导航分组">
      {NAV_GROUPS.map((group) => {
        const open = openGroup === group.name
        return (
          <div
            className={`group-tab${open ? ' open' : ''}`}
            key={group.name}
            onMouseLeave={() => onHover(null)}
          >
            <button
              type="button"
              role="tab"
              aria-selected={activeGroup === group.name}
              aria-expanded={open}
              onMouseEnter={() => onHover(group.name)}
              onFocus={() => onHover(group.name)}
              onClick={() => onPick(group.name)}
            >
              {group.name}
              {menuEnabled ? (
                <svg
                  className="group-tab-chevron"
                  width="10"
                  height="10"
                  viewBox="0 0 12 12"
                  fill="none"
                  aria-hidden="true"
                >
                  <path
                    d="M2.75 4.5 6 7.75l3.25-3.25"
                    stroke="currentColor"
                    strokeWidth="1.6"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
              ) : null}
            </button>
            {open ? (
              <div className="group-menu-wrap">
                <div className="group-menu" role="menu">
                  {group.entries.map((item) => (
                    <a
                      key={item.id}
                      className="group-menu-link"
                      href={
                        route === item.id
                          ? toHash(item.id, params)
                          : toHash(item.id, new URLSearchParams())
                      }
                      aria-current={route === item.id ? 'page' : undefined}
                      onClick={onNavigate}
                    >
                      {item.label}
                    </a>
                  ))}
                </div>
              </div>
            ) : null}
          </div>
        )
      })}
    </div>
  )
}

function SideLinks({
  layout,
  route,
  params,
  query,
  openGroups,
  onToggleGroup,
  onNavigate,
}: {
  layout: NavLayout
  route: RouteId
  params: URLSearchParams
  query: string
  openGroups: Record<string, boolean>
  onToggleGroup: (name: string) => void
  onNavigate: () => void
}) {
  if (query.trim()) {
    const items = filterRoutes(query)
    if (items.length === 0) return <p className="nav-empty">没有匹配的页面</p>
    return (
      <>
        {NAV_GROUPS.map((group) => {
          const entries = group.entries.filter((item) => items.includes(item))
          if (entries.length === 0) return null
          return (
            <div className="nav-section" key={group.name}>
              <p className="nav-group-static">{group.name}</p>
              <div className="nav-group-items open">
                <div className="nav-group-items-inner">
                  {entries.map((item) => (
                    <NavLink key={item.id} item={item} route={route} params={params} onNavigate={onNavigate} />
                  ))}
                </div>
              </div>
            </div>
          )
        })}
      </>
    )
  }

  if (layout === 'both') {
    const group = NAV_GROUPS.find((item) => item.name === routeGroup(route)) ?? NAV_GROUPS[0]
    return (
      <div className="nav-section nav-section-current">
        <div className="nav-group-items open">
          <div className="nav-group-items-inner">
            {group.entries.map((item) => (
              <NavLink key={item.id} item={item} route={route} params={params} onNavigate={onNavigate} />
            ))}
          </div>
        </div>
      </div>
    )
  }

  return (
    <>
      {NAV_GROUPS.map((group) => {
        const open = openGroups[group.name] !== false
        return (
          <div className="nav-section" key={group.name}>
            <button
              type="button"
              className={`nav-group${open ? ' open' : ''}${routeGroup(route) === group.name ? ' active' : ''}`}
              aria-expanded={open}
              onClick={() => onToggleGroup(group.name)}
            >
              <span>{group.name}</span>
              <span className="nav-group-chevron" aria-hidden="true">
                <svg width="12" height="12" viewBox="0 0 12 12" fill="none">
                  <path
                    d="M2.75 4.5 6 7.75l3.25-3.25"
                    stroke="currentColor"
                    strokeWidth="1.6"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
              </span>
            </button>
            <div className={`nav-group-items${open ? ' open' : ''}`} inert={!open || undefined}>
              <div className="nav-group-items-inner">
                {group.entries.map((item) => (
                  <NavLink key={item.id} item={item} route={route} params={params} onNavigate={onNavigate} />
                ))}
              </div>
            </div>
          </div>
        )
      })}
    </>
  )
}

function SearchMenu({
  query,
  route,
  params,
  onNavigate,
}: {
  query: string
  route: RouteId
  params: URLSearchParams
  onNavigate: () => void
}) {
  const items = filterRoutes(query)
  return (
    <div className="top-search-menu" role="menu">
      <span className="top-menu-label">搜索结果</span>
      {items.length === 0 ? (
        <span className="top-menu-empty">没有匹配的页面</span>
      ) : (
        items.map((item) => (
          <a
            key={item.id}
            className="top-menu-link"
            href={route === item.id ? toHash(item.id, params) : toHash(item.id, new URLSearchParams())}
            aria-current={route === item.id ? 'page' : undefined}
            onClick={onNavigate}
          >
            {item.label}
          </a>
        ))
      )}
    </div>
  )
}

function ThemePicker({
  value,
  onChange,
  placement = 'up',
}: {
  value: ThemeKey
  onChange: (next: ThemeKey) => void
  placement?: 'up' | 'down'
}) {
  const [open, setOpen] = useState(false)
  const wrapRef = useRef<HTMLDivElement>(null)
  const current = THEMES.find((item) => item.key === value) ?? THEMES[0]

  useEffect(() => {
    if (!open) return
    function onDown(event: MouseEvent) {
      if (wrapRef.current && !wrapRef.current.contains(event.target as Node)) setOpen(false)
    }
    function onKey(event: KeyboardEvent) {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  return (
    <div className="theme-picker" ref={wrapRef}>
      <button
        type="button"
        className="theme-trigger"
        aria-haspopup="menu"
        aria-expanded={open}
        title="切换主题"
        onClick={() => setOpen((value) => !value)}
      >
        <span className="theme-dots" aria-hidden="true">
          {current.colors.map((color) => (
            <i key={color} style={{ background: color }} />
          ))}
        </span>
        <span className="theme-label">{current.label}</span>
      </button>
      {open ? (
        <div className={`theme-menu theme-menu--${placement}`} role="menu" aria-label="主题">
          {THEMES.map((theme) => (
            <button
              key={theme.key}
              type="button"
              role="menuitemradio"
              aria-checked={theme.key === value}
              className="theme-option"
              onClick={() => {
                onChange(theme.key)
                setOpen(false)
              }}
            >
              <span className="theme-dots" aria-hidden="true">
                {theme.colors.map((color) => (
                  <i key={color} style={{ background: color }} />
                ))}
              </span>
              {theme.label}
            </button>
          ))}
        </div>
      ) : null}
    </div>
  )
}

function Shell() {
  const { route, params } = useRoute()
  const { token } = useSession()
  const narrow = useNarrow()
  const [layout, setLayout] = useState<NavLayout>(readLayout)
  const [theme, setTheme] = useState<ThemeKey>(readTheme)
  const [sideHidden, setSideHidden] = useState(readNavHidden)
  const [open, setOpen] = useState(false)
  const [openGroups, setOpenGroups] = useState(readOpenGroups)
  const [navSearch, setNavSearch] = useState('')
  const [hoverGroup, setHoverGroup] = useState<string | null>(null)
  const [pinnedGroup, setPinnedGroup] = useState<string | null>(null)
  const [openRoute, setOpenRoute] = useState(route)
  if (openRoute !== route) {
    setOpenRoute(route)
    setOpen(false)
    setNavSearch('')
    setHoverGroup(null)
    setPinnedGroup(null)
  }

  useEffect(() => {
    const label = ROUTES.find((item) => item.id === route)?.label ?? 'ai-memory'
    document.title = `${label} · ai-memory`
  }, [route])

  useEffect(() => {
    document.documentElement.dataset.theme = theme
  }, [theme])

  function changeTheme(next: ThemeKey) {
    setTheme(next)
    writeTheme(next)
  }

  const current = ROUTES.find((item) => item.id === route)
  const activeGroup = routeGroup(route)
  const mobile = narrow
  const hidden = !mobile && layout !== 'top' && sideHidden
  const showSide = mobile || (layout !== 'top' && !hidden)
  const showTop = !mobile && layout !== 'left'
  const searching = navSearch.trim() !== ''
  const openGroup =
    layout === 'top' && !mobile && !searching ? hoverGroup ?? pinnedGroup : null

  function changeLayout(next: NavLayout) {
    setLayout(next)
    writeLayout(next)
    setHoverGroup(null)
    setPinnedGroup(null)
  }

  function changeSideHidden(value: boolean) {
    setSideHidden(value)
    writeNavHidden(value)
  }

  function pickGroup(name: string) {
    setNavSearch('')
    if (layout === 'top') {
      setHoverGroup(null)
      setPinnedGroup((current) => (current === name ? null : name))
      return
    }
    if (name === activeGroup) return
    const group = NAV_GROUPS.find((item) => item.name === name)
    const first = group?.entries[0]
    if (first) window.location.hash = toHash(first.id, new URLSearchParams())
  }

  function closeTopMenu() {
    setHoverGroup(null)
    setPinnedGroup(null)
    setNavSearch('')
  }

  function toggleGroup(name: string) {
    setOpenGroups((currentOpen) => {
      const next = { ...currentOpen, [name]: currentOpen[name] === false }
      writeOpenGroups(next)
      return next
    })
  }

  useEffect(() => {
    if (layout !== 'top' || mobile) return
    if (!hoverGroup && !pinnedGroup && !navSearch.trim()) return

    function onDown(event: MouseEvent) {
      const target = event.target
      if (target instanceof Element && target.closest('.chrome-top')) return
      setHoverGroup(null)
      setPinnedGroup(null)
      setNavSearch('')
    }

    function onKey(event: KeyboardEvent) {
      if (event.key !== 'Escape') return
      setHoverGroup(null)
      setPinnedGroup(null)
      setNavSearch('')
    }

    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [layout, mobile, hoverGroup, pinnedGroup, navSearch])

  return (
    <div className={`app layout-${layout}${hidden ? ' side-hidden' : ''}`}>
      {showTop ? (
        <header className="chrome-top" onMouseLeave={() => setHoverGroup(null)}>
          <div className="chrome-top-main">
            <Brand />
            {hidden && layout === 'both' ? (
              <button
                type="button"
                className="side-reveal-inline"
                onClick={() => changeSideHidden(false)}
              >
                <ChevronRight />
                导航
              </button>
            ) : null}
            <GroupTabs
              activeGroup={activeGroup}
              openGroup={openGroup}
              menuEnabled={layout === 'top'}
              route={route}
              params={params}
              onHover={setHoverGroup}
              onPick={pickGroup}
              onNavigate={closeTopMenu}
            />
            <div className="chrome-actions">
              {layout === 'top' ? (
                <>
                  <div className="top-search-wrap">
                    <SearchBox value={navSearch} onChange={setNavSearch} compact />
                    {searching ? (
                      <SearchMenu
                        query={navSearch}
                        route={route}
                        params={params}
                        onNavigate={closeTopMenu}
                      />
                    ) : null}
                  </div>
                  <LoginControl />
                  <LayoutSwitch value={layout} onChange={changeLayout} />
                  <ThemePicker value={theme} onChange={changeTheme} placement="down" />
                </>
              ) : null}
            </div>
          </div>
        </header>
      ) : null}

      {mobile ? (
        <header className="mobile-top">
          <button
            type="button"
            className="mobile-menu"
            aria-expanded={open}
            onClick={() => setOpen((value) => !value)}
          >
            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
            </svg>
            菜单
          </button>
          <Brand />
        </header>
      ) : null}

      {mobile && open ? (
        <button type="button" className="nav-backdrop" aria-label="关闭菜单" onClick={() => setOpen(false)} />
      ) : null}

      {showSide ? (
        <nav
          className={`chrome-side${mobile && open ? ' open' : ''}`}
          inert={mobile && !open ? true : undefined}
          aria-label="主导航"
        >
          {layout === 'left' || mobile ? (
            <div className="nav-head">
              <Brand />
              {mobile ? (
                <button type="button" className="nav-close" onClick={() => setOpen(false)}>
                  关闭
                </button>
              ) : (
                <button
                  type="button"
                  className="side-hide"
                  title="隐藏导航"
                  aria-label="隐藏导航"
                  onClick={() => changeSideHidden(true)}
                >
                  <ChevronLeft />
                </button>
              )}
            </div>
          ) : (
            <div className="nav-context-row">
              <p className="nav-context">{activeGroup}</p>
              <button
                type="button"
                className="side-hide"
                title="隐藏导航"
                aria-label="隐藏导航"
                onClick={() => changeSideHidden(true)}
              >
                <ChevronLeft />
              </button>
            </div>
          )}
          <SearchBox value={navSearch} onChange={setNavSearch} />
          <div className="nav-scroll">
            <SideLinks
              layout={mobile ? 'left' : layout}
              route={route}
              params={params}
              query={navSearch}
              openGroups={openGroups}
              onToggleGroup={toggleGroup}
              onNavigate={() => {
                setOpen(false)
                setNavSearch('')
              }}
            />
          </div>
          <div className="nav-foot">
            <LoginControl />
            <p>{token ? '令牌只在这次浏览器会话里。' : '还没有填写令牌。'}</p>
            <LayoutSwitch value={layout} onChange={changeLayout} />
            <ThemePicker value={theme} onChange={changeTheme} placement="up" />
          </div>
        </nav>
      ) : null}

      <main className={PAGE_META[route] ? 'main has-hero' : 'main'}>
        {hidden && layout === 'left' ? (
          <button
            type="button"
            className="side-reveal"
            onClick={() => changeSideHidden(false)}
            title="显示导航"
            aria-label="显示导航"
          >
            <ChevronRight />
            显示导航
          </button>
        ) : null}
        {PAGE_META[route] ? (
          <PageHero
            group={activeGroup}
            title={current?.label ?? 'ai-memory'}
            tagline={PAGE_META[route] ?? ''}
            wide={WIDE_ROUTES.has(route)}
          />
        ) : (
          <h1 className="sr-only">{current?.label ?? 'ai-memory'}</h1>
        )}
        {route === 'overview' ? <OverviewPage /> : null}
        {route === 'activity' ? <ActivityPage /> : null}
        {route === 'memories' ? <MemoryPage /> : null}
        {route === 'review-queue' ? <ReviewQueuePage /> : null}
        {route === 'search' ? <ExplorePage /> : null}
        {route === 'diagnostics' ? <DiagnosticsPage /> : null}
        {route === 'maintenance' ? <MaintenanceHubPage /> : null}
        {route === 'config-services' ? <ServicesPage /> : null}
        {route === 'config-parser' ? <ParserPage /> : null}
        {route === 'config-system' ? <SystemSettingsPage /> : null}
      </main>
    </div>
  )
}

export default function App() {
  return (
    <SessionProvider>
      <DictionaryProvider>
        <RouteProvider>
          <Shell />
        </RouteProvider>
      </DictionaryProvider>
    </SessionProvider>
  )
}

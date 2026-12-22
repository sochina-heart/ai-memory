import { useEffect, useState } from 'react'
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

function routeGroup(id: RouteId): string | undefined {
  const item = ROUTES.find((route) => route.id === id)
  return item && 'group' in item ? item.group : undefined
}

const NAV_GROUPS_KEY = 'ai-memory.nav-groups'
const NAV_HIDDEN_KEY = 'ai-memory.nav-hidden'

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

function NavItems({
  route,
  params,
  openGroups,
  search,
  onToggleGroup,
  onNavigate,
}: {
  route: RouteId
  params: URLSearchParams
  openGroups: Record<string, boolean>
  search: string
  onToggleGroup: (name: string) => void
  onNavigate: () => void
}) {
  const query = search.trim().toLowerCase()
  const items = ROUTES.filter((item) => {
    if (!query) return true
    const group = routeGroup(item.id) ?? ''
    const keywords = 'keywords' in item ? item.keywords : ''
    return (
      item.label.toLowerCase().includes(query) ||
      group.toLowerCase().includes(query) ||
      keywords.toLowerCase().includes(query)
    )
  })

  if (items.length === 0) {
    return <p className="nav-empty">没有匹配的页面</p>
  }

  const sections: { group: string; open: boolean; entries: (typeof ROUTES)[number][] }[] = []
  for (const item of items) {
    const group = routeGroup(item.id)
    if (!group) continue
    let section = sections[sections.length - 1]
    if (!section || section.group !== group) {
      section = { group, open: query ? true : openGroups[group] !== false, entries: [] }
      sections.push(section)
    }
    section.entries.push(item)
  }

  return (
    <>
      {sections.map((section) => {
        const currentLabel =
          routeGroup(route) === section.group
            ? ROUTES.find((entry) => entry.id === route)?.label
            : undefined
        return (
          <div className="nav-section" key={section.group}>
            <button
              type="button"
              className={`nav-group${section.open ? ' open' : ''}${currentLabel ? ' active' : ''}`}
              aria-expanded={section.open}
              onClick={() => onToggleGroup(section.group)}
            >
              <span>{section.group}</span>
              {currentLabel && !section.open ? (
                <span key={currentLabel} className="nav-group-current">
                  {currentLabel}
                </span>
              ) : null}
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
            <div
              className={`nav-group-items${section.open ? ' open' : ''}`}
              inert={!section.open || undefined}
            >
              <div className="nav-group-items-inner">
                {section.entries.map((item) => (
                  <a
                    key={item.id}
                    className="nav-sub"
                    href={route === item.id ? toHash(item.id, params) : toHash(item.id, new URLSearchParams())}
                    aria-current={route === item.id ? 'page' : undefined}
                    onClick={onNavigate}
                  >
                    {item.label}
                  </a>
                ))}
              </div>
            </div>
          </div>
        )
      })}
    </>
  )
}

function Shell() {
  const { route, params } = useRoute()
  const { token } = useSession()
  const narrow = useNarrow()
  const [open, setOpen] = useState(false)
  const [openGroups, setOpenGroups] = useState(readOpenGroups)
  const [navHidden, setNavHidden] = useState(readNavHidden)
  const [navSearch, setNavSearch] = useState('')
  const [openRoute, setOpenRoute] = useState(route)
  if (openRoute !== route) {
    setOpenRoute(route)
    setOpen(false)
  }

  useEffect(() => {
    const label = ROUTES.find((item) => item.id === route)?.label ?? 'ai-memory'
    document.title = `${label} · ai-memory`
  }, [route])

  const collapsed = navHidden && !narrow
  const current = ROUTES.find((item) => item.id === route)

  function setHidden(value: boolean) {
    setNavHidden(value)
    writeNavHidden(value)
  }

  return (
    <div className={collapsed ? 'app nav-hidden' : 'app'}>
      {narrow && open ? (
        <button type="button" className="nav-backdrop" aria-label="关闭菜单" onClick={() => setOpen(false)} />
      ) : null}
      <nav className={open ? 'nav open' : 'nav'} inert={narrow && !open ? true : undefined}>
        <div className="nav-head">
          <p className="brand">
            <BrandMark />
            ai-memory
          </p>
          <button
            type="button"
            className="nav-hide"
            title="隐藏菜单"
            aria-label="隐藏菜单"
            onClick={() => setHidden(true)}
          >
            <svg width="14" height="14" viewBox="0 0 12 12" fill="none" aria-hidden="true">
              <path
                d="M7.25 2.75 4 6l3.25 3.25"
                stroke="currentColor"
                strokeWidth="1.6"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
          </button>
          <button type="button" className="ghost nav-close" onClick={() => setOpen(false)}>
            关闭
          </button>
        </div>
        <div className="nav-search">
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
            value={navSearch}
            onChange={(event) => setNavSearch(event.target.value)}
          />
          {navSearch ? (
            <button
              type="button"
              className="nav-search-clear"
              aria-label="清除搜索"
              onClick={() => setNavSearch('')}
            >
              ×
            </button>
          ) : null}
        </div>
        <NavItems
          route={route}
          params={params}
          openGroups={openGroups}
          search={navSearch}
          onToggleGroup={(name) => {
            setOpenGroups((current) => {
              const next = { ...current, [name]: current[name] === false }
              writeOpenGroups(next)
              return next
            })
          }}
          onNavigate={() => setOpen(false)}
        />
        <div className="nav-foot">
          <LoginControl />
          <p>{token ? '令牌只在这次浏览器会话里。' : '还没有填写令牌。'}</p>
        </div>
      </nav>
      <main className="main">
        {narrow || collapsed ? (
          <div className="topbar">
            {collapsed ? (
              <button
                type="button"
                className="nav-reveal"
                title="显示菜单"
                aria-label="显示菜单"
                onClick={() => setHidden(false)}
              >
                <svg width="14" height="14" viewBox="0 0 12 12" fill="none" aria-hidden="true">
                  <path
                    d="M4.75 2.75 8 6l-3.25 3.25"
                    stroke="currentColor"
                    strokeWidth="1.6"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
                显示菜单
              </button>
            ) : null}
            <button
              type="button"
              className="ghost menu-toggle"
              aria-expanded={open}
              onClick={() => setOpen((value) => !value)}
            >
              菜单
            </button>
          </div>
        ) : null}
        <h1 className="sr-only">{current?.label ?? 'ai-memory'}</h1>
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
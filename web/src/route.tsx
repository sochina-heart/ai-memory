import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from 'react'

export const ROUTES = [
  // 运行监控
  {
    id: 'overview',
    path: '/overview',
    label: '全局概览',
    group: '运行监控',
  },
  {
    id: 'activity',
    path: '/activity',
    label: '请求记录',
    group: '运行监控',
  },
  {
    id: 'nodes',
    path: '/nodes',
    label: '节点管理',
    group: '运行监控',
    keywords: '客户端 机器 节点 CLI 版本 在线 过期 落后 client node',
  },
  // 记忆与检索
  {
    id: 'memories',
    path: '/memories',
    label: '记忆管理',
    group: '记忆与检索',
    keywords: '记忆 列表 核心 core 健康 health 暂存 过期 孤儿',
  },
  {
    id: 'review-queue',
    path: '/review-queue',
    label: '审核',
    group: '记忆与检索',
    keywords: '队列 待审 归档 草稿 技能 distill 审核 合并 去重',
  },
  {
    id: 'search',
    path: '/search',
    label: '检索与图谱',
    group: '记忆与检索',
    keywords: '检索 搜索 图谱 graph 知识 关系 semantic keyword hybrid 试调 explain 时间线 演化',
  },
  {
    id: 'diagnostics',
    path: '/diagnostics',
    label: '智能诊断',
    group: '记忆与检索',
    keywords: '诊断 答案 eval 评测 缺口 gap 聚类 冲突 conflict 过时 supersede 失效 注入 injection 重排 rerank onnx 改写 rewrite 简报 compress',
  },
  // 历史与维护
  {
    id: 'maintenance',
    path: '/maintenance',
    label: '数据维护',
    group: '历史与维护',
    keywords: '维护 备份 恢复 导出 导入 迁移 删除 项目 migrate delete 保留 TTL 清理',
  },
  // 服务配置
  {
    id: 'config-services',
    path: '/config/services',
    label: '模型与存储',
    group: '服务配置',
    keywords: '模型 LLM embedding rerank 向量 qdrant graphiti 图库 对象存储 缓存 redis garnet 队列 nats',
  },
  {
    id: 'config-parser',
    path: '/config/parser',
    label: '文档解析',
    group: '服务配置',
    keywords: '解析 parser 扫描 ingest 记录 文档',
  },
  {
    id: 'config-system',
    path: '/config/system',
    label: '系统设置',
    group: '服务配置',
    keywords: '加密 字典 定时 任务 应用配置 测评 召回 eval crypto dict schedule config 令牌 分权限',
  },
] as const

export type RouteId = (typeof ROUTES)[number]['id']

export type LocationState = {
  route: RouteId
  params: URLSearchParams
}

const SECRET_KEYS = ['token', 'access_token', 'authorization']

/** 合并页面之前的老地址：直接落到新页面和对应标签。 */
const LEGACY_ROUTES: Record<string, { route: RouteId; tab?: string }> = {
  '/health': { route: 'overview' },
  '/core': { route: 'memories', tab: 'core' },
  '/memory-health': { route: 'memories', tab: 'health' },
  '/graph': { route: 'search', tab: 'graph' },
  '/skill-drafts': { route: 'review-queue', tab: 'drafts' },
  '/doc-ingests': { route: 'config-parser', tab: 'runs' },
  '/maintenance/projects': { route: 'maintenance', tab: 'project' },
  '/migrate': { route: 'maintenance', tab: 'project' },
  '/delete-scope': { route: 'maintenance', tab: 'project' },
  '/config': { route: 'config-system', tab: 'app' },
  '/config/models': { route: 'config-services', tab: 'models' },
  '/config/qdrant': { route: 'config-services', tab: 'qdrant' },
  '/config/graphiti': { route: 'config-services', tab: 'graphiti' },
  '/config/neo4j': { route: 'config-services', tab: 'graphiti' },
  '/config/storage': { route: 'config-services', tab: 'storage' },
  '/config/cache': { route: 'config-services', tab: 'cache' },
  '/config/queue': { route: 'config-services', tab: 'queue' },
  '/config/crypto': { route: 'config-system', tab: 'crypto' },
  '/config/dicts': { route: 'config-system', tab: 'dicts' },
  '/config/schedules': { route: 'config-system', tab: 'schedules' },
}

function legacyOf(path: string) {
  return LEGACY_ROUTES[path]
}

export function parseLocation(): LocationState {
  const raw = location.hash.startsWith('#') ? location.hash.slice(1) : ''
  const [pathPart, queryPart = ''] = raw.split('?')
  const path = pathPart ? (pathPart.startsWith('/') ? pathPart : `/${pathPart}`) : '/overview'
  const legacy = legacyOf(path)
  if (legacy) {
    const params = new URLSearchParams(queryPart)
    if (legacy.tab && !params.has('tab')) params.set('tab', legacy.tab)
    return { route: legacy.route, params }
  }
  const match = ROUTES.find((item) => item.path === path)
  return {
    route: match?.id ?? 'overview',
    params: new URLSearchParams(queryPart),
  }
}

function stripSecrets(params: URLSearchParams): boolean {
  let changed = false
  for (const key of SECRET_KEYS) {
    if (params.has(key)) {
      params.delete(key)
      changed = true
    }
  }
  return changed
}

export function toHash(route: RouteId, params: URLSearchParams): string {
  const path = ROUTES.find((item) => item.id === route)?.path ?? '/overview'
  const query = params.toString()
  return query ? `#${path}?${query}` : `#${path}`
}

function samePlace(route: RouteId, params: URLSearchParams): boolean {
  const current = parseLocation()
  if (current.route !== route) return false
  const left = [...current.params.entries()].sort(([a], [b]) => a.localeCompare(b))
  const right = [...params.entries()].sort(([a], [b]) => a.localeCompare(b))
  return (
    left.length === right.length &&
    left.every((pair, index) => pair[0] === right[index]?.[0] && pair[1] === right[index]?.[1])
  )
}

export function readFlag(params: URLSearchParams, key: string, fallback: boolean): boolean {
  const value = params.get(key)
  if (value === '1' || value === 'true') return true
  if (value === '0' || value === 'false') return false
  return fallback
}

export function readEnum<T extends string>(
  params: URLSearchParams,
  key: string,
  allowed: readonly T[],
  fallback: T,
): T {
  const value = params.get(key)
  return value !== null && allowed.includes(value as T) ? (value as T) : fallback
}

export function writeLocation(route: RouteId, params: URLSearchParams, mode: 'push' | 'replace') {
  stripSecrets(params)
  if (samePlace(route, params) && location.hash) return
  const next = toHash(route, params)
  if (mode === 'push') {
    location.hash = next
    return
  }
  history.replaceState(null, '', next)
  window.dispatchEvent(new HashChangeEvent('hashchange'))
}

type RouteContextValue = LocationState & {
  setQuery: (patch: Record<string, string | null>, mode?: 'push' | 'replace') => void
}

const RouteContext = createContext<RouteContextValue | null>(null)

function readState(): LocationState {
  const parsed = parseLocation()
  const raw = location.hash.startsWith('#') ? location.hash.slice(1) : ''
  const path = raw.split('?')[0]
  if (stripSecrets(parsed.params) || !location.hash || legacyOf(path)) {
    history.replaceState(null, '', toHash(parsed.route, parsed.params))
  }
  return parsed
}

export function RouteProvider({ children }: { children: ReactNode }) {
  const [loc, setLoc] = useState(readState)

  useEffect(() => {
    const sync = () => setLoc(readState())
    window.addEventListener('hashchange', sync)
    return () => window.removeEventListener('hashchange', sync)
  }, [])

  const setQuery = useCallback((patch: Record<string, string | null>, mode: 'push' | 'replace' = 'replace') => {
    const current = parseLocation()
    const next = new URLSearchParams(current.params)
    for (const [key, value] of Object.entries(patch)) {
      if (value === null || value === '') next.delete(key)
      else next.set(key, value)
    }
    writeLocation(current.route, next, mode)
  }, [])

  return (
    <RouteContext.Provider value={{ route: loc.route, params: loc.params, setQuery }}>
      {children}
    </RouteContext.Provider>
  )
}

export function useRoute(): RouteContextValue {
  const value = useContext(RouteContext)
  if (!value) throw new Error('useRoute 需要 RouteProvider')
  return value
}
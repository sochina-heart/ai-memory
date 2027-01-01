import { BODY_MAX } from './constants.ts'
import type {
  BackupDetailView,
  BackupHistory,
  DocIngestDetailView,
  DocIngestHistory,
  DedupeList,
  RetentionPass,
  RetentionRule,
  RetentionSettings,
  ReviewArchiveList,
  ReviewBatchDecision,
  ReviewDecision,
  ReviewForget,
  ReviewList,
  ReviewRestore,
  CoreView,
  ClientNodesView,
  DayReport,
  DictionaryItemView,
  DictionaryView,
  MemoryDetail,
  MemoryList,
  SkillDraftDetail,
  SkillDraftList,
  ProjectsView,
  SearchResponse,
  EntityAdmin,
  Summary,
  TimelineResponse,
} from './types.ts'

const TOKEN_KEY = 'ai-memory-activity-token'

export class ApiError extends Error {
  readonly status: number
  readonly payload: Record<string, unknown> | null
  readonly timedOut: boolean

  constructor(
    message: string,
    status: number,
    payload: Record<string, unknown> | null = null,
    timedOut = false,
  ) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.payload = payload
    this.timedOut = timedOut
  }
}

export function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError'
}

export function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message
  return '读取失败。'
}

export function readToken(): string {
  return sessionStorage.getItem(TOKEN_KEY) ?? ''
}

export function writeToken(value: string) {
  sessionStorage.setItem(TOKEN_KEY, value)
}

export type ActivityQuery = {
  page?: number
  pageSize?: number
  tool?: string
  outcome?: 'all' | 'ok' | 'failed'
}

export type ConnectionInfo = {
  mode: 'direct' | 'proxy'
  base: string
  proxy: string
}

export function connectionInfo(): ConnectionInfo {
  const base = typeof import.meta.env.VITE_API_BASE === 'string' ? import.meta.env.VITE_API_BASE.trim() : ''
  const proxyValue =
    typeof import.meta.env.VITE_API_PROXY === 'string' ? import.meta.env.VITE_API_PROXY.trim() : ''
  const proxy = proxyValue || 'http://127.0.0.1:8765'
  if (base) return { mode: 'direct', base, proxy }
  return { mode: 'proxy', base: '', proxy }
}

function apiUrl(path: string): string {
  const base = connectionInfo().base.replace(/\/$/, '')
  return `${base}${path}`
}

export function activityUrl(day: string, query: ActivityQuery = {}): string {
  const params = new URLSearchParams({ day })
  if (query.page) params.set('page', String(query.page))
  if (query.pageSize) params.set('page_size', String(query.pageSize))
  if (query.tool && query.tool !== 'all') params.set('tool', query.tool)
  if (query.outcome && query.outcome !== 'all') params.set('outcome', query.outcome)
  return apiUrl(`/activity/api?${params}`)
}

export type WriteTool =
  | 'memory_add'
  | 'memory_update'
  | 'memory_delete'
  | 'memory_feedback'
  | 'memory_core_set'
  | 'memory_core_restore'
  | 'memory_backup'
  | 'memory_backup_graphiti'
  | 'memory_backup_qdrant'
  | 'memory_backup_state'
  | 'memory_backup_restore'
  | 'memory_backup_restore_all'
  | 'memory_restore'
  | 'memory_export'
  | 'memory_import'
  | 'memory_migrate_project'
  | 'memory_delete_scope'
  | 'memory_skill_drafts'

type SendOptions = {
  token: string
  signal?: AbortSignal
  method?: 'GET' | 'POST'
  body?: Record<string, unknown>
  timeoutMs?: number
}

type HttpResult = {
  status: number
  payload: Record<string, unknown> | null
  retryAfter: string | null
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function errorMessage(status: number, payload: Record<string, unknown> | null, retryAfter: string | null): string {
  const raw = payload && typeof payload.error === 'string' ? payload.error : ''
  if (status === 401) {
    return '令牌不正确，或服务要求填写 AI_MEMORY_ACCESS_TOKEN。请到连接设置填写，令牌不会写进地址栏。'
  }
  if (status === 413) return raw || '请求体超过 64 KiB。'
  if (status === 429) {
    const reason = raw || '请求过于频繁，服务已限流。'
    const wait = retryAfter ? `建议至少等待 ${retryAfter} 秒。` : '请稍后再试。'
    return `${reason} ${wait}页面不会自动重试。`
  }
  if (status === 503 || /busy/i.test(raw)) return raw || '记忆库正忙，请稍后再试。'
  if (status === 400) return raw || '参数不正确。'
  if (status === 404) return raw || '没有找到。'
  if (status >= 500) return raw || '服务内部错误。'
  if (status === 0) return '连不上记忆服务，或请求超时。确认它在运行，并且代理或 VITE_API_BASE 指向它。页面不会自动重试。'
  return raw || `服务返回 ${status}。`
}

function assertBody(body: Record<string, unknown>) {
  const size = new TextEncoder().encode(JSON.stringify(body)).byteLength
  if (size > BODY_MAX) {
    throw new ApiError('请求体超过 64 KiB，请缩短内容后再提交。', 413)
  }
}

async function send(path: string, options: SendOptions): Promise<HttpResult> {
  const timeoutMs = options.timeoutMs ?? 20_000
  const controller = new AbortController()
  const timer = window.setTimeout(
    () => controller.abort(new DOMException('The operation timed out.', 'TimeoutError')),
    timeoutMs,
  )
  const onAbort = () => controller.abort(options.signal?.reason)
  if (options.signal) {
    if (options.signal.aborted) controller.abort(options.signal.reason)
    else options.signal.addEventListener('abort', onAbort, { once: true })
  }
  const headers = new Headers({ accept: 'application/json' })
  if (options.token) headers.set('authorization', `Bearer ${options.token}`)
  if (options.body) headers.set('content-type', 'application/json')
  try {
    const response = await fetch(apiUrl(path), {
      method: options.method ?? 'GET',
      headers,
      body: options.body ? JSON.stringify(options.body) : undefined,
      signal: controller.signal,
    })
    const retryAfter = response.headers.get('retry-after')
    const text = await response.text()
    let payload: Record<string, unknown> | null = null
    if (text) {
      try {
        const parsed: unknown = JSON.parse(text)
        if (isRecord(parsed)) payload = parsed
      } catch {
        payload = null
      }
    }
    return { status: response.status, payload, retryAfter }
  } catch (error) {
    const reason = controller.signal.reason
    if (reason instanceof DOMException && reason.name === 'TimeoutError') {
      throw new ApiError(errorMessage(0, null, null), 0, null, true)
    }
    if (options.signal?.aborted || isAbort(error) || isAbort(reason)) {
      throw error instanceof DOMException ? error : new DOMException('Aborted', 'AbortError')
    }
    throw new ApiError(errorMessage(0, null, null), 0, null, true)
  } finally {
    window.clearTimeout(timer)
    options.signal?.removeEventListener('abort', onAbort)
  }
}

async function expectOk<T>(pending: Promise<HttpResult>): Promise<T> {
  const result = await pending
  if (result.status >= 400 || result.payload?.ok === false || !result.payload) {
    const message = result.payload
      ? errorMessage(result.status, result.payload, result.retryAfter)
      : result.status === 200
        ? '返回的不是 JSON。'
        : errorMessage(result.status, null, result.retryAfter)
    throw new ApiError(message, result.status, result.payload)
  }
  return result.payload as T
}

export async function loadDay(
  day: string,
  token: string,
  signal: AbortSignal,
  query: ActivityQuery = {},
): Promise<DayReport> {
  const fetched = await send(pathFromUrl(activityUrl(day, query)), { token, signal, timeoutMs: 20_000 })
  if (fetched.status === 200 && fetched.payload && 'events' in fetched.payload && 'summary' in fetched.payload) {
    return fetched.payload as DayReport
  }
  if (fetched.status === 200) {
    throw new ApiError('返回的不是每日请求数据。', fetched.status, fetched.payload)
  }
  throw new ApiError(errorMessage(fetched.status, fetched.payload, fetched.retryAfter), fetched.status, fetched.payload)
}

function pathFromUrl(url: string): string {
  const base = connectionInfo().base.replace(/\/$/, '')
  if (base && url.startsWith(base)) return url.slice(base.length)
  return url
}

export async function loadSummary(day: string | null, token: string, signal: AbortSignal): Promise<Summary> {
  const params = new URLSearchParams()
  if (day) params.set('day', day)
  const query = params.toString()
  const result = await send(query ? `/dashboard/summary?${query}` : '/dashboard/summary', {
    token,
    signal,
    timeoutMs: 20_000,
  })
  if (result.status === 401 || result.status === 429 || result.status === 413) {
    throw new ApiError(errorMessage(result.status, result.payload, result.retryAfter), result.status, result.payload)
  }
  if (!result.payload || (result.payload.health == null && result.payload.activity == null)) {
    throw new ApiError(errorMessage(result.status, result.payload, result.retryAfter), result.status, result.payload)
  }
  return result.payload as Summary
}

export type ClientNodeFilters = {
  node: string
  outdated: 'all' | 'yes' | 'no'
  expired: 'all' | 'yes' | 'no'
}

export function loadClientNodes(
  page: number,
  pageSize: number,
  filters: ClientNodeFilters,
  token: string,
  signal?: AbortSignal,
): Promise<ClientNodesView> {
  const params = new URLSearchParams({
    page: String(page),
    page_size: String(pageSize),
  })
  const node = filters.node.trim()
  if (node) params.set('node', node)
  if (filters.outdated !== 'all') params.set('outdated', filters.outdated)
  if (filters.expired !== 'all') params.set('expired', filters.expired)
  return expectOk(
    send(`/dashboard/client-nodes?${params}`, { token, signal, timeoutMs: 20_000 }),
  )
}

export type MemoryListQuery = {
  project?: string
  allProjects?: boolean
  includeGlobal: boolean
  includeCold: boolean
  includePrivate: boolean
  category?: string
  tags?: string
  keyword?: string
  asOf?: string
  limit: number
  offset: number
}

export function listMemories(query: MemoryListQuery, token: string, signal: AbortSignal): Promise<MemoryList> {
  const params = new URLSearchParams()
  params.set('limit', String(query.limit))
  params.set('offset', String(query.offset))
  if (query.allProjects) params.set('all_projects', 'true')
  else if (query.project) params.set('project', query.project)
  if (!query.includeGlobal) params.set('include_global', 'false')
  if (query.includeCold) params.set('include_cold', 'true')
  if (query.includePrivate) params.set('include_private', 'true')
  if (query.category) params.set('category', query.category)
  if (query.tags) params.set('tags', query.tags)
  if (query.keyword) params.set('keyword', query.keyword)
  if (query.asOf) params.set('as_of', query.asOf)
  return expectOk(send(`/dashboard/memories?${params}`, { token, signal, timeoutMs: 30_000 }))
}

export function loadEntities(token: string, signal: AbortSignal): Promise<EntityAdmin> {
  return expectOk(send('/dashboard/entities', { token, signal, timeoutMs: 30_000 }))
}

export function saveEntityAlias(alias: string, canonical: string, token: string): Promise<{ ok?: boolean }> {
  return expectOk(
    send('/dashboard/entities/alias', {
      method: 'POST',
      body: { alias, canonical },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function mergeEntities(sourceUuid: string, targetUuid: string, token: string): Promise<{ ok?: boolean; facts?: string[] }> {
  return expectOk(
    send('/dashboard/entities/merge', {
      method: 'POST',
      body: { source_uuid: sourceUuid, target_uuid: targetUuid },
      token,
      timeoutMs: 30_000,
    }),
  )
}

export function deleteOrphan(uuid: string, token: string): Promise<{ ok?: boolean }> {
  return expectOk(
    send('/dashboard/entities/orphan', {
      method: 'POST',
      body: { uuid },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type EntityAlignDecision = {
  decision: 'accepted' | 'dismissed' | 'revoked'
  decided_at: string
  revoked_at?: string
  alias_name?: string
  canonical_name?: string
  applied: boolean
  previous?: string | null
}

export type EntityAlignSuggestion = {
  suggestion_id: string
  action: 'alias' | 'review' | string
  left_name: string
  right_name: string
  left_uuid: string
  right_uuid: string
  left_summary: string
  right_summary: string
  alias_name: string
  canonical_name: string
  reason: string
  elapsed_ms: number
  decision?: EntityAlignDecision
}

export type EntityAlignView = {
  ok: boolean
  enabled: boolean
  interval: number
  limit: number
  running: boolean
  error: string
  meta: Record<string, unknown>
  suggestions: EntityAlignSuggestion[]
  failures: { suggestion_id: string; error: string }[]
  reports: { name: string; ran_at: string | null; suggestions: number; latest: boolean }[]
  selected_report: string
  report_error: string
  history: ScheduleRun[]
  last: ScheduleRun | null
  text?: string
  restart_required?: boolean
  apply_error?: string
  decided?: { ok: boolean; error?: string; applied?: boolean; revoked?: boolean }
}

export function loadEntityAlign(
  token: string,
  signal?: AbortSignal,
  report?: string,
): Promise<EntityAlignView> {
  const suffix = report ? `?report=${encodeURIComponent(report)}` : ''
  return expectOk(send(`/dashboard/entity-align${suffix}`, { token, signal, timeoutMs: 20_000 }))
}

export function startEntityAlign(token: string): Promise<EntityAlignView> {
  return expectOk(
    send('/dashboard/entity-align', {
      method: 'POST',
      body: { action: 'run' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function decideEntityAlign(
  suggestionId: string,
  decision: 'accepted' | 'dismissed' | 'revoked',
  token: string,
  report?: string,
): Promise<EntityAlignView> {
  return expectOk(
    send('/dashboard/entity-align/decide', {
      method: 'POST',
      body: { suggestion_id: suggestionId, decision, ...(report ? { report } : {}) },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function loadTimeline(
  query: { project?: string; includeGlobal: boolean; entity?: string; asOf?: string; limit?: number },
  token: string,
  signal: AbortSignal,
): Promise<TimelineResponse> {
  const params = new URLSearchParams()
  params.set('limit', String(query.limit ?? 40))
  if (query.project) params.set('project', query.project)
  if (!query.includeGlobal) params.set('include_global', 'false')
  if (query.entity) params.set('entity', query.entity)
  if (query.asOf) params.set('as_of', query.asOf)
  return expectOk(send(`/dashboard/timeline?${params}`, { token, signal, timeoutMs: 30_000 }))
}

export function getMemory(id: string, token: string, signal: AbortSignal): Promise<MemoryDetail> {
  return expectOk(
    send(`/dashboard/memories/${encodeURIComponent(id)}`, { token, signal, timeoutMs: 20_000 }),
  )
}

export function loadProjects(token: string, signal: AbortSignal): Promise<ProjectsView> {
  return expectOk(send('/dashboard/projects', { token, signal, timeoutMs: 20_000 }))
}

export type GraphView = {
  rows: (string | null)[][]
  nodes: number
  rels: number
}

/** 图谱页：后端固定查询 Entity-[:RELATES_TO]->Entity，凭据留在服务端。 */
export function loadGraphView(limit: number, token: string, signal: AbortSignal): Promise<GraphView> {
  return expectOk(send(`/dashboard/graph/view?limit=${limit}`, { token, signal, timeoutMs: 40_000 }))
}

export type BackupHistoryFilters = {
  keyword?: string
  ok?: boolean
  reason?: string
  target?: string
  startedAfter?: string
  startedBefore?: string
}

export function loadBackupHistory(
  page: number,
  pageSize: number,
  filters: BackupHistoryFilters,
  token: string,
  signal: AbortSignal,
): Promise<BackupHistory> {
  const params = new URLSearchParams({
    page: String(page),
    page_size: String(pageSize),
  })
  const keyword = filters.keyword?.trim()
  if (keyword) params.set('keyword', keyword)
  if (filters.ok !== undefined) params.set('ok', String(filters.ok))
  if (filters.reason) params.set('reason', filters.reason)
  if (filters.target) params.set('target', filters.target)
  if (filters.startedAfter) params.set('started_after', filters.startedAfter)
  if (filters.startedBefore) params.set('started_before', filters.startedBefore)
  return expectOk(
    send(`/dashboard/backups?${params}`, { token, signal, timeoutMs: 20_000 }),
  )
}

export function loadBackupRecord(
  id: number,
  token: string,
  signal: AbortSignal,
): Promise<BackupDetailView> {
  return expectOk(
    send(`/dashboard/backups/${id}`, { token, signal, timeoutMs: 20_000 }),
  )
}

export type DocIngestFilters = {
  keyword?: string
  ok?: boolean
  status?: 'open' | 'queued' | 'running' | 'done' | 'failed'
  strategy?: string
  startedAfter?: string
  startedBefore?: string
}

export function loadDocIngests(
  page: number,
  pageSize: number,
  filters: DocIngestFilters,
  token: string,
  signal: AbortSignal,
): Promise<DocIngestHistory> {
  const params = new URLSearchParams({
    page: String(page),
    page_size: String(pageSize),
  })
  const keyword = filters.keyword?.trim()
  if (keyword) params.set('keyword', keyword)
  if (filters.ok !== undefined) params.set('ok', String(filters.ok))
  if (filters.status) params.set('status', filters.status)
  if (filters.strategy) params.set('strategy', filters.strategy)
  if (filters.startedAfter) params.set('started_after', filters.startedAfter)
  if (filters.startedBefore) params.set('started_before', filters.startedBefore)
  return expectOk(
    send(`/dashboard/doc-ingests?${params}`, { token, signal, timeoutMs: 20_000 }),
  )
}

export function loadDocIngest(
  id: number,
  token: string,
  signal: AbortSignal,
): Promise<DocIngestDetailView> {
  return expectOk(
    send(`/dashboard/doc-ingests/${id}`, { token, signal, timeoutMs: 20_000 }),
  )
}

export type ReviewFilters = {
  tool?: string
  status?: string
  project?: string
  userId?: string
}

export function loadReviewQueue(
  page: number,
  pageSize: number,
  filters: ReviewFilters,
  token: string,
  signal: AbortSignal,
): Promise<ReviewList> {
  const params = new URLSearchParams({
    page: String(page),
    page_size: String(pageSize),
  })
  if (filters.tool) params.set('tool', filters.tool)
  if (filters.status) params.set('status', filters.status)
  const project = filters.project?.trim()
  if (project) params.set('project', project)
  const userId = filters.userId?.trim()
  if (userId) params.set('scope_id', userId)
  return expectOk(
    send(`/dashboard/review-queue?${params}`, { token, signal, timeoutMs: 20_000 }),
  )
}

export function loadDedupeCandidates(
  page: number,
  pageSize: number,
  status: string,
  token: string,
  signal: AbortSignal,
): Promise<DedupeList> {
  const params = new URLSearchParams({
    page: String(page),
    page_size: String(pageSize),
  })
  if (status) params.set('status', status)
  return expectOk(
    send(`/dashboard/dedupe-candidates?${params}`, { token, signal, timeoutMs: 20_000 }),
  )
}

export function decideDedupe(
  body:
    | { id: number; action: 'dismiss' }
    | { id: number; action: 'merge'; keep_id: string }
    | { action: 'scan'; project?: string }
    | { action: 'store' }
    | { action: 'pre_review' },
  token: string,
): Promise<{
  ok?: boolean
  error?: string
  stored?: number
  scan?: DedupeList['scan']
  pre_review?: DedupeList['pre_review']
}> {
  assertBody(body)
  return expectOk(
    send('/dashboard/dedupe-candidates', { method: 'POST', body, token, timeoutMs: 30_000 }),
  )
}

export function loadRetention(
  token: string,
  signal: AbortSignal,
): Promise<{ settings: RetentionSettings; rules: RetentionRule[] }> {
  return expectOk(send('/dashboard/retention', { token, signal, timeoutMs: 20_000 }))
}

export function saveRetentionSettings(
  settings: Pick<RetentionSettings, 'enabled' | 'interval_hours' | 'orphan_days'>,
  token: string,
): Promise<RetentionSettings & { ok?: boolean }> {
  const body = { ...settings }
  assertBody(body)
  return expectOk(send('/dashboard/retention', { method: 'POST', body, token, timeoutMs: 20_000 }))
}

export function saveRetentionRule(
  rule: { project: string; scope_id: string; category: string; ttl_days: number },
  token: string,
): Promise<{ rules: RetentionRule[] }> {
  assertBody(rule)
  return expectOk(
    send('/dashboard/retention/rules', { method: 'POST', body: rule, token, timeoutMs: 20_000 }),
  )
}

export function deleteRetentionRule(id: number, token: string): Promise<{ rules: RetentionRule[] }> {
  const body = { id }
  assertBody(body)
  return expectOk(
    send('/dashboard/retention/rules/delete', { method: 'POST', body, token, timeoutMs: 20_000 }),
  )
}

export function runRetention(kind: 'preview' | 'apply', token: string): Promise<RetentionPass> {
  return expectOk(
    send(`/dashboard/retention/${kind}`, { method: 'POST', body: {}, token, timeoutMs: 60_000 }),
  )
}

export function decideReview(
  memoryId: string,
  decision: 'accept' | 'reject',
  token: string,
): Promise<ReviewDecision> {
  const body = { memory_id: memoryId, decision }
  assertBody(body)
  return expectOk(
    send('/dashboard/review-queue', { method: 'POST', body, token, timeoutMs: 30_000 }),
  )
}

export const REVIEW_BATCH_MAX = 200

/** 一次提交多条审核决定，服务端逐条处理并带回部分成功结果。 */
export function decideReviews(
  memoryIds: string[],
  decision: 'accept' | 'reject',
  token: string,
  dryRun = false,
): Promise<ReviewBatchDecision> {
  const body = { memory_ids: memoryIds, decision, ...(dryRun ? { dry_run: true } : {}) }
  assertBody(body)
  return expectOk(
    send('/dashboard/review-queue/batch', { method: 'POST', body, token, timeoutMs: 60_000 }),
  )
}

export function loadReviewArchive(
  page: number,
  pageSize: number,
  filters: ReviewFilters,
  token: string,
  signal: AbortSignal,
): Promise<ReviewArchiveList> {
  const params = new URLSearchParams({
    page: String(page),
    page_size: String(pageSize),
  })
  if (filters.tool) params.set('tool', filters.tool)
  const project = filters.project?.trim()
  if (project) params.set('project', project)
  const userId = filters.userId?.trim()
  if (userId) params.set('scope_id', userId)
  return expectOk(
    send(`/dashboard/review-archive?${params}`, { token, signal, timeoutMs: 20_000 }),
  )
}

export function restoreReview(archiveId: number, token: string): Promise<ReviewRestore> {
  const body = { archive_id: archiveId }
  assertBody(body)
  return expectOk(
    send('/dashboard/review-archive/restore', {
      method: 'POST',
      body,
      token,
      timeoutMs: 30_000,
    }),
  )
}

export function forgetReview(archiveId: number, token: string): Promise<ReviewForget> {
  const body = { archive_id: archiveId }
  assertBody(body)
  return expectOk(
    send('/dashboard/review-archive/forget', {
      method: 'POST',
      body,
      token,
      timeoutMs: 30_000,
    }),
  )
}

export function loadDictionaries(token: string, signal: AbortSignal): Promise<DictionaryView> {
  return expectOk(send('/dashboard/dicts', { token, signal, timeoutMs: 20_000 }))
}

export function saveDictionaryItem(
  body: Record<string, unknown>,
  token: string,
): Promise<DictionaryItemView> {
  assertBody(body)
  return expectOk(
    send('/dashboard/dicts/item', { method: 'POST', body, token, timeoutMs: 20_000 }),
  )
}

export function searchDashboard(
  body: Record<string, unknown>,
  token: string,
  signal: AbortSignal,
): Promise<SearchResponse> {
  assertBody(body)
  return expectOk(send('/dashboard/search', { method: 'POST', body, token, signal, timeoutMs: 30_000 }))
}

export type ConfigField = {
  name: string
  label: string
  input?: 'text' | 'bool' | 'int' | 'float' | 'time'
  providers?: string[]
  optional?: boolean
  choices?: string[]
  choice_labels?: Record<string, string>
  choice_disabled?: string[]
  /** 数值字段的上下限，后端校验与前端提示共用。 */
  low?: number
  high?: number
  /** 配置弹窗里的分组标题，没有就平铺。 */
  group?: string
  /** 服务端写入的只读值，例如旧令牌的截止时间。 */
  readonly?: boolean
}

export type ConfigProfile = {
  id?: number
  name: string
  selected: boolean
  public: Record<string, string | number | boolean>
  /** 密钥字段的脱敏预览，目前只有地址（url），密码不会下发。 */
  masked?: Record<string, string>
}

export type ConfigProvider = { id: string; label: string }

export type ConfigKind = {
  kind: string
  label: string
  multiple: boolean
  required: boolean
  public_fields: ConfigField[]
  secret_fields: ConfigField[]
  profiles: ConfigProfile[]
  providers?: ConfigProvider[]
  deprecated?: boolean
  retired?: boolean
}

export type CryptoSuite = { id: string; label: string; detail: string }

export type CryptoPolicy = {
  suite: string
  suites: CryptoSuite[]
  rotate_days: number
  rotated_at: string
  next_rotate_at: string | null
  public_key: string
  key_in_environment: boolean
  due: boolean
}

export type ConfigView = {
  ok: boolean
  available: boolean
  missing: string[]
  key_ready: boolean
  restart_required?: boolean
  parser_note?: string
  crypto: CryptoPolicy | null
  kinds: ConfigKind[]
}

export function loadConfig(token: string, signal?: AbortSignal): Promise<ConfigView> {
  return expectOk(send('/dashboard/config', { token, signal, timeoutMs: 20_000 }))
}

export type EnvMapAlias = { env: string; configured: boolean }

export type EnvMapField = {
  name: string
  label: string
  secret: boolean
  env: string
  source: 'profile' | 'env' | 'default' | string
  value: string | number | boolean | null
  configured: boolean
  aliases: EnvMapAlias[]
  input?: 'text' | 'bool' | 'int' | 'float' | 'time'
  group?: string
  optional?: boolean
}

export type EnvMapKind = {
  kind: string
  label: string
  retired?: boolean
  deprecated?: boolean
  fields: EnvMapField[]
}

export type EnvMapView = {
  ok: boolean
  prefix: string
  alias_prefixes: string[]
  alias_enabled: boolean
  key_ready: boolean
  overlay_enabled: boolean
  count: number
  kinds: EnvMapKind[]
}

export function loadEnvMap(token: string, signal?: AbortSignal): Promise<EnvMapView> {
  return expectOk(
    send('/dashboard/config/env-map', { token, signal, timeoutMs: 20_000 }),
  )
}

/** 一次运行留下的记录，text 是后端拼好的单行结果。 */
export type ScheduleRun = {
  at: string
  ok: boolean
  text: string
  stats: Record<string, unknown>
}

export type ScheduleJob = {
  key: string
  label: string
  group: string
  /** 这一项是否可开关；补蒸馏常驻，没有开关。 */
  switch: string | null
  enabled: boolean
  cadence: string
  /** 下一次预计运行时间，空字符串表示不按时钟跑。 */
  next_at: string
  values: Record<string, string | number | boolean>
  fields: ConfigField[]
  last: ScheduleRun | null
  history: ScheduleRun[]
  /** 存量近重正在后台扫描。其它任务没有这一项时当作未在跑。 */
  running?: boolean
}

export type ScheduleStagger = {
  /** 相邻优先级任务错开的分钟数，来自运行时可热改的 stagger_minutes。 */
  value: number
  field: ConfigField | null
}

export type SchedulesView = {
  ok: boolean
  now: string
  stagger: ScheduleStagger
  jobs: ScheduleJob[]
  restart_required?: boolean
  apply_error?: string
  ran?: { key: string; ok: boolean; text: string }
}

export function loadSchedules(token: string, signal?: AbortSignal): Promise<SchedulesView> {
  return expectOk(send('/dashboard/schedules', { token, signal, timeoutMs: 20_000 }))
}

export function saveSchedule(
  key: string,
  values: Record<string, string | number | boolean>,
  token: string,
): Promise<SchedulesView> {
  const body = { key, values }
  assertBody(body)
  return expectOk(send('/dashboard/schedules', { method: 'POST', body, token, timeoutMs: 20_000 }))
}

export function runSchedule(key: string, token: string): Promise<SchedulesView> {
  return expectOk(
    send('/dashboard/schedules/run', {
      method: 'POST',
      body: { key },
      token,
      timeoutMs: 180_000,
    }),
  )
}

/** 定时任务的一次执行日志，对应 data/<job>/<id>.json。 */
export type ScheduleLogRecord = {
  id: number
  job: string
  label?: string
  at: string
  ok: boolean
  text: string
  stats: Record<string, unknown>
  /** 仓库内相对路径，例如 data/purge/12.json。 */
  path?: string
}

export type ScheduleLogsView = {
  ok: boolean
  key: string
  label: string
  records: ScheduleLogRecord[]
}

export function loadScheduleLogs(
  key: string,
  token: string,
  signal?: AbortSignal,
): Promise<ScheduleLogsView> {
  const query = `key=${encodeURIComponent(key)}&limit=100`
  return expectOk(
    send(`/dashboard/schedules/logs?${query}`, { token, signal, timeoutMs: 20_000 }),
  )
}

export type ScheduleLogView = {
  ok: boolean
  record: ScheduleLogRecord
}

export function loadScheduleLog(
  key: string,
  id: number,
  token: string,
  signal?: AbortSignal,
): Promise<ScheduleLogView> {
  const query = `key=${encodeURIComponent(key)}&id=${id}`
  return expectOk(send(`/dashboard/schedules/log?${query}`, { token, signal, timeoutMs: 20_000 }))
}

export type EvalRecallQuestionFile = {
  generated_at?: string
  collection?: string
  points?: number
  seed?: number
  limit?: number
  embed_model?: string
  llm_model?: string
  llm_profile?: string
  overlap_violations?: number
  count?: number
}

export type EvalRecallReport = {
  ran_at?: string
  collection?: string
  points_live?: number
  embed_model?: string
  llm_model?: string
  mode?: string
  limit?: number
  queries?: number
  answered?: number
  recall_at_5?: number
  top1?: number
  misses?: number
  median_ms?: number
  p99_ms?: number
  abstain_queries?: number
  abstain_empty?: number
  abstain_failed?: number
  overlap_violations?: number
}

export type EvalFeedbackReport = {
  ran_at?: string
  embed_model?: string
  mode?: string
  limit?: number
  queries?: number
  answered?: number
  skipped?: number
  recall_at_5?: number | null
  top1?: number | null
  misses?: number
}

export type EvalFeedbackView = {
  count: number
  report: EvalFeedbackReport | null
}

export type EvalRecallView = {
  ok: boolean
  enabled: boolean
  interval: number
  questions_limit: number
  running: boolean
  phase: 'idle' | 'run' | 'generate' | string
  questions: EvalRecallQuestionFile | null
  report: EvalRecallReport | null
  feedback?: EvalFeedbackView | null
  history: ScheduleRun[]
  last: ScheduleRun | null
  text?: string
  restart_required?: boolean
  apply_error?: string
}

export function loadEvalRecall(token: string, signal?: AbortSignal): Promise<EvalRecallView> {
  return expectOk(send('/dashboard/eval-recall', { token, signal, timeoutMs: 20_000 }))
}

export function saveEvalRecall(
  values: { eval_recall?: boolean; eval_recall_interval?: number; eval_recall_questions?: number },
  token: string,
): Promise<EvalRecallView> {
  return expectOk(
    send('/dashboard/eval-recall', {
      method: 'POST',
      body: { action: 'save', values },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function startEvalRecall(action: 'run' | 'generate', token: string): Promise<EvalRecallView> {
  return expectOk(
    send('/dashboard/eval-recall', {
      method: 'POST',
      body: { action },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type EvalQuestionRecord = {
  id: number
  created_at: string
  path: string
  count: number
  llm_model: string
  llm_profile: string
  overlap_violations: number
  collection: string
  points: number
}

export type EvalRunRecord = {
  id: number
  created_at: string
  path: string
  question_set_id: number | null
  recall_at_5: number | null
  top1: number | null
  misses: number | null
  queries: number | null
  median_ms: number | null
  p99_ms: number | null
  abstain_empty: number | null
  abstain_queries: number | null
  embed_model?: string
}

export function loadEvalQuestions(token: string): Promise<{ ok: boolean; records: EvalQuestionRecord[] }> {
  return expectOk(send('/dashboard/eval-recall/questions', { token, timeoutMs: 20_000 }))
}

export function loadEvalRuns(token: string): Promise<{ ok: boolean; records: EvalRunRecord[] }> {
  return expectOk(send('/dashboard/eval-recall/runs', { token, timeoutMs: 20_000 }))
}

export type EvalAnswerResult = {
  id: string
  question: string
  project: string | null
  rank: number
  retrieved: string[]
  answer: string
  citations: string[]
  confidence: string
  verdict: string
  score: number | null
  judge_reason: string
  search_ms: number
  answer_ms: number
  judge_ms: number
  error: string
}

export type EvalAnswerDiagnosis = {
  kind: string
  memory_ids: string[]
  question?: string
  verdict?: string
  reason?: string
  health?: string
  confidence?: number
  retrieved?: string[]
}

export type EvalAnswerView = {
  ok: boolean
  enabled: boolean
  interval: number
  limit: number
  top_k: number
  running: boolean
  error: string
  meta: Record<string, unknown>
  summary: Record<string, unknown>
  results: EvalAnswerResult[]
  diagnosis: EvalAnswerDiagnosis[]
  history: ScheduleRun[]
  last: ScheduleRun | null
  text?: string
  restart_required?: boolean
  apply_error?: string
}

export function loadEvalAnswer(token: string, signal?: AbortSignal): Promise<EvalAnswerView> {
  return expectOk(send('/dashboard/eval-answer', { token, signal, timeoutMs: 20_000 }))
}

export function startEvalAnswer(token: string): Promise<EvalAnswerView> {
  return expectOk(
    send('/dashboard/eval-answer', {
      method: 'POST',
      body: { action: 'run' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type GapCluster = {
  label: string
  queries: string[]
  gap_ids: number[]
  suggestion: string
  count: number
}

export type GapClusterSource = {
  id: number
  created_at: string
  kind: string
  mode: string
  project: string | null
  query_state: string
}

export type GapClusterDraft = {
  memory_id: string
  cluster_index: number
  label: string
  project: string
  status: 'draft' | 'revoked'
  created_at: string
  revoked_at?: string
}

export type GapClusterView = {
  ok: boolean
  enabled: boolean
  interval: number
  days: number
  limit: number
  running: boolean
  error: string
  meta: Record<string, unknown>
  clusters: GapCluster[]
  sources: GapClusterSource[]
  draft_enabled: boolean
  drafts: GapClusterDraft[]
  history: ScheduleRun[]
  last: ScheduleRun | null
  text?: string
  restart_required?: boolean
  apply_error?: string
}

export function draftGapCluster(clusterIndex: number, token: string): Promise<GapClusterView> {
  return expectOk(
    send('/dashboard/gap-clusters/draft', {
      method: 'POST',
      body: { cluster_index: clusterIndex },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function revokeGapClusterDraft(memoryId: string, token: string): Promise<GapClusterView> {
  return expectOk(
    send('/dashboard/gap-clusters/revoke', {
      method: 'POST',
      body: { memory_id: memoryId },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function loadGapClusters(token: string, signal?: AbortSignal): Promise<GapClusterView> {
  return expectOk(send('/dashboard/gap-clusters', { token, signal, timeoutMs: 20_000 }))
}

export function startGapClusters(token: string): Promise<GapClusterView> {
  return expectOk(
    send('/dashboard/gap-clusters', {
      method: 'POST',
      body: { action: 'run' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type ConflictDecision = {
  decision: 'accepted' | 'dismissed' | 'revoked'
  decided_at: string
  revoked_at?: string
  applied: boolean
  action: string
  keep_id: string | null
  drop_id: string | null
}

export type ConflictSuggestion = {
  suggestion_id: string
  source: string
  left_id: string
  right_id: string
  score: number | null
  action: string
  keep_id: string | null
  drop_id: string | null
  reason: string
  suggested: string
  elapsed_ms: number
  error?: string
  decision?: ConflictDecision
}

export type ConflictReport = {
  name: string
  ran_at: string | null
  suggestions: number
  latest: boolean
}

export type ConflictReviewView = {
  ok: boolean
  enabled: boolean
  interval: number
  limit: number
  running: boolean
  error: string
  meta: Record<string, unknown>
  suggestions: ConflictSuggestion[]
  reports: ConflictReport[]
  selected_report: string
  report_error: string
  history: ScheduleRun[]
  last: ScheduleRun | null
  archive_low?: boolean
  archive_low_score?: number
  archive_low_layer_score?: number
  text?: string
  restart_required?: boolean
  apply_error?: string
  decided?: { ok: boolean; error?: string; applied?: boolean; revoked?: boolean }
  batch?: {
    ok: boolean
    dry_run?: boolean
    succeeded?: number
    skipped?: number
    failed?: number
    count?: number
    items?: {
      suggestion_id: string
      ok: boolean
      action?: string
      keep_id?: string | null
      drop_id?: string | null
      eval_gold?: boolean
      would_apply?: boolean
      error?: string
    }[]
    results?: { suggestion_id: string; ok: boolean; error?: string; skipped?: boolean }[]
    error?: string
  }
}

export function loadConflictReview(
  token: string,
  signal?: AbortSignal,
  report?: string,
): Promise<ConflictReviewView> {
  const suffix = report ? `?report=${encodeURIComponent(report)}` : ''
  return expectOk(
    send(`/dashboard/conflict-review${suffix}`, { token, signal, timeoutMs: 20_000 }),
  )
}

export function startConflictReview(token: string): Promise<ConflictReviewView> {
  return expectOk(
    send('/dashboard/conflict-review', {
      method: 'POST',
      body: { action: 'run' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function decideConflict(
  suggestionId: string,
  decision: 'accepted' | 'dismissed' | 'revoked',
  token: string,
  report?: string,
): Promise<ConflictReviewView> {
  return expectOk(
    send('/dashboard/conflict-review/decide', {
      method: 'POST',
      body: { suggestion_id: suggestionId, decision, ...(report ? { report } : {}) },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function decideConflicts(
  suggestionIds: string[],
  decision: 'accepted' | 'dismissed',
  token: string,
  confirm: boolean,
  report?: string,
): Promise<ConflictReviewView> {
  return expectOk(
    send('/dashboard/conflict-review/decide-batch', {
      method: 'POST',
      body: {
        suggestion_ids: suggestionIds,
        decision,
        confirm,
        ...(report ? { report } : {}),
      },
      token,
      timeoutMs: 60_000,
    }),
  )
}

export type TagSuggestionDecision = {
  decision: 'accepted' | 'dismissed' | 'revoked'
  decided_at: string
  revoked_at?: string
  memory_id?: string
  applied: boolean
}

export type TagSuggestion = {
  suggestion_id: string
  memory_id: string
  text: string
  scope: string
  project: string
  category_before: string
  has_category: boolean
  category_suggested: string
  tags_before: string[]
  has_tags: boolean
  tags_suggested: string[]
  reason: string
  elapsed_ms: number
  error?: string
  decision?: TagSuggestionDecision
}

export type TagSuggestReport = {
  name: string
  ran_at: string | null
  suggestions: number
  latest: boolean
}

export type TagSuggestView = {
  ok: boolean
  enabled: boolean
  interval: number
  limit: number
  running: boolean
  error: string
  meta: Record<string, unknown>
  suggestions: TagSuggestion[]
  failures: { memory_id: string; error: string }[]
  reports: TagSuggestReport[]
  selected_report: string
  report_error: string
  history: ScheduleRun[]
  last: ScheduleRun | null
  text?: string
  restart_required?: boolean
  apply_error?: string
  decided?: { ok: boolean; error?: string; applied?: boolean; revoked?: boolean }
}

export function loadTagSuggest(
  token: string,
  signal?: AbortSignal,
  report?: string,
): Promise<TagSuggestView> {
  const suffix = report ? `?report=${encodeURIComponent(report)}` : ''
  return expectOk(send(`/dashboard/tag-suggest${suffix}`, { token, signal, timeoutMs: 20_000 }))
}

export function startTagSuggest(token: string): Promise<TagSuggestView> {
  return expectOk(
    send('/dashboard/tag-suggest', {
      method: 'POST',
      body: { action: 'run' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function decideTagSuggest(
  suggestionId: string,
  decision: 'accepted' | 'dismissed' | 'revoked',
  token: string,
  report?: string,
): Promise<TagSuggestView> {
  return expectOk(
    send('/dashboard/tag-suggest/decide', {
      method: 'POST',
      body: { suggestion_id: suggestionId, decision, ...(report ? { report } : {}) },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type FactAuditFinding = {
  memory_id: string
  source_id: string
  scope: string
  project: string
  text: string
  source_text: string
  verdict: string
  score: number
  reason: string
  queued: boolean
}

export type FactAuditReport = {
  name: string
  ran_at: string | null
  findings: number
  latest: boolean
}

export type FactAuditView = {
  ok: boolean
  enabled: boolean
  interval: number
  limit: number
  running: boolean
  error: string
  meta: Record<string, unknown>
  findings: FactAuditFinding[]
  failures: { memory_id: string; error: string }[]
  reports: FactAuditReport[]
  selected_report: string
  report_error: string
  history: ScheduleRun[]
  last: ScheduleRun | null
  text?: string
  restart_required?: boolean
  apply_error?: string
}

export function loadFactAudit(
  token: string,
  signal?: AbortSignal,
  report?: string,
): Promise<FactAuditView> {
  const suffix = report ? `?report=${encodeURIComponent(report)}` : ''
  return expectOk(send(`/dashboard/fact-audit${suffix}`, { token, signal, timeoutMs: 20_000 }))
}

export function startFactAudit(token: string): Promise<FactAuditView> {
  return expectOk(
    send('/dashboard/fact-audit', {
      method: 'POST',
      body: { action: 'run' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type TuningRow = {
  name: string
  params: Record<string, number>
  recall_at_5: number
  top1: number
  misses: number
  median_ms: number
  p99_ms: number
  abstain_empty: number
  abstain_failed: number
  issues?: Record<string, unknown>[]
}

export type TuningDecision = {
  name?: string
  params?: Record<string, number>
  previous?: Record<string, number>
  applied_at?: string
  reverted_at?: string
  outcome?: string
}

export type TuningSuggestView = {
  ok: boolean
  enabled: boolean
  interval: number
  limit: number
  running: boolean
  error: string
  meta: Record<string, unknown>
  candidates: TuningRow[]
  baseline: TuningRow | null
  recommendation: TuningRow | null
  reason: string
  regressions: unknown[]
  failures: { name?: string; error: string }[]
  reports: { name: string; ran_at: string | null; candidates: number; latest: boolean }[]
  selected_report: string
  report_error: string
  history: ScheduleRun[]
  last: ScheduleRun | null
  applied?: TuningDecision | null
  text?: string
  decided?: { ok?: boolean; error?: string; applied?: TuningDecision; reverted?: TuningDecision }
}

export function loadTuningSuggest(
  token: string,
  signal?: AbortSignal,
  report?: string,
): Promise<TuningSuggestView> {
  const suffix = report ? `?report=${encodeURIComponent(report)}` : ''
  return expectOk(send(`/dashboard/tuning-suggest${suffix}`, { token, signal, timeoutMs: 20_000 }))
}

export function startTuningSuggest(token: string): Promise<TuningSuggestView> {
  return expectOk(
    send('/dashboard/tuning-suggest', {
      method: 'POST',
      body: { action: 'run' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function applyTuningSuggest(
  token: string,
  name: string,
  report?: string,
): Promise<TuningSuggestView> {
  return expectOk(
    send('/dashboard/tuning-suggest', {
      method: 'POST',
      body: { action: 'apply', name, ...(report ? { report } : {}) },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function revertTuningSuggest(token: string): Promise<TuningSuggestView> {
  return expectOk(
    send('/dashboard/tuning-suggest', {
      method: 'POST',
      body: { action: 'revert' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type GapQuestionItem = {
  question_id: string
  question: string
  label: string
  queries: string[]
  gap_ids: number[]
  suggestion: string
  reason: string
  source: string
}

export type GapQuestionsView = {
  ok: boolean
  enabled: boolean
  interval: number
  limit: number
  running: boolean
  error: string
  meta: Record<string, unknown>
  questions: GapQuestionItem[]
  failures: { label?: string; error: string }[]
  export: string
  reports: { name: string; ran_at: string | null; questions: number; latest: boolean }[]
  selected_report: string
  report_error: string
  history: ScheduleRun[]
  last: ScheduleRun | null
  text?: string
  restart_required?: boolean
  apply_error?: string
}

export function loadGapQuestions(
  token: string,
  signal?: AbortSignal,
  report?: string,
): Promise<GapQuestionsView> {
  const suffix = report ? `?report=${encodeURIComponent(report)}` : ''
  return expectOk(send(`/dashboard/gap-questions${suffix}`, { token, signal, timeoutMs: 20_000 }))
}

export function startGapQuestions(token: string): Promise<GapQuestionsView> {
  return expectOk(
    send('/dashboard/gap-questions', {
      method: 'POST',
      body: { action: 'run' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type CrossScopeDecision = {
  decision: 'accepted' | 'dismissed' | 'revoked'
  decided_at: string
  revoked_at?: string
  source_id?: string
  target_project?: string
  applied: boolean
  undo?: Record<string, unknown>
}

export type CrossScopeSuggestion = {
  suggestion_id: string
  source_id: string
  source_project: string
  source_category: string
  source_text: string
  source_hash: string
  target_project: string
  anchor_id: string
  anchor_category: string
  anchor_text: string
  shared_tags: string[]
  score: number
  reason: string
  signature: string
  decision?: CrossScopeDecision
}

export type CrossScopeView = {
  ok: boolean
  enabled: boolean
  interval: number
  limit: number
  running: boolean
  error: string
  meta: Record<string, unknown>
  suggestions: CrossScopeSuggestion[]
  failures: { suggestion_id?: string; error: string }[]
  reports: { name: string; ran_at: string | null; suggestions: number; latest: boolean }[]
  selected_report: string
  report_error: string
  history: ScheduleRun[]
  last: ScheduleRun | null
  text?: string
  restart_required?: boolean
  apply_error?: string
  decided?: { ok: boolean; error?: string; applied?: boolean; revoked?: boolean }
}

export function loadCrossScope(
  token: string,
  signal?: AbortSignal,
  report?: string,
): Promise<CrossScopeView> {
  const suffix = report ? `?report=${encodeURIComponent(report)}` : ''
  return expectOk(send(`/dashboard/cross-scope${suffix}`, { token, signal, timeoutMs: 20_000 }))
}

export function startCrossScope(token: string): Promise<CrossScopeView> {
  return expectOk(
    send('/dashboard/cross-scope', {
      method: 'POST',
      body: { action: 'run' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type AiDecisionItem = {
  item_id: string
  source: string
  source_id: string
  action: string
  impact: string
  confidence: number | null
  reason: string
  memory_ids: string[]
  report: string
  applied: boolean
  held: boolean
  error?: string
}

export type AiDecisionView = {
  ok: boolean
  enabled: boolean
  interval: number
  limit: number
  running: boolean
  error: string
  meta: Record<string, unknown>
  items: AiDecisionItem[]
  failures: { item_id?: string; error: string }[]
  reports: { name: string; ran_at: string | null; items?: number; latest: boolean }[]
  selected_report: string
  report_error: string
  history: ScheduleRun[]
  last: ScheduleRun | null
  text?: string
  restart_required?: boolean
  apply_error?: string
}

export function loadAiDecision(
  token: string,
  signal?: AbortSignal,
  report?: string,
): Promise<AiDecisionView> {
  const suffix = report ? `?report=${encodeURIComponent(report)}` : ''
  return expectOk(send(`/dashboard/ai-decision${suffix}`, { token, signal, timeoutMs: 20_000 }))
}

export function startAiDecision(token: string): Promise<AiDecisionView> {
  return expectOk(
    send('/dashboard/ai-decision', {
      method: 'POST',
      body: { action: 'run' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function decideCrossScope(
  suggestionId: string,
  decision: 'accepted' | 'dismissed' | 'revoked',
  token: string,
  report?: string,
): Promise<CrossScopeView> {
  return expectOk(
    send('/dashboard/cross-scope/decide', {
      method: 'POST',
      body: { suggestion_id: suggestionId, decision, ...(report ? { report } : {}) },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type ParserLastRun = {
  id: number
  status: string
  ok: boolean
  started_at: string
  finished_at: string
  duration_ms: number | null
  added: number
  updated: number
  skipped: number
  deleted: number
  rejected: number
  error: string
  trigger: string
}

export type ParserSchedule = {
  name: string
  run_mode?: string
  run_at: string
  next_run_at: string | null
  last: ParserLastRun | null
}

export function loadParserSchedules(
  token: string,
  signal?: AbortSignal,
): Promise<{ ok: boolean; profiles: ParserSchedule[] }> {
  return expectOk(send('/dashboard/parser-schedules', { token, signal, timeoutMs: 20_000 }))
}

export function runParser(name: string, token: string): Promise<{ ok: boolean; status: string }> {
  return expectOk(
    send('/dashboard/parser-runs', {
      method: 'POST',
      body: { name },
      token,
      timeoutMs: 120_000,
    }),
  )
}

export function saveConfig(body: Record<string, unknown>, token: string): Promise<ConfigView> {
  assertBody(body)
  return expectOk(send('/dashboard/config', { method: 'POST', body, token, timeoutMs: 20_000 }))
}

export function saveCrypto(body: Record<string, unknown>, token: string): Promise<ConfigView> {
  assertBody(body)
  return expectOk(
    send('/dashboard/config/crypto', { method: 'POST', body, token, timeoutMs: 20_000 }),
  )
}

export function selectConfig(kind: string, name: string, token: string): Promise<ConfigView> {
  return expectOk(
    send('/dashboard/config/select', {
      method: 'POST',
      body: { kind, name },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function deleteConfig(kind: string, name: string, token: string): Promise<ConfigView> {
  return expectOk(
    send('/dashboard/config/delete', {
      method: 'POST',
      body: { kind, name },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type ConfigTestResult = {
  ok: boolean
  message: string
  ms?: number
}

export async function testConfig(
  body: Record<string, unknown>,
  token: string,
): Promise<ConfigTestResult> {
  assertBody(body)
  const result = await send('/dashboard/config/test', {
    method: 'POST',
    body,
    token,
    timeoutMs: 15_000,
  })
  if (!result.payload) {
    throw new ApiError(errorMessage(result.status, null, result.retryAfter), result.status)
  }
  if (typeof result.payload.message !== 'string') {
    throw new ApiError(
      errorMessage(result.status, result.payload, result.retryAfter),
      result.status,
      result.payload,
    )
  }
  return result.payload as ConfigTestResult
}

export type MemoryBoard = {
  ok: boolean
  never_accessed: number
  staging: { total: number; by_reason: Record<string, number> }
  expired: number
  orphans: { enabled: boolean; count?: number }
  conflicts: number
}

export function loadMemoryBoard(token: string, signal: AbortSignal): Promise<MemoryBoard> {
  return expectOk(send('/dashboard/memory-health', { token, signal, timeoutMs: 120_000 }))
}

export function loadCore(project: string, token: string, signal: AbortSignal): Promise<CoreView> {
  const params = new URLSearchParams()
  params.set('limit', '50')
  if (project) params.set('project', project)
  return expectOk(send(`/dashboard/core?${params}`, { token, signal, timeoutMs: 20_000 }))
}

export function loadSkillDrafts(token: string, signal: AbortSignal): Promise<SkillDraftList> {
  return expectOk(send('/dashboard/skill-drafts', { token, signal, timeoutMs: 20_000 }))
}

export function loadSkillDraft(
  id: string,
  token: string,
  signal: AbortSignal,
): Promise<SkillDraftDetail> {
  return expectOk(
    send(`/dashboard/skill-drafts/${encodeURIComponent(id)}`, { token, signal, timeoutMs: 20_000 }),
  )
}

export function postTool(
  tool: WriteTool,
  body: Record<string, unknown>,
  token: string,
  signal?: AbortSignal,
): Promise<Record<string, unknown>> {
  assertBody(body)
  const slow =
    tool === 'memory_backup' ||
    tool === 'memory_backup_graphiti' ||
    tool === 'memory_backup_qdrant' ||
    tool === 'memory_backup_state' ||
    tool === 'memory_backup_restore' ||
    tool === 'memory_backup_restore_all' ||
    tool === 'memory_restore' ||
    tool === 'memory_export' ||
    tool === 'memory_import' ||
    tool === 'memory_migrate_project' ||
    tool === 'memory_delete_scope' ||
    tool === 'memory_skill_drafts'
  return expectOk(
    send(`/dashboard/tools/${tool}`, {
      method: 'POST',
      body,
      token,
      signal,
      timeoutMs:
        tool === 'memory_backup_qdrant' ||
        tool === 'memory_backup_restore' ||
        tool === 'memory_backup_restore_all'
          ? 900_000
          : slow
            ? 300_000
            : 60_000,
    }),
  )
}

export type InjectionRecord = {
  memory_id: string
  stage: string
  risk: string
  score: number
  model: string
  first_seen_at: string
  last_seen_at: string
  hits: number
}

export type InjectionView = {
  ok: boolean
  enabled: { write: boolean; search: boolean }
  threshold: number
  high: number
  records: InjectionRecord[]
  count: number
}

export function loadInjections(
  token: string,
  signal?: AbortSignal,
  memoryId = '',
): Promise<InjectionView> {
  const params = new URLSearchParams()
  if (memoryId.trim()) params.set('memory_id', memoryId.trim())
  const suffix = params.toString() ? `?${params}` : ''
  return expectOk(send(`/dashboard/injections${suffix}`, { token, signal, timeoutMs: 20_000 }))
}

export function sendInjectionReview(
  memoryId: string,
  token: string,
): Promise<{ ok: boolean; memory_id: string; review_id: number; tool: string }> {
  return expectOk(
    send('/dashboard/injections/review', {
      method: 'POST',
      body: { memory_id: memoryId },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type OnnxModelStats = {
  calls: number
  ok: number
  busy: number
  timeout: number
  error: number
  total_ms: number
  last_ms: number
  max_ms: number
  avg_ms: number
}

export type OnnxWarmup = {
  ok: boolean
  elapsed_ms: number
  at: string
  error: string
} | null

export type OnnxModelStatus = {
  enabled: boolean
  enabled_write?: boolean
  enabled_search?: boolean
  directory: string
  ready: boolean
  loaded: boolean
  model: string
  top_n?: number
  timeout_ms: number
  max_length: number
  threads: number
  threshold?: number
  high?: number
  warmup: OnnxWarmup
  stats: OnnxModelStats
}

export type OnnxEvalHistoryItem = {
  file: string
  meta: Record<string, unknown>
  summary: Record<string, unknown>
}

export type OnnxEvalView = {
  ok: boolean
  kind: 'rerank' | 'injection'
  status: OnnxModelStatus
  directory: string
  has_report: boolean
  latest: Record<string, unknown>
  history: OnnxEvalHistoryItem[]
  running?: boolean
  error?: string
  enabled?: boolean
  interval?: number
  schedule_history?: ScheduleRun[]
  last?: ScheduleRun | null
  text?: string
}

export function loadOnnxEval(
  kind: 'rerank' | 'injection',
  token: string,
  signal?: AbortSignal,
): Promise<OnnxEvalView> {
  const path = kind === 'rerank' ? '/dashboard/rerank-eval' : '/dashboard/injection-eval'
  return expectOk(send(path, { token, signal, timeoutMs: 20_000 }))
}

export function startInjectionEval(token: string): Promise<OnnxEvalView> {
  return expectOk(
    send('/dashboard/injection-eval', {
      method: 'POST',
      body: { action: 'run' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type RewriteModeSummary = {
  queries: number
  recall_at_5: number
  recall_delta: number
  top1: number
  top1_delta: number
  misses: number
  latency_p50_ms: number
  latency_p95_ms: number
  rewrite_fallbacks: number
  abstain_queries: number
  abstain_returned: number
}

export type RewriteEvalResult = {
  id: string
  question: string
  project: string | null
  ok: boolean
  baseline_rank: number
  baseline_ms: number
  modes: Record<string, { ids: string[]; rank: number; ms: number; rewrite_applied: boolean }>
}

export type RewriteEvalView = {
  ok: boolean
  running: boolean
  error: string
  report: string
  meta: Record<string, unknown>
  summary: {
    queries?: number
    baseline?: RewriteModeSummary
    modes?: Record<string, RewriteModeSummary>
  }
  results: RewriteEvalResult[]
  enabled: boolean
  interval: number
  limit: number
  modes: string[]
  directory: string
  has_report: boolean
  reports: OnnxEvalHistoryItem[]
  history: ScheduleRun[]
  last: ScheduleRun | null
  text?: string
  restart_required?: boolean
  apply_error?: string
}

export function loadRewriteEval(token: string, signal?: AbortSignal): Promise<RewriteEvalView> {
  return expectOk(send('/dashboard/rewrite-eval', { token, signal, timeoutMs: 20_000 }))
}

export function startRewriteEval(token: string): Promise<RewriteEvalView> {
  return expectOk(
    send('/dashboard/rewrite-eval', {
      method: 'POST',
      body: { action: 'run' },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export type BriefCompressEvalItem = {
  id: string
  category: string | null
  before_chars: number
  after_chars: number
  ratio: number
  key_tokens: string[]
  key_tokens_kept: string[]
  key_tokens_total: number
  key_tokens_kept_count: number
  key_retention: number
  compressed: boolean
  before: string
  after: string
}

export type BriefCompressEvalView = {
  ok: boolean
  enabled: boolean
  timeout_ms: number
  cache_ttl: number
  has_report: boolean
  meta: Record<string, unknown>
  summary: Record<string, unknown>
  items: BriefCompressEvalItem[]
  reports: OnnxEvalHistoryItem[]
  directory: string
}

export function loadBriefCompressEval(
  token: string,
  signal?: AbortSignal,
): Promise<BriefCompressEvalView> {
  return expectOk(
    send('/dashboard/brief-compress-eval', { token, signal, timeoutMs: 20_000 }),
  )
}

export type ScopedToken = {
  id: string
  role: string
  scope: string
  project: string
  label: string
  expires_at: string
  grace_until: string
  revoked_at: string
  rotated_to: string
  created_at: string
}

export type ScopedTokenList = {
  ok: boolean
  count: number
  tokens: ScopedToken[]
}

export type ScopedTokenIssued = {
  ok: boolean
  id: string
  token: string
  role: string
  scope: string
  project: string
  label: string
  expires_at: string
  previous_id?: string
  grace_until?: string
}

export function loadScopedTokens(token: string, signal: AbortSignal): Promise<ScopedTokenList> {
  return expectOk(send('/dashboard/tokens', { token, signal, timeoutMs: 20_000 }))
}

export function createScopedToken(
  body: {
    role: string
    scope: string
    project?: string
    expires_at?: string
    label?: string
  },
  token: string,
): Promise<ScopedTokenIssued> {
  return expectOk(
    send('/dashboard/tokens', { method: 'POST', body, token, timeoutMs: 20_000 }),
  )
}

export function rotateScopedToken(
  tokenId: string,
  graceHours: number,
  token: string,
): Promise<ScopedTokenIssued> {
  return expectOk(
    send('/dashboard/tokens/rotate', {
      method: 'POST',
      body: { token_id: tokenId, grace_hours: graceHours },
      token,
      timeoutMs: 20_000,
    }),
  )
}

export function revokeScopedToken(
  tokenId: string,
  token: string,
): Promise<{ ok: boolean; id: string; revoked: boolean }> {
  return expectOk(
    send('/dashboard/tokens/revoke', {
      method: 'POST',
      body: { token_id: tokenId },
      token,
      timeoutMs: 20_000,
    }),
  )
}

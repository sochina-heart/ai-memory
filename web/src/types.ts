export type ToolStat = {
  total: number
  ok: number
  failed: number
}

export type ActivityEvent = {
  at: string
  tool: string
  ok: boolean
  detail: string
  elapsed_ms?: number
  scope?: string
  project?: string
  project_kind?: string
  category?: string
  mode?: string
  error?: string
  count?: number
  added?: number
  deduped?: number
  redacted?: boolean
  redactions?: Record<string, number>
}

export type Pagination = {
  page: number
  page_size: number
  total: number
  total_pages: number
  has_prev: boolean
  has_next: boolean
}

export type DayReport = {
  day: string
  days: string[]
  tools: string[]
  hours: number[]
  summary: {
    total: number
    ok: number
    failed: number
    by_tool: Record<string, ToolStat>
    failures: Record<string, number>
    redacted?: number
    redaction_kinds?: Record<string, number>
  }
  events: ActivityEvent[]
  pagination: Pagination
  truncated: boolean
}

export type ClientNode = {
  node_id: string
  cli_version: string
  latest_version: string | null
  outdated: boolean | null
  last_seen_at: string
  expired: boolean
  online: boolean
}

export type ClientNodesView = {
  ok: boolean
  nodes: ClientNode[]
  pagination: Pagination
  latest_version: string | null
  expire_days: number
}

export type MemoryItem = {
  id: string
  memory?: string
  score?: number | null
  scope?: string | null
  project?: string | null
  category?: string | null
  tags?: string[]
  source?: string | null
  created_at?: string | null
  updated_at?: string | null
  expiration_date?: string | null
  supersedes?: string | null
  superseded_by?: string | null
  invalid_at?: string | null
  valid_from?: string | null
  valid_to?: string | null
  last_accessed_at?: string | null
  kind?: string | null
  episode_id?: string | null
  storage_tier?: string | null
  sensitivity?: string | null
  access_count?: number | null
  cite_count?: number | null
  reject_count?: number | null
  provenance_writer?: string | null
  provenance_method?: string | null
  provenance_confidence?: number | null
  provenance_ref?: string | null
  provenance_scope?: string | null
  core?: boolean
  slot?: string | null
  protected?: boolean | string | null
  active?: boolean
  sources?: string[]
  reason?: string | null
  explain?: HitExplain
}

export type HitExplain = {
  dense?: number
  bm25?: number
  graph?: number
  rrf?: number | null
  access_factor?: number | null
  quality_factor?: number | null
  cite_factor?: number | null
  layer?: number | null
  score?: number | null
}

export type SearchExplain = {
  trial?: boolean
  weights?: {
    rrf_k?: number
    dense?: number
    bm25?: number
    graph?: number
    mmr_lambda?: number
    abstain_cosine_min?: number
  }
  abstain?: {
    floor?: number
    page_best?: number | null
    reason?: string | null
  }
  mmr_dropped?: string[]
}

export type MemoryList = {
  ok?: boolean
  error?: string
  elapsed_ms?: number
  project?: string | null
  count?: number
  total?: number
  offset?: number
  results?: MemoryItem[]
  category?: string
}

export type DedupeCandidate = {
  id: number
  created_at: string
  updated_at: string
  scope_id: string
  project: string
  left_id: string
  right_id: string
  suggested_keep: string
  cosine: number
  relation: 'near' | 'contains' | string
  status: 'pending' | 'merged' | 'dismissed' | string
}

export type DedupeScan = {
  running: boolean
  dry_run: boolean
  examined: number
  failures: number
  pairs: number
  stored: number
  report: string
  error: string
  truncated: boolean
  can_store: boolean
  project: string
}

export type DedupeSuggestion = {
  candidate_id?: number
  action: 'merge' | 'dismiss' | 'review' | string
  keep_id?: string | null
  reason?: string
  elapsed_ms?: number
  error?: string
}

export type DedupeReviewRun = {
  at: string
  ok: boolean
  text: string
  stats?: Record<string, unknown>
}

export type DedupePreReview = {
  running: boolean
  error?: string
  report?: string
  enabled?: boolean
  interval?: number
  history?: DedupeReviewRun[]
  meta?: {
    ran_at?: string
    pending?: number
    reviewed?: number
    merge?: number
    dismiss?: number
    review?: number
    failed?: number
    model?: string
    elapsed_ms?: number
  }
  suggestions?: Record<string, DedupeSuggestion>
}

export type DedupeList = {
  ok?: boolean
  records: DedupeCandidate[]
  pagination: Pagination
  scan?: DedupeScan
  pre_review?: DedupePreReview
}

export type RetentionSettings = {
  enabled: boolean
  interval_hours: number
  orphan_days: number
  last_run: string
}

export type RetentionRule = {
  id: number
  created_at: string
  updated_at: string
  project: string
  scope_id: string
  category: string
  ttl_days: number
}

export type RetentionCandidate = {
  id: string
  excerpt: string
  project: string
  scope_id: string
  category: string
  reason: 'ttl' | 'orphan' | 'expired' | string
  action: 'invalidate' | 'listed' | string
  rule_id: number | null
  age_days: number | null
}

export type RetentionPass = {
  ok?: boolean
  dry_run?: boolean
  examined?: number
  truncated?: boolean
  counts?: Record<string, number>
  invalidated?: number
  failed?: number
  candidates?: RetentionCandidate[]
  error?: string
}

export type MemoryDetail = {
  ok?: boolean
  error?: string
  elapsed_ms?: number
  found?: boolean
  active?: boolean
  memory?: MemoryItem
  versions?: MemoryItem[]
  active_id?: string
  version_prev?: string
  version_next?: string
}

export type SkillDraftRecord = {
  id: string
  source_id: string
  source_ids?: string[]
  source_count?: number
  confirmed: boolean
  excerpt: string
  updated_at: string
}

export type SkillDraftList = {
  ok?: boolean
  count: number
  records: SkillDraftRecord[]
}

export type SkillDraftDetail = SkillDraftRecord & {
  ok?: boolean
  text: string
}

export type EntityAlias = { alias: string; canonical: string; updated_at: string }
export type EntityMerge = {
  id: number
  created_at: string
  source_uuid: string
  target_uuid: string
  source_name: string
  target_name: string
  facts: string[]
}
export type EntityOrphan = { uuid: string; name: string }
export type EntityAudit = {
  id: number
  created_at: string
  action: string
  alias: string
  canonical: string
  detail: string
}
export type EntityAdmin = {
  ok?: boolean
  note?: string
  aliases: EntityAlias[]
  merges: EntityMerge[]
  orphans: EntityOrphan[]
  audits?: EntityAudit[]
}

export type TimelineVersion = {
  id: string
  excerpt?: string
  created_at?: string | null
  valid_from?: string | null
  valid_to?: string | null
  invalid_at?: string | null
  supersedes?: string | null
  superseded_by?: string | null
  category?: string | null
  scope?: string | null
  active?: boolean
}

export type TimelineChain = {
  id: string
  active_id?: string | null
  versions: TimelineVersion[]
}

export type TimelineResponse = {
  ok?: boolean
  error?: string
  project?: string | null
  entity?: string
  as_of?: string | null
  scanned?: number
  truncated?: boolean
  total?: number
  count?: number
  earliest?: string | null
  latest?: string | null
  note?: string
  chains?: TimelineChain[]
}

export type SearchResponse = {
  ok?: boolean
  error?: string
  elapsed_ms?: number
  view?: 'search' | 'brief' | 'graph'
  query?: string
  mode?: string
  project?: string | null
  count?: number
  total?: number
  offset?: number
  note?: string
  results?: MemoryItem[]
  related?: MemoryItem[]
  core?: MemoryItem[]
  memories?: MemoryItem[]
  category?: string
  explain?: SearchExplain
}

export type CoreView = {
  ok?: boolean
  error?: string
  elapsed_ms?: number
  scope?: string
  project?: string | null
  slots?: {
    who?: MemoryItem | null
    where?: MemoryItem | null
    task?: MemoryItem | null
  }
  limits?: {
    who?: number
    where?: number
    task?: number
  }
  history?: MemoryItem[]
}

export type HealthView = {
  ok?: boolean
  error?: string
  elapsed_ms?: number
  collection?: string
  embed_model?: string
  embed_dims?: number
  vector_store?: string
  qdrant_host?: string
  qdrant_port?: number
  hybrid_enabled?: boolean
  neo4j?: boolean
  neo4j_connected?: boolean
  distill_queue?: string
  available?: boolean
  missing?: string[]
  backup?: string
  backup_at?: string | null
  backup_last_ok?: string | null
}

export type Summary = {
  ok?: boolean
  error?: string
  health?: HealthView
  activity?: {
    day: string
    summary: DayReport['summary']
    truncated?: boolean
  }
}

export type BackupRecord = {
  id: number
  started_at: string
  finished_at: string
  reason: string
  ok: boolean
  target: string
  name: string
  bytes: number
  count: number
  error: string
}

export type BackupDetail = BackupRecord & {
  local: string
  remote: string
}

export type BackupHistory = {
  ok: boolean
  records: BackupRecord[]
  pagination: Pagination
}

export type BackupDetailView = {
  ok: boolean
  record: BackupDetail
}

export type DocIngestStatus = 'queued' | 'running' | 'done' | 'failed'

export type DocIngestRecord = {
  id: number
  started_at: string
  finished_at: string
  ok: boolean
  status?: DocIngestStatus
  pending?: number
  strategy: string
  doc_dir: string
  project: string
  profile?: string
  trigger?: string
  files: number
  added: number
  updated: number
  skipped: number
  deleted: number
  rejected: number
  error: string
}

export type DocIngestItem = {
  id: number
  document_path: string
  ref: string
  action: string
  memory_id: string
  redacted: boolean
  error: string
}

export type DocIngestDetail = DocIngestRecord & {
  items: DocIngestItem[]
}

export type DocIngestHistory = {
  ok: boolean
  records: DocIngestRecord[]
  pagination: Pagination
}

export type DocIngestDetailView = {
  ok: boolean
  record: DocIngestDetail
}

export type ReviewStatus = 'pending' | 'accepted' | 'rejected'

export type ReviewTool =
  | 'distill'
  | 'evolve'
  | 'summary'
  | 'absorb'
  | 'injection'
  | 'gap_cluster'
  | 'pii'
  | 'fact_audit'
  | 'cross_scope'

export type ReviewRecord = {
  id: number
  created_at: string
  updated_at: string
  tool: string
  memory_id: string
  status: string
  scope_id: string
  project: string
  enters_search: boolean
}

export type ReviewList = {
  ok: boolean
  records: ReviewRecord[]
  pagination: Pagination
}

export type ReviewDecision = {
  ok: boolean
  memory_id: string
  status: ReviewStatus
  unchanged?: boolean
  verdict?: string
  /** 采纳隐私建议后写入的敏感度。 */
  sensitivity?: string
  applied?: boolean
  /** 记忆本身已不在库里，只改了队列状态（只可能是驳回）。 */
  gone?: boolean
}

/** 批量审核结果：HTTP 成功只代表请求被处理，逐条结果在 results 里。 */
export type ReviewBatchDecision = {
  ok: boolean
  dry_run?: boolean
  decision?: string
  count?: number
  total?: number
  succeeded?: number
  skipped?: number
  failed?: number
  items?: {
    memory_id: string
    ok: boolean
    status?: string
    target?: string
    unchanged?: boolean
    error?: string
  }[]
  results?: {
    memory_id: string
    ok: boolean
    changed?: boolean
    status?: ReviewStatus
    unchanged?: boolean
    gone?: boolean
    verdict?: string
    error?: string
  }[]
}

export type ReviewArchiveRecord = ReviewRecord & {
  review_id: number
  archived_at: string
  reason: string
}

export type ReviewArchiveList = {
  ok: boolean
  records: ReviewArchiveRecord[]
  pagination: Pagination
}

export type ReviewRestore = {
  ok: boolean
  archive_id: number
  status: ReviewStatus
}

export type ReviewForget = {
  ok: boolean
  archive_id: number
}

export type DictItem = {
  id: number
  value: string
  label: string
  default_label: string
  sort_order: number
  enabled: boolean
  active: boolean
  builtin: boolean
}

export type DictType = {
  code: string
  name: string
  description: string
  sort_order: number
  items: DictItem[]
}

export type ProjectInfo = {
  project: string
  count: number
}

export type ProjectsView = {
  ok: boolean
  projects: ProjectInfo[]
}

export type DictionaryView = {
  ok: boolean
  types: DictType[]
}

export type DictionaryItemView = {
  ok: boolean
  item: DictItem
}

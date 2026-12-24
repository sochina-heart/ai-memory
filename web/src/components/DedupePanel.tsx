import { useEffect, useState } from 'react'
import {
  decideDedupe,
  errorText,
  getMemory,
  isAbort,
  loadDedupeCandidates,
} from '../api.ts'
import { Banner, FlashBanner } from './Banner.tsx'
import { Pager } from './Pager.tsx'
import { Button } from './ui/Button.tsx'
import { Modal } from './ui/Modal.tsx'
import { Select } from './ui/Select.tsx'
import { Tag } from './ui/Tag.tsx'
import { PAGE_SIZE_DEFAULT } from '../constants.ts'
import { formatStamp } from '../format.ts'
import { useSession } from '../session.tsx'
import type {
  DedupeCandidate,
  DedupePreReview,
  DedupeScan,
  DedupeSuggestion,
  MemoryItem,
} from '../types.ts'

const STATUSES = [
  { value: 'pending', label: '待处理' },
  { value: 'merged', label: '已合并' },
  { value: 'dismissed', label: '已驳回' },
  { value: '', label: '全部' },
]

const POLL_MS = 2_000

const EMPTY_SCAN: DedupeScan = {
  running: false,
  dry_run: true,
  examined: 0,
  failures: 0,
  pairs: 0,
  stored: 0,
  report: '',
  error: '',
  truncated: false,
  can_store: false,
  project: '',
}

const EMPTY_PRE_REVIEW: DedupePreReview = {
  running: false,
  error: '',
  report: '',
  enabled: false,
  interval: 0,
  history: [],
  meta: {},
  suggestions: {},
}

function durationText(seconds: number | undefined): string {
  if (!seconds || !Number.isFinite(seconds) || seconds <= 0) return '—'
  if (seconds < 3600) return `${Math.max(1, Math.round(seconds / 60))} 分钟`
  if (seconds < 86400) return `${Math.round(seconds / 3600)} 小时`
  return `${Math.round(seconds / 86400)} 天`
}

function relationLabel(value: string): string {
  if (value === 'contains') return '一句包含另一句'
  if (value === 'near') return '近重'
  return value || '未知关系'
}

function layerLabel(memory: MemoryItem | undefined): string {
  if (!memory) return ''
  if (memory.core) {
    const slot = memory.slot === 'where' || memory.slot === 'task' ? memory.slot : 'who'
    return `核心/${slot}`
  }
  if (memory.source === 'daily_summary' || memory.category === 'summary') return '日终摘要'
  if (memory.source === 'distilled_fact') return '蒸馏事实'
  if (memory.source === 'document') return '文档'
  if (memory.source === 'topic_card') return '主题卡'
  return memory.category || memory.source || ''
}

function locked(memory: MemoryItem | undefined): boolean {
  return Boolean(memory?.core || memory?.protected)
}

function chainText(memory: MemoryItem | undefined): string {
  if (!memory) return ''
  const parts: string[] = []
  if (memory.supersedes) parts.push(`取代 ${memory.supersedes}`)
  if (memory.superseded_by) parts.push(`被 ${memory.superseded_by} 取代`)
  if (memory.invalid_at) parts.push(`失效于 ${formatStamp(memory.invalid_at)}`)
  return parts.join('，')
}

function scanText(scan: DedupeScan): string {
  if (scan.running) return '正在扫描存量近重，只出报告，不改记忆。'
  if (scan.error) return scan.error
  if (!scan.examined && !scan.pairs && !scan.report) {
    return '还没有扫过存量。先出报告，确认后再写入候选表。'
  }
  const parts = [
    `扫描 ${scan.examined} 条`,
    `失败 ${scan.failures} 次`,
    `候选 ${scan.pairs} 对`,
  ]
  if (scan.truncated) parts.push('没有扫完整库')
  if (scan.dry_run) parts.push('只出了报告')
  else if (scan.stored) parts.push(`写入 ${scan.stored} 对`)
  return parts.join('，') + '。'
}

function preReviewText(view: DedupePreReview): string {
  if (view.running) return '正在 AI 预审待处理候选，只生成建议，不会自动合并。'
  if (view.error) return view.error
  const meta = view.meta
  if (!meta?.ran_at) return '还没有 AI 预审建议。运行后只生成建议，仍需人工确认合并。'
  const parts = [
    `建议合并 ${meta.merge ?? 0}`,
    `建议忽略 ${meta.dismiss ?? 0}`,
    `需人工 ${meta.review ?? 0}`,
  ]
  if (meta.failed) parts.push(`失败 ${meta.failed}`)
  const model = meta.model ? ` · 模型 ${meta.model}` : ''
  return `${formatStamp(meta.ran_at)} · ${parts.join(' · ')}${model}。`
}

function suggestionText(row: DedupeCandidate, suggestion: DedupeSuggestion): string {
  const reason = suggestion.reason ? ` — ${suggestion.reason}` : ''
  if (suggestion.action === 'merge') {
    const side =
      suggestion.keep_id === row.left_id
        ? '保留左侧'
        : suggestion.keep_id === row.right_id
          ? '保留右侧'
          : '合并'
    return `AI 建议合并：${side}${reason}`
  }
  if (suggestion.action === 'dismiss') return `AI 建议忽略${reason}`
  return `AI 需人工确认${reason}`
}

function Side({
  title,
  memoryId,
  memory,
  missing,
  suggested,
  pending,
  busy,
  dropBlocked,
  onKeep,
}: {
  title: string
  memoryId: string
  memory: MemoryItem | undefined
  missing: boolean
  suggested: boolean
  pending: boolean
  busy: boolean
  dropBlocked: boolean
  onKeep: () => void
}) {
  const chain = chainText(memory)
  const layer = layerLabel(memory)
  return (
    <div className={suggested ? 'dedupe-side is-suggested' : 'dedupe-side'}>
      <div className="dedupe-side-head">
        <span className="dedupe-side-title">{title}</span>
        <div className="dedupe-side-tags">
          {layer ? <Tag>{layer}</Tag> : null}
          {memory?.protected ? <Tag tone="warning">受保护</Tag> : null}
          {suggested ? <Tag tone="success">建议保留</Tag> : null}
        </div>
      </div>
      <p className="dedupe-text">
        {missing ? '这条记忆已经不在库里。' : memory?.memory || '正在读取正文…'}
      </p>
      <div className="dedupe-side-meta">
        {chain ? <p className="help">{chain}</p> : null}
        <p className="mono scope">{memoryId}</p>
      </div>
      {pending ? (
        <div className="dedupe-side-foot">
          {dropBlocked ? (
            <p className="help">另一条是核心槽或受保护记忆，不能合并掉。</p>
          ) : null}
          <Button
            size="sm"
            variant={suggested ? 'primary' : 'default'}
            disabled={busy || missing || dropBlocked}
            onClick={onKeep}
          >
            保留这条
          </Button>
        </div>
      ) : null}
    </div>
  )
}

/** Near-duplicate pairs. Merge hides one id; dismiss leaves both. */
export function DedupePanel() {
  const { token } = useSession()
  const [status, setStatus] = useState('pending')
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(PAGE_SIZE_DEFAULT)
  const [records, setRecords] = useState<DedupeCandidate[] | null>(null)
  const [pagination, setPagination] = useState({
    page: 1,
    total_pages: 1,
    total: 0,
    page_size: PAGE_SIZE_DEFAULT,
    has_prev: false,
    has_next: false,
  })
  const [scan, setScan] = useState<DedupeScan>(EMPTY_SCAN)
  const [preReview, setPreReview] = useState<DedupePreReview>(EMPTY_PRE_REVIEW)
  const [preReviewBusy, setPreReviewBusy] = useState(false)
  const [logsOpen, setLogsOpen] = useState(false)
  const [memories, setMemories] = useState<Record<string, MemoryItem | null>>({})
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [busyId, setBusyId] = useState<number | null>(null)
  const [scanBusy, setScanBusy] = useState(false)
  const [reloadKey, setReloadKey] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    if (!scan.running) setLoading(true)
    setError(null)
    loadDedupeCandidates(page, pageSize, status, token, controller.signal)
      .then((view) => {
        setRecords(view.records)
        setPagination(view.pagination)
        if (view.scan) setScan(view.scan)
        if (view.pre_review) setPreReview(view.pre_review)
        setLoading(false)
      })
      .catch((reason) => {
        if (isAbort(reason)) return
        setError(errorText(reason))
        setRecords([])
        setLoading(false)
      })
    return () => controller.abort()
  }, [page, pageSize, status, token, reloadKey, scan.running, preReview.running])

  useEffect(() => {
    if (!scan.running && !preReview.running) return
    const timer = window.setInterval(() => {
      setReloadKey((value) => value + 1)
    }, POLL_MS)
    return () => window.clearInterval(timer)
  }, [scan.running, preReview.running])

  useEffect(() => {
    if (!records || records.length === 0) return
    const controller = new AbortController()
    const ids = [...new Set(records.flatMap((row) => [row.left_id, row.right_id]))]
    Promise.all(
      ids.map(async (id) => {
        try {
          const detail = await getMemory(id, token, controller.signal)
          return [id, detail.found === false ? null : detail.memory ?? null] as const
        } catch (reason) {
          if (isAbort(reason)) return null
          return [id, null] as const
        }
      }),
    ).then((rows) => {
      if (controller.signal.aborted) return
      const next: Record<string, MemoryItem | null> = {}
      for (const row of rows) {
        if (row) next[row[0]] = row[1]
      }
      setMemories(next)
    })
    return () => controller.abort()
  }, [records, token])

  async function startScan() {
    setScanBusy(true)
    setError(null)
    try {
      const result = await decideDedupe({ action: 'scan' }, token)
      if (result.scan) setScan(result.scan)
      setNotice('已开始扫描。报告出来之前不会写入候选，也不会隐藏记忆。')
      setReloadKey((value) => value + 1)
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setScanBusy(false)
    }
  }

  async function storeScan() {
    setScanBusy(true)
    setError(null)
    try {
      const result = await decideDedupe({ action: 'store' }, token)
      if (result.scan) setScan(result.scan)
      setNotice(`已写入 ${result.stored ?? 0} 对待审。合并之前两条都还在检索里。`)
      setStatus('pending')
      setPage(1)
      setReloadKey((value) => value + 1)
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setScanBusy(false)
    }
  }

  async function startPreReview() {
    setPreReviewBusy(true)
    setError(null)
    try {
      const result = await decideDedupe({ action: 'pre_review' }, token)
      if (result.pre_review) setPreReview(result.pre_review)
      setNotice('AI 预审已开始，只生成建议，不会自动合并或隐藏记忆。')
      setReloadKey((value) => value + 1)
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setPreReviewBusy(false)
    }
  }

  async function keep(row: DedupeCandidate, keepId: string) {
    setBusyId(row.id)
    setError(null)
    try {
      await decideDedupe({ id: row.id, action: 'merge', keep_id: keepId }, token)
      setNotice('已保留所选的一条，另一条标记为失效。')
      setReloadKey((value) => value + 1)
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusyId(null)
    }
  }

  async function dismiss(row: DedupeCandidate) {
    setBusyId(row.id)
    setError(null)
    try {
      await decideDedupe({ id: row.id, action: 'dismiss' }, token)
      setNotice('已标成不是重复，两条记忆都还在。')
      setReloadKey((value) => value + 1)
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusyId(null)
    }
  }

  const scanning = scan.running || scanBusy

  return (
    <section className="config-block">
      {error ? <Banner tone="bad" text={error} onClose={() => setError(null)} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <div className="dedupe-toolbar">
        <section className="dedupe-tool-card">
          <div className="dedupe-tool-head">
            <span className="dedupe-tool-dot" />
            <h2>存量扫描</h2>
            <Tag tone={scan.running ? 'warning' : scan.error ? 'danger' : scan.report ? 'success' : 'info'}>
              {scan.running ? '进行中' : scan.error ? '异常' : scan.report ? '已出报告' : '未扫描'}
            </Tag>
          </div>
          <div className="dedupe-tool-body">
            <p className="dedupe-tool-summary">{scanText(scan)}</p>
            {scan.report ? <p className="mono scope dedupe-tool-report">{scan.report}</p> : null}
          </div>
          <div className="dedupe-tool-actions">
            <Button size="sm" variant="primary" disabled={scanning} onClick={() => void startScan()}>
              扫描存量
            </Button>
            <Button size="sm" disabled={scanning || !scan.can_store} onClick={() => void storeScan()}>
              写入候选表
            </Button>
          </div>
        </section>
        <section className="dedupe-tool-card">
          <div className="dedupe-tool-head">
            <span className="dedupe-tool-dot is-accent" />
            <h2>AI 预审</h2>
            <Tag tone={preReview.running ? 'warning' : preReview.error ? 'danger' : preReview.meta?.ran_at ? 'success' : 'info'}>
              {preReview.running ? '进行中' : preReview.error ? '异常' : preReview.meta?.ran_at ? '有建议' : '未运行'}
            </Tag>
          </div>
          <div className="dedupe-tool-body">
            <p className="dedupe-tool-summary">{preReviewText(preReview)}</p>
            <p className="muted-hint">
              定时：{preReview.enabled ? '开' : '关'}
              {preReview.enabled ? ` · 每 ${durationText(preReview.interval)}` : ''} · 在「定时任务 → 近重
              AI 预审」修改开关和频率，只生成建议，不自动合并。
            </p>
            {preReview.report ? <p className="mono scope dedupe-tool-report">{preReview.report}</p> : null}
          </div>
          <div className="dedupe-tool-actions">
            <Button
              size="sm"
              disabled={preReview.running || preReviewBusy}
              onClick={() => void startPreReview()}
            >
              运行预审
            </Button>
            <Button size="sm" onClick={() => setLogsOpen(true)}>
              预审记录
            </Button>
          </div>
        </section>
      </div>
      <div className="dedupe-control-bar">
        <div className="fields review-filters">
          <label>
            状态
            <Select
              value={status}
              ariaLabel="候选状态"
              onChange={(next) => {
                setStatus(next)
                setPage(1)
              }}
              options={STATUSES}
            />
          </label>
        </div>
        <p className="help">合并只把没被选中的那条标成失效，不从库里删掉。受保护的记忆和核心槽不能被合并掉。定时任务「存量近重」默认每天扫一次并写入候选，不自动合并。</p>
      </div>
      {!records || records.length === 0 ? (
        <p className="empty">
          {loading ? '正在读取…' : error ? '读取失败。' : '没有候选对。先扫描存量，确认报告后再写入候选表。'}
        </p>
      ) : (
        <div className="dedupe-list">
          {records.map((row) => {
            const pending = row.status === 'pending'
            const busy = busyId === row.id
            const left = memories[row.left_id] ?? undefined
            const right = memories[row.right_id] ?? undefined
            const suggestion =
              pending && preReview.suggestions ? preReview.suggestions[String(row.id)] : undefined
            const adviceTone =
              suggestion?.action === 'merge'
                ? 'merge'
                : suggestion?.action === 'dismiss'
                  ? 'dismiss'
                  : 'review'
            return (
              <article key={row.id} className="dedupe-pair">
                <header className="dedupe-pair-head">
                  <div className="dedupe-pair-main">
                    <Tag tone={row.relation === 'contains' ? 'warning' : 'info'}>{relationLabel(row.relation)}</Tag>
                    <span className="dedupe-score" title="余弦相似度">
                      相似度 <strong>{row.cosine.toFixed(2)}</strong>
                    </span>
                    <span className="dedupe-pair-project">{row.project || '全局'}</span>
                  </div>
                  <div className="dedupe-pair-meta">
                    <span className="mono scope">{row.user_id || '—'}</span>
                    <span>{formatStamp(row.updated_at)}</span>
                  </div>
                </header>
                {suggestion ? (
                  <div className={`dedupe-advice is-${adviceTone}`}>
                    <span className="dedupe-advice-label">AI 建议</span>
                    <span>{suggestionText(row, suggestion)}</span>
                  </div>
                ) : null}
                <div className="dedupe-sides">
                  <Side
                    title="左侧"
                    memoryId={row.left_id}
                    memory={left}
                    missing={memories[row.left_id] === null}
                    suggested={row.suggested_keep === row.left_id}
                    pending={pending}
                    busy={busy}
                    dropBlocked={locked(right)}
                    onKeep={() => void keep(row, row.left_id)}
                  />
                  <Side
                    title="右侧"
                    memoryId={row.right_id}
                    memory={right}
                    missing={memories[row.right_id] === null}
                    suggested={row.suggested_keep === row.right_id}
                    pending={pending}
                    busy={busy}
                    dropBlocked={locked(left)}
                    onKeep={() => void keep(row, row.right_id)}
                  />
                </div>
                <footer className="dedupe-pair-foot">
                  {pending ? (
                    <Button size="sm" disabled={busy} onClick={() => void dismiss(row)}>
                      不是重复
                    </Button>
                  ) : (
                    <p className="help">{row.status === 'merged' ? '已经合并。' : '已经驳回。'}</p>
                  )}
                </footer>
              </article>
            )
          })}
        </div>
      )}
      <Pager
        page={pagination.page}
        pages={pagination.total_pages}
        total={pagination.total}
        pageSize={pagination.page_size}
        hasPrev={pagination.has_prev}
        hasNext={pagination.has_next}
        loading={loading}
        onPrev={() => setPage(Math.max(1, pagination.page - 1))}
        onNext={() => setPage(pagination.page + 1)}
        onPage={setPage}
        onPageSize={(size) => {
          setPageSize(size)
          setPage(1)
        }}
      />
      {logsOpen ? (
        <Modal wide title="预审记录" onClose={() => setLogsOpen(false)}>
          <div className="dialog-body">
            {preReview.meta?.ran_at ? (
              <p className="help">
                最近一次：{formatStamp(preReview.meta.ran_at)}
                {preReview.meta.model ? ` · 模型 ${preReview.meta.model}` : ''}
                {preReview.meta.elapsed_ms !== undefined
                  ? ` · ${preReview.meta.elapsed_ms} ms`
                  : ''}
              </p>
            ) : null}
            {preReview.report ? <p className="mono scope">{preReview.report}</p> : null}
            {(preReview.history ?? []).length === 0 ? (
              <p className="empty">还没有预审记录。</p>
            ) : (
              <ul className="schedule-history">
                {(preReview.history ?? []).map((run) => {
                  const stats = run.stats ?? {}
                  const model = typeof stats.model === 'string' ? stats.model : ''
                  const report = typeof stats.report === 'string' ? stats.report : ''
                  return (
                    <li key={`${run.at}-${run.text}`}>
                      <span className="schedule-history-time">{formatStamp(run.at)}</span>
                      <span className={run.ok ? '' : 'schedule-failed'}>{run.text}</span>
                      {model || report ? (
                        <span className="help">
                          {model ? `模型 ${model}` : ''}
                          {model && report ? ' · ' : ''}
                          {report}
                        </span>
                      ) : null}
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        </Modal>
      ) : null}
    </section>
  )
}

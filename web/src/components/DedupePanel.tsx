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
import { Select } from './ui/Select.tsx'
import { Tag } from './ui/Tag.tsx'
import { PAGE_SIZE_DEFAULT } from '../constants.ts'
import { formatStamp } from '../format.ts'
import { useSession } from '../session.tsx'
import type { DedupeCandidate, MemoryItem } from '../types.ts'

const STATUSES = [
  { value: 'pending', label: '待处理' },
  { value: 'merged', label: '已合并' },
  { value: 'dismissed', label: '已驳回' },
  { value: '', label: '全部' },
]

function relationLabel(value: string): string {
  if (value === 'contains') return '一句包含另一句'
  if (value === 'near') return '近重'
  return value || '未知关系'
}

function chainText(memory: MemoryItem | undefined): string {
  if (!memory) return ''
  const parts: string[] = []
  if (memory.supersedes) parts.push(`取代 ${memory.supersedes}`)
  if (memory.superseded_by) parts.push(`被 ${memory.superseded_by} 取代`)
  if (memory.invalid_at) parts.push(`失效于 ${formatStamp(memory.invalid_at)}`)
  return parts.join('，')
}

function Side({
  title,
  memoryId,
  memory,
  missing,
  suggested,
  pending,
  busy,
  onKeep,
}: {
  title: string
  memoryId: string
  memory: MemoryItem | undefined
  missing: boolean
  suggested: boolean
  pending: boolean
  busy: boolean
  onKeep: () => void
}) {
  const chain = chainText(memory)
  return (
    <div className={suggested ? 'dedupe-side is-suggested' : 'dedupe-side'}>
      <div className="dedupe-side-head">
        <span>{title}</span>
        {suggested ? <Tag tone="success">建议保留</Tag> : null}
      </div>
      <p className="dedupe-text">
        {missing ? '这条记忆已经不在库里。' : memory?.memory || '正在读取正文…'}
      </p>
      {chain ? <p className="help">{chain}</p> : null}
      <p className="mono scope">{memoryId}</p>
      {pending ? (
        <Button size="sm" variant={suggested ? 'primary' : 'default'} disabled={busy || missing} onClick={onKeep}>
          保留这条
        </Button>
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
  const [memories, setMemories] = useState<Record<string, MemoryItem | null>>({})
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [busyId, setBusyId] = useState<number | null>(null)
  const [reloadKey, setReloadKey] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setError(null)
    loadDedupeCandidates(page, pageSize, status, token, controller.signal)
      .then((view) => {
        setRecords(view.records)
        setPagination(view.pagination)
        setLoading(false)
      })
      .catch((reason) => {
        if (isAbort(reason)) return
        setError(errorText(reason))
        setRecords([])
        setLoading(false)
      })
    return () => controller.abort()
  }, [page, pageSize, status, token, reloadKey])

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

  return (
    <section className="config-block">
      {error ? <Banner tone="bad" text={error} onClose={() => setError(null)} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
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
      <p className="help">合并只把没被选中的那条标成失效，不从库里删掉。受保护的记忆和核心槽不能被合并掉。</p>
      {!records || records.length === 0 ? (
        <p className="empty">{loading ? '正在读取…' : error ? '读取失败。' : '没有候选对。'}</p>
      ) : (
        <div className="dedupe-list">
          {records.map((row) => {
            const pending = row.status === 'pending'
            const busy = busyId === row.id
            return (
              <article key={row.id} className="dedupe-pair">
                <header className="dedupe-pair-head">
                  <Tag tone={row.relation === 'contains' ? 'warning' : 'info'}>{relationLabel(row.relation)}</Tag>
                  <span>相似度 {row.cosine.toFixed(2)}</span>
                  <span>{row.project || '全局'}</span>
                  <span className="mono scope">{row.user_id || '—'}</span>
                  <span>{formatStamp(row.updated_at)}</span>
                </header>
                <div className="dedupe-sides">
                  <Side
                    title="左侧"
                    memoryId={row.left_id}
                    memory={memories[row.left_id] ?? undefined}
                    missing={memories[row.left_id] === null}
                    suggested={row.suggested_keep === row.left_id}
                    pending={pending}
                    busy={busy}
                    onKeep={() => void keep(row, row.left_id)}
                  />
                  <Side
                    title="右侧"
                    memoryId={row.right_id}
                    memory={memories[row.right_id] ?? undefined}
                    missing={memories[row.right_id] === null}
                    suggested={row.suggested_keep === row.right_id}
                    pending={pending}
                    busy={busy}
                    onKeep={() => void keep(row, row.right_id)}
                  />
                </div>
                {pending ? (
                  <div className="row-actions">
                    <Button size="sm" disabled={busy} onClick={() => void dismiss(row)}>
                      不是重复
                    </Button>
                  </div>
                ) : (
                  <p className="help">{row.status === 'merged' ? '已经合并。' : '已经驳回。'}</p>
                )}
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
    </section>
  )
}

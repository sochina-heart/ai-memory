import { useCallback, useEffect, useRef, useState } from 'react'
import { errorText, isAbort, loadDocIngest, loadDocIngests } from '../api.ts'
import { Banner } from '../components/Banner.tsx'
import { Pager, useLocalPagination } from '../components/Pager.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Modal } from '../components/ui/Modal.tsx'
import { SearchInput } from '../components/ui/SearchInput.tsx'
import { Select } from '../components/ui/Select.tsx'
import { Tag, type TagTone } from '../components/ui/Tag.tsx'
import { PAGE_SIZE_DEFAULT } from '../constants.ts'
import { useDictionaries } from '../dictionaries.tsx'
import { dayEndUtc, dayStartUtc, formatStamp, isDay } from '../format.ts'
import { toHash } from '../route.tsx'
import { useSession } from '../session.tsx'
import type { DocIngestDetail, DocIngestHistory, DocIngestRecord } from '../types.ts'

const ACTIONS: Record<string, { label: string; tone: TagTone }> = {
  added: { label: '新增', tone: 'success' },
  updated: { label: '改写', tone: 'primary' },
  skipped: { label: '跳过', tone: 'info' },
  deleted: { label: '删除', tone: 'warning' },
  rejected: { label: '拒绝', tone: 'danger' },
}

function triggerLabel(value: string | undefined): string {
  if (value === 'schedule') return '定时'
  if (value === 'once') return '执行一次'
  if (value === 'now') return '立即执行'
  if (value === 'manual') return '立即解析'
  if (value === 'tool') return '接口'
  return '—'
}

function durationText(start: string, end: string): string {
  const from = new Date(start).getTime()
  const to = new Date(end).getTime()
  if (Number.isNaN(from) || Number.isNaN(to) || to < from) return '—'
  const seconds = (to - from) / 1000
  if (seconds < 1) return `${Math.round(seconds * 1000)} 毫秒`
  return `${seconds.toFixed(seconds < 10 ? 1 : 0)} 秒`
}

function tally(record: DocIngestRecord): string {
  return `新增 ${record.added}，改写 ${record.updated}，跳过 ${record.skipped}，删除 ${record.deleted}，拒绝 ${record.rejected}`
}

function isOpen(record: DocIngestRecord): boolean {
  return record.status === 'queued' || record.status === 'running'
}

function outcome(record: DocIngestRecord): { label: string; tone: TagTone } {
  if (record.status === 'queued') return { label: '排队', tone: 'info' }
  if (record.status === 'running') return { label: '处理中', tone: 'primary' }
  if (record.status === 'failed' || !record.ok) return { label: '失败', tone: 'danger' }
  return { label: '成功', tone: 'success' }
}

function actionOf(value: string): { label: string; tone: TagTone } {
  return ACTIONS[value] ?? { label: value || '未知', tone: 'info' }
}

const POLL_MS = 3000

type IngestFilters = {
  keyword: string
  result: '' | 'true' | 'false' | 'open'
  strategy: string
  from: string
  to: string
}

const EMPTY_FILTERS: IngestFilters = {
  keyword: '',
  result: '',
  strategy: '',
  from: '',
  to: '',
}

function queryOf(filters: IngestFilters) {
  return {
    keyword: filters.keyword.trim(),
    ok: filters.result === 'true' ? true : filters.result === 'false' ? false : undefined,
    status: filters.result === 'open' ? ('open' as const) : undefined,
    strategy: filters.strategy,
    startedAfter: isDay(filters.from) ? dayStartUtc(filters.from) : undefined,
    startedBefore: isDay(filters.to) ? dayEndUtc(filters.to) : undefined,
  }
}

export function DocIngestsPage() {
  const { token } = useSession()
  const { label, items } = useDictionaries()
  const [history, setHistory] = useState<DocIngestHistory | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(PAGE_SIZE_DEFAULT)
  const [reloadKey, setReloadKey] = useState(0)
  const [filters, setFilters] = useState<IngestFilters>(EMPTY_FILTERS)
  const [draft, setDraft] = useState<IngestFilters>(EMPTY_FILTERS)
  const skipDraftEffect = useRef(true)
  const [detailId, setDetailId] = useState<number | null>(null)
  const [detail, setDetail] = useState<DocIngestDetail | null>(null)
  const [detailError, setDetailError] = useState<string | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)

  function updateDraft(patch: Partial<IngestFilters>) {
    setDraft((current) => ({ ...current, ...patch }))
  }

  const commitFilters = useCallback(() => {
    setFilters(draft)
    setPage(1)
  }, [draft])

  function resetFilters() {
    setDraft(EMPTY_FILTERS)
    setFilters(EMPTY_FILTERS)
    setPage(1)
  }

  useEffect(() => {
    if (skipDraftEffect.current) {
      skipDraftEffect.current = false
      return
    }
    const timer = window.setTimeout(commitFilters, 300)
    return () => window.clearTimeout(timer)
  }, [commitFilters])

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadDocIngests(page, pageSize, queryOf(filters), token, controller.signal)
      .then((next) => {
        setHistory(next)
        setError(null)
      })
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setError(errorText(reason))
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [token, page, pageSize, filters, reloadKey])

  const listOpen = history?.records.some(isOpen) ?? false
  useEffect(() => {
    if (!listOpen) return
    const controller = new AbortController()
    const timer = window.setInterval(() => {
      loadDocIngests(page, pageSize, queryOf(filters), token, controller.signal)
        .then((next) => {
          if (!controller.signal.aborted) {
            setHistory(next)
            setError(null)
          }
        })
        .catch((reason: unknown) => {
          if (!isAbort(reason) && !controller.signal.aborted) setError(errorText(reason))
        })
    }, POLL_MS)
    return () => {
      controller.abort()
      window.clearInterval(timer)
    }
  }, [listOpen, token, page, pageSize, filters])

  useEffect(() => {
    if (detailId === null) {
      setDetail(null)
      setDetailError(null)
      return
    }
    const controller = new AbortController()
    setDetail(null)
    setDetailError(null)
    setDetailLoading(true)
    loadDocIngest(detailId, token, controller.signal)
      .then((next) => setDetail(next.record))
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setDetailError(errorText(reason))
      })
      .finally(() => {
        if (!controller.signal.aborted) setDetailLoading(false)
      })
    return () => controller.abort()
  }, [detailId, token])

  const detailOpen = detail !== null && isOpen(detail)
  useEffect(() => {
    if (detailId === null || !detailOpen) return
    const controller = new AbortController()
    const timer = window.setInterval(() => {
      loadDocIngest(detailId, token, controller.signal)
        .then((next) => {
          if (!controller.signal.aborted) setDetail(next.record)
        })
        .catch((reason: unknown) => {
          if (!isAbort(reason) && !controller.signal.aborted) setDetailError(errorText(reason))
        })
    }, POLL_MS)
    return () => {
      controller.abort()
      window.clearInterval(timer)
    }
  }, [detailId, detailOpen, token])

  const filtered = Object.values(filters).some(Boolean)

  return (
    <div className="page wide">
      <section className="config-block">
        <div className="history-filters" role="group" aria-label="解析记录筛选">
          <label className="history-filter history-filter-keyword">
            <span>ID / 目录 / 项目</span>
            <SearchInput
              value={draft.keyword}
              onChange={(value) => updateDraft({ keyword: value })}
              onEnter={commitFilters}
              onClear={() => updateDraft({ keyword: '' })}
              placeholder="输入 ID、目录或项目"
              ariaLabel="按 ID、目录或项目筛选解析记录"
              maxLength={100}
            />
          </label>
          <label className="history-filter">
            <span>结果</span>
            <Select
              value={draft.result}
              ariaLabel="结果"
              onChange={(next) => updateDraft({ result: next as IngestFilters['result'] })}
              options={[
                { value: '', label: '全部结果' },
                { value: 'open', label: '进行中' },
                { value: 'true', label: '成功' },
                { value: 'false', label: '失败' },
              ]}
            />
          </label>
          <label className="history-filter">
            <span>策略</span>
            <Select
              value={draft.strategy}
              ariaLabel="策略"
              onChange={(next) => updateDraft({ strategy: next })}
              options={[{ value: '', label: '全部策略' }, ...items('doc_parser')]}
            />
          </label>
          <label className="history-filter">
            <span>开始日期</span>
            <input
              type="date"
              value={draft.from}
              max={draft.to || undefined}
              onChange={(event) => updateDraft({ from: event.target.value })}
            />
          </label>
          <label className="history-filter">
            <span>结束日期</span>
            <input
              type="date"
              value={draft.to}
              min={draft.from || undefined}
              onChange={(event) => updateDraft({ to: event.target.value })}
            />
          </label>
          <div className="history-filter-actions">
            <Button
              variant="primary"
              className="refresh"
              disabled={loading}
              onClick={() => setReloadKey((value) => value + 1)}
            >
              {loading ? '读取中' : '刷新'}
            </Button>
            <Button onClick={resetFilters}>重置</Button>
          </div>
        </div>
        {error ? <Banner tone="bad" text={error} /> : null}
        <div className="table-wrap-new">
          <table className="models-table doc-ingests-table">
            <thead>
              <tr>
                <th>ID</th>
                <th>开始时间</th>
                <th>结果</th>
                <th>耗时</th>
                <th>策略</th>
                <th>配置</th>
                <th>目录</th>
                <th>项目</th>
                <th>文件</th>
                <th>块动作</th>
                <th style={{ textAlign: 'right' }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {!history || history.records.length === 0 ? (
                <tr>
                  <td colSpan={11} className="empty">
                    {loading
                      ? '正在读取…'
                      : error
                        ? '读取失败。'
                        : filtered
                          ? '没有匹配的解析记录。'
                          : '还没有解析记录。'}
                  </td>
                </tr>
              ) : (
                history.records.map((record) => {
                  const result = outcome(record)
                  return (
                  <tr key={record.id}>
                    <td className="mono">{record.id}</td>
                    <td>{formatStamp(record.started_at)}</td>
                    <td>
                      <Tag tone={result.tone}>{result.label}</Tag>
                    </td>
                    <td>{isOpen(record) ? '进行中' : durationText(record.started_at, record.finished_at)}</td>
                    <td>{label('doc_parser', record.strategy)}</td>
                    <td className="mono">{record.profile || '—'}</td>
                    <td className="url-cell mono" title={record.doc_dir}>
                      {record.doc_dir || '—'}
                    </td>
                    <td>{record.project || '—'}</td>
                    <td>{record.files}</td>
                    <td>{tally(record)}</td>
                    <td style={{ textAlign: 'right' }}>
                      <div className="row-actions">
                        <Button size="sm" onClick={() => setDetailId(record.id)}>
                          查看
                        </Button>
                      </div>
                    </td>
                  </tr>
                  )
                })
              )}
            </tbody>
          </table>
        </div>
        <Pager
          page={history?.pagination.page ?? page}
          pages={history?.pagination.total_pages ?? 1}
          total={history?.pagination.total ?? 0}
          pageSize={history?.pagination.page_size ?? pageSize}
          hasPrev={Boolean(history?.pagination.has_prev)}
          hasNext={Boolean(history?.pagination.has_next)}
          loading={loading}
          onPrev={() => setPage(Math.max(1, (history?.pagination.page ?? page) - 1))}
          onNext={() => setPage((history?.pagination.page ?? page) + 1)}
          onPage={setPage}
          onPageSize={(size) => {
            setPageSize(size)
            setPage(1)
          }}
        />
      </section>
      {detailId !== null ? (
        <DocIngestDetailDialog
          id={detailId}
          record={detail}
          error={detailError}
          loading={detailLoading}
          strategyLabel={label('doc_parser', detail?.strategy ?? '')}
          onClose={() => setDetailId(null)}
        />
      ) : null}
    </div>
  )
}

function DocIngestDetailDialog({
  id,
  record,
  error,
  loading,
  strategyLabel,
  onClose,
}: {
  id: number
  record: DocIngestDetail | null
  error: string | null
  loading: boolean
  strategyLabel: string
  onClose: () => void
}) {
  const detailItems = record?.items ?? []
  const {
    start: itemStart,
    pageSize: itemPageSize,
    pager: itemPager,
  } = useLocalPagination({ total: detailItems.length, resetKey: String(id) })
  const visibleItems = detailItems.slice(itemStart, itemStart + itemPageSize)

  return (
    <Modal
      title={`解析记录 #${id}`}
      wide
      onClose={onClose}
      footer={<Button onClick={onClose}>关闭</Button>}
    >
      {error ? <Banner tone="bad" text={error} /> : null}
      {loading ? <p className="empty">正在读取…</p> : null}
      {record ? (
        <>
          <div className="dialog-meta">
            <Tag tone={outcome(record).tone}>{outcome(record).label}</Tag>
            {isOpen(record) ? (
              <span>
                剩余 <b>{record.pending ?? 0}</b>
              </span>
            ) : null}
            <span>
              开始 <b>{formatStamp(record.started_at)}</b>
            </span>
            <span>
              结束 <b>{formatStamp(record.finished_at)}</b>
            </span>
            <span>
              耗时 <b>{durationText(record.started_at, record.finished_at)}</b>
            </span>
          </div>
          <div className="dialog-body">
            <dl className="backup-detail">
              <div>
                <dt>策略</dt>
                <dd>{strategyLabel || record.strategy || '—'}</dd>
              </div>
              <div>
                <dt>配置</dt>
                <dd className="mono">{record.profile || '—'}</dd>
              </div>
              <div>
                <dt>方式</dt>
                <dd>{triggerLabel(record.trigger)}</dd>
              </div>
              <div>
                <dt>目录</dt>
                <dd className="mono">{record.doc_dir || '—'}</dd>
              </div>
              <div>
                <dt>项目</dt>
                <dd>{record.project || '—'}</dd>
              </div>
              <div>
                <dt>文件数</dt>
                <dd>{record.files}</dd>
              </div>
              <div>
                <dt>块动作</dt>
                <dd>{tally(record)}</dd>
              </div>
              <div>
                <dt>错误</dt>
                <dd className={record.error ? 'bad' : undefined}>{record.error || '—'}</dd>
              </div>
            </dl>
            {detailItems.length === 0 ? (
              <p className="empty">这次扫描没有条目。</p>
            ) : (
              <div className="table-wrap-new">
                <table className="models-table doc-chunks-table">
                  <thead>
                    <tr>
                      <th>路径</th>
                      <th>键</th>
                      <th>动作</th>
                      <th>记忆</th>
                      <th>打码</th>
                      <th>错误</th>
                    </tr>
                  </thead>
                  <tbody>
                    {visibleItems.map((item) => {
                      const action = actionOf(item.action)
                      return (
                        <tr key={item.id}>
                          <td className="url-cell mono" title={item.document_path}>
                            {item.document_path || '—'}
                          </td>
                          <td className="url-cell mono" title={item.ref}>
                            {item.ref || '—'}
                          </td>
                          <td>
                            <Tag tone={action.tone}>{action.label}</Tag>
                          </td>
                          <td className="mono">
                            {item.memory_id ? (
                              <a href={toHash('memories', new URLSearchParams({ id: item.memory_id }))}>
                                {item.memory_id}
                              </a>
                            ) : (
                              '—'
                            )}
                          </td>
                          <td>{item.redacted ? '是' : '—'}</td>
                          <td className={item.error ? 'bad' : undefined}>{item.error || '—'}</td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}
            {detailItems.length > 0 ? <Pager {...itemPager} /> : null}
          </div>
        </>
      ) : null}
    </Modal>
  )
}
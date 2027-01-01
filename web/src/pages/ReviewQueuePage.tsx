import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ApiError,
  REVIEW_BATCH_MAX,
  decideReview,
  decideReviews,
  errorText,
  getMemory,
  isAbort,
  loadReviewQueue,
} from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { ConfirmDialog } from '../components/ConfirmDialog.tsx'
import { Pager } from '../components/Pager.tsx'
import { ReviewArchivePanel } from '../components/ReviewArchivePanel.tsx'
import { Button } from '../components/ui/Button.tsx'
import { ClearableInput } from '../components/ui/ClearableInput.tsx'
import { Select } from '../components/ui/Select.tsx'
import { Modal } from '../components/ui/Modal.tsx'
import { Tabs } from '../components/ui/Tabs.tsx'
import { Tag, type TagTone } from '../components/ui/Tag.tsx'
import { PAGE_SIZE_DEFAULT } from '../constants.ts'
import { formatStamp } from '../format.ts'
import { readEnum, useRoute } from '../route.tsx'
import { useSession } from '../session.tsx'
import type { ReviewRecord, ReviewStatus, ReviewTool } from '../types.ts'
import { SkillDraftsPanel } from '../components/SkillDraftsPanel.tsx'
import { DedupePanel } from '../components/DedupePanel.tsx'
import { ReviewSource } from '../components/ReviewSource.tsx'
import { REVIEW_TOOLS, reviewToolLabel } from '../review.ts'

const VIEWS = [
  { value: 'queue', label: '待审队列' },
  { value: 'dedupe', label: '可合并' },
  { value: 'archive', label: '已归档' },
  { value: 'drafts', label: '技能草稿' },
] as const

const VIEW_VALUES = VIEWS.map((item) => item.value)

const STATUSES: { value: ReviewStatus; label: string; tone: TagTone }[] = [
  { value: 'pending', label: '待审', tone: 'warning' },
  { value: 'accepted', label: '已采纳', tone: 'success' },
  { value: 'rejected', label: '已驳回', tone: 'danger' },
]

type Filters = {
  tool: '' | ReviewTool
  status: '' | ReviewStatus
  project: string
  userId: string
}

const OPEN_ON_PENDING: Filters = { tool: '', status: 'pending', project: '', userId: '' }

type MemoryText = {
  text: string
  category: string
  missing: boolean
  error: string
}

function statusOf(value: string): { label: string; tone: TagTone } {
  return STATUSES.find((item) => item.value === value) ?? { label: value || '未知', tone: 'info' }
}

function queryOf(filters: Filters) {
  return {
    tool: filters.tool,
    status: filters.status,
    project: filters.project.trim(),
    userId: filters.userId.trim(),
  }
}

export function ReviewQueuePage() {
  const { token } = useSession()
  const { params, setQuery } = useRoute()
  const view = readEnum(params, 'tab', VIEW_VALUES, 'queue')
  const [records, setRecords] = useState<ReviewRecord[] | null>(null)
  const [pagination, setPagination] = useState({
    page: 1,
    total_pages: 1,
    total: 0,
    page_size: PAGE_SIZE_DEFAULT,
    has_prev: false,
    has_next: false,
  })
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(PAGE_SIZE_DEFAULT)
  const [reloadKey, setReloadKey] = useState(0)
  const [filters, setFilters] = useState<Filters>(OPEN_ON_PENDING)
  const [draft, setDraft] = useState<Filters>(OPEN_ON_PENDING)
  const skipDraftEffect = useRef(true)
  const [texts, setTexts] = useState<Record<string, MemoryText>>({})
  const [busyId, setBusyId] = useState<string | null>(null)
  const [detailId, setDetailId] = useState<string | null>(null)
  const [selected, setSelected] = useState<Set<string>>(() => new Set())
  const [batchBusy, setBatchBusy] = useState(false)
  const [batchProgress, setBatchProgress] = useState(0)
  const [batchTotal, setBatchTotal] = useState(0)
  const [pendingBatch, setPendingBatch] = useState<'accept' | 'reject' | null>(null)
  const [batchPreview, setBatchPreview] = useState('')

  function updateDraft(patch: Partial<Filters>) {
    setDraft((current) => ({ ...current, ...patch }))
  }

  const commitFilters = useCallback(() => {
    setFilters(draft)
    setPage(1)
    setNotice(null)
  }, [draft])

  function resetFilters() {
    setDraft(OPEN_ON_PENDING)
    setFilters(OPEN_ON_PENDING)
    setPage(1)
    setNotice(null)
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
    loadReviewQueue(page, pageSize, queryOf(filters), token, controller.signal)
      .then((next) => {
        setRecords(next.records)
        setPagination(next.pagination)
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

  useEffect(() => {
    if (!records || records.length === 0) {
      setTexts({})
      return
    }
    const controller = new AbortController()
    let cancelled = false
    Promise.all(
      records.map(async (record) => {
        try {
          const detail = await getMemory(record.memory_id, token, controller.signal)
          const text = detail.memory?.memory?.trim() ?? ''
          const row: MemoryText = {
            text,
            category: detail.memory?.category ?? '',
            missing: !text,
            error: '',
          }
          return [record.memory_id, row] as const
        } catch (reason: unknown) {
          if (isAbort(reason)) throw reason
          // 点已经被清理掉了：这是残留的队列行，按「已不在库里」标灰，
          // 不要让一整页正文都变成红色报错
          if (reason instanceof ApiError && reason.status === 404) {
            return [
              record.memory_id,
              { text: '', category: '', missing: true, error: '' },
            ] as const
          }
          const row: MemoryText = {
            text: '',
            category: '',
            missing: false,
            error: errorText(reason),
          }
          return [record.memory_id, row] as const
        }
      }),
    )
      .then((pairs) => {
        if (!cancelled) setTexts(Object.fromEntries(pairs))
      })
      .catch((reason: unknown) => {
        if (!isAbort(reason) && !cancelled) setTexts({})
      })
    return () => {
      cancelled = true
      controller.abort()
    }
  }, [records, token])

  async function decide(memoryId: string, decision: 'accept' | 'reject') {
    setBusyId(memoryId)
    setError(null)
    try {
      const result = await decideReview(memoryId, decision, token)
      const row = records?.find((item) => item.memory_id === memoryId)
      if (result.unchanged) setNotice('状态没有变化。')
      else if (result.gone) setNotice('这条记忆已不在库里，已只把队列状态改成驳回。')
      else if (decision === 'accept')
        setNotice(
          result.sensitivity === 'private'
            ? '已采纳，已标记为 private 隐私记忆。'
            : row?.enters_search === false
              ? '已采纳，计入一次有用反馈。日终总结不进默认检索。'
              : '已采纳。',
        )
      else setNotice('已驳回。记忆还在库里。')
      if (detailId === memoryId) setDetailId(null)
      setReloadKey((value) => value + 1)
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusyId(null)
    }
  }

  // 翻页、筛选或刷新后，不在当前列表里的勾选自然失效，不需要额外同步状态。
  const presentIds = new Set((records ?? []).map((record) => record.memory_id))
  const activeSelected = new Set([...selected].filter((id) => presentIds.has(id)))

  function toggleOne(memoryId: string) {
    setSelected((current) => {
      const next = new Set(current)
      if (next.has(memoryId)) next.delete(memoryId)
      else next.add(memoryId)
      return next
    })
  }

  function toggleAll() {
    const ids = (records ?? []).map((record) => record.memory_id)
    setSelected((current) => {
      const allChecked = ids.length > 0 && ids.every((id) => current.has(id))
      return allChecked ? new Set() : new Set(ids)
    })
  }

  async function previewBatch(decision: 'accept' | 'reject') {
    const targets = (records ?? []).filter(
      (record) =>
        activeSelected.has(record.memory_id) &&
        (decision === 'accept' ? record.status !== 'accepted' : record.status !== 'rejected'),
    )
    if (targets.length === 0) {
      setNotice('勾选的记录已经是目标状态，没有需要处理的。')
      return
    }
    setError(null)
    try {
      const preview = await decideReviews(
        targets.map((record) => record.memory_id),
        decision,
        token,
        true,
      )
      const ids = (preview.items ?? []).map((item) => item.memory_id)
      setBatchPreview(
        `将${decision === 'accept' ? '采纳' : '驳回'} ${ids.length} 条：${ids.slice(0, 8).join('、')}${
          ids.length > 8 ? '…' : ''
        }。确认后才会改审核状态。`,
      )
      setPendingBatch(decision)
    } catch (reason: unknown) {
      setError(errorText(reason))
    }
  }

  async function batchDecide(decision: 'accept' | 'reject') {
    // 只对当前页面里、还没有处于目标状态的勾选行动手。
    const targets = (records ?? []).filter(
      (record) =>
        activeSelected.has(record.memory_id) &&
        (decision === 'accept' ? record.status !== 'accepted' : record.status !== 'rejected'),
    )
    const selectedCount = activeSelected.size
    if (targets.length === 0) {
      setNotice('勾选的记录已经是目标状态，没有需要处理的。')
      return
    }
    setPendingBatch(null)
    setBatchBusy(true)
    setError(null)
    setNotice(null)
    setBatchTotal(targets.length)
    setBatchProgress(0)
    const ids = targets.map((record) => record.memory_id)
    let ok = 0
    let skipped = 0
    const failures: string[] = []
    try {
      // 服务端单次最多 REVIEW_BATCH_MAX 条；本页通常一两次就够。
      for (let offset = 0; offset < ids.length; offset += REVIEW_BATCH_MAX) {
        const chunk = ids.slice(offset, offset + REVIEW_BATCH_MAX)
        const result = await decideReviews(chunk, decision, token)
        ok += result.succeeded ?? 0
        skipped += result.skipped ?? 0
        for (const item of result.results ?? []) {
          if (!item.ok) failures.push(`${item.memory_id}：${item.error ?? '处理失败'}`)
        }
        setBatchProgress((value) => value + chunk.length)
      }
    } catch (reason) {
      setError(errorText(reason))
      setBatchBusy(false)
      return
    }
    setBatchBusy(false)
    setSelected(new Set())
    setReloadKey((value) => value + 1)
    const verb = decision === 'accept' ? '采纳' : '驳回'
    const summary = [`批量${verb}完成，成功 ${ok} 条`]
    if (skipped) summary.push(`跳过 ${skipped} 条已是目标状态`)
    if (failures.length) summary.push(`失败 ${failures.length} 条（${failures.slice(0, 3).join('；')}${failures.length > 3 ? '…' : ''}）`)
    if (selectedCount > targets.length) summary.push(`忽略 ${selectedCount - targets.length} 条已是目标状态`)
    setNotice(summary.join('。') + '。')
  }

  const allChecked =
    (records?.length ?? 0) > 0 && (records ?? []).every((record) => activeSelected.has(record.memory_id))
  const someChecked = (records ?? []).some((record) => activeSelected.has(record.memory_id))

  const filtered =
    filters.tool !== '' || filters.status !== 'pending' || filters.project !== '' || filters.userId !== ''
  const detail = records?.find((record) => record.memory_id === detailId) ?? null
  const detailText = detailId ? texts[detailId] : undefined

  return (
    <>
      <div className="page page-tabs wide">
        <Tabs
          items={VIEWS}
          value={view}
          ariaLabel="审核视图"
          onChange={(next) => setQuery({ tab: next === 'queue' ? null : next })}
        />
      </div>
      <div className="page wide">
      {view === 'dedupe' ? (
        <DedupePanel />
      ) : view === 'archive' ? (
        <ReviewArchivePanel />
      ) : view === 'drafts' ? (
        <SkillDraftsPanel />
      ) : (
        <>
      <section className="config-block">
        <div className="fields review-filters" role="group" aria-label="审核队列筛选">
          <label>
            来源
            <Select
              value={draft.tool}
              ariaLabel="来源"
              onChange={(next) => updateDraft({ tool: next as Filters['tool'] })}
              options={[{ value: '', label: '全部来源' }, ...REVIEW_TOOLS]}
            />
          </label>
          <label>
            状态
            <Select
              value={draft.status}
              ariaLabel="状态"
              onChange={(next) => updateDraft({ status: next as Filters['status'] })}
              options={[
                { value: '', label: '全部状态' },
                ...STATUSES.map((item) => ({ value: item.value, label: item.label })),
              ]}
            />
          </label>
          <label className="grow">
            <span className="sr-only">项目</span>
            <ClearableInput
              value={draft.project}
              aria-label="项目"
              maxLength={256}
              placeholder="完整项目名"
              onChange={(value) => updateDraft({ project: value })}
              onClear={() => updateDraft({ project: '' })}
              clearLabel="清除项目筛选"
            />
          </label>
          <label>
            <span className="sr-only">作用域</span>
            <ClearableInput
              value={draft.userId}
              aria-label="作用域"
              maxLength={256}
              placeholder="完整作用域 id"
              onChange={(value) => updateDraft({ userId: value })}
              onClear={() => updateDraft({ userId: '' })}
              clearLabel="清除作用域筛选"
            />
          </label>
          <div className="review-filter-actions">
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
        {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
        <div className="batch-toolbar" role="group" aria-label="批量审核">
          <label className="check batch-select-all">
            <input
              ref={(node) => {
                if (node) node.indeterminate = someChecked && !allChecked
              }}
              type="checkbox"
              checked={allChecked}
              disabled={loading || batchBusy || (records?.length ?? 0) === 0}
              onChange={toggleAll}
              aria-label="全选本页"
            />
            <span>全选本页</span>
          </label>
          <span className="batch-count">已选 {activeSelected.size} 条</span>
          <Button
            size="sm"
            variant="primary"
            disabled={activeSelected.size === 0 || batchBusy}
            onClick={() => void previewBatch('accept')}
          >
            {batchBusy ? `处理中 ${batchProgress}/${batchTotal}` : '批量采纳'}
          </Button>
          <Button
            size="sm"
            variant="danger"
            disabled={activeSelected.size === 0 || batchBusy}
            onClick={() => void previewBatch('reject')}
          >
            {batchBusy ? `处理中 ${batchProgress}/${batchTotal}` : '批量驳回'}
          </Button>
          <Button size="sm" disabled={activeSelected.size === 0 || batchBusy} onClick={() => setSelected(new Set())}>
            清空选择
          </Button>
        </div>
        <div className="table-wrap-new">
          <table className="models-table review-table">
            <thead>
              <tr>
                <th className="batch-check-col" aria-label="选择" />
                <th>更新时间</th>
                <th>来源</th>
                <th>状态</th>
                <th>正文</th>
                <th>项目</th>
                <th>作用域</th>
                <th style={{ textAlign: 'right' }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {!records || records.length === 0 ? (
                <tr>
                  <td colSpan={8} className="empty">
                    {loading
                      ? '正在读取…'
                      : error
                        ? '读取失败。'
                        : filtered
                          ? '没有匹配的审核记录。'
                          : '没有待审记忆。'}
                  </td>
                </tr>
              ) : (
                records.map((record) => {
                  const status = statusOf(record.status)
                  const body = texts[record.memory_id]
                  const locked = busyId === record.memory_id
                  return (
                    <tr key={record.memory_id} className={selected.has(record.memory_id) ? 'is-selected' : undefined}>
                      <td className="batch-check-col">
                        <input
                          type="checkbox"
                          checked={selected.has(record.memory_id)}
                          disabled={batchBusy}
                          onChange={() => toggleOne(record.memory_id)}
                          aria-label={`选择 ${record.memory_id}`}
                        />
                      </td>
                      <td>{formatStamp(record.updated_at)}</td>
                      <td className="source-cell">
                        <ReviewSource tool={record.tool} entersSearch={record.enters_search} />
                      </td>
                      <td>
                        <Tag tone={status.tone}>{status.label}</Tag>
                      </td>
                      <td>
                        <div className="clip" title={body?.text || undefined}>
                          {body?.error
                            ? body.error
                            : body?.missing
                              ? '记忆已不在库里。'
                              : body?.text || (body ? '—' : '正在读取正文…')}
                        </div>
                      </td>
                      <td>{record.project || '—'}</td>
                      <td className="mono scope">{record.scope_id || '—'}</td>
                      <td style={{ textAlign: 'right' }}>
                        <div className="row-actions">
                          {/* 危险操作放最左，缺按钮的行不会把右边两颗挤歪 */}
                          {record.status !== 'rejected' ? (
                            <Button
                              size="sm"
                              variant="danger"
                              disabled={locked || batchBusy}
                              onClick={() => void decide(record.memory_id, 'reject')}
                            >
                              驳回
                            </Button>
                          ) : null}
                          <Button size="sm" onClick={() => setDetailId(record.memory_id)}>
                            查看
                          </Button>
                          {record.status !== 'accepted' ? (
                            <Button
                              size="sm"
                              variant="primary"
                              disabled={locked || batchBusy}
                              onClick={() => void decide(record.memory_id, 'accept')}
                            >
                              采纳
                            </Button>
                          ) : null}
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
      {pendingBatch ? (
        <ConfirmDialog
          title={pendingBatch === 'accept' ? '确认批量采纳' : '确认批量驳回'}
          body={batchPreview}
          confirmLabel={pendingBatch === 'accept' ? '采纳' : '驳回'}
          danger={pendingBatch === 'reject'}
          busy={batchBusy}
          onConfirm={() => void batchDecide(pendingBatch)}
          onCancel={() => setPendingBatch(null)}
        />
      ) : null}
      {detailId !== null ? (
        <Modal
          title="审核这条记忆"
          wide
          onClose={() => setDetailId(null)}
          footer={
            <>
              <Button onClick={() => setDetailId(null)}>关闭</Button>
              {detail && detail.status !== 'accepted' ? (
                <Button
                  variant="primary"
                  disabled={busyId === detail.memory_id || batchBusy}
                  onClick={() => void decide(detail.memory_id, 'accept')}
                >
                  采纳
                </Button>
              ) : null}
              {detail && detail.status !== 'rejected' ? (
                <Button
                  variant="danger"
                  disabled={busyId === detail.memory_id || batchBusy}
                  onClick={() => void decide(detail.memory_id, 'reject')}
                >
                  驳回
                </Button>
              ) : null}
            </>
          }
        >
          {detail ? (
            <>
              <p className="lede">
                {reviewToolLabel(detail.tool)} · {statusOf(detail.status).label}
                {detailText?.category ? ` · ${detailText.category}` : ''}
                {detail.project ? ` · ${detail.project}` : ''}
              </p>
              <div className="memory-body">
                {detailText?.error
                  ? detailText.error
                  : detailText?.missing
                    ? '记忆已不在库里。'
                    : detailText?.text || '正在读取正文…'}
              </div>
              <p className="mono">{detail.memory_id}</p>
            </>
          ) : (
            <p>这条记录已经不在当前列表里。</p>
          )}
        </Modal>
      ) : null}
        </>
      )}
      </div>
    </>
  )
}